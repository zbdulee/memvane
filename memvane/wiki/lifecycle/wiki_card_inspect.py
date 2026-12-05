"""Card inspection, freshness probing, and mass-deletion guard helpers for wiki lifecycle."""
from __future__ import annotations

import json
import stat
from pathlib import Path

from memvane.settings import api as source_text
from memvane.wiki.card import api as wc
from memvane.wiki.card.types import (
    FRESH,
    FRONTMATTER_RE,
    MASS_DELETE_FRACTION,
    MASS_DELETE_MIN,
    SOURCE_KIND_FILE,
    SOURCES_INVALID,
    STALE,
)
from memvane.wiki.lifecycle import wiki_source_retire

MAX_CARD_BYTES = wiki_source_retire.MAX_CARD_BYTES

KEEP = "keep"
MISSING = "missing"
UNPROVEN = "unproven"
UNVERIFIABLE = "unverifiable"
REGENERATE_UNVERIFIABLE = "regenerate_unverifiable"
UNDECIDABLE = "undecidable"
BACKFILL = "backfill"
LEGACY_MISSING = "legacy_missing"
HELD = "held"
DECIDED = (KEEP, MISSING, BACKFILL, LEGACY_MISSING, UNVERIFIABLE, HELD)
DELETING = (MISSING, LEGACY_MISSING, UNVERIFIABLE)


def has_revisions_header(block: str) -> bool:
    return any(line.startswith("sourceRevisions:") for line in block.split("\n"))


def read_card(page: Path) -> str | None:
    try:
        info = page.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CARD_BYTES:
            return None
        return page.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def known_collections(config: dict) -> frozenset[str]:
    """Collection names this project defines (collections, collectionPaths, roles)."""
    names: set[str] = set()
    listed = config.get("collections")
    if isinstance(listed, list):
        names.update(name for name in listed if isinstance(name, str) and name)
    for key in ("collectionPaths", "collectionRoles"):
        mapping = config.get(key)
        if isinstance(mapping, dict):
            names.update(name for name in mapping if isinstance(name, str) and name)
    return frozenset(names)


def _legacy_file_sources(records: list[dict]) -> list[dict]:
    seen = set()
    files = []
    for record in records:
        if record.get("kind") != SOURCE_KIND_FILE:
            continue
        collection = record.get("collection")
        collection = collection if isinstance(collection, str) else ""
        key = (record["path"], collection)
        if key not in seen:
            seen.add(key)
            files.append({"kind": SOURCE_KIND_FILE, "path": record["path"],
                          "collection": collection})
    return files


def inspect_legacy(info: dict, block: str, root: Path, allow_roots: list[Path],
                   known: frozenset[str], label=None) -> dict | None:
    """Judge a card without `sourceRevisions` by its declared `sources:` files.

    Resolution is the same SSOT as recorded revisions
    (`wiki_card.resolve_existing_source`: project root, then `allowRoots`); the
    declared `collection` is carried verbatim and decides only whether a
    missing path is provably gone (a collection this project defines) or may
    belong to another checkout (undecidable). ``label`` (``source_label.resolver``)
    maps a renamed raw collection's old label, by path, to the current one.
    """
    from memvane.wiki.card import api as wiki_card

    records, parsed = wc.declared_source_records(block)
    if parsed == SOURCES_INVALID:
        info["state"] = UNDECIDABLE
        info["reason"] = "invalid_sources"
        return info
    files = _legacy_file_sources(records)
    if not files:
        if records and all(record.get("kind") == "session" for record in records):
            # Durable session conclusions do not claim a file dependency.
            # Their lifetime cannot be decided by file disappearance.
            return None
        info["state"] = UNPROVEN
        info["reason"] = "unproven_no_source_absence_proof"
        return info
    info["legacy"] = True
    for source in files:
        resolved, reason = wiki_card.resolve_existing_source(source["path"], root, allow_roots)
        if resolved is not None:
            info["present"].append((source, resolved))
        elif reason == "missing" and (
                label(source["collection"], source["path"]) if label is not None
                else source["collection"]) in known:
            info["missing"].append(source)
        else:
            info["state"] = UNDECIDABLE
            info["reason"] = ("source_foreign_collection" if reason == "missing"
                              else "source_" + (reason or "unavailable"))
            return info
    if info["missing"] and info["present"]:
        # 살아 있는 원문만 찍으면 소실된 원문에서 온 내용이 "전부 증명됨"으로 보인다.
        # 공유 카드 핸드오프(`sourceDelete`)는 기록된 revision으로 카드를 찾으므로 여기엔
        # 쓸 수 없다 — 사람이 정리하도록 남긴다.
        info["state"] = UNDECIDABLE
        info["reason"] = "legacy_partial_missing"
    elif info["missing"]:
        info["state"] = LEGACY_MISSING
    else:
        info["state"] = BACKFILL
    return info


def _parse_raw_mapping(item: str) -> dict | None:
    try:
        parsed = json.loads(item)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    loaded, problem = wc.load_flow_mapping(item)
    return loaded if (not problem and isinstance(loaded, dict)) else None


def _raw_revision_section_lines(block: str) -> tuple[list[str], bool]:
    """Child lines under ``sourceRevisions:`` and whether the header itself had trailing junk."""
    lines, in_block, bad_header = [], False, False
    for raw in block.splitlines():
        if not in_block:
            if raw.startswith("sourceRevisions:"):
                tail = raw.split(":", 1)[1].strip()
                bad_header = bool(tail and tail != "[]")
                in_block = True
            continue
        if not raw.strip():
            continue
        if not raw.startswith(" "):
            break
        lines.append(raw.strip())
    return lines, bad_header


def _parse_raw_revisions(block: str) -> tuple[list[dict], bool]:
    """``(candidates, incomplete)`` from a malformed/empty ``sourceRevisions`` section."""
    lines, incomplete = _raw_revision_section_lines(block)
    found: list[dict] = []
    for trimmed in lines:
        parsed = _parse_raw_mapping(trimmed[2:].strip()) if trimmed.startswith("- ") else None
        path = parsed.get("path") if isinstance(parsed, dict) else None
        if not isinstance(path, str) or not path.strip():
            incomplete = True
            continue
        coll = parsed.get("collection") if isinstance(parsed.get("collection"), str) else ""
        found.append({"kind": SOURCE_KIND_FILE, "path": path.strip(), "collection": coll})
    return found, incomplete


def _merge_candidate(merged: dict[str, dict], path: str, collection: str) -> None:
    existing = merged.get(path)
    if existing is None:
        merged[path] = {"kind": SOURCE_KIND_FILE, "path": path, "collection": collection}
    elif not existing["collection"] and collection:
        existing["collection"] = collection


def _merge_candidates(items, spans) -> list[dict]:
    merged: dict[str, dict] = {}
    for item in items:
        coll = item.get("collection") if isinstance(item.get("collection"), str) else ""
        _merge_candidate(merged, item["path"], coll)
    for span in spans:
        _merge_candidate(merged, span["path"], "")
    return list(merged.values())


def _collect_invalid_candidates(block: str) -> tuple[list[dict], str | None]:
    """Collect declared backing sources from ``sources``, raw ``sourceRevisions``, and ``sourceSpans``."""
    records, parsed = wc.declared_source_records(block)
    if parsed == SOURCES_INVALID:
        return [], "invalid_sources"
    if any(record.get("kind") != SOURCE_KIND_FILE for record in records):
        return [], "non_file_source"
    span_state, spans = wc.read_card_spans(block)
    if span_state == "invalid":
        return [], "invalid_source_spans"
    raw_cands, raw_incomplete = _parse_raw_revisions(block)
    if raw_incomplete:
        return [], "incomplete_source_revisions"
    return _merge_candidates((*records, *raw_cands), spans if span_state == "present" else ()), None


def _probe_invalid_candidates(candidates: list[dict], root: Path, allow_roots: list[Path],
                              known: frozenset[str], label, skip_paths) -> tuple[list, list, str | None]:
    """Resolve every declared backing source, failing closed on skipPaths, foreign collections, or temp errors."""
    from memvane.wiki.card import api as wiki_card
    present, missing = [], []
    for cand in candidates:
        if skip_paths and source_text.excluded_source(cand["path"], skip_paths, wiki_source=True):
            return [], [], "source_folder_excluded"
        resolved, reason = wiki_card.resolve_existing_source(cand["path"], root, allow_roots)
        if resolved is not None:
            present.append((cand, resolved))
        elif reason == "missing":
            coll = label(cand["collection"], cand["path"]) if label is not None else cand["collection"]
            if known and coll not in known:
                return [], [], "source_foreign_collection"
            if not known and not cand["collection"]:
                return [], [], "source_foreign_collection"
            missing.append(cand)
        else:
            return [], [], "source_" + (reason or "unavailable")
    return present, missing, None


def _apply_invalid_probe(info: dict, present: list, missing: list) -> dict:
    if present:
        if any(cand.get("collection") for cand, _ in present):
            info["state"] = REGENERATE_UNVERIFIABLE
            info["present"] = present
            info["reason"] = "invalid_source_revisions_regenerate"
        return info
    if missing:
        info["state"] = UNVERIFIABLE
        info["missing"] = missing
        info["reason"] = "unverifiable_invalid_source_revisions"
    return info


def _inspect_invalid_revisions(info: dict, text: str, block: str, root: Path,
                               allow_roots: list[Path], known: frozenset[str], label,
                               *, skip_paths=()) -> dict:
    """Classify a card whose ``sourceRevisions`` block is malformed or empty.

    Only pure machine-owned ``generated`` cards enter regeneration or retirement:
    excluded or mixed-excluded cards are preserved; incomplete observations or
    temporary errors stay ``UNDECIDABLE``; live non-excluded sources regenerate
    first; permanently absent known backing sources become ``UNVERIFIABLE``
    (subject to strict ownership, git lineage, and mass-delete guards). Format
    corruption alone without proven backing source absence never retires.
    """
    info["state"] = UNDECIDABLE
    info["reason"] = "invalid_source_revisions"
    if skip_paths and not wc.card_sources_allowed(text, skip_paths, declared_only=True):
        info["reason"] = "source_folder_excluded"
        return info
    meta, ok = wc.parse_frontmatter(text)
    if not (ok and meta.get("status") == "generated"
            and wc.auto_writable_text(text, automatic_source=True)[0]):
        return info
    candidates, collect_error = _collect_invalid_candidates(block)
    if collect_error is not None or not candidates:
        info["reason"] = collect_error or info["reason"]
        return info
    present, missing, probe_error = _probe_invalid_candidates(
        candidates, root, allow_roots, known, label, skip_paths)
    if probe_error is not None:
        info["reason"] = probe_error
        return info
    return _apply_invalid_probe(info, present, missing)


def _owned_card_block(page: Path, skip_paths) -> tuple[str, str] | None:
    from memvane.wiki.card import api as wiki_card
    text = read_card(page)
    if (text is None or not wiki_card.card_sources_allowed(text, ())
            or (skip_paths and not wiki_card.card_sources_allowed(text, skip_paths, declared_only=True))):
        return None
    if not wc.auto_writable_text(text)[0]:
        return None
    match = FRONTMATTER_RE.match(text)
    return (text, match.group(1)) if match is not None else None


def inspect_card(page: Path, root: Path, allow_roots: list[Path],
                 known: frozenset[str] = frozenset(), label=None,
                 *, skip_paths=()) -> dict | None:
    """Ownership and provenance of one card, without hashing sources.

    Returns None for a card this lifecycle does not own or whose declared sources
    intersect ``skip_paths``. `missing` lists the recorded revisions whose file is
    gone (`wiki_card.resolve_existing_source` is the existence SSOT); `present`
    maps the rest to their resolved path. A card with no `sourceRevisions` block
    goes to `inspect_legacy`.
    """
    from memvane.wiki.card import api as wiki_card

    loaded = _owned_card_block(page, skip_paths)
    if loaded is None:
        return None
    text, block = loaded
    info = {"text": text, "state": KEEP, "revisions": [], "missing": [], "present": []}
    if not has_revisions_header(block):
        return inspect_legacy(info, block, root, allow_roots, known, label)
    revisions = wiki_card.frontmatter_source_revisions(block)
    if not revisions:
        return _inspect_invalid_revisions(info, text, block, root, allow_roots, known, label,
                                          skip_paths=skip_paths)
    info["revisions"] = revisions
    for revision in revisions:
        resolved, reason = wiki_card.resolve_existing_source(revision["path"], root, allow_roots)
        if resolved is not None:
            info["present"].append((revision, resolved))
        elif reason == "missing":
            info["missing"].append(revision)
        else:
            info["state"] = UNDECIDABLE
            info["reason"] = "source_" + (reason or "unavailable")
            return info
    if info["missing"]:
        info["state"] = MISSING
    return info


def changed_sources(info: dict) -> list[tuple[dict, str]] | None:
    """`[(revision, current_sha)]` whose bytes differ; None when unreadable."""
    from memvane.wiki.card import api as wiki_freshness

    changed = []
    for revision, resolved in info["present"]:
        state, _reason = wiki_freshness.compare_revision(resolved, revision)
        if state == FRESH:
            continue
        if state != STALE:
            return None
        snapshot = wiki_freshness.snapshot_file(resolved)
        if snapshot is None:
            return None
        changed.append((revision, snapshot["sha256"]))
    return changed


def backfill_revisions(info: dict) -> list[dict] | None:
    """Closed-schema revisions of a BACKFILL card's current source bytes; None if unreadable."""
    from memvane.wiki.card import api as wiki_freshness

    revisions = []
    for source, resolved in info["present"]:
        snapshot = wiki_freshness.snapshot_file(resolved)
        if snapshot is None:
            return None
        revisions.append({**source, "sha256": snapshot["sha256"], "size": snapshot["size"],
                          "mtimeNs": snapshot["mtimeNs"]})
    return revisions


def legacy_still_missing(info: dict, root: Path, allow_roots: list[Path]) -> bool:
    """Recheck right before retirement: every judged-missing legacy source is still gone."""
    from memvane.wiki.card import api as wiki_card

    return all(wiki_card.resolve_existing_source(source["path"], root, allow_roots)[1] == "missing"
               for source in info["missing"])


def guard_verdict(infos: dict) -> dict:
    """Mass-deletion guard over every decided card; `tripped` means defer the whole run."""
    # Retention can age out a release's image evidence without touching the
    # wiki. Count the potential retirement before this mutable ownership hold.
    counts = {state: 0 for state in (MISSING, LEGACY_MISSING, UNVERIFIABLE, UNPROVEN)}
    decided = 0
    for info in infos.values():
        if info is None:
            continue
        state = info["heldFrom"] if info["state"] == HELD and info.get("reason") == "card_image_unproved" else info["state"]
        if state in DECIDED:
            decided += 1
        if state in counts:
            counts[state] += 1
    verdict = {
        "wouldDelete": counts[MISSING] + counts[LEGACY_MISSING] + counts[UNVERIFIABLE],
        "decidedCards": decided,
        "missingCards": counts[MISSING],
        "legacyMissingCards": counts[LEGACY_MISSING],
        "unverifiableCards": counts[UNVERIFIABLE],
        "noSourceCards": counts[UNPROVEN],
    }
    verdict["tripped"] = guard_tripped(verdict)
    return verdict


def guard_tripped(verdict):
    return (verdict["wouldDelete"] > MASS_DELETE_MIN
            and verdict["wouldDelete"] > MASS_DELETE_FRACTION * verdict["decidedCards"])


def hold_unproved_ownership(infos: dict, wiki_root: Path, image_matches, *,
                            strict_image_matches=None) -> None:
    """Keep possible retirement candidates whose current image lacks writer proof."""
    for rel, info in infos.items():
        if info is None or info["state"] not in (MISSING, LEGACY_MISSING, UNVERIFIABLE):
            continue
        checker = strict_image_matches if (info["state"] == UNVERIFIABLE and strict_image_matches is not None) else image_matches
        if not checker(wiki_root / rel, info["text"]):
            info.update(state=HELD, heldFrom=info["state"], reason="card_image_unproved")


def git_facts(root: Path) -> tuple[dict | None, str | None]:
    """``(facts|None, hold_reason|None)`` of the git checkout holding ``root``."""
    from memvane.wiki.lifecycle import git_branch_safety
    try:
        return git_branch_safety.repo_facts(root), None
    except git_branch_safety.GitUnavailable as exc:
        return None, str(exc)


def hold_invisible_sources(infos: dict, wiki_root: Path, root: Path,
                           facts: dict | None, git_hold: str | None):
    """Turn MISSING/LEGACY_MISSING/UNVERIFIABLE(with missing) cards whose deletion git does not prove into HELD.

    Returns the run's ``LineageJudge`` (None outside git or when git failed).
    Every source of a card must judge ``retire`` for the card to stay deletable.
    """
    from memvane.wiki.lifecycle import git_branch_safety
    pending = {rel: info for rel, info in infos.items()
               if info is not None and (info["state"] in (MISSING, LEGACY_MISSING)
                                        or (info["state"] == UNVERIFIABLE and info.get("missing")))}
    if facts is None and git_hold is None:
        return None
    judge = None
    if git_hold is None and pending:
        try:
            judge = git_branch_safety.LineageJudge(root, facts)
            judge.prefetch({judge.git_path(source["path"])
                            for info in pending.values() for source in info["missing"]})
        except git_branch_safety.GitUnavailable as exc:
            judge, git_hold = None, str(exc)
    for rel, info in pending.items():
        reason = git_hold
        if judge is not None:
            for source in info["missing"]:
                verdict, why = judge.judge(source["path"], wiki_root / rel)
                if verdict != git_branch_safety.RETIRE:
                    reason = source["path"] + ": " + why
                    break
        if reason is not None:
            info["heldFrom"] = info["state"]
            info["state"] = HELD
            info["reason"] = reason
    return judge
