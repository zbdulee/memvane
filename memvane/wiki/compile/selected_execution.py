"""Selected wiki compile and retrieval execution."""
from __future__ import annotations

from functools import partial
import json
import os
import sqlite3
from pathlib import Path
import re
import subprocess
import time

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.wiki.workspace.api import deferred_result, parse_ts, queue_busy as _queue_busy, recheck, selected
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


def _needs_wiki_migration(project: Path) -> bool:
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.compile.ledger_upgrade import upgrade_needed
    try:
        return bool(pipeline.needs_v1_migration(project)) or upgrade_needed(project)
    except (OSError, ValueError, sqlite3.Error):
        return False


def _has_pending_dedup(project: Path) -> bool:
    from memvane.wiki.pipeline import api as pipeline
    try:
        return bool(pipeline.dedup_queue(project))
    except (OSError, ValueError, sqlite3.Error):
        return False


def _lifecycle_early_result(lc: dict) -> dict:
    """Bounded outcome when compile/verify queues are idle but lifecycle has remaining/failed work."""
    if lc.get('failed'):
        return {'state': 'deferred', 'reason': lc.get('reason') or 'lifecycle_failed'}
    if lc.get('reason') == 'owner_busy':
        return {'state': 'deferred', 'reason': 'owner_busy'}
    if lc.get('progressed'):
        return {'state': 'pending', 'processed': 0, 'reason': 'compile_progress',
                'backlog': max(1, int(lc.get('remaining') or 1))}
    return {'state': 'pending', 'processed': 0,
            'reason': lc.get('reason') or 'lifecycle_work_remaining'}


def _progress_outcome(verify: Path, answer: dict, before, after, *, lifecycle=None) -> dict:
    verify_done = answer.get('verifyProcessed')
    verify_rem = answer.get('verifyRemaining')
    verify_progressed = type(verify_done) is int and verify_done > 0
    lc_incomplete = isinstance(lifecycle, dict) and lifecycle.get('incomplete') is True
    lc_progressed = lc_incomplete and not lifecycle.get('failed') and lifecycle.get('progressed') is True
    progressed = (answer.get('proofCursorAdvanced') is True
                  or verify_progressed
                  or (before is not None and after is not None and after < before)
                  or lc_progressed)
    if progressed:
        backlog = after
        if after is not None and verify_progressed and type(verify_rem) is int and verify_rem >= 0:
            backlog = after + verify_rem
        if backlog is not None and lc_incomplete:
            backlog += max(1, int(lifecycle.get('remaining') or 1))
        return {'reason': 'compile_progress', 'backlog': backlog}
    if lc_incomplete and lifecycle.get('reason'):
        return {'reason': lifecycle['reason']}
    return {'reason': _pending_reason(verify, answer, before, after)}


def _pre_worker_lifecycle(project: Path, source: Path, verify: Path, bound):
    """Run lifecycle before the worker unless 1.x migration must happen first."""
    if _needs_wiki_migration(project):
        return True, None, None
    lc = _run_service_lifecycle(project, bound)
    if lc['reason'] == 'owner_busy':
        return False, lc, {'state': 'deferred', 'reason': 'owner_busy'}
    if lc['failed'] and not lc['ran']:
        queues_idle = _compile_idle(project, source, verify, bound, include_lifecycle=False)
        if queues_idle is True:
            return False, lc, _lifecycle_early_result(lc)
        return False, lc, None
    if not lc['ran'] or lc['unreviewed']:
        return False, lc, None
    idle = _compile_idle(project, source, verify, bound, probe_publish=True)
    if idle is None:
        return False, lc, {'state': 'deferred', 'reason': 'compile_refresh_ledger_unavailable'}
    if idle:
        # A lifecycle pass that finished and left nothing to compile or verify skips the worker.
        return False, lc, {'state': 'drained', 'processed': 0}
    if lc['failed'] or lc['incomplete']:
        queues_idle = _compile_idle(project, source, verify, bound, include_lifecycle=False)
        if queues_idle is True:
            return False, lc, _lifecycle_early_result(lc)
    return False, lc, None


def _managed_queue_paths(project):
    from memvane.settings import api as settings, types as settings_types
    from memvane.wiki.compile.wiki_compile import existing_managed_dir
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.workspace import api as cp, types as ct

    try:
        config = settings.find_project_config(str(project))['config']
        wiki = config.get('wikiPath', settings_types.WIKI_REL)
        if ((project / wiki).is_symlink() or existing_managed_dir(project, wiki) is None
                or settings.compile_dir(project) is None):
            return None, None
        db = pipeline.pipeline_db_path(project)
        if db.exists() and not db.is_file():
            return None, None
        return (cp.safe_queue_path(project, cp.rel(ct.SOURCE_QUEUE)),
                cp.safe_queue_path(project, cp.rel(ct.VERIFY_QUEUE)))
    except (OSError, RuntimeError, TypeError, ValueError):
        return None, None


def _run(project: Path):
    """One bounded durable compile/verify pass; ACK only drained queues."""
    project = Path(project)
    if not project.is_absolute() or project.is_symlink() or not project.is_dir():
        return {'state': 'deferred', 'reason': 'selected_project_unavailable'}
    bound = selected(project)
    if bound is None or bound[0]['projectRoot'] != str(project):
        return {'state': 'deferred', 'reason': 'selected_compile_route_unavailable'}
    source, verify = _managed_queue_paths(project)
    if source is None or verify is None:
        return {'state': 'deferred', 'reason': 'compile_paths_unavailable'}
    migrating, lc, early = _pre_worker_lifecycle(project, source, verify, bound)
    if early is not None:
        return _quota_drained(project, bound, early) if early['state'] == 'drained' else early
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
                and answer['reason'] in _DEFERRED_REASONS | {
                    'resource_deferred', 'card_recovery_pending', 'compile_paths_unavailable', 'upgrade_owner_active',
                    'upgrade_failed'}):
            return {'state': 'deferred', 'reason': answer['reason']}
        return {'state': 'deferred', 'reason': 'compile_worker_result_invalid'}
    if not isinstance(answer, dict) or type(answer.get('processed')) is not int:
        return {'state': 'deferred', 'reason': 'compile_worker_result_invalid'}
    if answer.get('busy') is True:
        # The worker could not take the compile run lock, even if it is free now.
        return {'state': 'deferred', 'reason': answer.get('reason', 'owner_busy'),
                'compilePass': _compile_pass_summary(answer)}
    if migrating:
        lc = _run_service_lifecycle(project, bound)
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
                **_progress_outcome(verify, answer, before, after, lifecycle=lc)}
    return _quota_drained(project, bound, {'state': 'drained', 'processed': answer['processed']})


def work_availability(project: Path, config: dict, refreshes=(), *, now=None, verify_ready=True):
    """Selected worker and sync share the same provider plan for ledger backlog."""
    from memvane.wiki.compile.wiki_compile_worker import compile_provider_engines
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.verify.api import verification_environment, verify_provider_engines

    from memvane.wiki.engines import api as engines

    compile_cfg = config.get('compile') or {}
    verify_engines = (lambda job: verify_provider_engines(compile_cfg, job)) if verify_ready else None
    try:
        engines.refresh_provider_auth(project)
        with pipeline.open_pipeline(project, readonly=True) as store:
            from memvane.wiki.card.api import wiki_root_of
            blocked = store.blocked_card_targets(project, wiki_root_of(project, config))
            pending = ({**event, 'refreshAt': parse_ts(event.get('ts'))} for event in refreshes)
            return store.work_availability(source_engines=lambda job: compile_provider_engines(compile_cfg, job),
                                           verify_engines=verify_engines,
                                           refreshes=pending, now=now, blocked_targets=blocked,
                                           engine_context=lambda job: verification_environment(project, compile_cfg,
                                                                                                 job.get('engine')))
    except FileNotFoundError:
        return {'runnable': {'source': 0, 'verify': 0, 'refresh': len(refreshes)},
                'quotaOnly': {'source': 0, 'verify': 0, 'refresh': 0}, 'quotaVerifyTargets': [],
                'publishHeld': 0, 'settlementWaiting': 0, 'nextDue': None}


def _active_refreshes(project, bound, unresolved):
    """The unresolved events the current skipPaths leave to the compile worker.

    A selected policy may exclude a source after its old refresh event was
    recorded. Keep the ledger for reversible re-enrollment, but do not hold
    the selected compile wake open for a source the worker must not compile.
    An unreadable policy raises only while an event is still owed an attempt.
    """
    from memvane.settings import api as settings
    from memvane.settings.types import SkipPolicyUnavailable
    from memvane.wiki.compile import refresh_settlement

    try:
        policy = settings.SkipPaths.policy(project, bound[0]['recallSettings']['skipPaths'],
                                           physical=True, required=True)
    except SkipPolicyUnavailable:
        if refresh_settlement.unsettled(project, unresolved):
            raise
        return []
    return [item for item in unresolved if not settings.excluded_source(
        item['sourcePath'], policy, wiki_source=True)]


def _quota_work(project, bound, refreshes=None):
    from memvane.settings import api as settings
    from memvane.wiki.card import api as wiki_freshness
    from memvane.wiki.compile import refresh_settlement
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.verify import api as verify

    try:
        with pipeline.open_pipeline(project, readonly=True) as store:
            if not store.has_waiting_work():
                return None
    except FileNotFoundError:
        return None
    if refreshes is None:
        unresolved = wiki_freshness.unresolved_pending_refreshes_strict(project)
        if unresolved is None:
            raise ValueError('compile_refresh_ledger_unavailable')
        refreshes = _active_refreshes(project, bound, unresolved)
    config = settings.find_project_config(str(project))['config']
    ready = verify.review_policy_known(project, bound[0].get('recallSettings', {}).get('skipPaths'), config=config)
    work = work_availability(project, config, refresh_settlement.unsettled(project, refreshes), verify_ready=ready)
    work['reviewPolicyKnown'] = ready
    return work


def _quota_drained(project, bound, result):
    try:
        work = _quota_work(project, bound)
    except (OSError, ValueError, sqlite3.Error):
        return {'state': 'deferred', 'reason': 'compile_refresh_ledger_unavailable'}
    if work and work.get('writerWaiting') and work['nextDue'] is not None:
        return {**result, 'state': 'deferred', 'reason': 'writer_retry_wait', 'nextDue': work['nextDue']}
    if work and any(work['quotaOnly'].values()):
        return {**result, 'reason': 'provider_limit', 'nextDue': work['nextDue']}
    if work and work['settlementWaiting']:
        return {**result, 'reason': 'verify_settlement_wait', 'nextDue': work['nextDue']}
    return result


def _empty_lc(**overrides) -> dict:
    base = {'ran': False, 'unreviewed': 0, 'failed': False, 'incomplete': False,
            'progressed': False, 'reason': None, 'remaining': 0}
    base.update(overrides)
    return base


def _settle_lifecycle_result(project, bound, request, result, deadline) -> dict:
    from memvane.wiki.workspace import api as workspace
    if result.get('state') in ('failed', 'deferred'):
        if request is not None:
            workspace.claim_lifecycle(project, release=request)
        return _empty_lc(ran=True, failed=True, incomplete=True,
                         reason=result.get('reason') or 'lifecycle_failed', remaining=1)
    unreviewed = int(result.get('unreviewedGenerated') or 0)
    incomplete = result.get('incomplete') is True
    if result.get('dedupEligible'):
        _review_existing_cards(project, bound, request or {'trigger': 'session_start'}, result, deadline)
    if request is not None:
        # Hold the claim through judging and recording any vector continuation.
        workspace.claim_lifecycle(project, **({'release': request} if incomplete else {'ack': request}))
    if incomplete:
        return _empty_lc(
            ran=True, unreviewed=unreviewed, incomplete=True,
            progressed=result.get('progressed') is True,
            reason=result.get('incompleteReason') or 'lifecycle_incomplete',
            remaining=max(1, int(result.get('remainingEstimate') or 1)),
        )
    newer = workspace.claim_lifecycle(project, pending=True) is True
    return _empty_lc(
        ran=True, unreviewed=unreviewed, incomplete=newer,
        progressed=True if newer else (result.get('progressed') is True),
        reason='lifecycle_revision_arrived' if newer else None,
        remaining=1 if newer else 0,
    )


def _execute_lifecycle(project, bound, request, deadline) -> dict:
    from memvane.wiki.lifecycle import api as lifecycle
    from memvane.wiki.workspace import api as workspace

    try:
        result = lifecycle.run_lifecycle(project)
        recheck(bound)
    except BaseException:
        if request is not None:
            workspace.claim_lifecycle(project, release=request)
        raise
    return _settle_lifecycle_result(project, bound, request, result, deadline)


def _run_service_lifecycle(project, bound) -> dict:
    from memvane.wiki.workspace import api as workspace
    from memvane.wiki.workspace.types import LIFECYCLE_SECONDS

    try:
        request = workspace.claim_lifecycle(project)
    except (OSError, ValueError):
        return _empty_lc(failed=True, incomplete=True, reason='lifecycle_claim_failed', remaining=1)
    deadline = time.monotonic() + LIFECYCLE_SECONDS - 5
    if request is None:
        lc_state = workspace.claim_lifecycle(project, state=True)
        if lc_state == 'in_flight':
            return _empty_lc(incomplete=True, reason='owner_busy', remaining=1)
        if lc_state == 'progress':
            return _execute_lifecycle(project, bound, None, deadline)
        from memvane.wiki.compile.wiki_compile_retrieval import sweep_pending
        scanning = sweep_pending(project)
        if not scanning and not _has_pending_dedup(project):
            return _empty_lc()
        # Revive staged dedup pairs even without a new lifecycle request.
        _review_existing_cards(project, bound, {'trigger': 'session_start'},
                               {'dedupScanPending': False}, deadline, scan=scanning)
        return _empty_lc(ran=True)
    # Before the compile worker, so any source rows can compile in this pass.
    return _execute_lifecycle(project, bound, request, deadline)


def _service_lifecycle(project, bound):
    state = _run_service_lifecycle(project, bound)
    return state['ran'], state['unreviewed']


def _overlay_contended(exc):
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is not None:
        return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    # Python 3.9 exposes only SQLite's message, sometimes with a table name.
    return isinstance(exc, sqlite3.OperationalError) and str(exc).partition(':')[0] in (
        'database is locked', 'database table is locked', 'database schema is locked', 'database is busy')


def _review_existing_cards(project, bound, request, result, deadline, *, scan=True):
    from memvane.wiki.dedup import api as dedup
    from memvane.wiki.compile.api import local_duplicate_pairs
    from memvane.wiki.compile.wiki_compile_retrieval import revisit_missing_pair
    from memvane.wiki.workspace import api as workspace

    logged = contended = False

    def use_overlay(operation, *args):
        nonlocal logged, contended
        try:
            return operation(*args)
        except (OSError, ValueError, TypeError, LookupError, OverflowError, RecursionError, sqlite3.Error) as exc:
            if _overlay_contended(exc):
                contended = True
                raise
            recheck(bound)  # A changed selection is not a disposable cache failure.
            if not logged:
                dedup.log(f'SKIP: duplicate overlay ({type(exc).__name__})')
                logged = True
            return False

    try:
        delay = dedup.review(str(project), deadline=deadline,
                             local_pairs=partial(use_overlay, local_duplicate_pairs) if scan else None,
                             revisit=partial(use_overlay, revisit_missing_pair),
                             more=bool(result.get('dedupScanPending')))
    except (OSError, ValueError, sqlite3.Error) as exc:
        dedup.log(f'DEFER: existing card review ({type(exc).__name__})')
        owner_busy = isinstance(exc, ResourceDeferred) and str(exc) == 'owner_busy'
        delay = (30 if contended or owner_busy else 600) if _has_pending_dedup(project) else 0
    try:
        if result.get('dedupScanPending'):
            workspace.request_lifecycle(bound[0], request.get('trigger') or 'session_start', delay=max(delay, 30))
        elif delay:
            from memvane.runtime import api as runtime
            # If the queue drops the offer, the marker and ledger survive for the next natural wake.
            offer = runtime.request('laya-compile', str(project), start=False, delay=min(delay, 10800))
            if offer and offer.get('status') == 'deferred_queue_capacity':
                dedup.log('DEFER: existing card review (wake queue full)')
    except (OSError, ValueError, sqlite3.Error) as exc:
        dedup.log(f'DEFER: existing card review ({type(exc).__name__})')


def _pending_discard_intents(project: Path, *, schedulable=True) -> int | None:
    """Count pending Stage C ``discard_intent`` rows without locking; None when ledger is unreadable."""
    from memvane.wiki.pipeline import api as pipeline
    try:
        with pipeline.open_pipeline(project, readonly=True) as store:
            return store.pending_discard_intent_count(schedulable=schedulable) + len(store.open_publish_txns())
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, sqlite3.Error):
        return None


def _policy_held_review_targets(project, bound):
    from memvane.wiki.compile import supersession
    from memvane.wiki.verify import api as verify

    try:
        targets = supersession._open_targets(project)
    except FileNotFoundError:
        return ()
    if targets and not verify.review_policy_known(project, bound[0]['recallSettings']['skipPaths']):
        return targets
    return ()


def _backlog(project: Path, source: Path, bound):
    """Source rows, active refresh events, pending retirements and discard intents; None if unknown.

    The verify queue is left out: its rows are rewritten when they are kept,
    and a pass that only has verify work left was never counted as progress.
    """
    from memvane.wiki.card import api as wiki_freshness
    from memvane.wiki.compile import refresh_settlement, supersession
    try:
        unresolved = wiki_freshness.unresolved_pending_refreshes_strict(project)
        if unresolved is None:
            return None
        pending_discards = _pending_discard_intents(project, schedulable=False)
        if pending_discards is None:
            return None
        active = _active_refreshes(project, bound, unresolved)
        # Scheduling gates can change during the run. Measure queued work
        # the same way before and after, including held source jobs.
        count = len(refresh_settlement.unsettled(project, active))
        from memvane.wiki.workspace import api as workspace
        count += len(workspace.read_queue(source))
        retirements = supersession.pending_work(project)
        if retirements and (held_targets := _policy_held_review_targets(project, bound)):
            retirements = supersession.pending_work(project, blocked_targets=held_targets)
        return count + retirements + pending_discards
    except Exception:
        return None


def _compile_idle(project: Path, source: Path, verify: Path, bound, *, include_lifecycle: bool = True, probe_publish=False):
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
        return _idle_locked(project, source, verify, bound, include_lifecycle=include_lifecycle,
                            probe_publish=probe_publish)
    except OSError:
        return None
    finally:
        if run_lock is not None:
            os.close(run_lock)


def _startup_wiki_work(project):
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.verify import api as wiki_verify

    return _needs_wiki_migration(project) or wiki_verify.has_runnable_deferred_reviews(project) is True


def _idle_locked(project: Path, source: Path, verify: Path, bound, *, include_lifecycle: bool = True, probe_publish=False):
    from memvane.wiki.card import api as wiki_freshness
    from memvane.wiki.workspace import api as workspace
    try:
        # Before the 1.x cutover marker the next worker pass still has the migration to run.
        if _startup_wiki_work(project):
            return False
        if include_lifecycle and workspace.claim_lifecycle(project, pending=True) is True:
            return False
    except (OSError, ValueError, sqlite3.Error):
        return None
    unresolved = wiki_freshness.unresolved_pending_refreshes_strict(project)
    if unresolved is None:
        return None
    try:
        active_unresolved = _active_refreshes(project, bound, unresolved)
    except ValueError:
        return None
    # An event whose compile attempt ended without a card stays unresolved for
    # recall; the compile wake has nothing left to do for it.
    from memvane.wiki.compile import refresh_settlement, supersession
    try:
        pending_discards = _pending_discard_intents(project)
        if pending_discards is None:
            return None
        if pending_discards:
            return False
        quota = _quota_work(project, bound, active_unresolved)
        if quota is not None:
            blocked_targets = (quota['quotaVerifyTargets'] if quota['reviewPolicyKnown']
                               else supersession._open_targets(project))
            return not (any(quota['runnable'].values()) or (probe_publish and quota['publishHeld'])
                        or supersession.pending_work(project, blocked_targets=blocked_targets))
        held_targets = _policy_held_review_targets(project, bound)
        if (supersession.pending_work(project, blocked_targets=held_targets)
                or refresh_settlement.unsettled(project, active_unresolved)):
            return False
    except (OSError, ValueError, sqlite3.Error):
        return None
    return not (_queue_busy(source) | (_queue_busy(verify) and not held_targets))
