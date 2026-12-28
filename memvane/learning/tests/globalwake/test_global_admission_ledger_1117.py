"""Durable Selector recovery at real ledger, schedule and queue boundaries."""

import fcntl
import os
import sqlite3
from unittest.mock import patch

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_handoff as selector_handoff
from memvane.learning.context_learning import global_selector_apply as metadata
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.runtime import api as runtime, runtime_work
from memvane.runtime.types import WakeRetry
from tests.support.case import FixtureCase
from tests.support.released_writer import ReleasedWriter
from memvane.learning.tests.integration import global_admission_fixture as wake_fixture
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from memvane.learning.tests.integration.test_global_selector import _RecordingTrainer


class Interrupted(BaseException):
    pass


class LedgerRecovery(FixtureCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.old = ReleasedWriter(cls, 'v1.1.16')

    def setUp(self):
        super().setUp()
        self.now = 1796330000.
        self.target = selector.global_root(self.home, create=True)
        wake_root = self.tmp / 'wake'
        wake_root.mkdir(mode=0o700)
        self.queue = runtime.wake_queue(wake_root, wall=lambda: self.now)
        self.job_id = 'global-' + 'a'*20

    def write_job(self):
        selector._ensure_job_rows(self.target, self.job_id, 'family', [], 'c'*64, 'view', self.now)

    def defer(self, exc=None):
        if exc is None:exc=ResourceDeferred('learning_deferred_resource')
        return selector._record_train_error(self.target, self.job_id, exc, self.now)

    def job(self):
        with selector._db(self.target, read_only=True) as connection:
            return connection.execute('SELECT job_id,status,attempts,failures,retry_at FROM global_jobs').fetchone()

    def offer(self):
        return self.queue.offer(rules.WAKE_KIND, str(self.target), now=self.now)

    def reconcile(self):
        """One periodic check at the current time; a wake it offers is run-now."""
        return recovery.reconcile_wake(self.queue, self.now, home=self.home)

    def selector_rows(self):
        return [row for row in self.queue.pending() if row['kind'] == rules.WAKE_KIND]

    def drain(self, execute):
        return runtime_work.drain(self.queue, execute=execute, ready=lambda: True,
                                  wall=lambda: self.now, clock=lambda: 1000., max_runs=1)

    def test_global_crash_before_job_commit_reclaims_running_wake(self):
        self.offer()
        def stop(_row):raise Interrupted()
        with self.assertRaises(Interrupted):self.drain(stop)
        row, = self.queue.pending()
        self.assertEqual((row['status'], row['attempts']), ('running', 0))
        self.assertFalse((self.target / rules.DATABASE_NAME).exists())
        calls = []
        self.assertEqual(self.drain(lambda item: calls.append(item['revision']) or True)['runs'], 1)
        self.assertEqual((calls, len(self.queue.pending())), ([row['revision']], 0))

    def test_global_wake_commit_before_spawn_survives_restart(self):
        self.write_job()
        self.defer()
        self.now = self.job()[4]
        self.assertTrue(self.reconcile())
        before, = self.queue.pending()
        self.queue = runtime.wake_queue(self.queue.root, wall=lambda: self.now)
        self.assertTrue(self.reconcile())
        self.assertEqual(self.queue.pending(), [before])
        calls = []
        self.assertEqual(self.drain(lambda row: calls.append(row['revision']) or True)['runs'], 1)
        self.assertEqual(calls, [before['revision']])

    def test_global_check_offers_nothing_before_the_ledger_due(self):
        self.write_job()
        self.defer()
        due = self.job()[4]
        self.now = due - 1
        self.assertTrue(self.reconcile())
        self.assertEqual(self.queue.pending(), [])
        self.now = due
        self.assertTrue(self.reconcile())
        row, = self.queue.pending()
        self.assertEqual((row['kind'], row['due'], row['reason']), (rules.WAKE_KIND, due, None))

    def test_global_retained_wake_runs_after_promotion(self):
        self.write_job()
        self.defer()
        with patch.object(runtime_work, 'MAX_WAKES', 2):
            self.queue.offer('laya-sync', '/synthetic/a', now=self.now)
            self.queue.offer('laya-sync', '/synthetic/b', now=self.now)
            self.assertTrue(self.reconcile())
            with self.queue.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM wake_overflow WHERE kind=?',
                                            (rules.WAKE_KIND,)).fetchone()[0], 0)
            self.now = self.job()[4]
            self.assertTrue(self.reconcile())
            self.assertEqual(self.selector_rows(), [])
            self.drain(lambda _: True)
            self.drain(lambda _: True)
            row, = self.queue.pending()
            self.assertEqual((row['kind'], row['due']), (rules.WAKE_KIND, self.now))
            handled = []
            self.assertEqual(self.drain(lambda wake: handled.append(wake['id']) or True)['runs'], 1)
            self.assertEqual((handled, self.queue.pending()), ([row['id']], []))

    def test_global_dropped_offer_reconciles_after_capacity_frees(self):
        self.write_job()
        self.defer()
        original = self.job()
        self.now = original[4]
        with patch.object(runtime_work, 'MAX_WAKES', 2), patch.object(runtime_work.wake_policy, 'MAX_OVERFLOW', 0):
            self.queue.offer('laya-sync', '/synthetic/a', now=self.now)
            self.queue.offer('laya-sync', '/synthetic/b', now=self.now)
            self.assertTrue(self.reconcile())
            self.assertEqual(self.selector_rows(), [])
            self.drain(lambda _: True)
            self.drain(lambda _: True)
            self.assertTrue(self.reconcile())
            row, = self.queue.pending()
            self.assertEqual((row['due'], self.job()), (self.now, original))

    def test_global_reconcile_retries_transient_store_failure(self):
        self.write_job()
        self.defer()
        original = self.job()
        self.now = original[4]
        with sqlite3.connect(self.target/rules.DATABASE_NAME) as db:
            db.execute('PRAGMA busy_timeout=0')
            db.execute('BEGIN EXCLUSIVE')
            self.assertTrue(self.reconcile())
            self.assertEqual(self.queue.pending(), [])
        self.assertTrue(self.reconcile())
        wake, = self.queue.pending()
        self.assertEqual((wake['due'], self.job()), (original[4], original))
        self.assertEqual(self.drain(lambda _: True)['runs'], 1)

    def test_global_retry_wall_rollback_does_not_extend_beyond_interval(self):
        self.write_job()
        self.defer(ValueError('trainer_failed'))
        original = self.job()
        self.now -= 21600
        stepped_back = self.now
        self.assertTrue(self.reconcile())
        revised = self.job()
        self.assertEqual(revised, (*original[:4], stepped_back+10800))
        self.assertTrue(self.reconcile())
        self.assertEqual((self.job(), self.queue.pending()), (revised, []))
        self.now = revised[4]
        self.assertTrue(self.reconcile())
        self.assertEqual(self.drain(lambda _: True)['runs'], 1)
        self.assertEqual(self.queue.pending(), [])

    def test_global_orphan_recovery_is_independent_of_project_learning(self):
        self.queue.offer('learning', '/synthetic/project', now=self.now)
        for _ in range(33):
            self.drain(lambda _: False)
            pending, = self.queue.pending()
            self.now = pending['due']
        self.now -= 10801
        self.write_job()
        self.defer()
        self.now = self.job()[4]
        self.assertTrue(self.reconcile())
        self.assertIn(pending, self.queue.pending())
        self.assertEqual((pending['attempts'], len(self.queue.pending())), (33, 2))
        kinds = []
        self.assertEqual(self.drain(lambda row: kinds.append(row['kind']) or True)['runs'], 1)
        self.assertEqual((kinds, self.queue.pending()), (['global-selector'], [pending]))

    def test_global_reconcile_commit_before_offer_recovers_from_armed_hint(self):
        self.write_job()
        self.defer()
        saved = metadata.write_schedule(self.target, next_check=self.now+5)
        self.now = self.job()[4]
        with patch.object(self.queue, 'offer', side_effect=Interrupted):
            with self.assertRaises(Interrupted):self.reconcile()
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual(metadata.read_schedule(self.target), saved)
        self.assertTrue(recovery.recovery_pending(home=self.home))
        self.assertTrue(self.reconcile())
        self.assertEqual((len(self.queue.pending()), self.queue.pending()[0]['due']), (1, self.now))

    def test_global_idle_hint_prevents_repeat_hook_timer_spawn(self):
        legacy = 'from memvane.learning.context_learning.global_selector_apply import write_schedule; ' \
                 'from pathlib import Path; import sys; write_schedule(Path(sys.argv[1]), last_check=float(sys.argv[2]))'
        self.old.run(legacy, self.target, self.now)
        called = []
        def hook():
            if recovery.recovery_pending(home=self.home):
                called.append(self.reconcile())
        hook()
        self.assertEqual((called, self.queue.pending()), ([False], []))
        self.assertFalse(metadata.read_schedule(self.target)['reconcilePending'])
        hook()
        self.assertEqual(called, [False])

    def test_global_schedule_handoff_merges_without_training_lock(self):
        fd = runtime.coordination_lock(self.target/'global-selector.lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            first = metadata.write_schedule(self.target, next_check=self.now+80)
            second = metadata.write_schedule(self.target, last_trained=self.now, next_check=self.now+120)
            self.assertEqual((second['scheduleSeq'], second['nextCheckAtEpoch'], second['lastTrainedAtEpoch']),
                             (first['scheduleSeq']+1, self.now+80, self.now))
            self.assertTrue(second['reconcilePending'])
            self.assertEqual(self.queue.pending(), [])
        finally:
            os.close(fd)

    def test_global_same_second_cycles_have_deterministic_history_and_consumption(self):
        from memvane.learning.context_learning.global_selector_read import inspect_global_state

        ids = ['global-'+'f'*20,'global-'+'0'*20]
        for job in ids:selector._ensure_job_rows(self.target, job, 'family', [], 'c'*64, 'view', self.now)
        self.assertEqual([row['cycleId'] for row in inspect_global_state(self.target)['recentCycles']], ids[::-1])
        with selector._db(self.target, read_only=True) as ds:
            self.assertEqual(ds.execute('SELECT count(*) FROM global_consumption').fetchone(), (0,))

    def test_global_idle_clear_cannot_erase_a_concurrent_obligation(self):
        self.assertFalse(self.reconcile())
        idle = metadata.read_schedule(self.target)
        self.assertFalse(idle['reconcilePending'])
        submitted = metadata.write_schedule(self.target, next_check=self.now)
        self.assertIsNone(metadata.write_schedule(self.target, complete_scan_seq=idle['scheduleSeq'], pending=False))
        self.assertEqual(metadata.read_schedule(self.target), submitted)
        self.assertTrue(self.reconcile())
        self.assertEqual(len(self.queue.pending()), 1)

    def test_empty_gold_scan_does_not_clear_newer_handoff_schedule(self):
        first = metadata.write_schedule(self.target, next_check=self.now)
        newer = metadata.write_schedule(self.target, next_check=self.now)
        self.assertEqual((newer['scheduleSeq'], newer['nextCheckAtEpoch']), (first['scheduleSeq']+1, self.now))
        self.assertIsNone(metadata.write_schedule(self.target, pending=False, complete_scan_seq=first['scheduleSeq']))
        self.assertEqual(metadata.read_schedule(self.target), newer)
        self.assertTrue(self.reconcile())
        wake, = self.queue.pending()
        self.assertEqual(wake['due'], self.now)


class _YieldOnce(_RecordingTrainer):
    """The real trainer's resource stop on its first call, then a normal training."""
    def call(self, mode, request, result_path, *, cwd):
        if not self.calls:
            self.calls.append({'yielded': request['manifest_sha256']})
            raise ResourceDeferred('trainer_memory_budget', {'reason': 'memory_reserve', 'cleanup_confirmed': False})
        return super().call(mode, request, result_path, cwd=cwd)


class LedgerWakeRecovery(GlobalWakeFixture):
    """The same obligations through ``run_wake``, a real batch and product fault points."""

    def job(self):
        return self.calls('SELECT job_id,status,attempts,failures,retry_at FROM global_jobs')[0]

    def kinds(self, **overrides):
        seen = []
        with patch.object(selector, 'run_cycle', side_effect=lambda **kw: self.cycle(**{**overrides, **kw})):
            def execute(row):
                seen.append(row['kind'])
                return selector.run_wake(row)
            result = runtime_work.drain(self.queue, execute=execute, ready=lambda: True,
                                        wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)
        return result['runs'], seen

    def test_full_wake_queue_paces_registration_without_losing_scan(self):
        current = metadata.read_schedule(self.selector)
        metadata.write_schedule(self.selector, complete_scan_seq=current['scheduleSeq'], pending=False)
        with patch.object(selector, 'eligible_projects', side_effect=ResourceDeferred('global_inventory_unverified')):
            handoff = selector_handoff.handoff_from_project(self.root, self.project, now=self.now, queue=self.queue)
            self.assertEqual(handoff['status'], 'global_selector_scheduled')
        saved = metadata.read_schedule(self.selector)
        hold = recovery.wake.settle_pass

        def stop_hold(groot, now, *, after, **options):
            self.assertTrue(options['registration'])
            if after:
                hold(groot, now, **options)
            raise Interrupted()

        with patch.object(runtime_work, 'MAX_WAKES', 2), patch.object(runtime_work.wake_policy, 'MAX_OVERFLOW', 0):
            self.assertEqual(self.queue.offer('learning', str(self.project), now=self.now), 'queued')
            for after in (False, True):
                with self.subTest(hold_committed=after), patch.object(
                        recovery.wake, 'settle_pass', side_effect=lambda *args, **options: stop_hold(
                            *args, after=after, **options)), self.assertRaises(Interrupted):
                    self.timer_pass()
                self.assertEqual(metadata.read_schedule(self.selector), saved)
                self.assertEqual([row['kind'] for row in self.queue.pending()], ['learning'])
            self.assertEqual(self.calls('SELECT obligation,backoff FROM global_wake_holds'), [('scan', 60)])
            result = runtime_work.drain(self.queue, execute=lambda row: True, ready=lambda: True,
                                        wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)
            self.assertEqual(result['runs'], 1)
            self.assertTrue(self.timer_pass())
            self.assertEqual(self.queue.pending(), [])
            self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.train_calls), self.job()[1]), (1, 'applied'))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])

    def test_global_yield_leaves_the_ledger_due_and_no_wake(self):
        self.assertEqual(self.offer(), 'queued')
        trainer = lambda _: _YieldOnce(self.train_calls)
        self.assertEqual(self.dispatch(trainer_factory=trainer)['runs'], 1)
        saved = self.job()
        # The yield is not a trainer attempt: the attempt the start counted is given back.
        self.assertEqual(saved[1:4], ('deferred_resource', 0, 0))
        self.assertEqual((self.queue.pending(), self.ledger_due()), ([], saved[4]))
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual(self.dispatch_due(trainer_factory=trainer), 1)
        self.assertEqual((self.job()[:3], len(self.train_calls), self.queue.pending()), ((saved[0], 'applied', 1), 2, []))

    def _crash_after_deferral(self):
        """A trainer failure commits its future due, then the process stops before the wake settles."""
        self.assertEqual(self.offer(), 'queued')
        write = selector._record_train_error
        def commit_then_stop(*args, **kwargs):
            write(*args, **kwargs)
            raise wake_fixture.Interrupted()
        failing = lambda _: _RecordingTrainer(self.train_calls, fail=True)
        with patch.object(selector, '_record_train_error', side_effect=commit_then_stop):
            with self.assertRaises(wake_fixture.Interrupted):self.dispatch(trainer_factory=failing)
        saved = self.job()
        self.assertEqual((saved[1:], len(self.train_calls)),
                         (('retry_failed', 1, 1, self.now + rules.CHECK_INTERVAL_SECONDS), 1))
        return saved

    def _due_then_once(self, saved):
        self.assertEqual((self.queue.pending(), self.ledger_due(), self.job(), len(self.train_calls)),
                         ([], saved[4], saved, 1))
        self.advance(saved[4] - self.now - 1)
        self.assertTrue(self.timer_pass())
        self.assertEqual((self.kinds(), len(self.train_calls)), ((0, []), 1))
        self.advance(1)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.kinds(), (1, [rules.WAKE_KIND]))
        self.assertEqual((self.job()[:3], len(self.train_calls), self.queue.pending()), ((saved[0], 'applied', 2), 2, []))

    def test_global_crash_after_job_commit_before_offer(self):
        saved = self._crash_after_deferral()
        wake, = self.queue.pending()
        self.assertEqual(wake['status'], 'running')
        # The reclaimed wake finds the job before its due: the pass changes nothing and is ACKed.
        self.assertEqual(self.kinds(), (1, [rules.WAKE_KIND]))
        self._due_then_once(saved)

    def test_global_orphan_retry_recovers_from_empty_queue(self):
        saved = self._crash_after_deferral()
        wake_root = self.tmp / 'restarted-wakes'
        wake_root.mkdir(mode=0o700)
        self.queue = runtime.wake_queue(wake_root, wall=lambda: self.now)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.queue.pending(), [])
        self._due_then_once(saved)

    def test_v1116_bootstrap_reconciles_future_job_at_original_due(self):
        job = self.release_job(self.now, ('resource', 'learning_deferred_resource'))
        released = self.job()
        self.assertEqual(released[:2], (job, 'deferred'))
        self.assertGreater(released[4], self.now)
        self.assertTrue(self.timer_pass())
        self.assertEqual((self.queue.pending(), self.job()), ([], (job, 'deferred_resource', *released[2:])))
        self.assertEqual((self.kinds(), len(self.train_calls)), ((0, []), 0))
        self.advance(released[4] - self.now)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.kinds(), (1, [rules.WAKE_KIND]))
        self.assertEqual((self.job()[:2], len(self.train_calls), self.queue.pending()), ((job, 'applied'), 1, []))

    def test_global_transient_failures_keep_the_obligation_in_the_ledger(self):
        import errno
        from memvane.learning.context_learning import global_selector_read as read
        self.offer()
        for _ in range(runtime_work.wake_policy.LEARNING_RETRY_CAP_ATTEMPTS - 1):
            self.assertEqual(runtime_work.drain(self.queue, execute=lambda _: False, ready=lambda: True,
                                                wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)['runs'], 1)
            self.advance(self.queue.pending()[0]['due']-self.now)
        original, = self.queue.pending()
        self.assertEqual(original['attempts'], 287)
        from memvane.learning.context_learning import project_scope
        causes = (
            lambda: patch.object(project_scope, 'require', side_effect=ResourceDeferred('learning_deferred_inference')),
            lambda: patch.object(read, '_verified_namespace', side_effect=OSError(errno.EIO, 'io')),
            lambda: patch.object(read, '_open_project_db', side_effect=sqlite3.OperationalError('database is locked')),
        )
        # Each transient stop is ACKed: the scan due it left is held in the ledger, never dropped.
        for fault in causes:
            with fault():
                self.assertEqual(self.dispatch_due(), 1)
            self.assertEqual(self.queue.pending(), [])
            self.assertGreater(self.ledger_due(), self.now)
        for lock in ('global-schedule.lock', 'global-apply.lock'):
            fd = runtime.coordination_lock(self.selector/lock)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.dispatch_due(), 1)
            finally:
                os.close(fd)
            self.assertEqual(self.queue.pending(), [])
            self.assertGreater(self.ledger_due(), self.now)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger()[0][1], len(self.train_calls), self.queue.pending()), ('applied', 1, []))

    def test_global_job_due_wins_across_schedule_write_crash(self):
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch(trainer_factory=lambda _: _RecordingTrainer(self.train_calls, fail=True))['runs'], 1)
        saved = self.job()
        self.assertEqual(saved[1:4], ('retry_failed', 1, 1))
        write = selector._write_schedule
        for after in (False, True):
            with self.subTest(after=after):
                def interrupt(*args, **kwargs):
                    if after:write(*args, **kwargs)
                    raise Interrupted()
                # New gold not yet handed off; its handoff's schedule write stops before or after its rename.
                with patch.object(selector_handoff, 'schedule_if_needed', return_value={'status': 'scheduled', 'freshGold': 1}):
                    self.add_gold()
                with patch.object(selector, '_write_schedule', side_effect=interrupt):
                    with self.assertRaises(Interrupted):selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)
                self.assertTrue(self.timer_pass())
                self.assertEqual((self.queue.pending(), self.ledger_due(), self.job()), ([], saved[4], saved))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), 2)
