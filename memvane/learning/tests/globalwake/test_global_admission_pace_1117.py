"""The global Selector's one due (D1) and its backoff for passes that change nothing (D2).

Released rows come from the v1.1.16 writer; clocks are injected, never read from the wall.
"""
from __future__ import annotations

import json
from unittest.mock import patch

from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import global_selector_wake as wake
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, RELEASE_JOB
from memvane.learning.tests.integration.test_global_selector import _RecordingTrainer
from memvane.runtime import runtime_work

RESOURCE = ('resource', 'learning_deferred_resource')
FAILURE = ('failure', 'trainer_failed')


class GlobalWakePace(GlobalWakeFixture):
    def _overlap(self, *latest_errors):
        """An open released job beside a later released block over the batch that covers it."""
        old = self.release_job(self.now - 100000, RESOURCE)
        self.add_gold()
        latest = self.release_job(self.now, *latest_errors)
        self.assertNotEqual(old, latest)
        return old, latest

    def _passes(self, count, **overrides):
        """Timer pass then the due wake, ``count`` times: each wake's delay from its pass."""
        delays = []
        for _ in range(count):
            recovery.reconcile_wake(self.queue, self.now)
            rows = self.queue.pending()
            if not rows:break
            row, = rows
            delays.append(row['due'] - self.now)
            self.assertEqual(self.dispatch_due(**overrides), 1)
        return delays

    def _no_d2(self):
        return patch.object(wake, 'pace', return_value=0)

    def _no_close(self):
        """The overlap fix off: an open row the blocks cover stays open, as before it."""
        return [patch.object(recovery, '_held_by_blocks', return_value=False),
                patch.object(recovery, '_park', return_value=None)]

    # B101 P1-1: a resumable block over the open row's batch closes the open row.
    def test_b101_resumable_overlap_closes_without_backoff(self):
        old, latest = self._overlap(*[FAILURE] * 3)
        with self._no_d2():
            delays = self._passes(4)
        self.assertEqual(self.ledger(), [(old, 'superseded', 1, 0), (latest, 'blocked', 3, 3)])
        self.assertEqual((len(delays), self.train_calls), (1, []))
        rearm, = self.calls('SELECT updated_at FROM global_jobs WHERE job_id=?', (latest,))
        self.assertEqual(wake.next_due(self.selector, self.now, family=None), rearm[0] + rules.REARM_SECONDS)

    # B102 P1-1: the same overlap with only D2 backs off instead of looping each second.
    def test_b102_resumable_overlap_backs_off_without_the_close(self):
        old, latest = self._overlap(*[FAILURE] * 3)
        patches = self._no_close()
        for item in patches:item.start()
        try:
            delays = self._passes(5)
        finally:
            for item in patches:item.stop()
        # The first pass records its fingerprint; each later pass that ends the same way doubles the wait.
        self.assertEqual(delays, [1, 1, 60, 120, 240])
        self.assertEqual(self.ledger(), [(old, 'deferred_resource', 1, 0), (latest, 'blocked', 3, 3)])
        self.assertEqual(self.train_calls, [])

    # B103 P1-1: a final block (attempts spent) over the open row's batch, two days on.
    def test_b103_final_overlap_closes_without_backoff(self):
        old, latest = self._overlap(*[RESOURCE] * 27, *[FAILURE] * 3)
        self.advance(2 * rules.REARM_SECONDS)
        with self._no_d2():
            delays = self._passes(4)
        self.assertEqual(self.ledger(), [(old, 'superseded', 1, 0), (latest, 'blocked', 30, 3)])
        self.assertEqual((len(delays), self.train_calls, self.queue.pending()), (1, [], []))
        self.assertIsNone(wake.next_due(self.selector, self.now, family=None))

    # B104 P1-1: the final overlap with only D2.
    def test_b104_final_overlap_backs_off_without_the_close(self):
        old, latest = self._overlap(*[RESOURCE] * 27, *[FAILURE] * 3)
        self.advance(2 * rules.REARM_SECONDS)
        patches = self._no_close()
        for item in patches:item.start()
        try:
            delays = self._passes(5)
        finally:
            for item in patches:item.stop()
        # The first pass records its fingerprint; each later pass that ends the same way doubles the wait.
        self.assertEqual(delays, [1, 1, 60, 120, 240])
        self.assertEqual(self.ledger(), [(old, 'deferred_resource', 1, 0), (latest, 'blocked', 30, 3)])
        self.assertEqual(self.train_calls, [])

    # B105 P2-1: a wall that stepped back pulls an existing primary row to the ledger's due.
    def test_b105_rollback_pulls_the_primary_row_to_the_ledger_due(self):
        self.offer()
        self.assertEqual(self.dispatch_due(trainer_factory=lambda _: _RecordingTrainer(self.train_calls, fail=True)), 1)
        self.now -= 21600
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        (retry_at,), = self.calls('SELECT retry_at FROM global_jobs')
        row, = self.queue.pending()
        self.assertEqual((retry_at, row['due']), (self.now + rules.CHECK_INTERVAL_SECONDS,) * 2)
        self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.dispatch()['runs'], 1)

    # B106 P2-1: the same through an overflow row.
    def test_b106_rollback_pulls_the_overflow_row_to_the_ledger_due(self):
        self.offer()
        self.assertEqual(self.dispatch_due(trainer_factory=lambda _: _RecordingTrainer(self.train_calls, fail=True)), 1)
        row, = self.queue.pending()
        with self.queue.connect() as db:
            db.execute('DELETE FROM wakes')
        with patch.object(runtime_work, 'MAX_WAKES', 2):
            self.queue.offer('laya-sync', '/synthetic/a', now=self.now)
            self.queue.offer('laya-sync', '/synthetic/b', now=self.now)
            self.assertEqual(self.queue.offer(rules.WAKE_KIND, str(self.selector), now=self.now,
                                              delay=row['due'] - self.now), 'retained')
            self.now -= 21600
            self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
            (retry_at,), = self.calls('SELECT retry_at FROM global_jobs')
            self.assertEqual(self.queue.snapshot(rules.WAKE_KIND, str(self.selector))['overflow'],
                             self.now + rules.CHECK_INTERVAL_SECONDS)
            self.assertEqual(retry_at, self.now + rules.CHECK_INTERVAL_SECONDS)
        # Capacity frees: the promoted row keeps the ledger's due and runs first (the other rows' due is the old wall).
        promoted, = [row for row in self.queue.pending() if row['kind'] == rules.WAKE_KIND]
        self.assertEqual(promoted['due'], retry_at)
        self.advance(rules.CHECK_INTERVAL_SECONDS)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger()[0][1], len(self.train_calls)), ('applied', 2), self.queue.pending())

    # B107 P2-2: a live trainer that fails slowly records each error at its end.
    def test_b107_trainer_errors_are_stamped_at_the_trainer_end(self):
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
            seen.append((status, updated - self.now, retry, [row['due'] for row in self.queue.pending()]))
        first, _, third = seen
        self.assertEqual(first[:2], ('retry_failed', 0))
        self.assertEqual(first[3], [first[2]])
        self.assertEqual(third[:2], ('blocked', 0))
        self.assertEqual(wake.next_due(self.selector, self.now, family=None), self.now + rules.REARM_SECONDS)

    # B108 P3-1: with no pointer the pass picks its family first and rearms only that family.
    def test_b108_no_pointer_rearms_only_the_chosen_family(self):
        project = read.eligible_projects()[0]
        batch, _ = rules.select_training_batch(read.collect_gold_cases([project]), set())
        refs, evidence, _job, _ = selector._batch_metadata(project, batch)
        other = 'f' * 64
        stale = rules.CYCLE_PREFIX + rules.sha256_json([other, evidence])[:20]
        self.released.run(RELEASE_JOB, json.dumps([str(self.selector), stale, other, refs, evidence, project['view'],
                                                   self.now - rules.REARM_SECONDS - 2, [list(FAILURE)] * 3]))
        self.assertIsNone(apply.read_pointer(self.selector))
        self.assertTrue(recovery.reconcile_wake(self.queue, self.now))
        self.assertEqual(self.dispatch_due(), 1)
        self.assertEqual(self.ledger()[0], (stale, 'superseded', 3, 3))
        self.assertEqual([call['count'] for call in self.train_calls], [len(batch)])

    # B109 D2: a changed input resets the backoff; the backoff outlives a restart; a new input's offer passes it.
    def test_b109_backoff_resets_on_change_and_never_holds_a_new_input(self):
        self._overlap(*[FAILURE] * 3)
        patches = self._no_close()
        for item in patches:item.start()
        try:
            self.assertEqual(self._passes(3), [1, 1, 60])
            with selector._db(self.selector, read_only=True) as db:
                self.assertEqual(wake._pace_row(db)[1], 120)
            self.queue = runtime_work.WakeQueue(self.queue.root, wall=lambda: self.now)
            self.assertEqual(self._passes(1), [120])
            self.add_gold()
            self.assertEqual(selector.schedule_if_needed(now=self.now, queue=self.queue)['status'], 'scheduled')
            row, = self.queue.pending()
            self.assertLess(row['due'] - self.now, 240)
            self.assertEqual(self.dispatch_due(), 1)
        finally:
            for item in patches:item.stop()
        with selector._db(self.selector, read_only=True) as db:
            self.assertEqual(wake._pace_row(db)[1], 0)
