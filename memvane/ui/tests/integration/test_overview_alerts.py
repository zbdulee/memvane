"""Overview alerts in words: resource deferrals, the automatic registry rescan and preparing worktree views.

Event rows are written by ``diagnostics.api.emit`` (the hook writer) or by a
real recall; registry rows and scan marks by ``registry.api.after_setup`` and
``registry.api.reconcile``; worktree views by a real sync pass. The only
substitutes are a registry reconcile that reports itself unavailable or does
no work (the failure paths), and the background thread starter, which the
tests hold and run by hand so that counts, not wall time, decide.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import time
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.registry import api as registry
from memvane.ui import background, lifecycle, read_adapters, server, view_probe
from memvane.ui.types import (REGISTRY_RESCAN_MIN_SECONDS, REGISTRY_RESCAN_STALL_PASSES, RESOURCE_DEFERRED_BURST,
                              VIEW_PROBE_MIN_SECONDS, target_id)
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

    def app(self):
        self.clock, self.held = Clock(), Held()
        return server.UiApp(home=self.home, clock=self.clock, spawn=self.held)

    def test_a_stale_snapshot_raises_no_alert_and_starts_one_background_rescan(self):
        app = self.app()
        view = app.overview()
        self.assertEqual(view['snapshot']['state'], 'stale')
        self.assertEqual([alert['code'] for alert in view['alerts'] if alert['code'].startswith('registry_')], [])
        self.assertEqual((app.overview_service.registry_rescan.refresher.runs, len(self.held.pending)), (1, 1))
        # A second request while that pass runs starts nothing.
        app.overview()
        self.assertEqual((app.overview_service.registry_rescan.refresher.runs, len(self.held.pending)), (1, 1))
        self.assertEqual(self.held.run_all(), 1)
        self.assertIsNone(app.overview_service.registry_rescan.failure())
        view = app.overview()
        self.assertEqual(view['snapshot']['state'], 'complete')
        self.assertIsNotNone(view['snapshot']['lastReconcileAt'])
        self.assertEqual(app.overview_service.registry_rescan.refresher.runs, 1)

    def test_a_stale_snapshot_inside_the_interval_is_not_rescanned_again(self):
        app = self.app()
        with patch('memvane.registry.api.reconcile', return_value={'status': 'ok', 'complete': True}) as reconcile:
            app.overview()
            self.held.run_all()
            self.clock.now += REGISTRY_RESCAN_MIN_SECONDS - 1
            app.overview()
            self.assertEqual((reconcile.call_count, len(self.held.pending)), (1, 0))
            self.clock.now += 1
            app.overview()
            self.assertEqual(self.held.run_all(), 1)
            self.assertEqual(reconcile.call_count, 2)

    def test_a_failed_rescan_is_a_warning_until_a_pass_succeeds(self):
        app = self.app()
        failed = {'status': 'unavailable', 'reason': 'registry_busy', 'checked': 0, 'raced': 0, 'backfilled': 0,
                  'complete': False}
        with patch('memvane.registry.api.reconcile', return_value=failed):
            app.overview()
            self.held.run_all()
        view = app.overview()
        alert = self.codes(view)['registry_rescan_failed']
        self.assertEqual((alert['severity'], alert['scope']), ('warn', {'kind': 'global'}))
        self.assertIn('registry_busy', alert['message'])
        self.clock.now += REGISTRY_RESCAN_MIN_SECONDS
        app.overview()
        self.held.run_all()
        view = app.overview()
        self.assertNotIn('registry_rescan_failed', self.codes(view))
        self.assertEqual(view['snapshot']['state'], 'complete')

    def test_passes_that_never_refresh_the_snapshot_report_a_stalled_scan(self):
        app = self.app()
        with patch('memvane.registry.api.reconcile', return_value={'status': 'ok', 'complete': True}):
            for _ in range(REGISTRY_RESCAN_STALL_PASSES - 1):
                app.overview()
                self.assertEqual(self.held.run_all(), 1)
                self.clock.now += REGISTRY_RESCAN_MIN_SECONDS
            self.assertNotIn('registry_rescan_failed', self.codes(app.overview()))
            self.held.run_all()
        alert = self.codes(app.overview())['registry_rescan_failed']
        self.assertIn('registry_scan_stalled', alert['message'])

    def test_a_manual_rescan_still_refreshes_in_the_request(self):
        app = self.app()
        view = app.overview(reconcile=True)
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
                                              host_root=lifecycle.bundle_root(), deadline=time.monotonic() + 10)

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
        read_adapters.overview(home=self.home, view_states=probe.states(), probe=probe.request)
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
