"""Verify Selector admission through the durable product entry points."""

from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.learning.context_learning import case_rotation, global_selector as selector
from memvane.learning.context_learning import global_selector_handoff as selector_handoff
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import project_scope, shared_root, shared_run
from memvane.learning.tests.integration.test_global_selector import READY
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.runtime import api as runtime, runtime_work
from contextlib import closing, nullcontext
import fcntl
import json
import shutil
from pathlib import Path
import os
import sqlite3
from unittest.mock import patch


class GlobalHandoffRecovery(GlobalWakeFixture):
    def test_global_unrelated_family_does_not_block_verified_batch(self):
        anchor = read.eligible_projects()[0]['family']
        self.add_second_project()
        other = project_scope._envelope(self.root_b)
        project_b = self.proj_b.root
        self.capture_b()
        self.assertEqual(self.run_project(project_b)['teacher']['outcomes'], ['gold'])
        self.assertTrue((self.root_b/shared_root.DATABASE_NAME).is_file())
        policy_b = shared_root._policy(self.root_b)
        options = {'expires_at_unix_ms': other['expiresAtUnixMs'],
                   'not_before_unix_ms': other['cohort']['notBeforeUnixMs'],
                   'cohort_id': other['cohort']['id'], 'default_teacher': True}
        (self.root_b/project_scope.NAME).unlink()
        with patch.object(project_scope, '_model_identity', return_value='e'*64):
            proposal = project_scope.proposal(project_b, self.root_b, policy_b, **options)
            result = project_scope.activate(project_b, self.root_b, policy_b,
                        accepted_sha256=project_scope.proposal_sha256(proposal), **options)
        self.assertEqual(result['status'], 'activated')
        self.assertNotEqual(project_scope._envelope(self.root_b)['binding']['modelIdentitySha256'],
                            project_scope._envelope(self.root)['binding']['modelIdentitySha256'])
        policy = shared_root._policy
        unchecked = []
        def read_policy(root):
            if root == self.root_b:
                unchecked.append(root)
                raise OSError('unrelated family policy is unavailable')
            return policy(root)
        verification = selector.verify_contributors
        family = read._family_id(*[proposal['binding'][key] for key in
                                 ('modelIdentitySha256', 'baseArtifactSha256', 'modelInputView')])
        self.assertNotEqual(anchor, family)
        with patch.object(selector, '_target_family', return_value=anchor), \
                patch.object(shared_root, '_policy', side_effect=read_policy), \
                patch.object(selector, 'verify_contributors', wraps=verification) as verified:
            self.assertEqual(self.cycle()['status'], 'applied')
        sources = [ref['projectRoot'] for check in verified.call_args_list for ref in check.args[0]]
        self.assertEqual((set(sources), unchecked, len(self.train_calls)), ({str(self.project)}, [], 1))
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='superseded'"), [(0,)])
    def test_global_reconcile_coalesces_concurrent_offers_and_ack(self):
        self.assertEqual(self.offer(), 'queued')
        initial, = self.queue.pending()
        competing = []
        def reoffer(stage):
            if stage != 'trained':return
            self.assertTrue(self.timer_pass())
            active, = self.queue.pending()
            self.assertEqual(active['revision'], initial['revision'])
            self.queue.offer(rules.WAKE_KIND, str(self.selector), now=self.now, delay=30)
            competing.extend(self.queue.pending())
        self.assertEqual(self.dispatch(fault=reoffer)['runs'], 1)
        remaining, = self.queue.pending()
        self.assertEqual((remaining['revision'], remaining['due']), (competing[0]['revision'], competing[0]['due']))
        self.assertGreater(remaining['revision'], initial['revision'])
        self.advance(30)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.train_calls), self.queue.pending()), (1, []))

    def test_global_timer_reconciles_without_bypassing_dispatch_preflight(self):
        self.assertTrue(self.timer_pass())
        self.assertEqual(len(self.queue.pending()), 1)
        sampled = lambda: {**READY, 'observed_at_mono': self.tick, 'load_per_cpu': 1.5}
        def wait(seconds):self.advance(seconds)
        with patch.object(runtime_work, 'Coordinator', return_value=self.coord), \
                patch.object(runtime_work, 'sample', side_effect=sampled):
            refused = runtime_work.drain(self.queue, execute=lambda _: self.fail('dispatch on high load'),
                clock=lambda:self.tick, wall=lambda:self.now, sleep=wait, max_seconds=5)
        self.assertEqual((refused['runs'], len(self.train_calls), len(self.verify_calls), len(self.queue.pending())),
                         (0, 0, 0, 1))
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.train_calls), len(self.queue.pending())), (1, 0))

    def test_global_nested_case_and_config_reads_fail_retryably(self):
        from memvane.learning.context_learning import learning_db
        self.assertEqual(self.offer(), 'queued')
        # Each transient read stop is ACKed and the scan due it leaves is held one retry.
        with patch.object(learning_db, 'read_database', side_effect=sqlite3.OperationalError('locked')):
            self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.queue.pending(), self.ledger_due(), len(self.train_calls)), ([], self.now + 60, 0))
        with patch.object(shared_root, '_current_config', side_effect=OSError('temporarily unavailable')):
            self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.queue.pending(), self.ledger_due(), len(self.train_calls)), ([], self.now + 120, 0))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.train_calls), self.queue.pending()), (1, []))

    def test_global_obsolete_deferred_jobs_close_before_first_activation(self):
        old = self.release_job(self.now-14000, ('resource', 'learning_deferred_resource'))
        self.add_gold()
        with self.assertRaises(Interrupted):self.cycle(fault=self._stop_at('trained'))
        former, latest = self.ledger()
        self.assertEqual((former, latest[1:]), ((old, 'superseded', 1, 0), ('trained', 1, 0)))
        self.assertIsNone(apply.read_pointer(self.selector))
        self.assertEqual((len(self.train_calls), self.calls('SELECT count(*) FROM global_consumption')), (1, [(0,)]))

    def test_global_transient_preflight_never_advances_three_hour_cadence(self):
        job_id = self.release_job(self.now-10801, ('resource', 'learning_deferred_resource'))
        self.assertTrue(self.timer_pass())
        (_, attempts, failures), = self.calls('SELECT retry_at,attempts,failures FROM global_jobs')
        self.assertEqual(self.dispatch(resource_probe=lambda _: {
            **READY,'observed_at_mono':self.tick,'available_mib':3788})['runs'], 1)
        # The job keeps its attempts and failures and takes the memory wait, never the 3-hour cadence;
        # the wait is the ledger's due, and the queue holds no future wake.
        self.assertEqual((self.queue.pending(), self.ledger_due(), self.calls('SELECT retry_at,attempts,failures FROM global_jobs')),
                         ([], self.now + 300, [(self.now+300, attempts, failures)]))
        self.assertEqual((len(self.train_calls), len(self.verify_calls)), (0, 0))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((len(self.train_calls), self.ledger()), (1, [(job_id, 'applied', 2, 0)]))

    def test_global_rotation_skips_deletion_on_retryable_read_failure(self):
        self.release_job(self.now-11000, ('resource', 'learning_deferred_resource'))
        grant = project_scope._envelope(self.root)
        before = selector.rotation_membership(self.project)
        with patch.object(case_rotation, 'ROTATE_LIMIT', 0):
            with closing(sqlite3.connect(self.selector/rules.DATABASE_NAME)) as db:
                db.execute('PRAGMA busy_timeout=0')
                db.execute('BEGIN EXCLUSIVE')
                result = case_rotation.rotate_quietly(self.root, self.project, grant)
                self.assertEqual((result['status'], result['count']), ('rotation_deferred', 0))
            restored = case_rotation.rotate_quietly(self.root, self.project, grant)
        self.assertEqual(restored['status'], 'nothing_closed')
        self.assertEqual(restored['count'], 0)
        self.assertEqual(selector.rotation_membership(self.project), before)

    def test_global_metadata_contention_retries_without_losing_wake(self):
        # New gold not yet handed off: its handoff meets the held schedule lock.
        with patch.object(selector_handoff, 'schedule_if_needed', return_value={'status': 'scheduled', 'freshGold': 1}):
            self.add_gold()
        fd = runtime.coordination_lock(self.selector/'global-schedule.lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = apply.read_schedule(self.selector)
            result = selector_handoff.handoff_from_project(self.root, self.project, now=self.now, queue=self.queue)
            self.assertEqual((result['status'], result['global']['reason']), ('deferred_resource', 'global_schedule_busy'))
            self.assertEqual((apply.read_schedule(self.selector), self.queue.pending()), (before, []))
        finally:
            os.close(fd)
        self.assertEqual(selector_handoff.handoff_from_project(self.root, self.project,
                         now=self.now, queue=self.queue)['status'], 'global_selector_scheduled')
        self.assertEqual(len(self.queue.pending()), 1)

    def test_post_activation_empty_scan_preserves_newer_handoff(self):
        self.assertEqual(self.offer(), 'queued')
        original = selector.collect_gold_cases
        published = []
        def scan(*args, **kwargs):
            cases = original(*args, **kwargs)
            rows = self.ledger()
            if rows and rows[0][1] == 'applied':
                published.append(apply.write_schedule(self.selector, next_check=self.now))
                self.offer(delay=60)
            return cases
        with patch.object(selector, 'collect_gold_cases', side_effect=scan):
            self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(published), apply.read_schedule(self.selector)), (1, published[0]))
        self.assertEqual((len(self.queue.pending()), self.calls('SELECT count(*) FROM global_consumption')), (1, [(1,)]))
        self.advance(60)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.train_calls), self.queue.pending()), (1, []))

    def test_idle_timer_cannot_clear_incomplete_activation_followup(self):
        completed = []
        def stop(*_args, **_kwargs):
            before = apply.read_schedule(self.selector)
            self.assertTrue(self.timer_pass())
            self.assertEqual((apply.read_schedule(self.selector), self.queue.pending()), (before, []))
            completed.extend(self.calls('SELECT count(*) FROM global_consumption'))
            raise Interrupted()
        with patch.object(selector, '_finish_schedule', side_effect=stop):
            with self.assertRaises(Interrupted):self.cycle()
        self.assertEqual(completed, [(1,)])
        self.assertTrue(self.timer_pass())
        self.assertEqual(len(self.queue.pending()), 1)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.train_calls), self.calls('SELECT count(*) FROM global_consumption')), (1, [(1,)]))
        self.assertIsNone(apply.read_schedule(self.selector)['nextCheckAtEpoch'])

    def test_project_global_handoff_propagates_transient_inventory(self):
        import errno
        def schedule_busy():
            fd = runtime.coordination_lock(self.selector/'global-schedule.lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        causes = (
            ('global_inventory_unverified', lambda: patch.object(read, '_verified_namespace',
                                                                 side_effect=OSError(errno.EIO, 'io'))),
            ('global_gold_unverified', lambda: patch.object(read, '_open_project_db',
                                                            side_effect=sqlite3.OperationalError('database is locked'))),
            ('global_schedule_busy', None),
        )
        for reason, fault in causes:
            with self.subTest(reason=reason):
                gold = len(read.collect_gold_cases(read.eligible_projects(strict=True)))
                fd = schedule_busy() if fault is None else None
                try:
                    with (fault() if fault else nullcontext()):
                        result = self.add_gold()
                        expected = ('deferred_resource', 60) if fd is not None else ('global_selector_scheduled', None)
                        self.assertEqual(result['teacher']['outcomes'], ['gold'])
                        self.assertEqual((result['cycle']['status'], result['cycle'].get('retryInSeconds')), expected)
                        # The training-only retry repeats the handoff without another Teacher call.
                        again = shared_run.run_training_pending(self.root, self.project)
                        self.assertEqual((again['status'], again.get('retryInSeconds')), expected)
                        if fd is None:
                            self.assertTrue(apply.read_schedule(self.selector)['reconcilePending'])
                finally:
                    if fd is not None:os.close(fd)
                self.assertEqual(len(read.collect_gold_cases(read.eligible_projects(strict=True))), gold + 1)
                self.assertEqual((self.queue.pending(), len(self.train_calls)), ([], 0))
                requested = []
                offer = selector.wake.offer
                with patch.object(selector.wake, 'offer', side_effect=lambda root, **options: (
                        requested.append(root), offer(root, queue=self.queue))[1]):
                    resumed = shared_run.run_training_pending(self.root, self.project)
                self.assertEqual(resumed['status'], 'global_selector_scheduled')
                self.assertEqual((requested, len(self.queue.pending()), len(self.train_calls)), ([self.selector], 1, 0))
                discarded = runtime_work.drain(self.queue, execute=lambda row: True, ready=lambda: True,
                                               wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)
                self.assertEqual(discarded['runs'], 1)

    def _second_project_gold(self):
        self.add_second_project()
        self.capture_b()
        self.assertEqual(self.run_project(self.proj_b.root)['teacher']['outcomes'], ['gold'])
        return Path(self.proj_b.root).resolve()

    def _assert_remaining_project_trains(self):
        self.assertEqual(selector_handoff.handoff_from_project(self.root, self.project, now=self.now,
                                                       queue=self.queue)['status'], 'global_selector_scheduled')
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.queue.pending(), len(self.train_calls)), ([], 1))
        trained = {ref.rsplit(':', 1)[-1] for call in self.train_calls for ref in call['request_ids']}
        self.assertEqual(trained, {case['request_id'] for case in read.collect_gold_cases(read.eligible_projects(strict=True))})
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(1,)])

    def test_global_deleted_project_is_excluded_without_permanent_hold(self):
        removed = self._second_project_gold()
        shutil.rmtree(removed)
        self.assertEqual([item['project'] for item in read.eligible_projects(strict=True)], [self.project])
        self._assert_remaining_project_trains()

    def test_global_expired_grant_is_excluded_without_permanent_hold(self):
        self._second_project_gold()
        require = project_scope.require
        def expire(root, *args, **kwargs):
            if Path(root).resolve() == self.root_b.resolve():raise ValueError('project_scope_expired')
            return require(root, *args, **kwargs)
        with patch.object(project_scope, 'require', side_effect=expire):
            self.assertEqual([item['project'] for item in read.eligible_projects(strict=True)], [self.project])
            self._assert_remaining_project_trains()

    def test_global_inventory_over_cap_is_truncated_without_permanent_hold(self):
        parent = self.root.parent
        for index in range(read.MAX_LIVE_SELECTION_DIRS):
            (parent / f'zz-unrelated-{index:04d}').mkdir(mode=0o700)
        self.assertEqual([item['project'] for item in read.eligible_projects(strict=True)], [self.project])
        self._assert_remaining_project_trains()

    def test_global_receipt_beyond_the_inventory_bound_still_resumes(self):
        self._second_project_gold()
        receipt = self.release_receipt()
        refs = {ref['projectRoot'] for ref in json.loads(self.calls('SELECT manifest FROM global_jobs')[0][0])['sourceRefs']}
        self.assertEqual(refs, {str(self.project), str(Path(self.proj_b.root).resolve())})
        first, last = sorted((self.root, self.root_b), key=lambda path: path.name)
        for index in range(read.MAX_LIVE_SELECTION_DIRS - 1):
            (first.parent / f'{first.name}-filler-{index:04d}').mkdir(mode=0o700)
        self.assertEqual(len(read.eligible_projects(strict=True)), 1)
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger()[0][:2], len(self.train_calls)), ((receipt, 'applied'), 0))
        self.assertEqual(self.calls('SELECT count(DISTINCT project_root) FROM global_consumption'), [(2,)])

    def test_global_one_locked_namespace_holds_the_batch_without_a_partial_job(self):
        self._second_project_gold()
        locked = {item['ns_root'] for item in read.eligible_projects(strict=True) if item['project'] != self.project}
        self.assertEqual(len(locked), 1)
        real = read._open_project_db
        def busy(ns_root):
            if Path(ns_root) in {Path(root) for root in locked}:
                raise sqlite3.OperationalError('database is locked')
            return real(ns_root)
        self.assertEqual(self.offer(), 'queued')
        with patch.object(read, '_open_project_db', side_effect=busy):
            self.assertEqual(self.dispatch()['runs'], 1)
        # The wake is ACKed; the scan due the pass left owed is held one retry.
        self.assertEqual((self.queue.pending(), self.ledger_due(), self.ledger(), len(self.train_calls)),
                         ([], self.now + 60, [], 0))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.queue.pending(), len(self.train_calls)), ([], 1))
        self.assertEqual(self.calls('SELECT count(DISTINCT project_root) FROM global_consumption'), [(2,)])
