"""Delete the oldest machine cards while the wiki holds more than ``PRUNE_CARD_LIMIT``.

The lifecycle run calls ``prune`` before its card judgement, and only while
the wiki has more than ``types.PRUNE_CARD_LIMIT`` cards (``card_paths``, the
lifecycle's own card count). A candidate is a card the plugin wrote on its own
and nobody edited since:

- the plugin owns its bytes (``auto_writable_text``: plugin ``createdBy``,
  one managed block, not ``superseded``);
- every ``triggers`` entry is an automatic source trigger
  (``types.MACHINE_TRIGGERS``); a ``manual`` or session card is never a
  candidate;
- no text outside the managed block other than the disclaimer and HTML
  comments, and a ``verifiedBodyHash`` that, when present, still matches the
  body of a ``verified`` card (the human-edit rules of the compile
  ``supersession`` judgement);
- frontmatter ``updated`` is a date more than ``types.PRUNE_AGE_DAYS`` days
  before today (UTC). A card without a readable ``updated`` is not a
  candidate;
- no queued or claimed verify row targets the card (its review or replacement
  is still in flight).

Candidates go oldest ``updated`` first (path breaks ties) and the pass stops
as soon as the card count is back at the limit, after
``types.MAX_PRUNE_PER_RUN`` deletions, or at the run deadline (the first
deletion is always attempted, so every run makes progress). Each deletion is
``wiki_source_retire.delete_card``: the card and wiki locks, the bytes judged
here compared again, the verify-row check repeated under the locks, unlink
with no ``retired-wiki/`` copy, and one ``deleted`` activity line with reason
``pruned_by_age``.

No ledger row is written or removed. ``card_generations`` is history no
decision reads (retention trims it); a card with an open verify row is not
deleted. Nothing enqueues its source again: a source is compiled after it
changes, so a pruned card comes back only when its source is edited (the rule
for a card a person deleted).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import stat
import time
from pathlib import Path

from memvane.wiki.card import api as card_api
from memvane.wiki.card.types import (AUTO_BLOCK_RE, AUTO_DISCLAIMER_PREFIXES, COMMENT_CLOSE, COMMENT_OPEN,
                                     FRONTMATTER_RE)
from memvane.wiki.lifecycle import types as lifecycle_types
from memvane.wiki.lifecycle.types import MACHINE_TRIGGERS, PRUNE_REASON

# The frontmatter of a real card is a few hundred bytes; ``updated`` is read from this window.
HEAD_BYTES = 16384


class LedgerUnavailable(RuntimeError):
    """The pipeline ledger exists but could not be read: prune nothing."""


def today() -> date:
    return datetime.now(timezone.utc).date()


def _strip_comments(text: str) -> str:
    """Drop complete ``<!-- ... -->`` comments; an unclosed one stays."""
    out = []
    pos = 0
    while True:
        start = text.find(COMMENT_OPEN, pos)
        end = -1 if start < 0 else text.find(COMMENT_CLOSE, start + len(COMMENT_OPEN))
        if end < 0:
            out.append(text[pos:])
            return ''.join(out)
        out.append(text[pos:start])
        pos = end + len(COMMENT_CLOSE)


def _hand_written(body: str) -> bool:
    """Text outside the single managed block (``supersession._hand_written``'s rule)."""
    blocks = list(AUTO_BLOCK_RE.finditer(body))
    if len(blocks) != 1:
        return True
    outside = body[:blocks[0].start()] + '\n' + body[blocks[0].end():]
    lines = [line for line in outside.split('\n') if not line.lstrip().startswith(AUTO_DISCLAIMER_PREFIXES)]
    return bool(_strip_comments('\n'.join(lines)).strip())


def updated_date(value) -> date | None:
    """The ``updated`` frontmatter value as a date; None when absent or unreadable."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return date.fromisoformat(text) if len(text) == 10 else (
            datetime.fromisoformat(text.replace('Z', '+00:00')).date())
    except ValueError:
        return None


def machine_card(text: str) -> bool:
    """A card the plugin wrote from a source on its own and nobody edited since."""
    match = FRONTMATTER_RE.match(text)
    if match is None or not card_api.card_sources_allowed(text, ()):
        return False
    if not card_api.auto_writable_text(text)[0]:
        return False
    meta, ok = card_api.parse_frontmatter(text)
    if not ok:
        return False
    triggers = meta.get('triggers')
    if (not isinstance(triggers, list) or not triggers
            or any(trigger not in MACHINE_TRIGGERS for trigger in triggers)):
        return False
    if _hand_written(text[match.end():]):
        return False
    digest = meta.get('verifiedBodyHash')
    if digest not in (None, '', []):
        return meta.get('status') == 'verified' and digest == card_api.card_body_hash(text)
    return True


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
        return page.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None


def open_verify_targets(root: Path) -> set[str]:
    """Project-relative ``targetPath`` of every queued or claimed verify row.

    An absent ledger has none. A ledger that exists but cannot be read raises
    ``LedgerUnavailable``: the caller prunes nothing.
    """
    from memvane.wiki.pipeline import api as pipeline
    try:
        if not pipeline.pipeline_db_path(root).exists():
            return set()
        with pipeline.open_pipeline(root, readonly=True) as store:
            rows = store.open_verify_jobs()
    except Exception as exc:  # noqa: BLE001 - any ledger failure stops the pass
        raise LedgerUnavailable(type(exc).__name__) from exc
    return {row['payload'].get('targetPath') for row in rows
            if isinstance(row.get('payload'), dict) and isinstance(row['payload'].get('targetPath'), str)}


def candidates(root: Path, wiki_root: Path, pages: list[Path], *, now: date | None = None,
               max_bytes: int) -> tuple[list[tuple[date, Path, str]], int]:
    """``([(updated, page, text)] oldest first, open_verify_held)`` of the age candidates.

    Only the frontmatter window is read for a card that is not old enough.
    """
    now = now or today()
    open_targets = open_verify_targets(root)
    found = []
    held = 0
    for page in pages:
        head = _read_head(page)
        if head is None or not head.startswith('---\n'):
            continue
        end = head.find('\n---\n', 4)
        if end < 0:
            continue
        # The writer's own frontmatter parser: ``parse_frontmatter_scalars`` reads only the recall keys.
        meta, ok = card_api.parse_frontmatter(head[:end + 5])
        stamp = updated_date(meta.get('updated')) if ok else None
        if stamp is None or (now - stamp).days <= lifecycle_types.PRUNE_AGE_DAYS:
            continue
        text = _read_card(page, max_bytes)
        if text is None or not machine_card(text):
            continue
        if page.relative_to(root).as_posix() in open_targets:
            held += 1
            continue
        found.append((stamp, page, text))
    found.sort(key=lambda item: (item[0], item[1].relative_to(wiki_root).as_posix()))
    return found, held


def plan(card_count: int, found: list) -> int:
    """How many candidates this run deletes: only enough to reach the limit, at most the per-run cap."""
    if card_count <= lifecycle_types.PRUNE_CARD_LIMIT:
        return 0
    return min(card_count - lifecycle_types.PRUNE_CARD_LIMIT, lifecycle_types.MAX_PRUNE_PER_RUN, len(found))


def prune(root: Path, wiki_root: Path, selected, pages: list[Path], *, deadline_passed, log,
          max_bytes: int) -> dict:
    """Delete age candidates until the wiki is back at the limit; returns the counts."""
    from memvane.wiki.lifecycle import wiki_source_retire
    result = {'cards': len(pages), 'limit': lifecycle_types.PRUNE_CARD_LIMIT, 'candidates': 0, 'planned': 0,
              'deleted': 0, 'verifyHeld': 0, 'skipped': 0}
    if len(pages) <= lifecycle_types.PRUNE_CARD_LIMIT:
        return result
    try:
        found, held = candidates(root, wiki_root, pages, max_bytes=max_bytes)
    except LedgerUnavailable as exc:
        log(f"DEFER prune {PRUNE_REASON}: pipeline ledger unreadable ({exc}); nothing deleted")
        result['ledger'] = 'unavailable'
        return result
    result['candidates'] = len(found)
    result['verifyHeld'] = held
    need = plan(len(pages), found)
    result['planned'] = need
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
                return target not in open_verify_targets(root)
            except LedgerUnavailable:
                return False
        # Counted only (rule 3): a card left in place is judged again on the next run.
        outcome = wiki_source_retire.delete_card(root, wiki_root, selected, page, text, PRUNE_REASON,
                                                 allowed=allowed)
        log(f"PRUNE {PRUNE_REASON} {target} (updated={stamp.isoformat()}): {outcome}")
        if outcome == 'deleted':
            result['deleted'] += 1
        else:
            result['skipped'] += 1
    return result


def run_step(root: Path, wiki_root: Path, selected, pages: list[Path], *, deadline: float, log,
             max_bytes: int, recount) -> tuple[list[Path], dict | None]:
    """The lifecycle run's prune step: ``(pages after it, counts)``; counts are None at or under the limit."""
    limit = lifecycle_types.PRUNE_CARD_LIMIT
    if len(pages) <= limit:
        return pages, None
    pruned = prune(root, wiki_root, selected, pages, deadline_passed=lambda: time.monotonic() >= deadline,
                   log=log, max_bytes=max_bytes)
    log(f"PRUNE cards={pruned['cards']} limit={limit} candidates={pruned['candidates']} "
        f"planned={pruned['planned']} deleted={pruned['deleted']} verifyHeld={pruned['verifyHeld']} "
        f"skipped={pruned['skipped']}")
    if pruned['deleted']:
        pages = recount()
    if len(pages) > limit:
        log(f"PRUNE over limit: {len(pages) - limit} cards above {limit} remain; "
            f"the judgement runs on all {len(pages)} cards")
    return pages, pruned


def report(root: Path, wiki_root: Path, pages: list[Path], *, max_bytes: int) -> dict:
    """Read-only prune census for ``dry_run``: candidates and how many a run would delete."""
    result = {'cards': len(pages), 'limit': lifecycle_types.PRUNE_CARD_LIMIT, 'ageDays': lifecycle_types.PRUNE_AGE_DAYS,
              'perRun': lifecycle_types.MAX_PRUNE_PER_RUN, 'candidates': 0, 'verifyHeld': 0, 'wouldDelete': 0}
    if len(pages) <= lifecycle_types.PRUNE_CARD_LIMIT:
        return result
    try:
        found, held = candidates(root, wiki_root, pages, max_bytes=max_bytes)
    except LedgerUnavailable as exc:
        result['ledger'] = 'unavailable:' + str(exc)
        return result
    result.update(candidates=len(found), verifyHeld=held, wouldDelete=plan(len(pages), found))
    return result
