"""Regression tests for durable lifecycle request execution, resident wake restart recovery, and backoff."""
from __future__ import annotations

import fcntl
import hashlib
import os
from unittest import mock

from memvane.host import api as host
from memvane.runtime import api as runtime
from memvane.runtime.types import DispatchFailure
from memvane.wiki.compile import selected_execution
from memvane.wiki.lifecycle import api as lifecycle
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project

AUTO_MARKER = '<!-- qmd:auto:start id="main" sourceHash="abc123" -->\nFact.\n<!-- qmd:auto:end -->\n'


class LifecycleRestartRecovery(FixtureCase):
    def _setup_selected_project(self, name: str, *, card_count: int = 1):
        project = make_project(self.home, name=name, dirname=name, git=True)
        root = project.root.resolve()
        cards = []
        sources = []
        from memvane.wiki.card import api as wiki_card
        for idx in range(card_count):
            src = project.write_note(f'docs/gone-{idx}.md', f'source {idx}\n')
            rev_lines = ''.join('  - ' + line + '\n'
                                for line in wiki_card.dump_source_revisions([project.revision(src)]))
            text = (
                f'---\ntitle: "Gone {idx}"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
                f'triggers:\n  - post_tool_source\nsourceRevisions:\n{rev_lines}---\n{AUTO_MARKER}'
            )
            card = project.publish_card_text(f'concepts/gone-{idx}.md', text)
            sources.append(src)
            cards.append(card)
        topics = (
            ('alpha-network', 'TCP socket timeouts and retry backoff policies.'),
            ('beta-storage', 'SQLite WAL checkpointing and page cache sizing.'),
            ('gamma-parser', 'Markdown frontmatter parsing and delimiter escaping.'),
            ('delta-metrics', 'Prometheus histogram buckets and scrape intervals.'),
        )
        for idx in range(max(4, card_count * 4)):
            slug, summary = topics[idx % len(topics)]
            live = project.write_note(f'docs/live-{idx:02d}-{slug}.md', f'{summary} variant {idx}\n')
            body = f'<!-- qmd:auto:start id="main" sourceHash="live{idx:02d}" -->\n{summary} ({idx})\n<!-- qmd:auto:end -->\n'
            project.publish_card(
                f'concepts/live-{idx:02d}-{slug}.md', title=f'Live {idx} {slug}', body=body,
                sources=(live,), status='verified', created_by='qmd-auto-context',
            )
        project.commit('initial cards')
        for src in sources:
            src.unlink()
        project.commit('delete sources')
        install = build_install(self, project, install_id=hashlib.sha256(name.encode()).hexdigest()[:32])
        return project, root, install, cards

    def _env(self, label: str) -> dict:
        return {
            'QMD_SYNC_STATE_DIR': str(self.home / f'scan-{label}'),
            'QMD_WIKI_LIFECYCLE_LOG': str(self.home / f'lifecycle-{label}.log'),
        }

    def test_claim_crash_before_census_recovers_via_resident_wake_without_user_trigger(self):
        project, root, install, cards = self._setup_selected_project('crash-resident')
        env = self._env('crash-resident')
        source = root / '.memvane/compile/source-queue.jsonl'
        verify = root / '.memvane/compile/verify-queue.jsonl'

        with mock.patch.dict(os.environ, env):
            queue = runtime.wake_queue()

            def fixture_request(kind, target='', *, start=True, pull_due=False, delay=0):
                offered = (queue.offer(kind, target, pull_due=pull_due) if pull_due
                           else queue.offer(kind, target, delay=delay) if delay else queue.offer(kind, target))
                return {'status': 'queued' if offered == 'queued' else offered}

            # External automatic entry: SessionStart hook records durable lifecycle request + wakes.
            payload = {'hook_event_name': 'SessionStart', 'cwd': str(root), 'session_id': 'auto-entry'}
            with mock.patch.object(runtime, 'hook_wake', return_value=None), \
                    mock.patch.object(runtime, 'request', side_effect=fixture_request):
                host.serve_selected('update-queued', 'claude', install.select(), payload)

            compile_rows = [row for row in queue.pending() if row['kind'] == 'laya-compile']
            self.assertEqual(len(compile_rows), 1)
            self.assertTrue(workspace.claim_lifecycle(root, pending=True))

            # Pass 1: claim succeeds, then census entry raises OSError (exact red repro).
            bound = workspace.selected(root)
            calls = []

            def execute_wake(row):
                if row['kind'] != 'laya-compile':
                    return True
                calls.append(row['revision'])
                res = selected_execution.run(root)
                if res['state'] == 'drained':
                    return True
                detail = f"deferred:{res['state']}:{res.get('reason') or 'unlabeled'}"
                failure = DispatchFailure('target_deferred', detail=detail)
                if 'backlog' in res:
                    failure.backlog = res['backlog']
                raise failure

            def run_worker_drain():
                timer_fd = os.open(queue.root / 'runtime-timer.lock',
                                   os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                try:
                    fcntl.flock(timer_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    worker_fd = os.open(queue.root / 'runtime-worker.lock',
                                        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                    fcntl.flock(worker_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    rc = runtime.runtime_main(['worker', str(worker_fd)], execute=execute_wake)
                    self.assertEqual(rc, 0)
                finally:
                    os.close(timer_fd)

            with mock.patch.object(lifecycle, 'run_lifecycle',
                                   side_effect=OSError('simulated stop before census')):
                run_worker_drain()

            # Request was NOT lost: still pending, idle is False, wake row retained with backoff!
            self.assertTrue(workspace.claim_lifecycle(root, pending=True))
            self.assertIs(selected_execution._idle_locked(root, source, verify, bound), False)
            after_crash = [row for row in queue.pending() if row['kind'] == 'laya-compile']
            self.assertEqual(len(after_crash), 1)
            self.assertEqual(after_crash[0]['attempts'], 1)
            self.assertTrue(cards[0].exists())

            # Pass 2: resident timer/restart pulls due wake automatically (ZERO new user trigger).
            self.assertEqual(queue.offer('laya-compile', str(root), pull_due=True), 'queued')
            with mock.patch.object(workspace, 'request_sync', return_value=True), \
                    mock.patch.object(runtime, 'request', side_effect=fixture_request):
                run_worker_drain()

            # Request completed & ACKed, card retired, wake ACKed, ZERO further wakes.
            self.assertFalse(cards[0].exists())
            self.assertFalse(workspace.claim_lifecycle(root, pending=True))
            self.assertIsNone(workspace.claim_lifecycle(root))
            self.assertIs(selected_execution._idle_locked(root, source, verify, bound), True)
            self.assertEqual([row for row in queue.pending() if row['kind'] == 'laya-compile'], [])

    def test_progress_vs_non_progress_backoff_and_new_revision_during_execution(self):
        _, root, install, _ = self._setup_selected_project('progress-backoff', card_count=1)
        env = self._env('progress-backoff')
        source = root / '.memvane/compile/source-queue.jsonl'
        verify = root / '.memvane/compile/verify-queue.jsonl'

        with mock.patch.dict(os.environ, env), \
                mock.patch.object(runtime, 'request', return_value={'status': 'queued'}) as wake:
            # Coalesced repeated requests before claim offer only one wake.
            self.assertEqual(workspace.request_lifecycle(install.select(), 'session_start'), 'recorded')
            self.assertEqual(workspace.request_lifecycle(install.select(), 'source_edit'), 'coalesced')
            wake.assert_called_once()

            # 1. Incomplete with real progress -> compile_progress + decreasing backlog.
            with mock.patch.object(lifecycle, 'run_lifecycle', return_value={
                'state': 'ran', 'dedupEligible': False, 'incomplete': True,
                'incompleteReason': 'census_incomplete', 'progressed': True, 'remainingEstimate': 4,
            }):
                prog = selected_execution.run(root)
            self.assertEqual(prog['state'], 'pending')
            self.assertEqual(prog['reason'], 'compile_progress')
            self.assertEqual(prog['backlog'], 4)
            self.assertTrue(workspace.claim_lifecycle(root, pending=True))

            # 2. Incomplete WITHOUT progress (route unavailable) -> deferred (counted backoff, NOT compile_progress).
            with mock.patch.object(lifecycle, 'run_lifecycle', return_value={
                'state': 'deferred', 'reason': 'lifecycle_route_unavailable',
                'incomplete': True, 'progressed': False,
            }):
                stalled = selected_execution.run(root)
            self.assertEqual(stalled['state'], 'deferred')
            self.assertEqual(stalled['reason'], 'lifecycle_route_unavailable')
            self.assertTrue(workspace.claim_lifecycle(root, pending=True))

            # 3. New revision arriving WHILE executing survives pass-1 ACK and runs on pass 2.
            seen_runs = []

            def run_and_enqueue_revision(_project):
                seen_runs.append(len(seen_runs) + 1)
                if len(seen_runs) == 1:
                    self.assertEqual(workspace.request_lifecycle(install.select(), 'source_edit'), 'recorded')
                return {'state': 'ran', 'dedupEligible': False, 'incomplete': False,
                        'progressed': True, 'remainingEstimate': 0}

            with mock.patch.object(lifecycle, 'run_lifecycle', side_effect=run_and_enqueue_revision):
                pass1 = selected_execution.run(root)
                self.assertEqual(pass1['state'], 'pending')
                self.assertEqual(pass1['reason'], 'compile_progress')
                self.assertTrue(workspace.claim_lifecycle(root, pending=True))
                pass2 = selected_execution.run(root)
            self.assertEqual(pass2, {'state': 'drained', 'processed': 0})
            self.assertEqual(seen_runs, [1, 2])
            self.assertFalse(workspace.claim_lifecycle(root, pending=True))
            bound = workspace.selected(root)
            self.assertIs(selected_execution._idle_locked(root, source, verify, bound), True)
