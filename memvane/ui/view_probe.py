"""Whether a linked worktree's own view is still preparing, read through the journal's reader.

The same read a prompt recall makes before it searches, without the search,
the sync wake or any write: the linked route is proved, the main checkout's
selected reader is resolved read-only (``journal.api.resolve_endpoint``
holds the shared reader lifetime and repairs no journal) and its view head
is pinned for identity only (``journal.api.pin_schema3`` with
``pin_view=False``). No registered row or no published head is
``view_preparing``. The capture runs git, so only the explicit Overview
check (``overview_check``) calls this, never an Overview GET.

The route's store read rolls back a hot rollback journal a killed writer
left (``SQLITE_READONLY_ROLLBACK`` reopens ``mode=rw``; Apple's libsqlite3
reads ``mode=rw`` from the start). The probe does not judge a view while the
main store has a ``-journal`` beside it: the owner's next pass recovers it.
"""
from __future__ import annotations

import os
from pathlib import Path
import time


def worktree_view_state(target_root, install_id, *, host_root, store_path, deadline):
    """``'preparing'``, ``'ready'``, or None when the view cannot be judged now.

    ``store_path`` is the main checkout's store from its route proof.
    """
    from memvane.diagnostics import api as diagnostics
    from memvane.journal import api as journal
    if not isinstance(store_path, str) or os.path.lexists(store_path + '-journal'):
        return None
    try:
        with journal.read_only_journals(deadline=deadline):
            linked = journal.select_route(str(target_root), action='recall', linked=True, deadline=deadline)
            if not isinstance(linked, dict) or linked.get('state') != 'worktree':
                return None
            main = linked.get('mainRoute')
            if (not isinstance(main, dict) or main.get('state') != 'candidate' or main.get('storePath') != store_path
                    or diagnostics.install_of(linked) != install_id or time.monotonic() >= deadline):
                return None
            with journal.resolve_endpoint(Path(main['projectRoot']), action='recall',
                                          host_root=Path(host_root)) as endpoint:
                record, _raw, proof = journal.recheck_reader(endpoint)
                if proof.get('readerDecision') != main:
                    return None
                with journal.pin_schema3(record, deadline=deadline, linked=linked, pin_view=False):
                    return 'ready'
    except Exception as exc:  # noqa: BLE001 - any other refusal leaves the view unjudged
        return 'preparing' if getattr(exc, 'reason', None) == 'view_preparing' else None
