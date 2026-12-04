"""External edit routing through two selected synthetic 1.0 installations."""
import hashlib
from unittest.mock import patch

from memvane.registry import api as registry
from memvane.runtime import api as runtime
from memvane.wiki.intake import external_edits as external
from tests.support.case import FixtureCase
from tests.support.queue_files import pending_text
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.seed_case import SeedHome, fresh_home, uses_fresh_home


class ExternalInstallRouting(FixtureCase):
    @staticmethod
    def _build_seed(case):
        installs = []
        for index, ident in enumerate(('4' * 32, '5' * 32)):
            project = make_project(case.home, name='fixture%d' % index, dirname='project%d' % index)
            project.write_note('docs/note.md', 'initial %d\n' % index)
            project.git('add', '--', '.memvane/settings.json', 'docs/note.md')
            project.git('commit', '-qm', 'fixture')
            install = build_install(case, project, install_id=ident)
            installs.append((install, dict(install.decision) if install.decision is not None else None,
                             dict(install.plan_result) if install.plan_result is not None else None))
            registration = registry.after_setup('activate-index-origin', str(project.root),
                                                str(install.state), {'phase': 'selected', 'status': 'selected'})
            case.assertIsInstance(registration, dict)
            case.assertNotIn(registration.get('status'), ('unproved', 'skipped', 'unavailable'))
        for _ in range(8):
            if registry.reconcile(max_rows=64, seconds=60.0, backfill_page=64)['complete']:
                break
        else:
            case.fail('fixture registry did not complete')
        return {'installs': installs}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._seed = SeedHome.create(cls, cls._build_seed, allow_in_place_reset=True)

    def setUp(self):
        seed = self.__class__.__dict__.get('_seed')
        if seed is not None and not uses_fresh_home(self):
            seed.attach(self)
            from tests.support.fake_provider import FixtureProvider
            self.fixture_provider = FixtureProvider(2).install(self)
            self.installs = []
            for install, decision, plan_result in seed.state['installs']:
                install.case = self
                install.provider = self.fixture_provider
                install._recall_sessions = 0
                install.decision = dict(decision) if decision is not None else None
                install.plan_result = dict(plan_result) if plan_result is not None else None
                self.installs.append(install)
            self.a, self.b = self.installs
            return
        super().setUp()
        built = self._build_seed(self)['installs']
        self.installs = [install for install, _decision, _plan in built]
        self.a, self.b = self.installs

    def test_changed_owner_route_or_attestation_never_wakes_owner(self):
        import json
        from memvane.journal import api as journal
        from memvane.journal.types import JournalEvidenceError
        source = self.b.project.write_note('docs/note.md', 'edited outside owner\n')
        decision = self.b.select()
        route = self.b.project.root / '.memvane/route.json'
        attestation = self.b.state / 'provider-attestation.json'
        for target in (route, attestation):
            original = target.read_bytes()
            try:
                data = json.loads(original)
                data['syntheticChangedField'] = True
                target.write_text(json.dumps(data, sort_keys=True, separators=(',', ':')))
                with self.subTest(target=target.name), \
                     patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
                    with self.assertRaises(JournalEvidenceError):
                        journal.verify_notification_target(decision)
                    result = external.notify([source], cwd=self.a.project.root, host='codex',
                                             origin=str(self.a.project.root))
                    self.assertEqual(result['owners'], 0)
                    wake.assert_not_called()
                    self.assertFalse(external._inbox_path(decision).exists())
            finally:
                target.write_bytes(original)

    @fresh_home
    def test_owner_linked_worktree_edits_never_route_to_main(self):
        linked = self.b.project.linked_worktree('external-linked', 'external-linked-branch')
        source = linked.write_note('docs/note.md', 'worktree edit\n')
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            result = external.notify([source], cwd=self.a.project.root, host='codex',
                                     origin=str(self.a.project.root))
        self.assertEqual(result['owners'], 0)
        wake.assert_not_called()
        self.assertFalse(external._inbox_path(self.b.select()).exists())

    @fresh_home
    def test_nested_owner_worktree_never_routes_to_parent(self):
        linked = self.b.project.root / 'worktrees/nested'
        linked.parent.mkdir(parents=True)
        self.b.project.git('worktree', 'add', '-qb', 'nested-external-branch', str(linked))
        source = linked / 'docs/note.md'
        source.write_text('nested worktree edit\n')
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            result = external.notify([source], cwd=self.a.project.root, host='codex',
                                     origin=str(self.a.project.root))
        self.assertEqual(result['owners'], 0)
        wake.assert_not_called()
        self.assertFalse(external._inbox_path(self.b.select()).exists())

    def test_finalized_but_inactive_install_is_not_an_external_owner(self):
        project = make_project(self.home, name='preview', dirname='preview')
        source = project.write_note('docs/note.md', 'preview source\n')
        project.git('add', '--', '.memvane/settings.json', 'docs/note.md')
        project.git('commit', '-qm', 'fixture')
        install = build_install(self, project, install_id='6' * 32, upto='finalized')
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            result = external.notify([source], cwd=self.a.project.root, host='codex',
                                     origin=str(self.a.project.root))
        self.assertEqual(result['owners'], 0)
        wake.assert_not_called()
        self.assertEqual(list(install.state.glob('external-edits-*.json')), [])

    def test_owner_busy_sync_preserves_hint_until_a_completed_pass(self):
        import json
        from tests.support.settings_fake import expanded, use_config
        project = self.b.project
        use_config(self, project, expanded(project, compile={
            'mode': 'auto-wiki', 'triggers': ['post_tool_source'],
            'extractor': {'builtins': ['codex']}}))
        self.b.settle()
        source = project.write_note('docs/note.md', 'external revision\n')
        with patch.object(runtime, 'request', return_value={'status': 'queued'}):
            self.assertEqual(external.notify([source], cwd=self.a.project.root, host='codex',
                                             origin=str(self.a.project.root))['owners'], 1)
        decision = self.b.select()
        inbox = external._inbox_path(decision)
        before = external._read_box(inbox, decision)['edits']
        self.assertEqual(len(before), 1)
        with runtime.sync_owner(self.b.store_path) as owner:
            self.assertIsNotNone(owner)
            result = self.b.run_sync()
        self.assertEqual((result['state'], result['reason']), ('deferred', 'owner_busy'))
        self.assertEqual(external._read_box(inbox, decision)['edits'], before)
        queue = project.root / '.memvane/compile/source-queue.jsonl'
        self.assertFalse(pending_text(queue).strip())
        result = self.b.run_sync()
        self.assertIn(result['state'], ('indexed', 'unchanged'), result)
        self.assertEqual(external._read_box(inbox, self.b.select())['edits'], [])
        self.assertEqual([json.loads(line)['source']['path'] for line in pending_text(queue).splitlines()],
                         ['docs/note.md'])

    @fresh_home
    def test_unselected_disabled_or_corrupt_owner_does_not_route(self):
        import json
        import sqlite3
        project = self.b.project
        source = project.write_note('docs/note.md', 'external edit\n')
        route = project.root / '.memvane/route.json'
        settings = project.settings_path
        decision = self.b.select()
        for case in ('unonboarded', 'disabled', 'corrupt_route', 'inactive_journal'):
            original_route, original_settings = route.read_bytes(), settings.read_bytes()
            route_mode = route.stat().st_mode & 0o777
            try:
                if case == 'unonboarded':
                    route.unlink()
                elif case == 'disabled':
                    data = json.loads(original_settings)
                    data['indexing'] = False
                    settings.write_text(json.dumps(data))
                elif case == 'corrupt_route':
                    route.write_text('{"schema":')
                else:
                    with sqlite3.connect(self.b.journal) as db:
                        db.execute("UPDATE selection SET state='prepared' WHERE id=1")
                with self.subTest(case=case), \
                     patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
                    result = external.notify([source], cwd=self.a.project.root, host='codex',
                                             origin=str(self.a.project.root))
                    self.assertEqual(result['owners'], 0)
                    wake.assert_not_called()
                    self.assertFalse(external._inbox_path(decision).exists())
            finally:
                route.write_bytes(original_route)
                route.chmod(route_mode)
                settings.write_bytes(original_settings)
                if case == 'inactive_journal':
                    with sqlite3.connect(self.b.journal) as db:
                        db.execute("UPDATE selection SET state='selected' WHERE id=1")
            from memvane.journal import api as journal
            self.assertTrue(journal.verify_notification_target(decision)['notificationOnly'])

    def test_external_edit_hints_and_wakes_only_selected_owner(self):
        source = self.b.project.write_note('docs/note.md', 'owner revision\n')
        import time
        rows = registry.routing_rows()
        targets = external._targets(str(self.a.project.root), time.monotonic() + 60)
        self.assertTrue(targets, 'registry=%r b_route=%r' % (rows, self.b.select()))
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            result = external.notify([source], cwd=self.a.project.root, host='codex',
                                     origin=str(self.a.project.root))
        self.assertEqual(result, {'owners': 1, 'failed': 0, 'overflow': 0})
        wake.assert_called_once_with('laya-sync', str(self.b.project.root))
        decision = self.b.select()
        inbox = external._inbox_path(decision)
        row = external._read_box(inbox, decision)['edits'][0]
        body = source.read_bytes()
        blob = hashlib.sha1(b'blob ' + str(len(body)).encode() + b'\0' + body).hexdigest()
        self.assertEqual(row, {'path': 'docs/note.md', 'blob': blob, 'host': 'codex'})
        self.assertFalse(external._inbox_path(self.a.select()).exists())
        self.assertNotIn('owner revision', inbox.read_text())

    def test_notification_proof_reads_journal_without_opening_owner_store(self):
        import sqlite3
        from memvane.journal import api as journal
        from memvane.journal.types import JournalEvidenceError
        decision = self.b.select()
        original = sqlite3.connect
        opened = []
        def connect(target, *args, **kwargs):
            if str(self.b.store_path) in str(target):
                opened.append(str(target))
                raise AssertionError('notification opened owner store')
            return original(target, *args, **kwargs)
        with patch.object(sqlite3, 'connect', side_effect=connect):
            proof = journal.verify_notification_target(decision)
            self.assertTrue(proof['notificationOnly'])
            self.assertEqual(proof['projectRoot'], str(self.b.project.root))
            self.assertEqual(proof['installId'], self.b.install_id)
            self.assertEqual(opened, [])
            for state in ('legacy', 'blocked', 'preview', 'worktree', 'upgrading'):
                with self.subTest(state=state), self.assertRaises(JournalEvidenceError):
                    journal.verify_notification_target({**decision, 'state': state})
            changed = {**decision, 'recallSettings': {**decision['recallSettings'], 'skipPaths': ['other']}}
            with self.assertRaises(JournalEvidenceError):
                journal.verify_notification_target(changed)
        self.assertEqual(opened, [])

    def test_completed_owner_sync_drains_external_hint_without_discovery_grant(self):
        import json
        from tests.support.settings_fake import expanded, use_config
        project = self.b.project
        use_config(self, project, expanded(project, compile={
            'mode': 'auto-wiki', 'triggers': ['post_tool_source'],
            'extractor': {'builtins': ['codex']}}))
        self.b.settle()
        source = project.write_note('docs/note.md', 'new external revision\n')
        with patch.object(runtime, 'request', return_value={'status': 'queued'}):
            self.assertEqual(external.notify([source], cwd=self.a.project.root, host='codex',
                                             origin=str(self.a.project.root))['owners'], 1)
        result = self.b.run_sync()
        self.assertIn(result['state'], ('indexed', 'unchanged'), result)
        queue = project.root / '.memvane/compile/source-queue.jsonl'
        jobs = [json.loads(line) for line in pending_text(queue).splitlines()]
        self.assertEqual([(job['source']['path'], job['engine']) for job in jobs],
                         [('docs/note.md', 'codex')])
        inbox = external._inbox_path(self.b.select())
        self.assertEqual(external._read_box(inbox, self.b.select())['edits'], [])

    def test_hook_rejects_failed_edits_then_routes_mixed_and_multiedit_paths(self):
        from memvane.host import api as host
        import json
        source = self.b.project.write_note('docs/note.md', 'external edit\n')
        local = self.a.project.write_note('docs/local.md', 'local edit\n')
        hidden = self.b.project.write_note('.hidden.md', 'hidden\n')
        loose = self.home / 'outside.md'
        loose.write_text('outside\n')
        decision = self.a.select()
        inbox = external._inbox_path(self.b.select())
        base = {'hook_event_name': 'PostToolUse', 'cwd': str(self.a.project.root),
                'tool_name': 'Write', 'tool_input': {'file_path': str(source)}}
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            for failure in ({'is_error': True}, {'success': False}, {'interrupted': True}):
                self.assertEqual(host.serve_selected('index', 'codex', decision,
                                                    {**base, 'tool_response': failure}), {})
            self.assertFalse(inbox.exists())
            wake.assert_not_called()
            mixed = {**base, 'tool_name': 'apply_patch', 'tool_input': {'patch': (
                '*** Update File: %s\n*** Update File: %s\n*** Update File: %s\n*** Update File: %s\n'
                % (local, source, hidden, loose))}}
            self.assertEqual(host.serve_selected('index', 'codex', decision, mixed), {})
            self.assertEqual({call.args for call in wake.call_args_list},
                             {('laya-sync', str(self.a.project.root)),
                              ('laya-sync', str(self.b.project.root)),
                              ('laya-compile', str(self.a.project.root))})
            self.assertEqual([row['path'] for row in external._read_box(inbox, self.b.select())['edits']],
                             ['docs/note.md'])
            self.assertEqual(host.serve_selected('compile', 'codex', decision, mixed), {})
            from memvane.wiki.card import api as card
            local_queue = self.a.project.root / '.memvane/compile/source-queue.jsonl'
            self.assertFalse(pending_text(local_queue).strip())
            self.assertEqual([(row['sourcePath'], row['engine']) for row in card.unresolved_pending_refreshes(self.a.project.root)],
                             [('docs/local.md', 'codex')])
            self.assertEqual(card.unresolved_pending_refreshes(self.b.project.root), [])
            self.assertIn(('laya-compile', str(self.a.project.root)), [call.args for call in wake.call_args_list])
            owner_queue = self.b.project.root / '.memvane/compile/source-queue.jsonl'
            self.assertFalse(pending_text(owner_queue).strip())
            for tool_input in ({'file_path': str(source), 'edits': [{'old_string': 'a', 'new_string': 'b'}]},
                               {'edits': [{'file_path': str(source), 'old_string': 'a', 'new_string': 'b'}]}):
                wake.reset_mock()
                event = {**base, 'tool_name': 'MultiEdit', 'tool_input': tool_input}
                self.assertEqual(host.serve_selected('index', 'codex', decision, event), {})
                wake.assert_called_once_with('laya-sync', str(self.b.project.root))
            notebook = self.b.project.write_note('book.ipynb', '{}')
            wake.reset_mock()
            self.assertEqual(host.serve_selected('index', 'codex', decision,
                {**base, 'tool_name': 'NotebookEdit', 'tool_input': {'notebook_path': str(notebook)}}), {})
            wake.assert_not_called()

    def test_unsafe_owner_inbox_cannot_break_local_edit_or_write_through_symlink(self):
        from memvane.host import api as host
        source = self.b.project.write_note('docs/note.md', 'external edit\n')
        local = self.a.project.write_note('docs/local.md', 'local edit\n')
        inbox = external._inbox_path(self.b.select())
        inbox.parent.mkdir(parents=True, exist_ok=True)
        target = self.home / 'untouched.json'
        target.write_text('{}')
        inbox.symlink_to(target)
        event = {'hook_event_name': 'PostToolUse', 'cwd': str(self.a.project.root),
                 'tool_name': 'apply_patch', 'tool_input': {'patch': (
                     '*** Update File: %s\n*** Update File: %s\n' % (local, source))}}
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            self.assertEqual(host.serve_selected('index', 'codex', self.a.select(), event), {})
        self.assertEqual(target.read_text(), '{}')
        self.assertIn(('laya-sync', str(self.a.project.root)), [call.args for call in wake.call_args_list])

    def test_gate_and_observer_allow_external_paths_without_routing(self):
        from memvane.host import api as host
        path = self.b.project.root / 'docs/note.md'
        decision = self.a.select()
        with patch.object(runtime, 'request') as wake:
            for engine in ('claude', 'codex', 'hermes'):
                for action in ('gate', 'posttool'):
                    with self.subTest(engine=engine, action=action):
                        event = {'hook_event_name': 'PreToolUse' if action == 'gate' else 'PostToolUse',
                                 'tool_name': 'Write', 'tool_input': {'file_path': str(path)},
                                 'cwd': str(self.a.project.root)}
                        result = host.serve_selected(action, engine, decision, event)
                        self.assertIsInstance(result, dict)
        wake.assert_not_called()
        self.assertFalse(external._inbox_path(self.b.select()).exists())

    def test_ineligible_external_paths_cannot_consume_owner_inbox(self):
        from memvane.host import api as host
        b = self.b.project
        hidden = b.write_note('.hidden.md', 'hidden\n')
        denied = b.write_note('node_modules/pkg/note.md', 'dependency\n')
        code = b.write_note('docs/tool.py', 'source code\n')
        wiki = b.write_note('.memvane/wiki/concepts/card.md', 'wiki\n')
        outside = self.home / 'loose.md'
        outside.write_text('outside\n')
        link = b.root / 'docs/escape.md'
        link.symlink_to(outside)
        decision = self.a.select()
        inbox = external._inbox_path(self.b.select())
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            for path in (hidden, denied, code, wiki, link):
                with self.subTest(path=str(path)):
                    event = {'hook_event_name': 'PostToolUse', 'tool_name': 'Write',
                             'tool_input': {'file_path': str(path)}, 'cwd': str(self.a.project.root)}
                    self.assertEqual(host.serve_selected('index', 'codex', decision, event), {})
                    self.assertFalse(inbox.exists())
            wake.assert_not_called()
            valid = b.write_note('docs/note.md', 'eligible revision\n')
            event['tool_input'] = {'file_path': str(valid)}
            self.assertEqual(host.serve_selected('index', 'codex', decision, event), {})
            wake.assert_called_once_with('laya-sync', str(b.root))
        self.assertEqual([row['path'] for row in external._read_box(inbox, self.b.select())['edits']],
                         ['docs/note.md'])

    def test_onboarding_notice_choices_do_not_disable_selected_owner(self):
        from memvane.host import api as host
        project = self.b.project
        source = project.write_note('docs/note.md', 'external edit\n')
        host.never(str(project.root))
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            self.assertEqual(external.notify([source], cwd=self.a.project.root, host='codex',
                                             origin=str(self.a.project.root))['owners'], 1)
            wake.assert_called_once_with('laya-sync', str(project.root))
            host.resume(str(project.root))
            host.skip(str(project.root), 'fixture-session')
            wake.reset_mock()
            self.assertEqual(external.notify([source], cwd=self.a.project.root, host='codex',
                                             origin=str(self.a.project.root))['owners'], 1)
            wake.assert_called_once_with('laya-sync', str(project.root))

    def test_deleted_external_source_notifies_its_owner(self):
        project = self.b.project
        source = project.root / 'docs/note.md'
        source.unlink()
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            self.assertEqual(external.notify([source], cwd=self.a.project.root, host='codex',
                                             origin=str(self.a.project.root))['owners'], 1)
            wake.assert_called_once_with('laya-sync', str(project.root))
        inbox = external._inbox_path(self.b.select())
        self.assertEqual(external._read_box(inbox, self.b.select())['edits'],
                         [{'path': 'docs/note.md', 'blob': 'deleted', 'host': 'codex'}])

    def test_unregistered_nested_project_never_falls_back_to_parent(self):
        b = self.b.project
        nested = b.root / 'nested'
        (nested / '.memvane').mkdir(parents=True)
        (nested / '.memvane/settings.json').write_text('{"name":"nested","skipPaths":[]}')
        source = nested / 'note.md'
        source.write_text('nested project source\n')
        with patch.object(runtime, 'request') as wake:
            result = external.notify([source], cwd=self.a.project.root, host='codex',
                                     origin=str(self.a.project.root))
        self.assertEqual(result, {'owners': 0, 'failed': 0, 'overflow': 0})
        wake.assert_not_called()
        self.assertFalse(external._inbox_path(self.b.select()).exists())

    def test_unregistered_nested_install_never_falls_back_to_parent(self):
        from memvane.journal import api as journal
        parent = make_project(self.home, name='new-parent', dirname='new-parent')
        parent.git('add', '--', '.memvane/settings.json')
        parent.git('commit', '-qm', 'fixture')
        project = make_project(self.home, name='nested', dirname='new-parent/nested')
        source = project.write_note('docs/note.md', 'nested source\n')
        project.git('add', '--', '.memvane/settings.json', 'docs/note.md')
        project.git('commit', '-qm', 'fixture')
        install = build_install(self, project, install_id='7' * 32)
        self.assertEqual(install.select()['state'], 'candidate')
        parent_install = build_install(self, parent, install_id='8' * 32)
        registry.after_setup('activate-index-origin', str(parent.root), str(parent_install.state),
                             {'phase': 'selected', 'status': 'selected'})
        self.assertEqual(journal.inspect_journal(install.journal)['state'], 'selected')
        self.assertEqual(install.select()['state'], 'blocked')
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            result = external.notify([source], cwd=self.a.project.root, host='codex',
                                     origin=str(self.a.project.root))
        self.assertEqual(result['owners'], 0)
        wake.assert_not_called()
        self.assertFalse(external._inbox_path(parent_install.select()).exists())
        self.assertEqual(list(install.state.glob('external-edits-*.json')), [])

    def test_external_symlink_resolving_inside_origin_never_routes_to_owner(self):
        from memvane.host import api as host
        private = self.a.project.write_note('docs/private.md', 'origin source\n')
        link = self.b.project.root / 'docs/link.md'
        link.symlink_to(private)
        event = {'hook_event_name': 'PostToolUse', 'tool_name': 'Write',
                 'tool_input': {'file_path': str(link)}, 'cwd': str(self.a.project.root)}
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            self.assertEqual(host.serve_selected('index', 'codex', self.a.select(), event), {})
        self.assertIn(('laya-sync', str(self.a.project.root)), [call.args for call in wake.call_args_list])
        self.assertNotIn(('laya-sync', str(self.b.project.root)), [call.args for call in wake.call_args_list])
        self.assertFalse(external._inbox_path(self.b.select()).exists())

    def test_current_owner_skip_paths_reject_excluded_source(self):
        import json
        project = self.b.project
        settings = json.loads(project.settings_path.read_text())
        settings['skipPaths'] = ['excluded']
        project.settings_path.write_text(json.dumps(settings))
        excluded = project.write_note('excluded/skip.md', 'excluded source\n')
        valid = project.write_note('docs/note.md', 'allowed source\n')
        with patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            result = external.notify([excluded], cwd=self.a.project.root, host='codex',
                                     origin=str(self.a.project.root))
            self.assertEqual(result['owners'], 0)
            wake.assert_not_called()
            result = external.notify([valid], cwd=self.a.project.root, host='codex',
                                     origin=str(self.a.project.root))
            self.assertEqual(result['owners'], 1)
            wake.assert_called_once_with('laya-sync', str(project.root))
        inbox = external._inbox_path(self.b.select())
        self.assertEqual([row['path'] for row in external._read_box(inbox, self.b.select())['edits']],
                         ['docs/note.md'])

    def test_notification_proof_rejects_unsafe_journal_parent(self):
        from memvane.journal import api as journal
        from memvane.journal.types import JournalEvidenceError
        decision = self.b.select()
        self.b.state.chmod(0o755)
        try:
            with self.assertRaises(JournalEvidenceError):
                journal.verify_notification_target(decision)
        finally:
            self.b.state.chmod(0o700)
