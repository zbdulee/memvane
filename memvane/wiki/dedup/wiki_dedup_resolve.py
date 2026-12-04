#!/usr/bin/env python3
"""Resolve one entry in the retroactive wiki dedup queue.

Reads the queued ``dedup_pairs`` ledger rows in resolver order (oldest
first), applies one action to the row at --index, and marks that row done
when the action applied. Never touches rows other than the one resolved
this run.

Automatic resolution folds the duplicate body into the keeper first. The
internal CLI expects that its caller has folded the unique content. Before
removing a duplicate, both paths move its canonicalKey, title and aliases into
the keeper's aliases and its sources into the keeper's sources, so a later
compile of the deleted card's source resolves to the keeper. When that move
fails or a moved label already names a third card, nothing is deleted.
"""
from __future__ import annotations
import argparse
import json
import os
import sqlite3
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from memvane.wiki.workspace import api as cp
from memvane.settings import api as project_dir, types as project_types
from memvane.settings import api as qmd_config
from memvane.wiki.workspace import api as workspace_files
from memvane.kernel.atomic_rename import rename_noreplace
from memvane.kernel.paths import safe_managed_dir
from contextlib import nullcontext
import hashlib
from memvane.wiki.card import api as cards
from memvane.settings import api as source_text
from memvane.wiki.card.api import parse_frontmatter
from memvane.wiki.card import types as card_types
from memvane.wiki.card.types import FRONTMATTER_RE
from memvane.wiki.dedup import wiki_dedup_scan as dedup_scan
from memvane.wiki.workspace import api as wiki_selected_laya

ACTIONS = {"merge", "skip"}
PERMANENT_MERGE_REFUSALS = (
    "alias_conflict",
    "sources_unreadable",
    "keeper_frontmatter_invalid",
    "loser_frontmatter_invalid",
)
REVIEW_CHECKPOINT_VERSION = dedup_scan.REVIEW_CHECKPOINT_VERSION
REVIEW_STAGES = dedup_scan.REVIEW_STAGES
now_iso = dedup_scan.now_iso
route_scope_of = dedup_scan.route_scope_of
machine_owned_in_store = dedup_scan.machine_owned_in_store
pair_evidence = dedup_scan.pair_evidence
suppression_matches = dedup_scan.suppression_matches
save_review_checkpoint = dedup_scan.save_review_checkpoint
_review_state = dedup_scan.review_state
_block_entries = dedup_scan.block_entries


def _skip_row(first: str, second: str, texts: dict[str, str], *,
              evidence=None, route_scope=None, verdict=None, reason=None) -> dict:
    row = {
        "pageA": first,
        "pageB": second,
        "pageAHash": dedup_scan.body_hash(texts[first]),
        "pageBHash": dedup_scan.body_hash(texts[second]),
        "skippedAt": now_iso(),
    }
    extras = (("evidence", evidence), ("routeScope", route_scope), ("verdict", verdict), ("reason", reason))
    for key, value in extras:
        if value is not None and (key != "reason" or value):
            row[key] = value
    return row


def record_skip(root: Path, wiki_root: Path, compile_dir: Path, entry: dict, *,
                reviewed=None, evidence=None, route_scope=None, verdict=None, reason=None) -> bool:
    """Record the skip judgment as a ``dedup`` suppression so the scanner does
    not re-queue this pair while both bodies are unchanged.

    Returns False -- recording NOTHING -- for stale skips: either page
    missing, path-unsafe, or unreadable. A stale skip is not a content
    judgment, and recording one would create a bogus permanent suppression.
    Recording failure never fails the skip itself.

    The hashes are computed HERE, by the CLI, at skip time -- never supplied
    by the resolver agent (an agent-supplied hash would be nondeterministic).

    An unwritable ledger returns False (working-rules 1): without the row the scanner
    re-queues this pair and the judge re-bills it, so the failure is visible
    (`recorded: false` in the CLI's JSON) rather than a traceback.
    """
    page_a = entry.get("pageA")
    page_b = entry.get("pageB")
    if not (isinstance(page_a, str) and isinstance(page_b, str)) or page_a == page_b:
        return False
    texts: dict[str, str] = {}
    for rel in (page_a, page_b):
        if reviewed is not None:
            texts[rel] = reviewed[rel][1]
            continue
        target = (wiki_root / rel).resolve()
        try:
            target.relative_to(wiki_root)
        except ValueError:
            return False
        if not target.is_file():
            return False  # stale skip: no content judgment happened
        try:
            texts[rel] = target.read_text(encoding="utf-8")
        except OSError:
            return False
    from memvane.wiki.pipeline import api as pipeline
    first, second = sorted((page_a, page_b))  # order-independent pair key
    row = _skip_row(first, second, texts, evidence=evidence, route_scope=route_scope,
                    verdict=verdict, reason=reason)
    return pipeline.set_suppression(root, 'dedup', first + '\n' + second,
                                    row['pageAHash'] + ':' + row['pageBHash'], row)


def record_recovery(compile_dir: Path, delete_rel: str, paired_with: str, content: str) -> Path:
    """Keep a non-trimmed, private copy before selected-Laya card deletion."""
    recovery_dir = compile_dir / 'dedup-recovery'
    recovery_dir.mkdir(mode=0o700, exist_ok=True)
    info = recovery_dir.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise ValueError('unsafe_dedup_recovery_dir')
    path = recovery_dir / (uuid.uuid4().hex + '.json')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump({'deletedPath': delete_rel, 'pairedWith': paired_with,
                       'content': content, 'savedAt': now_iso()}, output,
                      ensure_ascii=False, sort_keys=True)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        directory_fd = os.open(recovery_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def keeper_over_budget(root: Path, wiki_root: Path, keeper_rel, *, text=None) -> dict | None:
    """The keeper's budget measurement when its body is over the card budget, else None."""
    from memvane.learning.api import measure_card, selector_tokenizers
    if not isinstance(keeper_rel, str):
        return None
    keeper = (wiki_root / keeper_rel).resolve()
    if text is None:
        try:
            keeper.relative_to(wiki_root)
            text = keeper.read_text(encoding="utf-8")
        except (ValueError, OSError, UnicodeError):
            return None
    tokenizer = None
    try:
        found = qmd_config.find_project_config(str(root))
        tokenizer = selector_tokenizers(found["config"], root)
    except Exception:  # noqa: BLE001 - no tokenizer: measure_card reports unavailable
        tokenizer = None
    measured = measure_card(text, tokenizer)
    # A page the selector does not read at all (no frontmatter) or one no runtime
    # could count is not refused: only a measured overflow keeps the pair apart.
    return measured if measured["reason"] == "over_budget" else None


UNKNOWN_SOURCE = '{kind: unknown}'


def _label_owners(wiki_root: Path, keys: set[str]) -> set[Path]:
    """Cards whose canonicalKey, title or an alias has one of ``keys`` (compile's identity lookup)."""
    owners = set()
    for page in wiki_root.rglob('*.md'):
        if source_text.is_wiki_meta_page(page, wiki_root):
            continue
        try:
            meta, ok = parse_frontmatter(page.read_text(encoding='utf-8'))
        except (OSError, UnicodeError):
            continue
        if ok and any(card_types.identity_keys(value) & keys
                      for value in card_types.identity_values_from_meta(meta)):
            owners.add(page.resolve())
    return owners


def _publish_keeper(root: Path, wiki_root: Path, keeper: Path, raw: bytes, rewritten: str,
                    on_before_publish=None, on_publish_outcome=None) -> str | None:
    from memvane.wiki.pipeline import api as pipeline
    planned_sha = hashlib.sha256(rewritten.encode('utf-8')).hexdigest()
    tx_id = uuid.uuid4().hex
    if on_before_publish is not None and on_before_publish(planned_sha, tx_id) is False:
        # 1번 기준: 게시 준비 체크포인트 저장 실패 시 publish_card 호출 전에 멈춘다.
        return 'checkpoint_write_failed'
    try:
        outcome = pipeline.publish_card(
            root, wiki_root, keeper.relative_to(wiki_root), rewritten,
            expected_target_sha=hashlib.sha256(raw).hexdigest(),
            tx_id=tx_id, lock_context=nullcontext,
        )
    except (OSError, ValueError, sqlite3.Error):
        # 1번 기준: 이름표를 옮기지 못하면 loser를 지우지 않는다(원장 busy 포함).
        return 'label_transfer_failed'
    if on_publish_outcome is not None and on_publish_outcome(outcome, planned_sha) is False:
        # 1번 기준: 게시 완료 체크포인트 저장 실패 시 loser 정리 전에 멈춘다.
        return 'checkpoint_write_failed'
    return None if outcome.state == 'published' else 'label_transfer_failed'


def transfer_labels(root: Path, wiki_root: Path, keeper_rel: str, loser: Path, loser_text: str,
                    *, expected_text=None, folded_body="",
                    on_before_publish=None, on_publish_outcome=None) -> str | None:
    """Move the loser's identity labels and sources into the keeper; None on success.

    Runs under the card locks the caller holds. The keeper is rewritten through
    ``publish_card`` against the bytes read here, so an edit made meanwhile keeps
    the keeper as it is and refuses the merge.
    """
    keeper = (wiki_root / keeper_rel).resolve()
    try:
        keeper.relative_to(wiki_root)
        raw = keeper.read_bytes()
        text = raw.decode('utf-8')
    except (ValueError, OSError, UnicodeError):
        return 'keeper_unreadable'
    if expected_text is not None and text != expected_text:
        return 'card_changed'
    # A page without frontmatter has no labels or sources; one whose frontmatter
    # does not parse cannot be read safely and refuses the merge.
    meta_a, ok_a = parse_frontmatter(text) if FRONTMATTER_RE.match(text) else ({}, True)
    meta_b, ok_b = parse_frontmatter(loser_text) if FRONTMATTER_RE.match(loser_text) else ({}, True)
    if not ok_a:
        return 'keeper_frontmatter_invalid'
    if not ok_b:
        return 'loser_frontmatter_invalid'
    known = set()
    for value in card_types.identity_values_from_meta(meta_a):
        known.add(card_types.normalize_identity(value))
    moved = []
    for value in card_types.identity_values_from_meta(meta_b):
        norm = card_types.normalize_identity(value)
        if norm and norm not in known:
            known.add(norm)
            moved.append(value)
    moved_keys = set()
    for value in moved:
        moved_keys |= card_types.identity_keys(value)
    if moved_keys and _label_owners(wiki_root, moved_keys) - {keeper, loser.resolve()}:
        return 'alias_conflict'
    blocks = {}
    if moved:
        aliases = meta_a.get('aliases')
        current = [a.strip() for a in aliases if isinstance(a, str) and a.strip()] if isinstance(aliases, list) else []
        blocks['aliases'] = [cards.dump(alias) for alias in current + moved]
    sources_a, sources_b = _block_entries(text, 'sources'), _block_entries(loser_text, 'sources')
    if sources_a is None or sources_b is None:
        return 'sources_unreadable'
    added = [entry for entry in sources_b if entry != UNKNOWN_SOURCE and entry not in sources_a]
    if added:
        kept = [entry for entry in sources_a if entry != UNKNOWN_SOURCE]
        blocks['sources'] = kept + added
    if not blocks and not folded_body:
        if on_publish_outcome is not None and on_publish_outcome(None, hashlib.sha256(raw).hexdigest()) is False:
            return 'checkpoint_write_failed'
        return None
    rewritten, render_error = render_keeper(text, keeper, blocks, folded_body, expected_text is not None)
    if rewritten is None or not parse_frontmatter(rewritten)[1]:
        return render_error or 'label_transfer_failed'
    return _publish_keeper(root, wiki_root, keeper, raw, rewritten,
                           on_before_publish=on_before_publish,
                           on_publish_outcome=on_publish_outcome)


def render_keeper(text, keeper, blocks, folded_body, allow_new_frontmatter):
    if not FRONTMATTER_RE.match(text):
        if not allow_new_frontmatter:
            return None, 'keeper_frontmatter_missing'
        text = '---\n' + f'title: {cards.dump(keeper.stem)}\n' + '---\n\n' + text
    rewritten = cards.render_frontmatter_fields(
        text + folded_body + '\n' if folded_body else text,
        {'updated': datetime.now(timezone.utc).date()}, blocks)
    return rewritten, None


def would_lose_verified_card(root, bound, keeper_text, loser_text, folded):
    def verified(text):
        meta, ok = parse_frontmatter(text)
        digest = meta.get('verifiedBodyHash')
        return (ok and meta.get('status') == 'verified'
                and (digest in (None, '') or digest == cards.card_body_hash(text)))

    keep_verified, lose_verified = verified(keeper_text), verified(loser_text)
    if folded and (keep_verified or lose_verified):
        return True
    if not lose_verified:
        return False
    if not keep_verified or not keeper_is_recallable(root, bound, keeper_text):
        return True
    # A text-equivalent keeper must already carry every verified source anchor.
    for key in ('sourceRevisions', 'sourceSpans'):
        current = _block_entries(keeper_text, key)
        previous = _block_entries(loser_text, key)
        if current is None or previous is None or not set(previous).issubset(current):
            return True
    return False


def keeper_is_recallable(root, bound, text):
    try:
        pending = cards.unresolved_pending_refreshes_strict(root)
        if pending is None:
            return False
        decision = bound[0]
        return cards.verified_wiki_row(
            {'body': text}, decision, frozenset(row['sourcePath'] for row in pending),
            source_skip_paths=decision['recallSettings']['skipPaths'], current_source=True)
    except (KeyError, OSError, ValueError, sqlite3.Error):
        return False


def card_snapshot(wiki_root: Path, rel: str) -> tuple[int, str] | None:
    path = wiki_root / rel
    try:
        if not path.is_relative_to(wiki_root) or path.resolve() != path or path.suffix != '.md':
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            stamp = os.fstat(handle.fileno())
            if not stat.S_ISREG(stamp.st_mode) or stamp.st_nlink != 1:
                return None
            data = handle.read(128 * 1024 + 1)
        if len(data) > 128 * 1024:
            return None
        return stamp.st_ino, data.decode('utf-8')
    except (OSError, UnicodeError, ValueError):
        return None


def archive_reviewed_card(target: Path, archive: Path, expected: tuple[int, str]) -> bool:
    # Move the real file, preserving even an edit made between validation and
    # rename. Restore a changed file unless an editor has filled its old path.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(target.parent, flags)
    try:
        backup = os.open(archive.parent, flags)
        try:
            rename_noreplace(parent, target.name, archive.name, target_parent_fd=backup)
            if card_snapshot(archive.parent, archive.name) == expected:
                return True
            try:
                rename_noreplace(backup, archive.name, target.name, target_parent_fd=parent)
            except FileExistsError:
                pass  # Both versions remain available.
            return False
        finally:
            os.close(backup)
    finally:
        os.close(parent)


def pair_missing(wiki_root: Path, entry: dict) -> bool:
    pages = (entry.get('pageA'), entry.get('pageB'))
    if any(not isinstance(page, str) for page in pages):
        return False
    for page in pages:
        target = (wiki_root / page).resolve()
        try:
            target.relative_to(wiki_root)
        except ValueError:
            return False
        if not target.is_file():
            return True
    return False


def resolve_entry(root: Path, wiki_root: Path, compile_dir: Path, entry: dict, action: str,
                  delete_rel: str | None, *, laya_bound=None, reviewed=None,
                  review_meta: dict | None = None) -> dict:
    # Match compiler/verifier/retirement lock order. Queueing a wake performs
    # journal proof checks, so do it only after both card locks are released.
    with cp.card_write_lock(root), workspace_files.mutation_lock(root):
        if laya_bound is not None:
            wiki_selected_laya.recheck(laya_bound)
        result = _resolve_entry_locked(root, wiki_root, compile_dir, entry, action,
                                       delete_rel, laya_bound=laya_bound, reviewed=reviewed,
                                       review_meta=review_meta)
    sync_needed = result.pop('_syncAfterMutation', False)
    if laya_bound is not None and sync_needed:
        wiki_selected_laya.request_sync(root, laya_bound)
    return result


def _skip_entry_locked(root: Path, wiki_root: Path, compile_dir: Path, entry: dict,
                       laya_bound, reviewed, review_meta: dict | None) -> dict:
    if reviewed is None:
        recorded = record_skip(root, wiki_root, compile_dir, entry)
        # A prior merge may have deleted the loser before its wake could be
        # queued. Stale pairs are retried as skips by the resolver agent.
        stale = laya_bound is not None and not recorded and pair_missing(wiki_root, entry)
        return {"action": "skipped", "recorded": recorded, "_syncAfterMutation": stale}
    meta = review_meta or {}
    evidence = pair_evidence(root, wiki_root, reviewed)
    route_scope = route_scope_of(wiki_root, laya_bound)
    checkpoint = meta.get("checkpoint")
    if isinstance(checkpoint, dict) and checkpoint.get("evidence") is not None:
        if checkpoint["evidence"] != evidence or checkpoint.get("routeScope") != route_scope:
            return {"action": "rejected", "reason": "card_changed"}
    pair = (entry["pageA"], entry["pageB"])
    pair_key = meta.get("pairKey") or "\n".join(sorted(pair))
    verdict = meta.get("verdict")
    reason = meta.get("reason")
    cp_saved = True
    if not (isinstance(checkpoint, dict) and checkpoint.get("fromSuppression")):
        state = _review_state("verdict_recorded", verdict, "skip", evidence, route_scope, reason=reason)
        cp_saved = save_review_checkpoint(root, pair_key, meta.get("basePayload"), state)
    existing = dedup_scan.dedup_suppression(root, pair_key)
    if suppression_matches(existing, pair, evidence, route_scope):
        recorded = True
    else:
        recorded = record_skip(root, wiki_root, compile_dir, entry, reviewed=reviewed,
                               evidence=evidence, route_scope=route_scope,
                               verdict=verdict, reason=reason)
    if not recorded and not cp_saved:
        return {"action": "rejected", "reason": "checkpoint_write_failed",
                "recorded": False, "checkpointSaved": False}
    return {"action": "skipped", "recorded": recorded, "checkpointSaved": cp_saved or recorded,
            "_syncAfterMutation": False}


def _kept_separate_locked(root: Path, wiki_root: Path, compile_dir: Path, entry: dict,
                          laya_bound, reviewed, review_meta: dict | None) -> dict:
    meta = review_meta or {}
    evidence = pair_evidence(root, wiki_root, reviewed)
    route_scope = route_scope_of(wiki_root, laya_bound)
    pair_key = meta.get("pairKey") or "\n".join(sorted((entry["pageA"], entry["pageB"])))
    verdict = meta.get("verdict") or "conflict"
    reason = meta.get("reason") or "merge_conflict"
    state = _review_state("kept_separate", verdict, "kept_separate", evidence, route_scope, reason=reason)
    cp_saved = save_review_checkpoint(root, pair_key, meta.get("basePayload"), state)
    recorded = record_skip(root, wiki_root, compile_dir, entry, reviewed=reviewed,
                           evidence=evidence, route_scope=route_scope,
                           verdict=verdict, reason=reason)
    if not recorded and not cp_saved:
        return {"action": "rejected", "reason": "checkpoint_write_failed",
                "recorded": False, "checkpointSaved": False}
    return {"action": "kept_separate", "reason": reason, "recorded": recorded,
            "checkpointSaved": cp_saved or recorded}


def _resolve_entry_locked(root: Path, wiki_root: Path, compile_dir: Path, entry: dict, action: str,
                          delete_rel: str | None, *, laya_bound=None, reviewed=None,
                          review_meta: dict | None = None) -> dict:
    if reviewed is not None and laya_bound is None:
        return {"action": "rejected", "reason": "selected_route_required"}
    if reviewed is not None and any(
            card_snapshot(wiki_root, rel) != snapshot for rel, snapshot in reviewed.items()):
        return {"action": "rejected", "reason": "card_changed"}

    if action == "skip":
        return _skip_entry_locked(root, wiki_root, compile_dir, entry, laya_bound, reviewed, review_meta)
    if action == "kept_separate" and reviewed is not None:
        return _kept_separate_locked(root, wiki_root, compile_dir, entry, laya_bound, reviewed, review_meta)
    if action != "merge":
        return {"action": "rejected", "reason": "unknown_action"}
    return merge_entry_locked(root, wiki_root, compile_dir, entry, delete_rel, laya_bound,
                              reviewed, review_meta=review_meta)


def fold_duplicate(reviewed, keeper, loser):
    if reviewed is None:
        return None, ""
    text = reviewed[keeper][1]
    duplicate = dedup_scan.extract_body_text(reviewed[loser][1])
    current = dedup_scan.extract_body_text(text)
    if duplicate and ("\n" + duplicate + "\n") not in ("\n" + current + "\n"):
        return text, "\n\n## 병합된 카드 내용\n\n" + duplicate
    return text, ""


def _record_merge_kept_separate(root, wiki_root, compile_dir, entry, reviewed, evidence,
                                route_scope, review_meta, reason, extra=None) -> dict:
    meta = review_meta or {}
    pair_key = meta.get("pairKey") or "\n".join(sorted((entry["pageA"], entry["pageB"])))
    state = _review_state("kept_separate", "duplicate", "kept_separate", evidence,
                          route_scope, reason=reason)
    cp_saved = save_review_checkpoint(root, pair_key, meta.get("basePayload"), state)
    recorded = record_skip(root, wiki_root, compile_dir, entry, reviewed=reviewed,
                           evidence=evidence, route_scope=route_scope,
                           verdict="duplicate", reason=reason)
    if not recorded and not cp_saved:
        return {"action": "rejected", "reason": "checkpoint_write_failed",
                "recorded": False, "checkpointSaved": False}
    return {"action": "kept_separate", "reason": reason, "recorded": recorded,
            "checkpointSaved": cp_saved or recorded, **(extra or {})}


def _resume_keeper_matches(checkpoint: dict, keeper_ev: dict) -> bool:
    stage = checkpoint.get("stage")
    if stage == "keeper_published":
        pub_sha = checkpoint.get("publishedKeeperSha256")
        pub_ino = checkpoint.get("publishedKeeperInode")
        return (pub_sha is not None and keeper_ev["rawSha256"] == pub_sha
                and (pub_ino is None or keeper_ev["inode"] == pub_ino))
    if stage == "keeper_publishing":
        planned = checkpoint.get("plannedKeeperSha256")
        return planned is not None and keeper_ev["rawSha256"] == planned
    return False


def _resume_merge_after_publish(root, wiki_root, compile_dir, entry, delete_rel, target,
                                paired_with, laya_bound, reviewed, evidence, route_scope,
                                review_meta: dict) -> dict:
    checkpoint = review_meta.get("checkpoint")
    if not isinstance(checkpoint, dict) or checkpoint.get("routeScope") != route_scope:
        return {"action": "rejected", "reason": "card_changed"}
    rec_evidence = checkpoint.get("evidence")
    if (checkpoint.get("keeper") != paired_with or checkpoint.get("loser") != delete_rel
            or not isinstance(rec_evidence, dict)):
        return {"action": "rejected", "reason": "card_changed"}
    if (evidence[delete_rel] != rec_evidence.get(delete_rel)
            or not evidence[delete_rel]["machineOwned"]
            or not _resume_keeper_matches(checkpoint, evidence[paired_with])):
        return {"action": "rejected", "reason": "card_changed"}
    pair_key = review_meta.get("pairKey") or "\n".join(sorted((entry["pageA"], entry["pageB"])))
    if suppression_matches(dedup_scan.dedup_suppression(root, pair_key),
                           (entry["pageA"], entry["pageB"]), evidence, route_scope):
        return {"action": "rejected", "reason": "suppression_conflict"}
    promoted = {
        **checkpoint,
        "stage": "keeper_published",
        "publishedKeeperSha256": evidence[paired_with]["rawSha256"],
        "publishedKeeperInode": evidence[paired_with]["inode"],
        "keeperWritten": checkpoint.get("keeperWritten") if checkpoint.get("keeperWritten") is not None else True,
        "recordedAt": now_iso(),
    }
    if checkpoint.get("stage") != "keeper_published":
        # 1번 기준: keeper_published 승격 저장 실패 시 loser 정리 전에 멈춘다.
        if not save_review_checkpoint(root, pair_key, review_meta.get("basePayload"), promoted):
            return {"action": "rejected", "reason": "checkpoint_write_failed", "checkpointSaved": True}
    return remove_duplicate(root, wiki_root, compile_dir, entry, delete_rel, target, paired_with,
                            reviewed[delete_rel][1], laya_bound, reviewed,
                            review_meta=review_meta, checkpoint=promoted)


def _merge_reviewed_locked(root, wiki_root, compile_dir, entry, delete_rel, target, paired_with,
                           laya_bound, reviewed, review_meta: dict | None) -> dict:
    meta = review_meta or {}
    evidence = pair_evidence(root, wiki_root, reviewed)
    route_scope = route_scope_of(wiki_root, laya_bound)
    if meta.get("resumeStage") == "keeper_published":
        return _resume_merge_after_publish(root, wiki_root, compile_dir, entry, delete_rel, target,
                                           paired_with, laya_bound, reviewed, evidence, route_scope, meta)
    if not evidence[delete_rel]["machineOwned"]:
        return {"action": "rejected", "reason": "ownership_changed"}
    checkpoint = meta.get("checkpoint")
    if isinstance(checkpoint, dict) and checkpoint.get("evidence") is not None:
        if checkpoint["evidence"] != evidence or checkpoint.get("routeScope") != route_scope:
            return {"action": "rejected", "reason": "card_changed"}
    pair = (entry["pageA"], entry["pageB"])
    pair_key = meta.get("pairKey") or "\n".join(sorted(pair))
    if suppression_matches(dedup_scan.dedup_suppression(root, pair_key), pair, evidence, route_scope):
        return {"action": "skipped", "recorded": True, "reason": "suppression_conflict"}
    base_payload = meta.get("basePayload")
    state = _review_state("verdict_recorded", "duplicate", "merge", evidence, route_scope,
                          keeper=paired_with, loser=delete_rel)
    # 1번 기준: 최초 판정 영수증 저장 실패 시 게시·정리 전에 멈춘다.
    if not save_review_checkpoint(root, pair_key, base_payload, state):
        return {"action": "rejected", "reason": "checkpoint_write_failed", "checkpointSaved": False}
    expected_text, folded = fold_duplicate(reviewed, paired_with, delete_rel)
    if would_lose_verified_card(root, laya_bound, expected_text, reviewed[delete_rel][1], folded):
        return _record_merge_kept_separate(root, wiki_root, compile_dir, entry, reviewed,
                                           evidence, route_scope, meta, "verified_card_needs_review")
    refused = keeper_over_budget(root, wiki_root, paired_with,
                                 text=expected_text + folded if folded else None)
    if refused is not None:
        from memvane.learning.api import emit_card_budget
        emit_card_budget(root, "merge_kept_separate", bound=laya_bound,
                         path=paired_with, reason=refused["reason"],
                         size=refused["size"], budget=refused["budget"],
                         method=refused["method"], kept=delete_rel)
        extra = {"keeper": paired_with, "kept": delete_rel, "size": refused["size"],
                 "budget": refused["budget"], "method": refused["method"]}
        return _record_merge_kept_separate(root, wiki_root, compile_dir, entry, reviewed,
                                           evidence, route_scope, meta, "keeper_over_budget", extra)
    return _publish_and_remove_reviewed(root, wiki_root, compile_dir, entry, delete_rel, target,
                                        paired_with, laya_bound, reviewed, evidence, route_scope,
                                        meta, state, expected_text, folded)


def _published_state(wiki_root, paired_with, delete_rel, evidence, route_scope,
                     outcome, planned_sha: str) -> dict:
    if outcome is None:
        return _review_state(
            "keeper_published", "duplicate", "merge", evidence, route_scope,
            keeper=paired_with, loser=delete_rel, planned_sha=planned_sha,
            published_sha=evidence[paired_with]["rawSha256"],
            published_inode=evidence[paired_with]["inode"], keeper_written=False,
        )
    snap = card_snapshot(wiki_root, paired_with)
    pub_ino = snap[0] if snap is not None else None
    pub_sha = hashlib.sha256(snap[1].encode("utf-8")).hexdigest() if snap is not None else planned_sha
    return _review_state(
        "keeper_published", "duplicate", "merge", evidence, route_scope,
        keeper=paired_with, loser=delete_rel, planned_sha=planned_sha,
        publish_tx_id=outcome.tx_id, published_sha=pub_sha,
        published_inode=pub_ino, keeper_written=True,
    )


def _publish_and_remove_reviewed(root, wiki_root, compile_dir, entry, delete_rel, target, paired_with,
                                 laya_bound, reviewed, evidence, route_scope, meta, initial_state,
                                 expected_text, folded) -> dict:
    pair_key = meta.get("pairKey") or "\n".join(sorted((entry["pageA"], entry["pageB"])))
    base_payload = meta.get("basePayload")
    holder = {"state": initial_state}

    def on_before_publish(planned_sha: str, tx_id: str) -> bool:
        next_state = _review_state(
            "keeper_publishing", "duplicate", "merge", evidence, route_scope,
            keeper=paired_with, loser=delete_rel, planned_sha=planned_sha,
            publish_tx_id=tx_id, keeper_written=True,
        )
        # 1번 기준: 게시 준비 체크포인트 저장 실패 시 publish_card 호출 전에 멈춘다.
        if not save_review_checkpoint(root, pair_key, base_payload, next_state):
            return False
        holder["state"] = next_state
        return True

    def on_publish_outcome(outcome, planned_sha: str) -> bool:
        if outcome is None or outcome.state == "published":
            next_state = _published_state(
                wiki_root, paired_with, delete_rel, evidence, route_scope, outcome, planned_sha)
            # 1번 기준: 게시 완료 체크포인트 저장 실패 시 loser 정리 전에 멈춘다.
            if not save_review_checkpoint(root, pair_key, base_payload, next_state):
                return False
            holder["state"] = next_state
            return True
        if outcome.state in ("conflict_user_edited", "aborted"):
            if save_review_checkpoint(root, pair_key, base_payload, initial_state):
                holder["state"] = initial_state
        return True

    content = reviewed[delete_rel][1]
    refusal = transfer_labels(root, wiki_root, paired_with, target, content,
                              expected_text=expected_text, folded_body=folded,
                              on_before_publish=on_before_publish,
                              on_publish_outcome=on_publish_outcome)
    if refusal in PERMANENT_MERGE_REFUSALS:
        return _record_merge_kept_separate(root, wiki_root, compile_dir, entry, reviewed,
                                           evidence, route_scope, meta, refusal)
    if refusal is not None:
        # 1번 기준: 이름표가 옮겨지지 않거나 체크포인트가 저장되지 않으면 loser를 지우지 않는다.
        return {"action": "rejected", "reason": refusal, "kept": delete_rel, "checkpointSaved": True}
    return remove_duplicate(root, wiki_root, compile_dir, entry, delete_rel, target, paired_with,
                            content, laya_bound, reviewed, review_meta=meta, checkpoint=holder["state"])


def merge_entry_locked(root, wiki_root, compile_dir, entry, delete_rel, laya_bound, reviewed,
                       *, review_meta: dict | None = None):
    page_a, page_b = entry.get("pageA"), entry.get("pageB")
    valid_choices = {p for p in (page_a, page_b) if isinstance(p, str)}
    if delete_rel not in valid_choices:
        return {"action": "rejected", "reason": "delete_not_in_entry"}
    target = (wiki_root / delete_rel).resolve()
    try:
        target.relative_to(wiki_root)
    except ValueError:
        return {"action": "rejected", "reason": "unsafe_delete_path"}
    if not target.is_file():
        return {"action": "skipped", "reason": "stale_target",
                "_syncAfterMutation": laya_bound is not None}

    paired_with = page_b if delete_rel == page_a else page_a
    if reviewed is not None:
        return _merge_reviewed_locked(root, wiki_root, compile_dir, entry, delete_rel, target,
                                      paired_with, laya_bound, reviewed, review_meta)
    refused = keeper_over_budget(root, wiki_root, paired_with)
    if refused is not None:
        # A keeper the local selector cannot score keeps the pair as two
        # cards: the loser stays, and the pair is recorded as skipped.
        recorded = record_skip(root, wiki_root, compile_dir, entry)
        from memvane.learning.api import emit_card_budget
        emit_card_budget(root, "merge_kept_separate", bound=laya_bound,
                         path=paired_with, reason=refused["reason"],
                         size=refused["size"], budget=refused["budget"],
                         method=refused["method"], kept=delete_rel)
        return {"action": "kept_separate", "reason": "keeper_over_budget",
                "keeper": paired_with, "kept": delete_rel, "recorded": recorded,
                "size": refused["size"], "budget": refused["budget"],
                "method": refused["method"]}
    content = target.read_text(encoding="utf-8")
    refusal = transfer_labels(root, wiki_root, paired_with, target, content)
    if refusal is not None:
        # 1번 기준: 이름표가 옮겨지지 않으면 지운 카드의 원문이 새 카드를 다시 만든다.
        return {"action": "rejected", "reason": refusal, "kept": delete_rel}
    return remove_duplicate(root, wiki_root, compile_dir, entry, delete_rel, target, paired_with,
                            content, laya_bound, None)


def _archive_for_reviewed(compile_dir: Path, delete_rel: str, target: Path, paired_with: str,
                          content: str, expected: tuple[int, str]) -> tuple[Path | None, str | None]:
    recovery = None
    archive = None
    try:
        recovery = record_recovery(compile_dir, delete_rel, paired_with, content)
        archive = recovery.with_suffix('.md')
        archived = archive_reviewed_card(target, archive, expected)
    except OSError:
        if recovery is not None and (archive is None or not archive.exists()):
            recovery.unlink(missing_ok=True)
        return None, "archive_failed"
    if not archived:
        if not archive.exists():
            recovery.unlink(missing_ok=True)
        return None, "card_changed"
    return archive, None


def remove_duplicate(root, wiki_root, compile_dir, entry, delete_rel, target, paired_with,
                     content, laya_bound, reviewed, *, review_meta: dict | None = None,
                     checkpoint: dict | None = None):
    archive = None
    if reviewed is not None:
        archive, error = _archive_for_reviewed(compile_dir, delete_rel, target, paired_with,
                                               content, reviewed[delete_rel])
        if error is not None:
            return {"action": "rejected", "reason": error}
    elif laya_bound is not None:
        record_recovery(compile_dir, delete_rel, paired_with, content)
    # Log row only (working-rules 3): no decision reads it.
    from memvane.wiki.pipeline import api as pipeline
    pipeline.audit_log(root, 'dedup_deleted').append({
        "deletedPath": delete_rel,
        "targetPath": delete_rel,
        "content": content,
        "pairedWith": paired_with,
        "score": entry.get("score"),
        "resolvedAt": now_iso(),
    })
    if reviewed is None:
        target.unlink()
    meta, _ = parse_frontmatter(content)
    title = str(meta.get("title") or Path(delete_rel).stem)
    workspace_files.append_activity(root, "deleted", target.relative_to(wiki_root).as_posix(),
                                    title, bound=laya_bound, reason='dedup')
    if reviewed is not None and isinstance(checkpoint, dict):
        meta_info = review_meta or {}
        pair_key = meta_info.get("pairKey") or "\n".join(sorted((entry["pageA"], entry["pageB"])))
        archived_state = {
            **checkpoint,
            "stage": "loser_archived",
            "recoveryName": archive.name if archive is not None else None,
            "recordedAt": now_iso(),
        }
        save_review_checkpoint(root, pair_key, meta_info.get("basePayload"), archived_state)
    # The caller requests sync after releasing the card locks but before
    # ACKing the dedup queue. A failure requeues this row for stale retry.
    return {"action": "deleted", "deletedPath": delete_rel,
            "_syncAfterMutation": laya_bound is not None}

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--index", type=int)
    parser.add_argument("--action", choices=sorted(ACTIONS))
    parser.add_argument("--delete", default=None)
    parser.add_argument("--recover-queue", action="store_true")
    args = parser.parse_args()
    if not args.recover_queue and (args.index is None or args.action is None):
        parser.error('--index and --action are required for resolution')

    found = qmd_config.find_project_config(args.cwd)
    root = Path(found["projectRoot"]).resolve()
    config = found["config"]
    wiki_rel = config.get("wikiPath", project_types.WIKI_REL)
    wiki_root = safe_managed_dir(root, wiki_rel)
    compile_dir = project_dir.compile_dir(root, create=True)
    if wiki_root is None or compile_dir is None:
        print(json.dumps({"action": "rejected", "reason": "unsafe_managed_path"}, ensure_ascii=False))
        return 1
    from memvane.wiki.pipeline import api as pipeline
    if args.recover_queue:
        # Queued pairs are ledger rows that stay queued until a resolution
        # applies; there is nothing claimed to give back.
        print(json.dumps({'action': 'recovered'}, ensure_ascii=False))
        return 0

    if args.action == "merge" and not args.delete:
        print(json.dumps({"action": "rejected", "reason": "missing_delete_arg"}, ensure_ascii=False))
        return 1

    # Resolve the journal-bound route before reading or mutating a pair.
    laya_bound = wiki_selected_laya.selected(root)
    if laya_bound is not None:
        selected_wiki = next(item['sourceRoot'] for item in laya_bound[0]['collections']
                             if item['role'] == 'wiki')
        if selected_wiki != str(wiki_root.resolve()):
            raise ValueError('selected_dedup_wiki_root_changed')

    rows = pipeline.dedup_queue(root)
    if not rows:
        print(json.dumps({"action": "rejected", "reason": "queue_empty"}, ensure_ascii=False))
        return 1
    if not (0 <= args.index < len(rows)):
        print(json.dumps({"action": "rejected", "reason": "index_out_of_range"}, ensure_ascii=False))
        return 1
    row = rows[args.index]
    entry = {**row['payload'], 'pageA': row['pageA'], 'pageB': row['pageB'], 'score': row['score']}

    # The row stays queued until resolve_entry() applies, so a crash never loses it.
    result = resolve_entry(root, wiki_root, compile_dir, entry, args.action, args.delete,
                           laya_bound=laya_bound)
    # "rejected" did not apply (e.g. --delete failed re-validation) and stays queued.
    if result.get("action") != "rejected":
        pipeline.finish_dedup_pair(root, row['pairKey'])

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("action") != "rejected" else 1


if __name__ == "__main__":
    sys.exit(main())
