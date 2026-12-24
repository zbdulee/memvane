"""Project folders are made one level at a time and never above the project root."""
import os
from pathlib import Path
from unittest.mock import patch

from memvane.kernel import paths
from tests.support.case import FixtureCase


class MakeFolder(FixtureCase):
    def test_a_missing_root_is_not_created(self):
        root = self.tmp / 'moved'
        with self.assertRaises(FileNotFoundError):
            paths.make_folder(root, root / '.memvane/compile')
        with self.assertRaises(FileNotFoundError):
            paths.make_compile_folder(root / '.memvane/compile')
        self.assertIsNone(paths.safe_managed_dir(root, '.memvane/wiki'))
        self.assertFalse(root.exists())

    def test_a_move_between_two_levels_is_not_undone(self):
        root, away = self.tmp / 'project', self.tmp / 'away'
        root.mkdir()
        mkdir = Path.mkdir

        def moving(path, *args, **options):
            mkdir(path, *args, **options)
            if path == root / '.memvane':
                os.rename(root, away)

        with patch.object(Path, 'mkdir', moving), self.assertRaises(FileNotFoundError):
            paths.make_folder(root, root / '.memvane/compile')
        self.assertEqual((root.exists(), sorted(item.name for item in away.rglob('*'))), (False, ['.memvane']))

    def test_every_level_gets_the_mode_and_existing_levels_stay(self):
        root = self.tmp / 'project'
        root.mkdir(mode=0o755)
        target = root / '.memvane/compile'
        self.assertEqual(paths.make_folder(root, target, mode=0o700), target)
        self.assertEqual([item.stat().st_mode & 0o777 for item in (target.parent, target)], [0o700, 0o700])
        (target / 'kept').write_text('x')
        self.assertEqual(paths.make_compile_folder(target), target)
        self.assertEqual((target / 'kept').read_text(), 'x')
        with self.assertRaises(ValueError):
            paths.make_folder(root, self.tmp / 'outside')
