"""Resident start retry follows the real public resource admission gate."""
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from memvane.kernel.errors import IndexContractError
from memvane.resident import embed_resident as owner
from memvane.resident import resident_service as service_module
from memvane.resident.tests.support import Fixture
from memvane.runtime import api as runtime_api


class InlineThread:
    def __init__(self, target, args=(), **_kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class AdmissionRecovery(Fixture):
    def test_resident_worker_proof_and_launch_wait_for_cold_cooldown(self):
        from memvane.resident.tests.support import manifest_for
        from memvane.resident.types import EMBED_POLICY
        for label, points in (('sparse', (301, 305, 306)), ('flap', (2, 5, 6))):
            with self.subTest(label=label):
                lane = self.home/label
                lane.mkdir(mode=0o700)
                now = 1000.
                coordinator = runtime_api.coordinator(lane, clock=lambda: now, wall=lambda: 1796000000.+now)
                def observe(load=.2):
                    return {'ready': True, 'observed_at_mono': now, 'load_per_cpu': load, 'total_mib': 16384,
                            'available_mib': 8192, 'query_status': {'memory_pressure': 'ok'},
                            'memory_pressure': {'level': 'normal', 'system_free_percent': 70}}
                if label == 'flap':
                    self.assertTrue(coordinator.index_check(EMBED_POLICY, observe(), mode='cold')['ready'])
                    now += 1
                self.assertFalse(coordinator.index_check(EMBED_POLICY, observe(2.), mode='cold')['ready'])
                manifest = manifest_for(lane/'embed.sock')
                project = str(lane/'project')
                decision = {'projectRoot': project}
                proof = {'providerManifest': manifest}
                attest = Mock()
                start = Mock(return_value=SimpleNamespace(process=SimpleNamespace(poll=lambda: None)))
                service = service_module.Service(self.root, bundle={'version': '1.0.0'},
                    prove=lambda _: (decision, proof, 'selected'), attest=attest, start_worker=start,
                    admit=lambda: coordinator.index_check(EMBED_POLICY, observe(), mode='cold')['ready'])
                worker = service_module.Worker(label, str(lane/'worker.sock'))
                with patch.object(service_module.time, 'monotonic', lambda: now):
                    for moment in points:
                        now = 1000.+moment
                        worker.loading = True
                        service._load_attested(project, decision, proof, 'selected', manifest, worker, label)
                        expected = int(moment == points[-1])
                        self.assertEqual((attest.call_count, start.call_count), (expected, expected))
                        self.assertEqual((worker.state, worker.failures), ('ready' if expected else 'resource_deferred', 0))

    def test_recall_and_cold_launch_use_each_fresh_admission(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.recall import api as recall, selected_recall
        from memvane.resident.tests.support import manifest_for
        lane = self.home/'lane-fresh'
        lane.mkdir(mode=0o700)
        now = 1000.
        owner_coordinator = runtime_api.coordinator(lane, clock=lambda: now, wall=lambda: 1796000000.+now)
        loads = iter((.2, 2., .2, 2.))
        def report(*_args, **_kwargs):
            return {'ready': True, 'observed_at_mono': now, 'load_per_cpu': next(loads),
                    'total_mib': 16384, 'available_mib': 8192, 'query_status': {'memory_pressure': 'ok'},
                    'memory_pressure': {'level': 'normal', 'system_free_percent': 70}}
        trace = Mock()
        project = str(self.home/'fresh-project')
        proof = {'providerManifest': manifest_for(self.home/'embed.sock')}
        request = Mock()
        def start(_manifest, admit):
            if not admit():
                raise ResourceDeferred('provider_admission_deferred')
            return request()
        attest = Mock()
        service = service_module.Service(self.root, bundle={'version': '1.0.0'}, attest=attest, start_worker=start)
        worker = service_module.Worker('fresh', str(self.root/'worker.sock'))
        with ExitStack() as scope:
            scope.enter_context(patch('memvane.provider.api.fixture_port', return_value=None))
            scope.enter_context(patch.object(runtime_api, 'coordinator', return_value=owner_coordinator))
            scope.enter_context(patch.object(runtime_api, 'resource_report', side_effect=report))
            scope.enter_context(patch.object(service_module.time, 'monotonic', lambda: now))
            forward = scope.enter_context(patch.object(recall, 'approved_query_vector', return_value=nullcontext([1])))
            for expected in ([1], None):
                fallback = []
                vector = selected_recall._make_vector_source(scope, None, {}, object(), fallback, 'synthetic', 1100., trace)
                self.assertEqual((vector(), vector()), (expected, expected))
                self.assertEqual(fallback, [] if expected else ['resource_deferred'])
                now += 1
            worker.loading = True
            service._load_attested(project, {'projectRoot': project}, proof, 'selected', proof['providerManifest'],
                                   worker, 'fresh')
        forward.assert_called_once()
        attest.assert_called_once()
        request.assert_not_called()
        self.assertEqual((worker.state, worker.failures, worker.retry_at), ('resource_deferred', 0, now+5))

    def test_failed_start_then_pressure_recovers_through_real_admission_windows(self):
        for load in (0.2, 0.8):
            with self.subTest(load=load):
                project, manifest = self.project('p' + str(load))
                decision, proof, mode = self.prove(project)
                lane = self.home / ('lane' + str(load))
                lane.mkdir(mode=0o700)
                now, phase = [100.0], ['calm']
                controller = runtime_api.coordinator(lane, clock=lambda: now[0],
                                                     wall=lambda: 1000 + now[0])
                policy = {'maxLoadPerCpu': 1, 'minAvailableMib': 256,
                          'maxRssMib': 512, 'targetHeadroomFraction': 0.35}
                observations, starts, attests = [], [], []

                def admit():
                    report = {'ready': True, 'observed_at_mono': now[0],
                              'total_mib': 16384, 'available_mib': 8192,
                              'load_per_cpu': 2.0 if phase[0] == 'pressure' else load,
                              'swap_used_mib': 0, 'query_status': {'memory_pressure': 'ok'},
                              'memory_pressure': {'level': 'normal', 'system_free_percent': 80}}
                    result = controller.check(policy, report)
                    observations.append(result['reason'])
                    return result['ready']

                def start(_manifest, _admit):
                    starts.append(now[0])
                    if len(starts) == 1:
                        raise IndexContractError('synthetic_start_failure')
                    return SimpleNamespace(process=SimpleNamespace(poll=lambda: None), stop=lambda: None)

                service = service_module.Service(self.root, bundle={'version': '1.0.0'},
                    prove=self.prove, attest=lambda *_args: attests.append(now[0]),
                    start_worker=start, admit=admit)
                key = service_module._worker_key(manifest)
                with patch.object(service_module.time, 'monotonic', lambda: now[0]), \
                     patch.object(owner.time, 'time', lambda: 1000 + now[0]), \
                     patch.object(service_module.threading, 'Thread', InlineThread):
                    def tick():
                        service._load(project, decision, proof, mode, manifest, key, 'seal')
                    tick()
                    worker = service.workers[key]
                    self.assertEqual((len(starts), worker.failures, worker.state), (1, 1, 'failed'))
                    now[0], phase[0] = worker.retry_at, 'pressure'
                    tick()
                    rejected_at = now[0]
                    self.assertEqual((len(starts), worker.failures, worker.state),
                                     (1, 1, 'resource_deferred'))
                    phase[0] = 'calm'
                    for second in range(int(now[0]) + 1, int(now[0]) + 100):
                        now[0] = float(second)
                        tick()
                        if len(starts) == 2:
                            break
                if load <= .65:
                    self.assertEqual(starts[-1], rejected_at + 5)
                    self.assertEqual(observations, ['admitted', 'cpu_pressure', 'admitted'])
                else:
                    self.assertEqual(starts[-1], rejected_at + 60)
                    self.assertIn('resource_recovery_hysteresis', observations)
                self.assertEqual((len(starts), len(attests), worker.state, worker.failures),
                                 (2, 2, 'ready', 0))
