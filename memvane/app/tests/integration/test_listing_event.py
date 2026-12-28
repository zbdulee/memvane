"""The next proved dispatch records the failure claimed by the runtime."""
import json
from unittest.mock import patch

from memvane.app import runtime_dispatch as dispatch
from memvane.runtime import api as runtime
from tests.support.case import FixtureCase


class ListingEvent(FixtureCase):
    def test_one_event_records_a_failed_listing(self):
        target = {'terminal': False, 'installId': '1'*32, 'journalPath': str(self.home / 'journal.sqlite')}
        failure = {'reason': 'host_listing_failed', 'failures': 1, 'ms': 128}
        with patch.object(dispatch, 'resolve', return_value=target), \
                patch.object(dispatch, '_run_target', return_value={'state': 'drained'}), \
                patch.object(runtime, 'background_bundle') as bundle:
            # The real once-only claim is exercised in the runtime inventory tests.
            bundle.return_value.take_listing_failure.side_effect = [failure, None, None]
            for _ in range(3):
                dispatch.run('laya-compile', str(self.home))
        rows = [json.loads(line) for line in (self.home / 'events.jsonl').read_text().splitlines()]
        self.assertEqual(sum(row['event'] == 'wake.compile' for row in rows), 3)
        events = [row for row in rows if row['event'] == 'runtime.bundle']
        self.assertEqual(len(events), 1)
        self.assertEqual({key: events[0][key] for key in failure}, failure)
        self.assertEqual(events[0]['outcome'], 'unavailable')
