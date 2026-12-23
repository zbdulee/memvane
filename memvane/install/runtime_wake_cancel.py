"""Read-only status of a project's ``laya-sync`` build wake.

``build_wake`` is the part of it the build status shows. The queue read (the wake row, its overflow flag and any recorded cancel
audit rows) is ``runtime.wake_cancel`` behind the runtime api.
"""
from __future__ import annotations

import sqlite3

KIND = 'laya-sync'


def status(project_raw, *, queue=None):
    """Read-only: the current wake row for this project and its cancel audit."""
    from memvane.runtime.api import wake_cancel_status
    return wake_cancel_status(KIND, str(project_raw), queue=queue)


def build_wake(project_root):
    """Where the project's first index stands in the wake queue; names no project.

    ``{state: 'none'}`` without a row and ``{state: 'unknown'}`` when the queue
    cannot be read. Otherwise ``state`` is ``running`` or ``waiting`` with the
    failures in a row, whether it goes ahead of other projects, the seconds
    until it may run and the work ahead of it by kind.
    """
    from memvane.install.initial_build import waiting
    from memvane.runtime.api import wake_cancel_status
    try:
        found = wake_cancel_status(KIND, str(project_root), initial_build=waiting)
    except (OSError, ValueError, sqlite3.Error):
        return {'state': 'unknown'}
    row = found['wake']
    if row is None and not found.get('overflow'):
        return {'state': 'none'}
    place = found['place']
    return {'state': 'running' if row is not None and row['status'] == 'running' else 'waiting',
            'attempts': row['attempts'] if row is not None else 0, 'first': place['first'],
            'retryInSeconds': round(place['due']),
            'ahead': {'running': place['running'], 'waiting': place['waiting']}}
