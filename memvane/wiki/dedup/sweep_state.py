"""Shared overlay metadata for compile passes and sync wake discovery."""
from __future__ import annotations

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import stat

from memvane.settings import api as settings
from memvane.wiki.dedup.types import OVERLAY_SCHEMA

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def opened_directory(path: Path):
    """Open every absolute component without following a symlink."""
    if not path.is_absolute():
        raise ValueError('selected_wiki_source_unsafe')
    fd = os.open('/', _DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def check_overlay(fd):
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('selected_wiki_overlay_unsafe')
    for name in ('cards.sqlite', 'cards.sqlite-journal', 'cards.sqlite-wal',
                 'cards.sqlite-shm'):
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError('selected_wiki_overlay_unsafe')


def sweep_pending(root):
    try:
        base = settings.compile_dir(root, create=False)
        if base is None:
            return False
        private = base / 'wiki-retrieval'
        with opened_directory(private) as fd:
            check_overlay(fd)
            # The first read may have to roll back a killed writer's hot journal.
            uri = (private / 'cards.sqlite').as_uri() + '?mode=rw'
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
                db.execute('PRAGMA query_only=ON')
                if db.execute('PRAGMA user_version').fetchone()[0] != OVERLAY_SCHEMA:
                    return False
                return bool(overlay_value(db, 'dedup_cursor'))
    except (OSError, ValueError, sqlite3.Error):
        return False


def init_overlay_state(db):
    db.execute('CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)')


def reset_overlay_state(db, identity):
    if identity is None:
        db.execute('DELETE FROM state')
    else:
        db.execute("DELETE FROM state WHERE key!='dedup_cursor'")
        set_overlay_value(db, 'identity', identity)


def overlay_value(db, key):
    row = db.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
    return row[0] if row else ''


def set_overlay_value(db, key, value):
    db.execute('INSERT OR REPLACE INTO state VALUES (?, ?)', (key, value))
