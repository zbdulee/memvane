"""LP-1: the learning path end to end through real entry points, with fakes only at the edges.

An enabled default-teacher install (``EnabledInstall``). Edits enter through
``hooks/run-hook posttool`` and its detached capture child; every pass is the
worker command (``run-project``). The fakes are the host CLIs on the child
``PATH`` (the teacher), the trainer (it writes the candidate artifact and
answers predictions from the gold) and the resident's apply transport. The
driver keeps no state of its own: everything it reports is read back from the
namespace, so a run can be continued from the same directories.
"""
from __future__ import annotations

from memvane.runtime import api as runtime_api
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import shutil
import tempfile
import time
from unittest import mock

from memvane.learning.context_learning import automatic_staging, candidate_apply, general_teacher, shared_root, shared, shared_dispatch
from memvane.learning.context_learning.contracts import digest
from memvane.learning.context_learning.store import canonical
from memvane.learning.tests.fake_teacher_cli_121 import edit_sample
from memvane.learning.tests.old_bundle_121 import ROOT, SITECUSTOMIZE, EnabledInstall, edit_payload
from tests.support.child_start import write_sitecustomize

# A worker child of this fixture ends well inside this; a longer wait is a hang.
CHILD_SECONDS = 300

READY = {'ready': True, 'available_mib': 10000, 'load_per_cpu': 0.1, 'total_mib': 16384,
         'query_status': {'memory_pressure': 'ok'},
         'memory_pressure': {'level': 'normal', 'system_free_percent': 70}}


# The same stand-ins for a worker run as a child process (``Lp1Fixture.worker_child``):
# appended to the fixture's own child ``sitecustomize``. With ``k`` the child ends by
# ``os._exit(137)`` right after its k-th durable write (``tests/support/crash.py``).
CHILD_STAND_INS = '''
_lp1 = os.environ.get('MV110_LP1')
if _lp1:
    def _lp1_apply(config):
        import tempfile
        from unittest import mock
        from memvane.learning.context_learning import (automatic_staging, candidate_apply,
                                                       general_teacher, global_selector, shared_cases)
        from memvane.learning.tests import lp1
        from memvane.runtime import api as runtime_api
        tempfile.tempdir = config['tmp']
        real = general_teacher.process_pending_default
        fixture = lp1.ChildFixture(config)
        for target, name, value in (
                (general_teacher, 'process_pending_default',
                 lambda root, project, policy, **k: real(root, project, policy, environ=config['environ'], **k)),
                (global_selector, 'delegates_training', lambda *a, **k: False),
                (automatic_staging, '_trainer', lambda *a, **k: lp1.FakeTrainer(fixture)),
                (candidate_apply, 'service_transport', lambda *a: fixture.transport)):
            mock.patch.object(target, name, value).start()
        import time
        report = lambda *a, **k: dict(lp1.READY, observed_at_mono=time.monotonic())
        for module in (runtime_api, general_teacher):
            mock.patch.object(module, 'resource_report', report).start()
        if config.get('seeded'):
            # Seeded gold rows name no real source file: the source check is answered for them.
            for module in (shared_cases, general_teacher):
                mock.patch.object(module, '_case_active', return_value=True).start()
        if config.get('k'):
            from memvane.learning.tests.support import crash
            # Kept for the life of the process: a dropped context would undo its patches.
            lp1.COUNTING = crash._counting(config['k'])
            lp1.COUNTING.__enter__()
    _lp1_apply(json.loads(_lp1))
'''


class ChildFixture:
    """What ``FakeTrainer`` needs of a fixture, inside a worker child."""

    def __init__(self, config):
        self.root, self.log = Path(config['root']), Path(config['log'])
        self.trained, self.predicted = _Logged(self.log, 'trained'), _Logged(self.log, 'predicted')

    def policy(self):
        return shared_root._policy(self.root)

    def gold_choices(self):
        with shared_root._db(self.root) as db:
            return {rid: json.loads(gold)['selected_ids'] for rid, gold in
                    db.execute("SELECT request_id,gold FROM cases WHERE status='gold'")}

    def transport(self, command, record):
        from memvane.learning.tests.support import crash
        answer = {'status': 'prepared' if command == 'prepare' else 'activated', 'token': record['apply_id']}
        crash.passed()  # The resident answered: nothing of the answer is recorded yet.
        return answer


class _Logged:
    def __init__(self, path, kind):
        self.path, self.kind = path, kind

    def append(self, value):
        with open(self.path, 'a', encoding='utf8') as out:
            out.write(json.dumps([self.kind, value]) + '\n')


def edit_text(index):
    """One edit of the fixture project: it matches both cards and no other edit."""
    return ('Field notes %04d for the pond survey. The emerald heron keeps the marker zqheronx '
            'beside the north pond, and the survey records visit number %d of the emerald heron '
            'with the date and the marker it carried. The marker zqheronx stays the same '
            'across every visit recorded in this survey, including visit %d.\n' % (index, index, index))


class FakeTrainer:
    """Writes the candidate artifact; predicts the gold for a candidate, nothing for the base."""

    def __init__(self, case):
        self.case = case

    def call(self, mode, request, result_path, *, cwd):
        if mode == 'train':
            self.case.trained.append(len(request['train']))
            with open(request['artifact_path'], 'wb') as out:
                out.write(b'candidate-' + request['manifest_sha256'].encode())
            os.chmod(request['artifact_path'], 0o600)
            return {'schema_version': 1, 'status': 'trained'}, {'fake': True}
        base = request['artifact_path'] == self.case.policy()['baseArtifact']
        self.case.predicted.append(len(request['cases']))
        gold = {} if base else self.case.gold_choices()
        return {'predictions': [{'request_id': c['request_id'], 'input_sha256': c['input_sha256'],
                                 'selected_ids': gold.get(c['request_id'].split(':', 1)[-1], [])}
                                for c in request['cases']]}, {'fake': True}


class Lp1Fixture(EnabledInstall):
    def setUp(self):
        super().setUp()
        self.user = self.home / 'user'
        self.user.mkdir(mode=0o700)
        outside = Path(tempfile.mkdtemp(prefix='t', dir=str(self.home.parent))).resolve()
        self.addCleanup(shutil.rmtree, outside, True)
        self.patches.enter_context(mock.patch.object(tempfile, 'tempdir', str(outside)))
        self.environ = {'HOME': str(self.user), 'PATH': '%s:/usr/bin:/bin' % self.bin,
                        'TMPDIR': str(outside), 'LANG': 'C', 'USER': 'fixture', 'LOGNAME': 'fixture'}
        self.trained, self.predicted, self.edits = [], [], 0
        self.worker_stand_ins()
        self.warm_receipt()

    def worker_stand_ins(self):
        """The edges of a worker pass in this process: teacher environment, resources, trainer, transport."""
        real = general_teacher.process_pending_default
        report = mock.Mock(side_effect=lambda *a, **k: dict(READY, observed_at_mono=time.monotonic()))
        from memvane.learning.context_learning import global_selector
        for target, name, value in (
                (general_teacher, 'process_pending_default',
                 lambda root, project, policy, **k: real(root, project, policy, environ=self.environ, **k)),
                (global_selector, 'delegates_training', lambda *a, **k: False),
                (runtime_api, 'resource_report', report),
                (general_teacher, 'resource_report', report),
                (automatic_staging, '_trainer', lambda *a, **k: FakeTrainer(self)),
                (candidate_apply, 'service_transport', lambda *a: self.transport)):
            self.patches.enter_context(mock.patch.object(target, name, value))

    def warm_receipt(self):
        """The inference receipt a selector warm writes for the base pointer (the warm is a stand-in here)."""
        from memvane.learning.context_learning import inference_identity, learning_profile
        profile = self.read(learning_profile.NAME)['proposal']
        receipt = {'schema': inference_identity.SCHEMA, 'view': profile['view'],
                   'verified': {'base_model_sha256': profile['modelIdentitySha256']},
                   'checkpoint_sha256': learning_profile.digest(self.pointer()), 'createdAt': 1}
        for name, value in ((inference_identity.RECEIPT, receipt),
                            (inference_identity.BINDING, {'schema': inference_identity.SCHEMA,
                                                          'receipt_sha256': learning_profile.digest(receipt)})):
            if not (self.root / name).exists():
                self.write(self.root / name, value)

    def transport(self, command, record):
        return {'status': 'prepared' if command == 'prepare' else 'activated', 'token': record['apply_id']}

    # -- stimuli: real entry points --------------------------------------------------
    def _edit_in_process(self, payload):
        """Run one selected posttool edit + learning capture in process through the real product path."""
        from memvane.host import host_response
        from memvane.journal import api as journal
        from memvane.learning import api as learning
        full_payload = {'cwd': str(self.project), **payload}
        with mock.patch.dict(os.environ):
            for key in ('QMD_SANDBOX', 'CLAUDE_SANDBOX', 'CLAUDE_HEADLESS',
                        'CODEX_SANDBOX', 'GEMINI_SANDBOX', 'QMD_HOOK_DEADLINE_MONO',
                        'MEMVANE_TEACHER', 'MEMVANE_CAPTURE_FDS'):
                os.environ.pop(key, None)
            decision = journal.select_route(str(self.project), action='posttool')
            self.assertEqual(decision.get('state'), 'candidate', decision)
            with host_response.learning_capture() as slot:
                host_response.serve_selected('posttool', 'claude', decision, full_payload)
            self.assertEqual(len(slot), 1, slot)
            learning.capture_recall(*slot[0])

    def edit(self, count, *, real_hook_head=None, real_hook_tail=None):
        """``count`` new edits through the posttool hook; the capture outcomes.

        By default every edit spawns ``hooks/run-hook posttool claude``. When
        ``real_hook_head`` (and optionally ``real_hook_tail``) is given, the
        boundary edits run through the full cold shell/hook/capture subprocess
        chain while middle edits run the identical ``select_route`` ->
        ``serve_selected`` -> ``capture_recall`` product path in process.
        """
        outcomes = []
        head = count if real_hook_head is None else max(0, real_hook_head)
        tail = 0 if real_hook_tail is None else max(0, real_hook_tail)
        for index in range(count):
            self.edits += 1
            session, name = 'lp1-%04d' % self.edits, 'notes/pond-%04d.md' % self.edits
            text = edit_text(self.edits)
            self.fixture.write_note(name, text)
            before = len(self.events())
            payload = edit_payload(session, name, text)
            if index < head or index >= count - tail:
                code, _out, err = self.hook(ROOT, 'posttool', payload)
                self.assertEqual(code, 0, err)
            else:
                self._edit_in_process(payload)
            outcomes += [row['outcome'] for row in self.wait_capture(before, session)]
        return outcomes

    def run_project(self):
        out = io.StringIO()
        with redirect_stdout(out):
            shared.main(['run-project', str(self.project)])
        return json.loads(out.getvalue())

    # -- what the namespace says ------------------------------------------------------
    def counts(self):
        with shared_root._db(self.root) as db:
            cases = dict(db.execute('SELECT status,COUNT(*) FROM cases GROUP BY status'))
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            jobs = (dict(db.execute('SELECT status,COUNT(*) FROM learning_jobs GROUP BY status'))
                    if 'learning_jobs' in tables else {})
            cycles = dict(db.execute('SELECT status,COUNT(*) FROM cycles GROUP BY status'))
        return {'cases': cases, 'jobs': jobs, 'cycles': cycles}

    def gold_choices(self):
        with shared_root._db(self.root) as db:
            return {rid: json.loads(gold)['selected_ids'] for rid, gold in
                    db.execute("SELECT request_id,gold FROM cases WHERE status='gold'")}

    def pointer(self):
        return json.loads((self.root / 'active-checkpoint.json').read_text())

    # -- a namespace kept as a copy ------------------------------------------------------
    def keep(self):
        self.kept = self.tmp / 'namespace-copy'
        if self.kept.exists():
            shutil.rmtree(self.kept)
        shutil.copytree(self.root, self.kept, symlinks=True)

    def restore(self):
        for path in self.root.iterdir():
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
        shutil.copytree(self.kept, self.root, symlinks=True, dirs_exist_ok=True)

    # -- the worker as a child process ---------------------------------------------------
    def child_env(self, patched=False, *, bundle=ROOT, resource_ready=False):
        env = super().child_env(patched, bundle=bundle, resource_ready=resource_ready)
        if patched and getattr(self, 'child_config', None) is not None:
            stub = self.tmp / 'stub-lp1'
            if not stub.is_dir():
                stub.mkdir(mode=0o700)
                write_sitecustomize(stub, SITECUSTOMIZE + CHILD_STAND_INS)
            env.update(PYTHONPATH='%s:%s' % (stub, bundle), MV110_LP1=json.dumps(self.child_config))
        return env

    def worker_child(self, k=None, *, seeded=False):
        """One worker pass as a real child process; with ``k`` it is killed after its k-th write.

        ``seeded``: the namespace holds ``seed_gold`` rows. Returns (exit code, the pass
        result or None).
        """
        self.child_log = self.tmp / 'child-trainer.jsonl'
        self.child_config = {'root': str(self.root), 'log': str(self.child_log), 'environ': self.environ,
                             'tmp': tempfile.gettempdir(), 'k': k, 'seeded': seeded}
        try:
            code, out, err = self.entry(ROOT, 'learning-shared', 'run-project', str(self.project),
                                        patched=True, resource_ready=True)
        finally:
            self.child_config = None
        try:
            return code, json.loads(out)
        except ValueError:
            return code, None

    def owned_pass(self, revision):
        """One pass the way the wake dispatcher runs it; (the step, the child's exit code, the settled state).

        ``learning_worker_step`` reads the request the hook's launch wrote and starts
        ``run-owned-worker`` as a real child that inherits the lease; the child runs the
        pass and settles the request (``_settle_owned``).
        """
        import subprocess
        self.child_log = self.tmp / 'child-trainer.jsonl'
        self.child_config = {'root': str(self.root), 'log': str(self.child_log), 'environ': self.environ,
                             'tmp': tempfile.gettempdir(), 'k': None, 'seeded': False}
        children = []

        def spawn(argv, **options):
            # The product's own environment (the job's variables), with the stand-ins of a fixture child.
            # Keep QMD_SETUP_GUARD_FIXTURE so runtime_admission.preparation() does not probe live host load.
            options['env'] = {**options['env'], **{key: value for key, value in self.child_env(patched=True).items()
                                                   if key in ('PYTHONPATH', 'MV121_CHILD', 'MV110_LP1', 'PATH',
                                                              'QMD_SETUP_GUARD_FIXTURE')}}
            children.append(subprocess.Popen(argv, **options))
            return children[-1]
        try:
            step = shared_dispatch.learning_worker_step(self.root, self.project, revision, spawn=spawn)
            codes = [child.wait(CHILD_SECONDS) for child in children]
        finally:
            self.child_config = None
        state = json.loads((self.root / shared_dispatch.FULL_WORKER_STATE).read_text())
        return step, codes, state

    def child_calls(self, kind):
        if not self.child_log.is_file():
            return []
        return [value for name, value in map(json.loads, self.child_log.read_text().splitlines()) if name == kind]

    def seed_gold(self, prefix, count, *, empty=0):
        """Gold cases written as rows (no teacher call): for tests that start past the teacher."""
        key, self.clock = shared_root._project_key(self.project), getattr(self, 'clock', time.time())
        with shared_root._db(self.root) as db:
            for index in range(count):
                rid = '%s-%03d' % (prefix, index)
                sample, bodies = edit_sample(rid)
                selected = [] if index < empty else [sample['candidates'][0]['candidate_id']]
                self.clock += 1
                value = {'selected_ids': selected, 'input_sha256': digest(canonical(sample)), 'review': 'single_pass'}
                db.execute('INSERT INTO cases (project_key,project_root,request_id,input_sha256,sample,'
                           'bodies,corpus_fingerprint,captured_at,split,family_keys,use_state,status,gold) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (key, str(self.project), rid, digest(canonical(sample)), canonical(sample),
                            canonical(bodies), 'corpus', self.clock, 'train', '[]', 'active', 'gold',
                            canonical(value)))

    def jobs(self):
        with shared_root._db(self.root) as db:
            return [row[0] for row in db.execute('SELECT job_id FROM learning_jobs ORDER BY rowid')]
