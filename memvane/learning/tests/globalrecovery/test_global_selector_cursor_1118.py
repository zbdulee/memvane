"""Global completion after interruption, with the product cursor and ledger writers."""
import fcntl
import os
from pathlib import Path
from unittest.mock import patch

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.context_learning import global_selector as selector

from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import training_cursor
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.learning.tests.integration.test_global_selector import READY, _RecordingTrainer
from memvane.runtime import api as runtime


def _save_head(path):
    path.write_bytes(b'global fixture head')
    path.chmod(0o600)


class GlobalCursorRecovery(GlobalWakeFixture):
    def test_index_demand_signals_held_trainer_without_reservation(self):
        report = {**READY, 'observed_at_mono': self.tick}
        policy = selector.eligible_projects()[0]['policy']
        reservation = self.coord.root / 'learning-reservation.json'
        advisory = self.coord.root / 'index-demand.json'

        lease = runtime.coordination_lock(self.coord.root / 'trainer.lock')
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.coord.record_training_memory(1024)
        finally:
            os.close(lease)  # Leave the released lease's reservation, as an interrupted owner would.
        self.assertTrue(reservation.is_file())

        fixture = self

        class CheckBeforeFirstSample(_RecordingTrainer):
            def call(self, mode, request, result_path, *, cwd):
                fixture.assertTrue(self.commit_priority)
                fixture.assertFalse(reservation.exists())
                indexed = fixture.coord.index_check(policy, report, mode='query')
                fixture.assertTrue(indexed['ready'], indexed)
                fixture.assertEqual(indexed['memory_admission'].get('reclaimable_learning_mib', 0), 0)
                fixture.assertTrue(advisory.is_file())
                return super().call(mode, request, result_path, cwd=cwd)

        with patch.object(self.coord, '_signal_index_demand', wraps=self.coord._signal_index_demand) as signal:
            self.assertEqual(self.cycle(trainer_factory=lambda _: CheckBeforeFirstSample(self.train_calls))['status'],
                             'applied')
            self.assertFalse(reservation.exists())
            self.assertTrue(self.coord.index_check(policy, report, mode='query')['ready'])
        signal.assert_called_once()
        self.assertEqual((len(self.train_calls), self.calls('SELECT count(*) FROM global_consumption')), (1, [(1,)]))

    def test_completed_cursor_and_receipt_boundaries_do_not_retrain(self):
        launches = []
        class StopAfterFinalCursor:
            def call(self, _mode, request, _result, **_):
                launches.append(request)
                cursor = training_cursor.UpdateCursor(request, [['one group']])
                cursor.commit(1, _save_head, {'cpu': [1], 'mps': None})
                raise Interrupted()

        with self.assertRaises(Interrupted):
            self.cycle(trainer_factory=lambda _: StopAfterFinalCursor())
        job, = self.ledger()
        self.assertEqual((job[1], len(launches)), ('queued', 1))
        artifact = Path(launches[0]['artifact_path'])
        self.assertFalse(artifact.exists())
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self.train_calls, [])
        self.assertEqual(self.ledger()[0][1], 'applied')
        saved = training_cursor.completion(launches[0])
        journal = apply.read_journal(self.selector)
        self.assertEqual(saved['artifact_sha256'], journal['new_pointer']['artifact_sha256'])
        self.assertEqual(journal['new_pointer'], apply.read_pointer(self.selector))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption WHERE job_id=?', (job[0],)), [(1,)])

    def test_each_apply_boundary_recovers_without_trainer(self):
        boundaries = ('trained', 'intent', 'service_prepared', 'prepared', 'pointer_written',
                      'pointer_committed', 'service_activated', 'activated')
        for index, boundary in enumerate(boundaries):
            with self.subTest(boundary=boundary):
                if index:
                    self.add_gold()
                with self.assertRaises(Interrupted):
                    self.cycle(force_check=True, fault=self._stop_at(boundary))
                self.assertEqual(len(self.train_calls), index + 1)
                self.cycle(force_check=True)
                self.assertEqual(len(self.train_calls), index + 1)
                journal = apply.read_journal(self.selector)
                self.assertEqual((journal['phase'], journal['new_pointer']),
                                 ('activated', apply.read_pointer(self.selector)))
                self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(index + 1,)])
                self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(index + 1,)])

    def test_activation_then_consumption_and_ack_are_idempotent(self):
        with self.assertRaises(Interrupted):
            self.cycle(fault=self._stop_at('activated'))
        journal = apply.read_journal(self.selector)
        self.assertEqual(journal['phase'], 'activated')
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(0,)])
        for _ in range(2):
            self.assertEqual(self.offer(), 'queued')
            self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(1,)])
        self.assertEqual(apply.read_pointer(self.selector), journal['new_pointer'])

    def test_same_second_same_artifact_distinguishes_jobs_by_evidence(self):
        launches = []
        class SameHead:
            def call(self, _mode, request, _result, **_):
                launches.append(request['manifest_sha256'])
                _save_head(Path(request['artifact_path']))
                return {'schema_version': 1, 'status': 'trained'}, {}

        kwargs = {'force_check': True, 'trainer_factory': lambda _: SameHead()}
        self.assertEqual(self.cycle(**kwargs)['status'], 'applied')
        first = apply.read_pointer(self.selector)
        self.add_gold()
        self.assertEqual(self.cycle(**kwargs)['status'], 'applied')
        second = apply.read_pointer(self.selector)
        self.assertEqual(self.cycle(**kwargs)['status'], 'no_new_gold')
        self.assertEqual(len(set(launches)), 2)
        self.assertEqual(first['artifact_sha256'], second['artifact_sha256'])
        self.assertNotEqual(first['cycle_id'], second['cycle_id'])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])


    def test_open_work_settlement_preserves_inventory_retry(self):
        with self.assertRaises(Interrupted):
            self.cycle(fault=self._stop_at('pointer_written'))
        self.add_gold()
        with patch.object(selector, 'eligible_projects', side_effect=ResourceDeferred('global_inventory_unverified')):
            before = apply.read_schedule(self.selector)
            self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
            saved = apply.read_schedule(self.selector)
            self.assertTrue(saved['reconcilePending'])
            self.assertEqual((saved['nextCheckAtEpoch'], saved['inputDigest']),
                             (before['nextCheckAtEpoch'], before['inputDigest']))
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), 2)
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(2,)])


    def test_fresh_gold_does_not_replace_a_committed_yielded_job(self):
        requests = []
        updates = []

        class SplitTrainer:
            def call(self, _mode, request, _result, **_):
                job = Path(request['artifact_path']).parent.name
                requests.append(job)
                cursor = training_cursor.UpdateCursor(request, [[0], [1]])
                for index in range(cursor.step, 2):
                    updates.append((job, index))
                    cursor.commit(index + 1, _save_head, {'cpu': [index + 1], 'mps': None})
                    if len(requests) == 1:
                        raise ResourceDeferred('trainer_failed:learning_yield', {'reason': 'learning_yield'})
                training_cursor.recover_completed(request)
                return {'schema_version': 1, 'status': 'trained'}, {}

        def trainer(_):
            return SplitTrainer()
        first = self.cycle(trainer_factory=trainer)
        old_job = first['cycle_id']
        self.assertEqual(first['jobStatus'], 'deferred_priority')
        self.assertEqual(updates, [(old_job, 0)])
        self.add_gold()
        self.assertEqual(self.dispatch_due(trainer_factory=trainer), 1)
        self.assertEqual(requests, [old_job, old_job])
        self.assertEqual(updates, [(old_job, 0), (old_job, 1)])
        self.assertEqual(apply.read_pointer(self.selector)['cycle_id'], old_job)
        self.assertEqual(self.dispatch_due(trainer_factory=trainer), 1)
        self.assertEqual(len(requests), 3)
        self.assertNotEqual(requests[-1], old_job)
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='superseded'"), [(0,)])
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(2,)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])

    def test_uncommitted_or_ineligible_job_can_be_superseded(self):
        class StopBeforeCommit:
            def call(self, _mode, request, _result, **_):
                training_cursor.UpdateCursor(request, [[0]])
                raise ResourceDeferred('trainer_running_critical_memory_pressure', {'emergency': True})

        stopped = self.cycle(trainer_factory=lambda _: StopBeforeCommit())
        former = stopped['cycle_id']
        self.assertFalse((self.selector / 'cycles' / former / 'resume/cursor.json').exists())
        self.add_gold()
        self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (former,)), [('superseded',)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])


class ReleasedSelectorRecovery(GlobalWakeFixture):
    @classmethod
    def setUpClass(cls):
        from tests.support.released_writer import ReleasedWriter
        super().setUpClass()
        cls.released = ReleasedWriter(cls, '037b2200')

    def test_v1117_open_jobs_without_cursor_follow_batch_selection(self):
        job = self.release_job(self.now, None)
        self.assertFalse((self.selector / 'cycles' / job / 'resume').exists())
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.ledger()[0][1], 'applied')
        self.assertEqual(apply.read_pointer(self.selector)['cycle_id'], job)
