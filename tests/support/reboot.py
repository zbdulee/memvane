"""A simulated APFS reboot: every stat of this process reports another device.

Records sealed in another boot compare their nodes by inode; observations
within one process keep the device. ``simulated_reboot`` shifts the device of
every ``os``/``Path`` stat and ``os.scandir`` entry by one while inodes and
times stay.
"""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
from unittest import mock


class RebootStat:
    """A stat result whose device is one higher, as after a reboot."""

    def __init__(self, original):
        self.original = original

    def __getattr__(self, name):
        return getattr(self.original, name)

    @property
    def st_dev(self):
        return self.original.st_dev + 1

    def __getitem__(self, key):
        values = list(self.original)
        values[2] += 1
        return values[key]

    def __iter__(self):
        return iter(self[:])


class RebootEntry:
    def __init__(self, original):
        self.original = original

    def __getattr__(self, name):
        return getattr(self.original, name)

    def __fspath__(self):
        return self.original.path

    def stat(self, *args, **kwargs):
        return RebootStat(self.original.stat(*args, **kwargs))


class RebootScandir:
    def __init__(self, original):
        self.original = original

    def __iter__(self):
        return self

    def __next__(self):
        return RebootEntry(next(self.original))

    def __enter__(self):
        self.original.__enter__()
        return self

    def __exit__(self, *args):
        return self.original.__exit__(*args)

    def close(self):
        self.original.close()


@contextmanager
def simulated_reboot():
    """Every stat of this process reports another device; inodes and times stay."""
    def wrap(original):
        def stat(*args, **kwargs):
            result = original(*args, **kwargs)
            return result if isinstance(result, RebootStat) else RebootStat(result)
        return stat
    with ExitStack() as stack:
        for target, names in ((os, ('stat', 'lstat', 'fstat')), (Path, ('stat', 'lstat'))):
            for name in names:
                stack.enter_context(mock.patch.object(target, name, wrap(getattr(target, name))))
        for name in ('supports_dir_fd', 'supports_follow_symlinks', 'supports_fd'):
            stack.enter_context(mock.patch.object(os, name, getattr(os, name) | {os.stat}))
        scandir = os.scandir
        stack.enter_context(mock.patch.object(
            os, 'scandir', side_effect=lambda *a, **kw: RebootScandir(scandir(*a, **kw))))
        if scandir in os.supports_fd:
            stack.enter_context(mock.patch.object(os, 'supports_fd', os.supports_fd | {os.scandir}))
        yield
