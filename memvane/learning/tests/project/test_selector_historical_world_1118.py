"""Released approval and gold writers feeding the current Selector."""
import inspect
import json
import os
import shutil
import subprocess
import sys
from unittest.mock import patch

from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from tests.support.case import scaled
from tests.support.released_writer import ROOT, ReleasedWriter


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
    case.select(host='claude', version='1.1.19', marker='other-owner')
    case.assertEqual(renew()['status'], 'renewed')
    alternate = renewal._read_targets(case.root)
    case.assertNotEqual(alternate[project_scope.NAME], original[project_scope.NAME])
    _restore_approval_targets(case.root, original)

    case.select(host='claude', version='1.1.18', marker='interrupted-owner')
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

    case.select(host='codex', version='1.1.18', marker='approved-codex')
    lease = selector_heal._prepare_lease(None)
    try:
        result = default_renewal.renew(case.project, case.state, case.install_id, lease_fd=lease)
        case.assertEqual(result['status'], 'renewed', result)
    finally:
        os.close(lease)
    if action in ('codex-unproved', 'codex-disabled', 'codex-source'):
        with case.assertRaises(Interrupted):
            case.cycle(force_check=True, fault=case._stop_at('trained'))
    listing = case.listing(('codex',), case.home, case.project)
    executable = str((case.bin / 'codex').resolve())
    recorded = host_inventory.recorded('codex', 'project', case.home, case.project, executable,
                                       lambda _: listing, short_seconds=host_inventory.PROJECT_LISTING_SECONDS)
    case.assertEqual(recorded, listing)
    cache = host_inventory._read_cache(case.home, 'codex', 'project', case.project)
    case.assertEqual(cache['stamp'], host_inventory._records_stamp('codex', case.home, case.project, executable))
    previous = case.running
    case.select(host='codex', version='1.1.19', marker='current-codex')
    if action == 'codex-stale':
        config = case.project / '.codex/config.toml'
        config.parent.mkdir(mode=0o700, exist_ok=True)
        config.write_text('# fixture record changed\n', encoding='utf8')
    shutil.rmtree(previous)
    case.assertNotEqual(cache['stamp'], host_inventory._records_stamp('codex', case.home, case.project, executable))
    return {'listed': listing, 'removed': str(previous)}


def _request_renewal(case, now_ns):
    from memvane.learning import selector_maintenance as maintenance
    from memvane.runtime.api import sync_owner

    decision = maintenance._selected_route(case.project)
    with patch.object(maintenance.time, 'time_ns', return_value=now_ns), \
            patch.object(maintenance.subprocess, 'Popen') as spawn:
        with sync_owner(decision['storePath'], wait=True) as owner:
            status = maintenance._request_owned(decision, owner, force=False, origin='global')['status']
        if status == 'spawned':
            spawn.assert_called_once()
            env = spawn.call_args.kwargs['env']
            with patch.dict(os.environ, {key: env[key] for key in (
                    'MEMVANE_SELECTOR_REQUEST_NS', 'MEMVANE_SELECTOR_REQUEST_ORIGIN')}):
                maintenance.run(case.project, force=True)
        else:
            spawn.assert_not_called()
    return status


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
case = GlobalWakeFixture()
try:
    case.setUp()
    extra = {'tick': case.tick, 'temp': str(case.tmp), 'queue': str(case.queue.root),
             'logs': str(case.logs)}
    if action == 'repeat':
        _repeat_activation(case)
    elif action == 'conflict':
        with case.assertRaises(Interrupted):
            case.cycle(force_check=True, fault=case._stop_at('trained'))
        alternate = _competing_approval(case)
        extra['alternate'] = default_renewal._pack(alternate)
    elif action.startswith('codex-'):
        extra.update(_stage_codex_inventory(case, action))
    else:
        previous = case.running
        case.select(host='claude', version='1.1.18', marker='upgrade')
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
    assert len(cases) == 1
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
        assert db.execute('SELECT count(*) FROM global_consumption').fetchone() == (1,)
finally:
    fixture.doCleanups()
'''


_CURRENT_REPLAY = '''
import json, sys
from pathlib import Path
from memvane.journal.api import select_route
from memvane.learning import default_renewal
from memvane.learning.context_learning import host_inventory
from memvane.learning.tests.project.test_selector_historical_world_1118 import HistoricalApproval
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
    case.version = '1.1.18' if data['action'] == 'conflict' else '1.1.19'
    case.host_stand_ins()
    if data['action'] == 'conflict':
        case.select(host='claude', version=case.version, marker='interrupted-owner')
        case._assert_mixed_renewal_settlement(default_renewal._unpack(data['alternate']))
    else:
        case.select(host='codex', version=case.version, marker='current-codex')
        case._assert_codex_inventory(data, real_listing)
finally:
    case.doCleanups()
'''


class HistoricalApproval(GlobalWakeFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.previous = ReleasedWriter(cls, '037b2200')

    def _run_historical_world(self, action, current=_CURRENT_WORLD, *, stub=True):
        metadata = self.tmp / ('historical-' + action + '.json')
        source = _LEGACY_HEADERS + '\n'.join(inspect.getsource(helper) for helper in (
            _repeat_activation, _restore_approval_targets, _competing_approval, _stage_codex_inventory)) + _LEGACY_WORLD
        self.previous.run(source, metadata, action)
        env = json.loads(metadata.read_text())['env']
        stub_root = env.pop('stub')
        env['PYTHONPATH'] = stub_root + os.pathsep + str(ROOT) if stub else str(ROOT)
        subprocess.run([sys.executable, '-B', '-s', '-c', current, str(metadata)], cwd=ROOT,
                       env=env, check=True, timeout=scaled(45))

    def test_same_selection_activation_keeps_one_namespace(self):
        _repeat_activation(self)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(1,)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
        self._run_historical_world('repeat')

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

    def test_codex_unproved_selection_excludes_without_endless_hold(self):
        for action in ('codex-unproved', 'codex-disabled', 'codex-source'):
            with self.subTest(outcome=action):
                self._run_historical_world(action, _CURRENT_REPLAY, stub=False)

    def _assert_codex_inventory(self, data, real_listing):
        from pathlib import Path
        from memvane.diagnostics.event_log import read as events
        from memvane.kernel import memvane_version
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.learning import selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector, host_inventory, project_scope

        action = data['action']
        good = action in ('codex-missing', 'codex-stale')
        prior = project_scope._envelope(self.root)
        cache = host_inventory._cache_path(self.home, 'codex', 'project', self.project)
        before = cache.read_bytes()
        cli = []
        listing = {
            'codex-unproved': data['listed'],
            'codex-disabled': {'installed': [{**self.codex, 'enabled': False}]},
            'codex-source': {'installed': [{**self.codex, 'source': {'source': 'git', 'url': 'https://example.invalid/new.git'}}]},
        }.get(action, {'installed': [self.codex]})

        def command(argv, account, project):
            self.assertEqual((account, project), (self.home, self.project))
            def run(_timeout):
                cli.append(argv[0])
                return listing if argv[0] == 'codex' else self.listing(argv, account, project)
            return str(self.bin / argv[0]), run

        with patch.object(memvane_version, 'plugin_version', return_value=self.version), \
                patch.object(host_inventory, '_project_listing', real_listing), \
                patch.object(host_inventory, '_listing_command', side_effect=command):
            self.assertFalse(Path(data['removed']).exists())
            with self.assertRaisesRegex(ResourceDeferred, 'global_inventory_unverified'):
                global_selector.eligible_projects(strict=True)
            self.assertEqual((cli, cache.read_bytes()), ([], before))
            self.assertEqual(self.train_calls, [])
            if not good:
                job, = self.ledger()
                self.assertEqual(job[1], 'trained')
            now_ns = int(self.now + 3600) * 10**9
            self.assertEqual(_request_renewal(self, now_ns), 'spawned')
            self.assertEqual(cli.count('codex'), 1)
            refreshed = [row for row in events(self.state) if row.get('event') == 'learning.selector.inventory'
                         and row.get('inventoryHost') == 'codex' and row.get('outcome') == 'refreshed']
            self.assertEqual(len(refreshed), 1)
            self.assertEqual(_request_renewal(self, now_ns + 3600 * 10**9), 'skipped')
            if good:
                self.assertEqual(observation.verdict(self.decision), 'renewed')
                self.assertNotEqual(project_scope._envelope(self.root), prior)
                member, = global_selector.eligible_projects(strict=True)
                self.assertEqual((member['project'], member['ns_root']), (self.project, self.root))
                self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
                self.assertEqual(len(self.train_calls), 1)
                self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
            else:
                self.assertIn(observation.verdict(self.decision), (observation.EXECUTION_CHANGED, observation.REAPPROVAL,
                                                                  'renewal_source_changed'))
                self.assertEqual(global_selector.eligible_projects(strict=True), [])
                self.assertEqual(self.dispatch_due(), 1)
                self.assertEqual(self.dispatch_due(), 1)
                self.assertEqual(self.ledger(), [(job[0], 'superseded', job[2], job[3])])
                self.assertEqual(self.train_calls, [])
                self.assertEqual(project_scope._envelope(self.root), prior)

    def _assert_mixed_renewal_settlement(self, alternate):
        from memvane.diagnostics.event_log import read as events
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
        for index, version in enumerate(('1.1.18', '1.1.19'), 1):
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
        self.select(host='claude', version='1.1.20', marker='new-official')
        with patch.object(memvane_version, 'plugin_version', return_value='1.1.20'):
            self.assertEqual(_request_renewal(self, int(self.now + 14400) * 10**9), 'spawned')
            self.assertEqual(observation.verdict(self.decision), 'renewed')
            self.assertFalse(fence.exists())
            renewed = project_scope._envelope(self.root)
            self.assertEqual(renewed['binding']['installations'][0]['version'], '1.1.20')
            prior = default_renewal._decode(alternate)[project_scope.NAME]['proposal']
            self.assertEqual(plan._without(renewed, {'binding'}), plan._without(prior, {'binding'}))
            self.assertEqual(plan._without(renewed['binding'], plan.BINDING_DERIVED),
                             plan._without(prior['binding'], plan.BINDING_DERIVED))
            member, = global_selector.eligible_projects(strict=True)
            self.assertEqual((member['project'], member['ns_root']), (self.project, self.root))
            self.assertEqual(learning.inspect_project(self.project).get('selectorScope'), 'global')
