"""Dashboard-process state of the wiki trash action: plans, refresh failures (R15-T2), single flight."""
from __future__ import annotations

import threading
import unittest
from unittest import mock

from memvane.wiki.lifecycle import wiki_trash_service as service
from tests.support.case import FixtureCase, scaled

TARGET = 'a' * 32


class _Clock:
    def __init__(self):
        self.now = 50.0

    def monotonic(self):
        return self.now


def preview_reply(stamp):
    return 0, {'status': 'preview', 'previewSha256': None, 'plan': None, 'projects': [
        {'targetId': TARGET, 'state': 'refresh_required', 'reason': 'inventory_refresh_required',
         'misses': [['claude', stamp]]}]}


class ServiceTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.clock = _Clock()
        for patcher in (mock.patch.dict(service._failures, clear=True),
                        mock.patch.dict(service._plans, clear=True),
                        mock.patch.dict(service._refresh, {'running': False}),
                        mock.patch.object(service, 'time', self.clock)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def row(self, stamp):
        status, payload = service.preview(lambda args, **kwargs: preview_reply(stamp))
        self.assertEqual(status, 200)
        return payload['projects'][0], payload

    def test_d2_failure_is_retryable_then_expires_and_d4_new_stamp_resets(self):
        row, payload = self.row('s1')
        self.assertEqual((row['state'], row['retryable'], 'misses' in row, payload['needsInventoryRefresh']),
                         ('refresh_required', True, False, True))
        service.record_refresh({'projects': [{'targetId': TARGET, 'hosts': [
            {'host': 'claude', 'outcome': 'timeout', 'stamp': 's1'}]}]})
        row, payload = self.row('s1')
        self.assertEqual((row['state'], row['reason'], row['refreshFailure'], row['retryable']),
                         ('refresh_failed', 'host_inventory_unavailable',
                          {'host': 'claude', 'reason': 'timeout'}, True))
        self.assertTrue(payload['needsInventoryRefresh'])  # An explicit retry is offered at once.
        self.assertEqual(self.row('s2')[0]['state'], 'refresh_required')  # D4: records moved.
        self.clock.now += service.FAILURE_SECONDS
        self.assertEqual(self.row('s1')[0]['state'], 'refresh_required')  # Expired: back to the plain state.
        self.assertEqual(service._failures, {})

    def test_d3_successful_refresh_forgets_failure(self):
        service.record_refresh({'projects': [{'targetId': TARGET, 'hosts': [
            {'host': 'claude', 'outcome': 'unavailable', 'stamp': 's1'}]}]})
        service.record_refresh({'projects': [{'targetId': TARGET, 'hosts': [
            {'host': 'claude', 'outcome': 'refreshed', 'stamp': 's1'}]}]})
        self.assertEqual(self.row('s1')[0]['state'], 'refresh_required')

    def test_d5_refresh_is_single_flight_and_records_result(self):
        release, done, calls = threading.Event(), threading.Event(), []

        def run_action(args, **kwargs):
            calls.append(args)
            release.wait(scaled(10))
            return 0, {'status': 'done', 'projects': [{'targetId': TARGET, 'hosts': [
                {'host': 'claude', 'outcome': 'timeout', 'stamp': 's1'}]}]}
        self.assertEqual(service.refresh(run_action, done.set), (202, {'status': 'refreshing'}))
        self.assertEqual(service.refresh(run_action, done.set), (202, {'status': 'already_running'}))
        self.assertTrue(self.row('s1')[1]['refreshRunning'])
        release.set()
        self.assertTrue(done.wait(scaled(10)))
        self.assertEqual((len(calls), service._refresh['running']), (1, False))
        self.assertEqual(self.row('s1')[0]['state'], 'refresh_failed')

    def test_f4_apply_without_a_kept_plan_is_expired(self):
        runs = []
        status, payload = service.apply(lambda args, **kwargs: runs.append(args), 'b' * 64)
        self.assertEqual((status, payload['reason'], runs), (409, 'wiki_trash_preview_expired', []))

    def test_plan_is_kept_once_and_sent_on_stdin(self):
        plan = {'action': 'wiki_trash_empty', 'projects': []}
        sent = []

        def run(args, **kwargs):
            if args[1] == 'action-wiki-trash-preview':
                return 0, {'status': 'preview', 'previewSha256': 'c' * 64, 'plan': plan, 'projects': []}
            sent.append((args, kwargs.get('stdin_payload')))
            return 0, {'status': 'done'}
        status, payload = service.preview(run)
        self.assertEqual((status, 'plan' in payload, payload['needsInventoryRefresh']), (200, False, False))
        self.assertEqual(service.apply(run, 'c' * 64)[0], 200)
        self.assertEqual(sent, [(['ui', 'action-wiki-trash-apply', '--preview-sha256', 'c' * 64,
                                  '--plan-stdin'], plan)])
        self.assertEqual(service.apply(run, 'c' * 64)[0], 409)


if __name__ == '__main__':
    unittest.main()
