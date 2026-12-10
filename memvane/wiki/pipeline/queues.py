"""Source and verify job queues of ``wiki-pipeline.sqlite3``.

A worker claims every queued row of a queue at once and later returns the
rows it did not finish; the returned rows go back ahead of anything queued
meanwhile, exactly like rewriting the head of the former JSONL queue file.
Mixed into :class:`memvane.wiki.pipeline.store.PipelineStore`.
"""
from __future__ import annotations

from collections import defaultdict, deque
import json
import time
import uuid

from memvane.wiki.pipeline.decisions import insert_generation
from memvane.wiki.pipeline.types import PipelineError

QUEUES = {'source': 'compile_jobs', 'verify': 'verify_jobs'}
MAX_ATTEMPTS = 3


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _source_return_key(payload):
    # An engine fallback receipt advances the same source operation.
    return _dumps({key: value for key, value in payload.items() if key != '_fallbackAttempts'})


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


class JobQueueMixin:
    def _prepare_source_queue(self, db, *, upgrade: bool = False) -> None:
        columns = {row['name'] for row in db.execute('PRAGMA table_info(compile_jobs)')}
        if upgrade and columns and 'queue_position_ns' not in columns:
            # Released writers name their insert columns and leave the position unset.
            db.execute('ALTER TABLE compile_jobs ADD COLUMN queue_position_ns INTEGER')
            columns.add('queue_position_ns')
        self._source_queue_has_position = 'queue_position_ns' in columns

    def _queue_position(self, queue: str) -> str:
        if queue == 'source' and self._source_queue_has_position:
            return 'COALESCE(queue_position_ns, created_ns)'
        return 'created_ns'

    def _insert_job(self, cur, queue: str, payload: dict, created_ns: int, *, pending_blob=None,
                    reason: str | None = None, queue_position_ns: int | None = None) -> str:
        names, values = _columns(queue, payload)
        if queue_position_ns is not None:
            names.append('queue_position_ns')
            values.append(queue_position_ns)
        job_id = uuid.uuid4().hex
        extra = ['pending_blob'] if queue == 'verify' else []
        cur.execute(
            f'INSERT INTO {_table(queue)}(job_id, {", ".join(names + extra)}, payload_json, state, reason, '
            f'created_ns, updated_ns) VALUES(?, {", ".join("?" for _ in names + extra)}, ?, ?, ?, ?, ?)',
            (job_id, *values, *([pending_blob] if extra else []), _dumps(payload), 'queued', reason,
             created_ns, created_ns),
        )
        return job_id

    def queued_jobs(self, queue: str, *, states: tuple[str, ...] = ('queued',)) -> list[dict]:
        """``{'jobId', 'payload', 'state'}`` in queue order."""
        marks = ','.join('?' for _ in states)
        position = self._queue_position(queue)
        rows = self._conn.execute(
            f'SELECT job_id, payload_json, state FROM {_table(queue)} WHERE state IN ({marks}) '
            f'ORDER BY {position}, job_id', states,
        ).fetchall()
        return [{'jobId': r['job_id'], 'payload': json.loads(r['payload_json']), 'state': r['state']}
                for r in rows]

    def plan_jobs(self, queue: str, planner):
        """Run ``planner(queued_rows) -> (delete_ids, new_items, result)`` in one transaction.

        A new item is a payload (appended) or ``(payload, anchor_job_id)``: it takes the
        queue position of that deleted row, as a rewritten line kept its place in the file.
        """
        table = _table(queue)
        position = self._queue_position(queue)
        with self._write_tx() as cur:
            rows = cur.execute(
                f"SELECT job_id, payload_json, created_ns, {position} AS position_ns FROM {table} "
                "WHERE state = 'queued' ORDER BY position_ns, job_id"
            ).fetchall()
            positions = {row['job_id']: row for row in rows}
            delete_ids, items, result = planner(
                [{'jobId': r['job_id'], 'payload': json.loads(r['payload_json'])} for r in rows])
            for job_id in delete_ids:
                cur.execute(f"DELETE FROM {table} WHERE job_id = ? AND state = 'queued'", (job_id,))
            now = time.time_ns()
            for index, item in enumerate(items):
                payload, anchor = item if isinstance(item, tuple) else (item, None)
                previous = positions.get(anchor)
                if previous is None:
                    self._insert_job(cur, queue, payload, now + index)
                else:
                    queue_position = previous['position_ns'] if queue == 'source' else None
                    self._insert_job(cur, queue, payload, previous['created_ns'], queue_position_ns=queue_position)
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

    def claim_jobs(self, queue: str, claim_pid: int, claim_token: str) -> list[dict]:
        """Claim every queued row; returns ``{'jobId', 'payload'}`` in queue order."""
        table = _table(queue)
        position = self._queue_position(queue)
        now = time.time_ns()
        with self._write_tx() as cur:
            rows = cur.execute(
                f"SELECT job_id, payload_json FROM {table} WHERE state = 'queued' ORDER BY {position}, job_id"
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
        position = self._queue_position(queue)
        with self._write_tx() as cur:
            original = cur.execute(
                f'SELECT job_id, payload_json, {position} AS position_ns FROM {table} WHERE claim_token = ? '
                'ORDER BY position_ns, job_id', (claim_token,),
            ).fetchall()
            unchanged_sources = _source_claim_ids(original, source_ids) if queue == 'source' else {}
            now = time.time_ns()
            base = original[0]['position_ns'] if original else now
            for index, (payload, job_id) in enumerate(zip(remaining, source_ids)):
                if job_id is None and unchanged_sources:
                    same_rows = unchanged_sources.get(_source_return_key(payload))
                    if same_rows:
                        job_id = same_rows.popleft()
                if job_id is not None:
                    # Keep the job ID and enqueue time used by paid admission.
                    # Returned rows take their positions from the remaining list.
                    names, values = _columns('source', payload)
                    fields = ', '.join(f'{name}=?' for name in names)
                    cur.execute("UPDATE compile_jobs SET state='queued', claim_pid=NULL, claim_token=NULL, "
                                f'attempt_count=0, payload_json=?, queue_position_ns=?, updated_ns=?, {fields} '
                                'WHERE job_id=?',
                                (_dumps(payload), base + index, now, *values, job_id))
                else:
                    blob = pending_blobs[index] if pending_blobs is not None else None
                    self._insert_job(cur, queue, payload, base + index, pending_blob=blob)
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
        table = _table(queue)
        now = time.time_ns()
        requeued, exhausted = 0, []
        with self._write_tx() as cur:
            rows = cur.execute(
                f"SELECT job_id, claim_pid, attempt_count, payload_json FROM {table} WHERE state = 'claimed'"
            ).fetchall()
            for row in rows:
                if is_alive(row['claim_pid']):
                    continue
                if row['attempt_count'] > max_attempts:
                    exhausted.append({'jobId': row['job_id'], 'payload': json.loads(row['payload_json']),
                                      'attempts': row['attempt_count']})
                    continue
                cur.execute(f"UPDATE {table} SET state = 'queued', claim_pid = NULL, claim_token = NULL, "
                            'updated_ns = ? WHERE job_id = ?', (now, row['job_id']))
                requeued += 1
        return {'requeued': requeued, 'exhausted': exhausted}

    def drop_jobs(self, queue: str, job_ids: list[str], reason: str) -> int:
        table = _table(queue)
        now = time.time_ns()
        with self._write_tx() as cur:
            dropped = 0
            for job_id in job_ids:
                blob = ', pending_blob = NULL' if queue == 'verify' else ''
                cur.execute(f"UPDATE {table} SET state = 'dropped', reason = ?, claim_pid = NULL, "
                            f'claim_token = NULL{blob}, updated_ns = ? WHERE job_id = ?', (reason, now, job_id))
                dropped += cur.rowcount
        return dropped
