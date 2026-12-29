"""Who holds a kernel lock, and one event when contenders keep finding it held.

The flock alone decides who owns a lock. The holder writes a fixed-size record
into the lock file it already has open and overwrites it with a release marker
before closing. A missing, torn, foreign or stale record only makes the holder
``unknown``; nothing here takes, waits for or refuses a lock, and nothing raises.

Contenders are short separate processes, so the first busy observation lives
beside the lock (``<lock>.busy.json``) in ``uptime`` seconds, which every process of
one boot shares. ``<lock>.busy.reported`` is created exclusively, so
one hold yields one ``lock.stall`` event in the account runtime log.
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time

from memvane.kernel.atomic_rename import atomic_json
from memvane.runtime.private_json import read_private_json

RECORD_BYTES = 256
# How long contenders keep finding one hold before it is reported.
STALL_SECONDS = 600
# Holds younger than this leave no trace; an older one is looked at this often.
REFRESH_SECONDS = 60
_KIND = re.compile(r'[a-z][a-z-]{0,31}\Z')
_VERSION = re.compile(r'[0-9A-Za-z.+-]{1,40}\Z')
_HELD = {}
# ``time.monotonic`` of macOS Python 3.9 counts from the start of its own process.
_CLOCK = getattr(time, 'CLOCK_UPTIME_RAW', time.CLOCK_MONOTONIC)


def uptime():
    """Awake seconds since boot, the same in every process and Python version."""
    return time.clock_gettime(_CLOCK)


@lru_cache(maxsize=1)
def _version():
    from memvane.kernel.memvane_version import plugin_version
    try:
        return plugin_version()
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write(fd, row):
    try:
        data = json.dumps(row, separators=(',', ':')).encode()
        if len(data) <= RECORD_BYTES:
            os.pwrite(fd, data.ljust(RECORD_BYTES), 0)
    except OSError:
        pass  # A hint: contenders then report an unknown holder.


def take(fd, kind):
    """Record this process as the holder of the lock ``fd`` just acquired."""
    row = {'v': 1, 'pid': os.getpid(), 'kind': kind, 'at': round(time.time(), 3),
           'up': uptime(), 'version': _version()}
    _HELD[fd] = row
    _write(fd, row)


def label(fd, kind):
    """Name the work a holder moved on to; the hold itself keeps its start."""
    row = _HELD.get(fd)
    if row is not None:
        row['kind'] = kind
        _write(fd, row)


def close(fd):
    """Close a lock descriptor, first marking the lock released if ``take`` ran on it."""
    row = _HELD.pop(fd, None)
    if row is not None and row['pid'] == os.getpid():
        _write(fd, {'v': 1, 'free': True, 'up': uptime()})
    os.close(fd)


def _seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value < 10**11


def _read(fd):
    """The holder record or release marker in the lock file, or None."""
    try:
        row = json.loads(os.pread(fd, RECORD_BYTES, 0))
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict) or row.get('v') != 1 or not _seconds(row.get('up')):
        return None
    if row.get('free') is True:
        return {'up': row['up']}
    version = row.get('version')
    if (type(row.get('pid')) is not int or not 1 < row['pid'] < 2**31 or not _seconds(row.get('at'))
            or not isinstance(row.get('kind'), str) or not _KIND.match(row['kind'])
            or not (version is None or isinstance(version, str) and _VERSION.match(version))):
        return None
    return {key: row.get(key) for key in ('pid', 'kind', 'at', 'up', 'version')}


def _exists(row):
    if row is None or 'pid' not in row:
        return False
    try:
        os.kill(row['pid'], 0)
    except OSError:  # Gone, or another user's process that reused the number.
        return False
    return True


def process_age(pid):
    """Seconds since this user's process ``pid`` started, -1 when gone, None when unproved."""
    try:
        shown = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'uid=,stat=,etime='],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1, check=False)
        fields = shown.stdout.split()
        if not fields:
            return -1 if shown.returncode == 1 and not shown.stderr else None
        if int(fields[0]) != os.getuid() or fields[1].startswith('Z'):
            return -1
        days, _, clock = fields[2].rpartition('-')
        age = 0
        for part in clock.split(':'):
            age = age * 60 + int(part)
        return age + int(days or 0) * 86400
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _proved_alive(row, now, probe):
    """True or False for the recorded process itself, None when it cannot be told."""
    if not _exists(row):
        return False
    age = probe(row['pid'])
    # A process younger than the hold reused the number of a dead holder.
    return None if age is None else age + 2 >= now - row['up']


def _fields(row, now, first, probe):
    busy = round(now - first)
    fields = {'holder': 'unknown', 'heldSeconds': busy, 'busySeconds': busy}
    if row is None or 'pid' not in row:
        return fields
    alive = _proved_alive(row, now, probe)
    since = datetime.fromtimestamp(row['at'], timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    if alive:
        fields.update(holder='recorded', heldSeconds=round(now - row['up']))
    # A dead process is only the last one recorded, never the current holder.
    prefix = 'holder' if alive else 'last'
    return {**fields, 'alive': alive, prefix + 'Pid': row['pid'], prefix + 'Kind': row['kind'],
            prefix + 'Since': since, prefix + 'Version': row['version']}


def _emit(root, fields):
    from memvane.diagnostics.api import emit
    return emit('lock.stall', outcome='held', reason='lock_held_long', state_root=root,
                install=None, host='worker', session=None, **fields)


def _streak(path):
    try:
        row = read_private_json(path)
    except (OSError, ValueError):
        return None
    if (not isinstance(row, dict) or not isinstance(row.get('key'), str)
            or not _seconds(row.get('first')) or not _seconds(row.get('last'))):
        return None
    return row


def _report(root, lock, fields):
    marker = root / (lock + '.busy.reported')
    try:
        os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    except FileExistsError:
        return
    # Checked: the event is the only effect, so an unwritten one is tried again.
    if not _emit(root, {'lock': lock, **fields}):
        marker.unlink()


def _observe(root, lock, fd, clock, probe):
    now, row = clock(), _read(fd)
    if row is not None and row['up'] > now:
        row = None  # Written before the last reboot.
    if row is not None and now - row['up'] < REFRESH_SECONDS:
        return  # The lock changed hands or was free that recently.
    key = '' if row is None else '%s:%r' % (row.get('pid', 'free'), row['up'])
    path = root / (lock + '.busy.json')
    seen = _streak(path)
    # Only a live recorded holder proves one hold across a long unobserved gap.
    if (seen is None or seen['key'] != key or not seen['first'] <= seen['last'] <= now
            or now - seen['last'] > STALL_SECONDS and not _exists(row)):
        (root / (lock + '.busy.reported')).unlink(missing_ok=True)
        atomic_json(path, {'key': key, 'first': now, 'last': now})
        return
    if now - seen['last'] < REFRESH_SECONDS:
        return
    atomic_json(path, {**seen, 'last': now})
    if now - seen['first'] >= STALL_SECONDS and not os.path.lexists(root / (lock + '.busy.reported')):
        _report(root, lock, _fields(row, now, seen['first'], probe))


def observe(root, lock, fd, *, clock=uptime, probe=process_age):
    """Note that a contender found ``lock`` (open as ``fd``) held; report a long hold once."""
    try:
        _observe(Path(root), lock, fd, clock, probe)
    except Exception:  # noqa: BLE001 - diagnostics never alter a lock decision
        pass
