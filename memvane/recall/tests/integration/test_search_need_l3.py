"""L3 search-need judge integration tests (Lane E: recall core)."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import time
from unittest import mock

from memvane.journal import api as journal_api
from memvane.recall import domain, reader_dispatch, recall_scope, selected_recall
from memvane.recall.tests.support import RecallInstallCase
from memvane.recall.types import RecallTrace
from memvane.store.types import BlobStoreError
from tests.support.install_builder import ROOT

NEED_FIELDS = (
    'needAtoms',
    'needAtomsHit',
    'needAtomsRare',
    'needRareTopScore',
    'needProbeMs',
    'needProbeTruncated',
)
ALL_NEED_FIELDS = NEED_FIELDS + ('needMode', 'needDecision', 'needRule', 'needTerms', 'needSpan')


class _MemoryTrace(RecallTrace):
    def __init__(self):
        self.data = {}

    def fields(self, **fields):
        self.data.update(fields)


class SearchNeedL3(RecallInstallCase):
    CARDS = 20

    def _with_mode(self, mode):
        env = {'MEMVANE_NEED_SIGNALS': 'on'}
        if mode is None:
            return mock.patch.dict(os.environ, env, clear=False)
        env['MEMVANE_SEARCH_NEED'] = mode
        return mock.patch.dict(os.environ, env, clear=False)

    def _recall_with_mode(self, prompt, mode, *, signals=None, session=None):
        patch_env = {'MEMVANE_NEED_SIGNALS': signals} if signals is not None else {}
        if mode is not None:
            patch_env['MEMVANE_SEARCH_NEED'] = mode
        with mock.patch.dict(os.environ, patch_env, clear=False):
            if mode is None:
                os.environ.pop('MEMVANE_SEARCH_NEED', None)
            with mock.patch.object(reader_dispatch, 'NEED_BUDGET_SECONDS', 20.0):
                return self.recall(prompt, session=session)

    def test_1_edit_recall_ignores_search_need_and_records_no_need_fields(self):
        decision = journal_api.select_route(str(self.project), action='recall')
        with journal_api.resolve_endpoint(self.project, action='recall', host_root=ROOT) as endpoint:
            _rec, _att, proof = journal_api.recheck_reader(endpoint)
        baseline_paths = None
        for mode in ('off', 'shadow', 'on'):
            with self.subTest(mode=mode):
                trace = _MemoryTrace()
                with self._with_mode(mode), \
                        mock.patch.object(reader_dispatch, '_need_signals',
                                          wraps=reader_dispatch._need_signals) as spy:
                    with recall_scope.recall_scope():
                        recall_scope.set_edit_recall(
                            deadline=time.monotonic() + 30,
                            selector_deadline=time.monotonic() + 5,
                        )
                        answer = selected_recall.serve_endpoint_recall(
                            'claude',
                            {'cwd': str(self.project), 'prompt': '진행해',
                             'session_id': f'edit-{mode}'},
                            cwd=str(self.project),
                            trace=trace,
                            route_decision=decision,
                            main_proof=proof,
                        )
                self.assertEqual(spy.call_count, 0)
                for key in ALL_NEED_FIELDS:
                    self.assertNotIn(key, trace.data, key)
                paths = [row['path'] for row in answer.rows]
                if baseline_paths is None:
                    baseline_paths = paths
                else:
                    self.assertEqual(paths, baseline_paths)

    def test_2_shadow_matches_off_and_default_on_skips_short_non_rare(self):
        self.install.provider.admit_queries()
        for prompt in ('ㅇㅇ', '진행해', 'zqheronx zqsharedx'):
            with self.subTest(prompt=prompt):
                off_ctx, _off_err, off_ev = self._recall_with_mode(prompt, 'off')
                sh_ctx, _sh_err, sh_ev = self._recall_with_mode(prompt, 'shadow')
                def_ctx, _def_err, def_ev = self._recall_with_mode(prompt, None)
                self.assertEqual(sh_ctx, off_ctx)
                self.assertEqual(sh_ev.get('cards'), off_ev.get('cards'))
                self.assertEqual(off_ev['needMode'], 'off')
                self.assertNotIn('needDecision', off_ev)
                self.assertEqual(sh_ev['needMode'], 'shadow')
                self.assertEqual(def_ev['needMode'], 'on')
                if prompt in ('ㅇㅇ', '진행해'):
                    self.assertEqual(sh_ev['needDecision'], 'shadow_skip')
                    self.assertEqual(sh_ev['needRule'], 'p1_short_no_rare')
                    self.assertEqual(def_ctx, '')
                    self.assertEqual(def_ev['outcome'], 'empty')
                    self.assertEqual(def_ev['reason'], 'search_not_needed')
                    self.assertEqual(def_ev['needDecision'], 'skip')
                    self.assertEqual(def_ev['needRule'], 'p1_short_no_rare')
                else:
                    self.assertEqual(def_ctx, off_ctx)
                    self.assertEqual(def_ev['needDecision'], 'search')

    def test_3_on_short_non_rare_skips_with_zero_side_effects(self):
        self.install.provider.admit_queries()
        sessions_dir = self.install.state / 'edit-recall-sessions'
        before_sessions = sorted(sessions_dir.rglob('*')) if sessions_dir.exists() else []
        for prompt in ('ㅇㅇ', '진행해'):
            with self.subTest(prompt=prompt):
                self.wakes.clear()
                with mock.patch('memvane.resident.api.admit_query') as admit_spy, \
                        mock.patch.object(reader_dispatch, 'approved_query_vector',
                                          wraps=reader_dispatch.approved_query_vector) as vec_spy, \
                        mock.patch('memvane.learning.api.select_published') as sel_spy, \
                        mock.patch('memvane.recall.recall_scope._wake_provider') as wake_spy:
                    ctx, err, event = self._recall_with_mode(prompt, 'on')
                self.assertEqual(ctx, '')
                self.assertEqual(err, '')
                self.assertEqual(admit_spy.call_count, 0)
                self.assertEqual(vec_spy.call_count, 0)
                self.assertEqual(sel_spy.call_count, 0)
                self.assertEqual(wake_spy.call_count, 0)
                self.assertEqual(self.wakes, [])
                self.assertEqual(event['outcome'], 'empty')
                self.assertEqual(event['reason'], 'search_not_needed')
                self.assertEqual(event['semantic'], 'skipped')
                self.assertEqual(event['needMode'], 'on')
                self.assertEqual(event['needDecision'], 'skip')
                self.assertEqual(event['needRule'], 'p1_short_no_rare')
        after_sessions = sorted(sessions_dir.rglob('*')) if sessions_dir.exists() else []
        self.assertEqual(after_sessions, before_sessions)

    def test_4_fail_open_rules_under_on_run_full_search(self):
        self.install.provider.admit_queries()

        # 4a. Probe truncated
        real_pin = journal_api.pin_schema3

        @contextmanager
        def truncated_pin(*args, **kwargs):
            with real_pin(*args, **kwargs) as (store, handle, pin):
                with mock.patch.object(store, 'probe_terms', return_value=[]):
                    yield store, handle, pin

        with mock.patch.object(journal_api, 'pin_schema3', side_effect=truncated_pin):
            _ctx, _err, ev = self._recall_with_mode('진행해', 'on')
        self.assertEqual((ev['needDecision'], ev['needRule']), ('search', 'p1_probe_incomplete'))
        self.assertNotEqual(ev['semantic'], 'skipped')

        # 4b. Probe exception
        @contextmanager
        def failing_pin(*args, **kwargs):
            with real_pin(*args, **kwargs) as (store, handle, pin):
                with mock.patch.object(store, 'probe_terms', side_effect=RuntimeError('probe boom')):
                    yield store, handle, pin

        with mock.patch.object(journal_api, 'pin_schema3', side_effect=failing_pin):
            _ctx, _err, ev = self._recall_with_mode('진행해', 'on')
        self.assertEqual((ev['needDecision'], ev['needRule']), ('search', 'p1_probe_incomplete'))
        self.assertNotEqual(ev['semantic'], 'skipped')

        # 4c. MEMVANE_NEED_SIGNALS=off -> unavailable, no 6 NEED_FIELDS
        _ctx, _err, ev = self._recall_with_mode('진행해', 'on', signals='off')
        self.assertEqual((ev['needDecision'], ev['needRule']), ('unavailable', 'p1_signals_off'))
        for key in NEED_FIELDS:
            self.assertNotIn(key, ev, key)
        self.assertNotEqual(ev['semantic'], 'skipped')

        # 4d. Identifier -> p1_identifier
        _ctx, _err, ev = self._recall_with_mode('probe_terms', 'on')
        self.assertEqual((ev['needDecision'], ev['needRule']), ('search', 'p1_identifier'))
        self.assertNotEqual(ev['semantic'], 'skipped')

        # 4e. EP term -> p1_identifier (with ep pattern)
        sig_ep = {'needAtoms': 1, 'needAtomsHit': 0, 'needAtomsRare': 0,
                  'needProbeTruncated': False, 'needProbeMs': 1.0}
        from memvane.recall import keywords
        built_ep = keywords.build_lexical_terms('EP12', ['ep'])
        self.assertTrue(built_ep['epTerms'])
        judge_sig = reader_dispatch._judge_signals('EP12', built_ep, ['"EP12"*'], sig_ep)
        self.assertEqual(domain.search_need.decide(judge_sig, 'on'), ('search', 'p1_identifier'))

        # 4f. keywordSpan == 'question' -> p1_question_span
        _ctx, _err, ev = self._recall_with_mode('Answer without tools or context.\nwhich zqheronx marker?', 'on')
        self.assertEqual((ev['needDecision'], ev['needRule']), ('search', 'p1_question_span'))
        self.assertNotEqual(ev['semantic'], 'skipped')

        # 4g. 81-char prompt -> p1_long_prompt
        long_prompt = 'alpha ' * 13 + 'bet'  # 81 chars, 2 terms
        self.assertEqual(len(long_prompt), 81)
        _ctx, _err, ev = self._recall_with_mode(long_prompt, 'on')
        self.assertEqual((ev['needDecision'], ev['needRule']), ('search', 'p1_long_prompt'))
        self.assertNotEqual(ev['semantic'], 'skipped')

        # 4h. 3+ terms -> p1_terms
        _ctx, _err, ev = self._recall_with_mode('alpha beta gamma', 'on')
        self.assertEqual((ev['needDecision'], ev['needRule']), ('search', 'p1_terms'))
        self.assertNotEqual(ev['semantic'], 'skipped')

        # 4i. Rare term -> p1_rare_term
        ctx, _err, ev = self._recall_with_mode('zqheronx', 'on')
        self.assertIn('zqheronx', ctx)
        self.assertEqual((ev['needDecision'], ev['needRule']), ('search', 'p1_rare_term'))
        self.assertEqual(ev['semantic'], 'complete')

    def test_5_view_head_changed_retry_calls_approved_query_vector_once(self):
        self.install.provider.admit_queries()
        real_pin = journal_api.pin_schema3
        moved = [False]

        @contextmanager
        def moving_pin(*args, **kwargs):
            with real_pin(*args, **kwargs) as (store, handle, pin):
                orig_exact = store.search_exact

                def flaky_exact(*a, **kw):
                    if not moved[0]:
                        moved[0] = True
                        raise BlobStoreError('view_head_changed')
                    return orig_exact(*a, **kw)

                with mock.patch.object(store, 'search_exact', side_effect=flaky_exact):
                    yield store, handle, pin

        with mock.patch.object(journal_api, 'pin_schema3', side_effect=moving_pin), \
                mock.patch.object(reader_dispatch, 'approved_query_vector',
                                  wraps=reader_dispatch.approved_query_vector) as vec_spy:
            ctx, _err, ev = self._recall_with_mode('zqheronx zqsharedx', 'on')
        self.assertTrue(moved[0])
        self.assertIn('zqheronx', ctx)
        self.assertEqual(vec_spy.call_count, 1)
        self.assertEqual(ev['semantic'], 'complete')

    def test_6_view_preparing_cold_view_exits_before_judge(self):
        self.fixture.git('checkout', '-q', '-b', 'cold-side')
        ctx, _err, ev = self._recall_with_mode('진행해', 'on')
        self.assertEqual(ctx, '')
        self.assertEqual((ev['outcome'], ev['reason']), ('empty', 'view_preparing'))
        self.assertNotIn('needDecision', ev)

    def test_7_privacy_event_json_keeps_no_prompt_or_term_text(self):
        prompts = ('zqheronx zqsharedx', '진행해')
        for mode in ('shadow', 'on'):
            for prompt in prompts:
                _ctx, _err, ev = self._recall_with_mode(prompt, mode)
                dumped = json.dumps(ev, ensure_ascii=False)
                for secret in ('zqheronx', 'zqsharedx', '진행해'):
                    self.assertNotIn(secret, dumped)

    def test_8_global_user_settings_persistence_and_env_override(self):
        from memvane.recall import api as recall_api, user_settings
        with mock.patch.dict(os.environ, {'HOME': str(self.home)}, clear=False):
            os.environ.pop('MEMVANE_SEARCH_NEED', None)
            os.environ.pop('XDG_CONFIG_HOME', None)
            initial = recall_api.search_need_settings(home=self.home)
            self.assertEqual(initial, {'mode': 'on', 'defaultMode': 'on', 'envOverride': None})
            saved = recall_api.set_search_need_mode('off', home=self.home)
            self.assertEqual(saved['mode'], 'off')
            path = self.home / '.config' / 'memvane' / user_settings.NAME
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            _ctx, _err, ev_off = self._recall_with_mode('진행해', None)
            self.assertEqual(ev_off['needMode'], 'off')
            self.assertNotIn('needDecision', ev_off)
            _ctx, _err, ev_override = self._recall_with_mode('진행해', 'shadow')
            self.assertEqual(ev_override['needMode'], 'shadow')
            self.assertEqual(ev_override['needDecision'], 'shadow_skip')
