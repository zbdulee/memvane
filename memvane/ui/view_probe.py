"""Whether a linked worktree's own view is still preparing, read through the journal's reader.

The same read a prompt recall makes before it searches, without the search,
the sync wake or any write: the linked route is proved, the main checkout's
selected reader is resolved read-only (``journal.api.resolve_endpoint``
holds the shared reader lifetime and repairs no journal) and its view head
is pinned for identity only (``journal.api.pin_schema3`` with
``pin_view=False``). No registered row or no published head is
``view_preparing``. The capture runs git, so only the server's background
probe calls this, never an Overview request.
"""
from __future__ import annotations

from pathlib import Path
import time


def worktree_view_state(target_root, install_id, *, host_root, deadline):
    """``'preparing'``, ``'ready'``, or None when the view cannot be judged now."""
    from memvane.diagnostics import api as diagnostics
    from memvane.journal import api as journal
    try:
        with journal.read_only_journals(deadline=deadline):
            linked = journal.select_route(str(target_root), action='recall', linked=True, deadline=deadline)
            if not isinstance(linked, dict) or linked.get('state') != 'worktree':
                return None
            main = linked.get('mainRoute')
            if (not isinstance(main, dict) or main.get('state') != 'candidate'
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
