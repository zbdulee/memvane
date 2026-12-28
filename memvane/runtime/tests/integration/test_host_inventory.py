"""Real processes and a fake PATH in the isolated wake queue."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import threading
from unittest.mock import patch

from memvane.runtime import host_bundle as host, runtime_work
from tests.support.case import FixtureCase, scaled

CHILD = """
import os, sys
from unittest.mock import patch
from memvane.runtime import host_bundle as host
def stop(*args):
    os._exit(33)
if sys.argv[2] == 'kill':
    host._host_listing = stop
with patch('time.time', return_value=float(sys.argv[1])):
    print(host.background_installed())
"""


class Inventory(FixtureCase):
    def setUp(self):
        super().setUp()
        self.git = shutil.which('git')
        self.bin = self.home / 'bin'
        self.bin.mkdir(mode=0o700)
        self.codex = self.bin / 'codex'
        self.count = self.home / 'calls'
        self.answer = self.home / 'answer'
        self.codex.write_text('#!/bin/sh\necho call >> "$HOME/calls"\n/bin/cat "$HOME/answer" 2>/dev/null\n')
        self.codex.chmod(0o700)
        self.records = self.home / '.claude/plugins/installed_plugins.json'
        self.records.parent.mkdir(parents=True)
        (self.home / '.codex').mkdir()
        env = patch.dict(os.environ, PATH=str(self.bin), CODEX_HOME=str(self.home / '.codex'),
                         CLAUDE_CONFIG_DIR=str(self.home / '.claude'), HERMES_HOME=str(self.home / '.hermes'))
        env.start()
        self.addCleanup(env.stop)
        self.cache = runtime_work.WakeQueue().root / 'runtime-host-inventory.json'
        saved = patch.dict(host._BACKGROUND_INVENTORY, until=0, root=None, failures=0)
        saved.start()
        self.addCleanup(saved.stop)

    def worker(self, now=10000, kill=False):
        result = subprocess.run([sys.executable, '-B', '-c', CHILD, str(now), 'kill' if kill else 'run'],
                                cwd=Path(__file__).resolve().parents[4], capture_output=True, text=True,
                                timeout=scaled(20))
        self.assertEqual(result.returncode, 33 if kill else 0, result.stderr)
        return result.stdout.strip()

    def calls(self):
        return len(self.count.read_text().splitlines()) if self.count.exists() else 0

    def entry(self):
        self.assertTrue(self.cache.is_file())
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)
        return max(json.loads(self.cache.read_text()).values(), key=lambda x: x['at'])

    def test_ten_worker_processes_run_one_failed_listing(self):
        path = self.tmp / 'runtime_work.py'
        path.write_bytes(subprocess.check_output([
            self.git, '-C', str(Path(__file__).resolve().parents[4]), 'show', 'v1.1.18:memvane/runtime/runtime_work.py']))
        old = runpy.run_path(str(path))['WakeQueue']()
        self.assertEqual(old.offer('laya-compile', str(self.home), delay=30), 'queued')
        before = old.pending()
        self.assertEqual(len(before), 1)
        self.assertEqual([self.worker() for _ in range(10)], ['None'] * 10)
        self.assertEqual(runtime_work.WakeQueue().pending(), before)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.entry()['failure'], 'host_listing_failed')

    def test_concurrent_processes_run_one_listing(self):
        gate = threading.Barrier(8)
        def run(_):
            gate.wait(timeout=scaled(10))
            return self.worker()
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(run, range(8))), ['None'] * 8)
        self.assertEqual(self.calls(), 1)

    def test_a_shared_failure_backs_off_60_300_3600_across_processes(self):
        for n, offset in enumerate((0, 60, 360, 3960), 1):
            if n > 1:
                self.worker(10000 + offset - 1)
            self.assertEqual(self.calls(), n-1)
            self.worker(10000 + offset)
            self.assertEqual(self.calls(), n)
            self.assertEqual(self.entry()['failures'], n)

    def test_a_killed_listing_holds_300_seconds_then_runs_once(self):
        self.worker(kill=True)
        self.worker(10299)
        self.assertEqual(self.calls(), 0)
        self.worker(10300)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.entry()['failures'], 2)

    def test_a_changed_host_record_or_executable_starts_a_new_entry(self):
        settings = self.home / '.claude/settings.json'
        target = self.home / 'settings'
        settings.symlink_to(target)
        self.worker()
        for n, path in enumerate((self.home / '.codex/config.toml', self.records, target, target,
                                  self.codex, self.home / '.hermes/config.yaml'), 2):
            path.parent.mkdir(exist_ok=True)
            with path.open('a') as stream:
                stream.write(f'# change {n}\n')
            self.worker(10000+n)
            self.worker(10000+n)
            self.assertEqual((self.calls(), self.entry()['failures']), (n, 1))

    def test_a_reboot_device_number_keeps_the_shared_answer(self):
        identity = host._identity
        self.worker()
        def changed(path):
            return (999999, *identity(path)[1:])
        with patch.object(host, '_identity', changed), patch('time.time', return_value=10001):
            host.background_installed()
        self.assertEqual(self.calls(), 1)

    def test_clock_steps_and_corrupt_files_cost_one_listing(self):
        self.worker()
        self.worker(6161)
        self.assertEqual(self.calls(), 1)
        self.worker(6159)
        self.assertEqual(self.calls(), 2)
        self.answer.write_text('{"installed":[]}')
        self.worker(10000)
        self.worker(9701)
        self.assertEqual(self.calls(), 3)
        self.worker(9699)
        self.assertEqual(self.calls(), 4)
        for n, bad in enumerate((b'broken', b'{"bad":{}}'), 5):
            self.cache.write_bytes(bad)
            self.worker()
            self.worker()
            self.assertEqual(self.calls(), n)

    def test_a_shared_root_that_is_gone_is_listed_again(self):
        self.answer.write_text('{"installed":[]}')
        root = self.home / '.hermes/plugins/memvane'
        (root / 'entry').mkdir(parents=True)
        (root / 'plugin.json').write_text('{"name":"memvane","version":"1.1.18"}')
        (root / 'entry/run.py').touch()
        (self.home / '.hermes/config.yaml').write_text('plugins:\n  enabled:\n    - memvane\n')
        self.assertEqual([self.worker(), self.worker()], [str(root)]*2)
        self.assertEqual(self.calls(), 1)
        (root / 'entry/run.py').unlink()
        self.assertEqual(self.worker(), 'None')
        self.assertEqual(self.calls(), 2)

    def test_a_shared_absence_starts_the_grace_in_each_process(self):
        self.answer.write_text('{"installed":[]}')
        self.worker()
        queue = runtime_work.WakeQueue()
        bundle = host.BundleIdentity(self.home / 'gone')
        with patch.dict(os.environ, MEMVANE_TEST_RUNTIME_ROOT='', QMD_SETUP_GUARD_FIXTURE='0'), \
                patch('memvane.kernel.memvane_execution_guard.installed_plugin_root', return_value=True), \
                patch.object(runtime_work, 'WakeQueue', return_value=queue), \
                patch('time.time', return_value=10500), patch('time.monotonic', return_value=1) as clock:
            self.assertFalse(bundle.uninstalled())
            self.assertEqual(host._BACKGROUND_INVENTORY['absentSince'], 1)
            clock.return_value = 301
            self.assertTrue(bundle.uninstalled())
        self.assertEqual(self.calls(), 1)

    def test_an_uninstalled_copy_never_touches_the_shared_file(self):
        with patch.dict(os.environ, MEMVANE_TEST_RUNTIME_ROOT='', QMD_SETUP_GUARD_FIXTURE='0'):
            for _ in range(2):
                host.background_installed()
            self.assertEqual(self.calls(), 1)
            self.assertFalse(self.cache.exists())
        self.worker()
        self.assertTrue(self.cache.exists())
        # An unusable cache path also retains the in-process failure backoff.
        self.cache.unlink()
        self.cache.mkdir()
        for _ in range(2):
            host.background_installed()
        self.assertEqual(self.calls(), 3)

    def test_busy_queue_defers_instead_of_listing(self):
        with runtime_work.WakeQueue().connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.worker(), 'None')
        self.assertEqual(self.calls(), 0)
        self.worker()
        self.assertEqual(self.calls(), 1)

    def test_listing_timeout_is_reported_once_and_no_hook_reads_the_cache(self):
        with patch.object(host.subprocess, 'run', side_effect=subprocess.TimeoutExpired('codex', 120)) as run:
            host.background_installed()
            host.background_installed()
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.kwargs['timeout'], 120)
        self.assertEqual(self.entry()['failure'], 'host_listing_timeout')
        bundle = host.BundleIdentity(self.home)
        self.assertEqual(bundle.take_listing_failure()['reason'], 'host_listing_timeout')
        self.assertIsNone(bundle.take_listing_failure())
        with patch.object(runtime_work.WakeQueue, 'connect', side_effect=AssertionError('unexpected queue')):
            host.fast_installed()

    def test_only_lock_errors_defer_a_local_listing(self):
        from memvane.runtime import host_inventory
        locked = host_inventory._locked
        for reason in ('database is locked', 'database table is locked: wakes', 'database is busy',
                       'database or disk is full', 'attempt to write a readonly database',
                       'disk I/O error', 'unable to open database file'):
            busy = 'locked' in reason or 'busy' in reason
            stages = ('reserve', 'store', 'report') if reason in ('database is locked', 'disk I/O error') else ('reserve',)
            for stage in stages:
                with self.subTest(reason=reason, stage=stage), patch('time.time', return_value=10000):
                    self.cache.unlink(missing_ok=True)
                    host._BACKGROUND_INVENTORY.clear()
                    error = sqlite3.OperationalError(reason)
                    before = self.calls()
                    if stage == 'report':
                        host.background_installed()
                        with patch.object(host_inventory, '_locked', side_effect=error):
                            self.assertIsNone(host_inventory.take_failure())
                        self.assertEqual(host_inventory.take_failure()['reason'], 'host_listing_failed')
                        self.assertEqual(self.calls() - before, 1)
                        continue
                    effects = [locked(), error] if stage == 'store' else [error]
                    with patch.object(host_inventory, '_locked', side_effect=effects):
                        host.background_installed()
                    wait = busy and stage == 'reserve'
                    self.assertEqual(self.calls() - before, 0 if wait else 1)
                    if not wait:
                        with patch.object(host_inventory, '_locked', side_effect=AssertionError('lost local backoff')):
                            host.background_installed()
                        self.assertEqual(self.calls() - before, 1)

    def test_contention_suspends_only_the_same_absence(self):
        root = self.install('codex')
        queue = runtime_work.WakeQueue()
        for change in ('none', 'stamp', 'present'):
            with self.subTest(change=change), patch('time.time', return_value=10000) as wall, \
                    patch('time.monotonic', return_value=100) as clock:
                self.cache.unlink(missing_ok=True)
                host._BACKGROUND_INVENTORY.clear()
                self.answer.write_text('{"installed":[]}')
                self.assertEqual(host.background_absent_seconds(), 0)
                wall.return_value += 3601
                clock.return_value = 401
                settings = self.home / '.claude/settings.json'
                if change == 'stamp':
                    settings.write_text('{}')
                with queue.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    self.assertIsNone(host.background_absent_seconds())
                    self.assertEqual(host.retire_old_helpers(queue.root, host.BundleIdentity(root), background=True), 0)
                if change == 'stamp':
                    settings.unlink()  # Even a transient stamp change ends the previous observation.
                if change == 'present':
                    self.enable_codex()
                    self.assertEqual(host.background_installed(), root)
                    self.assertIsNone(host.background_absent_seconds())
                    self.answer.write_text('{"installed":[]}')
                    wall.return_value += 3601
                self.assertEqual(host.background_absent_seconds(), 301 if change == 'none' else 0)

    def install(self, name):
        root = self.home / ('.' + name) / 'plugins'
        root = root / 'memvane' if name == 'hermes' else root / 'cache/market/memvane/1.1.18'
        (root / 'entry').mkdir(parents=True)
        (root / 'entry/run.py').touch()
        manifest = '{"name":"memvane","version":"1.1.18"}'
        (root / 'plugin.json').write_text(manifest)
        if name != 'hermes':
            meta = root / ('.' + name + '-plugin')
            meta.mkdir()
            (meta / 'plugin.json').write_text(manifest)
            (root / 'package.json').write_text(manifest)
        return root

    def enable_codex(self):
        self.answer.write_text(json.dumps({'installed': [
            dict(name='memvane', marketplaceName='market', installed=True, enabled=True, version='1.1.18')]}))

    def test_cached_roots_match_the_installation_layout(self):
        for name in ('codex', 'claude', 'hermes'):
            root = self.install(name)
            self.answer.write_text('{"installed":[]}')
            self.records.unlink(missing_ok=True)
            if name == 'codex':
                self.enable_codex()
            elif name == 'claude':
                row = dict(id='memvane@market', version='1.1.18', enabled=True, installPath=str(root))
                self.records.write_text(json.dumps({'plugins': {row['id']: [row]}}))
                cli = self.bin / 'claude'
                cli.write_text("#!/bin/sh\necho '" + json.dumps([row]) + "'\n")
                cli.chmod(0o700)
            else:
                (self.home / '.hermes/config.yaml').write_text('plugins:\n  enabled:\n    - memvane\n')
            with self.subTest(host=name):
                before = self.calls()
                for mode in (0o700, 0o750, 0o755):
                    root.chmod(mode)
                    self.assertEqual(host.background_installed(), root)
                    host._BACKGROUND_INVENTORY.clear()  # Read the shared answer as a new worker.
                    self.assertEqual(host.background_installed(), root)
                self.assertEqual(self.calls() - before, 1)
                root.chmod(0o775)
                self.assertIsNone(host.background_installed())
                self.assertEqual(self.calls() - before, 2)
                self.assertIsNone(host.background_absent_seconds())
            if name != 'hermes':
                with self.subTest(mismatch=name):
                    root.chmod(0o755)
                    self.cache.unlink(missing_ok=True)
                    host._BACKGROUND_INVENTORY.clear()
                    self.assertEqual(host.background_installed(), root)
                    (root / 'plugin.json').write_text('{"name":"memvane","version":"1.1.17"}')
                    self.assertIsNone(host.background_installed())
                    self.assertIsNone(host.background_absent_seconds())
