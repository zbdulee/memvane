"""v1.1.9 1.1-3 admission split, isolated recovery, and reclaimable learning memory."""
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.resident import api as resident
from memvane.runtime import api as runtime_api

_LEARNING_CODE = re.compile(r'learning_[a-z_]{1,60}')


class IndexAdmissionSplitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.root.chmod(0o700)
        self.now = [100.0]
        self.wall = [1000.0]
        self.controller = runtime_api.coordinator(
            self.root,
            clock=lambda: self.now[0],
            wall=lambda: self.wall[0],
        )
        self.policy = {
            'maxLoadPerCpu': 1.0,
            'minAvailableMib': 1000,
            'maxRssMib': 512,
            'targetHeadroomFraction': 0.1,
        }
        self.good_report = {
            'ready': True,
            'observed_at_mono': 100.0,
            'total_mib': 16000,
            'available_mib': 8000,
            'load_per_cpu': 0.2,
            'swap_used_mib': 0,
            'query_status': {'memory_pressure': 'ok'},
            'memory_pressure': {'level': 'normal', 'system_free_percent': 80},
        }
        self.tight_report = {
            **self.good_report,
            'available_mib': 400,
            'memory_pressure': {'level': 'warning', 'system_free_percent': 12},
        }
        self.stressed_report = {
            **self.good_report,
            'available_mib': 200,
            'load_per_cpu': 2.0,
            'memory_pressure': {'level': 'warning', 'system_free_percent': 8},
        }
        self.critical_report = {
            **self.good_report,
            'available_mib': 50,
            'memory_pressure': {'level': 'critical', 'system_free_percent': 2},
        }

    def test_learning_locks_and_recovery_never_block_indexing_or_recall(self):
        import fcntl
        # Pause learning recovery and hold all learning/provider kernel locks.
        self.assertFalse(self.controller.check(self.policy, self.stressed_report)['ready'])
        self.assertTrue((self.root / 'resource-recovery.json').exists())

        for lock_name in ('provider.lock', 'control.lock', 'trainer.lock', 'compute.lock'):
            fd = (self.root / lock_name).open('a+')
            self.addCleanup(fd.close)
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.addCleanup(fcntl.flock, fd.fileno(), fcntl.LOCK_UN)
        inf_fd = (self.root / 'inference-0.lock').open('a+')
        self.addCleanup(inf_fd.close)
        fcntl.flock(inf_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(fcntl.flock, inf_fd.fileno(), fcntl.LOCK_UN)

        # Indexing admission ignores held learning locks, inference demand, and learning recovery.
        admitted = self.controller.index_check(self.policy, self.good_report)
        self.assertTrue(admitted['ready'], admitted)
        with self.controller.index_activity(self.policy, self.good_report):
            pass
        self.assertIsNone(resident.admit_query(coordinator=self.controller, report=self.good_report))

        # Learning admission still defers under the same held state.
        with self.assertRaises(ResourceDeferred):
            with self.controller.activity('provider', self.policy, self.good_report):
                pass

    def test_indexing_recovery_and_deferral_stay_isolated_from_learning(self):
        with self.assertRaises(ResourceDeferred) as caught:
            with self.controller.index_activity(self.policy, self.stressed_report):
                self.fail('stressed report must defer indexing')
        code = str(caught.exception)
        self.assertEqual(code, 'index_deferred_resource')
        self.assertIsNone(_LEARNING_CODE.fullmatch(code))
        self.assertTrue((self.root / 'index-recovery.json').exists())
        self.assertFalse((self.root / 'resource-recovery.json').exists())

        # Indexing hits its own recovery hysteresis, while learning stays unaffected.
        self.now[0] += 1.0
        self.wall[0] += 1.0
        good_later = {**self.good_report, 'observed_at_mono': self.now[0]}
        cooled = self.controller.index_check(self.policy, good_later)
        self.assertFalse(cooled['ready'], cooled)
        self.assertEqual(cooled['reason'], 'resource_recovery_hysteresis')
        self.assertTrue(self.controller.check(self.policy, good_later)['ready'])

        # Recovery completes once indexing observes sustained calm headroom within gap budget.
        for step in (3.0, 3.0):
            self.now[0] += step
            self.wall[0] += step
            recovered = self.controller.index_check(
                self.policy,
                {**self.good_report, 'observed_at_mono': self.now[0]},
            )
        self.assertTrue(recovered['ready'], recovered)

    def test_unverified_trainer_lock_does_not_gate_index_or_provide_credit(self):
        reservation = self.root / 'learning-reservation.json'
        lock = self.root / 'trainer.lock'
        with self.controller.training(self.policy, self.good_report):
            self.controller.record_training_memory(4000)
            self.assertTrue(reservation.is_file())
            lock.chmod(0o644)
            try:
                self.assertTrue(self.controller.index_check(self.policy, self.good_report, mode='query')['ready'])
                tight = self.controller.index_check(self.policy, self.tight_report, mode='query')
                self.assertFalse(tight['ready'], tight)
                self.assertFalse((self.root / 'index-demand.json').exists())
            finally:
                lock.chmod(0o600)

    def test_active_training_memory_is_reclaimable_and_signals_index_demand(self):
        # Stale reservation without trainer.lock is ignored.
        self.controller.record_training_memory(4000)
        self.assertFalse((self.root / 'learning-reservation.json').exists())
        denied = self.controller.index_check(self.policy, self.tight_report)
        self.assertFalse(denied['ready'], denied)
        self.assertFalse(self.controller.priority_work())
        (self.root / 'index-recovery.json').unlink(missing_ok=True)

        with self.controller.training(self.policy, self.good_report):
            self.controller.record_training_memory(4000)
            self.assertTrue((self.root / 'learning-reservation.json').is_file())

            # Target headroom is max(1000, 16000*0.1)=1600; 400 + 4000 >= 1600 passes.
            admitted = self.controller.index_check(self.policy, self.tight_report)
            self.assertTrue(admitted['ready'], admitted)
            self.assertEqual(admitted['memory_admission'].get('reclaimable_learning_mib'), 4000)
            self.assertTrue((self.root / 'index-demand.json').is_file())
            self.assertTrue(self.controller.priority_work())

            # Critical pressure is never bypassed by reclaimable learning memory.
            critical = self.controller.index_check(self.policy, self.critical_report)
            self.assertFalse(critical['ready'], critical)
            (self.root / 'index-recovery.json').unlink(missing_ok=True)

            # Insufficient reclaimable memory still defers indexing.
            self.controller.record_training_memory(500)
            still_tight = self.controller.index_check(self.policy, self.tight_report)
            self.assertFalse(still_tight['ready'], still_tight)
            (self.root / 'index-recovery.json').unlink(missing_ok=True)

        # Exiting training cleans up the reservation; unheld reservation cannot be credited.
        self.assertFalse((self.root / 'learning-reservation.json').exists())
        (self.root / 'learning-reservation.json').write_text(json.dumps({'schema': 1, 'reservedMib': 4000}))
        stale_denied = self.controller.index_check(self.policy, self.tight_report)
        self.assertFalse(stale_denied['ready'], stale_denied)

        # Index demand expires once its TTL elapses.
        self.wall[0] += 15.0
        self.assertFalse(self.controller.priority_work())


if __name__ == '__main__':
    unittest.main()
