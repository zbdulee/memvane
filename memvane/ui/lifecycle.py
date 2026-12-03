"""The per-user singleton dashboard server: ``server.json``, ``server.lock``, start, replace, stop.

One server runs per ``$HOME`` (``<state base>/ui``). ``ensure_server`` takes
``server.lock``, reuses a live server whose ``instanceNonce`` answers on the
control endpoint, and replaces it only for a strictly newer bundle version or
a running bundle that is gone or damaged (the resident bundle rule: an equal
or older 1.x host reuses the running server). A new server starts detached
(``python3 -B``, ``DEVNULL``, ``close_fds``, new session) and writes
``server.json`` itself once it is listening.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time

from memvane.kernel.memvane_version import version_key
from memvane.ui import auth, local_client, platform_io
from memvane.ui.types import (CODE_TTL_SECONDS, LOCK_FILE, SERVE_POLICY_FILE, SERVER_FILE,
                              SERVER_KEYS, SERVER_SCHEMA, TABS, TARGET_ID)

START_WAIT_SECONDS = 15.0
STOP_WAIT_SECONDS = 10.0
UPGRADE_WAIT_SECONDS = 20.0
PREDECESSOR_STOP_SECONDS = 3.0
_UPGRADE_DIR = re.compile(r'upgrade-([0-9a-f]{32})-[a-z0-9_]+')
_UPGRADE_BROWSER = 'browser.json'
_BROWSER_HOSTS = ('127.0.0.1', 'localhost')


class LifecycleError(RuntimeError):
    """The server could not be started, reached or stopped; the message is a fixed code."""


def bundle_root():
    return Path(__file__).resolve().parents[2]


def bundle_version(root=None):
    """The ``plugin.json`` version of a bundle root, or None when unreadable."""
    path = Path(root if root is not None else bundle_root()) / 'plugin.json'
    try:
        with open(path, 'rb') as handle:
            value = json.loads(handle.read(65536).decode('utf-8')).get('version')
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and version_key(value) is not None else None


def bundle_intact(root):
    """The bundle still holds its version, entry point and server module."""
    if not isinstance(root, str) or not os.path.isabs(root):
        return False
    base = Path(root)
    return (bundle_version(base) is not None and (base / 'entry' / 'run.py').is_file()
            and (base / 'memvane' / 'ui' / 'server.py').is_file())


def newer(candidate, running):
    """An equal version never replaces a server from another host cache."""
    left, right = version_key(candidate), version_key(running)
    return left is not None and (right is None or left > right)


def should_replace(candidate_version, server):
    return newer(candidate_version, server.get('bundleVersion')) or not bundle_intact(server.get('bundleRoot'))


def probe_installed_bundle(home=None):
    """``{'version', 'root', 'uninstalled'}`` of enabled host installs, or empty under test guards."""
    if (platform_io.fixture_live_home(home) or os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1'
            or os.environ.get('MEMVANE_TEST_RUNTIME_ROOT')):
        return {'version': None, 'root': None, 'uninstalled': False}
    from memvane.runtime import api as runtime
    ident = runtime.background_bundle()
    latest = ident.latest_background()
    return {
        'version': latest[0] if latest else None,
        'root': latest[1] if latest else None,
        'uninstalled': bool(ident.uninstalled()),
    }


def spawn_upgrade(new_root, *, app, browser, cwd=None, tab='overview', spawn=None):
    """Start a newer installed bundle and publish it only after browser handover."""
    from memvane.kernel.memvane_execution_guard import installed_plugin_root
    if not isinstance(new_root, str) or not installed_plugin_root(new_root) or not bundle_intact(new_root):
        raise LifecycleError('ui_upgrade_invalid')
    new_root = str(Path(new_root).resolve())
    predecessor = app.record()
    new_ver = bundle_version(new_root)
    if not newer(new_ver, predecessor['bundleVersion']):
        raise LifecycleError('ui_upgrade_invalid')
    root = platform_io.ui_dir(app.home).resolve()
    deadline = app.clock() + UPGRADE_WAIT_SECONDS
    attempt = None
    try:
        with app._lock:
            if app.stopping.is_set():
                raise LifecycleError('ui_upgrade_handoff_failed')
            staging = tempfile.TemporaryDirectory(prefix='upgrade-' + predecessor['instanceNonce'] + '-', dir=root)
            attempt = app._upgrade_attempt = (None, staging)
            stage = Path(staging.name)
            platform_io.write_private_json(stage / _UPGRADE_BROWSER, browser)
            argv = _upgrade_argv(new_root, stage, cwd, tab, app.read_only_flag)
            child = (spawn or platform_io.start_detached)(argv)
            attempt = app._upgrade_attempt = (child, staging)
        candidate = _wait_candidate(stage, child, new_root, new_ver, app, deadline)
        _publish_candidate(app, predecessor, candidate, attempt, deadline)
    except BaseException:
        with app._lock:
            if attempt is not None and app._upgrade_attempt is attempt:
                _discard_upgrade_attempt(app)
        raise
    return new_ver


def _upgrade_argv(root, stage, cwd, tab, read_only):
    args = ['ui', 'serve', '--upgrade-stage', stage, '--tab', tab if tab in TABS else 'overview']
    if isinstance(cwd, str) and os.path.isdir(cwd):
        args.extend(('--cwd', cwd))
    if read_only:
        args.append('--read-only')
    return platform_io.python_argv(Path(root) / 'entry' / 'run.py', *args)


def _wait_candidate(stage, child, root, version, app, deadline):
    while child.poll() is None and app.clock() < deadline:
        record = platform_io.read_private_json(stage / SERVER_FILE)
        if (valid_server(record) and record['pid'] == child.pid and record['bundleRoot'] == root
                and record['bundleVersion'] == version):
            return record
        time.sleep(0.05)
    raise LifecycleError('ui_upgrade_handoff_failed')


def _upgrade_remaining(app, deadline):
    remaining = deadline - app.clock()
    if remaining <= 0:
        raise LifecycleError('ui_upgrade_handoff_failed')
    return remaining


def _candidate_status(app, candidate, child, deadline):
    timeout = min(3.0, _upgrade_remaining(app, deadline))
    status = probe(candidate, timeout=timeout)
    _upgrade_remaining(app, deadline)
    if child.poll() is not None or status is None or status.get('stopping') is not False:
        raise LifecycleError('ui_upgrade_handoff_failed')
    if app.read_only_flag and not _explicit_read_only(status):
        raise LifecycleError('ui_upgrade_handoff_failed')
    return status


def _publish_candidate(app, predecessor, candidate, attempt, deadline):
    child, staging = attempt
    with platform_io.server_lock(lock_path(app.home), wait_seconds=_upgrade_remaining(app, deadline)):
        with app._lock:
            if app.stopping.is_set() or app._upgrade_attempt is not attempt or read_server(app.home) != predecessor:
                raise LifecycleError('ui_upgrade_handoff_failed')
            if _candidate_status(app, candidate, child, deadline).get('upgradeReady') is not True:
                raise LifecycleError('ui_upgrade_handoff_failed')
            staging.cleanup()
            if app.read_only_flag:
                record_serve_policy(app.home, True)
            _upgrade_remaining(app, deadline)
            write_server(candidate, app.home)
            app._upgrade_successor = (candidate['pid'], candidate['instanceNonce'])
            app._upgraded_version = candidate['bundleVersion']


def _discard_upgrade_attempt(app):
    if app._upgrade_attempt is not None:
        child, staging = app._upgrade_attempt
        if child is not None:
            _stop_candidate(child)
        staging.cleanup()
        app._upgrade_attempt = None


def _stop_candidate(child):
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=2)


def _clear_stopped_successor(app, successor):
    pid, nonce = successor
    # Publication orders server.lock before the app lock. Compare and clear after the child has exited.
    with platform_io.server_lock(lock_path(app.home)):
        clear_server(app.home, nonce, pid=pid)
    with app._lock:
        app._upgrade_successor = None


def stop_app(app, reason, reply=None):
    """Serialize shutdown and publication, and reap any candidate this stop owns."""
    with app._lock:
        if reason == 'user_stop' or app._upgraded_version is None:
            _discard_upgrade_attempt(app)
        successor = app._upgrade_successor if app._upgrade_attempt is None else None
        first_stop = not app.stopping.is_set()
        if first_stop:
            app.stop_reason = reason
            app.stopping.set()
    try:
        if successor is not None:
            _clear_stopped_successor(app, successor)
        if reply is not None:
            reply()
    finally:
        if first_stop:
            app.hub.drain(reason)
            if app.server is not None:
                threading.Thread(target=app.server.shutdown, daemon=True).start()


def retire_upgrade_predecessor(app):
    """A user stop on the new port also waits for its predecessor to retire."""
    predecessor = app._upgrade_predecessor
    if predecessor is None or not platform_io.pid_alive(predecessor['pid']):
        return True
    pid = predecessor['pid']
    # A stale PID can be reused after an ordinary handover and process exit.
    if not request_shutdown(predecessor, 'bundle_upgraded', timeout=1.0):
        if not platform_io.is_ui_server(pid, predecessor['bundleRoot']):
            return True
    return wait_gone(pid, PREDECESSOR_STOP_SECONDS)


def prepare_browser_upgrade(app, body, *, cookie, host):
    """Serialize handovers and return the already-promoted version on duplicate requests."""
    from memvane.ui import read_adapters
    with app._upgrade_lock:
        if app._upgraded_version is not None:
            return app._upgraded_version
        app._upgrade_requested = True
        info = app.probe_bundle()
        root = info.get('root')
        if not isinstance(root, str) or not newer(info.get('version'), app.bundle_version):
            raise LifecycleError('ui_already_latest')
        if platform_io.browser_blocker() is not None:
            raise LifecycleError('ui_upgrade_manual_required')
        target = body.get('targetId')
        cwd = None
        if isinstance(target, str) and TARGET_ID.fullmatch(target):
            try:
                cwd = read_adapters.resolve_target(target, home=app.home).get('targetRoot')
            except read_adapters.TargetError:
                pass
        browser = {'sessionDigest': auth.session_digest(cookie), 'host': host.split(':', 1)[0]}
        return spawn_upgrade(root, app=app, browser=browser, cwd=cwd, tab=body.get('tab'), spawn=app._upgrade_spawner)


def _upgrade_stage_path(directory, home):
    stage = Path(directory)
    match = _UPGRADE_DIR.fullmatch(stage.name)
    if match is None or stage.parent != platform_io.ui_dir(home).resolve():
        raise LifecycleError('ui_upgrade_invalid')
    info = stage.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LifecycleError('ui_upgrade_invalid')
    previous = read_server(home)
    if previous is None or previous['instanceNonce'] != match[1] or not newer(bundle_version(), previous['bundleVersion']):
        raise LifecycleError('ui_upgrade_invalid')
    return stage, previous


def _await_publication(app, record, handoff):
    predecessor_pid = app._upgrade_predecessor['pid']
    while not app.stopping.is_set():
        parent_alive = os.getppid() == predecessor_pid
        if read_server(app.home) == record:
            return
        if not parent_alive:
            # Reparenting precedes the read above, so the only publisher can no longer write.
            break
        if not handoff.remaining():
            try:
                with platform_io.server_lock(lock_path(app.home), wait_seconds=0):
                    if read_server(app.home) == record:
                        return
                    app.request_stop('user_stop')
                    break
            except TimeoutError:
                # A publisher already holding the lock may still commit the matching record.
                pass
        app.stopping.wait(0.05)
    raise LifecycleError('ui_upgrade_handoff_failed')


def _upgrade_browser(stage):
    browser = platform_io.read_private_json(stage / _UPGRADE_BROWSER)
    if (browser is None or browser.get('host') not in _BROWSER_HOSTS
            or not isinstance(browser.get('sessionDigest'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', browser['sessionDigest'])):
        raise LifecycleError('ui_upgrade_invalid')
    return browser


def _connect_candidate(app, opener, *, target, tab, host):
    from memvane.ui.server import page_url
    handoff = app.upgrade_activation
    url = page_url(app.port, code=app.codes.issue(CODE_TTL_SECONDS), target=target, tab=tab)
    url = url.replace('127.0.0.1:', host + ':', 1)
    opened, _reason = opener(url)
    if not opened or not handoff.ready.wait(handoff.remaining()) or not handoff.remaining():
        raise LifecycleError('ui_upgrade_handoff_failed')


def serve_upgrade(directory, *, target=None, tab='overview', read_only=False, home=None, opener):
    """Serve the candidate on a new port while the predecessor still owns server.json."""
    from memvane.ui import server
    stage, predecessor = _upgrade_stage_path(directory, home)
    if platform_io.browser_blocker() is not None:
        raise LifecycleError('ui_upgrade_manual_required')
    browser = _upgrade_browser(stage)
    httpd, app = server.make_server(home=home, read_only=read_only)
    handoff = auth.UpgradeHandoff(browser['sessionDigest'], clock=app.clock, seconds=UPGRADE_WAIT_SECONDS)
    app.upgrade_activation = handoff
    listener = threading.Thread(target=httpd.serve_forever, daemon=True)
    listener.start()

    def tick_when_published():
        handoff.published.wait()
        app.run_ticks()

    try:
        _connect_candidate(app, opener, target=target, tab=tab, host=browser['host'])
        server._install_signal_handlers(app)
        threading.Thread(target=tick_when_published, daemon=True).start()
        app._upgrade_predecessor = predecessor
        record = app.record()
        platform_io.write_private_json(stage / SERVER_FILE, record)
        _await_publication(app, record, handoff)
        app.upgrade_activation = None
        handoff.published.set()
        listener.join()
    finally:
        app.request_stop(app.stop_reason or 'user_stop')
        handoff.published.set()
        listener.join()
        httpd.server_close()
        clear_server(home, app.nonce)


def server_path(home=None, *, create=False):
    return platform_io.ui_dir(home, create=create) / SERVER_FILE


def lock_path(home=None):
    return platform_io.ui_dir(home, create=True) / LOCK_FILE


def _serve_policy_path(home):
    return platform_io.ui_dir(home) / SERVE_POLICY_FILE


def _read_only_policy(home):
    # A policy survives a drain without a live server record.
    return platform_io.read_private_json(_serve_policy_path(home)) is not None


def record_serve_policy(home, read_only):
    """Under server.lock, persist an explicit serve restriction or clear it on a foreground serve."""
    path = _serve_policy_path(home)
    if read_only:
        platform_io.write_private_json(path, {'readOnly': True})
    else:
        platform_io.remove_file(path)


def valid_server(value):
    if not isinstance(value, dict) or set(value) != set(SERVER_KEYS) or value['schema'] != SERVER_SCHEMA:
        return False
    port, pid = value['port'], value['pid']
    return (isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536
            and isinstance(pid, int) and not isinstance(pid, bool) and pid > 1
            and all(isinstance(value[key], str) and value[key]
                    for key in ('bundleRoot', 'bundleVersion', 'startedAt', 'instanceNonce', 'controlSecret')))


def read_server(home=None):
    """The recorded server, or None when absent, unsafe or malformed."""
    try:
        value = platform_io.read_private_json(server_path(home))
    except (FileNotFoundError, platform_io.UiStateRefused):
        return None
    return value if valid_server(value) else None


def write_server(record, home=None):
    if not valid_server(record):
        raise LifecycleError('ui_server_record_invalid')
    platform_io.write_private_json(server_path(home, create=True), record)


def clear_server(home=None, nonce=None, *, pid=None):
    """Remove ``server.json`` when it matches the supplied identity fields."""
    current = read_server(home)
    if nonce is not None and (current is None or current['instanceNonce'] != nonce):
        return False
    if pid is not None and (current is None or current['pid'] != pid):
        return False
    try:
        return platform_io.remove_file(server_path(home))
    except (FileNotFoundError, platform_io.UiStateRefused):
        return False


def probe(server, *, timeout=3.0):
    """The control status of a live recorded server whose nonce answers, or None."""
    if not valid_server(server) or not platform_io.pid_alive(server['pid']):
        return None
    try:
        status, value = local_client.control(server, 'GET', '/api/internal/status', timeout=timeout)
    except local_client.LocalClientError:
        return None
    if status != 200 or not isinstance(value, dict) or value.get('instanceNonce') != server['instanceNonce']:
        return None
    return value


def running(home=None):
    """``(server record, status)`` of the live server, or ``(None, None)``."""
    server = read_server(home)
    status = probe(server) if server is not None else None
    return (server, status) if status is not None else (None, None)


def wait_gone(pid, seconds):
    end = time.monotonic() + seconds
    while platform_io.pid_alive(pid):
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)
    return True


def request_shutdown(server, reason, *, timeout=5.0):
    try:
        status, _value = local_client.control(server, 'POST', '/api/internal/shutdown', {'reason': reason}, timeout=timeout)
    except local_client.LocalClientError:
        return False
    return status == 200


def _wait_started(home, previous_nonce, pid, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        server = read_server(home)
        if server is not None and server['instanceNonce'] != previous_nonce and server['pid'] == pid:
            status = probe(server)
            if status is not None:
                return server, status
        if not platform_io.pid_alive(pid):
            break
        time.sleep(0.05)
    raise LifecycleError('ui_server_start_failed')


def serve_argv(*, port=0, read_only=False):
    argv = platform_io.python_argv(bundle_root() / 'entry' / 'run.py', 'ui', 'serve', '--port', port, '--spawned')
    if read_only:
        argv.append('--read-only')
    return argv


def _retire_server(server, home):
    request_shutdown(server, 'bundle_upgraded')
    if not wait_gone(server['pid'], STOP_WAIT_SECONDS):
        if not platform_io.is_ui_server(server['pid'], server['bundleRoot']):
            raise LifecycleError('ui_server_replace_failed')
        platform_io.terminate(server['pid'])
        if not wait_gone(server['pid'], STOP_WAIT_SECONDS):
            raise LifecycleError('ui_server_replace_failed')
    clear_server(home, server['instanceNonce'])


def _explicit_read_only(status):
    return status.get('explicitReadOnly') is True or status.get('readOnlyReason') == 'cli_flag'


def ensure_server(home=None, *, port=0, read_only=False, spawn=None, wait_seconds=START_WAIT_SECONDS):
    """``{server, status, reused, replaced}``: a live server, started or replaced under ``server.lock``."""
    spawn = spawn or platform_io.spawn_detached
    candidate = bundle_version()
    if candidate is None:
        raise LifecycleError('ui_bundle_version_unreadable')
    with platform_io.server_lock(lock_path(home)):
        server, status = running(home)
        explicit = _explicit_read_only(status or {})
        read_only = read_only or explicit or _read_only_policy(home)
        if server is not None and not should_replace(candidate, server):
            if read_only and not explicit:
                raise LifecycleError('ui_server_read_only_conflict')
            if explicit:
                record_serve_policy(home, True)
            return {'server': server, 'status': status, 'reused': True, 'replaced': False}
        if read_only:
            record_serve_policy(home, True)
        replaced = server is not None
        if replaced:
            _retire_server(server, home)
        previous = read_server(home)
        pid = spawn(serve_argv(port=port, read_only=read_only))
        server, status = _wait_started(home, previous['instanceNonce'] if previous else None, pid, wait_seconds)
        return {'server': server, 'status': status, 'reused': False, 'replaced': replaced}


def stop_server(home=None, *, reason='user_stop'):
    """``{stopped, how}``: graceful shutdown, else a verified termination of the recorded process."""
    server = read_server(home)
    if server is None:
        return {'stopped': False, 'how': 'not_running'}
    if probe(server) is not None and request_shutdown(server, reason) and wait_gone(server['pid'], STOP_WAIT_SECONDS):
        clear_server(home, server['instanceNonce'])
        return {'stopped': True, 'how': 'shutdown'}
    if not platform_io.pid_alive(server['pid']):
        clear_server(home, server['instanceNonce'])
        return {'stopped': False, 'how': 'stale_record_removed'}
    if platform_io.is_ui_server(server['pid'], server['bundleRoot']) and platform_io.terminate(server['pid']):
        wait_gone(server['pid'], STOP_WAIT_SECONDS)
        clear_server(home, server['instanceNonce'])
        return {'stopped': True, 'how': 'terminated'}
    return {'stopped': False, 'how': 'unverified_process'}


def idle_due(*, active_clients, grace_active, idle_seconds, idle_minutes):
    """No stream, no reconnect grace, and no request for ``idle_minutes``."""
    return active_clients == 0 and not grace_active and idle_seconds >= idle_minutes * 60
