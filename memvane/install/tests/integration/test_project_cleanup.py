"""Exercise the background collector with real synthetic install and registry writers."""
import errno
import json
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.install import api as install_api
from memvane.install import project_cleanup, project_cleanup_files
from memvane.install.tests.support import InstallCase
from memvane.install.types import InstallBlocked
from memvane.journal import api as journal
from memvane.registry import api as registry
from memvane.runtime import api as runtime
from memvane.vectorcache import api as vectorcache
from tests.support.install_builder import build_install
from tests.support.fake_provider import REVIEW_SHA
from tests.support.project import make_project


class ProjectCleanup(InstallCase):
    def setUp(self):
        super().setUp()
        self.installation = build_install(self, self.fixture)
        self.state = self.installation.state
        registry.after_setup('activate-index-origin', str(self.project), str(self.state),
                             {'status': 'selected', 'phase': 'selected'})
        self.assertTrue(any(row['installId'] == self.installation.install_id for row in
                            registry.snapshot(reconcile=False)['rows']))
        self.wall = 1_800_000_000
        self.tick = 3_600
        self.boot = 'a' * 32
        self.owner = project_cleanup.Maintenance(clock=lambda: (self.boot, self.wall, self.tick))

    def pass_after(self, seconds=0, *, wall_seconds=None):
        self.tick += seconds
        self.wall += seconds if wall_seconds is None else wall_seconds
        self.owner.run()
        answer = install_api.project_cleanup_status()
        self.assertEqual(answer['status'], 'ok')
        self.assertEqual(len(answer['installs']), 1)
        return answer['installs'][0]

    def miss(self):
        shutil.rmtree(self.project)
        self.assertEqual(self.pass_after()['state'], 'observing')
        self.assertEqual(self.pass_after(59)['state'], 'observing')
        self.assertEqual(self.pass_after(1)['state'], 'scheduled')

    def write_arena(self):
        cache = self.state / vectorcache.DIRECTORY
        route = json.loads((self.state / 'route.json').read_bytes())
        with runtime.sync_owner(self.installation.store_path) as owner:
            self.assertIsNotNone(owner)
            writer = vectorcache.writer(cache, profile_id='a' * 64, recipe_id='b' * 64,
                                        dimension=2, store_incarnation=route['storeIncarnation'])
            try:
                writer.start({}, lambda _blob: None)
                self.assertIsNone(writer.summary()['skipped'])
            finally:
                writer.close()
        self.assertEqual(len(list(cache.iterdir())), 3)
        return cache

    def test_owned_writer_arena_and_store_share_one_completion_receipt(self):
        cache = self.write_arena()
        self.miss()
        with journal.reader_lifetime(self.installation.install_id, exclusive=False):
            self.assertEqual(self.pass_after(86_340)['reason'], 'busy')
        self.assertEqual(len(list(cache.iterdir())), 3)
        done = self.pass_after(60)
        self.assertEqual((done['state'], done['vectorCache']), ('completed', 'removed'))
        self.assertEqual(list(cache.iterdir()), [])
        self.assertEqual(self.pass_after(60), done)

    def test_unrecognized_cache_entry_keeps_the_complete_arena(self):
        cache = self.write_arena()
        (cache / 'future-metadata.json').write_bytes(b'preserve this')
        before = {path.name: path.read_bytes() for path in cache.iterdir()}
        self.miss()
        done = self.pass_after(86_340)
        self.assertEqual((done['state'], done['vectorCache']), ('completed', 'preserved'))
        self.assertEqual({path.name: path.read_bytes() for path in cache.iterdir()}, before)

    def test_hardlinked_arena_pair_is_outside_the_receipt(self):
        cache = self.write_arena()
        vec, = cache.glob('arena-*.vec')
        other = self.tmp / 'shared-arena'
        os.link(vec, other)
        self.miss()
        done = self.pass_after(86_340)
        self.assertEqual((done['state'], done['vectorCache']), ('completed', 'preserved'))
        self.assertTrue(os.path.samefile(vec, other))
        self.assertEqual(len(list(cache.iterdir())), 3)

    def test_a_future_format_cache_is_preserved(self):
        cache = self.write_arena()
        manifest = cache / 'current.json'
        value = json.loads(manifest.read_bytes())
        value['format'] += 1
        manifest.write_text(json.dumps(value, sort_keys=True))
        before = {path.name: path.read_bytes() for path in cache.iterdir()}
        self.miss()
        self.assertEqual(self.pass_after(86_340)['vectorCache'], 'preserved')
        self.assertEqual({path.name: path.read_bytes() for path in cache.iterdir()}, before)

    def test_a_symlinked_cache_directory_is_preserved_without_traversal(self):
        cache = self.write_arena()
        moved = self.tmp / 'another-install-cache'
        cache.rename(moved)
        cache.symlink_to(moved, target_is_directory=True)
        before = {path.name: path.read_bytes() for path in moved.iterdir()}
        self.miss()
        self.assertEqual(self.pass_after(86_340)['vectorCache'], 'preserved')
        self.assertTrue(cache.is_symlink())
        self.assertEqual({path.name: path.read_bytes() for path in moved.iterdir()}, before)

    def test_cache_resume_after_a_real_rename_requires_a_completed_receipt(self):
        cache = self.write_arena()
        self.miss()
        original = project_cleanup.rename_noreplace

        def interrupted(parent_fd, source, target, **options):
            original(parent_fd, source, target, **options)
            if source == 'current.json':
                raise OSError(errno.EIO, 'interrupted after cache rename')

        with patch.object(project_cleanup, 'rename_noreplace', interrupted):
            waiting = self.pass_after(86_340)
        self.assertEqual((waiting['state'], waiting['vectorCache'], waiting['completedAt']),
                         ('preserved', 'included', None))
        self.assertTrue(list(cache.glob('.project-cleanup-*-current.json')))
        done = self.pass_after(60)
        self.assertEqual((done['state'], done['vectorCache']), ('completed', 'removed'))
        self.assertEqual(list(cache.iterdir()), [])

    def test_read_helpers_reject_nested_paths_even_when_leaf_is_regular(self):
        self.write_arena()
        with project_cleanup_files.directory(self.state, private=True) as fd:
            with self.assertRaises(project_cleanup_files.Hold):
                project_cleanup_files.read_file(fd, 'vector-cache/current.json')

    def interrupt_rename(self, selected):
        rename = project_cleanup.rename_noreplace

        def interrupted(fd, source, target, **options):
            rename(fd, source, target, **options)
            if source == selected:
                raise OSError(errno.EIO, 'synthetic interruption')
        return interrupted

    def test_return_after_journal_unlink_reports_interrupted_and_keeps_remaining_images(self):
        parked = self.tmp / 'parked-after-purge'
        self.project.rename(parked)
        self.pass_after()
        self.pass_after(60)
        unlink = os.unlink

        def returned(name, **options):
            unlink(name, **options)
            if os.fspath(name).endswith('-journal.sqlite'):
                parked.rename(self.project)

        with patch.object(project_cleanup.os, 'unlink', returned):
            found = self.pass_after(86_340)
        self.assertEqual((found['state'], found['completedAt']), ('interrupted', None), found)
        self.assertTrue(self.project.is_dir())
        held, = self.state.glob('.project-cleanup-*-store.sqlite')
        intact = held.read_bytes()
        self.assertEqual(self.pass_after(60)['reason'], 'purge_irreversible')
        self.assertEqual(held.read_bytes(), intact)
        self.assertFalse(self.installation.journal.exists())
        pointers = self.pointers()
        self.assertEqual(set(pointers), {'route.json', 'selection.json'})
        plan = install_api.plan_fresh_wiki_origin(self.project)
        self.assertEqual(set(plan['replacesForeignPointers']), set(pointers))
        self.assertEqual(self.pointers(), pointers)
        self.project.rename(parked)
        self.assertEqual(self.pass_after()['state'], 'interrupted')
        self.assertEqual(self.pass_after(86_400)['state'], 'completed')

    def test_returned_original_project_can_select_a_new_install_after_cleanup(self):
        parked = self.tmp / 'parked-until-complete'
        self.project.rename(parked)
        self.pass_after()
        self.pass_after(60)
        self.assertEqual(self.pass_after(86_340)['state'], 'completed')
        parked.rename(self.project)

        current = build_install(self, self.fixture, install_id='e' * 32)
        self.assertEqual(current.select()['storePath'], str(current.store_path))
        self.assertEqual(registry.after_setup(
            'activate-index-origin', str(self.project), str(current.state),
            {'status': 'selected', 'phase': 'selected'})['status'], 'registered')
        self.assertFalse(self.installation.store_path.exists())
        self.assertTrue((self.project / 'notes.md').exists())

    def test_regenerated_log_and_staged_log_do_not_block_intact_data_rollback(self):
        diagnostics.emit('sync.profile', state_root=self.state)
        previous = (self.state / 'events.jsonl').read_bytes()
        parked = self.tmp / 'parked-log-collision'
        self.project.rename(parked)
        self.pass_after()
        self.pass_after(60)
        with patch.object(project_cleanup, 'rename_noreplace', self.interrupt_rename('store.sqlite')):
            self.pass_after(86_340)
        diagnostics.emit('sync.profile', outcome='new-log', state_root=self.state)
        new = (self.state / 'events.jsonl').read_bytes()
        self.assertNotEqual(new, previous)
        parked.rename(self.project)
        self.assertEqual(self.pass_after(60)['reason'], 'project_returned')
        self.assertEqual(self.installation.select()['state'], 'candidate')
        self.assertEqual((self.state / 'events.jsonl').read_bytes(), new)
        kept, = self.state.glob('.project-cleanup-*-events.jsonl')
        self.assertEqual(kept.read_bytes(), previous)

    def test_boot_device_renumber_with_same_inodes_keeps_staged_rollback_possible(self):
        cache = self.write_arena()
        parked = self.tmp / 'parked-boot'
        self.project.rename(parked)
        self.pass_after()
        self.pass_after(60)
        with patch.object(project_cleanup, 'rename_noreplace', self.interrupt_rename('store.sqlite')):
            self.pass_after(86_340)
        path = project_cleanup._path(self.state.parent.parent) / (self.installation.install_id + '.json')
        # The real writer produced this interrupted transaction. Simulate the
        # APFS re-numbering by making its saved device different from the live one.
        saved = json.loads(path.read_bytes())
        for node in (saved['proof']['stateNode'], saved['proof']['projectNode'], saved['parent'],
                     saved['transaction']['arena']['node']):
            node[0] += 1
        path.write_text(json.dumps(saved))
        self.boot = 'b' * 32
        parked.rename(self.project)
        self.assertEqual(self.pass_after(60)['reason'], 'project_returned')
        self.assertEqual(self.installation.select()['state'], 'candidate')
        self.assertEqual(len(list(cache.iterdir())), 3)

    def test_recreated_project_registers_normally_and_can_later_be_cleaned(self):
        self.miss()
        self.assertEqual(self.pass_after(86_340)['state'], 'completed')
        recreated = make_project(self.home, name='fixture')
        recreated.write_note('new.md', 'Another synthetic generation.\n')
        recreated.commit()
        current = build_install(self, recreated, install_id='e' * 32)
        result = registry.after_setup('activate-index-origin', str(recreated.root), str(current.state),
                                      {'status': 'selected', 'phase': 'selected'})
        self.assertEqual(result['status'], 'registered')
        rows = {row['installId']: row for row in registry.snapshot(reconcile=False)['rows'] if row['kind'] == 'main'}
        self.assertEqual(rows[self.installation.install_id]['status'], 'detached')
        self.assertEqual(rows[current.install_id]['status'], 'active')
        shutil.rmtree(recreated.root)
        for delta in (0, 60, 86_340):
            self.wall += delta
            self.tick += delta
            self.owner.run()
        records = {row['installId']: row for row in install_api.project_cleanup_status()['installs']}
        self.assertEqual(records[current.install_id]['state'], 'completed')

    def test_real_failed_prepare_before_route_does_not_block_another_install(self):
        other = make_project(self.home, name='other', dirname='other-project')
        candidate = self.install(install_id='f' * 32, fixture=other)
        plugin = Path(project_cleanup.__file__).resolve().parents[2]
        with self.assertRaisesRegex(InstallBlocked, 'reviewed_origin_plan_changed'):
            install_api.prepare_fresh_wiki_origin(
                project_root=str(other.root), plugin_root=str(plugin), state_root=str(candidate.state),
                expected_proposal_sha256='0' * 64, install_id=candidate.install_id,
                accepted_provider_sha256=REVIEW_SHA, dimension=candidate.provider.dimension,
                provider=candidate.provider)
        self.assertEqual({path.name for path in candidate.state.iterdir()}, {'laya-install.lock', 'runtime'})
        self.miss()
        with install_api.install_lock(candidate.state):
            self.assertEqual(self.pass_after(86_340)['reason'], 'busy')
        self.assertEqual(self.pass_after(60)['state'], 'completed')
        self.assertTrue(candidate.state.is_dir())

    def test_existing_tombstone_starts_fresh_and_only_known_install_files_leave(self):
        diagnostics.emit('sync.profile', state_root=self.state)
        keep = self.state / 'unknown.bin'
        keep.write_bytes(b'keep me')
        raw = (self.state / 'route.json').read_bytes()
        shutil.rmtree(self.project)
        for now in (self.wall - 100_000, self.wall - 1_000):
            registry.reconcile(now=now, worktrees=False)
        first = self.pass_after()
        self.assertEqual((first['state'], first['firstMissingAt']), ('observing', self.wall))
        self.assertEqual(self.pass_after(60)['state'], 'scheduled')
        self.assertEqual(self.pass_after(86_339)['state'], 'scheduled')
        done = self.pass_after(1)
        self.assertEqual((done['state'], done['completedAt']), ('completed', self.wall))
        self.assertFalse(self.installation.store_path.exists())
        self.assertFalse(self.installation.journal.exists())
        self.assertFalse((self.state / 'events.jsonl').exists())
        self.assertIsNone(journal.build_registered_pointer_path(self.project))
        self.assertTrue((self.state / 'retired-build-pointer.json').is_file())
        self.assertEqual((keep.read_bytes(), (self.state / 'route.json').read_bytes()), (b'keep me', raw))
        self.assertEqual(self.pass_after(3600), done)

    def test_wall_jump_and_boot_change_do_not_complete_the_grace(self):
        self.miss()
        held = self.pass_after(1, wall_seconds=100_000)
        self.assertEqual((held['state'], held['reason'], held['eligibleAt']),
                         ('preserved', 'clock_unproved', None))
        self.boot = 'b' * 32
        self.assertNotEqual(self.pass_after(86_400)['state'], 'completed')
        self.assertTrue(self.installation.store_path.exists())

    def test_a_replacement_and_a_contended_reader_keep_the_store(self):
        self.miss()
        with journal.reader_lifetime(self.installation.install_id, exclusive=False):
            held = self.pass_after(86_340)
        self.assertEqual((held['state'], held['reason']), ('preserved', 'busy'))
        self.project.mkdir()
        held = self.pass_after(60)
        self.assertEqual((held['state'], held['reason'], held['eligibleAt']),
                         ('preserved', 'project_replaced', None))
        self.assertTrue(self.installation.store_path.exists())

    def test_permission_loss_clears_the_elapsed_observation(self):
        self.miss()
        original = project_cleanup.evidence.named

        def denied(name, *, fd):
            if name == self.project.name:
                raise PermissionError(errno.EACCES, 'synthetic unavailable parent')
            return original(name, fd=fd)

        with patch.object(project_cleanup.evidence, 'named', denied):
            held = self.pass_after(86_340)
        self.assertEqual((held['state'], held['reason'], held['eligibleAt']),
                         ('preserved', 'project_unobservable', None))
        self.assertEqual(self.pass_after(60)['state'], 'observing')
        self.assertTrue(self.installation.store_path.exists())

    def test_a_hardlinked_store_is_preserved(self):
        self.miss()
        alias = self.tmp / 'another-store'
        os.link(self.installation.store_path, alias)
        held = self.pass_after(86_340)
        self.assertEqual((held['state'], held['reason']), ('preserved', 'unsafe_install_file'))
        self.assertTrue(os.path.samefile(alias, self.installation.store_path))

    def test_a_symlinked_store_preserves_its_target_and_no_receipt_is_written(self):
        self.miss()
        other = self.tmp / 'other-store'
        original = self.installation.store_path.read_bytes()
        self.installation.store_path.rename(other)
        self.installation.store_path.symlink_to(other)
        held = self.pass_after(86_340)
        self.assertEqual((held['state'], held['reason'], held['completedAt']),
                         ('preserved', 'unsafe_install_file', None))
        self.assertEqual(other.read_bytes(), original)

    def test_a_build_that_is_no_longer_ready_preserves_its_store(self):
        self.miss()
        with journal.build_owner(self.state) as owned:
            self.assertTrue(owned)
            build = journal.build_read_v1(self.state)
            journal.build_advance_v1(build, phase='building', reason='synthetic live build')
        held = self.pass_after(86_340)
        self.assertEqual((held['state'], held['reason']), ('preserved', 'live_build'))
        self.assertTrue(self.installation.store_path.is_file())

    def test_staged_image_change_keeps_bytes_and_receipt_absent(self):
        self.miss()
        original = project_cleanup.rename_noreplace

        def interrupted(parent_fd, source, target, **options):
            original(parent_fd, source, target, **options)
            if source == 'store.sqlite':
                raise OSError(errno.EIO, 'interrupted after rename')

        with patch.object(project_cleanup, 'rename_noreplace', interrupted):
            self.assertNotEqual(self.pass_after(86_340)['state'], 'completed')
        staged, = self.state.glob('.project-cleanup-*-store.sqlite')
        with staged.open('ab') as stream:
            stream.write(b'changed after stage')
        self.assertEqual(self.pass_after(60)['state'], 'preserved')
        self.assertTrue(staged.read_bytes().endswith(b'changed after stage'))

    def test_interruption_after_unlink_converges_on_the_same_receipt(self):
        self.miss()
        original = project_cleanup.os.unlink

        def interrupted(name, **kwargs):
            original(name, **kwargs)
            if os.fspath(name).endswith('-journal.sqlite'):
                raise OSError(errno.EIO, 'interrupted after unlink')

        with patch.object(project_cleanup.os, 'unlink', interrupted):
            self.assertNotEqual(self.pass_after(86_340)['state'], 'completed')
        self.assertFalse(any(self.state.glob('.project-cleanup-*-journal.sqlite')))
        done = self.pass_after(60)
        self.assertEqual(done['state'], 'completed')
        self.assertEqual(self.pass_after(120), done)

    def test_original_project_returns_before_purge_and_the_staged_files_return(self):
        parked = self.tmp / 'parked'
        self.project.rename(parked)
        self.assertEqual(self.pass_after()['state'], 'observing')
        self.assertEqual(self.pass_after(60)['state'], 'scheduled')
        original = project_cleanup.rename_noreplace

        def interrupted(parent_fd, source, target, **options):
            original(parent_fd, source, target, **options)
            if source == 'store.sqlite':
                raise OSError(errno.EIO, 'interrupted after rename')

        with patch.object(project_cleanup, 'rename_noreplace', interrupted):
            self.assertNotEqual(self.pass_after(86_340)['state'], 'completed')
        self.assertFalse(self.installation.store_path.exists())
        parked.rename(self.project)
        held = self.pass_after(60)
        self.assertEqual((held['state'], held['reason'], held['eligibleAt']),
                         ('preserved', 'project_returned', None))
        self.assertEqual(self.installation.select()['state'], 'candidate')

    def test_a_real_linked_checkout_is_preserved_even_after_registry_detaches_it(self):
        linked = self.fixture.linked_worktree('secondary', 'secondary')
        registry.after_setup('activate-index-origin', str(self.project), str(self.state),
                             {'status': 'selected', 'phase': 'selected'})
        rows = registry.snapshot(reconcile=False)['rows']
        self.assertTrue(any(row['targetRoot'] == str(linked.root) for row in rows))
        shutil.rmtree(self.project)
        registry.reconcile(now=self.wall - 100_000, worktrees=False)
        registry.reconcile(now=self.wall, worktrees=False)
        held = self.pass_after(86_400)
        self.assertEqual((held['state'], held['reason']), ('preserved', 'linked_checkout'))
        self.assertTrue(self.installation.store_path.exists())

    def test_linked_checkout_returning_at_purge_restores_the_database(self):
        linked = self.fixture.linked_worktree('secondary', 'secondary')
        registry.after_setup('activate-index-origin', str(self.project), str(self.state),
                             {'status': 'selected', 'phase': 'selected'})
        rows = registry.snapshot(reconcile=False)['rows']
        self.assertTrue(any(row['targetRoot'] == str(linked.root) for row in rows))
        parked = self.tmp / 'parked-worktree'
        linked.root.rename(parked)
        self.miss()
        original = journal.build_retire_project_pointer

        def returning_linked_checkout(build):
            result = original(build)
            parked.rename(linked.root)
            return result

        with patch.object(journal, 'build_retire_project_pointer', returning_linked_checkout):
            found = self.pass_after(86_340)
        self.assertEqual((found['state'], found['reason'], found['completedAt']),
                         ('preserved', 'linked_checkout', None), found)
        self.assertTrue(linked.root.exists())
        self.assertTrue(self.installation.store_path.exists())
        self.assertTrue((self.state / 'journal.sqlite').exists())
        self.assertFalse(list(self.state.glob('.project-cleanup-*')))

    def test_without_an_owner_pass_status_does_not_create_state(self):
        from memvane.kernel.memvane_paths import state_base
        other_home = Path(self.home) / 'other-home'
        other_home.mkdir()
        self.assertEqual(install_api.project_cleanup_status(home=other_home),
                         {'status': 'absent', 'installs': []})
        self.assertFalse(state_base(other_home).exists())
