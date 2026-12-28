"""First-load admission uses the measured footprint, not the RSS ceiling."""
from memvane.runtime import api as runtime_api
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from memvane.learning.context_learning import inference_service, resident, selector_heal


def probe(available):
    return lambda policy, detailed=True: {
        'ready': True, 'available_mib': available, 'load_per_cpu': .2,
        'memory_pressure': {'system_free_percent': 34, 'level': 'warning'}}


class AdmissionTests(unittest.TestCase):
    def test_first_load_is_not_held_to_the_rss_ceiling(self):
        # 24 GiB host with ~3 GiB available: the old max(2048, maxRssMib=4096)
        # floor deferred every release's preparation.
        limits, _ = resident._admission(4096, already_running=False, probe=probe(3000))
        self.assertIsNotNone(limits, 'first load deferred below the 4096 RSS ceiling')
        self.assertEqual(resident.estimated_peak_mib(None) + resident.LOAD_RESERVE_MIB, 2304)

    def test_a_recorded_heavy_footprint_still_defers(self):
        limits, _ = resident._admission(4096, already_running=False, probe=probe(3000),
                                        peak_mib=2000)   # 1.5x = 3000 + 768 reserve
        self.assertIsNone(limits)
        limits, _ = resident._admission(4096, already_running=False, probe=probe(3800),
                                        peak_mib=2000)
        self.assertIsNotNone(limits)

    def test_estimate_has_a_floor_and_a_default(self):
        self.assertEqual(resident.estimated_peak_mib(100), resident.MIN_PEAK_MIB)
        self.assertEqual(resident.estimated_peak_mib(None), resident.DEFAULT_PEAK_MIB)
        self.assertEqual(resident.estimated_peak_mib(float('nan')), resident.DEFAULT_PEAK_MIB)
        self.assertEqual(resident.estimated_peak_mib(1000), 1500)
        limits, _ = resident._admission(4096, already_running=False, probe=probe(1500),
                                        peak_mib=10)    # floor 1024 + 768 > 1500
        self.assertIsNone(limits)


class FootprintRecordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name).resolve(); self.state.chmod(0o700)

    def test_record_is_bound_to_model_and_view(self):
        self.assertIsNone(resident.load_footprint(self.state, '/m', 'v'))
        resident.record_footprint(self.state, '/m', 'v', 373.2)
        self.assertEqual(resident.load_footprint(self.state, '/m', 'v'), 374)
        self.assertIsNone(resident.load_footprint(self.state, '/other', 'v'))
        self.assertIsNone(resident.load_footprint(self.state, '/m', 'other-view'))
        resident.record_footprint(self.state, '/m', 'v', 0)   # never records a non-measurement
        self.assertEqual(resident.load_footprint(self.state, '/m', 'v'), 374)

    def test_heal_pressure_and_the_service_job_use_the_record(self):
        seen = []
        def admission(max_rss, *, already_running, peak_mib=None, probe=None):
            seen.append(peak_mib); return None, {}
        (self.state / 'active-checkpoint.json').write_text(json.dumps({'schema_version': 1}))
        (self.state / 'active-checkpoint.json').chmod(0o600)
        resident.record_footprint(self.state, '/m', 'checkpoint-config-v1', 600)
        with patch.object(resident, '_admission', side_effect=admission):
            self.assertEqual(selector_heal.pressure({'maxRssMib': 4096, 'trainerArgv': ['p', 'a', '/m']},
                                                    self.state), 'learning_prepare_memory_pressure')
        engine = inference_service.GenerationEngine(load=lambda job: 'm', forward=lambda *a, **k: {},
                                                    admission=admission, rss=lambda: 100)
        job = {'family': ('r', 'b', 'v'), 'generation': ('r', 'b', 'v', 'h'), 'namespace': 'n',
               'policy': {'maxRssMib': 4096}, 'request': {}, 'deadline': time.monotonic() + 5,
               'peak_mib': 600}
        with self.assertRaisesRegex(inference_service.ServiceFailure, 'resource_deferred'):
            engine.run(job, cancelled=lambda: False, revalidate=lambda: job)
        self.assertEqual(seen, [600, 600])



class TrainerFootprintTests(unittest.TestCase):
    """Training admission: the measured trainer peak, not the 4,096 MiB RSS ceiling."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.root.chmod(0o700)
        self.policy = {'trainerArgv': [sys.executable, '/fixture/adapter.py', '/fixture/model'],
                       'maxRssMib': 4096, 'minAvailableMib': 1024, 'maxLoadPerCpu': .8}

    def test_a_measured_peak_admits_on_its_envelope_under_the_ceiling(self):
        from memvane.learning.context_learning import trainer_footprint as footprint
        from memvane.runtime.api import admission_policy
        self.assertIs(footprint.admission_view(self.root, self.policy), self.policy)  # nothing measured yet
        # About 1.9 GB measured over a real training run (1,945 MiB).
        footprint.record(self.root, self.policy, {'observed_peak_rss_kib': 1945 * 1024, 'resource_samples': 40})
        view = footprint.admission_view(self.root, self.policy)
        self.assertEqual(view['maxRssMib'], 2918)  # max(ceil(1.5 * 1945), 1945 + 512)
        self.assertEqual(admission_policy(view)['maxRssMib'] + view['minAvailableMib'], 3942)
        self.assertEqual(self.policy['maxRssMib'], 4096)  # the running trainer's ceiling is unchanged
        # A smaller later run never lowers it; a larger one raises it; the ceiling caps it.
        footprint.record(self.root, self.policy, {'observed_peak_rss_kib': 1000 * 1024, 'resource_samples': 40})
        self.assertEqual(footprint.admission_view(self.root, self.policy)['maxRssMib'], 2918)
        footprint.record(self.root, self.policy, {'observed_peak_rss_kib': 3000 * 1024, 'resource_samples': 40})
        self.assertEqual(footprint.admission_view(self.root, self.policy)['maxRssMib'], 4096)

    def test_global_first_training_keeps_default_without_valid_memory_evidence(self):
        from memvane.learning.context_learning import global_selector as selector
        from memvane.learning.context_learning import trainer_footprint as footprint
        from memvane.runtime import api as runtime
        from memvane.kernel.resource_deferred import ResourceDeferred
        for resources in ({'recovered_completion': True}, {'observed_peak_rss_kib': None},
                          {'observed_peak_rss_kib': 1945 * 1024, 'resource_samples': 1},
                          {'observed_peak_rss_kib': -1, 'resource_samples': 40}):
            footprint.record(self.root, self.policy, resources)
        self.assertFalse((self.root / footprint.NAME).exists())
        # Another trainer command, an explicit memory profile, an unreadable record.
        footprint.record(self.root, self.policy, {'observed_peak_rss_kib': 1945 * 1024, 'resource_samples': 40})
        other = {**self.policy, 'trainerArgv': [sys.executable, '/fixture/adapter.py', '/other/model']}
        self.assertIs(footprint.admission_view(self.root, other), other)
        adaptive = {**self.policy, 'adaptiveMemory': {'fixedMib': 1}}
        self.assertIs(footprint.admission_view(self.root, adaptive), adaptive)
        path = self.root / footprint.NAME
        path.write_bytes(path.read_bytes()[:3])
        self.assertIs(footprint.admission_view(self.root, self.policy), self.policy)
        self.assertEqual(footprint.envelope(100), footprint.MIN_ENVELOPE_MIB)
        now = 1000.
        owner = runtime.coordinator(self.root, clock=lambda: now, wall=lambda: 1796000000.+now)
        for now in (1000., 1008.):
            policy = footprint.admission_view(self.root, self.policy)
            report = self.observation(now, 3788)
            ready, diagnosis = selector._check_idle_and_resources(policy, owner, lambda _: report)
            self.assertEqual((ready, diagnosis['available_mib'], diagnosis['reason']), (False, 3788, 'memory_reserve'))
            with self.assertRaises(ResourceDeferred) as refused:
                with owner.training(policy, report):
                    self.fail('unmeasured trainer started')
            memory = refused.exception.report['memory_admission']
            self.assertEqual((memory, memory['reserve_mib'] + memory['required_additional_mib']),
                             (diagnosis['memory_admission'], 5120))

    @staticmethod
    def observation(now, available):
        return {'ready': True, 'load_per_cpu': .2, 'observed_at_mono': now, 'available_mib': available,
                'total_mib': 16384, 'query_status': {'memory_pressure': 'ok'},
                'memory_pressure': {'level': 'normal', 'system_free_percent': 60}}

    def reviewed_fixture(self):
        from memvane.learning.context_learning import adapter, runtime_setup, trainer_footprint as footprint
        from memvane.learning.context_learning.local_cycle import _hash_bytes
        editor = self.root/'adapter.py'
        editor.write_bytes(b'isolated training proof\n')
        model = self.root/'model'
        for member in adapter.MODEL_FILES:
            target = model/member
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(member)
        policy = {**self.policy, 'trainerArgv': [sys.executable, str(editor), str(model)],
                  'modelInputView': adapter.EDIT_INPUT_VIEW}
        digest = adapter.model_identity(model)
        seed = footprint.ColdMeasurement('2026-01-01', digest, _hash_bytes(editor), 'a'*64,
                                         adapter.EDIT_INPUT_VIEW, 'cpu', 128, 3, 1600)
        anchor = self.enter_patch(footprint, 'REVIEWED_COLD_MEASUREMENTS', (seed,))
        probe = {'status': 'metadata_compatible', 'runtime_identity_sha256': 'a'*64, 'mps_available': False}
        return policy, seed, self.enter_patch(runtime_setup, 'probe_runtime', return_value=probe), anchor

    def enter_patch(self, target, name, *args, **kwargs):
        active = patch.object(target, name, *args, **kwargs)
        value = active.start()
        self.addCleanup(active.stop)
        return value

    def test_global_and_matching_project_use_reviewed_first_training_estimate(self):
        from dataclasses import replace
        from memvane.learning.context_learning import trainer_footprint as footprint
        policy, seed, probe, _ = self.reviewed_fixture()
        for name in ('global', 'project'):
            owner = self.root/name
            owner.mkdir(mode=0o700)
            self.assertEqual(footprint.admission_view(owner, policy, bounded_training=True),
                {**policy, 'maxRssMib': 2400, '_trainingEstimate': {'estimateSource':
                 f'2026-01-01 model={seed.model_sha256} groups_per_process=128 processes=3',
                 'rawPeakMib': 1600, 'envelopeClipped': False}})
        self.assertEqual(probe.call_count, 2)
        self.assertIs(footprint.admission_view(self.root, policy), policy)
        for mismatch in ({'group_limit': 127}, {'model_sha256': 'b'*64}, {'device': 'mps'},
                         {'adapter_sha256': 'b'*64}, {'runtime_sha256': 'b'*64}, {'view': 'other'}):
            with self.subTest(mismatch=mismatch), patch.object(footprint, 'REVIEWED_COLD_MEASUREMENTS',
                    (replace(seed, **mismatch),)):
                self.assertIs(footprint.admission_view(self.root, policy, bounded_training=True), policy)

    def test_reviewed_mps_measurement_sets_bounded_training_start_budget(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.learning.context_learning import adapter, local_cycle, runtime_setup
        from memvane.learning.context_learning import trainer_footprint as footprint
        from memvane.runtime import api as runtime

        seed, = footprint.REVIEWED_COLD_MEASUREMENTS
        argv = [sys.executable, '/fixture/adapter.py', '/fixture/laya-model']
        policy = {**self.policy, 'trainerArgv': argv, 'modelInputView': adapter.EDIT_INPUT_VIEW}
        probe = {'status': 'metadata_compatible', 'runtime_identity_sha256': seed.runtime_sha256,
                 'mps_available': True}
        self.enter_patch(adapter, 'model_identity',
                         return_value='0439a40c0310eba3fae5536f42efddd222880faf640e63aabcd0200cdddea32c')
        self.enter_patch(local_cycle, '_hash_bytes', return_value=seed.adapter_sha256)
        self.enter_patch(runtime_setup, 'probe_runtime', return_value=probe)
        view = footprint.admission_view(self.root, policy, bounded_training=True)
        self.assertEqual(view['_trainingEstimate'], {
            'estimateSource': '2026-12-14 model=0439a40c0310eba3fae5536f42efddd222880faf640e63aabcd0200cdddea32c '
                              'groups_per_process=128 processes=2',
            'rawPeakMib': 2050, 'envelopeClipped': False,
        })
        self.assertEqual((view['maxRssMib'], view['minAvailableMib'], policy['maxRssMib']), (3075, 1024, 4096))
        owner = runtime.coordinator(self.root, clock=lambda: 1000.)
        with self.assertRaises(ResourceDeferred) as refused:
            with owner.training(view, self.observation(1000., 4098)):
                self.fail('trainer started below the measured budget')
        self.assertEqual(refused.exception.report['reason'], 'memory_reserve')
        with owner.training(view, self.observation(1000., 4099)) as (_, report):
            self.assertTrue(report['ready'])
        self.assertIs(footprint.admission_view(self.root, policy, bounded_training=False), policy)

        footprint.record(self.root, policy, {'observed_peak_rss_kib': 2220*1024, 'resource_samples': 2})
        updated = footprint.admission_view(self.root, policy, bounded_training=True)
        self.assertEqual((updated['maxRssMib'], updated['_trainingEstimate']['estimateSource']),
                         (3330, 'installation_peak_rss'))

    def test_malformed_trainer_argv_keeps_the_default_budget(self):
        from memvane.learning.context_learning import adapter
        from memvane.learning.context_learning import trainer_footprint as footprint
        for argv in ([sys.executable, 7, None], [sys.executable, '/fixture/adapter.py'], [None, {}, []]):
            policy = {**self.policy, 'trainerArgv': argv, 'modelInputView': adapter.EDIT_INPUT_VIEW}
            self.assertIs(footprint.admission_view(self.root, policy, bounded_training=True), policy)

    def test_cold_measurement_alone_refuses_a_trainer_argv_that_is_not_a_list(self):
        from memvane.learning.context_learning import adapter
        from memvane.learning.context_learning import trainer_footprint as footprint
        for argv in (None, 123, 'python3 adapter model', (sys.executable, 'a', 'b')):
            with self.subTest(argv=argv):
                policy = {**self.policy, 'trainerArgv': argv, 'modelInputView': adapter.EDIT_INPUT_VIEW}
                self.assertIsNone(footprint._cold_measurement(policy))

    def _over_cap(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        return ResourceDeferred('trainer_memory_budget', {
            'cleanup_confirmed': True, 'observed_peak_rss_kib': (self.policy['maxRssMib'] + 1) * 1024})

    def test_check_limit_alone_refuses_only_the_fenced_shape(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.learning.context_learning import trainer_footprint as footprint
        self.assertIs(footprint.record_limit(self.root, self.policy, 'fenced-shape', self._over_cap()), True)
        with self.assertRaises(ResourceDeferred) as refused:
            footprint.check_limit(self.root, self.policy, 'fenced-shape')
        self.assertEqual((str(refused.exception), refused.exception.report['rawPeakMib']),
                         (footprint.OVER_CAP, self.policy['maxRssMib'] + 1))
        footprint.check_limit(self.root, self.policy, 'other-shape')

    def test_record_limit_keeps_an_unreadable_fence_file_as_it_is(self):
        from memvane.learning.context_learning import trainer_footprint as footprint
        self.assertIs(footprint.record_limit(self.root, self.policy, 'fenced-shape', self._over_cap()), True)
        path = self.root / footprint.LIMIT_NAME
        stored = path.read_bytes()
        path.chmod(0o000)
        try:
            self.assertIs(footprint.record_limit(self.root, self.policy, 'next-shape', self._over_cap()), True)
        finally:
            path.chmod(0o600)
        self.assertEqual(path.read_bytes(), stored)
        footprint.check_limit(self.root, self.policy, 'next-shape')

    def test_global_admission_uses_only_reviewed_cold_memory_envelope(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.learning.context_learning import trainer_footprint as footprint
        from memvane.runtime import api as runtime
        policy, seed, probe, _ = self.reviewed_fixture()
        profile = {'device': 'mps', 'fixedMib': 1500, 'perPairMib': 100, 'estimateSource': 'reviewed-profile',
                   'modelIdentitySha256': seed.model_sha256, 'systemReserveMib': 1024, 'reserveSource': 'approved'}
        policy['adaptiveMemory'] = profile
        footprint.record(self.root, policy, {'observed_peak_rss_kib': 3000*1024, 'resource_samples': 2})
        stable = (self.root/footprint.NAME).read_bytes()
        view = footprint.admission_view(self.root, policy, bounded_training=True)
        self.assertIs(view, policy)
        forecast = {'support': 'supported', 'scope': 'host', 'memory_model': 'unified'}
        owner = runtime.coordinator(self.root, clock=lambda: 1000.)
        report = self.observation(1000., 2624)
        starts = []
        with self.assertRaises(ResourceDeferred) as rejected:
            with owner.training(view, {**report, 'platform': {**forecast, 'os': 'linux'}}):
                starts.append('wrong-device')
        self.assertEqual(rejected.exception.report['reason'], 'memory_backend_unsupported')
        with owner.training(view, {**report, 'platform': {**forecast, 'os': 'darwin'}}):
            starts.append('reviewed-device')
        self.assertEqual(starts, ['reviewed-device'])
        self.assertEqual((policy['adaptiveMemory'], (self.root/footprint.NAME).read_bytes()), (profile, stable))
        probe.assert_not_called()

    def test_peak_above_initial_estimate_raises_next_admission_floor(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.learning.context_learning import trainer_footprint as footprint
        from memvane.runtime import api as runtime
        policy, _, _, _ = self.reviewed_fixture()
        footprint.record(self.root, policy, {'observed_peak_rss_kib': 1945*1024, 'resource_samples': 2})
        view = footprint.admission_view(self.root, policy, bounded_training=True)
        self.assertEqual((view['maxRssMib'], view['_trainingEstimate']['estimateSource']), (2918, 'installation_peak_rss'))
        path = self.root/footprint.NAME
        stored = path.read_bytes()
        footprint.record(self.root, policy, {'observed_peak_rss_kib': 1945*1024, 'resource_samples': 2})
        self.assertEqual(path.read_bytes(), stored)
        owner = runtime.coordinator(self.root, clock=lambda: 1000.)
        with self.assertRaises(ResourceDeferred):
            with owner.training(view, self.observation(1000., 3941)):
                self.fail('unexpected trainer start')
        with owner.training(view, self.observation(1000., 3942)) as (_, report):
            self.assertTrue(report['ready'])

    def test_estimated_margin_over_cap_still_allows_training_at_capped_budget(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.learning.context_learning import trainer_footprint as footprint
        from memvane.runtime import api as runtime
        owner = runtime.coordinator(self.root, clock=lambda: 1000.)
        for peak in (2731, 3000):
            with self.subTest(peak=peak):
                footprint.record(self.root, self.policy, {'observed_peak_rss_kib': peak*1024, 'resource_samples': 2})
                view = footprint.admission_view(self.root, self.policy)
                self.assertEqual((view['maxRssMib'], view['_trainingEstimate']['envelopeClipped']), (4096, True))
                with self.assertRaises(ResourceDeferred):
                    with owner.training(view, self.observation(1000., 5119)):
                        self.fail('unexpected trainer start')
                with owner.training(view, self.observation(1000., 5120)) as (_, report):
                    self.assertTrue(report['ready'])
                footprint.check_limit(self.root, self.policy, 'reviewed-shape')

    def test_uncoordinated_shared_and_cli_training_keep_the_conservative_floor(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.learning.context_learning import adapter, local_cycle, shared
        from memvane.runtime import api as runtime

        controller = runtime.coordinator(self.root, clock=lambda: 1000., wall=lambda: 1500001000.)
        reviewed = str(Path(adapter.__file__).resolve())
        argv = [sys.executable, reviewed, str(self.root/'model')]
        with patch.object(adapter, 'model_identity', return_value='a'*64):
            legacy = local_cycle.VerifiedLayaTrainer(argv, max_rss_mib=4096, admission_peak_mib=2048)
        cli = local_cycle.LocalTrainer(argv, max_rss_mib=4096, admission_peak_mib=2048)
        observed = {'ready': True, 'load_per_cpu': .2, 'observed_at_mono': 1000., 'total_mib': 16384,
                    'query_status': {'memory_pressure': 'ok'},
                    'memory_pressure': {'level': 'normal', 'system_free_percent': 60}}
        for trainer in (legacy, cli):
            with self.subTest(trainer=type(trainer).__name__), patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': '0'}), \
                    patch.object(legacy, '_prepare'), patch.object(runtime, 'coordinator', return_value=controller), \
                    patch.object(runtime_api, 'resource_report', return_value={**observed, 'available_mib': 5119}) as probe, \
                    patch.object(trainer, '_call', return_value='trained') as execute:
                with self.assertRaises(ResourceDeferred) as rejected:
                    trainer.call('train', {}, self.root/'result.json', cwd=self.root)
                self.assertEqual(rejected.exception.report['reason'], 'memory_reserve')
                memory = rejected.exception.report['memory_admission']
                self.assertEqual(memory['reserve_mib']+memory['required_additional_mib'], 5120)
                execute.assert_not_called()
                probe.return_value = {**observed, 'available_mib': 5120}
                self.assertEqual(trainer.call('train', {}, self.root/'result.json', cwd=self.root), 'trained')
                self.assertEqual(execute.call_count, 1)


class IdleReleaseTests(unittest.TestCase):
    """A loaded selector model with no request for a while is released; the service stays."""

    def engine(self):
        loads = []
        engine = inference_service.GenerationEngine(
            load=lambda job: loads.append(job['generation']) or object(),
            forward=lambda *_a, **_k: {'schema_version': 1, 'predictions': []},
            admission=lambda *_a, **_k: ({'batch': 1}, {'available_mib': 8000}), rss=lambda: 100,
            end_reuse=lambda: None)
        # A fixed clock: ``(last + IDLE_RELEASE_SECONDS) - last`` on an uptime-sized monotonic
        # value can round one ULP below the limit and make the boundary host-dependent.
        engine.last_used = 1000.0
        return engine, loads

    def test_an_idle_model_is_released_and_the_next_request_loads_it_again(self):
        from memvane.learning.context_learning import idle_release
        engine, loads = self.engine()
        engine.active, engine.footprint_mib = (('generation',), object()), 512
        last = engine.last_used
        self.assertFalse(idle_release.release_idle(engine, now=last + idle_release.IDLE_RELEASE_SECONDS - 1))
        self.assertIsNotNone(engine.active)
        self.assertTrue(idle_release.release_idle(engine, now=last + idle_release.IDLE_RELEASE_SECONDS))
        self.assertEqual((engine.active, engine.footprint_mib, engine.cached_load), (None, None, None))
        self.assertFalse(idle_release.release_idle(engine, now=last + 2 * idle_release.IDLE_RELEASE_SECONDS))

    def test_a_prepared_generation_waiting_for_its_activation_is_kept(self):
        from memvane.learning.context_learning import idle_release
        engine, _loads = self.engine()
        engine.active = (('generation',), object())
        later = engine.last_used + idle_release.IDLE_RELEASE_SECONDS
        engine.pending = ('token', 'key', engine.active, 512, later + 60)
        self.assertFalse(idle_release.release_idle(engine, now=later))
        # Once its deadline passed nothing can activate it: both go.
        self.assertTrue(idle_release.release_idle(engine, now=later + 60))
        self.assertEqual((engine.active, engine.pending), (None, None))

    def test_a_request_counts_as_use(self):
        from memvane.learning.context_learning import idle_release
        engine, _loads = self.engine()
        engine.active = (('generation',), object())
        engine.last_used -= idle_release.IDLE_RELEASE_SECONDS
        with self.assertRaises(Exception):  # the double's request ends early; it was still a request
            engine.run({'deadline': 0}, cancelled=lambda: False, revalidate=lambda: None)
        self.assertFalse(idle_release.release_idle(engine))
        self.assertFalse(idle_release.release_idle(object()))  # an engine without the clock keeps its model

    def test_an_expired_pending_generation_on_a_cold_engine_is_released(self):
        from memvane.learning.context_learning import idle_release
        engine, _loads = self.engine()
        last = engine.last_used
        engine.pending = ('token', 'key', (('cand',), object()), 512, last + 60)
        self.assertFalse(idle_release.release_idle(engine, now=last + 59))
        self.assertIsNotNone(engine.pending)
        self.assertTrue(idle_release.release_idle(engine, now=last + 60))
        self.assertIsNone(engine.pending)
        self.assertFalse(idle_release.release_idle(engine, now=last + 61))


if __name__ == '__main__':
    unittest.main()
