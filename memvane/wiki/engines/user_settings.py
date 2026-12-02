"""User-wide settings for wiki CLI, model and effort."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat

from memvane.kernel.atomic_rename import atomic_json, canonical_json_bytes, private_lock
from memvane.kernel.safe_rmtree import open_root
from memvane.settings.types import DEFAULT_CONFIG, REASONING_EFFORTS
from memvane.wiki.engines.types import CLI_CHOICES, DEFAULT_MODELS, EFFORT_PHASES, valid_effort_choice, valid_model

NAME = "extractor-settings.json"
LIMIT = 8192
DEFAULT_EFFORTS = {
    phase: effort for phase, effort in DEFAULT_CONFIG["compile"]["reasoningEffort"].items()
    if isinstance(effort, str)
}


def _config_dir(home):
    actual = Path.home()
    home = Path(home) if home is not None else actual
    raw = os.environ.get("XDG_CONFIG_HOME") if home == actual else None
    base = Path(raw) if raw and Path(raw).is_absolute() else home / ".config"
    return base.resolve() / "memvane"


def _open_file(directory):
    fd = os.open(NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022:
        os.close(fd)
        raise OSError("extractor_settings_unsafe")
    return os.fdopen(fd, "rb")


def _read(directory):
    with _open_file(directory) as handle:
        data = handle.read(LIMIT + 1)
    value = json.loads(data) if len(data) <= LIMIT else None
    if not isinstance(value, dict):
        raise ValueError("extractor_settings_invalid")
    return value


def _load(home):
    try:
        directory = open_root(_config_dir(home), uid=os.getuid())
        try:
            return _read(directory), True
        finally:
            os.close(directory)
    except FileNotFoundError:
        return None, False
    except (OSError, ValueError, RecursionError):
        return None, True


def _object(value):
    return value if isinstance(value, dict) else {}


def settings(*, home=None, request=None):
    """Return the effective settings. A user override wins over a caller's effort."""
    raw, exists = _load(home)
    raw = _object(raw)
    cli = raw.get("cli")
    cli = cli if cli in CLI_CHOICES else "host"
    cli_overrides = {phase: selected for phase, selected in _object(raw.get("phaseClis")).items()
                     if phase in EFFORT_PHASES and selected in CLI_CHOICES}
    phase_clis = {"generation": cli, "verify": "host", "semanticDedup": "host", **cli_overrides}
    models = _object(raw.get("models"))
    phase_models = _object(raw.get("phaseModels"))
    efforts = _object(raw.get("reasoningEffort"))
    model_settings = {
        engine: models.get(engine) if valid_model(engine, models.get(engine)) else None
        for engine in DEFAULT_MODELS
    }
    effort_settings = {}
    for engine in DEFAULT_MODELS:
        overrides = _object(efforts.get(engine))
        effort_settings[engine] = {
            phase: _effort(overrides.get(phase), request, engine, phase)
            for phase in EFFORT_PHASES
        }
    return {"cli": cli, "phaseClis": phase_clis, "models": model_settings,
            "backgroundDedupCli": cli_overrides.get("semanticDedup", cli),
            "phaseModels": {
                engine: {phase: model for phase, model in _object(phase_models.get(engine)).items()
                         if phase in EFFORT_PHASES and valid_model(engine, model)}
                for engine in DEFAULT_MODELS
            },
            "defaultModels": dict(DEFAULT_MODELS), "reasoningEffort": effort_settings,
            "exists": exists, "path": str(_config_dir(home) / NAME)}


def _effort(override, request, engine, phase):
    if isinstance(override, str) and override in REASONING_EFFORTS:
        return override
    if request is not None and request[:2] == (engine, phase) and request[2] in REASONING_EFFORTS:
        return request[2]
    return DEFAULT_EFFORTS[phase]


@contextmanager
def _locked(home):
    path = _config_dir(home)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = open_root(path, uid=os.getuid())
    try:
        if os.fstat(directory).st_mode & 0o022:
            raise OSError("extractor_settings_dir_unsafe")
        lock = private_lock(path / ".extractor-settings.lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield path / NAME, directory
        finally:
            os.close(lock)
    finally:
        os.close(directory)


@contextmanager
def _update(home):
    with _locked(home) as (path, directory):
        try:
            raw = _read(directory)
        except FileNotFoundError:
            raw = {}
        value = raw.copy()
        yield value
        if value != raw:
            if len(canonical_json_bytes(value)) >= LIMIT:
                raise ValueError("extractor_settings_too_large")
            atomic_json(path, value)


def set_cli(cli, *, phase=None, home=None):
    """Set the common CLI or one phase override."""
    if cli not in CLI_CHOICES:
        raise ValueError("extractor_cli_invalid")
    if phase is not None and phase not in EFFORT_PHASES:
        raise ValueError("extractor_cli_phase_invalid")
    with _update(home) as value:
        if phase is None:
            value["cli"] = cli
        else:
            value["phaseClis"] = {**_object(value.get("phaseClis")), phase: cli}
    return cli


def set_model(cli, model, *, phase=None, home=None):
    """Set or clear the common model or a phase override for one CLI."""
    if cli not in tuple(DEFAULT_MODELS) or (model is not None and not valid_model(cli, model)):
        raise ValueError("extractor_model_invalid")
    if phase is not None and phase not in EFFORT_PHASES:
        raise ValueError("extractor_model_phase_invalid")
    with _update(home) as value:
        field = "models" if phase is None else "phaseModels"
        models = _object(value.get(field)).copy()
        if phase is None:
            _assign_model(models, cli, model)
        else:
            overrides = _object(models.get(cli)).copy()
            _assign_model(overrides, phase, model)
            _assign_model(models, cli, overrides or None)
        if models or field in value:
            value[field] = models
    return model


def _assign_model(models, key, value):
    if value is None:
        models.pop(key, None)
    else:
        models[key] = value


def set_effort(cli, phase, effort, *, home=None):
    """Update one phase for one CLI in the user's common settings."""
    if not valid_effort_choice(cli, phase, effort):
        raise ValueError("extractor_effort_invalid")
    with _update(home) as value:
        efforts = _object(value.get("reasoningEffort")).copy()
        efforts[cli] = {**_object(efforts.get(cli)), phase: effort}
        value["reasoningEffort"] = efforts
    return effort
