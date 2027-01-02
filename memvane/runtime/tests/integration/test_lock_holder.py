"""The holder record of the worker lease and compute.lock, and the event about an old one.

Each case is a row of the state table in docs/dev/progress-1.1.20-hold-record.md.
Records come from the product writer (``take``/``label``/``close``); a holder of an
older version is a plain flock, which is all it does. Contenders pass their clock.
"""
import errno
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.diagnostics.types import STALL_KINDS
from memvane.runtime import lock_holder, runtime_wake_policy, runtime_work
from memvane.runtime.resource_coordination import Coordinator
from memvane.runtime.types import ResourceDeferred
from tests.support.case import FixtureCase

STALL = lock_holder.STALL_SECONDS
RECORD = {'pid', 'kind', 'at', 'up'}
REPORT = {'ready': True, 'observed_at_mono': 0., 'total_mib': 16000, 'available_mib': 12000,
          'load_per_cpu': .1, 'query_status': {'memory_pressure': 'ok'},
          'memory_pressure': {'level': 'normal', 'system_free_percent': 70}}
POLICY = {'maxRssMib': 512, 'minAvailableMib': 768, 'maxLoadPerCpu': 1}


class LockCase(FixtureCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / 'state'
        self.root.mkdir(mode=0o700)
        self.path = self.root / 'compute.lock'
        self.start = lock_holder.uptime()

    def events(self):
        log = self.root / 'events.jsonl'
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.assertTrue(all(row['event'] == 'lock.stall' for row in rows), rows)
        return rows

    def record(self, name='compute.lock'):
        return json.loads((self.root / name).read_bytes()[:lock_holder.RECORD_BYTES])


class Observation(LockCase):
    def hold(self, kind=None):
        """Take the lock; without a kind the holder records nothing, as v1.1.19 does."""
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if kind is not None:
            lock_holder.take(fd, kind)
        return fd

    def look(self, offset=STALL + 1):
        """One contender ``offset`` seconds after the test started."""
        fd = os.open(self.path, os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_holder.observe(self.root, 'compute', fd, clock=lambda: self.start + offset)
        finally:
            os.close(fd)

    def child(self, kind, *, then=''):
        """Another process that records itself on a lock this test also has open."""
        fd = self.hold()
        code = ('import os,signal,sys\nfrom memvane.runtime import lock_holder\n'
                'lock_holder.take(int(sys.argv[1]), sys.argv[2])\n' + then)
        process = subprocess.Popen([sys.executable, '-B', '-c', code, str(fd), kind], pass_fds=(fd,))
        return fd, process.pid, process.wait(timeout=30)

    def test_a_refusal_reads_once_and_writes_nothing_unless_the_record_is_old(self):
        fd = self.hold('inference')
        before = self.path.read_bytes()
        for offset in (-1, 0, STALL - 1):
            with patch.object(lock_holder.os, 'pread', wraps=os.pread) as read:
                self.look(offset)
            self.assertEqual(read.call_count, 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([path.name for path in self.root.iterdir()], ['compute.lock'])
        lock_holder.close(fd)

    def test_an_old_record_is_reported_once(self):
        fd = self.hold('inference')
        self.look()
        event, = self.events()
        self.assertEqual((event['lock'], event['recordedPid'], event['recordedKind'], event['pidAlive']),
                         ('compute', os.getpid(), 'inference', True))
        self.assertEqual((event['outcome'], event['reason'], event['install'], event['session']),
                         ('held', 'lock_held_long', None, None))
        self.assertIn(event['heldSeconds'], (STALL, STALL + 1))
        self.assertRegex(event['recordedSince'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(event['recordedUptime'], round(self.record()['up'], 3))
        with patch.object(lock_holder.os, 'pread', wraps=os.pread) as read:
            self.look(5 * STALL)
        self.assertEqual((read.call_count, len(self.events())), (1, 1))
        lock_holder.close(fd)

    def test_a_new_label_keeps_the_hold_and_its_mark(self):
        fd = self.hold('inference')
        self.look()
        lock_holder.label(fd, 'step')
        self.assertEqual(self.record()['kind'], 'step')
        self.look(STALL + 9)
        self.assertEqual(len(self.events()), 1)
        lock_holder.close(fd)

    def test_the_next_hold_counts_from_its_own_record_and_gets_its_own_event(self):
        lock_holder.close(self.hold('inference'))
        fd = self.hold('inference')
        self.look()
        lock_holder.close(fd)
        with patch.object(lock_holder, 'uptime', return_value=self.start + STALL):
            fd = self.hold('step')
        self.look(2 * STALL - 1)
        self.assertEqual(len(self.events()), 1)
        self.look(2 * STALL + 1)
        self.assertEqual([row['recordedKind'] for row in self.events()], ['inference', 'step'])
        lock_holder.close(fd)

    def test_a_holder_that_changes_between_the_two_reads_is_not_reported(self):
        fd = self.hold('inference')

        def change(_pid):
            lock_holder.label(fd, 'step')
            return True
        with patch.object(lock_holder, '_alive', side_effect=change):
            self.look()
        self.assertEqual(self.events(), [])
        lock_holder.close(fd)

    def test_an_inherited_descriptor_keeps_the_lock_after_the_recorded_process(self):
        fd, pid, code = self.child('inference')
        self.assertEqual(code, 0)
        self.look()
        event, = self.events()
        self.assertEqual((event['recordedPid'], event['recordedKind'], event['pidAlive']), (pid, 'inference', False))
        lock_holder.close(fd)

    def test_the_record_of_a_killed_holder_is_replaced_by_the_next_one(self):
        fd, _pid, code = self.child('step', then='os.kill(os.getpid(), signal.SIGKILL)')
        self.assertEqual((code, self.record()['kind']), (-signal.SIGKILL, 'step'))
        os.close(fd)
        with patch.object(lock_holder, 'uptime', return_value=self.start + STALL):
            fd = self.hold('apply')
        self.look()
        self.assertEqual(self.events(), [])
        self.look(2 * STALL + 1)
        self.assertEqual([row['recordedPid'] for row in self.events()], [os.getpid()])
        lock_holder.close(fd)

    def test_a_holder_of_an_older_version_gives_no_event(self):
        for released in (False, True):
            with self.subTest(after_a_released_record=released):
                if released:
                    lock_holder.close(self.hold('inference'))
                fd = self.hold()
                self.look()
                self.assertEqual(self.events(), [])
                os.close(fd)

    def test_an_unrecorded_holder_after_a_killed_one_repeats_what_was_recorded(self):
        fd, pid, _code = self.child('step', then='os.kill(os.getpid(), signal.SIGKILL)')
        os.close(fd)
        fd = self.hold()
        self.look()
        event, = self.events()
        self.assertEqual((event['recordedPid'], event['pidAlive']), (pid, False))
        os.close(fd)

    def test_a_record_from_before_a_reboot_lies_in_the_future(self):
        fd = self.hold('inference')
        self.look(-self.start + 50)
        self.assertEqual(self.events(), [])
        lock_holder.close(fd)

    def test_a_torn_or_foreign_record_gives_no_event(self):
        fd = self.hold('inference')
        whole = os.pread(fd, lock_holder.RECORD_BYTES, 0)
        row = json.loads(whole)
        for raw in (whole[:40].ljust(lock_holder.RECORD_BYTES, b'\0'), b'\xff' * lock_holder.RECORD_BYTES, b'[]',
                    *(json.dumps({**row, **change}).encode() for change in (
                        {'pid': '1'}, {'pid': True}, {'kind': '/a/path'}, {'kind': 'laya-sync'}, {'kind': []},
                        {'at': 1e300}, {'at': -1}, {'up': float('nan')}, {'up': '1'}))):
            os.ftruncate(fd, 0)
            os.pwrite(fd, raw, 0)
            self.look()
            self.assertEqual(self.events(), [], raw)
        lock_holder.close(fd)

    def test_a_wall_clock_jump_neither_makes_nor_hides_an_event(self):
        fd = self.hold('inference')
        for jump in (-86400, 86400):
            with patch.object(lock_holder.time, 'time', return_value=time.time() + jump):
                self.look(STALL - 1)
        self.assertEqual(self.events(), [])
        with patch.object(lock_holder.time, 'time', return_value=time.time() - 86400):
            self.look()
        self.assertEqual(len(self.events()), 1)
        lock_holder.close(fd)

    def test_two_holds_that_a_stepped_back_clock_starts_in_the_same_second_differ_in_uptime(self):
        second = int(time.time())
        with patch.object(lock_holder.time, 'time', return_value=second):
            for start in (0, 2 * STALL):
                with patch.object(lock_holder, 'uptime', return_value=self.start + start):
                    fd = self.hold('inference')
                self.look(start + STALL + 1)
                lock_holder.close(fd)
        first, last = self.events()
        self.assertEqual((first['recordedPid'], first['recordedSince']), (last['recordedPid'], last['recordedSince']))
        self.assertGreater(last['recordedUptime'], first['recordedUptime'] + STALL)

    def test_an_event_that_could_not_be_written_is_tried_again(self):
        fd = self.hold('inference')
        with patch.object(diagnostics, 'emit', return_value=False) as emit:
            self.look()
        self.assertEqual((emit.call_count, self.events()), (1, []))
        self.look()
        self.look()
        self.assertEqual(len(self.events()), 1)
        lock_holder.close(fd)

    def test_two_contenders_at_once_may_repeat_the_same_record(self):
        fd = self.hold('inference')
        real = diagnostics.emit

        def second_contender_first(*args, **fields):
            with patch.object(diagnostics, 'emit', real):
                self.look()
            return real(*args, **fields)
        with patch.object(diagnostics, 'emit', side_effect=second_contender_first):
            self.look()
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(len({(row['lock'], row['recordedPid'], row['recordedSince'], row['recordedUptime'])
                              for row in self.events()}), 1)
        self.look()
        self.assertEqual(len(self.events()), 2)
        lock_holder.close(fd)

    def test_a_failing_clock_leaves_no_record_and_the_descriptor_closed(self):
        fd = self.hold('inference')
        with patch.object(lock_holder, 'uptime', side_effect=OSError(errno.EINVAL, 'clock')), \
                patch.object(lock_holder.os, 'pwrite', side_effect=OSError(errno.EIO, 'disk')):
            lock_holder.close(fd)
        with self.assertRaises(OSError):
            os.fstat(fd)
        lock_holder.close(self.hold('inference'))
        with patch.object(lock_holder, 'uptime', side_effect=OSError(errno.EINVAL, 'clock')):
            fd = self.hold('inference')
        self.assertEqual(self.record(), {'free': True})
        self.look()
        self.assertEqual(self.events(), [])
        lock_holder.close(fd)
        with self.assertRaises(OSError):
            os.fstat(fd)
        self.assertEqual(lock_holder._HELD, {})

    def test_the_lock_file_is_private_and_names_no_path(self):
        fd = self.hold('inference')
        self.look()
        self.assertEqual({path.name: path.stat().st_mode & 0o777 for path in self.root.glob('compute*')},
                         {'compute.lock': 0o600})
        self.assertEqual(set(self.record()), RECORD)
        self.assertEqual(self.path.stat().st_size, lock_holder.RECORD_BYTES + lock_holder.MARK_BYTES)
        self.assertNotIn('/', self.path.read_text())
        lock_holder.close(fd)

    def test_every_process_and_python_reads_one_clock(self):
        code = 'from memvane.runtime import lock_holder; print(lock_holder.uptime())'
        for python in {sys.executable, '/usr/bin/python3'}:
            if os.path.exists(python):
                before = lock_holder.uptime()
                shown = subprocess.run([python, '-B', '-c', code], capture_output=True, text=True, timeout=30, check=True)
                self.assertLessEqual(before, float(shown.stdout))
                self.assertLessEqual(float(shown.stdout), lock_holder.uptime())


class Holders(LockCase):
    def test_each_compute_lane_names_its_kind_and_marks_the_release(self):
        controller = Coordinator(self.root, clock=lambda: 0)

        def preparation():
            return controller.step(POLICY, REPORT, preparation=True)
        lanes = {'inference': lambda: controller.inference_compute(time.monotonic() + 1),
                 'apply': lambda: controller.inference_compute(None), 'preparation': preparation,
                 'step': lambda: controller.step(POLICY, REPORT),
                 'startup': lambda: controller.activity('startup', POLICY, REPORT)}
        for kind, lane in lanes.items():
            with self.subTest(kind=kind):
                with lane():
                    self.assertEqual((self.record()['kind'], self.record()['pid']), (kind, os.getpid()))
                self.assertEqual(set(self.record()), {'free'})
        self.assertEqual(lock_holder._HELD, {})

    def test_other_gates_carry_no_record(self):
        controller = Coordinator(self.root, clock=lambda: 0)
        with controller.activity('provider', POLICY, REPORT):
            pass
        self.assertEqual({path.name: path.stat().st_size for path in self.root.glob('*.lock')},
                         {'control.lock': 0, 'provider.lock': 0})

    def test_a_refused_compute_contender_observes_and_leaves_the_record_alone(self):
        holder, contender = (Coordinator(self.root, clock=lambda: 0) for _ in range(2))
        with holder.inference_compute(None):
            before = self.path.read_bytes()
            with patch.object(lock_holder, 'observe') as observe:
                for deadline, code in ((None, 'learning_compute_busy'),
                                       (time.monotonic() - 1, 'learning_inference_deadline')):
                    with self.assertRaises(ResourceDeferred) as caught, contender.inference_compute(deadline):
                        self.fail('compute admitted while held')
                    self.assertEqual((str(caught.exception), caught.exception.report), (code, {'gate': 'compute'}))
            self.assertEqual([call.args[:2] for call in observe.call_args_list], [(self.root, 'compute')] * 2)
            self.assertEqual(self.path.read_bytes(), before)

    def test_a_failing_record_or_observation_changes_no_decision(self):
        controller = Coordinator(self.root, clock=lambda: 0)
        with patch.object(lock_holder.os, 'pwrite', side_effect=OSError(errno.ENOSPC, 'full')), \
                patch.object(lock_holder, '_observe', side_effect=RuntimeError('broken')):
            with controller.inference_compute(None):
                with self.assertRaises(ResourceDeferred) as caught, controller.inference_compute(None):
                    self.fail('compute admitted while held')
                self.assertEqual(str(caught.exception), 'learning_compute_busy')
            with controller.inference_compute(None):
                pass

    def test_the_worker_names_the_running_kind_and_a_busy_wake_observes(self):
        queue = runtime_work.WakeQueue(self.root)
        queue.put('laya-sync', '/synthetic/a', now=0)
        seen = []

        def execute(row):
            seen.append(self.record('runtime-worker.lock'))
            before = (self.root / 'runtime-worker.lock').read_bytes()
            queue.put('laya-compile', '/synthetic/b', now=0)
            with patch.object(lock_holder, 'observe') as observe:
                self.assertEqual(runtime_work._wake(queue), 'busy')
            self.assertEqual(observe.call_args.args[:2], (self.root, 'runtime-worker'))
            self.assertEqual(runtime_work.drain(queue, execute=execute), {'status': 'busy', 'runs': 0})
            self.assertEqual((self.root / 'runtime-worker.lock').read_bytes(), before)
            return True
        runtime_work.drain(queue, execute=execute, ready=lambda: True, clock=lambda: 0,
                           wall=lambda: 100, sleep=lambda _: None, max_runs=2)
        self.assertEqual([row['kind'] for row in seen], ['laya-sync', 'laya-compile'])
        self.assertEqual(len({(row['pid'], row['up']) for row in seen}), 1)
        self.assertEqual(self.record('runtime-worker.lock'), {'free': True, 'busy': [100, 100]})

    def test_real_contenders_of_both_locks_report_an_old_record(self):
        queue = runtime_work.WakeQueue(self.root)
        queue.put('laya-sync', '/synthetic/a', now=0)
        controller = Coordinator(self.root, clock=lambda: 0)
        for name, kind in (('runtime-worker.lock', 'laya-sync'), ('compute.lock', 'step')):
            fd = os.open(self.root / name, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(lock_holder, 'uptime', return_value=self.start - STALL):
                lock_holder.take(fd, kind)
            self.addCleanup(lock_holder.close, fd)
        for _ in range(2):
            self.assertEqual(runtime_work._wake(queue), 'busy')
            for lane in (lambda: controller.inference_compute(None), lambda: controller.step(POLICY, REPORT)):
                with self.assertRaises(ResourceDeferred) as caught, lane():
                    self.fail('compute admitted while held')
                self.assertEqual(str(caught.exception), 'learning_compute_busy')
        self.assertEqual([(row['lock'], row['recordedKind']) for row in self.events()],
                         [('runtime-worker', 'laya-sync'), ('compute', 'step')])

    def test_the_known_kinds_are_the_ones_the_worker_can_record(self):
        self.assertEqual(set(STALL_KINDS['runtime-worker']), {'worker', *runtime_wake_policy.KINDS})
