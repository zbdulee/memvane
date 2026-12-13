"""Fixed-key timing for selector replies and learning diagnostics.

Diagnostics carry finite numbers and enumerated phase codes. Elapsed times
are non-negative, while remaining time may be negative.
A phase that was not measured (for example the server phases of a request
the client stopped waiting for) is absent, never reported as zero.
"""
from __future__ import annotations

import math

from memvane.learning.types import SELECTOR_PHASE_KEYS, selector_phase_timing, selector_request_fields

SECONDS = ('startup_wait_seconds', 'client_validation_seconds', 'initial_validation_seconds',
           'validation_seconds', 'identity_seconds', 'revalidation_seconds', 'model_load_seconds',
           'cached_model_load_seconds', 'forward_seconds', 'queue_wait_seconds',
           'resident_wall_seconds', 'warm_wait_seconds', 'drain_wait_seconds',
           'tokenize_seconds', 'batch_prepare_seconds', 'envelope_seconds')
# Whole counts of a prediction the worker stopped (or finished) partway.
COUNTS = ('attempts', 'batches', 'pairs', 'planned_pairs', 'cancelled_after_batches')
KEYS = frozenset(SECONDS + COUNTS) | SELECTOR_PHASE_KEYS
_CHAIN = 8


def request_correlation(envelope):
    """Join events using only fields already carried by the request."""
    try:
        request_id = envelope['request']['cases'][0]['request_id']
        queued = envelope['queued_at_epoch']
    except (IndexError, KeyError, TypeError):
        return {}
    if type(queued) not in (int, float) or not 0 < queued < 10**10:
        return {}
    return selector_request_fields(request_id, round(queued * 1_000_000))


def _seconds(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return round(float(value), 6)


def clean(timing):
    """The closed diagnostic subset of ``timing``."""
    if not isinstance(timing, dict):
        return {}
    row = selector_phase_timing(timing)
    for key in SECONDS:
        value = _seconds(timing.get(key))
        if value is not None:
            row[key] = value
    for key in COUNTS:
        value = timing.get(key)
        if type(value) is int and value >= 0:
            row[key] = value
    return row


def collect(exc):
    """Clean timing carried by ``exc`` and its causes; the outermost value wins."""
    chain, seen = [], set()
    while exc is not None and id(exc) not in seen and len(chain) < _CHAIN:
        seen.add(id(exc))
        chain.append(exc)
        exc = exc.__cause__ if exc.__cause__ is not None else exc.__context__
    row = {}
    for item in reversed(chain):
        row.update(clean(getattr(item, 'timing', None)))
    return row
