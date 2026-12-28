"""Inventory retry and trainer admission through the Selector and queue writers."""
import fcntl
import inspect
import json
import os
from pathlib import Path
import shutil
import sqlite3
from unittest.mock import patch

from memvane.app import wiring
from memvane.diagnostics.api import build_progress_events as read_events
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning import api as learning
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_handoff as selector_handoff
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import shared_dispatch, shared, shared_run
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.learning.tests.integration.test_global_selector import READY
from memvane.runtime import api as runtime, runtime_work
from tests.support.released_writer import ReleasedWriter


def _interrupt_schedule_writer(queue_root, now, projects, cases, boundary, after):
    from memvane.learning.context_learning import global_selector as schedule_writer
    from memvane.runtime.api import wake_queue
    try:
        from memvane.learning.context_learning.global_selector_handoff import schedule_if_needed
    except ImportError:  # the released writer keeps it in global_selector
        schedule_if_needed = schedule_writer.schedule_if_needed

    class OwnerStopped(BaseException):
        pass

    queue = wake_queue(queue_root, wall=lambda: now)
    write = schedule_writer._write_schedule
    calls = 0

    def stop(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == boundary and not after:
            raise OwnerStopped()
        snapshot = write(*args, **kwargs)
        if calls == boundary and after:
            raise OwnerStopped()
        return snapshot

    with patch.object(schedule_writer, 'eligible_projects', return_value=projects), \
            patch.object(schedule_writer, 'collect_gold_cases', return_value=cases), \
            patch.object(schedule_writer, '_write_schedule', side_effect=stop):
        try:
            schedule_if_needed(now=now, queue=queue)
        except OwnerStopped:
            return
    raise AssertionError('schedule writer did not reach the interruption')


def _write_wake_boundary(queue_root, target, now, due, boundary):
    # This function also runs inside the released writer's separate interpreter.
    from memvane.learning.context_learning.global_selector_apply import write_schedule
    from memvane.runtime import runtime_work as writer

    queue = writer.WakeQueue(queue_root, wall=lambda: now)
    assert write_schedule(target, next_check=due)['nextCheckAtEpoch'] == due
    if boundary == 'overflow':
        with patch.object(writer, 'MAX_WAKES', 2):
            assert queue.offer('laya-sync', '/synthetic/capacity-filler') == 'queued'
            assert queue.offer('global-selector', str(target)) == 'retained'
        return
    assert queue.offer('global-selector', str(target)) == 'queued'
    if boundary == 'running':
        class OwnerStopped(BaseException):
            pass

        def drain(execute):
            return writer.drain(queue, execute=execute, ready=lambda: True,
                                wall=lambda: now, clock=lambda: 1000., max_runs=1)

        def stop(row):
            assert row['kind'] == 'global-selector'
            assert drain(lambda _: None) == {'status': 'busy', 'runs': 0}
            raise OwnerStopped()

        try:
            drain(stop)
        except OwnerStopped:
            return
        raise AssertionError('dispatch never reached the owner stop')


class DurableInventoryRetry(GlobalWakeFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.v1117 = ReleasedWriter(cls, '037b2200')

    def _clear_scan(self):
        current = apply.read_schedule(self.selector)
        apply.write_schedule(self.selector, complete_scan_seq=current['scheduleSeq'], pending=False)

    def _handoff(self):
        return selector_handoff.handoff_from_project(self.root, self.project, now=self.now, queue=self.queue)

    def _unread_handoff(self):
        """An unreadable handoff raises the sequence by one and changes no other field and no queue row."""
        before, rows = apply.read_schedule(self.selector), self.queue.pending()
        self._handoff()
        self.assertEqual(apply.read_schedule(self.selector), {**before, 'scheduleSeq': before['scheduleSeq'] + 1})
        self.assertEqual(self.queue.pending(), rows)

    def _assert_applied_once(self):
        self.assertEqual(len(self.train_calls), 1)
        job, = self.ledger()
        self.assertEqual(job[1], 'applied')
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption WHERE job_id=?', (job[0],)), [(1,)])
        journal = apply.read_journal(self.selector)
        self.assertEqual((journal['phase'], journal['new_pointer']), ('activated', apply.read_pointer(self.selector)))

    def _start_project_training(self):
        row, = self.queue.pending()
        fd = runtime.coordination_lock(self.root / shared_dispatch.FULL_WORKER_LOCK)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = shared_dispatch._training_step(self.root, self.project, row['revision'], fd,
                                           lambda *_args, **_options: None)
        finally:
            os.close(fd)
        self.assertEqual((result['status'], result['mode']), ('started', 'training'))

    def _project_training(self):
        handoff = selector_handoff.handoff_from_project
        fd = runtime.coordination_lock(self.root / shared_dispatch.FULL_WORKER_LOCK)

        def request(kind, project, *, delay=0):
            return {'status': self.queue.offer(kind, project, delay=delay, now=self.now)}

        with patch.object(selector_handoff, 'handoff_from_project', side_effect=lambda root, project: handoff(
                root, project, now=self.now, queue=self.queue)), \
                patch.object(runtime, 'request', side_effect=request), \
                patch.object(shared_run, 'run', side_effect=AssertionError('teacher repeated')):
            return shared._run_owned_training(self.project, str(fd))

    def _drain_project_ack(self):
        # The capture fixture pre-stages a separate full worker. This wake is
        # the training-only recovery initialized by the worker-state writer.
        with patch.object(learning, 'due_selector_maintenance', return_value={'status': 'none'}), \
                patch.object(shared_dispatch, '_full_worker_request', return_value=None), \
                patch.object(shared_dispatch, '_spawn_owned', side_effect=AssertionError('new project child at ACK')):
            self.assertEqual(runtime_work.drain(self.queue, execute=wiring.dispatch, ready=lambda: True,
                wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)['runs'], 1)

    def test_inventory_deferrals_arm_durable_scan_or_retain_project_wake(self):
        vetoes = [ResourceDeferred('learning_compute_busy', {'gate': name}) for name in ('control', 'compute')]
        vetoes += [ResourceDeferred(reason) for reason in ('learning_deferred_inference', 'learning_deferred_resource',
                   'learning_prepare_budget', 'global_inventory_unverified')]
        vetoes += [OSError('fixture unavailable'), sqlite3.OperationalError('fixture busy')]
        for veto in vetoes:
            with self.subTest(veto=veto):
                self._clear_scan()
                with patch.object(selector, 'eligible_projects', side_effect=veto):
                    with patch.object(selector, '_write_schedule', side_effect=ResourceDeferred('global_schedule_busy')):
                        self.assertEqual(self._handoff()['status'], 'deferred_resource')
                    self.assertFalse(apply.read_schedule(self.selector)['reconcilePending'])
                    self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
                    self.assertTrue(apply.read_schedule(self.selector)['reconcilePending'])
                self.assertEqual((self.queue.pending(), self.train_calls), ([], []))
        self._clear_scan()
        self.assertEqual(self.queue.offer('learning', str(self.project)), 'queued')
        veto = ResourceDeferred('global_inventory_unverified')
        failures = (Interrupted(), ResourceDeferred('global_schedule_busy'), OSError('schedule I/O'),
                    sqlite3.OperationalError('schedule unavailable'))
        with patch.object(selector, 'eligible_projects', side_effect=veto):
            for failure in failures:
                with self.subTest(write_failure=type(failure).__name__):
                    self._start_project_training()
                    before = shared_dispatch._training_worker_state(self.root)
                    with patch.object(selector, '_write_schedule', side_effect=failure):
                        if isinstance(failure, Interrupted):
                            with self.assertRaises(Interrupted):
                                self._project_training()
                            self.assertEqual(shared_dispatch._training_worker_state(self.root), before)
                        else:
                            self.assertEqual(self._project_training()['status'], 'deferred_resource')
                    pending, = self.queue.pending()
                    state = shared_dispatch._training_worker_state(self.root)
                    self.assertEqual((pending['kind'], state['outcome'], state['acked']), ('learning', None, False))
                    self.assertFalse(apply.read_schedule(self.selector)['reconcilePending'])
                    self.advance(pending['due'] - self.now)
            self._start_project_training()
            self.assertEqual(self._project_training()['status'], 'global_selector_scheduled')
        self._drain_project_ack()
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_inventory_busy_commit_then_duplicate_handoff(self):
        self._clear_scan()
        self.assertEqual(self.queue.offer('learning', str(self.project)), 'queued')
        self._start_project_training()
        before = shared_dispatch._training_worker_state(self.root)
        self.assertEqual((before['outcome'], before['acked']), (None, False))

        def stop(*_args):
            raise Interrupted()

        with patch.object(selector, 'eligible_projects', side_effect=ResourceDeferred('learning_compute_busy')):
            with patch.object(shared_dispatch, '_settle_owned', side_effect=stop), self.assertRaises(Interrupted):
                self._project_training()
            saved = apply.read_schedule(self.selector)
            self.assertEqual(shared_dispatch._training_worker_state(self.root), before)
            self._unread_handoff()
            self._unread_handoff()
            saved = {**saved, 'scheduleSeq': saved['scheduleSeq'] + 2}
        with patch.object(shared_dispatch, 'MAX_FULL_WORKER_STARTS', before['starts']):
            self._drain_project_ack()
        state = shared_dispatch._training_worker_state(self.root)
        self.assertEqual((state['outcome'], state['acked']), ('abandoned_after_restarts', True))
        self.assertEqual(apply.read_schedule(self.selector), saved)
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_schedule_diagnostics_match_the_durable_gold_generation(self):
        self._clear_scan()
        with patch.object(selector_handoff, 'schedule_if_needed', return_value={'status': 'scheduled'}):
            self.add_gold()
        handoff_count = sum(row.get('phase') == 'handoff' for row in read_events(self.selector))
        self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
        self.assertEqual(self._handoff()['global']['input'], 'unchanged')
        durable = apply.read_schedule(self.selector)
        fields = ('scheduleSeq', 'reconcilePending', 'nextCheckAtEpoch', 'inputDigest')
        handoffs = [row for row in read_events(self.selector)
                    if row.get('event') == 'learning.global_selector' and row.get('phase') == 'handoff']
        new_handoff, = handoffs[handoff_count:]
        self.assertEqual({key: new_handoff[key] for key in fields}, {key: durable[key] for key in fields})
        self.assertEqual(self.dispatch_due(), 1)
        completed = [row for row in read_events(self.selector)
                     if row.get('event') == 'learning.global_selector' and row.get('phase') == 'pass']
        self.assertEqual((completed[-1]['outcome'], completed[-1]['inputDigest']), ('applied', durable['inputDigest']))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])

    def test_inventory_diagnostics_count_project_exclusions_by_reason(self):
        self.assertEqual(self.cycle()['status'], 'applied')
        self.project.rename(self.project.with_name('project-moved'))
        self.assertEqual(self.cycle(force_check=True)['status'], 'no_eligible_projects')
        before, after = [row for row in read_events(self.selector)
                         if row.get('event') == 'learning.global_selector' and row.get('phase') == 'inventory']
        self.assertEqual((before['eligibleProjects'], before['excludedProjectsByReason']), (1, {}))
        self.assertEqual((after['eligibleProjects'], after['excludedProjectsByReason']),
                         (0, {'global_project_unavailable': 1}))
        self._assert_applied_once()

    def test_schedule_commit_boundaries_converge_on_one_dispatch(self):
        for version in ('current', 'v1.1.17'):
            for cadence, boundary in ((False, 1), (False, 2), (True, 1)):
                for after in (False, True):
                    with self.subTest(writer=version, cadence=cadence, boundary=boundary, committed=after):
                        self._schedule_interruption(version, cadence, boundary, after)

    def _schedule_interruption(self, version, cadence, boundary, after):
        shutil.rmtree(self.selector)
        self.selector = selector.global_root(create=True)
        queue_root = self.tmp / ('schedule-%s-%s-%d-%s' % (version, cadence, boundary, after))
        queue_root.mkdir(mode=0o700)
        self.queue = runtime_work.WakeQueue(queue_root, wall=lambda: self.now)
        self.train_calls.clear()
        if cadence:
            with patch.object(selector_handoff, 'schedule_if_needed', return_value={'status': 'scheduled'}):
                self.add_gold()
            choose = rules.select_training_batch
            with patch.object(rules, 'select_training_batch', side_effect=lambda *a, **k: choose(*a, maximum=1, **k)):
                initial = self.cycle(force_check=True)
            self.assertEqual(initial['status'], 'applied')
            self.assertGreater(initial['remainingFreshGold'], 0)
        projects = selector.eligible_projects()
        cases = selector.collect_gold_cases(projects)
        before = len(self.train_calls)
        args = (self.queue.root, self.now, projects, cases, boundary, after)
        if version == 'current':
            _interrupt_schedule_writer(*args)
        else:
            program = '''
import json, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning.context_learning import global_selector
Path(global_selector.__file__).resolve().relative_to(Path.cwd())
'''
            program += inspect.getsource(_interrupt_schedule_writer)
            program += '''
queue, *args = json.loads(sys.argv[1])
_interrupt_schedule_writer(Path(queue), *args)
'''
            self.v1117.run(program, json.dumps(args, default=str))
        if boundary == 1 and not after:
            self.assertEqual(self.queue.pending(), [])
            self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
        else:
            self.assertTrue(apply.read_schedule(self.selector)['reconcilePending'])
        if cadence:
            self.assertEqual(self.offer(), 'queued')
            self.assertEqual(self.dispatch()['runs'], 1)
            self.assertEqual(len(self.train_calls), before)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), before + 1)
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(len(cases),)])
        journal = apply.read_journal(self.selector)
        self.assertEqual((journal['phase'], journal['new_pointer']), ('activated', apply.read_pointer(self.selector)))
        self.assertFalse(self.timer_pass())
        self.assertEqual(self.queue.pending(), [])

    def test_wakes_survive_owner_stop_and_overflow_without_early_train(self):
        release_program = '''
import sys
from pathlib import Path
from unittest.mock import patch
from memvane.runtime import runtime_work
Path(runtime_work.__file__).resolve().relative_to(Path.cwd())
'''
        release_program += inspect.getsource(_write_wake_boundary)
        release_program += '''
root, target, now, due, boundary = sys.argv[1:]
_write_wake_boundary(Path(root), Path(target), float(now), float(due), boundary)
'''
        for version in ('current', 'v1.1.17'):
            for boundary in ('pending', 'running', 'overflow'):
                for early in (False, True):
                    with self.subTest(writer=version, boundary=boundary, early=early):
                        shutil.rmtree(self.selector)
                        self.selector = selector.global_root(create=True)
                        self.train_calls.clear()
                        queue_root = self.tmp / ('wake-' + version + '-' + boundary + '-' + str(early))
                        queue_root.mkdir(mode=0o700)
                        due = self.now + (10 if early else 0)
                        args = (queue_root, self.selector, self.now, due, boundary)
                        if version == 'current':
                            _write_wake_boundary(*args)
                        else:
                            self.v1117.run(release_program, *args)
                        self.queue = runtime_work.WakeQueue(queue_root, wall=lambda: self.now)
                        saved = runtime_work.snapshot_readonly(str(queue_root))
                        self.assertEqual(saved['status'], 'read')
                        if boundary == 'overflow':
                            retained, = saved['overflowRows']
                            self.assertEqual(retained['kind'], rules.WAKE_KIND)
                            def ack_filler(row):
                                self.assertEqual(row['kind'], 'laya-sync')
                                return True

                            with patch.object(runtime_work, 'MAX_WAKES', 2):
                                result = runtime_work.drain(self.queue, execute=ack_filler, ready=lambda: True,
                                                            wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)
                            self.assertEqual(result['runs'], 1)
                        else:
                            row, = saved['wakes']
                            self.assertEqual(row['status'], boundary)
                        offered, = self.queue.pending()
                        self.assertTrue(self.timer_pass())
                        self.assertEqual(self.queue.pending(), [offered])
                        self.assertEqual(self.dispatch()['runs'], 1)
                        if early:
                            self.assert_no_jobs_or_cycles()
                            self.assertEqual(self.train_calls, [])
                            self.assertEqual(self.queue.pending(), [])
                            self.assertEqual(self.dispatch_due(), 1)
                        self._assert_applied_once()
                        self.assertFalse(self.timer_pass())
                        self.assertEqual(self.queue.pending(), [])

    def test_scan_hold_advances_once_per_inventory_deferral(self):
        self._clear_scan()
        with patch.object(selector, 'eligible_projects', side_effect=ResourceDeferred('global_inventory_unverified')):
            self._handoff()
            steps = [min(60 * 2**n, rules.REARM_SECONDS) for n in range(13)]
            for expected in steps:
                self.assertEqual(self.dispatch_due(), 1)
                self.assertEqual(self.calls("SELECT obligation,backoff FROM global_wake_holds WHERE obligation='scan'"), [('scan', expected)])
                self._unread_handoff()
                self.assertTrue(self.timer_pass())
                self.assertEqual(self.queue.pending(), [])
            before = self.calls('SELECT until,backoff FROM global_wake_holds')
            self.advance(-3)
            self.assertTrue(self.timer_pass())
            corrected = self.calls('SELECT until,backoff FROM global_wake_holds')
            self.assertNotEqual(before, corrected)
            self.assertTrue(self.timer_pass())
            self.assertEqual(self.calls('SELECT until,backoff FROM global_wake_holds'), corrected)
            self.assertEqual(self.train_calls, [])
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_pending_index_demand_still_blocks_global_start(self):
        report = {**READY, 'observed_at_mono': self.tick}
        anchor_policy = selector.eligible_projects()[0]['policy']
        with self.coord.training(anchor_policy, report):
            self.coord.index_check(anchor_policy, report)
        self.assertTrue(self.coord.priority_work())
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch_due(), 1)
        self.assert_no_jobs_or_cycles()
        self.assertEqual(self.train_calls, [])
        self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_inventory_empty_settles_retry(self):
        self.assertEqual(self.cycle()['status'], 'applied')
        for version in ('current', 'v1.1.17'):
            with self.subTest(writer=version):
                if version == 'current':
                    error = ResourceDeferred('global_inventory_unverified')
                    with patch.object(selector, 'eligible_projects', side_effect=error):
                        self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
                else:
                    self.v1117.run('''
import sys
from pathlib import Path
from memvane.learning.context_learning import global_selector_apply
Path(global_selector_apply.__file__).resolve().relative_to(Path.cwd())
target, due = sys.argv[1:]
snapshot = global_selector_apply.write_schedule(Path(target), next_check=float(due))
assert snapshot['reconcilePending'] and snapshot['nextCheckAtEpoch'] == float(due)
''', self.selector, self.now)
                self.assertEqual(self.dispatch_due(), 1)
                self.assertEqual(self._schedule(), (False, None))
                self.assertFalse(self.timer_pass())
                self.assertEqual(self.queue.pending(), [])
                self.assertEqual(selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)['status'], 'no_new_gold')
                self.assertFalse(self.timer_pass())
                self._assert_applied_once()

    def test_old_ack_and_schedule_cas_keep_newer_same_second_intent(self):
        for version in ('current', 'v1.1.17'):
            with self.subTest(writer=version):
                shutil.rmtree(self.selector)
                self.selector = selector.global_root(create=True)
                self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
                self._cross_wake_settlement(version)

    def _cross_wake_settlement(self, version):
        claimed, = self.queue.pending()
        schedule = apply.read_schedule(self.selector)
        checks = []
        launched = len(self.train_calls)
        total = len(selector.collect_gold_cases(selector.eligible_projects()))

        def interleave(stage):
            if stage != 'activated':
                return
            with patch.object(selector_handoff, 'schedule_if_needed', return_value={'status': 'scheduled'}):
                self.add_gold()
            if version == 'v1.1.17':
                projects = selector.eligible_projects()
                cases = selector.collect_gold_cases(projects)
                self.v1117.run('''
import json, sys
from pathlib import Path
from unittest.mock import patch
from memvane.learning.context_learning import global_selector as writer
from memvane.runtime.runtime_work import WakeQueue
Path(writer.__file__).resolve().relative_to(Path.cwd())
root, now, projects, cases = json.loads(sys.argv[1])
queue = WakeQueue(Path(root), wall=lambda: now)
with patch.object(writer, 'eligible_projects', return_value=projects), \
     patch.object(writer, 'collect_gold_cases', return_value=cases):
    status = writer.handoff_from_project(Path(cases[0]['namespace_root']), Path(cases[0]['project_root']),
                                         now=now, queue=queue)
    assert status['status'] == 'global_selector_scheduled', status
''', json.dumps([str(self.queue.root), self.now, projects, cases], default=str))
            else:
                self.assertEqual(self._handoff()['status'], 'global_selector_scheduled')
            saved = apply.read_schedule(self.selector)
            self.assertGreater(saved['scheduleSeq'], schedule['scheduleSeq'])
            before, = self.queue.pending()
            self.assertEqual(self.queue.offer(rules.WAKE_KIND, str(self.selector), now=self.now), 'queued')
            after, = self.queue.pending()
            self.assertEqual({**before, 'revision': after['revision']}, after)
            self.assertNotEqual(before['revision'], after['revision'])
            checks.append((saved, after['revision']))

        self.assertEqual(self.dispatch(fault=interleave)['runs'], 1)
        (saved, revision), = checks
        self.assertEqual(apply.read_schedule(self.selector), saved)
        newer, = self.queue.pending()
        self.assertEqual(newer['revision'], revision)
        self.assertNotEqual(claimed['revision'], newer['revision'])
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(len(self.train_calls), launched + 2)
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(2,)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(total + 1,)])

    def test_index_probe_contention_defers_trainer_start_without_failure(self):
        report = {**READY, 'observed_at_mono': self.tick}
        policy = selector.eligible_projects()[0]['policy']
        with self.coord.training(policy, report):
            pass  # The real trainer gate leaves a lock inode for the next probe.
        lock = os.stat(self.coord.root / 'trainer.lock')
        flock = fcntl.flock
        attempts = []

        def at_probe(fd, operation):
            flock(fd, operation)
            if not attempts and os.path.samestat(os.fstat(fd), lock):
                attempts.append(None)
                attempts[-1] = self.cycle()

        for mode in ('query', 'cold'):
            with self.subTest(mode=mode), patch.object(fcntl, 'flock', side_effect=at_probe):
                attempts.clear()
                self.coord.index_check(policy, report, mode=mode)
                result, = attempts
                self.assertEqual((result['reason'], result['resources']['gate']), ('learning_compute_busy', 'trainer'))
                self.assert_no_jobs_or_cycles()
                self.assertEqual(self.train_calls, [])
                self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.dispatch_due(), 1)
        self._assert_applied_once()

    def test_account_runtime_arms_upgrade_scan_without_project_wake(self):
        from memvane.learning.tests.history import test_selector_historical_world_1118 as historical

        for boundary in ('before_scan', 'after_scan', 'before_request', 'after_request', 'before_sweep'):
            with self.subTest(boundary=boundary):
                historical.HistoricalApproval._run_historical_world(
                    self, 'startup:' + boundary, historical._CURRENT_REPLAY, stub=False, writer=self.v1117)
