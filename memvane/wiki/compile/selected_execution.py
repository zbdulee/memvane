"""Selected wiki compile and retrieval execution."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
import re
import subprocess
import time

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.wiki.workspace.api import selected, recheck, queue_busy as _queue_busy, deferred_result
from memvane.wiki.workspace.types import DEFERRED_REASONS as _DEFERRED_REASONS

def wiki_matches(root: Path, wiki_root: Path, text: str, top_k: int,
                 cap_chars: int, *, bound=None):
    """Index candidates plus live unpublished cards, with bounded body reads."""
    bound = selected(root) if bound is None else bound
    if bound is None:
        raise ValueError('selected_compile_required')
    recheck(bound)
    approved = next(item['sourceRoot'] for item in bound[0]['collections']
                    if item['role'] == 'wiki')
    if str(wiki_root.resolve()) != approved:
        raise ValueError('selected_wiki_root_changed')
    if (type(top_k) is not int or not 1 <= top_k <= 20 or
            type(cap_chars) is not int or not 1 <= cap_chars <= 12000):
        raise ValueError('selected_wiki_retrieval_budget')
    from memvane.wiki.compile import wiki_compile_retrieval
    matches = wiki_compile_retrieval.matches(root, wiki_root, text, top_k,
                                             cap_chars, bound)
    recheck(bound)
    return matches


def _worker_failure_code(stderr):
    """Report a fixed exception category, never child stderr or a path."""
    if not isinstance(stderr, str):
        return 'worker_error'
    last = stderr.rstrip().splitlines()[-1:]  # stderr can contain private text
    match = re.match(r'^(?:[A-Za-z_][A-Za-z0-9_]*\.)*(ValueError|RuntimeError|OSError|PermissionError|ResourceDeferred)(?::|$)', last[0]) if last else None
    return {'ValueError': 'worker_value_error', 'RuntimeError': 'worker_runtime_error',
            'OSError': 'worker_os_error', 'PermissionError': 'worker_permission_error',
            'ResourceDeferred': 'worker_resource_deferred'}.get(match.group(1), 'worker_error') if match else 'worker_error'


def _compile_pass_summary(answer):
    """Counts and a fixed hold code from the worker's report."""
    summary = {'processed': answer['processed']}
    if answer.get('busy') is True:
        summary['hold'] = 'worker_busy'
        return summary
    remaining = answer.get('remaining')
    if type(remaining) is int and remaining >= 0:
        summary['sourceRemaining'] = remaining
    if answer.get('budgetDeferred') is True:
        summary['hold'] = 'extractor_budget'
    return summary


def run(project: Path):
    try:
        return _run(project)
    except ResourceDeferred as exc:
        return deferred_result(exc)


def _pending_reason(verify: Path, answer: dict, before, after) -> str:
    """Observed non-progress condition for a pending compile pass."""
    if answer.get('budgetDeferred') is True:
        return 'compile_extractor_budget'
    if before is None or after is None:
        return 'compile_backlog_unmeasured'
    if before == 0 and after == 0:
        return 'compile_verify_pending' if _queue_busy(verify) else 'compile_work_remaining'
    return 'compile_backlog_not_reduced'


def _needs_v1_migration(project: Path) -> bool:
    from memvane.wiki.pipeline import api as pipeline
    try:
        return bool(pipeline.needs_v1_migration(project))
    except (OSError, ValueError, sqlite3.Error):
        return False


def _has_pending_dedup(project: Path) -> bool:
    from memvane.wiki.pipeline import api as pipeline
    try:
        return bool(pipeline.dedup_queue(project))
    except (OSError, ValueError, sqlite3.Error):
        return False


def _progress_outcome(verify: Path, answer: dict, before, after) -> dict:
    verify_done = answer.get('verifyProcessed')
    verify_rem = answer.get('verifyRemaining')
    verify_progressed = type(verify_done) is int and verify_done > 0
    progressed = (answer.get('proofCursorAdvanced') is True
                  or verify_progressed
                  or (before is not None and after is not None and after < before))
    if progressed:
        backlog = after
        if after is not None and verify_progressed and type(verify_rem) is int and verify_rem >= 0:
            backlog = after + verify_rem
        return {'reason': 'compile_progress', 'backlog': backlog}
    return {'reason': _pending_reason(verify, answer, before, after)}


def _pre_worker_lifecycle(project: Path, source: Path, verify: Path, bound):
    """Run lifecycle before the worker unless 1.x migration must happen first."""
    if _needs_v1_migration(project):
        return True, None
    ran_lifecycle, unreviewed = _service_lifecycle(project, bound)
    if not ran_lifecycle or unreviewed:
        return False, None
    idle = _compile_idle(project, source, verify, bound)
    if idle is None:
        return False, {'state': 'deferred', 'reason': 'compile_refresh_ledger_unavailable'}
    if idle:
        # A lifecycle pass that left nothing to compile or verify skips the worker.
        return False, {'state': 'drained', 'processed': 0}
    return False, None


def _run(project: Path):
    """One bounded durable compile/verify pass; ACK only drained queues."""
    project = Path(project)
    if not project.is_absolute() or project.is_symlink() or not project.is_dir():
        return {'state': 'deferred', 'reason': 'selected_project_unavailable'}
    bound = selected(project)
    if bound is None or bound[0]['projectRoot'] != str(project):
        return {'state': 'deferred', 'reason': 'selected_compile_route_unavailable'}
    from memvane.wiki.workspace.api import safe_queue_path as _safe_queue_path
    from memvane.wiki.workspace import api as cp, types as ct
    source = _safe_queue_path(project, cp.rel(ct.SOURCE_QUEUE))
    verify = _safe_queue_path(project, cp.rel(ct.VERIFY_QUEUE))
    if source is None or verify is None:
        return {'state': 'deferred', 'reason': 'unsafe_compile_queues'}
    migrating, early = _pre_worker_lifecycle(project, source, verify, bound)
    if early is not None:
        return early
    # What this pass has to work off, counted before the worker recovers and claims. Events
    # the worker only then recovers into rows are not in it, so a first pass over more
    # recoveries than one run settles reads as no progress once (one attempt, a 5-second backoff).
    before = _backlog(project, source, bound)
    from memvane.kernel.bundle_paths import entry_argv
    proc = subprocess.run(
        entry_argv('wiki-compile-worker', '--cwd', str(project), '--json', '--flush-all'),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        env={**os.environ, 'QMD_RUNTIME_DISPATCH': '1'})
    recheck(bound)
    if proc.returncode:
        return {'state': 'deferred', 'reason': 'compile_worker_failed',
                'detail': _worker_failure_code(proc.stderr)}
    try:
        answer = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return {'state': 'deferred', 'reason': 'compile_worker_result_invalid'}
    if isinstance(answer, dict) and answer.get('state') == 'deferred':
        if (isinstance(answer.get('reason'), str)
                and answer['reason'] in _DEFERRED_REASONS | {'resource_deferred'}):
            return {'state': 'deferred', 'reason': answer['reason']}
        return {'state': 'deferred', 'reason': 'compile_worker_result_invalid'}
    if not isinstance(answer, dict) or type(answer.get('processed')) is not int:
        return {'state': 'deferred', 'reason': 'compile_worker_result_invalid'}
    if answer.get('busy') is True:
        # The worker could not take the compile run lock, even if it is free now.
        return {'state': 'deferred', 'reason': 'owner_busy',
                'compilePass': _compile_pass_summary(answer)}
    if migrating:
        _service_lifecycle(project, bound)
    idle = _compile_idle(project, source, verify, bound)
    if idle is None:
        return {'state': 'deferred', 'reason': 'compile_refresh_ledger_unavailable'}
    if not idle:
        # A finished job is not progress by itself: one that ends with its
        # refresh event neither resolved nor settled comes back on the next
        # pass. Progress is a smaller backlog or verified rows shrinking the queue.
        after = _backlog(project, source, bound)
        return {'state': 'pending', 'processed': answer['processed'],
                'compilePass': _compile_pass_summary(answer),
                **_progress_outcome(verify, answer, before, after)}
    return {'state': 'drained', 'processed': answer['processed']}


def _service_lifecycle(project, bound):
    from memvane.wiki.lifecycle import api as lifecycle
    from memvane.wiki.workspace import api as workspace
    from memvane.wiki.workspace.types import LIFECYCLE_SECONDS

    try:
        request = workspace.claim_lifecycle(project)
    except (OSError, ValueError):
        return False, 0
    deadline = time.monotonic() + LIFECYCLE_SECONDS - 5
    if request is None:
        if not _has_pending_dedup(project):
            return False, 0
        # Revive staged dedup pairs even without a new lifecycle request.
        _review_existing_cards(project, bound, {'trigger': 'session_start'},
                               {'dedupEligible': True, 'dedupScanPending': False}, deadline)
        return True, 0
    # Before the compile worker, so any source rows can compile in this pass.
    result = lifecycle.run_lifecycle(project)
    recheck(bound)
    if result.get('dedupEligible'):
        _review_existing_cards(project, bound, request, result, deadline)
    return True, int(result.get('unreviewedGenerated') or 0)


def _review_existing_cards(project, bound, request, result, deadline):
    from memvane.wiki.dedup import api as dedup
    from memvane.wiki.compile.api import local_duplicate_pairs
    from memvane.wiki.workspace import api as workspace

    try:
        delay = dedup.review(str(project), deadline=deadline, local_pairs=local_duplicate_pairs)
        if result.get('dedupScanPending'):
            delay = max(delay, 30)
        if delay:
            # A delayed offer updates the running wake's revision. The current
            # pass can ACK, and the successor reclaims the lifecycle request.
            workspace.request_lifecycle(bound[0], request.get('trigger') or 'session_start', delay=delay)
    except (OSError, ValueError, sqlite3.Error) as exc:
        dedup.log(f'DEFER: existing card review ({type(exc).__name__})')


def _backlog(project: Path, source: Path, bound):
    """Source rows, active refresh events and pending retirements; None if unknown.

    The verify queue is left out: its rows are rewritten when they are kept,
    and a pass that only has verify work left was never counted as progress.
    """
    from memvane.wiki.card import api as wiki_freshness
    from memvane.wiki.compile import refresh_settlement, supersession
    from memvane.settings.api import excluded_source
    try:
        unresolved = wiki_freshness.unresolved_pending_refreshes_strict(project)
        if unresolved is None:
            return None
        count = len(refresh_settlement.unsettled(project, [
            item for item in unresolved if not excluded_source(
                item['sourcePath'], bound[0]['recallSettings']['skipPaths'], wiki_source=True)]))
        from memvane.wiki.workspace import api as workspace
        count += len(workspace.read_queue(source))
        return count + supersession.pending_work(project)
    except Exception:
        return None


def _compile_idle(project: Path, source: Path, verify: Path, bound):
    """True when drained, None if unknown, or owner_busy when the run lock is held."""
    from memvane.wiki.compile import wiki_compile_worker as wcw
    run_lock = None
    try:
        if (source.parent / wcw.COMPILE_RUN_LOCK).exists():
            # A running worker moves rows between queues; hold its run lock so
            # none starts while the refresh ledger and both queues are read.
            run_lock = wcw.try_run_lock(project)
            if run_lock is None:
                raise ResourceDeferred('owner_busy')
        return _idle_locked(project, source, verify, bound)
    except OSError:
        return None
    finally:
        if run_lock is not None:
            os.close(run_lock)


def _idle_locked(project: Path, source: Path, verify: Path, bound):
    from memvane.wiki.card import api as wiki_freshness
    from memvane.wiki.pipeline import api as pipeline
    try:
        # Before the 1.x cutover marker the next worker pass still has the migration to run.
        if pipeline.needs_v1_migration(project):
            return False
    except (OSError, ValueError, sqlite3.Error):
        return None
    unresolved = wiki_freshness.unresolved_pending_refreshes_strict(project)
    if unresolved is None:
        return None
    # A selected policy may exclude a source after its old refresh event was
    # recorded. Keep the ledger for reversible re-enrollment, but do not hold
    # the selected compile wake open for a source the worker must not compile.
    from memvane.settings.api import excluded_source
    active_unresolved = [item for item in unresolved if not excluded_source(
        item['sourcePath'], bound[0]['recallSettings']['skipPaths'], wiki_source=True)]
    # An event whose compile attempt ended without a card stays unresolved for
    # recall; the compile wake has nothing left to do for it.
    from memvane.wiki.compile import refresh_settlement, supersession
    try:
        if supersession.pending_work(project) or refresh_settlement.unsettled(project, active_unresolved):
            return False
    except (OSError, ValueError, sqlite3.Error):
        return None
    return not (_queue_busy(source) | _queue_busy(verify))
