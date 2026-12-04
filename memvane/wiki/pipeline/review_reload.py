"""Review reconciliation and one-time reload for generated cards without a verify row.

The verify side (``wiki/verify/review_queue.py``) proposes one ``kind: review``
payload per machine-owned, fresh ``generated`` card, with ``expectedTargetHash``
set to the live card bytes and ``sourceRevisionsDigest`` bound to its canonical
source revisions (excluding mtime). This transaction keeps a payload only when
nothing already opens, settles, halts, or obscures that exact
``(cardSha256, sourceRevisions)``:

- an open (``queued``/``claimed``/``deferred``) row of the same target: that row reviews it;
- a durable ``verify_verdict`` suppression for the same target whose ``body_hash``
  matches the payload's ``proofDigest`` (survives 30-day job retention, carries
  proven 1.x ``verify-log.jsonl`` verdicts, and records ``requeue_exhausted``
  halts separately from verdict completion);
- a terminal ``done`` ``kind: review`` row of the same target whose
  ``expectedTargetHash`` and canonical ``sourceRevisions`` match and whose closing
  reason settled a verdict (``verified``, ``kept``, ``invalid_verdict``,
  ``invalid_extractor_json``), or a halted ``dropped/requeue_exhausted`` row;
- a surviving ``audit_events(kind='verify_log')`` verdict backed by explicit
  ``cardSha256``/``sourceRevisionsDigest`` proof or by matching ``card_image`` +
  ``card_generations`` creation proof (no intervening ``replace`` generation),
  which is promoted to durable ``verify_verdict`` on recovery;
- conservative preservation (``legacyUnverified``) when a 2.0-compiled card or
  an already-reloaded 1.x card has lost all verify jobs and verify logs with no
  positive evidence of an unpaid non-verdict close.

Non-verdict policy/transient skips (``source_folder_excluded``, ``stale_revision``)
do not mark a revision complete; once conditions recover, normal automatic review
resumes. ``reload_reviews`` keeps the legacy one-time marker entry for compatibility.
"""
from __future__ import annotations

import json
import time

from memvane.wiki.pipeline.types import (CARD_IMAGE_KIND, REQUEUE_EXHAUSTED_REASON,
                                         REVIEW_RELOAD_MARKER, TERMINAL_VERIFY_REASONS,
                                         VERIFY_VERDICT_KIND)

_AUDIT_VERDICT_VALUES = frozenset(('pass', 'fail', 'inconclusive'))
_AUDIT_VERDICT_RESULTS = frozenset(('kept', 'inconclusive', 'verified',
                                    'invalid_verdict', 'invalid_extractor_json'))
_UNPAID_SKIP_REASONS = frozenset(('source_changed_before_verify', 'source_changed_during_verify',
                                  'source_folder_excluded'))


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
    return state == 'done' and reason in TERMINAL_VERIFY_REASONS


def _is_halted_retry_row(state: str, reason: str | None) -> bool:
    return state == 'dropped' and reason == REQUEUE_EXHAUSTED_REASON


def _is_verdict_audit_payload(payload: dict) -> bool:
    return (payload.get('verdict') in _AUDIT_VERDICT_VALUES
            or payload.get('result') in _AUDIT_VERDICT_RESULTS)


def _is_unpaid_skip_audit_payload(payload: dict) -> bool:
    return payload.get('result') == 'skipped' and payload.get('reason') in _UNPAID_SKIP_REASONS


def _audit_matches_revision(log_row: dict, card_sha: str, rev_digest: str | None,
                            source_hash: str | None, card_image: dict | None,
                            generations: list[dict]) -> bool:
    """True when one ``audit_events(verify_log)`` row is proven for this exact revision."""
    payload = log_row.get('payload')
    if not isinstance(payload, dict) or payload.get('jobKind') == 'replace':
        return False
    log_sha = payload.get('cardSha256')
    if log_sha is not None:
        if log_sha != card_sha:
            return False
        log_rev = payload.get('sourceRevisionsDigest')
        return rev_digest is None or log_rev == rev_digest
    log_ns = log_row.get('created_ns')
    if type(log_ns) is not int:
        return False
    if card_image is not None:
        if card_image.get('bodyHash') != card_sha or card_image.get('updatedNs', 0) > log_ns:
            return False
    elif not source_hash:
        return False
    return _legacy_generation_anchor_matches(generations, source_hash, log_ns, has_image=card_image is not None)


def _legacy_generation_anchor_matches(generations: list[dict], source_hash: str | None,
                                      log_ns: int, *, has_image: bool) -> bool:
    """Creation generation at/before ``log_ns`` with no intervening ``replace`` (``updated``)."""
    before = [g for g in generations if type(g.get('createdNs')) is int and g['createdNs'] <= log_ns]
    if not before:
        return False
    latest = before[-1]
    if latest.get('action') != 'created':
        return False
    if source_hash and latest.get('sourceHash') != source_hash:
        return False
    if not has_image:
        after_created = any(
            type(g.get('createdNs')) is int and g['createdNs'] > log_ns and g.get('action') == 'created'
            for g in generations
        )
        if after_created:
            return False
    return True


def recover_audit_verdict(logs: list[dict], card_sha: str, rev_digest: str | None,
                          source_hash: str | None, card_image: dict | None,
                          generations: list[dict]) -> dict | None:
    """Newest proof-bound terminal verdict in ``verify_log`` for this card revision, or None."""
    for row in reversed(logs):
        payload = row.get('payload')
        if isinstance(payload, dict) and _is_verdict_audit_payload(payload):
            if _audit_matches_revision(row, card_sha, rev_digest, source_hash, card_image, generations):
                return payload
    return None


def has_unpaid_skip_audit(logs: list[dict], card_sha: str, rev_digest: str | None,
                          source_hash: str | None, card_image: dict | None,
                          generations: list[dict]) -> bool:
    """True when ``verify_log`` positively records an unpaid non-verdict skip for this revision."""
    return any(
        isinstance(row.get('payload'), dict)
        and _is_unpaid_skip_audit_payload(row['payload'])
        and _audit_matches_revision(row, card_sha, rev_digest, source_hash, card_image, generations)
        for row in reversed(logs)
    )


def _is_v2_publish_creation(gen: dict) -> bool:
    """True for a 2.0 first-card creation committed by ``finish_publish_txn``."""
    origin = gen.get('originKey')
    return (
        gen.get('action') == 'created'
        and isinstance(origin, str)
        and origin.startswith('publish:')
        and len(origin) > len('publish:')
        and not any(ch.isspace() for ch in origin)
    )


def _is_v1_manifest_write(gen: dict) -> bool:
    """True for a 1.x ``generated-manifest.jsonl`` card write imported at cutover."""
    origin = gen.get('originKey')
    return (
        gen.get('action') in ('created', 'updated')
        and isinstance(origin, str)
        and origin.startswith('v1-manifest:')
        and len(origin) > len('v1-manifest:')
    )


def _latest_live_write(generations: list[dict]) -> dict | None:
    """Newest generation row that actually wrote the live card (excludes 2.0 ``replace`` rows)."""
    for gen in reversed(generations):
        if _is_v2_publish_creation(gen) or _is_v1_manifest_write(gen):
            return gen
    return None


def is_legacy_history_unverified(card_sha: str, source_hash: str | None,
                                 card_image: dict | None, generations: list[dict],
                                 reload_marked: bool) -> bool:
    """True when a rowless card has prior ledger ancestry whose verify history is completely gone.

    Never proves a card from path/status/age/origin-prefix alone: requires matching
    ``card_image`` (when present) and that the latest live-writing generation row
    (a 2.0 first-card ``created`` publish ``originKey='publish:<tx_id>'`` or, once
    ``reload_marked``, a 1.x ``v1-manifest:`` write) matches ``source_hash``.
    Replacement enqueue rows (``action='updated'``, ``originKey=None``) never prove
    live-card history.
    """
    if (card_image is not None and card_image.get('bodyHash') != card_sha) or (
            not source_hash and card_image is None):
        return False
    latest = _latest_live_write(generations)
    if latest is None:
        return False
    if source_hash and latest.get('sourceHash') != source_hash:
        return False
    if _is_v2_publish_creation(latest):
        return True
    return bool(reload_marked and source_hash)


def _suppression_status(cur, target: str, proof_digest: str | None) -> str | None:
    if not proof_digest:
        return None
    row = cur.execute(
        'SELECT payload_json FROM suppressions WHERE kind = ? AND key = ? AND body_hash = ? LIMIT 1',
        (VERIFY_VERDICT_KIND, target, proof_digest),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row['payload_json'])
    except ValueError:
        payload = {}
    if isinstance(payload, dict) and payload.get('result') == REQUEUE_EXHAUSTED_REASON:
        return 'halted'
    return 'reviewed'


def _verify_jobs_status(cur, target: str, sha: str, revisions: list | None, *,
                        terminal_only: bool) -> str | None:
    wanted = _canonical_revisions(revisions)
    status = None
    for row in cur.execute("SELECT state, reason, payload_json FROM verify_jobs WHERE target_path = ? "
                           "AND state IN ('done', 'dropped')", (target,)):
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
        if not terminal_only or _is_terminal_verdict_row(row['state'], row['reason']):
            return 'reviewed'
        if _is_halted_retry_row(row['state'], row['reason']):
            status = 'halted'
        elif row['state'] in ('done', 'dropped') and status is None:
            status = 'unpaid_close'
    return status


def _target_ledger_evidence(cur, target: str) -> tuple[dict | None, list[dict], list[dict]]:
    img_row = cur.execute(
        'SELECT body_hash, payload_json, updated_ns FROM suppressions WHERE kind = ? AND key = ?',
        (CARD_IMAGE_KIND, target),
    ).fetchone()
    card_image = None
    if img_row is not None:
        try:
            img_payload = json.loads(img_row['payload_json'])
        except ValueError:
            img_payload = {}
        card_image = {'bodyHash': img_row['body_hash'], 'payload': img_payload, 'updatedNs': img_row['updated_ns']}
    gen_rows = cur.execute(
        'SELECT target_path, source_hash, action, origin_key, created_ns '
        'FROM card_generations WHERE target_path = ? ORDER BY id', (target,),
    ).fetchall()
    generations = [
        {'targetPath': r['target_path'], 'sourceHash': r['source_hash'], 'action': r['action'],
         'originKey': r['origin_key'], 'createdNs': r['created_ns']}
        for r in gen_rows
    ]
    log_rows = cur.execute(
        "SELECT id, created_ns, payload_json FROM audit_events WHERE kind = 'verify_log' "
        'AND target_path = ? ORDER BY id', (target,),
    ).fetchall()
    logs = []
    for row in log_rows:
        try:
            payload = json.loads(row['payload_json'])
        except ValueError:
            continue
        if isinstance(payload, dict):
            logs.append({'id': row['id'], 'created_ns': row['created_ns'], 'payload': payload})
    return card_image, generations, logs


def _persist_recovered_verdict(cur, target: str, sha: str, rev_digest: str | None,
                               proof_digest: str | None, recovered: dict, now: int) -> None:
    if not proof_digest:
        return
    reasons = recovered.get('reasons')
    row = {
        'targetPath': target,
        'cardSha256': sha,
        'sourceRevisionsDigest': rev_digest,
        'verdict': recovered.get('verdict') if isinstance(recovered.get('verdict'), str) else None,
        'result': recovered.get('result') if isinstance(recovered.get('result'), str) else None,
        'reasons': [str(r) for r in reasons] if isinstance(reasons, list) else [],
        'engine': recovered.get('engine') if isinstance(recovered.get('engine'), str) else None,
        'producedBy': recovered.get('producedBy') if isinstance(recovered.get('producedBy'), str) else None,
        'ts': recovered.get('ts') if isinstance(recovered.get('ts'), str) else None,
        'origin': 'v2_audit_recovered',
    }
    encoded = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) '
        'VALUES(?, ?, ?, ?, ?) ON CONFLICT(kind, key) DO UPDATE SET '
        'body_hash = excluded.body_hash, payload_json = excluded.payload_json, '
        'updated_ns = excluded.updated_ns',
        (VERIFY_VERDICT_KIND, target, proof_digest, encoded, now),
    )


def _classify_payload(cur, payload: dict, *, terminal_only: bool, reload_marked: bool,
                      now: int) -> tuple[str, list[dict]]:
    target, sha = payload['targetPath'], payload['expectedTargetHash']
    if cur.execute("SELECT 1 FROM verify_jobs WHERE target_path = ? AND state IN ('queued', 'claimed', 'deferred')",
                   (target,)).fetchone():
        return 'open', []
    sup_status = _suppression_status(cur, target, payload.get('proofDigest'))
    if sup_status is not None:
        return sup_status, []
    job_status = _verify_jobs_status(cur, target, sha, payload.get('sourceRevisions'),
                                     terminal_only=terminal_only)
    if job_status in ('reviewed', 'halted'):
        return job_status, []
    card_image, generations, logs = _target_ledger_evidence(cur, target)
    rev_digest = payload.get('sourceRevisionsDigest')
    source_hash = payload.get('sourceHash')
    recovered = recover_audit_verdict(logs, sha, rev_digest, source_hash, card_image, generations)
    if recovered is not None:
        _persist_recovered_verdict(cur, target, sha, rev_digest, payload.get('proofDigest'), recovered, now)
        return 'reviewed', generations
    unpaid = (job_status == 'unpaid_close'
              or has_unpaid_skip_audit(logs, sha, rev_digest, source_hash, card_image, generations))
    if terminal_only and not unpaid and is_legacy_history_unverified(
            sha, source_hash, card_image, generations, reload_marked):
        return 'legacyUnverified', generations
    if not payload.get('engine'):
        return 'engineUnknown', generations
    return 'queue', generations


def _queue_unsettled(store, cur, payloads: list[dict], *, terminal_only: bool) -> dict:
    counts = {'queued': 0, 'open': 0, 'reviewed': 0, 'halted': 0, 'legacyUnverified': 0, 'engineUnknown': 0}
    now = time.time_ns()
    reload_marked = cur.execute('SELECT 1 FROM pipeline_meta WHERE key = ?', (REVIEW_RELOAD_MARKER,)).fetchone() is not None
    touched_v1_manifest = False
    for index, payload in enumerate(payloads):
        decision, generations = _classify_payload(
            cur, payload, terminal_only=terminal_only, reload_marked=reload_marked, now=now)
        if decision == 'queue':
            store._insert_job(cur, 'verify', payload, now + index)
            counts['queued'] += 1
            if any(isinstance(g.get('originKey'), str) and g['originKey'].startswith('v1-manifest:')
                   for g in generations):
                touched_v1_manifest = True
        else:
            counts[decision] += 1
    if terminal_only and touched_v1_manifest and not reload_marked and counts['engineUnknown'] == 0:
        cur.execute('INSERT OR IGNORE INTO pipeline_meta(key, value) VALUES(?, ?)',
                    (REVIEW_RELOAD_MARKER, str(time.time())))
    return counts


def reconcile_reviews(store, payloads: list[dict]) -> dict:
    """Queue unsettled ``payloads`` in one transaction without writing a stop marker."""
    with store._write_tx() as cur:
        return _queue_unsettled(store, cur, payloads, terminal_only=True)


def reload_reviews(store, payloads: list[dict], marker: str = REVIEW_RELOAD_MARKER) -> dict:
    """Queue the unsettled ``payloads`` and set ``marker`` in one transaction."""
    with store._write_tx() as cur:
        if cur.execute('SELECT 1 FROM pipeline_meta WHERE key = ?', (marker,)).fetchone():
            return {'queued': 0, 'open': 0, 'reviewed': 0, 'halted': 0, 'legacyUnverified': 0,
                    'engineUnknown': 0, 'alreadyReloaded': True}
        counts = _queue_unsettled(store, cur, payloads, terminal_only=False)
        cur.execute('INSERT INTO pipeline_meta(key, value) VALUES(?, ?)', (marker, str(time.time())))
    return {**counts, 'alreadyReloaded': False}
