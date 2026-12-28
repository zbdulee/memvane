"""Contributor locks the Selector holds while it verifies and publishes a candidate.

The final contributor check and the pointer commit run under every contributing
project's settings, learning-profile and reader-lifetime locks, so a revocation
writer either finishes first or waits for the commit.
"""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import sqlite3

from memvane.runtime.api import coordination_lock as _lock

from .local_cycle import ResourceDeferred


def _enter_reader_lifetime(stack: ExitStack, project: Path):
    """Hold the install's shared reader_lifetime lease to serialize against official restore."""
    from memvane.journal.api import reader_lifetime, select_route
    decision = select_route(str(project), action='update')
    install_id = decision.get('installId') if isinstance(decision, dict) else None
    if not isinstance(decision, dict) or decision.get('state') != 'candidate' or not isinstance(install_id, str):
        raise ValueError('global_contributor_revoked')
    try:
        stack.enter_context(reader_lifetime(install_id, exclusive=False))
    except ValueError as exc:
        if str(exc) == 'reader_lifetime_busy':
            raise ResourceDeferred('global_contributor_busy') from exc
        raise ValueError('global_contributor_revoked') from exc
    except OSError as exc:
        raise ValueError('global_contributor_revoked') from exc


def _lock_single_contributor(stack: ExitStack, project: Path, ns_root: Path):
    from memvane.settings.api import settings_lock
    from . import learning_db, seam, shared_root
    if not project.is_dir() or not ns_root.is_dir():
        raise ValueError('global_contributor_revoked')
    stack.enter_context(settings_lock(project))
    fd = _lock(ns_root / 'learning-profile.lock')
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise ResourceDeferred('global_contributor_busy') from exc
    _enter_reader_lifetime(stack, project)
    cfg = shared_root._current_config(ns_root, project)
    priv = seam._private_state(cfg, project, create=False) if cfg is not None else None
    db_path = priv / 'learning.sqlite3' if priv is not None else None
    if db_path is None or db_path.is_symlink() or not db_path.is_file():
        raise ValueError('global_contributor_revoked')
    try:
        db = stack.enter_context(learning_db.read_database(db_path))
        db.execute('BEGIN DEFERRED')
        db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
    except sqlite3.OperationalError as exc:
        raise ResourceDeferred('global_contributor_busy') from exc


def _acquire_contributor_locks(stack: ExitStack, source_refs):
    pairs = sorted({(ref['projectRoot'], ref['namespaceRoot']) for ref in source_refs})
    for project_str, ns_str in pairs:
        _lock_single_contributor(stack, Path(project_str), Path(ns_str))


def locked_contributor_commit(source_refs, commit_fn, *, home=None, target_family=None):
    """Serialize final contributor verification and pointer publication against revocation writers."""
    from . import global_selector as owner
    with ExitStack() as stack:
        _acquire_contributor_locks(stack, source_refs)
        owner.verify_contributors(source_refs, home=home, target_family=target_family)
        return commit_fn()
