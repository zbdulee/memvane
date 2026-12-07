"""Isolated two-project real-writer integration tests for the account-global Selector.

Both projects are real selected installs built with ``make_project`` and
``build_install``, enrolled through ``default_enrollment`` and
``default_teacher_enable``. Edits enter via ``hooks/run-hook posttool`` and the
real capture child; gold labels enter via ``project_worker.run`` and the real
``general_teacher`` path with fake host CLIs on ``PATH``. No live account state,
production pointers, or installations are touched.
"""
from __future__ import annotations

from datetime import timedelta, timezone
import fcntl
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from unittest import mock

from memvane.learning import api as learning_api, default_enrollment, default_teacher_enable as enable
from memvane.learning.context_learning import (
    edit_git_migration,
    general_teacher,
    global_selector,
    global_selector_apply as global_apply,
    global_selector_rules as rules,
    inference_identity,
    inference_service,
    learning_profile,
    live_select,
    selection_read,
    shared,
    teacher_state,
)
from memvane.learning.context_learning.local_cycle import _atomic_json
from memvane.learning.tests.old_bundle_121 import SITECUSTOMIZE, EnabledInstall, ROOT, edit_payload
from memvane.runtime import api as runtime_api
from memvane.settings import api as settings_api
from memvane.learning.tests.support.seed import forget_path_keyed_caches
from tests.support.case import FixtureCase, scaled
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.seed_case import SeedHome, fresh_home, uses_fresh_home

READY = {
    'ready': True, 'available_mib': 10000, 'load_per_cpu': 0.1, 'total_mib': 16384,
    'query_status': {'memory_pressure': 'ok'},
    'memory_pressure': {'level': 'normal', 'system_free_percent': 70},
}
BUSY = {
    'ready': False, 'available_mib': 512, 'load_per_cpu': 2.5, 'total_mib': 16384,
    'query_status': {'memory_pressure': 'warn'},
    'memory_pressure': {'level': 'warn', 'system_free_percent': 10},
}

FOX_NOTE = 'The cobalt fox patrols the cedar ridge at dawn.\n'
FOX_CARD = 'The cobalt fox carries marker token zqcobaltx along the cedar ridge.\n'
TRAIL_NOTE = 'The ridge trail log tracks every sighting of the cobalt fox.\n'
TRAIL_CARD = 'The ridge trail log records the cobalt fox and marker zqcobaltx along the cedar ridge.\n'


def _heron_edit(index: int) -> str:
    return (
        'Field notes %04d for the pond survey. The emerald heron keeps the marker zqheronx '
        'beside the north pond, and the survey records visit number %d of the emerald heron '
        'with the date and the marker it carried. The marker zqheronx stays the same '
        'across every visit recorded in this survey, including visit %d.\n' % (index, index, index)
    )


def _fox_edit(index: int) -> str:
    return (
        'Ridge log %04d for the cedar patrol. The cobalt fox carries the marker zqcobaltx '
        'along the cedar ridge, and the trail log records patrol number %d of the cobalt fox '
        'with the date and the marker it carried. The marker zqcobaltx stays the same '
        'across every patrol recorded in this log, including patrol %d.\n' % (index, index, index)
    )


class _FaultStop(BaseException):
    pass


class _RecordingTrainer:
    """Deterministic fake trainer that writes real private candidate artifacts."""

    def __init__(self, calls, *, fail=False):
        self.calls = calls
        self.fail = fail

    def call(self, mode, request, result_path, *, cwd):
        assert mode == 'train', mode
        self.calls.append({
            'count': len(request['train']),
            'request_ids': [row['request_id'] for row in request['train']],
            'artifact_path': request['artifact_path'],
            'manifest_sha256': request['manifest_sha256'],
        })
        if self.fail:
            raise ValueError('trainer_failed')
        path = Path(request['artifact_path'])
        path.write_bytes(b'global-head-' + request['manifest_sha256'].encode('ascii'))
        path.chmod(0o600)
        return {'schema_version': 1, 'status': 'trained'}, {'peak_rss_mib': 256}


# Prepended to the hook children's ``sitecustomize``: every Python child of this
# fixture leaves ``p-<pid>-<entry>`` under ``MV_GS_TRACK`` and holds an exclusive
# lock on it until it exits; before it starts an ``entry/run.py`` child it leaves
# ``s-<pid>-<n>-<entry>``. The capture supervisor runs in its own session and the
# worker under it, so neither is a child of the test.
TRACKER = '''import os
_mv_track = os.environ.get('MV_GS_TRACK')
if _mv_track:
    import fcntl, sys
    _mv_role = (sys.argv[1:2] or ['python'])[0]
    _mv_role = _mv_role if _mv_role.replace('-', '').isalnum() else 'python'
    _mv_fd = os.open(os.path.join(_mv_track, 'p-%d-%s' % (os.getpid(), _mv_role)),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    fcntl.flock(_mv_fd, fcntl.LOCK_EX)
    _mv_spawns = [0]

    def _mv_spawned(event, args):
        if event != 'subprocess.Popen':
            return
        argv = [str(value) for value in (args[1] if isinstance(args[1], (list, tuple)) else [args[1]])]
        for index, value in enumerate(argv[:-1]):
            if value.endswith('entry/run.py'):
                _mv_spawns[0] += 1
                name = os.path.join(_mv_track, 's-%d-%d-%s' % (os.getpid(), _mv_spawns[0], argv[index + 1]))
                os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    sys.addaudithook(_mv_spawned)
'''


def _live(path):
    """True while the process that created ``path`` holds its lock."""
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


# What ``_TwoProjectGlobalFixture`` builds on disk once per class: the two
# enrolled, enabled installs and the fixture's files (``EnabledInstall``).
SEEDED = ('fixture', 'project', 'settings', 'built', 'decision', 'install_id', 'state', 'root',
          'model', 'runtime_file', 'version', 'bin', 'logs', 'user', 'proj_b', 'built_b', 'root_b')


class _TwoProjectGlobalFixture(EnabledInstall):
    """Two real default-teacher projects sharing one isolated fixture HOME.

    The HOME is built once per class (``SeedHome``): ``EnabledInstall.setUp``
    and the second project's enrollment run there, and every test starts from
    those bytes and inodes again. A test applies only this process's stand-ins.
    Every Python child the fixture's hooks start, detached or not, is counted
    and seen to exit before the test's HOME is restored (``children_exited``).
    A test that replaces a file the install binds by inode (an install restore
    rewrites its ledger, an opt-out its project settings) builds its own HOME
    (``@fresh_home``).
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        def build(builder):
            case = cls('_seed_builder')

            def at_seed(self):
                self.home, self.runtime, self.tmp = builder.home, builder.runtime, builder.tmp
            try:
                with mock.patch.object(FixtureCase, 'setUp', at_seed):
                    case.build_two_projects()
                return {name: getattr(case, name) for name in SEEDED}
            finally:
                case.doCleanups()
        cls._class_seed = SeedHome.create(cls, build, allow_in_place_reset=True)

    def _seed_builder(self):
        """The method a class's seed builder instance is created for; never run as a test."""

    def build_two_projects(self):
        EnabledInstall.setUp(self)
        self.user = self.home / 'user'
        self.user.mkdir(mode=0o700)
        self.outside_environ()
        self._warm_receipt_for(self.root)
        self.proj_b, self.built_b, self.root_b = self._enroll_second_project()
        self._warm_receipt_for(self.root_b)

    def setUp(self):
        if uses_fresh_home(self):
            self.build_two_projects()
            self.teacher_stand_ins()
            self.track_children()
            return
        seed = self._class_seed
        seed.attach(self)
        forget_path_keyed_caches(self)
        for name in SEEDED:
            setattr(self, name, seed.state[name])
        from tests.support.fake_provider import FixtureProvider
        self.fixture_provider = FixtureProvider(2).install(self)
        for built in (self.built, self.built_b):
            built.case, built.provider = self, self.fixture_provider
        self.built.decision = dict(self.built.decision)
        self.decision = dict(self.decision)
        # ``EnabledInstall.setUp``'s stand-ins of this process.
        from memvane.kernel import hook_budget
        original_shared = shared.__file__
        self.addCleanup(setattr, shared, '__file__', original_shared)
        budget = mock.patch.object(hook_budget, '_deadline', None)
        budget.start()
        self.addCleanup(budget.stop)
        self.host_stand_ins()
        self.outside_environ()
        self.teacher_stand_ins()
        # Registered after the seed's restore: it runs first, on every outcome of the test.
        self.track_children()

    def track_children(self):
        self.track = self.tmp / 'tracked-children'
        self.track.mkdir(mode=0o700)
        self.addCleanup(self.children_exited)

    def child_env(self, patched=False, *, bundle=ROOT, resource_ready=False):
        env = super().child_env(patched, bundle=bundle, resource_ready=resource_ready)
        track = getattr(self, 'track', None)
        if patched and Path(bundle) == ROOT and track is not None:
            stub = self.tmp / 'stub-tracked'
            if not stub.is_dir():
                stub.mkdir(mode=0o700)
                (stub / 'sitecustomize.py').write_text(TRACKER + SITECUSTOMIZE, encoding='utf8')
            env.update(PYTHONPATH='%s:%s' % (stub, bundle), MV_GS_TRACK=str(track))
        return env

    def children_exited(self, timeout=120):
        """Wait until every ``entry/run.py`` child started was seen and every tracked process exited.

        Returns {entry: processes}. A process still alive at the timeout is killed (its
        lock proves it has not exited) and the test fails.
        """
        def state():
            names = os.listdir(self.track)
            started, seen, live = {}, {}, []
            for name in names:
                kind, rest = name.split('-', 1)
                if kind == 's':
                    entry = rest.split('-', 2)[2]
                    started[entry] = started.get(entry, 0) + 1
                else:
                    pid, entry = rest.split('-', 1)
                    seen[entry] = seen.get(entry, 0) + 1
                    if _live(self.track / name):
                        live.append((int(pid), entry))
            short = {entry: count for entry, count in started.items() if seen.get(entry, 0) < count}
            return seen, short, live
        end = time.monotonic() + scaled(timeout)
        while True:
            seen, short, live = state()
            if not short and not live:
                return seen
            if time.monotonic() >= end:
                break
            time.sleep(0.02)
        import signal
        for pid, _entry in live:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        end = time.monotonic() + scaled(10)
        while any(_live(self.track / ('p-%d-%s' % item)) for item in live) and time.monotonic() < end:
            time.sleep(0.02)
        self.fail('fixture children not settled: started without a process %r, alive %r' % (short, live))

    def outside_environ(self):
        """This test's temp directory outside the HOME and the teacher children's environment."""
        outside = Path(tempfile.mkdtemp(prefix='gs', dir=str(self.home.parent))).resolve()
        self.addCleanup(shutil.rmtree, outside, True)
        self.patches.enter_context(mock.patch.object(tempfile, 'tempdir', str(outside)))
        self.environ = {
            'HOME': str(self.user), 'PATH': '%s:/usr/bin:/bin' % self.bin,
            'TMPDIR': str(outside), 'LANG': 'C', 'USER': 'fixture', 'LOGNAME': 'fixture',
        }

    def teacher_stand_ins(self):
        self.edits_a = 0
        self.edits_b = 0
        self.train_calls = []
        self.verify_calls = []
        real_teacher = general_teacher.process_pending_default
        report = mock.Mock(side_effect=lambda *a, **k: dict(READY, observed_at_mono=time.monotonic()))
        for target, name, value in (
                (general_teacher, 'process_pending_default',
                 lambda root, project, policy, **k: real_teacher(root, project, policy, environ=self.environ, **k)),
                (shared, 'resource_report', report),
                (general_teacher, 'resource_report', report)):
            self.patches.enter_context(mock.patch.object(target, name, value))

    def _warm_receipt_for(self, ns_root: Path):
        pointer = json.loads((ns_root / 'active-checkpoint.json').read_text(encoding='utf-8'))
        profile = json.loads((ns_root / learning_profile.NAME).read_text(encoding='utf-8'))['proposal']
        receipt = {
            'schema': inference_identity.SCHEMA, 'view': profile['view'],
            'verified': {'base_model_sha256': profile['modelIdentitySha256']},
            'checkpoint_sha256': learning_profile.digest(pointer), 'createdAt': 1,
        }
        for name, value in (
                (inference_identity.RECEIPT, receipt),
                (inference_identity.BINDING, {'schema': inference_identity.SCHEMA,
                                              'receipt_sha256': learning_profile.digest(receipt)})):
            if not (ns_root / name).exists():
                self.write(ns_root / name, value)

    def _enroll_second_project(self):
        proj_b = make_project(self.home, name='fixture-b', dirname='project-b')
        fox = proj_b.write_note('notes/fox.md', FOX_NOTE)
        proj_b.write_card('fox.md', title='Cobalt fox', body=FOX_CARD, sources=[fox])
        trail = proj_b.write_note('notes/trail.md', TRAIL_NOTE)
        proj_b.write_card('trail.md', title='Ridge trail', body=TRAIL_CARD, sources=[trail])
        proj_b.commit('fixture-b')
        built_b = build_install(self, proj_b, install_id='5' * 32)
        built_b.settle()
        decision_b = built_b.select()
        install_b = decision_b['installId']
        project_b = Path(proj_b.root).resolve()
        root_b = default_enrollment.default_namespace(project_b, install_b)
        root_b.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_b.mkdir(mode=0o700, exist_ok=True)
        self.assertTrue(teacher_state.write_switch(root_b, False))
        prepared = default_enrollment.prepare(project_b, built_b.state, install_b, lease_fd=-1)
        self.assertEqual(prepared['status'], 'selected', prepared)
        self.write(root_b / 'laya-inference-manifest.json',
                   {str(self.runtime_file): [[], inference_identity.file_sha(self.runtime_file)]})
        (root_b / teacher_state.SWITCH_NAME).unlink()
        enabled = enable.run(root_b, project_b, host='claude', host_version=self.version, install_id=install_b)
        self.assertEqual(enabled['status'], 'enabled', enabled)
        if not (root_b / teacher_state.STATE_NAME).exists():
            self.assertTrue(teacher_state.write_state(root_b, teacher_state.read_state(root_b)))
        edit_git_migration.record_fix_time(root_b, project_b)
        return proj_b, built_b, root_b

    def _capture_edit_in(self, fixture, state_dir, session: str, rel: str, text: str):
        fixture.write_note(rel, text)
        before = len(self._events_at(state_dir))
        code, _out, err = self._hook_for(Path(fixture.root).resolve(), 'posttool', edit_payload(session, rel, text))
        self.assertEqual(code, 0, err)
        from tests.support.case import wait_until
        found = wait_until(lambda: [
            row for row in self._events_at(state_dir)[before:]
            if row.get('event') == 'learning.capture' and row.get('session') == session
        ], timeout=60)
        self.assertEqual([row['outcome'] for row in found], ['stored'], found)
        # The capture's supervisor and worker have exited, one of each per capture so far.
        settled = self.children_exited()
        self.assertEqual(settled.get('learning-capture'), self.edits_a + self.edits_b, settled)
        self.assertEqual(settled.get('learning-capture-worker'), self.edits_a + self.edits_b, settled)

    def _events_at(self, state_dir: Path):
        path = Path(state_dir) / 'events.jsonl'
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]

    def _hook_for(self, project_dir: Path, command: str, payload: dict):
        return self.run_child(
            ['bash', str(ROOT / 'hooks/run-hook'), command, 'claude'],
            stdin=json.dumps({'cwd': str(project_dir), **payload}),
            patched=True,
        )

    def capture_a(self):
        self.edits_a += 1
        self._capture_edit_in(
            self.fixture, self.state, f'gs-a-{self.edits_a:04d}',
            f'notes/pond-{self.edits_a:04d}.md', _heron_edit(self.edits_a),
        )

    def capture_b(self):
        self.edits_b += 1
        self._capture_edit_in(
            self.proj_b, self.built_b.state, f'gs-b-{self.edits_b:04d}',
            f'notes/ridge-{self.edits_b:04d}.md', _fox_edit(self.edits_b),
        )

    def run_project(self, project_root: Path):
        out = io.StringIO()
        with redirect_stdout(out):
            code = shared.main(['run-project', str(project_root)])
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def verifier(self, *, fail_prepare=None, fail_activate=None):
        def call(command, row, policy):
            del policy
            self.verify_calls.append((command, row['cycle_id']))
            if command == 'prepare' and fail_prepare is not None:
                return {'status': fail_prepare}
            if command == 'activate' and fail_activate is not None:
                return {'status': fail_activate}
            return {'status': 'prepared' if command == 'prepare' else 'activated', 'token': row['apply_id']}
        return call

    def run_global(self, *, now, force_check=False, ready=True, fail_train=False,
                   fail_prepare=None, fail_activate=None, queue=None, fault=lambda _: None):
        probe = lambda _pol: dict(READY if ready else BUSY, observed_at_mono=time.monotonic())
        coord = runtime_api.coordinator()
        return global_selector.run_cycle(
            now=now,
            force_check=force_check,
            trainer_factory=lambda _pol: _RecordingTrainer(self.train_calls, fail=fail_train),
            load_verifier=self.verifier(fail_prepare=fail_prepare, fail_activate=fail_activate),
            resource_probe=probe,
            coordinator=coord,
            queue=queue,
            fault=fault,
        )

    def _published_pool(self, project_fixture, card_rel: str, _body: str):
        wiki = Path(project_fixture.wiki) / card_rel
        text = wiki.read_text(encoding='utf-8')
        import hashlib
        sha = hashlib.sha256(text.encode('utf-8')).hexdigest()
        return [{
            'path': f'{project_fixture.wiki_name}/{card_rel}',
            'hash': sha,
            'body': text,
            'generation': 'gen-1',
            'scope': 'scope-' + project_fixture.name,
        }]


class GlobalSelectorIntegrationTests(_TwoProjectGlobalFixture):
    def test_one_case_trigger_three_hour_cadence_and_display_name(self):
        # 1) Real writer captures 1 edit in Project A, teacher labels 1 gold, hands off to global selector.
        self.capture_a()
        worker_a = self.run_project(self.project)
        self.assertEqual(worker_a['teacher']['outcomes'], ['gold'])
        self.assertEqual(worker_a['cycle']['status'], 'global_selector_scheduled')
        # Per-project policy keeps batchMin >= 2 for 1.x coexistence.
        self.assertGreaterEqual(shared._policy(self.root)['batchMin'], 2)

        # 2) WakeQueue accepts 3-hour delay (10800s) and rejects above ceiling.
        queue = runtime_api.wake_queue()
        groot = global_selector.global_root(create=True)
        self.assertEqual(queue.offer(rules.WAKE_KIND, str(groot), now=1796300000.0, delay=10800), 'queued')
        with self.assertRaisesRegex(ValueError, 'invalid_wake_delay'):
            queue.offer(rules.WAKE_KIND, str(groot), now=1796300000.0, delay=10801)

        # 3) Busy / non-idle resource check defers for 3 hours without training.
        t0 = 1796315400.0  # 2026-12-03T16:30:00+00:00 (2026-12-04 KST)
        deferred = self.run_global(now=t0, ready=False, queue=queue)
        self.assertEqual(deferred['status'], 'deferred_resource')
        self.assertEqual(deferred['freshGold'], 1)
        self.assertEqual(len(self.train_calls), 0)

        # 4) Checking before 3 hours waits without training.
        waiting = self.run_global(now=t0 + 3600.0, ready=True, queue=queue)
        self.assertEqual(waiting['status'], 'waiting_interval')
        self.assertEqual(waiting['retryInSeconds'], 7200.0)
        self.assertEqual(len(self.train_calls), 0)

        # 5) At +3 hours when idle/ready: trains on the 1 gold case, verifies load, switches atomically.
        t1 = t0 + 10800.0  # 2026-12-03T19:30:00+00:00 (2026-12-04 KST)
        applied = self.run_global(now=t1, ready=True, queue=queue)
        self.assertEqual(applied['status'], 'applied', applied)
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.train_calls[0]['count'], 1)
        self.assertEqual(applied['completedAt'], '2026-12-03T19:30:00+00:00')
        self.assertIsNotNone(rules.CYCLE_RE.fullmatch(applied['cycle_id']))
        # Date display uses local timezone without mutating internal artifact identity.
        kst = timezone(timedelta(hours=9))
        self.assertEqual(
            rules.format_model_display_name(applied['cycle_id'], applied['completedAt'], tz=kst),
            f"{applied['cycle_id']} (2026-12-04)",
        )
        self.assertEqual(
            rules.format_model_display_name(applied['cycle_id'], applied['completedAt'], tz=timezone.utc),
            f"{applied['cycle_id']} (2026-12-03)",
        )
        # Inspection API exposes global selector, completedAt, displayName, and policy read-only.
        ginfo = learning_api.inspect_project(global_only=True, tz=kst)
        self.assertEqual(ginfo['status'], 'read')
        self.assertEqual(ginfo['policy'], {'minFreshGold': 1, 'checkIntervalSeconds': 10800, 'idleRequired': True})
        self.assertEqual(ginfo['active']['cycle_id'], applied['cycle_id'])
        self.assertEqual(ginfo['active']['completedAt'], '2026-12-03T19:30:00+00:00')
        self.assertEqual(ginfo['active']['displayName'], f"{applied['cycle_id']} (2026-12-04)")
        pinfo = learning_api.inspect_project(self.project)
        self.assertEqual(pinfo['profileKind'], 'default-teacher')
        self.assertEqual(pinfo['selectorScope'], 'global')
        self.assertFalse(pinfo['manualSelectionAllowed'])
        self.assertEqual(pinfo['pointers']['global']['cycle_id'], applied['cycle_id'])
        self.assertEqual(pinfo['pointers']['effective']['cycle_id'], applied['cycle_id'])
        self.assertEqual(pinfo['pointers']['active']['cycle_id'], 'base')
        # Per-project manual model selection is restricted to explicit/synthetic paths.
        from memvane.learning.context_learning import manual_selection
        models = manual_selection.models(self.project)
        self.assertEqual((models['status'], models['reason'], models['choices']),
                         ('global_managed', 'global_selector_managed', []))
        selected = manual_selection.select(self.project, 'base', expected_revision='0' * 64)
        self.assertEqual(selected, {'status': 'unavailable', 'reason': 'global_selector_managed'})

    def test_two_projects_contribute_single_model_and_preserve_recall_candidate_boundary(self):
        # Project A adds 1 gold -> trains G1; Project B adds 1 gold -> trains G2 combining A + B.
        self.capture_a()
        self.run_project(self.project)
        t0 = 1796320000.0
        g1 = self.run_global(now=t0)
        self.assertEqual(g1['status'], 'applied', g1)

        project_b = Path(self.proj_b.root).resolve()
        self.capture_b()
        worker_b = self.run_project(project_b)
        self.assertEqual(worker_b['teacher']['outcomes'], ['gold'])
        self.assertEqual(worker_b['cycle']['status'], 'global_selector_scheduled')

        g2 = self.run_global(now=t0 + 10800.0)
        self.assertEqual(g2['status'], 'applied', g2)
        self.assertEqual(g2['contributingProjects'], sorted([str(self.project), str(project_b)]))
        self.assertEqual(g2['caseCount'], 2)

        # Both projects resolve to the exact same single active global model; per-project pointers stay at base (1.x).
        cfg_a = settings_api.find_project_config(str(self.project))['config']
        cfg_b = settings_api.find_project_config(str(project_b))['config']
        ptr_a = global_selector.active_for_project(self.root, cfg_a, self.project)
        ptr_b = global_selector.active_for_project(self.root_b, cfg_b, project_b)
        self.assertEqual(ptr_a['artifact_sha256'], g2['artifactSha256'])
        self.assertEqual(ptr_b['artifact_sha256'], g2['artifactSha256'])
        self.assertEqual(json.loads((self.root / 'active-checkpoint.json').read_text())['cycle_id'], 'base')
        self.assertEqual(json.loads((self.root_b / 'active-checkpoint.json').read_text())['cycle_id'], 'base')

        # Recall candidate boundary: Project A only scores A's cards; Project B only scores B's cards.
        seen_calls = []

        def fake_choose(state, prompt, rows, *, pointer_name, **kwargs):
            del prompt, kwargs
            seen_calls.append((Path(state), pointer_name, [r['id'] for r in rows]))
            return [rows[0]['id']], 'selected', {'model_version': g2['cycle_id'], 'model_scope': 'global'}

        pool_a = self._published_pool(self.fixture, 'heron.md', 'heron')
        pool_b = self._published_pool(self.proj_b, 'fox.md', 'fox')
        with mock.patch.object(live_select, 'choose', side_effect=fake_choose):
            res_a = selection_read.select_published(
                pool_a, prompt='emerald heron marker', config=cfg_a, project_root=self.project,
                wiki_names=(self.fixture.wiki_name,), scope_id='scope-fixture',
            )
            res_b = selection_read.select_published(
                pool_b, prompt='cobalt fox marker', config=cfg_b, project_root=project_b,
                wiki_names=(self.proj_b.wiki_name,), scope_id='scope-fixture-b',
            )
        self.assertEqual(res_a['reason'], 'selected')
        self.assertEqual(res_b['reason'], 'selected')
        self.assertEqual(seen_calls[0][1], rules.GLOBAL_POINTER_TOKEN)
        self.assertEqual(seen_calls[1][1], rules.GLOBAL_POINTER_TOKEN)
        self.assertEqual(seen_calls[0][2], [f'{self.fixture.wiki_name}/heron.md'])
        self.assertEqual(seen_calls[1][2], [f'{self.proj_b.wiki_name}/fox.md'])
        self.assertNotIn('fox.md', json.dumps(res_a['final_results']))
        self.assertNotIn('heron.md', json.dumps(res_b['final_results']))

    def test_rerun_without_new_gold_does_not_retrain(self):
        self.capture_a()
        self.run_project(self.project)
        t0 = 1796330000.0
        first = self.run_global(now=t0)
        self.assertEqual(first['status'], 'applied')
        self.assertEqual(len(self.train_calls), 1)

        # Re-running after 3 hours or with force_check does not retrain when no fresh gold exists.
        second = self.run_global(now=t0 + 10800.0, force_check=True)
        self.assertEqual(second['status'], 'no_new_gold')
        self.assertEqual(second['freshGold'], 0)
        self.assertEqual(len(self.train_calls), 1)
        scheduled = global_selector.schedule_if_needed(now=t0 + 10800.0)
        self.assertEqual(scheduled['status'], 'no_new_gold')

    def test_concurrency_locks_and_crash_recovery_at_each_boundary(self):
        self.capture_a()
        self.run_project(self.project)
        t0 = 1796340000.0
        groot = global_selector.global_root(create=True)

        # 1) Concurrency: global-selector.lock held -> immediate busy without training.
        lock_fd = runtime_api.coordination_lock(groot / 'global-selector.lock')
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_global(now=t0)['status'], 'busy')
            self.assertEqual(len(self.train_calls), 0)
        finally:
            os.close(lock_fd)

        # 2) Crash after training before switch: resumes directly to switch without retraining.
        def stop_at(stage):
            def hook(reached):
                if reached == stage:
                    raise _FaultStop(stage)
            return hook

        with self.assertRaises(_FaultStop):
            self.run_global(now=t0, fault=stop_at('trained'))
        self.assertEqual(len(self.train_calls), 1)
        self.assertIsNone(global_apply.readable(groot))

        # 3) Crash at 'prepared' (before pointer write): active pointer still absent; resumes without retraining.
        with self.assertRaises(_FaultStop):
            self.run_global(now=t0 + 10, fault=stop_at('prepared'))
        self.assertEqual(len(self.train_calls), 1)
        self.assertIsNone(global_apply.readable(groot))

        # 4) Crash after 'pointer_written' (before 'activated'): readable refuses half-committed pointer!
        with self.assertRaises(_FaultStop):
            self.run_global(now=t0 + 20, fault=stop_at('pointer_written'))
        self.assertEqual(len(self.train_calls), 1)
        with self.assertRaisesRegex(ValueError, 'global_activation_pending'):
            global_apply.readable(groot)

        # 5) Recovery pass completes activation without retraining!
        recovered = self.run_global(now=t0 + 30)
        self.assertEqual(recovered['status'], 'applied', recovered)
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(global_apply.readable(groot)['cycle_id'], recovered['cycle_id'])

        # 6) Uncertain partial artifact from a crashed mid-training attempt is quarantined cleanly.
        self.capture_b()
        self.run_project(Path(self.proj_b.root).resolve())
        projects = global_selector.eligible_projects()
        cases = global_selector.collect_gold_cases(projects)
        batch, _fresh = rules.select_training_batch(cases, global_selector._consumed_keys(groot))
        ev_sha = rules.sha256_json([(item['evidence_key'], item['input_sha256']) for item in batch])
        next_cycle = rules.CYCLE_PREFIX + rules.sha256_json([projects[0]['family'], ev_sha])[:20]
        cycle_dir = groot / 'cycles' / next_cycle
        cycle_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        partial = cycle_dir / 'candidate.artifact'
        partial.write_bytes(b'partial-unverified-bytes')
        partial.chmod(0o600)

        done = self.run_global(now=t0 + 10830.0)
        self.assertEqual(done['status'], 'applied', done)
        self.assertEqual(len(list(cycle_dir.glob('candidate.artifact.uncertain-*'))), 1)

    @fresh_home  # It restores an install.
    def test_project_detachment_opt_out_and_source_revocation(self):
        project_b = Path(self.proj_b.root).resolve()
        self.capture_a()
        self.run_project(self.project)
        t0 = 1796350000.0
        g1 = self.run_global(now=t0)
        self.assertEqual(g1['status'], 'applied')
        groot = global_selector.global_root(create=False)

        # 1) Pre-switch detachment: Project B detaches right before atomic switch -> rejected, G1 kept!
        self.capture_b()
        self.run_project(project_b)

        def detach_b_at_prepared(stage):
            if stage == 'prepared':
                restored = self.built_b.restore()
                self.assertEqual(restored['status'], 'released', restored)

        blocked = self.run_global(now=t0 + 10800.0, fault=detach_b_at_prepared)
        self.assertEqual(blocked['status'], 'apply_blocked', blocked)
        self.assertEqual(blocked['reason'], 'global_contributor_revoked')
        # Incumbent G1 remains active and readable!
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g1['cycle_id'])

        # Project B is now detached: excluded from eligible projects and cannot read global selector.
        cfg_b = settings_api.find_project_config(str(project_b))['config']
        self.assertEqual([str(p['project']) for p in global_selector.eligible_projects()], [str(self.project)])

        # 2) Project A still uses G1, and when Project A adds new gold, next model trains ONLY with A.
        cfg_a = settings_api.find_project_config(str(self.project))['config']
        self.assertEqual(global_selector.active_for_project(self.root, cfg_a, self.project)['cycle_id'], g1['cycle_id'])
        self.capture_a()
        self.run_project(self.project)
        g2 = self.run_global(now=t0 + 21600.0)
        self.assertEqual(g2['status'], 'applied', g2)
        self.assertEqual(g2['contributingProjects'], [str(self.project)])
        self.assertNotIn(str(project_b), g2['contributingProjects'])

        # 3) Source revocation via tombstone in Project A's private learning.sqlite3 blocks pre-switch!
        self.capture_a()
        self.run_project(self.project)
        with shared._db(self.root) as db:
            latest_rid = db.execute("SELECT request_id FROM cases ORDER BY captured_at DESC LIMIT 1").fetchone()[0]
        from memvane.learning.context_learning.seam import _private_state
        priv = _private_state(cfg_a, self.project, create=False)

        def tombstone_at_prepared(stage):
            if stage == 'prepared':
                from memvane.learning.context_learning import store
                with store.database(priv) as pdb:
                    pdb.execute("INSERT OR IGNORE INTO tombstones(request_id) VALUES (?)", (latest_rid,))

        revoked = self.run_global(now=t0 + 32400.0, fault=tombstone_at_prepared)
        self.assertEqual(revoked['status'], 'apply_blocked', revoked)
        self.assertEqual(revoked['reason'], 'global_contributor_revoked')
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g2['cycle_id'])

        # 4) Learning opt-out removes project from eligible contributors and global recall.
        raw_settings = json.loads(self.settings.read_text(encoding='utf-8'))
        raw_settings.setdefault('contextLearning', {})['capture'] = False
        _atomic_json(self.settings, raw_settings)
        self.assertEqual(global_selector.eligible_projects(), [])
        cfg_a_off = settings_api.find_project_config(str(self.project))['config']
        self.assertIsNone(global_selector.active_for_project(self.root, cfg_a_off, self.project))
        del cfg_b

    def test_load_failure_keeps_incumbent_and_recall_falls_back_cleanly(self):
        # Activate G1 first.
        self.capture_a()
        self.run_project(self.project)
        t0 = 1796360000.0
        g1 = self.run_global(now=t0)
        self.assertEqual(g1['status'], 'applied')
        groot = global_selector.global_root(create=False)

        # 1) Load failure during prepare (tested via real GenerationEngine.prepare failing _load!)
        def failing_load(_job):
            raise ValueError('head_artifact_keys_mismatch')

        engine = inference_service.GenerationEngine(
            load=failing_load,
            admission=lambda *a, **k: ({'microbatchSize': 1}, {'available_mib': 8000}),
            rss=lambda: 100.0,
        )
        engine.active = (('rt', 'bm', 'view', g1['artifactSha256']), object())
        engine.footprint_mib = 256
        with self.assertRaises(Exception) as caught:
            engine.prepare(
                {'apply_id': 'a' * 32, 'namespace': 'ns',
                 'family': ('rt', 'bm', 'view'),
                 'generation': ('rt', 'bm', 'view', '1' * 64),
                 'expected_old': ('rt', 'bm', 'view', g1['artifactSha256']),
                 'policy': {'maxRssMib': 4096}, 'deadline': time.monotonic() + 10},
                cancelled=lambda: False, revalidate=lambda: {},
            )
        self.assertEqual(getattr(caught.exception, 'code', None), 'replacement_failed')
        # Engine keeps the incumbent active model untouched on replacement load failure!
        self.assertEqual(engine.active[0][-1], g1['artifactSha256'])

        # 2) End-to-end global cycle when load verifier reports load_failed -> incumbent G1 stays active!
        self.capture_b()
        self.run_project(Path(self.proj_b.root).resolve())
        failed = self.run_global(now=t0 + 10800.0, fail_prepare='load_failed')
        self.assertEqual(failed['status'], 'apply_blocked', failed)
        self.assertEqual(failed['reason'], 'load_failed')
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g1['cycle_id'])
        # Re-running same blocked batch does not spin-loop retraining.
        calls_before = len(self.train_calls)
        again = self.run_global(now=t0 + 21600.0)
        self.assertEqual(again['status'], 'blocked')
        self.assertEqual(len(self.train_calls), calls_before)

        # 3) Recall fallback: when global pointer choose fails (load_failed), select_published falls back to project pointer!
        cfg_a = settings_api.find_project_config(str(self.project))['config']
        pool_a = self._published_pool(self.fixture, 'heron.md', 'heron')
        pointers_tried = []

        def fallback_choose(state, prompt, rows, *, pointer_name, **kwargs):
            del state, prompt, kwargs
            pointers_tried.append(pointer_name)
            if pointer_name == rules.GLOBAL_POINTER_TOKEN:
                return None, 'load_failed', {}
            return [rows[0]['id']], 'selected', {'model_version': 'base'}

        with mock.patch.object(live_select, 'choose', side_effect=fallback_choose):
            res = selection_read.select_published(
                pool_a, prompt='emerald heron marker', config=cfg_a, project_root=self.project,
                wiki_names=(self.fixture.wiki_name,), scope_id='scope-fixture',
            )
        self.assertEqual(pointers_tried, [rules.GLOBAL_POINTER_TOKEN, 'active-checkpoint.json'])
        self.assertEqual(res['reason'], 'selected')
        self.assertEqual(len(res['final_results']), 1)

        # 4) Corrupted global artifact on disk makes active_for_project return None -> falls back directly to project pointer!
        artifact = Path(g1['artifactSha256'] and global_apply.read_pointer(groot)['artifact_path'])
        artifact.write_bytes(b'corrupted-bytes')
        self.assertIsNone(global_selector.active_for_project(self.root, cfg_a, self.project))
        pointers_tried.clear()
        with mock.patch.object(live_select, 'choose', side_effect=fallback_choose):
            res2 = selection_read.select_published(
                pool_a, prompt='emerald heron marker', config=cfg_a, project_root=self.project,
                wiki_names=(self.fixture.wiki_name,), scope_id='scope-fixture',
            )
        self.assertEqual(pointers_tried, ['active-checkpoint.json'])
        self.assertEqual(res2['reason'], 'selected')

    @fresh_home  # Its opt-out replaces the project settings file.
    def test_post_commit_recovery_incumbent_preservation_and_opt_out_parity(self):
        # 1) Activate G1 first.
        self.capture_a()
        self.run_project(self.project)
        t0 = 1796370000.0
        g1 = self.run_global(now=t0)
        self.assertEqual(g1['status'], 'applied')
        groot = global_selector.global_root(create=False)

        # 2) Replacement activation failure keeps incumbent G1 readable during retries,
        #    returns apply_deferred (wake NOT ACKed), and restores G1 on disk at FAILURE_LIMIT.
        self.capture_b()
        self.run_project(Path(self.proj_b.root).resolve())
        first_fail = self.run_global(now=t0 + 10800.0, fail_activate='apply_activation_failed')
        self.assertEqual(first_fail['status'], 'apply_deferred', first_fail)
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g1['cycle_id'])
        # Drive to FAILURE_LIMIT -> cleanly rolls back pointer on disk to G1 and rejects candidate.
        res = first_fail
        for step in range(2, global_apply.FAILURE_LIMIT + 1):
            res = self.run_global(now=t0 + 10800.0 + step, fail_activate='apply_activation_failed')
        self.assertEqual(res['status'], 'apply_blocked', res)
        self.assertEqual(global_apply.read_pointer(groot)['cycle_id'], g1['cycle_id'])
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g1['cycle_id'])

        # 3) Crash right at 'activated' (before global_consumption write) -> recovery reconciles
        #    consumption idempotently and does NOT retrain!
        self.capture_a()
        self.run_project(self.project)
        calls_before = len(self.train_calls)

        def stop_at_activated(stage):
            if stage == 'activated':
                raise _FaultStop(stage)

        with self.assertRaises(_FaultStop):
            self.run_global(now=t0 + 21600.0, fault=stop_at_activated)
        self.assertEqual(len(self.train_calls), calls_before + 1)
        reconciled = self.run_global(now=t0 + 21610.0)
        self.assertEqual(reconciled['status'], 'no_new_gold', reconciled)
        self.assertEqual(len(self.train_calls), calls_before + 1)
        g2_id = global_apply.readable(groot)['cycle_id']
        self.assertNotEqual(g2_id, g1['cycle_id'])

        # 4) Crash right after train.json receipt exists (before global_cycles.status='trained'):
        #    recovery reuses artifact without hitting result_exists or retraining!
        self.capture_b()
        self.run_project(Path(self.proj_b.root).resolve())
        projects = global_selector.eligible_projects()
        cases = global_selector.collect_gold_cases(projects)
        batch, _fresh = rules.select_training_batch(cases, global_selector._consumed_keys(groot))
        ev_sha = rules.sha256_json([(item['evidence_key'], item['input_sha256']) for item in batch])
        next_cid = rules.CYCLE_PREFIX + rules.sha256_json([projects[0]['family'], ev_sha])[:20]
        cdir = groot / 'cycles' / next_cid
        cdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (cdir / 'candidate.artifact').write_bytes(b'recovered-from-receipt-artifact')
        (cdir / 'candidate.artifact').chmod(0o600)
        _atomic_json(cdir / 'train.json', {'schema_version': 1, 'status': 'trained'})
        calls_before = len(self.train_calls)
        reused = self.run_global(now=t0 + 32400.0)
        self.assertEqual(reused['status'], 'applied', reused)
        self.assertEqual(reused['cycle_id'], next_cid)
        self.assertEqual(len(self.train_calls), calls_before)

        # 5) sharedLearning.globalSelector=False survives settings normalization and blocks
        #    both Recall eligibility and IPC read_request_pointer!
        raw_settings = json.loads(self.settings.read_text(encoding='utf-8'))
        raw_settings.setdefault('sharedLearning', {})['globalSelector'] = False
        _atomic_json(self.settings, raw_settings)
        cfg_a_opt_out = settings_api.find_project_config(str(self.project))['config']
        self.assertIs(cfg_a_opt_out.get('sharedLearning', {}).get('globalSelector'), False)
        self.assertIsNone(global_selector.active_for_project(self.root, cfg_a_opt_out, self.project))
        inspected_opt_out = learning_api.inspect_project(self.project)
        self.assertEqual(inspected_opt_out['selectorScope'], 'disabled')
        self.assertEqual(inspected_opt_out['selectorReason'], 'profile_settings_changed')
        self.assertFalse(inspected_opt_out['manualSelectionAllowed'])
        self.assertIsNone(inspected_opt_out['pointers']['effective'])
        with self.assertRaises(Exception) as ipc_exc:
            global_apply.read_request_pointer(self.root, rules.GLOBAL_POINTER_TOKEN)
        self.assertEqual(getattr(ipc_exc.exception, 'code', None), 'request_changed')

    @fresh_home  # It restores an install.
    def test_p1_restore_serialization_reverse_lock_and_post_publish_retention(self):
        from memvane.journal import api as journal_api
        # 1) Activate G1, then attempt official restore during G2's activated journal publish:
        #    shared reader_lifetime lease blocks restore with reader_lifetime_busy (same lock as v1.1.11).
        self.capture_a()
        self.run_project(self.project)
        self.capture_b()
        self.run_project(Path(self.proj_b.root).resolve())
        original_put = global_apply.put_private
        restore_errors = []

        def contend_during_activated(path, row):
            if Path(path).name == rules.APPLY_JOURNAL and row.get('phase') == 'activated':
                try:
                    self.built_b.restore()
                except ValueError as exc:
                    restore_errors.append(str(exc))
            return original_put(path, row)

        with mock.patch.object(global_apply, 'put_private', side_effect=contend_during_activated):
            g1 = self.run_global(now=1796380000.0)
        self.assertEqual(g1['status'], 'applied', g1)
        self.assertEqual(restore_errors, ['reader_lifetime_busy'])
        groot = global_selector.global_root(create=False)
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g1['cycle_id'])

        # 2) Reverse order: an in-progress restore holding reader_lifetime(exclusive=True) defers
        #    global publish without deadlocking and keeps incumbent G1 intact.
        self.capture_a()
        self.run_project(self.project)
        with journal_api.reader_lifetime(self.built.install_id, exclusive=True):
            deferred = self.run_global(now=1796390800.0)
        self.assertEqual(deferred['status'], 'apply_deferred', deferred)
        self.assertEqual(deferred['reason'], 'global_contributor_busy')
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g1['cycle_id'])

        # 3) Normal completed restore AFTER publication succeeds and keeps the active global model G1.
        self.assertEqual(self.built_b.restore()['status'], 'released')
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g1['cycle_id'])

    @fresh_home  # It restores an install.
    def test_p2_rotation_pending_recovery_remainder_wake_and_effective_parity(self):
        from memvane.learning.context_learning import case_rotation, project_scope
        # 1) Globally consumed gold becomes rotatable beyond WINDOW while preserving recent replay.
        for _ in range(2):
            self.capture_a()
            self.run_project(self.project)
        g1 = self.run_global(now=1796400000.0)
        self.assertEqual(g1['status'], 'applied', g1)
        with mock.patch.object(case_rotation, 'WINDOW', 1):
            rot = case_rotation.rotate(self.root, self.project, project_scope._envelope(self.root), limit=1)
        self.assertEqual((rot['status'], rot['count'], rot['caseRows'], rot['protected']),
                         ('deleted', 1, 1, 1))

        # 2) Disabling capture makes inspect_project match active_for_project (None / disabled).
        raw = json.loads(self.settings.read_text(encoding='utf-8'))
        raw['contextLearning']['capture'] = False
        _atomic_json(self.settings, raw)
        inspected = learning_api.inspect_project(self.project)
        self.assertEqual(inspected['selectorScope'], 'disabled')
        self.assertEqual(inspected['selectorReason'], 'profile_settings_changed')
        self.assertIsNone(inspected['pointers']['effective'])
        self.assertIsNone(global_selector.active_for_project(self.root, None, self.project))
        raw['contextLearning']['capture'] = True
        _atomic_json(self.settings, raw)

        # 3) 129 fresh cases schedule a follow-up 3h wake for the remainder.
        many = [dict(evidence_key=f'ev-{i}', project_root='p', request_id=f'r-{i}', captured_at=i)
                for i in range(rules.MAX_TRAIN_BATCH + 1)]
        batch, fresh = rules.select_training_batch(many, set())
        queue = mock.Mock()
        res = {'status': 'applied'}
        global_selector._schedule_remaining_fresh(Path('/unused'), batch, fresh, res, queue)
        self.assertEqual((len(batch), len(fresh), res.get('remainingFreshGold')), (128, 129, 1))
        self.assertEqual(queue.offer.call_count, 1)

        # 4) Crash after replacement pointer write + detach all projects -> restores incumbent G1
        #    and closes pending journal cleanly; wake ACKs.
        self.capture_a()
        self.run_project(self.project)

        def stop_after_pointer(stage):
            if stage == 'pointer_written':
                raise _FaultStop(stage)

        with self.assertRaises(_FaultStop):
            self.run_global(now=1796410800.0, fault=stop_after_pointer)
        groot = global_selector.global_root(create=False)
        self.assertIsNotNone(global_apply.inspect_global_state(groot)['pending'])
        # Pending global apply journal protects its referenced gold cases from rotation.
        with mock.patch.object(case_rotation, 'WINDOW', 1):
            protected_rot = case_rotation.rotate(self.root, self.project, project_scope._envelope(self.root), limit=1)
        self.assertEqual(protected_rot['status'], 'nothing_closed')
        self.built.restore()
        self.built_b.restore()
        recovered = self.run_global(now=1796410900.0)
        self.assertEqual(recovered['status'], 'apply_blocked', recovered)
        self.assertEqual(recovered['reason'], 'global_contributor_revoked')
        self.assertIsNone(global_apply.inspect_global_state(groot)['pending'])
        self.assertEqual(global_apply.readable(groot)['cycle_id'], g1['cycle_id'])
        self.assertTrue(global_selector.run_wake({}))

    @fresh_home  # It restores an install.
    def test_rereview_final_lock_defer_resume_and_real_restore_rejection(self):
        from contextlib import ExitStack
        from memvane.journal import api as journal_api

        # 1) Transient exclusive reader_lifetime at final publish defers (not permanent block),
        #    run_wake returns False so the wake is not ACKed, and once released the same candidate resumes.
        self.capture_a()
        self.run_project(self.project)
        groot = global_selector.global_root(create=True)
        queue = runtime_api.wake_queue(self.runtime)
        queue.offer(rules.WAKE_KIND, str(groot), now=1796500000.0)
        real_run = global_selector.run_cycle
        seen = []
        with ExitStack() as stack:
            def contend(stage):
                if stage == 'service_activated':
                    stack.enter_context(journal_api.reader_lifetime(self.built.install_id, exclusive=True))

            def dispatch():
                with mock.patch.object(global_selector, 'run_cycle', new=real_run):
                    res = self.run_global(now=1796500000.0, fault=contend, queue=queue)
                seen.append(res)
                return res

            with mock.patch.object(global_selector, 'run_cycle', side_effect=dispatch):
                acked = global_selector.run_wake({})
        self.assertFalse(acked)
        self.assertEqual(len(queue.pending()), 1)
        self.assertEqual((seen[0]['status'], seen[0]['reason']), ('apply_deferred', 'global_contributor_busy'))
        self.assertEqual(global_apply.read_journal(groot)['phase'], 'pointer_committed')
        resumed = self.run_global(now=1796500010.0)
        self.assertEqual(resumed['status'], 'applied', resumed)
        self.assertEqual(resumed['cycle_id'], seen[0]['cycle_id'])
        self.assertEqual(global_apply.readable(groot)['cycle_id'], resumed['cycle_id'])

        # 2) If exclusive lock belonged to a real restore that completes, resume rejects & keeps incumbent.
        self.capture_b()
        self.run_project(Path(self.proj_b.root).resolve())
        with ExitStack() as stack:
            def contend_b(stage):
                if stage == 'service_activated':
                    stack.enter_context(journal_api.reader_lifetime(self.built_b.install_id, exclusive=True))
            deferred = self.run_global(now=1796510810.0, fault=contend_b)
        self.assertEqual((deferred['status'], deferred['reason']), ('apply_deferred', 'global_contributor_busy'), deferred)
        self.assertEqual(global_apply.readable(groot)['cycle_id'], resumed['cycle_id'])
        self.assertEqual(self.built_b.restore()['status'], 'released')
        rejected = self.run_global(now=1796510820.0)
        self.assertEqual((rejected['status'], rejected['reason']), ('apply_blocked', 'global_contributor_revoked'))
        self.assertEqual(global_apply.read_journal(groot)['phase'], 'rejected')
        self.assertEqual(global_apply.readable(groot)['cycle_id'], resumed['cycle_id'])

    def test_rereview_resumed_wake_model_change_parity_and_superseded_rotation(self):
        import functools
        from memvane.learning.context_learning import adapter, case_rotation, project_scope, selection_read

        # 1) Interrupted publish resume schedules the same remainingFreshGold + single 3h delayed wake
        #    and bumps the running SQLite wake revision so revision-scoped ACK preserves it.
        for _ in range(3):
            self.capture_a()
        self.run_project(self.project)
        groot = global_selector.global_root(create=True)
        queue = runtime_api.wake_queue(self.runtime)
        queue.offer(rules.WAKE_KIND, str(groot), now=1796600000.0)
        real_select = rules.select_training_batch
        real_offer = queue.offer

        def stop_ptr(stage):
            if stage == 'pointer_written':
                raise _FaultStop(stage)

        with mock.patch.object(rules, 'select_training_batch', wraps=functools.partial(real_select, maximum=2)):
            with self.assertRaises(_FaultStop):
                self.run_global(now=1796600000.0, fault=stop_ptr, queue=queue)
            # Already-scheduled re-offer while pending still leaves one single row.
            queue.offer(rules.WAKE_KIND, str(groot), now=1796600000.0)
            claimed = queue.pending()
            self.assertEqual(len(claimed), 1)
            with queue.connect() as db:
                db.execute("UPDATE wakes SET status='running' WHERE id=?", (claimed[0]['id'],))
            with mock.patch.object(queue, 'offer', side_effect=lambda *a, **kw: real_offer(*a, now=1796600001.0, **kw)):
                resumed = self.run_global(now=1796600001.0, queue=queue)
        self.assertEqual((resumed['status'], resumed.get('remainingFreshGold')), ('applied', 1))
        # Simulate drain's revision-scoped ACK: only the old claimed revision would be deleted.
        with queue.connect() as db:
            db.execute('DELETE FROM wakes WHERE id=? AND revision=?', (claimed[0]['id'], claimed[0]['revision']))
            db.execute("UPDATE wakes SET status='pending' WHERE id=?", (claimed[0]['id'],))
        pending_wakes = queue.pending()
        self.assertEqual([(r['kind'], r['due'], r['reason']) for r in pending_wakes],
                         [(rules.WAKE_KIND, 1796600001.0 + rules.CHECK_INTERVAL_SECONDS, 'delayed')])
        self.assertGreater(pending_wakes[0]['revision'], claimed[0]['revision'])

        # 2) Superseded trained job no longer pins consumed gold, while an unsuperseded trained job still protects it.
        def stop_trained(stage):
            if stage == 'trained':
                raise _FaultStop(stage)

        with self.assertRaises(_FaultStop):
            self.run_global(now=1796610801.0, fault=stop_trained)
        _, protected_before, _ = global_selector.rotation_membership(self.project)
        self.assertEqual(len(protected_before), 3)
        self.capture_a()
        self.run_project(self.project)
        winner = self.run_global(now=1796621601.0)
        self.assertEqual(winner['status'], 'applied', winner)
        consumed_after, protected_after, _ = global_selector.rotation_membership(self.project)
        self.assertEqual(len(consumed_after), 4)
        self.assertEqual(protected_after, set())
        with mock.patch.object(case_rotation, 'WINDOW', 1):
            rot = case_rotation.rotate(self.root, self.project, project_scope._envelope(self.root), limit=1)
        self.assertEqual((rot['status'], rot['count'], rot['protected']), ('deleted', 3, 1), rot)

        # 3) Modifying model bytes at the same path aligns Runtime effective pointer with Recall fallback
        #    and caches the computed identity across repeated dashboard reads until file stamps move.
        live = json.loads((self.root / 'live-selector.json').read_text(encoding='utf-8'))
        weight = Path(live['trainerArgv'][2]) / adapter.MODEL_FILES[0]
        weight.write_bytes(weight.read_bytes() + b'updated-local-model-bytes')
        with mock.patch.object(adapter, '_digest', wraps=adapter._digest) as hashed:
            inspected = learning_api.inspect_project(self.project)
            first_hashes = hashed.call_count
            inspected_again = learning_api.inspect_project(self.project)
            self.assertEqual(hashed.call_count, first_hashes)
        self.assertEqual(first_hashes, len(adapter.MODEL_FILES))
        self.assertEqual(inspected_again['selectorReason'], 'global_model_incompatible')
        self.assertIsNone(global_selector.active_for_project(self.root, None, self.project))
        self.assertEqual(selection_read._select_pointer(self.root, None, self.project), 'active-checkpoint.json')
        self.assertEqual(inspected['selectorScope'], 'project')
        self.assertEqual(inspected['selectorReason'], 'global_model_incompatible')
        self.assertEqual(inspected['pointers']['effective'], inspected['pointers']['active'])
        self.assertNotEqual((inspected['pointers']['effective'] or {}).get('cycle_id'), winner['cycle_id'])


if __name__ == '__main__':
    import unittest
    unittest.main()
