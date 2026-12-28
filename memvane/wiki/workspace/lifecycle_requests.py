"""Coalesced durable wiki lifecycle requests (record -> claim -> execute -> ACK)."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from memvane.wiki.workspace import scan_state
from memvane.wiki.workspace.types import REQUEST_VERSION, REQUEST_SUFFIX, SERVED_SUFFIX, STALE_SECONDS, TRIGGERS

_LIFECYCLE_STATE_SUFFIX = "-wiki-lifecycle.json"
_RETIRE_INTENTS_KEY = "retirement.intents.v1"


def _paths(root) -> tuple[Path, Path, Path]:
    from memvane.settings import api as config
    found = config.find_project_config(str(root))
    project = str(Path(found["projectRoot"]).resolve())
    key = scan_state.project_key(project, found.get("configPath"))
    base = scan_state.state_dir()
    return base / (key + REQUEST_SUFFIX), base / (key + SERVED_SUFFIX), base / (key + _LIFECYCLE_STATE_SUFFIX)


def _stamp(state: dict) -> int:
    value = state.get("requestedAt")
    return value if type(value) is int and value > 0 else 0


def _not_before(state: dict) -> int:
    value = state.get("notBeforeNs")
    return value if type(value) is int and value > 0 else 0


def _is_pid_alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    forced = os.environ.get("QMD_FORCE_DEAD_PIDS", "")
    if forced and str(pid) in {item.strip() for item in forced.split(",") if item.strip()}:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


def _active_inflight(served: dict, acked: int, now_ns: int) -> dict | None:
    inflight = served.get("inFlight")
    if not isinstance(inflight, dict):
        return None
    req_stamp = _stamp(inflight)
    started = inflight.get("startedAt")
    if req_stamp <= acked or type(started) is not int or started <= 0:
        return None
    if now_ns - started > STALE_SECONDS * 10**9:
        return None
    return inflight if _is_pid_alive(inflight.get("claimPid")) else None


def record(root, trigger: str, *, delay=0) -> str:
    """Record one request: 'recorded', 'coalesced' or 'stale'.

    'coalesced' means an unclaimed request is already pending and needs no new
    wake. 'stale' means it has been pending past ``STALE_SECONDS``. A new
    request arriving while a prior request is in flight records a higher
    revision so it survives the in-flight ACK.
    """
    if trigger not in TRIGGERS:
        raise ValueError("invalid_lifecycle_trigger")
    request_path, served_path, _ = _paths(root)
    now_ns = time.time_ns()
    req_state = scan_state.read_state(request_path)
    served = scan_state.read_state(served_path)
    current = _stamp(req_state)
    acked = _stamp(served)
    inflight = _active_inflight(served, acked, now_ns)
    # A delayed continuation is recorded before its predecessor's ACK. Sleep
    # can expire the claim, but the ACK will still cover that exact revision.
    if delay and isinstance(served.get("inFlight"), dict):
        inflight = served["inFlight"]
    covered = max(acked, _stamp(inflight) if inflight is not None else 0)
    if current > covered:
        if not delay and _not_before(req_state) > now_ns:
            scan_state.write_state_atomic(request_path, {
                "version": REQUEST_VERSION, "projectRoot": str(Path(root).resolve()),
                "requestedAt": max(now_ns, current + 1), "trigger": trigger})
            return "recorded"
        return "stale" if now_ns - current > STALE_SECONDS * 10**9 else "coalesced"
    payload = {
        "version": REQUEST_VERSION, "projectRoot": str(Path(root).resolve()),
        "requestedAt": max(now_ns, current + 1, covered + 1), "trigger": trigger,
    }
    if delay and type(delay) in (int, float) and delay > 0:
        payload["notBeforeNs"] = now_ns + int(delay * 10**9)
    scan_state.write_state_atomic(request_path, payload)
    return "recorded"


def claim(root) -> dict | None:
    """Claim the pending request in flight without advancing its ACK watermark.

    An active in-flight claim held by a live non-stale worker prevents double
    execution; a dead or stale claim is reclaimed automatically on restart.
    """
    request_path, served_path, _ = _paths(root)
    now_ns = time.time_ns()
    request_state = scan_state.read_state(request_path)
    stamp = _stamp(request_state)
    served = scan_state.read_state(served_path)
    acked = _stamp(served)
    if stamp <= acked or _not_before(request_state) > now_ns:
        return None
    inflight = _active_inflight(served, acked, now_ns)
    if inflight is not None and _stamp(inflight) >= stamp:
        return None
    trigger = request_state.get("trigger") if request_state.get("trigger") in TRIGGERS else None
    token = uuid.uuid4().hex
    next_served = {
        "version": REQUEST_VERSION, "projectRoot": str(Path(root).resolve()),
        "requestedAt": acked, "trigger": trigger, "startedAt": now_ns,
        "inFlight": {
            "requestedAt": stamp, "trigger": trigger, "startedAt": now_ns,
            "claimPid": os.getpid(), "claimToken": token,
        },
    }
    if type(served.get("completedAt")) is int and served["completedAt"] > 0:
        next_served["completedAt"] = served["completedAt"]
    scan_state.write_state_atomic(served_path, next_served)
    return {"requestedAt": stamp, "trigger": trigger, "claimToken": token}


def ack(root, claimed: dict) -> bool:
    """Advance the served watermark to ``claimed`` after lifecycle execution completes."""
    if not isinstance(claimed, dict):
        return False
    _, served_path, _ = _paths(root)
    stamp = _stamp(claimed)
    if stamp <= 0:
        return False
    served = scan_state.read_state(served_path)
    acked = max(_stamp(served), stamp)
    inflight = served.get("inFlight") if isinstance(served.get("inFlight"), dict) else None
    token = claimed.get("claimToken")
    if inflight is not None and (
            (token and inflight.get("claimToken") == token) or _stamp(inflight) <= acked):
        inflight = None
    next_served = {
        "version": REQUEST_VERSION, "projectRoot": str(Path(root).resolve()),
        "requestedAt": acked,
        "trigger": claimed.get("trigger") if claimed.get("trigger") in TRIGGERS else served.get("trigger"),
        "startedAt": served.get("startedAt") or time.time_ns(),
        "completedAt": time.time_ns(),
    }
    if inflight is not None:
        next_served["inFlight"] = inflight
    scan_state.write_state_atomic(served_path, next_served)
    return True


def release(root, claimed: dict) -> bool:
    """Release an un-ACKed in-flight claim so a retry or restart immediately reclaims it."""
    if not isinstance(claimed, dict):
        return False
    _, served_path, _ = _paths(root)
    served = scan_state.read_state(served_path)
    inflight = served.get("inFlight") if isinstance(served.get("inFlight"), dict) else None
    token = claimed.get("claimToken")
    if inflight is None or (token and inflight.get("claimToken") != token):
        return False
    next_served = {key: value for key, value in served.items() if key != "inFlight"}
    scan_state.write_state_atomic(served_path, next_served)
    return True


def _has_pending_retire_intents(root) -> bool:
    from memvane.wiki.pipeline import api as pipeline
    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            raw = store.meta_get(_RETIRE_INTENTS_KEY)
        if not raw:
            return False
        parsed = json.loads(raw)
        return isinstance(parsed, dict) and bool(parsed)
    except (FileNotFoundError, OSError, ValueError, sqlite3.Error):
        return False


def pending_state(root) -> str:
    """Read-only lifecycle work state: ``'none'``, ``'in_flight'``, ``'pending'``, or ``'progress'``."""
    try:
        request_path, served_path, state_path = _paths(root)
    except (OSError, ValueError):
        return "none"
    now_ns = time.time_ns()
    request_state = scan_state.read_state(request_path)
    served = scan_state.read_state(served_path)
    stamp = _stamp(request_state)
    acked = _stamp(served)
    if stamp > acked and _not_before(request_state) <= now_ns:
        inflight = _active_inflight(served, acked, now_ns)
        if inflight is not None and _stamp(inflight) >= stamp:
            return "in_flight"
        return "pending"
    progress = scan_state.read_state(state_path)
    if progress.get("incomplete") is True or _has_pending_retire_intents(root):
        return "progress"
    return "none"


def pending(root) -> bool:
    """True when an un-ACKed due request, incomplete census/retire/backfill, or retire intent awaits."""
    return pending_state(root) != "none"


def request(decision: dict, trigger: str, *, delay=0) -> str | None:
    """Hook side for a selected candidate route with a wiki collection.

    Writes the request before offering the wake, so a pass that picks the
    wake up always sees it. The offer never starts the owner: the caller's
    own sync wake follows and starts it. Returns the record outcome, or None
    when the route has no lifecycle.
    """
    if decision.get("state") != "candidate":
        return None
    collections = decision.get("collections")
    if not isinstance(collections, list) or not any(
            isinstance(item, dict) and item.get("role") == "wiki" for item in collections):
        return None
    root = decision["projectRoot"]
    outcome = record(root, trigger, delay=delay) if delay else record(root, trigger)
    if outcome != "coalesced" or delay:
        from memvane.runtime.api import request
        request("laya-compile", root, start=False, **({'delay': delay} if delay else {}))
    return outcome
