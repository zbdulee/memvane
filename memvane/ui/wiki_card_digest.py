"""Per-card digests of the Wiki list, kept in the dashboard server's memory.

A digest holds what the list derives from one card file's bytes alone (status,
title, tokens, provenance, card SHA, the generated-status prefix check). It is
reused while the file's change identifier is unchanged: ``(st_dev, st_ino,
st_size, st_mtime_ns, st_ctime_ns)`` from ``lstat``. Every rewrite of a card
changes its ctime, and an atomic replace also changes its inode, so a matching
identifier means the bytes the digest was built from. A file changed less than
``RACY_SECONDS`` before it was read is never kept, so a second write inside the
file system's timestamp granularity cannot hide behind an unchanged identifier.

What depends on other files (source freshness, skip settings, the verify
ledger) is never cached here; the list computes it on every request. Nothing
here writes to disk. The cache keeps the cards of the last scan of at most
``MAX_ROOTS`` checkout roots.
"""
from __future__ import annotations

from collections import OrderedDict
import os
import threading
import time

RACY_SECONDS = 2.0
MAX_ROOTS = 8

_LOCK = threading.Lock()
_ROOTS: OrderedDict = OrderedDict()


def change_identifier(info):
    """The ``lstat`` fields that change whenever a file's bytes or name binding change."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _settled(info, now):
    return now - max(info.st_mtime_ns, info.st_ctime_ns) / 1e9 >= RACY_SECONDS


class CardDigests:
    """One list request's view of a root's cached digests; ``commit`` keeps the cards it saw."""

    def __init__(self, root):
        self.root = root
        with _LOCK:
            self._old = _ROOTS.get(root) or {}
        self._seen = {}
        self.read_count = 0

    def get(self, path, build, *, limit, fresh=False):
        """The digest ``build(raw, info)`` of ``path``'s first ``limit + 1`` bytes, or None when unreadable.

        ``fresh`` reads the file even when the identifier matches (the caller needs its text).
        """
        try:
            before = os.lstat(path)
        except OSError:
            return None
        key = change_identifier(before)
        cached = self._old.get(path)
        if not fresh and cached is not None and cached[0] == key:
            self._seen[path] = cached
            return cached[1]
        return self._read(path, build, key, limit)

    def _read(self, path, build, key, limit):
        from memvane.ui.read_adapters import _read_small
        self.read_count += 1
        try:
            raw = _read_small(path, limit)
            after = os.lstat(path)
        except OSError:
            return None
        digest = build(raw, after)
        if digest is not None and change_identifier(after) == key and _settled(after, time.time()):
            self._seen[path] = (key, {k: v for k, v in digest.items() if k != 'text'})
        return digest

    def commit(self):
        """Replace the root's cache with the digests this request saw (vanished cards drop out)."""
        with _LOCK:
            _ROOTS[self.root] = self._seen
            _ROOTS.move_to_end(self.root)
            while len(_ROOTS) > MAX_ROOTS:
                _ROOTS.popitem(last=False)


def clear():
    with _LOCK:
        _ROOTS.clear()
