"""Source and verify job queues of ``wiki-pipeline.sqlite3``.

A worker claims every queued row of a queue at once and later returns the
rows it did not finish; the returned rows go back ahead of anything queued
meanwhile, exactly like rewriting the head of the former JSONL queue file.
Mixed into :class:`memvane.wiki.pipeline.store.PipelineStore`.
"""
from __future__ import annotations

from collections import defaultdict, deque
import hashlib
import json
import time
import uuid

from memvane.wiki.pipeline.decisions import _paid_job_prefix, _write_progress, insert_generation
from memvane.wiki.pipeline.review_recovery import _owns_paid_claim, consume_environment_wait
from memvane.wiki.pipeline.types import CAPACITY_ANSWER_KIND, PAID_ATTEMPT_KIND, PipelineError, SOURCE_ENQUEUED_NS

QUEUES = {'source': 'compile_jobs', 'verify': 'verify_jobs'}
MAX_ATTEMPTS = 3


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _source_return_key(payload):
    # Fallback receipts and enqueue timestamps do not identify the source operation.
    return _dumps({key: value for key, value in payload.items()
                   if key not in ('_fallbackAttempts', SOURCE_ENQUEUED_NS)})


def _source_claim_ids(original, source_ids):
    named = [job_id for job_id in source_ids if job_id is not None]
    reserved = set(named)
    if len(named) != len(reserved) or not reserved.issubset(row['job_id'] for row in original):
        raise PipelineError('invalid_source_claim_identity')
    unchanged = defaultdict(deque)
    for row in original:
        if row['job_id'] not in reserved:
            unchanged[_source_return_key(json.loads(row['payload_json']))].append(row['job_id'])
    return unchanged


def _table(queue: str) -> str:
    try:
        return QUEUES[queue]
    except KeyError:
        raise PipelineError('invalid_queue') from None


def _columns(queue: str, payload: dict) -> tuple[list[str], list[object]]:
    if queue == 'source':
        source = payload.get('source') if isinstance(payload.get('source'), dict) else {}
        return (['source_collection', 'source_path', 'trigger', 'engine'],
                [str(source.get('collection') or ''), str(source.get('path') or ''),
                 str(payload.get('trigger') or ''), str(payload.get('engine') or '')])
    source_hash = payload.get('sourceHash')
    return (['target_path', 'source_hash'],
            [str(payload.get('targetPath') or ''), source_hash if isinstance(source_hash, str) else None])


def _return_source_job(cur, original, payload, position_ns, now):
    original_payload = json.loads(original['payload_json'])
    payload = dict(payload)
    # Both the presence and value are part of the binding read by released workers.
    if SOURCE_ENQUEUED_NS in original_payload:
        payload[SOURCE_ENQUEUED_NS] = original_payload[SOURCE_ENQUEUED_NS]
    else:
        payload.pop(SOURCE_ENQUEUED_NS, None)
    names, values = _columns('source', payload)
    fields = ', '.join(f'{name}=?' for name in names)
    cur.execute("UPDATE compile_jobs SET state='queued', claim_pid=NULL, claim_token=NULL, "
                f'attempt_count=0, payload_json=?, created_ns=?, updated_ns=?, {fields} WHERE job_id=?',
                (_dumps(payload), position_ns, now, *values, original['job_id']))


def _bind_review(cur, payload, job_id, now, first_review):
    from memvane.wiki.pipeline.review_reload import bind_first_review

    if first_review:
        # Rule 1: approval and initial-review authority must bind in the enqueue transaction.
        bind_first_review(cur, payload, job_id, now)
    # Rule 1: every inserted review spends the wait it answers, after the binding has read it.
    consume_environment_wait(cur, payload, now)


def _require_checkpoint_claim(cur, claim):
    if claim is not None:
        job_id, token = claim
        if not _owns_paid_claim(cur, f'compile:{job_id}:checkpoint', token):
            raise PipelineError('checkpoint_claim_lost')


class JobQueueMixin:
    def _insert_job(self, cur, queue: str, payload: dict, created_ns: int, *, pending_blob=None,
                    reason: str | None = None, enqueued_ns: int | None = None,
                    stamp_enqueue_time: bool = True, first_review: bool = False) -> str:
        names, values = _columns(queue, payload)
        if queue == 'source' and stamp_enqueue_time:
            payload = {**payload, SOURCE_ENQUEUED_NS: created_ns if enqueued_ns is None else enqueued_ns}
        if queue == 'verify':
            newest = cur.execute('SELECT MAX(created_ns) FROM verify_jobs WHERE target_path=?',
                                 (payload.get('targetPath'),)).fetchone()[0]
            if newest is not None:
                created_ns = max(created_ns, newest + 1)
        job_id = uuid.uuid4().hex
        extra = ['pending_blob'] if queue == 'verify' else []
        cur.execute(
            f'INSERT INTO {_table(queue)}(job_id, {", ".join(names + extra)}, payload_json, state, reason, '
            f'created_ns, updated_ns) VALUES(?, {", ".join("?" for _ in names + extra)}, ?, ?, ?, ?, ?)',
            (job_id, *values, *([pending_blob] if extra else []), _dumps(payload), 'queued', reason,
             created_ns, created_ns),
        )
        if queue == 'verify':
            _bind_review(cur, payload, job_id, created_ns, first_review)
        return job_id

    def queued_jobs(self, queue: str, *, states: tuple[str, ...] = ('queued',)) -> list[dict]:
        """``{'jobId', 'payload', 'state'}`` in queue order."""
        marks = ','.join('?' for _ in states)
        rows = self._conn.execute(
            f'SELECT job_id, payload_json, state FROM {_table(queue)} WHERE state IN ({marks}) '
            'ORDER BY created_ns, job_id', states,
        ).fetchall()
        return [{'jobId': r['job_id'], 'payload': json.loads(r['payload_json']), 'state': r['state']}
                for r in rows]

    def plan_jobs(self, queue: str, planner, *, settle=None, include_claimed=False):
        """Run ``planner(queued_rows) -> (delete_ids, new_items, result)`` in one transaction.

        A new item is a payload (appended) or ``(payload, anchor_job_id)``: it takes the
        queue position of that deleted row, as a rewritten line kept its place in the file.
        """
        table = _table(queue)
        with self._write_tx() as cur:
            states = "('queued','claimed')" if include_claimed else "('queued')"
            rows = cur.execute(
                f"SELECT job_id, payload_json, created_ns, state FROM {table} WHERE state IN {states} "
                'ORDER BY created_ns, job_id'
            ).fetchall()
            positions = {r['job_id']: r['created_ns'] for r in rows}
            delete_ids, items, result = planner(
                [{'jobId': r['job_id'], 'payload': json.loads(r['payload_json']), 'state': r['state']}
                 if include_claimed else {'jobId': r['job_id'], 'payload': json.loads(r['payload_json'])}
                 for r in rows])
            for job_id in delete_ids:
                cur.execute(f"DELETE FROM {table} WHERE job_id = ? AND state = 'queued'", (job_id,))
            now = time.time_ns()
            for index, item in enumerate(items):
                payload, anchor = item if isinstance(item, tuple) else (item, None)
                self._insert_job(cur, queue, payload, positions.get(anchor, now + index), enqueued_ns=now + index)
            if settle is not None:
                for key, value in settle(result).items():
                    self._write_meta(cur, key, value)
        return result

    def append_jobs(self, queue: str, payloads: list[dict], *, pending_blobs: list | None = None,
                    generation: dict | None = None) -> int:
        """Queue ``payloads``; ``generation`` joins ``card_generations`` in the same transaction."""
        now = time.time_ns()
        with self._write_tx() as cur:
            for index, payload in enumerate(payloads):
                blob = pending_blobs[index] if pending_blobs is not None else None
                self._insert_job(cur, queue, payload, now + index, pending_blob=blob)
            if generation is not None:
                insert_generation(cur, generation, None, now)
        return len(payloads)

    def append_first_review(self, payload: dict) -> str:
        """Return the queued job ID that a first-card publication records on its generation."""
        with self._write_tx() as cur:
            return self._insert_job(cur, 'verify', payload, time.time_ns())

    def claim_jobs(self, queue: str, claim_pid: int, claim_token: str) -> list[dict]:
        """Claim every queued row; returns ``{'jobId', 'payload'}`` in queue order."""
        table = _table(queue)
        now = time.time_ns()
        with self._write_tx() as cur:
            rows = cur.execute(
                f"SELECT job_id, payload_json FROM {table} WHERE state = 'queued' ORDER BY created_ns, job_id"
            ).fetchall()
            if rows:
                cur.execute(
                    f"UPDATE {table} SET state = 'claimed', claim_pid = ?, claim_token = ?, "
                    "attempt_count = attempt_count + 1, updated_ns = ? WHERE state = 'queued' AND job_id IN "
                    f"({','.join('?' for _ in rows)})",
                    (int(claim_pid), claim_token, now, *(r['job_id'] for r in rows)),
                )
        return [{'jobId': r['job_id'], 'payload': json.loads(r['payload_json'])} for r in rows]

    def job_blob(self, queue: str, job_id: str) -> bytes | None:
        if queue != 'verify':
            return None
        row = self._conn.execute('SELECT pending_blob FROM verify_jobs WHERE job_id = ?', (job_id,)).fetchone()
        return bytes(row[0]) if row is not None and row[0] is not None else None

    def finish_claim(self, queue: str, claim_token: str, remaining: list[dict], *,
                     pending_blobs: list | None = None, source_ids: list | None = None) -> int:
        """Return unfinished jobs ahead of jobs queued since the claim.

        Explicit source IDs identify the claimed rows to keep when their payload changes.
        """
        if source_ids is None:
            source_ids = [None] * len(remaining)
        if len(source_ids) != len(remaining) or (queue != 'source' and any(source_ids)):
            raise PipelineError('invalid_source_claim_identity')
        table = _table(queue)
        with self._write_tx() as cur:
            original = cur.execute(
                f'SELECT job_id, payload_json, created_ns FROM {table} WHERE claim_token = ? '
                'ORDER BY created_ns, job_id', (claim_token,),
            ).fetchall()
            unchanged_sources = _source_claim_ids(original, source_ids) if queue == 'source' else {}
            by_id = {row['job_id']: row for row in original}
            now = time.time_ns()
            base = original[0]['created_ns'] if original else now
            for index, (payload, job_id) in enumerate(zip(remaining, source_ids)):
                if job_id is None and unchanged_sources:
                    same_rows = unchanged_sources.get(_source_return_key(payload))
                    if same_rows:
                        job_id = same_rows.popleft()
                if job_id is not None:
                    # A normal return keeps the paid attempt's job id. Only
                    # interrupted claims accrue claim recovery attempts.
                    _return_source_job(cur, by_id[job_id], payload, base + index, now)
                else:
                    blob = pending_blobs[index] if pending_blobs is not None else None
                    self._insert_job(cur, queue, payload, base + index, pending_blob=blob,
                                     stamp_enqueue_time=False)
            if queue == 'source':
                completed = cur.execute('SELECT job_id FROM compile_jobs WHERE claim_token=?',
                                        (claim_token,)).fetchall()
                for row in completed:
                    from memvane.wiki.pipeline.verify_queue import settle_regeneration_source

                    job_id = row['job_id']
                    # Rule 1: a finished source and its regeneration receipt settle together.
                    settle_regeneration_source(cur, job_id, now)
                    prefix = _paid_job_prefix(queue, job_id)
                    # Rule 1: clean completed entries with the owner. Retention keeps terminal evidence.
                    cur.execute("DELETE FROM suppressions WHERE kind=? AND key>=? AND key<? "
                                "AND COALESCE(json_extract(payload_json, '$.terminal'), 0)=0",
                                (PAID_ATTEMPT_KIND, prefix, prefix + '\uffff'))
                    cur.execute("DELETE FROM backfill_checkpoints WHERE CASE WHEN json_valid(state_json) THEN "
                                "COALESCE(json_extract(state_json, '$.binding.sourceJobId'), "
                                "json_extract(state_json, '$.sourceJobId')) END=?", (job_id,))
            cur.execute(f'DELETE FROM {table} WHERE claim_token = ?', (claim_token,))
        return len(remaining)

    def recover_dead_claims(self, queue: str, is_alive=None, *, max_attempts: int = MAX_ATTEMPTS) -> dict:
        """Return a dead worker's rows to the queue.

        A row already claimed more than ``max_attempts`` times is not returned: it is
        listed in ``exhausted`` and stays claimed until the caller records its discard
        evidence and calls ``drop_jobs``. A failed record therefore keeps the row.
        """
        if is_alive is None:
            from memvane.wiki.pipeline.store import _is_pid_alive as is_alive
        from memvane.wiki.pipeline.verify_queue import final_settlement_claim

        table = _table(queue)
        now = time.time_ns()
        requeued, exhausted = 0, []
        with self._write_tx() as cur:
            rows = cur.execute(
                f"SELECT job_id, claim_pid, attempt_count, payload_json, reason FROM {table} WHERE state = 'claimed'"
            ).fetchall()
            for row in rows:
                if is_alive(row['claim_pid']):
                    continue
                if row['attempt_count'] > max_attempts:
                    if queue == 'verify' and final_settlement_claim(cur, row, max_attempts):
                        cur.execute("UPDATE verify_jobs SET state='queued', claim_pid=NULL, claim_token=NULL, "
                                    "reason='settlement_only_final', updated_ns=? WHERE job_id=?",
                                    (now, row['job_id']))
                        requeued += 1
                        continue
                    exhausted.append({'jobId': row['job_id'], 'payload': json.loads(row['payload_json']),
                                      'attempts': row['attempt_count']})
                    continue
                cur.execute(f"UPDATE {table} SET state = 'queued', claim_pid = NULL, claim_token = NULL, "
                            'updated_ns = ? WHERE job_id = ?', (now, row['job_id']))
                requeued += 1
        return {'requeued': requeued, 'exhausted': exhausted}

    def drop_jobs(self, queue: str, job_ids: list[str], reason: str, *, claimed_only: bool = False) -> int:
        """Drop rows; ``claimed_only`` leaves a row another owner already settled untouched."""
        table = _table(queue)
        now = time.time_ns()
        guard = " AND state = 'claimed'" if claimed_only else ''
        with self._write_tx() as cur:
            dropped = 0
            for job_id in job_ids:
                blob = ', pending_blob = NULL' if queue == 'verify' else ''
                cur.execute(f"UPDATE {table} SET state = 'dropped', reason = ?, claim_pid = NULL, "
                            f'claim_token = NULL{blob}, updated_ns = ? WHERE job_id = ?{guard}',
                            (reason, now, job_id))
                changed = cur.rowcount
                dropped += changed
                if changed and queue == 'source':
                    from memvane.wiki.pipeline.verify_queue import settle_regeneration_source

                    # Rule 1: a dropped source and its regeneration receipt settle together.
                    settle_regeneration_source(cur, job_id, now, failure='regeneration_source_exhausted')
        return dropped

    # Backfill checkpoints: the paid extraction answer of one frozen backfill item.
    def backfill_checkpoint(self, binding_digest: str) -> dict | None:
        row = self._conn.execute(
            'SELECT state_json, raw_blob, image_blob FROM backfill_checkpoints WHERE binding_digest = ?',
            (binding_digest,),
        ).fetchone()
        if row is None:
            return None
        return {'state': json.loads(row['state_json']), 'raw': bytes(row['raw_blob']),
                'image': bytes(row['image_blob']) if row['image_blob'] is not None else None}

    def compile_writer_due(self, job_id, job, now):
        revision = job.get('_processedContentRevision') or job.get('contentRevision')
        if not job_id or not revision:
            return None
        binding = {'sourceJobId': job_id, 'sourceJob': {},
                   'cohort': ['compile-source', job.get('selectedRoute'), revision]}
        key = hashlib.sha256(_dumps(binding).encode()).hexdigest()
        row = self._conn.execute(
            "SELECT MIN(json_extract(a.value, '$.due')) AS due FROM backfill_checkpoints AS b, "
            "json_each(CASE WHEN json_valid(b.state_json) THEN b.state_json END, '$.writerAttempts') AS a "
            "WHERE b.binding_digest=? "
            "AND json_extract(a.value, '$.due') > ?", (key, now)).fetchone()
        if row['due'] is not None or not job.get('partialCompile'):
            return row['due']
        return self._resume_writer_due(job_id, job, revision, now)

    def _resume_writer_due(self, job_id, job, revision, now):
        # Keep the returned source payload stable. Frozen replay hashes that
        # payload, and capacity replay binds the same source/route/revision.
        source = job.get('source') if isinstance(job.get('source'), dict) else {}
        scope = {'route': job.get('selectedRoute'),
                 'source': [source.get('collection'), source.get('path')], 'revision': revision}
        binding = {'sourceJob': {}, 'cohort': ['wiki-capacity', scope, revision]}
        key = hashlib.sha256(_dumps(binding).encode()).hexdigest()
        row = self._conn.execute(
            "WITH checkpoints(state_json) AS ("
            "SELECT state_json FROM backfill_checkpoints WHERE CASE WHEN json_valid(state_json) THEN "
            "json_extract(state_json, '$.sourceJobId') END=? UNION ALL "
            "SELECT CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.state') END "
            "FROM suppressions WHERE kind=? AND key=? AND body_hash=?) "
            "SELECT MIN(json_extract(a.value, '$.due')) AS due FROM checkpoints AS c, "
            "json_each(CASE WHEN json_valid(c.state_json) THEN c.state_json END, '$.writerAttempts') AS a "
            "WHERE json_extract(a.value, '$.due') > ?",
            (job_id, CAPACITY_ANSWER_KIND, key, revision, now),
        ).fetchone()
        return row['due']

    def compile_sibling_context(self, ticket):
        checkpoint, sep, sibling = ticket.partition(':')
        if not sep:
            return None
        row = self._conn.execute(
            "WITH checkpoints(state) AS ("
            "SELECT CASE WHEN json_valid(state_json) THEN state_json END FROM backfill_checkpoints "
            "WHERE binding_digest=? UNION ALL "
            "SELECT CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.state') END "
            "FROM suppressions WHERE kind=? AND key=?) "
            "SELECT json_extract(b.state, '$.imageDigest') AS digest, c.payload_json, c.job_id, "
            "json_extract(a.value, '$.ticket') IS NULL AS earlier_answers "
            "FROM checkpoints AS b JOIN compile_jobs AS c "
            "ON c.job_id=COALESCE(json_extract(b.state, '$.binding.sourceJobId'), "
            "json_extract(b.state, '$.sourceJobId')) "
            "JOIN json_each(b.state, '$.writerAttempts') AS a "
            "WHERE COALESCE(json_extract(a.value, '$.ticket'), a.key)=? AND c.state='claimed'",
            (checkpoint, CAPACITY_ANSWER_KIND, checkpoint, sibling)).fetchone()
        if row is None or not isinstance(row['digest'], str):
            return None
        regeneration = json.loads(row['payload_json']).get('_recheckRegeneration')
        # Frozen and capacity reservations replay only their exact sibling effect.
        return {'digest': row['digest'] if row['earlier_answers'] else None,
                'regeneration': regeneration, 'sourceJobId': row['job_id']}

    def compile_sibling_result(self, ticket, *, target_path=None, answer_digest=None):
        """Replay a sibling's committed effect, including after the answer changes."""
        lookup = "json_extract(row_json, '$.compileSibling')=?"
        params = (ticket,)
        if target_path is not None:
            owner = ticket.partition(':')[0] + ':'
            lookup = ("target_path=? AND substr(json_extract(row_json, '$.compileSibling'), 1, ?)=? "
                      "AND json_extract(row_json, '$.compileAnswerDigest') != ?")
            params = (target_path, len(owner), owner, answer_digest)
        row = self._conn.execute(
            f'SELECT row_json, origin_key FROM card_generations WHERE {lookup} ORDER BY id DESC LIMIT 1',
            params).fetchone()
        if row is None:
            return None
        generation = json.loads(row['row_json'])
        result = {key: generation[key] for key in ('action', 'targetPath', 'sourceRevisions', 'sourceRefreshEventId')
                  if key in generation}
        # A replace generation without a publish origin was written with its verify row.
        if generation.get('reviewState') == 'queued' or (row['origin_key'] is None and result.get('action') == 'updated'):
            result['verifyQueued'] = True
        return result

    def backfill_checkpoint_bindings(self, cohort: list) -> list:
        """Find legacy binding keys for a cohort, paid answers before empty claims."""
        return [(row['binding_digest'], json.loads(row['binding'])) for row in self._conn.execute(
            "SELECT binding_digest, json_extract(state_json, '$.binding') AS binding "
            "FROM backfill_checkpoints WHERE CASE WHEN json_valid(state_json) THEN "
            "json_extract(state_json, '$.binding.cohort') END = ? "
            "ORDER BY image_blob IS NULL, updated_ns DESC, binding_digest",
            (_dumps(cohort),))]

    def put_backfill_checkpoint(self, binding_digest: str, state: dict, raw: bytes,
                                image: bytes | None = None, *, superseded=(), source_claim=None) -> None:
        """Insert or replace one checkpoint; state and answer change in one transaction."""
        with self._write_tx() as cur:
            _require_checkpoint_claim(cur, source_claim)
            cur.execute(
                'INSERT INTO backfill_checkpoints(binding_digest, state_json, raw_blob, image_blob, updated_ns) '
                'VALUES(?, ?, ?, ?, ?) ON CONFLICT(binding_digest) DO UPDATE SET state_json = excluded.state_json, '
                'raw_blob = excluded.raw_blob, image_blob = excluded.image_blob, updated_ns = excluded.updated_ns',
                (binding_digest, _dumps(state), raw, image, time.time_ns()),
            )
            if superseded:
                cur.executemany('DELETE FROM backfill_checkpoints WHERE binding_digest = ?',
                                ((old,) for old in superseded))

    def put_capacity_checkpoint(self, key, revision, payload, *, source_claim=None, legacy=False):
        """Store the paid answer under the current claim and adopt any older checkpoint atomically."""
        with self._write_tx() as cur:
            _require_checkpoint_claim(cur, source_claim)
            _write_progress(cur, CAPACITY_ANSWER_KIND, key, revision, payload, time.time_ns())
            if legacy:
                cur.execute('DELETE FROM backfill_checkpoints WHERE binding_digest=?', (key,))

    def delete_backfill_checkpoint(self, binding_digest: str) -> bool:
        with self._write_tx() as cur:
            cur.execute('DELETE FROM backfill_checkpoints WHERE binding_digest = ?', (binding_digest,))
            return cur.rowcount == 1
