"""Decision ledgers of ``wiki-pipeline.sqlite3``: generated-card history, paid-call
suppressions and the dedup pair queue, plus the one-time 1.x import.

Mixed into :class:`memvane.wiki.pipeline.store.PipelineStore`, which supplies
``_conn`` and ``_write_tx``.
"""
from __future__ import annotations

import json
import time

from memvane.wiki.pipeline.review_reload import (_canonical_revisions, _generation_entry,
                                                 proof_digest_of)
from memvane.wiki.pipeline.types import (CARD_IMAGE_KIND, DEDUP_STATES, DISCARD_IMAGE_LINK_KIND,
                                         SUPPRESSION_KINDS, UNOWNED_CARD_KIND, VERIFY_VERDICT_KIND,
                                         PipelineError)
from memvane.wiki.pipeline.verify_queue import IN_TARGET_LIST, target_list_param


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _loads(raw: str | None, default: object = None) -> object:
    if not raw:
        return default
    return json.loads(raw)


def insert_generation(cur, row: dict, origin_key: str | None, now: int) -> int:
    """Append one generated-card history row inside the caller's transaction.

    Returns 1 when inserted, 0 when ``origin_key`` was already present.
    """
    def text(name):
        value = row.get(name)
        return value if isinstance(value, str) and value else None
    cur.execute(
        'INSERT OR IGNORE INTO card_generations(target_path, source_hash, canonical_key, explicit, '
        'action, row_json, origin_key, created_ns) VALUES(?, ?, ?, ?, ?, ?, ?, ?)',
        (text('targetPath'), text('sourceHash'), text('canonicalKey'),
         1 if row.get('targetResolution') == 'explicit' else 0, text('action'),
         _dumps(row), origin_key, now),
    )
    return cur.rowcount


def _release_card_image(db, target, inode, digest, *, exclude='', require_creation=False):
    """Compare the retained chain. Missing evidence is inconclusive."""
    rows = db.execute(
        'SELECT state, temp_ino, temp_sha, expected_target_sha FROM publish_txns '
        "WHERE target_path = ? AND state IN ('published', 'published_user_edited') "
        'AND tx_id != ? ORDER BY updated_ns DESC, tx_id DESC', (target, exclude),
    )
    found = False
    for row in rows:
        if row['state'] == 'published' and row['temp_sha'] == row['expected_target_sha']:
            # A same-content publish discarded its temp without moving it into place.
            continue
        if (row['state'] != 'published' or row['temp_sha'] != digest
                or (not found and row['temp_ino'] != inode)):
            return False
        found = True
        digest = row['expected_target_sha']
        if digest is None:
            return True
    return True if found and not require_creation else None


def _discard_image_link_matches(previous, link, predecessor: int, expected: str) -> bool:
    """True when an ambiguous-discard settlement linked ``previous`` (S) to live ``(predecessor, expected)`` (D)."""
    if previous is None or link is None:
        return False
    payload = _loads(link['payload_json'])
    if not isinstance(payload, dict):
        return False
    return (
        previous['body_hash'] == payload.get('fromSha')
        and _loads(previous['payload_json']) == {'inode': payload.get('fromInode')}
        and link['body_hash'] == expected == payload.get('toSha')
        and predecessor == payload.get('toInode')
    )


def remember_card_image(cur, image: tuple[str, int | None], publish, now: int) -> None:
    """Carry ownership or a confirmed mismatch across a successful publish."""
    # Accepted boundary (R15-C1): if an older release replaces the card after an official downgrade
    # following ambiguous discard settlement, ownership continuity does not carry across that replace
    # and the card does not retire on subsequent source deletion.
    key, predecessor = image
    expected = publish['expected_target_sha']
    if expected is None:
        # Only an actual new creation can replace a known unowned card at this path.
        cur.execute('DELETE FROM suppressions WHERE kind IN (?, ?) AND key = ?',
                    (UNOWNED_CARD_KIND, DISCARD_IMAGE_LINK_KIND, key))
    else:
        if predecessor is None:
            return
        rows = {row['kind']: row for row in cur.execute(
            'SELECT kind, body_hash, payload_json FROM suppressions WHERE key = ? AND kind IN (?, ?, ?)',
            (key, CARD_IMAGE_KIND, UNOWNED_CARD_KIND, DISCARD_IMAGE_LINK_KIND),
        )}
        if UNOWNED_CARD_KIND in rows:
            return
        previous = rows.get(CARD_IMAGE_KIND)
        if previous is not None:
            direct_ok = (previous['body_hash'] == expected
                         and _loads(previous['payload_json']) == {'inode': predecessor})
            if not direct_ok and not _discard_image_link_matches(
                    previous, rows.get(DISCARD_IMAGE_LINK_KIND), predecessor, expected):
                return
        else:
            evidence = _release_card_image(cur, publish['target_path'], predecessor, expected,
                                           exclude=publish['tx_id'], require_creation=True)
            if evidence is False:
                cur.execute('INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) '
                            'VALUES(?, ?, ?, ?, ?)', (UNOWNED_CARD_KIND, key, expected, '{}', now))
            if evidence is not True:
                return
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
        'ON CONFLICT(kind, key) DO UPDATE SET body_hash = excluded.body_hash, '
        'payload_json = excluded.payload_json, updated_ns = excluded.updated_ns',
        (CARD_IMAGE_KIND, key, publish['temp_sha'], _dumps({'inode': publish['temp_ino']}), now),
    )
    cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?', (DISCARD_IMAGE_LINK_KIND, key))


def _unpack_v1_review(item: dict) -> tuple[dict, bytes | None, str | None]:
    if isinstance(item, dict) and item.get('_v1Import') is True:
        return item['payload'], item.get('pendingBlob'), item.get('reason')
    return item, None, None


def _v1_review_already_tracked(cur, payload: dict, *, check_settled: bool) -> bool:
    target = payload['targetPath']
    if cur.execute("SELECT 1 FROM verify_jobs WHERE target_path = ? AND state IN ('queued', 'claimed', 'deferred')",
                   (target,)).fetchone():
        return True
    if not check_settled:
        return False
    kind = payload.get('kind', 'review')
    sha = payload.get('expectedTargetHash')
    wanted = _canonical_revisions(payload.get('sourceRevisions'))
    if kind == 'review':
        proof = proof_digest_of(sha, payload.get('sourceRevisions'))
        if proof and cur.execute(
                'SELECT 1 FROM suppressions WHERE kind = ? AND key = ? AND body_hash = ? LIMIT 1',
                (VERIFY_VERDICT_KIND, target, proof)).fetchone():
            return True
    for row in cur.execute("SELECT payload_json FROM verify_jobs WHERE target_path = ? AND state IN ('done', 'dropped')",
                           (target,)):
        try:
            existing = json.loads(row['payload_json'])
        except ValueError:
            continue
        if (isinstance(existing, dict) and existing.get('kind', 'review') == kind
                and existing.get('expectedTargetHash') == sha):
            existing_revs = _canonical_revisions(existing.get('sourceRevisions'))
            if wanted is None or existing_revs is None or existing_revs == wanted:
                return True
    return False


def _upsert_v1_suppression(cur, kind: str, item: dict, now: int, *, insert_only: bool) -> int:
    if insert_only:
        cur.execute(
            'INSERT OR IGNORE INTO suppressions(kind, key, body_hash, payload_json, updated_ns) '
            'VALUES(?, ?, ?, ?, ?)',
            (kind, item['key'], item['bodyHash'], _dumps(item['row']), now),
        )
        return cur.rowcount
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) '
        'VALUES(?, ?, ?, ?, ?) ON CONFLICT(kind, key) DO UPDATE SET '
        'body_hash = excluded.body_hash, payload_json = excluded.payload_json, '
        'updated_ns = excluded.updated_ns',
        (kind, item['key'], item['bodyHash'], _dumps(item['row']), now),
    )
    return 1


class DecisionLedgerMixin:
    def release_card_image_matches(self, target, inode, digest, *, require_creation=False) -> bool | None:
        return _release_card_image(self._conn, target, inode, digest, require_creation=require_creation)

    def pending_supersessions(self, after, limit):
        rows = self._conn.execute(
            "SELECT key, body_hash, payload_json FROM suppressions WHERE kind = 'supersession' "
            "AND key > ? AND json_extract(payload_json, '$.outcome') = 'pending' ORDER BY key LIMIT ?",
            (after, limit),
        )
        return [(row['key'], row['body_hash'], _loads(row['payload_json'])) for row in rows]

    def pending_supersession_work(self):
        return self._conn.execute(
            "SELECT COALESCE(SUM(MAX(1, COALESCE(json_extract(payload_json, '$.wouldRetire'), 1))), 0) "
            "FROM suppressions WHERE kind = 'supersession' "
            "AND json_extract(payload_json, '$.outcome') = 'pending'"
        ).fetchone()[0]

    def import_v1_ledgers(self, manifest: list[tuple[str, dict]], verify_skips: list[dict],
                          dedup_skips: list[dict], marker: str, *, reviews: list[dict] = (),
                          verdicts: list[dict] = (),
                          extra_markers: tuple[str, ...] = ()) -> dict:
        """Import the 1.x decision ledgers and set ``marker`` in one transaction.

        ``manifest`` items are ``(origin_key, row)``; a repeated origin key is ignored, so a
        rerun after a crash before the commit imports the same rows exactly once.
        ``reviews`` are unfinished 1.x verify rows (``kind: review`` or ``kind: replace``
        with ``pendingBlob``) queued with the marker; a target that already has an open row
        keeps that row instead. When ``marker`` is already present (e.g. a restart with
        leftover 1.x files still on disk), missing manifest/review/verdict items are
        reconciled idempotently without duplicating open or settled work.
        """
        counts = {'generations': 0, 'verifySuppressions': 0, 'dedupSuppressions': 0,
                  'reviews': 0, 'verdicts': 0}
        now = time.time_ns()
        with self._write_tx() as cur:
            already = cur.execute('SELECT 1 FROM pipeline_meta WHERE key = ?', (marker,)).fetchone() is not None
            for origin_key, row in manifest:
                counts['generations'] += insert_generation(cur, row, origin_key, now)
            for index, item in enumerate(reviews):
                payload, pending_blob, reason = _unpack_v1_review(item)
                if _v1_review_already_tracked(cur, payload, check_settled=already):
                    continue
                self._insert_job(cur, 'verify', payload, now + index, pending_blob=pending_blob, reason=reason)
                counts['reviews'] += 1
            for kind, rows, counter in (('verify', verify_skips, 'verifySuppressions'),
                                        ('dedup', dedup_skips, 'dedupSuppressions'),
                                        (VERIFY_VERDICT_KIND, verdicts, 'verdicts')):
                for item in rows:
                    counts[counter] += _upsert_v1_suppression(cur, kind, item, now, insert_only=already)
            stamp = str(time.time())
            markers = extra_markers if already else (marker, *extra_markers)
            for key in markers:
                cur.execute('INSERT OR IGNORE INTO pipeline_meta(key, value) VALUES(?, ?)', (key, stamp))
        return {**counts, 'alreadyMigrated': already}

    def append_generation(self, row: dict, *, origin_key: str | None = None) -> int | None:
        """Append one generated-card history row; a repeated ``origin_key`` is ignored."""
        if not isinstance(row, dict):
            raise PipelineError('invalid_generation_row')
        with self._write_tx() as cur:
            added = insert_generation(cur, row, origin_key, time.time_ns())
            return cur.lastrowid if added else None

    def generations(self, *, target_path: str | None = None, source_hash: str | None = None,
                    canonical_key: str | None = None) -> list[dict]:
        """History rows matching any given key, oldest first."""
        clauses, values = [], []
        for column, value in (('target_path', target_path), ('source_hash', source_hash),
                              ('canonical_key', canonical_key)):
            if value:
                clauses.append(f'{column} = ?')
                values.append(value)
        if not clauses:
            return []
        rows = self._conn.execute(
            f'SELECT id, explicit, row_json FROM card_generations WHERE {" OR ".join(clauses)} ORDER BY id',
            values,
        ).fetchall()
        return [_loads(r['row_json'], {}) for r in rows]

    def latest_generation(self, target_path: str) -> dict | None:
        row = self._conn.execute(
            'SELECT row_json FROM card_generations WHERE target_path = ? ORDER BY id DESC LIMIT 1',
            (target_path,),
        ).fetchone()
        return _loads(row['row_json'], {}) if row is not None else None

    def all_generations(self) -> list[dict]:
        rows = self._conn.execute('SELECT row_json FROM card_generations ORDER BY id').fetchall()
        return [_loads(r['row_json'], {}) for r in rows]

    def generation_records(self, target_paths=None) -> list[dict]:
        """Every generation row in id order; ``target_paths`` reads only those targets' rows."""
        select = 'SELECT target_path, source_hash, action, origin_key, created_ns, row_json FROM card_generations '
        if target_paths is None:
            rows = self._conn.execute(select + 'ORDER BY id').fetchall()
        else:
            rows = self._conn.execute(select + f'WHERE target_path {IN_TARGET_LIST} ORDER BY id',
                                      (target_list_param(target_paths),)).fetchall()
        return [_generation_entry(r) for r in rows]

    def set_suppression(self, kind: str, key: str, body_hash: str, payload: dict) -> None:
        """The last recorded body hash per (kind, key) wins, as in the 1.x append-only files."""
        if kind not in SUPPRESSION_KINDS or not key or not body_hash:
            raise PipelineError('invalid_suppression')
        with self._write_tx() as cur:
            cur.execute(
                'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
                'ON CONFLICT(kind, key) DO UPDATE SET body_hash = excluded.body_hash, '
                'payload_json = excluded.payload_json, updated_ns = excluded.updated_ns',
                (kind, key, body_hash, _dumps(payload), time.time_ns()),
            )

    def get_suppression(self, kind: str, key: str) -> dict | None:
        row = self._conn.execute(
            'SELECT body_hash, payload_json FROM suppressions WHERE kind = ? AND key = ?', (kind, key),
        ).fetchone()
        if row is None:
            return None
        return {'bodyHash': row['body_hash'], 'payload': _loads(row['payload_json'], {})}

    def suppressions(self, kind: str) -> dict[str, str]:
        rows = self._conn.execute('SELECT key, body_hash FROM suppressions WHERE kind = ?', (kind,)).fetchall()
        return {r['key']: r['body_hash'] for r in rows}

    def suppression_rows(self, kind: str, keys=None) -> dict[str, dict]:
        """Rows of one kind by key; ``keys`` reads only those keys."""
        select = 'SELECT key, body_hash, payload_json, updated_ns FROM suppressions WHERE kind = ?'
        if keys is None:
            rows = self._conn.execute(select, (kind,)).fetchall()
        else:
            rows = self._conn.execute(select + f' AND key {IN_TARGET_LIST}',
                                      (kind, target_list_param(keys))).fetchall()
        return {
            r['key']: {
                'bodyHash': r['body_hash'],
                'payload': _loads(r['payload_json'], {}),
                'updatedNs': r['updated_ns'],
            }
            for r in rows
        }

    @staticmethod
    def dedup_pair_key(page_a: str, page_b: str) -> str:
        first, second = sorted((page_a, page_b))
        return first + '\n' + second

    def enqueue_dedup_pair(self, page_a: str, page_b: str, score: float | None,
                           payload: dict | None = None) -> bool:
        """Queue a pair once; an already queued or claimed pair is left as is.

        A ``done`` pair queued again takes a new ``created_ns``: ``wiki-ledger dedup-pairs``
        indexes follow ``created_ns``, so it joins the end instead of shifting the index
        of every pair already listed.
        """
        if not page_a or not page_b or page_a == page_b:
            raise PipelineError('invalid_dedup_pair')
        key = self.dedup_pair_key(page_a, page_b)
        now = time.time_ns()
        with self._write_tx() as cur:
            row = cur.execute('SELECT state FROM dedup_pairs WHERE pair_key = ?', (key,)).fetchone()
            if row is not None and row['state'] in ('queued', 'claimed'):
                return False
            cur.execute(
                'INSERT INTO dedup_pairs(pair_key, page_a, page_b, score, state, payload_json, created_ns, '
                "updated_ns) VALUES(?, ?, ?, ?, 'queued', ?, ?, ?) ON CONFLICT(pair_key) DO UPDATE SET "
                "page_a = excluded.page_a, page_b = excluded.page_b, score = excluded.score, state = 'queued', "
                'payload_json = excluded.payload_json, created_ns = excluded.created_ns, '
                'updated_ns = excluded.updated_ns',
                (key, page_a, page_b, score, _dumps(payload or {}), now, now),
            )
            return True

    def dedup_pairs(self, *, state: str = 'queued') -> list[dict]:
        rows = self._conn.execute(
            'SELECT pair_key, page_a, page_b, score, state, payload_json FROM dedup_pairs WHERE state = ? '
            'ORDER BY created_ns, pair_key',
            (state,),
        ).fetchall()
        return [{'pairKey': r['pair_key'], 'pageA': r['page_a'], 'pageB': r['page_b'], 'score': r['score'],
                 'state': r['state'], 'payload': _loads(r['payload_json'], {})} for r in rows]

    def set_dedup_pair_state(self, pair_key: str, state: str) -> bool:
        if state not in DEDUP_STATES:
            raise PipelineError('invalid_dedup_state')
        with self._write_tx() as cur:
            cur.execute('UPDATE dedup_pairs SET state = ?, updated_ns = ? WHERE pair_key = ?',
                        (state, time.time_ns(), pair_key))
            return cur.rowcount == 1

    def update_dedup_pair_payload(self, pair_key: str, payload: dict) -> bool:
        """Persist durable review/merge checkpoint metadata on a queued dedup pair."""
        if not isinstance(payload, dict):
            raise PipelineError('invalid_dedup_payload')
        with self._write_tx() as cur:
            cur.execute(
                "UPDATE dedup_pairs SET payload_json = ?, updated_ns = ? WHERE pair_key = ? AND state = 'queued'",
                (_dumps(payload), time.time_ns(), pair_key),
            )
            return cur.rowcount == 1

    # Backfill checkpoints: the paid extraction answer of one frozen backfill item.
    def backfill_checkpoint(self, binding_digest: str) -> dict | None:
        row = self._conn.execute(
            'SELECT state_json, raw_blob, image_blob FROM backfill_checkpoints WHERE binding_digest = ?',
            (binding_digest,),
        ).fetchone()
        if row is None:
            return None
        return {'state': _loads(row['state_json'], {}), 'raw': bytes(row['raw_blob']),
                'image': bytes(row['image_blob']) if row['image_blob'] is not None else None}

    def backfill_checkpoint_bindings(self, cohort: list) -> list:
        """Find legacy binding keys for a cohort, paid answers before empty claims."""
        return [(row['binding_digest'], _loads(row['binding'], {})) for row in self._conn.execute(
            "SELECT binding_digest, json_extract(state_json, '$.binding') AS binding "
            "FROM backfill_checkpoints WHERE json_extract(state_json, '$.binding.cohort') = ? "
            "ORDER BY image_blob IS NULL, updated_ns DESC, binding_digest",
            (_dumps(cohort),))]

    def put_backfill_checkpoint(self, binding_digest: str, state: dict, raw: bytes,
                                image: bytes | None = None, *, superseded=()) -> None:
        """Insert or replace one checkpoint; state and answer change in one transaction."""
        with self._write_tx() as cur:
            cur.execute(
                'INSERT INTO backfill_checkpoints(binding_digest, state_json, raw_blob, image_blob, updated_ns) '
                'VALUES(?, ?, ?, ?, ?) ON CONFLICT(binding_digest) DO UPDATE SET state_json = excluded.state_json, '
                'raw_blob = excluded.raw_blob, image_blob = excluded.image_blob, updated_ns = excluded.updated_ns',
                (binding_digest, _dumps(state), raw, image, time.time_ns()),
            )
            if superseded:
                cur.executemany('DELETE FROM backfill_checkpoints WHERE binding_digest = ?',
                                ((old,) for old in superseded))

    def delete_backfill_checkpoint(self, binding_digest: str) -> bool:
        with self._write_tx() as cur:
            cur.execute('DELETE FROM backfill_checkpoints WHERE binding_digest = ?', (binding_digest,))
            return cur.rowcount == 1
