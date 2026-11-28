"""Project-root access to the ledger's log, suppression and cooldown rows.

Log rows (``audit_events``) are written best-effort: no generation, deletion or
resume decision reads them, so a failed append loses only a diagnostic line.
Suppression and cooldown writes return whether a row was recorded; their
callers surface a False because a missing row means another paid call.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import sqlite3
import time

from memvane.kernel import cooldown as kernel_cooldown
from memvane.wiki.pipeline.types import (AUDIT_KINDS, CARD_IMAGE_KIND, COOLDOWN_SCOPES, GLOBAL_COOLDOWN_KEY, PipelineError,
                                         PRUNED_REVISION_KIND,
                                         UNATTRIBUTED_COOLDOWN_KEY)


def _text(value):
    return value if isinstance(value, str) and value else None


def _source_path(payload: dict) -> str | None:
    source = payload.get('source')
    if isinstance(source, dict) and _text(source.get('path')):
        return source['path']
    return _text(payload.get('sourcePath'))


class AuditLog:
    """Append-only log sink for one ``audit_events`` kind under a project root."""

    def __init__(self, project_root: Path | str, kind: str) -> None:
        if kind not in AUDIT_KINDS:
            raise PipelineError(f'invalid_audit_kind:{kind}')
        self.root = Path(project_root)
        self.kind = kind

    def append(self, payload: dict) -> bool:
        from memvane.wiki.pipeline.store import open_pipeline
        try:
            with open_pipeline(self.root) as store:
                store.append_audit(self.kind, payload, target_path=_text(payload.get('targetPath')),
                                   source_path=_source_path(payload),
                                   body_hash=_text(payload.get('sourceHash')))
            return True
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return False


def log_rows(project_root: Path | str, kind: str) -> list[dict]:
    """Every logged payload of ``kind`` in write order; empty without a ledger."""
    from memvane.wiki.pipeline.store import open_pipeline
    try:
        with open_pipeline(project_root, readonly=True) as store:
            return [row['payload'] for row in store.query_audit(kind)]
    except FileNotFoundError:
        return []


def suppressions(project_root: Path | str, kind: str) -> dict[str, str]:
    """``key -> body hash`` of one suppression kind; empty without a ledger."""
    from memvane.wiki.pipeline.store import open_pipeline
    try:
        with open_pipeline(project_root, readonly=True) as store:
            return store.suppressions(kind)
    except FileNotFoundError:
        return {}


def set_suppression(project_root: Path | str, kind: str, key: str, body_hash: str, payload: dict) -> bool:
    """Record a paid-call suppression; False when the ledger refused the write."""
    from memvane.wiki.pipeline.store import open_pipeline
    try:
        with open_pipeline(project_root) as store:
            store.set_suppression(kind, key, body_hash, payload)
        return True
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


def card_image_matches(project_root: Path, card: Path, text: str, *, store=None) -> bool:
    """Require the same path, bytes and inode as the last trusted product publish."""
    from memvane.wiki.pipeline.store import open_pipeline
    try:
        if store is None:
            with open_pipeline(project_root, readonly=True) as ledger:
                return card_image_matches(project_root, card, text, store=ledger)
        row = store.get_suppression(CARD_IMAGE_KIND, card.relative_to(project_root).as_posix())
        return bool(row and row['payload'] == {'inode': card.lstat().st_ino}
                    and row['bodyHash'] == hashlib.sha256(text.encode('utf-8')).hexdigest())
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return False


def _pruned_key(revision: dict) -> str:
    return revision['path'] + '\n' + revision['sha256']


def _pruned_receipt_applies(project_root, row, revision) -> bool:
    if row is None or row['bodyHash'] != revision['sha256']:
        return False
    proof = row['payload']
    if not isinstance(proof, dict):
        raise ValueError('prune_receipt_invalid')
    if proof.get('state') == 'deleted':
        return True
    target = proof.get('targetPath')
    if proof.get('state') != 'prepared' or not isinstance(target, str) or not target:
        return False
    path = Path(target)
    if path.is_absolute() or '..' in path.parts:
        return False
    try:
        (Path(project_root) / path).lstat()
    except FileNotFoundError:
        # Covers interruption after unlink and before the confirmation write.
        return True
    return False


def pruned_revision(project_root, revision: dict) -> bool:
    """A completed age deletion covers these exact source bytes."""
    from memvane.wiki.pipeline.store import open_pipeline
    try:
        with open_pipeline(project_root, readonly=True) as store:
            receipt = store.get_suppression(PRUNED_REVISION_KIND, _pruned_key(revision))
            return _pruned_receipt_applies(project_root, receipt, revision)
    except FileNotFoundError:
        return False


def record_pruned_revisions(project_root, target_path: str, revisions: list, *, deleted: bool) -> bool:
    """Prepare the receipts before unlink, then confirm them after the deletion is durable."""
    from memvane.wiki.pipeline.store import open_pipeline
    if not revisions:
        return True
    try:
        with open_pipeline(project_root) as store:
            for revision in revisions:
                key = _pruned_key(revision)
                row = store.get_suppression(PRUNED_REVISION_KIND, key)
                # A later deletion of a sibling must not replace an active receipt.
                if not deleted and _pruned_receipt_applies(project_root, row, revision):
                    continue
                store.set_suppression(PRUNED_REVISION_KIND, key, revision['sha256'], {
                    'targetPath': target_path, 'state': 'deleted' if deleted else 'prepared',
                })
        return True
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


def cooling_keys(project_root: Path | str, scope: str) -> set[str]:
    """Keys of ``scope`` whose cooldown is still active.

    Unreadable state fails open (empty set): the worst case is one more attempt.
    An expiry beyond the ceiling is not active (``kernel.cooldown.expiry_active``).
    """
    from memvane.wiki.pipeline.store import open_pipeline
    if scope not in COOLDOWN_SCOPES:
        raise PipelineError(f'invalid_cooldown_scope:{scope}')
    try:
        with open_pipeline(project_root, readonly=True) as store:
            rows = store.cooldowns(scope)
    except (OSError, ValueError, sqlite3.Error):
        return set()
    now = time.time()
    return {key for key, until in rows.items() if kernel_cooldown.expiry_active(until, now)}


def cooldown_active(project_root: Path | str, scope: str, key: str = GLOBAL_COOLDOWN_KEY) -> bool:
    return key in cooling_keys(project_root, scope)


def set_cooldown(project_root: Path | str, scope: str, seconds, key: str = GLOBAL_COOLDOWN_KEY) -> bool:
    """Pause ``key`` of ``scope`` for ``seconds`` (clamped); False when nothing was recorded."""
    from memvane.wiki.pipeline.store import open_pipeline
    if scope not in COOLDOWN_SCOPES:
        raise PipelineError(f'invalid_cooldown_scope:{scope}')
    now = time.time()
    try:
        with open_pipeline(project_root) as store:
            store.prune_cooldowns(scope, now)
            store.set_cooldown(scope, key or UNATTRIBUTED_COOLDOWN_KEY, kernel_cooldown.expiry_value(now, seconds))
        return True
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


def queue_dedup_pairs(project_root: Path | str, pairs: list[dict]) -> int:
    """Queue ``{pageA, pageB, score}`` pairs; a pair already queued is left as is."""
    from memvane.wiki.pipeline.store import open_pipeline
    added = 0
    with open_pipeline(project_root) as store:
        for pair in pairs:
            added += bool(store.enqueue_dedup_pair(pair['pageA'], pair['pageB'], pair.get('score')))
    return added


def dedup_queue(project_root: Path | str) -> list[dict]:
    """Queued pairs in resolver order (``created_ns``, ``pair_key``); empty without a ledger."""
    from memvane.wiki.pipeline.store import open_pipeline
    try:
        with open_pipeline(project_root, readonly=True) as store:
            return store.dedup_pairs(state='queued')
    except FileNotFoundError:
        return []


def finish_dedup_pair(project_root: Path | str, pair_key: str) -> bool:
    from memvane.wiki.pipeline.store import open_pipeline
    with open_pipeline(project_root) as store:
        return store.set_dedup_pair_state(pair_key, 'done')
