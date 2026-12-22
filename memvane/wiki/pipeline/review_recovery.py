"""One correction for a generated image whose ordinary review cannot resume."""
from __future__ import annotations

import json

from memvane.wiki.pipeline.types import PAID_ATTEMPT_KIND, verify_proof_key


RECOVERY = 'review_recovery'
INTERRUPTED = 'review_recovery_interrupted'


def _unreturned_entries(receipt):
    if 'unreturnedEntries' in receipt:
        return receipt['unreturnedEntries']
    # Released receipts store the net entries after refunds. A returned paid
    # outcome makes older entries ambiguous, but a live reservation proves one.
    if any(receipt.get(key) for key in ('potentiallyPaid', 'transport', 'quotaDuplicate')):
        return int(bool(receipt.get('reservation')))
    return receipt.get('segmentEntries', 0)


def record_review_entry(key, previous, progress, outcome):
    """Count outstanding entries while returned attempts and proved refunds clear their own slot."""
    if not key.startswith('verify:'):
        return
    existing = _unreturned_entries(previous)
    if outcome is None and progress.get('reservation'):
        progress['unreturnedEntries'] = existing + 1
    elif outcome is not None:
        progress['unreturnedEntries'] = max(0, existing - 1)


def recovery_key(target, generation, proof):
    return verify_proof_key(target, generation['originKey'], proof)


def _closed_unreturned_job(cur, review, generation):
    rows = cur.execute("SELECT job_id,payload_json FROM verify_jobs WHERE target_path=? "
                       "AND state IN ('done','dropped') AND claim_token IS NULL AND claim_pid IS NULL "
                       'ORDER BY created_ns DESC,job_id DESC', (review['targetPath'],))
    unproved = False
    for row in rows:
        job = json.loads(row['payload_json'])
        if not _same_ordinary_review(job, review, generation['originKey'], generation.get('ambiguous')):
            continue
        evidence = _unreturned_job_evidence(cur, row['job_id'])
        if evidence == 'proved':
            return row['job_id'], False
        unproved |= evidence == 'unproved'
    return None, unproved


def _same_ordinary_review(job, review, origin, ambiguous):
    from memvane.wiki.pipeline.review_reload import proof_digest_of
    return (job.get('kind', 'review') == 'review'
            and not any(job.get(k) for k in ('_autoReverify', '_retroReview', '_regenerationReview', '_reviewRecovery',
                                             '_verdict'))
            and (ambiguous or job.get('_publishOrigin') in (None, origin))
            and proof_digest_of(job.get('expectedTargetHash'), job.get('sourceRevisions')) == review['proofDigest'])


def _unreturned_job_evidence(cur, job_id):
    # The exact revision belongs to the closed job. Its entries share that
    # immutable job ID across engine, input budget and claim changes.
    prefix = f'verify:{job_id}:'
    rows = cur.execute('SELECT payload_json FROM suppressions WHERE kind=? AND key>=? AND key<?',
                       (PAID_ATTEMPT_KIND, prefix, prefix + '\uffff'))
    evidence = None
    for row in rows:
        receipt = json.loads(row['payload_json'])
        if _unreturned_entries(receipt) > 0:
            return 'proved'
        # A released receipt can include an older lost entry alongside a returned result.
        if 'unreturnedEntries' not in receipt and receipt.get('potentiallyPaid') and receipt.get('segmentEntries', 0) > 1:
            evidence = 'unproved'
    return evidence


def recovery_admission(cur, review, generation, status):
    if not generation or not review.get('proofDigest'):
        return None
    key = recovery_key(review['targetPath'], generation, review['proofDigest'])
    if cur.execute('SELECT 1 FROM suppressions WHERE kind=? AND key=?', (RECOVERY, key)).fetchone():
        return 'used'
    if not review.get('engine'):
        return None
    if status == 'closed':
        old, unproved = _closed_unreturned_job(cur, review, generation)
        if old:
            return 'unreturned', key, old
        if unproved:
            return 'unproved'
    if status == 'missing' and generation.get('ambiguous'):
        return 'missing', key, None
    return None


def _resolve_review_status(cur, payload, current, status, evidence, now):
    from memvane.wiki.pipeline.review_reload import _persist_recovered_verdict, recover_audit_verdict, write_review_suppression

    image, generations, logs = evidence
    target, sha, revision = (payload[key] for key in ('targetPath', 'expectedTargetHash', 'sourceRevisionsDigest'))
    proof = payload.get('proofDigest')
    valid = [row for row in logs if row['payload'].get('result') not in ('invalid_verdict', 'invalid_extractor_json')]
    verdict = recover_audit_verdict(valid, sha, revision, payload.get('sourceHash'), image, generations)
    if verdict is not None:
        _persist_recovered_verdict(cur, target, sha, revision, proof, verdict, now)
        return 'reviewed', [], None
    if status == 'environment_wait':
        return 'halted', generations, None
    repair = recovery_admission(cur, payload, current, 'closed')
    if isinstance(repair, tuple):
        return 'queue_recovery', [current], repair
    if status == 'unpaid_close' and repair != 'unproved':
        return None
    if (status == 'halted' or repair == 'unproved') and current and proof:
        if not payload.get('engine'):
            return 'engineUnknown', [], None
        reason = 'review_unreturned_entry_unproved' if repair == 'unproved' else 'review_no_unreturned_entry'
        # Rule 2: the suppression is the only settlement effect and write failures raise.
        write_review_suppression(cur, target, proof, {
            'cardSha256': sha, 'sourceRevisionsDigest': revision, 'jobKind': 'review', 'result': reason,
            'reasons': [reason], 'publishOrigin': current['originKey'],
        }, now)
    return 'reviewed', generations, None


def queue_recovery(store, cur, review, admission, generation, now):
    from memvane.wiki.pipeline.image_history import _write
    purpose, key, old = admission
    origin = generation['originKey']
    payload = {**review, '_publishOrigin': origin, '_reviewRecovery': key,
               'reloadReason': 'current_history_missing' if purpose == 'missing' else 'review_no_response'}
    job = store._insert_job(cur, 'verify', payload, now)
    _write(cur, RECOVERY, key, review['proofDigest'], {'jobId': job, 'previousJobId': old, 'purpose': purpose}, now)


def paid_review_allowed(cur, job_id, job):
    key = job.get('_reviewRecovery')
    if key:
        row = cur.execute('SELECT payload_json FROM suppressions WHERE kind=? AND key=?', (RECOVERY, key)).fetchone()
        if row is None:
            return False
        receipt = json.loads(row['payload_json'])
        return receipt.get('jobId') == job_id and 'result' not in receipt
    return not cur.execute("SELECT 1 FROM suppressions WHERE kind=? AND json_extract(payload_json,'$.previousJobId')=?",
                           (RECOVERY, job_id)).fetchone()


def finish_recovery(cur, job_id, recovery, reason, now):
    cur.execute("UPDATE suppressions SET payload_json=json_set(payload_json,'$.result',?),updated_ns=? "
                "WHERE kind=? AND key=? AND json_extract(payload_json,'$.jobId')=?",
                (reason, now, RECOVERY, recovery, job_id))


def finish_recovery_review(cur, target, job_id, payload, state, reason, now):
    from memvane.wiki.pipeline.review_reload import verdict_row_from_job, write_review_suppression

    finish_recovery(cur, job_id, payload['_reviewRecovery'], reason, now)
    if reason == INTERRUPTED:
        verdict = verdict_row_from_job(target, state, reason, payload)
        if verdict:
            write_review_suppression(cur, target, *verdict, now)


def _owns_paid_claim(cur, key, claim_token):
    if claim_token is None:
        return True
    role, job_id, _ = key.split(':', 2)
    table = {'compile': 'compile_jobs', 'verify': 'verify_jobs'}[role]
    row = cur.execute(f"SELECT payload_json FROM {table} WHERE job_id=? AND state='claimed' AND claim_token=?",
                      (job_id, claim_token)).fetchone()
    if role == 'verify' and row is not None:
        return paid_review_allowed(cur, job_id, json.loads(row['payload_json']))
    return row is not None


def _verify_jobs_status(cur, target: str, sha: str, revisions: list | None, *,
                        terminal_only: bool, origin=None, ambiguous=False) -> tuple[str | None, dict | None]:
    from memvane.wiki.pipeline.review_reload import (
        _canonical_revisions, _is_halted_retry_row, _is_terminal_verdict_row, _paid_verdict_of,
    )

    wanted = _canonical_revisions(revisions)
    status = None
    for row in cur.execute("SELECT state, reason, payload_json FROM verify_jobs WHERE target_path = ? "
                           "AND state IN ('done', 'dropped') ORDER BY created_ns DESC, job_id DESC", (target,)):
        try:
            payload = json.loads(row['payload_json'])
        except ValueError:
            continue
        if not (isinstance(payload, dict) and payload.get('kind', 'review') == 'review'
                and payload.get('expectedTargetHash') == sha
                and (ambiguous or payload.get('_publishOrigin') in (None, origin))):
            continue
        if wanted is not None:
            recorded_revs = _canonical_revisions(payload.get('sourceRevisions'))
            if recorded_revs is not None and recorded_revs != wanted:
                continue
        paid = _paid_verdict_of(payload)
        if row['reason'] == 'stale_revision' and paid is not None:
            return ('resume_pass' if paid['verdict'] == 'pass' else 'reviewed'), paid
        if not terminal_only or paid is not None or row['reason'] in ('verified', 'kept', 'discarded'):
            return 'reviewed', None
        if status is None:
            if _is_halted_retry_row(row['state'], row['reason']):
                status = 'halted'
            else:
                status = 'closed' if _is_terminal_verdict_row(row['state'], row['reason']) else 'unpaid_close'
    return status, None


def _open_review_blocks(cur, payload):
    rows = cur.execute("SELECT state,payload_json FROM verify_jobs WHERE target_path=? "
                       "AND state IN ('queued','claimed','deferred')", (payload['targetPath'],))
    for row in rows:
        if row['state'] == 'claimed':
            return True
        job = json.loads(row['payload_json'])
        if job.get('kind') == 'replace' or job.get('expectedTargetHash') in (None, payload['expectedTargetHash']):
            return True
    return False


def _unscoped_verdict_on_image(logs, card_image):
    from memvane.wiki.pipeline.review_reload import _has_verdict_log_since

    return bool(card_image and _has_verdict_log_since(
        [row for row in logs if row['payload'].get('cardSha256') is None], card_image['updatedNs']))
