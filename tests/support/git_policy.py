"""A Git checkout whose ``git config`` answers can be made unreadable for a while."""
from __future__ import annotations

from contextlib import contextmanager
import runpy
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

from memvane.kernel import paths
from memvane.kernel.paths import GitUnavailable


class GitPolicy:
    """Fails every ``git config`` read while ``broken``; other Git calls run as usual."""

    def __init__(self, case):
        self.broken = False
        real = paths.run_git

        def run_git(args, *rest, **kwargs):
            if self.broken and args[0] == 'config':
                raise GitUnavailable('git_call_failed')
            return real(args, *rest, **kwargs)

        active = patch.object(paths, 'run_git', side_effect=run_git)
        active.start()
        case.addCleanup(active.stop)

    @contextmanager
    def unreadable(self):
        self.broken = True
        try:
            yield
        finally:
            self.broken = False

    def during(self, owner, name, *, calls=None):
        """Patch ``owner.name`` so the policy is unreadable inside it (only in those 1-based ``calls``)."""
        real, seen = getattr(owner, name), [0]

        def wrapped(*args, **kwargs):
            seen[0] += 1
            if calls is not None and seen[0] not in calls:
                return real(*args, **kwargs)
            with self.unreadable():
                return real(*args, **kwargs)

        return patch.object(owner, name, side_effect=wrapped)


def released_module(directory, tag, source):
    """The functions of one repository file (``memvane/....py``) as the ``tag`` release shipped it."""
    path = Path(directory) / (Path(source).stem + '-' + tag + '.py')
    path.write_bytes(subprocess.check_output([
        'git', '-C', str(Path(__file__).resolve().parents[2]), 'show', tag + ':' + source]))
    return SimpleNamespace(**runpy.run_path(str(path), run_name=source[:-3].replace('/', '.') + '_tag'))
