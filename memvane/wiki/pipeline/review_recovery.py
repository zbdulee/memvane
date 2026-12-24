"""One correction for a generated image whose ordinary review cannot resume."""
from __future__ import annotations

import json
import time

from memvane.kernel.paths import now_iso
from memvane.wiki.pipeline.types import (PAID_ATTEMPT_KIND, TERMINAL_VERIFY_REASONS, VERIFY_PROOF_KIND,
                                         VERIFY_VERDICT_KIND, verify_proof_key)


RECOVERY = 'review_recovery'
INTERRUPTED = 'review_recovery_interrupted'
RESUMED = '_environmentResume'
# Why a closed review got no correction, strongest remaining evidence first.
UNPROVED = 'review_unreturned_entry_unproved'
TRANSPORT_EXHAUSTED = 'review_transport_exhausted'
NO_UNRETURNED_ENTRY = 'review_no_unreturned_entry'
EVIDENCE_MISSING = 'review_evidence_missing'
_CAUSES = (UNPROVED, TRANSPORT_EXHAUSTED, NO_UNRETURNED_ENTRY)
_PROVED = 'proved'
_SPECIAL_REVIEWS = ('_autoReverify', '_retroReview', '_regenerationReview', '_reviewRecovery')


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


def _recovery_used(cur, key):
    return cur.execute('SELECT 1 FROM suppressions WHERE kind=? AND key=?', (RECOVERY, key)).fetchone() is not None


def _closed_unreturned_job(cur, review, generation):
    rows = cur.execute("SELECT job_id,payload_json FROM verify_jobs WHERE target_path=? "
                       "AND state IN ('done','dropped') AND claim_token IS NULL AND claim_pid IS NULL "
                       'ORDER BY created_ns DESC,job_id DESC', (review['targetPath'],)).fetchall()
    found = set()
    for row in rows:
        job = json.loads(row['payload_json'])
        if not _same_ordinary_review(job, review, generation['originKey'], generation.get('ambiguous')):
            continue
        evidence = _unreturned_job_evidence(cur, row['job_id'])
        if evidence == _PROVED:
            return row['job_id'], None
        found.add(evidence)
    return None, next((cause for cause in _CAUSES if cause in found), EVIDENCE_MISSING)


def _same_life(recorded, origin, ambiguous):
    """A converted card without its publication cannot tell lives apart, so every recorded origin is its own."""
    return bool(ambiguous) or recorded in (None, origin)


def _is_ordinary(job):
    return job.get('kind', 'review') == 'review' and not any(job.get(key) for key in _SPECIAL_REVIEWS)


def _same_ordinary_review(job, review, origin, ambiguous):
    from memvane.wiki.pipeline.review_reload import proof_digest_of
    return (_is_ordinary(job) and not job.get('_verdict')
            and _same_life(job.get('_publishOrigin'), origin, ambiguous)
            and proof_digest_of(job.get('expectedTargetHash'), job.get('sourceRevisions')) == review['proofDigest'])


def _paid_receipts(cur, job_id):
    # The exact revision belongs to the job. Its entries share that
    # immutable job ID across engine, input budget and claim changes.
    prefix = f'verify:{job_id}:'
    rows = cur.execute('SELECT payload_json FROM suppressions WHERE kind=? AND key>=? AND key<?',
                       (PAID_ATTEMPT_KIND, prefix, prefix + '\uffff')).fetchall()
    return [json.loads(row['payload_json']) for row in rows]


def _receipt_evidence(receipt):
    if _unreturned_entries(receipt) > 0:
        return _PROVED
    # A released receipt can include an older lost entry alongside a returned result.
    if 'unreturnedEntries' not in receipt and receipt.get('potentiallyPaid') and receipt.get('segmentEntries', 0) > 1:
        return UNPROVED
    if receipt.get('terminal') and receipt.get('transport') and receipt['transport'].get('due') is None:
        return TRANSPORT_EXHAUSTED
    return NO_UNRETURNED_ENTRY


def _unreturned_job_evidence(cur, job_id):
    found = {_receipt_evidence(receipt) for receipt in _paid_receipts(cur, job_id)}
    return next((cause for cause in (_PROVED, *_CAUSES) if cause in found), NO_UNRETURNED_ENTRY)


def _entered(cur, job_id):
    """The slot is written before the provider call, so a job without one never paid."""
    return any(receipt.get('segmentEntries') or receipt.get('reservation') or receipt.get('terminal')
               or receipt.get('transport') or receipt.get('potentiallyPaid')
               for receipt in _paid_receipts(cur, job_id))


def _review_life(cur, job):
    """``(proof, origin, ambiguous)`` of the card life one review job belongs to."""
    from memvane.wiki.pipeline.review_reload import (
        _target_ledger_evidence, current_publish_generation, proof_digest_of, revisions_digest_of,
    )
    sha, revisions = job.get('expectedTargetHash'), job.get('sourceRevisions')
    image, generations, _ = _target_ledger_evidence(cur, job['targetPath'], include_audit=False)
    current = current_publish_generation(sha, revisions_digest_of(revisions), image, generations) or {}
    ambiguous, origin = current.get('ambiguous'), current.get('originKey')
    # The first review of a new life is stored while the ledger still shows the previous one.
    origin = origin if ambiguous else job.get('_publishOrigin') or origin
    return proof_digest_of(sha, revisions), origin, ambiguous


def consume_environment_wait(cur, job, now):
    """A new ordinary review spends the wait of its life and input, whichever path queued it."""
    from memvane.wiki.pipeline.review_reload import receipt, write_receipt

    if not _is_ordinary(job) or not job.get('targetPath'):
        return
    target = job['targetPath']
    proof, origin, ambiguous = _review_life(cur, job)
    if proof is None:
        return
    copies = json.dumps([target], ensure_ascii=False)[:-1] + ','
    rows = cur.execute('SELECT kind,key,payload_json FROM suppressions WHERE body_hash=? AND '
                       '((kind=? AND key=?) OR (kind=? AND key>=? AND key<?))',
                       (proof, VERIFY_VERDICT_KIND, target, VERIFY_PROOF_KIND, copies, copies + '\uffff')).fetchall()
    for row in rows:
        saved = json.loads(row['payload_json'])
        # A stored pass can carry the same environment; it is an answer, not a wait.
        if (saved.get('engineEnvironment') and saved.get('verdict') is None
                and _same_life(saved.get('publishOrigin'), origin, ambiguous)):
            cur.execute('DELETE FROM suppressions WHERE kind=? AND key=?', (row['kind'], row['key']))
    held, saved = receipt(cur, target)
    if held == proof and saved.get('state') == 'initial_unpaid' and _same_life(saved.get('origin'), origin, ambiguous):
        write_receipt(cur, target, proof, {**saved, 'state': 'initial_resumed'}, now)


def _resume_spent(cur, job):
    """The life and input used its correction, or a review that an environment change resumed, for a paid entry."""
    proof, origin, ambiguous = _review_life(cur, job)
    if _recovery_used(cur, recovery_key(job['targetPath'], {'originKey': origin}, proof)):
        return True
    rows = cur.execute('SELECT job_id,payload_json FROM verify_jobs WHERE target_path=?', (job['targetPath'],)).fetchall()
    peers = {row['job_id']: json.loads(row['payload_json']) for row in rows}
    peers = {job_id: peer for job_id, peer in peers.items()
             if _same_ordinary_review(peer, {'proofDigest': proof}, origin, ambiguous)}
    return any(peer.get(RESUMED) for peer in peers.values()) and any(_entered(cur, job_id) for job_id in peers)


def close_retry(cur, job, state, reason, retry):
    """Settle one unanswered close; a spent resume keeps no environment to wait for."""
    from memvane.wiki.pipeline.review_reload import verdict_row_from_job, write_review_suppression

    dropped = state == 'dropped' and reason == 'requeue_exhausted' and not (
        job.get('_autoReverify') or job.get('_retroReview'))
    if dropped and _is_ordinary(job) and retry.get('engineEnvironment') and _resume_spent(cur, job):
        retry = {key: value for key, value in retry.items() if key != 'engineEnvironment'}
    settled = verdict_row_from_job(job['targetPath'], state, reason, {**job, '_settlementRetry': retry}) if dropped else None
    if settled is not None:
        write_review_suppression(cur, job['targetPath'], *settled, time.time_ns())
    return retry


def wait_superseded(cur, row, proof):
    """A newer review of the same life and input already spent this closed job's wait."""
    recorded, target = json.loads(row['payload_json']).get('_publishOrigin'), row['target_path']
    newer = [json.loads(item['payload_json']) for item in cur.execute(
        'SELECT payload_json FROM verify_jobs WHERE target_path=? AND (created_ns>? OR (created_ns=? AND job_id>?))',
        (target, row['created_ns'], row['created_ns'], row['job_id'])).fetchall()]
    lives = [_review_life(cur, {**job, 'targetPath': target}) for job in newer if job.get('kind', 'review') == 'review']
    return any(spent == proof and _same_life(recorded, origin, ambiguous) for spent, origin, ambiguous in lives)


def recovery_admission(cur, review, generation, status):
    if not generation or not review.get('proofDigest'):
        return None
    key = recovery_key(review['targetPath'], generation, review['proofDigest'])
    if _recovery_used(cur, key):
        return 'used'
    if not review.get('engine'):
        return None
    if status == 'closed':
        old, cause = _closed_unreturned_job(cur, review, generation)
        return ('unreturned', key, old) if old else cause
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
    if status == 'unpaid_close' and repair != UNPROVED:
        return None
    if (status == 'halted' or repair == UNPROVED) and current and proof:
        if not payload.get('engine'):
            return 'engineUnknown', [], None
        settled = {'cardSha256': sha, 'sourceRevisionsDigest': revision, 'jobKind': 'review',
                   'publishOrigin': current['originKey']}
        # Rule 2: the reason and its audit row are the whole effect, so a failed write raises.
        write_review_suppression(cur, target, proof, {**settled, 'result': repair, 'reasons': [repair]}, now)
        cur.execute("INSERT INTO audit_events(kind,target_path,body_hash,payload_json,created_ns) "
                    "VALUES('verify_log',?,?,?,?)",
                    (target, proof, json.dumps({'ts': now_iso(), 'targetPath': target, **settled, 'result': 'skipped',
                                                'reason': repair}, ensure_ascii=False, sort_keys=True), now))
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

    if state == 'done' and reason not in TERMINAL_VERIFY_REASONS and not payload.get('_verdict'):
        if not _entered(cur, job_id):
            # The right was never spent, so the evidence may open it again.
            cur.execute("DELETE FROM suppressions WHERE kind=? AND key=? AND json_extract(payload_json,'$.jobId')=?",
                        (RECOVERY, payload['_reviewRecovery'], job_id))
            return
        state, reason = 'dropped', INTERRUPTED
    finish_recovery(cur, job_id, payload['_reviewRecovery'], reason, now)
    if reason == INTERRUPTED:
        verdict = verdict_row_from_job(target, state, reason, payload)
        if verdict:
            write_review_suppression(cur, target, *verdict, now)


def settle_superseded_recoveries(cur, now):
    """Release or close the corrections that this transaction marked superseded at ``now``."""
    rows = cur.execute("SELECT job_id,target_path,payload_json FROM verify_jobs WHERE state='done' "
                       "AND reason='superseded' AND updated_ns=? "
                       "AND json_extract(payload_json,'$._reviewRecovery') IS NOT NULL", (now,)).fetchall()
    for row in rows:
        # Rule 1: a superseded correction and its right close in the queue transaction.
        finish_recovery_review(cur, row['target_path'], row['job_id'], json.loads(row['payload_json']),
                               'done', 'superseded', now)


def held_recovery(cur, job_id, job, state, reason):
    """A correction waits for a verifier CLI only while its single entry is unspent."""
    if job.get('_reviewRecovery') and state == 'deferred' and _entered(cur, job_id):
        return 'dropped', INTERRUPTED
    return state, reason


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
                and _same_life(payload.get('_publishOrigin'), origin, ambiguous)):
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
