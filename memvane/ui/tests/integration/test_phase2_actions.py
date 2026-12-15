"""Phase 2 dashboard control actions: readOnly enforcement, previewSha256, settings edit, and delegation."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import socket
import threading
from unittest import mock

from memvane.ui import cli, local_client, project_settings, server
from tests.support.case import FixtureCase, scaled


class _Phase2Case(FixtureCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.runner_reply = (0, {'status': 'ok'})

    def _start_server(self, *, read_only=False, installed=True, runner=None):
        def default_runner(bundle_root, args, *, home=None, stdin_payload=None, timeout=60):
            self.calls.append((list(args), stdin_payload))
            return self.runner_reply

        httpd, app = server.make_server(
            home=self.home,
            read_only=read_only,
            action_runner=runner or default_runner,
        )
        patcher = mock.patch.object(app, 'installed', return_value=installed)
        patcher.start()
        self.addCleanup(patcher.stop)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (app.request_stop('user_stop'), thread.join(scaled(10)), httpd.server_close()))
        return httpd, app

    def _raw(self, port, method, path, headers=(), body=b''):
        lines = [f'{method} {path} HTTP/1.1', 'Connection: close', f'Content-Length: {len(body)}', *headers]
        data = ('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1') + body
        with socket.create_connection(('127.0.0.1', port), scaled(10)) as conn:
            conn.sendall(data)
            chunks = []
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return local_client.parse_response(b''.join(chunks))

    def _browser(self, port, method, path, *, cookie=None, body=None):
        headers = [f'Host: 127.0.0.1:{port}', 'X-MemVane-UI: 1', 'Sec-Fetch-Site: same-origin',
                   f'Origin: http://127.0.0.1:{port}']
        if cookie:
            headers.append(f'Cookie: memvane_ui_session={cookie}')
        data = b'' if body is None else json.dumps(body).encode('utf-8')
        status, found, payload = self._raw(port, method, path, headers, data)
        return status, found, (json.loads(payload) if payload and 'json' in found['content-type'][0] else payload)

    def _login(self, app):
        code = app.codes.issue(60)
        status, found, _ = self._browser(app.port, 'POST', '/api/auth/exchange', body={'code': code})
        self.assertEqual(status, 200)
        return found['set-cookie'][0].split(';', 1)[0].split('=', 1)[1]

    def _make_project(self, *, name='demo-proj', minimal=True, skip_paths=()):
        project = self.home / 'project'
        (project / '.memvane' / 'wiki' / 'vendor').mkdir(parents=True, exist_ok=True)
        (project / '.memvane' / 'wiki' / 'keep.md').write_text('keep\n')
        (project / '.memvane' / 'wiki' / 'vendor' / 'card.md').write_text('skip\n')
        if minimal:
            data = {'name': name, 'contextLearning': {'capture': True}}
            if skip_paths:
                data['skipPaths'] = list(skip_paths)
        else:
            data = {'projectName': name, 'raw': '.'}
        (project / '.memvane' / 'settings.json').write_text(json.dumps(data, indent=2) + '\n')
        install_id = 'a' * 32
        state_root = self.home / '.local' / 'state' / 'memvane' / 'v2' / 'installs' / install_id
        state_root.mkdir(parents=True, exist_ok=True)
        target = {
            'targetId': install_id,
            'installId': install_id,
            'kind': 'main',
            'targetRoot': str(project),
            'projectRoot': str(project),
            'stateRoot': str(state_root),
            'routeState': 'candidate',
            'wikiCollections': (f'{name}-wiki',),
        }
        return project, install_id, target


class ReadOnlyAndSessionTests(_Phase2Case):
    def test_onboarding_routes_return_not_found(self):
        _httpd, app = self._start_server()
        cookie = self._login(app)
        for step in ('preview', 'apply'):
            with self.subTest(step=step):
                status, _, payload = self._browser(
                    app.port, 'POST', f'/api/onboarding/{step}', cookie=cookie, body={})
                self.assertEqual((status, payload['code']), (404, 'not_found'))
        self.assertEqual(self.calls, [])

    def test_read_only_blocks_writes_and_reports_exact_reason(self):
        install_id = 'b' * 32
        # 1) dev_checkout (not installed plugin cache)
        _httpd1, app1 = self._start_server(read_only=False, installed=False)
        c1 = self._login(app1)
        s1, _, sess1 = self._browser(app1.port, 'GET', '/api/session', cookie=c1)
        self.assertEqual((s1, sess1['readOnly'], sess1['readOnlyReason']), (200, True, 'dev_checkout'))
        st, _, err = self._browser(app1.port, 'POST', f'/api/targets/{install_id}/actions/sync', cookie=c1, body={})
        self.assertEqual((st, err['code'], err['reason']), (403, 'ui_read_only', 'dev_checkout'))

        # 2) cli_flag (--read-only)
        _httpd2, app2 = self._start_server(read_only=True, installed=True)
        c2 = self._login(app2)
        s2, _, sess2 = self._browser(app2.port, 'GET', '/api/session', cookie=c2)
        self.assertEqual((s2, sess2['readOnly'], sess2['readOnlyReason']), (200, True, 'cli_flag'))
        st2, _, err2 = self._browser(app2.port, 'POST', '/api/actions/cleanup/apply', cookie=c2,
                                     body={'scope': 'default', 'previewSha256': '0' * 64})
        self.assertEqual((st2, err2['code'], err2['reason']), (403, 'ui_read_only', 'cli_flag'))

        # 3) Installed dashboards are writable even with an old saved preference.
        _httpd3, app3 = self._start_server(read_only=False, installed=True)
        c3 = self._login(app3)
        s3, _, sess3 = self._browser(app3.port, 'GET', '/api/session', cookie=c3)
        self.assertEqual((s3, sess3['readOnly'], sess3['readOnlyReason']), (200, False, None))
        # Previews stay allowed in read-only mode.
        st_prev, _, _ = self._browser(app3.port, 'POST', '/api/actions/cleanup/preview', cookie=c3, body={'scope': 'default'})
        self.assertEqual(st_prev, 200)
        # The legacy key is still accepted for older installed bundles.
        st_pref, _, _ = self._browser(app3.port, 'PUT', '/api/preferences', cookie=c3, body={'readOnlyDefault': True})
        self.assertEqual(st_pref, 200)
        s4, _, sess4 = self._browser(app3.port, 'GET', '/api/session', cookie=c3)
        self.assertEqual((s4, sess4['readOnly'], sess4['readOnlyReason']), (200, False, None))


class ProjectSettingsAndSyncTests(_Phase2Case):
    def test_u10_u19_settings_write_leaves_a_release_or_damaged_cursor_to_discovery(self):
        from memvane.kernel import memvane_execution_guard
        from memvane.registry import api as registry
        from tests.support.wiki_handoff import build_released_skip_paths_install

        install, project, _decision, cursor, _head = build_released_skip_paths_install(self)
        registry.after_setup('activate-index-origin', str(project.root), str(install.state),
                             {'status': 'selected', 'phase': 'selected'})
        for damage, proposal, detail in (
                (False, {'skipPaths': []}, 'schema'),
                (True, {'skipPaths': ['/docs/omit/']}, 'state_corrupt')):
            with self.subTest(damage=damage):
                if damage:
                    cursor.write_bytes(b'{"schema":')
                before = cursor.read_bytes()
                preview = project_settings.preview_project_settings(install.install_id, proposal, home=self.home)
                with mock.patch.object(memvane_execution_guard, 'require_cached_plugin_for_live_write'):
                    result = project_settings.apply_project_settings(
                        install.install_id, proposal, preview['previewSha256'], home=self.home)
                self.assertEqual((result['status'], result['settings']['skipPaths']),
                                 ('applied', proposal['skipPaths']))
                self.assertEqual(cursor.read_bytes(), before)
                outcome = install.run_sync()['wikiDiscovery']
                self.assertEqual((outcome['mode'], outcome['cursorReason']), ('full', detail))
                metrics = project_settings.read_project_settings(install.install_id, home=self.home)['wikiDiscovery']
                for field in ('mode', 'cursorReason', 'cursorWrite', 'rediscoveredRevisions', 'receiptHits',
                              'pendingRevisions'):
                    self.assertEqual(metrics[field], outcome[field])
                self.assertEqual(metrics.get('workerFreeKeys', 0), outcome.get('workerFreeKeys', 0))
        self.assertEqual(len(list(cursor.parent.glob(cursor.name + '.damaged-*'))), 1)

    def test_t30_manual_unsupported_pattern_reports_line_and_scope(self):
        project, install_id, target = self._make_project(skip_paths=[])
        settings = project / '.memvane/settings.json'
        before = json.loads(settings.read_bytes())
        pattern = 'docs/[[:alpha:]].md'
        settings.write_text(json.dumps({**before, 'skipPaths': [pattern]}))
        with mock.patch('memvane.ui.read_adapters.resolve_target', return_value=target), \
                mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'):
            loaded = project_settings.read_project_settings(install_id, home=self.home)
            self.assertEqual(loaded['skipPathIssues'], [
                {'line': 1, 'reason': 'posix_character_class', 'scope': 'docs'}])
            self.assertEqual(loaded['skipPathsUncertain'], 1)
            preview = project_settings.preview_project_settings(install_id, {'skipPaths': []}, home=self.home)
            repaired = project_settings.apply_project_settings(
                install_id, {'skipPaths': []}, preview['previewSha256'], home=self.home)
            self.assertEqual(repaired['status'], 'applied')
            self.assertEqual(project_settings.read_project_settings(install_id, home=self.home)['skipPathIssues'], [])

    def test_t26_settings_preview_cannot_overwrite_a_reordered_array(self):
        project, install_id, target = self._make_project(skip_paths=['old/**', '!old/a.md'])
        proposed = {'skipPaths': ['/docs/a.md']}
        with mock.patch('memvane.ui.read_adapters.resolve_target', return_value=target), \
                mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'):
            preview = project_settings.preview_project_settings(install_id, proposed, home=self.home)
            self.assertFalse(preview['changes']['skipPathsOrderChanged'])
            order_only = project_settings.preview_project_settings(
                install_id, {'skipPaths': ['!old/a.md', 'old/**']}, home=self.home)
            self.assertTrue(order_only['changes']['skipPathsOrderChanged'])
            path = project / '.memvane/settings.json'
            previous = json.loads(path.read_bytes())
            reordered = {**previous, 'skipPaths': list(reversed(previous['skipPaths']))}
            project_settings._write_settings_atomic(project, reordered)
            current = path.read_bytes()
            stale = project_settings.apply_project_settings(install_id, proposed, preview['previewSha256'],
                                                             home=self.home)
            self.assertEqual((stale['status'], stale['reason']), ('rejected', 'settings_preview_changed'))
            self.assertNotEqual(stale['preview']['previewSha256'], preview['previewSha256'])
            self.assertEqual(path.read_bytes(), current)
            self.assertEqual(stale['preview']['current']['skipPaths'], reordered['skipPaths'])

    def test_t26_blank_patterns_are_part_of_the_preview_and_saved_order(self):
        project, install_id, target = self._make_project(skip_paths=['', 'docs/**', '!docs/a.md', ''])
        proposed = {'skipPaths': ['docs/**', '', '!docs/a.md', '']}
        with mock.patch('memvane.ui.read_adapters.resolve_target', return_value=target), \
                mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'):
            preview = project_settings.preview_project_settings(install_id, proposed, home=self.home)
            self.assertTrue(preview['changes']['skipPathsOrderChanged'])
            stripped = {'skipPaths': [rule for rule in proposed['skipPaths'] if rule]}
            rejected = project_settings.apply_project_settings(
                install_id, stripped, preview['previewSha256'], home=self.home)
            self.assertEqual(rejected['reason'], 'settings_preview_changed')
            applied = project_settings.apply_project_settings(
                install_id, proposed, preview['previewSha256'], home=self.home)
        self.assertEqual(applied['status'], 'applied')
        path = project / '.memvane/settings.json'
        self.assertEqual(json.loads(path.read_bytes())['skipPaths'], proposed['skipPaths'])

    def test_settings_preview_apply_and_sync_delegation(self):
        project, install_id, target = self._make_project(skip_paths=['old/**'])
        from tests.support.project import Project

        fixture = Project(project, 'demo-proj', ['old/**'])
        vendor = fixture.write_note('vendor/draft.md', 'fixture source from vendor directory\n')
        (fixture.wiki / 'vendor/card.md').unlink()
        fixture.publish_card('vendor/card.md', title='Cites vendor', sources=[vendor],
                             body='fixture card body', status='generated')
        _httpd, app = self._start_server(read_only=False, installed=True)
        cookie = self._login(app)
        self._browser(app.port, 'PUT', '/api/preferences', cookie=cookie, body={'readOnlyDefault': False})

        with mock.patch('memvane.ui.read_adapters.resolve_target', return_value=target):
            # GET current minimal settings
            st, _, loaded = self._browser(app.port, 'GET', f'/api/targets/{install_id}/actions/settings', cookie=cookie)
            self.assertEqual(st, 200)
            self.assertEqual((loaded['minimal'], loaded['editable'], loaded['hasLearningBlocks'],
                          loaded['hasLocalLearning']), (True, True, True, False))
            self.assertEqual(loaded['settings']['name'], 'demo-proj')

            # Preview skipPaths changing vendor/card.md visibility
            st, _, prev = self._browser(
                app.port, 'POST', f'/api/targets/{install_id}/actions/settings/preview', cookie=cookie,
                body={'skipPaths': ['vendor'], 'diagnostics': True},
            )
            self.assertEqual(st, 200)
            self.assertEqual(prev['hiddenCards'], ['vendor/card.md'])
            self.assertEqual(prev['changes']['skipPathsAdded'], ['vendor'])
            self.assertEqual(prev['changes']['skipPathsRemoved'], ['old/**'])
            self.assertFalse(prev['changes']['skipPathsOrderChanged'])
            self.assertFalse(prev['visibilityCountsTruncated'])
            self.assertTrue(prev['changes']['diagnosticsChanged'])

            # Unsupported rule syntax has no preview to apply.
            for pattern in ('/vendor/a**b', '/vendor/[[:alnum:]]', '/vendor/[z-a]', r'/vendor/a\/b'):
                st, _, issue = self._browser(
                    app.port, 'POST', f'/api/targets/{install_id}/actions/settings/preview',
                    cookie=cookie, body={'skipPaths': [pattern]},
                )
                self.assertEqual((st, issue['error']), (400, 'skip_paths_invalid'))

            # Apply delegates to entry/run.py ui action-settings-apply
            self.runner_reply = (0, {'status': 'applied', 'previewSha256': prev['previewSha256']})
            st, _, applied = self._browser(
                app.port, 'POST', f'/api/targets/{install_id}/actions/settings/apply', cookie=cookie,
                body={'previewSha256': prev['previewSha256'], 'proposed': {'skipPaths': ['vendor'], 'diagnostics': True}},
            )
            self.assertEqual((st, applied['status']), (200, 'applied'))
            self.assertEqual(self.calls[-1][0],
                             ['ui', 'action-settings-apply', '--target', install_id, '--preview-sha256', prev['previewSha256']])

            # Direct apply_project_settings writes atomically while preserving name & contextLearning, and rejects stale digest.
            with mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'):
                bad = project_settings.apply_project_settings(install_id, {'skipPaths': ['vendor']}, '0' * 64, home=self.home)
                self.assertEqual((bad['status'], bad['reason']), ('rejected', 'settings_preview_changed'))
                ok = project_settings.apply_project_settings(
                    install_id, {'skipPaths': ['vendor'], 'diagnostics': True}, prev['previewSha256'], home=self.home,
                )
            self.assertEqual(ok['status'], 'applied')
            saved = json.loads((project / '.memvane' / 'settings.json').read_text())
            self.assertEqual(saved, {'name': 'demo-proj', 'contextLearning': {'capture': True},
                                     'skipPaths': ['vendor'], 'diagnostics': {'enabled': True}})
            self.assertEqual(project_settings.read_project_settings(install_id, home=self.home)
                             ['settings']['diagnostics'], True)

            # Sync delegates to action-sync
            self.runner_reply = (0, {'status': 'queued', 'targetId': install_id, 'kind': 'laya-sync'})
            st, _, synced = self._browser(app.port, 'POST', f'/api/targets/{install_id}/actions/sync', cookie=cookie, body={})
            self.assertEqual((st, synced['status']), (200, 'queued'))
            self.assertEqual(self.calls[-1][0], ['ui', 'action-sync', '--target', install_id])

    def test_preview_marks_visibility_counts_truncated_by_the_wiki_budget(self):
        from memvane.store import types
        from tests.support.project import Project

        project, install_id, target = self._make_project(skip_paths=['vendor/'])
        fixture = Project(project, 'demo-proj', ['vendor/'])
        source = fixture.write_note('vendor/draft.md', 'A source for the card.\n')
        (fixture.wiki / 'vendor/card.md').unlink()
        card = fixture.publish_card('vendor/card.md', title='Vendor', body='Fixture vendor card.',
                                    sources=[source], status='verified')
        proposed = {'skipPaths': []}
        with mock.patch('memvane.ui.read_adapters.resolve_target', return_value=target):
            complete = project_settings.preview_project_settings(install_id, proposed, home=self.home)
            with mock.patch.object(types, 'MAX_WIKI_BYTES', card.stat().st_size - 1):
                partial = project_settings.preview_project_settings(install_id, proposed, home=self.home)
        self.assertEqual((complete['unhiddenCardsTotal'], complete['unhiddenCardsBytes'],
                          complete['visibilityCountsTruncated']), (1, card.stat().st_size, False))
        self.assertEqual((partial['unhiddenCardsTotal'], partial['unhiddenCardsBytes'],
                          partial['visibilityCountsTruncated']), (0, 0, True))
        self.assertEqual(partial['wikiCapacity']['unselectedMembers'], 1)

    def test_worktree_and_non_minimal_settings_are_rejected(self):
        project, install_id, target = self._make_project(minimal=False)
        wt_target = {**target, 'targetId': f'{install_id}:{"1" * 12}', 'kind': 'worktree'}
        _httpd, app = self._start_server(read_only=False, installed=True)
        cookie = self._login(app)
        with mock.patch('memvane.ui.read_adapters.resolve_target', return_value=wt_target):
            st, _, err = self._browser(app.port, 'GET', f'/api/targets/{wt_target["targetId"]}/actions/settings', cookie=cookie)
            self.assertEqual((st, err['code']), (400, 'main_target_required'))
        with mock.patch('memvane.ui.read_adapters.resolve_target', return_value=target):
            st, _, cur = self._browser(app.port, 'GET', f'/api/targets/{install_id}/actions/settings', cookie=cookie)
            self.assertEqual((st, cur['editable']), (200, False))
            st2, _, err2 = self._browser(app.port, 'POST', f'/api/targets/{install_id}/actions/settings/preview',
                                         cookie=cookie, body={'skipPaths': []})
            self.assertEqual((st2, err2['code']), (409, 'non_minimal_settings_unsupported'))


class CleanupLearningRestoreTests(_Phase2Case):
    def test_cleanup_learning_and_restore_flows(self):
        project, install_id, target = self._make_project()
        cleanup_sha = hashlib.sha256(b'cleanup-preview').hexdigest()
        replies = []

        def runner(_bundle_root, args, *, home=None, stdin_payload=None, timeout=60):
            self.calls.append((list(args), stdin_payload))
            if args[:2] == ['setup', 'state-cleanup'] and len(args) == 2:
                return 0, {'status': 'collected', 'previewSha256': cleanup_sha,
                           'installs': [{'install': 'x', 'action': 'remove', 'bytes': 120}],
                           'indexRuntime': {'generations': []}}
            if args[:2] == ['setup', 'state-cleanup']:
                return 0, {'status': 'collected', 'changesApplied': 1}
            if args[:2] == ['setup', 'gc-index-runtime'] and len(args) == 2:
                return 0, {'status': 'collected', 'generations': [{'generation': 'g1', 'action': 'remove', 'bytes': 300}]}
            if args[:2] == ['setup', 'gc-index-runtime']:
                return 0, {'status': 'collected', 'changesApplied': 1}
            if args[:2] == ['setup', 'restore-previous-model'] and '--plan' in args:
                return 0, {'status': 'rollback_planned', 'cycle_id': 'c1'}
            if args[:2] == ['setup', 'restore-previous-model']:
                return 0, {'status': 'restored', 'cycle_id': 'c1'}
            return 0, {'status': 'ok', 'args': args}

        _httpd, app = self._start_server(read_only=False, installed=True, runner=runner)
        cookie = self._login(app)
        self._browser(app.port, 'PUT', '/api/preferences', cookie=cookie, body={'readOnlyDefault': False})

        # Cleanup default & index_runtime (stale sha rejected)
        st, _, prev = self._browser(app.port, 'POST', '/api/actions/cleanup/preview', cookie=cookie, body={'scope': 'default'})
        self.assertEqual((st, prev['previewSha256'], prev['reclaimableBytes']), (200, cleanup_sha, 120))
        st, _, app_res = self._browser(app.port, 'POST', '/api/actions/cleanup/apply', cookie=cookie,
                                       body={'scope': 'default', 'previewSha256': cleanup_sha})
        self.assertEqual((st, app_res['result']['changesApplied']), (200, 1))

        st, _, gc_prev = self._browser(app.port, 'POST', '/api/actions/cleanup/preview', cookie=cookie, body={'scope': 'index_runtime'})
        self.assertEqual((st, gc_prev['removableCount'], gc_prev['reclaimableBytes']), (200, 1, 300))
        st_bad, _, bad_gc = self._browser(app.port, 'POST', '/api/actions/cleanup/apply', cookie=cookie,
                                          body={'scope': 'index_runtime', 'previewSha256': 'f' * 64})
        self.assertEqual((st_bad, bad_gc['reason']), (409, 'gc_preview_changed'))
        st_ok, _, _ = self._browser(app.port, 'POST', '/api/actions/cleanup/apply', cookie=cookie,
                                    body={'scope': 'index_runtime', 'previewSha256': gc_prev['previewSha256']})
        self.assertEqual(st_ok, 200)

        # Learning teacher & rollback
        fake_row = {'targetRoot': str(project), 'installId': install_id}
        with mock.patch('memvane.ui.read_adapters._install', return_value=fake_row), \
             mock.patch('memvane.learning.api.inspect_project', return_value={'teacher': {'off': False}}):
            st, _, tprev = self._browser(app.port, 'POST', f'/api/installs/{install_id}/actions/learning/teacher/preview',
                                         cookie=cookie, body={'enabled': False})
            self.assertEqual((st, tprev['currentEnabled'], tprev['targetEnabled']), (200, True, False))
            st, _, _ = self._browser(app.port, 'POST', f'/api/installs/{install_id}/actions/learning/teacher/apply',
                                     cookie=cookie, body={'enabled': False, 'previewSha256': tprev['previewSha256']})
            self.assertEqual(st, 200)
            self.assertIn('teacher-off', self.calls[-1][0])

            st, _, rb_prev = self._browser(app.port, 'POST', f'/api/installs/{install_id}/actions/learning/rollback/preview',
                                           cookie=cookie, body={})
            self.assertEqual((st, rb_prev['plan']['status']), (200, 'rollback_planned'))
            st_rb_bad, _, bad_rb = self._browser(app.port, 'POST', f'/api/installs/{install_id}/actions/learning/rollback/apply',
                                                 cookie=cookie, body={'previewSha256': 'f' * 64})
            self.assertEqual((st_rb_bad, bad_rb['reason']), (409, 'rollback_preview_changed'))
            st_rb, _, rb_ok = self._browser(app.port, 'POST', f'/api/installs/{install_id}/actions/learning/rollback/apply',
                                            cookie=cookie, body={'previewSha256': rb_prev['previewSha256']})
            self.assertEqual((st_rb, rb_ok['status']), (200, 'restored'))

        # Restore
        with mock.patch('memvane.ui.read_adapters.resolve_target', return_value=target):
            st, _, rp = self._browser(app.port, 'POST', f'/api/targets/{install_id}/actions/restore/preview', cookie=cookie, body={})
            self.assertEqual(st, 200)
            st, _, _ = self._browser(app.port, 'POST', f'/api/targets/{install_id}/actions/restore/apply',
                                     cookie=cookie, body={'previewSha256': rp['previewSha256']})
            self.assertEqual(st, 200)
            self.assertIn('--approve-index-origin-restore', self.calls[-1][0])

        # Direct cli.action_sync fixture mode check
        with mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'), \
             mock.patch('memvane.ui.read_adapters.resolve_target', return_value=target):
            sync_res = cli.action_sync(install_id, home=self.home)
        self.assertEqual(sync_res['status'], 'fixture_skipped')
        del replies


if __name__ == '__main__':
    import unittest
    unittest.main()
