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


def owned_real_path(path, sealed):
    """``path`` with its links followed: each owned by this user or root, none at or below ``sealed``."""
    current, pending, links = Path(path.anchor), list(reversed(path.parts)), 0
    while pending:
        part = pending.pop()
        step = current.parent if part == '..' else current / part  # An absolute target restarts at its root.
        info = step.lstat()
        if not stat.S_ISLNK(info.st_mode):
            current = step
            continue
        links += 1
        if links > 40 or info.st_uid not in (0, os.getuid()) or sealed in (step, *step.parents):
            raise ValueError('claude_install_path_unsafe')
        pending.extend(reversed(Path(os.readlink(step)).parts))
    return current


def claude_install_root(recorded, plugins, marketplace, version):
    """The real versioned cache folder a Claude record's ``installPath`` leads to, directly or through a profile."""
    try:
        cache, path = Path(plugins) / 'cache', Path(recorded)
        root = cache / marketplace / 'memvane' / version
        exact = root.parts == (*cache.parts, marketplace, 'memvane', version)  # One folder name each.
        if path.is_absolute() and exact and owned_real_path(path, cache) == root and root.is_dir():
            return root
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError('claude_install_path_unsafe') from exc
    raise ValueError('claude_install_path_unsafe')


def entry_path():
    return plugin_root() / 'entry' / 'run.py'


def entry_argv(name, *args, python=None, isolated=False):
    return [python or sys.executable, *(['-I'] if isolated else []), '-B',
            str(entry_path()), name, *args]


def is_provider_relative_path(value):
    return type(value) is str and value.startswith(PROVIDER_ADAPTERS_PREFIX)


def bundle_file(relative):
    return plugin_root() / relative
