"""One UID-shared Laya wake handed to the executing plugin's ``entry/run.py wake`` child.

The dispatcher accepts only the ``laya-sync`` and ``laya-compile`` kinds,
proves the target through ``journal.api.dispatch_target`` and runs the fixed
wake command for that project with a sanitized environment that keeps the test
runtime root. Only ``indexed``/``unchanged`` (sync) or ``drained`` (compile)
ACK; any other result, a failed child or a target whose install, scope or
store changed meanwhile keeps the wake. Failures carry fixed codes; a failed
child's stderr survives only as a bounded tail.
"""
import datetime
import itertools
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import types
import unittest
from unittest import mock

from memvane.app import runtime_dispatch as dispatch
from memvane.journal.types import DispatchTargetError
from memvane.kernel.bundle_paths import entry_argv
from memvane.runtime import api as runtime
from memvane.runtime.types import DispatchFailure
from tests.support.case import FixtureCase

ROOT = Path(__file__).resolve().parents[4]


def completed(stdout=b'{"state":"indexed"}', returncode=0, stderr=b''):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class DispatchCase(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = self.home / 'project'
        self.project.mkdir()
        self.target = {'terminal': False, 'installId': '1' * 32, 'scopeId': '2' * 32,
                       'storeIncarnation': '3' * 32, 'storePath': str(self.home / 'store.sqlite'),
                       'journalPath': str(self.home / 'journal.sqlite'), 'selectionEpoch': 1,
                       'generation': 'g-' + '4' * 32}
        self.lookups = []

    def dispatch_target(self, *targets):
        """``journal.api.dispatch_target`` answering ``targets`` in turn (the last repeats)."""
        answers = list(targets) or [self.target]

        def lookup(project, *, build):
            self.lookups.append((str(project), build))
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(answer, BaseException):
                raise answer
            return dict(answer)
        return mock.patch('memvane.journal.api.dispatch_target', side_effect=lookup)

    def child(self, *results):
        """``_run_child`` answering ``results`` in turn; calls land in ``self.children``."""
        self.children = []
        answers = list(results) or [completed()]

        def run(argv, project, seconds, **options):
            self.children.append((argv, project, seconds, options))
            return answers.pop(0) if len(answers) > 1 else answers[0]
        return mock.patch.object(dispatch, '_run_child', side_effect=run)

    def exited_with_a_refused_group(self):
        """A real failed child whose group signals are all refused: (result, signals)."""
        signals = []

        def refused(pgid, sig):
            signals.append(sig)
            raise PermissionError(1, 'refused')
        with mock.patch.object(dispatch, 'STOP_GRACE_SECONDS', .2), \
                mock.patch.object(dispatch, 'STOP_CONFIRM_SECONDS', .2), \
                mock.patch.object(dispatch.os, 'killpg', side_effect=refused):
            result = dispatch._run_child([sys.executable, '-c', 'import sys;sys.stderr.write("boom");sys.exit(3)'],
                                         str(self.project), 30)
        return result, signals

    def failure(self, kind='laya-sync'):
        with self.assertRaises(DispatchFailure) as caught:
            dispatch.run(kind, self.project)
        return caught.exception


class Kinds(DispatchCase):
    def test_unknown_wake_kinds_are_refused_before_any_lookup_or_child(self):
        for kind in ('arbitrary-command', 'learning', 'auto', 'index', '', 'laya-sync ', None):
            with self.subTest(kind=kind), self.dispatch_target(), self.child():
                with self.assertRaises(DispatchFailure) as caught:
                    dispatch.resolve(kind, self.project)
                self.assertEqual(caught.exception.code, 'kind_invalid')
                self.assertEqual(self.failure(kind).code, 'kind_invalid')
                self.assertEqual((self.lookups, self.children), ([], []))

    def test_resolve_proves_the_target_through_the_journal(self):
        with self.dispatch_target({'terminal': True}):
            self.assertEqual(dispatch.resolve('laya-sync', self.project),
                             {'terminal': True, 'project': str(self.project)})
        with self.dispatch_target():
            self.assertEqual(dispatch.resolve('laya-compile', self.project),
                             {**self.target, 'project': str(self.project)})
        # Only the sync kind admits a registered, not yet selected build.
        self.assertEqual(self.lookups, [(str(self.project), True), (str(self.project), False)])
        for code in ('target_unavailable', 'state_format_mismatch', 'writer_floor', 'target_entry_invalid'):
            with self.subTest(code=code), self.dispatch_target(DispatchTargetError(code)):
                with self.assertRaises(DispatchFailure) as caught:
                    dispatch.resolve('laya-sync', self.project)
                self.assertEqual(caught.exception.code, code)


class Child(DispatchCase):
    def test_the_child_is_the_fixed_wake_command_of_the_project(self):
        for kind, state, seconds in (('laya-sync', 'indexed', dispatch.SYNC_SECONDS),
                                     ('laya-sync', 'unchanged', dispatch.SYNC_SECONDS),
                                     ('laya-compile', 'drained', dispatch.COMPILE_SECONDS)):
            with self.subTest(kind=kind, state=state), self.dispatch_target(), \
                    self.child(completed(json.dumps({'state': state}).encode())):
                self.assertEqual(dispatch.run(kind, self.project), {'state': state})
                (argv, cwd, budget, options), = self.children
                self.assertEqual(argv, entry_argv('wake', kind, str(self.project)))
                self.assertEqual((cwd, budget, options), (str(self.project), seconds, {}))
        with self.dispatch_target(), self.child():
            dispatch.run('laya-sync', self.project, owner_fd=7)
        self.assertEqual(self.children[0][3], {'owner_fd': 7})

    def test_the_child_environment_keeps_only_the_runtime_and_guard_envelope(self):
        extra = {'MEMVANE_PRIVATE_SECRET': 'x', 'PYTHONPATH': '/elsewhere', 'QMD_SANDBOX': '1'}
        with mock.patch.dict(os.environ, extra):
            env = dispatch._child_env()
        self.assertEqual((env['QMD_RUNTIME_DISPATCH'], env['PYTHONDONTWRITEBYTECODE']), ('1', '1'))
        self.assertEqual(env['MEMVANE_TEST_RUNTIME_ROOT'], str(self.runtime))
        self.assertEqual([key for key in extra if key in env], [])

    def test_a_terminal_target_is_unchanged_without_a_child(self):
        with self.dispatch_target({'terminal': True}), self.child():
            self.assertEqual(dispatch.run('laya-sync', self.project), {'state': 'unchanged'})
        self.assertEqual(self.children, [])

    def test_a_real_dispatch_child_resolves_the_same_test_runtime_root(self):
        # The child's environment is sanitized; it must keep the test runtime
        # root, or its coordinator and wake queue would resolve the user's.
        code = ('import json;from memvane.runtime import api;'
                'print(json.dumps([str(api.service_root()), str(api.service_root())]))')
        parent = runtime.service_root(create=True)
        child = dispatch._run_child([sys.executable, '-B', '-c', code], str(ROOT), 60)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(json.loads(child.stdout.decode()), [str(parent), str(parent)])
        self.assertEqual(parent, self.runtime / 'laya-inference')


class Results(DispatchCase):
    def test_h12_f16_a_timed_drain_reserves_a_new_wake_revision_before_ack(self):
        for reason in ('provider_limit', 'verify_settlement_wait'):
            with self.subTest(reason=reason):
                self.assert_scheduled_compile_drain(reason)

    def assert_scheduled_compile_drain(self, reason):
        queue = runtime.wake_queue()
        kind, target = 'laya-compile', str(self.project)
        now = time.time()
        result = {'state': 'drained', 'reason': reason, 'nextDue': now + 600}

        queue.offer(kind, target, now=now)
        initial, = queue.pending()

        def execute(row):
            self.assertEqual((row['revision'], queue.pending()[0]['status']), (initial['revision'], 'running'))
            return runtime.handler_done(dispatch.run(kind, target)['state'])

        fd = os.open(queue.root / 'runtime-worker.lock', os.O_CREAT | os.O_RDWR, 0o600)
        with self.dispatch_target(), self.child(completed(json.dumps(result).encode())), \
                mock.patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': '0', 'QMD_SANDBOX': ''}), \
                mock.patch.object(time, 'time', return_value=now), \
                mock.patch.object(subprocess, 'Popen'):
            self.assertEqual(runtime.runtime_main(['worker', str(fd)], execute=execute), 0)
        reserved, = queue.pending()
        self.assertGreater(reserved['revision'], initial['revision'])
        self.assertEqual(reserved['status'], 'pending')
        self.assertEqual(reserved['due'], now + 600)
        self.assertEqual(reserved['attempts'], 0)

        with self.dispatch_target(), self.child(completed(json.dumps(result).encode())), \
                mock.patch.object(runtime, 'request', return_value={'status': 'deferred_queue_capacity'}):
            self.assertEqual(self.failure(kind).detail, 'provider_wake_reservation_failed')

    def test_normal_sync_progress_is_logged_without_a_failure(self):
        cases = (
            ({'state': 'pending', 'reason': 'schema3_view_preparing', 'progressKind': 'ingest'}, 'progress'),
            ({'state': 'pending', 'reason': 'schema3_vector_deadline'}, 'failed'),
            ({'state': 'pending', 'reason': 'schema3_vector_deadline', 'progressKind': 'vector'}, 'progress'),
            ({'state': 'pending', 'reason': 'schema3_vector_budget'}, 'progress'),
            ({'state': 'pending', 'reason': 'schema3_vector_content_busy'}, 'progress'),
            ({'state': 'deferred', 'reason': 'provider_result_invalid'}, 'failed'),
            ({'state': 'blocked', 'reason': 'schema3_vector_budget'}, 'failed'),
        )
        for result, expected in cases:
            events = []
            with self.subTest(result=result), self.dispatch_target(), \
                    self.child(completed(json.dumps(result).encode())), \
                    mock.patch('memvane.diagnostics.api.state_root_of', return_value=self.home), \
                    mock.patch('memvane.diagnostics.api.emit',
                               side_effect=lambda name, **fields: events.append((name, fields))):
                self.assertEqual(self.failure().code, 'target_deferred')
                (name, fields), = [event for event in events if event[0] == 'wake.sync']
                self.assertEqual((name, fields['outcome']), ('wake.sync', expected))

    def test_every_sync_outcome_carries_how_long_it_waited_and_why(self):
        wait = {'waitMs': 342000, 'waitReason': 'retry_backoff'}
        for child, outcome in ((completed(), 'indexed'),
                               (completed(b'{"state":"pending","reason":"schema3_vector_budget"}'), 'progress'),
                               (completed(returncode=3), 'failed')):
            events = []
            with self.subTest(outcome=outcome), self.dispatch_target(), self.child(child), \
                    mock.patch('memvane.diagnostics.api.state_root_of', return_value=self.home), \
                    mock.patch('memvane.diagnostics.api.emit',
                               side_effect=lambda name, **fields: events.append((name, fields))):
                try:
                    dispatch.run('laya-sync', self.project, wait=wait)
                except DispatchFailure:
                    self.assertNotEqual(outcome, 'indexed')
                rows = dict(events)
                self.assertEqual(rows['wake.sync']['outcome'], outcome)
                self.assertEqual({key: rows['wake.sync'].get(key) for key in wait}, wait)
                self.assertNotIn('waitMs', rows.get('index.publish', {}))

    def test_results_other_than_done_cannot_ack(self):
        cases = ((b'{"state":"deferred"}', 'laya-sync', 'deferred:deferred:unlabeled'),
                 (b'{"state":"pending"}', 'laya-sync', 'deferred:pending:unlabeled'),
                 (b'{"state":"pending","progressKind":"vector"}', 'laya-sync',
                  'deferred:pending:schema3_progress_vector'),
                 (b'{"state":"blocked","reason":"owner_busy"}', 'laya-sync', 'deferred:blocked:owner_busy'),
                 (b'{"state":"indexed"}', 'laya-compile', 'deferred:indexed:unlabeled'),
                 (b'{"state":"drained"}', 'laya-sync', 'deferred:drained:unlabeled'),
                 (b'{"state":"done"}', 'laya-sync', None))
        for stdout, kind, detail in cases:
            with self.subTest(stdout=stdout, kind=kind), self.dispatch_target(), self.child(completed(stdout)):
                failure = self.failure(kind)
                if detail is None:
                    self.assertEqual(failure.code, 'target_result_invalid')
                else:
                    self.assertEqual((failure.code, failure.detail), ('target_deferred', detail))
        for stdout in (b'not json', b'[]', b'{"state":7}'):
            with self.subTest(stdout=stdout), self.dispatch_target(), self.child(completed(stdout)):
                self.assertEqual(self.failure().code, 'target_result_invalid')

    def test_a_deferral_detail_is_fixed_codes_only(self):
        stdout = json.dumps({'state': 'deferred', 'reason': 'wiki_binding_changed',
                             'detail': 'Private Path/x.md'}).encode()
        with self.dispatch_target(), self.child(completed(stdout)):
            self.assertEqual(self.failure().detail, 'deferred:deferred:wiki_binding_changed:_rivate__ath_x.md')

    def test_a_preparing_owner_is_an_uncounted_wait(self):
        for reason, code in (('laya_service_preparing', 'target_preparing'),
                             ('laya_service_backoff', 'target_deferred')):
            stdout = json.dumps({'state': 'deferred', 'reason': reason}).encode()
            with self.subTest(reason=reason), self.dispatch_target(), self.child(completed(stdout)):
                self.assertEqual(self.failure().code, code)
        # Only the sync kind waits on its embedding owner.
        stdout = b'{"state":"deferred","reason":"laya_service_preparing"}'
        with self.dispatch_target(), self.child(completed(stdout)):
            self.assertEqual(self.failure('laya-compile').code, 'target_deferred')

    def test_a_deferred_fill_names_its_member_in_the_install_log(self):
        card = 'service-engineering-wiki/entities/리드라우팅-카드.md'
        for path, expected in ((card, card), ('/abs/x.md', None), ('../x.md', None), ('notes.txt', None)):
            events = []
            stdout = json.dumps({'state': 'deferred', 'reason': 'provider_result_invalid', 'path': path,
                                 'cause': 'chunk_pos_not_increasing'}, ensure_ascii=False).encode()
            with self.subTest(path=path), self.dispatch_target(), self.child(completed(stdout)), \
                    mock.patch('memvane.diagnostics.api.state_root_of', return_value=self.home), \
                    mock.patch('memvane.diagnostics.api.emit',
                               side_effect=lambda name, **fields: events.append((name, fields))):
                self.assertEqual(self.failure().detail, 'deferred:deferred:provider_result_invalid')
                (name, fields), = [event for event in events if event[0] == 'wake.sync']
                self.assertEqual((name, fields['outcome'], fields['reason'], fields.get('path')),
                                 ('wake.sync', 'failed', 'target_deferred', expected))
                self.assertEqual(fields.get('cause'), 'chunk_pos_not_increasing' if expected else None)

    def test_a_published_sync_logs_the_wake_and_the_publish(self):
        events = []
        stdout = b'{"state":"indexed","generation":"g-' + b'5' * 32 + b'"}'
        with self.dispatch_target(), self.child(completed(stdout)), \
                mock.patch('memvane.diagnostics.api.state_root_of', return_value=self.home), \
                mock.patch('memvane.diagnostics.api.emit',
                           side_effect=lambda name, **fields: events.append((name, fields))):
            dispatch.run('laya-sync', self.project)
        events = [event for event in events if event[0] in ('wake.sync', 'index.publish')]
        self.assertEqual([(name, fields['outcome']) for name, fields in events],
                         [('wake.sync', 'indexed'), ('index.publish', 'published')])
        self.assertEqual((events[1][1]['generation'], events[1][1]['previousGeneration']),
                         ('g-' + '5' * 32, self.target['generation']))

    def wake_events(self, kind, result):
        """The ``wake.*`` events of one dispatch of ``result`` and whether it ACKed."""
        events = []
        with self.dispatch_target(), self.child(completed(json.dumps(result).encode())), \
                mock.patch('memvane.diagnostics.api.state_root_of', return_value=self.home), \
                mock.patch('memvane.diagnostics.api.emit',
                           side_effect=lambda name, **fields: events.append((name, fields))):
            try:
                dispatch.run(kind, self.project)
                acked = True
            except DispatchFailure:
                acked = False
        return [fields for name, fields in events if name == 'wake.' + kind[5:]], acked

    def test_a_published_main_view_acks_while_linked_views_wait(self):
        waiting = {'waiting': 2, 'held': 1, 'reasons': {'schema3_pass_budget': 2, 'worktree_missing': 1}}
        (event,), acked = self.wake_events('laya-sync', {'state': 'unchanged', 'linkedWaiting': waiting})
        self.assertTrue(acked)
        self.assertEqual((event['outcome'], event['reason'], event['linked']), ('unchanged', None, waiting))
        (event,), acked = self.wake_events('laya-sync', {'state': 'unchanged'})
        self.assertEqual((acked, event['linked']), (True, None))
        self.assertIsNone(event.get('reoffer'))
        # A pass that asked for the same wake again says so on its row.
        (event,), _acked = self.wake_events('laya-sync', {'state': 'unchanged', 'vectorReoffer': True})
        self.assertIs(event['reoffer'], True)
        # Only fixed codes and counts reach the log.
        (event,), _acked = self.wake_events('laya-sync', {'state': 'unchanged', 'linkedWaiting': {
            'waiting': 1, 'held': 0, 'reasons': {'Private Path/x.md': 1, 'candidate_busy': 'many', '': 3}}})
        self.assertEqual(event['linked'], {'waiting': 1, 'held': 0, 'reasons': {'_rivate__ath_x.md': 1}})
        # Two reasons that clean to one code are added, not overwritten.
        (event,), _acked = self.wake_events('laya-sync', {'state': 'unchanged', 'linkedWaiting': {
            'waiting': 3, 'held': 0, 'reasons': {'view busy': 1, 'view_busy': 2}}})
        self.assertEqual(event['linked'], {'waiting': 3, 'held': 0, 'reasons': {'view_busy': 3}})
        for shape in ('2 views', {'waiting': True, 'held': 0, 'reasons': {}}, {'waiting': 1, 'held': 0},
                      {'waiting': -1, 'held': 0, 'reasons': {}}):
            with self.subTest(shape=shape):
                (event,), acked = self.wake_events('laya-sync', {'state': 'unchanged', 'linkedWaiting': shape})
                self.assertEqual((acked, event['linked']), (True, None))

    def test_a_compile_pass_that_worked_backlog_off_is_progress(self):
        cases = (({'state': 'pending', 'reason': 'compile_progress'}, 'progress'),
                 ({'state': 'pending'}, 'failed'),
                 ({'state': 'pending', 'reason': 'compile_progress', 'detail': 'more'}, 'failed'),
                 ({'state': 'deferred', 'reason': 'owner_busy'}, 'failed'))
        for result, expected in cases:
            with self.subTest(result=result):
                (event,), acked = self.wake_events('laya-compile', result)
                self.assertEqual((acked, event['outcome'], event['reason']), (False, expected, 'target_deferred'))
        (event,), acked = self.wake_events('laya-sync', {'state': 'pending', 'reason': 'compile_progress'})
        self.assertEqual((acked, event['outcome']), (False, 'failed'))

    def test_a_failed_child_keeps_only_a_bounded_stderr_tail(self):
        with self.dispatch_target(), self.child(completed(b'', 1, b'Traceback\nIndexContractError: provider_unavailable\n')):
            failure = self.failure()
        self.assertEqual(failure.code, 'target_child_failed')
        self.assertTrue(failure.detail.startswith('exit 1\n'))
        self.assertIn('provider_unavailable', failure.detail)
        self.assertEqual(str(failure), 'target_child_failed')
        failed = dispatch._run_child([sys.executable, '-c',
                                      'import sys;sys.stderr.write("y"*9000+"LAST");sys.exit(3)'],
                                     str(self.project), 30)
        self.assertEqual((failed.returncode, len(failed.stderr)), (3, dispatch.STDERR_TAIL))
        self.assertTrue(failed.stderr.endswith(b'LAST'))
        # A large stderr burst never blocks the child on a full pipe.
        flood = dispatch._run_child([sys.executable, '-c', 'import sys;sys.stderr.write("z"*300000);print("{}")'],
                                    str(self.project), 30)
        self.assertEqual((flood.returncode, flood.stdout.strip()), (0, b'{}'))
        # A descendant holding stderr past the child never holds the wake open.
        held = ('import subprocess,sys;subprocess.Popen([sys.executable,"-c","import sys;sys.stdin.read()"],'
                'stdout=subprocess.DEVNULL);print("{}")')
        done = dispatch._run_child([sys.executable, '-c', held], str(self.project), 30)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, b'{}'))

    def test_another_install_scope_or_store_cannot_ack_old_work(self):
        for field in dispatch.STABLE_TARGET_FIELDS:
            if field == 'project':
                continue
            changed = {**self.target, field: '9' * 32 if field != 'storePath' else str(self.home / 'other.sqlite')}
            with self.subTest(field=field), self.dispatch_target(self.target, changed), self.child():
                self.assertEqual(self.failure().code, 'target_journal_changed')
        with self.dispatch_target(self.target, {'terminal': True}), self.child():
            self.assertEqual(self.failure().code, 'target_journal_changed')

    def test_the_same_install_may_advance_its_epoch_and_generation(self):
        advanced = {**self.target, 'selectionEpoch': 2, 'generation': 'g-' + '5' * 32}
        with self.dispatch_target(self.target, advanced), self.child():
            self.assertEqual(dispatch.run('laya-sync', self.project), {'state': 'indexed'})

class OwnedChild(DispatchCase):
    def test_the_owner_fd_reaches_the_child_and_output_is_capped(self):
        owner = runtime.coordination_lock(self.home / 'child-owner.lock')
        try:
            checked = dispatch._run_child([sys.executable, '-c',
                                           'import os,sys;os.fstat(int(sys.argv[1]));print("held")', str(owner)],
                                          str(self.project), 30, owner_fd=owner)
            self.assertEqual(checked.stdout.strip(), b'held')
        finally:
            os.close(owner)
        with self.assertRaises(ValueError):
            dispatch._run_child([sys.executable, '-c', 'import sys;sys.stdout.write("x"*70000)'],
                                str(self.project), 30)

    def flood_with_scripted_groups(self, script, prelude=''):
        """Overflow the output cap from an exited leader; ``script(sig)`` answers each killpg.

        The leader writes past ``MAX_RESULT`` and exits. The first group signal
        waits until that exit is reaped, so every scenario starts from an exited
        leader. Returns the original error and the signals in order.
        """
        leaders = []
        real_popen = subprocess.Popen

        def spawn(*args, **kwargs):
            leaders.append(real_popen(*args, **kwargs))
            return leaders[-1]
        signals = []
        real_killpg = os.killpg

        def killpg(pgid, sig):
            if not signals:
                leaders[0].wait(timeout=30)
            signals.append(sig)
            if script(sig, len(signals)) == 'refuse':
                raise PermissionError(1, 'refused')
            return real_killpg(pgid, sig)
        program = prelude + 'import sys;sys.stdout.write("x"*70000)'
        with mock.patch.object(dispatch.subprocess, 'Popen', side_effect=spawn), \
                mock.patch.object(dispatch.os, 'killpg', side_effect=killpg), \
                self.assertRaises(ValueError) as caught:
            dispatch._run_child([sys.executable, '-c', program], str(self.project), 30)
        self.assertEqual(str(caught.exception), 'target_output_limit')
        self.assertIsNotNone(leaders[0].returncode)
        return caught.exception, signals

    @staticmethod
    def phases(signals):
        """Consecutive runs of one signal collapsed: the order of the stop's phases."""
        return [sig for sig, _ in itertools.groupby(signals)]

    def test_an_exited_leader_whose_group_is_gone_needs_one_signal(self):
        error, signals = self.flood_with_scripted_groups(lambda sig, n: 'real')
        self.assertEqual(signals, [signal.SIGTERM])
        self.assertIsNone(getattr(error, 'owned_group', None))

    def test_a_member_left_by_an_exited_leader_is_killed_after_a_refused_term(self):
        pid_file = self.home / 'member.pid'
        prelude = ('import pathlib,subprocess,sys;m=subprocess.Popen([sys.executable,"-c","import signal;signal.pause()"],'
                   'stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);pathlib.Path(%r).write_text(str(m.pid));'
                   % str(pid_file))
        # macOS refuses the first signal; the group still holds the live member.
        with mock.patch.object(dispatch, 'STOP_CONFIRM_SECONDS', 30):
            error, signals = self.flood_with_scripted_groups(
                lambda sig, n: 'refuse' if n == 1 else 'real', prelude)
        self.assertEqual(self.phases(signals), [signal.SIGTERM, signal.SIGKILL, 0])
        self.assertEqual(signals.count(signal.SIGKILL), 1)
        self.assertIsNone(getattr(error, 'owned_group', None))
        member = int(pid_file.read_text())

        def gone():
            try:
                os.kill(member, 0)
            except ProcessLookupError:
                return True
            return False
        self.assertTrue(gone())

    def test_a_group_that_stays_refused_is_unconfirmed_cleanup(self):
        with mock.patch.object(dispatch, 'STOP_GRACE_SECONDS', .2), \
                mock.patch.object(dispatch, 'STOP_CONFIRM_SECONDS', .2):
            error, signals = self.flood_with_scripted_groups(lambda sig, n: 'refuse')
        self.assertEqual(self.phases(signals), [signal.SIGTERM, signal.SIGKILL, 0])
        self.assertEqual(signals.count(signal.SIGTERM), 1)
        self.assertEqual(error.owned_group, dispatch.OWNED_GROUP_UNCONFIRMED)

    def test_a_failed_child_whose_group_stays_refused_keeps_its_result(self):
        result, signals = self.exited_with_a_refused_group()
        self.assertIsInstance(result, subprocess.CompletedProcess)
        self.assertEqual((result.returncode, result.stderr), (3, b'boom'))
        self.assertEqual(self.phases(signals), [signal.SIGTERM, signal.SIGKILL, 0])
        self.assertEqual(result.owned_group, dispatch.OWNED_GROUP_UNCONFIRMED)

    def test_a_refused_group_of_a_running_leader_is_still_stopped(self):
        child = subprocess.Popen([sys.executable, '-c', 'import signal;signal.pause()'],
                                 start_new_session=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        real = os.killpg
        calls = []

        def first_refused(pid, sig):
            calls.append(sig)
            if len(calls) == 1:
                raise PermissionError(1, 'refused')
            return real(pid, sig)

        with mock.patch.object(dispatch.os, 'killpg', side_effect=first_refused), \
                mock.patch.object(dispatch, 'STOP_CONFIRM_SECONDS', 30):
            self.assertTrue(dispatch._stop_owned_group(child))
        self.assertIsNotNone(child.poll())
        self.assertEqual(self.phases(calls), [signal.SIGTERM, signal.SIGKILL, 0])

    def test_a_timed_out_child_takes_its_nested_children_with_it(self):
        pid_file = self.home / 'nested.pid'
        nested = ('import os,pathlib,time;pathlib.Path(%r).write_text(str(os.getpid()));time.sleep(120)'
                  % str(pid_file))
        program = ('import pathlib,subprocess,sys,time;subprocess.Popen([sys.executable,"-c",%r]);'
                   'p=pathlib.Path(%r)\nwhile not p.exists():time.sleep(.01)\ntime.sleep(120)'
                   % (nested, str(pid_file)))
        with self.assertRaises(subprocess.TimeoutExpired):
            dispatch._run_child([sys.executable, '-c', program], str(self.project), 3)
        pid = int(self.wait_until(lambda: pid_file.exists() and pid_file.read_text()))

        def gone():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False
        self.wait_until(gone, timeout=10)


class LoggedFailures(DispatchCase):
    def logged_wake(self, **child):
        """The raised error and the ``wake.sync`` event of one dispatch whose child is ``child``."""
        events = []
        with self.dispatch_target(), mock.patch.object(dispatch, '_run_child', **child), \
                mock.patch('memvane.diagnostics.api.state_root_of', return_value=self.home), \
                mock.patch('memvane.diagnostics.api.emit',
                           side_effect=lambda name, **fields: events.append((name, fields))), \
                self.assertRaises(Exception) as caught:
            dispatch.run('laya-sync', self.project)
        (fields,) = [fields for name, fields in events if name == 'wake.sync']
        return caught.exception, fields

    @staticmethod
    def unconfirmed(error):
        error.owned_group = dispatch.OWNED_GROUP_UNCONFIRMED
        return error

    def test_an_unconfirmed_group_cleanup_is_logged_with_the_original_failure(self):
        result, _ = self.exited_with_a_refused_group()
        cases = ((self.unconfirmed(ValueError('target_output_limit')), 'target_child_failed', True),
                 (self.unconfirmed(subprocess.TimeoutExpired('x', 1)), 'target_launch_failed', True),
                 (subprocess.TimeoutExpired('x', 1), 'target_launch_failed', False),
                 (self.unconfirmed(RuntimeError('boom')), 'RuntimeError', True),
                 (result, 'target_child_failed', True),
                 (completed(b'', 1, b'boom'), 'target_child_failed', False))
        for answer, code, cleanup in cases:
            with self.subTest(answer=answer):
                raised = isinstance(answer, BaseException)
                error, fields = self.logged_wake(**({'side_effect': answer} if raised else {'return_value': answer}))
                self.assertEqual(getattr(error, 'code', type(error).__name__), code)
                self.assertEqual((fields['outcome'], fields['reason'], fields.get('cleanup')),
                                 ('failed', code, dispatch.OWNED_GROUP_UNCONFIRMED if cleanup else None))

    def test_a_stalled_preparing_streak_is_logged_once_as_a_failure(self):
        decision = {'state': 'candidate', 'projectRoot': str(self.project)}
        emitted = []
        with mock.patch('memvane.journal.api.select_route', return_value=decision), \
                mock.patch('memvane.diagnostics.api.emit', side_effect=lambda *a, **k: emitted.append((a, k)) or True):
            self.assertTrue(dispatch.stall_event('laya-sync', str(self.project), since=0, observations=21,
                                                 retry_in=300))
            # A project that is gone has no install log to reach.
            self.assertFalse(dispatch.stall_event('laya-sync', str(self.project / 'gone'), since=0,
                                                  observations=1, retry_in=300))
        ((name,), fields), = emitted
        self.assertEqual((name, fields['outcome'], fields['reason'], fields['decision']),
                         ('wake.sync', 'failed', 'target_preparing_stalled', decision))
        self.assertEqual((fields['since'], fields['observations'], fields['retryIn']),
                         ('1970-01-01T00:00:00Z', 21, 300))

    def test_a_dropped_wake_reaches_only_a_project_still_there(self):
        decision = {'state': 'candidate', 'projectRoot': str(self.project)}
        emitted = []
        with mock.patch('memvane.journal.api.select_route', return_value=decision), \
                mock.patch('memvane.diagnostics.api.emit', side_effect=lambda *a, **k: emitted.append((a, k)) or True):
            self.assertTrue(dispatch.drop_event('laya-compile', str(self.project), reason='retry_cap', attempts=6))
            self.assertFalse(dispatch.drop_event('laya-compile', str(self.project / 'gone'), reason='retry_cap'))
        ((name,), fields), = emitted
        self.assertEqual((name, fields['outcome'], fields['reason'], fields['kind'], fields['attempts']),
                         ('wake.drop', 'dropped', 'retry_cap', 'laya-compile', 6))

    def test_aged_smoke_judges_edits_against_the_real_sync_writer_store(self):
        from memvane.diagnostics import api as diagnostics_api
        from scripts import release_smoke as smoke
        from scripts import release_smoke_aged as aged_mod
        from tests.support import smoke_fixture
        from tests.support.install_builder import build_install
        from tests.support.project import make_project

        # The fixture project, its install and store are the product's own: the sync
        # passes below are the real sync writer, so the store generations, their source
        # rows and the ``wake.sync``/``index.publish`` rows are what a host would leave.
        project = make_project(self.home, name='aged', dirname='aged')
        note = project.write_note('notes/aged.md', 'Aged notes.\n')
        project.write_card('concepts/aged.md', title='Aged', sources=[note], body='Aged card.\n')
        project.commit('fixture')
        install = build_install(self, project)
        install.settle()
        record = self.home / 'aged_record'
        record.mkdir()
        cards = smoke_fixture.build(self.home / 'cards', cards=15, run_id='rt01')['cards']
        cards[aged_mod.EDIT_CARD] = dict(cards[aged_mod.EDIT_CARD], source='notes/aged.md')
        (record / 'plan.json').write_text(json.dumps({'cards': cards, 'prompts': {}}), encoding='utf-8')
        (record / 'aged-fixture.json').write_text(
            json.dumps({'installId': install.install_id, 'fixture': str(project.root)}), encoding='utf-8')
        log = install.state / 'events.jsonl'

        class LocalRemote:
            def run(self, command, *, stdin=None, timeout=120):
                done = subprocess.run(['sh', '-c', command], input=stdin, capture_output=True, text=True,
                                      timeout=timeout, env={'HOME': os.environ['HOME'], 'PATH': os.environ['PATH']})
                return done.returncode, done.stdout, done.stderr

        clock = [datetime.datetime(2026, 11, 22, tzinfo=datetime.timezone.utc)]
        stamped = [len(log.read_text(encoding='utf-8').splitlines()) if log.exists() else 0]

        def at(seconds):
            # Rows the product just wrote take the next time of a fixed clock, so the
            # prompt, hook and worker pass order does not depend on this machine's speed.
            clock[0] += datetime.timedelta(seconds=seconds)
            lines = log.read_text(encoding='utf-8').splitlines() if log.exists() else []
            for index in range(stamped[0], len(lines)):
                row = json.loads(lines[index])
                row['ts'] = (clock[0] + datetime.timedelta(milliseconds=10 * (index - stamped[0]))).isoformat(
                    timespec='milliseconds').replace('+00:00', 'Z')
                lines[index] = json.dumps(row, separators=(',', ':'))
            stamped[0] = len(lines)
            if lines:
                log.write_text('\n'.join(lines) + '\n', encoding='utf-8')

        def emit(event, **fields):
            diagnostics_api.emit(event, state_root=install.state, install=install.install_id, host='claude',
                                 session='s1', **fields)

        outcomes = {}

        def worker_pass(outcome, elapsed):
            failure = {'progress': 'target_preparing', 'failed': 'target_launch_failed'}.get(outcome)
            run = (mock.patch.object(dispatch, '_run_target', side_effect=DispatchFailure(failure)) if failure
                   else mock.patch.object(dispatch, '_run_target', side_effect=lambda *_: install.run_sync()))
            with run, mock.patch('memvane.diagnostics.api.elapsed_ms', return_value=elapsed):
                try:
                    dispatch.run('laya-sync', str(project.root))
                except DispatchFailure:
                    self.assertIsNotNone(failure)

        def send(remote, record_dir, name, **_kwargs):
            plan = json.loads((record / 'plan.json').read_text(encoding='utf-8'))
            prompt = plan['prompts'][name]
            emit('recall', outcome='served', ms=15, prompt=diagnostics_api.prompt_fields(prompt['text']),
                 pinMs=10, lexicalMs=8, stillCurrentMs=9)
            at(5)
            if name in outcomes:
                kind, elapsed = outcomes[name]
                if kind != 'markless':
                    # The Edit tool appends the paragraph; its PostToolUse index hook logs its row.
                    with note.open('a', encoding='utf-8') as handle:
                        handle.write('\n' + prompt['mark'] + '\n')
                emit('index', outcome='ok', reason='sync_requested', ms=30)
                at(1)
                worker_pass('indexed' if kind == 'markless' else kind, elapsed)
                at(3)  # the worker pass ends 3 s after the hook row, so it began after the hook
            return {'pasted': True, 'submitted': True, 'row': True}

        def run_label(label, samples):
            aged_mod.aged_prompts(record, label, edits=len(samples))
            outcomes.update({'%s-E%d' % (label, index): sample for index, sample in enumerate(samples, 1)})
            aged_mod.aged_run_label(LocalRemote(), record, label, sync_timeout_s=0, pause=lambda _s: None, send=send)
            return aged_mod.aged_collect(LocalRemote(), record, label)

        def judged(before, after):
            path = aged_mod.write_aged(record, before, after, out_dir=self.home / 'q2')
            return smoke.judge_aged(json.loads(path.read_text(encoding='utf-8')))

        collected = run_label('B3', [('indexed', 500), ('indexed', 510), ('indexed', 520)])
        edits = collected['sync']['edits']
        # Each edit reached the pinned view's head in its own real generation, and the next
        # edit started from that head.
        self.assertEqual([edit['state'] for edit in edits], ['arrived'] * 3)
        self.assertEqual({edit['arrival']['view'] for edit in edits}, {collected['sync']['view']})
        self.assertEqual(len({edit['arrival']['generation'] for edit in edits}), 3)
        self.assertEqual([edit['pre']['head']['generation'] for edit in edits[1:]],
                         [edit['arrival']['generation'] for edit in edits[:-1]])
        self.assertEqual(collected['sync']['log'], {'complete': True, 'reason': None})
        # The pin is the real install journal's selection of this install and store.
        self.assertEqual(collected['sync']['pin']['install']['installId'], install.install_id)
        self.assertEqual(collected['sync']['pin']['viewId'], collected['sync']['view'])
        run_label('A3OK', [('indexed', 515), ('indexed', 525), ('indexed', 530)])
        res_ok = judged('B3', 'A3OK')
        self.assertEqual(res_ok['status'], smoke.PASS, res_ok)
        self.assertEqual(res_ok['pinMs'], 10)
        self.assertEqual(res_ok['editsAfter'], {'arrived': 3})
        # The real writer's generations give one reference sample per edit.
        self.assertEqual((res_ok['sync']['beforeSamples'], res_ok['sync']['afterSamples']), (3, 3))
        self.assertEqual(res_ok['sync']['overLimit'], False)

        run_label('A3SL', [('indexed', 790), ('indexed', 800), ('indexed', 810)])
        res_slow = judged('B3', 'A3SL')
        self.assertEqual(res_slow['status'], smoke.PASS, res_slow)  # sync time is informational
        self.assertTrue(res_slow['sync']['overLimit'])

        # An edit whose turn left no mark stops the run: the edits after it have no arrival.
        run_label('AMK', [('indexed', 515), ('markless', 900), ('indexed', 530)])
        res_markless = judged('B3', 'AMK')
        self.assertEqual(res_markless['status'], smoke.BLOCKED, res_markless)
        self.assertEqual(res_markless['editsAfter'], {'arrived': 1, 'no_edit': 1, 'not_reached': 1})

        run_label('BF', [('failed', 500), ('failed', 510), ('failed', 520)])
        res_bf = judged('BF', 'A3OK')
        self.assertEqual(res_bf['status'], smoke.PASS, res_bf)
        self.assertIn('before sync failed (1)', res_bf['note'])
        self.assertIn('before edit not indexed (1)', res_bf['note'])

        run_label('AP', [('progress', 500), ('progress', 510), ('progress', 520)])
        res_ap = judged('B3', 'AP')
        self.assertEqual(res_ap['status'], smoke.FAIL, res_ap)
        self.assertIn('after sync failed (1)', res_ap['note'])
        self.assertIn('the edit was not indexed (1)', res_ap['note'])


class WakeEntry(FixtureCase):
    """``entry/run.py wake <kind> <project>``: the child's own argument checks."""

    def setUp(self):
        super().setUp()
        self.project = self.home / 'project'
        self.project.mkdir()

    def test_only_a_fixed_kind_and_an_owned_real_directory_run(self):
        from memvane.app import wake_entry
        alias = self.home / 'alias'
        alias.symlink_to(self.project)
        plain = self.home / 'file'
        plain.write_text('x')
        cases = (([], 2), (['laya-sync'], 2), (['learning', str(self.project)], 2),
                 (['laya-sync', str(self.project), 'extra'], 2),
                 (['laya-sync', 'relative/project'], 3), (['laya-sync', str(alias)], 3),
                 (['laya-sync', str(self.home / 'missing')], 3), (['laya-sync', str(plain)], 3),
                 (['laya-sync', str(self.project) + '/'], 3))
        with mock.patch('memvane.sync.api.run', side_effect=AssertionError('ran')), \
                mock.patch('memvane.wiki.compile.api.run', side_effect=AssertionError('ran')):
            for argv, code in cases:
                with self.subTest(argv=argv):
                    self.assertEqual(wake_entry.main(argv), code)
            with mock.patch.dict(os.environ, {'QMD_LAYA_WAKE_OWNER_PIPE': '1'}):
                # The owner-pipe mode runs only as its own process group leader.
                self.assertEqual(wake_entry.main(['laya-sync', str(self.project)]), 3)

    def test_each_kind_runs_its_own_worker_and_prints_the_result(self):
        import contextlib
        import io
        from memvane.app import wake_entry
        for kind, target in (('laya-sync', 'memvane.sync.api.run'), ('laya-compile', 'memvane.wiki.compile.api.run')):
            out = io.StringIO()
            with self.subTest(kind=kind), mock.patch(target, return_value={'state': 'unchanged'}) as worker, \
                    contextlib.redirect_stdout(out):
                self.assertEqual(wake_entry.main([kind, str(self.project)]), 0)
            worker.assert_called_once_with(self.project)
            self.assertEqual(json.loads(out.getvalue()), {'state': 'unchanged'})


if __name__ == '__main__':
    unittest.main()
