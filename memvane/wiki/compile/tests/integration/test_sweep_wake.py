"""A real overlay and ledger, with the lifecycle child and paid CLI replaced."""
from contextlib import closing
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import patch

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.runtime import api as runtime
from memvane.wiki.compile import selected_execution as service, wiki_compile_retrieval as overlay
from memvane.wiki.engines import api as engines
from memvane.wiki.lifecycle import api as lifecycle
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.project import make_project

BODY = 'The database retry window is ten minutes for every writer.\n'


class Interrupted(BaseException):
    pass


class SweepWake(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root, self.wiki = self.project.root, self.project.wiki
        self.wiki.mkdir(exist_ok=True)
        self.cache = self.root / '.memvane/compile/wiki-retrieval/cards.sqlite'
        self.bound = ({'state': 'candidate', 'projectRoot': str(self.root), 'installId': 'a' * 32,
                       'journalPath': str(self.home / 'journal.sqlite'), 'recallSettings': {'skipPaths': []},
                       'collections': [{'role': 'wiki', 'sourceRoot': str(self.wiki)}]}, {})
        self.mock(workspace, 'selected', return_value=self.bound)
        self.mock(workspace, 'recheck')
        self.mock(service, 'recheck')
        self.mock(workspace, 'request_sync')
        self.real_request = workspace.request_lifecycle
        self.census = self.mock(workspace, 'request_lifecycle')
        self.child = self.mock(lifecycle, 'run_lifecycle', return_value={'dedupEligible': True})
        self.wake = self.mock(runtime, 'request', return_value={'status': 'queued'})
        self.paid = self.mock(engines, 'run_extractor', return_value=({'verdict': 'distinct'}, '', 0))
        self.visit = self.mock(overlay, '_local_duplicate_for', wraps=overlay._local_duplicate_for)

    def mock(self, module, name, **kwargs):
        item = patch.object(module, name, **kwargs)
        self.addCleanup(item.stop)
        return item.start()

    def tagged(self, domain, name):
        path = self.tmp / (name + '.py')
        path.write_bytes(subprocess.check_output([
            'git', '-C', str(Path(__file__).resolve().parents[5]), 'show',
            f'v1.1.18:memvane/wiki/{domain}/{name}.py']))
        return SimpleNamespace(**runpy.run_path(str(path), run_name=f'memvane.wiki.{domain}.{name}_tag'))

    def cards(self, count, body=None):
        for n in range(count):
            (self.wiki / f'{n:04}.md').write_text(body or f'unique{n}')

    def queue(self, count=1):
        self.cards(count + 1)
        self.assertEqual(self.tagged("pipeline", "records").queue_dedup_pairs(self.root, [
            {'pageA': '0000.md', 'pageB': f'{i+1:04}.md', 'score': 0.97} for i in range(count)]), count)

    def step(self, *, start=False, vector=False, late=False):
        self.wake.reset_mock()
        if start:
            service._review_existing_cards(self.root, self.bound, {}, {'dedupScanPending': vector},
                                           time.monotonic() + (1 if late else 120))
        else:
            service._run_service_lifecycle(self.root, self.bound)
        if self.wake.called:
            self.wake.assert_called_once_with('laya-compile', str(self.root), start=False,
                                              delay=self.wake.call_args.kwargs['delay'])
            return self.wake.call_args.kwargs['delay']
        return 0

    def marker(self):
        self.assertTrue(self.cache.is_file())
        with closing(sqlite3.connect(self.cache)) as db:
            row = db.execute("SELECT value FROM state WHERE key='dedup_cursor'").fetchone()
            return bool(row and row[0])

    def test_1200_cards_at_cursor_50_finish_in_24_passes(self):
        writer = self.tagged('compile', 'wiki_compile_retrieval')
        for size, passes in ((301, 7), (1200, 24), (1251, 26)):
            with self.subTest(size=size):
                self.cards(size)
                if self.cache.exists():
                    self.cache.unlink()
                for _ in range(5):
                    writer.local_duplicate_pairs(self.root, self.wiki, self.bound, time.monotonic()+6, lambda *a: False)
                    if self.marker():
                        break
                with closing(sqlite3.connect(self.cache)) as db:
                    cursor = db.execute("SELECT value FROM state WHERE key='dedup_cursor'").fetchone()
                    self.assertEqual(cursor, ('0049.md',))
                self.assertEqual([self.step() for _ in range(passes)], [30] * (passes-1) + [0])
                self.assertEqual(self.visit.call_count, size)
                self.assertFalse(self.marker())
                self.visit.reset_mock()
                (self.wiki / '0000.md').write_text('entirely different')
                self.assertEqual(self.step(start=True), 0)
                self.assertEqual(self.visit.call_count, 1)
                self.visit.reset_mock()
        self.census.assert_not_called()
        self.child.assert_not_called()
        self.paid.assert_not_called()

    def test_9567_cards_need_192_sweep_passes(self):
        # Model the inventory and lookups only. The page selection and completion writes are real.
        size = 9567
        files = {f'{n}.md': '[1,2,3,4,5]' for n in range(size)}
        self.visit.side_effect = lambda *a: None
        with patch.object(overlay, 'REFRESH_FILES', size), patch.object(overlay, 'inventory',
                return_value=(files, True, '')), patch.object(overlay, 'read_live', return_value=('x', 'x', 'x')):
            self.assertEqual(self.step(start=True), 30)
        with patch.object(overlay, 'refresh', return_value={'state': 'ready'}):
            self.assertEqual([self.step() for _ in range(191)], [30] * 190 + [0])
        self.assertEqual(len({call.args[2] for call in self.visit.call_args_list}), size)
        self.assertEqual(self.visit.call_count, size)

    def test_queued_pairs_alone_finish_by_the_judge_limit(self):
        self.queue(20)
        for expected, total in [(30, 8), (30, 16), (0, 20)]:
            self.assertEqual(self.step(), expected)
            self.assertEqual(self.paid.call_count, total)
        self.visit.assert_not_called()
        self.census.assert_not_called()

    def test_a_judging_only_pass_leaves_a_new_card_to_the_next_request(self):
        self.queue()
        (self.wiki / 'old.md').write_text(BODY)
        card = '---\ntitle: New\ncreatedBy: memvane\nstatus: generated\n---\n\n' + BODY
        self.project.publish_card_text('new.md', card)
        with patch.object(pipeline, 'queue_dedup_pairs', wraps=pipeline.queue_dedup_pairs) as enqueue:
            self.assertEqual(self.step(), 0)
            enqueue.assert_not_called()
        self.visit.assert_not_called()
        self.assertEqual(self.paid.call_count, 1)
        (self.wiki / 'new.md').write_text(card.replace('generated', 'verified'))
        self.assertEqual(self.step(start=True), 30)
        self.assertEqual(self.paid.call_count, 2)

    def test_an_unchanged_wiki_opens_no_sweep(self):
        self.cards(2)
        for _ in range(2):
            self.assertEqual(self.step(start=True), 0)
        self.assertEqual(self.visit.call_count, 2)
        self.assertFalse(self.marker())

    def test_a_touched_card_is_not_visited_again(self):
        self.cards(1)
        self.step(start=True)
        (self.wiki / '0000.md').touch()
        self.assertEqual(self.step(start=True), 0)
        self.assertEqual(self.visit.call_count, 1)

    def test_a_card_changed_behind_the_sweep_is_visited_once_more(self):
        self.cards(51)
        self.step(start=True)
        (self.wiki / '0000.md').write_text('another revision')
        self.assertEqual(self.step(), 0)
        self.assertEqual(self.visit.call_count, 52)

    def test_sweep_only_passes_request_no_census(self):
        self.cards(101)
        self.step(start=True)
        self.assertEqual(self.step(), 30)
        self.census.assert_not_called()
        self.child.assert_not_called()
        self.assertEqual(self.visit.call_count, 100)

    def test_a_pending_vector_scan_still_requests_the_lifecycle(self):
        self.cards(51)
        self.step(start=True, vector=True)
        self.census.assert_called_once_with(self.bound[0], 'session_start', delay=30)
        self.assertEqual(self.step(), 0)
        self.assertEqual(self.visit.call_count, 51)

    def test_a_pair_survives_each_interruption_of_the_sweep(self):
        enqueue = pipeline.queue_dedup_pairs
        for stage in ('marker', 'before', 'after', 'overlay', 'wake'):
            with self.subTest(stage=stage):
                self.cards(2, BODY + stage)
                self.paid.reset_mock()
                self.census.reset_mock()
                self.step_interrupted(stage, enqueue)
                self.assertTrue(self.marker())
                self.assertEqual(len(pipeline.dedup_queue(self.root)), int(stage in ('after', 'overlay')))
                for _ in range(3):
                    if not self.step():
                        break
                self.assertEqual(pipeline.dedup_queue(self.root), [])
                self.assertEqual(self.paid.call_count, 1)
                self.assertFalse(self.marker())
                self.census.assert_not_called()

    def step_interrupted(self, stage, enqueue):
        def interrupt(*args, **kwargs):
            if stage == 'after':
                enqueue(*args, **kwargs)
            if stage == 'wake':
                queue = runtime.wake_queue()
                self.assertEqual(queue.offer(*args, delay=kwargs['delay']), 'queued')
                self.assertEqual(len(queue.pending()), 1)
            raise Interrupted()
        obj, name = {'marker': (overlay, 'refresh'), 'overlay': (engines, 'extractor_settings'),
                     'wake': (runtime, 'request')}.get(stage, (pipeline, 'queue_dedup_pairs'))
        with patch.object(obj, name, side_effect=interrupt), self.assertRaises(Interrupted):
            self.step(start=True)

    def test_every_pair_of_a_cluster_is_judged_once(self):
        self.cards(4, BODY)
        for n in range(6):
            if not self.step(start=n == 0):
                break
        self.assertEqual(self.paid.call_count, 6)
        self.assertFalse(self.marker())
        self.cache.unlink()
        self.assertEqual(self.step(start=True), 0)
        self.assertEqual(self.paid.call_count, 6)

    def test_an_unsnapshottable_pair_ends(self):
        self.cards(2, BODY + ' ' * (129 * 1024))
        with patch.object(pipeline, 'queue_dedup_pairs', wraps=pipeline.queue_dedup_pairs) as enqueue:
            self.assertEqual(self.step(start=True), 30)
            self.assertIn(self.step(), (0, 30))
            self.assertEqual(self.step(), 0)
            self.assertIn(enqueue.call_count, (1, 2))
        self.assertFalse(self.marker())
        self.paid.assert_not_called()

    def test_a_card_whose_lookup_never_finishes_is_passed(self):
        self.cards(3)
        with patch.object(overlay, 'overlay_paths', return_value=None):
            self.assertEqual([self.step(start=i == 0) for i in range(3)], [30, 30, 0])
        self.assertEqual(self.visit.call_count, 3)
        self.assertFalse(self.marker())

    def test_a_late_review_still_starts_the_sweep(self):
        self.cards(51)
        self.step(start=True, late=True)
        self.assertTrue(self.marker())
        self.assertEqual(self.visit.call_count, 50)

    def test_a_corrupt_overlay_is_rebuilt_by_the_next_use(self):
        self.cards(1)
        self.step(start=True)
        self.cache.write_bytes(b'broken sqlite')
        with self.assertRaises(sqlite3.DatabaseError), overlay.overlay(self.root, self.bound):
            pass
        self.assertFalse(self.cache.exists())
        self.step(start=True)
        self.assertEqual(self.visit.call_count, 2)

    def test_tagged_1118_lifecycle_request_runs_one_census(self):
        writer = self.tagged('workspace', 'lifecycle_requests')
        self.cards(51)
        for i, kind in enumerate(('delayed', 'dead', 'alive'), 1):
            with self.subTest(kind=kind):
                if self.cache.exists():
                    self.cache.unlink()
                with patch('time.time_ns', return_value=time.time_ns() - 10**11):
                    writer.record(self.root, 'session_start', delay=30 if kind == 'delayed' else 0)
                    if kind != 'delayed':
                        self.assertIsNotNone(writer.claim(self.root))
                if kind == 'alive':
                    self.assertEqual(service._run_service_lifecycle(self.root, self.bound)['reason'], 'owner_busy')
                with patch.dict(os.environ, QMD_FORCE_DEAD_PIDS=str(os.getpid()) if kind == 'dead' else ''), \
                        patch('time.time_ns', return_value=time.time_ns() + (601 if kind == 'alive' else 0)*10**9):
                    self.assertEqual(self.step(), 30)
                    self.assertEqual(self.step(), 0)
                    self.assertEqual(self.child.call_count, i)
        self.census.assert_not_called()

    def test_sweep_advances_while_a_failed_pair_waits_for_its_next_attempt(self):
        self.cards(301)
        self.queue()
        self.paid.return_value = (None, 'timeout', 1)
        now = time.time()
        delays = []
        for n in range(7):
            with patch('time.time', return_value=now + 600*n):
                self.step(start=n == 0 or self.census.called)
            offer = self.census if self.census.called else self.wake
            delays.append(offer.call_args.kwargs['delay'])
        self.assertEqual((self.paid.call_count, delays, self.visit.call_count), (3, [600, 600, 30, 600, 30, 30, 600], 301))
        self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)
        self.assertFalse(self.marker())
        self.census.assert_not_called()

    def test_prepared_discard_retries_without_stopping_the_sweep(self):
        import hashlib
        self.cards(51)
        target = self.project.publish_card_text('held.md', BODY)
        key = target.relative_to(self.root).as_posix()
        pipeline.queue_dedup_pairs(self.root, [{'pageA': 'held.md', 'pageB': '0000.md', 'score': 1}])
        with pipeline.open_pipeline(self.root) as store:
            job = store.append_first_review({'targetPath': key})
            store.claim_jobs('verify', os.getpid(), 'fixture')
            with patch.object(store, '_execute_discard_stages_2_to_4', side_effect=Interrupted), \
                    self.assertRaises(Interrupted):
                store.discard_card_exchange(self.root, self.wiki, key, 'discarded',
                    expected_sha=hashlib.sha256(target.read_bytes()).hexdigest(), job_id=job,
                    claim_token='fixture', host_fingerprint='fixture', verdict_proof='x',
                    verdict_row={}, kept_proof='y', kept_row={})
            self.assertTrue(store.has_prepared_discard_intent(key))
        with patch.object(type(store), 'recover_discard_intents', side_effect=OSError):
            self.assertEqual([self.step(start=n == 0) for n in range(3)], [30, 60, 60])
        self.assertEqual(self.visit.call_count, 52)
        self.assertFalse(self.marker())
        self.paid.assert_not_called()

    def test_identity_refresh_preserves_the_sweep_after_a_dropped_wake(self):
        self.cards(51)
        self.wake.return_value = {'status': 'deferred_queue_capacity'}
        self.step(start=True)
        self.bound[0]['installId'] = 'b'*32
        with overlay.opened_directory(self.wiki) as fd, overlay.overlay(self.root, self.bound) as db:
            overlay.refresh(db, fd, self.bound, self.wiki, time.monotonic()+6)
        self.assertTrue(self.marker())
        self.wake.return_value = {'status': 'queued'}
        self.assertEqual([self.step(), self.step()], [30, 0])
        self.assertEqual(self.visit.call_count, 101)
        self.paid.assert_not_called()

    def test_damaged_ledger_does_not_discard_the_overlay(self):
        self.cards(51)
        self.step(start=True)
        self.cards(2, BODY)
        with patch.object(pipeline, 'queue_dedup_pairs', side_effect=sqlite3.DatabaseError('damaged ledger')):
            self.step()
        self.assertTrue(self.marker())
        self.paid.assert_not_called()
        self.assertEqual(self.step(), 30)
        self.assertEqual(self.paid.call_count, 1)

    def test_first_request_survives_before_the_marker(self):
        self.cards(2, BODY)
        self.tagged('workspace', 'lifecycle_requests').record(self.root, 'session_start')
        with patch.object(overlay, 'overlay', side_effect=Interrupted), self.assertRaises(Interrupted):
            self.step()
        with patch.dict(os.environ, QMD_FORCE_DEAD_PIDS=str(os.getpid())):
            self.assertEqual(workspace.claim_lifecycle(self.root, state=True), 'pending')
            self.assertEqual([self.step(), self.step()], [30, 0])
        self.assertEqual(self.paid.call_count, 1)

    def test_missing_pair_returns_with_identical_bytes(self):
        self.cards(2, BODY)
        target = self.wiki / '0001.md'
        with patch.dict(os.environ, QMD_DEDUP_JUDGE='off'):
            self.assertEqual([self.step(start=True), self.step()], [30, 0])
        self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)
        target.unlink()
        self.assertEqual(self.step(), 0)
        self.assertEqual(pipeline.dedup_queue(self.root), [])
        self.paid.assert_not_called()
        target.write_text(BODY)
        for _ in range(3):
            self.step(start=True)
            self.step()
        self.assertEqual(self.paid.call_count, 1)
        self.assertFalse(self.marker())
        self.assertEqual(pipeline.dedup_queue(self.root), [])

    def test_sigkill_during_refresh_recovers_hot_journal(self):
        import signal
        import sys
        self.cards(120)
        self.step(start=True)
        for i in range(80):
            (self.wiki / f'new{i}.md').write_text(f'added{i} ' * 350)
        # Force SQLite to spill dirty pages to disk before the first lookup.
        child = """
import os, signal, sys, time
from pathlib import Path
from unittest.mock import patch
from memvane.wiki.compile import wiki_compile_retrieval as overlay
from memvane.wiki.workspace import api as workspace
root, wiki = map(Path, sys.argv[1:])
bound = ({'projectRoot': str(root), 'installId': 'a'*32, 'recallSettings': {'skipPaths': []}}, {})
refresh = overlay.refresh
def spill(db, *args):
    db.execute('PRAGMA cache_size=4')
    db.execute('PRAGMA cache_spill=4')
    return refresh(db, *args)
with patch.object(workspace, 'recheck'), patch.object(overlay, 'refresh', spill), \\
        patch.object(overlay, '_local_duplicate_for', lambda *_: os.kill(os.getpid(), signal.SIGKILL)):
    overlay.local_duplicate_pairs(root, wiki, bound, time.monotonic()+30, None, None)
"""
        result = subprocess.run([sys.executable, '-B', '-c', child, str(self.root), str(self.wiki)],
                                cwd=Path(__file__).resolve().parents[5], timeout=45)
        self.assertEqual(result.returncode, -signal.SIGKILL)
        journal = self.cache.with_name('cards.sqlite-journal')
        self.assertGreater(journal.stat().st_size, 512)
        with journal.open('rb') as stream:
            self.assertEqual(stream.read(8), bytes.fromhex('d9d505f920a163d7'))
        self.assertTrue(overlay.sweep_pending(self.root))
        self.assertFalse(journal.exists())
        with closing(sqlite3.connect(self.cache)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM cards').fetchone(), (120,))
        saved = self.cache.rename(self.cache.with_suffix('.saved'))
        self.assertFalse(overlay.sweep_pending(self.root))
        self.assertFalse(self.cache.exists())
        self.cache.symlink_to(saved)
        self.assertFalse(overlay.sweep_pending(self.root))
        self.cache.unlink()
        self.cache.write_bytes(b'foreign')
        self.cache.chmod(0o600)
        self.assertFalse(overlay.sweep_pending(self.root))
        self.assertEqual(self.cache.read_bytes(), b'foreign')
        saved.replace(self.cache)
        self.assertEqual([self.step() for _ in range(3)], [30, 30, 0])
        self.assertEqual(self.visit.call_count, 200)
        self.paid.assert_not_called()

    def test_expired_claim_keeps_vector_request_before_ack(self):
        from memvane.wiki.dedup import api as dedup
        self.census.side_effect = self.real_request
        self.child.side_effect = [{'dedupEligible': True, 'dedupScanPending': True}, {}]
        now = time.time_ns()

        def review(*args, **kwargs):
            nonlocal now
            now += 700 * 10**9
            return 0

        with patch('time.time_ns', side_effect=lambda: now), patch.object(dedup, 'review', side_effect=review):
            self.real_request(self.bound[0], 'session_start')
            self.assertEqual(self.step(), 30)
            self.assertEqual(workspace.claim_lifecycle(self.root, state=True), 'none')
            now += 60 * 10**9
            self.assertEqual(workspace.claim_lifecycle(self.root, state=True), 'pending')
            self.step()
            self.assertEqual(self.child.call_count, 2)
            self.assertEqual(workspace.claim_lifecycle(self.root, state=True), 'none')
        self.paid.assert_not_called()

    def test_unusable_overlay_closes_missing_pairs_once(self):
        from memvane.wiki.dedup import api as dedup
        for failure in ('mode', 'link', 'directory', 'schema', 'scan'):
            with self.subTest(failure=failure), patch.object(dedup, 'log') as log:
                self.queue(2)
                self.step_setup_cache()
                (self.wiki / '0000.md').unlink()
                backup = self.home / 'copy'
                if failure == 'link':
                    os.link(self.cache, backup)
                elif failure == 'directory':
                    self.cache.parent.chmod(0o755)
                elif failure == 'schema':
                    with closing(sqlite3.connect(self.cache)) as db:
                        db.execute('PRAGMA user_version=2')
                else:
                    self.cache.chmod(0o644)
                workspace.request_sync.reset_mock()
                try:
                    self.assertEqual(self.step(start=failure == 'scan'), 0)
                    self.assertEqual(pipeline.dedup_queue(self.root), [])
                    self.assertEqual(workspace.request_sync.call_count, 2)
                    log.assert_called_once()
                    self.paid.assert_not_called()
                finally:
                    self.cache.parent.chmod(0o700)
                    backup.unlink(missing_ok=True)
                    self.cache.unlink()
                    for pair in pipeline.dedup_queue(self.root):
                        pipeline.finish_dedup_pair(self.root, pair['pairKey'])

    def step_setup_cache(self):
        with overlay.overlay(self.root, self.bound):
            pass

    def test_locked_cache_or_failed_close_never_wakes_sync_before_retry(self):
        self.queue()
        self.step_setup_cache()
        (self.wiki / '0001.md').unlink()
        with closing(sqlite3.connect(self.cache)) as db:
            db.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.step(), 30)
            workspace.request_sync.assert_not_called()
            db.rollback()
        for obj, name, error in (
                (overlay, 'revisit_missing_pair', sqlite3.OperationalError('database table is locked: swept')),
                (overlay, 'revisit_missing_pair', sqlite3.OperationalError('database is busy')),
                (pipeline, 'finish_dedup_pair', OSError('write failed')),
                (pipeline, 'finish_dedup_pair', ValueError('ledger unavailable'))):
            with self.subTest(error=error), patch.object(obj, name, side_effect=error):
                self.assertEqual(self.step(), 30)
                workspace.request_sync.assert_not_called()
                self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)
        self.assertEqual(self.step(), 0)
        workspace.request_sync.assert_called_once()
        self.assertEqual(pipeline.dedup_queue(self.root), [])
        self.paid.assert_not_called()

    def test_overlay_rebuild_after_missing_pair_revisits_identical_bytes(self):
        self.cards(2, BODY)
        with patch.dict(os.environ, QMD_DEDUP_JUDGE='off'):
            self.assertEqual([self.step(start=True), self.step()], [30, 0])
        target = self.wiki / '0001.md'
        target.unlink()
        self.cache.chmod(0o644)
        self.assertEqual(self.step(), 0)
        self.assertEqual(pipeline.dedup_queue(self.root), [])
        self.cache.chmod(0o600)
        target.write_text(BODY)
        self.assertEqual(self.step(start=True), 0)
        self.paid.assert_not_called()
        self.cache.unlink()
        self.assertEqual([self.step(start=True), self.step()], [30, 0])
        self.assertEqual(self.paid.call_count, 1)

    def test_expired_claim_keeps_plain_request_once(self):
        from memvane.wiki.dedup import api as dedup
        now = time.time_ns()
        for phase in ('child', 'review'):
            def request(*args, **kwargs):
                nonlocal now
                now += 700 * 10**9
                self.assertEqual(self.real_request(self.bound[0], 'source_edit'), 'recorded')
                self.assertEqual(self.real_request(self.bound[0], 'session_start'), 'coalesced')
                return {} if phase == 'child' else 0

            with self.subTest(phase=phase), patch('time.time_ns', side_effect=lambda: now):
                self.child.reset_mock()
                self.real_request(self.bound[0], 'session_start')
                self.wake.reset_mock()
                with patch.object(dedup, 'review', side_effect=request if phase == 'review' else None, return_value=0):
                    self.child.side_effect = request if phase == 'child' else None
                    service._run_service_lifecycle(self.root, self.bound)
                    self.child.side_effect = None
                self.wake.assert_called_once_with('laya-compile', str(self.root), start=False)
                self.step()
                self.step()
                self.assertEqual(self.child.call_count, 2)
                self.assertEqual(workspace.claim_lifecycle(self.root, state=True), 'none')
                self.paid.assert_not_called()

    def test_vector_pass_uses_thirty_seconds_while_a_pair_waits(self):
        self.queue()
        self.paid.return_value = (None, 'resource_deferred', 75)
        with patch('time.time', return_value=1800000000):
            self.assertEqual(self.step(), 600)
            self.step(start=True, vector=True)
            self.assertEqual(self.census.call_args.kwargs['delay'], 30)
            self.paid.assert_called_once()

    def test_owner_busy_at_reservation_retries_compile_and_vector_in_thirty_seconds(self):
        self.queue()
        with patch.object(workspace, 'recheck', side_effect=ResourceDeferred('owner_busy')):
            self.assertEqual(self.step(), 30)
            self.step(start=True, vector=True)
            self.assertEqual(self.census.call_args.kwargs['delay'], 30)
        self.paid.assert_not_called()
        self.assertEqual(pipeline.dedup_queue(self.root)[0]['payload'], {})
        self.assertEqual(self.step(), 0)
        self.paid.assert_called_once()
        self.assertEqual(pipeline.dedup_queue(self.root), [])

    def test_only_overlay_contention_gets_a_short_exception_retry(self):
        from memvane.wiki.dedup import api as dedup
        self.queue()
        with patch.object(dedup, 'review', side_effect=sqlite3.OperationalError('database is locked')):
            self.assertEqual(self.step(), 600)
        with patch.object(overlay, 'revisit_missing_pair', side_effect=sqlite3.OperationalError('database is locked')):
            (self.wiki / '0001.md').unlink()
            self.assertEqual(self.step(), 30)
        self.paid.assert_not_called()
        workspace.request_sync.assert_not_called()

    def test_lock_faults_block_payment_until_repaired(self):
        for kind in ('mode', 'symlink', 'unreadable'):
            with self.subTest(kind=kind):
                self.queue()
                (self.wiki / '0000.md').write_text(kind)
                self.paid.reset_mock()
                publish = self.root / '.topical-publish.lock'
                if kind == 'unreadable':
                    with workspace.card_write_lock(self.root) as path:
                        lock = path
                    lock.chmod(0)
                else:
                    lock = publish
                    lock.unlink(missing_ok=True)
                    if kind == 'mode':
                        lock.touch()
                        lock.chmod(0o644)
                    else:
                        lock.symlink_to(self.wiki / '0000.md')
                try:
                    self.assertEqual(self.step(), 600)
                    self.paid.assert_not_called()
                    self.assertEqual(pipeline.dedup_queue(self.root)[0]['payload'], {})
                finally:
                    lock.unlink()
                self.assertEqual(self.step(), 0)
                self.paid.assert_called_once()
                self.assertEqual(pipeline.dedup_queue(self.root), [])
