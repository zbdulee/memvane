"""Official cache renewal and durable request evidence in an isolated HOME."""
import json
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from memvane.learning import default_renewal, default_renewal_plan as planning, selector_maintenance
from memvane.learning.context_learning import bundle_adapter
from memvane.learning.context_learning import learning_profile, project_scope, selector_heal
from memvane.learning.tests.integration import global_admission_fixture
from memvane.learning.tests.renewal_fixture import RenewalFixture
from tests.support.case import FixtureCase
from tests.support.released_writer import ReleasedWriter, ROOT

SELECTOR_WARM = selector_heal.warm


FIRST_RELEASE = r'''
import json, shutil, sys
from pathlib import Path
from memvane.learning.context_learning import project_scope, seam, shared as released_shared, store
from memvane.learning.context_learning.contracts import digest
from memvane.learning.tests.fake_teacher_cli_121 import edit_sample
from memvane.learning.tests.integration.test_global_selector import _TwoProjectGlobalFixture
from memvane.settings.api import find_project_config
source = Path.cwd()
assert Path(project_scope.__file__).is_relative_to(source)
actual_snapshot = project_scope._code_snapshot
origin = sys.argv[2]
class InstalledRelease(_TwoProjectGlobalFixture):
    whole_bundle = True
    def select(self, host='claude', version='1.1.15', marker='A'):
        return super().select(origin, version, marker)
    def bundle(self, host, version, marker):
        root = self.home/('.'+host)/'plugins/cache/memvane-marketplace/memvane'/version
        shutil.copytree(source, root, dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__'))
        return root
    def snapshot(self, root, home):
        return actual_snapshot(root, home)
    def _enroll_second_project(self):
        return self.fixture, self.built, self.root
case = InstalledRelease()
try:
    case.setUp()
    sample, bodies = edit_sample('historical-cache-gold', host='claude')
    sources = {key: '---\ntitle: Fixture card\n---\n' + body for key, body in bodies.items()}
    for row in sample['candidates']:
        row['revision_sha256'] = digest(sources[row['candidate_id']])
    cfg = find_project_config(str(case.project))['config']
    assert store.capture(sample, enabled=True, state_dir=seam._private_state(cfg, case.project),
                         compact_sources=sources) == 'stored'
    assert released_shared.enqueue(cfg, case.project, sample, sources) == 'queued'
    outcome = case.run_project(case.project)
    assert outcome['teacher']['outcomes'] == ['gold'], outcome
    result = {key: str(getattr(case, key)) for key in (
        'home', 'project', 'root', 'model', 'runtime', 'running', 'runtime_file')}
    result['install'] = str(case.state)
    result['decision'] = case.decision
    result['claude'] = case.claude
    result['codex'] = case.codex
    Path(sys.argv[1]).write_text(json.dumps(result))
finally:
    case.doCleanups()
'''

RELEASE_REQUEST = r'''
import json, os, sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from memvane.learning import selector_maintenance
from memvane.runtime.api import sync_owner
from tests.support.fake_provider import FixtureProvider
assert Path(selector_maintenance.__file__).is_relative_to(Path.cwd())
data = json.loads(Path(sys.argv[1]).read_text())
decision = data['decision']
os.environ['HOME'] = data['home']
os.environ['MEMVANE_TEST_RUNTIME_ROOT'] = data['runtime']
fixture = TestCase()
FixtureProvider().install(fixture)
try:
    with patch.object(selector_maintenance.subprocess, 'Popen') as detached, \
         sync_owner(Path(decision['storePath']), wait=True) as owner:
        result = selector_maintenance._request_owned(decision, owner, force=False)
        assert result == {'status': 'spawned'}, result
        detached.assert_called_once()
finally:
    fixture.doCleanups()
'''


class HistoricalCacheRenewal(FixtureCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.first = ReleasedWriter(cls, '8e3652fb')
        cls.republication = ReleasedWriter(cls, 'e1113958')
        cls.previous = ReleasedWriter(cls, '037b2200')

    def _replace_released_cache(self, origin):
        meta = self.tmp / (origin + '-historical-fixture.json')
        self.first.run(FIRST_RELEASE, meta, origin, timeout_seconds=90)
        data = json.loads(meta.read_text())
        prior = Path(data['running'])
        shutil.rmtree(prior)
        shutil.copytree(self.republication.tree, prior)
        self.previous.run(RELEASE_REQUEST, meta)
        self.assertTrue((Path(data['install']) / selector_maintenance.REQUEST_FILE).is_file())
        return data

    def _install_upgrade(self, data, *, mismatch):
        home = Path(data['home'])
        roots, listing = {}, {}
        for host in ('claude', 'codex'):
            market = 'fixture-other-market' if host == 'codex' and mismatch == 'marketplace' else 'memvane-marketplace'
            current = home / ('.' + host) / 'plugins/cache' / market / 'memvane/1.1.18'
            current.mkdir(mode=0o700, parents=True)
            for directory in ('memvane', 'entry', 'hooks', '.claude-plugin', '.codex-plugin'):
                shutil.copytree(ROOT / directory, current / directory, ignore=shutil.ignore_patterns('__pycache__'))
            for name in ('package.json', 'plugin.json', '.claude-plugin/plugin.json', '.codex-plugin/plugin.json'):
                manifest = {**json.loads((ROOT / name).read_text()), 'version': '1.1.18'}
                (current / name).write_text(json.dumps(manifest))
            roots[host] = current
            listing[host] = {**data[host], 'version': '1.1.18'}
        listing['claude']['installPath'] = str(roots['claude'])
        if mismatch == 'marketplace':
            listing['codex'].update(marketplaceName='fixture-other-market', pluginId='memvane@fixture-other-market')
        if mismatch == 'scope':
            listing['codex'].update(scope='project', projectPath=data['project'])
        plugins = home / '.claude/plugins'
        claude = listing['claude']
        install = {key: claude[key] for key in ('scope', 'version', 'installPath')}
        (plugins/'installed_plugins.json').write_text(json.dumps({'plugins': {claude['id']: [install]}}))
        return roots, listing

    def _check_upgrade_world(self, origin, order, *, mismatch=None):
        from unittest import TestCase
        from memvane.diagnostics.api import build_progress_events as events
        from memvane.journal.api import ledger_read_json
        from memvane.kernel import memvane_version
        from memvane.learning import selector_renewal_observation as observation
        from memvane.learning.context_learning import global_selector, global_selector_apply, global_selector_read
        from memvane.learning.tests.integration.test_global_selector import READY, _RecordingTrainer
        from memvane.runtime.api import coordinator, sync_owner
        from tests.support.fake_provider import FixtureProvider

        data = self._replace_released_cache(origin)
        roots, listing = self._install_upgrade(data, mismatch=mismatch)
        decision = data['decision']
        selected = [order[0]]
        root, project, state = (Path(data[key]) for key in ('root', 'project', 'install'))
        request = ledger_read_json(state / selector_maintenance.REQUEST_FILE)['requestedNs']

        def bundle_listing(argv, *_):
            return {'installed': [listing[argv[0]]]}

        fixture = TestCase()
        with patch.dict(os.environ, {'HOME': data['home'], 'MEMVANE_TEST_RUNTIME_ROOT': data['runtime'],
                                     'MEMVANE_SELECTOR_REQUEST_NS': str(request),
                                     'MEMVANE_SELECTOR_REQUEST_ORIGIN': 'global'}), \
                patch.object(memvane_version, 'plugin_version', return_value='1.1.18'), \
                patch('memvane.learning.context_learning.host_inventory._project_listing', side_effect=bundle_listing), \
                patch('memvane.learning.context_learning.adapter_binding._codex_installed',
                      return_value=listing['codex']), \
                patch.object(bundle_adapter, 'running_adapter', side_effect=lambda: roots[selected[0]] /
                             'memvane/learning/context_learning/adapter.py'), \
                patch.object(bundle_adapter, '__file__', str(roots[order[0]] / 'memvane/learning/context_learning/bundle_adapter.py')), \
                patch.object(selector_heal, 'official_runtime', return_value=(data['runtime_file'], data['model'])), \
                patch.object(selector_maintenance, '_heal_and_warm', return_value=None):
            FixtureProvider().install(fixture)
            try:
                coord_root = Path(data['home']) / 'resources'
                coord_root.mkdir(mode=0o700)
                clock = coordinator(coord_root, clock=lambda: 1000., wall=lambda: 1796330000.)
                old = project_scope._envelope(root)
                selector_maintenance.run(project, force=True)
                after = project_scope._envelope(root)
                if mismatch:
                    self.assertEqual(after, old)
                    self.assertEqual(global_selector.eligible_projects(strict=False), [])
                    global_selector.run_cycle(now=1796330000., force_check=True, coordinator=clock,
                        resource_probe=lambda _: {**READY, 'observed_at_mono': 1000.},
                        trainer_factory=lambda _: self.fail('unproved approval admitted training'))
                    self.assertEqual(project_scope._envelope(root), old)
                    return
                self.assertEqual(after['binding']['installations'][0]['root'], str(roots[order[0]]))
                self.assertEqual(planning._without(old, {'binding'}), planning._without(after, {'binding'}))
                self.assertEqual(planning._without(old['binding'], planning.BINDING_DERIVED),
                                 planning._without(after['binding'], planning.BINDING_DERIVED))
                self.assertEqual(observation.verdict(decision), 'renewed')
                if len(order) == 2:
                    selected[0] = order[1]
                    lease = selector_heal._prepare_lease(None)
                    try:
                        repeated = default_renewal.renew(project, state, decision['installId'], lease_fd=lease)
                    finally:
                        os.close(lease)
                    self.assertEqual(repeated, {'status': 'current'})
                    self.assertEqual(project_scope._envelope(root), after)
                    selected[0] = order[0]
                with patch.object(selector_maintenance.subprocess, 'Popen') as spawn, \
                        sync_owner(decision['storePath'], wait=True) as owner:
                    self.assertEqual(selector_maintenance._request_owned(decision, owner, force=False, origin='global'),
                                     {'status': 'skipped'})
                    spawn.assert_not_called()
                rows = events(state)
                notes = [row['notes'] for row in rows if row.get('event') == 'learning.selector.maintenance'
                         and row.get('outcome') == 'renewed' and 'notes' in row]
                self.assertEqual(notes, [['renewal_previous_bundle_changed']])
                self.assertEqual(len([row for row in rows if row.get('event') == 'learning.selector.request'
                                      and row.get('outcome') == 'spawned']), 1)
                self.assertFalse(any(row.get('reason') == observation.REAPPROVAL for row in rows))
                checked = global_selector_read._verified_namespace(root, fresh_inventory=False,
                                                                  strict=True, target_family=None)
                member, = global_selector.eligible_projects(strict=True)
                self.assertEqual(member, checked)
                self.assertEqual((member['project'], member['ns_root']), (project, root))
                train_calls = []
                result = global_selector.run_cycle(now=1796330000., force_check=True, coordinator=clock,
                    resource_probe=lambda _: {**READY, 'observed_at_mono': 1000.},
                    trainer_factory=lambda _: _RecordingTrainer(train_calls),
                    load_verifier=lambda command, row, _: {
                        'status': 'prepared' if command == 'prepare' else 'activated', 'token': row['apply_id']})
                self.assertEqual((result['status'], len(train_calls)), ('applied', 1))
                groot = global_selector.global_root()
                self.assertEqual(global_selector_apply.read_journal(groot)['phase'], 'activated')
                with global_selector._db(groot, read_only=True) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM global_consumption').fetchone(), (1,))
            finally:
                fixture.doCleanups()

    def test_official_v1115_republication_renews_on_upgrade(self):
        self._check_upgrade_world('claude', ('claude',))

    def test_official_predecessor_renewal_is_host_order_independent(self):
        for origin in ('claude', 'codex'):
            for order in (('claude', 'codex'), ('codex', 'claude')):
                with self.subTest(approval_host=origin, order=order):
                    self._check_upgrade_world(origin, order)
        for mismatch in ('marketplace', 'scope'):
            with self.subTest(refusal=mismatch):
                self._check_upgrade_world('claude', ('codex',), mismatch=mismatch)


class RenewalBoundaries(RenewalFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.previous = ReleasedWriter(cls, '037b2200')

    def test_current_renewal_recovers_each_interrupted_target_write(self):
        write = default_renewal._restore_bytes
        for index in range(len(planning.TARGETS) * 2):
            boundary, after = divmod(index, 2)
            with self.subTest(boundary=boundary, after=after):
                self.select(version='1.0.' + str(16 + index), marker=str(index))
                calls = []
                def interrupt(path, *args, **kwargs):
                    calls.append(path)
                    if len(calls) == boundary + 1 and not after:
                        raise InterruptedError('before publish')
                    write(path, *args, **kwargs)
                    if len(calls) == boundary + 1 and after:
                        raise InterruptedError('after publish')
                with patch.object(default_renewal, '_restore_bytes', side_effect=interrupt):
                    with self.assertRaises(InterruptedError):
                        self.renew()
                self.assertTrue((self.root / learning_profile.RENEWAL).is_file())
                with self.assertRaisesRegex(ValueError, 'project_scope_renewal_pending'):
                    project_scope._envelope(self.root)
                self.assertEqual(self.renew()['status'], 'renewed')
                self.assertFalse((self.root / learning_profile.RENEWAL).exists())
                self.assertEqual(self.renew()['status'], 'current')

    def test_late_codex_update_reopens_evidence_on_same_resident_version(self):
        from copy import deepcopy
        from memvane.learning import selector_renewal_observation as observation
        from memvane.runtime.api import sync_owner

        prior_host = deepcopy(self.codex)
        self.select()
        newest = self.codex
        self.codex = prior_host
        decision = {**self.decision, 'state': 'selected'}
        journal_row = {'state': 'selected', 'installId': 'fixture', 'maxPluginVersion': '1.0.15'}
        with patch('memvane.journal.api.inspect_journal', return_value=journal_row), \
                patch.object(selector_maintenance, '_heal_and_warm', return_value=None), \
                patch.object(selector_maintenance.subprocess, 'Popen') as spawn:
            lease = selector_heal._prepare_lease(None)
            try:
                result = selector_maintenance._settle_namespace(
                    self.project, decision, lease, False, {'status': 'preserved'}, self.fail)
                self.assertIs(result, True)
                self.assertEqual(observation.verdict(decision), observation.EXECUTION_CHANGED)
            finally:
                os.close(lease)

            with sync_owner(self.store, wait=True) as owner:
                for _ in range(3):
                    retry = selector_maintenance._request_owned(decision, owner, force=False, origin='global')
                    self.assertEqual(retry, {'status': 'skipped'})
                spawn.assert_not_called()
                (self.home/'.codex/config.toml').write_text('# fixture host metadata changed\n')
                self.codex = newest
                self.assertEqual(observation.verdict(decision), 'changed')
                retry = selector_maintenance._request_owned(decision, owner, force=False, origin='global')
                self.assertEqual(retry['status'], 'spawned')
                spawn.assert_called_once()
        self.assertEqual(self.renew()['status'], 'renewed')
        from memvane.learning.tests.history import test_selector_historical_world_1118 as historical

        for outcome in ('current', 'disabled'):
            with self.subTest(codex=outcome):
                historical.HistoricalApproval._run_historical_world(
                    self, 'codex-late:' + outcome, historical._CURRENT_REPLAY, stub=False)


class SameVersionCacheRenewal(global_admission_fixture.GlobalWakeFixture):
    def test_same_version_republication_preserves_existing_renewal(self):
        from memvane.diagnostics.api import build_progress_events as events
        from memvane.learning import api as learning
        from memvane.learning.context_learning import global_selector, global_selector_apply, inference_service, warm_lifecycle
        from memvane.runtime.api import sync_owner

        original = project_scope._envelope(self.root)
        row = original['binding']['installations'][0]
        release = {**{key: row[key] for key in ('version', 'codeSha256', 'executableSha256', 'adapterSha256')},
                   row['host']: row['manifestSha256']}
        self.select(host=row['host'], version=row['version'], marker='republication')
        self.assertEqual(str(self.running), row['root'])
        self.assertNotEqual(self.code(), row['codeSha256'])
        with patch.object(planning, 'PUBLISHED_PREDECESSORS', (release,)), \
                patch.object(default_renewal, 'renew', wraps=default_renewal.renew) as renew:
            with patch.dict(os.environ), patch.object(selector_maintenance.subprocess, 'Popen') as spawn, \
                    sync_owner(self.decision['storePath'], wait=True) as owner:
                # Exercise activation's request even in the isolated HOME.
                os.environ.pop('QMD_SETUP_GUARD_FIXTURE', None)
                result = learning.request_selector_maintenance(self.decision, force=True, owner=owner)
                self.assertEqual(result, {'status': 'spawned'})
                spawn.assert_called_once()
                child = spawn.call_args.kwargs['env']
            with patch.dict(os.environ, {key: child[key] for key in
                                        ('MEMVANE_SELECTOR_REQUEST_NS', 'MEMVANE_SELECTOR_REQUEST_ORIGIN')}), \
                    patch.object(selector_heal, 'warm', SELECTOR_WARM), \
                    patch.object(inference_service, '_policy', return_value=(None, self.policy())), \
                    patch.object(warm_lifecycle, 'attempt', return_value={'attempts': 1}):
                selector_maintenance.run(self.project, force=True)
            renewed = project_scope._envelope(self.root)
            self.assertEqual(renewed['binding']['installations'][0]['codeSha256'], self.code())
            renew.assert_called_once()
            with patch.object(selector_maintenance.subprocess, 'Popen') as spawn, \
                    sync_owner(self.decision['storePath'], wait=True) as owner:
                self.assertEqual(selector_maintenance._request_owned(self.decision, owner, force=False, origin='session'),
                                 {'status': 'skipped'})
                spawn.assert_not_called()
        outcomes = [item['outcome'] for item in events(self.state)
                    if item.get('event') == 'learning.selector.request'
                    and str(item.get('requestNs')) == child['MEMVANE_SELECTOR_REQUEST_NS']]
        self.assertEqual(outcomes, ['spawned', 'completed'])
        member, = global_selector.eligible_projects(strict=True)
        self.assertEqual(member['ns_root'], self.root)
        self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(global_selector_apply.read_journal(self.selector)['phase'], 'activated')
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
