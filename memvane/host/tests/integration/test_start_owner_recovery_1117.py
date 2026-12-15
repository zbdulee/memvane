"""A hook's owner start passes the Selector's durable recovery obligation to the timer."""

import json
import os
import subprocess
import sys
from unittest import mock

from memvane.host import host_response as response
from memvane.learning.context_learning import global_selector as selector
from memvane.learning.context_learning import global_selector_apply as apply
from memvane.runtime import api as runtime
from tests.support.case import FixtureCase


class StartOwnerRecovery(FixtureCase):
    def start(self):
        # The fixture guard stops every real read; the timer spawn itself stays a recorded call.
        with mock.patch.object(runtime, 'hook_wake') as wake, mock.patch.dict(os.environ):
            os.environ.pop('QMD_SETUP_GUARD_FIXTURE', None)
            os.environ.pop('QMD_RUNTIME_DISPATCH', None)
            response._start_owner()
        return wake.call_args_list

    def test_hook_start_recovers_only_with_a_pending_selector_obligation(self):
        self.assertEqual(self.start(), [mock.call()])
        groot = selector.global_root(create=True)
        pending = apply.write_schedule(groot, next_check=1796330000.)
        self.assertTrue(pending['reconcilePending'])
        self.assertEqual(self.start(), [mock.call(recover=True)])
        apply.write_schedule(groot, complete_scan_seq=pending['scheduleSeq'], pending=False)
        self.assertEqual(self.start(), [mock.call()])

    def test_hook_hint_does_not_load_the_selector(self):
        groot = selector.global_root(create=True)
        apply.write_schedule(groot, next_check=1796330000.)
        program = ('import json, sys\n'
                   'from memvane.learning.api import run_automatic_learning\n'
                   'answer = run_automatic_learning(global_selector=True)\n'
                   'print(json.dumps([answer, sorted(m for m in sys.modules if m.startswith("memvane.learning"))]))\n')
        env = {key: value for key, value in os.environ.items() if key != 'QMD_SETUP_GUARD_FIXTURE'}
        out = subprocess.run([sys.executable, '-B', '-c', program], env=env, check=True, capture_output=True,
                             text=True, encoding='utf8', timeout=60).stdout
        answer, loaded = json.loads(out)
        self.assertEqual(answer, True)
        self.assertEqual(loaded, ['memvane.learning', 'memvane.learning.api', 'memvane.learning.context_learning',
                                  'memvane.learning.context_learning.global_selector_hint'])
