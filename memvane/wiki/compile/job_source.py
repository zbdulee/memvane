"""Observe the compile job's source path and checkout before extraction."""

from __future__ import annotations
import json

import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from memvane.settings import api as qmd_config, types as settings_types
from memvane.settings.api import select_collections
from memvane.wiki.card import api as wiki_freshness


JobOutcome = tuple[bool, bool, list[str]]


@dataclass(frozen=True)
class SourceTarget:
    relative_path: str
    path: Path
    collection: str


@dataclass(frozen=True)
class SourceRead:
    revision: dict
    source_bytes: bytes
    fingerprint_spec: dict | None
    pending_refresh: dict | None


def is_hidden_source_path(rel_path: str) -> bool:
    return any(part.startswith(".") for part in Path(rel_path).parts)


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


def validate_source(root: Path, config: dict, job: dict, selected_route,
                    record) -> SourceTarget | JobOutcome:
    """Resolve the queue's source within its configured compile collection."""
    from memvane.wiki.card.api import card_sources_allowed
    raw_source = job.get("source")
    source = raw_source if isinstance(raw_source, dict) else {}
    rel = source.get("path")
    if not isinstance(rel, str) or not rel:
        record("extractor_failed", "missing_source_path")
        return True, False, []
    try:
        rel = qmd_config.SkipPaths.physical_path(root, rel)
        src = root / rel
    except (OSError, ValueError):
        record("extractor_failed", "unsafe_source_path")
        return True, False, []
    if not qmd_config.is_source_text(src.name) or is_hidden_source_path(rel):
        record("extractor_failed", "invalid_source_scope")
        return True, False, []
    if not card_sources_allowed({'path': rel}, report=True):
        return False, True, []
    skip_paths = qmd_config.SkipPaths.for_generation(config, selected_route)
    try:
        policy = qmd_config.SkipPaths.policy(root, skip_paths, required=True)
    except settings_types.SkipPolicyUnavailable as exc:
        # Ending the job would lose it: its discovery baseline has already advanced.
        record('deferred', str(exc))
        return False, True, []
    if qmd_config.excluded_source(rel, policy):
        record('skipped', 'source_folder_excluded')
        return True, False, []
    selected = select_collections([str(src)], str(root), config) or {}
    collection = source.get("collection", "")
    if not collection or collection not in selected:
        record("extractor_failed", "invalid_source_scope")
        return True, False, []
    # enqueue와 **같은 판정**이어야 한다(config.COMPILE_SOURCE_ROLES) — 갈리면 큐에는
    # 들어가는데 worker가 매번 invalid_source_scope로 버리는 무한 왕복이 된다.
    # role `source`는 인덱싱되지 않을 뿐 compile 입력으로는 정상이다.
    roles = qmd_config.role_map(config)
    if qmd_config.collection_role(roles, collection) not in settings_types.COMPILE_SOURCE_ROLES:
        record("extractor_failed", "invalid_source_scope")
        return True, False, []
    return SourceTarget(rel, src, collection)


def capture_source(root: Path, job: dict, target: SourceTarget, checkout,
                   record) -> SourceRead | JobOutcome:
    """Bind one stable source read to its checkout and pending refresh."""
    checkout_capture = None
    if checkout is not None:
        try:
            checkout_capture = checkout.capture()
        except (OSError, RuntimeError, ValueError):
            # Unobservable checkout: no spec can bind this read. Keep the job
            # for a later pass instead of compiling without provenance.
            record("deferred", "checkout_unavailable")
            return False, True, []
    # Bind the ledger's latest unresolved event immediately before the stable
    # source capture.  A queue token is only transport metadata and may be stale
    # after a crash/replay; it never decides which edit this compile resolves.
    receipt = job.get("pendingRefresh")
    event_id = receipt.get("eventId") if isinstance(receipt, dict) else None
    bound_pending = wiki_freshness.latest_unresolved_pending(root, target.relative_path, event_id=event_id)
    stable_source = wiki_freshness.snapshot_bytes(target.path)
    observed_ns = time.time_ns()
    if stable_source is None:
        record("extractor_failed", "source_unreadable")
        return True, False, []
    revision_snapshot, source_bytes = stable_source
    source_revision = {
        "kind": "file",
        "path": target.relative_path,
        "collection": target.collection,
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
            record("deferred", "checkout_changed_during_read")
            return False, True, []
        except (OSError, RuntimeError, ValueError):
            record("deferred", "checkout_unavailable")
            return False, True, []
    return SourceRead(source_revision, source_bytes, fingerprint_spec, bound_pending)


def capture_current_source(root, config, job, target, checkout, record, *, source_job_id, claim_token):
    observed = capture_source(root, job, target, checkout, record)
    regeneration = job.get('_recheckRegeneration')
    if not regeneration:
        return observed
    cancel = 'regeneration_input_changed'
    if isinstance(observed, tuple):
        if observed[0] and not observed[1]:
            try:
                target.path.lstat()
            except FileNotFoundError:
                return reject_regeneration(root, source_job_id, claim_token, record, reason=cancel)
            except OSError:
                pass
        return observed
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.verify import api as wiki_verify

    guard = {**regeneration, 'sourceJobId': source_job_id}
    with pipeline.open_pipeline(root, readonly=True) as store:
        original_review = store.regeneration_job(guard)
    if (observed.revision['sha256'] != job.get('contentRevision')
            or not wiki_verify.regeneration_review_current(root, config, original_review, guard)):
        return reject_regeneration(root, source_job_id, claim_token, record, reason=cancel)
    return observed


def regeneration_candidates(root, wiki_root, guard, candidates):
    """Select an unambiguous identity through the same rules the card writer uses."""
    if not guard or not candidates:
        return candidates
    from memvane.wiki.compile import wiki_compile

    index = wiki_compile.build_identity_index(wiki_root)
    original = root / guard['targetPath']
    matching = [candidate for candidate in candidates if isinstance(candidate, dict)
                and wiki_compile.lookup_identity(candidate, index)[1] == [original]]
    return matching if len(matching) == 1 else None


def reject_regeneration(root, source_job_id, claim_token, record, *, reason='regeneration_candidate_rejected'):
    from memvane.wiki.pipeline import api as pipeline

    with pipeline.open_pipeline(root) as store:
        # Rule 1: a stale claim must not close the active regeneration.
        if not store.reject_regeneration_source(source_job_id, claim_token, reason):
            return False, True, []
    record('skipped', reason)
    return True, False, []


def is_same_file_source(item, rel: str) -> bool:
    """모델이 준 `sources` 항목이 큐 잡의 실제 소스와 같은 파일을 가리키는가.

    판정은 **경로만** 본다 — `collection`은 메타이고 소스를 식별하는 것은 경로다.
    (0.x의 dict 완전 일치는 `collection`이 다른 중복을 남겼다.)
    """
    if not isinstance(item, dict) or item.get("kind") != "file":
        return False
    return item.get("path") == rel


def bind_candidate_source(candidate, job, target, observed, payload, extracted_qmd):
    """Attach the worker's source evidence and producer identity to one candidate."""
    from memvane.wiki.compile import capacity
    from memvane.wiki.engines.api import reasoning_effort_audit

    # Only the worker can request the final pass or carry the capacity receipt.
    candidate.pop("budgetFinal", None)
    candidate.pop("budgetFinalReason", None)
    candidate.pop('_compileSibling', None)
    candidate.pop(capacity.BUDGET, None)
    if capacity.BUDGET in job:
        candidate[capacity.BUDGET] = job[capacity.BUDGET]
    file_source = {"kind": "file", "path": target.relative_path, "collection": target.collection}
    raw_sources = candidate.get("sources")
    model_sources = raw_sources if isinstance(raw_sources, list) else []
    if job.get('forceRecompile') is True:
        # The survivor refresh keeps only the proven source after a deletion.
        model_sources = []
    # The verifier always sees the queue's actual source before model hints.
    candidate["sources"] = [file_source] + [
        item for item in model_sources if not is_same_file_source(item, target.relative_path)
    ]
    candidate["authoritativeSources"] = [dict(file_source)]
    # These fields come from the queue and the stable read, outside model authority.
    candidate["sourceRevisions"] = [dict(observed.revision)]
    candidate.pop('sourceRefreshEventId', None)
    if observed.pending_refresh is not None:
        candidate["sourceRefreshEventId"] = observed.pending_refresh["eventId"]
    candidate["trigger"] = job.get("trigger", "post_tool_source")
    candidate["engine"] = job.get("engine", "")
    candidate.pop(SOURCE_FINGERPRINTS_KEY, None)
    if observed.fingerprint_spec is not None:
        candidate[SOURCE_FINGERPRINTS_KEY] = json.loads(json.dumps(observed.fingerprint_spec))
    candidate["_qmd"] = {
        "reasoningEffort": reasoning_effort_audit(
            extracted_qmd.get("reasoningEffort") if isinstance(extracted_qmd, dict) else {},
            payload["_qmd"]["reasoningEffort"].get("requested"),
            capability_declared=payload["_qmd"]["reasoningEffort"].get("capabilityDeclared") is True,
        )
    }
