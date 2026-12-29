"""Atomic activation, load verification, crash recovery, and read checks for the global selector."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import time

from memvane.kernel.atomic_rename import private_state
from memvane.runtime.api import coordination_lock as _lock

from . import global_selector_rules as rules
from . import resident
from .dataset import read_private_json
from .local_cycle import ResourceDeferred, _atomic_json, _hash, _safe_file
from .training_cursor import _sync

TRANSIENT_STATUSES = frozenset((
    'resource_deferred', 'replacement_deferred', 'busy', 'deadline_expired',
    'queue_full', 'starting', 'start_refused', 'start_path_invalid',
    'start_io_failed', 'start_failed',
))
FAILURE_LIMIT = 5


def put_private(path, value):
    path = Path(path)
    if any(part.is_symlink() for part in path.parents):
        raise ValueError('global_apply_unsafe_path')
    if path.exists() or path.is_symlink():
        _safe_file(path)
    _atomic_json(path, value)
    _sync(path.parent)


def read_pointer(groot):
    path = Path(groot) / rules.POINTER_NAME
    if not os.path.lexists(path):
        return None
    pointer = read_private_json(_safe_file(path))
    if not rules.valid_pointer(pointer):
        raise ValueError('global_pointer_invalid')
    return pointer


def read_journal(groot):
    path = Path(groot) / rules.APPLY_JOURNAL
    if not os.path.lexists(path):
        return None
    row = read_private_json(_safe_file(path))
    if not rules.valid_apply_journal(row):
        raise ValueError('global_apply_journal_invalid')
    return row


def _archive(groot, row):
    folder = Path(groot) / rules.APPLY_ARCHIVE
    if not folder.exists():
        folder.mkdir(mode=0o700)
    private_state(folder)
    path = folder / (row['apply_id'] + '.json')
    if os.path.lexists(path):
        if read_private_json(_safe_file(path)) != row:
            raise ValueError('global_apply_archive_changed')
        return
    put_private(path, row)


def _artifact_in_global_cycles(groot, cycle_id, artifact_path, expected_sha):
    groot = Path(groot).resolve(strict=True)
    expected = groot / 'cycles' / cycle_id / 'candidate.artifact'
    if str(expected) != artifact_path:
        raise ValueError('global_pointer_artifact_path_invalid')
    if any(part.is_symlink() for part in expected.parents):
        raise ValueError('global_pointer_unsafe_path')
    artifact = _safe_file(expected)
    if _hash(artifact) != expected_sha:
        raise ValueError('global_artifact_changed')
    return artifact


def _validate_activated_pointer(groot, pointer):
    apply_id = pointer['application']['id']
    row = read_journal(groot)
    if row is None or row['apply_id'] != apply_id:
        archived = groot / rules.APPLY_ARCHIVE / (apply_id + '.json')
        if not os.path.lexists(archived):
            raise ValueError('global_activation_pending')
        row = read_private_json(_safe_file(archived))
    if (not rules.valid_apply_journal(row) or row['phase'] != 'activated'
            or row['new_pointer'] != pointer):
        raise ValueError('global_activation_pending')
    _artifact_in_global_cycles(groot, pointer['cycle_id'],
                               pointer['artifact_path'], pointer['artifact_sha256'])
    return pointer


def readable(groot):
    """Return the validated, activated global active pointer, or None when absent.

    While a replacement switch is pending activation, continues serving the
    validated incumbent ``old_pointer`` so an activation fault never takes the
    existing global model offline.
    """
    groot = Path(groot)
    if not os.path.lexists(groot):
        return None
    groot = private_state(groot)
    pointer = read_pointer(groot)
    if pointer is None:
        return None
    row = read_journal(groot)
    if (row is not None and row['phase'] not in ('activated', 'rejected')
            and row['new_pointer'] == pointer):
        incumbent = row.get('old_pointer')
        if isinstance(incumbent, dict):
            return _validate_activated_pointer(groot, incumbent)
        raise ValueError('global_activation_pending')
    return _validate_activated_pointer(groot, pointer)


def read_request_pointer(state, pointer_name):
    """Resolve the active pointer for an inference request (project, experimental, or global)."""
    from memvane.runtime.types import ServiceFailure
    if pointer_name == rules.GLOBAL_POINTER_TOKEN:
        from . import global_selector
        from .learning_profile import NAME
        profile = read_private_json(Path(state) / NAME)['proposal']
        active = global_selector.active_for_project(state, None, Path(profile['projectRoot']))
        if not isinstance(active, dict):
            raise ServiceFailure('request_changed')
        return active
    active = read_private_json(Path(state) / pointer_name)
    if pointer_name == 'active-checkpoint.json' and active.get('application') is not None:
        from .learning_profile import NAME, selection_enabled
        profile = read_private_json(Path(state) / NAME)['proposal']
        if not selection_enabled(state, Path(profile['projectRoot'])):
            raise ServiceFailure('request_changed')
    return active


def _check_apply_envelope_shape(envelope, service):
    from memvane.runtime.types import ServiceFailure
    expected = {'command', 'schema', 'signature', 'state_dir', 'global_dir',
                'namespace', 'apply_id', 'queued_at_epoch', 'deadline_epoch'}
    if (set(envelope) != expected
            or envelope['command'] not in ('global_apply_prepare', 'global_apply_activate')
            or envelope['schema'] != service.PROTOCOL
            or envelope['signature'] != service._signature()):
        raise ServiceFailure('request_rejected')


def _load_apply_record(envelope, groot, service):
    from memvane.runtime.types import ServiceFailure
    if Path(envelope['global_dir']) != groot or envelope['namespace'] != service.namespace(groot):
        raise ServiceFailure('request_rejected')
    record = read_journal(groot)
    if record is None or record['apply_id'] != envelope['apply_id'] or record['global_root'] != str(groot):
        raise ServiceFailure('request_changed')
    if _rollback_needed(groot, record):
        raise ServiceFailure('request_changed')
    new_ptr = record['new_pointer']
    if (envelope['command'] == 'global_apply_activate'
            and (record['phase'] != 'pointer_committed' or read_pointer(groot) != new_ptr)):
        raise ServiceFailure('request_changed')
    _artifact_in_global_cycles(groot, record['cycle_id'], new_ptr['artifact_path'], new_ptr['artifact_sha256'])
    return record


def validate_global_apply_envelope(envelope, *, service, identity_cache):
    """Validate a resident ``global_apply_prepare`` / ``global_apply_activate`` envelope."""
    import sys
    from memvane.runtime.types import ServiceFailure
    from . import global_selector
    from .contracts import digest
    from .store import canonical
    _check_apply_envelope_shape(envelope, service)
    deadline, _ = resident._request_window(envelope, now_epoch=time.time(), now_monotonic=time.monotonic())
    state = Path(envelope['state_dir'])
    groot = global_selector.global_root(create=False)
    record = _load_apply_record(envelope, groot, service)
    new_ptr = record['new_pointer']
    _, live = service._policy(state, 'active-checkpoint.json', deadline=deadline)
    argv = live['trainerArgv']
    if argv[0] != sys.executable:
        raise ServiceFailure('model_family_mismatch')
    verified = identity_cache.verify(state, argv, new_ptr['model_input_view'])
    if verified['base_model_sha256'] != new_ptr['model_identity_sha256']:
        raise ServiceFailure('model_family_mismatch')
    case = {'request_id': 'global-apply-synthetic', 'prompt': 'What is the synthetic Cobalt marker?',
            'candidates': [{'id': 'synthetic/cobalt', 'revision_sha256': '0' * 64,
                            'input_text': 'Synthetic Cobalt marker is COBALT-271.',
                            'input_kind': 'full_compact_wiki_body'}]}
    case['input_sha256'] = digest(canonical(case))
    family = (verified['runtime_identity_sha256'], verified['base_model_sha256'], new_ptr['model_input_view'])
    old_ptr = record.get('old_pointer')
    old_sha = old_ptr['artifact_sha256'] if isinstance(old_ptr, dict) else new_ptr['base_artifact_sha256']
    return {
        'namespace': service.namespace(groot), 'family': family,
        'generation': (*family, new_ptr['artifact_sha256']),
        'expected_old': (*family, old_sha), 'apply_id': record['apply_id'],
        'policy': live, 'deadline': deadline, 'model_dir': argv[2],
        'request': {'schema_version': 1, 'artifact_path': new_ptr['artifact_path'],
                    'model_input_view': new_ptr['model_input_view'], 'cases': [case]},
    }


def handle_apply_command(engine, coordinator, validator, envelope, conn, deadline):
    """Execute resident ``apply_*`` or ``global_apply_*`` under the nonblocking compute gate."""
    from memvane.runtime.types import ServiceFailure
    is_prepare = envelope['command'] in ('apply_prepare', 'global_apply_prepare')
    reload_pending = engine.pending is None or time.monotonic() >= engine.pending[-1]
    if (is_prepare or reload_pending) and coordinator.demand():
        raise ServiceFailure('resource_deferred')
    try:
        with coordinator.inference_compute(None):
            job = validator(envelope)
            token = engine.prepare(
                job, cancelled=lambda: resident._cancelled(conn, deadline),
                revalidate=lambda: validator(envelope),
            )
            if not is_prepare:
                job = validator(envelope)
                engine.activate(token, job)
            return {'status': 'prepared' if is_prepare else 'activated',
                    'token': token, 'generation': job['generation'][-1]}
    except ResourceDeferred:
        raise ServiceFailure('resource_deferred') from None


def service_load_verifier(groot, policy, reference_state):
    """Verify load + synthetic forward and activate via the per-user inference service."""
    def exchange(command, row, _policy=policy):
        import socket
        from . import inference_service as service
        deadline = time.monotonic() + 30
        address = service.service_root(create=True)
        try:
            try:
                service._ensure(address, _policy['trainerArgv'][0], deadline)
            except service.ServiceFailure as exc:
                if exc.code == 'permission_denied':
                    raise ResourceDeferred('global_apply_permission_denied') from exc
                raise
            envelope = {
                'command': 'global_apply_' + command,
                'schema': service.PROTOCOL,
                'signature': service._signature(),
                'state_dir': str(reference_state),
                'global_dir': str(groot),
                'namespace': service.namespace(groot),
                'apply_id': row['apply_id'],
                'queued_at_epoch': time.time(),
                'deadline_epoch': time.time() + max(0.0, deadline - time.monotonic()),
            }
            answer = service._exchange(address, envelope, deadline)
        except socket.timeout as exc:
            raise ResourceDeferred('global_apply_deadline_expired') from exc
        except service.ServiceFailure as exc:
            if exc.code in TRANSIENT_STATUSES:
                raise ResourceDeferred('global_apply_' + exc.code) from exc
            return {'status': exc.code}
        if isinstance(answer, dict) and answer.get('status') in TRANSIENT_STATUSES:
            raise ResourceDeferred('global_apply_' + answer['status'])
        return answer if isinstance(answer, dict) else {'status': 'other'}
    return exchange


def _build_pointer(groot, *, cycle_id, artifact_path, artifact_sha, policy,
                   model_sha, base_sha, contributing_projects, case_count,
                   completed_epoch, old_pointer, apply_id):
    previous = None
    if old_pointer is not None:
        previous = {
            'cycle_id': old_pointer['cycle_id'],
            'artifact_path': old_pointer['artifact_path'],
            'artifact_sha256': old_pointer['artifact_sha256'],
            'completed_at': old_pointer.get('completed_at'),
        }
    return {
        'schema_version': 1,
        'schema': rules.SCHEMA,
        'scope': 'global',
        'cycle_id': cycle_id,
        'artifact_path': str(artifact_path),
        'artifact_sha256': artifact_sha,
        'base_artifact_path': str(policy['baseArtifact']),
        'base_artifact_sha256': base_sha,
        'model_input_view': policy['modelInputView'],
        'model_identity_sha256': model_sha,
        'completed_at': rules.format_completed_at(completed_epoch),
        'completed_at_epoch': float(completed_epoch),
        'contributing_projects': sorted(set(contributing_projects)),
        'case_count': int(case_count),
        'application': {'schema': rules.APPLY_SCHEMA, 'id': apply_id},
        **({'previous': previous} if previous is not None else {}),
    }


def _build_journal(groot, *, cycle_id, artifact_path, artifact_sha, policy,
                   model_sha, base_sha, contributing_projects, source_refs,
                   completed_epoch, old_pointer, reference_state):
    apply_id = rules.sha256_json([
        str(groot), cycle_id, artifact_sha, model_sha,
        sorted(set(contributing_projects)), completed_epoch,
        old_pointer['artifact_sha256'] if old_pointer else 'base',
    ])[:32]
    new_pointer = _build_pointer(
        groot, cycle_id=cycle_id, artifact_path=artifact_path,
        artifact_sha=artifact_sha, policy=policy, model_sha=model_sha,
        base_sha=base_sha, contributing_projects=contributing_projects,
        case_count=len(source_refs), completed_epoch=completed_epoch,
        old_pointer=old_pointer, apply_id=apply_id,
    )
    return {
        'schema': rules.APPLY_SCHEMA,
        'apply_id': apply_id,
        'cycle_id': cycle_id,
        'global_root': str(groot),
        'reference_state': str(reference_state),
        'old_pointer': old_pointer,
        'new_pointer': new_pointer,
        'contributing_projects': sorted(set(contributing_projects)),
        'source_refs': list(source_refs),
        'phase': 'intent',
        'token': None,
        'failures': 0,
        'reason': None,
    }


def _failure_code(exc):
    text = str(exc)
    if text and text.replace('_', '').isalnum() and text.islower() and len(text) <= 80:
        return text
    if isinstance(exc, OSError):
        return 'global_apply_io_error'
    return 'global_apply_error'


def _reject_before_commit(groot, row, reason):
    row['phase'] = 'rejected'
    row['reason'] = reason
    put_private(Path(groot) / rules.APPLY_JOURNAL, row)
    _archive(groot, row)
    return {'status': 'apply_blocked', 'reason': reason, 'cycle_id': row['cycle_id']}


def _restore_incumbent_and_reject(groot, row, reason):
    if row['phase'] != 'rolling_back':
        row.update(phase='rolling_back', reason=str(reason)[:80])
        # The rollback decision must be durable before the incumbent is restored.
        put_private(groot / rules.APPLY_JOURNAL, row)
    return _complete_rollback(groot, row)


def _complete_rollback(groot, row):
    incumbent = row.get('old_pointer')
    current = read_pointer(groot)
    if current != incumbent:
        if current != row['new_pointer'] or (incumbent is not None and not rules.valid_pointer(incumbent)):
            raise ResourceDeferred('global_rollback_pointer_changed')
        pointer_path = groot / rules.POINTER_NAME
        if incumbent is None:
            pointer_path.unlink()
        else:
            put_private(pointer_path, incumbent)
    result = _reject_before_commit(groot, row, row['reason'])
    return {
        **result,
        'failures': int(row.get('failures') or 0),
        'activationPending': False,
    }


def _finish_committed(groot, row, policy, verifier, *, fault, on_activated,
                      commit_with_contributors=None):
    """Resume or complete activation once the new global pointer is on disk."""
    path = Path(groot) / rules.APPLY_JOURNAL
    _artifact_in_global_cycles(groot, row['cycle_id'],
                               row['new_pointer']['artifact_path'],
                               row['new_pointer']['artifact_sha256'])
    if row['phase'] != 'pointer_committed':
        row['phase'] = 'pointer_committed'
        row['failures'] = 0
        put_private(path, row)
        fault('pointer_committed')
    prep = verifier('prepare', row, policy)
    if prep.get('status') != 'prepared' or not isinstance(prep.get('token'), str):
        return _record_post_commit_failure(groot, row, prep.get('status') or 'load_failed')
    row['token'] = prep['token']
    put_private(path, row)
    act = verifier('activate', row, policy)
    fault('service_activated')
    if act.get('status') != 'activated' or act.get('token') != row['token']:
        return _record_post_commit_failure(groot, row, act.get('status') or 'apply_activation_failed')

    def publish_activated():
        row['phase'] = 'activated'
        row['reason'] = None
        put_private(path, row)
        _archive(groot, row)

    if commit_with_contributors is not None:
        try:
            commit_with_contributors(publish_activated)
        except ResourceDeferred:
            raise
        except ValueError as exc:
            return _restore_incumbent_and_reject(groot, row, _failure_code(exc))
    else:
        publish_activated()
    fault('activated')
    if on_activated is not None:
        on_activated(row)
    summary = rules.pointer_summary(row['new_pointer'])
    return {
        'status': 'applied',
        'cycle_id': row['cycle_id'],
        'artifactSha256': row['new_pointer']['artifact_sha256'],
        'completedAt': summary['completedAt'],
        'completedDate': summary['completedDate'],
        'displayName': summary['displayName'],
        'contributingProjects': summary['contributingProjects'],
        'caseCount': summary['caseCount'],
    }


def _record_post_commit_failure(groot, row, reason):
    row['failures'] = int(row.get('failures') or 0) + 1
    row['reason'] = str(reason)[:80]
    # Preserve the counted failure even if the subsequent rollback phase write is interrupted.
    put_private(Path(groot) / rules.APPLY_JOURNAL, row)
    if _failure_limit_reached(row):
        return _restore_incumbent_and_reject(groot, row, row['reason'])
    return {
        'status': 'apply_deferred',
        'reason': row['reason'],
        'cycle_id': row['cycle_id'],
        'failures': row['failures'],
        'activationPending': True,
    }


def _failure_limit_reached(row):
    failures = row.get('failures')
    return type(failures) is int and failures >= FAILURE_LIMIT


def _rollback_needed(groot, row):
    if row['phase'] == 'rolling_back':
        return True
    if row['phase'] != 'pointer_committed':
        return False
    # A previously committed candidate with the incumbent on disk is an interrupted restore.
    return _failure_limit_reached(row) or read_pointer(groot) == row.get('old_pointer')


def resume_rollback(groot, apply_id):
    """Finish a persisted restoration or a rejection whose ledger still needs settlement."""
    fd = _lock(groot / 'global-apply.lock')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'apply_deferred', 'reason': 'apply_busy'}
        row = read_journal(groot)
        if row is None or row['apply_id'] != apply_id:
            raise ResourceDeferred('global_apply_journal_changed')
        if row['phase'] == 'rejected':
            _archive(groot, row)
            return {'status': 'apply_blocked', 'reason': row['reason'], 'cycle_id': row['cycle_id']}
        if _rollback_needed(groot, row):
            return _restore_incumbent_and_reject(groot, row, row.get('reason') or 'global_contributor_revoked')
        return None
    finally:
        os.close(fd)


def abandon_pending(groot, *, reason='global_contributor_revoked'):
    """Clean up a pending apply journal when no eligible contributors remain."""
    groot = private_state(Path(groot))
    fd = _lock(groot / 'global-apply.lock')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'apply_deferred', 'reason': 'apply_busy'}
        row = read_journal(groot)
        if row is None or row['phase'] in ('activated', 'rejected'):
            return None
        if _rollback_needed(groot, row):
            return _restore_incumbent_and_reject(groot, row, row.get('reason') or reason)
        current = read_pointer(groot)
        if current == row['new_pointer']:
            return _restore_incumbent_and_reject(groot, row, reason)
        return _reject_before_commit(groot, row, reason)
    finally:
        os.close(fd)


def resume_committed(groot, policy, *, verifier=None, fault=lambda _: None, on_activated=None,
                     commit_with_contributors=None):
    """Complete a crash-interrupted switch whose pointer was already written, else None."""
    groot = private_state(Path(groot))
    fd = _lock(groot / 'global-apply.lock')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'apply_deferred', 'reason': 'apply_busy'}
        row = read_journal(groot)
        if row is None or row['phase'] in ('activated', 'rejected'):
            return None
        if _rollback_needed(groot, row):
            return _restore_incumbent_and_reject(groot, row, row.get('reason') or 'global_contributor_revoked')
        current = read_pointer(groot)
        if current != row['new_pointer']:
            return None
        chosen = verifier or service_load_verifier(groot, policy, Path(row['reference_state']))
        try:
            return _finish_committed(
                groot, row, policy, chosen, fault=fault, on_activated=on_activated,
                commit_with_contributors=commit_with_contributors,
            )
        except ResourceDeferred as exc:
            return {'status': 'apply_deferred', 'reason': _failure_code(exc), 'cycle_id': row['cycle_id']}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if row['phase'] in ('rolling_back', 'rejected') or _failure_limit_reached(row):
                raise
            return _record_post_commit_failure(groot, row, _failure_code(exc))
    finally:
        os.close(fd)


def _reconcile_prior_journal(groot, chosen, policy, *, fault, on_activated, commit_with_contributors=None):
    existing = read_journal(groot)
    current = read_pointer(groot)
    if existing is None:
        return current, None
    if existing['phase'] in ('activated', 'rejected'):
        _archive(groot, existing)
        return current, None
    if _rollback_needed(groot, existing):
        return current, _restore_incumbent_and_reject(groot, existing,
                                                     existing.get('reason') or 'global_contributor_revoked')
    if current == existing['new_pointer']:
        return current, _finish_committed(
            groot, existing, policy, chosen, fault=fault, on_activated=on_activated,
            commit_with_contributors=commit_with_contributors,
        )
    return current, None


def _prepare_and_commit(groot, row, *, cycle_id, artifact_path, artifact_sha, policy,
                        chosen, verify_contributors, commit_with_contributors, fault, on_activated):
    journal_path = groot / rules.APPLY_JOURNAL
    put_private(journal_path, row)
    fault('intent')
    prep = chosen('prepare', row, policy)
    fault('service_prepared')
    if prep.get('status') != 'prepared' or not isinstance(prep.get('token'), str):
        return _reject_before_commit(groot, row, str(prep.get('status') or 'load_failed')[:80])
    row['token'] = prep['token']
    row['phase'] = 'prepared'
    put_private(journal_path, row)
    fault('prepared')
    cas_conflict = False

    def commit_pointer():
        nonlocal cas_conflict
        _artifact_in_global_cycles(groot, cycle_id, str(artifact_path), artifact_sha)
        if read_pointer(groot) != row['old_pointer']:
            cas_conflict = True
            return
        put_private(groot / rules.POINTER_NAME, row['new_pointer'])

    if commit_with_contributors is not None:
        commit_with_contributors(commit_pointer)
    else:
        verify_contributors()
        commit_pointer()
    if cas_conflict:
        return _reject_before_commit(groot, row, 'global_pointer_cas_conflict')
    fault('pointer_written')
    return _finish_committed(
        groot, row, policy, chosen, fault=fault, on_activated=on_activated,
        commit_with_contributors=commit_with_contributors,
    )


def apply_candidate(groot, *, cycle_id, artifact_path, artifact_sha, policy,
                    model_sha, base_sha, contributing_projects, source_refs,
                    reference_state, verify_contributors, commit_with_contributors=None,
                    completed_epoch=None, verifier=None, fault=lambda _: None, on_activated=None):
    """Verify contributors, verify artifact load, then atomically swap the global pointer."""
    groot = private_state(Path(groot))
    completed_epoch = time.time() if completed_epoch is None else float(completed_epoch)
    fd = _lock(groot / 'global-apply.lock')
    row = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'apply_deferred', 'reason': 'apply_busy', 'cycle_id': cycle_id}
        chosen = verifier or service_load_verifier(groot, policy, Path(reference_state))
        current, resumed = _reconcile_prior_journal(
            groot, chosen, policy, fault=fault, on_activated=on_activated,
            commit_with_contributors=commit_with_contributors,
        )
        if resumed is not None:
            return resumed
        _artifact_in_global_cycles(groot, cycle_id, str(artifact_path), artifact_sha)
        verify_contributors()
        row = _build_journal(
            groot, cycle_id=cycle_id, artifact_path=artifact_path, artifact_sha=artifact_sha,
            policy=policy, model_sha=model_sha, base_sha=base_sha,
            contributing_projects=contributing_projects, source_refs=source_refs,
            completed_epoch=completed_epoch, old_pointer=current, reference_state=reference_state,
        )
        return _prepare_and_commit(
            groot, row, cycle_id=cycle_id, artifact_path=artifact_path, artifact_sha=artifact_sha,
            policy=policy, chosen=chosen, verify_contributors=verify_contributors,
            commit_with_contributors=commit_with_contributors, fault=fault, on_activated=on_activated,
        )
    except ResourceDeferred as exc:
        return {'status': 'apply_deferred', 'reason': _failure_code(exc), 'cycle_id': cycle_id}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if row is not None and (row['phase'] in ('rolling_back', 'rejected') or _failure_limit_reached(row)):
            raise
        reason = _failure_code(exc)
        if row is not None and row['phase'] not in ('activated', 'rejected'):
            if read_pointer(groot) == row['new_pointer']:
                return _record_post_commit_failure(groot, row, reason)
            return _reject_before_commit(groot, row, reason)
        return {'status': 'apply_blocked', 'reason': reason, 'cycle_id': cycle_id}
    finally:
        os.close(fd)


def read_schedule(groot: Path, *, strict=False):
    path = Path(groot) / rules.SCHEDULE_NAME
    if not os.path.lexists(path):
        return None
    try:
        value = read_private_json(_safe_file(path))
        if not isinstance(value, dict):raise ValueError('global_schedule_invalid')
        if strict and (type(value.get('scheduleSeq', 0)) is not int or value.get('scheduleSeq', 0) < 0):
            raise ValueError('global_schedule_sequence_invalid')
        return value
    except (OSError, ValueError):
        if strict:raise
        return None


def write_schedule(groot: Path, *, last_check=None, next_check=None, last_trained=None,
                   pending=True, complete_scan_seq=None, scan_due=None, input_digest=None,
                   defer_inventory=False):
    """Publish an obligation or settle a scan without clearing a newer obligation.

    ``inputDigest`` is the last fresh-gold generation a handoff published; every write keeps it.
    """
    fd = _lock(groot / 'global-schedule.lock')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ResourceDeferred('global_schedule_busy') from exc
        current = read_schedule(groot, strict=True) or {}
        seq = current.get('scheduleSeq', 0)
        if complete_scan_seq is not None and complete_scan_seq != seq:
            return None  # Superseded scan, no write.
        due = current.get('nextCheckAtEpoch')
        if defer_inventory and current.get('reconcilePending') is True and rules.finite_timestamp(due) and due <= next_check:
            return current  # The timer already owns this inventory retry.
        if complete_scan_seq is not None:
            due = scan_due  # Only a matched scan can clear or replace its obligation.
        elif next_check is not None:
            due = min(next_check, due) if rules.finite_timestamp(due) else next_check
        updated = {
            'schema': rules.SCHEMA,
            'checkIntervalSeconds': rules.CHECK_INTERVAL_SECONDS,
            'lastCheckAtEpoch': last_check if last_check is not None else current.get('lastCheckAtEpoch'),
            'nextCheckAtEpoch': due,
            'lastTrainedAtEpoch': last_trained if last_trained is not None else current.get('lastTrainedAtEpoch'),
            'reconcilePending': pending,
            'scheduleSeq': seq + 1,
        }
        digest = input_digest if input_digest is not None else current.get('inputDigest')
        if digest is not None:
            updated['inputDigest'] = digest
        _atomic_json(Path(groot) / rules.SCHEDULE_NAME, updated)
        return updated  # Committed snapshot.
    finally:
        os.close(fd)


def inspect_global_state(groot: Path, *, tz=None):
    """Read-only inspection of the account-global selector; never writes or raises."""
    from . import global_selector_read
    return global_selector_read.inspect_global_state(groot, tz=tz)
