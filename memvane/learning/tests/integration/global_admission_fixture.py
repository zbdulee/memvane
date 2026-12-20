"""Admission recovery through real Selector ledgers and the durable runtime wake."""

import json
from unittest.mock import patch

from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import global_selector_wake as wake
from memvane.learning.tests.integration.test_global_selector import (
    READY, _RecordingTrainer, _TwoProjectGlobalFixture,
)
from memvane.runtime import api as runtime, runtime_work
from tests.support.released_writer import ReleasedWriter


RELEASE_JOB = '''
import json, sys
from pathlib import Path
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.context_learning import global_selector as writer
Path(writer.__file__).resolve().relative_to(Path.cwd())
root, job_id, family, refs, evidence, view, now, errors = json.loads(sys.argv[1])
for error in errors:
    writer._ensure_job_rows(Path(root), job_id, family, refs, evidence, view, now)
    if error is not None:
        kind, reason = error
        writer._record_train_error(Path(root), job_id, ResourceDeferred(reason) if kind == 'resource' else ValueError(reason), now)
'''

RELEASE_FINISHED_CHILD = '''
import inspect, json, os, sys, time
from pathlib import Path
from unittest.mock import patch
from memvane.learning.context_learning import global_selector as writer
from memvane.learning.context_learning.local_cycle import LocalTrainer
from memvane.runtime.api import coordinator
Path(writer.__file__).resolve().relative_to(Path.cwd())
root, job_id, family, refs, evidence, view, now, batch, control_root, program, activate, anchor, boundary = json.loads(sys.argv[1])
root = Path(root)
folder = root / 'cycles' / job_id
folder.mkdir(mode=0o700, parents=True)
policy = {'maxRssMib': 4096, 'minAvailableMib': 1024, 'maxLoadPerCpu': .8,
          'modelInputView': view, 'trainerArgv': [sys.executable, '-B', '-c', program]}
sample = lambda: {'ready': True, 'observed_at_mono': time.monotonic(), 'load_per_cpu': .1,
                  'available_mib': 8192, 'total_mib': 16384, 'query_status': {'memory_pressure': 'ok'},
                  'memory_pressure': {'level': 'normal', 'system_free_percent': 65}}
class StoppedBeforeCommit(BaseException): pass
class StoppedApply(BaseException): pass
def stop(*args):
    # The next version uses the artifact's mtime as the durable completion clock.
    os.utime(folder / 'candidate.artifact', (now, now))
    raise StoppedBeforeCommit()
if not activate:
    writer._persist_trained_evidence = stop
writer._ensure_job_rows(root, job_id, family, refs, evidence, view, now)
program = program.replace('__WRITER_BUNDLE__', repr(str(Path.cwd())))
def train():
    controller = coordinator(control_root)
    args = (root, folder, folder/'candidate.artifact', job_id, policy, batch, refs, evidence,
            lambda _p: LocalTrainer([sys.executable, '-B', '-c', program], pressure_probe=sample), controller)
    if 'coord_fd' in inspect.signature(writer._train_artifact).parameters:
        with controller.training(policy, sample()) as (fd, _):
            writer._train_artifact(*args, fd, now, live_clock=False)
    else:
        writer._train_artifact(*args, sample(), now, live_clock=False)
try:
    if boundary in ('pending_receipt', 'pending_only'):
        replace = os.replace
        def stop_at_receipt(source, destination, *args, **kwargs):
            if Path(destination).name == 'train.json' and Path(source).name == 'train.json.pending':
                raise StoppedBeforeCommit()
            return replace(source, destination, *args, **kwargs)
        with patch.object(os, 'replace', side_effect=stop_at_receipt):
            train()
    else:
        train()
except StoppedBeforeCommit:
    pass
else:
    assert activate, 'writer did not reach the commit boundary'
    if boundary in ('trained', 'schedule'):
        if boundary == 'schedule':
            assert writer.apply_mod.write_schedule(root, next_check=now)['nextCheckAtEpoch'] == now
        raise SystemExit(0)
    # The release's own switch: load verification, journal, pointer and ledger rows.
    artifact = folder / 'candidate.artifact'
    verify = lambda command, row, _policy: {'status': 'prepared' if command == 'prepare' else 'activated',
                                            'token': row['apply_id']}
    def stop_apply(stage):
        if stage == boundary:
            raise StoppedApply()
    legacy_rollback = boundary == 'legacy_rollback'
    def fail_activation(command, row, policy):
        if command == 'activate':
            return {'status': 'fixture_activation_refused'}
        return verify(command, row, policy)
    incumbent = writer.apply_mod.read_pointer(root)
    try:
        result = writer.apply_mod.apply_candidate(
            root, cycle_id=job_id, artifact_path=artifact, artifact_sha=writer._hash(artifact),
            policy=anchor['policy'], model_sha=anchor['model_sha'], base_sha=anchor['base_sha'],
            contributing_projects=sorted({ref['projectRoot'] for ref in refs}), source_refs=refs,
            reference_state=anchor['ns_root'],
            # The fixture namespaces come from the current enrollment writer, which the release's
            # inventory does not read; its contributor check is the only step not taken here.
            verify_contributors=lambda: None,
            completed_epoch=now, verifier=fail_activation if legacy_rollback else verify, fault=stop_apply,
            on_activated=lambda row: writer._record_activated(root, job_id, batch, row, now))
    except StoppedApply:
        pass
    else:
        if not legacy_rollback:
            assert boundary is None and result['status'] == 'applied', (boundary, result)
        else:
            for _ in range(writer.apply_mod.FAILURE_LIMIT - 2):
                assert result['status'] == 'apply_deferred', result
                result = writer.apply_mod.resume_committed(root, policy, verifier=fail_activation)
            assert result['failures'] == writer.apply_mod.FAILURE_LIMIT - 1, result
            write = writer.apply_mod.put_private
            def stop_after_restore(path, value):
                write(path, value)
                if path == root/writer.rules.POINTER_NAME and value == incumbent:
                    raise StoppedApply()
            with patch.object(writer.apply_mod, 'put_private', side_effect=stop_after_restore):
                try:
                    writer.apply_mod.resume_committed(root, policy, verifier=fail_activation)
                except StoppedApply:
                    pass
                else:
                    raise AssertionError('the release did not reach the incumbent restore')
'''

SYNTHETIC_TRAINER = '''
import json, os, sys
from pathlib import Path
verb, request, receipt = sys.argv[1:]
assert verb == 'train'
head = Path(json.loads(Path(request).read_text())['artifact_path'])
head.write_bytes(b'synthetic-reviewed-head')
head.chmod(0o600)
with os.fdopen(os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as result:
    json.dump({'schema_version': 1, 'status': 'trained'}, result)
'''

SYNTHETIC_CURSOR_TRAINER = '''
import json, os, sys
from pathlib import Path
sys.path.insert(0, __WRITER_BUNDLE__)
from memvane.learning.context_learning.training_cursor import UpdateCursor, recover_completed
verb, request_path, receipt = sys.argv[1:]
assert verb == 'train'
request = json.loads(Path(request_path).read_text())
def save(path):
    path.write_bytes(b'synthetic-reviewed-head')
    path.chmod(0o600)
cursor = UpdateCursor(request, [[0]])
cursor.commit(1, save, {'cpu': [1], 'mps': None})
assert recover_completed(request)
with os.fdopen(os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as result:
    json.dump({'schema_version': 1, 'status': 'trained'}, result)
'''


class Interrupted(BaseException):
    pass


class GlobalWakeFixture(_TwoProjectGlobalFixture):
    enroll_second_project = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.released = ReleasedWriter(cls, 'v1.1.16')

    def setUp(self):
        super().setUp()
        self.now = 1796330000.
        self.tick = 1000.
        self.selector = selector.global_root(create=True)
        wake_root = self.tmp / 'account-wakes'
        wake_root.mkdir(mode=0o700)
        self.queue = runtime.wake_queue(wake_root, wall=lambda: self.now)
        coord_root = self.tmp / 'resources'
        coord_root.mkdir(mode=0o700)
        self.coord = runtime.coordinator(coord_root, clock=lambda: self.tick, wall=lambda: self.now)
        self.capture_a()
        self.run_project(self.project)

    def calls(self, statement, params=()):
        with selector._db(self.selector, read_only=True) as db:
            return db.execute(statement, params).fetchall()

    def offer(self):
        """A run-now wake, the only kind the Selector offers."""
        return self.queue.offer(rules.WAKE_KIND, str(self.selector), now=self.now, if_missing=True)

    def ledger_due(self):
        """The ledger's due as the periodic check reads it."""
        schedule = apply.read_schedule(self.selector) or {}
        return wake.next_due(self.selector, self.now, family=selector._target_family(self.selector, strict=True),
                             scan_due=schedule.get('nextCheckAtEpoch'), scan_input=schedule.get('inputDigest'))

    def _stop_at(self, boundary):
        def stop(stage):
            if stage == boundary:
                raise Interrupted()
        return stop

    def dispatch_due(self, **overrides):
        """Dispatch at the ledger's due: the clock moves there, the periodic check offers the run-now wake.

        A wake already queued dispatches at its own due: a run-now wake, or the runtime's retry of a
        pass that could not write its ledger.
        """
        if not self.queue.pending():
            due = self.ledger_due()
            self.assertIsNotNone(due, 'nothing is owed')
            self.advance(max(0., due - self.now))
            self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        pending, = self.queue.pending()
        self.assertTrue(pending['due'] <= self.now or pending['reason'] == selector.LEDGER_UNWRITABLE, pending)
        self.advance(max(0., pending['due'] - self.now))
        return self.dispatch(**overrides)['runs']

    def timer_pass(self):
        """One periodic check at the current time; a wake it offers is run-now."""
        return recovery.reconcile_wake(self.queue, self.now)

    def advance(self, seconds):
        self.now += seconds
        self.tick += seconds

    def cycle(self, **overrides):
        opts = dict(now=self.now, coordinator=self.coord, queue=self.queue,
                    trainer_factory=lambda _: _RecordingTrainer(self.train_calls),
                    load_verifier=self.verifier(),
                    resource_probe=lambda _: {**READY, 'observed_at_mono': self.tick})
        return self.product_run(**{**opts, **overrides})

    product_run = staticmethod(selector.run_cycle)

    def release_job(self, stamp, *errors):
        projects = read.eligible_projects()
        batch, _ = rules.select_training_batch(read.collect_gold_cases(projects), selector._consumed_keys(self.selector))
        project = projects[0]
        refs, evidence, job_id, _ = selector._batch_metadata(project, batch)
        self.released.run(RELEASE_JOB, json.dumps([str(self.selector), job_id, project['family'], refs,
                                                  evidence, project['view'], stamp, errors]))
        return job_id

    def release_receipt(self, *, activate=False, boundary=None):
        projects = read.eligible_projects()
        batch, _ = rules.select_training_batch(read.collect_gold_cases(projects), selector._consumed_keys(self.selector))
        project = projects[0]
        refs, evidence, job_id, _ = selector._batch_metadata(project, batch)
        program = SYNTHETIC_CURSOR_TRAINER if boundary == 'pending_receipt' else SYNTHETIC_TRAINER
        self.released.run(RELEASE_FINISHED_CHILD, json.dumps([str(self.selector), job_id, project['family'], refs,
            evidence, project['view'], self.now, batch, str(self.coord.root), program, activate,
            {key: str(project[key]) if key == 'ns_root' else project[key]
             for key in ('policy', 'model_sha', 'base_sha', 'ns_root')}, boundary]))
        return job_id

    def add_gold(self):
        self.capture_a()
        return self.run_project(self.project)

    def ledger(self):
        if not (self.selector/rules.DATABASE_NAME).is_file():return []
        return self.calls('SELECT job_id,status,attempts,failures FROM global_jobs ORDER BY rowid')

    def assert_no_jobs_or_cycles(self):
        self.assertEqual(self.ledger(), [])
        cycles = self.calls('SELECT cycle_id FROM global_cycles') if (self.selector/rules.DATABASE_NAME).is_file() else []
        self.assertEqual(cycles, [])

    def dispatch(self, **overrides):
        with patch.object(selector, 'run_cycle', side_effect=lambda **kw: self.cycle(**{**overrides, **kw})):
            return runtime_work.drain(self.queue, execute=selector.run_wake, ready=lambda: True,
                                      wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)

    def _schedule(self):
        saved = apply.read_schedule(self.selector)
        return saved['reconcilePending'], saved['nextCheckAtEpoch']

    def _drive(self, limit, **overrides):
        """Periodic checks and the wakes they offer until nothing is owed: the compute runs it took.

        The queue never holds a future Selector wake. While an obligation is owed and its due is
        ahead, the clock moves to that due and the check runs again; a pass leaves the ledger's
        next due later than its end (``settle_pass``), so a pass never repeats at the same time.
        """
        runs = 0
        for _ in range(limit):
            owed = recovery.reconcile_wake(self.queue, self.now)
            rows = self.queue.pending()
            self.assertTrue(all(row['due'] <= self.now for row in rows), rows)
            if not rows:
                if not owed:return runs
                due = self.ledger_due()
                self.assertGreater(due, self.now)
                self.advance(due - self.now)
                continue
            runs += self.dispatch(**overrides)['runs']
            self.assertEqual(self.queue.pending(), [])
            due = self.ledger_due()
            self.assertTrue(due is None or due > self.now, (due, self.now))
        self.fail(f'not settled within {limit} passes: {self.ledger()} {self.queue.pending()}')

    def _block(self):
        failing = lambda _: _RecordingTrainer(self.train_calls, fail=True)
        self.assertEqual(self.offer(), 'queued')
        for _attempt in range(3):
            self.assertEqual(self.dispatch_due(trainer_factory=failing), 1)
        job, = self.ledger()
        self.assertEqual(job[1:], ('blocked', 3, 3))
        return job[0]

    def pressure(self):
        return {**READY, 'observed_at_mono': self.tick, 'load_per_cpu': 1.5}
