"""Explicitly enrolled projects share one durable experimental learning queue.

The normal project learning database and its strict promotion gate are untouched.
This queue accepts immutable capture-time bodies, and only a detached one-shot
worker may call the teacher or local trainer. Uncertain external calls never
retry automatically.
"""
from __future__ import annotations

# The role modules (``shared_*``) read these names through this module, and tests
# patch them here; an import used only by a role module stays for that reason.
import fcntl
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import secrets
from memvane.diagnostics.api import telemetry_emit

from . import shared_root
from .compact_input import derive
from .contracts import digest, validate_label, validate_request
from .dataset import read_private_json
from .local_cycle import ResourceDeferred, LocalTrainer, VerifiedLayaTrainer, _atomic_json, _hash, _safe_file
from .store import canonical
from .safe_source import snapshot_beneath

# Role modules keep their existing entry points here. Only the case, queue,
# train and run modules resolve their shared dependencies through this module.
from .shared_cases import (  # noqa: E402
    _case_active, _family_keys, _rows_for_model_view, _gold_fact_keys, _evaluation_keys,
    _query_family_keys, _candidate_exposure_keys, _training_exposure_keys, _selection_exposure_keys,
    _case_reference, _training_provenance, _valid_training_provenance, _holdout_diagnostic,
    _cycle_holdouts, _screen_observation, _candidate_disjoint_metric, _reconcile_cases,
    trial_eligible)
from .shared_queue import (  # noqa: E402
    CASE_LIMIT, enqueue, _queue_summary, status, sync_reviewed, _case, _score, _predict,
    _publish_evaluated)
from .shared_train import (  # noqa: E402
    _regression_reason, _selection_fence, _cadence, _due_threshold, train_due, rollback,
    observe_trial)
from .shared_run import (  # noqa: E402
    _SelfMeter, run, _run_impl, launch, wake_after_index, run_training_pending)
from .shared_dispatch import (  # noqa: E402
    CODEX_HOME_REDIRECTED, FULL_WORKER_SCHEMA, FULL_WORKER_REQUEST, FULL_WORKER_STATE, FULL_WORKER_LOCK,
    MAX_FULL_WORKER_STARTS, TRAINING_WORKER_SCHEMA, TRAINING_WORKER_STATE, TRAINING_HANDOFF,
    _FULL_WORKER_JOB_KEYS, _check_owned_lease, _settle_owned,
    _full_worker_request, _valid_worker_state, _full_worker_state,
    _training_worker_state, _quarantine, _spawn_owned, _full_step, _training_step,
    learning_worker_step)

def _owned_root(project):
    from memvane.settings import api as config
    project = Path(project).resolve(strict=True)
    cfg = config.find_project_config(str(project))["config"]
    return project, cfg, shared_root._safe_root(cfg, project)


def _run_owned_worker(project, lease_fd):
    """Child body: full worker under the inherited lease, then settle once."""
    project, cfg, root = _owned_root(project)
    if root is None:
        return {"status": "disabled"}
    fd = int(lease_fd)
    _check_owned_lease(root, fd)
    try:
        # Same open file description as the spawner's lock: succeeds only for
        # the inherited owner, never for a stray process with a fresh open.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        request = _full_worker_request(root)
        if request is None:
            return {"status": "idle"}
        try:
            result = run(root, project=project, sync_config=cfg,
                         wait_for_lock=request["afterIndex"])
        except ResourceDeferred as exc:
            result = {"status": "deferred_resource", "reason": str(exc)[:80]}
        except Exception as exc:
            result = {"status": "failed", "reason": str(exc)[:80]}
        state = _full_worker_state(root, request["nonce"])
        # A deferral after the teacher phase finished (a cycle result exists)
        # retries training only, so the teacher phase is never entered again.
        return _settle_owned(root, FULL_WORKER_STATE, state, result, project,
                             handoff=isinstance(result, dict) and "cycle" in result)
    finally:
        os.close(fd)


def _run_owned_training(project, lease_fd):
    """Child body: local training/evaluation retry only, then settle once.

    Never calls ``run``: no teacher, observation, capture or enrollment.
    Pressure yields inside the trainer at its committed group boundary and
    returns ``deferred_resource``; the durable wake then waits for runtime
    admission before a fresh child resumes from the committed cursor.
    """
    from .learning import ready
    project, _, root = _owned_root(project)
    if root is None:
        return {"status": "disabled"}
    fd = int(lease_fd)
    _check_owned_lease(root, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = _training_worker_state(root)
        if state is None or state["outcome"] is not None:
            return {"status": "idle"}
        if not ready(project):
            result = {"status": "setup_in_progress"}
        else:
            try:
                result = run_training_pending(root, project)
            except ResourceDeferred as exc:
                result = {"status": "deferred_resource", "reason": str(exc)[:80]}
            except Exception as exc:
                result = {"status": "failed", "reason": str(exc)[:80]}
        return _settle_owned(root, TRAINING_WORKER_STATE, state, result, project)
    finally:
        os.close(fd)


def _profile_apply(root,policy,profile,result):
    if profile and profile['autoApply'] and result['status'] in ('staged_evaluated','already_staged_evaluated'):
        from .candidate_apply import apply_candidate
        answer=apply_candidate(root,policy,result['cycle_id'])
        if (root/shared_root.DATABASE_NAME).exists():
            from .candidate_close import close_judged
            from .evaluation_queue import EvaluationQueue
            queue=EvaluationQueue(root);job=queue.get('evaluate:'+result['cycle_id'])
            # Both profiles: a judged candidate is closed so no later pass applies it again.
            if close_judged(root,result['cycle_id'],answer,queue) is None and job is not None:
                if answer['status']=='apply_deferred':queue.defer(job['id'],'apply_resource')
                elif answer['status'] in ('applied','already_applied'):queue.finish(job['id'],'completed')
                elif answer['status']=='apply_blocked':
                    from .candidate_close import unapplied
                    unapplied(root,result['cycle_id'],answer,queue,job)
        return answer
    return result


TEACHER_COMMANDS = ("teacher-off", "teacher-on", "restore-teacher-enable", "restore-previous-model",
                    "strip-learning-settings")


def _teacher_command(argv):
    """Setup skill commands: ``teacher-off|teacher-on --project P``, ``restore-teacher-enable|restore-previous-model --project P [--plan]``,
    ``strip-learning-settings --project P [--settings-sha256 SHA]``."""
    if argv[0] == "strip-learning-settings":
        if len(argv) not in (3, 5) or argv[1] != "--project" or (len(argv) == 5 and argv[3] != "--settings-sha256"):
            raise ValueError("teacher_setup_action_invalid")
        from memvane.learning.default_enrollment import strip_settings
        return strip_settings(argv[2], expected_sha256=argv[4] if len(argv) == 5 else None)
    plan = "--plan" in argv[1:]
    rest = [item for item in argv[1:] if item != "--plan"]
    if len(rest) != 2 or rest[0] != "--project" or (plan and not argv[0].startswith("restore-")):
        raise ValueError("teacher_setup_action_invalid")
    if argv[0].startswith("restore-"):
        from .candidate_rollback import restore_command
        return restore_command(argv[0], rest[1], plan_only=plan)
    from .teacher_state import switch_project
    return switch_project(rest[1], argv[0] == "teacher-on")


def main(argv):
    if argv[:1] and argv[0] in TEACHER_COMMANDS:
        try:
            result = _teacher_command(argv)
        except Exception as exc:
            result = {"status": "failed", "reason": str(exc)[:80]}
        print(canonical(result), flush=True)
        # A strip refusal or an unverified replace is reported in the result, not raised.
        return 1 if result["status"] in ("failed", "rejected", "stripped_unverified") else 0
    owned = {"run-owned-worker": _run_owned_worker, "run-owned-training": _run_owned_training}
    if argv[:1] and argv[0] in owned and len(argv) == 3:
        try:
            result = owned[argv[0]](argv[1], argv[2])
        except Exception as exc:
            result = {"status": "failed", "reason": str(exc)[:80]}
        print(canonical(result), flush=True)
        return 1 if result["status"] == "failed" else 0
    if len(argv) != 2 or argv[0] not in ("run", "run-project", "run-project-after-index",
                                          "start-synthetic-training",
                                          "launch-project", "wake-after-index",
                                          "status", "rollback"):
        return 2
    try:
        if argv[0] == "start-synthetic-training":
            from memvane.settings import api as config
            from memvane.learning import project_learning_setup
            from memvane.runtime import api as runtime_work
            project=Path(argv[1]).resolve(strict=True)
            cfg=config.find_project_config(str(project))['config']
            root=shared_root._safe_root(cfg,project)
            if root is None or not project_learning_setup.synthetic_local_only(root,project,shared_root._policy(root)):
                raise ValueError('synthetic_training_setup_required')
            budget=project_learning_setup.start_synthetic_budget(root,project,shared_root._policy(root))
            result=(runtime_work.request('learning',str(project)) or {'status':'deferred_resource'}) if budget['status']=='ready' else budget
        elif argv[0] == "wake-after-index":
            result = wake_after_index(argv[1])
        elif argv[0] == "launch-project":
            from memvane.settings import api as config
            project = Path(argv[1]).resolve(strict=True)
            cfg = config.find_project_config(str(project))["config"]
            result = launch(cfg, project)
        elif argv[0] in ("run-project", "run-project-after-index"):
            from memvane.settings import api as config
            project = Path(argv[1]).resolve(strict=True)
            cfg = config.find_project_config(str(project))["config"]
            root = shared_root._safe_root(cfg, project)
            if root is None:
                result = {"status": "disabled"}
            else:
                result = run(root, project=project, sync_config=cfg,
                             wait_for_lock=argv[0] == "run-project-after-index")
                if (result['status'] in ('deferred_resource','staged_evaluation_deferred','apply_deferred')
                        and shared_root._policy(root).get('_runtime_authorization_v2') is True):
                    from memvane.runtime import api as runtime_work
                    runtime_work.request('learning',str(project))
                    result={**result,'learning_retry':{'status':'durable_wake_pending'}}
        else:
            root = Path(argv[1]).resolve(strict=True)
            result = {"run": run, "status": status, "rollback": rollback}[argv[0]](root)
    except Exception as exc:
        result = {"status": "failed", "reason": str(exc)[:80]}
    print(canonical(result), flush=True)
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
