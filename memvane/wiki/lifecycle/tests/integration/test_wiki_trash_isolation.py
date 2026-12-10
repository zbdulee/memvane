"""Wiki trash project isolation, route recheck, busy sync owner, failure wake and scan/read bounds
(state table A5, B5, E3-E7, F6).

Discarded cards are published through the product writer (``pipeline.publish_card``),
so ownership (``card_image``) is judged on the real path. Assertions are counts and states.
"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest
from unittest import mock

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.route import api as route
from memvane.wiki.lifecycle import wiki_trash as trash, wiki_trash_apply as trash_apply
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.project import make_project

MARKER = '<!-- qmd:auto:start id="main" sourceHash="a" -->\nfact\n<!-- qmd:auto:end -->\n'


class TrashIsolationTests(FixtureCase):
    def setUp(self):
        super().setUp()
        clean_env = mock.patch.dict(os.environ)
        clean_env.start()
        self.addCleanup(clean_env.stop)
        for key in ('HERMES_HOME', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME'):
            os.environ.pop(key, None)
        self.projects = [self.project_with_cards(name, 3) for name in ('alpha', 'beta')]
        self.targets = [{'targetId': name * 4, 'targetRoot': str(project.root), 'installId': name[0] * 32}
                        for name, project in zip(('aaaaaaaa', 'bbbbbbbb'), self.projects)]
        self.roots = [str(project.root.resolve()) for project in self.projects]
        self.bound = {root: ({'installId': target['installId']}, {}) for root, target in zip(self.roots, self.targets)}
        self.syncs = []
        for patcher in (
                mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'),
                mock.patch.object(workspace, 'selected', side_effect=lambda root: self.bound[str(root)]),
                mock.patch.object(workspace, 'recheck', return_value=None),
                mock.patch.object(workspace, 'request_sync',
                                  side_effect=lambda root, selected: self.syncs.append(str(root)) or True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def project_with_cards(self, name, count):
        project = make_project(self.home, name=name, dirname=name, git=False)
        for index in range(count):
            project.publish_card(f'concepts/{name}-{index}.md', title=f'{name} {index}', body=MARKER,
                                 status='discarded')
        return project

    def cards(self, index):
        return sorted(path.name for path in (self.projects[index].wiki / 'concepts').iterdir())

    def preview(self):
        return trash.preview_wiki_trash(self.targets)

    def apply(self, preview):
        return trash_apply.empty_wiki_trash(self.targets, preview['previewSha256'], preview['plan'])

    def test_e3_busy_sync_owner_defers_and_keeps_the_first_batch_wake(self):
        preview = self.preview()
        self.assertEqual([row['cards'] for row in preview['projects']], [3, 3])
        first = self.bound[self.roots[0]]
        calls = iter([first, ResourceDeferred('owner_busy')])

        def selected(root):
            if str(root) != self.roots[0]:
                return self.bound[str(root)]
            step = next(calls)
            if isinstance(step, Exception):
                raise step
            return step
        with mock.patch.object(trash_apply, 'BATCH_FILES', 1), mock.patch.object(workspace, 'selected', side_effect=selected):
            result = self.apply(preview)
        self.assertEqual((result['status'], result['partial'], result['deletedCards'], result['remainingFiles']),
                         ('partial', True, 4, 2), result)
        self.assertEqual(result['deferredProjects'], [{'targetId': self.targets[0]['targetId'], 'reason': 'owner_busy'}])
        self.assertEqual(result['wake'], [{'targetId': target['targetId'], 'status': 'queued'} for target in self.targets])
        self.assertEqual((len(self.cards(0)), len(self.cards(1))), (2, 0))
        self.assertEqual(self.apply(self.preview())['deletedCards'], 2)

    def test_b5_legacy_route_or_other_install_skips_the_project(self):
        preview = self.preview()
        self.bound[self.roots[0]] = None
        self.bound[self.roots[1]] = ({'installId': 'c' * 32}, {})
        result = self.apply(preview)
        self.assertEqual((result['deletedCards'], result['skippedFiles'], result['skippedProjects']),
                         (0, 6, [{'targetId': target['targetId'], 'reason': 'route_changed'} for target in self.targets]))
        self.assertEqual((len(self.cards(0)), len(self.cards(1)), self.syncs), (3, 3, []))

    def test_e4_batch_error_after_a_removal_wakes_counts_and_spares_the_next_project(self):
        preview = self.preview()
        real_remove, seen = trash_apply._remove, []

        def flaky(fd, name, item, budget, check, *, deleted=None):
            seen.append(name)
            if len(seen) == 2:
                raise sqlite3.OperationalError('disk I/O error')
            return real_remove(fd, name, item, budget, check, deleted=deleted)
        with mock.patch.object(trash_apply, '_remove', flaky):
            result = self.apply(preview)
        self.assertEqual((result['status'], result['deletedCards'], result['remainingFiles']), ('partial', 4, 2), result)
        self.assertEqual(result['skippedProjects'], [{'targetId': self.targets[0]['targetId'], 'reason': 'OperationalError'}])
        self.assertEqual(self.syncs, self.roots)
        self.assertEqual((len(self.cards(0)), len(self.cards(1))), (2, 0))

    def test_f6_one_unreadable_project_never_hides_the_other(self):
        real_ledger, real_check = trash.ledger_refusal, route.check_host_bundles

        def ledger(root):
            if str(root) == self.roots[0]:
                raise sqlite3.DatabaseError('file is not a database')
            return real_ledger(root)

        def hosts(root, **kwargs):
            if str(root) == self.roots[1]:
                raise PermissionError('records unreadable')
            return real_check(root, **kwargs)
        with mock.patch.object(trash, 'ledger_refusal', ledger):
            rows = self.preview()['projects']
        self.assertEqual([(row['state'], row['reason'], row['cards']) for row in rows],
                         [('skipped', 'preview_failed', 0), ('ready', None, 3)])
        with mock.patch.object(route, 'check_host_bundles', hosts):
            preview = self.preview()
        self.assertEqual([(row['state'], row.get('retryable')) for row in preview['projects']],
                         [('ready', None), ('blocked', True)])
        self.assertEqual((preview['needsInventoryRefresh'], self.apply(preview)['deletedCards']), (False, 3))

    def test_e5_budget_spent_by_one_project_defers_the_next_one(self):
        with mock.patch.object(trash, 'APPLY_MAX_FILES_PER_CALL', 3):
            preview = self.preview()
        self.assertEqual([(row['state'], row['reason'], row['cards'], row['remaining']) for row in preview['projects']],
                         [('ready', None, 3, 0), ('deferred', 'preview_budget', 0, 3)])
        self.assertTrue(preview['partial'])

    def test_a5_wiki_root_moved_out_after_preview_removes_nothing_outside(self):
        preview = self.preview()
        root = self.projects[0].root
        outside = self.home / 'moved-wiki'
        os.rename(root / '.memvane/wiki', outside)
        os.symlink(outside, root / '.memvane/wiki')
        result = self.apply(preview)
        self.assertEqual(result['skippedProjects'], [{'targetId': self.targets[0]['targetId'], 'reason': 'wiki_root_changed'}])
        self.assertEqual((len(list((outside / 'concepts').iterdir())), result['deletedCards']), (3, 3))


    def test_e6_scan_limit_marks_the_project_unfinished_and_seals_what_it_found(self):
        wiki_root = trash.project_wiki_root(self.projects[0].root.resolve())
        with mock.patch.object(trash, '_SCAN_LIMIT', 2):
            found, truncated = trash.discarded_candidates(wiki_root, time.monotonic() + 60)
            preview = self.preview()
        self.assertEqual((len(found), truncated), (2, True))
        self.assertEqual([(row['state'], row['reason'], row['cards']) for row in preview['projects']],
                         [('deferred', 'preview_budget', 2), ('deferred', 'preview_budget', 2)])
        self.assertTrue(preview['partial'])
        self.assertEqual(self.apply(preview)['deletedCards'], 4)
        again = self.preview()
        self.assertEqual([(row['state'], row['cards']) for row in again['projects']], [('ready', 1), ('ready', 1)])
        self.assertFalse(again['partial'])
        # A deadline already passed leaves the walk unfinished whatever the tree holds.
        self.assertEqual(trash.discarded_candidates(wiki_root, time.monotonic() - 1), ([], True))

    def test_e7_unproved_target_counts_its_planned_files_as_skipped(self):
        preview = self.preview()
        result = trash_apply.empty_wiki_trash(self.targets[1:], preview['previewSha256'], preview['plan'])
        self.assertEqual(result['skippedProjects'], [{'targetId': self.targets[0]['targetId'], 'reason': 'target_unproved'}])
        self.assertEqual((result['skippedFiles'], result['deletedCards'], len(self.cards(0))), (3, 3, 3))

    def test_e7_sealed_read_never_reads_past_the_reserved_size(self):
        card = self.projects[0].wiki / 'concepts' / self.cards(0)[0]
        size, asked = card.stat().st_size, []
        real_read = os.read

        def growing_read(fd, length):
            if not asked:
                with open(card, 'ab') as handle:  # The card grows by 4 MiB after its size was taken.
                    handle.write(b'x' * (4 << 20))
            asked.append(length)
            return real_read(fd, length)
        budget = trash.Budget(60)
        fd = os.open(card.parent, os.O_RDONLY)
        try:
            with mock.patch.object(trash.os, 'read', growing_read):
                verdict = trash.read_sealed(fd, card.name, budget)
        finally:
            os.close(fd)
        self.assertEqual((verdict, asked, budget.bytes_read), (('changed', None), [size + 1], size + 1))

if __name__ == '__main__':
    unittest.main()
