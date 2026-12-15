"""One representative A-matrix cell of each kind (P, FC, FM, C5, B60) through a real sync pass.

The runtime matrix (``test_admission_matrix_1117``) runs every sync cell at the
coordinator's ``index_activity``; these cells check the pass takes that boundary:
a veto defers only the vectors (the lexical head publishes, no provider call), and
the next admitted pass fills the vectors of the same head.
"""

import json
from unittest import mock

from memvane.resident.types import EMBED_POLICY
from memvane.runtime import api as runtime
from memvane.sync import api as sync
from memvane.sync import product_sync_worker as worker
from memvane.sync.tests.support import SyncCase


class SyncAdmissionEntry(SyncCase):
    def setUp(self):
        super().setUp()
        self.tick = 1000.
        lane = self.tmp / 'admission'
        lane.mkdir(mode=0o700)
        self.latch = lane / 'index-recovery.json'
        self.owner = runtime.coordinator(lane, clock=lambda: self.tick, wall=lambda: 1796000000. + self.tick)

    def sample(self, load, memory=True):
        return {'ready': True, 'observed_at_mono': self.tick, 'load_per_cpu': load, 'total_mib': 16384,
                'available_mib': 8192 if memory else 384, 'query_status': {'memory_pressure': 'ok'},
                'memory_pressure': {'level': 'normal', 'system_free_percent': 60}}

    def run_at(self, load, memory=True, token=None):
        if token:self.card(self.CARDS[0][0], token)
        report = self.sample(load, memory)
        with self.provider_calls() as calls, mock.patch.object(worker, 'resource_report', return_value=report):
            result = sync.run(self.project, coordinator=self.owner, report=report,
                              start_service=self.target.provider.start_service)
        return result, calls

    def assert_deferred(self, result, calls, reason):
        # The target's retry: a deferred pass over a lexical head, no provider call, no failure.
        self.assertEqual((result['state'], result.get('reason'), result['vector']), (
            'deferred', 'index_deferred_resource',
            {'state': 'deferred', 'reason': 'index_deferred_resource', 'detail': reason}), result)
        self.assertEqual((calls, self.coverage(self.head()[0])[1]), ([], 'lexical'))

    def assert_filled(self, result, calls):
        self.assertEqual((result['vector']['state'], [kind for kind, _ in calls]), ('published', ['chunks']), result)
        self.assertEqual(self.coverage(self.head()[0])[1], 'complete')

    def rejected_at(self):
        state = json.loads(self.latch.read_text())
        return state['paused'], state.get('rejected_at')

    def pause_latch(self):
        """The current writer's latch: one shared CPU veto at this tick."""
        self.assertFalse(self.owner.index_check(EMBED_POLICY, self.sample(2.0))['ready'])

    def test_a01_passes_and_fills_the_vectors(self):
        result, calls = self.run_at(.25, token='admitpass')
        self.assert_filled(result, calls)
        self.assertFalse(self.latch.exists())

    def test_a05_cpu_veto_defers_the_vectors_and_records_the_rejection(self):
        result, calls = self.run_at(1.1, token='cpuveto')
        self.assert_deferred(result, calls, 'cpu_pressure')
        self.assertEqual(self.rejected_at(), (True, 1000.))

    def test_a02_memory_veto_defers_the_vectors_and_records_the_rejection(self):
        result, calls = self.run_at(.25, memory=False, token='memveto')
        self.assert_deferred(result, calls, 'memory_reserve')
        self.assertEqual(self.rejected_at(), (True, 1000.))

    def test_a13_paused_latch_releases_at_five_seconds(self):
        self.pause_latch()
        self.tick += 4
        result, calls = self.run_at(.25, token='calmhold')
        self.assert_deferred(result, calls, 'resource_recovery_hysteresis')
        self.tick += 1
        result, calls = self.run_at(.25)
        self.assert_filled(result, calls)
        self.assertEqual(json.loads(self.latch.read_text()), {'paused': False})

    def test_a15_busy_recovery_holds_until_sixty_seconds(self):
        self.pause_latch()
        self.tick += 5
        result, calls = self.run_at(.75, token='busyhold')
        self.assert_deferred(result, calls, 'resource_recovery_hysteresis')
        self.tick += 54
        result, calls = self.run_at(.75)
        self.assert_deferred(result, calls, 'resource_recovery_hysteresis')
        self.tick += 1
        result, calls = self.run_at(.75)
        self.assert_filled(result, calls)
        self.assertEqual(json.loads(self.latch.read_text()), {'paused': False})
