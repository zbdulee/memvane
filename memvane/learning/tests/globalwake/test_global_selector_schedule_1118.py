"""Inventory retry and trainer admission through the Selector and queue writers."""
import fcntl
import os
import sqlite3
from unittest.mock import patch

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.learning.tests.integration.test_global_selector import READY


class DurableInventoryRetry(GlobalWakeFixture):
    def _clear_scan(self):
        current = apply.read_schedule(self.selector)
        apply.write_schedule(self.selector, complete_scan_seq=current['scheduleSeq'], pending=False)

    def _handoff(self):
        return selector.handoff_from_project(self.root, self.project, now=self.now, queue=self.queue)

    def _assert_applied_once(self):
        self.assertEqual(len(self.train_calls), 1)
        job, = self.ledger()
        self.assertEqual(job[1], 'applied')
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption WHERE job_id=?', (job[0],)), [(1,)])
        journal = apply.read_journal(self.selector)
        self.assertEqual((journal['phase'], journal['new_pointer']), ('activated', apply.read_pointer(self.selector)))

    def test_inventory_deferrals_arm_durable_scan_or_retain_project_wake(self):
        vetoes = [ResourceDeferred('learning_compute_busy', {'gate': name}) for name in ('control', 'compute')]
        vetoes += [ResourceDeferred(reason) for reason in ('learning_deferred_inference', 'learning_deferred_resource',
                   'learning_prepare_budget', 'global_inventory_unverified')]
        vetoes += [OSError('fixture unavailable'), sqlite3.OperationalError('fixture busy')]
        for veto in vetoes:
            with self.subTest(veto=veto):
                self._clear_scan()
                with patch.object(selector, 'eligible_projects', side_effect=veto):
                    with patch.object(selector, '_write_schedule', side_effect=ResourceDeferred('global_schedule_busy')):
                        self.assertEqual(self._handoff()['status'], 'deferred_resource')
                    self.assertFalse(apply.read_schedule(self.selector)['reconcilePending'])
                    self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
                    self.assertTrue(apply.read_schedule(self.selector)['reconcilePending'])
                self.assertEqual((self.queue.pending(), self.train_calls), ([], []))
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_inventory_busy_commit_then_duplicate_handoff(self):
        self._clear_scan()
        with patch.object(selector, 'eligible_projects', side_effect=ResourceDeferred('learning_compute_busy')):
            self._handoff()
            saved = apply.read_schedule(self.selector)
            self._handoff()
            self._handoff()
            self.assertEqual(apply.read_schedule(self.selector), saved)
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_schedule_commit_boundaries_converge_on_one_dispatch(self):
        self._clear_scan()
        with patch.object(selector, 'schedule_if_needed', return_value={'status': 'scheduled'}):
            self.add_gold()

        before = apply.read_schedule(self.selector)
        with patch.object(selector, '_write_schedule', side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self._handoff()
        self.assertEqual(apply.read_schedule(self.selector), before)
        self.assertEqual(self.queue.pending(), [])

        with patch.object(selector, '_offer_wake', side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self._handoff()
        self.assertTrue(apply.read_schedule(self.selector)['reconcilePending'])
        self.assertEqual((self.queue.pending(), self.train_calls), ([], []))
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.train_calls), self.calls('SELECT count(*) FROM global_consumption')), (1, [(2,)]))
        journal = apply.read_journal(self.selector)
        self.assertEqual((journal['phase'], journal['new_pointer']), ('activated', apply.read_pointer(self.selector)))
        self.assertFalse(self.timer_pass())
        self.assertEqual(self.queue.pending(), [])

    def test_scan_hold_advances_once_per_inventory_deferral(self):
        self._clear_scan()
        with patch.object(selector, 'eligible_projects', side_effect=ResourceDeferred('global_inventory_unverified')):
            self._handoff()
            saved = apply.read_schedule(self.selector)
            steps = [min(60 * 2**n, rules.REARM_SECONDS) for n in range(13)]
            for expected in steps:
                self.assertEqual(self.dispatch_due(), 1)
                self.assertEqual(self.calls('SELECT obligation,backoff FROM global_wake_holds'), [('scan', expected)])
                self._handoff()
                self.assertEqual(apply.read_schedule(self.selector), saved)
                self.assertTrue(self.timer_pass())
                self.assertEqual(self.queue.pending(), [])
            before = self.calls('SELECT until,backoff FROM global_wake_holds')
            self.advance(-3)
            self.assertTrue(self.timer_pass())
            corrected = self.calls('SELECT until,backoff FROM global_wake_holds')
            self.assertNotEqual(before, corrected)
            self.assertTrue(self.timer_pass())
            self.assertEqual(self.calls('SELECT until,backoff FROM global_wake_holds'), corrected)
            self.assertEqual(self.train_calls, [])
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_pending_index_demand_still_blocks_global_start(self):
        report = {**READY, 'observed_at_mono': self.tick}
        anchor_policy = selector.eligible_projects()[0]['policy']
        with self.coord.training(anchor_policy, report):
            self.coord.index_check(anchor_policy, report)
        self.assertTrue(self.coord.priority_work())
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch_due(), 1)
        self.assert_no_jobs_or_cycles()
        self.assertEqual(self.train_calls, [])
        self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_inventory_empty_settles_retry(self):
        self.assertEqual(self.cycle()['status'], 'applied')
        with patch.object(selector, 'eligible_projects', side_effect=ResourceDeferred('global_inventory_unverified')):
            self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self._schedule(), (False, None))
        self.assertFalse(self.timer_pass())
        self.assertEqual(self.queue.pending(), [])
        self._assert_applied_once()

    def test_old_ack_and_schedule_cas_keep_newer_same_second_intent(self):
        old = self.offer()
        self.assertEqual(old, 'queued')
        claimed, = self.queue.pending()
        saved = []

        def interleave(stage):
            if stage != 'activated':
                return
            with patch.object(selector, 'schedule_if_needed', return_value={'status': 'scheduled'}):
                self.add_gold()
            self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
            saved.append(apply.read_schedule(self.selector))

        self.assertEqual(self.dispatch(fault=interleave)['runs'], 1)
        self.assertEqual(len(saved), 1)
        self.assertEqual(apply.read_schedule(self.selector), saved[0])
        newer, = self.queue.pending()
        self.assertNotEqual(claimed['revision'], newer['revision'])
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), 2)
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(2,)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])

    def test_index_probe_contention_defers_trainer_start_without_failure(self):
        report = {**READY, 'observed_at_mono': self.tick}
        policy = selector.eligible_projects()[0]['policy']
        with self.coord.training(policy, report):
            pass  # The real trainer gate leaves a lock inode for the next probe.
        lock = os.stat(self.coord.root / 'trainer.lock')
        flock = fcntl.flock
        attempts = []

        def at_probe(fd, operation):
            flock(fd, operation)
            if not attempts and os.path.samestat(os.fstat(fd), lock):
                attempts.append(None)
                attempts[-1] = self.cycle()

        for mode in ('query', 'cold'):
            with self.subTest(mode=mode), patch.object(fcntl, 'flock', side_effect=at_probe):
                attempts.clear()
                self.coord.index_check(policy, report, mode=mode)
                result, = attempts
                self.assertEqual((result['reason'], result['resources']['gate']), ('learning_compute_busy', 'trainer'))
                self.assert_no_jobs_or_cycles()
                self.assertEqual(self.train_calls, [])
                self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_account_runtime_arms_upgrade_scan_without_project_wake(self):
        from memvane.learning import selector_maintenance
        from memvane.learning.context_learning import global_selector_hint

        self._clear_scan()
        jobs = []

        def record_request(decision, *, origin):
            self.assertEqual(origin, 'global')
            self.assertTrue(apply.read_schedule(self.selector)['reconcilePending'])
            self.assertEqual(self.queue.pending(), [])
            jobs.append(decision['projectRoot'])
            return {'status': 'spawned'}

        with patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': '0'}), \
                patch('memvane.kernel.memvane_version.plugin_version', return_value='99.0.0'), \
                patch.object(selector_maintenance, 'request', side_effect=record_request):
            self.assertTrue(global_selector_hint.recovery_pending())
            self.assertTrue(self.timer_pass())

        self.assertEqual(jobs, [str(self.project)])
        wake, = self.queue.pending()
        self.assertEqual(wake['kind'], rules.WAKE_KIND)
        self.assertEqual(len(self.train_calls), 0)
        self.assertEqual(self.dispatch()['runs'], 1)
        self._assert_applied_once()
