"""Run the browser-triggered handover with two loopback servers and a fixture opener."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
import threading
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from memvane.ui import cli, lifecycle, local_client, platform_io, server
from memvane.ui.types import UI_HEADER
from tests.support.case import FixtureCase, scaled, wait_until
from tests.support.child_start import write_sitecustomize

ROOT = Path(__file__).resolve().parents[4]

# The child uses the normal launch code and session exchange. Record only whether
# the browser received a cookie, never the code or either server's secrets.
OPENER_FIXTURE = """
from contextlib import contextmanager
import json
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlsplit

from memvane.ui import lifecycle, platform_io, server
from tests.support.case import scaled, wait_until

platform_io.browser_blocker = lambda: None
mode = os.environ['UI_FIXTURE_OPEN_MODE']
files = Path(os.environ['UI_FIXTURE_OPEN_FILES'])
elapsed = 0.0

def expire_handoff():
    global elapsed
    elapsed = lifecycle.UPGRADE_WAIT_SECONDS + 1

def browser_request(address, method, path, headers, data=None):
    conn = HTTPConnection(address.hostname, address.port, timeout=scaled(25))
    try:
        conn.request(method, path, body=None if data is None else json.dumps(data), headers=headers)
        response = conn.getresponse()
        return response.status, response.getheader('Set-Cookie'), json.loads(response.read())
    except (HTTPException, OSError):
        return None, None, {}
    finally:
        conn.close()

def browser_open(url):
    if mode == 'browser_blocked':
        return False, 'open_failed'
    if mode == 'no_exchange':
        (files / 'opener-returned').touch()
        expire_handoff()
        return True, None
    if mode == 'before_exchange':
        os._exit(23)

    def exchange():
        address = urlsplit(url)
        data = {'code': parse_qs(address.fragment)['code'][0]}
        headers = {'X-MemVane-UI': '1', 'Host': address.netloc}
        if mode != 'wrong_browser':
            headers['Cookie'] = platform_io.read_private_json(files / 'cookie.json')['cookie']
            if mode == 'success':
                (files / 'opened').touch()
                wait_until((files / 'continue').exists)
        status, cookie, body = browser_request(address, 'POST', '/api/auth/exchange', headers, data)
        proof = body.get('upgradeProof')
        result = {'status': status, 'cookie': bool(cookie), 'proof': bool(proof), 'host': address.hostname}
        platform_io.write_private_json(files / (mode + '-result'), result)
        if mode == 'after_exchange':
            os._exit(23)
        if not proof:
            return
        confirmation = {'upgradeProof': proof}
        if mode == 'success':
            result['session_only'] = browser_request(address, 'GET', '/api/session', headers)[0]
            proof_only = {name: value for name, value in headers.items() if name != 'Cookie'}
            result['proof_only'] = browser_request(address, 'POST', '/api/auth/exchange', proof_only, confirmation)[0]
            result['unauthorized_other_api'] = browser_request(address, 'GET', '/api/overview', headers)[0]
        status, confirmation_cookie, _ = browser_request(address, 'POST', '/api/auth/exchange', headers, confirmation)
        result['confirmation'] = status
        result['confirmation_cookie'] = bool(confirmation_cookie)
        if status == 200:
            result['reconnect'] = browser_request(address, 'GET', '/api/session', headers)[0]
            result['replay'] = browser_request(address, 'POST', '/api/auth/exchange', headers, confirmation)[0]
        platform_io.write_private_json(files / (mode + '-confirmation'), result)

    threading.Thread(target=exchange, daemon=True).start()
    if mode in ('exchange_expired', 'wrong_browser', 'disconnected_exchange'):
        wait_until((files / (mode + '-result')).exists)
        expire_handoff()
    return True, None

def bad_url(port, **options):
    raise ValueError('fixture_url_unavailable')

platform_io.open_browser = browser_open
if mode == 'bad_url':
    server.page_url = bad_url
if mode in ('exchange_expired', 'wrong_browser', 'disconnected_exchange', 'no_exchange'):
    make_server = server.make_server

    def make_with_clock(**kwargs):
        return make_server(clock=lambda: time.monotonic() + elapsed, **kwargs)

    server.make_server = make_with_clock
if mode == 'exchange_expired':
    exchange = server.Handler._exchange

    def expire_exchange(handler):
        expire_handoff()
        return exchange(handler)

    server.Handler._exchange = expire_exchange
if mode in ('during_exchange', 'disconnected_exchange'):
    send_json = server.Handler._json

    def interrupt_exchange(handler, status, value, extra=()):
        if handler.path == '/api/auth/exchange':
            if mode == 'during_exchange':
                os._exit(23)
            handler.send_response(200)
            handler.send_header('Content-Type', 'application/json')
            handler.send_header('Content-Length', '32')
            handler.send_header('Connection', 'close')
            handler.end_headers()
            handler.wfile.write(b'{"ok":true,')
            handler.close_connection = True
            return None
        return send_json(handler, status, value, extra)

    server.Handler._json = interrupt_exchange
if mode == 'activation_failed':
    def crash_before_ready(app):
        os._exit(23)

    server._install_signal_handlers = crash_before_ready
if mode == 'publication_expiry':
    make_server = server.make_server
    await_publication = lifecycle._await_publication
    server_lock = platform_io.server_lock

    def clock():
        if (files / 'expire-publication').exists():
            expire_handoff()
        return time.monotonic() + elapsed

    def observe_wait(*args):
        try:
            return await_publication(*args)
        except lifecycle.LifecycleError:
            (files / 'withdrawn').touch()
            raise

    @contextmanager
    def observe_lock(path, **kwargs):
        try:
            with server_lock(path, **kwargs):
                yield
        except TimeoutError:
            (files / 'publication-lock-busy').touch()
            raise

    server.make_server = lambda **kwargs: make_server(clock=clock, **kwargs)
    lifecycle._await_publication = observe_wait
    platform_io.server_lock = observe_lock
"""


class UpgradeHandoverTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.mode = 'spawn_failed'
        self.children = []
        self.commands = []
        self.opener_files = self.tmp / 'opener'
        self.opener_files.mkdir()
        write_sitecustomize(self.opener_files, OPENER_FIXTURE)
        self.addCleanup(self.stop_children)
        self.httpd, self.app = server.make_server(home=self.home, read_only=True, upgrade_spawner=self.spawn,
                                                bundle_probe=lambda: {'root': str(ROOT), 'version': lifecycle.bundle_version()})
        self.app.bundle_version = '1.1.10'
        lifecycle.write_server(self.app.record(), self.home)
        self.listener = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.listener.start()
        self.addCleanup(self.stop_predecessor)
        response, headers, _ = self.request('POST', '/api/auth/exchange',
                                            {'code': self.app.codes.issue(60)})
        self.assertEqual(response, 200)
        self.cookie = headers['Set-Cookie'].split(';', 1)[0]
        platform_io.write_private_json(self.opener_files / 'cookie.json', {'cookie': self.cookie})

    def stop_predecessor(self):
        self.app.request_stop('user_stop')
        self.listener.join(scaled(10))
        self.httpd.server_close()

    def stop_children(self):
        record = lifecycle.read_server(self.home)
        if record is not None and any(child.pid == record['pid'] for child in self.children):
            lifecycle.request_shutdown(record, 'user_stop')
        for child in self.children:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=scaled(10))

    def request(self, method, url, body=None, *, cookie=None):
        headers = {'X-MemVane-UI': '1', 'Host': f'localhost:{self.app.port}'}
        if cookie is not None:
            headers['Cookie'] = cookie
        conn = HTTPConnection('localhost', self.app.port, timeout=scaled(25))
        try:
            conn.request(method, url, headers=headers, body=None if body is None else json.dumps(body))
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def click(self):
        status, _, body = self.request('POST', '/api/upgrade', {'tab': 'settings'}, cookie=self.cookie)
        return status, json.loads(body)

    def spawn(self, argv):
        self.commands.append(argv)
        if self.mode == 'spawn_failed':
            raise OSError('fixture spawn failure')
        command = argv
        if self.mode == 'startup_failed':
            command = [sys.executable, '-B', '-c', 'raise SystemExit(1)']
        env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(self.opener_files), str(ROOT))),
                   UI_FIXTURE_OPEN_FILES=str(self.opener_files), UI_FIXTURE_OPEN_MODE=self.mode)
        child = platform_io.start_detached(command, env=env)
        self.children.append(child)
        return child

    def test_exchange_expiration_cannot_publish_after_opener_and_lock_wait(self):
        original = lifecycle.read_server(self.home)
        self.mode = 'exchange_expired'
        release = threading.Event()
        lock_entered = threading.Event()
        real_lock = platform_io.server_lock

        @contextmanager
        def delayed_lock(path, **kwargs):
            lock_entered.set()
            self.assertTrue(release.wait(scaled(10)))
            with real_lock(path, **kwargs):
                yield

        with mock.patch('memvane.kernel.memvane_execution_guard.installed_plugin_root', return_value=True), \
                mock.patch.object(platform_io, 'browser_blocker', return_value=None), \
                mock.patch.object(platform_io, 'server_lock', side_effect=delayed_lock), \
                ThreadPoolExecutor(max_workers=1) as workers:
            upgrade = workers.submit(self.click)
            try:
                wait_until(lambda: lock_entered.is_set() or upgrade.done())
                self.assertEqual(lifecycle.read_server(self.home), original)
                self.assertEqual(self.request('GET', '/api/session', cookie=self.cookie)[0], 200)
            finally:
                release.set()
            self.assertEqual(upgrade.result(timeout=scaled(10))[0], 409)

        self.assertEqual(lifecycle.read_server(self.home), original)
        self.assertEqual(self.request('GET', '/api/session', cookie=self.cookie)[0], 200)
        self.assertFalse(self.app.stopping.is_set())
        self.assertFalse(lock_entered.is_set())
        result = platform_io.read_private_json(self.opener_files / 'exchange_expired-result')
        self.assertEqual((result['status'], result['cookie']), (503, False))

    def test_expired_lock_wait_keeps_browser_cookie_and_predecessor(self):
        original = lifecycle.read_server(self.home)
        self.mode = 'late_lock'
        now = [self.app.clock()]
        self.app.clock = lambda: now[0]
        waiting = threading.Event()
        release = threading.Event()
        real_lock = platform_io.server_lock

        @contextmanager
        def delayed_lock(path, **kwargs):
            waiting.set()
            self.assertTrue(release.wait(scaled(10)))
            with real_lock(path, **kwargs):
                yield

        with mock.patch('memvane.kernel.memvane_execution_guard.installed_plugin_root', return_value=True), \
                mock.patch.object(platform_io, 'browser_blocker', return_value=None), \
                mock.patch.object(platform_io, 'server_lock', side_effect=delayed_lock), \
                ThreadPoolExecutor(max_workers=1) as workers:
            upgrade = workers.submit(self.click)
            try:
                self.assertTrue(waiting.wait(scaled(10)))
                self.assertEqual(lifecycle.read_server(self.home), original)
                self.assertEqual(self.request('GET', '/api/session', cookie=self.cookie)[0], 200)
                now[0] += lifecycle.UPGRADE_WAIT_SECONDS + 1
            finally:
                release.set()
            self.assertEqual(upgrade.result(timeout=scaled(10))[0], 409)
        self.assertEqual(lifecycle.read_server(self.home), original)
        self.assertEqual(self.request('GET', '/api/session', cookie=self.cookie)[0], 200)
        self.assertFalse(self.app.stopping.is_set())
        self.assertIsNotNone(self.children[-1].poll())

    def _advance_candidate_deadline(self):
        (self.opener_files / 'expire-publication').touch()
        wait_until(lambda: any((self.opener_files / marker).exists()
                               for marker in ('withdrawn', 'publication-lock-busy')))

    def _assert_delayed_publication(self, boundary):
        original = lifecycle.read_server(self.home)
        self.mode = 'publication_expiry'
        probe = lifecycle.probe
        replace = os.replace
        primary_path = lifecycle.server_path(self.home)

        def probe_boundary(record, **kwargs):
            status = probe(record, **kwargs)
            if boundary == 'readiness' and status and status.get('upgradeReady'):
                self._advance_candidate_deadline()
            return status

        def replace_boundary(source, dest, **kwargs):
            if boundary == 'replace' and dest == primary_path:
                self._advance_candidate_deadline()
            return replace(source, dest, **kwargs)

        with mock.patch('memvane.kernel.memvane_execution_guard.installed_plugin_root', return_value=True), \
                mock.patch.object(platform_io, 'browser_blocker', return_value=None), \
                mock.patch.object(lifecycle, 'probe', side_effect=probe_boundary), \
                mock.patch.object(os, 'replace', side_effect=replace_boundary) as writes:
            self.assertEqual(self.click()[0], 200)
        self.assertFalse((self.opener_files / 'withdrawn').exists(), 'candidate withdrew during a locked publication')
        self.assertTrue((self.opener_files / 'publication-lock-busy').exists())
        self.assertEqual(sum(call.args[1] == primary_path for call in writes.call_args_list), 1)
        result = self.opener_files / 'publication_expiry-confirmation'
        wait_until(result.exists)
        browser = platform_io.read_private_json(result)
        self.assertEqual((browser['confirmation'], browser['confirmation_cookie'], browser['reconnect']), (200, False, 200))
        candidate, status = lifecycle.running(self.home)
        self.assertEqual(candidate['pid'], self.children[-1].pid)
        self.assertNotEqual(candidate['pid'], original['pid'])
        self.assertTrue(status['explicitReadOnly'])

    def test_candidate_expiry_after_readiness_response_honors_publication(self):
        self._assert_delayed_publication('readiness')

    def test_candidate_expiry_after_fsync_honors_the_single_replace(self):
        self._assert_delayed_publication('replace')

    def test_candidate_can_withdraw_after_ready_before_publication_lock(self):
        original = lifecycle.read_server(self.home)
        self.mode = 'publication_expiry'
        server_lock = platform_io.server_lock

        @contextmanager
        def expire_before_lock(path, **kwargs):
            self._advance_candidate_deadline()
            with server_lock(path, **kwargs):
                yield

        with mock.patch('memvane.kernel.memvane_execution_guard.installed_plugin_root', return_value=True), \
                mock.patch.object(platform_io, 'browser_blocker', return_value=None), \
                mock.patch.object(platform_io, 'server_lock', side_effect=expire_before_lock), \
                mock.patch.object(lifecycle, 'write_server', wraps=lifecycle.write_server) as write:
            self.assertEqual(self.click()[0], 409)
            write.assert_not_called()
        self.assertTrue((self.opener_files / 'withdrawn').exists())
        self.assertEqual(lifecycle.read_server(self.home), original)
        self.assertEqual(self.request('GET', '/api/session', cookie=self.cookie)[0], 200)
        self.assertFalse(self.app.stopping.is_set())

    def test_failures_keep_the_live_cookie_then_concurrent_retry_promotes_once(self):
        original = lifecycle.read_server(self.home)
        arrived = threading.Event()
        first_arrived = threading.Event()
        prepare = lifecycle.prepare_browser_upgrade

        def observe(app, body, **browser):
            if first_arrived.is_set():
                arrived.set()
            first_arrived.set()
            return prepare(app, body, **browser)

        with mock.patch('memvane.kernel.memvane_execution_guard.installed_plugin_root', return_value=True), \
                mock.patch.object(platform_io, 'browser_blocker', return_value=None):
            failure_modes = ('spawn_failed', 'startup_failed', 'bad_url', 'browser_blocked', 'no_exchange',
                             'wrong_browser', 'before_exchange', 'during_exchange', 'disconnected_exchange',
                             'after_exchange', 'exchange_expired', 'activation_failed')
            for mode in failure_modes:
                with self.subTest(mode=mode):
                    self.mode = mode
                    if mode == 'activation_failed':
                        with mock.patch.object(lifecycle, 'write_server', wraps=lifecycle.write_server) as write:
                            failure = self.click()
                        write.assert_not_called()
                    else:
                        failure = self.click()
                    self.assertEqual(failure, (409, {'error': 'ui_upgrade_handoff_failed',
                                                    'code': 'ui_upgrade_handoff_failed'}))
                    self.assertEqual(lifecycle.read_server(self.home), original)
                    self.assertEqual(self.request('GET', '/api/session', cookie=self.cookie)[0], 200)
                    self.assertFalse(self.app.stopping.is_set())
                    self.assertEqual(list(platform_io.ui_dir(self.home).glob('upgrade-*')), [])

            self.assertTrue((self.opener_files / 'opener-returned').exists())
            self.assertEqual(platform_io.read_private_json(self.opener_files / 'wrong_browser-result'),
                             {'status': 403, 'cookie': False, 'proof': False, 'host': 'localhost'})
            dropped = platform_io.read_private_json(self.opener_files / 'disconnected_exchange-result')
            self.assertEqual((dropped['status'], dropped['cookie'], dropped['proof']), (None, False, False))
            delivered = platform_io.read_private_json(self.opener_files / 'after_exchange-result')
            self.assertEqual((delivered['status'], delivered['cookie'], delivered['proof']), (200, False, True))
            expired = platform_io.read_private_json(self.opener_files / 'exchange_expired-result')
            self.assertEqual((expired['status'], expired['cookie'], expired['proof']), (503, False, False))
            self.mode = 'success'
            with ThreadPoolExecutor(max_workers=2) as workers, \
                    mock.patch.object(lifecycle, 'prepare_browser_upgrade', side_effect=observe):
                try:
                    first = workers.submit(self.click)
                    wait_until((self.opener_files / 'opened').exists)
                    second = workers.submit(self.click)
                    wait_until(arrived.is_set)
                    self.assertEqual(lifecycle.read_server(self.home), original)
                    self.assertEqual(self.request('GET', '/api/session', cookie=self.cookie)[0], 200)
                    (self.opener_files / 'continue').touch()
                    expected = (200, {'upgrading': True, 'targetVersion': lifecycle.bundle_version()})
                    self.assertEqual(first.result(timeout=scaled(25)), expected)
                    self.assertEqual(second.result(timeout=scaled(25)), expected)
                finally:
                    (self.opener_files / 'continue').touch()

        self.assertEqual(len(self.commands), len(failure_modes) + 1)
        self.assertEqual(self.commands[-1][-3:], ['--tab', 'settings', '--read-only'])
        self.assertNotIn(original['controlSecret'], self.commands[-1])
        self.assertNotIn(self.cookie, self.commands[-1])
        candidate, status = lifecycle.running(self.home)
        self.assertEqual(candidate['pid'], self.children[-1].pid)
        self.assertTrue(platform_io.is_ui_server(candidate['pid'], candidate['bundleRoot']))
        self.assertNotEqual(candidate['port'], original['port'])
        self.assertTrue(status['explicitReadOnly'])
        self.assertTrue(lifecycle._read_only_policy(self.home))
        result = self.opener_files / 'success-confirmation'
        wait_until(result.exists)
        self.assertEqual(platform_io.read_private_json(result), {
            'status': 200, 'cookie': False, 'proof': True, 'host': 'localhost',
            'session_only': 401, 'proof_only': 403, 'unauthorized_other_api': 401,
            'confirmation': 200, 'confirmation_cookie': False, 'reconnect': 200, 'replay': 401,
        })
        reopened = cli.open_dashboard(home=self.home, no_open=True)
        self.assertEqual(reopened['port'], candidate['port'])
        self.assertTrue(reopened['reused'])
        code = parse_qs(urlsplit(reopened['manualUrl']).fragment)['code'][0]
        status, headers, _ = local_client.request(candidate['port'], 'POST', '/api/auth/exchange',
                                                  headers={UI_HEADER: '1'}, body=json.dumps({'code': code}).encode())
        self.assertEqual(status, 200)
        self.assertIn('set-cookie', headers)
        self.assertTrue(self.app.stopping.is_set())
        self.assertEqual(list(platform_io.ui_dir(self.home).glob('upgrade-*')), [])
