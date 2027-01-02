"""What the holder of a kernel lock wrote about itself, and one report of an old record.

The flock alone decides who owns a lock. A holder writes a fixed-size record into
the lock file it already has open and overwrites it with a release marker before
closing. A refused contender reads it back: a record at least ``STALL_SECONDS`` old
becomes one ``lock.stall`` event in the account runtime log. The event repeats what
was recorded; it does not prove who holds the lock now. Nothing here raises, waits
or changes a lock decision.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
import time

from memvane.diagnostics.types import STALL_KINDS, STALL_SECONDS

RECORD_BYTES = 256
# A second region, written by contenders: the key of the last reported record.
MARK_BYTES = 64
_HELD = {}
# ``time.monotonic`` of macOS Python 3.9 counts from the start of its own process.
_CLOCK = getattr(time, 'CLOCK_UPTIME_RAW', time.CLOCK_MONOTONIC)


def uptime():
    """Awake seconds since boot, the same in every process and Python version."""
    return time.clock_gettime(_CLOCK)


def _write(fd, row):
    os.pwrite(fd, json.dumps(row, separators=(',', ':')).encode().ljust(RECORD_BYTES), 0)


def take(fd, kind, *, busy=None):
    """Record this process as the holder of the lock ``fd`` just acquired."""
    try:
        row = {'pid': os.getpid(), 'kind': kind, 'at': int(time.time()), 'up': uptime()}
        if busy is not None:
            row['busy'] = busy
        _HELD[fd] = row
        _write(fd, row)
    except Exception:  # noqa: BLE001 - a hint never fails the lock's owner
        pass


def label(fd, kind):
    """Name the work a holder moved on to; the record keeps its start."""
    try:
        row = _HELD.get(fd)
        if row is not None:
            row['kind'] = kind
            _write(fd, row)
    except Exception:  # noqa: BLE001 - a hint never fails the lock's owner
        pass


def busy_span(fd):
    """``[start, end]`` wall seconds the last holder spent running work, or None.

    Read before ``take``. The worker keeps it across holds (``note_busy``), so
    the next dispatcher can tell a wait behind another wake from idle time.
    """
    try:
        start, end = json.loads(os.pread(fd, RECORD_BYTES, 0))['busy']
        return [start, end] if all(type(x) in (int, float) and math.isfinite(x) for x in (start, end)) else None
    except Exception:  # noqa: BLE001 - a hint never fails the lock's owner
        return None


def note_busy(fd, span):
    """Keep ``span`` for the next holder; written with the next label or the release."""
    if (row := _HELD.get(fd)) is not None:
        row['busy'] = span


def close(fd):
    """Close a lock descriptor, first marking the lock released if ``take`` ran on it."""
    try:
        if (row := _HELD.pop(fd, None)) is not None:
            _write(fd, {'free': True, **({'busy': row['busy']} if 'busy' in row else {})})
    except Exception:  # noqa: BLE001 - a hint never fails the lock's owner
        pass
    finally:
        os.close(fd)


def _record(raw, lock):
    """The holder record in the bytes of a lock file, or None."""
    try:
        row = json.loads(raw[:RECORD_BYTES])
        valid = (type(row['pid']) is int and 1 < row['pid'] < 2**31 and row['kind'] in STALL_KINDS[lock]
                 and type(row['at']) is int and 0 <= row['at'] < 10**11
                 and type(row['up']) is float and math.isfinite(row['up']))
    except (ValueError, TypeError, KeyError):
        return None
    return row if valid else None


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _observe(root, lock, fd, clock):
    size = RECORD_BYTES + MARK_BYTES
    raw = os.pread(fd, size, 0)
    row = _record(raw, lock)
    # A record from before a reboot can lie in the future of this boot's clock.
    if row is None or not STALL_SECONDS <= (held := clock() - row['up']):
        return
    key = ('%d:%r' % (row['pid'], row['up'])).encode().ljust(MARK_BYTES)
    if raw[RECORD_BYTES:] == key:
        return
    from memvane.diagnostics.api import emit
    fields = {'lock': lock, 'recordedPid': row['pid'], 'recordedKind': row['kind'],
              'recordedSince': datetime.fromtimestamp(row['at'], timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
              'recordedUptime': row['up'], 'heldSeconds': int(held), 'pidAlive': _alive(row['pid'])}
    if os.pread(fd, size, 0) != raw:
        return  # The holder changed, or another contender reported this record.
    if emit('lock.stall', outcome='held', reason='lock_held_long', state_root=root,
            install=None, host='worker', session=None, **fields):
        # Not a claim: a crash before it or a concurrent contender repeats the event.
        os.pwrite(fd, key, RECORD_BYTES)


def observe(root, lock, fd, *, clock=uptime):
    """A contender found ``lock`` (open as ``fd``) held: report its record once it is old."""
    try:
        _observe(root, lock, fd, clock)
    except Exception:  # noqa: BLE001 - diagnostics never alter a lock decision
        pass
