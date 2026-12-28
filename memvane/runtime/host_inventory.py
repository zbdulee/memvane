"""A disposable listing cache serialized by the wake queue, never by a running CLI."""
from contextlib import contextmanager
import hashlib
import json
import math
import os
import pwd
import sqlite3
import time

from memvane.kernel.atomic_rename import atomic_json
from memvane.kernel import memvane_execution_guard
from memvane.runtime.private_json import read_private_json

_FAILURES = ('host_listing_timeout', 'host_listing_failed')


def shared():
    if os.environ.get('MEMVANE_TEST_RUNTIME_ROOT'):
        return True
    return (os.environ.get('QMD_SETUP_GUARD_FIXTURE') != '1'
            and memvane_execution_guard.installed_plugin_root(account=pwd.getpwuid(os.getuid()).pw_dir))


def key_for(stamp):
    return hashlib.sha256(json.dumps(stamp).encode()).hexdigest()


def _number(value):
    return type(value) in (int, float) and abs(value) < 2**53 and math.isfinite(value)


def _valid(row):
    if not isinstance(row, dict) or not all(_number(row.get(k)) for k in ('at', 'until', 'ms', 'failures')):
        return False
    if not all(type(row.get(k)) is bool for k in ('certain', 'reported')):
        return False
    if not all(type(row[k]) is int and row[k] >= 0 for k in ('ms', 'failures')):
        return False
    if 'root' not in row or not 0 < row['until'] - row['at'] <= 3600:
        return False
    if row.get('failure') in (*_FAILURES, 'listing'):
        return row['failures'] > 0 and row.get('root') is None and not row['certain']
    return (row.get('failure', '') is None and row['failures'] == 0
            and (row['root'] is None or isinstance(row['root'], str) and bool(row['root'])))


def _read(path):
    try:
        rows = read_private_json(path)
        if isinstance(rows, dict) and len(rows) <= 8:
            return {key: row for key, row in rows.items() if len(key) == 64 and _valid(row)}
    except (OSError, ValueError, RecursionError):
        pass  # Disposable evidence. Rebuild only the current key.
    return {}


@contextmanager
def _locked():
    from memvane.runtime.runtime_work import WakeQueue
    queue = WakeQueue()
    path = queue.root / 'runtime-host-inventory.json'
    with queue.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        yield path, _read(path)


def _reserve(key, valid_root):
    with _locked() as (path, rows):
        now = time.time()
        old = rows.pop(key, {})
        if 0 < old.get('until', now) - now <= 3900 and valid_root(old['root']):
            return old, False
        if len(rows) >= 8:
            del rows[min(rows, key=lambda k: rows[k]['at'])]
        row = dict(at=now, until=now+300, failure='listing', failures=old.get('failures', 0)+1,
                   ms=0, reported=False, root=None, certain=False)
        rows[key] = row
        atomic_json(path, rows)
        return row, True


def _contended(error):
    code = getattr(error, 'sqlite_errorcode', None)
    if code is not None:
        return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    # Python 3.9 exposes only the message. Table/schema locks can name the object.
    return str(error).partition(':')[0] in (
        'database is locked', 'database is busy', 'database table is locked', 'database schema is locked')


def lookup(key, valid_root, listing):
    """Return the answer, if any, and whether to keep backoff in this process."""
    try:
        start, owner = _reserve(key, valid_root)
    except sqlite3.OperationalError as exc:
        return None, not _contended(exc)
    except (OSError, ValueError, sqlite3.Error):
        return None, True  # No shared storage. Keep the process-local backoff.
    if not owner:
        return start, False
    result = listing(start['failures'])
    try:
        with _locked() as (path, rows):
            if rows.get(key) == start:  # Never overwrite a newer reservation after expiry.
                rows[key] = result
                atomic_json(path, rows)
    except (OSError, ValueError, sqlite3.Error):
        return result, True  # Do not list twice. Other processes wait for the reservation to expire.
    return result, False


def take_failure():
    if not shared():
        return None
    try:
        with _locked() as (path, rows):
            for row in rows.values():
                if row['failure'] in _FAILURES and not row['reported']:
                    row['reported'] = True
                    atomic_json(path, rows)
                    return dict(reason=row['failure'], ms=row['ms'], failures=row['failures'])
    except (OSError, ValueError, sqlite3.Error):
        pass  # No event without a durable claim.
    return None
