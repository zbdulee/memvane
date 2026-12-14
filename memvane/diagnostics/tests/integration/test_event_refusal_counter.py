import errno
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from memvane.diagnostics import event_log
from memvane.diagnostics import refusal_counter
from memvane.kernel import atomic_rename
from tests.support.case import FixtureCase, scaled


ROOT = Path(__file__).resolve().parents[4]
RELEASE = 'v1.1.16'
RELEASE_FILES = (
    'memvane/__init__.py', 'memvane/diagnostics/__init__.py',
    'memvane/diagnostics/event_log.py', 'memvane/diagnostics/types.py',
    'memvane/kernel/__init__.py', 'memvane/kernel/memvane_version.py',
    'plugin.json', 'scripts/release_smoke_aged.py',
)
REFUSE = '''
import sys
from memvane.diagnostics import event_log
assert not event_log.emit('gate', state_root=sys.argv[1])
'''


class RefusalCounterTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.state = self.home / '.local/state/memvane/v2/installs/fixture'
        self.state.mkdir(parents=True, mode=0o700)
        self.counter = self.state / event_log.REFUSED_NAME
        self.log = self.state / event_log.NAME

    def child(self, code, cwd=ROOT):
        result = subprocess.run([sys.executable, '-B', '-c', code, str(self.state)], cwd=cwd,
                                capture_output=True, text=True, timeout=scaled(10))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_readers_see_complete_snapshots_and_concurrent_writer_drops_once(self):
        self.log.symlink_to(self.tmp / 'absent')
        self.assertFalse(event_log.emit('gate', state_root=self.state))
        original = self.counter.read_bytes()
        real_replace = os.replace

        def around_replace(src, dst, **dirs):
            self.assertEqual(json.loads(self.counter.read_bytes())['refused'], 1)
            self.child(REFUSE)
            self.assertEqual(self.counter.read_bytes(), original)
            real_replace(src, dst, **dirs)
            self.child(REFUSE)
            self.assertEqual(json.loads(self.counter.read_bytes())['refused'], 2)

        with patch.object(event_log.os, 'replace', side_effect=around_replace) as replace:
            self.assertFalse(event_log.emit('gate', state_root=self.state))
        self.assertEqual(replace.call_count, 1)
        self.assertEqual(event_log.inspect(self.state)['refused'], 2)
        self.child(REFUSE)
        self.assertEqual(event_log.inspect(self.state)['refused'], 3)
        self.assertEqual(event_log.read(self.state), [])

    def test_first_publish_falls_back_to_link_without_overwriting(self):
        self.log.symlink_to(self.tmp / 'absent')
        temp = self.state / refusal_counter.REFUSED_TEMP
        for unavailable in (
            OSError(errno.EXDEV, 'fixture'), OSError(errno.ENOTSUP, 'fixture'),
            OSError(errno.EINVAL, 'fixture'), atomic_rename.AtomicRenameUnavailable('fixture'),
            ValueError('reader_atomic_create_unavailable'),
        ):
            with self.subTest(error=unavailable):
                with patch.object(atomic_rename, 'rename_noreplace', side_effect=unavailable):
                    self.assertFalse(event_log.emit('gate', state_root=self.state))
                self.assertEqual(event_log.inspect(self.state)['refused'], 1)
                info = self.counter.stat()
                self.assertEqual(info.st_mode & 0o777, 0o600)
                self.assertEqual(info.st_nlink, 1)
                self.assertFalse(temp.exists())
                self.counter.unlink()

        with patch.object(atomic_rename, 'rename_noreplace', side_effect=OSError(errno.EXDEV, 'fixture')):
            self.assertFalse(event_log.emit('gate', state_root=self.state))
        seed = self.tmp / 'released-counter'
        self.counter.rename(seed)
        before, inode = seed.read_bytes(), seed.stat().st_ino

        def competing_create(*args):
            seed.rename(self.counter)
            raise OSError(errno.EXDEV, 'fixture')

        with patch.object(atomic_rename, 'rename_noreplace', side_effect=competing_create):
            self.assertFalse(event_log.emit('gate', state_root=self.state))
        self.assertEqual((self.counter.read_bytes(), self.counter.stat().st_ino), (before, inode))
        self.assertFalse(temp.exists())

    def test_failed_replace_preserves_previous_complete_snapshot(self):
        self.log.symlink_to(self.tmp / 'absent')
        real_write = os.write

        def short_write(fd, data):
            return real_write(fd, data[:1])

        with patch.object(event_log.os, 'write', side_effect=short_write):
            self.assertFalse(event_log.emit('gate', state_root=self.state))
        self.assertFalse(self.counter.exists())
        self.assertFalse(event_log.emit('gate', state_root=self.state))
        before = self.counter.read_bytes()
        with patch.object(event_log.os, 'replace', side_effect=OSError('fixture failure')) as replace:
            self.assertFalse(event_log.emit('gate', state_root=self.state))
        self.assertEqual(replace.call_count, 1)
        self.assertEqual(self.counter.read_bytes(), before)

        with patch.object(event_log.os, 'write', side_effect=short_write):
            self.assertFalse(event_log.emit('gate', state_root=self.state))
        self.assertEqual(self.counter.read_bytes(), before)

    def test_released_writer_and_readers_share_extended_counter(self):
        bundle = self.tmp / 'release'
        for name in RELEASE_FILES:
            target = bundle / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.check_output(['git', 'show', f'{RELEASE}:{name}'], cwd=ROOT))

        self.log.symlink_to(self.tmp / 'absent')
        self.child(REFUSE, cwd=bundle)
        self.assertEqual(event_log.inspect(self.state)['refused'], 1)
        self.log.unlink()
        with (self.state / event_log.LOCK_NAME).open('r+b') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.child(REFUSE)

        info = event_log.inspect(self.state)
        self.assertEqual(info['refused'], 2)
        self.assertEqual(info['lastRefusal']['reason'], 'events_lock_busy')
        self.assertEqual(info['lastNonBusyRefusal']['reason'], 'events_not_regular')
        self.assertEqual(event_log.read(self.state), [])
        old = self.child('''
import json, runpy, sys
from pathlib import Path
from memvane.diagnostics import event_log
assert Path(event_log.__file__).is_relative_to(Path.cwd())
reader = {}
exec(runpy.run_path('scripts/release_smoke_aged.py')['_READ_REMOTE'], reader)
count = reader['refused_count']('fixture')
_, gap, _ = reader['log_span']([], {'stable': True, 'refused': count}, [], [], [], [], 300, 0, 1)
print(json.dumps([event_log.inspect(sys.argv[1]), count, gap]))
''', cwd=bundle)
        legacy, q1_count, gap = json.loads(old)
        self.assertEqual((legacy['writable'], legacy['refused'], q1_count), (True, 2, 2))
        self.assertEqual(legacy['lastRefusal']['reason'], 'events_lock_busy')
        self.assertEqual(gap, 'the product refused log writes after the pin (1 -> 2)')

        logs = ROOT / 'skills/logs/scripts/logs.py'
        summary = subprocess.check_output([sys.executable, '-B', str(logs), '--state-root',
                                           str(self.state)], text=True, timeout=scaled(10))
        self.assertIn('last events_lock_busy at ', summary)
        self.assertIn('last non-busy events_not_regular at ', summary)

        self.log.symlink_to(self.tmp / 'absent')
        self.child(REFUSE, cwd=bundle)
        self.assertEqual(event_log.inspect(self.state)['refused'], 3)
