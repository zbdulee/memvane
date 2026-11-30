"""Token budget rules and public results for a complete wiki card."""
from __future__ import annotations

import math
import re

from memvane.wiki.card.types import (
    AUTO_DISCLAIMER,
    AUTO_END,
    AUTO_START_TEMPLATE,
    FRONTMATTER_RE,
)

MODEL_MAX_LEN = 1024
PAIR_OVERHEAD = 38
BODY_BUDGET = 700
QUERY_ROOM = MODEL_MAX_LEN - PAIR_OVERHEAD - BODY_BUDGET

METHOD_TOKENIZER = 'tokenizer'
METHOD_UNAVAILABLE = 'unavailable'
METHOD_FAILED = 'measure_failed'
METHOD_DERIVE_LIMIT = 'derive_limit'

_CLASS_RE = re.compile(
    r'[0-9]|[A-Za-z]+|\n|[ \t]+|[\x00-\x7f]|[가-힣]|[\u0080-￿]|[\U00010000-\U0010ffff]')


def estimate(text: str) -> int:
    """Tokenizer-free guidance estimate of ``text``; never used as a gate."""
    total = 0.0
    for match in _CLASS_RE.finditer(text):
        group = match.group(0)
        char = group[0]
        if '0' <= char <= '9':
            total += 1
        elif char.isascii() and char.isalpha():
            total += math.ceil(len(group) / 4)
        elif char == '\n':
            total += 1
        elif char in ' \t':
            total += 0.5 * len(group)
        elif char.isascii():
            total += 1
        elif '가' <= char <= '힣':
            total += 1
        elif ord(char) > 0xFFFF:
            total += 4
        else:
            total += 2
    return math.ceil(total)


def invalid_card_result(card_text: str) -> dict:
    """Distinguish an oversized derived body from an invalid card."""
    match = FRONTMATTER_RE.match(card_text) if isinstance(card_text, str) else None
    rest = card_text[match.end():] if match else ''
    if rest.strip() and '\x00' not in rest:
        return {'fits': False, 'size': None, 'budget': BODY_BUDGET,
                'method': METHOD_DERIVE_LIMIT, 'reason': 'over_budget'}
    return {'fits': False, 'size': None, 'budget': BODY_BUDGET,
            'method': METHOD_UNAVAILABLE, 'reason': 'selector_input_invalid'}


def measurement_result(size: int | None, method: str, diagnostic: dict) -> dict:
    """Describe a measurement without consulting a tokenizer or the host."""
    if size is None:
        unavailable = method == METHOD_UNAVAILABLE
        return {'fits': unavailable, 'size': None, 'budget': BODY_BUDGET, 'method': method,
                'reason': 'tokenizer_unavailable' if unavailable else 'measure_failed',
                **diagnostic}
    fits = size <= BODY_BUDGET
    return {'fits': fits, 'size': size, 'budget': BODY_BUDGET, 'method': method,
            'reason': None if fits else 'over_budget', **diagnostic}


def failure_fields(measured: dict) -> dict:
    """The diagnostic fields of a ``measure_card`` result, for an event or ledger row.

    Only the opaque ``measureId``, attempt numbers, reason codes and exit
    statuses; empty when no runtime failed.
    """
    if not isinstance(measured, dict) or 'measureId' not in measured:
        return {}
    return {key: measured[key] for key in ('measureId', 'attempts', 'attemptsTotal', 'failure')}


def summary_budget() -> int:
    """Estimated room for the summary once the compiler's card scaffold is in the body.

    The scaffold is what ``wiki_compile.markdown_page`` puts after the
    frontmatter: banner, auto-block markers (16-hex ``sourceHash``) and the
    ``## Summary`` heading.
    """
    scaffold = '\n'.join(['', AUTO_DISCLAIMER, '',
                          AUTO_START_TEMPLATE.format(source_hash='0' * 16),
                          '## Summary', '', AUTO_END, ''])
    return max(0, BODY_BUDGET - estimate(scaffold))


def prompt_budget() -> dict:
    """The budget the extractor prompt states (``payload.cardBudget``)."""
    return {'bodyTokens': BODY_BUDGET, 'summaryTokens': summary_budget(),
            'modelMaxTokens': MODEL_MAX_LEN}
