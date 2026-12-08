"""Subprocess action delegation and deterministic preview digests for Phase 2 UI controls."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

_SHA256 = re.compile(r'[0-9a-f]{64}')
_PASS_ENV = ('PATH', 'LANG', 'TMPDIR', 'MEMVANE_TEST_RUNTIME_ROOT', 'QMD_SETUP_GUARD_FIXTURE', 'QMD_SANDBOX')
# Host-locating paths reach only the wiki trash commands, which must judge the same hosts as the user.
_HOST_ENV = ('HERMES_HOME', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME')


class ActionError(RuntimeError):
    """Structured error from an explicit UI control action."""

    def __init__(self, code, status=400, detail=None):
        super().__init__(code)
        self.status = status
        self.detail = detail


def valid_sha256(value):
    """Return True when ``value`` is a lowercase 64-hex SHA-256 string."""
    return isinstance(value, str) and bool(_SHA256.fullmatch(value))


def preview_digest(payload):
    """Canonical SHA-256 digest binding an action preview to its apply step."""
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _parse_json_stdout(stdout):
    text = (stdout or '').strip()
    if not text:
        raise ActionError('action_subprocess_failed', 502)
    try:
        parsed = json.loads(text)
    except ValueError:
        last_line = text.splitlines()[-1].strip()
        try:
            parsed = json.loads(last_line)
        except ValueError:
            raise ActionError('action_subprocess_failed', 502) from None
    if not isinstance(parsed, dict):
        raise ActionError('action_subprocess_failed', 502)
    return parsed


def run_entry(bundle_root, args, *, home=None, stdin_payload=None, timeout=60):
    """Run ``entry/run.py <args>`` with sanitized env and return ``(returncode, parsed_json)``."""
    entry = Path(bundle_root) / 'entry' / 'run.py'
    if not entry.is_file():
        raise ActionError('action_entry_missing', 500)
    env = {key: os.environ[key] for key in _PASS_ENV if key in os.environ}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    if len(args) > 1 and str(args[1]).startswith('action-wiki-trash-'):
        # Passed as set, relative or not: route.host_bundles refuses a redirected or unverifiable value.
        env.update({key: os.environ[key] for key in _HOST_ENV if os.environ.get(key)})
    if home is not None:
        env['HOME'] = str(home)
    raw_in = None if stdin_payload is None else json.dumps(stdin_payload, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [sys.executable, '-B', str(entry), *args],
            env=env,
            input=raw_in,
            stdin=subprocess.DEVNULL if raw_in is None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ActionError('action_subprocess_failed', 502, {'reason': type(exc).__name__}) from None
    return proc.returncode, _parse_json_stdout(proc.stdout)
