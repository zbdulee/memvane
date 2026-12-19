"""The index admission and optimizer use the real lease, demand and cursor writers."""
import inspect
import json
from pathlib import Path
import shutil
from unittest.mock import patch

from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import training_cursor
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from memvane.learning.tests.integration.test_global_selector import READY
from memvane.runtime import api as runtime
from tests.support.case import FixtureCase
from tests.support.released_writer import ReleasedWriter


def _write_cursor_boundary(data, boundary):
    # Run the same trainer boundary against the current and released cursor writers.
    from memvane.kernel.resource_deferred import ResourceDeferred
    from memvane.learning.context_learning import global_selector as writer, training_cursor as cursor_writer
    from memvane.runtime.api import coordinator

    class OwnerStopped(BaseException):
        pass

    def stop(*_args):
        raise OwnerStopped()

    groups = [[0], [1]]
    computed = []

    class StopAtBoundary:
        def call(self, _mode, request, _result, **_):
            if boundary == 'before_plan':
                raise OwnerStopped()
            if boundary == 'after_plan':
                with patch.object(cursor_writer, '_sync', side_effect=stop):
                    cursor_writer.UpdateCursor(request, groups)
            cursor = cursor_writer.UpdateCursor(request, groups)
            if boundary in ('before_yield', 'after_yield', 'hard_yield', 'second_head', 'final_cursor'):
                self.commit(cursor, 0)
                if boundary == 'before_yield':
                    raise OwnerStopped()
                if boundary == 'final_cursor':
                    self.commit(cursor, 1)
                    raise OwnerStopped()
                if boundary == 'after_yield':
                    raise ResourceDeferred('trainer_failed:learning_yield', {'reason': 'learning_yield'})
                if boundary == 'hard_yield':
                    raise ResourceDeferred('trainer_running_critical_memory_pressure',
                                           {'reason': 'critical_memory_pressure', 'emergency': True})
                with patch.object(cursor_writer, '_atomic_json', side_effect=stop):
                    self.commit(cursor, 1)
            if boundary == 'head_pending':
                self.commit(cursor, 0, stop_after_write=True)
            if boundary == 'head_replaced':
                with patch.object(cursor_writer, '_atomic_json', side_effect=stop):
                    self.commit(cursor, 0)
            raise AssertionError('the owner reached the end of the injected slice')

        def commit(self, cursor, group, *, stop_after_write=False):
            computed.append(group)

            def save(path):
                path.write_bytes(('head-%d' % group + data.get('head_tag', '')).encode('ascii'))
                path.chmod(0o600)
                if stop_after_write:
                    raise OwnerStopped()

            cursor.commit(group + 1, save, {'cpu': [group + 1], 'mps': None})

    root = Path(data['root'])
    folder = root / 'cycles' / data['job_id']
    folder.mkdir(mode=0o700, parents=True)
    now = data['now']
    assert writer.apply_mod.write_schedule(root, next_check=now)['nextCheckAtEpoch'] == now
    for _ in range(data.get('starts', 1)):
        writer._ensure_job_rows(root, data['job_id'], data['family'], data['refs'], data['evidence'], data['view'], now)
    try:
        writer._train_artifact(root, folder, folder / 'candidate.artifact', data['job_id'], data['policy'],
                               data['batch'], data['refs'], data['evidence'], lambda _: StopAtBoundary(),
                               coordinator(data['coord']), None, now, live_clock=False)
    except OwnerStopped:
        assert boundary not in ('after_yield', 'hard_yield')
    except ResourceDeferred as exc:
        assert boundary in ('after_yield', 'hard_yield')
        expected = 'deferred_priority' if boundary == 'after_yield' else 'deferred_recovery'
        for _ in range(data.get('repeat', 1)):
            result = writer._record_train_error(root, data['job_id'], exc, now)
            assert result['jobStatus'] == expected, result
    else:
        raise AssertionError('the interrupted trainer returned a result')
    return computed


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


class CursorOwnerRecovery(GlobalWakeFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.v1117 = ReleasedWriter(cls, '037b2200')

    def _writer_data(self, anchor, batch, *, root=None):
        refs, evidence, job_id, _ = selector._batch_metadata(anchor, batch)
        return dict(root=str(root or self.selector), job_id=job_id, now=self.now, family=anchor['family'],
                    evidence=evidence, view=anchor['view'], policy=anchor['policy'], batch=batch,
                    refs=refs, coord=str(self.coord.root))

    def _seed(self, version, data, boundary):
        if version == 'current':
            return _write_cursor_boundary(data, boundary)
        marker = self.tmp / 'first-slice.json'
        program = '''
import json, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning.context_learning import training_cursor
Path(training_cursor.__file__).resolve().relative_to(Path.cwd())
'''
        program += inspect.getsource(_write_cursor_boundary)
        program += '''
data, boundary, marker = sys.argv[1:]
Path(marker).write_text(json.dumps(_write_cursor_boundary(json.loads(data), boundary)))
'''
        self.v1117.run(program, json.dumps(data), boundary, marker)
        return json.loads(marker.read_text())

    def _retry(self, version, boundary, first_committed, computed):
        shutil.rmtree(self.selector)
        self.selector = selector.global_root(create=True)
        anchor, = selector.eligible_projects()
        batch = selector.collect_gold_cases([anchor])
        data = self._writer_data(anchor, batch)
        job_id, evidence = data['job_id'], data['evidence']
        self.assertEqual(self._seed(version, data, boundary), computed)
        launches = []
        after = []
        fixture = self

        class FinishSlice:
            def call(self, _mode, request, _result, **_):
                launches.append(request['manifest_sha256'])
                cursor = training_cursor.UpdateCursor(request, [[0], [1]])
                fixture.assertEqual(cursor.step, int(first_committed))
                if first_committed:
                    fixture.assertEqual(cursor.saved['rng'], {'cpu': [1], 'mps': None})
                    fixture.assertEqual(cursor.head().read_bytes(), b'head-0')
                for group in range(cursor.step, 2):
                    after.append(group)

                    def save(path):
                        path.write_bytes(b'final-head')
                        path.chmod(0o600)

                    cursor.commit(group + 1, save, {'cpu': [group + 1], 'mps': None})
                fixture.assertTrue(training_cursor.recover_completed(request))
                return {'schema_version': 1, 'status': 'trained'}, {}

        self.assertEqual(self.dispatch_due(trainer_factory=lambda _: FinishSlice()), 1)
        self.assertEqual((launches, after), ([evidence], [1] if first_committed else [0, 1]))
        self.assertEqual(self.calls('SELECT job_id,status FROM global_jobs'), [(job_id, 'applied')])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption WHERE job_id=?', (job_id,)), [(1,)])
        journal = apply.read_journal(self.selector)
        self.assertEqual((journal['phase'], journal['new_pointer']), ('activated', apply.read_pointer(self.selector)))

    def test_uncommitted_group_resumes_without_a_replacement(self):
        for version in ('current', 'v1.1.17'):
            for boundary in ('before_plan', 'after_plan', 'head_pending', 'head_replaced'):
                with self.subTest(writer=version, boundary=boundary):
                    self._retry(version, boundary, False, [0] if boundary.startswith('head_') else [])

    def test_first_commit_is_authority_across_yield_write_boundaries(self):
        for version in ('current', 'v1.1.17'):
            for boundary in ('before_yield', 'after_yield', 'second_head'):
                with self.subTest(writer=version, boundary=boundary):
                    self._retry(version, boundary, True, [0, 1] if boundary == 'second_head' else [0])

    def test_incomplete_or_mismatched_cursor_has_finite_resolution(self):
        for version in ('current', 'v1.1.17'):
            with self.subTest(writer=version, evidence='pending head only'):
                self._retry(version, 'head_pending', False, [0])
        self.add_gold()
        anchor, = selector.eligible_projects()
        batch = selector.collect_gold_cases([anchor])
        self.assertEqual(len(batch), 2)
        for version in ('current', 'v1.1.17'):
            foreign = self.tmp / ('foreign-' + version)
            foreign.mkdir(mode=0o700)
            alternate = self._writer_data(anchor, batch[:1], root=foreign)
            self.assertEqual(self._seed(version, {**alternate, 'head_tag': '-foreign'}, 'before_yield'), [0])
            source = foreign / 'cycles' / alternate['job_id'] / 'resume'
            for name in ('group-plan.json', 'head-1.artifact', 'cursor.json'):
                with self.subTest(writer=version, foreign_evidence=name):
                    self._assert_invalid_cursor_blocks(version, anchor, batch, source / name)
            for completed in (False, True):
                with self.subTest(writer=version, at_cap=True, completed=completed):
                    self._assert_capped_cursor_does_not_launch(version, anchor, batch, completed)

    def _assert_invalid_cursor_blocks(self, version, anchor, batch, foreign_file):
        shutil.rmtree(self.selector)
        self.selector = selector.global_root(create=True)
        data = self._writer_data(anchor, batch)
        self.assertEqual(self._seed(version, data, 'before_yield'), [0])
        job_id = data['job_id']
        resume = self.selector / 'cycles' / job_id / 'resume'
        shutil.copyfile(foreign_file, resume / foreign_file.name)
        launches = []

        class RefuseForeignCursor:
            def call(self, _mode, request, _result, **_):
                launches.append(request['manifest_sha256'])
                training_cursor.UpdateCursor(request, [[0], [1]])
                raise AssertionError('foreign cursor was accepted')

        trainer = lambda _: RefuseForeignCursor()
        with patch.object(rules, 'ATTEMPT_LIMIT', 6):
            for _ in range(5):
                # The interrupted initial start owns one attempt already.
                self.assertEqual(self.dispatch_due(trainer_factory=trainer), 1)
            self.assertEqual(self.calls('SELECT job_id,status,reason,attempts FROM global_jobs'),
                             [(job_id, 'blocked', rules.ATTEMPTS_EXHAUSTED, 6)])
            self.advance(2 * rules.REARM_SECONDS)
            self.assertFalse(self.timer_pass())
            self.assertEqual(self.offer(), 'queued')
            self.assertEqual(self.dispatch(trainer_factory=trainer)['runs'], 1)
        self.assertEqual(launches, [data['evidence']] * 5)
        self.assertIsNone(apply.read_pointer(self.selector))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(0,)])
        self.assertEqual(self.queue.pending(), [])

    def _assert_capped_cursor_does_not_launch(self, version, anchor, batch, completed):
        shutil.rmtree(self.selector)
        self.selector = selector.global_root(create=True)
        data = self._writer_data(anchor, batch)
        boundary = 'final_cursor' if completed else 'before_yield'
        self.assertEqual(self._seed(version, {**data, 'starts': 6}, boundary), [0, 1] if completed else [0])
        job_id = data['job_id']
        with patch.object(rules, 'ATTEMPT_LIMIT', 6):
            self.assertEqual(self.dispatch_due(trainer_factory=lambda _: self.fail('seventh start')), 1)
        status = 'applied' if completed else 'blocked'
        self.assertEqual(self.calls('SELECT job_id,status,attempts FROM global_jobs'), [(job_id, status, 6)])
        pointer = apply.read_pointer(self.selector)
        if completed:
            self.assertEqual(pointer['cycle_id'], job_id)
            journal = apply.read_journal(self.selector)
            self.assertEqual((journal['phase'], journal['new_pointer']), ('activated', pointer))
        else:
            self.assertIsNone(pointer)
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(len(batch) if completed else 0,)])
