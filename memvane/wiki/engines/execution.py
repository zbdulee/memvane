"""Extractor engine selection and execution."""
from __future__ import annotations

import json
import hashlib
import errno
import math
import os
import stat
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.settings.types import REASONING_EFFORTS
from memvane.wiki.engines.types import LIMIT_REASON, TRANSPORT_WAIT_REASON
from memvane.wiki.pipeline.types import PAID_ATTEMPT_KIND

BUILTIN_EXTRACTOR_ENGINES = {"claude", "codex", "hermes"}


def reasoning_effort_audit(raw, requested=None, reason="capability_not_declared", capability_declared=True):
    """Return bounded, source-free effort audit metadata for persisted records."""
    requested = requested if requested in REASONING_EFFORTS else None
    if not capability_declared:
        return {"requested": requested, "applied": None, "status": "unsupported", "reason": str(reason)[:120]}
    value = raw if isinstance(raw, dict) else {}
    if value.get("requested") in REASONING_EFFORTS:
        requested = value["requested"]
    applied = value.get("applied") if value.get("applied") in REASONING_EFFORTS else None
    status = value.get("status") if value.get("status") in {"applied", "unsupported", "retried_without_effort"} else "unsupported"
    if value.get("reason"):
        reason = str(value["reason"])[:120]
    return {"requested": requested, "applied": applied, "status": status, "reason": str(reason)[:120]}


def _builtin_adapter_argv(engine: str) -> list[str] | None:
    if engine not in BUILTIN_EXTRACTOR_ENGINES:
        return None
    adapter = Path(__file__).resolve().parents[3] / "memvane/wiki/engines/extractors" / f"{engine}_adapter.py"
    if not adapter.is_file():
        return None
    from memvane.kernel.bundle_paths import entry_argv
    return entry_argv(f"extractor-{engine}")

def resolve_extractor_argv(
    compile_cfg: dict, engine: str, builtins: list[str] | None = None
) -> list[str] | None:
    """engine → bundled adapter argv (없으면 None). Single rule for every adapter caller.

    An engine resolves only when it is a declared builtin. `builtins` overrides the
    declared list (`compile.extractor.builtins`), so the verifier can add
    `compile.verify.builtins` without a second copy of this resolution.
    """
    if builtins is None:
        raw = compile_cfg.get("extractor")
        extractor = raw if isinstance(raw, dict) else {}
        builtins = extractor.get("builtins") if isinstance(extractor.get("builtins"), list) else []
    if engine in {item for item in builtins if isinstance(item, str)}:
        return _builtin_adapter_argv(engine)
    return None

def _extractor_exit_failure(proc, payload):
    if proc.returncode == 75:
        return None, "resource_deferred", 75
    if proc.returncode != 0:
        limit = extract_limit(payload.get('engine'), proc.stdout, proc.stderr)
        if limit is not None:
            return limit, LIMIT_REASON, proc.returncode
        if proc.returncode == 64:
            return None, "extractor_configuration_failed", proc.returncode
        return None, "extractor_failed", proc.returncode
    return None


def run_extractor(argv: list[str], payload: dict, timeout: int, root: Path) -> tuple[dict | None, str | None, int | None]:
    try:
        from memvane.runtime.api import provider_run
        proc = provider_run(
            argv,
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=timeout,
            shell=False,
            cwd=str(root),
        )
    except ResourceDeferred:
        return None, "resource_deferred", 75
    except FileNotFoundError:
        # Binary genuinely absent → 127 sentinel lets the worker try `default`.
        return None, "extractor_failed", 127
    except OSError as exc:
        # Present but unrunnable (PermissionError/ENOEXEC/ENOTDIR…) is a runtime/config
        # failure, NOT "CLI absent": return a non-127 code so it does NOT trigger fallback.
        invalid = isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.ENOEXEC, errno.ENOTDIR)
        return None, "extractor_configuration_failed" if invalid else "extractor_failed", None
    except subprocess.TimeoutExpired:
        return None, "extractor_timeout", None
    if proc.stderr:
        # Extractor stderr can quote source or model text. Only the digest and
        # size of its bounded tail reach the install event log.
        from memvane.diagnostics import api as event_log
        tail = proc.stderr[-event_log.PROMPT_CHARS:]
        event_log.emit('compile.extractor', outcome='stderr', reason=None,
                       rc=proc.returncode, stderr=event_log.prompt_fields(tail))
    failure = _extractor_exit_failure(proc, payload)
    if failure is not None:
        return failure
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "invalid_extractor_json", proc.returncode
    if not isinstance(parsed, dict):
        return None, "invalid_extractor_json", proc.returncode
    effort = payload.get("_qmd", {}).get("reasoningEffort", {}) if isinstance(payload.get("_qmd"), dict) else {}
    capability_declared = effort.get("capabilityDeclared") is True if isinstance(effort, dict) else False
    parsed["_qmd"] = {
        "reasoningEffort": reasoning_effort_audit(
            parsed.get("_qmd", {}).get("reasoningEffort") if isinstance(parsed.get("_qmd"), dict) else {},
            effort.get("requested") if isinstance(effort, dict) else None,
            capability_declared=capability_declared,
        )
    }
    return parsed, None, 0


LIMIT_CODES = frozenset({'rate_limit_error', 'rate_limit_exceeded', 'usage_limit_reached',
                         'quota_exceeded', 'insufficient_quota', 'billing_hard_limit_reached',
                         'subscription_inactive', 'billing_not_active'})
PERMANENT_CODES = frozenset({'billing_hard_limit_reached', 'subscription_inactive', 'billing_not_active'})
_USAGE_LINES = {
    'claude': re.compile(r"^(?:Error: )?You(?:'|’)ve hit your (?:usage )?limit(?:[ .·–]|$)", re.I),
    'codex': re.compile(r"^(?:ERROR: )?You(?:'|’)ve hit your usage limit(?:[ .·–]|$)", re.I),
}


def provider_limits(root):
    """Read only the per-engine gates; missing state has no quota hold."""
    from memvane.wiki.pipeline import api as pipeline

    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            return store.provider_limits()
    except FileNotFoundError:
        return {}


_CLAUDE_RESET = re.compile(r"\bresets\s+(?:(?P<month>[A-Za-z]{3,9})\s+(?P<day>\d{1,2}),?\s+)?"
                           r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?"
                           r"\s+\((?P<zone>[A-Za-z][A-Za-z0-9_+./-]{0,64})\)", re.I)


def _claude_banner_reset(line):
    found = _CLAUDE_RESET.search(line)
    if found is None:
        return {}
    fields = found.groupdict()
    try:
        zone = ZoneInfo(fields['zone'])
        now = datetime.fromtimestamp(time.time(), zone)
        hour, minute = int(fields['hour']), int(fields['minute'] or 0)
        if fields['ampm']:
            if not 1 <= hour <= 12:
                return {}
            hour = hour % 12 + (12 if fields['ampm'].lower() == 'pm' else 0)
        if fields['month']:
            month = datetime.strptime(fields['month'][:3].title(), '%b').month
            due = datetime(now.year, month, int(fields['day']), hour, minute, tzinfo=zone, fold=1)
            if due.timestamp() <= now.timestamp() and now.month == 12 and month == 1:
                due = due.replace(year=now.year + 1)
        else:
            due = now.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=1)
            if due.timestamp() <= now.timestamp():
                due += timedelta(days=1)
    except (ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        return {}
    if due.timestamp() <= now.timestamp() or due.timestamp() - now.timestamp() > 35 * 86400:
        return {}
    return {'resetAt': due.timestamp(), 'bannerReset': found[0].lower()}


def _read_auth_metadata(path):
    """Read a bounded, owned regular file. Callers select stable fields only."""
    if not path.is_absolute():
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 262144:
                return {}
            raw = handle.read(262145)
            if len(raw) > 262144:
                return {}
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _scope_values(value):
    names = value.split() if isinstance(value, str) else value if isinstance(value, list) else ()
    return sorted({name for name in names if isinstance(name, str) and name})


def _auth_revision(engine):
    """Fingerprint account, organization and scope from native credential metadata."""
    # Parse the owned, bounded credential JSON in memory. Only the selected grant
    # fields enter the fingerprint. Tokens and raw credential bytes stay out of it.
    if engine == 'codex':
        folder = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
        data = _read_auth_metadata(folder / 'auth.json')
        oauth = data.get('tokens')
        oauth = oauth if isinstance(oauth, dict) else {}
        account = oauth.get('account_id') or data.get('account_id')
        organization = oauth.get('organization_id')
        scope = _scope_values(oauth.get('scope') or data.get('scope'))
    elif engine == 'claude':
        override = os.environ.get('CLAUDE_CONFIG_DIR')
        folder = Path(override or Path.home() / '.claude')
        profile = _read_auth_metadata((folder if override else Path.home()) / '.claude.json')
        oauth = profile.get('oauthAccount')
        oauth = oauth if isinstance(oauth, dict) else {}
        account = oauth.get('accountUuid')
        organization = oauth.get('organizationUuid')
        credentials = _read_auth_metadata(folder / '.credentials.json').get('claudeAiOauth')
        scope = _scope_values(credentials.get('scopes')) if isinstance(credentials, dict) else []
    else:
        return None
    account = account if isinstance(account, str) else None
    organization = organization if isinstance(organization, str) else None
    components = [hashlib.sha256(json.dumps(value).encode()).hexdigest() if value else ''
                  for value in (account, organization, scope)]
    return 'grant:' + ':'.join(components) if any(components) else None


def _compare_grants(prior, observed):
    current = observed.split(':')[1:]
    before = prior.split(':')[1:] if isinstance(prior, str) and prior.startswith('grant:') else []
    if len(before) != len(current):
        return False, observed
    changed = any(old and new and old != new for old, new in zip(before, current))
    # A temporarily unreadable field does not erase a previously known baseline.
    combined = 'grant:' + ':'.join(new or old for old, new in zip(before, current))
    return changed, combined


def refresh_provider_auth(root):
    """Consume a newer native login revision for the affected engine only."""
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.pipeline.types import PROVIDER_LIMIT_KIND

    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            limits = store.suppression_rows(PROVIDER_LIMIT_KIND)
    except FileNotFoundError:
        return
    for engine, row in limits.items():
        old = row['payload'].get('authRevision')
        revision = _auth_revision(engine)
        if revision is None or revision == old:
            continue
        changed, baseline = _compare_grants(old, revision)
        if not changed and baseline == old:
            continue
        with pipeline.open_pipeline(root) as store:
            if changed:
                # Rule 3: a concurrent newer provider response keeps its gate.
                store.clear_provider_limit(engine, started_ns=row['updatedNs'], shared=False)
            else:
                # A newly observable component gains a baseline without clearing the gate.
                store.remember_provider_auth(engine, row, baseline)


def _number(value):
    if type(value) in (int, float) and 0 <= value <= 10**12 and math.isfinite(value):
        return value
    return None


def _reset(value):
    number = _number(value)
    if number is not None:
        return number
    if isinstance(value, str) and len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _limit_fields(error):
    if not isinstance(error, dict):
        return None
    code = error.get('code') or error.get('type')
    if not isinstance(code, str) or code not in LIMIT_CODES:
        return None
    result = {'code': code}
    reset = _reset(error.get('resets_at', error.get('resetAt')))
    delay = _number(error.get('retry_after', error.get('retryAfter')))
    if reset is not None:
        result['resetAt'] = reset
        label = error.get('bannerReset')
        if isinstance(label, str) and len(label) <= 128 and _CLAUDE_RESET.fullmatch(label):
            result['bannerReset'] = label
    if delay is not None:
        result['retryAfter'] = delay
    scope_hash = error.get('scopeHash')
    if error.get('scope') == 'subscription':
        account = error.get('account_id')
        provider = error.get('provider')
        if (isinstance(account, str) and 0 < len(account) <= 256 and isinstance(provider, str)
                and re.fullmatch(r'[a-zA-Z0-9_-]{1,48}', provider)):
            scope_hash = hashlib.sha256((provider + '\0' + account).encode()).hexdigest()
    if isinstance(scope_hash, str) and re.fullmatch(r'[0-9a-f]{64}', scope_hash):
        result['scopeHash'] = scope_hash
        engines = error.get('affectedEngines', error.get('affected_engines'))
        if isinstance(engines, list):
            result['affectedEngines'] = sorted({item for item in engines if isinstance(item, str)
                                                and item in BUILTIN_EXTRACTOR_ENGINES})
    return result


def extract_limit(engine, stdout, stderr):
    """Accept known failure envelopes and native CLI limit banners, retaining no raw text."""
    for stream in (stderr, stdout):
        if not isinstance(stream, str):
            continue
        for line in reversed(stream[-16384:].splitlines()):
            line = line.strip()
            start = line.find('{')
            try:
                obj = json.loads(line[start:]) if start >= 0 else None
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                fields = _limit_fields(obj.get('_providerLimit') or obj.get('error'))
                if fields is not None:
                    return fields
            banner = _USAGE_LINES.get(engine) if isinstance(engine, str) else None
            if banner is not None and banner.match(line):
                reset = _claude_banner_reset(line) if engine == 'claude' else {}
                return {'code': 'usage_limit_reached', **reset}
    return None


def _start_paid_attempt(store, engine, key, proof, admit):
    if not store.provider_attempt_allowed(engine, key, proof, time.time()):
        return LIMIT_REASON, None
    prior = store.get_suppression(PAID_ATTEMPT_KIND, key)
    progress = prior['payload'] if prior and prior['bodyHash'] == proof else {}
    wait = progress.get('transport')
    if progress.get('terminal') or (wait is not None and wait['due'] is None):
        return 'paid_attempt_stalled', None
    if wait is not None and wait['due'] > time.time():
        return TRANSPORT_WAIT_REASON, None
    if admit is not None and not admit():
        return 'extractor_budget_deferred', None
    started = time.time_ns()
    if not store.provider_attempt_allowed(engine, key, proof, time.time(), started_ns=started):
        return LIMIT_REASON, None
    if not store.track_paid_attempt(key, proof):
        return 'paid_attempt_stalled', None
    return None, started


def call_paid(root, engine, key, proof, invoke, *, admit=None):
    """Fence a paid attempt before invocation and retain its failure evidence."""
    from memvane.wiki.pipeline import api as pipeline

    refresh_provider_auth(root)
    with pipeline.open_pipeline(root) as store:
        reason, started = _start_paid_attempt(store, engine, key, proof, admit)
        if reason is not None:
            return None, reason, None
    auth_revision = _auth_revision(engine)
    result, reason, code = invoke()
    with pipeline.open_pipeline(root) as store:
        if reason == LIMIT_REASON:
            limit = _limit_fields(result)
            if limit is None:
                reason = 'extractor_failed'
            else:
                limit['authRevisions'] = {member: _auth_revision(member)
                                          for member in limit.get('affectedEngines', ()) if member != engine}
                limit['authRevisions'][engine] = auth_revision
                store.note_provider_limit(engine, limit, permanent=limit['code'] in PERMANENT_CODES)
        if reason is None:
            # Rule 3: a newer gate stays in force and its timed wake can retry.
            store.clear_provider_limit(engine, started_ns=started)
            store.clear_transport_failures(engine, started_ns=started)
        elif reason in ('extractor_failed', 'extractor_timeout') and code != 127:
            retry = store.note_transport_failure(key, proof, engine, now=time.time())
            return None, TRANSPORT_WAIT_REASON if retry else 'paid_attempt_stalled', code
        elif not store.track_paid_attempt(key, proof, outcome='extractor_unavailable' if code == 127 else reason):
            return None, 'paid_attempt_stalled', None
    return result, reason, code


def complete_attempt(root, key, proof):
    from memvane.wiki.pipeline import api as pipeline

    with pipeline.open_pipeline(root) as store:
        # Rule 3: retention can reap an attempt once its job is closed.
        store.track_paid_attempt(key, proof, outcome='complete')
