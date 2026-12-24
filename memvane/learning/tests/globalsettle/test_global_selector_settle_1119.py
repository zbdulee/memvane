"""No tick repeats a pass without an outside change, and new evidence releases what a pass held (1.1.19)."""
from contextlib import ExitStack, contextmanager
import fcntl
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
from unittest.mock import patch

from memvane.kernel import memvane_version
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning import default_enrollment, selector_maintenance
from memvane.learning import selector_renewal_observation as observation
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_handoff as selector_handoff
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.learning.context_learning import global_selector_sweep as sweep
from memvane.learning.context_learning import global_selector_wake as wake
from memvane.learning.context_learning import host_inventory
from memvane.learning.tests.integration.global_tick_fixture import FAILURE, UNREAD, TickFixture, sweeping
from memvane.learning.tests.integration.global_admission_fixture import Interrupted
from memvane.runtime.types import WakeRetry
from tests.support.released_writer import ReleasedWriter

DAY = wake.RENEWAL_HOLD_SECONDS
DOUBLING = 4  # Holds of 60, 120, 240 and 480 seconds: the passes 600 seconds of ticks can open.
RETRYING = 10  # A retry every 60 seconds in 600 seconds.

# Every status ``_execute_cycle_locked`` returns and every exception ``run_cycle`` settles after.
ENDS = [{'status': status} for status in (
    'no_new_gold', 'no_eligible_projects', 'applied', 'blocked', 'apply_blocked', 'apply_deferred', 'failed')]
ENDS += [{'status': 'waiting_interval', 'retryInSeconds': 9000}, {'status': 'deferred_resource', 'retryInSeconds': 60},
         WakeRetry('held'), WakeRetry('held', 300), UNREAD, OSError('io'), sqlite3.OperationalError('busy')]
LEFT = ('scan', 'job', 'scan+job', 'scan+waiting', 'scan+trained', 'scan+journal', 'rearm', 'scan+revoked')


class PassEnds(TickFixture):
    def _leave(self, left, job_id, journal):
        """What the pass finds and leaves: the released writer's rows with the values the cell names."""
        status, failures, retry_at, reason = {
            'scan': ('superseded', 1, 0, None),
            'job': ('retry_failed', 1, self.now - 1, 'trainer_failed'),
            'scan+job': ('retry_failed', 1, self.now - 1, 'trainer_failed'),
            'scan+waiting': ('retry_failed', 1, self.now + 9000, 'trainer_failed'),
            'scan+trained': ('trained', 0, 0, None),
            'scan+journal': ('trained', 0, 0, None),
            'rearm': ('blocked', 3, self.now - 1, 'trainer_failed'),
            'scan+revoked': ('queued', 0, self.now - 1, wake.REVOKED),
        }[left]
        with selector._db(self.selector) as db:
            db.execute('DELETE FROM global_wake_holds')
            db.execute('UPDATE global_jobs SET status=?,failures=?,attempts=1,retry_at=?,reason=?,updated_at=? WHERE job_id=?',
                       (status, failures, retry_at, reason, self.now - rules.REARM_SECONDS, job_id))
        with self.queue.connect() as db:db.execute('DELETE FROM wakes')
        path = self.selector / rules.APPLY_JOURNAL
        path.unlink(missing_ok=True)
        if left == 'scan+journal':apply.put_private(path, journal)
        self.scan_due() if 'scan' in left else apply.write_schedule(
            self.selector, complete_scan_seq=apply.read_schedule(self.selector)['scheduleSeq'], scan_due=None)

    def _open_job(self):
        """A trained job, its open journal and the namespace both name."""
        job_id = self.release_receipt(activate=True, boundary='pointer_written')
        journal = apply.read_journal(self.selector)
        raw, = self.calls('SELECT manifest FROM global_jobs')[0]
        apply.write_schedule(self.selector, next_check=self.now)
        return job_id, journal, json.loads(raw)['sourceRefs'][0]['namespaceRoot']

    def _end(self, end, root, pending):
        def execute(_groot, *, scan, **_options):
            if pending:scan['pending_renewals'].add(root)
            if isinstance(end, Exception):raise end
            return end
        return patch.object(selector, '_execute_cycle_locked', side_effect=execute)

    def _cells(self, ends, check, left=LEFT):
        job_id, journal, root = self._open_job()
        for left, watched, pending, end in itertools.product(left, (False, True), (False, True), ends):
            with self.subTest(left=left, watched=watched, pending=pending, end=repr(end)):
                self._leave(left, job_id, journal)
                self.watch(*([root] if watched else []))
                with self._end(end, root, pending), patch.object(sweep, '_request', return_value=True):
                    check(left, watched)

    def test_every_end_and_obligation_stays_within_the_doubling_hold(self):
        def check(left, watched):
            opened = self.ticks()
            if left == 'scan+waiting' and not watched:  # S32: the waiting job hides the scan.
                self.assertEqual(opened, [])
            else:
                self.assertTrue(1 <= len(opened) <= DOUBLING, opened)
        self._cells(ENDS, check)

    def test_a_pass_that_moved_work_leaves_the_scan_due_once(self):
        # Moving work needs gold or an open job, so it ends: here one pass moves some, the rest none. Its scan
        # is due at the next tick, so the scan and the job then double apart.
        def check(left, watched):
            moved = itertools.chain(['before', 'after'], itertools.repeat('after'))
            with patch.object(selector, '_progress', side_effect=lambda _groot: next(moved)):
                opened = self.ticks()
            self.assertTrue((left == 'scan+waiting' and not watched) or opened)
            self.assertLessEqual(len(opened), 2 * DOUBLING)
        self._cells([{'status': 'applied'}, {'status': 'apply_deferred'}, WakeRetry('held')], check)

    def test_a_pass_that_cannot_settle_keeps_its_wake_and_its_retry(self):
        def check(*_):
            with self.unwritable_ledger():
                opened = self.ticks()
            self.assertEqual(set(opened), {selector.LEDGER_UNWRITABLE})
            self.assertLessEqual(len(opened), RETRYING)
            self.assertEqual(self.calls('SELECT * FROM global_wake_holds'), [])
        self._cells([{'status': 'no_new_gold'}, UNREAD], check, ('scan', 'job', 'scan+journal'))

    def test_an_unexpected_exception_settles_nothing_and_the_queue_retries(self):
        # ``ValueError`` and ``KeyError`` are no pass result: they stay visible, and only the queue paces them.
        def check(*_):
            opened = self.ticks()
            self.assertEqual(set(opened), {'raised'})
            self.assertLessEqual(len(opened), RETRYING)
            self.assertEqual(self.calls('SELECT * FROM global_wake_holds'), [])
        self._cells([ValueError('global_state_invalid'), KeyError('namespaceRoot')], check, ('scan', 'job'))


class RealStates(TickFixture):
    """The product's own passes: only the trainer, the clock and the named fault are the fixture's."""

    def _assert(self, statuses, trained=0, **options):
        before = len(self.train_calls)
        self.assertEqual(self.ticks(**options), statuses)
        self.assertEqual(len(self.train_calls) - before, trained)

    def test_a_settled_an_unreadable_and_a_failing_state(self):
        self.settle_all()
        self.scan_due()
        self._assert(['no_new_gold'])
        self.scan_due()
        with self.unread():
            self._assert(['global_inventory_unverified'] * DOUBLING)
        self.add_gold()
        self.scan_due()
        self._assert(['failed'], trained=1, trainer_factory=self.failing())

    def test_resource_vetoes_retry_every_minute(self):
        veto = dict(resource_probe=lambda _policy: self.pressure())
        self.watch()
        self.scan_due()
        self._assert(['deferred_resource'] * RETRYING, **veto)  # No job row yet.
        self.assert_no_jobs_or_cycles()
        self.release_job(self.now, FAILURE)
        self.advance(rules.CHECK_INTERVAL_SECONDS + 1)
        self._assert(['deferred_resource'] * RETRYING, **veto)

    def _verdict(self, *, verdict=None, stale=False, unpublished=False):
        decision = {'installId': 'x', 'projectRoot': str(self.project), 'journalPath': '/nonexistent/j',
                    'storePath': '/nonexistent/s'}
        stack = ExitStack()
        for item in (patch.object(selector_maintenance, '_selected_route', return_value=decision),
                     patch.object(default_enrollment, 'bound', return_value=True),
                     patch.object(sweep, 'verify_selected_route_for_write', return_value=decision),
                     patch.object(observation, 'verdict', return_value=verdict),
                     patch.object(selector_maintenance, '_unpublished_version', return_value=unpublished),
                     patch.object(host_inventory, 'stale_project_listing', return_value=stale)):
            stack.enter_context(item)
        return stack

    def test_a_watched_and_readable_retry_opens_one_pass(self):
        # S35: the namespace stays on the sweep's list although the inventory reads it.
        root = self.retrying_job()
        columns = 'SELECT attempts,failures,retry_at FROM global_jobs'
        for reason in ({'verdict': observation.EXECUTION_CHANGED}, {'stale': True}, {'unpublished': True}):
            with self.subTest(**reason):
                with selector._db(self.selector) as db:
                    db.execute('DELETE FROM global_wake_holds')
                    db.execute('UPDATE global_jobs SET retry_at=?', (self.now + 9000,))
                self.scan_due()
                self.watch(root)
                before = self.calls(columns)
                with self._verdict(**reason):
                    self._assert(['waiting_interval'])
                self.assertEqual(self.calls(columns), before)
                self.assertEqual(self.due_in(), 9000 - 600)

    def test_an_unwatched_retry_hides_the_scan(self):
        self.retrying_job()  # S32
        self.watch()
        self._assert([])

    def test_an_unwritable_sweep_file_asks_once(self):
        # S36, S37: the list never shrinks, or the new version is never recorded.
        self.settle_all()
        self.watch(self.selector.parent / 'live-selection/synthetic-gone')
        with patch.object(selector_maintenance, '_selected_route', return_value=None), self.failing_sweep_file():
            self._assert(['no_new_gold'])
            with patch.object(memvane_version, 'plugin_version', return_value='9.0.0'):
                self._assert(['no_new_gold'])


class RenewalHolds(TickFixture):
    def _held(self):
        """S01: one unsettled namespace and nothing else; the pass holds the scan a day."""
        self.settle_all()
        self.watch('/a')
        self.scan_due()
        with self.unsettled('/a'), patch.object(sweep, '_request', return_value=True):
            self.assertEqual(self.ticks(1), ['no_eligible_projects'])
        self.assertEqual(self.due_in(), DAY - 15)

    def test_a_renewal_that_never_settles_opens_one_pass_a_day(self):
        self._held()
        schedule = (self.selector / rules.SCHEDULE_NAME).read_bytes()
        with self.unsettled('/a'), patch.object(sweep, '_request', return_value=True):
            self.assertEqual(self.ticks(20), [])  # S02
            self.assertEqual((self.selector / rules.SCHEDULE_NAME).read_bytes(), schedule)
            since = wake.waiting_since(self.selector)
            self.assertEqual(len(self.ticks(97 * 3, 900)), 3)
        self.assertEqual((wake.waiting_since(self.selector), self.train_calls[1:]), (since, []))

    def test_a_settled_renewal_releases_the_hold(self):
        self._held()  # S04: the sweep drops the target.
        with patch.object(sweep, '_request', return_value=False):
            self.assertEqual(self.ticks(8), ['no_new_gold'])
        self.assertEqual((self.due_in(), wake.waiting_since(self.selector)), (None, None))

    def test_a_kept_target_whose_verdict_changed_waits_out_the_day(self):
        self._held()  # S34: the list is the evidence, not the verdict behind it.
        with patch.object(sweep, '_request', return_value=True):
            self.assertEqual(self.ticks(95, 900), [])
            self.assertEqual(self.ticks(4, 900), ['no_new_gold'])

    def test_the_sweep_stopping_after_its_file_asks_again(self):
        self._held()  # S05
        write, stopped = apply.write_schedule, []

        def once(*args, **options):
            if options.get('defer_inventory') and not stopped:
                stopped.append(1)
                raise RuntimeError('stopped')
            return write(*args, **options)
        with sweeping(), patch.object(sweep, '_request', return_value=False), \
                patch.object(apply, 'write_schedule', side_effect=once), self.assertRaises(RuntimeError):
            sweep.reconcile(self.now)
        self.assertEqual(sweep.sweep_state(self.selector)['targets'], [])
        with patch.object(sweep, '_request', return_value=False):
            self.assertEqual(self.ticks(8), ['no_new_gold'])

    def test_a_change_during_the_pass_is_not_held_over(self):
        self.settle_all()

        def unread_handoff():
            with self.unread():self.handoff()
        for change in (self.watch, unread_handoff):  # S06, H15
            with self.subTest(change=change.__name__):
                self.watch('/a')
                self.scan_due()
                before = apply.read_schedule(self.selector)['scheduleSeq']

                def eligible(**kw):
                    change()
                    kw['pending_renewals'].add('/a')
                    return []
                with patch.object(selector, 'eligible_projects', side_effect=eligible):
                    recovery.reconcile_wake(self.queue, self.now)
                    self.dispatch()
                self.assertEqual((apply.read_schedule(self.selector)['scheduleSeq'] - before, self.due_in(), self.holds()),
                                 (1, 0, []))
        with self.unsettled('/a'), patch.object(sweep, '_request', return_value=True):
            self.assertEqual(len(self.ticks(8)), 1)  # Then the pass looks again and holds.

    def test_evidence_releases_a_retry_hold(self):
        # S25, C08 and C10: a settled target, a replaced schedule file and a damaged sweep file.
        self.settle_all()
        changes = (lambda: self.watch(), lambda: (self.selector / sweep.SWEEP_NAME).write_bytes(b'{'),
                   lambda: (self.selector / rules.SCHEDULE_NAME).unlink())
        self.gold_handed_off()
        with self.queue.connect() as db:db.execute('DELETE FROM wakes')
        for change in changes:
            self.watch('/a')
            apply.write_schedule(self.selector, next_check=self.now)
            with selector._db(self.selector) as db:db.execute('DELETE FROM global_wake_holds')
            wake.settle_pass(self.selector, self.now, family=None, floor=DAY)
            self.assertEqual(self.due_in(), DAY)
            change()
            apply.write_schedule(self.selector, next_check=self.now)
            self.assertEqual(self.due_in(), 0)

    def test_an_unreadable_handoff_releases_only_the_renewal_hold(self):
        self._held()  # H13, H14
        with self.unsettled('/a'):
            self.handoff()  # The unsettled project's own gold.
        self.assertEqual(self.due_in(), DAY - 15)
        with self.unread():
            self.handoff()
            self.assertLessEqual(self.due_in(), 0)
            wake.settle_pass(self.selector, self.now, family=None)
            self.handoff()
            self.assertEqual(self.due_in(), wake.HOLD_START_SECONDS)
            wake.settle_pass(self.selector, self.now + wake.HOLD_START_SECONDS, family=None)
            sequence, held = apply.read_schedule(self.selector)['scheduleSeq'], self.holds()
            for _ in range(3):  # H16
                self.handoff()
        self.assertEqual((apply.read_schedule(self.selector)['scheduleSeq'], self.holds()), (sequence + 3, held))

    def _recording(self, *news):
        """An inventory that finds A unsettled and records it; each look then brings its own ``news``."""
        left = list(news)

        def eligible(**kw):
            sweep.remember_target(self.root, self.project)
            kw['pending_renewals'].add(str(self.root))
            if left:left.pop(0)()
            return []
        return patch.object(selector, 'eligible_projects', side_effect=eligible)

    def _rewrite_targets(self, change):
        state = sweep.sweep_state(self.selector)
        apply.put_private(self.selector / sweep.SWEEP_NAME, {**state, 'targets': change(state['targets'])})

    def test_a_target_the_pass_records_waits_the_day(self):
        self.settle_all()
        self.scan_due()
        with self._recording(), patch.object(sweep, '_request', return_value=True):  # S24
            self.assertEqual(self.ticks(), ['no_eligible_projects'])
            self.assertEqual(self.due_in(), DAY - 600)
            self.assertEqual(self.ticks(95, 900), [])
            self.assertEqual(self.ticks(4, 900), ['no_eligible_projects'])

    def test_the_real_inventory_records_its_target_and_waits_the_day(self):
        self.settle_all()  # S24 through the product's own inventory, judgement and record.
        self.scan_due()
        decision = {'projectRoot': str(self.project)}
        with patch.object(read, '_verified_namespace', side_effect=ValueError('project_scope_renewal_pending')), \
                patch.object(selector_maintenance, '_selected_route', return_value=decision), \
                patch.object(default_enrollment, 'bound', return_value=True), \
                patch.object(sweep, 'renewal_state', return_value=sweep.PENDING), \
                patch.object(sweep, 'request_block', return_value='fixture'):
            self.assertEqual(self.ticks(), ['no_eligible_projects'])
            self.assertEqual(sweep.sweep_state(self.selector)['targets'], [[str(self.root), str(self.project)]])
            self.assertEqual(self.ticks(95, 900), [])

    def test_a_renewal_that_settles_around_the_record(self):
        # S40: settled between the look and the record. The sweep that drops the target decides what comes next.
        for swept, later in (('after', ['no_new_gold']), ('during', [])):
            with self.subTest(sweep=swept):
                self.settle_all() if swept == 'after' else self.watch()
                self.scan_due()
                news = [lambda: self._rewrite_targets(lambda _rows: [])] if swept == 'during' else []
                with self._recording(*news), patch.object(sweep, '_request', return_value=True):
                    self.assertEqual(self.ticks(1), ['no_eligible_projects'])
                with patch.object(sweep, '_request', return_value=False):
                    self.assertEqual(self.ticks(), later)
                    # Dropped before the pass ended, the list never changed: the day's own pass reads the gold.
                    self.assertEqual(self.ticks(97, 900), [] if later else ['no_new_gold'])
                self.assertEqual((self.due_in(), len(self.train_calls)), (None, 1))

    def test_other_news_beside_a_recorded_target_opens_the_next_pass(self):
        self.settle_all()
        for name, news in (
                ('gold', lambda: apply.write_schedule(self.selector, next_check=self.now, input_digest='b' * 64)),  # S41
                ('gone', lambda: self._rewrite_targets(lambda rows: [row for row in rows if row[0] != '/old'])),  # S42
                ('unjudged', lambda: self._rewrite_targets(lambda rows: [*rows, ['/new', '/new']]))):  # S42
            with self.subTest(news=name), self._recording(news), patch.object(sweep, '_request', return_value=True):
                self.watch('/old')
                self.scan_due()
                self.assertEqual(self.ticks(), ['no_eligible_projects'] * 2)

    def test_what_changed_before_the_record_is_not_the_passs_own(self):
        self.settle_all()  # S48: the evidence is no digest of the list the pass started from.
        version, read_evidence, started = ['1.1.19'], wake.evidence, []

        def upgraded():
            version[0] = '1.1.20'

        def dropped(groot, schedule):
            if self.passes and self.passes[-1] == 'raised' and not started:
                started.append(self._rewrite_targets(lambda _rows: []))
            return read_evidence(groot, schedule)
        for name, news, evidence in (('version', [upgraded], read_evidence), ('gone between the reads', [], dropped)):
            with self.subTest(change=name), patch.object(memvane_version, 'plugin_version', side_effect=lambda: version[0]), \
                    patch.object(wake, 'evidence', side_effect=evidence), self._recording(*news), \
                    patch.object(sweep, '_request', return_value=True):
                with selector._db(self.selector) as db:db.execute('DELETE FROM global_wake_holds')
                self.watch(self.root)  # The pass finds it unsettled, and records it again once it is gone.
                self.scan_due()
                self.assertEqual(self.ticks(1), ['no_eligible_projects'])
                self.assertEqual(self.holds(), [])
                self.assertEqual(self.ticks(1), ['no_eligible_projects'])

    def test_a_stop_after_recording_a_target_looks_once_more(self):
        self.settle_all()  # S43
        self.scan_due()

        def stop():
            raise Interrupted()
        with self._recording(stop), patch.object(sweep, '_request', return_value=True):
            with self.assertRaises(Interrupted):
                self.ticks(1)
            self.assertEqual(self.holds(), [])
            self.advance(300)  # The queue takes the stopped wake back.
            self.assertEqual(self.ticks(), ['no_eligible_projects'])
            self.assertEqual(self.ticks(95, 900), [])

    def test_an_unrecorded_target_is_retried(self):
        self.settle_all()  # S23: unrecorded, nothing would release a day's hold.
        fd = os.open(self.selector / 'namespace-sweep.lock', os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with self.assertRaisesRegex(ResourceDeferred, 'global_inventory_unverified'):
            sweep.remember_target(self.root.with_name('other'), self.project)

    def _stopped_retry(self, hours=3):
        """S31: a failed job of A whose retry is ``hours`` ahead beside a due scan, A unsettled: the row it keeps."""
        root = self.retrying_job()
        with selector._db(self.selector) as db:
            db.execute('UPDATE global_jobs SET retry_at=?', (self.now + hours * 3600,))
        self.watch(root)
        row = self.calls('SELECT attempts,failures,retry_at,reason,updated_at FROM global_jobs')
        with self.unsettled(root), patch.object(sweep, '_request', return_value=True):
            self.assertEqual(self.ticks(1), ['no_eligible_projects'])
        return root, row

    def test_an_unreadable_retry_waits_the_day_with_its_scan(self):
        root, row = self._stopped_retry()
        self.assertEqual(self.due_in(), DAY - 15)
        with self.unsettled(root), patch.object(sweep, '_request', return_value=True):
            for quiet in (96, 95, 95):
                self.assertEqual(self.ticks(quiet, 900), [])
                self.assertEqual(self.ticks(1, 900), ['no_eligible_projects'])
        self.assertEqual(self.calls('SELECT attempts,failures,retry_at,reason,updated_at FROM global_jobs'), row)
        self.assertEqual(self.train_calls, [])

    def test_a_settled_renewal_gives_the_retry_its_own_due_back(self):
        _, row = self._stopped_retry()  # S44
        self.advance(3600 - 15)
        with patch.object(sweep, '_request', return_value=False):  # The sweep drops the target.
            self.assertEqual(self.ticks(8, 900), [])
            self.assertEqual(self.due_in(), row[0][2] - self.now)
            self.assertEqual((self.ticks(1), len(self.train_calls)), (['applied'], 1))

    def test_a_renewal_settled_after_the_retry_trains_at_once(self):
        self._stopped_retry()  # S44: two more failures still make the third, which blocks.
        self.advance(6 * 3600)
        with patch.object(sweep, '_request', return_value=False):
            self.assertEqual(self.ticks(1, trainer_factory=self.failing()), ['failed'])
            self.assertEqual(self.ledger()[0][1:], ('retry_failed', 2, 2))
            self.advance(rules.CHECK_INTERVAL_SECONDS)
            self.assertEqual(self.ticks(1, trainer_factory=self.failing()), ['failed'])
        self.assertEqual((self.ledger()[0][1:], len(self.train_calls)), (('blocked', 3, 3), 2))

    def _stopped_block(self):
        root = self.retrying_job()  # S47: 12 hours of the block's day are left.
        rearm = self.now + DAY / 2
        with selector._db(self.selector) as db:
            db.execute("UPDATE global_jobs SET status='blocked',failures=3,attempts=3,retry_at=?,updated_at=?",
                       (rearm, rearm - rules.REARM_SECONDS))
        self.watch(root)
        return root

    def test_a_stopped_block_opens_no_pass_at_its_rearm(self):
        root = self._stopped_block()
        with self.unsettled(root), patch.object(sweep, '_request', return_value=True):
            self.assertEqual(self.ticks(96, 900), ['no_eligible_projects'])
        self.assertEqual((self.ledger()[0][1:], self.train_calls), (('blocked', 3, 3), []))

    def test_a_stopped_block_still_rearms_a_day_after_its_third_failure(self):
        root = self._stopped_block()
        with self.unsettled(root), patch.object(sweep, '_request', return_value=True):
            self.assertEqual(self.ticks(24, 900), ['no_eligible_projects'])
        with patch.object(sweep, '_request', return_value=False):
            self.ticks(24, 900)
            self.assertEqual((self.ledger()[0][1:], self.train_calls), (('blocked', 3, 3), []))
            self.assertEqual(self.ticks(1), ['applied'])
        self.assertEqual((self.ledger()[0][1:3], len(self.train_calls)), (('applied', 4), 1))

    def test_new_gold_opens_a_pass_beside_a_stopped_retry(self):
        root, row = self._stopped_retry()  # S45
        apply.write_schedule(self.selector, next_check=self.now, input_digest='b' * 64)
        with self.unsettled(root), patch.object(sweep, '_request', return_value=True):
            self.assertEqual(self.ticks(), ['no_eligible_projects'])
            self.assertEqual(self.due_in(), DAY - 600)
        self.assertEqual(self.calls('SELECT attempts,failures,retry_at,reason,updated_at FROM global_jobs'), row)

    def test_only_a_job_whose_own_contributor_is_unsettled_waits_for_it(self):
        # S46: a retry of a readable job keeps its due whatever it waits for, also behind A's journal.
        job_id, root = self.release_job(self.now, FAILURE), str(self.root)
        states = [('retry_failed', 'trainer_failed'), ('deferred_resource', 'cpu_pressure'),
                  ('deferred_priority', 'learning_deferred_inference'), ('deferred_recovery', 'io'),
                  ('trained', wake.REVOKED)]
        journal = {'cycle_id': 'global-' + 'c' * 20, 'phase': 'prepared', 'apply_id': 'x',
                   'source_refs': [{'namespaceRoot': '/a'}]}
        for (status, reason), pending, opened in itertools.product(states, ('/a', root), (None, journal)):
            with self.subTest(status=status, pending=pending, journal=opened is not None):
                with selector._db(self.selector) as db:
                    db.execute('DELETE FROM global_wake_holds')
                    db.execute('UPDATE global_jobs SET status=?,reason=?,retry_at=?', (status, reason, self.now + 600))
                self.watch('/a', root)
                self.scan_due()
                schedule = apply.read_schedule(self.selector)
                scan = {'pending_renewals': {pending}, 'evidence': wake.evidence(self.selector, schedule),
                        'watched': wake.watched(self.selector), 'seq': schedule['scheduleSeq'], 'floor': 0,
                        'unread': False, 'progressed': False}
                with patch.object(wake, '_open_journal', return_value=opened):
                    wake.settle_pass(self.selector, self.now, family=None, scan=scan)
                held = self.holds('job:' + job_id)
                self.assertEqual([row[1] for row in held], [DAY] if pending == root else [])
                self.assertEqual(self.calls('SELECT retry_at FROM global_jobs'), [(self.now + 600,)])

    def test_the_display_rows_change_no_due(self):
        self.release_job(self.now, FAILURE)
        self.scan_due()
        view = dict(family=None, scan_due=self.now, write=False)
        before = wake.owed(self.selector, self.now, **view), wake.next_due(self.selector, self.now, **view)
        with selector._db(self.selector) as db:
            for key in (wake.WAITING, wake.SCANNED):
                db.execute('INSERT OR REPLACE INTO global_wake_holds VALUES (?,?,?,?)', (key, '1', self.now + DAY, DAY))
        self.assertEqual((wake.owed(self.selector, self.now, **view), wake.next_due(self.selector, self.now, **view)), before)

    def test_a_failed_waiting_note_changes_no_result(self):
        self.settle_all()
        self.watch('/a')
        self.scan_due()
        with self.unsettled('/a'), patch.object(sweep, '_request', return_value=True), \
                patch.object(wake, 'note_waiting', side_effect=sqlite3.OperationalError('disk')):
            self.assertEqual(self.ticks(), ['no_eligible_projects'])
        self.assertIsNone(wake.waiting_since(self.selector))
        self.assertEqual(self.due_in(), DAY - 600)


class OtherObligations(TickFixture):
    def test_new_gold_releases_a_held_job(self):
        old = self.release_job(self.now - 100, None)  # H09
        wake.settle_pass(self.selector, self.now, family=None, floor=DAY)
        self.assertEqual(self.due_in(), DAY)
        self.gold_handed_off()
        self.assertLessEqual(self.due_in(), 0)
        self.assertEqual(self.ticks(8), ['applied'])
        self.assertEqual(([row[1] for row in self.ledger()], len(self.train_calls)), (['superseded', 'applied'], 1))
        self.assertEqual(self.ledger()[0][0], old)

    def test_new_gold_keeps_a_future_scan_due(self):
        self.settle_all()  # H10
        self.scan_due(9000)
        self.gold_handed_off()
        self.assertEqual((self.due_in(), self.queue.pending()), (9000, []))

    def test_new_gold_replaces_a_waiting_retry(self):
        self.offer()  # H08
        self.dispatch(trainer_factory=self.failing())
        waiting = self.due_in()
        self.gold_handed_off()
        self.train_calls.clear()
        self.assertGreater(waiting, 0)
        self.assertEqual((self.dispatch()['runs'], self.passes[1:], len(self.train_calls)), (1, ['applied'], 1))
        self.assertEqual([row[1] for row in self.ledger()], ['superseded', 'applied'])

    def test_a_handoff_during_a_pass_keeps_its_due(self):
        self.settle_all()  # H07
        self.scan_due()
        trained, real, handed = len(self.train_calls), selector.eligible_projects, []

        def eligible(**kw):
            projects = real(**kw)
            if not handed:
                handed.append(1)
                self.gold_handed_off()
            return projects
        with patch.object(selector, 'eligible_projects', side_effect=eligible):
            recovery.reconcile_wake(self.queue, self.now)
            self.dispatch()
        self.assertEqual((self.passes, self.holds()), (['applied'], []))
        self.assertLessEqual(self.due_in(), 0)
        self.assertEqual((self.ticks(8), len(self.train_calls) - trained), (['no_new_gold'], 1))

    def test_a_stop_between_release_and_settlement_scans_again(self):
        self.settle_all()  # H11
        self.scan_due()
        write, stopped = selector._write_schedule, []

        def once(*args, **options):
            if options.get('complete_scan_seq') is not None and not stopped:
                stopped.append(1)
                raise RuntimeError('stopped')
            return write(*args, **options)
        with patch.object(selector, '_write_schedule', side_effect=once):
            self.assertEqual(self.ticks(), ['raised', 'no_new_gold'])
        self.assertIsNone(self.due_in())

    def test_a_stepped_back_wall_keeps_the_doubling(self):
        self.settle_all()  # C01
        self.scan_due()
        for _ in range(7):
            wake.settle_pass(self.selector, self.now, family=None)
            self.advance(self.due_in())
        wake.settle_pass(self.selector, self.now, family=None)
        held = self.due_in()
        self.advance(-DAY)
        recovery.reconcile_wake(self.queue, self.now)
        self.advance(self.due_in())
        wake.settle_pass(self.selector, self.now, family=None)
        self.assertEqual((held, self.holds()[0][2]), (60 * 2**7, 60 * 2**8))

    def test_a_rollback_finishes_beside_an_unsettled_contributor(self):
        # S20, S21: only a phase the renewal can move waits for it.
        self.release_receipt(activate=True, boundary='pointer_written')
        journal = apply.read_journal(self.selector)
        roots = {ref['namespaceRoot'] for ref in journal['source_refs']}
        self.watch(*roots)
        with self.unsettled(*roots), patch.object(sweep, '_request', return_value=True):
            for phase in ('prepared', 'pointer_committed'):
                apply.put_private(self.selector / rules.APPLY_JOURNAL, {**journal, 'phase': phase})
                with selector._db(self.selector) as db:db.execute('DELETE FROM global_wake_holds')
                self.scan_due()
                self.assertEqual(len(self.ticks(12, 900)), 1)
                self.assertEqual(apply.read_journal(self.selector)['phase'], phase)
            apply.put_private(self.selector / rules.APPLY_JOURNAL, {**journal, 'phase': 'rolling_back', 'reason': 'fixture'})
            self.scan_due()
            self.ticks(12, 900)
        self.assertEqual((apply.read_journal(self.selector)['phase'], self.ledger()[0][1]), ('rejected', 'blocked'))

    def test_a_committed_switch_waits_a_day_or_rolls_back_once(self):
        # S22: a failure limit of the journal or a pointer that is not the candidate's needs no contributor.
        self.release_receipt(activate=True, boundary='pointer_written')
        journal = {**apply.read_journal(self.selector), 'phase': 'pointer_committed'}
        roots = {ref['namespaceRoot'] for ref in journal['source_refs']}
        pointer, trained = self.selector / rules.POINTER_NAME, len(self.train_calls)
        saved = apply.read_pointer(self.selector)
        self.watch(*roots)
        waits, closed = ('pointer_committed', 'trained'), ('rejected', 'blocked')
        # 25 hours: a waiting switch is looked at once a day, a closed one never again.
        for attempts, failures, deleted, end, later in ((99, 0, False, waits, 1), (1, 0, True, closed, 0),
                                                        (99, 0, True, closed, 0),
                                                        (1, apply.FAILURE_LIMIT, False, closed, 0)):
            with self.subTest(attempts=attempts, failures=failures, deleted=deleted):
                with selector._db(self.selector) as db:
                    db.execute('DELETE FROM global_wake_holds')
                    db.execute("UPDATE global_jobs SET status='trained',reason=NULL,attempts=?", (attempts,))
                apply.put_private(self.selector / rules.APPLY_JOURNAL, {**journal, 'failures': failures})
                shutil.rmtree(self.selector / rules.APPLY_ARCHIVE, ignore_errors=True)  # Each cell reuses the apply id.
                pointer.unlink(missing_ok=True) if deleted else apply.put_private(pointer, saved)
                self.scan_due()
                with self.unsettled(*roots), patch.object(sweep, '_request', return_value=True):
                    opened = len(self.ticks(96, 900)), len(self.ticks(4, 900))
                self.assertEqual((opened, len(self.train_calls) - trained), ((1, later), 0))
                self.assertEqual((apply.read_journal(self.selector)['phase'], self.ledger()[0][1]), end)

    @contextmanager
    def _settling_beside_a_gone_contributor(self):
        """A committed switch of A and B, B gone: A's renewal settles between the two contributor checks of a pass."""
        self.add_second_project()
        self.capture_b()
        self.assertEqual(self.run_project(self.proj_b.root)['teacher']['outcomes'], ['gold'])
        self.release_receipt(activate=True, boundary='pointer_written')
        shutil.rmtree(self.root_b)
        self.watch(self.root)
        inspect, renewed = selector._inspect_namespace, set()

        def settles_after_one_look(root, **kw):
            if Path(root) == Path(self.root) and len(self.passes) not in renewed:
                renewed.add(len(self.passes))
                raise read.NamespaceRenewalPending('renewing')
            return inspect(root, **kw)
        with patch.object(sweep, '_request', return_value=True), \
                patch.object(selector, '_inspect_namespace', side_effect=settles_after_one_look):
            yield

    def test_a_scan_hold_keeps_the_hold_of_an_open_journal_without_an_open_job(self):
        # S38: a renewal settles between the two contributor checks of a pass, twice, while the other
        # contributor is gone: the pass closes the job and leaves its committed switch open.
        with self._settling_beside_a_gone_contributor():
            self.offer()
            self.dispatch()
            self.advance(rules.CHECK_INTERVAL_SECONDS)
            self.ticks(1, resource_probe=lambda _: self.pressure())
        with patch.object(sweep, '_request', return_value=True):
            self.assertEqual((self.passes, [row[1] for row in self.ledger()]),
                             (['global_contributor_unverified', 'deferred_resource'], ['superseded']))
            self.assertNotIn(apply.read_journal(self.selector)['phase'], ('activated', 'rejected'))
            self.scan_due()
            with patch.object(selector, 'verify_contributors', side_effect=UNREAD):
                opened = self.ticks(40) + self.ticks(240, 60)
            # 15,000 seconds are eight doublings from 60; the journal and the scan each have their own.
            self.assertLessEqual(len(opened), 16, opened)
            self.advance(DAY)
            self.ticks(4)
        self.assertEqual((apply.read_journal(self.selector)['phase'], self.ledger()[0][1]), ('rejected', 'blocked'))

    def test_a_new_batch_never_finishes_another_batchs_committed_switch(self):
        # S39: S38 whose second pass trains. That batch is A's alone and says nothing about B, which is gone.
        with self._settling_beside_a_gone_contributor():
            self.offer()
            self.dispatch()
            self.advance(rules.CHECK_INTERVAL_SECONDS)
            self.ticks(1)
            self.assertEqual((self.passes, len(self.train_calls)), (['global_contributor_unverified', 'apply_deferred'], 1))
            journal, (mixed, own) = apply.read_journal(self.selector), self.ledger()
            self.assertEqual((journal['cycle_id'], mixed[1], own[1]), (mixed[0], 'superseded', 'trained'))
            self.assertTrue(recovery.apply_held_by_renewal(self.selector, None, own[0], set()))
            with patch.object(apply, 'read_pointer', return_value=journal['old_pointer']):  # Not switched yet.
                self.assertFalse(recovery.apply_held_by_renewal(self.selector, None, own[0], set()))
        # The switch's own contributors roll it back, then the trained batch applies without training again.
        with patch.object(sweep, '_request', return_value=True):
            self.ticks(40)
        self.assertEqual([row[1] for row in self.ledger()], ['blocked', 'applied'])
        self.assertEqual((len(self.train_calls), self.passes[2:]), (1, ['apply_blocked', 'applied']))
        self.assertEqual(self.calls('SELECT DISTINCT project_root FROM global_consumption'), [(str(self.project),)])
        self.assertEqual(apply.read_pointer(self.selector)['application']['id'], apply.read_journal(self.selector)['apply_id'])

    def test_a_job_settled_without_the_inventory_leaves_the_scan_retrying(self):
        self.release_receipt()  # S27
        self.watch()
        self.scan_due()
        with self.unread():
            self.assertEqual(self.ticks(4), ['applied'])
            self.assertEqual(self.due_in(), 0)
        self.assertEqual(self.holds()[0][2], wake.HOLD_START_SECONDS)

    def test_a_resource_veto_without_a_job_is_the_passs_own_write(self):
        self.watch()
        self.scan_due()
        scan = {'seq': apply.read_schedule(self.selector)['scheduleSeq']}
        selector._defer_before_start(self.selector, 'global-' + 'a' * 20, self.now, self.pressure(), scan)
        self.assertEqual(scan['seq'], apply.read_schedule(self.selector)['scheduleSeq'])
        # A newer handoff keeps its due: the veto writes nothing and the pass leaves the ledger alone.
        apply.write_schedule(self.selector, next_check=self.now)
        saved = apply.read_schedule(self.selector)
        selector._defer_before_start(self.selector, 'global-' + 'a' * 20, self.now, self.pressure(), scan)
        self.assertEqual((scan['seq'], apply.read_schedule(self.selector)), (None, saved))
        selector._settle_scan(self.selector, scan, scan_due=None)
        self.assertEqual(apply.read_schedule(self.selector), saved)


class BlockedBatches(TickFixture):
    """M22-M25: the fresh case of a blocked batch waits for its own job, whatever replay it would carry."""

    def _fail(self, times=3):
        for _ in range(times):
            self.advance(max(0, self.due_in()))
            recovery.reconcile_wake(self.queue, self.now)
            self.assertEqual(self.dispatch(trainer_factory=self.failing())['runs'], 1)

    def _blocked(self):
        """One applied case, then a batch of one fresh and that replayed case blocked by three failures."""
        self.settle_all()
        self.add_gold()
        self.scan_due()
        self._fail()
        (_, blocked) = self.ledger()
        self.assertEqual((blocked[1], blocked[3], self.due_in()), ('blocked', 3, rules.REARM_SECONDS))
        self.passes.clear()
        self.train_calls.clear()
        return blocked[0]

    def _without_replay(self):
        collect, consumed = selector.collect_gold_cases, selector._consumed_keys(self.selector)
        return patch.object(selector, 'collect_gold_cases', side_effect=lambda *a, **k: [
            case for case in collect(*a, **k) if case['evidence_key'] not in consumed])

    def test_a_blocked_batch_retries_unchanged_after_its_day(self):
        blocked = self._blocked()  # M24
        self.assertEqual(self.ticks(95, 900), [])
        self.assertEqual(self.ticks(4, 900), ['applied'])
        self.assertEqual((self.ledger()[1][:2], len(self.ledger()), len(self.train_calls)), ((blocked, 'applied'), 2, 1))

    def test_a_vanished_replay_case_forms_no_new_batch(self):
        blocked = self._blocked()
        with self._without_replay():
            self.scan_due()
            self.assertEqual(self.ticks(), ['no_new_gold'])  # M22
            self.assertEqual((self.ledger()[1][:2], self.train_calls), ((blocked, 'blocked'), []))
            self.assertEqual(self.due_in(), rules.REARM_SECONDS - 600)
            self.assertEqual(self.ticks(97, 900), ['applied'])  # M23
        self.assertEqual([row[1] for row in self.ledger()], ['applied', 'superseded', 'applied'])
        self.assertEqual(len(self.train_calls), 1)

    def test_cases_blocked_by_different_jobs_form_no_batch(self):
        self.watch()  # M25
        single = rules.select_training_batch
        with patch.object(rules, 'select_training_batch', side_effect=lambda *a, **k: single(*a, **{**k, 'maximum': 1})):
            self.scan_due()
            self._fail()
            self.add_gold()
            self.scan_due()
            self._fail()
        self.assertEqual([row[1] for row in self.ledger()], ['blocked', 'blocked'])
        self.train_calls.clear()
        self.scan_due()
        self.assertEqual((self.ticks(), self.train_calls), (['no_new_gold'], []))


class SweepRequests(TickFixture):
    def test_requests_go_out_while_the_ledger_or_the_schedule_is_unavailable(self):
        self.settle_all()
        faults = (patch.object(selector, '_db', side_effect=sqlite3.OperationalError('locked')),
                  patch.object(apply, 'write_schedule', side_effect=ResourceDeferred('global_schedule_busy')))
        for number, (fault, version) in enumerate(itertools.product(faults, (None, '1.0.0'))):
            root, asked = '/target-%d' % number, []
            with self.subTest(fault=fault.attribute, version=version), \
                    patch.object(sweep, '_targets', return_value=[(root, str(self.project))]), \
                    patch.object(sweep, '_request', side_effect=lambda root, _: asked.append(str(root)) or True):
                self.watch(root, version=version)
                with sweeping(), fault:
                    self.assertTrue(sweep.reconcile(self.now))  # Still owed: the timer keeps checking.
                self.assertEqual(asked, [root])
                self.assertEqual(self.ticks(8), ['no_new_gold'])

    def test_one_failing_target_keeps_itself_and_settles_the_others(self):
        self.settle_all()  # S26
        self.watch('/bad', '/gone', '/kept')
        answers = {'/bad': OSError('io'), '/gone': FileNotFoundError(), '/kept': True}

        def request(root, _project):
            answer = answers[str(root)]
            if isinstance(answer, Exception):raise answer
            return answer
        with sweeping(), patch.object(sweep, '_request', side_effect=request):
            sweep.reconcile(self.now)
        self.assertEqual([root for root, _ in sweep.sweep_state(self.selector)['targets']], ['/bad', '/kept'])

    def test_a_new_target_trains_outside_the_interval_once(self):
        self.settle_all()
        single = rules.select_training_batch
        for _ in range(4):
            with patch.object(selector_handoff, 'schedule_if_needed', return_value={'status': 'scheduled'}):
                self.add_gold()
        trained = len(self.train_calls)
        with patch.object(rules, 'select_training_batch', side_effect=lambda *a, **k: single(*a, maximum=1, **k)), \
                patch.object(sweep, '_request', return_value=True):
            self.scan_due(rules.CHECK_INTERVAL_SECONDS)
            for count in (1, 2):
                self.watch(*['/new-%d' % number for number in range(count)])
                self.assertEqual(self.ticks(), ['applied'])
                self.assertEqual(len(self.train_calls) - trained, count)
        self.assertGreater(self.due_in(), 0)

    def test_the_pass_and_the_sweep_share_one_judgement(self):
        # S15-S19: whatever the pass waits for, the sweep keeps and asks for.
        from memvane.learning.context_learning import global_selector_read as read, learning_profile
        self.settle_all()
        decision = {'installId': 'x', 'projectRoot': str(self.project), 'journalPath': str(self.tmp / 'nojournal')}
        kept = {None: False, observation.PUBLISH_PENDING: 'pending', 'changed': 'pending',
                observation.REAPPROVAL_PENDING: observation.REAPPROVAL,
                observation.EXECUTION_CHANGED: observation.EXECUTION_CHANGED, 'renewed': False,
                observation.REAPPROVAL: False}
        intent = self.root / learning_profile.RENEWAL
        for stopped, (seen, state) in itertools.product((True, False), kept.items()):
            with self.subTest(stopped=stopped, seen=seen):
                apply.put_private(intent, {'x': 1}) if stopped else intent.unlink(missing_ok=True)
                self.watch(self.root)
                asked = []
                saved = (self.selector / rules.SCHEDULE_NAME).read_bytes()
                with patch.object(selector_maintenance, '_selected_route', return_value=decision), \
                        patch.object(default_enrollment, 'bound', return_value=True), \
                        patch.object(sweep, 'verify_selected_route_for_write', return_value=decision), \
                        patch.object(observation, 'verdict', return_value=seen), \
                        patch.object(host_inventory, 'stale_project_listing', return_value=False), \
                        patch.object(selector_maintenance, 'request', side_effect=lambda *a, **k: asked.append(k)):
                    judged = read._renewal_status(self.root)
                    keep = sweep._request(self.root, str(self.project))
                expected = 'pending' if seen is None and stopped else state or (seen if seen else None)
                self.assertEqual(judged, expected)
                self.assertEqual(keep, bool(state) or (seen is None and stopped))
                self.assertEqual(bool(asked), keep and seen != observation.EXECUTION_CHANGED)
                self.assertEqual((self.selector / rules.SCHEDULE_NAME).read_bytes(), saved)


RELEASE_HOLD = """
import json, sys
from pathlib import Path
from memvane.kernel import memvane_version
from memvane.learning.context_learning import global_selector as writer
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_wake as wake
from memvane.learning.context_learning.global_selector_hint import SWEEP_NAME
Path(writer.__file__).resolve().relative_to(Path.cwd())
root, now, targets, due = json.loads(sys.argv[1])
root = Path(root)
apply.put_private(root / SWEEP_NAME, {'version': memvane_version.plugin_version(), 'targets': targets})
writer._write_schedule(root, next_check=due)
if due <= now:wake.settle_pass(root, now, family=None, floor=86400)
"""


class ReleasedRows(TickFixture):
    """What v1.1.18 leaves: one pass on the new version settles all of it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.previous = ReleasedWriter(cls, 'v1.1.18')

    def _upgrade(self, due, *targets):
        self.previous.run(RELEASE_HOLD, json.dumps([str(self.selector), self.now, [[root, '/p'] for root in targets], due]))
        with patch.object(memvane_version, 'plugin_version', return_value='9.0.0'), \
                patch.object(sweep, '_targets', return_value=[(root, '/p') for root in targets]), \
                patch.object(sweep, '_request', return_value=True):
            return self.ticks(), self.due_in()

    def test_a_held_scan_and_the_old_sweep_file_open_one_pass(self):
        self.settle_all()  # U01, U03
        self.assertEqual(self._upgrade(self.now), (['no_new_gold'], None))

    def test_an_unsettled_renewals_three_hour_due_becomes_the_days_hold(self):
        self.settle_all()  # U04
        with self.unsettled('/a'):
            self.assertEqual(self._upgrade(self.now + rules.CHECK_INTERVAL_SECONDS, '/a'),
                             (['no_eligible_projects'], DAY - 600))

    def test_an_open_retry_and_a_past_scan_share_one_pass(self):
        self.release_job(self.now - rules.CHECK_INTERVAL_SECONDS, FAILURE)  # U02
        self.assertEqual((self._upgrade(self.now), len(self.train_calls)), ((['applied'], None), 1))
