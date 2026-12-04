"""v1.1.9 E2E training cooperative yield, 5s priority ceiling, resume, and RSS reservation."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from memvane.learning.context_learning import local_cycle, training_cursor as cursor
from memvane.learning.context_learning.local_cycle import ResourceDeferred
from memvane.runtime import api as runtime_api
from tests.support.case import wait_until

ROOT = Path(__file__).resolve().parents[4]

_CHILD_SCRIPT = r"""
import json, os, select, sys
from pathlib import Path

mode, req_path, out_path = sys.argv[1:4]
req = json.loads(Path(req_path).read_text())
sys.path.insert(0, req['repo_root'])
from memvane.learning.context_learning import training_cursor as cursor
from memvane.runtime import api as runtime_api

try:
    guard = runtime_api.training_guard(req['learning_control'])
    groups = [['g0'], ['g1']]
    state = cursor.UpdateCursor(req, groups)
    trace = Path(req['trace_path'])
    log = trace.read_text().splitlines() if trace.exists() else []
    for index in range(state.step, len(groups)):
        group = groups[index]
        guard.poll()
        log.append(group[0])
        trace.write_text('\n'.join(log) + '\n')
        def save(path, tag=group[0]):
            path.write_bytes(tag.encode('utf8'))
            path.chmod(0o600)
        state.commit(index + 1, save, {'cpu': [index + 1], 'mps': None})
        yield_flag = Path(req['yield_flag'])
        if index == 0 and yield_flag.exists():
            Path(req['ready_flag']).write_text('1')
            select.select([guard.stop_fd], [], [], 20)
            guard.poll()
    cursor.recover_completed(req)
    Path(out_path).write_text(json.dumps({'schema_version': 1, 'status': 'trained'}))
    Path(out_path).chmod(0o600)
except ValueError as exc:
    Path(out_path).write_text(json.dumps({'schema_version': 1, 'error_code': str(exc)}))
    Path(out_path).chmod(0o600)
    sys.exit(1)
"""


class TrainingYieldResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.root.chmod(0o700)
        self.env = patch.dict(
            os.environ,
            {'MEMVANE_TEST_RUNTIME_ROOT': str(self.root), 'QMD_SETUP_GUARD_FIXTURE': '', 'QMD_SANDBOX': ''},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        topology = patch('os.cpu_count', return_value=18)
        topology.start()
        self.addCleanup(topology.stop)
        self.clock = [0.0]
        self.report = {
            'ready': True,
            'observed_at_mono': 0.0,
            'total_mib': 16000,
            'available_mib': 12000,
            'load_per_cpu': 0.1,
            'swap_used_mib': 0,
            'query_status': {'memory_pressure': 'ok'},
            'memory_pressure': {'level': 'normal', 'system_free_percent': 70},
        }
        self.policy = {
            'maxLoadPerCpu': 1.0,
            'minAvailableMib': 768,
            'maxRssMib': 512,
            'targetHeadroomFraction': 0.0,
        }

    @staticmethod
    def _group_gone_after_signal(_pid, sig):
        if sig == 0:
            raise ProcessLookupError()

    def test_cooperative_yield_on_index_demand_resumes_from_committed_cursor(self):
        runtime_root = runtime_api.service_root(create=True)
        controller = runtime_api.coordinator(runtime_root)
        artifact = self.root / 'head.safetensors'
        trace = self.root / 'groups.log'
        yield_flag = self.root / 'yield.flag'
        ready_flag = self.root / 'ready.flag'
        yield_flag.write_text('1')
        tight_report = {
            **self.report,
            'observed_at_mono': 1.0,
            'available_mib': 1279,
            'memory_pressure': {'level': 'warning', 'system_free_percent': 12},
        }
        seen_admission = []

        def trigger_index_demand():
            wait_until(ready_flag.exists, timeout=10)
            wait_until(lambda: (runtime_root / 'learning-reservation.json').is_file(), timeout=10)
            seen_admission.append(
                controller.index_check(self.policy, {**tight_report, 'observed_at_mono': time.monotonic()})
            )

        helper = threading.Thread(target=trigger_index_demand, daemon=True)
        helper.start()

        control = {
            'schema': 1,
            'root': str(runtime_root),
            'policy': self.policy,
            'namespace': 'yield-resume',
            'job_id': 'job-1',
        }
        request = {
            'repo_root': str(ROOT),
            'artifact_path': str(artifact),
            'learning_control': control,
            'trace_path': str(trace),
            'yield_flag': str(yield_flag),
            'ready_flag': str(ready_flag),
        }

        # Pass 1: child commits g0, waits on stop pipe, yields cleanly when index_check signals demand.
        try:
            with controller.training(self.policy, {**self.report, 'observed_at_mono': time.monotonic()}) as (coord_fd, _):
                trainer = local_cycle.LocalTrainer(
                    [sys.executable, '-B', '-c', _CHILD_SCRIPT],
                    max_seconds=20,
                    pressure_probe=lambda **_kw: {**self.report, 'observed_at_mono': time.monotonic()},
                    require_monitor=False,
                )
                trainer.learning_control = control
                trainer.coordination_fd = coord_fd
                trainer.inherited_fds = (coord_fd,)
                with self.assertRaisesRegex(ResourceDeferred, 'trainer_failed:learning_yield'):
                    trainer.call('train', request, self.root / 'result-1.json', cwd=self.root)
        finally:
            helper.join(timeout=20)

        self.assertTrue((self.root / 'resource-defer.json').is_file())
        self.assertFalse((ROOT / 'resource-defer.json').exists())

        self.assertTrue(seen_admission and seen_admission[0]['ready'], seen_admission)
        self.assertGreater(seen_admission[0]['memory_admission'].get('reclaimable_learning_mib', 0), 0)
        self.assertFalse((runtime_root / 'learning-reservation.json').exists())
        self.assertEqual(trace.read_text().splitlines(), ['g0'])

        # Once index demand clears, pass 2 resumes at g1 without repeating g0.
        yield_flag.unlink(missing_ok=True)
        (runtime_root / 'index-demand.json').unlink(missing_ok=True)
        with controller.training(self.policy, {**self.report, 'observed_at_mono': time.monotonic()}) as (coord_fd, _):
            trainer2 = local_cycle.LocalTrainer(
                [sys.executable, '-B', '-c', _CHILD_SCRIPT],
                max_seconds=20,
                pressure_probe=lambda **_kw: {**self.report, 'observed_at_mono': time.monotonic()},
                require_monitor=False,
            )
            trainer2.learning_control = control
            trainer2.coordination_fd = coord_fd
            trainer2.inherited_fds = (coord_fd,)
            response, _obs = trainer2.call('train', request, self.root / 'result-2.json', cwd=self.root)

        self.assertEqual(response['status'], 'trained')
        self.assertEqual(trace.read_text().splitlines(), ['g0', 'g1'])
        self.assertEqual(artifact.read_bytes(), b'g1')
        self.assertIsNotNone(cursor.completion(request))

    def test_unresponsive_trainer_terminates_after_priority_grace_and_clears_rss(self):
        held = []
        process = Mock(pid=999991, returncode=None)
        process.poll.side_effect = lambda: process.returncode

        def spawn(*_args, **options):
            held.append(os.dup(options['pass_fds'][-1]))
            return process

        def wait(**_options):
            process.returncode = -15
            return -15

        process.wait.side_effect = wait
        controller = runtime_api.coordinator(self.root, clock=lambda: self.clock[0], wall=lambda: 1000.0 + self.clock[0])
        tight_report = {
            **self.report,
            'observed_at_mono': 0.0,
            'available_mib': 500,
            'memory_pressure': {'level': 'warning', 'system_free_percent': 12},
        }
        stats = subprocess.CompletedProcess([], 0, stdout='999991 1.0 2097152\n')
        observed_index_check = []

        def fake_sleep(seconds):
            self.clock[0] += seconds
            if not observed_index_check and (self.root / 'learning-reservation.json').exists():
                observed_index_check.append(
                    controller.index_check(
                        self.policy,
                        {**tight_report, 'observed_at_mono': self.clock[0]},
                    )
                )

        trainer = local_cycle.LocalTrainer(
            [sys.executable],
            max_seconds=20,
            pressure_probe=lambda **_kw: {**self.report, 'observed_at_mono': self.clock[0]},
            require_monitor=True,
        )
        trainer.learning_control = {'policy': self.policy}
        try:
            with controller.training(self.policy, self.report):
                with patch('memvane.runtime.api.coordinator', return_value=controller), \
                     patch.object(local_cycle.subprocess, 'Popen', side_effect=spawn), \
                     patch.object(local_cycle.subprocess, 'run', return_value=stats), \
                     patch.object(local_cycle.time, 'monotonic', side_effect=lambda: self.clock[0]), \
                     patch.object(local_cycle.time, 'sleep', side_effect=fake_sleep), \
                     patch.object(local_cycle.os, 'killpg', side_effect=self._group_gone_after_signal) as send:
                    with self.assertRaisesRegex(ResourceDeferred, 'trainer_running_priority_index_work'):
                        trainer._call('train', {}, self.root / 'result', cwd=self.root)
            self.assertEqual(os.read(held[0], 1), b'y')
            self.assertEqual(
                send.call_args_list,
                [
                    unittest.mock.call(999991, signal.SIGTERM),
                    unittest.mock.call(999991, signal.SIGKILL),
                    unittest.mock.call(999991, 0),
                ],
            )
            self.assertTrue(5.0 <= self.clock[0] <= 5.5, self.clock[0])
            self.assertTrue(observed_index_check and observed_index_check[0]['ready'], observed_index_check)
            self.assertEqual(observed_index_check[0]['memory_admission'].get('reclaimable_learning_mib'), 2048)
            self.assertFalse((self.root / 'learning-reservation.json').exists())
        finally:
            for fd in held:
                os.close(fd)


if __name__ == '__main__':
    unittest.main()
