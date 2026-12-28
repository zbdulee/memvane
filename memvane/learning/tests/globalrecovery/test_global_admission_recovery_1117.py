"""Verify Selector admission through the durable product entry points."""

from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_handoff as selector_handoff
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import project_scope, trainer_footprint
from memvane.learning.tests.integration.test_global_selector import READY, _RecordingTrainer
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.runtime import api as runtime, runtime_work
from memvane.runtime.types import WakeRetry
import fcntl
import os
import sqlite3
from unittest.mock import patch


class GlobalWakeRecovery(GlobalWakeFixture):
    def _dispatch_with(self, callback):
        with patch.object(selector, 'run_cycle', side_effect=self.cycle):
            return runtime_work.drain(self.queue, execute=callback, ready=lambda: True,
                                      wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)

    def _activation_fault(self, hold, unlock, *, kept):
        """``kept``: the pass could not write its ledger, so the runtime keeps the claimed wake."""
        lock = []
        self.assertEqual(self.offer(), 'queued')
        def after_activated(stage):
            if stage == 'activated':lock.append(hold())
        try:
            self.assertEqual(self.dispatch(fault=after_activated)['runs'], 1)
            self.assertEqual(len(lock), 1)
            applied = apply.read_pointer(self.selector)
            self.assertEqual(apply.read_journal(self.selector)['phase'], 'activated')
            self.assertEqual(len(self.train_calls), 1)
            self.assertEqual([entry[0] for entry in self.verify_calls], ['prepare', 'prepare', 'activate'])
            self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='blocked'"), [(0,)])
            rows = self.queue.pending()
        finally:
            for entry in lock:unlock(entry)
        self.assertEqual([(row['reason'], row['attempts'], row['status']) for row in rows],
                         [(selector.LEDGER_UNWRITABLE, 0, 'pending')] if kept else [])
        if not kept:self.assertGreater(self.ledger_due(), self.now)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.train_calls), len(self.verify_calls), len(self.queue.pending())), (1, 3, 0))
        self.assertEqual(apply.read_pointer(self.selector), applied)
        scheduled = apply.read_schedule(self.selector)
        self.assertEqual((scheduled['lastTrainedAtEpoch'], scheduled['nextCheckAtEpoch']),
                         (applied['completed_at_epoch'], None))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(1,)])

    def test_global_due_scope_resource_deferred_keeps_the_obligation(self):
        self.assertEqual(self.offer(), 'queued')
        durable = apply.read_schedule(self.selector)
        with patch.object(project_scope, 'require', side_effect=ResourceDeferred('learning_deferred_inference')):
            self.assertEqual(self.dispatch()['runs'], 1)
        # The wake is ACKed; the scan due stays in the ledger, held one retry.
        self.assertEqual((self.queue.pending(), apply.read_schedule(self.selector), len(self.train_calls)),
                         ([], durable, 0))
        self.assertEqual(self.ledger_due(), self.now + 60)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.queue.pending()), len(self.train_calls)), (0, 1))

    def test_global_gold_read_error_preserves_due_wake_and_batch(self):
        self.assertEqual(self.offer(), 'queued')
        with patch.object(read, '_open_project_db', side_effect=sqlite3.OperationalError('database is locked')):
            self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.queue.pending(), self.ledger_due(), len(self.train_calls)), ([], self.now + 60, 0))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.queue.pending()), len(self.train_calls)), (0, 1))

    def test_global_schedule_only_retry_recovers_without_project_handoff(self):
        available = 3788
        result = self.cycle(resource_probe=lambda _: {**READY, 'observed_at_mono': self.tick, 'available_mib': available})
        self.assertEqual((result['reason'], len(self.train_calls)), ('memory_reserve', 0))
        self.assert_no_jobs_or_cycles()
        due = apply.read_schedule(self.selector)['nextCheckAtEpoch']
        self.assertTrue(self.timer_pass())
        self.assertEqual((self.queue.pending(), self.ledger_due()), ([], due))
        self.assertEqual(self.dispatch()['runs'], 0)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.train_calls), len(self.calls('SELECT job_id FROM global_jobs'))), (1, 1))

    def test_global_cold_preflight_matches_training_reserve_without_attempt(self):
        low_memory = lambda _: {**READY, 'observed_at_mono': self.tick, 'available_mib': 5119}
        result = self.cycle(resource_probe=low_memory)
        self.assertEqual((result['reason'], result['retryInSeconds']), ('memory_reserve', 300))
        self.assertEqual(len(self.train_calls), 0)
        self.assert_no_jobs_or_cycles()
        self.assertEqual(apply.read_schedule(self.selector)['nextCheckAtEpoch'], self.now+300)

    def test_global_training_rechecks_the_same_envelope_with_a_fresh_sample(self):
        values = iter((5120, 5119, 5120, 5120))
        probes = []
        def observe(policy):
            value = next(values)
            probes.append((policy['maxRssMib']+policy['minAvailableMib'], value))
            return {**READY, 'observed_at_mono': self.tick, 'available_mib': value}
        result = self.cycle(resource_probe=observe)
        self.assertEqual(result['reason'], 'memory_reserve')
        self.assertEqual(len(self.train_calls), 0)
        self.assert_no_jobs_or_cycles()
        self.advance(300)
        self.assertEqual(self.cycle(resource_probe=observe)['status'], 'applied')
        self.assertEqual((len(self.train_calls), self.calls('SELECT attempts FROM global_jobs')), (1, [(1,)]))
        self.assertEqual(probes, [(5120, 5120), (5120, 5119), (5120, 5120), (5120, 5120)])

    def test_global_trainer_records_observed_footprint_with_policy_and_resources(self):
        requests = []
        class Measured(_RecordingTrainer):
            def call(self, mode, request, result_path, *, cwd):
                requests.append(request)
                response, _ = super().call(mode, request, result_path, cwd=cwd)
                return response, {'observed_peak_rss_kib': 1945*1024, 'resource_samples': 2}
        configs = []
        def factory(policy):
            configs.append(policy)
            return Measured(self.train_calls)
        with patch.object(trainer_footprint, 'record', wraps=trainer_footprint.record) as record:
            self.assertEqual(self.cycle(trainer_factory=factory)['status'], 'applied')
        record.assert_called_once_with(self.selector, configs[0],
                                       {'observed_peak_rss_kib': 1945*1024, 'resource_samples': 2})
        self.assertEqual(len(configs), 1)
        actual = trainer_footprint.admission_view(self.selector, configs[0])
        self.assertEqual((configs[0]['maxRssMib'], actual['maxRssMib'], actual['minAvailableMib']+actual['maxRssMib']),
                         (4096, 2918, 3942))
        request, = requests
        self.assertEqual(request['learning_control']['policy']['maxRssMib'], 4096)

    def test_training_peak_above_approved_cap_blocks_the_profile(self):
        stopped = []
        class OverBudget(_RecordingTrainer):
            def call(self, mode, request, result_path, *, cwd):
                stopped.append(request['manifest_sha256'])
                raise ResourceDeferred('trainer_memory_budget', {'observed_peak_rss_kib': 4097*1024,
                                                                  'cleanup_confirmed': True})
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch(trainer_factory=lambda _: OverBudget(self.train_calls))['runs'], 1)
        self.assertEqual((len(stopped), self.queue.pending()), (1, []))
        self.assertFalse((self.selector/trainer_footprint.NAME).exists())
        self.assertTrue((self.selector/trainer_footprint.LIMIT_NAME).is_file())
        self.assertEqual(self.calls('SELECT j.status,j.reason,j.failures,c.status FROM global_jobs j '
                                    'JOIN global_cycles c ON c.cycle_id=j.job_id'),
                         [('blocked', trainer_footprint.OVER_CAP, 0, 'failed')])
        current = selector.inspect_global_selector()['currentJob']
        self.assertEqual((current['status'], current['blockedReason']), ('blocked', trainer_footprint.OVER_CAP))
        # The same batch: the fence is final, so a repeated handoff sees no trainable gold and starts nothing.
        self.assertEqual(selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)['status'], 'no_new_gold')
        self.assertEqual((self._idle_ticks(), len(self.train_calls), len(stopped)), ([False, 0] * 4, 0, 1))
        self.add_gold()
        self.assertEqual(selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)['status'], 'scheduled')
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.train_calls), len(stopped), self.queue.pending()), (1, 1, []))

    def test_global_activation_only_schedules_remainder_when_proven(self):
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        saved = apply.read_schedule(self.selector)
        pointer = apply.read_pointer(self.selector)
        self.assertEqual((saved['lastTrainedAtEpoch'], saved['nextCheckAtEpoch'], saved['reconcilePending']),
                         (pointer['completed_at_epoch'], None, False))
        self.assertEqual((len(self.train_calls), len(self.queue.pending())), (1, 0))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
        self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertFalse(self.timer_pass())
        self.assertEqual(self.queue.pending(), [])

    def test_global_empty_check_clears_due_schedule_without_spin(self):
        self.assertEqual(self.cycle()['status'], 'applied')
        self.advance(rules.CHECK_INTERVAL_SECONDS)
        before = apply.write_schedule(self.selector, next_check=self.now)
        self.assertEqual(self.offer(), 'queued')
        with patch.object(selector, 'eligible_projects', wraps=selector.eligible_projects) as scan:
            self.assertEqual(self.dispatch()['runs'], 1)
        saved = apply.read_schedule(self.selector)
        self.assertEqual((saved['scheduleSeq'], saved['nextCheckAtEpoch'], scan.call_count),
                         (before['scheduleSeq']+1, None, 1))
        self.assertEqual((self.queue.pending(), len(self.train_calls)), ([], 1))
        self.assertFalse(self.timer_pass())

    def test_global_reconcile_does_not_reoffer_running_job(self):
        self.assertEqual(self.offer(), 'queued')
        before, = self.queue.pending()
        def inside(row):
            self.assertTrue(self.timer_pass())
            current, = self.queue.pending()
            self.assertEqual([current[k] for k in ('revision', 'due', 'reason')],
                             [before[k] for k in ('revision', 'due', 'reason')])
            return selector.run_wake(row)
        self._dispatch_with(inside)
        self.assertEqual((len(self.queue.pending()), len(self.train_calls)), (0, 1))

    def test_global_reconcile_skips_while_the_owner_holds_the_selector_lock(self):
        self.assertEqual(self.offer(), 'queued')
        before, = self.queue.pending()
        seen = []
        test = self
        class Reconciling(_RecordingTrainer):
            def call(self, mode, request, result_path, *, cwd):
                with patch.object(recovery, '_reconcile_locked', wraps=recovery._reconcile_locked) as locked:
                    seen.append(recovery.reconcile_wake(test.queue, test.now))
                current, = test.queue.pending()
                seen.append((locked.call_count, [current[k] for k in ('revision', 'due', 'reason', 'status')]))
                return super().call(mode, request, result_path, cwd=cwd)
        self.assertEqual(self.dispatch(trainer_factory=lambda _: Reconciling(self.train_calls))['runs'], 1)
        self.assertEqual(seen, [True, (0, [before['revision'], before['due'], before['reason'], 'running'])])
        self.assertEqual((len(self.queue.pending()), len(self.train_calls)), (0, 1))

    def test_global_uncounted_settlement_preserves_newer_revision_fields(self):
        self.offer()
        newer = []
        def reoffer(row):
            self.queue.offer(rules.WAKE_KIND, str(self.selector), now=self.now, delay=500)
            saved, = self.queue.pending()
            self.assertGreater(saved['revision'], row['revision'])
            newer.append(saved)
            return WakeRetry('global_state_unavailable', 60)
        self._dispatch_with(reoffer)
        row, = self.queue.pending()
        self.assertEqual(row, {**newer[0], 'status': 'pending'})
        self.advance(500)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.queue.pending()), len(self.train_calls)), (0, 1))

    def test_activated_schedule_contention_returns_retry_without_apply_block(self):
        def hold():
            fd = runtime.coordination_lock(self.selector / 'global-schedule.lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        self._activation_fault(hold, os.close, kept=False)

    def test_activated_sqlite_contention_reconciles_without_second_apply(self):
        def hold():
            db = sqlite3.connect(self.selector / rules.DATABASE_NAME)
            db.execute('PRAGMA busy_timeout=0')
            db.execute('BEGIN IMMEDIATE')
            return db
        self._activation_fault(hold, sqlite3.Connection.close, kept=True)

    def test_v1116_global_resource_retry_auto_recovers_current_job(self):
        job_id = self.release_job(self.now-11000, ('resource', 'learning_deferred_resource'))
        before = (self.selector/rules.DATABASE_NAME).read_bytes()
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'deferred_resource')
        self.assertEqual((self.selector/rules.DATABASE_NAME).read_bytes(), before)
        self.assertEqual(self.ledger(), [(job_id, 'deferred', 1, 0)])
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job_id, 'applied', 2, 0)], 1))

    def _idle_ticks(self, ticks=4):
        # The model-free timer reconciles every 15 seconds while it believes an obligation remains.
        offers = []
        for _ in range(ticks):
            self.advance(15)
            offers.append(self.timer_pass())
            offers.append(self.dispatch()['runs'])
        return offers

    def test_global_apply_blocked_settles_schedule_without_timer_spin(self):
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch(load_verifier=self.verifier(fail_prepare='prepare_failed'))['runs'], 1)
        self.assertEqual(self.calls('SELECT status FROM global_jobs'), [('blocked',)])
        saved = apply.read_schedule(self.selector)
        self.assertEqual((saved['nextCheckAtEpoch'], saved['reconcilePending']), (None, False))
        self.assertEqual((self._idle_ticks(), self.queue.pending(), len(self.train_calls)),
                         ([False, 0] * 4, [], 1))
        # A repeated handoff without new gold sees only the blocked batch: no wake at all.
        self.assertEqual(selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)['status'], 'no_new_gold')
        self.assertEqual((self._idle_ticks(), self.queue.pending(), len(self.train_calls)),
                         ([False, 0] * 4, [], 1))
        self.add_gold()
        self.assertEqual(selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)['status'], 'scheduled')
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.train_calls), self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'")),
                         (2, [(1,)]))

    def _assert_waits_for_rearm(self, trainer_calls):
        """A trainer-failure block keeps only its rearm a day later: a model-free wait, no wake, no trainer."""
        blocked_at = self.now
        saved = apply.read_schedule(self.selector)
        self.assertEqual((saved['nextCheckAtEpoch'], saved['reconcilePending']), (None, True))
        self.assertEqual(self.calls('SELECT retry_at FROM global_jobs'), [(blocked_at + 86400,)])
        self.assertEqual((self._idle_ticks(), self.queue.pending(), len(self.train_calls)),
                         ([True, 0] * 4, [], trainer_calls))
        self.assertEqual(apply.read_schedule(self.selector)['scheduleSeq'], saved['scheduleSeq'])

    def test_global_failure_block_settles_schedule_without_timer_spin(self):
        self.assertEqual(self.offer(), 'queued')
        for _attempt in range(3):
            self.assertEqual(self.dispatch_due(trainer_factory=lambda _: _RecordingTrainer(self.train_calls, fail=True)), 1)
        self.assertEqual(self.ledger()[0][1:], ('blocked', 3, 3))
        self._assert_waits_for_rearm(3)

    def test_global_trainer_os_error_is_counted_until_blocked(self):
        class Missing(_RecordingTrainer):
            def call(self, mode, request, result_path, *, cwd):
                self.calls.append(request['manifest_sha256'])
                raise FileNotFoundError(2, 'No such file or directory', '/gone/python3')
        self.assertEqual(self.offer(), 'queued')
        dues = []
        for attempt in range(3):
            if attempt:dues.append(self.ledger_due()-self.now)
            self.assertEqual(self.dispatch_due(trainer_factory=lambda _: Missing(self.train_calls)), 1)
        self.assertEqual(dues, [rules.CHECK_INTERVAL_SECONDS] * 2)
        self.assertEqual((self.calls('SELECT status,reason,attempts,failures FROM global_jobs'), len(self.train_calls)),
                         ([('blocked', 'trainer_os_error:ENOENT', 3, 3)], 3))
        self.assertEqual(self.calls('SELECT status FROM global_cycles'), [('failed',)])
        self._assert_waits_for_rearm(3)

    def test_global_trainer_os_error_without_errno_is_named_by_its_type(self):
        class Unnumbered(_RecordingTrainer):
            def call(self, mode, request, result_path, *, cwd):
                self.calls.append(request['manifest_sha256'])
                raise OSError('trainer pipe closed')
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch(trainer_factory=lambda _: Unnumbered(self.train_calls))['runs'], 1)
        self.assertEqual(self.calls('SELECT status,reason,failures,retry_at FROM global_jobs'),
                         [('retry_failed', 'trainer_os_error:OSError', 1, self.now + rules.CHECK_INTERVAL_SECONDS)])

    def test_global_inspection_reads_an_empty_database_without_tables(self):
        path = self.selector / rules.DATABASE_NAME
        path.unlink(missing_ok=True)
        sqlite3.connect(path).close()
        os.chmod(path, 0o600)
        state = selector.inspect_global_selector()
        self.assertEqual((state['status'], state['currentJob'], state['recentCycles']), ('read', None, []))
