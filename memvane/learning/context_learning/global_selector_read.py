"""Read-only inspection, case collection, eligibility, and rotation state for the global selector."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat

from memvane.kernel.errors import _query_only_uri

from . import global_selector_apply as apply_mod
from . import global_selector_rules as rules
from . import resident
from .contracts import digest
from .dataset import read_private_json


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


def _collect_project_cases(entry):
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
                                   cfg=cfg, create_private_state=False):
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


def collect_gold_cases(projects):
    """Collect active, consented, non-tombstoned gold cases across eligible projects."""
    all_cases = []
    for entry in projects:
        try:
            all_cases.extend(_collect_project_cases(entry))
        except (OSError, ValueError, sqlite3.Error):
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
        for cid, status, started, finished, completed in db.execute(
                'SELECT cycle_id, status, started_at, finished_at, completed_at '
                'FROM global_cycles ORDER BY started_at DESC LIMIT 10'):
            completed_iso = rules.format_completed_at(completed) if rules.finite_timestamp(completed) else None
            rows.append({
                'cycleId': cid, 'status': status,
                'startedAt': rules.format_completed_at(started) if rules.finite_timestamp(started) else None,
                'finishedAt': rules.format_completed_at(finished) if rules.finite_timestamp(finished) else None,
                'completedAt': completed_iso,
                'completedDate': rules.local_date_string(completed_iso, tz=tz),
                'displayName': rules.format_model_display_name(cid, completed_iso, tz=tz),
            })
    return rows


def _inspect_envelope(status: str, **extra) -> dict:
    return {
        'status': status, 'scope': 'global', 'policy': dict(rules.POLICY_SUMMARY),
        'active': None, 'pending': None, 'schedule': None, 'recentCycles': [], **extra,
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
            recentCycles=_recent_cycles(groot, tz=tz),
        )
    except Exception as exc:
        code = str(exc)
        err = code if code.replace('_', '').isalnum() and code.islower() and len(code) <= 80 else type(exc).__name__
        return _inspect_envelope('unreadable', error=err)


def _db_rotation_state(groot: Path, project_str: str):
    consumed, protected, consumed_sig, inflight_sig = set(), set(), [0, 0], []
    db_path = groot / rules.DATABASE_NAME
    if not os.path.lexists(db_path):
        return consumed, protected, consumed_sig, inflight_sig
    _private_db(db_path)
    with closing(sqlite3.connect(_query_only_uri(db_path), uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {'global_consumption', 'global_cycles'} <= tables:
            rows = db.execute(
                'SELECT gc.request_id, gc.input_sha256, gc.rowid FROM global_consumption gc '
                "JOIN global_cycles c ON c.cycle_id = gc.job_id "
                "WHERE gc.project_root = ? AND c.status = 'applied'",
                (project_str,),
            ).fetchall()
            consumed = {(r[0], r[1]) for r in rows}
            consumed_sig = [len(rows), max((r[2] for r in rows), default=0)]
        if 'global_jobs' in tables:
            for job_id, raw_manifest, status in db.execute(
                    "SELECT job_id, manifest, status FROM global_jobs "
                    "WHERE status IN ('queued', 'trained', 'deferred') ORDER BY job_id"):
                inflight_sig.append([job_id, status])
                manifest = json.loads(raw_manifest)
                for ref in manifest.get('sourceRefs') or ():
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


def _global_model_compatible(proj_state: Path, pointer: dict) -> bool:
    from . import adapter, learning_profile, shared
    try:
        policy = read_private_json(proj_state / shared.POLICY_NAME)
        live = read_private_json(proj_state / 'live-selector.json')
        profile = read_private_json(proj_state / learning_profile.NAME)['proposal']
        argv = live.get('trainerArgv') if isinstance(live, dict) else None
        if not (isinstance(argv, list) and len(argv) == 3 and Path(argv[2]).is_dir()):
            return False
        model_dir = Path(argv[2])
        if not all((model_dir / name).is_file() for name in adapter.MODEL_FILES):
            return False
        return (policy.get('modelInputView') == pointer['model_input_view']
                and profile.get('modelIdentitySha256') == pointer['model_identity_sha256'])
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
        return _selector_status(kind, 'disabled', selection=False, reason=reason)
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
    from . import adapter, learning_profile, shared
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
        if pointer is None:
            return None
        live = read_private_json(proj_state / 'live-selector.json')
        if (policy.get('modelInputView') != pointer['model_input_view']
                or adapter.model_identity(live['trainerArgv'][2]) != pointer['model_identity_sha256']):
            return None
        return pointer
    except (OSError, ValueError, KeyError, TypeError):
        return None
