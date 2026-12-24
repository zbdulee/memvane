"""Read-only wake row status (``install.runtime_wake_cancel``).

``status`` reads one wake row, its overflow flag and the audit rows a queue
may hold in ``wake_cancellations``. For a first index it also answers the
row's place in the queue.
"""
from __future__ import annotations

import sqlite3
import time

from memvane.kernel.errors import _query_only_uri
from memvane.runtime import runtime_wake_policy as wake_policy


def _row(db, key):
    found = db.execute('SELECT * FROM wakes WHERE id=?', (key,)).fetchone()
    return dict(found) if found is not None else None


def _place(db, queue, key, initial_build):
    """``{first, due, running, waiting}`` of the row ``key``, ordered as ``drain`` orders it."""
    from memvane.runtime.runtime_work import _initial_builds, _own_view
    now = time.time()
    rows = _own_view(queue.root, [dict(row) for row in db.execute('SELECT * FROM wakes')], now)
    first = wake_policy.first_rows(rows, _initial_builds(rows, initial_build))
    return {'first': key in first, 'due': next((max(0, row['due'] - now) for row in rows if row['id'] == key), 0),
            **wake_policy.rows_ahead(rows, key, first, now)}


def status(kind, target, *, queue=None, initial_build=None):
    """Read-only: the current wake row for ``(kind, target)`` and its cancel audit.

    With ``initial_build`` (``drain``'s predicate) the answer has ``place``:
    seconds until the row is due and what runs before it.
    """
    from memvane.runtime.runtime_work import WakeQueue
    queue = queue or WakeQueue()
    key = wake_policy.wake_key(kind, target)
    if not queue.path.exists():
        return {'wake': None, 'cancellations': []}
    db = sqlite3.connect(_query_only_uri(queue.path), uri=True, timeout=.2)
    try:
        db.execute('PRAGMA query_only=ON')
        db.row_factory = sqlite3.Row
        audits = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='wake_cancellations'").fetchone():
            audits = [dict(r) for r in db.execute(
                'SELECT * FROM wake_cancellations WHERE wake_id=? ORDER BY seq', (key,))]
        overflow = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='wake_overflow'").fetchone()
                        and db.execute('SELECT 1 FROM wake_overflow WHERE id=?', (key,)).fetchone())
        found = {'wake': _row(db, key), 'overflow': overflow, 'cancellations': audits}
        if initial_build is not None:
            found['place'] = _place(db, queue, key, initial_build)
        return found
    finally:
        db.close()
