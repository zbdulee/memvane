"""Selected-install renewal and account scan recovery across their own writes."""
import os
import shutil
from unittest.mock import patch

from memvane.journal.api import ledger_read_json
from memvane.kernel import memvane_version
from memvane.learning import selector_maintenance as owner
from memvane.learning import selector_renewal_observation as observation
from memvane.learning.context_learning import global_selector as selector, global_selector_apply as apply
from memvane.learning.context_learning import learning_profile, project_scope
from memvane.learning.tests.integration.global_admission_fixture import GlobalWakeFixture, Interrupted
from memvane.runtime.api import sync_owner


class RenewalScanSettlement(GlobalWakeFixture):
    def _request(self, decision):
        with sync_owner(decision['storePath'], wait=True) as held:
            return owner._request_owned(decision, held, force=False, origin='global')

    def _finish_requested_renewal(self, decision, boundary):
        path = self.state / owner.REQUEST_FILE
        with patch.object(owner.subprocess, 'Popen') as spawn:
            self.assertEqual(self._request(decision), {'status': 'spawned'})
            spawn.assert_called_once()
            env = spawn.call_args.kwargs['env']
        options = {key: env[key] for key in ('MEMVANE_SELECTOR_REQUEST_NS', 'MEMVANE_SELECTOR_REQUEST_ORIGIN')}
        result = owner._record_request_result

        def stop(*args, **kwargs):
            if boundary == 'after_result':
                result(*args, **kwargs)
            raise Interrupted()

        with patch.dict(os.environ, options):
            if boundary in ('before_result', 'after_result'):
                with patch.object(owner, '_record_request_result', side_effect=stop):
                    with self.assertRaises(Interrupted):
                        owner.run(self.project, force=True)
                self.assertFalse((self.root / learning_profile.RENEWAL).exists())
                self.assertEqual(observation.verdict(decision), observation.PUBLISH_PENDING)
                first = (self.root / project_scope.NAME).read_bytes()
                owner.run(self.project, force=True)
                self.assertEqual((self.root / project_scope.NAME).read_bytes(), first)
            else:
                owner.run(self.project, force=True)
            completed = path.read_bytes()
            row = ledger_read_json(path)
            self.assertEqual((row['failures'], row['retryAfterNs']), (0, 0))
            self.assertEqual(observation.verdict(decision), 'renewed')
            owner.run(self.project, force=False)
            self.assertEqual(path.read_bytes(), completed)

        with patch.object(owner.subprocess, 'Popen') as spawn:
            self.assertEqual(self._request(decision), {'status': 'skipped'})
            spawn.assert_not_called()

    def _finish_account_scan(self, boundary):
        scheduled = selector._finish_schedule

        def stop(*args, **kwargs):
            if boundary == 'after_scan':
                scheduled(*args, **kwargs)
            raise Interrupted()

        if boundary in ('before_scan', 'after_scan'):
            with patch.object(selector, '_finish_schedule', side_effect=stop):
                with self.assertRaises(Interrupted):
                    self.cycle(force_check=True)
            self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])
            pointer = apply.read_pointer(self.selector)
            self.assertEqual(self.cycle(force_check=True)['status'], 'no_new_gold')
            self.assertEqual(apply.read_pointer(self.selector), pointer)
        else:
            self.assertEqual(self.cycle(force_check=True)['status'], 'applied')
        self.assertEqual(self.calls("SELECT count(*) FROM global_jobs WHERE status='applied'"), [(1,)])
        self.assertEqual(self.calls('SELECT count(*) FROM global_consumption'), [(1,)])

    def test_renewal_result_survives_completion_and_scan_boundaries(self):
        # Each boundary selects a version newer than the enabled install, whatever version is released.
        major, minor, patch_level = (int(part) for part in self.version.split('.'))
        for index, boundary in enumerate(('before_result', 'after_result', 'before_scan', 'after_scan'), 1):
            with self.subTest(boundary=boundary):
                version = '%d.%d.%d' % (major, minor, patch_level + index)
                shutil.rmtree(self.selector)
                self.selector = selector.global_root(create=True)
                self.select(host='claude', version=version, marker='renewal-scan-settlement')
                begins = len(self.train_calls)
                start_ns = int(self.now + 3600 * index) * 10**9
                with patch.object(memvane_version, 'plugin_version', return_value=version), \
                        patch.object(owner.time, 'time_ns', return_value=start_ns):
                    decision = owner._selected_route(self.project)
                    self._finish_requested_renewal(decision, boundary)
                    self.assertEqual(project_scope._envelope(self.root)['binding']['installations'][0]['version'],
                                     version)
                    self._finish_account_scan(boundary)
                self.assertEqual(len(self.train_calls), begins + 1)
