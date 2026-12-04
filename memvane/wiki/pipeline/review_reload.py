"""Review reconciliation and one-time reload for generated cards without a verify row.

The verify side (``wiki/verify/review_queue.py``) proposes one ``kind: review``
payload per machine-owned, fresh ``generated`` card, with ``expectedTargetHash``
set to the live card bytes and ``sourceRevisionsDigest`` bound to its canonical
source revisions (excluding mtime). This transaction keeps a payload only when
nothing already opens or settles that exact ``(cardSha256, sourceRevisions)``:

- an open (``queued``/``claimed``) row of the same target: that row reviews it;
- a durable ``verify_verdict`` suppression for the same target whose ``body_hash``
  matches the payload's ``proofDigest`` (survives 30-day job retention and carries
  proven 1.x ``verify-log.jsonl`` verdicts);
- a terminal (``done``/``dropped``) ``kind: review`` row of the same target whose
  ``expectedTargetHash`` and canonical ``sourceRevisions`` match and whose closing
  reason settled a verdict (``verified``, ``kept``, ``invalid_verdict``,
  ``invalid_extractor_json``, ``source_folder_excluded``, or ``dropped``). A
  ``replace`` row reviewed its pending image, never the live bytes, so it does not
  count. Pre-check closes (``stale_revision``, ``card_missing``, ``superseded``)
  did not adjudicate the bytes and do not block a fresh revision.

``reconcile_reviews`` runs continuously on automatic compile passes without a
one-time stop marker, so newly eligible cards or newly configured verifiers are
picked up automatically while already settled revisions incur zero paid calls.
``reload_reviews`` keeps the legacy one-time marker entry for compatibility.
"""
from __future__ import annotations

import json
import time

from memvane.wiki.pipeline.types import (REVIEW_RELOAD_MARKER, TERMINAL_VERIFY_REASONS,
                                         VERIFY_VERDICT_KIND)


def _canonical_revisions(raw) -> tuple[tuple[str, str, str, int], ...] | None:
    if not isinstance(raw, list) or not raw:
        return None
    items = []
    for entry in raw:
        if not isinstance(entry, dict):
            return None
        path, collection, sha = entry.get('path'), entry.get('collection'), entry.get('sha256')
        size = entry.get('size')
        if not (isinstance(path, str) and isinstance(collection, str)
                and isinstance(sha, str) and type(size) is int):
            return None
        items.append((path, collection, sha, size))
    return tuple(sorted(items))


def _is_terminal_verdict_row(state: str, reason: str | None) -> bool:
    if state == 'dropped':
        return True
    return reason in TERMINAL_VERIFY_REASONS


def _reviewed(cur, target: str, sha: str, *, proof_digest: str | None = None,
              revisions: list | None = None, terminal_only: bool = True) -> bool:
    if proof_digest and cur.execute(
        'SELECT 1 FROM suppressions WHERE kind = ? AND key = ? AND body_hash = ? LIMIT 1',
        (VERIFY_VERDICT_KIND, target, proof_digest),
    ).fetchone():
        return True
    wanted = _canonical_revisions(revisions)
    for row in cur.execute("SELECT state, reason, payload_json FROM verify_jobs WHERE target_path = ? "
                           "AND state IN ('done', 'dropped')", (target,)):
        if terminal_only and not _is_terminal_verdict_row(row['state'], row['reason']):
            continue
        try:
            payload = json.loads(row['payload_json'])
        except ValueError:
            continue
        if not (isinstance(payload, dict) and payload.get('kind', 'review') == 'review'
                and payload.get('expectedTargetHash') == sha):
            continue
        if wanted is not None:
            recorded = _canonical_revisions(payload.get('sourceRevisions'))
            if recorded is not None and recorded != wanted:
                continue
        return True
    return False


def _queue_unsettled(store, cur, payloads: list[dict], *, terminal_only: bool) -> dict:
    counts = {'queued': 0, 'open': 0, 'reviewed': 0, 'engineUnknown': 0}
    now = time.time_ns()
    for index, payload in enumerate(payloads):
        target, sha = payload['targetPath'], payload['expectedTargetHash']
        if cur.execute("SELECT 1 FROM verify_jobs WHERE target_path = ? AND state IN ('queued', 'claimed')",
                       (target,)).fetchone():
            counts['open'] += 1
        elif _reviewed(cur, target, sha, proof_digest=payload.get('proofDigest'),
                       revisions=payload.get('sourceRevisions'), terminal_only=terminal_only):
            counts['reviewed'] += 1
        elif not payload.get('engine'):
            counts['engineUnknown'] += 1
        else:
            store._insert_job(cur, 'verify', payload, now + index)
            counts['queued'] += 1
    return counts


def reconcile_reviews(store, payloads: list[dict]) -> dict:
    """Queue unsettled ``payloads`` in one transaction without writing a stop marker."""
    with store._write_tx() as cur:
        return _queue_unsettled(store, cur, payloads, terminal_only=True)


def reload_reviews(store, payloads: list[dict], marker: str = REVIEW_RELOAD_MARKER) -> dict:
    """Queue the unsettled ``payloads`` and set ``marker`` in one transaction."""
    with store._write_tx() as cur:
        if cur.execute('SELECT 1 FROM pipeline_meta WHERE key = ?', (marker,)).fetchone():
            return {'queued': 0, 'open': 0, 'reviewed': 0, 'engineUnknown': 0, 'alreadyReloaded': True}
        counts = _queue_unsettled(store, cur, payloads, terminal_only=False)
        cur.execute('INSERT INTO pipeline_meta(key, value) VALUES(?, ?)', (marker, str(time.time())))
    return {**counts, 'alreadyReloaded': False}
