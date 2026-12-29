"""The holder record of the worker lease and compute.lock, and the one stall event per hold.

Each case is a row of the state table in docs/dev/progress-1.1.20-hold-record.md.
Records come from the product writer (``take``/``label``/``close``); a holder of an
older version is a plain flock, which is all it does. Contenders pass their clock.
"""
import errno
import fcntl
import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.runtime import lock_holder, runtime_work
from memvane.runtime.resource_coordination import Coordinator
from memvane.runtime.types import ResourceDeferred
from tests.support.case import FixtureCase

STALL, REFRESH = lock_holder.STALL_SECONDS, lock_holder.REFRESH_SECONDS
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
        return json.loads((self.root / name).read_bytes())


class Observation(LockCase):
    def hold(self):
        """A lock held the way every version holds it; the record is the caller's."""
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd

    def look(self, offset, age=10**6):
        """One contender ``offset`` seconds after the test started."""
        fd = os.open(self.path, os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_holder.observe(self.root, 'compute', fd, clock=lambda: self.start + offset, probe=lambda _pid: age)
        finally:
            os.close(fd)

    def stall(self, begin=100, **kwargs):
        for offset in range(begin, begin + STALL + 1, REFRESH):
            self.look(offset, **kwargs)

    def dead_holder(self):
        """The lock is still held, but the process that recorded itself has exited."""
        fd = self.hold()
        subprocess.run([sys.executable, '-B', '-c', 'import sys\nfrom memvane.runtime import lock_holder\n'
                        "lock_holder.take(int(sys.argv[1]), 'laya-sync')", str(fd)],
                       pass_fds=(fd,), check=True, timeout=30)
        return fd

    def streak(self):
        return json.loads((self.root / 'compute.busy.json').read_text())

    def test_a_young_hold_leaves_no_trace(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        self.look(REFRESH - 1)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['compute.lock'])
        lock_holder.close(fd)

    def test_a_recorded_live_holder_is_reported_once(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        self.stall(begin=100)
        event, = self.events()
        self.assertEqual((event['lock'], event['holder'], event['holderPid'], event['holderKind'], event['alive']),
                         ('compute', 'recorded', os.getpid(), 'inference', True))
        self.assertEqual((event['busySeconds'], event['outcome'], event['reason']), (STALL, 'held', 'lock_held_long'))
        self.assertIn(event['heldSeconds'], (STALL + 99, STALL + 100))
        self.assertRegex(event['holderSince'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.stall(begin=800)
        self.assertEqual(len(self.events()), 1)
        lock_holder.close(fd)

    def test_nothing_is_reported_before_the_limit(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        for offset in range(100, 100 + STALL, REFRESH):
            self.look(offset)
        self.assertEqual(self.events(), [])
        lock_holder.close(fd)

    def test_a_new_holder_starts_the_count_over_and_gets_its_own_event(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        self.look(100)
        self.look(400)
        lock_holder.close(fd)
        fd = self.hold()
        lock_holder.take(fd, 'step')
        self.look(100 + STALL)
        self.assertEqual(self.events(), [])
        self.stall(begin=100 + STALL)
        self.assertEqual([row['holderKind'] for row in self.events()], ['step'])
        lock_holder.close(fd)
        fd = self.hold()
        lock_holder.take(fd, 'startup')
        self.stall(begin=2000)
        self.assertEqual([row['holderKind'] for row in self.events()], ['step', 'startup'])
        lock_holder.close(fd)

    def test_a_dead_recorded_holder_is_unknown_and_only_the_last_one_seen(self):
        fd = self.dead_holder()
        self.stall()
        event, = self.events()
        self.assertEqual((event['holder'], event['alive'], event['lastKind']), ('unknown', False, 'laya-sync'))
        self.assertNotIn('holderPid', event)
        self.assertEqual(event['heldSeconds'], STALL)
        os.close(fd)

    def test_a_reused_pid_is_not_the_holder(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        self.stall(age=30)
        event, = self.events()
        self.assertEqual((event['holder'], event['alive'], event['lastPid']), ('unknown', False, os.getpid()))
        lock_holder.close(fd)

    def test_an_unproved_process_is_unknown_without_a_verdict(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        self.stall(age=None)
        event, = self.events()
        self.assertEqual((event['holder'], event['lastPid']), ('unknown', os.getpid()))
        self.assertNotIn('alive', event)
        lock_holder.close(fd)

    def test_a_holder_of_an_older_version_is_unknown(self):
        fd = self.hold()
        self.stall()
        event, = self.events()
        self.assertEqual((event['holder'], event['heldSeconds']), ('unknown', STALL))
        self.assertFalse({'alive', 'holderPid', 'lastPid'} & set(event))
        os.close(fd)

    def test_an_older_holder_after_a_recorded_one_does_not_inherit_its_record(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        self.stall()
        lock_holder.close(fd)
        fd = self.hold()
        self.stall(begin=800)
        first, second = self.events()
        self.assertEqual((first['holder'], second['holder']), ('recorded', 'unknown'))
        self.assertFalse({'alive', 'holderPid', 'lastPid'} & set(second))
        os.close(fd)

    def test_an_unobserved_gap_ends_the_count_unless_the_live_holder_proves_one_hold(self):
        for recorded, expected in ((False, 0), (True, 1)):
            with self.subTest(recorded=recorded):
                fd = self.hold()
                if recorded:
                    lock_holder.take(fd, 'inference')
                self.look(100)
                self.look(100 + STALL + 1)
                self.assertEqual(len(self.events()), expected)
                lock_holder.close(fd)

    def test_a_torn_or_foreign_record_is_an_unknown_holder(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        whole = os.pread(fd, lock_holder.RECORD_BYTES, 0)
        forged = json.loads(whole)
        for raw in (whole[:40].ljust(lock_holder.RECORD_BYTES, b'\0'), b'\xff' * lock_holder.RECORD_BYTES, b'[]',
                    json.dumps({**forged, 'pid': '1'}).encode(), json.dumps({**forged, 'kind': '/a/path'}).encode(),
                    json.dumps({**forged, 'at': 1e300}).encode(), json.dumps({**forged, 'v': 2}).encode()):
            os.ftruncate(fd, 0)
            os.pwrite(fd, raw, 0)
            self.assertIsNone(lock_holder._read(fd), raw)
        self.stall()
        event, = self.events()
        self.assertEqual(event['holder'], 'unknown')
        self.assertNotIn('lastPid', event)
        lock_holder.close(fd)

    def test_a_reboot_starts_the_count_over(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        self.look(100)
        before = self.streak()
        # The clock of the new boot is below every stored one.
        self.start = 0
        self.look(50)
        after = self.streak()
        self.assertGreater(before['first'], 50)
        self.assertEqual((after['key'], after['first'], after['last']), ('', 50, 50))
        self.stall(begin=100)
        event, = self.events()
        self.assertEqual((event['holder'], 'lastPid' in event), ('unknown', False))
        lock_holder.close(fd)

    def test_a_wall_clock_jump_neither_makes_nor_hides_a_stall(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        for jump in (-86400, 86400):
            with patch.object(lock_holder.time, 'time', return_value=time.time() + jump):
                self.look(100)
                self.look(100 + REFRESH)
        self.assertEqual(self.events(), [])
        self.stall(begin=100)
        self.assertEqual(len(self.events()), 1)
        lock_holder.close(fd)

    def test_an_event_that_could_not_be_written_is_tried_again(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        with patch.object(diagnostics, 'emit', return_value=False) as emit:
            self.stall()
        self.assertEqual(emit.call_count, 1)
        self.assertEqual(self.events(), [])
        self.look(100 + STALL + REFRESH)
        self.look(100 + STALL + 2 * REFRESH)
        self.assertEqual(len(self.events()), 1)
        lock_holder.close(fd)

    def test_two_contenders_at_the_limit_write_one_event(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        for offset in range(100, 100 + STALL, REFRESH):
            self.look(offset)
        behind = (self.root / 'compute.busy.json').read_bytes()
        self.look(100 + STALL)
        # The second contender read the streak before the first one reported it.
        (self.root / 'compute.busy.json').write_bytes(behind)
        with patch.object(lock_holder.os.path, 'lexists', return_value=False):
            self.look(100 + STALL)
        self.assertEqual(len(self.events()), 1)
        lock_holder.close(fd)

    def test_files_are_private_and_the_record_names_no_path(self):
        fd = self.hold()
        lock_holder.take(fd, 'inference')
        self.stall()
        self.assertEqual({path.name: path.stat().st_mode & 0o777 for path in self.root.glob('compute*')},
                         {'compute.lock': 0o600, 'compute.busy.json': 0o600, 'compute.busy.reported': 0o600})
        self.assertEqual(set(self.record()), {'v', 'pid', 'kind', 'at', 'up', 'version'})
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

    def test_process_age_of_a_live_and_an_exited_process(self):
        self.assertGreaterEqual(lock_holder.process_age(os.getpid()), 0)
        child = subprocess.Popen([sys.executable, '-c', ''])
        child.wait(timeout=30)
        self.assertEqual(lock_holder.process_age(child.pid), -1)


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
                self.assertEqual(set(self.record()), {'v', 'free', 'up'})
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
        self.assertEqual(set(self.record('runtime-worker.lock')), {'v', 'free', 'up'})

    def test_real_contenders_of_both_locks_start_a_count_each(self):
        queue = runtime_work.WakeQueue(self.root)
        queue.put('laya-sync', '/synthetic/a', now=0)
        controller = Coordinator(self.root, clock=lambda: 0)
        for name in ('runtime-worker.lock', 'compute.lock'):
            fd = os.open(self.root / name, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.addCleanup(os.close, fd)
        self.assertEqual(runtime_work._wake(queue), 'busy')
        with self.assertRaises(ResourceDeferred), controller.inference_compute(None):
            self.fail('compute admitted while held')
        for name in ('runtime-worker', 'compute'):
            row = json.loads((self.root / (name + '.busy.json')).read_text())
            self.assertEqual((row['key'], row['first']), ('', row['last']))
        self.assertEqual(self.events(), [])
