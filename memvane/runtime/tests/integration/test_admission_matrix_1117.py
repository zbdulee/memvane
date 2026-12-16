"""Recovery matrix using current and released latch writers and a virtual clock."""

from contextlib import ExitStack
import itertools
import json
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.resident import api as resident
from memvane.runtime import api as runtime, resource_coordination, recovery_state, runtime_monitor, runtime_work
from tests.support.case import FixtureCase
from tests.support.released_writer import ReleasedWriter


CALLERS = ('recall', 'resident', 'sync', 'project', 'global')
WRITERS = ('current', 'v1.1.16')
POLICY = {'maxLoadPerCpu': .8, 'minAvailableMib': 1024, 'maxRssMib': 4096}


RELEASE_LATCH_WRITER = '''
import json, sys
from pathlib import Path
from memvane.runtime import resource_coordination
Path(resource_coordination.__file__).resolve().relative_to(Path.cwd())
root, index, policy, samples, offset, verdicts = sys.argv[1:]
now = 0
owner = resource_coordination.Coordinator(root, clock=lambda: now, wall=lambda: now + float(offset))
admit = owner.index_check if index == '1' else owner.check
observed = []
for report in json.loads(samples):
    now = report['observed_at_mono']
    observed.append(admit(json.loads(policy), report)['ready'])
assert observed == json.loads(verdicts), observed
'''


def seed_released_latch(bundle, root, index, reports, offset, verdicts):
    bundle.run(RELEASE_LATCH_WRITER, root, int(index), json.dumps(POLICY),
               json.dumps(reports), offset, json.dumps(verdicts))


RELEASED_PULL_DUE = r"""
import json, sys
from pathlib import Path
from unittest.mock import Mock, patch
from memvane.recall import recall_scope, selected_recall
with patch.object(recall_scope, '_wake_provider', return_value='selected_provider_waking') as provider, \
        patch.object(recall_scope, '_recall_sync_wake') as sync:
    code = selected_recall._vector_off_fallback({}, {}, ['resource_deferred'], Mock())
Path(sys.argv[1]).write_text(json.dumps([code, provider.call_count, sync.call_count]))
"""


class AdmissionCells:
    """The A matrix: one latch fixture per cell, each caller through its own product boundary.

    A subclass names its ``CALLERS``. ``_call`` runs one admission at the cell's virtual time
    and checks the side effects its caller must leave on a refusal or a pass.
    """

    CALLERS = ()

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.released = ReleasedWriter(cls, 'v1.1.16')

    def setUp(self):
        super().setUp()
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch('memvane.provider.api.fixture_port', return_value=None))
        patches.enter_context(patch.object(recovery_state, 'boot_id', return_value='sample-boot'))

    def _setup_cell(self, row, caller, writer, latch):
        name = f'{row}-{caller}-{writer}'
        self.caller = caller
        self.latch = latch
        self.writer = writer
        self.clock = 1000.
        self.wall_offset = 1500000000.
        self.policy = POLICY
        self.cell = self._cell_root(name)
        self.index = caller in ('recall', 'resident', 'sync')
        self.path = self.cell / ('index-recovery.json' if self.index else 'resource-recovery.json')
        fake_clock = lambda: self.clock
        fake_wall = lambda: self.clock + self.wall_offset
        self.coordinator = resource_coordination.Coordinator(self.cell, clock=fake_clock, wall=fake_wall)
        getattr(self, '_enter_' + caller, lambda: None)()
        if latch == 'none':return
        self.clock = 990 if latch == 'false' else 1000
        reports = [self.sample(2.0)]
        verdicts = [False]
        if latch == 'false':
            self.clock = 995
            reports.append(self.sample(.2))
            verdicts.append(writer != 'v1.1.16')
            self.clock = 1000
            reports.append(self.sample(.2))
            verdicts.append(True)
        if writer == 'v1.1.16':
            seed_released_latch(self.released, self.cell, self.index, reports, self.wall_offset, verdicts)
        else:
            method = self.coordinator.index_check if self.index else self.coordinator.check
            for report, expected in zip(reports, verdicts):
                self.clock = report['observed_at_mono']
                self.assertEqual(method(self.policy, report)['ready'], expected)
        if latch == 'broken':
            self.path.write_bytes(self.path.read_bytes()[:3])  # Truncate the real writer's output.

    def _cell_root(self, name):
        root = self.tmp / name
        root.mkdir(mode=0o700)
        return root

    def sample(self, load, memory=True):
        return {'ready': True, 'observed_at_mono': self.clock, 'load_per_cpu': load,
                'total_mib': 16384, 'available_mib': 8192 if memory else 384,
                'query_status': {'memory_pressure': 'ok'},
                'memory_pressure': {'level': 'normal', 'system_free_percent': 45}}

    def _call(self, load, memory=True, *, at=None):
        if at is not None:self.clock = 1000. + at
        return getattr(self, '_call_' + self.caller)(self.sample(load, memory))

    @classmethod
    def _cells(cls, predicate):
        axes = itertools.product((5, 8), ('none', 'false', 'true', 'broken'),
                                 ('calm', 'busy', 'over'), (True, False))
        for index, (gap, latch, load, memory) in enumerate(axes, 1):
            for caller, writer in itertools.product(cls.CALLERS, WRITERS):
                if predicate(caller, latch, load, memory):
                    yield f'A{index:02d}', caller, writer, gap, latch, load, memory

    def _check_cells(self, predicate, check):
        for row, caller, writer, gap, latch, load, memory in self._cells(predicate):
            with self.subTest(row=row, caller=caller, writer=writer):
                self._setup_cell(row, caller, writer, latch)
                limit = (1. if caller in ('recall', 'resident') else POLICY['maxLoadPerCpu'])
                value = {'calm': .25, 'busy': .75 * limit, 'over': limit + .1}[load]
                check(gap, value, memory)

    def _bytes(self):
        return self.path.read_bytes() if self.path.exists() else None

    def test_admission_passes_current_observation(self):
        predicate = lambda caller, latch, load, memory: memory and load != 'over' and (
            caller == 'recall' or latch in ('none', 'false'))
        def check(gap, load, _):
            before = self._bytes()
            self.assertEqual([self._call(load), self._call(load, at=gap)], [True, True])
            self.assertEqual(self._bytes(), before)
        self._check_cells(predicate, check)

    def test_admission_repairs_corrupt_cache_on_pass(self):
        predicate = lambda caller, latch, load, memory: memory and load != 'over' and (
            caller != 'recall' and latch == 'broken')
        def check(gap, load, _):
            with patch.object(self.coordinator, '_save_private', wraps=self.coordinator._save_private) as writes:
                self.assertEqual([self._call(load), self._call(load, at=gap)], [True, True])
            self.assertEqual(writes.call_count, 1)
            self.assertEqual(json.loads(self._bytes()), {'paused': False})
        self._check_cells(predicate, check)

    def test_admission_hard_veto_then_recovers(self):
        def check(gap, load, memory):
            before = self._bytes()
            vetoes = []
            admit = self.coordinator._admit
            def record(*args, **kwargs):
                result = admit(*args, **kwargs)
                vetoes.append(result['reason'])
                return result
            with patch.object(self.coordinator, '_admit', side_effect=record):
                self.assertEqual([self._call(load, memory), self._call(load, memory, at=gap)], [False, False])
            limit = 1. if self.caller in ('recall', 'resident') else POLICY['maxLoadPerCpu']
            self.assertEqual(vetoes, ['cpu_pressure' if load > limit else 'memory_reserve']*2)
            if self.caller in ('recall', 'project', 'global'):
                self.assertEqual(self._bytes(), before)
            else:
                rejected = json.loads(self._bytes())
                self.assertEqual((rejected['paused'], rejected['rejected_at']), (True, 1000. + gap))
            # The first recoverable sample: recall never reads the latch. A learning caller does not
            # record these vetoes (load <= 1, memory): a latch paused at 0 has had its 5 s, but a
            # 1.1.16 latch has no anchor and its window starts at this sample. An index caller's
            # vetoes just moved ``rejected_at`` to ``gap``.
            recovers = self.caller == 'recall' or (self.caller in ('project', 'global') and not (
                self.latch == 'true' and self.writer == 'v1.1.16'))
            self.assertEqual(self._call(.25, at=gap+1), recovers)
            self.assertTrue(self._call(.25, at=gap+61))
            if self.caller != 'recall' and self.path.exists():
                self.assertFalse(json.loads(self._bytes())['paused'])
        self._check_cells(lambda _c, _l, load, memory: load == 'over' or not memory, check)

    def test_admission_recovery_calm_uses_fresh_sample(self):
        predicate = lambda caller, latch, load, memory: memory and load == 'calm' and (
            caller != 'recall' and latch == 'true')
        def check(gap, load, _):
            self.assertEqual([self._call(load), self._call(load)], [False, False])
            points = [4, 5, 7] if gap == 5 else [8]
            self.assertEqual([self._call(load, at=at) for at in points], [False, True, True] if gap == 5 else [True])
            self.assertFalse(json.loads(self._bytes())['paused'])
        self._check_cells(predicate, check)

    def test_admission_recovery_busy_progresses_across_gaps(self):
        predicate = lambda caller, latch, load, memory: memory and load == 'busy' and (
            caller != 'recall' and latch == 'true')
        def check(gap, load, _):
            points = range(0, 61, 5) if gap == 5 else range(0, 65, 8)
            verdicts = [self._call(load, at=at) for at in points]
            self.assertEqual(verdicts, [False] * (12 if gap == 5 else 8) + [True])
            self.assertFalse(json.loads(self._bytes())['paused'])
        self._check_cells(predicate, check)


class AdmissionMatrix(AdmissionCells, FixtureCase):
    """Recall, resident cold start and sync; the learning callers run in the learning domain."""

    CALLERS = ('recall', 'resident', 'sync')

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The provider pull_due a refused prompt recall's keyword answer sends in 1.1.16: the
        # admission adds no wake of its own, and this existing fallback stays as released.
        out = Path(tempfile.mkdtemp(dir=os.environ['HOME'])) / 'pull-due.json'
        cls.released.run(RELEASED_PULL_DUE, out)
        cls.released_pull_due = json.loads(out.read_text())

    def _enter_resident(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from memvane.resident import resident_service
        from memvane.resident.tests.support import manifest_for
        root = self.cell / 'service'
        root.mkdir(mode=0o700)
        self.manifest = manifest_for(root / 'embed.sock')
        self.attest = Mock()
        self.start = Mock(return_value=SimpleNamespace(process=SimpleNamespace(poll=lambda: None)))
        self.service = resident_service.Service(root, bundle={'version': '1.0.0'}, attest=self.attest,
                                                start_worker=self.start)
        self.addCleanup(self.service.close)

    def _call_recall(self, report):
        from contextlib import nullcontext
        from unittest.mock import Mock
        from memvane.recall import api as recall, recall_scope, selected_recall
        lost = []
        with ExitStack() as scope:
            scope.enter_context(patch.object(runtime, 'coordinator', return_value=self.coordinator))
            scope.enter_context(patch.object(runtime, 'resource_report', return_value=report))
            scope.enter_context(patch.object(recovery_state, 'read', side_effect=AssertionError('recall read the latch')))
            embed = scope.enter_context(patch.object(recall, 'approved_query_vector', return_value=nullcontext([1])))
            sync_wake = scope.enter_context(patch.object(recall_scope, '_recall_sync_wake'))
            provider_wake = scope.enter_context(patch.object(recall_scope, '_wake_provider',
                                                             return_value='selected_provider_waking'))
            vector = selected_recall._make_vector_source(scope, None, {}, object(), lost, 'synthetic',
                                                         time.monotonic() + 5, Mock())()
            wakes_at_admission = (sync_wake.call_count, provider_wake.call_count)
            if lost:
                # The keyword answer: the prompt's existing provider fallback, as in 1.1.16.
                code = selected_recall._vector_off_fallback({}, {}, lost, Mock())
                self.assertEqual([code, provider_wake.call_count, sync_wake.call_count],
                                 self.released_pull_due)
        admitted = vector is not None
        self.assertEqual((embed.call_count, lost, wakes_at_admission),
                         (1, [], (0, 0)) if admitted else (0, ['resource_deferred'], (0, 0)))
        return admitted

    def _call_resident(self, report):
        from memvane.resident import resident_service
        worker = resident_service.Worker(self.cell.name, str(self.cell / 'service' / 'worker.sock'))
        worker.loading = True
        before = (self.attest.call_count, self.start.call_count)
        project = str(self.cell / 'project')
        with patch.object(runtime, 'coordinator', return_value=self.coordinator), \
                patch.object(runtime, 'resource_report', return_value=report), \
                patch.object(resident_service.time, 'monotonic', lambda: self.clock):
            self.service._load_attested(project, {'projectRoot': project}, {'providerManifest': self.manifest},
                                        'selected', self.manifest, worker, self.cell.name)
        admitted = worker.state == 'ready'
        started = (self.attest.call_count - before[0], self.start.call_count - before[1])
        self.assertEqual((started, worker.failures), ((1, 1) if admitted else (0, 0), 0))
        if not admitted:
            # The adoption keeps its retry: one later start, no model load now.
            self.assertEqual((worker.state, worker.retry_at > self.clock), ('resource_deferred', True))
        return admitted

    def _call_sync(self, report):
        try:
            with self.coordinator.index_activity(self.policy, report):pass
        except ResourceDeferred:
            return False
        return True


class Interrupted(BaseException):
    """The test stops the operation before its normal failure recovery can run."""


class LatchBoundaries(FixtureCase):
    def setUp(self):
        super().setUp()
        self.now = 1000.
        self.wall_offset = 1500000000.
        self.boot = 'boot-a'
        self.root = self.tmp / 'runtime'
        self.root.mkdir(mode=0o700)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.object(recovery_state, 'boot_id', side_effect=lambda: self.boot))
        self.owner = self._owner()

    def _owner(self, factory=resource_coordination.Coordinator):
        return factory(self.root, clock=lambda: self.now, wall=lambda: self.now+self.wall_offset)

    def _report(self, at, load=.3, *, pressure=50, available=8192):
        self.now = at + 1000.
        return {'ready': True, 'observed_at_mono': self.now, 'available_mib': available,
                'total_mib': 16384, 'load_per_cpu': load, 'query_status': {'memory_pressure': 'ok'},
                'memory_pressure': {'level': 'normal', 'system_free_percent': pressure}}

    def _check(self, at, load=.3, *, index=False, cold=False, pressure=50, available=8192, policy=POLICY):
        report = self._report(at, load, pressure=pressure, available=available)
        if index:return self.owner.index_check(policy, report, mode='cold' if cold else 'batch')
        return self.owner.check(policy, report)

    def _path(self, index=False):
        return self.root / ('index-recovery.json' if index else 'resource-recovery.json')

    def _state(self, index=False):
        return json.loads(self._path(index).read_bytes())

    def _stop_write(self, run, *, after=False):
        original = self.owner._save_private
        def interrupt(*args):
            if after:original(*args)
            raise Interrupted()
        with patch.object(self.owner, '_save_private', side_effect=interrupt):
            with self.assertRaises(Interrupted):run()
        self.owner = self._owner()

    def test_index_crash_before_latch_set_refuses_current_pressure(self):
        self._stop_write(lambda: self._check(0, 1.5, index=True))
        self.assertFalse(self._path(True).exists())
        self.assertFalse(self._check(0, 1.5, index=True)['ready'])
        self.assertTrue(self._state(True)['paused'])
        self.assertTrue(self._check(5, index=True)['ready'])

    def test_index_crash_after_latch_set_reuses_pause(self):
        self._stop_write(lambda: self._check(0, 1.5, index=True), after=True)
        self.assertEqual(self._state(True)['rejected_at'], 1000.)
        self.assertTrue(self._check(8, index=True)['ready'])
        self.assertFalse(self._state(True)['paused'])

    def test_learning_crash_before_clear_reapplies_transition(self):
        self.assertFalse(self._check(0, 1.5)['ready'])
        def train(at):
            entered = []
            with self.owner.training(POLICY, self._report(at)):
                entered.append(at)
            return entered
        # The project trainer's admission stops before its approved clear is written.
        self._stop_write(lambda: train(5))
        self.assertTrue(self._state()['paused'])
        self.assertEqual(train(6), [6])
        self.assertFalse(self._state()['paused'])

    def test_global_crash_after_clear_keeps_open_latch(self):
        self.assertFalse(self._check(0, 1.5)['ready'])
        def enter_trainer():
            with self.owner.training(POLICY, self._report(5)):pass
        self._stop_write(enter_trainer, after=True)
        self.assertFalse(self._state()['paused'])
        with self.owner.training(POLICY, self._report(6)):
            self.assertFalse(self._state()['paused'])

    def test_index_latch_directory_sync_boundary(self):
        for image in ('A-old', 'A-new'):
            with self.subTest(image=image):
                self._path(True).unlink(missing_ok=True)
                self._check(0, 1.5, index=True)
                self._check(5, index=True)  # A real open image on disk.
                if image == 'A-old':
                    with patch.object(resource_coordination, '_atomic_json', side_effect=Interrupted):
                        with self.assertRaises(Interrupted):self._check(10, 1.5, index=True)
                else:
                    def before_directory_sync(fd):
                        import stat
                        if stat.S_ISDIR(os.fstat(fd).st_mode):raise Interrupted()
                        return real_fsync(fd)
                    real_fsync = os.fsync
                    with patch.object(resource_coordination.os, 'fsync', side_effect=before_directory_sync):
                        with self.assertRaises(Interrupted):self._check(10, 1.5, index=True)
                self.assertEqual(self._state(True)['paused'], image == 'A-new')
                self.owner = self._owner()
                self.assertTrue(self._check(16, index=True)['ready'])

    def test_unsafe_latch_is_diagnostic_only(self):
        self._check(0, 1.5, index=True)
        target = self._path(True)
        before = target.read_bytes()
        self._path().symlink_to(target)
        real_open, opened = os.open, []
        def record(path, flags, *args, **kwargs):
            opened.append((os.fspath(path), flags))
            return real_open(path, flags, *args, **kwargs)
        with self.assertLogs(resource_coordination.__name__, level='WARNING') as captured, \
                patch.object(os, 'open', side_effect=record), \
                patch.object(recovery_state, 'read_private_json', wraps=recovery_state.read_private_json) as reads:
            self.assertTrue(self._check(1)['ready'])
        self.assertEqual((len(captured.output), reads.call_count), (1, 0))
        # The link is never followed: no open of its target and none of the link without O_NOFOLLOW.
        link = os.fspath(self._path())
        self.assertEqual([path for path, _ in opened if os.path.realpath(path) == os.path.realpath(target)
                          and path != link], [])
        self.assertTrue(all(flags & os.O_NOFOLLOW for path, flags in opened if path == link))
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse(self._check(2, 1.5)['ready'])
        self.assertTrue(self._path().is_symlink())

    def test_unwritable_latch_cannot_override_resource_veto(self):
        with patch.object(self.owner, '_save_private', side_effect=PermissionError), \
                self.assertLogs(resource_coordination.__name__, level='WARNING') as captured:
            self.assertFalse(self._check(0, 1.5)['ready'])
            self.assertTrue(self._check(1)['ready'])
        self.assertEqual(len(captured.output), 1)

    def test_recovery_reanchors_after_boot_change(self):
        self.assertFalse(self._check(0, 1.5)['ready'])
        self.boot = 'boot-b'
        self.assertFalse(self._check(120)['ready'])
        self.assertEqual((self._state()['boot_id'], self._state()['rejected_at']), ('boot-b', 1120.))
        self.assertTrue(self._check(125)['ready'])

    def test_learning_busy_cooldown_survives_job_specific_memory_veto(self):
        self.assertEqual(self._check(0, pressure=3)['reason'], 'os_memory_pressure')
        self.assertFalse(self._check(5, .7)['ready'])
        sticky = self._state()
        self.assertTrue(sticky['busy'])
        self.assertEqual(self._check(10, available=400)['reason'], 'memory_reserve')
        self.assertEqual(self._state(), sticky)
        self.assertEqual([self._check(at)['ready'] for at in (15, 59, 60)], [False, False, True])

    def test_current_admission_preserves_hard_guards(self):
        report = self._report(0)
        self.now += 3
        self.assertEqual(self.owner.index_check(POLICY, report)['reason'], 'resource_observation_stale')
        self.assertEqual(self.owner.index_check(POLICY, self._report(4, pressure=2))['reason'], 'os_memory_pressure')
        for reason in ('qmd_startup_recovery_required', 'qmd_cleanup_recovery_required'):
            with patch.object(self.owner, 'startup_barrier', side_effect=ResourceDeferred(reason)):
                with self.assertRaisesRegex(ResourceDeferred, reason):self._check(10, index=True)
        self.assertTrue(self._check(10, index=True)['ready'])

    def test_learning_preflight_and_policy_variants_do_not_reset_batch(self):
        self.assertFalse(self._check(0, pressure=3)['ready'])
        with self.owner.step(POLICY, self._report(1), preparation=True):pass
        self.assertEqual(self._state()['rejected_at'], 1000.)
        with self.assertRaises(ResourceDeferred):
            with self.owner.training(POLICY, self._report(2, pressure=3)):pass
        self.assertEqual(self._state()['rejected_at'], 1002.)
        with self.owner.step(POLICY, self._report(7)):pass
        self.assertFalse(self._state()['paused'])

    def test_index_latch_contention_does_not_record_pressure(self):
        with self.owner._gate('index-recovery.lock'):
            self.assertFalse(self._check(0, index=True)['ready'])
            self.assertFalse(self._path(True).exists())
        self.assertTrue(self._check(1, index=True)['ready'])

    def test_query_is_independent_of_concurrent_index_batch_write(self):
        with self.owner._gate('index-recovery.lock'), \
                patch.object(recovery_state, 'read', side_effect=AssertionError('read recovery latch')):
            self.assertTrue(self.owner.index_check(POLICY, self._report(0), mode='query')['ready'])
            self.assertFalse(self._check(1, index=True)['ready'])

    def test_resident_cold_start_reconfirms_after_long_gap(self):
        self.assertFalse(self._check(0, 1.5, index=True, cold=True)['ready'])
        self.assertEqual([self._check(at, index=True, cold=True)['ready'] for at in (301, 305, 306)],
                         [False, False, True])

    def test_resident_cold_start_debounces_pressure_flaps(self):
        self.assertTrue(self._check(0, index=True, cold=True)['ready'])
        self.assertFalse(self._check(1, 1.5, index=True, cold=True)['ready'])
        self.assertEqual([self._check(at, index=True, cold=True)['ready'] for at in (2, 5, 6)], [False, False, True])

    def test_reordered_observation_cannot_reset_or_clear_newer_state(self):
        self.assertFalse(self._check(0, 1.5, index=True)['ready'])
        old = self._report(0, 1.5)
        current = self._report(1)
        self.assertFalse(self.owner.index_check(POLICY, current)['ready'])
        expected = self._state(True)
        self.assertFalse(self.owner.index_check(POLICY, old)['ready'])
        self.assertFalse(self.owner.index_check(POLICY, current)['ready'])
        self.assertEqual(self._state(True), expected)
        self.assertTrue(self._check(5, index=True)['ready'])

    def test_cooldown_reanchors_on_clock_epoch_change(self):
        self.assertFalse(self._check(0, 1.5)['ready'])
        self.wall_offset -= 15
        self.assertFalse(self._check(10)['ready'])
        self.assertEqual(self._state()['rejected_at'], 1010.)
        self.assertTrue(self._check(15)['ready'])

    def test_cooldown_does_not_use_wall_only_sleep_as_elapsed(self):
        self.assertFalse(self._check(0, 1.5)['ready'])
        self.wall_offset += 1800
        self.assertFalse(self._check(1)['ready'])
        self.assertEqual(self._state()['rejected_at'], 1001.)
        self.assertTrue(self._check(6)['ready'])

    def test_v1116_latch_ignores_populated_legacy_observation_clock(self):
        bundle = ReleasedWriter(type(self), 'v1.1.16')
        seed_released_latch(bundle, self.root, False, [self._report(0, 1.5), self._report(1)],
                            self.wall_offset, [False, False])
        self.assertEqual(self._state()['stable_since'], 1001.)
        self.assertFalse(self._check(300)['ready'])
        self.assertEqual(self._state()['rejected_at'], 1300.)
        self.assertTrue(self._check(305)['ready'])

    def test_learning_host_cpu_veto_refreshes_shared_cooldown(self):
        self.assertFalse(self._check(0, pressure=3)['ready'])
        self.assertFalse(self._check(10, 3)['ready'])
        self.assertEqual(self._state()['rejected_at'], 1010.)
        self.assertEqual([self._check(at)['ready'] for at in (12, 15)], [False, True])

    def test_busy_observation_keeps_cooldown_sticky_when_load_drops(self):
        self.assertFalse(self._check(0, 1.5)['ready'])
        self.assertFalse(self._check(5, .7)['ready'])
        self.assertFalse(self._check(10)['ready'])
        self.assertTrue(self._state()['busy'])
        self.assertTrue(self._check(60)['ready'])

    def test_learning_recovery_calm_threshold_never_exceeds_shared_cpu_reference(self):
        policy = {**POLICY, 'maxLoadPerCpu': 2.}
        self.assertFalse(self._check(0, 2.5, policy=policy)['ready'])
        self.assertFalse(self._check(5, 1.2, policy=policy)['ready'])
        self.assertTrue(self._state()['busy'])
        self.assertTrue(self._check(60, 1.2, policy=policy)['ready'])

    def test_local_memory_and_cpu_vetoes_do_not_refresh_shared_learning_pause(self):
        self.assertFalse(self._check(0, .9)['ready'])
        self.assertFalse(self._check(1, available=400)['ready'])
        self.assertFalse(self._path().exists())
        self.assertFalse(self._check(2, 1.5)['ready'])
        before = self._state()
        self.assertFalse(self._check(3, .9)['ready'])
        self.assertFalse(self._check(4, available=400)['ready'])
        self.assertEqual(self._state(), before)
        self.assertTrue(self._check(7)['ready'])

    def test_index_cooldown_finishes_on_first_fresh_calm_observation(self):
        for elapsed in (4, 5, 8):
            with self.subTest(elapsed=elapsed):
                self._path(True).unlink(missing_ok=True)
                self.assertFalse(self._check(0, 1.5, index=True)['ready'])
                with patch.object(self.owner, '_save_private', wraps=self.owner._save_private) as write:
                    self.assertEqual(self._check(elapsed, index=True)['ready'], elapsed >= 5)
                self.assertEqual(write.call_count, 1)
                self.assertEqual(self._state(True)['paused'], elapsed < 5)
                if elapsed < 5:self.assertEqual(self._state(True)['rejected_at'], 1000.)

    def test_learning_busy_cooldown_matures_between_bounded_drains(self):
        queue = runtime.wake_queue(self.root, wall=lambda: self.now)
        queue.offer('learning', '/synthetic/project', now=1000.)
        self.assertFalse(self._check(0, 1.5)['ready'])
        observed, dispatch = [], []
        def observe():
            observed.append(self.now)
            return self._report(self.now-1000., .85)
        def drain():
            return runtime_work.drain(queue, execute=lambda row: dispatch.append(row['id']) or True,
                                      clock=lambda: self.now, wall=lambda: self.now,
                                      sleep=lambda t: setattr(self, 'now', self.now+t))
        with patch.object(runtime_work, 'Coordinator', return_value=self.owner), \
                patch.object(runtime_work, 'sample', side_effect=observe):
            self.assertEqual(drain()['runs'], 0)
            self.assertEqual(observed, list(range(1000, 1060, 5)))
            self.assertTrue(self._state()['paused'])
            self.now = 1065.
            self.assertEqual(drain()['runs'], 1)
        self.assertEqual((len(dispatch), queue.pending(), self._state()['paused']), (1, [], False))

    def test_monitor_slow_probe_cannot_restart_batch_cooldown(self):
        queue = runtime.wake_queue(self.root, wall=lambda: self.now)
        queue.offer('learning', '/synthetic/project', now=1000.)
        self.assertFalse(self._check(0, 1.5)['ready'])
        seen, wakes = [], []
        def sample():
            seen.append(self.now)
            return self._report(self.now-1000., .85)
        result = runtime_monitor.run(queue, coordinator=self.owner, probe=sample,
            alive=lambda: self.now <= 1064., wake=lambda: wakes.append(self.now), wall=lambda:self.now,
            wait=lambda t: setattr(self, 'now', self.now+t+3))
        self.assertEqual(seen, list(range(1000, 1065, 8)))
        self.assertEqual((result['wakes'], wakes, self._state()['paused']), (1, [1064.], False))

    def test_project_specific_veto_does_not_repause_other_training(self):
        self.assertEqual(self._check(0, .9)['reason'], 'cpu_pressure')
        self.assertEqual(self._check(1, available=4000)['reason'], 'memory_reserve')
        policy = {**POLICY, 'maxLoadPerCpu': 1., 'maxRssMib': 2048}
        with self.owner.training(policy, self._report(2, .9, available=4000)):
            self.assertFalse(self._path().exists())
        self.assertEqual(list(self.root.glob('*recovery.json')), [])

    def test_parent_and_training_step_share_pressure_cooldown_with_distinct_envelopes(self):
        parent = {**POLICY, 'maxRssMib': 2048}
        with self.assertRaises(ResourceDeferred):
            with self.owner.step(POLICY, self._report(0, pressure=3)):pass
        with self.assertRaisesRegex(ResourceDeferred, 'learning_deferred_resource') as denied:
            with self.owner.training(parent, self._report(1, available=4000)):pass
        self.assertEqual(denied.exception.report['retry_after_seconds'], 4)
        with self.owner.step(POLICY, self._report(2), preparation=True):pass
        self.assertEqual(self._state()['rejected_at'], 1000.)
        with self.owner.training(parent, self._report(5, available=4000)):
            self.assertFalse(self._state()['paused'])
        self.assertEqual(list(self.root.glob('*recovery.json')), [self._path()])
