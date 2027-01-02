"""The recovery latch is compared across processes, so its anchors use one shared clock.

macOS Python 3.9 counts ``time.monotonic`` from the start of its own process.
Each case is a row of the table in docs/dev/progress-1.1.20-runtime.md. State
comes from the product writer, in another process or from the 1.1.19 tree.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

from memvane.runtime import lock_holder, recovery_state, resource_coordination as rc
from tests.support.case import FixtureCase, scaled
from tests.support.released_writer import ROOT, ReleasedWriter

POLICY = {'maxRssMib': 512, 'minAvailableMib': 768, 'maxLoadPerCpu': 1}
PYTHONS = sorted({sys.executable, *(['/usr/bin/python3'] if os.path.exists('/usr/bin/python3') else [])})

# One fresh process per admission, ``ago`` seconds in the past on every clock it reads.
ADMIT = r'''
import json, sys, time
from unittest.mock import patch
from memvane.runtime import resource_coordination as rc
root, policy, report, ago = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3]), float(sys.argv[4])
wall = time.time
with patch.object(rc, '_UPTIME_OFFSET', rc._UPTIME_OFFSET - ago):
    owner = rc.Coordinator(root, wall=lambda: wall() - ago)
    print(json.dumps(owner.index_check(policy, dict(report, observed_at_mono=time.monotonic()))))
'''
RELEASED = r'''
import json, sys
from memvane.runtime import resource_coordination as rc
root, policy, report, tick, wall = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3]), float(sys.argv[4]), float(sys.argv[5])
owner = rc.Coordinator(root, clock=lambda: tick, wall=lambda: wall)
assert owner.index_check(policy, dict(report, observed_at_mono=tick))['reason'] == 'cpu_pressure'
'''


def report(load):
    return {'ready': True, 'total_mib': 16000, 'available_mib': 12000, 'load_per_cpu': load,
            'query_status': {'memory_pressure': 'ok'}, 'memory_pressure': {'level': 'normal', 'system_free_percent': 70}}


class RecoveryClock(FixtureCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.released = ReleasedWriter(cls, 'v1.1.19')

    def setUp(self):
        super().setUp()
        self.fresh('state')

    def fresh(self, name):
        self.root = self.tmp / name
        self.root.mkdir(mode=0o700)

    def state(self):
        return json.loads((self.root / 'index-recovery.json').read_text())

    def admit(self, python, load, ago=0.):
        done = subprocess.run([python, '-B', '-c', ADMIT, str(self.root), json.dumps(POLICY), json.dumps(report(load)),
                               str(ago)], cwd=ROOT, capture_output=True, text=True, timeout=scaled(30), check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def here(self, load, ahead=0.):
        """One admission in this process, ``ahead`` seconds from now on every clock."""
        owner = rc.Coordinator(self.root, clock=lambda: lock_holder.uptime() + ahead, wall=lambda: time.time() + ahead)
        return owner.index_check(POLICY, dict(report(load), observed_at_mono=owner.clock()))

    def test_a_pause_written_by_one_process_ends_in_another_on_every_python(self):
        for writer in PYTHONS:
            for reader in PYTHONS:
                with self.subTest(writer=writer, reader=reader):
                    self.fresh(f'cell-{PYTHONS.index(writer)}-{PYTHONS.index(reader)}')
                    self.assertEqual(self.admit(writer, 2., ago=60)['reason'], 'cpu_pressure')
                    written = self.state()['rejected_at']
                    self.assertAlmostEqual(written, lock_holder.uptime() - 60, delta=scaled(20))
                    self.assertEqual(self.admit(reader, .1, ago=59.5)['reason'], 'resource_recovery_hysteresis')
                    self.assertEqual(self.state()['rejected_at'], written)  # The window runs on; it does not restart.
                    self.assertTrue(self.admit(reader, .1)['ready'])
                    self.assertEqual(self.state(), {'paused': False})

    def seed(self, tick, wall):
        self.released.run(RELEASED, self.root, json.dumps(POLICY), json.dumps(report(2.)), tick, wall)
        self.assertTrue(self.state()['paused'])

    def test_a_1119_state_of_either_python_ends_within_one_window(self):
        # Python 3.13 already wrote uptime: its window goes on.
        self.seed(lock_holder.uptime() - 30, time.time() - 30)
        self.assertTrue(self.here(.1)['ready'])
        # Python 3.9 wrote the age of its process: one fresh window, then it ends.
        self.fresh('old')
        self.seed(.05, time.time() - 3600)
        self.assertEqual(self.here(.1)['retry_after_seconds'], recovery_state.CALM_SECONDS)
        self.assertTrue(self.here(.1, ahead=6)['ready'])

    def test_a_future_anchor_or_another_boot_starts_one_window(self):
        cases = {'future': lambda: self.here(2., ahead=7200),
                 'reboot': lambda: self._other_boot()}
        for name, write in cases.items():
            with self.subTest(name):
                self.fresh(name)
                self.assertEqual(write()['reason'], 'cpu_pressure')
                self.assertEqual(self.here(.1)['retry_after_seconds'], recovery_state.CALM_SECONDS)
                self.assertTrue(self.here(.1, ahead=6)['ready'])

    def _other_boot(self):
        with patch.object(recovery_state, 'boot_id', return_value='earlier-boot'):
            return self.here(2., ahead=-3600)
