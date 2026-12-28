"""Wire, file and admission helpers for the Selector inference service."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import select
import socket
import struct
import sys
import time

from .local_cycle import _safe_file
from memvane.kernel.atomic_rename import private_lock as _private_lock, private_state as _private_state

MAX_WIRE_BYTES = 1024 * 1024
HANDSHAKE_SECONDS = .5


def _hash(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _read(conn, *, deadline=None):
    result = bytearray()
    while len(result) <= MAX_WIRE_BYTES:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('resident_handshake_timeout')
            conn.settimeout(remaining)
        try:
            block = conn.recv(min(65536, MAX_WIRE_BYTES + 1 - len(result)))
        except socket.timeout as exc:
            if deadline is not None:
                raise ValueError('resident_handshake_timeout') from exc
            raise
        if not block:
            break
        result.extend(block)
        if b'\n' in block:
            break
    if len(result) > MAX_WIRE_BYTES or not result.endswith(b'\n'):
        raise ValueError('resident_wire_invalid')
    return json.loads(result)


def _write(conn, value):
    encoded = (json.dumps(value, sort_keys=True, separators=(',', ':'),
                          ensure_ascii=False) + '\n').encode()
    if len(encoded) > MAX_WIRE_BYTES:
        raise ValueError('resident_wire_oversize')
    conn.sendall(encoded)


def _same_owner(conn):
    """The private socket is not a substitute for checking the peer UID."""
    if sys.platform == 'darwin':
        import ctypes
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.getpeereid(conn.fileno(), ctypes.byref(uid),
                           ctypes.byref(gid)) != 0:
            return False
        return uid.value == os.getuid()
    if hasattr(socket, 'SO_PEERCRED'):
        data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                               struct.calcsize('3i'))
        return struct.unpack('3i', data)[1] == os.getuid()
    return False


def _cancelled(conn, deadline):
    if time.monotonic() >= deadline:
        return True
    try:
        # MSG_DONTWAIT does not reliably override a socket timeout on macOS.
        # Only peek after a zero-wait readiness check, so an open idle client
        # cannot be mistaken for a disconnected one.
        if not select.select([conn], [], [], 0)[0]:
            return False
        # A closed caller must not consume model time while other turns wait.
        return not conn.recv(1, socket.MSG_PEEK)
    except OSError:
        return True


def _request_window(envelope, *, now_epoch, now_monotonic):
    if not isinstance(envelope, dict):
        raise ValueError('resident_wire_invalid')
    # macOS Python 3.9 and 3.12 can have different monotonic origins. Send a
    # bounded wall-clock interval, then enforce it using this worker's clock.
    queued = envelope.get('queued_at_epoch')
    deadline = envelope.get('deadline_epoch')
    if (type(queued) not in (int, float) or type(deadline) not in (int, float)
            or not math.isfinite(queued) or not math.isfinite(deadline)
            or queued <= 0 or queued > now_epoch + .05 or deadline <= queued
            or deadline - queued > 30):
        raise ValueError('resident_wire_invalid')
    if now_epoch >= deadline:
        raise ValueError('resident_deadline_expired')
    return now_monotonic + (deadline - now_epoch), max(0.0, now_epoch - queued)


# A first model load is admitted on its measured footprint, not on the policy's
# RSS ceiling (maxRssMib still bounds a running service). The estimate is the
# peak RSS growth that inference preparation recorded for this model and view,
# with a 1.5x margin and a floor; without a record it is DEFAULT_PEAK_MIB.
FOOTPRINT_NAME = 'laya-load-footprint.json'
FOOTPRINT_SCHEMA = 'memvane-load-footprint-v1'
DEFAULT_PEAK_MIB = 1536
MIN_PEAK_MIB = 1024
LOAD_RESERVE_MIB = 768


def estimated_peak_mib(recorded=None):
    """The first-load peak estimate from a recorded growth, never below the floor."""
    if type(recorded) not in (int, float) or not math.isfinite(recorded) or recorded <= 0:
        return DEFAULT_PEAK_MIB
    return max(MIN_PEAK_MIB, math.ceil(recorded * 1.5))


def load_footprint(state, model_dir, view):
    """The recorded peak growth (MiB) for this model and view in ``state``, or None."""
    from .dataset import read_private_json
    try:
        row = read_private_json(Path(state) / FOOTPRINT_NAME)
    except (OSError, ValueError, TypeError):
        return None
    if (not isinstance(row, dict) or row.get('schema') != FOOTPRINT_SCHEMA
            or row.get('modelDir') != str(model_dir) or row.get('view') != view
            or type(row.get('peakMib')) not in (int, float)
            or not math.isfinite(row['peakMib']) or not 0 < row['peakMib'] <= 65536):
        return None
    return row['peakMib']


def record_footprint(state, model_dir, view, peak_mib):
    """Persist one measured first-load peak growth for later admissions."""
    from memvane.kernel.atomic_rename import atomic_json
    if type(peak_mib) not in (int, float) or not math.isfinite(peak_mib) or peak_mib <= 0:
        return
    atomic_json(Path(state) / FOOTPRINT_NAME, {
        'schema': FOOTPRINT_SCHEMA, 'modelDir': str(model_dir), 'view': view,
        'peakMib': math.ceil(peak_mib), 'recordedAt': time.time()})


def _admission(max_rss_mib, *, already_running, probe=None, peak_mib=None):
    from .shared import resource_report
    first_load = estimated_peak_mib(peak_mib) + LOAD_RESERVE_MIB
    policy = {'maxLoadPerCpu': 1.5,
              'minAvailableMib': 768 if already_running else first_load}
    report = (probe or resource_report)(policy, detailed=True)
    pressure = report.get('memory_pressure')
    free_percent = pressure.get('system_free_percent') if isinstance(pressure, dict) else None
    available = report.get('available_mib')
    if (not report.get('ready') or not isinstance(available, (int, float))
            or available < policy['minAvailableMib'] or
            free_percent is not None and free_percent < 10):
        return None, report
    batch = 1 if available < 2048 else 2 if available < 4096 else 4
    padded = 4096 if available < 4096 else 8192
    if report.get('load_per_cpu',0)>policy['maxLoadPerCpu']*.75:
        batch,padded=1,min(padded,4096)
    return {'max_batch_size': batch, 'max_padded_tokens': padded}, report
