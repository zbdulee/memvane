"""The Selector's recovery hint, read on the hook path without loading the Selector.

``recovery_pending`` reads bounded schedule and sweep metadata. The learning state paths live
here so the hook does not import the runtime setup module to find that file.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

SCHEDULE_NAME = 'global-schedule.json'
SWEEP_NAME = 'namespace-sweep.json'
_HINT_BYTES = 64 * 1024  # the schedule is a few hundred bytes


def _support_parts():
    return ('Library', 'Application Support') if sys.platform == 'darwin' else ('.local', 'share')


def _support_dir(home=None):
    home = Path(home) if home is not None else Path.home()
    return home.joinpath(*_support_parts(), 'memvane')


def learning_state_base(home=None):
    """Versioned learning state; managed runtime generations remain shared."""
    return _support_dir(home)/'v1'


def recovery_pending(*, home=None):
    """Read the lifecycle hints for the timer. A missing ledger is inspected off-hook."""
    if home is None and (os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1' or os.environ.get('QMD_SANDBOX')):
        return False
    from memvane.kernel.atomic_rename import private_state
    try:
        base = learning_state_base(home)
        groot = base / 'global-selector'
        if not groot.is_dir():return (base / 'live-selection').is_dir()
        groot = private_state(groot)
    except (OSError, ValueError):
        return False
    try:
        schedule = _read_hint(groot / SCHEDULE_NAME)
    except (OSError, ValueError):
        schedule = None  # Missing or unreadable: the off-hook pass inspects it.
    if (schedule if isinstance(schedule, dict) else {}).get('reconcilePending') is not False:
        return True
    if not (base / 'live-selection').is_dir():
        return False
    from memvane.kernel.memvane_version import plugin_version
    try:
        state = sweep_state(groot)
        return state.get('version') != plugin_version() or bool(state.get('targets'))
    except (OSError, ValueError):
        return True


def sweep_state(groot):
    try:
        state = _read_hint(groot / SWEEP_NAME, max_bytes=1024 * 1024)
    except FileNotFoundError:
        return {}
    if (not isinstance(state, dict) or not isinstance(state.get('version'), str)
            or not isinstance(state.get('targets'), list)
            or any(not isinstance(row, list) or len(row) != 2 or
                   not all(isinstance(item, str) for item in row) for row in state['targets'])):
        raise ValueError('namespace_sweep_invalid')
    return state


def _read_hint(path, *, max_bytes=_HINT_BYTES):
    """The schedule as the hint needs it: an owner-private regular file, never followed.

    Any doubt raises; the caller then leaves the decision to the off-hook pass, which reads
    the same file with the Selector's full reader.
    """
    import json
    import stat
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > max_bytes):
            raise ValueError('unsafe_input_file')
        raw = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:raise ValueError('input_budget_exceeded')
    return json.loads(raw.decode('utf8'))
