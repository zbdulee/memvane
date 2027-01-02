"""Route one UID-shared Laya wake into the executing plugin.

This is only a dispatcher. The target process repeats the full owner proof
before any model or store work; host/query authorization remains unchanged.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import selectors
import signal
import sqlite3
import subprocess
import time

from memvane.runtime.types import DispatchFailure


KINDS = frozenset(('laya-sync', 'laya-compile'))
MAX_RESULT = 65536
# Last bytes of a failed child's stderr kept for the wake's failure record.
STDERR_TAIL = 4096
# Selected sync and compile had no handler wall-clock deadline. Their existing
# step/queue policies still decide normal progress; this loose backstop detects
# a stuck delegated child without imposing a short QA-only product timeout.
SYNC_SECONDS = 86400
COMPILE_SECONDS = 86400
PROVIDER_PROBE_MAX_DELAY = 10800
STOP_GRACE_SECONDS = 2
# Bound on proving the owned group absent once its leader is reaped.
STOP_CONFIRM_SECONDS = 2
# A wake whose owned process group was not proven gone; logged as ``cleanup``.
OWNED_GROUP_UNCONFIRMED = 'owned_group_unconfirmed'
STABLE_TARGET_FIELDS = ('project', 'installId', 'scopeId', 'storeIncarnation',
                        'storePath', 'journalPath')


def resolve(kind, value):
    """Verify a target; a sync wake may recover its journal under the owner."""
    if kind not in KINDS:
        raise DispatchFailure('kind_invalid')
    project = Path(value)
    from memvane.journal.api import dispatch_target
    from memvane.journal.types import DispatchTargetError
    try:
        target = dispatch_target(project, build=kind == 'laya-sync')
    except DispatchTargetError as exc:
        raise DispatchFailure(exc.code) from exc.__cause__
    if target.pop('terminal'):
        return {'terminal': True, 'project': str(project)}
    return {'terminal': False, 'project': str(project), **target}


def _child_env():
    # Keep only the authorized local runtime, QA ceiling and guard envelope.
    keys = ('PATH', 'HOME', 'LANG', 'TMPDIR', 'USER', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'HERMES_HOME',
            'QMD_QA_CALL_LEDGER',
            'QMD_QA_CALL_LIMIT', 'QMD_DEVELOPMENT_GUARD_RUN',
            'QMD_DEVELOPMENT_GUARD_NONCE',
            'MEMVANE_TEST_RUNTIME_ROOT', 'MEMVANE_TEST_ALLOW_UNINSTALLED_ROOT')
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['QMD_RUNTIME_DISPATCH'] = '1'
    return env


def _signal_owned_group(pgid, sig, deadline):
    """Signal the owned group: 'sent', 'gone' (no member left) or 'refused'.

    macOS refuses a group whose members have exited but are not reaped yet, so
    a refusal is asked again until ``deadline``. It never proves the group gone.
    """
    while True:
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return 'gone'
        except PermissionError:
            if time.monotonic() >= deadline:
                return 'refused'
            time.sleep(.01)
        else:
            return 'sent'


def _reaped(child):
    try:
        child.wait(timeout=STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        return False
    return True


def _owned_group_gone(pgid):
    deadline = time.monotonic() + STOP_CONFIRM_SECONDS
    while _signal_owned_group(pgid, 0, deadline) != 'gone':
        if time.monotonic() >= deadline:
            return False
        time.sleep(.01)
    return True


def _stop_owned_group(child):
    """Stop only the private process group created for this one wake.

    SIGTERM, a bounded grace for the leader, then SIGKILL to the group whatever
    the leader did: an exited leader can leave members behind. True only when
    the leader is reaped and the group is proven absent; False is unknown
    cleanup. Never raises, so the caller's own error stays the error.
    """
    pgid = child.pid
    if type(pgid) is not int or pgid <= 1:
        return False
    try:
        if _signal_owned_group(pgid, signal.SIGTERM, time.monotonic()) == 'gone':
            return _reaped(child)
        _reaped(child)
        killed = _signal_owned_group(pgid, signal.SIGKILL, time.monotonic() + STOP_GRACE_SECONDS)
        if not _reaped(child):
            return False
        return killed == 'gone' or _owned_group_gone(pgid)
    except OSError:
        return False


def _stop_and_mark(child, value):
    """Stop the owned group; mark the error or result ``value`` when it was not proven gone."""
    if _stop_owned_group(child):
        return
    try:
        value.owned_group = OWNED_GROUP_UNCONFIRMED
    except AttributeError:
        pass


def _cleanup_fields(exc):
    """The ``cleanup`` field of a failed wake whose owned group was not proven gone."""
    if getattr(exc, 'owned_group', None) == OWNED_GROUP_UNCONFIRMED:
        return {'cleanup': OWNED_GROUP_UNCONFIRMED}
    return {}


def _drain_ready(pipe, tail, *, limit=1 << 20):
    """Read what an exited child left in its stderr pipe without waiting."""
    os.set_blocking(pipe.fileno(), False)
    read = 0
    while read < limit:
        try:
            raw = os.read(pipe.fileno(), 8192)
        except BlockingIOError:
            return
        if not raw:
            return
        read += len(raw)
        tail.extend(raw)
        del tail[:-STDERR_TAIL]


def _run_child(argv, project, seconds, *, owner_fd=None):
    """Bounded output and owned descendant cleanup for a sealed one-shot job."""
    env = _child_env()
    env['QMD_LAYA_WAKE_OWNER_PIPE'] = '1'
    child = subprocess.Popen(argv, cwd=project, env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True,
                             close_fds=True,
                             pass_fds=((owner_fd,) if owner_fd is not None else ()))
    deadline = time.monotonic() + seconds
    chunks = []
    used = 0
    # Only a bounded tail is retained. stderr is drained while stdout is open
    # so a chatty child never blocks on a full pipe; completion still follows
    # stdout EOF alone, as a descendant may inherit stderr past the child.
    tail = bytearray()
    selector = selectors.DefaultSelector()
    try:
        selector.register(child.stdout, selectors.EVENT_READ)
        selector.register(child.stderr, selectors.EVENT_READ)
        while child.stdout in (key.fileobj for key in selector.get_map().values()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, seconds)
            for key, _ in selector.select(remaining):
                if key.fileobj is child.stderr:
                    raw = os.read(key.fd, 8192)
                    if not raw:
                        selector.unregister(key.fileobj)
                        continue
                    tail.extend(raw)
                    del tail[:-STDERR_TAIL]
                    continue
                raw = os.read(key.fd, min(8192, MAX_RESULT + 1 - used))
                if not raw:
                    selector.unregister(key.fileobj)
                    continue
                used += len(raw)
                if used > MAX_RESULT:
                    raise ValueError('target_output_limit')
                chunks.append(raw)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, seconds)
        child.wait(timeout=remaining)
        if child.stderr in (key.fileobj for key in selector.get_map().values()):
            _drain_ready(child.stderr, tail)
        done = subprocess.CompletedProcess(argv, child.returncode, b''.join(chunks), bytes(tail))
        if child.returncode:
            _stop_and_mark(child, done)
        return done
    except BaseException as exc:
        _stop_and_mark(child, exc)
        raise
    finally:
        selector.close()
        child.stdin.close()
        child.stdout.close()
        child.stderr.close()


def _failure_detail(child):
    tail = getattr(child, 'stderr', None)
    text = (tail[-STDERR_TAIL:].decode('utf-8', 'replace')
            if isinstance(tail, bytes) else '')
    return ('exit ' + str(child.returncode) + ('\n' + text if text else ''))


def _code(value):
    return (re.sub(r'[^a-z0-9_.:-]', '_', value)[:80]
            if isinstance(value, str) and value else None)


def _member_path(value):
    """A collection-relative Markdown member path from a child result, else None."""
    if (not isinstance(value, str) or not value.endswith('.md') or len(value) > 512
            or value.startswith('/') or '\\' in value
            or any(part in ('', '.', '..') for part in value.split('/'))
            or any(ord(ch) < 32 for ch in value)):
        return None
    return value


def _deferred_detail(result):
    """Fixed-code why of a not-done target result, for the failure record."""
    if result.get('state') == 'pending' and result.get('progressKind') in ('ingest', 'vector'):
        return 'deferred:pending:schema3_progress_' + result['progressKind']
    parts = ['deferred', _code(result.get('state')) or 'unlabeled',
             _code(result.get('reason')) or 'unlabeled']
    extra = _code(result.get('detail'))
    if extra:
        parts.append(extra)
    return ':'.join(parts)


def _progress(kind, exc):
    """Recognize normal bounded handoffs without masking actual failures.

    A sync pass that handed its fill to the next one, and a compile pass that
    worked part of its backlog off (``compile_progress``), are ``progress``.
    """
    if exc.code != 'target_deferred':
        return False
    detail = getattr(exc, 'detail', None)
    if not isinstance(detail, str):
        return False
    if kind == 'laya-compile':
        return detail == 'deferred:pending:compile_progress'
    parts = detail.split(':')
    return (kind == 'laya-sync' and len(parts) >= 3 and parts[:2] == ['deferred', 'pending']
            and parts[2] in ('schema3_progress_ingest', 'schema3_progress_vector',
                             'schema3_vector_budget',
                             'schema3_vector_content_busy'))


def _linked(result):
    """A sync pass's linked-view summary as fixed codes and counts, else None."""
    value = result.get('linkedWaiting')
    if not isinstance(value, dict):
        return None
    counts = {key: value.get(key) for key in ('waiting', 'held')}
    reasons = value.get('reasons')
    if (not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in counts.values())
            or not isinstance(reasons, dict) or len(reasons) > 32):
        return None
    counts['reasons'] = {}
    for reason, n in reasons.items():
        if _code(reason) and isinstance(n, int) and not isinstance(n, bool) and n > 0:
            # Two reasons that clean to one code are added, not overwritten.
            counts['reasons'][_code(reason)] = counts['reasons'].get(_code(reason), 0) + n
    return counts


def _install_route(project):
    """The route of the project's install, selected or still building its first index.

    Before activation ``update`` answers ``legacy``. Only then the ``preview``
    route is asked for, and nothing but a preview is taken from it.
    """
    from memvane.journal import api as laya_index_host_route
    route = laya_index_host_route.select_route(str(project), action='update')
    if isinstance(route, dict) and route.get('state') == 'legacy':
        preview = laya_index_host_route.select_route(str(project), action='recall')
        if isinstance(preview, dict) and preview.get('state') == 'preview':
            return preview
    return route


def _diagnostic_route(target):
    """A fresh ``_install_route`` proved to be this wake's own install, else None.

    The route must name the same install ID and journal as ``target``; any
    lookup failure or mismatch fails closed. Never raises.
    """
    try:
        from memvane.diagnostics import api as event_log
        route = _install_route(target['project'])
        main = (route.get('mainRoute') if isinstance(route, dict)
                and route.get('state') == 'worktree' else route)
        journal = target.get('journalPath')
        install = target.get('installId')
        if (not isinstance(main, dict) or not isinstance(journal, str) or not journal
                or main.get('journalPath') != journal
                or event_log.state_root_for_decision(route) != event_log.state_root_of(journal)
                or not isinstance(install, str) or event_log.install_of(route) != install):
            return None
        return route
    except Exception:  # noqa: BLE001 - diagnostics never alter the wake
        return None


def _diagnostic_fields(target, kind, exc):
    """Extra ``wake.*`` fields linking an opt-in diagnostic; {} when off.

    A child that exited non-zero lost its own stack in another process: the
    dispatcher's wrapper is not that stack, so ``trace_unavailable`` is
    recorded and, only with consent, a private bounded ``child_stderr_tail``
    diagnostic of the failure detail (never in the ordinary event). Fixed
    deferral states carry no trace. Anything else captures the original
    exception chain.
    """
    fields = {}
    try:
        code = getattr(exc, 'code', None) if isinstance(exc, DispatchFailure) else None
        if code == 'target_deferred':
            return {}
        fields = {'trace_unavailable': 'child_process'} if code == 'target_child_failed' else {}
        route = _diagnostic_route(target)
        if route is None:
            return fields
        from memvane.diagnostics import api as diagnostic_trace
        from memvane.settings.api import diagnostic_enabled
        if code == 'target_child_failed':
            if not diagnostic_enabled(route):
                return fields
            detail = getattr(exc, 'detail', None)
            diagnostic_id = (diagnostic_trace.capture(
                route, event='wake.' + kind.removeprefix('laya-'), reason=code,
                child_stderr=detail, consent=diagnostic_enabled) if getattr(exc, 'child_stderr_available', False)
                and isinstance(detail, str) and detail else None)
            if diagnostic_id is None and exc.__cause__ is not None:
                diagnostic_id = diagnostic_trace.capture(
                    route, event='wake.' + kind.removeprefix('laya-'),
                    reason=code, exc=exc.__cause__, consent=diagnostic_enabled)
            if diagnostic_id:
                fields['diagnostic_id'] = diagnostic_id
            return fields
        diagnostic_id = diagnostic_trace.capture(
            route, event='wake.' + kind.removeprefix('laya-'),
            reason=code or type(exc).__name__,
            exc=None if code == 'target_preparing' else exc,
            warning=code == 'target_preparing', consent=diagnostic_enabled)
        return {'diagnostic_id': diagnostic_id} if diagnostic_id else {}
    except Exception:  # noqa: BLE001 - diagnostics never alter the wake
        return fields


def _provenance(result):
    """Compile intents settled by a sync pass, summed over its views; None when nothing settled."""
    total = {'consumed': 0, 'rejected': {}, 'waiting': 0, 'superseded': 0, 'unsafe': 0}
    views = [result] + [item for item in result.get('worktrees') or () if isinstance(item, dict)]
    for view in views:
        counts = view.get('provenance')
        if not isinstance(counts, dict):
            continue
        for key in ('consumed', 'waiting', 'superseded', 'unsafe'):
            if isinstance(counts.get(key), int):
                total[key] += counts[key]
        for reason, count in (counts.get('rejected') or {}).items():
            if isinstance(count, int):
                total['rejected'][reason] = total['rejected'].get(reason, 0) + count
    if not (total['consumed'] or total['rejected'] or total['superseded'] or total['unsafe']):
        return None
    return total


def _compile_pass_evidence(kind, value):
    """The wake event carries only the documented counts and hold codes."""
    if kind != 'laya-compile' or not isinstance(value, dict):
        return None
    counts = {key: value.get(key) for key in ('processed', 'sourceRemaining')}
    summary = {key: count for key, count in counts.items() if type(count) is int and 0 <= count <= 2**53 - 1}
    if value.get('hold') in ('worker_busy', 'extractor_budget'):
        summary['hold'] = value['hold']
    return summary or None


def _event(target, kind, started, *, outcome, reason=None, result=None, extra=None):
    """One ``wake.*`` event (and ``index.publish``) in the target install's log."""
    try:
        from memvane.diagnostics import api as event_log
        state_root = event_log.state_root_of(target.get('journalPath'))
        if state_root is None:
            return
        result = result if isinstance(result, dict) else {}
        common = {'state_root': state_root, 'install': target.get('installId'),
                  'host': 'worker', 'session': None}
        from memvane.runtime.api import background_bundle
        failure = background_bundle().take_listing_failure()
        if failure:
            # At most once: a failed log append cannot affect dispatch or another project's log.
            event_log.emit('runtime.bundle', outcome='unavailable', **failure, **common)
        event_log.emit('wake.' + kind.removeprefix('laya-'), outcome=outcome, reason=reason,
                       ms=event_log.elapsed_ms(started),
                       generation=result.get('generation'),
                       previousGeneration=target.get('generation'),
                       detail=result.get('detail'), path=result.get('path'),
                       cause=result.get('cause'), provenance=_provenance(result),
                       compilePass=_compile_pass_evidence(kind, result.get('compilePass')),
                       linked=_linked(result), reoffer=True if result.get('vectorReoffer') is True else None,
                       **(extra if isinstance(extra, dict) else {}), **common)
        if result.get('state') == 'indexed':
            event_log.emit('index.publish', outcome='published',
                           generation=result.get('generation'),
                           previousGeneration=target.get('generation'),
                           epoch=target.get('selectionEpoch'), **common)
    except Exception:
        pass


def drop_event(kind, value, *, reason, attempts=None):
    """Best-effort ``wake.drop`` in the install log of a still-routed project.

    A wake whose project directory is gone has no install log left to reach;
    the queue-side drop ledger (``runtime-wake-drops.json``) records it.
    """
    try:
        if not Path(value).is_dir():
            return False
        from memvane.diagnostics import api as event_log
        return event_log.emit('wake.drop', outcome='dropped', reason=reason,
                              decision=_install_route(value), host='worker', session=None,
                              kind=kind, attempts=attempts)
    except Exception:
        return False


def stall_event(kind, value, *, since, observations, retry_in):
    """Best-effort report of a ``target_preparing`` streak that outlived the stall bound.

    Logged once per streak as a failure (``target_preparing_stalled``), so the
    log summary and errors view show an owner that never became ready.
    """
    try:
        if not Path(value).is_dir():
            return False
        from memvane.diagnostics import api as event_log
        from memvane.journal.api import select_route
        decision = select_route(str(value), action='update')
        return event_log.emit('wake.' + kind.removeprefix('laya-'), outcome='failed',
                              reason='target_preparing_stalled', decision=decision,
                              host='worker', session=None,
                              since=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(since)),
                              observations=observations, retryIn=retry_in)
    except Exception:
        return False


def run(kind, value, *, owner_fd=None, wait=None):
    """Run one wake; ``wait`` is the dispatcher's wait evidence for the event."""
    target = resolve(kind, value)
    if target['terminal']:
        return {'state': 'unchanged'}
    waited = wait or {}
    started = time.monotonic()
    try:
        result = _run_target(kind, value, target, owner_fd)
    except DispatchFailure as exc:
        # Only a deferral's detail is fixed codes; a child's stderr tail never is.
        diagnostic_fields = _diagnostic_fields(target, kind, exc)
        if exc.code == 'target_preparing':
            diagnostic_fields['severity'] = 'warning'
        diagnostic_fields.update(_cleanup_fields(exc))
        _event(target, kind, started, outcome='progress' if _progress(kind, exc) else 'failed',
               reason=exc.code,
               result={'detail': getattr(exc, 'detail', None),
                       'path': getattr(exc, 'member_path', None),
                       'cause': getattr(exc, 'member_cause', None),
                       'compilePass': getattr(exc, 'compile_pass', None)}
               if exc.code in ('target_deferred', 'target_preparing') else None,
               extra={**waited, **diagnostic_fields})
        raise
    except Exception as exc:
        _event(target, kind, started, outcome='failed', reason=type(exc).__name__,
               extra={**waited, **_diagnostic_fields(target, kind, exc), **_cleanup_fields(exc)})
        raise
    _event(target, kind, started, outcome=result.get('state'), reason=result.get('reason'),
           result=result, extra=waited)
    return result


def _carry_cleanup(failure, source):
    """``failure`` carrying the unconfirmed group cleanup of the child ``source``."""
    if getattr(source, 'owned_group', None) == OWNED_GROUP_UNCONFIRMED:
        failure.owned_group = OWNED_GROUP_UNCONFIRMED
    return failure


def _reserve_provider_wake(kind, project, result):
    if (kind != 'laya-compile' or result.get('reason') not in ('provider_limit', 'verify_settlement_wait')
            or result.get('nextDue') is None):
        return
    from memvane.runtime.api import request

    due = result['nextDue']
    if type(due) not in (int, float) or not 0 < due < 10**12:
        raise DispatchFailure('target_result_invalid')
    delay = min(PROVIDER_PROBE_MAX_DELAY, max(0.001, due - time.time()))
    try:
        offered = request(kind, project, start=False, delay=delay)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise DispatchFailure('target_deferred', detail='provider_wake_reservation_failed') from exc
    if not isinstance(offered, dict) or offered.get('status') != 'queued':
        raise DispatchFailure('target_deferred', detail='provider_wake_reservation_failed')


def _retain_writer_deadline(kind, result, failure):
    if kind == 'laya-compile' and result.get('reason') == 'writer_retry_wait':
        due = result.get('nextDue')
        if type(due) not in (int, float) or not 0 < due < 10**12:
            raise DispatchFailure('target_result_invalid')
        failure.next_due = due


def _run_target(kind, value, target, owner_fd):
    from memvane.runtime.api import background_bundle
    try:
        argv = background_bundle().entry('wake', kind, target['project'])
    except (OSError, ValueError) as exc:
        raise DispatchFailure('target_entry_unavailable') from exc
    try:
        options = {'owner_fd': owner_fd} if owner_fd is not None else {}
        child = _run_child(argv, target['project'],
                           SYNC_SECONDS if kind == 'laya-sync' else COMPILE_SECONDS, **options)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _carry_cleanup(DispatchFailure('target_launch_failed'), exc) from exc
    except ValueError as exc:
        raise _carry_cleanup(DispatchFailure('target_child_failed',
                                             detail=str(exc) or type(exc).__name__), exc) from exc
    if child.returncode != 0:
        failure = _carry_cleanup(DispatchFailure('target_child_failed',
                                                 detail=_failure_detail(child)), child)
        failure.child_stderr_available = True
        raise failure
    try:
        result = json.loads(child.stdout.decode('utf-8'))
    except (TypeError, ValueError) as exc:
        raise DispatchFailure('target_result_invalid') from exc
    if not isinstance(result, dict) or result.get('state') not in (
            'indexed', 'unchanged', 'drained', 'pending', 'deferred', 'blocked'):
        raise DispatchFailure('target_result_invalid')
    if result['state'] not in (('drained',) if kind == 'laya-compile' else
                              ('indexed', 'unchanged')):
        if (kind == 'laya-sync' and result['state'] == 'deferred'
                and result.get('reason') == 'laya_service_preparing'):
            # The target just started (or is still loading) its detached
            # embedding owner. Waiting on that owner is not a failed attempt.
            raise DispatchFailure('target_preparing')
        failure = DispatchFailure('target_deferred',
                                  detail=_deferred_detail(result))
        _retain_writer_deadline(kind, result, failure)
        # The fixed-code detail cannot carry a (non-ASCII) card path; the
        # install log names the member the fill stopped at separately.
        failure.member_path = _member_path(result.get('path'))
        failure.member_cause = (_code(result.get('cause'))
                                if failure.member_path is not None else None)
        failure.compile_pass = result.get('compilePass')
        backlog = result.get('backlog')
        # What a compile or first-index pass left to work off, for the queue's streak.
        failure.backlog = backlog if type(backlog) is int and backlog >= 0 else None
        # Which work a first-index pass counts; another branch or a rescan starts its own streak.
        failure.backlog_of = _code(result.get('backlogOf'))
        raise failure
    current = resolve(kind, value)
    if (current['terminal'] or any(current[field] != target[field]
                                   for field in STABLE_TARGET_FIELDS)):
        # A successful sync may advance its journal epoch and indexed
        # generation. It cannot ACK a different install, scope or DB.
        raise DispatchFailure('target_journal_changed')
    _reserve_provider_wake(kind, target['project'], result)
    return result
