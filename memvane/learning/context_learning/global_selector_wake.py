"""When the account-global Selector is due: the ledger is the one source.

The owed obligations are durable: an open apply journal, an open job's ``retry_at`` (a
queued or trained job is due at once unless it holds a revocation), a trainer-failure
block's rearm a day after its ``updated_at``, and the scan due in ``nextCheckAtEpoch``. Open
work is the scan's own outstanding obligation: while a journal or job is open its due wins, and
the scan due (a hint the pass that opened the work left) counts only beside a rearm.

* The runtime wake queue holds no future due of the Selector: a wake is a run-now request. The
  periodic check (``global_selector_recovery.reconcile_wake``, each timer tick) offers one only
  once the ledger's due has come.
* A row of another model family, a batch another job consumed and a final row owe nothing.
* A due further out than its interval (a wall clock that stepped back) is written once as
  ``now`` plus that interval, compared and set, so the next read finds the same due.
* A pass that ends with an obligation still due holds that obligation (``settle_pass``): 60
  seconds, doubling to a day while its state stays the same; a changed state voids the hold.
"""
from __future__ import annotations

import json
import os

from . import global_selector_rules as rules

REVOKED = 'global_contributor_revoked'
HOLD_START_SECONDS = 60
HOLD_MAX_SECONDS = rules.REARM_SECONDS
SCAN = 'scan'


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
_RESUME_ORDER = " ORDER BY j.created_at,j.rowid"


def _open_row_due(db, row, now, write=True):
    job_id, _family, _raw, status, _attempts, _failures, retry_at, reason, _updated, cycle = row
    own = _open_due(status, retry_at, reason, now)
    due = min(own, now + rules.CHECK_INTERVAL_SECONDS)
    effective = rules.effective_job_status(status, cycle, reason)
    if write and (due != own or effective != status):
        db.execute('UPDATE global_jobs SET retry_at=?,status=? WHERE job_id=?', (due, effective, job_id))
        if effective != status and cycle == 'deferred':
            db.execute("UPDATE global_cycles SET status=? WHERE cycle_id=? AND status='deferred'", (effective, job_id))
    return due


def _rearm_row_due(db, row, now, write=True):
    job_id, updated = row[0], row[8]
    if updated > now:  # The wall stepped back: the day counts from now.
        if write:db.execute('UPDATE global_jobs SET updated_at=? WHERE job_id=?', (now, job_id))
        updated = now
    return updated + rules.REARM_SECONDS


def _job_key(job_id):
    return 'job:' + job_id


def _state(row, journal_tag=None):
    """What a hold on a job is bound to: its status, counts, reason, cycle and open journal."""
    if row is None:return json.dumps([None, journal_tag])
    _job, _family, _raw, status, attempts, failures, _retry, reason, _updated, cycle = row
    return json.dumps([status, attempts, failures, reason, cycle, journal_tag])


def _holds(db, tables):
    if 'global_wake_holds' not in tables:return {}
    return {key: (state, until, backoff) for key, state, until, backoff
            in db.execute('SELECT obligation,state,until,backoff FROM global_wake_holds')}


def _held(db, holds, key, state, due, now, write=True):
    """``due``, or the later end of a hold still bound to this state (a stepped-back end is set once)."""
    hold = holds.get(key)
    if hold is None or hold[0] != state:return due
    until, limit = hold[1], now + hold[2]
    if until > limit:  # The wall stepped back: the hold ends one backoff from now.
        # Rowcount unchecked: a lost CAS leaves another writer's end, and the next read clamps it again.
        if write:db.execute('UPDATE global_wake_holds SET until=? WHERE obligation=? AND until=?', (limit, key, until))
        until = limit
    return max(due, until)


def _job_row(db, job_id):
    return db.execute(_ROWS + ' WHERE j.job_id=?', (job_id,)).fetchone()


def _owed_db(groot, db, now, family, journal, scan_due, scan_input, write=True):
    """Each owed obligation as ``(due, key, state)``; the earliest is the ledger's due.

    ``write`` stores the stepped-back clamps; without it the same dues are only read.
    """
    tables = _tables(db)
    holds = _holds(db, tables)
    if journal is not None:
        tag = [journal['phase'], journal.get('apply_id')]
        row = _job_row(db, journal['cycle_id']) if 'global_jobs' in tables else None
        own = now  # An open journal is due now, unless its job holds a revocation: that hold's end.
        if row is not None and row[3] in rules.OPEN_JOB_STATUSES:
            own = _open_row_due(db, row, now, write)
            row = _job_row(db, row[0])
        key, state = _job_key(journal['cycle_id']), _state(row, tag)
        return [(_held(db, holds, key, state, own, now, write), key, state)]
    owed = []
    if 'global_jobs' in tables:
        consumed = _consumed(db, tables)
        opened = None
        from .global_selector_recovery import _has_evidence
        rows = db.execute(_ROWS + _RESUME_ORDER).fetchall()
        rows.sort(key=lambda row: not _has_evidence(groot, row[0], row[3])
                  if row[3] in rules.OPEN_JOB_STATUSES else True)
        for row in rows:
            _job, row_family, raw, status, attempts, failures, retry_at = row[:7]
            if status in rules.OPEN_JOB_STATUSES:
                if opened is None and _owing(row_family, raw, consumed, family, unreadable=True):
                    own = _open_row_due(db, row, now, write)
                    opened = (own, _job_row(db, row[0]))
            elif rearmable(status, failures, retry_at, attempts) and _owing(row_family, raw, consumed, family):
                own = _rearm_row_due(db, row, now, write)
                key, state = _job_key(row[0]), _state(_job_row(db, row[0]))
                owed.append((_held(db, holds, key, state, own, now, write), key, state))
        if opened is not None:
            own, row = opened
            key, state = _job_key(row[0]), _state(row)
            return [(_held(db, holds, key, state, own, now, write), key, state)]
    if rules.finite_timestamp(scan_due):
        state = json.dumps([scan_due, scan_input])
        own = min(scan_due, now + rules.CHECK_INTERVAL_SECONDS)
        owed.append((_held(db, holds, SCAN, state, own, now, write), SCAN, state))
    return owed


def _open_journal(groot):
    from . import global_selector_apply as apply_mod
    journal = apply_mod.read_journal(groot)
    return journal if journal and journal['phase'] not in ('rejected', 'activated') else None


def owed(groot, now, *, family, scan_due=None, scan_input=None, timeout=1, write=True):
    """The obligation the Selector is due for first, ``(due, key, state)``, or None when nothing is owed."""
    from . import global_selector as owner
    journal = _open_journal(groot)
    if not os.path.lexists(groot / rules.DATABASE_NAME):
        if journal is not None:return now, _job_key(journal['cycle_id']), _state(None, [journal['phase'], journal.get('apply_id')])
        if not rules.finite_timestamp(scan_due):return None
        return min(scan_due, now + rules.CHECK_INTERVAL_SECONDS), SCAN, json.dumps([scan_due, scan_input])
    with owner._db(groot, timeout=timeout, read_only=not write) as db:
        return min(_owed_db(groot, db, now, family, journal, scan_due, scan_input, write), default=None)


def next_due(groot, now, *, family, scan_due=None, scan_input=None, timeout=1, write=True):
    """The earliest owed due of the Selector, or None when nothing is owed."""
    found = owed(groot, now, family=family, scan_due=scan_due, scan_input=scan_input, timeout=timeout, write=write)
    return None if found is None else found[0]


def settle_pass(groot, now, *, family, floor=0, hold_scan=True):
    """After a pass: an obligation still due is held, so the check does not dispatch it again at once.

    The hold starts at 60 seconds (or ``floor``, a resource retry's own delay) and doubles while the
    obligation keeps its state, up to a day. Returns the ledger's next due, or None.
    """
    from . import global_selector as owner
    while True:
        schedule = owner._read_schedule(groot, strict=True) or {}
        journal = _open_journal(groot)
        scan_due, scan_input = schedule.get('nextCheckAtEpoch'), schedule.get('inputDigest')
        if not os.path.lexists(groot / rules.DATABASE_NAME) and journal is None and not rules.finite_timestamp(scan_due):
            return None
        with owner._db(groot) as db:
            found = min(_owed_db(groot, db, now, family, journal, scan_due, scan_input), default=None)
            if found is None or found[0] > now:return None if found is None else found[0]
            if found[1] == SCAN and not hold_scan:
                return found[0]  # This pass settled older work, or a concurrent handoff owns the due.
            if schedule.get('reconcilePending') is not False:
                return _hold(db, found, now, floor)
        owner._write_schedule(groot)  # A due obligation needs the timer's check: the hint says so first.


def _hold(db, found, now, floor):
    _due, key, state = found
    prior = _holds(db, _tables(db)).get(key)
    backoff = min(HOLD_MAX_SECONDS, prior[2] * 2) if prior is not None and prior[0] == state else HOLD_START_SECONDS
    backoff = min(HOLD_MAX_SECONDS, max(backoff, floor))
    placeholders = ','.join('?' * len(rules.OPEN_JOB_STATUSES))
    # A hold of a job that no longer owes anything is spent.
    db.execute(f"DELETE FROM global_wake_holds WHERE obligation<>? AND substr(obligation,5) NOT IN "
               f"(SELECT job_id FROM global_jobs WHERE status IN ({placeholders},'blocked'))",
               (SCAN, *rules.OPEN_JOB_STATUSES))
    db.execute('INSERT INTO global_wake_holds VALUES (?,?,?,?) ON CONFLICT(obligation) DO UPDATE SET '
               'state=excluded.state,until=excluded.until,backoff=excluded.backoff',
               (key, state, now + backoff, backoff))
    return now + backoff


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


def create_hold_table(db):
    # Each obligation a pass ended still due on, held until ``until`` while its ``state`` holds (``settle_pass``).
    db.execute('CREATE TABLE IF NOT EXISTS global_wake_holds (obligation TEXT PRIMARY KEY, state TEXT NOT NULL, '
               'until REAL NOT NULL, backoff REAL NOT NULL)')


def offer(groot, *, queue=None):
    """A run-now wake, the only wake the Selector offers."""
    if queue is not None:
        return queue.offer(rules.WAKE_KIND, str(groot))
    from memvane.runtime import api as runtime_work
    return runtime_work.request(rules.WAKE_KIND, str(groot))


def registered(receipt):
    # Queued, retained and a kept row all commit an obligation. A drop or missing receipt requires a retry.
    if isinstance(receipt, dict):
        receipt = receipt.get('status')
    return receipt in ('queued', 'retained', 'deferred_queue_capacity_retained', 'existing')
