"""Account-global Selector training, 3-hour idle cadence, and read-only inspection.

Collects valid v5 ``tool_edit`` gold cases from eligible default-enrolled
projects in the local account, trains a single active Selector head once at
least one new gold case is available and idle/resource admission passes (checked
every 3 hours), verifies artifact loading, and swaps the global active pointer
atomically without mutating per-project 1.x pointers.
"""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from memvane.kernel.errors import _query_only_uri
from memvane.runtime.api import coordination_lock as _lock
from memvane.runtime.types import WakeRetry

from . import global_selector_apply as apply_mod
from . import global_selector_read as read_mod
from . import global_selector_rules as rules
from . import global_selector_wake as wake
from . import resident
from .contracts import digest
from .dataset import read_private_json
from .global_selector_locks import locked_contributor_commit
from .local_cycle import ResourceDeferred, VerifiedLayaTrainer, _hash, _safe_file
from .store import canonical

MAX_LIVE_SELECTION_DIRS = read_mod.MAX_LIVE_SELECTION_DIRS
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
def _db(groot: Path, *, read_only=False, timeout=1):
    path = Path(groot) / rules.DATABASE_NAME
    if read_only:
        _private_regular(path)
        with closing(sqlite3.connect(_query_only_uri(path), uri=True, timeout=timeout)) as db:
            db.execute('PRAGMA query_only=ON')
            yield db
        return
    if os.path.lexists(path):
        _private_regular(path)
    new = not path.exists()
    db = sqlite3.connect(path, timeout=timeout)
    if new:
        os.chmod(path, 0o600)
    db.execute('PRAGMA synchronous=FULL')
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
    wake.create_hold_table(db)
    try:
        with db:
            yield db
    finally:
        db.close()


_open_project_db = read_mod._open_project_db
_family_id = read_mod._family_id
_inspect_namespace = read_mod._inspect_namespace
eligible_projects = read_mod.eligible_projects
collect_gold_cases = read_mod.collect_gold_cases


def verify_contributors(source_refs, *, home=None, target_family=None):
    """Recheck every contributing project and gold case right before switching."""
    from .runtime_setup import learning_state_base
    parent = learning_state_base(home) / 'live-selection'
    by_project = {}
    for ref in source_refs:
        key = ref['projectRoot']
        if key not in by_project:
            namespace = Path(ref['namespaceRoot'])
            if namespace.parent != parent:raise ValueError('global_contributor_revoked')
            # Anything but a real namespace directory (absent, a file, a link, unreadable) inspects
            # as None, which ``verify_single_ref`` reads as one revocation.
            by_project[key] = _inspect_namespace(namespace, strict=True, target_family=target_family)
        try:
            read_mod.verify_single_ref(ref, by_project)
        except (OSError, sqlite3.Error) as exc:
            raise ResourceDeferred('global_contributor_unverified') from exc


_read_schedule = apply_mod.read_schedule
_write_schedule = apply_mod.write_schedule


_offer_wake = wake.offer
_wake_registered = wake.registered
# The ledger could not be written after a pass: the runtime retries the claimed revision.
LEDGER_UNWRITABLE = 'global_ledger_unwritable'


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
    trainer.commit_priority = control is not None
    trainer.inherited_fds = fds
    trainer.coordination_fd = coord_fd
    return trainer


def _supersede_obsolete_jobs(db, obsolete, now):
    for old_id in obsolete:
        db.execute("UPDATE global_jobs SET status='superseded', reason='superseded', updated_at=? WHERE job_id=?",
                   (now, old_id))
        db.execute("UPDATE global_cycles SET status='rejected', finished_at=COALESCE(finished_at, ?) WHERE cycle_id=?",
                   (now, old_id))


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
                    controller, coord_fd, now: float, *, live_clock: bool):
    from memvane.runtime.api import admission_policy
    from .trainer_footprint import record as record_footprint
    receipt_path = folder / 'train.json'
    if os.path.lexists(receipt_path):
        receipt_path.unlink()
    control = {
        'schema': 1, 'root': str(controller.root), 'policy': admission_policy(policy),
        'namespace': digest(str(groot)), 'job_id': cycle_id,
    }
    request = {
        'schema_version': 1, 'train': [item['train_payload'] for item in batch],
        'artifact_path': str(artifact), 'manifest_sha256': evidence_sha,
        'model_input_view': policy['modelInputView'], 'learning_control': control,
    }
    from .training_cursor import completion, recover_completed
    try:
        completed = completion(request)
    except (OSError, ValueError):
        completed = None
    if completed is None:
        _quarantine_uncertain(folder, artifact)
    if completed is not None or recover_completed(request):
        artifact_sha = _hash(_safe_file(artifact))
        trained_at = float(artifact.stat().st_mtime) if live_clock else now
        # The completion record pins the artifact. Publish the same receipt
        # contract a successful child returns before settling the SQL rows.
        apply_mod.put_private(receipt_path, {'schema_version': 1, 'status': 'trained'})
        _persist_trained_evidence(groot, cycle_id, artifact, artifact_sha, policy, source_refs, evidence_sha, trained_at)
        return artifact_sha, trained_at
    try:
        trainer = _make_trainer(groot, policy, trainer_factory, control=control,
                                fds=(coord_fd,) if coord_fd is not None else (), coord_fd=coord_fd)
        answer, resources = trainer.call('train', request, receipt_path, cwd=folder)
        if answer != {'schema_version': 1, 'status': 'trained'}:
            raise ValueError('invalid_global_train_result')
        artifact_sha = _hash(_safe_file(artifact))
    except OSError as exc:
        # Starting, observing or reading back the trainer is a trainer attempt: counted, then blocked.
        raise ValueError('trainer_os_error:' + (errno.errorcode.get(exc.errno) or type(exc).__name__)) from exc
    record_footprint(groot, policy, resources)
    trained_at = time.time() if live_clock else now
    _persist_trained_evidence(groot, cycle_id, artifact, artifact_sha, policy, source_refs, evidence_sha, trained_at)
    return artifact_sha, trained_at


def _target_family(groot: Path, *, strict=False):
    try:
        active = apply_mod.read_pointer(groot)
    except (OSError, ValueError) as exc:
        if strict:raise ResourceDeferred('global_pointer_unverified') from exc
        return None
    if active is None:
        return None
    return _family_id(active['model_identity_sha256'], active['base_artifact_sha256'], active['model_input_view'])


def _check_idle_and_resources(policy, controller, resource_probe):
    from . import shared
    probe = resource_probe or (lambda pol: shared.resource_report(pol, detailed=True))
    report = probe(policy)
    verdict = controller.check(policy, report)
    return verdict['ready'], {**(report or {}), **verdict}


def _job_state(groot, cycle_id):
    if not os.path.lexists(groot / rules.DATABASE_NAME):return None
    with _db(groot, read_only=True) as db:
        return db.execute('SELECT status,retry_at,attempts,failures FROM global_jobs WHERE job_id=?',
                          (cycle_id,)).fetchone()


def _defer_before_start(groot, cycle_id, now, report, schedule_seq):
    """A known veto before any attempt: no job yet reschedules the scan; a job keeps its id
    and attempts and takes only the new reason and due."""
    retry = WakeRetry.from_resource(ResourceDeferred('learning_deferred_resource', report))
    if _job_state(groot, cycle_id) is None:
        # Not checked: a newer handoff owns the schedule when the sequence moved on.
        _write_schedule(groot, complete_scan_seq=schedule_seq, scan_due=now + retry.delay)
    else:
        with _db(groot) as db:
            db.execute("UPDATE global_jobs SET status=?, reason=?, retry_at=?, updated_at=? "
                       "WHERE job_id=? AND status IN ('queued','deferred','deferred_resource',"
                       "'deferred_priority','deferred_recovery','retry_failed')",
                       (rules.defer_status('learning_deferred_resource', retry.reason), retry.reason,
                        now + retry.delay, now, cycle_id))
    return {'status': 'deferred_resource', 'reason': retry.reason, 'resources': report,
            'retryInSeconds': retry.delay}


def _existing_trained(groot: Path, cycle_id: str, folder: Path, artifact: Path,
                      anchor: dict, source_refs: list, evidence_sha: str, now: float, live_clock: bool):
    row = None
    if os.path.lexists(groot / rules.DATABASE_NAME):
        with _db(groot, read_only=True) as db:
            row = db.execute('SELECT status, evidence, finished_at FROM global_cycles WHERE cycle_id=?', (cycle_id,)).fetchone()
    if row is not None and row[0] == 'trained':
        evidence = json.loads(row[1])
        if artifact.is_file() and _hash(artifact) == evidence.get('artifact_sha256'):
            ts = evidence.get('trained_at_epoch')
            trained_at = float(ts) if rules.finite_timestamp(ts) else float(row[2] or now)
            return evidence['artifact_sha256'], trained_at
    receipt = folder / 'train.json'
    if os.path.lexists(receipt):
        try:
            if read_private_json(_safe_file(receipt)) != {'schema_version': 1, 'status': 'trained'}:
                raise ValueError('invalid_global_train_receipt')
            sha = _hash(_safe_file(artifact))
        except (OSError, ValueError) as exc:
            raise ResourceDeferred('global_train_receipt_unverified') from exc
        trained_at = float(artifact.stat().st_mtime) if live_clock else now
        _persist_trained_evidence(groot, cycle_id, artifact, sha, anchor['policy'],
                                  source_refs, evidence_sha, trained_at)
        return sha, trained_at
    return None, None


def _blocked_job(groot: Path, cycle_id: str):
    if not os.path.lexists(groot / rules.DATABASE_NAME):return None
    with _db(groot, read_only=True) as db:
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
        failures, attempts = db.execute('SELECT failures, attempts FROM global_jobs WHERE job_id=?',
                                        (cycle_id,)).fetchone() or (0, 1)
        # A yield or resource stop is no trainer attempt: the start it counted is returned.
        attempts = max(0, attempts - 1) if deferred else attempts
        failures += 0 if deferred else 1
        job_status = (rules.defer_status(reason, exc.report.get('reason')) if deferred
                      else ('blocked' if failures >= 3 else 'retry_failed'))
        delay = WakeRetry.from_resource(exc).delay if deferred else rules.CHECK_INTERVAL_SECONDS
        exhausted = job_status == 'blocked' and attempts >= rules.ATTEMPT_LIMIT
        due = now + delay if job_status != 'blocked' else 0 if exhausted else now + rules.REARM_SECONDS
        reason = rules.ATTEMPTS_EXHAUSTED if exhausted else reason
        db.execute('UPDATE global_jobs SET status=?, attempts=?, failures=?, retry_at=?, reason=?, updated_at=? '
                   'WHERE job_id=?', (job_status, attempts, failures, due, reason, now, cycle_id))
        db.execute("UPDATE global_cycles SET status=?, finished_at=? WHERE cycle_id=? AND status='training'",
                   (job_status if deferred else 'failed', now, cycle_id))
    return {'status': 'deferred_resource' if deferred else 'failed', 'reason': reason,
            'cycle_id': cycle_id, 'jobStatus': job_status, 'retryInSeconds': delay,
            'retryAt': due if job_status != 'blocked' else None, 'endedAt': now}


def _record_fenced(groot: Path, cycle_id: str, now: float):
    """Close a batch whose confirmed peak passed the approved cap; new gold forms a new batch."""
    from .trainer_footprint import OVER_CAP
    with _db(groot) as db:
        db.execute("UPDATE global_jobs SET status='blocked', reason=?, retry_at=0, updated_at=? WHERE job_id=?",
                   (OVER_CAP, now, cycle_id))
        db.execute("UPDATE global_cycles SET status='failed', finished_at=? WHERE cycle_id=? AND status='training'",
                   (now, cycle_id))
    return {'status': 'blocked', 'reason': OVER_CAP, 'cycle_id': cycle_id}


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
    return pointer['completed_at_epoch']


def _resume_pending_commit(groot: Path, policy: dict, load_verifier, fault, now: float, *, home=None):
    journal = apply_mod.read_journal(groot)
    if journal is None or journal['phase'] in ('activated', 'rejected'):
        return None
    if apply_mod.read_pointer(groot) != journal['new_pointer']:
        return None
    ptr = journal['new_pointer']
    family = _family_id(ptr['model_identity_sha256'], ptr['base_artifact_sha256'], ptr['model_input_view'])
    source_refs = list(journal.get('source_refs') or ())
    try:
        verify_contributors(source_refs, home=home, target_family=family)
    except ResourceDeferred as exc:
        return {'status': 'apply_deferred', 'reason': str(exc) or 'global_contributor_busy',
                'cycle_id': journal['cycle_id']}
    except ValueError as exc:
        abandoned = apply_mod.abandon_pending(groot, reason=str(exc) or 'global_contributor_revoked')
        if abandoned is not None:
            _record_apply_blocked(groot, abandoned.get('cycle_id', journal['cycle_id']), abandoned, now)
        return abandoned
    result = apply_mod.resume_committed(
        groot, policy, verifier=load_verifier, fault=fault,
        commit_with_contributors=lambda fn: locked_contributor_commit(
            source_refs, fn, home=home, target_family=family),
    )
    if isinstance(result, dict):
        _record_apply_blocked(groot, result.get('cycle_id', journal['cycle_id']), result, now)
    return result


def _recover_without_projects(groot: Path, now: float):
    abandoned = apply_mod.abandon_pending(groot, reason='global_contributor_revoked')
    if abandoned is not None:
        _record_apply_blocked(groot, abandoned.get('cycle_id', ''), abandoned, now)
        return abandoned
    return {'status': 'no_eligible_projects'}


def _ensure_trained(groot: Path, anchor: dict, cycle_id: str, folder: Path, artifact: Path,
                    batch: list, fresh: list, source_refs: list, evidence_sha: str, *,
                    now: float, live_clock: bool, force_check: bool, trainer_factory,
                    resource_probe, coordinator, fault, scan):
    from memvane.runtime.api import coordinator as Coordinator
    trained_sha, trained_at = _existing_trained(
        groot, cycle_id, folder, artifact, anchor, source_refs, evidence_sha, now, live_clock)
    if trained_sha is not None:
        return (trained_sha, trained_at), None
    existing = _job_state(groot, cycle_id)
    if not force_check:
        due, remaining = rules.schedule_due(
            {'nextCheckAtEpoch': existing[1]} if existing else _read_schedule(groot, strict=True), now=now)
        if not due:
            # The ledger holds the due; the periodic check offers the wake when it comes.
            return None, {'status': 'waiting_interval', 'freshGold': len(fresh), 'retryInSeconds': remaining,
                          'nextCheckAt': rules.format_completed_at(now + remaining)}
    from .trainer_footprint import admission_view, check_limit, record_limit
    controller = coordinator or Coordinator()
    policy = anchor['policy']
    try:
        check_limit(groot, policy, evidence_sha)
    except ResourceDeferred:
        return None, _record_fenced(groot, cycle_id, now)
    view = admission_view(groot, policy, bounded_training=True)
    ready, report = _check_idle_and_resources(view, controller, resource_probe)
    # The veto's retry counts from when the probe answered.
    if not ready:return None, _defer_before_start(groot, cycle_id, scan['clock'](), report, scan['seq'])
    from . import shared
    probe = resource_probe or (lambda pol: shared.resource_report(pol, detailed=True))
    try:
        with controller.training(view, probe(view)) as (coord_fd, _):
            _publish_pending(groot, scan)
            (groot / 'cycles').mkdir(mode=0o700, exist_ok=True)
            folder.mkdir(mode=0o700, exist_ok=True)
            _ensure_job_rows(groot, cycle_id, anchor['family'], source_refs, evidence_sha, anchor['view'], now)
            try:
                trained_sha, trained_at = _train_artifact(
                    groot, folder, artifact, cycle_id, policy, batch, source_refs,
                    evidence_sha, trainer_factory, controller, coord_fd, now, live_clock=live_clock,
                )
            except (OSError, sqlite3.Error):
                raise  # Ledger or file-system failure is recovery, not a failed trainer attempt.
            except (ResourceDeferred, ValueError) as exc:
                # The outcome is recorded when the trainer ended: its retry and rearm count from then.
                ended = time.time() if live_clock else now
                if isinstance(exc, ResourceDeferred) and record_limit(groot, policy, evidence_sha, exc):
                    return None, {**_record_fenced(groot, cycle_id, ended), 'endedAt': ended}
                return None, _record_train_error(groot, cycle_id, exc, ended)
    except ResourceDeferred as exc:
        return None, _defer_before_start(groot, cycle_id, scan['clock'](),
            {**exc.report, 'reason': exc.report.get('reason', str(exc))}, scan['seq'])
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
        db.execute("UPDATE global_jobs SET status='blocked', reason=?, retry_at=0, updated_at=? WHERE job_id=?",
                   (result.get('reason'), now, cycle_id))
        db.execute("UPDATE global_cycles SET status='rejected', finished_at=? WHERE cycle_id=? AND status='trained'",
                   (now, cycle_id))


def _publish_pending(groot, scan, **fields):
    """Publish this pass's own obligation and keep its scan sequence when no other writer intervened."""
    snapshot = _write_schedule(groot, **fields)
    if snapshot['scheduleSeq'] == scan['seq'] + 1:
        scan['seq'] = snapshot['scheduleSeq']
    return snapshot


def _settle_terminal(groot, *, home, now, scan, completed, result, family):
    """A blocked batch owns no obligation of its own: keep only the fresh gold outside it."""
    from .global_selector_recovery import remaining_fresh
    _finish_schedule(groot, now=now, seq=scan['seq'], completed=completed, family=family,
                     remaining=remaining_fresh(groot, home) if scan['preserve'] is None else 0,
                     preserve=scan['preserve'])
    return result


def _terminal(result) -> bool:
    status = result.get('status') if isinstance(result, dict) else None
    return status in ('blocked', 'apply_blocked') or (status == 'failed' and result.get('jobStatus') == 'blocked')


def _finish_schedule(groot, *, now, seq, completed, family, remaining=0, preserve=None):
    """Settle the scan: one interval while fresh gold remains, else none. A newer writer's schedule stays."""
    scan_due = preserve
    if scan_due is None and remaining:
        scan_due = now + rules.CHECK_INTERVAL_SECONDS
    due = wake.next_due(groot, now, family=family, scan_due=scan_due)
    # Not checked: a newer handoff owns the schedule when the sequence moved on, and the pass's settle reads it.
    _write_schedule(groot, last_check=now, last_trained=completed, pending=due is not None,
                    complete_scan_seq=seq, scan_due=scan_due)


def _after_activation(groot, *, home, now, result, scan, completed, family):
    if _terminal(result):
        return _settle_terminal(groot, home=home, now=now, scan=scan, completed=completed, result=result,
                                family=family)
    if result.get('status') != 'applied':return result
    from .global_selector_recovery import remaining_fresh
    completed = _reconcile_activated_journal(groot, now)
    remaining = remaining_fresh(groot, home) if scan['preserve'] is None else 0
    _finish_schedule(groot, now=now, seq=scan['seq'], completed=completed, family=family, remaining=remaining,
                     preserve=scan['preserve'])
    if remaining:result['remainingFreshGold'] = remaining
    return result


def _empty_inventory(groot, home, now, scan, completed, family):
    journal = apply_mod.read_journal(groot)
    if journal and journal['phase'] not in ('activated', 'rejected'):
        try:
            verify_contributors(journal['source_refs'], home=home, target_family=family)
        except ResourceDeferred:
            raise
        except ValueError as exc:
            if str(exc) != 'global_contributor_revoked':raise
            abandoned = _recover_without_projects(groot, now)
            if _terminal(abandoned):
                return _settle_terminal(groot, home=home, now=now, scan=scan, completed=completed,
                                        result=abandoned, family=family)
            return abandoned
        return WakeRetry('global_contributor_unverified')
    from .global_selector_recovery import close_without_inventory
    held = close_without_inventory(groot, now, home=home, scan=scan)
    if held is not None:return held
    _finish_schedule(groot, now=now, seq=scan['seq'], completed=completed, family=family)
    return {'status': 'no_eligible_projects'}


def _read_inventory(groot, home, now, family, schedule, scan):
    from . import global_selector_recovery as recovery

    try:
        return eligible_projects(home=home, target_family=family, strict=True)
    except (ResourceDeferred, OSError, sqlite3.Error):
        scan_due = schedule.get('nextCheckAtEpoch')
        obligation = wake.owed(groot, now, family=family, scan_due=scan_due,
                               scan_input=schedule.get('inputDigest'), write=False)
        if obligation is None or obligation[1] == wake.SCAN:
            raise
        # A fixed batch and its journal recheck their own contributors. Keep
        # the unverified account scan owed while that older work settles.
        job_id = obligation[1].removeprefix('job:')
        journal = wake._open_journal(groot) or {}
        if journal.get('cycle_id') != job_id:
            job = _job_state(groot, job_id)
            if job is None or not recovery._has_evidence(groot, job_id, job[0]):
                raise
        scan['preserve'] = scan_due if rules.finite_timestamp(scan_due) else now
        scan['priority_job'] = job_id
        eligible = recovery.with_open_contributors(groot, home, family, [], job_id=job_id)
        if not eligible:
            raise
        return eligible


def _execute_cycle_locked(groot: Path, *, home, now, live_clock, force_check, trainer_factory,
                          load_verifier, resource_probe, coordinator, fault):
    completed = _reconcile_activated_journal(groot, now)
    schedule = _read_schedule(groot, strict=True) or {}
    scan = {'seq': schedule.get('scheduleSeq', 0), 'clock': time.time if live_clock else (lambda: now),
            'preserve': None}
    from . import global_selector_recovery as recovery
    family = _target_family(groot, strict=True)
    eligible = _read_inventory(groot, home, now, family, schedule, scan)
    # A due block is open work again before the inventory, in this pass's family only.
    wake.rearm(groot, now, family or (eligible[0]['family'] if eligible else recovery.due_block_family(groot, home, now)))
    projects = eligible if 'priority_job' in scan else recovery.with_open_contributors(groot, home, family, eligible)
    if not projects:
        return _empty_inventory(groot, home, now, scan, completed, family)
    anchor = projects[0]
    settle = dict(home=home, now=now, scan=scan, completed=completed, family=anchor['family'])
    policy = anchor['policy']
    resumed = _resume_pending_commit(groot, policy, load_verifier, fault, now, home=home)
    if resumed is not None:
        return _after_activation(groot, result=resumed, **settle)
    recovery.close_other_families(groot, anchor['family'], now, scan)
    cases = collect_gold_cases(projects, strict=True)
    consumed = _consumed_keys(groot)
    held = set()
    selected = recovery.select_unblocked(groot, anchor, cases, consumed, held=held)
    batch, fresh = selected if selected is not None else (None, [])
    current = _batch_metadata(anchor, batch)[2] if batch is not None else None
    old_batch = recovery.older_complete_batch(groot, anchor['family'], cases, consumed, current, now, home=home,
                                              scan=scan, held=held)
    if isinstance(old_batch, WakeRetry):return old_batch
    batch = old_batch if old_batch is not None else batch
    if batch is None:
        _finish_schedule(groot, now=now, seq=scan['seq'], completed=completed, family=anchor['family'])
        return {'status': 'no_new_gold', 'totalGold': len(cases), 'freshGold': 0}
    source_refs, evidence_sha, cycle_id, contributing = _batch_metadata(anchor, batch)
    blocked = _blocked_job(groot, cycle_id)
    if blocked is not None:
        return _settle_terminal(groot, result=blocked, **settle)
    folder = groot / 'cycles' / cycle_id
    artifact = folder / 'candidate.artifact'
    trained, early = _ensure_trained(
        groot, anchor, cycle_id, folder, artifact, batch, fresh, source_refs, evidence_sha,
        now=now, live_clock=live_clock, force_check=force_check, trainer_factory=trainer_factory,
        resource_probe=resource_probe, coordinator=coordinator, fault=fault, scan=scan,
    )
    if early is not None:
        if not _terminal(early):return early
        return _settle_terminal(groot, result=early, **{**settle, 'now': early.get('endedAt', now)})
    trained_sha, trained_at = trained
    _publish_pending(groot, scan, next_check=now)
    result = apply_mod.apply_candidate(
        groot, cycle_id=cycle_id, artifact_path=artifact, artifact_sha=trained_sha,
        policy=policy, model_sha=anchor['model_sha'], base_sha=anchor['base_sha'],
        contributing_projects=contributing, source_refs=source_refs,
        reference_state=anchor['ns_root'],
        verify_contributors=lambda: verify_contributors(source_refs, home=home, target_family=anchor['family']),
        commit_with_contributors=lambda fn: locked_contributor_commit(
            source_refs, fn, home=home, target_family=anchor['family']),
        completed_epoch=trained_at, verifier=load_verifier, fault=fault,
    )
    _record_apply_blocked(groot, cycle_id, result, trained_at)
    return _after_activation(groot, result=result, **settle)


def run_cycle(*, home=None, now=None, force_check=False, trainer_factory=None,
              load_verifier=None, resource_probe=None, coordinator=None,
              queue=None, fault=lambda _: None):
    """Run one serialized global selector check, train, load-verify, and atomic switch.

    The pass ends by holding an obligation still due (``wake.settle_pass``); it offers no wake.
    """
    del queue
    live_clock = now is None
    now = time.time() if live_clock else float(now)
    groot = global_root(home, create=True)
    fd = _lock(groot / 'global-selector.lock')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy'}
        floor = 0
        try:
            result = _execute_cycle_locked(
                groot, home=home, now=now, live_clock=live_clock, force_check=force_check,
                trainer_factory=trainer_factory, load_verifier=load_verifier,
                resource_probe=resource_probe, coordinator=coordinator, fault=fault,
            )
        except ResourceDeferred as exc:
            result = WakeRetry.from_resource(exc)
            floor = result.delay
        except (OSError, sqlite3.Error):
            result = WakeRetry('global_state_unavailable')
        ended = time.time() if live_clock else max(now, float(result.get('endedAt', now)) if isinstance(result, dict) else now)
        try:
            wake.settle_pass(groot, ended, family=_target_family(groot, strict=True), floor=floor,
                             hold_scan=isinstance(result, WakeRetry))
        except (OSError, ValueError, sqlite3.Error, ResourceDeferred):
            return WakeRetry(LEDGER_UNWRITABLE)
        _diagnose_pass(groot, result)
        return result
    finally:
        os.close(fd)


def _diagnose_pass(groot, result):
    from memvane.diagnostics.api import emit
    data = {'status': 'deferred', 'reason': result.reason} if isinstance(result, WakeRetry) else result
    schedule = _read_schedule(groot) or {}
    # Diagnostic only. A missed event does not affect schedule or queue settlement.
    emit('learning.global_selector', state_root=groot, phase='pass', outcome=data.get('status'),
         reason=data.get('reason'), jobId=data.get('cycle_id'), jobStatus=data.get('jobStatus'),
         scheduleSeq=schedule.get('scheduleSeq'), reconcilePending=schedule.get('reconcilePending'),
         nextCheckAtEpoch=schedule.get('nextCheckAtEpoch'))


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
    groot = global_root(home, create=False)
    family = _target_family(groot, strict=True) if os.path.lexists(groot) else None
    projects = eligible_projects(home=home, target_family=family, strict=True)
    if not projects:
        return {'status': 'no_eligible_projects', 'freshGold': 0}
    cases = collect_gold_cases(projects, strict=True)
    consumed = _consumed_keys(groot) if os.path.lexists(groot) else set()
    from .global_selector_recovery import select_unblocked
    selected = select_unblocked(groot, projects[0], cases, consumed)
    if selected is None:
        return {'status': 'no_new_gold', 'totalGold': len(cases), 'freshGold': 0}
    _batch, fresh = selected
    generation = rules.sha256_json([projects[0]['family'], sorted(item['evidence_key'] for item in fresh)])
    groot = global_root(home, create=True)
    schedule = _read_schedule(groot, strict=True)
    if (schedule or {}).get('inputDigest') == generation:
        return {'status': 'scheduled', 'freshGold': len(fresh), 'input': 'unchanged'}
    due, remaining = rules.schedule_due(schedule, now=now)
    delay = 0.0 if due else remaining
    scheduled = {'status': 'scheduled', 'freshGold': len(fresh), 'delaySeconds': delay,
                 'nextCheckAt': rules.format_completed_at(now + delay)}
    if not due:
        _write_schedule(groot, next_check=now + delay, input_digest=generation)
        _arm_schedule_timer(queue)
        return scheduled
    _write_schedule(groot, next_check=now)
    receipt = _offer_wake(groot, queue=queue)
    # The due and its input generation survive even a dropped queue offer.
    _write_schedule(groot, input_digest=generation)
    if not _wake_registered(receipt):
        wake.settle_pass(groot, now, family=family, registration=True)
        _arm_schedule_timer(queue)
        return {**scheduled, 'reason': 'global_wake_registration_pending'}
    return {**scheduled, 'wake': receipt}


def handoff_from_project(root, project, *, home=None, now=None, queue=None):
    """Project worker handoff for default-teacher projects after teacher gold commit."""
    del root, project
    now = time.time() if now is None else float(now)
    try:
        scheduled = schedule_if_needed(home=home, now=now, queue=queue)
    except ResourceDeferred as exc:
        scheduled = {'status': 'deferred_resource', 'reason': str(exc), 'retryInSeconds': WakeRetry.from_resource(exc).delay}
    except (OSError, sqlite3.Error):
        scheduled = {'status': 'deferred_resource', 'reason': 'global_state_unavailable'}
    if scheduled['status'] == 'deferred_resource':
        try:
            snapshot = _write_schedule(global_root(home, create=True), next_check=now, defer_inventory=True)
        except (ResourceDeferred, OSError, sqlite3.Error, ValueError):
            # No durable owner took over, so the project worker retains its wake.
            return {'status': 'deferred_resource', 'global': scheduled}
        _arm_schedule_timer(queue)
        from memvane.diagnostics.api import emit
        # The timer reads the schedule. The diagnostic has no effect on the handoff ACK.
        emit('learning.global_selector', state_root=global_root(home), phase='handoff', outcome='scheduled',
             reason=scheduled.get('reason'), scheduleSeq=snapshot['scheduleSeq'],
             nextCheckAtEpoch=snapshot['nextCheckAtEpoch'], reconcilePending=True)
        scheduled = {**scheduled, 'status': 'scheduled', 'scheduleSeq': snapshot['scheduleSeq'],
                     'nextCheckAt': rules.format_completed_at(snapshot['nextCheckAtEpoch'])}
    if scheduled['status'] == 'scheduled':
        return {'status': 'global_selector_scheduled', 'global': scheduled}
    if scheduled['status'] in ('no_new_gold', 'no_eligible_projects'):
        return {'status': 'global_selector_idle', 'global': scheduled}
    return {'status': scheduled['status'], 'global': scheduled}


_project_uses_global = read_mod.project_uses_global


def project_selector_status(proj_state, config, project_root, *, home=None):
    """Read-only selector eligibility matching Recall (``selection_read`` + ``active_for_project``)."""
    return read_mod.project_selector_status(global_root(home, create=False), proj_state, config, project_root)


def active_for_project(proj_state, config, project_root, *, home=None):
    """Return the active global pointer if ``project_root`` may read it, else None."""
    return read_mod.active_for_project(global_root(home, create=False), proj_state, config, project_root)


def rotation_membership(project, *, home=None):
    """Read-only ``(consumed_pairs, protected_request_ids, signature_token)`` for case rotation."""
    return read_mod.rotation_membership(global_root(home, create=False), project)


def inspect_global_selector(*, home=None, tz=None):
    """Read-only inspection of the account-global selector; never writes or raises."""
    return read_mod.inspect_global_state(global_root(home, create=False), tz=tz)


def run_wake(row):
    """Wake handler for ``kind == 'global-selector'``: ACK unless the pass could not write the ledger."""
    from .global_selector_recovery import released_delay_not_due
    if released_delay_not_due(row):return True
    result = run_cycle()
    if isinstance(result, WakeRetry) and result.reason == LEDGER_UNWRITABLE:return result
    return True
