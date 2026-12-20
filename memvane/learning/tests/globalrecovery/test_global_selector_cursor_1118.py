"""Global completion after interruption, with the product cursor and ledger writers."""
from contextlib import ExitStack, contextmanager
import fcntl
import inspect
import json
import os
import pathlib
from pathlib import Path
import shutil
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

from memvane.diagnostics.event_log import read as read_events
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.context_learning import global_selector as selector

from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import local_cycle
from memvane.learning.context_learning import training_cursor
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.learning.tests.integration.test_global_selector import READY, _RecordingTrainer
from memvane.learning.tests.scenario.test_selector_optimizer_boundary_1118 import _write_cursor_boundary
from memvane.runtime import api as runtime, runtime_work
from tests.support.released_writer import ROOT


def _save_head(path):
    path.write_bytes(b'global fixture head')
    path.chmod(0o600)


@contextmanager
def _renumber_devices():
    from memvane.learning.context_learning import project_scope

    class RebootedStat:
        def __init__(self, info):
            self.info = info

        def __getattr__(self, key):
            return getattr(self.info, key)

        @property
        def st_dev(self):
            return self.info.st_dev + 7919

    with ExitStack() as booted:
        accessors = (os, getattr(pathlib, '_NormalAccessor', None))
        for target, names in zip(accessors, (('stat', 'lstat', 'fstat'), ('stat', 'lstat'))):
            if target is None:
                continue
            for name in names:
                original = getattr(target, name)
                booted.enter_context(patch.object(target, name, side_effect=(
                    lambda *a, _original=original, **k: RebootedStat(_original(*a, **k)))))
        booted.enter_context(patch.dict(project_scope._MODEL_CACHE, clear=True))
        booted.enter_context(patch.object(runtime_work, 'BACKGROUND_BUNDLE', runtime.background_bundle()))
        yield


def _interrupt_start(root, job_id, family, refs, evidence, view, now, boundary):
    # The released subprocess calls the same fault injection around its own writers.
    from contextlib import contextmanager
    import sqlite3
    from memvane.learning.context_learning import global_selector as writer

    assert writer.apply_mod.write_schedule(root, next_check=now)['nextCheckAtEpoch'] == now
    transaction = writer._db

    @contextmanager
    def abort_cycle_insert(*args, **kwargs):
        with transaction(*args, **kwargs) as db:
            def authorize(operation, table, *_):
                if operation == sqlite3.SQLITE_INSERT and table == 'global_cycles':
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(authorize)
            yield db

    class OwnerStopped(BaseException):
        pass

    try:
        if boundary == 'before':
            raise OwnerStopped()
        if boundary == 'during':
            with patch.object(writer, '_db', abort_cycle_insert):
                writer._ensure_job_rows(root, job_id, family, refs, evidence, view, now)
            raise AssertionError('the job and cycle transaction was not interrupted')
        writer._ensure_job_rows(root, job_id, family, refs, evidence, view, now)
        raise OwnerStopped()
    except sqlite3.DatabaseError as exc:
        assert boundary == 'during' and str(exc) == 'not authorized', exc
    except OwnerStopped:
        pass


class GlobalCursorRecovery(GlobalWakeFixture):
    def test_training_attempt_events_follow_spawn_and_committed_first_group(self):
        program = 'import sys\nsys.path.insert(0, %r)\n' % str(ROOT)
        program += '''
from contextlib import nullcontext
from pathlib import Path
from memvane.learning.context_learning.adapter import _safe_error, _write_json
from memvane.learning.context_learning.dataset import read_private_json
from memvane.learning.context_learning.global_selector_diagnostics import clock_ns, first_commit_observer
from memvane.learning.context_learning import training_cursor
mode, request_path, receipt = sys.argv[1:]
assert mode == 'train'
request = read_private_json(Path(request_path))
assert 'attemptId' not in request and 'attemptId' not in request['learning_control']
preparation = clock_ns()
groups = [[0], [1]]
cursor = training_cursor.UpdateCursor(request, groups)

class Guard:
    def step(self):
        return nullcontext({'microbatch_size': 2})

def save_head(path):
    path.write_bytes(b'fixture head')
    path.chmod(0o600)

try:
    training_cursor.run_updates(cursor, groups, Guard(), lambda *_: 0, save_head,
                                lambda: {'cpu': [1], 'mps': None}, per_run=1,
                                first_commit=first_commit_observer(request, preparation))
except ValueError as error:
    _write_json(receipt, {'schema_version': 1, 'error_code': _safe_error(error)})
    raise SystemExit(1)
assert training_cursor.recover_completed(request)
_write_json(receipt, {'schema_version': 1, 'status': 'trained'})
'''
        argv = [sys.executable, '-B', '-c', program]

        def trainer(_):
            return local_cycle.LocalTrainer(argv, max_seconds=20, max_rss_mib=4096,
                                            pressure_probe=lambda: {**READY, 'observed_at_mono': time.monotonic()})

        def events(phase):
            return [row for row in read_events(self.selector)
                    if row.get('event') == 'learning.global_selector' and row.get('phase') == phase]

        popen = local_cycle.subprocess.Popen

        def refuse_launch(command, *args, **kwargs):
            if command[:len(argv)] == argv:
                raise FileNotFoundError(2, 'fixture launcher failure')
            return popen(command, *args, **kwargs)

        with patch.object(local_cycle.subprocess, 'Popen', side_effect=refuse_launch):
            failed = self.cycle(trainer_factory=trainer)
        self.assertEqual((failed['status'], failed['reason']), ('failed', 'trainer_os_error:ENOENT'))
        self.assertEqual(events('trainer'), [])
        self.assertEqual(self.dispatch_due(trainer_factory=trainer), 1)
        self.assertEqual(self.dispatch_due(trainer_factory=trainer), 1)
        job_id = failed['cycle_id']
        starts = [row['attemptId'] for row in events('trainer') if row['outcome'] == 'started']
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(set(starts)), 2)
        terminal = [(row['jobId'], row['attemptId'], row['outcome'], row['nextGroup'])
                    for row in events('trainer') if row['outcome'] != 'started']
        self.assertEqual(terminal, [(job_id, starts[0], 'deferred', 1), (job_id, starts[1], 'trained', 2)])
        first, = events('first_group')
        self.assertEqual((first['jobId'], first['attemptId'], first['nextGroup']), (job_id, starts[0], 1))
        self.assertTrue({'prepareMs', 'firstGroupMs', 'admissionToFirstCommitMs'} <= first.keys())
        self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (job_id,)), [('applied',)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption WHERE job_id=?', (job_id,)), [(1,)])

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

    def _fresh_ledger(self):
        shutil.rmtree(self.selector)
        self.selector = selector.global_root(create=True)
        self.train_calls.clear()

    def _seed_cursor(self, version, boundary, *, repeat=1):
        anchor, = selector.eligible_projects()
        batch = selector.collect_gold_cases([anchor])
        refs, evidence, job_id, _ = selector._batch_metadata(anchor, batch)
        data = dict(root=str(self.selector), job_id=job_id, now=self.now, family=anchor['family'],
                    evidence=evidence, view=anchor['view'], policy=anchor['policy'], batch=batch, refs=refs,
                    coord=str(self.coord.root), repeat=repeat)
        if version == 'current':
            self.assertEqual(_write_cursor_boundary(data, boundary), [0])
        else:
            program = '''
import json, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning.context_learning import training_cursor
Path(training_cursor.__file__).resolve().relative_to(Path.cwd())
'''
            program += inspect.getsource(_write_cursor_boundary)
            program += '''
assert _write_cursor_boundary(json.loads(sys.argv[1]), sys.argv[2]) == [0]
'''
            self.released.run(program, json.dumps(data), boundary)
        return job_id

    def _resume_second_group(self, seen):
        fixture = self

        class RemainingGroup:
            def call(self, _mode, request, _result, **_):
                cursor = training_cursor.UpdateCursor(request, [[0], [1]])
                seen.append((Path(request['artifact_path']).parent.name, cursor.step))
                fixture.assertEqual(cursor.step, 1)
                cursor.commit(2, _save_head, {'cpu': [2], 'mps': None})
                fixture.assertTrue(training_cursor.recover_completed(request))
                return {'schema_version': 1, 'status': 'trained'}, {}

        return RemainingGroup()

    def _dispatch_after_reboot(self, trainer_factory):
        path = self.queue.root / 'runtime-worker.lock'
        self.assertEqual(self.offer(), 'queued')
        before = self.queue.pending()
        fd = runtime.coordination_lock(path)
        try:
            info = os.fstat(fd)
            with patch.object(runtime_work, 'WakeQueue', return_value=self.queue), \
                    patch.object(os, 'fstat', return_value=SimpleNamespace(
                        st_dev=info.st_dev + 1, st_ino=info.st_ino)):
                with self.assertRaisesRegex(ValueError, 'runtime_lease_changed'):
                    runtime_work.main(['worker', str(fd)], execute=lambda _: self.fail('mismatched lease dispatched'))
        finally:
            os.close(fd)
        self.assertEqual(self.queue.pending(), before)
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(0,)])

        def drain(queue, lease, *, execute, **_callbacks):
            return runtime_work.drain(queue, execute=execute, lease_fd=lease, ready=lambda: True,
                                      wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)

        with _renumber_devices(), patch.object(runtime_work, 'WakeQueue', return_value=self.queue), \
                patch.object(runtime_work, '_drain_and_rewake', side_effect=drain), \
                patch.object(selector, 'run_cycle', side_effect=lambda **kw: self.cycle(
                    trainer_factory=trainer_factory, **kw)):
            fd = runtime.coordination_lock(path)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertNotEqual(os.fstat(fd).st_dev, info.st_dev)
            self.assertEqual(runtime_work.main(['worker', str(fd)], execute=selector.run_wake), 0)
        self.assertEqual(self.queue.pending(), [])

    def test_reboot_preserves_cursor_and_apply_recovery(self):
        for version in ('current', 'v1.1.17'):
            for journal in (False, True):
                with self.subTest(writer=version, completed_journal=journal):
                    self._fresh_ledger()
                    if not journal:
                        job = self._seed_cursor(version, 'after_yield')
                        self.advance(max(0., self.ledger_due() - self.now))
                    elif version == 'v1.1.17':
                        job = self.release_receipt(activate=True, boundary='activated')
                    else:
                        with self.assertRaises(Interrupted):
                            self.cycle(force_check=True, fault=self._stop_at('activated'))
                        job = apply.read_journal(self.selector)['cycle_id']
                    self.assertEqual(apply.read_journal(self.selector) is not None, journal)
                    seen = []
                    self._dispatch_after_reboot(lambda _: self._resume_second_group(seen))
                    self.assertEqual(seen, [] if journal else [(job, 1)])
                    self.assertEqual(self.calls('SELECT job_id,status FROM global_jobs'), [(job, 'applied')])
                    self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
                    self.assertEqual(apply.read_journal(self.selector)['new_pointer'], apply.read_pointer(self.selector))

    def _write_rollback_boundary(self, boundary, incumbent):
        if boundary == 'legacy_rollback':
            return self.release_receipt(activate=True, boundary=boundary)
        failed = self.verifier(fail_activate='fixture_activation_refused')
        for _ in range(apply.FAILURE_LIMIT - 1):
            result = self.cycle(force_check=True, load_verifier=failed)
            self.assertEqual(result['status'], 'apply_deferred')
        job = result['cycle_id']
        write = apply.put_private

        def interrupt(path, value):
            marker = path.name == rules.APPLY_JOURNAL and value.get('phase') == 'rolling_back'
            if marker and boundary == 'before_intent':
                raise Interrupted()
            write(path, value)
            restored = path.name == rules.POINTER_NAME and value == incumbent
            if (marker and boundary == 'after_intent') or (restored and boundary == 'after_restore'):
                raise Interrupted()

        with patch.object(apply, 'put_private', side_effect=interrupt):
            with self.assertRaises(Interrupted):
                self.cycle(force_check=True, load_verifier=failed)
        return job

    def _assert_rollback_recovery(self, boundary):
        self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
        incumbent = apply.read_pointer(self.selector)
        self.add_gold()
        job = self._write_rollback_boundary(boundary, incumbent)
        row = apply.read_journal(self.selector)
        self.assertEqual(row['cycle_id'], job)
        self.assertEqual(row['phase'], 'pointer_committed' if boundary in ('legacy_rollback', 'before_intent')
                         else 'rolling_back')
        failures = apply.FAILURE_LIMIT - int(boundary == 'legacy_rollback')
        self.assertEqual(row['failures'], failures)
        self.assertEqual(apply.readable(self.selector), incumbent)
        before = len(self.train_calls), len(self.verify_calls), self.calls('SELECT count(*) FROM global_consumption')
        writes = []
        write = apply.put_private

        def observe(path, value):
            if path.name == rules.POINTER_NAME:
                writes.append(value)
            return write(path, value)

        with patch.object(apply, 'put_private', side_effect=observe):
            self.assertEqual(self.cycle(force_check=True)['status'], 'apply_blocked')
        self.assertEqual(writes, [] if boundary in ('after_restore', 'legacy_rollback') else [incumbent])
        self.assertEqual(apply.read_pointer(self.selector), incumbent)
        final = apply.read_journal(self.selector)
        self.assertEqual((final['phase'], final['reason'], final['failures']),
                         ('rejected', 'fixture_activation_refused', failures))
        self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (job,)), [('blocked',)])
        self.assertEqual(self.calls('SELECT status FROM global_cycles WHERE cycle_id=?', (job,)), [('rejected',)])
        self.assertEqual((len(self.train_calls), len(self.verify_calls),
                          self.calls('SELECT count(*) FROM global_consumption')), before)

    def _assert_supersession_recovery(self, version, boundary):
        from memvane.diagnostics import api as diagnostics

        self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
        incumbent = apply.read_pointer(self.selector)
        self.add_gold()
        if version == 'v1.1.17':
            job = self.release_receipt(activate=True, boundary='intent')
        else:
            with self.assertRaises(Interrupted):
                self.cycle(force_check=True, fault=self._stop_at('intent'))
            job = apply.read_journal(self.selector)['cycle_id']
        self.assertEqual(apply.read_journal(self.selector)['phase'], 'intent')
        counts = len(self.train_calls), self.calls('SELECT count(*) FROM global_consumption')
        family = selector._target_family(self.selector, strict=True)
        consumed = selector._consumed_keys(self.selector)

        def close_revoked():
            return recovery.older_complete_batch(self.selector, family, [], consumed, None, self.now)

        target, name = {'reject': (recovery, '_reject_orphan_journal'),
                        'schedule': (selector, '_write_schedule'),
                        'ledger': (diagnostics, 'emit')}[boundary]
        write = getattr(target, name)

        def interrupt(*args, **kwargs):
            write(*args, **kwargs)
            raise Interrupted()

        moved = self.root.with_name(self.root.name + '-revoked')
        self.root.rename(moved)
        try:
            self.assertEqual(close_revoked().reason, 'global_contributor_unverified')
            due, = self.calls('SELECT retry_at FROM global_jobs WHERE job_id=?', (job,))[0]
            self.advance(due - self.now)
            with patch.object(target, name, side_effect=interrupt):
                with self.assertRaises(Interrupted):
                    close_revoked()
            self.assertEqual(apply.read_journal(self.selector)['phase'], 'rejected')
            self.assertEqual(close_revoked(), None)
        finally:
            moved.rename(self.root)
        self.assertEqual(apply.read_pointer(self.selector), incumbent)
        self.assertEqual(self.calls('SELECT job_id,status FROM global_jobs ORDER BY rowid'),
                         [(incumbent['cycle_id'], 'applied'), (job, 'superseded')])
        self.assertEqual(self.calls('SELECT status FROM global_cycles WHERE cycle_id=?', (job,)), [('rejected',)])
        self.assertEqual((len(self.train_calls), self.calls('SELECT count(*) FROM global_consumption')), counts)

    def test_supersession_and_apply_restore_boundaries_settle(self):
        for boundary in ('before_intent', 'after_intent', 'after_restore', 'legacy_rollback'):
            with self.subTest(boundary=boundary):
                self._fresh_ledger()
                self._assert_rollback_recovery(boundary)
        for version in ('current', 'v1.1.17'):
            for boundary in ('reject', 'schedule', 'ledger'):
                with self.subTest(writer=version, boundary=boundary):
                    self._fresh_ledger()
                    self._assert_supersession_recovery(version, boundary)

    def test_same_second_yield_retry_uses_durable_cursor_progress(self):
        for version in ('current', 'v1.1.17'):
            for boundary in ('after_yield', 'hard_yield'):
                with self.subTest(writer=version, boundary=boundary):
                    self._fresh_ledger()
                    job_id = self._seed_cursor(version, boundary, repeat=2)
                    settled = []
                    real_settle = runtime_work._settle_row

                    def repeat_ack(db, root, row, step, error, now):
                        if row['kind'] == 'global-selector':
                            settled.append(row['revision'])
                            real_settle(db, root, row, step, error, now)
                        return real_settle(db, root, row, step, error, now)

                    seen = []
                    with patch.object(runtime_work, '_settle_row', side_effect=repeat_ack):
                        self.assertEqual(self.dispatch_due(trainer_factory=lambda _: self._resume_second_group(seen)),
                                         1)
                    self.assertEqual(len(settled), 1)
                    self.assertEqual(seen, [(job_id, 1)])
                    self.assertEqual(self.calls('SELECT job_id,status FROM global_jobs'), [(job_id, 'applied')])
                    self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
                    self.assertFalse(self.timer_pass())
                    self.assertEqual(self.queue.pending(), [])

    def test_confirmed_revocation_hold_rechecks_then_settles(self):
        for version in ('current', 'v1.1.17'):
            for saved in (False, True):
                for restored in (False, True):
                    with self.subTest(writer=version, hold_committed=saved, restored=restored):
                        self._fresh_ledger()
                        job_id = self._seed_cursor(version, 'after_yield')
                        moved = self.root.with_name(self.root.name + '-unmounted')
                        self.root.rename(moved)
                        original_hold = recovery._revocation_hold

                        def interrupt(*args):
                            if saved:
                                original_hold(*args)
                            raise Interrupted()

                        with patch.object(recovery, '_revocation_hold', side_effect=interrupt):
                            with self.assertRaises(Interrupted):
                                self.cycle(force_check=True)
                        before, = self.calls('SELECT reason FROM global_jobs')
                        self.assertEqual(before[0] == recovery.REVOKED, saved)
                        self.cycle(force_check=True)
                        reason, due = self.calls('SELECT reason,retry_at FROM global_jobs')[0]
                        self.assertEqual(reason, recovery.REVOKED)
                        self.advance(due - self.now - 1)
                        self.assertTrue(self.timer_pass())
                        self.assertEqual(self.queue.pending(), [])
                        self.assertEqual(self.train_calls, [])
                        if restored:
                            moved.rename(self.root)
                        seen = []
                        self.assertEqual(self.dispatch_due(trainer_factory=lambda _: self._resume_second_group(seen)),
                                         1)
                        self.assertEqual(seen, [(job_id, 1)] if restored else [])
                        status = 'applied' if restored else 'superseded'
                        self.assertEqual(self.calls('SELECT job_id,status FROM global_jobs'), [(job_id, status)])
                        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(int(restored),)])
                        if not restored:
                            moved.rename(self.root)

    def test_job_cycle_atomic_start_recovers_without_duplicate_training(self):
        release_program = '''
import json, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning.context_learning import global_selector
Path(global_selector.__file__).resolve().relative_to(Path.cwd())
'''
        release_program += inspect.getsource(_interrupt_start)
        release_program += '''
root, *args = json.loads(sys.argv[1])
_interrupt_start(Path(root), *args)
'''
        anchor, = selector.eligible_projects()
        batch = selector.collect_gold_cases([anchor])
        refs, evidence, job_id, _ = selector._batch_metadata(anchor, batch)
        for version in ('current', 'v1.1.17'):
            for boundary in ('before', 'during', 'after'):
                with self.subTest(writer=version, boundary=boundary):
                    shutil.rmtree(self.selector)
                    self.selector = selector.global_root(create=True)
                    self.train_calls.clear()
                    args = (job_id, anchor['family'], refs, evidence, anchor['view'], self.now, boundary)
                    if version == 'current':
                        _interrupt_start(self.selector, *args)
                    else:
                        self.released.run(release_program, json.dumps([str(self.selector), *args]))

                    # A later owner sees both rows or neither, including after authorization rolls back the INSERT.
                    with selector._db(self.selector):
                        pass
                    expected = [(job_id,)] if boundary == 'after' else []
                    self.assertEqual(self.calls('SELECT job_id FROM global_jobs'), expected)
                    self.assertEqual(self.calls('SELECT cycle_id FROM global_cycles'), expected)
                    self.assertEqual(self.train_calls, [])
                    self.assertEqual(self.dispatch_due(), 1)
                    self.assertEqual(len(self.train_calls), 1)
                    self.assertEqual(self.calls('SELECT cycle_id,status FROM global_cycles'), [(job_id, 'applied')])
                    self.assertEqual(self.calls('SELECT job_id,status FROM global_jobs'), [(job_id, 'applied')])
                    self.assertEqual(self.calls('SELECT count(*) FROM global_consumption WHERE job_id=?', (job_id,)),
                                     [(1,)])
                    journal = apply.read_journal(self.selector)
                    self.assertEqual((journal['phase'], journal['new_pointer']),
                                     ('activated', apply.read_pointer(self.selector)))

    def test_v1117_open_jobs_without_cursor_follow_batch_selection(self):
        for initial in ('queued', 'deferred_priority', 'superseded'):
            for replace in (False, True):
                with self.subTest(state=initial, replacement=replace):
                    self._fresh_ledger()
                    error = ('resource', 'learning_compute_busy') if initial == 'deferred_priority' else None
                    job = self.release_job(self.now, error)
                    if initial == 'superseded':
                        self.released.run('''
import sys
from pathlib import Path
from memvane.learning.context_learning import global_selector as writer
root, job, now = sys.argv[1:]
with writer._db(Path(root)) as db:
    writer._supersede_obsolete_jobs(db, [job], float(now))
''', self.selector, job, self.now)
                    self.assertEqual(self.ledger()[0][1], initial)
                    self.assertFalse((self.selector / 'cycles' / job / 'resume').exists())
                    if replace:
                        self.add_gold()
                    elif initial == 'superseded':
                        self.assertEqual(selector.schedule_if_needed(now=self.now, queue=self.queue)['status'],
                                         'scheduled')
                    self.assertEqual(self.dispatch_due(), 1)
                    self.assertEqual(len(self.train_calls), 1)
                    published = apply.read_pointer(self.selector)['cycle_id']
                    self.assertEqual(published != job, replace)
                    self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (job,)),
                                     [('superseded' if replace else 'applied',)])
                    self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (published,)),
                                     [('applied',)])
