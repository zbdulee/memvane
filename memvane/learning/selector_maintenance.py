"""Detached version-aware selector preparation for selected installations."""
from pathlib import Path
from memvane.kernel.bundle_paths import entry_argv
import os
import subprocess
import sys
import tempfile
import time


REQUEST_SECONDS = 600
REQUEST_FILE = 'selector-heal-request.json'
CARRYOVER_PENDING = 'carryoverPending'
# A held prepare lease (``learning_prepare_busy``) is another install's turn, not
# a failure. The request comes back after about one maintenance run, without the
# ten-minute floor and without growing the failure backoff, at most this many
# times in a row (the row's ``busyRetries``); after that it is an ordinary deferral.
BUSY_RETRY_SECONDS = 60
BUSY_RETRY_LIMIT = 30
PREPARE_BUSY = 'learning_prepare_busy'
PROFILE_REBIND_REQUIRED = 'learning_profile_rebind_required'
# The whole run of one maintenance child. Past it the run ends as a failure
# (``maintenance_timeout``): the request backs off and the prepare lease, which
# every install of the user waits on, is released.
MAINTENANCE_SECONDS = 1800
MAINTENANCE_TIMEOUT = 'maintenance_timeout'
# The deadline fires again this often until the run has unwound.
_TIMEOUT_REPEAT_SECONDS = 30


class MaintenanceTimeout(BaseException):
    """Not an ``Exception``: no step's own ``except Exception`` keeps the run going."""


def _bounded(work, seconds=None):
    """``work()`` under the whole-run deadline (the main thread of the detached child)."""
    import signal
    import threading
    seconds = MAINTENANCE_SECONDS if seconds is None else seconds
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, 'setitimer'):
        return work()

    def expired(_signum, _frame):
        raise MaintenanceTimeout(MAINTENANCE_TIMEOUT)
    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds, _TIMEOUT_REPEAT_SECONDS)
    try:
        return work()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _selector_state(project):
    from memvane.learning.context_learning import learning_profile, selector_heal
    from memvane.settings import api as settings
    config = settings.find_project_config(str(project))['config']
    if config.get('sharedLearning', {}).get('profile') == learning_profile.SCHEMA:
        return learning_profile.selection_root(config, Path(project))
    return selector_heal.namespace(project)


def _missing_warm_receipt(project, decision=None):
    """Only a prepared selector the selected install owns needs a same-version warm retry."""
    try:
        state = _selector_state(project)
        if state is not None and decision is not None and _uncarried_predecessor(decision, state):
            return False
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return _missing_warm_at(state)


def _carryover_due(decision, previous):
    """An earlier install's namespace this install still owes a carry (or a stopped carried renewal)."""
    from memvane.learning import default_enrollment
    from memvane.learning.context_learning.learning_profile import RENEWAL
    state = Path(decision['journalPath']).parent
    predecessor = default_enrollment.predecessor_namespace(decision['projectRoot'], decision['installId'], state)
    if predecessor is None:
        return False
    if not os.path.lexists(state / default_enrollment.NAME):
        return default_enrollment.carry_blocked(decision['projectRoot'], predecessor, state) is None
    return (os.path.lexists(predecessor / RENEWAL) or _failure_count(previous) > 0
            or (isinstance(previous, dict) and previous.get(CARRYOVER_PENDING) is True))


def _stopped_renewal(decision):
    """The selected install's namespace still holds a stopped renewal intent (read-only)."""
    from memvane.learning import default_enrollment
    from memvane.learning.context_learning.learning_profile import RENEWAL
    try:
        root = default_enrollment.selected_namespace(decision['projectRoot'], Path(decision['journalPath']).parent,
                                                     decision['installId'])
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return os.path.lexists(root / RENEWAL)


def _same_version_due(decision, enrollment):
    """Work a same-version request still owes: runtime choice, warm, teacher enable, or a stopped renewal under opt-out."""
    return (enrollment.get('status') in ('pending_runtime', 'disabled')
            or _missing_warm_receipt(decision['projectRoot'], decision)
            or _teacher_enable_needed(decision))


def _uncarried_predecessor(decision, root):
    """``root`` is an earlier install's default namespace this install can never carry.

    ``renew`` settles that case (``default_enrollment.carry_blocked``) and
    ``_run`` does not warm it, so its missing receipt is not this install's obligation.
    """
    from memvane.learning import default_enrollment
    state = Path(decision['journalPath']).parent
    project = Path(decision['projectRoot']).resolve(strict=True)
    if Path(root) == default_enrollment.default_namespace(project, decision['installId']):
        return False
    if default_enrollment.predecessor_namespace(project, decision['installId'], state) != Path(root):
        return False
    return (not os.path.lexists(state / default_enrollment.NAME)
            and default_enrollment.carry_blocked(project, root, state) is not None)


def _missing_warm_at(state):
    """A prepared namespace (policy + checkpoint) without a valid warm receipt."""
    from memvane.learning.context_learning import selector_heal
    from memvane.learning.context_learning.dataset import read_private_json
    if state is None:
        return False
    if not (state / selector_heal.POLICY).is_file() or not (state / 'active-checkpoint.json').is_file():
        return False
    try:
        receipt = read_private_json(state / selector_heal.WARM_MARKER)
    except (OSError, ValueError, TypeError):
        return True
    return (not isinstance(receipt, dict) or receipt.get('schema') != 'memvane-selector-warm-v1'
            or not isinstance(receipt.get('key'), str))


def _request_event(decision, outcome, reason=None, *, origin='session', **fields):
    from memvane.diagnostics import api as diagnostics
    origin = origin if origin in ('session', 'sync', 'activation', 'wake', 'global') else 'unknown'
    diagnostics.emit('learning.selector.request', outcome=outcome, reason=reason,
                     decision=decision, origin=origin, **fields)


def _offer_retry(decision, row):
    """The existing learning wake is the due-time trigger; never delay laya-sync."""
    from memvane.runtime import api as runtime
    delay = min(3600, max(0, (row['retryAfterNs'] - time.time_ns()) / 10**9))
    try:
        # Same canonical target as the learning worker's own offers (one row).
        target = str(Path(decision['projectRoot']).resolve())
        result = runtime.request('learning', target, delay=delay)
        if isinstance(result, dict) and result.get('status') == 'deferred_queue_capacity':
            _request_event(decision, 'failed', 'retry_offer_dropped')
    except Exception:
        _request_event(decision, 'failed', 'retry_offer_failed')


_SKIPPED = {'status': 'skipped'}


def _request_owned(decision, owner, *, force, origin='session', reoffer=True):
    """Apply the existing ten-minute per-install request floor under sync owner.

    Returns ``{'status': 'skipped'|'waiting'|'spawned'}`` (``dueNs`` when
    waiting). ``reoffer=False`` (the learning-wake probe) never re-offers a
    delayed learning wake, so it cannot push back its own running row.
    """
    from memvane.journal.api import inspect_journal
    from memvane.journal.api import ledger_read_json as _read_json, ledger_write as _write
    from memvane.kernel.memvane_version import plugin_version, version_key
    from memvane.runtime.api import validate_sync_owner
    validate_sync_owner(owner, Path(decision['storePath']))
    row = inspect_journal(decision['journalPath'])
    running, highest = version_key(plugin_version()), version_key(row['maxPluginVersion'])
    if row['state'] != 'selected' or row['installId'] != decision['installId']:
        _request_event(decision, 'skipped', 'not_selected', origin=origin)
        return dict(_SKIPPED)
    if running is None or highest is None:
        _request_event(decision, 'skipped', 'version_invalid', origin=origin)
        return dict(_SKIPPED)
    if running < highest:
        _request_event(decision, 'skipped', 'version_behind', origin=origin)
        return dict(_SKIPPED)
    from memvane.learning import selector_renewal_observation as observation
    observed = observation.verdict(decision)
    retry_observation = observed == 'changed' or observed in observation.PENDING
    if not force and observed is not None and not retry_observation:
        return dict(_SKIPPED)
    from memvane.learning import default_enrollment
    state = Path(decision['journalPath']).parent
    enrollment = default_enrollment.record(decision['projectRoot'], state, decision['installId'])
    if enrollment.get('status') == 'disabled' and not _stopped_renewal(decision):
        _request_event(decision, 'skipped', 'learning_disabled', origin=origin)
        return dict(_SKIPPED)
    if origin in ('sync', 'wake') and enrollment.get('status') == 'pending_runtime':
        from memvane.learning.context_learning import selector_heal
        try:
            _python, model = selector_heal.official_runtime()
        except selector_heal.HealRefused as exc:
            if str(exc) != 'learning_runtime_not_installed':
                raise
            model = None
        if model is None:
            _request_event(decision, 'skipped', 'learning_runtime_pending', origin=origin)
            return dict(_SKIPPED)
    retry = retry_observation or origin == 'global' or (
        running == highest and _same_version_due(decision, enrollment))
    path = state / REQUEST_FILE
    now = time.time_ns()
    previous = {}
    try:
        previous = _read_json(path)
        last = previous.get('requestedNs') if isinstance(previous, dict) else None
    except (OSError, ValueError, RuntimeError):
        last = None
    retry_after = previous.get('retryAfterNs', 0) if isinstance(previous, dict) else 0
    carryover = (running == highest and enrollment.get('status') == 'preserved'
                 and decision.get('stateFormat') == 2 and _carryover_due(decision, previous))
    retry = retry or carryover
    if not force and running == highest and not retry:
        if origin not in ('sync', 'wake'):
            _request_event(decision, 'skipped', 'version_current', origin=origin)
        return dict(_SKIPPED)
    # The short floor belongs to a recorded busy deferral (``retryAfterNs`` set). An
    # attempt row has no result yet: its run may still hold the lease, or died
    # without one, and waits the ten-minute floor whatever its busy count.
    busy = _busy_count(previous) if type(retry_after) is int and retry_after > 0 else 0
    floor = (last + (BUSY_RETRY_SECONDS if busy else REQUEST_SECONDS) * 10**9
             if type(last) is int and 0 <= now - last else 0)
    due = max(floor, retry_after if type(retry_after) is int else 0)
    if now < due:
        _request_event(decision, 'skipped', 'busy_retry' if busy else
                       'backoff' if retry_after and due == retry_after else 'request_floor',
                       origin=origin, requestNs=last if type(last) is int else None, retryAfterNs=due,
                       busyRetries=busy or None)
        # A sync pass runs before the learning deadline: hand the due time to
        # the learning wake. The wake probe instead keeps its own row pending.
        if origin in ('sync', 'global') and reoffer:
            _offer_retry(decision, {'retryAfterNs': due})
        return {'status': 'waiting', 'dueNs': due}
    attempt = {'requestedNs': now, 'failures': _failure_count(previous), 'retryAfterNs': 0}
    # A carry still owed stays owed through a request made for something else (the opt-out's restore).
    owed = carryover or (isinstance(previous, dict) and previous.get(CARRYOVER_PENDING) is True)
    if owed:
        # Linking the namespace precedes renewal and warm. A killed child
        # must remain pending even when this install already reports the same version.
        attempt[CARRYOVER_PENDING] = True
    if _busy_count(previous):
        # The run of busy retries continues across attempts.
        attempt['busyRetries'] = _busy_count(previous)
    _write(path, attempt, replace=path.exists())
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'TMPDIR', 'USER',
                                            'MEMVANE_TEST_RUNTIME_ROOT',
                                            'MEMVANE_TEST_ALLOW_UNINSTALLED_ROOT')
           if key in os.environ}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['MEMVANE_SELECTOR_REQUEST_NS'] = str(now)
    env['MEMVANE_SELECTOR_REQUEST_ORIGIN'] = origin
    try:
        with tempfile.TemporaryFile(mode='w+b') as stderr:
            subprocess.Popen(entry_argv('selector-maintenance', decision['projectRoot'], 'force' if force or retry else 'newer'),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=stderr, close_fds=True,
                             start_new_session=True, env=env, cwd='/')
    except OSError as exc:
        updated = _retry_row(attempt, now, deferred=False)
        if owed:
            updated[CARRYOVER_PENDING] = True
        _write(path, updated, replace=True)
        _request_event(decision, 'failed', 'spawn_failed', origin=origin)
        if not reoffer:
            # The wake probe retains its own row; no delayed self-offer.
            return {'status': 'waiting', 'dueNs': updated['retryAfterNs']}
        _offer_retry(decision, updated)
        exc._selector_request_logged = True
        raise
    _request_event(decision, 'spawned', origin=origin, requestNs=now)
    if carryover or origin == 'global':
        due = now + REQUEST_SECONDS * 10**9
        if not reoffer:
            return {'status': 'waiting', 'dueNs': due}
        _offer_retry(decision, {'retryAfterNs': due})
    return {'status': 'spawned'}


def request(decision, *, force=False, owner=None, origin='session'):
    """Request detached work after activation or a SessionStart, never write journal."""
    # Fixture/sandbox isolation stays a no-op; every operational gate emits.
    if os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1' or os.environ.get('QMD_SANDBOX'):
        return
    try:
        if owner is not None:
            return _request_owned(decision, owner, force=force,
                                  origin='activation' if force and origin == 'session' else origin)
        from memvane.runtime.api import sync_owner
        with sync_owner(Path(decision['storePath']), wait=False) as held:
            if held is None:
                _request_event(decision, 'deferred', 'owner_busy', origin=origin)
            else:
                return _request_owned(decision, held, force=force, origin=origin)
    except Exception as exc:
        if not getattr(exc, '_selector_request_logged', False):
            _request_event(decision, 'failed', 'request_failed', origin=origin, error=type(exc).__name__)


def _unpublished_version(decision):
    """The executing plugin is newer than the selected journal's maximum."""
    from memvane.journal.api import inspect_journal
    from memvane.kernel.memvane_version import plugin_version, version_key
    try:
        running = version_key(plugin_version())
        highest = version_key(inspect_journal(decision['journalPath'])['maxPluginVersion'])
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return running is not None and highest is not None and running > highest


def _missing_default_warm(decision):
    """A prepared default namespace for this selected install, not yet warmed.

    ``default_enrollment.prepare`` warms before ``_activate_profile``, so the
    configured namespace may not point here yet. Read-only: no enrollment
    record or write.
    """
    from memvane.learning.default_enrollment import default_namespace
    try:
        root = default_namespace(Path(decision['projectRoot']).resolve(strict=True),
                                 decision['installId'])
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return _missing_warm_at(root)


def _teacher_enable_needed(decision):
    """A default-local namespace still owed the default-teacher enable, or a left intent.

    Read-only and hook-safe (no teacher or transaction import): the setup
    journal, the teacher switch, the intent's presence and the enable failure
    counter. Five same-reason failures stop requests until the version changes.
    """
    from memvane.learning.default_enrollment import selected_namespace
    from memvane.learning.context_learning import teacher_state
    from memvane.learning.context_learning.dataset import read_private_json
    from memvane.kernel.memvane_version import plugin_version
    try:
        root = selected_namespace(decision['projectRoot'], Path(decision['journalPath']).parent,
                                  decision['installId'])
        if teacher_state.enable_requests_stopped(teacher_state.read_state(root), plugin_version()):
            return False
        if teacher_state.enable_intent_present(root):
            return True
        row = read_private_json(root / 'project-learning-setup.json')
        plan = row.get('plan') if isinstance(row, dict) else None
        return (isinstance(plan, dict) and plan.get('mode') == 'default-local'
                and row.get('phase') == 'activated' and not teacher_state.teacher_off(root))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _teacher_enable(project, decision, lease, *, recover_only=False):
    """Run the enable step; its failures are recorded there and never end maintenance."""
    from memvane.learning import default_teacher_enable
    try:
        return default_teacher_enable.maintain(project, Path(decision['journalPath']).parent,
                                               decision['installId'], lease_fd=lease,
                                               recover_only=recover_only)
    except Exception:
        return {'status': 'failed'}


def _pending_request(row, decision):
    """A valid row still owed an attempt; None when the row is malformed."""
    if not isinstance(row, dict):
        return None
    requested, failures = row.get('requestedNs'), row.get('failures', 0)
    retry_after = row.get('retryAfterNs', 0)
    if not all(type(value) is int and value >= 0 for value in (requested, failures, retry_after)):
        return None
    from memvane.learning import selector_renewal_observation as observation
    observed = observation.verdict(decision)
    if observed is not None:
        return observed == 'changed' or observed in observation.PENDING
    return (retry_after > 0 or failures > 0 or row.get(CARRYOVER_PENDING) is True
            or _missing_warm_receipt(decision['projectRoot'], decision)
            or _unpublished_version(decision) or _missing_default_warm(decision)
            or _teacher_enable_needed(decision))


def _selected_route(project):
    """Selected route with a journal, else None; never authorizes on its own."""
    from memvane.journal.api import inspect_journal, select_route
    decision = select_route(str(Path(project).resolve(strict=True)), action='update')
    if not isinstance(decision, dict) or not decision.get('journalPath'):
        return None
    row = inspect_journal(decision['journalPath'])
    if row['state'] != 'selected' or row['installId'] != decision['installId']:
        return None
    return decision


def due_request(project):
    """Learning-wake probe for an already pending selector request.

    Returns ``{'status': 'none'|'waiting'|'busy'|'requested'}`` (``dueNs``
    when waiting). A missing or settled request returns ``none`` before any
    enrollment write or spawn; an irrecoverable route/proof also returns
    ``none`` so a learning wake never polls it forever.
    """
    none = {'status': 'none'}
    if os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1' or os.environ.get('QMD_SANDBOX'):
        return none
    decision = None
    try:
        from memvane.journal.api import ledger_read_json, verify_selected_route_for_write
        from memvane.runtime.api import sync_owner
        decision = _selected_route(project)
        if decision is None:
            return none
        path = Path(decision['journalPath']).parent / REQUEST_FILE
        if not path.exists():
            return none
        pending = _pending_request(ledger_read_json(path), decision)
        if pending is None:
            _request_event(decision, 'failed', 'request_state_invalid', origin='wake')
            return none
        if not pending:
            return none
        current = _selected_route(project)
        if current is None or any(current[key] != decision[key]
                                  for key in ('journalPath', 'installId', 'storePath', 'projectRoot')):
            return none
        decision = current
        with sync_owner(Path(decision['storePath']), wait=False) as held:
            if held is None:
                return {'status': 'busy'}
            proof = verify_selected_route_for_write(decision)
            if proof['installId'] != decision['installId']:
                return none
            result = _request_owned(decision, held, force=False, origin='wake', reoffer=False)
        if result['status'] == 'waiting':
            return {'status': 'waiting', 'dueNs': result['dueNs']}
        return {'status': 'requested'} if result['status'] == 'spawned' else none
    except Exception as exc:
        try:
            _request_event(decision, 'failed', 'due_probe_failed', origin='wake', error=type(exc).__name__)
        except Exception:
            pass
        return none


def run(project, *, force=False):
    from memvane.diagnostics import api as diagnostics
    from memvane.journal.api import select_route
    try:
        decision = select_route(str(Path(project).resolve(strict=True)), action='update')
    except Exception:
        decision = None
    token = diagnostics.bind(decision=decision)
    try:
        return _run_recorded(project, force=force)
    finally:
        diagnostics.unbind(token)


# The step a run that neither completed nor raised stopped at: reason -> stage.
_INCOMPLETE = {'version_invalid': 'proof', 'prepare_status': 'prepare', 'renewal_refused': 'profile',
               'teacher_enable_pending': 'profile', 'selector_state_missing': 'profile',
               'heal_status': 'heal', 'warm_status': 'warm', 'publish_owner_busy': 'publish',
               'install_changed': 'publish'}


def _settle_recorded_run(decision, result, done):
    settled = _record_request_result(decision, completed=done, deferred=not done, reschedule=result is not None,
                                     keep_carryover=result is _RESTORED)
    if done and settled is not None:
        from memvane.learning import selector_renewal_observation as observation
        observation.finish(decision)


def _run_recorded(project, *, force=False):
    try:
        incomplete = []
        result = _bounded(lambda: _run(project, force=force, incomplete=incomplete))
        try:
            from memvane.journal.api import select_route
            from memvane.diagnostics import api as diagnostics
            decision = select_route(str(Path(project).resolve(strict=True)), action='update')
            done = result is True or result is _RESTORED
            _settle_recorded_run(decision, result, done)
            why = incomplete[-1] if result is False and incomplete else None
            diagnostics.emit('learning.selector.maintenance', decision=decision,
                             outcome='completed' if done else 'deferred',
                             reason=None if done else
                             'learning_runtime_pending' if result is None else 'maintenance_incomplete',
                             incomplete=why if why in _INCOMPLETE else None,
                             stage=_INCOMPLETE.get(why))
        except Exception:
            pass
        return
    except (Exception, MaintenanceTimeout) as exc:
        from memvane.learning.context_learning.selector_heal import HealDeferred, HealRefused
        # Another install holds the prepare lease: recorded below, never a worker error.
        busy = isinstance(exc, HealDeferred) and str(exc) == PREPARE_BUSY
        # Only the owner can change an approved profile's scope. Keep the request
        # floor for later triggers, and end this run without offering its own retry.
        owner_review = isinstance(exc, HealRefused) and str(exc) == PROFILE_REBIND_REQUIRED
        # Diagnostics cannot authorize work; report only after selected proof.
        try:
            from memvane.journal.api import select_route, verify_selected_route_for_write
            from memvane.diagnostics import api as diagnostics
            from memvane.kernel.resource_deferred import ResourceDeferred
            from memvane.runtime.types import ServiceFailure
            decision = select_route(str(Path(project).resolve(strict=True)), action='update')
            deferred = isinstance(exc, (ResourceDeferred, HealDeferred))
            settled = None
            if deferred:
                settled = (_release_deferred_request(decision, busy=True) if busy
                           else _release_deferred_request(decision))
            else:
                _record_request_result(decision, reschedule=not owner_review,
                                       reason=PROFILE_REBIND_REQUIRED if owner_review else None)
            verify_selected_route_for_write(decision)
            fixed = ('learning_prepare_memory_pressure', PREPARE_BUSY, 'learning_pending_changed',
                     'starting', 'deadline_expired', 'learning_runtime_not_installed',
                     'learning_runtime_not_official', 'learning_runtime_changed', PROFILE_REBIND_REQUIRED,
                     'learning_prepare_lock_unsafe', 'selector_policy_invalid', 'selector_warm_lock_unsafe',
                     'adapter_not_official', 'inference_prepare_failed', 'inference_prepare_unverified',
                     'host_inventory_unavailable', MAINTENANCE_TIMEOUT)
            fixed += ('start_refused', 'start_path_invalid', 'start_io_failed', 'start_failed', 'permission_denied')
            service_codes = ('starting', 'deadline_expired', 'resource_deferred', 'queue_full',
                             'replacement_deferred', 'model_family_mismatch', 'load_failed',
                             'version_mismatch', 'request_rejected', 'request_changed', 'worker_error')
            code = exc.code if isinstance(exc, ServiceFailure) and exc.code in fixed + service_codes else str(exc)
            reason = code if code in fixed or code in service_codes else ('resource_deferred' if deferred else 'maintenance_failed')
            frames = []
            cursor = exc.__traceback__
            while cursor is not None:
                frames.append((Path(cursor.tb_frame.f_code.co_filename).name,
                               cursor.tb_frame.f_code.co_name))
                cursor = cursor.tb_next
            stage = 'prepare'
            for filename, function in reversed(frames):
                if function in ('warm', 'heal', '_prepare_namespace', '_activate_profile',
                                'publish_plugin_version', 'ensure_pending'):
                    stage = {'_prepare_namespace': 'prepare', '_activate_profile': 'profile',
                             'publish_plugin_version': 'publish', 'ensure_pending': 'proof'}.get(function, function)
                    break
            if getattr(exc, 'phase', None) in ('startup', 'warm', 'drain', 'validation'):
                stage = exc.phase
            diagnostics.emit('learning.selector.maintenance', decision=decision,
                             outcome='deferred' if deferred else 'failed', reason=reason, stage=stage,
                             error=type(exc).__name__,
                             busyRetries=settled.get('busyRetries') if busy and settled else None,
                             **_failure_timing(exc))
        except Exception:
            pass
        if busy or owner_review or isinstance(exc, MaintenanceTimeout):
            return
        raise


def _failure_timing(exc):
    from memvane.learning.context_learning.inference_timing import collect
    return collect(exc)


def _failure_count(row):
    count = row.get('failures', 0) if isinstance(row, dict) else 0
    return max(0, min(32, count)) if type(count) is int else 0


def _busy_count(row):
    count = row.get('busyRetries', 0) if isinstance(row, dict) else 0
    return max(0, min(BUSY_RETRY_LIMIT, count)) if type(count) is int else 0


def _busy_row(row, now):
    """The next row of a busy deferral, or None once the run of busy retries is spent."""
    count = _busy_count(row)
    if count >= BUSY_RETRY_LIMIT:
        return None
    return {'requestedNs': row['requestedNs'], 'failures': _failure_count(row),
            'retryAfterNs': now + BUSY_RETRY_SECONDS * 10**9, 'busyRetries': count + 1}


def _retry_row(row, now, *, deferred):
    failures = _failure_count(row) + 1
    delay = min(3600, (60 if deferred else REQUEST_SECONDS) * 2 ** min(failures - 1, 6))
    return {'requestedNs': row['requestedNs'], 'failures': failures,
            'retryAfterNs': max(row['requestedNs'] + REQUEST_SECONDS * 10**9, now + delay * 10**9)}


def _release_deferred_request(decision, *, busy=False):
    """Keep the request floor while recording a retryable failure (a busy lease: a short retry)."""
    return _record_request_result(decision, deferred=True, busy=busy)


def _record_request_result(decision, *, deferred=False, completed=False, reschedule=True, busy=False,
                           reason=None, keep_carryover=False):
    """Settle only the selected install's owning request, not product work proof.

    ``keep_carryover``: a completed run that left a pending carry owed keeps it pending.

    Returns the row it wrote, or None when nothing was written.
    """
    from memvane.journal.api import inspect_journal, ledger_read_json, ledger_write
    from memvane.runtime.api import sync_owner
    from memvane.diagnostics import api as diagnostics
    value = os.environ.get('MEMVANE_SELECTOR_REQUEST_NS', '')
    if not value.isdecimal():
        return
    path = Path(decision['journalPath']).parent / REQUEST_FILE
    with sync_owner(Path(decision['storePath']), wait=True) as owner:
        if owner is None:
            diagnostics.emit('learning.selector.request', outcome='failed', reason='retry_state_busy', decision=decision)
            # The file stays unsettled; the learning wake re-probes it after
            # this request's floor instead of waiting for the next sync.
            if not completed and reschedule:
                _offer_retry(decision, {'retryAfterNs': int(value) + REQUEST_SECONDS * 10**9})
            return
        try:
            selected = inspect_journal(decision['journalPath'])
            if selected['state'] != 'selected' or selected['installId'] != decision['installId']:
                return
            row = ledger_read_json(path)
            if isinstance(row, dict) and row.get('requestedNs') == int(value):
                if not completed and type(row.get('retryAfterNs')) is int and row['retryAfterNs'] > 0:
                    return  # The same request cannot count its failure twice.
                now = time.time_ns()
                updated = dict(requestedNs=int(value), failures=0, retryAfterNs=0) if completed else None
                if updated is None and busy:
                    updated = _busy_row(row, now)
                if updated is None:
                    updated = _retry_row(row, now, deferred=deferred)
                    if busy:
                        # The run is spent: later busy deferrals stay ordinary until one completes.
                        updated['busyRetries'] = BUSY_RETRY_LIMIT
                if (not completed or keep_carryover) and row.get(CARRYOVER_PENDING) is True:
                    updated[CARRYOVER_PENDING] = True
                ledger_write(path, updated, replace=True)
                diagnostics.emit('learning.selector.request', outcome='completed' if completed else
                                 'deferred' if deferred else 'failed', requestNs=int(value),
                                 reason=PREPARE_BUSY if busy and not completed else reason,
                                 failures=updated['failures'], retryAfterNs=updated['retryAfterNs'],
                                 busyRetries=updated.get('busyRetries'), decision=decision)
                if not completed and reschedule:
                    _offer_retry(decision, updated)
                return updated
        except (OSError, ValueError, RuntimeError):
            diagnostics.emit('learning.selector.request', outcome='failed', reason='retry_state_failed', decision=decision)


def _heal_and_warm(project, decision, lease, enable, unsettled):
    """Heal and warm the preserved namespace's selector, then a pending teacher enable; ``unsettled(reason)`` or None."""
    from memvane.learning.context_learning import selector_heal
    state = _selector_state(project)
    if state is None:
        return unsettled('selector_state_missing')
    result = selector_heal.heal(project, state=state, _lease_fd=lease)
    if result.get('status') not in ('selector_ready', 'selector_prepared', 'selector_not_prepared'):
        return unsettled('heal_status')
    if result.get('status') != 'selector_not_prepared':
        warmed = selector_heal.warm(project, state=state)
        if warmed.get('status') not in ('selector_warm', 'selector_warm_current'):
            return unsettled('warm_status')
        from memvane.diagnostics import api as diagnostics
        from memvane.learning.context_learning.inference_timing import clean
        diagnostics.emit('learning.selector.warm', outcome=warmed.get('status'), decision=decision,
                         **clean(warmed.get('timing')))
    if enable and _teacher_enable_needed(decision):
        _teacher_enable(project, decision, lease)
    return None


_PUBLISH = object()
# Done under the owner's opt-out: the stopped renewal got its old pair back and
# nothing else ran, so a carry the request still owed stays pending.
_RESTORED = object()
# Renewal outcomes that end the pass without a retry; the namespace stays as it is.
_SETTLED_RENEWALS = {'carryover_unsupported': 'renewal_carryover_unsupported',
                     'carryover_origin_pending': 'renewal_carryover_origin_pending'}


def _settle_renewal_refusal(decision, code, unsettled, observed):
    from memvane.diagnostics import api as diagnostics
    from memvane.learning import default_renewal, selector_renewal_observation as observation

    if code in default_renewal.REAPPROVAL:
        # The old pair stays until the owner's setup or the next plugin version.
        observation.record(decision, observation.REAPPROVAL_PENDING, observed)
        diagnostics.emit('learning.selector.maintenance', outcome='skipped',
                         reason='renewal_reapproval_required', decision=decision)
        return _PUBLISH
    if code in (observation.EXECUTION_CHANGED, 'renewal_source_changed'):
        observation.record(decision, code, observed)
        diagnostics.emit('learning.selector.maintenance', outcome='skipped', reason=code, decision=decision)
        return True
    diagnostics.emit('learning.selector.maintenance', outcome='failed',
                     reason=code if code.startswith('renewal_') else 'renewal_refused', decision=decision)
    return unsettled('renewal_refused')


def _settle_namespace(project, decision, lease, enable, result, unsettled, *, observed=None):
    """The namespace step after ``prepare``: ``_PUBLISH`` to publish the running version, else ``_run``'s result.

    ``_RESTORED`` when the owner's opt-out only let a stopped renewal restore its old pair.
    """
    from memvane.diagnostics import api as diagnostics
    from memvane.learning import default_renewal, selector_renewal_observation as observation
    from memvane.learning.context_learning import selector_heal
    state, status = Path(decision['journalPath']).parent, result.get('status')
    if status == 'disabled' and _stopped_renewal(decision):
        # Learning is off: the stopped renewal only gets its old pair back; nothing is newly approved.
        try:
            default_renewal.restore_stopped(project, state, decision['installId'], lease_fd=lease)
        except ValueError as exc:
            diagnostics.emit('learning.selector.maintenance', outcome='failed', reason=str(exc)[:80], decision=decision)
            return unsettled('renewal_refused')
        # Done without publishing: the version stays unpublished, so turning
        # learning back on at this version still renews the namespace.
        return _RESTORED
    if status not in ('selected', 'preserved'):
        # pending_runtime needs installation/model choice, not an hourly poll.
        return None if status == 'pending_runtime' else unsettled('prepare_status')
    if status == 'selected':
        return _PUBLISH
    if enable:
        # An interrupted enable settles first; renewal and the selector stay fenced until then.
        _teacher_enable(project, decision, lease, recover_only=True)
    try:
        renewed = default_renewal.renew(project, state, decision['installId'], lease_fd=lease)
    except (ValueError, selector_heal.HealRefused) as exc:
        return _settle_renewal_refusal(decision, str(exc), unsettled, observed)
    if renewed.get('status') == 'teacher_enable_pending':
        return unsettled('teacher_enable_pending')
    if renewed.get('notes'):
        diagnostics.emit('learning.selector.maintenance', outcome='renewed',
                         decision=decision, notes=renewed['notes'])
    if renewed.get('status') in _SETTLED_RENEWALS:
        # The file's namespace stays as it is; nothing here retries a carry that cannot be proven.
        observation.record(decision, observation.REAPPROVAL_PENDING, observed)
        diagnostics.emit('learning.selector.maintenance', outcome='skipped',
                         reason=_SETTLED_RENEWALS[renewed['status']], decision=decision)
        return _PUBLISH
    step = _heal_and_warm(project, decision, lease, enable, unsettled)
    return _PUBLISH if step is None else step


def _publish_running(decision, proof, running, unsettled):
    from memvane.journal.api import publish_plugin_version, verify_selected_route_for_write
    from memvane.runtime.api import sync_owner

    with sync_owner(Path(decision['storePath']), wait=False) as owner:
        if owner is None:
            return unsettled('publish_owner_busy')
        current = verify_selected_route_for_write(decision)
        if current['installId'] != proof['installId']:
            return unsettled('install_changed')
        publish_plugin_version(decision, owner, running)
        return True


def _run(project, *, force=False, incomplete=None):
    """Serialize selector repair and monotonic version publication off-hook.

    True when done (``_RESTORED`` when the opt-out only let a stopped renewal
    restore its old pair), None when the runtime is not installed, False when a step
    did not settle; ``incomplete`` (a list) then receives that step's fixed
    reason, a key of ``_INCOMPLETE``.
    """
    def unsettled(reason):
        if incomplete is not None:
            incomplete.append(reason)
        return False
    from memvane.learning.context_learning import selector_heal
    from memvane.learning import selector_renewal_observation as observation
    from memvane.journal.api import select_route
    from memvane.journal.api import inspect_journal, verify_selected_route_for_write
    from memvane.kernel.memvane_version import plugin_version, version_key
    project = str(Path(project).resolve(strict=True))
    decision = select_route(project, action='update')
    from memvane.diagnostics import api as diagnostics
    diagnostics.emit('learning.selector.maintenance', outcome='started', decision=decision)
    try:
        proof = verify_selected_route_for_write(decision)
    except Exception:
        diagnostics.emit('learning.selector.maintenance', outcome='failed',
                         reason='selected_proof_unavailable', decision=decision)
        raise
    from memvane.learning.runtime_activation import ensure_pending
    from memvane.kernel.resource_deferred import ResourceDeferred
    try:
        ensure_pending(decision=decision)
    except ResourceDeferred as exc:
        diagnostics.emit('learning.selector.maintenance', outcome='deferred',
                         reason='proof_deferred', decision=decision)
    lease = selector_heal._prepare_lease(None)
    try:
        row = inspect_journal(decision['journalPath'])
        running, highest = version_key(plugin_version()), version_key(row['maxPluginVersion'])
        if running is None or highest is None:
            return unsettled('version_invalid')
        if running < highest:
            return True
        prior = observation.verdict(decision)
        origin = os.environ.get('MEMVANE_SELECTOR_REQUEST_ORIGIN')
        global_request = origin == 'global'
        if prior in observation.PENDING and (origin in ('global', 'wake', 'session', 'sync') or not force):
            return True if running == highest else _publish_running(decision, proof, running, unsettled)
        if not force and prior in (observation.EXECUTION_CHANGED, 'renewal_source_changed', 'pending_runtime'):
            return True
        enable = _teacher_enable_needed(decision)
        if not force and running == highest and not enable and prior != 'changed':
            return True
        # Host plugin listings first, outside the bounded preparation steps:
        # a slow host CLI runs here once and later steps read its record.
        from memvane.learning.context_learning import host_inventory
        observed = observation.stamps(project)
        for inventory_host, outcome in host_inventory.refresh(project):
            diagnostics.emit('learning.selector.inventory', outcome=outcome,
                             reason='host_inventory_' + outcome, inventoryHost=inventory_host,
                             decision=decision)
        from memvane.learning.default_enrollment import prepare
        result = prepare(project, Path(decision['journalPath']).parent, decision['installId'], lease_fd=lease)
        if result.get('status') == 'selected':
            from memvane.diagnostics import api as diagnostics
            from memvane.learning.context_learning.inference_timing import clean
            diagnostics.emit('learning.selector.warm', outcome=result.get('warm'), decision=decision,
                             **clean(result.get('timing')))
        step = _settle_namespace(project, decision, lease, enable, result, unsettled, observed=observed)
        if step is None and global_request:
            observation.record(decision, 'pending_runtime', observed)
            return True
        if step is not _PUBLISH:
            return step
        recorded = observation.read(decision)
        if (global_request or prior == 'changed') and (recorded or {}).get('reason') != observation.REAPPROVAL_PENDING:
            observation.record(decision, observation.PUBLISH_PENDING, observed)
        return _publish_running(decision, proof, running, unsettled)
    finally:
        os.close(lease)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[2] in ('force', 'newer'):
        try:
            run(sys.argv[1], force=sys.argv[2] == 'force')
        except Exception:
            pass
