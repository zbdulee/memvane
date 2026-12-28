"""The index admission and optimizer use the real lease, demand and cursor writers."""
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Event
import time
from unittest.mock import patch

from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import training_cursor
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from memvane.learning.tests.integration.test_global_selector import READY
from memvane.runtime import api as runtime, runtime_work
from tests.support.case import FixtureCase, scaled
from tests.support.released_writer import ROOT, ReleasedWriter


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
            if boundary == 'hard_before_commit':
                raise ResourceDeferred('trainer_running_critical_memory_pressure',
                                       {'reason': 'critical_memory_pressure', 'emergency': True})
            complete = ('final_cursor', 'final_artifact', 'completed_receipt')
            if boundary in ('before_yield', 'after_yield', 'hard_yield', 'second_head', *complete):
                self.commit(cursor, 0)
                if boundary == 'before_yield':
                    raise OwnerStopped()
                if boundary in complete:
                    self.commit(cursor, 1)
                    if boundary == 'final_artifact':
                        with patch.object(cursor_writer, 'record_completion', side_effect=stop):
                            cursor_writer.recover_completed(request)
                    if boundary == 'completed_receipt':
                        assert cursor_writer.recover_completed(request)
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
        assert boundary not in ('after_yield', 'hard_yield', 'hard_before_commit')
    except ResourceDeferred as exc:
        assert boundary in ('after_yield', 'hard_yield', 'hard_before_commit')
        expected = 'deferred_priority' if boundary == 'after_yield' else 'deferred_recovery'
        for _ in range(data.get('repeat', 1)):
            result = writer._record_train_error(root, data['job_id'], exc, now)
            assert result['jobStatus'] == expected, result
    else:
        raise AssertionError('the interrupted trainer returned a result')
    return computed


class GlobalOptimizerBoundary(FixtureCase):
    def _groups(self, group_count, *, inject, stage='group'):
        self.calls = []
        self.credit = []
        self.index_results = []
        self.policy = {'minAvailableMib': 768, 'maxRssMib': 4096, 'maxLoadPerCpu': 1}
        coord = runtime.coordinator()
        report = {**READY, 'observed_at_mono': coord.clock()}
        folder = Path(tempfile.mkdtemp(prefix='optimizer-', dir=self.tmp))
        request = {'artifact_path': str(folder / 'candidate.artifact')}
        control = {'schema': 1, 'root': str(coord.root), 'policy': self.policy,
                   'namespace': 'fixture', 'job_id': 'optimizer-fixture'}
        groups = [[group] for group in range(group_count)]

        def update(group, _size):
            self.calls.append(group[0])
            if len(self.calls) == 1 and stage == 'group':
                inject(coord, report)
                guard.poll()
            return 0.1

        def save(path):
            path.write_bytes(b'committed optimizer head')
            path.chmod(0o600)

        with coord.training(self.policy, report) as (lease, _), \
                patch.dict('os.environ', {'QMD_TRAINER_COORD_FD': str(lease)}):
            guard = runtime.training_guard(control, commit_priority=True)
            # Use the admitted fixture report throughout these synthetic groups.
            guard.report = report
            guard.next_probe = float('inf')
            if stage == 'prepare':
                with guard.step():
                    inject(coord, report)
                    guard.poll()
            if stage == 'pairing':
                inject(coord, report)
            guard.poll()
            cursor = training_cursor.UpdateCursor(request, groups)
            self.request = request
            self.coord = coord
            try:
                training_cursor.run_updates(cursor, groups, guard, update, save,
                                            lambda: {'cpu': [1], 'mps': None},
                                            committed_boundary=guard.committed_boundary)
            finally:
                self.committed = cursor.step
        return request

    def _demand(self, coord, report):
        result = coord.index_check(self.policy, report, mode='query')
        self.credit.append(result['memory_admission'].get('reclaimable_learning_mib', 0))
        self.index_results.append(result['ready'])
        self.assertTrue(coord.priority_work())

    def test_index_priority_yields_only_after_committed_group(self):
        for stage in ('prepare', 'pairing', 'group'):
            for available in (8192, 512):
                with self.subTest(stage=stage, available_mib=available):
                    try:
                        with self.assertRaisesRegex(ValueError, 'learning_yield'):
                            self._groups(2, stage=stage, inject=lambda coord, report: self._demand(
                                coord, {**report, 'available_mib': available}))
                        self.assertEqual((self.committed, self.calls, self.credit, self.index_results),
                                         (1, [0], [0], [available == 8192]))
                        self._resume_and_verify_group(advance_advisory=True)
                    finally:
                        (runtime.coordinator().root / 'index-demand.json').unlink(missing_ok=True)

        for kind, running in (('laya-sync', False), ('laya-compile', True)):
            with self.subTest(wake=kind, running=running):
                self._assert_queued_priority_yields(kind, running)

    def _resume_and_verify_group(self, *, advance_advisory=False):
        groups = [[0], [1]]
        report = {**READY, 'observed_at_mono': self.coord.clock()}
        if advance_advisory:
            wall = self.coord.wall()
            self.coord.wall = lambda: wall + 30
        cursor = training_cursor.UpdateCursor(self.request, groups)
        self.assertEqual(cursor.step, 1)
        before = cursor.head().read_bytes()
        control = {'schema': 1, 'root': str(self.coord.root), 'policy': self.policy,
                   'namespace': 'fixture', 'job_id': 'optimizer-fixture'}
        with self.coord.training(self.policy, report) as (lease, _), \
                patch.dict('os.environ', {'QMD_TRAINER_COORD_FD': str(lease)}):
            guard = runtime.training_guard(control, commit_priority=True)
            guard.controller = self.coord
            guard.report = report
            guard.next_probe = float('inf')

            def save(path):
                path.write_bytes(before)
                path.chmod(0o600)

            training_cursor.run_updates(cursor, groups, guard, lambda group, _: self.calls.append(group[0]),
                                        save, lambda: {'cpu': [2], 'mps': None},
                                        committed_boundary=guard.committed_boundary)
        self.assertEqual((self.calls, cursor.step), ([0, 1], 2))
        self.assertTrue(training_cursor.recover_completed(self.request))
        self.assertEqual(Path(self.request['artifact_path']).read_bytes(), before)

    def _assert_queued_priority_yields(self, kind, running):
        queue = runtime.wake_queue(runtime.coordinator().root)
        claimed, release = Event(), Event()
        runs = []

        def execute(row):
            self.assertEqual(row['kind'], kind)
            claimed.set()
            self.assertTrue(release.wait(scaled(20)))
            return True

        def drain():
            return runtime_work.drain(queue, execute=execute, ready=lambda: True, max_runs=1)

        with ThreadPoolExecutor(max_workers=1) as worker:
            def inject(coord, _report):
                self.assertFalse(coord._index_demand_active())
                self.assertEqual(queue.offer(kind, str(self.tmp)), 'queued')
                if running:
                    runs.append(worker.submit(drain))
                    self.assertTrue(claimed.wait(scaled(10)))
                self.assertTrue(coord.priority_work())

            try:
                with self.assertRaisesRegex(ValueError, 'learning_yield'):
                    self._groups(2, inject=inject)
                self.assertEqual((self.committed, self.calls), (1, [0]))
            finally:
                release.set()
            count = runs[0].result(timeout=scaled(10)) if runs else drain()
        self.assertEqual(count['runs'], 1)
        self.assertEqual(queue.pending(), [])
        self._resume_and_verify_group()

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

    def _assert_released_rss_can_overcommit(self):
        control_root = self.tmp / 'released-rss'
        control_root.mkdir(mode=0o700)
        self.v1117.run('''
import sys, time
from pathlib import Path
from memvane.runtime import resource_coordination
Path(resource_coordination.__file__).resolve().relative_to(Path.cwd())
coord = resource_coordination.Coordinator(Path(sys.argv[1]))
policy = {'minAvailableMib': 1024, 'maxRssMib': 4096, 'maxLoadPerCpu': 1}
report = {'ready': True, 'observed_at_mono': time.monotonic(), 'total_mib': 16000,
          'available_mib': 12000, 'load_per_cpu': 0.1, 'swap_used_mib': 0,
          'query_status': {'memory_pressure': 'ok'},
          'memory_pressure': {'level': 'normal', 'system_free_percent': 65}}
low = {**report, 'available_mib': 512}
assert not coord.index_check(policy, low, mode='query')['ready']
with coord.training(policy, report):
    coord.record_training_memory(8192)
    credited = coord.index_check(policy, low, mode='query')
    assert credited['ready'], credited
    assert credited['memory_admission']['reclaimable_learning_mib'] == 8192, credited
assert not coord.index_check(policy, low, mode='query')['ready']
''', control_root)

    def _run_monitored_stop(self, pressure, marker):
        from memvane.diagnostics.api import build_progress_events as events
        from memvane.learning.context_learning import local_cycle

        program = f'''
import json, os, signal, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from memvane.learning.context_learning.training_cursor import UpdateCursor
request = json.loads(Path(sys.argv[-2]).read_text())
assert UpdateCursor(request, [[0]]).step == 0
Path({str(marker)!r}).write_text(str(os.getpgrp()))
while True:
    signal.pause()
'''
        admitted_index = []
        policy = selector.eligible_projects(strict=True)[0]['policy']

        def admit_once():
            if not admitted_index:
                result = self.coord.index_check(policy, {**READY, 'observed_at_mono': self.tick})
                self.assertTrue(result['ready'], result)
                self.assertTrue(self.coord.priority_work())
                admitted_index.append(result['memory_admission'].get('reclaimable_learning_mib', 0))

        def report(**_):
            calm = {**READY, 'observed_at_mono': time.monotonic()}
            if not marker.is_file():
                return calm
            admit_once()
            if pressure == 'reserve':
                return {**calm, 'available_mib': 512}
            if pressure in ('warning', 'critical'):
                return {**calm, 'memory_pressure': {**calm['memory_pressure'], 'level': pressure}}
            return calm

        run, began, samples = subprocess.run, time.monotonic(), []

        def stats(command, *args, **kwargs):
            result = run(command, *args, **kwargs)
            if command[0] == '/bin/ps' and not samples:
                samples.append({'seconds': round(time.monotonic() - began, 3), 'marker': marker.is_file(),
                                'returncode': result.returncode, 'rows': len(result.stdout.splitlines())})
            if pressure == 'rss' and command[0] == '/bin/ps' and marker.is_file():
                pid = marker.read_text()
                if pid:
                    admit_once()
                    rows = [f'{pid} 0.1 1048576' if line.split()[:1] == [pid] else line
                            for line in result.stdout.splitlines()]
                    return subprocess.CompletedProcess(command, result.returncode, '\n'.join(rows), result.stderr)
            return result

        with patch.object(local_cycle.subprocess, 'run', side_effect=stats):
            result = self.cycle(force_check=True, trainer_factory=lambda _: local_cycle.LocalTrainer(
                [sys.executable, '-B', '-c', program], max_seconds=30, max_rss_mib=512,
                pressure_probe=report, require_monitor=True))
        self.stop_evidence = {
            'result': result, 'elapsed': round(time.monotonic() - began, 3), 'marker': marker.is_file(),
            'firstGroupSample': samples[0] if samples else None,
            'trainerEvents': [{key: row.get(key) for key in ('outcome', 'reason', 'ts')}
                              for row in events(self.selector) if row.get('phase') == 'trainer']}
        self.assertEqual(admitted_index, [0], self.stop_evidence)
        return result

    def test_overcommit_credit_and_real_pressure_hard_stop(self):
        from memvane.diagnostics.api import build_progress_events as events

        self._assert_released_rss_can_overcommit()
        for pressure, reason in (('warning', 'trainer_running_running_resource_pressure'),
                                 ('reserve', 'trainer_running_running_resource_pressure'),
                                 ('critical', 'trainer_running_critical_memory_pressure'),
                                 ('rss', 'trainer_memory_budget')):
            with self.subTest(pressure=pressure):
                shutil.rmtree(self.selector)
                self.selector = selector.global_root(create=True)
                result = self._run_monitored_stop(pressure, self.tmp / (pressure + '-child'))
                self.assertEqual((result['status'], result['reason']), ('deferred_resource', reason), self.stop_evidence)
                job = result['cycle_id']
                folder = self.selector / 'cycles' / job / 'resume'
                self.assertTrue((folder / 'group-plan.json').is_file())
                self.assertFalse((folder / 'cursor.json').exists())
                self.assertEqual(self.calls('SELECT reason,failures FROM global_jobs WHERE job_id=?', (job,)),
                                 [(reason, 0)], self.stop_evidence)
                started = [row for row in events(self.selector) if row.get('phase') == 'trainer'
                           and row.get('outcome') == 'started' and row.get('jobId') == job]
                self.assertEqual(len(started), 1)
                trained = len(self.train_calls)
                self.assertEqual(self.dispatch_due(), 1)
                self.assertEqual(len(self.train_calls), trained + 1)
                self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (job,)), [('applied',)])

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
