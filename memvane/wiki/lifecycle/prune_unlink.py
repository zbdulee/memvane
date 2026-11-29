"""Durable detachment, recovery, and sync for age-pruned card images."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import uuid

from memvane.kernel.atomic_rename import fsync_dir, rename_noreplace
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace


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
