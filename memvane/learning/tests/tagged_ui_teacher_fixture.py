"""Drive the release teacher through park, replay and pre-send exhaustion."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from unittest import mock

from memvane.learning.context_learning import default_teacher, general_gold_ledger as ledger
from memvane.learning.context_learning import general_teacher, shared as released_shared, teacher_hosts
from memvane.learning.tests.integration.test_teacher_parked_122 import Parked


def main(state):
    fixture = Parked('test_t1_2_next_pass_commits_without_a_call_even_with_no_queued_case')
    fixture.setUp()
    route = {'journalPath': str(state / 'journal.sqlite3'), 'installId': 'e' * 32}
    try:
        with mock.patch('memvane.journal.api.select_route', return_value=route), \
                mock.patch.object(general_teacher, '_emit', default_teacher._emit):
            fixture.park()
            (state / 'events.jsonl').replace(state / 'events.jsonl.1')
            fixture.run_pass()
            fixture.add('not-dispatched')
            with released_shared._db(fixture.root) as db:
                for _ in range(ledger.RETRY_LIMIT - 1):
                    ledger.add_retry(db, released_shared._project_key(fixture.project), 'not-dispatched')
            with mock.patch.object(teacher_hosts, 'invoke',
                                   side_effect=teacher_hosts.CallFailure('pre_send', 'local_spawn_failed')):
                fixture.run_pass()
            fixture.add('new-call')
            fixture.run_pass()
        print(json.dumps({'launches': fixture.runs('claude'), 'source': default_teacher.__file__}))
    finally:
        fixture.doCleanups()


if __name__ == '__main__':
    main(Path(sys.argv[1]))
