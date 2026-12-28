"""``bundle_evidence``: one ``O_NOFOLLOW`` fd, a bounded read, the same identity after it."""
from __future__ import annotations

import os
import unittest

from memvane.route.host_bundles import bundle_evidence
from tests.support.case import FixtureCase


def _identity(path):
    info = os.lstat(path)
    return info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read(path, *, strict, **options):
    return bundle_evidence(path, strict=strict, include_dev=True, **options)


class BundleEvidence(FixtureCase):
    def setUp(self):
        super().setUp()
        self.path = self.tmp / 'types.py'
        self.path.write_bytes(b'LOCAL_LEARNING_OVERLAY = 1\n')

    def assert_unreadable(self, path, **options):
        with self.assertRaisesRegex(ValueError, 'bundle_settings_unreadable'):
            _read(path, strict=True, **options)

    def test_regular_file_reads_whole_with_its_identity(self):
        found = _read(self.path, strict=True)
        self.assertEqual(found, (_identity(self.path), self.path.read_bytes()))
        self.assertEqual(_read(self.path, strict=False), found)
        for strict in (True, False):
            self.assertIsNone(_read(self.tmp / 'missing', strict=strict))

    def test_file_growing_while_read_is_unreadable(self):
        grown = []

        def growing(fd, size):
            data = os.read(fd, size)
            if not grown:
                grown.append(True)
                with open(self.path, 'ab') as stream:
                    stream.write(b'# appended while read\n')
            return data

        self.assert_unreadable(self.path, read_fn=growing)
        grown.clear()
        self.assertEqual(_read(self.path, strict=False, read_fn=growing), (_identity(self.path), b''))

    def test_oversized_file_is_unreadable_and_never_read(self):
        reads = []

        def counted(fd, size):
            reads.append(size)
            return os.read(fd, size)

        self.assert_unreadable(self.path, limit=8, read_fn=counted)
        self.assertEqual(_read(self.path, strict=False, limit=8, read_fn=counted)[1], b'')
        self.assertEqual(reads, [])

    def test_path_under_a_file_is_absent(self):
        self.assertIsNone(_read(self.path / 'memvane/settings/types.py', strict=False))

    def test_link_fifo_and_directory_are_identity_only_and_never_block(self):
        link, fifo = self.tmp / 'link.py', self.tmp / 'fifo'
        link.symlink_to(self.path)
        os.mkfifo(fifo, 0o600)
        for node in (link, fifo, self.tmp):
            with self.subTest(node=node.name):
                self.assertEqual(_read(node, strict=False), (_identity(node), b''))
                self.assert_unreadable(node)


if __name__ == '__main__':
    unittest.main()
