from unittest.mock import patch
from tests.support.case import FixtureCase
from memvane.runtime.resource_coordination import Coordinator, decision
from memvane.runtime.types import ResourceDeferred
from memvane.runtime import runtime_work as runtime


class Hardening(FixtureCase):
    def setUp(self):
        super().setUp()
        topology=patch("os.cpu_count",return_value=18);topology.start();self.addCleanup(topology.stop)
        self.root=self.tmp / "state";self.root.mkdir(mode=0o700)
        self.policy={"maxRssMib":512,"minAvailableMib":512,"maxLoadPerCpu":1}
        self.report={"ready":True,"total_mib":16000,"available_mib":12000,"load_per_cpu":.1,
            "query_status":{"memory_pressure":"ok"},"memory_pressure":{"level":"normal","system_free_percent":70},
            "observed_at_mono":10.}

    def test_missing_old_future_and_nonfinite_observations_defer(self):
        for value in (None, 90., 110., float('nan')):
            with self.subTest(value=value):
                self.assertFalse(decision(self.policy, {**self.report, 'observed_at_mono': value},
                                          now=100.)['ready'])

    def test_malformed_pressure_metadata_is_unknown_not_healthy(self):
        for fields in ({'query_status': None}, {'query_status': {}}, {'memory_pressure': {}},
                       {'memory_pressure': {'level': 'normal', 'system_free_percent': float('nan')}}):
            with self.subTest(fields=fields):
                self.assertFalse(decision(self.policy, {**self.report, **fields}, now=10.)['ready'])

    def test_pressure_recovery_needs_five_seconds_after_shared_veto_across_instances(self):
        clock=[10.]
        def controller():return Coordinator(self.root,clock=lambda:clock[0],wall=lambda:100+clock[0])
        def report(**kw):return {**self.report,'observed_at_mono':clock[0],**kw}
        pressure={'level':'warning','system_free_percent':5}
        with self.assertRaises(ResourceDeferred) as denied:
            with controller().step(self.policy,report(memory_pressure=pressure)):self.fail('pressure admitted')
        self.assertEqual(denied.exception.report['reason'],'os_memory_pressure')
        clock[0]=14
        with self.assertRaises(ResourceDeferred) as recovering:
            with controller().step(self.policy,report()):self.fail('instant rebound admitted')
        self.assertEqual(recovering.exception.report['reason'],'resource_recovery_hysteresis')
        clock[0]=15
        with controller().step(self.policy,report()):pass


    def test_job_memory_reserve_does_not_create_a_shared_recovery_latch(self):
        clock=[10.];c=Coordinator(self.root,clock=lambda:clock[0],wall=lambda:100+clock[0])
        def attempt(available):
            with c.step(self.policy,{**self.report,'available_mib':available,'observed_at_mono':clock[0]}):pass
        # The actual absolute requirement is task512 + system512, not a RAM ratio.
        for available in (1000,1023):
            with self.assertRaises(ResourceDeferred) as denied:attempt(available)
            self.assertEqual(denied.exception.report['reason'],'memory_reserve')
            self.assertFalse((self.root/'resource-recovery.json').exists())
        attempt(1024)


    def test_unobserved_waiter_gap_does_not_restart_the_recovery_window(self):
        clock=[10.];c=Coordinator(self.root,clock=lambda:clock[0],wall=lambda:100+clock[0])
        def attempt(**kw):
            with c.step(self.policy,{**self.report,'observed_at_mono':clock[0],**kw}):pass
        with self.assertRaises(ResourceDeferred) as denied:attempt(load_per_cpu=1.1)
        self.assertEqual(denied.exception.report['reason'],'cpu_pressure')
        clock[0]=11
        with self.assertRaises(ResourceDeferred) as recovering:attempt()
        self.assertEqual(recovering.exception.report['reason'],'resource_recovery_hysteresis')
        clock[0]=1000
        attempt()


    def test_oversized_wake_target_is_rejected_without_a_new_row(self):
        q=runtime.WakeQueue(self.root)
        with self.assertRaises(ValueError):q.put('learning','/'+('x'*4096))
        self.assertEqual(q.pending(),[])
