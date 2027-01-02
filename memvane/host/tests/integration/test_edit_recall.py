"""Edit-time recall: the failure-silent tail of the selected ``posttool`` action.

Design r3 A and review B-1/B-2: the edit proof finishes first, then a recall
with the edit's own text injects at most two cards new to the session as
PostToolUse ``additionalContext`` (Claude, Codex). The tail never refuses,
never records a sync wake and keeps per-session state in the install state root.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from unittest import mock

from memvane.host import edit_recall
from memvane.host import host_response as response
from memvane.host.tests.support import CARD_BODY, PROMPT, HostInstallCase, Wakes, context
from tests.support.install_builder import ROOT

EDIT_TEXT = ('Field notes for the pond survey. The emerald heron keeps the marker zqheronx '
             'beside the north pond, and the survey records each visit of the emerald heron '
             'with the date and the marker it carried. The marker zqheronx stays the same '
             'across every visit recorded in this survey.\n')
NEW_FILE = 'notes/pond.md'


def edit_payload(session, tool='Write', rel=NEW_FILE, text=EDIT_TEXT, **extra):
    if tool == 'Write':
        details = {'file_path': rel, 'content': text}
    elif tool == 'Edit':
        details = {'file_path': rel, 'old_string': 'x', 'new_string': text}
    elif tool == 'MultiEdit':
        half = len(text) // 2
        details = {'file_path': rel, 'edits': [{'old_string': 'a', 'new_string': text[:half]},
                                               {'old_string': 'b', 'new_string': text[half:]}]}
    elif tool == 'NotebookEdit':
        details = {'notebook_path': rel, 'new_source': text, 'cell_id': 'c1'}
    else:
        lines = ''.join('+' + line + '\n' for line in text.splitlines())
        details = {'command': '*** Begin Patch\n*** Add File: ' + rel + '\n' + lines + '*** End Patch'}
    return {'hook_event_name': 'PostToolUse', 'session_id': session, 'tool_name': tool,
            'tool_input': details, 'tool_use_id': 'tool-' + session, **extra}


class EditRecall(HostInstallCase):
    def test_s01_t04_file_rule_is_applied_to_edit_query_before_capture(self):
        from memvane.host.edit_recall import Skip, edit_query

        root = self.home / 'edit-policy'
        root.mkdir()
        (root / 'docs').mkdir()
        draft = root / 'docs/draft.md'
        edited = ('A synthetic update to local documentation. ' * 6).strip()
        draft.write_text(edited)
        decision = {'projectRoot': str(root), 'recallSettings': {'skipPaths': ['/docs/draft.md']}}
        payload = {'tool_name': 'Write', 'tool_input': {'content': edited}}
        with self.assertRaisesRegex(Skip, '^skip_paths$'):
            edit_query(decision, payload, root, ['docs/draft.md'])
        paths, text, operation, _truncated = edit_query(decision, payload, root, ['docs/keep.md'])
        self.assertEqual(([str(path) for path in paths], text, operation),
                         (['docs/keep.md'], edited, 'write'))

    def test_inside_edit_normalizes_external_ancestor_and_dot_dot(self):
        from memvane.host.edit_recall import Skip, edit_query

        root = self.fixture.root
        alias = self.home / 'ancestor-alias'
        alias.symlink_to(root.parent, target_is_directory=True)
        (root / 'inside-link').symlink_to(root / 'notes', target_is_directory=True)
        payload = edit_payload('aliases')
        decision = {'projectRoot': str(root), 'recallSettings': {'skipPaths': []}}
        for path in (str(alias / root.name / NEW_FILE), 'notes/../' + NEW_FILE,
                     '../' + root.name + '/' + NEW_FILE):
            with self.subTest(path=path):
                paths, text, operation, _ = edit_query(decision, payload, root, [path])
                self.assertEqual(([str(item) for item in paths], text, operation), ([NEW_FILE], EDIT_TEXT, 'write'))
        with self.assertRaisesRegex(Skip, '^skip_outside_project$'):
            edit_query(decision, payload, root, ['inside-link/../' + NEW_FILE])


    def setUp(self):
        super().setUp()
        self.wakes = Wakes().install(self)
        self.fixture.write_note(NEW_FILE, EDIT_TEXT)

    def edit_events(self, session=None):
        return [row for row in self.install.events() if row.get('event') == 'recall.edit'
                and (session is None or row.get('session') == session)]

    def posttool(self, payload, host='claude', cwd=None):
        with response.learning_capture() as slot:
            answer = self.serve('posttool', payload, host, cwd=cwd)
        return answer, list(slot)

    def test_each_edit_tool_injects_for_both_hosts(self):
        for host in ('claude', 'codex'):
            for tool in ('Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'apply_patch'):
                if host == 'codex' and tool in ('MultiEdit', 'NotebookEdit'):
                    continue
                session = f'{host}-{tool}'
                with self.subTest(host=host, tool=tool):
                    answer, capture = self.posttool(edit_payload(session, tool), host)
                    self.assertEqual(answer['hookSpecificOutput']['hookEventName'], 'PostToolUse')
                    self.assertIn('zqheronx', context(answer))
                    self.assertIn('edit recall', context(answer))
                    [row] = self.edit_events(session)
                    self.assertEqual((row['outcome'], row['selection']), ('served', 'default_rank'))
                    self.assertEqual(row['cards'], row['selected'])
                    self.assertEqual(row['pool'], 1)
                    self.assertEqual(len(capture), 1)
                    entry = capture[0]
                    self.assertEqual(entry[2]['_memvane_request_id'], row['request_id'])
                    self.assertEqual(entry[2]['edit_event']['injected_ids'],
                                     [card['path'] for card in row['cards']])
                    self.assertEqual([item['path'] for item in entry[5]],
                                     [card['path'] for card in row['selected']])
        self.assertEqual(self.wakes.calls, [])

    def test_same_session_never_reinjects_a_card(self):
        first, _ = self.posttool(edit_payload('again'))
        self.assertIn('zqheronx', context(first))
        with mock.patch.object(edit_recall, 'throttled', return_value=False):
            second, _ = self.posttool(edit_payload('again'))
        self.assertEqual(second, {})
        rows = self.edit_events('again')
        self.assertEqual([row['outcome'] for row in rows], ['served', 'empty'])
        self.assertEqual(rows[1]['repeated'], 1)

    def test_a_card_from_prompt_recall_is_not_injected_again(self):
        code, out, err = self.main('recall', {'prompt': PROMPT, 'session_id': 'prompt-first',
                                              'hook_event_name': 'UserPromptSubmit'})
        self.assertEqual(code, 0, err)
        self.assertIn('zqheronx', out)
        answer, _ = self.posttool(edit_payload('prompt-first'))
        self.assertEqual(answer, {})
        [row] = self.edit_events('prompt-first')
        self.assertEqual((row['outcome'], row['repeated']), ('empty', 1))

    def test_throttle_skips_a_second_edit_within_a_minute(self):
        first, _ = self.posttool(edit_payload('throttle'))
        self.assertIn('zqheronx', context(first))
        second, capture = self.posttool(edit_payload('throttle', rel='notes/other.md'))
        self.assertEqual((second, capture), ({}, []))
        self.assertEqual(len(self.edit_events('throttle')), 1)
        lines = [row for row in self.install.events()
                 if row.get('session') == 'throttle' and row.get('event') == 'posttool']
        self.assertEqual(lines[-1].get('editRecall'), 'skip_throttled')

    def test_a_held_session_lock_skips_the_recall(self):
        from memvane.diagnostics.api import state_root_for_decision
        state = state_root_for_decision(self.decision) / edit_recall.SESSION_DIR
        state.mkdir(mode=0o700, exist_ok=True)
        path = state / (hashlib.sha256(b'held').hexdigest() + '.json')
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            answer, capture = self.posttool(edit_payload('held'))
        finally:
            os.close(fd)
        self.assertEqual((answer, capture), ({}, []))
        self.assertEqual(self.edit_events('held'), [])

    def test_session_state_is_private_and_keeps_no_text(self):
        self.posttool(edit_payload('private'))
        from memvane.diagnostics.api import state_root_for_decision
        state = state_root_for_decision(self.decision) / edit_recall.SESSION_DIR
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)
        [path] = state.iterdir()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.name, hashlib.sha256(b'private').hexdigest() + '.json')
        stored = path.read_text()
        self.assertNotIn('zqheronx', stored)
        self.assertNotIn(NEW_FILE, stored)

    def test_skip_rules_run_no_recall(self):
        cases = (('.hidden/notes.md', EDIT_TEXT), ('node_modules/pkg/readme.md', EDIT_TEXT),
                 ('.memvane/wiki/new.md', EDIT_TEXT), ('notes/short.md', 'too short'),
                 ('notes/yarn.lock', EDIT_TEXT), ('notes/app.min.js', EDIT_TEXT),
                 ('notes/app.js.map', EDIT_TEXT), ('notes/image.png', EDIT_TEXT),
                 ('../outside.md', EDIT_TEXT))
        for index, (rel, text) in enumerate(cases):
            with self.subTest(rel=rel):
                session = f'skip-{index}'
                answer, capture = self.posttool(edit_payload(session, rel=rel, text=text))
                self.assertEqual((answer, capture), ({}, []))
                self.assertEqual(self.edit_events(session), [])

    def test_skip_paths_and_switch_and_failed_edit_and_hermes(self):
        with mock.patch.dict(os.environ, {'MEMVANE_EDIT_RECALL': 'off'}):
            self.assertEqual(self.posttool(edit_payload('off'))[0], {})
        failed = edit_payload('failed', tool_response={'success': False})
        self.assertEqual(self.posttool(failed)[0], {})
        self.assertEqual(self.posttool(edit_payload('hermes'), 'hermes')[0], {})
        self.assertEqual(self.posttool({**edit_payload('x'), 'session_id': None})[0], {})
        settings = dict(self.decision['recallSettings'], skipPaths=['notes'])
        with mock.patch.dict(self.decision, recallSettings=settings):
            with self.assertRaises(edit_recall.Skip):
                edit_recall.edit_query(self.decision, edit_payload('s'), self.project, [NEW_FILE])
        self.assertEqual(self.edit_events(), [])

    def test_a_self_citing_card_is_not_injected_but_stays_in_the_pool(self):
        payload = edit_payload('self', rel='notes/heron.md')
        answer, capture = self.posttool(payload)
        self.assertEqual(answer, {})
        [row] = self.edit_events('self')
        self.assertEqual((row['selfCited'], row['pool'], row['cards']), (1, 1, []))
        self.assertEqual(len(capture[0][4]), 1)

    def test_selector_choice_injects_up_to_two_cards(self):
        def select(pool, **kwargs):
            seen.update(kwargs)
            return {'reason': 'selected', 'final_results': list(pool), 'resources': {
                'pairs': 1, 'batches': 1, 'forward_seconds': 0.25, 'device': 'mps:0',
                'planned_pairs': 1}}
        seen = {}
        with mock.patch('memvane.learning.api.selector_prepared', return_value=True), \
                mock.patch('memvane.learning.api.select_published', side_effect=select):
            answer, _ = self.posttool(edit_payload('selector'))
        self.assertIn('zqheronx', context(answer))
        self.assertTrue(seen['skip_busy'])
        self.assertLessEqual(len(seen['prompt']), 2000)
        [row] = self.edit_events('selector')
        self.assertEqual((row['selection'], row['selectorReason']), ('selector', 'selected'))
        self.assertEqual((row['selectorPairs'], row['selectorBatches'], row['selectorDevice']),
                         (1, 1, 'mps'))
        self.assertEqual(row['selectorBatchMs'], 250.0)

    def test_selector_past_its_deadline_falls_back_to_one_ranked_card(self):
        def stalled(pool, **kwargs):
            # The selector gives up at its own deadline (live_select's timeout).
            self.assertLess(kwargs['deadline'], time.monotonic() + edit_recall.EDIT_RECALL_SECONDS)
            return {'reason': 'timeout', 'final_results': []}
        with mock.patch('memvane.learning.api.selector_prepared', return_value=True), \
                mock.patch('memvane.learning.api.select_published', side_effect=stalled):
            answer, capture = self.posttool(edit_payload('stall'))
        self.assertIn('zqheronx', context(answer))
        [row] = self.edit_events('stall')
        self.assertEqual((row['selection'], row['selectorReason']), ('default_rank', 'ranked'))
        self.assertEqual(len(capture), 1)

    def test_selected_edit_records_only_identity_of_a_rejected_card(self):
        alternate = self.fixture.write_note('notes/other.md', 'Alternate original.\n')
        card = self.fixture.write_card('migration.md', title='Emerald heron', sources=[alternate],
                                       body=CARD_BODY + 'An alternate marker.\n')
        self.fixture.git('add', '--', str(alternate), str(card))
        self.fixture.commit('publish a second selector candidate', everything=False)
        self.install.settle()
        stale = self.project / 'notes/heron.md'
        stale.write_bytes(stale.read_bytes()[::-1])

        def select(pool, **_kwargs):
            self.assertEqual(len(pool), 2)
            return {'reason': 'selected', 'final_results': pool}

        with mock.patch('memvane.learning.api.selector_prepared', return_value=True), \
                mock.patch('memvane.learning.api.select_published', side_effect=select):
            answer, capture = self.posttool(edit_payload('selector-drops-stale'))
        self.assertIn('An alternate marker.', context(answer))
        [event] = self.edit_events('selector-drops-stale')
        self.assertEqual((event['outcome'], event['rankedOverlap']), ('served', 2))
        self.assertEqual([Path(row['path']).name for row in event['cards']], ['migration.md'])
        self.assertEqual(event['selected'], event['cards'])
        [dropped] = event['sourceRejectedCards']
        self.assertEqual(set(dropped), {'path', 'sha'})
        self.assertEqual(Path(dropped['path']).name, 'heron.md')
        expected_sha = hashlib.sha256((self.fixture.wiki / 'heron.md').read_bytes()).hexdigest()
        self.assertEqual(dropped['sha'], expected_sha)
        self.assertNotIn(EDIT_TEXT.strip(), json.dumps(event))
        self.assertEqual(capture[0][2]['edit_event']['injected_ids'], [event['cards'][0]['path']])

    def test_ranked_edit_drops_a_stale_top_card_without_refilling(self):
        lower = self.fixture.write_note('notes/migration.md', 'Unchanged supporting source.\n')
        card = self.fixture.write_card('migration.md', title='Emerald heron', sources=[lower],
                                       body=CARD_BODY + 'A separate supporting card.\n')
        self.fixture.git('add', '--', str(lower), str(card))
        self.fixture.commit('publish a second ranked card', everything=False)
        self.install.settle()
        top = self.project / 'notes/heron.md'

        answer, capture = self.posttool(edit_payload('fresh-top'))
        self.assertIn('zqheronx', context(answer))
        [event] = self.edit_events('fresh-top')
        self.assertEqual((event['outcome'], event['selection'], event['pool']), ('served', 'default_rank', 2))
        self.assertEqual([Path(row['path']).name for row in event['cards']], ['heron.md'])
        self.assertEqual({Path(row['path']).name for row in capture[0][4]}, {'heron.md', 'migration.md'})

        original = top.read_bytes()
        top.write_bytes(original[::-1])
        for session, lower_present in (('stale-top', True), ('all-stale', False)):
            with self.subTest(lower_present=lower_present):
                if not lower_present:
                    lower.unlink()
                answer, capture = self.posttool(edit_payload(session))
                [event] = self.edit_events(session)
                self.assertEqual((answer, event['outcome'], event['reason'], event['cards']),
                                 ({}, 'empty', 'source_currentness_empty', []))
                self.assertEqual((event['selection'], event['pool'], event['selected']), ('default_rank', 2, []))
                self.assertEqual(capture[0][5], [])
                self.assertEqual(capture[0][2]['edit_event']['injected_ids'], [])

        self.fixture.git('restore', '--', 'notes/heron.md')
        restored, _ = self.posttool(edit_payload('restored-top'))
        self.assertIn('zqheronx', context(restored))
        [event] = self.edit_events('restored-top')
        self.assertEqual([Path(row['path']).name for row in event['cards']], ['heron.md'])

    def test_search_past_the_budget_injects_nothing_and_captures_nothing(self):
        from memvane.recall import api as recall_api
        original = recall_api.serve_endpoint_recall

        def slow(*args, **kwargs):
            answer = original(*args, **kwargs)
            time.sleep(0.8)  # the answer arrives after the tail's budget
            return answer
        # No hook entry time: the tail's budget counts from its own start, so
        # route proof time before the tail cannot spend it.
        with mock.patch.object(edit_recall, 'EDIT_RECALL_SECONDS', 0.6), \
                mock.patch.object(edit_recall, 'SELECTOR_RESERVE_SECONDS', 0.1), \
                mock.patch.object(edit_recall, '_HOOK_STARTED', None), \
                mock.patch.object(recall_api, 'serve_endpoint_recall', side_effect=slow):
            answer, capture = self.posttool(edit_payload('budget'))
        self.assertEqual((answer, capture), ({}, []))
        [row] = self.edit_events('budget')
        self.assertEqual((row['outcome'], row['reason']), ('budget_exceeded', 'edit_recall_budget'))

    def test_a_proof_change_inside_the_tail_answers_empty(self):
        from memvane.recall.types import HostResponseError
        with mock.patch('memvane.recall.api.serve_endpoint_recall',
                        side_effect=HostResponseError('selected_proof_changed')):
            answer, capture = self.posttool(edit_payload('moved'))
        self.assertEqual((answer, capture), ({}, []))
        [row] = self.edit_events('moved')
        self.assertEqual((row['outcome'], row['reason']), ('refused', 'selected_proof_changed'))

    def test_event_and_capture_keep_no_edited_path(self):
        answer, capture = self.posttool(edit_payload('nopath'))
        self.assertIn('zqheronx', context(answer))
        [row] = self.edit_events('nopath')
        dumped = json.dumps(row)
        self.assertNotIn(NEW_FILE, dumped)
        self.assertNotIn('Field notes', dumped)
        event = capture[0][2]['edit_event']
        self.assertNotIn(NEW_FILE, json.dumps(event))
        self.assertEqual(event['path_sha256'], hashlib.sha256(NEW_FILE.encode()).hexdigest())
        self.assertEqual(capture[0][2]['prompt'], EDIT_TEXT)

    def test_the_captured_case_joins_the_event_by_request_id(self):
        # A superset of the first card's words: the same search finds both.
        # Recall serves only cards with compiler provenance (``sourceRevisions``).
        self.fixture.write_card('pond.md', title='North pond', sources=[self.project / 'notes/heron.md'],
                                body=CARD_BODY.strip() + ' The survey copy.\n')
        self.fixture.commit('second card')
        self.install.settle()
        answer, capture = self.posttool(edit_payload('joined'))
        self.assertIn('zqheronx', context(answer))
        [row] = self.edit_events('joined')
        host, decision, payload, settings, pool, selected = capture[0]
        self.assertEqual(len(pool), 2)
        state = self.tmp / 'learning-state'
        state.mkdir(mode=0o700)
        settings = dict(settings, contextLearning={**settings['contextLearning'],
                                                   'stateRoot': str(state)})
        from memvane.learning.api import capture_recall
        self.assertEqual(capture_recall(host, decision, payload, settings, pool, selected), 'stored')
        [database] = state.rglob('learning.sqlite3')
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(str(database))) as db:
            [(raw,)] = db.execute('SELECT body FROM samples').fetchall()
        sample = json.loads(raw)
        self.assertEqual((sample['schema_version'], sample['request_id']), (5, row['request_id']))
        self.assertEqual(sample['edit_event']['injected_ids'], [card['path'] for card in row['cards']])
        self.assertEqual(sample['sampling']['baseline_selected_ids'],
                         [card['path'] for card in row['selected']])
        self.assertEqual(sample['prompt']['text'], EDIT_TEXT)
        self.assertNotIn(NEW_FILE, raw)
        self.assertNotIn('sources:', raw)

    def test_a_capture_started_13_seconds_after_the_hook_is_still_stored(self):
        self.fixture.write_card('pond.md', title='North pond', sources=[self.project / 'notes/heron.md'],
                                body=CARD_BODY.strip() + ' The survey copy.\n')
        self.fixture.commit('second card')
        self.install.settle()
        answer, capture = self.posttool(edit_payload('late'))
        self.assertIn('zqheronx', context(answer))
        [row] = self.edit_events('late')
        host, decision, payload, settings, pool, selected = capture[0]
        state = self.tmp / 'late-state'
        state.mkdir(mode=0o700)
        settings = dict(settings, contextLearning={**settings['contextLearning'],
                                                   'stateRoot': str(state)})
        # 13 s before the worker starts on either clock: macOS system Python
        # 3.9 starts monotonic near zero per process, 3.13 shares one clock.
        started = min(time.monotonic() - 13, -13.0)
        data = json.dumps({'capture': [host, decision, payload, settings, pool, selected],
                           'started': started})
        env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(ROOT)}
        env.pop('QMD_SANDBOX', None)
        done = subprocess.run([__import__('sys').executable, '-B', str(ROOT / 'entry' / 'run.py'),
                               'learning-capture-worker'], input=data.encode('utf-8'),
                              capture_output=True, timeout=120, env=env, cwd='/')
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        [database] = state.rglob('learning.sqlite3')
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(str(database))) as db:
            [(raw,)] = db.execute('SELECT body FROM samples').fetchall()
        self.assertEqual(json.loads(raw)['request_id'], row['request_id'])
        statuses = [(event['outcome']) for event in self.install.events()
                    if event.get('event') == 'learning.capture']
        self.assertIn('stored', statuses)
        self.assertNotIn('capture_deadline', statuses)

    def test_a_project_without_learning_still_gets_edit_recall(self):
        # The fixture install has no learning enrollment: injection only.
        answer, capture = self.posttool(edit_payload('unenrolled'))
        self.assertIn('zqheronx', context(answer))
        host, decision, payload, settings, pool, selected = capture[0]
        off = dict(settings, contextLearning={**settings['contextLearning'], 'capture': False})
        from memvane.learning.api import capture_recall
        self.assertEqual(capture_recall(host, decision, payload, off, pool, selected), 'disabled')

    def linked_session(self, name, session):
        """``(worktree, capture entries)`` of an edit in a session opened in a linked worktree."""
        linked = self.fixture.linked_worktree(name, name + '-branch')
        linked.write_note(NEW_FILE, EDIT_TEXT)
        return linked, lambda: self.posttool(edit_payload(session), cwd=linked.root)

    def store(self, entry, state):
        host, decision, payload, settings, pool, selected = entry
        settings = dict(settings, contextLearning={**settings['contextLearning'],
                                                   'stateRoot': str(state)})
        from memvane.learning.api import capture_recall
        return capture_recall(host, decision, payload, settings, pool, selected)

    def second_card(self):
        self.fixture.write_card('pond.md', title='North pond', sources=[self.project / 'notes/heron.md'],
                                body=CARD_BODY.strip() + ' The survey copy.\n')
        self.fixture.git('add', '--', '.memvane/wiki/pond.md')
        self.fixture.commit('second card', everything=False)

    def test_a_linked_worktree_session_captures_while_its_view_equals_the_main_head(self):
        self.second_card()
        linked, edit = self.linked_session('wt', 'linked')
        self.install.settle()
        answer, [entry] = edit()
        self.assertIn('zqheronx', context(answer))
        [row] = self.edit_events('linked')
        self.assertEqual((row['outcome'], row['editTarget'], row['pool']), ('served', 'linked', 2))
        payload = entry[2]
        self.assertEqual((payload['_memvane_view'], payload['_memvane_edit_target'],
                          payload['_memvane_edit_root'], payload['cwd']),
                         ('linked', 'linked', str(linked.root), str(self.project)))
        self.assertEqual(entry[1]['projectRoot'], str(self.project))
        state = self.tmp / 'linked-state'
        state.mkdir(mode=0o700)
        self.assertEqual(self.store(entry, state), 'stored')
        [database] = state.rglob('learning.sqlite3')
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(str(database))) as db:
            [(raw,)] = db.execute('SELECT body FROM samples').fetchall()
        sample = json.loads(raw)
        self.assertTrue(sample['sampling']['complete_within_returned_bound'])
        self.assertEqual(sample['request_id'], row['request_id'])
        self.assertNotIn('_memvane', raw)
        self.assertEqual(self.wakes.calls, [])

    def test_a_diverged_linked_view_is_never_stored_as_its_own_pool(self):
        self.second_card()
        linked, edit = self.linked_session('fork', 'diverged')
        # The branch rewrites one card: its view no longer equals the main head.
        linked.write_card('pond.md', title='North pond', sources=[linked.root / 'notes/heron.md'],
                          body=CARD_BODY.strip() + ' The branch copy.\n')
        self.install.settle()
        _answer, [entry] = edit()
        [row] = self.edit_events('diverged')
        self.assertEqual((row['editTarget'], row['pool']), ('linked', 2))
        state = self.tmp / 'diverged-state'
        state.mkdir(mode=0o700)
        self.assertEqual(self.store(entry, state), 'edit_view_diverged')
        self.assertEqual(list(state.rglob('learning.sqlite3')), [])
        statuses = [(event['outcome'], event.get('editTarget')) for event in self.install.events()
                    if event.get('event') == 'learning.capture' and event.get('session') == 'diverged']
        self.assertEqual(statuses, [('edit_view_diverged', 'linked')])
        # The detached worker searches the main view instead (test_main_view_capture_1120.py).


class EditRecallEntry(HostInstallCase):
    """The real dispatcher: ``hooks/run-hook posttool claude|codex`` in a child."""

    def setUp(self):
        super().setUp()
        self.fixture.write_note(NEW_FILE, EDIT_TEXT)

    def run_hook(self, payload, host='claude', env=None):
        child_env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', **(env or {})}
        for key in ('QMD_SANDBOX', 'CLAUDE_SANDBOX', 'CLAUDE_HEADLESS', 'CLAUDE_PLUGIN_ROOT',
                    'PLUGIN_ROOT'):
            child_env.pop(key, None)
        return subprocess.Popen(['bash', str(ROOT / 'hooks' / 'run-hook'), 'posttool', host],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=child_env, cwd=str(self.project))

    def finish(self, child, payload):
        out, err = child.communicate(json.dumps({'cwd': str(self.project), **payload}).encode(),
                                     timeout=120)
        return child.returncode, out.decode(), err.decode()

    def test_run_hook_posttool_injects_for_claude_and_codex(self):
        need_keys = ('needAtoms', 'needAtomsHit', 'needAtomsRare',
                     'needRareTopScore', 'needProbeMs', 'needProbeTruncated')
        for host in ('claude', 'codex'):
            with self.subTest(host=host):
                before = len(self.install.events())
                payload = edit_payload('entry-' + host, 'Write' if host == 'claude' else 'apply_patch')
                code, out, err = self.finish(self.run_hook(payload, host), payload)
                self.assertEqual(code, 0, err)
                answer = json.loads(out)
                self.assertEqual(answer['hookSpecificOutput']['hookEventName'], 'PostToolUse')
                self.assertIn('zqheronx', answer['hookSpecificOutput']['additionalContext'])
                emitted = self.install.events()[before:]
                edits = [row for row in emitted if row.get('event') == 'recall.edit']
                self.assertEqual(len(edits), 1, edits)
                for row in emitted:
                    for key in need_keys:
                        self.assertNotIn(key, row, (host, row.get('event'), key))

    def test_parallel_posttool_runs_one_recall(self):
        payload = edit_payload('parallel')
        children = [self.run_hook(payload) for _ in range(2)]
        results = [self.finish(child, payload) for child in children]
        self.assertEqual([code for code, _out, _err in results], [0, 0])
        rows = [row for row in self.install.events()
                if row.get('event') == 'recall.edit' and row.get('session') == 'parallel']
        self.assertEqual(len(rows), 1)
        injected = [out for _code, out, _err in results if 'zqheronx' in out]
        self.assertLessEqual(len(injected), 1)

    def test_a_tail_failure_is_exit_zero_with_an_empty_answer(self):
        from tests.support.install_builder import ROOT as root
        script = ('import runpy, sys\nfrom unittest import mock\n'
                  'from memvane.recall.types import HostResponseError\n'
                  "mock.patch('memvane.recall.api.serve_endpoint_recall', "
                  "side_effect=HostResponseError('selected_proof_changed')).start()\n"
                  'sys.argv = [%r, "hook-serve", "posttool", "codex", %r]\n'
                  'runpy.run_path(%r, run_name="__main__")\n'
                  % (str(root / 'entry' / 'run.py'), str(self.project), str(root / 'entry' / 'run.py')))
        payload = {'cwd': str(self.project), **edit_payload('tail-fail', 'apply_patch')}
        env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(root)}
        env.pop('QMD_SANDBOX', None)
        done = subprocess.run([__import__('sys').executable, '-B', '-c', script],
                              input=json.dumps(payload).encode(), capture_output=True,
                              timeout=120, env=env, cwd=str(self.project))
        self.assertEqual((done.returncode, done.stdout.decode()), (0, '{}\n'), done.stderr.decode())


if __name__ == '__main__':
    unittest.main()
