"""Periodic checks counted against the passes, trainers and requests they open."""
from contextlib import contextmanager
import json
import sqlite3
import time
from unittest.mock import patch

from memvane.kernel import memvane_version
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning import selector_maintenance
from memvane.learning.context_learning import general_teacher, shared
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_handoff as selector_handoff
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning.global_selector_hint import SWEEP_NAME
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture
from memvane.learning.tests.integration.test_global_selector import READY, _RecordingTrainer
from memvane.runtime import runtime_admission
from memvane.runtime.types import WakeRetry

FAILURE = ('failure', 'trainer_failed')
UNREAD = ResourceDeferred('global_inventory_unverified')


@contextmanager
def ready_host():
    """Every host sample the Selector and a project worker take in this process: ready, whatever machine runs the tests.

    A replay child starts without the fixture's ``setUp``, so it needs the workers' samples pinned as well.
    """
    def ready(*_, **__):return {**READY, 'observed_at_mono': time.monotonic()}
    with patch.object(runtime_admission, 'sample', ready), patch.object(shared, 'resource_report', ready), \
            patch.object(general_teacher, 'resource_report', ready):
        yield


@contextmanager
def sweeping():
    """The sweep, off in fixtures, runs here. Its switch also lets ``runtime_admission.preparation`` sample the host."""
    with patch.dict('os.environ', {'QMD_SETUP_GUARD_FIXTURE': '0'}), ready_host():
        yield


class TickFixture(GlobalWakeFixture):
    def setUp(self):
        super().setUp()
        self.passes, self.requests = [], []
        run = self.product_run

        def counted(**kw):
            self.passes.append('raised')
            result = run(**kw)
            self.passes[-1] = result.reason if isinstance(result, WakeRetry) else result['status']
            return result
        self.product_run = counted

    def ticks(self, count=40, every=15, **overrides):
        """``count`` periodic checks and the wakes they offer: the statuses of the passes they opened."""
        before = len(self.passes)
        with sweeping(), \
                patch.object(selector_maintenance, 'request', side_effect=lambda *a, **k: self.requests.append(k)):
            for _ in range(count):
                recovery.reconcile_wake(self.queue, self.now)
                if self.queue.pending():self.dispatch(**overrides)
                self.advance(every)
        return self.passes[before:]

    def due_in(self):
        due = self.ledger_due()
        return None if due is None else due - self.now

    def settle_all(self):
        """The fixture's gold is applied and the sweep has settled on an empty list."""
        self.watch()
        self.offer()
        self.dispatch()
        self._drive(20)
        self.assertIsNone(self.due_in())
        self.passes.clear()

    def scan_due(self, seconds=0):
        """The scan's due, ``seconds`` from now, as the last settlement would leave it."""
        saved = apply.read_schedule(self.selector) or {}
        apply.write_schedule(self.selector, complete_scan_seq=saved.get('scheduleSeq', 0), scan_due=self.now + seconds)

    def retrying_job(self):
        """A failed job that waits for its retry beside a due scan: the namespace it names."""
        self.release_job(self.now, FAILURE)
        raw, = self.calls('SELECT manifest FROM global_jobs')[0]
        self.scan_due()
        return json.loads(raw)['sourceRefs'][0]['namespaceRoot']

    def watch(self, *roots, version=None):
        """The namespaces the renewal sweep keeps watching."""
        apply.put_private(self.selector / SWEEP_NAME, {
            'version': version or memvane_version.plugin_version(),
            'targets': [[str(root), str(self.project)] for root in roots]})

    def unsettled(self, *roots):
        """An inventory in which only ``roots`` remain, each waiting for its renewal."""
        def eligible(**kw):
            waiting = kw.get('pending_renewals')
            if waiting is not None:waiting.update(roots)
            return []
        return patch.object(selector, 'eligible_projects', side_effect=eligible)

    def unread(self):
        return patch.object(selector, 'eligible_projects', side_effect=UNREAD)

    def gold_handed_off(self):
        """One new gold case through the real Teacher, then its handoff into this queue."""
        with patch.object(selector_handoff, 'schedule_if_needed', return_value={'status': 'scheduled', 'freshGold': 1}):
            self.add_gold()
        return self.handoff()

    def handoff(self):
        return selector_handoff.handoff_from_project(self.root, self.project, now=self.now, queue=self.queue)

    def failing(self):
        return lambda _: _RecordingTrainer(self.train_calls, fail=True)

    def holds(self, obligation='scan'):
        return self.calls('SELECT state,until-?,backoff FROM global_wake_holds WHERE obligation=?', (self.now, obligation))

    def failing_sweep_file(self):
        put = apply.put_private

        def stop(path, value):
            if path.name == SWEEP_NAME:raise OSError('sweep file unwritable')
            return put(path, value)
        return patch.object(apply, 'put_private', side_effect=stop)

    def unwritable_ledger(self):
        return patch.object(selector.wake, 'settle_pass', side_effect=sqlite3.OperationalError('disk full'))
