"""Resident-owned cleanup for dedicated indexes of persistently missing projects."""
from __future__ import annotations

from contextlib import ExitStack, nullcontext
from functools import lru_cache, partial
import math
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

from memvane.install import project_cleanup_evidence as evidence
from memvane.install.locks import install_lock
from memvane.install.project_cleanup_files import (
    DIGEST, FILES, HASH_BYTES, INSTALL_ID, Hold, arena_inventory, arena_paths,
    cache_directory, cache_recheck, check_image, cleanup_targets, directory,
    events_owner, file_info, has, holding, inventory, json_value, named, named_image, node,
    read_file, rename_noreplace, require, same_directory, write_record,
)
from memvane.kernel.memvane_paths import STATE_FORMAT, state_base
from memvane.kernel.persistent_identity import persistent_node_equal

SCHEMA = 'memvane-project-cleanup-v1'
ARENA_SCHEMA = 'memvane-project-cleanup-v2'
GRACE = 24 * 60 * 60
GAP = 60
SKEW = 60
RECORD_DIR = 'project-cleanup'
WAITING = ('first_missing', 'grace_period')
RESET = ('project_returned', 'project_replaced', 'project_moved', 'project_relocated',
         'project_parent_changed', 'project_unobservable', 'clock_unproved', 'install_identity_changed', 'registry_changed')
BUSY = ('busy', 'install_busy', 'initial_build_busy', 'reader_lifetime_busy')
FAILURES = (OSError, ValueError, RuntimeError, sqlite3.Error, TypeError, KeyError, AttributeError)
KNOWN = (*WAITING, *RESET, 'busy', 'other_install', 'linked_checkout', 'live_build',
         'build_unproved', 'evidence_incomplete', 'wake_evidence_unavailable', 'registry_pending',
         'purge_irreversible',
         'install_file_changed', 'unsafe_install_file', 'image_budget_exceeded', 'removed')


def _base(home=None):
    base = state_base(home)
    if os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1':
        account = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        actual = base.resolve()
        require(actual != account and account not in actual.parents)
    return base


def _path(base):
    return base / 'auto-context' / RECORD_DIR


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _node(value):
    return (isinstance(value, list) and len(value) == 2 and
            all(type(item) is int and item >= 0 for item in value) and value[1] > 0)


def _hex(value, regex):
    return isinstance(value, str) and regex.fullmatch(value)


def _load(fd, install_id):
    raw = read_file(fd, install_id + '.json')
    if raw is None:
        return None
    value = json_value(raw)
    require(set(value) == {'schema', 'installId', 'projectRoot', 'phase', 'reason',
                           'clock', 'parent', 'proof', 'transaction', 'completedAt'}
            and value['schema'] in (SCHEMA, ARENA_SCHEMA) and value['installId'] == install_id
            and value['reason'] in KNOWN)
    project = evidence.path_value(value['projectRoot'])
    phase = value['phase']
    require(phase in ('tracking', 'staging', 'purging', 'interrupted', 'completed'))
    anchor = value['clock']
    if anchor is not None:
        require(isinstance(anchor, dict) and set(anchor) ==
                {'boot', 'firstWall', 'firstTick', 'seen'} and
                isinstance(anchor['boot'], str) and 0 < len(anchor['boot']) <= 64 and
                _number(anchor['firstWall']) and _number(anchor['firstTick']) and
                type(anchor['seen']) is int and anchor['seen'] in (1, 2))
    proof = value['proof']
    if proof is not None:
        require(isinstance(proof, dict) and set(proof) ==
                {'projectRoot', 'projectNode', 'routeSha256', 'metadataSha256', 'stateNode', 'worktrees'} and
                proof['projectRoot'] == str(project) and _node(proof['projectNode']) and
                _node(proof['stateNode']) and _hex(proof['routeSha256'], DIGEST) and
                _hex(proof['metadataSha256'], DIGEST) and isinstance(proof['worktrees'], list)
                and len(proof['worktrees']) <= 256)
        for item in proof['worktrees']:
            require(isinstance(item, list) and len(item) == 2 and _node(item[1]))
            evidence.path_value(item[0])
    parent = value['parent']
    require(parent is None or _node(parent))
    transaction = value['transaction']
    if phase == 'tracking':
        require(value['schema'] == SCHEMA and transaction is None and
                value['completedAt'] is None and value['reason'] != 'removed')
        return value
    fields = {'token', 'files', 'purged'}
    if value['schema'] == ARENA_SCHEMA:
        fields.add('arena')
    require(proof is not None and parent is not None and isinstance(transaction, dict)
            and set(transaction) == fields and _hex(transaction['token'], INSTALL_ID))
    arena = transaction.get('arena')
    if 'arena' in fields:
        require(isinstance(arena, dict) and arena.get('status') in ('absent', 'included', 'preserved'))
        if arena['status'] == 'included':
            require(set(arena) == {'status', 'node', 'nonce'} and _node(arena['node'])
                    and _hex(arena['nonce'], INSTALL_ID))
        else:
            require(set(arena) == {'status'})
    nested = set(arena_paths(arena))
    files = transaction['files']
    require(isinstance(files, dict) and set(files) <= set(FILES) | nested
            and {'store.sqlite', 'journal.sqlite'} | nested <= set(files))
    for image in files.values():
        require(isinstance(image, list) and len(image) == 6
                and all(type(n) is int and n >= 0 for n in image[:-1])
                and image[0] > 0 and image[1] <= HASH_BYTES and _hex(image[-1], DIGEST))
    require(sum(image[1] for image in files.values()) <= HASH_BYTES)
    count = transaction['purged']
    require(type(count) is int and 0 <= count <= len(files))
    if phase == 'completed':
        require(count == len(files) and _number(value['completedAt']) and value['reason'] == 'removed')
    else:
        require(value['completedAt'] is None and value['reason'] != 'removed'
                and (phase != 'staging' or count == 0))
    return value


def _public(record):
    reason = record['reason']
    anchor = None if reason in RESET else record['clock']
    phase = record['phase']
    state = ('completed' if phase == 'completed' else
             'interrupted' if phase in ('purging', 'interrupted') else
             'observing' if reason == 'first_missing' else
             'scheduled' if reason == 'grace_period' else 'preserved')
    arena = (record['transaction'] or {}).get('arena', {})
    cache_state = arena.get('status', 'not_checked')
    if cache_state == 'included' and state == 'completed':
        cache_state = 'removed'
    return {
        'installId': record['installId'], 'projectRoot': record['projectRoot'],
        'state': state, 'reason': reason,
        'firstMissingAt': anchor['firstWall'] if anchor else None,
        'eligibleAt': (anchor['firstWall'] + GRACE if anchor and anchor['seen'] == 2 else None),
        'completedAt': record['completedAt'],
        'vectorCache': cache_state,
    }


def status(home=None):
    """UI reader: no mkdir, lock, registry reconciliation or source inspection."""
    try:
        with directory(_path(_base(home)), private=True) as fd:
            names = sorted(os.listdir(fd))
            require(len(names) <= evidence.MAX_INSTALLS)
            installs = []
            for name in names:
                if not name.endswith('.json') or not INSTALL_ID.fullmatch(name[:-5]):
                    continue
                record = _load(fd, name[:-5])
                require(record is not None)
                installs.append(_public(record))
            return {'status': 'ok', 'installs': installs}
    except FileNotFoundError:
        return {'status': 'absent', 'installs': []}
    except FAILURES:
        return {'status': 'unavailable', 'installs': []}


@lru_cache(maxsize=1)
def _boot():
    try:
        if sys.platform == 'darwin':
            result = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'],
                                    capture_output=True, text=True, check=True, timeout=1)
            return result.stdout.strip() or None
        return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip() or None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def _clock():
    return _boot(), time.time(), time.monotonic()


def _advance(record, clock):
    boot, wall, tick = clock
    require(isinstance(boot, str) and 0 < len(boot) <= 64 and _number(wall) and _number(tick),
            'clock_unproved')
    first = record['clock']
    if first is None:
        record['clock'] = {'boot': boot, 'firstWall': wall, 'firstTick': tick, 'seen': 1}
        record['reason'] = 'first_missing'
        return False
    elapsed, monotonic = wall - first['firstWall'], tick - first['firstTick']
    require(first['boot'] == boot and elapsed >= 0 and monotonic >= 0
            and abs(elapsed - monotonic) <= SKEW, 'clock_unproved')
    if min(elapsed, monotonic) < GAP:
        return False
    first['seen'] = 2
    record['reason'] = 'grace_period'
    return min(elapsed, monotonic) >= GRACE


def _reason(error):
    code = str(error)
    if code in BUSY:
        return 'busy'
    return code if code in KNOWN else 'evidence_incomplete'


def _reobserve_move(record):
    """Whether this pass observes a recorded move again, from a fresh proof.

    ``project_moved`` comes from the parent-folder census, which cannot follow the
    folder further. The inode lookup can, so it also settles those older records.
    A record with staged files keeps the proof that its rollback needs.
    """
    moved = record['reason'] == 'project_relocated' or (
        record['reason'] == 'project_moved' and evidence.inode_lookup())
    if moved and record['transaction'] is None:
        record.update(proof=None, parent=None, clock=None)
    return moved


def _critical(key):
    return key.startswith(('store.sqlite', 'journal.sqlite'))


def _retired_predecessor(base, state, project, *, inode=None, route_sha=None):
    """Prove that a previous install has completed or irreversibly begun removal."""
    state = Path(state)
    try:
        require(state.parent == base / 'installs' and _hex(state.name, INSTALL_ID))
        with directory(_path(base), private=True) as fd:
            receipt = _load(fd, state.name)
        require(receipt is not None and receipt['phase'] in ('completed', 'interrupted') and
                receipt['projectRoot'] == project and
                (inode is None or receipt['proof']['projectNode'][1] == inode) and
                (route_sha is None or receipt['proof']['routeSha256'] == route_sha))
        with directory(state, private=True) as fd:
            evidence.metadata_matches(state, fd, receipt['proof'], persisted=True)
            transaction = receipt['transaction']

            def missing(name):
                return not has(fd, name) and not has(fd, holding(transaction['token'], name))

            if receipt['phase'] == 'completed':
                return all(missing(name) for name in FILES if _critical(name))
            # The canonical route stays unavailable while an acknowledged
            # missing SQLite image makes the old staged selection unrestorable.
            ordered = (*FILES[:-1], *arena_paths(transaction.get('arena')), FILES[-1])
            written = [name for name in ordered if name in transaction['files']]
            deleted = transaction['purged'] + (receipt['reason'] == 'purge_irreversible')
            return (not has(fd, 'store.sqlite') and
                    any(_critical(name) and missing(name) for name in written[:deleted]))
    except FAILURES:
        return False


def retired_project_route(project, install_id, route_sha, recorded_root):
    """Allow only the exact project's old route to be replaced by setup.

    ``recorded_root`` is the root its pointers name: ``project`` itself, or the
    folder's earlier path. The receipt must name the same root, and the folder at
    ``project`` must be the inode that receipt proved.
    """
    try:
        require(_hex(install_id, INSTALL_ID) and _hex(route_sha, DIGEST))
        base = _base()
        with directory(project) as fd:
            return _retired_predecessor(base, base / 'installs' / install_id, recorded_root,
                                        inode=os.fstat(fd).st_ino, route_sha=route_sha)
    except FAILURES:
        return False


def _rebind_after_boot(state, fd, project, record):
    """Keep an existing intent with inode/manifest evidence across a renumbered device."""
    proof = record['proof']
    evidence.metadata_matches(state, fd, proof, persisted=True)
    current_state = node(os.fstat(fd))
    previous_dev = proof['stateNode'][0]
    with directory(project.parent) as parent_fd:
        current_parent = node(os.fstat(parent_fd))
        require(persistent_node_equal(record['parent'], current_parent) and
                same_directory(parent_fd, project.parent), 'project_parent_changed')
    project_dev = proof['projectNode'][0]
    expected_dev = current_state[0] if project_dev == previous_dev else project_dev
    require(current_parent[0] == expected_dev, 'project_parent_changed')
    arena = record['transaction'].get('arena', {})
    if 'node' in arena:
        with cache_directory(fd) as cache_fd:
            require(cache_fd is not None, 'install_file_changed')
            current_cache = node(os.fstat(cache_fd))
            require(persistent_node_equal(arena['node'], current_cache), 'install_file_changed')
            cache_recheck(fd, cache_fd, current_cache)
        arena['node'] = current_cache
    proof['stateNode'] = current_state
    proof['projectNode'][0] = expected_dev
    for _, identity in proof['worktrees']:
        if identity[0] == previous_dev:
            identity[0] = current_state[0]
    record['parent'] = current_parent
    record['clock'] = None


class Maintenance:
    """A bounded resident tick. Only the live service owner wires this instance."""

    def __init__(self, *, clock=_clock, owner=None):
        self.clock = clock
        self.owner = owner
        self.cursor = ''

    def _assert_owner(self):
        if self.owner is None:
            require(os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1')
        else:
            require(self.owner(), 'busy')

    def run(self):
        from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
        from memvane.registry import api as registry

        try:
            self._assert_owner()
            base = _base()
            require_cached_plugin_for_live_write(base)
            with directory(base, private=True) as fd:
                layout = ('{"stateFormat":%d}\n' % STATE_FORMAT).encode('ascii')
                require(read_file(fd, 'layout.json') == layout)
            view = registry.snapshot(reconcile=False)
            if view['status'] == 'ok' and _number(wall := self.clock()[1]):
                registry.reconcile(now=wall, worktrees=False, backfill_page=0)
                view = registry.snapshot(reconcile=False)
            rows = view['rows']
            require(view['status'] == 'ok' and len(rows) < evidence.MAX_REGISTRY_ROWS)
            candidates = sorted((row for row in rows if row['kind'] == 'main' and
                                 _hex(row['installId'], INSTALL_ID)),
                                key=lambda row: row['installId'])
            next_rows = [row for row in candidates if row['installId'] > self.cursor]
            if not next_rows:
                self.cursor = ''
                next_rows = candidates
            for row in next_rows[:8]:
                self.cursor = row['installId']
                try:
                    if self._candidate(base, rows, row):
                        break  # At most one hash/stage/purge or rollback attempt per resident tick.
                except FAILURES:
                    # An unreadable record or namespace freezes only that install.
                    continue
        except FAILURES:
            pass

    def _candidate(self, base, rows, row):
        install_id = row['installId']
        project = evidence.path_value(row['projectRoot'])
        state = base / 'installs' / install_id
        require(row['stateRoot'] == str(state), 'registry_changed')
        path = _path(base)
        try:
            with directory(path, private=True) as fd:
                record = _load(fd, install_id)
        except FileNotFoundError:
            record = None
        if record is None:
            if row['status'] == 'detached' and row['reason'] not in ('missing', 'root_moved'):
                return
            # Live roots need no state. Treat an unknown parent and every
            # non-ENOENT condition as missing evidence, not an observation.
            try:
                with directory(project.parent) as fd:
                    if named(project.name, fd=fd) is not None and row['reason'] != 'root_moved':
                        return
            except (OSError, Hold):
                pass  # The checked observation below records the preservation reason.
            record = {'schema': SCHEMA, 'installId': install_id, 'projectRoot': str(project),
                      'phase': 'tracking', 'reason': 'evidence_incomplete', 'clock': None,
                      'parent': None, 'proof': None, 'transaction': None, 'completedAt': None}
        if record['phase'] == 'completed':
            return
        heavy = rebinding = False
        with directory(path, private=True, create=True) as records:
            def save():
                self._assert_owner()
                require(same_directory(records, path))
                write_record(records, install_id + '.json', record)

            try:
                require(record['projectRoot'] == str(project), 'registry_changed')
                require(row['status'] != 'conflict', 'other_install')
                require(row['status'] != 'detached' or row['reason'] in ('missing', 'root_moved'),
                        'registry_changed')
                require(_reobserve_move(record) or record['reason'] not in (
                    'registry_changed', 'project_replaced', 'install_identity_changed', 'project_moved'),
                        record['reason'])
                now = self.clock()
                with directory(state, private=True) as fd:
                    anchor, proof = record['clock'], record['proof']
                    new_boot = anchor is not None and anchor['boot'] != now[0]
                    unanchored_device_change = (anchor is None and record['transaction'] is not None and
                                                proof['stateNode'][0] != os.fstat(fd).st_dev)
                    if new_boot or unanchored_device_change:
                        require(record['transaction'] is not None and isinstance(now[0], str) and now[0],
                                'clock_unproved')
                        rebinding = True
                        _rebind_after_boot(state, fd, project, record)
                        rebinding = False
                    if record['proof'] is None:
                        record['proof'] = evidence.prove(state, fd, row)
                    proof = record['proof']
                    parent, present = evidence.project_absence(project, proof['projectNode'],
                                                               parent=record['parent'])
                    if present:
                        record['clock'] = None
                        if record['transaction'] is not None:
                            heavy = True
                            self._restore(state, fd, record, save)
                        raise Hold(present)
                    record['parent'] = parent
                    evidence.metadata_matches(state, fd, proof)
                    _, present = evidence.project_absence(project, proof['projectNode'],
                                                          parent=parent, census=True)
                    require(present is None, present)
                    try:
                        evidence.reference_targets(rows, row, proof,
                                                   completed=partial(_retired_predecessor, base))
                        if _advance(record, now):
                            heavy = True
                            self._execute(base, state, fd, project, row, record, save, now)
                    except evidence.LinkedCheckoutReturned:
                        record['clock'] = None
                        if record['transaction'] is not None:
                            heavy = True
                            self._restore(state, fd, record, save)
                        raise
            except FAILURES as exc:
                if record['phase'] == 'completed':
                    record['phase'] = 'purging'
                    record['completedAt'] = None
                if record['phase'] == 'purging' or str(exc) == 'purge_irreversible':
                    record['phase'] = 'interrupted'
                record['reason'] = _reason(exc)
                if record['reason'] in RESET and not rebinding:
                    record['clock'] = None
                if record['reason'] == 'clock_unproved' and record['phase'] == 'tracking':
                    record['proof'] = None
                    record['parent'] = None
            save()
        return heavy

    def _final_proof(self, state, fd, project, record, *, census=False):
        self._assert_owner()
        require(same_directory(fd, state), 'install_identity_changed')
        proof = record['proof']
        _, present = evidence.project_absence(project, proof['projectNode'],
                                              parent=record['parent'], census=census)
        require(present is None, present)

    def _queue(self, state, fd, transaction):
        canonical = file_info(fd, 'store.sqlite') is not None
        if transaction is None:
            require(canonical, 'install_file_changed')
            return state / 'store.sqlite'
        aside = holding(transaction['token'], 'store.sqlite')
        staged = file_info(fd, aside) is not None
        require(not (canonical and staged), 'install_file_changed')
        if canonical:
            return state / 'store.sqlite'
        if staged:
            return state / aside
        require(transaction['purged'] >= len(transaction['files']) - 1, 'install_file_changed')
        return None

    def _reference_check(self, base, state, route, row, proof):
        from memvane.registry import api as registry
        latest = registry.snapshot(reconcile=False)
        require(latest['status'] == 'ok' and len(latest['rows']) < evidence.MAX_REGISTRY_ROWS)
        candidates = [item for item in latest['rows'] if item['kind'] == 'main' and
                      item['installId'] == state.name and item['targetRoot'] == proof['projectRoot']]
        require(len(candidates) == 1 and all(candidates[0][key] == row[key] for key in
                ('projectRoot', 'stateRoot', 'inode', 'incarnation')), 'registry_changed')
        current = candidates[0]
        require(current['status'] == 'detached' and current['reason'] == 'missing', 'registry_pending')
        evidence.references(base, state, route, latest['rows'], current, proof,
                            completed=partial(_retired_predecessor, base))
        return current

    def _execute(self, base, state, fd, project, row, record, save, now):
        from memvane.journal import api as journal
        from memvane.runtime import api as runtime

        install_id = state.name
        with install_lock(state), journal.build_owner(state) as built, ExitStack() as pins:
            require(built, 'busy')
            queue = self._queue(state, fd, record['transaction'])

            def current_queue():
                return self._queue(state, fd, record['transaction'])

            owner = runtime.sync_owner(queue, recheck_queue=current_queue) if queue else nullcontext(None)
            with owner as claimed:
                require(queue is None or claimed is not None, 'busy')
                pins.enter_context(journal.reader_lifetime(install_id, exclusive=True))
                pins.enter_context(events_owner(fd))
                self._final_proof(state, fd, project, record, census=True)
                route, build = evidence.metadata_matches(state, fd, record['proof'])
                current = self._reference_check(base, state, route, row, record['proof'])
                if record['transaction'] is None:
                    require(evidence.prove(state, fd, current) == record['proof'],
                            'install_identity_changed')
                    files = inventory(fd)
                    arena, vector_files = arena_inventory(fd, route['storeIncarnation'], files)
                    record['transaction'] = {'token': uuid4().hex, 'files': {**files, **vector_files},
                                             'purged': 0, 'arena': arena}
                    record['schema'] = ARENA_SCHEMA
                    record['phase'] = 'staging'
                    save()  # Persist the exact images before renaming any name.
                transaction = record['transaction']
                expected_cache = transaction.get('arena', {}).get('node')
                cache_fd = (pins.enter_context(cache_directory(fd, expected=expected_cache))
                            if expected_cache is not None else None)
                targets = cleanup_targets(transaction, fd, cache_fd)

                def recheck():
                    self._final_proof(state, fd, project, record)
                    cache_recheck(fd, cache_fd, expected_cache)

                def recheck_purge():
                    self._reference_check(base, state, route, row, record['proof'])
                    recheck()

                self._stage(targets, record, recheck)
                stamps = self._staged_images(targets, record, purging=record['phase'] != 'staging')
                self._final_proof(state, fd, project, record, census=True)
                self._reference_check(base, state, route, row, record['proof'])
                self._final_proof(state, fd, project, record)
                require(journal.build_retire_project_pointer(build) in ('retired', 'absent'), 'other_install')
                if record['phase'] != 'purging':
                    record['phase'] = 'purging'
                    save()
                self._purge(targets, record, save, stamps, recheck_purge, store=False)
            # The sync owner's final validation requires its inode still named.
            # No released writer can open the canonical store: all source names
            # are absent, while install/build/reader/events exclusions stay held.
            self._purge(targets, record, save, stamps, recheck_purge, store=True)
            # A return after the last durable unlink cannot undo the actual
            # effect. Finish its receipt without another destructive step.
            self._assert_owner()
            require(same_directory(fd, state), 'install_identity_changed')
            cache_recheck(fd, cache_fd, expected_cache)
            require(not any(has(parent, name) or has(parent, holding(transaction['token'], name))
                            for _, parent, name in targets), 'install_file_changed')
            record['phase'] = 'completed'
            record['reason'] = 'removed'
            record['completedAt'] = now[1]
            save()

    def _stage(self, targets, record, recheck):
        if record['phase'] != 'staging':
            return
        transaction = record['transaction']
        token, images = transaction['token'], transaction['files']
        for key, fd, name in targets:
            aside = holding(token, name)
            live, staged = has(fd, name), has(fd, aside)
            if key not in images:
                require(not live and not staged, 'install_file_changed')
                continue
            require(live != staged, 'install_file_changed')
            if live:
                recheck()
                check_image(fd, name, images[key], moved=False)
                recheck()
                named_image(fd, name, images[key], moved=False)
                rename_noreplace(fd, name, aside)
                os.fsync(fd)
                named_image(fd, aside, images[key], moved=True)

    def _staged_images(self, targets, record, *, purging):
        transaction = record['transaction']
        token, images, count = (transaction[key] for key in ('token', 'files', 'purged'))
        stamps = {}
        for index, (key, fd, name) in enumerate(target for target in targets if target[0] in images):
            aside = holding(token, name)
            if not has(fd, aside):
                # A crash can follow one successful unlink before its
                # progress is checkpointed. No later missing image is valid.
                require(purging and index <= count, 'install_file_changed')
            else:
                require(index >= count, 'install_file_changed')
                stamps[key] = check_image(fd, aside, images[key], moved=True)
        require(not any(has(fd, name) for _, fd, name in targets), 'install_file_changed')
        return stamps

    def _purge(self, targets, record, save, stamps, recheck, *, store):
        transaction = record['transaction']
        token, images = transaction['token'], transaction['files']
        pending = [target for target in targets if target[0] in images]
        stop = len(pending) if store else len(pending) - 1
        for index in range(transaction['purged'], stop):
            key, fd, name = pending[index]
            recheck()
            aside = holding(token, name)
            require(not any(has(parent, leaf) for _, parent, leaf in targets), 'install_file_changed')
            if key in stamps:
                require(named_image(fd, aside, images[key], moved=True) == stamps[key],
                        'install_file_changed')
                os.unlink(aside, dir_fd=fd)
                os.fsync(fd)
            else:
                require(not has(fd, aside), 'install_file_changed')
            transaction['purged'] = index + 1
            save()

    def _restore(self, state, fd, record, save):
        # A returning project gets the entire intact SQLite image back. Logs
        # and the derived arena can collide with older writers independently.
        transaction = record['transaction']
        from memvane.journal import api as journal
        from memvane.runtime import api as runtime
        with install_lock(state), journal.build_owner(state) as built:
            require(built, 'busy')
            queue = self._queue(state, fd, transaction)
            require(queue is not None, 'purge_irreversible')
            with runtime.sync_owner(queue, recheck_queue=lambda: self._queue(state, fd, transaction)) as owner:
                require(owner is not None, 'busy')
                with journal.reader_lifetime(state.name, exclusive=True), events_owner(fd):
                    evidence.metadata_matches(state, fd, record['proof'])
                    token, images = transaction['token'], transaction['files']
                    staged = {}
                    for name in (name for name in FILES if _critical(name)):
                        aside = holding(token, name)
                        live, held = has(fd, name), has(fd, aside)
                        if name not in images:
                            require(not live and not held, 'install_file_changed')
                            continue
                        missing = 'purge_irreversible' if record['phase'] != 'staging' else 'install_file_changed'
                        require(live or held, missing)
                        require(not (live and held), 'install_file_changed')
                        stamp = check_image(fd, aside if held else name, images[name], moved=True)
                        if held:
                            staged[name] = stamp
                    for name, stamp in staged.items():
                        self._assert_owner()
                        require(same_directory(fd, state), 'install_identity_changed')
                        aside = holding(token, name)
                        require(named_image(fd, aside, images[name], moved=True) == stamp,
                                'install_file_changed')
                        rename_noreplace(fd, aside, name)
                        os.fsync(fd)
                    self._restore_derived(state, fd, transaction)
                    record['transaction'] = None
                    record['schema'] = SCHEMA
                    record['phase'] = 'tracking'
                    save()

    def _restore_derived(self, state, fd, transaction):
        token, images = transaction['token'], transaction['files']
        expected_cache = transaction.get('arena', {}).get('node')
        with ExitStack() as stack:
            cache_fd = None
            if expected_cache is not None:
                try:
                    cache_fd = stack.enter_context(cache_directory(fd, expected=expected_cache))
                except (OSError, ValueError):
                    pass  # A moved cache cannot prevent reattachment of intact database files.
            scope = transaction if cache_fd is not None else {}
            for key, parent, name in cleanup_targets(scope, fd, cache_fd):
                if _critical(key) or key not in images:
                    continue
                aside = holding(token, name)
                try:
                    if has(parent, name) or not has(parent, aside):
                        continue  # Leave both the regenerated file and the staged image intact.
                    stamp = check_image(parent, aside, images[key], moved=True)
                    self._assert_owner()
                    require(same_directory(fd, state), 'install_identity_changed')
                    if parent == cache_fd:
                        cache_recheck(fd, cache_fd, expected_cache)
                    require(named_image(parent, aside, images[key], moved=True) == stamp,
                            'install_file_changed')
                    rename_noreplace(parent, aside, name)
                    os.fsync(parent)
                except (OSError, ValueError):
                    continue  # The derived image stays held when its name or bytes cannot be reused.
