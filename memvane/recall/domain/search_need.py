"""Pure Phase 1 search-need gate rules."""
from __future__ import annotations

SWITCH = 'MEMVANE_SEARCH_NEED'
DEFAULT_MODE = 'shadow'
MODES = frozenset(('off', 'shadow', 'on'))
DRY_RUN_MODES = frozenset(('observe', 'apply'))
SKIP_MAX_CHARS = 80
SKIP_MAX_TERMS = 2
REASON_SKIP = 'search_not_needed'

_INT_SIGNAL_KEYS = ('atoms', 'rare', 'terms', 'prompt_chars', 'query_count')


def parse_mode(raw: str | None, *, default: str = DEFAULT_MODE) -> str:
    """Normalize a raw mode string, falling back to default if unrecognized."""
    if not isinstance(raw, str):
        return default
    norm = raw.strip().lower()
    return norm if norm in MODES else default


def _probe_incomplete(signals: dict) -> bool:
    if signals.get('probe_truncated') or signals.get('probe_failed'):
        return True
    return any(type(signals.get(key)) is not int for key in _INT_SIGNAL_KEYS)


def _has_identifier(signals: dict) -> bool:
    return bool(
        signals.get('identifiers')
        or signals.get('ep_terms')
        or signals['query_count'] > 1
    )


def _p1_search_rule(signals: dict) -> str | None:
    if _probe_incomplete(signals):
        return 'p1_probe_incomplete'
    if signals.get('keyword_span') != 'full':
        return 'p1_question_span'
    if signals['prompt_chars'] > SKIP_MAX_CHARS:
        return 'p1_long_prompt'
    if _has_identifier(signals):
        return 'p1_identifier'
    if signals['terms'] > SKIP_MAX_TERMS or signals['atoms'] > SKIP_MAX_TERMS:
        return 'p1_terms'
    if signals['rare'] > 0:
        return 'p1_rare_term'
    return None


def decide(signals: dict, mode: str) -> tuple[str, str]:
    """Fail-open pure search-need decision returning (decision, rule)."""
    if mode == 'off':
        return ('search', 'off')
    if signals.get('signals_off'):
        return ('unavailable', 'p1_signals_off')
    rule = _p1_search_rule(signals)
    if rule is not None:
        return ('search', rule)
    decision = 'skip' if mode in ('on', 'apply') else 'shadow_skip'
    return (decision, 'p1_short_no_rare')


def dry_run_payload(
    mode: str,
    decision: str,
    rule: str,
    *,
    terms: int,
    span: str | None,
    atoms: int,
    hit: int,
    rare: int,
    truncated: bool,
    probe_ms: float | int | None,
    score: float | None = None,
) -> dict:
    """Build the camelCase dry-run searchNeed payload without term or prompt text."""
    return {
        'mode': mode,
        'decision': decision,
        'rule': rule,
        'terms': terms,
        'span': span,
        'atoms': atoms,
        'hit': hit,
        'rare': rare,
        'truncated': truncated,
        'probeMs': probe_ms,
        'score': score,
    }
