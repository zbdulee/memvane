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
| C4e | ``rename_exchange`` syscall ``EXCHANGE_UNSUPPORTED`` vs post-exchange ``fsync`` error, or ``wiki_hosts_changed`` | Syscall unsupported unlinks temp + deletes intent + commits ``done/kept``; post-exchange ``fsync`` error keeps temp & ``prepared`` intent for recovery rollforward; ``wiki_hosts_changed`` closes ``done/kept`` without streak | 0/0 | — |
| C5a | Remaining ``prepared`` intent | Verify, reconcile and retention fence that target. Compile holds the producing source, explicitly targeted work and source revisions whose candidate writer reported the blocked target. It keeps ``partialCompile`` on post-extraction deferral and binds the source revision to the intent. After settlement, a partial job uses the normal base/split extraction and re-verifies already published or registered siblings. Other sources continue. | 0 on held retries | — |
| C5b | Ambiguous ``prepared`` with ``live == D`` | Rolls forward (Stage 3 commit) or rolls back (``S -> live``) ONLY when displaced ``temp`` is proved regular ``(expectedIno, expectedSha)``; when ``temp`` is unproved (unexpected regular ``U``, non-regular symlink/dir/FIFO, or absent), never swaps ``temp`` into ``live`` and never commits ``D`` — preserves ``live`` and ``temp`` (protecting unproved regular temp in ``preserved_discard_temp`` from same/future orphan sweeps), records ``discard_image_link`` (``S -> D``) when ``card_image == S`` so a later approved publish (revive ``D -> G``, verify ``G -> V``) continues ownership while unapproved deletion of ``D`` stays blocked, writes ``verify_log`` audit evidence, and drops the intent | 0/0 | — |
| C5c | ``live`` matches neither ``S`` nor ``D`` (user edit / non-regular node / accepted R15-C1) | Fail-closed: ``live`` and ``card_image`` untouched; regular temp matching ``S`` or ``D`` unlinked; unproved regular temp ``U`` (even alongside a non-regular ``live`` dir/symlink) is atomically protected in ``preserved_discard_temp`` against same-pass and future orphan sweeps while non-regular nodes are preserved and settled with ``verify_log`` audit evidence without infinite defer | 0/0 | — |
| C5d | 30-day retention prunes J1 (including before ``prepared`` tx), source edit during host lookup, or live SHA changed | Missing J1 (verified inside ``prepared`` tx) resets to ``count=1``; source edit after host lookup returns ``stale_revision``; SHA mismatch returns ``conflict_user_edited`` with 0 writes | 0/0 | — |
| C6 | Auto-revival on source edit, old ``S2 settled`` -> ``S3`` edit, approved manual recompile (R14-C3), manual reverify on ``discarded`` | Source edit revives ``discarded`` via ``publish_first_card(expected_target_sha=D)`` (``card_image D->G``, ``publish:% updated`` generation); UI preview->apply ``recompile`` allows ``discarded`` in initial read and ``_approved_writer`` pre/post wake; ``reverify`` rejects 422 / ``not_generated``. Accepted boundary (R15-C1): after ambiguous settlement, if an officially downgraded older release replaces the card, that card does not retire on subsequent source deletion | 1/1 (revive/recompile), 0/0 (reverify) | v1.1.12, v1.1.13 compile |
| R15-C2 | Prior ``committed`` cleanup fails unlink transiently -> card revives -> discarded again (J4) | J4 prepares at ``key=target_path`` and commits cleanup at ``key=target_path\\nJ4``; J2 cleanup at ``key=target_path\\nJ2`` is preserved and cleaned independently on recovery | 0/0 | — |
| R15-C3 | Empty compile/verify/refresh/dedup queues, J2 already closed, ``sourceScan.enabled=False``, only ``discard_intent`` (``prepared`` or ``committed``) remains | ``_has_open_wiki_work`` wakes ``laya-compile``; ``selected_execution`` keeps ``_idle_locked=False`` and counts intents in ``_backlog``; ``wiki_compile_worker`` recovers intents and drains with zero external triggers | 0/0 | — |

Accepted boundaries (documented, not blocked in code):
  - R14-C2: Manual user replacement/restoration of host config/cache files.
  - R15-C1: Official downgrade overlapping a mid-discard crash where released compile replaces
    ``D`` with ``V`` before upgrade recovery runs (card stays hidden; editing source recovers),
    or an officially downgraded older release replacing the card after ambiguous discard settlement
    (that card does not retire on subsequent source deletion).
  - #285 ``default_enrollment.py:504``: An older host bundle installed after the bundle check.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import stat
import time

from memvane.wiki.pipeline.discard_recovery import (
    DiscardRecoveryMixin,
    _cleanup_key,
    _dumps,
    _exchange_discard,
    _ExchangeUnsupportedError,
    _fsync_parent_if_safe,
    _loads,
    _temp_name_for,
    _upsert_suppression,
    _wiki_relative_input,
)
from memvane.wiki.pipeline.types import (
    CARD_IMAGE_KIND, DISCARD_INTENT_KIND, EXCHANGE_UNSUPPORTED, FENCE_GLOBAL_PUBLISH,
    UNOWNED_CARD_KIND, VERIFY_VERDICT_KIND, PipelineError,
)
from memvane.wiki.pipeline.review_reload import write_review_suppression
from memvane.wiki.pipeline.verify_queue import reserve_followup, settle_followup


class DiscardExchangeMixin(DiscardRecoveryMixin):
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
            write_review_suppression(cur, target_path, proof, verdict_row, now)
            return True

    def commit_negative_kept_and_finish(self, job_id: str, claim_token: str, target_path: str,
                                        proof: str, verdict_row: dict) -> bool:
        """Atomically record ``verify_verdict`` (with or without ``negativeStreak``) and finish ``done/kept``."""
        now = time.time_ns()
        with self._write_tx() as cur:
            row = cur.execute(
                "SELECT payload_json FROM verify_jobs WHERE job_id=? AND state='claimed' AND claim_token=?",
                (job_id, claim_token),
            ).fetchone()
            if row is None:
                return False
            updated = cur.execute(
                "UPDATE verify_jobs SET state = 'done', reason = 'kept', claim_pid = NULL, "
                "claim_token = NULL, pending_blob = NULL, updated_ns = ? "
                "WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
                (now, job_id, claim_token),
            ).rowcount
            if updated <= 0:
                return False
            write_review_suppression(cur, target_path, proof, verdict_row, now)
            job = json.loads(row['payload_json'])
            # Rule 1: the schedule and terminal verdict share this transaction.
            reserve_followup(cur, self._insert_job, target_path, job_id, job, proof, verdict_row, now)
            settle_followup(cur, target_path, job_id, job, 'done', 'kept', now)
            return True

    def _latest_publish_gen_in_cur(self, cur, target_path: str, expected_sha: str) -> int | None:
        gen = cur.execute(
            "SELECT id, action, row_json FROM card_generations "
            "WHERE target_path = ? AND origin_key LIKE 'publish:%' ORDER BY id DESC LIMIT 1",
            (target_path,),
        ).fetchone()
        if gen is None or gen['action'] not in ('created', 'updated'):
            return None
        gen_row = _loads(gen['row_json'], {})
        if not isinstance(gen_row, dict) or gen_row.get('cardSha256') not in (None, expected_sha):
            return None
        return int(gen['id'])

    def _streak_matches_in_cur(self, cur, prev_row, proof: str, gen_id: int,
                               host_fingerprint: str, target_path: str, job_id: str) -> bool:
        if prev_row is None or prev_row['body_hash'] != proof:
            return False
        payload = _loads(prev_row['payload_json'], {})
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
        j1_row = cur.execute(
            'SELECT rowid FROM verify_jobs WHERE job_id = ? AND target_path = ?',
            (j1_id, target_path),
        ).fetchone()
        if j1_row is None:
            return False
        j2_row = cur.execute(
            'SELECT rowid FROM verify_jobs WHERE job_id = ? AND target_path = ?',
            (job_id, target_path),
        ).fetchone()
        if j2_row is None or j2_row['rowid'] <= j1_row['rowid']:
            return False
        intervening = cur.execute(
            'SELECT 1 FROM verify_jobs WHERE target_path = ? AND rowid > ? AND job_id != ? LIMIT 1',
            (target_path, j1_row['rowid'], job_id),
        ).fetchone()
        return intervening is None

    def inspect_negative_streak(self, root: Path, live: Path, target_path: str, expected_sha: str,
                                proof: str, job_id: str, host_fingerprint: str, text: str, *,
                                auto_writable: bool) -> dict:
        """Evaluate the 6 preconditions of Stage C negative-streak discard (Design §1.2).

        Returns ``{'action': 'discard' | 'first_negative' | 'ambiguous', 'genId': int | None}``.
        """
        from memvane.wiki.pipeline.records import card_image_matches
        if not auto_writable or self.get_suppression(UNOWNED_CARD_KIND, target_path) is not None:
            return {'action': 'ambiguous', 'genId': None}
        if not card_image_matches(Path(root), Path(live), text, store=self, require_read=True):
            return {'action': 'ambiguous', 'genId': None}
        cur = self._conn.cursor()
        gen_id = self._latest_publish_gen_in_cur(cur, target_path, expected_sha)
        if gen_id is None:
            return {'action': 'ambiguous', 'genId': None}
        prev_row = cur.execute(
            'SELECT body_hash, payload_json FROM suppressions WHERE kind = ? AND key = ?',
            (VERIFY_VERDICT_KIND, target_path),
        ).fetchone()
        action = ('discard' if self._streak_matches_in_cur(
            cur, prev_row, proof, gen_id, host_fingerprint, target_path, job_id) else 'first_negative')
        return {'action': action, 'genId': gen_id}

    def has_prepared_discard_intent(self, target_path: str) -> bool:
        row = self.get_suppression(DISCARD_INTENT_KIND, target_path)
        if row is None:
            return False
        payload = row.get('payload')
        return isinstance(payload, dict) and payload.get('state') == 'prepared'

    def pending_discard_intent_count(self, *, schedulable=False) -> int:
        query = 'SELECT COUNT(*) FROM suppressions WHERE kind = ?'
        if schedulable:
            query += " AND COALESCE(json_extract(payload_json, '$.recoveryFailures'), 0) < 2"
        return int(self._conn.execute(query, (DISCARD_INTENT_KIND,)).fetchone()[0])

    def blocked_card_targets(self, project_root, wiki_root):
        root, wiki = Path(project_root), Path(wiki_root)
        targets = {key for key, row in self.suppression_rows(DISCARD_INTENT_KIND).items()
                   if row['payload'].get('state') == 'prepared'}
        targets.update((wiki / row['target_path']).relative_to(root).as_posix()
                       for row in self.open_publish_txns())
        return targets

    def discard_blocks_source(self, revision, target=None):
        def same_source(item):
            collection = revision.get('collection')
            return (isinstance(item, dict) and item.get('path') == revision.get('path')
                    and (collection is None or collection == item.get('collection')))

        for key, row in self.suppression_rows(DISCARD_INTENT_KIND).items():
            payload = row['payload']
            if payload.get('state') != 'prepared':
                continue
            if key == target:
                return True
            sha = revision.get('sha256')
            if any(same_source(item) and (not sha or item.get('sha256') == sha)
                   for item in payload.get('blockedSources', ())):
                return True
            job = self.verify_job(payload.get('jobId'))
            if job and any(same_source(item) for item in job['payload'].get('sourceRevisions') or []):
                return True
        return False

    def bind_discard_source(self, target_path: str, revision: dict) -> None:
        """Remember a real candidate writer's dependency until its prepared intent settles."""
        with self._write_tx() as cur:
            row = cur.execute('SELECT body_hash, payload_json FROM suppressions WHERE kind=? AND key=?',
                              (DISCARD_INTENT_KIND, target_path)).fetchone()
            payload = _loads(row['payload_json'], {}) if row else {}
            if payload.get('state') != 'prepared':
                return
            proof = {key: revision[key] for key in ('collection', 'path', 'sha256')}
            sources = payload.get('blockedSources', [])
            if proof in sources:
                return
            sources = [item for item in sources
                       if (item['collection'], item['path']) != (proof['collection'], proof['path'])]
            _upsert_suppression(cur, DISCARD_INTENT_KIND, target_path, row['body_hash'],
                                {**payload, 'blockedSources': [*sources, proof]}, time.time_ns())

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
            'state': 'committed', 'targetPath': target_path, 'rel': rel, 'jobId': job_id,
            'tempName': temp_name, 'expectedIno': expected_ino, 'expectedSha': expected_sha,
            'targetSha': target_sha,
        }
        with self._write_tx() as cur:
            if not self._card_image_matches_in_cur(cur, target_path, expected_sha, expected_ino):
                raise PipelineError('discard_card_image_mismatch')
            _upsert_suppression(cur, CARD_IMAGE_KIND, target_path, target_sha, {'inode': temp_ino}, now)
            write_review_suppression(cur, target_path, verdict_proof, verdict_row, now)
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
            row = cur.execute('SELECT payload_json FROM verify_jobs WHERE job_id=?', (job_id,)).fetchone()
            if row is not None:
                # Rule 1: settle the receipt and audit before the discard transaction commits.
                settle_followup(cur, target_path, job_id, _loads(row['payload_json'], {}), 'done', 'discarded', now)
            cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?',
                        (DISCARD_INTENT_KIND, prepared_key))
            _upsert_suppression(cur, DISCARD_INTENT_KIND, cleanup_key, target_sha, committed_payload, now)
        return cleanup_key

    def discard_card_exchange(self, project_root: Path | str, wiki_root: Path | str,
                              target_path: str, content: str | bytes, *, expected_sha: str,
                              job_id: str, claim_token: str, host_fingerprint: str,
                              verdict_proof: str, verdict_row: dict, kept_proof: str, kept_row: dict,
                              wiki_rel: Path | str | None = None, expected_proof: str | None = None,
                              expected_gen_id: int | None = None, verify_hosts=None,
                              verify_freshness=None, lock_context=None) -> dict:
        """4-stage locked atomic discard exchange (Design §1.3 & R15-C2)."""
        from memvane.wiki.pipeline.publish import (
            _card_locks, _sha256_file, _unlink_if_present, _validate_target, _write_temp,
        )
        root, wiki = Path(project_root), Path(wiki_root)
        target, rel = _validate_target(wiki, _wiki_relative_input(root, wiki, target_path, wiki_rel))
        payload = content.encode('utf-8') if isinstance(content, str) else bytes(content)
        target_sha = hashlib.sha256(payload).hexdigest()
        locks = lock_context() if lock_context is not None else _card_locks(root)
        with locks:
            pre = self._precheck_discard(target, target_path, expected_sha, job_id, claim_token,
                                         verify_hosts, verify_freshness)
            if pre is not None:
                return pre
            live_ino = _sha256_file(target)[0]
            mode = stat.S_IMODE(target.lstat().st_mode)
            temp_name = _temp_name_for(job_id)
            temp_path, temp_ino, _ = _write_temp(root, wiki, target, temp_name, payload, mode)
            prepared = {
                'state': 'prepared', 'targetPath': target_path, 'rel': rel, 'jobId': job_id,
                'tempName': temp_name, 'tempIno': temp_ino, 'targetSha': target_sha,
                'expectedSha': expected_sha, 'expectedIno': live_ino,
                'hostFingerprint': host_fingerprint, 'verdictProof': verdict_proof,
                'verdictRow': verdict_row,
            }
            prep_err = self._commit_prepared_intent(
                target_path, target_sha, prepared, job_id, claim_token,
                expected_sha=expected_sha, expected_ino=live_ino, expected_proof=expected_proof,
                expected_gen_id=expected_gen_id, host_fingerprint=host_fingerprint,
            )
            if prep_err is not None:
                _unlink_if_present(temp_path)
                _fsync_parent_if_safe(target.parent)
                return prep_err
            return self._execute_discard_stages_2_to_4(
                target, target_path, rel, temp_path, temp_name, temp_ino, target_sha,
                expected_sha, live_ino, job_id, claim_token, verdict_proof, verdict_row,
                kept_proof, kept_row,
            )

    def _precheck_discard(self, target: Path, target_path: str, expected_sha: str,
                          job_id: str, claim_token: str, verify_hosts,
                          verify_freshness=None) -> dict | None:
        from memvane.wiki.pipeline.publish import _sha256_file
        if self.get_fence(FENCE_GLOBAL_PUBLISH) is not None:
            return {'state': 'fenced', 'reason': 'fenced'}
        if verify_hosts is not None and not verify_hosts():
            return {'state': 'wiki_hosts_changed', 'reason': 'wiki_hosts_changed'}
        if verify_freshness is not None:
            fresh_state = verify_freshness()
            if fresh_state in ('stale_revision', 'source_unknown'):
                return {'state': fresh_state, 'reason': fresh_state}
        if self.has_prepared_discard_intent(target_path):
            return {'state': 'aborted', 'reason': 'discard_intent_pending'}
        live = _sha256_file(target)
        if (live is None or live[1] != expected_sha
                or self.get_suppression(UNOWNED_CARD_KIND, target_path) is not None):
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

    def _verify_streak_in_prepared_tx(self, cur, target_path: str, expected_sha: str,
                                      expected_proof: str | None, expected_gen_id: int | None,
                                      host_fingerprint: str, job_id: str) -> dict | None:
        if expected_proof is None:
            return None
        latest_gen = self._latest_publish_gen_in_cur(cur, target_path, expected_sha)
        if latest_gen is None or (expected_gen_id is not None and latest_gen != expected_gen_id):
            return {'state': 'streak_invalidated', 'reason': 'gen_changed', 'genId': latest_gen}
        prev_row = cur.execute(
            'SELECT body_hash, payload_json FROM suppressions WHERE kind = ? AND key = ?',
            (VERIFY_VERDICT_KIND, target_path),
        ).fetchone()
        if not self._streak_matches_in_cur(cur, prev_row, expected_proof, latest_gen,
                                           host_fingerprint, target_path, job_id):
            return {'state': 'streak_invalidated', 'reason': 'streak_changed', 'genId': latest_gen}
        return None

    def _commit_prepared_intent(self, target_path: str, target_sha: str, prepared: dict,
                                job_id: str, claim_token: str, *,
                                expected_sha: str, expected_ino: int,
                                expected_proof: str | None = None,
                                expected_gen_id: int | None = None,
                                host_fingerprint: str = '') -> dict | None:
        """Atomically verify claim, card_image, J1/intervening/genId/streak and write prepared intent."""
        now = time.time_ns()
        with self._write_tx() as cur:
            claimed = cur.execute(
                "SELECT 1 FROM verify_jobs WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
                (job_id, claim_token),
            ).fetchone()
            if claimed is None:
                return {'state': 'claim_lost', 'reason': 'claim_lost'}
            if not self._card_image_matches_in_cur(cur, target_path, expected_sha, expected_ino):
                return {'state': 'conflict_user_edited', 'reason': 'conflict_user_edited'}
            existing = cur.execute(
                'SELECT payload_json FROM suppressions WHERE kind = ? AND key = ?',
                (DISCARD_INTENT_KIND, target_path),
            ).fetchone()
            if existing is not None:
                prev = _loads(existing['payload_json'], {})
                if isinstance(prev, dict) and prev.get('state') == 'prepared':
                    return {'state': 'aborted', 'reason': 'discard_intent_pending'}
            streak_err = self._verify_streak_in_prepared_tx(
                cur, target_path, expected_sha, expected_proof, expected_gen_id,
                host_fingerprint, job_id,
            )
            if streak_err is not None:
                return streak_err
            _upsert_suppression(cur, DISCARD_INTENT_KIND, target_path, target_sha, prepared, now)
            return None

    def _abort_exchange_unsupported(self, target: Path, temp_path: Path, target_path: str,
                                    job_id: str, claim_token: str, kept_proof: str, kept_row: dict) -> dict:
        from memvane.wiki.pipeline.publish import _unlink_if_present
        _unlink_if_present(temp_path)
        _fsync_parent_if_safe(target.parent)
        now = time.time_ns()
        with self._write_tx() as cur:
            cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?',
                        (DISCARD_INTENT_KIND, target_path))
            updated = cur.execute(
                "UPDATE verify_jobs SET state = 'done', reason = 'kept', claim_pid = NULL, "
                "claim_token = NULL, pending_blob = NULL, updated_ns = ? "
                "WHERE job_id = ? AND state = 'claimed' AND claim_token = ?",
                (now, job_id, claim_token),
            ).rowcount
            if updated <= 0:
                return {'state': 'claim_lost', 'reason': 'claim_lost'}
            write_review_suppression(cur, target_path, kept_proof, kept_row, now)
        return {'state': 'aborted', 'reason': EXCHANGE_UNSUPPORTED}

    def _execute_discard_stages_2_to_4(self, target: Path, target_path: str, rel: str, temp_path: Path,
                                       temp_name: str, temp_ino: int, target_sha: str, expected_sha: str,
                                       live_ino: int, job_id: str, claim_token: str,
                                       verdict_proof: str, verdict_row: dict,
                                       kept_proof: str, kept_row: dict) -> dict:
        from memvane.wiki.pipeline.publish import _sha256_file, _unlink_if_present
        try:
            _exchange_discard(temp_path, target, classify_unsupported=True)
        except _ExchangeUnsupportedError:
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
        self._finish_committed_cleanup(cleanup_key, target, temp_path, live_ino, expected_sha,
                                       target_path=target_path, rel=rel)
        return {'state': 'discarded', 'reason': 'discarded'}
