"""Pure wake decisions for runtime_work: validation, ordering, retry and ACK.

No I/O lives here. runtime_work owns SQLite, the dispatch lease and admission
sampling; runtime_handlers owns handler side effects. This module only answers
"is this wake well-formed", "does this kind wait for compute admission", "which
due wake runs next", "did the handler finish" and "when does a failed attempt
come back". Keeping the answers pure lets tests pin the old retry/busy
semantics without a database or a real handler.
"""
from __future__ import annotations

import hashlib
from pathlib import PurePath
from memvane.runtime.types import (DROP_REASONS, Dropped, TargetMissing,
                                   RETRY, DISPATCH_REASONS, DispatchFailure, WakeRetry)

# Lower value runs first. learning, global-selector and auto share a class on
# purpose: all are best-effort background work that must never starve Laya sync/compile.
KINDS = {'laya-sync': 2, 'laya-compile': 2, 'learning': 3, 'global-selector': 3, 'auto': 3}
# Kinds a pre-release build queued that no 1.x host serves: such a row is
# dropped (``RETIRED_DROP_REASON``) instead of waiting for a host forever.
# Any other unknown kind is left for the newer 1.x host that knows it.
RETIRED_KINDS = frozenset(('index', 'update', 'cleanup'))
RETIRED_DROP_REASON = 'retired_kind'
# Handler statuses meaning "not done yet, keep the wake and back off".
MAX_WAKES = 256
# Capacity-deferred wakes kept for promotion when a slot frees; coalesced by
# wake_key like the queue itself. Only beyond this is a wake dropped.
MAX_OVERFLOW = 1024
MAX_TARGET_BYTES = 4096
RETRY_BASE_SECS = 5
RETRY_MAX_EXPONENT = 6
RETRY_MAX_SECS = 300
IDLE_WAIT_SECS = 5
# Counted failures after which a Laya wake is dropped (``retry_cap``) instead
# of retried forever. At the 300 s backoff ceiling this is about 12 hours of
# failing attempts; the next sync/compile request creates a fresh row.
RETRY_CAP_ATTEMPTS = 144
RETRY_CAPPED_KINDS = frozenset(('laya-sync', 'laya-compile'))
# A learning wake that was not done this many counted times in a row (about 24
# hours at the 300 s ceiling: resources never ready, a selector request that
# keeps waiting) is dropped the same way. The next hook launch or selector
# re-offer creates a fresh row.
LEARNING_RETRY_CAP_ATTEMPTS = 288
RETRY_CAPS = {**{kind: RETRY_CAP_ATTEMPTS for kind in RETRY_CAPPED_KINDS},
              'learning': LEARNING_RETRY_CAP_ATTEMPTS,
              'global-selector': LEARNING_RETRY_CAP_ATTEMPTS}
# A project directory that is missing only proves it is gone once it stayed
# missing across this long, from the first missing observation, and over this
# many consecutive missing observations (an unmounted volume or a checkout
# being re-cloned comes back). Missing observations are counted apart from the
# row's attempts, so they neither reach RETRY_CAP_ATTEMPTS nor mix with other
# failures; any other outcome restarts the count.
MISSING_DROP_SECS = 86400
MISSING_DROP_MIN_OBSERVATIONS = 3
# A compile pass that worked part of its backlog off comes back in 30 s without
# counting an attempt. A pass that left less than any pass before it starts
# the streak over (``runtime_work._observe_progress``), so a backlog that keeps
# shrinking never gets here. That many passes in a row without a new low is
# work that keeps being put back; from then on the retries count, so the
# backoff and RETRY_CAP_ATTEMPTS bound it.
COMPILE_PROGRESS_STREAK_CAP = 120
# Failures in a row after which a project's first index loses its place ahead
# of the other rows. It keeps its backoff and RETRY_CAP_ATTEMPTS like any
# sync, and a pass that lowers its backlog gives the place back.
INITIAL_BUILD_FAILURE_CAP = 3
# Reason recorded when a handler returns falsy without raising.
NOT_DONE_REASON = 'pending'
# A target that has just started (or is still loading) its detached owner is
# waiting on that owner, not failing. Its wake returns after a fixed delay and
# does not grow the failure backoff. The query path starts the owner itself,
# so this retry only has to run the sync once the owner is up.
UNCOUNTED_DISPATCH_REASONS = frozenset(('target_preparing',))
PREPARING_RETRY_SECS = 15
# An owner that is still not ready after this long is not loading; something
# refuses to adopt the install. The wake keeps waiting without counting, but at the capped backoff,
# and the streak is reported once (``runtime_work`` keeps its first sighting).
PREPARING_STALL_SECS = 300
# Reasons only a newer host (or the install's own major) can serve: the row
# stays exactly as it is, and this host looks at it again only after this long
# or once its revision changes.
OTHER_HOST_REASONS = frozenset(('writer_floor', 'state_format_mismatch'))
OTHER_HOST_RECHECK_SECS = RETRY_MAX_SECS


def validate_wake(kind, target):
    """Raise ValueError('invalid_runtime_wake') unless (kind, target) is fixed-shape."""
    if kind not in KINDS or not isinstance(target, str) or len(target.encode()) > MAX_TARGET_BYTES:
        raise ValueError('invalid_runtime_wake')
    if not PurePath(target).is_absolute() or '\x00' in target:
        raise ValueError('invalid_runtime_wake')


def wake_key(kind, target):
    """Coalescing identity: one row per (kind, target); repeats bump its revision."""
    return hashlib.sha256((kind + '\0' + target).encode()).hexdigest()


def capacity_limit(kind, max_wakes=MAX_WAKES):
    """Row count at which a *new* wake is refused (one below ``max_wakes`` for every kind)."""
    return max_wakes - 1


def needs_compute_admission(kind):
    """Only learning/auto wait for the shared compute admission before dispatch.

    The wake is only a dispatch hint. Laya sync/compile work has its own
    admission and retained content queues in its handlers, so a
    training-sized memory reserve must not hold those wakes here.
    """
    return kind in ('learning', 'global-selector', 'auto')


def due_rows(rows, now):
    return [row for row in rows if row['kind'] in KINDS and row['due'] <= now]


def any_due(rows, now):
    """Whether a worker has anything to run now; backed-off rows alone do not count."""
    return any(row['kind'] in KINDS and row['due'] <= now for row in rows)


def _order(row, first):
    return (row['id'] not in first, KINDS[row['kind']], row['due'], row['id'])


def next_row(due, first=frozenset()):
    """Highest-priority due wake: ids in ``first``, then kind class, oldest due, id."""
    return min(due, key=lambda row: _order(row, first))


def first_rows(rows, builds):
    """Ids of the first-index rows (``builds``) that still go ahead of every other row."""
    return frozenset(row['id'] for row in rows
                     if row['id'] in builds and row['attempts'] < INITIAL_BUILD_FAILURE_CAP)


def rows_ahead(rows, key, first, now):
    """``{running, waiting}``: what runs before the row ``key``, by kind.

    ``running`` is the kind of another row in execution (None when there is
    none) and ``waiting`` counts the due rows picked earlier. Every due row
    is ahead of a row that is not due yet; every row is ahead of one that is
    not in ``rows`` (kept outside the full queue).
    """
    mine = next((row for row in rows if row['id'] == key), None)
    others = [row for row in rows if row['id'] != key and row['kind'] in KINDS]
    running = next((row['kind'] for row in others if row['status'] == 'running'), None)
    if mine is not None and mine['status'] == 'running':
        return {'running': None, 'waiting': {}}
    waiting = {}
    for row in others:
        if row['status'] == 'running' or (mine is not None and not _runs_before(row, mine, first, now)):
            continue
        waiting[row['kind']] = waiting.get(row['kind'], 0) + 1
    return {'running': running, 'waiting': waiting}


def _runs_before(row, mine, first, now):
    return row['due'] <= now and (mine['due'] > now or _order(row, first) < _order(mine, first))


def idle_wait(remaining):
    """Sleep while nothing is due or admission says no, never past the deadline."""
    return min(IDLE_WAIT_SECS, max(0, remaining))


def handler_done(status):
    """ACK predicate for status-returning handlers (learning, auto)."""
    return status not in RETRY


def retry_delay(attempts):
    """Exponential backoff from prior attempts: 5, 10, 20 ... capped at 300 seconds."""
    return min(RETRY_MAX_SECS, RETRY_BASE_SECS * 2 ** min(attempts, RETRY_MAX_EXPONENT))


def failure_reason(error):
    if isinstance(error, TargetMissing):
        return 'target_missing'
    if isinstance(error, DispatchFailure):
        return 'dispatch:' + error.code
    return NOT_DONE_REASON if error is None else type(error).__name__


def compile_progress(kind, error):
    """A compile wake whose pass reported progress with work left."""
    return (kind == 'laya-compile' and isinstance(error, DispatchFailure)
            and error.code == 'target_deferred'
            and error.detail == 'deferred:pending:compile_progress')


SYNC_PROGRESS = ('deferred:pending:schema3_progress_ingest', 'deferred:pending:schema3_progress_vector')


def _sync_progress(kind, error):
    return (kind == 'laya-sync' and isinstance(error, DispatchFailure)
            and error.code == 'target_deferred' and error.detail in SYNC_PROGRESS)


def measured_progress(kind, error, initial=False):
    """A pass whose left backlog is compared with the lowest one before it."""
    return compile_progress(kind, error) or (initial and _sync_progress(kind, error))


def ends_progress(step, progressing, initial=False):
    """Whether this outcome drops the wake's recorded backlog floor.

    An uncounted outcome in between (owner busy, target preparing) is no
    verdict on the backlog, so the floor stays. A first index keeps it
    through counted failures too: a failure between two passes that put the
    same cards back must not make the second one look like progress.
    """
    return bool(step['ack'] or (step['count'] and not progressing and not initial))


def _sync_progress_step(kind, error, now, initial, progress):
    """The uncounted retry of a sync pass that added data, or None.

    A first index goes on at once and starts its failure count over, but
    only when it lowered its backlog floor (``progress`` 0). Otherwise the
    pass is counted like a failure, which bounds a build that never shrinks.
    """
    if not _sync_progress(kind, error) or (initial and progress != 0):
        return None
    step = {'ack': False, 'due': now if initial else now + 30, 'reason': failure_reason(error), 'count': 0}
    return {**step, 'reset': True} if initial else step


COMPILE_PATHS_UNAVAILABLE = 'compile_paths_unavailable'


def offer_update(pull_due, delay):
    if pull_due:
        return (",due=MIN(due,excluded.due),reason=CASE WHEN kind='laya-compile' AND status='running' "
                "THEN :path_recheck ELSE reason END")
    if delay:
        return (",due=CASE WHEN status='running' THEN MAX(due,excluded.due) ELSE due END"
                ",reason=CASE WHEN status='running' THEN excluded.reason ELSE reason END")
    return (",due=CASE WHEN reason=:delayed THEN MIN(due,excluded.due) ELSE due END"
            ",reason=CASE WHEN reason=:delayed THEN NULL ELSE reason END")


def _compile_wait_due(kind, error, now, attempts):
    if kind != 'laya-compile' or not isinstance(error, DispatchFailure) or error.code != 'target_deferred':
        return None
    if error.detail == 'deferred:deferred:owner_busy':
        return now + retry_delay(attempts)
    if error.detail == 'deferred:deferred:compile_paths_unavailable':
        return now + 300
    if error.detail == 'deferred:deferred:writer_retry_wait' and hasattr(error, 'next_due'):
        return max(now, error.next_due)
    return None


def _handler_outcome(done, error, now):
    if error is not None:return None
    if isinstance(done, WakeRetry):
        return {'ack': False, 'due': now + done.delay, 'reason': done.reason,
                'count': 0, 'revision_scoped': True}
    if not done:return None
    step = {'ack': True, 'due': now, 'reason': None, 'count': 0}
    if isinstance(done, Dropped):step['drop'] = done.reason
    return step


def settle(attempts, *, done, now, error=None, kind=None, missing=None, preparing=None,
           reported=False, progress=None, initial=False):
    """Decide what happens to a claimed wake after one execution.

    leave: the row goes back to pending with its due, attempts and reason as
    they were (``OTHER_HOST_REASONS``); the caller records the skip apart.
    ack: delete the claimed revision; a newer revision (enqueued while running)
    survives and is re-pended at ``due`` without counting an attempt.
    retry: keep the row, push ``due`` back by the backoff and count the attempt.
    An owner that is still preparing is retried after a fixed delay without
    counting; the prior count from real failures is kept unchanged.
    drop: an ACK that is recorded as a drop. A handler's ``Dropped`` answer
    (target gone) and a wake whose counted failures reach its kind's cap
    (``RETRY_CAPS``: Laya and learning wakes) are dropped; the cap is checked only here, after a
    real attempt, so an explicit re-request still runs once. A ``TargetMissing``
    failure does not count an attempt: ``missing`` is ``(first_seen,
    observations)`` of the consecutive missing streak including this one. It
    backs off by that streak and is dropped (``target_missing``) only once the
    streak has ``MISSING_DROP_MIN_OBSERVATIONS`` observations spanning
    ``MISSING_DROP_SECS`` from the first.
    ``preparing`` is ``(first_seen, observations)`` of the consecutive
    preparing streak. Once it spans ``PREPARING_STALL_SECS`` the wait retries
    at ``RETRY_MAX_SECS`` and, unless ``reported``, the step carries
    ``stalled`` so the caller reports the streak once. It is never dropped.
    ``progress`` is the number of consecutive ``compile_progress`` passes of
    this wake that did not lower its backlog floor, this one included. Past
    ``COMPILE_PROGRESS_STREAK_CAP`` the retry is counted like any failure.
    ``initial`` marks a project's first index (``_sync_progress_step``);
    ``reset`` in the step sets the row's failure count back to 0.
    """
    if (step := _handler_outcome(done, error, now)) is not None:return step
    if (step := _sync_progress_step(kind, error, now, initial, progress)) is not None:return step
    if (compile_progress(kind, error)
            and (progress is None or progress <= COMPILE_PROGRESS_STREAK_CAP)):
        return {'ack': False, 'due': now + 30,
                'reason': failure_reason(error), 'count': 0}
    due = _compile_wait_due(kind, error, now, attempts)
    if due is not None:
        reason = (COMPILE_PATHS_UNAVAILABLE if error.detail == 'deferred:deferred:compile_paths_unavailable'
                  else failure_reason(error))
        return {'ack': False, 'due': due, 'reason': reason, 'count': 0}
    if isinstance(error, DispatchFailure) and error.code in OTHER_HOST_REASONS:
        # A newer host may process this row: leave its due, attempts and
        # reason untouched; never ACK, push or exhaust it.
        return {'ack': False, 'leave': True, 'due': None,
                'reason': failure_reason(error), 'count': 0}
    if isinstance(error, DispatchFailure) and error.code in UNCOUNTED_DISPATCH_REASONS:
        step = {'ack': False, 'due': now + PREPARING_RETRY_SECS,
                'reason': failure_reason(error), 'count': 0}
        if preparing is not None and now - preparing[0] >= PREPARING_STALL_SECS:
            step['due'] = now + RETRY_MAX_SECS
            if not reported:
                step['stalled'] = True
        return step
    if isinstance(error, TargetMissing):
        first, seen = missing if missing is not None else (now, 1)
        if seen >= MISSING_DROP_MIN_OBSERVATIONS and now - first >= MISSING_DROP_SECS:
            return {'ack': True, 'due': now, 'reason': failure_reason(error), 'count': 0,
                    'drop': 'target_missing'}
        return {'ack': False, 'due': now + retry_delay(max(0, seen - 1)),
                'reason': failure_reason(error), 'count': 0}
    if kind in RETRY_CAPS and attempts + 1 >= RETRY_CAPS[kind]:
        return {'ack': True, 'due': now, 'reason': failure_reason(error), 'count': 1,
                'drop': 'retry_cap'}
    return {'ack': False, 'due': now + retry_delay(attempts), 'reason': failure_reason(error),
            'count': 1}
