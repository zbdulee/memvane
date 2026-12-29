"""M8 (worker request): every state of a full-worker request under every event.

Real writers: the hook's ``launch``, the dispatcher's ``learning_worker_step``
and the owned child's ``_settle_owned``. The owned child is a tiny process
that only holds the inherited lease; no teacher, trainer or wake queue runs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from memvane.learning.context_learning import shared_root, shared_dispatch, shared_run
from memvane.learning.context_learning.state_model import ABSENT, M8

REAL_POPEN = subprocess.Popen


class WorkerRequestTable(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': '', 'QMD_SANDBOX': '', 'QMD_SHARED_GOLD_ONLY': ''})
        env.start()
        self.addCleanup(env.stop)
        self.children = []
        self.addCleanup(self.reap)

    def reap(self):
        for child in self.children:
            if child.poll() is None:
                child.communicate(b'')
        self.children.clear()

    def fresh(self):
        self.reap()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        base.chmod(0o700)
        self.root, self.project = base / 'shared', base / 'project'
        self.root.mkdir(mode=0o700)
        self.project.mkdir()

    def spawn(self, argv, **kw):
        child = REAL_POPEN([sys.executable, '-B', '-c', 'import sys;sys.stdin.read()'], stdin=subprocess.PIPE,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                           pass_fds=kw['pass_fds'])
        self.children.append(child)
        return child

    # -- the real writers ----------------------------------------------------------
    def launch(self):
        with patch.object(shared_root, '_policy', return_value={'checked': True}), \
                patch.object(shared_root, '_safe_root', return_value=self.root), \
                patch.object(shared_run, 'telemetry_emit'), \
                patch('memvane.runtime.api.request', return_value={'status': 'queued'}):
            self.assertEqual(shared_run.launch({}, self.project), {'status': 'queued'})

    def step(self):
        answer = shared_dispatch.learning_worker_step(self.root, self.project, 7, spawn=self.spawn)
        self.reap()  # The owned child ends: its lease is free for the next step.
        return answer

    def child_ends(self, status):
        request = shared_dispatch._full_worker_request(self.root)
        state = shared_dispatch._full_worker_state(self.root, request['nonce'])
        with patch('memvane.runtime.api.request', return_value={'status': 'queued'}):
            return shared_dispatch._settle_owned(self.root, shared_dispatch.FULL_WORKER_STATE, state, {'status': status}, self.project)

    def observed(self):
        request = shared_dispatch._full_worker_request(self.root)
        if request is None:
            return ABSENT
        state = shared_dispatch._full_worker_state(self.root, request['nonce'])
        if state['outcome'] is not None:
            return 'acknowledged' if state['acked'] else 'settled'
        return 'last_start' if state['starts'] >= shared_dispatch.MAX_FULL_WORKER_STARTS else 'open'

    def build(self, state):
        self.fresh()
        if state == ABSENT:
            return
        self.launch()
        if state in ('last_start',):
            for _ in range(shared_dispatch.MAX_FULL_WORKER_STARTS):
                self.assertEqual(self.step()['status'], 'started')
        elif state in ('settled', 'acknowledged'):
            self.assertEqual(self.step()['status'], 'started')
            self.child_ends('drained')
            if state == 'acknowledged':
                self.assertEqual(self.step()['status'], 'settled')

    def drive(self, state, event):
        if event == 'launch':
            self.launch()
        elif state == ABSENT:
            self.assertEqual(shared_dispatch._full_step(self.root, self.project, -1, self.spawn), {'status': 'none'})
        elif event == 'third_start':
            if state == 'open':
                for _ in range(shared_dispatch.MAX_FULL_WORKER_STARTS):
                    self.step()
        elif event == 'step':
            if state != 'open':
                self.step()
        elif event in ('child_result', 'child_retry_result'):
            if state in ('open', 'last_start'):
                self.child_ends('drained' if event == 'child_result' else 'deferred_resource')

    def test_every_request_state_under_every_event_ends_where_the_model_says(self):
        cells, driven = 0, set()
        for state in M8.states:
            for event in M8.events:
                with self.subTest(state=state, event=event):
                    self.build(state)
                    self.assertEqual(self.observed(), state)
                    self.drive(state, event)
                    self.assertEqual(self.observed(), M8.next(state, event))
                cells += 1
                if (state, event) in M8.transitions:
                    driven.add((state, event))
        self.assertEqual(cells, len(M8.states) * len(M8.events))
        self.assertEqual((len(M8.states), len(M8.events)), (5, 5))
        self.assertEqual(driven, set(M8.transitions))

    def test_a_start_below_the_limit_keeps_the_request_open_and_counts(self):
        self.build('open')
        for starts in (1, 2):
            self.assertEqual(self.step(), {'status': 'started', 'mode': 'full', 'starts': starts})
            self.assertEqual(self.observed(), 'open')
        state = json.loads((self.root / shared_dispatch.FULL_WORKER_STATE).read_text())
        self.assertEqual((state['starts'], state['outcome'], state['acked']), (2, None, False))

    def test_an_abandoned_request_says_so_and_a_retry_result_starts_the_count_again(self):
        self.build('last_start')
        self.assertEqual(self.step()['status'], 'abandoned_after_restarts')
        state = json.loads((self.root / shared_dispatch.FULL_WORKER_STATE).read_text())
        self.assertEqual((state['outcome'], state['acked']), ('abandoned_after_restarts', True))
        self.build('last_start')
        answer = self.child_ends('deferred_resource')
        self.assertEqual(answer['learning_retry'], {'status': 'durable_wake_pending'})
        state = json.loads((self.root / shared_dispatch.FULL_WORKER_STATE).read_text())
        self.assertEqual((state['starts'], state['outcome']), (0, None))


    def test_a_child_that_keeps_ending_with_retry_results_settles_the_request_at_the_limit(self):
        from memvane.learning.context_learning import worker_retry
        limit = worker_retry.RETRY_RESULT_LIMIT
        self.assertEqual(limit, 288)
        self.build('open')
        emitted, asked = [], []
        def ends(status):
            request = shared_dispatch._full_worker_request(self.root)
            state = shared_dispatch._full_worker_state(self.root, request['nonce'])
            with patch('memvane.runtime.api.request', side_effect=lambda *a, **k: asked.append(a) or {'status': 'queued'}), \
                    patch('memvane.diagnostics.api.emit', side_effect=lambda event, **f: emitted.append((event, f))), \
                    patch('memvane.journal.api.select_route', return_value={}):
                return shared_dispatch._settle_owned(self.root, shared_dispatch.FULL_WORKER_STATE, state, {'status': status}, self.project)
        # W15 r2 review F-9: retry results of different kinds in a row count together, so a
        # resource deferral or a busy lock in between never starts the count again.
        kinds = ('apply_deferred', 'deferred_resource', 'busy', 'staged_evaluation_deferred')
        for index in range(limit - 1):
            self.assertEqual(ends(kinds[index % len(kinds)])['learning_retry'], {'status': 'durable_wake_pending'})
        self.assertEqual((len(asked), self.observed(), emitted), (limit - 1, 'open', []))
        # The limit: no wake is asked for, the request is settled with the last result, one row says so.
        last = ends('apply_deferred')
        self.assertNotIn('learning_retry', last)
        self.assertEqual((len(asked), self.observed()), (limit - 1, 'settled'))
        self.assertEqual([(event, row['outcome'], row['reason'], row['retries']) for event, row in emitted],
                         [('learning.cycle', 'retry_cap', 'apply_deferred', limit)])
        self.assertEqual(self.step(), {'status': 'settled', 'outcome': 'apply_deferred'})
        self.assertFalse((self.root / worker_retry.NAME).exists())
        # The next hook launch opens a new request, and the count starts over.
        self.launch()
        self.assertEqual(self.observed(), 'open')
        self.assertEqual(ends('deferred_resource')['learning_retry'], {'status': 'durable_wake_pending'})

    def retry(self, state, status='deferred_resource'):
        """One retry result settled while the durable state is ``state``; (kept, rows written)."""
        from memvane.learning.context_learning import worker_retry
        emitted = []
        with patch.object(worker_retry, 'snapshot', return_value=state), \
                patch('memvane.diagnostics.api.emit', side_effect=lambda event, **f: emitted.append((event, f))), \
                patch('memvane.journal.api.select_route', return_value={}):
            return worker_retry.again(self.root, self.project, status, True), emitted

    def test_a_pass_that_moved_starts_the_count_over_and_one_that_did_not_reaches_the_limit(self):
        # Third-party review T-3, review 10: progress is the durable state going forward.
        from memvane.learning.context_learning import worker_retry
        limit = worker_retry.RETRY_RESULT_LIMIT
        self.fresh()
        still = {'M3': {'job': 'deferred'}, 'M4': {'job': 'deferred'}, 'groups': {'job': 4}}
        for _ in range(limit - 1):
            self.assertEqual(self.retry(still), (True, []))
        # The pass that would reach the limit saved more groups: kept, and counted from one.
        further = {**still, 'groups': {'job': 5}}
        self.assertEqual(self.retry(further), (True, []))
        self.assertEqual(json.loads((self.root / worker_retry.NAME).read_text())['count'], 1)
        # Deferrals before any claim change nothing durable: they reach the limit (supervisor's condition).
        for _ in range(limit - 2):
            self.assertEqual(self.retry(further), (True, []))
        kept, emitted = self.retry(further)
        self.assertFalse(kept)
        self.assertEqual([(event, row['outcome'], row['reason'], row['retries']) for event, row in emitted],
                         [('learning.cycle', 'retry_cap', 'deferred_resource', limit)])
        self.assertFalse((self.root / worker_retry.NAME).exists())

    def test_a_state_that_cannot_be_read_neither_moves_nor_clears_the_count(self):
        # Review 11 (W15 F-14): the database is locked on some passes; nothing durable changes.
        import sqlite3
        from contextlib import contextmanager
        from memvane.learning.context_learning import learning_queue, worker_retry
        limit = worker_retry.RETRY_RESULT_LIMIT
        self.fresh()
        database = self.root / 'fixture.sqlite3'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE learning_jobs (job_id TEXT, namespace TEXT, status TEXT)')
            db.execute('CREATE TABLE cycles (cycle_id TEXT, status TEXT)')
            db.execute('CREATE TABLE learning_evaluations (cycle_id TEXT, namespace TEXT, status TEXT)')
            db.execute("INSERT INTO learning_jobs VALUES ('job','scope','staged')")
            db.execute("INSERT INTO cycles VALUES ('job','staged_evaluated')")
            db.execute("INSERT INTO learning_evaluations VALUES ('job','scope','completed')")
        locked = [False]

        class Queue:
            scope = 'scope'

            def __init__(self, root):
                pass

            @contextmanager
            def connect(self):
                if locked[0]:
                    raise sqlite3.OperationalError('database is locked')
                db = sqlite3.connect(database)
                try:
                    yield db
                finally:
                    db.close()
        emitted, kept = [], []
        with patch.object(learning_queue, 'LearningQueue', Queue), \
                patch('memvane.diagnostics.api.emit', side_effect=lambda event, **f: emitted.append((event, f))), \
                patch('memvane.journal.api.select_route', return_value={}):
            for index in range(1, limit + 1):
                locked[0] = index in (1, limit - 1)  # The first read and the one before the limit fail.
                kept.append(worker_retry.again(self.root, self.project, 'busy', True))
        self.assertEqual((kept.count(True), kept[-1]), (limit - 1, False))
        self.assertEqual([(row['outcome'], row['retries']) for _event, row in emitted], [('retry_cap', limit)])

    def test_a_cursor_that_cannot_be_read_neither_moves_nor_clears_the_count(self):
        # Review 12 (W15 F-17): one saved group; the cursor file is unreadable on some passes.
        import sqlite3
        from contextlib import contextmanager
        from memvane.learning.context_learning import learning_queue, worker_retry
        limit = worker_retry.RETRY_RESULT_LIMIT
        self.fresh()
        database = self.root / 'fixture.sqlite3'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE learning_jobs (job_id TEXT, namespace TEXT, status TEXT)')
            db.execute('CREATE TABLE cycles (cycle_id TEXT, status TEXT)')
            db.execute("INSERT INTO learning_jobs VALUES ('job','scope','deferred')")
            db.execute("INSERT INTO cycles VALUES ('job','deferred')")
        cursor = self.root / 'cycles' / 'job' / 'resume' / 'cursor.json'
        cursor.parent.mkdir(parents=True, mode=0o700)
        cursor.write_text('{"next_group": 1}')
        cursor.chmod(0o600)
        self.addCleanup(cursor.chmod, 0o600)

        class Queue:
            scope = 'scope'

            def __init__(self, root):
                pass

            @contextmanager
            def connect(self):
                db = sqlite3.connect(database)
                try:
                    yield db
                finally:
                    db.close()
        emitted, kept = [], []
        with patch.object(learning_queue, 'LearningQueue', Queue), \
                patch('memvane.diagnostics.api.emit', side_effect=lambda event, **f: emitted.append((event, f))), \
                patch('memvane.journal.api.select_route', return_value={}):
            for index in range(1, limit + 1):
                cursor.chmod(0 if index in (1, limit - 1) else 0o600)  # Unreadable first and before the limit.
                kept.append(worker_retry.again(self.root, self.project, 'busy', True))
        self.assertEqual((kept.count(True), kept[-1]), (limit - 1, False))
        self.assertEqual([(row['outcome'], row['retries']) for _event, row in emitted], [('retry_cap', limit)])

    def test_a_count_that_cannot_be_written_settles_the_request_at_once(self):
        # 1.1.x: the count stayed where it was on every result and the request never settled.
        from memvane.learning.context_learning import worker_retry
        self.fresh()
        (self.root / worker_retry.NAME).mkdir()  # Something else sits where the file belongs.
        still = {'M3': {'job': 'deferred'}, 'M4': {'job': 'deferred'}, 'groups': {}}
        kept, emitted = self.retry(still)
        self.assertFalse(kept)
        self.assertEqual([(event, row['outcome'], row['reason'], row['retries'], row['detail'])
                          for event, row in emitted],
                         [('learning.cycle', 'retry_cap', 'deferred_resource', 1, 'retry_count_unwritable')])

    def test_a_count_file_without_a_saved_state_starts_over(self):
        # 1.1.x: a file written before states were kept went on counting with nothing to compare.
        from memvane.learning.context_learning import worker_retry
        limit = worker_retry.RETRY_RESULT_LIMIT
        self.fresh()
        path = self.root / worker_retry.NAME
        # The shape the pre-snapshot writer (3636f3ea..7da2253c) left.
        path.write_text(json.dumps({'schema': 1, 'status': 'busy', 'count': limit - 1}))
        path.chmod(0o600)
        still = {'M3': {'job': 'deferred'}, 'M4': {'job': 'deferred'}, 'groups': {}}
        self.assertEqual(self.retry(still), (True, []))
        saved = json.loads(path.read_text())
        self.assertEqual((saved['count'], saved['state']), (1, still))

    def test_an_open_candidate_older_than_the_newest_rows_that_ends_its_evaluation_is_progress(self):
        # 1.1.x: the snapshot kept only the newest 64 evaluations, so this one was never compared.
        import sqlite3
        from contextlib import contextmanager
        from memvane.learning.context_learning import learning_queue, worker_retry
        limit = worker_retry.RETRY_RESULT_LIMIT
        self.fresh()
        database = self.root / 'fixture.sqlite3'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE learning_jobs (job_id TEXT, namespace TEXT, status TEXT)')
            db.execute('CREATE TABLE cycles (cycle_id TEXT, status TEXT)')
            db.execute('CREATE TABLE learning_evaluations (cycle_id TEXT, namespace TEXT, status TEXT)')
            for index in range(worker_retry.SNAPSHOT_ROWS + 1):
                cycle = 'cycle-%03d' % index
                # The oldest is the open candidate; every newer one was closed.
                db.execute('INSERT INTO learning_jobs VALUES (?,?,?)', (cycle, 'scope', 'staged'))
                db.execute('INSERT INTO cycles VALUES (?,?)', (cycle, 'staged' if index == 0 else 'applied'))
                db.execute('INSERT INTO learning_evaluations VALUES (?,?,?)',
                           (cycle, 'scope', 'running' if index == 0 else 'blocked'))

        class Queue:
            scope = 'scope'

            def __init__(self, root):
                pass

            @contextmanager
            def connect(self):
                db = sqlite3.connect(database)
                try:
                    yield db
                finally:
                    db.commit()
                    db.close()
        emitted, kept = [], []
        with patch.object(learning_queue, 'LearningQueue', Queue), \
                patch('memvane.diagnostics.api.emit', side_effect=lambda event, **f: emitted.append((event, f))), \
                patch('memvane.journal.api.select_route', return_value={}):
            for _ in range(limit - 1):
                kept.append(worker_retry.again(self.root, self.project, 'busy', True))
            with sqlite3.connect(database) as db:
                db.execute("UPDATE learning_evaluations SET status='completed' WHERE cycle_id='cycle-000'")
                db.execute("UPDATE cycles SET status='staged_evaluated' WHERE cycle_id='cycle-000'")
            kept.append(worker_retry.again(self.root, self.project, 'busy', True))
            self.assertEqual(json.loads((self.root / worker_retry.NAME).read_text())['count'], 1)
            # Closed now, it was compared once and is not kept; the newest rows still are.
            with sqlite3.connect(database) as db:
                db.execute("UPDATE cycles SET status='applied' WHERE cycle_id='cycle-000'")
            kept.append(worker_retry.again(self.root, self.project, 'busy', True))
            kept.append(worker_retry.again(self.root, self.project, 'busy', True))
        self.assertEqual((kept.count(True), emitted), (limit + 2, []))
        saved = json.loads((self.root / worker_retry.NAME).read_text())['state']
        self.assertNotIn('cycle-000', saved['M5'])
        self.assertEqual(len(saved['M5']), worker_retry.SNAPSHOT_ROWS)

    def test_a_result_that_is_not_a_retry_clears_the_count(self):
        from memvane.learning.context_learning import worker_retry
        self.build('open')
        for status, kept in (('deferred_resource', True), ('deferred_resource', True), ('waiting_fresh_train', False)):
            request = shared_dispatch._full_worker_request(self.root)
            state = shared_dispatch._full_worker_state(self.root, request['nonce'])
            if state['outcome'] is not None:
                break
            with patch('memvane.runtime.api.request', return_value={'status': 'queued'}):
                shared_dispatch._settle_owned(self.root, shared_dispatch.FULL_WORKER_STATE, state, {'status': status}, self.project)
            self.assertEqual((self.root / worker_retry.NAME).exists(), kept)

if __name__ == '__main__':
    unittest.main()
