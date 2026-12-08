"""Durable detachment, recovery, and sync for age-pruned card images."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import time
import uuid

from memvane.kernel.atomic_rename import fsync_dir, rename_noreplace
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace

RETIRE_INTENTS_KEY = 'retirement.intents.v1'
RETIRE_RECEIPTS_KEY = 'retirement.receipts.v1'
RETIRE_ABORTED_KEY = 'retirement.aborted.v1'
_RETIRE_META_KEYS = (RETIRE_RECEIPTS_KEY, RETIRE_ABORTED_KEY, RETIRE_INTENTS_KEY)
_RETIRE_TEMP_RE = re.compile(r'\.retire-[a-f0-9]{32}\.tmp\Z')
_DIGEST_RE = re.compile(r'[a-f0-9]{64}\Z')
_MAX_CARD_BYTES = 5_000_000
_MAX_RETIRE_SCAN = 20_000


def compatible_revisions(root, revisions, compile_cfg):
    """Return only continuously observed revisions with an exact 1.1.x guard."""
    verify = compile_cfg.get('verify')
    enabled = not isinstance(verify, dict) or verify.get('enabled', True)
    try:
        max_chars = int(compile_cfg.get('maxSourceChars', 12000) or 12000)
        return _read_compatible_revisions(root, revisions, enabled, max_chars)
    except (OSError, TypeError, ValueError):
        return None


def _read_compatible_revisions(root, revisions, enabled, max_chars):
    guarded = []
    for revision in revisions:
        source = root / revision['path']
        if source.resolve() != source or not source.is_relative_to(root):
            return None
        try:
            before = source.lstat()
        except FileNotFoundError:
            continue  # Missing sources end the prior revision's continuity.
        if not stat.S_ISREG(before.st_mode):
            return None
        if before.st_size != revision['size']:
            continue  # A different byte length proves a different revision.
        limit = min(max_chars * 4, 5_000_000)
        if before.st_size > limit:
            return None
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
        with os.fdopen(os.open(source, flags), 'rb') as handle:
            data = handle.read(limit + 1)
            after = os.fstat(handle.fileno())
        named = source.lstat()
        if not (before.st_ino == after.st_ino == named.st_ino
                and before.st_ctime_ns == after.st_ctime_ns == named.st_ctime_ns
                and before.st_size == len(data)):
            return None
        digest = hashlib.sha256(data).hexdigest()
        if digest != revision['sha256']:
            continue
        if not enabled or len(data.decode('utf-8')) >= max_chars:
            return None
        guarded.append({**revision, 'compatHash': digest[:32]})
    return guarded


def _move(source: Path, target: Path) -> None:
    fd = os.open(source.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    try:
        rename_noreplace(fd, source.name, target.name)
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove_temp(root, temp, intent) -> bool:
    if not os.path.lexists(temp):
        return True
    if not pipeline.prune_files(root, intent)[2]:
        return False
    temp.unlink()
    fsync_dir(temp.parent)
    return True


def detach(root, card, data: bytes, inode: int, revisions, *, allowed=None) -> str:
    """Move the exact image to its recorded private name, then commit the receipts."""
    target = card.relative_to(root).as_posix()
    intent = {'targetPath': target, 'tempName': f'.prune-{uuid.uuid4().hex}.tmp',
              'cardSha': hashlib.sha256(data).hexdigest(), 'inode': inode, 'revisions': revisions}
    live, temp, _ = pipeline.prune_files(root, intent)
    if not pipeline.record_pruned_revisions(root, target, revisions, deleted=False, identity=intent):
        return 'prune_suppression_unavailable'
    try:
        if allowed is not None and not allowed():
            pipeline.clear_prune_intent(root, intent)
            return 'held'
        _move(live, temp)
        if not pipeline.prune_files(root, intent)[2]:
            if not os.path.lexists(live):
                _move(temp, live)
            pipeline.clear_prune_intent(root, intent)
            return 'changed' if not os.path.lexists(temp) else 'prune_detach_conflict'
        if not pipeline.record_pruned_revisions(root, target, revisions, deleted=True, identity=intent):
            return 'deleted_unconfirmed'
        _remove_temp(root, temp, intent)
        return 'deleted'
    except (OSError, ValueError, sqlite3.Error):
        return 'deleted_unconfirmed' if pipeline.prune_files(root, intent)[2] else 'blocked'


def _recover_one(root, wiki_root, intent, log):
    live, temp, detached = pipeline.prune_files(root, intent)
    if not live.is_relative_to(wiki_root):
        raise ValueError('prune_target_outside_wiki')
    if intent['state'] == 'prepared':
        if not detached:
            if os.path.lexists(temp):
                if not os.path.lexists(live):
                    _move(temp, live)
                else:
                    log('PRUNE prune_detach_conflict: retained conflicting card image')
            pipeline.clear_prune_intent(root, intent)
            return
        fsync_dir(temp.parent)
        if not pipeline.record_pruned_revisions(
                root, intent['targetPath'], intent['revisions'], deleted=True, identity=intent):
            return
    if not _remove_temp(root, temp, intent):
        log('PRUNE prune_detach_conflict: retained changed detached image')


def recover(root, wiki_root, selected, log) -> bool:
    """Resolve intents left by interrupted runs, including a missing sync wake."""
    try:
        if not pipeline.pending_prunes(root):
            return False
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            workspace.recheck(selected)
            for intent in pipeline.pending_prunes(root):
                try:
                    _recover_one(root, wiki_root, intent, log)
                except (KeyError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
                    log(f'PRUNE recovery deferred: {type(exc).__name__}')
        return True
    except (OSError, ValueError, sqlite3.Error) as exc:
        log(f'PRUNE recovery deferred: {type(exc).__name__}')
        return False


def request_pending_sync(root, selected, log) -> None:
    try:
        pending = [intent for intent in pipeline.pending_prunes(root) if intent.get('state') == 'deleted']
        if pending and workspace.request_sync(root, selected):
            for intent in pending:
                _, _, detached = pipeline.prune_files(root, intent)
                if not detached:
                    pipeline.clear_prune_intent(root, intent)
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        log(f'PRUNE sync deferred: {type(exc).__name__}')


def archive_digest(root: Path, card: Path, text: str, proof_hash: str) -> str:
    """Content-addressed archive key matching ``wiki/card/archive.archive_card``."""
    return hashlib.sha256((card.relative_to(root).as_posix() + '\0' + proof_hash + '\0' + text).encode()).hexdigest()


def read_regular_bytes(path: Path, max_bytes: int = _MAX_CARD_BYTES) -> tuple[os.stat_result, bytes] | None:
    """Open regular non-symlink ``path`` without blocking and return ``(stat, bytes)``."""
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        with os.fdopen(os.dup(fd), 'rb') as handle:
            data = handle.read(max_bytes + 1)
    finally:
        os.close(fd)
    return None if len(data) > max_bytes else (info, data)


def _parse_meta_dict(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_meta_dict_strict(raw: str | None, key: str) -> dict:
    """Parse a JSON dict from ``pipeline_meta``; raise ``ValueError`` on corrupt payload."""
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f'invalid_meta_dict:{key}')
    return parsed


def _dump_meta_dict(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _read_meta_dict(store, key: str) -> dict:
    return _parse_meta_dict(store.meta_get(key))


def _receipt_confirmed(record) -> bool:
    """True for confirmed retirement receipts (pre-state records default to confirmed)."""
    return isinstance(record, dict) and record.get('state', 'confirmed') == 'confirmed'


def record_archive_aborted(root: Path, digest: str, target_rel: str, reason: str) -> None:
    """Mark an archive-only/rolled-back digest so it is never counted as a completed retirement."""
    def update(current: dict[str, str | None]) -> dict[str, str]:
        receipts = _parse_meta_dict(current.get(RETIRE_RECEIPTS_KEY))
        if _receipt_confirmed(receipts.get(digest)):
            return {}
        aborted = _parse_meta_dict(current.get(RETIRE_ABORTED_KEY))
        aborted[digest] = {'path': target_rel, 'reason': reason, 'at': time.time_ns()}
        return {RETIRE_ABORTED_KEY: _dump_meta_dict(aborted)}

    try:
        with pipeline.open_pipeline(root) as store:
            store.meta_update_many((RETIRE_RECEIPTS_KEY, RETIRE_ABORTED_KEY), update)
    except (OSError, ValueError, sqlite3.Error):
        pass


def _save_retire_intent(root: Path, intent: dict) -> bool:
    def update(current: dict[str, str | None]) -> dict[str, str]:
        intents = _parse_meta_dict(current.get(RETIRE_INTENTS_KEY))
        intents[intent['tempName']] = intent
        return {RETIRE_INTENTS_KEY: _dump_meta_dict(intents)}

    try:
        with pipeline.open_pipeline(root) as store:
            store.meta_update_many((RETIRE_INTENTS_KEY,), update)
        return True
    except (OSError, ValueError, sqlite3.Error):
        return False


def _commit_retire_receipt(root: Path, intent: dict, *, confirmed: bool = False) -> bool:
    """Persist an unconfirmed retirement receipt before removing the detached temp file."""
    def update(current: dict[str, str | None]) -> dict[str, str]:
        receipts = _parse_meta_dict(current.get(RETIRE_RECEIPTS_KEY))
        receipts[intent['archiveDigest']] = {
            'path': intent['targetPath'], 'cardSha': intent['cardSha'],
            'proofHash': intent['proofHash'], 'reason': intent['reason'],
            'retiredAt': time.time_ns(),
            'state': 'confirmed' if confirmed else 'unconfirmed',
        }
        changes = {RETIRE_RECEIPTS_KEY: _dump_meta_dict(receipts)}
        intents = _parse_meta_dict(current.get(RETIRE_INTENTS_KEY))
        if intent['tempName'] in intents:
            intents[intent['tempName']] = {**intent, 'state': 'committed'}
            changes[RETIRE_INTENTS_KEY] = _dump_meta_dict(intents)
        aborted = _parse_meta_dict(current.get(RETIRE_ABORTED_KEY))
        if aborted.pop(intent['archiveDigest'], None) is not None:
            changes[RETIRE_ABORTED_KEY] = _dump_meta_dict(aborted)
        return changes

    try:
        with pipeline.open_pipeline(root) as store:
            store.meta_update_many(_RETIRE_META_KEYS, update)
        return True
    except (OSError, ValueError, sqlite3.Error):
        return False


def _confirm_retire_receipt(root: Path, intent: dict) -> bool:
    """Promote an unconfirmed receipt to confirmed and clear its intent after dir fsync."""
    digest = intent['archiveDigest']

    def update(current: dict[str, str | None]) -> dict[str, str]:
        receipts = _parse_meta_dict(current.get(RETIRE_RECEIPTS_KEY))
        existing = receipts.get(digest)
        base = existing if isinstance(existing, dict) else {
            'path': intent['targetPath'], 'cardSha': intent['cardSha'],
            'proofHash': intent['proofHash'], 'reason': intent['reason'],
            'retiredAt': time.time_ns(),
        }
        receipts[digest] = {**base, 'state': 'confirmed', 'confirmedAt': time.time_ns()}
        changes = {RETIRE_RECEIPTS_KEY: _dump_meta_dict(receipts)}
        intents = _parse_meta_dict(current.get(RETIRE_INTENTS_KEY))
        if intents.pop(intent['tempName'], None) is not None:
            changes[RETIRE_INTENTS_KEY] = _dump_meta_dict(intents)
        aborted = _parse_meta_dict(current.get(RETIRE_ABORTED_KEY))
        if aborted.pop(digest, None) is not None:
            changes[RETIRE_ABORTED_KEY] = _dump_meta_dict(aborted)
        return changes

    try:
        with pipeline.open_pipeline(root) as store:
            store.meta_update_many(_RETIRE_META_KEYS, update)
        return True
    except (OSError, ValueError, sqlite3.Error):
        return False


def _abort_unconfirmed_receipt(root: Path, intent: dict, reason: str) -> None:
    """Drop an unconfirmed receipt when recovery sees the active card still intact."""
    digest = intent['archiveDigest']

    def update(current: dict[str, str | None]) -> dict[str, str]:
        changes: dict[str, str] = {}
        receipts = _parse_meta_dict(current.get(RETIRE_RECEIPTS_KEY))
        if digest in receipts and not _receipt_confirmed(receipts[digest]):
            receipts.pop(digest, None)
            changes[RETIRE_RECEIPTS_KEY] = _dump_meta_dict(receipts)
        aborted = _parse_meta_dict(current.get(RETIRE_ABORTED_KEY))
        aborted[digest] = {'path': intent['targetPath'], 'reason': reason, 'at': time.time_ns()}
        changes[RETIRE_ABORTED_KEY] = _dump_meta_dict(aborted)
        intents = _parse_meta_dict(current.get(RETIRE_INTENTS_KEY))
        if intents.pop(intent['tempName'], None) is not None:
            changes[RETIRE_INTENTS_KEY] = _dump_meta_dict(intents)
        return changes

    try:
        with pipeline.open_pipeline(root) as store:
            store.meta_update_many(_RETIRE_META_KEYS, update)
    except (OSError, ValueError, sqlite3.Error):
        pass


def _clear_intent_and_record_aborted(root: Path, temp_name: str, digest: str,
                                     target_rel: str, reason: str) -> None:
    """Atomically clear a detached intent and record its digest as aborted."""
    def update(current: dict[str, str | None]) -> dict[str, str]:
        changes: dict[str, str] = {}
        intents = _parse_meta_dict(current.get(RETIRE_INTENTS_KEY))
        if temp_name and intents.pop(temp_name, None) is not None:
            changes[RETIRE_INTENTS_KEY] = _dump_meta_dict(intents)
        if digest:
            receipts = _parse_meta_dict(current.get(RETIRE_RECEIPTS_KEY))
            if not _receipt_confirmed(receipts.get(digest)):
                aborted = _parse_meta_dict(current.get(RETIRE_ABORTED_KEY))
                aborted[digest] = {'path': target_rel, 'reason': reason, 'at': time.time_ns()}
                changes[RETIRE_ABORTED_KEY] = _dump_meta_dict(aborted)
        return changes

    try:
        with pipeline.open_pipeline(root) as store:
            store.meta_update_many(_RETIRE_META_KEYS, update)
    except (OSError, ValueError, sqlite3.Error):
        pass


def _clear_retire_intent(root: Path, temp_name: str) -> None:
    def update(current: dict[str, str | None]) -> dict[str, str]:
        intents = _parse_meta_dict(current.get(RETIRE_INTENTS_KEY))
        if intents.pop(temp_name, None) is not None:
            return {RETIRE_INTENTS_KEY: _dump_meta_dict(intents)}
        return {}

    try:
        with pipeline.open_pipeline(root) as store:
            store.meta_update_many((RETIRE_INTENTS_KEY,), update)
    except (OSError, ValueError, sqlite3.Error):
        pass


def _matches_detached(temp: Path, expected_inode: int, expected_bytes: bytes) -> bool:
    try:
        loaded = read_regular_bytes(temp)
    except OSError:
        return False
    return loaded is not None and loaded[0].st_ino == expected_inode and loaded[1] == expected_bytes


def _matches_detached_sha(temp: Path, expected_inode: int, expected_sha: str) -> bool:
    try:
        loaded = read_regular_bytes(temp)
    except OSError:
        return False
    if loaded is None or loaded[0].st_ino != expected_inode:
        return False
    return hashlib.sha256(loaded[1]).hexdigest() == expected_sha


def _rollback_temp(live: Path, temp: Path) -> None:
    if not os.path.lexists(temp) or os.path.lexists(live):
        return
    try:
        _move(temp, live)
    except OSError:
        pass


def _abort_detached(root: Path, card: Path, temp: Path, temp_name: str,
                    digest: str, target: str, reason: str) -> str:
    _rollback_temp(card, temp)
    _clear_intent_and_record_aborted(root, temp_name, digest, target, reason)
    return reason


def _move_retire(source: Path, target: Path) -> bool:
    """Atomically detach ``source`` to ``target``; returns whether directory fsync succeeded."""
    fd = os.open(source.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    try:
        rename_noreplace(fd, source.name, target.name)
        try:
            os.fsync(fd)
            return True
        except OSError:
            return False
    finally:
        os.close(fd)


def _finalize_detached(root: Path, card: Path, temp: Path, intent: dict,
                       inode: int, data: bytes, *, dir_synced: bool) -> str:
    if not _matches_detached(temp, inode, data):
        _clear_retire_intent(root, intent['tempName'])
        return 'retired_unconfirmed'
    try:
        temp.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        # Leave intent and unconfirmed receipt so recover_retirements retries unlink & fsync.
        return 'retired_unconfirmed'
    try:
        fsync_dir(card.parent)
    except OSError:
        # Leave intent and unconfirmed receipt so recover_retirements confirms dir durability.
        return 'retired_unconfirmed'
    if not dir_synced:
        # Detach fsync did not complete; leave intent and unconfirmed receipt for recovery.
        return 'retired_unconfirmed'
    return 'retired' if _confirm_retire_receipt(root, intent) else 'retired_unconfirmed'


def retire_detach_and_commit(root: Path, card: Path, data: bytes, inode: int, *,
                             archive_hash: str, reason: str,
                             post_detach_check=None) -> str:
    """Safely detach ``card`` via private rename, reverify inode/full bytes, commit receipt, then unlink."""
    target = card.relative_to(root).as_posix()
    digest = archive_digest(root, card, data.decode('utf-8'), archive_hash)
    temp_name = f'.retire-{uuid.uuid4().hex}.tmp'
    temp = card.with_name(temp_name)
    intent = {
        'targetPath': target, 'tempName': temp_name,
        'cardSha': hashlib.sha256(data).hexdigest(), 'inode': inode,
        'archiveDigest': digest, 'proofHash': archive_hash,
        'reason': reason, 'state': 'prepared',
    }
    if not _save_retire_intent(root, intent):
        record_archive_aborted(root, digest, target, 'intent_unavailable')
        return 'blocked'
    try:
        dir_synced = _move_retire(card, temp)
    except FileNotFoundError:
        _clear_intent_and_record_aborted(root, temp_name, digest, target, 'gone')
        return 'gone'
    except OSError:
        _clear_intent_and_record_aborted(root, temp_name, digest, target, 'detach_failed')
        return 'blocked'
    if not _matches_detached(temp, inode, data):
        _abort_detached(root, card, temp, temp_name, digest, target, 'card_changed')
        return 'blocked'
    if post_detach_check is not None:
        try:
            err = post_detach_check()
        except ValueError:
            _abort_detached(root, card, temp, temp_name, digest, target, 'route_changed')
            raise
        if err is not None:
            return _abort_detached(root, card, temp, temp_name, digest, target, err)
    if not _matches_detached(temp, inode, data):
        _abort_detached(root, card, temp, temp_name, digest, target, 'card_changed')
        return 'blocked'
    if not _commit_retire_receipt(root, intent):
        _abort_detached(root, card, temp, temp_name, digest, target, 'receipt_failed')
        return 'blocked'
    return _finalize_detached(root, card, temp, intent, inode, data, dir_synced=dir_synced)


def _valid_retire_intent(root: Path, wiki_root: Path, intent: dict) -> tuple[Path, Path] | None:
    target = intent.get('targetPath')
    name = intent.get('tempName')
    sha = intent.get('cardSha')
    inode = intent.get('inode')
    if (not isinstance(target, str) or not isinstance(name, str) or not isinstance(sha, str)
            or type(inode) is not int or inode <= 0 or not _RETIRE_TEMP_RE.fullmatch(name)
            or not _DIGEST_RE.fullmatch(sha)):
        return None
    rel = PurePosixPath(target)
    if rel.is_absolute() or not rel.parts or any(part in ('', '.', '..') for part in rel.parts):
        return None
    live = root / rel
    if not live.is_relative_to(wiki_root) or live.parent.resolve() != live.parent:
        return None
    return live, live.with_name(name)


def _recover_committed_retirement(root: Path, wiki_root: Path, live: Path, temp: Path,
                                  intent: dict, log) -> int:
    if os.path.lexists(temp):
        if not _matches_detached_sha(temp, intent['inode'], intent['cardSha']):
            log('RETIRE detach_conflict: retained changed detached image')
            _clear_retire_intent(root, intent['tempName'])
            return 0
        temp.unlink()
        fsync_dir(temp.parent)
    else:
        state, active_bytes = _active_card_state(root, intent['targetPath'])
        if (state == 'present' and active_bytes is not None
                and hashlib.sha256(active_bytes).hexdigest() == intent['cardSha']):
            _abort_unconfirmed_receipt(root, intent, 'live_card_still_present')
            return 0
        if state == 'unknown':
            raise OSError('active_card_state_unknown')
        fsync_dir(live.parent if live.parent.is_dir() else wiki_root)
    if not _confirm_retire_receipt(root, intent):
        raise OSError('confirm_receipt_failed')
    return 1


def _recover_one_retirement(root: Path, wiki_root: Path, intent: dict, receipts: dict, log) -> int:
    paths = _valid_retire_intent(root, wiki_root, intent)
    temp_name = intent.get('tempName', '')
    if paths is None:
        if isinstance(temp_name, str) and temp_name:
            _clear_retire_intent(root, temp_name)
        return 0
    live, temp = paths
    digest = intent.get('archiveDigest') or ''
    committed = intent.get('state') == 'committed' or digest in receipts
    if not committed:
        _rollback_temp(live, temp)
        clean_digest = digest if isinstance(digest, str) else ''
        _clear_intent_and_record_aborted(
            root, temp_name, clean_digest, intent['targetPath'], 'recovered_rollback')
        return 0
    return _recover_committed_retirement(root, wiki_root, live, temp, intent, log)


def has_pending_retire_intents(root: Path) -> bool:
    """Read-only check whether any interrupted retirement detach awaits recovery."""
    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            return bool(_read_meta_dict(store, RETIRE_INTENTS_KEY))
    except (FileNotFoundError, OSError, ValueError, sqlite3.Error):
        return False


def _recover_discard_intents(root: Path, wiki_root: Path, selected, log) -> int:
    """Recover pending Stage C ``discard_intent`` rows before lifecycle/retirement (fast-path 0 locks)."""
    from contextlib import contextmanager

    @contextmanager
    def card_locks():
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            workspace.recheck(selected)
            yield

    try:
        if not pipeline.pipeline_db_path(root).exists():
            return 0
        with pipeline.open_pipeline(root) as store:
            if store.pending_discard_intent_count() == 0:
                return 0
            report = store.recover_discard_intents(root, wiki_root, lock_context=card_locks)
    except (OSError, ValueError, sqlite3.Error) as exc:
        log(f'DISCARD recovery deferred: {type(exc).__name__}')
        return 0
    if report.get('rolledForward'):
        workspace.request_sync(root, selected)
        return int(report['rolledForward'])
    return 0


def recover_retirements(root: Path, wiki_root: Path, selected, log) -> int:
    """Settle interrupted discard and retirement detach intents under lock; returns recovered committed count."""
    recovered = _recover_discard_intents(root, wiki_root, selected, log)
    if not has_pending_retire_intents(root):
        return recovered
    try:
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            workspace.recheck(selected)
            with pipeline.open_pipeline(root, readonly=True) as store:
                rows = store.meta_get_many((RETIRE_INTENTS_KEY, RETIRE_RECEIPTS_KEY))
                intents = _parse_meta_dict(rows.get(RETIRE_INTENTS_KEY))
                receipts = _parse_meta_dict(rows.get(RETIRE_RECEIPTS_KEY))
            for intent in list(intents.values()):
                if isinstance(intent, dict):
                    try:
                        recovered += _recover_one_retirement(root, wiki_root, intent, receipts, log)
                    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
                        log(f'RETIRE recovery deferred: {type(exc).__name__}')
    except (OSError, ValueError, sqlite3.Error) as exc:
        log(f'RETIRE recovery deferred: {type(exc).__name__}')
    return recovered


def _open_dir_nofollow(root: Path, parts: tuple[str, ...]) -> tuple[int | None, str]:
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = None
    try:
        fd = os.open(root, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        for part in parts:
            nxt = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd, 'ok'
    except FileNotFoundError:
        if fd is not None:
            os.close(fd)
        return None, 'absent'
    except OSError:
        if fd is not None:
            os.close(fd)
        return None, 'unknown'


def _active_card_state(main_root: Path, target_rel: str) -> tuple[str, bytes | None]:
    """Read-only no-follow check of active card: ``('absent', None)``, ``('present', bytes)`` or ``('unknown', None)``."""
    rel = PurePosixPath(target_rel)
    if (rel.is_absolute() or len(rel.parts) < 3 or any(p in ('', '.', '..') for p in rel.parts)
            or rel.parts[:2] != ('.memvane', 'wiki') or not target_rel.endswith('.md')):
        return 'unknown', None
    parent_fd, state = _open_dir_nofollow(main_root, rel.parts[:-1])
    if parent_fd is None:
        return state, None
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(rel.parts[-1], flags, dir_fd=parent_fd)
        except FileNotFoundError:
            return 'absent', None
        except OSError:
            return 'unknown', None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CARD_BYTES:
                return 'unknown', None
            with os.fdopen(os.dup(fd), 'rb') as handle:
                return 'present', handle.read(_MAX_CARD_BYTES + 1)
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def _scan_retired_markdown(main_root: Path) -> list[tuple[str, Path]]:
    """Collect regular non-symlink ``.md`` files under ``.memvane/compile/retired-wiki``."""
    fd, _ = _open_dir_nofollow(main_root, ('.memvane', 'compile', 'retired-wiki'))
    if fd is None:
        return []
    os.close(fd)
    base = main_root / '.memvane' / 'compile' / 'retired-wiki'
    found: list[tuple[str, Path]] = []
    stack = [base]
    while stack and len(found) < _MAX_RETIRE_SCAN:
        directory = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith('.'):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
            elif entry.name.endswith('.md') and entry.is_file(follow_symlinks=False):
                path = Path(entry.path)
                key = path.stem if path.parent == base else path.relative_to(base).as_posix()
                found.append((key, path))
                if len(found) >= _MAX_RETIRE_SCAN:
                    break
    return found


def _load_retirement_ledger(root: Path) -> tuple[bool, dict, dict, dict]:
    """Read all three retirement metadata keys in one SQLite snapshot.

    Returns ``(trusted, receipts, aborted, intents)``. ``trusted`` is True only when
    the ledger opened and every retirement metadata key parsed cleanly, or when the
    ledger file is absent. Any open/schema/SQLite/permission/JSON failure returns
    ``trusted=False`` with empty dicts so counts stay strictly conservative.
    """
    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            rows = store.meta_get_many(_RETIRE_META_KEYS)
            return (
                True,
                _parse_meta_dict_strict(rows.get(RETIRE_RECEIPTS_KEY), RETIRE_RECEIPTS_KEY),
                _parse_meta_dict_strict(rows.get(RETIRE_ABORTED_KEY), RETIRE_ABORTED_KEY),
                _parse_meta_dict_strict(rows.get(RETIRE_INTENTS_KEY), RETIRE_INTENTS_KEY),
            )
    except FileNotFoundError:
        return True, {}, {}, {}
    except (OSError, ValueError, sqlite3.Error):
        return False, {}, {}, {}


def retirement_counts(main_root: Path | str, *, state_root: Path | str | None = None) -> dict:
    """Read-only confirmed retirement vs unconfirmed archive-copy counts.

    Only explicit confirmed receipts in ``retirement.receipts.v1`` (not shadowed by
    pending detach intents or aborted records in the same ledger snapshot) count as
    completed retirements (``retiredCount``). Archive files under ``retired-wiki/``
    without a confirmed receipt—including in-flight/unconfirmed/aborted copies and
    pre-receipt legacy archives—remain preserved and are counted as
    ``retiredUnconfirmedCount``; active-card absence alone never promotes an archive
    copy to completed.
    """
    _ = state_root  # Preserved for caller API compatibility.
    if not main_root:
        return {'retiredCount': 0, 'retiredArchiveCount': 0, 'retiredUnconfirmedCount': 0}
    root = Path(main_root)
    archived = _scan_retired_markdown(root)
    ledger_trusted, receipts, aborted, intents = _load_retirement_ledger(root)
    pending_intents = {
        record['archiveDigest'] for record in intents.values()
        if isinstance(record, dict) and isinstance(record.get('archiveDigest'), str)
    }
    confirmed = (
        {
            key for key, record in receipts.items()
            if _receipt_confirmed(record) and key not in pending_intents and key not in aborted
        }
        if ledger_trusted else set()
    )
    unconfirmed = sum(1 for key, _ in archived if key not in confirmed)
    return {
        'retiredCount': len(confirmed),
        'retiredArchiveCount': len(archived),
        'retiredUnconfirmedCount': unconfirmed,
    }
