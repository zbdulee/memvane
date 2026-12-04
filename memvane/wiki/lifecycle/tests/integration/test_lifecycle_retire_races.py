"""Regression tests for UNVERIFIABLE and source-delete retirement races, safe detach/rollback, and receipts."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from unittest import mock

from memvane.wiki.card import api as wiki_card
from memvane.wiki.lifecycle import prune_unlink, wiki_lifecycle, wiki_source_retire
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project

AUTO_MARKER = '<!-- qmd:auto:start id="main" sourceHash="abc123" -->\nGenerated fact.\n<!-- qmd:auto:end -->\n'


class LifecycleRetireRaces(FixtureCase):
    def _prepare_unverifiable(self, name: str = 'alpha', *, extra_cards: int = 0):
        project = make_project(self.home, name=f'retire-{name}', dirname=f'retire-{name}', git=True)
        root = project.root.resolve()
        wiki = root / '.memvane/wiki'

        def make_broken_card(stem: str):
            src = project.write_note(f'docs/{stem}.md', f'{stem} source body.\n')
            rev = project.revision(src)
            rev_lines = ''.join('  - ' + line + '\n' for line in wiki_card.dump_source_revisions([rev]))
            initial_text = (
                f'---\ntitle: "{stem.title()}"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
                f'triggers:\n  - post_tool_source\nsourceRevisions:\n{rev_lines}---\n{AUTO_MARKER}'
            )
            card = project.publish_card_text(f'concepts/{stem}.md', initial_text)
            raw = card.read_bytes()
            broken = raw.decode('utf-8').replace(rev['sha256'], 'broken-short-hash')
            published = pipeline.publish_card(
                root, wiki, f'concepts/{stem}.md', broken,
                expected_target_sha=hashlib.sha256(raw).hexdigest(),
            )
            self.assertEqual(published.state, 'published')
            return card, src, src.read_bytes()

        primary = make_broken_card(name)
        extras = [make_broken_card(f'extra-{idx}') for idx in range(extra_cards)]
        # Keep enough healthy live cards so the 25% mass-deletion guard does not hold valid retirements.
        live_src = project.write_note('docs/live.md', 'always live\n')
        for idx in range(max(5, (1 + extra_cards) * 4)):
            project.publish_card(
                f'concepts/live-{idx:02d}.md', title=f'Live {idx}', body=AUTO_MARKER,
                sources=(live_src,), status='verified', created_by='qmd-auto-context',
            )
        project.commit('add sources and machine-owned unverifiable cards')
        for _, src, _ in [primary, *extras]:
            src.unlink()
        project.commit('delete backing sources in HEAD lineage')
        build_install(self, project, install_id=hashlib.sha256(name.encode()).hexdigest()[:32])
        return project, root, wiki, primary, extras

    def _run_selected(self, root):
        env = {'QMD_SYNC_STATE_DIR': str(self.home / 'scan-state'),
               'QMD_WIKI_LIFECYCLE_LOG': str(self.home / 'lifecycle.log')}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(workspace, 'request_sync', return_value=True), \
                mock.patch.object(workspace, 'request_compile'):
            return wiki_lifecycle.run(str(root))

    def test_unverifiable_source_restore_before_after_archive_and_post_detach_preserves_card(self):
        # 1. Source restored immediately before archive_card (red repro from independent review).
        _, root1, _, (card1, src1, orig1), _ = self._prepare_unverifiable('pre-archive')
        real_archive = wiki_source_retire.archive_card

        def restore_before_archive(*args, **kwargs):
            src1.write_bytes(orig1)
            return real_archive(*args, **kwargs)

        with mock.patch.object(wiki_source_retire, 'archive_card', side_effect=restore_before_archive):
            res1 = self._run_selected(root1)
        self.assertEqual((res1['retired'], src1.exists(), card1.exists()), (0, True, True))
        self.assertEqual(prune_unlink.retirement_counts(root1)['retiredCount'], 0)

        # 2. Source restored right after archive_card succeeds (post-archive pre-detach).
        _, root2, _, (card2, src2, orig2), _ = self._prepare_unverifiable('post-archive')

        def restore_after_archive(*args, **kwargs):
            ok = real_archive(*args, **kwargs)
            src2.write_bytes(orig2)
            return ok

        with mock.patch.object(wiki_source_retire, 'archive_card', side_effect=restore_after_archive):
            res2 = self._run_selected(root2)
        self.assertEqual((res2['retired'], src2.exists(), card2.exists()), (0, True, True))
        counts2 = prune_unlink.retirement_counts(root2)
        self.assertEqual((counts2['retiredCount'], counts2['retiredUnconfirmedCount']), (0, 1))

        # 3. Source restored after atomic detach rename -> rolled back temp -> live.
        _, root3, _, (card3, src3, orig3), _ = self._prepare_unverifiable('post-detach')
        real_move = prune_unlink._move_retire

        def restore_after_detach(source, target):
            synced = real_move(source, target)
            src3.write_bytes(orig3)
            return synced

        with mock.patch.object(prune_unlink, '_move_retire', side_effect=restore_after_detach):
            res3 = self._run_selected(root3)
        self.assertEqual((res3['retired'], src3.exists(), card3.exists()), (0, True, True))
        counts3 = prune_unlink.retirement_counts(root3)
        self.assertEqual((counts3['retiredCount'], counts3['retiredUnconfirmedCount']), (0, 1))

    def test_user_edit_during_archive_or_before_detach_never_unlinks_edited_bytes(self):
        # 1. User appends text during archive_card (red repro from archive-count review).
        _, root1, _, (card1, _, _), _ = self._prepare_unverifiable('edit-archive')
        real_archive = wiki_source_retire.archive_card
        edited_tail = '\n## User note during archive\nKeep this.\n'

        def edit_during_archive(*args, **kwargs):
            ok = real_archive(*args, **kwargs)
            card1.write_text(card1.read_text(encoding='utf-8') + edited_tail, encoding='utf-8')
            return ok

        with mock.patch.object(wiki_source_retire, 'archive_card', side_effect=edit_during_archive):
            res1 = self._run_selected(root1)
        self.assertEqual((res1['retired'], card1.exists()), (0, True))
        self.assertIn('User note during archive', card1.read_text(encoding='utf-8'))
        counts1 = prune_unlink.retirement_counts(root1)
        self.assertEqual((counts1['retiredCount'], counts1['retiredUnconfirmedCount']), (0, 1))

        # 2. Same-length external replacement right before detach rename -> rolled back intact.
        _, root2, _, (card2, _, _), _ = self._prepare_unverifiable('edit-detach')
        original_text = card2.read_text(encoding='utf-8')
        replacement_text = original_text.replace('Generated fact.', 'User edit text.')
        self.assertEqual(len(original_text), len(replacement_text))
        real_move = prune_unlink._move_retire

        def replace_before_detach(source, target):
            tmp = source.with_name('.editor-save.tmp')
            tmp.write_text(replacement_text, encoding='utf-8')
            os.replace(tmp, source)
            return real_move(source, target)

        with mock.patch.object(prune_unlink, '_move_retire', side_effect=replace_before_detach):
            res2 = self._run_selected(root2)
        self.assertEqual((res2['retired'], card2.exists()), (0, True))
        self.assertEqual(card2.read_text(encoding='utf-8'), replacement_text)
        counts2 = prune_unlink.retirement_counts(root2)
        self.assertEqual((counts2['retiredCount'], counts2['retiredUnconfirmedCount']), (0, 1))

    def test_head_move_skip_paths_corrupt_settings_and_temp_source_error_hold_while_control_retires(self):
        real_archive = wiki_source_retire.archive_card

        # 1. HEAD moves during archive_card -> held, active card kept.
        proj_h, root_h, _, (card_h, _, _), _ = self._prepare_unverifiable('head-race')

        def move_head_after_archive(*args, **kwargs):
            ok = real_archive(*args, **kwargs)
            proj_h.write_note('docs/other.md', 'new commit\n')
            proj_h.commit('advance HEAD mid-archive')
            return ok

        with mock.patch.object(wiki_source_retire, 'archive_card', side_effect=move_head_after_archive):
            res_h = self._run_selected(root_h)
        self.assertEqual((res_h['retired'], card_h.exists()), (0, True))
        self.assertEqual(prune_unlink.retirement_counts(root_h)['retiredCount'], 0)

        # 2. skipPaths added mid-archive -> blocked/deferred, active card kept.
        proj_s, root_s, _, (card_s, _, _), _ = self._prepare_unverifiable('skip-race')

        def add_skip_after_archive(*args, **kwargs):
            ok = real_archive(*args, **kwargs)
            proj_s.write_settings(skip_paths=['docs/'])
            return ok

        with mock.patch.object(wiki_source_retire, 'archive_card', side_effect=add_skip_after_archive):
            res_s = self._run_selected(root_s)
        self.assertEqual((res_s['retired'], card_s.exists()), (0, True))
        self.assertEqual(prune_unlink.retirement_counts(root_s)['retiredCount'], 0)

        # 3. Settings corrupted mid-archive -> blocked/deferred, active card kept.
        proj_c, root_c, _, (card_c, _, _), _ = self._prepare_unverifiable('corrupt-race')

        def corrupt_settings_after_archive(*args, **kwargs):
            ok = real_archive(*args, **kwargs)
            proj_c.settings_path.write_text('{corrupt json', encoding='utf-8')
            return ok

        with mock.patch.object(wiki_source_retire, 'archive_card', side_effect=corrupt_settings_after_archive):
            res_c = self._run_selected(root_c)
        self.assertEqual((res_c['retired'], card_c.exists()), (0, True))
        self.assertEqual(prune_unlink.retirement_counts(root_c)['retiredCount'], 0)

        # 4. Temporary source access error during post-archive check -> preserved, never retired.
        _, root_e, _, (card_e, _, _), _ = self._prepare_unverifiable('temp-error')
        real_resolve = wiki_card.resolve_existing_source
        archived_flag = [False]

        def mark_archived(*args, **kwargs):
            archived_flag[0] = True
            return real_archive(*args, **kwargs)

        def flaky_resolve(path, root, allow_roots):
            if archived_flag[0]:
                return None, 'unreadable'
            return real_resolve(path, root, allow_roots)

        with mock.patch.object(wiki_source_retire, 'archive_card', side_effect=mark_archived), \
                mock.patch.object(wiki_card, 'resolve_existing_source', side_effect=flaky_resolve):
            res_e = self._run_selected(root_e)
        self.assertEqual((res_e['retired'], card_e.exists()), (0, True))
        self.assertEqual(prune_unlink.retirement_counts(root_e)['retiredCount'], 0)

        # 5. Control group: permanently absent source + pure machine-owned card auto-retires cleanly.
        _, root_ok, _, (card_ok, _, _), _ = self._prepare_unverifiable('control-ok')
        res_ok = self._run_selected(root_ok)
        self.assertEqual((res_ok['retired'], card_ok.exists()), (1, False))
        counts_ok = prune_unlink.retirement_counts(root_ok)
        self.assertEqual(counts_ok, {'retiredCount': 1, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 0})

    def test_single_fixture_counts_completed_cap_recoveries_and_legacy_excluding_archive_only(self):
        project, root, wiki, primary, extras = self._prepare_unverifiable('combined', extra_cards=4)

        # Cap retirements at 2 per run: 2 complete with durable receipts, rest remain pending.
        with mock.patch.object(wiki_lifecycle, 'MAX_RETIRE_PER_RUN', 2):
            capped = self._run_selected(root)
        self.assertEqual(capped['retired'], 2)
        self.assertTrue(capped['incomplete'])
        self.assertEqual(capped['incompleteReason'], 'retire_cap')
        self.assertTrue(capped['progressed'])

        # Inject 1 archive-only failure on an active healthy card.
        active = wiki / 'concepts/live-00.md'
        self.assertTrue(wiki_card.archive_card(root, active, active.read_text(encoding='utf-8'), 'archive-only'))

        # Inject 1 interrupted prepared detach intent -> recovery rolls back active card.
        rollback_card = wiki / 'concepts/live-01.md'
        rollback_data = rollback_card.read_bytes()
        rollback_ino = rollback_card.lstat().st_ino
        rollback_text = rollback_data.decode('utf-8')
        self.assertTrue(wiki_card.archive_card(root, rollback_card, rollback_text, 'prepared-crash'))
        rb_temp_name = '.retire-' + 'a' * 32 + '.tmp'
        rb_temp = rollback_card.with_name(rb_temp_name)
        prune_unlink._move(rollback_card, rb_temp)
        rb_digest = prune_unlink.archive_digest(root, rollback_card, rollback_text, 'prepared-crash')
        self.assertTrue(prune_unlink._save_retire_intent(root, {
            'targetPath': rollback_card.relative_to(root).as_posix(),
            'tempName': rb_temp_name, 'cardSha': hashlib.sha256(rollback_data).hexdigest(),
            'inode': rollback_ino, 'archiveDigest': rb_digest, 'proofHash': 'prepared-crash',
            'reason': 'prepared-crash', 'state': 'prepared',
        }))

        # Inject 1 interrupted committed detach intent -> recovery cleans temp and keeps receipt.
        committed_card = extras[-1][0]
        self.assertTrue(committed_card.exists())
        comm_data = committed_card.read_bytes()
        comm_ino = committed_card.lstat().st_ino
        comm_text = comm_data.decode('utf-8')
        self.assertTrue(wiki_card.archive_card(root, committed_card, comm_text, 'committed-crash'))
        cm_temp_name = '.retire-' + 'b' * 32 + '.tmp'
        cm_temp = committed_card.with_name(cm_temp_name)
        prune_unlink._move(committed_card, cm_temp)
        cm_digest = prune_unlink.archive_digest(root, committed_card, comm_text, 'committed-crash')
        cm_intent = {
            'targetPath': committed_card.relative_to(root).as_posix(),
            'tempName': cm_temp_name, 'cardSha': hashlib.sha256(comm_data).hexdigest(),
            'inode': comm_ino, 'archiveDigest': cm_digest, 'proofHash': 'committed-crash',
            'reason': 'committed-crash', 'state': 'prepared',
        }
        self.assertTrue(prune_unlink._save_retire_intent(root, cm_intent))
        self.assertTrue(prune_unlink._commit_retire_receipt(root, cm_intent))

        # Inject 1 legacy v1.1.12 completed archive pair (active card absent, no receipt) + 1 orphan .md.
        retired_dir = root / '.memvane/compile/retired-wiki'
        leg_rel = '.memvane/wiki/concepts/legacy-v1112.md'
        leg_body = '# legacy card\n'
        leg_proof = 'legacy-deleted'
        leg_digest = hashlib.sha256((leg_rel + '\0' + leg_proof + '\0' + leg_body).encode()).hexdigest()
        (retired_dir / f'{leg_digest}.md').write_text(leg_body, encoding='utf-8')
        (retired_dir / f'{leg_digest}.json').write_text(
            json.dumps({'path': leg_rel, 'proofHash': leg_proof}, sort_keys=True), encoding='utf-8')
        (retired_dir / 'orphan-unproved.md').write_text('# orphan\n', encoding='utf-8')

        # Run recovery directly: prepared rolls back (card restored), committed cleans temp.
        bound = workspace.selected(root)
        recovered = prune_unlink.recover_retirements(root, wiki, bound, lambda _msg: None)
        self.assertEqual(recovered, 1)
        self.assertTrue(rollback_card.exists())
        self.assertFalse(rb_temp.exists())
        self.assertFalse(committed_card.exists())
        self.assertFalse(cm_temp.exists())

        # Counts: 2 capped + 1 committed recovery = 3 confirmed retiredCount;
        # 1 archive-only + 1 prepared rollback + 1 receiptless legacy archive + 1 orphan = 4 unconfirmed copies.
        counts = prune_unlink.retirement_counts(root)
        self.assertEqual(counts['retiredCount'], 3)
        self.assertEqual(counts['retiredUnconfirmedCount'], 4)
        self.assertEqual(counts['retiredArchiveCount'], 7)

    def test_unconfirmed_directory_fsync_counts_as_unconfirmed_until_recovered(self):
        _, root, wiki, (card, _, _), _ = self._prepare_unverifiable('dir-fsync-unconfirmed')
        bound = workspace.selected(root)
        # Force post-unlink directory fsync failure during real retirement.
        with mock.patch.object(prune_unlink, 'fsync_dir', side_effect=OSError('dir fsync failed')):
            outcome = wiki_source_retire.retire_card(
                root, wiki, bound, card, card.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
            )
        self.assertEqual(outcome, 'retired_unconfirmed')
        self.assertFalse(card.exists())
        self.assertTrue(prune_unlink.has_pending_retire_intents(root))
        # Must NOT count as completed retirement while directory durability is unconfirmed.
        self.assertEqual(prune_unlink.retirement_counts(root),
                         {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1})

        # Recovery confirms directory fsync and promotes receipt to confirmed.
        recovered = prune_unlink.recover_retirements(root, wiki, bound, lambda _msg: None)
        self.assertEqual(recovered, 1)
        self.assertFalse(prune_unlink.has_pending_retire_intents(root))
        self.assertEqual(prune_unlink.retirement_counts(root),
                         {'retiredCount': 1, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 0})

        # Power-loss rollback case: unconfirmed receipt + live card still intact -> abort, do not confirm.
        _, root2, wiki2, (card2, _, _), _ = self._prepare_unverifiable('dir-fsync-rollback')
        bound2 = workspace.selected(root2)
        orig_data = card2.read_bytes()
        orig_text = orig_data.decode('utf-8')
        orig_ino = card2.lstat().st_ino
        self.assertTrue(wiki_card.archive_card(root2, card2, orig_text, 'power-loss-test'))
        digest2 = prune_unlink.archive_digest(root2, card2, orig_text, 'power-loss-test')
        intent2 = {
            'targetPath': card2.relative_to(root2).as_posix(),
            'tempName': '.retire-' + 'c' * 32 + '.tmp',
            'cardSha': hashlib.sha256(orig_data).hexdigest(), 'inode': orig_ino,
            'archiveDigest': digest2, 'proofHash': 'power-loss-test',
            'reason': 'power-loss-test', 'state': 'prepared',
        }
        self.assertTrue(prune_unlink._save_retire_intent(root2, intent2))
        self.assertTrue(prune_unlink._commit_retire_receipt(root2, intent2))
        self.assertEqual(prune_unlink.retirement_counts(root2),
                         {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1})
        self.assertEqual(prune_unlink.recover_retirements(root2, wiki2, bound2, lambda _msg: None), 0)
        self.assertTrue(card2.exists())
        self.assertFalse(prune_unlink.has_pending_retire_intents(root2))
        self.assertEqual(prune_unlink.retirement_counts(root2),
                         {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1})

    def test_unreadable_ledger_never_promotes_unconfirmed_archive_and_preserves_legacy_fallback(self):
        import sqlite3

        _, root, wiki, (card, _, _), _ = self._prepare_unverifiable('ledger-unreadable-unconfirmed')
        bound = workspace.selected(root)
        # Real writer stops with unconfirmed receipt + pending intent after dir fsync failure.
        with mock.patch.object(prune_unlink, 'fsync_dir', side_effect=OSError('dir fsync failed')):
            outcome = wiki_source_retire.retire_card(
                root, wiki, bound, card, card.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
            )
        self.assertEqual(outcome, 'retired_unconfirmed')
        self.assertFalse(card.exists())
        expected_unconfirmed = {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1}
        self.assertEqual(prune_unlink.retirement_counts(root), expected_unconfirmed)

        # Ledger open errors (SQLite busy/locked, PermissionError) must NOT fall back to legacy proof.
        for err in (sqlite3.OperationalError('database is locked'), PermissionError('ledger denied')):
            with mock.patch.object(prune_unlink.pipeline, 'open_pipeline', side_effect=err):
                self.assertEqual(prune_unlink.retirement_counts(root), expected_unconfirmed)

        # Corrupt retirement metadata JSON in pipeline_meta must NOT fall back to legacy proof.
        with pipeline.open_pipeline(root) as store:
            saved_receipts = store.meta_get(prune_unlink.RETIRE_RECEIPTS_KEY)
            store.meta_set(prune_unlink.RETIRE_RECEIPTS_KEY, '{corrupt-json')
        try:
            self.assertEqual(prune_unlink.retirement_counts(root), expected_unconfirmed)
        finally:
            with pipeline.open_pipeline(root) as store:
                store.meta_set(prune_unlink.RETIRE_RECEIPTS_KEY, saved_receipts or '{}')

        # Corrupt SQLite file bytes on disk must NOT fall back to legacy proof.
        db_path = pipeline.pipeline_db_path(root)
        saved_db = db_path.read_bytes()
        try:
            db_path.write_bytes(b'corrupted-sqlite-bytes')
            self.assertEqual(prune_unlink.retirement_counts(root), expected_unconfirmed)
        finally:
            db_path.write_bytes(saved_db)

        # Recovery confirms receipt -> promotes cleanly to confirmed retirement.
        self.assertEqual(prune_unlink.recover_retirements(root, wiki, bound, lambda _msg: None), 1)
        self.assertEqual(prune_unlink.retirement_counts(root),
                         {'retiredCount': 1, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 0})

        # Interrupted prepared detach (active card detached to .retire-*.tmp, no receipt yet) stays unconfirmed.
        _, root_prep, wiki_prep, (card_prep, _, _), _ = self._prepare_unverifiable('prepared-detach-unconfirmed')
        prep_data = card_prep.read_bytes()
        prep_text = prep_data.decode('utf-8')
        prep_ino = card_prep.lstat().st_ino
        self.assertTrue(wiki_card.archive_card(root_prep, card_prep, prep_text, 'prepared-proof'))
        prep_digest = prune_unlink.archive_digest(root_prep, card_prep, prep_text, 'prepared-proof')
        prep_temp = card_prep.with_name('.retire-' + 'd' * 32 + '.tmp')
        self.assertTrue(prune_unlink._save_retire_intent(root_prep, {
            'targetPath': card_prep.relative_to(root_prep).as_posix(),
            'tempName': prep_temp.name, 'cardSha': hashlib.sha256(prep_data).hexdigest(),
            'inode': prep_ino, 'archiveDigest': prep_digest, 'proofHash': 'prepared-proof',
            'reason': 'prepared-proof', 'state': 'prepared',
        }))
        card_prep.rename(prep_temp)
        self.assertEqual(prune_unlink.retirement_counts(root_prep), expected_unconfirmed)

        # Receiptless legacy archive (active card absent) stays preserved in retired-wiki/ as unconfirmed
        # whether the ledger is readable, busy/unreadable, or absent; only confirmed receipts count as retired.
        _, root_leg, _wiki_leg, (card_leg, _, _), _ = self._prepare_unverifiable('legacy-absent-ledger')
        leg_text = card_leg.read_text(encoding='utf-8')
        leg_rel = card_leg.relative_to(root_leg).as_posix()
        self.assertTrue(wiki_card.archive_card(root_leg, card_leg, leg_text, 'legacy-proof'))
        leg_digest = prune_unlink.archive_digest(root_leg, card_leg, leg_text, 'legacy-proof')
        card_leg.unlink()
        # Even with a retired line in state_root/events.jsonl and active card absent, no confirmed receipt -> unconfirmed.
        state_root = self.tmp / 'legacy-state-root'
        state_root.mkdir(parents=True, exist_ok=True)
        (state_root / 'events.jsonl').write_text(
            json.dumps({'event': 'wiki', 'outcome': 'retired', 'path': leg_rel.removeprefix('.memvane/wiki/')}) + '\n',
            encoding='utf-8',
        )
        self.assertEqual(prune_unlink.retirement_counts(root_leg, state_root=state_root), expected_unconfirmed)
        with mock.patch.object(prune_unlink.pipeline, 'open_pipeline',
                               side_effect=sqlite3.OperationalError('db busy')):
            self.assertEqual(prune_unlink.retirement_counts(root_leg, state_root=state_root), expected_unconfirmed)
        # Pre-state confirmed receipt (dict without explicit state key) IS counted as confirmed.
        with pipeline.open_pipeline(root_leg) as store:
            store.meta_set(prune_unlink.RETIRE_RECEIPTS_KEY, json.dumps({
                leg_digest: {'path': leg_rel, 'proofHash': 'legacy-proof', 'retiredAt': 1},
            }))
        self.assertEqual(prune_unlink.retirement_counts(root_leg, state_root=state_root),
                         {'retiredCount': 1, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 0})
        # Truly absent ledger (pre-ledger release) has no confirmed receipt -> archive preserved as unconfirmed.
        for suffix in ('', '-wal', '-shm'):
            p = Path(str(pipeline.pipeline_db_path(root_leg)) + suffix)
            p.unlink(missing_ok=True)
        self.assertEqual(prune_unlink.retirement_counts(root_leg, state_root=state_root), expected_unconfirmed)

    def test_retirement_counts_never_overcounts_when_interleaved_with_real_retire_card_and_recovery(self):
        # 1. Interleave real retire_card (dir fsync fails -> retired_unconfirmed) between scan and ledger read.
        _, root_u, wiki_u, (card_u, _, _), _ = self._prepare_unverifiable('interleave-unconfirmed')
        bound_u = workspace.selected(root_u)
        real_scan = prune_unlink._scan_retired_markdown

        def scan_then_retire_unconfirmed(main_root):
            before_scan = real_scan(main_root)
            with mock.patch.object(prune_unlink, 'fsync_dir', side_effect=OSError('dir fsync failed')):
                outcome = wiki_source_retire.retire_card(
                    root_u, wiki_u, bound_u, card_u, card_u.read_text(encoding='utf-8'),
                    'lifecycle:unverifiable_card', strict_ownership=True,
                )
            self.assertEqual(outcome, 'retired_unconfirmed')
            self.assertFalse(card_u.exists())
            return before_scan

        with mock.patch.object(prune_unlink, '_scan_retired_markdown', side_effect=scan_then_retire_unconfirmed):
            counts_after_scan = prune_unlink.retirement_counts(root_u)
        self.assertEqual(counts_after_scan, {'retiredCount': 0, 'retiredArchiveCount': 0, 'retiredUnconfirmedCount': 0})
        self.assertEqual(prune_unlink.retirement_counts(root_u),
                         {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1})

        # Recovery interleaved: count stays 0 right before _confirm_retire_receipt commits, becomes 1 after.
        observed_before_confirm = []
        real_confirm = prune_unlink._confirm_retire_receipt

        def observe_before_confirm(r, intent):
            observed_before_confirm.append(prune_unlink.retirement_counts(r))
            return real_confirm(r, intent)

        with mock.patch.object(prune_unlink, '_confirm_retire_receipt', side_effect=observe_before_confirm):
            self.assertEqual(prune_unlink.recover_retirements(root_u, wiki_u, bound_u, lambda _msg: None), 1)
        self.assertEqual(observed_before_confirm,
                         [{'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1}])
        self.assertEqual(prune_unlink.retirement_counts(root_u),
                         {'retiredCount': 1, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 0})

        # 2. Interleave during real retire_card that detaches (live card absent!) then rolls back in post_detach.
        _, root_rb, wiki_rb, (card_rb, _, _), _ = self._prepare_unverifiable('interleave-rollback')
        bound_rb = workspace.selected(root_rb)
        observed_rb = []
        real_archive = wiki_source_retire.archive_card

        def archive_then_observe(*args, **kwargs):
            ok = real_archive(*args, **kwargs)
            self.assertTrue(ok)
            # Archive exists on disk before _save_retire_intent runs; must not count as retired.
            observed_rb.append(('post_archive', prune_unlink.retirement_counts(root_rb)))
            return ok

        def rollback_with_observation(stage):
            if stage == 'post_detach':
                if card_rb.exists():
                    # First post_check runs before detach: let detach proceed to test live-card absence.
                    observed_rb.append(('pre_detach_check', prune_unlink.retirement_counts(root_rb)))
                    return None
                # Second post_check runs after _move_retire: live card is absent at live path!
                self.assertFalse(card_rb.exists())
                observed_rb.append(('post_detach', prune_unlink.retirement_counts(root_rb)))
                return 'source_reappeared'
            return None

        with mock.patch.object(wiki_source_retire, 'archive_card', side_effect=archive_then_observe):
            rb_outcome = wiki_source_retire.retire_card(
                root_rb, wiki_rb, bound_rb, card_rb, card_rb.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
                verify_before_detach=rollback_with_observation,
            )
        self.assertEqual(rb_outcome, 'source_reappeared')
        self.assertTrue(card_rb.exists())
        expected_unconfirmed = {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1}
        self.assertEqual(observed_rb, [
            ('post_archive', expected_unconfirmed),
            ('pre_detach_check', expected_unconfirmed),
            ('post_detach', expected_unconfirmed),
        ])
        self.assertEqual(prune_unlink.retirement_counts(root_rb), expected_unconfirmed)

        # 3. Interleave during real normal retire_card: 0 until _confirm_retire_receipt commits, 1 only after.
        _, root_ok, wiki_ok, (card_ok, _, _), _ = self._prepare_unverifiable('interleave-normal')
        bound_ok = workspace.selected(root_ok)
        observed_ok = []

        def ok_stage_observer(stage):
            if stage == 'post_detach' and not card_ok.exists():
                observed_ok.append(('post_detach', prune_unlink.retirement_counts(root_ok)))
            return None

        def confirm_observer(r, intent):
            observed_ok.append(('pre_confirm', prune_unlink.retirement_counts(r)))
            ok = real_confirm(r, intent)
            observed_ok.append(('post_confirm', prune_unlink.retirement_counts(r)))
            return ok

        with mock.patch.object(prune_unlink, '_confirm_retire_receipt', side_effect=confirm_observer):
            ok_outcome = wiki_source_retire.retire_card(
                root_ok, wiki_ok, bound_ok, card_ok, card_ok.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
                verify_before_detach=ok_stage_observer,
            )
        self.assertEqual(ok_outcome, 'retired')
        self.assertEqual(observed_ok, [
            ('post_detach', expected_unconfirmed),
            ('pre_confirm', expected_unconfirmed),
            ('post_confirm', {'retiredCount': 1, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 0}),
        ])

        # 4. Normal retire_card completing between _scan_retired_markdown and _load_retirement_ledger:
        # receipt really IS confirmed at the ledger snapshot -> retiredCount=1, retiredUnconfirmedCount=0.
        _, root_mid, wiki_mid, (card_mid, _, _), _ = self._prepare_unverifiable('interleave-mid-confirm')
        bound_mid = workspace.selected(root_mid)

        def scan_then_retire_confirmed(main_root):
            before_scan = real_scan(main_root)
            out = wiki_source_retire.retire_card(
                root_mid, wiki_mid, bound_mid, card_mid, card_mid.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
            )
            self.assertEqual(out, 'retired')
            return before_scan

        with mock.patch.object(prune_unlink, '_scan_retired_markdown', side_effect=scan_then_retire_confirmed):
            mid_counts = prune_unlink.retirement_counts(root_mid)
        self.assertEqual(mid_counts, {'retiredCount': 1, 'retiredArchiveCount': 0, 'retiredUnconfirmedCount': 0})
        self.assertEqual(prune_unlink.retirement_counts(root_mid),
                         {'retiredCount': 1, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 0})
