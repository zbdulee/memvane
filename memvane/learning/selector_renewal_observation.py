"""Selected-install evidence for one renewal result per version and host stamp."""
import os
from pathlib import Path

from memvane.journal.api import ledger_read_json, ledger_write
from memvane.kernel import memvane_version

NAME = 'selector-renewal-observation.json'
EXECUTION_CHANGED = 'renewal_execution_changed'
REAPPROVAL = 'renewal_reapproval_required'
PUBLISH_PENDING = 'renewal_publish_pending'
REAPPROVAL_PENDING = 'renewal_reapproval_publish_pending'
PENDING = {PUBLISH_PENDING: 'renewed', REAPPROVAL_PENDING: REAPPROVAL}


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
    """Return the settled reason, 'changed' when this execution may be retried, or None."""
    row = read(decision)
    if row is None:
        return None
    if row['reason'] == EXECUTION_CHANGED and row['stamps'] != stamps(decision['projectRoot']):
        return 'changed'
    return row['reason']


def record(decision, reason, observed=None):
    """The account prepare lease serializes all maintenance result writers."""
    path = _path(decision)
    rows = _read(path)
    row = {'stamps': stamps(decision['projectRoot']) if observed is None else observed, 'reason': reason}
    version = memvane_version.plugin_version()
    if rows.get(version) != row:
        # Required before settling the request. An exception leaves it owed.
        ledger_write(path, {**rows, version: row}, replace=os.path.lexists(path))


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
