"""Plan and delete the oldest untouched automatic cards above the cleanup target."""
from __future__ import annotations

from datetime import date, datetime, timezone
import os
import re
import sqlite3
import stat
import time
from pathlib import Path

from memvane.wiki.card import api as card_api
from memvane.wiki.lifecycle import types as lifecycle_types
from memvane.wiki.lifecycle.types import PRUNE_REASON
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace

# The frontmatter of a real card is a few hundred bytes; ``updated`` is read from this window.
HEAD_BYTES = 16384
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_TIMESTAMP = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2})'
                        r'(\.[0-9]{1,6})?(Z|[+-][0-9]{2}:[0-9]{2})?')


class LedgerUnavailable(RuntimeError):
    """The pipeline ledger exists but could not be read: prune nothing."""


def today() -> date:
    return datetime.now(timezone.utc).date()


def updated_date(value) -> date | None:
    """Read a calendar date or ISO timestamp consistently across supported Python versions."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        if _DATE.fullmatch(text):
            return date.fromisoformat(text)
        match = _TIMESTAMP.fullmatch(text)
        if match is not None:
            prefix, fraction, offset = match.groups()
            moment = datetime.fromisoformat(prefix + (fraction or '.').ljust(7, '0')
                                            + ('+00:00' if offset in (None, 'Z') else offset))
            return moment.astimezone(timezone.utc).date()
    except (ValueError, OverflowError):
        pass
    return None


def _dates(text: str) -> tuple[date | None, date | None]:
    meta, ok = card_api.parse_frontmatter(text)
    if not ok:
        return None, None
    updated = updated_date(meta.get('updated'))
    latest = max((stamp for stamp in (updated, updated_date(meta.get('verifiedAt')),
                                      updated_date(meta.get('created'))) if stamp is not None),
                 default=None)
    return updated, latest


def _read_head(page: Path) -> str | None:
    try:
        with open(page, 'rb') as handle:
            return handle.read(HEAD_BYTES).decode('utf-8', errors='replace')
    except OSError:
        return None


def _read_card(page: Path, max_bytes: int) -> str | None:
    try:
        info = page.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        with page.open('rb') as handle:
            data = handle.read(max_bytes + 1)
        return data.decode('utf-8') if len(data) <= max_bytes else None
    except (OSError, UnicodeDecodeError):
        return None


def open_verify_targets(root: Path, *, store=None) -> set[str]:
    """Project-relative ``targetPath`` of every queued or claimed verify row.

    An absent ledger has none. A ledger that exists but cannot be read raises
    ``LedgerUnavailable``: the caller prunes nothing.
    """
    try:
        if store is None:
            if not pipeline.pipeline_db_path(root).exists():
                return set()
            with pipeline.open_pipeline(root, readonly=True) as ledger:
                return open_verify_targets(root, store=ledger)
        rows = store.open_verify_jobs()
    except Exception as exc:  # noqa: BLE001 - any ledger failure stops the pass
        raise LedgerUnavailable(type(exc).__name__) from exc
    return {row['payload'].get('targetPath') for row in rows
            if isinstance(row.get('payload'), dict) and isinstance(row['payload'].get('targetPath'), str)}


def candidates(root: Path, wiki_root: Path, pages: list[Path], *, now: date | None = None,
               max_bytes: int) -> tuple[list[tuple[date, Path, str]], int, str | None]:
    """Return oldest candidates first, open review count, and any clock hold.

    Only the frontmatter window is read for a card that is not old enough.
    """
    open_targets = open_verify_targets(root)
    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            return _collect_candidates(root, wiki_root, pages, open_targets, now or today(), max_bytes, store)
    except FileNotFoundError:
        return [], 0, None


def _collect_candidates(root, wiki_root, pages, open_targets, now, max_bytes, store):
    found = []
    held = 0
    newest = date.min
    for page in pages:
        head = _read_head(page)
        if head is None or not head.startswith('---\n'):
            continue
        end = head.find('\n---\n', 4)
        if end < 0:
            continue
        updated, stamp = _dates(head[:end + 5])
        if stamp is not None:
            newest = max(newest, stamp)
        if updated is None or stamp is None or (now - stamp).days <= lifecycle_types.PRUNE_AGE_DAYS:
            continue
        text = _read_card(page, max_bytes)
        if (text is None or not card_api.card_sources_allowed(text, ())
                or not card_api.auto_writable_text(text, automatic_source=True)[0]
                or not pipeline.card_image_matches(root, page, text, store=store)
                or _dates(text) != (updated, stamp)):
            continue
        if page.relative_to(root).as_posix() in open_targets:
            held += 1
            continue
        found.append((stamp, page, text))
    found.sort(key=lambda item: (item[0], item[1].relative_to(wiki_root).as_posix()))
    reason = ('prune_clock_ahead' if found and (now - newest).days > lifecycle_types.PRUNE_CLOCK_MAX_GAP_DAYS
              else None)
    return found, held, reason


def plan(card_count: int, found: list) -> int:
    """How many candidates this run deletes: only enough to reach the limit, at most the per-run cap."""
    if card_count <= lifecycle_types.PRUNE_CARD_LIMIT:
        return 0
    return min(card_count - lifecycle_types.PRUNE_CARD_LIMIT, lifecycle_types.MAX_PRUNE_PER_RUN, len(found))


def prune(root: Path, wiki_root: Path, selected, pages: list[Path], *, deadline_passed, log,
          max_bytes: int, recount, now: date | None = None, compile_cfg=None) -> dict:
    """Delete age candidates until the wiki is back at the limit; returns the counts."""
    from memvane.wiki.lifecycle import wiki_source_retire
    result = {'cards': len(pages), 'limit': lifecycle_types.PRUNE_CARD_LIMIT, 'candidates': 0, 'planned': 0,
              'deleted': 0, 'verifyHeld': 0, 'skipped': 0}
    if len(pages) <= lifecycle_types.PRUNE_CARD_LIMIT:
        return result
    try:
        found, held, hold = candidates(root, wiki_root, pages, now=now, max_bytes=max_bytes)
    except LedgerUnavailable as exc:
        log(f"DEFER prune {PRUNE_REASON}: pipeline ledger unreadable ({exc}); nothing deleted")
        result['ledger'] = 'unavailable'
        return result
    result['candidates'] = len(found)
    result['verifyHeld'] = held
    if hold is not None:
        log(f'DEFER prune {PRUNE_REASON}: {hold}')
        result['reason'] = hold
        return result
    need = plan(len(pages), found)
    result['planned'] = need
    expected_paths = set(pages)
    for stamp, page, text in found:
        if result['deleted'] >= need:
            break
        if (result['deleted'] or result['skipped']) and deadline_passed():
            log(f"DEFER prune {PRUNE_REASON}: run deadline after {result['deleted']} deletions; "
                f"next run continues")
            break
        target = page.relative_to(root).as_posix()

        def allowed(target=target):
            try:
                if target in open_verify_targets(root):
                    return False
            except LedgerUnavailable:
                return False
            current = set(recount())
            if current != expected_paths:
                result['reason'] = 'prune_census_changed'
                return False
            return len(current) > lifecycle_types.PRUNE_CARD_LIMIT
        # Counted only (rule 3): a card left in place is judged again on the next run.
        outcome = wiki_source_retire.delete_card(root, wiki_root, selected, page, text, PRUNE_REASON,
                                                 allowed=allowed, compile_cfg=compile_cfg)
        log(f"PRUNE {PRUNE_REASON} {target} (updated={stamp.isoformat()}): {outcome}")
        if outcome in ('deleted', 'deleted_unconfirmed'):
            result['deleted'] += 1
            expected_paths.remove(page)
        else:
            result['skipped'] += 1
        if outcome == 'gone' or result.get('reason') == 'prune_census_changed':
            result['reason'] = 'prune_census_changed'
            break
    return result


def run_step(root: Path, wiki_root: Path, selected, pages: list[Path], *, deadline: float, log,
             max_bytes: int, recount, now: date | None = None, compile_cfg=None) -> tuple[list[Path], dict | None]:
    """The lifecycle run's prune step: ``(pages after it, counts)``; counts are None at or under the limit."""
    try:
        if len(pages) <= lifecycle_types.PRUNE_CARD_LIMIT and not pipeline.pending_prunes(root):
            return pages, None
        lock = workspace.try_compile_run_lock(root)
    except (OSError, ValueError, sqlite3.Error):
        lock = None
    if lock is None:
        log('DEFER prune: prune_compile_owner_busy')
        return pages, None
    try:
        return _locked_run_step(root, wiki_root, selected, pages, deadline=deadline, log=log,
                                max_bytes=max_bytes, recount=recount, now=now, compile_cfg=compile_cfg)
    finally:
        os.close(lock)


def _locked_run_step(root, wiki_root, selected, pages, *, deadline, log, max_bytes, recount, now, compile_cfg):
    from memvane.wiki.lifecycle import prune_unlink
    if prune_unlink.recover(root, wiki_root, selected, log):
        pages = recount()
    limit = lifecycle_types.PRUNE_CARD_LIMIT
    if len(pages) <= limit:
        prune_unlink.request_pending_sync(root, selected, log)
        return pages, None
    pruned = prune(root, wiki_root, selected, pages, deadline_passed=lambda: time.monotonic() >= deadline,
                   log=log, max_bytes=max_bytes, recount=recount, now=now, compile_cfg=compile_cfg)
    prune_unlink.request_pending_sync(root, selected, log)
    log(f"PRUNE cards={pruned['cards']} limit={limit} candidates={pruned['candidates']} "
        f"planned={pruned['planned']} deleted={pruned['deleted']} verifyHeld={pruned['verifyHeld']} "
        f"skipped={pruned['skipped']}")
    if pruned['deleted'] or pruned.get('reason') == 'prune_census_changed':
        pages = recount()
    if len(pages) > limit:
        log(f"PRUNE over limit: {len(pages) - limit} cards above {limit} remain; "
            f"the judgement runs on all {len(pages)} cards")
    return pages, pruned


def report(root: Path, wiki_root: Path, pages: list[Path], *, max_bytes: int,
           now: date | None = None, preview_store=None) -> dict:
    """Read-only prune census for ``dry_run``: candidates and how many a run would delete."""
    result = {'cards': len(pages), 'limit': lifecycle_types.PRUNE_CARD_LIMIT, 'ageDays': lifecycle_types.PRUNE_AGE_DAYS,
              'perRun': lifecycle_types.MAX_PRUNE_PER_RUN, 'candidates': 0, 'verifyHeld': 0, 'wouldDelete': 0}
    if len(pages) <= lifecycle_types.PRUNE_CARD_LIMIT or preview_store is None:
        return result
    try:
        open_targets = open_verify_targets(root, store=preview_store)
        found, held, hold = _collect_candidates(root, wiki_root, pages, open_targets, now or today(),
                                                max_bytes, preview_store)
    except LedgerUnavailable as exc:
        result['ledger'] = 'unavailable:' + str(exc)
        return result
    if hold is not None:
        result['reason'] = hold
    result.update(candidates=len(found), verifyHeld=held, wouldDelete=0 if hold else plan(len(pages), found))
    return result
