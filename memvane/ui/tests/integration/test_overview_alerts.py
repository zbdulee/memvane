"""Overview alerts in words: resource deferrals, the automatic registry rescan and preparing worktree views.

Event rows are written by ``diagnostics.api.emit`` (the hook writer) or by a
real recall; registry rows and scan marks by ``registry.api.after_setup`` and
``registry.api.reconcile``; worktree views by a real sync pass. The only
substitutes are a registry reconcile that reports itself unavailable or does
no work (the failure paths), a probe function where only the order of the
probed targets is under test, and the background thread starter, which the
tests hold and run by hand so that counts, not wall time, decide.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import threading
import time
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.registry import api as registry
from memvane.ui import background, lifecycle, read_adapters, server, view_probe
from memvane.ui.types import (REGISTRY_RESCAN_MIN_SECONDS, REGISTRY_RESCAN_STALL_PASSES, RESOURCE_DEFERRED_BURST,
                              VIEW_PROBE_LIMIT, VIEW_PROBE_MIN_SECONDS, VIEW_STATE_TTL_SECONDS, target_id)
from tests.support.case import FixtureCase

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


class Held:
    """A thread starter that keeps the work until the test runs it."""

    def __init__(self):
        self.pending = []

    def __call__(self, run):
        self.pending.append(run)

    def run_all(self):
        pending, self.pending = self.pending, []
        for run in pending:
            run()
        return len(pending)


class AlertCase(FixtureCase):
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


class ResourceDeferralAlerts(AlertCase):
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


class RegistryRescan(AlertCase):
    def setUp(self):
        super().setUp()
        self.onboard()
        self.make_stale()

    def make_stale(self):
        # The registry's own pass, run with a clock three rescan periods back: its scan mark is old.
        result = registry.reconcile(now=time.time() - 3 * RESCAN_SECONDS, seconds=60.0)
        self.assertEqual(result['status'], 'ok', result)
        self.assertTrue(registry.snapshot(home=self.home, reconcile=False)['stale'])

    def app(self, *, installed=True, read_only=False):
        self.clock, self.held = Clock(), Held()
        app = server.UiApp(home=self.home, clock=self.clock, spawn=self.held, read_only=read_only)
        patcher = patch.object(app, 'installed', return_value=installed)
        patcher.start()
        self.addCleanup(patcher.stop)
        return app

    def test_a_stale_snapshot_raises_no_alert_and_starts_one_background_rescan(self):
        app = self.app()
        view = app.overview_service.overview()
        self.assertEqual(view['snapshot']['state'], 'stale')
        self.assertEqual([alert['code'] for alert in view['alerts'] if alert['code'].startswith('registry_')], [])
        self.assertEqual((app.overview_service.registry_rescan.refresher.runs, len(self.held.pending)), (1, 1))
        # A second request while that pass runs starts nothing.
        app.overview_service.overview()
        self.assertEqual((app.overview_service.registry_rescan.refresher.runs, len(self.held.pending)), (1, 1))
        self.assertEqual(self.held.run_all(), 1)
        self.assertIsNone(app.overview_service.registry_rescan.failure())
        view = app.overview_service.overview()
        self.assertEqual(view['snapshot']['state'], 'complete')
        self.assertIsNotNone(view['snapshot']['lastReconcileAt'])
        self.assertEqual(app.overview_service.registry_rescan.refresher.runs, 1)

    def test_a_stale_snapshot_inside_the_interval_is_not_rescanned_again(self):
        app = self.app()
        with patch('memvane.registry.api.reconcile', return_value={'status': 'ok', 'complete': True}) as reconcile:
            app.overview_service.overview()
            self.held.run_all()
            self.clock.now += REGISTRY_RESCAN_MIN_SECONDS - 1
            app.overview_service.overview()
            self.assertEqual((reconcile.call_count, len(self.held.pending)), (1, 0))
            self.clock.now += 1
            app.overview_service.overview()
            self.assertEqual(self.held.run_all(), 1)
            self.assertEqual(reconcile.call_count, 2)

    def test_a_failed_rescan_is_a_warning_until_a_pass_succeeds(self):
        app = self.app()
        failed = {'status': 'unavailable', 'reason': 'registry_busy', 'checked': 0, 'raced': 0, 'backfilled': 0,
                  'complete': False}
        with patch('memvane.registry.api.reconcile', return_value=failed):
            app.overview_service.overview()
            self.held.run_all()
        view = app.overview_service.overview()
        alert = self.codes(view)['registry_rescan_failed']
        self.assertEqual((alert['severity'], alert['scope']), ('warn', {'kind': 'global'}))
        self.assertIn('registry_busy', alert['message'])
        self.clock.now += REGISTRY_RESCAN_MIN_SECONDS
        app.overview_service.overview()
        self.held.run_all()
        view = app.overview_service.overview()
        self.assertNotIn('registry_rescan_failed', self.codes(view))
        self.assertEqual(view['snapshot']['state'], 'complete')

    def test_a_still_stale_snapshot_is_rescanned_by_tick_alone_until_it_stalls(self):
        service = self.app().overview_service
        with patch('memvane.registry.api.reconcile', return_value={'status': 'ok', 'complete': True}) as reconcile:
            service.overview()
            # The first pass records the scan marks; each later pass that leaves them unchanged counts.
            for _ in range(REGISTRY_RESCAN_STALL_PASSES):
                self.assertEqual(self.held.run_all(), 1)
                self.assertIsNone(service.registry_rescan.failure())
                self.assertFalse(service.tick() or self.held.pending)  # inside the interval
                self.clock.now += REGISTRY_RESCAN_MIN_SECONDS
                service.tick()  # no request: the pass kept itself
            self.assertEqual(self.held.run_all(), 1)
            self.assertEqual(reconcile.call_count, REGISTRY_RESCAN_STALL_PASSES + 1)
        alert = self.codes(service.overview())['registry_rescan_failed']
        self.assertIn('registry_scan_stalled', alert['message'])

    def test_read_only_and_a_dev_checkout_never_rescan_by_themselves(self):
        for app in (self.app(installed=False), self.app(read_only=True)):
            service = app.overview_service
            view = service.overview()
            self.assertEqual((view['snapshot']['state'], view['snapshot']['autoRescan']), ('stale', False))
            service.tick()
            self.assertEqual((service.registry_rescan.refresher.runs, len(self.held.pending)), (0, 0))
            self.assertEqual([a['code'] for a in view['alerts'] if a['code'].startswith('registry_')], [])
        # The explicit rescan is the user's action and still runs.
        self.assertEqual(app.overview_service.overview(reconcile=True)['snapshot']['state'], 'complete')

    def test_a_thread_that_cannot_start_is_a_failure_and_is_retried(self):
        app = self.app()

        def refuse(_run):
            raise RuntimeError('can\'t start new thread')

        app.overview_service.registry_rescan.refresher._spawn = refuse
        app.overview_service.overview()
        alert = self.codes(app.overview_service.overview())['registry_rescan_failed']
        self.assertIn('spawn_failed:RuntimeError', alert['message'])
        app.overview_service.registry_rescan.refresher._spawn = self.held
        self.clock.now += REGISTRY_RESCAN_MIN_SECONDS
        app.overview_service.tick()
        self.assertEqual(self.held.run_all(), 1)
        view = app.overview_service.overview()
        self.assertEqual(view['snapshot']['state'], 'complete')
        self.assertNotIn('registry_rescan_failed', self.codes(view))

    def test_a_closed_service_starts_and_notifies_nothing(self):
        notified = []
        service = background.OverviewService(self.home, host_root=lifecycle.bundle_root(), clock=Clock(),
                                             spawn=Held(), notify=lambda: notified.append(1))
        held = service.registry_rescan.refresher._spawn
        service.overview()
        service.close()
        self.assertEqual(held.run_all(), 1)  # the pass already started still finishes
        self.assertEqual(notified, [])
        service.overview()
        service.tick()
        self.assertEqual((len(held.pending), service.registry_rescan.refresher.runs), (0, 1))

    def test_join_waits_for_a_running_pass(self):
        release, finished = threading.Event(), []
        refresher = background.Refresher(lambda: release.wait(30) and finished.append(1), min_seconds=0,
                                         on_done=lambda *_: finished.append('notified'))
        self.assertTrue(refresher.request())
        refresher.close()
        release.set()
        refresher.join(30)
        self.assertEqual((finished, refresher.state()['running']), ([1], False))

    def test_a_manual_rescan_still_refreshes_in_the_request(self):
        app = self.app()
        view = app.overview_service.overview(reconcile=True)
        self.assertEqual(view['snapshot']['state'], 'complete')
        self.assertEqual(app.overview_service.registry_rescan.refresher.runs, 0)


class PreparingWorktreeViews(AlertCase):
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

    def test_only_a_view_preparing_now_is_named_and_it_clears_once_published(self):
        self.recall_at_linked()
        events = [row for row in self.install.events() if row.get('event') == 'recall']
        self.assertEqual(events[-1].get('reason'), 'view_preparing', events[-1])
        before = tree_digest(self.install.state)
        self.assertEqual(self.state(), 'preparing')
        self.assertEqual(tree_digest(self.install.state), before)

        clock, held = Clock(), Held()
        probe = background.ViewProbe(host_root=lifecycle.bundle_root(), clock=clock, spawn=held)
        view = read_adapters.overview(home=self.home, view_states=probe.states(), probe=probe.request)
        # Nothing probed yet: no alert, and this request's candidates go to one background probe.
        self.assertNotIn('view_preparing', self.codes(view))
        self.assertEqual(self.node(view)['viewState'], 'ready')
        self.assertEqual(held.run_all(), 1)
        self.assertEqual(probe.states(), {self.linked_id: 'preparing'})
        view = read_adapters.overview(home=self.home, view_states=probe.states(), probe=probe.request)
        alert = self.codes(view)['view_preparing']
        self.assertEqual(alert['scope'], {'kind': 'target', 'targetId': self.linked_id})
        self.assertIn(str(self.linked.root), alert['message'])
        self.assertEqual(self.node(view)['viewState'], 'view_preparing')
        self.assertEqual(len(held.pending), 0)  # inside the probe interval

        self.install.run_sync()
        self.assertEqual(self.state(), 'ready')
        clock.now += VIEW_PROBE_MIN_SECONDS
        # A preparing view keeps its own next pass: the tick starts it without another request.
        self.assertTrue(probe.refresher.tick())
        self.assertEqual(held.run_all(), 1)
        self.assertEqual(probe.states(), {self.linked_id: 'ready'})
        view = read_adapters.overview(home=self.home, view_states=probe.states(), probe=probe.request)
        self.assertNotIn('view_preparing', self.codes(view))
        self.assertEqual(self.node(view)['viewState'], 'ready')

    def test_installs_without_a_preparing_recall_are_not_probed(self):
        calls = []
        probe = background.ViewProbe(host_root=lifecycle.bundle_root(), clock=Clock(), spawn=Held(),
                                     probe=lambda *args, **kwargs: calls.append(args) or 'preparing')
        read_adapters.overview(home=self.home, view_states=probe.states(), probe=probe.request)
        self.assertEqual((probe.refresher.runs, calls), (0, []))

    def test_a_hot_store_journal_is_left_for_its_owner(self):
        from tests.support.sqlite_hot_journal import kill_mid_write
        self.recall_at_linked()
        _before, sidecar = kill_mid_write(self.install.store_path)
        torn, hot = Path(self.install.store_path).read_bytes(), sidecar.read_bytes()
        self.assertIsNone(self.state())
        self.assertEqual((Path(self.install.store_path).read_bytes(), sidecar.read_bytes()), (torn, hot))


class ViewProbeOrder(FixtureCase):
    """Only the order of probed targets is under test: the probe records them and answers ready."""

    def setUp(self):
        super().setUp()
        self.calls, self.answers = [], {}
        self.clock, self.held = Clock(), Held()
        self.probe = background.ViewProbe(host_root='/host', clock=self.clock, spawn=self.held,
                                          probe=self.answer)
        self.targets = [(f't{n:02d}', 'i' * 32, f'/w/{n}', '/store') for n in range(VIEW_PROBE_LIMIT + 4)]

    def answer(self, target_root, _install_id, **_kwargs):
        target = 't%02d' % int(target_root.rsplit('/', 1)[1])
        self.calls.append(target)
        return self.answers.get(target, 'ready')

    def next_pass(self):
        self.calls = []
        self.clock.now += VIEW_PROBE_MIN_SECONDS
        self.probe.refresher.tick()
        self.assertEqual(self.held.run_all(), 1)
        return self.calls

    def test_more_targets_than_the_limit_rotate_without_new_requests(self):
        self.probe.request(self.targets)
        self.assertEqual(self.held.run_all(), 1)
        names = [item[0] for item in self.targets]
        self.assertEqual(self.calls, names[:VIEW_PROBE_LIMIT])
        self.assertEqual(self.next_pass(), names[VIEW_PROBE_LIMIT:] + names[:VIEW_PROBE_LIMIT - 4])
        self.assertEqual(set(self.probe.states()), set(names))

    def test_a_preparing_view_is_checked_first_and_dropped_once_stale(self):
        self.answers['t19'] = 'preparing'
        self.probe.request(self.targets)
        self.held.run_all()
        self.assertNotIn('t19', self.probe.states())  # past the limit this pass
        self.next_pass()
        self.assertEqual(self.probe.states()['t19'], 'preparing')
        self.answers['t19'] = None  # unjudged: the earlier result stands until it is too old
        self.assertEqual(self.next_pass()[0], 't19')
        self.assertEqual(self.probe.states()['t19'], 'preparing')
        self.clock.now += VIEW_STATE_TTL_SECONDS
        self.next_pass()
        self.assertNotIn('t19', self.probe.states())

    def test_no_candidates_forget_every_result(self):
        self.probe.request(self.targets[:2])
        self.held.run_all()
        self.assertEqual(len(self.probe.states()), 2)
        self.assertFalse(self.probe.request([]))
        self.assertEqual((self.probe.states(), self.held.pending), ({}, []))
