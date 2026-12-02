"""User-wide settings for the prompt search-need gate (``~/.config/memvane/search-need-settings.json``)."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import stat

from memvane.kernel.atomic_rename import atomic_json, private_lock
from memvane.kernel.safe_rmtree import open_root
from memvane.recall.domain.search_need import DEFAULT_MODE, MODES, SWITCH

NAME = 'search-need-settings.json'
LOCK_NAME = '.search-need-settings.lock'
LIMIT = 4096


def _config_dir(home=None) -> Path:
    actual = Path.home()
    base_home = Path(home) if home is not None else actual
    xdg = os.environ.get('XDG_CONFIG_HOME') if base_home == actual else None
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else base_home / '.config'
    return base.resolve() / 'memvane'


def _read_locked_fd(directory_fd: int) -> dict:
    fd = os.open(NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022:
            raise OSError('search_need_settings_unsafe')
        raw = os.read(fd, LIMIT + 1)
    finally:
        os.close(fd)
    value = json.loads(raw) if len(raw) <= LIMIT else None
    if not isinstance(value, dict):
        raise ValueError('search_need_settings_invalid')
    return value


def _load_saved_mode(home=None) -> str:
    try:
        directory = open_root(_config_dir(home), uid=os.getuid())
        try:
            data = _read_locked_fd(directory)
        finally:
            os.close(directory)
    except (OSError, ValueError, TypeError, RecursionError):
        return DEFAULT_MODE
    mode = data.get('mode')
    return mode if isinstance(mode, str) and mode in MODES else DEFAULT_MODE


def env_override() -> str | None:
    """Return the validated ``MEMVANE_SEARCH_NEED`` env override, or None."""
    raw = os.environ.get(SWITCH)
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    return norm if norm in MODES else None


def settings(*, home=None) -> dict:
    """Return the user's saved prompt search-gate settings and active env override."""
    return {
        'mode': _load_saved_mode(home),
        'defaultMode': DEFAULT_MODE,
        'envOverride': env_override(),
    }


def effective_mode(*, home=None) -> str:
    """Return the effective mode (env override wins over saved setting and default)."""
    override = env_override()
    return override if override is not None else _load_saved_mode(home)


def set_mode(mode: str, *, home=None) -> dict:
    """Persist ``mode`` atomically in the user's search-need settings file."""
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError('search_need_mode_invalid')
    directory = _config_dir(home)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    open_fd = open_root(directory, uid=os.getuid())
    os.close(open_fd)
    path = directory / NAME
    lock = private_lock(directory / LOCK_NAME)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        atomic_json(path, {'mode': mode})
    finally:
        os.close(lock)
    return settings(home=home)
