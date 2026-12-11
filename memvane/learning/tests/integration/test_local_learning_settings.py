"""Machine-local learning settings: the state table of the settings file and the install overlay.

Each test is one cell of the state table for the rules in
``memvane/learning/README.md`` ("기계별 학습 설정"); its docstring names the cell as
settings file / installed readers / pending intent (L: no machine value in the file,
F: a released writer's values, FL≠: another machine's root, N: this bundle, O: an
older release). Inputs come from real writers: this bundle's default enrollment and
explicit setup, the released default enrollment and explicit setup of ``v1.1.12``,
``v1.1.12+rev.3`` and ``v1.1.0`` (``git archive`` of the tag, run as a child with
the same installed-host stand-ins), the real renewal, teacher-enable, carry-forward
and strip writers, and selector maintenance. The strip runs only on the explicit
namespace, the one ``project_learning_setup`` keys by the project. The install is a real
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
import stat
import sys
import time
from unittest import mock

from memvane.learning import default_enrollment, project_learning_setup as setup
from memvane.learning.context_learning import host_inventory, learning_profile, selector_heal, shared, teacher_state
from memvane.learning.context_learning.store import canonical
from memvane.learning.tests.old_bundle_121 import EnabledInstall, Interrupted, old_bundle
from memvane.settings import api as settings_api, types as settings_types
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.reboot import simulated_reboot

RELEASED = 'v1.1.12'
# The selector warm writer itself; ``LocalInstall`` stands in for it while enrolling.
REAL_WARM = selector_heal.warm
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
CHILD_EXPLICIT = '''import json, sys, time
cfg = json.loads(sys.argv[1])
from memvane.learning import project_learning_setup as setup
now = int(time.time() * 1000)
plan = setup.prepare(cfg['project'], cfg['root'], expires_at_unix_ms=now + 86400000, not_before_unix_ms=now)
print(json.dumps(setup.activate(plan, accepted_sha256=setup.proposal_sha256(plan))))
'''
CHILD_RECORD = '''import json, sys
cfg = json.loads(sys.argv[1])
from memvane.learning import default_enrollment
print(json.dumps(default_enrollment.record(cfg['project'], cfg['state'], cfg['installId'])))
'''


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class LocalInstall(EnabledInstall):
    """A selected install with the learning runtime stand-ins; no enrollment yet."""

    teacher_off = False
    # The tag whose ``memvane/settings/types.py`` a new host bundle copy carries (None: this bundle's).
    types_tag = None
    # The plugin version the install's journal starts at (None: the running version).
    built_version = None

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
        with ExitStack() as built:
            if self.built_version is not None:
                from memvane.kernel import memvane_version
                built.enter_context(mock.patch.object(memvane_version, 'plugin_version',
                                                      return_value=self.built_version))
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

    def explicit(self, tag=None, fault=None):
        """The explicit setup writer on the project's explicit namespace; returns that namespace.

        The namespace rows are the ones default enrollment stages
        (``_prepare_namespace``); ``project_learning_setup.prepare`` and
        ``activate`` then run as the setup skill runs them: a released ``tag``'s
        in a child with the same host stand-ins, or this bundle's (stopped at
        ``fault`` when given; a callable ``fault`` is called at each point instead).
        """
        from memvane.learning.context_learning import selector_heal
        root = selector_heal.namespace(self.project)
        default_enrollment._prepare_namespace(root, str(self.runtime_file), str(self.model))
        if tag is None:
            now = int(time.time() * 1000)
            plan = setup.prepare(self.project, root, expires_at_unix_ms=now + 86400000, not_before_unix_ms=now)

            def stop(reached):
                if reached == fault:
                    raise Interrupted(reached)
            setup.activate(plan, accepted_sha256=setup.proposal_sha256(plan), fault=fault if callable(fault) else stop)
            return root
        script = self.tmp / 'explicit_released.py'
        script.write_text(CHILD_EXPLICIT, encoding='utf8')
        cfg = {'project': str(self.project), 'root': str(root)}
        code, out, err = self.run_child([str(self.bin / 'python3'), '-B', str(script), json.dumps(cfg)],
                                        patched=True, bundle=old_bundle(tag))
        self.assertEqual(code, 0, err)
        result = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(result['status'], 'activated', result)
        return root

    def released_record(self, tag=RELEASED):
        """The released bundle's ``default_enrollment.record`` for this install, in a child."""
        script = self.tmp / 'record_released.py'
        script.write_text(CHILD_RECORD, encoding='utf8')
        cfg = {'project': str(self.project), 'state': str(self.state), 'installId': self.install_id}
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

    def cli(self, command, *extra):
        """``setup strip-learning-settings`` or ``learning-shared strip-learning-settings``: (exit, result)."""
        import contextlib
        import io
        from memvane.app import setup_entry
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.dict(
                os.environ, {'MEMVANE_TEST_ALLOW_UNINSTALLED_ROOT': '1'}):
            if command == 'setup':
                code = setup_entry._strip_learning_settings(['--project', str(self.project), *extra])
            else:
                code = shared.main(['strip-learning-settings', '--project', str(self.project), *extra])
        return code, json.loads(out.getvalue())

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

    def targets(self):
        from memvane.learning import default_renewal_plan as planning
        return {name: (self.root / name).read_bytes() for name in planning.TARGETS}

    def request(self, **kwargs):
        """The selector request a SessionStart, sync or wake makes for this install (spawn stubbed by the caller)."""
        from memvane.learning import selector_maintenance as maintenance
        from memvane.runtime.api import sync_owner
        with sync_owner(Path(self.decision['storePath']), wait=False) as owner:
            self.assertIsNotNone(owner)
            return maintenance._request_owned(self.decision, owner, **kwargs)

    def warmed(self):
        """The real selector warm writer on the namespace, with only the resident service standing in."""
        from memvane.learning.context_learning import inference_service
        with mock.patch.object(inference_service, '_policy', return_value=({}, {})), \
                mock.patch.object(inference_service, 'predict', return_value=({}, {})), \
                mock.patch.object(selector_heal, '_service_identity', return_value=[1, 1, 1, 'service']):
            self.assertEqual(REAL_WARM(self.project, state=self.root)['status'], 'selector_warm')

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

    def test_explicit_setup_after_local_default_enrollment_refuses_before_any_write(self):
        """L/N, then this bundle's explicit setup: the overlay names the default namespace, so setup stops at prepare.

        The project-keyed namespace keeps only the rows the test stages; no
        setup journal, consent or profile is written and the file is as it was.
        """
        from memvane.learning.context_learning import project_scope, selector_heal
        self.enroll()
        explicit = selector_heal.namespace(self.project)
        with self.assertRaisesRegex(ValueError, 'profile_namespace_changed'):
            self.explicit()
        for name in (setup.NAME, learning_profile.NAME, learning_profile.INSTALL, project_scope.NAME):
            self.assertFalse((explicit / name).exists(), name)
        self.assertEqual(self.settings.read_bytes(), self.source)
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])
        self.assertEqual(self.selection_root(), self.root)
        self.assertEqual(self.record(), 'preserved')

    def test_default_enrollment_racing_explicit_setup_writes_no_profile(self):
        """L/N/none: the explicit setup and the default enrollment race; one project lock, nothing half-written.

        While the explicit setup holds the project's setup lock (its journal is
        written, its profile not yet), the default enrollment's activation waits
        for that lock (non-blocking here: it is held) before any write. After the
        explicit setup finishes, the overlay names its namespace and the default
        enrollment writes no profile.
        """
        import fcntl
        from memvane.learning.context_learning import project_scope
        real = fcntl.flock
        reached = []

        def racing(point):
            if point != 'prepared':
                return
            with mock.patch.object(setup.fcntl, 'flock', side_effect=lambda fd, op: real(fd, op | fcntl.LOCK_NB)):
                with self.assertRaises(BlockingIOError):
                    default_enrollment.prepare(self.project, self.state, self.install_id, lease_fd=-1)
            reached.append(point)
            for name in (setup.NAME, learning_profile.NAME, learning_profile.INSTALL, project_scope.NAME):
                self.assertFalse((self.root / name).exists(), name)
        explicit = self.explicit(fault=racing)
        self.assertEqual(reached, ['prepared'])
        self.assertEqual(self.read(setup.NAME, explicit)['phase'], 'activated')
        self.assertEqual(self.selection_root(), explicit)
        result = default_enrollment.prepare(self.project, self.state, self.install_id, lease_fd=-1)
        self.assertNotEqual(result.get('status'), 'selected', result)
        for name in (setup.NAME, learning_profile.NAME, learning_profile.INSTALL, project_scope.NAME):
            self.assertFalse((self.root / name).exists(), name)
        self.assertEqual(self.selection_root(), explicit)
        self.assertEqual(self.settings.read_bytes(), self.source)

    def test_explicit_setup_refuses_a_live_selection_open_to_others(self):
        """The project setup lock needs a private ``live-selection``: a 0755 base refuses activation before any write."""
        from memvane.learning.context_learning import project_scope
        root = selector_heal.namespace(self.project)
        default_enrollment._prepare_namespace(root, str(self.runtime_file), str(self.model))
        now = int(time.time() * 1000)
        plan = setup.prepare(self.project, root, expires_at_unix_ms=now + 86400000, not_before_unix_ms=now)
        root.parent.chmod(0o755)
        try:
            with self.assertRaisesRegex(ValueError, 'setup_unsafe_path'):
                setup.activate(plan, accepted_sha256=setup.proposal_sha256(plan))
        finally:
            root.parent.chmod(0o700)
        for name in (setup.NAME, learning_profile.NAME, learning_profile.INSTALL, project_scope.NAME):
            self.assertFalse((root / name).exists(), name)
        self.assertEqual(self.settings.read_bytes(), self.source)

    def test_explicit_setup_leaves_only_namespaces_in_live_selection(self):
        """The project setup lock is in ``setup-locks``: a bounded ``live-selection`` scan lists namespaces only."""
        root = self.explicit()
        self.assertEqual([path.name for path in root.parent.iterdir() if not path.is_dir()], [])
        locks = root.parent.parent / 'setup-locks'
        self.assertEqual((stat.S_IMODE(locks.lstat().st_mode), [path.name for path in locks.iterdir()]),
                         (0o700, [root.name + '.lock']))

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
        from memvane.settings import api as settings
        self.enroll()
        route = settings.folder(self.project) / 'route.json'
        original = route.read_bytes()
        mode = route.stat().st_mode & 0o777
        record = json.loads(original)
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])
        try:
            for name, value in (('only id', {'installId': self.install_id}),
                                ('format 1', {**record, 'stateFormat': 1}),
                                ('format true', {**record, 'stateFormat': True}),
                                ('released', {**record, 'status': 'released'}),
                                ('other project', {**record, 'projectRoot': str(self.tmp)}),
                                ('other state', {**record, 'stateRoot': str(self.tmp)}),
                                ('older schema', {**record, 'schema': 'memvane-route-v3'}),
                                ('no scope', {key: value for key, value in record.items() if key != 'scopeId'}),
                                ('other scope', {**record, 'scopeId': 'Z' * 32})):
                with self.subTest(record=name):
                    route.write_bytes(json.dumps(value).encode())
                    route.chmod(mode)
                    self.assertEqual(self.config()['localLearningRoots'][1:], [])
                    self.assertIsNone(self.config()['localLearning'])
        finally:
            route.write_bytes(original)
            route.chmod(mode)
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])

    def test_route_the_product_refuses_gives_no_overlay(self):
        """Valid values the route classifier still refuses: another store scope or incarnation, a disagreeing
        or missing marker, a second record or marker above the project.

        Each row starts from the real writers' route record and selection
        marker; the settings reader and ``select_route`` agree on every row.
        """
        import hashlib as hashes
        from memvane.journal.api import select_route
        from memvane.route import types as route_types
        from memvane.settings import api as settings
        self.enroll()
        route = settings.folder(self.project) / 'route.json'
        marker = settings.folder(self.project) / route_types.QMD_SELECTION_MARKER
        parent = settings.folder(self.project.parent) / route_types.QMD_SELECTION_MARKER
        above = settings.folder(self.project.parent) / 'route.json'
        saved = {path: (path.read_bytes(), path.stat().st_mode & 0o777) for path in (route, marker)}
        record, selection = json.loads(saved[route][0]), json.loads(saved[marker][0])
        self.assertEqual(selection['routeSha256'], hashes.sha256(saved[route][0]).hexdigest())

        def other(value):
            return ('0' if value[0] != '0' else '1') * 32

        def write(path, value):
            path.write_bytes(value)
            path.chmod(saved[path][1])

        def routed(value):
            """``value`` as the route, with the marker naming its bytes (only the store disagrees)."""
            data = json.dumps(value).encode()
            write(route, data)
            write(marker, json.dumps({**selection, 'routeSha256': hashes.sha256(data).hexdigest()}).encode())
        rows = (('other scope', lambda: routed({**record, 'scopeId': other(record['scopeId'])})),
                ('other incarnation', lambda: routed({**record, 'storeIncarnation': other(record['storeIncarnation'])})),
                ('marker of other bytes', lambda: write(marker, json.dumps(
                    {**selection, 'routeSha256': other(selection['routeSha256']) * 2}).encode())),
                ('marker of another install', lambda: write(marker, json.dumps(
                    {**selection, 'installId': other(selection['installId'])}).encode())),
                ('marker above the project', lambda: (parent.parent.mkdir(mode=0o700, exist_ok=True),
                                                      parent.write_bytes(saved[marker][0]))),
                ('no marker', marker.unlink),
                ('record above the project', lambda: (above.parent.mkdir(mode=0o700, exist_ok=True),
                                                      above.write_bytes(saved[route][0]))))

        def clean():
            for path, (data, _mode) in saved.items():
                write(path, data)
            for path in (parent, above):
                if path.exists():
                    path.unlink()
        try:
            for name, change in rows:
                with self.subTest(row=name):
                    change()
                    self.assertNotIn(select_route(str(self.project), action='recall')['state'],
                                     ('candidate', 'preview'))
                    self.assertEqual(self.config()['localLearningRoots'][1:], [])
                    self.assertIsNone(self.config()['localLearning'])
                    clean()
        finally:
            clean()
        self.assertIn(select_route(str(self.project), action='recall')['state'], ('candidate', 'preview'))
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])

    def test_store_with_a_hot_journal_gives_no_overlay_and_is_not_rolled_back(self):
        """A writer killed mid-transaction leaves a hot ``-journal``: the reader gives no overlay and opens nothing.

        Both URI forms of ``_query_only_uri`` are rows: the ``mode=ro`` one and
        Apple SQLite's ``mode=rw`` one, whose connection would roll the journal back.
        """
        from memvane.kernel import errors
        from tests.support.sqlite_hot_journal import kill_mid_write
        self.enroll()
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])
        store = self.state / 'store.sqlite'
        kill_mid_write(store)
        torn, journal = store.read_bytes(), Path(str(store) + '-journal')
        hot = journal.read_bytes()
        real = errors._query_only_uri
        for name, uri in (('query-only uri', real),
                          ('apple uri', lambda path, sealed=False: Path(path).as_uri() + '?mode=rw')):
            with self.subTest(uri=name), mock.patch.object(errors, '_query_only_uri', side_effect=uri):
                self.assertEqual(self.config()['localLearningRoots'][1:], [])
                self.assertIsNone(self.config()['localLearning'])
                self.assertEqual((store.read_bytes(), journal.read_bytes()), (torn, hot))

    def test_selector_overlay_does_not_wait_for_a_locked_store(self):
        from contextlib import closing
        import sqlite3
        from memvane.learning.api import select_published
        from memvane.learning.context_learning import inference_score, live_select
        from memvane.runtime.api import coordinator
        from memvane.runtime.types import ServiceFailure

        self.enroll()
        config = self.config()['config']
        store = self.state / 'store.sqlite'
        opens = []
        connect = sqlite3.connect

        def observed_connect(database, *args, **kwargs):
            if str(store) in str(database):
                opens.append(kwargs.get('timeout', 5.0))
            return connect(database, *args, **kwargs)

        body = 'The emerald heron nests beside the north pond.'
        wiki = self.fixture.wiki_name
        candidate = {'path': wiki + '/heron.md', 'hash': hashlib.sha256(body.encode()).hexdigest(),
                     'body': body, 'generation': 'gen-1', 'scope': self.decision['scopeId']}
        request = {'prompt': 'Where does the heron nest?', 'config': config,
                   'project_root': self.project, 'wiki_names': (wiki,),
                   'scope_id': self.decision['scopeId'], 'lane': 'prompt'}
        engine = mock.Mock()

        def validate(_envelope):
            if self.config()['localLearning'] is None:
                raise ServiceFailure('request_changed')
            self.fail('the worker read an overlay from the locked store')

        chosen = ([candidate['path']], 'selected', {})
        with mock.patch.object(live_select, 'choose', return_value=chosen) as choose:
            with closing(connect(store, isolation_level=None)) as writer:
                writer.execute('BEGIN EXCLUSIVE')
                with mock.patch.object(sqlite3, 'connect', side_effect=observed_connect):
                    locked = select_published([candidate], **request)
                    reply = inference_score.infer(
                        engine, coordinator(self.runtime), validate,
                        {'namespace': 'selector-fixture', 'request': {'query_lane': 'prompt'}},
                        time.monotonic() + 3, 0.0, cancelled=lambda: False, failure=lambda exc: exc.code)
                writer.execute('ROLLBACK')
            choose.assert_not_called()
            self.assertEqual((locked['candidate_count'], locked['reason'], locked['final_results']),
                             (1, 'candidate_unavailable', []))
            engine.run.assert_not_called()
            self.assertEqual(reply['status'], 'request_changed')
            self.assertIsNone(reply['prediction'])
            self.assertEqual(opens, [0.0, 0.0])
            recovered = select_published([candidate], **request)
            choose.assert_called_once()
        self.assertEqual((recovered['candidate_count'], recovered['reason'], recovered['final_results']),
                         (1, 'selected', [candidate]))
        with mock.patch.object(sqlite3, 'connect', side_effect=observed_connect):
            self.assertIsNotNone(self.config()['localLearning'])
        self.assertEqual(opens, [0.0, 0.0, 2.0])

    def test_store_node_on_another_device_after_the_read_gives_no_overlay(self):
        """The state and store nodes are observed before and after the store read in this process, dev included."""
        import sqlite3
        self.enroll()
        store = str(self.state / 'store.sqlite')
        real_connect, real_lstat, read = sqlite3.connect, os.lstat, []

        def connect(database, *args, **kwargs):
            if store in str(database):
                read.append(database)
            return real_connect(database, *args, **kwargs)

        def lstat(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            if read and str(path) == store:
                fields = list(info)
                fields[stat_field('st_dev')] = info.st_dev + 1
                return os.stat_result(fields)
            return info
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])
        with mock.patch('sqlite3.connect', side_effect=connect), mock.patch('os.lstat', side_effect=lstat):
            found = self.config()
        self.assertEqual(len(read), 1)
        self.assertEqual(found['localLearningRoots'][1:], [])
        self.assertIsNone(found['localLearning'])
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])

    def test_intent_with_duplicate_keys_or_a_second_link_names_no_namespace(self):
        """The install intent is read as one JSON object of one link; otherwise it is no candidate."""
        self.enroll()
        intent = self.state / default_enrollment.NAME
        original = intent.read_bytes()
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])
        duplicated = b'{"schema": "duplicate", ' + original.lstrip()[1:]
        intent.write_bytes(duplicated)
        self.assertEqual(self.config()['localLearningRoots'][1:], [])
        self.assertIsNone(self.config()['localLearning'])
        intent.write_bytes(original)
        second = self.tmp / 'intent-link'
        os.link(intent, second)
        try:
            self.assertEqual(self.config()['localLearningRoots'][1:], [])
            self.assertIsNone(self.config()['localLearning'])
        finally:
            second.unlink()
        self.assertEqual(self.config()['localLearningRoots'][1:], [str(self.root)])

    def unsafe_root_record(self, root):
        """A file root that is no safe namespace here, holding a profile file: enrollment does not keep it."""
        (root / learning_profile.NAME).write_text('{}', encoding='utf8')
        self.write(self.settings, {**self.file(), 'contextLearning': {'autoCycle': True, 'capture': True},
                                   'sharedLearning': {'enabled': True, 'profile': learning_profile.SCHEMA,
                                                      'root': str(root)}})
        before = self.settings.read_bytes()
        self.assertEqual(self.record(), 'pending_runtime')
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(default_enrollment.selected_namespace(self.project, self.state, self.install_id), self.root)

    def test_record_does_not_keep_a_group_readable_root(self):
        shared_dir = self.tmp / 'shared-0755'
        shared_dir.mkdir(mode=0o755)
        shared_dir.chmod(0o755)
        self.unsafe_root_record(shared_dir)

    def test_record_does_not_keep_a_root_inside_the_project_collections(self):
        inside = self.project / 'notes/learning'
        inside.mkdir(mode=0o700)
        self.unsafe_root_record(inside)

    def test_reader_and_writers_share_the_namespace_rules(self):
        """The reader's names for the route and namespace files are the writers' own; so are its namespaces."""
        from memvane.learning.context_learning import selector_heal
        from memvane.route import types as route_types
        self.enroll()
        self.assertEqual((settings_types.LOCAL_ROUTE_SCHEMA, settings_types.LOCAL_ROUTE_MAX_BYTES),
                         (route_types.SCHEMA_V4, route_types.MAX_RECORD_BYTES))
        # One field rule for the route classifier and the settings reader.
        self.assertIs(route_types.FIELDS_V4, settings_types.ROUTE_V4_FIELDS)
        self.assertEqual((settings_types.LOCAL_SELECTION_MARKER, settings_types.LOCAL_SELECTION_SCHEMA),
                         (route_types.QMD_SELECTION_MARKER, route_types.SELECTION_SCHEMA_V1))
        from memvane.settings import api as settings
        record = json.loads((settings.folder(self.project) / 'route.json').read_bytes())
        self.assertTrue(settings_types.route_record_fields_valid(record))
        self.assertFalse(settings_types.route_record_fields_valid({**record, 'extra': 1}))
        self.assertEqual((settings_types.LOCAL_INTENT_NAME, settings_types.LOCAL_INTENT_BINDING_NAME,
                          settings_types.LOCAL_INTENT_SCHEMA),
                         (default_enrollment.NAME, default_enrollment.BINDING, default_enrollment.SCHEMA))
        self.assertEqual((settings_types.LOCAL_PROFILE_NAME, settings_types.LOCAL_PROFILE_INSTALL_NAME,
                          settings_types.LOCAL_SETUP_JOURNAL_NAME),
                         (learning_profile.NAME, learning_profile.INSTALL, setup.NAME))
        # Precedence: the explicit namespace first, then the selected install's intent namespace,
        # both under the learning state base the writers use.
        self.assertEqual(self.config()['localLearningRoots'],
                         [str(selector_heal.namespace(self.project)), str(self.root)])
        self.assertEqual(learning_profile.local_namespaces(self.project),
                         [selector_heal.namespace(self.project), self.root])


class StripLearningSettings(LocalInstall):
    """F (the released explicit setup's file) on the project's explicit namespace: the strip's one write."""

    def setUp(self):
        super().setUp()
        self.root = self.explicit(RELEASED)
        self.released = self.settings.read_bytes()
        self.assertEqual(self.file()['sharedLearning']['root'], str(self.root))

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

        def racing(*args):
            self.write(self.settings, changed)
            return real(*args)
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
        run = self.cli
        empty = {command: run(command, '--settings-sha256', '') for command in ('setup', 'learning')}
        self.assertEqual(empty['setup'], empty['learning'])
        self.assertEqual(empty['setup'], (1, {'status': 'rejected', 'reason': 'strip_settings_sha256_invalid',
                                               'changesApplied': 0}))
        self.assertEqual(self.settings.read_bytes(), self.released)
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

    def test_strip_then_another_install_keeps_the_explicit_namespace(self):
        """F→L(strip), then another selected install: the project-keyed namespace is still the one read."""
        review = self.strip()
        self.assertEqual(self.strip(review['settingsSha256'])['status'], 'stripped')
        earlier = self.namespace_files()
        self.assertEqual(self.built.restore().get('status'), 'released')
        other_id = '5' * 32
        other = build_install(self, self.fixture, install_id=other_id)
        self.assertEqual(self.config()['localLearningRoot'], str(self.root))
        self.assertEqual(self.selection_root(), self.root)
        self.assertTrue(self.binds())
        self.assertEqual(default_enrollment.record(self.project, other.state, other_id)['status'], 'preserved')
        self.assertFalse(default_enrollment.default_namespace(self.project, other_id).exists())
        self.assertEqual(self.namespace_files(), earlier)

    def test_released_readers_after_the_strip(self):
        """L/N+O after a strip: the released reader keeps its route and finds no learning in the file."""
        review = self.strip()
        self.assertEqual(self.strip(review['settingsSha256'])['status'], 'stripped')
        stripped = self.settings.read_bytes()
        self.assertEqual(self.released_read(), {'route': 'candidate', 'invalid': None, 'selectionRoot': None})
        self.assertEqual(self.released_record()['status'], 'preserved')
        self.assertEqual(self.settings.read_bytes(), stripped)
        self.assertEqual(self.selection_root(), self.root)

    def test_route_change_before_the_lock_refuses(self):
        """restore-origin between the route snapshot and the lock: the strip sees the change and writes nothing."""
        real = default_enrollment._route_lease

        def racing(install_id):
            self.assertEqual(self.built.restore().get('status'), 'released')
            return real(install_id)
        review = self.strip()
        with mock.patch.object(default_enrollment, '_route_lease', side_effect=racing):
            result = self.strip(review['settingsSha256'])
        self.assertIn(result.get('reason'), ('strip_route_changed', 'strip_route_busy'))
        self.assertEqual((result['status'], result['changesApplied']), ('rejected', 0))
        self.assertEqual(self.settings.read_bytes(), self.released)

    def test_route_lease_held_by_restore_refuses(self):
        """restore-origin holds the reader lifetime exclusively (another process): the strip writes nothing."""
        import subprocess
        from memvane.learning.tests.old_bundle_121 import ROOT
        review = self.strip()
        holder = subprocess.Popen(
            [sys.executable, '-B', '-c', 'import sys; sys.path.insert(0, %r)\n'
             'from memvane.journal import api as journal\n'
             'with journal.reader_lifetime(%r, exclusive=True):\n'
             '    print("held", flush=True); sys.stdin.readline()\n' % (str(ROOT), self.install_id)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=str(self.project))
        try:
            self.assertEqual(holder.stdout.readline().strip(), 'held')
            self.refused('strip_route_busy', review['settingsSha256'])
        finally:
            holder.communicate('\n', timeout=60)

    def test_host_listings_run_outside_the_settings_lock(self):
        """The host CLIs run before the settings lock: another settings writer is never kept waiting on them."""
        import fcntl
        held = []

        def listing(argv, account, project):
            for path in self.project.rglob('.install-update.lock'):
                fd = os.open(str(path), os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BlockingIOError:
                    held.append(argv[0])
                finally:
                    os.close(fd)
            return self.listing(argv, account, project)
        review = self.strip()
        with mock.patch.object(host_inventory, '_fresh_project_listing', side_effect=listing) as called:
            self.assertEqual(self.strip(review['settingsSha256'])['status'], 'stripped')
        self.assertTrue(called.called)
        self.assertEqual(held, [])

    def test_host_records_changed_after_the_listing_refuse(self):
        """A host record changed between the listing and the lock: the digest under the lock refuses."""
        real = default_enrollment._host_state

        def changing(project):
            value = real(project)
            record = self.home / '.claude/settings.json'
            record.write_text(json.dumps({'enabledPlugins': {'memvane@memvane-marketplace': False}}),
                              encoding='utf8')
            return value
        review = self.strip()
        with mock.patch.object(default_enrollment, '_host_state', side_effect=changing):
            self.refused('strip_hosts_changed', review['settingsSha256'])

    def directory_marketplace(self):
        """Claude's records name a ``directory`` marketplace: Claude runs its folder, a whole copy of this bundle."""
        import shutil
        base = self.home / 'work/local-marketplace'
        load = base / 'memvane'
        for root in (load, Path(self.claude['installPath'])):
            for relative in host_inventory.HOST_FILES:
                target = root / relative
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copyfile(host_inventory._PLUGIN_ROOT / relative, target)
        self.write(self.home / '.claude/plugins/known_marketplaces.json', {'memvane-marketplace': {
            'source': {'source': 'directory', 'path': str(base)}}})
        self.write(base / '.claude-plugin/marketplace.json', {'name': 'local', 'plugins': [
            {'name': 'memvane', 'version': self.claude['version'], 'source': './memvane'}]})
        return load.resolve()

    def test_directory_marketplace_folder_changed_after_the_listing_refuses(self):
        """N in a directory marketplace's folder, replaced by a released copy after the listing: the lock refuses.

        Claude runs that folder in place; it lies outside the caches, so only
        the digest of the roots the listing resolved sees the change.
        """
        load = self.directory_marketplace()
        self.assertIn(('claude', load), host_inventory.installed_bundles(self.project))
        review = self.strip()
        self.assertEqual(review['status'], 'review_required', review)
        real = default_enrollment._host_state
        released = (old_bundle(RELEASED) / 'memvane/settings/types.py').read_bytes()

        def changing(project):
            value = real(project)
            (load / 'memvane/settings/types.py').write_bytes(released)
            return value
        with mock.patch.object(default_enrollment, '_host_state', side_effect=changing):
            self.refused('strip_hosts_changed', review['settingsSha256'])
        # Listed again, the folder no longer matches its cache copy: no inventory, no write.
        self.refused('strip_host_inventory_unavailable', review['settingsSha256'])

    def test_folder_changed_after_the_marker_judgment_refuses(self):
        """N judged, then a released copy in the folder before the digest: the digest is of the judged bytes.

        The judgment and the digest under the lock compare one read of each
        host's settings types; a swap right after the judgment leaves the
        lock's read differing from the judged bytes, so nothing is written.
        """
        load = self.directory_marketplace()
        review = self.strip()
        self.assertEqual(review['status'], 'review_required', review)
        real = default_enrollment._older_hosts
        released = (old_bundle(RELEASED) / 'memvane/settings/types.py').read_bytes()

        def swapped(*args):
            value = real(*args)
            (load / 'memvane/settings/types.py').write_bytes(released)
            return value
        replaced = []
        real_replace = os.replace

        def counting(src, dst, *args, **kwargs):
            if Path(dst) == self.settings:
                replaced.append(dst)
            return real_replace(src, dst, *args, **kwargs)
        with mock.patch.object(default_enrollment, '_older_hosts', side_effect=swapped), \
                mock.patch('os.replace', side_effect=counting):
            self.refused('strip_hosts_changed', review['settingsSha256'])
        self.assertEqual(replaced, [])
        self.assertEqual(self.selection_root(), self.root)

    def test_codex_row_without_an_installed_flag_is_no_absence(self):
        """A MemVane row Codex lists without ``installed``: the whole-inventory read cannot rule it out."""
        def listing(argv, account, project):
            if argv[0] == 'codex':
                return {'installed': [{key: value for key, value in self.codex.items() if key != 'installed'}]}
            return self.listing(argv, account, project)
        with mock.patch.object(host_inventory, '_fresh_project_listing', side_effect=listing):
            self.refused('strip_host_inventory_unavailable')

    def test_project_record_without_a_cli_is_no_absence(self):
        """No Claude CLI and no account records, but the project's own Claude settings name MemVane: refused."""
        import shutil

        def listing(argv, account, project):
            if argv[0] == 'claude':
                raise ValueError('history_project_cli_unavailable')
            return self.listing(argv, account, project)
        shutil.rmtree(self.home / '.claude')
        record = self.project / '.claude/settings.local.json'
        record.parent.mkdir(mode=0o700, exist_ok=True)
        record.write_text(json.dumps({'enabledPlugins': {'memvane@memvane-marketplace': True}}), encoding='utf8')
        with mock.patch.object(host_inventory, '_fresh_project_listing', side_effect=listing):
            self.refused('strip_host_inventory_unavailable')
            record.unlink()
            self.assertEqual(self.strip()['status'], 'review_required')

    def test_a_file_where_a_cache_folder_goes_is_no_bundle(self):
        """Finder's ``.DS_Store`` beside the marketplaces and the versions: a path under it is absent."""
        cache = self.home / '.claude/plugins/cache'
        plugin = cache / 'finder-market/memvane'
        plugin.mkdir(parents=True, exist_ok=True)
        for folder in (cache, plugin):
            (folder / '.DS_Store').write_bytes(b'\0\0\0\1Bud1')
        review = self.strip()
        self.assertEqual(review['status'], 'review_required', review)
        result = self.strip(review['settingsSha256'])
        self.assertEqual((result['status'], result['changesApplied']), ('stripped', 1), result)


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


class DefaultNamespaceKept(LocalInstall):
    """F (the released default enrollment's file) on an install-keyed namespace: the strip keeps the file's root."""

    def setUp(self):
        super().setUp()
        self.enroll_released()
        self.released = self.settings.read_bytes()

    def refused(self, reason, sha256=None):
        result = self.strip(sha256)
        self.assertEqual(result, {'status': 'rejected', 'reason': reason, 'changesApplied': 0})
        self.assertEqual(self.settings.read_bytes(), self.released)

    def test_strip_of_a_default_namespace_is_refused(self):
        """A default namespace is keyed by its install: only the file's root carries it to a later install."""
        self.refused('strip_default_namespace_kept')
        self.refused('strip_default_namespace_kept', sha(self.settings))
        both = {command: self.cli(command) for command in ('setup', 'learning')}
        self.assertEqual(both['setup'], both['learning'])
        self.assertEqual(both['setup'][1]['reason'], 'strip_default_namespace_kept')
        self.assertEqual(self.selection_root(), self.root)

    def test_released_file_and_another_install_settles_carryover_unsupported(self):
        """F, then another state-format-2 install: carry-forward takes only 1.x origins.

        The new install keeps the file's namespace (``preserved``); its
        renewal is ``carryover_unsupported`` on every pass and maintenance
        settles and publishes the running version instead of retrying. The
        new journal starts at the released ``1.1.12``, below the running version.
        """
        from memvane.journal.api import inspect_journal
        from memvane.kernel import memvane_version
        from memvane.kernel.memvane_version import plugin_version, version_key
        from memvane.learning import default_renewal as renewal
        from memvane.learning.context_learning import selector_heal
        earlier = self.namespace_files()
        self.assertEqual(self.built.restore().get('status'), 'released')
        other_id = '5' * 32
        with mock.patch.object(memvane_version, 'plugin_version', return_value='1.1.12'):
            other = build_install(self, self.fixture, install_id=other_id)
        self.assertEqual(inspect_journal(other.decision['journalPath'])['maxPluginVersion'], '1.1.12')
        self.assertLess(version_key('1.1.12'), version_key(plugin_version()))
        self.assertEqual(default_enrollment.record(self.project, other.state, other_id)['status'], 'preserved')
        self.assertFalse(default_enrollment.carry_supported(self.project, self.root, other.state))
        for _ in range(2):
            lease = selector_heal._prepare_lease(None)
            try:
                self.assertEqual(renewal.renew(self.project, other.state, other_id, lease_fd=lease),
                                 {'status': 'carryover_unsupported'})
            finally:
                os.close(lease)
        from memvane.learning import selector_maintenance
        for _ in range(2):
            incomplete = []
            self.assertIs(selector_maintenance._run(str(self.project), force=True, incomplete=incomplete), True)
            self.assertEqual(incomplete, [])
        self.assertEqual(inspect_journal(other.decision['journalPath'])['maxPluginVersion'], plugin_version())
        self.assertFalse((other.state / default_enrollment.NAME).exists())
        self.assertEqual(self.namespace_files(), earlier)
        self.assertEqual(self.settings.read_bytes(), self.released)

    def test_carryover_unsupported_owes_no_warm_of_the_earlier_namespace(self):
        """F, then another state-format-2 install; the earlier namespace is prepared but never warmed.

        That namespace is not the new install's to warm (``renew`` settles
        ``carryover_unsupported`` and the run skips its warm): after one
        completed request, the next SessionStart, sync and wake spawn nothing.
        """
        from memvane.journal.api import ledger_read_json
        from memvane.learning import selector_maintenance as maintenance
        from memvane.runtime.api import sync_owner
        self.assertTrue(maintenance._missing_warm_at(self.root))
        self.assertEqual(self.built.restore().get('status'), 'released')
        other_id = '5' * 32
        other = build_install(self, self.fixture, install_id=other_id)
        path = other.state / maintenance.REQUEST_FILE
        spawned = []

        def request(**kwargs):
            with sync_owner(Path(other.decision['storePath']), wait=False) as owner:
                self.assertIsNotNone(owner)
                return maintenance._request_owned(other.decision, owner, **kwargs)
        with mock.patch.object(maintenance.subprocess, 'Popen', side_effect=lambda *a, **k: spawned.append(a)):
            self.assertEqual(request(force=True)['status'], 'spawned')
            attempt = ledger_read_json(path)
            with mock.patch.dict(os.environ, {'MEMVANE_SELECTOR_REQUEST_NS': str(attempt['requestedNs'])}):
                self.maintain()
            row = ledger_read_json(path)
            self.assertEqual(row, {'requestedNs': attempt['requestedNs'], 'failures': 0, 'retryAfterNs': 0})
            self.assertIs(maintenance._pending_request(row, other.decision), False)
            for origin in ('session', 'sync'):
                self.assertEqual(request(force=False, origin=origin), {'status': 'skipped'})
            with mock.patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': ''}):
                self.assertEqual(maintenance.due_request(str(self.project)), {'status': 'none'})
        self.assertEqual(len(spawned), 1)
        self.assertEqual(ledger_read_json(path), row)
        self.assertTrue(maintenance._missing_warm_at(self.root))
        self.assertEqual(self.settings.read_bytes(), self.released)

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




class ReleasedWriterReplay(LocalInstall):
    """The file and namespace each released writer leaves, read and refused by this bundle as written."""

    def replay_default(self, tag):
        self.enroll_released(tag)
        released = self.settings.read_bytes()
        self.assertEqual(self.file()['sharedLearning']['root'], str(self.root))
        self.assertEqual(self.config()['config']['sharedLearning']['root'], str(self.root))
        self.assertEqual(self.record(), 'preserved')
        self.assertEqual(self.selection_root(), self.root)
        self.assertEqual(self.strip(), {'status': 'rejected', 'reason': 'strip_default_namespace_kept',
                                        'changesApplied': 0})
        self.assertEqual(self.settings.read_bytes(), released)

    def test_default_enrollment_of_v1_1_12_rev_3(self):
        self.replay_default('v1.1.12+rev.3')

    def test_explicit_setup_of_v1_1_0_strips_once(self):
        root = self.explicit('v1.1.0')
        self.assertEqual(self.file()['sharedLearning']['root'], str(root))
        review = self.strip()
        self.assertEqual(review['status'], 'review_required', review)
        self.assertEqual(self.strip(review['settingsSha256'])['status'], 'stripped')
        self.assertEqual(self.config()['localLearningRoot'], str(root))
        self.assertEqual(self.selection_root(), root)


class ExplicitSetupStopped(LocalInstall):
    """L with learning flags; this bundle's explicit setup stopped between the two profile files."""

    def test_mixed_profile_pair_gives_one_fixed_reason(self):
        self.write(self.settings, {**self.file(), 'contextLearning': {'autoCycle': True, 'capture': True}})
        before = self.settings.read_bytes()
        with self.assertRaises(Interrupted):
            self.explicit(fault='profile_written')
        root = learning_profile.local_namespaces(self.project)[0]
        self.assertTrue((root / learning_profile.NAME).is_file())
        self.assertNotEqual(self.read(learning_profile.INSTALL, root) if (root / learning_profile.INSTALL).exists()
                            else None, {**self.read(learning_profile.NAME, root), 'phase': 'activated'})
        results = [self.cli(command) for command in ('setup', 'learning', 'setup')]
        self.assertEqual(results, [(1, {'status': 'rejected', 'reason': 'strip_profile_changing',
                                        'changesApplied': 0})] * 3)
        self.assertEqual(self.settings.read_bytes(), before)


class ExplicitAndIntentProfiles(LocalInstall):
    """This bundle's default enrollment (L), then the released ``v1.1.12`` explicit setup (F naming its namespace).

    Both namespaces hold an activated profile; the explicit one is first for
    the settings reader, the strip review and apply, the enrollment record and
    renewal. This bundle's own explicit setup after the default enrollment
    refuses at prepare instead (``LocalLearningSettings``).
    """

    def test_explicit_namespace_comes_first_for_every_reader_and_writer(self):
        from memvane.learning import default_renewal as renewal
        from memvane.learning.context_learning import selector_heal
        self.enroll()
        explicit = self.explicit(RELEASED)
        self.assertEqual(self.config()['localLearningRoots'], [str(explicit), str(self.root)])
        self.assertEqual(self.selection_root(), explicit)
        review = self.strip()
        self.assertEqual(review['status'], 'review_required', review)
        self.assertEqual(self.strip(review['settingsSha256'])['status'], 'stripped')
        before = self.settings.read_bytes()
        self.assertEqual(self.config()['localLearningRoot'], str(explicit))
        self.assertEqual(self.selection_root(), explicit)
        files = {str(path): path.read_bytes() for path in sorted(explicit.rglob('*'))
                 if path.is_file() and '.sqlite' not in path.name}
        self.assertEqual(self.record(), 'preserved')
        lease = selector_heal._prepare_lease(None)
        try:
            renewed = renewal.renew(self.project, self.state, self.install_id, lease_fd=lease)
        finally:
            os.close(lease)
        self.assertEqual(renewed.get('status'), 'current', renewed)
        self.assertEqual({str(path): path.read_bytes() for path in sorted(explicit.rglob('*'))
                          if path.is_file() and '.sqlite' not in path.name}, files)
        self.assertEqual(self.selection_root(), explicit)
        self.assertEqual(self.settings.read_bytes(), before)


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

    def settings_writer(self, skip_paths):
        """The dashboard's settings writer (preview, then locked apply) for ``skipPaths``."""
        from memvane.ui import project_settings, read_adapters
        target = {'targetId': self.install_id, 'installId': self.install_id, 'kind': 'main',
                  'targetRoot': str(self.project), 'projectRoot': str(self.project),
                  'stateRoot': str(self.state), 'routeState': self.decision['state']}
        with mock.patch.object(read_adapters, 'resolve_target', return_value=target), mock.patch.dict(
                os.environ, {'MEMVANE_TEST_ALLOW_UNINSTALLED_ROOT': '1'}):
            preview = project_settings.preview_project_settings(self.install_id, {'skipPaths': skip_paths})
            applied = project_settings.apply_project_settings(self.install_id, {'skipPaths': skip_paths},
                                                              preview['previewSha256'])
        self.assertEqual(applied['status'], 'applied', applied)
        return self.settings.read_bytes()

    def test_settings_written_after_a_stopped_renewal_restores_the_old_pair(self):
        """Renewal stopped at its fourth write (new install file, old profile file), then a settings write.

        The intent's settings bytes are gone, so its new pair is never
        published: the old pair comes back under the same owner, scope and
        target CAS and the file keeps the user's write. A fresh renewal then
        reads the edited file and waits for the owner's approval.
        """
        from memvane.learning import default_renewal as renewal
        from memvane.learning.context_learning import selector_heal
        self.enroll()
        old = self.targets()
        self.interrupt_renewal(4, '9.9.4')
        self.assertNotEqual(self.read(learning_profile.INSTALL),
                            {**self.read(learning_profile.NAME), 'phase': 'activated'})
        edited = self.settings_writer(['build'])
        restored = []
        real = renewal._restore

        def counting(*args):
            restored.append(self.targets())
            real(*args)
            restored.append(self.targets())
        with mock.patch.object(renewal, '_restore', side_effect=counting):
            self.maintain()
        self.assertEqual(len(restored), 2)
        self.assertEqual(restored[1], old)
        self.assert_settled(self.root)
        self.assertEqual(self.targets(), old)
        self.assertEqual(self.settings.read_bytes(), edited)
        self.assertEqual(self.record(), 'preserved')
        # A fresh renewal under the edited file needs the owner's approval again; it writes nothing.
        lease = selector_heal._prepare_lease(None)
        try:
            with self.assertRaisesRegex(ValueError, 'renewal_binding_changed'):
                renewal.renew(self.project, self.state, self.install_id, lease_fd=lease)
        finally:
            os.close(lease)
        self.assertEqual(self.targets(), old)
        self.assertFalse((self.root / learning_profile.RENEWAL).exists())

    def settle_request(self, first):
        """One spawned request run by maintenance; returns its completed row and the spawn count afterwards."""
        from memvane.journal.api import ledger_read_json
        from memvane.learning import selector_maintenance as maintenance
        path = self.state / maintenance.REQUEST_FILE
        spawned = []
        with mock.patch.object(maintenance.subprocess, 'Popen', side_effect=lambda *a, **k: spawned.append(a)):
            self.assertEqual(self.request(**first)['status'], 'spawned')
            attempt = ledger_read_json(path)
            with mock.patch.dict(os.environ, {'MEMVANE_SELECTOR_REQUEST_NS': str(attempt['requestedNs'])}):
                self.maintain()
            row = ledger_read_json(path)
            self.assertEqual(row, {'requestedNs': attempt['requestedNs'], 'failures': 0, 'retryAfterNs': 0})
            self.assertIs(maintenance._pending_request(row, self.decision), False)
            for origin in ('session', 'sync'):
                self.assertEqual(self.request(force=False, origin=origin), {'status': 'skipped'})
            with mock.patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': ''}):
                self.assertEqual(maintenance.due_request(str(self.project)), {'status': 'none'})
        self.assertEqual(ledger_read_json(path), row)
        return len(spawned)

    def test_request_after_a_restored_pair_that_needs_reapproval_completes(self):
        """Renewal stopped at its fourth write, then the dashboard's settings write: one request settles it.

        The run restores the old pair and the fresh renewal needs the owner's
        approval (``renewal_binding_changed``): a settled outcome, so the
        request row completes and later SessionStarts and syncs spawn nothing.
        """
        self.enroll()
        self.warmed()
        old = self.targets()
        self.interrupt_renewal(4, '9.9.4')
        edited = self.settings_writer(['build'])
        self.assertEqual(self.settle_request({'force': True}), 1)
        self.assert_settled(self.root)
        self.assertEqual(self.targets(), old)
        self.assertEqual(self.settings.read_bytes(), edited)
        self.assertEqual(self.record(), 'preserved')

    def test_opt_out_after_a_stopped_renewal_restores_the_old_pair_once(self):
        """Renewal stopped at its fourth write, then the owner's opt-out (``capture: false``) in the file.

        The stopped intent still owns the targets: the request is spawned for
        it, the run only restores the old pair, and with nothing left the
        opt-out skips every later request.
        """
        from memvane.learning import selector_maintenance as maintenance
        self.enroll()
        self.warmed()
        old = self.targets()
        self.interrupt_renewal(4, '9.9.4')
        self.write(self.settings, {**self.file(), 'contextLearning': {'capture': False}})
        opted_out = self.settings.read_bytes()
        self.assertEqual(self.record(), 'disabled')
        self.assertEqual(self.settle_request({'force': False, 'origin': 'session'}), 1)
        self.assertFalse((self.root / learning_profile.RENEWAL).exists())
        self.assertEqual(self.targets(), old)
        self.assertEqual(self.settings.read_bytes(), opted_out)
        events = []
        with mock.patch.object(maintenance, '_request_event', side_effect=lambda *a, **k: events.append(a[2])):
            self.assertEqual(self.request(force=True), {'status': 'skipped'})
        self.assertEqual(events, ['learning_disabled'])

    def test_settings_written_again_during_a_stopped_restore_still_settles(self):
        """The restore itself stopped after one write, then another settings write: the next pass finishes it.

        The settings lock serializes the writers, so a settings write lands
        only between two passes; the rolling-back intent holds no settings bytes.
        """
        from memvane.learning import default_renewal as renewal
        self.enroll()
        old = self.targets()
        self.interrupt_renewal(4, '9.9.4')
        self.settings_writer(['build'])
        real = renewal._restore_bytes

        def stop(*args, **kwargs):
            real(*args, **kwargs)
            raise Interrupted('restore')
        with mock.patch.object(renewal, '_restore_bytes', side_effect=stop):
            with self.assertRaises(Interrupted):
                self.maintain()
        self.assertEqual(self.read(learning_profile.RENEWAL)['phase'], 'rolling_back')
        edited = self.settings_writer(['dist'])
        self.maintain()
        self.assert_settled(self.root)
        self.assertEqual(self.targets(), old)
        self.assertEqual(self.settings.read_bytes(), edited)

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


class CarryFixture(LocalInstall):
    """A released enrollment's namespace, its install released and another install built.

    The earlier install's own records are of a state-format-1 install, which
    only a released 1.x bundle writes; ``_earlier_install_selected`` and
    ``carry_supported`` stand in for that proof. The released enrollment, the carry-forward, the strip, the
    renewal and teacher-enable writers and maintenance are real.
    """

    teacher_off = True

    def before_release(self):
        """The earlier install's last writes, while it is still the selected one."""

    def setUp(self):
        super().setUp()
        self.enroll_released()
        self.before_release()
        self.assertEqual(self.built.restore().get('status'), 'released')
        self.other_id = '5' * 32
        self.other = build_install(self, self.fixture, install_id=self.other_id)
        self.carried = []
        stand_in = mock.patch.object(default_enrollment, '_earlier_install_selected',
                                     side_effect=lambda *args: self.carried.append(args[2]))
        stand_in.start()
        self.addCleanup(stand_in.stop)
        supported = mock.patch.object(default_enrollment, 'carry_supported', return_value=True)
        supported.start()
        self.addCleanup(supported.stop)

    def other_request(self, **kwargs):
        """The selector request of the install built after the release (spawn stubbed by the caller)."""
        from memvane.learning import selector_maintenance as maintenance
        from memvane.runtime.api import sync_owner
        with sync_owner(Path(self.other.decision['storePath']), wait=False) as owner:
            self.assertIsNotNone(owner)
            return maintenance._request_owned(self.other.decision, owner, **kwargs)

    def carry(self):
        self.maintain()
        self.assertEqual(self.carried, [default_enrollment._intent(self.project, self.root, self.install_id)])
        self.assertEqual(json.loads((self.other.state / default_enrollment.NAME).read_text(encoding='utf8')),
                         default_enrollment._intent(self.project, self.root, self.other_id))


class CarriedNamespace(CarryFixture):
    """The carried namespace's transactions, stopped after the carry."""

    def test_strip_keeps_the_root_of_a_carried_namespace(self):
        """Before the carry the file's root is its only trace; after it the namespace is still install-keyed."""
        result = self.strip()
        self.assertEqual(result, {'status': 'rejected', 'reason': 'strip_local_learning_missing',
                                  'changesApplied': 0})
        self.carry()
        self.assertEqual(self.strip(), {'status': 'rejected', 'reason': 'strip_default_namespace_kept',
                                        'changesApplied': 0})

    def test_carried_namespace_settles_stopped_transactions(self):
        from memvane.learning import default_teacher_enable as enable
        self.carry()
        stripped = self.settings.read_bytes()
        self.assertEqual(self.config()['config']['sharedLearning']['root'], str(self.root))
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



def written(root, intent):
    """(inode, mtime, bytes) of every namespace file and the intent: the same bytes written again change the inode."""
    paths = [path for path in sorted(Path(root).rglob('*')) if path.is_file() and '.sqlite' not in path.name]
    return {str(path): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()) for path in (*paths, intent)}


def republish(path):
    """``path``'s own bytes put back by an atomic replace (a new inode) with the same mtime: one second, one content."""
    info = path.stat()
    temp = path.with_name(path.name + '.same')
    temp.write_bytes(path.read_bytes())
    temp.chmod(stat.S_IMODE(info.st_mode))
    os.replace(temp, path)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))


class SameBytesAndReboot(LocalInstall):
    """Two axes of the state table on an enrolled install: one content in one second, and a reboot.

    Every decision reads bytes and inodes, not a modification time alone, and
    records compare nodes by inode (``st_dev`` is compared only within one
    process): neither axis changes an outcome or makes a write.
    """

    teacher_off = True

    def setUp(self):
        super().setUp()
        self.enroll()
        self.warmed()

    def outcome(self):
        """The overlay, the enrollment record, the profile binding and the strip review."""
        return self.config(), self.record(), self.binds(), self.strip()

    def test_same_bytes_in_the_same_second_change_no_decision_and_no_write(self):
        before = self.outcome()
        folder = settings_api.folder(self.project)
        for path in (self.settings, folder / 'route.json', folder / settings_types.LOCAL_SELECTION_MARKER,
                     self.state / default_enrollment.NAME):
            with self.subTest(path=path.name):
                republish(path)
                files = written(self.root, self.state / default_enrollment.NAME)
                self.assertEqual(self.outcome(), before)
                self.enroll(expect='preserved')
                self.maintain()
                self.assertEqual(written(self.root, self.state / default_enrollment.NAME), files)

    def test_a_reboot_changes_no_decision_and_no_write(self):
        before, files = self.outcome(), written(self.root, self.state / default_enrollment.NAME)
        with simulated_reboot():
            self.assertEqual(self.outcome(), before)
            self.enroll(expect='preserved')
            self.maintain()
        self.assertEqual(written(self.root, self.state / default_enrollment.NAME), files)


class CarryAcrossAxes(CarryFixture):
    """The carry of an earlier install's namespace across the same two axes."""

    def intent(self):
        return self.other.state / default_enrollment.NAME

    def test_a_carry_after_a_reboot_reads_the_earlier_records_and_its_next_pass_writes_nothing(self):
        """The earlier install's records were sealed before the reboot; the carry and the next pass run after it."""
        with simulated_reboot():
            self.carry()
            files = written(self.root, self.intent())
            self.maintain()
        self.assertEqual(written(self.root, self.intent()), files)
        self.assertEqual(self.config()['config']['sharedLearning']['root'], str(self.root))
        self.assertEqual(default_enrollment.record(self.project, self.other.state, self.other_id)['status'],
                         'preserved')

    def test_carry_records_republished_in_the_same_second_change_no_decision_and_no_write(self):
        self.carry()
        root = self.config()['config']['sharedLearning']['root']
        for path in (self.intent(), self.root / default_enrollment.BINDING, self.settings):
            with self.subTest(path=path.name):
                republish(path)
                files = written(self.root, self.intent())
                self.maintain()
                self.assertEqual(written(self.root, self.intent()), files)
                self.assertEqual(self.config()['config']['sharedLearning']['root'], root)
                self.assertEqual(default_enrollment.record(self.project, self.other.state, self.other_id)['status'],
                                 'preserved')
        self.assertEqual(len(self.carried), 1)


class Killed(BaseException):
    """The selector child killed mid-run: nothing after it settles the request row."""


class CarryRestoredUnderOptOut(CarryFixture):
    """Same version: the carry's renewal killed mid-write, the owner's opt-out, then learning on again."""

    def test_opt_out_restore_keeps_the_carry_owed_until_learning_returns(self):
        from memvane.journal.api import ledger_read_json
        from memvane.learning import default_renewal as renewal
        from memvane.learning import selector_maintenance as maintenance
        path = self.other.state / maintenance.REQUEST_FILE
        self.warmed()
        old, source = self.targets(), self.settings.read_bytes()
        spawned, clock, now = [], [0], time.time_ns

        def request(expected, **kwargs):
            # Each request comes after the previous one's floor.
            clock[0] += (maintenance.REQUEST_SECONDS + 1) * 10**9
            with mock.patch.object(maintenance.subprocess, 'Popen', side_effect=lambda *a, **k: spawned.append(a)), \
                    mock.patch.object(maintenance.time, 'time_ns', side_effect=lambda: now() + clock[0]):
                self.assertEqual(self.other_request(**kwargs)['status'], expected)
            return ledger_read_json(path)

        def run(row, *patches):
            with ExitStack() as stack:
                for patch in patches:
                    stack.enter_context(patch)
                stack.enter_context(mock.patch.dict(os.environ, {'MEMVANE_SELECTOR_REQUEST_NS': str(row['requestedNs'])}))
                self.maintain()
            return ledger_read_json(path)

        def killed(*args, **kwargs):
            raise Killed('renewal')
        # A newer host version: the carried namespace's renewal has a new pair to write.
        self.select(host='claude', version='9.9.1', marker='B9.9.1')
        row = request('spawned', force=False, origin='session')
        self.assertIs(row[maintenance.CARRYOVER_PENDING], True)
        with self.assertRaises(Killed):
            run(row, mock.patch.object(renewal, '_restore_bytes', side_effect=killed))
        self.assertTrue((self.other.state / default_enrollment.NAME).is_file())
        self.assertTrue((self.root / learning_profile.RENEWAL).is_file())
        self.assertEqual(ledger_read_json(path), row)
        # The owner's opt-out: one request restores the old pair and leaves the carry owed.
        self.write(self.settings, {**self.file(), 'contextLearning': {'capture': False}})
        self.assertEqual(default_enrollment.record(self.project, self.other.state, self.other_id)['status'],
                         'disabled')
        row = request('spawned', force=False, origin='session')
        self.assertEqual(run(row), {'requestedNs': row['requestedNs'], 'failures': 0, 'retryAfterNs': 0,
                                    maintenance.CARRYOVER_PENDING: True})
        self.assertFalse((self.root / learning_profile.RENEWAL).exists())
        self.assertEqual(self.targets(), old)
        self.assertEqual(len(spawned), 2)
        request('skipped', force=True)
        with mock.patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': ''}), \
                mock.patch.object(maintenance.subprocess, 'Popen', side_effect=lambda *a, **k: spawned.append(a)):
            self.assertEqual(maintenance.due_request(str(self.project)), {'status': 'none'})
        self.assertEqual(len(spawned), 2)
        # Learning on again at the same version: the owed carry renews the namespace once.
        self.settings.write_bytes(source)
        row = request('spawned', force=False, origin='session')
        self.assertEqual(run(row), {'requestedNs': row['requestedNs'], 'failures': 0, 'retryAfterNs': 0})
        self.assert_settled(self.root)
        self.assertNotEqual(self.targets(), old)
        self.assertEqual(default_enrollment.record(self.project, self.other.state, self.other_id)['status'],
                         'preserved')
        for origin in ('session', 'sync'):
            request('skipped', force=False, origin=origin)
        self.assertEqual(len(spawned), 3)


CHILD_ENABLE_STOPPED = '''import json, sys
from pathlib import Path
cfg = json.loads(sys.argv[1])
from memvane.learning import default_teacher_enable as enable


class Stopped(Exception):
    pass


def fault(point):
    if point == 'intent':
        raise Stopped(point)
try:
    enable.run(Path(cfg['root']), cfg['project'], host='claude', host_version=cfg['version'],
               install_id=cfg['installId'], fault=fault)
except Stopped:
    print(json.dumps({'stopped': 'intent'}))
'''


class CarryOriginPending(CarryFixture):
    """The released bundle's teacher-enable stopped at its intent on the earlier namespace, then the carry.

    That intent is the earlier install's: only its own bundle finishes or
    undoes it. The carry settles as ``carryover_origin_pending`` on every pass
    (the running version is published and no request is due) until the owner
    restores the origin; then the carry runs once.
    """

    def before_release(self):
        from memvane.learning import default_teacher_enable as enable
        (self.root / teacher_state.SWITCH_NAME).unlink()
        script = self.tmp / 'enable_stopped.py'
        script.write_text(CHILD_ENABLE_STOPPED, encoding='utf8')
        cfg = {'project': str(self.project), 'root': str(self.root), 'installId': self.install_id,
               'version': self.version}
        code, out, err = self.run_child([str(self.bin / 'python3'), '-B', str(script), json.dumps(cfg)],
                                        patched=True, bundle=old_bundle(RELEASED))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out.strip().splitlines()[-1]), {'stopped': 'intent'})
        self.assertTrue((self.root / enable.INTENT).is_file())

    def test_stopped_origin_intent_settles_the_carry_until_the_owner_restores_it(self):
        from memvane.learning import default_teacher_enable as enable
        from memvane.learning import selector_maintenance as maintenance
        earlier = self.namespace_files()
        self.assertEqual(default_enrollment.record(self.project, self.other.state, self.other_id)['status'],
                         'preserved')
        self.assertEqual(default_enrollment.carry_blocked(self.project, self.root, self.other.state),
                         'carryover_origin_pending')
        spawned = []
        with mock.patch.object(maintenance.subprocess, 'Popen', side_effect=lambda *a, **k: spawned.append(a)):
            for origin in ('session', 'sync'):
                self.assertEqual(self.other_request(force=False, origin=origin), {'status': 'skipped'})
        self.assertEqual(spawned, [])
        for _ in range(2):
            incomplete = []
            self.assertIs(maintenance._run(str(self.project), force=True, incomplete=incomplete), True)
            self.assertEqual(incomplete, [])
        self.assertEqual(self.carried, [])
        self.assertFalse((self.other.state / default_enrollment.NAME).exists())
        self.assertEqual(self.namespace_files(), earlier)
        # The owner undoes the stopped enable with the product's restore; the next pass carries once.
        self.assertEqual(enable.restore(self.root, self.project)['status'], 'restored')
        self.assertFalse((self.root / enable.INTENT).exists())
        self.assertIsNone(default_enrollment.carry_blocked(self.project, self.root, self.other.state))
        self.carry()



def stat_field(name):
    """Index of ``name`` in the ``os.stat_result`` sequence."""
    return ('st_mode', 'st_ino', 'st_dev', 'st_nlink', 'st_uid', 'st_gid', 'st_size',
            'st_atime', 'st_mtime', 'st_ctime').index(name)


class UpgradeStoppedRenewal(LocalInstall):
    """The journal at ``1.1.12`` (an earlier release ran it), this bundle running: an upgrade's renewal."""

    teacher_off = True
    built_version = '1.1.12'

    def test_opt_out_restore_leaves_the_upgrade_to_renew_when_learning_returns(self):
        """Renewal stopped at its fourth write, the owner's opt-out, then learning on again at the same version.

        Under opt-out maintenance only restores the old pair and publishes no
        version, so the request is not due while learning is off and the next
        request after the opt-out is removed renews and publishes.
        """
        from memvane.journal.api import inspect_journal
        from memvane.learning import selector_maintenance as maintenance
        journal = self.decision['journalPath']
        self.assertEqual(inspect_journal(journal)['maxPluginVersion'], '1.1.12')
        self.enroll()
        self.warmed()
        old = self.targets()
        self.interrupt_renewal(4, '9.9.4')
        source = self.settings.read_bytes()
        self.write(self.settings, {**self.file(), 'contextLearning': {'capture': False}})
        self.assertEqual(self.record(), 'disabled')
        incomplete = []
        self.assertIs(maintenance._run(str(self.project), force=True, incomplete=incomplete), maintenance._RESTORED)
        self.assertEqual(incomplete, [])
        self.assertFalse((self.root / learning_profile.RENEWAL).exists())
        self.assertEqual(self.targets(), old)
        self.assertEqual(inspect_journal(journal)['maxPluginVersion'], '1.1.12')
        spawned = []
        with mock.patch.object(maintenance.subprocess, 'Popen', side_effect=lambda *a, **k: spawned.append(a)):
            self.assertEqual(self.request(force=False, origin='session'), {'status': 'skipped'})
            self.assertEqual(spawned, [])
            # The owner removes the opt-out: the file is as before it.
            self.settings.write_bytes(source)
            self.assertEqual(self.request(force=False, origin='session')['status'], 'spawned')
        self.assertEqual(len(spawned), 1)
        self.maintain()
        self.assert_settled(self.root)
        self.assertNotEqual(self.targets(), old)
        self.assertEqual(inspect_journal(journal)['maxPluginVersion'], self.version)


class BundleEvidenceReads(FixtureCase):
    """``host_inventory`` evidence: one ``O_NOFOLLOW`` fd, a bounded read, the same identity after it."""

    def setUp(self):
        super().setUp()
        self.path = self.tmp / 'types.py'
        self.path.write_bytes(b'LOCAL_LEARNING_OVERLAY = 1\n')

    def test_regular_file_reads_whole_with_its_identity(self):
        info = os.lstat(self.path)
        found = host_inventory._file_evidence(self.path)
        self.assertEqual(found, ((info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns),
                                 self.path.read_bytes()))
        self.assertEqual(host_inventory._node_evidence(self.path), found)
        self.assertIsNone(host_inventory._file_evidence(self.tmp / 'missing'))
        self.assertIsNone(host_inventory._node_evidence(self.tmp / 'missing'))

    def test_file_growing_while_read_is_unreadable(self):
        real = os.read
        grown = []

        def growing(fd, size):
            data = real(fd, size)
            if not grown:
                grown.append(True)
                with open(self.path, 'ab') as stream:
                    stream.write(b'# appended while read\n')
            return data
        with mock.patch.object(host_inventory.os, 'read', side_effect=growing):
            with self.assertRaisesRegex(ValueError, 'bundle_settings_unreadable'):
                host_inventory._file_evidence(self.path)
        grown.clear()
        with mock.patch.object(host_inventory.os, 'read', side_effect=growing):
            identity, data = host_inventory._node_evidence(self.path)
        self.assertEqual(data, b'')
        self.assertEqual(identity[3], self.path.stat().st_size)

    def test_oversized_file_is_unreadable_and_never_read_past_the_limit(self):
        reads = []
        real = os.read

        def counted(fd, size):
            reads.append(size)
            return real(fd, size)
        with mock.patch.object(host_inventory, '_EVIDENCE_LIMIT', 8), \
                mock.patch.object(host_inventory.os, 'read', side_effect=counted):
            with self.assertRaisesRegex(ValueError, 'bundle_settings_unreadable'):
                host_inventory._file_evidence(self.path)
            self.assertEqual(host_inventory._node_evidence(self.path)[1], b'')
        self.assertEqual(reads, [])

    def test_path_under_a_file_is_absent(self):
        self.assertIsNone(host_inventory._node_evidence(self.path / 'memvane/settings/types.py'))

    def test_link_fifo_and_directory_are_identity_only_and_never_block(self):
        link = self.tmp / 'link.py'
        link.symlink_to(self.path)
        fifo = self.tmp / 'fifo'
        os.mkfifo(fifo, 0o600)
        for node in (link, fifo, self.tmp):
            with self.subTest(node=node.name):
                info = os.lstat(node)
                self.assertEqual(host_inventory._node_evidence(node),
                                 ((info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns), b''))
                with self.assertRaisesRegex(ValueError, 'bundle_settings_unreadable'):
                    host_inventory._file_evidence(node)


if __name__ == '__main__':
    import unittest
    unittest.main()
