"""The dispatcher's side of a project's first index, before any route is selected.

A pass with cards left hands its backlog to the wake queue. A failed pass
keeps its child's error under the project's own consent, readable by its
diagnostic ID as ``memvane:logs`` reads it, and never in the event itself.
"""
import json
import types
import unittest
from unittest import mock

from memvane.app import entry_commands
from memvane.app import runtime_dispatch as dispatch
from memvane.diagnostics import api as diagnostics
from memvane.runtime.types import DispatchFailure
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project

SECRET = 'synthetic-first-index-error'


def child(result=None, stderr=b''):
    stdout = json.dumps(result).encode() if result is not None else b''
    return mock.patch.object(dispatch, '_run_child', return_value=types.SimpleNamespace(
        returncode=0 if result is not None else 1, stdout=stdout, stderr=stderr))


class FirstIndexDispatch(FixtureCase):
    def setUp(self):
        super().setUp()
        self.fixture = make_project(self.home)
        note = self.fixture.write_note('notes/heron.md', 'The emerald heron nests by the pond.\n')
        self.fixture.write_card('heron.md', title='Emerald heron', body='The emerald heron.\n', sources=[note])
        self.fixture.commit('fixture')

    def prepared(self, consent):
        settings = json.loads(self.fixture.settings_path.read_text(encoding='utf-8'))
        self.fixture.settings_path.write_text(json.dumps({**settings, 'diagnostics': {'enabled': consent}}),
                                              encoding='utf-8')
        self.fixture.commit('settings')
        self.target = build_install(self, self.fixture, upto='prepared')

    def failure(self):
        with self.assertRaises(DispatchFailure) as caught:
            dispatch.run('laya-sync', str(self.fixture.root))
        return caught.exception

    def failed_event(self):
        with child(stderr=('Traceback\nValueError: %s\n' % SECRET).encode()):
            self.assertEqual(self.failure().code, 'target_child_failed')
        rows = self.target.events()
        event = [row for row in rows if row['event'] == 'wake.sync'][-1]
        self.assertEqual((event['outcome'], event['reason'], event['trace_unavailable']),
                         ('failed', 'target_child_failed', 'child_process'))
        self.assertNotIn(SECRET, json.dumps(event))
        return event, rows

    def test_unselected_build_failure_is_readable_by_id(self):
        self.prepared(True)
        event, rows = self.failed_event()
        found = diagnostics.reassemble_diagnostic(rows, event['diagnostic_id'])
        self.assertEqual(found['status'], 'complete')
        self.assertIn(SECRET, found['text'])

    def test_unselected_build_without_consent_keeps_no_trace(self):
        self.prepared(False)
        event, rows = self.failed_event()
        self.assertNotIn('diagnostic_id', event)
        self.assertNotIn(SECRET, json.dumps(rows))

    def test_diagnostic_failure_leaves_the_wake_unchanged(self):
        self.prepared(True)
        with mock.patch('memvane.diagnostics.api.capture', side_effect=OSError('full')):
            event, _rows = self.failed_event()
        self.assertNotIn('diagnostic_id', event)

    def test_another_installs_preview_route_is_not_this_wakes(self):
        self.prepared(True)
        target = dispatch.resolve('laya-sync', str(self.fixture.root))
        self.assertIsNotNone(dispatch._diagnostic_route(target))
        for field, value in (('installId', 'f' * 32), ('journalPath', str(self.home / 'journal.sqlite'))):
            with self.subTest(field):
                self.assertIsNone(dispatch._diagnostic_route({**target, field: value}))

    def test_the_worker_entry_asks_the_install_which_wakes_are_first_indexes(self):
        self.prepared(False)
        with mock.patch('memvane.runtime.api.runtime_main', return_value=0) as main:
            entry_commands.runtime_work_main(['worker', '3'])
        waiting = main.call_args.kwargs['initial_build']
        self.assertEqual((waiting(str(self.fixture.root)), waiting(str(self.home))), (True, False))

    def test_a_dropped_first_index_wake_is_logged_in_its_install(self):
        self.prepared(False)
        self.assertTrue(dispatch.drop_event('laya-sync', str(self.fixture.root), reason='retry_cap', attempts=144))
        event = self.target.events()[-1]
        self.assertEqual((event['event'], event['reason'], event['attempts']), ('wake.drop', 'retry_cap', 144))

    def test_a_pass_with_cards_left_carries_its_backlog(self):
        self.prepared(False)
        work = 'first_' + 'a' * 64
        for result, expected in (({'backlog': 7, 'backlogOf': work}, (7, work)),
                                 ({'backlog': -1, 'backlogOf': 5}, (None, None)), ({}, (None, None))):
            with self.subTest(result=result), child({'state': 'pending', 'progressKind': 'ingest', **result}):
                failure = self.failure()
                self.assertEqual((failure.detail, failure.backlog, failure.backlog_of),
                                 ('deferred:pending:schema3_progress_ingest', *expected))


if __name__ == '__main__':
    unittest.main()
