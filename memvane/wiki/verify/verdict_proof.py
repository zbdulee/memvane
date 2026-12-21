"""Proof-bound verify verdict receipts, 1.x log import, and revision-matched lookups.

A terminal verdict is bound to ``(targetPath, cardSha256, canonical sourceRevisions)``
— never to ``targetPath`` or ``status`` alone, and excluding ``mtimeNs`` so mtime-only
churn never causes a duplicate paid review or breaks a verdict match.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3

from memvane.kernel.paths import now_iso as _now_iso
from memvane.wiki.card import api as yaml_scalars, types as wiki_markers
from memvane.wiki.pipeline.types import (CARD_IMAGE_KIND, LEGACY_HISTORY_UNVERIFIED,
                                         REQUEUE_EXHAUSTED_REASON, REVIEW_RELOAD_MARKER,
                                         TERMINAL_VERIFY_REASONS, VERIFY_RECHECK_KIND, VERIFY_VERDICT_KIND,
                                         verify_proof_key)

_OPEN_STATES = frozenset(('queued', 'claimed', 'deferred'))
_TERMINAL_V1_RESULTS = frozenset(('verified', 'kept', 'inconclusive', 'invalid_verdict', 'invalid_extractor_json'))
_TERMINAL_VERDICTS = frozenset(('pass', 'fail', 'inconclusive'))
PUBLISH_HELD_RESULT = 'publish_held'
INCONCLUSIVE_REASON_CLASSES = frozenset(('infra', 'insufficient_evidence', 'partial_support'))


def inconclusive_reason_class(reasons, claims):
    signals = {reason.strip().lower() for reason in reasons
               if isinstance(reason, str) and reason.strip().isascii()} & INCONCLUSIVE_REASON_CLASSES
    support = {claim['supported'] for claim in claims
               if isinstance(claim, dict) and type(claim.get('supported')) is bool}
    if support == {True, False}:
        signals.add('partial_support')
    return next(iter(signals)) if len(signals) == 1 else 'unknown'


def inconclusive_fields(verdict, recorded):
    if verdict != 'inconclusive':
        return {}
    value = (recorded or {}).get('inconclusiveReasonClass')
    known = isinstance(value, str) and value in INCONCLUSIVE_REASON_CLASSES
    return {'inconclusiveReasonClass': value if known else 'unknown'}


def canonical_revisions(raw) -> list[dict] | None:
    """Sorted list of ``{path, collection, sha256, size}`` (no mtime), or None."""
    if not isinstance(raw, list) or not raw:
        return None
    out = []
    for item in raw:
        norm = yaml_scalars.normalize_source_revision(item)
        if norm is None:
            return None
        out.append({
            'path': norm['path'],
            'collection': norm['collection'],
            'sha256': norm['sha256'],
            'size': norm['size'],
        })
    return sorted(out, key=lambda entry: (entry['path'], entry['collection'], entry['sha256'], entry['size']))


def revisions_digest(revisions) -> str | None:
    """SHA-256 of canonical ``sourceRevisions`` (excluding mtime), or None."""
    canon = canonical_revisions(revisions)
    if canon is None:
        return None
    encoded = json.dumps(canon, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def revision_proof_digest(card_sha256: str | None, revisions) -> str | None:
    """SHA-256 binding exact card bytes to canonical ``sourceRevisions``."""
    if not isinstance(card_sha256, str) or len(card_sha256) != 64:
        return None
    rev_digest = revisions_digest(revisions)
    if rev_digest is None:
        return None
    payload = {'cardSha256': card_sha256, 'sourceRevisionsDigest': rev_digest}
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def build_verdict_row(
    target_path: str, card_sha256: str, revisions, *,
    verdict: str | None, result: str, reasons: list[str] | None = None,
    engine: str | None = None, produced_by: str | None = None,
    ts: str | None = None, origin: str = 'v2', job_kind: str = 'review',
    pending_publish: bool = False, publish_held: str | None = None,
    recorded: dict | None = None, negative_streak: dict | None = None,
    displaced_card_sha256: str | None = None,
) -> tuple[str | None, dict | None]:
    """Build ``(proof_digest, payload_dict)`` for a proof-bound ``verify_verdict`` suppression."""
    proof = revision_proof_digest(card_sha256, revisions)
    if proof is None or not target_path:
        return None, None
    row: dict = {
        'targetPath': target_path,
        'cardSha256': card_sha256,
        'sourceRevisionsDigest': revisions_digest(revisions),
        'jobKind': job_kind,
        'verdict': verdict,
        'result': result,
        'reasons': list(reasons or ()),
        'engine': engine,
        'producedBy': produced_by,
        'ts': ts or _now_iso(),
        'origin': origin,
        **inconclusive_fields(verdict, recorded),
    }
    if pending_publish and isinstance(recorded, dict):
        row['pendingPublish'] = True
        row['recorded'] = recorded
    if publish_held:
        row['publishHeld'] = publish_held
    if isinstance(negative_streak, dict):
        row['negativeStreak'] = dict(negative_streak)
    if isinstance(displaced_card_sha256, str) and len(displaced_card_sha256) == 64:
        row['displacedCardSha256'] = displaced_card_sha256
    return proof, row


def record_terminal_verdict(
    root: Path, target_path: str, card_sha256: str, revisions, *,
    verdict: str | None, result: str, reasons: list[str] | None = None,
    engine: str | None = None, produced_by: str | None = None,
    ts: str | None = None, origin: str = 'v2', job_kind: str = 'review',
    pending_publish: bool = False, publish_held: str | None = None,
    recorded: dict | None = None, negative_streak: dict | None = None,
    store=None,
) -> bool:
    """Persist one proof-bound terminal verdict suppression (survives 30-day job retention)."""
    from memvane.wiki.pipeline import api as pipeline
    proof, row = build_verdict_row(
        target_path, card_sha256, revisions,
        verdict=verdict, result=result, reasons=reasons, engine=engine,
        produced_by=produced_by, ts=ts, origin=origin, job_kind=job_kind,
        pending_publish=pending_publish, publish_held=publish_held,
        recorded=recorded, negative_streak=negative_streak,
    )
    if proof is None or row is None:
        return False
    if store is not None:
        try:
            store.set_suppression(VERIFY_VERDICT_KIND, target_path, proof, row)
            return True
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return False
    return pipeline.set_suppression(root, VERIFY_VERDICT_KIND, target_path, proof, row)


# -- 1.x cutover proof-bound verdict import ----------------------------------------------------


def _instant(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _is_terminal_v1_log(row: dict) -> bool:
    result = row.get('result')
    verdict = row.get('verdict')
    return result in _TERMINAL_V1_RESULTS or verdict in _TERMINAL_VERDICTS


def _latest_v1_logs(logs: list[dict]) -> dict[str, tuple[datetime, dict]]:
    latest: dict[str, tuple[datetime, dict]] = {}
    for row in logs:
        if not isinstance(row, dict) or not _is_terminal_v1_log(row):
            continue
        target, moment = row.get('targetPath'), _instant(row.get('ts'))
        if not isinstance(target, str) or moment is None:
            continue
        prev = latest.get(target)
        if prev is None or moment >= prev[0]:
            latest[target] = (moment, row)
    return latest


def _latest_manifest_by_target(manifest: list[dict]) -> dict[str, tuple[datetime | None, dict]]:
    latest: dict[str, tuple[datetime | None, dict]] = {}
    for row in manifest:
        if not isinstance(row, dict):
            continue
        target = row.get('targetPath')
        if isinstance(target, str) and target:
            latest[target] = (_instant(row.get('ts')), row)
    return latest


def _strictly_before_log(raw_ts, row_ts: datetime, log_ts: datetime) -> bool:
    """True only when ``row_ts`` is provably older than ``log_ts`` (accounts for whole-second 1.x compile ts)."""
    if isinstance(raw_ts, str) and '.' not in raw_ts and row_ts.microsecond == 0:
        return log_ts >= row_ts + timedelta(seconds=1)
    return log_ts > row_ts


def _has_open_v1_queue(queued: list[dict], target: str, log_ts: datetime, live_text: str) -> bool:
    from memvane.wiki.verify.review_queue import candidate_matches_job
    for row in queued:
        if not isinstance(row, dict) or row.get('targetPath') != target or 'pendingPath' in row:
            continue
        if candidate_matches_job(live_text, row):
            return True
        row_ts = _instant(row.get('ts'))
        if row_ts is None or not _strictly_before_log(row.get('ts'), row_ts, log_ts):
            return True
    return False


def _v1_log_has_full_proof(log_row: dict, sha: str, rev_digest: str | None) -> bool:
    """Explicit original role, full card image SHA, and canonical source revision proof."""
    return (
        log_row.get('jobKind') == 'review'
        and log_row.get('cardSha256') == sha
        and rev_digest is not None
        and log_row.get('sourceRevisionsDigest') == rev_digest
    )


def _v1_claimed_plausible(claimed: list[dict], target: str, text: str, sha: str, log_ts: datetime) -> bool:
    from memvane.wiki.verify.review_queue import candidate_matches_job
    for row in reversed(claimed):
        if not isinstance(row, dict) or row.get('targetPath') != target or 'pendingPath' in row:
            continue
        row_ts = _instant(row.get('ts'))
        if row_ts is not None and row_ts > log_ts:
            continue
        if row.get('expectedTargetHash') not in (None, sha):
            continue
        if candidate_matches_job(text, row):
            return True
    return False


def _v1_manifest_plausible(manifest_entry, source_hash: str, log_ts: datetime) -> bool:
    if manifest_entry is None:
        return False
    m_ts, m_row = manifest_entry
    if m_row.get('sourceHash') != source_hash:
        return False
    return m_ts is not None and m_ts <= log_ts


def _v1_verdict_row(target: str, sha: str, revisions, proof: str, log_row: dict) -> dict:
    reasons = log_row.get('reasons')
    verdict = log_row.get('verdict')
    result = log_row.get('result')
    return {
        'key': target,
        'bodyHash': proof,
        'row': {
            'targetPath': target,
            'cardSha256': sha,
            'sourceRevisionsDigest': revisions_digest(revisions),
            'jobKind': 'review',
            'verdict': verdict if isinstance(verdict, str) else None,
            'result': result if isinstance(result, str) else None,
            'reasons': [str(r) for r in reasons] if isinstance(reasons, list) else [],
            'engine': log_row.get('engine') if isinstance(log_row.get('engine'), str) else None,
            'producedBy': log_row.get('producedBy') if isinstance(log_row.get('producedBy'), str) else None,
            'ts': log_row.get('ts') if isinstance(log_row.get('ts'), str) else None,
            'origin': 'v1_log',
        },
    }


def _v1_unproved_verdict_row(target: str, sha: str, revisions, proof: str, log_row: dict) -> dict:
    return {
        'key': target,
        'bodyHash': proof,
        'row': {
            'targetPath': target,
            'cardSha256': sha,
            'sourceRevisionsDigest': revisions_digest(revisions),
            'verdict': None,
            'result': LEGACY_HISTORY_UNVERIFIED,
            'reasons': [LEGACY_HISTORY_UNVERIFIED],
            'engine': None,
            'producedBy': log_row.get('producedBy') if isinstance(log_row.get('producedBy'), str) else None,
            'ts': log_row.get('ts') if isinstance(log_row.get('ts'), str) else None,
            'origin': 'v1_log_unproved',
        },
    }


def _v1_import_one(root: Path, wiki: Path, target: str, log_ts: datetime, log_row: dict,
                   claimed: list, queued: list, manifest: dict) -> dict | None:
    from memvane.wiki.verify.review_queue import _card_at, _machine_generated
    card = _card_at(root, wiki, target)
    if card is None:
        return None
    data, text = card
    if _has_open_v1_queue(queued, target, log_ts, text):
        return None
    owned = _machine_generated(text)
    if owned is None:
        return None
    revisions, source_hash = owned
    sha = hashlib.sha256(data).hexdigest()
    rev_digest = revisions_digest(revisions)
    proof = revision_proof_digest(sha, revisions)
    if proof is None:
        return None
    if _v1_log_has_full_proof(log_row, sha, rev_digest):
        return _v1_verdict_row(target, sha, revisions, proof, log_row)
    # Without explicit cardSha256 + jobKind + sourceRevisionsDigest, never attribute a 1.x
    # verdict as confirmed (the live card may carry unverified manual edits or the log may
    # belong to a replacement). Preserve paid-possible history as legacy_history_unverified.
    plausible = (_v1_claimed_plausible(claimed, target, text, sha, log_ts)
                 or _v1_manifest_plausible(manifest.get(target), source_hash, log_ts))
    return _v1_unproved_verdict_row(target, sha, revisions, proof, log_row) if plausible else None


def v1_verdicts(root: Path, config: dict):
    """Cutover callback (``pipeline.migrate_from_v1(verdicts=...)``) for 1.x verify logs.

    Links a 1.x ``verify-log.jsonl`` terminal entry as a confirmed verdict ONLY when the
    log carries explicit original role (``jobKind == 'review'``), exact full card image SHA
    (``cardSha256``), and canonical ``sourceRevisionsDigest`` with no open unclaimed queue
    row for the live card. When a 1.x terminal log plausibly spent a call for the card's
    revision but lacks full SHA/role/revision proof, preserves ``legacy_history_unverified``
    so ambiguous legacy bytes are neither falsely marked with a verdict nor re-billed.
    """
    from memvane.wiki.verify.review_queue import _wiki_dir
    root = Path(root)
    wiki = _wiki_dir(root, config)

    def convert(ctx: dict) -> list[dict]:
        logs = _latest_v1_logs(ctx.get('logs') or [])
        if not logs:
            return []
        claimed, queued = ctx.get('claimed') or [], ctx.get('queued') or []
        manifest = _latest_manifest_by_target(ctx.get('manifest') or [])
        imported = []
        for target, (log_ts, log_row) in sorted(logs.items()):
            item = _v1_import_one(root, wiki, target, log_ts, log_row, claimed, queued, manifest)
            if item is not None:
                imported.append(item)
        return imported

    return convert


# -- read-only revision-bound outcome lookup ---------------------------------------------------


def _empty_outcome_index() -> dict:
    return {
        'jobs': {}, 'verdicts': {}, 'logs': {}, 'auditLogs': {},
        'cardImages': {}, 'generations': {}, 'reloadMarked': False, 'protectedVerdicts': {}, 'rechecks': {},
    }


def _ledger_rows(store, target_paths):
    """``(verdicts, cardImages, jobs, verify_log rows, generations)``, all or only ``target_paths``'."""
    if target_paths is None:
        return (store.suppression_rows(VERIFY_VERDICT_KIND), store.suppression_rows(CARD_IMAGE_KIND),
                store.verify_job_records(), store.query_audit('verify_log'), store.generation_records())
    return (store.suppression_rows(VERIFY_VERDICT_KIND, target_paths),
            store.suppression_rows(CARD_IMAGE_KIND, target_paths),
            store.verify_job_records(target_paths), store.query_audit_for_targets('verify_log', target_paths),
            store.generation_records(target_paths))


def _index_from_ledger(project_root, target_paths) -> dict:
    from memvane.wiki.pipeline import api as pipeline
    jobs_by_target: dict[str, list[dict]] = {}
    logs_by_target: dict[str, list[dict]] = {}
    audit_logs_by_target: dict[str, list[dict]] = {}
    gens_by_target: dict[str, list[dict]] = {}
    with pipeline.open_pipeline(project_root, readonly=True) as store:
        reload_marked = store.meta_get(REVIEW_RELOAD_MARKER) is not None
        verdicts, card_images, job_records, log_rows, generations = _ledger_rows(store, target_paths)
        for target, lineage in store.read_image_lineages(card_images).items():
            card_images[target]['lineage'] = lineage
        protected = store.protected_review_records(target_paths)
        rechecks = store.suppression_rows(VERIFY_RECHECK_KIND, target_paths)
    for rec in job_records:
        jobs_by_target.setdefault(rec['targetPath'], []).append(rec)
    for row in log_rows:
        payload = row.get('payload')
        if isinstance(payload, dict) and isinstance(payload.get('targetPath'), str):
            target = payload['targetPath']
            logs_by_target.setdefault(target, []).append(payload)
            audit_logs_by_target.setdefault(target, []).append(row)
    for gen in generations:
        target = gen.get('targetPath')
        if isinstance(target, str) and target:
            gens_by_target.setdefault(target, []).append(gen)
    return {
        'jobs': jobs_by_target, 'verdicts': verdicts, 'logs': logs_by_target,
        'auditLogs': audit_logs_by_target, 'cardImages': card_images,
        'generations': gens_by_target, 'reloadMarked': reload_marked, 'protectedVerdicts': protected,
        'rechecks': rechecks,
    }


def verify_outcome_index(project_root, target_paths=None) -> dict:
    """Read-only index of verify jobs, proof-bound verdicts and logs; creates nothing.

    ``target_paths`` (project-relative card paths) reads only those cards' rows.
    Every entry is keyed by its own target and ``match_verify_outcome`` reads only
    the entries of the card it matches, so a card's outcome is the same whether
    the index holds every target or only that card's; each target's rows keep
    their creation order. The targeted SQL uses SQLite's JSON functions; when it
    fails, the whole index (which does not use them) is read instead. A read that
    failed returns the empty index with ``readFailed: True``; an absent ledger
    returns it without.
    """
    from memvane.wiki.pipeline import api as pipeline
    if target_paths is not None:
        target_paths = sorted({path for path in target_paths if isinstance(path, str) and path})
    try:
        if not pipeline.pipeline_db_path(project_root).exists() or target_paths == []:
            return _empty_outcome_index()
        if target_paths is not None:
            try:
                return _index_from_ledger(project_root, target_paths)
            except sqlite3.Error:
                pass
        return _index_from_ledger(project_root, None)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return {**_empty_outcome_index(), 'readFailed': True}


def _job_matches_revision(job_payload: dict, card_sha256: str, rev_digest: str | None) -> bool:
    kind = job_payload.get('kind', 'review')
    expected = job_payload.get('expectedTargetHash')
    if kind == 'replace':
        return expected == card_sha256
    if expected is not None and expected != card_sha256:
        return False
    job_rev = revisions_digest(job_payload.get('sourceRevisions'))
    if rev_digest is not None and job_rev is not None:
        return job_rev == rev_digest
    return expected == card_sha256 or job_rev is None


def _open_job_for(jobs: list[dict], card_sha256: str, rev_digest: str | None) -> dict | None:
    for rec in reversed(jobs):
        if rec['state'] in _OPEN_STATES and _job_matches_revision(rec['payload'], card_sha256, rev_digest):
            return rec
    return None


def _job_paid_verdict(job_payload: dict) -> dict | None:
    recorded = job_payload.get('_verdict')
    if isinstance(recorded, dict) and recorded.get('verdict') in _TERMINAL_VERDICTS:
        return recorded
    return None


def _is_settled_review_record(rec: dict) -> bool:
    state, reason, payload = rec['state'], rec['reason'], rec['payload']
    if state == 'done':
        return reason in TERMINAL_VERIFY_REASONS or (
            reason == 'stale_revision' and _job_paid_verdict(payload) is not None
        )
    return state == 'dropped' and reason == REQUEUE_EXHAUSTED_REASON


def _terminal_job_for(jobs: list[dict], card_sha256: str, rev_digest: str | None) -> dict | None:
    for rec in reversed(jobs):
        if not _is_settled_review_record(rec):
            continue
        payload = rec['payload']
        if payload.get('kind', 'review') != 'review':
            continue
        if _job_matches_revision(payload, card_sha256, rev_digest):
            return rec
    return None


def _has_unpaid_done_job(jobs: list[dict], card_sha256: str, rev_digest: str | None) -> bool:
    for rec in reversed(jobs):
        if _is_settled_review_record(rec) or rec['state'] not in ('done', 'dropped'):
            continue
        payload = rec['payload']
        if payload.get('kind', 'review') == 'review' and _job_matches_revision(payload, card_sha256, rev_digest):
            return True
    return False


def _legacy_log_agrees(row: dict, recorded: dict | None) -> bool:
    if row.get('cardSha256') is not None or row.get('jobKind') == 'replace' or row.get('verdict') is None:
        return False
    if recorded is None:
        return True
    if row.get('verdict') != recorded.get('verdict'):
        return False
    rec_engine = recorded.get('engine')
    return not rec_engine or row.get('engine') in (None, rec_engine)


def _matching_log(logs: list[dict], card_sha256: str, rev_digest: str | None, *, fallback_job: dict | None) -> dict:
    for row in reversed(logs):
        if row.get('jobKind') == 'replace':
            continue
        if row.get('cardSha256') == card_sha256:
            row_rev = row.get('sourceRevisionsDigest')
            if rev_digest is None or row_rev == rev_digest:
                return row
    if fallback_job is not None:
        recorded = _job_paid_verdict(fallback_job['payload'])
        # Legacy log rows before cardSha256: accept only when consistent with the matching job's _verdict.
        for row in reversed(logs):
            if _legacy_log_agrees(row, recorded):
                return row
    return {}


def _outcome_from_verdict(verdict_row: dict, open_job: dict | None, terminal_job: dict | None) -> dict:
    job = open_job or terminal_job
    verdict = verdict_row.get('verdict')
    result = verdict_row.get('result')
    if result == LEGACY_HISTORY_UNVERIFIED and verdict is None:
        return {
            'verdict': None, 'result': LEGACY_HISTORY_UNVERIFIED,
            'reasons': list(verdict_row.get('reasons') or (LEGACY_HISTORY_UNVERIFIED,)),
            'engine': None, 'ts': None,
            'jobState': open_job['state'] if open_job else None,
            'jobReason': open_job['reason'] if open_job else LEGACY_HISTORY_UNVERIFIED,
        }
    halted = result == REQUEUE_EXHAUSTED_REASON and verdict is None
    pending_pub = verdict == 'pass' and verdict_row.get('pendingPublish') is True
    effective_result = PUBLISH_HELD_RESULT if pending_pub else result
    default_state = 'dropped' if halted else 'done'
    default_reason = (REQUEUE_EXHAUSTED_REASON if halted
                      else (verdict_row.get('publishHeld') or 'stale_revision') if pending_pub else result)
    return {
        'verdict': verdict,
        'result': effective_result,
        'reasons': list(verdict_row.get('reasons') or ()),
        'engine': verdict_row.get('engine'),
        'ts': verdict_row.get('ts'),
        'jobState': job['state'] if job else default_state,
        'jobReason': job['reason'] if job else default_reason,
        **inconclusive_fields(verdict, verdict_row),
    }


def _outcome_from_recovered_audit(row: dict) -> dict:
    reasons = row.get('reasons')
    result = row.get('result')
    return {
        'verdict': row.get('verdict') if isinstance(row.get('verdict'), str) else None,
        'result': result if isinstance(result, str) else None,
        'reasons': [str(r) for r in reasons] if isinstance(reasons, list) else [],
        'engine': row.get('engine') if isinstance(row.get('engine'), str) else None,
        'ts': row.get('ts') if isinstance(row.get('ts'), str) else None,
        'jobState': 'done',
        'jobReason': result if isinstance(result, str) else None,
        **inconclusive_fields(row.get('verdict'), row),
    }


def _recorded_result(job: dict, verdict: str, log: dict) -> str | None:
    if job['state'] == 'done' and job['reason'] == 'verified':
        return 'verified'
    if job['state'] == 'done' and job['reason'] == 'discarded':
        return 'discarded'
    if job['state'] == 'done' and job['reason'] == 'stale_revision' and verdict == 'pass':
        return PUBLISH_HELD_RESULT
    if verdict == 'inconclusive':
        return 'inconclusive'
    if verdict == 'fail':
        return 'kept'
    return log.get('result') or ('verified' if verdict == 'pass' else 'kept')


def _outcome_from_job(job: dict, log: dict) -> dict:
    recorded = _job_paid_verdict(job['payload'])
    if recorded is not None:
        verdict = recorded['verdict']
        rec_reasons = recorded.get('reasons')
        reasons = rec_reasons if isinstance(rec_reasons, list) else log.get('reasons')
        return {
            'verdict': verdict,
            'result': _recorded_result(job, verdict, log),
            'reasons': list(reasons) if isinstance(reasons, list) else [],
            'engine': recorded.get('engine') or log.get('engine') or job['payload'].get('engine'),
            'ts': log.get('ts') or recorded.get('ts'),
            'jobState': job['state'],
            'jobReason': job['reason'],
            **inconclusive_fields(verdict, recorded),
        }
    reasons = log.get('reasons')
    if not reasons and job['state'] == 'dropped' and job['reason'] == REQUEUE_EXHAUSTED_REASON:
        reasons = [REQUEUE_EXHAUSTED_REASON]
    return {
        'verdict': log.get('verdict'),
        'result': log.get('result') or (REQUEUE_EXHAUSTED_REASON if job['reason'] == REQUEUE_EXHAUSTED_REASON else None),
        'reasons': list(reasons) if isinstance(reasons, list) else [],
        'engine': log.get('engine') or job['payload'].get('engine'),
        'ts': log.get('ts'),
        'jobState': job['state'],
        'jobReason': job['reason'],
        **inconclusive_fields(log.get('verdict'), log),
    }


def match_verify_outcome(index: dict, target_path: str, card_sha256: str, revisions, *,
                         source_hash: str | None = None) -> dict | None:
    """Revision-bound verify outcome for one card, or None when no matching record exists."""
    from memvane.wiki.pipeline import api as pipeline
    jobs = index.get('jobs', {}).get(target_path, ())
    logs = index.get('logs', {}).get(target_path, ())
    rev_digest = revisions_digest(revisions)
    proof = revision_proof_digest(card_sha256, revisions)
    generations = index.get('generations', {}).get(target_path, ())
    card_image = index.get('cardImages', {}).get(target_path)
    latest = _outcome_generation(card_image, card_sha256, rev_digest, generations)
    if latest.get('review'):
        return _outcome_from_recovered_audit(latest['review'])
    origin = latest.get('originKey')
    ambiguous = latest.get('ambiguous') is True
    jobs = [rec for rec in jobs if ambiguous or rec['payload'].get('_publishOrigin') in (None, origin)]
    open_job = _open_job_for(jobs, card_sha256, rev_digest)
    terminal_job = _terminal_job_for(jobs, card_sha256, rev_digest)
    sup = index.get('verdicts', {}).get(target_path)
    payload = sup.get('payload') if isinstance(sup, dict) else None
    if (not sup or sup.get('bodyHash') != proof
            or (not ambiguous and isinstance(payload, dict) and payload.get('publishOrigin') not in (None, origin))):
        sup = None
        if (proof and origin and card_image and card_image.get('bodyHash') == card_sha256
                and latest.get('cardSha256') == card_sha256 and latest.get('sourceRevisionsDigest') == rev_digest):
            sup = index.get('protectedVerdicts', {}).get(verify_proof_key(target_path, origin, proof))
    if proof is not None and isinstance(sup, dict) and sup.get('bodyHash') == proof:
        payload = sup.get('payload') if isinstance(sup.get('payload'), dict) else {}
        out = _outcome_from_verdict(payload, open_job, terminal_job)
        recheck = index.get('rechecks', {}).get(target_path) or {}
        recheck_payload = recheck.get('payload') or {}
        if recheck.get('bodyHash') == proof and recheck_payload.get('origin') == origin:
            out.update(autoReverifyState=recheck_payload.get('state'), autoReverifyReason=recheck_payload.get('reason'))
        return out
    if open_job is not None:
        return _outcome_from_job(open_job, _matching_log(logs, card_sha256, rev_digest, fallback_job=None))
    if terminal_job is not None:
        return _outcome_from_job(terminal_job, _matching_log(logs, card_sha256, rev_digest, fallback_job=terminal_job))
    audit_logs = index.get('auditLogs', {}).get(target_path, ())
    kind, recovered = pipeline.classify_review_history(
        audit_logs, card_sha256, rev_digest, source_hash, card_image, generations,
        bool(index.get('reloadMarked')), unpaid_done=_has_unpaid_done_job(jobs, card_sha256, rev_digest))
    if kind == 'recovered' and recovered is not None:
        return _outcome_from_recovered_audit(recovered)
    if kind in ('legacy_unverified', 'current_history_missing'):
        reason = LEGACY_HISTORY_UNVERIFIED if kind == 'legacy_unverified' else kind
        return {
            'verdict': None, 'result': reason,
            'reasons': [reason], 'engine': None, 'ts': None,
            'jobState': None, 'jobReason': reason,
        }
    return None


def _outcome_generation(card_image, sha, digest, generations):
    lineage = (card_image or {}).get('lineage')
    if lineage and card_image.get('bodyHash') == sha and lineage.get('sourceRevisionsDigest') in (None, digest):
        return lineage
    return next((gen for gen in reversed(generations) if gen.get('originKey')), {})


_REGENERATE = frozenset(('quote_evidence_missing', 'quote_path_unknown', 'quote_range_invalid',
                         'quote_not_unique', 'quote_text_mismatch'))


def _last_raw(store, target, origin, sha, revisions, verdict):
    for row in reversed(store.verify_job_records([target])):
        job = row['payload']
        raw = job.get('_verdict')
        job_origin = job.get('_publishOrigin')
        # A released SQLite review of an imported manifest has exact image
        # and source proof, but the release did not bind that manifest's origin.
        origin_matches = job_origin == origin or (job_origin is None and origin.startswith('v1-manifest:'))
        if (job.get('kind', 'review') != 'review' or not isinstance(raw, dict)
                or not origin_matches
                or job.get('expectedTargetHash') != sha
                or revisions_digest(job.get('sourceRevisions')) != revisions):
            continue
        if (row['state'] != 'done' or row['reason'] != 'kept' or raw.get('verdict') != 'inconclusive'
                or not all(raw.get(field) == verdict.get(field) for field in ('engine', 'reasons'))):
            return None
        return raw
    return None


def _proposal(root, config, store, target, saved, skip):
    from memvane.wiki.verify.wiki_verify_worker import plan_verify_attempts, verify_cfg_of
    from memvane.wiki.verify import review_queue as rq
    from memvane.wiki.verify.manual_requeue import _compile_record, _first_source
    from memvane.wiki.verify.verification_stamp import _quote_reason, _snapshots

    wiki = rq._wiki_dir(root, config)
    visible = rq._card_at(root, wiki, target)
    owned = rq._machine_generated(visible[1]) if visible else None
    if owned is None or not yaml_scalars.card_sources_allowed(visible[1], skip, include_declared=True):
        return None, 'card_ineligible'
    revisions, source_hash = owned
    sha = hashlib.sha256(visible[0]).hexdigest()
    proof = revision_proof_digest(sha, revisions)
    revision = revisions_digest(revisions)
    verdict = saved['payload']
    generations = [row for row in store.generation_records([target]) if row.get('originKey')]
    generation = generations[-1] if generations else {}
    origin = generation.get('originKey', '')
    matches = (origin.startswith('publish:') and generation.get('cardSha256') == sha
               and generation.get('sourceRevisionsDigest') == revision)
    migrated = origin.startswith('v1-manifest:') and generation.get('sourceHash') == source_hash
    if (not (matches or migrated) or proof != saved['bodyHash']
            or verdict.get('publishOrigin') not in (None, origin)
            or verdict.get('verdict') != 'inconclusive'
            or generation.get('initialReviewJobId')):
        return None, 'unproved_history'
    # An already handled generation cannot join a later plan. The publisher
    # still checks this under its write transaction for concurrent changes.
    previous = store.get_suppression('verify_recheck', target)
    if previous is not None and previous['payload'].get('origin') == origin:
        return None, 'changed_or_already_handled'
    raw = _last_raw(store, target, origin, sha, revision, verdict)
    producing = verdict.get('producedBy') or generation.get('engine') or verdict.get('engine')
    if not rq._resolvable(config)(producing):
        return None, 'engine_unavailable'
    compile_cfg = config.get('compile') or {}
    attempts, _, _ = plan_verify_attempts(compile_cfg, verify_cfg_of(compile_cfg), producing,
                                          cli=rq._verify_cli())
    if not attempts:
        return None, 'engine_unavailable'
    try:
        inode = (root / target).lstat().st_ino
    except OSError:
        return None, 'card_ineligible'
    sources = [{'kind': 'file', 'path': item['path'], 'collection': item['collection']} for item in revisions]
    job = {'ts': _now_iso(), 'kind': 'review', 'targetPath': target, 'engine': producing,
           'trigger': 'retroactive_review', 'sources': sources, 'authoritativeSources': sources,
           'sourceRevisions': revisions, 'expectedTargetHash': sha, 'sourceHash': source_hash,
           '_publishOrigin': origin}
    anchor = {'origin': origin, 'generationId': generation['id'], 'cardSha256': sha,
              'sourceRevisionsDigest': revision, 'inode': inode, 'verifyEngine': attempts[0]['engine']}
    snapshots, reason = _snapshots(root, config, revisions)
    if reason is None:
        reason = _quote_reason(raw.get('claims') if raw else None, snapshots)
    proposal = {'anchor': anchor, 'job': job, 'proof': proof, 'verdict': verdict,
                'verdictNs': saved['updatedNs'], 'reason': reason}
    if reason in _REGENERATE:
        resolved, revision_row, _ = _first_source(root, config, revisions)
        if resolved is not None:
            proposal['source'], _ = _compile_record(root, config, resolved, revision_row, producing)
    return proposal, reason


def verify_transition_counts(project_root):
    """Read counts from the retained verify audit, separating rollout and ordinary review."""
    from memvane.wiki.pipeline.api import open_pipeline
    from memvane.wiki.pipeline.types import VERIFY_TRANSITION_AUDIT

    counts = {'automatic': {}, 'retroactive': {}}
    try:
        with open_pipeline(project_root, readonly=True) as store:
            for row in store.query_audit('verify_log'):
                event = row['payload']
                if event.get('event') != VERIFY_TRANSITION_AUDIT:
                    continue
                transition = event['transition']
                scope = counts['retroactive' if transition.get('planId') else 'automatic']
                key = f"{transition['from']}→{transition['to']}"
                scope[key] = scope.get(key, 0) + 1
    except FileNotFoundError:
        return {'status': 'absent', **counts}
    return {'status': 'ok', **counts}
