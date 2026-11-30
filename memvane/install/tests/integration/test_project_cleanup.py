"""Exercise the background collector with real synthetic install and registry writers."""
import errno
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.install import api as install_api
from memvane.install import project_cleanup
from memvane.install.tests.support import InstallCase
from memvane.journal import api as journal
from memvane.registry import api as registry
from tests.support.install_builder import build_install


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
            if name.endswith('-journal.sqlite'):
                raise OSError(errno.EIO, 'interrupted after unlink')

        with patch.object(project_cleanup.os, 'unlink', interrupted):
            self.assertNotEqual(self.pass_after(86_340)['state'], 'completed')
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

    def test_without_an_owner_pass_status_does_not_create_state(self):
        from memvane.kernel.memvane_paths import state_base
        other_home = Path(self.home) / 'other-home'
        other_home.mkdir()
        self.assertEqual(install_api.project_cleanup_status(home=other_home),
                         {'status': 'absent', 'installs': []})
        self.assertFalse(state_base(other_home).exists())
