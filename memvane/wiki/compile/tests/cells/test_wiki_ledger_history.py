"""Persisted image-history cells using the live writer and the v1.1.17 archive."""
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
from unittest.mock import patch

from memvane.wiki.compile.tests.release_tags import archived_tag
from memvane.wiki.pipeline import api as pipeline, image_history as images, publish
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.project import make_project
from tests.support.settings_fake import expanded


TAG = 'v1.1.17'
TAG_SHA = '037b2200b3e5545566695227d04b1f52f2dbf7a8'
REPO = Path(__file__).resolve().parents[5]
SEED = Path(__file__).resolve().parents[1] / 'tagged_image_history.py'
PASS = {'verdict': 'pass', 'claims': [{'claim': 'Decision', 'supported': True, 'sourcePath': 'decision.md',
                                     'quote': 'The source records the decision.'}], 'reasons': []}


class WikiLedgerHistory(FixtureCase):
    def setUp(self):
        super().setUp()
        self.start_project('project')

    def start_project(self, name):
        self.project = make_project(self.home, dirname=name, git=False)
        self.root = self.project.root.resolve()
        self.wiki = self.project.wiki.resolve()
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False}})
        self.raw = self.project.write_note('decision.md', 'The source records the decision.')
        self.rev = self.project.revision(self.raw)

    def seed(self, name, mode, *, released=True):
        if not released:
            from memvane.wiki.compile.tests.tagged_image_history import run
            return run(self.root, name, self.rev, mode, self.config)
        command, options = self.writer_process(name, mode, released=released)
        result = subprocess.run(command, **options, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 41 if mode == 'interrupt' else 0, result.stderr)
        return None if mode == 'interrupt' else json.loads(result.stdout.splitlines()[-1])

    def writer_process(self, name, mode, *, released=True):
        if released:
            actual = subprocess.check_output(['git', 'rev-parse', TAG + '^{commit}'], cwd=REPO, text=True).strip()
            self.assertEqual(actual, TAG_SHA)
        bundle = archived_tag(REPO, self.tmp, TAG) if released else REPO
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO)))}
        command = [sys.executable, '-B', str(SEED), str(bundle), str(self.root), name,
                   json.dumps(self.rev), mode, json.dumps(self.config)]
        return command, {'cwd': bundle, 'env': env}

    def stop_writer(self, name, mode, released):
        command, options = self.writer_process(name, mode, released=released)
        result = subprocess.run(command, **options, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 41, result.stderr)

    def convert_history(self):
        with pipeline.open_pipeline(self.root) as store:
            return store.convert_image_history(self.wiki.relative_to(self.root).as_posix())

    def history_complete(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.image_history_complete()

    def path(self, name):
        return self.wiki / f'concepts/{name}.md'

    def target(self, name):
        return self.path(name).relative_to(self.root).as_posix()

    def outcome(self, name):
        key = self.target(name)
        sha = hashlib.sha256(self.path(name).read_bytes()).hexdigest()
        return verify.match_verify_outcome(verify.verify_outcome_index(self.root, target_paths=[key]), key, sha, [self.rev],
                                           source_hash=self.rev['sha256'])

    def run_verify(self):
        return verify.run(self.root, self.config, self.config['compile'])

    def test_wiki_ledger_review_history_h01_h02_h16(self):
        self.seed('open', 'review', released=False)
        self.seed('disabled', 'disabled', released=False)
        self.seed('tagged', 'review')
        self.assertTrue(self.convert_history())
        counts = verify.reconcile_unreviewed(self.root, self.config)
        self.assertEqual((counts['queued'], counts['open'], counts['legacyUnverified']), (1, 2, 0))
        fake = FakeEngines({'verify': PASS}).install(self)
        self.run_verify()
        self.assertEqual(len(fake.calls), 3)
        for name in ('open', 'disabled', 'tagged'):
            self.assertIn('\nstatus: verified\n', self.path(name).read_text())
        with pipeline.open_pipeline(self.root) as store:
            import time
            from memvane.wiki.pipeline.types import DAY_NS
            store.prune_terminal(time.time_ns() + 31 * DAY_NS)
            store.prune_audit(time.time_ns() + 91 * DAY_NS)
            self.assertEqual(store.verify_job_records(), [])
        for name in ('open', 'disabled', 'tagged'):
            self.assertEqual(self.outcome(name)['result'], 'verified')
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        self.run_verify()
        self.assertEqual(len(fake.calls), 3)

    def test_wiki_ledger_review_history_h06_h07(self):
        first_inode = self.seed('repeat', 'disabled')
        self.assertEqual(self.seed('repeat', 'disabled'), first_inode)
        self.seed('repeat', 'rebirth')
        self.seed('repeat', 'disabled')
        self.assertTrue(self.convert_history())
        key = self.target('repeat')
        with pipeline.open_pipeline(self.root) as store:
            generations = store.generation_records([key])
            self.assertEqual(len(generations), 4)
            self.assertEqual(store.current_image_lineage(key)['originKey'], generations[2]['originKey'])
            self.assertEqual(len(store.suppression_rows(images.TRANSITION)), 1)

    def test_wiki_ledger_review_history_h07_native(self):
        key = self.target('repeat')
        inode = self.seed('repeat', 'disabled', released=False)
        self.assertEqual(self.seed('repeat', 'review', released=False), inode)
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(len(store.generation_records([key])), 1)
            self.assertEqual(len(store.verify_job_records([key])), 0)
            self.assertEqual(len(store.suppression_rows(images.TRANSITION)), 1)

    def test_wiki_ledger_review_history_h22_retained_verdict_costs_zero(self):
        self.seed('settled', 'review')
        self.assertEqual(self.seed('settled', 'settle')['processed'], 1)
        self.seed('settled', 'prune')
        self.assertTrue(self.convert_history())
        self.assertEqual(self.outcome('settled')['verdict'], 'inconclusive')
        fake = FakeEngines({'verify': PASS}).install(self)
        for _ in range(2):
            self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
            self.run_verify()
        self.assertEqual(len(fake.calls), 0)

    def test_wiki_ledger_review_history_h23_unproved_input_runs_once(self):
        self.seed('lost', 'prune')
        self.assertTrue(self.convert_history())
        self.assertEqual(self.outcome('lost')['result'], 'current_history_missing')
        fake = FakeEngines({'verify': PASS}).install(self)
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 1)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)

    def test_wiki_ledger_review_history_h14_requeues_a_missing_unpaid_review(self):
        self.seed('missing', 'review', released=False)
        target = self.path('missing')
        moved = target.with_suffix('.hidden')
        target.rename(moved)
        fake = FakeEngines({'verify': PASS}).install(self)
        self.run_verify()
        self.assertEqual(len(fake.calls), 0)
        moved.rename(target)
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 1)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)

    def test_wiki_ledger_review_history_h18_recovery_refunds_or_consumes_one_entry(self):
        from memvane.wiki.engines import api as engines
        from memvane.wiki.engines.execution import _InvocationReason

        self.seed('lost', 'prune')
        self.assertTrue(self.convert_history())
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 1)
        no_charge = _InvocationReason('resource_deferred', 'admission')
        with patch.object(engines, 'run_extractor', return_value=(None, no_charge, 75)):
            self.run_verify()
        command, options = self.writer_process('lost', 'interrupt', released=False)
        self.assertEqual(subprocess.run(command, **options, capture_output=True, timeout=30).returncode, 41)
        fake = FakeEngines({'verify': PASS}).install(self)
        self.run_verify()
        self.assertEqual(len(fake.calls), 0)
        self.assertEqual(self.outcome('lost')['result'], 'review_recovery_interrupted')
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(len(store.suppression_rows('review_recovery')), 1)
        self.run_verify()
        self.assertEqual(len(fake.calls), 0)

    def test_wiki_ledger_review_history_h13_remaining_tagged_slot(self):
        fake = FakeEngines({'verify': PASS}).install(self)
        for index, order in enumerate(('claim', 'queued', 'verify-first'), 1):
            with self.subTest(order=order):
                self.start_project(order)
                name = f'interrupted-{index}'
                self.seed(name, 'review')
                self.seed(name, 'interrupt')
                with pipeline.open_pipeline(self.root) as store:
                    original, = store.verify_job_records([self.target(name)])
                    self.assertEqual(original['state'], 'claimed')
                    if order == 'queued':
                        store.recover_dead_claims('verify')
                        self.assertEqual(store.verify_job_records([self.target(name)])[0]['state'], 'queued')
                self.assertTrue(self.convert_history())
                if order == 'verify-first':
                    def observe_claim(_payload, _argv):
                        with pipeline.open_pipeline(self.root, readonly=True) as store:
                            claimed, = store.verify_job_records([self.target(name)])
                            self.assertEqual((claimed['jobId'], claimed['state']), (original['jobId'], 'claimed'))
                        active = verify.reconcile_unreviewed(self.root, self.config)
                        self.assertEqual((active['queued'], active['open']), (0, 1))
                        return PASS

                    with patch.dict(fake.responses, {'verify': observe_claim}):
                        self.run_verify()
                counts = verify.reconcile_unreviewed(self.root, self.config)
                self.assertEqual((counts['queued'], counts['open']), (0, int(order != 'verify-first')))
                self.run_verify()
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    final, = store.verify_job_records([self.target(name)])
                    self.assertEqual((final['jobId'], final['state']), (original['jobId'], 'done'))
                    self.assertEqual(store.suppression_rows('review_recovery'), {})
                self.assertIn('\nstatus: verified\n', self.path(name).read_text())
                self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
                self.run_verify()
                self.assertEqual(len(fake.calls), index)

    def test_h18_recovery_resumes_a_committed_verdict_after_process_exit(self):
        self.seed('lost', 'prune')
        self.assertTrue(self.convert_history())
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 1)
        self.stop_writer('lost', 'h18', False)
        self.assertEqual((self.root / 'entered').read_bytes(), b'x')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            original, = store.verify_job_records([self.target('lost')])
            self.assertEqual(original['payload']['_verdict']['verdict'], 'pass')
        fake = FakeEngines({'verify': PASS}).install(self)
        for _ in range(2):
            self.run_verify()
            self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            final, = store.verify_job_records([self.target('lost')])
            self.assertEqual((final['jobId'], final['state']), (original['jobId'], 'done'))
            self.assertEqual(len(store.suppression_rows('review_recovery')), 1)
        self.assertIn('\nstatus: verified\n', self.path('lost').read_text())
        self.assertEqual(len(fake.calls), 0)

    def test_p08_review_refund_does_not_spend_the_remaining_unreturned_slot(self):
        from memvane.wiki.engines import api as engines
        from memvane.wiki.engines.execution import _InvocationReason

        fake = FakeEngines({'verify': PASS}).install(self)
        for released in (True, False):
            with self.subTest(released=released):
                self.start_project(f'paid-{released}')
                self.seed('ordinary', 'review', released=released)
                self.stop_writer('ordinary', 'interrupt', released)
                self.assertTrue(self.convert_history())
                reason = _InvocationReason('resource_deferred', 'admission')
                with patch.object(engines, 'run_extractor', return_value=(None, reason, 75)) as unpaid:
                    self.assertEqual(self.run_verify()['processed'], 0)
                unpaid.assert_called_once()
                self.stop_writer('ordinary', 'interrupt', False)
                self.assertEqual((self.root / 'entered').read_bytes(), b'xx')
                before = len(fake.calls)
                self.run_verify()
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    row, = store.verify_job_records([self.target('ordinary')])
                    self.assertEqual((row['state'], row['reason']), ('dropped', 'requeue_exhausted'))
                    self.assertEqual(store.suppression_rows('review_recovery'), {})
                self.assertEqual(len(fake.calls), before)
                self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 1)
                for _ in range(2):
                    self.run_verify()
                    self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
                    self.assertEqual(len(fake.calls), before + 1)

    def test_review_correction_depends_on_closed_revision_evidence(self):
        from memvane.wiki.compile import wiki_compile_worker as owner

        stop = 'before-reservation'
        cases = (
            ('refund-before', ('refund', 'interrupt', stop, stop), 1, 'dropped', 1),
            ('refund-after', ('interrupt', 'refund', stop, stop), 1, 'dropped', 1),
            ('one-unreturned', ('interrupt', stop, stop, stop), 1, 'dropped', 1),
            ('two-unreturned', ('interrupt', 'interrupt', stop, stop), 2, 'dropped', 1),
            ('paid-slots-exhausted', ('interrupt', 'interrupt', 'stall'), 2, 'dropped', 1),
            ('refund-other-engine', ('unavailable', 'interrupt-codex', stop, stop), 1, 'dropped', 1),
            ('refund-only', ('refund', stop, stop, stop), 0, 'dropped', 0),
            ('returned-error', ('returned-error', 'returned-error', 'stall'), 0, 'dropped', 0),
            ('same-engine-error', ('interrupt', 'returned-error', 'stall'), 1, 'dropped', 1),
            ('same-engine-invalid', ('interrupt', 'invalid'), 1, 'dropped', 1),
            ('done-invalid', ('interrupt', 'invalid-codex'), 1, 'done', 1),
            ('returned-verdict', ('interrupt', 'settle'), 1, 'done', 0),
            ('open-claim', ('interrupt', 'interrupt'), 2, 'claimed', 0),
        )
        for released in (True, False):
            for case, events, entered, state, corrections in cases:
                with self.subTest(released=released, case=case):
                    unproved = released and case in ('returned-error', 'same-engine-error', 'same-engine-invalid')
                    if unproved:
                        corrections = 0
                    self.start_project(f'order-{released}-{case}')
                    if case in ('refund-other-engine', 'done-invalid'):
                        self.config['compile']['verify'].update(builtins=['claude', 'codex'])
                    self.seed('lost', 'review', released=released)
                    key = self.target('lost')
                    for mode in events:
                        if mode in ('interrupt', 'interrupt-codex', stop):
                            self.stop_writer('lost', mode, released)
                        else:
                            self.seed('lost', mode, released=released)
                    log = self.root / 'entered'
                    self.assertEqual(log.read_bytes() if log.exists() else b'', b'x' * entered)
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        original, = store.verify_job_records([key])
                        if case == 'refund-after':
                            row, = store.suppression_rows('paid_attempt').values()
                            receipt = row['payload']
                            self.assertEqual((receipt['segmentEntries'], receipt['notStarted']), (1, 'admission'))
                            self.assertFalse(receipt.get('reservation') or receipt.get('terminal'))
                        if case.startswith('same-engine-'):
                            row, = store.suppression_rows('paid_attempt').values()
                            receipt = row['payload']
                            self.assertEqual(receipt['segmentEntries'], 2)
                            self.assertTrue(receipt['potentiallyPaid'])
                            self.assertFalse(receipt.get('reservation'))
                            self.assertEqual(receipt.get('unreturnedEntries'), None if released else 1)
                    self.assertTrue(self.convert_history())
                    with patch('memvane.wiki.engines.api.run_extractor', return_value=(PASS, None, 0)) as paid:
                        if events[-1] == stop:
                            owner._run_verify_pass(self.root, self.config, self.config['compile'])
                        else:
                            verify.reconcile_unreviewed(self.root, self.config)
                        paid.assert_not_called()
                        with pipeline.open_pipeline(self.root, readonly=True) as store:
                            old, *new = store.verify_job_records([key])
                            self.assertEqual((old['jobId'], old['state']), (original['jobId'], state))
                            self.assertEqual([job['state'] for job in new], ['queued'] * corrections)
                            receipts = store.suppression_rows('review_recovery')
                            self.assertEqual(len(receipts), corrections)
                            if corrections:
                                recovery, = receipts.values()
                                self.assertEqual(recovery['payload']['previousJobId'], old['jobId'])
                            if unproved or case in ('refund-only', 'returned-error'):
                                result = store.get_suppression('verify_verdict', key)['payload']
                                self.assertEqual(result['result'], 'review_unreturned_entry_unproved' if unproved
                                                 else 'review_no_unreturned_entry')
                        for _ in range(2):
                            if state != 'claimed':
                                self.run_verify()
                            counts = verify.reconcile_unreviewed(self.root, self.config)
                            self.assertEqual((counts['queued'], counts.get('halted', 0)), (0, 0))
                            self.assertEqual(paid.call_count, corrections)

    def test_environment_wait_survives_reconciliation_with_and_without_first_review(self):
        for released in (True, False):
            for entry in ('first', 'manual-review', 'reload'):
                with self.subTest(released=released, entry=entry):
                    self.start_project(f'environment-{released}-{entry}')
                    self._assert_environment_wait(released, entry)

    def test_environment_wait_defers_correction_after_unreturned_entry(self):
        for released in (True, False):
            with self.subTest(released=released):
                self.start_project(f'environment-unreturned-{released}')
                self._assert_environment_wait(released, 'manual-review', unreturned=True)

    def _assert_environment_wait(self, released, entry, *, unreturned=False):
        from memvane.wiki.engines import api as engines

        name = 'waiting'
        target = self.target(name)
        anchored = entry == 'first'
        self.seed(name, 'review', released=released)
        bin_dir = self.root / 'fixture-bin'
        bin_dir.mkdir()
        (bin_dir / 'python3').symlink_to(sys.executable)
        calls = self.root / 'verifier-calls'
        env = {'PATH': os.pathsep.join((str(bin_dir), '/usr/bin', '/bin')),
               'MEMVANE_EXTRACTOR_CLAUDE_BIN': '', 'QMD_EXTRACTOR_CLAUDE_BIN': '',
               'FIXTURE_VERIFIER_CALLS': str(calls)}
        engines.set_extractor_cli('claude', phase='verify')
        with patch.dict(os.environ, env):
            self.assertIsNone(engines.extractor_binary_identity('claude', self.root))
            if not anchored:
                path = self.path(name)
                moved = path.with_suffix('.hidden')
                path.rename(moved)
                self.seed(name, 'verify', released=released)
                moved.rename(path)
                result = self.seed(name, entry, released=released)
                self.assertEqual(result['status' if entry == 'manual-review' else 'queued'],
                                 'queued' if entry == 'manual-review' else 1)
            if unreturned:
                self.stop_writer(name, 'interrupt', released)
                self.assertEqual((self.root / 'entered').read_bytes(), b'x')
            for _ in range(3):
                self.seed(name, 'unavailable', released=released)
            self.assertTrue(self.convert_history())
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                originals = store.verify_job_records([target])
                self.assertEqual([(row['state'], row['reason']) for row in originals],
                                 ([] if anchored else [('done', 'card_missing')])
                                 + [('dropped', 'requeue_exhausted')])
                suppression = store.get_suppression('verify_verdict', target)
                self.assertTrue(suppression['payload']['engineEnvironment'])
                receipts = store.suppression_rows('verify_recheck')
                self.assertEqual([row['payload']['state'] for row in receipts.values()],
                                 ['initial_unpaid'] if anchored else [])
                if unreturned:
                    row, = store.suppression_rows('paid_attempt').values()
                    receipt = row['payload']
                    self.assertEqual((receipt['segmentEntries'], receipt['notStarted']), (1, 'cli_absent'))
                    self.assertFalse(receipt.get('reservation'))
                    self.assertEqual(receipt.get('unreturnedEntries'), None if released else 1)
            for _ in range(2):
                counts = verify.reconcile_unreviewed(self.root, self.config)
                self.assertEqual((counts['queued'], counts['halted']), (0, 1))
                self.run_verify()
                self.assertFalse(calls.exists())
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.get_suppression('verify_verdict', target), suppression)
                    self.assertEqual(store.verify_job_records([target]), originals)
                    self.assertEqual(store.suppression_rows('review_recovery'), {})
            cli = bin_dir / 'claude'
            cli.write_text('#!/bin/sh\n'
                           'printf "verify\\n" >> "$FIXTURE_VERIFIER_CALLS"\n'
                           f"printf '%s\\n' '{json.dumps(PASS)}'\n", encoding='utf-8')
            cli.chmod(0o700)
            self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 1)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual([job['state'] for job in store.verify_job_records([target])],
                                 [row['state'] for row in originals] + ['queued'])
                self.assertEqual(store.suppression_rows('review_recovery'), {})
                receipts = store.suppression_rows('verify_recheck')
                self.assertEqual([row['payload']['state'] for row in receipts.values()],
                                 ['initial_resumed'] if anchored else [])
            for _ in range(2):
                self.run_verify()
                self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
                self.assertEqual(calls.read_text().splitlines(), ['verify'])
            self.assertIn(b'status: verified', self.path(name).read_bytes())

    def test_cutover_finishes_with_an_external_wiki_path(self):
        from memvane.wiki.compile import wiki_compile_worker as owner

        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                self.start_project(f'external-{symlink}')
                self.seed('legacy', 'disabled')
                external = self.root.parent / f'external-wiki-{symlink}'
                self.wiki.rename(external)
                if symlink:
                    self.wiki.symlink_to(external, target_is_directory=True)
                else:
                    self.config['wikiPath'] = '../' + external.name
                lock = workspace.try_compile_run_lock(self.root)
                self.assertIsNotNone(lock)
                try:
                    for _ in range(2):
                        self.assertIs(owner._upgrade_wiki_ledger(self.root, self.config, None), True)
                finally:
                    os.close(lock)
                self.assertTrue(self.history_complete())
                self.assertIn('\nstatus: generated\n', (external / 'concepts/legacy.md').read_text())
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.open_verify_jobs(), [])
                    self.assertEqual(len(store.generation_records()), 1)

    def test_wiki_ledger_upgrade_fence_p16_active_tagged_owner(self):
        from memvane.wiki.compile import wiki_compile_worker as owner

        self.seed('claimed', 'review')
        command, options = self.writer_process('claimed', 'owner')
        with subprocess.Popen(command, **options, text=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                self.assertEqual(proc.stdout.readline().strip(), 'claimed')
                self.assertIsNone(owner.try_run_lock(self.root))
                report = io.StringIO()
                with redirect_stdout(report):
                    owner._print_busy_report(self.root)
                self.assertEqual(json.loads(report.getvalue())['reason'], 'upgrade_owner_active')
                with pipeline.open_pipeline(self.root) as store:
                    self.assertEqual(len(store.verify_job_records()), 1)
                    self.assertEqual(store.suppression_rows(images.TRANSITION), {})
                    self.assertIsNone(store.meta_get(images.UPGRADE_DONE))
            finally:
                proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0)
        lock = owner.try_run_lock(self.root)
        self.assertIsNotNone(lock)
        try:
            self.assertIs(owner._upgrade_wiki_ledger(self.root, self.config, None), True)
        finally:
            os.close(lock)
        self.assertTrue(self.history_complete())

    def test_p16_tagged_provider_child_retains_the_lease_after_owner_exit(self):
        from memvane.runtime import api as runtime
        from memvane.wiki.compile import wiki_compile_worker as owner

        self.seed('leased', 'review')
        command, options = self.writer_process('leased', 'provider-child')
        (self.root / 'provider-state').mkdir(mode=0o700)
        controller = runtime.coordinator(self.root / 'provider-state')
        with subprocess.Popen(command, **options, text=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                ready, _, _ = select.select([proc.stdout], [], [], 15)
                self.assertTrue(ready)
                self.assertEqual(proc.stdout.readline().strip(), 'leased')
                self.assertEqual(proc.wait(timeout=15), 41)
                lock = owner.try_run_lock(self.root)
                self.assertIsNotNone(lock)
                try:
                    with patch.object(runtime, 'coordinator', return_value=controller), patch.dict(os.environ):
                        os.environ.pop('QMD_SETUP_GUARD_FIXTURE', None)
                        self.assertEqual(owner._upgrade_wiki_ledger(self.root, self.config, None), 'upgrade_owner_active')
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        row, = store.verify_job_records()
                        self.assertEqual(row['state'], 'claimed')
                        self.assertEqual(store.suppression_rows(images.TRANSITION), {})
                        self.assertIsNone(store.meta_get(images.UPGRADE_DONE))
                finally:
                    os.close(lock)
            finally:
                proc.communicate(timeout=15)
        with controller.quiesce_provider():
            pass
        lock = owner.try_run_lock(self.root)
        self.assertIsNotNone(lock)
        try:
            with patch.object(runtime, 'coordinator', return_value=controller):
                self.assertIs(owner._upgrade_wiki_ledger(self.root, self.config, None), True)
                self.assertIs(owner._upgrade_wiki_ledger(self.root, self.config, None), True)
        finally:
            os.close(lock)
        fake = FakeEngines({'verify': PASS}).install(self)
        with pipeline.open_pipeline(self.root) as store:
            self.assertTrue(store.image_history_complete())
            store.recover_dead_claims('verify')
            row, = store.verify_job_records()
            self.assertEqual(row['state'], 'queued')
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        self.assertEqual(len(fake.calls), 0)

    def test_h04_pending_replacement_keeps_one_live_life_and_resumes_its_job(self):
        fake = FakeEngines({'verify': PASS}).install(self)
        for index, released in enumerate((True, False), 1):
            with self.subTest(released=released):
                self.start_project(f'replace-{index}')
                self.seed('card', 'review', released=released)
                self.run_verify()
                path, key = self.path('card'), self.target('card')
                old_image = path.read_bytes()
                self.raw.write_text(self.raw.read_text() + '\nNew source revision.\n')
                self.rev = self.project.revision(self.raw)
                self.seed('card', 'replace', released=released)
                self.assertTrue(self.convert_history())
                self.assertEqual(path.read_bytes(), old_image)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    original, enqueue = store.generation_records([key])
                    self.assertTrue(original['originKey'].startswith('publish:'))
                    self.assertEqual((enqueue['originKey'], enqueue['action']), (None, 'updated'))
                    pending, = store.open_verify_jobs()
                    self.assertEqual(pending['payload']['kind'], 'replace')
                self.run_verify()
                self.assertNotEqual(path.read_bytes(), old_image)
                self.assertIn('\nstatus: verified\n', path.read_text())
                self.run_verify()
                self.assertEqual(len(fake.calls), 2 * index)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    later, = [row for row in store.generation_records([key])
                             if (row['originKey'] or '').startswith('publish:')]
                    self.assertEqual(later['originKey'], original['originKey'])
                    self.assertEqual(store.verify_job(pending['jobId'])['state'], 'done')
                    self.assertEqual(store.open_verify_jobs(), [])

    def test_h03_p13_discard_recovery_precedes_revival_into_a_new_life(self):
        from memvane.route import api as route

        for released in (True, False):
            for mode in ('discard-prepared', 'discard-exchanged', 'discard-committed'):
                with self.subTest(released=released, mode=mode):
                    self.start_project(f'{mode}-{int(released)}')
                    self.seed('card', 'review', released=released)
                    self.stop_writer('card', mode, released)
                    path, key = self.path('card'), self.target('card')
                    self.assertEqual((self.root / 'entered').read_bytes(), b'xx')
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        original, = store.generation_records([key])
                        intent, = store.suppression_rows('discard_intent').values()
                        self.assertEqual(intent['payload']['state'],
                                         'committed' if mode == 'discard-committed' else 'prepared')
                    fake = FakeEngines({'verify': PASS}).install(self)
                    with patch.object(route, 'check_host_bundles', return_value=([], 'fixture-hosts')), \
                            patch.object(route, 'bundle_fingerprint', return_value='fixture-hosts'):
                        self.run_verify()
                        self.run_verify()
                    self.assertEqual(len(fake.calls), 0)
                    self.assertIn('\nstatus: discarded\n', path.read_text())
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        self.assertEqual(store.suppression_rows('discard_intent'), {})
                        self.assertEqual(store.open_verify_jobs(), [])
                    self.raw.write_text(self.raw.read_text() + '\nNew source revision.\n')
                    self.rev = self.project.revision(self.raw)
                    self.seed('card', 'revive', released=released)
                    self.assertTrue(self.convert_history())
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        prior, latest = store.generation_records([key])
                        self.assertEqual((prior['id'], latest['action']), (original['id'], 'updated'))
                        self.assertNotEqual(prior['originKey'], latest['originKey'])
                        self.assertEqual(store.current_image_lineage(key)['originKey'], latest['originKey'])
                        pending, = store.open_verify_jobs()
                        self.assertEqual(pending['payload']['kind'], 'review')
                    self.run_verify()
                    self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
                    self.run_verify()
                    self.assertEqual(len(fake.calls), 1)
                    self.assertIn('\nstatus: verified\n', path.read_text())

    def test_wiki_ledger_upgrade_fence_p14_p15_p17(self):
        self.seed('one', 'disabled')
        self.seed('two', 'disabled')
        with pipeline.open_pipeline(self.root) as store:
            writer = images._convert_card

            def interrupt(*args):
                writer(*args)
                raise InterruptedError('after conversion, before cursor')

            with patch.object(images, '_convert_card', interrupt), self.assertRaises(InterruptedError):
                images.convert_image_history(store, '.memvane/wiki', limit=1)
            self.assertFalse(store.suppression_rows(images.TRANSITION))
            self.assertIsNone(store.meta_get(images.UPGRADE_CURSOR))
            self.assertFalse(images.convert_image_history(store, '.memvane/wiki', limit=1))
            self.assertEqual(len(store.suppression_rows(images.TRANSITION)), 1)
            self.assertIsNone(store.current_image_lineage(self.target('one')))
            self.assertEqual(store.prune_terminal(10**20)['publishTxns'], 0)
            self.assertTrue(images.convert_image_history(store, '.memvane/wiki', limit=1))
            finished = store.meta_get(images.UPGRADE_DONE)
            self.assertIsNotNone(finished)
            self.assertIsNone(store.meta_get(images.UPGRADE_CURSOR))
            self.assertEqual(len(store.suppression_rows(images.TRANSITION)), 2)
        self.assertTrue(self.convert_history())
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.meta_get(images.UPGRADE_DONE), finished)
            self.assertEqual(len(store.suppression_rows(images.TRANSITION)), 2)

    @contextmanager
    def locked(self):
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            yield

    def test_wiki_ledger_image_recovery_d01_repin_cas(self):
        self.seed('repin', 'disabled', released=False)
        target = self.path('repin')
        key = self.target('repin')
        with pipeline.open_pipeline(self.root) as store:
            lineage = store.current_image_lineage(key)
            old = store.get_suppression('card_image', key)
        replacement = target.with_suffix('.replacement')
        replacement.write_bytes(target.read_bytes())
        os.replace(replacement, target)
        self.assertNotEqual(target.stat().st_ino, old['payload']['inode'])

        def repin(image, authorize):
            with pipeline.open_pipeline(self.root) as store:
                return store.repin_card_inode(self.root, self.wiki, target.relative_to(self.wiki),
                                              expected_image=image, origin=lineage['originKey'],
                                              operation_id='pin', lock_context=self.locked, authorize=authorize)

        self.assertFalse(repin(old, lambda: False))
        self.assertTrue(repin(old, lambda: True))
        self.assertFalse(repin(old, lambda: True))
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.current_image_lineage(key)['originKey'], lineage['originKey'])
            self.assertEqual(store.get_suppression('card_image', key)['payload'], {'inode': target.stat().st_ino})
            self.assertEqual(len(store.suppression_rows(images.TRANSITION)), 2)

    def test_wiki_ledger_image_repin_cas_replacement_and_recovery(self):
        for name, valid in (('roll-forward', True), ('lost-authority', False), ('same-bytes', True)):
            with self.subTest(name=name):
                self.seed(name, 'disabled', released=False)
                target, key = self.path(name), self.target(name)
                before = target.read_bytes()
                drifted = before.replace(b'records', b'confirms')
                target.write_bytes(drifted)
                original_inode = target.stat().st_ino
                with pipeline.open_pipeline(self.root) as store:
                    old = store.get_suppression('card_image', key)
                    origin = store.current_image_lineage(key)['originKey']
                observed = hashlib.sha256(drifted).hexdigest()
                transition = {'role': 'repair', 'sourceRevisions': [self.rev]}
                transition['repin'] = {'targetPath': key, 'origin': origin, 'workId': name,
                                       'liveInode': original_inode, 'liveSha': observed, 'ledgerImage': old,
                                       'authority': {'source': self.rev, 'branch': 'fixture'}}

                def run(content):
                    return pipeline.publish_card(self.root, self.wiki, target.relative_to(self.wiki), content,
                                                 expected_target_sha=observed, lock_context=self.locked,
                                                 transition=transition, authorize_repin=lambda proof: proof['origin'] == origin)

                if name == 'same-bytes':
                    self.assertEqual(run(drifted).state, 'published')
                    self.assertEqual(target.stat().st_ino, original_inode)
                else:
                    with patch.object(publish, '_finish_then_drop_temp', side_effect=InterruptedError):
                        with self.assertRaises(InterruptedError):
                            run(before)
                    self.assertEqual(target.read_bytes(), before)
                    outcomes = pipeline.recover_publishes(self.root, self.wiki, lock_context=self.locked,
                                                          authorize_repin=lambda proof: valid and proof['origin'] == origin)
                    self.assertEqual([x.state for x in outcomes], ['published' if valid else 'aborted'])
                with pipeline.open_pipeline(self.root) as store:
                    image = store.get_suppression('card_image', key)
                    if valid:
                        life = store.current_image_lineage(key)
                        self.assertEqual((life['originKey'], life['workId']), (origin, name))
                        self.assertEqual(image['payload'], {'inode': target.stat().st_ino})
                        self.assertEqual(image['bodyHash'], hashlib.sha256(target.read_bytes()).hexdigest())
                    else:
                        self.assertEqual((image, target.read_bytes()), (old, drifted))

    def test_wiki_ledger_publish_and_verify_resume_p18(self):
        from memvane.wiki.dedup.wiki_dedup_resolve import _publish_keeper

        self.seed('keeper', 'disabled', released=False)
        key, target = self.target('keeper'), self.path('keeper')
        before = target.read_bytes()
        candidate = before.replace(b'The source records', b'The source directly records')
        class Stop(BaseException):
            pass

        with self.locked(), patch.object(publish, '_finish_then_drop_temp', side_effect=Stop), self.assertRaises(Stop):
            _publish_keeper(self.root, self.wiki, target, before, candidate.decode())
        self.assertEqual(target.read_bytes(), candidate)
        self.assertEqual(len(pipeline.recover_publishes(self.root, self.wiki)), 1)
        self.assertEqual(pipeline.recover_publishes(self.root, self.wiki), [])
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(len(store.suppression_rows(images.TRANSITION)), 2)
            self.assertEqual(store.current_image_lineage(key)['role'], 'dedup_keeper')

    def test_p01_p04_publication_writer_exits_at_each_durable_boundary(self):
        fake = FakeEngines({'verify': PASS}).install(self)
        for released in (True, False):
            for mode, reboot in (('p01', False), ('p02', False), ('p03', False), ('p04', False), ('p04', True)):
                with self.subTest(released=released, mode=mode, reboot=reboot):
                    name = f'{mode}-{int(released)}-{int(reboot)}'
                    self.start_project(name)
                    self.stop_writer(name, mode, released)
                    path, key = self.path(name), self.target(name)
                    temps = list(path.parent.glob('.publish-*.tmp'))
                    self.assertEqual(len(temps), int(mode in ('p02', 'p03')))
                    self.assertEqual(path.exists(), mode == 'p04')
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        self.assertEqual(len(store.verify_job_records([key])), 1)
                        self.assertEqual(len(store.open_publish_txns()), int(mode in ('p03', 'p04')))
                        self.assertEqual(store.generation_records([key]), [])
                    for temp in temps:
                        stamp = time.time() - publish.ORPHAN_TEMP_MIN_AGE_SECONDS - 1
                        os.utime(temp, (stamp, stamp))
                    original_fstat = os.fstat

                    def moved_device(fd):
                        info = list(original_fstat(fd))
                        info[2] += 1
                        return os.stat_result(info)

                    if reboot:
                        with patch.object(os, 'fstat', moved_device):
                            recovered = pipeline.recover_publishes(self.root, self.wiki)
                    else:
                        recovered = pipeline.recover_publishes(self.root, self.wiki)
                    self.assertEqual([item.state for item in recovered],
                                     ['published'] if mode in ('p03', 'p04') else [])
                    before = len(fake.calls)
                    if not path.exists():
                        self.run_verify()
                        self.assertEqual(len(fake.calls), before)
                        self.seed(name, 'review', released=False)
                    self.assertTrue(self.convert_history())
                    self.run_verify()
                    self.assertIn('\nstatus: verified\n', path.read_text())
                    self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
                    self.run_verify()
                    self.assertEqual(len(fake.calls), before + 1)
                    self.assertEqual(pipeline.recover_publishes(self.root, self.wiki), [])
                    self.assertEqual(list(path.parent.glob('.publish-*.tmp')), [])
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        self.assertEqual(len(store.generation_records([key])), 1)
                        self.assertEqual(store.open_verify_jobs(), [])

    def test_p05_p07_verification_writer_resumes_without_duplicate_calls(self):
        fake = FakeEngines({'verify': PASS}).install(self)
        for released in (True, False):
            for mode in ('p05', 'p06', 'p07-before', 'p07-after'):
                with self.subTest(released=released, mode=mode):
                    self.start_project(f'{mode}-{int(released)}')
                    self.seed('review', 'review', released=released)
                    self.stop_writer('review', mode, released)
                    path, key = self.path('review'), self.target('review')
                    self.assertEqual((self.root / 'entered').read_bytes(), b'x')
                    self.assertEqual('\nstatus: verified\n' in path.read_text(), mode != 'p06')
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        original, = store.verify_job_records([key])
                        self.assertEqual(original['payload']['_verdict']['verdict'], 'pass')
                        self.assertEqual(len(store.open_publish_txns()), int(mode == 'p07-before'))
                    if mode == 'p05':
                        leftover, = path.parent.glob('.publish-*.tmp')
                        stamp = time.time() - publish.ORPHAN_TEMP_MIN_AGE_SECONDS - 1
                        os.utime(leftover, (stamp, stamp))
                    self.assertEqual([item.state for item in pipeline.recover_publishes(self.root, self.wiki)],
                                     ['published'] if mode == 'p07-before' else [])
                    self.assertTrue(self.convert_history())
                    self.run_verify()
                    self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
                    self.run_verify()
                    self.assertEqual(len(fake.calls), 0)
                    self.assertIn('\nstatus: verified\n', path.read_text())
                    self.assertEqual(list(path.parent.glob('.publish-*.tmp')), [])
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        row, = store.verify_job_records([key])
                        self.assertEqual((row['jobId'], row['state']), (original['jobId'], 'done'))
                        self.assertEqual(len(store.generation_records([key])), 1)

    def test_wiki_ledger_review_history_h08_h17(self):
        from memvane.wiki.dedup.wiki_dedup_resolve import _publish_keeper
        from memvane.wiki.lifecycle.wiki_source_retire import record_source_revisions

        self.seed('keeper', 'review')
        self.seed('backfill', 'no-revision')
        self.assertTrue(self.convert_history())
        keeper = self.path('keeper')
        before = keeper.read_bytes()
        with self.locked():
            self.assertIsNone(_publish_keeper(self.root, self.wiki, keeper, before,
                                              before.decode().replace('records', 'confirms')))
        backfill = self.path('backfill')
        self.assertEqual(record_source_revisions(self.root, self.wiki, None, backfill, backfill.read_text(), [self.rev]),
                         'recorded')
        for name in ('keeper', 'backfill'):
            self.assertEqual(self.outcome(name)['result'], 'current_history_missing')
        fake = FakeEngines({'verify': PASS}).install(self)
        counts = verify.reconcile_unreviewed(self.root, self.config)
        self.assertEqual((counts['queued'], counts['legacyUnverified']), (2, 0))
        self.run_verify()
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
