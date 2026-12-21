"""One correction for a generated image whose ordinary review cannot resume."""
from __future__ import annotations

import hashlib
import json

from memvane.wiki.pipeline.types import PAID_ATTEMPT_KIND, REQUEUE_EXHAUSTED_REASON, verify_proof_key


RECOVERY = 'review_recovery'
INTERRUPTED = 'review_recovery_interrupted'


def _unreturned_tag_slots(receipt):
    slots, attempts = receipt.get('segmentEntries', 0), receipt.get('attempts')
    uncertain = ('transport', 'potentiallyPaid', 'quotaDuplicate')
    if type(slots) is not int or type(attempts) is not int or any(receipt.get(key) for key in uncertain):
        return 0
    # The tag removes a proved refund from slots and retains the entry in attempts.
    if receipt.get('notStarted'):
        return slots if attempts > slots else 0
    return slots if attempts == slots and not receipt.get('failure') else 0


def record_review_entry(key, previous, progress, outcome):
    """Count outstanding entries while returned attempts and proved refunds clear their own slot."""
    if not key.startswith('verify:'):
        return
    existing = previous.get('unreturnedEntries', _unreturned_tag_slots(previous))
    if outcome is None and progress.get('reservation'):
        progress['unreturnedEntries'] = existing + 1
    elif outcome is not None:
        progress['unreturnedEntries'] = max(0, existing - 1)


def recovery_key(target, generation, proof):
    return verify_proof_key(target, generation['originKey'], proof)


def _exhausted_job(cur, review, origin, ambiguous):
    rows = cur.execute("SELECT job_id,payload_json FROM verify_jobs WHERE target_path=? "
                       "AND state='dropped' AND reason=? AND claim_token IS NULL AND claim_pid IS NULL "
                       'ORDER BY created_ns DESC,job_id DESC', (review['targetPath'], REQUEUE_EXHAUSTED_REASON))
    for row in rows:
        job = json.loads(row['payload_json'])
        if not _same_ordinary_review(job, review, origin, ambiguous):
            continue
        if _exhausted_unreturned(cur, row['job_id'], review):
            return row['job_id']
    return None


def _same_ordinary_review(job, review, origin, ambiguous):
    from memvane.wiki.pipeline.review_reload import proof_digest_of
    return (job.get('kind', 'review') == 'review'
            and not any(job.get(k) for k in ('_autoReverify', '_retroReview', '_regenerationReview', '_reviewRecovery',
                                             '_verdict', '_settlementRetry'))
            and (ambiguous or job.get('_publishOrigin') in (None, origin))
            and proof_digest_of(job.get('expectedTargetHash'), job.get('sourceRevisions')) == review['proofDigest'])


def _exhausted_unreturned(cur, job_id, review):
    prefix = f'verify:{job_id}:'
    rows = cur.execute('SELECT key,body_hash,payload_json FROM suppressions WHERE kind=? AND key>=? AND key<?',
                       (PAID_ATTEMPT_KIND, prefix, prefix + '\uffff')).fetchall()
    unreturned = False
    for row in rows:
        receipt = json.loads(row['payload_json'])
        data = [review['expectedTargetHash'], review['sourceRevisionsDigest'], row['key'][len(prefix):],
                review['_verifyMaxSourceChars']]
        if row['body_hash'] != hashlib.sha256(json.dumps(data).encode()).hexdigest():
            return False
        slots = receipt.get('segmentEntries')
        outstanding = receipt.get('unreturnedEntries', _unreturned_tag_slots(receipt))
        if slots == outstanding == 0 and receipt.get('notStarted') and not (
                receipt.get('reservation') or receipt.get('potentiallyPaid') or receipt.get('transport')):
            continue
        # The caller proves the original claim is closed. A dead claim can
        # exhaust the job before the paid reservation itself is marked terminal.
        pending = receipt.get('reservation') and not receipt.get('terminal')
        spent = receipt.get('terminal') is True and not receipt.get('reservation') and outstanding == 2
        if unreturned or not (slots == outstanding and outstanding in (1, 2) and (pending or spent)):
            return False
        unreturned = True
    return unreturned


def recovery_admission(cur, review, generation, status):
    if not generation or not review.get('engine') or not review.get('proofDigest'):
        return None
    key = recovery_key(review['targetPath'], generation, review['proofDigest'])
    if cur.execute('SELECT 1 FROM suppressions WHERE kind=? AND key=?', (RECOVERY, key)).fetchone():
        return 'halted'
    if status == 'halted' and type(review.get('_verifyMaxSourceChars')) is int:
        old = _exhausted_job(cur, review, generation['originKey'], generation.get('ambiguous'))
        return ('unreturned', key, old) if old else None
    if status == 'missing' and generation.get('ambiguous'):
        return 'missing', key, None
    return None


def queue_recovery(store, cur, review, admission, generation, now):
    from memvane.wiki.pipeline.image_history import _write
    purpose, key, old = admission
    origin = generation['originKey']
    payload = {**review, '_publishOrigin': origin, '_reviewRecovery': key,
               'reloadReason': 'current_history_missing' if purpose == 'missing' else 'review_no_response'}
    payload.pop('_verifyMaxSourceChars', None)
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
        if not terminal_only or _is_terminal_verdict_row(row['state'], row['reason']):
            return 'reviewed', None
        paid = _paid_verdict_of(payload)
        if row['state'] == 'done' and row['reason'] == 'stale_revision' and paid is not None:
            return ('resume_pass' if paid['verdict'] == 'pass' else 'reviewed'), paid
        if _is_halted_retry_row(row['state'], row['reason']):
            status = 'halted'
        elif row['state'] in ('done', 'dropped') and status is None:
            status = 'unpaid_close'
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
