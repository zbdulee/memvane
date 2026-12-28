"""Explicit, project-bound selection of a stored Selector checkpoint."""
from __future__ import annotations

from contextlib import ExitStack, closing
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time

from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
from memvane.runtime.api import coordination_lock

from . import candidate_apply as application, candidate_rollback, inference_identity as identity
from .dataset import read_private_json
from .learning_profile import digest
from .local_cycle import _safe_file, ResourceDeferred

INTENT = 'manual-selector-switch.json'
POINTER = 'active-checkpoint.json'
SCHEMA = 'memvane-manual-selector-switch-v1'
CYCLE = re.compile(r'cohort-[a-f0-9]{20}')
SHA = re.compile(r'[a-f0-9]{64}')


def _scope(project, *, for_write=False):
    from memvane.settings import api as settings
    from . import learning_profile, shared_root

    project = Path(project).resolve(strict=True)
    found = settings.find_project_config(str(project))
    if found.get('projectRoot') != str(project):
        raise ValueError('project_scope_changed')
    root = learning_profile.selection_root(found['config'], project)
    if root is None:
        raise ValueError('selector_unavailable')
    policy = shared_root._policy(root) if for_write else read_private_json(root / shared_root.POLICY_NAME)
    return project, root, policy


def _lock(stack, path):
    fd = coordination_lock(path)
    stack.callback(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _pointer_shape(root, policy, pointer):
    if not isinstance(pointer, dict) or pointer.get('schema_version') != 1:
        return False
    cycle = pointer.get('cycle_id')
    if not isinstance(cycle, str) or pointer.get('model_input_view') != policy.get('modelInputView'):
        return False
    if not isinstance(pointer.get('artifact_sha256'), str) or not SHA.fullmatch(pointer['artifact_sha256']):
        return False
    if cycle == 'base':
        path = Path(policy['baseArtifact'])
    elif CYCLE.fullmatch(cycle):
        path = root / 'cycles' / cycle / 'candidate.artifact'
    else:
        return False
    if str(path) != pointer.get('artifact_path') or any(part.is_symlink() for part in path.parents):
        return False
    try:
        _safe_file(path)
    except (OSError, ValueError):
        return False
    return True


def _historical(root, policy, active):
    """Only base and checkpoints that reached an activated journal with intact local paths."""
    pointers = {}
    if _pointer_shape(root, policy, active):
        pointers[active['cycle_id']] = active
    for _path, row in candidate_rollback._journals(root):
        if row.get('namespace_root') != str(root):
            continue
        old = row.get('old_pointer')
        if _pointer_shape(root, policy, old) and old['cycle_id'] == 'base':
            pointers.setdefault('base', old)
        new = row.get('new_pointer')
        if (row.get('phase') == 'activated' and _pointer_shape(root, policy, new)
                and new.get('application') == {'schema': application.SCHEMA, 'id': row['apply_id']}):
            pointers.setdefault(new['cycle_id'], new)
    return pointers


def _current(root):
    active = read_private_json(root / POINTER)
    application.readable(root)
    receipt = read_private_json(root / identity.RECEIPT)
    if (receipt.get('schema') != identity.SCHEMA or receipt.get('namespace') != identity._private_state(root)
            or receipt.get('checkpoint_sha256') != digest(active)
            or read_private_json(root / identity.BINDING) != _binding(receipt)):
        raise ValueError('selector_receipt_changed')
    return active, receipt


def _binding(receipt):
    return {'schema': identity.SCHEMA, 'receipt_sha256': digest(receipt)}


def _revision(active, receipt):
    return digest([active, digest(receipt)])


def _pending(root):
    try:
        return read_private_json(root / INTENT)
    except FileNotFoundError:
        return None


def _reconcile(root, row, project):
    _check_intent_scope(root, project, row)
    old, new = row['oldPointer'], row['newPointer']
    old_receipt, new_receipt = row['oldReceipt'], row['newReceipt']
    current = read_private_json(root / POINTER)
    if current not in (old, new) or application.incumbent_damaged(new):
        raise ValueError('selector_switch_changed')
    receipt = read_private_json(root / identity.RECEIPT)
    binding = read_private_json(root / identity.BINDING)
    if receipt not in (old_receipt, new_receipt) or binding not in (_binding(old_receipt), _binding(new_receipt)):
        raise ValueError('selector_switch_evidence_changed')
    live = root / application.JOURNAL
    if os.path.lexists(live):
        journal = application.read_journal(root)
        if journal['phase'] in ('intent', 'prepared') and journal['old_pointer'] == old:
            live.unlink()
    if receipt != new_receipt:
        application.put(root / identity.RECEIPT, new_receipt)
    if binding != _binding(new_receipt):
        application.put(root / identity.BINDING, _binding(new_receipt))
    if current != new:
        application.put(root / POINTER, new)
    application.readable(root)
    candidate_rollback._history(root, new)
    _clear_intent(root)
    return new['cycle_id']


def resume(root, project):
    """Finish an interrupted confirmed switch while the project worker owns the namespace."""
    if not os.path.lexists(root / INTENT):
        return None
    with ExitStack() as stack:
        _lock(stack, root / 'candidate-apply.lock')
        _lock(stack, root / 'cycles' / 'cycle.lock')
        row = _pending(root)
        return _resume_intent(root, project, row) if row is not None else None


def _resume_intent(root, project, row):
    _check_intent_scope(root, project, row)
    current = read_private_json(root / POINTER)
    if _superseded(root, row):
        # An older worker can finish a different activation or refresh a receipt after
        # we died before committing, without knowing about the intent file. A stable
        # generation must stay selected. A half-written receipt never passes this proof.
        if current == row['newPointer']:
            candidate_rollback._history(root, current)
        _clear_intent(root)
        return current['cycle_id'] if current == row['newPointer'] else None
    if current == row['oldPointer']:
        try:
            _check_published_sources(root, project, row['newPointer'])
            if application.incumbent_damaged(row['newPointer']):
                raise ValueError('selector_model_changed')
        except ValueError:
            _cancel_intent(root, current, row)
            return None
    return _reconcile(root, row, project)


def _check_intent_scope(root, project, row):
    if (row.get('schema') != SCHEMA or row.get('namespace') != str(root)
            or row.get('project') != str(project)):
        raise ValueError('selector_switch_intent_invalid')


def _superseded(root, row):
    try:
        active, receipt = _current(root)
    except (OSError, ValueError, KeyError, TypeError):
        return False

    if active == row['oldPointer'] and receipt == row['oldReceipt']:
        return False
    if active == row['newPointer'] and receipt == row['newReceipt']:
        return False
    return not application.incumbent_damaged(active)


def _cancel_intent(root, old, row):
    """Restore the old receipt if an unfinished selection loses its case evidence."""
    if (row.get('schema') != SCHEMA or row.get('namespace') != str(root)
            or application.incumbent_damaged(old)):
        raise ValueError('selector_switch_changed')
    previous, selected = row['oldReceipt'], row['newReceipt']
    if (read_private_json(root / identity.RECEIPT) not in (previous, selected)
            or read_private_json(root / identity.BINDING) not in (_binding(previous), _binding(selected))):
        raise ValueError('selector_switch_evidence_changed')
    application.put(root / identity.RECEIPT, previous)
    application.put(root / identity.BINDING, _binding(previous))
    _clear_intent(root)


def _clear_intent(root):
    from .training_cursor import _sync

    (root / INTENT).unlink()
    _sync(root)


def _applied_stage(db, root, cycle):
    from .contracts import digest as namespace_digest

    if not isinstance(cycle, str) or not CYCLE.fullmatch(cycle):
        raise ValueError('selector_model_source_scope_changed')
    raw = db.execute(
        'SELECT c.evidence FROM cycles c JOIN learning_jobs j ON j.job_id=c.cycle_id '
        "WHERE c.cycle_id=? AND c.status='applied' AND j.namespace=?",
        (cycle, namespace_digest(str(root)))).fetchone()
    if raw is None:
        raise ValueError('selector_model_not_applied')
    stage = json.loads(raw[0])
    if stage.get('sourceActiveAtStage') is not True:
        raise ValueError('selector_model_evidence_changed')
    return stage


def _published_stage(root, target):
    from memvane.learning.project_inspection import _open
    from .shared_root import DATABASE_NAME

    with closing(_open(root / DATABASE_NAME)) as db:
        stage = _applied_stage(db, root, target['cycle_id'])
    recorded = any(row.get('phase') == 'activated' and row.get('namespace_root') == str(root)
                   and row.get('new_pointer') == target and row.get('stage_sha256') == digest(stage)
                   for _, row in candidate_rollback._journals(root))
    if not recorded:
        raise ValueError('selector_model_evidence_changed')
    return stage


def _lineage(db, root, stage):
    """Follow the checkpoint initializer only through applied cycles of this namespace."""
    from .training_source import INITIAL_HEAD

    seen = set()
    while True:
        yield stage
        initial = stage.get(INITIAL_HEAD)
        if initial is None:
            return
        cycle = initial['cycle_id']
        if cycle in seen:
            raise ValueError('selector_model_source_scope_changed')
        seen.add(cycle)
        stage = _applied_stage(db, root, cycle)
        if stage['artifactSha256'] != initial['artifact_sha256']:
            raise ValueError('selector_model_source_scope_changed')


def _check_model_sources(root, project, stage):
    from memvane.learning.project_inspection import _open
    from . import shared_root

    seen = set()
    with closing(_open(root / shared_root.DATABASE_NAME)) as db:
        for part in _lineage(db, root, stage):
            for case in part['trainCases']:
                gid = _case_identity(project, case)
                if gid not in seen:
                    _check_case(db, root, gid)
                    seen.add(gid)
    if not seen:
        raise ValueError('selector_model_source_unavailable')


def _case_identity(project, case):
    if case['projectRoot'] != str(project):
        raise ValueError('selector_model_source_scope_changed')
    return str(project), case['requestId'], case['inputSha256']


def _check_case(db, root, identity):
    from . import shared_cases

    case = db.execute(
        "SELECT project_root,request_id,sample FROM cases WHERE project_root=? AND request_id=? "
        "AND input_sha256=? AND use_state='active'", identity).fetchone()
    if case is None or not shared_cases._case_active(root, case, create_private_state=False):
        raise ValueError('selector_model_source_unavailable')


def _check_published_sources(root, project, target):
    if target['cycle_id'] != 'base':
        _check_model_sources(root, project, _published_stage(root, target))


def _set_pointer(root, project, active, target, receipt):
    if application.incumbent_damaged(target):
        raise ValueError('selector_model_changed')
    if target['model_input_view'] != receipt.get('view'):
        raise ValueError('selector_model_view_changed')
    live = root / application.JOURNAL
    if os.path.lexists(live):
        journal = application.read_journal(root)
        if journal['phase'] == 'pointer_committed':
            raise ValueError('selector_application_pending')
    row = {'schema': SCHEMA, 'namespace': str(root), 'project': str(project),
           'oldPointer': active, 'newPointer': target,
           'oldReceipt': receipt, 'newReceipt': {**receipt, 'checkpoint_sha256': digest(target), 'createdAt': time.time()}}
    try:
        application.put(root / INTENT, row)
        return _reconcile(root, row, project)
    except (OSError, ValueError):
        if not os.path.lexists(root / INTENT):
            raise
        _schedule_resume(project)
        raise ResourceDeferred('selector_switch_pending') from None


def _schedule_resume(project):
    from memvane.runtime import api as runtime

    try:
        runtime.request('learning', str(project))
    except (OSError, ValueError, ResourceDeferred):
        pass  # The next worker pass or confirmed model change can resume it.


def _scored_candidates(root, policy, grant):
    """Current-cohort evaluated candidates. Their evidence is re-proved on apply."""
    from memvane.learning.project_inspection import _open, _tables
    from .shared_root import DATABASE_NAME
    from .learning_queue import LearningQueue
    from .runtime_authorization import proposal_sha256

    path = root / DATABASE_NAME
    result = {}
    with closing(_open(path)) as db:
        if not {'cycles', 'learning_jobs', 'learning_evaluations'} <= _tables(db):
            return result
        rows = db.execute(
            'SELECT c.cycle_id,c.evidence,e.status,e.reason FROM cycles c '
            'JOIN learning_jobs j ON c.cycle_id=j.job_id '
            'JOIN learning_evaluations e ON e.cycle_id=j.job_id AND e.namespace=j.namespace '
            "WHERE j.namespace=? AND j.approval=? AND c.status='staged_evaluated' ORDER BY c.started_at DESC",
            (LearningQueue(root).scope, proposal_sha256(grant)))
        for cycle, raw, status, reason in rows:
            if status != 'completed' and not (status == 'blocked' and reason in application.MANUAL_SCORE_REFUSALS):
                continue
            stage = json.loads(raw)
            pointer = {'schema_version': 1, 'cycle_id': cycle, 'artifact_path': stage.get('artifactPath'),
                       'artifact_sha256': stage.get('artifactSha256'), 'model_input_view': stage.get('model_input_view')}
            if stage.get('sourceActiveAtStage') is True and _pointer_shape(root, policy, pointer):
                result[cycle] = stage
    return result


def _scored_choices(root, policy, project, *, for_write=False):
    from .runtime_authorization import require_operation

    from memvane.learning.project_inspection import _grant

    grant = require_operation(root, policy, 'quality_evaluate') if for_write else _grant(root)
    if grant is None or grant.get('projectRoot') != str(project):
        return {}
    return _scored_candidates(root, policy, grant)


def _rate(value):
    return value if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1 else None


def _choice(model, score, evaluation):
    if evaluation is not None and _rate(evaluation.get('exact_rate')) is not None:
        return {'id': model, 'exactRate': evaluation['exact_rate'], 'microF1': None,
                'cases': evaluation.get('questions'), 'scoreKind': 'evaluation'}
    exact, f1 = _rate(score.get('exactRate')), _rate(score.get('microF1'))
    return {'id': model, 'exactRate': exact, 'microF1': f1, 'cases': score.get('cases'),
            'scoreKind': 'operating' if exact is not None or f1 is not None else None}


def _model_stage(root, model, historical, scored):
    stage = scored.get(model)
    if stage is None and model != 'base' and model in historical:
        try:
            return _published_stage(root, historical[model])
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            return None
    return stage


def _retained_sources(db, root, project, stage, retained, deadline):
    if stage is None:
        return False
    found = False
    try:
        for part in _lineage(db, root, stage):
            if time.monotonic() >= deadline:
                return False
            for case in part['trainCases']:
                if _case_identity(project, case) not in retained:
                    return False
                found = True
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return False
    return found


def _disabled_historical(root, project, stages):
    """Look only at scoped case row keys; mutation rechecks private source proofs."""
    from memvane.learning.project_inspection import _open
    from .shared_queue import CASE_LIMIT
    from .shared_root import DATABASE_NAME

    if not stages:
        return set()
    deadline = time.monotonic() + .25
    try:
        with closing(_open(root / DATABASE_NAME)) as db:
            retained = set(db.execute(
                "SELECT project_root,request_id,input_sha256 FROM cases WHERE project_root=? "
                "AND use_state='active' LIMIT ?", (str(project), CASE_LIMIT)))
            return {model for model, stage in stages.items()
                    if not _retained_sources(db, root, project, stage, retained, deadline)}
    except (OSError, ValueError, sqlite3.Error):
        return set(stages)


def _catalog_choices(root, project, active, historical, scored, scores):
    models = dict.fromkeys((active, *historical, *scored))
    stages = {model: _model_stage(root, model, historical, scored) for model in models}
    archived = {model: stages[model] for model in historical if model not in ('base', active)}
    disabled = _disabled_historical(root, project, archived)
    choices = []
    for model in models:
        evaluation = ((stages[model] or {}).get('metrics') or {}).get('candidate')
        choice = _choice(model, scores.get(model) or {}, evaluation)
        if model in disabled:
            choice.update(available=False, unavailableReason='selector_model_source_unavailable')
        choices.append(choice)
    return choices


MANUAL_ALLOWED_KINDS = frozenset(('explicit', 'synthetic'))


def _manual_allowed(root, project) -> bool:
    """Manual per-project Selector selection is restricted to explicit/synthetic paths."""
    from memvane.learning import default_enrollment
    return default_enrollment.profile_kind_readonly(root, project) in MANUAL_ALLOWED_KINDS


def models(project):
    """Catalog without writes, resident requests or fresh predictions."""
    from memvane.learning.project_inspection import inspect_project

    try:
        project, root, policy = _scope(project)
        if not _manual_allowed(root, project):
            return {'status': 'global_managed', 'reason': 'global_selector_managed',
                    'activeId': None, 'revision': None, 'choices': []}
        active, receipt = _current(root)
        historical = _historical(root, policy, active)
        scored = _scored_choices(root, policy, project)
        scores = inspect_project(project).get('scores') or {}
        choices = _catalog_choices(root, project, active['cycle_id'], historical, scored, scores)
        return {'status': 'ready', 'activeId': active['cycle_id'], 'revision': _revision(active, receipt), 'choices': choices}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, sqlite3.Error):
        return {'status': 'unavailable', 'activeId': None, 'revision': None, 'choices': []}


def _select(project, root, model, revision, prove):
    with ExitStack() as stack:
        _lock(stack, root / 'shared-worker.lock')
        _project, actual_root, policy = _scope(project, for_write=True)
        if actual_root != root:
            raise ValueError('project_scope_changed')
        if not _manual_allowed(root, project):
            raise ValueError('global_selector_managed')
        prove()
        recovered = resume(root, project)
        active, receipt = _current(root)
        if recovered == model:
            return 'selected', active['cycle_id']
        if revision != _revision(active, receipt):
            return 'conflict', active['cycle_id']
        if active['cycle_id'] == model:
            return 'unchanged', model
        target = _historical(root, policy, active).get(model)
        if target is None:
            return _apply_scored(project, root, policy, model, active['cycle_id'], prove)
        _lock(stack, root / 'candidate-apply.lock')
        _lock(stack, root / 'cycles' / 'cycle.lock')
        current, receipt = _current(root)
        if current != active:
            return 'conflict', current['cycle_id']
        _check_published_sources(root, project, target)
        prove()
        return 'selected', _set_pointer(root, project, active, target, receipt)


def _apply_scored(project, root, policy, model, active_model, prove):
    stage = _scored_choices(root, policy, project, for_write=True).get(model)
    if stage is None:
        return 'unavailable', active_model
    _check_model_sources(root, project, stage)
    prove()
    result = application.apply_candidate(root, policy, model, manual=True)
    if result['status'] in ('applied', 'already_applied'):
        return 'selected', model
    if result['status'] == 'apply_deferred':
        return 'deferred', active_model
    return 'unavailable', active_model


def select(project, model, *, expected_revision, install_id=None):
    from memvane.journal import api as journal
    from memvane.learning import selector_maintenance

    if (not isinstance(model, str) or model != 'base' and not CYCLE.fullmatch(model)
            or not isinstance(expected_revision, str) or not SHA.fullmatch(expected_revision)):
        return {'status': 'unavailable', 'reason': 'selector_model_invalid'}
    try:
        project, root, _policy = _scope(project)
        if not _manual_allowed(root, project):
            return {'status': 'unavailable', 'reason': 'global_selector_managed'}
        decision = selector_maintenance._selected_route(project)
        if decision is None or (install_id is not None and decision['installId'] != install_id):
            raise ValueError('selector_route_changed')
        def prove():
            journal.verify_selected_route_for_write(decision)
        prove()
        require_cached_plugin_for_live_write(root)
        status, active = _select(project, root, model, expected_revision, prove)
    except BlockingIOError:
        return {'status': 'deferred', 'reason': 'selector_model_busy'}
    except ResourceDeferred as exc:
        reason = 'selector_switch_pending' if str(exc) == 'selector_switch_pending' else 'selector_model_busy'
        return {'status': 'deferred', 'reason': reason}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, sqlite3.Error) as exc:
        reason = 'global_selector_managed' if str(exc) == 'global_selector_managed' else 'selector_model_unavailable'
        return {'status': 'unavailable', 'reason': reason}
    if status == 'selected':
        _announce(decision, active)
    return {'status': status, 'activeId': active}


def announce_project(project, active):
    from memvane.learning import selector_maintenance

    try:
        decision = selector_maintenance._selected_route(project)
        if decision is not None:
            _announce(decision, active)
    except (OSError, ValueError, TypeError, KeyError, ResourceDeferred):
        pass


def _announce(decision, active):
    from memvane.diagnostics import api as diagnostics
    from memvane.learning import selector_maintenance

    try:
        diagnostics.emit('learning.promotion', decision=decision, outcome='selected_manually', cycle=active)
        selector_maintenance.request(decision, force=True)
    except (OSError, ValueError, TypeError, KeyError, ResourceDeferred):
        pass  # The next ordinary recall loads the pointer.
