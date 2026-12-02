"""Integration tests for L3 search-need SLOs and event summary."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unicodedata
from unittest import mock

from memvane.diagnostics import api, event_log, slo
from tests.support.case import FixtureCase

_UNSAFE = ('Cc', 'Cf', 'Cs', 'Zl', 'Zp')
_BASE = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _safe(text):
    return not any(unicodedata.category(ch) in _UNSAFE for ch in text)


class SearchNeedSloTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.state = self.tmp / 'state'
        self.state.mkdir(mode=0o700)
        self.clock = _BASE

    def _now_iso(self):
        return self.clock.isoformat(timespec='milliseconds').replace('+00:00', 'Z')

    def emit_at(self, offset_seconds, event='recall', **fields):
        self.clock = _BASE + timedelta(seconds=offset_seconds)
        with mock.patch.object(event_log, '_now_iso', side_effect=self._now_iso):
            self.assertTrue(api.emit(event, state_root=self.state, install='a' * 32, host='claude', **fields))

    def _rows(self):
        return api.query_events(event_log.read(self.state), raw=True)

    def test_skip_excluded_from_latency_stage_semantic_selector_and_hosts(self):
        for i in range(4):
            self.emit_at(i * 10, outcome='empty', reason='need_skip', ms=5000,
                         semantic='skipped', lexicalMs=999, selectorLane='local',
                         selectorMs=999, needDecision='skip')
        for i in range(4):
            self.emit_at(100 + i * 10, outcome='served', reason='selected', ms=100,
                         semantic='complete', vectorSource='arena', vectorCache='ok',
                         pinMs=1, lexicalMs=10, stillCurrentMs=1, checkoutMs=1,
                         selectorLane='local', selectorMs=40, needDecision='shadow_skip')
        self.emit_at(200, outcome='served', reason='selected', ms=200,
                     semantic='skipped', vectorSource='arena', vectorCache='ok',
                     pinMs=2, lexicalMs=20, stillCurrentMs=2, checkoutMs=2,
                     selectorLane='local', selectorMs=60, needDecision='search')

        by_name = {line['line']: line for line in api.slo_lines(self._rows(), 24, now=_BASE + timedelta(hours=1))}
        self.assertEqual(by_name['hook']['n'], 5)
        self.assertEqual(by_name['hook+selector']['n'], 5)
        self.assertEqual(by_name['stage']['n'], 5)
        self.assertEqual(by_name['stage']['lexical'], 10)
        self.assertEqual(by_name['selector']['n'], 5)
        self.assertEqual(by_name['selector']['p50'], 40)
        # semantic ignores both skip rows and semantic == 'skipped' on search rows.
        self.assertEqual(by_name['semantic']['n'], 4)
        self.assertEqual(by_name['host claude']['n'], 5)

    def test_search_need_metrics_and_floor(self):
        # Empty window -> no-data with n=0.
        empty = {line['line']: line for line in api.slo_lines([], 24, now=_BASE)}
        self.assertEqual(empty['searchNeed'], {'line': 'searchNeed', 'status': 'no-data', 'n': 0})

        # 4 skips (session s1, s2, s3, and session-less), 4 shadow_skips, 11 searches = 19 (< FLOOR).
        # Skip 0: s1, followed at +60s by reask search (served, rare=1) -> reask hit & manual miss.
        self.emit_at(0, outcome='empty', reason='need_skip', ms=10, semantic='skipped',
                     session='s1', needDecision='skip')
        self.emit_at(60, outcome='served', reason='selected', ms=100, semantic='complete',
                     session='s1', needDecision='search', needAtomsRare=1)
        # Skip 1: s2, followed at +90s by search (served, max cosine=0.80) -> reask hit.
        self.emit_at(100, outcome='empty', reason='need_skip', ms=20, semantic='skipped',
                     session='s2', needDecision='skip')
        self.emit_at(190, outcome='served', reason='selected', ms=100, semantic='complete',
                     session='s2', needDecision='search', needAtomsRare=0, injectedCosine=[0.4, 0.8])
        # Skip 2: s3, followed at +200s (>120s) by search -> reask miss.
        self.emit_at(300, outcome='empty', reason='need_skip', ms=30, semantic='skipped',
                     session='s3', needDecision='skip')
        self.emit_at(500, outcome='served', reason='selected', ms=100, semantic='complete',
                     session='s3', needDecision='search', needAtomsRare=2)
        # Skip 3: session-less, followed at +100s by session-less manual recall -> manual hit.
        self.emit_at(1000, outcome='empty', reason='need_skip', ms=40, semantic='skipped',
                     needDecision='skip')
        self.emit_at(1100, outcome='served', reason='selected', ms=100, semantic='complete',
                     needDecision='search')
        # 4 shadow_skips: 2 with cosine >= 0.75, 1 with < 0.75, 1 with None only; 2 selected.
        self.emit_at(2000, outcome='served', reason='selected', ms=100, semantic='complete',
                     session='s4', needDecision='shadow_skip', selection='selected',
                     queryEmbeddingMs=10, semanticMs=20, selectorMs=30, locationsMs=40,
                     injectedCosine=[0.9, 0.2])
        self.emit_at(2300, outcome='served', reason='selected', ms=100, semantic='complete',
                     needDecision='search')  # session-less manual recall at +300s from s4 shadow_skip -> manual hit.
        self.emit_at(3000, outcome='empty', reason='no_results', ms=100, semantic='complete',
                     session='s5', needDecision='shadow_skip', selection='empty',
                     queryEmbeddingMs=20, semanticMs=30, selectorMs=50, locationsMs=0,
                     injectedCosine=[0.5, None])
        self.emit_at(4000, outcome='served', reason='selected', ms=100, semantic='complete',
                     session='s6', needDecision='shadow_skip', selection='selected',
                     queryEmbeddingMs=5, semanticMs=15, selectorMs=10, locationsMs=10,
                     injectedCosine=[0.75])
        self.emit_at(5000, outcome='empty', reason='no_candidates', ms=100, semantic='complete',
                     session='s7', needDecision='shadow_skip', selection='empty',
                     injectedCosine=[None])
        # 4 skips + 4 follow-up searches + 4 shadow_skips + 1 manual search + 6 searches = 19 (< FLOOR).
        for j in range(6):
            self.emit_at(6000 + j * 1000, outcome='served', reason='selected', ms=100,
                         semantic='complete', needDecision='search')

        under = {line['line']: line for line in api.slo_lines(self._rows(), 24, now=_BASE + timedelta(hours=3))}
        sn_under = under['searchNeed']
        self.assertEqual(sn_under['status'], 'no-data')
        self.assertEqual(sn_under['n'], slo.FLOOR - 1)

        # Add 1 unavailable row -> n = 20 == FLOOR -> shown.
        self.emit_at(15000, outcome='served', reason='selected', ms=100,
                     semantic='complete', needDecision='unavailable')
        at_floor = {line['line']: line for line in api.slo_lines(self._rows(), 24, now=_BASE + timedelta(hours=5))}
        sn = at_floor['searchNeed']
        self.assertEqual(sn['status'], 'shown')
        self.assertEqual(sn['n'], 20)
        self.assertEqual(sn['skipRate'], round(4 / 20, 4))
        self.assertEqual(sn['shadowSkipRate'], round(4 / 20, 4))
        self.assertEqual(sn['skipMsP50'], 20)
        self.assertEqual(sn['skipMsP95'], 40)
        # savedMs totals for 3 shadow_skips with timing fields: [40, 100, 100] -> median 100.
        self.assertEqual(sn['savedMsP50'], 100)
        # 2 of 3 shadow_skips with numeric cosine >= 0.75.
        self.assertEqual(sn['shadowHighCosine'], round(2 / 3, 4))
        self.assertEqual(sn['shadowSelectorAnswered'], round(2 / 4, 4))
        # 8 skipped/shadow_skipped total; 2 followed within 600s by session-less recall (skip3 + shadow0).
        self.assertEqual(sn['manualAfterSkip'], round(2 / 8, 4))
        # 7 skipped/shadow_skipped with a session; 2 reask hits (s1, s2).
        self.assertEqual(sn['reaskAfterSkip'], round(2 / 7, 4))

    def test_summarize_events_search_need_and_escaping(self):
        # Without needDecision -> no 'search need:' line.
        self.emit_at(0, outcome='served', reason='selected', ms=100, semantic='complete', lexicalMs=10)
        plain = api.summarize_events(self._rows(), 24, now=_BASE + timedelta(hours=1))
        self.assertFalse(any(line.startswith('search need:') for line in plain))

        # Add skip, shadow_skip, unavailable, and unsafe reason string.
        self.emit_at(10, outcome='empty', reason='need\x1b[31m\u202e_skip\nfake', ms=9000,
                     semantic='skipped', lexicalMs=8000, needDecision='skip')
        self.emit_at(20, outcome='served', reason='selected', ms=200,
                     semantic='complete', lexicalMs=20, needDecision='shadow_skip')
        self.emit_at(30, outcome='served', reason='selected', ms=300,
                     semantic='partial', lexicalMs=30, needDecision='unavailable')

        lines = api.summarize_events(self._rows(), 24, now=_BASE + timedelta(hours=1))
        self.assertTrue(all(_safe(line) for line in lines), lines)
        recall_line = next(line for line in lines if line.startswith('recall p50='))
        # Only the 3 non-skip recalls are counted in latency and semantic ratio.
        self.assertIn('n=3', recall_line)
        self.assertIn('semantic=3/3 (100.0%)', recall_line)
        stage_line = next(line for line in lines if line.startswith('recall stage p50:'))
        self.assertIn('lexical=20ms', stage_line)
        need_line = next(line for line in lines if line.startswith('search need:'))
        self.assertEqual(need_line, 'search need: skip=1 shadow_skip=1 search=0 unavailable=1')


if __name__ == '__main__':
    import unittest
    unittest.main()
