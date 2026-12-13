"""Generation-bound receipts and atomic verify continuations."""
from __future__ import annotations

import json
import sqlite3

from memvane.wiki.pipeline.review_reload import (
    _target_ledger_evidence, current_publish_generation, revisions_digest_of,
)
from memvane.wiki.pipeline.types import VERIFY_RECHECK_KIND, VERIFY_RETRO_PLAN_KEY, VERIFY_TRANSITION_AUDIT

PLAN_EVENT = 'wiki.verify.retroactive.plan'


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


def _first_review_anchor(cur, target, job_id, job, verdict):
    card_sha = verdict.get('cardSha256')
    revision = revisions_digest_of(job.get('sourceRevisions'))
    image, generations, _ = _target_ledger_evidence(cur, target, include_audit=False)
    generation = current_publish_generation(card_sha, revision, image, generations)
    if (not generation or generation.get('initialReviewJobId') != job_id
            or job.get('_publishOrigin') != generation['originKey']
            or verdict.get('sourceRevisionsDigest') != revision):
        return None
    inode = image['payload'].get('inode')
    if type(inode) is not int or (job.get('_verdict') and inode != job['_verdict'].get('verifyInode')):
        return None
    return {'origin': generation['originKey'], 'generationId': generation['id'],
            'j1': job_id, 'inode': inode, 'cardSha256': card_sha,
            'sourceRevisionsDigest': revision}


def record_unpaid_first(cur, target, job_id, job, retry, now):
    from memvane.wiki.pipeline.review_reload import proof_digest_of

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


def reserve_followup(cur, insert_job, target, job_id, job, proof, verdict, now):
    """Write a J2 row only from the first paid review of the exact generation."""
    raw = job.get('_verdict')
    plan = job.get('_retroReview')
    if (job.get('kind') != 'review' or job.get('_autoReverify') or not isinstance(raw, dict)
            or raw.get('verdict') not in (('inconclusive', 'fail') if plan else ('inconclusive',))):
        return
    prior_proof, prior = receipt(cur, target)
    if plan:
        if prior_proof != proof or prior.get('j1') != job_id or prior.get('planId') != plan['planId']:
            return
        anchor = prior
    else:
        anchor = _first_review_anchor(cur, target, job_id, job, verdict)
        if not anchor or (prior.get('origin') == anchor['origin'] and prior.get('state') != 'initial_resumed'):
            return
    competing = cur.execute(
        "SELECT 1 FROM verify_jobs AS other JOIN verify_jobs AS first ON first.job_id=? "
        "WHERE other.target_path=? AND other.job_id!=first.job_id AND "
        "(other.rowid>first.rowid OR other.state IN ('queued','claimed','deferred') OR "
        "(?=0 AND json_extract(other.payload_json, '$._publishOrigin')=? "
        "AND json_extract(other.payload_json, '$._verdict.verdict') IS NOT NULL)) LIMIT 1",
        (job_id, target, bool(plan), anchor['origin']),
    ).fetchone()
    verify_input = raw.get('verifyInput')
    if competing or not isinstance(verify_input, dict):
        reason = 'competing_review' if competing else 'model_identity_unavailable'
        write_receipt(cur, target, proof, {**anchor, 'state': 'stopped', 'reason': reason}, now)
        return
    payload = {k: v for k, v in job.items() if k not in ('_verdict', '_settlementRetry', '_retroReview')}
    payload.update(expectedTargetHash=anchor['cardSha256'], _autoReverify={**anchor, 'input': verify_input})
    followup = insert_job(cur, 'verify', payload, now)
    first = {'verdict': raw['verdict'], 'inconclusiveReasonClass': raw.get('inconclusiveReasonClass')}
    write_receipt(cur, target, proof, {**anchor, 'j2': followup, 'state': 'queued', 'first': first}, now)


def settle_followup(cur, target, job_id, job, state, reason, now):
    """Update the receipt and emit exactly one transition in the queue settlement transaction."""
    anchor = job.get('_autoReverify') or job.get('_retroReview')
    if not isinstance(anchor, dict):
        return
    proof, prior = receipt(cur, target)
    stage = 'j2' if job.get('_autoReverify') else 'j1'
    if (prior.get(stage) != job_id or prior.get('origin') != anchor.get('origin')
            or prior.get('state') in ('settled', 'stopped')):
        return
    if state in ('queued', 'claimed'):
        return
    if state == 'deferred':
        failed = list(prior.get('failedEnvironments', ()))
        environment = (job.get('_settlementRetry') or {}).get('engineEnvironment')
        if environment and environment not in failed:
            failed.append(environment)
        write_receipt(cur, target, proof, {**prior, 'state': 'deferred', 'reason': reason,
                                          'failedEnvironments': failed}, now)
        return
    raw = job.get('_verdict') or {}
    if stage == 'j1':
        if prior.get('j2'):
            return
        write_receipt(cur, target, proof, {**prior, 'state': 'settled' if reason == 'verified' else 'stopped',
                                          'reason': reason}, now)
    elif reason in ('verified', 'discarded', 'kept') and raw.get('verdict') in ('pass', 'fail', 'inconclusive'):
        destination = reason if reason != 'kept' else (
            'inconclusive' if raw['verdict'] == 'inconclusive' else 'kept(fail)')
        transition = {'firstJobId': prior['j1'], 'secondJobId': job_id,
                      'publishOrigin': prior['origin'], 'first': prior['first'], 'planId': prior.get('planId'),
                      'from': prior['first']['verdict'], 'to': destination, 'outcome': reason,
                      'second': {'verdict': raw['verdict'],
                                 'inconclusiveReasonClass': raw.get('inconclusiveReasonClass')}}
        event = {'event': VERIFY_TRANSITION_AUDIT, 'transition': transition}
        cur.execute("INSERT INTO audit_events(kind,target_path,body_hash,payload_json,created_ns) "
                    "VALUES('verify_log',?,?,?,?)", (target, proof, _dumps(event), now))
        write_receipt(cur, target, proof, {**prior, 'state': 'settled', 'reason': reason}, now)
    else:
        write_receipt(cur, target, proof, {**prior, 'state': 'stopped', 'reason': reason}, now)


def _proposal_current(cur, target, proof, proposal):
    anchor = proposal['anchor']
    current = cur.execute(
        "SELECT origin_key FROM card_generations WHERE target_path=? AND "
        "(origin_key LIKE 'publish:%' OR origin_key LIKE 'v1-manifest:%') "
        "AND action IN ('created','updated') ORDER BY id DESC LIMIT 1", (target,),
    ).fetchone()
    verdict = cur.execute(
        "SELECT body_hash,payload_json,updated_ns FROM suppressions WHERE kind='verify_verdict' AND key=?",
        (target,),
    ).fetchone()
    return bool(current and current['origin_key'] == anchor['origin']
                and verdict and verdict['body_hash'] == proof
                and json.loads(verdict['payload_json']) == proposal['verdict']
                and verdict['updated_ns'] == proposal['verdictNs']
                and not cur.execute("SELECT 1 FROM verify_jobs WHERE target_path=? "
                                    "AND state IN ('queued','claimed','deferred') LIMIT 1", (target,)).fetchone())


def publish_plan(store, plan_id, proposals, excluded, now):
    """Freeze the inventory, its receipts and the public estimate before any enqueue."""
    counts = dict(excluded)
    ready = regenerations = 0
    with store._write_tx() as cur:
        existing = store.meta_get(VERIFY_RETRO_PLAN_KEY)
        if existing is not None and json.loads(existing).get('state') == 'published':
            return False
        for proposal in proposals:
            anchor, proof = proposal['anchor'], proposal['proof']
            target = proposal['job']['targetPath']
            _, saved = receipt(cur, target)
            if saved.get('origin') == anchor['origin'] or not _proposal_current(cur, target, proof, proposal):
                counts['changed_or_already_handled'] = counts.get('changed_or_already_handled', 0) + 1
                continue
            reason = proposal['reason']
            if reason:
                counts[reason] = counts.get(reason, 0) + 1
            if reason and not proposal.get('source'):
                continue
            state = 'plan_review' if reason is None else 'plan_regenerate'
            ready += state == 'plan_review'
            regenerations += state == 'plan_regenerate'
            write_receipt(cur, target, proof, {**anchor, **proposal, 'planId': plan_id, 'state': state}, now)
        report = {'planId': plan_id, 'state': 'published', 'eligible': ready, 'excluded': counts,
                  'waiting': ready, 'regularMax': 2 * ready, 'retryMax': 16 * ready,
                  'regenerations': regenerations, 'regenerationExtractMax': regenerations,
                  'regenerationFirstReviewMax': regenerations}
        store._write_meta(cur, VERIFY_RETRO_PLAN_KEY, _dumps(report))
        if ready or counts:
            cur.execute("INSERT INTO audit_events(kind,payload_json,created_ns) VALUES('verify_log',?,?)",
                        (_dumps({'event': PLAN_EVENT, 'plan': report}), now))
        return True


def consume_plan_entry(store, target, plan_id, *, current, now):
    """Materialize one published plan member or close changed proof without payment."""
    with store._write_tx() as cur:
        proof, saved = receipt(cur, target)
        stage = saved.get('state')
        if (saved.get('planId') != plan_id or stage not in ('plan_review', 'plan_regenerate')
                or not store.meta_get(VERIFY_RETRO_PLAN_KEY)):
            return False
        if not current or not _proposal_current(cur, target, proof, saved):
            write_receipt(cur, target, proof, {**saved, 'state': 'stopped', 'reason': 'plan_input_changed'}, now)
            return False
        if stage == 'plan_review':
            job = {**saved['job'], '_retroReview': {**saved['anchor'], 'planId': plan_id}}
            job_id = store._insert_job(cur, 'verify', job, now)
            next_state = {**saved, 'state': 'queued', 'j1': job_id}
        else:
            source = saved['source']['source']
            revision = saved['source']['contentRevision']
            existing = cur.execute(
                "SELECT job_id FROM compile_jobs WHERE source_path=? AND source_collection=? "
                "AND state IN ('queued','claimed') AND "
                "COALESCE(json_extract(payload_json,'$.contentRevision'), "
                "json_extract(payload_json,'$._processedContentRevision'), ?)=? ORDER BY created_ns LIMIT 1",
                (source['path'], source['collection'], revision, revision),
            ).fetchone()
            if existing is None:
                guard = {'planId': plan_id, 'targetPath': target, **saved['anchor']}
                job_id = store._insert_job(cur, 'source', {**saved['source'], '_recheckRegeneration': guard}, now)
            else:
                job_id = existing['job_id']
            next_state = {**saved, 'state': 'regenerating', 'sourceJobId': job_id,
                          'joinedSource': existing is not None}
        write_receipt(cur, target, proof, next_state, now)
        return True


def settle_regeneration_source(cur, job_id, now):
    rows = cur.execute(
        "SELECT key,body_hash,payload_json FROM suppressions WHERE kind=? "
        "AND json_extract(payload_json,'$.sourceJobId')=? AND json_extract(payload_json,'$.state')='regenerating'",
        (VERIFY_RECHECK_KIND, job_id),
    ).fetchall()
    for row in rows:
        saved = json.loads(row['payload_json'])
        generation = cur.execute(
            "SELECT 1 FROM card_generations WHERE target_path=? "
            "AND json_extract(row_json,'$.regenerationSourceJobId')=? LIMIT 1",
            (row['key'], job_id),
        ).fetchone()
        current = cur.execute("SELECT origin_key FROM card_generations WHERE target_path=? "
                              "AND origin_key LIKE 'publish:%' ORDER BY id DESC LIMIT 1", (row['key'],)).fetchone()
        joined_published = saved.get('joinedSource') and current and current['origin_key'] != saved['origin']
        done = generation is not None or joined_published
        prefix = f'compile:{job_id}:'
        interrupted = cur.execute(
            "SELECT 1 FROM suppressions WHERE kind='paid_attempt' AND key>=? AND key<? AND "
            "(json_type(payload_json,'$.transport')='object' OR json_type(payload_json,'$.reservation')='text') LIMIT 1",
            (prefix, prefix + '\uffff'),
        ).fetchone()
        reason = 'regenerated' if done else ('regeneration_extraction_exhausted' if interrupted else 'regeneration_no_card')
        write_receipt(cur, row['key'], row['body_hash'],
                      {**saved, 'state': 'regenerated' if done else 'regeneration_stopped',
                       'reason': reason}, now)


def stop_regeneration_first_review(cur, target, job_id, job, now):
    from memvane.wiki.pipeline.review_reload import verdict_row_from_job, write_review_suppression

    entry = verdict_row_from_job(target, 'dropped', 'requeue_exhausted', job)
    if entry is not None:
        proof, verdict = entry
        _, prior = receipt(cur, target)
        write_review_suppression(cur, target, proof, verdict, now)
        write_receipt(cur, target, proof, {'origin': job.get('_publishOrigin'), 'j1': job_id,
                                          'planId': prior.get('planId'), 'state': 'stopped',
                                          'reason': 'regeneration_first_review_exhausted'}, now)


def regeneration_job(store, guard):
    target = guard['targetPath']
    _, saved = receipt(store._conn, target)
    if (saved.get('sourceJobId') != guard.get('sourceJobId') or saved.get('origin') != guard.get('origin')
            or saved.get('planId') != guard.get('planId') or saved.get('state') != 'regenerating'):
        return None
    generations = [row for row in store.generation_records([target]) if row.get('originKey')]
    if generations and generations[-1]['originKey'] == guard['origin']:
        return saved['job']
    return None


def public_plan(store):
    raw = store.meta_get(VERIFY_RETRO_PLAN_KEY)
    plan = json.loads(raw) if raw else {}
    if plan.get('state') != 'published' or not (plan.get('eligible') or plan.get('excluded')):
        return None
    counts = {}
    for row in store.suppression_rows(VERIFY_RECHECK_KIND).values():
        entry = row['payload']
        if entry.get('planId') == plan.get('planId'):
            state = entry['state']
            counts[state] = counts.get(state, 0) + 1
    return {**plan, 'states': counts}


def needs_recheck_plan(root):
    from memvane.wiki.pipeline.store import open_pipeline

    try:
        with open_pipeline(root, readonly=True) as store:
            raw = store.meta_get(VERIFY_RETRO_PLAN_KEY)
            if raw is None:
                return store._conn.execute(
                    "SELECT 1 FROM suppressions WHERE kind='verify_verdict' "
                    "AND json_extract(payload_json,'$.verdict')='inconclusive' LIMIT 1",
                ).fetchone() is not None
            if json.loads(raw).get('state') != 'published':
                return True
            return store._conn.execute(
                "SELECT 1 FROM suppressions WHERE kind=? "
                "AND json_extract(payload_json,'$.state') IN ('plan_review','plan_regenerate') LIMIT 1",
                (VERIFY_RECHECK_KIND,),
            ).fetchone() is not None
    except (OSError, ValueError, sqlite3.Error):
        return False


def owns_first_review(cur, job_id, job):
    origin = job.get('_publishOrigin')
    if not origin or not isinstance(job.get('_verdict'), dict):
        return False
    target = job.get('targetPath')
    latest = cur.execute(
        "SELECT origin_key, row_json FROM card_generations WHERE target_path=? AND origin_key LIKE 'publish:%' "
        "ORDER BY id DESC LIMIT 1", (target,),
    ).fetchone()
    return bool(latest and latest['origin_key'] == origin
                and json.loads(latest['row_json']).get('initialReviewJobId') == job_id)


def final_settlement_claim(cur, row, max_attempts):
    if row['attempt_count'] != max_attempts + 1 or row['reason'] == 'settlement_only_final':
        return False
    job = json.loads(row['payload_json'])
    return bool(job.get('_verdict') and (job.get('_autoReverify') or job.get('_retroReview')
                                        or owns_first_review(cur, row['job_id'], job)))


def stop_exhausted_review(cur, row, now):
    job = json.loads(row['payload_json'])
    target, job_id = row['target_path'], row['job_id']
    if job.get('_autoReverify') or job.get('_retroReview'):
        settle_followup(cur, target, job_id, job, 'done', 'verify_settlement_exhausted', now)
    elif owns_first_review(cur, job_id, job):
        from memvane.wiki.pipeline.review_reload import verdict_row_from_job, write_review_suppression

        entry = verdict_row_from_job(target, 'dropped', 'requeue_exhausted', job)
        if entry is not None:
            proof, verdict = entry
            anchor = _first_review_anchor(cur, target, job_id, job, verdict)
            if anchor:
                write_review_suppression(cur, target, proof, verdict, now)
                write_receipt(cur, target, proof,
                              {**anchor, 'state': 'stopped', 'reason': 'verify_settlement_exhausted'}, now)
    else:
        return False
    cur.execute("UPDATE verify_jobs SET state='done', reason='auto_reverify_stopped', claim_pid=NULL, "
                "claim_token=NULL, pending_blob=NULL, updated_ns=? WHERE job_id=?", (now, job_id))
    return True
