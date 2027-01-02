"""Selected-install renewal settlement and evidence per version and host stamp."""
from contextlib import contextmanager
import os
from pathlib import Path

from memvane.journal.api import ledger_read_json, ledger_write
from memvane.kernel import memvane_version
from memvane.learning import selector_paths

NAME = 'selector-renewal-observation.json'
EXECUTION_CHANGED = 'renewal_execution_changed'
REAPPROVAL = 'renewal_reapproval_required'
PUBLISH_PENDING = 'renewal_publish_pending'
REAPPROVAL_PENDING = 'renewal_reapproval_publish_pending'
PENDING = {PUBLISH_PENDING: 'renewed', REAPPROVAL_PENDING: REAPPROVAL}
RUNTIME_READY = 'runtime_ready'
# A missing path came back, a settled enrollment lost one or got its model at another path,
# or learning was turned off over a stopped renewal. ``start`` records it before the run
# changes anything, so a run that stops or is put off anywhere stays owed.
PATHS_CHANGED = 'paths_changed'
REOPENED = frozenset(('changed', RUNTIME_READY, PATHS_CHANGED))


def stamps(project):
    """Stat the host records, including when a CLI disappears from PATH."""
    from .context_learning import host_inventory

    home = Path.home().resolve()
    project = Path(project)
    result = {}
    for host in ('claude', 'codex'):
        try:
            executable, _ = host_inventory._listing_command((host, 'plugin', 'list', '--json'), home, project)
        except (OSError, ValueError):
            executable = home / ('.' + host)
        result[host] = host_inventory._records_stamp(host, home, project, executable)
    return result


def _path(decision):
    return Path(decision['journalPath']).parent / NAME


def _read(path):
    if not os.path.lexists(path):
        return {}
    rows = ledger_read_json(path)
    if not isinstance(rows, dict):
        raise ValueError('selector_renewal_observation_invalid')
    return rows


def read(decision):
    row = _read(_path(decision)).get(memvane_version.plugin_version())
    if row is not None and (not isinstance(row, dict) or set(row) != {'stamps', 'reason'}):
        raise ValueError('selector_renewal_observation_invalid')
    return row


def verdict(decision):
    """Read the settlement and test the new evidence that can reopen it."""
    row = read(decision)
    if row is None:
        return None
    if row['reason'] == EXECUTION_CHANGED and row['stamps'] != stamps(decision['projectRoot']):
        return 'changed'
    if row['reason'] == 'pending_runtime' and _runtime_ready():
        return RUNTIME_READY
    if row['reason'] in selector_paths.REASONS and (selector_paths.restorable(decision)
                                                    or not selector_paths.still_missing(decision, row['reason'])):
        return PATHS_CHANGED
    if row['reason'] == PENDING[PUBLISH_PENDING] and selector_paths.due(decision):
        return PATHS_CHANGED
    return row['reason']


def _runtime_ready():
    from .context_learning import selector_heal
    try:
        _, model = selector_heal.official_runtime()
    except selector_heal.HealRefused:
        return False
    return model is not None


def record(decision, reason, observed=None):
    """The account prepare lease serializes all maintenance result writers."""
    path = _path(decision)
    rows = _read(path)
    row = {'stamps': stamps(decision['projectRoot']) if observed is None else observed, 'reason': reason}
    version = memvane_version.plugin_version()
    if rows.get(version) != row:
        # Required before settling the request. An exception leaves it owed.
        ledger_write(path, {**rows, version: row}, replace=os.path.lexists(path))


def start(decision, prior, observed, *, published):
    """Record the work a path change owes before the run touches it; the run's ``prior``.

    The new paths stop being a difference once the rebind commits, so a settled
    reason left in place would hide the steps after it (heal, warm). Only an
    outcome of the run replaces this reason. ``published``: the running version
    is not new; a new one is owed by its own version order.
    """
    if prior != PATHS_CHANGED and not (prior is None and published and selector_paths.due(decision)):
        return prior
    record(decision, PATHS_CHANGED, observed)
    return PATHS_CHANGED


@contextmanager
def path_waits(decision, observed):
    """A failure of the steps inside that a missing path explains settles on it (under the prepare lease).

    Steps that passed without reading the lost path end the same way: the
    enrollment would otherwise ask for the next run at once (``selector_paths.due``).
    """
    try:
        yield
        reason = selector_paths.missing(decision) if selector_paths.due(decision) else None
    except Exception as exc:
        reason = selector_paths.classify(decision, exc)
        if reason is None:
            raise
    if reason is not None:
        record(decision, reason, observed)
        raise selector_paths.PathWait(reason, pending=selector_paths.activation_pending())


def finish(decision):
    """After request CAS, finish the observation under the same prepare lease as its writer."""
    row = read(decision)
    if row is None or row['reason'] not in PENDING:
        return
    from .context_learning import selector_heal
    lease = selector_heal._prepare_lease(None)
    try:
        if read(decision) == row:
            record(decision, PENDING[row['reason']], row['stamps'])
    finally:
        os.close(lease)


def mixed_reopen_reason(running, highest, prior):
    if prior == 'changed':
        return 'execution_changed'
    if prior is None and running > highest:
        return 'new_version'
    return None


_PUBLISH = object()
# Done under the owner's opt-out: the stopped renewal got its old pair back and
# nothing else ran, so a carry the request still owed stays pending.
_RESTORED = object()
# Renewal outcomes that end the pass without a retry; the namespace stays as it is.
_SETTLED_RENEWALS = {'carryover_unsupported': 'renewal_carryover_unsupported',
                     'carryover_origin_pending': 'renewal_carryover_origin_pending'}


def _settle_renewal_refusal(decision, code, unsettled, observed):
    from memvane.diagnostics import api as diagnostics
    from memvane.learning import default_renewal

    if code in default_renewal.REAPPROVAL:
        # Keep the fence until the owner can prove a pair on an allowed retry.
        record(decision, REAPPROVAL_PENDING, observed)
        # Diagnostic only. The durable observation owns settlement.
        diagnostics.emit('learning.selector.maintenance', outcome='skipped',
                         reason='renewal_reapproval_required', decision=decision)
        return _PUBLISH
    if code in (EXECUTION_CHANGED, 'renewal_source_changed'):
        record(decision, code, observed)
        diagnostics.emit('learning.selector.maintenance', outcome='skipped', reason=code, decision=decision)
        return True
    if selector_paths.classify(decision, ValueError(code)) is not None:
        raise ValueError(code)  # ``path_waits`` names the path.
    diagnostics.emit('learning.selector.maintenance', outcome='failed',
                     reason=code if code.startswith('renewal_') else 'renewal_refused', decision=decision)
    return unsettled('renewal_refused')


def _settle_stopped(project, state, decision, lease, unsettled, observed):
    from memvane.diagnostics import api as diagnostics
    from memvane.learning import default_renewal

    try:
        default_renewal.restore_stopped(project, state, decision['installId'], lease_fd=lease)
    except ValueError as exc:
        if str(exc) == default_renewal.MIXED_STATE:
            return _settle_renewal_refusal(decision, str(exc), unsettled, observed)
        diagnostics.emit('learning.selector.maintenance', outcome='failed', reason=str(exc)[:80], decision=decision)
        return unsettled('renewal_refused')
    # The version stays unpublished so turning learning back on renews the namespace.
    return _RESTORED


def _settle_namespace(project, decision, lease, enable, result, unsettled, *, observed=None, reopen_mixed=None):
    """The namespace step after ``prepare``: ``_PUBLISH`` to publish the running version, else ``_run``'s result.

    ``_RESTORED`` when the owner's opt-out only let a stopped renewal restore its old pair.
    """
    from memvane.diagnostics import api as diagnostics
    from memvane.learning import default_renewal
    from memvane.learning.context_learning import selector_heal
    from . import selector_maintenance as owner
    state, status = Path(decision['journalPath']).parent, result.get('status')
    if status == 'disabled' and owner._stopped_renewal(decision):
        # Learning is off: the stopped renewal only gets its old pair back; nothing is newly approved.
        return _settle_stopped(project, state, decision, lease, unsettled, observed)
    if status not in ('selected', 'preserved'):
        # pending_runtime needs installation/model choice, not an hourly poll.
        return None if status == 'pending_runtime' else unsettled('prepare_status')
    if status == 'selected':
        return _PUBLISH
    if enable:
        # An interrupted enable settles first; renewal and the selector stay fenced until then.
        owner._teacher_enable(project, decision, lease, recover_only=True)
    try:
        renewed = default_renewal.renew(project, state, decision['installId'], lease_fd=lease,
                                        reopen_mixed=reopen_mixed)
    except (ValueError, selector_heal.HealRefused) as exc:
        return _settle_renewal_refusal(decision, str(exc), unsettled, observed)
    if renewed.get('status') == 'teacher_enable_pending':
        return unsettled('teacher_enable_pending')
    if renewed.get('notes'):
        diagnostics.emit('learning.selector.maintenance', outcome='renewed',
                         decision=decision, notes=renewed['notes'])
    if renewed.get('status') in _SETTLED_RENEWALS:
        # The file's namespace stays as it is; nothing here retries a carry that cannot be proven.
        record(decision, REAPPROVAL_PENDING, observed)
        diagnostics.emit('learning.selector.maintenance', outcome='skipped',
                         reason=_SETTLED_RENEWALS[renewed['status']], decision=decision)
        return _PUBLISH
    step = owner._heal_and_warm(project, decision, lease, enable, unsettled)
    return _PUBLISH if step is None else step
