"""Set a wake's due to the owner's durable due, guarded by the revision read before that due.

An owner whose ledger is the single source of its next due (the account-global Selector)
reads the wake row first (``snapshot``), then its ledger, then writes the due it computed
(``align``). Any offer between the two reads bumps the row's revision; such a newer offer
keeps its own due and is only pulled earlier. A row a new input marked (``NEW_INPUT_REASON``)
keeps its due until a pass that read that input aligns it. A running row is aligned only by
the pass that claimed it (``own``), and only while its revision is the claimed one. A row a
handler's retry settled (its reason is that retry's) keeps the retry's due outside its own
pass: only a due past every offer's horizon (a wall clock that stepped back) is pulled in.

Overflow rows carry no revision or mark, so outside a pass's own alignment they are only
pulled earlier; a pass aligns one exactly while its ``at`` is the one it read.
"""
from __future__ import annotations

import math
import time

NEW_INPUT_REASON = 'new_input'


def snapshot(db, key):
    row = db.execute('SELECT revision,status,due,reason FROM wakes WHERE id=?', (key,)).fetchone()
    over = db.execute('SELECT at FROM wake_overflow WHERE id=?', (key,)).fetchone()
    return {'revision': None if row is None else row['revision'],
            'overflow': None if over is None else over['at']}


def _exact(row, seen, own, delayed):
    if seen is None or row['revision'] != seen.get('revision'):return False
    if row['status'] == 'running':return own
    return own or row['reason'] in (None, delayed)


def align_primary(db, row, due, *, seen, own, next_revision, delayed, low=None, horizon=None):
    """'aligned' (due set exactly) or 'existing' (a newer offer or a running row of another owner).

    ``low`` is the owner's own due before the floor (``due`` is never before now plus the floor):
    a pending row already between the two is left as it is, so a past due's floor never moves it on.
    """
    if _exact(row, seen, own, delayed):
        low = due if low is None else min(low, due)
        if row['status'] == 'pending' and low <= row['due'] <= due:return 'aligned'  # Already the owner's due.
        # A new revision keeps a running row past the claimed revision's ACK; the ACK keeps a later due.
        db.execute('UPDATE wakes SET revision=?,due=?,reason=? WHERE id=?',
                   (next_revision(db), due, delayed if row['status'] == 'running' else None, row['id']))
        return 'aligned'
    retried = not own and row['reason'] not in (None, delayed, NEW_INPUT_REASON)
    if row['status'] == 'pending' and not (retried and (horizon is None or row['due'] <= horizon)):
        db.execute("UPDATE wakes SET due=MIN(due,?) WHERE id=? AND status='pending'", (due, row['id']))
    return 'existing'


def align_overflow(db, key, at, due, *, seen, own):
    exact = own and seen is not None and seen.get('overflow') == at
    db.execute('UPDATE wake_overflow SET at=? WHERE id=?', (due if exact else min(at, due), key))
    return 'retained'


def queue_snapshot(queue, kind, target, *, timeout=.2):
    from . import runtime_work as work
    work.wake_policy.validate_wake(kind, target)
    with queue.connect(timeout=timeout) as db:
        return snapshot(db, work.wake_policy.wake_key(kind, target))


def queue_align(queue, kind, target, due, *, seen, own=False, now=None, timeout=.2, low=None):
    """``WakeQueue.align``: 'aligned', 'existing' (a newer offer, input, retry or another owner's
    running row kept its due), 'queued', 'retained' (overflow) or 'dropped'. ``own`` is the pass
    that claimed the running row (or runs without a wake). ``low`` is the owner's due before its
    floor: a pending row between it and ``due`` keeps its due.
    """
    from . import runtime_work as work
    work.wake_policy.validate_wake(kind, target)
    key = work.wake_policy.wake_key(kind, target)
    now = (time.time() if queue.wall is None else queue.wall()) if now is None else now
    if type(due) not in (int, float) or not math.isfinite(due) or due > now + work.MAX_OFFER_DELAY:
        raise ValueError('invalid_wake_delay')
    due = max(due, now)
    with queue.connect(timeout=timeout) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM wakes WHERE id=?', (key,)).fetchone()
        if row is not None:
            return align_primary(db, row, due, seen=seen, own=own, next_revision=work._next_revision,
                                 delayed=work.DELAYED_REASON, low=low, horizon=now + work.MAX_OFFER_DELAY)
        over = db.execute('SELECT at FROM wake_overflow WHERE id=?', (key,)).fetchone()
        if over is not None:
            return align_overflow(db, key, over['at'], due, seen=seen, own=own)
        return place(queue, db, key, kind, target, now, exists=False, delay=due - now)


def place(queue, db, key, kind, target, now, *, exists, pull_due=False, delay=0, earliest=False):
    """Upsert the primary row while capacity allows; otherwise retain or drop it in overflow."""
    from . import runtime_work as work
    if exists or db.execute('SELECT COUNT(*) FROM wakes').fetchone()[0] < work.wake_policy.capacity_limit(kind, work.MAX_WAKES):
        work._upsert(db, key, kind, target, now, pull_due=pull_due, delay=delay, earliest=earliest)
        return 'queued'
    retained = (db.execute('SELECT 1 FROM wake_overflow WHERE id=?', (key,)).fetchone() is not None
                or db.execute('SELECT COUNT(*) FROM wake_overflow').fetchone()[0] < work.wake_policy.MAX_OVERFLOW)
    if retained:
        at = now + delay if kind == 'global-selector' else now
        # An earlier obligation wins over a retained later one; no overflow row is running.
        db.execute('INSERT INTO wake_overflow VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET at=MIN(at,excluded.at)',
                   (key, kind, target, at))
    work._atomic_json(queue.root / 'runtime-wake-overflow.json', {'status': 'deferred_queue_capacity',
        'kind': kind, 'key': key, 'at': now, 'limit': work.MAX_WAKES, 'retained': retained})
    return 'retained' if retained else 'dropped'
