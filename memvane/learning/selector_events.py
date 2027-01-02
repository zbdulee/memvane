"""The fields of selector maintenance's event rows: fixed reasons, stages, timing and the skip count."""
from __future__ import annotations

# Skips of the current wait that wrote no event row (``selector_maintenance._waiting_event``).
SUPPRESSED = 'suppressed'
PREPARE_BUSY = 'learning_prepare_busy'
PROFILE_REBIND_REQUIRED = 'learning_profile_rebind_required'
MAINTENANCE_TIMEOUT = 'maintenance_timeout'
_FIXED_REASONS = ('learning_prepare_memory_pressure', PREPARE_BUSY, 'learning_pending_changed',
                  'starting', 'deadline_expired', 'learning_runtime_not_installed',
                  'learning_runtime_not_official', 'learning_runtime_changed', PROFILE_REBIND_REQUIRED,
                  'learning_prepare_lock_unsafe', 'selector_policy_invalid', 'selector_warm_lock_unsafe',
                  'adapter_not_official', 'inference_prepare_failed', 'inference_prepare_unverified',
                  'host_inventory_unavailable', MAINTENANCE_TIMEOUT,
                  'start_refused', 'start_path_invalid', 'start_io_failed', 'start_failed', 'permission_denied')
_SERVICE_CODES = ('starting', 'deadline_expired', 'resource_deferred', 'queue_full',
                  'replacement_deferred', 'model_family_mismatch', 'load_failed',
                  'version_mismatch', 'request_rejected', 'request_changed', 'worker_error')
# The step a run that neither completed nor raised stopped at: reason -> stage.
_INCOMPLETE = {'version_invalid': 'proof', 'prepare_status': 'prepare', 'renewal_refused': 'profile',
               'teacher_enable_pending': 'profile', 'selector_state_missing': 'profile',
               'heal_status': 'heal', 'warm_status': 'warm', 'publish_owner_busy': 'publish',
               'install_changed': 'publish'}


def reason_of(exc, deferred):
    """The fixed reason of a raised end; anything else is named without its text."""
    from memvane.runtime.types import ServiceFailure
    known = _FIXED_REASONS + _SERVICE_CODES
    code = exc.code if isinstance(exc, ServiceFailure) and exc.code in known else str(exc)
    return code if code in known else 'resource_deferred' if deferred else 'maintenance_failed'


def stage_of(exc):
    """The step a raised end stopped in, from its traceback or its own ``phase``."""
    if getattr(exc, 'phase', None) in ('startup', 'warm', 'drain', 'validation'):
        return exc.phase
    names = {'_prepare_namespace': 'prepare', '_activate_profile': 'profile', 'publish_plugin_version': 'publish',
             'ensure_pending': 'proof', 'warm': 'warm', 'heal': 'heal'}
    stage, cursor = 'prepare', exc.__traceback__
    while cursor is not None:
        stage = names.get(cursor.tb_frame.f_code.co_name, stage)  # The innermost named step wins.
        cursor = cursor.tb_next
    return stage


def timing_of(exc):
    from memvane.learning.context_learning.inference_timing import collect
    return collect(exc)


def suppressed_of(row):
    """Waiting skips since the last logged row; None when this request logged none yet."""
    count = row.get(SUPPRESSED) if isinstance(row, dict) else None
    return count if type(count) is int and count >= 0 else None
