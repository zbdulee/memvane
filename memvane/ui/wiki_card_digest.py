"""Per-card digests of the Wiki list, kept in the dashboard server's memory.

A card has a head entry (the generated-status prefix check of its first
``HEAD_BYTES``), an identity entry (also live and ``canonicalKey``, for
``related``) or a full entry (also status, title, tokens, provenance, card SHA,
built from up to ``limit + 1`` bytes). The list reads the head of a card or the
full card only where it needs one, as the uncached list did, and never keeps
card text: search text is returned to the caller and dropped there.

An entry is reused while the card's change identifier is unchanged:
``(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)``. Every rewrite of a card
changes its ctime and an atomic replace changes its inode. Bytes count only
when the descriptor that was read is the file the path named: ``lstat`` before
opening, ``fstat`` of the opened (last component no-follow) descriptor before and
after reading, and ``lstat`` after closing all give the same identifier, and the
read returned ``min(st_size, asked)`` bytes. A read whose identifiers or length
disagree is tried once more; if it still disagrees, or the read fails (for
example the file disappears), its bytes are dropped and the card is treated as
unreadable, so bytes of another file never reach a digest. A file changed less than ``RACY_SECONDS`` before the read is not
kept, so a second write inside the file system's timestamp granularity cannot
hide behind an unchanged identifier.

What depends on other files (source freshness, skip settings, the verify ledger)
is never cached here. Nothing here writes to disk. An entry is kept only up to
``MAX_ENTRY_BYTES`` (a larger digest keeps head check and identity). One request
keeps at most ``MAX_CACHE_BYTES`` of entries, which then replace its root's
cache; the cache holds at most ``MAX_ROOTS`` roots and ``MAX_CACHE_BYTES`` in all, evicting
the least recently listed roots first. Sizes are ``sys.getsizeof`` sums.
"""
from __future__ import annotations

from collections import OrderedDict
import os
import stat
import sys
import threading
import time

from memvane.ui.wiki_generated_summary import head_is_generated

HEAD_BYTES = 2048
RACY_SECONDS = 2.0
READ_ATTEMPTS = 2
MAX_ROOTS = 8
MAX_ENTRY_BYTES = 64 * 1024
MAX_CACHE_BYTES = 48 * 1024 * 1024
_ENTRY_OVERHEAD = 128

_LOCK = threading.Lock()
_ROOTS: OrderedDict = OrderedDict()


def change_identifier(info):
    """The stat fields that change whenever a file's bytes or name binding change."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _settled(info, now):
    return now - max(info.st_mtime_ns, info.st_ctime_ns) / 1e9 >= RACY_SECONDS


def estimated_bytes(value):
    """The memory a digest holds: ``sys.getsizeof`` of it and of every object in it."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        return size + sum(estimated_bytes(k) + estimated_bytes(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return size + sum(estimated_bytes(item) for item in value)
    return size


def read_proved(path, key, size):
    """``(bytes up to size, stat after, proved)`` of ``path``; proved when the read descriptor has ``key``."""
    from memvane.ui.read_adapters import _open_nofollow
    fd = _open_nofollow(path)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError('not a regular file')
        chunks, left = [], size
        while left > 0:
            chunk = os.read(fd, left)
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        read = os.fstat(fd)
    finally:
        os.close(fd)
    data = b''.join(chunks)
    after = os.lstat(path)
    proved = (len(data) == min(opened.st_size, size)
              and change_identifier(opened) == change_identifier(read) == change_identifier(after) == key)
    return data, after, proved


class CardDigests:
    """One list request's view of a root's cached digests; ``commit`` keeps the cards it saw."""

    def __init__(self, root):
        self.root = root
        with _LOCK:
            self._old = _ROOTS.get(root) or {}
        self._seen = {}
        self._seen_bytes = 0
        self.reads = []

    def _key(self, path):
        try:
            return change_identifier(os.lstat(path))
        except OSError:
            return None

    def _known(self, path, key, field):
        for source in (self._seen, self._old):
            found = source.get(path)
            if found is not None and found[0] == key and field in found[1]:
                self._remember(path, found)
                return found[1]
        return None

    def _read(self, path, key, size):
        """``(key, bytes, stat after)`` of a proved read, or None when no attempt was proved."""
        for attempt in range(READ_ATTEMPTS):
            if attempt:
                key = self._key(path)
                if key is None:
                    return None
            try:
                data, after, proved = read_proved(path, key, size)
            except OSError:
                return None
            self.reads.append((path, size))
            if proved:
                return key, data, after
        return None

    def head(self, path):
        """``{'quick': bool}`` or a full digest of ``path``; None when it cannot be read."""
        key = self._key(path)
        if key is None:
            return None
        found = self._known(path, key, 'quick')
        if found is not None:
            return found
        read = self._read(path, key, HEAD_BYTES)
        if read is None:
            return None
        key, data, after = read
        return self._keep(path, key, {'quick': head_is_generated(data)}, after)

    def full(self, path, build, *, limit, text=False, field='status'):
        """The full digest ``build(raw, info)`` of ``path``; with ``text`` read again and returned with its text."""
        key = self._key(path)
        if key is None:
            return None
        found = None if text else self._known(path, key, field)
        if found is not None:
            return found
        read = self._read(path, key, limit + 1)
        if read is None:
            return None
        key, raw, after = read
        digest = build(raw, after)
        kept = self._keep(path, key, {k: v for k, v in digest.items() if k != 'text'}, after)
        return digest if text else kept

    def _remember(self, path, entry):
        """Keep ``entry`` for the root's next cache while this request's entries fit ``MAX_CACHE_BYTES``."""
        previous = self._seen.pop(path, None)
        if previous is not None:
            self._seen_bytes -= previous[2]
        if self._seen_bytes + entry[2] <= MAX_CACHE_BYTES:
            self._seen[path] = entry
            self._seen_bytes += entry[2]

    def _keep(self, path, key, digest, after):
        if not _settled(after, time.time()):
            previous = self._seen.pop(path, None)
            self._seen_bytes -= previous[2] if previous is not None else 0
            return digest
        overhead = estimated_bytes(key) + _ENTRY_OVERHEAD
        size = estimated_bytes(digest) + overhead
        if size > MAX_ENTRY_BYTES:
            # Too large to keep whole: keep its head check so the next list skips it without a read.
            head = {name: digest[name] for name in ('quick', 'identity') if name in digest}
            self._remember(path, (key, head, estimated_bytes(head) + overhead))
        else:
            self._remember(path, (key, digest, size))
        return digest

    def commit(self):
        """Replace the root's cache with this request's entries, evicting least recently listed roots to fit."""
        with _LOCK:
            _ROOTS.pop(self.root, None)
            used = sum(sum(entry[2] for entry in cards.values()) for cards in _ROOTS.values())
            while _ROOTS and (len(_ROOTS) >= MAX_ROOTS or used + self._seen_bytes > MAX_CACHE_BYTES):
                _, dropped = _ROOTS.popitem(last=False)
                used -= sum(entry[2] for entry in dropped.values())
            _ROOTS[self.root] = dict(self._seen)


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
