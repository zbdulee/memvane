"""Source discovery journals changed revisions until an accepted grant drains them."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from memvane.wiki.intake import wiki_discovery as discovery
from memvane.wiki.workspace import api as workspace, types as workspace_types
from tests.support.case import FixtureCase
from tests.support.queue_files import pending_text
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config
from tests.support.wiki_handoff import released_cursor_writer


class DiscoveryCursor(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root
        self.source = self.project.write_note('docs/note.md', 'initial\n')
        state = self.home / 'state'
        state.mkdir(mode=0o700)
        self.journal = state / 'journal.sqlite'
        self.decision = {'scopeId': 'a' * 32, 'storeIncarnation': 'b' * 32,
                         'installId': 'c' * 32, 'storePath': str(state / 'store.sqlite'),
                         'journalPath': str(self.journal), 'projectRoot': str(self.root),
                         'recallSettings': {'skipPaths': []},
                         'collections': [
                             {'name': self.project.raw_name, 'role': 'raw', 'sourceRoot': str(self.root)},
                             {'name': self.project.wiki_name, 'role': 'wiki', 'sourceRoot': str(self.project.wiki)}],
                         'collectionRoots': {self.project.raw_name: str(self.root),
                                             self.project.wiki_name: str(self.project.wiki)}}
        self.key = self.project.raw_name + '/docs/note.md'
        self.initial = hashlib.sha256(self.source.read_bytes()).hexdigest()
        use_config(self, self.project, expanded(self.project, compile={
            'mode': 'auto-wiki', 'triggers': ['post_sync_source'],
            'extractor': {'builtins': ['codex']}}))

    def drain(self, generation, snapshot, *, bound=None):
        observed = discovery.observe_grants(self.decision)
        try:
            before = self.cursor()
        except discovery.DiscoveryBlocked:
            before = None
        with patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'request_compile'):
            return discovery.drain_after_sync(self.decision, observed, recheck=lambda: None,
                                              view_generation=generation, raw_snapshot=snapshot,
                                              previous_generation=before['baseGen'] if before else None)

    def accept(self):
        grant = discovery.record_grant(self.decision, 'sync', engine='codex')
        self.assertTrue(discovery.activate_grant(self.decision, 'sync', grant))
        return grant

    def observed(self):
        return discovery._raw_snapshot(self.decision, [self.project.raw_name])

    def cursor(self):
        return discovery._read(discovery._paths(self.decision)[0])

    def old_writer(self, action, generation='tag-head'):
        return released_cursor_writer(self, self.decision, action, generation)

    def test_u02_full_discovery_does_not_treat_tag_snapshot_as_an_extraction(self):
        self.old_writer('seed')
        self.assertEqual(self.cursor()['schema'], 'memvane-wiki-discovery-v1')
        snapshot = self.observed()
        self.accept()
        result = self.drain('now', snapshot)
        self.assertEqual((result['mode'], result['cursorReason'], result['queued']), ('full', 'schema', 1))
        self.assertEqual((self.cursor()['schema'], self.cursor()['pending']), (discovery.STATE_SCHEMA, {}))
        self.assertEqual(self.drain('again', snapshot)['pending'], 0)

    def test_u25_released_verify_guard_leaves_the_first_paid_slot_for_the_tail(self):
        self.old_writer('seed')
        release = self.home / 'v1.1.16'
        source = self.source.relative_to(self.root).as_posix()
        tail = 'docs/z-tail.md'
        script = '''
import pathlib, sys
from memvane.wiki.pipeline.api import set_suppression
from memvane.wiki.verify.api import source_body_hash
root, rel = pathlib.Path(sys.argv[1]), sys.argv[2]
digest = source_body_hash((root / rel).read_text())
assert set_suppression(root, 'verify', rel, digest, {'reason': 'inconclusive'})
'''
        subprocess.run([sys.executable, '-Bc', script, str(self.root), source], cwd=release,
                       env={**os.environ, 'PYTHONPATH': str(release)}, check=True, capture_output=True)
        self.project.write_note(tail, 'An unsuppressed revision needs the grant.\n')
        self.journal.touch()
        self.accept()
        with patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            result = self.drain('current', self.observed(), bound=(self.decision, {}))
        self.assertEqual((result['workerFreeKeys'], result['queued'], result['pending']), (1, 1, 0))
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        row, = workspace.read_queue(queue)
        self.assertEqual(row[1]['source']['path'], tail)

    def test_u25_released_supersession_witness_spends_no_slot_while_its_card_is_unchanged(self):
        self.old_writer('seed')
        release = self.home / 'v1.1.16'
        source = self.source.relative_to(self.root).as_posix()
        card = self.project.publish_card('concepts/previous.md', title='Previous', body='An older revision.',
                                         sources=[self.source])
        self.source.write_text('The release already attempted these bytes.\n')
        revision = self.project.revision(self.source)
        script = Path(__file__).resolve().parents[3] / 'compile/tests/tagged_supersession_input.py'
        subprocess.run([sys.executable, '-B', str(script), str(self.root), card.relative_to(self.root).as_posix(),
                        json.dumps(revision)], cwd=release, env={**os.environ, 'PYTHONPATH': str(release)},
                       check=True, capture_output=True)
        self.project.write_note('docs/z-tail.md', 'The paid source comes after the held revision.\n')
        self.journal.touch()
        self.accept()
        with patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            result = self.drain('current', self.observed(), bound=(self.decision, {}))
        self.assertEqual((result['workerFreeKeys'], result['queued'], result['pending']), (1, 1, 0))
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        row, = workspace.read_queue(queue)
        self.assertEqual(row[1]['source']['path'], 'docs/z-tail.md')
        card.write_text(card.read_text() + '\nA different older image.\n')
        discovery._paths(self.decision)[0].unlink()
        self.accept()
        second = self.drain('changed', self.observed(), bound=(self.decision, {}))
        self.assertEqual((second['workerFreeKeys'], second['queued']), (0, 1))
        self.assertCountEqual([phase['source']['path'] for _, phase in workspace.read_queue(queue)],
                              [source, 'docs/z-tail.md'])

    def test_u03_file_rule_filters_the_tag_snapshot_without_touching_the_neighbor(self):
        hidden = 'docs/draft.md'
        self.project.write_note(hidden, 'A filename matched only by the new policy.\n')
        self.decision['recallSettings'] = {'skipPaths': ['/' + hidden]}
        self.old_writer('seed')
        key = self.project.raw_name + '/' + hidden
        self.assertIn(key, self.cursor()['rawSnapshot'])
        self.accept()
        report = self.drain('now', self.observed())
        self.assertEqual((report['rediscoveredRevisions'], report['queued']), (1, 1))
        self.assertNotIn(key, self.cursor()['rawSnapshot'])
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        job, = [record for _raw, record in workspace.read_queue(queue)]
        self.assertEqual(job['source']['path'], 'docs/note.md')

    def test_u04_u05_old_exclusion_is_rediscovered_when_current_policy_allows_it(self):
        self.decision['recallSettings'] = {'skipPaths': ['build']}
        self.project.write_settings(skip_paths=['build'])
        self.old_writer('seed')
        self.project.write_note('rebuild/a.md', 'Tag writer excludes the parent substring.\n')
        acknowledged = self.old_writer('scan_accepted')
        self.assertEqual((acknowledged['queued'], acknowledged['pending']), (0, 0))
        key = self.project.raw_name + '/rebuild/a.md'
        self.assertIn(key, self.cursor()['rawSnapshot'])
        self.accept()
        report = self.drain('now', self.observed())
        self.assertEqual((report['receiptHits'], report['queued']), (0, 2))
        self.assertIn(key, self.cursor()['rawSnapshot'])

    def test_u06_tagged_pending_revision_is_rediscovered_even_if_its_sha_is_known(self):
        self.old_writer('seed')
        self.source.write_text('changed in the release\n')
        self.old_writer('scan')
        expected = self.observed()
        self.assertEqual((self.cursor()['pending'], self.cursor()['rawSnapshot']), (expected, expected))
        self.assertEqual(self.drain('now', expected)['pending'], 1)
        self.accept()
        self.assertEqual(self.drain('now', expected)['queued'], 1)
        self.assertEqual(self.cursor()['pending'], {})
        self.assertEqual(self.drain('again', expected)['pending'], 0)

    def test_u06_release_acknowledged_grant_cannot_admit_a_new_source(self):
        self.old_writer('seed')
        self.source.write_text('Revision observed by the released writer.\n')
        spent = self.old_writer('stop_after_ack')['grant']
        self.assertEqual(self.cursor()['spentGrants'], [spent])
        self.assertIn(spent, discovery.observe_grants(self.decision)['grants']['sync'])
        self.project.write_note('docs/later.md', 'Observed after the released writer exited.\n')
        result = self.drain('upgrade', self.observed())
        self.assertEqual((result['mode'], result.get('queued', 0)), ('full', 0))
        self.assertEqual((result['grantExpiryReason'], result['expiredGrants']), ('grant_expired_on_upgrade', 1))
        self.assertNotIn(spent, discovery.observe_grants(self.decision)['grants']['sync'])
        self.accept()
        self.assertGreater(self.drain('fresh', self.observed())['queued'], 0)

    def test_u06_expiry_uses_the_grant_writer_when_the_cursor_is_missing_or_damaged(self):
        for damaged in (False, True):
            with self.subTest(damaged=damaged):
                old = self.old_writer('grant')['grant']
                cursor = discovery._paths(self.decision)[0]
                if damaged:
                    cursor.write_bytes(b'{')
                else:
                    cursor.unlink(missing_ok=True)
                self.assertIn(old, discovery.observe_grants(self.decision)['grants']['sync'])
                result = self.drain('upgrade', self.observed())
                self.assertEqual((result['expiredGrants'], result.get('queued', 0)), (1, 0))
                self.assertEqual(result['grantExpiryReason'], 'grant_expired_on_upgrade')
                self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])

    def test_u07_edit_after_the_tag_scan_is_rediscovered(self):
        self.old_writer('seed')
        self.assertEqual(self.cursor()['rawSnapshot'], {self.key: self.initial})
        self.source.write_text('changed after the tag exited\n')
        expected = self.observed()
        self.accept()
        self.assertEqual(self.drain('now', expected)['queued'], 1)
        self.assertEqual(self.cursor()['rawSnapshot'], expected)
        self.assertEqual(self.drain('again', expected)['pending'], 0)

    def test_u08_missing_or_damaged_cursor_rediscovery_preserves_raw_files(self):
        cursor = discovery._paths(self.decision)[0]
        self.old_writer('seed')
        old = cursor.read_bytes()
        for label, replacement in (('missing', None), ('state_corrupt', old + b'!')):
            with self.subTest(label=label):
                if replacement is None:
                    cursor.unlink()
                else:
                    cursor.write_bytes(replacement)
                report = self.drain('now', self.observed())
                self.assertEqual((report['mode'], report['cursorReason'], report['pending']),
                                 ('full', label, 1))
                self.assertEqual(self.source.read_bytes(), b'initial\n')
                self.assertEqual(self.cursor()['schema'], discovery.STATE_SCHEMA)
        archive, = cursor.parent.glob(cursor.name + '.damaged-*')
        self.assertEqual(archive.read_bytes(), old + b'!')

    def seed_extractions(self, snapshot, *, outcome='no_candidates'):
        from tests.support.source_receipts import extract_sources

        self.journal.touch()
        extract_sources(self.project, [key.split('/', 1)[1] for key in snapshot], outcome=outcome)

    def test_u26_unrelated_source_changes_do_not_restart_an_unwritable_cursor_sweep(self):
        self.seed_extractions(self.observed())
        self.project.write_note('docs/z1.md', 'Paid source one.\n')
        self.project.write_note('docs/z2.md', 'Paid source two.\n')
        discovery._paths(self.decision)[0].mkdir()
        with patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            self.accept()
            first = self.drain('g1', self.observed(), bound=(self.decision, {}))
            self.assertEqual((first['receiptHits'], first['queued'], first['cursorWrite']), (1, 1, 'retry'))
            self.project.write_note('docs/z3.md', 'Arrives beyond the original end key.\n')
            self.accept()
            second = self.drain('g2', self.observed(), bound=(self.decision, {}))
            self.assertEqual((second['receiptHits'], second['queued'], second['cursorWrite']), (0, 1, 'retry'))
            self.accept()
            third = self.drain('g3', self.observed(), bound=(self.decision, {}))
            self.assertEqual((third['receiptHits'], third['queued']), (1, 1))

    def test_u26_edit_before_the_resumed_key_restarts_the_unwritable_cursor_sweep(self):
        self.seed_extractions(self.observed())
        self.project.write_note('docs/z1.md', 'Paid source one.\n')
        self.project.write_note('docs/z2.md', 'Paid source two.\n')
        blocked = discovery._paths(self.decision)[0]
        blocked.mkdir()
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        with patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            self.accept()
            first = self.drain('g1', self.observed(), bound=(self.decision, {}))
            self.assertEqual((first['receiptHits'], first['queued'], first['cursorWrite']), (1, 1, 'retry'))
            self.source.write_text('Edited after the sweep passed this key.\n')
            blocked.rmdir()
            reports = []
            for turn in range(3):
                self.accept()
                reports.append(self.drain(f'g{turn + 2}', self.observed(), bound=(self.decision, {})))
                if reports[-1]['pending'] == 0:
                    break
        self.assertEqual([report.get('queued', 0) for report in reports], [1, 1])
        self.assertEqual(sorted(phase['source']['path'] for _, phase in workspace.read_queue(queue)),
                         ['docs/note.md', 'docs/z1.md', 'docs/z2.md'])

    def test_u27_unusable_receipt_is_local_to_its_revision(self):
        import sqlite3
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND, source_result_key

        sibling = self.project.write_note('docs/sibling.md', 'Sibling with a valid result.\n')
        self.seed_extractions(self.observed())
        bad = source_result_key(self.project.revision(self.source))
        with sqlite3.connect(pipeline.pipeline_db_path(self.root)) as connection:
            connection.execute("UPDATE suppressions SET payload_json=json_set(payload_json, '$.version', 2) "
                               "WHERE kind=? AND key=?", (SOURCE_EXTRACTION_RESULT_KIND, bad))
        self.project.write_note('docs/new.md', 'No previous extraction.\n')
        self.accept()
        result = self.drain('new', self.observed())
        self.assertEqual((result.get('receiptHits'), result.get('invalidReceipts'), result.get('queued')),
                         (1, 1, 1))
        self.assertTrue(sibling.exists())

    def test_u27_unrelated_wiki_symlink_preserves_the_verified_sources_free_slot(self):
        self.journal.touch()
        self.project.write_card('concepts/note.md', title='Known', body='Known.', sources=[self.source])
        (self.project.wiki / 'broken.md').symlink_to(self.project.wiki / 'absent.md')
        self.project.write_note('docs/tail.md', 'One paid source.\n')
        self.accept()
        with patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            result = self.drain('new', self.observed(), bound=(self.decision, {}))
        self.assertEqual((result.get('workerFreeKeys'), result.get('queued'), result.get('pending')), (1, 1, 0))

    def test_u27_card_being_written_retries_and_a_slow_walk_degrades_to_worker_proofs(self):
        from memvane.wiki.card import api as card
        from memvane.wiki.intake import discovery_policy

        self.journal.touch()
        written = self.project.write_card('concepts/note.md', title='Known', body='Known.', sources=[self.source])
        self.project.write_note('docs/tail.md', 'One paid source.\n')
        original = card.bounded_snapshot

        def racing(path, **kwargs):
            return None if Path(path) == written else original(path, **kwargs)

        self.accept()
        with patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            with patch.object(card, 'bounded_snapshot', side_effect=racing):
                busy = self.drain('racing', self.observed(), bound=(self.decision, {}))
            self.assertEqual((busy['state'], busy['reason']), ('retry', 'card_proof_changed'))
            with patch.object(discovery_policy, 'CARD_PROOF_SECONDS', 0):
                slow = self.drain('slow', self.observed(), bound=(self.decision, {}))
        self.assertEqual((slow['state'], slow['workerFreeKeys'], slow['queued'], slow['pending']),
                         ('pending', 0, 1, 1))
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        self.assertEqual([phase['source']['path'] for _, phase in workspace.read_queue(queue)], ['docs/note.md'])

    def test_s25_s28_receipts_reuse_previously_extracted_directory_on_each_toggle(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND

        for index in range(499):
            self.project.write_note(f'docs/receipt-{index}.md', f'Settled source {index}.\n')
        self.seed_extractions(self.observed())
        for turn in range(2):
            self.decision['recallSettings'] = {'skipPaths': ['docs/']}
            self.assertEqual(self.drain(f'excluded-{turn}', self.observed())['pending'], 0)
            self.decision['recallSettings'] = {'skipPaths': []}
            discovery._paths(self.decision)[0].unlink()
            self.accept()
            result = self.drain(f'included-{turn}', self.observed())
            self.assertEqual((result['mode'], result['rediscoveredRevisions'], result['receiptHits'],
                              result.get('queued', 0), result['pending']), ('full', 500, 500, 0, 0))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.suppressions(SOURCE_EXTRACTION_RESULT_KIND)), 500)
            self.assertEqual(store.queued_jobs('source'), [])

    def test_t40_lagging_current_cursor_rediscovery_uses_receipts_per_revision(self):
        from memvane.wiki.pipeline import api as pipeline

        staying = self.observed()
        self.seed_extractions(staying)
        self.project.write_note('docs/fresh.md', 'A new raw revision.\n')
        snapshot = self.observed()
        discovery.seed_source_snapshot(self.decision, snapshot, generation='stale-head')
        self.accept()
        with patch.object(workspace, 'selected', return_value=(self.decision, {})), \
                patch.object(workspace, 'request_compile'):
            result = discovery.drain_after_sync(
                self.decision, discovery.observe_grants(self.decision), recheck=lambda: None,
                view_generation='next-head', previous_generation='current-head', raw_snapshot=snapshot)
        self.assertEqual((result['mode'], result['cursorReason'], result['rediscoveredRevisions'],
                          result['receiptHits'], result['queued']), ('full', 'lagging', 2, 1, 1))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            job, = store.queued_jobs('source')
        self.assertEqual(job['payload']['source']['path'], 'docs/fresh.md')

    def test_u14_u26_permanent_cursor_write_failure_advances_past_free_pages(self):
        from memvane.wiki.pipeline import api as pipeline

        self.source.unlink()
        for index in range(4):
            self.project.write_note(f'docs/a{index}.md', f'Previously completed revision {index}.\n')
        self.seed_extractions(self.observed())
        self.project.write_note('docs/z1.md', 'Unseen revision.\n')
        self.project.write_note('docs/z2.md', 'Excluded revision.\n')
        self.decision['recallSettings'] = {'skipPaths': ['/docs/z2.md']}
        cursor = discovery._paths(self.decision)[0]
        write = discovery._write

        def prevent_cursor_write(path, state):
            if path == cursor:
                raise OSError('synthetic cursor write failure')
            return write(path, state)

        snapshot = self.observed()
        self.accept()
        with patch.object(discovery, '_write', side_effect=prevent_cursor_write), \
                patch.object(discovery, 'MAX_PENDING', 2):
            reports = [self.drain('same-head', snapshot, bound=(self.decision, {})) for _ in range(3)]
            self.assertFalse(cursor.exists())
            self.assertEqual([row['cursorWrite'] for row in reports], ['retry'] * 3)
            self.assertEqual([row['receiptHits'] for row in reports], [2, 2, 0])
            self.assertEqual([row.get('queued', 0) for row in reports], [0, 0, 1])
            self.accept()
            self.assertEqual(self.drain('same-head', snapshot, bound=(self.decision, {})).get('queued', 0), 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            jobs = store.queued_jobs('source')
        self.assertEqual([job['payload']['source']['path'] for job in jobs], ['docs/z1.md'])

    def test_u28_deleted_branch_scope_drops_progress_and_reuses_receipts(self):
        from memvane.wiki.intake import api as intake
        from memvane.wiki.pipeline import api as pipeline

        self.project.git('init', '-q')
        self.project.write_note('docs/second.md', 'Also processed.\n')
        self.project.git('add', '--', 'docs')
        self.project.git('commit', '-qm', 'shared sources')
        self.project.git('switch', '-qc', 'feature')
        branch = 'refs/heads/feature'
        self.decision['discoveryBranch'] = branch
        key = f'discovery.fullProgress:{self.decision["scopeId"]}:{branch}'
        observed = self.observed()
        self.seed_extractions(observed)
        self.accept()
        with patch.object(discovery, 'MAX_PENDING', 1):
            result = self.drain('feature-head', observed, bound=(self.decision, {}))
        self.assertEqual((result['mode'], result['receiptHits'], result['overflow']), ('full', 1, 1))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            saved = store.meta_get(key)
            self.assertTrue(json.loads(saved)['afterKey'])
            self.assertEqual(store.queued_jobs('source'), [])
        self.project.git('switch', '-q', 'main')
        self.project.git('branch', '-D', 'feature')
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        with patch.object(workspace, 'selected', return_value=(self.decision, {})):
            row = intake.source_record(str(self.source), str(self.root), str(self.root),
                                       discovery._project_config(self.decision), 'codex', trigger='post_sync_source')
        self.assertIsNotNone(row)
        intake.append_source_jobs(queue, [row])
        pipeline.maintain(self.root, wiki_root=self.project.wiki, source_roots=[self.root])
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.meta_get(key), saved)
            self.assertEqual(len(store.claim_jobs('source', os.getpid(), 'fixture-active')), 1)
            store.finish_claim('source', 'fixture-active', [])
        with patch.dict(os.environ, {'PATH': str(self.home / 'no-git')}):
            pipeline.maintain(self.root, wiki_root=self.project.wiki, source_roots=[self.root])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.meta_get(key), saved)
        pipeline.maintain(self.root, wiki_root=self.project.wiki, source_roots=[self.root])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.meta_get(key))
        self.project.git('switch', '-qc', 'feature')
        discovery._paths(self.decision)[0].unlink()
        result = self.drain('feature-restored', observed, bound=(self.decision, {}))
        self.assertEqual((result['mode'], result['receiptHits'], result.get('queued', 0)), ('full', 2, 0))

    def test_t11_t12_first_pass_after_rule_write_recovers_the_queued_sha_once(self):
        discovery.seed_source_snapshot(self.decision, self.observed(), generation='before')
        self.decision['recallSettings'] = {'skipPaths': ['/' + self.source.relative_to(self.root).as_posix()]}
        self.source.write_text('The revision changes during exclusion.\n')
        self.assertEqual(self.drain('excluded', self.observed())['pending'], 0)
        self.assertEqual(self.cursor()['rawSnapshot'], {})
        self.project.write_settings(skip_paths=[])
        self.decision['recallSettings'] = {'skipPaths': []}
        current = self.observed()
        self.accept()
        cursor = discovery._paths(self.decision)[0]
        real_write = discovery._write

        def interrupt_ack(path, state):
            if path == cursor and not state['pending']:
                raise OSError('simulated crash after enqueue')
            return real_write(path, state)

        bound = (self.decision, {})
        with patch.object(discovery, '_write', side_effect=interrupt_ack):
            interrupted = self.drain('included', current, bound=bound)
        self.assertEqual(interrupted['cursorWrite'], 'retry')
        self.assertEqual(self.cursor()['pending'], current)
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        before = pending_text(queue)
        self.assertEqual(json.loads(before)['contentRevision'], current[self.key])
        saved = self.drain('included', current, bound=bound)
        self.assertEqual(saved['pending'], 0)
        self.assertEqual(self.cursor()['rawSnapshot'], current)
        self.assertEqual(pending_text(queue), before)

    def test_t32_invalid_rule_over_the_root_preserves_four_same_sha_inputs(self):
        for index in range(3):
            self.project.write_note(f'docs/unchanged-{index}.md', 'An unchanged previous revision.\n')
        before = self.observed()
        self.seed_extractions(before, outcome='terminal_failure')
        discovery.seed_source_snapshot(self.decision, before, generation='before')
        self.assertEqual(len(before), 4)
        self.decision['recallSettings'] = {'skipPaths': ['*[[:space:]]*']}
        self.assertEqual(self.observed(), {})
        self.accept()
        self.assertEqual(self.drain('uncertain', {})['pending'], 0)
        self.assertEqual(self.cursor()['rawSnapshot'], {})
        self.decision['recallSettings'] = {'skipPaths': []}
        self.accept()
        recovered = self.drain('repaired', self.observed())
        self.assertEqual((recovered['pending'], recovered.get('queued', 0), recovered['receiptHits']), (0, 0, 4))
        self.assertEqual(self.cursor()['rawSnapshot'], before)

    def test_t31_claim_advances_the_cursor_before_the_job_can_be_consumed(self):
        from memvane.wiki.intake.discovery_claim import acknowledge_claim

        discovery.seed_source_snapshot(self.decision, self.observed(), generation='before')
        self.source.write_text('a revision whose compiler returns no candidate\n')
        observed = self.observed()
        self.accept()
        cursor = discovery._paths(self.decision)[0]
        real_write = discovery._write

        def interrupt_ack(path, state):
            if path == cursor and not state['pending']:
                raise OSError('simulated crash before cursor ACK')
            real_write(path, state)

        self.decision['recallSettings'] = {'skipPaths': []}
        bound = (self.decision, {})
        with patch.object(workspace, 'selected', return_value=bound), \
                patch.object(workspace, 'request_compile'), patch.object(discovery, '_write', side_effect=interrupt_ack):
            result = discovery.drain_after_sync(self.decision, discovery.observe_grants(self.decision),
                                                recheck=lambda: None, view_generation='after', raw_snapshot=observed)
        self.assertEqual(result['cursorWrite'], 'retry')

        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        rows = list(workspace.read_queue(queue))
        self.assertEqual(len(rows), 1)
        self.assertEqual(acknowledge_claim(self.decision, rows, recheck=lambda: None), 1)
        self.assertEqual(self.cursor()['pending'], {})
        self.assertEqual(self.cursor()['rawSnapshot'], observed)

        claimed = workspace.claim_queue(queue)
        finished = workspace.read_queue(claimed)
        self.assertEqual(len(finished), 1)
        finished.finish(queue, claimed, [])
        self.assertEqual(self.drain('after', observed)['pending'], 0)
        self.assertFalse(pending_text(queue).strip())

    def test_s09_text_symlink_fails_a_skip_aware_raw_scan_without_changing_cursor(self):
        from memvane.wiki.intake.types import DiscoveryBlocked

        discovery.seed_source_snapshot(self.decision, self.observed(), generation='before-link')
        original = self.cursor()
        (self.source.parent / 'alias.md').symlink_to(self.source)
        self.decision['recallSettings'] = {'skipPaths': ['unrelated/']}
        with self.assertRaisesRegex(DiscoveryBlocked, 'raw_source_stale'):
            self.observed()
        self.assertEqual(self.cursor(), original)

    def test_t33_policy_exclusions_do_not_enter_the_cursor_or_pending_capacity(self):
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='before')
        self.source.write_text('changed\n')
        snapshot = {self.key: hashlib.sha256(self.source.read_bytes()).hexdigest()}
        for sep in ('\x85', '\u2028', '\u2029'):
            path = 'docs/a' + sep + '/note.md'
            data = self.project.write_note(path, 'source\n').read_bytes()
            snapshot[self.project.raw_name + '/' + path] = hashlib.sha256(data).hexdigest()
        with patch.object(discovery, 'MAX_PENDING', 1):
            self.assertEqual(self.drain('after', snapshot)['pending'], 1)
            self.accept()
            self.assertEqual(self.drain('after', snapshot)['queued'], 1)
        stored = discovery._read(discovery._paths(self.decision)[0])
        self.assertEqual(stored['rawSnapshot'], {self.key: snapshot[self.key]})
        self.assertEqual(stored['pending'], {})

    def test_ungranted_change_waits_until_accepted_grant(self):
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        result = self.drain('g2', {self.key: changed})
        self.assertEqual((result['state'], result['reason'], result['pending']),
                         ('pending', 'no_accepted_grant', 1))
        self.accept()
        result = self.drain('g2', {self.key: changed})
        self.assertEqual((result['state'], result['queued'], result['pending']), ('drained', 1, 0))
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        self.assertIn('docs/note.md', pending_text(queue))
        self.assertIn(changed, pending_text(queue))
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])

    def test_post_tool_consent_does_not_authorize_session_grant(self):
        use_config(self, self.project, expanded(self.project, compile={
            'mode': 'auto-wiki', 'triggers': ['post_tool_source'],
            'extractor': {'builtins': ['codex']}}))
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        grant = discovery.record_grant(self.decision, 'session_start', engine='codex')
        self.assertTrue(discovery.activate_grant(self.decision, 'session_start', grant))
        result = self.drain('g2', {self.key: changed})
        self.assertEqual((result['state'], result['reason'], result['pending']),
                         ('pending', 'compile_trigger_denied', 1))
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['session_start'], [])
        self.assertEqual(discovery._read(discovery._paths(self.decision)[0])['pending'], {self.key: changed})
        self.assertFalse((self.root / workspace.rel(workspace_types.SOURCE_QUEUE)).exists())

    def test_unchanged_raw_snapshot_spends_grant_without_queueing(self):
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.accept()
        result = self.drain('g2', {self.key: self.initial})
        self.assertEqual((result['state'], result['pending']), ('drained', 0))
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])
        self.assertFalse((self.root / workspace.rel(workspace_types.SOURCE_QUEUE)).exists())

    def test_corrupt_cursor_is_archived_without_losing_discovery(self):
        path = discovery._paths(self.decision)[0]
        path.write_bytes(b'{bad')
        path.chmod(0o600)
        self.accept()
        result = self.drain('g2', {self.key: self.initial})
        self.assertEqual((result['mode'], result['cursorReason'], result['queued']), ('full', 'state_corrupt', 1))
        archive, = path.parent.glob(path.name + '.damaged-*')
        self.assertEqual(archive.read_bytes(), b'{bad')
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])

    def test_missing_seed_in_selected_install_discovers_instead_of_blocking(self):
        self.journal.touch()
        self.accept()
        result = self.drain('g2', {self.key: self.initial})
        self.assertEqual((result['mode'], result['cursorReason'], result['queued']), ('full', 'missing', 1))
        self.assertEqual(self.cursor()['schema'], discovery.STATE_SCHEMA)

    def test_uninstalled_missing_cursor_discovers_without_backfill(self):
        self.accept()
        result = self.drain('g3', {self.key: self.initial})
        self.assertEqual((result['state'], result['pending'], result['queued']), ('drained', 0, 1))
        self.assertTrue(result['cursorStarted'])
        self.assertEqual((self.cursor()['baseGen'], self.cursor()['rawSnapshot'], self.cursor()['pending']),
                         ('g3', {self.key: self.initial}, {}))

    def test_u05_bounded_diff_keeps_the_unaccepted_tail(self):
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('edited\n')
        self.project.write_note('docs/other.md', 'created\n')
        self.accept()
        snapshot = self.observed()
        other = self.project.raw_name + '/docs/other.md'
        with patch.object(discovery, 'MAX_PENDING', 1):
            result = self.drain('g2', snapshot)
            self.assertEqual((result['queued'], result['pending'], result['overflow']), (1, 0, 1))
            self.assertEqual(self.cursor()['rawSnapshot'], {self.key: snapshot[self.key]})
            self.assertEqual(self.drain('g2', snapshot)['pending'], 1)
            self.accept()
            self.assertEqual(self.drain('g2', snapshot)['queued'], 1)
        self.assertEqual(self.cursor()['rawSnapshot'], snapshot)
        self.assertEqual(self.cursor()['pending'], {})
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])
        self.assertIn(other, snapshot)

    def test_fault_after_enqueue_retry_does_not_duplicate(self):
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed after seed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.accept()
        cursor = discovery._paths(self.decision)[0]
        real_write = discovery._write
        writes = [0]
        def fail_ack(path, value):
            if path == cursor:
                writes[0] += 1
                if writes[0] == 2:
                    raise OSError('simulated cursor ACK failure')
            return real_write(path, value)
        indexed = (self.decision, {})
        with patch.object(discovery, '_write', side_effect=fail_ack):
            initial = self.drain('g2', {self.key: changed}, bound=indexed)
        self.assertEqual(initial['cursorWrite'], 'retry')
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        before = pending_text(queue)
        self.assertEqual(len(before.splitlines()), 1)
        result = self.drain('g2', {self.key: changed}, bound=indexed)
        self.assertEqual(result['state'], 'drained')
        self.assertEqual(pending_text(queue), before)
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])

    def test_fault_after_journal_keeps_pending_and_grant_for_retry(self):
        from memvane.wiki.intake import wiki_compile_enqueue as enqueue
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        grant = self.accept()
        with patch.object(enqueue, 'enqueue_changed_sources', side_effect=OSError('synthetic disk full')):
            with self.assertRaisesRegex(OSError, 'synthetic disk full'):
                self.drain('g2', {self.key: changed})
        state = discovery._read(discovery._paths(self.decision)[0])
        self.assertEqual((state['baseGen'], state['pending']), ('g2', {self.key: changed}))
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [grant])
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        self.assertEqual(pending_text(queue), '')
        self.assertEqual(self.drain('g2', {self.key: changed})['queued'], 1)
        self.assertEqual(len(pending_text(queue).splitlines()), 1)
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])

    def test_route_change_before_enqueue_preserves_cursor_and_grant(self):
        from memvane.kernel.errors import IndexContractError
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.drain('g2', {self.key: changed})
        grant = self.accept()
        observed = discovery.observe_grants(self.decision)
        cursor = discovery._paths(self.decision)[0]
        before = cursor.read_bytes()
        def rejected():
            raise IndexContractError('selected_proof_changed')
        with self.assertRaisesRegex(IndexContractError, 'selected_proof_changed'):
            discovery.drain_after_sync(self.decision, observed, recheck=rejected,
                                       view_generation='g2', raw_snapshot={self.key: changed})
        self.assertEqual(cursor.read_bytes(), before)
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [grant])
        self.assertFalse((self.root / workspace.rel(workspace_types.SOURCE_QUEUE)).exists())

    def test_grant_recorded_after_snapshot_survives_consumption(self):
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed after seed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        first = self.accept()
        observed = discovery.observe_grants(self.decision)
        later = self.accept()
        with patch.object(workspace, 'selected', return_value=None):
            result = discovery.drain_after_sync(self.decision, observed, recheck=lambda: None,
                                               view_generation='g2', raw_snapshot={self.key: changed})
        self.assertEqual((result['state'], result['queued']), ('drained', 1))
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [later])
        self.assertNotIn(first, discovery.observe_grants(self.decision)['grants']['sync'])

    def test_seed_baseline_is_idempotent_and_changed_baseline_requires_inert_proof(self):
        from memvane.wiki.intake.types import DiscoveryBlocked
        first = {self.key: self.initial}
        self.assertEqual(discovery.seed_source_snapshot(self.decision, first, generation='g1'), first)
        self.assertEqual(discovery.seed_source_snapshot(self.decision, first, generation='g1'), first)
        changed = {self.key: 'f' * 64}
        with self.assertRaisesRegex(DiscoveryBlocked, 'baseline_changed'):
            discovery.seed_source_snapshot(self.decision, changed, generation='g2')
        self.assertEqual(discovery._read(discovery._paths(self.decision)[0])['rawSnapshot'], first)
        self.assertEqual(discovery.seed_source_snapshot(self.decision, changed, generation='g2',
                                                        replace_inert=True), changed)
        self.assertEqual(discovery._read(discovery._paths(self.decision)[0])['rawSnapshot'], changed)

    def test_changed_cursor_binding_and_roots_start_full_without_grant(self):
        import json
        path = discovery._paths(self.decision)[0]
        valid = discovery._state_doc(self.decision, 'g1', {self.key: self.initial}, {})
        for field, value, reason in (('scopeId', 'f' * 32, 'state_binding_mismatch'),
                                     ('rawCollections', ['other'], 'state_roots_changed')):
            with self.subTest(field=field):
                row = {**valid, field: value}
                encoded = json.dumps(row).encode()
                path.write_bytes(encoded)
                path.chmod(0o600)
                result = self.drain('g2', {self.key: self.initial})
                self.assertEqual((result['mode'], result['cursorReason'], result['pending']), ('full', reason, 1))
                self.assertEqual(discovery._read(path)['scopeId'], self.decision['scopeId'])
                self.assertIn(encoded, [item.read_bytes() for item in path.parent.glob(path.name + '.damaged-*')])

    def test_symlink_cursor_is_rejected_and_target_is_unchanged(self):
        path = discovery._paths(self.decision)[0]
        outside = self.home / 'outside.json'
        outside.write_text('{}')
        path.symlink_to(outside)
        result = self.drain('g2', {self.key: self.initial})
        self.assertEqual((result['mode'], result['cursorReason'], result['cursorWrite']), ('full', 'state_unreadable', 'retry'))
        self.assertTrue(path.is_symlink())
        self.assertEqual(outside.read_text(), '{}')

    def test_blocked_run_retires_observed_grant_but_preserves_provisional_and_later(self):
        from memvane.wiki.intake.types import DiscoveryBlocked
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.drain('g2', {self.key: changed})
        first = self.accept()
        provisional = discovery.record_grant(self.decision, 'sync')
        observed = discovery.observe_grants(self.decision)
        later = discovery.record_grant(self.decision, 'session_start')
        self.assertTrue(discovery.activate_grant(self.decision, 'session_start', later))
        with patch.object(discovery, '_project_config', side_effect=DiscoveryBlocked('settings_changed')):
            result = discovery.drain_after_sync(self.decision, observed, recheck=lambda: None,
                                                view_generation='g2', raw_snapshot={self.key: changed})
        self.assertEqual((result['state'], result['reason']), ('blocked', 'settings_changed'))
        grants = discovery.observe_grants(self.decision)
        self.assertNotIn(first, grants['grants']['sync'])
        self.assertEqual(grants['provisional']['sync'], [provisional])
        self.assertEqual(grants['grants']['session_start'], [later])
        self.assertEqual(discovery._read(discovery._paths(self.decision)[0])['pending'], {self.key: changed})

    def test_revoke_after_snapshot_is_not_used_by_that_run(self):
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        grant = self.accept()
        observed = discovery.observe_grants(self.decision)
        self.assertTrue(discovery.revoke_grant(self.decision, grant))
        result = discovery.drain_after_sync(self.decision, observed, recheck=lambda: None,
                                           view_generation='g2', raw_snapshot={self.key: changed})
        self.assertEqual((result['state'], result['reason'], result['pending']),
                         ('pending', 'no_accepted_grant', 1))
        self.assertFalse((self.root / workspace.rel(workspace_types.SOURCE_QUEUE)).exists())

    def test_observed_provisional_grant_can_activate_before_drain(self):
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        changed = hashlib.sha256(self.source.read_bytes()).hexdigest()
        grant = discovery.record_grant(self.decision, 'sync', engine='codex')
        observed = discovery.observe_grants(self.decision)
        self.assertTrue(discovery.activate_grant(self.decision, 'sync', grant))
        with patch.object(workspace, 'selected', return_value=None):
            result = discovery.drain_after_sync(self.decision, observed, recheck=lambda: None,
                                               view_generation='g2', raw_snapshot={self.key: changed})
        self.assertEqual((result['state'], result['queued']), ('drained', 1))

    def test_initial_seed_refuses_a_source_scan_over_the_file_cap(self):
        from memvane.wiki.intake.types import DiscoveryBlocked
        self.project.write_note('docs/second.md', 'second\n')
        with patch.object(discovery, 'RAW_SCAN_MAX_FILES', 1):
            with self.assertRaisesRegex(DiscoveryBlocked, 'raw_source_stale'):
                discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.assertFalse(discovery._paths(self.decision)[0].exists())

    def test_initial_seed_accepts_large_corpus_and_enforces_both_scan_caps(self):
        from memvane.wiki.intake.types import DiscoveryBlocked
        for number in range(201):
            self.project.write_note('docs/extra-%03d.md' % number, 'x' * 30000)
        baseline = discovery._raw_snapshot(self.decision, {self.project.raw_name})
        self.assertGreater(len(baseline), 200)
        self.assertEqual(discovery.seed_source_snapshot(self.decision, baseline, generation='g1'), baseline)
        for name, limit in (('RAW_SCAN_MAX_FILES', 200), ('RAW_SCAN_MAX_BYTES', 5000000)):
            with self.subTest(limit=name), patch.object(discovery, name, limit):
                with self.assertRaisesRegex(DiscoveryBlocked, 'raw_source_stale'):
                    discovery.seed_source_snapshot(self.decision, baseline, generation='g1')

    def test_seed_rejects_foreign_paths_and_invalid_revision_without_state(self):
        from memvane.wiki.intake.types import DiscoveryBlocked
        bad = ({'other/docs/x.md': 'a' * 64}, {self.key: 'not-a-hash'},
               {self.project.raw_name + '/../outside.md': 'a' * 64})
        for baseline in bad:
            with self.subTest(baseline=baseline):
                with self.assertRaisesRegex(DiscoveryBlocked, 'baseline_invalid'):
                    discovery.seed_source_snapshot(self.decision, baseline, generation='g1')
                self.assertFalse(discovery._paths(self.decision)[0].exists())

    def test_failed_grant_removal_after_ack_never_pays_deferred_tail(self):
        import os
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        second = self.project.write_note('docs/second.md', 'other source\n')
        snapshot = {self.key: hashlib.sha256(self.source.read_bytes()).hexdigest(),
                    self.project.raw_name + '/docs/second.md': hashlib.sha256(second.read_bytes()).hexdigest()}
        grant = self.accept()
        observed = discovery.observe_grants(self.decision)
        with patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}), \
             patch.object(workspace, 'selected', return_value=None):
            with patch.object(discovery, '_write_grants', side_effect=OSError('synthetic disk full')):
                with self.assertRaises(OSError):
                    discovery.drain_after_sync(self.decision, observed, recheck=lambda: None,
                                               view_generation='g2', raw_snapshot=snapshot)
            queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
            self.assertEqual(len(pending_text(queue).splitlines()), 1)
            state = discovery._read(discovery._paths(self.decision)[0])
            self.assertEqual(list(state['pending']), [self.project.raw_name + '/docs/second.md'])
            self.assertEqual(state['spentGrants'], [grant])
            retry = discovery.observe_grants(self.decision)
            self.assertEqual(retry['grants']['sync'], [grant])
            result = discovery.drain_after_sync(self.decision, retry, recheck=lambda: None,
                                               view_generation='g2', raw_snapshot=snapshot)
        self.assertEqual((result['state'], result['reason']), ('pending', 'no_accepted_grant'))
        self.assertEqual(len(pending_text(queue).splitlines()), 1)
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])

    def test_per_wake_cap_requires_a_fresh_grant_for_deferred_tail(self):
        import os
        discovery.seed_source_snapshot(self.decision, {self.key: self.initial}, generation='g1')
        self.source.write_text('changed\n')
        second = self.project.write_note('docs/second.md', 'other source\n')
        snapshot = {self.key: hashlib.sha256(self.source.read_bytes()).hexdigest(),
                    self.project.raw_name + '/docs/second.md': hashlib.sha256(second.read_bytes()).hexdigest()}
        self.accept()
        queue = workspace.safe_queue_path(self.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        with patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            first = self.drain('g2', snapshot)
            self.assertEqual((first['queued'], first['pending']), (1, 1))
            self.assertEqual(len(pending_text(queue).splitlines()), 1)
            without_grant = self.drain('g2', snapshot)
            self.assertEqual((without_grant['reason'], without_grant['pending']),
                             ('no_accepted_grant', 1))
            self.assertEqual(len(pending_text(queue).splitlines()), 1)
            self.accept()
            resumed = self.drain('g2', snapshot)
        self.assertEqual((resumed['queued'], resumed['pending']), (1, 0))
        self.assertEqual(len(pending_text(queue).splitlines()), 2)
