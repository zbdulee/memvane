"""Account-global Selector training, 3-hour idle cadence, and read-only inspection.

Collects valid v5 ``tool_edit`` gold cases from eligible default-enrolled
projects in the local account, trains a single active Selector head once at
least one new gold case is available and idle/resource admission passes (checked
every 3 hours), verifies artifact loading, and swaps the global active pointer
atomically without mutating per-project 1.x pointers.
"""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from memvane.kernel.errors import _query_only_uri
from memvane.runtime.api import coordination_lock as _lock

from . import global_selector_apply as apply_mod
from . import global_selector_rules as rules
from . import resident
from .contracts import digest
from .dataset import read_private_json
from .local_cycle import ResourceDeferred, VerifiedLayaTrainer, _atomic_json, _hash, _safe_file
from .store import canonical

MAX_LIVE_SELECTION_DIRS = 256
_UNCERTAIN_PREFIX = 'candidate.artifact.uncertain-'


def global_root(home=None, *, create=False) -> Path:
    """Private 0700 account-global selector state directory (sibling of live-selection)."""
    from .runtime_setup import learning_state_base
    base = learning_state_base(home)
    root = base / 'global-selector'
    if create:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.mkdir(mode=0o700, exist_ok=True)
        return resident._private_state(root)
    if os.path.lexists(root):
        return resident._private_state(root)
    return root


def delegates_training(root, project, config=None) -> bool:
    """Whether a default-teacher project delegates training to the global selector."""
    del root, project
    if isinstance(config, dict):
        shared_cfg = config.get('sharedLearning')
        if isinstance(shared_cfg, dict) and shared_cfg.get('globalSelector') is False:
            return False
    return True


def _private_regular(path: Path) -> Path:
    info = os.lstat(path)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise ValueError('unsafe_global_database')
    return path


@contextmanager
def _db(groot: Path, *, read_only=False):
    path = Path(groot) / rules.DATABASE_NAME
    if read_only:
        _private_regular(path)
        with closing(sqlite3.connect(_query_only_uri(path), uri=True, timeout=1)) as db:
            db.execute('PRAGMA query_only=ON')
            yield db
        return
    if os.path.lexists(path):
        _private_regular(path)
    new = not path.exists()
    db = sqlite3.connect(path, timeout=1)
    if new:
        os.chmod(path, 0o600)
    db.execute('PRAGMA synchronous=FULL')
    db.execute('PRAGMA busy_timeout=1000')
    db.execute('PRAGMA secure_delete=ON')
    db.execute(
        'CREATE TABLE IF NOT EXISTS global_jobs ('
        'job_id TEXT PRIMARY KEY, family TEXT NOT NULL, manifest TEXT NOT NULL, '
        'status TEXT NOT NULL, attempts INTEGER NOT NULL, failures INTEGER NOT NULL, '
        'retry_at REAL NOT NULL, reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS global_cycles ('
        'cycle_id TEXT PRIMARY KEY, status TEXT NOT NULL, evidence TEXT NOT NULL, '
        'started_at REAL NOT NULL, finished_at REAL, completed_at REAL)'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS global_consumption ('
        'evidence_key TEXT PRIMARY KEY, job_id TEXT NOT NULL, project_root TEXT NOT NULL, '
        'request_id TEXT NOT NULL, input_sha256 TEXT NOT NULL, consumed_at REAL NOT NULL)'
    )
    try:
        with db:
            yield db
    finally:
        db.close()


def _open_project_db(ns_root: Path):
    from . import shared
    path = Path(ns_root) / shared.DATABASE_NAME
    _private_regular(path)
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


def _inspect_namespace(ns_root: Path, *, fresh_inventory=False):
    """Validate one project namespace for global selector eligibility, or None."""
    from memvane.learning import default_enrollment
    from . import adapter, learning_profile, project_scope, shared
    try:
        ns_root = resident._private_state(ns_root)
        if not _namespace_ready(ns_root):
            return None
        project = Path(project_scope._envelope(ns_root)['projectRoot']).resolve(strict=True)
        ns_policy = shared._policy(ns_root)
        if (ns_policy.get('_runtime_authorization_v2') is not True
                or ns_policy.get('modelInputView') != adapter.EDIT_INPUT_VIEW):
            return None
        kind = default_enrollment.profile_kind(ns_root, project, ns_policy)
        cfg = shared._current_config(ns_root, project)
        if kind not in ('default-teacher', 'default-local') or cfg is None or not _settings_opted_in(cfg):
            return None
        grant = project_scope.require(ns_root, ns_policy, 'local_train', fresh_inventory=fresh_inventory)
        profile = learning_profile.require(ns_root, ns_policy, 'local_train')
        if profile.get('localTrain') is not True or profile.get('autoApply') is not True:
            return None
        model_sha = adapter.model_identity(ns_policy['trainerArgv'][2])
        base_sha = _hash(ns_policy['baseArtifact'])
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return None
    return {
        'project': project, 'ns_root': ns_root, 'cfg': cfg, 'policy': ns_policy,
        'grant': grant, 'profile': profile, 'kind': kind,
        'model_sha': model_sha, 'base_sha': base_sha, 'view': ns_policy['modelInputView'],
        'family': _family_id(model_sha, base_sha, ns_policy['modelInputView']),
    }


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


def eligible_projects(*, home=None, fresh_inventory=False, target_family=None):
    """Discover all eligible default-enrolled projects compatible with one model family."""
    from .runtime_setup import learning_state_base
    parent = learning_state_base(home) / 'live-selection'
    if not parent.is_dir() or parent.is_symlink():
        return []
    found = []
    seen_projects = set()
    entries = sorted(parent.iterdir(), key=lambda item: item.name)[:MAX_LIVE_SELECTION_DIRS]
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        item = _inspect_namespace(entry, fresh_inventory=fresh_inventory)
        if item is None:
            continue
        key = str(item['project'])
        if key in seen_projects:
            continue
        if target_family is None:
            target_family = item['family']
        if item['family'] != target_family:
            continue
        seen_projects.add(key)
        found.append(item)
    return found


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


def _verify_single_ref(ref, by_project):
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
            or not shared._case_active(entry['ns_root'], (str(project_path), item[1], item[3]),
                                       cfg=entry['cfg'], create_private_state=False)):
        raise ValueError('global_contributor_revoked')


def verify_contributors(source_refs, *, home=None, target_family=None):
    """Recheck every contributing project and gold case right before switching."""
    projects = eligible_projects(home=home, target_family=target_family)
    by_project = {str(entry['project']): entry for entry in projects}
    for ref in source_refs:
        _verify_single_ref(ref, by_project)


def _acquire_contributor_locks(stack: ExitStack, source_refs):
    from memvane.settings.api import settings_lock
    from . import learning_db, seam, shared
    pairs = sorted({(ref['projectRoot'], ref['namespaceRoot']) for ref in source_refs})
    for project_str, ns_str in pairs:
        project, ns_root = Path(project_str), Path(ns_str)
        if not project.is_dir() or not ns_root.is_dir():
            raise ValueError('global_contributor_revoked')
        stack.enter_context(settings_lock(project))
        fd = _lock(ns_root / 'learning-profile.lock')
        stack.callback(os.close, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ResourceDeferred('global_contributor_busy') from exc
        cfg = shared._current_config(ns_root, project)
        priv = seam._private_state(cfg, project, create=False) if cfg is not None else None
        db_path = priv / 'learning.sqlite3' if priv is not None else None
        if db_path is None or db_path.is_symlink() or not db_path.is_file():
            raise ValueError('global_contributor_revoked')
        try:
            db = stack.enter_context(learning_db.read_database(db_path))
            db.execute('BEGIN DEFERRED')
            db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
        except sqlite3.OperationalError as exc:
            raise ResourceDeferred('global_contributor_busy') from exc


def locked_contributor_commit(source_refs, commit_fn, *, home=None, target_family=None):
    """Serialize final contributor verification and pointer publication against revocation writers."""
    with ExitStack() as stack:
        _acquire_contributor_locks(stack, source_refs)
        verify_contributors(source_refs, home=home, target_family=target_family)
        return commit_fn()


_read_schedule = apply_mod.read_schedule
_write_schedule = apply_mod.write_schedule


def _offer_wake(groot: Path, delay: float, *, queue=None):
    clamped = max(0.0, min(float(rules.CHECK_INTERVAL_SECONDS), float(delay)))
    if queue is not None:
        return queue.offer(rules.WAKE_KIND, str(groot), delay=clamped)
    from memvane.runtime import api as runtime_work
    return runtime_work.request(rules.WAKE_KIND, str(groot), delay=clamped)


def _consumed_keys(groot: Path) -> set:
    path = Path(groot) / rules.DATABASE_NAME
    if not os.path.lexists(path):
        return set()
    with _db(groot, read_only=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='global_consumption'").fetchone():
            return set()
        return {row[0] for row in db.execute('SELECT evidence_key FROM global_consumption')}


def _quarantine_uncertain(folder: Path, artifact: Path):
    if not os.path.lexists(artifact):
        return
    try:
        suffix = _hash(artifact)[:12]
    except (OSError, ValueError):
        suffix = 'unreadable'
    target = folder / (_UNCERTAIN_PREFIX + suffix)
    os.replace(artifact, target)
    for extra in sorted(folder.glob(_UNCERTAIN_PREFIX + '*')):
        if extra != target:
            extra.unlink(missing_ok=True)


def _make_trainer(groot: Path, policy: dict, trainer_factory, *, control=None, fds=(), coord_fd=None):
    if trainer_factory is not None:
        trainer = trainer_factory(policy)
    else:
        if Path(policy['trainerArgv'][1]).resolve() != Path(__file__).with_name('adapter.py').resolve():
            raise ValueError('invalid_global_trainer')
        from . import shared
        trainer = VerifiedLayaTrainer(
            policy['trainerArgv'], proof_cache_dir=groot,
            max_seconds=policy['safetySeconds'], max_rss_mib=policy['maxRssMib'],
            pressure_probe=lambda **opts: shared.resource_report(policy, detailed=True, admission=False, **opts),
            require_monitor=True,
        )
    trainer.learning_control = control
    trainer.inherited_fds = fds
    trainer.coordination_fd = coord_fd
    return trainer


def _record_activated(groot: Path, cycle_id: str, source_cases, row: dict, now: float):
    with _db(groot) as db:
        for item in source_cases:
            db.execute(
                'INSERT OR IGNORE INTO global_consumption VALUES (?,?,?,?,?,?)',
                (item['evidence_key'], cycle_id, item['project_root'], item['request_id'], item['input_sha256'], now),
            )
        db.execute("UPDATE global_jobs SET status='applied', reason=NULL, updated_at=? WHERE job_id=?", (now, cycle_id))
        db.execute(
            "UPDATE global_cycles SET status='applied', finished_at=?, completed_at=? WHERE cycle_id=?",
            (now, row['new_pointer']['completed_at_epoch'], cycle_id),
        )
    _write_schedule(groot, last_check=now, next_check=now + rules.CHECK_INTERVAL_SECONDS, last_trained=now)


def _persist_trained_evidence(groot: Path, cycle_id: str, artifact: Path, artifact_sha: str,
                              policy: dict, source_refs: list, evidence_sha: str, trained_at: float):
    trained_evidence = {
        'artifact_path': str(artifact), 'artifact_sha256': artifact_sha,
        'train_evidence_sha256': evidence_sha, 'source_refs': source_refs,
        'contributing_projects': sorted({ref['projectRoot'] for ref in source_refs}),
        'model_input_view': policy['modelInputView'], 'trained_at_epoch': trained_at,
    }
    with _db(groot) as db:
        db.execute("UPDATE global_cycles SET status='trained', evidence=?, finished_at=? WHERE cycle_id=?",
                   (canonical(trained_evidence), trained_at, cycle_id))
        db.execute("UPDATE global_jobs SET status='trained', reason=NULL, updated_at=? WHERE job_id=?",
                   (trained_at, cycle_id))


def _train_artifact(groot: Path, folder: Path, artifact: Path, cycle_id: str, policy: dict,
                    batch: list, source_refs: list, evidence_sha: str, trainer_factory,
                    controller, report: dict, now: float, *, live_clock: bool):
    from memvane.runtime.api import admission_policy
    from .trainer_footprint import admission_view, record as record_footprint
    _quarantine_uncertain(folder, artifact)
    receipt_path = folder / 'train.json'
    if os.path.lexists(receipt_path):
        receipt_path.unlink()
    with controller.training(admission_view(groot, policy), report) as lease:
        coord_fd, _admission = lease
        control = {
            'schema': 1, 'root': str(controller.root), 'policy': admission_policy(policy),
            'namespace': digest(str(groot)), 'job_id': cycle_id,
        }
        trainer = _make_trainer(groot, policy, trainer_factory, control=control,
                                fds=(coord_fd,) if coord_fd is not None else (), coord_fd=coord_fd)
        request = {
            'schema_version': 1, 'train': [item['train_payload'] for item in batch],
            'artifact_path': str(artifact), 'manifest_sha256': evidence_sha,
            'model_input_view': policy['modelInputView'], 'learning_control': control,
        }
        answer, resources = trainer.call('train', request, receipt_path, cwd=folder)
        if isinstance(resources, dict):
            record_footprint(groot, policy['trainerArgv'], resources.get('peak_rss_mib'))
    if answer != {'schema_version': 1, 'status': 'trained'}:
        raise ValueError('invalid_global_train_result')
    artifact_sha = _hash(_safe_file(artifact))
    trained_at = time.time() if live_clock else now
    _persist_trained_evidence(groot, cycle_id, artifact, artifact_sha, policy, source_refs, evidence_sha, trained_at)
    return artifact_sha, trained_at


def _target_family(groot: Path):
    try:
        active = apply_mod.read_pointer(groot)
    except (OSError, ValueError):
        return None
    if active is None:
        return None
    return _family_id(active['model_identity_sha256'], active['base_artifact_sha256'], active['model_input_view'])


def _check_idle_and_resources(policy, controller, resource_probe):
    from . import shared
    if controller.demand():
        return False, {'ready': False, 'reason': 'inference_busy'}
    probe = resource_probe or (lambda pol: shared.resource_report(pol, detailed=True))
    report = probe(policy)
    return bool(isinstance(report, dict) and report.get('ready') is True), report


def _existing_trained(groot: Path, cycle_id: str, folder: Path, artifact: Path,
                      anchor: dict, source_refs: list, evidence_sha: str, now: float, live_clock: bool):
    with _db(groot) as db:
        row = db.execute('SELECT status, evidence, finished_at FROM global_cycles WHERE cycle_id=?', (cycle_id,)).fetchone()
    if row is not None and row[0] == 'trained':
        evidence = json.loads(row[1])
        if artifact.is_file() and _hash(artifact) == evidence.get('artifact_sha256'):
            ts = evidence.get('trained_at_epoch')
            trained_at = float(ts) if rules.finite_timestamp(ts) else float(row[2] or now)
            return evidence['artifact_sha256'], trained_at
    receipt = folder / 'train.json'
    if receipt.is_file() and artifact.is_file():
        try:
            if read_private_json(_safe_file(receipt)) == {'schema_version': 1, 'status': 'trained'}:
                sha = _hash(_safe_file(artifact))
                trained_at = float(artifact.stat().st_mtime) if live_clock else now
                _ensure_job_rows(groot, cycle_id, anchor['family'], source_refs, evidence_sha, anchor['view'], now)
                _persist_trained_evidence(groot, cycle_id, artifact, sha, anchor['policy'],
                                          source_refs, evidence_sha, trained_at)
                return sha, trained_at
        except (OSError, ValueError):
            pass
    return None, None


def _blocked_job(groot: Path, cycle_id: str):
    with _db(groot) as db:
        row = db.execute('SELECT status, reason FROM global_jobs WHERE job_id=?', (cycle_id,)).fetchone()
    if row is not None and row[0] == 'blocked':
        return {'status': 'blocked', 'reason': row[1], 'cycle_id': cycle_id}
    return None


def _ensure_job_rows(groot: Path, cycle_id: str, family: str, source_refs: list,
                     evidence_sha: str, view: str, now: float):
    with _db(groot) as db:
        if db.execute('SELECT 1 FROM global_jobs WHERE job_id=?', (cycle_id,)).fetchone() is None:
            manifest = canonical({'id': cycle_id, 'family': family, 'sourceRefs': source_refs})
            db.execute("INSERT INTO global_jobs VALUES (?,?,?,'queued',1,0,0,NULL,?,?)",
                       (cycle_id, family, manifest, now, now))
        else:
            db.execute("UPDATE global_jobs SET status='queued', attempts=attempts+1, updated_at=? WHERE job_id=?",
                       (now, cycle_id))
        if db.execute('SELECT 1 FROM global_cycles WHERE cycle_id=?', (cycle_id,)).fetchone() is None:
            db.execute("INSERT INTO global_cycles VALUES (?,'training',?,?,NULL,NULL)",
                       (cycle_id, canonical({'train_evidence_sha256': evidence_sha, 'model_input_view': view}), now))
        else:
            db.execute("UPDATE global_cycles SET status='training', finished_at=NULL WHERE cycle_id=?", (cycle_id,))


def _record_train_error(groot: Path, cycle_id: str, exc: Exception, now: float):
    deferred = isinstance(exc, ResourceDeferred)
    reason = str(exc)[:80] or type(exc).__name__
    with _db(groot) as db:
        row = db.execute('SELECT failures FROM global_jobs WHERE job_id=?', (cycle_id,)).fetchone()
        failures = (row[0] if row else 0) + (0 if deferred else 1)
        job_status = 'deferred' if deferred else ('blocked' if failures >= 3 else 'deferred')
        db.execute('UPDATE global_jobs SET status=?, failures=?, retry_at=?, reason=?, updated_at=? WHERE job_id=?',
                   (job_status, failures, now + rules.CHECK_INTERVAL_SECONDS, reason, now, cycle_id))
        db.execute("UPDATE global_cycles SET status=?, finished_at=? WHERE cycle_id=? AND status='training'",
                   ('deferred' if deferred else 'failed', now, cycle_id))
    return {'status': 'deferred_resource' if deferred else 'failed', 'reason': reason,
            'cycle_id': cycle_id, 'jobStatus': job_status}


def _journal_source_cases(journal: dict) -> list:
    ptr = journal['new_pointer']
    family = _family_id(ptr['model_identity_sha256'], ptr['base_artifact_sha256'], ptr['model_input_view'])
    return [
        {'evidence_key': rules.case_evidence_key(ref['projectRoot'], ref['requestId'],
                                                 ref['inputSha256'], ref['goldSha256'], family),
         'project_root': ref['projectRoot'], 'request_id': ref['requestId'], 'input_sha256': ref['inputSha256']}
        for ref in journal.get('source_refs') or ()
    ]


def _reconcile_activated_journal(groot: Path, now: float):
    """Idempotently sync consumption/ledger if a prior process crashed right after journal activation."""
    pointer = apply_mod.read_pointer(groot)
    if pointer is None:
        return
    row = apply_mod.read_journal(groot)
    if row is None or row.get('apply_id') != pointer['application']['id']:
        archived = groot / rules.APPLY_ARCHIVE / (pointer['application']['id'] + '.json')
        if not os.path.lexists(archived):
            return
        try:
            row = read_private_json(_safe_file(archived))
        except (OSError, ValueError):
            return
    if not rules.valid_apply_journal(row) or row['phase'] != 'activated' or row['new_pointer'] != pointer:
        return
    source_cases = _journal_source_cases(row)
    with _db(groot) as db:
        cycle = db.execute('SELECT status FROM global_cycles WHERE cycle_id=?', (row['cycle_id'],)).fetchone()
        have = {r[0] for r in db.execute('SELECT evidence_key FROM global_consumption')}
    need = {item['evidence_key'] for item in source_cases}
    if (cycle is None or cycle[0] != 'applied') or not (need <= have):
        completed = float(row['new_pointer'].get('completed_at_epoch') or now)
        _record_activated(groot, row['cycle_id'], source_cases, row, completed)


def _resume_pending_commit(groot: Path, policy: dict, load_verifier, fault, now: float, *, home=None):
    journal = apply_mod.read_journal(groot)
    if journal is None or journal['phase'] in ('activated', 'rejected'):
        return None
    if apply_mod.read_pointer(groot) != journal['new_pointer']:
        return None
    ptr = journal['new_pointer']
    family = _family_id(ptr['model_identity_sha256'], ptr['base_artifact_sha256'], ptr['model_input_view'])
    source_refs = list(journal.get('source_refs') or ())
    source_cases = _journal_source_cases(journal)
    return apply_mod.resume_committed(
        groot, policy, verifier=load_verifier, fault=fault,
        commit_with_contributors=lambda fn: locked_contributor_commit(
            source_refs, fn, home=home, target_family=family),
        on_activated=lambda row: _record_activated(groot, row['cycle_id'], source_cases, row, now),
    )


def _ensure_trained(groot: Path, anchor: dict, cycle_id: str, folder: Path, artifact: Path,
                    batch: list, fresh: list, source_refs: list, evidence_sha: str, *,
                    now: float, live_clock: bool, force_check: bool, trainer_factory,
                    resource_probe, coordinator, queue, fault):
    from memvane.runtime.api import coordinator as Coordinator
    trained_sha, trained_at = _existing_trained(
        groot, cycle_id, folder, artifact, anchor, source_refs, evidence_sha, now, live_clock)
    if trained_sha is not None:
        return (trained_sha, trained_at), None
    if not force_check:
        due, remaining = rules.schedule_due(_read_schedule(groot), now=now)
        if not due:
            _offer_wake(groot, remaining, queue=queue)
            return None, {'status': 'waiting_interval', 'freshGold': len(fresh),
                          'retryInSeconds': remaining,
                          'nextCheckAt': rules.format_completed_at(now + remaining)}
    controller = coordinator or Coordinator()
    policy = anchor['policy']
    ready, report = _check_idle_and_resources(policy, controller, resource_probe)
    if not ready:
        _write_schedule(groot, last_check=now, next_check=now + rules.CHECK_INTERVAL_SECONDS)
        _offer_wake(groot, rules.CHECK_INTERVAL_SECONDS, queue=queue)
        return None, {'status': 'deferred_resource', 'freshGold': len(fresh),
                      'nextCheckAt': rules.format_completed_at(now + rules.CHECK_INTERVAL_SECONDS),
                      'resources': report}
    (groot / 'cycles').mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    _ensure_job_rows(groot, cycle_id, anchor['family'], source_refs, evidence_sha, anchor['view'], now)
    try:
        trained_sha, trained_at = _train_artifact(
            groot, folder, artifact, cycle_id, policy, batch, source_refs,
            evidence_sha, trainer_factory, controller, report, now, live_clock=live_clock,
        )
    except Exception as exc:
        _write_schedule(groot, last_check=now, next_check=now + rules.CHECK_INTERVAL_SECONDS)
        err = _record_train_error(groot, cycle_id, exc, now)
        if err.get('jobStatus') != 'blocked':
            _offer_wake(groot, rules.CHECK_INTERVAL_SECONDS, queue=queue)
        return None, err
    fault('trained')
    return (trained_sha, trained_at), None


def _batch_metadata(anchor: dict, batch: list):
    source_refs = [
        {'projectRoot': item['project_root'], 'namespaceRoot': item['namespace_root'],
         'requestId': item['request_id'], 'inputSha256': item['input_sha256'],
         'goldSha256': item['gold_sha256']}
        for item in batch
    ]
    evidence_sha = rules.sha256_json([(item['evidence_key'], item['input_sha256']) for item in batch])
    cycle_id = rules.CYCLE_PREFIX + rules.sha256_json([anchor['family'], evidence_sha])[:20]
    contributing = sorted({item['project_root'] for item in batch})
    return source_refs, evidence_sha, cycle_id, contributing


def _record_apply_blocked(groot: Path, cycle_id: str, result: dict, now: float):
    if result.get('status') != 'apply_blocked':
        return
    with _db(groot) as db:
        db.execute("UPDATE global_jobs SET status='blocked', reason=?, updated_at=? WHERE job_id=?",
                   (result.get('reason'), now, cycle_id))
        db.execute("UPDATE global_cycles SET status='rejected', finished_at=? WHERE cycle_id=? AND status='trained'",
                   (now, cycle_id))


def _schedule_remaining_fresh(groot: Path, batch: list, fresh: list, result: dict, queue):
    if result.get('status') != 'applied':
        return
    batch_keys = {item['evidence_key'] for item in batch}
    remaining = sum(1 for item in fresh if item['evidence_key'] not in batch_keys)
    if remaining > 0:
        _offer_wake(groot, rules.CHECK_INTERVAL_SECONDS, queue=queue)
        result['remainingFreshGold'] = remaining


def _execute_cycle_locked(groot: Path, *, home, now, live_clock, force_check, trainer_factory,
                          load_verifier, resource_probe, coordinator, queue, fault):
    _reconcile_activated_journal(groot, now)
    projects = eligible_projects(home=home, target_family=_target_family(groot))
    if not projects:
        return {'status': 'no_eligible_projects'}
    anchor = projects[0]
    policy = anchor['policy']
    resumed = _resume_pending_commit(groot, policy, load_verifier, fault, now, home=home)
    if resumed is not None:
        return resumed
    cases = collect_gold_cases(projects)
    selected = rules.select_training_batch(cases, _consumed_keys(groot))
    if selected is None:
        return {'status': 'no_new_gold', 'totalGold': len(cases), 'freshGold': 0}
    batch, fresh = selected
    source_refs, evidence_sha, cycle_id, contributing = _batch_metadata(anchor, batch)
    blocked = _blocked_job(groot, cycle_id)
    if blocked is not None:
        return blocked
    folder = groot / 'cycles' / cycle_id
    artifact = folder / 'candidate.artifact'
    trained, early = _ensure_trained(
        groot, anchor, cycle_id, folder, artifact, batch, fresh, source_refs, evidence_sha,
        now=now, live_clock=live_clock, force_check=force_check, trainer_factory=trainer_factory,
        resource_probe=resource_probe, coordinator=coordinator, queue=queue, fault=fault,
    )
    if early is not None:
        return early
    trained_sha, trained_at = trained
    result = apply_mod.apply_candidate(
        groot, cycle_id=cycle_id, artifact_path=artifact, artifact_sha=trained_sha,
        policy=policy, model_sha=anchor['model_sha'], base_sha=anchor['base_sha'],
        contributing_projects=contributing, source_refs=source_refs,
        reference_state=anchor['ns_root'],
        verify_contributors=lambda: verify_contributors(source_refs, home=home, target_family=anchor['family']),
        commit_with_contributors=lambda fn: locked_contributor_commit(
            source_refs, fn, home=home, target_family=anchor['family']),
        completed_epoch=trained_at, verifier=load_verifier, fault=fault,
        on_activated=lambda row: _record_activated(groot, cycle_id, batch, row, trained_at),
    )
    _record_apply_blocked(groot, cycle_id, result, trained_at)
    _schedule_remaining_fresh(groot, batch, fresh, result, queue)
    return result


def run_cycle(*, home=None, now=None, force_check=False, trainer_factory=None,
              load_verifier=None, resource_probe=None, coordinator=None,
              queue=None, fault=lambda _: None):
    """Run one serialized global selector check, train, load-verify, and atomic switch."""
    live_clock = now is None
    now = time.time() if live_clock else float(now)
    groot = global_root(home, create=True)
    fd = _lock(groot / 'global-selector.lock')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy'}
        return _execute_cycle_locked(
            groot, home=home, now=now, live_clock=live_clock, force_check=force_check,
            trainer_factory=trainer_factory, load_verifier=load_verifier,
            resource_probe=resource_probe, coordinator=coordinator,
            queue=queue, fault=fault,
        )
    finally:
        os.close(fd)


def schedule_if_needed(*, home=None, now=None, queue=None):
    """Schedule the 3-hour global selector wake iff >= 1 fresh valid gold case exists."""
    now = time.time() if now is None else float(now)
    groot = global_root(home, create=False)
    family = _target_family(groot) if os.path.lexists(groot) else None
    projects = eligible_projects(home=home, target_family=family)
    if not projects:
        return {'status': 'no_eligible_projects', 'freshGold': 0}
    cases = collect_gold_cases(projects)
    consumed = _consumed_keys(groot) if os.path.lexists(groot) else set()
    selected = rules.select_training_batch(cases, consumed)
    if selected is None:
        return {'status': 'no_new_gold', 'totalGold': len(cases), 'freshGold': 0}
    _batch, fresh = selected
    groot = global_root(home, create=True)
    due, remaining = rules.schedule_due(_read_schedule(groot), now=now)
    delay = 0.0 if due else remaining
    receipt = _offer_wake(groot, delay, queue=queue)
    return {'status': 'scheduled', 'freshGold': len(fresh), 'delaySeconds': delay,
            'nextCheckAt': rules.format_completed_at(now + delay), 'wake': receipt}


def handoff_from_project(root, project, *, home=None, now=None, queue=None):
    """Project worker handoff for default-teacher projects after teacher gold commit."""
    del root, project
    scheduled = schedule_if_needed(home=home, now=now, queue=queue)
    if scheduled['status'] == 'scheduled':
        return {'status': 'global_selector_scheduled', 'global': scheduled}
    return {'status': 'global_selector_idle', 'global': scheduled}


def _project_uses_global(config) -> bool:
    from . import learning_profile
    shared_cfg = config.get('sharedLearning', {}) if isinstance(config, dict) else {}
    return (isinstance(shared_cfg, dict) and shared_cfg.get('enabled') is True
            and shared_cfg.get('profile') == learning_profile.SCHEMA
            and shared_cfg.get('autoApply') is not False
            and shared_cfg.get('globalSelector') is not False)


def active_for_project(proj_state, config, project_root, *, home=None):
    """Return the active global pointer if ``project_root`` may read it, else None."""
    from memvane.learning import default_enrollment
    from . import adapter, learning_profile, shared
    try:
        project = Path(project_root).resolve(strict=True)
        proj_state = Path(proj_state)
        cfg = config if config is not None else shared._current_config(proj_state, project)
        if not _project_uses_global(cfg) or not learning_profile.selection_enabled(proj_state, project):
            return None
        policy = read_private_json(proj_state / shared.POLICY_NAME)
        if default_enrollment.profile_kind(proj_state, project, policy) not in ('default-teacher', 'default-local'):
            return None
        pointer = apply_mod.readable(global_root(home, create=False))
        if pointer is None:
            return None
        live = read_private_json(proj_state / 'live-selector.json')
        if (policy.get('modelInputView') != pointer['model_input_view']
                or adapter.model_identity(live['trainerArgv'][2]) != pointer['model_identity_sha256']):
            return None
        return pointer
    except (OSError, ValueError, KeyError, TypeError):
        return None


def inspect_global_selector(*, home=None, tz=None):
    """Read-only inspection of the account-global selector; never writes or raises."""
    return apply_mod.inspect_global_state(global_root(home, create=False), tz=tz)


def run_wake(row):
    """Wake handler for ``kind == 'global-selector'``; True when ACKable."""
    del row
    result = run_cycle()
    return result.get('status') not in ('busy', 'apply_deferred')
