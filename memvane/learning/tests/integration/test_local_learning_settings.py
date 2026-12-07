"""Machine-local learning settings: the state table of the settings file and the install overlay.

Each test is one cell of the state table for the rules in
``memvane/learning/README.md`` ("기계별 학습 설정"); its docstring names the cell as
settings file / installed readers / pending intent (L: no machine value in the file,
F: a released writer's values, FL≠: another machine's root, N: this bundle, O: an
older release). Inputs come from real writers: this bundle's default enrollment, the
released ``v1.1.12`` enrollment (``git archive`` of the tag, run as a child
with the same installed-host stand-ins), the real renewal, teacher-enable,
carry-forward and strip writers, and selector maintenance. The install is a real
selected install (``build_install``), so the settings reader finds the default
intent through the project's route record. Host bundles are the fixture's
synthetic cache copies with this bundle's ``memvane/settings/types.py``, or a
released tag's, as the overlay marker evidence.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import sys
from unittest import mock

from memvane.learning import default_enrollment, project_learning_setup as setup
from memvane.learning.context_learning import host_inventory, learning_profile, shared, teacher_state
from memvane.learning.context_learning.store import canonical
from memvane.learning.tests.old_bundle_121 import EnabledInstall, Interrupted, old_bundle
from memvane.settings import types as settings_types
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project

RELEASED = 'v1.1.12'
CHILD_ENROLL = '''import json, sys
from unittest import mock
cfg = json.loads(sys.argv[1])
for target, kwargs in (
        ('memvane.learning.runtime_activation.ensure_pending', {}),
        ('memvane.learning.context_learning.selector_heal.official_runtime',
         {'return_value': (cfg['runtime'], cfg['model'])}),
        ('memvane.learning.context_learning.selector_heal.pressure', {'return_value': None}),
        ('memvane.learning.context_learning.selector_heal.heal', {'return_value': {'status': 'selector_ready'}}),
        ('memvane.learning.context_learning.selector_heal.warm',
         {'return_value': {'status': 'selector_warm_current'}})):
    mock.patch(target, **kwargs).start()
from memvane.learning import default_enrollment
print(json.dumps(default_enrollment.prepare(cfg['project'], cfg['state'], cfg['installId'], lease_fd=-1)))
'''
CHILD_READ = '''import json, sys
from pathlib import Path
cfg = json.loads(sys.argv[1])
from memvane.settings import api as settings
from memvane.journal import api as journal
from memvane.learning.context_learning import learning_profile
raw = json.loads(Path(cfg['settings']).read_text(encoding='utf8'))
config = settings.load_project_config(cfg['project'])
decision = journal.select_route(cfg['project'], action='recall')
print(json.dumps({'route': decision.get('state'),
                  'invalid': settings.normalize_config(raw).get('learningSettingsInvalid'),
                  'selectionRoot': (None if learning_profile.selection_root(config, Path(cfg['project'])) is None
                                    else 'found')}))
'''


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class LocalInstall(EnabledInstall):
    """A selected install with the learning runtime stand-ins; no enrollment yet."""

    teacher_off = False
    # The tag whose ``memvane/settings/types.py`` a new host bundle copy carries (None: this bundle's).
    types_tag = None

    def bundle(self, host, version, marker):
        root = super().bundle(host, version, marker)
        source = (Path(settings_types.__file__) if self.types_tag is None
                  else old_bundle(self.types_tag) / 'memvane/settings/types.py')
        target = root / 'memvane/settings/types.py'
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
        return root

    def select(self, host='codex', version='1.0.16', marker='B', types_tag=None):
        """Both hosts list one enabled bundle of ``version`` (the Codex copy exists too)."""
        self.types_tag = types_tag
        try:
            super().select(host=host, version=version, marker=marker)
            self.bundle('codex', version, marker)
        finally:
            self.types_tag = None

    def setUp(self):
        FixtureCase.setUp(self)
        from memvane.kernel import hook_budget
        original_shared = shared.__file__
        self.addCleanup(setattr, shared, '__file__', original_shared)
        budget = mock.patch.object(hook_budget, '_deadline', None)
        budget.start()
        self.addCleanup(budget.stop)
        self.fixture = make_project(self.home)
        self.fixture.write_note('notes/heron.md', 'The emerald heron nests beside the north pond.\n')
        self.fixture.commit('fixture')
        self.project = Path(self.fixture.root).resolve()
        self.settings = self.project / '.memvane/settings.json'
        self.built = build_install(self, self.fixture)
        self.built.settle()
        self.decision = self.built.select()
        self.install_id = self.decision['installId']
        self.state = self.built.state
        self.root = default_enrollment.default_namespace(self.project, self.install_id)
        self.learning_runtime()
        from memvane.kernel.memvane_version import plugin_version
        self.version = plugin_version()
        self.host_stand_ins()
        # The strip reads each host's listing run now; the CLIs stand in the same way.
        self.patches.enter_context(mock.patch.object(host_inventory, '_fresh_project_listing',
                                                     side_effect=self.listing))
        self.fake_clis()
        self.root.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.teacher_off:
            for directory in (self.root.parent, self.root):
                directory.mkdir(mode=0o700, exist_ok=True)
            self.assertTrue(teacher_state.write_switch(self.root, False))
        self.source = self.settings.read_bytes()

    # -- writers ---------------------------------------------------------------------
    def enroll(self, expect='selected'):
        """This bundle's default enrollment."""
        result = default_enrollment.prepare(self.project, self.state, self.install_id, lease_fd=-1)
        self.assertEqual(result['status'], expect, result)
        if expect == 'selected':
            self.inference_manifest()

    def enroll_released(self, tag=RELEASED):
        """The released bundle's default enrollment, in a child with the same host stand-ins."""
        script = self.tmp / 'enroll_released.py'
        script.write_text(CHILD_ENROLL, encoding='utf8')
        cfg = {'project': str(self.project), 'state': str(self.state), 'installId': self.install_id,
               'runtime': str(self.runtime_file), 'model': str(self.model)}
        code, out, err = self.run_child([str(self.bin / 'python3'), '-B', str(script), json.dumps(cfg)],
                                        patched=True, bundle=old_bundle(tag))
        self.assertEqual(code, 0, err)
        result = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(result['status'], 'selected', result)
        self.inference_manifest()

    def released_read(self, tag=RELEASED):
        script = self.tmp / 'read_released.py'
        script.write_text(CHILD_READ, encoding='utf8')
        cfg = {'project': str(self.project), 'settings': str(self.settings)}
        code, out, err = self.run_child([str(self.bin / 'python3'), '-B', str(script), json.dumps(cfg)],
                                        patched=True, bundle=old_bundle(tag))
        self.assertEqual(code, 0, err)
        return json.loads(out.strip().splitlines()[-1])

    # -- readers ---------------------------------------------------------------------
    def file(self):
        return json.loads(self.settings.read_text(encoding='utf8'))

    def config(self):
        from memvane.settings import api as settings
        return settings.find_project_config(str(self.project))

    def selection_root(self):
        return learning_profile.selection_root(self.config()['config'], self.project)

    def read(self, name, root=None):
        from memvane.learning.context_learning.dataset import read_private_json
        return read_private_json((root or self.root) / name)

    def profile(self):
        return self.read(learning_profile.NAME)['proposal']

    def binds(self):
        return learning_profile._binding_matches(self.profile(), learning_profile.effective_settings(self.project))

    def record(self):
        return default_enrollment.record(self.project, self.state, self.install_id)['status']

    def strip(self, sha256=None):
        """The strip result; an apply runs as from an installed plugin copy (the live-write guard's test switch)."""
        with mock.patch.dict(os.environ, {'MEMVANE_TEST_ALLOW_UNINSTALLED_ROOT': '1'}):
            return default_enrollment.strip_settings(self.project, expected_sha256=sha256)

    def maintain(self):
        """One selector-maintenance pass (the hourly product step)."""
        from memvane.learning import selector_maintenance
        return selector_maintenance.run(str(self.project), force=True)

    def interrupt_renewal(self, boundary, version, state=None, install_id=None):
        """A real renewal to a newer host ``version``, stopped after its ``boundary``-th target write."""
        from memvane.learning import default_renewal as renewal
        from memvane.learning.context_learning import selector_heal
        restore = renewal._restore_bytes
        count = [0]

        def publish(*args, **kwargs):
            restore(*args, **kwargs)
            count[0] += 1
            if count[0] == boundary:
                raise Interrupted('renewal')
        self.select(host='claude', version=version, marker='B' + version)
        lease = selector_heal._prepare_lease(None)
        try:
            with mock.patch.object(renewal, '_restore_bytes', side_effect=publish):
                with self.assertRaises(Interrupted):
                    renewal.renew(self.project, state or self.state, install_id or self.install_id, lease_fd=lease)
        finally:
            os.close(lease)

    def assert_settled(self, root):
        """No transaction left in ``root``; its profile pair agrees, binds and serves the selection."""
        from memvane.learning import default_teacher_enable as enable
        from memvane.learning.context_learning.dataset import read_private_json
        self.assertFalse((root / learning_profile.RENEWAL).exists())
        self.assertFalse((root / enable.INTENT).exists())
        envelope = read_private_json(root / learning_profile.NAME)
        self.assertEqual(read_private_json(root / learning_profile.INSTALL), {**envelope, 'phase': 'activated'})
        self.assertTrue(learning_profile._binding_matches(envelope['proposal'],
                                                          learning_profile.effective_settings(self.project)))
        self.assertEqual(self.selection_root(), root)


class LocalLearningSettings(LocalInstall):
    def test_new_writer_leaves_settings_file_bytes_unchanged(self):
        """L/N/none: the enrollment writes no learning block; the install overlay supplies it."""
        self.enroll()
        self.assertEqual(self.settings.read_bytes(), self.source)
        self.assertNotIn(str(self.home), self.settings.read_text(encoding='utf8'))
        found = self.config()
        self.assertEqual(found['localLearning']['sharedLearning']['root'], str(self.root))
        self.assertEqual(found['config']['sharedLearning']['root'], str(self.root))
        self.assertEqual(self.selection_root(), self.root)
        self.assertTrue(self.binds())
        self.assertEqual(self.read(setup.NAME)['targetSettingsSha256'], sha(self.settings))
        # The next maintenance pass finds the activated profile and writes nothing.
        self.assertEqual(self.record(), 'preserved')
        self.enroll(expect='preserved')
        self.assertEqual(self.settings.read_bytes(), self.source)
        self.assertEqual(sorted(p.name for p in self.root.glob(learning_profile.NAME)), [learning_profile.NAME])

    def test_released_writer_file_is_read_as_written(self):
        """F/N/none: a released enrollment's settings keep working; nothing rewrites them."""
        self.enroll_released()
        written = self.settings.read_bytes()
        self.assertEqual(self.file()['sharedLearning']['root'], str(self.root))
        # The released writer leaves exactly the signed settings (``released_settings_bytes``).
        self.assertEqual(written, (canonical(self.profile()['settings']) + '\n').encode())
        # Its root is this namespace: the local profile's blocks are the file's own.
        found = self.config()
        self.assertEqual(found['localLearning'], {key: self.file()[key] for key in ('contextLearning', 'sharedLearning')})
        self.assertEqual(found['config']['sharedLearning']['root'], str(self.root))
        self.assertEqual(self.selection_root(), self.root)
        self.assertTrue(self.binds())
        self.assertEqual(self.record(), 'preserved')
        self.enroll(expect='preserved')
        self.assertEqual(self.settings.read_bytes(), written)

    def test_released_reader_after_new_writer_keeps_route_and_reads_valid_settings(self):
        """L/N+O/none: an older host loses only the learned selection; no route refusal, no invalid settings."""
        self.enroll()
        released = self.released_read()
        self.assertEqual(released, {'route': 'candidate', 'invalid': None, 'selectionRoot': None})
        self.assertEqual(self.released_read('v1.1.11')['invalid'], None)
        self.assertEqual(self.selection_root(), self.root)

    def test_settings_root_of_another_machine_yields_to_local_namespace(self):
        """FL≠/N/none: a committed root that does not exist here is replaced by this machine's namespace."""
        self.enroll()
        foreign = dict(self.profile()['settings'])
        foreign['sharedLearning'] = {**foreign['sharedLearning'],
                                     'root': str(self.root).replace(str(self.home), '/Users/teammate')}
        # The released writer's bytes for that machine (canonical JSON, one newline).
        self.write(self.settings, foreign)
        self.assertEqual(self.config()['config']['sharedLearning']['root'], str(self.root))
        self.assertEqual(self.selection_root(), self.root)
        self.assertTrue(self.binds())
        self.assertEqual(self.record(), 'preserved')

    def test_enrollment_under_another_machines_root_writes_nothing(self):
        """FL≠/N/none before enrollment: the other machine's root no longer blocks this machine."""
        self.write(self.settings, {'name': self.file()['name'], 'contextLearning': {'autoCycle': True, 'capture': True},
                                   'sharedLearning': {'autoApply': True, 'enabled': True,
                                                      'profile': learning_profile.SCHEMA,
                                                      'root': '/Users/teammate/memvane/live-selection/x'}})
        before = self.settings.read_bytes()
        self.enroll()
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(self.selection_root(), self.root)
        self.assertTrue(self.binds())

    def test_file_opt_out_wins_over_local_profile(self):
        """F(false)/N/none: a committed false turns learning off on every machine."""
        self.enroll()
        self.write(self.settings, {**self.file(), 'contextLearning': {'capture': False}})
        self.assertIs(self.config()['config']['contextLearning']['capture'], False)
        self.assertEqual(self.record(), 'disabled')
        self.assertFalse(self.binds())
        with self.assertRaisesRegex(ValueError, 'profile_settings_changed'):
            learning_profile.selection_enabled(self.root, self.project)

    def test_interrupted_new_enrollment_recovers_without_touching_settings(self):
        """∅/N at each activation boundary: the next pass recovers and enrolls once; the file never changes."""
        real = setup.activate
        for boundary in ('prepared', 'scope_written', 'intent', 'settings_written', 'profile_written'):
            with self.subTest(boundary=boundary):
                def stop(reached, boundary=boundary):
                    if reached == boundary:
                        raise Interrupted(reached)
                with mock.patch.object(setup, 'activate',
                                       side_effect=lambda plan, accepted_sha256: real(
                                           plan, accepted_sha256=accepted_sha256, fault=stop)):
                    with self.assertRaises(Interrupted):
                        default_enrollment.prepare(self.project, self.state, self.install_id, lease_fd=-1)
                self.assertEqual(self.settings.read_bytes(), self.source)
                self.assertIsNone(self.config()['localLearning'])
                self.enroll()
                self.assertEqual(self.settings.read_bytes(), self.source)
                self.assertEqual(self.read(setup.NAME)['phase'], 'activated')
                self.assertEqual(self.read(learning_profile.INSTALL)['phase'], 'activated')
                self.assertTrue(self.binds())
                # The next boundary starts from a fresh namespace.
                self.reset_namespace()

    def reset_namespace(self):
        import shutil
        shutil.rmtree(self.root)
        self.root.mkdir(mode=0o700)


class OverlayRules(LocalInstall):
    """Where the overlay applies and where the reader looks, against the real writers' records."""

    def foreign(self, root):
        """The released writer's file shape naming ``root`` (canonical JSON, one newline)."""
        settings = dict(self.profile()['settings'])
        settings['sharedLearning'] = {**settings['sharedLearning'], 'root': str(root)}
        self.write(self.settings, settings)

    def test_unusable_root_of_this_machine_yields_like_another_machines(self):
        """FL≠/N/none with a path that exists here but is no safe namespace: the local profile applies."""
        self.enroll()
        shared_dir = self.tmp / 'shared-0755'
        shared_dir.mkdir(mode=0o755)
        shared_dir.chmod(0o755)
        regular = self.tmp / 'regular'
        regular.write_text('x', encoding='utf8')
        dangling = self.tmp / 'dangling'
        dangling.symlink_to(self.tmp / 'missing')
        for path in (shared_dir, regular, dangling):
            with self.subTest(path=path.name):
                self.foreign(path)
                self.assertEqual(self.config()['config']['sharedLearning']['root'], str(self.root))
                self.assertEqual(self.selection_root(), self.root)
                self.assertTrue(self.binds())
                self.assertEqual(self.record(), 'preserved')

    def test_safe_root_of_another_namespace_is_read_as_written(self):
        """FL=/N/none: a root that is a safe namespace here wins over the local profile."""
        self.enroll()
        other = self.tmp / 'explicit'
        other.mkdir(mode=0o700)
        self.foreign(other)
        self.assertIsNone(self.config()['localLearning'])
        self.assertEqual(self.config()['config']['sharedLearning']['root'], str(other))
        self.assertFalse(self.binds())

    def test_activation_under_a_file_naming_this_namespace_adds_no_key(self):
        """F(root only)/N/none: activation reads the overlay and leaves the file's bytes alone."""
        name = self.file()['name']
        self.write(self.settings, {'name': name, 'contextLearning': {'autoCycle': True, 'capture': True},
                                   'sharedLearning': {'enabled': True, 'profile': learning_profile.SCHEMA,
                                                      'root': str(self.root)}})
        before = self.settings.read_bytes()
        self.enroll()
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertNotIn('autoApply', self.file()['sharedLearning'])
        self.assertEqual(self.selection_root(), self.root)
        self.assertTrue(self.binds())

    def test_route_record_names_the_install_only_with_every_field(self):
        """A route record that is not the active state-format record of this project gives no overlay."""
        from memvane.settings import config as settings_config
        self.enroll()
        route = settings_config.project_dir.folder(self.project) / 'route.json'
        original = route.read_bytes()
        mode = route.stat().st_mode & 0o777
        record = json.loads(original)
        self.assertIsNotNone(self.config()['localLearning'])
        try:
            for name, value in (('only id', {'installId': self.install_id}),
                                ('format 1', {**record, 'stateFormat': 1}),
                                ('format true', {**record, 'stateFormat': True}),
                                ('released', {**record, 'status': 'released'}),
                                ('other project', {**record, 'projectRoot': str(self.tmp)}),
                                ('other state', {**record, 'stateRoot': str(self.tmp)}),
                                ('older schema', {**record, 'schema': 'memvane-route-v3'})):
                with self.subTest(record=name):
                    route.write_bytes(json.dumps(value).encode())
                    route.chmod(mode)
                    self.assertIsNone(settings_config.route_install_id(self.project))
                    self.assertIsNone(self.config()['localLearning'])
        finally:
            route.write_bytes(original)
            route.chmod(mode)
        self.assertEqual(settings_config.route_install_id(self.project), self.install_id)

    def test_reader_and_writers_share_the_namespace_rules(self):
        """The reader's copies of the route and namespace rules are the writers' own."""
        from memvane.learning.context_learning import selector_heal
        from memvane.route import types as route_types
        from memvane.settings import config as settings_config
        self.enroll()
        self.assertEqual((settings_config._ROUTE_SCHEMA, settings_config._ROUTE_MAX_BYTES),
                         (route_types.SCHEMA_V4, route_types.MAX_RECORD_BYTES))
        self.assertEqual((settings_config._LOCAL_INTENT, settings_config._LOCAL_INTENT_BINDING,
                          settings_config.LOCAL_INTENT_SCHEMA),
                         (default_enrollment.NAME, default_enrollment.BINDING, default_enrollment.SCHEMA))
        self.assertEqual((settings_config._LOCAL_PROFILE, settings_config._LOCAL_PROFILE_INSTALL,
                          settings_config._LOCAL_SETUP_JOURNAL),
                         (learning_profile.NAME, learning_profile.INSTALL, setup.NAME))
        self.assertEqual(settings_config.learning_namespace(self.project), selector_heal.namespace(self.project))
        # Precedence: the explicit namespace first, then the selected install's intent namespace.
        self.assertEqual(settings_config.local_learning_roots(self.project),
                         [str(selector_heal.namespace(self.project)), str(self.root)])
        self.assertEqual(learning_profile.local_namespaces(self.project),
                         [selector_heal.namespace(self.project), self.root])


class StripLearningSettings(LocalInstall):
    def setUp(self):
        super().setUp()
        self.enroll_released()
        self.released = self.settings.read_bytes()

    def test_strip_removes_machine_values_in_one_write_and_keeps_selection(self):
        """F→L(strip)/N: review, then one atomic write; the binding and selection stay."""
        review = self.strip()
        self.assertEqual(review['status'], 'review_required')
        self.assertEqual(review['settingsSha256'], sha(self.settings))
        self.assertEqual(review['removes'], ['contextLearning.autoCycle', 'contextLearning.capture',
                                             'sharedLearning.autoApply', 'sharedLearning.enabled',
                                             'sharedLearning.profile', 'sharedLearning.root'])
        self.assertEqual(self.settings.read_bytes(), self.released)
        replaced = []
        real = os.replace

        def counting(src, dst, *args, **kwargs):
            if Path(dst) == self.settings:
                replaced.append(dst)
            return real(src, dst, *args, **kwargs)
        with mock.patch('os.replace', side_effect=counting):
            result = self.strip(review['settingsSha256'])
        self.assertEqual((result['status'], result['changesApplied'], len(replaced)), ('stripped', 1, 1))
        self.assertEqual(result['settingsSha256'], sha(self.settings))
        self.assertEqual(self.file(), {key: value for key, value in json.loads(self.released).items()
                                       if key not in ('contextLearning', 'sharedLearning')})
        self.assertNotIn(str(self.home), self.settings.read_text(encoding='utf8'))
        self.assertEqual(self.selection_root(), self.root)
        self.assertTrue(self.binds())
        self.assertEqual(self.record(), 'preserved')
        self.assertEqual(self.strip()['status'], 'current')

    def test_strip_refuses_changed_bytes_and_writes_nothing(self):
        review = self.strip()
        self.write(self.settings, {**self.file(), 'skipPaths': ['build']})
        before = self.settings.read_bytes()
        self.assertEqual(self.strip(review['settingsSha256']),
                         {'status': 'rejected', 'reason': 'strip_settings_changed', 'changesApplied': 0})
        self.assertEqual(self.settings.read_bytes(), before)

    def refused(self, reason, sha256=None):
        result = self.strip(sha256)
        self.assertEqual(result, {'status': 'rejected', 'reason': reason, 'changesApplied': 0})
        self.assertEqual(self.settings.read_bytes(), self.released)

    def test_strip_refuses_while_an_older_host_is_installed(self):
        """N+O: an older enabled host reads only the file, so the strip is refused."""
        self.select(host='claude', version='1.1.11', marker='A', types_tag='v1.1.11')
        self.refused('strip_older_host_installed')

    def test_same_version_string_of_a_released_bundle_is_an_older_host(self):
        """N+O with one version string: a released ``1.1.12`` Codex copy has no overlay marker."""
        codex = self.home / '.codex/plugins/cache/memvane-marketplace/memvane' / self.version
        (codex / 'memvane/settings/types.py').write_bytes(
            (old_bundle(RELEASED) / 'memvane/settings/types.py').read_bytes())
        self.assertEqual(self.codex['version'], self.claude['version'])
        self.refused('strip_older_host_installed')
        self.refused('strip_older_host_installed', sha(self.settings))

    def test_hermes_bundle_counts_by_its_marker(self):
        """Hermes loads ``~/.hermes/plugins/memvane`` in every project: a released copy refuses, this one passes."""
        hermes = self.home / '.hermes/plugins/memvane'
        (hermes / 'memvane/settings').mkdir(mode=0o700, parents=True)
        (hermes / 'memvane/settings/types.py').write_bytes(
            (old_bundle(RELEASED) / 'memvane/settings/types.py').read_bytes())
        self.refused('strip_older_host_installed')
        (hermes / 'memvane/settings/types.py').write_bytes(Path(settings_types.__file__).read_bytes())
        self.assertEqual(self.strip()['status'], 'review_required')

    def test_host_without_a_cli_but_with_records_is_not_absence(self):
        """A host CLI off the safe PATH proves no absence while its records name MemVane."""
        def listing(argv, account, project):
            if argv[0] == 'codex':
                raise ValueError('history_project_cli_unavailable')
            return self.listing(argv, account, project)
        with mock.patch.object(host_inventory, '_fresh_project_listing', side_effect=listing):
            self.refused('strip_host_inventory_unavailable')
            import shutil
            shutil.rmtree(self.home / '.codex')
            self.assertEqual(self.strip()['status'], 'review_required')

    def test_strip_reads_host_listings_now(self):
        """Review and apply run the host listings themselves: no recorded listing is read or written."""
        with mock.patch.object(host_inventory, '_project_listing', side_effect=AssertionError('recorded listing')):
            review = self.strip()
            self.assertEqual(review['status'], 'review_required')
            self.assertEqual(self.strip(review['settingsSha256'])['status'], 'stripped')
        self.assertFalse((self.home / 'Library/Application Support/memvane/v1/host-inventory').exists()
                         and any((self.home / 'Library/Application Support/memvane/v1/host-inventory').iterdir()))

    def test_review_list_and_sha_come_from_the_same_bytes(self):
        """A writer between the review's list and its hash: the hash is of the listed bytes, so the apply refuses."""
        changed = {**json.loads(self.released), 'skipPaths': ['build']}
        real = default_enrollment._older_hosts

        def racing(project):
            self.write(self.settings, changed)
            return real(project)
        with mock.patch.object(default_enrollment, '_older_hosts', side_effect=racing):
            review = self.strip()
        self.assertEqual(review['settingsSha256'], hashlib.sha256(self.released).hexdigest())
        self.assertNotIn('skipPaths', review['removes'])
        after = self.settings.read_bytes()
        result = self.strip(review['settingsSha256'])
        self.assertEqual(result, {'status': 'rejected', 'reason': 'strip_settings_changed', 'changesApplied': 0})
        self.assertEqual(self.settings.read_bytes(), after)

    def test_replaced_file_is_reported_applied_when_its_sync_fails(self):
        """After the replace a failed directory sync is ``stripped_unverified``, never ``rejected``."""
        from memvane.learning.context_learning import training_cursor
        real = training_cursor._sync

        def sync(path):
            if Path(path) == self.settings.parent:
                raise OSError('synthetic sync failure')
            return real(path)
        review = self.strip()
        with mock.patch.object(training_cursor, '_sync', side_effect=sync):
            result = self.strip(review['settingsSha256'])
        self.assertEqual((result['status'], result['changesApplied']), ('stripped_unverified', 1))
        self.assertEqual(result['settingsSha256'], sha(self.settings))
        self.assertNotEqual(self.settings.read_bytes(), self.released)

    def test_both_commands_share_one_write_boundary(self):
        """``setup strip-learning-settings`` and ``learning-shared strip-learning-settings`` give one result."""
        import contextlib
        import io
        from memvane.app import setup_entry

        def run(command, *extra):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.dict(
                    os.environ, {'MEMVANE_TEST_ALLOW_UNINSTALLED_ROOT': '1'}):
                if command == 'setup':
                    code = setup_entry._strip_learning_settings(['--project', str(self.project), *extra])
                else:
                    code = shared.main(['strip-learning-settings', '--project', str(self.project), *extra])
            return code, json.loads(out.getvalue())
        review = {command: run(command) for command in ('setup', 'learning')}
        self.assertEqual(review['setup'], review['learning'])
        self.assertEqual(review['setup'][0], 0)
        stale = {command: run(command, '--settings-sha256', '0' * 64) for command in ('setup', 'learning')}
        self.assertEqual(stale['setup'], stale['learning'])
        self.assertEqual(stale['setup'], (1, {'status': 'rejected', 'reason': 'strip_settings_changed',
                                               'changesApplied': 0}))
        code, result = run('learning', '--settings-sha256', review['setup'][1]['settingsSha256'])
        self.assertEqual((code, result['status'], result['settingsSha256']), (0, 'stripped', sha(self.settings)))

    def test_apply_runs_only_from_an_installed_plugin_copy(self):
        review = default_enrollment.strip_settings(self.project)
        with mock.patch.dict(os.environ, {'MEMVANE_TEST_ALLOW_UNINSTALLED_ROOT': ''}):
            result = default_enrollment.strip_settings(self.project, expected_sha256=review['settingsSha256'])
        self.assertEqual(result, {'status': 'rejected', 'reason': 'live_write_requires_plugin_cache',
                                  'changesApplied': 0})
        self.assertEqual(self.settings.read_bytes(), self.released)

    def test_strip_then_another_install_enrolls_its_own_namespace(self):
        """F→L(strip), then another selected install: it records its own namespace; the stripped one stays."""
        review = self.strip()
        self.assertEqual(self.strip(review['settingsSha256'])['status'], 'stripped')
        earlier = self.namespace_files()
        self.assertEqual(self.built.restore().get('status'), 'released')
        other_id = '5' * 32
        other = build_install(self, self.fixture, install_id=other_id)
        self.assertIsNone(self.config()['localLearning'])
        self.assertEqual(default_enrollment.record(self.project, other.state, other_id)['status'], 'pending_runtime')
        self.assertEqual(default_enrollment.selected_namespace(self.project, other.state, other_id),
                         default_enrollment.default_namespace(self.project, other_id))
        self.assertEqual(self.namespace_files(), earlier)

    def test_released_file_and_another_install_carries_nothing_either(self):
        """F without a strip, then another state-format-2 install: carry-forward takes only 1.x origins.

        The new install keeps the file's namespace (``preserved``) and its
        renewal refuses on every pass; a strip loses no carry here.
        """
        earlier = self.namespace_files()
        self.assertEqual(self.built.restore().get('status'), 'released')
        other_id = '5' * 32
        other = build_install(self, self.fixture, install_id=other_id)
        self.assertEqual(default_enrollment.record(self.project, other.state, other_id)['status'], 'preserved')
        from memvane.learning import default_renewal as renewal
        from memvane.learning.context_learning import selector_heal
        for _ in range(2):
            lease = selector_heal._prepare_lease(None)
            try:
                with self.assertRaisesRegex(ValueError, 'renewal_carryover_origin_unavailable'):
                    renewal.renew(self.project, other.state, other_id, lease_fd=lease)
            finally:
                os.close(lease)
        self.assertFalse((other.state / default_enrollment.NAME).exists())
        self.assertEqual(self.namespace_files(), earlier)

    def test_strip_refuses_while_renewal_intent_holds_the_file(self):
        """F→L(strip) during a renewal: the intent binds the file bytes, so the strip waits."""
        from memvane.learning import default_renewal as renewal
        restore = renewal._restore_bytes
        count = [0]

        def publish(*args, **kwargs):
            restore(*args, **kwargs)
            count[0] += 1
            raise Interrupted('renewal')
        self.select(host='claude', version='9.9.9', marker='B')
        from memvane.learning.context_learning import selector_heal
        lease = selector_heal._prepare_lease(None)
        try:
            with mock.patch.object(renewal, '_restore_bytes', side_effect=publish):
                with self.assertRaises(Interrupted):
                    renewal.renew(self.project, self.state, self.install_id, lease_fd=lease)
        finally:
            os.close(lease)
        self.assertTrue((self.root / learning_profile.RENEWAL).is_file())
        self.refused('strip_intent_pending', sha(self.settings))


class StripDuringTeacherEnable(LocalInstall):
    teacher_off = True

    def test_strip_refuses_while_teacher_enable_intent_holds_the_file(self):
        from memvane.learning import default_teacher_enable as enable
        self.enroll_released()
        released = self.settings.read_bytes()
        (self.root / teacher_state.SWITCH_NAME).unlink()

        def stop(reached):
            if reached == 'intent':
                raise Interrupted(reached)
        with self.assertRaises(Interrupted):
            enable.run(self.root, self.project, host='claude', host_version=self.version,
                       install_id=self.install_id, fault=stop)
        self.assertTrue((self.root / enable.INTENT).is_file())
        result = self.strip(sha(self.settings))
        self.assertEqual(result, {'status': 'rejected', 'reason': 'strip_intent_pending', 'changesApplied': 0})
        self.assertEqual(self.settings.read_bytes(), released)


class ChangedInstallId(LocalInstall):
    """The install id changes after enrollment; the settings file names no root."""

    def tree_bytes(self, root):
        return {str(path.relative_to(root)): path.read_bytes()
                for path in sorted(root.rglob('*')) if path.is_file() and not path.is_symlink()}

    def test_new_install_enrolls_its_own_namespace_and_leaves_the_earlier_one(self):
        """L/N with another selected install: no root to follow, so the new install enrolls its own namespace."""
        self.enroll()
        earlier = self.tree_bytes(self.root)
        self.assertEqual(self.built.restore().get('status'), 'released')
        other_id = '5' * 32
        other = build_install(self, self.fixture, install_id=other_id)
        self.assertEqual(other.decision['installId'], other_id)
        self.assertIsNone(self.config()['localLearning'])
        self.assertEqual(default_enrollment.predecessor_namespace(self.project, other_id), None)
        self.assertEqual(default_enrollment.record(self.project, other.state, other_id)['status'],
                         'pending_runtime')
        own = default_enrollment.default_namespace(self.project, other_id)
        self.assertEqual(json.loads((other.state / default_enrollment.NAME).read_text(encoding='utf8'))
                         ['namespaceRoot'], str(own))
        self.assertEqual(default_enrollment.selected_namespace(self.project, other.state, other_id), own)
        self.assertEqual(self.tree_bytes(self.root), earlier)
        self.assertEqual(self.settings.read_bytes(), self.source)



class InterruptedTransactions(LocalInstall):
    """L/N with a profile transaction stopped between two namespace writes: maintenance resumes or restores."""

    teacher_off = True

    def test_maintenance_settles_a_renewal_stopped_at_each_write(self):
        """Renewal targets in order; boundary 4 leaves the new install file with the old profile file."""
        self.enroll()
        for boundary in range(1, 6):
            with self.subTest(boundary=boundary):
                self.interrupt_renewal(boundary, '9.9.%d' % boundary)
                self.assertTrue((self.root / learning_profile.RENEWAL).is_file())
                self.maintain()
                self.assert_settled(self.root)
                self.assertEqual(self.record(), 'preserved')
                self.assertEqual(self.settings.read_bytes(), self.source)

    def test_maintenance_settles_a_teacher_enable_stopped_between_the_profile_files(self):
        """Teacher-enable writes the profile, then its install file: stopped in between, the next pass finishes."""
        from memvane.learning import default_teacher_enable as enable
        self.enroll()
        (self.root / teacher_state.SWITCH_NAME).unlink()

        def stop(reached):
            if reached == learning_profile.NAME:
                raise Interrupted(reached)
        with self.assertRaises(Interrupted):
            enable.run(self.root, self.project, host='claude', host_version=self.version,
                       install_id=self.install_id, fault=stop)
        self.assertNotEqual(self.read(learning_profile.INSTALL),
                            {**self.read(learning_profile.NAME), 'phase': 'activated'})
        self.assertEqual(self.record(), 'preserved')
        self.maintain()
        self.assert_settled(self.root)
        self.assertTrue(default_enrollment.default_teacher(self.root, self.project, self.policy()))
        self.assertEqual(self.settings.read_bytes(), self.source)


class CarriedNamespace(LocalInstall):
    """A released enrollment's namespace carried to another install, stripped, then its transactions stopped.

    The earlier install's own records are of a state-format-1 install, which
    only a released 1.x bundle writes; ``_earlier_install_selected`` stands in
    for that proof. The released enrollment, the carry-forward, the strip, the
    renewal and teacher-enable writers and maintenance are real.
    """

    teacher_off = True

    def setUp(self):
        super().setUp()
        self.enroll_released()
        self.assertEqual(self.built.restore().get('status'), 'released')
        self.other_id = '5' * 32
        self.other = build_install(self, self.fixture, install_id=self.other_id)
        self.carried = []
        stand_in = mock.patch.object(default_enrollment, '_earlier_install_selected',
                                     side_effect=lambda *args: self.carried.append(args[2]))
        stand_in.start()
        self.addCleanup(stand_in.stop)

    def carry(self):
        self.maintain()
        self.assertEqual(self.carried, [default_enrollment._intent(self.project, self.root, self.install_id)])
        self.assertEqual(json.loads((self.other.state / default_enrollment.NAME).read_text(encoding='utf8')),
                         default_enrollment._intent(self.project, self.root, self.other_id))

    def test_strip_waits_for_the_carry_forward(self):
        """Before the new install records the carried namespace, the file's root is its only trace."""
        result = self.strip()
        self.assertEqual(result, {'status': 'rejected', 'reason': 'strip_local_learning_missing',
                                  'changesApplied': 0})
        self.carry()
        self.assertEqual(self.strip()['status'], 'review_required')

    def test_carried_namespace_settles_stopped_transactions_after_a_strip(self):
        from memvane.learning import default_teacher_enable as enable
        self.carry()
        review = self.strip()
        self.assertEqual(self.strip(review['settingsSha256'])['status'], 'stripped')
        stripped = self.settings.read_bytes()
        self.assertEqual(self.config()['localLearning']['sharedLearning']['root'], str(self.root))
        self.assertEqual(default_enrollment.record(self.project, self.other.state, self.other_id)['status'],
                         'preserved')
        # Teacher-enable on the carried namespace, stopped between the two profile files.
        (self.root / teacher_state.SWITCH_NAME).unlink()

        def stop(reached):
            if reached == learning_profile.NAME:
                raise Interrupted(reached)
        with self.assertRaises(Interrupted):
            enable.run(self.root, self.project, host='claude', host_version=self.version,
                       install_id=self.other_id, fault=stop)
        self.assertEqual(default_enrollment.selected_namespace(self.project, self.other.state, self.other_id),
                         self.root)
        self.maintain()
        self.assert_settled(self.root)
        self.assertTrue(default_enrollment.default_teacher(self.root, self.project, self.policy()))
        # Renewals of the carried namespace, stopped at each write.
        for boundary in range(1, 6):
            with self.subTest(boundary=boundary):
                self.interrupt_renewal(boundary, '9.9.%d' % boundary, self.other.state, self.other_id)
                self.assertTrue((self.root / learning_profile.RENEWAL).is_file())
                self.assertEqual(default_enrollment.predecessor_namespace(
                    self.project, self.other_id, self.other.state), self.root)
                self.maintain()
                self.assert_settled(self.root)
                self.assertEqual(default_enrollment.record(self.project, self.other.state, self.other_id)['status'],
                                 'preserved')
        self.assertEqual(self.settings.read_bytes(), stripped)
        self.assertFalse(default_enrollment.default_namespace(self.project, self.other_id).exists())


if __name__ == '__main__':
    import unittest
    unittest.main()
