"""Periodic checks beside a renewal of the released writer that a newer version owns."""
from memvane.learning.tests.history import test_selector_historical_world_1118 as world
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from tests.support.released_writer import ReleasedWriter


class RenewalTicks(GlobalWakeFixture):
    """The periodic check beside a renewal that does not settle (1.1.19 cells S02-S14, S28, S30, S33, I24)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.previous = ReleasedWriter(cls, '037b2200')

    _run_historical_world = world.HistoricalApproval._run_historical_world

    def _run(self, boundary, cell):
        call = 'case._assert_unsettled_renewal(data)'
        self.assertEqual(world._CURRENT_REPLAY.count(call), 1)
        replay = world._CURRENT_REPLAY.replace(call, f'renewal_ticks_1119.CELLS[{cell!r}](case, data)')
        self._run_historical_world('unsettled:' + boundary, 'from memvane.learning.tests.globalsettle import renewal_ticks_1119\n'
                                   + replay, stub=False)

    def test_another_project_trains_and_the_ticks_stay_quiet(self):
        for cell in ('plain', 'floor', 'retry', 'provider'):
            with self.subTest(cell=cell):
                self._run('trained', cell)

    def test_an_open_journal_holds_the_apply_slot_for_one_trained_batch(self):
        self._run('pointer_committed', 'journal')

    def test_a_mixed_batch_yields_to_the_readable_project(self):
        for boundary in ('mixed-trained', 'mixed-pointer_committed'):
            with self.subTest(boundary=boundary):
                self._run(boundary, 'mixed')
