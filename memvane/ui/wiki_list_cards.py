"""Card rows and the generated-card summary of one Wiki list request (``wiki_adapters.wiki_list``).

Card-derived values come from ``wiki_card_digest`` (reread only when a card's
change identifier moved). A card is read and parsed whole only when the list
matches it: before the limit fills, and after that only when its head says
generated (as the uncached list did). The plan and the match each take a
card's digest when they reach it, so a card replaced after the plan is judged
by its current head. Nothing of a card outlives its turn but the bounded
cache entries. Source freshness, skip settings and verify outcomes are
computed per request.

Verify outcomes: when the card filter alone decides the limit (``all``,
``verified``, ``generated``, ``over_budget``, ``hidden`` without search text),
the ledger rows of exactly the matched cards are read once. When the ledger,
the sources or the search text decide it (``pending``, ``stale``, ``q``), or a
card the plan did not name turns up, the whole index is read once instead.
Either way one request reads the ledger at most twice.
"""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath

from memvane.wiki.card.types import card_identity
from memvane.ui import wiki_adapters as wa
from memvane.ui.wiki_card_digest import CardDigests
from memvane.ui.wiki_generated_summary import (
    _empty_generated_summary,
    _record_generated,
    _source_hash_of,
    _verify_fields_of,
    head_is_generated,
)


def _identity(raw, info):
    identity = card_identity(wa._parse_card(raw[:wa.CARD_LIMIT])['meta'])
    return {'quick': head_is_generated(raw), 'identity': identity}


def live_keys(entries, root):
    """``(rel, canonicalKey)`` of the live cards; a card is read only when its digest lacks them."""
    digests = CardDigests(root)
    found = [(rel, digests.full(path, _identity, limit=wa.CARD_LIMIT, field='identity')) for rel, path in entries]
    digests.commit()
    return [(rel, digest['identity'][1]) for rel, digest in found if digest is not None and digest['identity'][0]]


def _card_digest(raw, info):
    """What the list derives from one card's bytes alone (``wiki_card_digest`` caches it)."""
    data = raw[:wa.CARD_LIMIT]
    parsed = wa._parse_card(data)
    status = parsed['scalars'].get('status')
    identity = card_identity(parsed['meta'])
    if status not in wa.CARD_STATUSES:
        return {'quick': head_is_generated(raw), 'status': None, 'identity': identity}
    digest = {'quick': head_is_generated(raw), 'status': status, 'identity': identity}
    revisions = wa._revisions(parsed['block'])
    tokens = wa.estimate_tokens(parsed['body'])
    digest.update({
        'title': parsed['scalars'].get('title'),
        'tokens': tokens,
        'overBudget': tokens > wa.TOKEN_BUDGET or len(raw) > wa.CARD_LIMIT,
        'revisions': revisions,
        'paths': [item['path'] for item in revisions] + [span['path'] for span in wa._spans(parsed['block'])],
        'cardSha': hashlib.sha256(data).hexdigest() if len(raw) <= wa.CARD_LIMIT else None,
        'sourceHash': _source_hash_of(parsed['text']),
        'updatedAt': wa._iso(info.st_mtime),
        'text': parsed['text'].lower(),
    })
    return digest


def _card_meta(rel, digest, root, ctx):
    revisions = digest['revisions']
    stale_reason = wa._stale_reason(revisions, root, ctx['config'])
    title = digest['title']
    outcome = ctx['outcomes'].match(rel, digest['cardSha'], revisions, digest['sourceHash'])
    open_job = outcome is not None and outcome.get('jobState') in wa.OPEN_JOB_STATES
    return {
        'rel': rel,
        'title': title if isinstance(title, str) and title.strip() else PurePosixPath(rel).stem,
        'status': digest['status'],
        'tokens': digest['tokens'],
        'overBudget': digest['overBudget'],
        'stale': stale_reason is not None,
        'staleReason': stale_reason,
        'hidden': wa._is_hidden(digest['paths'], ctx['skip']),
        'updatedAt': digest['updatedAt'],
        '_pending': rel in ctx['publishing'] or open_job,
        '_outcome': outcome,
        '_revCount': len(revisions),
        '_text': digest.get('text', ''),
    }


LEDGER_DECIDED = ('pending', 'stale')


def _may_keep(digest, status, skip):
    """Whether ``wiki_adapters._keep`` keeps the card, for the filters the card alone decides."""
    if status == 'discarded':
        return digest['status'] == 'discarded'
    if digest['status'] == 'discarded':
        return False
    if status in ('verified', 'generated'):
        return digest['status'] == status
    if status == 'over_budget':
        return digest['overBudget']
    if status == 'hidden':
        return wa._is_hidden(digest['paths'], skip)
    return True


def _listed(digest):
    return digest is not None and digest.get('status') in wa.CARD_STATUSES


def _full(digests, path, *, text=False):
    return digests.full(path, _card_digest, limit=wa.CARD_LIMIT, text=text)


def _planned_cards(entries, digests, status, skip, limit):
    """The rels whose outcome the list matches: cards until the limit fills, then generated-head cards."""
    rels, kept = [], 0
    for rel, path in entries:
        if kept > limit:
            head = digests.head(path)
            if head is not None and head['quick']:
                rels.append(rel)
            continue
        digest = _full(digests, path)
        if not _listed(digest):
            continue
        if status != 'discarded' and digest['status'] == 'discarded':
            continue
        rels.append(rel)
        kept += 1 if _may_keep(digest, status, skip) else 0
    return rels


def _load_outcomes(ctx, entries, digests, status, needle, limit):
    if needle or status in LEDGER_DECIDED:
        ctx['outcomes'].ensure_all()
    else:
        ctx['outcomes'].ensure(_planned_cards(entries, digests, status, ctx['skip'], limit))


def collect(entries, root, ctx, status, needle, limit, truncated):
    digests = CardDigests(root)
    _load_outcomes(ctx, entries, digests, status, needle, limit)
    cards, summary, full = [], _empty_generated_summary(), False
    for rel, path in entries:
        if full:
            head = digests.head(path)
            if head is None or not head['quick']:
                continue
        digest = _full(digests, path, text=bool(needle) and not full)
        if not _listed(digest):
            continue
        if status != 'discarded' and digest['status'] == 'discarded':
            continue
        if not ctx['outcomes'].covers(rel):
            ctx['outcomes'].ensure_all()
        meta = _card_meta(rel, digest, root, ctx)
        _record_generated(summary, meta)
        if full or not wa._keep(meta, status, needle):
            continue
        if len(cards) >= limit:
            truncated, full = True, True
            continue
        card = {key: value for key, value in meta.items() if not key.startswith('_')}
        cards.append({**card, **_verify_fields_of(meta['_outcome'])})
    digests.commit()
    return cards, summary, truncated
