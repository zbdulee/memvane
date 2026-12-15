"""Selected sync and compilation over a release writer's discovery cursor."""
import json
from unittest.mock import patch

from memvane.wiki.intake import discovery_policy, wiki_discovery as discovery
from tests.support.case import FixtureCase
from tests.support.project import make_project
from tests.support.wiki_handoff import build_released_skip_paths_install


class DiscoveryPublication(FixtureCase):
    def cursor(self):
        return discovery._read(discovery._paths(self.decision)[0])

    def accept(self):
        grant = discovery.record_grant(self.decision, 'sync', engine='codex')
        self.assertTrue(discovery.activate_grant(self.decision, 'sync', grant))


    def test_u13_busy_grant_keeps_the_release_cursor_but_publishes_current_head(self):
        from memvane.journal import api as journal
        install, project, self.decision, _path, old_generation = build_released_skip_paths_install(self)
        previous = self.cursor()
        project.write_settings(skip_paths=[])
        self.decision = journal.select_route(str(project.root), action='recall')
        self.accept()
        grant, = discovery.observe_grants(self.decision)['grants']['sync']
        with discovery._locked(discovery._paths(self.decision)[2], 0), \
                patch.object(discovery, 'WORKER_LOCK_SECONDS', 0):
            report = install.run_sync()
        self.assertEqual(report['reason'], 'wiki_discovery_lock_busy')
        self.assertEqual(self.cursor(), previous)
        self.assertNotEqual(self.current_head(install), old_generation)
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [grant])
        updated = install.run_sync()['wikiDiscovery']
        self.assertEqual((updated['mode'], updated['cursorReason'], updated['rediscoveredRevisions']),
                         ('full', 'schema', 3))
        self.assertEqual(updated['queued'], 3)
        self.assertEqual(discovery.observe_grants(self.decision)['grants']['sync'], [])
        with install.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM s_sources WHERE gen_to IS NULL').fetchone(), (3,))

    def current_head(self, install):
        with install.db() as db:
            row, = db.execute('SELECT g.gen_id FROM s_heads h JOIN s_generations g '
                              'ON g.view_id=h.view_id AND g.ordinal=h.ordinal').fetchall()
        return row[0]

    def test_u24_over_bound_scan_publishes_after_release_head(self):
        install, project, self.decision, _cursor, previous = build_released_skip_paths_install(self)
        query = 'SELECT path,observation_id FROM s_sources WHERE gen_to IS NULL ORDER BY path'
        with install.db() as db:
            observations = db.execute(query).fetchall()
        self.assertEqual(len(observations), 2)
        project.write_note('docs/new.md', 'New commit exceeds the raw scan budget.\n')
        project.commit()
        with patch('memvane.wiki.intake.types.RAW_SCAN_MAX_FILES', 1):
            published = install.run_sync()
            self.assertEqual(published['state'], 'indexed', published)
            self.assertNotEqual(self.current_head(install), previous)
            self.assertEqual(published['wikiDiscovery']['mode'], 'scan_unavailable')
            with install.db() as db:
                self.assertEqual(db.execute(query).fetchall(), observations)
            repeated = install.run_sync()
            self.assertEqual((repeated['state'], repeated['generation']), ('unchanged', published['generation']))

    def assert_publishes_while_discovery_blocked(self, install, project, reason):
        previous = self.current_head(install)
        for index in range(2):
            project.write_note('docs/publication.md', f'New publication input {index}.\n')
            result = install.run_sync()
            self.assertEqual(result['state'], 'indexed', result)
            expected = result['wikiDiscovery']
            self.assertEqual((expected['mode'], expected['cursorReason'], expected['cursorWrite']),
                             ('full', reason, 'retry'))
            current = self.current_head(install)
            self.assertNotEqual(current, previous)
            self.assertEqual(result['generation'], current)
            previous = current
            profiles = [row for row in install.events() if row.get('event') == 'sync.profile']
            self.assertEqual(profiles[-1]['wikiDiscovery'], expected)

    def test_u15_current_cursor_archive_failure_does_not_stop_publication(self):
        from tests.support.install_builder import build_install

        project = make_project(self.home, dirname='corrupt-cursor')
        install = build_install(self, project)
        self.decision = install.select()
        path = discovery._paths(self.decision)[0]
        self.assertEqual(self.cursor()['schema'], discovery.STATE_SCHEMA)
        saved = path.read_bytes()
        path.write_text('{"schema":', encoding='utf-8')
        with patch.object(discovery_policy, '_archive', side_effect=PermissionError('archive unavailable')):
            self.assert_publishes_while_discovery_blocked(install, project, 'state_corrupt')
            self.assertEqual(path.read_bytes(), b'{"schema":')
            path.write_bytes(saved)
            path.chmod(0o644)
            self.assert_publishes_while_discovery_blocked(install, project, 'state_unsafe')
            self.assertEqual(path.read_bytes(), saved)
        result = install.run_sync()
        self.assertEqual(result['wikiDiscovery']['cursorArchive'], 'preserved')
        self.assertEqual(self.cursor()['schema'], discovery.STATE_SCHEMA)
        archive, = path.parent.glob(path.name + '.damaged-*')
        self.assertEqual(archive.read_bytes(), saved)

    def test_u15_busy_current_cursor_keeps_the_new_head_and_retries_discovery(self):
        from tests.support.install_builder import build_install

        project = make_project(self.home, dirname='busy-cursor')
        install = build_install(self, project)
        self.decision = install.select()
        self.assertEqual(self.cursor()['schema'], discovery.STATE_SCHEMA)
        previous = self.current_head(install)
        project.write_note('docs/publication.md', 'New input during discovery contention.\n')
        with discovery._locked(discovery._paths(self.decision)[2], 0), \
                patch.object(discovery, 'WORKER_LOCK_SECONDS', 0):
            result = install.run_sync()
        self.assertEqual(result['reason'], 'wiki_discovery_lock_busy')
        current = self.current_head(install)
        self.assertNotEqual(current, previous)
        self.assertEqual(result['generation'], current)
        self.assertEqual(install.run_sync()['state'], 'unchanged')

    def test_u18_failed_cursor_replace_preserves_and_reuses_the_first_archive(self):
        from tests.support.install_builder import build_install

        project = make_project(self.home, dirname='archive-retry')
        project.write_note('docs/note.md', 'A source revision to rediscover.\n')
        project.commit()
        install = build_install(self, project)
        self.decision = install.select()
        path = discovery._paths(self.decision)[0]
        self.assertEqual(self.cursor()['schema'], discovery.STATE_SCHEMA)
        damaged = b'{"schema":'
        path.write_bytes(damaged)
        write = discovery._write

        def fail_cursor_replace(target, value):
            if target == path:
                raise PermissionError('cursor replace unavailable')
            return write(target, value)

        with patch.object(discovery, '_write', side_effect=fail_cursor_replace):
            result = install.run_sync()
        self.assertEqual(result['wikiDiscovery']['cursorWrite'], 'retry')
        self.assertEqual(path.read_bytes(), damaged)
        archive, = path.parent.glob(path.name + '.damaged-*')
        inode = archive.stat().st_ino
        self.assertEqual(archive.read_bytes(), damaged)
        self.assertEqual(install.run_sync()['wikiDiscovery']['rediscoveredRevisions'], 1)
        self.assertEqual(list(path.parent.glob(path.name + '.damaged-*')), [archive])
        self.assertEqual((archive.stat().st_ino, archive.read_bytes()), (inode, damaged))
        self.assertEqual(len(self.cursor()['pending']), 1)
        self.assertEqual(install.run_sync()['wikiDiscovery']['mode'], 'delta')
