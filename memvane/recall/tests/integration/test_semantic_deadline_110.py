"""The exact semantic search gets ``min(2.0, time the recall has left)``, for prompt and edit recalls alike.

``RecallInstallCase`` with an admitted fixture provider, so every recall has a
query vector. The store's ``search_exact`` is observed through
``store.api.open_store``; the assertions are its call arguments, and for a
deferred search the lexical ``search`` queries and the event fields.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from memvane.journal import api as journal_api
from memvane.recall import reader_dispatch, recall_scope, selected_recall
from memvane.recall.tests.support import RecallInstallCase
from memvane.recall.types import RecallTrace
from memvane.store import api as store_api
from memvane.store.types import BlobStoreError
from tests.support.install_builder import ROOT

PROMPT = 'what marker does the heron protocol keep?'


class _MemoryTrace(RecallTrace):
    def __init__(self):
        self.data = {}

    def fields(self, **fields):
        self.data.update(fields)


class SemanticDeadline(RecallInstallCase):
    CARDS = 2

    def setUp(self):
        super().setUp()
        self.install.provider.admit_queries()
        self.calls = []
        real_open = store_api.open_store

        def open_store(*args, **kwargs):
            store = real_open(*args, **kwargs)
            real_exact = store.search_exact

            def search_exact(*call, **options):
                self.calls.append(options['deadline_seconds'])
                return real_exact(*call, **options)
            store.search_exact = search_exact
            return store
        patch = mock.patch.object(store_api, 'open_store', side_effect=open_store)
        patch.start()
        self.addCleanup(patch.stop)

    def edit_recall(self, seconds):
        decision = journal_api.select_route(str(self.project), action='recall')
        with journal_api.resolve_endpoint(self.project, action='recall', host_root=ROOT) as endpoint:
            _record, _attestation, proof = journal_api.recheck_reader(endpoint)
        trace = _MemoryTrace()
        with recall_scope.recall_scope():
            recall_scope.set_edit_recall(deadline=time.monotonic() + seconds,
                                         selector_deadline=time.monotonic() + seconds)
            answer = selected_recall.serve_endpoint_recall(
                'claude', {'cwd': str(self.project), 'prompt': PROMPT, 'session_id': 'edit-deadline'},
                cwd=str(self.project), trace=trace, route_decision=decision, main_proof=proof)
        return answer, trace.data

    def test_the_constant_is_two_seconds(self):
        self.assertEqual(reader_dispatch.SEMANTIC_DEADLINE_SECONDS, 2.0)

    def test_a_prompt_recall_gives_the_semantic_search_two_seconds(self):
        context, _err, event = self.recall(PROMPT)
        self.assertIn('zqheronx', context)
        self.assertEqual(self.calls, [2.0])
        self.assertEqual(event['semantic'], 'complete')

    def test_an_edit_recall_gives_the_semantic_search_two_seconds(self):
        answer, data = self.edit_recall(10)
        self.assertTrue(answer.rows)
        self.assertEqual(self.calls, [2.0])
        self.assertEqual(data['semantic'], 'complete')

    def test_a_recall_with_less_time_left_gives_what_is_left_after_the_reserve(self):
        # One second of the remaining time stays for locations, selector and rendering.
        answer, _data = self.edit_recall(2.5)
        self.assertTrue(answer.rows)
        self.assertEqual(len(self.calls), 1)
        self.assertGreater(self.calls[0], 0)
        self.assertLess(self.calls[0], 1.5)


# The conjunctive query matches no card; one of its terms matches the heron card.
SPLIT = 'heron submarine'
HERON, SUBMARINE, PROTOCOL = '"heron"*', '"submarine"*', '"protocol"*'
DEFERRALS = (('vector_deadline_exceeded', 'deferred_deadline'),
             ('fts_deadline_exceeded', 'deferred_deadline'),
             ('vector_work_exceeded', 'deferred_work_budget'),
             ('vector_cache_building', 'deferred_cache_building'))


class DeferredSemanticFallback(RecallInstallCase):
    """A deferred semantic search with empty lexical lists retries single terms once."""

    CARDS = 2

    def setUp(self):
        super().setUp()
        self.install.provider.admit_queries()
        self.searched, self.refusal = [], None
        self.expire_retry = False
        self.discard_attempt = None
        self.reader_offset = 0
        real_open = store_api.open_store

        def open_store(*args, **kwargs):
            store = real_open(*args, **kwargs)
            real_search, real_exact, real_locations = store.search, store.search_exact, store.card_locations

            def search(pin, query, *rest, **options):
                self.searched.append(query)
                if self.discard_attempt and query == HERON and self.searched.count(HERON) == 1:
                    raise BlobStoreError('fts_deadline_exceeded')
                if self.expire_retry and query == HERON:
                    self.reader_offset = 60
                    raise BlobStoreError('fts_deadline_exceeded')
                return real_search(pin, query, *rest, **options)

            def search_exact(*call, **options):
                if self.refusal:
                    raise BlobStoreError(self.refusal)
                return real_exact(*call, **options)
            def card_locations(*call, **options):
                if self.discard_attempt and self.searched.count(HERON) == 1:
                    raise BlobStoreError(self.discard_attempt)
                return real_locations(*call, **options)
            store.search, store.search_exact = search, search_exact
            store.card_locations = card_locations
            return store
        patch = mock.patch.object(store_api, 'open_store', side_effect=open_store)
        patch.start()
        self.addCleanup(patch.stop)

    def run_recall(self, prompt, refusal, session=None):
        self.searched, self.refusal = [], refusal
        return self.recall(prompt, session=session)

    def test_each_deferred_status_retries_each_term_once_and_still_reports_the_deferral(self):
        for reason, status in DEFERRALS:
            with self.subTest(reason=reason):
                context, _err, event = self.run_recall(SPLIT, reason)
                self.assertIn('zqheronx', context)
                self.assertEqual((event['semantic'], event['outcome'], event['lexicalHits']),
                                 (status, 'served', 0))
                self.assertNotIn('laya_fts_deadline_exceeded', event.get('notes', []))
                self.assertEqual(self.searched, [HERON + ' AND ' + SUBMARINE, HERON, SUBMARINE])

    def test_a_completed_search_is_not_widened(self):
        _context, _err, event = self.run_recall(SPLIT, None)
        self.assertEqual(event['semantic'], 'complete')
        self.assertEqual(self.searched, [HERON + ' AND ' + SUBMARINE])

    def test_a_single_term_retry_that_spends_the_hook_deadline_answers_empty(self):
        self.expire_retry = True
        reader_time = mock.Mock(wraps=time)
        reader_time.monotonic.side_effect = lambda: time.monotonic() + self.reader_offset
        with mock.patch.object(reader_dispatch, 'time', reader_time):
            for reason, status in DEFERRALS:
                with self.subTest(status=status):
                    self.reader_offset = 0
                    context, _err, event = self.run_recall(SPLIT, reason)
                    self.assertEqual((context, event.get('semantic'), event['outcome'], event['reason']),
                                     ('', status, 'empty', 'no_candidates'))
                    self.assertEqual(event.get('notes', []).count('laya_fts_deadline_exceeded'), 1)
                    self.assertEqual(set(event['prompt']), {'sha256', 'chars'})
                    self.assertNotIn('lexicalRetryDeadline', event)
                    self.assertEqual(self.searched, [HERON + ' AND ' + SUBMARINE, HERON])

    def test_lexical_hits_are_not_widened(self):
        context, _err, event = self.run_recall('heron protocol', 'vector_deadline_exceeded')
        self.assertIn('zqheronx', context)
        self.assertEqual((event['semantic'], event['lexicalHits']), ('deferred_deadline', 1))
        self.assertEqual(self.searched, [HERON + ' AND ' + PROTOCOL])

    def test_a_completed_retry_drops_the_discarded_attempts_deadline_note(self):
        for self.discard_attempt in ('view_head_changed', 'checkout_changed'):
            with self.subTest(reason=self.discard_attempt):
                context, _err, event = self.run_recall(SPLIT, 'vector_work_exceeded')
                self.assertIn('zqheronx', context)
                self.assertEqual(self.searched.count(HERON), 2)
                self.assertNotIn('laya_fts_deadline_exceeded', event.get('notes', []))

    def test_a_query_emptied_by_session_exclusions_is_not_widened(self):
        self.run_recall('zqheronx', None, session='held')
        context, _err, event = self.run_recall('heron protocol', 'vector_deadline_exceeded', session='held')
        self.assertEqual(context, '')
        self.assertEqual((event['semantic'], event['reason'], event['sessionExcludedHits']),
                         ('deferred_deadline', 'no_candidates_after_exclusion', 1))
        # The lexical query, then the same query once without the exclusions; no single term.
        self.assertEqual(self.searched, [HERON + ' AND ' + PROTOCOL] * 2)


class UnsearchedFallback(unittest.TestCase):
    """When the retry is skipped, and what a retry out of time leaves."""

    class _Store:
        def __init__(self, error=None):
            self.asked, self.error = [], error

        def search(self, pin, query, limit, **options):
            self.asked.append(query)
            if self.error:
                raise self.error
            return [query]

    def fallback(self, status, *, vector=((1.0, 0.0),), seconds=30, error=None):
        store, lexical = self._Store(error), [[]]
        answer = reader_dispatch._unsearched_fallback(
            store, None, ['a AND b'], lexical, list, None, vector, status, {}, time.monotonic() + seconds)
        return store.asked, answer is lexical

    def test_only_an_unrun_or_deferred_search_of_a_query_vector_retries(self):
        for status in ('lexical_only', 'deferred_deadline'):
            self.assertEqual(self.fallback(status), (['a', 'b'], False), status)
        for status in ('complete', 'partial', 'embedding_set_invalid', 'provider_absent'):
            self.assertEqual(self.fallback(status), ([], True), status)
        # Without a query vector the retry already ran before the semantic lane.
        self.assertEqual(self.fallback('deferred_deadline', vector=None), ([], True))

    def test_a_spent_deadline_searches_nothing(self):
        self.assertEqual(self.fallback('deferred_deadline', seconds=-1), ([], True))

    def test_a_retry_out_of_time_keeps_the_empty_lists(self):
        for error in (BlobStoreError('fts_deadline_exceeded'), ValueError('reader_snapshot_deadline')):
            self.assertEqual(self.fallback('deferred_deadline', error=error), (['a'], True))
        with self.assertRaises(BlobStoreError):
            self.fallback('deferred_deadline', error=BlobStoreError('view_head_changed'))
