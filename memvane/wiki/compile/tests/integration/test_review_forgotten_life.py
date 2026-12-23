"""Review rights of a card whose publication was pruned before the upgrade.

Its life is ``retained:<target>`` while its reviews and receipts still name ``publish:<txn>``, so
every comparison of a recorded origin has to answer the same way (docs/dev/progress-1.1.19-ledger-edges.md).
"""
from memvane.wiki.compile.tests.ledger_fixture import ReviewRightsFixture


CORRECTED = ('pass:1', 'settle')
NO_ENTRY = 'review_no_unreturned_entry'


class ForgottenLifeRights(ReviewRightsFixture):
    def test_a_resumed_review_pays_at_most_one_job_and_one_correction(self):
        cases = (
            ('e02', ('settle',), 'inconclusive', 1, 0),
            ('e03', ('interrupt', 'interrupt', 'stall', *CORRECTED), 'inconclusive', 3, 1),
            ('e06', ('returned-error', 'returned-error', 'stall', 'pass:0'), NO_ENTRY, 2, 0),
            ('e07', ('transport',) * 4 + ('pass:0',), 'review_transport_exhausted', 4, 0),
            ('e09', ('interrupt', 'absent', *CORRECTED), 'inconclusive', 2, 1),
            ('e09b', ('returned-error', 'absent', 'pass:0'), NO_ENTRY, 1, 0),
            ('e19', ('expire', 'interrupt', 'interrupt', 'stall', *CORRECTED), 'inconclusive', 3, 1),
        )
        for life in self.forgotten:
            for name, events, result, paid, corrections in cases:
                with self.subTest(cell=name, life=life):
                    self.resume(name, life=life)
                    self.play(*events)
                    self.assert_closed(result, paid, corrections=corrections)

    def test_a_resume_without_an_entry_can_wait_again(self):
        for life in self.forgotten:
            with self.subTest(life=life):
                self.resume('e10', life=life)
                for _ in range(2):
                    self.play('absent')
                    self.assert_waiting()
                    self.play('environment', 'pass:1')
                    self.assertEqual(self.ledger()[1], [])
                self.play('settle')
                self.assert_closed('inconclusive', 1)

    def test_a_manual_review_spends_the_wait(self):
        for life in self.forgotten:
            with self.subTest(life=life):
                self.wait('e22', life=life)
                self.play('manual-review')
                self.assertEqual(self.ledger()[1], [])
                self.play('returned-error', 'returned-error', 'stall', 'environment', 'pass:0')
                self.assert_closed(NO_ENTRY, 2)

                self.wait('e22b', life=life)
                self.play('manual-review', 'absent')
                self.assert_waiting()
                self.play('environment', 'pass:1', 'settle')
                self.assert_closed('inconclusive', 1)

    def test_retention_never_revives_a_wait_of_an_earlier_birth(self):
        self.start_life('births')
        self.play('review', 'rebirth', released=True)
        self.forget_publication()
        self.play('absent')
        self.assert_waiting()
        self.play('environment', 'pass:1')
        first, resumed = self.ledger()[0]
        self.assertNotEqual(first['payload']['_publishOrigin'], resumed['payload']['_publishOrigin'])
        self.play('expire')
        self.assertEqual(([job['jobId'] for job in self.ledger()[0]], self.ledger()[1]), ([resumed['jobId']], []))
        self.play('interrupt', 'interrupt', 'stall', *CORRECTED)
        self.assert_closed('inconclusive', 3, corrections=1)

    def test_a_review_of_an_unpublished_life_reviews_this_card(self):
        self.wait('unborn', life='forgotten-before-N')
        self.play('p02')
        self.assertEqual((self.ledger()[0][-1]['state'], self.ledger()[1]), ('queued', []))
        self.play('interrupt', 'interrupt', 'stall', *CORRECTED)
        self.assert_closed('inconclusive', 3, corrections=1)

    def test_released_loops_end_after_one_more_resume(self):
        release = 'v1.1.18'
        for cell, rounds, paid in (('e15', 2, 7), ('e16', 0, 5)):
            with self.subTest(cell=cell):
                self.wait(cell, life='forgotten-before-R')
                self.play('environment')
                for _ in range(rounds):
                    self.play('reload', 'interrupt', 'interrupt', 'stall', released=release)
                if not rounds:
                    self.play('reload', released=release)
                    self.play('interrupt', 'interrupt', 'stall')
                self.play('pass:1', 'interrupt', 'interrupt', 'stall', *CORRECTED)
                self.assert_closed('inconclusive', paid, corrections=1)
