"""Confined file operations for the resident's install cleanup transaction."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from memvane.kernel.atomic_rename import rename_noreplace
from memvane.vectorcache import api as vectorcache
from memvane.vectorcache.types import CURRENT

# The store is staged and purged last: before staging it, the legacy pathname
# still names the inode held by sync_owner. After staging, resume locks that
# same inode by its holding name and verifies the original path is still empty.
FILES = ('events.jsonl', 'events.jsonl.1', 'events.jsonl.2',
         'journal.sqlite-journal', 'journal.sqlite-wal', 'journal.sqlite-shm', 'journal.sqlite',
         'store.sqlite-journal', 'store.sqlite-wal', 'store.sqlite-shm', 'store.sqlite')
HASH_BYTES = 512 * 1024 * 1024
RECORD_BYTES = 64 * 1024
INSTALL_ID = re.compile(r'[0-9a-f]{32}\Z')
DIGEST = re.compile(r'[0-9a-f]{64}\Z')
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class Hold(ValueError):
    """Evidence is unavailable or has changed. Files stay in place."""


def require(condition, reason='evidence_incomplete'):
    if not condition:
        raise Hold(reason)


def node(info):
    return [info.st_dev, info.st_ino]


def _leaf(name):
    require(isinstance(name, str) and name not in ('', '.', '..')
            and '/' not in name and '\x00' not in name, 'unsafe_install_file')
    return name


def named(name, *, fd):
    try:
        return os.stat(_leaf(name), dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


@contextmanager
def directory(path, *, private=False, create=False):
    """Open every component without links, and keep the final descriptor pinned."""
    path = Path(path)
    require(path.is_absolute() and '..' not in path.parts)
    fd = os.open('/', DIR_FLAGS)
    try:
        for i, name in enumerate(path.parts[1:], 2):
            final = i == len(path.parts)
            try:
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not (final and create):
                    raise
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if final and private:
                require(info.st_uid == os.getuid() and info.st_mode & 0o077 == 0)
            else:
                require(info.st_uid in (0, os.getuid()) and
                        (info.st_mode & 0o022 == 0 or info.st_mode & stat.S_ISVTX))
        yield fd
    finally:
        os.close(fd)


def same_directory(fd, path):
    return os.path.samestat(os.fstat(fd), os.lstat(path))


def file_info(fd, name, *, maximum=HASH_BYTES):
    info = named(name, fd=fd)
    if info is not None:
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
                info.st_mode & 0o077 == 0 and info.st_nlink == 1 and
                info.st_dev == os.fstat(fd).st_dev and info.st_size <= maximum,
                'unsafe_install_file')
    return info


def _stamp(info):
    return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            stat.S_IMODE(info.st_mode)]


def _read(fd, name, maximum, *, digest=False):
    before = file_info(fd, name, maximum=maximum)
    if before is None:
        return None
    source = os.open(name, FILE_FLAGS, dir_fd=fd)
    try:
        require(_stamp(os.fstat(source)) == _stamp(before), 'install_file_changed')
        chunks = bytearray()
        hasher = hashlib.sha256()
        total = 0
        while total <= maximum:
            chunk = os.read(source, min(1024 * 1024, maximum + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if digest:
                hasher.update(chunk)
            else:
                chunks.extend(chunk)
        after = file_info(fd, name, maximum=maximum)
        require(after is not None and total == before.st_size and
                _stamp(before) == _stamp(os.fstat(source)) == _stamp(after),
                'install_file_changed')
        return [*_stamp(before), hasher.hexdigest()] if digest else bytes(chunks)
    finally:
        os.close(source)


def read_file(fd, name):
    return _read(fd, name, RECORD_BYTES)


def json_value(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs))
        return result

    def invalid(_value):
        raise Hold('evidence_incomplete')

    value = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    require(isinstance(value, dict))
    return value


def write_record(fd, name, record):
    raw = json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    require(len(raw) <= RECORD_BYTES)
    file_info(fd, name, maximum=RECORD_BYTES)
    temporary = '.record-' + uuid4().hex
    out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                  0o600, dir_fd=fd)
    try:
        with os.fdopen(out, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass


@contextmanager
def events_owner(fd):
    from memvane.diagnostics.api import event_cleanup_owner
    with event_cleanup_owner(fd) as owned:
        require(owned, 'busy')
        yield


def holding(token, name):
    return '.project-cleanup-' + token + '-' + _leaf(name)


def _inventory(fd, names, budget):
    total, images = 0, {}
    for name in names:
        info = file_info(fd, name)
        if info is not None:
            total += info.st_size
            require(total <= budget, 'image_budget_exceeded')
            image = _read(fd, name, info.st_size, digest=True)
            require(image is not None, 'install_file_changed')
            images[name] = image
    return images


def inventory(fd):
    images = _inventory(fd, FILES, HASH_BYTES)
    require('store.sqlite' in images and 'journal.sqlite' in images)
    return images


def _directory_node(install_fd, info):
    require(info is not None and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o700 and info.st_dev == os.fstat(install_fd).st_dev,
            'unsafe_install_file')
    return node(info)


def cache_recheck(install_fd, cache_fd, expected):
    if cache_fd is None:
        return
    named_cache = named(vectorcache.DIRECTORY, fd=install_fd)
    require(_directory_node(install_fd, named_cache) == expected ==
            _directory_node(install_fd, os.fstat(cache_fd)), 'install_file_changed')


@contextmanager
def cache_directory(install_fd, *, expected=None):
    info = named(vectorcache.DIRECTORY, fd=install_fd)
    if info is None and expected is None:
        yield None
        return
    observed = _directory_node(install_fd, info)
    fd = os.open(vectorcache.DIRECTORY, DIR_FLAGS, dir_fd=install_fd)
    try:
        cache_recheck(install_fd, fd, observed if expected is None else expected)
        yield fd
    finally:
        os.close(fd)


def arena_paths(arena):
    if arena is None or arena['status'] != 'included':
        return ()
    return tuple(vectorcache.DIRECTORY + '/' + name for name in
                 (*vectorcache.names(arena['nonce']), CURRENT))


def arena_inventory(install_fd, incarnation, files):
    """Return the arena scope and its images, within the existing combined budget."""
    try:
        with cache_directory(install_fd) as fd:
            if fd is None:
                return {'status': 'absent'}, {}
            with os.scandir(fd) as entries:
                if next(entries, None) is None:
                    return {'status': 'absent'}, {}
            nonce = vectorcache.cleanup_nonce(fd, incarnation)
            require(nonce is not None)
            arena = {'status': 'included', 'node': node(os.fstat(fd)), 'nonce': nonce}
            paths = arena_paths(arena)
            names = [path.rsplit('/', 1)[1] for path in paths]
            images = _inventory(fd, names, HASH_BYTES - sum(image[1] for image in files.values()))
            require(set(images) == set(names) and vectorcache.cleanup_nonce(fd, incarnation) == nonce)
            cache_recheck(install_fd, fd, arena['node'])
            return arena, {path: images[name] for path, name in zip(paths, names)}
    except (OSError, ValueError):
        # Derived data without complete evidence stays intact; it cannot block the DB transaction.
        return {'status': 'preserved'}, {}


def cleanup_targets(transaction, install_fd, cache_fd):
    """Return ordered keys, descriptors and leaves. The store must stay last."""
    arena = arena_paths(transaction.get('arena'))
    require(not arena or cache_fd is not None, 'install_file_changed')
    root = [(name, install_fd, name) for name in FILES[:-1]]
    nested = [(key, cache_fd, key.rsplit('/', 1)[1]) for key in arena]
    return [*root, *nested, (FILES[-1], install_fd, FILES[-1])]


def check_image(fd, name, image, *, moved):
    actual = _read(fd, name, image[1], digest=True)
    # The rename itself can update ctime. Inode, full bytes and all remaining
    # attributes must match in either location.
    if moved and actual is not None:
        stamp = actual[:-1]
        actual[3] = image[3]
    require(actual == image, 'install_file_changed')
    return stamp if moved else actual[:-1]


def named_image(fd, name, image, *, moved):
    """Fast check before each mutation, after a full image check."""
    actual = file_info(fd, name, maximum=image[1])
    require(actual is not None, 'install_file_changed')
    stamp = _stamp(actual)
    require(stamp == image[:-1] or
            (moved and stamp[:3] == image[:3] and stamp[4] == image[4]),
            'install_file_changed')
    return stamp


def has(fd, name):
    return named(name, fd=fd) is not None
