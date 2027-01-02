"""How long a claimed ``laya-sync`` wake waited and why, for its ``wake.sync`` event.

Measurement only: nothing here changes a due, an order or an ACK. The dispatcher
passes the row it claimed and ``busy``, the worker's latest unbroken stretch of
work, which ``lock_holder`` carries from one worker to the next. The time and
cause of a failed attempt come from the records the queue already keeps.
"""
from __future__ import annotations

from memvane.runtime import runtime_wake_policy as wake_policy

# Runs this close together are one stretch of work (a worker handing over to its successor).
GAP_SECS = 5
# Deferral codes that say another holder had the owner or a learning gate.
_OWNER_CODES = frozenset(('owner_busy', 'learning_compute_busy', 'learning_deferred_inference',
                          'learning_inference_deadline'))
# Uncounted or recorded elsewhere: the row's attempts do not give their backoff.
_NOT_COUNTED = ('target_missing', 'dispatch:target_deferred', 'dispatch:target_preparing')


def extend(busy, start, end):
    """``busy`` (``[start, end]`` wall seconds or None) after one more run."""
    if busy is None or not busy[0] <= start <= busy[1] + GAP_SECS:
        return [start, end]
    return [busy[0], max(busy[1], end)]


def _cause(why):
    codes = why.split(':')
    if not _OWNER_CODES.isdisjoint(codes):
        return 'owner_busy'
    return ('resource_admission' if any(code.endswith(('deferred_resource', 'resource_deferred')) for code in codes)
            else 'retry_backoff')


def _failed_attempt(root, row):
    """``(when, why)`` of the failed attempt that set this row's due, or None.

    The failure and preparing files hold the time. A failure without a detail
    is in neither; its counted backoff gives it back.
    """
    from memvane.runtime import runtime_work as work
    reason = row['reason']
    if reason is None or reason == work.DELAYED_REASON:
        return None
    for name, when in ((work.FAILURE_DETAIL_FILE, 'at'), (work.PREPARING_FILE, 'last')):
        entry = work._read_map(root / name).get(row['id'])
        if (isinstance(entry, dict) and entry.get('reason') == reason and type(entry.get(when)) in (int, float)
                and 0 <= row['due'] - entry[when] <= wake_policy.RETRY_MAX_SECS + GAP_SECS):
            # Only a deferral's detail is fixed codes; a child's stderr tail is not.
            return entry[when], entry['detail'] if reason == 'dispatch:target_deferred' else reason
    if row['attempts'] < 1 or reason in _NOT_COUNTED:
        return None
    return row['due'] - wake_policy.retry_delay(row['attempts'] - 1), reason


def evidence(root, row, now, busy):
    """``{waitMs, waitReason}`` of the row claimed at ``now``; {} when it cannot be told.

    The wait runs from the row's due, or from the failed attempt that pushed it
    back; that part carries the attempt's cause. After the due, the overlap
    with ``busy`` (the worker ran other wakes) is ``owner_busy`` and the rest
    ``dispatcher_idle``. The reason is the one of the longest part.
    """
    try:
        due = row['due']
        since, why = _failed_attempt(root, row) or (due, '')
        late = max(0, now - due)
        held = 0 if busy is None else max(0, min(now, busy[1]) - max(due, busy[0]))
        parts = {'dispatcher_idle': late - held, 'owner_busy': held}
        cause = _cause(why)
        parts[cause] = parts.get(cause, 0) + due - since
        return {'waitMs': round(max(0, now - since) * 1000), 'waitReason': max(parts, key=parts.get)}
    except Exception:  # noqa: BLE001 - a measurement never holds back the wake
        return {}
