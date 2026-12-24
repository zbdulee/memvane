"""Replace foreign pointers, and withdraw or abandon a 1.0 install selection."""
from __future__ import annotations

from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from memvane.install.application import onboarding_workflow as _workflow
from memvane.journal.types import V1_BUILD_FILE
from memvane.kernel.atomic_rename import rename_noreplace

_checked_project = _workflow._checked_project
_fail = _workflow._fail
_install_lock = _workflow._install_lock
_private_parent = _workflow._private_parent
_unique = _workflow._unique
_read_private = _workflow._read_private
project_dir = _workflow.project_dir

_POINTER_NAMES = ('route.json', 'selection.json')


def foreign_pointers(project):
    """``{name: sha256}`` of project pointers to an unavailable install, else None.

    Every pointer must identify the same 1.x install. A local install
    additionally needs a cleanup receipt tied to the recorded root, this
    folder's inode and the exact route bytes; the folder may have moved since.
    This includes resuming after removing just the route.
    """
    from memvane.journal.api import select_route
    from memvane.kernel import memvane_paths
    from memvane.kernel.memvane_version import same_major
    from memvane.route.api import read_regular
    from memvane.route.types import MAX_RECORD_BYTES, SCHEMA_V4, SELECTION_SCHEMA_V1
    auto = project_dir.folder(project)
    decision = select_route(str(project), action='update')
    foreign = (decision.get('state'), decision.get('reason')) == ('legacy', 'foreign_install')
    if not foreign and decision.get('reason') != 'selection_route_missing':
        return None
    found, records = {}, {}
    for name, schema in zip(_POINTER_NAMES, (SCHEMA_V4, SELECTION_SCHEMA_V1)):
        path = auto / name
        if not os.path.lexists(path):
            continue
        try:
            raw = read_regular(path, MAX_RECORD_BYTES)
            record = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        except (OSError, ValueError, UnicodeError, _workflow.InstallBlocked):
            return None
        if (not isinstance(record, dict) or record.get('schema') != schema
                or type(record.get('installId')) is not str
                or not re.fullmatch(r'[0-9a-f]{32}', record['installId'])):
            return None
        if name == 'route.json':
            state_root = record.get('stateRoot')
            try:
                if not same_major(record.get('stateFormat')):
                    return None
            except ValueError:
                return None
            if not isinstance(state_root, str):
                return None
            if (os.path.isabs(state_root) and os.path.lexists(state_root)
                    and state_root != str(memvane_paths.install_root(record['installId']))):
                return None
        records[name] = record
        found[name] = hashlib.sha256(raw).hexdigest()
    installs = {record['installId'] for record in records.values()}
    if len(installs) != 1:
        return None
    install_id, = installs
    if not os.path.lexists(memvane_paths.install_root(install_id)):
        return found if foreign else None
    recorded_root = next(iter(records.values())).get('projectRoot')
    if any(record.get('projectRoot') != recorded_root for record in records.values()):
        return None
    route_sha = found.get('route.json')
    marker = records.get('selection.json')
    if marker is not None:
        if (set(marker) != {'schema', 'projectRoot', 'installId', 'routeSha256'}
                or (route_sha is not None and marker['routeSha256'] != route_sha)):
            return None
        route_sha = marker['routeSha256']
    from memvane.install.project_cleanup import retired_project_route
    return found if retired_project_route(project, install_id, route_sha, recorded_root) else None


def _retire_foreign_pointer(path):
    os.unlink(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _reviewed_pointer(fd, name, expected):
    from memvane.route.api import read_regular
    from memvane.route.types import MAX_RECORD_BYTES

    raw = read_regular(name, MAX_RECORD_BYTES, dir_fd=fd)
    if hashlib.sha256(raw).hexdigest() != expected:
        _fail('reviewed_origin_plan_changed')


def _remove_reviewed_pointer(fd, name, expected, check_project):
    holding = f'.{name}.retiring-{uuid4().hex}'
    before = os.stat(name, dir_fd=fd, follow_symlinks=False)
    rename_noreplace(fd, name, holding)
    try:
        # Verify the name actually moved, including a replacement that raced
        # the rename. A different file must never reach unlink.
        if not os.path.samestat(before, os.stat(holding, dir_fd=fd, follow_symlinks=False)):
            _fail('reviewed_origin_plan_changed')
        _reviewed_pointer(fd, holding, expected)
        check_project()
        os.unlink(holding, dir_fd=fd)
    except (OSError, ValueError, _workflow.InstallBlocked):
        # If another writer already recreated the canonical name, keep both.
        with suppress(FileExistsError):
            rename_noreplace(fd, holding, name)
        os.fsync(fd)
        raise
    os.fsync(fd)


def retire_foreign_pointers(plan):
    """Remove the reviewed foreign pointers: the route first, the marker last.

    Prepare calls it after the build registration succeeded.
    """
    foreign = plan.get('replacesForeignPointers')
    if not foreign:
        return
    from memvane.wiki.workspace import api as workspace_files
    project = Path(plan['projectRoot'])
    auto = project_dir.folder(project)
    try:
        with workspace_files.mutation_lock(project):
            root = os.lstat(project)
            fd = os.open(auto, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                def check_project():
                    if (not os.path.samestat(root, os.lstat(project))
                            or not os.path.samestat(os.fstat(fd), os.lstat(auto))):
                        _fail('reviewed_origin_plan_changed')

                if foreign_pointers(project) != foreign:
                    _fail('reviewed_origin_plan_changed')
                check_project()
                for name, expected in foreign.items():
                    _reviewed_pointer(fd, name, expected)
                for name in _POINTER_NAMES:
                    if name in foreign:
                        check_project()
                        _remove_reviewed_pointer(fd, name, foreign[name], check_project)
            finally:
                os.close(fd)
    except (OSError, ValueError):
        _fail('reviewed_origin_plan_changed')



def restore_origin_selection(*, project_root, state_root):
    """Withdraw the v1 selection, or abandon an install that was never selected.

    Before activation this abandons the install: the build pointer and build
    record go, so a new prepare can start. After activation it withdraws the
    project pointers even after a selected write. The state root,
    store, journal and ledger stay in place. Project pointers of a lower or
    unknown major are released without reading ``state_root``.
    """
    project = _checked_project(project_root)
    released = _release_other_major(project)
    if released is not None:
        return released
    state = _private_parent(state_root)
    with _install_lock(state):
        return _restore_v1_locked(project, state)


def _release_other_major(project):
    """Remove project pointers of a lower or unknown major; None when there are none.

    The hook classifies such a pointer ``blocked``/``route_major_mismatch``
    with ``majorMismatch`` ``other`` and names no state root this major can
    read, so the release removes only the project pointers (the one that
    carries the mismatch last, so a rerun after a stop still finds it) and
    the next plan starts a new onboarding. A pointer of a newer major is never
    removed: that install is alive under a newer plugin.
    """
    from memvane.journal.api import select_route
    from memvane.kernel.memvane_version import same_major
    from memvane.route.types import SCHEMA_V4
    from memvane.wiki.workspace import api as workspace_files
    with workspace_files.mutation_lock(project):
        if select_route(str(project), action='update').get('majorMismatch') != 'other':
            return None
        route_path = project_dir.runtime_file(project, 'route.json')
        try:
            route = json.loads(_read_private(route_path, 8192).decode('utf-8'))
            readable = (isinstance(route, dict) and route.get('schema') == SCHEMA_V4
                        and type(route.get('stateFormat')) is int and same_major(route['stateFormat']))
        except (OSError, ValueError, UnicodeError, _workflow.InstallBlocked):
            readable = False
        order = ('route.json', 'selection.json') if readable else ('selection.json', 'route.json')
        removed = 0
        for name in order:
            target = project_dir.runtime_file(project, name)
            if os.path.lexists(target):
                _retire_foreign_pointer(target)
                removed += 1
    return {'status': 'released', 'changesApplied': removed}


def _restored_without_build(journal, project, state):
    """A rerun after the build record went: the journal already says restored."""
    row = journal.inspect_journal(state / 'journal.sqlite')
    if row['projectRoot'] != str(project):
        _fail('initial_build_project_mismatch')
    if row['state'] != 'restored':
        _fail('initial_build_missing')
    return {'status': 'restored', 'changesApplied': 0}


def _restore_v1_locked(project, state):
    from memvane.install import initial_build
    from memvane.journal import api as journal
    from memvane.journal.api import restore_selection
    from memvane.route.types import SELECTION_SCHEMA_V1
    from memvane.install.ledger_common import _read_json, _write, _fsync_dir
    from memvane.journal.api import reader_lifetime
    from memvane.runtime.api import sync_owner
    from memvane.wiki.workspace import api as workspace_files
    with initial_build.owner(state) as owned:
        if not owned:
            _fail('initial_build_busy')
        record = initial_build.read_v1(state)
        if record is None:
            return _restored_without_build(journal, project, state)
        if record['identity']['projectRoot'] != str(project):
            _fail('initial_build_project_mismatch')
        identity = record['identity']
        ledger_path = state / 'ledger.json'
        # Finalize writes the ledger; an install abandoned before it has none.
        ledger = _read_json(ledger_path) if os.path.lexists(ledger_path) else None
        if ledger is not None and (
                not isinstance(ledger, dict) or set(ledger) != {'schema', 'epoch', 'phase', 'identity'}
                or ledger['schema'] != 'memvane-install-ledger-v1' or ledger['identity'] != identity
                or type(ledger['epoch']) is not int or ledger['epoch'] < 1
                or ledger['phase'] not in ('prepared', 'selected', 'restoring', 'restored')):
            _fail('initial_build_ledger_changed')
        phase = None if ledger is None else ledger['phase']
        path = state / 'journal.sqlite'
        route_raw = _read_private(state / 'route.json', 8192)
        if hashlib.sha256(route_raw).hexdigest() != identity['routeSha256']:
            _fail('initial_build_route_changed')
        with sync_owner(Path(identity['storePath']), wait=False) as owner:
            if owner is None:
                _fail('owner_busy')
            with workspace_files.mutation_lock(project), reader_lifetime(identity['installId'], exclusive=True):
                row = journal.inspect_journal(path)
                if (row['routeSha256'] != identity['routeSha256']
                        or row['attestationSha256'] != identity['attestationSha256']
                        or any(row[k] != identity[k] for k in
                               ('projectRoot', 'installId', 'scopeId', 'storePath', 'storeIncarnation'))):
                    _fail('initial_build_journal_changed')
                if ((phase is None and row['state'] == 'selected')
                        or (phase == 'prepared' and row['state'] == 'restored')
                        or (phase == 'selected' and row['state'] != 'selected')
                        or (phase == 'restored' and row['state'] != 'restored')):
                    _fail('restore_state_invalid')
                released = (row['newWriteSeen'] and row['state'] != 'restored'
                            and phase not in ('restoring', 'restored'))
                if phase in ('prepared', 'selected'):
                    ledger = {**ledger, 'phase': 'restoring', 'epoch': ledger['epoch'] + 1}
                    _write(ledger_path, ledger, replace=True)
                if row['state'] in ('prepared', 'selected'):
                    restore_selection(path, row, fail=_fail)
                marker = {'schema': SELECTION_SCHEMA_V1, 'projectRoot': str(project),
                          'installId': identity['installId'], 'routeSha256': identity['routeSha256']}
                marker_raw = json.dumps(marker, sort_keys=True, ensure_ascii=False,
                                        separators=(',', ':')).encode('utf-8')
                for name, expected in (('route.json', route_raw), ('selection.json', marker_raw)):
                    target = project_dir.runtime_file(project, name)
                    if not target.exists() and not target.is_symlink():
                        continue
                    before = target.lstat()
                    if _read_private(target, 8192) != expected or not os.path.samestat(before, target.lstat()):
                        _fail('restore_project_pointer_changed')
                    target.unlink()
                    _fsync_dir(target.parent)
                initial_build.retire_project_pointer(identity)
                if ledger is not None and ledger['phase'] != 'restored':
                    ledger = {**ledger, 'phase': 'restored', 'epoch': ledger['epoch'] + 1}
                    _write(ledger_path, ledger, replace=True)
                # Last: a rerun without the record reads the restored journal.
                os.unlink(state / V1_BUILD_FILE)
                _fsync_dir(state)
    return {'status': 'released' if released else 'restored', 'changesApplied': 1}
