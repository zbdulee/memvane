"""The passes of a project's first index: their budget, their backlog and how they resume.

Time alone bounds a first index; a selected install keeps the card limit. The
builds, the store and the wake queue are real. ``execute`` turns a pass result
into the queue's outcome as ``memvane/app/runtime_dispatch.py`` does.
"""
import fcntl
import json
import os
import time
import unittest
from unittest import mock

from memvane.install import api as install
from memvane.runtime import api as runtime
from memvane.runtime.types import DispatchFailure
from memvane.sync import product_sync_worker as worker
from memvane.sync.tests.support import ingest_at_most
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project


class FirstIndexCase(FixtureCase):
    CARDS = 5

    def setUp(self):
        super().setUp()
        self.fixture = make_project(self.home)
        self.note = self.fixture.write_note('notes/heron.md', 'The emerald heron nests by the pond.\n')
        for n in range(self.CARDS):
            self.card(n)
        self.fixture.commit('fixture')
        self.target = build_install(self, self.fixture, upto='prepared')

    def card(self, n, text='nests by the pond'):
        self.fixture.write_card('c%04d.md' % n, title='Heron %d' % n, body='Heron %d %s.\n' % (n, text),
                                sources=[self.note])

    def phase(self):
        return install.build_lookup(str(self.fixture.root))['phase']

    def one(self, sql):
        with self.target.db() as db:
            return db.execute(sql).fetchone()[0]


class Passes(FirstIndexCase):
    def partial(self, cards):
        with ingest_at_most(cards):
            result = self.target.run_sync()
        self.assertEqual((result['state'], result['ingested']), ('pending', cards), result)
        return result

    def test_a_pass_with_cards_left_reports_them_with_the_work_they_belong_to(self):
        first, second = self.partial(1), self.partial(2)
        self.assertEqual((first['backlog'], second['backlog']), (4, 2))
        self.assertRegex(first['backlogOf'], r'\Afirst_[0-9a-f]{64}\Z')
        self.assertEqual(first['backlogOf'], second['backlogOf'])
        done = self.target.run_sync()
        self.assertEqual((done['buildPhase'], done['ingested']), ('ready', 2))
        self.assertNotIn('backlog', done)

    def test_the_card_limit_does_not_apply(self):
        with mock.patch.object(worker, 'SCHEMA3_MAX_INGEST', 1):
            result = self.target.run_sync()
        self.assertEqual((result.get('buildPhase'), result['ingested']), ('ready', self.CARDS), result)

    def test_slow_scan_still_ingests(self):
        real = worker._publish_changed_view

        def scanned_late(*args, **kwargs):
            return real(*args[:-1], time.monotonic() + 1, **kwargs)  # 1 s of the pass is left after the scan.
        with mock.patch.object(worker, '_publish_changed_view', side_effect=scanned_late):
            result = self.target.run_sync()
        self.assertEqual((result.get('buildPhase'), result['ingested']), ('ready', self.CARDS), result)

    def test_prepare_deadline_counts_as_failure(self):
        # Every card is ingested; the time to prepare is already over.
        with ingest_at_most(self.CARDS), mock.patch.object(worker, 'SCHEMA3_PASS_SECONDS', 0):
            result = self.target.run_sync()
        self.assertEqual((result['state'], result['reason']), ('deferred', 'fts_deadline_exceeded'), result)
        self.assertNotIn('backlog', result)
        self.assertEqual(self.phase(), 'building')
        self.assertEqual(self.target.run_sync()['buildPhase'], 'ready')

    def test_stop_before_prepare_reingests_without_new_blobs(self):
        with mock.patch.object(worker, '_consume_compile_intents', side_effect=RuntimeError('stopped')):
            with self.assertRaisesRegex(RuntimeError, 'stopped'):
                self.target.run_sync()
        blobs = self.one('SELECT COUNT(*) FROM wiki_blobs')
        self.assertEqual(blobs, self.CARDS)
        result = self.target.run_sync()
        self.assertEqual((result['buildPhase'], result['ingested']), ('ready', self.CARDS))
        self.assertEqual(self.one('SELECT COUNT(*) FROM wiki_blobs'), blobs)

    def test_stop_before_phase_write_resumes_carry(self):
        with ingest_at_most(3), mock.patch('memvane.install.api.build_advance_v1', side_effect=OSError('stopped')):
            with self.assertRaisesRegex(OSError, 'stopped'):
                self.target.run_sync()
        self.assertEqual(self.phase(), 'registered')
        result = self.target.run_sync()
        self.assertEqual((result['buildPhase'], result['ingested']), ('ready', 2))

    def test_stop_before_ack_ends_with_one_unchanged_pass(self):
        self.target.build()
        self.assertFalse(install.initial_build_waiting(str(self.fixture.root)))
        self.assertEqual(self.target.run_sync(), {'state': 'unchanged', 'buildPhase': 'ready'})

    def test_released_partial_build_resumes(self):
        # v1.1.18's first index is the same pass under the card limit, without a reported backlog.
        real = worker._publish_schema3_view

        def released(*args, **kwargs):
            kwargs.pop('cold_build')
            return real(*args, **kwargs)
        with mock.patch.object(worker, '_publish_schema3_view', side_effect=released), \
                mock.patch.object(worker, 'SCHEMA3_MAX_INGEST', 2):
            result = self.target.run_sync()
        self.assertEqual((result['pending'], self.phase()), (3, 'building'))
        self.assertNotIn('backlog', result)
        self.assertTrue(install.initial_build_waiting(str(self.fixture.root)))
        done = self.target.run_sync()
        self.assertEqual((done['buildPhase'], done['ingested']), ('ready', 3))

    def test_selected_cold_view_keeps_the_ingest_cap(self):
        self.target.build()
        self.assertEqual(self.target.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(self.target.activate()['status'], 'selected')
        self.fixture.git('checkout', '-qb', 'other')
        with mock.patch.object(worker, 'SCHEMA3_MAX_INGEST', 2):
            result = self.target.run_sync()
        self.assertEqual((result['state'], result['ingested'], result['pending']), ('pending', 2, 3), result)
        self.assertNotIn('backlog', result)


class Queue(FirstIndexCase):
    """Passes picked by the real wake worker, ahead of an earlier compile of another project."""

    def setUp(self):
        super().setUp()
        self.queue = runtime.wake_queue()
        self.name = str(self.fixture.root)
        self.queue.offer('laya-compile', str(self.home / 'other'), now=1)
        self.queue.offer('laya-sync', self.name)
        self.seen, self.steps = [], []
        # Held: the end of a drain finds a timer that is already running.
        timer = os.open(self.queue.root / 'runtime-wake-timer.lock', os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, timer)
        fcntl.flock(timer, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def execute(self, row):
        self.seen.append((row['kind'], row['attempts']))
        if row['kind'] != 'laya-sync':
            return True
        limit = self.steps.pop(0) if self.steps else self.CARDS
        if callable(limit):
            limit = limit()
        with ingest_at_most(limit):
            result = self.target.run_sync()
        if result['state'] in ('indexed', 'unchanged'):
            return True
        failure = DispatchFailure('target_deferred', detail='deferred:pending:schema3_progress_ingest')
        self.assertEqual((result['state'], result.get('progressKind')), ('pending', 'ingest'), result)
        failure.backlog, failure.backlog_of = result.get('backlog'), result.get('backlogOf')
        raise failure

    def work(self, *steps):
        """One worker over ``steps`` (cards per pass, or a call answering them)."""
        self.seen, self.steps = [], list(steps)
        fd = os.open(self.queue.root / 'runtime-worker.lock', os.O_CREAT | os.O_RDWR, 0o600)
        self.assertEqual(runtime.runtime_main(['worker', str(fd)], execute=self.execute,
                                              initial_build=install.initial_build_waiting), 0)
        return self.seen

    SYNC, COMPILE = ('laya-sync', 0), ('laya-compile', 0)

    def test_registered_build_runs_before_an_earlier_compile(self):
        self.assertEqual(self.phase(), 'registered')
        self.assertEqual(self.work(), [self.SYNC, self.COMPILE])
        self.assertEqual((self.phase(), self.queue.pending()), ('ready', []))

    def test_building_build_runs_again_after_a_partial_pass(self):
        self.assertEqual(self.work(2, 1), [self.SYNC] * 3 + [self.COMPILE])
        self.assertEqual((self.phase(), self.queue.pending()), ('ready', []))

    def test_branch_switch_during_a_build_reaches_ready(self):
        def switched():
            self.fixture.git('checkout', '-qb', 'other')
            return 1
        # One card is left on the first branch, then four, two and none on the other.
        self.assertEqual(self.work(4, switched, 2), [self.SYNC] * 4 + [self.COMPILE])
        self.assertEqual((self.phase(), self.queue.pending()), ('ready', []))

    def test_card_edit_during_a_build_is_reingested_once(self):
        def edited():
            self.card(0, 'moved to the reeds')
            return 2  # Of three: the edited card and the two that were left.
        before = self.one('SELECT COUNT(*) FROM wiki_blobs')
        self.assertEqual(self.work(3, edited), [self.SYNC] * 3 + [self.COMPILE])
        self.assertEqual(self.one('SELECT COUNT(*) FROM wiki_blobs') - before, self.CARDS + 1)
        self.assertEqual(self.phase(), 'ready')

    def test_rescan_of_a_published_build_is_first_until_ready(self):
        # The worker dies between the ``ready`` record and the ACK of a build that left one card before.
        real, asked = self.execute, self.queue.root / 'runtime-worker-yield.json'

        def execute(row):
            last = not self.steps
            real(row)
            if last:
                # A standing yield request: the dying worker starts no successor process.
                asked.touch(0o600)
                asked.write_text(json.dumps({'until': time.time() + 300}))
                raise KeyboardInterrupt()
        with mock.patch.object(self, 'execute', side_effect=execute):
            with self.assertRaises(KeyboardInterrupt):
                self.work(4)
        asked.unlink()
        self.assertEqual((self.phase(), [row['status'] for row in self.queue.pending()]),
                         ('ready', ['pending', 'running']))
        for n in range(self.CARDS):
            self.card(n, 'moved to the reeds')
        install.request_initial_build_rescan(str(self.target.state))
        self.queue.offer('laya-sync', self.name)
        # Four and two cards are left; neither is measured against the one card of the finished build.
        self.assertEqual(self.work(1, 2), [self.SYNC] * 3 + [self.COMPILE])
        self.assertEqual((self.phase(), self.queue.pending()), ('ready', []))


class FullSize(FirstIndexCase):
    CARDS = 751

    def test_751_card_build_ignores_the_card_cap(self):
        results = self.target.build()
        self.assertEqual(results[-1]['buildPhase'], 'ready')
        for result in results:
            self.assertTrue(result['ingested'] > worker.SCHEMA3_MAX_INGEST or not result['pending'], result)
        self.assertEqual(sum(result['ingested'] for result in results), self.CARDS)


if __name__ == '__main__':
    unittest.main()
