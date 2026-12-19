"""Released approval and gold writers feeding the current Selector."""
import inspect
import json
import os
import subprocess
import sys

from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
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


_LEGACY_HEADERS = '''
import json, os, shutil, sys
from pathlib import Path
from memvane.learning.context_learning import project_scope
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
Path(project_scope.__file__).resolve().relative_to(Path.cwd())
'''

_LEGACY_WORLD = '''
metadata, action = sys.argv[1:]
case = GlobalWakeFixture()
try:
    case.setUp()
    if action == 'repeat':
        _repeat_activation(case)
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
        'coord': str(case.coord.root), 'now': case.now, 'install_id': case.install_id, 'action': action,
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


class HistoricalApproval(GlobalWakeFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.previous = ReleasedWriter(cls, '037b2200')

    def _apply_historical_gold(self, action):
        metadata = self.tmp / ('historical-' + action + '.json')
        source = _LEGACY_HEADERS + inspect.getsource(_repeat_activation) + _LEGACY_WORLD
        self.previous.run(source, metadata, action)
        env = json.loads(metadata.read_text())['env']
        env['PYTHONPATH'] = env.pop('stub') + os.pathsep + str(ROOT)
        subprocess.run([sys.executable, '-B', '-s', '-c', _CURRENT_WORLD, str(metadata)], cwd=ROOT,
                       env=env, check=True, timeout=scaled(45))

    def test_same_selection_activation_keeps_one_namespace(self):
        _repeat_activation(self)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), 1)
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(1,)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
        self._apply_historical_gold('repeat')

    def test_upgrade_rebinds_verified_default_namespace_with_or_without_old_cache(self):
        for action in ('keep', 'remove'):
            with self.subTest(prior_cache=action):
                self._apply_historical_gold(action)
