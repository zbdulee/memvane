"""Hand a project's new gold to the account-global Selector: a scan due once per input generation."""
import os
import sqlite3
import time

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.runtime.types import WakeRetry

from . import global_selector as owner
from . import global_selector_read as read
from . import global_selector_rules as rules
from . import global_selector_wake as wake
from .global_selector_recovery import select_unblocked


def _arm_schedule_timer(queue):
    if queue is not None:
        return
    from memvane.runtime.api import hook_wake
    try:
        hook_wake(recover=True)
    except (OSError, ResourceDeferred, ValueError, sqlite3.Error):
        pass  # The committed due is also visible to the resident and hook recovery checks.


def schedule_if_needed(*, home=None, now=None, queue=None):
    """Publish fresh gold's scan due once per input generation (family and fresh evidence keys);
    offer the wake at once when it is due. The same generation again writes and offers nothing."""
    now = time.time() if now is None else float(now)
    groot = owner.global_root(home, create=False)
    family = owner._target_family(groot, strict=True) if os.path.lexists(groot) else None
    waiting = set()
    projects = owner.eligible_projects(home=home, target_family=family, strict=True, pending_renewals=waiting)
    if not projects:
        if waiting:raise read.NamespaceRenewalPending('global_inventory_unverified')  # The pass owns the wait.
        return {'status': 'no_eligible_projects', 'freshGold': 0}
    cases = owner.collect_gold_cases(projects, strict=True)
    consumed = owner._consumed_keys(groot) if os.path.lexists(groot) else set()
    selected = select_unblocked(groot, projects[0], cases, consumed)
    if selected is None:
        if waiting:raise read.NamespaceRenewalPending('global_inventory_unverified')
        return {'status': 'no_new_gold', 'totalGold': len(cases), 'freshGold': 0}
    _batch, fresh = selected
    generation = rules.sha256_json([projects[0]['family'], sorted(item['evidence_key'] for item in fresh)])
    groot = owner.global_root(home, create=True)
    schedule = owner._read_schedule(groot, strict=True)
    if (schedule or {}).get('inputDigest') == generation:
        return {'status': 'scheduled', 'freshGold': len(fresh), 'input': 'unchanged'}
    due, remaining = rules.schedule_due(schedule, now=now)
    delay = 0.0 if due else remaining
    scheduled = {'status': 'scheduled', 'freshGold': len(fresh), 'delaySeconds': delay,
                 'nextCheckAt': rules.format_completed_at(now + delay)}
    if not due:
        snapshot = owner._write_schedule(groot, next_check=now + delay, input_digest=generation)
        owner._diagnose_schedule(groot, snapshot, phase='handoff', outcome='scheduled')
        _arm_schedule_timer(queue)
        return scheduled
    owner._write_schedule(groot, next_check=now)
    receipt = wake.offer(groot, queue=queue)
    # The due and its input generation survive even a dropped queue offer.
    snapshot = owner._write_schedule(groot, input_digest=generation)
    if not wake.registered(receipt):
        wake.settle_pass(groot, now, family=family, registration=True)
        _arm_schedule_timer(queue)
        reason = 'global_wake_registration_pending'
        owner._diagnose_schedule(groot, snapshot, phase='handoff', outcome='scheduled', reason=reason)
        return {**scheduled, 'reason': reason}
    owner._diagnose_schedule(groot, snapshot, phase='handoff', outcome='scheduled')
    return {**scheduled, 'wake': receipt}


def handoff_from_project(root, project, *, home=None, now=None, queue=None):
    """Project worker handoff for default-teacher projects after teacher gold commit."""
    del root, project
    now, unread = time.time() if now is None else float(now), True
    try:
        scheduled = schedule_if_needed(home=home, now=now, queue=queue)
    except ResourceDeferred as exc:
        unread = not isinstance(exc, read.NamespaceRenewalPending)
        scheduled = {'status': 'deferred_resource', 'reason': str(exc), 'retryInSeconds': WakeRetry.from_resource(exc).delay}
    except (OSError, sqlite3.Error):
        scheduled = {'status': 'deferred_resource', 'reason': 'global_state_unavailable'}
    if scheduled['status'] == 'deferred_resource':
        try:
            snapshot = owner._write_schedule(owner.global_root(home, create=True), next_check=now)
            if unread:wake.release_scan(owner.global_root(home), wake.RENEWAL)  # Gold nobody could name may be new.
        except (ResourceDeferred, OSError, sqlite3.Error, ValueError):
            # No durable owner took over, so the project worker retains its wake.
            return {'status': 'deferred_resource', 'global': scheduled}
        _arm_schedule_timer(queue)
        owner._diagnose_schedule(owner.global_root(home), snapshot, phase='handoff', outcome='scheduled',
                                 reason=scheduled.get('reason'))
        scheduled = {**scheduled, 'status': 'scheduled', 'scheduleSeq': snapshot['scheduleSeq'],
                     'nextCheckAt': rules.format_completed_at(snapshot['nextCheckAtEpoch'])}
    if scheduled['status'] == 'scheduled':
        return {'status': 'global_selector_scheduled', 'global': scheduled}
    if scheduled['status'] in ('no_new_gold', 'no_eligible_projects'):
        return {'status': 'global_selector_idle', 'global': scheduled}
    return {'status': scheduled['status'], 'global': scheduled}
