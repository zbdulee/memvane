"""Budget and progress-handler tests for ``ReaderMixin.probe_terms``."""
from __future__ import annotations

from contextlib import contextmanager
from unittest import mock

from memvane.store.tests.support import GenerationCase
from memvane.store.view.view_reader import PROBE_PROGRESS_STEPS, _bound_busy


class _ConnectionSpy:
    """Thin proxy around ``sqlite3.Connection`` to observe progress and busy pragmas."""

    def __init__(self, raw, *, on_progress=None):
        self._raw = raw
        self._on_progress = on_progress
        self.progress_registrations = []
        self.progress_calls = 0
        self.busy_timeouts_seen = []

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def set_progress_handler(self, handler, n):
        self.progress_registrations.append((handler is not None, n))
        if handler is None:
            return self._raw.set_progress_handler(None, 0)

        def wrapped():
            self.progress_calls += 1
            if self._on_progress is not None:
                self._on_progress(self.progress_calls)
            return handler()

        return self._raw.set_progress_handler(wrapped, n)

    def execute(self, sql, *args, **kwargs):
        result = self._raw.execute(sql, *args, **kwargs)
        if isinstance(sql, str) and 'busy_timeout' in sql.lower() and '=' in sql:
            self.busy_timeouts_seen.append(self._raw.execute('PRAGMA busy_timeout').fetchone()[0])
        return result


@contextmanager
def _spy_db(store, *, on_progress=None):
    real_db = store._db
    spy = _ConnectionSpy(real_db, on_progress=on_progress)
    store._db = spy
    try:
        yield spy
    finally:
        store._db = real_db


class ProbeTermsBudgetChecks(GenerationCase):
    CARD_COUNT = 200

    def _publish_many(self):
        store, _repository, handle = self.seeded()
        manifest = self.snapshot(store, handle, body=b'# Card 0\nzqcommon zqalpha\n')
        for idx in range(1, self.CARD_COUNT):
            body = f'# Card {idx}\nzqcommon zqtoken{idx}\n'.encode('utf8')
            self.add_member(store, handle, manifest, f'cards/c{idx:03d}.md', body, f'Card {idx}')
        generation, base = self.prepared(store, handle, manifest)
        store.publish_generation(handle, generation, expected_head=base)
        pin = store.pin_view(handle)
        self.addCleanup(store.release, pin)
        return store, pin

    def test_progress_handler_registers_probe_steps_and_fires_multiple_times(self):
        store, pin = self._publish_many()
        with _spy_db(store) as spy:
            answer = store.probe_terms(pin, ['zqcommon'], 10, deadline_seconds=5)
        self.assertEqual(len(answer), 1)
        self.assertEqual(answer[0][0], 10)
        self.assertLessEqual(PROBE_PROGRESS_STEPS, 64)
        self.assertIn((True, PROBE_PROGRESS_STEPS), spy.progress_registrations)
        self.assertIn((False, 0), spy.progress_registrations)
        self.assertGreater(spy.progress_calls, 1)

    def test_deadline_mid_query_interrupts_and_keeps_pin_usable(self):
        store, pin = self._publish_many()
        expired = [False]

        def clock():
            return 101.0 if expired[0] else 100.0

        def on_progress(calls):
            if calls >= 2:
                expired[0] = True

        queries = ['zqalpha', 'zqcommon', 'zqtoken1', 'zqtoken2']
        with _spy_db(store, on_progress=on_progress) as spy, \
                mock.patch('memvane.store.view.view_reader.time.monotonic', side_effect=clock):
            answer = store.probe_terms(pin, queries, 10, deadline_seconds=0.5)
        self.assertLess(len(answer), len(queries))
        self.assertGreaterEqual(spy.progress_calls, 2)
        self.assertIn((False, 0), spy.progress_registrations)

        full = store.search(pin, 'zqalpha', 10)
        self.assertEqual(len(full), 1)
        followup = store.probe_terms(pin, ['zqalpha', 'zqabsent'], 10, deadline_seconds=5)
        self.assertEqual(followup, [(1, full[0]['score']), (0, None)])

    def test_busy_timeout_is_bounded_during_probe_and_restored_afterwards(self):
        store, pin = self._publish_many()
        store._db.execute('PRAGMA busy_timeout=5000').close()
        with mock.patch('memvane.store.view.view_reader.time.monotonic', return_value=100.0):
            self.assertEqual(_bound_busy(store._db, 100.25), 5000)
            self.assertEqual(store._db.execute('PRAGMA busy_timeout').fetchone()[0], 250)
            _bound_busy(store._db, 100.25, 5000)
            self.assertEqual(store._db.execute('PRAGMA busy_timeout').fetchone()[0], 5000)
            with _spy_db(store) as spy:
                store.probe_terms(pin, ['zqcommon'], 10, deadline_seconds=0.25)
        self.assertGreaterEqual(len(spy.busy_timeouts_seen), 2)
        self.assertLessEqual(spy.busy_timeouts_seen[0], 250)
        self.assertEqual(spy.busy_timeouts_seen[-1], 5000)
        self.assertEqual(store._db.execute('PRAGMA busy_timeout').fetchone()[0], 5000)

    def test_normal_completion_matches_full_search(self):
        store, pin = self._publish_many()
        queries = ['zqcommon', 'zqalpha', 'zqabsent']
        answer = store.probe_terms(pin, queries, 10, deadline_seconds=5)
        expected = []
        for query in queries:
            rows = store.search(pin, query, 10)
            expected.append((len(rows), min((row['score'] for row in rows), default=None)))
        self.assertEqual(answer, expected)
