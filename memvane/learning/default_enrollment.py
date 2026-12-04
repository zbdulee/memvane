"""Durable, project-scoped default learning intent for selected installs."""
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from memvane.learning.context_learning import learning_profile
from memvane.learning.context_learning.dataset import read_private_json
from memvane.learning.context_learning.local_cycle import _atomic_json
from memvane.learning.context_learning.selector_heal import namespace

NAME = 'default-learning.json'
SCHEMA = 'memvane-default-learning-v1'
BINDING = 'default-learning-binding.json'


def default_namespace(project, install_id):
    from memvane.learning.context_learning.runtime_setup import learning_state_base
    scope = json.dumps([str(project), install_id], separators=(',', ':'), ensure_ascii=False)
    return learning_state_base() / 'live-selection' / hashlib.sha256(scope.encode()).hexdigest()


def _intent(project, root, install_id):
    return {'schema': SCHEMA, 'projectRoot': str(project), 'installId': install_id,
            'namespaceRoot': str(root), 'choice': 'local-auto-apply'}


def _previous_binding(project, root):
    """Recognize only an existing default namespace, never an arbitrary configured root."""
    from memvane.learning import project_learning_setup as setup
    try:
        root = setup._path(root, directory=True, private=True)
        row = read_private_json(root / BINDING)
    except (OSError, ValueError):
        return None
    previous = row.get('installId') if isinstance(row, dict) else None
    if (not isinstance(previous, str) or not re.fullmatch(r'[0-9a-f]{32}', previous)
            or root != default_namespace(project, previous)
            or row != _intent(project, root, previous)):
        return None
    return row


def predecessor_namespace(project, install_id):
    """The configured, activated default profile belonging to another install."""
    from memvane.learning import project_learning_setup as setup
    project = Path(project).resolve(strict=True)
    try:
        raw = learning_profile._settings(project)
        validate_preferences(raw)
        shared = raw.get('sharedLearning', {})
        configured = shared.get('root')
        if shared.get('profile') != learning_profile.SCHEMA or not isinstance(configured, str):
            return None
        root = Path(configured)
        if root == default_namespace(project, install_id) or not learning_profile.present(root):
            return None
        if _previous_binding(project, root) is None:
            return None
        for mode in setup.DEFAULT_MODES:
            found = _default_plan(root, mode)
            if found is not None:
                row, plan = found
                if (row.get('phase') == 'activated' and row.get('acceptedSha256') == setup.proposal_sha256(plan)
                        and plan.get('projectRoot') == str(project) and plan.get('namespaceRoot') == str(root)):
                    return root
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def selected_namespace(project, state, install_id):
    """Use the carried namespace only after the selected install has recorded it."""
    project = Path(project).resolve(strict=True)
    own = default_namespace(project, install_id)
    if learning_profile.present(own) or not os.path.lexists(Path(state) / NAME):
        return own
    from memvane.learning.context_learning.teacher_state import SWITCH_NAME
    if os.path.lexists(own / SWITCH_NAME):
        return own
    previous = predecessor_namespace(project, install_id)
    if previous is not None and read_private_json(Path(state) / NAME) == _intent(project, previous, install_id):
        return previous
    return own


def validate_preferences(raw):
    from memvane.settings import api as config
    if not config.is_minimal_settings(raw) or config.normalize_config(raw).get('learningSettingsInvalid'):
        raise ValueError('setup_learning_disabled')
    flags=raw.get('contextLearning',{});shared=raw.get('sharedLearning',{})
    if (flags.get('capture') is False or flags.get('autoCycle') is False
            or shared.get('enabled') is False or shared.get('autoApply') is False):
        raise ValueError('setup_learning_disabled')


def desired_settings(raw, root, *, mode='default'):
    from memvane.learning.project_learning_setup import DEFAULT_MODES, SYNTHETIC_STAGED
    if mode in DEFAULT_MODES:
        validate_preferences(raw)
    settings, dropped = learning_profile.closed_learning(raw)
    learning = settings.setdefault('contextLearning', {})
    shared = settings.setdefault('sharedLearning', {})
    if not isinstance(learning,dict) or not isinstance(shared,dict):raise ValueError('setup_settings_invalid')
    if shared.get('root') not in (None,str(root)):raise ValueError('setup_namespace_changed')
    if settings.get('indexing') is False:raise ValueError('setup_indexing_disabled')
    learning.update(capture=True,autoCycle=True)
    learning.pop('liveSelection',None)
    shared.update(enabled=True,root=str(root),profile=learning_profile.SCHEMA,autoApply=mode!=SYNTHETIC_STAGED)
    return settings,dropped


def _default_plan(root, mode):
    """The activated setup row and plan when the journal names ``mode``, else None."""
    from memvane.learning import project_learning_setup as setup
    root=Path(root);path=root/setup.NAME
    if not path.exists() and not path.is_symlink():return None
    row=read_private_json(setup._path(path,private=True))
    plan=row.get('plan') if isinstance(row,dict) else None
    if not isinstance(plan,dict) or plan.get('mode')!=mode:return None
    return row,plan


def _same_default(root, project, policy, row, plan):
    """Checks shared by both default kinds; policy compares with argv[1] normalized."""
    from memvane.learning import project_learning_setup as setup
    root=Path(root)
    expected={k:v for k,v in policy.items() if not k.startswith('_')}
    if (isinstance(expected.get('trainerArgv'),list) and len(expected['trainerArgv'])==3
            and isinstance(plan.get('policy',{}).get('trainerArgv'),list)):
        expected['trainerArgv']=list(expected['trainerArgv'])
        expected['trainerArgv'][1]=plan['policy']['trainerArgv'][1]
    return (row.get('phase')=='activated' and row.get('acceptedSha256')==setup.proposal_sha256(plan)
            and plan.get('projectRoot')==str(Path(project).resolve())
            and plan.get('namespaceRoot')==str(root) and plan.get('policy')==expected)


def _shared_consent_matches(root, project, plan):
    from memvane.learning.context_learning.shared import _project_key
    path=Path(root)/'consents'/(_project_key(project)+'.json')
    if not path.exists() and not path.is_symlink():return False
    return read_private_json(path)==plan.get('localConsent')


def default_local_only(root, project, policy):
    """Accept only the selected install's intact teacher-free default setup."""
    from memvane.learning import project_learning_setup as setup
    found=_default_plan(root,setup.DEFAULT_LOCAL)
    if found is None:return False
    row,plan=found;root=Path(root)
    if (not _same_default(root,project,policy,row,plan)
            or plan.get('teacherConsent') is not None
            or os.path.lexists(root/'project-teacher-consent.json')
            or not _shared_consent_matches(root,project,plan)
            or not authorized(project,root)):
        raise ValueError('setup_default_scope_changed')
    return True


def default_teacher(root, project, policy):
    """Accept only the selected install's intact default-teacher setup (v2 consent)."""
    from memvane.learning import project_learning_setup as setup
    from memvane.learning.context_learning import teacher_consent
    found=_default_plan(root,setup.DEFAULT_TEACHER)
    if found is None:return False
    row,plan=found;root=Path(root)
    consent=plan.get('teacherConsent')
    path=root/teacher_consent.NAME
    if (not _same_default(root,project,policy,row,plan)
            or not isinstance(consent,dict) or consent.get('schema')!=teacher_consent.SCHEMA
            or not (path.exists() or path.is_symlink())
            or read_private_json(setup._path(path,private=True))!=teacher_consent.envelope(consent)
            or not _shared_consent_matches(root,project,plan)
            or not authorized(project,root)):
        raise ValueError('setup_default_scope_changed')
    return True


def profile_kind(root, project, policy):
    """``default-teacher``, ``default-local``, ``synthetic`` or ``explicit``."""
    from memvane.learning import project_learning_setup as setup
    if default_teacher(root,project,policy):return 'default-teacher'
    if default_local_only(root,project,policy):return 'default-local'
    if setup.synthetic_local_only(root,project,policy):return 'synthetic'
    return 'explicit'


def profile_kind_readonly(root, project):
    """Read-only profile kind from the recorded setup journal without route re-proof."""
    from memvane.learning import project_learning_setup as setup
    root = Path(root)
    path = root / setup.NAME
    if not os.path.lexists(path):
        return 'explicit'
    try:
        row = read_private_json(setup._path(path, private=True))
    except (OSError, ValueError):
        return 'explicit'
    plan = row.get('plan') if isinstance(row, dict) else None
    if (not isinstance(plan, dict) or row.get('phase') != 'activated'
            or plan.get('projectRoot') != str(Path(project).resolve())
            or plan.get('namespaceRoot') != str(root)):
        return 'explicit'
    mode = plan.get('mode')
    if mode in setup.DEFAULT_MODES:
        return mode
    if mode == setup.SYNTHETIC_STAGED:
        return 'synthetic'
    return 'explicit'


def authorized(project, root):
    """The intent belongs to the currently selected installation."""
    from memvane.journal.api import select_route, verify_selected_route_for_write
    project, root = Path(project).resolve(strict=True), Path(root)
    decision = select_route(str(project), action='update')
    proof = verify_selected_route_for_write(decision)
    install_id = decision['installId']
    if proof['installId'] != install_id:
        return False
    state = Path(decision['journalPath']).parent
    if root != default_namespace(project, install_id):
        return proof.get('stateFormat') == 2 and selected_namespace(project, state, install_id) == root
    expected = _intent(project, root, install_id)
    return read_private_json(state / NAME) == expected and read_private_json(root / BINDING) == expected


def carry_forward(project, root, state, install_id):
    """Attach the old namespace while the caller holds the settings and profile locks."""
    from memvane.journal import api as journal
    from memvane.kernel.atomic_rename import canonical_json_bytes, write_new_file
    from memvane.kernel.memvane_paths import install_root
    from memvane.learning import project_learning_setup as setup
    from memvane.learning.context_learning import teacher_state
    from memvane.route.api import read_regular

    state = setup._path(state, directory=True, private=True)
    decision = journal.select_route(str(project), action='update')
    proof = journal.verify_selected_route_for_write(decision)
    own = default_namespace(project, install_id)
    if (proof['stateFormat'] != 2 or proof['installId'] != install_id
            or Path(proof['journalPath']).parent != state or state != install_root(install_id)
            or predecessor_namespace(project, install_id) != root
            or learning_profile.present(own) or os.path.lexists(own / teacher_state.SWITCH_NAME)):
        raise ValueError('renewal_carryover_selection_changed')
    path, expected = state / NAME, _intent(project, root, install_id)
    if os.path.lexists(path):
        if read_private_json(path) != expected:
            raise ValueError('renewal_carryover_intent_conflict')
        return
    if (os.path.lexists(root / learning_profile.RENEWAL)
            or os.path.lexists(root / learning_profile.TEACHER_ENABLE)):
        raise ValueError('renewal_carryover_origin_pending')

    binding = _previous_binding(project, root)
    if binding is None:
        raise ValueError('renewal_carryover_binding_changed')
    previous_id = binding['installId']
    previous = state.parent.parent.with_name('v1') / 'installs' / previous_id
    try:
        previous = setup._path(previous, directory=True, private=True)
        if read_private_json(previous / NAME) != binding:
            raise ValueError('renewal_carryover_binding_changed')
        old_journal = previous / 'journal.sqlite'
        route_path = setup._path(previous / 'route.json', private=True)
        old_route, route_sha = journal.route_record(read_regular(route_path, 8192), old_journal)
        build = journal.build_read_v1(previous)
        ledger = journal.ledger_read_json(previous / 'ledger.json')
        row = journal.inspect_journal(old_journal)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError('renewal_carryover_origin_unavailable') from exc
    if (not build or build['phase'] != 'ready' or ledger.get('phase') != 'selected'
            or ledger.get('identity') != build['identity'] or row['state'] != 'selected'
            or row['projectInode'] != project.stat().st_ino or old_route['stateNode'][1] != previous.stat().st_ino
            or old_route['installId'] != previous_id or old_route['stateFormat'] != 1
            or old_route['projectRoot'] != str(project) or old_route['collections'] != decision['collections']
            or route_sha != row['routeSha256'] or route_sha != build['identity']['routeSha256']
            or any(old_route[key] != row[key] or old_route[key] != build['identity'][key]
                   for key in ('projectRoot', 'installId', 'scopeId', 'storeIncarnation', 'storePath'))
            or row['stateFormat'] != 1 or row['attestationSha256'] != build['identity']['attestationSha256']):
        raise ValueError('renewal_carryover_scope_changed')
    if journal.select_route(str(project), action='update') != decision:
        raise ValueError('renewal_carryover_selection_changed')
    try:
        write_new_file(path, canonical_json_bytes(expected))
    except FileExistsError as exc:
        raise ValueError('renewal_carryover_intent_conflict') from exc


def record(project, state, install_id):
    project = Path(project).resolve(strict=True)
    state = learning_profile.resident._private_state(Path(state))
    raw = learning_profile._settings(project)
    from memvane.settings import api as settings
    if not settings.is_minimal_settings(raw):
        return {'status': 'disabled'}
    if settings.normalize_config(raw, project.name).get('learningSettingsInvalid'):
        return {'status': 'disabled'}
    learning = raw.get('contextLearning', {})
    shared = raw.get('sharedLearning', {})
    if (learning.get('capture') is False or learning.get('autoCycle') is False
            or shared.get('enabled') is False):
        return {'status': 'disabled'}
    if shared.get('autoApply') is False:
        return {'status': 'preserved'}
    existing = shared.get('root')
    own_root = default_namespace(project, install_id)
    if existing and learning_profile.present(existing):
        if Path(existing) != own_root:
            return {'status': 'preserved'}
        journal = own_root / 'project-learning-setup.json'
        if not journal.exists() or read_private_json(journal).get('phase') == 'activated':
            return {'status': 'preserved'}
    if learning_profile.present(namespace(project)):
        return {'status': 'preserved'}
    path = state / NAME
    row = _intent(project, own_root, install_id)
    if path.exists() or path.is_symlink():
        if read_private_json(path) != row:
            raise ValueError('default_learning_scope_changed')
    else:
        _atomic_json(path, row)
    return {'status': 'pending_runtime', 'choice': row['choice']}


def _prepare_namespace(root, executable, model):
    from memvane.learning.context_learning import adapter, selector_heal
    from memvane.learning.context_learning.inference_identity import file_sha
    from memvane.learning.context_learning.runtime_setup import learning_state_base
    root = Path(root)
    if not root.is_absolute() or any(path.is_symlink() for path in (root, *root.parents)):
        raise ValueError('default_learning_namespace_unsafe')
    state_base = learning_state_base()
    if root.parent != state_base / 'live-selection':
        raise ValueError('default_learning_namespace_unsafe')
    for directory in (state_base, root.parent, root):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('default_learning_namespace_unsafe')
    base = root / 'base.artifact'
    if not os.path.lexists(base):
        adapter.prepare_base_artifact(model, base)
    expected_base = {'schema_version': 1, 'kind': 'laya_base_head',
                     'base_model_sha256': adapter.model_identity(model),
                     'adapter_version': adapter.ADAPTER_VERSION}
    if read_private_json(base) != expected_base:
        raise ValueError('default_learning_base_changed')
    rows = {
        'live-selector.json': {'schema': 'qmd-live-selector-v1',
                               'trainerArgv': [executable, str(selector_heal.running_adapter()), model],
                               'timeoutSeconds': 30, 'maxRssMib': 4096},
        'active-checkpoint.json': {'schema_version': 1, 'artifact_path': str(base), 'artifact_sha256': file_sha(base),
                                   'cycle_id': 'base', 'model_input_view': adapter.EDIT_INPUT_VIEW},
    }
    for name, value in rows.items():
        target = root / name
        if os.path.lexists(target):
            current = read_private_json(target)
            if current != value:
                argv = current.get('trainerArgv') if isinstance(current, dict) else None
                if (name == 'live-selector.json' and isinstance(argv, list) and len(argv) == 3
                        and {**current, 'trainerArgv': [argv[0], value['trainerArgv'][1], argv[2]]} == value):
                    # Reuse heal's content/approved-scope checks for a moved anchor.
                    # Accepted policies stay intact; only rebind may rewrite them.
                    selector_heal.rebind(root, canonicalize=True)
                    continue
                legacy = {key: item for key, item in value.items() if key != 'schema_version'}
                if name != 'active-checkpoint.json' or current != legacy:
                    raise ValueError('default_learning_namespace_changed')
                _atomic_json(target, value)
        else:
            _atomic_json(target, value)


def _activate_profile(project, root):
    import time
    from memvane.learning import project_learning_setup as setup
    journal = Path(root) / setup.NAME
    if journal.exists() or journal.is_symlink():
        row = read_private_json(journal)
        if row.get('phase') == 'activated':
            if not (Path(root) / learning_profile.NAME).is_file():
                raise ValueError('default_learning_profile_missing')
            return
        if row.get('phase') != 'recovered':
            setup.recover(project, root)
    if learning_profile.present(root):
        raise ValueError('default_learning_existing_profile')
    now = int(time.time() * 1000)
    lifetime = 10 * 365 * 86400000 - 60000
    from memvane.learning.context_learning import teacher_state
    # New enrollments carry the default teacher unless it is switched off.
    mode = setup.DEFAULT_LOCAL if teacher_state.teacher_off(root) else setup.DEFAULT_TEACHER
    plan = setup.prepare(project, root, expires_at_unix_ms=now + lifetime,
                         not_before_unix_ms=now, mode=mode)
    setup.activate(plan, accepted_sha256=setup.proposal_sha256(plan))


def prepare(project, state, install_id, *, lease_fd):
    from memvane.learning.context_learning import selector_heal
    choice = record(project, state, install_id)
    if choice['status'] != 'pending_runtime':
        return choice
    try:
        executable, model = selector_heal.official_runtime()
    except selector_heal.HealRefused as exc:
        if str(exc) == 'learning_runtime_not_installed':
            return choice
        raise
    if model is None:
        return choice
    project = Path(project).resolve(strict=True)
    root = default_namespace(project, install_id)
    policy = {'trainerArgv': [executable, str(selector_heal.running_adapter()), model], 'maxRssMib': 4096}
    reason = selector_heal.pressure(policy)
    if reason is not None:
        raise selector_heal.HealDeferred(reason)
    from memvane.learning import project_learning_setup as setup
    journal = root / setup.NAME
    if os.path.lexists(journal):
        previous = read_private_json(journal)
        if previous.get('phase') not in ('activated', 'recovered'):
            # Recovery uses the existing ownership proof; never manufacture a
            # missing binding before restoring an interrupted default setup.
            if (previous.get('plan', {}).get('mode') not in setup.DEFAULT_MODES
                    or not os.path.lexists(root / BINDING)
                    or not authorized(project, root)):
                raise ValueError('default_learning_scope_changed')
            setup.recover(project, root)
    _prepare_namespace(root, executable, model)
    intent = read_private_json(Path(state) / NAME)
    binding = root / BINDING
    if os.path.lexists(binding):
        if read_private_json(binding) != intent:
            raise ValueError('default_learning_scope_changed')
    else:
        _atomic_json(binding, intent)
    result = selector_heal.heal(project, state=root, _lease_fd=lease_fd)
    if result.get('status') not in ('selector_ready', 'selector_prepared'):
        return result
    warm = selector_heal.warm(project, state=root)
    if warm.get('status') not in ('selector_warm', 'selector_warm_current'):
        return warm
    _activate_profile(project, root)
    return {'status': 'selected', 'warm': warm['status'], 'timing': warm.get('timing', {})}
