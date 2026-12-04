"""The loopback server end to end over real sockets: security, auth exchange, API, SSE, idle stop."""
from __future__ import annotations

import json
import os
import socket
import stat
import threading
from unittest import mock

from memvane.kernel import memvane_paths
from memvane.ui import local_client, runtime_adapters, server
from memvane.ui.types import CSP, MAX_SSE_CLIENTS
from tests.support.case import FixtureCase, scaled


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class ServerCase(FixtureCase):
    clock = None

    def setUp(self):
        super().setUp()
        options = {'clock': self.clock} if self.clock is not None else {}
        self.httpd, self.app = server.make_server(home=self.home, **options)
        self.port = self.app.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={'poll_interval': 0.05},
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.app.request_stop('user_stop')
        self.thread.join(scaled(10))
        self.httpd.server_close()

    def raw(self, method, path, headers=(), body=b''):
        """``(status, headers, body)`` of a request whose every header the test chooses."""
        lines = [f'{method} {path} HTTP/1.1', 'Connection: close', f'Content-Length: {len(body)}', *headers]
        data = ('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1') + body
        with socket.create_connection(('127.0.0.1', self.port), scaled(10)) as conn:
            conn.sendall(data)
            chunks = []
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return local_client.parse_response(b''.join(chunks))

    def browser(self, method, path, *, cookie=None, body=None, extra=()):
        headers = [f'Host: 127.0.0.1:{self.port}', 'X-MemVane-UI: 1', 'Sec-Fetch-Site: same-origin',
                   f'Origin: http://127.0.0.1:{self.port}', *extra]
        if cookie:
            headers.append(f'Cookie: memvane_ui_session={cookie}')
        data = b'' if body is None else json.dumps(body).encode()
        status, found, payload = self.raw(method, path, headers, data)
        return status, found, (json.loads(payload) if payload and 'json' in found['content-type'][0] else payload)

    def login(self):
        code = self.app.codes.issue(60)
        status, found, _ = self.browser('POST', '/api/auth/exchange', body={'code': code})
        self.assertEqual(status, 200)
        cookie = found['set-cookie'][0]
        return cookie.split(';', 1)[0].split('=', 1)[1]

    def control(self, method, path, payload=None):
        return local_client.control(self.app.record(), method, path, payload)


class SecurityTests(ServerCase):
    def test_teacher_model_settings_require_auth_and_only_offer_supported_choices(self):
        url = '/api/teacher-model-settings'
        save = url + '/model'
        save_effort = url + '/effort'
        path = self.home / '.config/memvane/teacher-model-settings.json'
        cache = self.home / '.codex/models_cache.json'
        cache.parent.mkdir()
        cache.write_text(json.dumps({'models': [
            {'slug': slug, 'visibility': 'list', 'supported_reasoning_levels': [{'effort': effort}]}
            for slug, effort in (('gpt-6-luna', 'high'), ('gpt-5.6-luna', 'low'), ('gpt-6-sol', 'high'))
        ]}))
        choice = {'host': 'codex', 'model': 'gpt-6-luna'}
        self.assertEqual(self.browser('GET', url)[0], 401)
        self.assertEqual(self.browser('POST', save, body=choice)[0], 401)
        self.assertEqual(self.browser('POST', save_effort, body={'host': 'codex', 'effort': 'low'})[0], 401)
        cookie = self.login()
        efforts = ['low', 'medium', 'high', 'xhigh']
        self.assertEqual(self.browser('GET', url, cookie=cookie)[2], {
            'claude': {'model': None, 'options': ['haiku'], 'effort': 'high', 'defaultEffort': 'high', 'effortOptions': efforts},
            'codex': {'model': None, 'options': ['gpt-6-luna'], 'effort': 'high', 'defaultEffort': 'high', 'effortOptions': efforts},
        })
        self.assertFalse(path.exists())
        self.assertEqual(self.browser('POST', save, cookie=cookie,
                         body={**choice, 'model': 'gpt-5.6-luna'})[0], 400)
        self.assertEqual(self.browser('POST', save, cookie=cookie,
                         body={**choice, 'host': 'hermes'})[0], 400)
        self.assertEqual(self.browser('POST', save_effort, cookie=cookie,
                         body={'host': 'hermes', 'effort': 'low'})[0], 400)
        self.assertEqual(self.browser('POST', save_effort, cookie=cookie,
                         body={'host': 'codex', 'effort': 'max'})[0], 400)
        self.assertEqual(self.browser('POST', save_effort, cookie=cookie,
                         body={'host': 'codex', 'effort': ['low']})[0], 400)
        self.assertEqual(self.browser('POST', save_effort, cookie=cookie,
                         body={'host': 'codex', 'effort': 'low', 'extra': 1})[0], 400)
        self.assertEqual(self.browser('POST', save, cookie=cookie, body=choice)[2], choice)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.browser('GET', url, cookie=cookie)[2]['codex']['model'], choice['model'])
        self.assertEqual(self.browser('POST', save, cookie=cookie,
                         body={'host': 'claude', 'model': 'haiku'})[0], 200)
        self.assertEqual(self.browser('POST', save_effort, cookie=cookie,
                         body={'host': 'codex', 'effort': 'low'})[2],
                         {'host': 'codex', 'effort': 'low', 'options': ['gpt-5.6-luna']})
        self.assertEqual(json.loads(path.read_text()),
                         {'claude': 'haiku', 'codex': 'gpt-6-luna', 'efforts': {'codex': 'low'}})
        self.assertEqual(self.browser('POST', save, cookie=cookie, body={**choice, 'model': None})[0], 200)
        self.assertEqual(json.loads(path.read_text()), {'claude': 'haiku', 'efforts': {'codex': 'low'}})

    @mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': '', 'MEMVANE_SEARCH_NEED': ''})
    def test_search_need_settings_are_authenticated_and_global(self):
        url = '/api/search-need-settings'
        save = url + '/mode'
        path = self.home / '.config/memvane/search-need-settings.json'
        self.assertEqual(self.browser('GET', url)[0], 401)
        self.assertEqual(self.browser('POST', save, body={'mode': 'shadow'})[0], 401)
        cookie = self.login()
        self.assertEqual(self.browser('GET', url, cookie=cookie)[2],
                         {'mode': 'on', 'defaultMode': 'on', 'envOverride': None})
        self.assertEqual(self.browser('GET', url + '?extra=1', cookie=cookie)[0], 400)
        self.assertEqual(self.browser('POST', save, cookie=cookie, body={'mode': 'invalid'})[0], 400)
        self.assertEqual(self.browser('POST', save, cookie=cookie, body={'mode': ['on']})[0], 400)
        self.assertEqual(self.browser('POST', save, cookie=cookie, body={'mode': 'on', 'extra': 1})[0], 400)
        self.assertEqual(self.browser('POST', save + '?x=1', cookie=cookie, body={'mode': 'shadow'})[0], 400)
        status, _headers, saved = self.browser('POST', save, cookie=cookie, body={'mode': 'shadow'})
        self.assertEqual((status, saved),
                         (200, {'mode': 'shadow', 'defaultMode': 'on', 'envOverride': None}))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.browser('GET', url, cookie=cookie)[2]['mode'], 'shadow')
        with mock.patch.dict(os.environ, {'MEMVANE_SEARCH_NEED': 'off'}):
            self.assertEqual(self.browser('GET', url, cookie=cookie)[2],
                             {'mode': 'shadow', 'defaultMode': 'on', 'envOverride': 'off'})

    @mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': ''})
    def test_extractor_settings_are_authenticated_and_global(self):
        path = self.home / '.config/memvane/extractor-settings.json'
        url = '/api/wiki-extractor-settings'
        self.assertEqual(self.browser('GET', url)[0], 401)
        self.assertEqual(self.browser('POST', url + '/cli', body={'cli': 'codex'})[0], 401)
        cookie = self.login()
        self.assertEqual(self.browser('GET', url + '?target=project', cookie=cookie)[0], 400)
        status, _, defaults = self.browser('GET', url, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(defaults['cli'], 'host')
        self.assertEqual(defaults['phaseClis'], {'generation': 'host', 'verify': 'host', 'semanticDedup': 'host'})
        self.assertIsInstance(defaults['installedClis'], list)
        self.assertEqual(defaults['defaultModels'], {'codex': 'gpt-6-luna', 'claude': 'claude-haiku-5-5', 'hermes': None})
        self.assertEqual(defaults['reasoningEffort']['claude']['verify'], 'low')
        self.assertIsNone(defaults['models']['codex'])
        self.assertFalse(path.exists())
        self.assertEqual(self.browser('POST', url + '/open', cookie=cookie)[0], 404)
        path.parent.mkdir(parents=True)
        path.write_text('{"models":{"codex":"gpt-6.2-sol","claude":"--invalid"}}\n', encoding='utf-8')
        self.assertEqual(self.browser('POST', url + '/cli', cookie=cookie, body={'cli': '--arg'})[0], 400)
        self.assertEqual(self.browser('POST', url + '/cli', cookie=cookie, body={'cli': 'codex'})[2],
                         {'cli': 'codex'})
        updated = self.browser('GET', url, cookie=cookie)[2]
        self.assertEqual(updated['cli'], 'codex')
        self.assertEqual(updated['phaseClis'], {'generation': 'codex', 'verify': 'host', 'semanticDedup': 'host'})
        self.assertEqual(updated['backgroundDedupCli'], 'codex')
        self.assertEqual(updated['models'], {'codex': 'gpt-6.2-sol', 'claude': None, 'hermes': None})
        self.assertEqual(json.loads(path.read_text()), {
            'models': {'codex': 'gpt-6.2-sol', 'claude': '--invalid'}, 'cli': 'codex',
        })

    @mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': ''})
    def test_phase_cli_selection_persists_independently_of_the_common_settings(self):
        url = '/api/wiki-extractor-settings'
        choice = {'cli': 'hermes', 'phase': 'verify'}
        self.assertEqual(self.browser('POST', url + '/cli', body=choice)[0], 401)
        cookie = self.login()
        for invalid in ({'phase': None}, {'phase': []}, {'phase': 'unknown'}, {'cli': 'unknown'}, {'extra': True}):
            self.assertEqual(self.browser('POST', url + '/cli', cookie=cookie, body={**choice, **invalid})[0], 400)

        updates = (
            ('cli', {'cli': 'codex'}),
            ('model', {'cli': 'codex', 'phase': 'generation', 'model': 'fixture-model'}),
            ('effort', {'cli': 'codex', 'phase': 'generation', 'effort': 'high'}),
            ('cli', choice),
            ('cli', {'cli': 'host', 'phase': 'generation'}),
            ('cli', {'cli': 'claude'}),
        )
        for endpoint, body in updates:
            status, _, payload = self.browser('POST', f'{url}/{endpoint}', cookie=cookie, body=body)
            self.assertEqual((status, payload), (200, body))

        saved = self.home / '.config/memvane/extractor-settings.json'
        self.assertEqual(json.loads(saved.read_text())['phaseClis'], {'generation': 'host', 'verify': 'hermes'})
        settings = self.browser('GET', url, cookie=self.login())[2]
        self.assertEqual(settings['cli'], 'claude')
        self.assertEqual(settings['phaseClis'], {'generation': 'host', 'verify': 'hermes', 'semanticDedup': 'host'})
        self.assertEqual(settings['backgroundDedupCli'], 'claude')
        self.assertEqual(settings['phaseModels']['codex'], {'generation': 'fixture-model'})
        self.assertEqual(settings['reasoningEffort']['codex']['generation'], 'high')

    @mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': ''})
    def test_model_catalog_and_choice_require_an_authenticated_dashboard(self):
        from memvane.wiki.engines import api as engines

        base = '/api/wiki-extractor-settings'
        catalog = {'models': [{'id': 'anthropic:claude-haiku-5-5', 'label': 'Haiku (Anthropic)'}],
                   'status': 'available'}
        self.assertEqual(self.browser('GET', base + '/models?cli=hermes')[0], 401)
        self.assertEqual(self.browser('POST', base + '/model', body={'cli': 'hermes', 'model': None})[0], 401)
        cookie = self.login()
        with mock.patch.object(engines, 'extractor_models', return_value=catalog) as discover:
            self.assertEqual(self.browser('GET', base + '/models?cli=host', cookie=cookie)[0], 400)
            self.assertEqual(self.browser('GET', base + '/models?cli=hermes', cookie=cookie)[2], catalog)
            discover.assert_called_once_with('hermes')
        path = self.home / '.config/memvane/extractor-settings.json'
        path.parent.mkdir(parents=True)
        initial = {'cli': 'hermes', 'models': {'codex': 'gpt-6.2-sol'},
                   'reasoningEffort': {'claude': {'verify': 'high'}}}
        path.write_text(json.dumps(initial), encoding='utf-8')
        model = catalog['models'][0]['id']
        for invalid in ('-z', 'custom:private:model', 'anthropic:--model', []):
            self.assertEqual(self.browser('POST', base + '/model', cookie=cookie,
                                          body={'cli': 'hermes', 'model': invalid})[0], 400)
        self.assertEqual(self.browser('POST', base + '/model', cookie=cookie,
                                      body={'cli': 'hermes', 'model': model})[2],
                         {'cli': 'hermes', 'model': model})
        self.assertEqual(json.loads(path.read_text()), {**initial, 'models': {**initial['models'], 'hermes': model}})
        self.assertEqual(self.browser('POST', base + '/model', cookie=cookie,
                                      body={'cli': 'hermes', 'model': None})[2],
                         {'cli': 'hermes', 'model': None})
        self.assertEqual(json.loads(path.read_text()), initial)

    @mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': ''})
    def test_phase_model_selection_preserves_common_models_and_other_phases(self):
        url = '/api/wiki-extractor-settings'
        choice = {'cli': 'codex', 'phase': 'verify', 'model': 'fixture-verify'}
        self.assertEqual(self.browser('POST', url + '/model', body=choice)[0], 401)
        cookie = self.login()
        for invalid in ('unknown', None, []):
            self.assertEqual(self.browser('POST', url + '/model', cookie=cookie,
                                          body={**choice, 'phase': invalid})[0], 400)
        for update in (choice, {**choice, 'phase': 'generation', 'model': 'fixture-generation'},
                       {'cli': 'codex', 'model': 'fixture-common'}):
            self.assertEqual(self.browser('POST', url + '/model', cookie=cookie, body=update)[2], update)
        reset = {**choice, 'model': None}
        self.assertEqual(self.browser('POST', url + '/model', cookie=cookie, body=reset)[2], reset)
        settings = self.browser('GET', url, cookie=cookie)[2]
        self.assertEqual(settings['models']['codex'], 'fixture-common')
        self.assertEqual(settings['phaseModels']['codex'], {'generation': 'fixture-generation'})

    @mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': ''})
    def test_effort_selection_updates_one_phase_and_preserves_the_other_settings(self):
        url = '/api/wiki-extractor-settings'
        path = self.home / '.config/memvane/extractor-settings.json'
        path.parent.mkdir(parents=True)
        initial = {'cli': 'hermes', 'models': {'hermes': 'openai-codex:gpt-6.2-sol'},
                   'reasoningEffort': {'claude': {'verify': 'high'}, 'hermes': {'generation': 'low'}}}
        path.write_text(json.dumps(initial), encoding='utf-8')
        choice = {'cli': 'hermes', 'phase': 'verify', 'effort': 'xhigh'}
        self.assertEqual(self.browser('POST', url + '/effort', body=choice)[0], 401)
        cookie = self.login()
        for invalid in ({'phase': 'unknown'}, {'cli': 'host'}, {'effort': []}, {'effort': 'max'}):
            self.assertEqual(self.browser('POST', url + '/effort', cookie=cookie,
                                          body={**choice, **invalid})[0], 400)
        self.assertEqual(self.browser('POST', url + '/effort', cookie=cookie, body=choice)[2], choice)
        stored = json.loads(path.read_text())
        self.assertEqual(stored, {**initial, 'reasoningEffort': {
            'claude': {'verify': 'high'}, 'hermes': {'generation': 'low', 'verify': 'xhigh'},
        }})
        settings = self.browser('GET', url, cookie=cookie)[2]
        self.assertEqual(settings['reasoningEffort']['hermes'],
                         {'generation': 'low', 'verify': 'xhigh', 'semanticDedup': 'medium'})

    def test_health_is_minimal_and_carries_the_security_headers(self):
        status, found, body = self.raw('GET', '/api/health', [f'Host: 127.0.0.1:{self.port}'])
        self.assertEqual((status, json.loads(body)), (200, {'status': 'ok'}))
        for name, value in (('cross-origin-resource-policy', 'same-origin'), ('x-content-type-options', 'nosniff'),
                            ('cache-control', 'no-store'), ('referrer-policy', 'no-referrer')):
            self.assertEqual(found[name], [value])
        self.assertNotIn(b'bundle', body.lower())

    def test_spoofed_hosts_are_refused_everywhere(self):
        for path in ('/api/health', '/', '/api/overview', '/api/internal/status'):
            for host in ('evil.test', f'evil.test:{self.port}', f'LOCALHOST:{self.port}', f'localhost.:{self.port}'):
                status, _found, body = self.raw('GET', path, [f'Host: {host}', 'X-MemVane-UI: 1'])
                self.assertEqual((status, json.loads(body)['error']), (403, 'host_refused'), (path, host))

    def test_every_api_but_health_needs_the_ui_header_and_a_session(self):
        for path in ('/api/overview', '/api/session', '/api/events/stream', f'/api/installs/{"a" * 32}/summary'):
            status, _f, body = self.raw('GET', path, [f'Host: 127.0.0.1:{self.port}'])
            self.assertEqual((status, json.loads(body)['error']), (403, 'ui_header_required'), path)
            status, _f, body = self.browser('GET', path)
            self.assertEqual((status, body['error']), (401, 'session_required'), path)

    def test_cross_site_requests_are_refused_even_with_a_session(self):
        cookie = self.login()
        for extra in (('Sec-Fetch-Site: same-site',), ('Sec-Fetch-Site: cross-site',)):
            headers = [f'Host: 127.0.0.1:{self.port}', 'X-MemVane-UI: 1', f'Cookie: memvane_ui_session={cookie}',
                       *extra]
            status, _f, body = self.raw('GET', '/api/session', headers)
            self.assertEqual((status, json.loads(body)['error']), (403, 'cross_site_refused'))
        headers = [f'Host: 127.0.0.1:{self.port}', 'X-MemVane-UI: 1', 'Origin: http://127.0.0.1:3000',
                   f'Cookie: memvane_ui_session={cookie}']
        status, _f, body = self.raw('GET', '/api/session', headers)
        self.assertEqual((status, json.loads(body)['error']), (403, 'origin_refused'))

    def test_other_methods_and_large_bodies_are_refused(self):
        for method in ('OPTIONS', 'DELETE', 'PATCH'):
            status, _f, _b = self.raw(method, '/api/overview', [f'Host: 127.0.0.1:{self.port}', 'X-MemVane-UI: 1'])
            self.assertEqual(status, 405, method)
        cookie = self.login()
        headers = [f'Host: 127.0.0.1:{self.port}', 'X-MemVane-UI: 1', f'Cookie: memvane_ui_session={cookie}',
                   'Content-Length: 1048577']
        lines = ['PUT /api/preferences HTTP/1.1', 'Connection: close', *headers]
        with socket.create_connection(('127.0.0.1', self.port), scaled(10)) as conn:
            conn.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
            reply = conn.recv(65536)
        self.assertTrue(reply.startswith(b'HTTP/1.1 413'), reply[:40])

    def test_static_root_serves_html_with_the_policy_and_rejects_escapes(self):
        status, found, body = self.raw('GET', '/', [f'Host: localhost:{self.port}'])
        self.assertEqual(status, 200)
        self.assertEqual(found['content-security-policy'], [CSP])
        self.assertTrue(found['content-type'][0].startswith('text/html'))
        self.assertTrue(body)
        for path in ('/../plugin.json', '/%2e%2e/plugin.json', '/.env', '/assets/missing.js', '/x.exe'):
            status, _f, _b = self.raw('GET', path, [f'Host: localhost:{self.port}'])
            self.assertEqual(status, 404, path)

    def test_served_dashboard_bundle_includes_main_path_loss_labels(self):
        status, _, body = self.raw('GET', '/assets/app.js', [f'Host: localhost:{self.port}'])
        self.assertEqual(status, 200)
        script = body.decode('utf-8')
        for label in ('경로 없음 · 재확인 대기', '재확인 기준 시각', '색인 데이터 보존 중', '등록 해제 확정',
                      '전용 색인 정리 예정', '공유 참조', '전용 색인 DB 정리 완료',
                      '전용 색인 DB 정리 완료 · 벡터 캐시 보존', '전용 색인 DB와 벡터 캐시 정리 완료',
                      '전용 색인 정리 미완료', '일부 정리됨 · 복구 확인 필요', 'main과 색인 공유'):
            with self.subTest(label=label):
                self.assertTrue(label in script, f'배포 번들에 상태 문구가 없습니다: {label}')


class AuthTests(ServerCase):
    def test_a_code_becomes_a_session_cookie_once(self):
        code = self.app.codes.issue(60)
        status, found, body = self.browser('POST', '/api/auth/exchange', body={'code': code})
        self.assertEqual((status, body), (200, {'ok': True}))
        cookie = found['set-cookie'][0]
        self.assertRegex(cookie, r'^memvane_ui_session=[A-Za-z0-9_-]{43}; HttpOnly; SameSite=Strict; Path=/$')
        status, _f, body = self.browser('POST', '/api/auth/exchange', body={'code': code})
        self.assertEqual((status, body['error']), (401, 'code_invalid'))
        token = cookie.split(';', 1)[0].split('=', 1)[1]
        status, _f, body = self.browser('GET', '/api/session', cookie=token)
        self.assertEqual(status, 200)
        self.assertEqual(body['activeClients'], 0)
        self.assertTrue(body['readOnly'])
        self.assertIn('preferences', body)
        self.assertNotIn('bundleRoot', body)

    def test_internal_endpoints_need_the_control_secret(self):
        headers = [f'Host: 127.0.0.1:{self.port}', 'X-MemVane-UI: 1', 'X-MemVane-Control: wrong']
        status, _f, body = self.raw('GET', '/api/internal/status', headers)
        self.assertEqual((status, json.loads(body)['error']), (401, 'control_required'))
        status, value = self.control('GET', '/api/internal/status')
        self.assertEqual((status, value['instanceNonce'], value['activeClients']), (200, self.app.nonce, 0))
        self.assertEqual(self.control('POST', '/api/internal/code', {'ttlSeconds': 999})[0], 400)
        status, value = self.control('POST', '/api/internal/code', {'ttlSeconds': 120})
        self.assertEqual((status, value['ttlSeconds']), (200, 120))
        status, _f, _b = self.browser('POST', '/api/auth/exchange', body={'code': value['code']})
        self.assertEqual(status, 200)

    def test_preferences_change_through_the_api(self):
        cookie = self.login()
        status, _f, body = self.browser('PUT', '/api/preferences', cookie=cookie, body={'idleShutdownMinutes': 5})
        self.assertEqual((status, body['preferences']['idleShutdownMinutes']), (200, 5))
        path = memvane_paths.state_base(self.home) / 'ui' / 'preferences.json'
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        status, _f, body = self.browser('PUT', '/api/preferences', cookie=cookie, body={'nope': True})
        self.assertEqual((status, body['error']), (400, 'ui_preferences_unknown_key'))

    def test_overview_without_a_registry_is_a_banner_not_an_error(self):
        cookie = self.login()
        status, _f, body = self.browser('GET', '/api/overview', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual((body['snapshot']['state'], body['projects'], body['installs']), ('absent', [], []))
        self.assertIn('registry_absent', [item['code'] for item in body['alerts']])
        status, _f, body = self.browser('GET', f'/api/installs/{"a" * 32}/summary', cookie=cookie)
        self.assertEqual((status, body['error'], body['code']), (404, 'target_unknown', 'target_unknown'))
        status, _f, body = self.browser('GET', f'/api/installs/{"a" * 32}/errors?details=2', cookie=cookie)
        self.assertEqual((status, body['error'], body['code']), (400, 'details_invalid', 'details_invalid'))


class StreamTests(ServerCase):
    def open_stream(self, cookie):
        conn = socket.create_connection(('127.0.0.1', self.port), scaled(10))
        lines = ['GET /api/events/stream HTTP/1.1', f'Host: 127.0.0.1:{self.port}', 'X-MemVane-UI: 1',
                 'Sec-Fetch-Site: same-origin', f'Cookie: memvane_ui_session={cookie}', 'Connection: close']
        conn.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
        self.addCleanup(conn.close)
        return conn

    def read_until(self, conn, marker, buffer=b''):
        while marker not in buffer:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buffer += chunk
        self.assertIn(marker, buffer)
        return buffer

    def test_stream_heartbeat_session_started_and_drain(self):
        cookie = self.login()
        conn = self.open_stream(cookie)
        head = self.read_until(conn, b'event: heartbeat')
        self.assertTrue(head.startswith(b'HTTP/1.1 200'))
        self.assertIn(b'text/event-stream', head)
        self.wait_until(lambda: self.app.hub.active_clients == 1)
        status, value = self.control('POST', '/api/internal/session-started',
                                     {'targetId': 'b' * 32, 'host': 'codex'})
        self.assertEqual((status, value['delivered']), (200, 1))
        data = self.read_until(conn, b'event: session_started')
        event = data.split(b'event: session_started\ndata: ', 1)[1].split(b'\n', 1)[0]
        self.assertEqual({k: v for k, v in json.loads(event).items() if k != 'ts'},
                         {'targetId': 'b' * 32, 'installId': 'b' * 32, 'host': 'codex'})
        self.app.request_stop('user_stop')
        self.read_until(conn, b'event: server_draining')

    def test_seventeenth_stream_is_refused_and_the_others_stay(self):
        cookie = self.login()
        conns = [self.open_stream(cookie) for _ in range(MAX_SSE_CLIENTS)]
        for conn in conns:
            self.read_until(conn, b'event: heartbeat')
        self.wait_until(lambda: self.app.hub.active_clients == MAX_SSE_CLIENTS)
        status, _f, body = self.browser('GET', '/api/events/stream', cookie=cookie)
        self.assertEqual((status, body['error']), (429, 'too_many_streams'))
        self.assertEqual(self.app.hub.active_clients, MAX_SSE_CLIENTS)
        conns[0].close()
        self.wait_until(lambda: self.app.hub.broadcast('runtime_updated', {'ts': 'x'}) < MAX_SSE_CLIENTS
                        and self.app.hub.active_clients == MAX_SSE_CLIENTS - 1)

    def test_bad_session_started_payloads_are_refused(self):
        self.assertEqual(self.control('POST', '/api/internal/session-started', {'targetId': 'zz'})[0], 400)
        self.assertEqual(self.control('POST', '/api/internal/session-started', {'host': 'other'})[0], 400)


class IdleTests(ServerCase):
    clock = Clock()

    def test_the_server_stops_after_the_idle_time_without_streams(self):
        self.app.touch()
        self.assertFalse(self.app.tick(self.clock()))
        self.clock.now += 30 * 60 - 1
        self.assertFalse(self.app.tick(self.clock()))
        client = self.app.hub.register()
        self.clock.now += 10
        self.assertFalse(self.app.tick(self.clock()))
        self.app.hub.unregister(client)
        self.assertFalse(self.app.tick(self.clock()))
        self.clock.now += 10
        self.assertTrue(self.app.tick(self.clock()))
        self.assertEqual(self.app.stop_reason, 'idle')
        self.thread.join(scaled(10))
        self.assertFalse(self.thread.is_alive())


class Phase1RouteTests(ServerCase):
    def test_new_routes_require_ui_header_and_session(self):
        install = 'a' * 32
        for method, path in (('GET', '/api/runtime'),
                             ('GET', '/api/runtime/disk'),
                             ('GET', '/api/runtime/disk?refresh=1'),
                             ('GET', f'/api/installs/{install}/learning'),
                             ('GET', f'/api/targets/{install}/wiki'),
                             ('POST', f'/api/targets/{install}/query-playground')):
            status, _f, body = self.raw(method, path, [f'Host: 127.0.0.1:{self.port}'])
            self.assertEqual((status, json.loads(body)['error']), (403, 'ui_header_required'), path)
            status, _f, body = self.browser(method, path, body={} if method == 'POST' else None)
            self.assertEqual((status, body['error']), (401, 'session_required'), path)

    def test_runtime_route_and_target_learning_wiki_playground_dispatch(self):
        cookie = self.login()
        with mock.patch.object(runtime_adapters, 'disk_usage', side_effect=AssertionError('disk walked')):
            status, _f, body = self.browser('GET', '/api/runtime', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {'wakes', 'wakesObserved', 'sharedWorkers', 'proofs', 'disk', 'globalSelector'})
        self.assertEqual(body['disk'], [])
        self.assertEqual(body['globalSelector']['scope'], 'global')
        self.assertEqual(body['globalSelector']['policy']['checkIntervalSeconds'], 10800)

        install = 'a' * 32
        wt = f'{install}%3A0123456789ab'
        for method, path, payload in (
            ('GET', f'/api/targets/{install}/wiki', None),
            ('GET', f'/api/targets/{wt}/wiki', None),
            ('GET', f'/api/targets/{install}/wiki/card?rel=a.md', None),
            ('GET', f'/api/targets/{install}/wiki/source?rel=a.py', None),
            ('POST', f'/api/targets/{install}/query-playground', {'prompt': 'hi'}),
            ('GET', f'/api/installs/{install}/learning', None),
            ('POST', f'/api/installs/{install}/learning/check', {}),
        ):
            status, _f, body = self.browser(method, path, cookie=cookie, body=payload)
            self.assertEqual((status, body['error']), (404, 'target_unknown'), path)

    def test_edit_preview_requires_a_session_and_valid_request_id(self):
        from memvane.diagnostics import api as diagnostics
        from memvane.journal import api as journal
        from memvane.learning import api as learning
        from memvane.ui import read_adapters

        install_id = 'a' * 32
        request_id = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        base = f'/api/installs/{install_id}/recalls/edit'
        path = f'{base}?request={request_id}'
        status, _headers, payload = self.browser('GET', path)
        self.assertEqual((status, payload['code']), (401, 'session_required'))
        cookie = self.login()
        for invalid in (base, f'{base}?request=missing', f'{path}&request={request_id}'):
            status, _headers, payload = self.browser('GET', invalid, cookie=cookie)
            self.assertEqual((status, payload['code']), (400, 'edit_request_id_invalid'))
        status, _headers, payload = self.browser('GET', path, cookie=cookie)
        self.assertEqual((status, payload['code']), (404, 'target_unknown'))

        recorded = {'text': 'Synthetic edit text', 'truncated': False}
        project = self.home / 'project'
        project.mkdir()
        root = str(project)
        state = self.home / 'state'
        state.mkdir(mode=0o700)
        row = {'targetRoot': root, 'installId': install_id, 'kind': 'main',
               'status': 'active', 'incarnation': 'b' * 32}
        proof = {'projectRoot': root, 'installId': install_id, 'scopeId': row['incarnation'],
                 'journalPath': str(state / 'journal.sqlite3'), 'selectionEpoch': 1}
        record = {'state': 'selected', 'epoch': 1, 'installId': install_id, 'scopeId': row['incarnation'],
                  'projectInode': project.stat().st_ino}
        self.assertTrue(diagnostics.emit('recall.edit', state_root=state, install='d' * 32,
                                         host='codex', request_id=request_id))
        with mock.patch.object(read_adapters, '_registry', return_value={'rows': [row]}), \
                mock.patch.object(journal, 'select_notification_route'), \
                mock.patch.object(journal, 'verify_notification_target', return_value=proof) as verify, \
                mock.patch.object(journal, 'inspect_journal', return_value=record) as inspect, \
                mock.patch.object(learning, 'inspect_project', return_value=recorded) as preview:
            status, _headers, payload = self.browser('GET', path, cookie=cookie)
            self.assertEqual((status, payload), (200, None))
            preview.assert_not_called()
            self.assertTrue(diagnostics.emit('recall.edit', state_root=state, install=install_id,
                                             host='codex', request_id=request_id))

            verify.side_effect = ValueError('selection_transition_pending')
            status, _headers, payload = self.browser('GET', path, cookie=cookie)
            self.assertEqual((status, payload['code']), (409, 'target_unproved'))
            preview.assert_not_called()

            verify.side_effect = None
            status, headers, payload = self.browser('GET', path, cookie=cookie)
            self.assertEqual((status, payload), (200, recorded))
            self.assertEqual(headers['cache-control'], ['no-store'])
            preview.assert_called_once_with(root, edit_request_id=request_id, home=self.home)

            verify.side_effect = (proof, {**proof, 'selectionEpoch': 2})
            inspect.side_effect = (record, {**record, 'epoch': 2})
            status, _headers, payload = self.browser('GET', path, cookie=cookie)
            self.assertEqual((status, payload['code']), (409, 'target_scope_mismatch'))

    def test_wake_resource_snapshot_requires_a_session(self):
        from memvane.runtime import api as runtime

        path = '/api/runtime/resources'
        cookie = self.login()
        snapshot = {'ready': None}
        with mock.patch.object(runtime, 'runtime_main', side_effect=lambda argv, execute: execute(snapshot)) as read:
            self.assertEqual(self.browser('GET', path)[0], 401)
            read.assert_not_called()
            status, headers, body = self.browser('GET', path, cookie=cookie)
            self.assertEqual((status, body), (200, snapshot))
            self.assertEqual(headers['cache-control'], ['no-store'])
            self.assertEqual(read.call_args.args, (['wake-resources-readonly'],))

    def test_runtime_disk_route_caches_refreshes_and_validates(self):
        cookie = self.login()
        rows = [{'label': '설치별 상태 (installs)', 'bytes': 7}]
        with mock.patch.object(runtime_adapters, 'disk_usage', return_value=rows) as walk:
            status, _f, body = self.browser('GET', '/api/runtime/disk?refresh=1', cookie=cookie)
            self.assertEqual((status, body), (200, {'disk': rows}))
            self.assertEqual(walk.call_count, 1)
            for path in ('/api/runtime/disk', '/api/runtime/disk?refresh=0', '/api/runtime/disk?refresh='):
                status, _f, body = self.browser('GET', path, cookie=cookie)
                self.assertEqual((status, body), (200, {'disk': rows}), path)
            self.assertEqual(walk.call_count, 1)
            status, _f, body = self.browser('GET', '/api/runtime/disk?refresh=1', cookie=cookie)
            self.assertEqual((status, body), (200, {'disk': rows}))
            self.assertEqual(walk.call_count, 2)
            for value in ('bad', 'true', '2'):
                status, _f, body = self.browser('GET', f'/api/runtime/disk?refresh={value}', cookie=cookie)
                self.assertEqual((status, body['error']), (400, 'refresh_invalid'), value)
            self.assertEqual(walk.call_count, 2)
            self.assertEqual(walk.call_args, mock.call(self.app.home))
        status, _f, _b = self.browser('POST', '/api/runtime/disk', cookie=cookie, body={})
        self.assertEqual(status, 405)

    def test_selector_model_choice_requires_confirmation_and_expected_revision(self):
        from memvane.learning import api as learning
        from memvane.ui import read_adapters

        install = 'a' * 32
        path = f'/api/installs/{install}/learning/models'
        select_path = path + '/select'
        revision = 'd' * 64
        current = {'status': 'ready', 'activeId': 'base', 'revision': revision, 'choices': []}
        project = str(self.home / 'project')
        request = {'modelId': 'cohort-' + '2' * 20, 'revision': revision, 'confirmed': True}
        cookie = self.login()
        outcomes = [current, {'status': 'conflict', 'reason': 'selection_changed'}]
        with mock.patch.object(read_adapters, '_install', return_value={'targetRoot': project}) as resolve, \
             mock.patch.object(learning, 'learning_main', side_effect=lambda argv, execute: execute(outcomes.pop(0))) as command:
            self.assertEqual(self.browser('GET', path)[0], 401)
            self.assertEqual(self.browser('POST', select_path, body=request)[0], 401)
            self.assertEqual(self.browser('POST', select_path, cookie=cookie, body={**request, 'confirmed': False})[0], 400)
            self.assertEqual(self.browser('POST', select_path, cookie=cookie, body={**request, 'modelId': '../foreign'})[0], 400)
            resolve.assert_not_called()
            command.assert_not_called()
            status, _, body = self.browser('GET', path, cookie=cookie)
            self.assertEqual((status, body), (200, current))
            status, _, body = self.browser('POST', select_path, cookie=cookie, body=request)
            self.assertEqual((status, body['status']), (409, 'conflict'))
            self.assertEqual([call.args[0] for call in command.call_args_list],
                             [['selector-models-readonly', project],
                              ['select-selector-model', project, request['modelId'], revision, install]])

    def test_session_started_accepts_gemini(self):
        status, value = self.control('POST', '/api/internal/session-started',
                                     {'targetId': 'b' * 32, 'host': 'gemini'})
        self.assertEqual((status, value['delivered']), (200, 0))

    def test_non_ascii_content_length_and_surrogate_code_are_rejected(self):
        cookie = self.login()
        lines = [
            'PUT /api/preferences HTTP/1.1',
            'Connection: close',
            f'Host: 127.0.0.1:{self.port}',
            'X-MemVane-UI: 1',
            f'Origin: http://127.0.0.1:{self.port}',
            f'Cookie: memvane_ui_session={cookie}',
            'Content-Length: ²',
        ]
        with socket.create_connection(('127.0.0.1', self.port), scaled(10)) as conn:
            conn.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode('utf-8'))
            chunks = []
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        status, _f, body = local_client.parse_response(b''.join(chunks))
        self.assertEqual((status, json.loads(body)['error']), (400, 'content_length_invalid'))
        self.app.codes.issue(60)
        self.assertFalse(self.app.codes.consume('\ud800'))

    def test_bundle_probe_triggers_auto_drain_sse_and_upgrade(self):
        import http.client
        probe_state = {'version': '1.0.0', 'root': None, 'uninstalled': False}
        server_app, cookie = self._start_probe_server(lambda: dict(probe_state), None)
        old_port = self.port
        self.port = server_app.port
        self.addCleanup(setattr, self, 'port', old_port)
        probe_state.update(version='999.0.0', root=server_app.bundle_root)
        with mock.patch('memvane.kernel.memvane_execution_guard.installed_plugin_root', return_value=True), \
                mock.patch.object(server.platform_io, 'browser_blocker', return_value=None), \
                mock.patch.object(server.lifecycle, 'spawn_upgrade', return_value='999.0.0') as spawn:
            conn = http.client.HTTPConnection('127.0.0.1', server_app.port, timeout=scaled(5))
            conn.request('GET', '/api/events/stream',
                         headers={'Cookie': f'memvane_ui_session={cookie}', 'X-MemVane-UI': '1'})
            resp = conn.getresponse()
            buf = b''
            while b'event: heartbeat\n' not in buf:
                buf += resp.read1(4096)
            self.assertFalse(server_app.tick(server_app.clock() + 60))
            while b'event: bundle_update_available\n' not in buf:
                buf += resp.read1(4096)
            conn.close()
            st, _, sess = self.browser('GET', '/api/session', cookie=cookie)
            self.assertEqual((st, sess['latestInstalledVersion']), (200, '999.0.0'))
            st, _, up = self.browser('POST', '/api/upgrade', cookie=cookie, body={'tab': 'wiki'})
            self.assertEqual((st, up['upgrading'], up['targetVersion']), (200, True, '999.0.0'))
            spawn.assert_called_once_with(server_app.bundle_root, app=server_app, browser=mock.ANY,
                                          cwd=None, tab='wiki', spawn=None)
            self.assertFalse(server_app.read_only_flag)
            idle_app, _ = self._start_probe_server(lambda: dict(probe_state), lambda argv: None)
            idle_app.bundle_version = '1.0.0'
            self.assertTrue(idle_app.tick(idle_app.clock() + 120))
            self.assertEqual(idle_app.stop_reason, 'bundle_upgraded')

    def test_upgrade_passes_only_the_explicit_read_only_flag(self):
        probe = lambda: {'version': '999.0.0', 'root': str(server.lifecycle.bundle_root())}
        app, cookie = self._start_probe_server(probe, None, read_only=True)
        old_port, self.port = self.port, app.port
        self.addCleanup(setattr, self, 'port', old_port)
        with mock.patch('memvane.kernel.memvane_execution_guard.installed_plugin_root', return_value=True), \
                mock.patch.object(server.platform_io, 'browser_blocker', return_value=None), \
                mock.patch.object(server.lifecycle, 'spawn_upgrade', return_value='999.0.0') as spawn:
            st, _, data = self.browser('POST', '/api/upgrade', cookie=cookie, body={'tab': 'settings'})
        self.assertEqual((st, data['upgrading']), (200, True))
        spawn.assert_called_once_with(app.bundle_root, app=app, browser=mock.ANY, cwd=None, tab='settings',
                                      spawn=None)
        self.assertTrue(app.read_only_flag)

    def test_ssh_upgrade_preserves_the_current_session(self):
        spawned = []
        probe = lambda: {'version': '999.0.0', 'root': str(server.lifecycle.bundle_root())}
        app, cookie = self._start_probe_server(probe, spawned.append, read_only=True)
        old_port, self.port = self.port, app.port
        self.addCleanup(setattr, self, 'port', old_port)
        for env in ({'SSH_CONNECTION': '127.0.0.1 1200 127.0.0.1 22'}, {'CI': 'true'}, {'BROWSER': 'lynx'}):
            blocked = server.platform_io.browser_blocker(env)
            with mock.patch.object(server.platform_io, 'browser_blocker', return_value=blocked):
                status, _, result = self.browser('POST', '/api/upgrade', cookie=cookie, body={'tab': 'settings'})
            self.assertIsNotNone(blocked)
            self.assertEqual((status, result.get('code')), (409, 'ui_upgrade_manual_required'))
        self.assertEqual(spawned, [])
        self.assertFalse(app.stopping.is_set())
        self.assertFalse(app.tick(app.clock() + 120))
        self.assertEqual(self.browser('GET', '/api/session', cookie=cookie)[0], 200)

    def _start_probe_server(self, probe, spawner, *, read_only=False):
        httpd, app = server.make_server(home=self.home, bundle_probe=probe, upgrade_spawner=spawner,
                                       read_only=read_only)
        app.port = httpd.server_address[1]
        app.server = httpd
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        old_port = self.port
        self.port = app.port
        try:
            code = app.codes.issue(60)
            st, hdrs, _ = self.browser('POST', '/api/auth/exchange', body={'code': code})
            self.assertEqual(st, 200)
            return app, hdrs['set-cookie'][0].split(';', 1)[0].split('=', 1)[1]
        finally:
            self.port = old_port

    def test_comments_crud_and_validation(self):
        cookie = self.login()
        st, _, empty = self.browser('GET', '/api/comments', cookie=cookie)
        self.assertEqual(st, 200, empty)
        self.assertEqual((empty['comments'], empty['openCount']), ([], 0))
        st, _, off = self.browser('POST', '/api/comments', cookie=cookie, body={'body': 'off'})
        self.assertEqual((st, off['code']), (403, 'ui_comments_disabled'))
        st, _, _ = self.browser('PUT', '/api/preferences', cookie=cookie, body={'feedbackCommentsEnabled': True})
        self.assertEqual(st, 200)
        st, _, bad = self.browser('POST', '/api/comments', cookie=cookie, body={'body': '   '})
        self.assertEqual((st, bad['code']), (400, 'ui_comment_body_required'))
        st, _, created = self.browser('POST', '/api/comments', cookie=cookie, body={
            'body': 'Wiki 버튼이 안 보여요',
            'context': {
                'tab': 'wiki', 'routeHash': '#wiki', 'projectName': 'demo',
                'element': {'selector': 'button.btn', 'tag': 'button', 'ariaLabel': 'Wiki', 'textSnippet': 'Wiki'},
            },
        })
        self.assertEqual(st, 200)
        cid = created['comment']['id']
        st, _, upd = self.browser('POST', '/api/comments/update', cookie=cookie,
                                   body={'id': cid, 'status': 'resolved'})
        self.assertEqual((st, upd['comment']['status']), (200, 'resolved'))
        st, _, listed = self.browser('GET', '/api/comments?status=resolved', cookie=cookie)
        self.assertEqual((st, len(listed['comments']), listed['resolvedCount']), (200, 1, 1))
        st, _, deleted = self.browser('POST', '/api/comments/delete', cookie=cookie, body={'id': cid})
        self.assertEqual((st, deleted['deleted']), (200, True))

    def test_comment_byte_limit_and_oversized_file_recovery(self):
        from memvane.ui import comments, platform_io
        cookie = self.login()
        self.assertEqual(self.browser('PUT', '/api/preferences', cookie=cookie,
                                      body={'feedbackCommentsEnabled': True})[0], 200)
        body = {'body': '🟢' * 2000}
        limit = comments.MAX_COMMENT_FILE_BYTES
        path = platform_io.ui_dir(self.home) / 'comments.json'
        with mock.patch.object(comments, 'MAX_COMMENT_FILE_BYTES', comments.MAX_LEGACY_COMMENT_FILE_BYTES):
            first = comments.create_comment({'body': 'short'}, home=self.home)
            while path.stat().st_size <= limit:
                last = comments.create_comment(body, home=self.home)
        original = path.read_bytes()
        self.assertGreater(len(original), limit)
        code, _, listed = self.browser('GET', '/api/comments', cookie=cookie)
        self.assertEqual((code, listed['comments'][0]['body']), (200, body['body']))
        for route, request in (('/api/comments', body),
                               ('/api/comments/update', {'id': first['id'], 'status': 'resolved'})):
            code, _, payload = self.browser('POST', route, cookie=cookie, body=request)
            self.assertEqual((code, payload['code']), (409, 'ui_comments_limit_reached'))
            self.assertEqual(path.read_bytes(), original)
        code, _, shortened = self.browser('POST', '/api/comments/update', cookie=cookie,
                                          body={'id': last['id'], 'body': 'shortened'})
        self.assertEqual((code, shortened['comment']['body']), (200, 'shortened'))
        self.assertLess(path.stat().st_size, len(original))
        code, _, deleted = self.browser('POST', '/api/comments/delete', cookie=cookie, body={'id': first['id']})
        self.assertEqual((code, deleted['deleted']), (200, True))
        self.assertLessEqual(path.stat().st_size, limit)
        before = path.read_bytes()
        code, _, payload = self.browser('POST', '/api/comments', cookie=cookie, body=body)
        self.assertEqual((code, payload['code']), (409, 'ui_comments_limit_reached'))
        self.assertEqual(path.read_bytes(), before)
