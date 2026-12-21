"""Request renewal for selected namespaces that have no project session."""
import fcntl
import os
from pathlib import Path

from memvane.journal.api import verify_selected_route_for_write
from memvane.kernel import memvane_version
from memvane.learning import default_enrollment, selector_maintenance
from memvane.learning import selector_renewal_observation as observation
from memvane.runtime.api import coordination_lock

from . import global_selector as owner
from . import global_selector_apply as apply
from . import global_selector_read as read
from . import project_scope
from .global_selector_hint import SWEEP_NAME, learning_state_base, sweep_state
from .dataset import read_private_json


def _targets(parent, version):
    """Discover registered default namespaces using the approval and selected-route proof."""
    for root in sorted(parent.iterdir())[:read.MAX_LIVE_SELECTION_DIRS]:
        if root.is_symlink() or not root.is_dir():
            continue
        try:
            approval = project_scope._envelope(root)
            binding = approval['binding']
            installs = binding['installations']
            if len(installs) != 1:
                continue
            previous = installs[0]
            before = memvane_version.version_key(previous['version'])
            if before is not None and (before < version or not Path(previous['root']).is_dir()):
                yield str(root), approval['projectRoot']
        except ValueError as exc:
            if str(exc) == 'project_scope_renewal_pending':
                bound = read_private_json(root / default_enrollment.BINDING)
                yield str(root), bound['projectRoot']
        except (FileNotFoundError, NotADirectoryError, KeyError, TypeError):
            continue


def _request(groot, now, root, project):
    """Keep unresolved installs in the bounded metadata sweep."""
    decision = selector_maintenance._selected_route(project)
    if decision is None or not default_enrollment.authorized(project, root):
        return False
    proof = verify_selected_route_for_write(decision)
    if proof['installId'] != decision['installId']:
        return False
    seen = observation.verdict(decision)
    if seen == observation.EXECUTION_CHANGED:
        return True  # The timer checks stamps without offering a wake.
    if seen in observation.PENDING:
        selector_maintenance.request(decision, origin='global')
        return True
    if seen is not None and seen not in observation.REOPENED:
        return False
    if seen is None and not selector_maintenance._unpublished_version(decision):
        from .host_inventory import stale_project_listing
        if not stale_project_listing('codex', project):
            return False
    apply.write_schedule(groot, next_check=now, defer_inventory=True)
    result = selector_maintenance.request(decision, origin='global')
    return result is None or result.get('status') != 'skipped'


def remember_target(root, project):
    """Record a stale namespace found after enumeration. The timer owns its request."""
    groot = root.parent.parent / 'global-selector'
    if not groot.is_dir():
        return  # The unstarted sweep discovers it at the next runtime pass.
    fd = coordination_lock(groot / 'namespace-sweep.lock')
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = sweep_state(groot)
        pair = [str(root), str(project)]
        if state.get('version') == memvane_version.plugin_version() and pair not in state['targets']:
            if len(state['targets']) < read.MAX_LIVE_SELECTION_DIRS:
                apply.put_private(groot / SWEEP_NAME, {**state, 'targets': [*state['targets'], pair]})
    except BlockingIOError:
        pass  # The pending inventory scan rechecks this namespace if the sweep is still writing.
    finally:
        os.close(fd)


def reconcile(now, *, home=None):
    """Maintain the account sweep outside the global selector and schedule locks."""
    if os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1' or os.environ.get('QMD_SANDBOX'):
        return False
    parent = learning_state_base(home) / 'live-selection'
    if not parent.is_dir() or parent.is_symlink():
        return False
    version = memvane_version.plugin_version()
    groot = owner.global_root(home, create=True)
    fd = coordination_lock(groot / 'namespace-sweep.lock')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        state = sweep_state(groot)
        if state.get('version') == version:
            targets = state['targets']
        else:
            targets = list(dict.fromkeys(_targets(parent, memvane_version.version_key(version))))
            # Required before attempting any detached request. A write failure
            # leaves the version sweep uncommitted and the timer retries.
            apply.write_schedule(groot, next_check=now, defer_inventory=True)
        pending = {}
        for root, project in targets:
            try:
                if _request(groot, now, Path(root), project):
                    pending[root] = project
            except (FileNotFoundError, NotADirectoryError, ValueError, KeyError):
                continue  # Confirmed stale or removed authorization.
        current = {'version': version, 'targets': [[root, project] for root, project in pending.items()]}
        if current != state:
            apply.put_private(groot / SWEEP_NAME, current)
        return bool(pending)
    finally:
        os.close(fd)
