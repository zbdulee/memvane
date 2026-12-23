"""Read-only DTOs of the dashboard built from the registry, route and diagnostics APIs.

Nothing here writes, locks or starts a process. A registry row is a lookup
key only: every install or target the API serves is proved again through
``journal.api.select_route`` (install id, route state, scope id) before any
of its files is read. Overview stays free of git processes: main checkouts
are proved without the linked-worktree probe, worktree rows are listed from
the registry, and branch names come from ``<gitdir>/HEAD`` of the nearest
``.git`` at or above the checkout root (no-follow, 4 KiB).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import re
import stat
import time

from memvane.wiki.lifecycle import api as lifecycle
from memvane.ui.overview_alerts import (deferred_recalls, install_alerts, registry_alerts, row_codes,
                                        view_check_alerts, view_preparing_row, worktree_views)
from memvane.ui.types import (BANNER_CODES, BANNER_PREFIXES, CARD_SCAN_LIMIT, HEAD_LIMIT, INSTALL_ID,
                              MAX_HOURS, MAX_RECALLS, RESOURCE_DEFERRED_BURST_SECONDS, parse_target_id, target_id,
                              worktree_hash)

from memvane.ui.wake_details import wake_deferral_detail, writer_failure_detail

PROVED_STATES = ('candidate', 'worktree', 'preview')
CARD_STATUSES = ('verified', 'generated', 'discarded')
WORKTREE_PROOF_SECONDS = 2.0
# The registry's 24-hour eligibility threshold only concerns registration.
MISSING_RECHECK_SECONDS = 24 * 60 * 60
STATUS_LINE = re.compile(rb'^status:[ \t]*"?([A-Za-z_-]+)"?[ \t]*$', re.M)
SHA_HEAD = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?')
BRANCH = re.compile(r'ref: refs/heads/(.+)')


class TargetError(LookupError):
    """A target or install cannot be served; ``status`` is the HTTP status, the message a code."""

    def __init__(self, code, status=404):
        super().__init__(code)
        self.status = status


# ----------------------------------------------------------------- reading


def _open_nofollow(path, flags=os.O_RDONLY):
    return os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))


def _read_small(path, limit):
    """Up to ``limit`` bytes of a regular file reached without following its last component."""
    fd = _open_nofollow(path)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('not a regular file')
        return os.read(fd, limit + 1)
    finally:
        os.close(fd)


def _dotgit(target_root, home=None):
    """The first ``.git`` entry at or above ``target_root``, or None.

    A project folder inside a repository reads the branch of that repository.
    The walk stops where git's own discovery stops: at a file system boundary
    (``GIT_DISCOVERY_ACROSS_FILESYSTEM`` unset), and it never goes above HOME
    for a root under HOME. ``store.checkout.checkout_view._dotgit`` walks to
    ``/`` without those stops; past a boundary its ``git rev-parse`` then fails,
    so the capture yields no branch either.
    """
    root = Path(target_root)
    home = Path(home if home is not None else os.path.expanduser('~'))
    device = os.lstat(root).st_dev
    ceiling = home if home == root or home in root.parents else None
    for directory in (root, *root.parents):
        if os.lstat(directory).st_dev != device:
            return None
        path = directory / '.git'
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            info = None
        if info is not None:
            return path, info
        if directory == ceiling:
            return None
    return None


def git_dir(target_root, home=None):
    """The git directory of the nearest ``.git`` at or above the checkout, or None when there is none."""
    found = _dotgit(target_root, home)
    if found is None:
        return None
    dotgit, info = found
    if stat.S_ISDIR(info.st_mode):
        return dotgit
    if not stat.S_ISREG(info.st_mode):
        raise OSError('unsupported .git entry')
    raw = _read_small(dotgit, HEAD_LIMIT)
    if len(raw) > HEAD_LIMIT or not raw.startswith(b'gitdir:'):
        raise OSError('unsupported .git file')
    pointer = Path(os.fsdecode(raw[len(b'gitdir:'):].split(b'\n', 1)[0].strip()))
    return pointer if pointer.is_absolute() else dotgit.parent / pointer


def read_branch(target_root, home=None):
    """``<name>``, ``detached@<short7>``, ``non-git`` or ``unknown`` from ``<gitdir>/HEAD``."""
    try:
        directory = git_dir(target_root, home)
    except (OSError, ValueError):
        return 'unknown'
    if directory is None:
        return 'non-git'
    try:
        raw = _read_small(directory / 'HEAD', HEAD_LIMIT)
    except (OSError, ValueError):
        return 'unknown'
    if len(raw) > HEAD_LIMIT:
        return 'unknown'
    try:
        text = raw.decode('utf-8').strip()
    except UnicodeDecodeError:
        return 'unknown'
    match = BRANCH.fullmatch(text)
    if match and match.group(1) and not any(ord(ch) < 32 for ch in match.group(1)):
        return match.group(1)
    if SHA_HEAD.fullmatch(text):
        return 'detached@' + text[:7]
    return 'unknown'


def card_counts(target_root, *, limit=CARD_SCAN_LIMIT):
    """``{verified, generated, discarded, other, truncated}`` of the checkout's ``.memvane/wiki`` cards."""
    counts = {'verified': 0, 'generated': 0, 'discarded': 0, 'other': 0, 'truncated': False}
    root = Path(target_root) / '.memvane' / 'wiki'
    for part in (Path(target_root) / '.memvane', root):
        try:
            if not stat.S_ISDIR(os.lstat(part).st_mode):
                return counts
        except OSError:
            return counts
    seen = 0
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if not entry.name.startswith('.'):
                    stack.append(Path(entry.path))
                continue
            if not entry.name.endswith('.md') or not entry.is_file(follow_symlinks=False):
                continue
            seen += 1
            if seen > limit:
                counts['truncated'] = True
                return counts
            try:
                head = _read_small(entry.path, 4096)
            except OSError:
                continue
            front = head.split(b'\n---', 1)[0] if head.startswith(b'---') else b''
            found = STATUS_LINE.search(front)
            status = found.group(1).decode('ascii') if found else None
            counts[status if status in CARD_STATUSES else 'other'] += 1
    return counts


def pending_cards(project_root):
    """Queued compile and verify work of the install's wiki ledger (main checkout), or None."""
    from memvane.wiki.pipeline import api as pipeline
    try:
        summary = pipeline.pipeline_summary(project_root)
    except Exception:  # noqa: BLE001 - shown as unknown, never raised
        return None
    if not isinstance(summary, dict):
        return None
    tables = summary.get('tables')
    if summary.get('ledger') != 'ok' or not isinstance(tables, dict):
        return {'ledger': summary.get('ledger'), 'pending': 0}
    pending = 0
    for name in ('compileJobs', 'verifyJobs'):
        states = (tables.get(name) or {}).get('byState') or {}
        pending += sum(count for state, count in states.items()
                       if state in ('queued', 'claimed', 'deferred') and isinstance(count, int))
    inbox = summary.get('inbox') or {}
    pending += inbox.get('pending', 0) if isinstance(inbox.get('pending'), int) else 0
    return {'ledger': 'ok', 'pending': pending, 'capacityHeld': summary.get('capacityHeld', 0)}


# ------------------------------------------------------------ route proof


def _registry(home=None, *, reconcile=False, now=None):
    from memvane.registry import api as registry
    try:
        return registry.snapshot(home=home, reconcile=reconcile, now=now)
    except Exception as exc:  # noqa: BLE001 - an unreadable registry is a banner, not a crash
        return {'status': 'recovery_required', 'reason': type(exc).__name__, 'rows': [], 'scans': {}}


def _proof(target_root, install_id, *, worktree):
    """``(decision, state root, None)`` when the route of ``target_root`` proves ``install_id``,
    else ``(None, None, reason code)``."""
    from memvane.diagnostics import api as diagnostics
    from memvane.journal import api as journal
    try:
        if worktree:
            decision = journal.select_route(str(target_root), action='recall', linked=True,
                                            deadline=time.monotonic() + WORKTREE_PROOF_SECONDS)
        else:
            decision = journal.select_route(str(target_root), action='recall', linked=False)
    except Exception as exc:  # noqa: BLE001 - unproved
        return None, None, 'route_error:' + type(exc).__name__
    if not isinstance(decision, dict):
        return None, None, 'route_invalid'
    state = decision.get('state')
    if state not in PROVED_STATES:
        reason = decision.get('reason')
        return None, None, 'route_' + str(state) + (':' + reason if isinstance(reason, str) and reason else '')
    if (state == 'worktree') != worktree:
        return None, None, 'route_kind_mismatch'
    if diagnostics.install_of(decision) != install_id:
        return None, None, 'install_mismatch'
    state_root = diagnostics.state_root_for_decision(decision)
    if state_root is None:
        return None, None, 'state_root_unknown'
    return decision, state_root, None


def _prove(target_root, install_id, *, worktree):
    """``(decision, state root)`` when the route of ``target_root`` proves ``install_id``."""
    decision, state_root, _ = _proof(target_root, install_id, worktree=worktree)
    return decision, state_root


def _rows(snapshot):
    rows = snapshot.get('rows') if isinstance(snapshot, dict) else None
    return [row for row in rows or () if isinstance(row, dict) and isinstance(row.get('targetRoot'), str)
            and isinstance(row.get('installId'), str) and INSTALL_ID.fullmatch(row['installId'])]


def resolve_target(value, *, home=None, snapshot=None):
    """The proved target of a target id: ``{targetId, installId, kind, targetRoot, projectRoot, stateRoot, routeState}``."""
    parsed = parse_target_id(value)
    if parsed is None:
        raise TargetError('target_id_invalid', 400)
    install, wt_hash = parsed
    snapshot = _registry(home) if snapshot is None else snapshot
    for row in _rows(snapshot):
        if row['installId'] != install or row.get('status') != 'active':
            continue
        if wt_hash is None and row.get('kind') == 'main' or (
                wt_hash is not None and row.get('kind') == 'worktree'
                and worktree_hash(row['targetRoot']) == wt_hash):
            decision, state_root = _prove(row['targetRoot'], install, worktree=wt_hash is not None)
            if decision is None or state_root is None:
                raise TargetError('target_unproved', 409)
            main_route = decision.get('mainRoute') if isinstance(decision.get('mainRoute'), dict) else {}
            scope = decision.get('scopeId') or main_route.get('scopeId')
            recorded = row.get('incarnation')
            # The registry row records the scope id it was proved with (``incarnation``).
            if isinstance(recorded, str) and isinstance(scope, str) and scope != recorded:
                raise TargetError('target_scope_mismatch', 409)
            collections = decision.get('collections') or main_route.get('collections') or ()
            wiki_collections = tuple(
                item['name'] for item in collections
                if isinstance(item, dict) and item.get('role') == 'wiki'
                and isinstance(item.get('name'), str) and item['name']
            )
            return {'targetId': value, 'installId': install, 'kind': row['kind'],
                    'targetRoot': row['targetRoot'], 'projectRoot': row.get('projectRoot'),
                    'stateRoot': str(state_root), 'routeState': decision.get('state'),
                    'wikiCollections': wiki_collections}
    raise TargetError('target_unknown', 404)


# ---------------------------------------------------------------- events


def _now(now=None):
    return now if isinstance(now, datetime) else datetime.now(timezone.utc)


def _hours(value, default=24.0):
    try:
        hours = float(value) if value is not None else default
    except (TypeError, ValueError):
        raise TargetError('hours_invalid', 400) from None
    if not 0 < hours <= MAX_HOURS:
        raise TargetError('hours_invalid', 400)
    return hours


def _raw_events(state_root):
    from memvane.diagnostics import api as diagnostics
    try:
        raw = diagnostics.build_progress_events(state_root)
    except Exception:  # noqa: BLE001 - unreadable log reads as empty and is flagged
        return None
    return raw if isinstance(raw, list) else None


def _warnings(rows):
    found = {}
    for row in rows:
        for code in row_codes(row):
            if code in BANNER_CODES or code.startswith(BANNER_PREFIXES):
                found[code] = found.get(code, 0) + 1
    return found


def _verdict(lines):
    states = {line.get('status') for line in lines if isinstance(line, dict)}
    if 'over' in states:
        return 'over'
    return 'ok' if 'ok' in states else 'no-data'


def _error_item(install_id, row, detail=None):
    host = row.get('host')
    ident = row.get('diagnostic_id')
    item = {
        'ts': row.get('ts') or '',
        'installId': install_id,
        'targetId': None,
        'host': host if host in ('claude', 'codex', 'hermes', 'gemini') else None,
        'event': str(row.get('event') or ''),
        'reason': str(row.get('reason') or ''),
        'diagId': ident if isinstance(ident, str) else None,
    }
    if detail is not None:
        item['detail'] = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False, indent=2)
    return item


_EDIT_REQUEST = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}')


def edit_request_id(value):
    return value if isinstance(value, str) and _EDIT_REQUEST.fullmatch(value) else None


def _edit_event_request(row, install_id):
    if row.get('event') != 'recall.edit' or row.get('install') != install_id:
        return None
    return edit_request_id(row.get('request_id'))


def _opt_str(value):
    return value if isinstance(value, str) else None


def _recall_item(install_id, row):
    host = row.get('host')
    degraded_raw = row.get('degraded')
    degraded = ([degraded_raw] if isinstance(degraded_raw, str) and degraded_raw in ('worktree', 'reader_endpoint', 'preview')
                else [x for x in degraded_raw if x in ('worktree', 'reader_endpoint', 'preview')] if isinstance(degraded_raw, list)
                else [])
    prompt = row.get('prompt') if isinstance(row.get('prompt'), dict) else {}
    outcome = row.get('outcome')
    return {
        'ts': row.get('ts') or '',
        'event': 'recall.edit' if row.get('event') == 'recall.edit' else 'recall',
        'installId': install_id,
        'targetId': None,
        'host': host if host in ('claude', 'codex', 'hermes', 'gemini') else 'claude',
        'session': str(row.get('session') or ''),
        'outcome': outcome if outcome in ('served', 'empty', 'refused') else 'empty',
        'reason': str(row.get('reason') or ''),
        'notes': [str(note) for note in (row.get('notes') or ())],
        'semantic': row.get('semantic'),
        'needMode': _opt_str(row.get('needMode')),
        'needDecision': _opt_str(row.get('needDecision')),
        'needRule': _opt_str(row.get('needRule')),
        'vectorCoveredMembers': row.get('vectorCoveredMembers'),
        'vectorEligibleMembers': row.get('vectorEligibleMembers'),
        'degraded': degraded,
        'cards': [card for card in (row.get('cards') or ()) if isinstance(card, dict)],
        'prompt': {'sha256': str(prompt.get('sha256') or ''), 'chars': int(prompt.get('chars') or 0)},
        'editRequestId': _edit_event_request(row, install_id),
        'timings': {key: row.get(key) for key in (
            'pinMs', 'lexicalMs', 'stillCurrentMs', 'checkoutMs',
            'queryEmbeddingMs', 'semanticMs', 'selectorResidentSeconds',
            'sourceCurrentnessMs', 'sourceCurrentnessDropped', 'sourceRevisionAbsent',
            'sourceRevisionChanged', 'sourceRevisionUnverified', 'sourceRevisionOverBudget',
            'sourceRevisionTooLarge', 'sourceRevisionTotalTooLarge', 'sourceRevisionHookDeadline')},
        'totalMs': row.get('ms'),
    }


def install_digest(state_root, *, now=None, project_root=None):
    """The last 24 h of one install: recalls, hook latency, SLO verdict, errors, last publish, warnings."""
    from memvane.diagnostics import api as diagnostics
    raw = _raw_events(state_root)
    digest = {'events': 'ok' if raw is not None else 'unreadable', 'recalls24h': 0, 'p50Ms': None,
              'p95Ms': None, 'slo': 'no-data', 'sloExceeded': [], 'errors24h': 0, 'lastPublishAt': None, 'warnings': {},
              'hosts': [], 'lastErrorAt': None, '_errors': [], 'resourceDeferred24h': 0, 'resourceDeferredRecent': 0,
              'viewPreparing24h': 0}
    code = 'wiki_store_capacity_near'
    held = pending_cards(project_root) if project_root is not None else None
    if held and held.get('capacityHeld'):
        digest['warnings'][code] = held['capacityHeld']
    if raw is None:
        return digest
    now = _now(now)
    rows = diagnostics.query_events(raw, None, hours=24, raw=True, now=now)
    lines = diagnostics.slo_lines(rows, 24, state_root=state_root, now=now)
    hook = next((line for line in lines if line.get('line') == 'hook'), {})
    errors = sorted(diagnostics.query_events(rows, 'errors', hours=24, now=now),
                    key=lambda row: str(row.get('ts') or ''), reverse=True)
    published = [row.get('ts') for row in rows
                 if row.get('event') == 'index.publish' and row.get('outcome') == 'published']
    hosts = sorted({row.get('host') for row in rows
                    if row.get('host') in ('claude', 'codex', 'hermes', 'gemini')})
    warnings = _warnings(rows)
    recent = diagnostics.query_events(rows, None, hours=RESOURCE_DEFERRED_BURST_SECONDS / 3600, raw=True, now=now)
    if project_root is not None:
        warnings.pop(code, None)
        warnings.update(digest['warnings'])
    digest.update(
        recalls24h=sum(1 for row in rows if row.get('event') == 'recall'),
        p50Ms=hook.get('p50'), p95Ms=hook.get('p95'), slo=_verdict(lines),
        sloExceeded=[{key: value for key, value in line.items()
                      if key == 'line' or key.endswith('Status') or type(value) in (int, float)}
                     for line in lines if line['status'] == 'over'],
        errors24h=len(errors), warnings=warnings, hosts=hosts,
        lastPublishAt=max((ts for ts in published if isinstance(ts, str)), default=None),
        lastErrorAt=errors[0].get('ts') if errors else None,
        _errors=errors[:50],
        resourceDeferred24h=deferred_recalls(rows),
        resourceDeferredRecent=deferred_recalls(recent),
        viewPreparing24h=sum(1 for row in rows if view_preparing_row(row)),
    )
    return digest


# --------------------------------------------------------------- overview


def _view_state(row, failure=None, *, proved_live=False):
    """``(viewState, stateReason)`` of one checkout row from its registry status, reason and proof.

    ``proved_live`` says a live route proof ran for the row; ``failure`` is its
    reason code when it failed. Without a live proof the registry's recorded
    ``proof`` (``unproved:<code>``) stands in. A row whose root is present but
    whose route no longer proves is ``proof_failed``; an active row whose root
    cannot be observed is ``unreadable`` (reason: errno name). The others follow
    the registry: ``missing_pending`` and ``detached/missing`` are
    ``path_missing``, ``detached/released`` and ``detached/withdrawn`` are
    ``released``, ``detached/root_moved`` is ``moved``, ``conflict`` is
    ``conflict``. Any other combination is ``unknown`` with ``<status>/<reason>``.
    """
    status, reason = row.get('status'), row.get('reason')
    if status == 'active':
        if row.get('present') is False:
            return 'path_missing', None
        if row.get('present') is None and row.get('rootError'):
            return 'unreadable', row['rootError']
        recorded = row.get('proof')
        if not proved_live and isinstance(recorded, str) and recorded.startswith('unproved'):
            failure = recorded.split(':', 1)[1] if ':' in recorded else recorded
        return ('proof_failed', failure) if failure is not None else ('ready', None)
    if status == 'missing_pending' and reason is None:
        return 'path_missing', None
    if status == 'detached' and reason == 'missing':
        return 'path_missing', None
    if status == 'detached' and reason in ('released', 'withdrawn'):
        return 'released', None
    if status == 'detached' and reason == 'root_moved':
        return 'moved', None
    if status == 'conflict' and reason is None:
        return 'conflict', None
    return 'unknown', f'{status}/{reason}'


def _timestamp_iso(value, *, after=0):
    if type(value) in (int, float):
        try:
            return datetime.fromtimestamp(value + after, timezone.utc).isoformat()
        except (OSError, OverflowError, ValueError):
            return None
    return None


def _path_loss(row):
    status, reason = row['status'], row['reason']
    if (status, reason) == ('detached', 'missing'):
        return {'status': 'detached'}
    if (status, reason) == ('missing_pending', None):
        return {'status': 'pending', 'recheckAt': _timestamp_iso(row['missingSince'], after=MISSING_RECHECK_SECONDS)}
    return None


def _cleanup_snapshot(home):
    from memvane.install import api as installer
    read = getattr(installer, 'project_cleanup_status', None)
    if read is None:
        return 'absent', {}
    try:
        snapshot = read(home=home)
    except Exception:  # Cleanup status is optional; leave registry reads available.
        return 'unavailable', {}
    if not isinstance(snapshot, dict):
        return 'unavailable', {}
    status, installs = snapshot.get('status'), snapshot.get('installs')
    if status == 'absent':
        return 'absent', {}
    if status != 'ok' or not isinstance(installs, list):
        return 'unavailable', {}
    entries = {}
    for row in installs:
        if not isinstance(row, dict):
            continue
        install, project = row.get('installId'), row.get('projectRoot')
        if isinstance(install, str) and isinstance(project, str):
            key = (install, project)
            entries[key] = None if key in entries else row
    return 'ok', entries


def _cleanup_view(row):
    if row is None:
        return None
    state, reason = row.get('state'), row.get('reason')
    if state not in ('observing', 'scheduled', 'preserved', 'interrupted', 'completed'):
        return None
    if not isinstance(reason, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,79}', reason):
        reason = None
    detail = {'state': state, 'reason': reason}
    if state == 'scheduled':
        detail['eligibleAt'] = _timestamp_iso(row.get('eligibleAt'))
    if state == 'completed':
        detail['completedAt'] = _timestamp_iso(row.get('completedAt'))
        vector_cache = row.get('vectorCache')
        if vector_cache in ('not_checked', 'absent', 'preserved', 'removed'):
            detail['vectorCache'] = vector_cache
    return detail


def _node_view(row, *, digest=None, pending=0, parent_id=None, failure=None, proved_live=False):
    raw_cards = row.get('cards') or {}
    cards = {'verified': int(raw_cards.get('verified', 0)),
             'generated': int(raw_cards.get('generated', 0)),
             'discarded': int(raw_cards.get('discarded', 0)),
             'pending': int(pending)}
    view_state, state_reason = _view_state(row, failure, proved_live=proved_live)
    node = {
        'targetId': row['targetId'],
        'installId': row['installId'],
        'kind': 'worktree' if parent_id is not None else 'main',
        'name': Path(row['displayPath']).name or row['displayPath'],
        'displayRoot': row['displayPath'],
        'branch': row['branch'],
        'viewState': view_state,
        'stateReason': state_reason,
        'hosts': digest['hosts'] if digest else [],
        'cards': cards,
        'lastSyncAt': digest['lastPublishAt'] if digest else None,
        'recalls24h': digest['recalls24h'] if digest else 0,
        'p50Ms': digest['p50Ms'] if digest else None,
        'p95Ms': digest['p95Ms'] if digest else None,
        'slo': digest['slo'] if digest else 'no-data',
    }
    if parent_id is not None:
        node['parentTargetId'] = parent_id
    else:
        path_loss = _path_loss(row)
        if path_loss is not None:
            node['pathLoss'] = path_loss
    return node


def _snapshot_meta(snapshot):
    status = snapshot.get('status')
    if status == 'ok':
        state = 'stale' if snapshot.get('stale') else 'complete'
    else:
        state = status if status in ('absent', 'busy', 'recovery_required') else 'absent'
    return {
        'state': state,
        'truncated': bool(snapshot.get('truncated', False)),
        'maxRows': int(snapshot.get('maxRows', 8192)),
        'lastReconcileAt': snapshot.get('lastReconcileAt'),
    }


def _root_state(target_root):
    """``(True, None)`` for a root directory, ``(False, None)`` when it is gone, ``(None, errno name)``
    when it cannot be observed (permission and other errors are not a missing root)."""
    try:
        info = os.lstat(target_root)
    except (FileNotFoundError, NotADirectoryError):
        return False, None
    except OSError as exc:
        return None, errno.errorcode.get(exc.errno, type(exc).__name__)
    return stat.S_ISDIR(info.st_mode), None


def _target_row(row, home=None):
    kind = row.get('kind')
    # Only a live row whose root is an observable directory reads a branch and
    # cards: a missing root would otherwise read the branch of a repository above it.
    present, root_error = _root_state(row['targetRoot']) if row.get('status') == 'active' else (None, None)
    live = present is True
    return {'targetId': target_id(row['installId'], row['targetRoot'], kind), 'installId': row['installId'],
            'kind': kind, 'status': row.get('status'), 'reason': row.get('reason'), 'proof': row.get('proof'),
            'present': present, 'rootError': root_error,
            'displayPath': row['targetRoot'], 'projectRoot': row.get('projectRoot'),
            'branch': read_branch(row['targetRoot'], home) if live else 'unknown',
            'observedAt': row.get('observedAt'), 'missingSince': row.get('missingSince'),
            'cards': card_counts(row['targetRoot']) if live else None}


def overview(*, home=None, reconcile=False, now=None, max_installs=64, observe=None, view_states=None,
             probe=None, view_check=None):
    """OverviewResponse DTO matching ``ui/src/api/types.ts``.

    ``view_states`` (targetId: ``'preparing'``/``'ready'``) is the last explicit
    linked-worktree view probe and ``view_check`` its ``{total, known, unjudged}``;
    ``probe`` receives this request's probe candidates, ``(targetId,
    installId, targetRoot, storePath)`` of the active linked worktrees of
    installs with a ``view_preparing`` recall in the last 24 h. Only a
    candidate the last probe found preparing shows as ``view_preparing``.
    """
    snapshot = _registry(home, reconcile=reconcile)
    cleanup_status, cleanup_entries = _cleanup_snapshot(home)
    alerts, candidates = registry_alerts(snapshot) + view_check_alerts(view_check), []
    groups = {}
    for row in _rows(snapshot):
        group = groups.setdefault(row['installId'], {'installId': row['installId'], 'main': None, 'worktrees': []})
        target = _target_row(row, home)
        if row.get('kind') == 'main':
            group['main'] = target
        else:
            group['worktrees'].append(target)
    projects, installs, recent_errors = [], [], []
    for index, group in enumerate(sorted(groups.values(), key=lambda g: g['installId'])):
        main = group['main']
        if main is None:
            continue
        digest, pending, failure, proved_live, linted = None, 0, None, False, {}
        if main['status'] == 'active' and main['present'] and index < max_installs:
            proved_live = True
            decision, state_root, failure = _proof(main['displayPath'], group['installId'], worktree=False)
            if decision is not None and state_root is not None:
                if observe is not None:
                    observe(group['installId'], state_root)
                digest = install_digest(state_root, now=now, project_root=main['displayPath'])
                digest['_storePath'] = decision.get('storePath')
                pending_info = pending_cards(main['displayPath'])
                pending = pending_info['pending'] if isinstance(pending_info, dict) else 0
                try:
                    linted['wikiLint'] = lifecycle.lint_summary(main['displayPath'])
                except Exception:  # noqa: BLE001 - one project's lint value is unknown, the Overview still loads
                    linted['wikiLint'] = {'unavailable': True}
                alerts.extend(install_alerts(group['installId'], digest))
                for err in digest['_errors']:
                    recent_errors.append(_error_item(group['installId'], err))
        main_node = _node_view(main, digest=digest, pending=pending, failure=failure,
                               proved_live=proved_live)
        main_node.update(linted)
        project_root = main['projectRoot']
        key = (group['installId'], project_root) if isinstance(project_root, str) else None
        cleanup = _cleanup_view(cleanup_entries.get(key))
        if cleanup is not None:
            main_node['indexCleanup'] = cleanup
        elif 'pathLoss' in main_node and (cleanup_status == 'unavailable' or key in cleanup_entries):
            main_node['indexCleanup'] = {'state': 'unavailable'}
        wt_rows = sorted(group['worktrees'], key=lambda item: item['displayPath'])
        wt_nodes = [_node_view(wt, digest=digest, parent_id=main_node['targetId']) for wt in wt_rows]
        alerts.extend(worktree_views(group['installId'], digest, wt_nodes, view_states or {}, candidates))
        if 'pathLoss' in main_node or 'indexCleanup' in main_node:
            for node in wt_nodes:
                node['sharedIndex'] = True
        projects.append({'installId': group['installId'], 'main': main_node, 'worktrees': wt_nodes})
        installs.append({
            'installId': group['installId'],
            'projectName': main_node['name'],
            'recalls24h': digest['recalls24h'] if digest else 0,
            'p50Ms': digest['p50Ms'] if digest else None,
            'p95Ms': digest['p95Ms'] if digest else None,
            'slo': digest['slo'] if digest else 'no-data',
            'sloExceeded': digest.get('sloExceeded', []) if digest else [],
            'errors24h': digest['errors24h'] if digest else 0,
            'lastErrorAt': digest['lastErrorAt'] if digest else None,
        })
    recent_errors.sort(key=lambda item: item['ts'], reverse=True)
    if probe is not None:
        probe(candidates)
    return {
        'generatedAt': _now(now).isoformat(timespec='seconds'),
        'snapshot': _snapshot_meta(snapshot),
        'projects': projects,
        'installs': installs,
        'alerts': alerts,
        'recentErrors': recent_errors[:50],
    }


# ---------------------------------------------------------- install views


def _install(install_id, home):
    if not isinstance(install_id, str) or not INSTALL_ID.fullmatch(install_id):
        raise TargetError('install_id_invalid', 400)
    return resolve_target(install_id, home=home)


def install_summary(install_id, *, hours=None, home=None, now=None):
    from memvane.diagnostics import api as diagnostics
    target = _install(install_id, home)
    hours = _hours(hours)
    raw = _raw_events(target['stateRoot'])
    if raw is None:
        raise TargetError('events_unreadable', 503)
    now = _now(now)
    rows = diagnostics.query_events(raw, None, hours=hours, raw=True, now=now)
    return {'installId': install_id, 'hours': hours, 'routeState': target['routeState'],
            'slo': diagnostics.slo_lines(rows, hours, state_root=target['stateRoot'], now=now),
            'summary': diagnostics.summarize_events(rows, hours, now=now),
            'pending': pending_cards(target['targetRoot'])}


def _matches(row, outcome, host, worktree):
    if outcome and row.get('outcome') != outcome:
        return False
    if host and row.get('host') != host:
        return False
    if worktree is not None and (row.get('degraded') == 'worktree') != worktree:
        return False
    return True


def install_recalls(install_id, *, hours=None, limit=100, outcome=None, host=None, target=None,
                    home=None, now=None):
    """Prompt and edit recalls, newest first; ``target`` keeps one checkout of the install."""
    from memvane.diagnostics import api as diagnostics
    resolved = _install(install_id, home)
    hours = _hours(hours)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise TargetError('limit_invalid', 400) from None
    if not 0 < limit <= MAX_RECALLS:
        raise TargetError('limit_invalid', 400)
    worktree = None
    if target:
        parsed = parse_target_id(target)
        if parsed is None or parsed[0] != install_id:
            raise TargetError('target_id_invalid', 400)
        worktree = parsed[1] is not None
    raw = _raw_events(resolved['stateRoot'])
    if raw is None:
        raise TargetError('events_unreadable', 503)
    now = _now(now)
    rows = [row for row in diagnostics.query_events(raw, 'recalls', hours=hours, raw=True, now=now)
            + diagnostics.query_events(raw, None, hours=hours, event='recall.edit', raw=True, now=now)
            if _matches(row, outcome, host, worktree)]
    rows.sort(key=lambda row: str(row.get('ts') or ''), reverse=True)
    return {'installId': install_id, 'hours': hours, 'total': len(rows),
            'items': [_recall_item(install_id, row) for row in rows[:limit]]}


def install_errors(install_id, *, hours=None, details=False, home=None, now=None, limit=200):
    """Refusals and failures, newest first; ``details`` reassembles their diagnostics (explicit opt-in)."""
    from memvane.diagnostics import api as diagnostics
    resolved = _install(install_id, home)
    hours = _hours(hours)
    raw = _raw_events(resolved['stateRoot'])
    if raw is None:
        raise TargetError('events_unreadable', 503)
    now = _now(now)
    rows = diagnostics.query_events(raw, 'errors', hours=hours, raw=True, now=now)
    rows = sorted(rows, key=lambda row: str(row.get('ts') or ''), reverse=True)[:limit]
    items = []
    for row in rows:
        ident = row.get('diagnostic_id')
        detail = None
        if details:
            detail = (diagnostics.reassemble_diagnostic(raw, ident) if isinstance(ident, str)
                      else wake_deferral_detail(row) or writer_failure_detail(row))
        items.append(_error_item(install_id, row, detail=detail))
    return {'installId': install_id, 'hours': hours, 'details': bool(details), 'items': items}


def since_iso(hours, now=None):
    return (_now(now) - timedelta(hours=hours)).isoformat(timespec='seconds')
