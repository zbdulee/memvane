"""Find the host plugin roots used by learning authorization.

Pure-stdlib host bundle inspection, markers, fingerprinting, and cache I/O live
in ``memvane.route.host_bundles`` (accessed via ``memvane.route.api``) so both
learning and wiki mixed-version gates share one implementation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from memvane.route import api as route_api

_PLUGIN_ROOT = Path(__file__).resolve().parents[3]
HOST_FILES = tuple(sorted({str(path.relative_to(_PLUGIN_ROOT)) for pattern in
                           ('memvane/**/*.py', 'memvane/**/*.mjs', 'entry/*.py',
                            'hooks/run-hook', 'hooks/*.json',
                            '.claude-plugin/*.json', '.codex-plugin/*.json')
                           for path in _PLUGIN_ROOT.glob(pattern) if path.is_file()}))

# A host CLI's ``plugin list --json`` can take about a minute (a bundled Codex
# refreshes its marketplaces first). Each listing is recorded per host, kind
# and project while the host's installation records keep their stat stamp, so
# the CLI runs only when they change. Selector maintenance (``refresh``) is the
# one caller that waits for a slow CLI (INVENTORY_SECONDS); after a failure it
# uses a listing recorded within STALE_SECONDS or defers
# (``host_inventory_unavailable``). Every other caller reads the record, or a
# record within STALE_SECONDS whose records moved, and runs the CLI with its
# earlier short bound only when nothing is recorded; a failure there keeps its
# earlier error. Every listing is still checked against the installation
# records by the selection that reads it.
INVENTORY_SECONDS = 120
PROJECT_LISTING_SECONDS = 10
STALE_SECONDS = 7 * 24 * 3600
CACHE_SCHEMA = 'memvane-host-inventory-v1'
_EVIDENCE_LIMIT = 4 * 1024 * 1024
# A failed run is not repeated for SETTLE_SECONDS while the records keep their
# stamp, so one pass waits for a slow CLI at most once per listing.
SETTLE_SECONDS = 600
_NOTES: list[tuple[str, str]] = []
_SETTLED: dict = {}
# Set by ``refresh``: this process is selector maintenance.
_MODE = {'maintenance': False, 'refreshing': False}


def _claude_load_roots(account):
    return route_api.claude_load_roots(Path(account))


def _discover_host_roots(account):
    """Use host installation records, not arbitrary cached plugin folders."""
    try:
        listed = subprocess.run(('codex', 'plugin', 'list', '--json'),
                                capture_output=True, text=True, timeout=10,
                                check=False)
        if listed.returncode != 0:
            raise ValueError('history_codex_inventory_unavailable')
        codex = json.loads(listed.stdout)
        entries = [item for item in codex['installed']
                   if item.get('name') == 'memvane'
                   and item.get('installed') is True
                   and item.get('enabled') is True]
        codex_roots = [account / '.codex/plugins/cache' / item['marketplaceName']
                       / 'memvane' / item['version'] for item in entries]
        claude_roots = _claude_load_roots(account)
    except (OSError, KeyError, TypeError, ValueError, AttributeError,
            subprocess.TimeoutExpired) as exc:
        raise ValueError('history_host_inventory_unavailable') from exc
    return {'codex': codex_roots, 'claude': claude_roots}


def _records_stamp(host, account, project, executable):
    return route_api.host_records_stamp(host, Path(account), None if project is None else Path(project), executable)


def _cache_path(account, host, kind, project):
    from .runtime_setup import learning_state_base
    key = hashlib.sha256((host + '\0' + kind + '\0' + str(project)).encode()).hexdigest()[:32]
    return learning_state_base(account) / 'host-inventory' / (key + '.json')


def _read_cache(account, host, kind, project):
    return route_api.read_host_cache(Path(account), host, kind, project)


def _write_cache(account, host, kind, project, row):
    # 3번 기준: 캐시 쓰기 실패는 다음 호출에서 CLI 재실행 비용뿐이고 판정 정확성에 영향 없음.
    route_api.write_host_cache(Path(account), host, kind, project, row)


def take_notes():
    """``(host, outcome)`` of listings refreshed, stale or unavailable since the last call."""
    notes = list(_NOTES)
    del _NOTES[:]
    return notes


def refresh(project, hosts=('claude', 'codex')):
    """Settle each host's listings before bounded preparation steps."""
    account, project = Path.home().resolve(), Path(project).resolve(strict=True)
    _MODE['maintenance'] = _MODE['refreshing'] = True
    try:
        for host in hosts:
            try:
                _project_listing((host, 'plugin', 'list', '--json'), account, project)
            except Exception:
                pass  # Recorded in the notes; the step that needs it reports it.
        if 'codex' in hosts:
            try:
                from .adapter_binding import _codex_installed
                _codex_installed(account, None)
            except Exception:
                pass
    finally:
        _MODE['refreshing'] = False
    return take_notes()


def _unavailable():
    if _MODE['maintenance']:
        from .selector_heal import HealDeferred
        return HealDeferred('host_inventory_unavailable')
    return ValueError('history_project_inventory_unavailable')


def recorded(host, kind, account, project, executable, run, *, short_seconds):
    """A host listing, from its record when the installation records allow."""
    key = (host, kind, str(account), str(project))
    stamp = _records_stamp(host, account, project, executable)
    settled = _SETTLED.get(key)
    if (not _MODE['refreshing'] and settled is not None and settled[1] == stamp
            and 0 <= time.monotonic() - settled[0] <= SETTLE_SECONDS):
        if settled[2] is None:
            raise _unavailable()
        return settled[2]
    cached = _read_cache(account, host, kind, project)
    if cached is not None and cached['executable'] != executable:
        cached = None
    if cached is not None and cached['stamp'] == stamp:
        return cached['listing']
    recent = cached is not None and 0 <= time.time() - cached['recordedAt'] <= STALE_SECONDS
    if recent and not _MODE['refreshing']:
        _NOTES.append((host, 'stale'))
        _SETTLED[key] = (time.monotonic(), stamp, cached['listing'])
        return cached['listing']
    try:
        value = run(INVENTORY_SECONDS if _MODE['refreshing'] else short_seconds)
        if not isinstance(value, (dict, list)):
            raise ValueError('history_project_inventory_unavailable')
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        if recent:
            _NOTES.append((host, 'stale'))
            _SETTLED[key] = (time.monotonic(), stamp, cached['listing'])
            return cached['listing']
        _NOTES.append((host, 'unavailable'))
        _SETTLED[key] = (time.monotonic(), stamp, None)
        if _MODE['maintenance']:
            raise _unavailable() from exc
        raise  # Outside maintenance a caller keeps its earlier error.
    if _records_stamp(host, account, project, executable) == stamp:
        _write_cache(account, host, kind, project, {
            'schema': CACHE_SCHEMA, 'host': host, 'kind': kind, 'project': str(project),
            'executable': executable, 'stamp': stamp, 'recordedAt': time.time(), 'listing': value})
    _NOTES.append((host, 'refreshed'))
    _SETTLED.pop(key, None)
    return value


def stale_project_listing(host, project):
    """Whether project selection is reading a cached list from other host records."""
    account, project = Path.home().resolve(), Path(project)
    cached = _read_cache(account, host, 'project', project)
    return (cached is not None and
            cached['stamp'] != _records_stamp(host, account, project, cached['executable']))


def _listing_command(argv, account, project):
    return route_api.host_listing_command(argv, Path(account), Path(project))


def _project_listing(argv, account, project):
    """One official read-only ``plugin list --json`` as seen from ``project``, from its record when current."""
    executable, run = _listing_command(argv, account, project)
    return recorded(Path(argv[0]).name, 'project', account, project, executable, run,
                    short_seconds=PROJECT_LISTING_SECONDS)


def _fresh_project_listing(argv, account, project):
    """The same listing run now: no recorded listing is read or written."""
    return _listing_command(argv, account, project)[1](INVENTORY_SECONDS)


def _same_directory(raw, project, *, strict=True):
    try:
        return os.path.samestat(os.stat(raw), os.stat(project))
    except (OSError, TypeError, ValueError) as exc:
        if not strict:
            return False
        raise ValueError('history_project_claude_record_changed') from exc


def _claude_selected(value, account, project, *, single):
    return route_api.select_host_bundles('claude', value, Path(account), Path(project), single=single)


def _codex_selected(value, account, project, *, single):
    return route_api.select_host_bundles('codex', value, Path(account), Path(project), single=single)


def _project_claude_selection(account, project):
    value = _project_listing(('claude', 'plugin', 'list', '--json'), account, project)
    return _claude_selected(value, account, project, single=True)[0]


def _project_claude_root(account, project):
    return _project_claude_selection(account, project)[0]


def _project_codex_selection(account, project):
    value = _project_listing(('codex', 'plugin', 'list', '--json'), account, project)
    return _codex_selected(value, account, project, single=True)[0]


def _project_codex_root(account, project):
    return _project_codex_selection(account, project)[0]


def _file_evidence(path):
    return route_api.bundle_evidence(Path(path), strict=True, include_dev=True,
                                     limit=_EVIDENCE_LIMIT, read_fn=os.read)


def _node_evidence(path):
    return route_api.bundle_evidence(Path(path), strict=False, include_dev=True,
                                     limit=_EVIDENCE_LIMIT, read_fn=os.read)


def bundle_markers(roots):
    return route_api.bundle_markers(roots, include_dev=True)


def bundle_fingerprint(project, roots=(), markers=None):
    return route_api.bundle_fingerprint(project, roots, markers, include_dev=True)


def installed_bundles(project):
    return route_api.installed_bundles(project, lister=_fresh_project_listing)


def _project_host_roots(account, project):
    account, project = Path(account), Path(project)
    try:
        return {'claude': [_project_claude_root(account, project)],
                'codex': [_project_codex_root(account, project)]}
    except (OSError, KeyError, TypeError, AttributeError,
            subprocess.TimeoutExpired) as exc:
        raise ValueError('history_project_inventory_unavailable') from exc
