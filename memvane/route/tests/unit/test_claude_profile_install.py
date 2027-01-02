"""Claude install records written through a profile's ``plugins`` link (selection and account-wide roots)."""
import json
import os
import unittest
from unittest import mock

from memvane.route import host_bundles
from tests.support.case import FixtureCase

MARKET, VERSION = 'market', '1.1.19'
IDENT = 'memvane@' + MARKET


class ClaudeProfileInstallTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project, self.other = self.tmp / 'project', self.tmp / 'other'
        self.project.mkdir()
        self.other.mkdir()
        self.plugins = self.home / '.claude/plugins'
        self.root = self.plugins / 'cache' / MARKET / 'memvane' / VERSION
        self.root.mkdir(parents=True)
        (self.plugins / 'known_marketplaces.json').write_text(json.dumps({
            MARKET: {'source': {'source': 'github', 'repo': 'example/memvane'}}}))

    def through(self, name, target=None):
        link = self.home / 'profiles' / name / 'home/plugins'
        link.parent.mkdir(parents=True)
        link.symlink_to(self.plugins if target is None else target)
        return str(link / 'cache' / MARKET / 'memvane' / VERSION)

    def row(self, path, **extra):
        return {'scope': 'user', 'version': VERSION, 'installPath': path, **extra}

    def record(self, *rows):
        (self.plugins / 'installed_plugins.json').write_text(json.dumps({'version': 2, 'plugins': {IDENT: list(rows)}}))

    def select(self, *rows):
        listing = [{'id': IDENT, 'enabled': True, **row} for row in rows]
        return host_bundles.select_host_bundles('claude', listing, self.home, self.project, single=True)

    def test_a_record_through_a_profile_selects_the_real_folder(self):
        row = self.row(self.through('a'))
        self.record(row)
        self.assertEqual(host_bundles.claude_load_roots(self.home), [self.root])
        self.assertEqual([found[0] for found in self.select(row)], [self.root])

    def test_a_listing_recorded_before_another_profile_rewrote_the_record_still_matches(self):
        first, second, plain = self.row(self.through('a')), self.row(self.through('b')), self.row(str(self.root))
        for listed, recorded in ((first, second), (plain, second), (second, plain)):
            with self.subTest(listed=listed['installPath'], recorded=recorded['installPath']):
                self.record(recorded)
                self.assertEqual(self.select(listed)[0][0], self.root)

    def test_one_install_recorded_twice_stays_refused(self):
        first, second = self.row(self.through('a')), self.row(self.through('b'))
        self.record(first, second)
        with self.assertRaisesRegex(ValueError, 'history_project_claude_record_missing'):
            self.select(first)
        with self.assertRaisesRegex(ValueError, 'history_project_claude_ambiguous'):
            self.select(first, second)

    def test_an_install_of_another_project_is_recognised_through_either_profile(self):
        mine = self.row(str(self.root))
        foreign = dict(scope='project', projectPath=str(self.other))
        listed, recorded = self.row(self.through('a'), **foreign), self.row(self.through('b'), **foreign)
        self.record(mine, recorded)
        self.assertEqual([found[0] for found in self.select(mine, listed)], [self.root])
        self.record(mine, {**recorded, 'installPath': self.through('away', target=self.tmp)})
        with self.assertRaisesRegex(ValueError, 'history_project_claude_record_changed'):
            self.select(mine, listed)

    def test_a_path_that_leads_elsewhere_or_nowhere_is_refused(self):
        outside = self.tmp / 'outside'
        (outside / 'cache' / MARKET / 'memvane' / VERSION).mkdir(parents=True)
        (self.plugins / 'cache/alias').symlink_to(self.plugins / 'cache' / MARKET)
        for path in (self.through('away', target=outside), self.through('dangling', target=self.tmp / 'gone'),
                     str(self.plugins / 'cache/alias/memvane' / VERSION), str(self.root.parent)):
            with self.subTest(path=path):
                row = self.row(path)
                self.record(row)
                for action in (lambda: host_bundles.claude_load_roots(self.home), lambda: self.select(row)):
                    with self.assertRaisesRegex(ValueError, 'history_claude_inventory_unsafe'):
                        action()

    def test_a_record_without_a_version_is_refused_with_the_fixed_code(self):
        row = self.row(str(self.root))
        del row['version']
        self.record(row)
        with self.assertRaisesRegex(ValueError, 'history_claude_inventory_unsafe'):
            host_bundles.claude_load_roots(self.home)

    def test_a_record_file_written_while_it_is_read_is_refused(self):
        self.record(self.row(self.through('a')))
        path, real, calls = self.plugins / 'installed_plugins.json', os.read, []

        def read(fd, size):
            chunk = real(fd, size)
            if not calls:
                calls.append(1)
                with open(path, 'a') as out:
                    out.write(' ')
            return chunk
        with mock.patch.object(os, 'read', side_effect=read):
            with self.assertRaisesRegex(ValueError, 'history_claude_inventory_unsafe'):
                host_bundles.claude_load_roots(self.home)
        self.assertEqual(calls, [1])


if __name__ == '__main__':
    unittest.main()
