"""Bounded, stable file snapshots for card and learning reads."""
from __future__ import annotations

import hashlib
import os
import stat


def bounded_snapshot(path, *, limit=65536, strict=False):
    # Bound bytes before decoding or hashing, including concurrent growth.
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            return None
        if before.st_size > limit:
            return None
        content = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
    if len(content) > limit or (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
        return None
    if strict:
        named = os.stat(path, follow_symlinks=False)
        if (not os.path.samestat(named, after) or before.st_ctime_ns != after.st_ctime_ns
                or named.st_ctime_ns != after.st_ctime_ns or len(content) != after.st_size):
            return None
    return {"sha256": hashlib.sha256(content).hexdigest()}, content
