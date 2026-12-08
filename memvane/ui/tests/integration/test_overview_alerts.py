"""Overview alerts in words: resource deferrals, the explicit rescan and preparing worktree views.

Event rows are written by ``diagnostics.api.emit`` (the hook writer) or by a
real recall; registry rows and scan marks by ``registry.api.after_setup`` and
``registry.api.reconcile``; worktree views by a real sync pass; hot rollback
journals by a real SQLite writer killed mid-transaction
(``tests.support.sqlite_hot_journal``). The only substitute is a probe
function where only which targets are probed, and in what order, is under
test.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from memvane.diagnostics import api as diagnostics
from memvane.kernel import memvane_paths
from memvane.registry import api as registry
from memvane.registry.types import MAX_BASE_ENTRIES
from memvane.ui import lifecycle, overview_alerts, overview_check, read_adapters, view_probe
from memvane.ui.tests.integration.test_server import ServerCase
from memvane.ui.types import RESOURCE_DEFERRED_BURST, VIEW_PROBE_LIMIT, VIEW_STATE_TTL_SECONDS, target_id
from tests.support.case import FixtureCase
from tests.support.sqlite_hot_journal import kill_mid_write

DEFERRED = 'laya_vector_selected_provider_resource_deferred'
RESCAN_SECONDS = 600  # the registry's rescan period; stale after twice that


def tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob('*')):
        if path.is_file() and not path.is_symlink():
            digest.update(str(path).encode() + path.read_bytes())
    return digest.hexdigest()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class AlertMixin:
    def service(self, probe=None):
        self.clock = Clock()
        return overview_check.OverviewService(self.home, host_root=lifecycle.bundle_root(), clock=self.clock,
                                              probe=probe)

    def scans(self):
        return registry.snapshot(home=self.home, reconcile=False)['scans']

    def onboard(self, name='alerts', install_id='d' * 32):
        from tests.support.install_builder import build_install
        from tests.support.project import make_project
        project = make_project(self.home, name=name, dirname=name)
        project.write_note('notes.md', 'Alert notes.\n')
        project.write_card('concepts/a.md', title='A', body='Alpha.\n')
        project.commit()
        install = build_install(self, project, install_id=install_id)
        outcome = registry.after_setup('activate-index-origin', str(project.root), str(install.state),
                                       {'status': 'selected', 'phase': 'selected'})
        self.assertIn(outcome['status'], ('registered', 'unchanged'), outcome)
        return project, install

    def emit(self, install, event='recall', **fields):
        self.assertTrue(diagnostics.emit(event, state_root=install.state, install=install.install_id, host='claude',
                                         session='s' * 32, **fields))

    def codes(self, view):
        return {alert['code']: alert for alert in view['alerts']}


class ResourceDeferralAlerts(AlertMixin, FixtureCase):
    def setUp(self):
        super().setUp()
        _project, self.install = self.onboard()

    def test_deferrals_are_information_with_cause_and_effect(self):
        for _ in range(3):
            self.emit(self.install, outcome='served', reason='selected', ms=90, notes=[DEFERRED])
        self.emit(self.install, outcome='served', reason='selected', ms=90,
                  notes=['laya_vector_selected_reader_endpoint_resource_deferred'])
        alert = self.codes(read_adapters.overview(home=self.home))['laya_vector_resource_deferred']
        self.assertEqual(alert['severity'], 'info')
        self.assertEqual(alert['message'], '머신 부하가 높아 recall 4회가 벡터 대신 키워드 검색만 사용했습니다.')
        self.assertEqual(alert['scope'], {'kind': 'install', 'installId': self.install.install_id})
        self.assertNotIn(DEFERRED, self.codes(read_adapters.overview(home=self.home)))

    def test_a_burst_in_the_last_hour_is_a_warning_and_fades_to_information(self):
        for _ in range(RESOURCE_DEFERRED_BURST):
            self.emit(self.install, outcome='served', reason='selected', ms=90, notes=[DEFERRED])
        alert = self.codes(read_adapters.overview(home=self.home))['laya_vector_resource_deferred']
        self.assertEqual(alert['severity'], 'warn')
        self.assertIn(f'최근 1시간에만 {RESOURCE_DEFERRED_BURST}회', alert['message'])
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        alert = self.codes(read_adapters.overview(home=self.home, now=later))['laya_vector_resource_deferred']
        self.assertEqual(alert['severity'], 'info')
        self.assertIn(f'recall {RESOURCE_DEFERRED_BURST}회', alert['message'])

    def test_one_short_of_a_burst_stays_information(self):
        for _ in range(RESOURCE_DEFERRED_BURST - 1):
            self.emit(self.install, outcome='served', reason='selected', ms=90, notes=[DEFERRED])
        alert = self.codes(read_adapters.overview(home=self.home))['laya_vector_resource_deferred']
        self.assertEqual(alert['severity'], 'info')

    def test_other_vector_codes_keep_their_code_with_a_counted_sentence(self):
        self.emit(self.install, outcome='served', reason='selected', ms=90,
                  notes=['laya_vector_selected_provider_preparing'])
        self.emit(self.install, outcome='served', reason='selected', ms=90,
                  notes=['laya_vector_selected_provider_preparing'])
        alert = self.codes(read_adapters.overview(home=self.home))['laya_vector_selected_provider_preparing']
        self.assertEqual((alert['severity'], alert['message']), ('warn', '최근 24시간에 2회 기록되었습니다.'))
        self.assertNotIn('laya_vector_resource_deferred', self.codes(read_adapters.overview(home=self.home)))

    def test_a_row_counts_once_and_other_events_not_at_all(self):
        # One recall row whose reason and notes both name deferrals is one recall.
        self.emit(self.install, outcome='served', reason=DEFERRED, ms=90,
                  notes=[DEFERRED, 'laya_vector_selected_reader_endpoint_resource_deferred'])
        self.emit(self.install, event='recall.edit', outcome='served', reason='selected', ms=90, notes=[DEFERRED])
        self.emit(self.install, event='posttool', outcome='served', reason='selected', ms=5, notes=[DEFERRED])
        alert = self.codes(read_adapters.overview(home=self.home))['laya_vector_resource_deferred']
        self.assertEqual(alert['message'], '머신 부하가 높아 recall 2회가 벡터 대신 키워드 검색만 사용했습니다.')

    def test_view_preparing_events_alone_raise_no_alert(self):
        self.emit(self.install, outcome='empty', reason='view_preparing', ms=20, notes=['laya_view_preparing'],
                  degraded='worktree')
        self.assertNotIn('view_preparing', self.codes(read_adapters.overview(home=self.home)))


class ExplicitRescan(AlertMixin, FixtureCase):
    def setUp(self):
        super().setUp()
        project, self.install = self.onboard()
        self.project_root = str(project.root)
        self.make_stale()

    def make_stale(self):
        # The registry's own pass, run with a clock three rescan periods back: its scan mark is old.
        result = registry.reconcile(now=time.time() - 3 * RESCAN_SECONDS, seconds=60.0)
        self.assertEqual(result['status'], 'ok', result)
        self.assertTrue(registry.snapshot(home=self.home, reconcile=False)['stale'])

    def test_a_read_rescans_nothing_and_a_stale_snapshot_is_no_alert(self):
        service, before = self.service(), self.scans()
        for _ in range(3):
            view = service.overview()
        self.assertEqual(view['snapshot']['state'], 'stale')
        self.assertNotIn('autoRescan', view['snapshot'])
        self.assertEqual([alert['code'] for alert in view['alerts'] if alert['code'].startswith('registry_')], [])
        self.assertEqual(self.scans(), before)

    def test_the_rescan_refreshes_the_registry_in_the_request(self):
        view = self.service().check()
        self.assertEqual(view['snapshot']['state'], 'complete')

    def test_a_hot_store_journal_refuses_the_rescan_and_changes_nothing(self):
        service, before = self.service(), self.scans()
        _old, sidecar = kill_mid_write(self.install.store_path)
        torn, hot = Path(self.install.store_path).read_bytes(), sidecar.read_bytes()
        with self.assertRaises(overview_check.CheckRefused) as refused:
            service.check()
        self.assertEqual((refused.exception.code, refused.exception.paths), ('hot_journal', [str(sidecar)]))
        self.assertEqual((Path(self.install.store_path).read_bytes(), sidecar.read_bytes()), (torn, hot))
        self.assertEqual(self.scans(), before)

    def assert_refused_and_kept(self, service, store_path):
        _old, sidecar = kill_mid_write(store_path)
        torn, hot = Path(store_path).read_bytes(), sidecar.read_bytes()
        with self.assertRaises(overview_check.CheckRefused) as refused:
            service.check()
        self.assertEqual((refused.exception.code, refused.exception.paths), ('hot_journal', [str(sidecar)]))
        self.assertEqual((Path(store_path).read_bytes(), sidecar.read_bytes()), (torn, hot))

    def test_an_unregistered_install_the_backfill_would_open_is_checked(self):
        from tests.support.install_builder import build_install
        from tests.support.project import make_project
        project = make_project(self.home, name='loose', dirname='loose')
        project.write_note('notes.md', 'Loose notes.\n')
        project.commit()
        loose = build_install(self, project, install_id='f' * 32)
        rows = registry.snapshot(home=self.home, reconcile=False)['rows']
        self.assertNotIn(str(loose.state), {row['stateRoot'] for row in rows})
        self.assert_refused_and_kept(self.service(), loose.store_path)

    def test_a_missing_checkout_that_came_back_is_checked(self):
        root = Path(self.project_root)
        away = root.with_name(root.name + '-away')
        root.rename(away)
        result = registry.reconcile(seconds=60.0)
        self.assertEqual(result['status'], 'ok', result)
        statuses = {row['status'] for row in registry.snapshot(home=self.home, reconcile=False)['rows']
                    if row['targetRoot'] == str(root)}
        self.assertEqual(statuses, {'missing_pending'})
        away.rename(root)
        self.assert_refused_and_kept(self.service(), self.install.store_path)

    def assert_unverified(self, service, paths):
        with self.assertRaises(overview_check.CheckRefused) as refused:
            service.check()
        self.assertEqual((refused.exception.code, refused.exception.paths), ('precheck_unavailable', paths))

    def test_an_install_directory_without_the_read_bit_is_still_checked(self):
        state = Path(self.install.state)
        _old, sidecar = kill_mid_write(self.install.store_path)
        torn, hot = Path(self.install.store_path).read_bytes(), sidecar.read_bytes()
        os.chmod(state, 0o300)  # names cannot be listed; known paths can still be reached
        self.addCleanup(os.chmod, state, 0o700)
        with self.assertRaises(PermissionError):
            os.listdir(state)
        with self.assertRaises(overview_check.CheckRefused) as refused:
            self.service().check()
        self.assertEqual((refused.exception.code, refused.exception.paths), ('hot_journal', [str(sidecar)]))
        os.chmod(state, 0o700)
        self.assertEqual((Path(self.install.store_path).read_bytes(), sidecar.read_bytes()), (torn, hot))

    def test_an_install_directory_that_cannot_be_searched_refuses(self):
        state = Path(self.install.state)
        before = self.scans()
        os.chmod(state, 0o000)
        self.addCleanup(os.chmod, state, 0o700)
        self.assert_unverified(self.service(), [str(self.install.store_path) + '-journal'])
        self.assertEqual(self.scans(), before)

    def test_directories_the_route_would_not_open_are_not_checked(self):
        base = Path(self.install.state).parent
        # A name that is no install id, and an install id open to the group: the route refuses both.
        for name, mode in (('scratch', 0o700), ('a' * 32, 0o750)):
            other = base / name
            other.mkdir()
            os.chmod(other, mode)
            with sqlite3.connect(other / 'store.sqlite') as db:
                db.execute('CREATE TABLE seed(id INTEGER PRIMARY KEY)')
            db.close()
            kill_mid_write(other / 'store.sqlite')
        self.assertEqual(self.service().check()['snapshot']['state'], 'complete')

    def test_an_installs_base_reached_through_a_symlink_refuses(self):
        other = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, other)
        (other / '.local').symlink_to(Path(self.home) / '.local')
        kill_mid_write(self.install.store_path)  # a walk through the link would report this sidecar
        service = overview_check.OverviewService(other, host_root=lifecycle.bundle_root(), clock=Clock())
        self.assert_unverified(service, [str(memvane_paths.installs_base(other))])

    def test_install_ids_are_read_without_regard_to_case(self):
        names = ['A' * 32, 'a' * 32, 'Ab' * 16, 'scratch', 'g' * 32, 'b' * 31]
        self.assertEqual(overview_check.install_ids(names), ['a' * 32, 'ab' * 16])

    def test_an_install_directory_renamed_in_case_only_is_checked(self):
        state = Path(self.install.state)
        _old, sidecar = kill_mid_write(self.install.store_path)
        torn, hot = Path(self.install.store_path).read_bytes(), sidecar.read_bytes()
        renamed = state.with_name(state.name.upper())
        os.rename(state, renamed)
        self.addCleanup(lambda: os.path.lexists(renamed) and os.rename(renamed, state))
        if not os.path.lexists(state):
            # A case-sensitive volume: the route's lower-case path is gone, so nothing opens the store.
            self.assertEqual(overview_check.install_journals(self.home), [])
            return
        # A case-insensitive volume: the route reaches the store through the lower-case path.
        with self.assertRaises(overview_check.CheckRefused) as refused:
            self.service().check()
        self.assertEqual((refused.exception.code, refused.exception.paths), ('hot_journal', [str(sidecar)]))
        self.assertEqual((Path(self.install.store_path).read_bytes(), sidecar.read_bytes()), (torn, hot))

    def installs_base_link(self, target):
        other = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, other)
        base = memvane_paths.installs_base(other)
        base.parent.mkdir(parents=True)
        base.symlink_to(target)
        return overview_check.OverviewService(other, host_root=lifecycle.bundle_root(), clock=Clock()), base

    def test_a_looping_or_broken_installs_base_link_refuses(self):
        for target in ('installs', 'nowhere'):  # itself, and a name that does not exist
            with self.subTest(target=target):
                service, base = self.installs_base_link(target)
                self.assert_unverified(service, [str(base)])

    def test_an_installs_base_past_the_backfill_limit_refuses(self):
        base = Path(self.install.state).parent
        for n in range(MAX_BASE_ENTRIES):
            (base / f'x{n:04d}').touch()
        before = self.scans()
        self.assert_unverified(self.service(), [str(base)])
        self.assertEqual(self.scans(), before)

    def test_a_hot_registry_journal_refuses_before_the_registry_is_opened(self):
        service = self.service()
        database = registry.database_path(home=self.home)
        _old, sidecar = kill_mid_write(database)
        torn, hot = Path(database).read_bytes(), sidecar.read_bytes()
        with self.assertRaises(overview_check.CheckRefused) as refused:
            service.check()
        self.assertEqual((refused.exception.code, refused.exception.paths), ('hot_journal', [str(sidecar)]))
        self.assertEqual((Path(database).read_bytes(), sidecar.read_bytes()), (torn, hot))

    def test_a_second_rescan_while_one_runs_is_refused(self):
        service = self.service()
        self.assertTrue(service._check_lock.acquire(blocking=False))  # a rescan in progress
        try:
            with self.assertRaises(overview_check.CheckRefused) as refused:
                service.check()
        finally:
            service._check_lock.release()
        self.assertEqual(refused.exception.code, 'check_running')
        self.assertEqual(service.check()['snapshot']['state'], 'complete')


class RescanOverHttp(AlertMixin, ServerCase):
    def test_a_refused_rescan_is_a_409_with_its_reason_and_paths(self):
        _project, install = self.onboard()
        cookie = self.login()
        _old, sidecar = kill_mid_write(install.store_path)
        torn, hot = Path(install.store_path).read_bytes(), sidecar.read_bytes()
        status, _found, body = self.browser('POST', '/api/overview/reconcile', cookie=cookie, body={})
        self.assertEqual((status, body['code'], body['paths']), (409, 'hot_journal', [str(sidecar)]))
        self.assertIn('-journal', body['error'])
        # The dashboard's gate drops every refresh asked before this refusal (overview-refresh.test.mjs).
        self.assertEqual((Path(install.store_path).read_bytes(), sidecar.read_bytes()), (torn, hot))


class PreparingWorktreeViews(AlertMixin, FixtureCase):
    def setUp(self):
        super().setUp()
        self.project, self.install = self.onboard('views', 'e' * 32)
        self.install.settle()
        self.linked = self.project.linked_worktree('side', 'side')
        result = registry.reconcile(seconds=60.0)
        self.assertEqual(result['status'], 'ok', result)
        self.linked_id = target_id(self.install.install_id, str(self.linked.root), 'worktree')

    def recall_at_linked(self):
        """One in-process prompt recall from the linked worktree: the hook's own event row."""
        from memvane.host.api import serve_selected
        from memvane.journal.api import select_route
        decision = select_route(str(self.linked.root), action='recall')
        self.assertEqual(decision.get('state'), 'worktree', decision)
        serve_selected('recall', 'claude', decision, {
            'session_id': 'fixture-session-alerts', 'cwd': str(self.linked.root),
            'hook_event_name': 'UserPromptSubmit', 'prompt': 'alpha notes'})

    def state(self):
        return view_probe.worktree_view_state(self.linked.root, self.install.install_id,
                                              host_root=lifecycle.bundle_root(), store_path=str(self.install.store_path),
                                              deadline=time.monotonic() + 10)

    def node(self, view):
        group, = [group for group in view['projects'] if group['installId'] == self.install.install_id]
        found = {node['targetId']: node for node in group['worktrees']}
        return found[self.linked_id]

    def view_codes(self, view):
        return sorted(alert['code'] for alert in view['alerts'] if alert['code'].startswith('view_'))

    def test_only_a_view_preparing_at_the_last_rescan_is_named_and_it_clears_on_the_next(self):
        self.recall_at_linked()
        events = [row for row in self.install.events() if row.get('event') == 'recall']
        self.assertEqual(events[-1].get('reason'), 'view_preparing', events[-1])
        before = tree_digest(self.install.state)
        self.assertEqual(self.state(), 'preparing')
        self.assertEqual(tree_digest(self.install.state), before)

        service = self.service()
        view = service.overview()
        # Nothing checked yet: one install line with the recall count, the node itself stays ready.
        self.assertEqual(self.view_codes(view), ['view_preparing_unchecked'])
        self.assertIn('recall 1회', self.codes(view)['view_preparing_unchecked']['message'])
        self.assertEqual(self.node(view)['viewState'], 'ready')

        view = service.check()
        self.assertEqual(self.view_codes(view), ['view_preparing'])
        alert = self.codes(view)['view_preparing']
        self.assertEqual(alert['scope'], {'kind': 'target', 'targetId': self.linked_id})
        self.assertIn(str(self.linked.root), alert['message'])
        self.assertEqual(self.node(view)['viewState'], 'view_preparing')
        self.assertEqual(self.view_codes(service.overview()), ['view_preparing'])  # the result stands

        self.install.run_sync()
        self.assertEqual(self.state(), 'ready')
        view = service.check()
        self.assertEqual((self.view_codes(view), self.node(view)['viewState']), ([], 'ready'))
        self.clock.now += VIEW_STATE_TTL_SECONDS
        self.assertEqual(self.view_codes(service.overview()), ['view_preparing_unchecked'])

    def test_a_hot_store_journal_is_left_for_its_owner(self):
        self.recall_at_linked()
        _before, sidecar = kill_mid_write(self.install.store_path)
        torn, hot = Path(self.install.store_path).read_bytes(), sidecar.read_bytes()
        self.assertIsNone(self.state())
        self.assertEqual((Path(self.install.store_path).read_bytes(), sidecar.read_bytes()), (torn, hot))

    def test_reads_and_installs_without_a_preparing_recall_probe_nothing(self):
        calls = []
        service = self.service(probe=lambda *args, **kwargs: calls.append(args) or 'preparing')
        service.overview()
        service.check()
        self.assertEqual(calls, [])
        self.recall_at_linked()
        service.overview()
        self.assertEqual(calls, [])
        service.check()
        self.assertEqual(len(calls), 1)


class ViewProbeOrder(AlertMixin, FixtureCase):
    """Only which targets are probed is under test: the probe records them and answers from a table."""

    def setUp(self):
        super().setUp()
        self.calls, self.answers = [], {}
        self.service_ = self.service(probe=self.answer)
        self.targets = [(f't{n:02d}', 'i' * 32, f'/w/{n}', '/store') for n in range(VIEW_PROBE_LIMIT + 4)]

    def answer(self, target_root, _install_id, **_kwargs):
        target = 't%02d' % int(target_root.rsplit('/', 1)[1])
        self.calls.append(target)
        return self.answers.get(target, 'ready')

    def check(self, targets=None):
        self.calls = []
        self.service_._probe_pass(self.targets if targets is None else targets)
        return self.calls

    def test_more_targets_than_the_limit_continue_on_the_next_rescan(self):
        names = [item[0] for item in self.targets]
        self.assertEqual(self.check(), names[:VIEW_PROBE_LIMIT])
        partial = self.service_.view_check()
        self.assertEqual(partial, {'total': len(names), 'known': VIEW_PROBE_LIMIT, 'unjudged': 0})
        alert, = overview_alerts.view_check_alerts(partial)
        self.assertEqual((alert['code'], alert['severity']), ('view_check_partial', 'info'))
        self.assertIn(f'{len(names)}개 중 {VIEW_PROBE_LIMIT}개의 상태를 확인', alert['message'])
        self.assertEqual(self.check(), names[VIEW_PROBE_LIMIT:] + names[:VIEW_PROBE_LIMIT - 4])
        self.assertEqual(set(self.service_.view_states()), set(names))
        # Every candidate now has a result: no partial notice although this pass probed 16.
        self.assertEqual(self.service_.view_check(), {'total': len(names), 'known': len(names), 'unjudged': 0})
        self.assertEqual(overview_alerts.view_check_alerts(self.service_.view_check()), [])

    def test_an_unjudged_probe_forgets_the_earlier_answer(self):
        self.answers['t00'] = 'preparing'
        self.check(self.targets[:2])
        self.assertEqual(self.service_.view_states()['t00'], 'preparing')
        self.answers['t00'] = None
        self.check(self.targets[:2])
        self.assertNotIn('t00', self.service_.view_states())
        self.assertEqual(self.service_.view_check(), {'total': 2, 'known': 1, 'unjudged': 1})
        alert, = overview_alerts.view_check_alerts(self.service_.view_check())
        self.assertIn('2개 중 1개의 상태를 확인했습니다. 이번 재스캔에서 1개는 판정하지 못했습니다.', alert['message'])

    def test_an_answer_past_the_ttl_is_not_counted_at_the_next_rescan(self):
        names = [item[0] for item in self.targets]
        self.check()
        self.clock.now += VIEW_STATE_TTL_SECONDS + 1
        self.assertEqual(self.check(), names[VIEW_PROBE_LIMIT:] + names[:VIEW_PROBE_LIMIT - 4])
        # The four probed only at the first rescan have expired: they are neither shown nor counted.
        self.assertEqual(set(self.service_.view_states()), set(names) - set(names[VIEW_PROBE_LIMIT - 4:VIEW_PROBE_LIMIT]))
        self.assertEqual(self.service_.view_check(), {'total': len(names), 'known': VIEW_PROBE_LIMIT, 'unjudged': 0})
        notice = self.codes(self.service_.overview())['view_check_partial']
        self.assertIn(f'{len(names)}개 중 {VIEW_PROBE_LIMIT}개의 상태를 확인', notice['message'])

    def test_a_read_after_answers_expire_counts_only_the_standing_ones(self):
        names = [item[0] for item in self.targets]
        self.check()
        self.clock.now += VIEW_STATE_TTL_SECONDS - 10
        self.check()
        self.assertEqual(self.service_.view_check(), {'total': len(names), 'known': len(names), 'unjudged': 0})
        self.assertNotIn('view_check_partial', self.codes(self.service_.overview()))
        self.clock.now += 11  # the first rescan's answers for the four expire; the second's stand
        view = self.service_.overview()
        self.assertEqual(self.service_.view_check(), {'total': len(names), 'known': VIEW_PROBE_LIMIT, 'unjudged': 0})
        self.assertIn(f'{len(names)}개 중 {VIEW_PROBE_LIMIT}개의 상태를 확인', self.codes(view)['view_check_partial']['message'])

    def test_targets_that_leave_the_candidates_are_dropped(self):
        self.check(self.targets[:3])
        self.assertEqual(len(self.service_.view_states()), 3)
        self.check(self.targets[:1])
        self.assertEqual(set(self.service_.view_states()), {'t00'})
        self.check([])
        self.assertEqual((self.service_.view_states(), self.service_.view_check()),
                         ({}, {'total': 0, 'known': 0, 'unjudged': 0}))
