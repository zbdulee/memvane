"""A Claude install record may name the cache through a profile's ``plugins`` link, and nothing else."""
import os
from pathlib import Path
import unittest
from unittest import mock

from memvane.kernel import bundle_paths
from tests.support.case import FixtureCase

MARKET, VERSION = 'market', '1.1.20'


class ClaudeInstallRootTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.plugins = self.home / '.claude/plugins'
        self.market = self.plugins / 'cache' / MARKET
        self.root = self.market / 'memvane' / VERSION
        self.root.mkdir(parents=True)

    def profile(self, name, target=None):
        link = self.home / 'profiles' / name / 'home/plugins'
        link.parent.mkdir(parents=True)
        link.symlink_to(self.plugins if target is None else target)
        return link / 'cache' / MARKET / 'memvane' / VERSION

    def root_of(self, recorded, market=MARKET, version=VERSION):
        return bundle_paths.claude_install_root(recorded, self.plugins, market, version)

    def refused(self, recorded, **kwargs):
        with self.assertRaisesRegex(ValueError, '^claude_install_path_unsafe$'):
            self.root_of(recorded, **kwargs)

    def test_the_plain_path_and_every_profile_path_name_the_one_real_folder(self):
        relative = self.home / 'profiles/relative/home/plugins'
        relative.parent.mkdir(parents=True)
        relative.symlink_to('../../../.claude/plugins')
        chained = self.profile('chained', target=self.profile('first').parents[3])
        for recorded in (self.root, self.profile('second'), chained,
                         relative / 'cache' / MARKET / 'memvane' / VERSION):
            with self.subTest(recorded=recorded):
                self.assertEqual(self.root_of(str(recorded)), self.root)

    def test_a_path_that_is_not_exactly_the_recorded_version_folder_is_refused(self):
        recorded = self.profile('p')
        other = self.market / 'memvane/1.1.19'
        other.mkdir()
        outside = self.home / 'elsewhere'
        (outside / 'cache' / MARKET / 'memvane' / VERSION).mkdir(parents=True)
        inner = self.root / 'memvane'
        inner.mkdir()
        for bad in (other, recorded.parent, recorded.with_name('1.1.19'), inner, recorded / 'memvane',
                    self.profile('away', target=outside), 'cache/market/memvane/1.1.20', '', None, 3):
            with self.subTest(recorded=bad):
                self.refused(bad if bad is None or isinstance(bad, int) else str(bad))
        self.refused(str(recorded), version='1.1.19')
        self.refused(str(recorded), market='other')
        self.refused(str(recorded), market=None)
        self.refused(str(self.root) + '\0')
        other_plugin = self.plugins / 'cache/other/plugin/9.9.9'
        other_plugin.mkdir(parents=True)
        for market, version, bad in ((MARKET, str(other_plugin), other_plugin), (MARKET, '', self.root.parent),
                                     (MARKET, '.', self.root.parent), (MARKET, VERSION + '/memvane', inner),
                                     (str(self.market), VERSION, self.root), (MARKET + '/.', VERSION, self.root)):
            with self.subTest(market=market, version=version):
                self.refused(str(bad), market=market, version=version)

    def test_a_link_inside_the_cache_is_refused_even_when_it_leads_to_the_version_folder(self):
        alias = self.plugins / 'cache/alias'
        alias.symlink_to(self.market)
        for prefix in (self.plugins, self.profile('p').parents[3]):
            with self.subTest(prefix=prefix):
                self.refused(str(prefix / 'cache/alias/memvane' / VERSION))
        linked = self.market / 'memvane/1.1.21'
        linked.symlink_to(self.root)
        self.refused(str(linked), version='1.1.21')
        self.refused(str(linked))

    def test_a_linked_cache_folder_or_plugins_folder_of_the_account_is_refused(self):
        recorded = self.profile('p')
        cache = self.plugins / 'cache'
        cache.rename(self.home / 'moved')
        cache.symlink_to(self.home / 'moved')
        self.refused(str(recorded))
        self.refused(str(self.root))
        cache.unlink()
        (self.home / 'moved').rename(cache)
        self.plugins.rename(self.home / 'real-plugins')
        self.plugins.symlink_to(self.home / 'real-plugins')
        self.refused(str(self.root))

    def test_dangling_and_looping_links_and_a_missing_or_plain_file_root_are_refused(self):
        self.refused(str(self.profile('dangling', target=self.home / 'gone')))
        loop = self.home / 'loop'
        loop.symlink_to(loop)
        self.refused(str(loop / 'cache' / MARKET / 'memvane' / VERSION))
        recorded = self.profile('p')
        self.root.rmdir()
        self.refused(str(recorded))
        self.refused(str(self.root))
        self.root.write_text('not a folder')
        self.refused(str(recorded))

    @unittest.skipIf(os.getuid() == 0, 'root owns the links')
    def test_a_link_of_another_user_is_refused(self):
        recorded = self.profile('p')
        with mock.patch.object(os, 'getuid', return_value=os.getuid() + 1):
            self.refused(str(recorded))
            self.assertEqual(self.root_of(str(self.root)), self.root)


if __name__ == '__main__':
    unittest.main()
