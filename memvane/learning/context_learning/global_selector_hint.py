"""The Selector's recovery hint, read on the hook path without loading the Selector.

``recovery_pending`` reads one private metadata file. The learning state paths live
here so the hook does not import the runtime setup module to find that file.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

SCHEDULE_NAME = 'global-schedule.json'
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
    """One metadata-only lifecycle hint. A legacy selector is inspected once off-hook."""
    if home is None and (os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1' or os.environ.get('QMD_SANDBOX')):
        return False
    from memvane.kernel.atomic_rename import private_state
    try:
        groot = learning_state_base(home) / 'global-selector'
        if not groot.is_dir():return False
        groot = private_state(groot)
    except (OSError, ValueError):
        return False
    try:
        schedule = _read_hint(groot / SCHEDULE_NAME)
    except (OSError, ValueError):
        schedule = None  # Missing or unreadable: the off-hook pass inspects it.
    return (schedule if isinstance(schedule, dict) else {}).get('reconcilePending') is not False


def _read_hint(path):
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
                or info.st_mode & 0o077 or info.st_size > _HINT_BYTES):
            raise ValueError('unsafe_input_file')
        raw = os.read(fd, _HINT_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _HINT_BYTES:raise ValueError('input_budget_exceeded')
    return json.loads(raw.decode('utf8'))
