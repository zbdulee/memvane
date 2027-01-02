"""Request renewal for selected namespaces that have no project session."""
import fcntl
import os
import sqlite3
from pathlib import Path

from memvane.journal.api import verify_selected_route_for_write
from memvane.kernel import memvane_version
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning import default_enrollment, selector_maintenance, selector_paths
from memvane.learning import selector_renewal_observation as observation
from memvane.runtime.api import coordination_lock

from . import global_selector as owner
from . import global_selector_apply as apply
from . import global_selector_read as read
from . import global_selector_wake as wake
from . import project_scope
from .global_selector_hint import SWEEP_NAME, learning_state_base, sweep_state
from .dataset import read_private_json


PENDING = 'pending'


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


def _request(root, project):
    """Keep unresolved installs in the bounded metadata sweep."""
    decision = selector_maintenance._selected_route(project)
    if decision is None or not default_enrollment.bound(decision, project, root):
        return False
    state = renewal_state(decision, root, project)
    if state in (PENDING, observation.REAPPROVAL_PENDING):
        if request_block(decision) is None:
            selector_maintenance.request(decision, origin='global')
        return True
    # The timer checks the host stamps, or whether a missing path is back, without offering a wake.
    return state == observation.EXECUTION_CHANGED or state in selector_paths.REASONS


def request_block(decision):
    """Why this install cannot ask for the renewal, or None. The target stays: another install may settle it."""
    if selector_maintenance._version_behind(decision):return 'version_behind'
    try:
        proof = verify_selected_route_for_write(decision)
    except (OSError, ValueError, KeyError, ResourceDeferred) as exc:
        return str(exc) if isinstance(exc, ValueError) else type(exc).__name__
    return None if proof['installId'] == decision['installId'] else 'install_changed'


def waiting_reason(groot, root):
    """Why a pending renewal is not settling, for the log (read only)."""
    try:
        if sweep_state(groot).get('version') != memvane_version.plugin_version():return 'sweep_incomplete'
        decision = selector_maintenance._selected_route(read_private_json(Path(root) / default_enrollment.BINDING)['projectRoot'])
        return 'install_changed' if decision is None else request_block(decision) or 'renewal_requested'
    except (OSError, ValueError, KeyError, TypeError, ResourceDeferred):
        return 'renewal_unverified'


def renewal_state(decision, root, project):
    """``pending`` while a renewal is unsettled, a settled reason, or None. The pass and the sweep share it."""
    from . import host_inventory, learning_profile
    stopped = os.path.lexists(Path(root) / learning_profile.RENEWAL)
    # After restoration, an explicit opt-out ends the obligation even if the owner has an unpublished version.
    if not stopped and default_enrollment._opted_out(Path(project), learning_profile.effective_settings(project)) == 'disabled':
        return 'project_settings_disabled'
    seen = observation.verdict(decision)
    if seen in observation.REOPENED or seen == observation.PUBLISH_PENDING:return PENDING
    if seen is not None:return seen
    return PENDING if (stopped or selector_maintenance._unpublished_version(decision)
                       or host_inventory.stale_project_listing('codex', project)) else None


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
    except BlockingIOError as exc:  # Unrecorded, nothing would release its hold: the pass retries.
        raise ResourceDeferred('global_inventory_unverified') from exc
    finally:
        os.close(fd)


def _ask_scan(groot, now):
    """Level-triggered: a due scan while no pass has settled on this version and these targets.

    Returns whether that due could not be written: the caller's next tick asks again, and the renewal
    requests never wait for the ledger or the schedule.
    """
    try:
        if wake.scan_outdated(groot):
            apply.write_schedule(groot, next_check=now, defer_inventory=True)
    except (OSError, ValueError, sqlite3.Error, ResourceDeferred):
        return True
    return False


def _unsettled(targets):
    """Request each target's renewal; the targets to keep watching."""
    pending = {}
    for root, project in targets:
        try:
            if _request(Path(root), project):
                pending[root] = project
        except (FileNotFoundError, NotADirectoryError):
            continue  # Confirmed stale.
        except (OSError, sqlite3.Error, ResourceDeferred):
            pending[root] = project  # Unknown is not settled, and never stops the other targets.
        except (ValueError, KeyError):
            continue  # Removed authorization.
    return [[root, project] for root, project in pending.items()]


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
        try:
            state = sweep_state(groot)
        except ValueError:
            state = {}  # Damaged: enumerate again.
        if state.get('version') == version:
            targets = state['targets']
        else:
            targets = list(dict.fromkeys(_targets(parent, memvane_version.version_key(version))))
        unasked = _ask_scan(groot, now)  # Before the requests: they are detached.
        current = {'version': version, 'targets': _unsettled(targets)}
        if current != state:
            apply.put_private(groot / SWEEP_NAME, current)
            unasked = _ask_scan(groot, now)
        return bool(current['targets']) or unasked
    finally:
        os.close(fd)
