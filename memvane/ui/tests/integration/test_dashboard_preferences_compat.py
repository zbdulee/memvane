"""Mixed dashboard preference writes with the three previous release bundles."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest import mock

from memvane.ui import platform_io, preferences
from memvane.ui.tests.tagged_bundles import old_bundle
from tests.support.case import FixtureCase, scaled, wait_until

TAGS = ('v1.1.12+rev.3', 'v1.1.13', 'v1.1.14')
LOCKED_TAGS = frozenset(('v1.1.12+rev.3', 'v1.1.13', 'v1.1.14'))
PAUSED_WRITER = """
from pathlib import Path
import sys
from unittest import mock
from memvane.ui import platform_io, preferences

write = platform_io.write_private_json

def pause(path, value):
    Path(sys.argv[1]).touch()
    assert sys.stdin.readline().strip() == 'continue'
    write(path, value)

with mock.patch.object(platform_io, 'write_private_json', pause):
    preferences.update({'idleShutdownMinutes': int(sys.argv[2])})
"""


class DashboardPreferencesCompat(FixtureCase):
    def old_cli(self, bundle, *args):
        cli = bundle / 'entry' / 'run.py'
        completed = subprocess.run([sys.executable, '-B', str(cli), 'ui', 'pref', *args],
                                   cwd=bundle, env=self.child_env(), capture_output=True,
                                   text=True, timeout=scaled(20), check=True)
        return json.loads(completed.stdout)

    def child_env(self):
        return {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}

    def test_legacy_readers_and_writers_share_the_original_preferences(self):
        for tag in TAGS:
            with self.subTest(tag=tag):
                bundle = old_bundle(tag)
                self.old_cli(bundle, '--idle-minutes', '48', '--auto-open', 'on')
                preferences.update({'feedbackCommentsEnabled': True, 'readOnlyDefault': False}, self.home)
                path = preferences.preferences_path(self.home)
                old = self.old_cli(bundle)
                self.assertEqual(old['status'], 'ok')
                self.assertEqual((old['preferences']['idleShutdownMinutes'], old['preferences']['readOnlyDefault']),
                                 (48, False))
                self.assertNotIn('feedbackCommentsEnabled', json.loads(path.read_bytes()))
                self.old_cli(bundle, '--cooldown-minutes', '17')
                current, _ = preferences.load(self.home)
                self.assertEqual((current['autoOpenOnSessionStart'], current['autoOpenCooldownMinutes'],
                                  current['feedbackCommentsEnabled']), (True, 17, True))

    def test_concurrent_opt_in_and_legacy_write_do_not_touch_the_same_file(self):
        for tag in TAGS:
            with self.subTest(tag=tag):
                bundle = old_bundle(tag)
                self.old_cli(bundle, '--idle-minutes', '20')
                preferences.update({'feedbackCommentsEnabled': False}, self.home)
                path = preferences.preferences_path(self.home)
                before = path.read_bytes()
                ready = self.tmp / (tag + '-ready')
                with subprocess.Popen([sys.executable, '-B', '-c', PAUSED_WRITER, str(ready), '50'],
                                      cwd=bundle, env=self.child_env(), stdin=subprocess.PIPE, text=True) as old:
                    try:
                        wait_until(ready.is_file)
                        if tag in LOCKED_TAGS:
                            errors = []
                            worker = threading.Thread(
                                target=lambda: errors.append(preferences.update({'feedbackCommentsEnabled': True}, self.home)),
                            )
                            worker.start()
                            self.assertEqual(path.read_bytes(), before)
                            old.communicate('continue\n', timeout=scaled(20))
                            worker.join(timeout=scaled(20))
                            self.assertFalse(worker.is_alive())
                            self.assertEqual(len(errors), 1)
                        else:
                            preferences.update({'feedbackCommentsEnabled': True}, self.home)
                            self.assertEqual(path.read_bytes(), before)
                            old.communicate('continue\n', timeout=scaled(20))
                        self.assertEqual(old.returncode, 0)
                    finally:
                        if old.poll() is None:
                            old.kill()
                current, _ = preferences.load(self.home)
                self.assertEqual((current['idleShutdownMinutes'], current['feedbackCommentsEnabled']), (50, True))

    def test_failed_opt_in_never_enables_comments_and_retry_consumes_both_changes(self):
        bundles = [old_bundle(tag) for tag in TAGS]
        self.old_cli(bundles[0], '--idle-minutes', '25')
        real_write = platform_io.write_private_json

        def fail_feedback(path, value):
            if Path(path).name == 'feedback-preferences.json':
                raise OSError('fixture failure')
            real_write(path, value)

        changes = {'readOnlyDefault': False, 'feedbackCommentsEnabled': True}
        with mock.patch.object(platform_io, 'write_private_json', side_effect=fail_feedback):
            with self.assertRaisesRegex(OSError, 'fixture failure'):
                preferences.update(changes, self.home)
        self.assertFalse(preferences.load(self.home)[0]['feedbackCommentsEnabled'])
        for bundle in bundles:
            old = self.old_cli(bundle)
            self.assertEqual(old['status'], 'ok')
            self.assertFalse(old['preferences']['readOnlyDefault'])
            self.assertEqual(old['preferences']['idleShutdownMinutes'], 25)
        self.assertTrue(preferences.update(changes, self.home)['feedbackCommentsEnabled'])

    def test_inline_opt_in_is_off_and_cleaned_without_losing_legacy_fields(self):
        bundle = old_bundle(TAGS[0])
        self.old_cli(bundle, '--idle-minutes', '42')
        path = preferences.preferences_path(self.home)
        platform_io.write_private_json(path, {**json.loads(path.read_bytes()), 'feedbackCommentsEnabled': True})
        current, status = preferences.load(self.home)
        self.assertEqual((current['feedbackCommentsEnabled'], current['idleShutdownMinutes'], status), (False, 42, 'ok'))
        preferences.update({'feedbackCommentsEnabled': True}, self.home)
        self.assertEqual(self.old_cli(bundle)['preferences']['idleShutdownMinutes'], 42)
