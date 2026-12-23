"""Released approval and gold writers feeding the current Selector."""
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.learning.context_learning.selector_heal import official_runtime
from tests.support.released_writer import ROOT, ReleasedWriter


def _ahead(case, step):
    """The version ``step`` patches above the release whose install ``case`` enabled.

    A world staged by a released writer, and its replay, counts from that
    writer's own version, so the upgrade it stages stays the one it was written for.
    """
    base = getattr(case, 'enabled_version', None)
    if base is None:
        from memvane.kernel import memvane_version
        tree = os.environ.get('GSEL_RELEASED_TREE')
        manifest = Path(tree) / 'plugin.json' if tree else Path(memvane_version.__file__).resolve().parents[2] / 'plugin.json'
        base = json.loads(manifest.read_text('utf-8'))['version']
    major, minor, patch_level = (int(part) for part in base.split('.'))
    return '%d.%d.%d' % (major, minor, patch_level + step)


def _repeat_activation(case):
    from memvane.learning import default_enrollment
    from memvane.learning.context_learning import global_selector, project_scope, selector_heal

    approval = case.root / project_scope.NAME
    before = approval.read_bytes(), approval.stat().st_ino
    lease = selector_heal._prepare_lease(None)
    try:
        for _ in range(2):
            result = default_enrollment.prepare(case.project, case.state, case.install_id, lease_fd=lease)
            case.assertEqual(result['status'], 'preserved')
    finally:
        os.close(lease)
    case.assertEqual((approval.read_bytes(), approval.stat().st_ino), before)
    member, = global_selector.eligible_projects(strict=True)
    case.assertEqual((member['project'], member['ns_root']), (case.project, case.root))


def _competing_approval(case):
    from memvane.learning import default_renewal as renewal, default_renewal_plan as plan
    from memvane.learning.context_learning import project_scope, selector_heal

    def renew():
        lease = selector_heal._prepare_lease(None)
        try:
            return renewal.renew(case.project, case.state, case.install_id, lease_fd=lease)
        finally:
            os.close(lease)

    original = renewal._read_targets(case.root)
    case.select(host='claude', version=_ahead(case, 2), marker='other-owner')
    case.assertEqual(renew()['status'], 'renewed')
    alternate = renewal._read_targets(case.root)
    case.assertNotEqual(alternate[project_scope.NAME], original[project_scope.NAME])
    _restore_approval_targets(case.root, original)

    case.select(host='claude', version=_ahead(case, 1), marker='interrupted-owner')
    approval = case.root / project_scope.NAME
    write = renewal._restore_bytes

    def race(path, raw, *, expected_sha256):
        if path == approval:
            case.assertNotEqual(raw, alternate[project_scope.NAME])
            write(path, alternate[project_scope.NAME], expected_sha256=expected_sha256)
        return write(path, raw, expected_sha256=expected_sha256)

    with patch.object(renewal, '_restore_bytes', side_effect=race):
        with case.assertRaisesRegex(ValueError, 'setup_recovery_configuration_changed'):
            renew()
    case.assertEqual(approval.read_bytes(), alternate[project_scope.NAME])
    return alternate


def _restore_approval_targets(root, targets):
    from memvane.learning import default_renewal as renewal, default_renewal_plan as plan

    for name, raw in targets.items():
        path = root / name
        current = path.read_bytes()
        if raw != current:
            renewal._restore_bytes(path, raw, expected_sha256=plan.sha(current))


def _stage_codex_inventory(case, action):
    from memvane.learning import default_renewal
    from memvane.learning.context_learning import host_inventory, selector_heal

    case.select(host='codex', version=_ahead(case, 1), marker='approved-codex')
    lease = selector_heal._prepare_lease(None)
    try:
        result = default_renewal.renew(case.project, case.state, case.install_id, lease_fd=lease)
        case.assertEqual(result['status'], 'renewed', result)
    finally:
        os.close(lease)
    if action in ('codex-stale', 'codex-unproved', 'codex-disabled', 'codex-source', 'codex-disabled-other'):
        with case.assertRaises(Interrupted):
            case.cycle(force_check=True, fault=case._stop_at('trained'))
    listing = case.listing(('codex',), case.home, case.project)
    executable = str((case.bin / 'codex').resolve())
    recorded = host_inventory.recorded('codex', 'project', case.home, case.project, executable,
                                       lambda _: listing, short_seconds=host_inventory.PROJECT_LISTING_SECONDS)
    case.assertEqual(recorded, listing)
    cache = host_inventory._read_cache(case.home, 'codex', 'project', case.project)
    case.assertEqual(cache['stamp'], host_inventory._records_stamp('codex', case.home, case.project, executable))
    result = {'listed': listing, 'prior_trains': len(case.train_calls)}
    if action == 'codex-disabled-other':
        case.version = _ahead(case, 1)
        case.add_second_project()
        case.edits_b = 0
        case.capture_b()
        other = Path(case.proj_b.root).resolve()
        captured = case.run_project(other)
        case.assertEqual(captured['teacher']['outcomes'], ['gold'])
        result['other_project'] = str(other)
    previous = case.running
    case.select(host='codex', version=_ahead(case, 2), marker='current-codex')
    if action == 'codex-stale':
        config = case.project / '.codex/config.toml'
        config.parent.mkdir(mode=0o700, exist_ok=True)
        config.write_text('# fixture record changed\n', encoding='utf8')
    shutil.rmtree(previous)
    case.assertNotEqual(cache['stamp'], host_inventory._records_stamp('codex', case.home, case.project, executable))
    result['removed'] = str(previous)
    return result


def _rewrite_same_evidence(case):
    import time
    from memvane.learning import default_renewal, default_renewal_plan as plan
    from memvane.learning.context_learning import host_inventory, project_scope

    approval = case.root / project_scope.NAME
    before = approval.read_bytes()
    now = time.time()
    cache = host_inventory._cache_path(case.home, 'claude', 'project', case.project)
    with patch.object(host_inventory.time, 'time', return_value=now):
        host_inventory.recorded('claude', 'project', case.home, case.project, str(case.bin / 'claude'),
                                lambda _: case.listing(('claude',), case.home, case.project),
                                short_seconds=host_inventory.PROJECT_LISTING_SECONDS)
    row = host_inventory._read_cache(case.home, 'claude', 'project', case.project)
    evidence = cache.read_bytes()
    for _ in range(2):
        default_renewal._restore_bytes(approval, before, expected_sha256=plan.sha(before))
        host_inventory._write_cache(case.home, 'claude', 'project', case.project, row)
    case.assertEqual(approval.read_bytes(), before)
    case.assertEqual(cache.read_bytes(), evidence)


def _renew_fixture(case, *, restore=False):
    from memvane.learning import default_renewal
    from memvane.learning.context_learning import selector_heal

    lease = selector_heal._prepare_lease(None)
    try:
        operation = default_renewal.restore_stopped if restore else default_renewal.renew
        return operation(case.project, case.state, case.install_id, lease_fd=lease)
    finally:
        os.close(lease)


def _interrupt_renewal(case, kind, boundary):
    from memvane.learning import default_renewal as renewal, project_learning_setup as setup
    from memvane.learning.context_learning import learning_profile

    fence = case.root / learning_profile.RENEWAL
    intent = setup._write
    target = renewal._restore_bytes

    def write_intent(path, row):
        if path == fence and boundary == 'before:intent':
            raise Interrupted()
        result = intent(path, row)
        if path == fence and boundary == 'after:intent':
            raise Interrupted()
        return result

    def write_target(path, raw, **kwargs):
        if boundary == 'before:' + path.name:
            raise Interrupted()
        result = target(path, raw, **kwargs)
        if boundary == 'after:' + path.name:
            raise Interrupted()
        return result

    def drop(_root):
        raise Interrupted()

    with patch.object(setup, '_write', side_effect=write_intent), \
            patch.object(renewal, '_restore_bytes', side_effect=write_target), \
            patch.object(renewal, '_drop', side_effect=drop if boundary == 'before:drop' else renewal._drop):
        with case.assertRaises(Interrupted):
            _renew_fixture(case, restore=(kind == 'restore'))


def _write_learning_settings(case, raw):
    from memvane.settings.api import settings_lock
    from memvane.ui.project_settings import _write_settings_atomic

    with settings_lock(case.project):
        _write_settings_atomic(case.project, raw)


def _stage_reapproval_settings(case, version):
    raw = json.loads((case.project / '.memvane/settings.json').read_text())
    _write_learning_settings(case, {**raw, 'skipPaths': ['fixture-build']})
    case.select(host='claude', version=version, marker='reapproval-settings')


def _stage_renewal_boundary(case, kind, boundary):
    from memvane.learning import default_renewal
    from memvane.learning.context_learning import project_scope

    config = json.loads((case.project / '.memvane/settings.json').read_text())
    previous = default_renewal._read_targets(case.root)
    approved = project_scope._envelope(case.root)
    version = approved['binding']['installations'][0]['version']
    major, minor, patch_version = version.split('.')
    next_version = '.'.join((major, minor, str(int(patch_version) + 1)))
    if kind == 'restore':
        with case.assertRaises(Interrupted):
            case.cycle(force_check=True, fault=case._stop_at('trained'))
    case.select(host='claude', version=next_version, marker='renewal-boundary')
    if kind == 'restore':
        _interrupt_renewal(case, 'publish', 'before:drop')
        _write_learning_settings(case, {**config, 'contextLearning': {
            **config.get('contextLearning', {}), 'capture': False}})
    _interrupt_renewal(case, kind, boundary)
    return {'previous': default_renewal._pack(previous), 'version': version,
            'next_version': next_version, 'settings': config, 'kind': kind, 'boundary': boundary}


def _request_renewal(case, now_ns, *, origin='global'):
    from memvane.learning import selector_maintenance as maintenance
    from memvane.runtime.api import sync_owner

    decision = maintenance._selected_route(case.project)
    with patch.object(maintenance.time, 'time_ns', return_value=now_ns), \
            patch.object(maintenance.subprocess, 'Popen') as spawn:
        with sync_owner(decision['storePath'], wait=True) as owner:
            status = maintenance._request_owned(decision, owner, force=False, origin=origin)['status']
        if status == 'spawned':
            spawn.assert_called_once()
            env = spawn.call_args.kwargs['env']
            with patch.dict(os.environ, {key: env[key] for key in (
                    'MEMVANE_SELECTOR_REQUEST_NS', 'MEMVANE_SELECTOR_REQUEST_ORIGIN')}):
                maintenance.run(case.project, force=True)
        else:
            spawn.assert_not_called()
    return status


def _account_request(case, now_ns, launches, *, interrupt_spawn=False, startup=False):
    from memvane.learning import selector_maintenance
    from memvane.learning.context_learning import global_selector_sweep
    from memvane.runtime import api as runtime
    spawn = selector_maintenance.subprocess.Popen

    def offer(kind, target, *, delay):
        if startup:
            case.assertEqual((kind, target), ('learning', str(case.project)))
            return {'status': 'queued'}  # The account timer must work without a project wake.
        return {'status': case.queue.offer(kind, target, delay=delay, now=case.now)}

    def detached(argv, **options):
        if 'selector-maintenance' not in argv:
            return spawn(argv, **options)
        launches.append(options['env'])
        if interrupt_spawn:
            raise Interrupted()

    with patch.object(selector_maintenance.time, 'time_ns', return_value=now_ns), \
            patch.object(selector_maintenance.subprocess, 'Popen', side_effect=detached), \
            patch.object(runtime, 'request', side_effect=offer), \
            patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': '0', 'QMD_SANDBOX': ''}):
        if startup:
            case.timer_pass()
        else:
            global_selector_sweep.reconcile(case.now)


def _run_detached(case, env):
    from memvane.learning import selector_maintenance

    with patch.dict(os.environ, {key: env[key] for key in (
            'MEMVANE_SELECTOR_REQUEST_NS', 'MEMVANE_SELECTOR_REQUEST_ORIGIN')}):
        selector_maintenance.run(case.project, force=True)


def _account_renewal(case, now_ns):
    launches = []
    _account_request(case, now_ns, launches)
    if launches:
        env, = launches
        _run_detached(case, env)
    return len(launches)


_OLD_SCHEDULE_AND_REQUEST = '''
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning import selector_maintenance as writer
from memvane.learning.context_learning import global_selector_apply
from memvane.runtime.api import sync_owner

Path(writer.__file__).resolve().relative_to(Path.cwd())
decision, root, now_ns, stop = json.loads(sys.argv[1])
global_selector_apply.write_schedule(Path(root), next_check=now_ns / 10**9)
if stop == 'schedule':
    raise SystemExit(0)
with patch.object(writer.subprocess, 'Popen') as spawn, patch.object(writer.time, 'time_ns', return_value=now_ns):
    with sync_owner(decision['storePath'], wait=True) as held:
        assert writer._request_owned(decision, held, force=True, origin='global')['status'] == 'spawned'
    spawn.assert_called_once()
    if stop == 'request':
        raise SystemExit(0)
    env = spawn.call_args.kwargs['env']
    with patch.dict(os.environ, {'MEMVANE_SELECTOR_REQUEST_NS': env['MEMVANE_SELECTOR_REQUEST_NS']}):
        assert writer._record_request_result(decision, completed=True)['requestedNs'] == now_ns
'''


def _interrupt_gold_before_handoff(case):
    from memvane.learning.context_learning import global_selector as selector, global_selector_apply as apply, shared

    before = apply.read_schedule(case.selector)
    saved = apply.write_schedule(case.selector, complete_scan_seq=before['scheduleSeq'], pending=False)
    case.assertFalse(saved['reconcilePending'])
    case.capture_a()

    def stop(*_):
        raise Interrupted()

    with patch.object(shared, 'run_training_pending', side_effect=stop), case.assertRaises(Interrupted):
        case.run_project(case.project)
    case.assertEqual(apply.read_schedule(case.selector), saved)
    rows = selector.collect_gold_cases(selector.eligible_projects(strict=True))
    case.assertEqual(len(rows), 2)
    return {'gold': sorted(item['evidence_key'] for item in rows),
            'teacher_bodies': sum(item.get('stage') == 'body' for item in case.launches())}


def _selected_without_learning_runtime(case):
    from memvane.learning import default_enrollment
    from tests.support.install_builder import build_install
    from tests.support.project import make_project

    fixture = make_project(case.home, name='pending-runtime', dirname='pending-runtime')
    note = fixture.write_note('notes/fixture.md', 'Fixture note for the selected install.')
    fixture.write_card('fixture.md', title='Fixture card', body='Fixture account project.', sources=[note])
    fixture.commit('fixture pending runtime')
    built = build_install(case, fixture, install_id='6' * 32)
    built.settle()
    project = Path(fixture.root).resolve()
    root = default_enrollment.default_namespace(project, built.install_id)
    case.assertFalse(root.exists())
    choice = default_enrollment.record(project, built.state, built.install_id)
    case.assertEqual(choice['status'], 'pending_runtime')
    return project, built, root


def _install_fixture_runtime(case):
    from types import SimpleNamespace
    from memvane.learning.context_learning import adapter, runtime_installer, runtime_setup
    from memvane.learning.context_learning.inference_identity import file_sha

    root = runtime_setup.runtime_base() / 'runtimes' / 'laya'
    uv = case.tmp / 'fixture-uv'
    uv.write_text('fixture uv', encoding='utf8')
    uv.chmod(0o700)
    lock = case.tmp / 'runtime.lock'
    lock.write_text(''.join(f'{name}=={version} --hash=sha256:{"a" * 64}\n'
                            for name, version in runtime_setup.MANAGED_DEPENDENCIES.items()), encoding='utf8')

    def run(args, **kwargs):
        if args[1:] == ['--version']:
            return SimpleNamespace(returncode=0, stdout=f'uv {runtime_installer.UV_PIN} fixture')
        if args[1:3] == ['python', 'install']:
            executable = Path(args[args.index('--install-dir') + 1]) / 'cpython-3.12.14-fixture/bin/python3.12'
        elif args[1] == 'venv':
            executable = Path(args[2]) / 'bin/python'
        else:
            case.assertEqual(args[1:3], ['pip', 'sync'])
            return SimpleNamespace(returncode=0, stdout='')
        executable.parent.mkdir(parents=True)
        executable.write_text('fixture interpreter', encoding='utf8')
        executable.chmod(0o700)
        return SimpleNamespace(returncode=0, stdout='')

    def probe(executable, *, managed_root):
        case.assertEqual(managed_root, root)
        return {'status': 'metadata_compatible', 'runtime_identity_sha256': file_sha(executable)}

    def prove(executable, adapter_path, model):
        inspected = probe(executable, managed_root=root)
        return {'probe': inspected, 'attestation': {
            'schema_version': 1, 'runtime_identity_sha256': inspected['runtime_identity_sha256'],
            'base_model_sha256': adapter.model_identity(model), 'adapter_sha256': file_sha(adapter_path),
            'data_kind': 'synthetic_compact_wiki', 'checks': dict.fromkeys(runtime_setup.CHECKS, True),
        }}

    staged = runtime_installer.stage_generation(root, uv, file_sha(uv), lock, file_sha(lock), runner=run, probe=probe)
    return runtime_installer.activate_generation(root, staged['executable'], Path(adapter.__file__).resolve(), case.model,
                                                 prover=prove, probe=probe)


def _stage_unsettled_renewal(case, boundary):
    mixed, boundary = boundary.startswith('mixed-'), boundary.rsplit('-', 1)[-1]
    if mixed:  # The batch the boundary leaves open holds B's fresh case, then A's.
        case.assertEqual(case.cycle(force_check=True)['status'], 'applied')
        case.add_second_project()
        case.capture_b()
        case.assertEqual(case.run_project(Path(case.proj_b.root).resolve())['teacher']['outcomes'], ['gold'])
        case.add_gold()
    with case.assertRaises(Interrupted):
        case.cycle(force_check=True, fault=case._stop_at(boundary))
    case.select(host='claude', version=_ahead(case, 2), marker='pending-renewal-target')
    _interrupt_renewal(case, 'publish', 'after:intent')
    case.version = _ahead(case, 1)
    case.select(host='claude', version=case.version, marker='pending-renewal-owner')
    if not mixed:
        case.add_second_project()
        case.capture_b()
        case.assertEqual(case.run_project(Path(case.proj_b.root).resolve())['teacher']['outcomes'], ['gold'])
    other = Path(case.proj_b.root).resolve()
    return {'version': case.version, 'other_project': str(other), 'boundary': boundary}


_LEGACY_HEADERS = '''
import json, os, shutil, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning import default_renewal
from memvane.learning.context_learning import project_scope
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
Path(project_scope.__file__).resolve().relative_to(Path.cwd())
'''

_LEGACY_WORLD = '''
metadata, action = sys.argv[1:]
class ProjectScopedInstall(GlobalWakeFixture):
    def select(self, *args, **kwargs):
        super().select(*args, **kwargs)
        self.claude.update(scope='project', projectPath=str(self.project))
        installed = {field: self.claude[field] for field in ('scope', 'projectPath', 'version', 'installPath')}
        self.write(self.home / '.claude/plugins/installed_plugins.json',
                   {'plugins': {self.claude['id']: [installed]}})

case = ProjectScopedInstall() if action == 'project-cache-bytes' else GlobalWakeFixture()
try:
    case.setUp()
    extra = {'tick': case.tick, 'temp': str(case.tmp), 'queue': str(case.queue.root),
             'logs': str(case.logs)}
    if action == 'repeat':
        _repeat_activation(case)
    elif action == 'gold-before-handoff':
        extra.update(_interrupt_gold_before_handoff(case))
        case.select(host='claude', version=_ahead(case, 1), marker='handoff-upgrade')
    elif action == 'conflict':
        with case.assertRaises(Interrupted):
            case.cycle(force_check=True, fault=case._stop_at('trained'))
        alternate = _competing_approval(case)
        extra['alternate'] = default_renewal._pack(alternate)
    elif action.startswith('codex-'):
        extra.update(_stage_codex_inventory(case, action))
    elif action.startswith('identity-'):
        if action == 'identity-rewrite':
            _rewrite_same_evidence(case)
        extra['version'] = case.version
    elif action.startswith(('publish:', 'restore:')):
        kind, boundary = action.split(':', 1)
        extra.update(_stage_renewal_boundary(case, kind, boundary))
    elif action.startswith('unsettled:'):
        extra.update(_stage_unsettled_renewal(case, action.split(':', 1)[1]))
    elif action == 'project-cache-bytes':
        case.write(case.running / 'memvane/marker.py', 'different bytes in the old project-scoped cache')
        case.select(host='claude', version=_ahead(case, 1), marker='project-scoped-upgrade')
        extra['version'] = _ahead(case, 1)
    elif action.startswith('account:'):
        _, host, _ = action.split(':')
        if host == 'cross':
            extra.update(_stage_codex_inventory(case, action))
        else:
            case.select(host='claude', version=_ahead(case, 1), marker='account-upgrade')
        extra['version'] = _ahead(case, 2) if host == 'cross' else _ahead(case, 1)
    elif action.startswith('refusal:'):
        _stage_reapproval_settings(case, _ahead(case, 1))
        extra['version'] = _ahead(case, 1)
    elif action.startswith('startup:'):
        from memvane.learning.context_learning import global_selector_apply as apply
        if action != 'startup:dispatch_before_renewal':
            applied = case.cycle(force_check=True)
            case.assertEqual(applied['status'], 'applied')
            extra['applied'] = applied['cycle_id']
            case.add_gold()
        saved = apply.read_schedule(case.selector)
        saved = apply.write_schedule(case.selector, complete_scan_seq=saved['scheduleSeq'], pending=False)
        case.assertIsNone(saved['nextCheckAtEpoch'])
        case.assertEqual(case.queue.pending(), [])
        case.select(host='claude', version=_ahead(case, 1), marker='account-upgrade')
        extra['version'] = _ahead(case, 1)
    elif action == 'pending-runtime':
        case.project, built, case.root = _selected_without_learning_runtime(case)
        case.state, case.install_id = built.state, built.install_id
        case.select(host='claude', version=_ahead(case, 3), marker='no-runtime')
        extra['version'] = _ahead(case, 3)
    else:
        previous = case.running
        case.select(host='claude', version=_ahead(case, 1), marker='upgrade')
        if action == 'remove':
            shutil.rmtree(previous)
        assert previous.is_dir() == (action == 'keep')
    child = case.child_env(True, resource_ready=True)
    keep = ('HOME', 'PATH', 'TMPDIR', 'QMD_SETUP_GUARD_FIXTURE', 'MEMVANE_TEST_RUNTIME_ROOT', 'MV121_CHILD',
            'XDG_RUNTIME_DIR', 'LANG', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_GLOBAL', 'PYTHONDONTWRITEBYTECODE')
    env = {name: child[name] for name in keep if name in child}
    env['stub'] = child['PYTHONPATH'].split(os.pathsep)[0]
    Path(metadata).write_text(json.dumps({
        'env': env, 'project': str(case.project), 'state': str(case.state), 'root': str(case.root),
        'running': str(case.running), 'runtime': str(case.runtime_file), 'model': str(case.model),
        'coord': str(case.coord.root), 'now': case.now, 'install_id': case.install_id, 'action': action, **extra,
    }))
finally:
    case.doCleanups()
'''

_CURRENT_WORLD = '''
import json, os, sys, unittest
from pathlib import Path
from unittest.mock import patch
from memvane.learning import default_renewal, default_renewal_plan as plan
from memvane.learning.context_learning import global_selector as selector, global_selector_apply as apply
from memvane.learning.context_learning import project_scope, selector_heal
from memvane.learning.tests.integration.test_global_selector import READY, _RecordingTrainer
from memvane.runtime import api as runtime
from tests.support.fake_provider import FixtureProvider
Path(selector.__file__).resolve().relative_to(Path.cwd())
data = json.loads(Path(sys.argv[1]).read_text())
fixture = unittest.TestCase()
FixtureProvider().install(fixture)
try:
    root, project, state = (Path(data[key]) for key in ('root', 'project', 'state'))
    original = project_scope._envelope(root)
    if data['action'] != 'repeat':
        lease = selector_heal._prepare_lease(None)
        try:
            with patch.object(selector_heal, 'official_runtime', return_value=(data['runtime'], data['model'])):
                results = [default_renewal.renew(project, state, data['install_id'], lease_fd=lease)['status']
                           for _ in range(2)]
        finally:
            os.close(lease)
        assert results == ['renewed', 'current'], results
        renewed = project_scope._envelope(root)
        assert renewed['binding']['installations'][0]['root'] == data['running']
        assert plan._without(renewed, {'binding'}) == plan._without(original, {'binding'})
        assert plan._without(renewed['binding'], plan.BINDING_DERIVED) == (
            plan._without(original['binding'], plan.BINDING_DERIVED))
    member, = selector.eligible_projects(strict=True)
    assert (member['project'], member['ns_root']) == (project, root)
    cases = selector.collect_gold_cases([member], strict=True)
    if data['action'] == 'gold-before-handoff':
        from memvane.learning.context_learning import shared
        before = sorted(item['evidence_key'] for item in cases)
        assert before == data['gold'], (before, data['gold'])
        handoff = shared.run_training_pending(root, project)
        assert handoff['status'] == 'global_selector_scheduled', handoff
        launches = (Path(data['logs']) / 'calls.jsonl').read_text().splitlines()
        assert sum(json.loads(row).get('stage') == 'body' for row in launches) == data['teacher_bodies']
        assert sorted(item['evidence_key'] for item in selector.collect_gold_cases(
            [member], strict=True)) == before
    assert len(cases) == (2 if data['action'] == 'gold-before-handoff' else 1)
    now = data['now']
    controller = runtime.coordinator(data['coord'], clock=lambda: 1000., wall=lambda: now)
    calls = []
    result = selector.run_cycle(now=now, force_check=True, coordinator=controller,
        resource_probe=lambda _: {**READY, 'observed_at_mono': 1000.},
        trainer_factory=lambda _: _RecordingTrainer(calls),
        load_verifier=lambda command, row, _: {'status': 'prepared' if command == 'prepare' else 'activated',
                                                'token': row['apply_id']})
    assert (result['status'], len(calls)) == ('applied', 1), result
    groot = selector.global_root()
    journal = apply.read_journal(groot)
    assert (journal['phase'], journal['new_pointer']) == ('activated', apply.read_pointer(groot))
    with selector._db(groot, read_only=True) as db:
        assert db.execute('SELECT count(*) FROM global_consumption').fetchone() == (len(cases),)
finally:
    fixture.doCleanups()
'''


_CURRENT_REPLAY = '''
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from memvane.journal.api import select_route
from memvane.learning import default_renewal
from memvane.learning.context_learning import host_inventory, shared
from memvane.learning.tests.history.test_selector_historical_world_1118 import HistoricalApproval
from memvane.runtime import api as runtime
from tests.support.fake_provider import FixtureProvider

data = json.loads(Path(sys.argv[1]).read_text())
case = HistoricalApproval()
Path(default_renewal.__file__).resolve().relative_to(Path.cwd())
FixtureProvider().install(case)
try:
    case.home = Path.home()
    case.bin = case.home / 'bin'
    for attr, key in (('root', 'root'), ('project', 'project'), ('state', 'state'), ('logs', 'logs'),
                      ('tmp', 'temp'), ('runtime_file', 'runtime'), ('model', 'model')):
        setattr(case, attr, Path(data[key]))
    case.install_id = data['install_id']
    case.decision = select_route(str(case.project), action='update')
    case.now, case.tick = data['now'], data['tick']
    case.train_calls, case.verify_calls = [], []
    case.selector = Path(data['root']).parents[1] / 'global-selector'
    case.coord = runtime.coordinator(data['coord'], clock=lambda: case.tick, wall=lambda: case.now)
    case.queue = runtime.wake_queue(data['queue'], wall=lambda: case.now)
    real_listing = host_inventory._project_listing
    case.version = data.get('next_version', data.get('version', '1.1.18' if data['action'] == 'conflict' else '1.1.19'))
    if (data['action'].startswith(('publish:', 'restore:', 'identity-', 'refusal:', 'unsettled:'))
            or data['action'] == 'project-cache-bytes'):
        # Keep the exact release-installed bundle bytes which the durable intent names.
        installed = json.loads(os.environ['MV121_CHILD'])
        case.running = Path(installed['running'])
        case.claude, case.codex = installed['claude'], installed['codex']
        shared.__file__ = str(case.running / 'memvane/learning/context_learning/shared.py')
        with patch.object(case, 'select'):
            case.host_stand_ins()
    else:
        case.host_stand_ins()
    if data['action'] == 'conflict':
        case.select(host='claude', version=case.version, marker='interrupted-owner')
        case._assert_mixed_renewal_settlement(default_renewal._unpack(data['alternate']))
    elif data['action'].startswith('codex-'):
        late = data['action'].startswith('codex-late:')
        case.select(host='codex', version=case.version, marker='current-codex')
        if late:
            assert case.claude['version'] == case.version
        if late or data['action'].startswith('codex-observation:'):
            case._assert_legacy_overwrite_preserves_observation(data, real_listing)
        else:
            case._assert_codex_inventory(data, real_listing)
    elif data['action'].startswith('identity-'):
        case._assert_namespace_identity(data['action'])
    elif data['action'] == 'project-cache-bytes':
        case._assert_unpinned_cache_replacement(project_scoped=True)
    elif data['action'].startswith('account:'):
        case.select(host='claude', version=case.version, marker='account-upgrade')
        case._assert_account_renewal_boundaries(data)
    elif data['action'].startswith('startup:'):
        case.select(host='claude', version=case.version, marker='account-upgrade')
        if data['action'] == 'startup:dispatch_before_renewal':
            case._assert_timer_dispatch_before_renewal()
        else:
            case._assert_account_startup_boundaries(data)
    elif data['action'].startswith('refusal:'):
        case._assert_reapproval_publication(data['action'].split(':')[1], case.version)
    elif data['action'].startswith('unsettled:'):
        case._assert_unsettled_renewal(data)
    elif data['action'] == 'pending-runtime':
        case._assert_selected_runtime_pending()
    else:
        case._assert_renewal_boundary(data)
finally:
    case.doCleanups()
'''


class HistoricalApproval(GlobalWakeFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.previous = ReleasedWriter(cls, '037b2200')

    def setUp(self):
        super().setUp()
        # The release that enabled this install: every upgrade these cases stage goes above it.
        self.enabled_version = self.version

    def _run_historical_world(self, action, current=_CURRENT_WORLD, *, stub=True, writer=None):
        writer = writer or self.previous
        metadata = self.tmp / ('historical-' + action + '.json')
        source = _LEGACY_HEADERS + '\n'.join(inspect.getsource(helper) for helper in (
            _ahead, _repeat_activation, _restore_approval_targets, _competing_approval, _stage_codex_inventory,
            _renew_fixture, _interrupt_renewal, _write_learning_settings, _stage_renewal_boundary,
            _rewrite_same_evidence, _stage_reapproval_settings, _interrupt_gold_before_handoff,
            _selected_without_learning_runtime, _stage_unsettled_renewal)) + _LEGACY_WORLD
        # The module harness bounds the entire writer and replay process tree.
        writer.run(source, metadata, action, timeout_seconds=None)
        completed = json.loads(metadata.read_text())
        self.assertEqual(completed['action'], action)
        env = completed['env']
        stub_root = env.pop('stub')
        env['PYTHONPATH'] = stub_root + os.pathsep + str(ROOT) if stub else str(ROOT)
        env['GSEL_RELEASED_TREE'] = str(writer.tree)
        subprocess.run([sys.executable, '-B', '-s', '-c', current, str(metadata)], cwd=ROOT, env=env, check=True)

    def test_same_selection_activation_keeps_one_namespace(self):
        _repeat_activation(self)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(1,)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
        self._run_historical_world('repeat')

    def test_gold_commit_survives_handoff_interruption(self):
        from memvane.learning.context_learning import global_selector as selector, shared

        before = _interrupt_gold_before_handoff(self)
        self.assertEqual(shared.run_training_pending(self.root, self.project)['status'], 'global_selector_scheduled')
        self.assertEqual(sum(item.get('stage') == 'body' for item in self.launches()), before['teacher_bodies'])
        rows = selector.collect_gold_cases(selector.eligible_projects(strict=True))
        self.assertEqual(sorted(item['evidence_key'] for item in rows), before['gold'])
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])
        self._run_historical_world('gold-before-handoff')

    def test_upgrade_rebinds_verified_default_namespace_with_or_without_old_cache(self):
        for action in ('keep', 'remove'):
            with self.subTest(prior_cache=action):
                self._run_historical_world(action)

    def test_renewal_conflict_settles_without_approving_new_authority(self):
        with self.subTest(writer='current'):
            with self.assertRaises(Interrupted):
                self.cycle(force_check=True, fault=self._stop_at('trained'))
            self._assert_mixed_renewal_settlement(_competing_approval(self))
        with self.subTest(writer='v1.1.17'):
            self._run_historical_world('conflict', _CURRENT_REPLAY)

    def test_codex_listing_refresh_restores_inventory_member(self):
        self._run_historical_world('codex-missing', _CURRENT_REPLAY, stub=False)

    def test_stale_codex_listing_missing_cache_defers_then_refreshes(self):
        self._run_historical_world('codex-stale', _CURRENT_REPLAY, stub=False)

    def test_unsettled_renewal_does_not_block_another_namespace(self):
        self._run_historical_world('unsettled:trained', _CURRENT_REPLAY, stub=False)

    def test_unsettled_renewal_keeps_the_apply_journal_while_another_namespace_trains(self):
        self._run_historical_world('unsettled:pointer_committed', _CURRENT_REPLAY, stub=False)

    def test_legacy_writers_do_not_erase_account_renewal_observation(self):
        for boundary in ('schedule', 'request', 'completed'):
            with self.subTest(legacy_boundary=boundary):
                self._run_historical_world('codex-observation:' + boundary, _CURRENT_REPLAY, stub=False)

    def test_account_request_renews_sessionless_project_once(self):
        for host in ('same', 'cross'):
            for boundary in ('before_request', 'after_request', 'after_spawn', 'after_result'):
                with self.subTest(host=host, boundary=boundary):
                    self._run_historical_world('account:' + host + ':' + boundary, _CURRENT_REPLAY, stub=False)

    def _assert_account_renewal_boundaries(self, data):
        from memvane.journal import api as journal
        from memvane.kernel import memvane_version
        from memvane.learning import default_renewal_plan as plan
        from memvane.learning import selector_maintenance, selector_renewal_observation as observation
        from memvane.learning.context_learning import project_scope

        _, host, boundary = data['action'].split(':')
        original = project_scope._envelope(self.root)
        self.assertEqual(original['binding']['installations'][0]['host'], 'codex' if host == 'cross' else 'claude')
        path = self.state / selector_maintenance.REQUEST_FILE
        launches = []
        now_ns = int(self.now + 3600) * 10**9
        write = journal.ledger_write

        def stop_request(target, *args, **kwargs):
            if target != path:
                return write(target, *args, **kwargs)
            if boundary == 'after_request':
                write(target, *args, **kwargs)
            raise Interrupted()

        def stop_result(*args, **kwargs):
            settle(*args, **kwargs)
            raise Interrupted()

        with patch.object(memvane_version, 'plugin_version', return_value=self.version):
            if boundary in ('before_request', 'after_request'):
                with patch.object(journal, 'ledger_write', side_effect=stop_request):
                    with self.assertRaises(Interrupted):
                        _account_request(self, now_ns, launches)
                self.assertEqual(path.exists(), boundary == 'after_request')
                self.assertEqual(launches, [])
            elif boundary == 'after_spawn':
                with self.assertRaises(Interrupted):
                    _account_request(self, now_ns, launches, interrupt_spawn=True)
            for _ in range(3):
                _account_request(self, now_ns, launches)
            if boundary == 'after_request':
                self.assertEqual(launches, [])
                _account_request(self, now_ns + selector_maintenance.REQUEST_SECONDS * 10**9, launches)
            env, = launches
            if boundary == 'after_result':
                settle = selector_maintenance._record_request_result
                with patch.object(selector_maintenance, '_record_request_result', side_effect=stop_result):
                    with self.assertRaises(Interrupted):
                        _run_detached(self, env)
            _run_detached(self, env)
            self.assertEqual(observation.verdict(self.decision), 'renewed')
            self.assertEqual(_account_renewal(self, now_ns + 3600 * 10**9), 0)
            renewed = project_scope._envelope(self.root)
            self.assertEqual(renewed['binding']['installations'][0]['host'], 'claude')
            self.assertEqual(plan._without(renewed, {'binding'}), plan._without(original, {'binding'}))
            self.assertEqual(plan._without(renewed['binding'], plan.BINDING_DERIVED),
                             plan._without(original['binding'], plan.BINDING_DERIVED))
            self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
            self.assertEqual(len(self.train_calls), 1)
            self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])

    def test_timer_dispatch_before_renewal_keeps_scan_due(self):
        self._run_historical_world('startup:dispatch_before_renewal', _CURRENT_REPLAY, stub=False)

    def _assert_timer_dispatch_before_renewal(self):
        from memvane.diagnostics.api import build_progress_events
        from memvane.kernel import memvane_version
        from memvane.learning import selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector_apply as apply, project_scope

        initial = project_scope._envelope(self.root)
        launches = []
        with patch.object(memvane_version, 'plugin_version', return_value=self.version):
            _account_request(self, int(self.now * 10**9), launches, startup=True)
            env, = launches
            queued, = self.queue.pending()
            self.assertEqual(queued['kind'], 'global-selector')
            self.assertEqual(self.dispatch_due(), 1)
            self.assertEqual(self.queue.pending(), [])
            self.assertEqual(self.train_calls, [])
            self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(0,)])
            inventory = [row for row in build_progress_events(self.selector)
                         if row.get('phase') == 'inventory']
            pending, = inventory
            self.assertEqual(pending['excludedProjectsByReason'], {'global_inventory_unverified': 1})
            schedule = apply.read_schedule(self.selector)
            self.assertTrue(schedule['reconcilePending'])
            due = self.ledger_due()
            self.assertIsNotNone(due)

            _run_detached(self, env)
            self.assertEqual(observation.verdict(self.decision), 'renewed')
            self.assertNotEqual(project_scope._envelope(self.root), initial)
            self.advance(due - self.now)
            _account_request(self, int(self.now * 10**9), launches, startup=True)
            queued, = self.queue.pending()
            self.assertEqual(queued['kind'], 'global-selector')
            self.assertEqual(self.dispatch_due(), 1)
            _account_request(self, int(self.now * 10**9), launches, startup=True)
            self.assertEqual(self.queue.pending(), [])
            self.assertEqual(len(launches), 1)
            self.assertEqual(len(self.train_calls), 1)
            self.assertEqual(self.calls('SELECT status FROM global_cycles'), [('applied',)])
            self.assertEqual(self.calls('SELECT project_root FROM global_consumption'), [(str(self.project),)])

    def _assert_account_startup_boundaries(self, data):
        from memvane.kernel import memvane_version
        from memvane.learning import selector_maintenance as maintenance, selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector_apply as apply
        from memvane.learning.context_learning import project_scope

        boundary = data['action'].split(':')[1]
        self.assertIsNone(apply.read_schedule(self.selector)['nextCheckAtEpoch'])
        initial = project_scope._envelope(self.root)
        launches = []
        now_ns = int(self.now + 3600) * 10**9
        with patch.object(memvane_version, 'plugin_version', return_value=self.version):
            with self._interrupt_account_startup(boundary), self.assertRaises(Interrupted):
                _account_request(self, now_ns, launches, startup=True)
            snapshot = apply.read_schedule(self.selector)
            self.assertEqual(snapshot['nextCheckAtEpoch'] is not None, boundary != 'before_scan')
            self.assertEqual(self.queue.pending(), [])
            self.assertEqual(len(launches), int(boundary == 'before_sweep'))
            for _ in range(3):
                _account_request(self, now_ns, launches, startup=True)
            if boundary == 'after_request':
                self.assertEqual(launches, [])
                now_ns += maintenance.REQUEST_SECONDS * 10**9
                _account_request(self, now_ns, launches, startup=True)
            env, = launches
            _run_detached(self, env)
            _account_request(self, now_ns + 3600 * 10**9, launches, startup=True)
            self.assertEqual(len(launches), 1)
            self.assertEqual(observation.verdict(self.decision), 'renewed')
            self.assertNotEqual(project_scope._envelope(self.root), initial)
            queued, = self.queue.pending()
            self.assertEqual(queued['kind'], 'global-selector')
            self.assertEqual(self.dispatch_due(), 1)
            self.assertEqual(self.queue.pending(), [])
            self.assertEqual(len(self.train_calls), 1)
            self.assertEqual(self.calls("SELECT job_id,status FROM global_jobs ORDER BY rowid")[0],
                             (data['applied'], 'applied'))
            self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])

    def _interrupt_account_startup(self, boundary):
        from memvane.journal import api as journal
        from memvane.learning import selector_maintenance as maintenance
        from memvane.learning.context_learning import global_selector_apply as apply, global_selector_sweep as sweep

        schedule, receipt, put = apply.write_schedule, journal.ledger_write, apply.put_private

        def stop_schedule(root, *args, **kwargs):
            self.assertEqual(root, self.selector)
            self.assertTrue(kwargs['defer_inventory'])
            if boundary == 'after_scan':
                schedule(root, *args, **kwargs)
            raise Interrupted()

        def stop_request(path, *args, **kwargs):
            if path == self.state / maintenance.REQUEST_FILE:
                if boundary == 'after_request':
                    receipt(path, *args, **kwargs)
                raise Interrupted()
            return receipt(path, *args, **kwargs)

        def stop_sweep(path, *args, **kwargs):
            if path == self.selector / sweep.SWEEP_NAME:
                raise Interrupted()
            return put(path, *args, **kwargs)

        if boundary in ('before_scan', 'after_scan'):
            return patch.object(apply, 'write_schedule', stop_schedule)
        if boundary in ('before_request', 'after_request'):
            return patch.object(journal, 'ledger_write', stop_request)
        return patch.object(apply, 'put_private', stop_sweep)

    def _assert_legacy_overwrite_preserves_observation(self, data, real_listing):
        from memvane.kernel import memvane_version
        from memvane.learning import selector_maintenance
        from memvane.learning import selector_renewal_observation as observation
        from memvane.learning.context_learning import host_inventory, project_scope

        codex = data['listed']
        variant = data['action'].split(':')[1]
        approval = self.root / project_scope.NAME
        original = approval.read_bytes()
        now_ns = int(self.now + 3600) * 10**9

        def command(argv, account, project):
            def listing(_timeout):
                return codex if argv[0] == 'codex' else self.listing(argv, account, project)
            return str(self.bin / argv[0]), listing

        with patch.object(memvane_version, 'plugin_version', return_value=self.version), \
                patch.object(host_inventory, '_project_listing', real_listing), \
                patch.object(host_inventory, '_listing_command', side_effect=command):
            self.assertEqual(_account_renewal(self, now_ns), 1)
            self.assertEqual(observation.verdict(self.decision), observation.EXECUTION_CHANGED)
            filename = self.state / observation.NAME
            original_observation = filename.read_bytes()
            decision = selector_maintenance._selected_route(self.project)
            if variant in ('schedule', 'request', 'completed'):
                older = json.dumps([decision, str(self.selector), now_ns + 3600 * 10**9, variant])
                subprocess.run([sys.executable, '-E', '-s', '-B', '-c', _OLD_SCHEDULE_AND_REQUEST, older],
                               cwd=os.environ['GSEL_RELEASED_TREE'], check=True)
            self.assertEqual(filename.read_bytes(), original_observation)
            for _ in range(3):
                self.assertEqual(_account_renewal(self, now_ns + 3600 * 10**9), 0)
            self.assertEqual((approval.read_bytes(), self.train_calls), (original, []))
            record = self.project / '.codex/config.toml'
            record.parent.mkdir(mode=0o700, exist_ok=True)
            record.write_text('# fixture Codex selected a current cache\n', encoding='utf8')
            codex = {'installed': [{**self.codex, 'enabled': variant != 'disabled'}]}
            self.assertEqual(observation.verdict(self.decision), 'changed')
            self.assertEqual(_account_renewal(self, now_ns + 7200 * 10**9), 1)
            if variant == 'disabled':
                from memvane.learning.context_learning import global_selector
                self.assertEqual(global_selector.eligible_projects(strict=True), [])
                self.assertEqual(self.cycle(force_check=True)['status'], 'no_eligible_projects')
                self.assertEqual((approval.read_bytes(), self.train_calls), (original, []))
                self.assertEqual(_account_renewal(self, now_ns + 10800 * 10**9), 0)
                return
            self.assertEqual(observation.verdict(self.decision), 'renewed')
            self.assertNotEqual(approval.read_bytes(), original)
            self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
            self.assertEqual(len(self.train_calls), 1)
            self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])

    def test_codex_unproved_selection_excludes_without_endless_hold(self):
        for action in ('codex-unproved', 'codex-disabled', 'codex-source', 'codex-disabled-other'):
            with self.subTest(outcome=action):
                self._run_historical_world(action, _CURRENT_REPLAY, stub=False)

    def test_namespace_revalidation_distinguishes_reboot_from_replacement(self):
        from memvane.learning.context_learning import global_selector

        for action in ('identity-rewrite', 'identity-reboot', 'identity-replaced'):
            with self.subTest(writer='current', evidence=action):
                shutil.rmtree(self.selector)
                self.selector = global_selector.global_root(create=True)
                if action == 'identity-rewrite':
                    _rewrite_same_evidence(self)
                self._assert_namespace_identity(action)
            with self.subTest(writer='v1.1.17', evidence=action):
                self._run_historical_world(action, _CURRENT_REPLAY, stub=False)

    def _assert_namespace_identity(self, action):
        from memvane.diagnostics.api import build_progress_events
        from memvane.learning.context_learning import global_selector
        from memvane.learning.tests.globalrecovery.test_global_selector_cursor_1118 import _renumber_devices
        from contextlib import nullcontext

        calls = len(self.train_calls)
        if action != 'identity-replaced':
            with _renumber_devices() if action == 'identity-reboot' else nullcontext():
                member, = global_selector.eligible_projects(strict=True)
                self.assertEqual((member['project'], member['ns_root']), (self.project, self.root))
                self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
            self.assertEqual(len(self.train_calls), calls + 1)
            self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
            return

        moved = self.project.with_name(self.project.name + '-original')
        self.project.rename(moved)
        try:
            shutil.copytree(moved, self.project, symlinks=True)
            self.assertNotEqual(self.project.stat().st_ino, moved.stat().st_ino)
            self.assertEqual(global_selector.eligible_projects(strict=True, diagnostics_root=self.selector), [])
            event = [row for row in build_progress_events(self.selector) if row.get('phase') == 'inventory'][-1]
            self.assertEqual(event['excludedProjectsByReason'], {'selected_route_changed': 1})
            self.assertEqual(self.cycle(force_check=True)['status'], 'no_eligible_projects')
            self.assertEqual(len(self.train_calls), calls)
            self.assert_no_jobs_or_cycles()
        finally:
            shutil.rmtree(self.project)
            moved.rename(self.project)

    def _assert_codex_inventory(self, data, real_listing):
        from pathlib import Path
        from memvane.diagnostics.api import build_progress_events as events
        from memvane.kernel import memvane_version
        from memvane.learning import selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector, host_inventory, project_scope

        action = data['action']
        good = action in ('codex-missing', 'codex-stale')
        other = Path(data['other_project']) if 'other_project' in data else None
        prior = project_scope._envelope(self.root)
        cache = host_inventory._cache_path(self.home, 'codex', 'project', self.project)
        before = cache.read_bytes()
        cli = []
        listing = {
            'codex-unproved': data['listed'],
            'codex-disabled': {'installed': [{**self.codex, 'enabled': False}]},
            'codex-disabled-other': {'installed': [{**self.codex, 'enabled': False}]},
            'codex-source': {'installed': [{**self.codex, 'source': {'source': 'git', 'url': 'https://example.invalid/new.git'}}]},
        }.get(action, {'installed': [self.codex]})

        def command(argv, account, project):
            self.assertEqual(account, self.home)
            self.assertIn(project, (self.project, other))
            def run(_timeout):
                if project == self.project:
                    cli.append(argv[0])
                    if argv[0] == 'codex':
                        return listing
                return self.listing(argv, account, project)
            return str(self.bin / argv[0]), run

        with patch.object(memvane_version, 'plugin_version', return_value=self.version), \
                patch.object(host_inventory, '_project_listing', real_listing), \
                patch.object(host_inventory, '_listing_command', side_effect=command):
            if other is not None:
                from memvane.journal.api import select_route
                from memvane.learning import default_renewal
                from memvane.learning.context_learning import selector_heal

                decision = select_route(str(other), action='update')
                lease = selector_heal._prepare_lease(None)
                try:
                    result = default_renewal.renew(other, Path(decision['journalPath']).parent,
                                                   decision['installId'], lease_fd=lease)
                finally:
                    os.close(lease)
                self.assertEqual(result['status'], 'renewed', result)
                host_inventory.take_notes()  # The second project's proof is a separate operation.
            events_before = len(events(self.state))
            self.assertFalse(Path(data['removed']).exists())
            members = global_selector.eligible_projects(strict=True, diagnostics_root=self.selector)
            self.assertEqual([entry['project'] for entry in members], [other] if other else [])
            if action == 'codex-stale':
                result = self.cycle(force_check=True)
                self.assertEqual(result['status'], 'no_eligible_projects')
                self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='superseded'"), [(0,)])
            self.assertEqual((cli, cache.read_bytes()), ([], before))
            self.assertEqual(self.train_calls, [])
            if not good:
                job, = self.ledger()
                self.assertEqual(job[1], 'trained')
            now_ns = int(self.now + 3600) * 10**9
            self.assertEqual(_request_renewal(self, now_ns), 'spawned')
            self.assertEqual(cli.count('codex'), 1)
            refreshed = [row for row in events(self.state)[events_before:] if row.get('event') == 'learning.selector.inventory'
                         and row.get('inventoryHost') == 'codex' and row.get('outcome') == 'refreshed']
            self.assertEqual(len(refreshed), 1)
            self.assertEqual(_request_renewal(self, now_ns + 3600 * 10**9), 'skipped')
            if good:
                self.assertEqual(observation.verdict(self.decision), 'renewed')
                self.assertNotEqual(project_scope._envelope(self.root), prior)
                member, = global_selector.eligible_projects(strict=True)
                self.assertEqual((member['project'], member['ns_root']), (self.project, self.root))
                self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
                self.assertEqual(len(self.train_calls) + data['prior_trains'], 1)
                self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
            else:
                self.assertIn(observation.verdict(self.decision), (observation.EXECUTION_CHANGED, observation.REAPPROVAL,
                                                                  'renewal_source_changed'))
                eligible = global_selector.eligible_projects(strict=True)
                self.assertEqual([item['project'] for item in eligible], [other] if other else [])
                if other is None:
                    self.assertEqual(self.dispatch_due(), 1)
                    self.assertEqual(self.dispatch_due(), 1)
                    self.assertEqual(self.ledger(), [(job[0], 'superseded', job[2], job[3])])
                    self.assertEqual(self.train_calls, [])
                else:
                    cases = global_selector.collect_gold_cases(eligible, strict=True)
                    self.assertEqual(len(cases), 1)
                    self.assertEqual(self._drive(8), 2)
                    self.assertEqual([item[1] for item in self.ledger()], ['superseded', 'applied'])
                    trained, = self.train_calls
                    self.assertEqual(trained['request_ids'], [cases[0]['train_payload']['request_id']])
                    self.assertEqual(self.calls('SELECT project_root, count(*) FROM global_consumption '
                                                'GROUP BY project_root'), [(str(other), 1)])
                self.assertEqual(project_scope._envelope(self.root), prior)

    def _assert_unsettled_renewal(self, data):
        from memvane.diagnostics.api import build_progress_events
        from memvane.journal.api import ledger_read_json, select_route
        from memvane.kernel import memvane_version
        from memvane.learning import selector_maintenance, selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector, global_selector_apply as apply, learning_profile

        other = Path(data['other_project'])
        prior_job, = self.ledger()
        journal = apply.read_journal(self.selector)
        pointer = apply.read_pointer(self.selector)
        intent = (self.root / learning_profile.RENEWAL).read_bytes()
        journal_pending = data['boundary'] == 'pointer_committed'
        self.assertEqual(journal and journal['phase'], 'pointer_committed' if journal_pending else None)
        request_path = self.state / selector_maintenance.REQUEST_FILE
        launches = len(self.launches())
        with patch.object(memvane_version, 'plugin_version', return_value=data['version']):
            first_ns = int(self.now + 3600) * 10**9
            self.assertEqual(_request_renewal(self, first_ns), 'spawned')
            retry = ledger_read_json(request_path)['retryAfterNs'] + 1
            self.assertEqual(_request_renewal(self, retry), 'spawned')
            self.assertIsNone(observation.verdict(self.decision))
            self.assertEqual((self.root / learning_profile.RENEWAL).read_bytes(), intent)
            refusals = [event for event in build_progress_events(self.state)
                        if event.get('reason') == 'renewal_owner_newer']
            self.assertEqual(len(refusals), 2)

            members = global_selector.eligible_projects(strict=True, diagnostics_root=self.selector)
            member, = members
            self.assertEqual(member['project'], other)
            event = [row for row in build_progress_events(self.selector) if row.get('phase') == 'inventory'][-1]
            self.assertEqual(event['excludedProjectsByReason'], {'global_inventory_unverified': 1})
            result = self.cycle(force_check=True)
            cycle_id = result['cycle_id']
            self.assertEqual(result['status'], 'apply_deferred' if journal_pending else 'applied')
            self.assertEqual(len(self.train_calls), 1)
            self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (prior_job[0],)), [('trained',)])
            self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='superseded'"), [(0,)])
            if not journal_pending:
                self.assertEqual(self.calls('SELECT project_root FROM global_consumption'), [(str(other),)])
                self.assertEqual(len(self.launches()), launches)
                return

            self.assertEqual(self.cycle(force_check=True)['status'], 'apply_deferred')
            self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (cycle_id,)), [('trained',)])
            self.assertEqual(self.calls('SELECT count(*) FROM global_cycles WHERE cycle_id=? AND status=?',
                                        (cycle_id, 'trained')), [(1,)])
            self.assertEqual((apply.read_journal(self.selector), apply.read_pointer(self.selector)), (journal, pointer))
            self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(0,)])
            self.assertEqual((len(self.train_calls), len(self.launches()), self.verify_calls), (1, launches, []))

        def installed_bundle(host, version, _marker):
            root = self.home / ('.' + host) / 'plugins/cache/memvane-marketplace/memvane' / version
            self.assertTrue(root.is_dir())
            return root

        # Reselect the exact bundle sealed by the release writer's intent.
        with patch.object(self, 'bundle', side_effect=installed_bundle):
            self.select(host='claude', version=_ahead(self, 2), marker='pending-renewal-target')
        with patch.object(memvane_version, 'plugin_version', return_value=_ahead(self, 2)):
            due = ledger_read_json(request_path)['retryAfterNs'] + 1
            self.assertEqual(_request_renewal(self, due), 'spawned')
            self.assertEqual(observation.verdict(self.decision), 'renewed')
            decision_b = select_route(str(other), action='update')
            with patch.object(self, 'project', other):
                self.assertEqual(_request_renewal(self, due), 'spawned')
            self.assertEqual(observation.verdict(decision_b), 'renewed')
            resumed = self.cycle(force_check=True)
            self.assertEqual((resumed['status'], resumed['cycle_id']), ('applied', prior_job[0]))
            applied = self.cycle(force_check=True)
            self.assertEqual((applied['status'], applied['cycle_id']), ('applied', cycle_id))
        self.assertEqual((len(self.train_calls), len(self.launches())), (1, launches))

    def _assert_renewal_boundary(self, data):
        from memvane.kernel import memvane_version
        from memvane.learning import default_renewal, default_renewal_plan as plan
        from memvane.learning.context_learning import global_selector, learning_profile, project_scope

        restore = data['kind'] == 'restore'
        fence = self.root / learning_profile.RENEWAL
        self.assertEqual(fence.exists(), restore or data['boundary'] != 'before:intent')
        before = len(self.train_calls), len(self.launches())
        previous = default_renewal._unpack(data['previous'])
        with patch.object(memvane_version, 'plugin_version', return_value=data['next_version']):
            self.cycle(force_check=True)
            self.assertEqual((len(self.train_calls), len(self.launches())), before)
            if restore:
                job, = self.ledger()
                self.assertEqual(_renew_fixture(self, restore=True)['status'], 'restored')
                self.assertEqual(default_renewal._read_targets(self.root), previous)
                self.assertFalse(fence.exists())
                self.assertEqual(global_selector.eligible_projects(strict=True), [])
                self.assertEqual(self.dispatch_due(), 1)
                self.assertEqual(self.dispatch_due(), 1)
                self.assertEqual(self.calls('SELECT job_id,status FROM global_jobs'), [(job[0], 'superseded')])
                self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(0,)])
                self.assertEqual((len(self.train_calls), len(self.launches())), before)
            else:
                self.assertEqual(_renew_fixture(self)['status'], 'renewed')
                self.assertEqual(_renew_fixture(self)['status'], 'current')
                self.assertFalse(fence.exists())
                old = default_renewal._decode(previous)[project_scope.NAME]['proposal']
                renewed = project_scope._envelope(self.root)
                self.assertEqual(plan._without(renewed, {'binding'}), plan._without(old, {'binding'}))
                self.assertEqual(renewed['binding']['installations'][0]['version'], data['next_version'])
                self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
                self.assertEqual(len(self.train_calls), before[0] + 1)
                self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])

    def _exercise_renewal_boundaries(self, kind):
        from memvane.learning import default_renewal_plan as plan
        from memvane.learning.context_learning import global_selector

        boundaries = [when + ':' + name for name in ('intent', *plan.TARGETS) for when in ('before', 'after')]
        for boundary in (*boundaries, 'before:drop'):
            with self.subTest(writer='current', kind=kind, boundary=boundary):
                shutil.rmtree(self.selector)
                self.selector = global_selector.global_root(create=True)
                data = _stage_renewal_boundary(self, kind, boundary)
                try:
                    self._assert_renewal_boundary(data)
                finally:
                    if kind == 'restore':
                        _write_learning_settings(self, data['settings'])
                        self.select(host='claude', version=data['version'], marker='A')
            with self.subTest(writer='v1.1.17', kind=kind, boundary=boundary):
                self._run_historical_world(kind + ':' + boundary, _CURRENT_REPLAY, stub=False)

    def test_renewal_each_publish_boundary_fences_then_recovers(self):
        self._exercise_renewal_boundaries('publish')

    def test_renewal_each_restore_boundary_settles_revocation(self):
        self._exercise_renewal_boundaries('restore')

    def test_unproved_cache_replacement_settles_for_reapproval(self):
        from memvane.learning import default_renewal_plan as plan

        with self.subTest(writer='current'):
            self.select(host='claude', version=self.version, marker='new-unpinned-cache-bytes')
            with patch.object(plan, 'PUBLISHED_PREDECESSORS', ()):
                self._assert_unpinned_cache_replacement(project_scoped=False)
        with self.subTest(writer='v1.1.17'):
            self._run_historical_world('project-cache-bytes', _CURRENT_REPLAY, stub=False)

    def _assert_unpinned_cache_replacement(self, *, project_scoped):
        from memvane.diagnostics.api import build_progress_events as events
        from memvane.kernel import memvane_version
        from memvane.learning import selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector, project_scope

        approval = self.root / project_scope.NAME
        original = approval.read_bytes()
        counts = len(self.train_calls), len(self.launches())
        now_ns = int(self.now + 3600) * 10**9
        with patch.object(memvane_version, 'plugin_version', return_value=self.version):
            with self.assertRaisesRegex(ValueError, 'renewal_previous_bundle_changed'):
                _renew_fixture(self)
            self.assertEqual(_request_renewal(self, now_ns), 'spawned')
            self.assertEqual(observation.verdict(self.decision), observation.REAPPROVAL)
            self.assertEqual(global_selector.eligible_projects(strict=True), [])
            before = observation.stamps(self.project)
            self.write(self.home / '.claude/settings.local.json', {'fixture': 'stamp moved'})
            self.assertNotEqual(observation.stamps(self.project), before)
            self.assertEqual(_request_renewal(self, now_ns + 3600 * 10**9), 'skipped')
            self.assertEqual(approval.read_bytes(), original)
            self.assertEqual((len(self.train_calls), len(self.launches())), counts)
            self.assertEqual(len([row for row in events(self.state)
                                  if row.get('reason') == observation.REAPPROVAL]), 1)
        if not project_scoped:
            self.select(host='claude', version=_ahead(self, 1), marker='official-upgrade')
            with patch.object(memvane_version, 'plugin_version', return_value=_ahead(self, 1)):
                self.assertEqual(_request_renewal(self, now_ns + 7200 * 10**9), 'spawned')
                self.assertEqual(observation.verdict(self.decision), 'renewed')
                self.assertNotEqual(approval.read_bytes(), original)
                self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
                self.assertEqual(len(self.train_calls), counts[0] + 1)

    def test_settled_maintenance_refusals_are_not_reoffered(self):
        for index, point in enumerate(('before_publish', 'after_publish')):
            version = _ahead(self, 1 + index)
            with self.subTest(writer='current', interrupted=point):
                _stage_reapproval_settings(self, version)
                self._assert_reapproval_publication(point, version, index=index)
            with self.subTest(writer='v1.1.17', interrupted=point):
                self._run_historical_world('refusal:' + point, _CURRENT_REPLAY, stub=False)
        self._assert_pending_runtime()
        self._run_historical_world('pending-runtime', _CURRENT_REPLAY, stub=False)
        for revision in (None, '037b2200'):
            for kind in ('unsupported', 'origin_pending'):
                with self.subTest(writer=revision or 'current', carryover=kind):
                    self._assert_settled_carryover(revision, kind)

    def _assert_settled_carryover(self, revision, kind):
        from contextlib import nullcontext
        from memvane.kernel import memvane_version
        from memvane.learning import default_enrollment
        from memvane.learning.tests.project import test_local_learning_settings as settings

        supported = default_enrollment.carry_supported
        case = settings.CarryFixture() if kind == 'unsupported' else settings.CarryOriginPending()
        # A released writer's request runs in a world at its own version, as when it was the running release.
        released = json.loads((self.previous.tree / 'plugin.json').read_text('utf-8'))['version'] if revision else None
        running = patch.object(memvane_version, 'plugin_version', return_value=released) if revision else nullcontext()
        try:
            with running:
                case.setUp()
                validate = patch.object(default_enrollment, 'carry_supported', supported) if kind == 'unsupported' else nullcontext()
                with validate:
                    self._assert_carryover_request(case, revision, kind)
        finally:
            case.doCleanups()

    def _assert_carryover_request(self, case, revision, kind):
        from memvane.journal.api import ledger_read_json
        from memvane.learning import default_enrollment, default_renewal, selector_maintenance as maintenance
        from memvane.learning import selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector as selector, global_selector_sweep
        from memvane.runtime.api import sync_owner

        prior = case.namespace_files()
        selected = case.other
        decision = selected.decision
        self.assertEqual(default_enrollment.carry_blocked(case.project, case.root, selected.state),
                         'carryover_' + kind)
        if revision is None:
            with patch.object(maintenance.subprocess, 'Popen') as spawn, \
                    sync_owner(decision['storePath'], wait=True) as owner:
                self.assertEqual(maintenance._request_owned(decision, owner, force=True, origin='activation'),
                                 {'status': 'spawned'})
                env = spawn.call_args.kwargs['env']
        else:
            program = """
import json, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning import selector_maintenance as writer
from memvane.runtime.api import sync_owner
assert Path(writer.__file__).resolve().is_relative_to(Path(sys.argv[1]))
decision = json.loads(sys.argv[2])
with patch.object(writer.subprocess, 'Popen') as spawn, sync_owner(decision['storePath'], wait=True) as owner:
    result = writer._request_owned(decision, owner, force=True, origin='activation')
    assert result == {'status': 'spawned'}, result
    print(json.dumps({'MEMVANE_SELECTOR_REQUEST_NS': spawn.call_args.kwargs['env']['MEMVANE_SELECTOR_REQUEST_NS']}))
"""
            script = case.tmp / 'released-carry-request.py'
            script.write_text(program, encoding='utf8')
            bundle = self.previous.tree
            command = [str(case.bin / 'python3'), '-B', str(script), str(bundle),
                       json.dumps(decision, default=str)]
            code, out, err = case.run_child(command, patched=True, bundle=bundle)
            self.assertEqual(code, 0, err)
            env = json.loads(out.strip().splitlines()[-1])
        renew = default_renewal.renew
        statuses = []

        def record(*args, **kwargs):
            result = renew(*args, **kwargs)
            statuses.append(result['status'])
            return result

        fields = ('MEMVANE_SELECTOR_REQUEST_NS', 'MEMVANE_SELECTOR_REQUEST_ORIGIN')
        with patch.dict(os.environ, {key: env[key] for key in fields if key in env}), \
                patch.object(default_renewal, 'renew', side_effect=record):
            maintenance.run(case.project, force=True)
        self.assertEqual(statuses, ['carryover_' + kind])
        request = ledger_read_json(Path(decision['journalPath']).parent / maintenance.REQUEST_FILE)
        self.assertIs(maintenance._pending_request(request, decision), False)
        self.assertIn(observation.verdict(decision), (None, observation.REAPPROVAL))
        with patch.object(maintenance.subprocess, 'Popen') as spawn, \
                sync_owner(decision['storePath'], wait=True) as owner:
            for origin in ('session', 'sync'):
                self.assertEqual(maintenance._request_owned(decision, owner, force=False, origin=origin),
                                 {'status': 'skipped'})
            spawn.assert_not_called()
        with patch.object(maintenance.subprocess, 'Popen') as spawn, \
                patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': '0', 'QMD_SANDBOX': ''}):
            global_selector_sweep.reconcile(self.now)
            spawn.assert_not_called()
        self.assertEqual(case.namespace_files(), prior)
        self.assertEqual(selector.run_cycle(force_check=True,
            trainer_factory=lambda _: self.fail('settled carryover admitted training'))['status'],
            'no_eligible_projects')

    def _assert_request_origins_settled(self, decision):
        from memvane.learning import selector_maintenance
        from memvane.runtime.api import sync_owner

        with patch.object(selector_maintenance.subprocess, 'Popen') as spawn, \
                sync_owner(decision['storePath'], wait=True) as held:
            for origin in ('session', 'sync', 'global'):
                self.assertEqual(selector_maintenance._request_owned(decision, held, force=False, origin=origin),
                                 {'status': 'skipped'})
            spawn.assert_not_called()

    def _assert_reapproval_publication(self, point, version, index=0):
        from memvane.journal import api as journal
        from memvane.kernel import memvane_version
        from memvane.learning import selector_maintenance, selector_renewal_observation as observation

        now_ns = int(self.now + (index + 1) * 3600) * 10**9
        launches = []
        original = selector_maintenance._publish_running
        history = []
        publish = journal.publish_plugin_version

        def count(*args, **kwargs):
            history.append(args[2])
            return publish(*args, **kwargs)

        def stop(*args, **kwargs):
            if point == 'after_publish':
                original(*args, **kwargs)
            raise Interrupted()

        with patch.object(memvane_version, 'plugin_version', return_value=version), \
                patch.object(journal, 'publish_plugin_version', side_effect=count):
            _account_request(self, now_ns, launches)
            env, = launches
            decision = selector_maintenance._selected_route(self.project)
            started = len(self.train_calls), len(self.launches())
            with patch.object(selector_maintenance, '_publish_running', side_effect=stop):
                with self.assertRaises(Interrupted):
                    _run_detached(self, env)
            self.assertEqual(observation.verdict(decision), observation.REAPPROVAL_PENDING)
            self.assertEqual(len(history), int(point == 'after_publish'))
            _run_detached(self, env)
            self.assertEqual(observation.verdict(decision), observation.REAPPROVAL)
            self.assertEqual(journal.inspect_journal(decision['journalPath'])['maxPluginVersion'], version)
            self.assertEqual(len(history), 1)
            self._assert_request_origins_settled(decision)
            self.assertEqual(_account_renewal(self, now_ns + 1200 * 10**9), 0)
            self.assertEqual(len(history), 1)
            self.assertEqual((len(self.train_calls), len(self.launches())), started)

    def _assert_pending_runtime(self):
        project, _, _ = _selected_without_learning_runtime(self)
        with patch.object(self, 'project', project):
            self._assert_selected_runtime_pending()

    def test_pending_runtime_renews_once_after_runtime_install(self):
        from memvane.diagnostics.api import build_progress_events
        from memvane.journal.api import inspect_journal
        from memvane.kernel import memvane_version
        from memvane.learning import selector_maintenance as maintenance, selector_renewal_observation as observation
        from memvane.learning.context_learning import project_scope, selector_heal

        project, built, root = _selected_without_learning_runtime(self)
        version = _ahead(self, 3)
        self.select(host='claude', version=version, marker='pending-runtime-reopened')
        with patch.object(self, 'project', project), patch.object(memvane_version, 'plugin_version', return_value=version), \
                patch.object(selector_heal, 'official_runtime', official_runtime):
            decision = maintenance._selected_route(project)
            before = inspect_journal(decision['journalPath'])
            start = int(self.now + 3600) * 10**9
            self.assertEqual(_request_renewal(self, start), 'spawned')
            self.assertEqual(observation.verdict(decision), 'pending_runtime')
            self.assertEqual(_request_renewal(self, start + 3600 * 10**9, origin='sync'), 'skipped')
            self.assertFalse(root.exists())
            pending = inspect_journal(decision['journalPath'])
            self.assertEqual(pending['maxPluginVersion'], before['maxPluginVersion'])

            active = _install_fixture_runtime(self)
            self.assertEqual(active['status'], 'activated')
            self.assertEqual(observation.verdict(decision), observation.RUNTIME_READY)
            self.assertEqual(_request_renewal(self, start + 3600 * 10**9, origin='sync'), 'spawned')
            self.assertEqual(observation.verdict(decision), 'renewed')
            published = inspect_journal(decision['journalPath'])
            self.assertEqual((published['maxPluginVersion'], published['epoch']), (version, pending['epoch'] + 1))
            self.assertEqual(project_scope._envelope(root)['binding']['installations'][0]['version'], version)
            self.assertEqual(_request_renewal(self, start + 7200 * 10**9, origin='sync'), 'skipped')
            self.assertEqual(inspect_journal(decision['journalPath'])['epoch'], published['epoch'])
            events = build_progress_events(built.state)
            self.assertEqual(sum(row.get('event') == 'learning.selector.request'
                                 and row.get('outcome') == 'spawned' and row.get('origin') == 'sync'
                                 for row in events), 1)

    def _assert_selected_runtime_pending(self):
        from memvane.kernel import memvane_version
        from memvane.learning import selector_maintenance, selector_renewal_observation as observation
        from memvane.learning.context_learning import selector_heal

        decision = selector_maintenance._selected_route(self.project)
        with patch.object(memvane_version, 'plugin_version', return_value=_ahead(self, 3)), \
                patch.object(selector_heal, 'official_runtime', return_value=(str(self.runtime_file), None)):
            before = len(self.train_calls), len(self.launches())
            self.assertEqual(_request_renewal(self, int(self.now + 14400) * 10**9), 'spawned')
            self.assertEqual(observation.verdict(decision), 'pending_runtime')
            self._assert_request_origins_settled(decision)
            self.assertEqual((len(self.train_calls), len(self.launches())), before)

    def _assert_mixed_renewal_settlement(self, alternate):
        from memvane.diagnostics.api import build_progress_events as events
        from memvane.journal.api import inspect_journal
        from memvane.kernel import memvane_version
        from memvane.learning import api as learning, default_renewal, default_renewal_plan as plan
        from memvane.learning import selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector, learning_profile, project_scope
        from memvane.ui.runtime_adapters import learning_view

        job, = self.ledger()
        self.assertEqual(job[1], 'trained')
        fence = self.root / learning_profile.RENEWAL
        approval = self.root / project_scope.NAME
        stopped = fence.read_bytes(), approval.read_bytes()
        counts = len(self.train_calls), len(self.launches())
        for index, version in enumerate((_ahead(self, 1), _ahead(self, 2)), 1):
            with patch.object(memvane_version, 'plugin_version', return_value=version):
                now_ns = int(self.now + index * 3600) * 10**9
                self.assertEqual(_request_renewal(self, now_ns), 'spawned')
                self.assertEqual(observation.verdict(self.decision), observation.REAPPROVAL)
                self.assertEqual(inspect_journal(self.decision['journalPath'])['maxPluginVersion'], version)
                self.assertEqual(_request_renewal(self, now_ns + 3600 * 10**9), 'skipped')
                self.assertEqual((fence.read_bytes(), approval.read_bytes()), stopped)
                inspection = learning.inspect_project(self.project)
                self.assertEqual(inspection.get('selectorReason'), observation.REAPPROVAL, inspection)
                view = learning_view(self.install_id, inspection)
                self.assertEqual((view['selectorScope'], view['selectorReason']), ('disabled', observation.REAPPROVAL))
                excluded = [event for event in events(self.state)
                            if event.get('event') == 'learning.selector.maintenance'
                            and event.get('reason') == observation.REAPPROVAL]
                self.assertEqual(len(excluded), index)
                if index == 1:
                    self.assertEqual(self.dispatch_due(), 1)
                    self.assertEqual(self.dispatch_due(), 1)
                    self.assertEqual(self.ledger(), [(job[0], 'superseded', job[2], job[3])])
                    inventory = [event.get('excludedProjectsByReason') for event in events(self.selector)
                                 if event.get('phase') == 'inventory' and event.get('outcome') == 'resolved']
                    self.assertIn({observation.REAPPROVAL: 1}, inventory)
        self.assertEqual((len(self.train_calls), len(self.launches())), counts)
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(0,)])

        _restore_approval_targets(self.root, alternate)
        self.select(host='claude', version=_ahead(self, 3), marker='new-official')
        with patch.object(memvane_version, 'plugin_version', return_value=_ahead(self, 3)):
            self.assertEqual(_request_renewal(self, int(self.now + 14400) * 10**9), 'spawned')
            self.assertEqual(observation.verdict(self.decision), 'renewed')
            self.assertFalse(fence.exists())
            renewed = project_scope._envelope(self.root)
            self.assertEqual(renewed['binding']['installations'][0]['version'], _ahead(self, 3))
            prior = default_renewal._decode(alternate)[project_scope.NAME]['proposal']
            self.assertEqual(plan._without(renewed, {'binding'}), plan._without(prior, {'binding'}))
            self.assertEqual(plan._without(renewed['binding'], plan.BINDING_DERIVED),
                             plan._without(prior['binding'], plan.BINDING_DERIVED))
            member, = global_selector.eligible_projects(strict=True)
            self.assertEqual((member['project'], member['ns_root']), (self.project, self.root))
            self.assertEqual(learning.inspect_project(self.project).get('selectorScope'), 'global')


class RenewalTicks(GlobalWakeFixture):
    """The periodic check beside a renewal that does not settle (1.1.19 cells S02-S14, S28, S30, S33, I24)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.previous = ReleasedWriter(cls, '037b2200')

    _run_historical_world = HistoricalApproval._run_historical_world

    def _run(self, boundary, cell):
        call = 'case._assert_unsettled_renewal(data)'
        self.assertEqual(_CURRENT_REPLAY.count(call), 1)
        replay = _CURRENT_REPLAY.replace(call, f'renewal_ticks_1119.CELLS[{cell!r}](case, data)')
        self._run_historical_world('unsettled:' + boundary, 'from memvane.learning.tests.history import renewal_ticks_1119\n'
                                   + replay, stub=False)

    def test_another_project_trains_and_the_ticks_stay_quiet(self):
        for cell in ('plain', 'floor', 'retry', 'provider'):
            with self.subTest(cell=cell):
                self._run('trained', cell)

    def test_an_open_journal_holds_the_apply_slot_for_one_trained_batch(self):
        self._run('pointer_committed', 'journal')

    def test_a_mixed_batch_yields_to_the_readable_project(self):
        for boundary in ('mixed-trained', 'mixed-pointer_committed'):
            with self.subTest(boundary=boundary):
                self._run(boundary, 'mixed')
