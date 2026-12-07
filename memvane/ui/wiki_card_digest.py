"""Per-card digests of the Wiki list, kept in the dashboard server's memory.

A card has a head entry (the generated-status prefix check of its first
``HEAD_BYTES``) or a full entry (also status, title, tokens, provenance, card
SHA, built from up to ``limit + 1`` bytes). The list reads the head of every
card and the full card only where it needs one, as the uncached list did, and
never keeps card text: search text is returned to the caller and dropped there.

An entry is reused while the card's change identifier is unchanged:
``(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)``. Every rewrite of a card
changes its ctime and an atomic replace changes its inode. An entry is kept only
when the descriptor that was read is the file the path named: ``lstat`` before
opening, ``fstat`` of the opened (last component no-follow) descriptor before and
after reading, and ``lstat`` after closing all give the same identifier, so a
directory swapped above the card during the read is never cached under the
card's identifier. A file changed less than ``RACY_SECONDS`` before the read is
not kept either, so a second write inside the file system's timestamp
granularity cannot hide behind an unchanged identifier.

What depends on other files (source freshness, skip settings, the verify ledger)
is never cached here. Nothing here writes to disk. The cache keeps the cards of
the last scan of at most ``MAX_ROOTS`` checkout roots, entries of at most
``MAX_ENTRY_BYTES`` each and ``MAX_CACHE_BYTES`` in all (estimated sizes).
"""
from __future__ import annotations

from collections import OrderedDict
import os
import stat
import threading
import time

from memvane.ui.wiki_generated_summary import head_is_generated

HEAD_BYTES = 2048
RACY_SECONDS = 2.0
MAX_ROOTS = 8
MAX_ENTRY_BYTES = 64 * 1024
MAX_CACHE_BYTES = 48 * 1024 * 1024
_ENTRY_OVERHEAD = 256

_LOCK = threading.Lock()
_ROOTS: OrderedDict = OrderedDict()


def change_identifier(info):
    """The stat fields that change whenever a file's bytes or name binding change."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _settled(info, now):
    return now - max(info.st_mtime_ns, info.st_ctime_ns) / 1e9 >= RACY_SECONDS


def estimated_bytes(value):
    """A size estimate of a digest: string and bytes lengths plus a fixed cost per container item."""
    if isinstance(value, (str, bytes)):
        return len(value) + 48
    if isinstance(value, dict):
        return 64 + sum(estimated_bytes(k) + estimated_bytes(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return 56 + sum(estimated_bytes(item) for item in value)
    return 32


def read_proved(path, key, size):
    """``(bytes up to size, stat after, proved)`` of ``path``; proved when the read descriptor has ``key``."""
    from memvane.ui.read_adapters import _open_nofollow
    fd = _open_nofollow(path)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError('not a regular file')
        data = os.read(fd, size)
        read = os.fstat(fd)
    finally:
        os.close(fd)
    after = os.lstat(path)
    proved = change_identifier(opened) == change_identifier(read) == change_identifier(after) == key
    return data, after, proved


class CardDigests:
    """One list request's view of a root's cached digests; ``commit`` keeps the cards it saw."""

    def __init__(self, root):
        self.root = root
        with _LOCK:
            self._old = _ROOTS.get(root) or {}
        self._seen = {}
        self._request = {}
        self.reads = []

    def _key(self, path):
        try:
            return change_identifier(os.lstat(path))
        except OSError:
            return None

    def _known(self, path, key, *, full):
        for source in (self._request, self._old):
            found = source.get(path)
            if found is not None and found[0] == key and (not full or 'status' in found[1]):
                return found
        return None

    def head(self, path):
        """``{'quick': bool}`` or a full digest of ``path``; None when it cannot be read."""
        key = self._key(path)
        if key is None:
            return None
        found = self._known(path, key, full=False)
        if found is not None:
            return self._use(path, found)
        try:
            data, after, proved = read_proved(path, key, HEAD_BYTES)
        except OSError:
            return None
        self.reads.append((path, HEAD_BYTES))
        return self._keep(path, key, {'quick': head_is_generated(data)}, after, proved)

    def full(self, path, build, *, limit, text=False):
        """The full digest ``build(raw, info)`` of ``path``; with ``text`` read again and returned with its text."""
        key = self._key(path)
        if key is None:
            return None
        found = None if text else self._known(path, key, full=True)
        if found is not None:
            return self._use(path, found)
        try:
            raw, after, proved = read_proved(path, key, limit + 1)
        except OSError:
            return None
        self.reads.append((path, limit + 1))
        digest = build(raw, after)
        kept = self._keep(path, key, {k: v for k, v in digest.items() if k != 'text'}, after, proved)
        return digest if text else kept

    def _use(self, path, found):
        if found[2] is not None:
            self._seen[path] = found
        self._request[path] = found
        return found[1]

    def _keep(self, path, key, digest, after, proved):
        self._request[path] = (key, digest, None)
        if not (proved and _settled(after, time.time())):
            self._seen.pop(path, None)
            return digest
        size = estimated_bytes(digest) + _ENTRY_OVERHEAD
        if size > MAX_ENTRY_BYTES:
            # Too large to keep whole: keep its head check so the next list skips it without a read.
            head = {'quick': digest['quick']}
            self._seen[path] = (key, head, estimated_bytes(head) + _ENTRY_OVERHEAD)
        else:
            self._seen[path] = (key, digest, size)
        return digest

    def commit(self):
        """Replace the root's cache with the entries this request saw, within ``MAX_CACHE_BYTES``."""
        with _LOCK:
            _ROOTS.pop(self.root, None)
            used = sum(sum(entry[2] for entry in cards.values()) for cards in _ROOTS.values())
            while _ROOTS and (len(_ROOTS) >= MAX_ROOTS or used >= MAX_CACHE_BYTES):
                _, dropped = _ROOTS.popitem(last=False)
                used -= sum(entry[2] for entry in dropped.values())
            kept = {}
            for path, entry in self._seen.items():
                if used + entry[2] > MAX_CACHE_BYTES:
                    break
                kept[path] = entry
                used += entry[2]
            _ROOTS[self.root] = kept


def cached_bytes():
    """The estimated bytes of every cached entry (all roots)."""
    with _LOCK:
        return sum(entry[2] for cards in _ROOTS.values() for entry in cards.values())


def cached_entries():
    """``[(root, path, digest)]`` of every cached entry, for inspection."""
    with _LOCK:
        return [(root, path, entry[1]) for root, cards in _ROOTS.items() for path, entry in cards.items()]


def clear():
    with _LOCK:
        _ROOTS.clear()
