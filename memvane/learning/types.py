"""Shared learning types."""
from __future__ import annotations

import math
import re

# File name of the frozen learning-profile install proposal under the
# learning namespace (``learning_profile.INSTALL``).
LEARNING_PROFILE_INSTALL = 'learning-profile-install.json'

# Reasons in ``select_published``'s result that the selected recall reads.
# ``selected`` is the selector's final choice (zero cards included) and
# ``no_candidates`` an empty published pool: both answer the recall.
# ``candidate_invalid``: the pool broke the published-row contract and is not
# served. Any other reason means the selector could not answer.
SELECTOR_ANSWERS = ('selected', 'no_candidates')
SELECTOR_CANDIDATE_INVALID = 'candidate_invalid'
SELECTOR_ADMISSION_SECONDS = 1.0

_SELECTOR_PHASES = {
    'client': frozenset(('envelope', 'client_slot', 'readiness', 'before_connect',
                         'connect', 'send', 'receive', 'worker_reply')),
    'worker': frozenset(('before_queue', 'dequeue', 'worker_slot', 'compute_wait', 'admission_floor',
                         'initial_validation', 'engine_check', 'admission', 'model_load',
                         'load_revalidation', 'forward', 'final_revalidation', 'reply')),
}
SELECTOR_PHASE_KEYS = frozenset(f'{side}_{suffix}' for side in _SELECTOR_PHASES
                                for suffix in ('phase', 'deadline_left_ms'))
_SELECTOR_REQUEST_ID = re.compile(r'live-[0-9a-f]{24}')


def selector_request_fields(request_id, queued_at_us):
    """The closed event fields that join a recall with its resident reply."""
    if (type(request_id) is str and _SELECTOR_REQUEST_ID.fullmatch(request_id)
            and type(queued_at_us) is int and 0 < queued_at_us < 10**16):
        return {'selectorRequestId': request_id, 'selectorQueuedAtUs': queued_at_us}
    return {}


def selector_budget_fields(resources):
    """The service's fixed deadline override and client attempt counts."""
    fields = {}
    if resources.get('deadline_origin') == 'policy_timeout':
        fields['selectorDeadlineOrigin'] = 'policy_timeout'
    budget = resources.get('service_budget_ms')
    if type(budget) is int and 0 <= budget <= 30_000:
        fields['selectorServiceBudgetMs'] = budget
    attempts = resources.get('selector_attempts')
    if type(attempts) is int and attempts in (1, 2):
        fields['selectorAttempts'] = attempts
    return fields


def selector_phase_timing(timing):
    """Return the observed phase codes and signed remaining milliseconds."""
    row = {}
    for side, allowed in _SELECTOR_PHASES.items():
        phase_key = f'{side}_phase'
        phase = timing.get(phase_key)
        if type(phase) is not str or phase not in allowed:
            continue
        row[phase_key] = phase
        left_key = f'{side}_deadline_left_ms'
        left = timing.get(left_key)
        if type(left) is int or (type(left) is float and math.isfinite(left)):
            row[left_key] = left
    return row
