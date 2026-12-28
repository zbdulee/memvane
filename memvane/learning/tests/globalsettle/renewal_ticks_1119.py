"""Timer ticks beside a renewal a newer version owns: project A cannot settle, project B is independent.

The states come from the released writer (``_stage_unsettled_renewal``); every pass here is opened by the
periodic check, never by a direct call. Trainer, clock and renewal spawn are the fixture's.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from memvane.journal.api import select_route, verify_selected_route_for_write
from memvane.kernel import memvane_version
from memvane.learning import selector_maintenance
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.learning.context_learning import global_selector_recovery as recovery
from memvane.learning.context_learning import global_selector_sweep as sweep
from memvane.learning.context_learning import global_selector_wake as wake
from memvane.learning.context_learning.global_selector_hint import SCHEDULE_NAME
from memvane.learning.tests.history import test_selector_historical_world_1118 as world
from memvane.learning.tests.integration.global_tick_fixture import ready_host, sweeping
from memvane.runtime.types import WakeRetry
from tests.support import fake_provider
from tests.support.project import Project

DAY = 86400


class Ticks:
    def __init__(self, case, data):
        self.case, self.data = case, data
        self.other = Path(data['other_project'])
        self.prior = case.ledger()[-1][0]
        self.passes, self.requests, self.waits = [], [], []
        self.edits = 1
        run = case.product_run

        def counted(**kw):
            result = run(**kw)
            self.passes.append(result.reason if isinstance(result, WakeRetry) else result['status'])
            return result
        case.product_run = counted

    def tick(self, count=1, every=15):
        """``count`` periodic checks and the passes they open: how many passes."""
        from memvane.diagnostics import api as diagnostics
        case, before, emit = self.case, len(self.passes), diagnostics.emit

        def seen(event, **fields):
            if fields.get('phase') == 'sweep':self.waits.append(fields)
            return emit(event, **fields)

        with sweeping(), patch.object(diagnostics, 'emit', seen), \
                patch.object(selector_maintenance, 'request', side_effect=lambda *a, **k: self.requests.append(k)):
            for _ in range(count):
                recovery.reconcile_wake(case.queue, case.now)
                if case.queue.pending():case.dispatch()
                case.advance(every)
        return len(self.passes) - before

    def job(self, job_id=None):
        return self.case.calls('SELECT * FROM global_jobs WHERE job_id=?', (job_id or self.prior,))[0]

    def statuses(self):
        return ['A' + row[1] if row[0] == self.prior else row[1] for row in self.case.ledger()]

    def due_in(self):
        due = self.case.ledger_due()
        return None if due is None else due - self.case.now

    def schedule_bytes(self):
        return (self.case.selector / SCHEDULE_NAME).read_bytes()

    def targets(self):
        return [Path(root) for root, _project in sweep.sweep_state(self.case.selector)['targets']]

    def new_gold(self):
        """One new case of B through the real Teacher; the project worker hands it to the Selector."""
        case = self.case
        case.proj_b = Project(self.other, 'fixture-b', ())
        case.built_b = SimpleNamespace(state=Path(select_route(str(self.other), action='update')['journalPath']).parent)
        case.edits_b = self.edits
        self.edits += 1
        case.capture_b()
        with ready_host():return case.run_project(self.other)

    def settle_renewals(self):
        """The newer bundle comes back and finishes both renewals; the returned context runs as that version."""
        case, newer = self.case, world._ahead(self.case, 2)

        def installed(host, version, _marker):
            return case.home / ('.' + host) / 'plugins/cache/memvane-marketplace/memvane' / version
        with patch.object(case, 'bundle', side_effect=installed):
            case.select(host='claude', version=newer, marker='pending-renewal-target')
        running = patch.object(memvane_version, 'plugin_version', return_value=newer)
        with running:
            due = int(case.now + 7200) * 10**9
            case.assertEqual(world._request_renewal(case, due), 'spawned')
            with patch.object(case, 'project', self.other):
                case.assertIn(world._request_renewal(case, due), ('spawned', 'skipped'))
        return running


def raise_writer_floor(ticks):
    """The journal's writer floor refuses the running version: the renewal cannot even be requested."""
    case = ticks.case
    with closing(sqlite3.connect(case.decision['journalPath'], isolation_level=None)) as db:
        db.execute('UPDATE selection SET writer_floor=? WHERE id=1', (world._ahead(case, 2),))
    with case.assertRaisesRegex(ValueError, 'writer_floor'):
        verify_selected_route_for_write(case.decision)


def wait_for_retry(ticks):
    """A's open job failed once and waits three hours for its retry."""
    case = ticks.case
    with selector._db(case.selector) as db:
        db.execute("UPDATE global_jobs SET status='retry_failed',attempts=1,failures=1,retry_at=?,reason='trainer_failed' "
                   'WHERE job_id=?', (case.now + 10800, ticks.prior))
    for name in ('train.json', 'resume/cursor.json'):
        (case.selector / 'cycles' / ticks.prior / name).unlink(missing_ok=True)


def _first_day(ticks):
    """S07, S02, S30 and S33: B trains in the first pass, then nothing repeats for a day."""
    case, before = ticks.case, ticks.job()
    case.assertEqual(ticks.tick(8), 1, ticks.passes)
    case.assertEqual((ticks.passes, len(case.train_calls)), (['applied'], 1))
    case.assertEqual(case.calls('SELECT project_root FROM global_consumption'), [(str(ticks.other),)])
    case.assertEqual(ticks.job(), before)
    case.assertEqual(ticks.targets(), [case.root])
    schedule, waits = ticks.schedule_bytes(), len(ticks.waits)
    case.assertEqual((waits, ticks.waits[0]['namespaces']), (1, 1))
    since = wake.waiting_since(case.selector)
    case.assertEqual(ticks.tick(20), 0)
    case.assertEqual((ticks.schedule_bytes(), len(ticks.waits)), (schedule, waits))
    return since


def trained(case, data, prepare=None, reason=None):
    ticks = Ticks(case, data)
    with patch.object(memvane_version, 'plugin_version', return_value=data['version']):
        apply.write_schedule(case.selector, next_check=case.now)
        if prepare is not None:prepare(ticks)
        since = _first_day(ticks)
        case.assertEqual(ticks.waits[0]['reason'], reason)
        case.assertEqual(bool(ticks.requests), reason == 'renewal_requested')
        retries = prepare is wait_for_retry
        # A day later one pass looks again; a retry of A's own job is not possible while A cannot be read.
        case.assertLessEqual(ticks.tick(25, 3600), 2 if retries else 1)
        case.assertEqual((len(case.train_calls), wake.waiting_since(case.selector)), (1, since))
        # S08: B's new gold releases the hold although A still waits.
        case.assertEqual(ticks.new_gold()['status'], 'global_selector_scheduled')
        case.assertEqual((ticks.tick(4), len(case.train_calls)), (1, 2))
        case.assertEqual(ticks.statuses().count('applied'), 2)
        case.assertEqual(wake.waiting_since(case.selector), since)
    # S09 and S04: the settled renewal leaves the sweep's list, which releases the rest.
    with ticks.settle_renewals():
        ticks.tick(6)
        ticks.tick(8, 10800)
    case.assertEqual((ticks.targets(), wake.waiting_since(case.selector), ticks.due_in()), ([], None, None))
    # A retrying job without evidence gives way to the batch that now also replays B's cases, as always.
    case.assertEqual(ticks.statuses(), ['Asuperseded', 'applied', 'applied', 'applied'] if retries
                     else ['Aapplied', 'applied', 'applied'])
    case.assertEqual(len(case.train_calls), 3 if retries else 2)


def provider_identity(case, data):
    """S28: the shared provider's identity changes, so B leaves the inventory too, and comes back."""
    import gc
    ticks = Ticks(case, data)
    providers = [item for item in gc.get_objects() if isinstance(item, fake_provider.FixtureProvider)]
    with patch.object(memvane_version, 'plugin_version', return_value=data['version']):
        apply.write_schedule(case.selector, next_check=case.now)
        for item in providers:item.change_identity(True)
        with case.assertRaisesRegex(ValueError, 'provider_identity_changed'):
            verify_selected_route_for_write(case.decision)
        case.assertEqual(ticks.tick(28), 1)
        case.assertEqual((len(case.train_calls), ticks.requests, ticks.targets()), (0, [], [case.root]))
        case.assertEqual(ticks.waits[0]['reason'], 'provider_identity_changed')
        for item in providers:item.change_identity(False)
    with ticks.settle_renewals():
        ticks.tick(6)
        ticks.tick(8, 10800)
    case.assertEqual((ticks.statuses(), len(case.train_calls)), (['Aapplied', 'applied'], 1))


def journal(case, data):
    """S10, S11 and S12: A's journal keeps the single apply slot; B trains once and waits for it."""
    ticks = Ticks(case, data)
    before = apply.read_journal(case.selector)
    with patch.object(memvane_version, 'plugin_version', return_value=data['version']):
        apply.write_schedule(case.selector, next_check=case.now)
        case.assertEqual(ticks.tick(28), 1)
        case.assertEqual((ticks.passes, ticks.statuses(), len(case.train_calls)),
                         (['apply_deferred'], ['Atrained', 'trained'], 1))
        case.assertEqual(ticks.tick(25, 3600), 1)
        case.assertEqual(ticks.new_gold()['status'], 'global_selector_scheduled')
        case.assertEqual((ticks.tick(4), len(case.train_calls)), (1, 1))
        case.assertEqual(apply.read_journal(case.selector), before)
    with ticks.settle_renewals():
        ticks.tick(6)
        ticks.tick(8, 10800)
    case.assertEqual((ticks.statuses(), len(case.train_calls)), (['Aapplied', 'applied', 'applied'], 2))
    case.assertIsNone(ticks.due_in())


def mixed(case, data):
    """I24 (S13, S14): the open batch holds A's and B's fresh cases; only B can be read."""
    ticks = Ticks(case, data)
    pending = data['boundary'] == 'pointer_committed'
    consumed = lambda: case.calls('SELECT project_root,count(*) FROM global_consumption GROUP BY project_root ORDER BY project_root')
    first = (str(case.project), 1)  # The batch applied before the mixed one.
    held = apply.read_journal(case.selector) if pending else None
    with patch.object(memvane_version, 'plugin_version', return_value=data['version']):
        with patch.object(case, 'project', ticks.other):  # B's own renewal has finished under this version.
            case.assertEqual(world._request_renewal(case, int(case.now + 3600) * 10**9), 'spawned')
        apply.write_schedule(case.selector, next_check=case.now)
        case.assertEqual(ticks.tick(28), 1)
        case.assertEqual((ticks.passes, len(case.train_calls)), (['apply_deferred' if pending else 'applied'], 1))
        case.assertEqual(ticks.statuses(), ['applied', 'Atrained', 'trained' if pending else 'applied'])
        case.assertEqual(consumed(), [first] if pending else sorted([first, (str(ticks.other), 1)]))
        if pending:case.assertEqual(apply.read_journal(case.selector), held)
    with ticks.settle_renewals():
        ticks.tick(6)
        ticks.tick(8, 10800)
    # The batch applied first consumes B's case, so the other one owes nothing and never trains again.
    case.assertEqual(consumed(), sorted([(str(case.project), 2), (str(ticks.other), 1)]))
    case.assertEqual((len(case.train_calls), ticks.due_in()), (1 if pending else 2, None))
    if not pending:
        case.assertEqual(ticks.statuses(), ['applied', 'Asuperseded', 'applied', 'applied'])
        return
    case.assertEqual(ticks.statuses(), ['applied', 'Aapplied', 'trained'])
    with patch.object(memvane_version, 'plugin_version', return_value=world._ahead(case, 2)):
        case.assertEqual(ticks.new_gold()['status'], 'global_selector_scheduled')
        ticks.tick(3, 10800)  # The handoff stamped the wall's due; the next pass closes the row.
    case.assertEqual((ticks.statuses(), len(case.train_calls)), (['applied', 'Aapplied', 'superseded', 'applied'], 2))


CELLS = {
    'plain': lambda case, data: trained(case, data, reason='renewal_requested'),
    'floor': lambda case, data: trained(case, data, raise_writer_floor, 'writer_floor'),
    'retry': lambda case, data: trained(case, data, wait_for_retry, 'renewal_requested'),
    'provider': provider_identity,
    'journal': journal,
    'mixed': mixed,
}
