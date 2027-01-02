"""``learning.selector.request`` rows: one per state of a request, with the count of the skips between."""
from __future__ import annotations

from unittest import mock

from memvane.journal.api import ledger_read_json
from memvane.learning import selector_maintenance as maintenance, selector_paths
from memvane.learning.tests.integration import test_selector_retry as retry_tests
from memvane.learning.tests.integration import test_visibility_122 as visibility

SECOND = retry_tests.SECOND


class RequestLog(retry_tests.MaintenanceRetry):
    # The fixture only: its own tests run in their module.
    locals().update({name: None for name in dir(retry_tests.MaintenanceRetry) if name.startswith('test_')})

    def setUp(self):
        super().setUp()
        self.stack.enter_context(mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}))

    def logged(self):
        from memvane.diagnostics import api as diagnostics
        return [(call.kwargs['outcome'], call.kwargs.get('reason'), call.kwargs.get('suppressed'))
                for call in diagnostics.emit.call_args_list if call.args[0] == 'learning.selector.request']

    def test_a_wait_logs_its_first_skip_and_the_next_change_carries_the_count(self):
        self.assertEqual(self.request(1000), 1)
        for seconds in range(1001, 1011):
            self.assertEqual(self.request(seconds), 0)
        self.settle(1011)
        for seconds in range(1030, 1600, 30):
            self.assertEqual(self.request(seconds), 0)
        row = ledger_read_json(self.path)
        self.assertEqual((row['failures'], row[maintenance.SUPPRESSED]), (1, 18))
        self.assertEqual(self.request(1700), 1)
        self.assertEqual(self.logged(), [
            ('spawned', None, None), ('skipped', 'request_floor', None), ('failed', None, 9),
            ('skipped', 'backoff', None), ('spawned', None, 18)])
        self.assertEqual(ledger_read_json(self.path),
                         {'requestedNs': 1700 * SECOND, 'failures': 1, 'retryAfterNs': 0})

    def test_an_uncounted_skip_is_logged(self):
        self.assertEqual(self.request(1000), 1)
        with mock.patch('memvane.journal.api.ledger_write', side_effect=OSError('full')):
            for seconds in (1001, 1002):
                self.assertEqual(self.request(seconds), 0)
        self.assertEqual(self.logged()[1:], [('skipped', 'request_floor', None)] * 2)

    def test_a_malformed_count_restarts_it(self):
        from memvane.journal.api import ledger_write
        self.assertEqual(self.request(1000), 1)
        for value in (-1, True, 'x', None):
            ledger_write(self.path, {**ledger_read_json(self.path), maintenance.SUPPRESSED: value}, replace=True)
            self.assertEqual(self.request(1001), 0)
            self.assertEqual(ledger_read_json(self.path)[maintenance.SUPPRESSED], 0)


class WaitingSummary(visibility.StateRoot):
    def test_summary_names_a_wait_until_a_later_run_ends_otherwise(self):
        self.emit('learning.selector.maintenance', outcome='completed')
        self.assertNotIn('selector waiting', self.summary())
        for reason in sorted(selector_paths.REASONS):
            self.emit('learning.selector.maintenance', outcome='deferred', reason=reason)
            self.emit('learning.selector.maintenance', outcome='started')
            self.assertRegex(self.summary(), r'selector waiting: %s since \d{4}-' % reason)
        self.emit('learning.selector.maintenance', outcome='completed')
        self.assertNotIn('selector waiting', self.summary())
