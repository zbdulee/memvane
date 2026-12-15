"""Machine-review stamp: the verification status and its proof fields."""
from __future__ import annotations

from datetime import date, datetime, timezone
import unicodedata
from pathlib import Path

from memvane.settings import types as settings_types
from memvane.wiki.card import api as yaml_scalars
from memvane.wiki.card.api import render_frontmatter_fields as _render_frontmatter_fields
from memvane.wiki.card.types import SOURCE_SPANS_KEY
from memvane.wiki.workspace import api as workspace_files
from memvane.wiki.workspace.api import write_text_atomic


@workspace_files.guard_path
def stamp_verification(path: Path, status: str, engine: str, mode: str,
                       body_hash: str | None, source_spans: list | None = None, *, owner=None, expected=None) -> bool:
    """Write a machine-review outcome — status AND all three proof fields together.

    Single writer so a status can never land without its proof. The live corpus shows
    what the split costs: 27 `status: verified` cards carry no `verifiedAt` at all
    (all of them `verifiedBy: agent-full-source`, a string this codebase never
    writes — a hand/agent backfill that stamped the status and skipped the proof).

    `verifiedMode` records WHO checked relative to who wrote (see
    wiki_verify_worker.VERIFIED_MODE_*): a card verified by the same engine that
    produced it is a self-review, and self-preference bias makes that a weaker
    claim than a cross-engine pass. The field is absent on every card verified
    before this existed — absence therefore means "unknown, most likely self"
    (measured 655/688), never "cross-engine".

    `source_spans` (verifier-cited line spans, `source_spans.derive_spans`) are
    written in the **same atomic write** as the status, and only on `verified`.
    Every stamp without spans removes an existing list — contested, a pass with
    no locatable quote, and every other writer of this function alike — so a
    span list always belongs to the verdict stamped next to it. The list must be
    complete and bound to this card's own `sourceRevisions`; otherwise nothing is
    written (no partial proof).
    """
    try:
        expected_text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return False
    if expected is not None and expected != expected_text:
        return False
    rendered = render_verification(path, status, engine, mode, body_hash, source_spans,
                                   datetime.now(timezone.utc))
    return rendered is not None and write_rendered_verification(path, rendered, expected_text, owner=owner)


def render_verification(path: Path, status: str, engine: str, mode: str,
                        body_hash: str | None, source_spans: list | None, now: datetime) -> str | None:
    """Render one verification stamp without mutating the card."""
    try:
        expected_text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    except UnicodeError:
        if source_spans:
            return None
        raise
    return render_verification_text(expected_text, status, engine, mode, body_hash, source_spans, now)


def render_verification_text(expected_text: str, status: str, engine: str, mode: str,
                             body_hash: str | None, source_spans: list | None, now: datetime) -> str | None:
    """Render the stamp onto card text (a replacement image has no file yet)."""
    emitted = None
    if source_spans:
        emitted = yaml_scalars.dump_source_spans(source_spans)
        if status != "verified" or not emitted:
            return None
        from memvane.wiki.card import api as spans_module
        if not spans_module.bound_to_revisions(
                yaml_scalars.load_source_spans(emitted) or [],
                spans_module.card_revisions(expected_text)):
            return None
    return _render_frontmatter_fields(expected_text, {
        "status": status,
        "updated": _updated_date(expected_text, now),
        "verifiedBy": str(engine or "unknown"),
        # Pending-refresh events retain microseconds. Verification stamps need
        # the same precision so the index worker can distinguish a completed
        # card from a sibling written during an unfinished event.
        "verifiedAt": now.isoformat(
            timespec="microseconds").replace("+00:00", "Z"),
        "verifiedMode": mode if mode in settings_types.VERIFIED_MODES else settings_types.VERIFIED_MODE_UNKNOWN,
        # 검증기가 실제로 읽은 본문의 지문. **호출자가 넘긴다** — 여기서 파일을 다시 읽어
        # 계산하면 검수 중에 본문이 바뀐 경우 "검증되지 않은 새 본문"에 verified 가 찍힌다.
        # 호출자 값이면 그 경우 디스크와 불일치해 recall 이 fail-closed 로 거른다.
        # None 이면 키를 쓰지 않는다(`patch_frontmatter_fields` 규약) = 결속 없는 legacy
        # 형태이고, 그것이 필요한 경로는 지금 없다(양 호출부 모두 값을 넘긴다).
        "verifiedBodyHash": body_hash,
    }, blocks={SOURCE_SPANS_KEY: emitted})


def render_discard_text(expected_text: str, now: datetime) -> str | None:
    """Render ``status: discarded`` onto card text, clearing verification proof fields."""
    updates: dict = {"status": "discarded", "updated": _updated_date(expected_text, now)}
    for field in settings_types.VERIFY_PROOF_FIELDS:
        updates[field] = None
    return _render_frontmatter_fields(expected_text, updates, blocks={SOURCE_SPANS_KEY: None})


def _updated_date(text, now):
    utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    today = utc.date()
    meta, _ = yaml_scalars.parse_frontmatter(text)
    previous = meta.get('updated')
    if isinstance(previous, str):
        try:
            return max(today, date.fromisoformat(previous))
        except ValueError:
            pass
    return today


def write_rendered_verification(path: Path, rendered: str, expected_text: str, *, owner=None) -> bool:
    """Write the previously rendered stamp only while its input remains current."""
    try:
        if (not yaml_scalars.card_sources_allowed(expected_text, report=True)
                or not yaml_scalars.card_sources_allowed(rendered, report=True)
                or path.read_text(encoding='utf8') != expected_text):
            return False
    except (OSError, UnicodeError):
        return False
    # The verify worker publishes through ``pipeline.publish_card``; this direct
    # writer serves manual stamps under the card's mutation lock.
    return write_text_atomic(path, rendered)


# -- deterministic checks of the original review quotes -----------------------------------------

_MAX_CLAIMS = 64
_MAX_QUOTE_CHARS = 4000
_MAX_SOURCE_BYTES = 4 * 1024 * 1024


def _normalized(text):
    return unicodedata.normalize('NFC', text.replace('\r\n', '\n'))


def _unique_quote_reason(quote, text):
    first = text.find(quote)
    if first < 0:
        return 'quote_text_mismatch'
    return 'quote_not_unique' if text.find(quote, first + 1) >= 0 else None


def _check_quote(claim, snapshots):
    path = claim.get('sourcePath')
    if not isinstance(path, str) or path not in snapshots:
        return 'quote_path_unknown'
    quote = claim['quote']
    if len(quote) > _MAX_QUOTE_CHARS:
        return 'quote_evidence_missing'
    text = snapshots[path]
    if 'startLine' in claim or 'endLine' in claim:
        start, end = claim.get('startLine'), claim.get('endLine')
        lines = text.splitlines(keepends=True)
        if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(lines):
            return 'quote_range_invalid'
        selected = ''.join(lines[start - 1:end])
        return None if _normalized(quote) in _normalized(selected) else 'quote_text_mismatch'
    result = _unique_quote_reason(quote, text)
    if result != 'quote_text_mismatch':
        return result
    return _unique_quote_reason(_normalized(quote), _normalized(text))


def _quote_reason(claims, snapshots):
    if not isinstance(claims, list) or len(claims) > _MAX_CLAIMS:
        return 'quote_evidence_missing'
    cited = [claim for claim in claims if isinstance(claim, dict)
             and isinstance(claim.get('quote'), str) and claim['quote'].strip()]
    if not cited:
        return 'quote_evidence_missing'
    for claim in cited:
        reason = _check_quote(claim, snapshots)
        if reason is not None:
            return reason
    return None


def _snapshots(root, config, revisions):
    allow = yaml_scalars.allow_roots_of(config)
    snapshots = {}
    for revision in revisions:
        path = revision['path']
        resolved, reason = yaml_scalars.resolve_existing_source(path, root, allow)
        if resolved is None:
            unavailable = {'missing': 'source_changed', 'stat_failed': 'source_io', 'resolve_failed': 'source_io'}
            return {}, unavailable.get(reason, 'source_unavailable')
        if path in snapshots:
            return {}, 'source_unavailable'
        try:
            if resolved.stat().st_size > _MAX_SOURCE_BYTES:
                return {}, 'source_unavailable'
            stable = yaml_scalars.snapshot_bytes(resolved, strict=True)
        except FileNotFoundError:
            return {}, 'source_changed'
        except OSError:
            return {}, 'source_io'
        if stable is None:
            return {}, 'source_io'
        if (stable[0]['sha256'] != revision['sha256'] or stable[0]['size'] != revision['size']):
            return {}, 'source_changed'
        try:
            snapshots[path] = stable[1].decode('utf-8')
        except UnicodeError:
            return {}, 'source_unavailable'
    return snapshots, None
