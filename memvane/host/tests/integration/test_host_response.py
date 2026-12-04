"""Selected-route hook responses: SessionStart, gate, posttool, index, Bash, compile and recall.

``SelectedActions`` serves a real selected install (``build_install``); the
recorded durable wakes come from ``Wakes`` (``runtime.api.request``), because
the fixture switch makes the real request a no-op. ``RecallRetry`` and
``HookEntry`` drive the retry and the ``main`` entry over synthetic decisions
by replacing one attempt (``_serve_selected_once``) or the whole serve.
"""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import threading
import time
import unittest
from unittest import mock

from memvane.host import host_response as response
from memvane.host.tests.support import PROMPT, HostInstallCase, Wakes, context
from memvane.journal.types import JournalEvidenceError
from memvane.recall.types import HostResponseError
from tests.support.case import FixtureCase

SESSION_NOTICE = '[memvane] selected source update queued; recall requires a fresh published view.'


class SelectedActions(HostInstallCase):
    def setUp(self):
        super().setUp()
        self.wakes = Wakes().install(self)

    def assert_sync_woken(self):
        """Durable wakes only, all for the main checkout, and no sync ran in the hook."""
        self.assertIn('laya-sync', self.wakes.kinds())
        self.assertLessEqual(set(self.wakes.kinds()), {'laya-sync', 'laya-compile'})
        self.assertEqual({target for _kind, target, _kwargs in self.wakes.calls}, {str(self.project)})

    def test_session_start_explains_replaced_wiki_directory(self):
        wiki = self.fixture.wiki
        original = wiki.with_name('old-wiki')
        wiki.rename(original)
        wiki.mkdir()
        answer = self.serve('update-queued', {'hook_event_name': 'SessionStart'})
        notice = context(answer)
        self.assertIn('restore 후 setup', notice)
        self.assertEqual(notice.count('restore 후 setup'), 1)
        self.assertFalse((wiki / '.memvane-root').exists())

    def test_session_start_explains_invalid_learning_and_records_reason(self):
        path = self.fixture.settings_path
        settings = json.loads(path.read_text(encoding='utf-8'))
        settings['sharedLearning'] = {'root': 'relative'}
        path.write_text(json.dumps(settings), encoding='utf-8')
        answer = self.serve('update-queued', {'hook_event_name': 'SessionStart'})
        notice = context(answer)
        self.assertIn('학습 설정 오류(sharedLearning)', notice)
        self.assertIn('root는 절대 경로', notice)
        rows = [row for row in self.install.events() if row.get('event') == 'settings']
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['outcome'], rows[0]['reason']),
                         ('disabled', 'learning_settings_invalid'))

    def test_hot_journal_recall_queues_owner_recovery_without_context(self):
        from memvane.journal.api import dispatch_target
        from tests.support.sqlite_hot_journal import kill_mid_write
        journal = self.install.state / 'journal.sqlite'
        _before, sidecar = kill_mid_write(journal)
        answer = self.serve('recall', {'prompt': PROMPT, 'hook_event_name': 'UserPromptSubmit'})
        self.assertEqual(context(answer), '')
        self.assertEqual(self.wakes.kinds().count('laya-sync'), 1)
        self.assertTrue(sidecar.exists(), 'the hook must not recover the journal')
        target = dispatch_target(self.project, build=True)
        self.assertFalse(target['terminal'])
        self.assertFalse(sidecar.exists(), 'the sync owner recovers the hot journal')
        self.assertIn('zqheronx', context(self.serve('recall', {'prompt': PROMPT,
                                                              'hook_event_name': 'UserPromptSubmit'})))

    def edit(self, rel, tool='Write', event='PostToolUse', **response_fields):
        payload = {'hook_event_name': event, 'tool_name': tool,
                   'tool_input': {'file_path': rel, 'content': 'x'}}
        if response_fields:
            payload['tool_response'] = response_fields
        return payload

    def test_recall_serves_the_published_card_for_every_host(self):
        for host in ('claude', 'codex', 'hermes'):
            with self.subTest(host=host):
                answer = self.serve('recall', {'prompt': PROMPT, 'session_id': 's-' + host,
                                               'hook_event_name': 'UserPromptSubmit'}, host)
                text = context(answer, host)
                self.assertIn('zqheronx', text)
                self.assertIn('heron.md', text)
                if host != 'hermes':
                    self.assertEqual(answer['hookSpecificOutput']['hookEventName'], 'UserPromptSubmit')
        # The fixture provider refuses query admission: lexical rows serve and
        # the only wake is the provider owner's own sync wake.
        self.assertLessEqual({(kind, target) for kind, target, _kwargs in self.wakes.calls},
                             {('laya-sync', str(self.project))})
        lines = [line for line in self.install.events() if line.get('event') == 'recall']
        self.assertEqual([line['outcome'] for line in lines], ['served'] * 3)
        self.assertTrue(all(line['cards'] and set(line['prompt']) == {'sha256', 'chars'}
                            for line in lines), lines)

    def test_changed_provider_artifact_serves_lexical_and_session_advises_restore(self):
        from memvane.provider.api import fixture_port
        provider_type = type(fixture_port())
        original = provider_type.provider_manifest
        def changed(port, record, profile, *, allow_local_unavailable=False):
            value = original(port, record, profile, allow_local_unavailable=allow_local_unavailable)
            return (value[0], False) if allow_local_unavailable else value
        with mock.patch.object(provider_type, 'provider_manifest', changed):
            for host in ('claude', 'codex', 'hermes'):
                answer = self.serve('recall', {'prompt': PROMPT, 'hook_event_name': 'UserPromptSubmit'}, host)
                self.assertIn('zqheronx', context(answer, host))
                session = self.serve('update-queued', {'hook_event_name': 'SessionStart'}, host)
                notice = session['notice'] if host == 'hermes' else context(session, host)
                self.assertIn('복원한 뒤 다시 온보딩', notice)
            self.assertNotIn('laya-sync', self.wakes.kinds())

    def test_session_start_records_sync_wakes_and_returns_the_queued_notice(self):
        epoch = self.install.epoch()
        for host, action in (('claude', 'update-queued'), ('codex', 'update'),
                             ('hermes', 'update-queued')):
            with self.subTest(host=host, action=action):
                self.wakes.calls.clear()
                answer = self.serve(action, {'hook_event_name': 'SessionStart'}, host)
                self.assert_sync_woken()
                self.assertEqual(self.install.epoch(), epoch)
                if host == 'hermes':
                    self.assertEqual(answer['status'], 'queued')
                    self.assertIn('학습 런타임이 활성화되지 않았습니다', answer['notice'])
                else:
                    output = answer['hookSpecificOutput']
                    self.assertEqual(output['hookEventName'], 'SessionStart')
                    self.assertTrue(output['additionalContext'].startswith(SESSION_NOTICE + '\n'))
                    self.assertIn('학습 런타임이 활성화되지 않았습니다', output['additionalContext'])

    def test_session_start_needs_a_session_event(self):
        with self.assertRaisesRegex(HostResponseError, '^invalid_session_event$'):
            self.serve('update-queued', {'hook_event_name': 'UserPromptSubmit'})
        self.assertEqual(self.wakes.calls, [])

    def test_an_unrecorded_wake_refuses_session_start(self):
        # Outside the fixture switch a dropped wake and a None answer both
        # refuse; under the switch a None answer is the skipped request.
        for status in ('dropped', None):
            with self.subTest(status=status):
                self.wakes.status = status
                with mock.patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': ''}):
                    with self.assertRaisesRegex(HostResponseError, '^selected_sync_enqueue_failed$'):
                        self.serve('update-queued', {'hook_event_name': 'SessionStart'})
        with self.subTest('fixture switch skips the request'):
            self.wakes.status = None
            before = len(self.wakes.calls)
            self.serve('update-queued', {'hook_event_name': 'SessionStart'})
            # The same requests as a queued SessionStart: the deferred sync and compile
            # wakes, then the sync that follows the activated discovery grant.
            root = str(self.project)
            self.assertEqual(self.wakes.calls[before:], [('laya-sync', root, {'start': False}),
                                                        ('laya-compile', root, {'start': False}),
                                                        ('laya-sync', root, {})])
        self.wakes.status = 'deferred_queue_capacity_retained'
        self.serve('update-queued', {'hook_event_name': 'SessionStart'})

    def test_every_session_start_wakes_compile_without_opening_the_ledger(self):
        import sqlite3
        self.serve('update', {'hook_event_name': 'SessionStart'}, 'codex')
        self.wakes.calls.clear()
        before = len(self.install.events())
        connect = sqlite3.connect
        def refuse_pipeline(path, *args, **kwargs):
            if 'wiki-pipeline' in str(path):
                raise AssertionError('hook opened the wiki pipeline ledger')
            return connect(path, *args, **kwargs)
        with mock.patch.object(sqlite3, 'connect', refuse_pipeline):
            self.serve('update', {'hook_event_name': 'SessionStart'}, 'codex')
        self.assertIn('laya-compile', self.wakes.kinds())
        self.assert_sync_woken()
        row = [event for event in self.install.events()[before:] if event.get('event') == 'update'][-1]
        self.assertEqual(row.get('editInbox'), 0)

    def test_a_successful_bash_wakes_the_full_scan_owner_only(self):
        bash = {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',
                'tool_input': {'command': 'git switch qa/feature'}}
        cases = {'ok': ({'exit_code': 0}, True),
                 'official': ({'stdout': '', 'stderr': '', 'interrupted': False}, True),
                 'failed': ({'exit_code': 1}, False),
                 'interrupted': ({'interrupted': True, 'stdout': '', 'stderr': ''}, False),
                 'background': ({'exit_code': 0, 'backgroundTaskId': 'b1'}, False)}
        for name, (tool_response, woken) in cases.items():
            with self.subTest(case=name):
                self.wakes.calls.clear()
                self.assertEqual(self.serve('file-change-event',
                                            {**bash, 'tool_response': tool_response}), {})
                if woken:
                    self.assert_sync_woken()
                else:
                    self.assertEqual(self.wakes.calls, [])

    def test_index_wakes_sync_only_for_a_successful_edit(self):
        self.assertEqual(self.serve('index', self.edit('notes/heron.md')), {})
        self.assert_sync_woken()
        self.wakes.calls.clear()
        self.assertEqual(self.serve('index', self.edit('notes/heron.md', is_error=True)), {})
        self.assertEqual(self.wakes.calls, [])

    def test_an_edit_of_files_inside_and_outside_the_project_records_its_sync_request(self):
        # W3c review F-1: the row of a mixed edit says the wake was queued, as an inside edit's does.
        patch = {'hook_event_name': 'PostToolUse', 'tool_name': 'apply_patch', 'tool_input': {'patch': (
            '*** Begin Patch\n*** Update File: notes/heron.md\n*** Update File: ../outside.md\n*** End Patch')}}
        rows = {}
        for name, payload in (('inside', self.edit('notes/heron.md')), ('mixed', patch),
                              ('outside', self.edit('../outside.md'))):
            self.wakes.calls.clear()
            before = len(self.install.events())
            self.assertEqual(self.main('index', payload)[0], 0)
            row = [event for event in self.install.events()[before:] if event.get('event') == 'index'][-1]
            rows[name] = (row.get('outcome'), row.get('reason'), 'external_edits' in row,
                          'laya-sync' in self.wakes.kinds())
        self.assertEqual(rows['inside'], ('ok', 'sync_requested', False, True))
        self.assertEqual(rows['mixed'], ('ok', 'sync_requested', True, True))
        # An edit outside alone queues no wake of this project and names no request.
        self.assertEqual(rows['outside'][1:], (None, True, False))

    def test_gate_and_posttool_accept_project_and_external_edits(self):
        for action, event in (('gate', 'PreToolUse'), ('posttool', 'PostToolUse')):
            for rel in ('notes/heron.md', '../outside.md'):
                with self.subTest(action=action, rel=rel):
                    self.assertEqual(self.serve(action, self.edit(rel, event=event)), {})
        self.assertEqual(self.serve('gate', self.edit('a.md', event='PreToolUse'), 'hermes'),
                         {'action': 'continue'})
        self.assertEqual(self.wakes.calls, [])

    def test_gate_refuses_an_edit_event_outside_the_project(self):
        from memvane.host.api import serve_selected
        event = {**self.edit('notes/heron.md', event='PreToolUse'), 'cwd': str(self.project.parent)}
        with self.assertRaisesRegex(HostResponseError, '^edit_outside_project$'):
            serve_selected('gate', 'claude', self.select('gate'), event)

    def test_posttool_needs_a_real_patch_target(self):
        patch = {'hook_event_name': 'PostToolUse', 'tool_name': 'apply_patch',
                 'tool_input': {'patch': '*** Begin Patch\n*** Update File: notes/heron.md\n*** End Patch'}}
        self.assertEqual(self.serve('posttool', patch), {})
        empty = {**patch, 'tool_input': {'patch': '*** Begin Patch\n*** End Patch'}}
        with self.assertRaisesRegex(HostResponseError, '^edit_path_missing$'):
            self.serve('posttool', empty)

    def test_compile_hands_the_proved_edit_to_pending_refresh_without_sync_owner(self):
        event = self.edit('notes/heron.md')
        decision = self.select('compile')
        with mock.patch('memvane.runtime.api.sync_owner', side_effect=AssertionError('sync_owner forbidden in hook')), \
             mock.patch('memvane.wiki.intake.api.enqueue_payload',
                        return_value={'queued': 1, 'failed': 0, 'reason': 'pending_recorded'}) as enqueue:
            self.assertEqual(self.serve('compile', event, 'codex'), {})
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(enqueue.call_args.args, ({'cwd': str(self.project), **event, 'engine': 'codex'},))
        self.assertTrue(enqueue.call_args.kwargs['pending_only'])
        self.assertEqual(enqueue.call_args.kwargs['selected_route'][0], decision)
        self.assertIn('laya-compile', self.wakes.kinds())
        self.wakes.calls.clear()
        with mock.patch('memvane.wiki.intake.api.enqueue_payload',
                        return_value={'queued': 1, 'failed': 1, 'failedReason': 'busy', 'reason': 'pending_busy'}):
            self.wakes.calls.clear()
            self.assertEqual(self.serve('compile', event, 'codex'), {})
        self.assertIn('laya-compile', self.wakes.kinds())
        with mock.patch('memvane.wiki.intake.api.enqueue_payload',
                        return_value={'queued': 1, 'failed': 0, 'reason': 'pending_recorded'}), \
             mock.patch('memvane.runtime.api.request', return_value={'status': 'rejected'}):
            with self.assertRaisesRegex(HostResponseError, '^selected_compile_enqueue_failed$'):
                self.serve('compile', event, 'codex')
        with mock.patch('memvane.wiki.intake.api.enqueue_payload', return_value={'queued': -1}):
            with self.assertRaisesRegex(HostResponseError, '^selected_compile_enqueue_failed$'):
                self.serve('compile', event, 'codex')
        order = []
        def record_enqueue(*args, **kwargs):
            order.append('enqueue')
            return {'queued': 1, 'failed': 0, 'reason': 'pending_recorded'}
        def record_wake(kind, *args, **kwargs):
            order.append(kind)
            return {'status': 'queued'}
        with mock.patch('memvane.wiki.intake.api.enqueue_payload', side_effect=record_enqueue) as enqueue, \
             mock.patch('memvane.runtime.api.request', side_effect=record_wake):
            self.wakes.calls.clear()
            self.assertEqual(self.serve('index', event, 'hermes'), {})
            self.assertEqual(enqueue.call_count, 1)
            self.assertIn('enqueue', order)
            self.assertIn('laya-sync', order)
            self.assertIn('laya-compile', order)
            self.assertLess(order.index('enqueue'), order.index('laya-sync'))
            enqueue.reset_mock()
            self.wakes.calls.clear()
            self.assertEqual(self.serve('index', event, 'codex'), {})
            enqueue.assert_not_called()
            self.assertNotIn('laya-compile', self.wakes.kinds())
        with self.assertRaisesRegex(HostResponseError, '^invalid_edit_event$'):
            self.serve('compile', self.edit('notes/heron.md', event='PreToolUse'))

    def test_capture_slot_is_per_call_and_prompt_recall_fills_none(self):
        payload = {'prompt': PROMPT, 'hook_event_name': 'UserPromptSubmit'}
        self.serve('recall', payload, 'hermes')
        self.assertIsNone(response._LEARNING_CAPTURE.get())
        with response.learning_capture() as outer:
            self.serve('recall', payload, 'codex')
            with response.learning_capture() as inner:
                self.serve('recall', payload, 'claude')
            self.assertIs(response._LEARNING_CAPTURE.get(), outer)
        self.assertIsNone(response._LEARNING_CAPTURE.get())
        # Prompt cases are retired (design r3 D): no prompt recall captures.
        self.assertEqual((outer, inner), ([], []))

    def test_main_serves_recall_and_logs_one_event_line(self):
        from memvane.diagnostics import api as diagnostics
        code, out, err = self.main('recall', {'prompt': PROMPT, 'session_id': 'main-1'})
        self.assertEqual(code, 0, err)
        self.assertNotIn('request refused', err)
        self.assertIn('zqheronx', json.loads(out)['hookSpecificOutput']['additionalContext'])
        raw = [line for line in self.install.events() if line.get('session') == 'main-1']
        product = [line for line in raw if not str(line.get('event', '')).startswith('diagnostic.')]
        self.assertEqual([(line['event'], line['outcome']) for line in product], [('recall', 'served')])
        # Default-on detailed diagnostics record the fixture provider fallback alongside the recall row.
        diag_ids = product[0].get('diagnostic_ids') or []
        self.assertEqual(len(diag_ids), 1, product[0])
        diag_id = diag_ids[0]
        parts = [line for line in raw if line.get('event') == 'diagnostic.part' and line.get('diagnostic_id') == diag_id]
        headers = [line for line in raw
                   if line.get('event') == 'diagnostic.header' and line.get('diagnostic_id') == diag_id]
        self.assertEqual(len(headers), 1, headers)
        self.assertEqual(headers[0]['source_event'], 'recall')
        self.assertEqual(headers[0]['parts'], len(parts))
        self.assertGreater(len(parts), 0)
        self.assertEqual(len(raw), len(product) + len(parts) + len(headers))
        rebuilt = diagnostics.reassemble_diagnostic(raw, diag_id)
        self.assertEqual(rebuilt['status'], 'complete')

    def test_main_refuses_a_route_that_changed_under_the_hook_with_one_line(self):
        moved = dict(self.decision, scopeId='0' * 32)
        with mock.patch.object(response, '_reselect', return_value=moved):
            code, out, err = self.main('recall', {'prompt': PROMPT, 'session_id': 'main-2'})
        self.assertEqual((code, out), (3, ''))
        self.assertEqual(err, '[memvane] selected_route_changed; request refused\n')
        lines = [line for line in self.install.events() if line.get('session') == 'main-2']
        self.assertEqual([(line['outcome'], line['reason']) for line in lines],
                         [('refused', 'selected_route_changed')])


def proof(epoch=3, **changes):
    return {'productRouteAllowed': True, 'selectionEpoch': epoch, 'stateFormat': 2,
            'writerFloor': '1.0.0', **changes}


class RecallRetry(unittest.TestCase):
    """One proof or view change inside a recall reselects once; anything else refuses."""

    DECISION = {'state': 'candidate', 'projectRoot': '/synthetic/project', 'installId': 'c' * 32,
                'scopeId': '6' * 32, 'journalPath': '/synthetic/state/journal.sqlite',
                'storePath': '/synthetic/state/store.sqlite', 'storeIncarnation': 'a' * 32}
    SERVED = {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': 'ok'}}

    def setUp(self):
        from memvane.kernel import hook_budget
        patcher = mock.patch.object(hook_budget, '_deadline', None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logged = []
        log = mock.patch.object(response, '_write_selection_log',
                                side_effect=lambda *args, **kwargs: self.logged.append((args, kwargs)))
        log.start()
        self.addCleanup(log.stop)
        emit = mock.patch('memvane.diagnostics.api.emit')
        emit.start()
        self.addCleanup(emit.stop)

    def recall(self, attempts, reselect=None):
        """``attempts``: per attempt, an exception to raise or an answer to return."""
        seen = []

        def once(_action, _host, decision, _payload):
            seen.append(decision)
            step = attempts[len(seen) - 1]
            if isinstance(step, BaseException):
                raise step
            return step
        with mock.patch.object(response, '_serve_selected_once', side_effect=once), \
                mock.patch.object(response, 'select_route',
                                  side_effect=reselect or (lambda *_a, **_k: dict(self.DECISION))) as select:
            try:
                result = response.serve_selected('recall', 'codex', dict(self.DECISION),
                                                 {'prompt': 'find alpha', 'cwd': '/synthetic/project'})
            except Exception as exc:  # noqa: BLE001 - the refusal is the result
                result = exc
        return result, seen, select

    def test_a_change_of_the_same_install_retries_once_from_a_fresh_route(self):
        for exc in (HostResponseError('selected_proof_changed'),
                    HostResponseError('incremental_base_changed'),
                    JournalEvidenceError('host_route_unverified'),
                    JournalEvidenceError('host_decision_changed'),
                    JournalEvidenceError('reader_selection_changed'),
                    ValueError('reader_store_changed')):
            with self.subTest(code=str(exc)):
                self.logged.clear()
                with mock.patch.object(response, '_trace_fields') as fields:
                    result, seen, select = self.recall([exc, self.SERVED])
                self.assertEqual(result, self.SERVED)
                self.assertEqual(len(seen), 2)
                # The retry holds no session exclusions, and its row says so.
                self.assertIn(mock.call(sessionExcluded=0, sessionState='retry'), fields.call_args_list)
                self.assertEqual(select.call_args, mock.call('/synthetic/project', action='recall'))
                self.assertEqual([(args[1], kwargs) for args, kwargs in self.logged],
                                 [('laya_recall_proof_retry', {'retry': str(exc)})])

    def test_a_second_change_still_refuses(self):
        first, second = HostResponseError('selected_proof_changed'), HostResponseError('selected_proof_changed')
        result, seen, select = self.recall([first, second])
        self.assertIs(result, second)
        self.assertEqual((len(seen), select.call_count), (2, 1))

    def test_a_changed_identity_keeps_the_refusal(self):
        for key, value in (('installId', 'f' * 32), ('projectRoot', '/synthetic/other'),
                           ('scopeId', '0' * 32), ('journalPath', '/synthetic/x/journal.sqlite'),
                           ('storePath', '/synthetic/x/store.sqlite'),
                           ('storeIncarnation', 'b' * 32), ('state', 'blocked')):
            with self.subTest(identity=key):
                moved = dict(self.DECISION, **{key: value})
                exc = HostResponseError('selected_proof_changed')
                result, seen, select = self.recall([exc, self.SERVED],
                                                   reselect=lambda *_a, **_k: dict(moved))
                self.assertIs(result, exc)
                self.assertEqual((len(seen), select.call_count), (1, 1))

    def test_other_refusals_are_never_retried(self):
        reader = HostResponseError('selected_proof_changed')
        reader._memvane_reader_attempted = True
        for exc in (HostResponseError('index_stale_sync_queued'),
                    HostResponseError('selected_proof_rolled_back'),
                    JournalEvidenceError('inactive_or_mismatched_journal'),
                    ValueError('reader_endpoint_changed'), reader):
            with self.subTest(code=str(exc)):
                result, seen, select = self.recall([exc, self.SERVED])
                self.assertIs(result, exc)
                self.assertEqual(len(seen), 1)
                select.assert_not_called()

    def test_the_retry_needs_the_armed_hook_budget(self):
        from memvane.kernel import hook_budget
        with self.subTest('budget nearly spent'):
            hook_budget._deadline = time.monotonic() + 0.5
            result, seen, select = self.recall([HostResponseError('selected_proof_changed'), self.SERVED])
            self.assertEqual((str(result), len(seen)), ('selected_proof_changed', 1))
            select.assert_not_called()
        with self.subTest('reselection spends the budget'):
            hook_budget._deadline = time.monotonic() + 10

            def slow(*_a, **_k):
                hook_budget._deadline = time.monotonic() + 0.5
                return dict(self.DECISION)
            result, seen, select = self.recall([HostResponseError('selected_proof_changed'), self.SERVED],
                                               reselect=slow)
            self.assertEqual((str(result), len(seen), select.call_count), ('selected_proof_changed', 1, 1))
        with self.subTest('enough budget'):
            hook_budget._deadline = time.monotonic() + 10
            result, seen, _select = self.recall([HostResponseError('selected_proof_changed'), self.SERVED])
            self.assertEqual((result, len(seen)), (self.SERVED, 2))

    def test_the_retry_drops_the_first_attempts_learning_capture(self):
        def first(*_args):
            response._set_learning_capture(('codex', 'first'))
            raise HostResponseError('selected_proof_changed')
        captured = []

        def second(*_args):
            captured.append(list(slot))
            return self.SERVED
        with response.learning_capture() as slot:
            attempts = iter((first, second))
            with mock.patch.object(response, '_serve_selected_once',
                                   side_effect=lambda *args: next(attempts)(*args)), \
                    mock.patch.object(response, 'select_route', return_value=dict(self.DECISION)):
                result = response.serve_selected('recall', 'codex', dict(self.DECISION),
                                                 {'prompt': 'find alpha', 'cwd': '/synthetic/project'})
        self.assertEqual(result, self.SERVED)
        self.assertEqual(captured, [[]])

    def test_overlapping_recalls_keep_their_own_floor_and_wakes(self):
        # Hermes serves recalls in process: a concurrent or nested recall must
        # neither reset another one's epoch floor nor share its wakes.
        from memvane.recall import api as recall
        a_ready, b_done = threading.Event(), threading.Event()
        outcome = {}

        def epoch(value):
            recall.recall_epoch({'selectionEpoch': value})

        def once(_action, _host, decision, _payload):
            root = decision['projectRoot']
            if root == '/p/a':
                epoch(5)
                epoch(6)
                recall.recall_sync_wake('/p/a')
                a_ready.set()
                b_done.wait(5)
                response.serve_selected('recall', 'hermes', {'projectRoot': '/p/n'}, {'prompt': 'q'})
                recall.recall_sync_wake('/p/a')
                recall.recall_sync_wake('/p/a2')
                try:
                    epoch(5)
                except HostResponseError as exc:
                    outcome['a'] = str(exc)
                return {}
            if root == '/p/b':
                a_ready.wait(5)
                epoch(1)
                recall.recall_sync_wake('/p/b')
                recall.recall_sync_wake('/p/b')
                return {}
            epoch(0)
            recall.recall_sync_wake(root)
            return {}

        def run(root):
            try:
                response.serve_selected('recall', 'claude', {'projectRoot': root}, {'prompt': 'q'})
            finally:
                if root == '/p/b':
                    b_done.set()
        wakes = Wakes()
        with mock.patch.object(response, '_serve_selected_once', side_effect=once), \
                mock.patch('memvane.runtime.api.request', side_effect=wakes):
            threads = [threading.Thread(target=run, args=(root,)) for root in ('/p/a', '/p/b')]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            recall.recall_sync_wake('/p/free')
            recall.recall_sync_wake('/p/free')
        self.assertEqual(outcome.get('a'), 'selected_proof_rolled_back')
        self.assertEqual(sorted(target for _kind, target, _kwargs in wakes.calls),
                         ['/p/a', '/p/a2', '/p/b', '/p/free', '/p/free', '/p/n'])


class HookEntry(FixtureCase):
    """``host_response.main``: one JSON answer on stdout or a terse refusal with exit 3."""

    def setUp(self):
        super().setUp()
        from memvane.kernel import hook_budget
        budget = mock.patch.object(hook_budget, '_deadline', None)  # main arms the module budget
        budget.start()
        self.addCleanup(budget.stop)
        self.payload = self.tmp / 'payload.json'
        self.payload.write_text(json.dumps({'prompt': 'find alpha', 'cwd': str(self.tmp)}),
                                encoding='utf-8')
        self.selection = {'state': 'candidate', 'projectRoot': str(self.tmp)}

    def main(self, action, serve, **patches):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(response, 'select_hook_route', return_value=self.selection), \
                mock.patch.object(response, 'select_route', return_value=self.selection), \
                mock.patch.object(response, 'serve_selected', side_effect=serve), \
                mock.patch('memvane.diagnostics.api.emit'), \
                redirect_stdout(out), redirect_stderr(err):
            code = response.main(['serve-hook', action, 'claude', str(self.payload), str(self.tmp)])
        return code, out.getvalue(), err.getvalue()

    def test_refusals_exit_three_with_their_fixed_code_and_no_output(self):
        from memvane.kernel.errors import IndexContractError
        cases = ((HostResponseError('index_stale_sync_queued'), 'index_stale_sync_queued'),
                 (HostResponseError('selected_provider_preparing'), 'selected_provider_preparing'),
                 (IndexContractError('vector_deadline_exceeded'), 'vector_deadline_exceeded'),
                 (IndexContractError('reader_snapshot_unpinned'), 'reader_snapshot_unpinned'),
                 (IndexContractError('reader_selection_unproved'), 'reader_selection_unproved'),
                 (JournalEvidenceError('reader_store_recovery_pending'), 'reader_store_recovery_pending'),
                 (IndexContractError('reader_secret_prompt=synthetic-secret'),
                  'selected_proof_or_query_failed'),
                 (RuntimeError('boom /secret/path'), 'selected_proof_or_query_failed'),
                 (KeyError('projectRoot'), 'selected_proof_or_query_failed'))
        for raised, code in cases:
            with self.subTest(code=code):
                status, out, err = self.main('recall', raised)
                self.assertEqual((status, out), (3, ''))
                self.assertEqual(err, f'[memvane] {code}; request refused\n')

    def test_the_event_line_names_the_code_never_the_message(self):
        from memvane.kernel.errors import IndexContractError
        for error, reason in ((IndexContractError('reader_sidecar_revision_unproved'),
                               'reader_sidecar_revision_unproved'),
                              (IndexContractError('reader_secret_prompt=synthetic-secret'),
                               'selected_proof_or_query_failed')):
            with self.subTest(reason=reason):
                with mock.patch('memvane.diagnostics.api.emit') as emit:
                    with self.assertRaises(IndexContractError):
                        with response._event_scope('recall', 'claude', self.selection,
                                                   {'prompt': 'synthetic-secret'}):
                            raise error
                self.assertEqual(emit.call_args.kwargs['reason'], reason)
                self.assertNotIn('synthetic-secret', json.dumps(emit.call_args.kwargs, default=str))

    def test_an_unselected_route_is_refused_before_any_serve(self):
        self.selection = {'state': 'legacy'}
        status, out, err = self.main('recall', AssertionError('served'))
        self.assertEqual((status, out), (3, ''))
        self.assertEqual(err, '[memvane] selected_route_unavailable; request refused\n')

    def test_main_arms_the_hook_budget_before_route_selection(self):
        from memvane.kernel import hook_budget
        seen = {}

        def select(*_args):
            seen['select'] = hook_budget.deadline()
            return self.selection
        before = time.monotonic()
        with mock.patch.object(hook_budget, '_deadline', None), \
                mock.patch.object(response, 'select_hook_route', side_effect=select), \
                mock.patch.object(response, 'select_route', return_value=self.selection), \
                mock.patch.object(response, 'serve_selected', return_value={}), \
                mock.patch.object(response, '_capture_learning'), \
                mock.patch.dict(os.environ, {'QMD_HOOK_DEADLINE_MONO': ''}), \
                redirect_stdout(io.StringIO()):
            status = response.main(['serve-hook', 'recall', 'claude', str(self.payload), str(self.tmp)])
            exported = os.environ.get('QMD_HOOK_DEADLINE_MONO')
        self.assertEqual(status, 0)
        self.assertGreater(seen['select'], before)
        self.assertLessEqual(seen['select'], before + hook_budget.MAX_SECONDS)
        self.assertEqual(exported, '')

    def test_capture_runs_after_the_answer_is_flushed_and_never_changes_it(self):
        answer = {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': 'ctx'}}
        events = []
        stdout = io.StringIO()

        def serve(*_args):
            response._set_learning_capture(('codex', self.selection, {}, {}, [], []))
            return answer

        def capture(*_args, **_kwargs):
            events.append(stdout.getvalue())
        for action in ('recall', 'posttool'):
            with self.subTest(action=action):
                events.clear()
                stdout.seek(0)
                stdout.truncate()
                with mock.patch.object(response, 'select_hook_route', return_value=self.selection), \
                        mock.patch.object(response, 'select_route', return_value=self.selection), \
                        mock.patch.object(response, 'serve_selected', side_effect=serve), \
                        mock.patch.object(response, '_dispatch_learning_capture', side_effect=capture), \
                        redirect_stdout(stdout):
                    code = response.main(['serve-hook', action, 'codex', str(self.payload),
                                          str(self.tmp)])
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(stdout.getvalue()), answer)
                # Only the edit recall (posttool) captures; prompt cases are retired.
                self.assertEqual(len(events), 1 if action == 'posttool' else 0)
                if events:
                    self.assertEqual(json.loads(events[0]), answer)
                self.assertIsNone(response._LEARNING_CAPTURE.get())

    def test_capture_dispatch_uses_owned_child_and_records_spawn_failure(self):
        slot = [('codex', self.selection, {'session_id': 'fixture'}, {}, [], [])]
        captured = []
        def spawn(_argv, **kwargs):
            captured.append((json.load(kwargs['stdin']), kwargs['start_new_session']))
        with mock.patch('memvane.kernel.bundle_paths.entry_argv', return_value=['synthetic']), \
             mock.patch('subprocess.Popen', side_effect=spawn):
            response._dispatch_learning_capture(slot, 42.0)
        self.assertEqual(slot, [])
        self.assertEqual((captured[0][0]['started'], captured[0][1]), (42.0, True))
        slot = [('codex', self.selection, {}, {}, [], [])]
        with mock.patch('memvane.kernel.bundle_paths.entry_argv', return_value=['synthetic']), \
             mock.patch('subprocess.Popen', side_effect=OSError('synthetic')), \
             mock.patch('memvane.diagnostics.api.emit') as emit:
            response._dispatch_learning_capture(slot, 42.0)
        self.assertEqual(emit.call_args.kwargs['reason'], 'dispatch_failed')

    def test_capture_child_entry_records_disabled_outcome(self):
        import subprocess
        state = self.home / 'capture-state'
        state.mkdir(mode=0o700)
        decision = dict(self.selection, journalPath=str(state/'journal'), installId='fixture')
        slot = [('codex', decision, {'session_id': 'fixture'}, {}, [], [])]
        children = []
        original = subprocess.Popen
        def spawn(*args, **kwargs):
            child = original(*args, **kwargs)
            children.append(child)
            return child
        with mock.patch('subprocess.Popen', side_effect=spawn):
            response._dispatch_learning_capture(slot, time.monotonic())
        self.assertEqual(children[0].wait(timeout=10), 0)
        log = state/'events.jsonl'
        self.wait_until(lambda: log.exists() and bool(log.read_text()), timeout=10)
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([(row['event'], row['outcome']) for row in rows],
                         [('learning.capture', 'disabled')])
        self.assertIsInstance(rows[0]['ms'], int)


if __name__ == '__main__':
    unittest.main()
