"""Every Selector job state × inventory × family × wall clock: a wake is always later, and the work ends.

Each cell writes one job with the product's own ledger writers (the receipt with the 1.1.16
release writer), changes the contributor's inventory, and then drives timer passes and due
wakes. Every wake the product leaves is due after the pass that left it, and within a
bounded number of passes nothing is owed: the work trained, closed, or waits for new input
without a wake. ``OUTCOMES`` holds each cell's compute runs and final job status; the progress
document's wake matrix is the same table.
"""

import json
import os
import shutil
from unittest.mock import patch

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.tests.integration.global_admission_fixture import (
    GlobalWakeFixture, Interrupted, RELEASE_FINISHED_CHILD, SYNTHETIC_TRAINER,
)
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_read as read
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_rules as rules
from memvane.runtime import api as runtime


BACK = 20000  # the rows were written before the wall clock stepped back this far
STATES = ('none', 'queued', 'receipt', 'trained', 'journal', 'deferred_resource', 'deferred_priority',
          'deferred_recovery', 'retry_failed', 'blocked', 'blocked_final', 'superseded', 'applied')
INVENTORIES = ('normal', 'empty', 'bound', 'deleted', 'file', 'link')
SAME_FAMILY_ONLY = ('none', 'journal', 'applied')  # written by a pass, which trains the active family
DEFERRALS = {'deferred_resource': 'learning_deferred_resource', 'deferred_priority': 'learning_compute_busy',
             'deferred_recovery': 'global_state_unavailable'}
PASS_LIMIT = 14  # a day of model-free 3-hour timer steps and the passes around it

# (state, inventory) -> four cells, same/other family × normal/stepped-back clock:
# "<compute runs>:<final job status or ->" ('-' no job row of the cell's own batch).
OUTCOMES = {
    ('none', 'normal'): ('0:-', '0:-', 'n/a', 'n/a'),
    ('none', 'empty'): ('0:-', '0:-', 'n/a', 'n/a'),
    ('none', 'bound'): ('0:-', '0:-', 'n/a', 'n/a'),
    ('none', 'deleted'): ('0:-', '0:-', 'n/a', 'n/a'),
    ('none', 'file'): ('0:-', '0:-', 'n/a', 'n/a'),
    ('none', 'link'): ('0:-', '0:-', 'n/a', 'n/a'),
    ('queued', 'normal'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('queued', 'empty'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('queued', 'bound'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('queued', 'deleted'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('queued', 'file'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('queued', 'link'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('receipt', 'normal'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('receipt', 'empty'): ('2:superseded', '2:superseded', '2:superseded', '2:superseded'),
    ('receipt', 'bound'): ('1:applied', '1:applied', '2:superseded', '2:superseded'),
    ('receipt', 'deleted'): ('2:superseded', '2:superseded', '2:superseded', '2:superseded'),
    ('receipt', 'file'): ('2:superseded', '2:superseded', '2:superseded', '2:superseded'),
    ('receipt', 'link'): ('2:superseded', '2:superseded', '2:superseded', '2:superseded'),
    ('trained', 'normal'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('trained', 'empty'): ('2:superseded', '2:superseded', '2:superseded', '2:superseded'),
    ('trained', 'bound'): ('1:applied', '1:applied', '2:superseded', '2:superseded'),
    ('trained', 'deleted'): ('2:superseded', '2:superseded', '2:superseded', '2:superseded'),
    ('trained', 'file'): ('2:superseded', '2:superseded', '2:superseded', '2:superseded'),
    ('trained', 'link'): ('2:superseded', '2:superseded', '2:superseded', '2:superseded'),
    ('journal', 'normal'): ('1:applied', '1:applied', 'n/a', 'n/a'),
    ('journal', 'empty'): ('1:blocked', '1:blocked', 'n/a', 'n/a'),
    ('journal', 'bound'): ('1:applied', '1:applied', 'n/a', 'n/a'),
    ('journal', 'deleted'): ('1:blocked', '1:blocked', 'n/a', 'n/a'),
    ('journal', 'file'): ('1:blocked', '1:blocked', 'n/a', 'n/a'),
    ('journal', 'link'): ('1:blocked', '1:blocked', 'n/a', 'n/a'),
    ('deferred_resource', 'normal'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('deferred_resource', 'empty'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_resource', 'bound'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('deferred_resource', 'deleted'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_resource', 'file'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_resource', 'link'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_priority', 'normal'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('deferred_priority', 'empty'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_priority', 'bound'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('deferred_priority', 'deleted'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_priority', 'file'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_priority', 'link'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_recovery', 'normal'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('deferred_recovery', 'empty'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_recovery', 'bound'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('deferred_recovery', 'deleted'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_recovery', 'file'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('deferred_recovery', 'link'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('retry_failed', 'normal'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('retry_failed', 'empty'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('retry_failed', 'bound'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('retry_failed', 'deleted'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('retry_failed', 'file'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('retry_failed', 'link'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('blocked', 'normal'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('blocked', 'empty'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('blocked', 'bound'): ('1:applied', '1:applied', '1:superseded', '1:superseded'),
    ('blocked', 'deleted'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('blocked', 'file'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('blocked', 'link'): ('1:superseded', '1:superseded', '1:superseded', '1:superseded'),
    ('blocked_final', 'normal'): ('0:blocked', '0:blocked', '0:blocked', '0:blocked'),
    ('blocked_final', 'empty'): ('0:blocked', '0:blocked', '0:blocked', '0:blocked'),
    ('blocked_final', 'bound'): ('0:blocked', '0:blocked', '0:blocked', '0:blocked'),
    ('blocked_final', 'deleted'): ('0:blocked', '0:blocked', '0:blocked', '0:blocked'),
    ('blocked_final', 'file'): ('0:blocked', '0:blocked', '0:blocked', '0:blocked'),
    ('blocked_final', 'link'): ('0:blocked', '0:blocked', '0:blocked', '0:blocked'),
    ('superseded', 'normal'): ('0:superseded', '0:superseded', '0:superseded', '0:superseded'),
    ('superseded', 'empty'): ('0:superseded', '0:superseded', '0:superseded', '0:superseded'),
    ('superseded', 'bound'): ('0:superseded', '0:superseded', '0:superseded', '0:superseded'),
    ('superseded', 'deleted'): ('0:superseded', '0:superseded', '0:superseded', '0:superseded'),
    ('superseded', 'file'): ('0:superseded', '0:superseded', '0:superseded', '0:superseded'),
    ('superseded', 'link'): ('0:superseded', '0:superseded', '0:superseded', '0:superseded'),
    ('applied', 'normal'): ('0:applied', '0:applied', 'n/a', 'n/a'),
    ('applied', 'empty'): ('0:applied', '0:applied', 'n/a', 'n/a'),
    ('applied', 'bound'): ('0:applied', '0:applied', 'n/a', 'n/a'),
    ('applied', 'deleted'): ('0:applied', '0:applied', 'n/a', 'n/a'),
    ('applied', 'file'): ('0:applied', '0:applied', 'n/a', 'n/a'),
    ('applied', 'link'): ('0:applied', '0:applied', 'n/a', 'n/a'),
}


def _cells():
    for state in STATES:
        for inventory in INVENTORIES:
            for other in (False, True):
                if other and state in SAME_FAMILY_ONLY:continue
                for back in (False, True):
                    yield state, inventory, other, back


class GlobalWakeMatrix(GlobalWakeFixture):
    def setUp(self):
        super().setUp()
        self.base = self.now
        self.namespace = self.root
        self.aside = self.root.with_name(self.root.name + '-aside')
        self.project_aside = self.project.with_name(self.project.name + '-aside')

    # One cell's state, written by the product's writers.

    def _reset(self, cell):
        shutil.rmtree(self.selector)
        self.selector = selector.global_root(create=True)
        wake_root = self.tmp / ('wakes-' + '-'.join(map(str, cell)))
        wake_root.mkdir(mode=0o700)
        self.queue = runtime.wake_queue(wake_root, wall=lambda: self.now)
        self.train_calls.clear()
        self.now = self.base

    def _batch(self, family):
        project = read.eligible_projects()[0]
        batch, _ = rules.select_training_batch(read.collect_gold_cases([project]), set())
        refs, evidence, job_id, _ = selector._batch_metadata(project, batch)
        if family != project['family']:
            job_id = rules.CYCLE_PREFIX + rules.sha256_json([family, evidence])[:20]
        return project, batch, refs, evidence, job_id

    def _write(self, state, family, stamp):
        project, batch, refs, evidence, job_id = self._batch(family)
        groot = self.selector
        ensure = lambda: selector._ensure_job_rows(groot, job_id, family, refs, evidence, project['view'], stamp)
        if state == 'none':
            return None
        if state == 'journal':
            with self.assertRaises(Interrupted):
                self.cycle(now=stamp, fault=self._stop_at('prepared'))
        elif state == 'applied':
            self.assertEqual(self.cycle(now=stamp)['status'], 'applied')
        elif state == 'receipt':
            self.released.run(RELEASE_FINISHED_CHILD, json.dumps([
                str(groot), job_id, family, refs, evidence, project['view'], stamp, batch, str(self.coord.root),
                SYNTHETIC_TRAINER, False,
                {key: str(project[key]) if key == 'ns_root' else project[key]
                 for key in ('policy', 'model_sha', 'base_sha', 'ns_root')}]))
        elif state == 'trained':
            ensure()
            folder = groot / 'cycles' / job_id
            folder.mkdir(mode=0o700, parents=True)
            artifact = folder / 'candidate.artifact'
            artifact.write_bytes(b'matrix-head')
            artifact.chmod(0o600)
            selector._persist_trained_evidence(groot, job_id, artifact, selector._hash(artifact), project['policy'],
                                               refs, evidence, stamp)
        else:
            self._write_ledger(state, job_id, ensure, stamp)
        self.train_calls.clear()
        return job_id

    def _write_ledger(self, state, job_id, ensure, stamp):
        groot = self.selector
        ensure()
        if state in DEFERRALS:
            selector._record_train_error(groot, job_id, ResourceDeferred(DEFERRALS[state]), stamp)
        elif state in ('retry_failed', 'blocked'):
            for attempt in range(1 if state == 'retry_failed' else 3):
                if attempt:ensure()
                selector._record_train_error(groot, job_id, ValueError('trainer_failed'), stamp)
        elif state == 'blocked_final':
            selector._record_fenced(groot, job_id, stamp)
        elif state == 'superseded':
            with selector._db(groot) as db:
                selector._supersede_obsolete_jobs(db, [job_id], stamp)

    # One cell's inventory.

    def _fillers(self):
        return [self.namespace.parent / f'-filler-{index:04d}' for index in range(read.MAX_LIVE_SELECTION_DIRS)]

    def _change(self, inventory):
        if inventory == 'bound':
            for path in self._fillers():path.mkdir(mode=0o700)
        elif inventory == 'deleted':
            self.project.rename(self.project_aside)
        elif inventory in ('empty', 'file', 'link'):
            self.namespace.rename(self.aside)
            if inventory == 'file':
                self.namespace.write_text('not a namespace')
            elif inventory == 'link':
                os.symlink(self.namespace.with_name('gone'), self.namespace)

    def _restore(self, inventory):
        if inventory == 'bound':
            for path in self._fillers():path.rmdir()
        elif inventory == 'deleted':
            self.project_aside.rename(self.project)
        elif inventory in ('empty', 'file', 'link'):
            if os.path.lexists(self.namespace):os.unlink(self.namespace)
            self.aside.rename(self.namespace)

    # The drive and its invariants.

    def _drive(self):
        runs = 0
        for _ in range(PASS_LIMIT):
            owed = recovery.reconcile_wake(self.queue, self.now)
            rows = self.queue.pending()
            self.assertTrue(all(row['due'] > self.now for row in rows), rows)
            if not rows:
                if not owed:return runs
                self.advance(rules.CHECK_INTERVAL_SECONDS)
                continue
            self.advance(min(row['due'] for row in rows) - self.now)
            runs += self.dispatch()['runs']
            left = self.queue.pending()
            self.assertTrue(all(rules.CHECK_INTERVAL_SECONDS >= row['due'] - self.now > 0 for row in left), left)
        self.fail(f'not settled within {PASS_LIMIT} passes: {self.ledger()} {self.queue.pending()}')

    def _status(self, job_id):
        if job_id is None or not (self.selector / rules.DATABASE_NAME).is_file():return '-'
        row = self.calls('SELECT status FROM global_jobs WHERE job_id=?', (job_id,))
        return row[0][0] if row else '-'

    def _run(self, cell):
        state, inventory, other, back = cell
        self._reset(cell)
        family = 'd' * 64 if other else read.eligible_projects()[0]['family']
        # The fresh gold is the cell's own batch: the trainer always succeeds, so it trains at most once.
        job_id = self._write(state, family, self.base + BACK if back else self.base)
        self._change(inventory)
        try:
            runs = self._drive()
        finally:
            self._restore(inventory)
        # Nothing owed is the end: a second drive is idle at once.
        self.assertEqual((self._drive(), self.queue.pending()), (0, []))
        return f'{runs}:{self._status(job_id)}'

    def test_every_cell_wakes_later_and_settles(self):
        observed = {}
        for cell in _cells():
            with self.subTest(cell=cell):
                observed[cell] = self._run(cell)
        expected = {}
        columns = [(False, False), (False, True), (True, False), (True, True)]
        for (state, inventory), values in OUTCOMES.items():
            for (other, back), value in zip(columns, values):
                if value != 'n/a':expected[(state, inventory, other, back)] = value
        self.assertEqual(observed, expected)
