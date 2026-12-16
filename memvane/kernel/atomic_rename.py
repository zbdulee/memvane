"""Atomic file writes and renames within a directory."""
import ctypes
import json
from pathlib import Path
import os
import stat
import sys


class AtomicRenameUnavailable(ValueError):
    """The OS has no atomic no-replace rename primitive."""


def _rename(parent_fd, source, target_fd, target, *, exchange):
    library = ctypes.CDLL(None, use_errno=True)
    # Darwin RENAME_SWAP and Linux RENAME_EXCHANGE use 2; the exclusive flags differ.
    if sys.platform == 'darwin':
        name, flag = 'renameatx_np', 2 if exchange else 4
    elif sys.platform.startswith('linux'):
        name, flag = 'renameat2', 2 if exchange else 1
    else:
        raise ValueError('reader_atomic_create_unavailable')
    function = getattr(library, name, None)
    if function is None:
        raise AtomicRenameUnavailable('reader_atomic_create_unavailable')
    function.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                         ctypes.c_char_p, ctypes.c_uint)
    function.restype = ctypes.c_int
    if function(parent_fd, os.fsencode(source), target_fd, os.fsencode(target), flag) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


def rename_noreplace(parent_fd, source, target, *, target_parent_fd=None):
    dest = parent_fd if target_parent_fd is None else target_parent_fd
    _rename(parent_fd, source, dest, target, exchange=False)


def rename_exchange(parent_fd, source, target_fd, target):
    """Swap both existing names, preserving both inodes."""
    _rename(parent_fd, source, target_fd, target, exchange=True)


def partial_path(target):
    """Where a new ``target`` is assembled before it is published."""
    target = Path(target)
    return target.with_name('.' + target.name + '.partial')


def discard_partial(path, *suffixes):
    """Remove a partial file a killed writer left (and its named siblings)."""
    for name in (str(path), *(str(path) + suffix for suffix in suffixes)):
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def publish_new(temp, target):
    """Durably rename a complete temp onto target, raising FileExistsError if occupied."""
    temp, target = Path(temp), Path(target)
    if temp.parent != target.parent:
        raise ValueError('publish_new_parent_mismatch')
    fd = os.open(target.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        rename_noreplace(fd, temp.name, target.name)
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new_file(target, raw, mode=0o600):
    """Create ``target`` with exactly ``raw``: never a partial or replaced file.

    The bytes are written and fsynced beside it (``partial_path``), then
    published with a no-replace rename. The caller holds the lock that
    serializes writers of ``target``, so a partial file found there was left
    by a killed writer and is removed first. Raises FileExistsError when
    ``target`` exists.
    """
    target = Path(target)
    temp = partial_path(target)
    discard_partial(temp)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), mode)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        publish_new(temp, target)
    except BaseException:
        discard_partial(temp)
        raise


MAX_FILE = 16 * 1024 * 1024


def atomic_json(path, value, *, mode=0o600, pretty=False):
    import tempfile
    path = Path(path)
    # Same bytes as context_learning.store.canonical plus a trailing newline.
    layout = {'indent': 2} if pretty else {'sort_keys': True, 'separators': (',', ':')}
    data = (json.dumps(value, ensure_ascii=False, **layout) + '\n').encode()
    if len(data) > MAX_FILE: raise ValueError('output_budget_exceeded')
    fd, name = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name): os.unlink(name)


# Owner-only state directory and lock file checks shared by runtime and learning.
def private_state(state):
    state = Path(state)
    if not state.is_absolute() or state.is_symlink() or not state.is_dir():
        raise ValueError('resident_state_unsafe')
    info = state.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('resident_state_unsafe')
    return state


def private_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError('resident_lock_unsafe')
    return fd


def write_text_atomic(path: Path, text: str) -> bool:
    """Replace text atomically in the same directory, preserving existing mode."""
    import shutil
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            shutil.copymode(path, tmp)
        except OSError:
            # 원본이 없거나(신규 생성) 권한을 못 읽는 경우 — 기본 권한으로 진행한다.
            pass
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def canonical_json_bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':')).encode('utf-8')
