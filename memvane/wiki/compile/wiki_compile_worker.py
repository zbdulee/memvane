#!/usr/bin/env python3
"""Drain source markdown compile queue and delegate compact candidates to wiki_compile.py.

Worker is silent by default because it can run from host hooks. It never stores
source markdown in queue/failure records.
"""

from __future__ import annotations

from contextvars import ContextVar

import argparse
import fcntl
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from memvane.kernel.paths import now_iso
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.wiki.workspace import api as cp, types as ct
from memvane.wiki.engines import api as engines_api
from memvane.wiki.engines.api import (builtin_adapter_argv as _builtin_adapter_argv,
    reasoning_effort_audit, resolve_extractor_argv, budget_of, decode_source_bounded)
from memvane.settings import api as qmd_config, types as settings_types
from memvane.kernel import cooldown as qmd_cooldown
from memvane.settings import api as source_text
from memvane.settings.api import select_collections
from memvane.wiki.intake.api import append_source_jobs, coalesce_claimed_jobs as dedup_jobs
from memvane.wiki.intake.api import source_record as _source_record
from memvane.wiki.workspace.api import (queue_lock_path as _queue_lock_path, safe_queue_path as _safe_queue_path,
                                        read_queue, claim_queue,
                                        parse_ts as _parse_ts)
from memvane.wiki.compile import backfill_work, capacity, proof_progress, supersession, wiki_compile as wc
from memvane.wiki.verify import api as wiki_verify
from memvane.learning.api import card_prompt_budget, emit_card_budget
from memvane.wiki.card import api as wiki_freshness, types as wiki_markers
from memvane.wiki.card import api as yaml_scalars


DEFAULT_SOURCE_QUEUE = cp.rel(ct.SOURCE_QUEUE)
# 후보 식힘 만료의 상한(24h). 손상·주입된 만료값이 후보를 영구히 배제하지 못하게 한다.
# 정의는 `cooldown.MAX_COOLDOWN_SECS`가 SSOT다(전역 compile/dedup cooldown과 같은 상한 —
# 리터럴이 두 벌이면 한쪽만 바뀌어 판정이 갈린다). 이 이름은 기존 호출부용 별칭이다.
# 엔진 라벨이 없는 후보의 cooldown 키. `extractor.argv`/`extractor.default`(엔진 귀속
# 불가 argv)가 스키마에서 사라진 뒤 남은 유일한 쓰임은 빈 key에 대한 폴백이다 —
# `entries[""]`가 되면 그 항목이 "모든 엔진"처럼 읽히므로 이름을 붙여 둔다.
_FROZEN_WORK = ContextVar('wiki_frozen_work', default=None)
_EXTRACTOR_BUDGET = ContextVar('wiki_extractor_budget', default=None)
STALE_QUEUE_SCAN_MAX_ROWS = 4096
STALE_QUEUE_SCAN_MAX_BYTES = 8 * 1024 * 1024


def run_extractor(argv, payload, timeout, root):
    # engines.api를 호출 시점에 조회한다 — 그 이름을 교체한 대역이 verify·dedup처럼 compile에도 닿는다.
    return engines_api.run_extractor(argv, payload, timeout, root)






import time















def candidate_log(root: Path):
    """Compile outcomes are log rows (working-rules 3): no decision reads them."""
    from memvane.wiki.pipeline import api as pipeline
    return pipeline.audit_log(root, 'candidate')


def cooldown_active(root: Path) -> bool:
    """The compile-wide extractor pause (``compile`` cooldown row) is active.

    ``kernel.cooldown.expiry_active`` judges it, so a corrupt expiry never stops
    compile for good."""
    from memvane.wiki.pipeline import api as pipeline
    return pipeline.cooldown_active(root, 'compile')


def set_cooldown(root: Path, seconds: int) -> bool:
    from memvane.wiki.pipeline import api as pipeline
    return pipeline.set_cooldown(root, 'compile', seconds)


def gather_similar_pages(
    root: Path, wiki_root: Path, config: dict, compile_cfg: dict, content: str, top_k: int, cap_chars: int
) -> list[dict] | None:
    """Fail-open lookup of the top-K existing wiki pages most similar to `content`.

    Returns compact identity and meaningful summaries under one fair-share
    rendered context budget. The candidate count is an upper bound; the paid
    duplicate judge has its own unchanged per-compile budget.
    """
    semantic_cfg = compile_cfg.get("semanticDedup") if isinstance(compile_cfg.get("semanticDedup"), dict) else {}
    if not semantic_cfg.get("enabled", True):
        return None
    collection, _ = wc.find_wiki_collection(config)
    if not collection or not wc.shared_collection_owned(root, config, collection):
        return None
    from memvane.wiki.workspace import api as wiki_selected_laya
    from memvane.wiki.compile import selected_execution as compile_execution
    selected = wiki_selected_laya.selected(root)
    if selected is not None:
        rows = compile_execution.wiki_matches(root, wiki_root, content,
                                               top_k, cap_chars, bound=selected)
        return compact_similar_pages(root, rows, cap_chars) or None
    # Only a selected memvane-db index answers similarity.
    return None


def compact_similar_pages(root: Path, rows: list, cap_chars: int) -> list[dict]:
    """Keep reuse identities, then share summary space across all related cards.

    Count the actual extractor renderer's headings, paths and score labels in
    the 36k budget. Frontmatter provenance and generated banners are not prompt
    evidence. A pathological identity that cannot fit one fair share is omitted
    rather than consuming every other card's summary allowance.
    """
    from memvane.wiki.card import api as wiki_card
    from memvane.wiki.engines.api import render_existing_context_section
    cards = []
    for path, score, raw in rows[:settings_types.DEDUP_TOP_K]:
        text = wiki_card.normalize_newlines(raw)
        end = text.find('\n---\n', 4) if text.startswith('---\n') else -1
        if text.startswith('---\n') and end < 0:
            continue  # the retrieval window contained no meaningful body
        meta, _ok = wc.parse_frontmatter(text)
        identity = {
            'title': str(meta.get('title') or path.stem),
            'canonicalKey': wc.clean_canonical_key(meta.get('canonicalKey')),
            'aliases': wc.clean_aliases(meta.get('aliases')),
            'targetPath': path.relative_to(root).as_posix(),
        }
        header = json.dumps(identity, ensure_ascii=False) + '\nSummary:\n'
        body, _complete = wiki_card.extract_card_body(text, end + 5 if end >= 0 else 0)
        if not body:
            continue
        cards.append(({'path': identity['targetPath'], 'score': score, 'content': ''},
                      header, body, len(raw) >= cap_chars))
    from memvane.wiki.card.types import SUMMARY_TRUNCATION_MARK as marker
    # Recalculate after excluding oversized identities; all retained cards get
    # the same content allowance regardless of retrieval rank or body length.
    while cards:
        overhead = len(render_existing_context_section({'similarPages': [c[0] for c in cards]}))
        share = min(cap_chars, max(0, (settings_types.DEDUP_GROUNDING_MAX_CHARS - overhead) // len(cards)))
        fitting = [card for card in cards if len(card[1]) + len(marker) < share]
        if len(fitting) == len(cards):
            break
        cards = fitting
    result = []
    for page, header, body, window_cut in cards:
        available = share - len(header)
        truncated = window_cut or len(body) > available
        summary = (body[:available - len(marker)].rstrip() + marker if truncated else body)
        result.append({**page, 'content': header + summary})
    return result


# The last reason ``bounded_failure`` gave within one ``process_job_settled`` call.
_LAST_REASON: ContextVar = ContextVar('compile_last_reason', default=None)


def bounded_failure(action: str, job: dict, reason: str) -> dict:
    _LAST_REASON.set(reason)
    raw_source = job.get("source")
    source = raw_source if isinstance(raw_source, dict) else {}
    return {
        "ts": now_iso(),
        "trigger": job.get("trigger", "post_tool_source"),
        "engine": job.get("engine", settings_types.UNKNOWN_ENGINE),
        "action": action,
        "reason": reason,
        "source": {
            "kind": source.get("kind", "file"),
            "path": source.get("path", ""),
            "collection": source.get("collection", ""),
        },
    }


def verify_suppression_hash(root: Path, compile_cfg: dict, rel: str) -> str | None:
    """Bounded-body hash of a ``verify`` suppression for this source.

    The rows come from the 1.x ``verify-skipped.jsonl`` the cutover imports; the
    current verifier keeps a negative verdict's card and records none. A match means re-extracting would almost certainly repeat that verdict, so the
    caller skips before spawning any host CLI — every retry bills the user's own
    account. Any failure returns None: a broken cost guard must fail OPEN and let
    the compile run rather than silently starve the wiki.
    """
    vcfg = compile_cfg.get("verify") if isinstance(compile_cfg.get("verify"), dict) else {}
    if not vcfg.get("enabled", True):
        return None
    try:
        from memvane.wiki.pipeline import api as pipeline
        with pipeline.open_pipeline(root, readonly=True) as store:
            row = store.get_suppression('verify', rel)
        # Older workers read the compatibility mirror. This worker verifies
        # the actual prune receipt and revision continuity separately.
        if row and row['payload'].get('reason') != 'pruned_by_age':
            return row['bodyHash']
    except Exception:
        return None


# This is an off-hook paid-call dedup proof, not the selected query result cap.
# It reads every wiki card, whatever their number: a card-count ceiling makes
# every same-revision proof of a larger wiki fail closed and pay again. Each
# allocation is bounded per card, and the whole scan by a wall clock
# (measured: about 4 s for 20,000 synthetic cards, 60 MB) that only a
# pathological wiki reaches; past it the proof fails closed to the paid path.
SELECTED_PROOF_SECONDS = 30.0
SELECTED_PROOF_MAX_CARD_BYTES = 5_000_000
_SELECTED_PROOF_READ_CHUNK = 64 * 1024
_SELECTED_PROOF_READ_FLAGS = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                              | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                              | getattr(os, "O_CLOEXEC", 0))


def _read_proof_card_bounded(path: Path, limit: int) -> bytes | None:
    """No-follow read of one regular card holding at most `limit` bytes.

    The size is judged from fstat BEFORE any allocation and the read itself never
    asks for more than one byte past `limit`, so a giant or concurrently growing
    card cannot balloon the worker. None when the card is oversized, not a regular
    file, unreadable, or changed (identity/size/mtime) while it was read.
    """
    if limit <= 0:
        return None
    try:
        fd = os.open(path, _SELECTED_PROOF_READ_FLAGS)
    except OSError:
        return None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            return None
        chunks = []
        got = 0
        while True:
            chunk = os.read(fd, min(_SELECTED_PROOF_READ_CHUNK, limit + 1 - got))
            if not chunk:
                break
            got += len(chunk)
            if got > limit:
                return None
            chunks.append(chunk)
        after = os.fstat(fd)
        named = os.lstat(path)
        if (got != before.st_size
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                or (named.st_dev, named.st_ino) != (before.st_dev, before.st_ino)):
            return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def selected_compiled_revision_card(root: Path, bound, source_revision: dict,
                                    *, content_only: bool = False, retry_seconds: int | None = None) -> str | None:
    """Wiki-relative card that proves this source content is already
    compiled and currently trusted on the selected Laya route, else None.

    Checked BEFORE any extractor spawn so one content revision is paid for once
    across triggers and after a claim/replay. The proof is the durable card
    itself (no new ledger), judged by the selected recall contract
    (`card_api.verified_wiki_row`: qmd-created, verified, body digest,
    raw-collection revisions whose sha256/size match the file now) — a
    skipped source is exactly one that recall would serve.

    Unlike verify_suppression_hash this guard fails CLOSED to the existing paid
    path: a wrong skip silently leaves the wiki without the revision. Unreadable,
    oversized, symlinked or malformed evidence, and any matching card that is not
    trusted, return None. An unresolved refresh normally blocks reuse. The
    index worker may compare content only for a metadata-only edit, then
    resolve that exact pending event under the existing ledger lock.
    """
    if bound is None:
        return None
    try:
        from memvane.wiki.card import api as card_api
        from memvane.wiki.card import api as wiki_card
        decision = bound[0]
        pending = wiki_freshness.unresolved_pending_refreshes_strict(root)
        if pending is None:
            return None
        pending_sources = frozenset(item["sourcePath"] for item in pending)
        bound_event = next((item for item in pending
                            if item["sourcePath"] == source_revision.get("path")), None)
        if source_revision.get("path") in pending_sources and not content_only:
            return None
        if content_only:
            pending_sources = pending_sources - {source_revision.get("path")}
        wiki_root = Path(next(item["sourceRoot"] for item in decision["collections"]
                              if item["role"] == "wiki"))
        if wiki_root.is_symlink() or wiki_root.resolve(strict=True) != wiki_root:
            return None
        from memvane.settings import api as source_label
        label = source_label.decision_resolver(decision)

        def same_label(item, revision):
            return (label(item.get("collection"), item.get("path")) ==
                    label(revision.get("collection"), revision.get("path")))
        deadline = time.monotonic() + SELECTED_PROOF_SECONDS + (retry_seconds or 0)
        files = sorted(wiki_root.rglob("*.md"))
        start, saved, _ = proof_progress.resume(
            'selected', wiki_root, files, [source_revision, decision.get('scopeId'), pending])
        proof = saved.get('proof')
        for next_index, path in enumerate(files[start:], start + 1):
            if time.monotonic() > deadline:
                if retry_seconds is not None:
                    raise supersession.ProofScanDeadline
                return None
            saved['next'] = next_index
            rel_card = path.relative_to(wiki_root)
            if (any(part.startswith(".") for part in rel_card.parts)
                    or source_text.is_wiki_meta_page(rel_card)):
                continue
            if path.is_symlink() or path.resolve(strict=True) != path or not path.is_file():
                return None
            # The per-card budget is enforced before allocation.
            data = _read_proof_card_bounded(path, SELECTED_PROOF_MAX_CARD_BYTES)
            if data is None:
                return None
            if not data.startswith(b'---\n'):
                # A page without frontmatter cannot name a source revision.
                # Release its bytes before reading the next bounded page.
                data = b''
                continue
            body = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            end = body.find("\n---\n", 4) if body.startswith("---\n") else -1
            if end < 0:
                continue
            block = body[4:end]
            revisions = wiki_card.frontmatter_source_revisions(block)
            if not revisions and source_revision["path"] in block:
                return None  # names this source but its provenance is unreadable
            # A card citing a renamed raw collection is the same source when
            # its label resolves by path to the job's collection (recall rule).
            if not any((item.get("path") == source_revision.get("path")
                        and same_label(item, source_revision)
                        and item.get("sha256") == source_revision.get("sha256")
                        and item.get("size") == source_revision.get("size"))
                       if content_only else (
                           same_label(item, source_revision)
                           and wiki_freshness.same_revision(
                               {**item, "collection": source_revision.get("collection")},
                               source_revision))
                       for item in revisions):
                continue
            if content_only and bound_event is not None:
                # A verified sibling produced DURING an unfinished event is
                # not proof that all its cards were produced. Reuse only a
                # card verified before this metadata-only event began.
                try:
                    stamps = [line.split(':', 1)[1] for line in block.splitlines()
                              if line.startswith('verifiedAt:')]
                    if len(stamps) != 1:
                        return None
                    stamp, issue = yaml_scalars.load_with_issue(stamps[0])
                    if issue or not stamp:
                        return None
                    verified_at = datetime.fromisoformat(
                        stamp.replace("Z", "+00:00"))
                    event_at = datetime.fromisoformat(
                        bound_event["ts"].replace("Z", "+00:00"))
                    if (verified_at.tzinfo is None or event_at.tzinfo is None
                            or verified_at >= event_at):
                        return None
                except (AttributeError, TypeError, ValueError):
                    return None
            if not card_api.verified_wiki_row({"body": body}, decision, pending_sources):
                return None
            proof = proof or rel_card.as_posix()
            saved['proof'] = proof
        if time.monotonic() > deadline and retry_seconds is not None:
            raise supersession.ProofScanDeadline
        return proof
    except supersession.ProofScanDeadline:
        raise
    except Exception:
        return None


def read_source_bounded(path: Path, max_chars: int) -> tuple[str, bool] | None:
    """Bounded read plus whether the file was actually cut off.

    The truncation flag is forwarded to the extractor prompt so it summarizes only
    what it saw instead of asserting the document lacks what it never received.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return text[:max_chars], len(text) > max_chars




def is_hidden_source_path(rel_path: str) -> bool:
    return any(part.startswith(".") for part in Path(rel_path).parts)


CARD_RULES_DIR = Path(__file__).resolve().parents[3] / "memvane/wiki/card/rules"
CARD_RULES_PRESETS = ("default", "novel")
# Primary novel marker: a numbered manuscript directory at the project root
# (`04_Manuscript/`, `03_Manuscript/`). Minimal settings carry no preset key.
NOVEL_ROOT_DIR = re.compile(r"\d+_Manuscript")
# Bound on root entries inspected; a project root with more is not scanned further.
NOVEL_ROOT_SCAN_LIMIT = 4096
# Secondary marker: directories only the novel preset of `wiki_init` creates.
NOVEL_WIKI_DIRS = ("characters", "world", "timeline", "plot", "style")


def _has_manuscript_root_dir(root: Path) -> bool:
    """Read-only, bounded scan of the project root for `<digits>_Manuscript/`."""
    try:
        with os.scandir(root) as entries:
            for count, entry in enumerate(entries):
                if count >= NOVEL_ROOT_SCAN_LIMIT:
                    return False
                if (NOVEL_ROOT_DIR.fullmatch(entry.name)
                        and entry.is_dir(follow_symlinks=False)):
                    return True
    except OSError:
        return False
    return False


def card_rules_preset(root: Path, wiki_root: Path, config: dict) -> str:
    """"novel" or "default" for the bundled card rules.

    Novel when the project root has a `<digits>_Manuscript/` directory, the wiki
    has a novel-preset directory, or a legacy `-manuscript`/`-plot` collection
    is configured. Nothing is written.
    """
    if _has_manuscript_root_dir(Path(root)):
        return "novel"
    collections = config.get("collections") if isinstance(config.get("collections"), list) else []
    if qmd_config.has_legacy_novel_collection(
            [item for item in collections if isinstance(item, str)]):
        return "novel"
    for name in NOVEL_WIKI_DIRS:
        path = wiki_root / name
        if path.is_dir() and not path.is_symlink():
            return "novel"
    return "default"


def card_rules(preset: str) -> str:
    """The bundled card-writing rules. A project file never supplies them."""
    name = preset if preset in CARD_RULES_PRESETS else "default"
    return (CARD_RULES_DIR / f"{name}.md").read_text(encoding="utf-8")


def orientation(root: Path, wiki_root: Path, config: dict, bound) -> dict:
    """Extractor orientation: bundled card rules and the recent activity tail.

    Nothing here reads the project wiki's root files; the card catalog is the
    selected memvane-db index (`similarPages`).
    """
    from memvane.wiki.workspace import api as workspace_files
    return {
        "schema": card_rules(card_rules_preset(root, wiki_root, config)),
        "logTail": workspace_files.activity_tail(root, bound),
    }




















def compile_candidate(root: Path, candidate: dict, *, final_reason: str | None = None,
                      check: bool = False) -> dict | None:
    """Run the writer for one candidate.

    ``final_reason``: the trusted final pass of the card budget (``--budget-final``).
    ``check``: validate only (``--check``); nothing is written.
    """
    from memvane.kernel.bundle_paths import entry_argv
    argv = entry_argv("wiki-compile", "--cwd", str(root))
    if final_reason is not None:
        argv += ["--budget-final", final_reason]
    if check:
        argv.append("--check")
    proc = subprocess.run(
        argv,
        input=json.dumps(candidate, ensure_ascii=False),
        text=True,
        capture_output=True,
        shell=False,
    )
    if proc.returncode != 0:
        return None
    try:
        parsed = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _partition_selected_jobs(rows, bound):
    """Separate a bounded prefix before dedup; retain unproved identities verbatim.

    The queue reader still owns the complete claim. This bounds identity
    inspection and audit work, not that reader's existing whole-file read.
    A 0.x identity has installId/scopeId but no storeIncarnation.
    """
    if bound is None:
        return rows, [], []  # non-selected synthetic fixtures keep their contract
    from memvane.wiki.workspace import api as selected
    selected.recheck(bound)
    identity = selected.route_identity(bound)
    eligible, preserved, stale = [], [], []
    scanned_bytes = 0
    for index, (raw, job) in enumerate(rows):
        if (index >= STALE_QUEUE_SCAN_MAX_ROWS
                or len(raw) + 1 > STALE_QUEUE_SCAN_MAX_BYTES - scanned_bytes):
            preserved.extend(line for line, _ in rows[index:])
            break
        size = len(raw.encode('utf-8')) + 1
        if scanned_bytes + size > STALE_QUEUE_SCAN_MAX_BYTES:
            preserved.extend(line for line, _ in rows[index:])
            break
        scanned_bytes += size
        queued = job.get('selectedRoute') if isinstance(job, dict) else None
        if queued == identity:
            eligible.append((raw, job))
        elif (isinstance(queued, dict)
              and all(isinstance(queued.get(key), str)
                      and re.fullmatch(r'[0-9a-f]{32}', queued[key])
                      for key in ('installId', 'scopeId'))
              and queued['installId'] != identity['installId']):
            stale.append((raw, job))
        else:
            # No identity, malformed identities and same-install changes do
            # not prove abandoned work; none may supersede a current job.
            preserved.append(raw)
    return eligible, preserved, stale


def _commit_source_claim(queue, claimed, remaining, bound, *, stale_lines, snapshot):
    if stale_lines:
        from memvane.wiki.workspace import api as selected
        try:
            selected.recheck(bound)
        except Exception:
            # A busy owner or changed proof cannot authorize stale removal.
            # Return only unfinished and stale rows, never completed current
            # jobs. Ordinary deferrals must not consume orphan retry counts.
            snapshot.finish(queue, claimed, remaining + stale_lines)
            raise
    snapshot.finish(queue, claimed, remaining)


def batch_ready(kept: list, idle_seconds: int, max_items: int, flush_all: bool) -> bool:
    if flush_all or not kept:
        return True
    if len(kept) >= max_items:
        return True
    now = datetime.now(timezone.utc).timestamp()
    ages = [now - (_parse_ts(job.get("ts")) or now) for _, job in kept]
    return max(ages, default=0) >= idle_seconds


def batch_wake_after_seconds(kept: list, idle_seconds: int, max_items: int, flush_all: bool) -> int:
    """Return the earliest retry delay for a batch that is not ready yet.

    The batch opens when its oldest queued job reaches the idle threshold, unless
    it first reaches max_items. A caller cannot predict the latter, so report
    the former as one bounded wake-up; later edits can still process early.
    """
    if batch_ready(kept, idle_seconds, max_items, flush_all):
        return 0
    now = datetime.now(timezone.utc).timestamp()
    oldest_age = max((now - (_parse_ts(job.get("ts")) or now) for _, job in kept), default=0)
    return max(1, int(math.ceil(idle_seconds - oldest_age)))


SOURCE_FINGERPRINTS_KEY = "sourceFingerprints"
SOURCE_FINGERPRINTS_SCHEMA = "memvane-compile-source-fingerprints-v1"


class CheckoutChanged(RuntimeError):
    """The checkout observed before the source read differs after it."""


def source_fingerprints(root: Path, checkout, capture: dict, revisions: list[dict],
                        observed_ns: int) -> dict:
    """Observed ``source_fingerprints`` spec for the bytes this job just read.

    ``revisions`` are the compiler-owned ``sourceRevisions`` of the same
    ``snapshot_bytes`` read, so every row's path/sha/size equals its revision.
    Each row has exactly the memvane-db ``source_fingerprints`` columns
    (``fingerprint_id`` aside, which the store derives). ``scan_id`` names this
    compile observation only; it is not a sync manifest ``scan_id``.

    ``capture`` was taken before the read and ``checkout.matches(capture)``
    re-observes branch, HEAD, index and operations after it: any change raises
    ``CheckoutChanged`` and the caller keeps the job. Tracked state is read
    against the captured HEAD; a non-git checkout has no tracking (untracked)
    and a git failure or timeout answers ``unknown`` per path.
    """
    from memvane.wiki.lifecycle import api as git_branch_safety
    paths = [revision["path"] for revision in revisions]
    if capture["branchKey"] == "non-git":
        tracked = {path: git_branch_safety.UNTRACKED for path in paths}
    else:
        tracked = git_branch_safety.tracked_states(root, paths, capture["headOid"])
    if checkout.matches(capture) is not True:
        raise CheckoutChanged("checkout_changed_during_read")
    scan_id = uuid.uuid4().hex
    return {
        "schema": SOURCE_FINGERPRINTS_SCHEMA,
        "viewId": capture["viewId"],
        "checkoutDigest": capture["checkoutDigest"],
        "gitObjectFormat": capture["gitObjectFormat"],
        "fingerprints": [{
            "worktree_id": capture["worktreeId"],
            "branch_key": capture["branchKey"],
            "path": revision["path"],
            "source_sha": revision["sha256"],
            "byte_length": revision["size"],
            "head_oid": capture["headOid"],
            "tracked_state": tracked[revision["path"]],
            "binding_state": "observed",
            "scan_id": scan_id,
            "observed_ns": observed_ns,
        } for revision in revisions],
    }


def is_same_file_source(item, rel: str) -> bool:
    """모델이 준 `sources` 항목이 큐 잡의 실제 소스와 같은 파일을 가리키는가.

    판정은 **경로만** 본다 — `collection`은 메타이고 소스를 식별하는 것은 경로다.
    (0.x의 dict 완전 일치는 `collection`이 다른 중복을 남겼다.)
    """
    if not isinstance(item, dict) or item.get("kind") != "file":
        return False
    return item.get("path") == rel


def generation_engine_order(engine):
    """Bounded extraction plan; a known host never falls back to another CLI.

    The caller uses each entry for the real extraction itself, not a separate
    model probe. CLI availability/authentication is decided by that actual
    attempt. Successful provenance is recorded by the worker, never inferred
    from this plan or the installed CLI order.
    """
    host = engine.strip() if isinstance(engine, str) else ""
    if not host or host == settings_types.UNKNOWN_ENGINE:
        return ("codex", "claude", "hermes")
    return (host,)


def _prune_source_outcome(root, selected, revision, job, cpath, *, deleted=False):
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.workspace import api as workspace
    regenerate = deleted or job.get('forceRecompile') is True or job.get('partialCompile') is True
    try:
        pruned = pipeline.pruned_revision(root, revision, observe=True, regenerate=regenerate)
    except (OSError, ValueError, sqlite3.Error):
        cpath.append(bounded_failure('deferred', job, 'prune_suppression_unavailable'))
        return False, True, []
    if pruned:
        workspace.recheck(selected)
        cpath.append(bounded_failure('skipped', job, 'pruned_same_revision'))
        return True, False, []
    return None


def _capacity_deferred(selected, source, job, cpath) -> bool:
    reason = capacity.admission(selected, source, job)
    if reason is None:
        return False
    cpath.append(bounded_failure("deferred", job, reason))
    if reason == capacity.NEAR:
        from memvane.diagnostics import api as diagnostics
        budget = _EXTRACTOR_BUDGET.get()
        if budget is None or not budget.get("capacityReported"):
            diagnostics.emit("wiki_compile", outcome="deferred", reason=reason, decision=selected[0])
            if budget is not None:
                budget["capacityReported"] = True
    return True


def _bounded_candidates(candidates, max_cards, job, cpath):
    if len(candidates) > max_cards:
        overflow = [
            wc.redact(str(item.get("title") or ""))[0][:120] for item in candidates[max_cards:]
            if isinstance(item, dict)
        ]
        cpath.append({
            **bounded_failure("skipped", job, "cards_per_source_cap"),
            "cardsReturned": len(candidates),
            "cardsCompiled": max_cards,
            "skippedTitles": overflow[:20],
        })
        candidates = candidates[:max_cards]
    return candidates


def _write_round_candidate(root, candidate, final_reason, frozen, index, original):
    def write():
        if final_reason is None:
            return compile_candidate(root, candidate)
        return compile_candidate(root, candidate, final_reason=final_reason)

    if frozen is None:
        return write()
    key = backfill_work.digest(backfill_work.canonical_json_bytes([index, final_reason, original]))
    return frozen.write_sibling(key, write)


def _retire_source_for_job(root, config, job, selected_route, collection, rel, cpath):
    from memvane.wiki.workspace import api as wiki_selected_laya
    from memvane.wiki.lifecycle import api as wiki_source_retire
    revision = job.get('contentRevision')
    if (selected_route is None or not isinstance(revision, str)
            or not re.fullmatch(r'[0-9a-f]{64}', revision)):
        cpath.append(bounded_failure('skipped', job, 'delete_proof_invalid'))
        return True, False, []
    outcome = wiki_source_retire.retire_deleted_source(
        root, config, selected_route, collection, rel, revision)
    state = outcome['state']
    if state != 'source_reappeared' and not os.path.lexists(root / rel):
        prune = _prune_source_outcome(root, selected_route, {'path': rel, 'sha256': revision}, job,
                                      cpath, deleted=True)
        if prune is not None:
            return prune
    if state == 'shared_pending' and job.get('sharedEnqueued') is not True:
        # One forced refresh per surviving source. The wait marker and its
        # source jobs enter the same durable queue append, so a replay
        # sees the marker before it could schedule another paid refresh.
        from memvane.wiki.intake import api as enqueue
        records = []
        for survivor_collection, survivor_path in outcome['survivors']:
            record = enqueue.source_record(
                str(root / survivor_path), str(root), str(root), config,
                job.get('engine', settings_types.UNKNOWN_ENGINE),
                trigger=job.get('trigger', 'post_sync_source'))
            if record is None or record['source']['collection'] != survivor_collection:
                return False, True, []
            stable = wiki_freshness.snapshot_bytes(root / survivor_path)
            if stable is None:
                return False, True, []
            record['contentRevision'] = stable[0]['sha256']
            record['forceRecompile'] = True
            records.append(record)
        if not records:
            return False, True, []
        wait = {**job, 'sharedEnqueued': True, 'ts': enqueue.utc_now()}
        queue = _safe_queue_path(str(root), cp.rel(ct.SOURCE_QUEUE))
        if queue is None:
            return False, True, []
        # A crash after the append but before acknowledging this claimed
        # row must not schedule another set of paid survivor refreshes.
        try:
            if queue.exists() and queue.stat().st_size > enqueue.QUEUE_SCAN_MAX_BYTES:
                return False, True, []
            marker_key = enqueue.revision_key(wait)
            if marker_key in enqueue.queued_revision_keys(queue):
                return True, False, []
        except OSError:
            return False, True, []
        append_source_jobs(queue, records + [wait])
        wiki_selected_laya.request_compile(root, selected_route)
        cpath.append(bounded_failure('deferred', job, 'shared_refresh_queued'))
        return True, False, []
    cpath.append(bounded_failure(
        'retired' if state == 'retired' else 'deferred', job, state))
    # SessionStart rechecks cards held for branch lineage or ownership.
    return (True, False, []) if state in ('retired', 'source_reappeared',
                                          'held_branch', 'held_ownership') \
        else (False, True, [])


def process_job(root: Path, config: dict, compile_cfg: dict, job: dict, *,
                checkout=None) -> tuple[bool, bool, list[str]]:
    """Return (processed, preserve_job, verify_target_paths).

    ``checkout``: an optional bound checkout exposing ``capture()`` (a checkout
    capture dict) and ``matches(capture)``. With it, the single source read is
    bracketed by two checkout observations and the candidate carries the
    observed ``sourceFingerprints`` spec; a checkout that changed during the
    read keeps the job before any paid extraction. Without it nothing changes.

    The third element lists the cards this job handed to the verify queue
    (wiki_compile reports each one). main() collects them and gives the LIST — not
    just a count — to the piggybacked verify pass, because the pass must verify
    *these* cards rather than spend the enlarged budget on the oldest backlog.
    """
    # Never accept a queue-supplied processed receipt. This field is populated
    # only from the stable source bytes this invocation actually read.
    from memvane.wiki.card.api import card_sources_allowed
    if not card_sources_allowed(job, report=True):
        return False, True, []
    previous_revision = job.pop('_processedContentRevision', None)
    job.pop('_backfillSkipped', None)
    from memvane.wiki.workspace import api as wiki_selected_laya
    selected_route = wiki_selected_laya.selected(root)
    cpath = candidate_log(root)
    if selected_route is not None:
        if job.get('selectedRoute') != wiki_selected_laya.route_identity(selected_route):
            cpath.append(bounded_failure('skipped', job,
                                               'selected_route_identity_changed'))
            return False, True, []
    elif 'selectedRoute' in job:
        cpath.append(bounded_failure('skipped', job,
                                           'selected_route_unavailable'))
        return False, True, []
    frozen = _FROZEN_WORK.get()
    continuing = frozen is not None and frozen.has_answer
    if job.get('initialBackfill') is not None and not continuing:
        from memvane.wiki.intake import api as laya_wiki_backfill
        if laya_wiki_backfill.settled_job(selected_route, job):
            cpath.append(bounded_failure('skipped', job, 'initial_backfill_already_settled'))
            return True, False, []
    raw_source = job.get("source")
    source = raw_source if isinstance(raw_source, dict) else {}
    rel = source.get("path")
    if not isinstance(rel, str) or not rel:
        cpath.append(bounded_failure("extractor_failed", job, "missing_source_path"))
        return True, False, []
    src = (root / rel).resolve()
    try:
        src.relative_to(root)
    except ValueError:
        cpath.append(bounded_failure("extractor_failed", job, "unsafe_source_path"))
        return True, False, []
    if not source_text.is_source_text(src.name):
        cpath.append(bounded_failure("extractor_failed", job, "invalid_source_scope"))
        return True, False, []
    if is_hidden_source_path(rel):
        cpath.append(bounded_failure("extractor_failed", job, "invalid_source_scope"))
        return True, False, []
    if not card_sources_allowed({'path': rel}, report=True):
        return False, True, []
    skip_paths = qmd_config.generation_skip_paths(config, selected_route)
    if skip_paths is not None:
        from memvane.settings.api import excluded_source
        if excluded_source(rel, skip_paths):
            cpath.append(bounded_failure('skipped', job, 'source_folder_excluded'))
            return True, False, []
    selected = select_collections([str(src)], str(root), config) or {}
    collection = source.get("collection", "")
    if not collection or collection not in selected:
        cpath.append(bounded_failure("extractor_failed", job, "invalid_source_scope"))
        return True, False, []
    # enqueue와 **같은 판정**이어야 한다(config.COMPILE_SOURCE_ROLES) — 갈리면 큐에는
    # 들어가는데 worker가 매번 invalid_source_scope로 버리는 무한 왕복이 된다.
    # role `source`는 인덱싱되지 않을 뿐 compile 입력으로는 정상이다.
    roles = qmd_config.role_map(config)
    if qmd_config.collection_role(roles, collection) not in settings_types.COMPILE_SOURCE_ROLES:
        cpath.append(bounded_failure("extractor_failed", job, "invalid_source_scope"))
        return True, False, []
    if job.get('sourceDelete') is True:
        return _retire_source_for_job(root, config, job, selected_route, collection, rel, cpath)
    checkout_capture = None
    if checkout is not None:
        try:
            checkout_capture = checkout.capture()
        except (OSError, RuntimeError, ValueError):
            # Unobservable checkout: no spec can bind this read. Keep the job
            # for a later pass instead of compiling without provenance.
            cpath.append(bounded_failure("deferred", job, "checkout_unavailable"))
            return False, True, []
    # Bind the ledger's latest unresolved event immediately before the stable
    # source capture.  A queue token is only transport metadata and may be stale
    # after a crash/replay; it never decides which edit this compile resolves.
    receipt = job.get("pendingRefresh")
    event_id = receipt.get("eventId") if isinstance(receipt, dict) else None
    bound_pending = wiki_freshness.latest_unresolved_pending(root, rel, event_id=event_id)
    stable_source = wiki_freshness.snapshot_bytes(src)
    observed_ns = time.time_ns()
    if stable_source is None:
        cpath.append(bounded_failure("extractor_failed", job, "source_unreadable"))
        return True, False, []
    revision_snapshot, source_bytes = stable_source
    source_revision = {
        "kind": "file",
        "path": rel,
        "collection": source.get("collection", ""),
        **revision_snapshot,
    }
    fingerprint_spec = None
    if checkout_capture is not None:
        # Same read as `sourceRevisions`: frontmatter and memvane-db provenance
        # describe one byte image. Settled before any paid extractor call.
        try:
            fingerprint_spec = source_fingerprints(
                root, checkout, checkout_capture, [source_revision], observed_ns)
        except CheckoutChanged:
            cpath.append(bounded_failure("deferred", job, "checkout_changed_during_read"))
            return False, True, []
        except (OSError, RuntimeError, ValueError):
            cpath.append(bounded_failure("deferred", job, "checkout_unavailable"))
            return False, True, []
    if (isinstance(previous_revision, str) and re.fullmatch(r'[a-f0-9]{64}', previous_revision)
            and previous_revision != source_revision['sha256']):
        job.pop('partialCompile', None)
    job['_processedContentRevision'] = source_revision['sha256']
    if (job.get('initialBackfill') is not None
            and job.get('contentRevision') != source_revision['sha256']):
        cpath.append(bounded_failure('skipped', job, 'initial_backfill_source_changed'))
        job['_backfillSkipped'] = True
        return True, False, []
    if frozen is not None and frozen.revision != source_revision['sha256']:
        # A superseding unmarked edit has no authority to resume the old answer.
        frozen = None
        continuing = False
    capacity_queue = None
    if selected_route is not None and job.get('initialBackfill') is None:
        compile_dir = qmd_config.compile_dir(root)
        if compile_dir is not None:
            capacity_queue = compile_dir / Path(DEFAULT_SOURCE_QUEUE).name
            if compile_dir.is_dir():
                frozen = backfill_work.CapacityWork.open(capacity_queue, job, source_revision, resume_only=True)
            continuing = frozen is not None
    max_chars = int(compile_cfg.get("maxSourceChars", 12000) or 12000)
    bounded = decode_source_bounded(source_bytes, max_chars)
    if bounded is None:
        cpath.append(bounded_failure("extractor_failed", job, "source_unreadable"))
        return True, False, []
    content, source_truncated = bounded
    # Cost guard, checked BEFORE any extractor spawn: this exact source content already
    # produced a card the verifier could not adjudicate and that was deleted. Retrying
    # would reproduce the verdict and re-bill the user. Edit the source and the hash
    # changes, so the source is compiled again on its own.
    if selected_route is not None and not continuing:
        prune = _prune_source_outcome(root, selected_route, source_revision, job, cpath)
        if prune is not None:
            return prune
    if not continuing and verify_suppression_hash(root, compile_cfg, rel) == wiki_verify.source_body_hash(content):
        cpath.append(bounded_failure("skipped", job, "verify_inconclusive_suppressed"))
        return True, False, []
    if selected_route is not None and not continuing:
        reuse = proof_progress.reuse_source_revision(root, config, job, source_revision, selected_route,
                                      bound_pending, cpath)
        if reuse is not None:
            return reuse
    if selected_route is not None and _capacity_deferred(selected_route, source_revision, job, cpath):
        return False, True, []

    extractor = compile_cfg.get("extractor") if isinstance(compile_cfg.get("extractor"), dict) else {}
    # 폴백은 settings_types.DEFAULT_CONFIG["compile"]["extractor"]["timeout"]와 같아야 한다.
    _default_timeout = settings_types.DEFAULT_CONFIG["compile"]["extractor"]["timeout"]
    timeout = int(extractor.get("timeout", _default_timeout) or _default_timeout)
    engine = frozen.state['engine'] if continuing else job.get("engine", settings_types.UNKNOWN_ENGINE)
    engines = generation_engine_order(engine)
    prior_attempts = []
    receipt = job.get('_fallbackAttempts')
    if len(engines) > 1 and receipt is not None:
        expected_source = {'path': rel, 'collection': source.get('collection', '')}
        if (not isinstance(receipt, dict) or set(receipt) !=
                {'source', 'revision', 'selectedRoute', 'engines'}
                or receipt['source'] != expected_source
                or receipt['selectedRoute'] != job.get('selectedRoute')
                or not isinstance(receipt['revision'], str)
                or re.fullmatch(r'[a-f0-9]{64}', receipt['revision']) is None
                or not isinstance(receipt['engines'], list)
                or any(not isinstance(item, str) or item not in engines for item in receipt['engines'])
                or len(set(receipt['engines'])) != len(receipt['engines'])
                or receipt['engines'] != sorted(receipt['engines'], key=engines.index)):
            cpath.append(bounded_failure('skipped', job, 'invalid_fallback_attempt_receipt'))
            job['_backfillSkipped'] = True
            return True, False, []
        if receipt['revision'] == source_revision['sha256']:
            prior_attempts = list(receipt['engines'])
        else:
            job.pop('_fallbackAttempts', None)  # New bytes are a new extraction cycle.
    available = [(name, resolve_extractor_argv(compile_cfg, name)) for name in engines]
    if not continuing and len(engines) == 1 and available[0][1] is None:
        cpath.append(bounded_failure("needs_extractor", job, "missing_extractor"))
        return (False, True, []) if selected_route is not None else (True, False, [])
    if not continuing and cooldown_active(root):
        cpath.append(bounded_failure("needs_extractor", job, "cooldown_active"))
        return False, True, []

    wiki_root = (root / config.get("wikiPath", settings_types.WIKI_REL)).resolve()
    wiki_ctx = orientation(root, wiki_root, config, selected_route)
    # topK·similarPageMaxChars는 설정이 아니라 상수다(settings types) — daemon score가 순위
    # 기반이라 사용자가 조정할 의미가 없었다.
    similar_pages = gather_similar_pages(
        root, wiki_root, config, compile_cfg, content,
        settings_types.DEDUP_TOP_K,
        settings_types.DEDUP_SIMILAR_PAGE_MAX_CHARS,
    )
    if similar_pages:
        wiki_ctx["similarPages"] = similar_pages
    payload = {
        "cwd": str(root),
        "engine": job.get("engine", settings_types.UNKNOWN_ENGINE),
        "trigger": job.get("trigger", "post_tool_source"),
        "source": {
            "kind": "file",
            "path": rel,
            "collection": source.get("collection", ""),
            "content": content,
            "truncated": source_truncated,
        },
        "wiki": wiki_ctx,
        # Prompt states the same line budget the lint enforces, so a verbatim-heavy
        # summary does not overshoot into too_many_lines.
        "maxLines": int(compile_cfg.get("maxAutoPageLines", 120) or 120),
        # The selector body budget the writer enforces (wiki_card_budget).
        "cardBudget": card_prompt_budget(),
        "_qmd": {"reasoningEffort": {
            "requested": qmd_config.resolve_reasoning_effort(compile_cfg, engine, "generation"),
        }},
    }
    extracted, reason, returncode = None, 'missing_extractor', 127
    attempts = list(prior_attempts)
    for attempt_engine, attempt_argv in available:
        cached = continuing and attempt_engine == frozen.state['engine']
        if not cached and (attempt_argv is None or attempt_engine in prior_attempts):
            continue
        budget = _EXTRACTOR_BUDGET.get()
        if continuing and not cached:
            continue
        if budget is not None and not cached:
            if budget['remaining'] <= 0:
                budget['deferred'] = True
                if len(engines) > 1:
                    job['_fallbackAttempts'] = {
                        'source': {'path': rel, 'collection': source.get('collection', '')},
                        'revision': source_revision['sha256'], 'selectedRoute': job.get('selectedRoute'),
                        'engines': attempts,
                    }
                cpath.append(bounded_failure('deferred', job, 'extractor_budget_deferred'))
                return False, True, []
            budget['remaining'] -= 1
        # Use the actual extraction as the trial. No extra paid health prompt,
        # no repeated host in this bounded fallback cycle.
        attempt_payload = {**payload, 'engine': attempt_engine, '_qmd': {'reasoningEffort': {
            'requested': qmd_config.resolve_reasoning_effort(compile_cfg, attempt_engine, 'generation'),
            'capabilityDeclared': attempt_argv == _builtin_adapter_argv(attempt_engine),
        }}}
        if cached:
            extracted, reason, returncode = frozen.answer(), None, 0
        else:
            extracted, reason, returncode = run_extractor(attempt_argv, attempt_payload, timeout, root)
        attempts.append(attempt_engine)
        if len(engines) > 1 and reason == 'resource_deferred':
            job['_fallbackAttempts'] = {
                'source': {'path': rel, 'collection': source.get('collection', '')},
                'revision': source_revision['sha256'], 'selectedRoute': job.get('selectedRoute'),
                'engines': attempts[:-1],  # This host deferred; retry it rather than exhaust it.
            }
        wiki_selected_laya.recheck(selected_route)
        freshness, _ = wiki_freshness.compare_revision(src, source_revision)
        if reason == 'resource_deferred' or freshness != wiki_markers.FRESH:
            break
        if reason is None and (not isinstance(extracted, dict) or
                               not isinstance(extracted.get('candidates'), list)):
            reason = 'missing_candidates'
        if reason is None:
            engine, argv, payload = attempt_engine, attempt_argv, attempt_payload
            # The source intent may have been unknown, but card/verify producer
            # identity is the CLI that actually returned the valid candidates.
            job['engine'] = engine
            job.pop('_fallbackAttempts', None)
            break
    if len(engines) > 1:
        cpath.append({**bounded_failure('extractor_attempts', job,
                     'selected' if reason is None else 'unknown_host_attempts'),
                     'attemptedEngines': attempts, 'selectedEngine': engine if reason is None else None})
    if reason == "resource_deferred":
        return False, True, []  # retain job; no failure cooldown or provider fallback
    freshness, _ = wiki_freshness.compare_revision(src, source_revision)
    if freshness != wiki_markers.FRESH:
        cpath.append(bounded_failure(
            "extractor_failed", job, "source_changed_during_extract"))
        return False, True, []
    if len(engines) > 1 and reason is not None:
        cpath.append(bounded_failure('skipped', job, 'unknown_host_exhausted'))
        job['_backfillSkipped'] = True
        return True, False, []
    if returncode == 127:
        cpath.append(bounded_failure("needs_extractor", job, "extractor_unavailable"))
        return False, True, []  # CLI absent: preserve for when it's installed
    if reason:
        cpath.append(bounded_failure("extractor_failed", job, reason))
        if reason in ("invalid_extractor_json", "missing_candidates"):
            job['_backfillSkipped'] = True
            return True, False, []  # permanent: drop
        cooldown_seconds = int(extractor.get("cooldownSeconds", 600) or 600)
        if not set_cooldown(root, cooldown_seconds):
            # Working-rules 1: without the pause the next run re-bills the failing extractor.
            cpath.append({**bounded_failure("extractor_failed", job, reason), "cooldownWriteFailed": True})
        return False, True, []  # transient: cooldown + preserve

    candidates = extracted.get("candidates") if isinstance(extracted, dict) else None
    if not isinstance(candidates, list):
        cpath.append(bounded_failure("extractor_failed", job, "missing_candidates"))
        job['_backfillSkipped'] = True
        return True, False, []  # permanent: drop
    # **모델 출력 순회에 상한을 둔다.** `candidates` 길이는 extractor(모델)가 정하고 예전에는
    # 어디에도 슬라이스가 없었다. 카드 1장마다 write-time dedup judge(유료)가 붙고 각 카드가
    # verify 큐(유료)로 가므로, 상한이 없으면 **모델이 한 run의 과금 규모를 정한다**(실측: 큐
    # 5건인데 모델이 카드 40장 → 한 run 유료 호출 205회). 프롬프트의 "쪼개지 말라"는 요청이지
    # 한계가 아니다.
    #
    # 초과분은 **조용히 버리지 않고** 후보 레코드로 남긴다(제목만, 본문 없음). 잡을 큐에
    # 되돌리지는 않는다 — 재처리는 extractor를 다시 부르는 것이고 그것은 같은 소스에 대한
    # 이중 과금이다. 소스를 쪼개는 것이 올바른 해법이고 이 레코드가 그 신호다.
    max_cards = max(1, min(
        int(budget_of(compile_cfg).get("cardsPerSource", 10) or 10), settings_types.MAX_CARDS_PER_SOURCE
    ))
    if frozen is None and capacity_queue is not None and capacity.BUDGET in job:
        if qmd_config.compile_dir(root, create=True) != capacity_queue.parent:
            return False, True, []
        frozen = backfill_work.CapacityWork.open(capacity_queue, job, source_revision, resume_only=False)
    if frozen is not None:
        # Persist the complete answer before the first writer can change a card.
        extracted = frozen.prepare(extracted, engine)
        candidates = extracted['candidates']
    superseding = supersession.Outcomes(root, source_revision, candidates, max_cards)
    candidates = _bounded_candidates(candidates, max_cards, job, cpath)
    failed_compile = False
    secret_rejected = False
    accepted_candidate = False
    capacity_wait = False
    refresh_complete = bool(candidates)
    extracted_qmd = extracted.get("_qmd") if isinstance(extracted, dict) else None
    verify_targets: list[str] = []

    def compile_round(round_candidates: list, extracted_qmd, final_reason: str | None = None,
                      *, check: bool = False, own_rejects: bool = False
                      ) -> tuple[int, list[dict], list[str]]:
        """Compile one extractor answer; returns (written, budget refusals, outcomes).

        ``outcomes`` holds one writer outcome per candidate: ``written`` (created or
        updated), ``candidate``, ``merge-needed``, ``rejected``, ``split-required``,
        ... . ``final_reason`` set: the writer writes an over-budget card instead
        of holding it back (best effort after the one split attempt) and logs why.
        ``check``: only predict each outcome (``wiki_compile.py --check``); nothing
        is written. ``own_rejects``: the caller handles writer rejections (the
        split falls back to the original card) instead of the job's
        ``partialCompile`` retry.
        """
        nonlocal failed_compile, refresh_complete, capacity_wait, secret_rejected, accepted_candidate
        written = 0
        refused: list[dict] = []
        outcomes: list[str] = []
        for index, candidate in enumerate(round_candidates):
            if capacity_wait and not check:
                break
            if not isinstance(candidate, dict):
                outcomes.append("rejected")
                if not check:
                    refresh_complete = False
                continue
            original = json.loads(json.dumps(candidate, ensure_ascii=False))
            # The final pass is a worker-owned CLI flag; a candidate field never
            # requests it. Drop look-alike model fields from the card record.
            candidate.pop("budgetFinal", None)
            candidate.pop("budgetFinalReason", None)
            candidate.pop(capacity.BUDGET, None)
            if capacity.BUDGET in job:
                candidate[capacity.BUDGET] = job[capacity.BUDGET]
            # **검증 근거의 권위는 큐가 갖는다.** `candidate["sources"]`는 extractor(모델)
            # 출력이고, verifier(`wiki_verify_worker.load_sources`)는 목록 **앞에서**
            # `MAX_SOURCES`(3)개만 읽는다. 모델 목록을 앞에 두고 실제 소스를 뒤에 붙이던
            # 동안에는 모델이 decoy 3개를 내면 카드가 실제 원문 없이 검증되고
            # `verified`(= `recallVerifiedOnly` 기본값에서 인용 가능한 캐논)가 됐다
            # (재현: decoy `d1,d2,d3` + 실제 `real.md` → verifier가 읽은 것은 d1·d2·d3,
            # 실제 소스 미포함). `engine`/`trigger`를 setdefault → 대입으로 바꾼 것과 같은
            # 결이다 — 사실은 큐가 정하고 모델은 의견만 낸다.
            #
            # 같은 경로를 가리키는 모델 항목은 버린다(`collection`만 다른 중복도 포함).
            # 예전의 `file_source not in sources`는 dict 완전 일치라 `collection`이 다른
            # 중복을 남겨 같은 파일을 두 번 읽게 했다.
            file_source = {"kind": "file", "path": rel, "collection": source.get("collection", "")}
            raw_sources = candidate.get("sources")
            model_sources = raw_sources if isinstance(raw_sources, list) else []
            if job.get('forceRecompile') is True:
                # A deleted source can survive in the model's similar-page hints.
                # The survivor refresh is proved against this live source only;
                # never carry an obsolete model-suggested source into its card.
                model_sources = []
            candidate["sources"] = [file_source] + [
                item for item in model_sources if not is_same_file_source(item, rel)
            ]
            # 순서만으로도 밀려나지 않지만 그 보장이 **목록 순서**라는 암묵 계약에 걸려 있으면
            # 다음 편집에서 조용히 깨진다. 실제 소스를 별도 필드로 못박아 verifier가
            # `MAX_SOURCES`와 무관하게 반드시 읽게 한다(wiki_compile이 verify 잡으로 전달).
            candidate["authoritativeSources"] = [dict(file_source)]
            # Trusted provenance is worker-owned.  Never accept model-provided
            # revisions: the extractor only saw the bounded source body, while this
            # record was captured from the complete file before the extractor ran.
            candidate["sourceRevisions"] = [dict(source_revision)]
            if bound_pending is not None:
                candidate["sourceRefreshEventId"] = bound_pending["eventId"]
            # **모델 출력을 신뢰 판정에 쓰지 않는다.** candidate는 extractor(모델) 출력이므로
            # setdefault면 모델이 낸 값이 이긴다 — `engine`이 그렇게 위조되면 자기검증이
            # `verifiedMode: cross-engine`으로 승격된다(생성 엔진은 job이 정하는 사실이고 모델의
            # 의견이 아니다). 2단계에서 `triggers` raw 방출로 모델이 `status: verified`를 위조할
            # 수 있었던 것과 같은 클래스다. trigger도 큐 잡이 SSOT다.
            candidate["trigger"] = job.get("trigger", "post_tool_source")
            candidate["engine"] = job.get("engine", "")
            # Observed fingerprints are a worker fact like `engine`/`trigger`: the
            # model's field is always dropped and only this run's read is assigned.
            candidate.pop(SOURCE_FINGERPRINTS_KEY, None)
            if fingerprint_spec is not None:
                candidate[SOURCE_FINGERPRINTS_KEY] = json.loads(json.dumps(fingerprint_spec))
            candidate["_qmd"] = {
                "reasoningEffort": reasoning_effort_audit(
                    extracted_qmd.get("reasoningEffort") if isinstance(extracted_qmd, dict) else {},
                    payload["_qmd"]["reasoningEffort"].get("requested"),
                    capability_declared=payload["_qmd"]["reasoningEffort"].get("capabilityDeclared") is True,
                )
            }
            wiki_selected_laya.recheck(selected_route)
            if check:
                result = compile_candidate(root, candidate, check=True)
                outcomes.append(result.get("action") if isinstance(result, dict)
                                and isinstance(result.get("action"), str) else "rejected")
                continue
            result = superseding.note(_write_round_candidate(root, candidate, final_reason, frozen, index, original))
            action = result.get("action") if isinstance(result, dict) else None
            outcomes.append("written" if action in ("created", "updated")
                            else action if isinstance(action, str) else "rejected")
            if action == 'capacity-deferred':
                capacity_wait = True
                break
            if isinstance(result, dict) and result.get("action") == "split-required":
                # Over the card budget and not written yet: the one split
                # re-prompt below replaces it, or it is written as it is.
                refused.append({**{key: result.get(key) for key in
                                   ("title", "canonicalKey", "size", "reason")},
                                "_candidate": original})
                continue
            if (action == 'rejected' and isinstance(result.get('findings'), list)
                    and 'secret_like' in result['findings']):
                # The writer already rejected this answer. Reusing the same candidate cannot fix it.
                secret_rejected = True
                refresh_complete = False
                continue
            if not isinstance(result, dict) or result.get("action") in {"rejected", "conflict"}:
                if not own_rejects:
                    failed_compile = True
                    refresh_complete = False
                continue
            accepted_candidate |= action in ('created', 'updated', 'candidate', 'merge-needed')
            if result.get("action") not in {"created", "updated"}:
                refresh_complete = False
            returned_revisions = result.get("sourceRevisions")
            if (
                not isinstance(returned_revisions, list)
                or len(returned_revisions) != 1
                or not wiki_freshness.same_revision(returned_revisions[0], source_revision)
            ):
                refresh_complete = False
            if (
                bound_pending is not None
                and result.get("sourceRefreshEventId") != bound_pending.get("eventId")
            ):
                refresh_complete = False
            # wiki_compile은 verify 큐에 실제로 넣었을 때만 이 플래그를 준다(generated 카드 +
            # verify.enabled + 안전한 큐 경로). 카드 수를 세거나 큐 파일 줄 수를 재는 대신
            # 쓰는 쪽의 사실을 그대로 받는다 — 판정 조건을 여기 복제하면 어긋난다.
            # 경로까지 받는 이유: verify 예산을 늘린 목적이 "그 run의 카드를 그 run이 검수한다"
            # 이므로 어느 카드인지 알아야 한다(개수만으로는 FIFO가 backlog를 먼저 먹는다).
            if result.get("verifyQueued") is True and isinstance(result.get("targetPath"), str):
                verify_targets.append(result["targetPath"])
            if result.get("action") in {"created", "updated"}:
                written += 1
        return written, refused, outcomes

    _written, refused, _outcomes = compile_round(candidates, extracted_qmd)
    # Best effort: every refused card ends written. A hand-written section over
    # the budget is not something a smaller summary fixes, so it is written now.
    manual = [card for card in refused if card.get("reason") == "manual_section_over_budget"]
    splittable = [card for card in refused if card not in manual]
    if manual and not capacity_wait:
        compile_round([card["_candidate"] for card in manual], extracted_qmd,
                      final_reason="manual_section_over_budget")
    if splittable and not capacity_wait:
        # cardsPerSource covers both answers: the split gets only the slots
        # the first answer did not use for cards that reached the writer.
        used = len(candidates) - len(splittable)
        if not _split_over_budget(
                root, job, cpath, splittable, compile_round, extracted_qmd,
                payload=payload, argv=argv, timeout=timeout, src=src,
                source_revision=source_revision, selected_route=selected_route,
                rel=rel, max_cards=max(0, max_cards - used), work=frozen,
                allow_extraction=not continuing):
            return False, True, verify_targets
    if capacity_wait:
        job[capacity.HOLD] = True
        cpath.append(bounded_failure('deferred', job, capacity.NEAR))
        return False, True, verify_targets
    if failed_compile:
        cpath.append(bounded_failure("compile_failed", job, "writer_rejected"))
        # Kept for retry with a marker: a card from this run may get verified
        # before the retry, and the revision guard must not read that as done.
        job["partialCompile"] = True
        return False, True, verify_targets
    supersession.record_after(root, job, source_revision, selected_route, cpath, superseding, source_truncated)
    if secret_rejected:
        if not accepted_candidate:
            job['_backfillSkipped'] = True
        cpath.append(bounded_failure('skipped', job, 'writer_secret_rejected'))
    result = _finish_refresh(root, refresh_complete, bound_pending, source_revision, verify_targets)
    if (isinstance(frozen, backfill_work.CapacityWork) and not result[1]
            and _EXTRACTOR_BUDGET.get() is None):
        _prune_capacity_answers(root)
    return result


def _finish_refresh(root, refresh_complete, bound_pending, source_revision, verify_targets):
    """The finished job's result; a complete refresh first resolves its pending event."""
    if refresh_complete and bound_pending is not None:
        if not wiki_freshness.resolve_pending_refresh(
            root, bound_pending, source_revision, [source_revision],
            compiled_event_id=bound_pending["eventId"],
        ):
            return True, True, verify_targets
    return True, False, verify_targets


_SPLIT_NEVER_CLEAN = frozenset(('merge-needed', 'rejected', 'conflict'))


def _split_expected(compile_round, splittable: list[dict], extracted_qmd) -> str:
    """The single outcome every split part must reach: the original's own.

    ``--check`` on the originals; the over-budget hold does not run in a check,
    so this is what the original's final-pass write would reach.
    """
    originals = json.loads(json.dumps([card['_candidate'] for card in splittable],
                                      ensure_ascii=False))
    outcomes = compile_round(originals, extracted_qmd, check=True)[2]
    return outcomes[0] if outcomes and len(set(outcomes)) == 1 else 'written'


def _split_clean(outcomes: list[str], expected: str) -> bool:
    return bool(outcomes) and all(item == expected and item not in _SPLIT_NEVER_CLEAN
                                  for item in outcomes)


def _split_over_budget(root: Path, job: dict, cpath, splittable: list[dict],
                       compile_round, extracted_qmd, *, payload: dict, argv: list[str],
                       timeout: int, src: Path, source_revision: dict, selected_route,
                       rel: str, max_cards: int, work=None, allow_extraction=True) -> bool:
    """One split re-prompt for cards the writer held back as over budget; best effort.

    At most one more paid extraction, counted against the run's extractor budget,
    with only the ``cardsPerSource`` slots the first answer left (``max_cards``).
    The split is all or nothing so no content is lost: its parts are written (on
    the final pass, so a part still over the budget is written too and the writer
    logs ``wiki.card over_budget_written``) only when they all fit the slots and
    the writer predicts for every part the outcome it predicts for the original
    (``--check``; ``merge-needed``/``rejected``/``conflict`` never qualify). A
    If the parts do not qualify, or when the split cannot run
    (run budget exhausted, no slot left, extractor failure or
    ``resource_deferred``, empty answer), the original cards are written on the
    final pass with that reason. Nothing here is retried: the revision ends
    written. Returns False only when the source changed during the re-prompt; the
    caller keeps the job for the new revision.
    """
    from memvane.wiki.workspace import api as wiki_selected_laya
    written = parts = 0
    split_reason = None
    budget = _EXTRACTOR_BUDGET.get()
    cached_split = work.split_answer() if work is not None else None
    if max_cards <= 0:
        split_reason = 'cards_per_source_cap'
    elif cached_split is None and (not allow_extraction or (budget is not None and budget['remaining'] <= 0)):
        split_reason = 'extractor_budget_exhausted'
    else:
        if cached_split is None:
            if budget is not None:
                budget['remaining'] -= 1
            split_payload = {**payload, 'split': {'cards': [
                {k: v for k, v in card.items() if k != '_candidate'} for card in splittable[:20]]}}
            extracted, split_reason, _ = run_extractor(argv, split_payload, timeout, root)
        else:
            extracted, split_reason = cached_split
        wiki_selected_laya.recheck(selected_route)
        freshness, _ = wiki_freshness.compare_revision(src, source_revision)
        if freshness != wiki_markers.FRESH:
            cpath.append(bounded_failure(
                'extractor_failed', job, 'source_changed_during_extract'))
            return False
        if work is not None and cached_split is None:
            work.remember_split(extracted, split_reason)
        candidates = extracted.get('candidates') if isinstance(extracted, dict) else None
        if split_reason is None and not isinstance(candidates, list):
            split_reason = 'missing_candidates'
        elif split_reason is None and not candidates:
            split_reason = 'split_empty'
        if split_reason is None:
            parts = len(candidates)
            if parts > max_cards:
                # Writing a subset would drop topics; the original keeps them all.
                split_reason = 'split_exceeds_slots'
            else:
                expected = _split_expected(compile_round, splittable, extracted_qmd)
                predicted = compile_round(json.loads(json.dumps(candidates, ensure_ascii=False)),
                                          extracted.get('_qmd'), check=True)[2]
                if not _split_clean(predicted, expected):
                    split_reason = 'split_not_writable'
                else:
                    written, _, actual = compile_round(
                        candidates, extracted.get('_qmd'),
                        final_reason='split_part_over_budget', own_rejects=True)
                    if not _split_clean(actual, expected):
                        # A part ended otherwise than predicted (judge merge-needed,
                        # write failure): the original is written too, so no
                        # topic is lost.
                        split_reason = 'split_not_writable'
    if split_reason is not None:
        written_original, _, _ = compile_round([card['_candidate'] for card in splittable],
                                               extracted_qmd, final_reason=split_reason)
        written += written_original
        cpath.append({**bounded_failure('skipped', job, split_reason),
                             'splitParts': parts,
                             'writtenOriginals': [str(card.get('title') or '')[:120]
                                                  for card in splittable][:20]})
    emit_card_budget(root, 'split' if split_reason is None else 'split_unavailable',
                     bound=selected_route, path=rel, reason=split_reason,
                     requested=len(splittable), parts=parts, written=written)
    return True


# Ends of a job that tried nothing of the pending content (a backfill or delete row
# that won the dedup over the recover row): the event stays for the next recovery.
_NOT_AN_ATTEMPT = frozenset(('initial_backfill_already_settled', 'initial_backfill_source_changed',
                             'invalid_fallback_attempt_receipt', 'delete_proof_invalid', 'source_reappeared'))
# The reasons a settlement is recorded with. ``bounded_failure`` also reports reasons that
# do not say why the event ended (``cards_per_source_cap`` beside a finished write, an
# engine's ``selected``): those are recorded as ``not_refreshed``.
_SETTLING = frozenset(('not_refreshed', 'verify_inconclusive_suppressed', 'source_unreadable', 'invalid_source_scope',
                       'unsafe_source_path', 'missing_source_path', 'missing_extractor', 'missing_candidates',
                       'extractor_unavailable', 'writer_rejected', 'writer_secret_rejected', 'unknown_host_exhausted',
                       'source_folder_excluded', 'already_compiled_revision', 'awaiting_pending_verification',
                       'supersession_recorded', 'pruned_same_revision', 'source_proof_deadline_held'))


# A dropped job whose paid answer cannot be used: the same bytes would fail the same way.
_UNUSABLE_ANSWER = frozenset(('invalid_extractor_json', 'missing_candidates'))


def process_job_settled(root: Path, config: dict, compile_cfg: dict, job: dict, *,
                        checkout=None) -> tuple[bool, bool, list[str]]:
    """``process_job``, then settle the refresh event a finished job left unresolved.

    A job that is done and not kept (``True, False``) is never tried again from
    the queue. When the source's refresh event is still unresolved at that
    point (no card proves the revision: the writer wrote none, the content is
    suppressed, the source is unreadable, the extractor returned nothing), the
    attempt for that event and that content is recorded as over. Without the
    record the next worker pass recovers the event and repeats the same
    attempt, extractor call included, on every pass.
    """
    token = _LAST_REASON.set(None)
    attempt = supersession._ATTEMPT.set(None)
    previous_revision = job.get('_processedContentRevision')
    try:
        result = process_job(root, config, compile_cfg, job, checkout=checkout)
        if result[1] and job.get('partialCompile') is True and previous_revision is not None:
            # A deferral before the stable read still owes the previous partial extraction.
            job.setdefault('_processedContentRevision', previous_revision)
        reason = _LAST_REASON.get()
        if result[0] and not result[1] and reason in _UNUSABLE_ANSWER:
            supersession.record_failure(root, reason, candidate_log(root), job)
    finally:
        supersession._ATTEMPT.reset(attempt)
        _LAST_REASON.reset(token)
    if result[0] and not result[1] and reason not in _NOT_AN_ATTEMPT:
        raw_source = job.get("source")
        rel = raw_source.get("path") if isinstance(raw_source, dict) else None
        receipt = job.get("pendingRefresh")
        event_id = receipt.get("eventId") if isinstance(receipt, dict) else None
        pending = wiki_freshness.latest_unresolved_pending(root, rel, event_id=event_id) if isinstance(rel, str) and rel else None
        if pending is not None:
            from memvane.wiki.compile import refresh_settlement
            sha = job.get('_processedContentRevision')
            if not isinstance(sha, str):
                # The same reading as the check of the settlement: a path that leaves the root has no content.
                sha = refresh_settlement._current_sha(root, rel)
            # Ignored on failure (rule 3): the event only stays unsettled, the
            # next pass tries the source once more and writes the record again.
            refresh_settlement.settle(root, pending, sha, reason if reason in _SETTLING else 'not_refreshed')
    return result


def _unsettled_refreshes(root: Path, *, compact: bool = False) -> list[dict]:
    from memvane.wiki.compile import refresh_settlement
    return refresh_settlement.unsettled(root, wiki_freshness.unresolved_pending_refreshes(root, compact=compact))


def _settle_unrecoverable(root: Path, pending: dict) -> None:
    from memvane.wiki.compile import refresh_settlement
    rel = pending.get("sourcePath")
    if not isinstance(rel, str) or not rel or '..' in Path(rel).parts:
        return
    # Read as the settlement is checked (None outside the root), or it would never hold.
    refresh_settlement.settle(root, pending, refresh_settlement._current_sha(root, rel), 'not_a_compile_source')


def recover_pending_refreshes(root: Path, config: dict, queue: Path) -> int:
    """Reenqueue latest unresolved sources after either cross-file crash window.

    An event whose compile attempt is settled for the current source content
    is not recovered: recovering it repeats an attempt that already ended.
    """
    records = []
    from memvane.wiki.compile import refresh_settlement
    pending_events = _unsettled_refreshes(root, compact=True)
    public = refresh_settlement.queued_events(queue) if pending_events else set()
    for pending in pending_events:
        if (pending.get('sourcePath'), pending.get('eventId')) in public:
            continue
        from memvane.wiki.card.api import card_sources_allowed
        if not card_sources_allowed(pending):
            continue
        record = _source_record(
            pending.get("sourcePath"), str(root), str(root), config,
            pending.get("engine", settings_types.UNKNOWN_ENGINE),
        )
        if record is None:
            # No longer a compile source (collection or role changed, a denied or hidden
            # path): no job will ever try it. Settled for this content, so the worker is
            # not woken for it on every pass. Ignored on failure (rule 3): the next pass
            # finds it unsettled and writes the record again.
            _settle_unrecoverable(root, pending)
            continue
        # Recovery must not make the same unresolved event perpetually young on
        # every worker retry.  Its durable pending timestamp owns debounce age.
        record["ts"] = pending.get("ts")
        record["pendingRefresh"] = {
            "eventId": pending.get("eventId"),
            "ts": pending.get("ts"),
            "engine": pending.get("engine"),
        }
        records.append(record)
    try:
        append_source_jobs(queue, records)
    except OSError:
        return 0
    return len(records)


def _run_verify_pass(
    root: Path, config: dict, compile_cfg: dict, produced_targets: list[str] | None = None
) -> None:
    """Piggyback the auto-verify queue drain after compile work (fail-open).

    verify must never break the compile worker — errors are swallowed after
    leaving a ``compile.verify_pass`` event in the install event log (a systemic
    verify failure must not die silently); the verify queue keeps its own claim/requeue semantics inside
    run().

    `produced_targets` lists the cards THIS run enqueued. The list (not a count)
    is what lets the verify pass process those cards FIRST — a count only sized
    the budget, and the FIFO queue then spent it on the oldest backlog, so the
    run's own cards stayed `generated` and invisible to recall.
    """
    try:
        wiki_verify.run(root, config, compile_cfg, produced_targets=produced_targets or [])
        # After the reviews: superseded cards retire once their source's rewritten cards passed.
        supersession.settle(root)
    except Exception as exc:
        # Exception class and failing frame only; the message may name paths.
        from memvane.diagnostics import api as event_log
        frames = traceback.extract_tb(exc.__traceback__)[-1:]
        event_log.emit('compile.verify_pass', outcome='error', reason=type(exc).__name__,
                       where=(f"{os.path.basename(frames[0].filename)}:{frames[0].lineno}"
                              if frames else None),
                       diagnostic_id=_verify_diagnostic(root, exc))


def _verify_diagnostic(root: Path, exc: BaseException) -> str | None:
    """Opt-in detailed diagnostic of a swallowed verify exception, else None.

    Recorded only when a freshly selected compile route names the same install
    and journal state root this worker's event log is bound to; anything not
    provable (no binding, other install, lookup failure) records nothing. The
    exception stays swallowed and the verify outcome is unchanged either way.
    """
    try:
        from memvane.diagnostics import api as diagnostic_trace
        from memvane.settings.api import diagnostic_enabled
        from memvane.diagnostics import api as event_log
        from memvane.journal import api as laya_index_host_route
        bound = event_log.bound()
        if not isinstance(bound, dict) or bound.get('stateRoot') is None:
            return None
        route = laya_index_host_route.select_route(str(root), action='compile')
        if (event_log.state_root_for_decision(route) != Path(bound['stateRoot'])
                or event_log.install_of(route) is None
                or event_log.install_of(route) != bound.get('install')):
            return None
        return diagnostic_trace.capture(route, event='compile.verify_pass',
                                        reason=type(exc).__name__, exc=exc,
                                        consent=diagnostic_enabled)
    except Exception:  # noqa: BLE001 - a diagnostic never alters the outcome
        return None


COMPILE_RUN_LOCK = ct.COMPILE_RUN_LOCK
RUN_LOCK_BUSY_RETRY_SECS = 30


def try_run_lock(root: Path) -> int | None:
    """Project-wide non-blocking single flight for one compile run, else None.

    A PostToolUse both queues the selected `laya-compile` wake and kicks
    `backend_manager kick-wiki-compile`, and kicks from a subdirectory cwd use a
    different kick lock. Without this lock a second worker's
    `recover_pending_refreshes` re-enqueues an event the first worker is still
    extracting; the revision proof correctly fails closed under that pending
    event, so the same revision was paid for twice. The second worker exits
    before recovery and keeps every queue row. Kernel flock is released on
    crash, so a restart is never blocked by a dead owner.
    """
    return cp.try_compile_run_lock(root)


def _busy_report(root: Path, queue: Path) -> dict:
    """Busy result; asks the kick path for one retry only while work remains.

    The running owner claimed its snapshot before rows appended later, so a
    kick that loses the lock must not be the last wake for those rows. The
    durable `laya-compile` wake already retries from its own queue check.
    """
    try:
        from memvane.wiki.workspace import api as workspace
        waiting = bool(workspace.read_queue(queue))
    except Exception:
        waiting = True
    if not waiting:
        waiting = bool(_unsettled_refreshes(root))
    report = {"processed": 0, "remaining": 0, "busy": True}
    if waiting:
        report["wakeAfterSeconds"] = RUN_LOCK_BUSY_RETRY_SECS
    return report


def main():
    try:
        return _main()
    except ResourceDeferred as exc:
        if '--json' in sys.argv:
            from memvane.wiki.workspace import api as wiki_selected_laya
            print(json.dumps(wiki_selected_laya.deferred_result(exc), ensure_ascii=False))
        return 0


def _main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--flush-all", action="store_true")
    args = parser.parse_args()

    if os.environ.get("QMD_SANDBOX") or "--sandbox" in sys.argv:
        return 0
    found = qmd_config.find_project_config(args.cwd)
    root = Path(found["projectRoot"]).resolve()
    from memvane.wiki.workspace import api as wiki_selected_laya
    selected_route = wiki_selected_laya.selected(root)
    # Only a selected Laya route compiles; synthetic fixtures stand in for one.
    if selected_route is None and os.environ.get('QMD_SETUP_GUARD_FIXTURE') != '1':
        return 0
    config = found["config"]
    compile_cfg = config.get("compile") if isinstance(config.get("compile"), dict) else {}
    if config.get("indexing") is not True or not qmd_config.compile_active(compile_cfg):
        return 0
    try:
        run_lock = try_run_lock(root)
    except OSError:
        return 0  # unsafe lock path: keep the queue, never run unguarded
    if run_lock is None:
        if args.json:
            queue = qmd_config.ledger(root, ct.SOURCE_QUEUE)
            if queue is not None:
                print(json.dumps(_busy_report(root, queue), ensure_ascii=False))
        return 0
    try:
        try:
            locked_base = cp.validate_compile_run_lock(root, run_lock)
            # A move can finish between the first config/route lookup and
            # run-lock acquisition. Only a fresh selected proof and config
            # from the locked active folder may enter recovery or claim.
            found = qmd_config.find_project_config(args.cwd)
            if Path(found['projectRoot']).resolve() != root:
                return 0
            selected_route = wiki_selected_laya.selected(root)
            if selected_route is None and os.environ.get('QMD_SETUP_GUARD_FIXTURE') != '1':
                return 0
            config = found['config']
            compile_cfg = config.get('compile') if isinstance(config.get('compile'), dict) else {}
            if config.get('indexing') is not True or not qmd_config.compile_active(compile_cfg):
                return 0
            queue = _safe_queue_path(root, DEFAULT_SOURCE_QUEUE)
            if (queue is None or queue.parent != locked_base
                    or cp.validate_compile_run_lock(root, run_lock) != locked_base):
                return 0
        except ResourceDeferred:
            raise
        except (OSError, ValueError):
            return 0  # moved/unsafe authority: preserve all queued work
        if selected_route is not None:
            from memvane.diagnostics import api as event_log
            event_log.bind(decision=selected_route[0], host='worker')
        migrated = migrate_v1_state(root, config)
        if migrated is not True:
            # 1.x state stays until a pass can import it; nothing is claimed before. The
            # selected wake reads the backlog and keeps the project pending while 1.x files remain.
            if args.json:
                print(json.dumps({'processed': 0, 'remaining': 0, 'migration': migrated}, ensure_ascii=False))
            return 0
        reload_unreviewed_cards(root, config)
        return _main_locked(args, root, config, compile_cfg, queue, selected_route)
    finally:
        os.close(run_lock)


def migrate_v1_state(root: Path, config: dict):
    """Run the one-time 1.x cutover under the run lock; True once it is complete, else the failure name.

    The first pass of every project writes the marker, with or without 1.x files.

    The card and mutation locks keep every 1.1.4 writer out while the 1.x files and
    hidden wiki files are removed. A failure leaves the marker unset, so the next
    wake retries and no job is claimed from a half-migrated project.
    """
    from memvane.wiki.pipeline import api as pipeline
    wiki_root = (root / config.get('wikiPath', settings_types.WIKI_REL)).resolve()
    try:
        if pipeline.v1_migration_marked(root) and not pipeline.needs_v1_migration(root, wiki_root=wiki_root):
            return True
        with cp.card_write_lock(root), cp.mutation_lock(root):
            counts = pipeline.migrate_from_v1(root, wiki_root=wiki_root,
                                              reviews=wiki_verify.v1_reviews(root, config))
    except (OSError, ValueError, sqlite3.Error) as exc:
        return 'failed:' + type(exc).__name__
    # Log row only (working-rules 3): the marker, not this line, records the cutover.
    pipeline.audit_log(root, 'migration').append(counts)
    return True


def reload_unreviewed_cards(root: Path, config: dict):
    """The one-time review reload right after the cutover check (verify ``review_queue``).

    A failure leaves the marker unset, so a later pass reloads; compile continues either way.
    """
    from memvane.wiki.pipeline import api as pipeline
    try:
        counts = wiki_verify.reload_unreviewed(root, config)
    except (OSError, ValueError, sqlite3.Error) as exc:
        counts = {'reviewReloadFailed': type(exc).__name__}
    if counts is not None:
        # Log row only (working-rules 3): the marker, not this line, records the reload.
        pipeline.audit_log(root, 'migration').append({'reviewReload': counts})
    return counts


def _retention_pass(root: Path, config: dict, selected_route) -> dict:
    """Bounded ledger retention under the run lock (pipeline/retention.py).

    The report is deliberately not checked (working-rules 3): every step deletes in its own
    transaction, so a failure leaves the rows for the next pass and costs nothing else.
    """
    from memvane.wiki.pipeline import api as pipeline
    wiki_root = (root / config.get('wikiPath', settings_types.WIKI_REL)).resolve()
    collections = selected_route[0].get('collections', []) if selected_route is not None else []
    source_roots = [Path(item['sourceRoot']) for item in collections
                    if isinstance(item, dict) and item.get('role') != 'wiki'
                    and isinstance(item.get('sourceRoot'), str)]
    try:
        return pipeline.maintain(root, wiki_root=wiki_root, source_roots=source_roots)
    except (OSError, ValueError, sqlite3.Error):
        return {}


def _prune_capacity_answers(root):
    from memvane.wiki.compile import refresh_settlement
    from memvane.wiki.pipeline import api as pipeline
    try:
        with pipeline.open_pipeline(root) as store:
            store.prune_capacity_answers(lambda rel: refresh_settlement._current_sha(root, rel))
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        # Rule 3: the next settled source-queue pass can reap the orphan.
        pass


def _claim_frozen_work(queue, claimed, rows, frozen_items):
    jobs = {}
    for text, job in rows:
        if text not in frozen_items:
            continue
        item, resume_only = frozen_items[text]
        if resume_only and claimed.parent == queue.parent:
            continue
        work = backfill_work.FrozenWork.open(queue, text, job, item, resume_only=resume_only)
        if work is not None:
            jobs[text] = work
    return claimed, jobs


def _dedup_source_batch(rows, frozen_jobs):
    if not frozen_jobs:
        return dedup_jobs(rows)[0]
    # Each frozen occurrence keeps its original checkout, trigger and sibling binding.
    kept, _ = dedup_jobs([(text, job) for text, job in rows if text not in frozen_jobs])
    kept.extend((text, job) for text, job in rows if text in frozen_jobs)
    return kept


def _main_locked(args, root: Path, config: dict, compile_cfg: dict, queue: Path,
                 selected_route) -> int:
    recover_pending_refreshes(root, config, queue)
    _retention_pass(root, config, selected_route)

    from memvane.wiki.intake import api as laya_wiki_backfill
    try:
        claimed = claim_queue(queue, receipt_writer=laya_wiki_backfill.write_discard_receipt)
    except BlockingIOError:
        claimed = None
    rows = read_queue(claimed) if claimed is not None else None
    frozen_items = laya_wiki_backfill.reconcile_discards(selected_route, claimed_rows=rows) or {}
    if claimed is None or not rows:
        if rows is not None:
            rows.finish(queue, claimed, [])
        if selected_route is not None:
            _prune_capacity_answers(root)
        if claimed is not None or selected_route is not None:
            _run_verify_pass(root, config, compile_cfg)
        if args.json:
            print(json.dumps({"processed": 0, "remaining": 0}, ensure_ascii=False))
        return 0

    batch_cfg = compile_cfg.get("batch") if isinstance(compile_cfg.get("batch"), dict) else {}
    idle_seconds = int(batch_cfg.get("idleSeconds", 90) or 0)
    max_items = int(batch_cfg.get("maxItems", 5) or 1)

    original_rows = rows
    claimed, frozen_jobs = _claim_frozen_work(queue, claimed, rows, frozen_items)
    try:
        rows, preserved, stale = _partition_selected_jobs(rows, selected_route)
        # Log rows only (working-rules 3): a lost line never keeps or drops a job.
        for _, job in stale:
            candidate_log(root).append(bounded_failure('skipped', job, 'selected_route_identity_changed'))
    except Exception:
        # No job has run yet. Return the exact original lines on proof/audit
        # failure so repeated owner_busy does not look like worker crashes.
        original_rows.finish(queue, claimed, [raw for raw, _ in original_rows])
        raise
    stale_dropped = len(stale)
    stale_lines = [raw for raw, _ in stale]
    malformed = preserved + [raw for raw, job in rows if job is None]
    kept = _dedup_source_batch(rows, frozen_jobs)

    if not batch_ready(kept, idle_seconds, max_items, args.flush_all):
        # not ready: re-queue the deduped jobs (and malformed) and exit
        _commit_source_claim(queue, claimed, [raw for raw, _ in kept] + malformed,
                             selected_route, stale_lines=stale_lines, snapshot=original_rows)
        if selected_route is not None:
            _prune_capacity_answers(root)
        _run_verify_pass(root, config, compile_cfg)
        if args.json:
            print(json.dumps({
                "processed": 0,
                "completed": 0,
                "staleDropped": stale_dropped,
                "remaining": len(kept) + len(malformed),
                "wakeAfterSeconds": batch_wake_after_seconds(kept, idle_seconds, max_items, args.flush_all),
            }, ensure_ascii=False))
        return 0

    # per-run 상한. `maxItems`(처리 시작 조건)와 다르다 — 이것이 한 run에서 spawn하는
    # extractor 수의 실제 상한이다. 초과분은 requeue되어 다음 kick이 집어 가므로 조용히
    # 유실되지 않는다(core/sync.py의 큐 투입 상한과 같은 성질).
    # `MAX_COMPILE_PER_RUN` 클램프를 여기서도 적용한다: config가 정규화한 dict가 정상 경로지만
    # 이 함수는 raw compile_cfg를 받는 호출자(테스트·직접 호출)에도 노출돼 있고, 이 값은
    # 유료 호출 수를 정하므로 상한이 한 층에만 있으면 안 된다.
    max_per_run = max(1, min(
        int(budget_of(compile_cfg).get("extractorPerRun", 10) or 10), settings_types.MAX_COMPILE_PER_RUN
    ))
    rows = [(raw, job) for raw, job in kept]
    overflow = [raw for raw, _ in rows[max_per_run:]]
    rows = rows[:max_per_run]
    remaining = list(malformed) + overflow
    processed_count = 0
    completed_count = 0
    proof_moved = False
    attempt_budget = {'remaining': max_per_run}
    verify_targets: list[str] = []
    try:
        for idx, (raw_line, job) in enumerate(rows):
            had_proof_retry = '_sourceProofRetry' in job
            had_capacity_hold = capacity.HOLD in job
            proof_before = proof_progress.count(job.get('_sourceProofRetry'))
            try:
                frozen = frozen_jobs.get(raw_line)
                frozen_token = _FROZEN_WORK.set(frozen)
                budget_token = _EXTRACTOR_BUDGET.set(attempt_budget)
                try:
                    from memvane.wiki.workspace import api as wiki_selected_laya
                    try:
                        checkout = wiki_selected_laya.schema3_checkout(selected_route)
                    except (OSError, RuntimeError, ValueError, sqlite3.Error):
                        candidate_log(root).append(bounded_failure('deferred', job, 'checkout_unavailable'))
                        processed, preserve, queued = False, True, []
                    else:
                        processed, preserve, queued = process_job_settled(
                            root, config, compile_cfg, job, checkout=checkout)
                finally:
                    _EXTRACTOR_BUDGET.reset(budget_token)
                    _FROZEN_WORK.reset(frozen_token)
                if processed and not preserve:
                    from memvane.wiki.intake import api as laya_wiki_backfill
                    laya_wiki_backfill.settle_job(selected_route, job)
                    if frozen is not None:
                        frozen.settled()
                    completed_count += 1
            except Exception:
                remaining.append(raw_line)
                remaining.extend(line for line, _ in rows[idx + 1:])
                raise
            if processed:
                processed_count += 1
            verify_targets.extend(queued)
            if preserve:
                job.pop(capacity.BUDGET, None)
                proof_moved |= proof_progress.count(job.get('_sourceProofRetry')) > proof_before
                if raw_line in frozen_jobs:
                    job['engine'] = frozen_jobs[raw_line].binding['sourceJob'].get('engine')
                remaining.append(json.dumps(job, ensure_ascii=False)
                                 if job.get("partialCompile") is True or '_fallbackAttempts' in job
                                 or had_proof_retry or '_sourceProofRetry' in job
                                 or had_capacity_hold or capacity.HOLD in job
                                 else raw_line)
    finally:
        _commit_source_claim(queue, claimed, remaining, selected_route,
                             stale_lines=stale_lines, snapshot=original_rows)
    if selected_route is not None:
        _prune_capacity_answers(root)
    _run_verify_pass(root, config, compile_cfg, produced_targets=verify_targets)
    if attempt_budget.get('deferred') and remaining and selected_route is not None:
        # Re-offer the existing kind for extractor-budget continuation. Whether the
        # pass made progress is the selected execution's count of what is left
        # (rows and unsettled refresh events), not anything reported here.
        from memvane.wiki.workspace import api as wiki_selected_laya
        wiki_selected_laya.request_compile(root, selected_route)
    if args.json:
        print(json.dumps({
            "processed": processed_count,
            "completed": completed_count,
            "staleDropped": stale_dropped,
            "remaining": len(remaining),
            "deferred": len(overflow),
            "verifyQueued": len(verify_targets),
            **({'proofCursorAdvanced': True} if proof_moved else {}),
            **({'budgetDeferred': True} if attempt_budget.get('deferred') else {}),
        }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
