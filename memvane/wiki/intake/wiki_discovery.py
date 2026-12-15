"""Selected raw -> wiki source discovery from private source evidence.

The memvane-db index contains wiki cards only. After a successful sync (indexed or
unchanged), the off-hook worker scans bounded raw roots and compares path/hash
pairs with a private cursor; raw bodies never enter Laya membership, FTS or
vectors. Cutover seeds the cursor from the proved QMD inventory before route
activation. Changed revisions go to the existing
`wiki_compile_enqueue.enqueue_changed_sources` trigger policy. Deleted paths
are dropped; wiki-only changes are ignored.

Consent is never inferred from a laya-sync wake. A selected host hook records a
grant only for SessionStart (`session_start`) or a successful file-change event
(`sync`); index, stale recall and wiki-card sync record none. Each grant is one
random id with two phases. It is recorded provisional before the hook requests
its wake, and activated only after every hook check has passed; a run never
uses a provisional id, so a hook that fails (wake refused, proof changed, any
later rejection) or dies, or whose record write was uncertain, leaves an inert
id that only the per-kind cap retires. After activation the hook requests one
more coalesced wake: a run that started earlier saw the grant provisional and
may already be ACKed. The worker snapshots ids of both phases before its scan
and may use only snapshotted ids that are active under the lock, so the scan
always follows the event, a grant recorded mid-run waits for its own wake and
a grant revoked mid-run is never used. Without an accepted grant revisions
stay pending. A denied grant is retired alone; its revisions wait for an
accepted one. One enqueue per run obeys the existing per-wake cap:
`deferredFiles` stay pending and wait for the next grant, never a self-wake. A
blocked run ends its wake, so it retires the active grants it observed; its
revisions stay pending. The worker never removes a provisional id.

The private cursor caches bounded raw observations for delta discovery.
A missing, unusable or stale cursor starts a full discovery pass. Cursor
failures do not erase accepted grants or prevent queue or ledger writes.
The grant file retains its own strict validation and lock.

Selected installed projects also have an optional initial-backfill document.
An accepted event freezes an eligible existing-Markdown cohort and its actual
host (or explicit unknown host policy). That separate finite authority can
continue capped batches after worker settlement, but never authorizes newer
revisions or spends an ordinary change grant twice. Its progress counts
terminal attempts, not generated/verified cards. Grant records retain the
initiating host beside each id so off-hook work cannot select an ambient CLI.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid

STATE_SCHEMA = 'memvane-wiki-discovery-v3'
GRANTS_SCHEMA = 'memvane-wiki-discovery-grants-v1'
# Processing order: the sync grant accepts the wider existing trigger set.
GRANT_KINDS = ('sync', 'session_start')
MAX_FILE_BYTES = 1 << 20
MAX_PENDING = 4096
MAX_MEMBERS = 50_000
# Raw source discovery retains one bounded scan in memory. The source-port
# defaults (200 files / 5 MB) would block larger, otherwise valid projects at
# activation and on every subsequent wake. This separate finite budget leaves
# the indexed wiki catalog and vector budget unchanged.
from memvane.wiki.intake.types import (RAW_SCAN_MAX_FILES, RAW_SCAN_MAX_BYTES, DiscoveryBlocked,
                                        DiscoveryBusy, GrantUncertain)
MAX_GRANT_COUNT = 1000
from memvane.wiki.intake.types import HOOK_LOCK_SECONDS
from memvane.wiki.intake.discovery_policy import policy_digest as _policy_digest
WORKER_LOCK_SECONDS = 5.0
_HEX32 = re.compile(r'[0-9a-f]{32}\Z')
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')
_GENERATION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z')
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
_STATE_KEYS = frozenset({'schema', 'scopeId', 'storeIncarnation', 'collectionRoots',
                         'rawCollections', 'baseGen', 'rawSnapshot', 'pending', 'spentGrants', 'policyDigest'})
_GRANT_KEYS = frozenset({'schema', 'scopeId', 'storeIncarnation', 'grants', 'provisional'})
SOURCE_ENGINES = frozenset(('claude', 'codex', 'hermes', 'gemini', 'unknown'))


def _binding(decision):
    scope, incarnation = decision.get('scopeId'), decision.get('storeIncarnation')
    queue, project = decision.get('storePath'), decision.get('projectRoot')
    collections, roots = decision.get('collections'), decision.get('collectionRoots')
    if (not isinstance(scope, str) or not _HEX32.fullmatch(scope)
            or not isinstance(incarnation, str) or not _HEX32.fullmatch(incarnation)
            or not isinstance(queue, str) or not Path(queue).is_absolute()
            or not isinstance(project, str) or not Path(project).is_absolute()
            or not isinstance(collections, list) or not isinstance(roots, dict)
            or any(not isinstance(item, dict) or roots.get(item.get('name')) != item.get('sourceRoot')
                   for item in collections) or len(roots) != len(collections)):
        raise DiscoveryBlocked('binding_invalid')
    raw = sorted(item['name'] for item in collections if item.get('role') == 'raw')
    if not raw:
        raise DiscoveryBlocked('binding_invalid')
    return scope, incarnation, Path(queue), dict(sorted(roots.items())), raw


def _paths(decision):
    scope, incarnation, queue, _roots, _raw = _binding(decision)
    try:
        info = os.lstat(queue.parent)
    except OSError as exc:
        raise DiscoveryBlocked('state_dir_unavailable') from exc
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022):
        raise DiscoveryBlocked('state_dir_unsafe')
    stem = '%s.wiki-discovery-v2-%s-%s' % (queue.name, scope, incarnation)
    return (queue.parent / (stem + '.json'), queue.parent / (stem + '.grants.json'),
            queue.parent / (queue.name + '.wiki-discovery.lock'))


@contextmanager
def _locked(path, wait):
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
    except OSError as exc:
        raise DiscoveryBlocked('lock_unavailable') from exc
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise DiscoveryBlocked('lock_unsafe')
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DiscoveryBusy('lock_busy')
                time.sleep(.02)
        # A state move holds this lock across its rename: a writer that opened
        # the lock before the rename finds its path gone and re-resolves.
        try:
            now = os.lstat(path)
        except OSError as exc:
            raise DiscoveryBlocked('state_dir_moved') from exc
        if (now.st_dev, now.st_ino) != (info.st_dev, info.st_ino):
            raise DiscoveryBlocked('state_dir_moved')
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock


def _read(path, *, private=True):
    """One owned, private, regular JSON object; None only when absent."""
    data = _read_bytes(path, private=private)
    if data is None:
        return None
    try:
        value = json.loads(data.decode('utf-8'))
    except (UnicodeError, ValueError) as exc:
        raise DiscoveryBlocked('state_corrupt') from exc
    if not isinstance(value, dict):
        raise DiscoveryBlocked('state_corrupt')
    return value


def _read_bytes(path, *, private=True):
    """Owned regular file bytes; normally private, and None only when absent."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise DiscoveryBlocked('state_unreadable') from exc
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or (private and info.st_mode & 0o077)
                or info.st_size > MAX_FILE_BYTES):
            raise DiscoveryBlocked('state_unsafe')
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, MAX_FILE_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise DiscoveryBlocked('state_unsafe')
    except OSError as exc:
        raise DiscoveryBlocked('state_unreadable') from exc
    finally:
        os.close(fd)
    return b''.join(chunks)


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True,
                      separators=(',', ':')).encode('utf-8')


def _write(path, value):
    """Atomic 0600 replace; the temp is exclusive and never followed."""
    data = _encode(value)
    if len(data) > MAX_FILE_BYTES:
        raise DiscoveryBlocked('state_too_large')
    tmp = path.with_name('.%s.%s.tmp' % (path.name, uuid.uuid4().hex))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    directory = os.open(path.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _grant_ids(ids, limit):
    return (isinstance(ids, list) and len(ids) <= limit
            and all(isinstance(grant, str) and _HEX32.fullmatch(grant) for grant in ids)
            and len(set(ids)) == len(ids))


def _quarantine(path):
    """Move an unparseable grants file aside under a unique name; keep it."""
    os.replace(path, str(path) + '.corrupt-%d' % time.time_ns())


def _read_grants(path, decision, *, heal=False):
    """(active, provisional) ids by kind; an id is in at most one list.

    ``heal`` (hook entry points only): a grants file that does not parse or
    does not match its schema is moved aside and read as empty. Without it
    every SessionStart and file-change hook failed for good, with nothing to
    repair the file. Losing grants only delays compiles until the next
    accepted trigger. Worker reads keep failing closed (``blocked``), so the
    drain never runs on grants it cannot prove; the next hook heals the file.
    An unsafe file (owner, mode, links, size) always fails: it may not be ours.
    """
    scope, incarnation, _queue, _roots, _raw = _binding(decision)
    empty = ({kind: [] for kind in GRANT_KINDS}, {kind: [] for kind in GRANT_KINDS})
    try:
        value = _read(path)
    except DiscoveryBlocked as exc:
        if not heal or str(exc) != 'state_corrupt':
            raise
        _quarantine(path)
        return empty
    if value is None:
        return empty
    phases = (value.get('grants'), value.get('provisional'))
    if (set(value) not in (_GRANT_KEYS, _GRANT_KEYS | {'engines'}) or value['schema'] != GRANTS_SCHEMA
            or (value['scopeId'], value['storeIncarnation']) != (scope, incarnation)
            or any(not isinstance(ids, dict) or set(ids) != set(GRANT_KINDS)
                   or any(not _grant_ids(row, MAX_GRANT_COUNT) for row in ids.values())
                   for ids in phases)):
        if not heal:
            raise DiscoveryBlocked('grants_corrupt')
        _quarantine(path)
        return empty
    every = [grant for ids in phases for kind in GRANT_KINDS for grant in ids[kind]]
    engines = value.get('engines', {})
    if (len(set(every)) != len(every) or not isinstance(engines, dict)
            or any(grant not in every or not isinstance(engine, str) or engine not in SOURCE_ENGINES
                   for grant, engine in engines.items())):
        if not heal:
            raise DiscoveryBlocked('grants_corrupt')
        _quarantine(path)
        return empty
    return tuple({kind: list(ids[kind]) for kind in GRANT_KINDS} for ids in phases)


def _write_grants(path, decision, active, provisional, *, engines=None):
    scope, incarnation, _queue, _roots, _raw = _binding(decision)
    if engines is None:
        old = _read(path)
        engines = old.get('engines', {}) if old is not None else {}
    ids = {grant for phase in (active, provisional) for grants in phase.values() for grant in grants}
    engines = {grant: engine for grant, engine in engines.items() if grant in ids}
    _write(path, {'schema': GRANTS_SCHEMA, 'scopeId': scope,
                  'storeIncarnation': incarnation, 'grants': active,
                  'provisional': provisional,
                  **({'engines': engines} if engines else {})})


def _drop(path, decision, ids, *, provisional=True):
    """Remove exactly these grant ids (caller holds the lock); True if any was live.

    The worker passes provisional=False: it never retires an id whose hook
    may still activate it.
    """
    if not ids:
        return False
    active, waiting = _read_grants(path, decision)
    kept = {kind: [grant for grant in active[kind] if grant not in ids]
            for kind in GRANT_KINDS}
    kept_waiting = ({kind: [grant for grant in waiting[kind] if grant not in ids]
                     for kind in GRANT_KINDS} if provisional else waiting)
    if (kept, kept_waiting) == (active, waiting):
        return False
    _write_grants(path, decision, kept, kept_waiting)
    return True


def _withdraw(path, decision, grant):
    """Remove one id; if the write fails, prove by re-read that it is not active.

    The replace may land before the directory fsync fails, so a failed write
    is not proof either way. True unless the id was proved absent before.
    Raises GrantUncertain if the id may still be usable.
    """
    try:
        return _drop(path, decision, {grant})
    except Exception as exc:
        try:
            active, _waiting = _read_grants(path, decision)
        except Exception:
            raise GrantUncertain('grant_uncertain') from exc
        if any(grant in active[kind] for kind in GRANT_KINDS):
            raise GrantUncertain('grant_uncertain') from exc
        return True


def lock_path(queue_path):
    """The discovery lock for the install of ``queue_path``."""
    queue = Path(queue_path)
    return queue.parent / (queue.name + '.wiki-discovery.lock')


def record_grant(decision, kind, *, engine=None, wait=HOOK_LOCK_SECONDS):
    """Hook side: record one host event, provisional; no run may use it yet.

    Returns the grant id for activate_grant once every hook check passed.
    The grant says only which event happened. Whether it pays for a compile
    is the existing trigger gate, applied off-hook when the grant is used.
    """
    if kind not in GRANT_KINDS:
        raise ValueError('invalid_wiki_grant')
    if engine is not None and (not isinstance(engine, str) or engine not in SOURCE_ENGINES):
        raise ValueError('invalid_wiki_grant_engine')
    _state, path, lock = _paths(decision)
    # Released grants use UUIDv4. The custom UUIDv8 version marks current approvals
    # even if the discovery cursor is missing or the two generations share a grant file.
    random_id = uuid.uuid4().hex
    grant = random_id[:12] + "8" + random_id[13:]
    with _locked(lock, wait):
        active, waiting = _read_grants(path, decision, heal=True)
        # Bounded: past the cap the oldest provisional id of this kind goes;
        # its hook then fails to activate it, closed.
        waiting[kind] = (waiting[kind] + [grant])[-MAX_GRANT_COUNT:]
        prior = _read(path)
        engines = dict(prior.get('engines', {})) if prior is not None else {}
        if engine is not None:
            engines[grant] = engine
        try:
            _write_grants(path, decision, active, waiting, engines=engines)
        except BaseException:
            # The replace may have landed. The caller never learns this id, so
            # it is never activated; removal only frees its slot.
            try:
                _drop(path, decision, {grant})
            except Exception:
                pass
            raise
    return grant


def activate_grant(decision, kind, grant, *, wait=HOOK_LOCK_SECONDS):
    """Hook side, after every check passed: make this event's grant usable.

    False if the id is no longer provisional (trimmed or withdrawn); nothing
    was activated. A failed write is withdrawn before the error propagates;
    GrantUncertain means even that could not be proved.
    """
    if kind not in GRANT_KINDS:
        raise ValueError('invalid_wiki_grant')
    _state, path, lock = _paths(decision)
    with _locked(lock, wait):
        active, waiting = _read_grants(path, decision, heal=True)
        if grant not in waiting[kind]:
            return False
        waiting[kind] = [item for item in waiting[kind] if item != grant]
        active[kind] = (active[kind] + [grant])[-MAX_GRANT_COUNT:]
        try:
            _write_grants(path, decision, active, waiting)
        except BaseException:
            _withdraw(path, decision, grant)
            raise
    return True


def revoke_grant(decision, grant, *, wait=HOOK_LOCK_SECONDS):
    """Hook side: withdraw this event's grant after the hook failed.

    True if it was still recorded. False means it was trimmed, or a run
    already used or retired it after activation, i.e. after every hook check.
    Raises GrantUncertain if a failed write leaves it possibly active.
    """
    _state, path, lock = _paths(decision)
    with _locked(lock, wait):
        return _withdraw(path, decision, grant)


def observe_grants(decision):
    """Worker side, before the sync scan: ids of both phases this run may use.

    Replacement is atomic, so no lock is needed to read. Under the lock the
    run uses only those still active then: a provisional id becomes usable
    once its hook passed, a revoked one never. An id recorded after this
    point waits for the wake its hook requests after activation.
    """
    try:
        _state, grants, _lock = _paths(decision)
        active, waiting = _read_grants(grants, decision)
        engines = (_read(grants) or {}).get('engines', {})
        return {'grants': active, 'provisional': waiting,
                **({'engines': engines} if engines else {})}
    except DiscoveryBlocked as exc:
        return {'grants': None, 'reason': str(exc)}


def _state_doc(decision, base, raw_snapshot, pending, spent=(), *, policy_digest=None):
    scope, incarnation, _queue, roots, raw = _binding(decision)
    return {'schema': STATE_SCHEMA, 'scopeId': scope, 'storeIncarnation': incarnation,
            'collectionRoots': roots, 'rawCollections': raw, 'baseGen': base,
            'policyDigest': policy_digest if policy_digest is not None else _policy_digest(decision),
            'rawSnapshot': dict(sorted(raw_snapshot.items())),
            'pending': dict(sorted(pending.items())), 'spentGrants': sorted(spent)}


def _raw_path(path, raw):
    if not isinstance(path, str) or '/' not in path:
        return False
    name, rel = path.split('/', 1)
    return name in raw and all(part not in ('', '.', '..') for part in rel.split('/'))


def _validate_state(value, decision):
    scope, incarnation, _queue, roots, raw = _binding(decision)
    if (set(value) != _STATE_KEYS or value['schema'] != STATE_SCHEMA
            or not isinstance(value['policyDigest'], str) or not _HEX64.fullmatch(value['policyDigest'])):
        raise DiscoveryBlocked('state_corrupt')
    if (value['scopeId'], value['storeIncarnation']) != (scope, incarnation):
        raise DiscoveryBlocked('state_binding_mismatch')
    if value['collectionRoots'] != roots or value['rawCollections'] != raw:
        raise DiscoveryBlocked('state_roots_changed')
    pending = value['pending']
    snapshot = value['rawSnapshot']
    if (not _grant_ids(value.get('spentGrants', []), len(GRANT_KINDS) * MAX_GRANT_COUNT)
            or not isinstance(value['baseGen'], str) or not _GENERATION.fullmatch(value['baseGen'])
            or not isinstance(snapshot, dict) or len(snapshot) > MAX_MEMBERS
            or any(not _raw_path(path, raw) or not isinstance(sha, str)
                   or not _HEX64.fullmatch(sha) for path, sha in snapshot.items())
            or not isinstance(pending, dict)
            or len(pending) > MAX_MEMBERS
            or any(not _raw_path(path, raw) or not isinstance(sha, str)
                   or not _HEX64.fullmatch(sha) for path, sha in pending.items())):
        raise DiscoveryBlocked('state_corrupt')

def _raw_snapshot(decision, raw):
    """Scan bounded raw roots without opening an index or retaining bodies."""
    from memvane.kernel.errors import IndexContractError
    from memvane.settings import api as settings
    from memvane.wiki.intake.discovery_policy import project_relative
    from memvane.wiki.intake.source_scan import scan_collections
    roots = {name: decision['collectionRoots'][name] for name in raw}
    policy = settings.SkipPaths.policy(decision['projectRoot'], decision.get('localSkipPaths'),
                                       inherited=decision.get('recallSettings', {}).get('skipPaths'))

    def path_excluded(key, directory):
        return settings.excluded_source(project_relative(decision, roots, key), policy,
                                        directory=directory, wiki_source=True)

    try:
        scan = scan_collections(roots, decision['scopeId'], None,
                                max_files=RAW_SCAN_MAX_FILES,
                                max_bytes=RAW_SCAN_MAX_BYTES, path_excluded=path_excluded)
    except IndexContractError as exc:
        raise DiscoveryBlocked('raw_source_stale') from exc
    return {file.path: file.sha256 for file in scan.files if file.eligible}


def seed_source_snapshot(decision, baseline, *, generation, replace_inert=False):
    """Pre-activation baseline for the published initial view.

    Cutover calls this before publishing its route and rechecks source proof
    afterward. A failed activation retains the inert snapshot. Another
    activation with changed source refuses as ``baseline_changed`` unless the
    caller proves the snapshot is still inert (``replace_inert``: no project
    pointer published, journal not selected) and its new baseline was proved
    against a newer published head; then the inert snapshot is replaced.
    """
    state_path, _grants, lock = _paths(decision)
    _scope, _inc, _queue, _roots, raw = _binding(decision)
    if (not isinstance(generation, str) or not _GENERATION.fullmatch(generation)
            or not isinstance(baseline, dict) or len(baseline) > MAX_MEMBERS
            or any(not _raw_path(path, raw) or not isinstance(sha, str)
                   or not _HEX64.fullmatch(sha) for path, sha in baseline.items())):
        raise DiscoveryBlocked('baseline_invalid')
    # A background origin plan can accept more raw files than the bounded
    # discovery scan. Refuse *before* route publication rather than select
    # a candidate whose source cursor can never advance. Retain the
    # supplied baseline so the next sync discovers intervening revisions.
    _raw_snapshot(decision, raw)
    with _locked(lock, WORKER_LOCK_SECONDS):
        existing = _read(state_path)
        if existing is not None:
            _validate_state(existing, decision)
            if existing['rawSnapshot'] == baseline:
                return existing['rawSnapshot']
            if not replace_inert:
                raise DiscoveryBlocked('baseline_changed')
        _write(state_path, _state_doc(decision, generation, baseline, {}))
        return baseline


def _changed_files(pending, roots, snapshot):
    """The changedFiles shape enqueue_changed_sources already consumes."""
    files = {}
    for path, sha in sorted(pending.items()):
        name, rel = path.split('/', 1)
        entry = files.setdefault(name, {'root': roots[name], 'created': [], 'updated': [],
                                        'deleted': [], 'revisions': {}})
        entry['updated' if path in snapshot else 'deleted'].append(rel)
        entry['revisions'][rel] = sha
    return files


def _project_config(decision):
    """Current settings, accepted only while they still name the bound route."""
    from memvane.settings import api as qmd_config
    cfg = qmd_config.load_project_config(decision['projectRoot'])
    roles = qmd_config.role_map(cfg)
    if (cfg.get('indexing') is not True
            or sorted(cfg.get('collections') or []) != sorted(decision['collectionRoots'])
            or any(roles.get(item['name']) != item['role'] for item in decision['collections'])):
        raise DiscoveryBlocked('settings_changed')
    return cfg


def _outcome(state, reason=None, **extra):
    return {'state': state, 'reason': reason, **extra}


def _wake_compile_best_effort(project_root: str) -> None:
    """Best-effort wake for skipped pending paths; drain state must not fail."""
    try:
        from memvane.runtime import api as runtime_work
        runtime_work.request('laya-compile', project_root)
    except Exception:
        pass


def drain_after_sync(decision, observed, *, recheck, view_generation=None,
                     raw_snapshot=None, previous_generation=None):
    """Discover, journal and enqueue changed raw revisions; bounded, one pass.

    `recheck` re-proves the selected route and raises on change. Outcomes:
    drained (nothing pending), pending (no accepted grant yet, or capped),
    blocked (fail closed; no cursor write, the observed active grants are retired
    with the wake) and retry (transient; keep the wake). Unexpected errors
    propagate, so the runtime dispatcher keeps the wake and its grants.
    ``view_generation`` is the selected view head. ``raw_snapshot`` is
    that pass's own raw scan (the sync's
    source observation, same roots and bounds); without one the raw roots are
    scanned here.
    """
    phases = ((observed.get('grants'), observed.get('provisional'))
              if isinstance(observed, dict) else ())
    seen_ids = {grant for seen in phases if isinstance(seen, dict)
                for kind in GRANT_KINDS for grant in seen.get(kind) or ()
                if isinstance(grant, str)}
    try:
        state_path, grants_path, lock = _paths(decision)
        _scope, _inc, _queue, roots, raw = _binding(decision)
        with _locked(lock, WORKER_LOCK_SECONDS):
            try:
                return _drain_locked(decision, seen_ids, recheck, state_path,
                                     grants_path, roots, raw, observed.get('engines', {}),
                                     view_generation, raw_snapshot, previous_generation)
            except DiscoveryBlocked:
                # The dispatcher ACKs a blocked run's wake, so the grants it
                # observed end here too; a later wake must not inherit them.
                # A provisional one is not yet accepted and has its own wake.
                try:
                    _drop(grants_path, decision, seen_ids, provisional=False)
                except (DiscoveryBlocked, OSError):
                    pass
                raise
    except DiscoveryBusy as exc:
        return _outcome('retry', str(exc))
    except DiscoveryBlocked as exc:
        return _outcome('blocked', str(exc))


def _drain_locked(decision, seen_ids, recheck, state_path, grants_path, roots, raw, seen_engines,
                  view_generation=None, raw_snapshot=None, previous_generation=None):
    # Whether this run starts the cursor; a blocked run raises and writes none.
    starting = not os.path.lexists(state_path)
    if os.path.isfile(decision['journalPath']):
        from memvane.wiki.pipeline import api as pipeline
        try:
            with pipeline.open_pipeline(decision['projectRoot'], readonly=not seen_ids) as ledger:
                result = _drain_once(decision, seen_ids, recheck, state_path, grants_path, roots, raw, seen_engines,
                                     view_generation, raw_snapshot, previous_generation, ledger=ledger)
        except FileNotFoundError:
            result = _drain_once(decision, seen_ids, recheck, state_path, grants_path, roots, raw, seen_engines,
                                 view_generation, raw_snapshot, previous_generation)
        except sqlite3.Error:
            raise DiscoveryBusy('source_ledger_unavailable') from None
    else:
        result = _drain_once(decision, seen_ids, recheck, state_path, grants_path, roots, raw, seen_engines,
                             view_generation, raw_snapshot, previous_generation)
    if starting:
        result['cursorStarted'] = True
    return result


def _prefix_digest(snapshot, key):
    return hashlib.sha256(_encode(sorted(item for item in snapshot.items() if item[0] <= key))).hexdigest()


def _drain_once(decision, seen_ids, recheck, state_path, grants_path, roots, raw, seen_engines,
                view_generation=None, raw_snapshot=None, previous_generation=None, *, ledger=None):
    from memvane.wiki.intake.discovery_policy import (active_revisions, deferred_keys, finish_discovery,
                                                     observed_delta, read_cursor, save_cursor, settle_receipts)

    recheck()
    digest = _policy_digest(decision)
    state, reason, damaged = read_cursor(state_path, decision, (previous_generation, view_generation), digest)
    full = state is None
    diagnostic = dict(mode='full' if full else 'delta', cursorWrite='not_needed', receiptHits=0, verifiedHits=0)
    if reason is not None:
        diagnostic['cursorReason'] = reason
    branch = decision.get('discoveryBranch') or ''
    progress_key = 'discovery.fullProgress:' + decision['scopeId'] + ':' + branch
    spend_key = 'discovery.spentGrants:' + decision['scopeId']
    durable_spent = json.loads(ledger.meta_get(spend_key) or '[]') if ledger is not None else []
    spent = set(state['spentGrants']) if state else set()
    spent.update(durable_spent)
    # An ACK may have landed without its grant removal: finish that first.
    # 1: a spent grant must leave before it can admit new work; storage errors propagate.
    _drop(grants_path, decision, spent, provisional=False)
    live_ids, waiting = _read_grants(grants_path, decision)
    expired = {grant for phase in (live_ids, waiting) for ids in phase.values()
               for grant in ids if grant[12] != '8'}
    if expired:
        # 1: retire active and provisional approvals before handing any new work to the queue.
        _drop(grants_path, decision, expired)
        diagnostic.update(expiredGrants=len(expired), grantExpiryReason='grant_expired_on_upgrade')
    # Usable: observed before the scan (either phase) and active now, i.e.
    # every hook check passed, not revoked and not spent by an earlier ACK.
    usable = {kind: [grant for grant in live_ids[kind] if grant in seen_ids and grant not in expired]
              for kind in GRANT_KINDS}
    live = [kind for kind in GRANT_KINDS if usable[kind]]
    recorded_engines = (_read(grants_path) or {}).get('engines', {})
    engines = {kind: next((recorded_engines[grant] for grant in reversed(usable[kind])
                          if grant in recorded_engines and
                          recorded_engines[grant] == seen_engines.get(grant)), 'unknown')
               for kind in live}
    used = {grant for kind in live for grant in usable[kind]}
    if not isinstance(view_generation, str) or not _GENERATION.fullmatch(view_generation):
        raise DiscoveryBlocked('generation_unproved')
    head = view_generation
    snapshot = (dict(raw_snapshot) if isinstance(raw_snapshot, dict)
                else _raw_snapshot(decision, raw))
    sweep = hashlib.sha256(_encode([digest, roots, branch, decision['storeIncarnation']])).hexdigest()
    end = max(snapshot, default='')
    after = ''
    if full and ledger is not None:
        progress = json.loads(ledger.meta_get(progress_key) or '{}')
        if progress.get('sweep') == sweep and isinstance(progress.get('afterKey'), str):
            after = progress['afterKey']
            # The resumed prefix counts as observed only with the bytes this sweep saw.
            if after and progress.get('prefix') != _prefix_digest(snapshot, after):
                after = ''
            if after:
                end = progress.get('endKey', end)
    from memvane.wiki.intake import wiki_backfill as backfill
    # Existing synthetic/noninstalled cursors have no backfill contract. Keep
    # their unchanged/no-pending sync independent of compile configuration.
    cfg = _project_config(decision) if os.path.isfile(decision['journalPath']) else None
    complete_scan = snapshot

    def commit(snapshot, pending, grants):
        recheck()
        save_cursor(state_path, _state_doc(decision, head, snapshot, pending, grants, policy_digest=digest),
                     diagnostic, damaged=damaged and diagnostic.get('cursorArchive') != 'preserved')

    def report(result, *, dispatch=True):
        result.update(diagnostic)
        result['pendingRevisions'] = result.get('pending', 0)
        if overflow:
            result['overflow'] = overflow
        if initial is not None:
            result['initialBackfill'] = (backfill.dispatch(
                decision, initial, complete_scan, cfg, recheck=recheck)
                if dispatch else backfill.summary(initial))
        return result

    diagnostic['rediscoveredRevisions'] = len(snapshot) if full else 0
    if full:
        snapshot = {key: sha for key, sha in snapshot.items() if key <= end}
        baseline = {key: sha for key, sha in snapshot.items() if key <= after}
        state = _state_doc(decision, head, baseline, {}, policy_digest=digest)
    before = state['pending']
    new_keys = snapshot.keys() - state['rawSnapshot'].keys()
    snapshot, pending, frozen, overflow = observed_delta(state, snapshot, decision, roots, MAX_PENDING)
    page = sorted(pending)
    exact, review_ready, invalid = set(), set(), set()
    if ledger is not None:
        exact, review_ready, invalid = settle_receipts(
            decision, roots, {key: pending[key] for key in page if key in snapshot}, ledger, recheck,
            compile_cfg=cfg.get('compile') if cfg is not None else None)
        diagnostic['invalidReceipts'] = len(invalid)
        diagnostic['receiptHits'] = len(exact)
        diagnostic['workerFreeKeys'] = len(review_ready)
        pending = {key: sha for key, sha in pending.items() if key not in exact | review_ready | invalid}
    active = active_revisions(decision, roots, pending, ledger)
    if active:
        pending = {key: sha for key, sha in pending.items() if key not in active}
        _wake_compile_best_effort(decision['projectRoot'])
    initial = (backfill.discover(decision, complete_scan, cfg, live, engines, completed=exact | review_ready | invalid)
               if cfg is not None else None)

    def progress(deferred):
        reached = after
        for key in page:
            if key in deferred:
                break
            reached = max(reached, key)
        resume = reached if deferred or overflow else ''
        return _encode(dict(sweep=sweep, endKey=end, afterKey=resume,
                            prefix=_prefix_digest(complete_scan, resume) if resume else None)).decode('utf-8')

    def queue_settlement(plan):
        result = plan['result']
        updates = {spend_key: _encode(sorted(used)).decode('utf-8')}
        if full:
            updates[progress_key] = progress(deferred_keys(result))
        return updates
    journaled = {**frozen, **pending}
    # Preserve absence until ACK so a deferred first observation can still
    # resume a previously settled edit event the next time a grant arrives.
    journal_snapshot = {key: sha for key, sha in snapshot.items() if key not in new_keys or key not in pending}
    if full or state['baseGen'] != head or journaled != before or state['rawSnapshot'] != journal_snapshot:
        commit(journal_snapshot, journaled, spent)
    return finish_discovery(decision, pending, snapshot, frozen, new_keys, roots, cfg, live, engines,
                             ledger if ledger is not None and not ledger.readonly else None,
                             full, progress_key, progress, queue_settlement, overflow, recheck,
                             commit, report, grants_path, used, initial, head)
