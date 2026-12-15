"""The Selector's next wake through the durable product entry points: one calculation for every path."""

import json
import os
import shutil
from unittest.mock import patch

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.tests.integration.global_admission_fixture import (
    GlobalWakeFixture, Interrupted, RELEASE_JOB,
)
from memvane.learning.tests.integration.test_global_selector import _RecordingTrainer
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules


DAY = 86400
BACK = 20000  # a wall-clock step back of more than one check interval


class _Yielding:
    """A trainer that yields its turn for priority work: an expected deferral, not a failure."""

    def __init__(self, calls):
        self.calls = calls

    def call(self, mode, request, result_path, *, cwd):
        self.calls.append(request['artifact_path'])
        raise ResourceDeferred('trainer_failed:learning_yield')


class GlobalWakePlan(GlobalWakeFixture):
    def _schedule(self):
        saved = apply.read_schedule(self.selector)
        return saved['reconcilePending'], saved['nextCheckAtEpoch']

    def _drive(self, limit, **overrides):
        """Timer passes and due wakes until nothing is owed: the compute runs it took.

        Every wake the product leaves after a pass is due later than that pass (delay > 0).
        Without a wake, an owed obligation is a model-free wait: the next timer pass comes
        one check interval later.
        """
        runs = 0
        for _ in range(limit):
            owed = recovery.reconcile_wake(self.queue, self.now)
            rows = self.queue.pending()
            self.assertTrue(all(row['due'] > self.now for row in rows), rows)
            if not rows:
                if not owed:return runs
                self.advance(rules.CHECK_INTERVAL_SECONDS)
                continue
            self.advance(min(row['due'] for row in rows) - self.now)
            runs += self.dispatch(**overrides)['runs']
            self.assertTrue(all(row['due'] > self.now for row in self.queue.pending()), self.queue.pending())
        self.fail(f'not settled within {limit} passes: {self.ledger()} {self.queue.pending()}')

    def _block(self):
        failing = lambda _: _RecordingTrainer(self.train_calls, fail=True)
        self.assertEqual(self.offer(), 'queued')
        for attempt in range(3):
            if attempt:self.advance(self.queue.pending()[0]['due'] - self.now)
            self.assertEqual(self.dispatch(trainer_factory=failing)['runs'], 1)
        job, = self.ledger()
        self.assertEqual(job[1:], ('blocked', 3, 3))
        return job[0]

    def _second_project_gold(self):
        self.add_second_project()
        self.capture_b()
        self.assertEqual(self.run_project(self.proj_b.root)['teacher']['outcomes'], ['gold'])

    def test_a_day_old_block_of_a_deleted_project_settles_without_a_spin(self):
        job = self._block()
        shutil.rmtree(self.project)
        self.assertEqual(self._drive(12), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job, 'superseded', 3, 0)], 3))
        self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))

    def test_the_rearm_wait_runs_no_compute_pass_and_keeps_its_due(self):
        job = self._block()
        blocked_at = self.now
        self.assertEqual(self.queue.pending(), [])
        current = selector.inspect_global_selector()['currentJob']
        self.assertEqual((current['status'], current['resumeAt']),
                         ('blocked', rules.format_completed_at(blocked_at + DAY)))
        seq = apply.read_schedule(self.selector)['scheduleSeq']
        inventory = []
        real = selector.eligible_projects
        with patch.object(selector, 'eligible_projects', side_effect=lambda **k: inventory.append(1) or real(**k)):
            # Timer passes every 30 minutes for a day: model-free, no schedule rewrite.
            for _ in range(DAY // 1800 - 1):
                self.advance(1800)
                self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
                self.assertEqual(self.dispatch()['runs'], 0)
            self.assertEqual((inventory, apply.read_schedule(self.selector)['scheduleSeq']), ([], seq))
            self.assertEqual(self._schedule(), (True, None))
            wake, = self.queue.pending()
            self.assertEqual(wake['due'], blocked_at + DAY)
            self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job, 'applied', 4, 0)], 4))
        self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))

    def test_a_consumed_block_owes_no_wake(self):
        job = self._block()
        self.add_gold()
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch_due(), 1)
        rows = self.ledger()
        self.assertEqual((rows[0], rows[1][1]), ((job, 'blocked', 3, 3), 'applied'))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])
        self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))
        self.assertEqual(self._drive(4), 0)
        self.assertIsNone(selector.inspect_global_selector()['currentJob'].get('resumeAt'))

    def test_a_block_of_another_family_is_never_rearmed(self):
        project = read.eligible_projects()[0]
        batch, _ = rules.select_training_batch(read.collect_gold_cases([project]), set())
        refs, evidence, _job, _ = selector._batch_metadata(project, batch)
        other = 'f' * 64
        stale = rules.CYCLE_PREFIX + rules.sha256_json([other, evidence])[:20]
        self.released.run(RELEASE_JOB, json.dumps([str(self.selector), stale, other, refs, evidence,
                                                  project['view'], self.now, [['failure', 'trainer_failed']] * 3]))
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch_due(), 1)
        # The pass that trains the active family replaces the other family's block.
        self.assertEqual([row[1] for row in self.ledger()], ['superseded', 'applied'])
        self.advance(2 * DAY)
        self.assertEqual(self._drive(6), 0)
        self.assertEqual(self.calls('SELECT status,family FROM global_jobs WHERE job_id=?', (stale,)),
                         [('superseded', other)])
        self.assertEqual((len(self.train_calls), self.queue.pending()), (1, []))
        # With an active pointer, the timer owes another family's day-old block nothing: the scan
        # due alone sets the wake and the block stays as it is.
        late = rules.CYCLE_PREFIX + rules.sha256_json(['c' * 64, evidence])[:20]
        self.released.run(RELEASE_JOB, json.dumps([str(self.selector), late, 'c' * 64, refs, evidence,
                                                  project['view'], self.now, [['failure', 'trainer_failed']] * 3]))
        self.advance(DAY + 1)
        apply.write_schedule(self.selector, next_check=self.now + rules.CHECK_INTERVAL_SECONDS)
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        wake, = self.queue.pending()
        self.assertEqual(wake['due'], self.now + rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (late,)), [('blocked',)])

    def test_an_open_job_of_another_family_closes_in_the_next_pass(self):
        project = read.eligible_projects()[0]
        batch, _ = rules.select_training_batch(read.collect_gold_cases([project]), set())
        refs, evidence, _job, _ = selector._batch_metadata(project, batch)
        other = 'e' * 64
        stale = rules.CYCLE_PREFIX + rules.sha256_json([other, evidence])[:20]
        self.released.run(RELEASE_JOB, json.dumps([str(self.selector), stale, other, refs, evidence,
                                                  project['view'], self.now, [['resource', 'learning_deferred_resource']]]))
        self.assertEqual(self._drive(6), 1)
        self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (stale,)), [('superseded',)])
        self.assertEqual((len(self.train_calls), self._schedule(), self.queue.pending()), (1, (False, None), []))

    def test_a_superseded_job_rejects_its_open_journal(self):
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        self._second_project_gold()
        self.assertEqual(self.offer(), 'queued')
        with self.assertRaises(Interrupted):
            self.cycle(fault=self._stop_at('prepared'))
        job = self.ledger()[-1][0]
        self.assertEqual(apply.read_journal(self.selector)['phase'], 'prepared')
        shutil.rmtree(self.root_b)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(self._drive(6), 1)
        self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (job,)), [('superseded',)])
        journal = apply.read_journal(self.selector)
        self.assertEqual((journal['phase'], journal['cycle_id']), ('rejected', job))
        self.assertIsNone(selector.inspect_global_selector()['pending'])
        self.assertEqual(selector.rotation_membership(self.project)[1], set())
        self.assertEqual((len(self.train_calls), self._schedule(), self.queue.pending()), (2, (False, None), []))

    def test_a_receipt_past_the_inventory_bound_resumes(self):
        receipt = self.release_receipt()
        for index in range(read.MAX_LIVE_SELECTION_DIRS):
            (self.root.parent / f'-filler-{index:04d}').mkdir(mode=0o700)
        self.assertEqual(read.eligible_projects(strict=True), [])
        self.assertEqual(self._drive(6), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(receipt, 'applied', 1, 0)], 0))
        self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))

    def test_a_queued_job_past_the_inventory_bound_trains(self):
        job = self.release_job(self.now - 11000, ('resource', 'learning_deferred_resource'))
        for index in range(read.MAX_LIVE_SELECTION_DIRS):
            (self.root.parent / f'-filler-{index:04d}').mkdir(mode=0o700)
        self.assertEqual(self._drive(6), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job, 'applied', 2, 0)], 1))

    def _replaced_namespace(self, replace):
        self._second_project_gold()
        receipt = self.release_receipt()
        replace(self.root_b)
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self.calls('SELECT status,reason,retry_at FROM global_jobs'),
                         [('queued', recovery.REVOKED, self.now + rules.CHECK_INTERVAL_SECONDS)])
        wake, = self.queue.pending()
        self.assertEqual(wake['due'], self.now + rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self._drive(4), 1)
        rows = self.ledger()
        self.assertEqual((rows[0], rows[1][1], len(self.train_calls)), ((receipt, 'superseded', 1, 0), 'applied', 1))
        self.assertEqual(self.calls('SELECT DISTINCT project_root FROM global_consumption'), [(str(self.project),)])

    def test_a_file_at_a_contributor_namespace_is_a_revocation(self):
        def to_file(path):
            shutil.rmtree(path)
            path.write_text('not a namespace')
        self._replaced_namespace(to_file)

    def test_a_dangling_link_at_a_contributor_namespace_is_a_revocation(self):
        def to_link(path):
            shutil.rmtree(path)
            os.symlink(path.with_name('gone'), path)
        self._replaced_namespace(to_link)

    def test_a_link_to_a_real_namespace_is_a_revocation(self):
        def to_live_link(path):
            aside = path.with_name(path.name + '-moved')
            path.rename(aside)
            os.symlink(aside, path)
        self._replaced_namespace(to_live_link)

    def test_an_unreadable_contributor_namespace_is_a_revocation(self):
        def to_unreadable(path):
            path.chmod(0)
            self.addCleanup(path.chmod, 0o700)
        self._replaced_namespace(to_unreadable)

    def test_yields_do_not_spend_the_attempt_limit(self):
        failing = lambda _: _RecordingTrainer(self.train_calls, fail=True)
        yielded = []
        with patch.object(rules, 'ATTEMPT_LIMIT', 6):
            self.assertEqual(self.offer(), 'queued')
            for _ in range(3):
                self.assertEqual(self.dispatch_due(trainer_factory=lambda _: _Yielding(yielded)), 1)
            self.assertEqual(self.ledger()[0][1:], ('deferred_priority', 0, 0))
            for _ in range(3):
                self.assertEqual(self.dispatch_due(trainer_factory=failing), 1)
            job, = self.ledger()
            self.assertEqual((job[1:], len(yielded)), (('blocked', 3, 3), 3))
            self.assertEqual(self.calls('SELECT reason,retry_at FROM global_jobs'),
                             [('trainer_failed', self.now + DAY)])

    def test_a_v1116_block_out_of_attempts_is_never_rearmed(self):
        errors = [('resource', 'learning_deferred_resource')] * 27 + [('failure', 'trainer_failed')] * 3
        job = self.release_job(self.now, *errors)
        self.assertEqual(self.ledger(), [(job, 'blocked', 30, 3)])
        self.advance(2 * DAY)
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job, 'blocked', 30, 3)], 0))
        self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))

    def test_a_revocation_hold_after_the_clock_steps_back_waits_one_interval(self):
        self._second_project_gold()
        self.release_receipt()
        shutil.rmtree(self.root_b)
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        self.assertEqual(self.dispatch_due(), 1)
        self.now -= BACK
        held = self.cycle()
        self.assertEqual((held.reason, held.delay), ('global_contributor_unverified', rules.CHECK_INTERVAL_SECONDS))
        self.assertEqual(self.calls('SELECT retry_at FROM global_jobs'), [(self.now + rules.CHECK_INTERVAL_SECONDS,)])

    def test_a_rearm_after_the_clock_steps_back_waits_one_day(self):
        job = self._block()
        self.now -= BACK
        restart = self.now
        self.assertEqual(self._drive(12), 1)
        self.assertEqual((self.ledger(), self.now), ([(job, 'applied', 4, 0)], restart + DAY))
