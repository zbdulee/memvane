"""The resident's periodic check hands a pending Selector obligation to the timer."""

import os

from unittest.mock import Mock, call, patch

from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.resident import resident_service
from memvane.resident.tests.support import Fixture


class TickSelectorRecovery(Fixture):
    def loop_once(self):
        service = self.service(start=False)
        self.assertTrue(service.acquire(wait=0))
        bundle = Mock()
        bundle.uninstalled.return_value = False
        bundle.intact.return_value = True
        bundle.preferred_background.return_value = True
        def stop():
            service.stopped.set()
            service.wake.set()
        service.project_cleanup = Mock()
        service.project_cleanup.run.side_effect = stop
        # The fixture guard stops every real read; the timer spawn itself stays a recorded call.
        with patch.object(resident_service, 'BACKGROUND_BUNDLE', bundle), \
                patch.object(resident_service, 'hook_wake') as wake, patch.dict(os.environ):
            os.environ.pop('QMD_SETUP_GUARD_FIXTURE', None)
            service._tick_loop()
        service.close()
        return wake.call_args_list

    def test_tick_wakes_the_timer_only_for_a_pending_obligation(self):
        self.assertEqual(self.loop_once(), [])
        groot = selector.global_root(create=True)
        pending = apply.write_schedule(groot, next_check=1796330000.)
        self.assertEqual(self.loop_once(), [call(recover=True)])
        apply.write_schedule(groot, complete_scan_seq=pending['scheduleSeq'], pending=False)
        self.assertEqual(self.loop_once(), [])
