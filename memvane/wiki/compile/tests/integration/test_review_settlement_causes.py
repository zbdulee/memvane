"""State-table cells for why a closed review got no correction (docs/dev/progress-1.1.19-ledger-edges.md).

T rows come from the v1.1.17 archive, R rows from the v1.1.18 archive and N rows from the live
writer. Every settlement leaves one reason and one audit row, and never pays again.
"""
import sqlite3
import time
from unittest.mock import patch

from memvane.wiki.compile.tests.ledger_fixture import ReviewLifeFixture
from memvane.wiki.lifecycle import api as lifecycle
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import TERMINAL_RETENTION_NS
from memvane.wiki.verify import api as verify


UNPROVED = 'review_unreturned_entry_unproved'
TRANSPORT = 'review_transport_exhausted'
NO_ENTRY = 'review_no_unreturned_entry'
MISSING = 'review_evidence_missing'


class ReviewSettlementCauses(ReviewLifeFixture):
    def closed(self, name, *events, released=False):
        self.start_life(name)
        self.play('review', *events, released=released)
        self.assertTrue(self.convert_history())
        self.assertEqual([job['state'] for job in self.ledger()[0] if job['state'] not in ('done', 'dropped')], [])

    def assert_settled(self, reason, paid):
        self.play('pass:0')
        self.assert_closed(reason, paid)
        self.assertEqual(self.settlements(), [reason])

    def test_each_cause_has_its_own_reason(self):
        lost = ('interrupt', 'returned-error-stop', 'gone')
        # name, writer, events, reason (None: one correction), entries before the pass
        cases = (
            ('transport', True, ('transport',) * 4, TRANSPORT, 4),
            ('transport-after-lost', True, ('interrupt', *('transport',) * 4), TRANSPORT, 5),
            ('transport', False, ('transport',) * 4, TRANSPORT, 4),
            ('transport-after-lost', False, ('interrupt', *('transport',) * 4), None, 5),
            ('unproved-unpaid-close', True, lost, UNPROVED, 2),
            ('unproved-unpaid-close', False, lost, None, 2),
            ('invalid-after-lost', True, ('interrupt', 'invalid'), UNPROVED, 2),
            ('invalid-after-lost', False, ('interrupt', 'invalid'), None, 2),
            ('returned-errors', False, ('returned-error', 'returned-error', 'stall'), NO_ENTRY, 2),
        )
        for name, released, events, reason, paid in cases:
            with self.subTest(case=name, released=released):
                self.closed(f'{name}-{int(released)}', *events, released=released)
                self.play(f'paid:{paid}')
                if reason is None:
                    self.play('pass:1', 'settle')
                    self.assert_closed('inconclusive', paid + 1, corrections=1)
                    self.assertEqual(self.settlements(), [])
                else:
                    self.assert_settled(reason, paid)

    def test_an_unpaid_close_without_an_entry_returns_to_ordinary_review(self):
        for released in (True, False):
            with self.subTest(released=released):
                self.closed(f'unpaid-{int(released)}', 'gone', released=released)
                self.play('pass:1')
                self.assertEqual(self.settlements(), [])
                self.play('settle')
                self.assert_closed('inconclusive', 1)

    def test_a_pruned_review_is_reported_as_missing_evidence(self):
        for released in (True, False):
            with self.subTest(released=released):
                self.closed(f'pruned-{int(released)}', 'interrupt', 'interrupt', 'stall', released=released)
                self.play('expire')
                self.assertEqual(self.ledger()[0], [])
                self.assert_settled(MISSING, 2)

    def test_a_closed_review_keeps_its_receipts_as_long_as_its_row(self):
        self.closed('kept', 'interrupt', 'interrupt', 'stall')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows('paid_attempt').values()
        # Old enough for the receipt, not yet for the job row that closed after it.
        now = (receipt['updatedNs'] + TERMINAL_RETENTION_NS) / 10**9 + 0.000001
        pipeline.maintain(self.root, wiki_root=self.wiki, source_roots=[self.root], now=lambda: now)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.verify_job_records()), 1)
            self.assertEqual(list(store.suppression_rows('paid_attempt').values()), [receipt])
        self.play('pass:1', 'settle')
        self.assert_closed('inconclusive', 3, corrections=1)
        later = lambda: time.time() + TERMINAL_RETENTION_NS / 10**9 + 1
        pipeline.maintain(self.root, wiki_root=self.wiki, source_roots=[self.root], now=later)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((store.verify_job_records(), store.suppression_rows('paid_attempt')), ([], {}))
        self.assert_closed('inconclusive', 3, corrections=1)

    def test_older_unreturned_evidence_counts_behind_a_newer_clean_review(self):
        self.closed('older', 'interrupt', 'absent')
        self.play('environment', 'pass:1', 'returned-error', 'returned-error', 'stall', 'pass:1', 'settle')
        jobs, _, recoveries, _ = self.ledger()
        recovery, = recoveries.values()
        self.assertEqual(recovery['payload']['previousJobId'], jobs[0]['jobId'])
        self.assert_closed('inconclusive', 4, corrections=1)

    def test_the_reason_and_its_audit_row_commit_together(self):
        self.closed('interrupted', 'returned-error', 'returned-error', 'stall')
        with patch('memvane.wiki.pipeline.review_recovery.now_iso', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                verify.reconcile_unreviewed(self.root, self.config)
        self.assertEqual((self.ledger()[3], self.settlements()), (None, []))
        self.assert_settled(NO_ENTRY, 2)

    def test_a_reason_settled_by_the_previous_release_is_kept(self):
        self.closed('released', 'returned-error', 'returned-error', 'stall', 'reload', released='v1.1.18')
        before = self.ledger()[3]
        self.assertEqual(before['result'], NO_ENTRY)
        self.play('pass:0')
        self.assert_closed(NO_ENTRY, 2)
        self.assertEqual((self.ledger()[3], self.settlements()), (before, []))

    def test_x02_a_failed_recovery_pass_is_settled_by_the_next_one(self):
        from memvane.wiki.compile import wiki_compile_worker as worker

        self.start_life('x02')
        self.play('review', 'interrupt', 'interrupt')
        self.assertTrue(self.convert_history())
        with patch.object(verify, 'reconcile_unreviewed', side_effect=sqlite3.OperationalError('locked')):
            report = worker._run_verify_pass(self.root, self.config, self.config['compile'])
        self.assertEqual((report['processed'], report['remaining']), (1, 1))
        self.assertEqual(([job['state'] for job in self.ledger()[0]], self.ledger()[2]), (['dropped'], {}))
        self.play('pass:1', 'settle')
        self.assert_closed('inconclusive', 3, corrections=1)


class RestoredCard(ReviewLifeFixture):
    """The card disappears from every view, its proofs are collected, and the same bytes come back."""

    git = True

    def restore_after_collection(self):
        self.play('expire')
        # Absence is proved against a commit; the card itself was never tracked.
        self.project.git('add', self.rev['path'])
        self.project.commit('record fixture source', everything=False)
        path = self.path(self.name)
        image, inode = path.read_bytes(), path.stat().st_ino
        # Holding the old file keeps its inode from being reused.
        kept = self.root / 'kept-image'
        path.rename(kept)
        later = lambda: time.time() + TERMINAL_RETENTION_NS / 10**9 + 1
        self.assertGreater(lifecycle.settle_absent_proofs(self.root, self.wiki, now=later), 0)
        path.write_bytes(image)
        self.assertNotEqual(path.stat().st_ino, inode)
        self.assertEqual((self.ledger()[0], self.ledger()[3]), ([], None))

    def test_c05_a_restored_card_without_a_correction_is_reviewed_once(self):
        self.start_life('c05')
        self.play('review', 'settle')
        self.restore_after_collection()
        counts = verify.reconcile_unreviewed(self.root, self.config)
        self.assertEqual((counts['queued'], counts['currentHistoryMissing']), (1, 1))
        self.play('settle')
        self.assert_closed('inconclusive', 2)

    def test_c06_a_spent_correction_keeps_a_restored_card_closed(self):
        self.start_life('c06')
        self.play('review', 'interrupt', 'interrupt', 'stall', 'pass:1', 'settle')
        self.restore_after_collection()
        for _ in range(2):
            self.play('pass:0', 'settle', 'environment', 'paid:3')
        self.assertEqual((self.ledger()[0], len(self.ledger()[2])), ([], 1))
