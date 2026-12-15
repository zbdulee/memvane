"""Blocked, revoked and rearmed Selector batches through the durable product entry points."""

from functools import partial
from pathlib import Path
import json
import shutil
from unittest.mock import patch

from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.learning.tests.integration.test_global_selector import _RecordingTrainer
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import dataset, project_scope


DAY = 86400


class GlobalBlockedRecovery(GlobalWakeFixture):
    def _second_project_gold(self):
        self.add_second_project()
        self.capture_b()
        self.assertEqual(self.run_project(self.proj_b.root)['teacher']['outcomes'], ['gold'])
        return Path(self.proj_b.root).resolve()

    def _schedule(self):
        saved = apply.read_schedule(self.selector)
        return saved['reconcilePending'], saved['nextCheckAtEpoch']

    def _ticks(self, count, step=15):
        """Timer passes: (reconcile offered, dispatched runs) each ``step`` seconds."""
        seen = []
        for _ in range(count):
            self.advance(step)
            seen.append((self.timer_pass(), self.dispatch()['runs']))
        return seen

    def _run_due(self, limit):
        """Run every wake as it comes due; the number of runs until the queue is empty."""
        runs = 0
        while self.queue.pending():
            wake, = self.queue.pending()
            self.advance(max(0., wake['due'] - self.now))
            runs += self.dispatch()['runs']
            self.assertLessEqual(runs, limit)
        return runs

    def test_blocked_old_job_keeps_the_current_batch_obligation(self):
        old = self.release_receipt()
        self.add_gold()
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch(load_verifier=self.verifier(fail_prepare='prepare_failed'))['runs'], 1)
        self.assertEqual(self.ledger(), [(old, 'blocked', 1, 0)])
        self.assertEqual(self._schedule(), (True, self.now + rules.CHECK_INTERVAL_SECONDS))
        wake, = self.queue.pending()
        self.assertEqual(wake['due'], self.now + rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(len(self.train_calls), 0)
        self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.dispatch()['runs'], 1)
        rows = self.ledger()
        self.assertEqual((rows[0], rows[1][1], len(rows), len(self.train_calls)),
                         ((old, 'blocked', 1, 0), 'applied', 2, 1))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(2,)])
        self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))

    def test_only_a_blocked_batch_settles_idle(self):
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch(load_verifier=self.verifier(fail_prepare='prepare_failed'))['runs'], 1)
        self.assertEqual(self._schedule(), (False, None))
        self.assertEqual(selector.schedule_if_needed(now=self.now, queue=self.queue)['status'], 'no_new_gold')
        self.assertEqual((self._ticks(4), self.queue.pending(), len(self.train_calls)), ([(False, 0)] * 4, [], 1))

    def test_a_blocked_front_window_steps_to_the_next_batch(self):
        single = partial(rules.select_training_batch, maximum=1)
        self.add_gold()
        with patch.object(rules, 'select_training_batch', side_effect=single):
            self.assertEqual(self.offer(), 'queued')
            self.assertEqual(self.dispatch(load_verifier=self.verifier(fail_prepare='prepare_failed'))['runs'], 1)
            blocked, = self.ledger()
            self.assertEqual(blocked[1], 'blocked')
            self.assertEqual(self._schedule(), (True, self.now + rules.CHECK_INTERVAL_SECONDS))
            self.assertEqual(self._run_due(1), 1)
            rows = self.ledger()
            self.assertEqual(([row[1] for row in rows], len(self.train_calls)), (['blocked', 'applied'], 2))
            first, second = (json.loads(raw)['sourceRefs'] for raw, in self.calls('SELECT manifest FROM global_jobs ORDER BY rowid'))
            self.assertEqual((len(first), len(second)), (1, 1))
            self.assertNotEqual(first[0]['requestId'], second[0]['requestId'])
            # The blocked case stays fresh and never re-forms its blocked batch on its own.
            self.assertEqual(self._schedule(), (False, None))
            self.assertEqual(selector.schedule_if_needed(now=self.now, queue=self.queue)['status'], 'no_new_gold')
            self.assertEqual(len(self.train_calls), 2)

    def test_deleted_contributor_namespace_supersedes_after_one_confirmation(self):
        self._second_project_gold()
        receipt = self.release_receipt()
        shutil.rmtree(self.root_b)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(receipt, 'queued', 1, 0)], 0))
        self.assertEqual(self.calls('SELECT reason,retry_at FROM global_jobs'),
                         [('global_contributor_revoked', self.now + rules.CHECK_INTERVAL_SECONDS)])
        wake, = self.queue.pending()
        self.assertEqual((wake['reason'], wake['due']),
                         ('global_contributor_unverified', self.now + rules.CHECK_INTERVAL_SECONDS))
        self.assertEqual(self._run_due(1), 1)
        rows = self.ledger()
        self.assertEqual((rows[0], rows[1][1], len(self.train_calls)), ((receipt, 'superseded', 1, 0), 'applied', 1))
        self.assertEqual(self.calls('SELECT DISTINCT project_root FROM global_consumption'), [(str(self.project),)])
        self.assertEqual(self.queue.pending(), [])

    def test_a_contributor_back_within_the_confirmation_keeps_the_trained_candidate(self):
        moved = self._second_project_gold()
        receipt = self.release_receipt()
        away = moved.with_name(moved.name + '-unmounted')
        moved.rename(away)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(self.ledger(), [(receipt, 'queued', 1, 0)])
        away.rename(moved)
        self.assertEqual(self._run_due(1), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(receipt, 'applied', 1, 0)], 0))
        self.assertEqual(self.calls('SELECT count(DISTINCT project_root) FROM global_consumption'), [(2,)])

    def test_a_record_changing_during_the_read_holds_without_revoking(self):
        self._second_project_gold()
        receipt = self.release_receipt()
        real = dataset.read_private_json
        changing = []
        def racing(path):
            # A writer replaces B's scope record during every read of this pass.
            if Path(path).parent == self.root_b:
                changing.append(path)
                raise ValueError('input_changed')
            return real(path)
        self.assertTrue(self.timer_pass())
        with patch.object(project_scope, 'read_private_json', side_effect=racing):
            self.assertEqual(self.dispatch()['runs'], 1)
        wake, = self.queue.pending()
        self.assertEqual((wake['reason'], self.ledger(), len(self.train_calls)),
                         ('global_inventory_unverified', [(receipt, 'queued', 1, 0)], 0))
        self.assertGreaterEqual(len(changing), 1)
        self.assertEqual(self.calls('SELECT reason FROM global_jobs'), [(None,)])
        self.assertEqual(self._run_due(1), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(receipt, 'applied', 1, 0)], 0))

    def test_pending_journal_of_deleted_namespaces_settles_without_a_hold(self):
        with self.assertRaises(Interrupted):
            self.cycle(fault=self._stop_at('prepared'))
        self.assertEqual(apply.read_journal(self.selector)['phase'], 'prepared')
        shutil.rmtree(self.root)
        self.assertEqual(read.eligible_projects(strict=True), [])
        self.assertEqual(self.cycle()['status'], 'apply_blocked')
        self.assertEqual((self.ledger()[0][1], self._schedule()), ('blocked', (False, None)))
        self.assertEqual((self._ticks(4), self.queue.pending()), ([(False, 0)] * 4, []))

    def test_trainer_failure_block_is_rearmed_after_a_day(self):
        failing = lambda _: _RecordingTrainer(self.train_calls, fail=True)
        self.assertEqual(self.offer(), 'queued')
        for attempt in range(3):
            if attempt:self.advance(self.queue.pending()[0]['due'] - self.now)
            self.assertEqual(self.dispatch(trainer_factory=failing)['runs'], 1)
        job, = self.ledger()
        blocked_at = self.now
        self.assertEqual((job[1:], len(self.train_calls)), (('blocked', 3, 3), 3))
        self.assertEqual(self.calls('SELECT retry_at FROM global_jobs'), [(blocked_at + DAY,)])
        self.assertEqual((self._schedule(), self.queue.pending()), ((True, None), []))
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'blocked')
        # A day of 3-hour timer passes: no compute wake until the rearm is one interval away.
        for _ in range(DAY // rules.CHECK_INTERVAL_SECONDS - 2):
            self.advance(rules.CHECK_INTERVAL_SECONDS)
            self.assertEqual((recovery.reconcile_wake(self.queue, self.now), self.queue.pending()), (True, []))
        self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.timer_pass(), True)
        wake, = self.queue.pending()
        self.assertEqual(wake['due'], blocked_at + DAY)
        self.assertEqual(self._run_due(1), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job[0], 'applied', 4, 0)], 4))
        self.assertEqual(self.now, blocked_at + DAY)
        self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))

    def test_a_batch_out_of_attempts_stays_blocked(self):
        failing = lambda _: _RecordingTrainer(self.train_calls, fail=True)
        runs = 0
        with patch.object(rules, 'ATTEMPT_LIMIT', 6):
            self.assertEqual(self.offer(), 'queued')
            while len(self.train_calls) < 6:
                if not self.queue.pending():  # the rearm wait: model-free timer passes
                    self.advance(rules.CHECK_INTERVAL_SECONDS)
                    self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
                    continue
                wake, = self.queue.pending()
                self.advance(max(0., wake['due'] - self.now))
                runs += self.dispatch(trainer_factory=failing)['runs']
                self.assertLessEqual(runs, 6)
            job, = self.ledger()
            self.assertEqual(job[1:], ('blocked', 6, 3))
            self.assertEqual(self.calls('SELECT reason,retry_at FROM global_jobs'), [(rules.ATTEMPTS_EXHAUSTED, 0)])
            self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))
            self.advance(2 * DAY)
            self.assertEqual(self.offer(), 'queued')
            self.assertEqual(self.dispatch(trainer_factory=failing)['runs'], 1)
            self.assertEqual((self.ledger(), len(self.train_calls)), ([job], 6))

    def test_final_blocks_are_never_rearmed(self):
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch(load_verifier=self.verifier(fail_prepare='prepare_failed'))['runs'], 1)
        self.assertEqual(self.calls('SELECT status,retry_at FROM global_jobs'), [('blocked', 0)])
        self.advance(2 * DAY)
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.calls('SELECT status FROM global_jobs'), len(self.train_calls)), ([('blocked',)], 1))

    def test_deferred_job_of_a_deleted_project_closes_without_fresh_gold(self):
        job = self.release_job(self.now - 11000, ('resource', 'learning_deferred_resource'))
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'deferred_resource')
        shutil.rmtree(self.project)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger(), self.queue.pending()), ([(job, 'superseded', 1, 0)], []))
        self.assertEqual(selector.inspect_global_selector()['currentJob']['status'], 'superseded')
        self.assertEqual((self._schedule(), self._ticks(4)), ((False, None), [(False, 0)] * 4))

    def test_receipt_of_the_only_deleted_project_closes_after_one_confirmation(self):
        receipt = self.release_receipt()
        shutil.rmtree(self.project)
        self.assertEqual(read.eligible_projects(strict=True), [])
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(self.calls('SELECT status,reason,retry_at FROM global_jobs'),
                         [('queued', 'global_contributor_revoked', self.now + rules.CHECK_INTERVAL_SECONDS)])
        wake, = self.queue.pending()
        self.assertEqual((wake['reason'], wake['due']),
                         ('global_contributor_unverified', self.now + rules.CHECK_INTERVAL_SECONDS))
        self.assertEqual(self._run_due(1), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(receipt, 'superseded', 1, 0)], 0))
        self.assertEqual((self._schedule(), self.queue.pending()), ((False, None), []))
        self.assertEqual(self._ticks(4), [(False, 0)] * 4)

    def test_prepared_journal_of_a_deleted_namespace_holds_once_then_the_rest_trains(self):
        self._second_project_gold()
        self.assertEqual(self.offer(), 'queued')
        with self.assertRaises(Interrupted):
            self.cycle(fault=self._stop_at('prepared'))
        job, = self.ledger()
        self.assertEqual((apply.read_journal(self.selector)['phase'], len(self.train_calls)), ('prepared', 1))
        shutil.rmtree(self.root_b)
        self.add_gold()
        self.assertEqual(self.dispatch()['runs'], 1)
        wake, = self.queue.pending()
        self.assertEqual((wake['reason'], wake['due'], wake['attempts']),
                         ('global_contributor_unverified', self.now + rules.CHECK_INTERVAL_SECONDS, 0))
        self.assertEqual((self.ledger(), len(self.train_calls)), ([job], 1))
        self.assertEqual(self._run_due(1), 1)
        rows = self.ledger()
        self.assertEqual(([row[1] for row in rows], len(self.train_calls)), (['superseded', 'applied'], 2))
        self.assertEqual(apply.read_journal(self.selector)['phase'], 'activated')
        self.assertEqual(self.calls('SELECT DISTINCT project_root FROM global_consumption'), [(str(self.project),)])
        self.assertEqual(self.queue.pending(), [])

    def test_open_journal_beyond_the_inventory_bound_resumes_without_a_hold(self):
        self.assertEqual(self.offer(), 'queued')
        with self.assertRaises(Interrupted):
            self.cycle(fault=self._stop_at('prepared'))
        job, = self.ledger()
        for index in range(read.MAX_LIVE_SELECTION_DIRS):
            (self.root.parent / f'-filler-{index:04d}').mkdir(mode=0o700)
        self.assertEqual(read.eligible_projects(strict=True), [])
        self.assertEqual(self.cycle()['status'], 'applied')
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job[0], 'applied', 1, 0)], 1))
        self.assertEqual(apply.read_journal(self.selector)['phase'], 'activated')

    def test_deferred_job_of_a_deleted_contributor_closes_when_the_rest_is_consumed(self):
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        removed = self._second_project_gold()
        job = self.release_job(self.now - 11000, ('resource', 'learning_deferred_resource'))
        refs = json.loads(self.calls('SELECT manifest FROM global_jobs WHERE job_id=?', (job,))[0][0])['sourceRefs']
        self.assertEqual({ref['projectRoot'] for ref in refs}, {str(self.project), str(removed)})
        shutil.rmtree(removed)
        self.assertTrue(self.timer_pass())
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(self.calls('SELECT status FROM global_jobs WHERE job_id=?', (job,)), [('superseded',)])
        self.assertEqual((self._schedule(), self.queue.pending(), len(self.train_calls)), ((False, None), [], 1))
