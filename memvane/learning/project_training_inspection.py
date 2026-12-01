"""Read the current project's committed optimizer progress and recent cycles."""

from datetime import datetime, timezone
import json
import re

from .context_learning import candidate_close, project_scope
from .context_learning.contracts import digest
from .context_learning.dataset import read_private_json

_CYCLE = re.compile(r'cohort-[a-f0-9]{20}\Z')
_SHA = re.compile(r'[a-f0-9]{64}\Z')
_TABLES = {'learning_jobs', 'cycles'}
_HISTORY_LIMIT = 8
_HISTORY_SCAN = 64
_CYCLE_OUTCOMES = {'staged': 'trained', 'staged_evaluated': 'evaluated',
                   'applied': 'applied', 'failed': 'failed'}


def _record(path):
    value = read_private_json(project_scope._path(path, private=True))
    if not isinstance(value, dict) or type(value.get('schema')) is not int or value['schema'] != 1:
        raise ValueError('invalid_training_record')
    return value


def _group_counts(folder):
    plan = _record(folder / 'resume/group-plan.json')
    intent = _record(folder / 'train-intent.json')
    total = plan.get('total_groups')
    identity = plan.get('request_sha256')
    groups = plan.get('groups_sha256')
    if (type(total) is not int or not 1 <= total <= 7500 or not isinstance(identity, str)
            or not _SHA.fullmatch(identity) or not isinstance(groups, str) or not _SHA.fullmatch(groups)
            or intent.get('request_sha256') != identity):
        return None
    try:
        cursor = _record(folder / 'resume/cursor.json')
    except FileNotFoundError:
        return 0, total
    completed = cursor.get('next_group')
    if (cursor.get('request_sha256') != identity or cursor.get('groups_sha256') != groups
            or cursor.get('total_groups', total) != total or type(completed) is not int
            or not 1 <= completed <= total or cursor.get('head_slot') != completed % 2):
        return None
    return completed, total


def progress(db, root, grant, tables):
    """Report file-backed progress for the current approval's running job."""
    if not _TABLES <= tables:
        return None
    row = db.execute(
        "SELECT c.cycle_id FROM cycles c JOIN learning_jobs j ON j.job_id=c.cycle_id "
        "WHERE j.namespace=? AND j.approval=? AND j.status='running' AND j.owner IS NOT NULL "
        "AND c.status IN ('training','deferred','failed') ORDER BY c.started_at DESC LIMIT 1",
        (digest(str(root)), project_scope.proposal_sha256(grant))).fetchone()
    if row is None or not isinstance(row[0], str) or not _CYCLE.fullmatch(row[0]):
        return None
    try:
        counts = _group_counts(root / 'cycles' / row[0])
    except (OSError, ValueError):
        return None
    if counts is None:
        return None
    return {'cycleId': row[0], 'completedGroups': counts[0], 'totalGroups': counts[1]}


def _started_at(stamp):
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec='seconds')
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _history_row(row, approval, lineage):
    cycle, status, started, encoded, job_approval, evaluation = row
    manifest = json.loads(encoded)
    if (not isinstance(cycle, str) or not _CYCLE.fullmatch(cycle) or not isinstance(manifest, dict)
            or manifest.get('id') != cycle or manifest.get('approval') != job_approval
            or job_approval != approval and manifest.get('lineage') != lineage):
        return None
    state = _CYCLE_OUTCOMES[status]
    if state in ('trained', 'evaluated') and evaluation == 'blocked':
        state = 'rejected'
    members = manifest.get('members')
    return {'cycleId': cycle, 'status': state, 'at': _started_at(started),
            'trainCases': len(members) if isinstance(members, list) else None}


def history(db, root, grant, tables):
    """Read up to eight prior attempts of this project, newest by start time."""
    if not _TABLES <= tables:
        return []
    has_evaluations = 'learning_evaluations' in tables
    approval = project_scope.proposal_sha256(grant)
    lineage = candidate_close.lineage(grant)
    rows = db.execute(
        'SELECT c.cycle_id,c.status,c.started_at,j.manifest,j.approval,'
        + ('e.status' if has_evaluations else 'NULL')
        + ' FROM cycles c JOIN learning_jobs j ON j.job_id=c.cycle_id'
        + (' LEFT JOIN learning_evaluations e ON e.cycle_id=c.cycle_id AND e.namespace=j.namespace'
           if has_evaluations else '')
        + " WHERE j.namespace=? AND j.cohort=? AND j.status!='running'"
          " AND c.status IN ('staged','staged_evaluated','applied','failed')"
          ' ORDER BY c.started_at DESC,c.rowid DESC LIMIT ?',
        (digest(str(root)), grant['cohort']['id'], _HISTORY_SCAN))
    result = []
    for row in rows:
        try:
            item = _history_row(row, approval, lineage)
        except (TypeError, ValueError):
            continue
        if item is not None:
            result.append(item)
        if len(result) == _HISTORY_LIMIT:
            break
    return result
