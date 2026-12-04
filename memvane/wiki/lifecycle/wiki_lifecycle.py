#!/usr/bin/env python3
"""Wiki lifecycle: judge every generated card by its recorded sources.

On a selected Laya route, SessionStart, an edit inside the project and a
successful agent Bash record a request (`wiki_lifecycle_request`); the
project's `laya-compile` wake runs this module as a bounded child before the
compile worker, off the hook foreground.
A card is in scope only when the plugin owns its bytes
(`wiki_compile.auto_writable_text`: plugin `createdBy`, managed
auto block, not `superseded`). Human pages and anything outside the project's
wiki root are never read for action. The compiler-owned `sourceRevisions`
frontmatter (path, collection, sha256) is the evidence; a card written before
that format existed is judged by its `sources:` file list instead:

| card state                                              | action |
|---------------------------------------------------------|--------|
| a recorded source file is missing                       | retire (`wiki_source_retire.retire_deleted_source`) |
| a recorded source hash changed                          | enqueue regeneration (compile source queue) |
| every source present with the same hash                 | keep |
| no `sourceRevisions`, every `sources:` file exists      | backfill: record the current bytes (`wiki_source_retire.record_source_revisions`), keep; a schema3-selected install keeps the card unchanged |
| no `sourceRevisions`, every `sources:` file is missing  | retire (`wiki_source_retire.retire_card`) |
| session-only `sources:`                                 | outside file-source lifecycle; keep |
| no `sourceRevisions` and no `sources:` file entry       | retire (`wiki_source_retire.retire_card`) |

Git branch safety (`git_branch_safety`): a missing source is acted on only
when git proves the deletion in HEAD's lineage. The whole run is skipped inside
a linked git worktree and while a rebase, merge, cherry-pick, revert or bisect
is in progress. A missing or legacy-missing card is held (kept and logged as
`HOLD`) when its source is tracked in HEAD or the index, sits on a local branch
tip not merged into HEAD, or is in the card's last commit outside HEAD's
lineage; when the card is untracked and the source was never committed; and
when git cannot answer. It retires when the source is in the card's last HEAD
commit but not in HEAD, when a source deletion is reachable from HEAD (at or
after that commit for a committed card), or when a committed card's source was
never tracked anywhere. A project outside any git checkout keeps the table
above unchanged. Held cards are not counted as deletions by the guard.

A backfilled card is kept on that run (no regeneration); the next run judges
it like any recorded card. A legacy source is "missing" only when its
collection is one this project defines: a name the project does not know may
point at another checkout, so it is undecidable instead. Undecidable cards
(malformed provenance or `sources:`, a source outside the allowed roots, an
unreadable source, a legacy card with some sources present and some missing)
are kept and logged. Retirement archives the old bytes
under `.memvane/compile/retired-wiki/` before unlinking, removes the
index line, and requests one `laya-sync` wake; the selected memvane-db full scan
drops absent wiki files from its next generation. A missing source on a card
that still has live sources is retired only once those survivors are covered;
otherwise the deleted path goes to the compile queue as a `sourceDelete` row,
whose worker refreshes the survivors first.

PostToolUse and raw discovery (`laya_wiki_discovery`) also enqueue the
edited source and `sourceDelete` rows directly; the lifecycle run after an
edit covers the other cards that cite a changed or deleted source.

Bounds: no card-count bound. A run has a wall clock (`types.RUN_SECONDS`): it
judges a rotating window of cards (`compile.sourceScan.maxCardsPerScan`, cursor
in the sync state dir) and then the rest for the guard, and always judges and
handles the first window card. Retirements (`MAX_RETIRE_PER_RUN`), backfills
(`MAX_BACKFILL_PER_RUN`) and enqueues (the compile per-wake cap) are capped; a
capped or timed-out run stops its cursor at the last finished card and the next
run resumes after it. Age pruning (`wiki_prune`) is disabled in the product.
Mass-deletion guard: missing recorded and legacy file sources count. Cards
without file provenance are excluded from both the numerator and denominator;
their retirement still uses the per-run cap. When more
than `MASS_DELETE_FRACTION` of the decided cards (and more than
`MASS_DELETE_MIN`) would be deleted in one run, nothing is retired, backfilled
or enqueued and the run is logged as deferred (unmounted disk, branch switch,
moved checkout, a corpus older than its provenance format).

`--dry-run` classifies every card (not the window) and prints the counts and
the guard verdict as JSON. It writes nothing: no card, state, log, lock or
queue, and it does not consult the selected route.

The run is idempotent: a retired card is gone on the next run, the archive
reuses same-content bytes, live-queue keys collapse a repeated enqueue, and a
refresh already enqueued for the same source hash is not enqueued again until
`REFRESH_RETRY_SECONDS` pass. Regeneration follows the legacy `session_start_source`
trigger consent; minimal settings (`settingsModel: "minimal"`) need none. Only the selected memvane-db route acts; the legacy
QMD route only measures `ineligible`.

After the lifecycle run, the same child runs the retroactive dedup scan
(`wiki_dedup_scan.run`), which queues near-duplicate card pairs for the
wiki-dedup resolver from the selected route's stored vectors.

Fail-open: always exit 0, no stdout without `--json`, exceptions go to the log.
"""
from __future__ import annotations
from memvane.wiki.card.types import MASS_DELETE_FRACTION, MASS_DELETE_MIN

import argparse
import math
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from memvane.settings import api as qmd_config
from memvane.kernel import memvane_paths
from memvane.wiki.workspace import api as scan_state
from memvane.settings import api as source_text
from memvane.wiki.card import api as wc
from memvane.wiki.card.types import FRONTMATTER_RE, SOURCE_KIND_FILE, SOURCES_INVALID, FRESH, STALE
from memvane.wiki.lifecycle import types as lifecycle_types
from memvane.wiki.lifecycle import census_progress, wiki_source_retire

DEFAULT_MAX_CARDS = 300
# 카드 하나의 읽기 상한. 퇴역 helper와 같은 값이어야 한다 — 다르면 그 사이 카드가 매번 `blocked`가 된다.
MAX_CARD_BYTES = wiki_source_retire.MAX_CARD_BYTES
MAX_RETIRE_PER_RUN = 25
# 레거시 카드 백필은 카드당 원문 해시 + 카드 원자 쓰기 1회다. 창(maxCardsPerScan)보다
# 작게 잡아 한 SessionStart worker의 쓰기 폭을 묶고, 커서가 다음 회차로 넘긴다.
MAX_BACKFILL_PER_RUN = 200
REFRESH_RETRY_SECONDS = 7 * 86400
MAX_REFRESH_STATE = 4096
STATE_VERSION = 1

KEEP = "keep"
MISSING = "missing"
UNPROVEN = "unproven"
UNVERIFIABLE = "unverifiable"
REGENERATE_UNVERIFIABLE = "regenerate_unverifiable"
UNDECIDABLE = "undecidable"
BACKFILL = "backfill"
LEGACY_MISSING = "legacy_missing"
# 원문이 다른 브랜치·워크트리에만 보이거나 git이 삭제를 증명하지 못한 카드. 지우지 않는다.
HELD = "held"
# 가드 분모(판정이 끝난 카드)와 분자(이번 run이 지울 카드).
DECIDED = (KEEP, MISSING, BACKFILL, LEGACY_MISSING, UNVERIFIABLE, HELD)
DELETING = (MISSING, LEGACY_MISSING, UNVERIFIABLE)


def log_path() -> Path:
    return memvane_paths.auto_context_path(
        "logs/wiki-lifecycle.log", os.environ.get("QMD_WIKI_LIFECYCLE_LOG"))


def log(message: str) -> None:
    try:
        path = log_path()
        memvane_paths.ensure_auto_context_dir(path.parent)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{datetime.now(timezone.utc).isoformat()}] {message}\n")
    except OSError:
        pass


def state_path(project_key: str) -> Path:
    return scan_state.state_dir() / f"{project_key}-wiki-lifecycle.json"


def max_cards(scan_cfg: dict) -> int:
    env = os.environ.get("QMD_SOURCE_SCAN_MAX")
    if env:
        try:
            value = int(env)
            if value > 0:
                return value
        except ValueError:
            pass
    # 상한 클램프는 `config.compile_config`(MAX_SOURCE_SCAN_CARDS) 한 곳이다.
    try:
        value = int(scan_cfg.get("maxCardsPerScan", DEFAULT_MAX_CARDS) or DEFAULT_MAX_CARDS)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CARDS
    return value if value > 0 else DEFAULT_MAX_CARDS


def card_paths(wiki_root: Path) -> list[Path]:
    """Regular `.md` cards under `wiki_root`; never follows symlinks or dot paths."""
    found = []
    for directory, dirnames, filenames in os.walk(wiki_root, followlinks=False):
        base = Path(directory)
        dirnames[:] = sorted(name for name in dirnames
                             if not name.startswith(".") and not (base / name).is_symlink())
        for name in filenames:
            if (not name.endswith(".md") or name.startswith(".")
                    or source_text.is_wiki_meta_page(base / name, wiki_root)):
                continue
            path = base / name
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                found.append(path)
    return sorted(found)


def rotate(rels: list[str], cursor: str, limit: int) -> list[str]:
    """`limit` entries after `cursor`, wrapping, so successive runs cover all cards.

    A window as large as the wiki still starts after `cursor`: a run stopped by
    its deadline or a cap resumes at the next card instead of the first one.
    """
    start = next((index for index, rel in enumerate(rels) if rel > cursor), 0) if cursor else 0
    return (rels[start:] + rels[:start])[:limit]


def judge_cards(rels: list[str], window: list[str], deadline: float, inspect) -> tuple[dict, list[str]]:
    """`({rel: inspect(rel)}, window)`: the window first, then the rest for the guard, until
    `deadline` (the first card always, so the cursor moves); a cut narrows the window."""
    infos = {}
    in_window = set(window)
    for rel in window + [rel for rel in rels if rel not in in_window]:
        if infos and time.monotonic() >= deadline:
            break
        infos[rel] = inspect(rel)
    if len(infos) < len(rels):
        window = [rel for rel in window if rel in infos]
        log(f"DEFER: census deadline after judging {len(infos)}/{len(rels)} cards")
    return infos, window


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
    if skip_paths and wc.card_has_excluded_source(text, skip_paths):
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
            or (skip_paths and wiki_card.card_has_excluded_source(text, skip_paths))):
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


def _add_change(changed_files: dict, root: Path, revision: dict, sha: str, kind: str) -> None:
    entry = changed_files.setdefault(revision["collection"], {
        "root": str(root), "created": [], "updated": [], "deleted": [], "revisions": {}})
    if revision["path"] not in entry[kind]:
        entry[kind].append(revision["path"])
    entry["revisions"][revision["path"]] = sha


def _recently_refreshed(refreshed: dict, path: str, sha: str, now: float) -> bool:
    row = refreshed.get(path)
    return (isinstance(row, dict) and row.get("sha256") == sha
            and isinstance(row.get("ts"), (int, float)) and now - row["ts"] < REFRESH_RETRY_SECONDS)


def regeneration_config(config: dict) -> dict:
    """Config the regeneration enqueue is gated by.

    Minimal settings make wiki generation plugin-owned (always on), so the
    lifecycle refresh needs no separate `session_start_source` grant there.
    Legacy settings keep their explicit trigger consent.
    """
    if not qmd_config.is_minimal_config(config):
        return config
    from memvane.wiki.intake import api as wiki_source_intent
    compile_cfg = dict(config.get("compile") or {})
    triggers = list(compile_cfg.get("triggers") or [])
    for trigger in wiki_source_intent.SESSION_START_ACCEPTED_TRIGGERS:
        if trigger not in triggers:
            triggers.append(trigger)
    compile_cfg["triggers"] = triggers
    return {**config, "compile": compile_cfg}


def _enqueue_present_sources(info, root, changed_files, pending_refresh, owners, refreshed, now, rel) -> bool:
    """Enqueue live declared sources of a legacy/unverifiable generated card for fresh compilation."""
    revisions = backfill_revisions(info)
    if not revisions:
        return False
    queued = False
    for revision in revisions:
        if not revision.get("collection"):
            continue
        if not _recently_refreshed(refreshed, revision["path"], revision["sha256"], now):
            _add_change(changed_files, root, revision, revision["sha256"], "updated")
            pending_refresh[revision["path"]] = revision["sha256"]
            owners.setdefault(revision["path"], rel)
            queued = True
    return queued


def _missing_source_verifier(root, allow_roots, info, card, lineage, facts):
    """Under-lock recheck of missing sources and git lineage before/after archival & detach."""
    from memvane.wiki.lifecycle import git_branch_safety
    missing = list(info.get("missing") or ())

    def check(_stage: str) -> str | None:
        if not missing:
            return "blocked"
        for source in missing:
            resolved, reason = wc.resolve_existing_source(source["path"], root, allow_roots)
            if resolved is not None:
                return "source_reappeared"
            if reason != "missing":
                return "blocked"
        if lineage is not None:
            if not lineage.recheck_retire_paths([item["path"] for item in missing], card):
                return "held_branch"
        elif facts is not None:
            live_facts, live_hold = git_facts(root)
            if live_hold is not None or (
                    live_facts is not None and (live_facts["linked"]
                                                or git_branch_safety.operation_in_progress(live_facts) is not None)):
                return "held_branch"
        return None

    return check


def _apply_legacy_missing(root, wiki_root, selected, card, info, target, allow_roots,
                          lineage, facts, result) -> bool:
    if not legacy_still_missing(info, root, allow_roots):
        result["undecidable"] += 1
        log(f"KEEP legacy source reappeared {target}")
        return True
    verifier = _missing_source_verifier(root, allow_roots, info, card, lineage, facts)
    try:
        outcome = wiki_source_retire.retire_card(
            root, wiki_root, selected, card, info["text"],
            "lifecycle:legacy_source_missing", verify_before_detach=verifier)
    except ValueError as exc:
        log(f"DEFER legacy_source_missing {target} (route_changed: {exc})")
        result["deferred"] += 1
        return False
    log(f"RETIRE legacy_source_missing {target} "
        f"({', '.join(source['path'] for source in info['missing'])}): {outcome}")
    if outcome in ("held_branch", "held_ownership"):
        result["held"] += 1
        return not (outcome == "held_branch" and lineage is not None and not lineage.still_valid())
    if outcome not in ("retired", "retired_unconfirmed"):
        result["undecidable"] += 1
    return True


def _retire_unverifiable(root, wiki_root, selected, card, info, target, allow_roots,
                         lineage, facts, result) -> bool:
    if not info.get("missing") or not legacy_still_missing(info, root, allow_roots):
        result["undecidable"] += 1
        log(f"KEEP unverifiable source reappeared {target}")
        return True
    verifier = _missing_source_verifier(root, allow_roots, info, card, lineage, facts)
    try:
        outcome = wiki_source_retire.retire_card(
            root, wiki_root, selected, card, info["text"],
            "lifecycle:unverifiable_card", strict_ownership=True, verify_before_detach=verifier)
    except ValueError as exc:
        log(f"DEFER unverifiable_card {target} (route_changed: {exc})")
        result["deferred"] += 1
        return False
    log(f"RETIRE unverifiable_card {target} ({info.get('reason')}): {outcome}")
    if outcome in ("held_branch", "held_ownership"):
        result["held"] += 1
        return not (outcome == "held_branch" and lineage is not None and not lineage.still_valid())
    if outcome not in ("retired", "retired_unconfirmed"):
        result["undecidable"] += 1
    return True


def _is_generated_card(text: str) -> bool:
    meta, ok = wc.parse_frontmatter(text)
    return ok and meta.get("status") == "generated"


def _apply_backfill(root, wiki_root, selected, card, info, target, rel,
                    changed_files, pending_refresh, owners, refreshed, now, result) -> None:
    revisions = backfill_revisions(info)
    if revisions is None:
        result["undecidable"] += 1
        log(f"KEEP undecidable {target}: source_unreadable")
        return
    outcome = wiki_source_retire.record_source_revisions(
        root, wiki_root, selected, card, info["text"], revisions)
    log(f"BACKFILL source_revisions {target}: {outcome}")
    if outcome == "recorded":
        result["backfilled"] += 1
    elif outcome == "schema3_selected":
        if _is_generated_card(info["text"]):
            _enqueue_present_sources(info, root, changed_files, pending_refresh, owners, refreshed, now, rel)
        result["kept"] += 1
    elif outcome != "gone":
        result["undecidable"] += 1


def _apply_window(root, wiki_root, selected, config, window, infos, lineage, allow_roots,
                  *, deadline, refreshed, now, last, result, guard_complete=True, facts=None):
    """Apply the judged window; return cursor, enqueues, stop reason, and finished card count."""
    retire_budget = MAX_RETIRE_PER_RUN
    backfill_budget = MAX_BACKFILL_PER_RUN
    changed_files: dict = {}
    pending_refresh: dict[str, str] = {}
    owners: dict[str, str] = {}
    stop_reason: str | None = None
    finished = 0
    for rel in window:
        info = infos.get(rel)
        card = wiki_root / rel
        target = card.relative_to(root).as_posix()
        # A retirement earlier in this run may already have removed this card.
        if info is None or not os.path.lexists(card):
            last = rel
            finished += 1
            continue
        if result["examined"] and time.monotonic() >= deadline:
            log(f"DEFER: run deadline reached at {target}; next run resumes here")
            stop_reason = "run_deadline"
            break
        result["examined"] += 1
        kind = info["state"]
        if not guard_complete and kind in DELETING:
            result["deferred"] += 1
            stop_reason = stop_reason or "census_incomplete"
            continue
        if kind in DELETING and retire_budget <= 0:
            log(f"DEFER: retire cap {MAX_RETIRE_PER_RUN} reached at {target}; next run resumes here")
            stop_reason = "retire_cap"
            break
        if kind in (MISSING, LEGACY_MISSING, UNVERIFIABLE) and info.get("missing") and lineage is not None and not lineage.still_valid():
            log(f"DEFER: git HEAD moved or a history operation started at {target}; "
                f"next run resumes here")
            stop_reason = "git_state_changed"
            break
        if kind == BACKFILL and backfill_budget <= 0:
            log(f"DEFER: backfill cap {MAX_BACKFILL_PER_RUN} reached at {target}; "
                f"next run resumes here")
            stop_reason = "backfill_cap"
            break
        if kind == HELD:
            result["held"] += 1
            log(f"HOLD source_not_deleted_in_lineage {target} ({info.get('reason')})")
        elif kind == BACKFILL:
            backfill_budget -= 1
            _apply_backfill(root, wiki_root, selected, card, info, target, rel,
                            changed_files, pending_refresh, owners, refreshed, now, result)
        elif kind == REGENERATE_UNVERIFIABLE:
            if not _enqueue_present_sources(info, root, changed_files, pending_refresh, owners, refreshed, now, rel):
                result["kept"] += 1
        elif kind == UNVERIFIABLE:
            retire_budget -= 1
            if not _retire_unverifiable(root, wiki_root, selected, card, info, target, allow_roots,
                                        lineage, facts, result):
                stop_reason = "route_changed"
                break
        elif kind == LEGACY_MISSING:
            retire_budget -= 1
            if not _apply_legacy_missing(root, wiki_root, selected, card, info, target, allow_roots,
                                         lineage, facts, result):
                stop_reason = "route_changed"
                break
        elif kind == UNPROVEN:
            # UNPROVEN has no declared file source, so neither source absence nor machine
            # retirement eligibility can be proved; preserve the active card.
            result["undecidable"] += 1
            log(f"KEEP unproven {target}: {info.get('reason') or 'unproven_no_source_absence_proof'}")
        elif kind == MISSING:
            retire_budget -= 1
            for revision in info["missing"]:
                outcome = wiki_source_retire.retire_deleted_source(
                    root, config, selected, revision["collection"], revision["path"],
                    revision["sha256"], lineage=lineage, deadline=deadline)["state"]
                log(f"RETIRE source_missing {target} ({revision['path']}): {outcome}")
                if outcome == 'retire_scan_deadline':
                    result['deferred'] += 1
                    return last, changed_files, pending_refresh, owners, 'retire_scan_deadline', finished
                if outcome == "shared_pending":
                    # Live sources remain on this card. The compile worker refreshes
                    # them first for a `sourceDelete` row, then retires the card.
                    key = "delete:" + revision["path"]
                    if not _recently_refreshed(refreshed, key, revision["sha256"], now):
                        _add_change(changed_files, root, revision, revision["sha256"], "deleted")
                        pending_refresh[key] = revision["sha256"]
                        owners.setdefault(key, rel)
                elif outcome in ("held_branch", "held_ownership"):
                    result["held"] += 1
                elif outcome != "retired":
                    result["undecidable"] += 1
        elif kind == UNDECIDABLE:
            result["undecidable"] += 1
            log(f"KEEP undecidable {target}: {info.get('reason')}")
        else:
            changed = changed_sources(info)
            if changed is None:
                result["undecidable"] += 1
                log(f"KEEP undecidable {target}: source_unreadable")
            elif not changed:
                # The refresh state stays: another card citing the same source may
                # still be stale, and dropping the entry would re-enqueue it every run.
                result["kept"] += 1
            else:
                for revision, sha in changed:
                    if not _recently_refreshed(refreshed, revision["path"], sha, now):
                        _add_change(changed_files, root, revision, sha, "updated")
                        pending_refresh[revision["path"]] = sha
                        owners.setdefault(revision["path"], rel)
        last = rel
        finished += 1

    return last, changed_files, pending_refresh, owners, stop_reason, finished


def _enqueue_refreshes(root, config, changed_files, pending_refresh, owners, refreshed, now, window,
                       cursor, last, result):
    """Enqueue the window's stale-source rows; return ``(cursor_to_save, held_by_cap)``."""
    from memvane.wiki.intake import api as wiki_compile_enqueue
    outcome = wiki_compile_enqueue.enqueue_changed_sources(
        str(root), regeneration_config(config), changed_files, session_start=True)
    reason = outcome.get("reason")
    deferred = {tuple(item)[1] for item in outcome.get("deferredFiles", [])}
    log(f"ENQUEUE {reason}: queued={outcome.get('queued', 0)} deferred={len(deferred)} "
        f"paths={sorted(pending_refresh)}")
    result["enqueued"] = int(outcome.get("queued") or 0)
    result["deferred"] += len(deferred)
    # `wakePending`: the queue already holds this exact revision (an edit hook or sync got there
    # first). It starts the cooldown too; otherwise a card the worker leaves stale is paid for again each run.
    if reason in ("queued", "capped") or outcome.get("wakePending"):
        for key, sha in pending_refresh.items():
            if key.removeprefix("delete:") not in deferred:
                refreshed[key] = {"sha256": sha, "ts": now}
    # A cap-deferred card stops the cursor just before it, so the next run retries it. A run that
    # queued nothing (cap 0, a queue full of live rows) advances: it must not stall retirement.
    held = [window.index(rel) for key, rel in owners.items()
            if key.removeprefix("delete:") in deferred and rel in window]
    if not held or not result["enqueued"]:
        return last, False
    return (window[min(held) - 1] if min(held) else cursor), True


def _cycle_progress(state, census, rels, complete, stop_reason, enqueue_held, finished):
    """Compute ``(incomplete, reason, remaining_estimate, next_cycle)`` for durable continuation."""
    prev_cycle = state.get("cycle") if isinstance(state.get("cycle"), dict) else {}
    visited = prev_cycle.get("visited", 0) if prev_cycle.get("token") == census["token"] else 0
    if type(visited) is not int or visited < 0:
        visited = 0
    if not complete:
        return True, "census_incomplete", max(1, len(rels) - census["seen"]), {
            "token": census["token"], "visited": visited}
    visited = min(len(rels), visited + finished)
    if stop_reason is not None:
        return True, stop_reason, max(1, len(rels) - visited), {
            "token": census["token"], "visited": visited}
    if enqueue_held:
        return True, "enqueue_cap", max(1, len(rels) - visited), {
            "token": census["token"], "visited": visited}
    if visited < len(rels):
        return True, "window_remaining", len(rels) - visited, {
            "token": census["token"], "visited": visited}
    return False, None, 0, {}


def _load_run_state(state_file: Path) -> tuple[dict, str, dict]:
    state = scan_state.read_state(state_file)
    cursor = state.get("cursor") if isinstance(state.get("cursor"), str) else ""
    raw = state.get("refreshed") if isinstance(state.get("refreshed"), dict) else {}
    refreshed = {key: value for key, value in raw.items()
                 if isinstance(value, dict) and isinstance(value.get("sha256"), str)
                 and type(value.get("ts")) in (int, float) and 0 <= value["ts"] < math.inf}
    return state, cursor, refreshed


def _census_advanced(state: dict, census: dict) -> bool:
    prev = state.get("guardCensus") if isinstance(state.get("guardCensus"), dict) else {}
    prev_seen = prev.get("seen", 0) if type(prev.get("seen")) is int else 0
    return (census["seen"] > prev_seen) if prev.get("token") == census["token"] else (census["seen"] > 0)


def _finalize_run_state(root, wiki_root, selected, config, state_file, state, pages, rels,
                        cursor, last, refreshed, census, complete, stop_reason, enqueue_held,
                        finished, census_advanced, recovered_retire, result):
    from memvane.wiki.workspace import api as wiki_selected_laya
    result["retired"] = sum(1 for page in pages if not os.path.lexists(page))
    if result["retired"] or recovered_retire:
        # retire_deleted_source wakes laya-sync itself; retire_card does not. One
        # coalesced wake covers both, and the full scan drops absent wiki files.
        try:
            wiki_selected_laya.request_sync(root, selected)
        except ValueError as exc:
            log(f"WAKE laya-sync failed: {exc}")
    incomplete, incomplete_reason, remaining_estimate, next_cycle = _cycle_progress(
        state, census, rels, complete, stop_reason, enqueue_held, finished)
    progressed = bool(census_advanced or result["retired"] or result["backfilled"]
                      or result["enqueued"] or recovered_retire or (finished > 0 and last != cursor))
    result.update(incomplete=incomplete, incompleteReason=incomplete_reason,
                  progressed=progressed, remainingEstimate=remaining_estimate)
    result["unreviewedGenerated"] = _count_unreviewed_generated(root, config, selected_route=selected)
    if len(refreshed) > MAX_REFRESH_STATE:
        keep = sorted(refreshed.items(), key=lambda item: -float(item[1].get("ts") or 0))
        refreshed = dict(keep[:MAX_REFRESH_STATE])
    _write_progress(state_file, root, last, refreshed, census,
                    incomplete=incomplete, incomplete_reason=incomplete_reason, cycle=next_cycle)
    log(f"cards={result['cards']} examined={result['examined']} retired={result['retired']} "
        f"enqueued={result['enqueued']} deferred={result['deferred']} kept={result['kept']} "
        f"backfilled={result['backfilled']} undecidable={result['undecidable']} held={result['held']} "
        f"ineligible={result['ineligible']} pruned={result['pruned']} judged={result['judged']} "
        f"cursor={last}")
    return result


def run(cwd: str, *, now=None) -> dict:
    # `ineligibleMeasured` separates a measured 0 from "not counted": update.sh
    # clears the wiki-ineligible notice state only on a measured run.
    deadline = time.monotonic() + lifecycle_types.RUN_SECONDS
    result = {"cards": 0, "examined": 0, "retired": 0, "enqueued": 0, "deferred": 0,
              "kept": 0, "backfilled": 0, "undecidable": 0, "held": 0, "ineligible": 0,
              "ineligibleMeasured": False, "pruned": 0, "judged": 0, "route": None, "guard": None}
    found = qmd_config.find_project_config(cwd)
    root = Path(found["projectRoot"]).resolve()
    config = found["config"]
    if config.get("indexing") is not True:
        log("SKIP: indexing is not enabled")
        return result
    compile_cfg = config.get("compile") if isinstance(config.get("compile"), dict) else {}
    scan_cfg = compile_cfg.get("sourceScan") if isinstance(compile_cfg.get("sourceScan"), dict) else {}
    wiki_root = wc.wiki_root_of(root, config)
    if wiki_root is None or wiki_root.is_symlink():
        log("ABORT: unsafe wikiPath")
        return result
    if not wiki_root.is_dir():
        result["ineligibleMeasured"] = True
        return result

    pages = card_paths(wiki_root)
    result["cards"] = len(pages)
    result["ineligible"] = census_progress.count_recall_ineligible(pages)
    result["ineligibleMeasured"] = True

    if not scan_cfg.get("enabled", True):
        log("SKIP: compile.sourceScan.enabled is false")
        return result
    facts, git_hold = git_facts(root)
    if facts is not None:
        from memvane.wiki.lifecycle import git_branch_safety
        if facts["linked"]:
            log("SKIP: linked git worktree; the wiki lifecycle runs only from the main checkout")
            result["route"] = "worktree"
            return result
        operation = git_branch_safety.operation_in_progress(facts)
        if operation is not None:
            log(f"SKIP: git {operation} in progress; nothing retired, backfilled or enqueued")
            result["gitOperation"] = operation
            return result

    from memvane.wiki.workspace import api as wiki_selected_laya
    try:
        selected = wiki_selected_laya.selected(root)
    except ValueError as exc:
        log(f"DEFER: selected route unavailable ({exc})")
        result["route"] = "unavailable"
        return result
    if selected is None:
        result["route"] = "legacy"
        log("SKIP: legacy QMD route (lifecycle acts on the selected memvane-db route only)")
        return result
    result["route"] = "selected"

    from memvane.wiki.lifecycle import prune_unlink, wiki_prune
    recovered_retire = prune_unlink.recover_retirements(root, wiki_root, selected, log)
    if recovered_retire:
        pages = card_paths(wiki_root)
    pages, pruned = wiki_prune.run_step(root, wiki_root, selected, pages, deadline=deadline, log=log,
                                        max_bytes=MAX_CARD_BYTES, recount=lambda: card_paths(wiki_root), now=now,
                                        compile_cfg=compile_cfg)
    result["cards"] = len(pages)
    if pruned is not None:
        result.update(prune=pruned, pruned=pruned["deleted"])

    allow_roots = wc.allow_roots_of(config)
    known = known_collections(config)
    skip_paths = tuple(qmd_config.generation_skip_paths(config, selected) or ())
    rels = [page.relative_to(wiki_root).as_posix() for page in pages]
    label = source_text.resolver(root, config)
    project_key = scan_state.project_key(str(root), found.get("configPath"))
    state_file = state_path(project_key)
    state, cursor, refreshed = _load_run_state(state_file)
    window = rotate(rels, cursor, max_cards(scan_cfg))
    infos, window, lineage, census = _run_census(
        root, wiki_root, rels, window, state, allow_roots, known, label, deadline, facts, git_hold,
        skip_paths=skip_paths)
    complete = census["seen"] == len(rels)
    census_advanced = _census_advanced(state, census)
    result.update(judged=len(infos), census={"seen": census["seen"], "complete": complete})
    verdict = census["totals"]
    if complete and verdict["tripped"]:
        result["guard"] = {key: value for key, value in verdict.items() if key != "tripped"}
        result["deferred"] = verdict["wouldDelete"]
        result.update(incomplete=False, incompleteReason=None, progressed=False, remainingEstimate=0)
        log(f"DEFER: mass-deletion guard: {verdict['wouldDelete']}/{verdict['decidedCards']} "
            f"decided cards would be deleted (missing={verdict['missingCards']} "
            f"legacyMissing={verdict['legacyMissingCards']} noSource={verdict['noSourceCards']}); "
            f"nothing retired, backfilled or enqueued")
        _write_progress(state_file, root, cursor, refreshed, census, incomplete=False)
        return result

    now = time.time()
    last, changed_files, pending_refresh, owners, stop_reason, finished = _apply_window(
        root, wiki_root, selected, config, window, infos, lineage, allow_roots,
        deadline=deadline, refreshed=refreshed, now=now, last=cursor, result=result,
        guard_complete=complete, facts=facts)

    enqueue_held = False
    if changed_files:
        last, enqueue_held = _enqueue_refreshes(
            root, config, changed_files, pending_refresh, owners,
            refreshed, now, window, cursor, last, result)

    return _finalize_run_state(
        root, wiki_root, selected, config, state_file, state, pages, rels, cursor, last,
        refreshed, census, complete, stop_reason, enqueue_held, finished, census_advanced,
        recovered_retire, result)


_OPEN_VERIFY_STATES = frozenset(("queued", "claimed", "deferred"))


def _needs_auto_verify_or_publish(item: dict, outcome: dict | None) -> bool:
    """True when a fresh generated card needs initial review or zero-cost publish resume."""
    if outcome is None:
        return bool(item.get("engine"))
    return (
        outcome.get("verdict") == "pass"
        and outcome.get("result") == "publish_held"
        and outcome.get("jobState") not in _OPEN_VERIFY_STATES
    )


def _count_unreviewed_generated(root: Path, config: dict, *, selected_route=None) -> int:
    """Count machine-owned fresh ``generated`` cards needing review or held-pass publish resume."""
    try:
        from memvane.wiki.verify import api as verify, review_queue
        compile_cfg = config.get("compile") if isinstance(config.get("compile"), dict) else {}
        vcfg = compile_cfg.get("verify") if isinstance(compile_cfg.get("verify"), dict) else {}
        if not vcfg.get("enabled", True):
            return 0
        payloads, _ = review_queue.reload_payloads(root, config, selected_route=selected_route)
        if not payloads:
            return 0
        index = verify.verify_outcome_index(root)
        return sum(
            1 for item in payloads
            if _needs_auto_verify_or_publish(
                item,
                verify.match_verify_outcome(
                    index, item["targetPath"], item["expectedTargetHash"], item["sourceRevisions"],
                    source_hash=item.get("sourceHash"),
                ),
            )
        )
    except Exception:  # noqa: BLE001 - fail-open hint for selected_execution
        return 0


def _run_census(root, wiki_root, rels, window, state, allow_roots, known, label, deadline, facts, git_hold,
                *, skip_paths=()):
    from memvane.wiki.pipeline import api as pipeline

    def qualify(infos):
        lineage = hold_invisible_sources(infos, wiki_root, root, facts, git_hold)
        hold_unproved_ownership(
            infos, wiki_root,
            lambda card, text: pipeline.card_image_matches(root, card, text, retirement_wiki_root=wiki_root),
            strict_image_matches=lambda card, text: pipeline.card_image_matches(root, card, text),
        )
        return lineage

    return census_progress.lifecycle_census(
        root, wiki_root, rels, window, state.get("guardCensus"), qualify=qualify, facts=facts, git_hold=git_hold,
        deadline=deadline, skip_paths=skip_paths,
        inspect=lambda rel: inspect_card(wiki_root / rel, root, allow_roots, known, label,
                                         skip_paths=skip_paths))


def _write_progress(state_file, root, cursor, refreshed, census, *,
                    incomplete: bool = False, incomplete_reason: str | None = None,
                    cycle: dict | None = None):
    payload = {
        "version": STATE_VERSION, "projectRoot": str(root), "cursor": cursor,
        "refreshed": refreshed, "guardCensus": census,
        "incomplete": bool(incomplete),
    }
    if incomplete and incomplete_reason:
        payload["incompleteReason"] = incomplete_reason
    if cycle:
        payload["cycle"] = cycle
    scan_state.write_state_atomic(state_file, payload)


def dry_run(cwd: str, *, now=None) -> dict:
    from memvane.wiki.lifecycle.wiki_lifecycle_preview import dry_run as preview
    return preview(cwd, now=now)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--dry-run", action="store_true",
                        help="print per-state counts and the guard verdict; write nothing")
    args = parser.parse_args()
    if args.dry_run:
        # 운영자가 직접 부르는 진단 경로다 — 쓰기가 없으므로 sandbox에서도 돌고,
        # fail-open이 아니라 오류를 그대로 보여 준다.
        print(json.dumps(dry_run(args.cwd), ensure_ascii=False, indent=2))
        return 0
    if os.environ.get("QMD_SANDBOX"):
        return 0
    try:
        result = run(args.cwd)
    except Exception as exc:  # fail-open: never break the update worker
        log(f"EXCEPTION: {exc!r}")
        result = None
    # The retroactive dedup scan shares this child's time limit and trigger.
    # It logs to its own file and never changes this exit code or output.
    try:
        from memvane.wiki.dedup import api as wiki_dedup_scan
        if result is not None and not result.get('gitOperation') and result.get('route') != 'worktree':
            scan = wiki_dedup_scan.run(args.cwd)
            if scan.get('indexProgress') is not None or (scan.get('pending') and scan.get('compared')):
                result['dedupScanPending'] = True
    except Exception as exc:
        try:
            from memvane.wiki.dedup import api as wiki_dedup_scan
            wiki_dedup_scan.log(f"EXCEPTION: {exc!r}")
        except Exception:
            pass
    if args.json and result is not None:
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
