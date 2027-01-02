"""How long a claimed ``laya-sync`` row waited and why (``row['wait']``).

Rows, failure records and the worker's busy stretch come from the queue's own
writers; only the wall clock is the test's.
"""
from __future__ import annotations

from unittest.mock import patch

from memvane.runtime import runtime_wake_policy as policy, runtime_work as runtime, wake_wait
from memvane.runtime.types import DispatchFailure
from tests.support.case import FixtureCase

SYNC, OTHER = '/synthetic/a', '/synthetic/b'


class WakeWait(FixtureCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / 'state'
        self.root.mkdir(mode=0o700)
        self.queue = runtime.WakeQueue(self.root)
        self.now = 1000.
        self.seen = []

    def drain(self, *outcomes, max_runs=None):
        """One worker; each outcome is ``(seconds the run takes, answer or error)``."""
        answers = list(outcomes)

        def execute(row):
            self.seen.append((row['kind'], row.get('wait')))
            seconds, answer = answers.pop(0)
            self.now += seconds
            if isinstance(answer, Exception):
                raise answer
            return answer
        return runtime.drain(self.queue, execute=execute, ready=lambda: True, clock=lambda: 0,
                             wall=lambda: self.now, sleep=lambda _: None, max_runs=max_runs or len(answers))

    def sync(self):
        return [wait for kind, wait in self.seen if kind == 'laya-sync'][-1]

    def check(self, seconds, reason):
        wait = self.sync()
        self.assertEqual((wait['waitReason'], wait['waitMs']), (reason, seconds * 1000), wait)

    def test_a_row_nobody_claimed_waited_for_the_dispatcher(self):
        self.queue.put('laya-sync', SYNC, now=1000)
        self.queue.put('laya-sync', SYNC, now=1008)  # A repeat keeps the first request's due.
        self.now = 1012.
        self.drain((1, True))
        self.check(12, 'dispatcher_idle')

    def test_other_kinds_carry_no_wait(self):
        self.queue.put('laya-compile', OTHER, now=1000)
        self.drain((1, True))
        self.assertEqual(self.seen, [('laya-compile', None)])

    def test_a_run_of_another_wake_is_owner_busy_in_this_worker_and_the_next(self):
        for name, runs in (('same worker', 2), ('next worker', 1)):
            with self.subTest(name):
                self.now += 100
                self.queue.put('laya-compile', OTHER, now=self.now)
                self.queue.put('laya-sync', SYNC, now=self.now + 10)
                if runs == 2:
                    self.drain((360, True), (1, True))
                else:
                    self.drain((360, True))
                    self.now += 2  # The successor starts.
                    self.drain((1, True))
                self.check(350 if runs == 2 else 352, 'owner_busy')

    def test_a_run_that_ended_before_the_request_is_not_its_wait(self):
        self.queue.put('laya-compile', OTHER, now=1000)
        self.drain((300, True))
        self.queue.put('laya-sync', SYNC, now=1310)
        self.now = 1330.
        self.drain((1, True))
        self.check(20, 'dispatcher_idle')

    def test_a_long_idle_gap_before_a_short_run_stays_idle(self):
        self.queue.put('laya-compile', OTHER, now=1000)
        self.queue.put('laya-sync', SYNC, now=1000.5)
        self.now = 1200.
        self.drain((20, True), (1, True))
        self.check(219.5, 'dispatcher_idle')

    def test_a_failed_attempt_names_its_backoff_by_cause(self):
        cases = (('deferred:deferred:index_deferred_resource:cpu_pressure', 'resource_admission'),
                 ('deferred:deferred:laya_service_resource_deferred', 'resource_admission'),
                 ('deferred:deferred:owner_busy', 'owner_busy'),
                 ('deferred:deferred:learning_compute_busy:gate_provider', 'owner_busy'),
                 ('deferred:pending:schema3_progress_vector', 'retry_backoff'),
                 ('deferred:deferred:checkout_changed', 'retry_backoff'))
        for detail, reason in cases:
            with self.subTest(detail):
                self.queue.put('laya-sync', SYNC, now=self.now)
                self.drain((1, DispatchFailure('target_deferred', detail=detail)))
                failed, due = self.now, self.queue.pending()[0]['due']
                self.queue.put('laya-sync', SYNC, now=self.now)  # An edit does not pull the backoff.
                self.now = due + 1
                self.drain((1, True))
                self.check(due + 1 - failed, reason)

    def test_the_backoff_ceiling_is_the_five_minute_wait(self):
        self.queue.put('laya-sync', SYNC, now=self.now)
        error = DispatchFailure('target_deferred', detail='deferred:deferred:index_deferred_resource:memory_reserve')
        for _ in range(8):
            self.drain((0, error))
            self.now = self.queue.pending()[0]['due']
        self.drain((0, True))
        self.check(300, 'resource_admission')

    def test_failures_without_a_detail_use_their_own_time_or_their_backoff(self):
        self.queue.put('laya-sync', SYNC, now=self.now)
        self.drain((0, DispatchFailure('target_preparing')))
        self.now += policy.PREPARING_RETRY_SECS
        self.drain((0, DispatchFailure('target_preparing')))
        self.check(15, 'retry_backoff')
        self.now += policy.PREPARING_STALL_SECS
        self.drain((0, DispatchFailure('target_preparing')))
        self.now += policy.RETRY_MAX_SECS
        self.drain((0, DispatchFailure('target_journal_changed')))
        self.check(300, 'retry_backoff')
        self.now = self.queue.pending()[0]['due']
        self.drain((0, True))
        self.check(5, 'retry_backoff')

    def test_a_child_error_text_never_names_the_cause(self):
        self.queue.put('laya-sync', SYNC, now=self.now)
        self.drain((0, DispatchFailure('target_child_failed', detail='exit 1\n:owner_busy: deferred_resource')))
        self.now += 5
        self.drain((0, True))
        self.check(5, 'retry_backoff')

    def test_an_old_failure_record_or_a_clock_step_back_adds_nothing(self):
        self.queue.put('laya-sync', SYNC, now=self.now)
        self.drain((0, DispatchFailure('target_deferred', detail='deferred:deferred:owner_busy')))
        self.now += 5
        self.drain((0, True))
        self.now += 4000
        self.queue.put('laya-sync', SYNC, now=self.now)
        self.drain((0, True))
        self.check(0, 'dispatcher_idle')
        self.queue.put('laya-compile', OTHER, now=self.now)
        self.queue.put('laya-sync', SYNC, now=self.now + 10)
        self.drain((20, True))
        self.now -= 10  # The wall clock steps back to the sync row's due, inside the recorded stretch.
        self.drain((0, True))
        self.check(0, 'dispatcher_idle')

    def test_a_measurement_that_fails_leaves_the_wake_and_its_ack(self):
        self.queue.put('laya-sync', SYNC, now=self.now)
        with patch.object(wake_wait, '_failed_attempt', side_effect=RuntimeError('broken')):
            self.assertEqual(self.drain((0, True)), {'status': 'drained', 'runs': 1})
        self.assertEqual(self.sync(), {})
        self.assertEqual(self.queue.pending(), [])

    def test_a_foreign_lock_file_reads_as_no_busy_stretch(self):
        for raw in (b'', b'{"free":true}', b'{"busy":[1]}', b'{"busy":["a",2]}', b'{"busy":', b'[]'):
            with self.subTest(raw=raw):
                (self.root / 'runtime-worker.lock').write_bytes(raw.ljust(256))
                (self.root / 'runtime-worker.lock').chmod(0o600)
                self.queue.put('laya-sync', SYNC, now=self.now - 3)
                self.drain((0, True))
                self.check(3, 'dispatcher_idle')
