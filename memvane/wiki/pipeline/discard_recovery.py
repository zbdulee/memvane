"""Stage C discard intent filesystem inspection, crash recovery, and orphan temp sweep.

Split from ``discard_exchange.py`` by responsibility so exchange/streak logic and
crash-recovery/cleanup logic stay cohesive and well within module size limits.
"""
from __future__ import annotations

import errno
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
    CARD_IMAGE_KIND, DISCARD_IMAGE_LINK_KIND, DISCARD_INTENT_KIND, DISCARD_ORPHAN_MIN_AGE_SECONDS,
    DISCARD_TEMP_PREFIX, PRESERVED_DISCARD_TEMP_KIND, TEMP_SUFFIX, UNOWNED_CARD_KIND, PipelineError,
)

_DISCARD_TEMP_NAME = re.compile(r'\.discard-([A-Za-z0-9_-]+)\.tmp\Z')
_SAFE_JOB_ID = re.compile(r'[^A-Za-z0-9_-]+')
_MAX_ORPHAN_BYTES = 512 * 1024


class _ExchangeUnsupportedError(OSError):
    """Raised only when the ``rename_exchange`` syscall itself reports unsupported."""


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


def _wiki_relative_input(root: Path, wiki: Path, target_path: str, wiki_rel: Path | str | None = None) -> str:
    """Resolve the wiki-relative path separately from the project-relative ledger key."""
    if wiki_rel is not None:
        return Path(wiki_rel).as_posix()
    try:
        prefix = wiki.resolve().relative_to(root.resolve()).as_posix().rstrip('/') + '/'
        if prefix != '/' and target_path.startswith(prefix):
            return target_path[len(prefix):]
    except ValueError:
        pass
    if target_path.startswith('.memvane/wiki/'):
        return target_path[len('.memvane/wiki/'):]
    return target_path


def _read_orphan_candidate(path: Path) -> tuple[int, str, str] | None:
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
        raw = b''.join(chunks)
        return info.st_ino, hashlib.sha256(raw).hexdigest(), raw.decode('utf-8')
    except (OSError, UnicodeError):
        return None
    finally:
        os.close(fd)


def _is_preserved_orphan(preserved: dict, temp_rel: str, ino: int, sha: str) -> bool:
    guard = preserved.get(temp_rel)
    if not isinstance(guard, dict):
        return False
    payload = guard.get('payload')
    return (guard.get('bodyHash') == sha
            and isinstance(payload, dict)
            and payload.get('inode') == ino)


def _should_unlink_orphan(path: Path, wiki: Path, preserved: dict, orphan_predicate, now: float) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or now - info.st_mtime < DISCARD_ORPHAN_MIN_AGE_SECONDS:
        return False
    candidate = _read_orphan_candidate(path)
    if candidate is None:
        return False
    cand_ino, cand_sha, text = candidate
    temp_rel = path.relative_to(wiki).as_posix()
    if _is_preserved_orphan(preserved, temp_rel, cand_ino, cand_sha):
        return False
    return bool(orphan_predicate(text))


def _fsync_parent_if_safe(parent: Path) -> None:
    """Fsync ``parent`` directory when it exists and is not a symlink (propagates OSError)."""
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        atomic_rename.fsync_dir(parent)


def _inspect_node(path: Path) -> tuple[str, tuple[int, str] | None]:
    """Distinguish absent, confirmed non-regular node (symlink/dir/FIFO), regular file, and transient I/O."""
    from memvane.wiki.pipeline.publish import _sha256_file
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return 'absent', None
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            return 'non_regular', None
        return 'io_error', None
    if not stat.S_ISREG(info.st_mode):
        return 'non_regular', None
    try:
        regular = _sha256_file(path)
    except PipelineError as exc:
        if str(exc) == 'unsafe_publish_file':
            return 'non_regular', None
        return 'io_error', None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENOTDIR):
            return 'non_regular', None
        return 'io_error', None
    if regular is None:
        return 'absent', None
    return 'regular', regular


def _validate_recovery_paths(wiki: Path, rel_raw: str) -> tuple[str, Path | None, str | None]:
    """Validate wiki root and parent path without rejecting a non-regular leaf target."""
    if wiki.is_symlink() or not wiki.is_absolute():
        return 'unsafe_root', None, None
    rel = Path(rel_raw)
    if rel.is_absolute() or '..' in rel.parts or any(part.startswith('.') for part in rel.parts):
        return 'invalid_rel', None, None
    cursor = wiki
    for part in rel.parts[:-1]:
        cursor = cursor / part
        try:
            info = os.lstat(cursor)
        except FileNotFoundError:
            continue
        except OSError:
            return 'io_error', None, None
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            return 'non_regular_parent', None, rel.as_posix()
    return 'ok', wiki / rel, rel.as_posix()


def _exchange_discard(temp_path: Path, target: Path, *, classify_unsupported: bool = False) -> None:
    """Atomically exchange ``temp_path`` and ``target``, isolating syscall-unsupported from fsync."""
    from memvane.wiki.pipeline.publish import EXCHANGE_UNSUPPORTED_ERRNOS, _parent_fd
    parent = _parent_fd(target)
    try:
        try:
            atomic_rename.rename_exchange(parent, temp_path.name, parent, target.name)
        except OSError as exc:
            if classify_unsupported and exc.errno in EXCHANGE_UNSUPPORTED_ERRNOS:
                raise _ExchangeUnsupportedError(exc.errno, exc.strerror) from exc
            raise
        os.fsync(parent)
    finally:
        os.close(parent)


def _sweep_orphan_discard_temps(store, wiki: Path, orphan_predicate) -> int:
    """Remove unowned ``.discard-*.tmp`` older than 60s only when bytes prove a discarded card."""
    if orphan_predicate is None or not wiki.is_dir() or wiki.is_symlink():
        return 0
    rows = store.suppression_rows(DISCARD_INTENT_KIND)
    preserved = store.suppression_rows(PRESERVED_DISCARD_TEMP_KIND)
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
            if not _should_unlink_orphan(path, wiki, preserved, orphan_predicate, now):
                continue
            try:
                os.unlink(path)
                atomic_rename.fsync_dir(path.parent)
                removed += 1
            except OSError:
                # 3번 기준: 남은 orphan temp는 다음 회차의 sweep이 다시 제거한다.
                continue
    return removed


class DiscardRecoveryMixin:
    """Crash recovery, Stage 4 cleanup, and non-regular node settlement for discard intents."""

    def _delete_discard_intent(self, key: str) -> None:
        with self._write_tx() as cur:
            cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?',
                        (DISCARD_INTENT_KIND, key))

    def _settle_intent_tx(self, key: str, target_path: str, reason: str,
                          *, state: str, live_kind: str | None = None,
                          temp_kind: str | None = None,
                          live_info: tuple[int, str] | None = None,
                          preserve_temp: tuple[str, int, str] | None = None,
                          image_link: tuple[int, str, int, str] | None = None) -> None:
        """Atomically record audit evidence, optional temp/ownership guards, and drop the intent."""
        payload = {
            'result': 'discard_recovery_settled', 'reason': reason, 'targetPath': target_path,
            'intentKey': key, 'intentState': state,
            **({'liveKind': live_kind} if live_kind is not None else {}),
            **({'tempKind': temp_kind} if temp_kind is not None else {}),
            **({'liveInode': live_info[0], 'liveSha': live_info[1]} if live_info is not None else {}),
            **({'tempRel': preserve_temp[0], 'tempInode': preserve_temp[1], 'tempSha': preserve_temp[2]}
               if preserve_temp is not None else {}),
        }
        now = time.time_ns()
        with self._write_tx() as cur:
            cur.execute(
                'INSERT INTO audit_events(kind, target_path, source_path, body_hash, payload_json, created_ns) '
                'VALUES(?, ?, NULL, NULL, ?, ?)',
                ('verify_log', target_path, _dumps(payload), now),
            )
            if preserve_temp is not None:
                temp_rel, temp_ino, temp_sha = preserve_temp
                _upsert_suppression(cur, PRESERVED_DISCARD_TEMP_KIND, temp_rel, temp_sha, {
                    'inode': temp_ino, 'targetPath': target_path, 'reason': reason,
                }, now)
            if image_link is not None:
                from_ino, from_sha, to_ino, to_sha = image_link
                _upsert_suppression(cur, DISCARD_IMAGE_LINK_KIND, target_path, to_sha, {
                    'fromInode': from_ino, 'fromSha': from_sha,
                    'toInode': to_ino, 'toSha': to_sha, 'reason': reason,
                }, now)
            cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?',
                        (DISCARD_INTENT_KIND, key))

    def _finish_committed_cleanup(self, cleanup_key: str, target: Path, temp_path: Path,
                                  expected_ino: int, expected_sha: str,
                                  *, target_path: str = '', rel: str = '') -> bool:
        """Stage 4 & committed-intent recovery: unlink displaced S temp + fsync_dir -> delete intent.

        Confirmed non-regular nodes (symlinks, directories, FIFOs) and unproved regular temps
        are preserved with persistent protection and audit evidence instead of looping forever.
        """
        kind, temp_info = _inspect_node(temp_path)
        if kind == 'io_error':
            return False
        key_target = target_path or cleanup_key.split('\n', 1)[0]
        if kind == 'non_regular':
            self._settle_intent_tx(
                cleanup_key, key_target, 'non_regular_temp_node',
                state='committed', temp_kind='non_regular',
            )
            return True
        if kind == 'absent':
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
        # Unexpected regular bytes/inode at temp path: preserve file from future sweeps and settle.
        temp_rel = Path(rel).with_name(temp_path.name).as_posix() if rel else temp_path.name
        preserve = (temp_rel, temp_info[0], temp_info[1]) if temp_info is not None else None
        self._settle_intent_tx(
            cleanup_key, key_target, 'unproved_committed_regular_temp',
            state='committed', temp_kind='regular', preserve_temp=preserve,
        )
        return True

    def recover_discard_intents(self, project_root: Path | str, wiki_root: Path | str, *,
                                lock_context=None, orphan_predicate=None) -> dict:
        """Settle interrupted ``discard_intent`` rows (independent of J2 state) and sweep orphans."""
        from memvane.wiki.pipeline.publish import _card_locks
        report = {
            'rolledForward': 0, 'rolledBack': 0, 'cleaned': 0,
            'settledNonRegular': 0, 'settledAmbiguous': 0, 'deferred': 0, 'orphansRemoved': 0,
        }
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
                previous = report['deferred']
                try:
                    self._recover_one_discard_intent(root, wiki, row_key, payload, report)
                except (PipelineError, OSError, KeyError, TypeError, ValueError, sqlite3.Error):
                    report['deferred'] += 1
                if report['deferred'] > previous:
                    # Rule 3: a failed park leaves the explicit intent eligible for recovery.
                    self._park_unobservable_discard(row_key, row, payload)
            if orphan_predicate is not None:
                report['orphansRemoved'] = _sweep_orphan_discard_temps(self, wiki, orphan_predicate)
        return report

    def _park_unobservable_discard(self, key, row, payload):
        # The intent still fences publication. Ordinary wakes can re-observe it,
        # while two unchanged I/O failures stop self-scheduling this recovery.
        failures = payload.get('recoveryFailures', 0)
        if failures >= 2 or payload.get('state') not in ('prepared', 'committed'):
            return
        with self._write_tx() as cur:
            if self.get_suppression(DISCARD_INTENT_KIND, key) != {
                    'bodyHash': row['bodyHash'], 'payload': payload}:
                return
            now = time.time_ns()
            _upsert_suppression(cur, DISCARD_INTENT_KIND, key, row['bodyHash'],
                                {**payload, 'recoveryFailures': failures + 1}, now)
            if failures == 1:
                diagnostic = {'targetPath': payload.get('targetPath'),
                              'result': 'discard_recovery_held', 'reason': 'discard_recovery_unobservable'}
                cur.execute('INSERT INTO audit_events(kind,target_path,payload_json,created_ns) VALUES(?,?,?,?)',
                            ('verify_log', diagnostic['targetPath'], _dumps(diagnostic), now))

    def _recover_one_discard_intent(self, root: Path, wiki: Path, row_key: str,
                                    payload: dict, report: dict) -> None:
        state = str(payload.get('state') or '')
        rel_raw = payload.get('rel')
        target_path = payload.get('targetPath') or row_key.split('\n', 1)[0]
        if not isinstance(rel_raw, str) or not rel_raw:
            rel_raw = _wiki_relative_input(root, wiki, target_path)
        temp_name = payload.get('tempName')
        if not isinstance(temp_name, str) or not _DISCARD_TEMP_NAME.fullmatch(temp_name):
            self._delete_discard_intent(row_key)
            report['cleaned'] += 1
            return
        path_status, target, rel = _validate_recovery_paths(wiki, rel_raw)
        if path_status == 'io_error' or path_status == 'unsafe_root':
            report['deferred'] += 1
            return
        if path_status in ('invalid_rel', 'non_regular_parent') or target is None or rel is None:
            self._settle_intent_tx(row_key, target_path, path_status, state=state or 'unknown')
            report['settledNonRegular'] += 1
            return
        temp_path = target.with_name(temp_name)
        if state == 'committed':
            if self._finish_committed_cleanup(row_key, target, temp_path,
                                              payload.get('expectedIno'), payload.get('expectedSha'),
                                              target_path=target_path, rel=rel):
                report['cleaned'] += 1
            else:
                report['deferred'] += 1
            return
        if state != 'prepared':
            self._delete_discard_intent(row_key)
            report['cleaned'] += 1
            return
        self._recover_prepared_discard(target, target_path, rel, temp_path, row_key, payload, report)

    def _recover_prepared_live_d(self, target: Path, target_path: str, rel: str, temp_path: Path,
                                 temp_kind: str, temp_info: tuple[int, str] | None,
                                 row_key: str, payload: dict, s_pair: tuple, d_pair: tuple,
                                 report: dict) -> None:
        from memvane.wiki.pipeline.publish import _sha256_file, _unlink_if_present
        img = self.get_suppression(CARD_IMAGE_KIND, target_path)
        unowned = self.get_suppression(UNOWNED_CARD_KIND, target_path) is not None
        img_ok = (not unowned and img is not None and img['bodyHash'] == s_pair[1]
                  and img['payload'] == {'inode': s_pair[0]})
        if temp_kind != 'regular' or temp_info != s_pair:
            # Displaced S is not proved at temp_path: never swap an unproved file into live
            # and never commit D to card_image/verify_verdict. Preserve live and temp (protecting
            # unproved regular temp from future orphan sweeps) and, when card_image still proves S,
            # record S->D link evidence so a later approved publish can continue ownership.
            reason = {
                'regular': 'unproved_displaced_regular_temp',
                'non_regular': 'unproved_displaced_non_regular_temp',
                'absent': 'unproved_displaced_absent_temp',
            }.get(temp_kind, 'unproved_displaced_temp')
            preserve = (
                (Path(rel).with_name(temp_path.name).as_posix(), temp_info[0], temp_info[1])
                if temp_kind == 'regular' and temp_info is not None else None
            )
            link = (int(s_pair[0]), str(s_pair[1]), int(d_pair[0]), str(d_pair[1])) if img_ok else None
            self._settle_intent_tx(
                row_key, target_path, reason, state='prepared', live_kind='regular',
                temp_kind=temp_kind, live_info=(int(d_pair[0]), str(d_pair[1])),
                preserve_temp=preserve, image_link=link,
            )
            report['settledNonRegular' if temp_kind == 'non_regular' else 'settledAmbiguous'] += 1
            return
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
            self._finish_committed_cleanup(cleanup_key, target, temp_path, int(s_pair[0]), str(s_pair[1]),
                                           target_path=target_path, rel=rel)
            report['rolledForward'] += 1
            return
        _exchange_discard(temp_path, target)
        if _sha256_file(temp_path) == d_pair:
            _unlink_if_present(temp_path)
            _fsync_parent_if_safe(target.parent)
        self._delete_discard_intent(row_key)
        report['rolledBack'] += 1

    def _settle_prepared_non_d(self, target_path: str, rel: str, temp_path: Path, row_key: str,
                               live_kind: str, temp_kind: str, temp_info: tuple[int, str] | None,
                               *, unproved_regular: bool, reason_regular: str,
                               reason_non_regular: str, report: dict) -> None:
        preserve = (
            (Path(rel).with_name(temp_path.name).as_posix(), temp_info[0], temp_info[1])
            if unproved_regular and temp_kind == 'regular' and temp_info is not None else None
        )
        if temp_kind == 'non_regular' or live_kind == 'non_regular':
            self._settle_intent_tx(row_key, target_path, reason_non_regular,
                                   state='prepared', live_kind=live_kind, temp_kind=temp_kind,
                                   preserve_temp=preserve)
            report['settledNonRegular'] += 1
            return
        if preserve is not None:
            self._settle_intent_tx(row_key, target_path, reason_regular, state='prepared',
                                   live_kind=live_kind, temp_kind='regular',
                                   preserve_temp=preserve)
            report['rolledBack'] += 1
            return
        self._delete_discard_intent(row_key)
        report['rolledBack'] += 1

    def _recover_prepared_discard(self, target: Path, target_path: str, rel: str, temp_path: Path,
                                  row_key: str, payload: dict, report: dict) -> None:
        from memvane.wiki.pipeline.publish import _unlink_if_present
        live_kind, live_info = _inspect_node(target)
        temp_kind, temp_info = _inspect_node(temp_path)
        if live_kind == 'io_error' or temp_kind == 'io_error':
            report['deferred'] += 1
            return
        s_pair = (payload.get('expectedIno'), payload.get('expectedSha'))
        d_pair = (payload.get('tempIno'), payload.get('targetSha'))
        if live_kind == 'regular' and live_info == s_pair:
            if temp_kind == 'regular' and temp_info == d_pair:
                _unlink_if_present(temp_path)
                _fsync_parent_if_safe(target.parent)
            self._settle_prepared_non_d(
                target_path, rel, temp_path, row_key, live_kind, temp_kind, temp_info,
                unproved_regular=(temp_kind == 'regular' and temp_info != d_pair),
                reason_regular='unproved_rollback_regular_temp',
                reason_non_regular='non_regular_temp_node', report=report,
            )
            return
        if live_kind == 'regular' and live_info == d_pair:
            self._recover_prepared_live_d(target, target_path, rel, temp_path, temp_kind,
                                          temp_info, row_key, payload, s_pair, d_pair, report)
            return
        # live matches neither S nor D (user edit/deletion, non-regular node, or accepted R15-C1):
        # preserve live and card_image; unlink temp only if regular bytes match S or D.
        if temp_kind == 'regular' and temp_info in (d_pair, s_pair):
            _unlink_if_present(temp_path)
            _fsync_parent_if_safe(target.parent)
        self._settle_prepared_non_d(
            target_path, rel, temp_path, row_key, live_kind, temp_kind, temp_info,
            unproved_regular=(temp_kind == 'regular' and temp_info not in (d_pair, s_pair)),
            reason_regular='unproved_orphan_regular_temp',
            reason_non_regular='non_regular_node', report=report,
        )
