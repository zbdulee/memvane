"""A project's first index in the wake queue: its place, its retries and its status.

The queue, ``drain`` and the settlement are real; the caller's predicate and
the pass outcomes are the test's. (Real builds behind a real dispatcher:
``memvane/app/tests/integration/test_first_index_dispatch.py``.)
"""
from unittest import mock

from memvane.runtime import api
from memvane.runtime import runtime_wake_policy as policy
from memvane.runtime import runtime_work as runtime
from memvane.runtime.types import DispatchFailure, TargetMissing
from tests.support.case import FixtureCase

NEW, NEXT, OTHER = '/synthetic/new', '/synthetic/next', '/synthetic/other'


def left(cards, of='first_view'):
    """A pass that ingested and left ``cards``."""
    failure = DispatchFailure('target_deferred', detail='deferred:pending:schema3_progress_ingest')
    failure.backlog, failure.backlog_of = cards, of
    return failure


def failed():
    return DispatchFailure('target_child_failed', detail='boom')


class FirstIndex(FixtureCase):
    def setUp(self):
        super().setUp()
        self.wall, self.order, self.builds = 1000.0, [], {NEW}
        self.outcomes = []
        self.queue = runtime.WakeQueue(self.runtime, wall=lambda: self.wall)

    def execute(self, row):
        self.order.append((row['kind'].removeprefix('laya-'), row['target']))
        if row['kind'] != 'laya-sync' or row['target'] not in self.builds or not self.outcomes:
            return True
        outcome = self.outcomes.pop(0)
        if callable(outcome):
            outcome = outcome(row)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == 'ready':
            self.builds.discard(row['target'])
        return True

    def drain(self, runs=1, **options):
        self.order = []
        options.setdefault('initial_build', lambda target: target in self.builds)
        return runtime.drain(self.queue, execute=self.execute, ready=lambda: True, clock=lambda: 0,
                               wall=lambda: self.wall, sleep=lambda _: None, max_runs=runs, **options)

    def row(self, target=NEW, kind='laya-sync'):
        return next((row for row in self.queue.pending() if (row['kind'], row['target']) == (kind, target)), None)

    def place(self, target=NEW):
        with mock.patch('memvane.runtime.wake_cancel.time.time', lambda: self.wall):
            return api.wake_cancel_status('laya-sync', target, queue=self.queue,
                                          initial_build=lambda name: name in self.builds)

    # -- order -----------------------------------------------------------------------
    def test_partial_pass_is_due_at_once_and_picked_again(self):
        self.queue.put('laya-compile', OTHER, now=1)
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [left(500), left(200), 'ready']
        self.drain(4)
        self.assertEqual(self.order, [('sync', NEW)] * 3 + [('compile', OTHER)])

    def test_build_runs_before_a_selected_sync(self):
        self.queue.put('laya-sync', OTHER, now=1)
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = ['ready']
        self.drain(2)
        self.assertEqual(self.order, [('sync', NEW), ('sync', OTHER)])

    def test_two_builds_take_turns(self):
        self.builds.add(NEXT)
        self.queue.put('laya-sync', NEW, now=1)
        self.queue.put('laya-sync', NEXT, now=2)
        self.outcomes = [lambda _row, n=n: self.tick() or left(n, 'first_%d' % (n % 2)) for n in (9, 8, 7, 6)]
        self.drain(4)
        self.assertEqual([target for _kind, target in self.order], [NEW, NEXT, NEW, NEXT])

    def tick(self):
        self.wall += 1

    def test_failing_predicate_never_stops_the_drain(self):
        def broken(_target):
            raise ValueError('initial_build_pointer_invalid')
        for predicate in (broken, None):
            self.queue.put('laya-compile', OTHER, now=1)
            self.queue.put('laya-sync', NEW, now=900)
            self.drain(2, initial_build=predicate)
            self.assertEqual(self.order, [('compile', OTHER), ('sync', NEW)])

    def test_overflowed_build_is_first_once_promoted(self):
        for n in range(policy.capacity_limit('laya-sync')):
            self.queue.put('laya-compile', '/synthetic/p%d' % n, now=1)
        self.assertEqual(self.queue.offer('laya-sync', NEW, now=900), 'retained')
        self.assertTrue(self.place()['overflow'])
        self.assertEqual(self.place()['place'],
                         {'first': False, 'due': 0, 'running': None,
                          'waiting': {'laya-compile': policy.capacity_limit('laya-sync')}})
        self.outcomes = ['ready']
        self.drain(2)
        self.assertEqual([kind for kind, _target in self.order], ['compile', 'sync'])

    # -- failures and progress ---------------------------------------------------------
    def test_failure_backs_off_and_others_run_meanwhile(self):
        self.queue.put('laya-compile', OTHER, now=950)
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [failed()]
        self.drain(2)
        self.assertEqual(self.order, [('sync', NEW), ('compile', OTHER)])
        self.assertEqual((self.row()['attempts'], self.row()['due']), (1, self.wall + policy.retry_delay(0)))

    def test_failure_cap_returns_to_ordinary_order(self):
        self.queue.put('laya-sync', NEW, now=900)
        for count in range(1, policy.INITIAL_BUILD_FAILURE_CAP + 1):
            self.queue.offer('laya-compile', OTHER, now=1)
            self.outcomes = [failed()]
            self.drain(1)
            self.assertEqual((self.order, self.row()['attempts']), ([('sync', NEW)], count))
            self.wall = self.row()['due']
        self.outcomes = [failed()]
        self.drain(2)
        self.assertEqual(self.order, [('compile', OTHER), ('sync', NEW)])

    def test_progress_after_the_cap_restores_priority(self):
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [failed()] * 4
        for _ in range(4):
            self.drain(1)
            self.wall = self.row()['due']
        self.outcomes = [left(500)]
        self.drain(1)
        self.assertEqual((self.row()['attempts'], self.row()['due']), (0, self.wall))
        self.queue.put('laya-compile', OTHER, now=1)
        self.outcomes = [left(400)]
        self.drain(1)
        self.assertEqual(self.order, [('sync', NEW)])

    def test_owner_busy_counts_toward_the_cap(self):
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [DispatchFailure('target_deferred', detail='deferred:deferred:owner_busy')]
        self.drain(1)
        self.assertEqual(self.row()['attempts'], 1)

    def test_ingest_without_a_lower_backlog_counts(self):
        self.queue.put('laya-sync', NEW, now=900)
        attempts = []
        for backlog in (500, 500, 600, None, 499):
            self.outcomes = [left(backlog)]
            self.drain(1)
            attempts.append(self.row()['attempts'])
            self.wall = self.row()['due']
        self.assertEqual(attempts, [0, 1, 2, 3, 0])

    def test_failure_between_passes_keeps_the_floor(self):
        # The same cards are put back between two passes: no pass after the first is progress.
        self.queue.put('laya-sync', NEW, now=900)
        attempts = []
        for outcome in (left(500), failed(), left(500), failed(), left(500)):
            self.outcomes = [outcome]
            self.drain(1)
            attempts.append(self.row()['attempts'])
            self.wall = self.row()['due']
        self.assertEqual(attempts, [0, 1, 2, 3, 4])

    def test_other_work_does_not_inherit_the_floor(self):
        # A branch switch inside the build, and a rescan of the index it published.
        self.queue.put('laya-sync', NEW, now=900)
        attempts = []
        for outcome in (left(3, 'first_a'), left(900, 'first_b'), left(800, 'first_b'),
                        left(950, 'rescan_b'), left(940, 'rescan_b'), left(940, 'rescan_b')):
            self.outcomes = [outcome]
            self.drain(1)
            attempts.append(self.row()['attempts'])
            self.wall = self.row()['due']
        self.assertEqual(attempts, [0, 0, 0, 0, 0, 1])

    def test_progress_that_cannot_be_recorded_counts(self):
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [left(500)]
        with mock.patch.object(runtime, '_atomic_json', side_effect=OSError('full')):
            self.drain(1)
        self.assertEqual((self.row()['attempts'], self.row()['due']), (1, self.wall + policy.retry_delay(0)))

    def test_missing_project_backs_off_and_lets_others_run(self):
        self.queue.put('laya-compile', OTHER, now=950)
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [TargetMissing()]
        self.drain(2)
        self.assertEqual(self.order, [('sync', NEW), ('compile', OTHER)])
        self.assertEqual(self.row()['attempts'], 0)
        self.assertGreater(self.row()['due'], self.wall)

    def test_other_host_row_does_not_hold_the_queue(self):
        self.queue.put('laya-compile', OTHER, now=950)
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [DispatchFailure('writer_floor')]
        self.drain(2)
        self.assertEqual(self.order, [('sync', NEW), ('compile', OTHER)])
        self.assertEqual(self.place()['place']['due'], policy.OTHER_HOST_RECHECK_SECS)
        self.assertEqual(self.drain(1), {'status': 'pending', 'runs': 0})

    def test_completion_ends_priority(self):
        def request_and_finish(_row):
            self.queue.offer('laya-sync', NEW, now=self.wall)
            return 'ready'
        self.queue.put('laya-compile', OTHER, now=950)
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [request_and_finish]
        self.drain(3)
        self.assertEqual(self.order, [('sync', NEW), ('compile', OTHER), ('sync', NEW)])
        self.assertIsNone(self.row())

    def test_request_during_a_pass_keeps_one_row(self):
        def requested(_row):
            self.queue.offer('laya-sync', NEW, now=self.wall)
            return left(5)
        self.queue.put('laya-sync', NEW, now=900)
        revision = self.row()['revision']
        self.outcomes = [requested]
        self.drain(1)
        self.assertEqual(len(self.queue.pending()), 1)
        self.assertGreater(self.row()['revision'], revision)
        self.assertEqual((self.row()['attempts'], self.row()['due']), (0, self.wall))

    # -- interruptions and rows of the previous release ----------------------------------
    def test_dead_worker_row_keeps_its_failure_count(self):
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [failed()]
        self.drain(1)
        self.wall = self.row()['due']
        self.outcomes = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.drain(1)
        self.assertEqual((self.row()['status'], self.row()['attempts']), ('running', 1))
        self.queue.put('laya-compile', OTHER, now=1)
        self.outcomes = [failed()]
        self.drain(1)
        self.assertEqual((self.order, self.row()['attempts']), ([('sync', NEW)], 2))

    def test_released_rows_are_read_as_they_are(self):
        # Without a predicate ``drain`` settles as v1.1.18 does: progress waits 30 s uncounted and writes no floor.
        self.queue.put('laya-sync', NEW, now=900)
        self.outcomes = [failed(), failed(), failed(), left(500)]
        for attempts, wait in ((1, 5), (2, 10), (3, 20), (3, 30)):
            self.drain(1, initial_build=None)
            self.assertEqual((self.row()['attempts'], self.row()['due']), (attempts, self.wall + wait))
            self.wall = self.row()['due']
        self.queue.put('laya-compile', OTHER, now=1)
        self.outcomes = [left(400), left(300)]
        self.drain(3)
        self.assertEqual(self.order, [('compile', OTHER), ('sync', NEW), ('sync', NEW)])
        self.assertEqual(self.row()['attempts'], 0)

    # -- status ------------------------------------------------------------------------
    def test_place_counts_what_runs_before_the_row(self):
        self.assertNotIn('place', api.wake_cancel_status('laya-sync', NEW, queue=self.queue))
        self.queue.put('laya-sync', NEW, now=self.wall)
        self.queue.put('laya-compile', OTHER, now=1)
        self.queue.put('laya-sync', OTHER, now=1)
        self.queue.put('learning', OTHER, now=1)
        self.queue.put('laya-compile', NEXT, now=self.wall + 60)
        self.assertEqual(self.place()['place'], {'first': True, 'due': 0, 'running': None, 'waiting': {}})
        self.assertEqual(self.place(OTHER)['place'],
                         {'first': False, 'due': 0, 'running': None,
                          'waiting': {'laya-sync': 1, 'laya-compile': 1}
                          if policy.wake_key('laya-compile', OTHER) < policy.wake_key('laya-sync', OTHER)
                          else {'laya-sync': 1}})
        # A running compile is waited for; a build that is not due yet lets every due row pass.
        with self.queue.connect() as db:
            db.execute("UPDATE wakes SET status='running' WHERE kind='laya-compile' AND target=?", (OTHER,))
            db.execute("UPDATE wakes SET due=? WHERE target=?", (self.wall + 20, NEW))
        self.assertEqual(self.place()['place'], {'first': True, 'due': 20, 'running': 'laya-compile',
                                                 'waiting': {'laya-sync': 1, 'learning': 1}})
        # The build itself running waits for nothing.
        with self.queue.connect() as db:
            db.execute("UPDATE wakes SET status='running' WHERE target=?", (NEW,))
        self.assertEqual(self.place()['place']['waiting'], {})
        self.assertIsNone(self.place()['place']['running'])
