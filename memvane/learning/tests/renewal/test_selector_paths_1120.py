"""A selector whose interpreter, model or adapter is gone waits quietly; a moved model is rebound.

Real: the maintenance entry, the request file, the observation, the renewal
transaction and its plan, the notice stamps. Stand-ins: the host bundles and
listings, heal and warm (``RenewalFixture``), the spawn and the clock.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from unittest import mock

from memvane.journal.api import ledger_read_json
from memvane.learning import default_enrollment, project_learning_setup as setup
from memvane.learning import selector_maintenance as maintenance
from memvane.learning import selector_paths, selector_renewal_observation as observation
from memvane.learning.context_learning import adapter, learning_profile, project_scope, runtime_setup
from memvane.learning.context_learning import selector_heal, teacher_state
from memvane.learning.tests.renewal_fixture import RenewalFixture

SECOND = 10**9
DAY_MS = 24 * 3600 * 1000


class PathsFixture(RenewalFixture):
    teacher_off_switch = True

    def setUp(self):
        super().setUp()
        self.child = {}
        for target, options in (
                ('memvane.runtime.api.validate_sync_owner', {}),
                ('memvane.runtime.api.request', {'return_value': {'status': 'queued'}}),
                ('memvane.kernel.memvane_version.plugin_version', {'return_value': '1.0.16'}),
                ('memvane.journal.api.inspect_journal', {'return_value': {
                    'state': 'selected', 'installId': 'fixture', 'maxPluginVersion': '1.0.16'}})):
            patched = mock.patch(target, **options)
            patched.start()
            self.addCleanup(patched.stop)

    def request(self, seconds, origin='sync'):
        """One request at ``seconds``: whether it started a run."""
        with mock.patch.object(maintenance.time, 'time_ns', return_value=seconds * SECOND), \
                mock.patch.object(maintenance.subprocess, 'Popen') as spawned:
            maintenance._request_owned(self.decision, object(), force=False, origin=origin)
        if spawned.call_count:
            self.child = {key: value for key, value in spawned.call_args.kwargs['env'].items()
                          if key.startswith('MEMVANE_SELECTOR_REQUEST_')}
        return spawned.call_count

    def run_requested(self):
        """The requested run through the entry; its stderr."""
        project_scope._MODEL_CACHE.clear()  # Every run is its own process.
        with mock.patch.dict(os.environ, self.child):
            return self.maintenance()[1]

    def runtime_is(self, model, **changed):
        """What the activated runtime names: an argument None is a runtime without that path."""
        selector_heal.official_runtime.return_value = (str(changed.get('python', self.runtime)),
                                                       None if model is None else str(model))

    def activate(self, model):
        """``activate-learning-runtime`` of ``model``: the pointer and the attested identity."""
        self.runtime_is(model)
        root = runtime_setup.default_managed_root()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.write(root / 'active.json', {'attestation': {'base_model_sha256': adapter.model_identity(str(model))}})

    def rows(self, event):
        from memvane.diagnostics import api as diagnostics
        return [call.kwargs for call in diagnostics.emit.call_args_list if call.args[0] == event]

    def ended(self):
        return [(row['outcome'], row.get('reason')) for row in self.rows('learning.selector.maintenance')
                if row['outcome'] != 'started' and row.get('reason') != 'host_inventory_read']

    def envelope(self, name=project_scope.NAME):
        return json.loads((self.root / name).read_text())['proposal']


class MissingPath(PathsFixture):
    def waits(self, reason):
        """One run ends on ``reason`` and no later request runs or logs."""
        self.assertEqual(self.request(1000, origin='global'), 1)
        error = self.run_requested()
        self.assertNotIn('Traceback', error)
        self.assertEqual(self.ended()[-1], ('deferred', reason))
        row = ledger_read_json(self.install / maintenance.REQUEST_FILE)
        self.assertEqual((row['failures'], row['retryAfterNs']), (0, 0))
        settled = self.rows('learning.selector.request')[-1]
        self.assertEqual((settled['outcome'], settled['reason']), ('deferred', reason))
        self.assertEqual(observation.verdict(self.decision), reason)
        logged = len(self.rows('learning.selector.request'))
        for seconds in (1030, 1700, 90000):
            for origin in ('sync', 'session', 'global'):
                self.assertEqual(self.request(seconds, origin=origin), 0)
        self.assertEqual(len(self.rows('learning.selector.request')), logged)
        self.assertEqual(self.snapshot_targets(), self.original)

    def recovers(self):
        self.assertEqual(observation.verdict(self.decision), observation.PATHS_CHANGED)
        self.assertEqual(self.request(100000), 1)
        self.assertNotIn('Traceback', self.run_requested())
        self.assertEqual(self.ended()[-1], ('completed', None))
        self.assertEqual(observation.verdict(self.decision), 'renewed')
        self.assertEqual(self.envelope()['binding']['installations'][0]['version'], '1.0.16')
        self.assertEqual(self.request(200000), 0)

    def test_a_missing_model_directory_waits_and_recovers_by_itself(self):
        self.select()
        away = self.home / 'away'
        self.model.rename(away)
        self.waits(selector_paths.MODEL)
        away.rename(self.model)
        self.recovers()

    def test_a_missing_model_file_counts_as_a_missing_model(self):
        self.select()
        part = self.model / adapter.MODEL_FILES[0]
        data = part.read_bytes()
        part.unlink()
        self.waits(selector_paths.MODEL)
        self.write(part, {})
        self.assertEqual(part.read_bytes(), data)
        self.recovers()

    def test_a_missing_interpreter_waits_and_recovers_by_itself(self):
        self.select()
        away = self.home / 'python-away'
        self.runtime.rename(away)
        refused = selector_heal.HealRefused('learning_runtime_not_installed')
        with mock.patch.object(selector_heal, 'official_runtime', side_effect=refused):
            self.waits(selector_paths.PYTHON)
        away.rename(self.runtime)
        self.recovers()

    def test_a_settled_install_that_loses_its_model_runs_once_and_waits(self):
        self.select()
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.run_requested()
        self.assertEqual(observation.verdict(self.decision), 'renewed')
        self.assertEqual(self.request(5000), 0)
        shutil.rmtree(self.model)
        self.assertEqual(observation.verdict(self.decision), observation.PATHS_CHANGED)
        self.assertEqual(self.request(6000), 1)
        self.assertNotIn('Traceback', self.run_requested())
        self.assertEqual(self.ended()[-1], ('deferred', selector_paths.MODEL))
        self.assertEqual(observation.verdict(self.decision), selector_paths.MODEL)
        self.assertEqual(self.request(90000), 0)

    def test_the_old_versions_adapter_gone_after_an_upgrade_never_settles(self):
        self.select()
        accepted = json.loads((self.root / 'live-selector.json').read_text())['trainerArgv'][1]
        shutil.rmtree(Path(accepted).parents[3])  # A host deletes the old version's whole directory.
        gone = FileNotFoundError(2, 'missing')
        self.assertIsNone(selector_paths.classify(self.decision, gone))
        self.assertEqual(self.request(1000, origin='global'), 1)
        with mock.patch.object(default_enrollment, 'prepare', side_effect=gone):
            self.run_requested()
        self.assertEqual(self.ended()[-1], ('failed', 'maintenance_failed'))
        row = ledger_read_json(self.install / maintenance.REQUEST_FILE)
        self.assertEqual(row['failures'], 1)
        self.assertIsNone(observation.verdict(self.decision))
        self.assertEqual(self.request(row['retryAfterNs'] // SECOND + 1, origin='global'), 1)
        self.run_requested()
        self.assertEqual(self.ended()[-1], ('completed', None))
        self.assertEqual(observation.verdict(self.decision), 'renewed')

    def test_learning_off_restores_a_stopped_renewal_without_the_model(self):
        from memvane.learning import default_renewal as renewal
        self.select()
        restore, count = renewal._restore_bytes, [0]

        def publish(*args, **kwargs):
            restore(*args, **kwargs)
            count[0] += 1
            if count[0] == 2:
                raise InterruptedError('synthetic write interruption')
        with mock.patch.object(renewal, '_restore_bytes', side_effect=publish):
            with self.assertRaises(InterruptedError):
                self.renew()
        intent = self.root / learning_profile.RENEWAL
        self.assertTrue(intent.is_file())
        shutil.rmtree(self.model)
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.run_requested()
        self.assertEqual(observation.verdict(self.decision), selector_paths.MODEL)
        self.write(self.settings, {'name': 'fixture', 'contextLearning': {'capture': False}})
        self.assertEqual(self.request(100000), 1)
        self.run_requested()
        self.assertFalse(intent.exists())
        self.assertEqual(self.snapshot_targets(), self.original)
        self.assertEqual(self.request(200000), 0)
        self.write(self.settings, {'name': 'fixture'})
        row = ledger_read_json(self.install / maintenance.REQUEST_FILE)
        self.assertEqual(self.request(max(row['retryAfterNs'], row['requestedNs']) // SECOND + 700), 1)
        self.run_requested()
        self.assertEqual(observation.verdict(self.decision), selector_paths.MODEL)

    def test_a_deferral_is_never_a_missing_path(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        shutil.rmtree(self.model)
        for error in (ResourceDeferred('memory'), selector_heal.HealDeferred('learning_prepare_busy')):
            self.assertIsNone(selector_paths.classify(self.decision, error))

    def test_a_changed_namespace_keeps_its_reason_without_the_model(self):
        shutil.rmtree(self.model)
        for reason in ('default_learning_namespace_changed', 'renewal_policy_changed'):
            self.assertIsNone(selector_paths.classify(self.decision, ValueError(reason)))
        self.assertEqual(selector_paths.classify(self.decision, ValueError('renewal_runtime_changed')),
                         selector_paths.MODEL)

    def test_another_failure_keeps_its_traceback_and_backoff(self):
        self.select()
        self.assertEqual(self.request(1000, origin='global'), 1)
        with mock.patch.object(default_enrollment, 'prepare', side_effect=ValueError('private detail')):
            self.assertIn('Traceback', self.run_requested())
        self.assertEqual(self.ended()[-1], ('failed', 'maintenance_failed'))
        settled = self.rows('learning.selector.request')[-1]
        self.assertEqual((settled['outcome'], settled['reason'], settled['failures']),
                         ('failed', 'maintenance_failed', 1))

    def test_a_staged_activation_backs_off_instead_of_settling(self):
        self.select()
        shutil.rmtree(self.model)
        with mock.patch.object(selector_paths, 'activation_pending', return_value=True):
            self.assertEqual(self.request(1000, origin='global'), 1)
            self.assertNotIn('Traceback', self.run_requested())
            row = ledger_read_json(self.install / maintenance.REQUEST_FILE)
            self.assertEqual(row['failures'], 1)
            self.assertGreater(row['retryAfterNs'], 0)
            self.assertEqual(observation.verdict(self.decision), observation.PATHS_CHANGED)

    def test_the_account_sweep_keeps_a_waiting_target_without_a_wake(self):
        from memvane.learning.context_learning import global_selector_sweep as sweep
        self.select()
        shutil.rmtree(self.model)
        self.waits(selector_paths.MODEL)
        with mock.patch.object(maintenance, '_selected_route', return_value=self.decision), \
                mock.patch.object(default_enrollment, 'bound', return_value=True), \
                mock.patch.object(maintenance, 'request') as requested:
            self.assertTrue(sweep._request(str(self.root), str(self.project)))
            requested.assert_not_called()

    def test_learning_off_neither_asks_nor_notices(self):
        self.select()
        shutil.rmtree(self.model)
        self.waits(selector_paths.MODEL)
        self.assertEqual(selector_paths.waiting(self.decision), selector_paths.MODEL)
        self.write(self.settings, {'name': 'fixture', 'contextLearning': {'capture': False}})
        self.assertIsNone(selector_paths.waiting(self.decision))
        self.assertFalse(selector_paths.due(self.decision))


class WaitingNotice(PathsFixture):
    def lines(self, host='claude'):
        return [line for line in teacher_state.session_notices_for(self.decision, host) if '선택 모델' in line]

    def test_one_line_per_host_and_week_while_the_path_is_gone(self):
        self.select()
        self.assertEqual(self.lines(), [])
        away = self.home / 'away'
        self.model.rename(away)
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.run_requested()
        now = teacher_state.now_ms()
        with mock.patch.object(default_enrollment, 'selected_namespace', return_value=self.root), \
                mock.patch.object(teacher_state, 'now_ms', return_value=now) as clock:
            self.assertEqual(self.lines('hermes'), [])
            first = self.lines()
            self.assertEqual(len(first), 1)
            self.assertIn('모델 폴더', first[0])
            self.assertIn('setup skill', first[0])
            self.assertEqual(self.lines(), [])
            self.assertEqual(len(self.lines('codex')), 1)
            clock.return_value = now + 6 * DAY_MS
            self.assertEqual(self.lines(), [])
            clock.return_value = now + 8 * DAY_MS
            self.assertEqual(self.lines(), first)
            clock.return_value = now + 30 * DAY_MS
            away.rename(self.model)
            self.assertEqual(self.lines(), [])

    def test_an_unwritten_stamp_shows_no_line_and_a_fault_keeps_the_teacher_lines(self):
        with mock.patch.object(teacher_state, 'write_state', return_value=False):
            self.assertEqual(teacher_state.selector_notice(self.root, 'claude', selector_paths.MODEL), [])
        self.assertEqual(teacher_state.selector_notice(self.root, 'claude', 'maintenance_failed'), [])
        with mock.patch.object(teacher_state, 'session_notices', return_value=['teacher']), \
                mock.patch.object(selector_paths, 'waiting', side_effect=OSError('broken')):
            self.assertEqual(teacher_state.session_notices_for(self.decision, 'claude'), ['teacher'])

    def test_every_reason_has_its_words(self):
        self.assertEqual(set(teacher_state.SELECTOR_PATHS), selector_paths.REASONS)


class MovedModel(PathsFixture):
    def move(self, *, changed=False):
        moved = self.home / 'moved-model'
        self.model.rename(moved)
        if changed:
            self.write(moved / adapter.MODEL_FILES[0], {'other': 'weights'})
        return moved

    def rebound(self, moved, version):
        before = {name: json.loads(value) for name, value in self.original.items()}
        grant, profile = self.envelope(), self.envelope(learning_profile.NAME)
        was = before[project_scope.NAME]['proposal']
        self.assertEqual((grant['binding']['modelDir'], grant['binding']['modelIdentitySha256']),
                         (str(moved), was['binding']['modelIdentitySha256']))
        self.assertEqual(grant['binding']['installations'][0]['version'], version)
        self.assertEqual({key: value for key, value in grant.items() if key != 'binding'},
                         {key: value for key, value in was.items() if key != 'binding'})
        for name in ('shared-policy.json', 'live-selector.json'):
            self.assertEqual(json.loads((self.root / name).read_text())['trainerArgv'][2], str(moved))
        self.assertEqual(profile['trainerArgv'][2], str(moved))
        # The setup record is evidence of the first approval and is not rewritten.
        self.assertEqual((self.root / setup.NAME).read_bytes(), self.original[setup.NAME])
        policy = json.loads((self.root / 'shared-policy.json').read_text())
        self.assertEqual(default_enrollment.profile_kind(self.root, self.project, policy), 'default-local')
        learning_profile.require(self.root, {**policy, '_runtime_authorization_v2': True}, 'local_train')

    def test_a_version_renewal_rebinds_a_moved_model(self):
        self.select()
        moved = self.move()
        self.runtime_is(moved)
        self.renew()
        self.rebound(moved, '1.0.16')
        settled = self.snapshot_targets()
        self.renew()
        self.assertEqual(self.snapshot_targets(), settled)

    def test_the_same_version_rebinds_a_moved_model(self):
        moved = self.move()
        self.runtime_is(moved)
        self.renew()
        self.rebound(moved, '1.0.15')
        settled = self.snapshot_targets()
        self.renew()
        self.assertEqual(self.snapshot_targets(), settled)

    def test_an_interrupted_rebind_finishes_at_every_write(self):
        from memvane.learning import default_renewal as renewal
        restore = renewal._restore_bytes
        moved = self.move()
        self.runtime_is(moved)
        for boundary in range(1, 6):
            with self.subTest(boundary=boundary):
                for name, value in self.original.items():
                    (self.root / name).write_bytes(value)
                count = [0]
                def publish(*args, **kwargs):
                    restore(*args, **kwargs)
                    count[0] += 1
                    if count[0] == boundary:
                        raise InterruptedError('synthetic write interruption')
                with mock.patch.object(renewal, '_restore_bytes', side_effect=publish):
                    with self.assertRaises(InterruptedError):
                        self.renew()
                self.assertTrue((self.root / learning_profile.RENEWAL).is_file())
                self.renew()
                self.assertFalse((self.root / learning_profile.RENEWAL).exists())
                self.rebound(moved, '1.0.15')

    def stopped_rebind(self, boundary):
        """A settled install whose requested rebind stopped after write ``boundary``; the moved directory."""
        from memvane.learning import default_renewal as renewal
        restore, count = renewal._restore_bytes, [0]
        self.select()
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.run_requested()
        self.assertEqual(observation.verdict(self.decision), 'renewed')
        before = self.snapshot_targets()
        moved = self.move()
        self.activate(moved)
        self.assertEqual(self.request(5000), 1)

        def publish(*args, **kwargs):
            restore(*args, **kwargs)
            count[0] += 1
            if count[0] == boundary:
                raise InterruptedError('synthetic write interruption')
        with mock.patch.object(renewal, '_restore_bytes', side_effect=publish):
            self.run_requested()
        self.assertTrue((self.root / learning_profile.RENEWAL).is_file())
        return moved, before

    def next_request(self):
        row = ledger_read_json(self.install / maintenance.REQUEST_FILE)
        return self.request(max(row['retryAfterNs'], row['requestedNs']) // SECOND + 700)

    def test_a_request_finishes_a_rebind_stopped_after_its_second_write(self):
        self.finishes(2)

    def test_a_request_finishes_a_rebind_stopped_after_its_last_write(self):
        self.finishes(5)

    def finishes(self, boundary):
        moved, _before = self.stopped_rebind(boundary)
        self.assertEqual(self.next_request(), 1)
        self.run_requested()
        self.assertEqual(self.ended()[-1], ('completed', None))
        self.assertFalse((self.root / learning_profile.RENEWAL).exists())
        self.rebound(moved, '1.0.16')
        self.assertEqual(self.next_request(), 0)

    def test_a_heal_put_off_after_the_rebind_stays_owed(self):
        self.select()
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.run_requested()
        moved = self.move()
        self.activate(moved)
        self.assertEqual(self.request(5000), 1)
        deferred = selector_heal.HealDeferred('learning_prepare_memory_pressure')
        with mock.patch.object(selector_heal, 'heal', side_effect=deferred):
            self.run_requested()
        self.rebound(moved, '1.0.16')
        self.assertNotEqual(self.ended()[-1][0], 'completed')
        row = ledger_read_json(self.install / maintenance.REQUEST_FILE)
        self.assertTrue(maintenance._pending_request(row, self.decision))
        self.assertEqual(self.next_request(), 1)
        self.run_requested()
        self.assertEqual(self.ended()[-1], ('completed', None))
        self.assertEqual(observation.verdict(self.decision), 'renewed')
        self.assertEqual(self.next_request(), 0)

    def test_a_same_version_rebind_without_a_recorded_settlement_stays_owed(self):
        moved = self.move()
        self.activate(moved)
        with mock.patch('memvane.kernel.memvane_version.plugin_version', return_value='1.0.15'), \
                mock.patch('memvane.journal.api.inspect_journal', return_value={
                    'state': 'selected', 'installId': 'fixture', 'maxPluginVersion': '1.0.15'}):
            self.assertEqual(self.request(1000), 1)
            with mock.patch.object(selector_heal, 'heal', side_effect=selector_heal.HealDeferred('learning_prepare_busy')):
                self.run_requested()
            self.rebound(moved, '1.0.15')
            self.assertEqual(self.next_request(), 1)
            self.run_requested()
            self.assertEqual(observation.verdict(self.decision), 'renewed')
            self.assertEqual(self.next_request(), 0)

    def test_settled_paths_read_the_settings_once(self):
        from memvane.settings import api as settings
        self.select()
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.run_requested()
        with mock.patch.object(settings, 'find_project_config', wraps=settings.find_project_config) as read:
            self.assertEqual(observation.verdict(self.decision), 'renewed')
        self.assertEqual(read.call_count, 1)

    def test_learning_off_restores_a_stopped_rebind(self):
        _moved, before = self.stopped_rebind(2)
        self.write(self.settings, {'name': 'fixture', 'contextLearning': {'capture': False}})
        self.assertEqual(self.next_request(), 1)
        self.run_requested()
        self.assertFalse((self.root / learning_profile.RENEWAL).exists())
        self.assertEqual(self.snapshot_targets(), before)
        self.assertEqual(self.next_request(), 0)

    def test_another_profile_never_waits_for_the_default_namespaces_model(self):
        self.select()
        explicit, model = selector_heal.namespace(self.project), self.home / 'another-model'
        shutil.copytree(self.model, model)
        self.runtime_is(model)
        default_enrollment._prepare_namespace(explicit, str(self.runtime), str(model))
        self.write(self.settings, {
            'name': 'fixture', 'contextLearning': {'capture': True, 'autoCycle': True},
            'sharedLearning': {'enabled': True, 'root': str(explicit), 'autoApply': True,
                               'profile': learning_profile.SCHEMA}})
        now = int(time.time() * 1000)
        plan = setup.prepare(self.project, explicit, expires_at_unix_ms=now + 10 ** 7, not_before_unix_ms=now - 1000)
        setup.activate(plan, accepted_sha256=setup.proposal_sha256(plan))
        shutil.rmtree(self.model)
        self.assertIsNone(selector_paths.missing(self.decision))
        self.assertEqual(self.request(1000), 1)
        self.run_requested()
        self.assertNotIn(observation.verdict(self.decision), selector_paths.REASONS)
        self.assertEqual(self.ended()[-1], ('completed', None))
        shutil.rmtree(model)
        self.assertEqual(selector_paths.missing(self.decision), selector_paths.MODEL)

    def test_other_model_files_are_refused_at_either_version(self):
        moved = self.move(changed=True)
        self.runtime_is(moved)
        for version in ('1.0.15', '1.0.16'):
            with self.subTest(version=version):
                if version == '1.0.16':
                    self.select()
                with self.assertRaisesRegex(ValueError, 'renewal_runtime_changed'):
                    self.renew()
                self.assertEqual(self.snapshot_targets(), self.original)
                self.assertFalse((self.root / learning_profile.RENEWAL).exists())

    def test_a_waiting_install_resumes_when_the_runtime_names_the_moved_model(self):
        self.select()
        moved = self.move()
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.run_requested()
        self.assertEqual(observation.verdict(self.decision), selector_paths.MODEL)
        self.activate(moved)
        self.assertEqual(observation.verdict(self.decision), observation.PATHS_CHANGED)
        self.assertEqual(self.request(100000), 1)
        self.run_requested()
        self.assertEqual(self.ended()[-1], ('completed', None))
        self.rebound(moved, '1.0.16')
        self.assertEqual(self.request(200000), 0)

    def test_a_runtime_with_other_files_leaves_the_install_waiting(self):
        self.select()
        moved = self.move(changed=True)
        self.activate(moved)
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.assertNotIn('Traceback', self.run_requested())
        self.assertEqual(observation.verdict(self.decision), selector_paths.MODEL)
        self.assertEqual(self.request(100000), 0)
        self.assertEqual(self.snapshot_targets(), self.original)

    def test_the_old_directory_still_there_also_rebinds_once(self):
        self.select()
        self.assertEqual(self.request(1000, origin='global'), 1)
        self.run_requested()
        copy = self.home / 'copied-model'
        shutil.copytree(self.model, copy)
        self.activate(copy)
        self.assertEqual(self.request(100000), 1)
        self.run_requested()
        self.rebound(copy, '1.0.16')
        self.assertEqual(self.request(200000), 0)
