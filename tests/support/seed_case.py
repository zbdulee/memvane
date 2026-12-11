"""Class-scoped immutable/resettable HOME seed with fail-closed inode verification.

MemVane installs bind exact paths and inodes (``route.json``, ``journal.sqlite``,
``store.sqlite``, ``selection.json``, ``.git/``), so copying a built install into
another directory invalidates route proofs. ``SeedHome`` builds the fixture once
in ``setUpClass`` inside a fixture HOME and captures every directory inode and
file byte/inode/timestamp via ``SeedSnapshot``.

Between tests ``SeedSnapshot.restore()``:
1. Deletes every file, symlink and directory added during the test (registry,
   events, WAL/SHM/rollback sidecars, hints, tmp/runtime scratch).
2. Asserts every seeded directory and pinned file still has its exact original
   ``st_ino`` (raising ``SeedTamperedError`` if deleted, replaced or mutated when
   ``allow_in_place_reset=False``).
3. When ``allow_in_place_reset=True``, rewrites modified file bytes in-place via
   ``os.open(..., O_RDWR | O_NOFOLLOW)`` + ``os.ftruncate`` (preserving ``st_ino``)
   and restores original mode and nanosecond timestamps; unlinked non-pinned
   workspace files (notes/cards) are recreated with original bytes and timestamps.

Tests that delete/rename seeded directories, mutate git history/worktrees,
replace pinned file inodes, test cold-thread checkout caches or kill writers
mid-commit use ``@fresh_home`` to run in an independent per-test HOME.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile

from tests.support.case import require_fixture_env

_PINNED_NAMES = frozenset({'route.json', 'selection.json', 'ledger.json', 'provider-attestation.json'})
_SQLITE_SUFFIXES = ('.sqlite', '.sqlite3')


class SeedTamperedError(AssertionError):
    """Raised when a seeded test mutates or replaces a pinned inode/file unexpectedly."""


def fresh_home(method):
    """Mark a test method to bypass any class-scoped ``SeedHome`` and use a fresh HOME."""
    method._memvane_fresh_home = True
    return method


def uses_fresh_home(case):
    """True when the currently running test method on ``case`` is decorated with ``@fresh_home``."""
    method = getattr(case, case._testMethodName, None)
    return bool(getattr(method, '_memvane_fresh_home', False))


def _is_immutable(rel_posix):
    return '.git' in rel_posix.split('/')


def _is_pinned(rel_posix):
    parts = rel_posix.split('/')
    name = parts[-1]
    if name in _PINNED_NAMES or name.endswith(_SQLITE_SUFFIXES):
        return True
    return len(parts) >= 2 and parts[-2] == '.memvane' and name == 'settings.json'


def _raise_walk_error(exc):
    raise exc


def _error_rel_path(root, exc, fallback='.'):
    filename = getattr(exc, 'filename', None)
    if filename:
        try:
            return Path(filename).resolve().relative_to(root).as_posix() or '.'
        except (OSError, ValueError):
            return str(filename)
    return fallback


def _checkpoint_sqlite(root):
    """Flush WAL frames into main SQLite files before capturing a seed snapshot.

    On macOS Apple libsqlite3 (Python 3.9), closing a WAL database after
    ``PRAGMA wal_checkpoint(TRUNCATE)`` can leave a 0-byte ``-wal`` and ``-shm``
    sidecar on disk. Remove those sidecars only when the checkpoint reports
    ``busy == 0`` with zero remaining frames, ``-wal`` is absent or a regular
    0-byte file, and ``-shm`` is a regular file (fail-closed otherwise).
    """
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        for filename in filenames:
            if not filename.endswith(_SQLITE_SUFFIXES):
                continue
            path = Path(dirpath) / filename
            if path.is_symlink() or not path.is_file():
                continue
            with contextlib.closing(sqlite3.connect(str(path))) as db:
                row = db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            if row is None or len(row) < 3 or row[0] != 0 or row[1] != row[2]:
                raise SeedTamperedError(f'sqlite checkpoint incomplete for {path.name}: {row!r}')
            wal = Path(str(path) + '-wal')
            try:
                wal_st = os.lstat(wal)
            except FileNotFoundError:
                wal_st = None
            if wal_st is not None:
                if stat.S_ISLNK(wal_st.st_mode) or not stat.S_ISREG(wal_st.st_mode):
                    raise SeedTamperedError(f'unexpected non-regular WAL sidecar: {wal.name}')
                if wal_st.st_size != 0:
                    raise SeedTamperedError(f'non-empty WAL sidecar after truncate ({wal_st.st_size} B): {wal.name}')
                os.unlink(wal)
            shm = Path(str(path) + '-shm')
            try:
                shm_st = os.lstat(shm)
            except FileNotFoundError:
                shm_st = None
            if shm_st is not None:
                if stat.S_ISLNK(shm_st.st_mode) or not stat.S_ISREG(shm_st.st_mode):
                    raise SeedTamperedError(f'unexpected non-regular SHM sidecar: {shm.name}')
                os.unlink(shm)


def _write_in_place(path, data):
    """Overwrite ``path`` in-place without changing its inode."""
    fd = os.open(str(path), os.O_RDWR | os.O_NOFOLLOW)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.ftruncate(fd, len(data))
    finally:
        os.close(fd)


def _ensure_traversable(root, context=None):
    """Ensure every real directory under ``root`` has owner rwx so cleanup cannot fail on chmod(0)."""
    if context is not None:
        context[:] = ['ensure_traversable', '.']
    root_st = os.lstat(root)
    if not stat.S_ISLNK(root_st.st_mode) and (root_st.st_mode & 0o700) != 0o700:
        os.chmod(root, stat.S_IMODE(root_st.st_mode) | 0o700)

    def on_walk_error(exc):
        if context is not None:
            context[:] = ['ensure_traversable', _error_rel_path(root, exc, context[1])]
        raise exc

    for dirpath, dirnames, _filenames in os.walk(root, topdown=True, onerror=on_walk_error, followlinks=False):
        current = Path(dirpath)
        rel_dir = '' if current == root else current.relative_to(root).as_posix()
        if context is not None:
            context[:] = ['ensure_traversable', rel_dir or '.']
        st = os.lstat(current)
        if not stat.S_ISLNK(st.st_mode) and (st.st_mode & 0o700) != 0o700:
            os.chmod(current, stat.S_IMODE(st.st_mode) | 0o700)
        for name in sorted(dirnames):
            child = current / name
            if context is not None:
                context[:] = ['ensure_traversable', name if not rel_dir else rel_dir + '/' + name]
            cst = os.lstat(child)
            if stat.S_ISDIR(cst.st_mode) and not stat.S_ISLNK(cst.st_mode) and (cst.st_mode & 0o700) != 0o700:
                os.chmod(child, stat.S_IMODE(cst.st_mode) | 0o700)


class _FileRecord:
    __slots__ = ('ino', 'mode', 'atime_ns', 'mtime_ns', 'data', 'pinned', 'immutable')

    def __init__(self, ino, mode, atime_ns, mtime_ns, data, pinned, immutable):
        self.ino = ino
        self.mode = mode
        self.atime_ns = atime_ns
        self.mtime_ns = mtime_ns
        self.data = data
        self.pinned = pinned
        self.immutable = immutable


class SeedSnapshot:
    """In-memory snapshot of a class seed directory with inode-checked restore."""

    def __init__(self, root, dirs, files, links, *, allow_in_place_reset=False):
        self.root = Path(root).resolve()
        self.dirs = dirs
        self.files = files
        self.links = links
        self.allow_in_place_reset = allow_in_place_reset
        self.poisoned = None
        self.poisoned_stage = None
        self.poisoned_path = None

    @classmethod
    def capture(cls, root, *, allow_in_place_reset=False):
        root = Path(root).resolve()
        _checkpoint_sqlite(root)
        dirs, files, links = {}, {}, {}
        root_st = os.lstat(root)
        dirs[''] = (root_st.st_ino, stat.S_IMODE(root_st.st_mode))
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, onerror=_raise_walk_error, followlinks=False):
            current = Path(dirpath)
            rel_dir = '' if current == root else current.relative_to(root).as_posix()
            for name in sorted(dirnames):
                full = current / name
                rel = name if not rel_dir else rel_dir + '/' + name
                st = os.lstat(full)
                if stat.S_ISLNK(st.st_mode):
                    links[rel] = os.readlink(full)
                else:
                    dirs[rel] = (st.st_ino, stat.S_IMODE(st.st_mode))
            for name in sorted(filenames):
                full = current / name
                rel = name if not rel_dir else rel_dir + '/' + name
                st = os.lstat(full)
                if stat.S_ISLNK(st.st_mode):
                    links[rel] = os.readlink(full)
                elif stat.S_ISREG(st.st_mode):
                    files[rel] = _FileRecord(
                        ino=st.st_ino, mode=stat.S_IMODE(st.st_mode),
                        atime_ns=st.st_atime_ns, mtime_ns=st.st_mtime_ns,
                        data=full.read_bytes(), pinned=_is_pinned(rel),
                        immutable=_is_immutable(rel),
                    )
        return cls(root, dirs, files, links, allow_in_place_reset=allow_in_place_reset)

    def poison(self, stage, path, reason):
        """Refuse every later restore and attach of this seed.

        For a test that cannot show the seed HOME is safe to reuse (a child it
        started may still be running there). The first poison is kept.
        """
        if self.poisoned is None:
            self.poisoned_stage = stage
            self.poisoned_path = path
            self.poisoned = f'{stage} ({path}): {reason}'

    def check_ready(self):
        if self.poisoned is not None:
            raise SeedTamperedError('seed was poisoned by an earlier test: ' + self.poisoned)

    def restore(self):
        self.check_ready()
        context = ['check_root', '.']
        try:
            self._restore_impl(context)
        except SeedTamperedError as exc:
            stage, target = context
            self.poisoned_stage = stage
            self.poisoned_path = target
            self.poisoned = str(exc)
            raise
        except BaseException as exc:
            stage, target = context
            failing = target
            if isinstance(exc, OSError) and exc.filename:
                try:
                    failing = Path(exc.filename).resolve().relative_to(self.root).as_posix() or '.'
                except (OSError, ValueError):
                    failing = str(exc.filename)
            self.poisoned_stage = stage
            self.poisoned_path = failing
            self.poisoned = f'{stage} ({failing}): {type(exc).__name__}: {exc}'
            raise

    def _restore_impl(self, context):
        context[:] = ['check_root', '.']
        if not self.root.exists() or self.root.is_symlink():
            raise SeedTamperedError('seed root missing or replaced: ' + str(self.root))
        _ensure_traversable(self.root, context)
        # 1. Remove every non-seed entry bottom-up.
        def on_remove_walk_error(exc):
            context[:] = ['remove_extra_walk', _error_rel_path(self.root, exc, '.')]
            raise exc

        context[:] = ['remove_extra_walk', '.']
        for dirpath, dirnames, filenames in os.walk(
            self.root, topdown=False, onerror=on_remove_walk_error, followlinks=False,
        ):
            current = Path(dirpath)
            rel_dir = '' if current == self.root else current.relative_to(self.root).as_posix()
            for name in sorted(filenames):
                rel = name if not rel_dir else rel_dir + '/' + name
                if rel not in self.files and rel not in self.links:
                    context[:] = ['remove_extra_file', rel]
                    full = current / name
                    try:
                        os.unlink(full)
                    except PermissionError:
                        os.chmod(full, 0o600)
                        os.unlink(full)
            for name in sorted(dirnames):
                rel = name if not rel_dir else rel_dir + '/' + name
                full = current / name
                if full.is_symlink():
                    if rel not in self.links:
                        context[:] = ['remove_extra_symlink', rel]
                        os.unlink(full)
                elif rel not in self.dirs:
                    context[:] = ['remove_extra_dir', rel]
                    shutil.rmtree(full)
        # 2. Verify all seeded directories keep their original inodes.
        for rel, (expected_ino, _mode) in sorted(self.dirs.items(), key=lambda kv: kv[0].count('/')):
            context[:] = ['verify_dir', rel or '.']
            full = self.root if not rel else self.root / rel
            try:
                st = os.lstat(full)
            except FileNotFoundError as exc:
                raise SeedTamperedError('seeded directory missing: ' + (rel or '.')) from exc
            if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_ino != expected_ino:
                raise SeedTamperedError('seeded directory inode changed: ' + (rel or '.'))
        # 3. Verify seeded symlinks.
        for rel, target in self.links.items():
            context[:] = ['verify_symlink', rel]
            full = self.root / rel
            if not full.is_symlink() or os.readlink(full) != target:
                raise SeedTamperedError('seeded symlink changed: ' + rel)
        # 4. Verify and (when allowed) reset every seeded file.
        for rel, entry in self.files.items():
            context[:] = ['restore_file:stat', rel]
            full = self.root / rel
            try:
                st = os.lstat(full)
            except FileNotFoundError:
                st = None
            if entry.immutable or entry.pinned:
                if st is None or not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                    raise SeedTamperedError('pinned seed file missing or replaced: ' + rel)
                if st.st_ino != entry.ino:
                    raise SeedTamperedError('pinned seed file inode changed: ' + rel)
                context[:] = ['restore_file:read', rel]
                if (st.st_mode & 0o600) != 0o600:
                    os.chmod(full, stat.S_IMODE(st.st_mode) | 0o600)
                raw = full.read_bytes()
                if raw != entry.data:
                    if entry.immutable or not self.allow_in_place_reset:
                        raise SeedTamperedError('pinned seed file modified: ' + rel)
                    context[:] = ['restore_file:write', rel]
                    _write_in_place(full, entry.data)
                    if os.lstat(full).st_ino != entry.ino:
                        raise SeedTamperedError('pinned seed file inode drifted during reset: ' + rel)
            else:
                if st is None or not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                    if not self.allow_in_place_reset:
                        raise SeedTamperedError('seed file missing or replaced: ' + rel)
                    context[:] = ['restore_file:write', rel]
                    if st is not None:
                        os.unlink(full)
                    full.write_bytes(entry.data)
                else:
                    context[:] = ['restore_file:read', rel]
                    if (st.st_mode & 0o600) != 0o600:
                        os.chmod(full, stat.S_IMODE(st.st_mode) | 0o600)
                    if full.read_bytes() != entry.data:
                        if not self.allow_in_place_reset:
                            raise SeedTamperedError('seed file modified: ' + rel)
                        context[:] = ['restore_file:write', rel]
                        _write_in_place(full, entry.data)
            context[:] = ['restore_file:metadata', rel]
            os.chmod(full, entry.mode)
            os.utime(full, ns=(entry.atime_ns, entry.mtime_ns))
        # 5. Restore seeded directory modes bottom-up (deepest first).
        for rel, (_ino, expected_mode) in sorted(self.dirs.items(), key=lambda kv: -kv[0].count('/')):
            context[:] = ['restore_dir_mode', rel or '.']
            full = self.root if not rel else self.root / rel
            if stat.S_IMODE(os.lstat(full).st_mode) != expected_mode:
                os.chmod(full, expected_mode)


class _SeedBuilder:
    """Minimal case stand-in used during ``setUpClass`` to build a ``SeedHome``."""

    def __init__(self, home, runtime, tmp):
        self.home = home
        self.runtime = runtime
        self.tmp = tmp
        self._cleanups = []

    def addCleanup(self, fn, *args, **kwargs):
        self._cleanups.append((fn, args, kwargs))

    def run_cleanups(self):
        while self._cleanups:
            fn, args, kwargs = self._cleanups.pop()
            fn(*args, **kwargs)

    def fail(self, msg=''):
        raise AssertionError(msg)

    def assertIsInstance(self, obj, cls, msg=None):
        if not isinstance(obj, cls):
            raise AssertionError(msg or f'{obj!r} is not an instance of {cls!r}')

    def assertNotIn(self, member, container, msg=None):
        if member in container:
            raise AssertionError(msg or f'{member!r} unexpectedly found in {container!r}')

    def assertEqual(self, first, second, msg=None):
        if first != second:
            raise AssertionError(msg or f'{first!r} != {second!r}')


# Saved, replaced and restored around a seed build and each attached test. XDG_CONFIG_HOME is
# unset so user settings resolve under the seed HOME, as FixtureCase does for its own HOME.
_SEED_ENV = ('HOME', 'MEMVANE_TEST_RUNTIME_ROOT', 'TMPDIR', 'XDG_CONFIG_HOME')


class SeedHome:
    """Class-scoped fixture HOME shared across non-``@fresh_home`` tests."""

    def __init__(self, home, runtime, tmp, snapshot, state):
        self.home = home
        self.runtime = runtime
        self.tmp = tmp
        self.snapshot = snapshot
        self.state = state

    @classmethod
    def create(cls, test_cls, build_fn, *, allow_in_place_reset=False):
        base = require_fixture_env()
        # Short name 's*' keeps per-install socket paths under 100 bytes.
        home = Path(tempfile.mkdtemp(prefix='s', dir=base)).resolve()
        os.chmod(home, 0o700)
        runtime = home / 'rt'
        runtime.mkdir(mode=0o700)
        tmp = home / 'tmp'
        tmp.mkdir(mode=0o700)
        test_cls.addClassCleanup(shutil.rmtree, home, True)
        saved = {key: os.environ.get(key) for key in _SEED_ENV}
        os.environ['HOME'] = str(home)
        os.environ['MEMVANE_TEST_RUNTIME_ROOT'] = str(runtime)
        os.environ['TMPDIR'] = str(tmp)
        os.environ.pop('XDG_CONFIG_HOME', None)
        tempfile.tempdir = None
        builder = _SeedBuilder(home, runtime, tmp)
        try:
            state = build_fn(builder)
        finally:
            try:
                builder.run_cleanups()
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                tempfile.tempdir = None
        snapshot = SeedSnapshot.capture(home, allow_in_place_reset=allow_in_place_reset)
        return cls(home, runtime, tmp, snapshot, state)

    def attach(self, case):
        """Bind this seed HOME to ``case`` with LIFO cleanups: test -> restore -> env."""
        try:
            require_fixture_env()
        except RuntimeError as exc:
            case.fail(str(exc))
        self.snapshot.check_ready()
        case.home = self.home
        case.runtime = self.runtime
        case.tmp = self.tmp
        saved = {key: os.environ.get(key) for key in _SEED_ENV}

        def restore_env():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            tempfile.tempdir = None

        case.addCleanup(restore_env)
        case.addCleanup(self.snapshot.restore)
        os.environ['HOME'] = str(self.home)
        os.environ['MEMVANE_TEST_RUNTIME_ROOT'] = str(self.runtime)
        os.environ['TMPDIR'] = str(self.tmp)
        os.environ.pop('XDG_CONFIG_HOME', None)
        tempfile.tempdir = None
