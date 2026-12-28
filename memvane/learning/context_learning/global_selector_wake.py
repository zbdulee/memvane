"""When the account-global Selector is due: the ledger is the one source.

The owed obligations are durable: an open apply journal, an open job's ``retry_at`` (a
queued or trained job is due at once unless it holds a revocation), a trainer-failure
block's rearm a day after its ``updated_at``, and the scan due in ``nextCheckAtEpoch``. Open
work is the scan's own outstanding obligation: while a journal or job is open its due wins, and
the scan due (a hint the pass that opened the work left) counts only beside a rearm or open work
that waits for a renewal (``_hides``).

* The runtime wake queue holds no future due of the Selector: a wake is a run-now request. The
  periodic check (``global_selector_recovery.reconcile_wake``, each timer tick) offers one only
  once the ledger's due has come.
* A row of another model family, a batch another job consumed and a final row owe nothing.
* A due further out than its interval (a wall clock that stepped back) is written once as
  ``now`` plus that interval, compared and set, so the next read finds the same due.
* A pass that ends with an obligation still due holds that obligation (``settle_pass``): 60
  seconds, doubling to a day while its state stays the same; a changed state voids the hold.
* The state includes the evidence (``evidence``): the gold generation, the running version and the
  namespaces the renewal sweep watches. Work that only a renewal can move is held
  ``RENEWAL_HOLD_SECONDS`` and hides no other work.
"""
from __future__ import annotations

import json
import os

from . import global_selector_rules as rules

REVOKED = 'global_contributor_revoked'
HOLD_START_SECONDS = 60
HOLD_MAX_SECONDS = rules.REARM_SECONDS
RENEWAL_HOLD_SECONDS = 86400  # How often a renewal that never settles opens an empty pass.
SCAN = 'scan'
SCANNED = 'scanned'  # Its state is the renewals digest the last settled pass started from.
WAITING = 'waiting'  # Its state is the epoch the renewal wait began.
RENEWAL = 'renewal:'  # The state prefix of a hold that waits for a namespace's renewal.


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


def evidence(groot, schedule):
    """What releases a hold early: a new gold generation or a change in the unsettled renewals."""
    from memvane.kernel.memvane_version import plugin_version
    return [schedule.get('inputDigest'), rules.sha256_json([plugin_version(), watched(groot)])]


def watched(groot):
    from .global_selector_hint import sweep_state
    try:return sorted(sweep_state(groot).get('targets') or ())
    except (OSError, ValueError):return None


def _own_records(groot, scan):
    """The pass's evidence, with the targets it judged unsettled itself: recording them is no news to it."""
    from memvane.kernel.memvane_version import plugin_version
    before, now, version = scan.get('watched'), watched(groot), plugin_version()
    if before is None or now is None or any(row not in now for row in before):return scan['evidence']
    if scan['evidence'][1] != rules.sha256_json([version, before]):return scan['evidence']  # Changed under the pass.
    if any(row not in before and row[0] not in scan['pending_renewals'] for row in now):return scan['evidence']
    return [scan['evidence'][0], rules.sha256_json([version, now])]


def _renewing(groot):
    """The namespaces the sweep still watches: open work that includes one hides no scan."""
    from .global_selector_hint import sweep_state
    try:return {row[0] for row in sweep_state(groot).get('targets') or ()}
    except (OSError, ValueError):return set()


def _state(row, journal_tag, seen):
    """What a hold on a job is bound to: its status, counts, reason, cycle, open journal and evidence."""
    if row is None:return json.dumps([None, journal_tag, seen])
    _job, _family, _raw, status, attempts, failures, _retry, reason, _updated, cycle = row
    return json.dumps([status, attempts, failures, reason, cycle, journal_tag, seen])


def _holds(db, tables):
    if 'global_wake_holds' not in tables:return {}
    return {key: (state, until, backoff) for key, state, until, backoff
            in db.execute('SELECT obligation,state,until,backoff FROM global_wake_holds')}


def _held(db, holds, key, state, due, now, write=True):
    """``due``, or the later end of a hold still bound to this state (a stepped-back end is set once)."""
    hold = holds.get(key)
    if hold is None or hold[0] not in (state, RENEWAL + state):return due
    until, limit = hold[1], now + hold[2]
    if until > limit:  # The wall stepped back: the hold ends one backoff from now.
        # Rowcount unchecked: a lost CAS leaves another writer's end, and the next read clamps it again.
        if write:db.execute('UPDATE global_wake_holds SET until=? WHERE obligation=? AND until=?', (limit, key, until))
        until = limit
    return max(due, until)


def _job_row(db, job_id):
    return db.execute(_ROWS + ' WHERE j.job_id=?', (job_id,)).fetchone()


def _hides(holds, renewing, found, refs):
    """Open work hides what comes after it, unless a renewal holds it or the sweep watches a contributor."""
    _due, key, state = found
    return (holds.get(key, ('',))[0] != RENEWAL + state
            and not any(ref.get('namespaceRoot') in renewing for ref in refs or ()))


def _journal_owed(db, tables, now, journal, due_row, seen, write):
    row = _job_row(db, journal['cycle_id']) if 'global_jobs' in tables else None
    own = now  # An open journal is due now, unless its job holds a revocation: that hold's end.
    if row is not None and row[3] in rules.OPEN_JOB_STATUSES:
        own = _open_row_due(db, row, now, write)
        row = _job_row(db, row[0])
    return due_row(_job_key(journal['cycle_id']), _state(row, [journal['phase'], journal.get('apply_id')], seen), own)


def _job_rows(db, tables, family, journal):
    """The open rows besides the journal's own, and the trainer-failure blocks that rearm."""
    opened, blocks = [], []
    if 'global_jobs' not in tables:return opened, blocks
    consumed = _consumed(db, tables)
    for row in db.execute(_ROWS + _RESUME_ORDER).fetchall():
        job_id, row_family, raw, status, attempts, failures, retry_at = row[:7]
        if status in rules.OPEN_JOB_STATUSES:
            if _owing(row_family, raw, consumed, family, unreadable=True) and job_id != (journal or {}).get('cycle_id'):
                opened.append(row)
        elif rearmable(status, failures, retry_at, attempts) and _owing(row_family, raw, consumed, family):
            blocks.append(row)
    return opened, blocks


def _owed_db(groot, db, now, family, journal, scan_due, seen, write=True):
    """Each owed obligation as ``(due, key, state)``; the earliest is the ledger's due.

    ``write`` stores the stepped-back clamps; without it the same dues are only read.
    """
    from .global_selector_recovery import ordered_open_jobs
    tables = _tables(db)
    holds, renewing, owed = _holds(db, tables), _renewing(groot), []

    def due_row(key, state, own):
        return _held(db, holds, key, state, own, now, write), key, state

    def job_entry(row, own):
        return due_row(_job_key(row[0]), _state(_job_row(db, row[0]), None, seen), own)

    if journal is not None:
        owed.append(_journal_owed(db, tables, now, journal, due_row, seen, write))
        if _hides(holds, renewing, owed[-1], journal.get('source_refs')):return owed
    opened, blocks = _job_rows(db, tables, family, journal)
    for row in ordered_open_jobs(groot, opened, status_index=3):
        owed.append(job_entry(row, _open_row_due(db, row, now, write)))
        if _hides(holds, renewing, owed[-1], job_refs(row[2])):return owed
    owed += [job_entry(row, _rearm_row_due(db, row, now, write)) for row in blocks]
    if rules.finite_timestamp(scan_due):
        owed.append(due_row(SCAN, json.dumps(seen), min(scan_due, now + rules.CHECK_INTERVAL_SECONDS)))
    return owed


def _open_journal(groot):
    from . import global_selector_apply as apply_mod
    journal = apply_mod.read_journal(groot)
    return journal if journal and journal['phase'] not in ('rejected', 'activated') else None


def owed(groot, now, *, family, scan_due=None, timeout=1, write=True):
    """The obligation the Selector is due for first, ``(due, key, state)``, or None when nothing is owed."""
    from . import global_selector as owner
    journal, seen = _open_journal(groot), evidence(groot, owner._read_schedule(groot) or {})
    if not os.path.lexists(groot / rules.DATABASE_NAME):
        if journal is not None:return now, _job_key(journal['cycle_id']), _state(None, [journal['phase'], journal.get('apply_id')], seen)
        if not rules.finite_timestamp(scan_due):return None
        return min(scan_due, now + rules.CHECK_INTERVAL_SECONDS), SCAN, json.dumps(seen)
    with owner._db(groot, timeout=timeout, read_only=not write) as db:
        return min(_owed_db(groot, db, now, family, journal, scan_due, seen, write), default=None)


def next_due(groot, now, *, family, scan_due=None, timeout=1, write=True):
    """The earliest owed due of the Selector, or None when nothing is owed."""
    found = owed(groot, now, family=family, scan_due=scan_due, timeout=timeout, write=write)
    return None if found is None else found[0]


def progress(groot):
    """What only a pass that moved work changes: closed jobs, attempts, consumed cases, the journal's phase."""
    from . import global_selector as owner
    from . import global_selector_apply as apply_mod
    journal = apply_mod.read_journal(groot) or {}
    seen = [journal.get('cycle_id'), journal.get('phase')]
    if not os.path.lexists(groot / rules.DATABASE_NAME):return seen
    with owner._db(groot, read_only=True) as db:
        tables = _tables(db)
        if 'global_jobs' in tables:
            opened = ','.join('?' * len(rules.OPEN_JOB_STATUSES))
            seen += db.execute(f'SELECT count(*),sum(attempts),sum(status IN ({opened})) FROM global_jobs',
                               rules.OPEN_JOB_STATUSES).fetchone()
        seen.append(len(_consumed(db, tables)))
    return seen


def settle_pass(groot, now, *, family, floor=0, registration=False, scan=None):
    """The one end of a pass that returns or defers: work left due now is held, unless the pass or a handoff moved on.

    So a tick never opens a pass that repeats the last one. The hold starts at 60 seconds (or ``floor``,
    a retry's own delay) and doubles while the obligation keeps its state, up to a day; work that waits
    for a renewal is held ``RENEWAL_HOLD_SECONDS``. New evidence releases either. ``scan`` is the pass's
    view: its evidence and schedule sequence, whether it read the inventory, whether it moved work, the
    renewals it met. ``registration`` is a dropped offer, which paces only a scan. Returns the next due,
    or None.
    """
    from . import global_selector as owner
    schedule = owner._read_schedule(groot, strict=True) or {}
    if (scan is None and not os.path.lexists(groot / rules.DATABASE_NAME) and _open_journal(groot) is None
            and not rules.finite_timestamp(schedule.get('nextCheckAtEpoch'))):
        return None
    while True:
        journal = _open_journal(groot)
        with owner._db(groot) as db:
            db.execute('BEGIN IMMEDIATE')  # A handoff's release comes before this read or after the hold.
            schedule = owner._read_schedule(groot, strict=True) or {}
            if scan is not None:
                scan = {**scan, 'evidence': _own_records(groot, scan)}
                db.execute('INSERT OR REPLACE INTO global_wake_holds VALUES (?,?,0,0)', (SCANNED, scan['evidence'][1]))
            view = (now, family, journal, schedule.get('nextCheckAtEpoch'), evidence(groot, schedule))
            settled, due = _hold_due(groot, db, view, schedule, floor=floor, registration=registration, scan=scan)
        if settled:return due
        # A due obligation needs the timer's check: the hint says so first.
        owner._publish_pending(groot, scan if scan else {'seq': None})


def _hold_due(groot, db, view, schedule, *, floor, registration, scan):
    """Hold each obligation due now, in due order: ``(settled, next due)``; unsettled asks for the hint."""
    now, _family, journal, _scan_due, seen = view
    while True:
        found = min(_owed(groot, db, view, scan, held=not _next_differs(scan, schedule, seen)), default=None)
        if found is None:return True, None
        if found[0] > now or _next_differs(scan, schedule, seen):return True, found[0]
        is_scan = found[1] == SCAN
        if _waits(db, journal, found[1], scan):
            _hold(db, journal, found, now, RENEWAL_HOLD_SECONDS, RENEWAL)
        elif (registration and not is_scan) or (is_scan and _moved(scan)):
            return True, found[0]
        elif schedule.get('reconcilePending') is False:
            return False, None
        else:
            _hold(db, journal, found, now, max(floor, scan['floor'] if scan and is_scan else 0))


def _owed(groot, db, view, scan, *, held):
    """What the ledger owes, once each job a renewal alone stops (``held``) waits the day with the scan.

    Its own due opens a pass that skips it: the hold lies over ``retry_at`` and ends with the renewal or new gold.
    """
    now, _family, journal, _scan_due, _seen = view
    while True:
        rows = _owed_db(groot, db, *view)
        stopped = next((row for row in rows if held and row[0] < now + RENEWAL_HOLD_SECONDS
                        and _stopped(db, row[1], scan)), None)
        if stopped is None:return rows
        _hold(db, journal, stopped, now, RENEWAL_HOLD_SECONDS, RENEWAL)


def _stopped(db, key, scan):
    """Whether a contributor of the job itself is unsettled: no pass classifies, trains or closes it until then."""
    row = _job_row(db, key[4:]) if scan and key != SCAN else None
    return row is not None and any(ref.get('namespaceRoot') in scan['pending_renewals'] for ref in job_refs(row[2]) or ())


def _next_differs(scan, schedule, seen):
    """Whether another writer came after this pass read its evidence."""
    return scan is not None and (scan['evidence'] != seen or scan['seq'] != schedule.get('scheduleSeq', 0))


def _moved(scan):
    """Whether this pass moved other work and leaves a scan it could read."""
    return scan is not None and scan['progressed'] and not scan['unread']


def _waits(db, journal, key, scan):
    """Whether only a renewal lets this work go on. A trained job also waits for the single apply slot."""
    blocked = scan['pending_renewals'] if scan else ()
    if not blocked:return False
    if key == SCAN:return not scan['unread']
    row = _job_row(db, key[4:])
    refs = list(job_refs(row[2]) or ()) if row is not None else []
    if journal is not None and (row is None or row[3] == 'trained' or key == _job_key(journal['cycle_id'])):
        refs += journal.get('source_refs') or ()
    return any(ref.get('namespaceRoot') in blocked for ref in refs)


def release_scan(groot, kind=''):
    """A scan read to its end holds nothing; ``kind`` releases only that hold."""
    from . import global_selector as owner
    if os.path.lexists(groot / rules.DATABASE_NAME):
        with owner._db(groot) as db:db.execute('DELETE FROM global_wake_holds WHERE obligation=? AND substr(state,1,?)=?', (SCAN, len(kind), kind))


def scan_outdated(groot):
    """Whether no pass has settled on the current renewals yet; the sweep asks for one while so."""
    from . import global_selector as owner
    if not os.path.lexists(groot / rules.DATABASE_NAME):return True
    with owner._db(groot, read_only=True) as db:
        row = _holds(db, _tables(db)).get(SCANNED)
    return row is None or row[0] != evidence(groot, {})[1]


def note_waiting(groot, now, waiting):
    """When the scan began to wait for renewals: one row the holds never touch, kept until none is left."""
    from . import global_selector as owner
    if not os.path.lexists(groot / rules.DATABASE_NAME):return
    with owner._db(groot) as db:
        if waiting:db.execute('INSERT OR IGNORE INTO global_wake_holds VALUES (?,?,0,0)', (WAITING, str(int(now))))
        else:db.execute('DELETE FROM global_wake_holds WHERE obligation=?', (WAITING,))


def waiting_since(groot):
    from . import global_selector as owner
    if not os.path.lexists(groot / rules.DATABASE_NAME):return None
    with owner._db(groot, read_only=True) as db:
        row = _holds(db, _tables(db)).get(WAITING)
    return None if row is None else int(row[0])


def _hold(db, journal, found, now, floor, kind=''):
    _due, key, state = found
    state = kind + state
    prior = _holds(db, _tables(db)).get(key)
    backoff = prior[2] * 2 if prior is not None and prior[0] == state else HOLD_START_SECONDS
    backoff = floor if kind == RENEWAL else min(HOLD_MAX_SECONDS, max(backoff, floor))
    placeholders = ','.join('?' * len(rules.OPEN_JOB_STATUSES))
    # A hold of a job that no longer owes anything is spent. An open journal owes whatever its row says.
    kept = (SCAN, WAITING, SCANNED, _job_key(journal['cycle_id']) if journal else SCAN)
    db.execute(f"DELETE FROM global_wake_holds WHERE obligation NOT IN (?,?,?,?) AND substr(obligation,5) NOT IN "
               f"(SELECT job_id FROM global_jobs WHERE status IN ({placeholders},'blocked'))",
               (*kept, *rules.OPEN_JOB_STATUSES))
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
