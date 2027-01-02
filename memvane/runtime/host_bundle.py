"""Find installed host bundles and detect replacement of this process's copy.

The host's installation records select candidates; a cache directory by itself
is never evidence of installation. Per-install journal and provider proof still
run in the selected worker before it accesses a project.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

from memvane.kernel.bundle_paths import claude_install_root, linked_plugins_home
from memvane.kernel.memvane_version import version_key

_RETIRE_CHECKS = {}
_BACKGROUND_INVENTORY = {'until': 0.0, 'root': None, 'failures': 0}
UNINSTALLED_GRACE_SECONDS = 300
HOST_LISTING_TIMEOUT_SECONDS = 120
INVENTORY_CACHE_SECONDS = 3600
INVENTORY_RETRY_SECONDS = 60
INVENTORY_RETRY_BACKOFF = (INVENTORY_RETRY_SECONDS, 300, INVENTORY_CACHE_SECONDS)

_SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')


def _identity(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError('bundle_symlink')
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


class BundleIdentity:
    def __init__(self, root):
        self.root = Path(root)
        self.paths = (self.root, self.root / 'plugin.json', self.root / 'entry' / 'run.py')
        try:
            self.nodes = tuple(_identity(path) for path in self.paths)
            self.version = version_key(_read_json(self.root / 'plugin.json', limit=65536).get('version'))
        except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
            self.nodes = None
            self.version = None

    def intact(self):
        try:
            return self.nodes is not None and self.nodes == tuple(_identity(path) for path in self.paths)
        except (OSError, ValueError):
            return False

    def entry(self, name, *args, python=None, isolated=False, background=False):
        return entry_argv(name, *args, python=python, isolated=isolated, background=background)

    def process_version_counts(self):
        return process_version_counts()

    def installed_version(self, *, host=None):
        """Highest version tuple for this hook's host, or all hosts when omitted; no CLI."""
        versions = [self.version] if self.intact() and self.version is not None else []
        if os.environ.get('QMD_SETUP_GUARD_FIXTURE') != '1':
            try:
                root = fast_installed(host=host) if host is not None else fast_installed()
                other = version_key(_read_json(root / 'plugin.json', limit=65536).get('version')) if root else None
                if other is not None:
                    versions.append(other)
            except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
                pass
        return max(versions) if versions else None

    def take_listing_failure(self):
        from memvane.runtime import host_inventory
        return host_inventory.take_failure()

    def preferred_background(self):
        return self.preferred(background=True)

    def latest_background(self):
        """``(version_str, bundle_root)`` of the newest enabled host install, or None."""
        if os.environ.get('MEMVANE_TEST_RUNTIME_ROOT') or os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1':
            return None
        root = background_installed()
        if root is None:
            return None
        try:
            version = _read_json(root / 'plugin.json', limit=65536).get('version')
        except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
            return None
        return (version, str(root)) if isinstance(version, str) and version else None

    def uninstalled(self):
        """No host has MemVane enabled, and has not for the grace: background processes end, no successor.

        An unreadable inventory never says so, and the grace outlasts the gap
        between a host removing one version and installing the next.
        """
        if os.environ.get('MEMVANE_TEST_RUNTIME_ROOT') or os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1':
            return False
        try:
            # An intact bundle outside the host roots this process resolves was not judged by that inventory.
            if self.intact() and not _under_host_root(self.root):
                return False
            absent = background_absent_seconds()
        except Exception:
            return False
        return absent is not None and absent >= UNINSTALLED_GRACE_SECONDS

    def preferred(self, *, background=False):
        """Equal-version host copies may share a resident; older ones may not."""
        if not self.intact():
            return False
        if os.environ.get('MEMVANE_TEST_RUNTIME_ROOT'):
            return True
        root = background_installed() if background else fast_installed()
        if root is None:
            return True  # An unreadable inventory does not revoke an intact resident.
        try:
            other = version_key(_read_json(root / 'plugin.json', limit=65536).get('version'))
            return self.version is not None and (other is None or
                (self.version == other if background else self.version >= other))
        except (OSError, ValueError, AttributeError, TypeError):
            return True  # A transient metadata read cannot revoke this intact bundle.


def _safe_node(path, *, directory):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or (not directory and info.st_nlink != 1)):
        raise ValueError('bundle_path_unsafe')
    return info


def _read_json(path, limit=1024 * 1024):
    info = _safe_node(path, directory=False)
    if info.st_size > limit:
        raise ValueError('bundle_metadata_too_large')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        chunks, remaining = [], limit + 1
        while remaining:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b''.join(chunks)
        after = os.fstat(fd)
        if (len(raw) > limit or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino)):
            raise ValueError('bundle_metadata_changed')
        return json.loads(raw.decode('utf8'))
    finally:
        os.close(fd)


def _listing_path(name):
    safe = []
    try:
        cwd = Path.cwd().resolve(strict=True)
    except OSError:
        cwd = Path('/')
    for raw in os.environ.get('PATH', '').split(os.pathsep):
        if not raw or not Path(raw).is_absolute():
            continue
        try:
            directory = Path(raw).resolve(strict=True)
            info = directory.stat()
        except OSError:
            continue
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                or info.st_mode & 0o022 or (cwd != Path('/') and (directory == cwd or cwd in directory.parents))):
            continue
        if str(directory) not in safe:
            safe.append(str(directory))
    safe_path = os.pathsep.join(safe)
    executable = shutil.which(name, path=safe_path) if safe_path else None
    if executable is None:
        raise FileNotFoundError(name)
    executable = Path(executable).resolve(strict=True)
    info = executable.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid())
            or info.st_mode & 0o022):
        raise ValueError('bundle_inventory_unsafe')
    return executable, safe_path


def _host_listing(name, home):
    executable, safe_path = _listing_path(name)
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'USER', 'LOGNAME', 'TMPDIR',
                                            'CODEX_HOME', 'CLAUDE_CONFIG_DIR')
           if key in os.environ}
    env.update(PATH=safe_path, HOME=str(home), QMD_SANDBOX='1', PYTHONDONTWRITEBYTECODE='1')
    try:
        child = subprocess.run([str(executable), 'plugin', 'list', '--json'], cwd='/', env=env,
                               stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=HOST_LISTING_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        _BACKGROUND_INVENTORY['timeout'] = True
        raise
    if child.returncode != 0 or len(child.stdout) > 1024 * 1024:
        raise ValueError('bundle_inventory_unavailable')
    return json.loads(child.stdout.decode('utf8'))


def _codex_inventory(home):
    try:
        return _host_listing('codex', home)
    except FileNotFoundError:
        return {'installed': []}


def _claude_listing(home):
    return _host_listing('claude', home)


def _candidate(base, marketplace, version, host):
    if not all(isinstance(part, str) and _SEGMENT.fullmatch(part) for part in (marketplace, version)):
        return None
    key = version_key(version)
    if key is None or key[0] != 1:
        return None
    try:
        base = base.resolve(strict=True)
        root = base / 'plugins' / 'cache' / marketplace / 'memvane' / version
        for path in (base, base / 'plugins', base / 'plugins' / 'cache', root.parent.parent, root.parent, root,
                     root / 'entry'):
            _safe_node(path, directory=True)
        _safe_node(root / 'entry' / 'run.py', directory=False)
        _safe_node(root / ('.' + host + '-plugin'), directory=True)
        for relative in ('plugin.json', 'package.json', '.' + host + '-plugin/plugin.json'):
            manifest = _read_json(root / relative, limit=65536)
            if manifest.get('name') != 'memvane' or manifest.get('version') != version:
                return None
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        return None
    return key, root


def _claude_recorded(item, row):
    """Whether a Claude record's ``installPath`` leads to the verified bundle ``item``."""
    try:
        return claude_install_root(row.get('installPath'), item[1].parents[3], item[1].parents[1].name,
                                   item[1].name) == item[1]
    except ValueError:
        return False


def _hermes_enabled(home):
    """Accept only an explicit, simple enabled entry in the owner config."""
    path = home / 'config.yaml'
    info = _safe_node(path, directory=False)
    if info.st_size > 1024 * 1024:
        raise ValueError('bundle_metadata_too_large')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        raw = os.read(fd, 1024 * 1024 + 1)
        after = os.fstat(fd)
        if (len(raw) != before.st_size or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino)):
            raise ValueError('bundle_metadata_changed')
    finally:
        os.close(fd)
    section, subsection, seen, enabled, disabled = False, None, set(), False, False
    for raw_line in raw.decode('utf8').splitlines():
        line = raw_line.split('#', 1)[0].rstrip()
        if not line:
            continue
        if not line[0].isspace():
            if line == 'plugins:':
                if section or 'plugins' in seen:
                    raise ValueError('bundle_metadata_invalid')
                seen.add('plugins'); section = True; subsection = None
            else:
                section = False; subsection = None
            continue
        if not section:
            continue
        match = re.fullmatch(r'  (enabled|disabled):\s*', line)
        if match:
            subsection = match.group(1)
            if subsection in seen:
                raise ValueError('bundle_metadata_invalid')
            seen.add(subsection)
            continue
        if line.startswith('  ') and not line.startswith('    '):
            subsection = None
            continue
        if subsection:
            item = re.fullmatch(r'    -\s*([A-Za-z0-9_-]+)\s*', line)
            if item is None:
                raise ValueError('bundle_metadata_invalid')
            if item.group(1) == 'memvane':
                if subsection == 'enabled': enabled = True
                else: disabled = True
    return enabled and not disabled


def _inventory(home=None):
    """``(enabled bundles, certain)``; ``(None, False)`` when a host record could not be read.

    ``certain`` is what "no host has MemVane enabled" may rest on. It is False
    whenever a record leaves room for an enabled bundle this listing did not
    show: Codex's own config enables MemVane but its listing named none (the
    ``codex`` executable is not on this process's PATH), or Claude lists
    MemVane installed but not enabled from ``/`` (a project or local scope
    enables it per project). Only a removed plugin is certainly off there.
    """
    home = Path.home() if home is None else Path(home)
    codex = Path(os.environ.get('CODEX_HOME') or home / '.codex')
    claude = Path(os.environ.get('CLAUDE_CONFIG_DIR') or home / '.claude')
    hermes_home = Path(os.environ.get('HERMES_HOME') or home / '.hermes')
    if not all(path.is_absolute() for path in (home, codex, claude, hermes_home)):
        return None, False
    found, certain = [], True
    try:
        inventory = _codex_inventory(home)
        rows = inventory['installed']
        if not isinstance(rows, list) or len(rows) > 128:
            raise ValueError('bundle_inventory_invalid')
        for row in rows:
            if (isinstance(row, dict) and row.get('name') == 'memvane'
                    and row.get('installed') is True and row.get('enabled') is True):
                item = _candidate(codex, row.get('marketplaceName'), row.get('version'), 'codex')
                if item:
                    found.append(item)
                else:
                    certain = False  # An enabled but unverified copy is not proof of removal.
        if not found:
            certain = certain and _codex_config_off(codex)
    except (OSError, ValueError, KeyError, TypeError, UnicodeError, subprocess.TimeoutExpired):
        return None, False
    try:
        inventory = _read_json(claude / 'plugins' / 'installed_plugins.json')
        plugins, installs = inventory['plugins'], linked_plugins_home(claude, home / '.claude')
        if not isinstance(plugins, dict) or len(plugins) > 128:
            raise ValueError('bundle_inventory_invalid')
        try:
            listing = _claude_listing(home)
        except FileNotFoundError as exc:
            raise ValueError('bundle_inventory_unavailable') from exc
        if isinstance(listing, dict):
            listing = listing.get('plugins', listing.get('installed'))
        if not isinstance(listing, list) or len(listing) > 128:
            raise ValueError('bundle_inventory_invalid')
        for row in listing:
            name = row.get('id', row.get('pluginId')) if isinstance(row, dict) else None
            if not isinstance(name, str) or not name.startswith('memvane@'):
                continue
            if type(row.get('enabled')) is not bool:
                raise ValueError('bundle_inventory_invalid')
            if not row['enabled']:
                certain = False  # Installed: a project may enable what this listing from ``/`` shows off.
                continue
            rows = plugins.get(name)
            if not isinstance(rows, list) or len(rows) > 128:
                raise ValueError('bundle_inventory_invalid')
            market = name[len('memvane@'):]
            matching = [item for item in rows if isinstance(item, dict)
                        and all(item.get(key) == row.get(key) for key in ('version', 'installPath'))
                        and all(key not in row or item.get(key) == row[key] for key in ('scope', 'projectPath'))]
            if len(matching) != 1 or not isinstance(row.get('installPath'), str):
                raise ValueError('bundle_inventory_changed')
            item = _candidate(installs, market, row.get('version'), 'claude')
            if item is None or not _claude_recorded(item, row):
                raise ValueError('bundle_inventory_changed')
            found.append(item)
    except FileNotFoundError:
        pass  # Claude is not installed.
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError, subprocess.TimeoutExpired):
        return None, False
    try:
        hermes = hermes_home.resolve(strict=True)
        if not _hermes_enabled(hermes):
            raise FileNotFoundError('hermes_plugin_not_enabled')
        root = hermes / 'plugins' / 'memvane'
        for path in (hermes, hermes / 'plugins', root, root / 'entry'):
            _safe_node(path, directory=True)
        _safe_node(root / 'entry' / 'run.py', directory=False)
        manifest = _read_json(root / 'plugin.json', limit=65536)
        key = version_key(manifest.get('version'))
        if manifest.get('name') == 'memvane' and key is not None and key[0] == 1:
            found.append((key, root))
    except FileNotFoundError:
        pass  # Hermes is not installed.
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        return None, False
    return found, certain


def _codex_config_off(codex):
    """Whether Codex's own config enables no MemVane plugin (no config: Codex is not set up)."""
    try:
        return not _codex_enabled_markets(codex)
    except FileNotFoundError:
        return True
    except (OSError, ValueError, TypeError, UnicodeError):
        return False


def latest_installed(*, home=None):
    found, readable = _inventory(home)
    _BACKGROUND_INVENTORY['readable'] = readable
    _BACKGROUND_INVENTORY['failed'] = found is None
    return max(found, key=lambda item: (item[0], str(item[1])))[1] if found else None


def _codex_enabled_markets(codex):
    """Read the bounded owner-controlled Codex plugin enablement tables."""
    path = codex / 'config.toml'
    info = _safe_node(path, directory=False)
    if info.st_size > 1024 * 1024:
        raise ValueError('bundle_metadata_too_large')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        raw = os.read(fd, 1024 * 1024 + 1)
        after = os.fstat(fd)
        if (len(raw) != before.st_size or len(raw) > 1024 * 1024 or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino)):
            raise ValueError('bundle_metadata_changed')
    finally:
        os.close(fd)
    markets, current, seen, enable_seen = [], None, set(), set()
    for line in raw.decode('utf8').splitlines():
        line = line.strip()
        if line.startswith('['):
            match = re.fullmatch(r'\[plugins\."memvane@([A-Za-z0-9][A-Za-z0-9._-]{0,127})"\]\s*(?:#.*)?', line)
            current = match.group(1) if match else None
            if current in seen:
                raise ValueError('bundle_metadata_invalid')
            if current:
                seen.add(current)
        elif current and re.match(r'enabled\s*=', line):
            if current in enable_seen:
                raise ValueError('bundle_metadata_invalid')
            enable_seen.add(current)
            if re.fullmatch(r'enabled\s*=\s*true\s*(?:#.*)?', line):
                markets.append(current)
            elif not re.fullmatch(r'enabled\s*=\s*false\s*(?:#.*)?', line):
                raise ValueError('bundle_metadata_invalid')
    return markets


def _inventory_unavailable(host):
    from memvane.diagnostics import api as diagnostics
    diagnostics.emit('runtime.bundle', outcome='unavailable', reason='host_inventory_unreadable', host=host)


def fast_installed(*, home=None, host=None):
    """Read bounded host records only; never launch a host CLI on a hook."""
    home = Path.home() if home is None else Path(home)
    codex = Path(os.environ.get('CODEX_HOME') or home / '.codex')
    claude = Path(os.environ.get('CLAUDE_CONFIG_DIR') or home / '.claude')
    found = []
    try:
        from memvane.kernel.bundle_paths import plugin_root
        own = plugin_root()
        for market in _codex_enabled_markets(codex):
            parent = codex / 'plugins' / 'cache' / market / 'memvane'
            _safe_node(parent, directory=True)
            if own.parent == parent:
                item = _candidate(codex, market, own.name, 'codex')
                if item is not None and item[1] == own and host in (None, 'codex'):
                    found.append(item)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        _inventory_unavailable('codex')
    try:
        plugins = _read_json(claude / 'plugins' / 'installed_plugins.json')['plugins']
        installs = linked_plugins_home(claude, home / '.claude')
        enabled = _read_json(claude / 'settings.json').get('enabledPlugins', {})
        if isinstance(plugins, dict) and isinstance(enabled, dict) and len(plugins) <= 128:
            for name, rows in plugins.items():
                if not isinstance(name, str) or not name.startswith('memvane@') or enabled.get(name) is not True:
                    continue
                if not isinstance(rows, list) or len(rows) > 128:
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    item = _candidate(installs, name[len('memvane@'):], row.get('version'), 'claude')
                    if item is not None and host in (None, 'claude') and _claude_recorded(item, row):
                        found.append(item)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        _inventory_unavailable('claude')
    return max(found, key=lambda item: (item[0], str(item[1])))[1] if found else None


def _valid_root(root):
    if root is None:
        return True
    try:
        path = Path(root)
        if not path.is_absolute() or path.resolve(strict=True) != path or not _under_host_root(path):
            return False
        _safe_node(path, directory=True)
        _safe_node(path / 'entry', directory=True)
        _safe_node(path / 'entry' / 'run.py', directory=False)
        manifest = _read_json(path / 'plugin.json', limit=65536)
        version = manifest.get('version')
        if path.name != version:
            hermes = Path(os.environ.get('HERMES_HOME') or Path.home() / '.hermes')
            if path != hermes.resolve() / 'plugins' / 'memvane':
                return False
        key = version_key(version)
        return bool(manifest.get('name') == 'memvane' and key and key[0] == 1)
    except (OSError, RuntimeError, ValueError, AttributeError, TypeError):
        return False


def _list_background(attempt):
    started = time.monotonic()
    cache = _BACKGROUND_INVENTORY
    cache.update(readable=False, failed=False, timeout=False)
    try:
        root = latest_installed()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, UnicodeError, subprocess.TimeoutExpired) as exc:
        root = None
        cache.update(failed=True, timeout=isinstance(exc, subprocess.TimeoutExpired))
    failure = None
    ttl = INVENTORY_CACHE_SECONDS
    if cache['failed']:
        failure = 'host_listing_timeout' if cache['timeout'] else 'host_listing_failed'
        ttl = INVENTORY_RETRY_BACKOFF[min(attempt, len(INVENTORY_RETRY_BACKOFF))-1]
    now = time.time()
    return dict(at=now, until=now+ttl, root=str(root) if root else None, certain=cache['readable'],
                failure=failure, failures=attempt if failure else 0, reported=False,
                ms=round((time.monotonic()-started)*1000))


def background_installed():
    """A shared success can stay in memory. Recheck unknown answers for a completed listing."""
    cache = _BACKGROUND_INVENTORY
    from memvane.runtime import host_inventory
    shared = host_inventory.shared()
    stamp = host_inventory.key_for(_inventory_stamp())
    same = stamp == cache.get('stamp') and shared == cache.get('shared')
    now = time.time() if shared else time.monotonic()
    if same and 0 < cache['until'] - now <= 3900 and (not shared or _valid_root(cache['root'])):
        return cache['root']
    row, local = host_inventory.lookup(stamp, _valid_root, _list_background) if shared else (None, True)
    if local and row is None:
        row = _list_background(1 + (cache.get('failures', 0) if same else 0))
    previous = cache.get('absentSince') if same else None
    if row is None:
        cache.update(root=None, until=0, absentSince=previous)
        return None
    root = Path(row['root']) if row['root'] else None
    since = None
    if not root and row['certain']:
        since = previous if previous is not None else time.monotonic()
    until = row['until'] if shared else time.monotonic() + (row['until'] - row['at'])
    cache.update(root=root, stamp=stamp, shared=shared, absentSince=since, failures=row['failures'],
                 until=0 if not local and row['failure'] else until)
    return root


def _under_host_root(root):
    home = Path.home()
    bases = (Path(os.environ.get('CODEX_HOME') or home / '.codex') / 'plugins' / 'cache',
             Path(os.environ.get('CLAUDE_CONFIG_DIR') or home / '.claude') / 'plugins' / 'cache',
             Path(os.environ.get('HERMES_HOME') or home / '.hermes') / 'plugins')
    root = Path(root).resolve()
    return any(base.resolve() in root.parents for base in bases)


def background_absent_seconds():
    """How long every readable host record has enabled no MemVane bundle; None while one may be installed."""
    background_installed()
    # Contention retains the first observation but cannot confirm absence.
    if not _BACKGROUND_INVENTORY['until']:
        return None
    since = _BACKGROUND_INVENTORY.get('absentSince')
    return None if since is None else time.monotonic() - since


def _inventory_stamp():
    home = Path.home()
    codex = Path(os.environ.get('CODEX_HOME') or home / '.codex')
    claude = Path(os.environ.get('CLAUDE_CONFIG_DIR') or home / '.claude')
    hermes = Path(os.environ.get('HERMES_HOME') or home / '.hermes')
    paths = [codex / 'config.toml', claude / 'settings.json',
             claude / 'plugins' / 'installed_plugins.json',
             hermes / 'config.yaml', hermes / 'plugins' / 'memvane' / 'plugin.json']
    try:
        paths.extend(codex / 'plugins' / 'cache' / market / 'memvane'
                     for market in _codex_enabled_markets(codex))
    except (OSError, ValueError, TypeError, UnicodeError):
        pass
    result = []
    for name in ('codex', 'claude'):
        try:
            paths.append(_listing_path(name)[0])
        except (OSError, RuntimeError, ValueError):
            result.append((name, None))
    for path in paths:
        try:
            target = path.resolve(strict=True)
            result.append((str(path), str(target), _identity(target)[1:]))
        except (OSError, RuntimeError, ValueError):
            result.append((str(path), None))
    return tuple(result)


def entry_argv(name, *args, python=None, isolated=False, background=False):
    """Spawn from the newest known bundle, without host CLI calls on hooks."""
    from memvane.kernel.bundle_paths import plugin_root
    own = plugin_root()
    root = (None if os.environ.get('MEMVANE_TEST_RUNTIME_ROOT') else
            background_installed() if background else fast_installed())
    if root is not None:
        own_identity = BundleIdentity(own)
        other = BundleIdentity(root)
        if not background and own_identity.intact() and (other.version is None or
                (own_identity.version is not None and own_identity.version >= other.version)):
            root = own
    else:
        root = own
        try:
            from memvane.diagnostics import api as diagnostics
            diagnostics.emit('runtime.bundle', outcome='fallback', reason='inventory_unavailable')
        except Exception:
            pass
    if not BundleIdentity(root).intact():
        raise ValueError('installed_bundle_unavailable')
    return [python or sys.executable, *(['-I'] if isolated else []), '-B',
            str(root / 'entry' / 'run.py'), name, *args]


def _process_rows(pid=None):
    """Bounded process metadata; the start time guards against PID reuse."""
    args = ['/bin/ps', '-p', str(pid)] if pid is not None else ['/bin/ps', '-ax']
    result = subprocess.run([*args, '-o', 'pid=,uid=,lstart=,command='],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3, check=False)
    if result.returncode or len(result.stdout) > 2_000_000:
        return []
    rows = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 7)
        if len(parts) != 8:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), ' '.join(parts[2:7]), parts[7]))
        except ValueError:
            continue
    return rows


def _claude_home():
    """The Claude folder that holds the installs of this process's configuration."""
    account = Path.home() / '.claude'
    return linked_plugins_home(os.environ.get('CLAUDE_CONFIG_DIR') or account, account)


def process_version_counts():
    """Best-effort same-user process counts; no process state is modified."""
    import shlex
    try:
        result = subprocess.run(['/bin/ps', '-ax', '-o', 'uid=,command='], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=3, check=False)
        if result.returncode or len(result.stdout) > 2_000_000:
            return {'status': 'unavailable', 'versions': {}}
    except (OSError, subprocess.TimeoutExpired):
        return {'status': 'unavailable', 'versions': {}}
    counts = {}
    bases = [Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex'),
             _claude_home()]
    hermes = Path(os.environ.get('HERMES_HOME') or Path.home()/'.hermes') / 'plugins' / 'memvane'
    for line in result.stdout.splitlines():
        try:
            uid, command = line.strip().split(None, 1)
            if int(uid) != os.getuid():
                continue
            argv = shlex.split(command)
            for index, value in enumerate(argv):
                path = Path(value)
                if path.name == 'run.py' and path.parent.name == 'entry':
                    if index + 1 >= len(argv) or argv[index + 1] not in ('runtime-work', 'runtime-monitor', 'resident-service'):
                        continue
                    root = path.parent.parent
                elif path.name == 'laya_local_embed_worker.mjs' and len(path.parents) >= 4:
                    root = path.parents[3]
                else:
                    continue
                if not path.is_absolute() or not (root == hermes or any(
                        len(root.parts) == len(base.parts) + 5 and root.parts[:len(base.parts)] == base.parts
                        and root.parts[len(base.parts):len(base.parts)+2] == ('plugins', 'cache')
                        and root.parts[-2] == 'memvane' for base in bases)):
                    continue
                _safe_node(root, directory=True)
                manifest = _read_json(root / 'plugin.json', limit=65536)
                version = manifest.get('version')
                if manifest.get('name') == 'memvane' and version_key(version) is not None:
                    counts[version] = counts.get(version, 0) + 1
                break
        except (OSError, ValueError, AttributeError, TypeError, UnicodeError):
            continue
    return {'status': 'inspected', 'versions': counts}


def _holds_path(pid, fd, expected):
    """Prove the process has the named lock file open before signalling it."""
    try:
        target = expected.stat()
        proc_fd = Path('/proc') / str(pid) / 'fd' / str(fd)
        if proc_fd.exists():
            observed = proc_fd.stat()
            return (observed.st_dev, observed.st_ino) == (target.st_dev, target.st_ino)
        child = subprocess.run(['/usr/sbin/lsof', '-n', '-a', '-p', str(pid), '-d', str(fd), '-Fn'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3, check=False)
        if child.returncode or len(child.stdout) > 65536:
            return False
        return any(line == 'n' + str(expected) for line in child.stdout.splitlines())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def _old_helper(row, queue_root, current):
    import shlex
    pid, uid, _started, command = row
    if uid != os.getuid() or pid == os.getpid():
        return None
    try:
        args = shlex.split(command)
        if not args or not Path(args.pop(0)).name.lower().startswith('python'):
            return None
        while args and args[0] in ('-B', '-I'):
            args.pop(0)
        entry = Path(args.pop(0))
        if not entry.is_absolute() or entry.name != 'run.py' or entry.parent.name != 'entry':
            return None
        old = entry.parent.parent
        roots = [(_claude_home(), 'claude'),
                 (Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex'), 'codex')]
        proven = False
        for base, host in roots:
            try:
                relative = old.relative_to(base)
                parts = relative.parts
                if len(parts) != 5 or parts[:2] != ('plugins', 'cache') or parts[3] != 'memvane':
                    continue
                candidate = _candidate(base, parts[2], parts[4], host)
                if candidate is not None and candidate[1] == old and getattr(current, 'version', None) is not None and candidate[0] < current.version:
                    proven = True
            except (ValueError, OSError):
                continue
        if not proven:
            return None
        if len(args) == 3 and args[:2] == ['runtime-work', 'timer'] and args[2].isdigit():
            return int(args[2]), queue_root / 'runtime-wake-timer.lock'
        if (len(args) == 4 and args[0] == 'runtime-monitor' and Path(args[1]) == queue_root
                and args[2].isdigit() and args[3].isdigit()):
            return int(args[2]), queue_root / 'runtime-monitor.lock'
    except (ValueError, IndexError, TypeError):
        pass
    return None


def retire_old_helpers(queue_root, current, *, background=False):
    """Ask only proved older timer/monitor owners to exit; never signal workers."""
    import signal
    queue_root = Path(queue_root)
    preferred = getattr(current, 'preferred', None)
    if not current.intact() or not callable(preferred) or not preferred(background=background):
        return 0
    try:
        chosen = background_installed() if background else fast_installed()
        if chosen is None:
            return 0
        newest = version_key(_read_json(chosen / 'plugin.json', limit=65536).get('version'))
        if newest is None or getattr(current, 'version', None) is None or current.version != newest:
            return 0
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        return 0
    key = (str(queue_root), getattr(current, 'version', None))
    now = time.monotonic()
    if now - _RETIRE_CHECKS.get(key, -60) < 30:
        return 0
    _RETIRE_CHECKS.clear()
    _RETIRE_CHECKS[key] = now
    try:
        rows = _process_rows()
    except (OSError, subprocess.TimeoutExpired):
        return 0
    stopped = 0
    for row in rows:
        target = _old_helper(row, queue_root, current)
        if target is None or not _holds_path(row[0], *target):
            continue
        try:
            if _process_rows(row[0]) != [row] or not _holds_path(row[0], *target):
                continue
            os.kill(row[0], signal.SIGTERM)
            stopped += target[1].name == 'runtime-wake-timer.lock'
        except (OSError, subprocess.TimeoutExpired):
            continue
    return stopped
