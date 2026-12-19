"""Read the model route from a Hermes profile without loading its configuration."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat

from memvane.wiki.engines.types import valid_model


STDERR_PREFIX = "hermes_profile_model_fallback: "
MISSING_CONFIG = "hermes_profile_config_missing"
UNREADABLE_CONFIG = "hermes_profile_config_unreadable"
INVALID_CONFIG = "hermes_profile_config_invalid"
MISSING_MODEL = "hermes_profile_model_missing"
FALLBACK_REASONS = frozenset({MISSING_CONFIG, UNREADABLE_CONFIG, INVALID_CONFIG, MISSING_MODEL})

_PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_CONFIG_LIMIT = 256 * 1024
_FIELD = re.compile(rb" *(?:([A-Za-z0-9_-]+)|'([A-Za-z0-9_-]+)'|\"([A-Za-z0-9_-]+)\"):(?=[ \t]|$)")
_SCALAR = re.compile(rb"(?P<quote>['\"]?)(?P<id>[A-Za-z0-9][A-Za-z0-9._/:@+-]*)(?P=quote)"
                     rb"(?:[ \t]+#.*)?[ \t]*")
_COMMENT = re.compile(rb"(?:^|[ \t]+)#")
_MODEL_FIELDS = (b"default", b"model", b"name")
_EMPTY_VALUES = (b"", b"~", b"null", b"Null", b"NULL", b"''", b'""')


def _open_owned_file(path, limit):
    # Non-blocking open lets fstat reject a FIFO without waiting for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise OSError("unsafe Hermes profile file")
        if info.st_size > limit:
            raise ValueError("oversize Hermes profile file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _sticky_profile(root):
    try:
        with _open_owned_file(root / "active_profile", 256) as stream:
            name = stream.read(257).decode("utf-8-sig").strip().lower()
    except (OSError, UnicodeDecodeError):
        return None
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
    remaining = _CONFIG_LIMIT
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
        header = _FIELD.match(line)
        if header is None:
            raise ValueError("unsupported Hermes YAML document")
        in_model = False
        if b"model" in header.groups():
            value = line[header.end():].strip()
            value = _COMMENT.split(value, maxsplit=1)[0].rstrip()
            if seen or value not in _EMPTY_VALUES:
                raise ValueError("unsupported Hermes model block")
            seen = True
            in_model = not value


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
        with _open_owned_file(_profile_home() / "config.yaml", _CONFIG_LIMIT) as stream:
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
    return (route, None) if valid_model("hermes", route) else (None, INVALID_CONFIG)
