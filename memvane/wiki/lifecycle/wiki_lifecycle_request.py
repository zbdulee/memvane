"""Run a bounded lifecycle child for a selected project."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess


from memvane.wiki.workspace.types import LIFECYCLE_SECONDS


def run_lifecycle(project: Path) -> dict:
    """One bounded lifecycle child for this project; fail-open."""
    from memvane.wiki.lifecycle import wiki_lifecycle
    from memvane.kernel.bundle_paths import entry_argv
    argv = entry_argv("wiki-lifecycle", "--cwd", str(project), "--json")
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, check=False, timeout=LIFECYCLE_SECONDS,
                              env={**os.environ, "QMD_RUNTIME_DISPATCH": "1"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        wiki_lifecycle.log(f"EXCEPTION: lifecycle child {type(exc).__name__}")
        return {"state": "failed", "reason": "lifecycle_" + type(exc).__name__.lower(),
                "incomplete": True, "progressed": False}
    if proc.returncode:
        wiki_lifecycle.log(f"EXCEPTION: lifecycle child exit {proc.returncode}")
        return {"state": "failed", "reason": "lifecycle_exit_" + str(proc.returncode),
                "incomplete": True, "progressed": False}
    try:
        answer = json.loads(proc.stdout)
    except ValueError:
        wiki_lifecycle.log("EXCEPTION: lifecycle child invalid json")
        return {"state": "failed", "reason": "lifecycle_result_invalid",
                "incomplete": True, "progressed": False}
    if not isinstance(answer, dict):
        return {"state": "failed", "reason": "lifecycle_result_invalid",
                "incomplete": True, "progressed": False}
    if answer.get("route") == "unavailable":
        return {"state": "deferred", "reason": "lifecycle_route_unavailable",
                "incomplete": True, "progressed": False}
    if answer.get("route") != "selected":
        return {"state": "ran", "incomplete": False, "progressed": False, "remainingEstimate": 0}
    return {
        "state": "ran", "dedupEligible": True,
        "dedupScanPending": answer.get("dedupScanPending") is True,
        "unreviewedGenerated": int(answer.get("unreviewedGenerated") or 0),
        "incomplete": answer.get("incomplete") is True,
        "incompleteReason": answer.get("incompleteReason"),
        "progressed": answer.get("progressed") is True,
        "remainingEstimate": int(answer.get("remainingEstimate") or 0),
    }
