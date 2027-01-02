"""Pure-stdlib host bundle inventory, marker verification, and fingerprint evidence.

Shared by learning (``host_inventory``) and wiki Stage C / trash mixed-version
gates so every caller judges the same official host records, directory
marketplaces, Hermes plugin folder, and ``memvane/settings/types.py`` bytes.

Accepted threat-model boundaries:
  1. Manual user replacement/restoration of host config or cache files
     (R14-C2) is outside the threat model. Official install/update/uninstall
     downgrades change ``bundle_fingerprint``.
  2. An older bundle installed after ``check_host_bundles`` returns
     (#285 ``default_enrollment.py:504`` residual race) is not judged by the
     prior check.
  3. ``mode='cached_exact'`` (R15-T1): the cache hit and the sealed
     fingerprint are bound by comparing the fingerprint and every used
     ``records_stamp`` before and after; an install that changes and restores
     the records between those two reads (ABA) is not seen.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

from memvane.kernel.bundle_paths import claude_install_root

_PLUGIN_ROOT = Path(__file__).resolve().parents[2]
HOST_FILES = tuple(sorted({str(path.relative_to(_PLUGIN_ROOT)) for pattern in
                           ('memvane/**/*.py', 'memvane/**/*.mjs', 'entry/*.py',
                            'hooks/run-hook', 'hooks/*.json',
                            '.claude-plugin/*.json', '.codex-plugin/*.json')
                           for path in _PLUGIN_ROOT.glob(pattern) if path.is_file()}))
_SAFE_SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
_CLI_ENV = ('PATH', 'LANG', 'LC_ALL', 'TMPDIR', 'USER', 'LOGNAME')
INVENTORY_SECONDS = 120
CACHE_SCHEMA = 'memvane-host-inventory-v1'
_MAX_CACHE_BYTES = 2 * 1024 * 1024
_EVIDENCE_LIMIT = 4 * 1024 * 1024
WIKI_DISCARD_TRASH_RE = re.compile(rb'^WIKI_DISCARD_TRASH_SUPPORT = ([0-9]+)$', re.M)


def _support_dir(account: Path) -> Path:
    parts = ('Library', 'Application Support') if sys.platform == 'darwin' else ('.local', 'share')
    return account.joinpath(*parts, 'memvane')


def _cache_path(account: Path, host: str, kind: str, project: Path | str) -> Path:
    key = hashlib.sha256((host + '\0' + kind + '\0' + str(project)).encode()).hexdigest()[:32]
    return _support_dir(account) / 'v1' / 'host-inventory' / (key + '.json')


def _owner_json(path: Path, reason: str):
    path = Path(path)
    info = path.stat()
    if (any(part.is_symlink() for part in (path, *path.parents))
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid() or info.st_nlink != 1):
        raise ValueError(reason)
    try:
        found = _read_regular(path, include_dev=True)
    except ValueError as exc:
        raise ValueError(reason) from exc
    if found is None or found[0] != _identity(info, include_dev=True):
        raise ValueError(reason)
    return json.loads(found[1])


def _same_host_files(left: Path, right: Path) -> bool:
    for name in HOST_FILES:
        a, b = Path(left) / name, Path(right) / name
        if (not a.is_file() or a.is_symlink() or not b.is_file() or b.is_symlink()
                or hashlib.sha256(a.read_bytes()).digest()
                != hashlib.sha256(b.read_bytes()).digest()):
            return False
    return True


def _claude_inventory(plugins: Path) -> dict:
    claude = _owner_json(plugins / 'installed_plugins.json', 'history_claude_inventory_unsafe')
    if not isinstance(claude, dict) or not isinstance(claude.get('plugins'), dict):
        raise ValueError('history_claude_inventory_unsafe')
    return claude


def _known_loader(plugins: Path):
    known: list = []

    def load():
        if not known:
            known.append(_owner_json(plugins / 'known_marketplaces.json',
                                     'history_claude_inventory_unsafe'))
        return known[0]
    return load


def _claude_install(plugins: Path, marketplace: str, item: dict) -> Path:
    try:
        return claude_install_root(item['installPath'], plugins, marketplace, item['version'])
    except (KeyError, ValueError) as exc:
        raise ValueError('history_claude_inventory_unsafe') from exc


def _same_install(plugins: Path, marketplace: str, left: dict, right: dict) -> bool:
    """Whether two rows name one install: a listing can predate a record another profile rewrote."""
    if left.get('installPath') == right.get('installPath'):
        return True
    try:
        return _claude_install(plugins, marketplace, left) == _claude_install(plugins, marketplace, right)
    except ValueError:
        return False


def _claude_load_root(plugins: Path, marketplace: str, item: dict, known) -> Path:
    install = _claude_install(plugins, marketplace, item)
    source = known()[marketplace]['source']
    if not isinstance(source, dict):
        raise ValueError('history_claude_marketplace_invalid')
    if source.get('source') != 'directory':
        return install
    base = Path(source['path'])
    if not base.is_absolute():
        raise ValueError('history_claude_marketplace_invalid')
    manifest = _owner_json(base / '.claude-plugin/marketplace.json',
                           'history_claude_marketplace_invalid')
    if not isinstance(manifest, dict) or not isinstance(manifest.get('plugins'), list):
        raise ValueError('history_claude_marketplace_invalid')
    entries = [row for row in manifest['plugins']
               if isinstance(row, dict) and row.get('name') == 'memvane']
    if len(entries) != 1 or entries[0].get('version') != item['version']:
        raise ValueError('history_claude_marketplace_changed')
    relative = entries[0].get('source')
    if (not isinstance(relative, str) or not relative.startswith('./')
            or '..' in Path(relative).parts):
        raise ValueError('history_claude_marketplace_invalid')
    load = base / relative
    if (any(part.is_symlink() for part in (load, *load.parents))
            or not load.is_dir()
            or base.resolve() not in load.resolve().parents
            or load.stat().st_uid != os.getuid()):
        raise ValueError('history_claude_marketplace_invalid')
    load = load.resolve()
    if not _same_host_files(load, install):
        raise ValueError('history_claude_cache_differs')
    return load


def claude_load_roots(account: Path) -> list[Path]:
    plugins = Path(account) / '.claude/plugins'
    claude = _claude_inventory(plugins)
    known = _known_loader(plugins)
    roots = []
    for key, values in claude['plugins'].items():
        if not key.startswith('memvane@'):
            continue
        marketplace = key.split('@', 1)[1]
        for item in values:
            roots.append(_claude_load_root(plugins, marketplace, item, known))
    return roots


def _safe_project_cli(argv: tuple[str, ...], project: Path):
    safe: list[str] = []
    for raw in os.environ.get('PATH', '').split(os.pathsep):
        if not raw or not Path(raw).is_absolute():
            continue
        try:
            directory = Path(raw).resolve(strict=True)
            info = directory.stat()
        except OSError:
            continue
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                or info.st_mode & 0o022 or directory == project
                or project in directory.parents):
            continue
        if str(directory) not in safe:
            safe.append(str(directory))
    path = os.pathsep.join(safe)
    found = shutil.which(argv[0], path=path) if path else None
    if found is None:
        raise ValueError('history_project_cli_unavailable')
    executable = Path(found).resolve(strict=True)
    info = executable.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid())
            or info.st_mode & 0o022 or executable == project
            or project in executable.parents):
        raise ValueError('history_project_cli_unsafe')
    return (str(executable), *argv[1:]), path


def _record_paths(host: str, account: Path, project: Path | None) -> list[Path]:
    if host == 'codex':
        codex = account / '.codex'
        paths = [codex / 'config.toml']
        if project is not None:
            paths.append(project / '.codex' / 'config.toml')
        cache = codex / 'plugins' / 'cache'
        try:
            markets = sorted(cache.iterdir()) if cache.is_dir() and not cache.is_symlink() else []
        except OSError:
            markets = []
        for market in markets:
            plugin = market / 'memvane'
            if plugin.is_dir() and not plugin.is_symlink():
                paths.append(plugin)
                paths.extend(sorted(plugin.iterdir()))
        return paths
    claude = account / '.claude'
    paths = [claude / 'settings.json', claude / 'settings.local.json',
             claude / 'plugins' / 'installed_plugins.json',
             claude / 'plugins' / 'known_marketplaces.json']
    if project is not None:
        paths += [project / '.claude' / 'settings.json', project / '.claude' / 'settings.local.json']
    return paths


def records_stamp(host: str, account: Path, project: Path | None, executable: str | Path) -> str:
    """Stat stamp of the CLI and its records; excludes ``st_dev`` (moves across macOS reboots)."""
    rows = []
    for path in (Path(executable), *_record_paths(host, account, project)):
        try:
            info = os.lstat(path)
            rows.append([str(path), info.st_ino, info.st_size, info.st_mtime_ns,
                         info.st_ctime_ns, info.st_mode])
        except FileNotFoundError:
            rows.append([str(path), None])
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def read_cache(account: Path, host: str, kind: str, project: Path | str) -> dict | None:
    """Read one ``host-inventory/*.json`` cache entry (0600, owned, nlink==1), or None."""
    path = _cache_path(account, host, kind, project)
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > _MAX_CACHE_BYTES):
            return None
        row = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if (not isinstance(row, dict) or row.get('schema') != CACHE_SCHEMA or row.get('host') != host
            or row.get('kind') != kind or row.get('project') != str(project) or not isinstance(row.get('stamp'), str)
            or not isinstance(row.get('executable'), str)
            or not isinstance(row.get('listing'), (dict, list))
            or type(row.get('recordedAt')) not in (int, float)):
        return None
    return row


def write_cache(account: Path, host: str, kind: str, project: Path | str, row: dict) -> None:
    """Best-effort atomic 0600 cache write (working-rules 3: miss only costs another CLI run)."""
    path = _cache_path(account, host, kind, project)
    try:
        os.makedirs(path.parent, mode=0o700, exist_ok=True)
        info = path.parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            return
        temporary = path.with_name('.%s.%d.tmp' % (path.name, os.getpid()))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w') as out:
                json.dump(row, out, sort_keys=True)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)
    except (OSError, ValueError, TypeError):
        pass


def _check_config_redirect(account: Path) -> None:
    for name, default in (('CLAUDE_CONFIG_DIR', account / '.claude'),
                          ('CODEX_HOME', account / '.codex')):
        value = os.environ.get(name)
        if value and Path(value) != default:
            raise ValueError('history_project_inventory_redirected')


def listing_command(argv: tuple[str, ...], account: Path, project: Path):
    """``(executable, run)`` of one official read-only ``plugin list --json`` as seen from ``project``."""
    _check_config_redirect(account)
    command, path = _safe_project_cli(argv, project)
    env = {key: os.environ[key] for key in _CLI_ENV if key in os.environ}
    env['PATH'] = path
    env.update(HOME=str(account), QMD_SANDBOX='1', PYTHONDONTWRITEBYTECODE='1')

    def run(timeout: int):
        listed = subprocess.run(command, cwd=str(project), env=env,
                                stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=timeout, check=False)
        if listed.returncode != 0 or len(listed.stdout) > 1024 * 1024:
            raise ValueError('history_project_inventory_unavailable')
        return json.loads(listed.stdout)
    return command[0], run


def _same_directory(raw, project, *, strict: bool = True) -> bool:
    try:
        return os.path.samestat(os.stat(raw), os.stat(project))
    except (OSError, TypeError, ValueError) as exc:
        if not strict:
            return False
        raise ValueError('history_project_claude_record_changed') from exc


def _claude_row_place(row, project: Path) -> str | None:
    ident = row.get('id', row.get('pluginId')) if isinstance(row, dict) else None
    if not isinstance(ident, str):
        raise ValueError('history_project_claude_invalid')
    if not ident.startswith('memvane@'):
        return None
    if type(row.get('enabled')) is not bool:
        raise ValueError('history_project_claude_invalid')
    if not row['enabled']:
        return None
    scope, recorded = row.get('scope'), row.get('projectPath')
    if recorded is None and scope in (None, 'user'):
        return 'enabled'
    if scope in ('project', 'local') and isinstance(recorded, str) and recorded:
        return 'enabled' if _same_directory(recorded, project) else 'foreign'
    raise ValueError('history_project_claude_invalid')


def _claude_check_row(row: dict) -> None:
    marketplace = row.get('id', row.get('pluginId')).split('@', 1)[1]
    if (not _SAFE_SEGMENT.fullmatch(marketplace) or not isinstance(row.get('version'), str)
            or not isinstance(row.get('installPath'), str)):
        raise ValueError('history_project_claude_invalid')


def _claude_foreign_recorded(plugins: Path, inventory: dict, other: dict) -> None:
    ident = other.get('id', other.get('pluginId'))
    items, marketplace = inventory.get(ident), ident.split('@', 1)[1]
    if not isinstance(items, list) or not any(
            isinstance(item, dict) and item.get('scope') == other.get('scope')
            and _same_install(plugins, marketplace, item, other)
            and isinstance(item.get('projectPath'), str)
            and _same_directory(item['projectPath'], other['projectPath'], strict=False)
            for item in items):
        raise ValueError('history_project_claude_record_changed')


def _claude_record(plugins: Path, inventory: dict, row: dict, project: Path) -> dict:
    ident = row.get('id', row.get('pluginId'))
    records, marketplace = inventory.get(ident), ident.split('@', 1)[1]
    if not isinstance(records, list):
        raise ValueError('history_project_claude_record_missing')
    matches = []
    for item in records:
        if (not isinstance(item, dict) or item.get('version') != row.get('version')
                or not _same_install(plugins, marketplace, item, row)
                or any(key in row and item.get(key) != row[key]
                       for key in ('scope', 'projectPath'))):
            continue
        recorded = item.get('projectPath')
        if recorded is not None and (not isinstance(recorded, str)
                                     or not _same_directory(recorded, project)):
            raise ValueError('history_project_claude_record_changed')
        matches.append(item)
    if len(matches) != 1:
        raise ValueError('history_project_claude_record_missing')
    return matches[0]


def claude_selected(value, account: Path, project: Path, *, single: bool) -> list[tuple]:
    if isinstance(value, dict):
        value = value.get('plugins', value.get('installed'))
    if not isinstance(value, list):
        raise ValueError('history_project_claude_invalid')
    places = [(_claude_row_place(row, project), row) for row in value]
    enabled = [row for place, row in places if place == 'enabled']
    foreign = [row for place, row in places if place == 'foreign']
    if single and len(enabled) != 1:
        raise ValueError('history_project_claude_ambiguous')
    for row in enabled:
        _claude_check_row(row)
    if not enabled and not foreign:
        return []
    plugins = account / '.claude/plugins'
    inventory = _claude_inventory(plugins)['plugins']
    for other in foreign:
        _claude_foreign_recorded(plugins, inventory, other)
    known = _known_loader(plugins)
    selected = []
    for row in enabled:
        marketplace = row.get('id', row.get('pluginId')).split('@', 1)[1]
        record = _claude_record(plugins, inventory, row, project)
        root = _claude_load_root(plugins, marketplace, record, known)
        selected.append((root, marketplace, record, known()[marketplace]))
    return selected


def _codex_enabled(row, single: bool) -> bool:
    if not isinstance(row, dict):
        raise ValueError('history_project_codex_invalid')
    if row.get('name') != 'memvane':
        return False
    if not single and type(row.get('installed')) is not bool:
        raise ValueError('history_project_codex_invalid')
    if row.get('installed') is not True:
        return False
    if type(row.get('enabled')) is not bool:
        raise ValueError('history_project_codex_invalid')
    return row['enabled']


def _codex_cache_root(row: dict, account: Path) -> Path:
    marketplace, version = row.get('marketplaceName'), row.get('version')
    if not all(isinstance(part, str) and _SAFE_SEGMENT.fullmatch(part)
               for part in (marketplace, version)):
        raise ValueError('history_project_codex_invalid')
    root = account / '.codex/plugins/cache' / marketplace / 'memvane' / version
    if not root.is_dir():
        raise ValueError('history_project_codex_record_missing')
    return root


def codex_selected(value, account: Path, project: Path, *, single: bool) -> list[tuple]:
    rows = value.get('installed') if isinstance(value, dict) else None
    if not isinstance(rows, list):
        raise ValueError('history_project_codex_invalid')
    enabled = [row for row in rows if _codex_enabled(row, single)]
    if single and len(enabled) != 1:
        raise ValueError('history_project_codex_ambiguous')
    return [(_codex_cache_root(row, account), row.get('marketplaceName'), row, row.get('marketplaceSource'))
            for row in enabled]


def select_host_bundles(host: str, value, account: Path, project: Path, *, single: bool) -> list[tuple]:
    return (claude_selected if host == 'claude' else codex_selected)(value, account, project, single=single)


def _host_records(host: str, account: Path, project: Path) -> bool:
    """Whether ``account`` or ``project`` holds any MemVane record of ``host`` (unreadable/symlink counts as yes)."""
    base = account / ('.' + host)
    records = ((base / 'plugins/installed_plugins.json', base / 'settings.json',
                project / '.claude/settings.json', project / '.claude/settings.local.json')
               if host == 'claude' else (base / 'config.toml', project / '.codex/config.toml'))
    try:
        if base.is_symlink():
            return True
        cache = base / 'plugins' / 'cache'
        if cache.is_symlink():
            return True
        if cache.is_dir() and any((market / 'memvane').exists() or (market / 'memvane').is_symlink()
                                  for market in cache.iterdir()):
            return True
        return any(path.is_symlink() or (path.exists() and 'memvane@' in path.read_text(encoding='utf-8', errors='replace'))
                   for path in records)
    except OSError:
        return True


def _directory_marketplaces(account: Path) -> list[str]:
    try:
        known = json.loads((account / '.claude/plugins/known_marketplaces.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    rows = known.values() if isinstance(known, dict) else ()
    return sorted({row['source']['path'] for row in rows
                   if isinstance(row, dict) and isinstance(row.get('source'), dict)
                   and row['source'].get('source') == 'directory' and isinstance(row['source'].get('path'), str)})


def _cache_markers(account: Path):
    for cache in (account / '.claude/plugins/cache', account / '.codex/plugins/cache'):
        if not cache.is_dir():
            continue
        for market in sorted(cache.iterdir()):
            plugin = market / 'memvane'
            if plugin.is_dir() and not plugin.is_symlink():
                yield from (version / 'memvane/settings/types.py' for version in sorted(plugin.iterdir()))
            else:
                yield plugin


def _identity(info, *, include_dev: bool = False):
    if include_dev:
        return info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    return info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns


def _read_regular(path: Path, *, include_dev: bool = False, limit: int = _EVIDENCE_LIMIT, read_fn=None):
    reader = os.read if read_fn is None else read_fn
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('evidence_unreadable')
        chunks, size = [], 0
        while size <= limit:
            chunk = reader(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size != info.st_size or _identity(os.fstat(fd), include_dev=include_dev) != _identity(info, include_dev=include_dev):
            raise ValueError('evidence_unreadable')
    finally:
        os.close(fd)
    return _identity(info, include_dev=include_dev), b''.join(chunks)


def bundle_evidence(path: Path, *, strict: bool, include_dev: bool = False,
                    limit: int = _EVIDENCE_LIMIT, read_fn=None):
    """Read file evidence (strict: raises ``bundle_settings_unreadable``; non-strict: falls back to lstat)."""
    if strict:
        try:
            return _read_regular(path, include_dev=include_dev, limit=limit, read_fn=read_fn)
        except (OSError, ValueError) as exc:
            raise ValueError('bundle_settings_unreadable') from exc
    try:
        return _read_regular(path, include_dev=include_dev, limit=limit, read_fn=read_fn)
    except (OSError, ValueError):
        pass
    try:
        return _identity(os.lstat(path), include_dev=include_dev), b''
    except (FileNotFoundError, NotADirectoryError):
        return None


def bundle_markers(roots, *, include_dev: bool = False) -> dict:
    """``{root: evidence}`` of each bundle root's ``memvane/settings/types.py`` read once."""
    try:
        return {str(root): bundle_evidence(Path(root) / 'memvane/settings/types.py',
                                           strict=True, include_dev=include_dev)
                for root in roots}
    except OSError as exc:
        raise ValueError('bundle_settings_unreadable') from exc


def bundle_fingerprint(project: Path | str, roots=(), markers=None, *, include_dev: bool = False) -> str:
    """Digest of installation records and bundle markers without spawning any CLI.

    ``include_dev=False`` (default) follows ``working-rules.md`` so macOS APFS
    reboot ``st_dev`` changes do not invalidate persisted fingerprints.
    """
    account, project_path = Path.home().resolve(), Path(project).resolve(strict=True)
    digest = hashlib.sha256()

    def evidence(path: Path, found) -> None:
        digest.update(str(path).encode() + b'\0')
        if found is None:
            digest.update(b'-')
            return
        digest.update(repr(found[0]).encode())
        digest.update(hashlib.sha256(found[1]).digest())

    def add(path: Path) -> None:
        evidence(path, bundle_evidence(path, strict=False, include_dev=include_dev))

    for path in (account / '.claude/plugins/installed_plugins.json', account / '.claude/settings.json',
                 account / '.claude/plugins/known_marketplaces.json', account / '.codex/config.toml',
                 project_path / '.claude/settings.json', project_path / '.claude/settings.local.json',
                 project_path / '.codex/config.toml'):
        add(path)
    for path in _cache_markers(account):
        add(path)
    for base in _directory_marketplaces(account):
        add(Path(base) / '.claude-plugin/marketplace.json')
    hermes = os.environ.get('HERMES_HOME') or str(account / '.hermes')
    add(Path(hermes) / 'plugins/memvane')
    add(Path(hermes) / 'plugins/memvane/memvane/settings/types.py')
    for root in sorted({str(root) for root in roots}):
        add(Path(root))
        types_path = Path(root) / 'memvane/settings/types.py'
        found = bundle_evidence(types_path, strict=False, include_dev=include_dev) if markers is None else markers[root]
        evidence(types_path, found)
    return digest.hexdigest()


def _fresh_and_cache_listing(host: str, account: Path, project: Path):
    """Run official ``plugin list --json`` (120s) and persist exact-stamp cache."""
    executable, run = listing_command((host, 'plugin', 'list', '--json'), account, project)
    stamp = records_stamp(host, account, project, executable)
    value = run(INVENTORY_SECONDS)
    if not isinstance(value, (dict, list)):
        raise ValueError('history_project_inventory_unavailable')
    if records_stamp(host, account, project, executable) == stamp:
        # 3번 기준: 캐시 쓰기 실패는 다음 호출에서 CLI 1회 재실행 비용뿐이고 판정 정확성에 영향 없음.
        write_cache(account, host, 'project', project, {
            'schema': CACHE_SCHEMA, 'host': host, 'kind': 'project', 'project': str(project),
            'executable': executable, 'stamp': stamp, 'recordedAt': time.time(), 'listing': value,
        })
    return value


def _hermes_bundle(account: Path) -> list[tuple[str, Path]]:
    hermes = os.environ.get('HERMES_HOME') or str(account / '.hermes')
    if not os.path.isabs(hermes):
        raise ValueError('host_bundles_unverified')
    plugin = Path(hermes) / 'plugins' / 'memvane'
    return [('hermes', plugin)] if os.path.lexists(plugin) else []


def installed_bundles(project: Path | str, *, lister=None, cache_on_fresh: bool = False,
                      skip_unrecorded: bool = False) -> list[tuple[str, Path]]:
    """``[(host, root)]`` for every MemVane bundle a host runs in ``project``."""
    account, project_path = Path.home().resolve(), Path(project).resolve(strict=True)
    _check_config_redirect(account)
    bundles: list[tuple[str, Path]] = []
    for host, select in (('claude', claude_selected), ('codex', codex_selected)):
        if skip_unrecorded and not _host_records(host, account, project_path):
            continue
        try:
            if lister is not None:
                value = lister((host, 'plugin', 'list', '--json'), account, project_path)
            elif cache_on_fresh:
                value = _fresh_and_cache_listing(host, account, project_path)
            else:
                value = listing_command((host, 'plugin', 'list', '--json'), account, project_path)[1](INVENTORY_SECONDS)
            rows = select(value, account, project_path, single=False)
        except ValueError as exc:
            if str(exc) == 'history_project_cli_unavailable' and not _host_records(host, account, project_path):
                continue
            raise ValueError('host_bundles_unverified') from exc
        except (OSError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
            raise ValueError('host_bundles_unverified') from exc
        bundles += [(host, Path(row[0])) for row in rows]
    bundles += _hermes_bundle(account)
    return bundles


class HostInventoryError(ValueError):
    """A refused host check; ``misses`` holds ``(host, stamp)`` cache misses, ``detail`` the cause."""

    def __init__(self, code: str, *, misses=(), detail: str | None = None):
        super().__init__(code)
        self.misses = tuple(misses)
        self.detail = detail


def _cached_exact_lister(misses: list, hits: list):
    """Lister that answers only from an exact ``(executable, records_stamp)`` cache row (no CLI)."""
    def lister(argv, account, project):
        executable, _run = listing_command(argv, account, project)
        stamp = records_stamp(argv[0], account, project, executable)
        row = read_cache(account, argv[0], 'project', project)
        if row is None or row['executable'] != executable or row['stamp'] != stamp:
            misses.append((argv[0], stamp))
            raise ValueError('inventory_refresh_required')
        hits.append((argv[0], executable, stamp))
        return row['listing']
    return lister


def _marker_supported(evidence, marker_re: re.Pattern, min_version: int) -> bool:
    found = None if evidence is None else marker_re.search(evidence[1])
    return found is not None and int(found.group(1)) >= min_version


def check_host_bundles(project: Path | str, marker_re: re.Pattern = WIKI_DISCARD_TRASH_RE, *,
                       min_version: int = 1, mode: str = 'fresh_and_cache',
                       prefix: str = 'wiki', include_dev: bool = False) -> tuple[tuple[Path, ...], str]:
    """Verify every installed host bundle in ``project`` declares ``marker_re >= min_version``.

    ``mode='fresh_and_cache'`` runs the official listing (120 s) and stores its
    exact-stamp cache row; ``mode='cached_exact'`` runs no CLI and accepts only
    a cache row whose ``executable`` and ``records_stamp`` match now.
    Returns ``(roots, fingerprint)`` or raises ``HostInventoryError`` with
    ``<prefix>_older_host_installed``, ``<prefix>_host_inventory_unavailable``,
    ``<prefix>_hosts_changed`` or (cached_exact) ``inventory_refresh_required``.
    """
    if mode not in ('fresh_and_cache', 'cached_exact'):
        raise ValueError(f'{prefix}_host_inventory_unavailable')
    misses: list = []
    hits: list = []
    lister = _cached_exact_lister(misses, hits) if mode == 'cached_exact' else None
    before = bundle_fingerprint(project, include_dev=include_dev)
    try:
        bundles = installed_bundles(project, lister=lister, cache_on_fresh=lister is None, skip_unrecorded=True)
        roots = tuple(root for _, root in bundles)
        markers = bundle_markers(roots, include_dev=include_dev)
    except (OSError, ValueError) as exc:
        if misses:
            raise HostInventoryError('inventory_refresh_required', misses=misses) from exc
        cause = exc.__cause__ if isinstance(exc.__cause__, ValueError) else exc
        raise HostInventoryError(f'{prefix}_host_inventory_unavailable', detail=str(cause)) from exc
    if any(not _marker_supported(markers[str(root)], marker_re, min_version) for _, root in bundles):
        raise HostInventoryError(f'{prefix}_older_host_installed')
    account, project_path = Path.home().resolve(), Path(project).resolve(strict=True)
    if bundle_fingerprint(project, include_dev=include_dev) != before or any(
            records_stamp(host, account, project_path, executable) != stamp for host, executable, stamp in hits):
        raise HostInventoryError(f'{prefix}_hosts_changed')
    # Residual race (accepted boundary, #285 default_enrollment.py:504): an older
    # bundle installed after this check is not judged by the prior check.
    return roots, bundle_fingerprint(project, roots, markers, include_dev=include_dev)


def refresh_host_bundles(project: Path | str, hosts: tuple[str, ...] = ('claude', 'codex')) -> list[dict]:
    """Refresh exact-stamp ``host-inventory/*.json`` entries for ``project`` outside HTTP requests.

    One ``{host, outcome, stamp}`` per recorded host: ``refreshed``, ``timeout``
    (the 120 s CLI bound) or ``unavailable``; ``stamp`` is the records stamp the
    attempt saw (None when the CLI path itself could not be resolved).
    """
    account, project_path = Path.home().resolve(), Path(project).resolve(strict=True)
    _check_config_redirect(account)
    outcomes: list[dict] = []
    for host in hosts:
        if not _host_records(host, account, project_path):
            continue
        try:
            executable = listing_command((host, 'plugin', 'list', '--json'), account, project_path)[0]
            stamp = records_stamp(host, account, project_path, executable)
        except (OSError, ValueError):
            outcomes.append({'host': host, 'outcome': 'unavailable', 'stamp': None})
            continue
        try:
            _fresh_and_cache_listing(host, account, project_path)
            outcome = 'refreshed'
        except subprocess.TimeoutExpired:
            outcome = 'timeout'
        except (OSError, ValueError):
            outcome = 'unavailable'
        outcomes.append({'host': host, 'outcome': outcome, 'stamp': stamp})
    return outcomes
