"""Read-only, authority-preserving plans for an activated default enrollment."""
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import time

from memvane.learning import default_enrollment as enrollment, project_learning_setup as setup
from memvane.learning.context_learning import bundle_adapter, host_self, learning_profile as profile, project_scope as scope
from memvane.learning.context_learning import selector_heal as heal
from memvane.learning.context_learning.dataset import read_private_json
from memvane.learning.context_learning.inference_identity import file_sha
from memvane.learning.context_learning.store import canonical
from memvane.kernel.memvane_version import version_key

TARGETS = ('shared-policy.json', 'live-selector.json', scope.NAME, profile.INSTALL, profile.NAME)
PROFILE_DERIVED = frozenset(('runtimeApprovalSha256', 'policySha256', 'livePolicySha256', 'trainerArgv', 'codeSha256'))
BINDING_DERIVED = frozenset(('installations', 'codeSha256', 'policySha256', 'hostRegistry'))
KIND_OPERATIONS = {'default-local': scope.LOCAL_OPERATIONS,
                   'default-teacher': scope.DEFAULT_TEACHER_OPERATIONS}
# Exact tracked bytes of v1.0.15 (b9c27c09), not a path-based source claim.
LEGACY_RELEASE = {
    'version': '1.0.15',
    'codeSha256': '9f77daa2c1961039864af37ab654e5c57782ebfd51fa0642dce60fc4d4dfd4d0',
    'executableSha256': '8e73886d331221ecfbdbdc0729f2bb4a85961625c77347054ada093036100786',
    'adapterSha256': 'dd3949afe71aebaa68be44b34feb080883aa28d6f5933f01bce6a5b2e763964c',
    'claude': 'c278a602a0b0a38bbd0b0104dbb47eff15d93c5b081157f984104879359b147a',
    'codex': '9dccce92dc2ae555f31d2e89bd024de581baf84bd2fc7a40cf6a751247a613f7',
}


# Same-version replacements of immutable, previously published 1.1.7 bytes.
# The source cache path is reused, so it no longer contains these files.
PUBLISHED_PREDECESSORS = (
    {   # 4ce0242dd697a61ca6de53b5aee0a2926c2c5f17
        'version': '1.1.7',
        'codeSha256': '9034f3e917b5873defaa293a046cf2e1ebefff93bc2e5378108bc9f8464bc0ed',
        'executableSha256': '56311fe378732e80b50a3f7486540110f28f0b75ca75c0ab7f8f9777a247cf09',
        'adapterSha256': 'aeb3bc295991fe83083285c27efdf6a8de7cc1b615fda05d165e5a0513c7e35e',
        'claude': '87cc1cbff6d352a40179f9f6224e80be8df31cc9107885730efa3533cac73d6b',
        'codex': '021ab2f26b072ca6050b87e44826b16a16360aed6ef00bce1a9ba992603e44c2',
    },
    {   # 0183bdbcda7ccb06319350769223f9378c78e2b3
        'version': '1.1.7',
        'codeSha256': '5756a99a003bc2f250ded85938e914669c0709a81e7ae84491825b1052c06721',
        'executableSha256': '10598244256d319eeaf02374932db008ed3d7724bf7762a602cf1e3625aec89f',
        'adapterSha256': 'aeb3bc295991fe83083285c27efdf6a8de7cc1b615fda05d165e5a0513c7e35e',
        'claude': 'f064fa961eff2faabe24a8cb0f57f6b164cf32e7235cd9018cd8fe1efe2ddc84',
        'codex': 'c1b2dcb747386ddd1f9c5c7f20d62432bc4531eb7e69d475f0e8fe221af390eb',
    },
    {   # bbf3bc5510bde3ce91f69c37fde5c9f32929e9b0
        'version': '1.1.7',
        'codeSha256': 'd850db919b41bc26a39b85869ae1bda6589741a90fbb9bc9ec545d0773000f2c',
        'executableSha256': '272d4a26ceaeb74ce9fb8ee3571ca43f87f946c0daa5896c1b0f918589f70759',
        'adapterSha256': 'aeb3bc295991fe83083285c27efdf6a8de7cc1b615fda05d165e5a0513c7e35e',
        'claude': 'f064fa961eff2faabe24a8cb0f57f6b164cf32e7235cd9018cd8fe1efe2ddc84',
        'codex': 'c1b2dcb747386ddd1f9c5c7f20d62432bc4531eb7e69d475f0e8fe221af390eb',
    },
    {   # a16e133b78f514c30b871489ff883d2d98dd09b5
        'version': '1.1.7',
        'codeSha256': '8eb3be311a97224abb7d962e2fe81537602a08a1997973a63e06d17542154029',
        'executableSha256': '8d4c227b34ba3e079f66c8fb29a79466005ade6b0f2a9e3a76738bca4ba20403',
        'adapterSha256': '79fc1f8f883be10eb57cb8b8a9303cc2b0e4013fa2b0cb1a00d855658fa02166',
        'claude': 'f064fa961eff2faabe24a8cb0f57f6b164cf32e7235cd9018cd8fe1efe2ddc84',
        'codex': 'c1b2dcb747386ddd1f9c5c7f20d62432bc4531eb7e69d475f0e8fe221af390eb',
    },
    {   # dd6180802fc82dde869bfb36282bfc1204ee4d2a
        'version': '1.1.7',
        'codeSha256': '39e17767b0d25cf20d2ba86bc74f0c41576c6c14b71cc98605f06167924ac25f',
        'executableSha256': '1775d98936e278a355f1af0c92696deb4727faf3b4d946e07a45b9fe8555f0ee',
        'adapterSha256': '79fc1f8f883be10eb57cb8b8a9303cc2b0e4013fa2b0cb1a00d855658fa02166',
        'claude': 'f064fa961eff2faabe24a8cb0f57f6b164cf32e7235cd9018cd8fe1efe2ddc84',
        'codex': 'c1b2dcb747386ddd1f9c5c7f20d62432bc4531eb7e69d475f0e8fe221af390eb',
    },
    {   # 3ea3cc9a48497c9d433f8c14b8d60f598e67f1f5
        'version': '1.1.7',
        'codeSha256': 'efcda072ff6bd39adb1ae185591bb64e5776416b29edfb4ce7451ac1114d6965',
        'executableSha256': 'a33f3bd13f662bd255d362d8aa5cfb4f8b9a407c8ea88e6140ec1660ed19e203',
        'adapterSha256': '79fc1f8f883be10eb57cb8b8a9303cc2b0e4013fa2b0cb1a00d855658fa02166',
        'claude': 'f064fa961eff2faabe24a8cb0f57f6b164cf32e7235cd9018cd8fe1efe2ddc84',
        'codex': 'c1b2dcb747386ddd1f9c5c7f20d62432bc4531eb7e69d475f0e8fe221af390eb',
    },
)


def raw(value):
    return (canonical(value)+'\n').encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def _envelope(value):
    if not isinstance(value, dict) or set(value) != {'acceptedSha256', 'proposal'}:
        raise ValueError('renewal_acceptance_invalid')
    row = value['proposal']
    if not isinstance(row, dict) or value['acceptedSha256'] != scope.proposal_sha256(row):
        raise ValueError('renewal_acceptance_invalid')
    return row


def _without(value, keys):
    return {key: item for key, item in value.items() if key not in keys}


def _same_model(grant, policy, model):
    """The runtime's model directory is the accepted one, or holds the same model files at another path."""
    from memvane.learning.context_learning.adapter import model_identity
    return (model == policy['trainerArgv'][2]
            or model_identity(model) == grant['binding'].get('modelIdentitySha256'))


def _authority(project, root, values):
    policy, live = values['shared-policy.json'], values['live-selector.json']
    grant, accepted = _envelope(values[scope.NAME]), _envelope(values[profile.NAME])
    install = values[profile.INSTALL]
    journal = read_private_json(setup._path(root/setup.NAME, private=True))
    # Both default kinds renew; the kind fixes the only operations the grant may carry.
    kind = enrollment.profile_kind(root, project, policy)
    if kind not in KIND_OPERATIONS:
        raise ValueError('renewal_default_required')
    # The learning blocks come from the accepted profile in ``values`` (the
    # intent's CAS-checked snapshot while a renewal is open), the opt-outs from
    # the settings file: the judgment does not depend on which profile file
    # bytes a stopped transaction left on disk.
    settings = profile.settings_with(project, accepted)
    enrollment.validate_preferences(settings)
    original = journal.get('profileProposal')
    plan = journal['plan']
    cohort = {'schema': scope.COHORT_SCHEMA, 'id': plan['cohortId'],
              'notBeforeUnixMs': plan['notBeforeUnixMs'], 'minTrainCases': 5,
              'minQualityTrainCases': 100, 'minTrainFamilies': 5,
              'minValidationCases': 50, 'minValidationFamilies': 5, 'minEmptyValidation': 10}
    if (not isinstance(original, dict)
            or journal.get('written', {}).get(profile.NAME) != sha(raw({
                'acceptedSha256': profile.digest(original), 'proposal': original}))
            or _without(accepted, PROFILE_DERIVED) != _without(original, PROFILE_DERIVED)
            or install != {**values[profile.NAME], 'phase': 'activated'}
            or accepted.get('schema') != profile.SCHEMA
            or accepted.get('choice') != 'local-auto-apply'
            or accepted.get('localTrain') is not True or accepted.get('autoApply') is not True
            or accepted.get('projectRoot') != str(project) or accepted.get('namespaceRoot') != str(root)
            or accepted.get('runtimeApprovalSha256') != scope.proposal_sha256(grant)
            or accepted.get('policySha256') != sha(raw(policy))
            or accepted.get('livePolicySha256') != sha(raw(live))
            or accepted.get('trainerArgv') != policy.get('trainerArgv')
            or accepted.get('codeSha256') != grant.get('binding', {}).get('codeSha256')
            or accepted.get('modelIdentitySha256') != grant['binding'].get('modelIdentitySha256')
            or not profile._binding_matches(accepted, settings)
            or grant.get('operations') != KIND_OPERATIONS[kind]
            or grant.get('projectRoot') != str(project) or grant.get('namespaceRoot') != str(root)
            or grant.get('scope') != scope.SCOPE or grant.get('schema') != scope.SCHEMA
            or set(grant) != {'schema', 'scope', 'projectRoot', 'namespaceRoot', 'operations', 'cohort', 'expiresAtUnixMs', 'binding'}
            or grant.get('cohort') != cohort
            or grant.get('expiresAtUnixMs') != plan['expiresAtUnixMs']
            or grant.get('cohort', {}).get('notBeforeUnixMs') != plan['notBeforeUnixMs']
            or grant['cohort'].get('id') != plan['cohortId']
            or time.time()*1000 >= min(grant['expiresAtUnixMs'], accepted['expiresAtUnixMs'])):
        raise ValueError('renewal_authority_changed')
    # The policy comparison in default_local_only normalizes only argv[1].
    if (set(live) != {'schema', 'trainerArgv', 'timeoutSeconds', 'maxRssMib'}
            or live['schema'] != 'qmd-live-selector-v1' or live['timeoutSeconds'] != 30
            or live['maxRssMib'] != 4096 or live['trainerArgv'] != policy['trainerArgv']):
        raise ValueError('renewal_policy_changed')
    runtime, model = heal.official_runtime()
    if (policy['trainerArgv'][0] != runtime or model is None or not _same_model(grant, policy, model)
            or heal._approved_interpreter_hash(root, runtime) != file_sha(os.path.realpath(runtime))):
        raise ValueError('renewal_runtime_changed')
    return grant, accepted, journal, model


def _previous_bundle(row, *, cache_bytes=True):
    if set(row) != {'host', 'root', 'version', 'manifestSha256', 'adapterSha256', 'codeSha256', 'executableSha256'}:
        raise ValueError('renewal_previous_bundle_invalid')
    host, root = row['host'], Path(row['root'])
    if host not in ('claude', 'codex') or not root.is_absolute() or version_key(row['version']) is None:
        raise ValueError('renewal_previous_bundle_invalid')
    if cache_bytes and os.path.lexists(root):
        root = scope._path(root, directory=True)
        files, fingerprint = scope._code_snapshot(root, Path.home())
        manifest = root/('.'+host+'-plugin/plugin.json')
        if (scope.proposal_sha256(files) != row['codeSha256']
                or scope.proposal_sha256(fingerprint) != row['executableSha256']
                or file_sha(scope._path(manifest)) != row['manifestSha256']
                or files.get('learning/context_learning/adapter.py') != row['adapterSha256']):
            raise ValueError('renewal_previous_bundle_changed')


def _matches_release(row, binding, release):
    return (all(row.get(key) == release[key] for key in ('version', 'codeSha256', 'executableSha256', 'adapterSha256'))
            and row['manifestSha256'] == release[row['host']]
            and binding['codeSha256'] == release['codeSha256'])


def _official_user_cache(row, projection):
    from memvane.learning.context_learning import adapter_binding

    host = row['host']
    expected_root = Path.home()/('.'+host)/'plugins/cache'/adapter_binding.MARKETPLACE/'memvane'/row['version']
    market = projection['marketplace']
    return (projection['host'] == host and row['root'] == str(expected_root)
            and market['id'] == adapter_binding.MARKETPLACE
            and adapter_binding._official_source(market['source'])
            and projection['scope'] == 'user' and projection['projectPath'] is None)


def _legacy(row, binding, projection):
    if not _official_user_cache(row, projection) or not _matches_release(row, binding, LEGACY_RELEASE):
        raise ValueError('renewal_legacy_provenance_unproved')


def _previous_provenance(old, current, binding, projection):
    """Exact published provenance for an overwritten same-host official cache."""
    same_cache = all(current[key] == old[key] for key in ('root', 'version', 'host'))
    replaced_code = (current['codeSha256'], current['executableSha256']) != (
        old['codeSha256'], old['executableSha256'])
    if (same_cache and replaced_code and binding.get('hostRegistry') == projection
            and _official_user_cache(old, projection)
            and any(_matches_release(old, binding, release) for release in PUBLISHED_PREDECESSORS)):
        return True
    _previous_bundle(old)
    return False


def _unchanged_same_version(project, old, current, binding, fresh):
    if current['host'] != old['host']:
        selected, old_projection = host_self.selection(project, host=old['host'])
        if (selected != [{'host': old['host'], 'root': old['root']}]
                or old_projection != binding['hostRegistry']
                or current['codeSha256'] != old['codeSha256']
                or current['executableSha256'] != old['executableSha256']):
            raise ValueError('renewal_same_version_changed')
    elif fresh != binding:
        raise ValueError('renewal_same_version_changed')


def _validate_previous_source(old, current, binding, projection, journal, previous):
    """Validate the accepted source and binding to the executing host projection."""
    if host_self.is_legacy(binding.get('hostRegistry')):
        if (journal['plan']['installations'] != previous
                or journal['profileProposal']['codeSha256'] != binding['codeSha256']):
            raise ValueError('renewal_legacy_provenance_unproved')
        _legacy(old, binding, projection)
        return True
    if binding.get('hostRegistry') != projection:
        if current['host'] == old['host']:
            raise ValueError('renewal_source_changed')
        from memvane.learning.context_learning.adapter_binding import _official_source
        previous_projection = binding.get('hostRegistry', {})
        previous_market = previous_projection.get('marketplace', {})
        market = projection['marketplace']
        # Claude records the official repository as {github, repo} and Codex
        # as {git, url}: across hosts both must name it, not match as objects.
        if (previous_projection.get('schema') != host_self.SCHEMA
                or previous_market.get('id') != market['id']
                or not _official_source(previous_market.get('source'))
                or not _official_source(market['source'])
                or previous_projection.get('scope') != projection['scope']
                or previous_projection.get('projectPath') != projection['projectPath']):
            raise ValueError('renewal_source_changed')
    return False


def _upgrade_provenance(old, current, binding, projection, upgrade):
    previous_projection = binding.get('hostRegistry', {})
    if not (upgrade and previous_projection.get('schema') == host_self.SCHEMA
            and _official_user_cache(old, previous_projection)):
        return _previous_provenance(old, current, binding, projection), None
    try:
        _previous_bundle(old)
    except ValueError as exc:
        if str(exc) != 'renewal_previous_bundle_changed':
            raise
        return False, str(exc)
    return False, None


def plan(project, root, values, *, notes=None):
    """Return all five target values; authority fields must be identical."""
    grant, accepted, journal, model = _authority(project, root, values)
    binding = grant['binding']
    previous = binding.get('installations')
    if not isinstance(previous, list) or len(previous) != 1:
        raise ValueError('renewal_previous_bundle_invalid')
    old = previous[0]
    _previous_bundle(old, cache_bytes=False)
    if binding.get('codeSha256') != old['codeSha256']:
        raise ValueError('renewal_previous_bundle_invalid')
    try:
        rows, projection = host_self.selection(project)
    except ValueError as exc:
        if str(exc) not in ('history_project_claude_record_missing', 'history_project_codex_record_missing',
                            'history_project_claude_ambiguous', 'history_project_codex_ambiguous'):
            raise
        raise ValueError('renewal_execution_changed') from exc
    if rows[0]['root'] != str(bundle_adapter.running_adapter().parents[3]):
        raise ValueError('renewal_execution_changed')
    # Current source is proved independently of version and old cache presence.
    heal._official(bundle_adapter.running_adapter(), Path.home(), None)
    policy = deepcopy(values['shared-policy.json'])
    policy['trainerArgv'][1] = str(bundle_adapter.running_adapter())
    moved = model != policy['trainerArgv'][2]
    policy['trainerArgv'][2] = model
    fresh = scope._binding(project, root, policy, rows, local_only=True, policy_disk=policy)
    current = fresh['installations'][0]
    before, after = version_key(old['version']), version_key(current['version'])
    if after < before:
        raise ValueError('renewal_owner_newer')
    legacy = _validate_previous_source(old, current, binding, projection, journal, previous)
    replacement, diagnostic = _upgrade_provenance(old, current, binding, projection, after > before and not legacy)
    if moved:
        # Only the path: ``modelIdentitySha256`` stays in the comparison below.
        binding = {**binding, 'modelDir': fresh['modelDir']}
    if _without(binding, BINDING_DERIVED) != _without(fresh, BINDING_DERIVED):
        raise ValueError('renewal_binding_changed')
    if moved and after == before and not replacement and not legacy:
        _unchanged_same_version(project, old, current, {**binding, 'policySha256': fresh['policySha256']}, fresh)
    elif after == before and not replacement:
        if not legacy:
            _unchanged_same_version(project, old, current, binding, fresh)
            return None
        if current['host'] != old['host']:
            raise ValueError('renewal_owner_newer')
        if (current['codeSha256'] != old['codeSha256']
                or current['executableSha256'] != old['executableSha256']):
            raise ValueError('renewal_same_version_changed')
    new_grant = {**grant, 'binding': fresh}
    live = deepcopy(values['live-selector.json'])
    live['trainerArgv'] = list(policy['trainerArgv'])
    new_profile = {**accepted, 'runtimeApprovalSha256': scope.proposal_sha256(new_grant),
                   'policySha256': sha(raw(policy)), 'livePolicySha256': sha(raw(live)),
                   'trainerArgv': policy['trainerArgv'], 'codeSha256': fresh['codeSha256']}
    # Explicit non-expansion CAS: only binding and the enumerated derived
    # profile fields differ. Whole cohort, operations, choice and expiry stay.
    if (_without(grant, {'binding'}) != _without(new_grant, {'binding'})
            or _without(accepted, PROFILE_DERIVED) != _without(new_profile, PROFILE_DERIVED)):
        raise ValueError('renewal_authority_expansion')
    envelope = {'acceptedSha256': profile.digest(new_profile), 'proposal': new_profile}
    if notes is not None and diagnostic is not None:
        notes.append(diagnostic)
    return {'shared-policy.json': policy, 'live-selector.json': live,
            scope.NAME: {'acceptedSha256': scope.proposal_sha256(new_grant), 'proposal': new_grant},
            profile.INSTALL: {**envelope, 'phase': 'activated'}, profile.NAME: envelope}
