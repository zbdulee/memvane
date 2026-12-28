"""The global Selector's periodic check: the ledger is the one due and the queue holds run-now wakes only.

Rows come from the current writer or the v1.1.16 writer, as each test names; clocks are injected,
never read from the wall. R07 and R08 call ``settle_pass`` directly (no handler, no pass); the
others run the real check, the runtime drain and the handler.
"""
from __future__ import annotations

import json
from unittest.mock import patch

from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_handoff as selector_handoff
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import global_selector_wake as wake
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, RELEASE_JOB
from memvane.learning.tests.integration.test_global_selector import READY, _RecordingTrainer
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.runtime import runtime_work

FAILURE = ('failure', 'trainer_failed')
DAY = rules.REARM_SECONDS

RELEASED_DELAYED_WAKE = '''
import sys
from pathlib import Path
from memvane.runtime.runtime_work import WakeQueue
queue_root, target, now, delay = sys.argv[1:]
assert WakeQueue(Path(queue_root)).offer('global-selector', target, now=float(now), delay=int(delay)) == 'queued'
'''


class GlobalResync(GlobalWakeFixture):
    def _gold_handed_off(self):
        """One new gold case through the real Teacher, then its handoff into this queue."""
        with patch.object(selector_handoff, 'schedule_if_needed', return_value={'status': 'scheduled', 'freshGold': 1}):
            self.add_gold()
        return selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)

    def _failing(self):
        return lambda _: _RecordingTrainer(self.train_calls, fail=True)

    def _counted_passes(self):
        """Count the compute passes the handler starts."""
        passes = []
        real = selector.run_cycle
        def counted(**kw):
            passes.append(1)
            return real(**kw)
        return passes, patch.object(selector, 'run_cycle', side_effect=counted)

    def _timer(self, max_seconds=60.):
        """The real timer loop: each sleep wakes 50 ms late; ``wake_once`` dispatches one wake."""
        runs = []
        def wake_once(_queue):
            runs.append(self.dispatch()['runs'])
        with patch.object(runtime_work, '_uninstalled', return_value=False), \
                patch.object(runtime_work.BACKGROUND_BUNDLE, 'intact', return_value=True), \
                patch.object(runtime_work.BACKGROUND_BUNDLE, 'preferred_background', return_value=True):
            result = runtime_work.timer(self.queue, wake_once=wake_once, reconcile=recovery.reconcile_wake,
                                        wall=lambda: self.now, clock=lambda: self.tick,
                                        sleep=lambda delay: self.advance(delay + .05), max_seconds=max_seconds)
        return result, runs

    # R01 P1-1: a released queued job with an empty queue dispatches once under a late-waking timer.
    def test_r01_late_timer_dispatches_a_released_queued_job_once(self):
        job = self.release_job(self.now - 100, None)
        self.assertEqual((self.ledger(), self.queue.pending()), ([(job, 'queued', 1, 0)], []))
        result, runs = self._timer()
        self.assertEqual((result, runs), ('empty', [1]))
        self.assertEqual((self.ledger(), len(self.train_calls), self.queue.pending()), ([(job, 'applied', 2, 0)], 1, []))

    # R02 P1-1: an apply journal the current writer left prepared (stopped at ``pointer_written``): the
    # late-waking timer dispatches it once and it activates. The final job row and queue are not asserted.
    def test_r02_late_timer_dispatches_an_open_journal_once(self):
        with self.assertRaises(BaseException):
            self.cycle(fault=self._stop_at('pointer_written'))
        journal = apply.read_journal(self.selector)
        self.assertEqual((journal['phase'], self.queue.pending()), ('prepared', []))
        result, runs = self._timer()
        self.assertEqual((result, runs), ('empty', [1]))
        self.assertEqual((apply.read_journal(self.selector)['phase'], len(self.train_calls)), ('activated', 1))

    # R03 P2-1: a run-now wake ahead of a job's retry starts a pass that only waits on that retry; new gold
    # handed off during that pass leaves a new revision due now, which trains next.
    def test_r03_new_gold_during_a_waiting_pass_runs_next(self):
        self.offer()
        self.assertEqual(self.dispatch_due(trainer_factory=self._failing()), 1)
        retry_at = self.ledger_due()
        self.assertGreater(retry_at - self.now, 10000)
        self.advance(600)
        self.offer()
        real = selector.collect_gold_cases
        handed = []
        def scan(*args, **kwargs):
            cases = real(*args, **kwargs)
            if not handed:
                handed.append(None)
                handed[0] = self._gold_handed_off()['status']
            return cases
        with patch.object(selector, 'collect_gold_cases', side_effect=scan):
            self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((handed, len(self.train_calls)), (['scheduled'], 1))
        row, = self.queue.pending()
        self.assertEqual((row['due'], row['attempts'], row['reason']), (self.now, 0, None))
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.train_calls), self.ledger()[-1][1]), (2, 'applied'))

    # R04 P2-2: with ``MAX_WAKES=1`` (the filler goes to overflow too) and the schedule read mocked so the
    # handoff sees a new generation, its overflow wake is promoted run-now and the check keeps it there.
    def test_r04_overflow_new_gold_runs_at_promotion(self):
        self.release_job(self.now, FAILURE)
        self.add_gold()
        with self.queue.connect() as db:
            db.execute('DELETE FROM wakes')
        with patch.object(runtime_work, 'MAX_WAKES', 1):
            self.queue.offer('laya-sync', '/synthetic/filler', now=self.now, delay=3600)
            with patch.object(selector, '_read_schedule', return_value=None):
                scheduled = selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)
            self.assertEqual(scheduled['wake'], 'retained')
        promoted, = [row for row in self.queue.pending() if row['kind'] == rules.WAKE_KIND]
        self.assertEqual((promoted['due'], promoted['reason']), (self.now, None))
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        row, = [row for row in self.queue.pending() if row['kind'] == rules.WAKE_KIND]
        self.assertEqual((row['due'], row['revision']), (promoted['due'], promoted['revision']))
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.train_calls), self.ledger()[-1][1]), (1, 'applied'))

    # R05 P2-3: the same gold handed off again offers nothing; one new case offers once.
    def test_r05_same_gold_handoffs_offer_nothing(self):
        self.offer()
        self.assertEqual(self.dispatch_due(trainer_factory=self._failing()), 1)
        saved = self.ledger()
        for _ in range(4):
            result = selector_handoff.schedule_if_needed(now=self.now, queue=self.queue)
            self.assertEqual((result['status'], result['input']), ('scheduled', 'unchanged'))
            self.assertEqual(self.queue.pending(), [])
        self.assertEqual((self.ledger(), len(self.train_calls)), (saved, 1))
        self.assertEqual(self._gold_handed_off()['status'], 'scheduled')
        row, = self.queue.pending()
        self.assertEqual(row['due'], self.now)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(len(self.train_calls), 2)

    # R06 P2-4: with no job yet, a slow preflight veto records one scan due from the probe's end; the wake
    # runs at it. A veto over an existing job is not driven here.
    def test_r06_slow_preflight_leaves_one_ledger_due(self):
        self.offer()
        start = self.now
        def slow(_policy):
            self.advance(17)
            return {**READY, 'observed_at_mono': self.tick, 'available_mib': 0}
        with patch.object(selector.time, 'time', side_effect=lambda: self.now):
            self.assertEqual(self.dispatch(now=None, resource_probe=slow)['runs'], 1)
        self.assertEqual((self.train_calls, self.ledger(), self.queue.pending()), ([], [], []))
        self.assertEqual(apply.read_schedule(self.selector)['nextCheckAtEpoch'], start + 17 + 300)
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        self.assertEqual((self.queue.pending(), self.ledger_due()), ([], start + 317))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.now, len(self.train_calls)), (start + 317, 1))

    # R07 P2-5: holds written by direct ``settle_pass`` calls; after the wall steps back two days the check
    # sets the day-long hold once to a day from then, and the wake dispatches at that end.
    def test_r07_rollback_sets_the_hold_once(self):
        job = self.release_job(self.now - 60, None)
        family = selector._target_family(self.selector, strict=True)
        backoffs = []
        for index in range(13):
            # Each pass ends with the job still due once the previous hold has run out.
            backoffs.append(wake.settle_pass(self.selector, self.now, family=family) - self.now)
            if index < 12:self.advance(backoffs[-1])
        self.assertEqual(backoffs[:4] + backoffs[-1:], [60, 120, 240, 480, DAY])
        self.now -= 2 * DAY
        target = self.now + DAY
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        self.assertEqual(self.calls('SELECT until FROM global_wake_holds'), [(target,)])
        self.advance(DAY - 1)
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        self.assertEqual((self.queue.pending(), self.calls('SELECT until FROM global_wake_holds')), ([], [(target,)]))
        self.advance(1)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(job, 'applied', 2, 0)], 1))

    # R08 R5: direct ``settle_pass`` calls hold a due job 60 s, doubling while its state holds; a changed
    # state starts again at 60 s. No handler or pass runs.
    def test_r08_hold_doubles_while_the_state_holds_and_resets_on_change(self):
        job = self.release_job(self.now - 60, None)
        family = selector._target_family(self.selector, strict=True)
        seen = []
        for _ in range(3):
            seen.append(wake.settle_pass(self.selector, self.now, family=family) - self.now)
            # A second settle inside the hold keeps it: only a pass after the hold doubles it.
            self.assertEqual(wake.settle_pass(self.selector, self.now, family=family) - self.now, seen[-1])
            self.advance(seen[-1])
        self.assertEqual(seen, [60, 120, 240])
        self.assertEqual(wake.settle_pass(self.selector, self.now, family=family) - self.now, 480)
        selector._record_train_error(self.selector, job, ResourceDeferred('learning_deferred_resource'), self.now - 10800)
        self.assertEqual(self.ledger()[0][1], 'deferred_resource')
        self.assertEqual(wake.settle_pass(self.selector, self.now, family=family) - self.now, 60)

    # R09 R5: passes that change nothing run at the hold's doubling pace, never every check.
    def test_r09_passes_without_progress_back_off(self):
        self.release_job(self.now - 60, None)
        gaps, last = [], self.now
        with patch.object(selector, '_execute_cycle_locked', return_value={'status': 'no_progress'}):
            for _ in range(5):
                self.assertEqual(self.dispatch_due(), 1)
                gaps.append(self.now - last)
                last = self.now
        self.assertEqual(gaps, [0, 60, 120, 240, 480])
        self.assertEqual(self.train_calls, [])

    # R10 P3-1: with no pointer and every project past the bound, the pass rearms only the family
    # of the block whose contributor it verifies; the other family's block keeps its failures.
    def test_r10_out_of_bound_first_family_keeps_the_other_familys_failures(self):
        good = self.release_job(self.now - DAY - 10, *[FAILURE] * 3)
        project = read.eligible_projects()[0]
        batch, _ = rules.select_training_batch(read.collect_gold_cases([project]), set())
        refs, evidence, _, _ = selector._batch_metadata(project, batch)
        other = 'f' * 64
        stale = rules.CYCLE_PREFIX + rules.sha256_json([other, evidence])[:20]
        self.released.run(RELEASE_JOB, json.dumps([str(self.selector), stale, other, refs, evidence, project['view'],
                                                   self.now - DAY - 2, [list(FAILURE)] * 3]))
        for index in range(read.MAX_LIVE_SELECTION_DIRS):
            (project['ns_root'].parent / f'!bound-{index:03}').mkdir(mode=0o700)
        self.assertIsNone(apply.read_pointer(self.selector))
        self.assertEqual(read.eligible_projects(), [])
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self.ledger(), [(good, 'applied', 4, 0), (stale, 'superseded', 3, 3)])
        self.assertEqual(len(self.train_calls), 1)

    # R11 R7/P3-2: a v1.1.16 delayed wake ahead of the ledger's due is ACKed with no pass and not offered again.
    def test_r11_released_early_delayed_wake_is_acked_without_a_pass(self):
        job = self.release_job(self.now, *[FAILURE] * 3)
        # The scan the project handoff left is settled: the block's rearm is the only due.
        apply.write_schedule(self.selector, complete_scan_seq=apply.read_schedule(self.selector)['scheduleSeq'])
        self.released.run(RELEASED_DELAYED_WAKE, self.queue.root, self.selector, self.now, 1)
        row, = self.queue.pending()
        self.assertEqual((row['due'], row['reason']), (self.now + 1, recovery.RELEASED_DELAY_REASON))
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        self.assertEqual(self.queue.pending(), [row])
        self.advance(1)
        ledger = (self.selector / rules.DATABASE_NAME).read_bytes()
        passes, counting = self._counted_passes()
        with counting, patch.object(selector.time, 'time', side_effect=lambda: self.now):
            self.assertEqual(runtime_work.drain(self.queue, execute=selector.run_wake, ready=lambda: True,
                                                wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)['runs'], 1)
        self.assertEqual((passes, self.train_calls, self.queue.pending()), ([], [], []))
        # The ACK decision only reads the ledger.
        self.assertEqual((self.selector / rules.DATABASE_NAME).read_bytes(), ledger)
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        self.assertEqual((self.queue.pending(), self.ledger(), self.ledger_due()),
                         ([], [(job, 'blocked', 3, 3)], self.now - 1 + DAY))

    # R12 R7: a v1.1.16 delayed wake still ahead when the ledger falls due is pulled to now by the check.
    def test_r12_released_late_delayed_wake_is_pulled_to_the_ledger_due(self):
        job = self.release_job(self.now - DAY - 10, *[FAILURE] * 3)
        self.released.run(RELEASED_DELAYED_WAKE, self.queue.root, self.selector, self.now, 3000)
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        row, = self.queue.pending()
        self.assertEqual((row['due'], row['reason']), (self.now, None))
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger(), len(self.train_calls), self.queue.pending()), ([(job, 'applied', 4, 0)], 1, []))

    # R13 R2: before an open job's retry due the check offers nothing and loads no Selector pass; at the
    # due it offers one run-now row. A new handoff before the due and the dispatch after it are not driven.
    def test_r13_the_check_before_the_due_offers_nothing(self):
        self.offer()
        self.assertEqual(self.dispatch_due(trainer_factory=self._failing()), 1)
        due = self.ledger_due()
        passes, counting = self._counted_passes()
        with counting:
            for step in (1, due - self.now - 3, 1):
                self.advance(step)
                self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
                self.assertEqual(self.queue.pending(), [])
        self.assertEqual((passes, self.now), ([], due - 1))
        self.advance(1)
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        row, = self.queue.pending()
        self.assertEqual((row['due'], row['reason']), (due, None))

    def _overlap(self, *latest_errors):
        """An open released job beside a later released block over the batch that covers it."""
        old = self.release_job(self.now - 100000, ('resource', 'learning_deferred_resource'))
        self.add_gold()
        latest = self.release_job(self.now, *latest_errors)
        self.assertNotEqual(old, latest)
        return old, latest

    # R14 r4 P1-1: a resumable block over the open row's batch closes the open row in one pass.
    def test_r14_resumable_overlap_closes_in_one_pass(self):
        old, latest = self._overlap(*[FAILURE] * 3)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger(), self.train_calls, self.queue.pending()),
                         ([(old, 'superseded', 1, 0), (latest, 'blocked', 3, 3)], [], []))
        rearm, = self.calls('SELECT updated_at FROM global_jobs WHERE job_id=?', (latest,))
        self.assertEqual(self.ledger_due(), rearm[0] + DAY)

    # R15 r4 P1-1: a final block (attempts spent) over the open row's batch, two days on.
    def test_r15_final_overlap_closes_and_owes_nothing(self):
        old, latest = self._overlap(*[('resource', 'learning_deferred_resource')] * 27, *[FAILURE] * 3)
        self.advance(2 * DAY)
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual((self.ledger(), self.train_calls, self.queue.pending()),
                         ([(old, 'superseded', 1, 0), (latest, 'blocked', 30, 3)], [], []))
        self.assertIsNone(self.ledger_due())

    # R16 r4 P2-2: a live trainer that fails slowly over three passes; the first and third errors are stamped
    # at the trainer's end with no queued wake, and the block's rearm is the ledger's due. The second
    # error's row is recorded but not asserted.
    def test_r16_trainer_errors_are_stamped_at_the_trainer_end(self):
        test = self

        class SlowFailure:
            def call(self, mode, request, result_path, *, cwd):
                test.now += 600
                raise ValueError('trainer_failed')

        self.offer()
        seen = []
        for _ in range(3):
            with patch.object(selector.time, 'time', side_effect=lambda: self.now):
                self.assertEqual(self.dispatch_due(now=None, trainer_factory=lambda _: SlowFailure()), 1)
            (status, updated, retry), = self.calls('SELECT status,updated_at,retry_at FROM global_jobs')
            seen.append((status, updated - self.now, retry, self.ledger_due(), self.queue.pending()))
        first, _, third = seen
        self.assertEqual(first[:2], ('retry_failed', 0))
        self.assertEqual((first[3], first[4]), (first[2], []))
        self.assertEqual((third[:2], third[4]), (('blocked', 0), []))
        self.assertEqual(self.ledger_due(), self.now + DAY)

    # R17 r4 P3-1: with no pointer the pass picks its family first and rearms only that family.
    def test_r17_no_pointer_rearms_only_the_chosen_family(self):
        project = read.eligible_projects()[0]
        batch, _ = rules.select_training_batch(read.collect_gold_cases([project]), set())
        refs, evidence, _job, _ = selector._batch_metadata(project, batch)
        other = 'f' * 64
        stale = rules.CYCLE_PREFIX + rules.sha256_json([other, evidence])[:20]
        self.released.run(RELEASE_JOB, json.dumps([str(self.selector), stale, other, refs, evidence, project['view'],
                                                   self.now - DAY - 2, [list(FAILURE)] * 3]))
        self.assertIsNone(apply.read_pointer(self.selector))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self.ledger()[0], (stale, 'superseded', 3, 3))
        self.assertEqual([call['count'] for call in self.train_calls], [len(batch)])
