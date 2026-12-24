"""Proof that a missing project has a completed, dedicated installation."""
from __future__ import annotations

import fcntl
import hashlib
from itertools import islice
import os
from pathlib import Path
import re
import stat
import sys
import time

from memvane.install.project_cleanup_files import (
    DIR_FLAGS, FILE_FLAGS, Hold, INSTALL_ID, directory, file_info, json_value, named, node, read_file,
    require, same_directory,
)
from memvane.kernel.persistent_identity import persistent_node_equal

MAX_INSTALLS = 4096
MAX_REGISTRY_ROWS = 8192
POINTER_NAME = re.compile(r'[0-9a-f]{32}\.json\Z')


def path_value(value):
    require(isinstance(value, str) and 0 < len(value) <= 4096)
    path = Path(value)
    require(path.is_absolute() and path != Path('/') and str(path) == value
            and '..' not in path.parts and '\x00' not in value)
    return path


def inode_lookup():
    """macOS opens a file by its number; Linux has no unprivileged equivalent."""
    return sys.platform == 'darwin'


def _relocated(volume, inode):
    """True while the directory is still on ``volume`` under any name (Trash included).

    Only ``ENOENT`` proves that it is gone. Every other error reaches the caller,
    which keeps the index as ``project_unobservable``.
    """
    if not inode_lookup():
        return False
    try:
        found = os.stat(f'/.vol/{volume}/{inode}', follow_symlinks=False)
    except FileNotFoundError:
        return False
    require(found.st_ino == inode, 'project_unobservable')
    return stat.S_ISDIR(found.st_mode)


def project_absence(project, identity, *, parent=None, census=False):
    try:
        with directory(project.parent) as fd:
            found = named(project.name, fd=fd)
            if found is not None:
                return (None, 'project_returned' if stat.S_ISDIR(found.st_mode) and
                        found.st_ino == identity[1] and found.st_dev == identity[0]
                        and found.st_uid == os.getuid() else 'project_replaced')
            observed = node(os.fstat(fd))
            require(observed[0] == identity[0] and
                    (parent is None or parent == observed) and same_directory(fd, project.parent),
                    'project_parent_changed')
            if _relocated(observed[0], identity[1]):
                return None, 'project_relocated'
            if census:
                # Catch a rename within this still-mounted parent. An incomplete
                # census cannot certify that the recorded inode is gone.
                with os.scandir(fd) as entries:
                    for index, entry in enumerate(entries):
                        require(index < MAX_INSTALLS)
                        require(entry.inode() != identity[1], 'project_moved')
                require(named(project.name, fd=fd) is None, 'project_replaced')
            return observed, None
    except OSError as exc:
        raise Hold('project_unobservable') from exc


def _identity(value):
    require(isinstance(value, list) and len(value) == 2 and
            all(type(item) is int and item >= 0 for item in value) and value[1] > 0)
    return value


def _selected_metadata(state, fd):
    from memvane.journal import api as journal
    from memvane.kernel.memvane_version import same_major

    raw = read_file(fd, 'route.json')
    require(raw is not None)
    route, sha = journal.route_record(raw, state / 'journal.sqlite')
    require(route['installId'] == state.name and same_major(route['stateFormat']) and
            route['stateNode'][1] == os.fstat(fd).st_ino)
    ledger_raw = read_file(fd, 'ledger.json')
    build_raw = read_file(fd, 'build.json')
    require(ledger_raw is not None and build_raw is not None, 'build_unproved')
    ledger = json_value(ledger_raw)
    build = journal.build_read_v1(state)
    require(build is not None, 'build_unproved')
    require(build['phase'] == 'ready' and ledger.get('phase') == 'selected', 'live_build')
    identity = build['identity']
    require(set(ledger) == {'schema', 'epoch', 'phase', 'identity'} and
            ledger['schema'] == 'memvane-install-ledger-v1' and
            type(ledger['epoch']) is int and ledger['epoch'] >= 2 and
            ledger['identity'] == identity and identity['routeSha256'] == sha and
            all(identity[key] == route[key] for key in
                ('installId', 'scopeId', 'projectRoot', 'storePath', 'storeNode', 'storeIncarnation')))
    return route, sha, identity, hashlib.sha256(ledger_raw + b'\0' + build_raw).hexdigest()


def metadata_matches(state, fd, proof, *, persisted=False):
    route, sha, build, metadata = _selected_metadata(state, fd)
    live = node(os.fstat(fd))
    stable_node = (persistent_node_equal(live, proof['stateNode']) if persisted
                   else live == proof['stateNode'])
    require(route['projectRoot'] == proof['projectRoot'] and sha == proof['routeSha256']
            and metadata == proof['metadataSha256'] and stable_node, 'install_identity_changed')
    return route, build


def _local_project_node(reader, fd):
    project = _identity(reader['project_node'])
    state = _identity(reader['state_node'])
    # The two endpoint nodes were sealed together. On APFS the device number
    # may change between boots; same-volume membership remains provable from
    # the unchanged state inode and both stored device numbers.
    if project[0] == state[0]:
        return [os.fstat(fd).st_dev, project[1]]
    return project


def prove(state, fd, row):
    from memvane.journal import api as journal
    from memvane.kernel.memvane_version import writer_floor_allows
    from memvane.store import api as store

    route, sha, build, metadata = _selected_metadata(state, fd)
    require(route['projectRoot'] == row['projectRoot'] and route['stateRoot'] == row['stateRoot']
            and row['incarnation'] in (route['scopeId'], route['storeIncarnation']),
            'install_identity_changed')
    require(file_info(fd, 'journal.sqlite') is not None)
    info = file_info(fd, 'store.sqlite')
    require(info is not None and info.st_ino == route['storeNode'][1], 'install_identity_changed')
    with journal.read_only_journals(time.monotonic() + .5):
        saved = journal.inspect_journal(state / 'journal.sqlite')
    reader = saved['reader']
    require(saved['state'] == 'selected', 'live_build')
    require(writer_floor_allows(saved['writerFloor']) and
            saved['routeSha256'] == sha and saved['attestationSha256'] == build['attestationSha256']
            and saved['projectInode'] == row['inode'] and all(saved[key] == route[key] for key in
                ('installId', 'scopeId', 'projectRoot', 'storePath', 'storeIncarnation', 'stateFormat'))
            and reader is not None and reader['state'] == str(state)
            and reader['state_node'][1] == os.fstat(fd).st_ino)
    attestation, attestation_sha = journal.journal_attestation(state / 'journal.sqlite')
    require(attestation is not None and attestation_sha == build['attestationSha256'])
    header = store.read_header(state / 'store.sqlite', timeout=.2, all_worktrees=True,
                               worktree_id=reader['worktree_id'])
    require(header is not None and header['incarnation'] == route['storeIncarnation']
            and header['scope_id'] == route['scopeId'] and header['worktree'] is not None
            and header['worktree']['project_root'] == row['projectRoot']
            and header['worktree']['binding_digest'] == reader['worktree_binding']
            and header['settings_policy_digest'] == reader['settings_policy_digest'])
    repository_raw = header['repository_json'].encode('utf-8')
    require(hashlib.sha256(b'memvane-schema3-repository-v1\0' + repository_raw).hexdigest()
            == reader['repository_digest'])
    repository = json_value(repository_raw)
    project = path_value(route['projectRoot'])
    main = json_value(header['worktree']['record_json'])
    require(main['project']['path'] == str(project) and
            main['project']['ino'] == reader['project_node'][1])
    _repository(project, repository, main)
    worktrees = []
    for tree in header['worktrees']:
        if tree['worktree_id'] == reader['worktree_id']:
            continue
        tree_project = path_value(tree['project_root'])
        record = json_value(tree['record_json'])
        binding = record['project']
        require(binding['path'] == str(tree_project) and tree_project != project, 'linked_checkout')
        worktrees.append([str(tree_project), _identity([binding['dev'], binding['ino']])])
    return {
        'projectRoot': str(project), 'projectNode': _local_project_node(reader, fd),
        'routeSha256': sha, 'metadataSha256': metadata, 'stateNode': node(os.fstat(fd)),
        'worktrees': worktrees,
    }


def _repository(project, repository, main):
    kind = repository['kind']
    if kind == 'git':
        # Only a root checkout with its common Git directory inside the
        # missing project can lose all dynamically discoverable main routes.
        # A subdirectory install or separate git dir retains a live owner we
        # cannot infer from the missing path alone.
        require(path_value(repository['commonGitDir']['path']) == project / '.git'
                and repository['projectRelative'] == '.'
                and main['checkout']['path'] == str(project)
                and main['gitDir']['path'] == str(project / '.git'), 'linked_checkout')
    else:
        require(kind == 'non-git' and repository['projectRoot']['path'] == str(project)
                and repository['projectRoot']['ino'] == main['project']['ino'])


class LinkedCheckoutReturned(Hold):
    """The same installation's known checkout is live again."""


def reference_targets(rows, row, proof, *, completed):
    project = proof['projectRoot']
    require(row['targetRoot'] == row['projectRoot'] == project and row['kind'] == 'main'
            and row['inode'] == proof['projectNode'][1] and row['status'] in
            ('active', 'missing_pending', 'detached')
            and (row['status'] != 'detached' or row['reason'] == 'missing'), 'registry_changed')
    known = dict(proof['worktrees'])
    targets = {project, *known}
    for entry in rows:
        if entry['installId'] == row['installId']:
            if entry['kind'] == 'worktree':
                require(entry['stateRoot'] == row['stateRoot'], 'registry_changed')
                target = path_value(entry['targetRoot'])
                targets.add(str(target))
                if str(target) not in known:
                    # Registry-only historical rows have no trustworthy device
                    # identity. Their original parent must still be reachable.
                    with directory(target.parent) as fd:
                        live = named(target.name, fd=fd)
                        if (live is not None and stat.S_ISDIR(live.st_mode) and
                                live.st_uid == os.getuid() and live.st_ino == entry['inode']):
                            raise LinkedCheckoutReturned('linked_checkout')
                        require(live is None, 'linked_checkout')
                    continue
            else:
                require(entry == row, 'registry_changed')
        elif (entry['stateRoot'] == row['stateRoot'] or entry['targetRoot'] == project):
            retired = entry['kind'] == 'main' and entry['reason'] in ('missing', 'root_moved')
            require(entry['status'] == 'detached' and entry['stateRoot'] != row['stateRoot'] and
                    (entry['reason'] == 'released' or (retired and
                     completed(entry['stateRoot'], project, inode=entry['inode']))), 'other_install')
    for target, identity in known.items():
        _parent, present = project_absence(path_value(target), identity)
        if present in ('project_returned', 'project_relocated'):
            raise LinkedCheckoutReturned('linked_checkout')
        require(present is None, 'linked_checkout')
    return targets


def _build_pointers(base, state, project):
    expected = {'schema': 'memvane-initial-build-pointer-v1', 'projectRoot': project,
                'stateRoot': str(state), 'installId': state.name}
    pointer_path = hashlib.sha256(project.encode('utf-8')).hexdigest()[:32] + '.json'
    try:
        with directory(base / 'initial-builds', private=True) as fd:
            entries = os.listdir(fd)
            require(len(entries) <= MAX_INSTALLS)
            for name in entries:
                if not POINTER_NAME.fullmatch(name) and not (
                        name.startswith('.retiring-') and name.endswith('.json')):
                    continue
                raw = read_file(fd, name)
                require(raw is not None)
                pointer = json_value(raw)
                require(set(pointer) == set(expected) and pointer['schema'] == expected['schema']
                        and isinstance(pointer['installId'], str) and
                        INSTALL_ID.fullmatch(pointer['installId']))
                if (pointer['stateRoot'] == str(state) or pointer['installId'] == state.name
                        or pointer['projectRoot'] == project):
                    require(pointer == expected and name in
                            (pointer_path, '.retiring-' + state.name + '-' + pointer_path), 'other_install')
    except FileNotFoundError:
        pass  # A selected/ready build can have had its exact pointer retired.


def _unpublished_prepare(fd):
    """Recognize only the empty prefix left before the install writer stages route/store."""
    before = os.fstat(fd)
    with os.scandir(fd) as entries:
        names = {entry.name for entry in islice(entries, 3)}
    if names - {'laya-install.lock', 'runtime'}:
        return False
    lock = None
    try:
        if 'laya-install.lock' in names:
            identity = file_info(fd, 'laya-install.lock', maximum=0)
            require(identity is not None)
            lock = os.open('laya-install.lock', FILE_FLAGS, dir_fd=fd)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Hold('busy') from exc
            current = file_info(fd, 'laya-install.lock', maximum=0)
            require(current is not None and os.path.samestat(identity, os.fstat(lock)) and
                    os.path.samestat(identity, current))
        if 'runtime' in names:
            runtime = os.open('runtime', DIR_FLAGS, dir_fd=fd)
            try:
                info = os.fstat(runtime)
                current = named('runtime', fd=fd)
                require(current is not None and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0
                        and info.st_dev == before.st_dev and os.path.samestat(info, current))
                with os.scandir(runtime) as entries:
                    if next(entries, None) is not None:
                        return False
            finally:
                os.close(runtime)
        with os.scandir(fd) as entries:
            current_names = {entry.name for entry in islice(entries, 3)}
        return before.st_ctime_ns == os.fstat(fd).st_ctime_ns and names == current_names
    finally:
        if lock is not None:
            os.close(lock)


def _other_installs(state, route, *, completed):
    from memvane.journal import api as journal
    with directory(state.parent, private=True) as parent:
        names = os.listdir(parent)
        require(len(names) <= MAX_INSTALLS)
        for name in names:
            if name == state.name or not INSTALL_ID.fullmatch(name):
                continue
            other = state.parent / name
            with directory(other, private=True) as fd:
                raw = read_file(fd, 'route.json')
                if raw is None:
                    require(_unpublished_prepare(fd))
                    continue
                record = json_value(raw)
                require(record['installId'] == name and record['schema'] == 'memvane-route-v4')
                if (record['stateRoot'] == str(state) or record['storePath'] == route['storePath']
                        or record['storeIncarnation'] == route['storeIncarnation']):
                    raise Hold('other_install')
                if record['projectRoot'] == route['projectRoot']:
                    if completed(other, route['projectRoot']):
                        continue
                    with journal.read_only_journals(time.monotonic() + .3):
                        previous = journal.inspect_journal(other / 'journal.sqlite')
                    require(previous['state'] == 'restored', 'other_install')


def _wakes(targets):
    from memvane.runtime import api as runtime
    snapshots = []
    runtime.runtime_main(['snapshot-readonly'], execute=snapshots.append)
    require(len(snapshots) == 1)
    view = snapshots[0]
    require(view['status'] in ('read', 'absent'), 'wake_evidence_unavailable')
    for key in ('wakes', 'overflowRows'):
        # The runtime snapshot has a hard bound; a full page proves nothing
        # about the rows just beyond that bound.
        require(len(view[key]) < 1024, 'wake_evidence_unavailable')
        require(not any(row['target'] in targets for row in view[key]), 'busy')


def references(base, state, route, rows, row, proof, *, completed):
    targets = reference_targets(rows, row, proof, completed=completed)
    _build_pointers(base, state, proof['projectRoot'])
    _other_installs(state, route, completed=completed)
    _wakes(targets)
