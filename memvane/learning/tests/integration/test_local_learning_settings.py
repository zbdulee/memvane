"""Machine-local learning settings: the state table of the settings file and the install overlay.

Each test is one cell of the state table for the rules in
``memvane/learning/README.md`` ("기계별 학습 설정"); its docstring names the cell as
settings file / installed readers / pending intent (L: no machine value in the file,
F: a released writer's values, FL≠: another machine's root, N: this bundle, O: an
older release). Inputs come from real writers: this bundle's default enrollment, the
released ``v1.1.12`` enrollment (``git archive`` of the tag, run as a child
with the same installed-host stand-ins), the real renewal and teacher-enable
writers. The install is a real selected install (``build_install``), so the
settings reader finds the default intent through the project's route record.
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
from memvane.learning.context_learning import learning_profile, shared, teacher_state
from memvane.learning.tests.old_bundle_121 import EnabledInstall, Interrupted, old_bundle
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

    def profile(self):
        return self.read(learning_profile.NAME)['proposal']

    def binds(self):
        return learning_profile._binding_matches(self.profile(), learning_profile.effective_settings(self.project))

    def record(self):
        return default_enrollment.record(self.project, self.state, self.install_id)['status']

    def strip(self, sha256=None):
        return default_enrollment.strip_settings(self.project, expected_sha256=sha256)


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
        self.assertIsNone(self.config()['localLearning'])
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
        with self.assertRaisesRegex(ValueError, 'strip_settings_changed'):
            self.strip(review['settingsSha256'])
        self.assertEqual(self.settings.read_bytes(), before)

    def test_strip_refuses_while_an_older_host_is_installed(self):
        """N+O: an older enabled host reads only the file, so the strip is refused."""
        self.select(host='claude', version='1.1.11', marker='A')
        with self.assertRaisesRegex(ValueError, 'strip_older_host_installed'):
            self.strip()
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
        review = sha(self.settings)
        with self.assertRaisesRegex(ValueError, 'strip_intent_pending'):
            self.strip(review)
        self.assertEqual(self.settings.read_bytes(), self.released)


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
        with self.assertRaisesRegex(ValueError, 'strip_intent_pending|profile_'):
            self.strip(sha(self.settings))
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


if __name__ == '__main__':
    import unittest
    unittest.main()
