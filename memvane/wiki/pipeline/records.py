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
from memvane.wiki.pipeline.types import (AUDIT_KINDS, CARD_IMAGE_KIND, COOLDOWN_SCOPES, GLOBAL_COOLDOWN_KEY,
                                         PRUNED_REVISION_KIND, UNATTRIBUTED_COOLDOWN_KEY, UNOWNED_CARD_KIND,
                                         PipelineError)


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


def verify_transition_counts(project_root):
    """Read counts from the retained verify audit, separating rollout and ordinary review."""
    from memvane.wiki.pipeline.store import open_pipeline
    from memvane.wiki.pipeline.types import VERIFY_TRANSITION_AUDIT

    counts = {'automatic': {}, 'retroactive': {}}
    try:
        with open_pipeline(project_root, readonly=True) as store:
            for row in store.query_audit('verify_log'):
                event = row['payload']
                if event.get('event') != VERIFY_TRANSITION_AUDIT:
                    continue
                transition = event['transition']
                scope = counts['retroactive' if transition.get('planId') else 'automatic']
                key = f"{transition['from']}→{transition['to']}"
                scope[key] = scope.get(key, 0) + 1
    except FileNotFoundError:
        return {'status': 'absent', **counts}
    return {'status': 'ok', **counts}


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


def card_image_matches(project_root: Path, card: Path, text: str, *, store=None,
                       retirement_wiki_root: Path | None = None, require_read=False) -> bool:
    """Check ownership for the requested removal, failing closed on read errors."""
    from memvane.wiki.pipeline.store import open_pipeline
    try:
        if retirement_wiki_root is not None:
            return _retirement_image_allows(project_root, retirement_wiki_root, card, text, store=store)
        if store is None:
            with open_pipeline(project_root, readonly=True) as ledger:
                return card_image_matches(project_root, card, text, store=ledger, require_read=require_read)
        row = store.get_suppression(CARD_IMAGE_KIND, card.relative_to(project_root).as_posix())
        return row is not None and _matches_image(row, card.lstat().st_ino, _image_digest(text))
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        if require_read:
            raise
        return False


def _image_digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _matches_image(row, inode, digest):
    return row['payload'] == {'inode': inode} and row['bodyHash'] == digest


def _retirement_image_allows(project_root, wiki_root, card, text, *, store=None):
    """Apply additional image checks when present, after the released ownership check."""
    from memvane.wiki.pipeline.store import open_pipeline
    if store is None:
        try:
            ledger = open_pipeline(project_root, readonly=True)
        except FileNotFoundError:
            return True
        with ledger:
            return _retirement_image_allows(project_root, wiki_root, card, text, store=ledger)
    key = card.relative_to(project_root).as_posix()
    if store.get_suppression(UNOWNED_CARD_KIND, key) is not None:
        return False
    row = store.get_suppression(CARD_IMAGE_KIND, key)
    inode = card.lstat().st_ino
    digest = _image_digest(text)
    if row is not None:
        return _matches_image(row, inode, digest)
    evidence = store.release_card_image_matches(card.relative_to(wiki_root).as_posix(), inode, digest)
    return evidence is not False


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
    from memvane.wiki.pipeline.prune_receipts import detached_matches
    return proof.get('state') == 'prepared' and detached_matches(Path(project_root), proof)


def pruned_revision(project_root, revision: dict, *, observe=False, regenerate=False) -> bool:
    """A completed age deletion covers these exact source bytes."""
    from memvane.wiki.pipeline.store import open_pipeline
    try:
        if observe:
            from memvane.wiki.pipeline.prune_receipts import observe_pruned_source
            return observe_pruned_source(project_root, revision, regenerate)
        with open_pipeline(project_root, readonly=True) as store:
            receipt = store.get_suppression(PRUNED_REVISION_KIND, _pruned_key(revision))
            return _pruned_receipt_applies(project_root, receipt, revision)
    except FileNotFoundError:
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
