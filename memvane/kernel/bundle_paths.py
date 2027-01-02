"""Resolve process entry paths from the executing plugin package."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import sys

# Bundle-relative provider files. Attestation ``providerRelativePath`` and the
# onboarding artifact sha map record these exact strings.
PROVIDER_ADAPTERS_PREFIX = 'memvane/provider/adapters/'
PROVIDER_RELATIVE_PATH = PROVIDER_ADAPTERS_PREFIX + 'local_embed_provider.py'
WORKER_RELATIVE_PATH = PROVIDER_ADAPTERS_PREFIX + 'laya_local_embed_worker.mjs'
CHUNKER_RELATIVE_PATH = PROVIDER_ADAPTERS_PREFIX + 'laya_qmd_chunking.mjs'


def plugin_root():
    return Path(__file__).resolve().parents[2]


def _real_path(path, sealed):
    """``path`` with its links followed: each owned by this user or root, none at or below ``sealed``."""
    current = Path(path.anchor)
    pending, links = list(reversed(path.parts[1:])), 0
    while pending:
        part = pending.pop()
        if part == '..':
            current = current.parent
            continue
        step = current / part
        info = step.lstat()
        if not stat.S_ISLNK(info.st_mode):
            current = step
            continue
        links += 1
        if links > 40 or info.st_uid not in (0, os.getuid()) or step == sealed or sealed in step.parents:
            raise ValueError('claude_install_path_unsafe')
        target = Path(os.readlink(step))
        if target.is_absolute():
            current = Path(target.anchor)
        pending.extend(reversed(target.parts[1:] if target.is_absolute() else target.parts))
    return current


def claude_install_root(recorded, plugins, marketplace, version):
    """The real versioned cache folder that a Claude record's ``installPath`` names.

    A Claude profile whose ``plugins`` folder links to the account's records
    the path through that link. Only a path that leads to exactly
    ``<plugins>/cache/<marketplace>/memvane/<version>``, with no link inside
    the cache, is accepted (``plugins`` is the real folder). The answer is the
    real path, so a link changed later moves nothing.
    """
    try:
        cache = Path(plugins) / 'cache'
        expected = cache / marketplace / 'memvane' / version
        path = Path(recorded)
        if (path.is_absolute() and cache in expected.parents and _real_path(path, cache) == expected
                and expected.is_dir()):
            return expected
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError('claude_install_path_unsafe') from exc
    raise ValueError('claude_install_path_unsafe')


def linked_plugins_home(claude, account):
    """``account`` when ``claude`` is a profile whose ``plugins`` link leads to the account's, else ``claude``."""
    claude, plugins = Path(claude), Path(account) / 'plugins'
    try:
        if ((claude / 'plugins').is_symlink() and not plugins.is_symlink()
                and _real_path(claude / 'plugins', plugins / 'cache') == plugins.resolve(strict=True)):
            return Path(account)
    except (OSError, ValueError):
        pass  # The caller's own checks refuse a linked plugins folder.
    return claude


def entry_path():
    return plugin_root() / 'entry' / 'run.py'


def entry_argv(name, *args, python=None, isolated=False):
    return [python or sys.executable, *(['-I'] if isolated else []), '-B',
            str(entry_path()), name, *args]


def is_provider_relative_path(value):
    return type(value) is str and value.startswith(PROVIDER_ADAPTERS_PREFIX)


def bundle_file(relative):
    return plugin_root() / relative
