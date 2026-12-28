"""The background collector of missing projects over one real synthetic install."""
import errno
import shutil
from unittest.mock import patch

from memvane.install import api as install_api
from memvane.install import project_cleanup
from memvane.install.tests.support import InstallCase
from memvane.registry import api as registry
from tests.support.install_builder import build_install


class ProjectCleanupCase(InstallCase):
    """A selected, registered install and a cleanup owner on an injected clock."""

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

    def interrupt_rename(self, selected):
        rename = project_cleanup.rename_noreplace

        def interrupted(fd, source, target, **options):
            rename(fd, source, target, **options)
            if source == selected:
                raise OSError(errno.EIO, 'synthetic interruption')
        return interrupted

    def without_inode_lookup(self):
        """The Linux behaviour: a folder moved to another parent reads as missing."""
        patcher = patch.object(project_cleanup.evidence, 'inode_lookup', lambda: False)
        patcher.start()
        self.addCleanup(patcher.stop)
