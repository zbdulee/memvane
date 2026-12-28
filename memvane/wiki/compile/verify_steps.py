"""Isolation of the steps of one compile pass's review part."""
from __future__ import annotations

import os
from pathlib import Path
import traceback


STEP_FAILED = object()


def isolated_step(root, step, *args, **kwargs):
    """Run one step of the pass; its failure leaves an event and never stops the next step."""
    try:
        return step(*args, **kwargs)
    except Exception as exc:
        # Exception class and failing frame only; the message may name paths.
        from memvane.diagnostics import api as event_log
        frames = traceback.extract_tb(exc.__traceback__)[-1:]
        event_log.emit('compile.verify_pass', outcome='error', reason=type(exc).__name__,
                       where=(f"{os.path.basename(frames[0].filename)}:{frames[0].lineno}"
                              if frames else None),
                       diagnostic_id=_verify_diagnostic(root, exc))
        return STEP_FAILED


def _verify_diagnostic(root: Path, exc: BaseException) -> str | None:
    """Opt-in detailed diagnostic of a swallowed verify exception, else None.

    Recorded only when a freshly selected compile route names the same install
    and journal state root this worker's event log is bound to; anything not
    provable (no binding, other install, lookup failure) records nothing. The
    exception stays swallowed and the verify outcome is unchanged either way.
    """
    try:
        from memvane.diagnostics import api as diagnostic_trace
        from memvane.settings.api import diagnostic_enabled
        from memvane.diagnostics import api as event_log
        from memvane.journal import api as laya_index_host_route
        bound = event_log.bound()
        if not isinstance(bound, dict) or bound.get('stateRoot') is None:
            return None
        route = laya_index_host_route.select_route(str(root), action='compile')
        if (event_log.state_root_for_decision(route) != Path(bound['stateRoot'])
                or event_log.install_of(route) is None
                or event_log.install_of(route) != bound.get('install')):
            return None
        return diagnostic_trace.capture(route, event='compile.verify_pass',
                                        reason=type(exc).__name__, exc=exc,
                                        consent=diagnostic_enabled)
    except Exception:  # noqa: BLE001 - a diagnostic never alters the outcome
        return None
