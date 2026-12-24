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

import hashlib
import json
import re
import time

from memvane.wiki.pipeline.review_recovery import (
    _open_review_blocks, _resolve_review_status, _unscoped_verdict_on_image, _verify_jobs_status,
    RESUMED, queue_recovery, recovery_admission,
)
from memvane.wiki.pipeline.types import (CARD_IMAGE_KIND, LEGACY_HISTORY_UNVERIFIED,
                                         REQUEUE_EXHAUSTED_REASON, REVIEW_RELOAD_MARKER,
                                         TERMINAL_VERIFY_REASONS, VERIFY_RECHECK_KIND, VERIFY_VERDICT_KIND, verify_proof_key)

_AUDIT_VERDICT_VALUES = frozenset(('pass', 'fail', 'inconclusive'))
_AUDIT_VERDICT_RESULTS = frozenset(('kept', 'inconclusive', 'verified',
                                    'invalid_verdict', 'invalid_extractor_json'))
_UNPAID_SKIP_REASONS = frozenset(('source_changed_before_verify', 'source_folder_excluded'))
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_REVISION_KEYS = frozenset(('kind', 'path', 'collection', 'sha256', 'size', 'mtimeNs'))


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


def revisions_digest_of(raw) -> str | None:
    """SHA-256 of canonical ``sourceRevisions`` (matches ``verdict_proof.revisions_digest``)."""
    if not isinstance(raw, list) or not raw:
        return None
    canon = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != _REVISION_KEYS:
            return None
        path, collection, sha = entry.get('path'), entry.get('collection'), entry.get('sha256')
        size, mtime_ns = entry.get('size'), entry.get('mtimeNs')
        if (entry.get('kind') != 'file' or not isinstance(path, str) or not path
                or not isinstance(collection, str) or not isinstance(sha, str)
                or not _SHA256_RE.fullmatch(sha)
                or type(size) is not int or size < 0 or type(mtime_ns) is not int or mtime_ns < 0):
            return None
        canon.append({'path': path, 'collection': collection, 'sha256': sha, 'size': size})
    canon.sort(key=lambda item: (item['path'], item['collection'], item['sha256'], item['size']))
    encoded = json.dumps(canon, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def proof_digest_of(card_sha: str | None, raw) -> str | None:
    """SHA-256 binding exact card bytes to canonical ``sourceRevisions``."""
    if not isinstance(card_sha, str) or len(card_sha) != 64:
        return None
    rev_digest = revisions_digest_of(raw)
    if rev_digest is None:
        return None
    payload = {'cardSha256': card_sha, 'sourceRevisionsDigest': rev_digest}
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _paid_verdict_of(payload: dict) -> dict | None:
    recorded = payload.get('_verdict')
    if isinstance(recorded, dict) and recorded.get('verdict') in _AUDIT_VERDICT_VALUES:
        return recorded
    return None


def verdict_row_from_job(target: str, state: str, reason: str | None, payload: dict) -> tuple[str, dict] | None:
    """Build ``(proofDigest, verify_verdict_row)`` from a settled ``kind: review`` job, or None."""
    if not isinstance(payload, dict) or payload.get('kind', 'review') != 'review':
        return None
    sha = payload.get('expectedTargetHash')
    revisions = payload.get('sourceRevisions')
    rev_digest = revisions_digest_of(revisions)
    proof = proof_digest_of(sha, revisions)
    if proof is None or not target:
        return None
    recorded = _paid_verdict_of(payload)
    base = {
        'targetPath': target, 'cardSha256': sha, 'sourceRevisionsDigest': rev_digest,
        'jobKind': 'review', 'producedBy': payload.get('engine') if isinstance(payload.get('engine'), str) else None,
        'origin': 'v2_job_retained',
    }
    if payload.get('_publishOrigin'):
        base['publishOrigin'] = payload['_publishOrigin']
    if recorded is not None and recorded['verdict'] == 'inconclusive':
        base['inconclusiveReasonClass'] = recorded.get('inconclusiveReasonClass', 'unknown')
    if state == 'done' and reason in TERMINAL_VERIFY_REASONS:
        return proof, _terminal_verdict_row(base, reason, recorded, payload)
    if state == 'done' and reason == 'stale_revision' and recorded is not None:
        return proof, _stale_verdict_row(base, recorded, payload)
    if state == 'dropped' and reason == REQUEUE_EXHAUSTED_REASON:
        return proof, _halted_verdict_row(base, recorded, payload)
    if state == 'dropped' and reason == 'review_recovery_interrupted':
        return proof, {**base, 'verdict': None, 'result': reason, 'reasons': [reason]}
    return None


def _terminal_verdict_row(base: dict, reason: str | None, recorded: dict | None, payload: dict) -> dict:
    if recorded is not None:
        verdict = recorded['verdict']
        result = 'verified' if reason == 'verified' else ('inconclusive' if verdict == 'inconclusive' else 'kept')
        reasons = recorded.get('reasons') if isinstance(recorded.get('reasons'), list) else []
        engine = recorded.get('engine') if isinstance(recorded.get('engine'), str) else None
        ts = recorded.get('ts') if isinstance(recorded.get('ts'), str) else payload.get('ts')
        return {**base, 'verdict': verdict, 'result': result, 'reasons': [str(r) for r in reasons],
                'engine': engine, 'ts': ts if isinstance(ts, str) else None}
    verdict = 'pass' if reason == 'verified' else None
    reasons = [reason] if reason in ('invalid_verdict', 'invalid_extractor_json') else []
    ts = payload.get('ts') if isinstance(payload.get('ts'), str) else None
    return {**base, 'verdict': verdict, 'result': reason, 'reasons': reasons, 'engine': None, 'ts': ts}


def _stale_verdict_row(base: dict, recorded: dict, payload: dict) -> dict:
    verdict = recorded['verdict']
    reasons = recorded.get('reasons') if isinstance(recorded.get('reasons'), list) else []
    engine = recorded.get('engine') if isinstance(recorded.get('engine'), str) else None
    ts = recorded.get('ts') if isinstance(recorded.get('ts'), str) else payload.get('ts')
    row = {
        **base, 'verdict': verdict, 'reasons': [str(r) for r in reasons],
        'engine': engine, 'ts': ts if isinstance(ts, str) else None,
        'publishHeld': 'source_changed_during_verify',
    }
    if verdict == 'pass':
        return {**row, 'result': 'publish_held', 'pendingPublish': True, 'recorded': recorded}
    return {**row, 'result': 'inconclusive' if verdict == 'inconclusive' else 'kept'}


def _halted_verdict_row(base: dict, recorded: dict | None, payload: dict) -> dict:
    if recorded is not None and recorded.get('verdict') in ('fail', 'inconclusive'):
        return _stale_verdict_row(base, recorded, payload)
    ts = payload.get('ts') if isinstance(payload.get('ts'), str) else None
    retry = payload.get('_settlementRetry')
    row = {**base, 'verdict': None, 'result': REQUEUE_EXHAUSTED_REASON,
           'reasons': [REQUEUE_EXHAUSTED_REASON], 'engine': None, 'ts': ts}
    if isinstance(retry, dict) and isinstance(retry.get('reason'), str):
        row['reasons'].append(retry['reason'])
        if retry.get('engineEnvironment'):
            row['engineEnvironment'] = retry['engineEnvironment']
        if recorded is not None and recorded.get('verdict') == 'pass':
            row.update(verdict='pass', engine=recorded.get('engine'), recorded=recorded)
    return row


def _is_terminal_verdict_row(state: str, reason: str | None) -> bool:
    return state == 'done' and reason in TERMINAL_VERIFY_REASONS


def _is_halted_retry_row(state: str, reason: str | None) -> bool:
    return state == 'dropped' and reason == REQUEUE_EXHAUSTED_REASON


def _is_verdict_audit_payload(payload: dict) -> bool:
    if payload.get('reason') == 'source_changed_during_verify' and payload.get('verdict') == 'pass':
        return False
    return (payload.get('verdict') in _AUDIT_VERDICT_VALUES
            or payload.get('result') in _AUDIT_VERDICT_RESULTS)


def _is_unpaid_skip_audit_payload(payload: dict) -> bool:
    return (payload.get('result') == 'skipped'
            and payload.get('reason') in _UNPAID_SKIP_REASONS
            and payload.get('verdict') is None)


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
    if type(log_ns) is not int or card_image is None:
        return False
    if card_image.get('bodyHash') != card_sha or card_image.get('updatedNs', 0) > log_ns:
        return False
    return _legacy_generation_anchor_matches(generations, source_hash, log_ns, has_image=True)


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
    """True for a 2.0 direct publish (first card or revived discarded card) committed by ``finish_publish_txn``."""
    origin = gen.get('originKey')
    return (
        gen.get('action') in ('created', 'updated')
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


def _has_verdict_log_since(logs, since_ns: int) -> bool:
    return any(
        isinstance(row.get('payload'), dict)
        and (row['payload'].get('verdict') in _AUDIT_VERDICT_VALUES
             or row['payload'].get('result') in _AUDIT_VERDICT_RESULTS)
        and type(row.get('created_ns')) is int
        and row['created_ns'] >= since_ns
        for row in logs
    )


def _is_explicit_disabled_creation(gen: dict, card_sha: str, rev_digest: str | None) -> bool:
    if gen.get('reviewState') != 'unreviewed_disabled' or gen.get('cardSha256') != card_sha:
        return False
    gen_rev = gen.get('sourceRevisionsDigest')
    return rev_digest is None or gen_rev == rev_digest


def is_legacy_history_unverified(card_sha: str, source_hash: str | None,
                                 card_image: dict | None, generations: list[dict],
                                 reload_marked: bool) -> bool:
    """Recognize an imported manifest whose card and source evidence still agree."""
    latest = _latest_live_write(generations)
    return bool(reload_marked and latest and _is_v1_manifest_write(latest) and source_hash
                and latest.get('sourceHash') == source_hash
                and (card_image is None or card_image.get('bodyHash') == card_sha))


def unresolved_publish_history(sha, card_image, generations, logs):
    latest = _latest_live_write(generations)
    if latest is not None and _is_v2_publish_creation(latest):
        return True
    return bool(card_image and card_image.get('bodyHash') == sha
                and _has_verdict_log_since(logs, card_image['updatedNs']))


def current_publish_generation(card_sha, rev_digest, card_image, generations):
    """Return the generation of an exact published image, excluding migration ancestry."""
    if card_image and card_image.get('bodyHash') == card_sha and rev_digest:
        lineage = card_image.get('lineage')
        if lineage and lineage.get('sourceRevisionsDigest') in (None, rev_digest):
            return {**lineage, 'sourceRevisionsDigest': rev_digest}
    latest = _latest_live_write(generations)
    if (card_image and card_image.get('bodyHash') == card_sha and rev_digest and latest
            and _is_v2_publish_creation(latest) and latest.get('cardSha256') == card_sha
            and latest.get('sourceRevisionsDigest') == rev_digest):
        return latest
    return None


def generation_audit(logs, generation, generations, sha, rev_digest):
    if not generation or generation.get('ambiguous'):
        return logs
    repeated = sum(row.get('cardSha256') == sha and row.get('sourceRevisionsDigest') == rev_digest
                   for row in generations if _is_v2_publish_creation(row)) > 1
    origin = generation['originKey']
    return [row for row in logs if row['payload'].get('publishOrigin') == origin
            or (not repeated and row['payload'].get('publishOrigin') is None)]


def write_review_suppression(cur, target, proof, payload, now, *, protect_only=False):
    """Write the legacy slot and its generation-bound copy in the same transaction."""
    from memvane.wiki.pipeline.types import VERIFY_PROOF_KIND
    image, generations, _ = _target_ledger_evidence(cur, target, include_audit=False)
    generation = current_publish_generation(payload.get('cardSha256'), payload.get('sourceRevisionsDigest'),
                                            image, generations)
    payload = dict(payload)
    if generation and payload.get('publishOrigin') not in (None, generation['originKey']):
        generation = None
    if generation:
        payload['publishOrigin'] = generation['originKey']
    origin = payload.get('publishOrigin')
    known_origin = origin is not None and cur.execute(
        'SELECT 1 FROM card_generations WHERE target_path=? AND origin_key=?', (target, origin),
    ).fetchone() is not None
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    keys = [] if protect_only else [(VERIFY_VERDICT_KIND, target)]
    if generation or known_origin:
        keys.append((VERIFY_PROOF_KIND, verify_proof_key(target, origin, proof)))
    conflict = ('DO NOTHING' if protect_only else 'DO UPDATE SET body_hash=excluded.body_hash, '
                'payload_json=excluded.payload_json, updated_ns=excluded.updated_ns')
    cur.executemany(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
        'ON CONFLICT(kind, key) ' + conflict,
        [(kind, key, proof, encoded, now) for kind, key in keys],
    )


def _restore_or_protect_review_row(cur, target, proof_digest, origin, row, now):
    from memvane.wiki.pipeline.types import VERIFY_PROOF_KIND
    protected = cur.execute('SELECT payload_json FROM suppressions WHERE kind = ? AND key = ? AND body_hash = ?',
                            (VERIFY_PROOF_KIND, verify_proof_key(target, origin, proof_digest),
                             proof_digest)).fetchone()
    if protected is not None:
        try:
            prior = json.loads(row['payload_json']) if row is not None else None
        except (TypeError, ValueError):
            prior = None
        if not isinstance(prior, dict) or prior.get('publishOrigin') not in (None, origin):
            write_review_suppression(cur, target, proof_digest, json.loads(protected['payload_json']), now)
            row = protected
    elif row is not None:
        try:
            prior = json.loads(row['payload_json'])
        except (TypeError, ValueError):
            prior = None
        if isinstance(prior, dict) and prior.get('publishOrigin') in (None, origin):
            write_review_suppression(cur, target, proof_digest, prior, now, protect_only=True)
    return row


def _suppression_status(cur, target: str, proof_digest: str | None, generation, now, engine_environment=None) -> tuple[str | None, dict | None]:
    if not proof_digest:
        return None, None
    row = cur.execute(
        'SELECT payload_json FROM suppressions WHERE kind = ? AND key = ? AND body_hash = ? LIMIT 1',
        (VERIFY_VERDICT_KIND, target, proof_digest),
    ).fetchone()
    origin = generation['originKey'] if generation else None
    if origin:
        row = _restore_or_protect_review_row(cur, target, proof_digest, origin, row, now)
    if row is None:
        return None, None
    try:
        payload = json.loads(row['payload_json'])
    except ValueError:
        payload = {}
    if generation and generation.get('ambiguous') and isinstance(payload, dict):
        payload = {**payload, 'publishOrigin': origin}
    return _review_payload_status(payload, origin, engine_environment)


def _review_payload_status(payload, origin, engine_environment):
    if not isinstance(payload, dict):
        return 'reviewed', None
    if payload.get('publishOrigin') not in (None, origin):
        return None, None
    result = payload.get('result')
    if result == REQUEUE_EXHAUSTED_REASON and payload.get('verdict') not in _AUDIT_VERDICT_VALUES:
        previous = payload.get('engineEnvironment')
        if previous and engine_environment and previous != engine_environment:
            return 'resume_environment', None
        return ('environment_wait' if previous else 'halted'), None
    if result == LEGACY_HISTORY_UNVERIFIED:
        return 'legacyUnverified', None
    if result in ('invalid_verdict', 'invalid_extractor_json'):
        return 'closed', None
    if payload.get('verdict') == 'pass' and payload.get('pendingPublish') is True:
        saved = payload.get('recorded')
        if isinstance(saved, dict) and saved.get('verdict') == 'pass':
            return 'resume_pass', saved
    return 'reviewed', None


def _generation_entry(row) -> dict:
    entry = {
        'id': row['id'], 'targetPath': row['target_path'], 'sourceHash': row['source_hash'],
        'action': row['action'], 'originKey': row['origin_key'], 'createdNs': row['created_ns'],
    }
    try:
        meta = json.loads(row['row_json'])
    except (TypeError, ValueError):
        return entry
    if isinstance(meta, dict):
        for key in ('reviewState', 'cardSha256', 'sourceRevisionsDigest', 'initialReviewJobId'):
            if isinstance(meta.get(key), str):
                entry[key] = meta[key]
    return entry


def _target_ledger_evidence(cur, target: str, *, include_audit=True) -> tuple[dict | None, list[dict], list[dict]]:
    from memvane.wiki.pipeline.image_history import image_lineage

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
        card_image['lineage'] = image_lineage(cur, target, card_image)
    gen_rows = cur.execute(
        'SELECT id, target_path, source_hash, action, origin_key, created_ns, row_json '
        'FROM card_generations WHERE target_path = ? ORDER BY id', (target,),
    ).fetchall()
    generations = [_generation_entry(r) for r in gen_rows]
    if not include_audit:
        return card_image, generations, []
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
    verdict = recovered.get('verdict') if isinstance(recovered.get('verdict'), str) else None
    result = recovered.get('result') if isinstance(recovered.get('result'), str) else None
    if result is None and verdict in ('fail', 'inconclusive'):
        result = 'inconclusive' if verdict == 'inconclusive' else 'kept'
    row = {
        'targetPath': target,
        'cardSha256': sha,
        'sourceRevisionsDigest': rev_digest,
        'jobKind': 'review',
        'verdict': verdict,
        'result': result,
        'reasons': [str(r) for r in reasons] if isinstance(reasons, list) else [],
        'engine': recovered.get('engine') if isinstance(recovered.get('engine'), str) else None,
        'producedBy': recovered.get('producedBy') if isinstance(recovered.get('producedBy'), str) else None,
        'ts': recovered.get('ts') if isinstance(recovered.get('ts'), str) else None,
        'origin': 'v2_audit_recovered',
    }
    write_review_suppression(cur, target, proof_digest, row, now)


def _current_recheck_status(cur, target, payload, origin):
    if not origin:
        return None
    proof, saved = receipt(cur, target)
    if proof != payload.get('proofDigest') or saved.get('origin') != origin:
        return None
    if saved.get('state') == 'initial_unpaid':
        retry_engine = payload.get('_engineEnvironment')
        can_resume = payload.get('engine') and retry_engine not in (None, *saved.get('failedEnvironments', ()))
        return 'resume_environment' if can_resume else 'halted'
    if saved.get('j2') or saved.get('state') in ('stopped', 'regenerating', 'regeneration_stopped', 'regenerated'):
        return 'reviewed'
    return None


def _classify_payload(cur, payload: dict, *, terminal_only: bool, reload_marked: bool,
                      now: int) -> tuple[str, list[dict], dict | None]:
    target, sha = payload['targetPath'], payload['expectedTargetHash']
    if _open_review_blocks(cur, payload):
        return 'open', [], None
    card_image, generations, logs = _target_ledger_evidence(cur, target)
    rev_digest = payload.get('sourceRevisionsDigest')
    current = current_publish_generation(sha, rev_digest, card_image, generations)
    origin = current['originKey'] if current else None
    if current and current.get('review'):
        return 'reviewed', [], None
    if recovery_admission(cur, payload, current, None) == 'used':
        return 'reviewed', [], None
    recheck_status = _current_recheck_status(cur, target, payload, origin)
    if recheck_status is not None:
        return recheck_status, generations, None
    logs = generation_audit(logs, current, generations, sha, rev_digest)
    sup_status, sup_recorded = _suppression_status(cur, target, payload.get('proofDigest'), current, now,
                                                       payload.get('_engineEnvironment'))
    if sup_status not in (None, 'environment_wait', 'halted', 'closed'):
        return sup_status, generations, sup_recorded
    job_status, job_recorded = _verify_jobs_status(cur, target, sha, payload.get('sourceRevisions'),
                                                   terminal_only=terminal_only, origin=origin,
                                                   ambiguous=bool(current and current.get('ambiguous')))
    if job_status in ('resume_pass', 'reviewed'):
        if job_status == 'reviewed' and job_recorded is not None:
            _persist_recovered_verdict(cur, target, sha, payload.get('sourceRevisionsDigest'),
                                       payload.get('proofDigest'), job_recorded, now)
        return job_status, generations, job_recorded
    evidence = card_image, generations, logs
    status = sup_status or job_status
    if status in ('environment_wait', 'halted', 'closed', 'unpaid_close'):
        settled = _resolve_review_status(cur, payload, current, status, evidence, now)
        if settled is not None:
            return settled
    return _classify_unsettled(cur, payload, current, evidence,
                              terminal_only=terminal_only, reload_marked=reload_marked,
                              unpaid_close=job_status == 'unpaid_close', now=now)


def _classify_unsettled(cur, payload, current, evidence, *, terminal_only, reload_marked, unpaid_close, now):
    card_image, generations, logs = evidence
    target, sha = payload['targetPath'], payload['expectedTargetHash']
    rev_digest, source_hash = payload.get('sourceRevisionsDigest'), payload.get('sourceHash')
    recovered = recover_audit_verdict(logs, sha, rev_digest, source_hash, card_image, generations)
    if recovered is not None:
        _persist_recovered_verdict(cur, target, sha, rev_digest, payload.get('proofDigest'), recovered, now)
        return 'reviewed', generations, None
    unpaid = unpaid_close or has_unpaid_skip_audit(logs, sha, rev_digest, source_hash, card_image, generations)
    if terminal_only and not current and not unpaid and is_legacy_history_unverified(
            sha, source_hash, card_image, generations, reload_marked):
        return 'legacyUnverified', generations, None
    if terminal_only and not current and not unpaid and unresolved_publish_history(sha, card_image, generations, logs):
        return 'halted', generations, None
    if not payload.get('engine'):
        return 'engineUnknown', generations, None
    missing = current and not unpaid and not _is_explicit_disabled_creation(current, sha, rev_digest)
    if missing and not current.get('ambiguous') and _unscoped_verdict_on_image(logs, card_image):
        return 'halted', generations, None
    repair = recovery_admission(cur, payload, current, 'missing')
    if repair:
        return 'queue_recovery', [current], repair
    return ('queue_current_history_missing' if missing else 'queue'), [current] if current else generations, None


def _queue_unsettled(store, cur, payloads: list[dict], *, terminal_only: bool) -> dict:
    counts = {'queued': 0, 'open': 0, 'reviewed': 0, 'halted': 0, 'legacyUnverified': 0, 'engineUnknown': 0}
    now = time.time_ns()
    reload_marked = cur.execute('SELECT 1 FROM pipeline_meta WHERE key = ?', (REVIEW_RELOAD_MARKER,)).fetchone() is not None
    touched_v1_manifest = False
    for index, payload in enumerate(payloads):
        decision, generations, saved_recorded = _classify_payload(
            cur, payload, terminal_only=terminal_only, reload_marked=reload_marked, now=now)
        if decision == 'queue_recovery':
            queue_recovery(store, cur, payload, saved_recorded, generations[0], now + index)
            counts['queued'] += 1
            continue
        if decision in ('resume_pass', 'resume_environment', 'queue', 'queue_current_history_missing'):
            payload = _reload_origin(payload, generations)
        if decision == 'resume_pass' and saved_recorded is not None:
            resumed = {
                **payload, '_verdict': saved_recorded,
                'engine': payload.get('engine') or saved_recorded.get('engine') or '',
                'trigger': 'resume_pass_publish',
            }
            store._insert_job(cur, 'verify', resumed, now + index)
            counts['queued'] += 1
        elif decision in ('resume_environment', 'queue', 'queue_current_history_missing'):
            if decision == 'queue_current_history_missing':
                counts['currentHistoryMissing'] = counts.get('currentHistoryMissing', 0) + 1
                payload = {**payload, 'reloadReason': 'current_history_missing'}
            if decision == 'resume_environment':
                payload = {**payload, RESUMED: True}
            store._insert_job(cur, 'verify', payload, now + index, first_review=decision != 'queue_current_history_missing')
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


def _reload_origin(payload, generations):
    current = generations[-1] if generations and generations[-1].get('txn') else _latest_live_write(generations)
    if current is not None and current.get('cardSha256') == payload['expectedTargetHash']:
        return {**payload, '_publishOrigin': current['originKey']}
    return payload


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


# -- generation-bound automatic review and rollout receipts ------------------------------------

def _dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def receipt(cur, target):
    row = cur.execute(
        'SELECT body_hash, payload_json FROM suppressions WHERE kind=? AND key=?',
        (VERIFY_RECHECK_KIND, target),
    ).fetchone()
    return (row['body_hash'], json.loads(row['payload_json'])) if row else (None, {})


def write_receipt(cur, target, proof, payload, now):
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?,?,?,?,?) '
        'ON CONFLICT(kind, key) DO UPDATE SET body_hash=excluded.body_hash, '
        'payload_json=excluded.payload_json, updated_ns=excluded.updated_ns',
        (VERIFY_RECHECK_KIND, target, proof, _dumps(payload), now),
    )


def _first_review_anchor(cur, target, job_id, job, verdict, *, require_observed_inode=True):
    card_sha = verdict.get('cardSha256')
    revision = revisions_digest_of(job.get('sourceRevisions'))
    image, generations, _ = _target_ledger_evidence(cur, target, include_audit=False)
    generation = current_publish_generation(card_sha, revision, image, generations)
    if (not generation or generation.get('initialReviewJobId') != job_id
            or job.get('_publishOrigin') != generation['originKey']
            or verdict.get('sourceRevisionsDigest') != revision):
        return None
    inode = image['payload'].get('inode')
    if type(inode) is not int or (require_observed_inode and job.get('_verdict')
                                  and inode != job['_verdict'].get('verifyInode')):
        return None
    return {'origin': generation['originKey'], 'generationId': generation['id'],
            'j1': job_id, 'inode': inode, 'cardSha256': card_sha,
            'sourceRevisionsDigest': revision}


def record_unpaid_first(cur, target, job_id, job, retry, now):
    sha = job.get('expectedTargetHash')
    revisions = job.get('sourceRevisions')
    proof = proof_digest_of(sha, revisions)
    if proof is None:
        return
    anchor = _first_review_anchor(cur, target, job_id, job, {
        'cardSha256': sha, 'sourceRevisionsDigest': revisions_digest_of(revisions),
    })
    if anchor:
        _, prior = receipt(cur, target)
        failed = list(prior.get('failedEnvironments', ())) if prior.get('origin') == anchor['origin'] else []
        if retry['engineEnvironment'] not in failed:
            failed.append(retry['engineEnvironment'])
        write_receipt(cur, target, proof, {**anchor, 'state': 'initial_unpaid',
                                          'engineEnvironment': retry['engineEnvironment'],
                                          'failedEnvironments': failed,
                                          'reason': retry['reason']}, now)


def _released_unavailable_first(cur, target, origin, sha, job_id, environment):
    """Only the released planner's pre-candidate skip proves zero paid entries."""
    rows = cur.execute(
        "SELECT job_id,payload_json,state,reason,attempt_count FROM verify_jobs WHERE target_path=? AND job_id!=? "
        "AND json_extract(payload_json,'$._publishOrigin')=? LIMIT 2", (target, job_id, origin),
    ).fetchall()
    if len(rows) != 1:
        return None
    old = rows[0]
    payload = json.loads(old['payload_json'])
    retry = payload.get('_settlementRetry') or {}
    if (old['state'] != 'dropped' or old['reason'] != 'requeue_exhausted' or old['attempt_count'] != 2
            or payload.get('expectedTargetHash') != sha or payload.get('_verdict')
            or retry.get('reason') != 'producing_engine_unavailable'
            or not retry.get('engineEnvironment')
            or environment in (None, retry.get('engineEnvironment'))):
        return None
    prefix = f"verify:{old['job_id']}:"
    paid = cur.execute("SELECT 1 FROM suppressions WHERE kind='paid_attempt' AND key>=? AND key<? LIMIT 1",
                       (prefix, prefix + '\uffff')).fetchone()
    return None if paid else old['job_id']


def bind_first_review(cur, payload, job_id, now):
    """Bind the first writer after disabled publication or proven zero paid attempts."""
    target = payload['targetPath']
    sha, revision = payload.get('expectedTargetHash'), revisions_digest_of(payload.get('sourceRevisions'))
    image, generations, _ = _target_ledger_evidence(cur, target, include_audit=False)
    generation = current_publish_generation(sha, revision, image, generations)
    if generation is None:
        return
    origin = generation['originKey']
    proof, prior = receipt(cur, target)
    first = generation.get('initialReviewJobId')
    legacy = None
    if not first and generation.get('reviewState') == 'queued':
        legacy = _released_unavailable_first(cur, target, origin, sha, job_id, payload.get('_engineEnvironment'))
    unpaid = (first and prior.get('j1') == first and prior.get('origin') == origin
              and prior.get('state') == 'initial_unpaid'
              and payload.get('_engineEnvironment') not in (None, *prior.get('failedEnvironments', ())))
    if not (unpaid or legacy) and (first or generation.get('reviewState') != 'unreviewed_disabled'):
        return
    other = cur.execute(
        "SELECT 1 FROM verify_jobs WHERE target_path=? AND job_id NOT IN (?, ?) "
        "AND json_extract(payload_json, '$.expectedTargetHash')=? LIMIT 1",
        (target, job_id, first or legacy or '', sha),
    ).fetchone()
    if other or not (unpaid or legacy) and cur.execute(
        "SELECT 1 FROM suppressions WHERE kind='verify_verdict' AND key=?", (target,),
    ).fetchone():
        return
    cur.execute("UPDATE card_generations SET row_json=json_set(row_json,'$.initialReviewJobId',?) WHERE id=?",
                (job_id, generation['id']))
    cur.execute("UPDATE verify_jobs SET payload_json=json_set(payload_json,'$._publishOrigin',?) WHERE job_id=?",
                (origin, job_id))
    if unpaid:
        write_receipt(cur, target, proof, {**prior, 'state': 'initial_resumed', 'j1': job_id}, now)
