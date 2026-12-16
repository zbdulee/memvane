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
* A pass that ends where the previous one ended (same fingerprint of the ledger's judgement
  inputs, no schedule writer in between) backs its next wake off: 60 seconds, doubling to a
  day. Any change of those inputs resets it. A new input's own offer is not held by it.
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


BACKOFF_START_SECONDS = 60
BACKOFF_MAX_SECONDS = rules.REARM_SECONDS
_PACE = 'pass'


def _pace_row(db):
    if 'global_wake_pace' not in _tables(db):return None
    return db.execute('SELECT fingerprint,backoff,not_before,schedule_seq FROM global_wake_pace WHERE name=?',
                      (_PACE,)).fetchone()


def inventory_digest(projects, cases=()):
    """The pass's inventory inputs: each eligible namespace with its family, and each gold case."""
    return rules.sha256_json([sorted([str(item['ns_root']), item['family']] for item in projects),
                              sorted(item['evidence_key'] for item in cases)])


def fingerprint(groot, db, inventory):
    """Every durable input a pass judges by: rows, consumption, the apply journal, the pointer, the inventory.

    Dues (``retry_at``, ``updated_at``) are left out: a pass rewrites them without progress.
    """
    from . import global_selector_apply as apply_mod
    journal = apply_mod.read_journal(groot)
    pointer = apply_mod.read_pointer(groot)
    return rules.sha256_json([
        db.execute('SELECT job_id,family,status,attempts,failures FROM global_jobs ORDER BY job_id').fetchall(),
        db.execute('SELECT cycle_id,status FROM global_cycles ORDER BY cycle_id').fetchall(),
        sorted(_consumed(db, _tables(db))),
        None if journal is None else [journal['phase'], journal['cycle_id'], journal.get('apply_id')],
        None if pointer is None else pointer['application']['id'],
        inventory,
    ])


def pace(groot, now, scan, saved_seq, *, owed):
    """Record this pass's fingerprint; the earliest time its next wake may run (0: no backoff)."""
    from . import global_selector as owner
    with owner._db(groot) as db:
        seen = fingerprint(groot, db, scan.get('inventory'))
        prior = _pace_row(db)
        quiet = owed and prior is not None and prior[0] == seen and prior[3] == scan['start']
        backoff = min(BACKOFF_MAX_SECONDS, max(BACKOFF_START_SECONDS, prior[1] * 2)) if quiet else 0
        not_before = now + backoff if backoff else 0
        db.execute('INSERT INTO global_wake_pace VALUES (?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET '
                   'fingerprint=excluded.fingerprint,backoff=excluded.backoff,not_before=excluded.not_before,'
                   'schedule_seq=excluded.schedule_seq', (_PACE, seen, backoff, not_before, saved_seq))
    return not_before


def held(groot, due, now, seq, *, timeout=1):
    """``due`` no earlier than the last pass's backoff while no schedule writer came after that pass.

    A wall that stepped back holds at most one backoff from ``now``.
    """
    from . import global_selector as owner
    if not os.path.lexists(groot / rules.DATABASE_NAME):return due
    with owner._db(groot, read_only=True, timeout=timeout) as db:
        prior = _pace_row(db)
    if prior is None or not prior[1] or prior[3] != seq:return due
    return max(due, min(prior[2], now + prior[1]))


def create_pace_table(db):
    # The last pass's judgement fingerprint and wake backoff (``pace``).
    db.execute('CREATE TABLE IF NOT EXISTS global_wake_pace (name TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, '
               'backoff REAL NOT NULL, not_before REAL NOT NULL, schedule_seq INTEGER NOT NULL)')


def offer(groot, delay: float, *, queue=None, earliest=False):
    clamped = max(float(FLOOR_SECONDS), min(float(rules.CHECK_INTERVAL_SECONDS), float(delay)))
    if queue is not None:
        return queue.offer(rules.WAKE_KIND, str(groot), delay=clamped, **({'earliest': True} if earliest else {}))
    from memvane.runtime import api as runtime_work
    return runtime_work.request(rules.WAKE_KIND, str(groot), delay=clamped, earliest=earliest)


def claimed_snapshot(groot, queue=None, claimed=None):
    """The wake revision this pass read before its ledger: the one its own alignment requires.

    A pass a wake dispatched owns that claimed revision; any other pass reads its queue's row.
    """
    if claimed:
        return {'revision': claimed.get('revision'), 'overflow': None}
    return None if queue is None else queue.snapshot(rules.WAKE_KIND, str(groot))


def align(groot, due, scan, *, queue=None):
    """Set this pass's wake to the ledger's due unless an offer arrived after the pass read the row."""
    now = scan['clock']()
    at = max(float(due), now + FLOOR_SECONDS)
    if queue is not None:
        return queue.align(rules.WAKE_KIND, str(groot), at, seen=scan.get('seen'), own=True, now=now, low=due)
    from memvane.runtime import api as runtime_work
    return runtime_work.request(rules.WAKE_KIND, str(groot), due=at, seen=scan.get('seen'), low=due)


def registered(receipt):
    # Queued, retained and an aligned or kept row all commit an obligation. A drop or missing receipt requires a retry.
    if isinstance(receipt, dict):
        receipt = receipt.get('status')
    return receipt in ('queued', 'retained', 'deferred_queue_capacity_retained', 'aligned', 'existing')
