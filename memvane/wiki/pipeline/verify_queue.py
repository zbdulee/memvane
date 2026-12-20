"""Verify job rows of ``wiki-pipeline.sqlite3``.

One row is one review: ``kind: review`` checks a visible generated card,
``kind: replace`` carries the replacement image in ``pending_blob``. Rows end
as ``done`` with a reason, never deleted, so a newer row for a target is
visible to every older one. Mixed into
:class:`memvane.wiki.pipeline.store.PipelineStore`.
"""
from __future__ import annotations

import json
import time

from memvane.kernel.memvane_version import plugin_version
from memvane.wiki.pipeline.review_reload import (
    _first_review_anchor, receipt, verdict_row_from_job, write_receipt, write_review_suppression,
)
from memvane.wiki.pipeline.types import VERIFY_RECHECK_KIND, VERIFY_RETRO_PLAN_KEY, VERIFY_TRANSITION_AUDIT

TERMINAL_STATES = ('done', 'dropped')
PLAN_EVENT = 'wiki.verify.retroactive.plan'

_NEWER = ('EXISTS (SELECT 1 FROM verify_jobs AS n WHERE n.target_path = verify_jobs.target_path '
          'AND (n.created_ns > verify_jobs.created_ns OR '
          '(n.created_ns = verify_jobs.created_ns AND n.job_id > verify_jobs.job_id)))')
_AUTOMATED = ("(json_type(payload_json, '$._autoReverify')='object' "
              "OR json_type(payload_json, '$._retroReview')='object')")
_NEWER_VERDICT = _NEWER[:-1] + " AND json_extract(n.payload_json,'$._verdict.verdict') IS NOT NULL)"
_NEWER_OPEN = _NEWER[:-1] + " AND n.state IN ('queued','claimed','deferred'))"
_OUTDATED_AUTO = ("EXISTS(SELECT 1 FROM card_generations AS g WHERE g.id=(SELECT MAX(h.id) "
                  "FROM card_generations AS h WHERE h.target_path=verify_jobs.target_path "
                  "AND h.origin_key LIKE 'publish:%') "
                  "AND g.origin_key!=json_extract(verify_jobs.payload_json,'$._publishOrigin'))")
# One bound JSON array names the rows to read, whatever its length (no host-parameter limit).
IN_TARGET_LIST = 'IN (SELECT value FROM json_each(?))'


def target_list_param(target_paths) -> str:
    """The JSON array bound to ``IN_TARGET_LIST``: the distinct string paths, sorted."""
    return json.dumps(sorted({path for path in target_paths if isinstance(path, str) and path}))


def _row(row) -> dict:
    return {'jobId': row['job_id'], 'payload': json.loads(row['payload_json']),
            'state': row['state'], 'reason': row['reason'], 'claimPid': row['claim_pid'],
            'attempts': row['attempt_count']}


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class VerifyQueueMixin:
    def automatic_review_claim_current(self, job_id, token):
        row = self._conn.execute("SELECT target_path,payload_json FROM verify_jobs "
                                "WHERE job_id=? AND claim_token=? AND state='claimed'", (job_id, token)).fetchone()
        if row is None:
            return False
        payload = json.loads(row['payload_json'])
        _, saved = receipt(self._conn, row['target_path'])
        second = payload.get('_autoReverify')
        anchor = second or payload.get('_retroReview') or {}
        return bool(saved.get('j2' if second else 'j1') == job_id and saved.get('origin') == anchor.get('origin')
                    and saved.get('state') == 'queued')

    def append_verify_unless_open(self, payload: dict, *, before_insert=None, progress=None) -> bool:
        """Queue one verify row unless its target already has a queued or claimed row.

        The open-row check and the insert share one transaction, so two manual requests
        cannot both queue (``enqueue_manual_review``).
        """
        with self._write_tx() as cur:
            open_row = cur.execute(
                "SELECT 1 FROM verify_jobs WHERE target_path = ? AND (state IN ('queued', 'claimed') OR "
                "(state='deferred' AND (json_extract(payload_json, '$._autoReverify') IS NOT NULL OR "
                "json_extract(payload_json, '$._retroReview') IS NOT NULL))) LIMIT 1",
                (str(payload.get('targetPath') or ''),),
            ).fetchone()
            if open_row is not None:
                return False
            return self._append_manual(cur, 'verify', payload, before_insert, progress)

    def stop_unpaid_auto_reviews(self, reason):
        now = time.time_ns()
        with self._write_tx() as cur:
            rows = cur.execute(f"SELECT * FROM verify_jobs WHERE state IN ('queued','deferred') AND {_AUTOMATED} "
                               "AND json_type(payload_json,'$._verdict') IS NULL").fetchall()
            for row in rows:
                cur.execute("UPDATE verify_jobs SET state='done', reason='auto_reverify_stopped', updated_ns=? "
                            "WHERE job_id=?", (now, row['job_id']))
                # Rule 1: the policy closure and receipt must share this transaction.
                settle_followup(cur, row['target_path'], row['job_id'], json.loads(row['payload_json']),
                                'done', reason, now)
            return len(rows)

    def has_recheck_plan_work(self):
        saved = self.meta_get(VERIFY_RETRO_PLAN_KEY)
        if saved is None:
            return self._conn.execute(
                "SELECT 1 FROM suppressions WHERE kind='verify_verdict' "
                "AND json_extract(payload_json,'$.verdict')='inconclusive' LIMIT 1",
            ).fetchone() is not None
        if json.loads(saved).get('state') != 'published':
            return True
        return self._conn.execute(
            "SELECT 1 FROM suppressions WHERE kind=? "
            "AND json_extract(payload_json,'$.state') IN ('plan_review','plan_regenerate') LIMIT 1",
            (VERIFY_RECHECK_KIND,),
        ).fetchone() is not None

    def publish_recheck_plan(self, plan_id, proposals, excluded):
        return publish_plan(self, plan_id, proposals, excluded, time.time_ns())

    def consume_recheck_plan_entry(self, target, plan_id, *, current):
        return consume_plan_entry(self, target, plan_id, current=current, now=time.time_ns())

    def regeneration_job(self, guard):
        return regeneration_job(self, guard)

    def reject_regeneration_source(self, job_id, claim_token, reason):
        with self._write_tx() as cur:
            if not cur.execute("SELECT 1 FROM compile_jobs WHERE job_id=? AND state='claimed' AND claim_token=?",
                               (job_id, claim_token)).fetchone():
                return False
            # Rule 1: retain this reason if the source owner exits before finish_claim.
            settle_regeneration_source(cur, job_id, time.time_ns(), failure=reason)
            return True

    def stop_exhausted_auto_review(self, job_id, attempts, *, already_settled=False):
        """True when the exhausted claim is closed here or, with ``already_settled``, was closed by another owner.

        A claim that is gone (another verify.run() settled or dropped it first) is not an ordinary
        review the caller may still drop, so the caller states how to read that case.
        """
        with self._write_tx() as cur:
            row = cur.execute("SELECT * FROM verify_jobs WHERE job_id=? AND state='claimed' AND attempt_count=?",
                              (job_id, attempts)).fetchone()
            if row is None:
                return already_settled
            return bool(stop_exhausted_review(cur, row, time.time_ns()))

    def verify_never_entered(self, job_id, reason):
        """Prove an unavailable verifier never reached the billable boundary."""
        from memvane.wiki.pipeline.types import PAID_ATTEMPT_KIND

        prefix = f'verify:{job_id}:'
        rows = self._conn.execute('SELECT payload_json FROM suppressions WHERE kind=? AND key>=? AND key<?',
                                  (PAID_ATTEMPT_KIND, prefix, prefix + '\uffff')).fetchall()
        if not rows:
            return reason == 'producing_engine_unavailable'
        attempts = [json.loads(row['payload_json']) for row in rows]
        return all(item.get('segmentEntries') == 0 and not item.get('reservation')
                   and not item.get('terminal') and not item.get('transport')
                   and not item.get('potentiallyPaid') and item.get('notStarted') in ('cli_absent', 'admission')
                   for item in attempts)

    def auto_deferred_reviews(self, environment_for, publish_state, *, exclude_offered=False):
        """Find an eligible same-row resume or an obsolete automatic review.

        A review waiting for its verifier environment resumes when the environment hash is not
        one it already failed in, and once per bundle version even when the hash is the same
        (a repaired CLI dependency can leave the hash unchanged).
        """
        bundle = plugin_version()
        rows = self._conn.execute("SELECT * FROM verify_jobs WHERE state='deferred' "
                                  "AND reason IN ('auto_environment_wait','publish_held')").fetchall()
        for row in rows:
            payload = json.loads(row['payload_json'])
            _, saved = receipt(self._conn, row['target_path'])
            stage = 'j2' if payload.get('_autoReverify') else 'j1'
            if saved.get(stage) != row['job_id']:
                continue
            state = publish_state(payload, row['reason'] == 'publish_held')
            if state == 'obsolete':
                yield row, payload, None, state
            elif state == 'ready' and row['reason'] == 'publish_held':
                yield row, payload, None, state
            elif state == 'ready':
                observed = environment_for(payload)
                recheck = saved.get('deferredBundle') != bundle
                offered = (saved.get('offeredEnvironment'), saved.get('offeredBundle')) == (observed, bundle)
                if ((recheck or observed not in saved.get('failedEnvironments', ()))
                        and not (exclude_offered and offered)):
                    yield row, payload, observed, state

    def resume_auto_reviews(self, environment_for, publish_state, *, offer_only=False):
        bundle = plugin_version()
        actions = list(self.auto_deferred_reviews(environment_for, publish_state, exclude_offered=offer_only))
        with self._write_tx() as cur:
            for row, payload, observed, candidate in actions:
                proof, saved = receipt(cur, row['target_path'])
                stage = 'j2' if payload.get('_autoReverify') else 'j1'
                if saved.get(stage) != row['job_id'] or saved.get('state') != 'deferred':
                    continue
                now = time.time_ns()
                if offer_only:
                    if observed is not None:
                        # Rule 3: a failed hint cannot advance the actual deferred job.
                        write_receipt(cur, row['target_path'], proof, {**saved, 'offeredEnvironment': observed,
                                                                           'offeredBundle': bundle}, now)
                    continue
                payload.pop('_settlementRetry', None)
                state = 'done' if candidate == 'obsolete' else 'queued'
                reason = 'auto_reverify_stopped' if state == 'done' else None
                updated = cur.execute(
                    "UPDATE verify_jobs SET state=?, reason=?, payload_json=?, updated_ns=? "
                    "WHERE job_id=? AND state='deferred' AND updated_ns=?",
                    (state, reason, _dumps(payload), now, row['job_id'], row['updated_ns']),
                ).rowcount
                if updated and state == 'done':
                    # Rule 1: the receipt follows the actual deferred-row CAS.
                    settle_followup(cur, row['target_path'], row['job_id'], payload, state, reason, now)
                elif updated:
                    # Rule 1: clear the hold only together with reactivation of its row.
                    write_receipt(cur, row['target_path'], proof,
                                  {**saved, 'state': 'queued', 'reason': None, 'deferredBundle': bundle}, now)

    def has_legacy_deferred_reviews(self):
        return self._conn.execute(
            "SELECT 1 FROM verify_jobs WHERE state='deferred' AND (reason IS NOT 'requeue_exhausted' "
            "OR json_extract(payload_json, '$._settlementRetry.engineEnvironment') IS NULL) "
            "AND json_extract(payload_json, '$._autoReverify') IS NULL "
            "AND json_extract(payload_json, '$._retroReview') IS NULL LIMIT 1"
        ).fetchone() is not None

    def _environment_review_rows(self, context_for, *, exclude_offered=False):
        rows = self._conn.execute("SELECT job_id, payload_json FROM verify_jobs WHERE state='deferred' "
                                  f"AND reason='requeue_exhausted' AND NOT {_NEWER}")
        for row in rows:
            payload = json.loads(row['payload_json'])
            retry = payload.get('_settlementRetry') or {}
            prior = retry.get('engineEnvironment')
            if prior:
                observed = context_for(payload)
                if observed != prior and not (exclude_offered and observed == retry.get('offeredEnvironment')):
                    yield row, payload, observed

    def environment_review_payloads(self, context_for, *, exclude_offered=False):
        for _, payload, _ in self._environment_review_rows(context_for, exclude_offered=exclude_offered):
            yield payload

    def remember_environment_review_offer(self, context_for):
        """Remember the verifier identity already offered to a potentially different launch environment."""
        with self._write_tx() as cur:
            candidates = list(self._environment_review_rows(context_for, exclude_offered=True))
            for row, payload, observed in candidates:
                payload['_settlementRetry']['offeredEnvironment'] = observed
                cur.execute("UPDATE verify_jobs SET payload_json=? WHERE job_id=? AND state='deferred'",
                            (_dumps(payload), row['job_id']))

    def resume_environment_reviews(self, context_for):
        """Release held replacement bytes once their verifier environment changes."""
        with self._write_tx() as cur:
            cur.execute("UPDATE verify_jobs SET state='done', reason='superseded', pending_blob=NULL, "
                        "updated_ns=? WHERE state='deferred' AND reason='requeue_exhausted' "
                        f"AND {_NEWER}", (time.time_ns(),))
            rows = cur.execute("SELECT job_id, payload_json FROM verify_jobs WHERE state='deferred' "
                               "AND reason='requeue_exhausted'").fetchall()
            for row in rows:
                payload = json.loads(row['payload_json'])
                observed = (payload.get('_settlementRetry') or {}).get('engineEnvironment')
                if observed and observed != context_for(payload):
                    payload.pop('_settlementRetry', None)
                    cur.execute("UPDATE verify_jobs SET state='queued', reason=NULL, payload_json=?, "
                                "updated_ns=? WHERE job_id=?", (_dumps(payload), time.time_ns(), row['job_id']))

    def claim_verify_batch(self, claim_pid: int, claim_token: str, *, budget: int,
                           produced: list[str] | tuple[str, ...] | set = (), eligible=None, eligible_job=None) -> dict:
        """Close superseded rows, then claim one run's rows in one transaction.

        A queued row is superseded when any newer row names the same target, in
        any state: a row a dead claim returned never overrides a later review.
        The run takes the just-produced targets first, up to ``budget``; when
        they fill it, one backlog row is still taken so the backlog advances.
        """
        produced = set(produced)
        now = time.time_ns()
        with self._write_tx() as cur:
            replaced = cur.execute("SELECT * FROM verify_jobs WHERE state='queued' "
                                   f'AND {_AUTOMATED} AND ({_NEWER_VERDICT} OR {_OUTDATED_AUTO})').fetchall()
            superseded = cur.execute(
                "UPDATE verify_jobs SET state = 'done', reason = 'superseded', pending_blob = NULL, "
                f"updated_ns = ? WHERE state = 'queued' AND "
                f"((COALESCE({_AUTOMATED},0)=0 AND {_NEWER}) OR {_NEWER_VERDICT} OR "
                f"({_AUTOMATED} AND {_OUTDATED_AUTO}))", (now,)).rowcount
            for row in replaced:
                # Rule 1: newer paid history closes its superseded receipt in the same transaction.
                settle_followup(cur, row['target_path'], row['job_id'], json.loads(row['payload_json']),
                                'done', 'superseded', now)
            rows = cur.execute(
                f"SELECT * FROM verify_jobs WHERE state = 'queued' AND "
                f"(COALESCE({_AUTOMATED},0)=0 OR NOT {_NEWER_OPEN}) ORDER BY created_ns, job_id").fetchall()
            if eligible is not None:
                rows = [r for r in rows if eligible(json.loads(r['payload_json']))]
            if eligible_job is not None:
                rows = [r for r in rows if eligible_job(r['job_id'], json.loads(r['payload_json']))]
            rows.sort(key=lambda row: row['reason'] == 'publish_exchange_unsupported')
            fresh = [r for r in rows if r['target_path'] in produced]
            backlog = [r for r in rows if r['target_path'] not in produced]
            take_fresh = fresh[:max(0, budget)]
            leftover = budget - len(take_fresh)
            if leftover <= 0 and backlog:
                leftover = 1
            chosen = take_fresh + backlog[:max(0, leftover)]
            for row in chosen:
                cur.execute(
                    "UPDATE verify_jobs SET state = 'claimed', claim_pid = ?, claim_token = ?, "
                    "attempt_count = attempt_count + 1, updated_ns = ? WHERE job_id = ? AND state = 'queued'",
                    (int(claim_pid), claim_token, now, row['job_id']))
            claimed = [_row(cur.execute('SELECT * FROM verify_jobs WHERE job_id = ?',
                                        (row['job_id'],)).fetchone()) for row in chosen]
        return {'claimed': claimed, 'superseded': superseded,
                'fresh': len(take_fresh), 'backlog': len(chosen) - len(take_fresh),
                'remaining': len(rows) - len(chosen)}

    def record_verify_verdict(self, job_id: str, claim_token: str, verdict: dict) -> bool:
        """Keep a paid verdict on its claimed row so a crash before publish never pays again."""
        with self._write_tx() as cur:
            row = cur.execute("SELECT payload_json FROM verify_jobs WHERE job_id = ? AND state = 'claimed' "
                              'AND claim_token = ?', (job_id, claim_token)).fetchone()
            if row is None:
                return False
            payload = json.loads(row['payload_json'])
            payload['_verdict'] = verdict
            cur.execute('UPDATE verify_jobs SET payload_json = ?, updated_ns = ? WHERE job_id = ?',
                        (_dumps(payload), time.time_ns(), job_id))
            return True

    def finish_verify_job(self, job_id: str, claim_token: str, state: str, reason: str | None = None,
                          *, retry=None) -> bool:
        """End a claim. A queued or deferred row keeps its replacement image."""
        if state not in ('done', 'dropped', 'queued', 'deferred'):
            raise ValueError('invalid verify state')
        blob = ', pending_blob = NULL' if state in TERMINAL_STATES else ''
        with self._write_tx() as cur:
            row = cur.execute("SELECT target_path, payload_json FROM verify_jobs WHERE job_id=? AND state='claimed' "
                              "AND claim_token=?", (job_id, claim_token)).fetchone()
            if row is None:
                return False
            payload = json.loads(row['payload_json'])
            automated = payload.get('_autoReverify') or payload.get('_retroReview')
            payload.pop('_settlementRetry', None)
            if retry is not None:
                payload['_settlementRetry'] = retry
                if state == 'dropped' and reason == 'requeue_exhausted' and not automated:
                    from memvane.wiki.pipeline.review_reload import verdict_row_from_job, write_review_suppression

                    settled = verdict_row_from_job(row['target_path'], state, reason, payload)
                    if settled is not None:
                        proof, verdict = settled
                        write_review_suppression(cur, row['target_path'], proof, verdict, time.time_ns())
            now = time.time_ns()
            closed = automated and state in TERMINAL_STATES and reason not in ('verified', 'discarded', 'kept')
            persisted_state, persisted_reason = ('done', 'auto_reverify_stopped') if closed else (state, reason)
            updated = cur.execute(
                f'UPDATE verify_jobs SET state = ?, reason = ?, claim_pid = NULL, claim_token = NULL{blob}, '
                "payload_json = ?, updated_ns = ? WHERE job_id = ?",
                (persisted_state, persisted_reason, _dumps(payload), now, job_id)).rowcount > 0
            if updated and automated:
                # Rule 1: receipt and audit must follow only a successful queue CAS.
                settle_followup(cur, row['target_path'], job_id, payload, state, reason, now)
            elif updated and reason == 'regeneration_first_review_exhausted':
                # Rule 1: keep the spent single-entry proof and reason with the terminal row.
                stop_regeneration_first_review(cur, row['target_path'], job_id, payload, now)
            elif (updated and state == 'dropped' and retry and retry.get('engineEnvironment')
                  and not payload.get('_verdict') and self.verify_never_entered(job_id, retry.get('reason'))):
                from memvane.wiki.pipeline.review_reload import record_unpaid_first

                # Rule 1: retention may remove the evidence after this row closes.
                record_unpaid_first(cur, row['target_path'], job_id, payload, retry, now)
            return updated

    def release_verify_claim(self, claim_token: str) -> int:
        """Return every row still claimed by ``claim_token`` (an interrupted run)."""
        with self._write_tx() as cur:
            return cur.execute(
                "UPDATE verify_jobs SET state = 'queued', claim_pid = NULL, claim_token = NULL, "
                "updated_ns = ? WHERE state = 'claimed' AND claim_token = ?",
                (time.time_ns(), claim_token)).rowcount

    def open_verify_jobs(self) -> list[dict]:
        """Queued and claimed rows in queue order (compile reads them before extracting).

        ``claimLive`` says whether a claimed row's owner process is alive.
        """
        from memvane.wiki.pipeline.store import _is_pid_alive
        return [{**_row(r), 'claimLive': r['state'] == 'claimed' and _is_pid_alive(r['claim_pid'])}
                for r in self._conn.execute(
                    "SELECT * FROM verify_jobs WHERE state IN ('queued', 'claimed') ORDER BY created_ns, job_id")]

    def verify_job(self, job_id: str) -> dict | None:
        row = self._conn.execute('SELECT * FROM verify_jobs WHERE job_id = ?', (job_id,)).fetchone()
        return None if row is None else {**_row(row), 'reason': row['reason']}

    def latest_verify_job_states(self) -> dict[str, dict]:
        """Newest ``{'state', 'reason'}`` per ``target_path`` across all verify states (no blobs read)."""
        rows = self._conn.execute(
            'SELECT target_path, state, reason FROM verify_jobs ORDER BY created_ns, job_id'
        ).fetchall()
        return {str(r['target_path']): {'state': r['state'], 'reason': r['reason']}
                for r in rows if isinstance(r['target_path'], str) and r['target_path']}

    def verify_job_records(self, target_paths=None) -> list[dict]:
        """Read-only job metadata (no blobs) in creation order for revision-bound status lookup.

        ``target_paths`` reads only the rows of those targets, in the same creation order.
        """
        select = 'SELECT job_id, target_path, state, reason, payload_json, updated_ns FROM verify_jobs '
        order = 'ORDER BY created_ns, rowid'
        if target_paths is None:
            rows = self._conn.execute(select + order).fetchall()
        else:
            rows = self._conn.execute(select + f'WHERE target_path {IN_TARGET_LIST} ' + order,
                                      (target_list_param(target_paths),)).fetchall()
        out = []
        for r in rows:
            target = r['target_path']
            if not isinstance(target, str) or not target:
                continue
            try:
                payload = json.loads(r['payload_json'])
            except ValueError:
                continue
            if isinstance(payload, dict):
                out.append({
                    'jobId': r['job_id'], 'targetPath': target, 'state': r['state'],
                    'reason': r['reason'], 'payload': payload, 'updatedNs': r['updated_ns'],
                })
        return out


# -- automatic review and retrofit queue transactions ---------------------------------------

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
        anchor = _first_review_anchor(cur, target, job_id, job, verdict, require_observed_inode=False)
        if not anchor or (prior.get('origin') == anchor['origin'] and prior.get('state') != 'initial_resumed'):
            return
        if raw.get('verifyInode') != anchor['inode']:
            # Rule 1: close this generation without opening another paid review.
            write_receipt(cur, target, proof, {**anchor, 'state': 'stopped', 'reason': 'card_ownership_changed'}, now)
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
    payload = {k: v for k, v in job.items()
               if k not in ('_verdict', '_settlementRetry', '_retroReview', '_regenerationReview')}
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
                                          'failedEnvironments': failed, 'deferredBundle': plugin_version()}, now)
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
        if current is False or not _proposal_current(cur, target, proof, saved):
            write_receipt(cur, target, proof, {**saved, 'state': 'stopped', 'reason': 'plan_input_changed'}, now)
            return False
        if current is None:
            if saved.get('consumeRetried'):
                saved.update(state='stopped', reason='plan_input_unavailable')
            else:
                saved['consumeRetried'] = True
            write_receipt(cur, target, proof, saved, now)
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
                "json_type(payload_json,'$.forceRecompile')='true' AND "
                "json_type(payload_json,'$._recheckRegeneration') IS NULL AND "
                "COALESCE(json_extract(payload_json,'$._processedContentRevision'), "
                "json_extract(payload_json,'$.contentRevision'))=? ORDER BY created_ns LIMIT 1",
                (source['path'], source['collection'], revision),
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


def _joined_replacement_pending(cur, target, saved):
    if not saved.get('joinedSource'):
        return False
    return cur.execute(
        "SELECT 1 FROM verify_jobs, json_each(payload_json,'$.sourceRevisions') AS source "
        "WHERE target_path=? AND state IN ('queued','claimed','deferred') "
        "AND json_extract(payload_json,'$.kind')='replace' "
        "AND json_extract(payload_json,'$.expectedTargetHash')=? "
        "AND json_extract(source.value,'$.path')=? AND json_extract(source.value,'$.sha256')=? LIMIT 1",
        (target, saved['cardSha256'], saved['source']['source']['path'], saved['source']['contentRevision']),
    ).fetchone() is not None


def settle_regeneration_source(cur, job_id, now, *, failure=None):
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
        pending = _joined_replacement_pending(cur, row['key'], saved) if not failure else False
        done = generation is not None or joined_published or pending
        prefix = f'compile:{job_id}:'
        interrupted = cur.execute(
            "SELECT 1 FROM suppressions WHERE kind='paid_attempt' AND key>=? AND key<? AND "
            "(json_type(payload_json,'$.transport')='object' OR json_type(payload_json,'$.reservation')='text' "
            "OR json_extract(payload_json,'$.failure')='single_entry_exhausted') LIMIT 1",
            (prefix, prefix + '\uffff'),
        ).fetchone()
        if done:
            reason = 'regenerated_pending_review' if pending and not joined_published else 'regenerated'
        else:
            reason = failure or ('regeneration_extraction_exhausted' if interrupted else 'regeneration_no_card')
        write_receipt(cur, row['key'], row['body_hash'],
                      {**saved, 'state': 'regenerated' if done else 'regeneration_stopped',
                       'reason': reason}, now)


def stop_regeneration_first_review(cur, target, job_id, job, now):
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
        entry = verdict_row_from_job(target, 'dropped', 'requeue_exhausted', job)
        if entry is not None:
            proof, verdict = entry
            # Rule 1: keep the paid result in the same transaction that closes the job.
            write_review_suppression(cur, target, proof, verdict, now)
            anchor = _first_review_anchor(cur, target, job_id, job, verdict, require_observed_inode=False)
            if anchor:
                reason = ('card_ownership_changed' if job['_verdict'].get('verifyInode') != anchor['inode']
                          else 'verify_settlement_exhausted')
                # Rule 1: preserve the stop reason for the proven generation.
                write_receipt(cur, target, proof,
                              {**anchor, 'state': 'stopped', 'reason': reason}, now)
    else:
        return False
    cur.execute("UPDATE verify_jobs SET state='done', reason='auto_reverify_stopped', claim_pid=NULL, "
                "claim_token=NULL, pending_blob=NULL, updated_ns=? WHERE job_id=?", (now, job_id))
    return True
