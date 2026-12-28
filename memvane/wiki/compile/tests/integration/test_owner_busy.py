"""A deferred compile owner retains work and exposes bounded reasons."""
from contextlib import redirect_stdout
import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.runtime import api as runtime
from memvane.wiki.compile import ledger_upgrade, selected_execution as execution, wiki_compile_worker as worker
from memvane.wiki.intake import api as intake
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.queue_files import pending_text, replace_queue
from tests.support.wiki_handoff import claimed_jobs
from tests.support.install_builder import build_install
from tests.support.project import make_project


class OwnerBusy(FixtureCase):
    def setUp(self):
        super().setUp()
        self.root = make_project(self.home, git=False).root
        (self.root / '.memvane/compile').mkdir()
        self.bound = ({'projectRoot': str(self.root)}, {})

    def test_wake_entry_reports_real_owner_contention(self):
        project = make_project(self.home, name='selected', dirname='selected')
        project.git('add', '--', '.memvane/settings.json')
        project.git('commit', '-qm', 'fixture')
        install = build_install(self, project)
        entry = Path(__file__).resolve().parents[5] / 'entry/run.py'
        with runtime.sync_owner(install.store_path) as owner:
            self.assertIsNotNone(owner)
            child = subprocess.run([sys.executable, '-B', str(entry), 'wake', 'laya-compile',
                                    str(project.root)], capture_output=True, text=True, timeout=90)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(json.loads(child.stdout), {'state': 'deferred', 'reason': 'owner_busy'})

    def test_worker_main_reports_owner_busy(self):
        output = io.StringIO()
        with patch.object(sys, 'argv', ['worker', '--cwd', str(self.root), '--json']), \
             patch.object(workspace, 'selected', side_effect=ResourceDeferred('owner_busy')), \
             redirect_stdout(output):
            self.assertEqual(worker.main(), 0)
        self.assertEqual(json.loads(output.getvalue()), {'state': 'deferred', 'reason': 'owner_busy'})

    def test_wake_entry_reports_real_compile_run_lock_contention(self):
        project = make_project(self.home, name='selected', dirname='selected')
        project.git('add', '--', '.memvane/settings.json')
        project.git('commit', '-qm', 'fixture')
        build_install(self, project)
        entry = Path(__file__).resolve().parents[5] / 'entry/run.py'
        held = workspace.try_compile_run_lock(project.root)
        self.assertIsNotNone(held)
        try:
            child = subprocess.run([sys.executable, '-B', str(entry), 'wake', 'laya-compile',
                                    str(project.root)], capture_output=True, text=True, timeout=90)
        finally:
            os.close(held)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(json.loads(child.stdout), {
            'state': 'deferred', 'reason': 'owner_busy',
            'compilePass': {'processed': 0, 'hold': 'worker_busy'},
        })

    def test_post_lock_proof_deferral_is_not_swallowed(self):
        output = io.StringIO()
        with patch.object(sys, 'argv', ['worker', '--cwd', str(self.root), '--json']), \
             patch.object(workspace, 'selected', side_effect=[self.bound, ResourceDeferred('owner_busy')]), \
             redirect_stdout(output):
            self.assertEqual(worker.main(), 0)
        self.assertEqual(json.loads(output.getvalue()), {'state': 'deferred', 'reason': 'owner_busy'})

    def test_parent_accepts_only_bounded_worker_deferrals(self):
        for reason in ('owner_busy', 'untrusted', ['owner_busy'], None):
            child = SimpleNamespace(returncode=0, stdout=json.dumps({'state': 'deferred',
                                     'reason': reason, 'processed': 0}), stderr='')
            with self.subTest(reason=reason), patch.object(execution, 'selected', return_value=self.bound), \
                 patch.object(execution, 'recheck'), patch.object(workspace, 'claim_lifecycle', return_value=None), \
                 patch.object(execution.subprocess, 'run', return_value=child):
                result = execution.run(self.root)
            expected = reason if reason == 'owner_busy' else 'compile_worker_result_invalid'
            self.assertEqual(result, {'state': 'deferred', 'reason': expected})

    def test_worker_error_and_unknown_deferral_do_not_disclose_details(self):
        for stderr, expected in (('ValueError: /private/sensitive', 'worker_value_error'),
                                 ('RuntimeError: secret-token', 'worker_runtime_error')):
            child = SimpleNamespace(returncode=1, stdout='', stderr=stderr)
            with self.subTest(stderr=stderr), patch.object(execution, 'selected', return_value=self.bound), \
                 patch.object(execution, 'recheck'), patch.object(workspace, 'claim_lifecycle', return_value=None), \
                 patch.object(execution.subprocess, 'run', return_value=child):
                result = execution.run(self.root)
            self.assertEqual(result, {'state': 'deferred', 'reason': 'compile_worker_failed', 'detail': expected})
        with patch.object(execution, '_run', side_effect=ResourceDeferred('/private/secret')):
            self.assertEqual(execution.run(self.root), {'state': 'deferred', 'reason': 'resource_deferred'})

    def test_claimed_job_is_requeued_when_owner_becomes_busy(self):
        queue = workspace.safe_queue_path(self.root)
        replace_queue(queue, [{'sourcePath': 'synthetic.md'}])
        before = pending_text(queue)
        with patch.object(worker, 'recover_pending_refreshes'), patch.object(intake, 'reconcile_discards'), \
             patch.object(worker, 'dedup_jobs', side_effect=lambda rows, **kwargs: (rows, [])), \
             patch.object(worker, 'batch_ready', return_value=True), \
             patch.object(worker, 'process_job', side_effect=ResourceDeferred('owner_busy')):
            with self.assertRaisesRegex(ResourceDeferred, '^owner_busy$'):
                worker._main_locked(SimpleNamespace(json=True, flush_all=True), self.root, {}, {}, queue, None)
        self.assertEqual(pending_text(queue), before)
        self.assertEqual(claimed_jobs(queue), [])

    def busy_report(self):
        output = io.StringIO()
        with redirect_stdout(output):
            worker._print_busy_report(self.root)
        return json.loads(output.getvalue())

    def test_x01_a_busy_report_survives_an_unreadable_ledger(self):
        retry = {'processed': 0, 'remaining': 0, 'busy': True, 'wakeAfterSeconds': worker.RUN_LOCK_BUSY_RETRY_SECS}
        with patch.object(worker, '_unsettled_refreshes', side_effect=sqlite3.OperationalError('locked')):
            self.assertEqual(self.busy_report(), retry)
        database = pipeline.pipeline_db_path(self.root)
        database.write_bytes(b'not a database' * 512)
        before = database.read_bytes()
        self.assertEqual(self.busy_report(), retry)
        self.assertEqual(database.read_bytes(), before)

    def test_x02_x03_x04_one_failed_step_leaves_the_others_and_one_event(self):
        steps = ('run', 'recover', 'settle')
        for failing in steps:
            calls = []

            def step(name, answer=None):
                def run(*_args, **_kwargs):
                    calls.append(name)
                    if name == failing:
                        raise sqlite3.OperationalError('locked')
                    return answer
                return run

            reviewed = {'processed': 2, 'remaining': 0, 'reviewRecoveryPending': True}
            with self.subTest(failing=failing), \
                    patch.object(worker.wiki_verify, 'run', step('run', reviewed)), \
                    patch.object(ledger_upgrade, 'queue_recovered_reviews', step('recover')), \
                    patch.object(worker.supersession, 'settle', step('settle')), \
                    patch.object(diagnostics, 'emit') as emit:
                report = worker._run_verify_pass(self.root, {}, {})
                self.assertEqual(calls, ['run', 'settle'] if failing == 'run' else list(steps))
                self.assertEqual([(call.args[0], call.kwargs['reason']) for call in emit.call_args_list],
                                 [('compile.verify_pass', 'OperationalError')])
                self.assertEqual((report.get('processed'), report.get('remaining')),
                                 {'run': (None, None), 'recover': (2, 1), 'settle': (2, 0)}[failing])
