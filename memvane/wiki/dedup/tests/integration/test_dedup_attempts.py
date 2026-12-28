"""Durable attempts around a fake extractor, with a real pair ledger and injected clock."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch

from memvane.wiki.compile import api as compile_api
from memvane.wiki.dedup import wiki_dedup_review as review, wiki_dedup_resolve as resolver
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.project import make_project

OK = ({'verdict': 'distinct'}, '', 0)
FAILED = (None, 'resource_deferred', 75)
UNKNOWN = (None, 'extractor_failed', 127)
BODY = 'The database retry window is ten minutes for every writer.\n'


class Attempts(FixtureCase):
    def setUp(self):
        super().setUp()
        project = make_project(self.home, git=False)
        self.root, self.wiki = project.root, project.wiki
        self.wiki.mkdir(exist_ok=True)
        self.bound = ({'projectRoot': str(self.root), 'installId': 'a'*32,
                       'journalPath': str(self.home / 'journal.sqlite'), 'recallSettings': {'skipPaths': []},
                       'collections': [{'role': 'wiki', 'sourceRoot': str(self.wiki)}]}, {})
        self.now = 1800000000
        self.stub(time, 'time', side_effect=lambda: self.now)
        self.stub(workspace, 'selected', return_value=self.bound)
        self.recheck = self.stub(workspace, 'recheck')
        self.stub(workspace, 'request_sync')
        self.call = self.stub(engines, 'run_extractor', return_value=OK)
        self.page = self.wiki / '000.md'
        self.queue(1)

    def stub(self, module, name, **kwargs):
        item = patch.object(module, name, **kwargs)
        self.addCleanup(item.stop)
        return item.start()

    def queue(self, count):
        rows = []
        for i in range(count+1):
            name = f'{i:03}.md'
            (self.wiki / name).write_text(f'Card {i} body.')
            if i:
                rows.append(dict(pageA='000.md', pageB=name, score=0.99))
        pipeline.queue_dedup_pairs(self.root, rows)

    def payload(self):
        return pipeline.dedup_queue(self.root)[0]['payload']

    def step(self, *, scan=False, seconds=120):
        return review.run(str(self.root), deadline=time.monotonic()+seconds,
                          local_pairs=compile_api.local_duplicate_pairs if scan else None)

    def test_invalid_attempt_values_do_not_block_the_queue(self):
        values = [(None, 'soon'), ('one', None), (True, False), (-1, self.now), (2.5, self.now-0.5), (2, 'bad')]
        self.queue(len(values))
        with pipeline.open_pipeline(self.root) as store:
            for row, (count, due) in zip(store.dedup_pairs(), values):
                payload = {'judgeAttempts': count, 'judgeDue': due}
                self.assertTrue(store.update_dedup_pair_payload(row['pairKey'], payload))
        rows = pipeline.dedup_queue(self.root)
        self.assertEqual(self.step(), 0)
        self.assertEqual(self.call.call_count, len(values))
        self.assertEqual(pipeline.dedup_queue(self.root), [])
        self.assertEqual([review._pair_entry(row)['_attempt'] for row in rows],
                         [{}, {}, {}, {'judgeDue': self.now}, {'judgeDue': self.now-0.5}, {'judgeAttempts': 2}])
        with pipeline.open_pipeline(self.root) as store:
            for row in store.dedup_pairs(state='done'):
                self.assertEqual(set(row['payload']), {'_review'})

    def test_due_pair_between_waiters_runs_and_shortest_wait_wins(self):
        self.queue(3)
        with pipeline.open_pipeline(self.root) as store:
            for n, seconds in enumerate((500, -1, 200), 1):
                key = store.dedup_pair_key('000.md', f'{n:03}.md')
                self.assertTrue(store.update_dedup_pair_payload(
                    key, {'judgeAttempts': n, 'judgeDue': self.now + seconds}))
        self.assertEqual(self.step(), 200)
        self.call.assert_called_once()
        self.assertEqual(self.call.call_args.args[1]['pageB']['path'], '002.md')
        self.assertEqual([r['pageB'] for r in pipeline.dedup_queue(self.root)], ['001.md', '003.md'])

    def test_extraction_holds_neither_lock_nor_ledger_writer(self):
        def acquire():
            with workspace.card_write_lock(self.root, blocking=False), workspace.mutation_lock(self.root, blocking=False):
                with closing(sqlite3.connect(pipeline.pipeline_db_path(self.root), timeout=0)) as db:
                    db.execute('BEGIN IMMEDIATE')
                    db.rollback()

        def extract(*args):
            # The wiki mutation lock is reentrant on the calling thread.
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(acquire).result()
            return OK

        self.call.side_effect = extract
        self.assertEqual(self.step(), 0)
        self.call.assert_called_once()

    def test_short_pass_logs_once_skips_reservation_locks_and_still_closes_missing(self):
        self.queue(4)
        self.stub(time, 'monotonic', return_value=100)
        with patch.object(review.scan, 'log') as log, patch.object(
                workspace, 'card_write_lock', wraps=workspace.card_write_lock) as card, patch.object(
                workspace, 'mutation_lock', wraps=workspace.mutation_lock) as mutation:
            self.assertEqual(self.step(seconds=29), 30)
            card.assert_not_called()
            mutation.assert_not_called()
            log.assert_called_once_with('DEFER: duplicate review (insufficient time)')
        (self.wiki / '004.md').unlink()
        self.assertEqual(self.step(seconds=29), 30)
        self.assertEqual([r['payload'] for r in pipeline.dedup_queue(self.root)], [{}, {}, {}])
        self.call.assert_not_called()

    def test_reservation_is_visible_before_extraction(self):
        def extract(*args):
            self.assertEqual(self.payload(), {'judgeAttempts': 1, 'judgeDue': self.now + 600})
            return OK
        self.call.side_effect = extract
        self.assertEqual(self.step(), 0)
        self.call.assert_called_once()
        self.assertEqual(pipeline.dedup_queue(self.root), [])

    def test_readonly_ledger_cannot_start_a_call(self):
        ledger = pipeline.pipeline_db_path(self.root)
        ledger.chmod(0o400)
        try:
            self.assertEqual(self.step(), 600)
            self.call.assert_not_called()
            self.assertEqual(self.payload(), {})
        finally:
            ledger.chmod(0o600)

    def test_failed_update_or_closed_pair_cannot_start_a_call(self):
        with pipeline.open_pipeline(self.root) as store:
            writer = type(store)
        with patch.object(writer, 'update_dedup_pair_payload', side_effect=sqlite3.OperationalError('disk full')):
            self.assertEqual(self.step(), 600)
            self.call.assert_not_called()
            self.assertEqual(self.payload(), {})
        original = review.scan.save_review_checkpoint

        def close(root, key, payload, state):
            pipeline.finish_dedup_pair(root, key)
            return original(root, key, payload, state)

        with patch.object(review.scan, 'save_review_checkpoint', side_effect=close):
            self.assertEqual(self.step(), 600)
            self.call.assert_not_called()
            self.assertEqual(pipeline.dedup_queue(self.root), [])

    def test_exception_after_payment_leaves_the_attempt(self):
        for fault in ('value', 'lock', 'recheck'):
            with self.subTest(fault=fault):
                self.page.write_text(fault)
                lock = self.root / '.topical-publish.lock'
                lock.touch(mode=0o600)
                self.call.reset_mock()

                def fail(*args):
                    if fault == 'value':
                        raise ValueError('lost answer')
                    if fault == 'lock':
                        lock.chmod(0o644)
                    else:
                        self.recheck.side_effect = ValueError('route changed')
                    return OK

                self.call.side_effect = fail
                with self.assertRaises((ValueError, OSError)):
                    self.step()
                self.recheck.side_effect = None
                lock.chmod(0o600)
                self.call.side_effect = None
                for _ in range(10):
                    self.step()
                    self.now += 60
                self.assertEqual(self.call.call_count, 1)
                self.assertEqual(self.payload()['judgeAttempts'], 1)
                self.step()
                self.queue(1)

    def test_killed_before_or_after_call_waits_until_due(self):
        child = """
import json, os, signal, sys
from unittest.mock import patch
from memvane.wiki.dedup import wiki_dedup_review as review
from memvane.wiki.engines import api as engines
from memvane.wiki.workspace import api as workspace

root, bound, now, phase = sys.argv[1:]
def die(*args, **kwargs):
    print(call.call_count, flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
target = (review, 'judge_with_cli') if phase == 'before' else (review.resolver, 'resolve_entry')
with patch.object(workspace, 'selected', return_value=json.loads(bound)), patch.object(workspace, 'recheck'), \\
     patch('time.time', return_value=int(now)), patch.object(*target, side_effect=die), \\
     patch.object(engines, 'run_extractor', return_value=({'verdict': 'distinct'}, '', 0)) as call:
    review.run(root)
"""
        for phase in ('before', 'after'):
            with self.subTest(phase=phase):
                self.queue(1)
                self.page.write_text(phase)
                self.call.reset_mock()
                proc = subprocess.run([sys.executable, '-B', '-c', child, str(self.root), json.dumps(self.bound),
                                       str(self.now), phase], cwd=Path(__file__).resolve().parents[5],
                                      capture_output=True, text=True, timeout=45)
                self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr)
                self.assertEqual(proc.stdout.strip(), '0' if phase == 'before' else '1')
                self.assertEqual(self.payload(), {'judgeAttempts': 1, 'judgeDue': self.now+600})
                self.now += 599
                self.assertEqual(self.step(), 30)
                self.call.assert_not_called()
                self.now += 1
                self.assertEqual(self.step(), 0)
                self.call.assert_called_once()
                self.assertEqual(pipeline.dedup_queue(self.root), [])

    def test_attempts_back_off_without_a_total_cap(self):
        self.call.return_value = FAILED
        for number, gap in enumerate((600, 1200, 2400, 4800, 9600, 10800, 10800, 10800), 1):
            self.assertEqual(self.step(), 600)
            self.assertEqual(self.payload(), {'judgeAttempts': number, 'judgeDue': self.now+gap})
            self.now += gap
        self.assertEqual(self.call.call_count, 8)
        self.now -= 10800.5
        self.step()
        self.assertEqual(self.call.call_count, 8)
        self.now -= 3*86400
        self.step()
        self.assertEqual(self.call.call_count, 9)
        self.assertEqual(self.payload()['judgeAttempts'], 9)

    def test_stored_verdict_replaces_reservation_even_if_close_fails(self):
        self.call.side_effect = [FAILED, FAILED, OK]
        for gap in (600, 1200):
            self.step()
            self.now += gap
        self.assertEqual(self.payload()['judgeAttempts'], 2)
        with patch.object(pipeline, 'finish_dedup_pair', return_value=False):
            self.assertEqual(self.step(), 30)
            self.assertEqual(set(self.payload()), {'_review'})
        self.assertEqual(self.step(), 0)
        self.assertEqual(self.call.call_count, 3)

    def test_no_start_restores_previous_payload_and_cooling_does_not_write(self):
        self.call.return_value = FAILED
        self.step()
        before = self.payload()
        self.assertEqual(before['judgeAttempts'], 1)
        self.now += 600
        for evidence, reason, code, delay in (('cli_absent', 'extractor_failed', 127, 0),
                                              ('admission', 'resource_deferred', 75, 600)):
            self.call.return_value = (None, type('Reason', (str,), {'evidence': evidence})(reason), code)
            self.assertEqual(self.step(), delay)
            self.assertEqual(self.payload(), before)
        self.call.reset_mock()
        review.judge.set_cooldown(self.root, 600)
        with patch.object(review.scan, 'save_review_checkpoint') as write:
            for _ in range(9):
                self.now += 60
                self.assertEqual(self.step(), 600)
            write.assert_not_called()
        self.call.assert_not_called()
        self.assertEqual(self.payload(), before)

    def test_unconfirmed_127_falls_through_and_keeps_the_attempt(self):
        denied = type('Reason', (str,), {'evidence': 'admission'})('resource_deferred')
        self.call.side_effect = [UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, (None, denied, 75), UNKNOWN, OK]
        self.assertEqual(self.step(), 600)
        self.assertEqual(self.call.call_count, 3)
        self.assertEqual(self.payload()['judgeAttempts'], 1)
        self.now += 60
        self.step()
        self.assertEqual(self.call.call_count, 3)
        self.now += 540
        self.assertEqual(self.step(), 600)
        self.assertEqual(self.payload()['judgeAttempts'], 2)
        self.now += 1200
        self.assertEqual(self.step(), 0)
        self.assertEqual([c.args[1]['engine'] for c in self.call.call_args_list],
                         ['codex', 'claude', 'hermes', 'codex', 'claude', 'codex', 'claude'])
        self.assertEqual(pipeline.dedup_queue(self.root), [])

    def test_checkpoint_failure_still_holds_all_twenty_pairs(self):
        self.queue(20)
        with patch.object(resolver, 'save_review_checkpoint', return_value=False), \
             patch.object(resolver, 'record_skip', return_value=False):
            for _ in range(61):
                self.assertEqual(self.step(), 600)
                self.now += 60
        self.assertEqual(self.call.call_count, 7)
        rows = pipeline.dedup_queue(self.root)
        self.assertEqual(len(rows), 20)
        self.assertEqual(sum(r['payload'].get('judgeAttempts', 0) for r in rows), 7)

    def test_waiting_pair_does_not_hold_other_batches_or_scans(self):
        self.call.side_effect = [FAILED, FAILED]
        self.step()
        self.now += 600
        self.step()
        self.call.side_effect = None
        self.queue(41)
        self.assertEqual([self.step() for _ in range(5)], [30]*5)
        self.assertEqual(self.call.call_count, 42)
        self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)
        with patch.object(review, '_queue_local_pairs', return_value=True):
            self.assertEqual(self.step(scan=True), 30)
        self.now += 900
        self.assertEqual(self.step(), 300)
        self.assertEqual(self.call.call_count, 42)

    def test_twenty_repeated_failures_cannot_starve_later_pairs(self):
        self.queue(23)
        self.call.side_effect = lambda argv, data, *args: FAILED if data['pageB']['path'] < '021.md' else OK
        for _ in range(21):
            self.step()
            self.now += 600
        rows = pipeline.dedup_queue(self.root)
        self.assertEqual(len(rows), 20)
        self.assertEqual(sorted(r['payload']['judgeAttempts'] for r in rows), [1]*19+[2])
        self.assertEqual(self.call.call_count, 24)

    def test_waiting_pair_can_close_for_missing_or_suppressed_cards(self):
        self.queue(2)
        self.call.return_value = FAILED
        self.step()
        self.step()
        self.assertEqual([row['payload']['judgeAttempts'] for row in pipeline.dedup_queue(self.root)], [1, 1])
        (self.wiki / '001.md').unlink()
        row = pipeline.dedup_queue(self.root)[1]
        self.assertTrue(resolver.record_skip(self.root, self.wiki, self.root/'.memvane/compile', row))
        self.assertEqual(self.step(), 0)
        self.assertEqual(pipeline.dedup_queue(self.root), [])
        self.assertEqual(self.call.call_count, 2)

    def test_changed_card_cannot_reset_the_attempt(self):
        def change(*args):
            self.page.write_text(f'Changed during call {self.call.call_count}')
            return OK

        self.call.side_effect = change
        for _ in range(61):
            self.step()
            self.now += 60
        self.assertEqual(self.call.call_count, 3)
        self.assertEqual(self.payload()['judgeAttempts'], 3)

    def test_repeated_returns_keep_attempts_through_lexical_scan(self):
        for failure in (FAILED, ValueError('lost verdict')):
            with self.subTest(failure=failure):
                self.call.reset_mock()
                self.call.side_effect = [failure]*6
                body = BODY + type(failure).__name__
                self.queue(1)
                for page in self.wiki.glob('*.md'):
                    page.write_text(body)
                for _ in range(6):
                    try:
                        self.step(scan=True)
                    except ValueError as exc:
                        self.assertEqual(str(exc), 'lost verdict')
                    self.page.unlink()
                    self.step(scan=True)
                    self.assertEqual(pipeline.dedup_queue(self.root), [])
                    self.page.write_text(body)
                    self.now += 120
                self.step(scan=True)
                self.assertEqual(self.call.call_count, 2)
                self.assertEqual(self.payload()['judgeAttempts'], 2)
                self.now += 1200
                self.call.side_effect = None
                self.step()

    def test_budget_is_checked_under_lock_but_not_for_free_closure(self):
        with patch('time.monotonic', return_value=100) as clock:
            self.recheck.side_effect = lambda *_: setattr(clock, 'return_value', 191)
            self.assertEqual(self.step(), 30)
            self.assertEqual(self.payload(), {})
            self.recheck.assert_called()
            self.page.unlink()
            self.assertEqual(self.step(seconds=20), 0)
            self.assertEqual(pipeline.dedup_queue(self.root), [])
            self.call.assert_not_called()
