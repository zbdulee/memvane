"""Bounded, boot-scoped metadata for the two admission cooldowns."""

from functools import lru_cache
import os
from pathlib import Path
import stat
import subprocess
import sys

from .private_json import read_private_json
from .resource_platform import number

CALM_SECONDS = 5
BUSY_SECONDS = 60
COLD_GAP_SECONDS = 300


@lru_cache(maxsize=1)
def boot_id():
    try:
        if sys.platform.startswith('linux'):
            return Path('/proc/sys/kernel/random/boot_id').read_text().strip() or None
        if sys.platform == 'darwin':
            return subprocess.check_output(
                ['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'],
                text=True, stderr=subprocess.DEVNULL, timeout=1).strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def read(path):
    """Return open state on absence and identify repairable private data."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {'paused': False}, False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise ValueError('unsafe_recovery_file')
    try:
        state = read_private_json(path)
    except ValueError as exc:
        if str(exc) in ('unsafe_input_file', 'input_changed'):
            raise
        return {'paused': False}, True
    if not isinstance(state, dict) or type(state.get('paused')) is not bool:
        return {'paused': False}, True
    return state, False


def valid_anchor(state, boot, now, wall):
    """Whether the stored anchors belong to this boot and agree with both clocks.

    Anchors and ``now`` are ``lock_holder.uptime`` seconds. Anchors a process
    wrote on its own clock (1.1.19 on macOS Python 3.9) or that lie in the
    future do not agree, and the caller starts one fresh window.
    """
    if state.get('schema') != 2 or state.get('boot_id') != boot:
        return False
    start, last, epoch = (state.get(key) for key in ('rejected_at', 'last_observed', 'wall_at'))
    return (all(number(value) for value in (start, last, epoch)) and start <= last <= now
            and abs((wall - epoch) - (now - start)) <= 2)


def pause(observed, now, wall, boot, *, busy=False):
    return {'schema': 2, 'paused': True, 'rejected_at': observed,
            'last_observed': observed, 'wall_at': wall - (now - observed),
            'boot_id': boot, 'busy': busy}
