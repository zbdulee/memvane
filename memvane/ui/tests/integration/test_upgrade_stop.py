"""Exercise release and current ui stop against a real browser upgrade pair."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

from memvane.ui import lifecycle, local_client, platform_io
from memvane.ui.tests.integration.test_upgrade_handover import OPENER_FIXTURE, ROOT
from memvane.ui.tests.tagged_bundles import old_bundle
from memvane.ui.types import UI_HEADER
from tests.support.case import FixtureCase, scaled, wait_until
from tests.support.child_start import write_sitecustomize


INTERLOCKS = """
import sys

from memvane.kernel import memvane_execution_guard

role = 'candidate' if '--upgrade-stage' in sys.argv else sys.argv[-1]
phase = os.environ['UI_FIXTURE_STOP_PHASE']

if role == 'stop':
    read_record = lifecycle.read_server
    captured = False

    def pause_snapshot(home=None):
        global captured
        record = read_record(home)
        if not captured:
            captured = True
            platform_io.write_private_json(files / 'stop-snapshot', {
                'pid': record['pid'], 'bundle': str(Path(lifecycle.__file__).resolve().parents[2]),
            })
            if phase.startswith('stale'):
                wait_until((files / 'send-stop').exists)
        return record

    lifecycle.read_server = pause_snapshot
elif role == 'candidate':
    signal_handlers = server._install_signal_handlers
    make_server = server.make_server
    await_publication = lifecycle._await_publication

    def expose_candidate(**kwargs):
        httpd, app = make_server(**kwargs)
        platform_io.write_private_json(files / 'candidate', {'pid': os.getpid(), 'port': app.port})
        return httpd, app

    def pause_activation(app):
        if phase == 'preparing':
            (files / 'at-ready').touch()
            wait_until((files / 'allow-ready').exists)
        signal_handlers(app)

    def observe_after_parent_exit(*args):
        wait_until((files / 'observe-publication').exists)
        return await_publication(*args)

    server.make_server = expose_candidate
    server._install_signal_handlers = pause_activation
    if phase in ('parent_before', 'parent_after'):
        lifecycle._await_publication = observe_after_parent_exit
    if phase in ('stale_forced_exit', 'stale_force_kill', 'stale_new_record'):
        def exit_before_clearing_record(*args):
            (files / 'candidate-before-clear').touch()
            if phase == 'stale_force_kill':
                threading.Event().wait()
            os._exit(23)

        lifecycle.clear_server = exit_before_clearing_record
else:
    root = os.environ['UI_FIXTURE_STOP_BUNDLE']
    memvane_execution_guard.installed_plugin_root = lambda *args: True
    make_server = server.make_server
    publish = lifecycle._publish_candidate
    write_server = lifecycle.write_server

    def make_predecessor(**kwargs):
        httpd, app = make_server(bundle_probe=lambda: {'root': root, 'version': lifecycle.bundle_version()}, **kwargs)
        app.bundle_version = '1.1.10'
        return httpd, app

    def pause_cutover(*args, **kwargs):
        (files / 'at-cutover').touch()
        if phase.startswith('stale') or phase == 'parent_before':
            wait_until((files / 'allow-cutover').exists)
        publish(*args, **kwargs)
        (files / 'published').touch()
        wait_until((files / 'allow-retirement').exists)

    def pause_after_replace(record, home=None):
        write_server(record, home)
        if record['pid'] != os.getpid():
            (files / 'published').touch()
            wait_until((files / 'allow-retirement').exists)

    server.make_server = make_predecessor
    lifecycle._publish_candidate = pause_cutover
    if phase == 'parent_after':
        lifecycle.write_server = pause_after_replace
    if phase in ('stale_force_kill', 'stale_new_record'):
        stop_candidate = lifecycle._stop_candidate

        def pause_after_reap(child):
            stop_candidate(child)
            platform_io.write_private_json(files / 'candidate-reaped', {'returncode': child.returncode})
            if phase == 'stale_new_record':
                wait_until((files / 'continue-cleanup').exists)

        lifecycle._stop_candidate = pause_after_reap
"""


class StopDuringUpgradeTests(FixtureCase):
    def _command(self, bundle, *args):
        return [sys.executable, '-B', str(bundle / 'entry' / 'run.py'), 'ui', *args]

    def _browser_request(self, record, method, path, body=None, cookie=None):
        headers = {UI_HEADER: '1'}
        if cookie is not None:
            headers['Cookie'] = cookie
        payload = None if body is None else json.dumps(body).encode()
        return local_client.request(record['port'], method, path, headers=headers, body=payload, timeout=scaled(25))

    def _upgrade_call(self, predecessor, cookie):
        try:
            self._browser_request(predecessor, 'POST', '/api/upgrade', {}, cookie)
        except local_client.LocalClientError:
            pass

    def _wait_for_marker(self, files, name):
        return wait_until(lambda: platform_io.read_private_json(files / name))

    def _stop_job(self, cli, env, files, phase, predecessor, replace=None):
        cli_env = dict(env, PYTHONPATH=os.pathsep.join((str(files), str(cli), str(ROOT))))
        with subprocess.Popen(self._command(cli, 'stop'), env=cli_env, cwd=self.tmp,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as command:
            try:
                snapshot = self._wait_for_marker(files, 'stop-snapshot')
                self.assertEqual(Path(snapshot['bundle']), cli.resolve())
                if phase.startswith('stale'):
                    self.assertEqual(snapshot['pid'], predecessor['pid'])
                    (files / 'allow-cutover').touch()
                    wait_until((files / 'published').exists)
                    (files / 'send-stop').touch()
                if replace is not None:
                    wait_until((files / 'candidate-reaped').exists)
                    replace()
                    (files / 'continue-cleanup').touch()
                _out, _err = command.communicate(timeout=scaled(20))
            finally:
                if command.poll() is None:
                    command.kill()
                    command.wait(timeout=scaled(5))
        return snapshot['pid'], command.returncode, json.loads(_out)

    def _assert_orphan_resolves(self, files, phase, old, reaper, predecessor, candidate, cookie):
        primary = lifecycle.read_server(self.home)
        expected_pid = candidate['pid'] if phase == 'parent_after' else old.pid
        self.assertEqual(primary['pid'], expected_pid)
        old.kill()
        reaper.join(timeout=scaled(5))
        self.assertFalse(reaper.is_alive())

        # The orphan must resolve the dead owner's record even if an unrelated reader now holds the lock.
        with platform_io.server_lock(lifecycle.lock_path(self.home)):
            (files / 'observe-publication').touch()
            if phase == 'parent_before':
                wait_until(lambda: not platform_io.pid_alive(candidate['pid']))
                self.assertEqual(lifecycle.read_server(self.home), predecessor)
                return
            result = self._wait_for_marker(files, 'stop_race-confirmation')
            self.assertEqual((result['confirmation'], result['confirmation_cookie'], result['reconnect']), (200, False, 200))
            self.assertEqual(self._browser_request(candidate, 'GET', '/api/session', cookie=cookie)[0], 200)
            self.assertTrue(platform_io.pid_alive(candidate['pid']))
            self.assertEqual(lifecycle.read_server(self.home), primary)

    def _exercise(self, cli, phase):
        files = self.tmp / (cli.name + '-' + phase)
        files.mkdir()
        write_sitecustomize(files, OPENER_FIXTURE + INTERLOCKS)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(files), str(ROOT))),
                   UI_FIXTURE_OPEN_FILES=str(files), UI_FIXTURE_OPEN_MODE='stop_race',
                   UI_FIXTURE_STOP_PHASE=phase, UI_FIXTURE_STOP_BUNDLE=str(ROOT))
        old = subprocess.Popen(self._command(ROOT, 'serve', '--read-only'), cwd=self.tmp, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Match normal process reaping while the CLI polls the predecessor PID.
        reaper = threading.Thread(target=old.wait, daemon=True)
        reaper.start()
        replacement = replacement_record = None

        def start_replacement():
            nonlocal replacement, replacement_record
            replacement = subprocess.Popen(self._command(ROOT, 'serve', '--read-only'), cwd=self.tmp,
                                           env=dict(os.environ, PYTHONPATH=str(ROOT)),
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            replacement_record = wait_until(lambda: lifecycle.running(self.home)[0])
            self.assertEqual(replacement_record['pid'], replacement.pid)

        with ThreadPoolExecutor(max_workers=1) as workers:
            try:
                predecessor = wait_until(lambda: lifecycle.running(self.home)[0])
                self.assertEqual(predecessor['pid'], old.pid)
                status, offer = local_client.control(predecessor, 'POST', '/api/internal/code', {'ttlSeconds': 60})
                self.assertEqual(status, 200)
                status, headers, _ = self._browser_request(predecessor, 'POST', '/api/auth/exchange',
                                                           {'code': offer['code']})
                self.assertEqual(status, 200)
                cookie = headers['set-cookie'][0].split(';', 1)[0]
                platform_io.write_private_json(files / 'cookie.json', {'cookie': cookie})
                upgraded = workers.submit(self._upgrade_call, predecessor, cookie)
                if phase.startswith('stale') or phase == 'parent_before':
                    wait_until((files / 'at-cutover').exists)
                elif phase in ('published', 'parent_after'):
                    wait_until((files / 'published').exists)
                else:
                    wait_until((files / 'at-ready').exists)
                candidate = self._wait_for_marker(files, 'candidate')
                self.assertTrue(platform_io.pid_alive(old.pid))
                self.assertTrue(platform_io.pid_alive(candidate['pid']))
                code, _, result = self._browser_request(predecessor, 'GET', '/api/session', cookie=cookie)
                self.assertEqual(code, 200)
                self.assertTrue(json.loads(result)['readOnly'])
                if phase in ('parent_before', 'parent_after'):
                    self._assert_orphan_resolves(files, phase, old, reaper, predecessor, candidate, cookie)
                    upgraded.result(timeout=scaled(5))
                    return
                if phase != 'published':
                    self.assertEqual(self._browser_request(candidate, 'GET', '/api/session', cookie=cookie)[0], 401)
                replace = start_replacement if phase == 'stale_new_record' else None
                snapshot, code, result = self._stop_job(cli, env, files, phase, predecessor, replace)
                self.assertEqual((code, result), (0, {'stopped': True, 'how': 'shutdown'}))
                self.assertEqual(snapshot, candidate['pid'] if phase == 'published' else old.pid)
                self.assertFalse(platform_io.pid_alive(old.pid))
                self.assertFalse(platform_io.pid_alive(candidate['pid']))
                if phase in ('stale_forced_exit', 'stale_force_kill', 'stale_new_record'):
                    self.assertTrue((files / 'candidate-before-clear').exists())
                if phase == 'stale_force_kill':
                    self.assertEqual(self._wait_for_marker(files, 'candidate-reaped')['returncode'], -signal.SIGKILL)
                record = lifecycle.read_server(self.home)
                if replacement is None:
                    self.assertIsNone(record and record['pid'], 'a stopped server left a published record')
                else:
                    self.assertIsNone(replacement.poll())
                    self.assertTrue(record == replacement_record, 'replacement server record changed')
                self.assertEqual(list(platform_io.ui_dir(self.home).glob('upgrade-*')), [])
                (files / 'allow-retirement').touch()
                upgraded.result(timeout=scaled(5))
            finally:
                for marker in ('allow-ready', 'allow-cutover', 'allow-retirement', 'send-stop',
                               'observe-publication', 'continue-cleanup'):
                    (files / marker).touch()
                if replacement is not None and replacement.poll() is None:
                    replacement.terminate()
                    replacement.wait(timeout=scaled(5))
                known = platform_io.read_private_json(files / 'candidate')
                for pid in (old.pid, known['pid'] if known else None):
                    if pid is not None and platform_io.is_ui_server(pid, str(ROOT)):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                reaper.join(timeout=scaled(5))
                record = lifecycle.read_server(self.home)
                if record is not None:
                    lifecycle.clear_server(self.home, record['instanceNonce'])

    def test_stop_before_activation_cannot_report_success_with_other_server_alive(self):
        for cli in (ROOT, old_bundle('v1.1.10')):
            with self.subTest(cli=cli.name):
                self._exercise(cli, 'preparing')

    def test_stop_of_old_snapshot_after_cutover_stops_the_successor(self):
        for cli in (ROOT, old_bundle('v1.1.10')):
            with self.subTest(cli=cli.name):
                self._exercise(cli, 'stale')

    def test_old_snapshot_stop_clears_record_when_successor_exits_before_cleanup(self):
        for cli in (ROOT, old_bundle('v1.1.10')):
            with self.subTest(cli=cli.name):
                self._exercise(cli, 'stale_forced_exit')

    def test_old_snapshot_stop_preserves_record_of_a_newer_process(self):
        self._exercise(ROOT, 'stale_new_record')

    def test_old_snapshot_stop_clears_record_after_force_kill(self):
        self._exercise(ROOT, 'stale_force_kill')

    def test_stop_of_new_snapshot_after_publication_retires_the_predecessor(self):
        for cli in (ROOT, old_bundle('v1.1.10')):
            with self.subTest(cli=cli.name):
                self._exercise(cli, 'published')

    def test_parent_death_before_replace_withdraws_without_publishing(self):
        self._exercise(ROOT, 'parent_before')

    def test_parent_death_after_replace_preserves_live_publication(self):
        self._exercise(ROOT, 'parent_after')
