"""Card rows and the generated-card summary of one Wiki list request (``wiki_adapters.wiki_list``).

Card-derived values come from ``wiki_card_digest`` (reread only when a card's
change identifier moved); source freshness, skip settings and verify outcomes
are computed per request. Verify outcomes are read for the cards the list
matches only: those before the limit fills and every generated-prefix card,
plus ``OUTCOME_BATCH`` more cards whenever a ledger-only filter or the search
text delays the limit.
"""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath

from memvane.ui import wiki_adapters as wa
from memvane.ui.wiki_card_digest import CardDigests
from memvane.ui.wiki_generated_summary import (
    _empty_generated_summary,
    _record_generated,
    _source_hash_of,
    _verify_fields_of,
    head_is_generated,
)


def _card_digest(raw, info):
    """What the list derives from one card's bytes alone (``wiki_card_digest`` caches it)."""
    data = raw[:wa.CARD_LIMIT]
    parsed = wa._parse_card(data)
    status = parsed['scalars'].get('status')
    digest = {'quick': head_is_generated(raw), 'status': status}
    if status not in wa.CARD_STATUSES:
        return digest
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


OUTCOME_BATCH = 512


def _may_keep(digest, status, skip):
    """False only when ``wiki_adapters._keep`` rejects the card whatever its sources, ledger rows and text say."""
    if status in ('verified', 'generated'):
        return digest['status'] == status
    if status == 'over_budget':
        return digest['overBudget']
    if status == 'hidden':
        return wa._is_hidden(digest['paths'], skip)
    return True


def _listed(digest):
    return digest is not None and digest['status'] in wa.CARD_STATUSES


def _first_outcome_batch(items, status, skip, limit):
    """Cards whose outcome the list will match: those before the limit fills, and every generated one."""
    rels, kept = [], 0
    for rel, _, digest in items:
        if not _listed(digest):
            continue
        if kept <= limit:
            rels.append(rel)
            kept += 1 if _may_keep(digest, status, skip) else 0
        elif digest['quick']:
            rels.append(rel)
    return rels


def _next_outcome_batch(items, start, full):
    batch = [rel for rel, _, digest in items[start:] if _listed(digest) and (digest['quick'] or not full)]
    return batch[:OUTCOME_BATCH]


def collect(entries, root, ctx, status, needle, limit, truncated):
    digests = CardDigests(root)
    items = [(rel, path, digests.get(path, _card_digest, limit=wa.CARD_LIMIT)) for rel, path in entries]
    ctx['outcomes'].ensure(_first_outcome_batch(items, status, ctx['skip'], limit))
    cards, summary, full = [], _empty_generated_summary(), False
    for position, (rel, path, digest) in enumerate(items):
        if digest is None or (full and not digest['quick']):
            continue
        if needle and not full:
            digest = digests.get(path, _card_digest, limit=wa.CARD_LIMIT, fresh=True)
        if not _listed(digest):
            continue
        if rel not in ctx['outcomes'].loaded:
            ctx['outcomes'].ensure(_next_outcome_batch(items, position, full))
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
