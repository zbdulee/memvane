"""CLI and child entry points of the shared learning queue.

The ``run-owned-*`` children inherit their lease from the parent and settle it
once. The queue, its cases and the training rules live in the ``shared_*`` modules.
Only a detached one-shot worker may call the teacher or the local trainer, and an
uncertain external call is never retried automatically.
"""
from __future__ import annotations

import fcntl
import os
import sys
from pathlib import Path

from memvane.kernel import resource_deferred

from . import shared_dispatch, shared_queue, shared_root, shared_run, shared_train, store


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
    shared_dispatch._check_owned_lease(root, fd)
    try:
        # Same open file description as the spawner's lock: succeeds only for
        # the inherited owner, never for a stray process with a fresh open.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        request = shared_dispatch._full_worker_request(root)
        if request is None:
            return {"status": "idle"}
        try:
            result = shared_run.run(root, project=project, sync_config=cfg,
                                    wait_for_lock=request["afterIndex"])
        except resource_deferred.ResourceDeferred as exc:
            result = {"status": "deferred_resource", "reason": str(exc)[:80]}
        except Exception as exc:
            result = {"status": "failed", "reason": str(exc)[:80]}
        state = shared_dispatch._full_worker_state(root, request["nonce"])
        # A deferral after the teacher phase finished (a cycle result exists)
        # retries training only, so the teacher phase is never entered again.
        return shared_dispatch._settle_owned(root, shared_dispatch.FULL_WORKER_STATE, state, result, project,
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
    shared_dispatch._check_owned_lease(root, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = shared_dispatch._training_worker_state(root)
        if state is None or state["outcome"] is not None:
            return {"status": "idle"}
        if not ready(project):
            result = {"status": "setup_in_progress"}
        else:
            try:
                result = shared_run.run_training_pending(root, project)
            except resource_deferred.ResourceDeferred as exc:
                result = {"status": "deferred_resource", "reason": str(exc)[:80]}
            except Exception as exc:
                result = {"status": "failed", "reason": str(exc)[:80]}
        return shared_dispatch._settle_owned(
            root, shared_dispatch.TRAINING_WORKER_STATE, state, result, project)
    finally:
        os.close(fd)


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
        print(store.canonical(result), flush=True)
        # A strip refusal or an unverified replace is reported in the result, not raised.
        return 1 if result["status"] in ("failed", "rejected", "stripped_unverified") else 0
    owned = {"run-owned-worker": _run_owned_worker, "run-owned-training": _run_owned_training}
    if argv[:1] and argv[0] in owned and len(argv) == 3:
        try:
            result = owned[argv[0]](argv[1], argv[2])
        except Exception as exc:
            result = {"status": "failed", "reason": str(exc)[:80]}
        print(store.canonical(result), flush=True)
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
            result = shared_run.wake_after_index(argv[1])
        elif argv[0] == "launch-project":
            from memvane.settings import api as config
            project = Path(argv[1]).resolve(strict=True)
            cfg = config.find_project_config(str(project))["config"]
            result = shared_run.launch(cfg, project)
        elif argv[0] in ("run-project", "run-project-after-index"):
            from memvane.settings import api as config
            project = Path(argv[1]).resolve(strict=True)
            cfg = config.find_project_config(str(project))["config"]
            root = shared_root._safe_root(cfg, project)
            if root is None:
                result = {"status": "disabled"}
            else:
                result = shared_run.run(root, project=project, sync_config=cfg,
                                        wait_for_lock=argv[0] == "run-project-after-index")
                if (result['status'] in ('deferred_resource','staged_evaluation_deferred','apply_deferred')
                        and shared_root._policy(root).get('_runtime_authorization_v2') is True):
                    from memvane.runtime import api as runtime_work
                    runtime_work.request('learning',str(project))
                    result={**result,'learning_retry':{'status':'durable_wake_pending'}}
        else:
            root = Path(argv[1]).resolve(strict=True)
            result = {"run": shared_run.run, "status": shared_queue.status,
                      "rollback": shared_train.rollback}[argv[0]](root)
    except Exception as exc:
        result = {"status": "failed", "reason": str(exc)[:80]}
    print(store.canonical(result), flush=True)
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
