"""Wiki trash bounds (R15-T3): sealed caps, partial completion, work budget and busy card locks."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from memvane.wiki.card import api as wiki_card
from memvane.wiki.lifecycle import wiki_trash as trash, wiki_trash_apply as trash_apply
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.project import make_project


class _Clock:
    """Monotonic clock that advances one second per reading (no real waiting)."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        self.now += 1.0
        return self.now


class TrashLimitTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root
        self.target = {'targetId': 'f' * 32, 'targetRoot': str(self.root), 'installId': 'e' * 32}
        self.syncs = []
        clean_env = mock.patch.dict(os.environ)
        clean_env.start()
        self.addCleanup(clean_env.stop)
        for key in ('HERMES_HOME', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME'):
            os.environ.pop(key, None)
        for patcher in (
                mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'),
                mock.patch.object(workspace, 'selected', return_value=({'installId': 'e' * 32}, {})),
                mock.patch.object(workspace, 'recheck', return_value=None),
                mock.patch.object(workspace, 'request_sync',
                                  side_effect=lambda root, selected: self.syncs.append(root) or True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.archive_dir = self.root / '.memvane/compile/retired-wiki'
        for index in range(3):  # The released retirement writer: one .md + .json pair per card.
            card = self.root / f'.memvane/wiki/concepts/old-{index}.md'
            self.assertTrue(wiki_card.archive_card(self.root, card, f'---\ntitle: Old {index}\n---\nBody.\n',
                                                   f'{index:064x}'))
        self.assertEqual(len(list(self.archive_dir.iterdir())), 6)

    def preview(self):
        return trash.preview_wiki_trash([self.target])

    def apply(self, preview):
        return trash_apply.empty_wiki_trash([self.target], preview['previewSha256'], preview['plan'])

    def left(self):
        return sorted(path.name for path in self.archive_dir.iterdir())

    def test_e1_file_cap_seals_partial_and_next_preview_continues(self):
        with mock.patch.object(trash, 'APPLY_MAX_FILES_PER_CALL', 4), \
                mock.patch.object(trash_apply, 'BATCH_FILES', 2):
            preview = self.preview()
            row = preview['projects'][0]
            self.assertEqual((row['state'], row['archives'], row['remaining'], preview['partial']),
                             ('ready', 4, 2, True))
            result = self.apply(preview)
            self.assertEqual((result['status'], result['deletedArchives'], result['remainingFiles'],
                              result['filesAttempted']), ('done', 4, 0, 4), result)
            self.assertEqual(result['bytesRead'], row['bytes'])
            self.assertEqual(len(self.left()), 2)
            preview = self.preview()
            self.assertEqual((preview['projects'][0]['archives'], preview['partial']), (2, False))
            self.assertEqual(self.apply(preview)['deletedArchives'], 2)
        self.assertEqual(self.left(), [])
        self.assertEqual(self.syncs, [])  # Archives are outside the index: no wake.

    def test_e1_byte_cap_reserves_before_reading(self):
        sizes = sorted(path.stat().st_size for path in self.archive_dir.iterdir())
        with mock.patch.object(trash, 'APPLY_MAX_BYTES_PER_CALL', sum(sizes) - 1):
            preview = self.preview()
        row = preview['projects'][0]
        self.assertLessEqual(row['bytes'], sum(sizes) - 1)
        self.assertEqual((row['archives'] + row['remaining'], row['remaining'] >= 1), (6, True))

    def test_e2_work_budget_stops_between_files_and_finishes_batch(self):
        preview = self.preview()
        sealed = preview['projects'][0]['archives']
        with mock.patch.object(trash, 'APPLY_WORK_BUDGET_SECONDS', trash.FILE_RESERVE_SECONDS + 3), \
                mock.patch.object(trash, 'time', _Clock()):
            result = self.apply(preview)
        self.assertEqual((result['status'], result['deferredProjects']),
                         ('partial', [{'targetId': self.target['targetId'], 'reason': 'budget'}]))
        self.assertGreaterEqual(result['deletedArchives'], 1)
        self.assertEqual(result['deletedArchives'] + result['remainingFiles'], sealed)
        self.assertEqual(len(self.left()), result['remainingFiles'])
        self.assertEqual(result['filesAttempted'], result['deletedArchives'])
        self.assertEqual(self.apply(self.preview())['deletedArchives'], result['remainingFiles'])
        self.assertEqual(self.left(), [])

    def test_a3_busy_card_lock_defers_project_without_removal(self):
        preview = self.preview()
        with mock.patch.object(trash_apply, 'LOCK_SECONDS', 0.1), workspace.card_write_lock(self.root):
            result = self.apply(preview)
        self.assertEqual((result['status'], result['deletedArchives'], result['remainingFiles'],
                          result['deferredProjects']),
                         ('partial', 0, 6, [{'targetId': self.target['targetId'], 'reason': 'lock_busy'}]))
        self.assertEqual(len(self.left()), 6)
        self.assertEqual(self.apply(preview)['deletedArchives'], 6)


if __name__ == '__main__':
    unittest.main()
