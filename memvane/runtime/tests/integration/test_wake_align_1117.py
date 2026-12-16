"""An owner's durable due on its wake: ``WakeQueue.snapshot`` then ``align``, guarded by revision."""

from unittest.mock import patch

from tests.support.case import FixtureCase
from memvane.runtime import runtime_work as runtime
from memvane.runtime.types import WakeRetry

KIND, TARGET = 'global-selector', '/synthetic/global'


class WakeAlign(FixtureCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / 'state'
        self.root.mkdir(mode=0o700)
        self.now = 1000.
        self.queue = runtime.WakeQueue(self.root, wall=lambda: self.now)

    def row(self):
        row, = [item for item in self.queue.pending() if item['kind'] == KIND]
        return row

    def claim(self):
        with self.queue.connect() as db:
            db.execute("UPDATE wakes SET status='running' WHERE kind=?", (KIND,))

    def settle(self, done):
        claimed = self.row()
        claimed['revision'] = self.claimed
        with self.queue.connect() as db:
            runtime._settle_row(db, self.root, claimed, runtime.wake_policy.settle(
                0, done=done, now=self.now, kind=KIND), None, self.now)

    def test_a_pending_row_moves_to_the_owner_due_either_way(self):
        self.queue.offer(KIND, TARGET, delay=5000)
        for due in (1100., 9000., 1100.):
            seen = self.queue.snapshot(KIND, TARGET)
            self.assertEqual(self.queue.align(KIND, TARGET, due, seen=seen), 'aligned')
            self.assertEqual(self.row()['due'], due)

    def test_an_offer_after_the_read_keeps_its_earlier_due(self):
        self.queue.offer(KIND, TARGET, delay=5000)
        seen = self.queue.snapshot(KIND, TARGET)
        self.queue.offer(KIND, TARGET, delay=10, earliest=True)
        self.assertEqual(self.queue.align(KIND, TARGET, 9000., seen=seen), 'existing')
        self.assertEqual((self.row()['due'], self.row()['reason']), (1010., runtime.NEW_INPUT_REASON))
        # A due earlier than the newer offer still pulls it.
        self.assertEqual(self.queue.align(KIND, TARGET, 1005., seen=seen), 'existing')
        self.assertEqual(self.row()['due'], 1005.)

    def test_a_new_input_is_kept_until_its_owner_pass_aligns_it(self):
        self.queue.offer(KIND, TARGET, delay=5000)
        self.queue.offer(KIND, TARGET, delay=10, earliest=True)
        seen = self.queue.snapshot(KIND, TARGET)
        self.assertEqual(self.queue.align(KIND, TARGET, 9000., seen=seen), 'existing')
        self.assertEqual(self.row()['due'], 1010.)
        self.assertEqual(self.queue.align(KIND, TARGET, 9000., seen=seen, own=True), 'aligned')
        self.assertEqual((self.row()['due'], self.row()['reason']), (9000., None))

    def test_a_running_row_is_aligned_only_by_its_own_pass(self):
        self.queue.offer(KIND, TARGET)
        self.claimed = self.row()['revision']
        seen = self.queue.snapshot(KIND, TARGET)
        self.claim()
        self.assertEqual(self.queue.align(KIND, TARGET, 4000., seen=seen), 'existing')
        self.assertEqual((self.row()['status'], self.row()['due']), ('running', 1000.))
        self.assertEqual(self.queue.align(KIND, TARGET, 4000., seen=seen, own=True), 'aligned')
        self.settle(True)
        row = self.row()
        self.assertEqual((row['status'], row['due'], row['attempts']), ('pending', 4000., 0))
        self.assertNotEqual(row['revision'], self.claimed)

    def test_an_input_during_the_pass_survives_its_ack(self):
        self.queue.offer(KIND, TARGET)
        self.claimed = self.row()['revision']
        seen = self.queue.snapshot(KIND, TARGET)
        self.claim()
        self.queue.offer(KIND, TARGET, delay=30, earliest=True)
        self.assertEqual(self.queue.align(KIND, TARGET, 4000., seen=seen, own=True), 'existing')
        self.settle(True)
        row = self.row()
        self.assertEqual((row['status'], row['due'], row['reason']), ('pending', 1030., runtime.NEW_INPUT_REASON))

    def test_a_past_due_floor_never_moves_a_row_already_due(self):
        self.queue.offer(KIND, TARGET, delay=1)
        for _ in range(3):
            seen = self.queue.snapshot(KIND, TARGET)
            self.now += .5
            self.assertEqual(self.queue.align(KIND, TARGET, self.now + 1, seen=seen, low=900.), 'aligned')
            self.assertEqual(self.row()['due'], 1001.)

    def test_a_retry_due_is_kept_outside_its_pass_unless_past_the_horizon(self):
        self.queue.offer(KIND, TARGET)
        self.claimed = self.row()['revision']
        self.claim()
        self.settle(WakeRetry('global_contributor_unverified', 600))
        seen = self.queue.snapshot(KIND, TARGET)
        self.assertEqual(self.queue.align(KIND, TARGET, self.now + 1, seen=seen), 'existing')
        self.assertEqual(self.row()['due'], 1600.)
        self.now -= 2 * runtime.MAX_OFFER_DELAY
        self.assertEqual(self.queue.align(KIND, TARGET, self.now + 1, seen=seen), 'existing')
        self.assertEqual((self.row()['due'], self.row()['reason']), (self.now + 1, 'global_contributor_unverified'))

    def test_an_overflow_row_is_pulled_and_aligned_exactly_only_by_its_pass(self):
        with patch.object(runtime, 'MAX_WAKES', 2):
            self.queue.offer('laya-sync', '/synthetic/a', now=self.now)
            self.queue.offer('laya-sync', '/synthetic/b', now=self.now)
            self.assertEqual(self.queue.align(KIND, TARGET, 5000., seen=self.queue.snapshot(KIND, TARGET)), 'retained')
            seen = self.queue.snapshot(KIND, TARGET)
            self.assertEqual(seen['overflow'], 5000.)
            self.queue.align(KIND, TARGET, 8000., seen=seen)
            self.assertEqual(self.queue.snapshot(KIND, TARGET)['overflow'], 5000.)
            self.queue.align(KIND, TARGET, 3000., seen=seen)
            self.assertEqual(self.queue.snapshot(KIND, TARGET)['overflow'], 3000.)
            self.queue.align(KIND, TARGET, 8000., seen=self.queue.snapshot(KIND, TARGET), own=True)
            self.assertEqual(self.queue.snapshot(KIND, TARGET)['overflow'], 8000.)
