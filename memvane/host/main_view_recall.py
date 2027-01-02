"""The main-view search behind a learning case of a diverged linked worktree session.

The detached capture worker runs it after the hook answered: the agent's answer
and the session record stay as they are. It repeats the edit's own query
against the main route and records no sync or provider wake.
"""
from __future__ import annotations

from contextlib import redirect_stderr
import io
import time


def _now() -> float:
    return time.monotonic()


def _main_route(decision: dict, deadline: float):
    """``(decision, proof)`` of this case's main route, selected and proved now; None otherwise."""
    from memvane.host.host_response import _RECALL_IDENTITY, _major_allowed
    from memvane.journal.api import select_route, verify_selected_route
    fresh = select_route(decision['projectRoot'], action='posttool', deadline=deadline)
    if (not isinstance(fresh, dict) or fresh.get('state') != 'candidate'
            or any(fresh.get(key) != decision.get(key) for key in _RECALL_IDENTITY)):
        return None
    proof = verify_selected_route(fresh)
    if proof.get('productRouteAllowed') is not True or not _major_allowed(proof):
        return None
    return fresh, proof


def main_view_recall(host: str, decision: dict, payload: dict, *, finish_by: float):
    """The main view's pool and choice for a captured edit, or a fixed refusal code.

    ``payload`` is the capture payload of the worktree search. ``finish_by``
    (monotonic) caps the edit recall's usual budget.
    """
    from memvane.host import edit_recall
    from memvane.kernel.hook_budget import HookDeadlineExceeded
    deadline = min(_now() + edit_recall.EDIT_RECALL_SECONDS, finish_by)
    if _now() >= deadline - edit_recall.SELECTOR_RESERVE_SECONDS:
        return 'main_recall_deadline'
    try:
        with redirect_stderr(io.StringIO()):
            route = _main_route(decision, deadline)
            if route is None:
                return 'main_route_unproved'
            fresh, proof = route
            query = edit_recall.recall_query(payload['_memvane_edit_paths'], payload['prompt'])
            answer, trace = edit_recall.search_view(host, fresh, proof, None, query, deadline)
    except (Exception, HookDeadlineExceeded):
        return 'main_recall_deadline' if _now() > deadline else 'main_recall_failed'
    if _now() > deadline:
        return 'main_recall_deadline'
    if answer.capture is None:
        return 'main_recall_failed'
    selection, selected = edit_recall.selection_of(answer, trace)
    return {'decision': fresh, 'settings': answer.capture[0],
            'pool': list(answer.capture[1])[:edit_recall.POOL_LIMIT],
            'selected': selected, 'selection': selection}
