"""Official cache renewal and durable request evidence in an isolated HOME."""
import json
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from memvane.learning import default_renewal, default_renewal_plan as planning, selector_maintenance
from memvane.learning.context_learning import learning_profile, project_scope, selector_heal, shared
from memvane.learning.tests.renewal_fixture import RenewalFixture
from tests.support.case import FixtureCase
from tests.support.released_writer import ReleasedWriter, ROOT


FIRST_RELEASE = r'''
import json, shutil, sys
from pathlib import Path
from memvane.learning.tests.renewal_fixture import RenewalFixture
from memvane.learning.context_learning import project_scope
source = Path.cwd()
assert Path(project_scope.__file__).is_relative_to(source)
actual_snapshot = project_scope._code_snapshot
class InstalledRelease(RenewalFixture):
    initial_host = 'claude'
    initial_version = '1.1.15'
    def bundle(self, host, version, marker):
        root = self.home/('.'+host)/'plugins/cache/memvane-marketplace/memvane'/version
        shutil.copytree(source, root, dirs_exist_ok=True)
        return root
    def snapshot(self, root, home):
        return actual_snapshot(root, home)
case = InstalledRelease()
case.setUp()
try:
    result = {key: str(getattr(case, key)) for key in (
        'home', 'install', 'project', 'root', 'model', 'runtime', 'running', 'store')}
    result['decision'] = case.decision
    result['claude'] = case.claude
    Path(sys.argv[1]).write_text(json.dumps(result))
finally:
    case.doCleanups()
'''

RELEASE_REQUEST = r'''
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning import selector_maintenance
from memvane.runtime.api import sync_owner
assert Path(selector_maintenance.__file__).is_relative_to(Path.cwd())
data = json.loads(Path(sys.argv[1]).read_text())
decision = {**data['decision'], 'state': 'selected'}
os.environ['HOME'] = data['home']
with patch('memvane.journal.api.inspect_journal',
           return_value={'state': 'selected', 'installId': 'fixture', 'maxPluginVersion': '1.1.15'}), \
     patch('memvane.journal.api.select_route', return_value=decision), \
     patch('memvane.journal.api.verify_selected_route_for_write', return_value={'installId': 'fixture'}), \
     patch.object(selector_maintenance.subprocess, 'Popen') as detached, \
     sync_owner(Path(data['store']), wait=True) as owner:
    result = selector_maintenance._request_owned(decision, owner, force=False)
    assert result == {'status': 'spawned'}, result
    detached.assert_called_once()
'''


class HistoricalCacheRenewal(FixtureCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.first = ReleasedWriter(cls, '8e3652fb')
        cls.republication = ReleasedWriter(cls, 'e1113958')
        cls.previous = ReleasedWriter(cls, '037b2200')

    def test_official_v1115_republication_renews_on_upgrade(self):
        meta = self.tmp / 'historical-fixture.json'
        self.first.run(FIRST_RELEASE, meta)
        data = json.loads(meta.read_text())
        home, prior, root, project, state = (
            Path(data[key]) for key in ('home', 'running', 'root', 'project', 'install')
        )
        shutil.rmtree(prior)
        shutil.copytree(self.republication.tree, prior)
        self.previous.run(RELEASE_REQUEST, meta)
        self.assertTrue((state / selector_maintenance.REQUEST_FILE).is_file())

        current = prior.with_name('1.1.18')
        current.mkdir(mode=0o700)
        for directory in ('memvane', 'entry', 'hooks', '.claude-plugin'):
            shutil.copytree(ROOT/directory, current/directory, ignore=shutil.ignore_patterns('__pycache__'))
        for name in ('package.json', '.claude-plugin/plugin.json'):
            source = ROOT/name
            manifest = {**json.loads(source.read_text()), 'version': '1.1.18'}
            (current/name).write_text(json.dumps(manifest))
        plugins = home / '.claude/plugins'
        listing = {**data['claude'], 'installPath': str(current), 'version': '1.1.18'}
        install = {'scope': 'user', 'version': '1.1.18', 'installPath': str(current)}
        (plugins/'installed_plugins.json').write_text(json.dumps({'plugins': {listing['id']: [install]}}))
        decision = {**data['decision'], 'state': 'selected'}
        with patch.dict(os.environ, {'HOME': str(home)}), \
                patch('memvane.journal.api.select_route', return_value=decision), \
                patch('memvane.journal.api.verify_selected_route_for_write', return_value={'installId': 'fixture'}), \
                patch('memvane.learning.context_learning.host_inventory._project_listing', return_value=[listing]), \
                patch.object(selector_heal, 'running_adapter',
                             return_value=current/'memvane/learning/context_learning/adapter.py'), \
                patch.object(selector_heal, 'official_runtime', return_value=(data['runtime'], data['model'])), \
                patch.object(selector_maintenance, '_heal_and_warm', return_value=None), \
                patch('memvane.diagnostics.api.emit') as emit:
            old = project_scope._envelope(root)
            lease = selector_heal._prepare_lease(None)
            try:
                step = selector_maintenance._settle_namespace(
                    project, decision, lease, False, {'status': 'preserved'}, self.fail)
                self.assertIs(step, selector_maintenance._PUBLISH)
                repeat = default_renewal.renew(project, state, decision['installId'], lease_fd=lease)
                self.assertEqual(repeat['status'], 'current')
            finally:
                os.close(lease)
            updated = project_scope._envelope(root)
            self.assertEqual(updated['binding']['installations'][0]['root'], str(current))
            self.assertEqual(planning._without(old, {'binding'}), planning._without(updated, {'binding'}))
        notes = [call.kwargs['notes'] for call in emit.call_args_list if 'notes' in call.kwargs]
        self.assertEqual(notes, [['renewal_previous_bundle_changed']])


class RenewalBoundaries(RenewalFixture):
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

    def test_same_version_republication_preserves_existing_renewal(self):
        row = project_scope._envelope(self.root)['binding']['installations'][0]
        release = {**{key: row[key] for key in ('version', 'codeSha256', 'executableSha256', 'adapterSha256')},
                   row['host']: row['manifestSha256']}
        self.select(version=row['version'], marker='republication')
        with patch.object(planning, 'PUBLISHED_PREDECESSORS', (release,)):
            self.assertEqual(self.renew()['status'], 'renewed')
            self.assertEqual(self.renew()['status'], 'current')
        self.assertEqual(project_scope._envelope(self.root)['binding']['installations'][0]['codeSha256'], self.code())
