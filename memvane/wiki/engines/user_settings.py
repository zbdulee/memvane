"""User-wide settings for wiki CLI, model and effort."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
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


# Hermes profile model lookup for isolated wiki generation.
HERMES_PROFILE_FALLBACK_PREFIX = "hermes_profile_model_fallback: "
MISSING_CONFIG = "hermes_profile_config_missing"
UNREADABLE_CONFIG = "hermes_profile_config_unreadable"
INVALID_CONFIG = "hermes_profile_config_invalid"
MISSING_MODEL = "hermes_profile_model_missing"
UNSUPPORTED_ROUTE = "hermes_profile_route_unsupported"
HERMES_PROFILE_FALLBACK_REASONS = frozenset({
    MISSING_CONFIG, UNREADABLE_CONFIG, INVALID_CONFIG, MISSING_MODEL, UNSUPPORTED_ROUTE,
})

_PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_HERMES_CONFIG_LIMIT = 256 * 1024
_FIELD = re.compile(rb" *(?:([A-Za-z0-9_-]+)|'([A-Za-z0-9_-]+)'|\"([A-Za-z0-9_-]+)\"):(?=[ \t]|$)")
_ENV_REFERENCE = rb"\$\{(?:env:)?[A-Za-z_][A-Za-z0-9_]*\}"
_SCALAR = re.compile(
    rb"(?P<quote>['\"]?)(?P<id>(?:[A-Za-z0-9]|" + _ENV_REFERENCE + rb")"
    rb"(?:[A-Za-z0-9._/:@+-]|" + _ENV_REFERENCE + rb")*)(?P=quote)(?:[ \t]+#.*)?[ \t]*"
)
_COMMENT = re.compile(rb"(?:^|[ \t]+)#")
_MODEL_FIELDS = (b"default", b"model", b"name")
_EMPTY_VALUES = (b"", b"~", b"null", b"Null", b"NULL", b"''", b'""')


def _open_owned_file(path, limit, *, allow_group_write=False):
    # Non-blocking open lets fstat reject a FIFO without waiting for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        unsafe_mode = 0o002 if allow_group_write else 0o022
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & unsafe_mode:
            raise OSError("unsafe Hermes profile file")
        if info.st_size > limit:
            raise ValueError("oversize Hermes profile file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _sticky_profile(root):
    try:
        # Hermes creates this marker with write_text and the process umask.
        stream = _open_owned_file(root / "active_profile", 256, allow_group_write=True)
    except FileNotFoundError:
        return None
    with stream:
        raw = stream.read(257)
    if len(raw) > 256:
        raise ValueError("oversize Hermes profile file")
    name = raw.decode("utf-8-sig").strip().lower()
    if not name or name == "default":
        return None
    if not _PROFILE_NAME.fullmatch(name):
        raise ValueError("invalid Hermes profile name")
    if (root / "profiles" / ".deleted" / name).exists():
        raise FileNotFoundError("deleted Hermes profile")
    return root / "profiles" / name


def _profile_home():
    # Hermes main._apply_profile_override uses a named HERMES_HOME directly.
    # With a root home, one-shot CLI invocations follow that root's active_profile.
    fallback = Path.home() / (".hermes" + os.environ.get("HERMES_DATA_DIR_SUFFIX", ""))
    configured = os.environ.get("HERMES_HOME", "").strip()
    home = Path(os.path.expanduser(os.path.expandvars(configured))) if configured else fallback
    if not home.is_absolute():
        # The isolated CLI starts in a fresh cwd, so this cannot name our cwd's profile.
        raise OSError("relative Hermes home")
    layout = home.resolve() if ".." in home.parts else home
    if configured and layout.parent.name == "profiles":
        return home
    if (os.environ.get("HERMES_SUPERVISED_CHILD") or os.environ.get("HERMES_S6_SUPERVISED_CHILD")
            or any(os.environ.get(key, "").strip().lower() in {"1", "true", "yes", "on"}
                   for key in ("HERMES_GATEWAY_EXTERNAL_SUPERVISOR", "HERMES_GATEWAY_PROFILE_PIN"))):
        return home
    root = fallback if home.resolve().is_relative_to(fallback.resolve()) else home
    return _sticky_profile(root) or home


def _model_lines(stream):
    """Scan YAML block headers and yield lines inside the model section."""
    remaining = _HERMES_CONFIG_LIMIT
    seen = in_model = started = False
    while raw := stream.readline(remaining + 1):
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError("oversize Hermes profile file")
        line = raw.rstrip(b"\r\n")
        if not started:
            line = line.removeprefix(b"\xef\xbb\xbf")
        content = line.lstrip()
        if not content or content.startswith(b"#"):
            continue
        if not started and line == b"---":
            started = True
            continue
        started = True
        if line != content:
            if in_model:
                yield line
            continue
        seen, in_model = _top_level_field(line, seen)


def _top_level_field(line, seen):
    """Return ``(seen, in_model)`` after one top-level YAML field line."""
    header = _FIELD.match(line)
    if header is None:
        raise ValueError("unsupported Hermes YAML document")
    if b"model" not in header.groups():
        return seen, False
    value = line[header.end():].strip()
    value = _COMMENT.split(value, maxsplit=1)[0].rstrip()
    if seen or value not in _EMPTY_VALUES:
        raise ValueError("unsupported Hermes model block")
    return True, not value


def _scalar(value):
    value = value.strip()
    if _COMMENT.split(value, maxsplit=1)[0].rstrip() in _EMPTY_VALUES:
        return ""
    match = _SCALAR.fullmatch(value)
    if match is None:
        raise ValueError("unsupported Hermes model scalar")
    token = match.group("id")
    if not match.group("quote") and token.lower() in (b"true", b"false", b"yes", b"no", b"on", b"off"):
        raise ValueError("non-string Hermes model scalar")
    return token.decode("ascii")


def _model_fields(lines):
    fields = {}
    indent = None
    selected = False
    for line in lines:
        depth = len(line) - len(line.lstrip(b" "))
        if indent is None:
            indent = depth
        if depth > indent and not selected:
            continue  # Skip unknown nested fields without decoding their values.
        field = _FIELD.match(line)
        if depth == 0 or depth != indent or field is None:
            raise ValueError("invalid Hermes model block")
        key = next(part for part in field.groups() if part is not None)
        selected = key == b"provider" or key in _MODEL_FIELDS
        if selected:
            if key in fields:
                raise ValueError("duplicate Hermes model field")
            fields[key] = _scalar(line[field.end():])
    return fields


def profile_model():
    """Return a validated route and a fixed fallback reason when it is absent."""
    try:
        with _open_owned_file(_profile_home() / "config.yaml", _HERMES_CONFIG_LIMIT) as stream:
            fields = _model_fields(_model_lines(stream))
    except FileNotFoundError:
        return None, MISSING_CONFIG
    except OSError:
        return None, UNREADABLE_CONFIG
    except (ValueError, RuntimeError):
        return None, INVALID_CONFIG
    provider = fields.get(b"provider")
    model = next((fields[key] for key in _MODEL_FIELDS if fields.get(key)), None)
    if not provider or not model:
        return None, MISSING_MODEL
    route = f"{provider}:{model}"
    # References and custom routes need Hermes config context that we do not load.
    if ":" in provider or not valid_model("hermes", route):
        return None, UNSUPPORTED_ROUTE
    return route, None
