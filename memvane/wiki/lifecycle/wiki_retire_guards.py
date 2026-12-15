"""Live proofs for retiring wiki cards and reopening their source refreshes."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

from memvane.settings import types as project_types
from memvane.wiki.card import api as wiki_card
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import refresh_settlement_expired
from memvane.wiki.workspace import api as wiki_selected_laya

MAX_CARD_BYTES = 5_000_000


def _skip_strings(values) -> tuple[str, ...]:
    return tuple(item for item in values if isinstance(item, str))


def _route_skip_paths(selected) -> tuple[str, ...] | None:
    if not isinstance(selected, (tuple, list)) or not selected or not isinstance(selected[0], dict):
        return None
    recall = selected[0].get('recallSettings')
    if not isinstance(recall, dict) or not isinstance(recall.get('skipPaths'), (list, tuple)):
        return None
    raw = recall['skipPaths']
    if any(not isinstance(item, str) for item in raw):
        return None
    return tuple(raw)


def _read_live_settings_skip_paths(root: Path) -> tuple[str, tuple[str, ...] | None]:
    """Read this checkout's own ``.memvane/settings.json`` without upward fallback.

    Returns ``('minimal', skips)``, ``('absent', None)``, ``('legacy', None)``,
    or ``('invalid', None)`` when the file is corrupt, non-regular, symlinked,
    unreadable, has duplicate keys, or fails minimal settings validation.
    """
    from memvane.route import api as route_api, types as route_types
    from memvane.settings import api as settings

    resolved = Path(root).resolve()
    folder = settings.folder(resolved)
    if folder.is_symlink():
        return 'invalid', None
    cfg_path = folder / project_types.SETTINGS
    if not os.path.lexists(cfg_path):
        return 'absent', None
    try:
        raw_bytes = route_api.read_regular(cfg_path, route_types.MAX_SETTINGS_BYTES)
        parsed = json.loads(raw_bytes.decode('utf-8'), object_pairs_hook=route_api.pairs)
    except (OSError, ValueError, UnicodeDecodeError):
        return 'invalid', None
    if not isinstance(parsed, dict):
        return 'invalid', None
    if settings.is_minimal_settings(parsed):
        return 'minimal', _skip_strings(parsed.get('skipPaths') or ())
    if 'collections' in parsed and 'name' not in parsed:
        return 'legacy', None
    return 'invalid', None


def _selected_skip_paths(selected, live_skips: tuple[str, ...]) -> tuple[str, ...] | None:
    route_skips = _route_skip_paths(selected)
    if route_skips is not None:
        return live_skips if live_skips == route_skips else None
    decision = selected[0] if isinstance(selected, (tuple, list)) and selected else None
    if not isinstance(decision, dict) or 'recallSettings' in decision:
        return None
    return live_skips


def _effective_skip_paths(root: Path, selected) -> tuple[str, ...] | None:
    """Active ``skipPaths`` under lock; None unless live settings confirm agreement."""
    status, live_skips = _read_live_settings_skip_paths(root)
    if selected is not None:
        return _selected_skip_paths(selected, live_skips) if status == 'minimal' else None
    if status == 'minimal':
        return live_skips
    return () if status in ('absent', 'legacy') else None


def _text_allowed_under_lock(root: Path, selected, text: str) -> bool:
    if not wiki_card.card_sources_allowed(text, ()):
        return False
    skips = _effective_skip_paths(root, selected)
    if skips is None:
        return False
    from memvane.settings.api import SkipPaths
    policy = SkipPaths.policy(root, skips, physical=True)
    return wiki_card.card_sources_allowed(text, policy, declared_only=True)


def _retire_ownership_error(root: Path, wiki_root: Path, card: Path, text: str, *, strict_ownership: bool) -> str | None:
    if strict_ownership:
        meta, ok = wiki_card.parse_frontmatter(text)
        if not (ok and meta.get('status') == 'generated'):
            return 'blocked'
    if not wiki_card.auto_writable_text(text, automatic_source=strict_ownership)[0]:
        return 'blocked'
    try:
        owned = pipeline.card_image_matches(
            root, card, text,
            retirement_wiki_root=None if strict_ownership else wiki_root,
            require_read=True)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return 'blocked'
    return None if owned else 'held_ownership'


def _live_matches_before(card: Path, before: os.stat_result, data: bytes) -> str | None:
    from memvane.wiki.lifecycle import prune_unlink
    try:
        loaded = prune_unlink.read_regular_bytes(card, max_bytes=MAX_CARD_BYTES)
    except FileNotFoundError:
        return 'gone'
    except OSError:
        return 'card_changed'
    if (loaded is None or loaded[0].st_dev != before.st_dev
            or loaded[0].st_ino != before.st_ino or loaded[1] != data):
        return 'card_changed'
    return None


def _post_retire_owned_check(root, selected, text, verify_before_detach):
    wiki_selected_laya.recheck(selected)
    if not _text_allowed_under_lock(root, selected, text):
        return 'blocked'
    return verify_before_detach('post_detach') if verify_before_detach is not None else None


def add_change(changed_files: dict, root: Path, revision: dict, sha: str, kind: str) -> None:
    entry = changed_files.setdefault(revision["collection"], {
        "root": str(root), "created": [], "updated": [], "deleted": [], "revisions": {}})
    if revision["path"] not in entry[kind]:
        entry[kind].append(revision["path"])
    entry["revisions"][revision["path"]] = sha


def refresh_history(root):
    if not pipeline.pipeline_db_path(root).is_file():
        return set(), {}, set()
    with pipeline.open_pipeline(root, readonly=True) as ledger:
        rows = {row['event_id'] for row in ledger.refresh_rows()}
        settled = ledger.settled_refreshes()
    active, unresolved = {}, set()
    now = time.time()
    for event in wiki_card.unresolved_pending_refreshes_strict(root) or ():
        row = settled.get(event['eventId'])
        if row is None:
            unresolved.add(event['sourcePath'])
        elif row['sourcePath'] == event['sourcePath'] and not refresh_settlement_expired(row, now):
            active[(row['sourcePath'], row['sourceSha256'])] = (event['eventId'], row['reason'])
    already_pending = {(row['sourcePath'], row['sourceSha256']) for row in settled.values()
                       if row['sourcePath'] in unresolved and row['reason'] == 'target_source_folder_excluded'
                       and not refresh_settlement_expired(row, now)}
    return rows, active, already_pending


def resume_target_refresh(root, selected, card, info, path, sha, history):
    """Use an exact owned target and the latest dismissed source refresh to reopen it once."""
    from memvane.wiki.lifecycle.wiki_card_inspect import read_card

    if len(info['revisions']) < 2:
        return None
    rows, settled, already_pending = history
    if not rows:
        return None
    if (path, sha) in already_pending:
        return 'existing'
    target = card.relative_to(root).as_posix()
    image = hashlib.sha256(info['text'].encode('utf-8')).hexdigest()
    identity = wiki_selected_laya.route_identity(selected)
    prior_id, reason = settled.get((path, sha), (None, None))
    if reason != 'target_source_folder_excluded':
        return None
    proof = json.dumps([identity, path, sha, target, image, prior_id], sort_keys=True, ensure_ascii=False)
    event_id = hashlib.sha256(proof.encode('utf-8')).hexdigest()[:32]
    if event_id in rows:
        return 'existing'
    with wiki_selected_laya.card_write_lock(root), wiki_selected_laya.mutation_lock(root):
        wiki_selected_laya.recheck(selected)
        if read_card(card) != info['text'] or not pipeline.card_image_matches(root, card, info['text']):
            return None
        current = wiki_card.unresolved_pending_refreshes_strict(root)
        prior = next((event for event in current or () if event['eventId'] == prior_id), None)
        if prior is None:
            return None
        with pipeline.open_pipeline(root) as ledger:
            # Preserve the original edit order. A later hook event always owns its own revision.
            row = ledger.record_refresh(event_id, path, prior['ts'], prior['engine'])
    rows.add(event_id)
    return 'opened' if row['state'] == 'pending' else 'existing'
