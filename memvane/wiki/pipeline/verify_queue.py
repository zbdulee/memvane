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

TERMINAL_STATES = ('done', 'dropped')

_NEWER = ('EXISTS (SELECT 1 FROM verify_jobs AS n WHERE n.target_path = verify_jobs.target_path '
          'AND (n.created_ns > verify_jobs.created_ns OR '
          '(n.created_ns = verify_jobs.created_ns AND n.job_id > verify_jobs.job_id)))')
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
    def has_legacy_deferred_reviews(self):
        return self._conn.execute(
            "SELECT 1 FROM verify_jobs WHERE state='deferred' AND (reason IS NOT 'requeue_exhausted' "
            "OR json_extract(payload_json, '$._settlementRetry.engineEnvironment') IS NULL) LIMIT 1"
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
            superseded = cur.execute(
                "UPDATE verify_jobs SET state = 'done', reason = 'superseded', pending_blob = NULL, "
                f"updated_ns = ? WHERE state = 'queued' AND {_NEWER}", (now,)).rowcount
            rows = cur.execute(
                "SELECT * FROM verify_jobs WHERE state = 'queued' ORDER BY created_ns, job_id").fetchall()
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
            payload.pop('_settlementRetry', None)
            if retry is not None:
                payload['_settlementRetry'] = retry
                if state == 'dropped' and reason == 'requeue_exhausted':
                    from memvane.wiki.pipeline.review_reload import verdict_row_from_job, write_review_suppression

                    settled = verdict_row_from_job(row['target_path'], state, reason, payload)
                    if settled is not None:
                        proof, verdict = settled
                        write_review_suppression(cur, row['target_path'], proof, verdict, time.time_ns())
            return cur.execute(
                f'UPDATE verify_jobs SET state = ?, reason = ?, claim_pid = NULL, claim_token = NULL{blob}, '
                "payload_json = ?, updated_ns = ? WHERE job_id = ?",
                (state, reason, _dumps(payload), time.time_ns(), job_id)).rowcount > 0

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
        order = 'ORDER BY created_ns, job_id'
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
