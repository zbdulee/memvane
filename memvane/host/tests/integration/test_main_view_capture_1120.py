"""A linked worktree session whose view diverged: the case comes from a main-view search."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest import mock

from memvane.host import edit_recall, main_view_recall
from memvane.host import host_response as response
from memvane.host.tests.integration.test_edit_recall import EDIT_TEXT, NEW_FILE, edit_payload
from memvane.host.tests.support import CARD_BODY, HostInstallCase, Wakes, context
from tests.support.install_builder import ROOT

BRANCH_BODY = CARD_BODY.strip() + ' The branch copy.\n'
MAIN_BODY = CARD_BODY.strip() + ' The survey copy.\n'


class MainViewCapture(HostInstallCase):
    def setUp(self):
        super().setUp()
        self.state = self.tmp / 'learning-state'
        self.state.mkdir(mode=0o700)
        self.wakes = Wakes().install(self)
        self.fixture.write_note(NEW_FILE, EDIT_TEXT)

    def diverged(self, session, *, main_cards=2):
        """The capture entry of a linked session whose branch rewrites one card and adds another."""
        if main_cards == 2:
            self.fixture.write_card('pond.md', title='North pond', body=MAIN_BODY,
                                    sources=[self.project / 'notes/heron.md'])
            self.fixture.git('add', '--', '.memvane/wiki/pond.md')
            self.fixture.commit('second card', everything=False)
        self.linked = self.fixture.linked_worktree('fork', 'fork-branch')
        self.linked.write_note(NEW_FILE, EDIT_TEXT)
        for name in ('pond.md', 'branch.md'):
            self.linked.write_card(name, title='North pond', body=BRANCH_BODY,
                                   sources=[self.linked.root / 'notes/heron.md'])
        self.install.settle()
        with response.learning_capture() as slot:
            answer = self.serve('posttool', edit_payload(session), cwd=self.linked.root)
        self.assertIn('zqheronx', context(answer))
        [entry] = slot
        self.assertEqual(entry[2]['_memvane_view'], 'linked')
        self.assertEqual(self.wakes.calls, [])
        return entry

    def private(self, settings):
        return dict(settings, contextLearning={**settings['contextLearning'],
                                               'stateRoot': str(self.state)})

    def work(self, entry):
        """What the detached worker runs; only the learning state folder is the test's own."""
        from memvane.host.api import main_view_recall as search_main
        from memvane.learning.api import capture_recall
        # The supervisor hands the entry over as JSON.
        host, decision, payload, settings, pool, selected = json.loads(json.dumps(entry))

        def main_recall(*args):
            found = search_main(*args, finish_by=time.monotonic() + 30)
            return found if isinstance(found, str) else {
                **found, 'settings': self.private(found['settings'])}

        capture_recall(host, decision, payload, self.private(settings), pool, selected,
                       main_recall=main_recall)
        self.assertEqual(self.wakes.calls, [])
        return self.capture_rows(payload['session_id'])[-1]

    def capture_rows(self, session):
        return [row for row in self.install.events()
                if row.get('event') == 'learning.capture' and row.get('session') == session]

    def samples(self):
        found = list(self.state.rglob('learning.sqlite3'))
        if not found:
            return []
        with closing(sqlite3.connect(str(found[0]))) as db:
            return [json.loads(raw) for (raw,) in db.execute('SELECT body FROM samples')]

    def refused(self, entry, reason):
        row = self.work(entry)
        self.assertEqual((row['outcome'], row['reason'], row['viewDiverged']),
                         ('edit_view_diverged', reason, True))
        self.assertNotIn('request_id', row)
        self.assertNotIn('selection', row)
        self.assertEqual(self.samples(), [])

    def test_the_case_holds_the_main_pool_and_its_own_selection(self):
        entry = self.diverged('main-pool')
        row = self.work(entry)
        self.assertEqual((row['outcome'], row['reason'], row['viewDiverged'], row['editTarget'],
                          row['selection']), ('stored', None, True, 'linked', 'default_rank'))
        [sample] = self.samples()
        # The case has its own id: the worktree search's recall.edit row never describes it.
        self.assertEqual(sample['request_id'], row['request_id'])
        self.assertNotEqual(sample['request_id'], entry[2]['_memvane_request_id'])
        self.assertEqual(sorted(Path(item['candidate_id']).name for item in sample['candidates']),
                         ['heron.md', 'pond.md'])
        raw = json.dumps(sample)
        self.assertNotIn('The branch copy', raw)
        self.assertNotIn('_memvane', raw)
        self.assertNotIn(str(self.linked.root), raw)
        self.assertTrue(sample['sampling']['complete_within_returned_bound'])
        self.assertEqual(len(sample['sampling']['baseline_selected_ids']), 1)
        self.assertEqual(sample['prompt']['text'], EDIT_TEXT)
        # An injected card counts only when the agent saw the stored bytes.
        branch = {item['path']: item['hash'] for item in entry[4]}
        main = {item['candidate_id']: item['revision_sha256'] for item in sample['candidates']}
        self.assertEqual(sample['edit_event']['injected_ids'],
                         [path for path in entry[2]['edit_event']['injected_ids']
                          if main.get(path) == branch[path]])

    def test_the_second_search_asks_the_same_query_without_the_linked_view(self):
        from memvane.recall import api as recall
        calls = []
        real = recall.serve_endpoint_recall

        def record(*args, **kwargs):
            calls.append((args[1]['prompt'], kwargs['linked'], kwargs['main_proof']))
            return real(*args, **kwargs)

        with mock.patch.object(recall, 'serve_endpoint_recall', side_effect=record):
            entry = self.diverged('same-query')
            self.assertEqual(self.work(entry)['outcome'], 'stored')
        [first, second] = calls
        self.assertEqual(first[0], second[0])
        self.assertIsNotNone(first[1])
        self.assertIsNone(second[1])
        self.assertIs(second[2]['productRouteAllowed'], True)

    def test_a_failed_late_or_small_second_search_stores_nothing(self):
        from memvane.recall import api as recall
        from memvane.kernel.hook_budget import HookDeadlineExceeded
        entry = self.diverged('refusals')
        real = recall.serve_endpoint_recall
        for error in (RuntimeError('private text'), HookDeadlineExceeded()):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(recall, 'serve_endpoint_recall', side_effect=error):
                self.refused(entry, 'main_recall_failed')
        with mock.patch.object(edit_recall, 'EDIT_RECALL_SECONDS', 0.0), \
                mock.patch.object(recall, 'serve_endpoint_recall') as search:
            self.refused(entry, 'main_recall_deadline')
            search.assert_not_called()

        def late(*args, **kwargs):
            answer = real(*args, **kwargs)
            clock = time.monotonic
            patcher = mock.patch.object(main_view_recall, '_now', side_effect=lambda: clock() + 3600)
            patcher.start()
            self.addCleanup(patcher.stop)
            self.late = patcher
            return answer

        with mock.patch.object(recall, 'serve_endpoint_recall', side_effect=late):
            self.refused(entry, 'main_recall_deadline')
        self.late.stop()

        def empty(*args, **kwargs):
            answer = real(*args, **kwargs)
            answer.capture = None
            return answer

        with mock.patch.object(recall, 'serve_endpoint_recall', side_effect=empty):
            self.refused(entry, 'main_recall_failed')
        self.assertEqual(self.work(entry)['outcome'], 'stored')

    def test_a_main_view_with_one_card_stores_nothing(self):
        self.refused(self.diverged('one-card', main_cards=1), 'edit_pool_too_small')

    def test_a_main_route_that_is_gone_or_replaced_stores_nothing(self):
        entry = self.diverged('route')
        changed = dict(entry[1], installId='9' * 32)
        from memvane.journal import api as journal
        real = journal.select_route
        # Only the main route re-selection sees another install.
        with mock.patch.object(journal, 'select_route', side_effect=lambda cwd, **kw: (
                changed if cwd == str(self.project) else real(cwd, **kw))):
            self.refused(entry, 'main_route_unproved')
        with mock.patch.object(journal, 'verify_selected_route',
                               return_value={'productRouteAllowed': False}):
            self.refused(entry, 'main_route_unproved')

    def test_the_worktree_checks_still_refuse_the_second_case(self):
        entry = self.diverged('checks')
        for root in (self.project, self.linked.root):
            with self.subTest(ignored_in=root.name):
                rule = root / '.gitignore'
                kept = rule.read_bytes() if rule.exists() else None
                rule.write_text(NEW_FILE + '\n', encoding='utf-8')
                self.refused(entry, 'edit_git_ignored')
                if kept is None:
                    rule.unlink()
                else:
                    rule.write_bytes(kept)
        forged = entry[:2] + (dict(entry[2], _memvane_edit_root=str(self.project)),) + entry[3:]
        self.refused(forged, 'edit_checkout_unproved')
        key = 'AKIA' + 'ABCDEFGHIJKLMNOP'
        secret = dict(entry[2], prompt=entry[2]['prompt'] + '\naws_access_key_id = ' + key)
        self.refused(entry[:2] + (secret,) + entry[3:], 'edit_capture_egress')
        self.linked.settings_path.write_text(json.dumps(
            {'name': 'fixture', 'contextLearning': {'capture': False}}), encoding='utf-8')
        self.refused(entry, 'disabled_in_checkout')

    def test_the_worker_process_searches_the_main_view_by_itself(self):
        entry = self.diverged('process')
        entry = entry[:3] + (self.private(entry[3]),) + entry[4:]
        data = json.dumps({'capture': entry, 'started': 1.0}).encode()
        env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(ROOT)}
        env.pop('QMD_SANDBOX', None)
        done = subprocess.run([sys.executable, '-B', str(ROOT / 'entry' / 'run.py'),
                               'learning-capture-worker'], input=data, capture_output=True,
                              timeout=120, env=env, cwd='/')
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        # This install has no learning state folder: the main-view case is refused there.
        [row] = self.capture_rows('process')
        self.assertEqual((row['outcome'], row['reason']),
                         ('edit_view_diverged', 'unsafe_or_missing_state'))


if __name__ == '__main__':
    unittest.main()
