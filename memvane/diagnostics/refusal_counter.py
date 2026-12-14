"""Atomic, best-effort snapshots of an install's event write refusals."""
import errno
import fcntl
import json
import os

from memvane.diagnostics.event_log import (
    LOCK_BUSY, REFUSED_NAME, _CLOEXEC, _CODE, _now_iso, _open_private, _try_lock,
)

REFUSED_LOCK = 'events.refused.lock'
REFUSED_TEMP = '.events.refused.json.tmp'
REFUSED_LIMIT = 4096


def _refusal_value(raw):
    try:
        value = json.loads(raw.decode('utf-8'))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _last_nonbusy(value):
    reason, ts = value.get('lastReason'), value.get('lastTs')
    if reason == LOCK_BUSY or not reason:
        reason, ts = value.get('lastNonBusyReason'), value.get('lastNonBusyTs')
    if (isinstance(reason, str) and _CODE.fullmatch(reason) and reason != LOCK_BUSY
            and isinstance(ts, str) and len(ts) <= 32):
        return {'reason': reason, 'ts': ts}
    return None


def _publish_first_refusal(dfd):
    # A released writer can create the first counter without taking the stable lock.
    from memvane.kernel.atomic_rename import AtomicRenameUnavailable, rename_noreplace

    try:
        rename_noreplace(dfd, REFUSED_TEMP, REFUSED_NAME)
        return
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS):
            raise
    except ValueError as exc:
        if not isinstance(exc, AtomicRenameUnavailable) and str(exc) != 'reader_atomic_create_unavailable':
            raise
    os.link(REFUSED_TEMP, REFUSED_NAME, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)


def _replace_refusal(dfd, reason, prior, *, create=False):
    count = prior.get('refused')
    count = count + 1 if type(count) is int and count >= 0 else 1
    ts = _now_iso()
    value = {'refused': count, 'lastReason': reason, 'lastTs': ts}
    last = _last_nonbusy(value) or _last_nonbusy(prior)
    if last is not None:
        value.update(lastNonBusyReason=last['reason'], lastNonBusyTs=last['ts'])
    data = json.dumps(value).encode()
    if len(data) > REFUSED_LIMIT:
        return
    # The stable lock owns this name, including any residue from an interrupted write.
    try:
        os.unlink(REFUSED_TEMP, dir_fd=dfd)
    except FileNotFoundError:
        pass
    fd = os.open(REFUSED_TEMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _CLOEXEC, 0o600, dir_fd=dfd)
    try:
        try:
            written = os.write(fd, data)
        finally:
            os.close(fd)
        if written != len(data):
            return
        if create:
            _publish_first_refusal(dfd)
        else:
            os.replace(REFUSED_TEMP, REFUSED_NAME, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        try:
            os.unlink(REFUSED_TEMP, dir_fd=dfd)
        except FileNotFoundError:
            pass


def _update_refusal(dfd, reason):
    try:
        fd, opened = _open_private(dfd, REFUSED_NAME, os.O_RDWR)
    except FileNotFoundError:
        _replace_refusal(dfd, reason, {}, create=True)
        return
    try:
        # Released writers lock this inode and edit it in place.
        if opened.st_size <= REFUSED_LIMIT and _try_lock(fd, fcntl.LOCK_EX):
            named = os.stat(REFUSED_NAME, dir_fd=dfd, follow_symlinks=False)
            if os.path.samestat(opened, named) and named.st_size <= REFUSED_LIMIT:
                prior = _refusal_value(os.pread(fd, REFUSED_LIMIT, 0))
                _replace_refusal(dfd, reason, prior)
    finally:
        os.close(fd)


def count(dfd, reason: str) -> None:
    """Persist one refusal under a stable lock, dropping busy increments."""
    try:
        fd, opened = _open_private(dfd, REFUSED_LOCK, os.O_RDWR | os.O_CREAT)
        try:
            if opened.st_nlink == 1 and not opened.st_mode & 0o077 and _try_lock(fd, fcntl.LOCK_EX):
                _update_refusal(dfd, reason)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass


def read_info(dfd):
    try:
        fd, _info = _open_private(dfd, REFUSED_NAME, os.O_RDONLY)
        try:
            value = _refusal_value(os.read(fd, REFUSED_LIMIT))
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return {}
    if type(value.get('refused')) is not int:
        return {}
    result = {'refused': value['refused'], 'lastRefusal': {
        'reason': value.get('lastReason'), 'ts': value.get('lastTs')}}
    last = _last_nonbusy(value)
    if last is not None:
        result['lastNonBusyRefusal'] = last
    return result
