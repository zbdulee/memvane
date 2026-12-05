"""Coalesced lifecycle requests survive until the compile owner claims them."""
import os
from unittest.mock import patch

from memvane.runtime import api as runtime
from memvane.wiki.workspace import api as workspace, types as workspace_types
from memvane.wiki.workspace import lifecycle_requests
from tests.support.case import FixtureCase
from tests.support.project import make_project


class LifecycleRequests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.decision = {'state': 'candidate', 'projectRoot': str(self.project.root),
                         'collections': [{'role': 'wiki'}]}
        env = patch.dict(os.environ, {'QMD_SYNC_STATE_DIR': str(self.home / 'scan-state')})
        env.start()
        self.addCleanup(env.stop)
        self.wake_patch = patch.object(runtime, 'request', return_value={'status': 'queued'})
        self.wake = self.wake_patch.start()
        self.addCleanup(self.wake_patch.stop)

    def test_repeated_request_coalesces_until_claim_then_rearms(self):
        self.assertEqual(workspace.request_lifecycle(self.decision, 'session_start'), 'recorded')
        self.assertEqual(workspace.request_lifecycle(self.decision, 'source_edit'), 'coalesced')
        self.wake.assert_called_once_with('laya-compile', str(self.project.root), start=False)
        claim = workspace.claim_lifecycle(self.project.root)
        self.assertEqual(claim['trigger'], 'session_start')
        self.assertIsNone(workspace.claim_lifecycle(self.project.root))
        self.assertEqual(workspace.request_lifecycle(self.decision, 'source_edit'), 'recorded')
        self.assertEqual(workspace.claim_lifecycle(self.project.root)['trigger'], 'source_edit')
        self.assertEqual(self.wake.call_count, 2)

    def test_stale_pending_request_offers_wake_again(self):
        initial = 10**15
        later = initial + (workspace_types.STALE_SECONDS + 1) * 10**9
        with patch.object(lifecycle_requests.time, 'time_ns', return_value=initial):
            self.assertEqual(workspace.request_lifecycle(self.decision, 'session_start'), 'recorded')
        with patch.object(lifecycle_requests.time, 'time_ns', return_value=later):
            self.assertEqual(workspace.request_lifecycle(self.decision, 'session_start'), 'stale')
        self.assertEqual(self.wake.call_count, 2)
        self.assertEqual(workspace.claim_lifecycle(self.project.root)['trigger'], 'session_start')

    def test_unselected_or_no_wiki_route_never_records(self):
        for decision in ({'state': 'legacy'}, {'state': 'worktree'},
                         {**self.decision, 'collections': [{'role': 'raw'}]}):
            self.assertIsNone(workspace.request_lifecycle(decision, 'session_start'))
        self.assertIsNone(workspace.claim_lifecycle(self.project.root))
        self.wake.assert_not_called()

    def test_release_and_dead_pid_reclaim_preserve_unacked_request(self):
        self.assertEqual(workspace.request_lifecycle(self.decision, 'session_start'), 'recorded')
        first = workspace.claim_lifecycle(self.project.root)
        self.assertIsNotNone(first)
        self.assertTrue(workspace.claim_lifecycle(self.project.root, pending=True))
        self.assertEqual(workspace.claim_lifecycle(self.project.root, state=True), 'in_flight')
        self.assertIsNone(workspace.claim_lifecycle(self.project.root))

        # Releasing on exception returns the exact same stamp for immediate reclaim.
        self.assertTrue(workspace.claim_lifecycle(self.project.root, release=first))
        self.assertEqual(workspace.claim_lifecycle(self.project.root, state=True), 'pending')
        second = workspace.claim_lifecycle(self.project.root)
        self.assertEqual(second['requestedAt'], first['requestedAt'])

        # Hard crash (dead claimPid) is reclaimed automatically on restart.
        with patch.dict(os.environ, {'QMD_FORCE_DEAD_PIDS': str(os.getpid())}):
            self.assertEqual(workspace.claim_lifecycle(self.project.root, state=True), 'pending')
            reclaimed = workspace.claim_lifecycle(self.project.root)
            self.assertEqual(reclaimed['requestedAt'], first['requestedAt'])

        self.assertTrue(workspace.claim_lifecycle(self.project.root, ack=reclaimed))
        self.assertFalse(workspace.claim_lifecycle(self.project.root, pending=True))
        self.assertIsNone(workspace.claim_lifecycle(self.project.root))

    def test_new_revision_arriving_while_in_flight_survives_prior_ack(self):
        self.assertEqual(workspace.request_lifecycle(self.decision, 'session_start'), 'recorded')
        first = workspace.claim_lifecycle(self.project.root)
        self.assertEqual(workspace.request_lifecycle(self.decision, 'source_edit'), 'recorded')
        # ACKing the first revision must leave the newer in-flight revision pending.
        self.assertTrue(workspace.claim_lifecycle(self.project.root, ack=first))
        self.assertTrue(workspace.claim_lifecycle(self.project.root, pending=True))
        second = workspace.claim_lifecycle(self.project.root)
        self.assertEqual(second['trigger'], 'source_edit')
        self.assertGreater(second['requestedAt'], first['requestedAt'])
        self.assertTrue(workspace.claim_lifecycle(self.project.root, ack=second))
        self.assertFalse(workspace.claim_lifecycle(self.project.root, pending=True))

    def test_delayed_request_waits_for_schedule_unless_plain_request_overrides(self):
        self.assertEqual(workspace.request_lifecycle(self.decision, 'session_start', delay=30), 'recorded')
        self.assertFalse(workspace.claim_lifecycle(self.project.root, pending=True))
        self.assertIsNone(workspace.claim_lifecycle(self.project.root))
        # A plain request overrides the delayed notBeforeNs so it runs immediately.
        self.assertEqual(workspace.request_lifecycle(self.decision, 'source_edit'), 'recorded')
        self.assertTrue(workspace.claim_lifecycle(self.project.root, pending=True))
        claimed = workspace.claim_lifecycle(self.project.root)
        self.assertEqual(claimed['trigger'], 'source_edit')
        self.assertTrue(workspace.claim_lifecycle(self.project.root, ack=claimed))
        self.assertFalse(workspace.claim_lifecycle(self.project.root, pending=True))

    def test_coalesced_lifecycle_request_with_delay_still_offers_compile_wake(self):
        from unittest import mock
        from memvane.wiki.workspace import lifecycle_requests

        decision = {'state': 'candidate', 'projectRoot': str(self.project.root), 'collections': [{'role': 'wiki'}]}
        with mock.patch.object(lifecycle_requests, 'record', return_value='coalesced'), \
                mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}) as req:
            out = lifecycle_requests.request(decision, 'session_start', delay=30)
        self.assertEqual(out, 'coalesced')
        req.assert_called_once()
        self.assertEqual(req.call_args.kwargs.get('delay'), 30)
