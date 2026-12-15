"""When the account-global Selector wakes next: the one calculation every path uses.

The owed obligations are durable: an open apply journal, an open job's ``retry_at`` (a
queued or trained job is due at once unless it holds a revocation), a trainer-failure
block's rearm a day after its ``updated_at``, and the scan due in ``nextCheckAtEpoch``. Open
work is the scan's own outstanding obligation: while a journal or job is open its due wins, and
the scan due (a hint the pass that opened the work left) counts only beside a rearm.

* A wake is never due at or before the pass that registers it: the floor.
* A row of another model family, a batch another job consumed and a final row owe nothing.
* A due further out than its policy allows (a wall clock that stepped back) is pulled in
  once to ``now`` plus that interval and stored, so the next pass reads the same due.
* A due past the wake queue's horizon is a model-free wait: the timer registers the compute
  wake only once the due is within one check interval, and never rewrites the due.
"""
from __future__ import annotations

import json
import os

from . import global_selector_rules as rules

FLOOR_SECONDS = 1
REVOKED = 'global_contributor_revoked'


def wake_delay(due, now):
    """Seconds from ``now`` to ``due``, at least the floor; None past the queue's horizon."""
    wait = max(float(FLOOR_SECONDS), float(due) - float(now))
    return wait if wait <= rules.CHECK_INTERVAL_SECONDS else None


def job_refs(raw):
    try:
        refs = json.loads(raw).get('sourceRefs')
    except (AttributeError, ValueError, TypeError):
        return None
    if not isinstance(refs, list) or not refs or not all(isinstance(ref, dict) for ref in refs):
        return None
    return refs


def rearmable(status, failures, retry_at, attempts):
    """A trainer-failure block: final blocks (apply, fence, spent attempts) write retry_at=0."""
    return (status == 'blocked' and failures >= 3 and rules.finite_timestamp(retry_at) and retry_at > 0
            and attempts < rules.ATTEMPT_LIMIT)


def _owing(row_family, raw, consumed, family, *, unreadable=False):
    """Whether a row can still train: the active family and a batch no other job consumed.

    ``unreadable`` is the answer for refs that do not parse: an open row of them owes the one
    pass that closes it, a block never rearms on them.
    """
    if family is not None and row_family != family:return False
    refs = job_refs(raw)
    if refs is None:return unreadable
    return rules.job_refs_resumable(row_family, refs, consumed)


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _consumed(db, tables):
    if 'global_consumption' not in tables:return set()
    return {row[0] for row in db.execute('SELECT evidence_key FROM global_consumption')}


def _open_due(status, retry_at, reason, now):
    if reason == REVOKED and rules.finite_timestamp(retry_at):return retry_at
    if status in ('queued', 'trained') or not rules.finite_timestamp(retry_at):return now
    return retry_at


_ROWS = ('SELECT j.job_id,j.family,j.manifest,j.status,j.attempts,j.failures,j.retry_at,j.reason,'
         'j.updated_at,c.status FROM global_jobs j LEFT JOIN global_cycles c ON c.cycle_id=j.job_id')
_RESUME_ORDER = " ORDER BY (j.status='trained') DESC,j.created_at DESC,j.rowid DESC"


def _open_row_due(db, row, now):
    job_id, _family, _raw, status, _attempts, _failures, retry_at, reason, _updated, cycle = row
    own = _open_due(status, retry_at, reason, now)
    due = min(own, now + rules.CHECK_INTERVAL_SECONDS)
    effective = rules.effective_job_status(status, cycle, reason)
    if due != own or effective != status:
        db.execute('UPDATE global_jobs SET retry_at=?,status=? WHERE job_id=?', (due, effective, job_id))
        if effective != status and cycle == 'deferred':
            db.execute("UPDATE global_cycles SET status=? WHERE cycle_id=? AND status='deferred'", (effective, job_id))
    return due


def _rearm_row_due(db, row, now):
    job_id, updated = row[0], row[8]
    if updated > now:  # The wall stepped back: the day counts from now.
        db.execute('UPDATE global_jobs SET updated_at=? WHERE job_id=?', (now, job_id))
        updated = now
    return updated + rules.REARM_SECONDS


def _ledger_dues(db, now, family):
    """The open job's due and the earliest rearm due, pulling in and storing a due past its interval.

    The open job is the one the next pass resumes: a trained one first, else the newest; the
    pass supersedes the older open jobs, so their dues are never waited on.
    """
    tables = _tables(db)
    if 'global_jobs' not in tables:return None, None
    consumed = _consumed(db, tables)
    opened, rearms = None, []
    for row in db.execute(_ROWS + _RESUME_ORDER).fetchall():
        _job, row_family, raw, status, attempts, failures, retry_at = row[:7]
        if status in rules.OPEN_JOB_STATUSES:
            if opened is None and _owing(row_family, raw, consumed, family, unreadable=True):
                opened = _open_row_due(db, row, now)
        elif rearmable(status, failures, retry_at, attempts) and _owing(row_family, raw, consumed, family):
            rearms.append(_rearm_row_due(db, row, now))
    return opened, min(rearms, default=None)


def next_due(groot, now, *, family, scan_due=None, timeout=1):
    """The earliest owed due of the Selector, or None when nothing is owed."""
    from . import global_selector as owner
    from . import global_selector_apply as apply_mod
    journal = apply_mod.read_journal(groot)
    if journal and journal['phase'] not in ('rejected', 'activated'):return now
    opened = rearm_due = None
    if os.path.lexists(groot / rules.DATABASE_NAME):
        with owner._db(groot, timeout=timeout) as db:
            opened, rearm_due = _ledger_dues(db, now, family)
    if opened is not None:return opened
    dues = [] if rearm_due is None else [rearm_due]
    if rules.finite_timestamp(scan_due):
        dues.append(min(scan_due, now + rules.CHECK_INTERVAL_SECONDS))
    return min(dues, default=None)


def rearm(groot, now, family):
    """Queue again each owing trainer-failure block a day after it blocked; attempts are kept."""
    from . import global_selector as owner
    if not os.path.lexists(groot / rules.DATABASE_NAME):return
    with owner._db(groot) as db:
        if 'global_jobs' not in _tables(db):return
        consumed = _consumed(db, _tables(db))
        due = [job_id for job_id, row_family, raw, status, attempts, failures, retry_at, _reason, updated, _cycle
               in db.execute(_ROWS).fetchall()
               if rearmable(status, failures, retry_at, attempts) and _owing(row_family, raw, consumed, family)
               and updated + rules.REARM_SECONDS <= now]
        for job_id in due:
            db.execute("UPDATE global_jobs SET status='queued', failures=0, retry_at=0, reason=NULL, updated_at=? "
                       "WHERE job_id=?", (now, job_id))


def resume_at(db, job_id, family):
    """When a trainer-failure block trains again, or None (read only, for display)."""
    tables = _tables(db)
    row = db.execute(_ROWS + ' WHERE j.job_id=?', (job_id,)).fetchone()
    if row is None:return None
    _job, row_family, raw, status, attempts, failures, retry_at, _reason, updated, _cycle = row
    if not rearmable(status, failures, retry_at, attempts):return None
    if not _owing(row_family, raw, _consumed(db, tables), family):return None
    return updated + rules.REARM_SECONDS
