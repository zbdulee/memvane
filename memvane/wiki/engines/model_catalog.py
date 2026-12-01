"""Read model pickers from the installed CLIs without sending an inference prompt."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import BoundedSemaphore

from memvane.kernel.process import stop_owned
from memvane.wiki.engines.extractors.lib import resolve_bin
from memvane.wiki.engines.types import valid_model

MAX_OUTPUT = 2 * 1024 * 1024
MAX_MODELS = 400
CATALOG_SLOTS = BoundedSemaphore(2)
CLAUDE_INIT = {
    "type": "control_request", "request_id": "memvane-models",
    "request": {"subtype": "initialize"},
}
# Hermes' TUI and dashboard use the same inventory. Query through the installed
# Hermes interpreter so it uses its native authentication and dependency set.
HERMES_PROBE = """
import importlib.util, json, sys
sys.path.insert(0, sys.argv[1])
if importlib.util.find_spec("hermes_bootstrap"):
    import hermes_bootstrap
from hermes_cli.config import load_env
from hermes_cli.inventory import build_models_payload, load_picker_context

load_env()
data = build_models_payload(
    load_picker_context(), picker_hints=True, non_blocking_catalogs=True,
    probe_custom_providers=False, probe_current_custom_provider=False,
)
for row in data["providers"]:
    if row.get("authenticated") and not row.get("is_user_defined") and not row.get("free_tier_row"):
        slug = row["slug"]
        if slug in {"custom", "moa"}:
            continue
        unavailable = set(row.get("unavailable_models") or [])
        for model in row["models"]:
            if model not in unavailable:
                print(json.dumps({"id": f"{slug}:{model}", "label": f"{model} ({slug})"}))
"""


def _run(argv, cwd, *, data=None, timeout=8):
    env = {**os.environ, "QMD_SANDBOX": "1", "HERMES_SAFE_MODE": "1"}
    with tempfile.TemporaryFile() as output:
        stdin = subprocess.DEVNULL if data is None else subprocess.PIPE
        with subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=stdin, stdout=output, stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as child:
            try:
                child.communicate(data, timeout=timeout)
            finally:
                stop_owned(child)
        output.seek(0)
        raw = output.read(MAX_OUTPUT + 1)
    if child.returncode != 0 or len(raw) > MAX_OUTPUT:
        return ""
    return raw.decode("utf-8")


def _object(value):
    return value if isinstance(value, dict) else {}


def _rows(lines):
    for line in lines.splitlines():
        if line.startswith("{"):
            try:
                yield _object(json.loads(line))
            except (ValueError, RecursionError):
                continue


def _codex(binary, cwd):
    raw = _run([binary, "debug", "models"], cwd)
    rows = _object(json.loads(raw)).get("models", [])
    return [(row.get("slug"), row.get("display_name")) for row in map(_object, rows)
            if row.get("visibility") == "list"]


def _claude(binary, cwd):
    raw = _run(
        [binary, "-p", "--verbose", "--input-format", "stream-json", "--output-format",
         "stream-json", "--safe-mode", "--no-session-persistence"], cwd,
        data=(json.dumps(CLAUDE_INIT) + "\n").encode(),
    )
    for event in _rows(raw):
        reply = _object(event.get("response"))
        if (event.get("type"), reply.get("request_id"), reply.get("subtype")) != (
            "control_response", CLAUDE_INIT["request_id"], "success"
        ):
            continue
        rows = _object(reply.get("response")).get("models", [])
        return [(row.get("resolvedModel") or row.get("value"), row.get("displayName"))
                for row in map(_object, rows) if row.get("value") != "default"]
    return []


def _hermes_install(binary, cwd):
    for line in _run([binary, "--version"], cwd, timeout=3).splitlines():
        if line.startswith("Install directory: "):
            root = Path(line.removeprefix("Install directory: "))
            if root.is_absolute() and (root / "hermes_cli" / "inventory.py").is_file():
                return root
    return None


def _hermes_interpreter(binary, root, cwd):
    command = _run([binary, "--print-runtime-command"], cwd, timeout=3)
    if command:
        argv = json.loads(command)
        if isinstance(argv, list) and argv and isinstance(argv[0], str) and Path(argv[0]).is_absolute():
            return argv[0]
    for python in (root / "venv/bin/python", root / ".venv/bin/python", Path(binary).resolve().with_name("python")):
        if python.is_file():
            return str(python)
    return None


def _hermes(binary, cwd):
    root = _hermes_install(binary, cwd)
    python = _hermes_interpreter(binary, root, cwd) if root else None
    if python is None:
        return []
    raw = _run([python, "-I", "-B", "-c", HERMES_PROBE, str(root)], cwd)
    return [(row.get("id"), row.get("label")) for row in _rows(raw)]


def _catalog_rows(cli, probe):
    # Catalog discovery sends only metadata commands. It does not reserve an
    # inference slot or start a learning job.
    if probe is None or not CATALOG_SLOTS.acquire(blocking=False):
        return []
    try:
        binary = resolve_bin(cli, f"MEMVANE_EXTRACTOR_{cli.upper()}_BIN")
        if binary:
            with tempfile.TemporaryDirectory(prefix="memvane-models-") as cwd:
                return probe(binary, cwd)
    except (OSError, ValueError, RecursionError, TypeError, subprocess.TimeoutExpired):
        return []
    finally:
        CATALOG_SLOTS.release()
    return []


def discover(cli):
    probe = {"codex": _codex, "claude": _claude, "hermes": _hermes}.get(cli)
    models = {}
    for model, label in _catalog_rows(cli, probe):
        if valid_model(cli, model):
            models.setdefault(model, label[:200] if isinstance(label, str) and label else model)
        if len(models) == MAX_MODELS:
            break
    return {"models": [{"id": model, "label": label} for model, label in models.items()],
            "status": "available" if models else "unavailable"}
