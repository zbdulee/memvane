"""Durable, project-scoped default learning intent for selected installs."""
from contextlib import contextmanager
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from memvane.kernel.atomic_rename import atomic_json as _atomic_json, private_state
from memvane.learning import selector_paths
from memvane.learning.context_learning import learning_profile
from memvane.learning.context_learning.dataset import read_private_json
from memvane.learning.context_learning.selector_heal import namespace

NAME = 'default-learning.json'
SCHEMA = 'memvane-default-learning-v1'
BINDING = 'default-learning-binding.json'


def _state_base():
    from memvane.learning.context_learning.runtime_setup import learning_state_base
    return learning_state_base()


def default_namespace(project, install_id):
    from memvane.settings.types import learning_namespace
    return Path(learning_namespace(_state_base(), project, install_id))


def _intent(project, root, install_id):
    from memvane.settings.types import learning_intent
    return learning_intent(project, root, install_id)


def _binding_of(root):
    """A private namespace's default binding, or None."""
    from memvane.learning import project_learning_setup as setup
    try:
        return read_private_json(setup._path(Path(root), directory=True, private=True) / BINDING)
    except (OSError, ValueError):
        return None


def _previous_binding(project, root):
    """Recognize only an existing default namespace, never an arbitrary configured root."""
    from memvane.settings.types import carried_from
    row = _binding_of(root)
    return row if carried_from(_state_base(), project, root, row) is not None else None


def _activated_default(project, root):
    """``root`` holds an activated default setup of ``project``."""
    from memvane.learning import project_learning_setup as setup
    for mode in setup.DEFAULT_MODES:
        found = _default_plan(root, mode)
        if found is not None:
            row, plan = found
            if (row.get('phase') == 'activated' and row.get('acceptedSha256') == setup.proposal_sha256(plan)
                    and plan.get('projectRoot') == str(project) and plan.get('namespaceRoot') == str(root)):
                return True
    return False


def carried_namespace(project, state, install_id):
    """The earlier install's namespace the selected install's recorded intent carries, or None.

    Found from the install state alone (``state``'s exact intent and the
    namespace's exact binding, ``settings.types.intent_namespace``), never from the
    settings file or its local profile, so a transaction that rewrites the
    profile files keeps finding it.
    """
    from memvane.settings.types import intent_namespace
    project = Path(project).resolve(strict=True)
    path = Path(state) / NAME
    try:
        intent = read_private_json(path) if os.path.lexists(path) else None
        root = intent_namespace(_state_base(), project, install_id, intent, _binding_of)
        root = None if root is None else Path(root)
        if (root is None or root == default_namespace(project, install_id)
                or not learning_profile.present(root) or not _activated_default(project, root)):
            return None
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return root


def predecessor_namespace(project, install_id, state=None):
    """The activated default namespace of an earlier install this install takes over, or None.

    With ``state``, a namespace the selected install already carries
    (``carried_namespace``). Otherwise the root a released writer put in the
    settings file, when it is an earlier install's activated default namespace.
    """
    project = Path(project).resolve(strict=True)
    if state is not None:
        carried = carried_namespace(project, state, install_id)
        if carried is not None:
            return carried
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
        if _previous_binding(project, root) is None or not _activated_default(project, root):
            return None
        return root
    except (OSError, ValueError, TypeError, KeyError):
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
    return carried_namespace(project, state, install_id) or own


def validate_preferences(raw):
    from memvane.settings import api as config
    if not config.is_minimal_settings(raw) or config.normalize_config(raw).get('learningSettingsInvalid'):
        raise ValueError('setup_learning_disabled')
    flags=raw.get('contextLearning',{});shared=raw.get('sharedLearning',{})
    if (flags.get('capture') is False or flags.get('autoCycle') is False
            or shared.get('enabled') is False or shared.get('autoApply') is False):
        raise ValueError('setup_learning_disabled')


def desired_settings(raw, root, *, mode='default', project=None):
    from memvane.learning.project_learning_setup import DEFAULT_MODES, SYNTHETIC_STAGED
    if mode in DEFAULT_MODES:
        validate_preferences(raw)
    settings, dropped = learning_profile.closed_learning(raw)
    learning = settings.setdefault('contextLearning', {})
    shared = settings.setdefault('sharedLearning', {})
    if not isinstance(learning,dict) or not isinstance(shared,dict):raise ValueError('setup_settings_invalid')
    learning_profile.drop_foreign_root(settings, project)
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
    """Checks shared by both default kinds; policy compares with argv[1] and a moved model directory normalized."""
    from memvane.learning import project_learning_setup as setup
    root=Path(root)
    expected={k:v for k,v in policy.items() if not k.startswith('_')}
    if (isinstance(expected.get('trainerArgv'),list) and len(expected['trainerArgv'])==3
            and isinstance(plan.get('policy',{}).get('trainerArgv'),list)):
        expected['trainerArgv']=selector_paths.planned_argv(root,row,expected['trainerArgv'],plan['policy']['trainerArgv'])
    return (row.get('phase')=='activated' and row.get('acceptedSha256')==setup.proposal_sha256(plan)
            and plan.get('projectRoot')==str(Path(project).resolve())
            and plan.get('namespaceRoot')==str(root) and plan.get('policy')==expected)


def _shared_consent_matches(root, project, plan):
    from memvane.learning.context_learning.shared_root import _project_key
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
    decision = select_route(str(Path(project).resolve(strict=True)), action='update')
    return verify_selected_route_for_write(decision)['installId'] == decision['installId'] and bound(decision, project, root)


def bound(decision, project, root):
    """The selected installation's records name this namespace. No write proof: it authorizes nothing."""
    project, root = Path(project).resolve(strict=True), Path(root)
    install_id, state = decision['installId'], Path(decision['journalPath']).parent
    if root != default_namespace(project, install_id):
        return decision.get('stateFormat') == 2 and selected_namespace(project, state, install_id) == root
    expected = _intent(project, root, install_id)
    return read_private_json(state / NAME) == expected and read_private_json(root / BINDING) == expected


def _earlier_install_selected(project, state, binding, decision):
    """The earlier install that created the namespace was a selected state-format-1 install of ``project``.

    Its records (``v1/installs/<id>``: intent, route, build, ledger, journal)
    are written only by a released 1.x bundle; they prove the namespace this
    install carries forward was that install's own.
    """
    from memvane.journal import api as journal
    from memvane.learning import project_learning_setup as setup
    from memvane.route.api import read_regular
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


def carry_supported(project, root, state):
    """Whether ``carry_forward`` can ever take ``root``: its binding names a state-format-1 install.

    Only a released 1.x bundle writes ``v1/installs/<id>``. Without it the carry
    is unsupported on every pass (``carryover_unsupported``, a settled outcome).
    """
    binding = _previous_binding(project, root)
    if binding is None:
        return False
    return os.path.lexists(Path(state).parent.parent.with_name('v1') / 'installs' / binding['installId'])


def carry_blocked(project, root, state):
    """Why ``carry_forward`` cannot take ``root`` before this install records it, or None.

    ``carryover_unsupported``: no state-format-1 origin (``carry_supported``).
    ``carryover_origin_pending``: the earlier install's own renewal or
    teacher-enable intent is still stopped there. Both are settled outcomes:
    the namespace stays as it is and nothing retries the carry.
    """
    if not carry_supported(project, root, state):
        return 'carryover_unsupported'
    if any(os.path.lexists(Path(root) / name) for name in (learning_profile.RENEWAL, learning_profile.TEACHER_ENABLE)):
        return 'carryover_origin_pending'
    return None


def carry_forward(project, root, state, install_id):
    """Attach the old namespace while the caller holds the settings and profile locks."""
    from memvane.journal import api as journal
    from memvane.kernel.atomic_rename import canonical_json_bytes, write_new_file
    from memvane.kernel.memvane_paths import install_root
    from memvane.learning import project_learning_setup as setup
    from memvane.learning.context_learning import teacher_state

    state = setup._path(state, directory=True, private=True)
    decision = journal.select_route(str(project), action='update')
    proof = journal.verify_selected_route_for_write(decision)
    own = default_namespace(project, install_id)
    if (proof['stateFormat'] != 2 or proof['installId'] != install_id
            or Path(proof['journalPath']).parent != state or state != install_root(install_id)
            or predecessor_namespace(project, install_id, state) != root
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
    _earlier_install_selected(project, state, binding, decision)
    if journal.select_route(str(project), action='update') != decision:
        raise ValueError('renewal_carryover_selection_changed')
    try:
        write_new_file(path, canonical_json_bytes(expected))
    except FileExistsError as exc:
        raise ValueError('renewal_carryover_intent_conflict') from exc


def _opted_out(project, raw):
    """``disabled`` or ``preserved`` when the effective settings ``raw`` keep enrollment off, else None."""
    from memvane.settings import api as settings
    if not settings.is_minimal_settings(raw) or settings.normalize_config(raw, project.name).get('learningSettingsInvalid'):
        return 'disabled'
    learning, shared = raw.get('contextLearning', {}), raw.get('sharedLearning', {})
    if learning.get('capture') is False or learning.get('autoCycle') is False or shared.get('enabled') is False:
        return 'disabled'
    return 'preserved' if shared.get('autoApply') is False else None


def _file_root(project):
    """The root the settings file names, when it is a usable namespace here (the settings reader's own test)."""
    from memvane.settings import api as settings
    raw = learning_profile._settings(project)
    shared = raw.get('sharedLearning')
    configured = shared.get('root') if isinstance(shared, dict) else None
    if configured is None:
        return None
    collections = settings.normalize_config(raw, project.name).get('collectionPaths', {})
    return configured if settings.safe_learning_root(configured, project, collections) is not None else None


def record(project, state, install_id):
    project = Path(project).resolve(strict=True)
    state = private_state(Path(state))
    status = _opted_out(project, learning_profile.effective_settings(project))
    if status is not None:
        return {'status': status}
    own_root = default_namespace(project, install_id)
    # Namespaces already serving the project (the file's root, the selected install's intent namespace),
    # found without the local profile: a profile transaction stopped between its two files still counts.
    for existing in (_file_root(project), selected_namespace(project, state, install_id)):
        if not existing or not learning_profile.present(existing):
            continue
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


def _stripped(raw):
    """``raw`` keeping only the learning opt-outs (``false``), and the removed ``block.field`` names."""
    result, removed = dict(raw), []
    for key in ('contextLearning', 'sharedLearning'):
        block = raw.get(key)
        if not isinstance(block, dict):
            continue
        kept = {name: value for name, value in block.items() if value is False}
        removed += sorted(key + '.' + name for name in block if name not in kept)
        if kept:
            result[key] = kept
        else:
            result.pop(key)
    return result, removed


def _activated_profile(project, root):
    """The accepted proposal of ``root``'s activated profile for ``project``, or None.

    The settings reader's conditions (``config._activated_learning_blocks``:
    signed envelope, its install record ``activated``, setup journal
    ``activated`` when present, proposal schema, project, namespace and signed
    root), read with ``read_private_json``.
    """
    from memvane.learning import project_learning_setup as setup
    try:
        root = setup._path(root, directory=True, private=True)
        envelope = read_private_json(root / learning_profile.NAME)
        install = read_private_json(root / learning_profile.INSTALL)
        journal = root / setup.NAME
        phase = read_private_json(journal).get('phase') if os.path.lexists(journal) else 'activated'
    except (OSError, ValueError, AttributeError):
        return None
    row = envelope.get('proposal') if isinstance(envelope, dict) else None
    shared = row.get('settings', {}).get('sharedLearning') if isinstance(row, dict) and isinstance(
        row.get('settings'), dict) else None
    if (not isinstance(row, dict) or phase != 'activated'
            or envelope != {'acceptedSha256': learning_profile.digest(row), 'proposal': row}
            or install != {**envelope, 'phase': 'activated'} or row.get('schema') != learning_profile.SCHEMA
            or row.get('projectRoot') != str(project) or row.get('namespaceRoot') != str(root)
            or not isinstance(shared, dict) or shared.get('root') != str(root)):
        return None
    return row


_OVERLAY_MARKER = re.compile(rb'^LOCAL_LEARNING_OVERLAY = ([0-9]+)$', re.M)


def _reads_local_learning(evidence):
    """Whether a bundle's settings types (``host_inventory.bundle_markers``) carry ``LOCAL_LEARNING_OVERLAY``.

    Read as text, never imported; a bundle without the file or the marker reads
    only the settings file's learning blocks.
    """
    match = None if evidence is None else _OVERLAY_MARKER.search(evidence[1])
    return match is not None and int(match.group(1)) >= 1


def _older_hosts(bundles, markers):
    """``host:root`` of every listed bundle whose marker evidence reads only the file."""
    return [host + ':' + str(root) for host, root in bundles if not _reads_local_learning(markers[str(root)])]


def _host_state(project):
    """``(roots, digest)`` of the bundles the hosts run, listed now outside any lock; refused when one reads only the file.

    The marker judged and the digest's settings types are one read
    (``bundle_markers``); the digest under the lock reads them again.
    """
    from memvane.learning.context_learning import host_inventory
    before = host_inventory.bundle_fingerprint(project)
    try:
        bundles = host_inventory.installed_bundles(project)
        roots = tuple(root for _, root in bundles)
        markers = host_inventory.bundle_markers(roots)
    except ValueError as exc:
        raise ValueError('strip_host_inventory_unavailable') from exc
    if _older_hosts(bundles, markers):
        raise ValueError('strip_older_host_installed')
    if host_inventory.bundle_fingerprint(project) != before:
        raise ValueError('strip_hosts_changed')
    # Residual race (outside the threat model): a host bundle installed or downgraded here is never
    # judged; it reads the stripped file without learning settings until learning is set up again.
    return roots, host_inventory.bundle_fingerprint(project, roots, markers)


def _strip_plan(project, raw):
    """``(stripped, removed, root, row)`` for the settings ``raw`` (one read of the file), or a refusal.

    The file keeps only learning opt-outs. ``root`` is the first local candidate
    with a profile, ``row`` its activated profile (read once). Refused unless
    ``root`` is the project-keyed explicit namespace (a default namespace's file
    root is what carries it to a later install), no intent holds it, and its
    binding matches before and after.
    """
    from memvane.settings import api as settings
    if not settings.is_minimal_settings(raw) or settings.normalize_config(raw, project.name).get('learningSettingsInvalid'):
        raise ValueError('strip_settings_invalid')
    stripped, removed = _stripped(raw)
    if not removed:
        return stripped, removed, None, None
    root = row = None
    for candidate in learning_profile.local_namespaces(project):
        if learning_profile.present(candidate):
            root, row = candidate, _activated_profile(project, candidate)
            break
    if root is None:
        raise ValueError('strip_local_learning_missing')
    if os.path.lexists(root / learning_profile.RENEWAL) or os.path.lexists(root / learning_profile.TEACHER_ENABLE):
        raise ValueError('strip_intent_pending')
    if row is None:
        raise ValueError('strip_profile_changing')
    from memvane.settings.types import learning_namespace
    if Path(root) != Path(learning_namespace(_state_base(), project)):
        raise ValueError('strip_default_namespace_kept')
    before = learning_profile.overlaid(raw, project, row['settings'])
    after = learning_profile.overlaid(stripped, project, row['settings'])
    if not (learning_profile._binding_matches(row, before) and learning_profile._binding_matches(row, after)):
        raise ValueError('strip_effective_changed')
    return stripped, removed, root, row


def _settings_bytes(path):
    """The settings file bytes and their JSON object, from one read."""
    from memvane.learning import project_learning_setup as setup
    data = setup._path(path).read_bytes()
    raw = learning_profile._json(data)
    if not isinstance(raw, dict):
        raise ValueError('strip_settings_invalid')
    return data, raw


def strip_settings(project, *, expected_sha256=None):
    """Remove machine-local learning values from the committed settings file (explicit request only).

    The one write boundary of both ``strip-learning-settings`` commands; it
    never raises a refusal. Without ``expected_sha256`` it is the read-only
    review (``removes`` and ``settingsSha256`` from one read). With it, the
    steps and refusals are the learning README's 「기계별 학습 설정」:
    ``rejected`` wrote nothing; ``stripped`` and ``stripped_unverified`` both
    replaced the file once."""
    try:
        if expected_sha256 is not None and (not isinstance(expected_sha256, str)
                                            or not re.fullmatch('[0-9a-f]{64}', expected_sha256)):
            raise ValueError('strip_settings_sha256_invalid')
        return _strip(Path(project).resolve(strict=True), expected_sha256)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) else 'strip_settings_unreadable'
        return {'status': 'rejected', 'reason': reason[:80], 'changesApplied': 0}


def _selected_route(project):
    """The project's route decision for a write, and the routed install id (None when no install is routed)."""
    from memvane.journal import api as journal
    decision = journal.select_route(str(project), action='update')
    install_id = decision.get('installId') if decision.get('state') in ('candidate', 'preview') else None
    return decision, install_id


@contextmanager
def _route_lease(install_id):
    """A shared lease on the selected install's reader lifetime, or nothing when no install is selected."""
    if install_id is None:
        yield
        return
    from memvane.journal import api as journal
    try:
        lease = journal.reader_lifetime(install_id, exclusive=False)
        lease.__enter__()
    except (OSError, ValueError) as exc:
        raise ValueError('strip_route_busy') from exc
    try:
        yield
    finally:
        lease.__exit__(None, None, None)


def _strip(project, expected_sha256):
    import hashlib
    from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
    from memvane.learning import project_learning_setup as setup
    from memvane.learning.context_learning import host_inventory
    from memvane.settings.api import settings_lock
    path = setup._path(setup._project_settings(project))
    data, raw = _settings_bytes(path)
    _, removed, root, row = _strip_plan(project, raw)
    if not removed:
        return {'status': 'current', 'settingsSha256': hashlib.sha256(data).hexdigest(),
                'removes': [], 'changesApplied': 0}
    hosts = _host_state(project)
    if expected_sha256 is None:
        return {'status': 'review_required', 'settingsSha256': hashlib.sha256(data).hexdigest(),
                'removes': removed, 'changesApplied': 0}
    require_cached_plugin_for_live_write()
    route, install_id = _selected_route(project)
    with settings_lock(project), _route_lease(install_id):
        data, raw = _settings_bytes(path)
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ValueError('strip_settings_changed')
        stripped, removed, current_root, current_row = _strip_plan(project, raw)
        if not removed:
            return {'status': 'current', 'settingsSha256': expected_sha256, 'removes': [], 'changesApplied': 0}
        if (current_root, current_row) != (root, row):
            raise ValueError('strip_profile_changing')
        if _selected_route(project) != (route, install_id):
            raise ValueError('strip_route_changed')
        if host_inventory.bundle_fingerprint(project, hosts[0]) != hosts[1]:
            raise ValueError('strip_hosts_changed')
        out = (json.dumps(stripped, ensure_ascii=False, indent=2) + '\n').encode()
        _replace_settings(path, out, expected_sha256)
        # Replaced: the write is this command's only effect, so from here it is
        # reported as applied (working rule 2), with its durability and the
        # settings reader's view of the new bytes checked.
        result = {'status': 'stripped', 'removed': removed,
                  'settingsSha256': hashlib.sha256(out).hexdigest(), 'changesApplied': 1}
        try:
            _verify_stripped(project, path, out, root, row)
        except (OSError, ValueError) as exc:
            result.update(status='stripped_unverified',
                          reason=str(exc)[:80] if isinstance(exc, ValueError) else 'strip_settings_sync_failed')
        return result


def _replace_settings(path, out, expected_sha256):
    """One atomic replace of the settings file by ``out``, refused when its bytes no longer hash to ``expected_sha256``."""
    import hashlib
    import tempfile
    from memvane.learning import project_learning_setup as setup
    fd, name = tempfile.mkstemp(prefix='.strip-', dir=path.parent)
    try:
        os.fchmod(fd, stat.S_IMODE(path.stat().st_mode))
        with os.fdopen(fd, 'wb') as stream:
            stream.write(out)
            stream.flush()
            os.fsync(stream.fileno())
        if hashlib.sha256(setup._path(path).read_bytes()).hexdigest() != expected_sha256:
            raise ValueError('strip_settings_changed')
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _verify_stripped(project, path, out, root, row):
    """Raises unless the replaced file is durable, reads back as ``out`` and the reader still binds ``root``'s ``row``."""
    from memvane.learning import project_learning_setup as setup
    from memvane.learning.context_learning.training_cursor import _sync
    from memvane.settings.api import find_project_config
    _sync(path.parent)
    if setup._path(path).read_bytes() != out:
        raise ValueError('strip_settings_readback_changed')
    if (find_project_config(str(project)).get('localLearningRoot') != str(root)
            or not learning_profile._binding_matches(row, learning_profile.effective_settings(project))):
        raise ValueError('strip_effective_unverified')


def _prepare_namespace(root, executable, model):
    from memvane.learning.context_learning import adapter, bundle_adapter, selector_heal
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
                               'trainerArgv': [executable, str(bundle_adapter.running_adapter()), model],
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
    from memvane.learning.context_learning import bundle_adapter, selector_heal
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
    policy = {'trainerArgv': [executable, str(bundle_adapter.running_adapter()), model], 'maxRssMib': 4096}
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
