"""Exact-stamp cache gate of the host bundle check (trash preview, R15-T1/T2 boundaries)."""
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock

from memvane.route import host_bundles
from memvane.settings import types as settings_types
from tests.support.case import FixtureCase

LISTING_SCRIPT = '''#!/bin/sh
echo run >> '{count}'
exec /bin/cat '{listing}'
'''


class CachedExactTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = self.tmp / 'project'
        self.project.mkdir()
        bundle = self.home / '.claude/plugins/cache/memvane/memvane/9.9.9'
        types_path = bundle / 'memvane/settings/types.py'
        types_path.parent.mkdir(parents=True)
        types_path.write_bytes(Path(settings_types.__file__).read_bytes())
        plugins = self.home / '.claude/plugins'
        (plugins / 'installed_plugins.json').write_text(json.dumps({'version': 2, 'plugins': {
            'memvane@memvane': [{'scope': 'user', 'installPath': str(bundle), 'version': '9.9.9'}]}}))
        (plugins / 'known_marketplaces.json').write_text(json.dumps({'memvane': {
            'source': {'source': 'github', 'repo': 'example/memvane'}}}))
        bin_dir = self.home / 'bin'
        bin_dir.mkdir(mode=0o700)
        self.count = self.tmp / 'count'
        listing = self.tmp / 'listing.json'
        listing.write_text(json.dumps([{'id': 'memvane@memvane', 'scope': 'user', 'enabled': True,
                                        'installPath': str(bundle), 'version': '9.9.9'}]))
        script = bin_dir / 'claude'
        script.write_text(LISTING_SCRIPT.format(count=self.count, listing=listing))
        script.chmod(0o700)
        patcher = mock.patch.dict(os.environ, {'PATH': os.pathsep.join((str(bin_dir), '/usr/bin', '/bin'))})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bundle = bundle

    def runs(self):
        return len(self.count.read_text().splitlines()) if self.count.exists() else 0

    def check(self):
        return host_bundles.check_host_bundles(self.project, mode='cached_exact', prefix='wiki')

    def test_cache_miss_then_refresh_then_exact_hit_runs_cli_once(self):
        with self.assertRaises(host_bundles.HostInventoryError) as caught:
            self.check()
        self.assertEqual((str(caught.exception), [host for host, _ in caught.exception.misses], self.runs()),
                         ('inventory_refresh_required', ['claude'], 0))
        refreshed = host_bundles.refresh_host_bundles(self.project)
        self.assertEqual(refreshed, [{'host': 'claude', 'outcome': 'refreshed',
                                      'stamp': caught.exception.misses[0][1]}])
        roots, fingerprint = self.check()
        self.assertEqual((roots, self.runs()), ((self.bundle,), 1))
        self.assertEqual(fingerprint, host_bundles.bundle_fingerprint(self.project, roots))

    def test_c5_record_change_during_cached_check_is_rejected(self):
        host_bundles.refresh_host_bundles(self.project)
        real_markers = host_bundles.bundle_markers
        # A record the stamp covers but the fingerprint does not: only the stamp re-check sees it.
        settings = self.home / '.claude/settings.local.json'

        def install_between(roots, **kwargs):
            # An official install writes a host record after the cache hit and before sealing.
            settings.write_text('{}')
            return real_markers(roots, **kwargs)
        with mock.patch.object(host_bundles, 'bundle_markers', side_effect=install_between):
            with self.assertRaises(host_bundles.HostInventoryError) as caught:
                self.check()
        self.assertEqual(str(caught.exception), 'wiki_hosts_changed')
        # The changed records now miss the cache: the preview asks for a refresh, never a stale hit.
        with self.assertRaises(host_bundles.HostInventoryError) as caught:
            self.check()
        self.assertEqual(str(caught.exception), 'inventory_refresh_required')

    def test_refresh_reports_timeout_and_unavailable_with_stamp(self):
        expired = subprocess.TimeoutExpired(['claude'], host_bundles.INVENTORY_SECONDS)
        with mock.patch.object(host_bundles.subprocess, 'run', side_effect=expired):
            timed = host_bundles.refresh_host_bundles(self.project)
        with mock.patch.object(host_bundles.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 3, '', '')):
            failed = host_bundles.refresh_host_bundles(self.project)
        self.assertEqual([(row['outcome'], bool(row['stamp'])) for row in timed + failed],
                         [('timeout', True), ('unavailable', True)])
        self.assertEqual(timed[0]['stamp'], failed[0]['stamp'])
        with self.assertRaises(host_bundles.HostInventoryError) as caught:
            self.check()
        self.assertEqual(str(caught.exception), 'inventory_refresh_required')


if __name__ == '__main__':
    unittest.main()
