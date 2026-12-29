"""Owned project worker admission through the application wake handler."""

from contextlib import contextmanager
import fcntl
import os
from unittest.mock import Mock, patch

from memvane.app import wiring
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning import api as learning
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import shared, shared_dispatch, shared_run, shared_train
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from memvane.learning.tests.integration.test_global_selector import READY
from memvane.runtime import api as runtime, runtime_work
from memvane.settings import api as settings


class ProjectAdmission(GlobalWakeFixture):
    def _teacher_then_training(self):
        def record_wake(kind, target, *, delay=0):
            return {'status': self.queue.offer(kind, target, delay=delay, now=self.now)}
        with patch.object(runtime, 'request', side_effect=record_wake):
            cfg = settings.find_project_config(str(self.project))['config']
            self.assertEqual(shared_run.launch(cfg, self.project)['status'], 'queued')
            row, = self.queue.pending()
            self.assertEqual(shared_dispatch.learning_worker_step(self.root, self.project, row['revision'],
                                                         spawn=lambda *a, **kw: None)['mode'], 'full')
            self.capture_a()
            fd = runtime.coordination_lock(self.root/shared_dispatch.FULL_WORKER_LOCK)
            # A transient scan alone transfers to the account ledger. Holding
            # the schedule lock keeps this fixture on the project retry path.
            schedule = runtime.coordination_lock(self.selector/'global-schedule.lock')
            try:
                fcntl.flock(schedule, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = shared._run_owned_worker(self.project, str(fd))
            finally:
                os.close(schedule)
            self.assertEqual((result['teacher']['outcomes'], result['learning_retry']['status']),
                             (['gold'], 'training_only_handoff'))
        request = shared_dispatch._full_worker_request(self.root)
        state = shared_dispatch._full_worker_state(self.root, request['nonce'])
        self.assertEqual((state['outcome'], state['acked']), (shared_dispatch.TRAINING_HANDOFF, False))
        row, = self.queue.pending()
        self.advance(row['due']-self.now)
        return cfg

    def test_project_training_handoff_preserves_gold_during_schedule_lock(self):
        from memvane.learning.context_learning import global_selector_read

        self._teacher_then_training()
        def gold():
            return global_selector_read.collect_gold_cases(global_selector_read.eligible_projects())

        committed = [item['evidence_key'] for item in gold()]
        self.assertGreater(len(committed), 0)
        with patch.object(shared_run, 'run', side_effect=AssertionError('teacher ran twice')):
            handoff = shared_run.run_training_pending(self.root, self.project)
        self.assertEqual(handoff['status'], 'global_selector_scheduled')
        self.assertEqual([item['evidence_key'] for item in gold()], committed)
        self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
        self.assertEqual((len(self.train_calls), self.calls('SELECT count(*) FROM global_consumption')),
                         (1, [(len(committed),)]))

    def test_training_only_child_can_handoff_without_local_trainer_reserve(self):
        self._teacher_then_training()
        observed = lambda: {**READY, 'observed_at_mono': self.tick, 'available_mib': 3788}
        with self.project_dispatch(observed) as spawn:
            self.assertEqual(self.project_once(), 1)
            self.assertIn('run-owned-training', spawn.call_args.args[0])
        fd = runtime.coordination_lock(self.root/shared_dispatch.FULL_WORKER_LOCK)
        offer = selector.wake.offer
        with patch.object(runtime, 'resource_report', side_effect=lambda *a, **kw: observed()), \
                patch.object(selector.wake, 'offer', side_effect=lambda groot, **options:
                             offer(groot, queue=self.queue)) as scheduled, \
                patch.object(shared_run, 'run', side_effect=AssertionError('teacher ran twice')), \
                patch.object(shared_train, 'train_due', side_effect=AssertionError('local trainer ran')):
            result = shared._run_owned_training(self.project, str(fd))
        self.assertEqual(result['status'], 'global_selector_scheduled')
        scheduled.assert_called_once()
        self.assertEqual([row['kind'] for row in self.queue.pending()].count('global-selector'), 1)
        self.assertEqual(len(self.train_calls), 0)

    def test_training_child_handoff_retry_is_counted_until_settled(self):
        """B64: the real training child hands off while ``global-schedule.lock`` is held each time."""
        from memvane.learning.context_learning import worker_retry
        self._teacher_then_training()
        observed = lambda: {**READY, 'observed_at_mono': self.tick, 'available_mib': 3788}
        with self.project_dispatch(observed) as spawn:
            self.assertEqual(self.project_once(), 1)
            self.assertIn('run-owned-training', spawn.call_args.args[0])
        wakes, results = [], []
        def record_wake(kind, target, *, delay=0):
            wakes.append((kind, delay))
            return {'status': 'queued'}
        held = runtime.coordination_lock(self.selector/'global-schedule.lock')
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # The teacher pass's own deferral is the first of the run: the child adds three more.
            with patch.object(worker_retry, 'RETRY_RESULT_LIMIT', 4), \
                    patch.object(runtime, 'resource_report', side_effect=lambda *a, **kw: observed()), \
                    patch.object(runtime, 'request', side_effect=record_wake), \
                    patch.object(shared_train, 'train_due', side_effect=AssertionError('local trainer ran')):
                for _ in range(4):
                    fd = runtime.coordination_lock(self.root/shared_dispatch.FULL_WORKER_LOCK)
                    results.append(shared._run_owned_training(self.project, str(fd)))
        finally:
            os.close(held)
        self.assertEqual([item['status'] for item in results], ['deferred_resource'] * 3 + ['idle'])
        self.assertEqual([item['global']['reason'] for item in results[:3]], ['global_schedule_busy'] * 3)
        self.assertEqual([('learning_retry' in item) for item in results], [True, True, False, False])
        self.assertEqual(wakes, [('learning', 60)] * 2)
        state = shared_dispatch._training_worker_state(self.root)
        self.assertEqual((state['outcome'], state['acked']), ('deferred_resource', False))
        self.assertEqual((len(self.train_calls), [row['kind'] for row in self.queue.pending()].count('global-selector')),
                         (0, 0))

    def test_training_only_local_path_still_checks_additive_budget(self):
        from memvane.learning.context_learning import automatic_staging, evaluation_queue
        from memvane.learning.context_learning import learning_profile
        self._teacher_then_training()
        observed = lambda: {**READY, 'observed_at_mono': self.tick, 'available_mib': 5119}
        with self.project_dispatch(observed) as spawn:
            self.assertEqual(self.project_once(), 1)
            spawn.assert_called_once()
        evaluations = evaluation_queue.EvaluationQueue(self.root)
        cycle = 'local-reviewed-cycle'
        job = evaluations.ensure(cycle, 'a'*64, 'b'*64)
        fd = runtime.coordination_lock(self.root/shared_dispatch.FULL_WORKER_LOCK)
        with patch.object(selector, 'delegates_training', return_value=False), \
                patch.object(runtime, 'coordinator', return_value=self.coord), \
                patch.object(runtime, 'resource_report', side_effect=lambda *a, **kw: observed()), \
                patch.object(automatic_staging, '_prepare_evaluation', return_value=(self.root, {}, None, job,
                        {}, [], [], [], evaluations, job)), \
                patch.object(automatic_staging, '_evaluate_staged') as evaluate, \
                patch.object(learning_profile, 'require', wraps=learning_profile.require) as permission, \
                patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            result = shared._run_owned_training(self.project, str(fd))
        self.assertEqual((result['status'], result.get('reason')), ('staged_evaluation_deferred', 'memory_reserve'), result)
        self.assertEqual((evaluations.get(job['id'])['status'], evaluate.call_count, wake.call_count), ('deferred', 0, 1))
        self.assertIn('quality_evaluate', [call.args[2] for call in permission.call_args_list])

    def test_batch_recovery_retry_uses_remaining_time_not_job_backoff(self):
        from memvane.learning.context_learning import global_selector_recovery as recovery
        job = self.release_job(self.now-11000, ('resource', 'learning_deferred_resource'))
        self.assertTrue(self.timer_pass())
        self.assertFalse(self.coord.check(runtime_work.POLICY, self.pressure())['ready'])
        self.advance(1)
        self.assertEqual(self.dispatch()['runs'], 1)
        # The remaining window is the ledger's due; the queue holds no row until it comes.
        self.assertEqual((self.queue.pending(), self.ledger_due()-self.now), ([], 4))
        self.assertEqual(self.calls('SELECT status,reason,retry_at,attempts,failures FROM global_jobs'),
                         [('deferred_resource', 'resource_recovery_hysteresis', self.now+4, 1, 0)])
        self.assertEqual((len(self.train_calls), len(self.verify_calls)), (0, 0))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job, 'applied', 2, 0)], 1))

    def test_v1116_paused_latch_three_hours_old_uses_the_fallback_window(self):
        import json
        from memvane.learning.context_learning import global_selector_recovery as recovery
        from memvane.runtime.tests.integration.test_admission_matrix_1117 import RELEASE_LATCH_WRITER
        job = self.release_job(self.now-11000, ('resource', 'learning_deferred_resource'))
        old = {**self.pressure(), 'observed_at_mono': self.tick-10800}
        self.released.run(RELEASE_LATCH_WRITER, self.coord.root, 0, json.dumps(runtime_work.POLICY),
                          json.dumps([old]), self.now-self.tick, json.dumps([False]))
        self.assertTrue(json.loads((self.coord.root/'resource-recovery.json').read_bytes())['paused'])
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        # The existing job takes the remaining window as its reason and due; no attempt or failure is added.
        self.assertEqual((self.queue.pending(), self.ledger_due()-self.now), ([], 5))
        self.assertEqual(self.calls('SELECT status,reason,retry_at,attempts,failures FROM global_jobs'),
                         [('deferred_resource', 'resource_recovery_hysteresis', self.now+5, 1, 0)])
        self.assertEqual(len(self.train_calls), 0)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger(), len(self.train_calls), self.queue.pending()), ([(job, 'applied', 2, 0)], 1, []))

    @contextmanager
    def project_dispatch(self, report):
        spawn = Mock()
        step = learning.learning_worker_step
        with patch.object(learning, 'ready', return_value=True), \
                patch.object(learning, 'due_selector_maintenance', return_value={'status': 'none'}), \
                patch.object(runtime, 'resource_report', side_effect=lambda *a, **kw: report()), \
                patch.object(runtime_work, 'Coordinator', return_value=self.coord), \
                patch.object(runtime_work, 'sample', side_effect=report), \
                patch.object(learning, 'learning_worker_step', side_effect=lambda *args: step(*args, spawn=spawn)):
            yield spawn

    def project_once(self):
        return runtime_work.drain(self.queue, execute=wiring.dispatch, wall=lambda: self.now,
                                  clock=lambda: self.tick, sleep=self.advance, max_runs=1, max_seconds=1)['runs']

    def queue_project(self):
        cfg = settings.find_project_config(str(self.project))['config']
        with patch.object(runtime, 'request', side_effect=lambda kind, target: {'status': self.queue.offer(kind, target)}):
            self.assertEqual(shared_run.launch(cfg, self.project)['status'], 'queued')
        project, = self.queue.pending()
        return project

    def full_starts(self):
        request = shared_dispatch._full_worker_request(self.root)
        return shared_dispatch._full_worker_state(self.root, request['nonce'])['starts']

    def test_scoped_project_preflight_uses_enrolled_load_limit(self):
        self.queue_project()
        load = .9
        with self.project_dispatch(lambda: {**READY, 'load_per_cpu': load, 'observed_at_mono': self.tick}) as spawn:
            self.assertEqual(self.project_once(), 1)
            pending, = self.queue.pending()
            self.assertEqual((pending['status'], pending['due']-self.now, pending['attempts']), ('pending', 60, 0))
            self.assertEqual(self.full_starts(), 0)
            spawn.assert_not_called()
            self.assertEqual(self.offer(), 'queued')
            self.assertEqual(self.dispatch()['runs'], 1)
            self.assertEqual((len(self.train_calls), self.queue.pending()), (1, [pending]))
            self.advance(pending['due']-self.now)
            load = .8
            self.assertEqual(self.project_once(), 1)
            spawn.assert_called_once()
            self.assertEqual(self.full_starts(), 1)

    def test_project_cpu_boundary_throttles_its_wake_without_cross_policy_latch(self):
        self.queue_project()
        load = .85
        latch = self.coord.root/'resource-recovery.json'
        with self.project_dispatch(lambda: {**READY, 'load_per_cpu': load, 'observed_at_mono': self.tick}) as spawn:
            self.assertEqual(self.project_once(), 1)
            pending, = self.queue.pending()
            self.assertEqual((pending['reason'], pending['attempts'], pending['due']-self.now), ('cpu_pressure', 0, 60))
            self.assertFalse(latch.exists())
            self.assertTrue(self.coord.check(runtime_work.POLICY, {**READY, 'load_per_cpu': load,
                                                                   'observed_at_mono': self.tick})['ready'])
            load = .79
            self.assertEqual(self.project_once(), 0)
            spawn.assert_not_called()
            self.assertEqual(self.queue.pending(), [pending])
            self.advance(pending['due']-self.now)
            self.assertEqual(self.project_once(), 1)
            spawn.assert_called_once()
            self.assertFalse(latch.exists())

    def test_learning_wiring_propagates_preflight_retry_without_ack(self):
        row = self.queue_project()
        for attempts in range(1, 288):
            self.assertEqual(runtime_work.drain(self.queue, execute=lambda _: False,
                ready=lambda: True, wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)['runs'], 1)
            waiting, = self.queue.pending()
            self.assertEqual(waiting['attempts'], attempts)
            self.advance(waiting['due']-self.now)
        with self.project_dispatch(lambda: {**READY, 'observed_at_mono': self.tick}) as spawn:
            with patch.object(runtime, 'resource_report', side_effect=ResourceDeferred('learning_deferred_inference')):
                self.assertEqual(self.project_once(), 1)
            pending, = self.queue.pending()
            self.assertEqual((pending['revision'], pending['attempts'], pending['reason'], pending['status']),
                             (row['revision'], 287, 'learning_deferred_inference', 'pending'))
            self.assertEqual(self.full_starts(), 0)
            spawn.assert_not_called()
            self.advance(pending['due']-self.now)
            self.assertEqual(self.project_once(), 1)
            spawn.assert_called_once()
            self.assertEqual(self.full_starts(), 1)
