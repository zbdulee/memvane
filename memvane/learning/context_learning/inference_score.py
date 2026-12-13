"""Inference scoring and terminal replies in the hosted worker.

Imported by ``inference_service._serve`` (which may run as ``__main__``), so
it never imports ``inference_service``; the failure classifier is passed in.
"""
from __future__ import annotations

from contextlib import ExitStack, nullcontext
import time

from memvane.learning.types import SELECTOR_ADMISSION_SECONDS, selector_phase_timing

from . import resident
from .inference_timing import clean, request_correlation
from .selection_read import nonblocking_overlay


def infer(engine, coordinator, validate, envelope, deadline, queue_wait, *, cancelled, failure):
    """The reply row for one request.

    Success keeps the existing timing dict. A failure replies with its fixed
    code and only the closed phase timing measured so far (validation,
    revalidation, queue wait, partial load/forward), never exception text.
    """
    timing = {'worker_phase': 'worker_slot'}
    measured = {'queue_wait_seconds': queue_wait}
    revalidation = [0.0]
    job = None

    def revalidate():
        began = time.perf_counter()
        try:
            return validate(envelope)
        finally:
            revalidation[0] += time.perf_counter()-began
    # The worker checks the same overlay as the recall client, including after forward.
    request = envelope.get('request')
    overlay = (nonblocking_overlay()
               if isinstance(request, dict) and 'query_lane' in request else nullcontext())
    try:
        with ExitStack() as stack:
            stack.enter_context(coordinator.inference(deadline, str(envelope.get('namespace', ''))))
            timing['worker_phase'] = 'compute_wait'
            stack.enter_context(coordinator.inference_compute(deadline))
            stack.enter_context(overlay)
            timing['worker_phase'] = 'admission_floor'
            if deadline - time.monotonic() < SELECTOR_ADMISSION_SECONDS:
                raise ValueError('resident_deadline_expired')
            timing['worker_phase'] = 'initial_validation'
            began = time.perf_counter()
            try:
                # Only this initial validation may stand on a recent runtime
                # sweep; the revalidations below never do.
                from .inference_identity import reuse_window
                with reuse_window():
                    job = validate(envelope)
            finally:
                measured['initial_validation_seconds'] = round(time.perf_counter()-began, 6)
            result, timing = engine.run(job, cancelled=cancelled, revalidate=revalidate, timing=timing)
    except Exception as exc:
        timing['worker_deadline_left_ms'] = ((job['deadline'] if job is not None else deadline)
                                             - time.monotonic()) * 1000
        measured['revalidation_seconds'] = round(revalidation[0], 6)
        identity = job.get('identity_timing') if isinstance(job, dict) else None
        return {'status': failure(exc), 'prediction': None,
                'timing': clean({**timing, **(identity if isinstance(identity, dict) else {}), **measured})}
    timing.update(job.get('identity_timing', {}))
    timing['initial_validation_seconds'] = measured['initial_validation_seconds']
    timing['revalidation_seconds'] = round(revalidation[0], 6)
    timing['queue_wait_seconds'] = queue_wait
    timing['worker_phase'] = 'reply'
    timing['worker_deadline_left_ms'] = (job['deadline'] - time.monotonic()) * 1000
    return {'status': 'ok', 'prediction': result, 'timing': timing}


def respond(root, conn, row, envelope):
    """Write the original reply and close the socket before logging its outcome."""
    sent = False
    try:
        conn.settimeout(.2)
        resident._write(conn, row)
        sent = True
    except (OSError, ValueError):
        pass
    finally:
        conn.close()
    expired = row['status'] == 'deadline_expired'
    if not sent or expired:
        # Classify reply loss or cancellation for diagnostics alone, after closing the socket.
        _log_reply(root, envelope, row.get('timing'), sent, expired)


def _log_reply(root, envelope, timing, sent, expired):
    try:
        keys = request_correlation(envelope)
        if not keys or not isinstance(timing, dict):
            return
        observed = selector_phase_timing(timing)
        if 'worker_phase' not in observed:
            return
        from memvane.diagnostics.api import emit
        emit('resident.selector', state_root=root, host='worker',
             outcome='expired' if sent else 'reply_failed',
             reason='deadline_expired' if expired else None,
             selectorWorkerPhase=observed['worker_phase'],
             selectorWorkerDeadlineLeftMs=observed.get('worker_deadline_left_ms'), **keys)
    except Exception:
        pass
