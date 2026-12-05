"""Wiki lifecycle retirement, backfill and refresh over synthetic projects."""
from __future__ import annotations

import errno
import hashlib
import json
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from memvane.wiki.lifecycle import wiki_lifecycle as lifecycle
from memvane.wiki.lifecycle import types as lifecycle_types, wiki_prune
from memvane.wiki.workspace import api as wiki_selected_laya
from memvane.wiki.card import api as yaml_scalars
from tests.support.case import FixtureCase
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config

COMPILE = {'mode': 'auto-wiki', 'triggers': ['session_start_source', 'post_tool_source']}

class WikiLifecycle(FixtureCase):
    def test_the_real_limits_and_plan(self):
        self.assertEqual((lifecycle_types.PRUNE_CARD_LIMIT, lifecycle_types.PRUNE_AGE_DAYS,
                          lifecycle_types.MAX_PRUNE_PER_RUN, lifecycle_types.PRUNE_REASON),
                         (10_000, 730, 500, 'pruned_by_age'))
        cases = ((10_000, 600), (10_001, 600), (10_600, 600), (11_000, 600), (10_300, 7))
        self.assertEqual([wiki_prune.plan(count, [None] * found) for count, found in cases],
                         [0, 1, 500, 500, 7])

    def test_prune_dates_use_the_same_iso_forms_on_supported_python(self):
        for value in ('2024-01-01', '2024-01-01T00:00:00Z', '2024-01-01T00:00:00.1Z',
                      '2024-01-02T01:00:00+02:00', '2023-12-31T23:59:59.12345-01:00'):
            self.assertEqual(wiki_prune.updated_date(value), date(2024, 1, 1), value)
        for value in ('20240101', '2024-W01-1', '2024-02-30', '2024/01/01'):
            self.assertIsNone(wiki_prune.updated_date(value), value)

    def test_clock_check_does_not_treat_a_long_absence_across_reboot_as_a_jump(self):
        from datetime import timedelta
        start = date(2023, 1, 1)
        later = start + timedelta(days=1100)
        fresh = SimpleNamespace(time=lambda: 10_000_000.0, monotonic=lambda: 10.0)
        after_reboot = SimpleNamespace(time=lambda: 10_000_000.0 + 1100 * 86400, monotonic=lambda: 50_000.0)
        stable = SimpleNamespace(time=lambda: after_reboot.time() + 86_401, monotonic=lambda: 136_401.0)
        with patch.object(wiki_prune, '_boot_session', return_value='before', create=True):
            with patch.object(wiki_prune, 'time', fresh):
                self.assertIsNone(wiki_prune._clock_guard(self.root, self.wiki, start, None, write=True))
        with patch.object(wiki_prune, '_boot_session', return_value='after', create=True):
            with patch.object(wiki_prune, 'time', after_reboot):
                self.assertEqual(wiki_prune._clock_guard(self.root, self.wiki, later,
                                                         'prune_clock_ahead', write=True), 'prune_clock_ahead')
            with patch.object(wiki_prune, 'time', stable):
                self.assertIsNone(wiki_prune._clock_guard(self.root, self.wiki, later + timedelta(days=1),
                                                          'prune_clock_ahead', write=True))

    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root
        self.wiki = self.project.wiki
        (self.wiki / 'concepts').mkdir()
        (self.root / 'docs').mkdir()
        self.state = self.home / 'state'
        self.log = self.home / 'lifecycle.log'
        self.write_settings()
        self.selected = ({
            'projectRoot': str(self.root),
            'installId': 'i' * 32, 'scopeId': 's' * 32, 'storeIncarnation': 'd' * 32,
            'recallSettings': {'skipPaths': []},
            'collectionRoots': {'proj-wiki': str(self.wiki), 'proj-docs': str(self.root / 'docs')},
            'collections': [{'name': 'proj-wiki', 'role': 'wiki', 'sourceRoot': str(self.wiki)},
                            {'name': 'proj-docs', 'role': 'raw', 'sourceRoot': str(self.root / 'docs')}]}, {})
        env = patch.dict(os.environ, {'QMD_SYNC_STATE_DIR': str(self.state),
                                      'QMD_WIKI_LIFECYCLE_LOG': str(self.log),
                                      'QMD_SOURCE_SCAN_MAX': '', 'QMD_ENGINE': 'claude'})
        env.start()
        self.addCleanup(env.stop)

    def write_settings(self, compile_cfg=None, **extra):
        config = expanded(self.project)
        config.update({'indexing': True,
            'collections': ['proj-docs', 'proj-wiki'],
            'collectionPaths': {'proj-docs': 'docs', 'proj-wiki': '.memvane/wiki'},
            'collectionRoles': {'proj-docs': 'raw', 'proj-wiki': 'wiki'},
            'wikiPath': '.memvane/wiki',
            'compile': compile_cfg if compile_cfg is not None else COMPILE,
            **extra})
        use_config(self, self.project, config)

    def source(self, name, body):
        path = self.root / 'docs' / name
        path.write_bytes(body)
        return path

    def revision(self, name, body=None):
        path = self.root / 'docs' / name
        data = body if body is not None else path.read_bytes()
        info = path.stat() if path.exists() else None
        return {'kind': 'file', 'path': 'docs/' + name, 'collection': 'proj-docs',
                'sha256': hashlib.sha256(data).hexdigest(),
                'size': info.st_size if info else len(data),
                'mtimeNs': info.st_mtime_ns if info else 1}

    def card(self, name, revisions=(), created_by='qmd-auto-context', provenance=True,
             raw_revisions=None, folder='concepts', sources=None):
        lines = ['---', 'title: Card ' + name, 'status: generated', 'createdBy: ' + created_by]
        if sources is not None:
            # Legacy compiler shape: a `sources:` file list written before `sourceRevisions`.
            lines.append('sources:' if sources else 'sources: []')
            for item in sources:
                lines.append('  - ' + (item if isinstance(item, str) else
                                       '{kind: "file", path: "%s", collection: "%s"}' % item))
            lines.append('triggers:')
            lines.append('  - post_tool_source')
        if raw_revisions is not None:
            lines += ['sourceRevisions:', raw_revisions]
        elif provenance:
            lines.append('sourceRevisions:')
            lines += ['  - ' + item for item in yaml_scalars.dump_source_revisions(list(revisions))]
        lines += ['---', '', '<!-- qmd:auto:start id="main" sourceHash="a" -->', '## Summary',
                  'fact from ' + name, '<!-- qmd:auto:end -->', '']
        if folder.startswith('.'):
            path = self.wiki / folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('\n'.join(lines), encoding='utf-8')
            return path
        return self.project.publish_card_text(folder + '/' + name, '\n'.join(lines))

    def run_lifecycle(self, selected='default'):
        bound = self.selected if selected == 'default' else selected
        with patch.object(wiki_selected_laya, 'selected', return_value=bound), \
             patch.object(wiki_selected_laya, 'recheck'), \
             patch.object(wiki_selected_laya, 'request_sync', return_value=True) as sync, \
             patch.object(wiki_selected_laya, 'request_compile') as compile_wake:
            result = lifecycle.run(str(self.root))
        return result, sync.call_count, compile_wake.call_count

    def queue_path(self):
        return self.root / '.memvane/compile/source-queue.jsonl'

    def queue_rows(self):
        from tests.support.queue_files import pending_text
        return [json.loads(line) for line in pending_text(self.queue_path()).splitlines() if line.strip()]

    def archived(self):
        return sorted((self.root / '.memvane/compile/retired-wiki').glob('*.md'))

    def test_missing_source_retires_card_and_wakes_laya_sync(self):
        gone = self.revision('gone.md', b'old body')
        card = self.card('gone-card.md', [gone])
        old = card.read_bytes()
        result, syncs, _ = self.run_lifecycle()
        self.assertFalse(card.exists())
        self.assertEqual(result['retired'], 1)
        self.assertGreaterEqual(syncs, 1)
        self.assertEqual([path.read_bytes() for path in self.archived()], [old])
        self.assertIn('RETIRE source_missing', self.log.read_text())

    def test_changed_hash_enqueues_regeneration_and_keeps_card(self):
        self.source('a.md', b'first')
        rev = self.revision('a.md')
        card = self.card('a-card.md', [rev])
        self.source('a.md', b'second edit')
        result, syncs, compile_wakes = self.run_lifecycle()
        self.assertTrue(card.exists())
        rows = self.queue_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['source']['path'], 'docs/a.md')
        self.assertEqual(rows[0]['contentRevision'], hashlib.sha256(b'second edit').hexdigest())
        self.assertNotIn('sourceDelete', rows[0])
        self.assertEqual(result['enqueued'], 1)
        self.assertEqual(syncs, 0)
        self.assertEqual(compile_wakes, 1)

    def test_unproven_card_without_source_revisions_is_preserved(self):
        from memvane.wiki.pipeline import api as pipeline
        card = self.card('legacy.md', provenance=False)
        before = card.read_bytes()
        # Even when a machine card has a positive card_image record, UNPROVEN lacks source-absence proof.
        owned_text = before.decode('utf-8').replace('Legacy', 'Legacy Owned')
        owned_card = self.wiki / 'concepts/legacy-owned.md'
        outcome = pipeline.publish_card(
            self.root, self.wiki, 'concepts/legacy-owned.md', owned_text, expected_target_sha=None)
        self.assertEqual(outcome.state, 'published')
        result, syncs, _ = self.run_lifecycle()
        self.assertTrue(card.exists())
        self.assertEqual(card.read_bytes(), before)
        self.assertTrue(owned_card.exists())
        self.assertEqual(owned_card.read_text(encoding='utf-8'), owned_text)
        self.assertEqual((result['retired'], result['undecidable'], syncs), (0, 2, 0))
        self.assertEqual(self.archived(), [])
        preview = lifecycle.dry_run(str(self.root))
        self.assertEqual(preview['counts']['retire'], 0)
        self.assertEqual(preview['counts']['undecidable'], 2)
        self.assertEqual(preview['undecidableReasons'].get('unproven_no_source_absence_proof'), 2)
        self.assertEqual((preview['guard']['wouldDelete'], preview['guard']['noSourceCards']), (0, 2))

    def test_unchanged_card_is_kept(self):
        self.source('same.md', b'stable')
        card = self.card('same-card.md', [self.revision('same.md')])
        before = card.read_bytes()
        result, syncs, compile_wakes = self.run_lifecycle()
        self.assertEqual(card.read_bytes(), before)
        self.assertEqual(result['kept'], 1)
        self.assertEqual((result['retired'], syncs, compile_wakes), (0, 0, 0))
        self.assertEqual(self.queue_rows(), [])

    def test_manual_and_unsafe_cards_are_untouched(self):
        human_missing = self.card('human.md', [self.revision('gone.md', b'x')], created_by='human')
        human_unproven = self.card('human-legacy.md', created_by='human', provenance=False)
        hidden = self.card('hidden.md', provenance=False, folder='.drafts')
        outside = self.home / 'outside.md'
        outside.write_text('---\ntitle: X\ncreatedBy: qmd-auto-context\n---\n'
                           '<!-- qmd:auto:start id="main" sourceHash="a" -->\nx\n'
                           '<!-- qmd:auto:end -->\n')
        link = self.wiki / 'concepts' / 'link.md'
        link.symlink_to(outside)
        no_block = self.wiki / 'concepts' / 'no-block.md'
        no_block.write_text('---\ntitle: N\ncreatedBy: qmd-auto-context\n---\nhand body\n')
        result, syncs, _ = self.run_lifecycle()
        for path in (human_missing, human_unproven, hidden, no_block):
            self.assertTrue(path.exists(), path)
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.exists())
        self.assertEqual((result['retired'], syncs), (0, 0))

    def test_malformed_provenance_is_kept(self):
        card = self.card('bad.md', raw_revisions='  - {kind: file, path: docs/x.md}')
        result, _, _ = self.run_lifecycle()
        self.assertTrue(card.exists())
        self.assertEqual(result['undecidable'], 1)

    def test_mass_deletion_guard_defers_everything(self):
        self.source('keep.md', b'k')
        self.card('keep.md', [self.revision('keep.md')])
        cards = [self.card(f'm{i}.md', [self.revision(f'gone-{i}.md', b'g')]) for i in range(5)]
        unproven = self.card('legacy.md', provenance=False)
        result, syncs, _ = self.run_lifecycle()
        self.assertTrue(all(card.exists() for card in cards))
        self.assertTrue(unproven.exists())
        self.assertEqual(result['guard'], {'wouldDelete': 5, 'decidedCards': 6, 'missingCards': 5,
                                           'legacyMissingCards': 0, 'unverifiableCards': 0,
                                           'noSourceCards': 1})
        self.assertEqual((result['retired'], syncs), (0, 0))
        self.assertEqual(self.queue_rows(), [])
        self.assertIn('mass-deletion guard', self.log.read_text())

    def test_guard_floor_allows_a_small_wiki_to_retire(self):
        cards = [self.card(f'm{i}.md', [self.revision(f'gone-{i}.md', b'g')]) for i in range(3)]
        result, _, _ = self.run_lifecycle()
        self.assertIsNone(result['guard'])
        self.assertFalse(any(card.exists() for card in cards))

    def test_retire_cap_resumes_next_session(self):
        # 3 missing-source cards stay at the guard floor while exercising MAX_RETIRE_PER_RUN.
        cards = [self.card(f'u{i:02d}.md', [self.revision(f'gone-{i:02d}.md', b'old')]) for i in range(3)]
        with patch.object(lifecycle, 'MAX_RETIRE_PER_RUN', 2):
            first, _, _ = self.run_lifecycle()
            self.assertEqual(first['retired'], 2)
            second, _, _ = self.run_lifecycle()
        self.assertEqual(second['retired'], 1)
        self.assertFalse(any(card.exists() for card in cards))

    def frontmatter_revisions(self, card):
        from memvane.wiki.card import api as recall
        text = card.read_text(encoding='utf-8')
        return recall.frontmatter_source_revisions(text.split('\n---', 1)[0])

    def test_legacy_card_with_existing_sources_is_backfilled_not_deleted(self):
        self.source('a.md', b'alpha')
        self.source('b.md', b'beta')
        card = self.card('legacy.md', provenance=False,
                         sources=[('docs/a.md', 'proj-docs'), ('docs/b.md', 'proj-docs')])
        before = card.read_text(encoding='utf-8')
        result, syncs, compile_wakes = self.run_lifecycle()
        self.assertTrue(card.exists())
        self.assertEqual((result['retired'], result['backfilled'], result['enqueued']), (0, 1, 0))
        self.assertEqual((syncs, compile_wakes), (0, 0))
        self.assertEqual(self.archived(), [])
        revisions = self.frontmatter_revisions(card)
        self.assertEqual([(item['path'], item['collection'], item['sha256']) for item in revisions],
                         [('docs/a.md', 'proj-docs', hashlib.sha256(b'alpha').hexdigest()),
                          ('docs/b.md', 'proj-docs', hashlib.sha256(b'beta').hexdigest())])
        # The source revisions and UTC update date are the only changes.
        after = card.read_text(encoding='utf-8')
        added = [line for line in after.split('\n') if line not in before.split('\n')]
        self.assertEqual(added[0], 'sourceRevisions:')
        self.assertTrue(all(line.startswith('  - {kind: "file"') for line in added[1:3]))
        self.assertEqual(added[3], f'updated: {wiki_prune.today().isoformat()}')
        self.assertEqual(len(added), 4)
        self.assertIn('BACKFILL source_revisions', self.log.read_text())
        # Next session: a normal recorded card, kept; an edit then regenerates it.
        second, _, _ = self.run_lifecycle()
        self.assertEqual((second['kept'], second['backfilled'], second['retired']), (1, 0, 0))
        self.source('a.md', b'alpha edited')
        third, _, _ = self.run_lifecycle()
        self.assertEqual(third['enqueued'], 1)
        self.assertTrue(card.exists())

    def test_legacy_card_with_missing_source_is_retired(self):
        card = self.card('legacy-gone.md', provenance=False,
                         sources=[('docs/gone.md', 'proj-docs')])
        old = card.read_bytes()
        result, syncs, _ = self.run_lifecycle()
        self.assertFalse(card.exists())
        self.assertEqual((result['retired'], result['backfilled']), (1, 0))
        self.assertEqual(syncs, 1)
        self.assertEqual([path.read_bytes() for path in self.archived()], [old])
        self.assertIn('RETIRE legacy_source_missing', self.log.read_text())

    def test_legacy_missing_unconfirmed_dir_fsync_recovers_while_unproven_is_preserved(self):
        from memvane.wiki.lifecycle import prune_unlink
        missing = self.card('missing-legacy.md', provenance=False,
                            sources=[('docs/gone.md', 'proj-docs')])
        unproven = self.card('unproven.md', provenance=False)
        old_missing = missing.read_bytes()
        old_unproven = unproven.read_bytes()
        parent_inode = missing.parent.stat().st_ino
        fsync = os.fsync
        failed = set()

        def sync(fd):
            if os.fstat(fd).st_ino == parent_inode:
                if not missing.exists() and missing not in failed:
                    failed.add(missing)
                    raise OSError(errno.EIO, 'after lifecycle unlink')
            return fsync(fd)

        with patch.object(os, 'fsync', sync):
            result, syncs, compile_wakes = self.run_lifecycle()
        self.assertEqual(failed, {missing})
        self.assertFalse(missing.exists())
        self.assertTrue(unproven.exists())
        self.assertEqual(unproven.read_bytes(), old_unproven)
        self.assertEqual((result['retired'], result['undecidable'], syncs, compile_wakes), (1, 1, 1, 0))
        self.assertEqual([p.read_bytes() for p in self.archived()], [old_missing])
        log = self.log.read_text()
        self.assertIn(f'RETIRE legacy_source_missing {missing.relative_to(self.root)} '
                      '(docs/gone.md): retired_unconfirmed', log)
        self.assertIn(f'KEEP unproven {unproven.relative_to(self.root)}', log)
        # Before directory fsync confirmation recovers, receipt is unconfirmed (not in retiredCount).
        self.assertTrue(prune_unlink.has_pending_retire_intents(self.root))
        self.assertEqual(prune_unlink.retirement_counts(self.root),
                         {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1})
        # Next run confirms dir durability, promotes receipt, clears intent, and requests sync once.
        next_run, syncs, _ = self.run_lifecycle()
        self.assertEqual((next_run['retired'], syncs), (0, 1))
        self.assertFalse(prune_unlink.has_pending_retire_intents(self.root))
        self.assertEqual(prune_unlink.retirement_counts(self.root),
                         {'retiredCount': 1, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 0})
        # Steady state: no further retirements or sync wakes.
        settled, syncs, _ = self.run_lifecycle()
        self.assertEqual((settled['retired'], syncs), (0, 0))

    def test_legacy_card_with_partly_missing_sources_is_kept(self):
        self.source('live.md', b'live')
        card = self.card('legacy-shared.md', provenance=False,
                         sources=[('docs/live.md', 'proj-docs'), ('docs/gone.md', 'proj-docs')])
        before = card.read_bytes()
        result, _, _ = self.run_lifecycle()
        self.assertEqual(card.read_bytes(), before)
        self.assertEqual((result['retired'], result['backfilled'], result['undecidable']), (0, 0, 1))
        self.assertIn('legacy_partial_missing', self.log.read_text())

    def test_session_only_and_empty_unproven_legacy_cards_both_survive(self):
        empty = self.card('empty.md', provenance=False, sources=[])
        session = self.card('session.md', provenance=False,
                            sources=['{kind: "session", path: "", collection: ""}'])
        result, _, _ = self.run_lifecycle()
        self.assertTrue(empty.exists())
        self.assertTrue(session.exists())
        self.assertEqual((result['retired'], result['undecidable']), (0, 1))

    def test_session_cards_do_not_block_regeneration_or_real_deletion(self):
        self.source('changed.md', b'before')
        changed = self.card('changed.md', [self.revision('changed.md')])
        missing = self.card('gone.md', [self.revision('gone.md', b'deleted')])
        self.source('changed.md', b'after')
        sessions = [self.card(f'session-{i}.md', provenance=False,
                             sources=['{kind: "session", ref: "session:local"}'])
                    for i in range(4)]
        before = [page.read_bytes() for page in sessions]
        result, _, _ = self.run_lifecycle()
        self.assertIsNone(result['guard'])
        self.assertEqual((result['retired'], result['enqueued']), (1, 1))
        self.assertFalse(missing.exists())
        self.assertTrue(changed.exists())
        self.assertEqual([page.read_bytes() for page in sessions], before)
        self.assertEqual(self.queue_rows()[0]['source']['path'], 'docs/changed.md')

    def test_legacy_card_with_unreadable_sources_is_kept(self):
        card = self.card('block.md', provenance=False,
                         sources=['{kind: "file", path: "docs/a.md", collection: "proj-docs"}',
                                  '{kind: "file", path: "docs/b.md", collection: "proj-docs"'])
        before = card.read_bytes()
        result, _, _ = self.run_lifecycle()
        self.assertEqual(card.read_bytes(), before)
        self.assertEqual((result['retired'], result['undecidable']), (0, 1))

    def test_cross_collection_source_resolves(self):
        other = self.home / 'other-checkout'
        (other / 'tasks').mkdir(parents=True)
        (other / 'tasks/x.md').write_bytes(b'cross')
        self.write_settings(allowRoots=[str(other)])
        # Allowed root, collection name this project does not define.
        absolute = self.card('cross-abs.md', provenance=False,
                             sources=[(str(other / 'tasks/x.md'), 'service-engineering')])
        # Root-relative path under a stale collection name (renamed collection).
        self.source('plot.md', b'plot')
        renamed = self.card('renamed.md', provenance=False, sources=[('docs/plot.md', 'old-plot')])
        # A foreign collection whose path is absent here may live in another
        # checkout: never provably gone.
        foreign = self.card('foreign.md', provenance=False,
                            sources=[('tasks/elsewhere.md', 'service-engineering')])
        result, _, _ = self.run_lifecycle()
        self.assertEqual((result['backfilled'], result['retired'], result['undecidable']), (2, 0, 1))
        self.assertEqual([(item['path'], item['collection'])
                          for item in self.frontmatter_revisions(absolute)],
                         [(str(other / 'tasks/x.md'), 'service-engineering')])
        self.assertEqual([(item['path'], item['collection'])
                          for item in self.frontmatter_revisions(renamed)],
                         [('docs/plot.md', 'old-plot')])
        self.assertTrue(foreign.exists())
        self.assertEqual(self.frontmatter_revisions(foreign), [])
        self.assertIn('source_foreign_collection', self.log.read_text())
        # The backfilled cross-root card is then judged like any recorded card.
        second, _, _ = self.run_lifecycle()
        self.assertEqual((second['kept'], second['retired']), (2, 0))

    def test_renamed_raw_label_missing_source_is_decidable(self):
        # A raw collection renamed (rccar-docs -> rccar): the old label resolves
        # by path under the current raw root, so a gone source is provably gone.
        renamed = self.card('renamed-gone.md', provenance=False,
                            sources=[('docs/gone.md', 'old-docs')])
        # An unknown label whose path is outside every raw root stays undecidable.
        foreign = self.card('foreign-gone.md', provenance=False,
                            sources=[('tasks/gone.md', 'old-docs')])
        result, _, _ = self.run_lifecycle()
        self.assertFalse(renamed.exists())
        self.assertTrue(foreign.exists())
        self.assertEqual((result['retired'], result['undecidable']), (1, 1))
        self.assertIn('source_foreign_collection', self.log.read_text())

    def test_unproven_legacy_cards_are_preserved_and_excluded_from_would_delete(self):
        self.source('keep.md', b'k')
        self.card('keep.md', [self.revision('keep.md')])
        cards = [self.card(f'n{i}.md', provenance=False) for i in range(4)]
        result, syncs, _ = self.run_lifecycle()
        self.assertTrue(all(card.exists() for card in cards))
        self.assertIsNone(result['guard'])
        self.assertEqual((result['retired'], result['undecidable'], syncs), (0, 4, 0))
        self.assertEqual(self.archived(), [])

    def test_guard_does_not_count_backfillable_legacy_cards(self):
        for i in range(6):
            self.source(f's{i}.md', f'body {i}'.encode())
        cards = [self.card(f'l{i}.md', provenance=False, sources=[(f'docs/s{i}.md', 'proj-docs')])
                 for i in range(6)]
        result, _, _ = self.run_lifecycle()
        self.assertIsNone(result['guard'])
        self.assertTrue(all(card.exists() for card in cards))
        self.assertEqual((result['backfilled'], result['retired']), (6, 0))

    def test_guard_defers_backfill_too(self):
        self.source('a.md', b'a')
        legacy = self.card('legacy.md', provenance=False, sources=[('docs/a.md', 'proj-docs')])
        before = legacy.read_bytes()
        for i in range(4):
            self.card(f'g{i}.md', provenance=False, sources=[(f'docs/gone-{i}.md', 'proj-docs')])
        result, _, _ = self.run_lifecycle()
        self.assertEqual(result['guard']['legacyMissingCards'], 4)
        self.assertEqual((result['backfilled'], result['retired']), (0, 0))
        self.assertEqual(legacy.read_bytes(), before)

    def test_backfill_cap_converges_across_sessions(self):
        cards = []
        for i in range(3):
            self.source(f'c{i}.md', f'c{i}'.encode())
            cards.append(self.card(f'c{i}.md', provenance=False,
                                   sources=[(f'docs/c{i}.md', 'proj-docs')]))
        with patch.object(lifecycle, 'MAX_BACKFILL_PER_RUN', 2):
            first, _, _ = self.run_lifecycle()
            second, _, _ = self.run_lifecycle()
            third, _, _ = self.run_lifecycle()
        self.assertEqual((first['backfilled'], second['backfilled'], third['backfilled']), (2, 1, 0))
        self.assertEqual(third['kept'], 3)
        self.assertTrue(all(self.frontmatter_revisions(card) for card in cards))

    def test_backfill_refuses_bytes_changed_after_judgement(self):
        from memvane.wiki.lifecycle import wiki_source_retire
        self.source('a.md', b'a')
        card = self.card('raced.md', provenance=False, sources=[('docs/a.md', 'proj-docs')])
        judged = card.read_text(encoding='utf-8')
        edited = judged.replace('fact from', 'human edit from')
        card.write_text(edited, encoding='utf-8')
        revisions = [{'kind': 'file', 'path': 'docs/a.md', 'collection': 'proj-docs',
                      'sha256': hashlib.sha256(b'a').hexdigest(), 'size': 1, 'mtimeNs': 1}]
        outcome = wiki_source_retire.record_source_revisions(
            self.root, self.wiki, None, card, judged, revisions)
        self.assertEqual(outcome, 'changed')
        self.assertEqual(card.read_text(encoding='utf-8'), edited)

    def test_dry_run_reports_states_and_writes_nothing(self):
        self.source('same.md', b'same')
        self.card('keep.md', [self.revision('same.md')])
        self.source('edit.md', b'v1')
        self.card('changed.md', [self.revision('edit.md')])
        self.source('edit.md', b'v2')
        self.card('missing.md', [self.revision('gone.md', b'g')])
        self.source('legacy.md', b'l')
        self.card('backfill.md', provenance=False, sources=[('docs/legacy.md', 'proj-docs')])
        self.card('legacy-gone.md', provenance=False, sources=[('docs/lg.md', 'proj-docs')])
        self.card('nosource.md', provenance=False)
        self.card('foreign.md', provenance=False, sources=[('x/y.md', 'elsewhere')])
        self.card('human.md', provenance=False, created_by='human')

        def tree():
            base = self.home
            return {str(path): (path.stat().st_mtime_ns, path.stat().st_size)
                    for path in base.rglob('*') if path.is_file()}
        before = tree()
        with patch.object(wiki_selected_laya, 'selected', side_effect=AssertionError('route')):
            report = lifecycle.dry_run(str(self.root))
        self.assertEqual(tree(), before)
        self.assertFalse(self.log.exists())
        self.assertEqual(report['counts'], {'keep': 1, 'changed': 1, 'backfill': 1, 'missing': 1,
                                            'legacyMissing': 1, 'retire': 0, 'undecidable': 2,
                                            'manual': 1})
        self.assertEqual(report['undecidableReasons'], {
            'source_foreign_collection': 1,
            'unproven_no_source_absence_proof': 1,
        })
        self.assertEqual(report['guard'], {'wouldDelete': 2, 'decidedCards': 5, 'missingCards': 1,
                                           'legacyMissingCards': 1, 'unverifiableCards': 0,
                                           'noSourceCards': 1, 'tripped': False})

    def test_window_rotates_across_sessions(self):
        cards = [self.card(f'w{i}.md', [self.revision(f'gone-w{i}.md', b'old')]) for i in range(3)]
        with patch.dict(os.environ, {'QMD_SOURCE_SCAN_MAX': '2'}):
            first, _, _ = self.run_lifecycle()
            self.assertEqual((first['examined'], first['retired']), (2, 2))
            second, _, _ = self.run_lifecycle()
        self.assertEqual(second['retired'], 1)
        self.assertFalse(any(card.exists() for card in cards))

    def test_runs_are_idempotent(self):
        self.source('a.md', b'first')
        rev = self.revision('a.md')
        card = self.card('a-card.md', [rev])
        gone = self.card('gone.md', [self.revision('gone.md', b'old')])
        self.source('a.md', b'second edit')
        first, _, _ = self.run_lifecycle()
        self.assertEqual((first['retired'], first['enqueued']), (1, 1))
        archive = self.archived()
        # Same queue still live: no duplicate row.
        second, syncs, _ = self.run_lifecycle()
        self.assertEqual(len(self.queue_rows()), 1)
        self.assertEqual((second['retired'], second['enqueued'], syncs), (0, 0, 0))
        # Worker drained the queue but the card still records the old hash: the
        # same revision is not enqueued again.
        from tests.support.queue_files import replace_queue
        replace_queue(self.queue_path(), [])
        third, _, _ = self.run_lifecycle()
        self.assertEqual((third['enqueued'], self.queue_rows()), (0, []))
        self.assertTrue(card.exists())
        self.assertFalse(gone.exists())
        self.assertEqual(self.archived(), archive)
        # A newer edit is a new revision and is enqueued.
        self.source('a.md', b'third edit')
        fourth, _, _ = self.run_lifecycle()
        self.assertEqual(fourth['enqueued'], 1)

    def test_fresh_sibling_does_not_reset_a_stale_card_refresh(self):
        self.source('a.md', b'first')
        stale = self.card('a-stale.md', [self.revision('a.md')])
        self.source('a.md', b'second edit')
        fresh = self.card('a-fresh.md', [self.revision('a.md')])
        first, _, _ = self.run_lifecycle()
        self.assertEqual(first['enqueued'], 1)
        from tests.support.queue_files import replace_queue
        replace_queue(self.queue_path(), [])
        second, _, _ = self.run_lifecycle()
        self.assertEqual((second['enqueued'], self.queue_rows()), (0, []))
        self.assertTrue(stale.exists() and fresh.exists())

    def test_card_byte_cap_matches_the_retire_helper(self):
        from memvane.wiki.lifecycle import wiki_source_retire
        self.assertEqual(lifecycle.MAX_CARD_BYTES, wiki_source_retire.MAX_CARD_BYTES)

    def test_a_wiki_over_the_old_card_ceiling_is_judged_and_retires(self):
        # 2,049 cards used to skip the whole run (``MAX_CARDS`` 2,048); no card count stops it now.
        self.source('live.md', b'live')
        live = self.revision('live.md')
        for index in range(2_049):
            self.card(f'live-{index:04}.md', [live])
        gone = self.card('gone-card.md', [self.revision('gone.md', b'old body')])
        result, syncs, _ = self.run_lifecycle()
        self.assertEqual((result['cards'], result['judged'], result['retired']), (2_050, 2_050, 1))
        self.assertFalse(gone.exists())
        self.assertGreaterEqual(syncs, 1)
        self.assertNotIn('SKIP', self.log.read_text())

    def test_a_run_past_its_deadline_resumes_retirement_with_a_fresh_budget(self):
        gone = [self.card(f'gone-{index}.md', [self.revision(f'gone-{index}.md', b'old')])
                for index in range(4)]
        self.source('keep.md', b'live')
        for index in range(12):
            self.card(f'keep-{index}.md', [self.revision('keep.md')])
        with patch.object(lifecycle_types, 'RUN_SECONDS', -1.0):
            expired, _, _ = self.run_lifecycle()
        self.assertEqual((expired['judged'], expired['examined'], expired['retired'], expired['deferred']),
                         (1, 1, 0, 1))
        self.assertTrue(all(card.exists() for card in gone))
        resumed, _, _ = self.run_lifecycle()
        self.assertEqual(resumed['retired'], 4)
        self.assertEqual([card.exists() for card in gone], [False] * 4)

    def test_partial_mass_delete_census_never_retires_and_resumes(self):
        cards = [self.card(f'gone-{index}.md', provenance=False,
                           sources=[(f'docs/gone-{index}.md', 'proj-docs')])
                 for index in range(5)]
        preview = lifecycle.dry_run(str(self.root))
        self.assertTrue(preview['guard']['tripped'])
        self.assertEqual(preview['guard']['wouldDelete'], 5)
        real_inspect = lifecycle.inspect_card
        inspected = []
        for count in range(1, 6):
            first = []

            def inspect(page, *args, **kwargs):
                first.append(page.name)
                return real_inspect(page, *args, **kwargs)

            clock = SimpleNamespace(monotonic=lambda: 181.0 if first else 0.0, time=lifecycle.time.time)
            with patch.object(lifecycle, 'time', clock), patch.object(lifecycle, 'inspect_card', side_effect=inspect):
                result, _, _ = self.run_lifecycle()
            self.assertEqual(result['retired'], 0)
            self.assertEqual(sum(card.exists() for card in cards), 5)
            inspected.extend(first)
            self.assertEqual(len(set(inspected)), count)
        self.assertEqual((result['guard']['decidedCards'], result['guard']['wouldDelete']), (5, 5))

    def test_a_deadline_inside_the_window_resumes_at_the_next_card(self):
        from memvane.wiki.lifecycle import types as lifecycle_types
        self.source('a.md', b'first')
        rev = self.revision('a.md')
        cards = [self.card(f'c-{index}.md', [rev]) for index in range(3)]
        self.source('a.md', b'second')
        cursors = []
        with patch.object(lifecycle_types, 'RUN_SECONDS', -1.0):
            for _ in range(3):
                self.run_lifecycle()
                state = json.loads(next(self.state.glob('*-wiki-lifecycle.json')).read_text())
                cursors.append(state['cursor'])
        self.assertEqual(cursors, ['concepts/c-0.md', 'concepts/c-1.md', 'concepts/c-2.md'])
        self.assertTrue(all(card.exists() for card in cards))

    def test_shared_card_with_live_source_hands_off_to_compile_worker(self):
        self.source('live.md', b'live')
        card = self.card('shared.md', [self.revision('gone.md', b'old'), self.revision('live.md')])
        result, _, _ = self.run_lifecycle()
        self.assertTrue(card.exists())
        rows = self.queue_rows()
        self.assertEqual([(row['source']['path'], row.get('sourceDelete')) for row in rows],
                         [('docs/gone.md', True)])
        self.assertEqual(rows[0]['contentRevision'], hashlib.sha256(b'old').hexdigest())
        self.assertEqual(result['retired'], 0)

    def test_legacy_route_and_kill_switch_do_not_act(self):
        card = self.card('legacy.md', [self.revision('gone-legacy.md', b'old')])
        result, syncs, _ = self.run_lifecycle(selected=None)
        self.assertTrue(card.exists())
        self.assertEqual((result['route'], result['ineligibleMeasured'], syncs),
                         ('legacy', True, 0))
        self.write_settings({**COMPILE, 'sourceScan': {'enabled': False}})
        result, _, _ = self.run_lifecycle()
        self.assertTrue(card.exists())
        self.assertEqual(result['examined'], 0)

    def test_regeneration_without_session_start_consent_is_not_enqueued(self):
        self.write_settings({'mode': 'auto-wiki', 'triggers': ['post_tool_source']})
        self.source('a.md', b'first')
        self.card('a-card.md', [self.revision('a.md')])
        self.source('a.md', b'edited')
        result, _, _ = self.run_lifecycle()
        self.assertEqual((result['enqueued'], self.queue_rows()), (0, []))
        self.assertIn('ENQUEUE compile_disabled', self.log.read_text())
        # Without a recorded enqueue the next consenting run still refreshes it.
        self.write_settings()
        result, _, _ = self.run_lifecycle()
        self.assertEqual(result['enqueued'], 1)

    def test_minimal_settings_regenerate_without_trigger_consent(self):
        use_config(self, self.project, expanded(self.project))
        decision = dict(self.selected[0])
        decision['collections'] = [
            {'name': self.project.raw_name, 'role': 'raw', 'sourceRoot': str(self.root)},
            {'name': self.project.wiki_name, 'role': 'wiki', 'sourceRoot': str(self.wiki)},
        ]
        decision['collectionRoots'] = {item['name']: item['sourceRoot']
                                       for item in decision['collections']}
        self.selected = (decision, self.selected[1])
        self.source('a.md', b'first')
        rev = self.revision('a.md')
        rev['collection'] = self.project.raw_name
        card = self.card('a-card.md', [rev])
        self.source('a.md', b'edited')
        result, _, compile_wakes = self.run_lifecycle()
        rows = self.queue_rows()
        self.assertEqual((result['enqueued'], len(rows), compile_wakes), (1, 1, 1))
        self.assertEqual(rows[0]['source']['path'], 'docs/a.md')
        self.assertEqual(rows[0]['contentRevision'], hashlib.sha256(b'edited').hexdigest())
        self.assertTrue(card.exists())

    def test_unverifiable_card_guard_and_dry_run_count_actual_writer_card(self):
        # Actual publish_card writer produces a machine-owned generated card whose broken
        # sourceRevisions name a permanently absent source -> unverifiableCards == 1.
        self.source('gone.md', b'gone')
        rev = self.revision('gone.md')
        broken_line = json.dumps({'kind': 'file', 'path': rev['path'],
                                  'collection': rev['collection'], 'sha256': 'broken'})
        card = self.card('broken.md', sources=[('docs/gone.md', 'proj-docs')],
                         raw_revisions='  - ' + broken_line)
        (self.root / 'docs/gone.md').unlink()
        report = lifecycle.dry_run(str(self.root))
        self.assertEqual(report['counts'], {'keep': 0, 'changed': 0, 'backfill': 0, 'missing': 0,
                                            'legacyMissing': 0, 'retire': 1, 'undecidable': 0,
                                            'manual': 0})
        self.assertEqual(report['guard'], {'wouldDelete': 1, 'decidedCards': 1, 'missingCards': 0,
                                           'legacyMissingCards': 0, 'unverifiableCards': 1,
                                           'noSourceCards': 0, 'tripped': False})
        # Combined with 3 missing cards, guard trips with exact additive counts including unverifiableCards=1.
        for i in range(3):
            self.card(f'm{i}.md', [self.revision(f'gone-{i}.md', b'g')])
        result, _, _ = self.run_lifecycle()
        self.assertTrue(card.exists())
        self.assertEqual(result['guard'], {'wouldDelete': 4, 'decidedCards': 4, 'missingCards': 3,
                                           'legacyMissingCards': 0, 'unverifiableCards': 1,
                                           'noSourceCards': 0})

    def _machine_card_text(self, project, title: str, sources=(), *, status: str = 'generated',
                           raw_revisions: list[str] | None = None, extra_tail: str = '') -> str:
        from memvane.wiki.card import api as wiki_card
        rev_lines = raw_revisions if raw_revisions is not None else wiki_card.dump_source_revisions(
            [project.revision(p) for p in sources]
        )
        rev_block = ('sourceRevisions:\n' + ''.join(f'  - {line}\n' for line in rev_lines)) if rev_lines else ''
        source_hash = hashlib.sha256(('|'.join(rev_lines) or title).encode('utf-8')).hexdigest()
        return (
            f'---\ntitle: "{title}"\nstatus: {status}\ncreatedBy: memvane\n'
            f'triggers: [post_tool_source]\n'
            f'{rev_block}---\n'
            f'<!-- qmd:auto:start id="main" sourceHash="{source_hash}" -->\n'
            f'# {title}\n\nFact from source.\n<!-- qmd:auto:end -->\n'
            f'{extra_tail}'
        )

    def test_unverifiable_card_regenerates_when_source_live_and_retires_when_impossible(self):
        from tests.support.project import make_project
        from tests.support.settings_fake import expanded

        proj = make_project(self.home, git=False, dirname='unverifiable-inspect')
        root = proj.root.resolve()
        wiki = root / '.memvane/wiki'
        cfg = expanded(proj, compile={'semanticDedup': {'enabled': False}})
        live_note = proj.write_note('docs/live.md', 'Live source.\n')
        allow = [root]
        known = lifecycle.known_collections(cfg)

        corrupt_live = self._machine_card_text(
            proj, 'Corrupt Live',
            raw_revisions=[json.dumps({'kind': 'file', 'path': 'docs/live.md', 'collection': proj.raw_name,
                                       'sha256': 'broken-short-hash'})],
        )
        card_live = wiki / 'concepts/corrupt-live.md'
        card_live.parent.mkdir(parents=True, exist_ok=True)
        card_live.write_text(corrupt_live, encoding='utf-8')
        info_live = lifecycle.inspect_card(card_live, root, allow, known)
        self.assertEqual(info_live['state'], lifecycle.REGENERATE_UNVERIFIABLE)
        self.assertEqual([s[0]['path'] for s in info_live['present']], [live_note.relative_to(root).as_posix()])

        corrupt_gone = self._machine_card_text(
            proj, 'Corrupt Gone',
            raw_revisions=[json.dumps({'kind': 'file', 'path': 'docs/deleted.md', 'collection': proj.raw_name,
                                       'sha256': 'broken-short-hash'})],
        )
        card_gone = wiki / 'concepts/corrupt-gone.md'
        card_gone.write_text(corrupt_gone, encoding='utf-8')
        info_gone = lifecycle.inspect_card(card_gone, root, allow, known)
        self.assertEqual(info_gone['state'], lifecycle.UNVERIFIABLE)

        empty_rev = self._machine_card_text(proj, 'Empty Rev', raw_revisions=[]).replace('---\n<!--', 'sourceRevisions: []\n---\n<!--')
        card_empty = wiki / 'concepts/empty-rev.md'
        card_empty.write_text(empty_rev, encoding='utf-8')
        self.assertEqual(lifecycle.inspect_card(card_empty, root, allow, known)['state'], lifecycle.UNDECIDABLE)

        junk_rev = self._machine_card_text(proj, 'Junk Rev', raw_revisions=['not-a-mapping'])
        card_junk = wiki / 'concepts/junk-rev.md'
        card_junk.write_text(junk_rev, encoding='utf-8')
        self.assertEqual(lifecycle.inspect_card(card_junk, root, allow, known)['state'], lifecycle.UNDECIDABLE)

        skip_trunc = self._machine_card_text(proj, 'Skip Trunc', raw_revisions=['{kind: file, path: private/secret.md, sha256:'])
        card_skip = wiki / 'concepts/skip-trunc.md'
        card_skip.write_text(skip_trunc, encoding='utf-8')
        self.assertIsNone(lifecycle.inspect_card(card_skip, root, allow, known, skip_paths=('private/',)))

        corrupt_human = self._machine_card_text(
            proj, 'Corrupt Human',
            raw_revisions=[json.dumps({'kind': 'file', 'path': 'docs/deleted.md', 'collection': proj.raw_name,
                                       'sha256': 'broken-short-hash'})],
            extra_tail='\nHuman note preserved.\n',
        )
        card_human = wiki / 'concepts/corrupt-human.md'
        card_human.write_text(corrupt_human, encoding='utf-8')
        info_human = lifecycle.inspect_card(card_human, root, allow, known)
        self.assertEqual(info_human['state'], lifecycle.UNDECIDABLE)
        self.assertNotIn(info_human['state'], lifecycle.DELETING)

        infos = {'concepts/corrupt-gone.md': info_gone}
        lifecycle.hold_unproved_ownership(
            infos, wiki,
            image_matches=lambda _p, _t: True,
            strict_image_matches=lambda _p, _t: False,
        )
        self.assertEqual(infos['concepts/corrupt-gone.md']['state'], lifecycle.HELD)
        self.assertEqual(infos['concepts/corrupt-gone.md']['reason'], 'card_image_unproved')
        verdict = lifecycle.guard_verdict({'concepts/corrupt-gone.md': infos['concepts/corrupt-gone.md']})
        self.assertEqual((verdict['wouldDelete'], verdict['unverifiableCards']), (1, 1))

    def test_real_main_route_s4_fail_close_preserves_excluded_mixed_human_worktree_and_retires_only_unrecoverable(self):
        from unittest import mock
        from memvane.wiki.lifecycle import wiki_source_retire
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify
        from memvane.wiki.workspace import api as workspace
        from tests.support.install_builder import build_install
        from tests.support.project import make_project

        proj = make_project(self.home, name='s4proj', dirname='s4proj', git=True, skip_paths=[])
        root = proj.root.resolve()
        wiki = root / '.memvane/wiki'

        def publish_corrupt(name: str, rel_sources: list[str], extra_spans: str = '') -> Path:
            notes = [proj.write_note(src, f'{src} body.\n') for src in rel_sources]
            revs = [proj.revision(note) for note in notes]
            text = self._machine_card_text(proj, name.title(), notes)
            image = text.encode('utf-8')
            target_path = f'.memvane/wiki/concepts/{name}.md'
            sources = [{k: r[k] for k in ('kind', 'collection', 'path')} for r in revs]
            job = {
                'ts': '2026-07-04T00:00:00Z', 'kind': 'review', 'targetPath': target_path,
                'expectedTargetHash': hashlib.sha256(image).hexdigest(),
                'sources': sources, 'sourceRevisions': revs, 'authoritativeSources': sources,
                'sourceHash': 's4', 'engine': 'claude', 'trigger': 'post_tool_source',
            }
            manifest = {
                'action': 'created', 'targetPath': target_path, 'sourceHash': 's4',
                'status': 'generated', 'engine': 'claude',
            }
            with workspace.card_write_lock(root), workspace.mutation_lock(root):
                ok = verify.publish_first_card(root, wiki, job, image, review=True, manifest=manifest)
            self.assertTrue(ok)
            card = wiki / f'concepts/{name}.md'
            old_bytes = card.read_bytes()
            corrupted = old_bytes.decode('utf-8')
            for r in revs:
                corrupted = corrupted.replace(r['sha256'], 'broken-short-hash')
            if extra_spans:
                corrupted = corrupted.replace('\n---\n', f'\nsourceSpans:\n{extra_spans}\n---\n', 1)
            outcome = pipeline.publish_card(
                root, wiki, f'concepts/{name}.md', corrupted,
                expected_target_sha=hashlib.sha256(old_bytes).hexdigest(),
            )
            self.assertEqual(outcome.state, 'published')
            return card

        c_skip = publish_corrupt('corrupt-skip', ['private/secret.md'])
        c_mixed = publish_corrupt('corrupt-mixed', ['docs/live.md', 'private/secret.md'])
        span_line = '  - {path: "private/secret.md", startLine: 1, endLine: 1, sourceSha256: "' + 'a' * 64 + '", spanSha256: "' + 'b' * 64 + '"}'
        c_span = publish_corrupt('corrupt-span', ['docs/gone-span.md'], extra_spans=span_line)
        c_live = publish_corrupt('corrupt-live', ['docs/live.md'])
        c_gone = publish_corrupt('corrupt-gone', ['docs/gone.md'])
        c_human = publish_corrupt('corrupt-human', ['docs/gone-human.md'])
        c_human.write_text(c_human.read_text(encoding='utf-8') + '\nHuman edit preserved.\n', encoding='utf-8')
        c_ext = proj.publish_card_text(
            'concepts/corrupt-ext.md',
            self._machine_card_text(
                proj, 'Corrupt Ext',
                raw_revisions=[json.dumps({'kind': 'file', 'path': '../outside.md',
                                           'collection': proj.raw_name, 'sha256': 'broken'})],
            ),
        )
        proj.commit('initial cards and sources')
        for gone_rel in ('docs/gone.md', 'docs/gone-span.md', 'docs/gone-human.md', 'private/secret.md'):
            (root / gone_rel).unlink()
        proj.write_settings(skip_paths=['private/'])
        self.assertEqual(json.loads(proj.settings_path.read_text(encoding='utf-8'))['skipPaths'], ['private/'])
        proj.commit('delete sources and enable private skipPaths')
        wt = proj.linked_worktree('wt-s4', 'feature-s4')
        build_install(self, proj, install_id='7' * 32)
        self.assertEqual(workspace.selected(root)[0]['recallSettings']['skipPaths'], ['private/'])

        wt_res = lifecycle.run(str(wt.root))
        self.assertEqual((wt_res['route'], wt_res['retired']), ('worktree', 0))

        with mock.patch.object(workspace, 'request_sync', return_value=True), \
                mock.patch.object(workspace, 'request_compile'):
            res = lifecycle.run(str(root))
        self.assertEqual(res['route'], 'selected')
        self.assertTrue(c_skip.exists(), 'corrupt skipPaths card must be preserved')
        self.assertTrue(c_mixed.exists(), 'corrupt mixed-source card with skipPaths must be preserved')
        self.assertTrue(c_span.exists(), 'corrupt card with excluded sourceSpans must be preserved')
        self.assertTrue(c_human.exists(), 'human-edited card must be preserved')
        self.assertTrue(c_ext.exists(), 'external-source card must be preserved')
        self.assertTrue(c_live.exists(), 'recoverable live-source card must stay and regenerate')
        self.assertGreaterEqual(res['enqueued'], 1)
        self.assertFalse(c_gone.exists(), 'unrecoverable non-excluded machine card should retire')
        self.assertEqual(res['retired'], 1)
        archived = list((root / '.memvane/compile/retired-wiki').rglob('*.md'))
        self.assertEqual(len(archived), 1)

        proj.write_settings(skip_paths=[])
        self.assertEqual(json.loads(proj.settings_path.read_text(encoding='utf-8'))['skipPaths'], [])
        proj.commit('temporarily remove skipPaths')
        bound_before = workspace.selected(root)
        self.assertEqual(bound_before[0]['recallSettings']['skipPaths'], [])
        proj.write_settings(skip_paths=['private/'])
        self.assertEqual(json.loads(proj.settings_path.read_text(encoding='utf-8'))['skipPaths'], ['private/'])
        with self.assertRaises(ValueError):
            wiki_source_retire.retire_card(
                root, wiki, bound_before, c_skip, c_skip.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
            )
        self.assertTrue(c_skip.exists())
        with mock.patch.object(workspace, 'recheck'):
            outcome = wiki_source_retire.retire_card(
                root, wiki, bound_before, c_skip, c_skip.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
            )
        self.assertEqual(outcome, 'blocked')
        self.assertTrue(c_skip.exists())

        for label, mutate in (
            ('corrupt_json', lambda p: p.write_text('{not valid json', encoding='utf-8')),
            ('invalid_skip_type', lambda p: p.write_text('{"name":"s4proj","skipPaths":"private/"}', encoding='utf-8')),
            ('missing_settings', lambda p: p.unlink()),
        ):
            with self.subTest(race=label):
                mutate(proj.settings_path)
                with self.assertRaises(ValueError):
                    wiki_source_retire.retire_card(
                        root, wiki, bound_before, c_skip, c_skip.read_text(encoding='utf-8'),
                        'lifecycle:unverifiable_card', strict_ownership=True,
                    )
                self.assertTrue(c_skip.exists())
                with mock.patch.object(workspace, 'recheck'):
                    outcome = wiki_source_retire.retire_card(
                        root, wiki, bound_before, c_skip, c_skip.read_text(encoding='utf-8'),
                        'lifecycle:unverifiable_card', strict_ownership=True,
                    )
                self.assertEqual(outcome, 'blocked')
                self.assertTrue(c_skip.exists())

        proj.write_settings(skip_paths=['private/'])
        bound_valid = workspace.selected(root)
        self.assertEqual(bound_valid[0]['recallSettings']['skipPaths'], ['private/'])
        rel_root = Path(os.path.relpath(root, os.getcwd()))
        self.assertEqual(wiki_source_retire._effective_skip_paths(rel_root, bound_valid), ('private/',))
        self.assertEqual(wiki_source_retire._effective_skip_paths(root, None), ('private/',))
        legacy_dir = self.tmp / 'legacy-retire-settings'
        (legacy_dir / '.memvane').mkdir(parents=True)
        self.assertEqual(wiki_source_retire._effective_skip_paths(legacy_dir, None), ())
        (legacy_dir / '.memvane/settings.json').write_text('{"collections": ["raw"]}\n', encoding='utf-8')
        self.assertEqual(wiki_source_retire._effective_skip_paths(legacy_dir, None), ())
        (legacy_dir / '.memvane/settings.json').write_text('{corrupt', encoding='utf-8')
        self.assertIsNone(wiki_source_retire._effective_skip_paths(legacy_dir, None))
