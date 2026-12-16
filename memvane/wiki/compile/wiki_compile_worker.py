#!/usr/bin/env python3
"""Drain source markdown compile queue and delegate compact candidates to wiki_compile.py.

Worker is silent by default because it can run from host hooks. It never stores
source markdown in queue/failure records.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial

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
from datetime import datetime, timezone
from pathlib import Path
from memvane.kernel.paths import now_iso
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.wiki.workspace import api as cp, types as ct
from memvane.wiki.engines import api as engines_api
from memvane.wiki.engines.api import (
    reasoning_effort_audit, resolve_extractor_argv, budget_of, decode_source_bounded)
from memvane.settings import api as qmd_config, types as settings_types
from memvane.kernel import cooldown as qmd_cooldown
from memvane.settings import api as source_text
from memvane.wiki.intake.api import append_source_jobs, coalesce_claimed_jobs as dedup_jobs
from memvane.wiki.intake.api import source_record as _source_record
from memvane.wiki.workspace.api import (queue_lock_path as _queue_lock_path, safe_queue_path as _safe_queue_path,
                                        read_queue, claim_queue,
                                        parse_ts as _parse_ts)
from memvane.wiki.compile import backfill_work, capacity, job_extraction, proof_progress, supersession, wiki_compile as wc
from memvane.wiki.compile import source_result
from memvane.wiki.verify import api as wiki_verify
from memvane.wiki.compile.job_source import (SOURCE_FINGERPRINTS_KEY, bind_candidate_source, capture_current_source,
                                            regeneration_candidates,
                                            reject_regeneration, validate_source)
from memvane.wiki.compile.job_source import source_fingerprints as source_fingerprints
from memvane.learning.api import card_prompt_budget
from memvane.wiki.card import api as wiki_freshness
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




















_WRITER_REASONS = (
    'unsafe_managed_path', 'pipeline_migration_pending', 'card_write_lock_unavailable',
    'source_folder_excluded', 'target_source_folder_excluded', 'unsafe_compile_path',
    'pending_refresh_unknown', 'history_row_incompatible', 'replacement_render_failed',
)
_WRITER_FINDINGS = (
    'missing_title', 'missing_summary', 'unsafe_target_path', 'transcript_like',
    'secret_like', 'too_many_lines',
)


def _log_writer_failure(result, returncode):
    from memvane.diagnostics import api as diagnostics

    result = result if isinstance(result, dict) else {}
    raw_findings = result.get('findings')
    findings = []
    if isinstance(raw_findings, list):
        findings = [code for code in _WRITER_FINDINGS if code in raw_findings]
    reason = result.get('reason')
    if reason not in _WRITER_REASONS:
        reason = next(iter(findings), None)
    if reason is None:
        reason = 'writer_process_failed' if returncode else {
            'rejected': 'writer_rejected', 'conflict': 'writer_conflict',
            'write-failed': 'writer_write_failed', 'deferred': 'writer_deferred',
        }.get(str(result.get('action')), 'writer_result_invalid')
    diagnostics.emit('wiki.compile.write', outcome='failed', reason=reason,
                     findings=findings or None, writerExitCode=returncode)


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
    sibling = candidate.get('_compileSibling')
    if not check and isinstance(sibling, str):
        argv += ['--compile-sibling', sibling]
    proc = subprocess.run(
        argv,
        input=json.dumps(candidate, ensure_ascii=False),
        text=True,
        capture_output=True,
        shell=False,
    )
    try:
        parsed = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        parsed = None
    structured_failure = (
        proc.returncode == 1
        and isinstance(parsed, dict)
        and parsed.get('action') in ('rejected', 'deferred', 'write-failed', 'conflict')
    )
    valid = (not proc.returncode and isinstance(parsed, dict)) or structured_failure
    if not check and (not valid or parsed.get('action') in (None, 'rejected', 'conflict', 'write-failed', 'deferred')):
        _log_writer_failure(parsed, proc.returncode)
    return parsed if valid else None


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


def _configured_generation_engine(job, frozen, continuing):
    if continuing:
        return frozen.state['engine']
    cli = engines_api.extractor_settings()["phaseClis"]["generation"]
    return job.get("engine", settings_types.UNKNOWN_ENGINE) if cli == "host" else cli


def compile_provider_engines(compile_cfg, job):
    """Eligible provider engines for a queued source or refresh event."""
    if job.get('sourceDelete') is True:
        return ()
    ordered = generation_engine_order(_configured_generation_engine(job, None, False))
    receipt = job.get('_fallbackAttempts')
    prior = receipt.get('engines', ()) if isinstance(receipt, dict) else ()
    return tuple(engine for engine in ordered if engine not in prior and resolve_extractor_argv(compile_cfg, engine))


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
        if frozen is not None and (ticket := frozen.writer_ticket(key)) is not None:
            candidate['_compileSibling'] = ticket
        if final_reason is None:
            return compile_candidate(root, candidate)
        return compile_candidate(root, candidate, final_reason=final_reason)

    if frozen is None:
        return write()
    identity = [index, final_reason, original]
    if isinstance(frozen, backfill_work.CompileWork):
        identity.insert(0, frozen.state.get('imageDigest'))
    elif isinstance(frozen, backfill_work.CapacityWork):
        # A revision-scoped answer serves later jobs; each refresh event needs its own write.
        identity.append(candidate.get('sourceRefreshEventId'))
    key = backfill_work.digest(backfill_work.canonical_json_bytes(identity))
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
        wait = {**job, 'sharedEnqueued': True, 'ts': now_iso()}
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


def _extract_for_job(root, config, compile_cfg, job, target, source_revision, selected_route,
                     content, source_truncated, *, frozen, continuing, record):
    """Prepare the prompt and route it through the source's extraction attempts."""
    extractor = compile_cfg.get("extractor") if isinstance(compile_cfg.get("extractor"), dict) else {}
    # 폴백은 settings_types.DEFAULT_CONFIG["compile"]["extractor"]["timeout"]와 같아야 한다.
    _default_timeout = settings_types.DEFAULT_CONFIG["compile"]["extractor"]["timeout"]
    timeout = int(extractor.get("timeout", _default_timeout) or _default_timeout)
    if isinstance(frozen, backfill_work.CompileWork) and frozen.state.get('rejected'):
        engine = frozen.state['engine']
    else:
        engine = _configured_generation_engine(job, frozen, continuing)
    engines = generation_engine_order(engine)
    recovery = source_result.RECOVERY.get()
    engine, engines = source_result.recovery_engines(recovery, engine, engines)
    prior_attempts = job_extraction.fallback_attempts(job, target, source_revision, engines)
    if prior_attempts is None:
        record('skipped', 'invalid_fallback_attempt_receipt')
        job['_backfillSkipped'] = True
        return True, False, []
    available = [(name, resolve_extractor_argv(compile_cfg, name)) for name in engines]
    if not continuing and len(engines) == 1 and available[0][1] is None:
        record("needs_extractor", "missing_extractor")
        return (False, True, []) if selected_route is not None else (True, False, [])
    if not continuing and cooldown_active(root):
        record("needs_extractor", "cooldown_active")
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
    if recovery is not None and len(recovery.targets) > 1:
        wiki_ctx['policyRecoveryTargets'] = list(recovery.targets)
    payload = {
        "cwd": str(root),
        "engine": job.get("engine", settings_types.UNKNOWN_ENGINE),
        "trigger": job.get("trigger", "post_tool_source"),
        "source": {
            "kind": "file",
            "path": target.relative_path,
            "collection": target.collection,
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
    plan = job_extraction.ExtractionPlan(engine, payload, available, prior_attempts, timeout, extractor)
    return job_extraction.extract(
        root, compile_cfg, job, target, source_revision, selected_route, plan,
        continuing=continuing, work=frozen, get_budget=_EXTRACTOR_BUDGET.get,
        run_extractor=run_extractor, set_cooldown=set_cooldown, record=record)


def _discard_blocks_source(root: Path, revision, target=None) -> bool:
    """An unresolved discard blocks its own producing source and target."""
    from memvane.wiki.pipeline import api as pipeline

    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            return store.discard_blocks_source(revision, target)
    except (OSError, ValueError, sqlite3.Error):
        return False


def _pre_extract_deferral(root: Path, selected_route, source_revision: dict, job: dict, cpath) -> bool:
    if _discard_blocks_source(root, source_revision, job.get('targetPath')):
        cpath.append(bounded_failure('deferred', job, 'discard_intent_pending'))
        return True
    if selected_route is not None and _capacity_deferred(selected_route, source_revision, job, cpath):
        return True
    return False


def _job_route_matches(job, selected_route, cpath):
    from memvane.wiki.workspace import api as wiki_selected_laya
    if selected_route is not None:
        if job.get('selectedRoute') != wiki_selected_laya.route_identity(selected_route):
            cpath.append(bounded_failure('skipped', job,
                                               'selected_route_identity_changed'))
            return False
    elif 'selectedRoute' in job:
        cpath.append(bounded_failure('skipped', job,
                                           'selected_route_unavailable'))
        return False
    return True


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
    if not _job_route_matches(job, selected_route, cpath):
        return False, True, []
    frozen = _FROZEN_WORK.get()
    continuing = frozen is not None and frozen.has_answer
    if job.get('initialBackfill') is not None and not continuing:
        from memvane.wiki.intake import api as laya_wiki_backfill
        if laya_wiki_backfill.settled_job(selected_route, job):
            cpath.append(bounded_failure('skipped', job, 'initial_backfill_already_settled'))
            return True, False, []

    def record(action: str, reason: str, **details):
        cpath.append({**bounded_failure(action, job, reason), **details})

    target = validate_source(root, config, job, selected_route, record)
    if isinstance(target, tuple):
        return target
    rel = target.relative_path
    collection = target.collection
    if job.get('sourceDelete') is True:
        return _retire_source_for_job(root, config, job, selected_route, collection, rel, cpath)
    observed = capture_current_source(root, config, job, target, checkout, record,
                                      source_job_id=job_extraction.SOURCE_JOB_ID.get(),
                                      claim_token=job_extraction.SOURCE_CLAIM.get())
    if isinstance(observed, tuple):
        return observed
    bound_pending = observed.pending_refresh
    source_revision = observed.revision
    source_bytes = observed.source_bytes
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
    claim = job_extraction.SOURCE_JOB_ID.get(), job_extraction.SOURCE_CLAIM.get()
    if selected_route is not None and job.get('initialBackfill') is None:
        compile_dir = qmd_config.compile_dir(root)
        if compile_dir is not None:
            capacity_queue = compile_dir / Path(DEFAULT_SOURCE_QUEUE).name
            if compile_dir.is_dir():
                frozen = backfill_work.CapacityWork.open(capacity_queue, job, source_revision, resume_only=True,
                                                        source_claim=claim if all(claim) else None)
            continuing = frozen is not None
    max_chars = int(compile_cfg.get("maxSourceChars", 12000) or 12000)
    bounded = decode_source_bounded(source_bytes, max_chars)
    if bounded is None:
        cpath.append(bounded_failure("extractor_failed", job, "source_unreadable"))
        return True, False, []
    content, source_truncated = bounded
    frozen = backfill_work.open_compile_work(root, job, source_revision, claim, frozen)
    continuing = frozen is not None and frozen.has_answer
    admitted = continuing or (frozen is not None and frozen.state.get('rejected'))
    if backfill_work.terminal_source_work(frozen, job, record):
        # An owner that stopped after the terminal checkpoint records the receipt it owed.
        source_result.writer_terminal(root, job, observed, frozen.state['terminalReason'],
                                      job_extraction.SOURCE_JOB_ID.get())
        return True, False, []
    # Cost guard, checked BEFORE any extractor spawn: this exact source content already
    # produced a card the verifier could not adjudicate and that was deleted. Retrying
    # would reproduce the verdict and re-bill the user. Edit the source and the hash
    # changes, so the source is compiled again on its own.
    if selected_route is not None and not admitted:
        prune = _prune_source_outcome(root, selected_route, source_revision, job, cpath)
        if prune is not None:
            return prune
    if not admitted and verify_suppression_hash(root, compile_cfg, rel) == wiki_verify.source_body_hash(content):
        cpath.append(bounded_failure("skipped", job, "verify_inconclusive_suppressed"))
        return True, False, []
    finished, recovery, guard = source_result.admit_job(
        root, config, job, observed, selected_route, claim, cpath, admitted=admitted,
        held=frozen.state.get('policyRecovery') if isinstance(frozen, backfill_work.CompileWork) else None)
    if finished is not None:
        return finished
    if selected_route is not None and not admitted and recovery is None:
        reuse = proof_progress.reuse_source_revision(root, config, job, source_revision, selected_route,
                                      bound_pending, cpath)
        if reuse is not None:
            return reuse
    if _pre_extract_deferral(root, selected_route, source_revision, job, cpath):
        return False, True, []

    return source_result.finish_job(root, config, compile_cfg, job, target, observed, selected_route, cpath,
                                    content, source_truncated, frozen=frozen, continuing=continuing, record=record,
                                    capacity_queue=capacity_queue, recovery=recovery, guard=guard)


_EXCLUDED_REASONS = ('source_folder_excluded', 'target_source_folder_excluded')


@dataclass
class _RoundState:
    refresh_complete: bool
    failed_compile: bool = False
    secret_rejected: bool = False
    excluded_rejected: bool = False
    accepted_candidate: bool = False
    capacity_wait: bool = False
    discard_wait: bool = False
    discard_target: str | None = None
    writer_wait: str | None = None
    writer_terminal: str | None = None
    response_rejected: bool = False
    verify_targets: list[str] = field(default_factory=list)
    excluded_candidates: list = field(default_factory=list)
    # Ordinals of written rounds (a dry run takes none), and the refused (ordinal, candidate) pairs that
    # the split extraction, its dry runs and the manual round owe until a split round writes.
    next_ordinal: int = 0
    awaiting: list = field(default_factory=list)


def _refresh_matches(result, observed):
    revisions = result.get("sourceRevisions")
    return (
        result.get("action") in {"created", "updated"}
        and isinstance(revisions, list) and len(revisions) == 1
        and wiki_freshness.same_revision(revisions[0], observed.revision)
        and (observed.pending_refresh is None
             or result.get("sourceRefreshEventId") == observed.pending_refresh.get("eventId"))
    )


def _account_permanent_rejection(state, result, action):
    """Record a writer rejection that the same answer cannot fix; True when it was one."""
    if action != 'rejected' or not isinstance(result, dict):
        return False
    if isinstance(result.get('findings'), list) and 'secret_like' in result['findings']:
        # Reusing the same rejected answer cannot fix it.
        state.secret_rejected = True
    elif result.get('reason') in _EXCLUDED_REASONS:
        # skipPaths excludes the source or the existing target card's source; only a settings
        # change lifts it, so a retry would pay for the same extraction again.
        state.excluded_rejected = True
    else:
        return False
    state.refresh_complete = False
    return True


def _record_discard_deferral(state, result) -> bool:
    if not isinstance(result, dict):
        return False
    findings = result.get('findings')
    pending = (
        result.get('reason') == 'discard_intent_pending'
        or (isinstance(findings, list) and 'discard_intent_pending' in findings)
    )
    if not pending:
        return False
    state.discard_wait = True
    state.discard_target = result.get('targetPath')
    state.refresh_complete = False
    return True


def _account_for_write(state, result, action, original, observed, own_rejects):
    if action == 'capacity-deferred':
        state.capacity_wait = True
        return None
    if action == 'split-required':
        # The candidate can be retried as parts or written once on a final pass.
        return {**{key: result.get(key) for key in ("title", "canonicalKey", "size", "reason")},
                "_candidate": original}
    if _account_permanent_rejection(state, result, action):
        return None
    if action == 'deferred':
        if _record_discard_deferral(state, result):
            return None
        state.failed_compile = True
        state.refresh_complete = False
        return None
    if not isinstance(result, dict) or action in {"rejected", "conflict", "write-failed"}:
        if not own_rejects:
            state.failed_compile = True
            state.refresh_complete = False
        return None
    state.accepted_candidate |= action in ('created', 'updated', 'candidate', 'merge-needed')
    if not _refresh_matches(result, observed):
        state.refresh_complete = False
    # The writer only emits verifyQueued after actually queueing this card.
    if result.get("verifyQueued") is True and isinstance(result.get("targetPath"), str):
        state.verify_targets.append(result["targetPath"])
    return None


def _publish_round(root, wiki_root, job, target, observed, payload, selected_route, frozen, superseding, state,
                   candidates, extracted_qmd, final_reason=None, *, check=False, own_rejects=False, owing=()):
    """Return (written, refusals, outcomes) for the writer or its dry run, which owes only ``state.awaiting``."""
    written, refused, outcomes, base = 0, [], [], state.next_ordinal
    state.next_ordinal += 0 if check else len(candidates)
    for index, candidate in enumerate(candidates):
        if _round_paused(state, check):
            break
        if not isinstance(candidate, dict):
            outcomes.append("rejected")
            state.refresh_complete = state.refresh_complete and check
            continue
        original = json.loads(json.dumps(candidate, ensure_ascii=False))
        bind_candidate_source(candidate, job, target, observed, payload, extracted_qmd)
        recovery = source_result.RECOVERY.get()
        if not source_result.bind_recovery_target(candidate, recovery):
            state.refresh_complete = False
            outcomes.append('rejected')
            continue
        # Model output only: a hint naming no wiki path would be rejected on every replay of a frozen answer.
        wc.drop_unusable_target_hint(root, wiki_root, candidate)
        source_result.recheck_publication(root, selected_route, state.awaiting if check else [
            (base + index, original), *enumerate(candidates[index + 1:], base + index + 1), *owing,
            *((card['_ordinal'], card['_candidate']) for card in refused)],
            job_extraction.SOURCE_JOB_ID.get(), prior=state.excluded_candidates)
        if check:
            result = compile_candidate(root, candidate, check=True)
            action = (result.get("action") if isinstance(result, dict)
                      and isinstance(result.get("action"), str) else "rejected")
            outcomes.append(action)
            if action == "deferred" and _record_discard_deferral(state, result):
                break
            continue
        result = superseding.note(_write_round_candidate(root, candidate, final_reason, frozen, index, original))
        action = result.get("action") if isinstance(result, dict) else None
        if backfill_work.writer_control(state, frozen, result, action):
            break
        if source_result.account_rejection(root, selected_route, state, result, action, original, base + index):
            outcomes.append('rejected')
            continue
        saved = action in ("created", "updated")
        outcomes.append("written" if saved else action if isinstance(action, str) else "rejected")
        refusal = _account_for_write(state, result, action, original, observed, own_rejects)
        if refusal is not None:
            refused.append({**refusal, '_ordinal': base + index})
        written += saved
    return written, refused, outcomes


def _round_paused(state, check):
    return state.discard_wait or (state.capacity_wait and not check) or backfill_work.checkpoint_waits(state)


def _finish_over_budget(root, refused, compile_round, extracted_qmd, state,
                        answer, target, source_revision, selected_route, *,
                        remaining_slots, work, allow_extraction, record):
    # A smaller summary cannot fix an over-budget hand-written section.
    manual = [card for card in refused if card.get("reason") == "manual_section_over_budget"]
    splittable = [card for card in refused if card not in manual]
    if backfill_work.checkpoint_waits(state):
        return True
    state.awaiting = [(card['_ordinal'], card['_candidate']) for card in splittable]
    if manual and not (state.capacity_wait or state.discard_wait):
        compile_round([card["_candidate"] for card in manual], extracted_qmd,
                      final_reason="manual_section_over_budget", owing=state.awaiting)
    if not splittable or state.capacity_wait or state.discard_wait or backfill_work.checkpoint_waits(state):
        return True
    # The split may use leftover slots plus the cards it replaces.
    return job_extraction.split_over_budget(
        root, splittable, compile_round, extracted_qmd, answer=answer, target=target,
        source_revision=source_revision, selected_route=selected_route, max_cards=max(0, remaining_slots + len(splittable)),
        work=work, allow_extraction=allow_extraction, budget=_EXTRACTOR_BUDGET.get(), run_extractor=run_extractor,
        record=record, recheck=lambda: source_result.recheck_publication(
            root, selected_route, state.awaiting, job_extraction.SOURCE_JOB_ID.get(), prior=state.excluded_candidates))


def _record_permanent_rejections(state, job, cpath):
    """A rejection no retry can fix ends the job; only a job with no written card skips its backfill."""
    for rejected, reason in ((state.secret_rejected, 'writer_secret_rejected'),
                             (state.excluded_rejected, 'target_source_folder_excluded')):
        if rejected:
            if not state.accepted_candidate:
                job['_backfillSkipped'] = True
            cpath.append(bounded_failure('skipped', job, reason))


def _defer_discard_wait(root, revision, state, job, cpath):
    # Keep the dependency on the particular intent that rejected this writer.
    # Released job payloads still only need partialCompile on this path.
    if isinstance(state.discard_target, str):
        from memvane.wiki.pipeline import api as pipeline

        try:
            with pipeline.open_pipeline(root) as store:
                # Rule 3: the prepared intent still fences its target on failure.
                store.bind_discard_source(state.discard_target, revision)
        except (OSError, ValueError, sqlite3.Error):
            cpath.append(bounded_failure('deferred', job, 'discard_dependency_unavailable'))
    if state.failed_compile:
        cpath.append(bounded_failure("compile_failed", job, "writer_rejected"))
    job["partialCompile"] = True
    cpath.append(bounded_failure('deferred', job, 'discard_intent_pending'))
    return False, True, state.verify_targets


def _publish_extracted(root, wiki_root, compile_cfg, job, target, observed, answer, selected_route, cpath, *,
                       frozen, continuing, capacity_queue, source_truncated, record):
    """Freeze an answer before publishing candidates, then settle its refresh."""
    source_revision = observed.revision
    bound_pending = observed.pending_refresh
    # Bound writer, dedup and verify work per source. Keep excess candidates observable.
    max_cards = max(1, min(
        int(budget_of(compile_cfg).get("cardsPerSource", 10) or 10), settings_types.MAX_CARDS_PER_SOURCE
    ))
    regeneration = job.get('_recheckRegeneration')
    claim = job_extraction.SOURCE_JOB_ID.get(), job_extraction.SOURCE_CLAIM.get()
    resumed_split = continuing and source_result.split_interrupted(root)
    frozen, extracted = backfill_work.prepare_writer_answer(root, job, source_revision, answer, frozen, capacity_queue,
                                                           source_claim=claim if all(claim) else None)
    if extracted is None:
        return False, True, []
    # A durable answer lets an interrupted job resume it without spending the revision's crash retry.
    source_result.checkpoint(root, split_resuming=resumed_split, durable=frozen is not None)
    candidates = regeneration_candidates(root, wiki_root, regeneration, extracted['candidates'])
    reject = partial(reject_regeneration, root, *claim, record)
    if candidates is None:
        return reject()
    candidates = source_result.publication_candidates(root, selected_route, candidates, max_cards, frozen)
    superseding = supersession.Outcomes(root, source_revision, candidates, max_cards)
    candidates = _bounded_candidates(candidates, max_cards, job, cpath)
    state = _RoundState(refresh_complete=bool(candidates))
    extracted_qmd = extracted.get("_qmd")

    compile_round = partial(
        _publish_round, root, wiki_root, job, target, observed, answer.payload, selected_route, frozen, superseding, state)

    previous_writes = source_result.capacity_writes(frozen)
    _written, refused, _outcomes = compile_round(candidates, extracted_qmd)
    if regeneration and (refused or state.response_rejected or state.writer_terminal == 'regeneration_input_changed'):
        return reject(reason=state.writer_terminal or 'regeneration_candidate_rejected')
    if not _finish_over_budget(
            root, refused, compile_round, extracted_qmd, state, answer, target, source_revision,
            selected_route, remaining_slots=max_cards - len(candidates), work=frozen,
            allow_extraction=source_result.split_allowed(continuing, frozen), record=record):
        return False, True, state.verify_targets
    if backfill_work.checkpoint_waits(state):
        return _pause_checkpoint(root, job, target, observed, answer, frozen, state, record)
    if state.capacity_wait:
        job[capacity.HOLD] = True
        cpath.append(bounded_failure('deferred', job, capacity.NEAR))
        return False, True, state.verify_targets
    if state.discard_wait:
        return _defer_discard_wait(root, source_revision, state, job, cpath)
    if state.failed_compile:
        return source_result.writer_rejected(root, job, observed, frozen, previous_writes,
                                             state.verify_targets, cpath, claim[0])
    # Rule 3: a normal source writer can repeat supersession bookkeeping on refresh.
    supersession.record_after(root, job, source_revision, selected_route, cpath, superseding, source_truncated)
    _record_permanent_rejections(state, job, cpath)
    source_result.record_publication(root, job, observed, state, state.next_ordinal, claim[0], selected_route)
    result = _finish_refresh(root, state.refresh_complete, bound_pending, source_revision, state.verify_targets)
    if (isinstance(frozen, backfill_work.CapacityWork) and not result[1]
            and _EXTRACTOR_BUDGET.get() is None):
        _prune_capacity_answers(root)
    return result


def _pause_checkpoint(root, job, target, observed, answer, work, state, record):
    terminal = state.writer_terminal
    if state.response_rejected:
        if not job_extraction.extraction_retry_available(root, job, target, observed.revision, answer.engine):
            terminal = 'writer_response_rejected'
        work.invalidate(terminal)
    if terminal:
        if not state.response_rejected:
            work.state['terminalReason'] = terminal
            work._save()  # Rule 1: terminal recovery must replay settlement only.
        # The revision's paid answer ends here; a later job for the same bytes reads this receipt.
        source_result.writer_terminal(root, job, observed, terminal, job_extraction.SOURCE_JOB_ID.get())
        backfill_work.terminal_source_work(work, job, record)
        return True, False, state.verify_targets
    if state.writer_wait:
        record('deferred', state.writer_wait)
        budget = _EXTRACTOR_BUDGET.get()
        if budget is not None and state.writer_wait in ('unsafe_compile_path', 'unsafe_managed_path'):
            budget['compilePathsUnavailable'] = True
    job['partialCompile'] = True
    return False, True, state.verify_targets


def _finish_refresh(root, refresh_complete, bound_pending, source_revision, verify_targets):
    """The finished job's result; a complete refresh first resolves its pending event."""
    if refresh_complete and bound_pending is not None:
        if not wiki_freshness.resolve_pending_refresh(
            root, bound_pending, source_revision, [source_revision],
            compiled_event_id=bound_pending["eventId"],
        ):
            return True, True, verify_targets
    return True, False, verify_targets


# Ends of a job that tried nothing of the pending content (a backfill or delete row
# that won the dedup over the recover row): the event stays for the next recovery.
_NOT_AN_ATTEMPT = frozenset(('initial_backfill_already_settled', 'initial_backfill_source_changed',
                             'invalid_fallback_attempt_receipt', 'delete_proof_invalid', 'source_reappeared',
                             'regeneration_input_changed', 'source_folder_excluded'))
# The reasons a settlement is recorded with. ``bounded_failure`` also reports reasons that
# do not say why the event ended (``cards_per_source_cap`` beside a finished write, an
# engine's ``selected``): those are recorded as ``not_refreshed``.
_SETTLING = frozenset(('not_refreshed', 'verify_inconclusive_suppressed', 'source_unreadable', 'invalid_source_scope',
                       'unsafe_source_path', 'missing_source_path', 'missing_extractor', 'missing_candidates',
                       'extractor_unavailable', 'writer_rejected', 'writer_secret_rejected', 'unknown_host_exhausted',
                       'target_source_folder_excluded', 'already_compiled_revision', 'awaiting_pending_verification',
                       'supersession_recorded', 'pruned_same_revision', 'source_proof_deadline_held',
                       'paid_attempt_stalled', 'writer_process_failed', 'writer_write_failed',
                       'writer_response_rejected', 'source_extraction_recorded')) | source_result.RECOVERY_TERMINAL


# A dropped job whose paid answer cannot be used: the same bytes would fail the same way.
_UNUSABLE_ANSWER = frozenset(('invalid_extractor_json', 'missing_candidates', 'paid_attempt_stalled'))


def process_job_settled(root: Path, config: dict, compile_cfg: dict, job: dict, *,
                        checkout=None, selected_route=None) -> tuple[bool, bool, list[str]]:
    """``process_job``, then settle the refresh event a finished job left unresolved.

    A job that is done and not kept (``True, False``) is never tried again from
    the queue. When the source's refresh event is still unresolved at that
    point (no card proves the revision: the writer wrote none, the content is
    suppressed, the source is unreadable, the extractor returned nothing), the
    attempt for that event and content is recorded as over. When the event
    still needs a write, the next pass can reuse its durable extraction result.
    """
    if selected_route is not None and '_discoveryAckPending' in job:
        pending_ack = job['_discoveryAckPending']
        acknowledge = isinstance(pending_ack, dict) and pending_ack.get('acknowledge') is True
        return _settle_claimed_source(selected_route, job, (True, False, []), acknowledge)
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
            # Rule 1: preserve the terminal checkpoint until the matching refresh settles.
            if reason in ('writer_process_failed', 'writer_write_failed', 'writer_response_rejected',
                          'compile_checkpoint_corrupt'):
                if not refresh_settlement.settle(root, pending, sha, reason):
                    return True, True, result[2]
            else:
                # Rule 3: the event stays unsettled; an exact extraction receipt settles the retry unpaid.
                refresh_settlement.settle(root, pending, sha, reason if reason in _SETTLING else 'not_refreshed')
    acknowledge = reason not in _NOT_AN_ATTEMPT and reason not in _EXCLUDED_REASONS
    return _settle_claimed_source(selected_route, job, result, acknowledge)


def _settle_claimed_source(selected_route, job, result, acknowledge):
    if selected_route is not None and result[0] and not result[1]:
        from memvane.wiki.intake import api as intake
        from memvane.wiki.intake.types import DiscoveryBusy
        try:
            intake.settle_job(selected_route, job, acknowledge_discovery=acknowledge)
        except DiscoveryBusy:
            job['_discoveryAckPending'] = {'acknowledge': acknowledge}
            return result[0], True, result[2]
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
    from memvane.settings.api import excluded_source, SkipPaths
    policy = SkipPaths.policy(root, config.get('skipPaths'), physical=True)
    pending_events = [event for event in _unsettled_refreshes(root, compact=True)
                      if not excluded_source(event.get('sourcePath'), policy, wiki_source=True)]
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
) -> dict:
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
        report = wiki_verify.run(root, config, compile_cfg, produced_targets=produced_targets or [])
        # After the reviews: superseded cards retire once their source's rewritten cards passed.
        supersession.settle(root)
        return report if isinstance(report, dict) else {}
    except Exception as exc:
        # Exception class and failing frame only; the message may name paths.
        from memvane.diagnostics import api as event_log
        frames = traceback.extract_tb(exc.__traceback__)[-1:]
        event_log.emit('compile.verify_pass', outcome='error', reason=type(exc).__name__,
                       where=(f"{os.path.basename(frames[0].filename)}:{frames[0].lineno}"
                              if frames else None),
                       diagnostic_id=_verify_diagnostic(root, exc))
        return {}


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


def _print_busy_report(root):
    queue = qmd_config.ledger(root, ct.SOURCE_QUEUE)
    if queue is not None:
        print(json.dumps(_busy_report(root, queue), ensure_ascii=False))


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
            _print_busy_report(root)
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
        reload = reload_unreviewed_cards(root, config, selected_route=selected_route)
        if reload is not None and reload.get('recoveryPending'):
            return _unrecovered_pass(args)
        return _main_locked(args, root, config, compile_cfg, queue, selected_route, recovered=True)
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
                                              reviews=wiki_verify.v1_reviews(root, config),
                                              verdicts=wiki_verify.v1_verdicts(root, config))
    except (OSError, ValueError, sqlite3.Error) as exc:
        return 'failed:' + type(exc).__name__
    # Log row only (working-rules 3): the marker, not this line, records the cutover.
    pipeline.audit_log(root, 'migration').append(counts)
    return True


def reload_unreviewed_cards(root: Path, config: dict, *, selected_route=None):
    """Automatic review catch-up for machine-owned fresh generated cards without a verdict.

    Runs idempotently after the cutover check: open jobs and proof-bound terminal verdicts
    are never queued again. Logs only when rows are queued or a failure occurred.
    """
    from memvane.wiki.pipeline import api as pipeline
    try:
        report = _recover_discard_intents_pass(root, config, selected_route)
        if not report['ready']:
            return {'recoveryPending': True}
        counts = wiki_verify.reconcile_unreviewed(root, config, selected_route=selected_route, recovered=True)
    except (OSError, ValueError, sqlite3.Error) as exc:
        counts = {'reviewReloadFailed': type(exc).__name__}
    if counts is not None and (counts.get('queued') or counts.get('reviewReloadFailed')):
        # Log row only (working-rules 3): the ledger rows, not this line, govern verification.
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
        report = pipeline.maintain(root, wiki_root=wiki_root, source_roots=source_roots)
    except (OSError, ValueError, sqlite3.Error):
        return {}
    receipts = report.get('receiptRetention', {})
    if selected_route is not None and receipts.get('reason') in ('observation_over_budget', 'observation_unproved'):
        from memvane.diagnostics import api as diagnostics
        diagnostics.emit('wiki.compile.receipt_retention', decision=selected_route[0], reason=receipts['reason'],
                         gitCalls=receipts.get('gitCalls'), position=receipts.get('position'))
    from memvane.wiki.lifecycle import api as lifecycle
    try:
        report['permanentDeletions'] = lifecycle.settle_permanent_deletions(root, wiki_root)
        lifecycle.settle_absent_proofs(root, wiki_root)
    except (OSError, ValueError, sqlite3.Error):
        pass
    return report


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


def _dedup_source_batch(rows, frozen_jobs, source_ids):
    if not frozen_jobs:
        return dedup_jobs(rows, source_ids=source_ids)[0]
    # Each frozen occurrence keeps its original checkout, trigger and sibling binding.
    kept, _ = dedup_jobs([(text, job) for text, job in rows if text not in frozen_jobs],
                         source_ids=source_ids)
    kept.extend((text, job) for text, job in rows if text in frozen_jobs)
    return kept


def _verify_fields(verify_report: dict) -> dict:
    processed, remaining = verify_report.get("processed"), verify_report.get("remaining")
    if isinstance(processed, int) and isinstance(remaining, int):
        return {"verifyProcessed": processed, "verifyRemaining": remaining}
    return {}


def _recover_discard_intents_pass(root: Path, config: dict, selected_route=None) -> dict:
    """Settle interrupted posts and discards before classifying cards or pruning their evidence."""
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.workspace import api as wiki_selected_laya
    wiki_root = (root / config.get('wikiPath', settings_types.WIKI_REL)).resolve()

    try:
        if not pipeline.pipeline_db_path(root).exists():
            return {'ready': True}
        with pipeline.open_pipeline(root) as store:
            report = store.recover_card_intents(root, wiki_root)
    except (OSError, ValueError, sqlite3.Error):
        return {'ready': False}
    if selected_route is not None and (report['discards'].get('rolledForward') or any(
            item.state == 'published' for item in report['publishes'])):
        wiki_selected_laya.request_sync(root, selected_route)
    return report


def _unrecovered_pass(args):
    if args.json:
        print(json.dumps({'state': 'deferred', 'reason': 'card_recovery_pending'}))
    return 0


def _claim_order(root, compile_cfg, rows, source_ids):
    from memvane.wiki.pipeline import api as pipeline

    engines_api.refresh_provider_auth(root)
    observed = time.time()
    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            if not store.has_waiting_work():
                return list(rows)
            limits = store.provider_limits()
            # Preserve runnable batch slots when older entries are waiting.
            def waiting(item):
                job = item[1]
                job_id = source_ids.get(id(job))
                return (store.compile_writer_due(job_id, job, observed) is not None
                        or store.job_provider_availability(
                            'source', job_id, compile_provider_engines(compile_cfg, job), limits, observed)[0]
                        != 'runnable')

            return sorted(rows, key=waiting)
    except FileNotFoundError:
        return list(rows)


def _process_claimed_job(root, config, compile_cfg, job, selected_route, frozen, budget, source_id, claim_token):
    from memvane.wiki.workspace import api as wiki_selected_laya
    if frozen is not None and source_id and claim_token:
        frozen.source_claim = source_id, claim_token
    frozen_token = _FROZEN_WORK.set(frozen)
    budget_token = _EXTRACTOR_BUDGET.set(budget)
    source_token = job_extraction.SOURCE_JOB_ID.set(source_id)
    claim_scope = job_extraction.SOURCE_CLAIM.set(claim_token if source_id else None)
    try:
        try:
            checkout = wiki_selected_laya.schema3_checkout(selected_route)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            candidate_log(root).append(bounded_failure('deferred', job, 'checkout_unavailable'))
            return False, True, []
        return process_job_settled(root, config, compile_cfg, job, checkout=checkout,
                                   selected_route=selected_route)
    finally:
        _EXTRACTOR_BUDGET.reset(budget_token)
        _FROZEN_WORK.reset(frozen_token)
        job_extraction.SOURCE_JOB_ID.reset(source_token)
        job_extraction.SOURCE_CLAIM.reset(claim_scope)


def _main_locked(args, root: Path, config: dict, compile_cfg: dict, queue: Path,
                 selected_route, *, recovered=False) -> int:
    if not recovered and not _recover_discard_intents_pass(root, config, selected_route)['ready']:
        return _unrecovered_pass(args)
    recover_pending_refreshes(root, config, queue)
    if _retention_pass(root, config, selected_route).get('stopped') == 'card_recovery_pending':
        return _unrecovered_pass(args)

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
        verify_report = _run_verify_pass(root, config, compile_cfg) if (claimed is not None or selected_route is not None) else {}
        if args.json:
            print(json.dumps({"processed": 0, "remaining": 0, **_verify_fields(verify_report)}, ensure_ascii=False))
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
    source_ids = {id(item['payload']): item['jobId'] for item in getattr(claimed, 'jobs', ())}
    kept = _dedup_source_batch(rows, frozen_jobs, source_ids)

    if not batch_ready(kept, idle_seconds, max_items, args.flush_all):
        # not ready: re-queue the deduped jobs (and malformed) and exit
        queued = [(raw, source_ids.get(id(job))) for raw, job in kept]
        _commit_source_claim(queue, claimed, queued + malformed,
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
    rows = _claim_order(root, compile_cfg, kept, source_ids)
    overflow = [(raw, source_ids.get(id(job))) for raw, job in rows[max_per_run:]]
    rows = rows[:max_per_run]
    remaining = list(malformed) + overflow
    processed_count = 0
    completed_count = 0
    proof_moved = False
    attempt_budget = {'remaining': max_per_run}
    verify_targets: list[str] = []
    try:
        for idx, (raw_line, job) in enumerate(rows):
            source_id = source_ids.get(id(job))
            had_proof_retry = '_sourceProofRetry' in job
            had_capacity_hold = capacity.HOLD in job
            proof_before = proof_progress.count(job.get('_sourceProofRetry'))
            try:
                frozen = frozen_jobs.get(raw_line)
                processed, preserve, queued = _process_claimed_job(
                    root, config, compile_cfg, job, selected_route, frozen, attempt_budget, source_id,
                    getattr(claimed, 'token', None))
                if processed and not preserve:
                    if frozen is not None:
                        frozen.settled()
                    completed_count += 1
            except BaseException:
                # The finally block returns this claim even during a graceful shutdown.
                remaining.append((raw_line, source_id))
                remaining.extend((line, source_ids.get(id(pending))) for line, pending in rows[idx + 1:])
                raise
            if processed:
                processed_count += 1
            verify_targets.extend(queued)
            if preserve:
                job.pop(capacity.BUDGET, None)
                proof_moved |= proof_progress.count(job.get('_sourceProofRetry')) > proof_before
                if raw_line in frozen_jobs:
                    job['engine'] = frozen_jobs[raw_line].binding['sourceJob'].get('engine')
                returned = (json.dumps(job, ensure_ascii=False)
                            if job.get("partialCompile") is True or '_fallbackAttempts' in job
                            or '_discoveryAckPending' in job
                            or had_proof_retry or '_sourceProofRetry' in job
                            or had_capacity_hold or capacity.HOLD in job else raw_line)
                remaining.append((returned, source_id))
    finally:
        _commit_source_claim(queue, claimed, remaining, selected_route,
                             stale_lines=stale_lines, snapshot=original_rows)
    if selected_route is not None:
        _prune_capacity_answers(root)
    verify_report = _run_verify_pass(root, config, compile_cfg, produced_targets=verify_targets)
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
            **_verify_fields(verify_report),
            **({'proofCursorAdvanced': True} if proof_moved else {}),
            **({'budgetDeferred': True} if attempt_budget.get('deferred') else {}),
            **({'state': 'deferred', 'reason': 'compile_paths_unavailable'}
               if attempt_budget.get('compilePathsUnavailable') else {}),
        }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
