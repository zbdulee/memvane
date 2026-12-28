"""The A matrix for the learning callers: a real project worker pass and the global preflight.

The latch fixtures and cells are the runtime matrix's (``AdmissionCells``). A project cell runs
``run-project`` with the cell's coordinator and sample; a global cell runs the Selector's
preflight and training admission and, on a veto, its ``_defer_before_start``.
"""

from unittest.mock import patch

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import shared
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning.trainer_footprint import admission_view
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from memvane.learning.tests.integration.test_global_selector import READY
from memvane.learning.tests.statemachine.test_m04_cycle import CycleFixture
from memvane.runtime import api as runtime
from memvane.runtime.tests.integration.test_admission_matrix_1117 import POLICY, AdmissionCells


class LearningAdmissionMatrix(AdmissionCells, CycleFixture):
    CALLERS = ('project', 'global')

    def setUp(self):
        super().setUp()
        self.groot = selector.global_root(create=True)

    def _cell_root(self, name):
        # One coordinator root as in the product: it is part of the training request's identity.
        # Each cell starts from no latch and writes its own fixture.
        root = self.tmp / 'coordination'
        root.mkdir(mode=0o700, exist_ok=True)
        for latch in ('resource-recovery.json', 'index-recovery.json'):
            (root / latch).unlink(missing_ok=True)
        return root

    def _call_project(self, report):
        before, job = len(self.attempts), self.job()
        with patch.object(runtime, 'coordinator', return_value=self.coordinator), \
                patch.object(runtime, 'resource_report', return_value=report):
            # The step a pass that reaches the trainer takes: one slice, then a yield.
            result = self.attempt('yield_progress')
        admitted = len(self.attempts) == before + 1
        after = self.job()
        self.assertEqual((result['status'], after[1], after[2]), ('deferred_resource', 'deferred', 0))
        if job is not None:self.assertEqual(after[0], job[0])
        if not admitted:
            # The worker's own retry (``retryInSeconds``) and no trainer start.
            self.assertEqual((type(result['retryInSeconds']), result['retryInSeconds'] > 0), (int, True))
        return admitted

    def _call_global(self, report):
        entered, cycle_id, now = [], 'global-' + 'a' * 20, self.clock + self.wall_offset
        ready, verdict = selector._check_idle_and_resources(self.policy, self.coordinator, lambda _: report)
        if ready:
            try:
                with self.coordinator.training(self.policy, report):
                    entered.append(cycle_id)
            except ResourceDeferred as exc:
                verdict = {**exc.report, 'reason': exc.report.get('reason', str(exc))}
        if not entered:
            seq = (apply.read_schedule(self.groot) or {}).get('scheduleSeq', 0)
            result = selector._defer_before_start(self.groot, cycle_id, now, verdict, {'seq': seq})
            # The obligation: a pending schedule at the retry due; never a job or an attempt.
            schedule = apply.read_schedule(self.groot)
            self.assertEqual((schedule['scheduleSeq'], schedule['reconcilePending'], schedule['nextCheckAtEpoch']),
                             (seq + 1, True, now + result['retryInSeconds']))
            self.assertFalse((self.groot / rules.DATABASE_NAME).exists())
        return bool(entered)


class GlobalAdmissionEntry(GlobalWakeFixture):
    """One representative cell of each kind (P, FC, FM, C5, B60) through the real ``run_cycle``.

    The rest of the global column runs at the ``_check_idle_and_resources`` and
    ``_defer_before_start`` boundary above; these cells check the entry takes that boundary.
    """

    def setUp(self):
        super().setUp()
        project = read.eligible_projects()[0]
        self.limit = admission_view(self.selector, project['policy'], bounded_training=True)['maxLoadPerCpu']

    def sample(self, load, memory=True):
        return {**READY, 'observed_at_mono': self.tick, 'load_per_cpu': load,
                'available_mib': 10000 if memory else 384}

    def run_at(self, load, memory=True):
        before = len(self.train_calls)
        result = self.cycle(resource_probe=lambda _: self.sample(load, memory))
        return result, len(self.train_calls) - before

    def assert_deferred(self, result, trained, reason):
        schedule = apply.read_schedule(self.selector)
        self.assertEqual((result['status'], result['reason'], trained), ('deferred_resource', reason, 0))
        # The obligation the veto leaves: the scan due again at the retry; no job, no attempt.
        self.assertEqual((schedule['reconcilePending'], schedule['nextCheckAtEpoch']),
                         (True, self.now + result['retryInSeconds']))
        self.assert_no_jobs_or_cycles()

    def pause_latch(self):
        """The current writer's latch: one shared CPU veto at this tick."""
        self.assertFalse(self.coord.check(POLICY, self.sample(2.0))['ready'])

    def test_a01_passes_and_trains(self):
        result, trained = self.run_at(.25)
        self.assertEqual((trained, result['status']), (1, 'applied'), result)

    def test_a05_cpu_veto_defers_to_the_schedule(self):
        result, trained = self.run_at(self.limit + .05)
        self.assert_deferred(result, trained, 'cpu_pressure')
        self.assertFalse((self.coord.root / 'resource-recovery.json').exists())

    def test_a02_memory_veto_defers_to_the_schedule(self):
        result, trained = self.run_at(.25, memory=False)
        self.assert_deferred(result, trained, 'memory_reserve')

    def test_a13_paused_latch_releases_at_five_seconds(self):
        self.pause_latch()
        self.advance(4)
        result, trained = self.run_at(.25)
        self.assert_deferred(result, trained, 'resource_recovery_hysteresis')
        self.assertEqual(result['retryInSeconds'], 1)
        self.advance(1)
        result, trained = self.run_at(.25)
        self.assertEqual((trained, result['status']), (1, 'applied'), result)

    def test_a15_busy_recovery_holds_until_sixty_seconds(self):
        self.pause_latch()
        busy = .75 * self.limit
        self.advance(5)
        result, trained = self.run_at(busy)
        self.assert_deferred(result, trained, 'resource_recovery_hysteresis')
        # The busy sample holds the window to 60 s: the scan's due is that boundary.
        self.assertEqual(result['retryInSeconds'], 55)
        self.advance(54)
        result, trained = self.run_at(busy)
        self.assertEqual((result['status'], trained), ('waiting_interval', 0))
        self.advance(1)
        result, trained = self.run_at(busy)
        self.assertEqual((trained, result['status']), (1, 'applied'), result)
