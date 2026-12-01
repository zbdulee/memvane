"""User-wide preferences for models within the existing Teacher tier."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import stat

from memvane.kernel.atomic_rename import atomic_json, private_lock

from memvane.learning.context_learning import teacher_model_tiers as tiers
from memvane.learning.context_learning.dataset import read_private_json

NAME = 'teacher-model-settings.json'
HOSTS = ('claude', 'codex')
INVALID = 'teacher_model_invalid'
UNAVAILABLE = 'teacher_model_unavailable'


def _environment(home):
    # The owned Teacher worker only supports the user's default Codex catalog.
    return {'HOME': str(Path.home() if home is None else home)}


def _path(environ, *, create=False):
    home = Path(environ.get('HOME') or '')
    if not home.is_absolute():
        raise ValueError('teacher_settings_home_invalid')
    # Dashboard and worker share HOME even when the worker drops XDG overrides.
    directory = home / '.config' / 'memvane'
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError('teacher_settings_directory_unsafe')
    return directory / NAME


def _read(path):
    value = read_private_json(path)
    if not isinstance(value, dict):
        raise ValueError('teacher_settings_invalid')
    return value


def _models(environ):
    try:
        return _read(_path(environ))
    except (OSError, ValueError, RecursionError):
        return {}


def _valid(host, model):
    if host == 'claude':
        return model == tiers.claude_request()
    return host == 'codex' and model in tiers.TIER1['codex']['slugs']


def _preferred(host, models):
    value = models.get(host)
    return value if _valid(host, value) else None


def preferred_model(host, environ):
    return _preferred(host, _models(environ))


def settings(*, home=None):
    environ = _environment(home)
    models = _models(environ)
    return {
        host: {'model': _preferred(host, models),
               'options': list(tiers.model_options(host, environ))}
        for host in HOSTS
    }


def set_model(host, model, *, home=None):
    if host not in HOSTS or (model is not None and not _valid(host, model)):
        raise ValueError(INVALID)
    environ = _environment(home)
    if model is not None and model not in tiers.model_options(host, environ):
        raise ValueError(UNAVAILABLE)
    path = _path(environ, create=True)
    lock = private_lock(path.with_name('.teacher-model-settings.lock'))
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            previous = _read(path)
        except FileNotFoundError:
            previous = {}
        value = previous.copy()
        if model is None:
            value.pop(host, None)
        else:
            value[host] = model
        if value != previous:
            atomic_json(path, value)
    finally:
        os.close(lock)
    return model
