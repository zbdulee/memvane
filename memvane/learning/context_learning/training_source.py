"""Project-local initializer pinned by the same intent as the training request."""
import json
import math
from pathlib import Path
import re

from .contracts import digest

from .dataset import read_private_json
from .local_cycle import _safe_file
from .store import canonical

TRAIN_INTENT = 'train-intent.json'
_CONTINUATION = 'memvane-selector-continuation-v1'
INITIAL_HEAD = 'initial_head'
_CYCLE_ID = re.compile(r'cohort-[a-f0-9]{20}')
_SHA256 = re.compile(r'[a-f0-9]{64}')


def continued_family(base_family):
    return digest(canonical([_CONTINUATION, base_family]))


def stage_authorization(approval, stage):
    """An older apply validator cannot authorize a stage it cannot validate."""
    return digest(canonical([_CONTINUATION, approval, stage[INITIAL_HEAD]])) if INITIAL_HEAD in stage else approval


def _active_pointer(root):
    try:
        return read_private_json(Path(root) / 'active-checkpoint.json')
    except FileNotFoundError:
        return None


def planning_family(queue, base_family, approval, cohort):
    """Resume existing jobs with their original train interface."""
    from .learning_queue import FINAL_BLOCKS
    continued = continued_family(base_family)
    with queue.connect() as db:
        queue.schema(db)
        pending = db.execute(
            'SELECT family FROM learning_jobs WHERE namespace=? AND approval=? AND cohort=? '
            "AND family IN (?,?) AND (status IN ('queued','running','deferred') OR "
            "(status='blocked' AND COALESCE(reason,'') NOT IN (%s))) ORDER BY rowid LIMIT 1"
            % ','.join('?' * len(FINAL_BLOCKS)),
            (queue.scope, approval, cohort, base_family, continued, *FINAL_BLOCKS)).fetchone()
    if pending is not None:
        return pending[0]
    pointer = _active_pointer(queue.root)
    return continued if pointer is not None and pointer['cycle_id'] != 'base' else base_family


def head_path(source, output):
    """A continuation can only load another cycle's private head in this namespace."""
    if not isinstance(source, dict) or set(source) != {'cycle_id', 'artifact_sha256', 'training_cutoff'}:
        raise ValueError('learning_initial_head_invalid')
    cycle_id, sha = source['cycle_id'], source['artifact_sha256']
    output = Path(output)
    if (not isinstance(cycle_id, str) or not _CYCLE_ID.fullmatch(cycle_id)
            or not isinstance(sha, str) or not _SHA256.fullmatch(sha)
            or not _timestamp(source['training_cutoff'])
            or not output.is_absolute() or output.parent.parent.name != 'cycles'
            or output.parent.name == cycle_id):
        raise ValueError('learning_initial_head_invalid')
    path = output.parent.parent / cycle_id / 'candidate.artifact'
    if any(parent.is_symlink() for parent in path.parents):
        raise ValueError('learning_initial_head_invalid')
    return _safe_file(path)


def for_attempt(db, folder, project, base_artifact, input_view, *, continuation):
    """Reuse the old request shape for pre-continuation intents, including base runs."""
    folder = Path(folder)
    try:
        intent = read_private_json(folder / TRAIN_INTENT)
    except FileNotFoundError:
        intent = None
    if intent is not None:
        if not isinstance(intent, dict):
            raise ValueError('learning_train_intent_changed')
        return {INITIAL_HEAD: intent[INITIAL_HEAD]} if INITIAL_HEAD in intent else {}
    return _current_head(db, folder, project, base_artifact, input_view) if continuation else {}


def _current_head(db, folder, project, base_artifact, input_view):
    from .candidate_apply import ARCHIVE, INCUMBENT_DAMAGED, JOURNAL, incumbent_damaged, readable

    root = folder.parent.parent
    pointer_path = root / 'active-checkpoint.json'
    try:
        pointer = read_private_json(pointer_path)
    except FileNotFoundError:
        if any(path.exists() or path.is_symlink() for path in (root / JOURNAL, root / ARCHIVE)):
            raise ValueError('apply_activation_pending') from None
        return {}
    if not isinstance(pointer, dict):
        raise ValueError('learning_initial_head_invalid')
    cycle_id = pointer.get('cycle_id')
    if cycle_id == 'base':
        if pointer.get('artifact_path') != str(base_artifact) or incumbent_damaged(pointer):
            raise ValueError(INCUMBENT_DAMAGED)
        return {}

    sha = pointer.get('artifact_sha256')
    cutoff = _applied_cutoff(db, root, str(project), cycle_id, sha)
    source = {'cycle_id': cycle_id, 'artifact_sha256': sha, 'training_cutoff': cutoff}
    path = head_path(source, folder / 'candidate.artifact')
    if pointer.get('artifact_path') != str(path) or pointer.get('model_input_view') != input_view:
        raise ValueError('learning_initial_head_invalid')
    readable(root)
    if incumbent_damaged(pointer) or read_private_json(pointer_path) != pointer:
        raise ValueError(INCUMBENT_DAMAGED)
    return {INITIAL_HEAD: source}


def _timestamp(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _legacy_cutoff(db, project, stage, manifest):
    """Old stages carry member identities but never an inherited head."""
    samples = {(rid, sha): at for rid, sha, at in db.execute(
        'SELECT request_id, input_sha256, captured_at FROM cases WHERE project_root=?', (project,))}
    members = {(entry['request_id'], entry['input_sha256']) for entry in manifest['members']}
    trained = {(entry['requestId'], entry['inputSha256']) for entry in stage['trainCases']
               if entry['projectRoot'] == project}
    if not members or members != trained or len(trained) != len(stage['trainCases']):
        raise ValueError('learning_initial_head_history_unproved')
    times = [samples.get(member) for member in members]
    if not all(_timestamp(at) for at in times):
        raise ValueError('learning_initial_head_history_unproved')
    return max(times)


def _applied_cutoff(db, root, project, cycle_id, sha):
    """Read a continued head's cumulative cutoff or reconstruct its base-trained predecessor."""
    row = db.execute(
        'SELECT c.evidence, j.manifest FROM cycles c JOIN learning_jobs j ON j.job_id = c.cycle_id '
        "WHERE c.cycle_id=? AND j.namespace=? AND c.status='applied'",
        (cycle_id, digest(str(root.resolve())))).fetchone()
    if row is None:
        raise ValueError('learning_initial_head_history_unproved')
    try:
        stage, manifest = map(json.loads, row)
        if stage['artifactSha256'] != sha or manifest['id'] != cycle_id:
            raise ValueError('learning_initial_head_history_unproved')
        if 'trainingCutoff' not in stage and INITIAL_HEAD not in stage:
            return _legacy_cutoff(db, project, stage, manifest)
        cutoff = stage['trainingCutoff']
        inherited = stage.get(INITIAL_HEAD, {}).get('training_cutoff', 0)
        if not _timestamp(cutoff) or type(inherited) not in (int, float) or not 0 <= inherited <= cutoff:
            raise ValueError('learning_initial_head_history_unproved')
        return cutoff
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError('learning_initial_head_history_unproved') from None


def training_cutoff(train, initializer):
    inherited = initializer.get(INITIAL_HEAD, {}).get('training_cutoff', 0)
    return max([inherited, *(row[11] for row in train)])


def comparison_holdout(db, root, project, stage, validation, *, reference=None):
    """Keep the new job's holdout later than both compared heads' prior training."""
    initializer = stage.get(INITIAL_HEAD)
    cutoff = _initializer_cutoff(initializer)
    reference = _active_pointer(root) if reference is None else reference
    if reference is not None and reference['cycle_id'] != 'base':
        cycle, sha = reference['cycle_id'], reference['artifact_sha256']
        if (cycle, sha) != ((initializer or {}).get('cycle_id'), (initializer or {}).get('artifact_sha256')):
            cutoff = max(cutoff, _applied_cutoff(db, Path(root), str(project), cycle, sha))
    elif reference is None and initializer is not None:
        raise ValueError('learning_initial_head_history_unproved')
    return [row for row in validation if _timestamp(row[11]) and row[11] > cutoff] if cutoff else validation


def _initializer_cutoff(initializer):
    if initializer is None:
        return 0
    cutoff = initializer.get('training_cutoff') if isinstance(initializer, dict) else None
    if not _timestamp(cutoff):
        raise ValueError('learning_initial_head_history_unproved')
    return cutoff


def load_initial_model(model_dir, request, base_sha, input_view):
    from . import adapter

    if INITIAL_HEAD not in request:
        return adapter._load(model_dir, input_view=input_view)
    source = request[INITIAL_HEAD]
    path = head_path(source, request['artifact_path'])
    if adapter._digest(path) != source['artifact_sha256']:
        raise ValueError('learning_initial_head_changed')
    head = adapter._head_path(path, base_sha, input_view)
    if head is None:
        raise ValueError('learning_initial_head_invalid')
    model = adapter._load(model_dir, head_artifact=head, input_view=input_view)
    if adapter._digest(path) != source['artifact_sha256']:
        raise ValueError('learning_initial_head_changed')
    return model


def training_request(db, artifact, project, base_artifact, view, train, train_sha, control, *, continuation):
    from .shared_cases import _case

    initializer = for_attempt(db, artifact.parent, project, base_artifact, view, continuation=continuation)
    cases = [_case(row[:6]) for row in train]
    request = {'schema_version': 1, 'train': [{k: v for k, v in case.items() if k != 'project_key'} for case in cases],
               'artifact_path': str(artifact), 'manifest_sha256': train_sha,
               'model_input_view': view, 'learning_control': control, **initializer}
    return request, initializer
