"""Unit tests for Phase 1 search-need gate rules."""
from __future__ import annotations

import unittest

from memvane.recall.domain import rules, search_need
from memvane.recall.keywords import build_lexical_terms


def _signals_from_prompt(
    prompt: str,
    *,
    patterns: tuple[str, ...] = (),
    atoms: int | None = None,
    rare: int = 0,
    probe_truncated: bool = False,
    probe_failed: bool = False,
    signals_off: bool = False,
) -> dict:
    built = build_lexical_terms(prompt, list(patterns))
    fts_queries = rules._hybrid_fts_queries(prompt, patterns)
    general_terms = built['generalTerms']
    atom_count = len(general_terms) if atoms is None else atoms
    return {
        'signals_off': signals_off,
        'probe_truncated': probe_truncated,
        'probe_failed': probe_failed,
        'keyword_span': built['keywordSpan'],
        'prompt_chars': len(prompt),
        'identifiers': built['identifiers'],
        'ep_terms': built['epTerms'],
        'query_count': len(fts_queries),
        'terms': len(general_terms),
        'atoms': atom_count,
        'rare': rare,
    }


def _base_signals(**overrides) -> dict:
    data = {
        'signals_off': False,
        'probe_truncated': False,
        'probe_failed': False,
        'keyword_span': 'full',
        'prompt_chars': 10,
        'identifiers': [],
        'ep_terms': [],
        'query_count': 1,
        'terms': 1,
        'atoms': 1,
        'rare': 0,
    }
    data.update(overrides)
    return data


class SearchNeedTests(unittest.TestCase):
    def test_parse_mode_normalizes_and_falls_back_to_default(self):
        self.assertEqual(search_need.parse_mode('off'), 'off')
        self.assertEqual(search_need.parse_mode('  ON  '), 'on')
        self.assertEqual(search_need.parse_mode('Shadow'), 'shadow')
        self.assertEqual(search_need.parse_mode(None), 'shadow')
        self.assertEqual(search_need.parse_mode(''), 'shadow')
        self.assertEqual(search_need.parse_mode('invalid'), 'shadow')
        self.assertEqual(search_need.parse_mode('invalid', default='on'), 'on')

    def test_off_mode_always_searches_with_off_rule(self):
        self.assertEqual(search_need.decide(_base_signals(), 'off'), ('search', 'off'))
        self.assertEqual(
            search_need.decide(_base_signals(signals_off=True), 'off'),
            ('search', 'off'),
        )

    def test_p1_signals_off_returns_unavailable(self):
        self.assertEqual(
            search_need.decide(_base_signals(signals_off=True), 'on'),
            ('unavailable', 'p1_signals_off'),
        )

    def test_p1_probe_incomplete_fail_open(self):
        self.assertEqual(
            search_need.decide(_base_signals(probe_truncated=True), 'on'),
            ('search', 'p1_probe_incomplete'),
        )
        self.assertEqual(
            search_need.decide(_base_signals(probe_failed=True), 'on'),
            ('search', 'p1_probe_incomplete'),
        )
        for key in ('atoms', 'rare', 'terms', 'prompt_chars', 'query_count'):
            for bad in (None, '1', True, 1.5):
                with self.subTest(key=key, bad=bad):
                    sig = _base_signals(**{key: bad})
                    self.assertEqual(
                        search_need.decide(sig, 'on'),
                        ('search', 'p1_probe_incomplete'),
                    )
            with self.subTest(key=key, missing=True):
                sig = _base_signals()
                del sig[key]
                self.assertEqual(
                    search_need.decide(sig, 'on'),
                    ('search', 'p1_probe_incomplete'),
                )

    def test_p1_question_span(self):
        self.assertEqual(
            search_need.decide(_base_signals(keyword_span='question'), 'on'),
            ('search', 'p1_question_span'),
        )

    def test_p1_long_prompt_boundary_80_vs_81(self):
        self.assertEqual(
            search_need.decide(_base_signals(prompt_chars=80), 'on'),
            ('skip', 'p1_short_no_rare'),
        )
        self.assertEqual(
            search_need.decide(_base_signals(prompt_chars=81), 'on'),
            ('search', 'p1_long_prompt'),
        )

    def test_p1_identifier_for_identifiers_ep_and_multi_query(self):
        sig_ident = _signals_from_prompt('check foo_bar')
        self.assertTrue(sig_ident['identifiers'])
        self.assertEqual(search_need.decide(sig_ident, 'on'), ('search', 'p1_identifier'))

        sig_ep = _signals_from_prompt('EP12 확인', patterns=('ep',))
        self.assertTrue(sig_ep['ep_terms'])
        self.assertEqual(search_need.decide(sig_ep, 'on'), ('search', 'p1_identifier'))

        self.assertEqual(
            search_need.decide(_base_signals(query_count=2), 'on'),
            ('search', 'p1_identifier'),
        )

    def test_p1_terms_boundary_2_vs_3_and_atoms(self):
        sig_two = _signals_from_prompt('alpha beta')
        self.assertEqual(sig_two['terms'], 2)
        self.assertEqual(search_need.decide(sig_two, 'on'), ('skip', 'p1_short_no_rare'))

        sig_three = _signals_from_prompt('alpha beta gamma')
        self.assertEqual(sig_three['terms'], 3)
        self.assertEqual(search_need.decide(sig_three, 'on'), ('search', 'p1_terms'))

        self.assertEqual(
            search_need.decide(_base_signals(terms=1, atoms=3), 'on'),
            ('search', 'p1_terms'),
        )

    def test_p1_rare_term(self):
        self.assertEqual(
            search_need.decide(_base_signals(rare=1), 'on'),
            ('search', 'p1_rare_term'),
        )

    def test_p1_short_no_rare_zero_query_and_modes(self):
        sig_ack = _signals_from_prompt('ㅇㅇ')
        self.assertEqual(sig_ack['terms'], 0)
        self.assertEqual(sig_ack['atoms'], 0)
        for mode, expected in (
            ('on', 'skip'),
            ('apply', 'skip'),
            ('shadow', 'shadow_skip'),
            ('observe', 'shadow_skip'),
        ):
            with self.subTest(mode=mode):
                self.assertEqual(
                    search_need.decide(sig_ack, mode),
                    (expected, 'p1_short_no_rare'),
                )

    def test_dry_run_payload_shape(self):
        payload = search_need.dry_run_payload(
            'observe',
            'shadow_skip',
            'p1_short_no_rare',
            terms=1,
            span='full',
            atoms=1,
            hit=0,
            rare=0,
            truncated=False,
            probe_ms=1.2,
        )
        self.assertEqual(
            payload,
            {
                'mode': 'observe',
                'decision': 'shadow_skip',
                'rule': 'p1_short_no_rare',
                'terms': 1,
                'span': 'full',
                'atoms': 1,
                'hit': 0,
                'rare': 0,
                'truncated': False,
                'probeMs': 1.2,
                'score': None,
            },
        )


if __name__ == '__main__':
    unittest.main()
