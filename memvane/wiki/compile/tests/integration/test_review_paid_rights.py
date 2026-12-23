"""State-table cells for the paid rights of one review life (docs/dev/progress-1.1.19-ledger-edges.md).

Each case names its table row. The ledger rows come from the live writer (N) or from the v1.1.18
archive (R); the provider is a fake and each entry it receives is counted.
"""
import random
from unittest.mock import patch

from memvane.wiki.compile.tests.ledger_fixture import ReviewLifeFixture, ReviewRightsFixture
from memvane.wiki.pipeline import api as pipeline


NO_ENTRY = 'review_no_unreturned_entry'
CORRECTED = ('pass:1', 'settle')


class ReviewPaidRights(ReviewRightsFixture):
    purposes = ('unreturned', 'missing', 'forgotten')

    def test_a_resumed_review_pays_at_most_one_job_and_one_correction(self):
        interrupted = 'review_recovery_interrupted'
        cases = (
            ('e02', ('settle',), 'inconclusive', 1, 0),
            ('e03', ('interrupt', 'interrupt', 'stall', *CORRECTED), 'inconclusive', 3, 1),
            ('e04', ('interrupt', 'interrupt', 'stall', 'pass:1', 'interrupt', 'settle'), interrupted, 3, 1),
            ('e05', ('before-reservation',) * 4 + ('settle', 'pass:0'), NO_ENTRY, 0, 0),
            ('e06', ('returned-error', 'returned-error', 'stall', 'pass:0'), NO_ENTRY, 2, 0),
            ('e07', ('transport',) * 4 + ('pass:0',), 'review_transport_exhausted', 4, 0),
            ('e08', ('invalid',), 'invalid_extractor_json', 1, 0),
            ('e09', ('interrupt', 'absent', *CORRECTED), 'inconclusive', 2, 1),
            ('e09b', ('returned-error', 'absent', 'pass:0'), NO_ENTRY, 1, 0),
            ('e09c', ('transport', 'absent', 'pass:0'), NO_ENTRY, 1, 0),
            ('e12', ('environment', 'pass:0', 'settle'), 'inconclusive', 1, 0),
            ('e17', ('interrupt', 'interrupt', 'stall', 'expire', 'pass:0'), 'review_evidence_missing', 2, 0),
            ('e19', ('expire', 'interrupt', 'interrupt', 'stall', *CORRECTED), 'inconclusive', 3, 1),
        )
        for name, events, result, paid, corrections in cases:
            with self.subTest(cell=name):
                self.resume(name)
                self.play(*events)
                self.assert_closed(result, paid, corrections=corrections)

    def test_a_resume_without_an_entry_can_wait_again(self):
        self.resume('e10')
        self.play('absent')
        self.assert_waiting()
        self.play('environment', 'pass:1', 'settle')
        self.assert_closed('inconclusive', 1)

        self.resume('e10b', 'interrupt')
        self.play('absent', *CORRECTED)
        self.assert_closed('inconclusive', 2, corrections=1)

        self.resume('e20')
        for _ in range(2):
            self.play('absent')
            self.assert_waiting()
            self.play('environment', 'pass:1')
            self.assertEqual(self.ledger()[1], [])
        self.play('interrupt', 'interrupt', 'stall', *CORRECTED)
        self.assert_closed('inconclusive', 3, corrections=1)

        self.resume('e21', 'interrupt')
        self.play('settle')
        self.assert_closed('inconclusive', 2)

    def test_a_missing_card_returns_the_unspent_resume(self):
        self.resume('e11')
        self.play('gone')
        self.assertEqual(self.ledger()[1], [])
        self.play('pass:1', 'settle')
        self.assert_closed('inconclusive', 1)
        for queue in ('pass:1', 'manual-review'):
            with self.subTest(queue=queue):
                self.resume(f'e11a-{queue[:4]}')
                self.play('gone', queue, 'absent')
                self.assert_waiting()
                self.play('environment', 'pass:1', 'settle')
                self.assert_closed('inconclusive', 1)

                self.resume(f'e11c-{queue[:4]}')
                self.play('returned-error', 'gone', queue, 'absent', 'pass:0')
                self.assert_closed(NO_ENTRY, 1)
        self.resume('e11b')
        self.while_gone('verify', 'expire')
        self.assertEqual(self.ledger()[0], [])
        self.play('pass:1', 'settle')
        self.assert_closed('inconclusive', 1)

        self.resume('e11d')
        self.play('returned-error', 'gone', 'expire', 'manual-review', 'absent')
        self.assert_waiting()
        self.play('environment', 'pass:1', 'settle')
        self.assert_closed('inconclusive', 2)

    def test_retention_never_revives_a_spent_wait(self):
        self.resume('e19-open')
        self.play('expire')
        jobs, waits, _, _ = self.ledger()
        self.assertEqual(([job['state'] for job in jobs], waits), (['queued'], []))
        self.play('settle')
        self.assert_closed('inconclusive', 1)

        self.resume('e19b')
        self.play('returned-error', 'gone', 'expire')
        self.assertEqual(self.ledger()[:2], ([], []))
        self.play('pass:1', 'settle')
        self.assert_closed('inconclusive', 2)

        self.wait('retained-wait')
        self.play('expire')
        self.assertEqual(self.ledger()[0], [])
        self.assert_waiting()
        self.play('environment', 'pass:1', 'settle')
        self.assert_closed('inconclusive', 1)

    def test_every_ordinary_review_spends_the_wait_it_answers(self):
        self.wait('e22')
        self.play('manual-review')
        jobs, waits, _, _ = self.ledger()
        self.assertEqual((jobs[-1]['state'], jobs[-1]['payload'].get('_environmentResume'), waits),
                         ('queued', None, []))
        self.play('returned-error', 'returned-error', 'stall', 'environment', 'pass:0')
        self.assert_closed(NO_ENTRY, 2)

        self.wait('e22-lost')
        self.play('manual-review', 'interrupt', 'interrupt', 'stall', 'environment', *CORRECTED)
        self.assert_closed('inconclusive', 3, corrections=1)

        self.wait('e22b')
        self.play('manual-review', 'absent')
        self.assertEqual(len([job for job in self.ledger()[0] if job['state'] == 'dropped']), 2)
        self.assert_waiting()
        self.play('environment', 'pass:1', 'settle')
        self.assert_closed('inconclusive', 1)

        self.wait('e18')
        self.play('rebirth-review')
        jobs, _, _, _ = self.ledger()
        self.assertNotEqual(jobs[0]['payload']['_publishOrigin'], jobs[1]['payload']['_publishOrigin'])
        self.play('settle')
        self.assertEqual(self.ledger()[3]['result'], 'inconclusive')
        self.play('environment', 'pass:0', 'settle', 'paid:1')

    def test_a_review_of_another_life_or_input_leaves_the_wait(self):
        self.wait('other-life')
        waits = self.ledger()[1]
        self.play('rebirth-review')
        self.assertEqual(self.ledger()[1], waits)

        # The writer stopped after storing the first review of a life that was never published.
        self.wait('unborn-life')
        waits = self.ledger()[1]
        self.play('p02')
        self.assertEqual((self.ledger()[0][-1]['state'], self.ledger()[1]), ('queued', waits))
        self.play('settle', 'paid:0')
        self.assert_waiting()
        self.play('environment', 'pass:1', 'settle')
        self.assert_closed('inconclusive', 1)

        for life in ('known-N', 'forgotten-before-N'):
            with self.subTest(life=life):
                self.wait('other-input', life=life)
                waits = self.ledger()[1]
                self.play('edited', 'manual-review')
                self.assertEqual(self.ledger()[1], waits)

    def test_a_spent_correction_leaves_nothing_to_wait_for(self):
        for life in ('known-N', 'forgotten-before-N'):
            with self.subTest(life=life):
                self.resume('e22c', life=life)
                self.play('interrupt', 'interrupt', 'stall', *CORRECTED, 'manual-review', 'absent')
                self.assert_closed('requeue_exhausted', 3, corrections=1)

    def test_e14_the_wait_and_its_resume_commit_together(self):
        self.wait('e14')
        self.play('environment')
        before = self.ledger()
        with pipeline.open_pipeline(self.root) as store:
            owner = type(store)
        insert = owner._insert_job

        def interrupt(*args, **kwargs):
            insert(*args, **kwargs)
            raise InterruptedError('after the insert, before the commit')

        with patch.object(owner, '_insert_job', interrupt), self.assertRaises(InterruptedError):
            self.play('pass:1')
        self.assertEqual(self.ledger(), before)
        self.play('pass:1', 'pass:0')
        jobs, waits, _, _ = self.ledger()
        self.assertEqual(([job['state'] for job in jobs], waits), (['dropped', 'queued'], []))
        self.play('settle')
        self.assert_closed('inconclusive', 1)

    def test_a_released_wait_is_resumed_once(self):
        for life in ('known-R', 'known-T'):
            with self.subTest(life=life):
                self.resume('e02', life=life)
                self.play('settle')
                self.assert_closed('inconclusive', 1)

                self.resume('e21', 'interrupt', life=life)
                self.play('settle')
                self.assert_closed('inconclusive', 2)

                self.resume('e03', life=life)
                self.play('interrupt', 'interrupt', 'stall', *CORRECTED)
                self.assert_closed('inconclusive', 3, corrections=1)

    def test_released_loops_end_after_one_more_resume(self):
        release = 'v1.1.18'
        self.start_life('e15')
        self.play('review', 'absent', 'environment', released=release)
        for _ in range(2):
            self.play('reload', 'interrupt', 'interrupt', 'stall', released=release)
        self.assertTrue(self.convert_history())
        self.play('paid:4', 'pass:1', 'interrupt', 'interrupt', 'stall', *CORRECTED)
        self.assert_closed('inconclusive', 7, corrections=1)

        self.start_life('e16')
        self.play('review', 'absent', 'environment', 'reload', released=release)
        jobs, waits, _, _ = self.ledger()
        self.assertEqual((jobs[-1]['state'], jobs[-1]['payload'].get('_environmentResume'), bool(waits)),
                         ('queued', None, True))
        self.assertTrue(self.convert_history())
        self.play('interrupt', 'interrupt', 'stall', 'pass:1', 'interrupt', 'interrupt', 'stall', *CORRECTED)
        self.assert_closed('inconclusive', 5, corrections=1)

        self.start_life('r09')
        self.play('review', 'interrupt', 'interrupt', 'stall', 'reload', 'absent', released=release)
        self.assertTrue(self.convert_history())
        recovery, = self.ledger()[2].values()
        self.assertEqual(recovery['payload']['result'], 'requeue_exhausted')
        self.play('environment', 'pass:0', 'settle', 'paid:2')
        self.assertEqual(list(self.ledger()[2].values()), [recovery])
        self.play('manual-review', 'settle', 'environment', 'pass:0', 'paid:3')

    def test_a_correction_keeps_its_right_until_it_enters(self):
        for purpose in self.purposes:
            with self.subTest(purpose=purpose):
                before = self.correction(f'r01-{purpose}', purpose)
                job = self.ledger()[0][-1]['jobId']
                for _ in range(2):
                    self.play('absent')
                    for _ in range(2):
                        held = self.ledger()[0][-1]
                        self.assertEqual((held['jobId'], held['state'], held['reason']),
                                         (job, 'deferred', 'requeue_exhausted'))
                        self.play('pass:0', 'settle', f'paid:{before}')
                    self.play('environment')
                self.play('settle')
                self.assertEqual(self.ledger()[0][-1]['jobId'], job)
                self.assert_closed('inconclusive', before + 1, corrections=1)

                before = self.correction(f'r04-{purpose}', purpose)
                self.play('gone')
                self.assertEqual(self.ledger()[2], {})
                self.play(*CORRECTED)
                self.assert_closed('inconclusive', before + 1, corrections=1)

                before = self.correction(f'r05-{purpose}', purpose)
                self.while_gone('verify', 'expire')
                self.assertEqual(self.ledger()[0], [])
                if purpose == 'missing':
                    self.play(*CORRECTED)
                    self.assert_closed('inconclusive', before + 1, corrections=1)
                else:
                    self.play('pass:0')
                    self.assert_closed('review_evidence_missing', before)

                before = self.correction(f'r06-{purpose}', purpose)
                self.play('interrupt', 'gone', 'pass:0')
                self.assert_closed('review_recovery_interrupted', before + 1, corrections=1)

                # Without an engine no slot is checked, so only the receipt shows that the right is spent.
                before = self.correction(f'r06b-{purpose}', purpose)
                self.play('interrupt', 'unlisted')
                job = self.ledger()[0][-1]
                self.assertEqual((job['state'], job['reason']), ('dropped', 'review_recovery_interrupted'))
                self.assert_closed('review_recovery_interrupted', before + 1, corrections=1)

                before = self.correction(f'r08-{purpose}', purpose)
                self.play(*('absent', 'environment') * 2, 'before-reservation', 'settle', 'pass:0')
                self.assert_closed('requeue_exhausted', before, corrections=1)

    def test_r07_a_manual_review_replaces_a_waiting_correction(self):
        for purpose in self.purposes:
            with self.subTest(purpose=purpose):
                before = self.correction(f'r07-{purpose}', purpose)
                self.play('absent', 'manual-review', 'absent')
                jobs, _, recoveries, _ = self.ledger()
                self.assertEqual([(job['state'], job['reason']) for job in jobs[-2:]],
                                 [('done', 'superseded'), ('dropped', 'requeue_exhausted')])
                self.assertEqual(recoveries, {})
                self.assert_waiting()
                self.play('environment', 'pass:1', 'settle')
                self.assert_closed('inconclusive', before + 1)

    def test_r07_a_new_life_releases_a_queued_correction(self):
        for purpose in self.purposes:
            for held in ((), ('absent',)):
                with self.subTest(purpose=purpose, held=held):
                    before = self.correction(f'r07-life-{purpose}-{len(held)}', purpose)
                    self.play(*held, 'rebirth-review', 'settle')
                    jobs, _, recoveries, _ = self.ledger()
                    self.assertEqual([(job['state'], job['reason']) for job in jobs[-2:]],
                                     [('done', 'superseded'), ('done', 'kept')])
                    self.assertEqual(recoveries, {})
                    self.assert_closed('inconclusive', before + 1)

    def test_r10_the_close_and_the_correction_right_commit_together(self):
        for purpose in self.purposes:
            for stop, state in (('unavailable-before-close', 'claimed'), ('unavailable-after-close', 'deferred')):
                with self.subTest(purpose=purpose, stop=stop):
                    before = self.correction(f'r10-{purpose}-{state}', purpose)
                    self.play('unavailable', stop)
                    jobs, _, recoveries, _ = self.ledger()
                    self.assertEqual((jobs[-1]['state'], len(recoveries)), (state, 1))
                    self.play('absent')
                    self.assertEqual(self.ledger()[0][-1]['state'], 'deferred')
                    self.play('pass:0', 'environment', 'settle')
                    self.assert_closed('inconclusive', before + 1, corrections=1)


class ReviewPaidBounds(ReviewLifeFixture):
    """One engine, no card absence, manual review or retention: only environments and failures repeat."""

    exits = (0, 41)

    def begin(self, name, *, forgotten=False):
        self.start_life(name)
        self.play('review', released=forgotten)
        if forgotten:
            self.forget_publication()
        self.assertTrue(self.convert_history())

    def test_the_bounds_are_reached_exactly(self):
        for forgotten in (False, True):
            with self.subTest(forgotten=forgotten):
                self.begin(f'bound-{forgotten}', forgotten=forgotten)
                self.play('interrupt', 'absent', 'environment', 'pass:1', 'interrupt', 'interrupt', 'stall', 'paid:3',
                          *CORRECTED)
                self.assert_closed('inconclusive', 4, corrections=1)

                self.begin(f'transport-bound-{forgotten}', forgotten=forgotten)
                self.play(*('returned-error', 'transport') * 3, 'returned-error', 'absent', 'paid:7', 'environment',
                          'pass:1', 'interrupt', 'transport', *('returned-error', 'transport') * 3, 'paid:15', *CORRECTED)
                self.assert_closed('inconclusive', 16, corrections=1)

    def reconcile(self):
        from memvane.wiki.verify import api as verify

        verify.reconcile_unreviewed(self.root, self.config)

    def resumed(self):
        return {job['jobId'] for job in self.ledger()[0] if job['payload'].get('_environmentResume')}

    def random_life(self, rng, events, steps, *, bounded):
        """Play random events; in a bounded order, a resume after a paid resumed life would raise."""
        played = []
        for _ in range(steps):
            before = self.resumed()
            spent = bounded and before and self.paid() > 0
            self.reconcile()
            if spent:
                self.assertEqual(self.resumed(), before, played)
            played.append(rng.choice(events))
            self.play(played[-1])
        for _ in range(3):
            self.play('environment')
            self.reconcile()
            self.play('settle')
        jobs, waits, _, verdict = self.ledger()
        self.assertEqual([job for job in jobs if job['state'] in ('queued', 'claimed', 'deferred')], [], played)
        self.assertEqual(waits, [], played)
        self.assertTrue(verdict['result'], played)
        paid = self.paid()
        self.play('environment', 'pass:0', 'settle', f'paid:{paid}')
        return played

    failures = ('environment', 'absent', 'absent', 'interrupt', 'returned-error', 'refund', 'before-reservation')

    def test_random_orders_stay_within_the_bounds(self):
        rng = random.Random(1119)
        for bound, events in ((4, self.failures), (16, (*self.failures, 'transport', 'transport', 'transport'))):
            for index in range(8):
                with self.subTest(bound=bound, index=index):
                    self.begin(f'random-{bound}-{index}', forgotten=index % 2 == 1)
                    self.random_life(rng, events, 18, bounded=True)
                    self.assertLessEqual(self.paid(), bound)

    def test_random_orders_with_outside_changes_end(self):
        """Card absence, manual reviews and retention each open at most one more bounded round."""
        rng = random.Random(2026)
        outside = ('gone', 'manual-review', 'expire')
        for index in range(10):
            with self.subTest(index=index):
                self.begin(f'outside-{index}', forgotten=index % 2 == 1)
                played = self.random_life(rng, (*self.failures, *outside), 18, bounded=False)
                self.assertLessEqual(self.paid(), 4 * (1 + sum(event in outside for event in played)), played)
