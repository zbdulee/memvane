"""1.1.20: the SessionStart line that asks for the host's edit tools.

It follows the settings edit capture reads: the main project's effective
learning settings and, in a linked worktree, that worktree's own switch. A
session without capture, a resumed context and a refused route get nothing.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import unittest
from unittest import mock

from memvane.host import host_response, session_notice
from memvane.host.tests.support import HostInstallCase, Wakes, context
from tests.support.install_builder import ROOT
from tests.support.project import make_project

QUEUED = '[memvane] selected source update queued; recall requires a fresh published view.'
START = {'hook_event_name': 'SessionStart', 'source': 'startup', 'session_id': 'hint'}


def hints(text):
    return [line for line in text.splitlines() if 'shell commands' in line]


class EditHint(HostInstallCase):
    def setUp(self):
        super().setUp()
        self.wakes = Wakes().install(self)
        self.learning()

    def learning(self, *, capture=True, enabled=True, settings_path=None):
        """Write explicit learning switches into a checkout's settings file."""
        path = settings_path or self.fixture.settings_path
        value = json.loads(self.fixture.settings_path.read_text(encoding='utf-8'))
        value['contextLearning'] = {'capture': capture, 'autoCycle': True}
        value['sharedLearning'] = {'enabled': enabled, 'root': str(self.tmp / 'learning')}
        path.write_text(json.dumps(value), encoding='utf-8')

    def start(self, host='claude', cwd=None, **changes):
        return context(self.serve('update-queued', {**START, **changes}, host, cwd), host)

    def test_each_host_is_told_its_own_captured_tool_once_after_the_other_lines(self):
        for host, tool in (('claude', 'Edit or Write'), ('codex', 'apply_patch')):
            with self.subTest(host=host):
                text = self.start(host)
                [line] = hints(text)
                self.assertIn(tool, line)
                self.assertLess(len(line), 250)
                self.assertEqual(text.splitlines()[0], QUEUED)
                self.assertIn('학습 런타임', text)
                self.assertEqual(text.splitlines()[-1], line)

    def test_hermes_edits_are_not_captured_so_it_gets_no_line(self):
        answer = self.serve('update-queued', START, 'hermes')
        self.assertEqual(hints(answer.get('notice') or ''), [])

    def test_a_resumed_context_already_holds_the_line(self):
        for source, count in (('startup', 1), ('clear', 1), ('compact', 1), ('resume', 0)):
            for host in ('claude', 'codex'):
                with self.subTest(source=source, host=host):
                    self.assertEqual(len(hints(self.start(host, source=source))), count)

    def test_any_switch_that_stops_edit_capture_removes_the_line(self):
        for switches in ({'capture': False}, {'enabled': False}):
            with self.subTest(**switches):
                self.learning(**switches)
                self.assertEqual(hints(self.start()), [])
        self.learning()
        with mock.patch.dict(os.environ, {'MEMVANE_EDIT_RECALL': 'off'}):
            self.assertEqual(hints(self.start()), [])
        self.assertEqual(len(hints(self.start())), 1)
        self.fixture.settings_path.write_text('{"name": "fixture"}', encoding='utf-8')
        self.assertEqual(hints(self.start()), [], 'a project that is not enrolled stores no case')

    def test_a_linked_worktree_needs_its_own_switch_and_the_main_one(self):
        linked = self.fixture.linked_worktree('wt', 'wt-branch')
        for own, main, count in ((True, True, 1), (False, True, 0), (True, False, 0)):
            with self.subTest(own=own, main=main):
                self.learning(capture=main)
                self.learning(capture=own, settings_path=linked.settings_path)
                text = self.start(cwd=linked.root)
                self.assertTrue(text.startswith(host_response.WORKTREE_VIEW_NOTICE), text)
                self.assertEqual(len(hints(text)), count)

    def test_the_line_opens_no_database_and_starts_no_process(self):
        linked = self.fixture.linked_worktree('wt', 'wt-branch')
        self.learning(settings_path=linked.settings_path)
        for cwd in (self.project, linked.root):
            decision = self.select('update-queued', cwd)
            with self.subTest(state=decision['state']), \
                    mock.patch.object(sqlite3, 'connect') as connect, \
                    mock.patch.object(subprocess, 'Popen') as popen:
                text = session_notice.append_edit_hint(decision, 'before', 'claude', START)
                self.assertEqual(len(hints(text)), 1)
                # Counted, not raised: the settings reader answers its own errors quietly.
                self.assertEqual((connect.call_count, popen.call_count), (0, 0))

    def test_an_unreadable_setting_leaves_the_answer_as_it_is(self):
        with mock.patch('memvane.settings.api.find_project_config', side_effect=OSError('synthetic')):
            self.assertEqual(session_notice.append_edit_hint(self.select(), 'before', 'claude', START),
                             'before')

    def test_a_session_start_the_hook_does_not_accept_gets_no_line(self):
        for name, allowed in (('_writer_floor_allowed', False), ('_major_allowed', False)):
            with self.subTest(name), mock.patch.object(host_response, name, return_value=allowed):
                self.assertEqual(hints(self.start()), [])

    def dispatch(self, cwd, **env):
        base = {key: value for key, value in os.environ.items()
                if key not in ('QMD_SANDBOX', 'CLAUDE_SANDBOX', 'CLAUDE_HEADLESS', 'CLAUDE_PLUGIN_ROOT')}
        return subprocess.run(['bash', str(ROOT / 'hooks' / 'run-hook'), 'update-queued', 'claude'],
                              input=json.dumps({**START, 'cwd': str(cwd)}), capture_output=True, text=True,
                              timeout=60, cwd=str(cwd), env={**base, 'PYTHONDONTWRITEBYTECODE': '1', **env})

    def test_the_dispatcher_gives_no_line_without_an_accepted_route(self):
        plain = make_project(self.home, name='plain', dirname='plain')
        plain.commit('plain')
        self.learning(settings_path=plain.settings_path)
        self.assertEqual(hints(self.dispatch(plain.root).stdout), [])
        self.assertEqual(self.dispatch(self.project, QMD_SANDBOX='1').stdout, '')
        (self.project / '.memvane/selection.json').write_text('{}', encoding='utf-8')
        blocked = self.dispatch(self.project)
        self.assertEqual((blocked.returncode, blocked.stdout), (3, ''))


if __name__ == '__main__':
    unittest.main()
