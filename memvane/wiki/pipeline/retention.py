"""Bounded retention of ``wiki-pipeline.sqlite3`` rows.

The compile worker runs :func:`maintain` once per pass under ``.compile-run.lock``;
hooks never open the ledger. Every step deletes at most ``RETENTION_BATCH`` rows in
its own transaction, so an interrupted pass leaves only rows the next pass removes.

- ``audit_events``: per kind, rows older than the age limit or beyond the newest
  row count, whichever comes first (``AUDIT_RETENTION``).
- ``suppressions``: never by age (a missing row means another paid call). A row goes
  only when its source is proven gone; a newer body for the same source already
  replaces the row because ``(kind, key)`` is the primary key.
- ``card_generations``: the newest ``GENERATIONS_PER_CARD`` rows per card.
- ``cooldowns``: one row per key; rows that are no longer active go.
- Terminal queue rows, settled publishes, done dedup pairs and stale backfill
  checkpoints go after ``TERMINAL_RETENTION_NS``; a verify row that still
  supersedes an older queued row of its target stays.
"""
from __future__ import annotations

from contextlib import nullcontext

import json
import re
from pathlib import Path, PurePosixPath
import sqlite3
import time
from typing import Callable, Iterable

from memvane.kernel import cooldown as kernel_cooldown
from memvane.wiki.pipeline.decisions import supersession_proof_key
from memvane.wiki.pipeline.image_history import LINEAGE, TRANSITION, UPGRADE_CURSOR
from memvane.wiki.pipeline.review_recovery import RECOVERY, wait_superseded
from memvane.wiki.pipeline.review_reload import revisions_digest_of, verdict_row_from_job, write_review_suppression
from memvane.wiki.pipeline.types import (AUDIT_KINDS, AUDIT_RETENTION, CAPACITY_ANSWER_KIND,
                                         GENERATIONS_PER_CARD, PAID_ATTEMPT_KIND, PERMANENT_DELETION_KIND,
                                         PRESERVED_DISCARD_TEMP_KIND, SUPERSESSION_PROOF_KIND,
                                         RETENTION_BATCH, TERMINAL_RETENTION_NS,
                                         VACUUM_PAGES,
                                         VERIFY_PROOF_KIND, VERIFY_RECHECK_KIND, VERIFY_VERDICT_KIND)

SUPPRESSION_CURSOR = 'retention.suppressionCursor'
TERMINAL_JOB_STATES = ('done', 'dropped')
_DELETION_CURSOR = 'retention.permanentDeletionCursor'
_ABSENT_PROOF_CURSOR = 'retention.absentProofCursor'
_DELETION_BATCH = 16
_PROOF_RETENTION_BATCH = 64


_NOT_BLOCKED = ("(target_path IS NULL OR target_path NOT IN (SELECT value FROM json_each(?))) "
                "AND NOT EXISTS (SELECT 1 FROM suppressions AS d WHERE d.kind='discard_intent' "
                "AND d.key=target_path AND json_extract(d.payload_json, '$.state')='prepared')")


def _targets_arg(targets):
    return json.dumps(sorted(set(targets)))


def _converting(db):
    return db.execute('SELECT 1 FROM pipeline_meta WHERE key=?', (UPGRADE_CURSOR,)).fetchone() is not None


def _delete_ids(cur, table: str, column: str, select_sql: str, values: tuple) -> int:
    ids = [row[0] for row in cur.execute(select_sql, values).fetchall()]
    if not ids:
        return 0
    cur.execute(f'DELETE FROM {table} WHERE {column} IN ({",".join("?" for _ in ids)})', ids)
    return cur.rowcount


def _has_newer_settled_review(cur, target: str, created_ns: int, job_id: str,
                              pruning_ids: set[str]) -> bool:
    rows = cur.execute(
        "SELECT job_id, state, reason, payload_json FROM verify_jobs "
        "WHERE target_path = ? AND state IN ('done', 'dropped') "
        'AND (created_ns > ? OR (created_ns = ? AND job_id > ?)) '
        'ORDER BY created_ns DESC, job_id DESC',
        (target, created_ns, created_ns, job_id),
    ).fetchall()
    for row in rows:
        if row['job_id'] in pruning_ids:
            continue
        try:
            payload = json.loads(row['payload_json'])
        except ValueError:
            continue
        if verdict_row_from_job(target, row['state'], row['reason'], payload) is not None:
            return True
    return False


def _is_spent_wait(cur, row, proof, verdict):
    return bool(verdict.get('engineEnvironment') and verdict.get('verdict') is None
                and wait_superseded(cur, row, proof, verdict.get('publishOrigin')))


def _promote_pruned_verify_verdicts(cur, job_ids: list[str], now_ns: int) -> None:
    """Migrate revision-proven review verdicts to durable ``verify_verdict`` before 30d pruning."""
    if not job_ids:
        return
    pruning = set(job_ids)
    marks = ','.join('?' for _ in job_ids)
    rows = cur.execute(
        'SELECT job_id, target_path, state, reason, payload_json, created_ns '
        f'FROM verify_jobs WHERE job_id IN ({marks}) ORDER BY created_ns DESC, job_id DESC',
        job_ids,
    ).fetchall()
    seen: set[tuple[str, str, str | None]] = set()
    for row in rows:
        target = row['target_path']
        if not isinstance(target, str) or not target:
            continue
        try:
            payload = json.loads(row['payload_json'])
        except ValueError:
            continue
        promoted = verdict_row_from_job(target, row['state'], row['reason'], payload)
        if promoted is None or _is_spent_wait(cur, row, *promoted):
            continue
        proof, verdict_row = promoted
        identity = (target, proof, verdict_row.get('publishOrigin'))
        if identity in seen:
            continue
        seen.add(identity)
        existing = cur.execute('SELECT body_hash, payload_json FROM suppressions WHERE kind = ? AND key = ? LIMIT 1',
                               (VERIFY_VERDICT_KIND, target)).fetchone()
        if existing is not None:
            # Rule 1: preserve the exact input even when a different life owns the displayed slot.
            write_review_suppression(cur, target, proof, verdict_row, now_ns, protect_only=True)
            continue
        if _has_newer_settled_review(cur, target, row['created_ns'], row['job_id'], pruning):
            continue
        write_review_suppression(cur, target, proof, verdict_row, now_ns)


class RetentionMixin:
    def prune_audit(self, now_ns: int, budget: int = RETENTION_BATCH, *, blocked_targets=()) -> int:
        removed = 0
        with self._write_tx() as cur:
            if _converting(cur):
                return 0
            for kind in AUDIT_KINDS:
                age_ns, keep_rows = AUDIT_RETENTION.get(kind, AUDIT_RETENTION['default'])
                left = budget - removed
                if left <= 0:
                    break
                removed += _delete_ids(
                    cur, 'audit_events', 'id',
                    'SELECT id FROM audit_events WHERE kind = ? AND created_ns < ? AND ' + _NOT_BLOCKED + ' ORDER BY id LIMIT ?',
                    (kind, now_ns - age_ns, _targets_arg(blocked_targets), left))
                cutoff = cur.execute('SELECT id FROM audit_events WHERE kind = ? ORDER BY id DESC LIMIT 1 OFFSET ?',
                                     (kind, keep_rows)).fetchone()
                left = budget - removed
                if cutoff is not None and left > 0:
                    removed += _delete_ids(
                        cur, 'audit_events', 'id',
                        'SELECT id FROM audit_events WHERE kind = ? AND id <= ? AND ' + _NOT_BLOCKED + ' ORDER BY id LIMIT ?',
                        (kind, cutoff[0], _targets_arg(blocked_targets), left))
        return removed

    def prune_generations(self, budget: int = RETENTION_BATCH, *, blocked_targets=()) -> int:
        """Keep the newest rows of each card; separate live-write proof from replacement enqueues."""
        with self._write_tx() as cur:
            if _converting(cur):
                return 0
            return _delete_ids(
                cur, 'card_generations', 'id',
                'SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY '
                "COALESCE(target_path, 'k:' || canonical_key, 'h:' || source_hash, 'id:' || id), "
                "CASE WHEN origin_key LIKE 'publish:%' OR origin_key LIKE 'v1-manifest:%' THEN 1 ELSE 0 END "
                'ORDER BY id DESC) AS rank FROM card_generations WHERE ' + _NOT_BLOCKED +
                ') WHERE rank > ? ORDER BY id LIMIT ?',
                (_targets_arg(blocked_targets), GENERATIONS_PER_CARD, budget))

    def prune_inactive_cooldowns(self, now: float) -> int:
        """One row per key; an expired row (or one beyond the expiry ceiling) is never active."""
        with self._write_tx() as cur:
            rows = cur.execute('SELECT scope, key, until_ts FROM cooldowns').fetchall()
            gone = [(r['scope'], r['key']) for r in rows if not kernel_cooldown.expiry_active(r['until_ts'], now)]
            for scope, key in gone:
                cur.execute('DELETE FROM cooldowns WHERE scope = ? AND key = ?', (scope, key))
            return len(gone)

    def prune_terminal(self, now_ns: int, budget: int = RETENTION_BATCH, *, blocked_targets=()) -> dict:
        cutoff = now_ns - TERMINAL_RETENTION_NS
        marks = ','.join('?' for _ in TERMINAL_JOB_STATES)
        counts = {}
        with self._write_tx() as cur:
            if _converting(cur):
                return dict.fromkeys(('compileJobs', 'verifyJobs', 'publishTxns', 'dedupPairs', 'backfillCheckpoints'), 0)
            counts['compileJobs'] = _delete_ids(
                cur, 'compile_jobs', 'job_id',
                f'SELECT job_id FROM compile_jobs WHERE state IN ({marks}) AND updated_ns < ? '
                'ORDER BY updated_ns, job_id LIMIT ?', (*TERMINAL_JOB_STATES, cutoff, budget))
            # A newer row of any state supersedes an older queued row (verify_queue._NEWER).
            verify_ids = [
                row[0] for row in cur.execute(
                    f'SELECT job_id FROM verify_jobs AS v WHERE state IN ({marks}) AND updated_ns < ? '
                    f'AND {_NOT_BLOCKED} '
                    "AND NOT EXISTS (SELECT 1 FROM verify_jobs AS q WHERE q.state = 'queued' "
                    'AND q.target_path = v.target_path AND (q.created_ns < v.created_ns OR '
                    '(q.created_ns = v.created_ns AND q.job_id < v.job_id))) '
                    "AND NOT EXISTS (SELECT 1 FROM suppressions AS r WHERE r.kind='verify_recheck' "
                    "AND r.key=v.target_path AND json_extract(r.payload_json,'$.j1')=v.job_id "
                    "AND json_extract(r.payload_json,'$.state') IN ('queued','deferred')) "
                    'ORDER BY updated_ns, job_id LIMIT ?', (*TERMINAL_JOB_STATES, cutoff, _targets_arg(blocked_targets), budget)
                ).fetchall()
            ]
            _promote_pruned_verify_verdicts(cur, verify_ids, now_ns)
            if verify_ids:
                cur.execute(
                    f'DELETE FROM verify_jobs WHERE job_id IN ({",".join("?" for _ in verify_ids)})',
                    verify_ids,
                )
                counts['verifyJobs'] = cur.rowcount
            else:
                counts['verifyJobs'] = 0
            counts['publishTxns'] = _delete_ids(
                cur, 'publish_txns', 'tx_id',
                "SELECT tx_id FROM publish_txns WHERE state != 'publishing' AND updated_ns < ? "
                'ORDER BY updated_ns, tx_id LIMIT ?', (cutoff, budget))
            counts['dedupPairs'] = _delete_ids(
                cur, 'dedup_pairs', 'pair_key',
                "SELECT pair_key FROM dedup_pairs WHERE state = 'done' AND updated_ns < ? "
                'ORDER BY updated_ns, pair_key LIMIT ?', (cutoff, budget))
            counts['backfillCheckpoints'] = _delete_ids(
                cur, 'backfill_checkpoints', 'binding_digest',
                'SELECT b.binding_digest FROM backfill_checkpoints AS b WHERE b.updated_ns < ? '
                "AND CASE WHEN json_valid(b.state_json) THEN NOT EXISTS (SELECT 1 FROM compile_jobs AS owner "
                "WHERE owner.job_id=COALESCE(json_extract(b.state_json, '$.binding.sourceJobId'), "
                "json_extract(b.state_json, '$.sourceJobId')) "
                "AND owner.state IN ('queued','claimed','deferred')) "
                "AND NOT (b.image_blob IS NOT NULL "
                "AND json_extract(b.state_json, '$.binding.cohort[0]') = 'wiki-capacity' "
                "AND EXISTS (SELECT 1 FROM compile_jobs AS c "
                "WHERE c.state IN ('queued', 'claimed', 'deferred') "
                "AND c.source_collection = json_extract(b.state_json, '$.binding.cohort[1].source[0]') "
                "AND c.source_path = json_extract(b.state_json, '$.binding.cohort[1].source[1]') "
                "AND json_valid(c.payload_json) "
                "AND json_extract(c.payload_json, '$._processedContentRevision') = "
                "json_extract(b.state_json, '$.binding.cohort[2]') "
                "AND json_extract(c.payload_json, '$.selectedRoute') = "
                "json_extract(b.state_json, '$.binding.cohort[1].route'))) ELSE 0 END "
                'ORDER BY b.updated_ns, b.binding_digest LIMIT ?', (cutoff, budget))
        return counts

    def prune_capacity_answers(self, source_sha: Callable[[str], str | None], budget: int = RETENTION_BATCH) -> int:
        """Retire answers only after the source queue no longer references their revision."""
        with self._write_tx() as cur:
            rows = cur.execute(
                "SELECT s.key, s.body_hash, json_extract(s.payload_json, '$.scope.source[1]') AS path, "
                "COALESCE((SELECT MAX(CASE WHEN revision = s.body_hash THEN 2 ELSE 1 END) "
                "FROM (SELECT COALESCE(json_extract(c.payload_json, '$._processedContentRevision'), "
                "json_extract(c.payload_json, '$.contentRevision')) AS revision "
                "FROM compile_jobs AS c WHERE c.state IN ('queued', 'claimed', 'deferred') "
                "AND c.source_collection = json_extract(s.payload_json, '$.scope.source[0]') "
                "AND c.source_path = json_extract(s.payload_json, '$.scope.source[1]') "
                "AND json_extract(c.payload_json, '$.selectedRoute') = "
                "json_extract(s.payload_json, '$.scope.route') "
                "AND json_extract(c.payload_json, '$.initialBackfill') IS NULL "
                "AND COALESCE(json_extract(c.payload_json, '$.sourceDelete'), 0) != 1)), 0) AS reference "
                'FROM suppressions AS s WHERE s.kind = ? AND reference < 2 ORDER BY reference, s.key LIMIT ?',
                (CAPACITY_ANSWER_KIND, budget),
            ).fetchall()
            gone = []
            for row in rows:
                if row['reference'] == 1:
                    # Active jobs read the source again. Their queued observation
                    # can be absent or stale in either direction.
                    current = source_sha(row['path'])
                    if current is None or current == row['body_hash']:
                        continue
                gone.append((CAPACITY_ANSWER_KIND, row['key']))
            cur.executemany('DELETE FROM suppressions WHERE kind = ? AND key = ?', gone)
            return len(gone)

    def suppression_batch(self, budget: int = RETENTION_BATCH) -> list[dict]:
        """The next rows after the stored cursor; an empty or short page wraps the cursor."""
        raw = self.meta_get(SUPPRESSION_CURSOR)
        try:
            kind, key = json.loads(raw) if raw else ('', '')
        except (TypeError, ValueError):
            kind, key = '', ''
        rows = self._conn.execute(
            'SELECT kind, key, updated_ns, body_hash, payload_json FROM suppressions '
            'WHERE kind > ? OR (kind = ? AND key > ?) '
            'ORDER BY kind, key LIMIT ?', (kind, kind, key, budget)).fetchall()
        return [{'kind': r['kind'], 'key': r['key'], 'updatedNs': r['updated_ns'],
                 'bodyHash': r['body_hash'], 'payloadJson': r['payload_json']} for r in rows]

    def prune_suppressions(self, batch: list[dict], gone: list[dict], budget: int = RETENTION_BATCH,
                           *, cursor_key=SUPPRESSION_CURSOR, scope_path=False, progress_key=None) -> int:
        """Delete ``gone`` rows unless rewritten since the batch was read; advance the cursor."""
        removed = 0
        with self._write_tx() as cur:
            for item in gone:
                if scope_path and cur.execute(
                        "SELECT 1 FROM compile_jobs WHERE state IN ('queued','claimed') "
                        "AND json_extract(payload_json, '$.source.path')=? LIMIT 1",
                        (item['source']['path'],)).fetchone():
                    continue
                cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ? AND updated_ns = ? '
                            'AND body_hash = ? AND payload_json = ?',
                            (item['kind'], item['key'], item['updatedNs'], item['bodyHash'], item['payloadJson']))
                removed += cur.rowcount
            last = '' if len(batch) < budget else (
                batch[-1]['key'] if scope_path else json.dumps([batch[-1]['kind'], batch[-1]['key']]))
            cur.execute('INSERT INTO pipeline_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET '
                        'value = excluded.value', (cursor_key, last))
            if progress_key is not None:
                self._write_meta(cur, progress_key, '{}')
        return removed

    def prune_absent_progress(self, prove_target, *, now=None):
        """Collect old proofs whose recorded card targets are all provably absent."""
        cutoff = int((time.time() if now is None else now()) * 10**9) - TERMINAL_RETENTION_NS
        cursor = self.meta_get(_ABSENT_PROOF_CURSOR)
        after_kind, after_key = json.loads(cursor) if cursor else ('', '')
        rows = self._conn.execute(
            'SELECT kind,key,updated_ns,body_hash,payload_json FROM suppressions WHERE kind IN (?,?,?,?,?) '
            'AND updated_ns<=? AND (kind>? OR (kind=? AND key>?)) ORDER BY kind,key LIMIT ?',
            (VERIFY_VERDICT_KIND, VERIFY_PROOF_KIND, 'supersession', SUPERSESSION_PROOF_KIND, VERIFY_RECHECK_KIND,
             cutoff, after_kind, after_kind, after_key, _DELETION_BATCH))
        batch, gone = [], []
        for row in rows:
            kind, key = row['kind'], row['key']
            item = {'kind': kind, 'key': key, 'updatedNs': row['updated_ns'],
                    'bodyHash': row['body_hash'], 'payloadJson': row['payload_json']}
            batch.append(item)
            try:
                if kind == VERIFY_VERDICT_KIND:
                    targets = [key]
                elif kind == VERIFY_PROOF_KIND:
                    targets = [json.loads(key)[0]]
                elif kind == VERIFY_RECHECK_KIND:
                    state = json.loads(row['payload_json']).get('state')
                    targets = [key] if state in ('settled', 'stopped', 'regeneration_stopped', 'regenerated') else None
                else:
                    payload = json.loads(row['payload_json'])
                    targets = payload.get('written') if payload.get('outcome') != 'pending' else None
                if targets and all(isinstance(target, str) and prove_target(target) for target in targets):
                    gone.append(item)
            except (IndexError, KeyError, ValueError, TypeError):
                continue
        if not batch and not cursor:
            return 0
        return self.prune_suppressions(batch, gone, _DELETION_BATCH, cursor_key=_ABSENT_PROOF_CURSOR)

    def has_permanent_deletion_receipts(self) -> bool:
        return self._conn.execute("SELECT 1 FROM suppressions WHERE kind=? "
                                  "AND json_extract(payload_json, '$.settled') IS NULL LIMIT 1",
                                  (PERMANENT_DELETION_KIND,)).fetchone() is not None

    def permanent_deletion_candidate(self, root, wiki_root, retirement, revisions):
        target = retirement['path']
        status = self.card_recovery_state(root, wiki_root, target)
        image, generation = status['cardImage'] or {}, status['generation'] or {}
        digest = revisions_digest_of(revisions)
        origin = generation.get('originKey', '')
        if (not digest or not origin.startswith('publish:')
                or generation.get('sourceRevisionsDigest') != digest or not generation.get('cardSha256')
                or status['currentSha256'] is not None or any(status['openIntents'].values())
                or image.get('bodyHash') != retirement['cardSha']):
            return None
        return {'targetPath': target, 'cardSha': retirement['cardSha'], 'retirement': retirement,
                'publishOrigin': origin, 'image': image, 'generatedSha': generation['cardSha256'],
                'revisionsDigest': digest, 'revisions': revisions}

    def record_permanent_deletions(self, receipts) -> None:
        """Record bytes removed by the sealed trash writer after directory fsync."""
        now_ns = time.time_ns()
        with self._write_tx() as cur:
            cur.executemany(
                'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
                'ON CONFLICT(kind, key) DO NOTHING',
                [(PERMANENT_DELETION_KIND, digest, item['cardSha'], json.dumps(item, sort_keys=True), now_ns)
                 for digest, item in receipts.items()])

    def collect_permanent_deletions(self, prove_absence, *, now=None) -> int:
        """Rotate through mature receipts. The caller proves absence under card and mutation locks."""
        now_ns = int((time.time() if now is None else now()) * 10**9)
        after = self.meta_get(_DELETION_CURSOR) or ''
        rows = self._conn.execute(
            'SELECT * FROM suppressions WHERE kind=? AND key>? AND updated_ns<=? '
            "AND json_extract(payload_json, '$.settled') IS NULL ORDER BY key LIMIT ?",
            (PERMANENT_DELETION_KIND, after, now_ns - TERMINAL_RETENTION_NS, _DELETION_BATCH)
        ).fetchall()
        removed = 0
        for receipt in rows:
            item = json.loads(receipt['payload_json'])
            proven, blocked = prove_absence(receipt['key'], item)
            if proven:
                removed += self._settle_permanent_deletion(receipt, item)
            elif blocked is not None and blocked != item.get('absenceBlocked'):
                # Rule 3: if this hint is lost, the unsettled receipt can be checked again.
                with self._write_tx() as cur:
                    cur.execute('UPDATE suppressions SET payload_json=? WHERE kind=? AND key=? AND payload_json=?',
                                (json.dumps({**item, 'absenceBlocked': blocked}, sort_keys=True),
                                 PERMANENT_DELETION_KIND, receipt['key'], receipt['payload_json']))
        self.meta_set(_DELETION_CURSOR, rows[-1]['key'] if len(rows) == _DELETION_BATCH else '')
        return removed

    def _settle_permanent_deletion(self, receipt, item) -> int:
        target, origin = item['targetPath'], item['publishOrigin']
        with self._write_tx() as cur:
            current = cur.execute('SELECT * FROM suppressions WHERE kind=? AND key=?',
                                  (PERMANENT_DELETION_KIND, receipt['key'])).fetchone()
            if tuple(current or ()) != tuple(receipt):
                return 0
            # A terminal row that is still retained could recreate a verdict at promotion.
            if cur.execute('SELECT 1 FROM verify_jobs WHERE target_path=? LIMIT 1', (target,)).fetchone():
                return 0
            cur.execute("DELETE FROM suppressions WHERE (kind=? AND key=? AND json_extract(payload_json,'$.originKey')=?) "
                        "OR (kind=? AND json_extract(payload_json,'$.targetPath')=? "
                        "AND json_extract(payload_json,'$.originKey')=?) "
                        "OR (kind=? AND json_extract(key,'$[0]')=? AND json_extract(key,'$[1]')=?)",
                        (LINEAGE, target, origin, TRANSITION, target, origin, RECOVERY, target, origin))
            candidates = cur.execute(
                "SELECT * FROM suppressions WHERE (kind=? AND key=?) OR "
                "(kind=? AND json_valid(key) AND json_extract(key, '$[0]')=? "
                "AND json_extract(key, '$[1]')=?)",
                (VERIFY_VERDICT_KIND, target, VERIFY_PROOF_KIND, target, origin)).fetchall()
            protected = {row['body_hash'] for row in candidates if row['kind'] == VERIFY_PROOF_KIND}
            removed = 0
            for row in candidates:
                payload = json.loads(row['payload_json'])
                bound = payload.get('publishOrigin')
                # A successful stamp can replace the canonical payload after
                # moving the live image away from the generated bytes.
                same_publication = bound == origin or (bound is None and row['kind'] == VERIFY_VERDICT_KIND
                                                       and row['body_hash'] in protected)
                if (same_publication
                        and payload.get('cardSha256') in (item['cardSha'], item['generatedSha'])
                        and payload.get('sourceRevisionsDigest') == item['revisionsDigest']):
                    removed += self._delete_permanent_proof(cur, receipt, row)
            source_revisions = item['revisions'] if item['retirement']['reason'] == 'source_deleted' else ()
            for revision in source_revisions:
                path, sha = revision['path'], revision['sha256']
                key = supersession_proof_key(path, sha, revision)
                for kind, key in (('supersession', path), (SUPERSESSION_PROOF_KIND, key)):
                    row = cur.execute('SELECT * FROM suppressions WHERE kind=? AND key=? AND body_hash=?',
                                      (kind, key, sha)).fetchone()
                    if row is None:
                        continue
                    payload = json.loads(row['payload_json'])
                    if (payload.get('collection') == revision['collection'] and payload.get('size') == revision['size']
                            and payload.get('outcome') != 'pending'):
                        removed += self._delete_permanent_proof(cur, receipt, row)
            cur.execute('UPDATE suppressions SET payload_json=? WHERE kind=? AND key=?',
                        (json.dumps({**item, 'settled': True}, sort_keys=True), PERMANENT_DELETION_KIND, receipt['key']))
            return removed

    @staticmethod
    def _delete_permanent_proof(cur, receipt, row) -> int:
        if row['updated_ns'] > receipt['updated_ns']:
            return 0
        return cur.execute('DELETE FROM suppressions WHERE kind=? AND key=? AND updated_ns=? AND body_hash=? '
                           'AND payload_json=?', (row['kind'], row['key'], row['updated_ns'],
                                                   row['body_hash'], row['payload_json'])).rowcount

    def reclaim_space(self) -> str:
        """Convert a database created without incremental auto-vacuum once, then free pages."""
        if self._conn.execute('PRAGMA auto_vacuum').fetchone()[0] != 2:
            self._conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
            self._conn.execute('VACUUM')
            return 'converted'
        self._conn.execute(f'PRAGMA incremental_vacuum({int(VACUUM_PAGES)})').fetchall()
        return 'incremental'


def _relative(value) -> PurePosixPath | None:
    if not isinstance(value, str) or not value or '\x00' in value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ('', '.', '..') for part in path.parts):
        return None
    return path


def _absent(base: Path, rel: PurePosixPath) -> bool | None:
    """True only when the path is proven missing; any other failure is unknown."""
    try:
        (base / rel).lstat()
        return False
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return None


def _dedup_gone(key: str, wiki_root: Path | None) -> bool:
    pages = key.split('\n')
    if wiki_root is None or len(pages) != 2:
        return False
    rels = [_relative(page) for page in pages]
    return all(rel is not None for rel in rels) and any(_absent(wiki_root, rel) is True for rel in rels)


def source_gone(kind: str, key: str, *, wiki_root: Path | None,
                source_roots: tuple[Path, ...]) -> bool:
    """A suppression's source is gone only on proof; unknown keeps the row."""
    if kind == 'verify':
        rel = _relative(key)
        return bool(rel and source_roots and all(_absent(base, rel) is True for base in source_roots))
    if kind == 'dedup':
        return _dedup_gone(key, wiki_root)
    if kind == PRESERVED_DISCARD_TEMP_KIND:
        rel = _relative(key)
        return wiki_root is not None and rel is not None and _absent(wiki_root, rel) is True
    return False


_PAID_JOB = re.compile(r'^(compile|verify):([0-9a-f]{32}):')


def _current_file_sha(path, root):
    from memvane.wiki.pipeline.publish import _sha256_file

    try:
        if not path.is_relative_to(root) or path.resolve(strict=True) != path or path.stat().st_size > 5_000_000:
            return None
        return _sha256_file(path)
    except (OSError, ValueError):
        return None


def _obsolete_supersession(store, item, raw, relative, project_root, wiki_root, source_roots):
    canonical = store.get_suppression('supersession', raw)
    if not canonical or canonical['bodyHash'] == item['bodyHash'] or canonical['payload'].get('outcome') == 'pending':
        return False
    path = project_root / relative
    if not any(path.is_relative_to(base) for base in source_roots):
        return False
    observed = _current_file_sha(path, project_root)
    original = json.loads(item['payloadJson'])
    written = original.get('written') or []
    latest = canonical['payload'].get('written') or []
    return (bool(written) and set(written).issubset(set(latest))
            and wiki_root is not None and all(
                _current_file_sha(project_root / name, wiki_root) is not None for name in written)
            and observed is not None and observed[1] == canonical['bodyHash'])



def _obsolete_progress(store, item, cutoff, project_root, wiki_root, source_roots, blocked_targets):
    """Old proof must be superseded by observed evidence or belong to a closed job."""
    if item['updatedNs'] > cutoff:
        return False
    kind, key = item['kind'], item['key']
    if kind == PAID_ATTEMPT_KIND:
        match = _PAID_JOB.match(key)
        if not match:
            return False
        table = 'compile_jobs' if match[1] == 'compile' else 'verify_jobs'
        record = store._conn.execute(f'SELECT state FROM {table} WHERE job_id=?', (match[2],)).fetchone()
        # A closed review is judged by its receipts, so they live as long as its row.
        return record is None or (match[1] == 'compile' and record['state'] in TERMINAL_JOB_STATES)
    if kind not in (VERIFY_PROOF_KIND, SUPERSESSION_PROOF_KIND) or project_root is None:
        return False
    try:
        coordinates = json.loads(key)
        raw = coordinates[0]
        relative = _relative(raw)
        if relative is None or raw in blocked_targets or relative.as_posix() != raw:
            return False
        if kind == SUPERSESSION_PROOF_KIND:
            return _obsolete_supersession(store, item, raw, relative, project_root, wiki_root, source_roots)
        if len(coordinates) != 3 or wiki_root is None:
            return False
        current = store.card_recovery_state(project_root, wiki_root, raw)
        latest, image = current['generation'] or {}, current['cardImage'] or {}
        return (not any(current['openIntents'].values()) and current['currentSha256'] is not None
                and image.get('bodyHash') == current['currentSha256']
                and image.get('payload') == {'inode': current['currentInode']}
                and not any(g['originKey'] == coordinates[1] for g in store.generation_records([raw]))
                and latest.get('createdNs', 0) > item['updatedNs']
                and not store._conn.execute("SELECT 1 FROM verify_jobs WHERE target_path=? "
                                            "AND state IN ('queued','claimed','deferred') LIMIT 1",
                                            (raw,)).fetchone())
    except (IndexError, KeyError, OSError, TypeError, ValueError):
        return False


def maintain(store, *, wiki_root: Path | None, source_roots: Iterable[Path],
             now: Callable[[], float] = time.time, blocked_targets=(), project_root=None) -> dict:
    """Run every retention step once; a failing step stops the pass (the next pass retries)."""
    roots = tuple(Path(item) for item in source_roots)
    report: dict = {}
    try:
        if _converting(store._conn):
            return {'stopped': 'upgrade_conversion_pending'}
        current = now()
        now_ns = int(current * 10**9)
        report['audit'] = store.prune_audit(now_ns, blocked_targets=blocked_targets)
        report['generations'] = store.prune_generations(blocked_targets=blocked_targets)
        report['cooldowns'] = store.prune_inactive_cooldowns(current)
        report['terminal'] = store.prune_terminal(now_ns, blocked_targets=blocked_targets)
        report['refreshes'] = store.prune_refreshes()
        from memvane.wiki.pipeline.publish import _card_locks

        project = Path(project_root) if project_root is not None else None
        cutoff = now_ns - TERMINAL_RETENTION_NS
        with _card_locks(project) if project is not None else nullcontext():
            batch = store.suppression_batch(_PROOF_RETENTION_BATCH)
            gone = [item for item in batch
                    if source_gone(item['kind'], item['key'], wiki_root=wiki_root, source_roots=roots)
                    or _obsolete_progress(store, item, cutoff, project, wiki_root, roots, blocked_targets)]
            report['suppressions'] = store.prune_suppressions(batch, gone, _PROOF_RETENTION_BATCH)
        if project is not None:
            from memvane.wiki.pipeline.source_receipt_retention import collect
            # Outside the card locks: it reads Git and the ledger only, and its CAS deletes skip
            # paths with an open job, so a card writer never waits on its Git budget.
            report['receiptRetention'] = collect(store, project, source_roots=roots)
        report['vacuum'] = store.reclaim_space()
    except (OSError, ValueError, sqlite3.Error) as exc:
        report['stopped'] = type(exc).__name__
    return report
