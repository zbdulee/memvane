"""Verify Selector admission through the durable product entry points."""

import json
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import project_scope
from memvane.learning.tests.integration.test_global_selector import READY, _RecordingTrainer
from memvane.kernel.resource_deferred import ResourceDeferred
from unittest.mock import patch


class ReleasedGlobalRecovery(GlobalWakeFixture):
    def test_v1116_global_priority_retry_uses_priority_state(self):
        job_id = self.release_job(self.now-11000, ('resource', 'learning_deferred_priority_work'))
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'deferred_priority')
        self.assertTrue(self.timer_pass())
        with patch.object(self.coord, 'priority_work', return_value=True):
            self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.queue.pending(), self.ledger(), len(self.train_calls)),
                         ([], [(job_id, 'deferred_priority', 1, 0)], 0))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job_id, 'applied', 2, 0)], 1))

    def test_v1116_global_yield_retry_preserves_recovery_evidence(self):
        job_id = self.release_job(self.now-11000, ('resource', 'trainer_failed:learning_yield'))
        manifest, = self.calls('SELECT manifest FROM global_jobs')[0]
        refs = json.loads(manifest)['sourceRefs']
        gold = read.collect_gold_cases(read.eligible_projects())
        payload_ids = {(case['project_root'], case['request_id']): case['train_payload']['request_id']
                       for case in gold}
        expected = [payload_ids[ref['projectRoot'], ref['requestId']] for ref in refs]
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.ledger(), [(job_id, 'deferred_priority', 1, 0)])
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(self.ledger(), [(job_id, 'applied', 2, 0)])
        self.assertEqual([row['request_ids'] for row in self.train_calls], [expected])
        self.assertEqual(self.calls('SELECT project_root,request_id FROM global_consumption'),
                         [(ref['projectRoot'], ref['requestId']) for ref in refs])

    def test_v1116_global_failed_retry_becomes_blocked_at_three(self):
        job_id = self.release_job(self.now-11000, ('failure', 'trainer_failed'), ('failure', 'trainer_failed'))
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'retry_failed')
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch(trainer_factory=lambda _: _RecordingTrainer(self.train_calls, fail=True))['runs'], 1)
        self.assertEqual(self.ledger(), [(job_id, 'blocked', 3, 3)])
        # The block is a trainer failure: only its rearm a day later remains, a model-free wait.
        saved = apply.read_schedule(self.selector)
        self.assertEqual((len(self.train_calls), self.queue.pending()), (1, []))
        self.assertEqual((saved['reconcilePending'], saved['nextCheckAtEpoch']), (True, None))
        self.assertEqual(self.calls('SELECT retry_at FROM global_jobs'), [(self.now + rules.REARM_SECONDS,)])

    def test_v1116_global_first_pass_supersedes_old_deferred_jobs(self):
        old = self.release_job(self.now-14000, ('resource', 'learning_deferred_resource'))
        self.add_gold()
        current = self.release_job(self.now-11000, ('resource', 'learning_deferred_resource'))
        self.assertNotEqual(current, old)
        self.assertEqual(len(selector.rotation_membership(self.project)[1]), 2)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(self.ledger(), [(old, 'superseded', 1, 0), (current, 'applied', 2, 0)])
        self.assertEqual((len(self.train_calls), selector.rotation_membership(self.project)[1]), (1, set()))
        self.assertEqual(self.calls('SELECT count(*),count(DISTINCT evidence_key) FROM global_consumption'), [(2, 2)])

    def test_v1116_global_future_current_retry_does_not_use_old_due(self):
        old = self.release_job(self.now-14000, ('resource', 'learning_deferred_resource'))
        self.add_gold()
        current = self.release_job(self.now-6400, ('resource', 'learning_deferred_resource'))
        passed_at = self.now
        self.assertTrue(self.timer_pass())
        self.assertEqual((self.queue.pending(), self.ledger_due()), ([], passed_at+4400))
        self.assertEqual((self.dispatch()['runs'], len(self.train_calls)), (0, 0))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self.now, passed_at+4400)
        self.assertEqual(self.ledger(), [(old, 'superseded', 1, 0), (current, 'applied', 2, 0)])
        self.assertEqual((len(self.train_calls), len(self.queue.pending())), (1, 0))

    def test_global_retryable_failure_has_failure_label_and_can_apply(self):
        self.assertEqual(self.offer(), 'queued')
        for failures in (1, 2):
            self.assertEqual(self.dispatch_due(trainer_factory=lambda _: _RecordingTrainer(self.train_calls, fail=True)), 1)
            self.assertEqual(self.queue.pending(), [])
            self.assertEqual(self.ledger()[0][1:], ('retry_failed', failures, failures))
            self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'retry_failed')
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self.ledger()[0][1:], ('applied', 3, 2))
        self.assertEqual((self.queue.pending(), len(self.train_calls)), ([], 3))

    def test_global_retry_does_not_supersede_on_incomplete_inventory(self):
        old = self.release_job(self.now-14000, ('resource', 'learning_deferred_resource'))
        self.add_gold()
        latest = self.release_job(self.now-11000, ('resource', 'learning_deferred_resource'))
        original = self.ledger()
        self.assertEqual(self.offer(), 'queued')
        with patch.object(project_scope, 'require', side_effect=ResourceDeferred('learning_deferred_inference')):
            self.assertEqual(self.dispatch()['runs'], 1)
        # Nothing is superseded; the pass's ledger read names the released deferral by its reason.
        self.assertEqual(([(row[0], row[2], row[3]) for row in self.ledger()], len(self.train_calls)),
                         ([(row[0], row[2], row[3]) for row in original], 0))
        self.assertEqual([row[1] for row in self.ledger()], ['deferred', 'deferred_resource'])
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self.ledger(), [(old, 'superseded', 1, 0), (latest, 'applied', 2, 0)])

    def test_v1116_unknown_defer_reason_retains_retry_and_safe_label(self):
        job_id = self.release_job(self.now-11000, ('resource', 'custom_unknown_reason'))
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'deferred_recovery')
        self.assertTrue(self.timer_pass())
        self.assertEqual((len(self.queue.pending()), self.ledger()), (1, [(job_id, 'deferred_recovery', 1, 0)]))

    def test_v1116_resource_defer_after_failure_retains_failure_count(self):
        job_id = self.release_job(self.now-11000, ('failure', 'trainer_failed'), ('resource', 'learning_deferred_resource'))
        self.assertTrue(self.timer_pass())
        self.assertEqual((len(self.queue.pending()), self.ledger(), len(self.train_calls)),
                         (1, [(job_id, 'deferred_resource', 2, 1)], 0))

    def test_v1116_interrupted_queued_job_resumes_without_receipt(self):
        job_id = self.release_job(self.now-12000, None)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.ledger(), [(job_id, 'queued', 1, 0)])
        self.assertFalse((self.selector/'cycles'/job_id/'train.json').exists())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job_id, 'applied', 2, 0)], 1))

    def test_v1116_resumed_receipt_still_closes_older_obsolete_jobs(self):
        obsolete = self.release_job(self.now-14000, ('resource', 'learning_deferred_resource'))
        self.add_gold()
        receipt = self.release_receipt()
        self.add_gold()
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(self.ledger()[:2], [(obsolete, 'superseded', 1, 0), (receipt, 'applied', 1, 0)])
        self.assertEqual(len(self.train_calls), 0)
        self.assertEqual(selector.inspect_global_selector()['currentJob']['cycleId'], receipt)

    def test_v1116_receipt_of_consumed_cases_is_superseded_not_applied(self):
        first = self.release_receipt()
        self.add_gold()
        overlapping = self.release_receipt()
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(self.ledger(), [(first, 'applied', 1, 0), (overlapping, 'queued', 1, 0)])
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual(self.dispatch_due(), 1)
        rows = self.ledger()
        self.assertEqual(rows[:2], [(first, 'applied', 1, 0), (overlapping, 'superseded', 1, 0)])
        self.assertEqual((rows[2][1], len(self.train_calls), self.queue.pending()), ('applied', 1, []))
        self.assertEqual(self.calls('SELECT count(*),count(DISTINCT evidence_key) FROM global_consumption'), [(2, 2)])

    def test_v1116_job_deferred_before_start_takes_the_new_reason_and_due(self):
        job_id = self.release_job(self.now-11000, ('resource', 'learning_deferred_priority_work'))
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'deferred_priority')
        low_memory = lambda _: {**READY, 'observed_at_mono': self.tick, 'available_mib': 5119}
        self.assertEqual(self.cycle(resource_probe=low_memory)['reason'], 'memory_reserve')
        self.assertEqual(self.calls('SELECT status,reason,retry_at,attempts,failures FROM global_jobs'),
                         [('deferred_resource', 'memory_reserve', self.now+300, 1, 0)])
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'deferred_resource')
        self.assertEqual(len(self.train_calls), 0)
        self.advance(300)
        self.assertEqual(self.cycle()['status'], 'applied')
        self.assertEqual(self.ledger(), [(job_id, 'applied', 2, 0)])
