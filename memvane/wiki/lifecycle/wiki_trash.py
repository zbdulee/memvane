"""Wiki trash preview and inventory refresh (Overview All Projects, ``previewSha256`` approval).

The trash holds ``status: discarded`` cards the plugin owns (``card_image`` and
no ``prepared`` ``discard_intent``) and the top-level regular ``.md``/``.json``
copies under ``.memvane/compile/retired-wiki/``. A preview runs no host CLI:
each project with trash needs an exact ``host-inventory`` cache hit
(``route.check_host_bundles(mode='cached_exact')``) proving every host bundle
supports ``WIKI_DISCARD_TRASH_SUPPORT``; a miss asks for an explicit refresh
that runs the official listings outside HTTP requests.

Every file the preview seals is read through one no-follow FD, and the next
file is sealed only after its size fits the remaining byte budget and the time
budget still has room (R15-T3): one approval never exceeds what one apply call
may read and remove. Further trash is reported as ``remaining`` and sealed by
the next preview.

Accepted boundaries: manual host record or cache replacement (R14-C2); an
older bundle installed after the check (#285); a discard interrupted during an
official downgrade whose older compile replaces the card first (R15-C1); and an
install that changes and restores the records between the two reads that bind
the cache hit to the sealed fingerprint (R15-T1). The state table lives in the
work record of this change.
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

from memvane.wiki.lifecycle.prune_unlink import _load_retirement_ledger, _open_dir_nofollow

APPLY_WORK_BUDGET_SECONDS = 35.0
APPLY_MAX_FILES_PER_CALL = 256
APPLY_MAX_BYTES_PER_CALL = 64 * 1024 * 1024
PREVIEW_BUDGET_SECONDS = 20.0
REFRESH_BUDGET_SECONDS = 540.0
FILE_RESERVE_SECONDS = 0.5
_REFRESH_PROJECT_SECONDS = 250.0
_MAX_CARD_BYTES = 5_000_000
_HEAD_BYTES = 4096
_SCAN_LIMIT = 20_000
ARCHIVE_PARTS = ('.memvane', 'compile', 'retired-wiki')
HOST_ENV = ('HOME', 'HERMES_HOME', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME')
_STATUS_LINE = re.compile(rb'^status:\s*["\']?([A-Za-z_]+)', re.M)
_ARCHIVE_SUFFIXES = ('.md', '.json')


class Budget:
    """Files, bytes and time one call may spend; ``reserve`` is checked before each read."""

    def __init__(self, seconds: float):
        self.deadline = time.monotonic() + seconds
        self.files_left, self.bytes_left = APPLY_MAX_FILES_PER_CALL, APPLY_MAX_BYTES_PER_CALL
        self.files_attempted = self.bytes_read = 0

    def time_left(self) -> float:
        return self.deadline - time.monotonic()

    def reserve(self, size: int) -> bool:
        """Claim one file of ``size`` bytes, or refuse when any bound would be crossed."""
        if self.files_left < 1 or size > self.bytes_left or self.time_left() < FILE_RESERVE_SECONDS:
            return False
        self.files_left -= 1
        self.bytes_left -= size
        self.files_attempted += 1
        return True

    def spent(self, read: int) -> None:
        self.bytes_read += read


def digest(payload) -> str:
    """Canonical SHA-256 of a plan (same encoding as the UI ``preview_digest``)."""
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def host_env() -> dict:
    """The host-locating environment both the preview and the apply must see unchanged."""
    return {name: os.environ.get(name) for name in HOST_ENV}


def identity(info) -> dict:
    """Sealed identity of one file; ``st_dev`` is left out (moves across macOS reboots)."""
    return {'ino': info.st_ino, 'size': info.st_size, 'mtimeNs': info.st_mtime_ns}


def read_sealed(dir_fd: int, name: str, budget: Budget, expect: dict | None = None):
    """``(info, bytes)`` of one regular file read once through a no-follow FD.

    Returns ``('changed', None)`` when the file is gone, not regular, differs from
    ``expect`` or changed while read, and ``('budget', None)`` when the budget
    cannot hold it (nothing is read then).
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError:
        return 'changed', None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CARD_BYTES * 4:
            return 'changed', None
        if expect is not None and identity(info) != {key: expect[key] for key in ('ino', 'size', 'mtimeNs')}:
            return 'changed', None
        if not budget.reserve(info.st_size):
            return 'budget', None
        chunks, size = [], 0
        while size <= info.st_size:
            # One byte past the sealed size is enough to see growth; never read further.
            chunk = os.read(fd, min(1024 * 1024, info.st_size - size + 1))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        budget.spent(size)
        if size != info.st_size or identity(os.fstat(fd)) != identity(info):
            return 'changed', None
        return info, b''.join(chunks)
    finally:
        os.close(fd)


def card_status(data: bytes) -> str | None:
    head = data[:_HEAD_BYTES]
    if not head.startswith(b'---'):
        return None
    found = _STATUS_LINE.search(head.split(b'\n---', 1)[0])
    return found.group(1).decode('ascii') if found else None


def discarded_candidates(wiki_root: Path, deadline: float) -> tuple[list[str], bool]:
    """``(paths, truncated)``: wiki-relative no-follow ``.md`` cards whose frontmatter says ``discarded``.

    ``truncated`` is true when the scan limit or the deadline stopped the walk before every card was seen.
    """
    found, stack, seen = [], [('', wiki_root)], 0
    while stack and time.monotonic() < deadline:
        prefix, directory = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith('.'):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append((prefix + entry.name + '/', Path(entry.path)))
            elif entry.name.endswith('.md') and entry.is_file(follow_symlinks=False):
                seen += 1
                if seen > _SCAN_LIMIT:
                    return sorted(found), True
                try:
                    with open(entry.path, 'rb', opener=_nofollow_opener) as handle:
                        head = handle.read(_HEAD_BYTES)
                except OSError:
                    continue
                if card_status(head) == 'discarded':
                    found.append(prefix + entry.name)
    return sorted(found), bool(stack)


def _nofollow_opener(path, flags):
    return os.open(path, flags | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))


def archive_candidates(root: Path) -> list[str]:
    """Names of regular, non-hidden top-level ``.md``/``.json`` copies in ``retired-wiki/``."""
    fd, _ = _open_dir_nofollow(root, ARCHIVE_PARTS)
    if fd is None:
        return []
    try:
        return sorted(entry.name for entry in os.scandir(fd)
                      if not entry.name.startswith('.') and entry.name.endswith(_ARCHIVE_SUFFIXES)
                      and entry.is_file(follow_symlinks=False))
    except OSError:
        return []
    finally:
        os.close(fd)


def project_wiki_root(root: Path) -> Path | None:
    from memvane.settings import api as settings
    from memvane.wiki.card import api as wiki_card
    try:
        return wiki_card.wiki_root_of(root, settings.load_project_config(str(root)))
    except (OSError, ValueError, TypeError, KeyError):
        return None


def ledger_refusal(root: Path) -> str | None:
    """Why the v1 retirement ledger forbids touching this project now, or None."""
    trusted, _receipts, _aborted, intents = _load_retirement_ledger(root)
    if not trusted:
        return 'ledger_untrusted'
    return 'pending_retire_intents' if intents else None


def host_state(root: Path) -> dict:
    """``{state: 'ready', roots, fingerprint}`` or a refusal ``{state, reason, ...}`` (no CLI)."""
    from memvane.route import api as route
    try:
        roots, fingerprint = route.check_host_bundles(root, mode='cached_exact', prefix='wiki')
    except OSError as exc:
        # A record that cannot be read now (resolve, fingerprint) may read on the next try.
        return {'state': 'blocked', 'reason': 'wiki_host_inventory_unavailable', 'detail': type(exc).__name__,
                'retryable': True}
    except ValueError as exc:
        code = str(exc)
        if code == 'inventory_refresh_required':
            return {'state': 'refresh_required', 'reason': code,
                    'misses': [list(item) for item in getattr(exc, 'misses', ())]}
        detail = getattr(exc, 'detail', None)
        retryable = code == 'wiki_host_inventory_unavailable' and detail != 'history_project_inventory_redirected'
        return {'state': 'blocked', 'reason': code, 'detail': detail, 'retryable': retryable}
    return {'state': 'ready', 'roots': [str(item) for item in roots], 'fingerprint': fingerprint}


def wiki_target_path(root: Path, wiki_root: Path, rel: str) -> str:
    return (wiki_root / rel).relative_to(root).as_posix()


def card_location(root: Path, wiki_root: Path, rel) -> tuple[tuple[str, ...], str] | None:
    """``(directory parts from root, file name)`` of one wiki-relative card, or None when unsafe.

    Every part is opened no-follow from ``root``, so a ``wikiPath`` component replaced
    by a symlink after the preview is never followed out of the project.
    """
    parts = rel.split('/') if isinstance(rel, str) else []
    if not parts or rel.startswith('/') or any(part in ('', '.', '..') for part in parts) or not rel.endswith('.md'):
        return None
    try:
        base = wiki_root.relative_to(root).parts
    except ValueError:
        return None
    return base + tuple(parts[:-1]), parts[-1]


def archive_name_ok(name) -> bool:
    """One plain top-level ``retired-wiki`` file name (no separator, hidden or dot name)."""
    return (isinstance(name, str) and '/' not in name and '\0' not in name and not name.startswith('.')
            and name.endswith(_ARCHIVE_SUFFIXES))


def card_owned(root: Path, wiki_root: Path, rel: str, data: bytes, store) -> bool:
    """Plugin-owned discarded bytes: managed block, recorded ``card_image`` and no prepared intent."""
    from memvane.wiki.card import api as wiki_card
    from memvane.wiki.pipeline import api as pipeline
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return False
    meta, valid = wiki_card.parse_frontmatter(text)
    writable, _findings = wiki_card.auto_writable_text(text)
    if not valid or str(meta.get('status') or '').strip() != 'discarded' or not writable:
        return False
    if store is None:
        return False
    try:
        if store.has_prepared_discard_intent(wiki_target_path(root, wiki_root, rel)):
            return False
        return pipeline.card_image_matches(root, wiki_root / rel, text, store=store, require_read=True)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return False


def _seal_cards(root: Path, wiki_root: Path, rels: list[str], budget: Budget, row: dict) -> list[dict]:
    from memvane.wiki.pipeline import api as pipeline
    sealed: list[dict] = []
    try:
        ledger = pipeline.open_pipeline(root, readonly=True)
    except (FileNotFoundError, OSError, ValueError, sqlite3.Error):
        row['skippedCards'] = len(rels)
        return sealed
    with ledger as store:
        for index, rel in enumerate(rels):
            if store.has_prepared_discard_intent(wiki_target_path(root, wiki_root, rel)):
                row['intentPending'] += 1
                continue
            location = card_location(root, wiki_root, rel)
            fd = None if location is None else _open_dir_nofollow(root, location[0])[0]
            if fd is None:
                row['skippedCards'] += 1
                continue
            try:
                info, data = read_sealed(fd, location[1], budget)
            finally:
                os.close(fd)
            if info == 'budget':
                row['remaining'] += len(rels) - index
                break
            if data is None or not card_owned(root, wiki_root, rel, data, store):
                row['skippedCards'] += 1
                continue
            sealed.append({'rel': rel, 'sha256': hashlib.sha256(data).hexdigest(), **identity(info)})
    return sealed


def _seal_archives(root: Path, names: list[str], budget: Budget, row: dict) -> list[dict]:
    sealed: list[dict] = []
    fd, _ = _open_dir_nofollow(root, ARCHIVE_PARTS)
    if fd is None:
        return sealed
    try:
        for index, name in enumerate(names):
            if budget.files_left < 1 or budget.time_left() < FILE_RESERVE_SECONDS:
                row['remaining'] += len(names) - index
                break
            info, data = read_sealed(fd, name, budget)
            if info == 'budget':
                row['remaining'] += len(names) - index
                break
            if data is None:
                continue
            sealed.append({'name': name, 'sha256': hashlib.sha256(data).hexdigest(), **identity(info)})
    finally:
        os.close(fd)
    return sealed


def _preview_project(target: dict, budget: Budget) -> tuple[dict, dict | None]:
    root = Path(target['targetRoot']).resolve()
    row = {'targetId': target['targetId'], 'name': root.name, 'state': 'empty', 'reason': None,
           'cards': 0, 'archives': 0, 'bytes': 0, 'remaining': 0, 'intentPending': 0, 'skippedCards': 0}
    wiki_root = project_wiki_root(root)
    if wiki_root is None:
        return {**row, 'state': 'skipped', 'reason': 'wiki_root_unsafe'}, None
    rels, truncated = discarded_candidates(wiki_root, budget.deadline)
    names = archive_candidates(root)
    if truncated:
        # Cards past the scan limit or deadline are unseen: shown as unfinished, the found ones still sealed.
        row.update(state='deferred', reason='preview_budget')
    if not rels and not names:
        return row, None
    refusal = ledger_refusal(root)
    if refusal is not None:
        return {**row, 'state': 'skipped', 'reason': refusal, 'remaining': len(rels) + len(names)}, None
    hosts = host_state(root)
    if hosts['state'] != 'ready':
        extra = {key: hosts[key] for key in ('misses', 'detail', 'retryable') if key in hosts}
        return {**row, **extra, 'state': hosts['state'], 'reason': hosts['reason'],
                'remaining': len(rels) + len(names)}, None
    cards = _seal_cards(root, wiki_root, rels, budget, row)
    if row['remaining']:
        archives = []
        row['remaining'] += len(names)
    else:
        archives = _seal_archives(root, names, budget, row)
    row.update(cards=len(cards), archives=len(archives),
               bytes=sum(item['size'] for item in cards + archives),
               state='ready' if (cards or archives) and not truncated else row['state'])
    if not cards and not archives:
        if row['remaining']:
            # Nothing fit the budget left by earlier projects: shown, and sealed by the next preview.
            row.update(state='deferred', reason='preview_budget')
        return row, None
    return row, {'targetId': target['targetId'], 'root': str(root), 'wikiRoot': str(wiki_root),
                 'hostRoots': hosts['roots'], 'hostFingerprint': hosts['fingerprint'],
                 'cards': cards, 'archives': archives}


def _bare_row(target: dict, state: str, reason: str, **extra) -> dict:
    return {'targetId': target['targetId'], 'name': Path(target['targetRoot']).name, 'state': state,
            'reason': reason, 'cards': 0, 'archives': 0, 'bytes': 0, 'remaining': 0, 'intentPending': 0,
            'skippedCards': 0, **extra}


def preview_wiki_trash(targets) -> dict:
    """Seal the trash of every proved main target within one apply call's bounds (no CLI, no writes)."""
    budget = Budget(PREVIEW_BUDGET_SECONDS)
    rows, projects = [], []
    for target in targets:
        if budget.time_left() < FILE_RESERVE_SECONDS:
            rows.append(_bare_row(target, 'deferred', 'preview_budget'))
            continue
        try:
            row, project = _preview_project(target, budget)
        except (OSError, ValueError, sqlite3.Error) as exc:
            # One unreadable project (ledger, records, tree) never hides the others.
            row, project = _bare_row(target, 'skipped', 'preview_failed', detail=type(exc).__name__), None
        rows.append(row)
        if project is not None:
            projects.append(project)
    plan = {'action': 'wiki_trash_empty', 'hostEnv': host_env(), 'projects': projects} if projects else None
    return {
        'status': 'preview',
        'previewSha256': digest(plan) if plan is not None else None,
        'plan': plan,
        'projects': rows,
        'totals': {'cards': sum(row['cards'] for row in rows), 'archives': sum(row['archives'] for row in rows),
                   'bytes': sum(row['bytes'] for row in rows), 'remaining': sum(row['remaining'] for row in rows)},
        'needsInventoryRefresh': any(row['state'] == 'refresh_required' for row in rows),
        'partial': any(row['remaining'] or row['state'] == 'deferred' for row in rows),
    }


def refresh_wiki_trash_inventory(targets) -> dict:
    """Run the official host listings (120 s each) for projects with trash and a cache miss."""
    from memvane.route import api as route
    deadline = time.monotonic() + REFRESH_BUDGET_SECONDS
    rows = []
    for target in targets:
        root = Path(target['targetRoot']).resolve()
        wiki_root = project_wiki_root(root)
        if wiki_root is None or not (archive_candidates(root) or any(discarded_candidates(wiki_root, deadline))):
            continue
        hosts_now = host_state(root)
        # A retryable block (e.g. a cached listing the hosts no longer accept) is refreshed too,
        # so the retry the preview offers always runs the official listing again.
        if hosts_now['state'] != 'refresh_required' and not hosts_now.get('retryable'):
            continue
        if deadline - time.monotonic() < _REFRESH_PROJECT_SECONDS:
            rows.append({'targetId': target['targetId'], 'outcome': 'deferred', 'hosts': []})
            continue
        try:
            hosts = route.refresh_host_bundles(root)
        except (OSError, ValueError) as exc:
            rows.append({'targetId': target['targetId'], 'outcome': 'unavailable', 'reason': str(exc), 'hosts': []})
            continue
        rows.append({'targetId': target['targetId'], 'outcome': 'done', 'hosts': hosts})
    return {'status': 'done', 'projects': rows}
