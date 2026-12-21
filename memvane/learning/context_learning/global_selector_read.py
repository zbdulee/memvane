"""Read-only inspection, case collection, eligibility, and rotation state for the global selector."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

from memvane.kernel.errors import _query_only_uri
from memvane.kernel.resource_deferred import ResourceDeferred

from . import global_selector_apply as apply_mod
from . import global_selector_rules as rules
from . import global_selector_wake as wake
from . import resident
from .contracts import digest
from .dataset import read_private_json
from .local_cycle import _hash

MAX_LIVE_SELECTION_DIRS = 256
# Read failures that a concurrent writer causes and the next read does not repeat.
TRANSIENT_READS = ('input_changed',)
RENEWAL_READS = frozenset(('project_scope_installation_changed', 'history_project_codex_record_missing',
                           'project_scope_renewal_pending'))


class NamespaceRenewalPending(ResourceDeferred):
    """One namespace cannot be used until its owner settles renewal."""


def _private_db(path: Path) -> Path:
    info = os.lstat(path)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise ValueError('unsafe_global_database')
    return path


def _open_project_db(ns_root: Path):
    from . import shared
    path = _private_db(Path(ns_root) / shared.DATABASE_NAME)
    db = sqlite3.connect(_query_only_uri(path), uri=True, timeout=1)
    db.execute('PRAGMA query_only=ON')
    return db


def _family_id(model_sha: str, base_sha: str, view: str) -> str:
    return rules.sha256_json([model_sha, base_sha, view])


def _namespace_ready(ns_root: Path) -> bool:
    from . import learning_profile, project_scope, project_worker, shared
    return (project_scope.present(ns_root) and learning_profile.present(ns_root)
            and project_worker.setup_ready(ns_root)
            and (ns_root / shared.DATABASE_NAME).is_file())


def _settings_opted_in(cfg) -> bool:
    learning_cfg = cfg.get('contextLearning', {})
    shared_cfg = cfg.get('sharedLearning', {})
    return (isinstance(learning_cfg, dict) and isinstance(shared_cfg, dict)
            and cfg.get('indexing') is not False
            and learning_cfg.get('capture') is True
            and learning_cfg.get('autoCycle') is True
            and shared_cfg.get('enabled') is True
            and shared_cfg.get('autoApply') is not False
            and shared_cfg.get('globalSelector') is not False)


def namespace_withdrawn(ns_root, project=None, *, home=None):
    """Only a completed, matching install restore proves a missing route was withdrawn."""
    from memvane.journal.api import inspect_journal, select_route
    from memvane.kernel.memvane_paths import install_root
    from memvane.learning.default_enrollment import BINDING
    from memvane.settings.types import carried_from

    try:
        binding = read_private_json(ns_root / BINDING)
        bound_project = binding['projectRoot']
        if project is not None and str(project) != bound_project:return False
        identity = carried_from(ns_root.parent.parent, bound_project, ns_root, binding)
        if identity is None:return False
        route = select_route(bound_project, action='update', linked=False)
        if (route.get('state'), route.get('reason')) != ('legacy', 'no_route_record'):return False
        restored = inspect_journal(install_root(identity, home=home) / 'journal.sqlite')
        return (restored.get('state'), restored.get('installId'), restored.get('projectRoot')) == (
            'restored', identity, bound_project)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return False


def _verified_namespace(ns_root, *, fresh_inventory, strict, target_family):
    from memvane.learning import default_enrollment
    from . import adapter, learning_profile, project_scope, shared
    ns_root = resident._private_state(ns_root)
    if not _namespace_ready(ns_root):
        return None  # A directory without a complete namespace is not an inventory member.
    envelope = project_scope._envelope(ns_root)
    project = Path(envelope['projectRoot']).resolve(strict=True)
    if target_family is not None:
        binding = envelope['binding']
        authorized_family = _family_id(binding['modelIdentitySha256'], binding['baseArtifactSha256'],
                                       binding['modelInputView'])
        if authorized_family != target_family:raise ValueError('global_family_mismatch')
    ns_policy = shared._policy(ns_root)
    if (ns_policy.get('_runtime_authorization_v2') is not True
            or ns_policy.get('modelInputView') != adapter.EDIT_INPUT_VIEW):
        raise ValueError('runtime_authorization_unavailable')
    model_sha = adapter.model_identity(ns_policy['trainerArgv'][2])
    base_sha = _hash(ns_policy['baseArtifact'])
    family = _family_id(model_sha, base_sha, ns_policy['modelInputView'])
    if target_family is not None and family != target_family:
        raise ValueError('global_family_mismatch')
    kind = default_enrollment.profile_kind(ns_root, project, ns_policy)
    cfg = (shared._current_config(ns_root, project, strict=True) if strict else
           shared._current_config(ns_root, project))
    if kind not in ('default-teacher', 'default-local'):
        raise ValueError('profile_not_default')
    if cfg is None or not _settings_opted_in(cfg):
        raise ValueError('project_settings_disabled')
    grant = project_scope.require(ns_root, ns_policy, 'local_train', fresh_inventory=fresh_inventory)
    profile = learning_profile.require(ns_root, ns_policy, 'local_train')
    if profile.get('localTrain') is not True or profile.get('autoApply') is not True:
        raise ValueError('profile_training_disabled')
    return {
        'project': project, 'ns_root': ns_root, 'cfg': cfg, 'policy': ns_policy,
        'grant': grant, 'profile': profile, 'kind': kind,
        'model_sha': model_sha, 'base_sha': base_sha, 'view': ns_policy['modelInputView'],
        'family': family,
    }


def _inspect_namespace(ns_root: Path, *, fresh_inventory=False, strict=False, target_family=None, excluded=None):
    """Validate one project namespace for global selector eligibility, or None."""
    try:
        return _verified_namespace(ns_root, fresh_inventory=fresh_inventory,
                                   strict=strict, target_family=target_family)
    except ResourceDeferred:
        if strict:raise
        reason = 'global_inventory_unverified'
    except ValueError as exc:
        reason = _inventory_error_reason(ns_root, exc, strict)
    except (FileNotFoundError, NotADirectoryError, PermissionError, KeyError, TypeError):
        # A missing project, an unreadable namespace, an expired or changed grant and an invalid
        # record stay until the user acts: a confirmed non-target, never a hold that the next pass
        # would repeat. A trained batch closes on such a revocation only when a pass an interval
        # later sees it again.
        reason = 'global_project_unavailable'
    except (OSError, sqlite3.Error) as exc:
        if strict and not namespace_withdrawn(ns_root):
            raise ResourceDeferred('global_inventory_unverified') from exc
        reason = 'global_project_unavailable'
    if excluded is not None:
        from memvane.diagnostics.api import code
        excluded[code(reason)] += 1
    return None


def _inventory_error_reason(ns_root, exc, strict):
    reason = str(exc)
    if not strict:
        return reason
    # A record replaced during a read is checked again on the next pass.
    if reason in TRANSIENT_READS:
        raise ResourceDeferred('global_inventory_unverified') from exc
    if reason in RENEWAL_READS:
        status = _renewal_status(ns_root, reason)
        if status == 'pending':
            raise NamespaceRenewalPending('global_inventory_unverified') from exc
        return status or reason
    return reason


def _renewal_status(ns_root, reason):
    from memvane.learning import default_enrollment, selector_maintenance
    from memvane.learning import selector_renewal_observation as observation
    from . import host_inventory, learning_profile

    path = ns_root / default_enrollment.BINDING
    if not os.path.lexists(path):
        return None
    try:
        project = read_private_json(path)['projectRoot']
        decision = selector_maintenance._selected_route(project)
        if decision is None or not default_enrollment.authorized(project, ns_root):
            return None
        # After restoration, an explicit opt-out ends the obligation even if the owner has an unpublished version.
        if (reason != 'project_scope_renewal_pending'
                and default_enrollment._opted_out(Path(project), learning_profile.effective_settings(project)) == 'disabled'):
            return 'project_settings_disabled'
        seen = observation.verdict(decision)
        if seen is not None:
            return {observation.REAPPROVAL_PENDING: observation.REAPPROVAL,
                    **dict.fromkeys(observation.REOPENED, 'pending')}.get(seen, seen)
        pending = (reason == 'project_scope_renewal_pending' or selector_maintenance._unpublished_version(decision)
                   or host_inventory.stale_project_listing('codex', project))
        if pending:
            from .global_selector_sweep import remember_target
            try:
                remember_target(ns_root, project)
            except (OSError, ValueError):
                pass  # Durable schedule recovery retains this pending inventory check.
        return 'pending' if pending else None
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, sqlite3.Error, ResourceDeferred) as exc:
        raise ResourceDeferred('global_inventory_unverified') from exc
    except (ValueError, KeyError, TypeError, RuntimeError):
        return None


def _strict_case_active(shared, entry, project, item):
    try:
        return shared._case_active(entry['ns_root'], (str(project), item[1], item[3]),
                                   cfg=entry['cfg'], create_private_state=False, strict=True)
    except ResourceDeferred:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ResourceDeferred('global_contributor_unverified') from exc


def verify_single_ref(ref, by_project):
    """Recheck one contributing gold case against its verified project entry."""
    from . import prequential, shared
    entry = by_project.get(ref['projectRoot'])
    if entry is None or str(entry['ns_root']) != ref['namespaceRoot']:
        raise ValueError('global_contributor_revoked')
    project_path, cutoff = prequential._scope(entry['project'], entry['grant'])
    with closing(_open_project_db(entry['ns_root'])) as db:
        row = db.execute(
            'SELECT ' + prequential.COLUMNS + ' FROM cases WHERE project_root=? AND request_id=?',
            (str(project_path), ref['requestId']),
        ).fetchone()
    if row is None:
        raise ValueError('global_contributor_revoked')
    admitted = prequential._admitted_row(row, ('gold',), cutoff)
    if admitted is None:
        raise ValueError('global_contributor_revoked')
    item = admitted[1]
    if (item[2] != ref['inputSha256'] or digest(item[5]) != ref['goldSha256']
            or not _strict_case_active(shared, entry, project_path, item)):
        raise ValueError('global_contributor_revoked')


def eligible_projects(*, home=None, fresh_inventory=False, target_family=None, strict=False,
                      diagnostics_root=None, pending_renewals=None):
    """Discover all eligible default-enrolled projects compatible with one model family."""
    from .runtime_setup import learning_state_base
    parent = learning_state_base(home) / 'live-selection'
    excluded = Counter() if diagnostics_root is not None else None
    try:
        found = _inventory_projects(parent, fresh_inventory, target_family, strict, excluded, pending_renewals)
    except (ResourceDeferred, OSError, sqlite3.Error) as exc:
        _diagnose_inventory(diagnostics_root, 'deferred', reason=exc)
        raise
    _diagnose_inventory(diagnostics_root, 'resolved', eligibleProjects=len(found), excludedProjectsByReason=excluded)
    return found


def _diagnose_inventory(root, outcome, **fields):
    if root is not None:
        from memvane.diagnostics.api import emit
        # Diagnostic only. Inventory results and retry decisions survive a missed event.
        emit('learning.global_selector', state_root=root, phase='inventory', outcome=outcome, **fields)


def _inventory_projects(parent, fresh_inventory, target_family, strict, excluded, pending_renewals):
    if not parent.is_dir() or parent.is_symlink():
        return []
    found, seen_projects = [], set()
    # The bound is deterministic: entries past it are neither selected nor revocation evidence.
    entries = sorted(parent.iterdir(), key=lambda item: item.name)
    for entry in entries[:MAX_LIVE_SELECTION_DIRS]:
        if entry.is_symlink() or not entry.is_dir():
            continue
        item = _enumerated_namespace(entry, fresh_inventory, strict, target_family, excluded, pending_renewals)
        if item is None:
            continue
        key = str(item['project'])
        if key in seen_projects:
            continue
        if target_family is None:
            target_family = item['family']
        if item['family'] != target_family:
            if excluded is not None:excluded['global_family_mismatch'] += 1
            continue
        seen_projects.add(key)
        found.append(item)
    return found


def _enumerated_namespace(entry, fresh_inventory, strict, target_family, excluded, pending_renewals):
    try:
        return _inspect_namespace(entry, fresh_inventory=fresh_inventory, excluded=excluded,
                                  strict=strict, target_family=target_family if strict else None)
    except NamespaceRenewalPending:
        if excluded is not None:excluded['global_inventory_unverified'] += 1
        if pending_renewals is not None:pending_renewals.add(str(entry))
        return None


def _collect_project_cases(entry, *, strict=False):
    from . import prequential, shared
    project, ns_root, grant, cfg = entry['project'], entry['ns_root'], entry['grant'], entry['cfg']
    project_path, cutoff = prequential._scope(project, grant)
    collected = []
    with closing(_open_project_db(ns_root)) as db:
        rows = db.execute(
            'SELECT ' + prequential.COLUMNS + ' FROM cases WHERE project_root=? ORDER BY captured_at,request_id',
            (str(project_path),),
        ).fetchall()
    for raw in rows:
        admitted = prequential._admitted_row(raw, ('gold',), cutoff)
        if admitted is None:
            continue
        row = admitted[1]
        if not shared._case_active(ns_root, (str(project_path), row[1], row[3]),
                                   cfg=cfg, create_private_state=False, **({'strict': True} if strict else {})):
            continue
        gold_sha = digest(row[5])
        payload = {k: v for k, v in shared._case(row[:6]).items() if k != 'project_key'}
        collected.append({
            'project_root': str(project_path),
            'namespace_root': str(ns_root),
            'request_id': row[1],
            'input_sha256': row[2],
            'gold_sha256': gold_sha,
            'captured_at': row[11],
            'evidence_key': rules.case_evidence_key(
                str(project_path), row[1], row[2], gold_sha, entry['family']),
            'train_payload': payload,
        })
    return collected


def collect_gold_cases(projects, *, strict=False):
    """Collect active, consented, non-tombstoned gold cases across eligible projects."""
    all_cases = []
    for entry in projects:
        try:
            all_cases.extend(_collect_project_cases(entry, **({'strict': True} if strict else {})))
        except ResourceDeferred:
            if strict:raise
        except (OSError, ValueError, sqlite3.Error) as exc:
            if strict:raise ResourceDeferred('global_gold_unverified') from exc
            continue
    return sorted(all_cases, key=lambda item: (item['captured_at'], item['project_root'], item['request_id']))


def _schedule_summary(schedule):
    if not isinstance(schedule, dict):
        return None
    def fmt(key):
        val = schedule.get(key)
        return rules.format_completed_at(val) if rules.finite_timestamp(val) else None
    return {
        'checkIntervalSeconds': schedule.get('checkIntervalSeconds', rules.CHECK_INTERVAL_SECONDS),
        'lastCheckAt': fmt('lastCheckAtEpoch'),
        'nextCheckAt': fmt('nextCheckAtEpoch'),
        'lastTrainedAt': fmt('lastTrainedAtEpoch'),
    }


def _pending_summary(groot: Path, *, tz=None):
    try:
        row = apply_mod.read_journal(groot)
    except (OSError, ValueError):
        return None
    if row is None or row['phase'] in ('activated', 'rejected'):
        return None
    summary = rules.pointer_summary(row['new_pointer'], tz=tz)
    return {'phase': row['phase'], 'cycle_id': row['cycle_id'], **(summary or {})}


def _recent_cycles(groot: Path, *, tz=None):
    path = Path(groot) / rules.DATABASE_NAME
    if not os.path.lexists(path):
        return []
    _private_db(path)
    rows = []
    with closing(sqlite3.connect(_query_only_uri(path), uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='global_cycles'").fetchone():
            return []
        for cid, status, started, finished, completed, job_status, reason in db.execute(
                'SELECT c.cycle_id,c.status,c.started_at,c.finished_at,c.completed_at,j.status,j.reason '
                'FROM global_cycles c LEFT JOIN global_jobs j ON j.job_id=c.cycle_id '
                'ORDER BY c.started_at DESC,c.rowid DESC LIMIT 10'):
            completed_iso = rules.format_completed_at(completed) if rules.finite_timestamp(completed) else None
            effective = rules.effective_job_status(job_status, status, reason)
            if effective in ('deferred_priority','deferred_resource','deferred_recovery','superseded'):
                status = effective
            rows.append({
                'cycleId': cid, 'status': status,
                'startedAt': rules.format_completed_at(started) if rules.finite_timestamp(started) else None,
                'finishedAt': rules.format_completed_at(finished) if rules.finite_timestamp(finished) else None,
                'completedAt': completed_iso,
                'completedDate': rules.local_date_string(completed_iso, tz=tz),
                'displayName': rules.format_model_display_name(cid, completed_iso, tz=tz),
            })
    return rows


def _pointer_family(groot):
    try:
        pointer = apply_mod.read_pointer(groot)
    except (OSError, ValueError):
        return None
    if pointer is None:return None
    return _family_id(pointer['model_identity_sha256'], pointer['base_artifact_sha256'], pointer['model_input_view'])


def _current_job(groot):
    path = groot / rules.DATABASE_NAME
    if not os.path.lexists(path):return None
    _private_db(path)
    with closing(sqlite3.connect(_query_only_uri(path), uri=True, timeout=1)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'global_jobs', 'global_cycles'} <= tables:return None
        row = db.execute('SELECT j.job_id,j.status,c.status,j.reason,j.retry_at '
                         'FROM global_jobs j LEFT JOIN global_cycles c ON j.job_id=c.cycle_id '
                         'ORDER BY j.created_at DESC,j.rowid DESC LIMIT 1').fetchone()
        resume = wake.resume_at(db, row[0], _pointer_family(groot)) if row is not None else None
    if row is None:return None
    job_id, status, cycle_status, reason, retry_at = row
    from .trainer_footprint import OVER_CAP
    return {'cycleId': job_id, 'status': rules.effective_job_status(status, cycle_status, reason),
            'retryAt': rules.format_completed_at(retry_at) if rules.finite_timestamp(retry_at) else None,
            # A trainer-failure block shows when it trains again; the wait owes no compute wake.
            'resumeAt': rules.format_completed_at(resume) if resume is not None else None,
            # Only the fixed code of a stop the user can act on is shown, never a free-form reason.
            'blockedReason': OVER_CAP if (status, reason) == ('blocked', OVER_CAP) else None}


def _inspect_envelope(status: str, **extra) -> dict:
    return {
        'status': status, 'scope': 'global', 'policy': dict(rules.POLICY_SUMMARY),
        'active': None, 'pending': None, 'schedule': None, 'recentCycles': [], 'currentJob': None, **extra,
    }


def inspect_global_state(groot: Path, *, tz=None):
    """Read-only inspection of the account-global selector; never writes or raises."""
    try:
        groot = Path(groot)
        if not os.path.lexists(groot):
            return _inspect_envelope('absent')
        groot = resident._private_state(groot)
        active = None
        try:
            pointer = apply_mod.readable(groot)
            active = rules.pointer_summary(pointer, tz=tz) if pointer else None
        except (OSError, ValueError):
            active = None
        return _inspect_envelope(
            'read', active=active, pending=_pending_summary(groot, tz=tz),
            schedule=_schedule_summary(apply_mod.read_schedule(groot)),
            recentCycles=_recent_cycles(groot, tz=tz), currentJob=_current_job(groot),
        )
    except Exception as exc:
        code = str(exc)
        err = code if code.replace('_', '').isalnum() and code.islower() and len(code) <= 80 else type(exc).__name__
        return _inspect_envelope('unreadable', error=err)


def _db_rotation_state(groot: Path, project_str: str):
    consumed, protected, consumed_sig, inflight_sig = set(), set(), [0, 0], []
    all_consumed_keys = set()
    db_path = groot / rules.DATABASE_NAME
    if not os.path.lexists(db_path):
        return consumed, protected, consumed_sig, inflight_sig
    _private_db(db_path)
    with closing(sqlite3.connect(_query_only_uri(db_path), uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {'global_consumption', 'global_cycles'} <= tables:
            all_consumed_keys = {
                r[0] for r in db.execute(
                    'SELECT gc.evidence_key FROM global_consumption gc '
                    "JOIN global_cycles c ON c.cycle_id = gc.job_id "
                    "WHERE c.status = 'applied'"
                )
            }
            rows = db.execute(
                'SELECT gc.request_id, gc.input_sha256, gc.rowid FROM global_consumption gc '
                "JOIN global_cycles c ON c.cycle_id = gc.job_id "
                "WHERE gc.project_root = ? AND c.status = 'applied'",
                (project_str,),
            ).fetchall()
            consumed = {(r[0], r[1]) for r in rows}
            consumed_sig = [len(rows), max((r[2] for r in rows), default=0)]
        if 'global_jobs' in tables:
            placeholders = ','.join('?' * len(rules.OPEN_JOB_STATUSES))
            for job_id, family, raw_manifest, status in db.execute(
                    "SELECT job_id, family, manifest, status FROM global_jobs "
                    f"WHERE status IN ({placeholders}) ORDER BY job_id", rules.OPEN_JOB_STATUSES):
                manifest = json.loads(raw_manifest)
                refs = manifest.get('sourceRefs') or ()
                if not rules.job_refs_resumable(family, refs, all_consumed_keys):
                    continue
                inflight_sig.append([job_id, status])
                for ref in refs:
                    if ref.get('projectRoot') == project_str and isinstance(ref.get('requestId'), str):
                        protected.add(ref['requestId'])
    return consumed, protected, consumed_sig, inflight_sig


def rotation_membership(groot: Path, project):
    """Read-only ``(consumed_pairs, protected_request_ids, signature_token)`` for case rotation."""
    groot = Path(groot)
    if not os.path.lexists(groot):
        return set(), set(), None
    groot = resident._private_state(groot)
    project_str = str(Path(project).resolve())
    consumed, protected, consumed_sig, inflight_sig = _db_rotation_state(groot, project_str)
    journal = apply_mod.read_journal(groot)
    pending_id = None
    if journal is not None and journal['phase'] not in ('activated', 'rejected'):
        pending_id = journal['apply_id']
        for ref in journal.get('source_refs') or ():
            if ref.get('projectRoot') == project_str and isinstance(ref.get('requestId'), str):
                protected.add(ref['requestId'])
    token = {'consumed': consumed_sig, 'pending': pending_id, 'inflight': inflight_sig}
    return consumed, protected, token


def project_uses_global(config) -> bool:
    from . import learning_profile
    shared_cfg = config.get('sharedLearning', {}) if isinstance(config, dict) else {}
    return (isinstance(shared_cfg, dict) and shared_cfg.get('enabled') is True
            and shared_cfg.get('profile') == learning_profile.SCHEMA
            and shared_cfg.get('autoApply') is not False
            and shared_cfg.get('globalSelector') is not False)


_MODEL_IDENTITY_CACHE = {}
_MODEL_IDENTITY_CACHE_LIMIT = 64


def _model_file_stamps(model_dir: Path):
    from . import adapter
    if not model_dir.is_dir():
        raise ValueError('missing_local_model_dir')
    short_stamps, full_stamps = [], {}
    for name in adapter.MODEL_FILES:
        path = model_dir / name
        if not path.is_file():
            raise ValueError('missing_local_model_file:' + name)
        info = path.stat()
        short_stamps.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        full_stamps[name] = [
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_nlink,
        ]
    return tuple(short_stamps), full_stamps


def _manifest_model_identity(proj_state: Path, model_dir: Path, full_stamps: dict):
    from memvane.kernel.persistent_identity import persistent_identity_equal
    from . import adapter, inference_identity
    paths = [proj_state / name for name in (inference_identity.BINDING, inference_identity.RECEIPT, inference_identity.MANIFEST)]
    if not all(os.path.lexists(path) for path in paths):
        return None
    try:
        binding, receipt, manifest = (read_private_json(path) for path in paths)
        if (binding != {'schema': inference_identity.SCHEMA, 'receipt_sha256': inference_identity._sha(receipt)}
                or receipt.get('schema') != inference_identity.SCHEMA
                or Path(receipt.get('model_dir', '')).resolve(strict=False) != model_dir
                or receipt.get('manifest_sha256') != inference_identity._sha(manifest)):
            return None
        files = {}
        for name in adapter.MODEL_FILES:
            entry = manifest.get(str(model_dir / name))
            if (not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[1], str)
                    or not persistent_identity_equal(entry[0], full_stamps[name], device_index=0)):
                return None
            files[name] = entry[1]
        sha = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        verified = receipt.get('verified') if isinstance(receipt.get('verified'), dict) else {}
        return sha if sha == verified.get('base_model_sha256') else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _cache_model_identity(key: str, stamps: tuple, sha: str):
    if len(_MODEL_IDENTITY_CACHE) >= _MODEL_IDENTITY_CACHE_LIMIT and key not in _MODEL_IDENTITY_CACHE:
        _MODEL_IDENTITY_CACHE.clear()
    _MODEL_IDENTITY_CACHE[key] = (stamps, sha)


def _current_model_identity(proj_state: Path, model_dir_raw: str) -> str:
    """Resolve current local model identity with stat-stamp & inference-manifest reuse."""
    from . import adapter
    if not isinstance(model_dir_raw, str) or not Path(model_dir_raw).is_absolute():
        raise ValueError('missing_local_model_dir')
    if getattr(adapter.model_identity, '__module__', None) != adapter.__name__:
        return adapter.model_identity(model_dir_raw)
    model_dir = Path(model_dir_raw).resolve(strict=True)
    stamps, full_stamps = _model_file_stamps(model_dir)
    key = str(model_dir)
    cached = _MODEL_IDENTITY_CACHE.get(key)
    if cached is not None and cached[0] == stamps:
        return cached[1]
    manifest_sha = _manifest_model_identity(proj_state, model_dir, full_stamps)
    if manifest_sha is not None and _model_file_stamps(model_dir)[0] == stamps:
        _cache_model_identity(key, stamps, manifest_sha)
        return manifest_sha
    sha = adapter.model_identity(str(model_dir))
    if _model_file_stamps(model_dir)[0] == stamps:
        _cache_model_identity(key, stamps, sha)
    else:
        _MODEL_IDENTITY_CACHE.pop(key, None)
    return sha


def _global_model_compatible(proj_state: Path, pointer: dict, *, policy=None) -> bool:
    from . import shared
    try:
        pol = policy if isinstance(policy, dict) else read_private_json(proj_state / shared.POLICY_NAME)
        live = read_private_json(proj_state / 'live-selector.json')
        argv = live.get('trainerArgv') if isinstance(live, dict) else None
        if not (isinstance(argv, list) and len(argv) == 3 and isinstance(argv[2], str)):
            return False
        if pol.get('modelInputView') != pointer['model_input_view']:
            return False
        return _current_model_identity(proj_state, argv[2]) == pointer['model_identity_sha256']
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _selection_check(proj_state: Path, project: Path):
    from . import learning_profile
    try:
        return (True, None) if learning_profile.selection_enabled(proj_state, project) else (False, 'selector_disabled')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        code = str(exc)
        safe = code if code.replace('_', '').isalnum() and code.islower() and len(code) <= 80 else type(exc).__name__
        return False, safe


def _selector_status(kind, scope, *, manual=False, uses_global=False, selection=False, reason=None):
    return {'profileKind': kind, 'selectorScope': scope, 'manualSelectionAllowed': manual,
            'usesGlobal': uses_global, 'selectionEnabled': selection, 'reason': reason}


def _reapproval_reason(proj_state, project):
    from memvane.learning import default_enrollment, selector_maintenance
    from memvane.learning import selector_renewal_observation as observation
    from . import learning_profile

    if not os.path.lexists(proj_state / learning_profile.RENEWAL):
        return None
    try:
        decision = selector_maintenance._selected_route(project)
        if decision is None or not default_enrollment.authorized(project, proj_state):
            return None
        row = observation.read(decision)
    except (ResourceDeferred, OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return None
    if row is not None and row['reason'] in (observation.REAPPROVAL, observation.REAPPROVAL_PENDING):
        return observation.REAPPROVAL
    return None


def project_selector_status(groot: Path, proj_state, config, project_root):
    """Read-only selector eligibility matching Recall (``selection_read`` + ``active_for_project``)."""
    from memvane.learning import default_enrollment
    from . import learning_profile
    proj_state, project = Path(proj_state), Path(project_root).resolve(strict=True)
    kind = default_enrollment.profile_kind_readonly(proj_state, project)
    shared_cfg = config.get('sharedLearning', {}) if isinstance(config, dict) else {}
    uses_profile = isinstance(shared_cfg, dict) and shared_cfg.get('profile') == learning_profile.SCHEMA
    selection_ok, reason = _selection_check(proj_state, project) if uses_profile else (True, None)
    if kind not in ('default-teacher', 'default-local'):
        if uses_profile and not selection_ok and kind == 'explicit':
            return _selector_status(kind, 'disabled', manual=True, selection=False, reason=reason)
        return _selector_status(kind, 'project', manual=True, selection=selection_ok)
    if not selection_ok:
        return _selector_status(kind, 'disabled', selection=False,
                                reason=_reapproval_reason(proj_state, project) or reason)
    if not project_uses_global(config):
        return _selector_status(kind, 'project', selection=True, reason='global_selector_opted_out')
    try:
        pointer = apply_mod.readable(groot)
    except (OSError, ValueError):
        pointer = None
    if pointer is not None and not _global_model_compatible(proj_state, pointer):
        return _selector_status(kind, 'project', selection=True, reason='global_model_incompatible')
    return _selector_status(kind, 'global', uses_global=True, selection=True)


def active_for_project(groot: Path, proj_state, config, project_root):
    """Return the active global pointer if ``project_root`` may read it, else None."""
    from memvane.learning import default_enrollment
    from . import learning_profile, shared
    try:
        project = Path(project_root).resolve(strict=True)
        proj_state = Path(proj_state)
        cfg = config if config is not None else shared._current_config(proj_state, project)
        if not project_uses_global(cfg) or not learning_profile.selection_enabled(proj_state, project):
            return None
        policy = read_private_json(proj_state / shared.POLICY_NAME)
        if default_enrollment.profile_kind(proj_state, project, policy) not in ('default-teacher', 'default-local'):
            return None
        pointer = apply_mod.readable(groot)
        if pointer is None or not _global_model_compatible(proj_state, pointer, policy=policy):
            return None
        return pointer
    except (OSError, ValueError, KeyError, TypeError):
        return None
