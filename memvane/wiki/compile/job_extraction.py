"""Paid extraction attempts and the bounded retry for an over-budget answer."""

from __future__ import annotations

import json
import hashlib
import re
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from memvane.settings import api as settings
from memvane.wiki.card import api as wiki_freshness, types as wiki_markers
from memvane.wiki.engines.api import builtin_adapter_argv, call_paid, complete_attempt
from memvane.wiki.engines.types import LIMIT_REASON, TRANSPORT_WAIT_REASON
from memvane.wiki.pipeline.types import PAID_ATTEMPT_KIND
from memvane.wiki.workspace import api as workspace
from memvane.wiki.compile.job_source import JobOutcome, SourceTarget
from memvane.wiki.compile.backfill_work import CompileWork
from memvane.learning.api import emit_card_budget

SOURCE_JOB_ID = ContextVar('compile_source_job_id', default=None)
SOURCE_CLAIM = ContextVar('compile_source_claim', default=None)
_ENTRY_WAIT = frozenset(('resource_deferred', 'paid_attempt_raced', 'unconfirmed_extractor_exit'))


@dataclass(frozen=True)
class ExtractionPlan:
    engine: str
    payload: dict
    available: list[tuple[str, list[str] | None]]
    prior_attempts: list[str]
    timeout: int
    extractor: dict


@dataclass(frozen=True)
class Extracted:
    engine: str
    argv: list[str] | None
    payload: dict
    answer: object
    timeout: int


def _receipt(job, target: SourceTarget, revision, attempts):
    return {
        'source': {'path': target.relative_path, 'collection': target.collection},
        'revision': revision['sha256'],
        'selectedRoute': job.get('selectedRoute'),
        'engines': attempts,
    }


def _valid_receipt(receipt, expected, engines):
    return (
        isinstance(receipt, dict) and receipt.keys() == expected.keys()
        and receipt['source'] == expected['source']
        and receipt['selectedRoute'] == expected['selectedRoute']
        and isinstance(receipt['revision'], str)
        and re.fullmatch(r'[a-f0-9]{64}', receipt['revision']) is not None
        and isinstance(receipt['engines'], list)
        and all(isinstance(name, str) and name in engines for name in receipt['engines'])
        and len(set(receipt['engines'])) == len(receipt['engines'])
        and receipt['engines'] == sorted(receipt['engines'], key=engines.index)
    )


def fallback_attempts(job, target, revision, engines):
    """Read only attempts bound to the current source and route. None rejects the receipt."""
    receipt = job.get('_fallbackAttempts')
    if len(engines) == 1 or receipt is None:
        return []
    expected = _receipt(job, target, revision, [])
    if not _valid_receipt(receipt, expected, engines):
        return None
    if receipt['revision'] == expected['revision']:
        return list(receipt['engines'])
    job.pop('_fallbackAttempts', None)  # New bytes are a new extraction cycle.
    return []


def _attempt_payload(payload, compile_cfg, engine, argv):
    return {**payload, 'engine': engine, '_qmd': {'reasoningEffort': {
        'requested': settings.resolve_reasoning_effort(compile_cfg, engine, 'generation'),
        'capabilityDeclared': argv == builtin_adapter_argv(engine),
    }}}


def _admit_attempt(budget, fallback, job, target, revision, attempts, record):
    """Allow a call or persist the completed fallbacks for the next pass."""
    if budget is None or budget['remaining'] > 0:
        return True
    budget['deferred'] = True
    if fallback:
        job['_fallbackAttempts'] = _receipt(job, target, revision, attempts)
    record('deferred', 'extractor_budget_deferred')
    return False


def _attempt_identity(job, target, revision, engine, scope):
    proof = hashlib.sha256(json.dumps([
        target.collection, target.relative_path, revision['sha256'], revision['size'],
        job.get('selectedRoute'), engine, scope,
    ], sort_keys=True).encode()).hexdigest()
    return f'compile:{SOURCE_JOB_ID.get() or job.get("ts")}:{engine}:{scope}:{proof}', proof


def _attempt_candidates(plan, continuing, work, *, only_engine=None):
    for attempt_engine, attempt_argv in plan.available:
        cached = continuing and attempt_engine == work.state['engine']
        if only_engine is not None and attempt_engine != only_engine and not cached:
            continue
        if not cached and (continuing or attempt_argv is None or attempt_engine in plan.prior_attempts):
            continue
        yield attempt_engine, attempt_argv, cached


def _attempts(root, compile_cfg, job, target, revision, selected_route, plan, *,
              continuing, work, get_budget, run_extractor, record):
    extracted, reason, returncode = None, 'missing_extractor', 127
    engine, argv, payload = plan.engine, None, plan.payload
    attempts = list(plan.prior_attempts)
    fallback = len(plan.available) > 1
    regeneration = job.get('_recheckRegeneration')
    pinned_engine = job.get('engine') if regeneration else None
    quota_wait = transport_wait = False
    for attempt_engine, attempt_argv, cached in _attempt_candidates(plan, continuing, work, only_engine=pinned_engine):
        # The actual extraction is the trial. An unknown host may try the
        # remaining CLIs, with no health prompt and no repeated paid attempt.
        attempt_payload = _attempt_payload(payload, compile_cfg, attempt_engine, attempt_argv)
        if cached:
            extracted, reason, returncode = work.answer(), None, 0
        else:
            key, proof = _attempt_identity(job, target, revision, attempt_engine, 'generation')
            budget = get_budget()

            def invoke():
                if budget is not None:
                    budget['remaining'] -= 1
                return run_extractor(attempt_argv, attempt_payload, plan.timeout, root)

            extracted, reason, returncode = call_paid(
                root, attempt_engine, key, proof, invoke,
                admit=lambda: _admit_attempt(budget, fallback, job, target, revision, attempts, record),
                claim_token=SOURCE_CLAIM.get(), single_entry=bool(regeneration))
            if reason == 'extractor_budget_deferred':
                return None, None, None
            if reason == LIMIT_REASON:
                quota_wait = True
                continue
            if reason == TRANSPORT_WAIT_REASON:
                transport_wait = True
                continue
        attempts.append(attempt_engine)
        reason, stopped = _check_extraction_attempt(
            job, target, revision, selected_route, attempts, fallback, extracted, reason)
        if stopped:
            break
        if reason is None:
            engine, argv, payload = attempt_engine, attempt_argv, attempt_payload
            # Card and verify provenance names the CLI that returned the answer.
            job['engine'] = engine
            job.pop('_fallbackAttempts', None)
            break
    extracted, reason, returncode = _finish_attempts(
        job, target, revision, record, attempts, engine, extracted, reason, returncode,
        fallback=fallback, quota_wait=quota_wait, transport_wait=transport_wait,
    )
    return Extracted(engine, argv, payload, extracted, plan.timeout), reason, returncode


def _check_extraction_attempt(job, target, revision, selected_route, attempts, fallback, extracted, reason):
    if fallback and reason in _ENTRY_WAIT:
        # This host deferred. Retry it before trying the next host.
        job['_fallbackAttempts'] = _receipt(job, target, revision, attempts[:-1])
    workspace.recheck(selected_route)
    freshness, _ = wiki_freshness.compare_revision(target.path, revision)
    if reason in _ENTRY_WAIT or freshness != wiki_markers.FRESH:
        return reason, True
    if reason is None and not _has_candidates(extracted):
        reason = 'missing_candidates'
    return reason, False


def _finish_attempts(job, target, revision, record, attempts, engine, extracted, reason, returncode, *,
                     fallback, quota_wait, transport_wait):
    if fallback:
        record('extractor_attempts', 'selected' if reason is None else 'unknown_host_attempts',
               attemptedEngines=attempts, selectedEngine=engine if reason is None else None)
    if (quota_wait or transport_wait) and reason is not None and reason not in _ENTRY_WAIT:
        if fallback:
            job['_fallbackAttempts'] = _receipt(job, target, revision, attempts)
        hold = TRANSPORT_WAIT_REASON if transport_wait else LIMIT_REASON
        return None, hold, None
    return extracted, reason, returncode


def _has_candidates(answer):
    return isinstance(answer, dict) and isinstance(answer.get('candidates'), list)


def extract(root, compile_cfg, job, target, revision, selected_route, plan, *,
            continuing, work, get_budget, run_extractor, set_cooldown, record) -> Extracted | JobOutcome:
    answer, reason, returncode = _attempts(
        root, compile_cfg, job, target, revision, selected_route, plan,
        continuing=continuing, work=work, get_budget=get_budget, run_extractor=run_extractor, record=record)
    if reason in _ENTRY_WAIT:
        record('deferred', reason)
        return False, True, []
    if answer is None:
        return False, True, []
    freshness, _ = wiki_freshness.compare_revision(target.path, revision)
    if freshness != wiki_markers.FRESH:
        record('extractor_failed', 'source_changed_during_extract')
        return False, True, []
    if reason in (LIMIT_REASON, TRANSPORT_WAIT_REASON):
        record('deferred', reason)
        return False, True, []
    if reason == 'paid_attempt_stalled':
        record('skipped', reason)
        job['_backfillSkipped'] = True
        return True, False, []
    if len(plan.available) > 1 and reason is not None:
        record('skipped', 'unknown_host_exhausted')
        job['_backfillSkipped'] = True
        return True, False, []
    if returncode == 127:
        record('needs_extractor', 'extractor_unavailable')
        return False, True, []
    if reason:
        return _extract_failure(root, job, reason, plan.extractor, set_cooldown, record)
    if not _has_candidates(answer.answer):
        record('extractor_failed', 'missing_candidates')
        job['_backfillSkipped'] = True
        return True, False, []
    return answer


def _extract_failure(root, job, reason, extractor, set_cooldown, record):
    record('extractor_failed', reason)
    if reason in ('invalid_extractor_json', 'missing_candidates', 'extractor_configuration_failed'):
        job['_backfillSkipped'] = True
        return True, False, []
    cooldown_seconds = int(extractor.get('cooldownSeconds', 600) or 600)
    if not set_cooldown(root, cooldown_seconds):
        # Without the pause the next pass can re-bill the failing extractor.
        record('extractor_failed', reason, cooldownWriteFailed=True)
    return False, True, []


def complete_extraction(root, job, target, revision, engine):
    # Rule 3: closed source jobs also release their attempts through retention.
    complete_attempt(root, *_attempt_identity(job, target, revision, engine, 'generation'),
                     claim_token=SOURCE_CLAIM.get())


def extraction_retry_available(root, job, target, revision, engine):
    from memvane.wiki.pipeline import api as pipeline

    key, proof = _attempt_identity(job, target, revision, engine, 'generation')
    with pipeline.open_pipeline(root, readonly=True) as store:
        row = store.get_suppression(PAID_ATTEMPT_KIND, key)
    if row is None or row['bodyHash'] != proof:
        return False
    progress = row['payload']
    return not progress.get('terminal') and progress.get('segmentEntries', 2) < 2


_SPLIT_NEVER_CLEAN = frozenset(('merge-needed', 'rejected', 'conflict', 'deferred'))


def _split_expected(compile_round, splittable: list[dict], extracted_qmd) -> str:
    """Predict the original's final-pass write, which each split part must match."""
    originals = json.loads(json.dumps([card['_candidate'] for card in splittable],
                                      ensure_ascii=False))
    outcomes = compile_round(originals, extracted_qmd, check=True)[2]
    return outcomes[0] if outcomes and len(set(outcomes)) == 1 else 'written'


def _split_clean(outcomes: list[str], expected: str) -> bool:
    return bool(outcomes) and all(item == expected and item not in _SPLIT_NEVER_CLEAN
                                  for item in outcomes)


def _write_split(compile_round, splittable, extracted_qmd, extracted, max_cards):
    if not _has_candidates(extracted):
        return 0, 0, 'missing_candidates'
    candidates = extracted['candidates']
    parts = len(candidates)
    if not parts:
        return 0, parts, 'split_empty'
    if parts > max_cards:
        # A partial write would lose topics. The original covers them all.
        return 0, parts, 'split_exceeds_slots'
    expected = _split_expected(compile_round, splittable, extracted_qmd)
    # Each round binds writer metadata to its input. The checkpoint keeps the original split.
    predicted = compile_round(deepcopy(candidates), extracted.get('_qmd'), check=True)[2]
    if not _split_clean(predicted, expected):
        return 0, parts, 'split_not_writable'
    written, _, actual = compile_round(deepcopy(candidates), extracted.get('_qmd'),
                                       final_reason='split_part_over_budget', own_rejects=True)
    # A conflicting or failed part may be discovered only by the real writer.
    return written, parts, None if _split_clean(actual, expected) else 'split_not_writable'


def _run_split(root, answer, target, source_revision, work, partition, split_input, budget, run_extractor):
    regular = isinstance(work, CompileWork)
    payload = {**answer.payload, 'split': split_input}
    # Keep the legacy paid key readable. The source checkpoint separately binds the route.
    key, proof = _attempt_identity({}, target, source_revision, answer.engine, 'split:' + partition)
    if regular and _previous_split_entry(root, key, proof):
        work.begin_split(partition)  # Rule 1: an existing plausible send survives across resumes.
        return None, 'split_interrupted', (key, proof)
    if regular:
        work.begin_split(partition)  # Rule 1: save the split opportunity before reserving a paid slot.

    def invoke():
        if budget is not None:
            budget['remaining'] -= 1
        return run_extractor(answer.argv, payload, answer.timeout, root)

    extracted, reason, code = call_paid(root, answer.engine, key, proof, invoke, claim_token=SOURCE_CLAIM.get())
    if regular:
        if reason == 'paid_attempt_raced':
            return None  # The next claim checks the ledger before reusing this reservation.
        if reason in ('resource_deferred', LIMIT_REASON) or code == 127:
            if work.state.get('splitUsed'):
                work.release_split()  # Rule 1: the trusted non-entry does not consume the opportunity.
            return None
        if work.state.get('splitUsed'):
            work.remember_split(extracted, reason)  # Rule 1: commit before freshness checks or writing.
    return extracted, reason, (key, proof)


def _previous_split_entry(root, key, proof):
    from memvane.wiki.pipeline import api as pipeline

    with pipeline.open_pipeline(root, readonly=True) as store:
        entry = store.get_suppression(PAID_ATTEMPT_KIND, key)
    if entry is None or entry['bodyHash'] != proof:
        return False
    result = entry['payload']
    return bool(result.get('entered') or result.get('segmentEntries') or result.get('transport')
                or result.get('terminal'))


def _split_answer(root, splittable, answer, target, source_revision, work, max_cards, allow_extraction, budget,
                  run_extractor):
    cached = work.split_answer() if work is not None else None
    split_input = {'cards': [{k: v for k, v in card.items() if k != '_candidate'} for card in splittable[:20]]}
    partition = hashlib.sha256(json.dumps(split_input, sort_keys=True).encode()).hexdigest()
    regular = isinstance(work, CompileWork)
    previous = work.state.get('splitPartition') if regular else None
    if regular and work.state.get('splitUsed') and cached is None and isinstance(previous, str):
        key, proof = _attempt_identity({}, target, source_revision, answer.engine, 'split:' + previous)
        if not _previous_split_entry(root, key, proof):
            work.release_split()  # Rule 1: no paid reservation exists for the persisted partition.
    if regular and previous != partition:
        cached = None
    if max_cards <= 0:
        return None, 'cards_per_source_cap', None
    if cached is not None:
        return *cached, None
    if regular and work.state.get('splitUsed'):
        return None, 'split_interrupted', None
    if not allow_extraction or (budget is not None and budget['remaining'] <= 0):
        return None, 'extractor_budget_exhausted', None
    return _run_split(root, answer, target, source_revision, work, partition, split_input, budget, run_extractor)


def split_over_budget(root: Path, splittable, compile_round, extracted_qmd, *,
                      answer: Extracted, target: SourceTarget, source_revision, selected_route,
                      max_cards, work, allow_extraction, budget, run_extractor, record) -> bool:
    """Try one budgeted split and write the originals if any part fails."""
    written = parts = 0
    output = _split_answer(root, splittable, answer, target, source_revision, work, max_cards,
                           allow_extraction, budget, run_extractor)
    if output is None:
        return False
    extracted, split_reason, identity = output
    workspace.recheck(selected_route)
    freshness, _ = wiki_freshness.compare_revision(target.path, source_revision)
    if freshness != wiki_markers.FRESH:
        record('extractor_failed', 'source_changed_during_extract')
        return False
    if identity is not None and not isinstance(work, CompileWork):
        if work is not None:
            work.remember_split(extracted, split_reason)  # Rule 1: reuse this answer if the writer fails.
        if split_reason is None:
            complete_attempt(root, *identity, claim_token=SOURCE_CLAIM.get())  # Rule 3: retention also reaps it.
    if split_reason is None:
        written, parts, split_reason = _write_split(compile_round, splittable, extracted_qmd, extracted, max_cards)
    if split_reason is not None:
        written_original, _, original_outcomes = compile_round(
            [card['_candidate'] for card in splittable],
            extracted_qmd, final_reason=split_reason)
        written += written_original
        written_titles = [
            str(card.get('title') or '')[:120]
            for card, outcome in zip(splittable, original_outcomes)
            if outcome == 'written'
        ][:20]
        record('skipped', split_reason, splitParts=parts, writtenOriginals=written_titles)
    emit_card_budget(root, 'split' if split_reason is None else 'split_unavailable',
                     bound=selected_route, path=target.relative_path, reason=split_reason,
                     requested=len(splittable), parts=parts, written=written)
    return True
