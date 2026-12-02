"""A failed reattestation does not spawn an unbounded worker stream."""
import unittest
from unittest import mock
from memvane.host import provider_recovery


class ProviderRecovery(unittest.TestCase):
    def test_template_difference_never_offers_a_wake(self):
        proof = {'journalPath':'/synthetic/journal', 'providerManifest':{}}
        decision = {'projectRoot':'/synthetic/project'}
        with mock.patch('memvane.diagnostics.api.build_progress_events', return_value=[]), \
             mock.patch('memvane.kernel.memvane_version.plugin_version', return_value='1.0.8'), \
             mock.patch('memvane.provider.api.reattestation_differences', return_value=['queryTemplate']), \
             mock.patch('memvane.runtime.api.request') as request:
            self.assertFalse(provider_recovery.offer('recall', decision, proof, {}, allowed=True, successful=True))
        request.assert_not_called()

    def test_two_rejections_hold_offer_for_same_version(self):
        proof = {'journalPath':'/synthetic/journal', 'providerManifest':{}}
        decision = {'projectRoot':'/synthetic/project'}
        rejected = {'event':'provider.reattest', 'outcome':'rejected', 'pluginVersion':'1.0.8'}
        with mock.patch('memvane.diagnostics.api.build_progress_events', return_value=[rejected, rejected]), \
             mock.patch('memvane.kernel.memvane_version.plugin_version', return_value='1.0.8'), \
             mock.patch('memvane.provider.api.reattestation_differences', return_value=[]), \
             mock.patch('memvane.runtime.api.request') as request:
            for _ in range(20):
                self.assertFalse(provider_recovery.offer('recall', decision, proof, {}, allowed=True, successful=True))
        request.assert_not_called()

    def test_accepted_event_or_new_version_allows_offer(self):
        proof = {'journalPath':'/synthetic/journal', 'providerManifest':{}}
        decision = {'projectRoot':'/synthetic/project'}
        rejected = {'event':'provider.reattest', 'outcome':'rejected', 'pluginVersion':'1.0.8'}
        accepted = {'event':'provider.reattest', 'outcome':'accepted', 'pluginVersion':'1.0.8'}
        with mock.patch('memvane.diagnostics.api.build_progress_events', return_value=[rejected, rejected, accepted]), \
             mock.patch('memvane.kernel.memvane_version.plugin_version', return_value='1.0.8') as version, \
             mock.patch('memvane.provider.api.reattestation_differences', return_value=[]), \
             mock.patch('memvane.runtime.api.request', return_value={'status':'queued'}) as request:
            self.assertTrue(provider_recovery.offer('recall', decision, proof, {}, allowed=True, successful=True))
            version.return_value = '1.0.9'
            self.assertTrue(provider_recovery.offer('recall', decision, proof, {}, allowed=True, successful=True))
        self.assertEqual(request.call_count, 2)

    def test_single_rejection_holds_offer_for_same_version(self):
        proof = {'journalPath': '/synthetic/journal', 'providerManifest': {}}
        decision = {'projectRoot': '/synthetic/project'}
        rejected = {'event': 'provider.reattest', 'outcome': 'rejected', 'pluginVersion': '1.1.9'}
        accepted = {'event': 'provider.reattest', 'outcome': 'accepted', 'pluginVersion': '1.1.9'}
        with mock.patch('memvane.diagnostics.api.build_progress_events', return_value=[rejected]) as events, \
                mock.patch('memvane.kernel.memvane_version.plugin_version', return_value='1.1.9') as version, \
                mock.patch('memvane.provider.api.reattestation_differences', return_value=[]), \
                mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}) as request:
            self.assertFalse(provider_recovery.offer('recall', decision, proof, {}, allowed=True, successful=True))
            request.assert_not_called()
            events.return_value = [rejected, accepted]
            self.assertTrue(provider_recovery.offer('recall', decision, proof, {}, allowed=True, successful=True))
            events.return_value = [rejected]
            version.return_value = '1.1.10'
            self.assertTrue(provider_recovery.offer('recall', decision, proof, {}, allowed=True, successful=True))
        self.assertEqual(request.call_count, 2)

    def test_mismatch_response_reports_queued_for_hermes_and_notice_for_update_skill(self):
        host_payload = lambda host, ctx: {'host': host, 'ctx': ctx}
        hermes_queued = provider_recovery.mismatch_response(
            'update', 'hermes', pending=True, host_payload=host_payload)
        self.assertEqual(hermes_queued['status'], 'queued')
        self.assertIn('확인하는 중', hermes_queued['notice'])
        self.assertNotIn('다시 온보딩', hermes_queued['notice'])

        hermes_unavailable = provider_recovery.mismatch_response(
            'update', 'hermes', pending='unavailable', host_payload=host_payload)
        self.assertEqual(hermes_unavailable['status'], 'unavailable')

        hermes_changed = provider_recovery.mismatch_response(
            'update', 'hermes', pending=False, host_payload=host_payload)
        self.assertEqual(hermes_changed['status'], 'provider_identity_changed')
        self.assertIn('다시 온보딩', hermes_changed['notice'])

        claude_queued = provider_recovery.mismatch_response(
            'update', 'claude', pending=True, host_payload=host_payload)
        ctx = claude_queued['hookSpecificOutput']['additionalContext']
        self.assertIn('확인하는 중', ctx)
        self.assertNotIn('다시 온보딩', ctx)
