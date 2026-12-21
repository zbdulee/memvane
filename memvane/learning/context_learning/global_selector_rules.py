"""Pure scheduling, batching, identity, and display-name rules for the global selector.

No I/O lives here. Internal artifact identity (``cycle_id``, ``artifact_path``,
``artifact_sha256``) never embeds a date string; completion timestamps are stored
as timezone-aware ISO-8601 UTC values and formatted into local-timezone display
names at read time.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import re

SCHEMA = 'memvane-global-selector-v1'
POINTER_NAME = 'active-checkpoint.json'
GLOBAL_POINTER_TOKEN = 'global-active-checkpoint.json'
APPLY_JOURNAL = 'global-apply.json'
APPLY_ARCHIVE = 'global-applications'
APPLY_SCHEMA = 'memvane-global-selector-apply-v1'
from .global_selector_hint import SCHEDULE_NAME  # noqa: E402  (one name for the hook's reader)
DATABASE_NAME = 'global-selector.sqlite3'
WAKE_KIND = 'global-selector'

CHECK_INTERVAL_SECONDS = 3 * 3600
MIN_FRESH_GOLD = 1
MAX_TRAIN_BATCH = 128
# Counted trainer failures block a batch for a day, then it trains again; at the attempt
# limit (training starts over all rearms, as for project jobs) the block is final.
REARM_SECONDS = 86400
ATTEMPT_LIMIT = 30
ATTEMPTS_EXHAUSTED = 'trainer_attempts_exhausted'

OPEN_JOB_STATUSES = ('queued', 'trained', 'deferred', 'deferred_resource', 'deferred_priority',
                     'deferred_recovery', 'retry_failed')


def defer_status(reason, inner=None):
    reasons = {reason, inner}
    if reasons & {'learning_deferred_priority_work', 'learning_deferred_inference', 'inference_busy',
                  'learning_compute_busy', 'global_contributor_busy', 'trainer_failed:learning_yield'}:
        return 'deferred_priority'
    if reasons & {'learning_deferred_resource', 'cpu_pressure', 'os_memory_pressure', 'memory_reserve',
                  'resource_recovery_hysteresis', 'trainer_memory_budget', 'process_group_rss_budget'}:
        return 'deferred_resource'
    return 'deferred_recovery'


def effective_job_status(status, cycle_status, reason):
    if status != 'deferred':return status
    return 'retry_failed' if cycle_status == 'failed' else defer_status(reason)

CYCLE_PREFIX = 'global-'
CYCLE_RE = re.compile(r'global-[a-f0-9]{20}\Z')
SHA_RE = re.compile(r'[a-f0-9]{64}\Z')
APPLY_ID_RE = re.compile(r'[a-f0-9]{32}\Z')
APPLY_PHASES = ('intent', 'prepared', 'pointer_committed', 'rolling_back', 'activated', 'rejected')

POLICY_SUMMARY = {
    'minFreshGold': MIN_FRESH_GOLD,
    'checkIntervalSeconds': CHECK_INTERVAL_SECONDS,
    'idleRequired': True,
}


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def sha256_json(value) -> str:
    return hashlib.sha256(canonical_json(value).encode('utf-8')).hexdigest()


def finite_timestamp(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def format_completed_at(epoch_seconds) -> str:
    """Absolute ISO-8601 UTC timestamp with explicit offset (Python 3.9+ safe)."""
    if not finite_timestamp(epoch_seconds):
        raise ValueError('invalid_completed_at')
    return datetime.fromtimestamp(float(epoch_seconds), tz=timezone.utc).isoformat(timespec='seconds')


def parse_timestamp(value):
    """Parse an ISO-8601 timestamp with timezone or positive epoch into an aware datetime."""
    if finite_timestamp(value):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def local_date_string(completed_at, *, tz=None):
    """YYYY-MM-DD in ``tz`` (or the local system timezone) for an absolute timestamp."""
    parsed = parse_timestamp(completed_at)
    if parsed is None:
        return None
    target_tz = tz if tz is not None else datetime.now().astimezone().tzinfo
    return parsed.astimezone(target_tz).strftime('%Y-%m-%d')


def format_model_display_name(cycle_id, completed_at, *, tz=None):
    """Append the local completion date to a model name without altering artifact identity."""
    if not isinstance(cycle_id, str) or not cycle_id:
        return None
    day = local_date_string(completed_at, tz=tz)
    return f'{cycle_id} ({day})' if day else cycle_id


def case_evidence_key(project_root, request_id, input_sha256, gold_sha256, family) -> str:
    """Stable deduplication and consumption key across projects for one gold case."""
    return sha256_json([str(project_root), str(request_id), str(input_sha256),
                        str(gold_sha256), str(family)])


def job_refs_resumable(family, source_refs, consumed_keys) -> bool:
    """True iff ``select_training_batch`` can still select this exact ref sequence."""
    if not isinstance(family, str) or not family or not source_refs:
        return False
    seen_consumed = False
    fresh_count = 0
    for ref in source_refs:
        if not isinstance(ref, dict):
            return False
        try:
            key = case_evidence_key(
                ref['projectRoot'], ref['requestId'],
                ref['inputSha256'], ref['goldSha256'], family,
            )
        except KeyError:
            return False
        if key in consumed_keys:
            seen_consumed = True
        else:
            if seen_consumed:
                return False
            fresh_count += 1
    return fresh_count > 0


def select_training_batch(cases, consumed_keys, *, minimum=MIN_FRESH_GOLD, maximum=MAX_TRAIN_BATCH,
                          excluded=()):
    """Select fresh + recent-replay cases across projects; None when fresh < minimum.

    ``excluded`` keys (the fresh cases of blocked batches) are skipped as fresh, never replayed.
    """
    if type(minimum) is not int or type(maximum) is not int or not 1 <= minimum <= maximum <= 500:
        raise ValueError('invalid_global_batch_bound')
    consumed = set(consumed_keys)
    skipped = consumed | set(excluded)
    ordered = sorted(cases, key=lambda item: (item['captured_at'], item['project_root'], item['request_id']))
    unique = []
    seen = set()
    for item in ordered:
        key = item['evidence_key']
        if key not in seen:
            seen.add(key)
            unique.append(item)
    fresh = [item for item in unique if item['evidence_key'] not in skipped]
    if len(fresh) < minimum:
        return None
    chosen_fresh = fresh[:maximum]
    replay_slots = maximum - len(chosen_fresh)
    if replay_slots <= 0:
        return chosen_fresh, fresh
    replayable = [item for item in unique if item['evidence_key'] in consumed]
    chosen_replay = replayable[max(0, len(replayable) - replay_slots):]
    return chosen_fresh + chosen_replay, fresh


def schedule_due(schedule, *, now, interval=CHECK_INTERVAL_SECONDS):
    """Return ``(due_now, remaining_seconds)`` for the 3-hour idle/resource cadence."""
    if not finite_timestamp(now) or not finite_timestamp(interval):
        raise ValueError('invalid_schedule_clock')
    if not isinstance(schedule, dict):
        return True, 0.0
    next_check = schedule.get('nextCheckAtEpoch')
    if not finite_timestamp(next_check) or now >= next_check:
        return True, 0.0
    return False, min(float(interval), float(next_check - now))


def _valid_marker(marker) -> bool:
    return (isinstance(marker, dict) and set(marker) == {'schema', 'id'}
            and marker['schema'] == APPLY_SCHEMA
            and isinstance(marker['id'], str) and APPLY_ID_RE.fullmatch(marker['id']) is not None)


def _valid_projects(projects) -> bool:
    return (isinstance(projects, list) and len(projects) >= 1
            and all(isinstance(item, str) and item.startswith('/') for item in projects))


def _valid_hashes(pointer) -> bool:
    for key in ('artifact_sha256', 'model_identity_sha256', 'base_artifact_sha256'):
        value = pointer.get(key)
        if not isinstance(value, str) or SHA_RE.fullmatch(value) is None:
            return False
    return True


def _valid_identity_fields(pointer) -> bool:
    cycle = pointer.get('cycle_id')
    path = pointer.get('artifact_path')
    view = pointer.get('model_input_view')
    return (pointer.get('schema_version') == 1
            and pointer.get('schema') == SCHEMA
            and pointer.get('scope') == 'global'
            and isinstance(cycle, str) and CYCLE_RE.fullmatch(cycle) is not None
            and isinstance(path, str) and path.startswith('/')
            and isinstance(view, str) and bool(view))


def valid_pointer(pointer) -> bool:
    """Validate an account-global active checkpoint pointer."""
    if not isinstance(pointer, dict):
        return False
    return (_valid_identity_fields(pointer)
            and _valid_hashes(pointer)
            and parse_timestamp(pointer.get('completed_at')) is not None
            and finite_timestamp(pointer.get('completed_at_epoch'))
            and _valid_projects(pointer.get('contributing_projects'))
            and type(pointer.get('case_count')) is int and pointer['case_count'] >= 1
            and _valid_marker(pointer.get('application')))


def valid_apply_journal(row) -> bool:
    """Validate a global selector atomic switch journal record."""
    if not isinstance(row, dict):
        return False
    return (row.get('schema') == APPLY_SCHEMA
            and isinstance(row.get('apply_id'), str) and APPLY_ID_RE.fullmatch(row['apply_id']) is not None
            and isinstance(row.get('cycle_id'), str) and CYCLE_RE.fullmatch(row['cycle_id']) is not None
            and row.get('phase') in APPLY_PHASES
            and valid_pointer(row.get('new_pointer')))


def pointer_summary(pointer, *, tz=None):
    """Read-only summary for inspection/UI with absolute timestamp and local display name."""
    if not valid_pointer(pointer):
        return None
    completed_at = pointer['completed_at']
    cycle_id = pointer['cycle_id']
    return {
        'scope': 'global',
        'cycle_id': cycle_id,
        'artifact_sha256': pointer['artifact_sha256'],
        'schema_version': pointer['schema_version'],
        'model_input_view': pointer['model_input_view'],
        'completedAt': completed_at,
        'completedDate': local_date_string(completed_at, tz=tz),
        'displayName': format_model_display_name(cycle_id, completed_at, tz=tz),
        'contributingProjects': list(pointer['contributing_projects']),
        'caseCount': pointer['case_count'],
    }
