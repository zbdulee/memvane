"""Model-free reconciliation of account-global Selector obligations."""
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import time

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.runtime.api import coordination_lock as _lock

from memvane.runtime.types import WakeRetry

from . import global_selector as owner
from . import global_selector_apply as apply_mod
from . import global_selector_rules as rules
from . import global_selector_wake as wake
from .dataset import read_private_json
from .global_selector_read import NamespaceRenewalPending


from .global_selector_hint import recovery_pending  # noqa: E402,F401  (the hook's light reader)

REVOKED = wake.REVOKED
# A wake the v1.1.16 writer delayed (runtime ``DELAYED_REASON``); this version offers run-now wakes only.
RELEASED_DELAY_REASON = 'delayed'


def _reconcile_locked(groot, queue, now):
    """The periodic check: read the ledger only; offer a run-now wake once its due has come."""
    unknown_schedule = False
    try:
        schedule = owner._read_schedule(groot, strict=True) or {}
    except (OSError, ValueError):
        schedule = {}
        unknown_schedule = True
    if schedule.get('reconcilePending') is False:return False
    candidate = schedule.get('nextCheckAtEpoch')
    if rules.finite_timestamp(candidate) and candidate > now + rules.CHECK_INTERVAL_SECONDS:
        # The wall stepped back: the scan due is pulled in once and stored.
        schedule = owner._write_schedule(groot, complete_scan_seq=schedule.get('scheduleSeq', 0),
                                         scan_due=now + rules.CHECK_INTERVAL_SECONDS)
        if schedule is None:
            return True  # A concurrent handoff owns the next scan.
        candidate = schedule['nextCheckAtEpoch']
    due = wake.next_due(groot, now, family=owner._target_family(groot, strict=True), scan_due=candidate,
                        timeout=0)
    if due is None:
        if unknown_schedule:return True
        snapshot = owner._write_schedule(groot, complete_scan_seq=schedule.get('scheduleSeq', 0), pending=False)
        return snapshot is None  # A concurrent newer intent still needs a check.
    if due <= now:
        if not wake.registered(_offer_due(groot, queue, now)):
            # A dropped offer leaves the original obligation in the ledger.
            wake.settle_pass(groot, now, family=owner._target_family(groot, strict=True), registration=True)
    return True


def _offer_due(groot, queue, now):
    """One run-now wake for a due ledger. A row already there is kept, except a v1.1.16 delayed row
    still ahead: a plain offer pulls that one to now (its delay was the released writer's)."""
    target = str(groot)
    released = any(row['kind'] == rules.WAKE_KIND and row['target'] == target and row['status'] == 'pending'
                   and row['due'] > now and row['reason'] == RELEASED_DELAY_REASON for row in queue.pending())
    # A drop keeps the durable due for the next tick.
    return queue.offer(rules.WAKE_KIND, target, now=now, **({} if released else {'if_missing': True}))


def released_delay_not_due(row) -> bool:
    """A v1.1.16 delayed wake whose ledger is not due yet: ACKed with no pass (ledger read only)."""
    if not isinstance(row, dict) or row.get('reason') != RELEASED_DELAY_REASON:return False
    now = time.time()
    try:
        groot = owner.global_root(create=False)
        if not groot.is_dir():return True
        schedule = owner._read_schedule(groot, strict=True) or {}
        due = wake.next_due(groot, now, family=owner._target_family(groot, strict=True),
                            scan_due=schedule.get('nextCheckAtEpoch'), write=False)
    except (OSError, ValueError, sqlite3.Error):
        return False  # Unknown: the pass decides.
    return due is None or due > now


def reconcile_wake(queue, now, *, home=None):
    """Model-free timer pass, always selector lock before schedule lock."""
    from .global_selector_sweep import reconcile
    try:
        sweep_pending = reconcile(now, home=home)
    except (OSError, ResourceDeferred, ValueError, sqlite3.Error, RuntimeError):
        sweep_pending = True
    try:
        groot = owner.global_root(home)
        if not groot.is_dir():return False
        fd = _lock(groot / 'global-selector.lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return _reconcile_locked(groot, queue, now) or sweep_pending
        finally:
            os.close(fd)
    except (OSError, ResourceDeferred, ValueError, sqlite3.Error):
        return True  # Unknown or contended, retain the current obligation and revisit it.


_job_refs = wake.job_refs


def _has_evidence(groot, job_id, status):
    """Whether a training of the job left anything to resume from."""
    if not rules.CYCLE_RE.fullmatch(job_id):raise ResourceDeferred('global_job_unverified')
    folder = groot / 'cycles' / job_id
    return status == 'trained' or (folder/'train.json').is_file() or (folder/'resume/cursor.json').is_file()



def ordered_open_jobs(groot, rows, *, status_index):
    """Choose oldest committed work, then newest unstarted work from creation-ordered rows."""
    committed, unstarted = [], []
    for row in rows:
        if _has_evidence(groot, row[0], row[status_index]):
            committed.append(row)
        else:
            unstarted.append(row)
    return [*committed, *reversed(unstarted)]


def _resolve_batch(refs, indexed, family, home):
    """The cases of a pinned job, or None when its contributors are proven revoked."""
    try:
        keys = [rules.case_evidence_key(ref['projectRoot'], ref['requestId'], ref['inputSha256'],
                                        ref['goldSha256'], family) for ref in refs]
    except KeyError:
        return None
    if all(key in indexed for key in keys):
        return [indexed[key] for key in keys]
    if _obsolete_contributors(refs, home, family):
        return None
    # Verified contributors outside this pass's inventory (past its bound): read their own cases.
    from .global_selector_read import _inspect_namespace, collect_gold_cases
    from .runtime_setup import learning_state_base
    parent = learning_state_base(home) / 'live-selection'
    entries = [_inspect_namespace(parent / Path(root).name, strict=True, target_family=family)
               for root in sorted({ref['namespaceRoot'] for ref in refs})]
    found = {item['evidence_key']: item for item in collect_gold_cases([e for e in entries if e], strict=True)}
    if not all(key in found for key in keys):
        raise ResourceDeferred('global_train_receipt_unverified')
    return [found[key] for key in keys]


def _ledger_tables(groot):
    """Whether the ledger file holds the job table (an empty file has none)."""
    if not os.path.lexists(groot / rules.DATABASE_NAME):return False
    with owner._db(groot, read_only=True) as db:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='global_jobs'").fetchone() is not None


def _blocked_batches(groot, family):
    """Evidence keys of each blocked batch of ``family``."""
    if not _ledger_tables(groot):return {}
    with owner._db(groot, read_only=True) as db:
        rows = db.execute("SELECT job_id, manifest FROM global_jobs WHERE family=? AND status='blocked'",
                          (family,)).fetchall()
    found = {}
    for job_id, raw in rows:
        try:
            found[job_id] = {rules.case_evidence_key(ref['projectRoot'], ref['requestId'], ref['inputSha256'],
                                                     ref['goldSha256'], family) for ref in _job_refs(raw) or ()}
        except KeyError:
            continue
    return found


def select_unblocked(groot, anchor, cases, consumed, *, held=None):
    """The standard batch, stepping past each batch whose fresh cases blocked jobs already hold.

    A blocked batch's cases stay fresh: they train again beside new gold, and never on their
    own, whatever replay cases the batch would now carry. ``held`` receives the fresh keys the
    selection stepped past.
    """
    blocked = set().union(*_blocked_batches(groot, anchor['family']).values()) - set(consumed)
    excluded = set()
    while True:
        selected = rules.select_training_batch(cases, consumed, excluded=excluded)
        if selected is None:return None
        keys = {item['evidence_key'] for item in selected[0]} - set(consumed)
        if not keys <= blocked:return selected
        excluded |= keys
        if held is not None:held |= keys


def _open_roots(groot, job_id=None):
    """Namespace names an open apply journal or open job reads, each with that work's family."""
    roots = {}
    journal = apply_mod.read_journal(groot)
    if (journal is not None and journal['phase'] not in ('activated', 'rejected')
            and job_id in (None, journal['cycle_id'])):
        ptr = journal['new_pointer']
        family = owner._family_id(ptr['model_identity_sha256'], ptr['base_artifact_sha256'], ptr['model_input_view'])
        roots.update((ref.get('namespaceRoot'), family) for ref in journal.get('source_refs') or ())
    if _ledger_tables(groot):
        placeholders = ','.join('?' * len(rules.OPEN_JOB_STATUSES))
        with owner._db(groot, read_only=True) as db:
            sql = f'SELECT family, manifest FROM global_jobs WHERE status IN ({placeholders}) '
            rows = (db.execute(sql + 'AND job_id=?', (*rules.OPEN_JOB_STATUSES, job_id)).fetchall()
                    if job_id is not None else db.execute(sql + 'ORDER BY created_at,rowid',
                                                         rules.OPEN_JOB_STATUSES).fetchall())
        for family, raw in rows:
            for ref in _job_refs(raw) or ():
                roots.setdefault(ref.get('namespaceRoot'), family)
    return {Path(root).name: family for root, family in roots.items() if isinstance(root, str)}


def with_open_contributors(groot, home, family, projects, *, job_id=None, pending_renewals=None):
    """The bounded inventory plus the verified contributors of open work past its bound.

    The bound limits the namespaces a pass scans for new gold; an open journal or job
    still reads its own contributors, so its work resumes or closes like any other.
    """
    from .runtime_setup import learning_state_base
    parent = learning_state_base(home) / 'live-selection'
    target = family or (projects[0]['family'] if projects else None)
    found, seen = list(projects), {str(item['project']) for item in projects}
    scanned = {Path(item['ns_root']).name for item in projects}
    for name, row_family in sorted(_open_roots(groot, job_id).items()):
        if name in scanned:continue
        entry = _inspect_open_contributor(parent / name, row_family, target, pending_renewals)
        if entry is None or str(entry['project']) in seen:continue
        target = entry['family']
        seen.add(str(entry['project']))
        found.append(entry)
    return found


def _inspect_open_contributor(root, family, target, pending_renewals):
    from .global_selector_read import _inspect_namespace

    other_family = target is not None and target != family
    if pending_renewals is not None and str(root) in pending_renewals:return None
    if other_family and pending_renewals is None:return None
    try:
        entry = _inspect_namespace(root, strict=True, target_family=family)
    except NamespaceRenewalPending:
        if pending_renewals is None:raise
        pending_renewals.add(str(root))
        return None
    except ResourceDeferred:
        if not other_family:raise
        return None
    return None if other_family else entry


def due_block_family(groot, home, now):
    """The family of the first due trainer-failure block with a verified contributor, or None.

    Read only: with no pointer and no eligible project inside the inventory bound, a pass picks the
    family it rearms from the blocks' own contributors, so another family's block is never rearmed.
    """
    if not _ledger_tables(groot):return None
    from .runtime_setup import learning_state_base
    parent = learning_state_base(home) / 'live-selection'
    pending_renewals = set()
    with owner._db(groot, read_only=True) as db:
        rows = db.execute('SELECT family,manifest,status,attempts,failures,retry_at,updated_at FROM global_jobs '
                          'ORDER BY created_at,rowid').fetchall()
    for row_family, raw, status, attempts, failures, retry_at, updated in rows:
        if not wake.rearmable(status, failures, retry_at, attempts) or updated + rules.REARM_SECONDS > now:continue
        for root in sorted({ref.get('namespaceRoot') for ref in _job_refs(raw) or () if isinstance(ref.get('namespaceRoot'), str)}):
            entry = _inspect_open_contributor(parent / Path(root).name, row_family, None, pending_renewals)
            if entry is not None:
                return row_family
    return None


def close_other_families(groot, family, now, scan):
    """Open and rearmable rows of another model family never train with this inventory: replaced."""
    if not _ledger_tables(groot):return
    with owner._db(groot, read_only=True) as db:
        rows = db.execute('SELECT job_id,status,attempts,failures,retry_at,manifest FROM global_jobs WHERE family<>?',
                          (family,)).fetchall()
    _close_obsolete(groot, [job_id for job_id, status, attempts, failures, retry_at, raw in rows
                            if (status in rules.OPEN_JOB_STATUSES or wake.rearmable(status, failures, retry_at, attempts))
                            and not _has_pending_renewal(_job_refs(raw), scan['pending_renewals'])],
                    now, scan)


def remaining_fresh(groot, home):
    """Fresh gold a later pass can still train after a batch closed: 0 when none."""
    projects = owner.eligible_projects(home=home, target_family=owner._target_family(groot, strict=True), strict=True)
    if not projects:return 0
    selected = select_unblocked(groot, projects[0], owner.collect_gold_cases(projects, strict=True),
                                owner._consumed_keys(groot))
    return len(selected[1]) if selected else 0


def at_attempt_limit(existing):
    return existing is not None and existing[2] >= rules.ATTEMPT_LIMIT


def recover_trained_receipt(groot, job_id, folder, artifact, anchor, refs, evidence, now, live_clock, existing):
    try:
        return owner._existing_trained(groot, job_id, folder, artifact, anchor, refs, evidence, now, live_clock)
    except ResourceDeferred as exc:
        if not at_attempt_limit(existing) or not isinstance(exc.__cause__, ValueError):
            raise
        return None, None  # A malformed receipt cannot prevent a capped job from settling.


def settle_capped(groot, anchor, job_id, folder, artifact, batch, refs, evidence, *, controller, now, live_clock):
    """Settle a capped open job with the existing trainer lease and no new start."""
    try:
        trained = owner._train_artifact(groot, folder, artifact, job_id, anchor['policy'], batch, refs, evidence,
                                        None, controller, None, now, live_clock=live_clock,
                                        allow_spawn=False)
    except ValueError:
        trained = (None, None)
    if trained[0] is not None:
        return trained, None
    return None, owner._record_fenced(groot, job_id, now, reason=rules.ATTEMPTS_EXHAUSTED)


def _revocation_hold(groot, job_id, now, scan):
    """A trained batch closes on a revocation seen again an interval after the first: None.

    Until then the pass holds; the due it returns is the second look.
    """
    with owner._db(groot) as db:
        reason, due = db.execute('SELECT reason, retry_at FROM global_jobs WHERE job_id=?', (job_id,)).fetchone()
    held = reason == REVOKED and rules.finite_timestamp(due)
    if held and due <= now:return None
    if held and due <= now + rules.CHECK_INTERVAL_SECONDS:return due
    # The first look, or a second look the wall clock pushed past one interval: one interval from now.
    due = now + rules.CHECK_INTERVAL_SECONDS
    if scan is None:owner._write_schedule(groot)
    else:owner._publish_pending(groot, scan)
    with owner._db(groot) as db:
        db.execute('UPDATE global_jobs SET reason=?, retry_at=?, updated_at=? WHERE job_id=?', (REVOKED, due, now, job_id))
    return due


def _clear_revocation(groot, job_id):
    with owner._db(groot) as db:
        db.execute('UPDATE global_jobs SET reason=NULL WHERE job_id=? AND reason=?', (job_id, REVOKED))


def older_complete_batch(groot, family, cases, consumed, cycle_id, now, *, home=None, scan=None, held=frozenset()):
    """Resume the oldest pinned work ahead of the current batch and close every proven obsolete job.

    The oldest job with committed evidence wins over new gold. Without a current batch,
    an eligible unconsumed manifest can resume even before its first commit.
    """
    if not _ledger_tables(groot):return None
    indexed = {item['evidence_key']: item for item in cases}
    placeholders = ','.join('?' * len(rules.OPEN_JOB_STATUSES))
    with owner._db(groot, read_only=True) as db:
        rows = db.execute('SELECT job_id, status, manifest FROM global_jobs '
                          f'WHERE family=? AND status IN ({placeholders}) '
                          'ORDER BY created_at,rowid', (family, *rules.OPEN_JOB_STATUSES)).fetchall()
    obsolete, chosen, hold = [], None, None
    pending_renewals = (scan or {}).get('pending_renewals', frozenset())
    for old_id, status, raw in ordered_open_jobs(groot, rows, status_index=1):
        refs = _job_refs(raw)
        verdict = _classify_job(groot, family, old_id, status, refs, consumed, cycle_id,
                                pinned=chosen is None and hold is None, held=held, pending_renewals=pending_renewals)
        if verdict == 'obsolete':
            obsolete.append(old_id)
        elif verdict in ('evidence', 'unstarted'):
            try:
                chosen = _resolve_batch(refs, indexed, family, home)
            except NamespaceRenewalPending:
                continue
            if chosen is not None:
                _clear_revocation(groot, old_id)
                continue
            if verdict == 'evidence':
                hold = _revocation_hold(groot, old_id, now, scan)
            if hold is None:obsolete.append(old_id)
    _close_obsolete(groot, obsolete, now, scan)
    if hold is not None:
        return WakeRetry('global_contributor_unverified', max(1, int(hold - now)))
    return chosen


def _classify_job(groot, family, old_id, status, refs, consumed, cycle_id, *, pinned, held, pending_renewals):
    """Determine whether this manifest still owns work or can be replaced."""
    if _has_pending_renewal(refs, pending_renewals):return None
    # Unreadable refs, cases another job consumed, and a batch the current one replaced
    # can never be resumed. Evidence keeps a job only while its own cases can still train.
    if refs is None or not rules.job_refs_resumable(family, refs, consumed):
        return 'obsolete'
    if not _has_evidence(groot, old_id, status):
        if cycle_id == old_id:return None
        if cycle_id is not None or _held_by_blocks(refs, family, consumed, held):return 'obsolete'
        return 'unstarted' if pinned else None
    return 'evidence' if pinned else None


def _has_pending_renewal(refs, pending_renewals):
    return any(root in pending_renewals for root in _namespace_roots(refs))


def _namespace_roots(refs):
    return {ref['namespaceRoot'] for ref in refs or ()
            if isinstance(ref, dict) and isinstance(ref.get('namespaceRoot'), str)}


def _held_by_blocks(refs, family, consumed, held):
    """Whether blocked batches hold every fresh case of the job: those batches replaced it."""
    try:
        fresh = {rules.case_evidence_key(ref['projectRoot'], ref['requestId'], ref['inputSha256'],
                                         ref['goldSha256'], family) for ref in refs} - set(consumed)
    except KeyError:
        return False
    return bool(fresh) and fresh <= set(held)


def _reject_orphan_journal(groot, obsolete):
    """A superseded job's apply that never committed closes with it."""
    journal = apply_mod.read_journal(groot)
    if journal is None or journal['phase'] in ('activated', 'rejected') or journal['cycle_id'] not in obsolete:return
    if apply_mod.read_pointer(groot) == journal['new_pointer']:return  # A committed switch resumes on its own path.
    if (apply_mod.abandon_pending(groot, reason='superseded') or {}).get('status') == 'apply_deferred':
        raise ResourceDeferred('global_apply_busy')


def _close_obsolete(groot, obsolete, now, scan):
    if not obsolete:return
    _reject_orphan_journal(groot, obsolete)
    # The recovery hint must outlive an interruption between SQL commit and wake registration.
    if scan is None:owner._write_schedule(groot)
    else:owner._publish_pending(groot, scan)
    with owner._db(groot) as db:
        owner._supersede_obsolete_jobs(db, obsolete, now)
    from memvane.diagnostics.api import emit
    for job_id in obsolete:
        # A refused diagnostic write leaves the committed supersession intact.
        emit('learning.global_selector', state_root=groot, phase='job', outcome='superseded',
             reason='superseded', jobId=job_id)


def close_without_inventory(groot, now, *, home=None, scan=None):
    """With no eligible project: close every open job whose contributors are proven gone."""
    if not _ledger_tables(groot):return None
    placeholders = ','.join('?' * len(rules.OPEN_JOB_STATUSES))
    with owner._db(groot, read_only=True) as db:
        families = [row[0] for row in db.execute(
            f'SELECT DISTINCT family FROM global_jobs WHERE status IN ({placeholders}) ORDER BY family',
            rules.OPEN_JOB_STATUSES).fetchall()]
    consumed = owner._consumed_keys(groot)
    for family in families:
        held = older_complete_batch(groot, family, [], consumed, None, now, home=home, scan=scan)
        if isinstance(held, WakeRetry):return held
    return None


def _obsolete_contributors(refs, home, family):
    try:
        owner.verify_contributors(refs, home=home, target_family=family)
    except ResourceDeferred:
        raise
    except ValueError as exc:
        if str(exc) == 'global_contributor_revoked':return True
        raise
    return False


def _journal_source_cases(journal: dict) -> list:
    ptr = journal['new_pointer']
    family = owner._family_id(ptr['model_identity_sha256'], ptr['base_artifact_sha256'], ptr['model_input_view'])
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
            row = read_private_json(owner._safe_file(archived))
        except (OSError, ValueError):
            return
    if not rules.valid_apply_journal(row) or row['phase'] != 'activated' or row['new_pointer'] != pointer:
        return
    source_cases = _journal_source_cases(row)
    with owner._db(groot) as db:
        cycle = db.execute('SELECT status FROM global_cycles WHERE cycle_id=?', (row['cycle_id'],)).fetchone()
        have = {r[0] for r in db.execute('SELECT evidence_key FROM global_consumption')}
    need = {item['evidence_key'] for item in source_cases}
    if (cycle is None or cycle[0] != 'applied') or not (need <= have):
        completed = float(row['new_pointer'].get('completed_at_epoch') or now)
        owner._record_activated(groot, row['cycle_id'], source_cases, row, completed)
    return pointer['completed_at_epoch']


def reconcile_apply_rollback(groot, now):
    journal = apply_mod.read_journal(groot)
    if journal is None or journal['phase'] not in ('rolling_back', 'pointer_committed', 'rejected'):
        return None
    if journal['phase'] == 'rejected':
        job = owner._job_state(groot, journal['cycle_id'])
        if journal.get('reason') == 'superseded' or job is None or job[0] not in rules.OPEN_JOB_STATUSES:
            return None
    result = apply_mod.resume_rollback(groot, journal['apply_id'])
    if result is not None:
        _record_apply_blocked(groot, journal['cycle_id'], result, now)
    return result


def _resume_pending_commit(groot: Path, policy: dict, load_verifier, fault, now: float, *,
                           home=None, pending_renewals=frozenset()):
    journal = apply_mod.read_journal(groot)
    if journal is None or journal['phase'] in ('activated', 'rejected'):
        return None
    if apply_mod.read_pointer(groot) != journal['new_pointer']:
        return None
    ptr = journal['new_pointer']
    family = owner._family_id(ptr['model_identity_sha256'], ptr['base_artifact_sha256'], ptr['model_input_view'])
    source_refs = list(journal.get('source_refs') or ())
    if _has_pending_renewal(source_refs, pending_renewals):
        return None
    try:
        owner.verify_contributors(source_refs, home=home, target_family=family)
    except NamespaceRenewalPending:
        return None  # Keep the journal; an independent batch may still train.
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
        commit_with_contributors=lambda fn: owner.locked_contributor_commit(
            source_refs, fn, home=home, target_family=family),
    )
    if isinstance(result, dict):
        _record_apply_blocked(groot, result.get('cycle_id', journal['cycle_id']), result, now)
    return result


def apply_held_by_renewal(groot, home, cycle_id, pending_renewals):
    """Whether another batch owns the single apply slot: its renewal is unresolved, or its switch is committed.

    Only a pass that rechecks a committed switch's own contributors may finish it.
    """
    journal = wake._open_journal(groot)
    if journal is None or journal['cycle_id'] == cycle_id:return False
    roots = _namespace_roots(journal.get('source_refs'))
    if roots.intersection(pending_renewals):return True
    from .runtime_setup import learning_state_base
    parent = learning_state_base(home) / 'live-selection'
    ptr = journal['new_pointer']
    family = owner._family_id(ptr['model_identity_sha256'], ptr['base_artifact_sha256'], ptr['model_input_view'])
    # Renewal can start while the current batch trains, after the inventory scan.
    for root in sorted(roots):
        _inspect_open_contributor(parent / Path(root).name, family, None, pending_renewals)
    return bool(roots.intersection(pending_renewals)) or apply_mod.read_pointer(groot) == ptr


def apply_trained(groot, home, scan, anchor, cycle_id, artifact, trained_sha, trained_at,
                  source_refs, contributing, load_verifier, fault):
    if apply_held_by_renewal(groot, home, cycle_id, scan['pending_renewals']):
        return {'status': 'apply_deferred', 'reason': 'global_inventory_unverified', 'cycle_id': cycle_id}
    return apply_mod.apply_candidate(
        groot, cycle_id=cycle_id, artifact_path=artifact, artifact_sha=trained_sha,
        policy=anchor['policy'], model_sha=anchor['model_sha'], base_sha=anchor['base_sha'],
        contributing_projects=contributing, source_refs=source_refs,
        reference_state=anchor['ns_root'],
        verify_contributors=lambda: owner.verify_contributors(source_refs, home=home, target_family=anchor['family']),
        commit_with_contributors=lambda fn: owner.locked_contributor_commit(
            source_refs, fn, home=home, target_family=anchor['family']),
        completed_epoch=trained_at, verifier=load_verifier, fault=fault,
    )


def _recover_without_projects(groot: Path, now: float):
    abandoned = apply_mod.abandon_pending(groot, reason='global_contributor_revoked')
    if abandoned is not None:
        _record_apply_blocked(groot, abandoned.get('cycle_id', ''), abandoned, now)
        return abandoned
    return {'status': 'no_eligible_projects'}


def _record_apply_blocked(groot: Path, cycle_id: str, result: dict, now: float):
    if result.get('status') != 'apply_blocked':
        return
    with owner._db(groot) as db:
        db.execute("UPDATE global_jobs SET status='blocked', reason=?, retry_at=0, updated_at=? WHERE job_id=?",
                   (result.get('reason'), now, cycle_id))
        db.execute("UPDATE global_cycles SET status='rejected', finished_at=? WHERE cycle_id=? AND status='trained'",
                   (now, cycle_id))


def _empty_inventory(groot, home, now, scan, completed, family):
    journal = apply_mod.read_journal(groot)
    if (journal and journal['phase'] not in ('activated', 'rejected')
            and not _has_pending_renewal(journal['source_refs'], scan['pending_renewals'])):
        try:
            owner.verify_contributors(journal['source_refs'], home=home, target_family=family)
        except ResourceDeferred:
            raise
        except ValueError as exc:
            if str(exc) != 'global_contributor_revoked':raise
            abandoned = _recover_without_projects(groot, now)
            if owner._terminal(abandoned):
                return owner._settle_terminal(groot, home=home, now=now, scan=scan, completed=completed,
                                        result=abandoned, family=family)
            return abandoned
        return WakeRetry('global_contributor_unverified')
    held = close_without_inventory(groot, now, home=home, scan=scan)
    if held is not None:return held
    owner._finish_schedule(groot, now=now, scan=scan, completed=completed, family=family)
    return {'status': 'no_eligible_projects'}
