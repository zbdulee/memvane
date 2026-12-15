"""Verify Selector admission through the durable product entry points."""

from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import project_scope
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.app import entry_commands
from memvane.runtime import api as runtime, runtime_work
from contextlib import ExitStack
import fcntl
import os
import pathlib
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch


class GlobalApplyRecovery(GlobalWakeFixture):
    def test_global_recovery_starts_on_next_supported_lifecycle(self):
        job = self.release_job(self.now-11000, ('resource', 'learning_deferred_resource'))
        self.assertEqual((self.queue.pending(), len(self.train_calls)), ([], 0))
        with patch.dict(os.environ, {'QMD_SETUP_GUARD_FIXTURE': '0', 'QMD_SANDBOX': ''}), \
                patch.object(runtime_work, 'WakeQueue', return_value=self.queue), \
                patch.object(runtime_work.subprocess, 'Popen') as spawn:
            self.assertEqual(entry_commands.runtime_work_main(['wake']), 0)
        spawn.assert_called_once()
        self.assertIn('timer', spawn.call_args.args[0])
        self.assertEqual((self.queue.pending(), len(self.train_calls)), ([], 0))
        with patch.object(runtime_work, '_uninstalled', return_value=False), \
                patch.object(runtime_work.BACKGROUND_BUNDLE, 'intact', return_value=True), \
                patch.object(runtime_work.BACKGROUND_BUNDLE, 'preferred_background', return_value=True):
            result = runtime_work.timer(self.queue, reconcile=recovery.reconcile_wake,
                wake_once=lambda _: self.dispatch(), wall=lambda: self.now, clock=lambda: self.tick, sleep=self.advance)
        self.assertEqual(result, 'empty')
        self.assertEqual((self.ledger(), len(self.train_calls), self.queue.pending()), ([(job, 'applied', 2, 0)], 1, []))

    def test_global_pending_job_reopens_after_device_number_changes(self):
        from memvane.learning.context_learning import global_selector as selector
        job = self.release_job(self.now-11000, ('resource', 'learning_deferred_resource'))
        self.assertTrue(self.timer_pass())
        queued, = self.queue.pending()
        path = self.queue.root/'runtime-worker.lock'
        old_fd = runtime.coordination_lock(path)
        old_stat = os.fstat(old_fd)
        with patch.object(runtime_work, 'WakeQueue', return_value=self.queue), \
                patch.object(os, 'fstat', return_value=SimpleNamespace(st_dev=old_stat.st_dev+1, st_ino=old_stat.st_ino)):
            with self.assertRaisesRegex(ValueError, 'runtime_lease_changed'):
                runtime_work.main(['worker', str(old_fd)], execute=lambda _: self.fail('stale owner dispatched'))
        os.close(old_fd)
        self.assertEqual(self.queue.pending(), [queued])
        # The next boot numbers every device anew: each fd and path observation reports the new st_dev.
        class Rebooted:
            def __init__(self, info):self._info = info
            def __getattr__(self, name):return getattr(self._info, name)
            st_dev = property(lambda self: self._info.st_dev + 7919)
        shifted = {name: getattr(os, name) for name in ('stat', 'fstat', 'lstat')}
        reboot = [patch.object(os, name, side_effect=lambda *a, _real=real, **k: Rebooted(_real(*a, **k)))
                  for name, real in shifted.items()]
        accessor = getattr(pathlib, '_NormalAccessor', None)
        if accessor is not None:
            # Python 3.9's Path.stat calls the os.stat its accessor bound at import.
            reboot += [patch.object(accessor, name, side_effect=lambda *a, _real=shifted[name], **k: Rebooted(_real(*a, **k)))
                       for name in ('stat', 'lstat')]
        def drain(queue, lease, *, execute, **_callbacks):
            return runtime_work.drain(queue, execute=execute, lease_fd=lease, ready=lambda: True,
                                      wall=lambda: self.now, clock=lambda: self.tick, max_runs=1)
        with ExitStack() as booted:
            for item in reboot:booted.enter_context(item)
            # The rebooted worker process captures its own bundle under the new numbering.
            booted.enter_context(patch.object(runtime_work, 'BACKGROUND_BUNDLE', runtime.background_bundle()))
            fd = runtime.coordination_lock(path)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertNotEqual(os.fstat(fd).st_dev, old_stat.st_dev)
            booted.enter_context(patch.object(runtime_work, 'WakeQueue', return_value=self.queue))
            booted.enter_context(patch.object(runtime_work, '_drain_and_rewake', side_effect=drain))
            booted.enter_context(patch.object(selector, 'run_cycle', side_effect=self.cycle))
            self.assertEqual(runtime_work.main(['worker', str(fd)], execute=selector.run_wake), 0)
        self.assertEqual((self.ledger(), len(self.train_calls), self.queue.pending()), ([(job, 'applied', 2, 0)], 1, []))

    def _inventory_deferral_around_apply(self, boundary):
        with self.assertRaises(Interrupted):
            self.cycle(fault=self._stop_at(boundary))
        intent = apply.read_journal(self.selector)
        pointer = apply.read_pointer(self.selector)
        self.assertEqual(self.offer(), 'queued')
        with patch.object(project_scope, 'require', side_effect=ResourceDeferred('learning_deferred_inference')):
            self.assertEqual(self.dispatch()['runs'], 1)
        wake, = self.queue.pending()
        self.assertEqual((wake['reason'], wake['attempts']), ('learning_deferred_inference', 0))
        self.assertEqual((apply.read_journal(self.selector), apply.read_pointer(self.selector)), (intent, pointer))
        self.assertEqual((len(self.train_calls), self.calls('SELECT count(*) FROM global_consumption')), (1, [(0,)]))
        self.advance(wake['due'] - self.now)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.train_calls), self.queue.pending()), (1, []))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
    def test_v1116_old_completed_receipt_wins_over_new_batch_after_crash(self):
        old = self.release_receipt()
        self.assertEqual(self.ledger(), [(old, 'queued', 1, 0)])
        self.assertTrue((self.selector/'cycles'/old/'train.json').is_file())
        self.add_gold()
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger(), len(self.train_calls)), ([(old, 'applied', 1, 0)], 0))
        self.assertEqual(apply.read_pointer(self.selector)['cycle_id'], old)
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
        waiting, = self.queue.pending()
        self.assertEqual(waiting['due'], self.now+rules.CHECK_INTERVAL_SECONDS)

    def test_v1116_global_activation_and_terminal_rows_do_not_retrain(self):
        blocked_at = self.now-11000
        job_id = self.release_job(blocked_at, *([('failure','trainer_failed')]*3))
        self.assertEqual(self.ledger(), [(job_id, 'blocked', 3, 3)])
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        # The 1.1.16 failure block rearms a day after its block, not at its 3-hour retry_at: a model-free wait.
        self.assertEqual((len(self.train_calls), self.queue.pending()), (0, []))
        saved = apply.read_schedule(self.selector)
        self.assertEqual((saved['reconcilePending'], saved['nextCheckAtEpoch']), (True, None))
        self.assertEqual(selector.inspect_global_selector()['currentJob']['resumeAt'],
                         rules.format_completed_at(blocked_at + rules.REARM_SECONDS))
        self.add_gold()
        applied = self.release_receipt(activate=True)
        self.assertNotEqual(applied, job_id)
        self.assertEqual(self.ledger(), [(job_id, 'blocked', 3, 3), (applied, 'applied', 1, 0)])
        self.assertEqual((apply.read_pointer(self.selector)['cycle_id'], apply.read_journal(self.selector)['phase']),
                         (applied, 'activated'))
        before = self.calls('SELECT evidence_key FROM global_consumption ORDER BY evidence_key')
        self.assertEqual(len(before), 2)
        # Its batch is consumed: the block owes nothing. The 1.1.16 activation's scan hint runs one
        # pass that trains nothing, and then the timer settles idle.
        self.assertTrue(self.timer_pass())
        self.assertEqual((self.dispatch_due(), self.train_calls, self.queue.pending()), (1, [], []))
        self.assertEqual((self.timer_pass(), self.queue.pending()), (False, []))
        self.assertEqual(apply.read_schedule(self.selector)['reconcilePending'], False)
        self.advance(2 * rules.REARM_SECONDS)
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.calls('SELECT evidence_key FROM global_consumption ORDER BY evidence_key'),
                          self.train_calls, self.ledger()[0], self.queue.pending()),
                         (before, [], (job_id, 'blocked', 3, 3), []))

    def test_global_timer_recovers_apply_journal_without_wake(self):
        with self.assertRaises(Interrupted):
            self.cycle(fault=self._stop_at('pointer_written'))
        row = apply.read_journal(self.selector)
        self.assertEqual(self.queue.pending(), [])
        self.assertEqual((row['phase'], len(self.train_calls)), ('prepared', 1))
        self.assertTrue(self.timer_pass())
        self.assertEqual(len(self.queue.pending()), 1)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((self.ledger(), self.calls('SELECT count(*) FROM global_consumption')),
                         ([(row['cycle_id'], 'applied', 1, 0)], [(1,)]))
        self.assertEqual((len(self.train_calls), self.queue.pending()), (1, []))

    def test_global_precommit_inventory_deferral_preserves_apply_intent(self):
        self._inventory_deferral_around_apply('intent')

    def test_global_postcommit_inventory_deferral_does_not_restore_incumbent(self):
        self._inventory_deferral_around_apply('pointer_written')

    def test_global_confirmed_contributor_revocation_can_finish(self):
        with self.assertRaises(Interrupted):self.cycle(fault=self._stop_at('pointer_written'))
        self.assertEqual(self.built.restore()['status'], 'released')
        self.assertEqual(self.offer(), 'queued')
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual(apply.read_journal(self.selector)['phase'], 'rejected')
        self.assertIsNone(apply.read_pointer(self.selector))
        self.assertEqual((len(self.train_calls), len(self.queue.pending())), (1, 0))
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(0,)])

    def test_global_same_bytes_completion_is_idempotent(self):
        self.assertEqual(self.cycle()['status'], 'applied')
        first = apply.read_pointer(self.selector)
        first_verify = list(self.verify_calls)
        self.advance(100)
        self.assertEqual(self.cycle()['status'], 'no_new_gold')
        self.assertEqual((len(self.train_calls), self.verify_calls), (1, first_verify))
        self.assertEqual(apply.read_pointer(self.selector), first)
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])

    def test_global_offer_error_retains_running_revision_for_retry(self):
        job_id = self.release_job(self.now-10000, ('resource', 'learning_deferred_resource'))
        job_due = self.calls('SELECT retry_at FROM global_jobs')[0][0]
        self.assertEqual(self.offer(), 'queued')
        original, = self.queue.pending()
        # The re-offer raises, is dropped at capacity, or returns no receipt.
        for refusal in (dict(side_effect=sqlite3.OperationalError('locked')), dict(return_value='dropped'),
                        dict(return_value=None)):
            with self.subTest(refusal=refusal), patch.object(self.queue, 'offer', **refusal):
                self.assertEqual(self.dispatch()['runs'], 1)
            waiting, = self.queue.pending()
            self.assertEqual((waiting['revision'], waiting['attempts'], self.ledger(), len(self.train_calls)),
                             (original['revision'], 0, [(job_id, 'deferred', 1, 0)], 0))
            self.assertLess(waiting['due'], job_due)
            self.advance(waiting['due']-self.now)
        self.advance(job_due-self.now)
        self.assertEqual(self.dispatch()['runs'], 1)
        self.assertEqual((len(self.train_calls), len(self.queue.pending())), (1, 0))
