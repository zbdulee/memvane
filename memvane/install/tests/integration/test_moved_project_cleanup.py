"""A moved project folder keeps its index, and setup accepts it once the index is gone.

The inode lookup exists only on macOS, so its cells run there. The Linux cells
switch the lookup off and pin the documented limit.
"""
import errno
import json
import os
import shutil
import sys
from unittest import skipUnless
from unittest.mock import patch

from memvane.install import api as install_api
from memvane.install import project_cleanup
from memvane.install.application import onboarding_restore
from memvane.install.tests.cleanup_support import ProjectCleanupCase
from memvane.install.types import InstallBlocked
from memvane.journal import api as journal
from tests.support.install_builder import build_install
from tests.support.released_writer import ReleasedWriter

DAY = 86_400
RELOCATED = ('preserved', 'project_relocated', None)
RELEASED_PASSES = """
import sys
from memvane.install import project_cleanup
wall, tick, interrupt = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3] == 'interrupt'
rename = project_cleanup.rename_noreplace
def interrupted(fd, source, target, **options):
    rename(fd, source, target, **options)
    if interrupt and source == 'store.sqlite':
        raise OSError(5, 'synthetic interruption')
project_cleanup.rename_noreplace = interrupted
now = [0]
owner = project_cleanup.Maintenance(clock=lambda: ('a' * 32, wall + now[0], tick + now[0]))
for now[0] in (int(value) for value in sys.argv[4:]):
    owner.run()
"""


class MovedCase(ProjectCleanupCase):
    def setUp(self):
        super().setUp()
        self.away = self.tmp / 'elsewhere' / 'renamed'
        self.away.parent.mkdir()

    def answer(self, seconds=0):
        row = self.pass_after(seconds)
        return row['state'], row['reason'], row['eligibleAt']

    def record(self):
        path = project_cleanup._path(self.state.parent.parent) / (self.installation.install_id + '.json')
        return json.loads(path.read_bytes())

    def assert_index(self, present=True):
        self.assertEqual((self.installation.store_path.exists(), self.installation.journal.exists()),
                         (present, present))
        self.assertFalse(list(self.state.glob('.project-cleanup-*')))

    def complete_after_deletion(self):
        """The folder is really gone: a new observation counts its own 24 hours."""
        self.assertEqual(self.answer(60)[:2], ('observing', 'first_missing'))
        self.assertEqual(self.answer(60)[0], 'scheduled')
        self.assertEqual(self.answer(DAY - 61)[0], 'scheduled')
        self.assert_index()
        self.assertEqual(self.answer(1)[0], 'completed')
        self.assert_index(False)


@skipUnless(sys.platform == 'darwin', 'only macOS opens a folder by its inode')
class InodeLookup(MovedCase):
    def test_a_folder_under_another_parent_keeps_the_index_until_it_returns(self):
        self.project.rename(self.away)
        for seconds in (0, 60, DAY, DAY):
            self.assertEqual(self.answer(seconds), RELOCATED)
        self.assert_index()
        self.away.rename(self.project)
        self.assertEqual(self.answer(60)[:2], ('preserved', 'project_returned'))
        self.assertEqual(self.installation.select()['state'], 'candidate')

    def test_a_rename_in_the_same_parent_is_observed_again(self):
        parked = self.project.with_name('renamed-beside')
        self.project.rename(parked)
        self.assertEqual(self.answer(), RELOCATED)
        self.assertEqual(self.answer(DAY), RELOCATED)
        shutil.rmtree(parked)
        self.complete_after_deletion()

    def test_an_emptied_trash_starts_a_new_day(self):
        self.project.rename(self.away)
        self.assertEqual(self.answer(), RELOCATED)
        self.assertEqual(self.answer(DAY), RELOCATED)
        shutil.rmtree(self.away)
        self.complete_after_deletion()

    def test_a_running_observation_stops_when_the_lookup_fails_or_finds_the_folder(self):
        self.project.rename(self.away)
        self.without_inode_lookup()
        self.assertEqual(self.answer()[0], 'observing')
        self.assertEqual(self.answer(60)[0], 'scheduled')
        look = os.stat
        for code in (errno.EPERM, errno.EACCES, errno.EIO):
            def failing(path, *args, code=code, **options):
                if str(path).startswith('/.vol/'):
                    raise OSError(code, 'synthetic lookup failure')
                return look(path, *args, **options)
            with self.subTest(code=code), patch.object(project_cleanup.evidence, 'inode_lookup', lambda: True), \
                    patch.object(project_cleanup.evidence.os, 'stat', failing):
                self.assertEqual(self.answer(DAY), ('preserved', 'project_unobservable', None))
        with patch.object(project_cleanup.evidence, 'inode_lookup', lambda: True):
            self.assertEqual(self.answer(DAY), RELOCATED)
        self.assert_index()

    def test_a_folder_found_while_files_are_staged_restores_all_of_them(self):
        self.project.rename(self.away)
        with patch.object(project_cleanup.evidence, 'inode_lookup', lambda: False):
            self.answer()
            self.answer(60)
            with patch.object(project_cleanup, 'rename_noreplace', self.interrupt_rename('store.sqlite')):
                self.answer(DAY - 60)
        self.assertEqual(self.record()['phase'], 'staging')
        self.assertFalse(self.installation.store_path.exists())
        self.assertEqual(self.answer(60), RELOCATED)
        self.assert_index()
        self.assertEqual(self.record()['transaction'], None)

    def test_the_last_check_before_the_first_unlink_sees_the_folder(self):
        self.project.rename(self.away)
        looking = []
        retire = journal.build_retire_project_pointer

        def then_look(build):
            looking.append(True)
            return retire(build)

        with patch.object(project_cleanup.evidence, 'inode_lookup', lambda: bool(looking)), \
                patch.object(journal, 'build_retire_project_pointer', then_look):
            self.answer()
            self.answer(60)
            self.assertEqual(self.answer(DAY - 60)[1], 'project_relocated')
            self.assertEqual((len(looking), self.record()['transaction']['purged']), (1, 0))
            self.assertEqual(self.answer(60), RELOCATED)
        self.assert_index()

    def test_a_reboot_while_moved_does_not_pin_the_old_device(self):
        self.project.rename(self.away)
        self.assertEqual(self.answer(), RELOCATED)
        path = project_cleanup._path(self.state.parent.parent) / (self.installation.install_id + '.json')
        saved = self.record()
        for pair in (saved['proof']['stateNode'], saved['proof']['projectNode']):
            pair[0] += 1
        path.write_text(json.dumps(saved))
        self.boot = 'b' * 32
        self.assertEqual(self.answer(60), RELOCATED)
        shutil.rmtree(self.away)
        self.complete_after_deletion()

    def test_a_moved_parent_stays_unobservable(self):
        inner = self.tmp / 'group'
        shutil.rmtree(self.project)
        gone = inner / 'child'
        gone.mkdir(parents=True)
        identity = [gone.stat().st_dev, gone.stat().st_ino]
        inner.rename(self.tmp / 'group-moved')
        with self.assertRaisesRegex(project_cleanup.Hold, 'project_unobservable'):
            project_cleanup.evidence.project_absence(gone, identity)

    def test_a_moved_linked_checkout_counts_as_live(self):
        checkout = self.tmp / 'secondary'
        checkout.mkdir()
        identity = [checkout.stat().st_dev, checkout.stat().st_ino]
        row = {'installId': self.installation.install_id, 'targetRoot': str(self.project),
               'projectRoot': str(self.project), 'kind': 'main', 'status': 'active', 'reason': None,
               'inode': self.project.stat().st_ino}
        proof = {'projectRoot': str(self.project), 'projectNode': [identity[0], row['inode']],
                 'worktrees': [[str(checkout), identity]]}
        checkout.rename(self.away)
        with self.assertRaises(project_cleanup.evidence.LinkedCheckoutReturned):
            project_cleanup.evidence.reference_targets([row], row, proof, completed=None)
        shutil.rmtree(self.away)
        self.assertEqual(project_cleanup.evidence.reference_targets([row], row, proof, completed=None),
                         {str(self.project), str(checkout)})


@skipUnless(sys.platform == 'darwin', 'only macOS opens a folder by its inode')
class ReleasedRecords(MovedCase):
    """Cleanup records written by v1.1.18 before the upgrade."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.released = ReleasedWriter(cls, 'v1.1.18')

    def released_passes(self, *offsets, interrupt=False):
        self.released.run(RELEASED_PASSES, self.wall, self.tick, 'interrupt' if interrupt else '-', *offsets)
        self.wall += offsets[-1]
        self.tick += offsets[-1]
        return self.record()

    def test_an_elapsed_day_of_a_moved_folder_deletes_nothing(self):
        self.project.rename(self.away)
        saved = self.released_passes(0, 60, DAY - 1)
        self.assertEqual((saved['phase'], saved['reason']), ('tracking', 'grace_period'))
        self.assertEqual(self.answer(1), RELOCATED)
        self.assert_index()

    def test_a_staged_removal_of_a_moved_folder_is_restored(self):
        self.project.rename(self.away)
        self.assertEqual(self.released_passes(0, 60, DAY, interrupt=True)['phase'], 'staging')
        self.assertFalse(self.installation.store_path.exists())
        self.assertEqual(self.answer(60), RELOCATED)
        self.assert_index()

    def test_a_pinned_project_moved_record_is_observed_again(self):
        parked = self.project.with_name('renamed-beside')
        self.project.rename(parked)
        self.assertEqual(self.released_passes(0, 60)['reason'], 'project_moved')
        self.assertEqual(self.answer(60), RELOCATED)
        shutil.rmtree(parked)
        self.complete_after_deletion()

    def test_a_finished_removal_is_replanned_at_the_new_place(self):
        self.project.rename(self.away)
        self.assertEqual(self.released_passes(0, 60, DAY)['phase'], 'completed')
        self.assert_index(False)
        plan = install_api.plan_fresh_wiki_origin(str(self.away))
        self.assertEqual(sorted(plan['replacesForeignPointers']), ['route.json', 'selection.json'])


class WithoutLookup(MovedCase):
    """Linux, and every index that an earlier version removed after a move."""

    def setUp(self):
        super().setUp()
        self.without_inode_lookup()

    def remove_index(self):
        self.project.rename(self.away)
        for seconds in (0, 60, DAY - 60):
            answer = self.answer(seconds)
        self.assertEqual(answer[0], 'completed')
        self.assert_index(False)

    def refused(self, folder):
        self.assertIsNone(onboarding_restore.foreign_pointers(folder))
        with self.assertRaisesRegex(InstallBlocked, 'project_selection_already_exists'):
            install_api.plan_fresh_wiki_origin(str(folder))

    def test_another_parent_is_not_seen_and_a_rename_beside_stays_pinned(self):
        parked = self.project.with_name('renamed-beside')
        self.project.rename(parked)
        self.answer()
        self.assertEqual(self.answer(60), ('preserved', 'project_moved', None))
        self.assertEqual(self.answer(DAY), ('preserved', 'project_moved', None))
        self.assert_index()

    def test_a_removed_index_lets_the_moved_folder_onboard_again(self):
        self.remove_index()
        self.fixture.root = self.away
        fresh = build_install(self, self.fixture, install_id='e' * 32)
        self.assertEqual(fresh.select()['storePath'], str(fresh.store_path))
        for name in ('route.json', 'selection.json'):
            pointer = json.loads((self.away / '.memvane' / name).read_bytes())
            self.assertEqual((pointer['installId'], pointer['projectRoot']), ('e' * 32, str(self.away)))

    def test_a_marker_left_by_an_interrupted_replacement_is_still_accepted(self):
        self.remove_index()
        (self.away / '.memvane/route.json').unlink()
        self.assertEqual(list(onboarding_restore.foreign_pointers(self.away)), ['selection.json'])

    def test_a_live_index_a_copy_and_changed_pointers_are_refused(self):
        self.project.rename(self.away)
        self.refused(self.away)
        self.away.rename(self.project)
        self.remove_index()
        copy = self.tmp / 'copy'
        shutil.copytree(self.away, copy, symlinks=True)
        self.refused(copy)
        self.assertIsNotNone(onboarding_restore.foreign_pointers(self.away))
        route = self.away / '.memvane/route.json'
        original = route.read_bytes()
        route.write_bytes(original + b' ')
        self.refused(self.away)
        (self.away / '.memvane/selection.json').unlink()
        self.refused(self.away)
        route.write_bytes(original)
        self.assertEqual(list(onboarding_restore.foreign_pointers(self.away)), ['route.json'])

    def test_pointers_of_another_live_install_are_refused(self):
        self.remove_index()
        other = self.other_install()
        for name in ('route.json', 'selection.json'):
            shutil.copy2(other.project.root / '.memvane' / name, self.away / '.memvane' / name)
        self.refused(self.away)
        self.assertTrue(other.store_path.exists())

    def other_install(self):
        from tests.support.project import make_project
        project = make_project(self.home, name='other', dirname='other-project')
        project.write_note('other.md', 'Another synthetic project.\n')
        project.commit()
        return build_install(self, project, install_id='e' * 32)
