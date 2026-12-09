"""Dashboard-process state of the wiki trash action: approved plans, refresh runs, refresh failures.

``run`` is the dashboard's action runner (``entry/run.py ui action-wiki-trash-*``
in a subprocess); it returns ``(returncode, json)`` or None after it reported
its own error. The preview and apply calls block their HTTP request for at
most 30 s and 60 s. The inventory refresh runs the official host listings
(120 s each) in one background subprocess at a time and never inside an HTTP
request; ``GET /api/overview`` starts nothing.

A refresh that timed out or failed is remembered per ``(targetId, host,
records stamp)`` for ``FAILURE_SECONDS`` (R15-T2). While remembered, the
preview shows the project as ``refresh_failed`` (``host_inventory_unavailable``
with ``refreshFailure`` and ``retryable``) and a new refresh may be requested at
once; after it expires, or once the records stamp moves, the project is back to
``inventory_refresh_required``. A successful refresh forgets the failure. No
state here approves a removal: only an exact cache hit does.
"""
from __future__ import annotations

from collections import OrderedDict
import threading
import time

FAILURE_SECONDS = 600.0
PREVIEW_TIMEOUT = 30
APPLY_TIMEOUT = 60
REFRESH_TIMEOUT = 600
_MAX_PLANS = 4

_lock = threading.Lock()
_plans: OrderedDict = OrderedDict()
_failures: dict = {}
_refresh = {'running': False}


def _failure(target_id: str, misses) -> dict | None:
    now = time.monotonic()
    for key in [key for key, (_, at) in _failures.items() if now - at >= FAILURE_SECONDS]:
        del _failures[key]
    for host, stamp in misses:
        found = _failures.get((target_id, host, stamp))
        if found is not None:
            return {'host': host, 'reason': found[0]}
    return None


def _annotate(rows: list) -> None:
    with _lock:
        for row in rows:
            misses = row.pop('misses', None) or ()
            if row.get('state') != 'refresh_required':
                continue
            failed = _failure(row['targetId'], [tuple(item) for item in misses])
            if failed is not None:
                row.update(state='refresh_failed', reason='host_inventory_unavailable',
                           refreshFailure=failed, retryable=True)
            else:
                row['retryable'] = True


def preview(run):
    """``(status, payload)`` of a new preview; the sealed plan stays in this process."""
    ran = run(['ui', 'action-wiki-trash-preview'], timeout=PREVIEW_TIMEOUT)
    if ran is None:
        return None
    code, result = ran
    if code != 0 or result.get('status') != 'preview':
        return 502, {**result, 'error': 'wiki_trash_preview_failed', 'code': 'wiki_trash_preview_failed'}
    plan = result.pop('plan', None)
    _annotate(result.get('projects', []))
    sha = result.get('previewSha256')
    with _lock:
        if plan is not None and sha:
            _plans[sha] = plan
            while len(_plans) > _MAX_PLANS:
                _plans.popitem(last=False)
        result['refreshRunning'] = _refresh['running']
    result['needsInventoryRefresh'] = any(row.get('retryable') for row in result.get('projects', ()))
    return 200, result


def apply(run, sha: str):
    """``(status, payload)`` of applying the plan approved as ``sha``; the plan is used once."""
    with _lock:
        plan = _plans.get(sha)
    if plan is None:
        return 409, {'status': 'rejected', 'reason': 'wiki_trash_preview_expired',
                     'error': 'wiki_trash_preview_expired', 'code': 'wiki_trash_preview_expired'}
    ran = run(['ui', 'action-wiki-trash-apply', '--preview-sha256', sha, '--plan-stdin'],
              stdin_payload=plan, timeout=APPLY_TIMEOUT)
    if ran is None:
        return None
    code, result = ran
    if code != 0 or result.get('status') not in ('done', 'partial'):
        reason = result.get('reason') or 'wiki_trash_apply_failed'
        return 409, {**result, 'error': reason, 'code': reason}
    with _lock:
        _plans.pop(sha, None)
    return 200, result


def record_refresh(result) -> None:
    """Remember failed host refreshes and forget the ones that now succeeded."""
    now = time.monotonic()
    with _lock:
        for row in result.get('projects', ()) if isinstance(result, dict) else ():
            for host in row.get('hosts', ()):
                if host.get('outcome') == 'refreshed':
                    for key in [key for key in _failures if key[:2] == (row['targetId'], host['host'])]:
                        del _failures[key]
                elif host.get('stamp'):
                    _failures[(row['targetId'], host['host'], host['stamp'])] = (host['outcome'], now)


def refresh(run_action, notify):
    """Start one background inventory refresh; ``(202, {status})`` at once."""
    with _lock:
        if _refresh['running']:
            return 202, {'status': 'already_running'}
        _refresh['running'] = True

    def work():
        try:
            code, result = run_action(['ui', 'action-wiki-trash-refresh-inventory'], timeout=REFRESH_TIMEOUT)
            if code == 0:
                record_refresh(result)
        except (RuntimeError, OSError, ValueError, TypeError):
            pass  # The next preview shows the project as still needing a refresh.
        finally:
            with _lock:
                _refresh['running'] = False
            notify()

    threading.Thread(target=work, name='memvane-wiki-trash-refresh', daemon=True).start()
    return 202, {'status': 'refreshing'}
