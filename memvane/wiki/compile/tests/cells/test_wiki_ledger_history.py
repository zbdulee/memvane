"""Persisted image-history cells using the live writer and the v1.1.17 archive."""
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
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
        self.project = make_project(self.home, git=False)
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
        self.seed('interrupted', 'review')
        self.seed('interrupted', 'interrupt')
        self.assertTrue(self.convert_history())
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        fake = FakeEngines({'verify': PASS}).install(self)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.suppression_rows('review_recovery'), {})

    def test_wiki_ledger_review_history_h19_tagged_exhaustion(self):
        self.seed('interrupted', 'review')
        self.seed('interrupted', 'interrupt')
        self.seed('interrupted', 'interrupt')
        self.assertEqual((self.root / 'entered').read_bytes(), b'xx')
        self.seed('interrupted', 'stall')
        self.assertTrue(self.convert_history())
        self.assertEqual((self.root / 'entered').read_bytes(), b'xx')
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 1)
        fake = FakeEngines({'verify': PASS}).install(self)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)

    def test_wiki_ledger_review_history_h20_h21_native_open_then_exhausted(self):
        from memvane.wiki.compile import wiki_compile_worker as owner
        from memvane.wiki.engines import api as engines
        from memvane.wiki.engines.execution import _InvocationReason

        self.seed('interrupted', 'review', released=False)
        no_charge = _InvocationReason('resource_deferred', 'admission')
        with patch.object(engines, 'run_extractor', return_value=(None, no_charge, 75)):
            self.run_verify()
        command, options = self.writer_process('interrupted', 'interrupt', released=False)
        for _ in range(2):
            result = subprocess.run(command, **options, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 41, result.stderr)
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        fake = FakeEngines({'verify': PASS}).install(self)
        report = owner._run_verify_pass(self.root, self.config, self.config['compile'])
        self.assertGreaterEqual(report['remaining'], 1)
        self.assertEqual(len(fake.calls), 0)
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)

    def test_wiki_ledger_review_history_h21_returned_failure_is_not_two_unreturned_entries(self):
        from memvane.wiki.engines import api as engines

        self.seed('returned', 'review', released=False)
        with patch.object(engines, 'run_extractor', return_value=(None, 'unconfirmed_extractor_exit', None)) as paid:
            self.run_verify()
            self.run_verify()
        self.assertEqual(paid.call_count, 2)
        for _ in range(2):
            self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], 0)
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.suppression_rows('review_recovery'), {})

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
