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
from memvane.wiki.engines.types import DEFAULT_MODELS, valid_model

MAX_OUTPUT = 2 * 1024 * 1024
MAX_MODELS = 400
CATALOG_WAIT_SECONDS = 10
CATALOG_SLOTS = BoundedSemaphore(3)
CLAUDE_INIT = {
    "type": "control_request", "request_id": "memvane-models",
    "request": {"subtype": "initialize"},
}
# Hermes' TUI and dashboard use the same inventory. Query through the installed
# Hermes interpreter so it uses its native authentication and dependency set.
HERMES_SETUP = """
import importlib.util, json, sys
sys.path.insert(0, sys.argv[1])
if importlib.util.find_spec("hermes_bootstrap"):
    import hermes_bootstrap
from hermes_cli.config import load_env
load_env()
"""
HERMES_PROBE = HERMES_SETUP + """
from hermes_cli.inventory import build_models_payload, load_picker_context

context = load_picker_context()
active = context.current_provider
data = build_models_payload(
    context, picker_hints=True, for_picker=True, non_blocking_catalogs=True,
    probe_custom_providers=False, probe_current_custom_provider=False,
)
print(json.dumps({"activeProvider": active, "activeModel": context.current_model}))
for row in sorted(data["providers"], key=lambda row: row["slug"] != active):
    if row.get("authenticated") and not row.get("is_user_defined") and not row.get("free_tier_row"):
        slug = row["slug"]
        if slug in {"custom", "moa"}:
            continue
        unavailable = set(row.get("unavailable_models") or [])
        for model in row["models"]:
            if model not in unavailable:
                print(json.dumps({"id": f"{slug}:{model}", "label": f"{model} ({slug})"}))
"""


HERMES_CODEX_PROBE = HERMES_SETUP + """
from hermes_cli.auth import resolve_codex_runtime_credentials
from hermes_cli.codex_models import get_codex_model_ids
from hermes_cli.models_catalog_static import CuratedFallbackModels

credentials = resolve_codex_runtime_credentials(read_only=True)
models = get_codex_model_ids(access_token=credentials["api_key"], base_url=credentials.get("base_url"))
if not isinstance(models, CuratedFallbackModels):
    for model in models:
        print(json.dumps({"id": f"openai-codex:{model}", "label": f"{model} (openai-codex)"}))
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
    for line in _run([binary, "--version"], cwd, timeout=6).splitlines():
        if line.startswith("Install directory: "):
            root = Path(line.removeprefix("Install directory: "))
            if root.is_absolute() and (root / "hermes_cli" / "inventory.py").is_file():
                return root
    return None


def _hermes_interpreter(binary, root, cwd):
    command = _run([binary, "--print-runtime-command"], cwd, timeout=6)
    if command:
        argv = json.loads(command)
        if isinstance(argv, list) and argv and isinstance(argv[0], str) and Path(argv[0]).is_absolute():
            return argv[0]
    for python in (root / "venv/bin/python", root / ".venv/bin/python", Path(binary).resolve().with_name("python")):
        if python.is_file():
            return str(python)
    return None


def _hermes_models(python, root, cwd, script, *, timeout=8):
    return list(_rows(_run([python, "-I", "-B", "-c", script, str(root)], cwd, timeout=timeout)))


def _refresh_hermes_codex(python, root, cwd, models, profile):
    ids = {row["id"] for row in models if isinstance(row.get("id"), str)}
    current = profile.get("activeModel")
    if (profile.get("activeProvider") != "openai-codex" or not current
            or f"openai-codex:{current}" in ids
            or not any(model.startswith("openai-codex:") for model in ids)):
        return models
    try:
        return _hermes_models(python, root, cwd, HERMES_CODEX_PROBE, timeout=5) + models
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return models


def _hermes(binary, cwd):
    root = _hermes_install(binary, cwd)
    python = _hermes_interpreter(binary, root, cwd) if root else None
    if python is None:
        return [], None
    rows = _hermes_models(python, root, cwd, HERMES_PROBE)
    profile = next((row for row in rows if isinstance(row.get("activeProvider"), str)), {})
    models = _refresh_hermes_codex(python, root, cwd, rows, profile)
    return [(row.get("id"), row.get("label")) for row in models if "id" in row], profile.get("activeProvider")


def _catalog_rows(cli, probe):
    # Catalog discovery sends only metadata commands. It does not reserve an
    # inference slot or start a learning job.
    if probe is None or not CATALOG_SLOTS.acquire(timeout=CATALOG_WAIT_SECONDS):
        return [], None
    try:
        binary = resolve_bin(cli, f"MEMVANE_EXTRACTOR_{cli.upper()}_BIN")
        if binary:
            with tempfile.TemporaryDirectory(prefix="memvane-models-") as cwd:
                rows = probe(binary, cwd)
                return rows if cli == "hermes" else (rows, None)
    except (OSError, ValueError, RecursionError, TypeError, subprocess.TimeoutExpired):
        return [], None
    finally:
        CATALOG_SLOTS.release()
    return [], None


def installed_clis():
    return [cli for cli in DEFAULT_MODELS
            if resolve_bin(cli, f"MEMVANE_EXTRACTOR_{cli.upper()}_BIN") is not None]


def discover(cli):
    probe = {"codex": _codex, "claude": _claude, "hermes": _hermes}.get(cli)
    models = {}
    rows, active = _catalog_rows(cli, probe)
    for model, label in rows:
        if valid_model(cli, model):
            models.setdefault(model, label[:200] if isinstance(label, str) and label else model)
        if len(models) == MAX_MODELS:
            break
    result = {"models": [{"id": model, "label": label} for model, label in models.items()],
              "status": "available" if models else "unavailable"}
    if active:
        result["activeProvider"] = active[:128]
    return result
