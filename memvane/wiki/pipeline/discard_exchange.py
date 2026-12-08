"""Stage C atomic ``status: discarded`` exchange, negative-streak inspection, and crash recovery.

Uses ``suppressions(kind='discard_intent')`` (zero DDL changes, untouched by released
``v1.1.12``/``v1.1.13`` retention ``source_gone``). Active ``prepared`` intents are keyed by
``target_path`` (at most one exchange per card); committed cleanup intents move to
per-attempt keys ``f"{target_path}\\n{job_id}"`` so a later discard on the same card never
overwrites an earlier attempt's cleanup evidence (R15-C2).

State combination table (paid calls shown as ``extract / verify``; zero infinite holds):

| Cell | Scenario | Expected outcome (card, streak/intent, ledger, index) | Paid | Tagged writer |
|---|---|---|---|---|
| C1 | Normal 2 consecutive negatives (all hosts >= 1, J1 fail -> J2 fail/inconclusive) | J1: single tx ``count=1`` + ``done/kept``. J2: ``prepared`` -> exchange -> ``committed`` (``card_image=D``, ``verify_verdict=discarded``, ``done/discarded``) -> temp unlink + ``fsync_dir`` -> intent deleted -> ``reindex_wiki`` | 0/0 (prior 0/2) | v1.1.12, v1.1.13 cards |
| C2 | ``pass``, mixed host bundles, official downgrade + re-upgrade | ``pass`` clears streak immediately; old bundle / inventory unavailable keeps ``generated`` (no streak); official downgrade mismatching ``hostFingerprint`` / missing J1 / intervening verify row resets to ``count=1`` and keeps ``generated`` | 0/0 | v1.1.12, v1.1.13 bundles |
| C3 | ``replace``, ``stale_revision``, ``source_unknown``, ``requeue_exhausted``, DB error | ``replace`` untouched; ``stale_revision`` keeps streak + sets ``publishHeld``; ``source_unknown`` keeps row queued; ``requeue_exhausted`` & unusable output clear streak; DB error returns ``queued/streak_write_failed`` (0 repay) | 0/0 | — |
| C4a | Crash before ``prepared`` intent commit (orphan ``.discard-*.tmp`` with ``discarded`` bytes) | Orphan sweep removes regular no-follow ``auto_writable_text`` + ``status=='discarded'`` temp after 60s; unexpected/``generated`` bytes preserved | 0/0 | — |
| C4b | Crash with ``prepared`` intent before ``rename_exchange`` (``live == S``) | ``recover_discard_intents`` rolls back: unlinks ``temp(D)`` + ``fsync_dir``, deletes intent, keeps ``S(generated)`` | 0/0 | — |
| C4c | Crash after ``rename_exchange(S->D)`` before Stage 3 commit (``live == D``, ``card_image == S``) -> new compile / old v1.1.12/v1.1.13 verifier / lifecycle enters first | ``recover_discard_intents`` rolls forward regardless of J2 state (even if released verifier already closed J2 ``changed_before_verify``): settles ``card_image=D``, ``verify_verdict=discarded``, ``committed`` cleanup -> unlinks ``temp(S)`` -> ``reindex_wiki``; subsequent compile revival updates ``card_image(D->G)`` | 0/0 (1/1 on compile) | v1.1.12, v1.1.13 verifier |
| C4d | Crash or transient ``OSError`` on Stage 4 ``unlink`` or post-unlink ``fsync_dir`` | ``committed`` cleanup intent retained at ``target_path\\njob_id``; retry unlinks ``(S_ino, S_sha)`` or runs ``fsync_dir`` when temp already absent, then deletes intent; unexpected bytes at temp path never unlinked | 0/0 | — |
| C4e | ``EXCHANGE_UNSUPPORTED`` or ``wiki_hosts_changed`` under lock | Temp unlinked, intent deleted, single tx commits ``verify_verdict`` (no streak) + ``done/kept``, card stays ``generated`` | 0/0 | — |
| C5a | Remaining ``prepared`` intent (recovery deferred) | Compile revival, dedup scan/review skip target (0 paid calls); v1 source-retire holds on ``card_image_matches=False`` | 0/0 | — |
| C5b | Ambiguous ``prepared`` (``live == D``, ``temp == S``, but ``card_image != S`` or ``unowned_card``) | Rolls back ``rename_exchange(S->live)``, unlinks ``temp(D)`` + ``fsync_dir``, deletes intent, restores ``S(generated)`` | 0/0 | — |
| C5c | ``live`` matches neither ``S`` nor ``D`` (user edit / accepted R15-C1 old compile replace) | Fail-closed: ``live`` and ``card_image`` untouched, temp unlinked only if matching ``S`` or ``D``, intent deleted | 0/0 | — |
| C5d | 30-day retention prunes J1, or live SHA changed before exchange | Missing J1 resets to ``count=1``; SHA mismatch returns ``conflict_user_edited`` with 0 writes | 0/0 | — |
| C6 | Auto-revival on source edit, old ``S2 settled`` -> ``S3`` edit, approved manual recompile (R14-C3), manual reverify on ``discarded`` | Source edit revives ``discarded`` via ``publish_first_card(expected_target_sha=D)`` (``card_image D->G``, ``publish:% updated`` generation); UI preview->apply ``recompile`` allows ``discarded`` in initial read and ``_approved_writer`` pre/post wake; ``reverify`` rejects 422 / ``not_generated`` | 1/1 (revive/recompile), 0/0 (reverify) | v1.1.12, v1.1.13 compile |
| R15-C2 | Prior ``committed`` cleanup fails unlink transiently -> card revives -> discarded again (J4) | J4 prepares at ``key=target_path`` and commits cleanup at ``key=target_path\\nJ4``; J2 cleanup at ``key=target_path\\nJ2`` is preserved and cleaned independently on recovery | 0/0 | — |
| R15-C3 | Empty compile/verify/refresh/dedup queues, J2 already closed, ``sourceScan.enabled=False``, only ``discard_intent`` (``prepared`` or ``committed``) remains | ``_has_open_wiki_work`` wakes ``laya-compile``; ``selected_execution`` keeps ``_idle_locked=False`` and counts intents in ``_backlog``; ``wiki_compile_worker`` recovers intents and drains with zero external triggers | 0/0 | — |

Accepted boundaries (documented, not blocked in code):
  - R14-C2: Manual user replacement/restoration of host config/cache files.
  - R15-C1: Official downgrade overlapping a mid-discard crash where released compile replaces
    ``D`` with ``V`` before upgrade recovery runs (card stays hidden; editing source recovers).
  - #285 ``default_enrollment.py:504``: An older host bundle installed after the bundle check.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from memvane.kernel import atomic_rename
from memvane.wiki.pipeline.types import (
    CARD_IMAGE_KIND,
    DISCARD_INTENT_KIND,
    DISCARD_ORPHAN_MIN_AGE_SECONDS,
    DISCARD_TEMP_PREFIX,
    EXCHANGE_UNSUPPORTED,
    FENCE_GLOBAL_PUBLISH,
    TEMP_SUFFIX,
    UNOWNED_CARD_KIND,
    VERIFY_VERDICT_KIND,
    PipelineError,
)

_DISCARD_TEMP_NAME = re.compile(r'\.discard-([A-Za-z0-9_-]+)\.tmp\Z')
_SAFE_JOB_ID = re.compile(r'[^A-Za-z0-9_-]+')
_MAX_ORPHAN_BYTES = 512 * 1024


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _loads(raw: str | None, default: object = None) -> object:
    if not raw:
        return default
    return json.loads(raw)


def _cleanup_key(target_path: str, job_id: str) -> str:
    return f'{target_path}\n{job_id}'


def _temp_name_for(job_id: str) -> str:
    safe = _SAFE_JOB_ID.sub('', str(job_id or '')) or 'job'
    return f'{DISCARD_TEMP_PREFIX}{safe[:64]}{TEMP_SUFFIX}'


def _upsert_suppression(cur, kind: str, key: str, body_hash: str, payload: dict, now: int) -> None:
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
        'ON CONFLICT(kind, key) DO UPDATE SET body_hash = excluded.body_hash, '
        'payload_json = excluded.payload_json, updated_ns = excluded.updated_ns',
        (kind, key, body_hash, _dumps(payload), now),
    )


def _read_orphan_text(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_ORPHAN_BYTES:
            return None
        chunks, total = [], 0
        while total <= _MAX_ORPHAN_BYTES:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total != info.st_size:
            return None
        return b''.join(chunks).decode('utf-8')
    except (OSError, UnicodeError):
        return None
    finally:
        os.close(fd)


def _fsync_parent_if_safe(parent: Path) -> None:
    """Fsync ``parent`` directory when it exists and is not a symlink (propagates OSError)."""
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        atomic_rename.fsync_dir(parent)


def _exchange_discard(temp_path: Path, target: Path) -> None:
    """Atomically exchange ``temp_path`` and ``target`` using kernel ``rename_exchange``."""
    from memvane.wiki.pipeline.publish import _parent_fd
    parent = _parent_fd(target)
    try:
        atomic_rename.rename_exchange(parent, temp_path.name, parent, target.name)
        os.fsync(parent)
    finally:
        os.close(parent)


def _sweep_orphan_discard_temps(store, wiki: Path, orphan_predicate) -> int:
    """Remove unowned ``.discard-*.tmp`` older than 60s only when bytes prove a discarded card."""
    if orphan_predicate is None or not wiki.is_dir() or wiki.is_symlink():
        return 0
    rows = store.suppression_rows(DISCARD_INTENT_KIND)
    owned = {
        str(row['payload'].get('tempName'))
        for row in rows.values()
        if isinstance(row.get('payload'), dict) and row['payload'].get('tempName')
    }
    now = time.time()
    removed = 0
    for directory, dirnames, filenames in os.walk(wiki, followlinks=False):
        dirnames[:] = [d for d in dirnames if not d.startswith('.')]
        for name in filenames:
            if not _DISCARD_TEMP_NAME.fullmatch(name) or name in owned:
                continue
            path = Path(directory) / name
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or now - info.st_mtime < DISCARD_ORPHAN_MIN_AGE_SECONDS:
                continue
            text = _read_orphan_text(path)
            if text is None or not orphan_predicate(text):
                continue
            try:
                os.unlink(path)
                atomic_rename.fsync_dir(path.parent)
                removed += 1
            except OSError:
                # 3번 기준: 남은 orphan temp는 다음 회차의 sweep이 다시 제거한다.
                continue
    return removed


class DiscardExchangeMixin:
    """Mixin on :class:`PipelineStore` for Stage C streak tracking, discard exchange, and recovery."""

    def record_verify_verdict_and_suppression(self, job_id: str, claim_token: str, verdict: dict,
                                              target_path: str, proof: str, verdict_row: dict) -> bool:
        """Atomically persist ``_verdict`` on a claimed review row and ``verify_verdict`` (no streak)."""
        now = time.time_ns()
        with self._write_tx() as cur:
            row = cur.execute(
                "SELECT payload_json FROM verify_jobs WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
                (job_id, claim_token),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(row['payload_json'])
            payload['_verdict'] = verdict
            cur.execute('UPDATE verify_jobs SET payload_json = ?, updated_ns = ? WHERE job_id = ?',
                        (_dumps(payload), now, job_id))
            _upsert_suppression(cur, VERIFY_VERDICT_KIND, target_path, proof, verdict_row, now)
            return True

    def commit_negative_kept_and_finish(self, job_id: str, claim_token: str, target_path: str,
                                        proof: str, verdict_row: dict) -> bool:
        """Atomically record ``verify_verdict`` (with or without ``negativeStreak``) and finish ``done/kept``."""
        now = time.time_ns()
        with self._write_tx() as cur:
            updated = cur.execute(
                "UPDATE verify_jobs SET state = 'done', reason = 'kept', claim_pid = NULL, "
                "claim_token = NULL, pending_blob = NULL, updated_ns = ? "
                "WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
                (now, job_id, claim_token),
            ).rowcount
            if updated <= 0:
                return False
            _upsert_suppression(cur, VERIFY_VERDICT_KIND, target_path, proof, verdict_row, now)
            return True

    def inspect_negative_streak(self, root: Path, live: Path, target_path: str, expected_sha: str,
                                proof: str, job_id: str, host_fingerprint: str, text: str, *,
                                auto_writable: bool) -> dict:
        """Evaluate the 6 preconditions of Stage C negative-streak discard (Design §1.2).

        Returns ``{'action': 'discard' | 'first_negative' | 'ambiguous', 'genId': int | None}``.
        """
        from memvane.wiki.pipeline.records import card_image_matches
        if not auto_writable:
            return {'action': 'ambiguous', 'genId': None}
        if self.get_suppression(UNOWNED_CARD_KIND, target_path) is not None:
            return {'action': 'ambiguous', 'genId': None}
        if not card_image_matches(Path(root), Path(live), text, store=self, require_read=True):
            return {'action': 'ambiguous', 'genId': None}
        gen = self._conn.execute(
            "SELECT id, action, row_json FROM card_generations "
            "WHERE target_path = ? AND origin_key LIKE 'publish:%' ORDER BY id DESC LIMIT 1",
            (target_path,),
        ).fetchone()
        if gen is None or gen['action'] not in ('created', 'updated'):
            return {'action': 'ambiguous', 'genId': None}
        gen_row = _loads(gen['row_json'], {})
        if not isinstance(gen_row, dict) or gen_row.get('cardSha256') not in (None, expected_sha):
            return {'action': 'ambiguous', 'genId': None}
        gen_id = int(gen['id'])
        prev = self.get_suppression(VERIFY_VERDICT_KIND, target_path)
        if not self._streak_matches_prior(prev, proof, gen_id, host_fingerprint, target_path, job_id):
            return {'action': 'first_negative', 'genId': gen_id}
        return {'action': 'discard', 'genId': gen_id}

    def _streak_matches_prior(self, prev: dict | None, proof: str, gen_id: int,
                              host_fingerprint: str, target_path: str, job_id: str) -> bool:
        if prev is None or prev.get('bodyHash') != proof:
            return False
        payload = prev.get('payload')
        if not isinstance(payload, dict) or payload.get('verdict') not in ('fail', 'inconclusive'):
            return False
        streak = payload.get('negativeStreak')
        if not isinstance(streak, dict):
            return False
        j1_id = streak.get('jobId')
        if (streak.get('count') != 1 or streak.get('genId') != gen_id
                or streak.get('hostFingerprint') != host_fingerprint
                or not isinstance(j1_id, str) or not j1_id or j1_id == job_id):
            return False
        j1_row = self._conn.execute(
            'SELECT rowid FROM verify_jobs WHERE job_id = ? AND target_path = ?',
            (j1_id, target_path),
        ).fetchone()
        if j1_row is None:
            return False
        j2_row = self._conn.execute(
            'SELECT rowid FROM verify_jobs WHERE job_id = ? AND target_path = ?',
            (job_id, target_path),
        ).fetchone()
        if j2_row is None or j2_row['rowid'] <= j1_row['rowid']:
            return False
        intervening = self._conn.execute(
            'SELECT 1 FROM verify_jobs WHERE target_path = ? AND rowid > ? AND job_id != ? LIMIT 1',
            (target_path, j1_row['rowid'], job_id),
        ).fetchone()
        return intervening is None

    def has_prepared_discard_intent(self, target_path: str) -> bool:
        row = self.get_suppression(DISCARD_INTENT_KIND, target_path)
        if row is None:
            return False
        payload = row.get('payload')
        return isinstance(payload, dict) and payload.get('state') == 'prepared'

    def pending_discard_intent_count(self) -> int:
        return int(self._conn.execute(
            'SELECT COUNT(*) FROM suppressions WHERE kind = ?', (DISCARD_INTENT_KIND,),
        ).fetchone()[0])

    def _card_image_matches_in_cur(self, cur, target_path: str, expected_sha: str, expected_ino: int) -> bool:
        rows = {r['kind']: r for r in cur.execute(
            'SELECT kind, body_hash, payload_json FROM suppressions WHERE key = ? AND kind IN (?, ?)',
            (target_path, CARD_IMAGE_KIND, UNOWNED_CARD_KIND),
        )}
        if UNOWNED_CARD_KIND in rows:
            return False
        img = rows.get(CARD_IMAGE_KIND)
        return img is not None and img['body_hash'] == expected_sha and _loads(img['payload_json']) == {'inode': expected_ino}

    def _commit_discard_stage3(self, target_path: str, rel: str, job_id: str, claim_token: str | None,
                               temp_name: str, temp_ino: int, target_sha: str, expected_sha: str,
                               expected_ino: int, verdict_proof: str, verdict_row: dict,
                               *, prepared_key: str, from_recovery: bool = False) -> str:
        """Stage 3 atomic commit: update card_image + verify_verdict + verify_jobs + per-attempt cleanup key."""
        now = time.time_ns()
        cleanup_key = _cleanup_key(target_path, job_id)
        committed_payload = {
            'state': 'committed',
            'targetPath': target_path,
            'rel': rel,
            'jobId': job_id,
            'tempName': temp_name,
            'expectedIno': expected_ino,
            'expectedSha': expected_sha,
            'targetSha': target_sha,
        }
        with self._write_tx() as cur:
            if not self._card_image_matches_in_cur(cur, target_path, expected_sha, expected_ino):
                raise PipelineError('discard_card_image_mismatch')
            _upsert_suppression(cur, CARD_IMAGE_KIND, target_path, target_sha, {'inode': temp_ino}, now)
            _upsert_suppression(cur, VERIFY_VERDICT_KIND, target_path, verdict_proof, verdict_row, now)
            if from_recovery:
                # Independent of J2 queue state: close J2 only if still open; if a released
                # verifier already closed J2 (e.g. changed_before_verify), leave J2 as is.
                cur.execute(
                    "UPDATE verify_jobs SET state = 'done', reason = 'discarded', claim_pid = NULL, "
                    "claim_token = NULL, pending_blob = NULL, updated_ns = ? "
                    "WHERE job_id = ? AND state IN ('queued', 'claimed', 'deferred')",
                    (now, job_id),
                )
            else:
                updated = cur.execute(
                    "UPDATE verify_jobs SET state = 'done', reason = 'discarded', claim_pid = NULL, "
                    "claim_token = NULL, pending_blob = NULL, updated_ns = ? "
                    "WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
                    (now, job_id, claim_token),
                ).rowcount
                if updated <= 0:
                    raise PipelineError('discard_claim_lost')
            cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?',
                        (DISCARD_INTENT_KIND, prepared_key))
            _upsert_suppression(cur, DISCARD_INTENT_KIND, cleanup_key, target_sha, committed_payload, now)
        return cleanup_key

    def _finish_committed_cleanup(self, cleanup_key: str, target: Path, temp_path: Path,
                                  expected_ino: int, expected_sha: str) -> bool:
        """Stage 4 & committed-intent recovery: unlink displaced S temp + fsync_dir -> delete intent.

        Returns True when the cleanup intent was removed, False when an OSError deferred retry.
        """
        from memvane.wiki.pipeline.publish import _sha256_file
        try:
            temp_info = _sha256_file(temp_path)
        except (PipelineError, OSError):
            return False
        if temp_info is None:
            # R15-C2: if a crash or OSError happened after unlink and before fsync_dir,
            # guarantee directory durability before removing the cleanup intent.
            try:
                _fsync_parent_if_safe(target.parent)
            except OSError:
                return False
            self._delete_discard_intent(cleanup_key)
            return True
        if temp_info == (expected_ino, expected_sha):
            try:
                os.unlink(temp_path)
                _fsync_parent_if_safe(target.parent)
            except OSError:
                return False
            self._delete_discard_intent(cleanup_key)
            return True
        # Unexpected bytes/inode at temp path: preserve file, drop stale cleanup record.
        self._delete_discard_intent(cleanup_key)
        return True

    def _delete_discard_intent(self, key: str) -> None:
        with self._write_tx() as cur:
            cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?',
                        (DISCARD_INTENT_KIND, key))

    def discard_card_exchange(self, project_root: Path | str, wiki_root: Path | str,
                              target_path: str, content: str | bytes, *, expected_sha: str,
                              job_id: str, claim_token: str, host_fingerprint: str,
                              verdict_proof: str, verdict_row: dict,
                              kept_proof: str, kept_row: dict,
                              verify_hosts=None, lock_context=None) -> dict:
        """4-stage locked atomic discard exchange (Design §1.3 & R15-C2)."""
        from memvane.wiki.pipeline.publish import (
            _card_locks, _sha256_file, _unlink_if_present, _validate_target, _write_temp,
        )
        root, wiki = Path(project_root), Path(wiki_root)
        rel_input = target_path[len('.memvane/wiki/'):] if target_path.startswith('.memvane/wiki/') else target_path
        target, rel = _validate_target(wiki, rel_input)
        payload = content.encode('utf-8') if isinstance(content, str) else bytes(content)
        target_sha = hashlib.sha256(payload).hexdigest()
        locks = lock_context() if lock_context is not None else _card_locks(root)
        with locks:
            pre = self._precheck_discard(target, target_path, expected_sha, job_id, claim_token, verify_hosts)
            if pre is not None:
                return pre
            live_ino = _sha256_file(target)[0]
            mode = stat.S_IMODE(target.lstat().st_mode)
            temp_name = _temp_name_for(job_id)
            temp_path, temp_ino, _ = _write_temp(target, temp_name, payload, mode)
            prepared = {
                'state': 'prepared',
                'targetPath': target_path,
                'rel': rel,
                'jobId': job_id,
                'tempName': temp_name,
                'tempIno': temp_ino,
                'targetSha': target_sha,
                'expectedSha': expected_sha,
                'expectedIno': live_ino,
                'hostFingerprint': host_fingerprint,
                'verdictProof': verdict_proof,
                'verdictRow': verdict_row,
            }
            if not self._commit_prepared_intent(target_path, target_sha, prepared, job_id, claim_token):
                _unlink_if_present(temp_path)
                _fsync_parent_if_safe(target.parent)
                return {'state': 'claim_lost', 'reason': 'claim_lost'}
            return self._execute_discard_stages_2_to_4(
                target, target_path, rel, temp_path, temp_name, temp_ino, target_sha,
                expected_sha, live_ino, job_id, claim_token, verdict_proof, verdict_row,
                kept_proof, kept_row,
            )

    def _precheck_discard(self, target: Path, target_path: str, expected_sha: str,
                          job_id: str, claim_token: str, verify_hosts) -> dict | None:
        from memvane.wiki.pipeline.publish import _sha256_file
        if self.get_fence(FENCE_GLOBAL_PUBLISH) is not None:
            return {'state': 'fenced', 'reason': 'fenced'}
        if verify_hosts is not None and not verify_hosts():
            return {'state': 'wiki_hosts_changed', 'reason': 'wiki_hosts_changed'}
        if self.has_prepared_discard_intent(target_path):
            return {'state': 'aborted', 'reason': 'discard_intent_pending'}
        live = _sha256_file(target)
        if live is None or live[1] != expected_sha:
            return {'state': 'conflict_user_edited', 'reason': 'conflict_user_edited'}
        if self.get_suppression(UNOWNED_CARD_KIND, target_path) is not None:
            return {'state': 'conflict_user_edited', 'reason': 'conflict_user_edited'}
        img = self.get_suppression(CARD_IMAGE_KIND, target_path)
        if img is None or img['bodyHash'] != expected_sha or img['payload'] != {'inode': live[0]}:
            return {'state': 'conflict_user_edited', 'reason': 'conflict_user_edited'}
        claimed = self._conn.execute(
            "SELECT 1 FROM verify_jobs WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
            (job_id, claim_token),
        ).fetchone()
        if claimed is None:
            return {'state': 'claim_lost', 'reason': 'claim_lost'}
        return None

    def _commit_prepared_intent(self, target_path: str, target_sha: str, prepared: dict,
                                job_id: str, claim_token: str) -> bool:
        now = time.time_ns()
        with self._write_tx() as cur:
            claimed = cur.execute(
                "SELECT 1 FROM verify_jobs WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
                (job_id, claim_token),
            ).fetchone()
            if claimed is None:
                return False
            existing = cur.execute(
                'SELECT payload_json FROM suppressions WHERE kind = ? AND key = ?',
                (DISCARD_INTENT_KIND, target_path),
            ).fetchone()
            if existing is not None:
                prev = _loads(existing['payload_json'], {})
                if isinstance(prev, dict) and prev.get('state') == 'prepared':
                    return False
            _upsert_suppression(cur, DISCARD_INTENT_KIND, target_path, target_sha, prepared, now)
            return True

    def _abort_exchange_unsupported(self, target: Path, temp_path: Path, target_path: str,
                                    job_id: str, claim_token: str, kept_proof: str, kept_row: dict) -> dict:
        from memvane.wiki.pipeline.publish import _unlink_if_present
        _unlink_if_present(temp_path)
        _fsync_parent_if_safe(target.parent)
        now = time.time_ns()
        with self._write_tx() as cur:
            cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?',
                        (DISCARD_INTENT_KIND, target_path))
            _upsert_suppression(cur, VERIFY_VERDICT_KIND, target_path, kept_proof, kept_row, now)
            cur.execute(
                "UPDATE verify_jobs SET state = 'done', reason = 'kept', claim_pid = NULL, "
                "claim_token = NULL, pending_blob = NULL, updated_ns = ? "
                "WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
                (now, job_id, claim_token),
            )
        return {'state': 'aborted', 'reason': EXCHANGE_UNSUPPORTED}

    def _execute_discard_stages_2_to_4(self, target: Path, target_path: str, rel: str, temp_path: Path,
                                       temp_name: str, temp_ino: int, target_sha: str, expected_sha: str,
                                       live_ino: int, job_id: str, claim_token: str,
                                       verdict_proof: str, verdict_row: dict,
                                       kept_proof: str, kept_row: dict) -> dict:
        from memvane.wiki.pipeline.publish import (
            EXCHANGE_UNSUPPORTED_ERRNOS, _sha256_file, _unlink_if_present,
        )
        try:
            _exchange_discard(temp_path, target)
        except OSError as exc:
            if exc.errno not in EXCHANGE_UNSUPPORTED_ERRNOS:
                raise
            return self._abort_exchange_unsupported(target, temp_path, target_path, job_id,
                                                    claim_token, kept_proof, kept_row)
        displaced = _sha256_file(temp_path)
        if displaced != (live_ino, expected_sha):
            _exchange_discard(temp_path, target)
            _unlink_if_present(temp_path)
            _fsync_parent_if_safe(target.parent)
            self._delete_discard_intent(target_path)
            return {'state': 'conflict_user_edited', 'reason': 'conflict_user_edited'}
        cleanup_key = self._commit_discard_stage3(
            target_path, rel, job_id, claim_token, temp_name, temp_ino, target_sha,
            expected_sha, live_ino, verdict_proof, verdict_row, prepared_key=target_path,
        )
        # 3번 기준: Stage 3 확정 뒤 temp 정리가 실패해도 committed intent가 남아 다음 복구가 재시도한다.
        self._finish_committed_cleanup(cleanup_key, target, temp_path, live_ino, expected_sha)
        return {'state': 'discarded', 'reason': 'discarded'}

    def recover_discard_intents(self, project_root: Path | str, wiki_root: Path | str, *,
                                lock_context=None, orphan_predicate=None) -> dict:
        """Settle interrupted ``discard_intent`` rows (independent of J2 state) and sweep orphans."""
        from memvane.wiki.pipeline.publish import _card_locks
        report = {'rolledForward': 0, 'rolledBack': 0, 'cleaned': 0, 'deferred': 0, 'orphansRemoved': 0}
        has_any = self._conn.execute(
            'SELECT 1 FROM suppressions WHERE kind = ? LIMIT 1', (DISCARD_INTENT_KIND,),
        ).fetchone() is not None
        if not has_any and orphan_predicate is None:
            return report
        root, wiki = Path(project_root), Path(wiki_root)
        locks = lock_context() if lock_context is not None else _card_locks(root)
        with locks:
            rows = self.suppression_rows(DISCARD_INTENT_KIND)
            for row_key, row in sorted(rows.items()):
                payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
                try:
                    self._recover_one_discard_intent(wiki, row_key, payload, report)
                except (PipelineError, OSError, KeyError, TypeError, ValueError, sqlite3.Error):
                    report['deferred'] += 1
            if orphan_predicate is not None:
                report['orphansRemoved'] = _sweep_orphan_discard_temps(self, wiki, orphan_predicate)
        return report

    def _recover_one_discard_intent(self, wiki: Path, row_key: str, payload: dict, report: dict) -> None:
        from memvane.wiki.pipeline.publish import _validate_target
        state = payload.get('state')
        rel_raw = payload.get('rel')
        target_path = payload.get('targetPath') or row_key.split('\n', 1)[0]
        if not isinstance(rel_raw, str) or not rel_raw:
            rel_raw = target_path[len('.memvane/wiki/'):] if target_path.startswith('.memvane/wiki/') else target_path
        temp_name = payload.get('tempName')
        if not isinstance(temp_name, str) or not _DISCARD_TEMP_NAME.fullmatch(temp_name):
            self._delete_discard_intent(row_key)
            report['cleaned'] += 1
            return
        target, rel = _validate_target(wiki, rel_raw)
        temp_path = target.with_name(temp_name)
        expected_ino = payload.get('expectedIno')
        expected_sha = payload.get('expectedSha')
        if state == 'committed':
            if self._finish_committed_cleanup(row_key, target, temp_path, expected_ino, expected_sha):
                report['cleaned'] += 1
            else:
                report['deferred'] += 1
            return
        if state != 'prepared':
            self._delete_discard_intent(row_key)
            report['cleaned'] += 1
            return
        self._recover_prepared_discard(target, target_path, rel, temp_path, row_key, payload, report)

    def _recover_prepared_discard(self, target: Path, target_path: str, rel: str, temp_path: Path,
                                  row_key: str, payload: dict, report: dict) -> None:
        from memvane.wiki.pipeline.publish import _sha256_file, _unlink_if_present
        live = _sha256_file(target)
        temp = _sha256_file(temp_path)
        s_pair = (payload.get('expectedIno'), payload.get('expectedSha'))
        d_pair = (payload.get('tempIno'), payload.get('targetSha'))
        if live == s_pair:
            if temp == d_pair:
                _unlink_if_present(temp_path)
                _fsync_parent_if_safe(target.parent)
            self._delete_discard_intent(row_key)
            report['rolledBack'] += 1
            return
        if live == d_pair:
            img = self.get_suppression(CARD_IMAGE_KIND, target_path)
            unowned = self.get_suppression(UNOWNED_CARD_KIND, target_path) is not None
            img_ok = (not unowned and img is not None and img['bodyHash'] == s_pair[1]
                      and img['payload'] == {'inode': s_pair[0]})
            if img_ok:
                _fsync_parent_if_safe(target.parent)
                cleanup_key = self._commit_discard_stage3(
                    target_path, rel, str(payload.get('jobId') or ''), None,
                    str(payload['tempName']), int(d_pair[0]), str(d_pair[1]),
                    str(s_pair[1]), int(s_pair[0]),
                    str(payload.get('verdictProof') or ''), dict(payload.get('verdictRow') or {}),
                    prepared_key=row_key, from_recovery=True,
                )
                # 3번 기준: temp 정리 실패 시 committed intent가 남아 다음 복구가 재시도한다.
                self._finish_committed_cleanup(cleanup_key, target, temp_path, int(s_pair[0]), str(s_pair[1]))
                report['rolledForward'] += 1
                return
            if temp == s_pair:
                _exchange_discard(temp_path, target)
                if _sha256_file(temp_path) == d_pair:
                    _unlink_if_present(temp_path)
                    _fsync_parent_if_safe(target.parent)
                self._delete_discard_intent(row_key)
                report['rolledBack'] += 1
                return
        # live matches neither S nor D (e.g. user edit/deletion or accepted boundary R15-C1
        # where a downgraded old compile replaced D with V): leave live and card_image untouched.
        if temp in (d_pair, s_pair):
            _unlink_if_present(temp_path)
            _fsync_parent_if_safe(target.parent)
        self._delete_discard_intent(row_key)
        report['rolledBack'] += 1
