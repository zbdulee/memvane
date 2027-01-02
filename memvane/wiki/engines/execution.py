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
import uuid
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
    if not isinstance(engine, str) or engine not in BUILTIN_EXTRACTOR_ENGINES:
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

class _InvocationReason(str):
    """Trusted evidence attached by the execution boundary, never decoded from an adapter string."""

    def __new__(cls, reason, evidence):
        value = str.__new__(cls, reason)
        value.evidence = evidence
        return value


def _extractor_exit_failure(proc, payload, builtin):
    marker = None
    if builtin and proc.returncode != 0 and isinstance(proc.stdout, str) and len(proc.stdout) <= 4096:
        try:
            marker = json.loads(proc.stdout)
        except ValueError:
            pass
    if proc.returncode in (75, 127) and isinstance(marker, dict):
        cause = 'admission' if proc.returncode == 75 else 'cli_absent'
        if (marker == {'_notStarted': {'version': 1, 'reason': cause}}
                and type(marker['_notStarted']['version']) is int):
            reason = 'resource_deferred' if proc.returncode == 75 else 'extractor_failed'
            return None, _InvocationReason(reason, cause), proc.returncode
    if proc.returncode == 75:
        return None, "resource_deferred", 75
    if proc.returncode != 0:
        limit = extract_limit(payload.get('engine'), proc.stdout, proc.stderr)
        if limit is not None:
            trusted = isinstance(marker, dict) and set(marker) == {'_providerLimit'}
            if trusted and (evidence := _limit_fields(marker['_providerLimit'])) is not None:
                return evidence, _InvocationReason(LIMIT_REASON, 'provider_limit'), proc.returncode
            return limit, LIMIT_REASON, proc.returncode
        if proc.returncode == 64:
            return None, "extractor_configuration_failed", proc.returncode
        return None, "extractor_failed", proc.returncode
    return None


def run_extractor(argv: list[str], payload: dict, timeout: int, root: Path) -> tuple[dict | None, str | None, int | None]:
    spawned = False

    def mark_spawned():
        nonlocal spawned
        spawned = True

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
            spawned=mark_spawned,
        )
    except ResourceDeferred:
        reason = 'resource_deferred' if spawned else _InvocationReason('resource_deferred', 'admission')
        return None, reason, 75
    except FileNotFoundError:
        reason = 'extractor_failed' if spawned else _InvocationReason('extractor_failed', 'cli_absent')
        return None, reason, 127
    except OSError as exc:
        # Present but unrunnable (PermissionError/ENOEXEC/ENOTDIR…) is a runtime/config
        # failure, NOT "CLI absent": return a non-127 code so it does NOT trigger fallback.
        invalid = isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.ENOEXEC, errno.ENOTDIR)
        return None, "extractor_configuration_failed" if invalid else "extractor_failed", None
    except subprocess.TimeoutExpired:
        return None, "extractor_timeout", None
    builtin = argv == _builtin_adapter_argv(payload.get('engine'))
    if proc.stderr:
        # Extractor stderr can quote source or model text. Only the digest and
        # size of its bounded tail and a fixed adapter fallback code reach the event log.
        from memvane.diagnostics import api as event_log
        reason = _extractor_stderr_reason(proc.stderr) if builtin and payload.get('engine') == 'hermes' else None
        # A successful CLI also writes progress to stderr: that alone is not an event.
        if proc.returncode != 0 or reason is not None:
            tail = proc.stderr[-event_log.PROMPT_CHARS:]
            event_log.emit('compile.extractor', outcome='stderr', reason=reason,
                           rc=proc.returncode, stderr=event_log.prompt_fields(tail))
    failure = _extractor_exit_failure(proc, payload, builtin)
    if failure is not None:
        return failure
    return _parse_extractor_success(proc, payload, builtin)


def _extractor_stderr_reason(stderr):
    from memvane.wiki.engines.user_settings import HERMES_PROFILE_FALLBACK_REASONS, HERMES_PROFILE_FALLBACK_PREFIX
    first_line = stderr.partition('\n')[0]
    reason = first_line.removeprefix(HERMES_PROFILE_FALLBACK_PREFIX)
    return reason if first_line != reason and reason in HERMES_PROFILE_FALLBACK_REASONS else None


def _parse_extractor_success(proc, payload, builtin):
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "invalid_extractor_json", proc.returncode
    if not isinstance(parsed, dict):
        return None, "invalid_extractor_json", proc.returncode
    effort = payload.get("_qmd", {}).get("reasoningEffort", {}) if isinstance(payload.get("_qmd"), dict) else {}
    capability_declared = effort.get("capabilityDeclared") is True if isinstance(effort, dict) else False
    reported = parsed.get('_qmd')
    parsed["_qmd"] = {
        "reasoningEffort": reasoning_effort_audit(
            parsed.get("_qmd", {}).get("reasoningEffort") if isinstance(parsed.get("_qmd"), dict) else {},
            effort.get("requested") if isinstance(effort, dict) else None,
            capability_declared=capability_declared,
        )
    }
    if builtin and payload.get('task') == 'verify' and isinstance(reported, dict):
        invocation = reported.get('verifyInvocation')
        if isinstance(invocation, dict):
            parsed['_qmd']['verifyInvocation'] = invocation
    return parsed, None, 0


LIMIT_CODES = frozenset({'rate_limit_error', 'rate_limit_exceeded', 'usage_limit_reached',
                         'quota_exceeded', 'insufficient_quota', 'billing_hard_limit_reached',
                         'subscription_inactive', 'billing_not_active'})
PERMANENT_CODES = frozenset({'billing_hard_limit_reached', 'subscription_inactive', 'billing_not_active'})
# A closed list of account-wide limits. A model limit (Opus, Sonnet) or the fast-mode limit leaves
# other calls of the same engine open, so it must not gate the engine.
_CLAUDE_LIMITS = r"(?:(?:usage|session|weekly|5-hour|monthly spend|org(?:'|’)s monthly (?:usage|spend)) )?"
_USAGE_LINES = {
    'claude': re.compile(r"^(?:Error: )?You(?:'|’)ve hit your " + _CLAUDE_LIMITS + r"limit(?:[ .·–]|$)", re.I),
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


_CLAUDE_RESET = re.compile(r"\bresets\s+(?:(?P<weekday>mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+(?:at\s+)?"
                           r"|(?P<month>[A-Za-z]{3,9})\s+(?P<day>\d{1,2}),?\s+(?:(?P<year>\d{4}),?\s+)?(?:at\s+)?)?"
                           r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?"
                           r"\s+\((?P<zone>[A-Za-z][A-Za-z0-9_+./-]{0,64})\)", re.I)
_WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


def _clock_time(fields):
    hour, minute = int(fields['hour']), int(fields['minute'] or 0)
    if fields['ampm']:
        if not 1 <= hour <= 12:
            raise ValueError('hour')
        hour = hour % 12 + (12 if fields['ampm'].lower() == 'pm' else 0)
    return {'hour': hour, 'minute': minute, 'second': 0, 'microsecond': 0, 'fold': 1}


def _dated_reset(fields, now):
    month = datetime.strptime(fields['month'][:3].title(), '%b').month
    year = int(fields['year'] or now.year)
    due = now.replace(year=year, month=month, day=int(fields['day']), **_clock_time(fields))
    if not fields['year'] and due.timestamp() <= now.timestamp() and now.month == 12 and month == 1:
        due = due.replace(year=year + 1)
    return due


def _recurring_reset(fields, now):
    """The next time of day, or the next named weekday at that time."""
    due, period = now.replace(**_clock_time(fields)), 1
    if fields['weekday']:
        due += timedelta(days=(_WEEKDAYS.index(fields['weekday'].lower()) - now.weekday()) % 7)
        period = 7
    if due.timestamp() <= now.timestamp():
        due += timedelta(days=period)
    return due


def _claude_banner_reset(line):
    found = _CLAUDE_RESET.search(line)
    if found is None:
        return {}
    fields = found.groupdict()
    try:
        now = datetime.fromtimestamp(time.time(), ZoneInfo(fields['zone']))
        due = (_dated_reset if fields['month'] else _recurring_reset)(fields, now)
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


class _PaidEntry:
    """One call's fence: its slot reservation, claim and the source-level guards that bound re-entry."""

    def __init__(self, claim_token=None, single_entry=False, source_guard=None):
        self.reservation = uuid.uuid4().hex
        self.claim_token, self.single_entry, self.source_guard = claim_token, single_entry, source_guard

    def fence(self, **extra):
        guard = {'source_guard': self.source_guard} if self.source_guard is not None else {}
        return {'reservation': self.reservation, 'claim_token': self.claim_token, **guard, **extra}


def _start_paid_attempt(store, engine, key, proof, admit, entry):
    prior = store.get_suppression(PAID_ATTEMPT_KIND, key)
    progress = prior['payload'] if prior and prior['bodyHash'] == proof else {}
    wait = progress.get('transport')
    if entry.single_entry and (progress.get('segmentEntries') or progress.get('potentiallyPaid') or wait):
        # Rule 1: persist why this owner cannot re-enter before any gate or budget check.
        closed = store.track_paid_attempt(key, proof, **entry.fence(single_entry=True))
        return ('paid_attempt_stalled' if closed is False else 'paid_attempt_raced'), None
    if progress.get('terminal') or (wait is not None and wait['due'] is None):
        return 'paid_attempt_stalled', None
    if wait is not None and wait['due'] > time.time():
        return TRANSPORT_WAIT_REASON, None
    if not store.provider_attempt_allowed(engine, key, proof, time.time()):
        return LIMIT_REASON, None
    if admit is not None and not admit():
        return 'extractor_budget_deferred', None
    started = time.time_ns()
    if not store.provider_attempt_allowed(engine, key, proof, time.time(), started_ns=started):
        return LIMIT_REASON, None
    # Rule 1: a call may enter only after its current claim reserves a slot.
    reserved = store.track_paid_attempt(key, proof, **entry.fence(single_entry=entry.single_entry))
    if not reserved:
        return ('paid_attempt_stalled' if reserved is False else 'paid_attempt_raced'), None
    return None, started


def call_paid(root, engine, key, proof, invoke, *, admit=None, claim_token=None, single_entry=False,
              source_guard=None):
    """Fence a paid attempt before invocation and retain its failure evidence."""
    from memvane.wiki.pipeline import api as pipeline

    refresh_provider_auth(root)
    entry = _PaidEntry(claim_token, single_entry, source_guard)
    with pipeline.open_pipeline(root) as store:
        reason, started = _start_paid_attempt(store, engine, key, proof, admit, entry)
        if reason is not None:
            return None, reason, None
    auth_revision = _auth_revision(engine)
    result, reason, code = invoke()
    evidence = reason.evidence if isinstance(reason, _InvocationReason) else None
    if evidence is None and (reason in (LIMIT_REASON, 'resource_deferred') or code in (75, 127)):
        result, reason, code = None, 'unconfirmed_extractor_exit', None
    with pipeline.open_pipeline(root) as store:
        return _settle_paid_attempt(store, engine, key, proof, entry, started, auth_revision,
                                    (result, reason, code), evidence)


def _settle_paid_attempt(store, engine, key, proof, entry, started, auth_revision, answer, evidence):
    result, reason, code = answer
    limit_update = None
    if reason == LIMIT_REASON:
        limit = _limit_fields(result)
        if limit is None:
            reason = 'extractor_failed'
        else:
            limit['authRevisions'] = {member: _auth_revision(member)
                                      for member in limit.get('affectedEngines', ()) if member != engine}
            limit['authRevisions'][engine] = auth_revision
            limit_update = engine, limit, limit['code'] in PERMANENT_CODES
    if reason is None:
        # Rule 1: a late answer cannot clear gates or reach the next writer.
        if not store.track_paid_attempt(key, proof, **entry.fence(outcome='returned')):
            return None, 'paid_attempt_raced', None
        # Rule 3: a newer gate stays in force and its timed wake can retry.
        store.clear_provider_limit(engine, started_ns=started)
        store.clear_transport_failures(engine, started_ns=started)
    elif reason in ('extractor_failed', 'extractor_timeout') and code != 127:
        # Rule 1: advance the transport segment only for this reservation.
        retry = store.note_transport_failure(key, proof, engine, now=time.time(), **entry.fence())
        if retry is None:
            return None, 'paid_attempt_raced', None
        return None, TRANSPORT_WAIT_REASON if retry and not entry.single_entry else 'paid_attempt_stalled', code
    else:
        # Rule 1: release only this slot, atomically with any trusted provider gate.
        recorded = store.track_paid_attempt(key, proof, **entry.fence(
            outcome='extractor_unavailable' if code == 127 else str(reason),
            no_charge=evidence, provider_limit=limit_update))
        if not recorded:
            return None, 'paid_attempt_stalled' if recorded is False else 'paid_attempt_raced', None
    return result, str(reason) if reason is not None else None, code


def complete_attempt(root, key, proof, *, claim_token=None):
    from memvane.wiki.pipeline import api as pipeline

    with pipeline.open_pipeline(root) as store:
        # Rule 3: retention can reap an attempt once its job is closed.
        store.track_paid_attempt(key, proof, outcome='complete', claim_token=claim_token)
