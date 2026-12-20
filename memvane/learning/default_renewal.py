"""CAS publication/recovery of default enrollment bindings, with a consumer fence."""
import base64
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path

from memvane.learning import default_renewal_plan as planning
from memvane.learning import default_enrollment as enrollment, project_learning_setup as setup
from memvane.learning.context_learning import learning_profile as profile
from memvane.learning.context_learning.dataset import read_private_json
from memvane.learning.context_learning.inference_identity import file_sha
from memvane.learning.context_learning.training_cursor import _sync
from memvane.learning.project_learning_recovery import _recovery_read, _restore_bytes
from memvane.kernel.memvane_version import version_key
from memvane.runtime.api import coordination_lock
from memvane.settings.api import settings_lock

SCHEMA = 'memvane-default-renewal-v1'
MIXED_STATE = 'renewal_mixed_state'


def _read_targets(root):
    return {name: _recovery_read(root/name) for name in planning.TARGETS}


def _decode(raws):
    return {name: json.loads(raw) for name, raw in raws.items()}


def _pack(raws):
    return {name: {'sha256': planning.sha(raw), 'bytes': base64.b64encode(raw).decode('ascii')}
            for name, raw in raws.items()}


def _unpack(value):
    if not isinstance(value, dict) or set(value) != set(planning.TARGETS):
        raise ValueError('renewal_intent_invalid')
    result = {}
    for name, row in value.items():
        if not isinstance(row, dict) or set(row) != {'sha256', 'bytes'}:
            raise ValueError('renewal_intent_invalid')
        raw = base64.b64decode(row['bytes'], validate=True)
        if planning.sha(raw) != row['sha256']:
            raise ValueError('renewal_intent_invalid')
        result[name] = raw
    return result


def _chain(project, root, install_id, intent, *, restoring=False):
    """``(old, new)`` of a valid intent whose owner, scope and targets still hold.

    ``restoring`` (bringing ``old`` back) does not need the settings file the
    intent saw: the new pair is never published after the file changed, and
    the old pair is restored under the same owner, scope and target CAS.
    """
    if (not isinstance(intent, dict) or set(intent) != {
            'schema', 'phase', 'projectRoot', 'namespaceRoot', 'installId', 'host', 'hostVersion',
            'settingsSha256', 'setupSha256', 'old', 'new'}
            or intent['schema'] != SCHEMA or intent['phase'] not in ('intent', 'rolling_back')
            or intent['projectRoot'] != str(project) or intent['namespaceRoot'] != str(root)
            or intent['installId'] != install_id or intent['host'] not in ('claude', 'codex')
            or version_key(intent['hostVersion']) is None):
        raise ValueError('renewal_intent_invalid')
    if ((not restoring and file_sha(setup._project_settings(project)) != intent['settingsSha256'])
            or file_sha(root/setup.NAME) != intent['setupSha256']
            or not enrollment.authorized(project, root)):
        raise ValueError('renewal_inputs_changed')
    old, new = _unpack(intent['old']), _unpack(intent['new'])
    current = _read_targets(root)
    if any(current[name] not in (old[name], new[name]) for name in planning.TARGETS):
        raise ValueError(MIXED_STATE)
    from memvane.learning.context_learning.host_self import selection
    rows, _ = selection(project)
    manifest = Path(rows[0]['root'])/('.'+rows[0]['host']+'-plugin/plugin.json')
    # Installed manifests are public-readable; retain owner, link, write-bit
    # and fd/path stability checks without imposing private-state permissions.
    running = version_key(json.loads(_recovery_read(manifest, private=False))['version'])
    if running is None or running < version_key(intent['hostVersion']):
        raise ValueError('renewal_owner_newer')
    if running == version_key(intent['hostVersion']) and rows[0]['host'] != intent['host']:
        raise ValueError('renewal_owner_newer')
    return old, new


def _drop(root):
    (root/profile.RENEWAL).unlink()
    _sync(root)


def _restore(project, root, install_id, intent):
    old, new = _chain(project, root, install_id, intent, restoring=True)
    intent = {**intent, 'phase': 'rolling_back'}
    setup._write(root/profile.RENEWAL, intent)
    for name in reversed(planning.TARGETS):
        _chain(project, root, install_id, intent, restoring=True)
        current = _recovery_read(root/name)
        if current != old[name]:
            _restore_bytes(root/name, old[name], expected_sha256=planning.sha(current))
    _chain(project, root, install_id, intent, restoring=True)
    _drop(root)


def _publish(project, root, install_id, intent):
    old, new = _chain(project, root, install_id, intent)
    for name in planning.TARGETS:
        _chain(project, root, install_id, intent)
        current = _recovery_read(root/name)
        if current != new[name]:
            # Every write has a real CAS; a conflict keeps the consumer fence.
            _restore_bytes(root/name, new[name], expected_sha256=planning.sha(current))
    _chain(project, root, install_id, intent)
    if _read_targets(root) != new:
        raise ValueError(MIXED_STATE)
    # Re-prove source, settings, runtime/model, expiry and all authority fields
    # (including the profile kind and its consent files) against the original
    # snapshot before admitting any consumer; a changed authority restores old.
    notes = []
    try:
        target = planning.plan(project, root, _decode(old), notes=notes)
    except ValueError:
        _restore(project, root, install_id, intent)
        raise
    if target is None or {name: planning.raw(value) for name, value in target.items()} != new:
        raise ValueError('renewal_target_changed')
    _drop(root)
    return {'status': 'renewed', **({'notes': notes} if notes else {})}


def _resume(project, root, install_id, intent):
    """Return the committed renewal result, or restore the old pair and return None."""
    if isinstance(intent, dict) and (intent.get('phase') == 'rolling_back' or (
            isinstance(intent.get('settingsSha256'), str)
            and file_sha(setup._project_settings(project)) != intent['settingsSha256'])):
        # A rollback in progress, or a settings file changed since the intent: only the old pair comes back.
        _restore(project, root, install_id, intent)
        return None
    old, new = _chain(project, root, install_id, intent)
    try:
        target = planning.plan(project, root, _decode(old))
    except ValueError:
        # A revoked/expired or changed policy/runtime never
        # completes a new approval. Restore only the CAS pair.
        _restore(project, root, install_id, intent)
        raise
    if target is not None:
        intended = _decode(new)[planning.scope.NAME]['proposal']['binding']
        proposed = target[planning.scope.NAME]['proposal']['binding']
        installed = proposed['installations'][0]
        if (installed['version'] == intent['hostVersion']
                and (installed != intended['installations'][0]
                     or proposed['hostRegistry'] != intended['hostRegistry'])):
            raise ValueError('renewal_same_version_changed')
    if target is not None and {name: planning.raw(value) for name, value in target.items()} == new:
        return _publish(project, root, install_id, intent)
    _restore(project, root, install_id, intent)
    return None


def _renewal_namespace(project, state, install_id):
    """``(root, carried)`` of the namespace a renewal works on, or the settled status that ends it."""
    root = enrollment.default_namespace(project, install_id)
    if profile.present(root):
        return root, False
    root = enrollment.predecessor_namespace(project, install_id, state)
    if root is None:
        return {'status': 'not_default'}, None
    blocked = None if os.path.lexists(Path(state) / enrollment.NAME) else enrollment.carry_blocked(project, root, state)
    if blocked is not None:
        # The same on every pass until something else changes: a settled outcome, not a retry.
        return {'status': blocked}, None
    return root, True


# Refusals only the owner's setup or the next plugin version changes: recorded once, never retried.
REAPPROVAL = frozenset(('renewal_binding_changed', 'renewal_authority_changed', 'renewal_authority_expansion',
                        'renewal_policy_changed', 'setup_learning_disabled', 'renewal_previous_bundle_changed',
                        MIXED_STATE))


@contextmanager
def _profile_locked(project, root):
    """The namespace setup lock, the project settings lock and the namespace profile lock, in that order."""
    with setup._locked(root), settings_lock(project):
        fd = coordination_lock(root/'learning-profile.lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def restore_stopped(project, state, install_id, *, lease_fd):
    """Learning is off in the settings: a stopped renewal of the selected namespace only gets its old pair back."""
    os.fstat(lease_fd)
    project = Path(project).resolve(strict=True)
    root = enrollment.selected_namespace(project, state, install_id)
    if not os.path.lexists(root/profile.RENEWAL):
        return {'status': 'current'}
    root = setup._path(root, private=True, directory=True)
    with _profile_locked(project, root):
        path = root/profile.RENEWAL
        if os.path.lexists(path):
            _restore(project, root, install_id, read_private_json(setup._path(path, private=True)))
        return {'status': 'restored'}


def _resume_or_rebase(project, root, install_id, path, *, reopen_mixed):
    raw = _recovery_read(path)
    intent = json.loads(raw)
    try:
        return _resume(project, root, install_id, intent), None
    except ValueError as exc:
        if str(exc) != MIXED_STATE or not _mixed_rebase_allowed(intent, reopen_mixed):
            raise
        return None, raw


def _mixed_rebase_allowed(intent, reopen_mixed):
    if reopen_mixed == 'execution_changed':
        return True
    if reopen_mixed != 'new_version':
        return False
    from memvane.kernel.memvane_version import plugin_version
    current, stopped = version_key(plugin_version()), version_key(intent['hostVersion'])
    return current is not None and stopped is not None and current > stopped


def _plan_target(project, root, old, *, rebase):
    if not rebase:
        return planning.plan(project, root, _decode(old))
    try:
        # A competing approval must carry its own matching accepted profile.
        return planning.plan(project, root, _decode(old))
    except (ValueError, KeyError, TypeError) as exc:
        if str(exc) == 'renewal_execution_changed':
            raise
        raise ValueError(MIXED_STATE) from exc


def _settle_coherent_pair(root, path, old, previous_intent):
    if previous_intent is None:
        return {'status': 'current'}
    if _read_targets(root) != old or _recovery_read(path) != previous_intent:
        raise ValueError('renewal_inputs_changed')
    _drop(root)
    return {'status': 'renewed'}


def renew(project, state, install_id, *, lease_fd, reopen_mixed=None):
    """Caller holds the existing prepare lease; no settings or setup writes."""
    os.fstat(lease_fd)
    project = Path(project).resolve(strict=True)
    root, carried = _renewal_namespace(project, state, install_id)
    if carried is None:
        return root
    root = setup._path(root, private=True, directory=True)
    with _profile_locked(project, root):
        if carried:
            enrollment.carry_forward(project, root, state, install_id)
        if os.path.lexists(root/profile.TEACHER_ENABLE):
            # The default-teacher enable transaction owns the targets until it settles.
            return {'status': 'teacher_enable_pending'}
        path = root/profile.RENEWAL
        previous_intent = None
        if os.path.lexists(path):
            renewed, previous_intent = _resume_or_rebase(project, root, install_id, path, reopen_mixed=reopen_mixed)
            if renewed is not None:
                return renewed
        old = _read_targets(root)
        target = _plan_target(project, root, old, rebase=previous_intent is not None)
        if target is None:
            return _settle_coherent_pair(root, path, old, previous_intent)
        new = {name: planning.raw(value) for name, value in target.items()}
        from memvane.learning.context_learning.host_self import selection
        rows, _ = selection(project)
        installed = target[planning.scope.NAME]['proposal']['binding']['installations'][0]
        intent = {'schema': SCHEMA, 'phase': 'intent', 'projectRoot': str(project),
                  'namespaceRoot': str(root), 'installId': install_id, 'host': rows[0]['host'],
                  'hostVersion': installed['version'], 'settingsSha256': file_sha(setup._project_settings(project)),
                  'setupSha256': file_sha(root/setup.NAME), 'old': _pack(old), 'new': _pack(new)}
        if previous_intent is None:
            setup._write(path, intent)
        else:
            # Preserve the fence until the coherent pair has a proved replacement intent.
            _restore_bytes(path, planning.raw(intent), expected_sha256=planning.sha(previous_intent))
        return _publish(project, root, install_id, intent)
