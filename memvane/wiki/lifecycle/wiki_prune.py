"""Plan and delete the oldest untouched automatic cards above the cleanup target."""
from __future__ import annotations

from datetime import date, datetime, timezone
from functools import lru_cache
import os
import logging
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

from memvane.wiki.card import api as card_api, types as card_types
from memvane.wiki.lifecycle import types as lifecycle_types
from memvane.wiki.lifecycle.types import PRUNE_REASON
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace

# The frontmatter of a real card is a few hundred bytes; ``updated`` is read from this window.
HEAD_BYTES = 16384
PRUNE_CENSUS_SECONDS = 35.0
ENABLED = False
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_TIMESTAMP = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2})'
                        r'(\.[0-9]{1,6})?(Z|[+-][0-9]{2}:[0-9]{2})?')


class LedgerUnavailable(RuntimeError):
    """The pipeline ledger exists but could not be read: prune nothing."""


class CensusPending(RuntimeError):
    """The age census has a durable prefix to resume."""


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
    return _metadata_dates(meta)


def _metadata_dates(meta):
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
               max_bytes: int, census_expired=None) -> tuple[list[tuple[date, Path, str | None]], int, str | None]:
    """Return oldest candidates first, open review count, and any clock hold.

    Only the frontmatter window is read for a card that is not old enough.
    """
    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            open_targets = open_verify_targets(root, store=store)
            return _advance_census(root, wiki_root, pages, open_targets, now or today(),
                                   max_bytes, store, census_expired)
    except FileNotFoundError:
        return [], 0, None
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise LedgerUnavailable(type(exc).__name__) from exc


def _advance_census(root, wiki_root, pages, open_targets, now, max_bytes, store, expired):
    from memvane.wiki.lifecycle import census_progress
    state_key = workspace.project_key(str(root), str(wiki_root))
    path = workspace.state_dir() / (state_key + '-wiki-prune-census.json')
    signature = [now.isoformat(), census_progress.wiki_token(wiki_root, pages), sorted(open_targets)]
    state = workspace.read_state(path)
    seen = state.get('seen')
    if state.get('signature') != signature or type(seen) is not int or not 0 <= seen <= len(pages):
        state, seen = {}, 0
    previous = []
    if state:
        try:
            paths = {page.relative_to(wiki_root).as_posix() for page in pages[:seen]}
            previous = [(date.fromisoformat(stamp), wiki_root / rel, None)
                        for stamp, rel in state['found'] if rel in paths]
            if (len(previous) != len(state['found'])
                    or any(type(state.get(key)) is not int or not 0 <= state[key] <= seen
                           for key in ('held', 'machines'))):
                raise ValueError('invalid prune census counters')
        except (KeyError, TypeError, ValueError, OverflowError):
            logging.getLogger(__name__).warning('discarding invalid wiki age census')
            state, seen, previous = {}, 0, []
    found, held, newest, processed, machines = _collect_candidates(
        root, pages[seen:], open_targets, now, max_bytes, store, expired=expired)
    found = previous + found
    held += state.get('held', 0)
    machines += state.get('machines', 0)
    newest = max(newest, updated_date(state.get('newest')) or date.min)
    seen += processed
    if state or seen < len(pages):
        workspace.write_state_atomic(path, {
            'signature': signature, 'seen': seen, 'held': held, 'newest': newest.isoformat(), 'machines': machines,
            'found': [[stamp.isoformat(), page.relative_to(wiki_root).as_posix()] for stamp, page, _ in found],
        })
    if seen < len(pages):
        raise CensusPending(seen)
    return _finish_census(wiki_root, now, found, held, newest, machines)


def _collect_candidates(root, pages, open_targets, now, max_bytes, store, *, expired=None):
    found = []
    held = 0
    newest = date.min
    processed = 0
    machines = 0
    for page in pages:
        if processed and expired is not None and expired():
            break
        processed += 1
        head = _read_head(page)
        if head is None or not head.startswith('---\n'):
            continue
        end = head.find('\n---\n', 4)
        if end < 0:
            continue
        meta, valid = card_api.parse_frontmatter(head[:end + 5])
        if not valid:
            continue
        triggers = meta.get('triggers')
        creator = meta.get('createdBy')
        machines += bool(isinstance(creator, str) and creator in card_types.CREATED_BY_NAMES
                         and isinstance(triggers, list) and triggers
                         and all(isinstance(trigger, str) and trigger in card_types.AUTO_SOURCE_TRIGGERS
                                 for trigger in triggers))
        updated, stamp = _metadata_dates(meta)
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
    return found, held, newest, processed, machines


def _finish_census(wiki_root, now, found, held, newest, machines):
    found.sort(key=lambda item: (item[0], item[1].relative_to(wiki_root).as_posix()))
    gap = (now - newest).days
    suspected = (gap > lifecycle_types.PRUNE_CLOCK_MAX_GAP_DAYS
                 or (gap > lifecycle_types.PRUNE_CLOCK_RATIO_GAP_DAYS and len(found) * 2 > machines))
    reason = 'prune_clock_ahead' if found and suspected else None
    return found, held, reason


@lru_cache(maxsize=1)
def _boot_session():
    try:
        if sys.platform == 'darwin':
            result = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'],
                                    capture_output=True, text=True, check=True, timeout=1)
            return result.stdout.strip() or None
        return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip() or None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def _clock_guard(root, wiki_root, today_utc, reason, *, write):
    key = workspace.project_key(str(root), str(wiki_root))
    path = workspace.state_dir() / (key + '-wiki-prune-clock.json')
    state = workspace.read_state(path)
    boot, wall, tick = _boot_session(), time.time(), time.monotonic()
    if reason is None:
        if write:
            workspace.write_state_atomic(path, {'lastSane': [boot, today_utc.toordinal(), tick]})
        return None
    sane = state.get('lastSane')
    if (boot is not None and isinstance(sane, list) and len(sane) == 3
            and sane[0] == boot and all(isinstance(x, (float, int)) for x in sane[1:])):
        if tick >= sane[2] and today_utc.toordinal() - sane[1] - (tick - sane[2]) / 86_400 > 7:
            return reason  # An observed jump calls for fixing the UTC clock.
    first = state.get('pending')
    if (isinstance(first, list) and len(first) == 3
            and first[0] == boot and all(isinstance(x, (float, int)) for x in first[1:])):
        elapsed, monotonic = wall - first[1], tick - first[2]
        if monotonic >= lifecycle_types.PRUNE_CLOCK_CONFIRM_SECONDS and abs(elapsed - monotonic) <= 300:
            return None
        if monotonic >= 0 and abs(elapsed - monotonic) <= 300:
            return reason
    if write:
        workspace.write_state_atomic(path, {**state, 'pending': [boot, wall, tick]})
    return reason


def plan(card_count: int, found: list) -> int:
    """How many candidates this run deletes: only enough to reach the limit, at most the per-run cap."""
    if card_count <= lifecycle_types.PRUNE_CARD_LIMIT:
        return 0
    return min(card_count - lifecycle_types.PRUNE_CARD_LIMIT, lifecycle_types.MAX_PRUNE_PER_RUN, len(found))


def prune(root: Path, wiki_root: Path, selected, pages: list[Path], *, deadline_passed, log,
          max_bytes: int, recount, now: date | None = None, compile_cfg=None, census_expired=None) -> dict:
    """Delete age candidates until the wiki is back at the limit; returns the counts."""
    from memvane.wiki.lifecycle import wiki_source_retire
    result = {'cards': len(pages), 'limit': lifecycle_types.PRUNE_CARD_LIMIT, 'candidates': 0, 'planned': 0,
              'deleted': 0, 'verifyHeld': 0, 'skipped': 0}
    if len(pages) <= lifecycle_types.PRUNE_CARD_LIMIT:
        return result
    try:
        found, held, hold = candidates(root, wiki_root, pages, now=now, max_bytes=max_bytes,
                                       census_expired=census_expired)
    except CensusPending as exc:
        result.update(reason='prune_census_deadline', censusSeen=exc.args[0])
        log(f"DEFER prune census: {exc.args[0]}/{len(pages)} cards")
        return result
    except LedgerUnavailable as exc:
        log(f"DEFER prune {PRUNE_REASON}: pipeline ledger unreadable ({exc}); nothing deleted")
        result['ledger'] = 'unavailable'
        return result
    result['candidates'] = len(found)
    result['verifyHeld'] = held
    hold = _clock_guard(root, wiki_root, now or today(), hold, write=True)
    if hold is not None:
        log(f'DEFER prune {PRUNE_REASON}: {hold}')
        from memvane.diagnostics import api as diagnostics
        diagnostics.emit('wiki_prune', outcome='deferred', reason=hold, decision=selected[0])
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
        if text is None:
            text = _read_card(page, max_bytes)
        if text is None or _dates(text)[1] != stamp:
            result['skipped'] += 1
            continue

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
            if deadline_passed():
                result['reason'] = 'prune_mutation_deadline'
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
        if result.get('reason') == 'prune_mutation_deadline':
            break
        if outcome == 'gone' or result.get('reason') == 'prune_census_changed':
            result['reason'] = 'prune_census_changed'
            break
    return result


def run_step(root: Path, wiki_root: Path, selected, pages: list[Path], *, deadline: float, log,
             max_bytes: int, recount, now: date | None = None, compile_cfg=None) -> tuple[list[Path], dict | None]:
    """The lifecycle run's prune step: ``(pages after it, counts)``; counts are None at or under the limit."""
    if not ENABLED:
        return pages, None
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
    census_deadline = min(deadline, time.monotonic() + PRUNE_CENSUS_SECONDS)
    pruned = prune(root, wiki_root, selected, pages, deadline_passed=lambda: time.monotonic() >= deadline,
                   log=log, max_bytes=max_bytes, recount=recount, now=now, compile_cfg=compile_cfg,
                   census_expired=lambda: time.monotonic() >= census_deadline)
    prune_unlink.request_pending_sync(root, selected, log)
    if pruned['deleted']:
        from memvane.diagnostics import api as diagnostics
        diagnostics.emit('wiki_prune', outcome='deleted', reason=PRUNE_REASON,
                         count=pruned['deleted'], decision=selected[0])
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
    result = {'enabled': ENABLED, 'cards': len(pages), 'limit': lifecycle_types.PRUNE_CARD_LIMIT,
              'ageDays': lifecycle_types.PRUNE_AGE_DAYS,
              'perRun': lifecycle_types.MAX_PRUNE_PER_RUN, 'candidates': 0, 'verifyHeld': 0, 'wouldDelete': 0}
    if len(pages) <= lifecycle_types.PRUNE_CARD_LIMIT or preview_store is None:
        return result
    try:
        open_targets = open_verify_targets(root, store=preview_store)
        today_utc = now or today()
        found, held, newest, _, machines = _collect_candidates(
            root, pages, open_targets, today_utc, max_bytes, preview_store)
        found, held, hold = _finish_census(wiki_root, today_utc, found, held, newest, machines)
        if ENABLED:
            hold = _clock_guard(root, wiki_root, today_utc, hold, write=False)
    except LedgerUnavailable as exc:
        result['ledger'] = 'unavailable:' + str(exc)
        return result
    if hold is not None:
        result['reason'] = hold
    result.update(candidates=len(found), verifyHeld=held,
                  wouldDelete=plan(len(pages), found) if ENABLED and not hold else 0)
    return result
