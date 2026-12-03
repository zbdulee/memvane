"""Run the browser-triggered handover with two loopback servers and a fixture opener."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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

ROOT = Path(__file__).resolve().parents[4]

# The child uses the normal launch code and session exchange. Record only whether
# the browser received a cookie, never the code or either server's secrets.
OPENER_FIXTURE = """
import json
from http.client import HTTPConnection
import os
from pathlib import Path
import threading
from urllib.parse import parse_qs, urlsplit

from memvane.ui import lifecycle, platform_io, server
from tests.support.case import scaled, wait_until

platform_io.browser_blocker = lambda: None
mode = os.environ['UI_FIXTURE_OPEN_MODE']
files = Path(os.environ['UI_FIXTURE_OPEN_FILES'])

def browser_open(url):
    if mode == 'browser_blocked':
        return False, 'open_failed'
    if mode == 'no_exchange':
        lifecycle.UPGRADE_WAIT_SECONDS = 0.1
        (files / 'opener-returned').touch()
        return True, None

    def exchange():
        address = urlsplit(url)
        data = {'code': parse_qs(address.fragment)['code'][0]}
        headers = {'X-MemVane-UI': '1', 'Host': address.netloc}
        if mode != 'wrong_browser':
            headers['Cookie'] = platform_io.read_private_json(files / 'cookie.json')['cookie']
            (files / 'opened').touch()
            wait_until((files / 'continue').exists)
        conn = HTTPConnection(address.hostname, address.port, timeout=scaled(20))
        try:
            conn.request('POST', '/api/auth/exchange', body=json.dumps(data), headers=headers)
            response = conn.getresponse()
            response.read()
        finally:
            conn.close()
        platform_io.write_private_json(files / (mode + '-result'), {
            'status': response.status, 'cookie': response.getheader('Set-Cookie') is not None,
            'host': address.hostname,
        })

    if mode == 'wrong_browser':
        lifecycle.UPGRADE_WAIT_SECONDS = scaled(1)
    threading.Thread(target=exchange, daemon=True).start()
    return True, None

def bad_url(port, **options):
    raise ValueError('fixture_url_unavailable')

platform_io.open_browser = browser_open
if mode == 'bad_url':
    server.page_url = bad_url
"""


class UpgradeHandoverTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.mode = 'spawn_failed'
        self.children = []
        self.commands = []
        self.opener_files = self.tmp / 'opener'
        self.opener_files.mkdir()
        (self.opener_files / 'sitecustomize.py').write_text(OPENER_FIXTURE)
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
            for mode in ('spawn_failed', 'startup_failed', 'bad_url', 'browser_blocked', 'no_exchange', 'wrong_browser'):
                with self.subTest(mode=mode):
                    self.mode = mode
                    self.assertEqual(self.click(), (409, {'error': 'ui_upgrade_handoff_failed',
                                                         'code': 'ui_upgrade_handoff_failed'}))
                    self.assertEqual(lifecycle.read_server(self.home), original)
                    self.assertEqual(self.request('GET', '/api/session', cookie=self.cookie)[0], 200)
                    self.assertFalse(self.app.stopping.is_set())
                    self.assertEqual(list(platform_io.ui_dir(self.home).glob('upgrade-*')), [])

            self.assertTrue((self.opener_files / 'opener-returned').exists())
            self.assertEqual(platform_io.read_private_json(self.opener_files / 'wrong_browser-result'),
                             {'status': 403, 'cookie': False, 'host': 'localhost'})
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

        self.assertEqual(len(self.commands), 7)
        self.assertEqual(self.commands[-1][-3:], ['--tab', 'settings', '--read-only'])
        self.assertNotIn(original['controlSecret'], self.commands[-1])
        self.assertNotIn(self.cookie, self.commands[-1])
        candidate, status = lifecycle.running(self.home)
        self.assertEqual(candidate['pid'], self.children[-1].pid)
        self.assertTrue(platform_io.is_ui_server(candidate['pid'], candidate['bundleRoot']))
        self.assertNotEqual(candidate['port'], original['port'])
        self.assertTrue(status['explicitReadOnly'])
        self.assertTrue(lifecycle._read_only_policy(self.home))
        result = self.opener_files / 'success-result'
        wait_until(result.exists)
        self.assertEqual(platform_io.read_private_json(result), {'status': 200, 'cookie': True, 'host': 'localhost'})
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
