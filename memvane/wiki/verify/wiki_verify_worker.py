#!/usr/bin/env python3
"""Machine-review (auto-verify) worker for generated wiki cards.

Compile writes one ``verify_jobs`` row per review into ``wiki-pipeline.sqlite3``:
``kind: review`` for a first card it already published as ``generated``, and
``kind: replace`` whose ``pending_blob`` is the replacement of a visible card.
Each run recovers interrupted publishes and dead claims, claims one budget of
rows, and for each row: rechecks the target and source revision, pays for one
verdict through the host-CLI adapter pool (payload ``{"task": "verify"}``),
records it on the row, publishes, and closes the row.

  pass         -> the stamped image (status: verified + proof fields) replaces the
                  reviewed bytes by one exchange that keeps a concurrent human edit
  fail         -> the card stays ``generated``; a replacement image is dropped
  inconclusive -> the same as fail

The verifier never deletes a card. A row ends ``done`` with a reason, stays
``queued`` when nothing was decided (engine missing, cooling, timeout), or is
``dropped`` after a fourth dead claim. A verdict recorded before a crash is
reused, so a resumed row never pays twice for one verdict.

The source documents replayed against a card are the ones the row knows, not
the ones the model listed: candidate["sources"] is extractor output and
load_sources reads only the first MAX_SOURCES entries, so model-chosen decoys
could otherwise become the entire evidence base for a ``verified`` card.

A pass may also stamp ``sourceSpans``: line locations of the verifier's own exact
quotes, located in code against the revision-checked snapshot bytes
(source_spans.py). They are written with the status in one publish, carry no
quote text, and only locate cited excerpts; they are not per-claim proof.

Runs from wiki_compile_worker under ``.compile-run.lock``. Rows and logs never
store source bodies.
"""

from __future__ import annotations
import argparse
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
import time
import sqlite3
import stat
import sys
from pathlib import Path
import uuid

from memvane.kernel.atomic_rename import fsync_dir, canonical_json_bytes
from memvane.kernel.paths import now_iso
from memvane.wiki.verify.api import supersede_compile_intent as _supersede_compile_intent, compile_intent_id as _compile_intent_id
from memvane.wiki.workspace import api as workspace_files
from memvane.wiki.card import types as wiki_markers
from memvane.wiki.workspace import api as cp, types as ct
from memvane.settings import api as qmd_config, types as settings_types
from memvane.wiki.engines import api as engines
from memvane.wiki.card import api as wiki_freshness
from memvane.wiki.card import api as wsm
from memvane.wiki.card import api as source_spans
from memvane.wiki.card.api import card_sources_allowed, parse_frontmatter
from memvane.wiki.card import api as yaml_scalars
from memvane.wiki.workspace.api import read_queue
from memvane.wiki.verify.review_queue import auto_resume_state, candidate_matches_job
from memvane.wiki.verify.verification_stamp import render_discard_text, render_verification_text
from memvane.wiki.engines.types import LIMIT_REASON, TRANSPORT_WAIT_REASON
from memvane.wiki.pipeline.types import permanent_automatic_review_block, verify_retry_due
# 경로는 전부 `compile_paths` 상수 테이블에서 온다.
VERIFY_QUEUE_DEFAULT = cp.rel(ct.VERIFY_QUEUE)
VERDICT_VALUES = {"pass", "fail", "inconclusive"}
MAX_SOURCES = 3
# "호출은 됐지만 출력이 판정으로 쓸 수 없다" — 같은 입력에서 재현되는 설정 오류이므로
# 후보가 다 떨어지면 종점이 있다(defer_or_drop). transient(timeout·실행 실패)와 구분된다.
UNUSABLE_OUTPUT_REASONS = {"invalid_extractor_json", "invalid_verdict"}
UNAVAILABLE_ENGINE_REASONS = {'extractor_unavailable', 'producing_engine_unavailable'}
# The publish's source-folder check, read under the card lock (keeps the commit's positional signature).
_PUBLISH_EXCLUDED = ContextVar('verify_publish_excluded', default=None)
_SETTLEMENT_DELAYS = {'provenance_intent_write_failed': (30, 120), 'source_unknown': (0, 30, 120)}


def extractor_builtins(compile_cfg: dict) -> list[str]:
    raw = compile_cfg.get("extractor")
    extractor = raw if isinstance(raw, dict) else {}
    return [e for e in (extractor.get("builtins") or []) if isinstance(e, str) and e]


def plan_verify_attempts(
    compile_cfg: dict, vcfg: dict, producing: str, cooled=(), *, cli: str = "host"
) -> tuple[list[dict], str, str]:
    """Resolve the configured verifier or the recorded host to one attempt."""
    builtins = extractor_builtins(compile_cfg)
    builtins += [e for e in (vcfg.get("builtins") or []) if isinstance(e, str) and e]
    engine = producing if cli == "host" else cli
    policy = "off" if cli == "host" else "configured"
    primary = engines.resolve_extractor_argv(compile_cfg, engine, builtins=builtins)
    if primary is None:
        reason = "producing_engine_unavailable" if cli == "host" else "extractor_unavailable"
        return [], policy, reason
    if engine in cooled:
        return [], policy, "engines_cooling"
    mode = settings_types.VERIFIED_MODE_UNKNOWN
    if producing and producing != settings_types.UNKNOWN_ENGINE:
        mode = settings_types.VERIFIED_MODE_SELF if engine == producing else settings_types.VERIFIED_MODE_CROSS
    return [{"engine": engine, "argv": primary, "mode": mode, "key": engine}], policy, ""


def verify_provider_engines(compile_cfg, job):
    """Eligible provider engines for a queued job that still needs a verdict."""
    vcfg = verify_cfg_of(compile_cfg)
    if job.get('_verdict') or not vcfg.get('enabled', True):
        return ()
    auto = job.get('_autoReverify')
    if auto:
        return (auto['input']['engine'],)
    if job.get('_retroReview'):
        return (job['_retroReview']['verifyEngine'],)
    planned, _, _ = plan_verify_attempts(compile_cfg, vcfg, job.get('engine', ''),
                                         cli=engines.extractor_settings()['phaseClis']['verify'])
    return tuple(item['engine'] for item in planned)


def verification_environment(root, compile_cfg, engine):
    """Hash the effective verifier and the CLI resolved by its adapter."""
    cli = engines.extractor_settings()['phaseClis']['verify']
    planned, _, _ = plan_verify_attempts(compile_cfg, verify_cfg_of(compile_cfg), engine or '', cli=cli)
    observed = [(attempt['engine'], engines.extractor_binary_identity(attempt['engine'], root))
                for attempt in planned]
    return _sha(json.dumps([cli, engine, observed], sort_keys=True).encode())


def verify_cfg_of(compile_cfg: dict) -> dict:
    raw = compile_cfg.get("verify")
    return raw if isinstance(raw, dict) else {}


# Verify cooldowns are per engine (``verify_engine`` rows), separate from compile.
def cooling_engines(root: Path) -> set:
    from memvane.wiki.pipeline import api as pipeline
    return pipeline.cooling_keys(root, 'verify_engine')


def set_engine_cooldown(root: Path, key: str, seconds: int) -> bool:
    """이 후보를 seconds 동안 후보에서 제외한다. 반환값은 "기록이 남았는가"다.

    **호출자는 False를 반드시 표면화해야 한다**(working-rules 1) — 기록이 없으면 다음 run이
    같은 엔진을 다시 부르고 degrade가 일어나지 않는다.
    """
    from memvane.wiki.pipeline import api as pipeline
    return pipeline.set_cooldown(root, 'verify_engine', seconds, key)


def log_verdict(log, payload: dict) -> None:
    # Log rows only (working-rules 3): no decision reads the verify log.
    log.append(payload)


def reindex_wiki(root: Path, config: dict) -> None:
    collection, collection_path = cp.find_wiki_collection(config)
    if collection and collection_path:
        from memvane.wiki.workspace import api as wiki_selected_laya
        selected = wiki_selected_laya.selected(root)
        if selected is not None:
            wiki_selected_laya.request_sync(root, selected)


def wake_pending_retirement(root: Path) -> None:
    """Recheck a held deletion only after a successful replacement review."""
    from memvane.wiki.workspace import api as wiki_selected_laya
    selected = wiki_selected_laya.selected(root)
    if selected is None:
        return
    queue = cp.safe_queue_path(root, cp.rel(ct.SOURCE_QUEUE))
    if queue is None:
        return
    try:
        pending = read_queue(queue)
    except OSError:
        return
    if any(isinstance(job, dict) and job.get('sourceDelete') is True
           and job.get('sharedEnqueued') is True for _, job in pending):
        wiki_selected_laya.request_compile(root, selected)


def _read_legacy_source(root: Path, rel: str, max_chars: int) -> tuple[dict | None, bool]:
    """Read one legacy source path; returns ``(item, transient_error)``."""
    try:
        path = (root / rel).resolve()
        path.relative_to(root)
    except ValueError:
        return None, False
    except (OSError, RuntimeError):
        return None, True
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, exc.errno not in (errno.ENOENT, errno.ENOTDIR)
    return {
        "path": rel,
        "content": text[:max_chars],
        "truncated": len(text) > max_chars,
    }, False


def load_sources(
    root: Path, job: dict, max_chars: int, initial_sources: list[dict] | None = None,
    *, transient_errors: list[str] | None = None,
) -> list[dict]:
    """검증에 쓸 원문. **잡의 실제 소스가 모델 제공 항목에 밀려나지 않는다.**

    `job["sources"]`는 extractor(모델) 출력이 섞인 목록이고 여기는 앞에서 `MAX_SOURCES`
    개만 읽는다. 모델 목록이 앞에 오던 동안에는 모델이 decoy 3개를 내면 카드가 **실제
    원문 없이** 검증돼 `verified`가 됐다 — `recallVerifiedOnly` 기본값에서 그것은
    "인용 가능한 캐논"이므로 검증 전제 자체가 무력화된다.

    그래서 `job["authoritativeSources"]`(큐 잡이 아는 실제 소스, `wiki_compile`이 기록)를
    **먼저** 읽고 그 항목들은 `MAX_SOURCES` 상한으로 **자르지 않는다**. 모델 항목은 남는
    예산만 채운다. 0.x 잡·수동 compile 경로에는 이 키가 없어 기존 동작 그대로다.

    같은 경로는 한 번만 읽는다(권위 항목은 `sources`에도 들어 있다).
    """
    raw_auth = job.get("authoritativeSources")
    authoritative = raw_auth if isinstance(raw_auth, list) else []
    raw_model = job.get("sources")
    model = raw_model if isinstance(raw_model, list) else []
    loaded = list(initial_sources or [])
    seen: set[str] = {
        source.get("path") for source in loaded
        if isinstance(source, dict) and isinstance(source.get("path"), str)
    }
    # 권위 항목이 전부 앞에 오므로, 예산 소진 판정을 만나는 것은 모델 항목뿐이다.
    for src, forced in [(s, True) for s in authoritative] + [(s, False) for s in model]:
        if not forced and len(loaded) >= MAX_SOURCES:
            break
        if not isinstance(src, dict) or src.get("kind") != "file":
            continue
        rel = src.get("path")
        if not isinstance(rel, str) or not rel or rel in seen:
            continue
        # 읽기 실패해도 같은 경로를 다시 시도하지 않는다(결과가 같고 I/O만 늘어난다).
        seen.add(rel)
        item, transient = _read_legacy_source(root, rel, max_chars)
        if item is not None:
            loaded.append(item)
        elif transient and transient_errors is not None:
            transient_errors.append(rel)
    return loaded


def snapshot_revision_sources(
    root: Path, config: dict, job: dict, max_chars: int
) -> tuple[list[dict] | None, dict | None]:
    """Load job-owned sources from the exact snapshots whose hashes were checked.

    ``None, None`` is the narrow compatibility path for a queue row predating
    ``sourceRevisions``.  Once the field exists, invalid records, unsafe paths,
    failed snapshots, and hash mismatches all fail closed before a verifier call.
    """
    loaded, freshness, _evidence = snapshot_revision_evidence(root, config, job, max_chars)
    return loaded, freshness


def snapshot_revision_evidence(
    root: Path, config: dict, job: dict, max_chars: int
) -> tuple[list[dict] | None, dict | None, dict]:
    """``snapshot_revision_sources`` plus the full snapshot bytes per revision path.

    The third value feeds ``source_spans.derive_spans``: the same stable bytes
    whose hash matched the job revision, and how many characters of them the
    verifier was shown.  It is keyed only by worker-owned revision paths, so a
    model-chosen ``sourcePath`` cannot add evidence.  It never leaves the worker.
    """
    if "sourceRevisions" not in job:
        return None, None, {}
    raw_revisions = job.get("sourceRevisions")
    if not isinstance(raw_revisions, list) or not raw_revisions:
        return [], {"state": wiki_markers.UNKNOWN, "reason": "missing_source_revisions"}, {}

    from memvane.wiki.card import api as wiki_card

    allow_roots = wsm.allow_roots_of(config)
    loaded = []
    evidence: dict[str, dict] = {}
    for raw in raw_revisions:
        expected = yaml_scalars.normalize_source_revision(raw)
        if expected is None:
            return [], {"state": wiki_markers.UNKNOWN, "reason": "invalid_source_revision"}, {}
        resolved, reason = wiki_card.resolve_existing_source(expected["path"], root, allow_roots)
        if resolved is None:
            state = wiki_markers.STALE if reason == "missing" else wiki_markers.UNKNOWN
            return [], {"state": state, "reason": reason or "source_unavailable"}, {}
        snapshot = wiki_freshness.snapshot_bytes(resolved)
        if snapshot is None:
            return [], {"state": wiki_markers.UNKNOWN, "reason": "source_snapshot_failed"}, {}
        revision, data = snapshot
        if revision["sha256"] != expected["sha256"]:
            return [], {"state": wiki_markers.STALE, "reason": "content_hash_mismatch"}, {}
        bounded = engines.decode_source_bounded(data, max_chars)
        if bounded is None:
            return [], {"state": wiki_markers.UNKNOWN, "reason": "source_decode_failed"}, {}
        content, truncated = bounded
        loaded.append({
            "path": expected["path"],
            "content": content,
            "truncated": truncated,
        })
        # A path listed twice cannot name one unambiguous snapshot to locate in.
        item = source_spans.evidence_item(expected["path"], expected["sha256"], data, len(content))
        if expected["path"] in evidence or item is None:
            evidence[expected["path"]] = {}
        else:
            evidence[expected["path"]] = item
    return loaded, {"state": wiki_markers.FRESH, "checked": len(loaded)}, evidence


def base_record(job: dict) -> dict:
    """Before a verifier is chosen, identify only the producing engine and revision proof."""
    from memvane.wiki.verify.verdict_proof import revisions_digest
    row = {
        "ts": now_iso(),
        "targetPath": job.get("targetPath", ""),
        "producedBy": job.get("engine", ""),
        "jobKind": job.get("kind", "review"),
    }
    expected = job.get("expectedTargetHash")
    if isinstance(expected, str) and len(expected) == 64:
        row["cardSha256"] = expected
    rev_digest = revisions_digest(job.get("sourceRevisions"))
    if rev_digest is not None:
        row["sourceRevisionsDigest"] = rev_digest
    if job.get('_publishOrigin'):
        row['publishOrigin'] = job['_publishOrigin']
    return row


def _save_review_verdict(root: Path, job: dict, card_sha: str | None, *, verdict: str | None,
                         result: str, reasons: list[str] | None = None,
                         engine: str | None = None, ts: str | None = None,
                         pending_publish: bool = False, publish_held: str | None = None,
                         recorded: dict | None = None, negative_streak: dict | None = None,
                         store=None) -> bool:
    """Persist a proof-bound terminal verdict for ``kind: review`` (never ``replace``)."""
    if job.get('kind') == 'replace' or not isinstance(card_sha, str) or len(card_sha) != 64:
        return False
    from memvane.wiki.verify.verdict_proof import record_terminal_verdict
    # 3번 기준: 실패하면 30일 보존 기간 안에서는 terminal/stale verify_jobs 행의 _verdict가 방어하고,
    # 이 억제는 보존 정리 이후·원문 복원·대시보드 표시의 영속 증명이다.
    return record_terminal_verdict(
        root, str(job.get('targetPath') or ''), card_sha, job.get('sourceRevisions'),
        verdict=verdict, result=result, reasons=reasons, engine=engine,
        produced_by=job.get('engine') if isinstance(job.get('engine'), str) else None, ts=ts,
        job_kind='review', pending_publish=pending_publish, publish_held=publish_held,
        recorded=recorded, negative_streak=negative_streak, store=store,
    )


def _preserved_negative_streak(store, job: dict, card_sha: str | None) -> dict | None:
    """Return existing ``negativeStreak`` on ``verify_verdict`` when bound to the same revision proof."""
    if store is None or job.get('kind') == 'replace' or not isinstance(card_sha, str) or len(card_sha) != 64:
        return None
    from memvane.wiki.pipeline.types import VERIFY_VERDICT_KIND
    from memvane.wiki.verify.verdict_proof import revision_proof_digest
    target_path = str(job.get('targetPath') or '')
    proof = revision_proof_digest(card_sha, job.get('sourceRevisions'))
    if not target_path or proof is None:
        return None
    try:
        prev = store.get_suppression(VERIFY_VERDICT_KIND, target_path)
    except (OSError, ValueError, sqlite3.Error):
        return None
    if prev is None or prev.get('bodyHash') != proof:
        return None
    payload = prev.get('payload')
    streak = payload.get('negativeStreak') if isinstance(payload, dict) else None
    return dict(streak) if isinstance(streak, dict) else None


def _persist_paid_verdict(root: Path, store, job: dict, expected: str, recorded: dict, *,
                          publish_held: str | None = None, ts: str | None = None,
                          preserve_streak: bool = False) -> None:
    """Preserve a paid review verdict durably (as publish_held for pass, or kept/inconclusive)."""
    verdict = recorded.get("verdict")
    if verdict == "pass":
        _save_review_verdict(
            root, job, expected, verdict="pass", result="publish_held",
            reasons=recorded.get("reasons"), engine=recorded.get("engine"), ts=ts,
            pending_publish=True, publish_held=publish_held, recorded=recorded, store=store,
        )
        return
    if verdict in ("fail", "inconclusive"):
        result_label = "inconclusive" if verdict == "inconclusive" else "kept"
        streak = _preserved_negative_streak(store, job, expected) if preserve_streak else None
        _save_review_verdict(
            root, job, expected, verdict=verdict, result=result_label,
            reasons=recorded.get("reasons"), engine=recorded.get("engine"), ts=ts,
            publish_held=publish_held, negative_streak=streak, recorded=recorded, store=store,
        )


def _finish_non_verdict(root: Path, store, job: dict, expected: str, outcome: tuple) -> tuple:
    automated = job.get('_autoReverify') or job.get('_retroReview')
    if not automated and outcome[0] == 'done' and outcome[1] in UNUSABLE_OUTPUT_REASONS:
        # The automated receipt closes non-verdicts without overwriting the last valid proof.
        _save_review_verdict(root, job, expected, verdict=None, result=outcome[1],
                             reasons=[outcome[1]], engine=None, ts=now_iso(), store=store)
    return outcome


def _provenance_gate(job, checkout):
    """Fresh checkout identity only; source content was separately rechecked."""
    spec = job.get('sourceFingerprints')
    if checkout is None or not isinstance(spec, dict):
        return None, None
    try:
        capture = checkout.capture()
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return None, 'provenance_checkout_unavailable'
    rows = spec.get('fingerprints')
    if (not isinstance(rows, list) or not rows
            or spec.get('viewId') != capture['viewId']
            or any(not isinstance(row, dict)
                   or row.get('worktree_id') != capture['worktreeId']
                   or row.get('branch_key') != capture['branchKey'] for row in rows)):
        return None, 'provenance_checkout_changed'
    return capture, None


def _write_compile_intent(checkout, result, verdict_digest, result_digest):
    from memvane.journal import api as ledger
    from memvane.journal.types import CutoverBlocked
    state = ledger.reader_state(Path(checkout.decision['journalPath']).parent)
    directory = state / 'provenance-intents'
    try:
        directory.mkdir(mode=0o700)
        fsync_dir(state)
    except FileExistsError:
        pass
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('provenance_intent_directory_unsafe')
    identity = _compile_intent_id(result)
    path = directory / ('compile-' + identity + '.json')
    intent = {'kind': 'compile', **result, 'verdict_digest': verdict_digest,
              'result_digest': result_digest}
    try:
        ledger.ledger_write(path, intent, replace=False)
    except CutoverBlocked as exc:
        if str(exc) != 'cutover_record_exists' or ledger.ledger_private_file(path) != canonical_json_bytes(intent):
            raise
    return path


def defer_or_drop(
    root: Path, vcfg: dict, job: dict, attempt: dict, has_more: bool,
    provenance: dict, reason: str, log_path,
) -> tuple[bool, bool]:
    """유료 호출을 소진했지만 판정을 얻지 못한 경우의 유일한 처리 경로.

    어느 사유든 이 후보를 식히고(다음 run이 다음 후보로 degrade) 잡을 보존한다. 갈리는 것은
    **종점의 유무**다:
      - 일시적인 transport 실패는 원장의 호출 대기로 보존하고 이 경로에 넘기지 않는다.
      - `invalid_extractor_json`/`invalid_verdict`(exit 0 + 쓰레기 stdout)는 같은 입력에서
        재현되는 **설정 오류**다. 남은 후보가 있으면 degrade하고, 후보가 다 떨어지면 폐기한다 —
        보존하면 cooldown 만료마다 전 후보를 다시 호출하는 **영구 과금 루프**가 되고, 그것은
        이 저장소가 억제 마커로 반복해서 닫아 온 클래스다. 폐기의 대가는 카드가 `generated`로
        남는 것뿐이다(삭제되지 않으며 소스를 고치면 재컴파일→재검증이 다시 열린다).
        0.x는 이 사유를 **첫 후보에서 즉시 폐기**했으므로 degrade가 순증이다.
        builtin adapter가 내는 쓰레기 stdout 은 `lib.emit_verdict`가 exit 1로 걸러 비127
        경로로 흐르지만, **근거 없는 `pass`는 그 검사를 통과하므로**(emit 은 verdict 값만
        본다) builtin 경로에서도 이 사유에 도달한다.

    cooldown 쓰기 실패는 **반드시 표면화한다**: 그 기록이 없으면 다음 run이 같은 후보를 다시
    부르고 degrade가 일어나지 않는다(= MAJOR 1 영구 정지의 재발). 조용히 넘기면 진단 불가다.
    """
    if reason == 'resource_deferred':
        log_verdict(log_path,{**base_record(job),**provenance,'result':'deferred','reason':reason})
        return False, True
    cooled_ok = set_engine_cooldown(root, attempt["key"], int(vcfg.get("cooldownSeconds", 600) or 600))
    terminal = reason in UNUSABLE_OUTPUT_REASONS and not has_more
    row = {
        **base_record(job), **provenance,
        "result": "skipped" if terminal else "deferred",
        "reason": reason, "cooledKey": attempt["key"],
    }
    if not cooled_ok:
        # 식힘 기록이 남지 않았다 → 다음 run이 같은 후보를 다시 부른다(정지 재발 가능).
        row["cooldownWriteFailed"] = True
    log_verdict(log_path, row)
    return (True, False) if terminal else (False, True)


def _card_locks(root: Path):
    @contextmanager
    def held():
        with cp.card_write_lock(root), workspace_files.mutation_lock(root):
            yield
    return held


def _wiki_root(root: Path, config: dict) -> Path:
    return (root / config.get("wikiPath", settings_types.WIKI_REL)).resolve()


def _live_target(root: Path, wiki_root: Path, rel) -> Path | None:
    """The row's visible card path, refused when it leaves the wiki or is hidden."""
    if not isinstance(rel, str) or not rel or Path(rel).is_absolute():
        return None
    live = root / rel
    if live.is_symlink():
        return None
    try:
        inside = live.resolve().relative_to(wiki_root)
    except ValueError:
        return None
    if any(part.startswith('.') for part in inside.parts):
        return None
    return live


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _live_sha(path: Path) -> str | None:
    try:
        return _sha(path.read_bytes())
    except FileNotFoundError:
        return None


def card_fields(text: str) -> tuple[dict, str, str]:
    """(frontmatter, status, managed block sourceHash) of card text."""
    meta, ok = parse_frontmatter(text)
    if not ok:
        meta = {}
    status = str(meta.get("status") or "").strip() or "generated"
    match = wiki_markers.AUTO_START_RE.search(text)
    return meta, status, (match.group(1) if match else "")


def source_freshness(root: Path, config: dict, job: dict) -> dict | None:
    """Check row-owned provenance; a row without ``sourceRevisions`` has none."""
    if "sourceRevisions" not in job:
        return None
    return yaml_scalars.check_card(
        {"sourceRevisions": job.get("sourceRevisions")}, root, yaml_scalars.allow_roots_of(config))


def review_policy_known(root, skip_paths=None, *, config=None):
    """Check Git observability for both the selected rules and the live publish rules."""
    from memvane.settings import api as settings
    from memvane.wiki.verify.review_queue import _skip_paths_of

    if config is None:
        config = (settings.find_project_config(str(root)) or {}).get('config') or {}
    if skip_paths is None:
        policy = _skip_paths_of(root, config)
    else:
        policy = settings.SkipPaths.policy(root, skip_paths, inherited=config.get('skipPaths') or ())
    return not (isinstance(policy, dict) and policy['ignoreCase'] is None)


def _excluded(root: Path, selected_route, text: str, job: dict) -> bool | None:
    """An old row may outlive a newly selected source-folder policy.

    Do not send an excluded raw source or a mixed-source card to a host model;
    the generated card stays recoverable and unverified. None is an unreadable policy.
    """
    if selected_route is None:
        return False
    from memvane.settings.api import excluded_source, SkipPaths
    decision = selected_route[0]
    skips = SkipPaths.policy(root, decision['recallSettings']['skipPaths'], physical=True)
    if not skips:
        return False
    if skips['ignoreCase'] is None:
        return None
    revisions = job.get('sourceRevisions')
    sources = job.get('sources')
    normalized = ([yaml_scalars.normalize_source_revision(item) for item in revisions]
                  if isinstance(revisions, list) else [])
    return (not card_sources_allowed(text, skips, include_declared=True)
            or not revisions
            or any(item is None or excluded_source(item['path'], skips) for item in normalized)
            or not isinstance(sources, list)
            or any(not isinstance(item, dict) or
                   (item.get('kind') == 'file' and
                    (not isinstance(item.get('path'), str) or excluded_source(item['path'], skips)))
                   for item in sources))


def _publish_sources_excluded(root, selected_route, text, job):
    if selected_route is None:
        return False
    found = qmd_config.find_project_config(str(root))
    if found.get('projectRoot') != str(root):
        return True
    # The selected reader can still be sealed to the pre-review settings.
    current = {'recallSettings': {'skipPaths': found['config'].get('skipPaths', [])}}
    return _excluded(root, (current, selected_route[1]), text, job)


_SOURCE_POLICY_UNAVAILABLE = 'source_policy_unavailable'


def _source_exclusion_outcome(root, config, selected_route, text, job, log_path):
    excluded = _excluded(root, selected_route, text, job)
    selected_paths = selected_route[0]['recallSettings']['skipPaths'] if selected_route else None
    if excluded is None or (not selected_paths and not review_policy_known(root, selected_paths, config=config)):
        return 'queued', _SOURCE_POLICY_UNAVAILABLE, False
    if excluded:
        log_verdict(log_path, {**base_record(job), 'result': 'skipped', 'reason': 'source_folder_excluded'})
        return 'done', 'source_folder_excluded', True
    return None


def _verify_attempt_identity(job_id, job, expected, engine, max_chars):
    from memvane.wiki.verify.verdict_proof import revisions_digest

    if job.get('_reviewRecovery'):
        return f'verify:{job_id}:review-recovery', _sha(job['_reviewRecovery'].encode())
    proof = _sha(json.dumps([expected, revisions_digest(job.get('sourceRevisions')), engine, max_chars]).encode())
    return f'verify:{job_id}:{engine}', proof


def _verify_input(attempt, invocation, max_chars):
    if (not isinstance(invocation, dict) or set(invocation) != {'model', 'prompt', 'template', 'effort'}
            or not isinstance(invocation['model'], str) or not invocation['model'].strip()
            or not all(isinstance(invocation[key], str) and len(invocation[key]) == 64
                       for key in ('prompt', 'template'))
            or invocation['effort'] is not None and not isinstance(invocation['effort'], str)):
        return None
    return {'engine': attempt['engine'], 'mode': attempt['mode'], 'selection': attempt['selection'],
            'adapter': 'builtin', 'invocation': invocation,
            'maxSourceChars': max_chars}


def _effective_verify_input(attempt, predicted, required, max_chars, released):
    """The input an automatic review runs with, or None when it may not run.

    A review reserved under an earlier release's prompt template runs once with the current
    template when every other recorded field matches and that template renders the recorded
    prompt from the current card and sources (``released``: its template and prompt hashes).
    """
    current = _verify_input(attempt, predicted, max_chars)
    if current is None or current == required:
        return current
    recorded = required.get('invocation') if isinstance(required, dict) else None
    if (not isinstance(recorded, dict) or recorded.get('template') == current['invocation']['template']
            or (recorded.get('template'), recorded.get('prompt')) not in released):
        return None
    moved = {'prompt': current['invocation']['prompt'], 'template': current['invocation']['template']}
    return current if {**required, 'invocation': {**recorded, **moved}} == current else None


def _review_attempts(compile_cfg, vcfg, job, cooled):
    producing = job.get('engine') if isinstance(job.get('engine'), str) else ''
    cli = engines.extractor_settings()['phaseClis']['verify']
    attempts, cross_mode, reason = plan_verify_attempts(compile_cfg, vcfg, producing, cooled, cli=cli)
    automatic = job.get('_autoReverify')
    retroactive = job.get('_retroReview')
    if attempts and automatic:
        required = automatic['input']
        attempts = [attempt for attempt in attempts if attempt['engine'] == required['engine']
                    and attempt['mode'] == required['mode']]
        reason = 'verify_input_changed'
    elif attempts and retroactive:
        attempts = [attempt for attempt in attempts if attempt['engine'] == retroactive['verifyEngine']]
        reason = 'verify_input_changed'
    return [{**item, 'selection': cross_mode} for item in attempts], cross_mode, reason


def _invoke_review_plan(root, compile_cfg, job, payload, attempts, required, max_chars, expected, job_id, claim_token):
    attempted = []
    for index, attempt in enumerate(attempts):
        engine = attempt['engine']
        payload['engine'] = engine
        builtin = attempt['argv'] == engines.builtin_adapter_argv(engine)
        payload['_qmd']['reasoningEffort'] = {
            'requested': qmd_config.resolve_reasoning_effort(compile_cfg, engine, 'verify'),
            'capabilityDeclared': builtin,
        }
        if required is not None:
            predicted = engines.planned_verify_invocation(engine, payload) if builtin else None
            released = {tuple(pair) for pair in engines.released_verify_prompts(payload)}
            required = _effective_verify_input(attempt, predicted, required, max_chars, released)
            if required is None:
                return None
        attempted.append(engine)
        key, proof = _verify_attempt_identity(job_id, job, expected, engine, max_chars)
        # The paid reservation must be written before invoking a provider (rule 1).
        result = engines.call_paid(root, engine, key, proof,
                                   lambda: engines.run_extractor(attempt['argv'], payload, payload['timeout'], root),
                                   claim_token=claim_token,
                                   single_entry=bool(job.get('_regenerationReview') or job.get('_reviewRecovery')))
        # Only a verified pre-spawn absence allows a different ordinary verifier.
        if result[2] != 127:
            return result, attempt, attempted, index + 1 < len(attempts), required
    return result, attempt, attempted, False, required


def _with_observed_verify_input(outcome, attempt, parsed, requested, required, max_chars):
    if outcome[0] != 'verdict':
        return outcome
    audit = parsed.get('_qmd')
    observed = (_verify_input(attempt, audit.get('verifyInvocation'), max_chars)
                if requested.get('capabilityDeclared') and isinstance(audit, dict) else None)
    if required is not None and observed != required:
        return 'done', 'verify_input_changed', True
    if observed is not None:
        outcome[1]['verifyInput'] = observed
    return outcome


def _paid_verdict(root: Path, config: dict, compile_cfg: dict, vcfg: dict, job: dict,
                  text: str, log_path, *, job_id, expected, claim_token):
    """One paid verification of ``text``.

    Returns ``('verdict', recorded)`` or a closing ``(state, reason, processed)``.
    """
    max_chars = int(compile_cfg.get("maxSourceChars", 12000) or 12000)
    snapshot_sources, freshness, span_evidence = snapshot_revision_evidence(root, config, job, max_chars)
    if freshness is not None and freshness.get("state") != wiki_markers.FRESH:
        stale = freshness.get("state") == wiki_markers.STALE
        log_verdict(log_path, {**base_record(job), "result": "skipped" if stale else "deferred",
                               "reason": "source_changed_before_verify",
                               "freshnessReason": freshness.get("reason", "")})
        # A newer revision has its own refresh event and compile; this row is spent.
        return ("done", "stale_revision", True) if stale else ("queued", "source_unknown", False)
    transient_sources: list[str] = []
    sources = load_sources(root, job, max_chars, initial_sources=snapshot_sources,
                           transient_errors=transient_sources)
    if not sources:
        if transient_sources:
            log_verdict(log_path, {**base_record(job), "result": "deferred",
                                   "reason": "source_unreadable_before_verify"})
            return "queued", "source_unknown", False
        # 원문 없이는 대조 불가 — generated로 남겨 미검수 배지가 유지되게 한다. 원문 소실
        # 카드의 보관 후 삭제는 SessionStart `wiki_lifecycle`이 기록된 `sourceRevisions`로 판정한다.
        log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "source_missing"})
        return "done", "source_missing", True

    cooled = cooling_engines(root)
    attempts, cross_mode, empty_reason = _review_attempts(compile_cfg, vcfg, job, cooled)
    if empty_reason == 'verify_input_changed' and not attempts:
        return 'done', empty_reason, True
    required = (job.get('_autoReverify') or {}).get('input')
    if not attempts:
        log_verdict(log_path, {**base_record(job), "result": "deferred", "reason": empty_reason,
                               "crossEngine": cross_mode, "enginesCooling": sorted(cooled)})
        # CLI 설치나 cooldown 상태가 바뀌면 다시 검수할 수 있다.
        return "queued", empty_reason, False

    timeout = int(vcfg.get("timeout", 120) or 120)
    payload = {
        "task": "verify",
        "cwd": str(root),
        "engine": attempts[0]["engine"],
        "card": {"path": job["targetPath"], "content": text},
        "sources": sources,
        "timeout": timeout,
        "_qmd": {"reasoningEffort": {}},
    }
    invoked = _invoke_review_plan(root, compile_cfg, job, payload, attempts, required, max_chars,
                                  expected, job_id, claim_token)
    if invoked is None:
        return 'done', 'verify_input_changed', True
    (parsed, reason, returncode), attempt, attempted, has_more, required = invoked
    if returncode == 127:
        log_verdict(log_path, {**base_record(job), "result": "deferred", "reason": "extractor_unavailable",
                               "crossEngine": cross_mode, "enginesAttempted": attempted,
                               "enginesCooling": sorted(cooled)})
        return "queued", "extractor_unavailable", False
    engine = attempt["engine"]
    verified_mode = attempt["mode"]
    # 실패 행에는 `attemptedMode`만 쓴다 — 실패한 시도의 mode는 달성한 것이 아니다.
    requested = payload["_qmd"]["reasoningEffort"]
    provenance = {
        "engine": engine,
        "attemptedMode": verified_mode,
        "crossEngine": cross_mode,
        "enginesAttempted": attempted,
        "enginesCooling": sorted(cooled),
        "_qmd": {"reasoningEffort": engines.reasoning_effort_audit(
            parsed.get("_qmd", {}).get("reasoningEffort")
            if isinstance(parsed, dict) and isinstance(parsed.get("_qmd"), dict) else {},
            requested.get("requested"),
            capability_declared=requested.get("capabilityDeclared") is True,
        )},
    }
    if reason:
        return _failed_verification(root, vcfg, job, attempt, has_more, provenance, reason, log_path)
    outcome = _validated_verdict(root, vcfg, job, attempt, has_more, provenance, parsed, span_evidence, log_path)
    return _with_observed_verify_input(outcome, attempt, parsed, requested, required, max_chars)


def _failed_verification(root, vcfg, job, attempt, has_more, provenance, reason, log_path):
    if reason in (LIMIT_REASON, TRANSPORT_WAIT_REASON, 'paid_attempt_raced', 'unconfirmed_extractor_exit'):
        log_verdict(log_path, {**base_record(job), 'result': 'deferred', 'reason': reason, 'engine': attempt['engine']})
        return 'queued', reason, False
    if reason == 'paid_attempt_stalled':
        if job.get('_reviewRecovery'):
            return 'dropped', 'review_recovery_interrupted', True
        log_verdict(log_path, {**base_record(job), 'result': 'skipped', 'reason': 'requeue_exhausted', 'engine': attempt['engine']})
        terminal = 'regeneration_first_review_exhausted' if job.get('_regenerationReview') else 'requeue_exhausted'
        return 'dropped', terminal, True
    processed, preserve = defer_or_drop(root, vcfg, job, attempt, has_more, provenance, reason, log_path)
    return ("queued", reason, False) if preserve else ("done", reason, processed)


def _validated_verdict(root, vcfg, job, attempt, has_more, provenance, parsed, span_evidence, log_path):
    from memvane.wiki.verify.verdict_proof import inconclusive_reason_class

    engine, verified_mode = provenance['engine'], attempt['mode']
    verdict = parsed.get("verdict") if isinstance(parsed, dict) else None
    claims = parsed.get("claims") if isinstance(parsed, dict) and isinstance(parsed.get("claims"), list) else []
    # **`pass`는 근거를 요구한다.** `pass`가 `status: verified`의 유일한 입구이고 근거 0인
    # `pass`는 "무관한 요약이 trusted 카드가 된다"다. 퇴화한 출력은 판정이 아니라
    # `invalid_verdict`이며 카드를 건드리지 않는다. `supported`/`quote` 값까지는 보지 않는다
    # (프롬프트가 모델에 맡긴 규칙을 재구현하는 것이고 거짓말하는 adapter를 막지 못한다).
    if verdict not in VERDICT_VALUES or (
            verdict == "pass" and not any(isinstance(item, dict) and item for item in claims)):
        processed, preserve = defer_or_drop(root, vcfg, job, attempt, has_more, provenance,
                                            "invalid_verdict", log_path)
        return ("queued", "invalid_verdict", False) if preserve else ("done", "invalid_verdict", processed)
    reasons = parsed.get("reasons") if isinstance(parsed.get("reasons"), list) else []
    reason_field = ({'inconclusiveReasonClass': inconclusive_reason_class(reasons, claims)}
                    if verdict == 'inconclusive' else {})
    reasons = [str(item)[:200] for item in reasons[:5]]
    # 기존 pass claims의 정확한 인용만 코드로 위치시킨다(추가 유료 호출 없음).
    spans = source_spans.derive_spans(claims, span_evidence) if verdict == "pass" else []
    return "verdict", {"verdict": verdict, "claims": claims, "reasons": reasons, "spans": spans,
                       "engine": engine, "mode": verified_mode, "provenance": provenance, **reason_field}


def _prepare_pass_intent(job, live, wiki_root, rendered, recorded, record, log_path,
                         checkout, bound, engine, mode):
    intent_path = None
    if checkout is not None and isinstance(job.get('sourceFingerprints'), dict):
        capture, gate_reason = _provenance_gate(job, checkout)
        if capture is not None:
            from memvane.store import api as values
            result = dict(cardSha=_sha(rendered.encode('utf8')), viewId=capture['viewId'],
                          targetPath=live.resolve().relative_to(wiki_root).as_posix(),
                          expectedTargetHash=job.get('expectedTargetHash') if job.get('kind') == 'replace' else None,
                          sourceFingerprints=job['sourceFingerprints'], sourceSpans=bound,
                          verifiedMode=mode, verifyEngine=engine, producingEngine=job.get('engine', ''))
            digests = values.provenance_digests(
                {'verdict': 'pass', 'claims': recorded["claims"], 'reasons': recorded["reasons"]}, result)
            if digests is not None:
                try:
                    intent_path = _write_compile_intent(checkout, result, *digests)
                except (OSError, RuntimeError, ValueError):
                    log_verdict(log_path, {**record, 'result': 'deferred',
                                           'reason': 'provenance_intent_write_failed'})
                    return None, ("queued", "provenance_intent_write_failed", False)
            else:
                gate_reason = 'provenance_value_invalid'
        if gate_reason:
            log_verdict(log_path, {**base_record(job), 'result': 'skipped', 'reason': gate_reason})
    return intent_path, None


def _commit_verified_image(root, config, job, live, wiki_root, rendered, expected, store, authorize, recorded):
    from memvane.wiki.pipeline import api as pipeline

    auto = job.get('_autoReverify') or job.get('_retroReview')
    # The source-folder check and the publish share one card lock, so an exclusion cannot land between them.
    with _card_locks(root)():
        if auto and (authorize is None or not authorize()):
            return 'queued', 'claim_lost', False
        if auto and (live.lstat().st_ino != auto['inode'] or not _published_generation_matches(store, job)):
            return 'done', 'card_identity_changed', True
        if auto and _check_freshness_for_discard(root, config, job) != 'fresh':
            return 'deferred', 'publish_held', False
        excluded = _PUBLISH_EXCLUDED.get()
        if excluded is not None:
            observed = excluded()
            if observed is None:
                return 'queued', _SOURCE_POLICY_UNAVAILABLE, False
            if observed:
                return 'done', 'source_folder_excluded', True
        # Rule 1: report a completed review only after its publish CAS commits.
        review = {'verdict': 'pass', 'result': 'verified', 'engine': recorded['engine'],
                  'ts': recorded.get('ts'), 'reasons': recorded.get('reasons', [])}
        return pipeline.publish_card(root, wiki_root, live.resolve().relative_to(wiki_root), rendered,
                                     expected_target_sha=expected, lock_context=nullcontext,
                                     transition={'role': 'verify_pass', 'sourceRevisions': job.get('sourceRevisions'),
                                                 'review': review})


def _supersede_unused_intent(path):
    if path is not None:
        _supersede_compile_intent(path)


def _publish_pass(root, config, job, live, wiki_root, text, expected, recorded, record, log_path, checkout,
                  remember=None, *, now=None, store=None, authorize=None, selected_route=None):
    """Publish the stamped bytes; ``remember`` keeps them on the row so a resumed row
    publishes (or recognizes) the very same bytes."""
    if recorded.get('exchangeHeld') is True and store is not None and not store.probe_card_exchange(wiki_root, live):
        return 'queued', 'publish_exchange_unsupported', False
    engine, mode = recorded["engine"], recorded["mode"]
    bound = source_spans.bind_to_card(recorded["spans"], text) if recorded["spans"] else []
    rendered = recorded.get("rendered")
    if not isinstance(rendered, str):
        rendered = render_verification_text(text, "verified", engine, mode, yaml_scalars.card_body_hash(text),
                                            bound or None, now if now is not None else datetime.now(timezone.utc))
        if rendered is None:
            log_verdict(log_path, {**record, "result": "stamp_failed", "stampStatus": "verified"})
            return "done", "stamp_render_failed", True
        if remember is not None:
            # Rule 1 for automatic reviews: recovery needs this exact image before publish.
            saved = remember({**recorded, "rendered": rendered})
            if not saved and job.get('_autoReverify'):
                return 'queued', 'claim_lost', False
    intent_path, early = _prepare_pass_intent(job, live, wiki_root, rendered, recorded, record, log_path,
                                              checkout, bound, engine, mode)
    if early is not None:
        return early
    check = _PUBLISH_EXCLUDED.set(lambda: _publish_sources_excluded(root, selected_route, text, job))
    try:
        outcome = _commit_verified_image(root, config, job, live, wiki_root, rendered, expected, store, authorize,
                                         recorded)
        if isinstance(outcome, tuple):
            _supersede_unused_intent(intent_path)
            if outcome[1] == 'source_folder_excluded':
                log_verdict(log_path, {**record, 'result': 'publish_held', 'reason': 'source_folder_excluded'})
            return outcome
        state = outcome.state
        # A publish aborts with a reason only when the file system cannot exchange (``exchange_unsupported``).
        cause = (outcome.reason or state) if state == 'aborted' else state
    except (OSError, ValueError, sqlite3.Error):
        state = cause = 'write_failed'
    finally:
        _PUBLISH_EXCLUDED.reset(check)
    if state != 'published':
        _supersede_unused_intent(intent_path)
        if state in ('write_failed', 'aborted'):
            # The verdict is recorded on the row; the retry publishes without paying again.
            # ``exchange_unsupported`` keeps the row too: the card stays as it is until the
            # file system can exchange, and no pass pays for the review again.
            log_verdict(log_path, {**record, 'result': 'publish_pending', 'reason': cause})
            if cause == 'exchange_unsupported' and remember is not None:
                remember({**recorded, 'rendered': rendered, 'exchangeHeld': True})
            return "queued", "publish_" + cause, False
        log_verdict(log_path, {**record, "result": "skipped", "reason": "changed_during_verify"})
        return "done", "changed_during_verify", True
    reindex_wiki(root, config)
    wake_pending_retirement(root)
    log_verdict(log_path, {**record, "cardSha256": expected, "result": "verified", "sourceSpans": len(bound)})
    _save_review_verdict(root, job, expected, verdict="pass", result="verified",
                         reasons=recorded.get("reasons"), engine=engine, ts=record.get("ts"), store=store)
    return "done", "verified", True


def _stale_after_verdict(root: Path, store, config: dict, job: dict, expected: str,
                         recorded: dict, record: dict, log_path) -> tuple[str, str, bool] | None:
    freshness = source_freshness(root, config, job)
    if freshness is None or freshness.get("state") == wiki_markers.FRESH:
        return None
    stale = freshness.get("state") == wiki_markers.STALE
    automatic = job.get('_autoReverify') or job.get('_retroReview')
    if stale and not automatic:
        _persist_paid_verdict(root, store, job, expected, recorded,
                              publish_held="source_changed_during_verify", ts=record.get("ts"),
                              preserve_streak=recorded.get("verdict") in ("fail", "inconclusive"))
    log_verdict(log_path, {**record, "result": "skipped" if stale else "deferred",
                           "reason": "source_changed_during_verify",
                           "freshnessReason": freshness.get("reason", "")})
    if stale and automatic and recorded.get('verdict') == 'pass':
        return 'deferred', 'publish_held', False
    return ("done", "stale_revision", True) if stale else ("queued", "source_unknown", False)


def _is_discarded_auto_card(text: str) -> bool:
    meta, valid = parse_frontmatter(text)
    return bool(valid and str(meta.get("status") or "").strip() == "discarded"
                and yaml_scalars.auto_writable_text(text)[0])


def _host_discard_state(root: Path, host_cache: dict | None) -> tuple[bool, object]:
    """Lazily verify all installed host bundles support Stage C at most once per run."""
    if host_cache is not None and "result" in host_cache:
        return host_cache["result"]
    from memvane.route import api as route_api
    try:
        roots, fingerprint = route_api.check_host_bundles(root, mode='fresh_and_cache', prefix='wiki',
                                                          include_dev=False)
        outcome: tuple[bool, object] = (True, (roots, fingerprint))
    except (OSError, ValueError) as exc:
        outcome = (False, str(exc) or 'wiki_host_inventory_unavailable')
    if host_cache is not None:
        host_cache["result"] = outcome
    return outcome


def _record_raw_verdict(store, row: dict, token: str, job: dict, expected: str, recorded: dict) -> bool:
    """Persist raw paid verdict per Design §1.2 (preserving prior negativeStreak on negative review)."""
    if (job.get('_autoReverify') or job.get('_retroReview') or job.get('kind') == 'replace'
            or recorded.get('verdict') != 'pass'):
        return store.record_verify_verdict(row['jobId'], token, recorded)
    from memvane.wiki.verify.verdict_proof import build_verdict_row
    proof, verdict_row = build_verdict_row(
        str(job.get('targetPath') or ''), expected, job.get('sourceRevisions'),
        verdict='pass', result='publish_held', reasons=recorded.get('reasons'),
        engine=recorded.get('engine'),
        produced_by=job.get('engine') if isinstance(job.get('engine'), str) else None,
        ts=now_iso(), job_kind='review', pending_publish=True, recorded=recorded,
    )
    if proof is None or verdict_row is None:
        return store.record_verify_verdict(row['jobId'], token, recorded)
    # 1번 기준: review+pass 원시 판정은 claim 검증과 negativeStreak 소거를 단일 트랜잭션으로 확정한다.
    return store.record_verify_verdict_and_suppression(
        row['jobId'], token, recorded, str(job.get('targetPath') or ''), proof, verdict_row)


def _kept_card_changed(root, config, store, job, expected, recorded):
    live = _live_target(root, _wiki_root(root, config), job.get('targetPath'))
    if live is None or not _published_generation_matches(store, job) or _live_sha(live) != expected:
        return 'done', 'card_identity_changed', True
    if live.lstat().st_ino != recorded.get('verifyInode'):
        return 'done', 'card_identity_changed', True
    freshness = _check_freshness_for_discard(root, config, job)
    if freshness == 'source_unknown':
        return 'queued', freshness, False
    return None if freshness == 'fresh' else ('done', freshness, True)


def _commit_kept_atomic(root, config, store, row: dict, token: str, job: dict, expected: str,
                        recorded: dict, record: dict, result_label: str, *,
                        negative_streak: dict | None = None, log_path=None,
                        extra_log: dict | None = None) -> tuple[str, str, bool]:
    from memvane.wiki.verify.verdict_proof import build_verdict_row
    target_path = str(job.get('targetPath') or '')
    proof, verdict_row = build_verdict_row(
        target_path, expected, job.get('sourceRevisions'),
        verdict=recorded['verdict'], result=result_label, reasons=recorded.get('reasons'),
        engine=recorded.get('engine'),
        produced_by=job.get('engine') if isinstance(job.get('engine'), str) else None,
        ts=record.get('ts'), job_kind='review', negative_streak=negative_streak, recorded=recorded,
    )
    if proof is not None and verdict_row is not None:
        try:
            # 1번 기준: 스트릭/판정과 done/kept 종결이 함께 커밋되지 않으면 재시도에서 이중 집계가 생긴다.
            checks = job.get('_autoReverify') or job.get('_retroReview') or (
                job.get('_publishOrigin') and recorded.get('verifyInode') is not None
                and recorded.get('verdict') == 'inconclusive')
            with _card_locks(root)() if checks else nullcontext():
                early = _kept_card_changed(root, config, store, job, expected, recorded) if checks else None
                if early is not None:
                    return early
                committed = store.commit_negative_kept_and_finish(
                    row['jobId'], token, target_path, proof, verdict_row)
        except (OSError, ValueError, sqlite3.Error):
            log_verdict(log_path, {**record, 'result': 'deferred', 'reason': 'streak_write_failed'})
            return 'queued', 'streak_write_failed', False
        if not committed:
            return 'queued', 'claim_lost', False
    log_verdict(log_path, {**record, 'result': result_label, **(extra_log or {})})
    return 'done', 'kept', True


def _check_freshness_for_discard(root: Path, config: dict, job: dict) -> str:
    freshness = source_freshness(root, config, job)
    if freshness is None or freshness.get("state") == wiki_markers.FRESH:
        return "fresh"
    return "stale_revision" if freshness.get("state") == wiki_markers.STALE else "source_unknown"


def _map_discard_outcome(root: Path, config: dict, store, token: str, row: dict, job: dict,
                         expected: str, rendered_sha: str, recorded: dict, record: dict,
                         result_label: str, host_fp: str, outcome: dict, log_path) -> tuple[str, str, bool]:
    state = outcome['state']
    if state == 'discarded':
        reindex_wiki(root, config)
        log_verdict(log_path, {**record, 'result': 'discarded', 'discardedCardSha256': rendered_sha})
        return 'done', 'discarded', True
    if state in ('stale_revision', 'source_unknown'):
        if state == 'stale_revision':
            _persist_paid_verdict(root, store, job, expected, recorded,
                                  publish_held='source_changed_during_verify', ts=record.get('ts'),
                                  preserve_streak=True)
            log_verdict(log_path, {**record, 'result': 'skipped', 'reason': 'source_changed_during_verify'})
            return 'done', 'stale_revision', True
        log_verdict(log_path, {**record, 'result': 'deferred', 'reason': 'source_changed_during_verify'})
        return 'queued', 'source_unknown', False
    if state == 'streak_invalidated':
        gen_id = outcome.get('genId')
        streak = (
            {'count': 1, 'jobId': row['jobId'], 'genId': gen_id, 'hostFingerprint': host_fp}
            if isinstance(gen_id, int) else None
        )
        return _commit_kept_atomic(root, config, store, row, token, job, expected, recorded, record, result_label,
                                   negative_streak=streak, log_path=log_path)
    return _map_discard_non_terminal(
        root, config, store, token, row, job, expected, recorded, record, result_label, outcome, log_path,
    )


def _map_discard_non_terminal(root, config, store, token: str, row: dict, job: dict, expected: str,
                              recorded: dict, record: dict, result_label: str,
                              outcome: dict, log_path) -> tuple[str, str, bool]:
    state = outcome['state']
    if state == 'fenced':
        log_verdict(log_path, {**record, 'result': 'deferred', 'reason': 'publish_fenced'})
        return 'queued', 'publish_fenced', False
    if state == 'conflict_user_edited':
        log_verdict(log_path, {**record, 'result': 'skipped', 'reason': 'changed_during_verify'})
        return 'done', 'changed_during_verify', True
    if state == 'claim_lost':
        return 'queued', 'claim_lost', False
    if state == 'wiki_hosts_changed':
        return _commit_kept_atomic(
            root, config, store, row, token, job, expected, recorded, record, result_label,
            log_path=log_path, extra_log={'discardBlocked': 'wiki_hosts_changed'},
        )
    # exchange_unsupported or discard_intent_pending: card stays generated, job closed done/kept.
    log_verdict(log_path, {**record, 'result': result_label, 'discardBlocked': outcome.get('reason')})
    return 'done', 'kept', True


def _execute_discard_exchange(root: Path, config: dict, store, token: str, row: dict, job: dict,
                              live: Path, wiki_root: Path, text: str, expected: str,
                              proof: str, gen_id: int | None, recorded: dict,
                              record: dict, result_label: str, host_roots, host_fp: str,
                              log_path, *, now=None) -> tuple[str, str, bool]:
    from memvane.route import api as route_api
    from memvane.wiki.verify.verdict_proof import build_verdict_row
    target_path = str(job.get('targetPath') or '')
    rendered = render_discard_text(text, now if now is not None else datetime.now(timezone.utc))
    if rendered is None:
        return _commit_kept_atomic(root, config, store, row, token, job, expected, recorded, record, result_label,
                                   log_path=log_path)
    rendered_sha = _sha(rendered.encode('utf-8'))
    produced_by = job.get('engine') if isinstance(job.get('engine'), str) else None
    d_proof, d_row = build_verdict_row(
        target_path, rendered_sha, job.get('sourceRevisions'),
        verdict=recorded['verdict'], result='discarded', reasons=recorded.get('reasons'),
        engine=recorded.get('engine'), produced_by=produced_by,
        ts=record.get('ts'), job_kind='review', displaced_card_sha256=expected, recorded=recorded,
    )
    k_proof, k_row = build_verdict_row(
        target_path, expected, job.get('sourceRevisions'),
        verdict=recorded['verdict'], result=result_label, reasons=recorded.get('reasons'),
        engine=recorded.get('engine'), produced_by=produced_by,
        ts=record.get('ts'), job_kind='review', recorded=recorded,
    )
    if None in (d_proof, d_row, k_proof, k_row):
        return _commit_kept_atomic(root, config, store, row, token, job, expected, recorded, record, result_label,
                                   log_path=log_path)
    wiki_rel = live.resolve().relative_to(wiki_root).as_posix()
    try:
        # 1번 기준: 교환·소유 정산·잡 종결 결과를 확인해야 discard/kept/재시도 분기가 정확하다.
        outcome = store.discard_card_exchange(
            root, wiki_root, target_path, rendered,
            expected_sha=expected, job_id=row['jobId'], claim_token=token,
            host_fingerprint=host_fp, verdict_proof=d_proof, verdict_row=d_row,
            kept_proof=k_proof, kept_row=k_row, wiki_rel=wiki_rel,
            expected_proof=proof, expected_gen_id=gen_id,
            verify_hosts=lambda: route_api.bundle_fingerprint(root, host_roots, include_dev=False) == host_fp,
            verify_freshness=lambda: _check_freshness_for_discard(root, config, job),
            lock_context=_card_locks(root),
        )
    except (OSError, ValueError, sqlite3.Error):
        log_verdict(log_path, {**record, 'result': 'deferred', 'reason': 'discard_write_failed'})
        return 'queued', 'discard_write_failed', False
    return _map_discard_outcome(
        root, config, store, token, row, job, expected, rendered_sha,
        recorded, record, result_label, host_fp, outcome, log_path,
    )


def _settle_negative_review(root: Path, config: dict, store, token: str, row: dict, job: dict,
                            live: Path, wiki_root: Path, text: str, expected: str,
                            recorded: dict, record: dict, log_path, host_cache: dict | None,
                            *, now=None) -> tuple[str, str, bool]:
    """Settle a valid FRESH negative ``kind: review`` verdict: 1st keeps + marks streak, 2nd discards."""
    result_label = 'inconclusive' if recorded['verdict'] == 'inconclusive' else 'kept'
    target_path = str(job.get('targetPath') or '')
    hosts_ok, host_info = _host_discard_state(root, host_cache)
    # P2-1: host bundle lookup may take up to 120s per host; recheck source freshness after it.
    post_host_stale = _stale_after_verdict(root, store, config, job, expected, recorded, record, log_path)
    if post_host_stale is not None:
        return post_host_stale
    if not hosts_ok:
        return _commit_kept_atomic(
            root, config, store, row, token, job, expected, recorded, record, result_label,
            log_path=log_path, extra_log={'discardBlocked': str(host_info)},
        )
    host_roots, host_fp = host_info
    from memvane.wiki.verify.verdict_proof import revision_proof_digest
    proof = revision_proof_digest(expected, job.get('sourceRevisions'))
    if proof is None:
        return _commit_kept_atomic(root, config, store, row, token, job, expected, recorded, record, result_label,
                                   log_path=log_path)
    try:
        auto_ok = yaml_scalars.auto_writable_text(text)[0]
        decision = store.inspect_negative_streak(
            root, live, target_path, expected, proof, row['jobId'], host_fp, text,
            auto_writable=auto_ok,
        )
    except (OSError, ValueError, sqlite3.Error):
        log_verdict(log_path, {**record, 'result': 'deferred', 'reason': 'streak_write_failed'})
        return 'queued', 'streak_write_failed', False
    if decision['action'] == 'ambiguous':
        return _commit_kept_atomic(root, config, store, row, token, job, expected, recorded, record, result_label,
                                   log_path=log_path)
    if decision['action'] == 'first_negative' or job.get('_retroReview'):
        streak = {'count': 1, 'jobId': row['jobId'], 'genId': decision['genId'], 'hostFingerprint': host_fp}
        return _commit_kept_atomic(root, config, store, row, token, job, expected, recorded, record, result_label,
                                   negative_streak=streak, log_path=log_path)
    return _execute_discard_exchange(
        root, config, store, token, row, job, live, wiki_root, text, expected,
        proof, decision['genId'], recorded, record, result_label, host_roots, host_fp, log_path, now=now,
    )


def _settle_negative_verdict(root: Path, config: dict, store, token: str, row: dict, job: dict,
                             live: Path, wiki_root: Path, text: str, expected: str,
                             recorded: dict, record: dict, log_path, host_cache: dict | None,
                             *, now=None) -> tuple[str, str, bool]:
    if job.get('kind') == 'replace':
        result_label = "inconclusive" if recorded["verdict"] == "inconclusive" else "kept"
        log_verdict(log_path, {**record, "result": result_label})
        return "done", "kept", True
    if job.get('_reviewRecovery'):
        _save_review_verdict(root, job, expected, verdict=recorded['verdict'], result='kept',
                             reasons=recorded.get('reasons'), engine=recorded.get('engine'),
                             ts=now_iso(), store=store)
        return 'done', 'kept', True
    return _settle_negative_review(
        root, config, store, token, row, job, live, wiki_root, text, expected,
        recorded, record, log_path, host_cache, now=now,
    )


def _obtain_verdict(root: Path, config: dict, compile_cfg: dict, vcfg: dict, store, token: str,
                    row: dict, job: dict, text: str, expected: str, log_path, *,
                    inode=None) -> tuple[dict | None, tuple | None]:
    outcome = _paid_verdict(root, config, compile_cfg, vcfg, job, text, log_path,
                            job_id=row['jobId'], expected=expected, claim_token=token)
    if outcome[0] != 'verdict':
        return None, _finish_non_verdict(root, store, job, expected, outcome)
    recorded = outcome[1]
    if inode is not None:
        recorded['verifyInode'] = inode
    # Rule 1: the answer must survive a crash before settlement can proceed.
    if not _record_raw_verdict(store, row, token, job, expected, recorded):
        return None, ("queued", "claim_lost", False)
    # Rule 3: the committed raw verdict survives even if attempt cleanup is deferred.
    engines.complete_attempt(root, *_verify_attempt_identity(
        row['jobId'], job, expected, recorded['engine'], int(compile_cfg.get('maxSourceChars', 12000) or 12000)),
        claim_token=token)
    return recorded, None


def _published_generation_matches(store, job):
    origin = job.get('_publishOrigin')
    if not origin:
        return True
    lineage = store.current_image_lineage(job['targetPath'])
    if lineage:
        return lineage['originKey'] == origin or (lineage.get('ambiguous') and not job.get('_reviewRecovery'))
    generations = store.generation_records([job['targetPath']])
    return next((g.get('originKey') for g in reversed(generations) if g.get('originKey')), None) == origin


def _review_checkout(job, selected_route, log_path):
    checkout = None
    if selected_route is not None and isinstance(job.get('sourceFingerprints'), dict):
        from memvane.wiki.workspace import api as wiki_selected_laya
        try:
            checkout = wiki_selected_laya.schema3_checkout(selected_route)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            log_verdict(log_path, {**base_record(job), 'result': 'skipped',
                                   'reason': 'provenance_checkout_unavailable'})
    return checkout


def _read_review_image(store, row, job, live, log_path):
    inode = None
    if job.get('kind') == 'replace':
        blob = store.job_blob('verify', row['jobId'])
        try:
            text = blob.decode('utf-8') if blob is not None else None
        except UnicodeError:
            text = None
        if text is None or not candidate_matches_job(text, job):
            log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "replacement_invalid"})
            return None, ("done", "replacement_invalid", True)
        expected = job.get('expectedTargetHash')
        if _live_sha(live) != expected:
            log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "changed_before_verify"})
            return None, ("done", "changed_before_verify", True)
    else:
        try:
            with live.open('rb') as stream:
                inode = os.fstat(stream.fileno()).st_ino
                data = stream.read()
            text = data.decode('utf-8')
        except FileNotFoundError:
            log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "card_missing"})
            return None, ("done", "card_missing", True)
        except UnicodeError:
            log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "not_generated"})
            return None, ("done", "not_generated", True)
        except OSError:
            return None, ("queued", "card_unreadable", False)
        expected = _sha(data)
        if job.get('expectedTargetHash') not in (None, expected):
            log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "changed_before_verify"})
            return None, ("done", "changed_before_verify", True)
    return text, expected, inode


def process_row(root: Path, config: dict, compile_cfg: dict, vcfg: dict, store, token: str,
                row: dict, log_path, selected_route, *, now=None,
                host_cache: dict | None = None) -> tuple[str, str, bool]:
    """Settle one claimed row. Returns ``(state, reason, processed)`` for ``finish_verify_job``."""
    from memvane.wiki.verify.verdict_proof import inconclusive_fields

    job = row['payload']
    def authorized():
        return store.automatic_review_claim_current(row['jobId'], token)

    if (job.get('_autoReverify') or job.get('_retroReview')) and not authorized():
        return 'done', 'recheck_receipt_changed', True
    if not card_sources_allowed(job, report=True):
        return "queued", "source_policy_incompatible", False
    wiki_root = _wiki_root(root, config)
    live = _live_target(root, wiki_root, job.get("targetPath"))
    if live is None:
        log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "unsafe_target_path"})
        return "done", "unsafe_target_path", True
    recorded = job.get('_verdict')
    if not (isinstance(recorded, dict) and recorded.get('verdict') in VERDICT_VALUES):
        recorded = None
    if (recorded is not None and isinstance(recorded.get('rendered'), str)
            and _live_sha(live) == _sha(recorded['rendered'].encode('utf-8'))
            and _published_generation_matches(store, job)):
        # The publish landed before the run ended; settle the row without another write.
        reindex_wiki(root, config)
        wake_pending_retirement(root)
        log_verdict(log_path, {**base_record(job), "result": "verified_replay"})
        _save_review_verdict(root, job, job.get('expectedTargetHash'), verdict='pass', result='verified',
                             reasons=recorded.get('reasons'), engine=recorded.get('engine'), ts=now_iso(), store=store)
        return "done", "verified", True
    image = _read_review_image(store, row, job, live, log_path)
    if image[0] is None:
        return image[1]
    text, expected, inode = image
    if not _published_generation_matches(store, job):
        log_verdict(log_path, {**base_record(job), 'result': 'skipped', 'reason': 'publish_generation_changed'})
        return 'done', 'publish_generation_changed', True
    automatic = job.get('_autoReverify') or job.get('_retroReview')
    if isinstance(automatic, dict) and automatic.get('inode') != inode:
        return 'done', 'card_identity_changed', True
    if not card_sources_allowed(text, report=True):
        return "queued", "source_policy_incompatible", False
    meta, status, block_hash = card_fields(text)
    if status != "generated" or meta.get("createdBy") not in wiki_markers.CREATED_BY_NAMES:
        log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "not_generated"})
        return "done", "not_generated", True
    job_hash = str(job.get("sourceHash") or "")
    if job_hash and block_hash and job_hash != block_hash:
        log_verdict(log_path, {**base_record(job), "result": "skipped", "reason": "stale_job"})
        return "done", "stale_job", True
    exclusion = _source_exclusion_outcome(root, config, selected_route, text, job, log_path)
    if exclusion is not None:
        return exclusion
    if wiki_freshness.unresolved_pending_refreshes_strict(root) is None:
        return "queued", "refresh_unresolved", False
    checkout = _review_checkout(job, selected_route, log_path)
    if recorded is None:
        recorded, early = _obtain_verdict(
            root, config, compile_cfg, vcfg, store, token, row, job, text, expected, log_path, inode=inode,
        )
        if early is not None:
            return early
    record = {**base_record(job), "cardSha256": expected, **recorded["provenance"],
              "verifiedMode": recorded["mode"], "verdict": recorded["verdict"],
              "claims": len(recorded["claims"]), "reasons": recorded["reasons"],
              **inconclusive_fields(recorded['verdict'], recorded)}
    stale_outcome = _stale_after_verdict(root, store, config, job, expected, recorded, record, log_path)
    if stale_outcome is not None:
        return stale_outcome
    if recorded["verdict"] == "pass":
        return _publish_pass(root, config, job, live, wiki_root, text, expected, recorded, record,
                             log_path, checkout, now=now, store=store, selected_route=selected_route,
                             remember=lambda value: store.record_verify_verdict(row['jobId'], token, value),
                             authorize=authorized)
    return _settle_negative_verdict(
        root, config, store, token, row, job, live, wiki_root, text, expected,
        recorded, record, log_path, host_cache, now=now,
    )


def _drop_exhausted_claims(root: Path, store, exhausted: list[dict], log_path) -> int:
    ordinary = []
    for item in exhausted:
        payload = item['payload']
        # Rule 1: an exhausted automatic claim and its receipt close together.
        # A claim already closed by a concurrent verify.run() is settled, not an ordinary review to drop.
        if store.stop_exhausted_auto_review(item['jobId'], item['attempts'], already_settled=True):
            continue
        ordinary.append(item['jobId'])
        log_verdict(log_path, {**base_record(payload), 'result': 'skipped',
                               'reason': 'requeue_exhausted', 'attempts': item['attempts']})
        recorded = payload.get('_verdict')
        if isinstance(recorded, dict) and recorded.get('verdict') in ('fail', 'inconclusive'):
            _persist_paid_verdict(root, store, payload, str(payload.get('expectedTargetHash') or ''),
                                  recorded, ts=now_iso())
        else:
            _save_review_verdict(
                root, payload, payload.get('expectedTargetHash'),
                verdict=None, result='requeue_exhausted',
                reasons=['requeue_exhausted'], engine=None, ts=now_iso(), store=store,
            )
    # Rule 1: only still-claimed rows drop, so a row settled meanwhile keeps its terminal state.
    return store.drop_jobs('verify', ordinary, 'requeue_exhausted', claimed_only=True)


def _settlement_retry(job, state, reason, observed):
    delays = _SETTLEMENT_DELAYS.get(reason) if state == 'queued' else None
    if (delays is None and state == 'queued' and (job.get('_autoReverify') or job.get('_retroReview'))
            and reason in ('card_unreadable', 'refresh_unresolved', 'streak_write_failed', 'publish_write_failed')):
        delays = (0, 30, 120)
    if delays is None:
        return None
    previous = job.get('_settlementRetry') or {}
    count = previous.get('count', 0) + 1 if previous.get('reason') == reason else 1
    return {'reason': reason, 'count': count,
            'due': observed + delays[count - 1] if count <= len(delays) else None}


def _process_claimed_review(root, config, compile_cfg, vcfg, store, token, row, log_path, selected_route,
                            *, now, host_cache, limits):
    job = row['payload']
    if permanent_automatic_review_block(job, verify_provider_engines(compile_cfg, job), limits):
        return 'done', 'permanent_provider_gate', True, None
    previous_reason = row.get('reason')
    engine_environment = (verification_environment(root, compile_cfg, row['payload'].get('engine'))
                          if previous_reason in UNAVAILABLE_ENGINE_REASONS else None)
    state, reason, processed = process_row(root, config, compile_cfg, vcfg, store, token,
                                           row, log_path, selected_route, now=now,
                                           host_cache=host_cache)
    if reason == _SOURCE_POLICY_UNAVAILABLE:
        return state, reason, processed, None
    if previous_reason == 'settlement_only_final' and state == 'queued':
        # Rule 1: the final zero-cost claim must finish together with its receipt.
        if store.stop_exhausted_auto_review(row['jobId'], row['attempts']):
            return 'done', 'verify_settlement_exhausted', True, None
    retry = _settlement_retry(row['payload'], state, reason, time.time())
    exhausted = retry is not None and retry['due'] is None
    engine_missing = state == 'queued' and engine_environment is not None and reason == previous_reason
    if engine_missing:
        retry = {'reason': reason, 'engineEnvironment': engine_environment}
    automatic = row['payload'].get('_autoReverify') or row['payload'].get('_retroReview')
    if automatic and engine_missing and store.verify_never_entered(row['jobId'], reason):
        return 'deferred', 'auto_environment_wait', False, retry
    if (automatic and exhausted and reason == 'source_unknown'
            and (row['payload'].get('_verdict') or {}).get('verdict') == 'pass'):
        return 'deferred', 'publish_held', False, None
    if exhausted or engine_missing:
        log_verdict(log_path, {**base_record(row['payload']), 'result': 'skipped',
                               'reason': 'requeue_exhausted', 'lastFailure': reason})
        held = engine_missing and (row['payload'].get('kind') == 'replace' or row['payload'].get('_reviewRecovery'))
        state, reason, processed = 'deferred' if held else 'dropped', 'requeue_exhausted', True
    return state, reason, processed, retry


def _stop_disabled_rechecks(root):
    from memvane.wiki.pipeline import api as pipeline

    if not pipeline.pipeline_db_path(root).exists():
        return 0
    with pipeline.open_pipeline(root) as store:
        # Rule 2: only committed policy closures count toward the report.
        return store.stop_unpaid_auto_reviews('verify_disabled')


def run(
    root: Path, config: dict, compile_cfg: dict, produced_targets: list[str] | None = None, *, now=None
) -> dict:
    """Drain one bounded batch of verify rows.

    The caller checks compile eligibility. This run keeps the configured review
    budget and can expand it for just-produced targets up to VERIFY_PRODUCED_HARD_CAP.
    It takes those cards first and reserves one slot for an existing backlog.
    """
    result = {"processed": 0, "remaining": 0}
    vcfg = verify_cfg_of(compile_cfg)
    if not vcfg.get("enabled", True):
        return {**result, 'processed': _stop_disabled_rechecks(root)}
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.verify.review_queue import prepare_plan
    from memvane.wiki.workspace import api as wiki_selected_laya
    selected_route = wiki_selected_laya.selected(root)
    selected_paths = selected_route[0].get('recallSettings', {}).get('skipPaths') if selected_route else None
    if not review_policy_known(root, selected_paths, config=config):
        return result
    log_path = pipeline.audit_log(root, 'verify_log')
    max_per_run = max(1, min(
        int(engines.budget_of(compile_cfg).get("verifyPerRun", 3) or 3), settings_types.MAX_VERIFY_PER_RUN
    ))
    produced = {t for t in (produced_targets or []) if isinstance(t, str) and t}
    # 생산량은 모델 출력에서 유도된 값이므로 상한을 씌운다(VERIFY_PRODUCED_HARD_CAP).
    budget = max(max_per_run, min(len(produced), settings_types.VERIFY_PRODUCED_HARD_CAP))
    wiki_root = _wiki_root(root, config)
    try:
        with pipeline.open_pipeline(root) as store:
            recovery = store.recover_card_intents(root, wiki_root, lock_context=_card_locks(root),
                                                  orphan_predicate=_is_discarded_auto_card)
    except (OSError, ValueError, sqlite3.Error):
        return {**result, "remaining": 1, "reason": "publish_recovery_unavailable"}
    if recovery['discards'].get('rolledForward'):
        reindex_wiki(root, config)
    engines.refresh_provider_auth(root)
    token = uuid.uuid4().hex
    with pipeline.open_pipeline(root) as store:
        # Rule 1: an unpublished estimate must never admit plan-owned work.
        inventory_waiting = prepare_plan(root, config, store, selected_route, recovery['blockedTargets'])
        if inventory_waiting is None:
            return result
        environment = lambda job: verification_environment(root, compile_cfg, job.get('engine'))
        # Rule 3: an interrupted resume leaves the replacement in its deferred row.
        store.resume_environment_reviews(environment)
        # Rule 3: failure leaves the automatic job and receipt in their deferred state.
        store.resume_auto_reviews(environment, lambda job, publish: auto_resume_state(root, config, job, publish))
        recovered = store.recover_dead_claims('verify')
        # Rule 1: consider a correction only after the old claim is durably closed.
        if recovered['exhausted'] and _drop_exhausted_claims(root, store, recovered['exhausted'], log_path):
            result['reviewRecoveryPending'] = True
        limits = store.provider_limits()
        blocked = recovery['blockedTargets']
        observed = time.time()
        def eligible(job_id, job):
            planned = verify_provider_engines(compile_cfg, job)
            runnable = permanent_automatic_review_block(job, planned, limits) or store.job_provider_availability(
                'verify', job_id, planned, limits, observed)[0] == 'runnable'
            return (job.get('targetPath') not in blocked and verify_retry_due(job, observed) is None
                    and runnable)

        batch = store.claim_verify_batch(os.getpid(), token, budget=budget, produced=produced, eligible_job=eligible)
        returned = _drain_review_batch(root, config, compile_cfg, vcfg, store, token, batch, log_path,
                                       selected_route, result, now=now, limits=limits)
        if returned is None:
            return result
        if inventory_waiting or any(row['payload'].get('_autoReverify') for row in store.queued_jobs('verify')):
            batch['remaining'] = max(batch['remaining'], 1)
    return _verify_batch_result(result, batch, returned, blocked, budget, produced)


def _drain_review_batch(root, config, compile_cfg, vcfg, store, token, batch, log_path,
                        selected_route, result, *, now, limits):
    from memvane.wiki.workspace import api as wiki_selected_laya

    host_cache = {}
    returned = 0
    policy_unavailable = False
    try:
        for row in batch['claimed']:
            wiki_selected_laya.recheck(selected_route)
            state, reason, processed, retry = _process_claimed_review(
                root, config, compile_cfg, vcfg, store, token, row, log_path, selected_route,
                now=now, host_cache=host_cache, limits=limits,
            )
            if reason == _SOURCE_POLICY_UNAVAILABLE:
                policy_unavailable = True
                return None
            if processed:
                result['processed'] += 1
            if state == 'queued':
                returned += 1
            _finish_claim_report(store, token, row, state, reason, retry, result)
        return returned
    finally:
        # A policy hold returns the interrupted row and the unvisited claims without spending attempts.
        store.release_verify_claim(token, restore_attempts=policy_unavailable)


def _finish_claim_report(store, token, row, state, reason, retry, report):
    # Rule 1: only a durably closed ordinary claim can ask the compile owner to evaluate recovery.
    if store.finish_verify_job(row['jobId'], token, state, reason, retry=retry) and reason == 'requeue_exhausted':
        report['reviewRecoveryPending'] = True


def _verify_batch_result(result, batch, returned, blocked, budget, produced):
    result["remaining"] = batch['remaining'] + returned + len(blocked)
    result["budget"] = budget
    result["freshProcessed"] = batch['fresh']
    result["backlogProcessed"] = batch['backlog']
    if batch['superseded']:
        result["superseded"] = batch['superseded']
    # 모델 출력이 예산을 밀어올리려다 상한에 걸린 사실은 관측 가능해야 한다.
    if len(produced) > settings_types.VERIFY_PRODUCED_HARD_CAP:
        result["producedCapped"] = len(produced)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if os.environ.get("QMD_SANDBOX") or "--sandbox" in sys.argv:
        return 0
    found = qmd_config.find_project_config(args.cwd)
    root = Path(found["projectRoot"]).resolve()
    config = found["config"]
    compile_cfg = config.get("compile") if isinstance(config.get("compile"), dict) else {}
    if config.get("indexing") is not True or not qmd_config.compile_active(compile_cfg):
        return 0
    result = run(root, config, compile_cfg)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
