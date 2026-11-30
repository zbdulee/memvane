"""A live resident lease runs the collector against an actual fixture install."""
import shutil
from unittest.mock import Mock, patch

from memvane.install import api as install
from memvane.registry import api as registry
from memvane.resident import resident_service
from memvane.resident.tests.support import Fixture
from tests.support.install_builder import build_install
from tests.support.project import make_project


class CleanupTick(Fixture):
    def test_the_periodic_owner_can_complete_an_eligible_install(self):
        project = make_project(self.home, name='cleanup')
        project.write_note('notes.md', 'The synthetic project has one note.\n')
        project.commit()
        selected = build_install(self, project)
        registry.after_setup('activate-index-origin', str(project.root), str(selected.state),
                             {'status': 'selected', 'phase': 'selected'})
        shutil.rmtree(project.root)

        service = self.service(start=False)
        self.assertTrue(service.acquire(wait=0))
        collector = install.project_cleanup_maintenance(owner=service.home_intact)
        wall, tick = 1_800_000_000, 3_600
        collector.clock = lambda: ('fixture-boot', wall, tick)
        collector.run()
        wall, tick = wall + 60, tick + 60
        collector.run()
        self.assertEqual(install.project_cleanup_status()['installs'][0]['state'], 'scheduled')
        wall, tick = wall + 86_340, tick + 86_340

        bundle = Mock()
        bundle.uninstalled.return_value = False
        bundle.intact.return_value = True
        bundle.preferred_background.return_value = True

        def finish_tick():
            collector.run()
            service.stopped.set()
            service.wake.set()

        service.project_cleanup = Mock()
        service.project_cleanup.run.side_effect = finish_tick
        with patch.object(resident_service, 'BACKGROUND_BUNDLE', bundle):
            service._tick_loop()
        service.project_cleanup.run.assert_called_once_with()
        self.assertEqual(install.project_cleanup_status()['installs'][0]['state'], 'completed')
