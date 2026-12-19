"""The index admission and optimizer use the real lease, demand and cursor writers."""
from pathlib import Path
from unittest.mock import patch

from memvane.learning.context_learning import training_cursor
from memvane.learning.tests.integration.test_global_selector import READY
from memvane.runtime import api as runtime
from tests.support.case import FixtureCase


class GlobalOptimizerBoundary(FixtureCase):
    def _groups(self, group_count, *, inject):
        self.calls = []
        self.credit = []
        self.index_results = []
        self.policy = {'minAvailableMib': 768, 'maxRssMib': 4096, 'maxLoadPerCpu': 1}
        coord = runtime.coordinator()
        report = {**READY, 'observed_at_mono': coord.clock()}
        request = {'artifact_path': str(self.tmp / 'candidate.artifact')}
        control = {'schema': 1, 'root': str(coord.root), 'policy': self.policy,
                   'namespace': 'fixture', 'job_id': 'optimizer-fixture'}
        groups = [[group] for group in range(group_count)]

        def update(group, _size):
            self.calls.append(group[0])
            if len(self.calls) == 1:
                inject(coord, report)
                guard.poll()
            return 0.1

        def save(path):
            path.write_bytes(b'committed optimizer head')
            path.chmod(0o600)

        cursor = training_cursor.UpdateCursor(request, groups)
        with coord.training(self.policy, report) as (lease, _), \
                patch.dict('os.environ', {'QMD_TRAINER_COORD_FD': str(lease)}):
            guard = runtime.training_guard(control, commit_priority=True)
            # Use the admitted fixture report throughout these synthetic groups.
            guard.report = report
            guard.next_probe = float('inf')
            guard.poll()
            try:
                training_cursor.run_updates(cursor, groups, guard, update, save,
                                            lambda: {'cpu': [1], 'mps': None},
                                            committed_boundary=guard.committed_boundary)
            finally:
                self.committed = cursor.step
        return request

    def _demand(self, coord, report):
        result = coord.index_check(self.policy, report)
        self.credit.append(result['memory_admission'].get('reclaimable_learning_mib', 0))
        self.index_results.append(result['ready'])
        self.assertTrue(coord.priority_work())

    def test_index_priority_yields_only_after_committed_group(self):
        with self.assertRaisesRegex(ValueError, 'learning_yield'):
            self._groups(2, inject=self._demand)
        self.assertEqual((self.committed, self.calls, self.credit, self.index_results), (1, [0], [0], [True]))

    def test_final_group_seals_without_extra_trainer_for_index_demand(self):
        request = self._groups(1, inject=self._demand)
        self.assertTrue(training_cursor.recover_completed(request))
        self.assertEqual((self.committed, self.calls, self.credit), (1, [0], [0]))
        self.assertTrue(Path(request['artifact_path']).is_file())
        self.assertIsNotNone(training_cursor.completion(request))
