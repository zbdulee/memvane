"""Retroactive review inventory, recovery and paid-call counts on real writer fixtures."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from unittest import mock

from memvane.settings import types as settings_types
from memvane.wiki.card import api as wiki_card
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import VERIFY_VERDICT_KIND
from memvane.wiki.verify import api as verify
from memvane.wiki.verify import wiki_verify_worker as worker
from memvane.wiki.verify.tests.recheck_support import RecheckCase, _run_tagged_python
from memvane.wiki.verify.tests.support import (
    CARD_REL,
    FAIL,
    HASH,
    INCONCLUSIVE,
    PASS,
    SOURCE,
    SOURCE_REL,
)


class RetroactiveRecheckTests(RecheckCase):
    def test_released_inconclusive_overrides_a_disabled_generation_marker(self):
        _, first_job = self._publish_real_card(review=False)
        args = {'root': str(self.root), 'job': first_job, 'config': self.config(),
                'verdict': {**INCONCLUSIVE, 'claims': [{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}]}}
        old = _run_tagged_python('v1.1.16', f"""
import json
from pathlib import Path
from unittest.mock import patch
from memvane.wiki.engines import api as engines
from memvane.wiki.verify import api as verify
values = json.loads({json.dumps(args)!r})
root, config = Path(values['root']), values['config']
assert verify.enqueue_review(root, values['job'])
with patch.object(engines, 'run_extractor', return_value=(values['verdict'], None, 0)) as paid:
    verify.run(root, config, config['compile'])
print(json.dumps({{'source': verify.__file__, 'calls': paid.call_count}}))
""")
        self.assertEqual(old['calls'], 1)
        original, = self.rows()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.latest_generation(CARD_REL)['reviewState'], 'unreviewed_disabled')
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
        config = self.config(extractor={'builtins': ['codex']}, verify={'builtins': ['codex']})
        with mock.patch('memvane.runtime.api.provider_run') as paid:
            self.run_verify(config=config)
            paid.assert_not_called()
        self.assertEqual((self.rows(), self._transitions()), ([original], []))
        self.assert_status('generated')

    def test_upgrade_keeps_released_exhausted_raw_negative_as_history_only(self):
        image, job, _ = self._first_card_payload()
        data = [str(self.root), self.config(), job, image.decode(), INCONCLUSIVE]
        previous = _run_tagged_python('v1.1.16', f"""
import json
from pathlib import Path
from unittest.mock import patch
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify, wiki_verify_worker as worker
root, config, job, image, response = json.loads({json.dumps(data)!r})
root = Path(root)
wiki = root / '.memvane/wiki'
assert pipeline.publish_card(root, wiki, (root / job['targetPath']).relative_to(wiki), image).state == 'published'
assert verify.enqueue_review(root, job)
with patch.object(engines, 'run_extractor', return_value=(response, None, 0)) as paid:
    with patch.object(worker, '_stale_after_verdict', side_effect=SystemExit('raw written')):
        try:
            verify.run(root, config, config['compile'])
        except SystemExit:
            pass
    with pipeline.open_pipeline(root) as store:
        for count in (2, 3, 4):
            [row] = store.claim_verify_batch(2**31 - 1, 'dead-' + str(count), budget=1)['claimed']
            assert row['attempts'] == count
            if count < 4:
                assert store.recover_dead_claims('verify', is_alive=lambda _pid: False)['requeued'] == 1
    verify.run(root, config, config['compile'])
    print(json.dumps({{'source': verify.__file__, 'calls': paid.call_count}}))
""")
        self.assertEqual(previous['calls'], 1)
        released, = self.rows()
        self.assertEqual((released['state'], released['reason'], released['payload']['_verdict']['verdict']),
                         ('dropped', 'requeue_exhausted', 'inconclusive'))
        with mock.patch('memvane.runtime.api.provider_run') as paid:
            verify.reconcile_unreviewed(self.root, self.config())
            self.run_verify()
            self.run_verify()
            paid.assert_not_called()
        self.assertEqual((self.rows(), self._transitions()), ([released], []))
        self.assert_status('generated')
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['verdict'], 'inconclusive')

    def test_inventory_publishes_one_fixed_mixed_roster_before_any_paid_work(self):
        from memvane.wiki.verify import review_queue

        jobs = {}
        for name in ('one', 'two', 'three', 'stale', 'active', 'unproved', 'missing-quote'):
            target = f'.memvane/wiki/concepts/{name}.md'
            source = f'docs/{name}.md'
            claims = [] if name == 'missing-quote' else [{'sourcePath': source, 'quote': 'Durable claim'}]
            jobs[name] = self._publish_released_inconclusive(claims, target=target, source_rel=source)
        self.project.write_note('docs/stale.md', 'The original revision was superseded.\n')
        unproved = self.root / jobs['unproved']['targetPath']
        unproved.write_bytes(unproved.read_bytes() + b'\nA newer visible image with unproved ancestry.\n')
        self.assertTrue(verify.enqueue_review(self.root, jobs['active']))
        ready = review_queue._publish_current_plan

        def crash_after_publication(*args, **kwargs):
            self.assertTrue(ready(*args, **kwargs))
            raise OSError('interrupted before claim and source enqueue')

        with mock.patch('memvane.runtime.api.provider_run') as adapter, \
                mock.patch.object(review_queue, '_publish_current_plan', side_effect=crash_after_publication):
            with self.assertRaises(OSError):
                self.run_verify()
            adapter.assert_not_called()
        plan = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((plan['eligible'], sum(plan['excluded'].values()), plan['regularMax'], plan['retryMax']),
                         (3, 4, 6, 48))
        self.assertEqual((plan['regenerationExtractMax'], plan['regenerationFirstReviewMax']), (1, 1))
        logs = [item['plan'] for item in self.log() if item.get('event') == 'wiki.verify.retroactive.plan']
        logged, = logs
        self.assertEqual({key: plan[key] for key in logged}, logged)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source'), [])
            ordinary, = store.open_verify_jobs()
            self.assertEqual(ordinary['payload']['targetPath'], jobs['active']['targetPath'])
            self.assertEqual(ordinary['state'], 'queued')
        counts = []

        def invoke(*args, **kwargs):
            path = json.loads(kwargs['input'])['card']['path']
            response = INCONCLUSIVE if path == jobs['active']['targetPath'] else PASS
            return self._review_provider(iter((response,)), counts)(*args, **kwargs)

        with mock.patch('memvane.runtime.api.provider_run', side_effect=invoke), \
                mock.patch.object(worker, '_host_discard_state', return_value=(False, 'fixture inventory unavailable')):
            for _ in range(4):
                self.run_verify()
        current = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((current['planId'], current['eligible'], current['excluded']),
                         (plan['planId'], plan['eligible'], plan['excluded']))
        self.assertEqual((counts.count('inconclusive'), counts.count('pass'), len(self.rows())), (1, 3, 11))
        self.assertEqual(self._suppressions('verify_recheck').keys(),
                         {jobs[name]['targetPath'] for name in ('one', 'two', 'three', 'missing-quote')})
        self.assertIn('status: generated', (self.root / jobs['active']['targetPath']).read_text(encoding='utf-8'))

    def test_retroactive_resume_keeps_saved_pass_and_does_not_buy_it_again(self):
        claim = {'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}
        for point in ('R08', 'R11'):
            with self.subTest(point=point):
                self.setUp()
                self._publish_released_inconclusive([claim])
                counts = []
                invoke = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=invoke) as adapter:
                    if point == 'R08':
                        with mock.patch.object(worker, '_settle_negative_verdict',
                                               side_effect=OSError('after raw, before J2')):
                            with self.assertRaises(OSError):
                                self.run_verify()
                        self.assertEqual(len(self.rows()), 2)
                        self.run_verify()
                        self.assertEqual(adapter.call_count, 1)
                        with mock.patch.object(pipeline, 'publish_card', side_effect=SystemExit('before rename')):
                            with self.assertRaises(SystemExit):
                                self.run_verify()
                    else:
                        self.run_verify()

                        def changed(*args, **kwargs):
                            result = invoke(*args, **kwargs)
                            self.source.write_text('Temporary source edit.\n', encoding='utf-8')
                            return result

                        adapter.side_effect = changed
                        self.run_verify()
                        self.assertEqual((self.rows()[-1]['state'], self.rows()[-1]['reason']),
                                         ('deferred', 'publish_held'))
                        self.run_verify()
                        self.source.write_text(SOURCE, encoding='utf-8')
                    self.assert_status('generated')
                    self.assertEqual(self.rows()[-1]['payload']['_verdict']['verdict'], 'pass')
                    self.assertEqual((len(self.rows()), adapter.call_count, self._transitions()), (3, 2, []))
                    self.run_verify()
                    self.run_verify()
                self.assert_status('verified')
                self.assertEqual((len(self.rows()), counts, len(self._transitions())), (3, ['inconclusive', 'pass'], 1))

    def test_new_publish_does_not_inherit_the_old_retroactive_plan_member(self):
        job = self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        before = self.card.read_bytes()
        counts = []
        reply = self._review_provider(iter((PASS,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=reply):
            with mock.patch.object(worker, '_paid_verdict', side_effect=OSError('before provider')):
                with self.assertRaises(OSError):
                    self.run_verify()
            plan = pipeline.pipeline_summary(self.root)['recheckPlan']
            previous = self.rows()[-1]
            self.card.unlink()
            manifest = {'targetPath': CARD_REL, 'status': 'generated', 'action': 'created', 'sourceHash': HASH}
            self.assertTrue(verify.publish_first_card(self.root, self.root / '.memvane/wiki', job, before,
                                                      review=True, manifest=manifest))
            self.assertEqual(self.card.read_bytes(), before)
            new = self.rows()[-1]
            self.assertNotEqual(new['payload']['_publishOrigin'], previous['payload']['_publishOrigin'])
            self.run_verify()
            self.run_verify()
        self.assert_status('verified')
        self.assertEqual((len(self.rows()), counts, self._transitions()), (3, ['pass'], []))
        self.assertEqual(self.rows()[-2]['reason'], 'superseded')
        self.assertEqual(pipeline.pipeline_summary(self.root)['recheckPlan']['planId'], plan['planId'])

    def test_released_first_unavailability_recovers_only_with_live_no_candidate_evidence(self):
        for mode in ('unavailable', 'expired', 'bare_127'):
            with self.subTest(mode=mode):
                self.setUp()
                image, job, manifest = self._first_card_payload()
                args = {'root': str(self.root), 'job': job, 'manifest': manifest, 'image': image.decode(),
                        'config': self.config(), 'mode': mode}
                result = _run_tagged_python('v1.1.16', f"""
import json, os, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from memvane.wiki.verify import api as verify, wiki_verify_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace

values = json.loads({json.dumps(args)!r})
root, config, mode = Path(values['root']), values['config'], values['mode']
with workspace.card_write_lock(root), workspace.mutation_lock(root):
    assert verify.publish_first_card(root, root/'.memvane/wiki', values['job'], values['image'].encode(),
                                     review=True, manifest=values['manifest'])
if mode == 'bare_127':
    # The released adapter really tries to launch only this nonexistent path.
    os.environ['MEMVANE_EXTRACTOR_CLAUDE_BIN'] = str(root/'missing-fixture-cli')
    from subprocess import run
    def released_adapter(argv, **kwargs):
        assert Path(argv[1]).resolve().is_relative_to(Path.cwd())
        return run(argv, input=kwargs['input'], text=True, capture_output=True, check=False)
    seam = patch('memvane.runtime.api.provider_run', side_effect=released_adapter)
else:
    seam = patch.object(engines, 'resolve_extractor_argv', return_value=None)
with seam as boundary:
    worker.run(root, config, config['compile'])
    worker.run(root, config, config['compile'])
with pipeline.open_pipeline(root) as store:
    row, = store._conn.execute('SELECT state,reason,attempt_count,job_id FROM verify_jobs')
    result = dict(row)
    result['paidKeys'] = len(store.suppression_rows('paid_attempt'))
    if mode == 'expired':
        store.prune_terminal(time.time_ns() + 31*86400*10**9)
    result['remaining'] = store._conn.execute('SELECT COUNT(*) FROM verify_jobs').fetchone()[0]
print(json.dumps({{'source': worker.__file__, 'row': result, 'boundaryCalls': boundary.call_count}}))
""")
                recorded = result['row']
                self.assertEqual((recorded['state'], recorded['reason'], recorded['attempt_count']),
                                 ('dropped', 'requeue_exhausted', 2))
                self.assertEqual((recorded['remaining'], recorded['paidKeys']),
                                 (0 if mode == 'expired' else 1, int(mode == 'bare_127')))
                self.assertEqual(self._suppressions('verify_recheck'), {})
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider), \
                        mock.patch.object(worker, 'verification_environment', return_value='restored'):
                    self.run_verify()
                    self.assertEqual(counts, [])
                    report = verify.reconcile_unreviewed(self.root, self.config())
                    self.assertEqual(report['queued'], 1)
                    self.run_verify()
                    self.run_verify()
                    self.run_verify()
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    generation, = store.generation_records([CARD_REL])
                if mode == 'unavailable':
                    self.assert_status('verified')
                    self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 3))
                    self.assertEqual(generation['initialReviewJobId'], self.rows()[-2]['job_id'])
                else:
                    self.assert_status('generated')
                    self.assertEqual((counts, len(self.rows()), self._transitions()),
                                     (['inconclusive'], recorded['remaining'] + 1, []))
                    self.assertNotIn('initialReviewJobId', generation)

    def test_released_history_after_retention_cannot_become_an_automatic_first_verdict(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        outside = self.tmp / 'retired-visible-image.md'
        self.card.rename(outside)
        with pipeline.open_pipeline(self.root) as store:
            observed = time.time() + 91*86400
            self.assertEqual(store.prune_terminal(int(observed*10**9))['verifyJobs'], 1)
            store.prune_audit(int(observed*10**9))
            store.prune_absent_progress(lambda target: not (self.root / target).exists(), now=lambda: observed)
            generation, = store.generation_records([CARD_REL])
            self.assertNotIn('initialReviewJobId', generation)
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND), {})
        outside.rename(self.card)
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 1)
            pending, = self.rows()
            self.assertEqual(pending['payload']['reloadReason'], 'current_history_missing')
            self.run_verify()
            self.run_verify()
        self.assert_status('generated')
        self.assertEqual((len(self.rows()), counts, self._transitions()), (1, ['inconclusive'], []))

    def test_retroactive_plan_publishes_its_estimate_before_the_first_claim(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        old_id = self.rows()[0]['job_id']
        counts = []
        provider = self._review_provider(iter((FAIL, PASS)), counts)

        def require_public_plan(*args, **kwargs):
            plan = pipeline.pipeline_summary(self.root)['recheckPlan']
            self.assertEqual((plan['eligible'], plan['regularMax'], plan['retryMax']), (1, 2, 16))
            event, = [row for row in pipeline.log_rows(self.root, 'verify_log')
                      if row.get('event') == 'wiki.verify.retroactive.plan']
            self.assertEqual(event['plan']['planId'], plan['planId'])
            return provider(*args, **kwargs)

        with mock.patch('memvane.runtime.api.provider_run', side_effect=require_public_plan):
            self.run_verify()
            self.assertEqual((counts, len(self.rows()), self._transitions()), (['fail'], 3, []))
            proof = self._suppressions('verify_verdict')[CARD_REL]['payload']['negativeStreak']
            self.assertEqual((proof['count'], proof['jobId']), (1, self.rows()[1]['job_id']))
            self.run_verify()
            self.run_verify()
        self.assert_status('verified')
        self.assertEqual(counts, ['fail', 'pass'])
        transition, = self._transitions()
        self.assertEqual((transition['from'], transition['to']), ('fail', 'verified'))
        self.assertNotEqual(transition['firstJobId'], old_id)
        self.assertEqual(verify.verify_transition_counts(self.root)['retroactive'], {'fail→verified': 1})

    def test_retroactive_inventory_counts_skipped_source_as_ineligible(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        config = {**self.config(), 'settingsModel': 'minimal', 'skipPaths': [SOURCE_REL]}
        original_rows = self.rows()
        with mock.patch('memvane.runtime.api.provider_run') as paid:
            self.run_verify(config=config)
            plan = pipeline.pipeline_summary(self.root)['recheckPlan']
            self.assertEqual(plan['excluded'], {'card_ineligible': 1})
            self.assertEqual((plan['eligible'], plan['regularMax'], plan['retryMax']), (0, 0, 0))
            self.run_verify(config=config)
            paid.assert_not_called()
        self.assertEqual(self.rows(), original_rows)
        self.assert_status('generated')

    def test_retroactive_inventory_rechecks_quote_io_once_before_publication(self):
        from memvane.wiki.verify import verification_stamp

        take_snapshot = verification_stamp._snapshots
        for recovery in (True, False):
            with self.subTest(recovery=recovery):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                snapshots = []

                def unstable(*args):
                    snapshots.append(1)
                    return take_snapshot(*args) if recovery and len(snapshots) == 2 else ({}, 'source_io')

                counts = []
                provider = self._review_provider(iter((PASS,) if recovery else ()), counts)
                with mock.patch.object(verification_stamp, '_snapshots', side_effect=unstable), \
                        mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    self.assertEqual((len(snapshots), counts), (1, []))
                    self.assertNotIn('recheckPlan', pipeline.pipeline_summary(self.root))
                    self.run_verify()
                    self.run_verify()
                plan = pipeline.pipeline_summary(self.root)['recheckPlan']
                self.assertEqual(len(snapshots), 2)
                self.assertEqual((plan['eligible'], plan['regularMax']), (int(recovery), 2 * int(recovery)))
                self.assertEqual(len(counts), int(recovery))
                self.assertEqual(self._transitions(), [])
                self.assert_status('verified' if recovery else 'generated')

    def test_a_published_plan_reuses_the_pass_policy_check(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        config = {**self.config(), 'settingsModel': 'minimal', 'skipPaths': ['unrelated/']}
        (self.root / '.git').mkdir()
        with mock.patch('memvane.wiki.workspace.api.selected', return_value=None), \
                mock.patch('memvane.runtime.api.provider_run', side_effect=self._review_provider(iter((PASS,)), [])), \
                mock.patch('memvane.kernel.paths.run_git',
                           return_value=SimpleNamespace(returncode=0, stdout=b'false\n', stderr=b'')) as git:
            self.run_verify(config=config)
            self.assertEqual(pipeline.pipeline_summary(self.root)['recheckPlan']['state'], 'published')
            git.reset_mock()
            self.assertTrue(verify.review_policy_known(self.root, config=config))
            one_check = git.call_count
            self.assertGreater(one_check, 0)
            git.reset_mock()
            self.run_verify(config=config)
            self.assertEqual(git.call_count, one_check)

    def test_pending_regeneration_checks_policy_before_enqueuing_extraction(self):
        from memvane.kernel.paths import GitUnavailable
        from memvane.wiki.verify import review_queue

        self._publish_released_inconclusive([])
        config = {**self.config(), 'settingsModel': 'minimal', 'skipPaths': ['unrelated/']}
        (self.root / '.git').mkdir()
        publish = review_queue._publish_current_plan
        check = worker.review_policy_known

        def interrupt(*args, **kwargs):
            self.assertTrue(publish(*args, **kwargs))
            raise OSError('published before source enqueue')

        with mock.patch('memvane.wiki.workspace.api.selected', return_value=None), \
                mock.patch('memvane.runtime.api.provider_run') as paid, \
                mock.patch('memvane.kernel.paths.run_git',
                           return_value=SimpleNamespace(returncode=0, stdout=b'false\n', stderr=b'')) as git:
            with mock.patch.object(review_queue, '_publish_current_plan', side_effect=interrupt):
                with self.assertRaisesRegex(OSError, 'published before source enqueue'):
                    self.run_verify(config=config)

            def fail_after_pass_check(*args, **kwargs):
                ready = check(*args, **kwargs)
                git.side_effect = GitUnavailable('git_call_failed')
                return ready

            with mock.patch.object(worker, 'review_policy_known', side_effect=fail_after_pass_check):
                self.assertEqual(self.run_verify(config=config)['remaining'], 0)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(store.queued_jobs('source'), [])
            self.assertEqual(pipeline.pipeline_summary(self.root)['recheckPlan']['states'], {'plan_regenerate': 1})
            git.side_effect = None
            self.run_verify(config=config)
            self.run_verify(config=config)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(len(store.queued_jobs('source')), 1)
            paid.assert_not_called()

    def test_unreadable_git_policy_leaves_the_retroactive_plan_for_a_natural_pass(self):
        from memvane.kernel.paths import GitUnavailable
        from memvane.wiki.pipeline.types import VERIFY_RETRO_PLAN_KEY
        from memvane.wiki.verify import verification_stamp

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        config = {**self.config(), 'settingsModel': 'minimal', 'skipPaths': ['unrelated/']}
        (self.root / '.git').mkdir()
        original_rows = self.rows()
        counts = []
        provider = self._review_provider(iter((PASS,)), counts)

        with mock.patch('memvane.wiki.workspace.api.selected', return_value=None), \
                mock.patch('memvane.runtime.api.provider_run', side_effect=provider), \
                mock.patch('memvane.kernel.paths.run_git') as git:
            git.side_effect = GitUnavailable('git_call_failed')
            for _ in range(2):
                self.assertEqual(self.run_verify(config=config)['remaining'], 0)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertIsNone(store.meta_get(VERIFY_RETRO_PLAN_KEY))
                self.assertFalse(verify.has_runnable_deferred_reviews(self.root, config))
            self.assertEqual((self.rows(), counts), (original_rows, []))

            git.side_effect = None
            git.return_value = SimpleNamespace(returncode=0, stdout=b'false\n', stderr=b'')
            self.assertTrue(verify.has_runnable_deferred_reviews(self.root, config))
            with mock.patch.object(verification_stamp, '_snapshots', return_value=({}, 'source_io')):
                self.assertEqual(self.run_verify(config=config)['remaining'], 1)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                prepared = store.meta_get(VERIFY_RETRO_PLAN_KEY)
            self.assertTrue(json.loads(prepared)['retry'])

            git.side_effect = GitUnavailable('git_call_failed')
            self.assertEqual(self.run_verify(config=config)['remaining'], 0)
            self.assertFalse(verify.has_runnable_deferred_reviews(self.root, config))
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(store.meta_get(VERIFY_RETRO_PLAN_KEY), prepared)
            self.assertEqual((self.rows(), counts), (original_rows, []))

            git.side_effect = None
            self.run_verify(config=config)
            plan = pipeline.pipeline_summary(self.root)['recheckPlan']
            git.side_effect = GitUnavailable('git_call_failed')
            self.run_verify(config=config)
            self.assertEqual(pipeline.pipeline_summary(self.root)['recheckPlan'], plan)
        self.assertEqual((plan['planId'], plan['eligible'], counts), (json.loads(prepared)['planId'], 1, ['pass']))
        self.assertEqual(sum(row.get('event') == 'wiki.verify.retroactive.plan'
                             for row in pipeline.log_rows(self.root, 'verify_log')), 1)
        self.assert_status('verified')

    def test_published_member_survives_git_failure_without_repeated_wakes(self):
        from memvane.kernel.paths import GitUnavailable
        from memvane.sync import product_sync_worker as sync
        from memvane.wiki.compile import selected_execution as compile_execution
        from memvane.wiki.compile.ledger_upgrade import upgrade_needed
        from memvane.wiki.verify import review_queue

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        with pipeline.open_pipeline(self.root) as store:
            store_type = type(store)
            for _ in range(4):
                if store.convert_image_history('.memvane/wiki'):
                    break
        self.assertFalse(upgrade_needed(self.root))
        config = {**self.config(), 'settingsModel': 'minimal', 'skipPaths': ['unrelated/']}
        decision = {'state': 'candidate', 'projectRoot': str(self.root),
                    'recallSettings': {'skipPaths': config['skipPaths']}}
        bound = decision, {}
        (self.root / '.git').mkdir()
        counts, compile_pending = [], []
        source_queue = self.compile_dir / 'source-queue.jsonl'
        real_prepare = review_queue.prepare_plan

        with mock.patch('memvane.wiki.workspace.api.selected', return_value=bound), \
                mock.patch('memvane.wiki.workspace.api.recheck'), \
                mock.patch('memvane.wiki.workspace.api.request_sync') as request_sync, \
                mock.patch('memvane.wiki.workspace.api.request_compile') as request_compile, \
                mock.patch('memvane.journal.api.select_route', return_value=decision), \
                mock.patch('memvane.settings.api.find_project_config',
                           return_value={'config': config, 'projectRoot': str(self.root)}), \
                mock.patch('memvane.runtime.api.provider_run', side_effect=self._review_provider(iter((PASS,)), counts)), \
                mock.patch('memvane.kernel.paths.run_git',
                           return_value=SimpleNamespace(returncode=0, stdout=b'false\n', stderr=b'')) as git:
            with mock.patch.object(store_type, 'consume_recheck_plan_entry', return_value=False):
                self.run_verify(config=config)
            plan = pipeline.pipeline_summary(self.root)['recheckPlan']
            self.assertEqual(plan['states'], {'plan_review': 1})
            git.side_effect = GitUnavailable('git_call_failed')
            self.assertFalse(verify.has_runnable_deferred_reviews(self.root, config))
            self.assertEqual(self.run_verify(config=config)['remaining'], 0)
            self.assertEqual(pipeline.pipeline_summary(self.root)['recheckPlan'], plan)
            git.side_effect = None

            def cut_after_plan(*args):
                report = real_prepare(*args)
                git.side_effect = GitUnavailable('git_call_failed')
                return report

            with mock.patch.object(review_queue, 'prepare_plan', side_effect=cut_after_plan):
                self.assertEqual(self.run_verify(config=config)['remaining'], 0)
            original = self.rows()[-1]
            self.assertEqual((original['state'], original['reason'], original['attempt_count']), ('queued', None, 0))
            for _ in range(6):
                sync._wake_capacity_jobs(decision, {}, None)
                idle = compile_execution._idle_locked(self.root, source_queue, self.queue, bound)
                compile_pending.append(not idle)
                self.assertEqual(self.run_verify(config=config)['remaining'], 0)
            self.assertEqual((request_compile.call_count, request_sync.call_count, sum(compile_pending)), (0, 0, 0))
            self.assertEqual((self.rows()[-1], counts), (original, []))
            git.side_effect = None
            self.run_verify(config=config)
            self.run_verify(config=config)
        self.assertEqual((self.rows()[-1]['job_id'], counts), (original['job_id'], ['pass']))
        self.assert_status('verified')

    def test_unreadable_git_does_not_mark_the_one_time_review_reload_done(self):
        from memvane.kernel.paths import GitUnavailable

        self._publish_real_card(review=False)
        config = {**self.config(), 'settingsModel': 'minimal', 'skipPaths': ['unrelated/']}
        (self.root / '.git').mkdir()
        with mock.patch('memvane.kernel.paths.run_git', side_effect=GitUnavailable('git_call_failed')):
            verify.reload_unreviewed(self.root, config)
        self.assertFalse(pipeline.review_reload_marked(self.root))
        self.assertEqual(self.rows(), [])
        with mock.patch('memvane.kernel.paths.run_git',
                        return_value=SimpleNamespace(returncode=0, stdout=b'false\n', stderr=b'')):
            self.assertEqual(verify.reload_unreviewed(self.root, config)['queued'], 1)
        self.assertTrue(pipeline.review_reload_marked(self.root))

    def test_first_review_reuses_its_paid_verdict_after_git_fails_at_publication(self):
        from memvane.kernel.paths import GitUnavailable

        self._publish_real_card()
        config = {**self.config(), 'settingsModel': 'minimal', 'skipPaths': ['unrelated/']}
        bound = ({'recallSettings': {'skipPaths': config['skipPaths']}}, {})
        (self.root / '.git').mkdir()
        counts = []
        provider = self._review_provider(iter((PASS,)), counts)

        with mock.patch('memvane.wiki.workspace.api.selected', return_value=bound), \
                mock.patch('memvane.wiki.workspace.api.recheck'), \
                mock.patch('memvane.wiki.workspace.api.request_sync'), \
                mock.patch('memvane.settings.api.find_project_config',
                           return_value={'config': config, 'projectRoot': str(self.root)}), \
                mock.patch('memvane.kernel.paths.run_git',
                           return_value=SimpleNamespace(returncode=0, stdout=b'false\n', stderr=b'')) as git:
            def pay_then_cut(*args, **kwargs):
                answer = provider(*args, **kwargs)
                git.side_effect = GitUnavailable('git_call_failed')
                return answer

            with mock.patch('memvane.runtime.api.provider_run', side_effect=pay_then_cut) as paid:
                self.run_verify(config=config)
                parked, = self.rows()
                self.assertEqual((parked['state'], counts), ('queued', ['pass']))
                self.assert_status('generated')
                git.side_effect = None
                self.run_verify(config=config)
                self.run_verify(config=config)
                self.assertEqual(paid.call_count, 1)
        self.assert_status('verified')

    def test_retroactive_quote_io_recheck_interrupted_mid_pass_is_not_reopened(self):
        from memvane.wiki.verify import verification_stamp

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        with mock.patch.object(verification_stamp, '_snapshots', side_effect=[({}, 'source_io'), SystemExit('recheck')]) as read, \
                mock.patch('memvane.runtime.api.provider_run') as paid:
            self.run_verify()
            with self.assertRaises(SystemExit):
                self.run_verify()
            self.run_verify()
            self.run_verify()
            self.assertEqual(read.call_count, 2)
            paid.assert_not_called()
        plan = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((plan['eligible'], plan['regenerations'], plan['excluded']), (0, 0, {'source_io': 1}))
        self.assertEqual((len(self.rows()), self._transitions()), (1, []))
        self.assert_status('generated')

    def test_retroactive_plan_transaction_rolls_back_members_and_public_report_together(self):
        from memvane.wiki.pipeline.types import VERIFY_RETRO_PLAN_KEY

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_type = type(store)
        write_meta = store_type._write_meta

        def interrupted(store, cur, name, value):
            write_meta(cur, name, value)
            if name == VERIFY_RETRO_PLAN_KEY:
                raise SystemExit('after plan write but before transaction commit')

        counts = []
        provider = self._review_provider(iter((PASS,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            with mock.patch.object(store_type, '_write_meta', interrupted):
                with self.assertRaises(SystemExit):
                    self.run_verify()
            self.assertNotIn('recheckPlan', pipeline.pipeline_summary(self.root))
            self.assertEqual((self._suppressions('verify_recheck'), len(self.rows()), paid.call_count), ({}, 1, 0))
            self.run_verify()
            self.run_verify()
            paid.assert_called_once()
        self.assertEqual((counts, len(self.rows()), self._transitions()), (['pass'], 2, []))
        self.assert_status('verified')

    def test_retroactive_change_before_and_after_publication_cannot_bill_the_old_revision(self):
        from memvane.wiki.verify import review_queue

        inventory = review_queue._inventory
        publish = review_queue._publish_current_plan
        for when in ('before', 'after'):
            with self.subTest(when=when):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])

                def interrupt(*args):
                    result = (inventory if when == 'before' else publish)(*args)
                    self.source.write_text('Newer source after quote verification.\n', encoding='utf-8')
                    return result

                symbol = '_inventory' if when == 'before' else '_publish_current_plan'
                with mock.patch.object(review_queue, symbol, side_effect=interrupt), \
                        mock.patch('memvane.runtime.api.provider_run') as adapter:
                    self.run_verify()
                    self.run_verify()
                adapter.assert_not_called()
                self.assertEqual(len(self.rows()), 1)
                self.assert_status('generated')
                plan = pipeline.pipeline_summary(self.root)['recheckPlan']
                self.assertEqual((plan['eligible'], plan['retryMax']), (0, 0) if when == 'before' else (1, 16))
                self.assertEqual(self._transitions(), [])

    def test_published_retroactive_member_retires_on_deletion_before_the_first_claim(self):
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.verify import review_queue
        from memvane.wiki.workspace import api as workspace

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        sha = self.project.revision(self.source)['sha256']
        publish = review_queue._publish_current_plan

        def delete_after_publication(*args):
            result = publish(*args)
            self.source.unlink()
            retired = lifecycle.retire_deleted_source(
                self.root, self.config(), workspace.selected(self.root), self.project.raw_name, SOURCE_REL, sha)
            self.assertEqual(retired['state'], 'retired')
            return result

        with mock.patch.object(review_queue, '_publish_current_plan', side_effect=delete_after_publication), \
                mock.patch('memvane.runtime.api.provider_run') as paid:
            self.run_verify()
            self.run_verify()
            paid.assert_not_called()
        report = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((report['eligible'], report['regularMax'], report['retryMax']), (1, 2, 16))
        receipts = self._suppressions('verify_recheck')
        stopped, = [row['payload'] for row in receipts.values() if row['payload']['state'] == 'stopped']
        self.assertEqual(stopped['reason'], 'plan_input_changed')
        self.assertEqual((self.card.exists(), len(self.rows()), self._transitions()), (False, 1, []))

    def test_retroactive_inventory_and_first_enqueue_survive_a_commit_boundary(self):
        from memvane.wiki.verify import review_queue

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        counts = []
        provider = self._review_provider(iter((PASS,)), counts)
        publish = review_queue._publish_current_plan

        def interrupt_after_publish(*args):
            self.assertTrue(publish(*args))
            raise SystemExit('plan published before first enqueue')

        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            with mock.patch.object(review_queue, '_publish_current_plan', side_effect=interrupt_after_publish):
                with self.assertRaises(SystemExit):
                    self.run_verify()
            before = pipeline.pipeline_summary(self.root)['recheckPlan']
            self.assertEqual((counts, len(self.rows()), before['regularMax']), ([], 1, 2))
            waiting = self._suppressions('verify_recheck')[CARD_REL]['payload']
            self.assertEqual((waiting['state'], waiting['planId'], waiting.get('j1')),
                             ('plan_review', before['planId'], None))
            self.run_verify()
            self.run_verify()
        after = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((after['planId'], counts, len(self.rows())), (before['planId'], ['pass'], 2))
        receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
        self.assertEqual((receipt['state'], receipt['planId'], receipt['j1'], receipt.get('j2')),
                         ('settled', before['planId'], self.rows()[-1]['job_id'], None))
        self.assertEqual(self._transitions(), [])
        self.assert_status('verified')

    def test_retroactive_quote_normalization_and_range_failures_do_not_spend_an_extra_review(self):
        patterns = (
            (SOURCE + 'Café.\nA second line.\n', {'quote': 'Cafe\u0301.\r\nA second line.'}, None),
            (SOURCE, {'sourcePath': 'docs/other.md', 'quote': 'Durable claim'}, 'quote_path_unknown'),
            (SOURCE, {'quote': 'Durable claim', 'startLine': 100, 'endLine': 100}, 'quote_range_invalid'),
            (SOURCE, {'quote': 'A nonexistent excerpt'}, 'quote_text_mismatch'),
            (SOURCE + 'Durable claim another time.\n', {'quote': 'Durable claim'}, 'quote_not_unique'),
        )
        for source, quote, reason in patterns:
            with self.subTest(reason=reason):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, **quote}], source_text=source)
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE, PASS) if reason is None else ()), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    self.run_verify()
                plan = pipeline.pipeline_summary(self.root)['recheckPlan']
                if reason is None:
                    self.assertEqual((counts, plan['eligible']), (['inconclusive', 'pass'], 1))
                    self.assertEqual(len(self._transitions()), 1)
                    self.assert_status('verified')
                else:
                    self.assertEqual((counts, plan['eligible'], plan['excluded'][reason]), ([], 0, 1))
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        source_job, = store.queued_jobs('source')
                        self.assertEqual(source_job['payload']['source']['path'], SOURCE_REL)
                        self.assertEqual(len(self.rows()), 1)
                    self.assert_status('generated')

    def test_retroactive_first_negative_does_not_combine_with_a_released_negative(self):
        for first, second in ((FAIL, FAIL), (INCONCLUSIVE, PASS), (INCONCLUSIVE, INCONCLUSIVE)):
            with self.subTest(first=first['verdict'], second=second['verdict']):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                old_id = self.rows()[0]['job_id']
                old_leaf = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                self.assertEqual(old_leaf.get('inconclusiveReasonClass', 'unknown'), 'unknown')
                self.assertNotIn('inconclusiveReasonClass', self.rows()[0]['payload']['_verdict'])
                outcome = verify.match_verify_outcome(verify.verify_outcome_index(self.root), CARD_REL,
                                                      hashlib.sha256(self.card.read_bytes()).hexdigest(),
                                                      wiki_card.card_revisions(self.card.read_text()))
                self.assertEqual(outcome['inconclusiveReasonClass'], 'unknown')
                self.assertEqual(self._transitions(), [])
                counts = []
                provider = self._review_provider(iter((first, second)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    self.assert_status('generated')
                    _, new_first, next_review = self.rows()
                    proof = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                    self.assertEqual(proof['negativeStreak']['jobId'], new_first['job_id'])
                    self.assertNotEqual(proof['negativeStreak']['jobId'], old_id)
                    self.run_verify()
                    self.run_verify()
                self.assertEqual((counts, len(self.rows())), ([first['verdict'], second['verdict']], 3))
                transition, = self._transitions()
                self.assertEqual((transition['firstJobId'], transition['secondJobId']),
                                 (new_first['job_id'], next_review['job_id']))
                self.assert_status('verified' if second is PASS else 'discarded')

    def test_retroactive_kept_receipt_prevents_payment_after_retention_and_host_round_trip(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, FAIL)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid, \
                mock.patch.object(worker, '_host_discard_state', return_value=(True, ([], 'A'))) as hosts, \
                mock.patch.object(worker, 'verification_environment', return_value='A') as environment:
            self.run_verify()
            hosts.return_value = True, ([], 'B')
            environment.return_value = 'B'
            self.run_verify()
            self.assertEqual((len(self.rows()), self.rows()[-1]['reason']), (3, 'kept'))
            receipt = self._suppressions('verify_recheck')[CARD_REL]
            with pipeline.open_pipeline(self.root) as store:
                self.assertEqual(store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)['verifyJobs'], 3)
            for host in ('A', 'B', 'A'):
                environment.return_value = host
                hosts.return_value = True, ([], host)
                self.run_verify()
            self.assertEqual((paid.call_count, counts, self.rows()), (2, ['inconclusive', 'fail'], []))
        self.assertEqual(self._suppressions('verify_recheck')[CARD_REL], receipt)
        self.assertEqual(len(self._transitions()), 1)
        self.assert_status('generated')

    def test_retroactive_environment_recovery_keeps_the_four_transport_deadlines(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        absent = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                 stderr='')
        responses = [absent, absent] + [subprocess.TimeoutExpired('test verifier', 1)] * 4
        now = time.time()
        with mock.patch('memvane.runtime.api.provider_run', side_effect=responses) as invoke, \
                mock.patch.object(worker, 'verification_environment', return_value='A') as environment, \
                mock.patch.object(time, 'time', return_value=now) as clock:
            self.run_verify()
            self.run_verify()
            jid = self.rows()[-1]['job_id']
            self.assertEqual((self.rows()[-1]['state'], invoke.call_count), ('deferred', 2))
            self._assert_no_charge_attempt(jid, 'cli_absent')
            environment.return_value = 'B'
            for attempt, elapsed in enumerate((0, 30, 150, 750), start=1):
                if elapsed:
                    clock.return_value = now + elapsed - 1
                    self.run_verify()
                    self.assertEqual(invoke.call_count, attempt + 1)
                clock.return_value = now + elapsed
                self.run_verify()
                self.assertEqual(invoke.call_count, attempt + 2)
            environment.return_value = 'C'
            self.run_verify()
            self.run_verify()
        self.assert_status('generated')
        self.assertEqual((len(self.rows()), self.rows()[-1]['job_id'], invoke.call_count), (2, jid, 6))
        self.assertEqual(self._transitions(), [])
        plan = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((plan['regularMax'], plan['retryMax']), (2, 16))
        self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['state'], 'stopped')

    def test_retroactive_same_quota_signal_allows_only_five_timed_probes(self):
        from memvane.wiki.engines import api as engines

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        quota = SimpleNamespace(returncode=1, stdout='{"_providerLimit":{"code":"rate_limit_error"}}', stderr='')
        now = time.time()
        with mock.patch('memvane.runtime.api.provider_run', return_value=quota) as invoke, \
                mock.patch.object(time, 'time', return_value=now) as clock:
            for attempt, delay in enumerate((600, 1200, 2400, 4800, 7200, None), start=1):
                self.run_verify()
                self.assertEqual(invoke.call_count, attempt)
                limit = engines.provider_limits(self.root)['claude']
                self.assertEqual(limit['due'], None if delay is None else clock.return_value + delay)
                if delay is not None:
                    clock.return_value += delay - 1
                    self.run_verify()
                    self.assertEqual(invoke.call_count, attempt)
                    clock.return_value += 1
            _, retro = self.rows()
            clock.return_value += 86400
            self.run_verify()
            self.run_verify()
            self.assertEqual((self.rows()[-1], invoke.call_count), (retro, 6))
        self.assert_status('generated')
        self.assertEqual(self._transitions(), [])
        self.assertFalse(retro['payload'].get('_verdict'))

    def test_retroactive_verifier_cannot_switch_engines_after_an_interrupted_entry(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        counts = []
        reply = self._review_provider(iter((PASS,)), counts)
        real_plan = worker.plan_verify_attempts
        with mock.patch('memvane.runtime.api.provider_run', side_effect=reply) as invoke:
            with mock.patch.object(worker, '_record_raw_verdict', side_effect=OSError('before verdict')):
                with self.assertRaises(OSError):
                    self.run_verify()
            jid = self.rows()[-1]['job_id']

            def another_engine(config, verify_config, producing, cooled=(), *, cli='host'):
                return real_plan(config, verify_config, producing, cooled, cli='codex')

            with mock.patch.object(worker, 'plan_verify_attempts', side_effect=another_engine):
                self.run_verify()
                self.run_verify()
            self.assertEqual(invoke.call_count, 1)
        self.assert_status('generated')
        self.assertEqual((len(self.rows()), self.rows()[-1]['job_id'], counts), (2, jid, ['pass']))
        self.assertEqual(self._transitions(), [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertFalse(any(key.startswith(f'verify:{jid}:codex') for key in store.suppression_rows('paid_attempt')))
        self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['reason'], 'verify_input_changed')

    def test_retroactive_untrusted_quota_and_unconfirmed_exits_spend_two_slots(self):
        from memvane.wiki.engines import api as engines
        from memvane.wiki.verify import review_queue

        cases = (
            ('custom_bare_75', 75, ''),
            ('custom_bare_127', 127, ''),
            ('custom_marker_75', 75, '{"_notStarted":{"version":1,"reason":"admission"}}'),
            ('custom_marker_127', 127, '{"_notStarted":{"version":1,"reason":"cli_absent"}}'),
            ('custom_quota', 1, None),
            ('custom_banner', 1, None),
            ('builtin_version', 127, '{"_notStarted":{"version":2,"reason":"cli_absent"}}'),
            ('builtin_pair', 127, '{"_notStarted":{"version":1,"reason":"admission"}}'),
            ('builtin_record', 75, '{"_notStarted":{"version":1,"reason":"admission"}}\n{}'),
            ('builtin_old_75', 75, ''),
            ('builtin_old_127', 127, ''),
        )
        for label, code, stdout in cases:
            with self.subTest(label=label):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                publish = review_queue._publish_current_plan

                def publish_then_stop(*args):
                    self.assertTrue(publish(*args))
                    raise SystemExit('published before owner enters the adapter')

                with mock.patch.object(review_queue, '_publish_current_plan', side_effect=publish_then_stop):
                    with self.assertRaises(SystemExit):
                        self.run_verify()
                argv = ['/test/custom-adapter'] if label.startswith('custom') else engines.builtin_adapter_argv('claude')
                now = time.time()
                reset = []

                def executor(command, *, spawned, **_kwargs):
                    self.assertEqual(command, argv)
                    spawned()
                    if label == 'custom_quota':
                        reset.append(now + len(reset) * 120 + 60)
                        message = json.dumps({'_providerLimit': {'code': 'rate_limit_error', 'resetAt': reset[-1]}})
                    elif label == 'custom_banner':
                        reset.append(now + len(reset) * 120 + 60)
                        message = json.dumps({'error': {'code': 'rate_limit_error', 'resetAt': reset[-1]}})
                    else:
                        message = stdout
                    return SimpleNamespace(returncode=code, stdout=message, stderr='')

                with mock.patch.object(engines, 'resolve_extractor_argv', return_value=argv), \
                        mock.patch('memvane.runtime.api.provider_run', side_effect=executor) as invoke, \
                        mock.patch.object(time, 'time', return_value=now) as clock:
                    self.run_verify()
                    self.run_verify()
                    clock.return_value = now + 3600
                    self.run_verify()
                    self.run_verify()
                    self.assertEqual(invoke.call_count, 2)
                _, retro = self.rows()
                self.assertEqual((retro['state'], retro['reason']), ('done', 'auto_reverify_stopped'))
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.provider_limits(), {})
                    slots, = (row['payload'] for key, row in store.suppression_rows('paid_attempt').items()
                              if key.startswith(f"verify:{retro['job_id']}:"))
                self.assertEqual((slots['segmentEntries'], slots['terminal']), (2, True))
                self.assertNotIn('transport', slots)
                self.assertNotIn('notStarted', slots)
                self.assertEqual(self._transitions(), [])
                self.assert_status('generated')

    def test_retroactive_no_charge_slot_return_is_claim_owned_and_exactly_once(self):
        absent = SimpleNamespace(returncode=75, stdout='{"_notStarted":{"version":1,"reason":"admission"}}',
                                 stderr='')
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                counts = []
                response = self._review_provider(iter((PASS, absent, PASS)), counts)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    store_type = type(store)
                track = store_type.track_paid_attempt
                observed = []

                def finish(store, *args, **kwargs):
                    if kwargs.get('no_charge') != 'admission':
                        return track(store, *args, **kwargs)
                    observed.append('admission')
                    if interrupted:
                        raise OSError('before slot return')
                    self.assertIs(track(store, *args, **kwargs), True)
                    self.assertIsNone(track(store, *args, **kwargs))
                    with pipeline.open_pipeline(self.root, readonly=True) as current:
                        self.assertEqual(current.get_suppression('paid_attempt', args[0])['payload']['segmentEntries'], 1)
                    return True

                with mock.patch('memvane.runtime.api.provider_run', side_effect=response) as invoke:
                    with mock.patch.object(worker, '_record_raw_verdict', side_effect=OSError('before raw')):
                        with self.assertRaises(OSError):
                            self.run_verify()
                    with mock.patch.object(store_type, 'track_paid_attempt', finish):
                        if interrupted:
                            with self.assertRaises(OSError):
                                self.run_verify()
                        else:
                            self.run_verify()
                    self.run_verify()
                    self.run_verify()
                    self.assertEqual((invoke.call_count, counts, observed),
                                     (2, ['pass'], ['admission']) if interrupted else (3, ['pass', 'pass'], ['admission']))
                self.assertEqual(len(self.rows()), 2)
                self.assertEqual(self._transitions(), [])
                self.assert_status('generated' if interrupted else 'verified')

    def test_retroactive_dead_claim_recovers_paid_work_only_within_the_claim_budget(self):
        for exhausted in (False, True):
            with self.subTest(exhausted=exhausted):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                script = (('dead', 'timeout', 'timeout', 'dead') if exhausted else
                          ('dead', 'timeout', 'dead', 'timeout', 'timeout', 'pass'))
                calls, counts = [], []
                native = self._review_provider(iter((PASS,) * 3), counts)
                real_record = worker._record_raw_verdict
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    store_type = type(store)

                def invoke(*args, **kwargs):
                    action = script[len(calls)]
                    calls.append(action)
                    if action == 'timeout':
                        raise subprocess.TimeoutExpired('fixture verifier', 1)
                    return native(*args, **kwargs)

                def record(*args):
                    if calls[-1] == 'dead':
                        raise SystemExit('owner lost after reply before the raw write')
                    return real_record(*args)

                now = time.time()
                with mock.patch('memvane.runtime.api.provider_run', side_effect=invoke), \
                        mock.patch.object(os, 'getpid', return_value=2**31 - 1), \
                        mock.patch.object(worker, '_record_raw_verdict', side_effect=record), \
                        mock.patch.object(time, 'time', return_value=now) as clock:
                    for action in script:
                        if action == 'dead':
                            with mock.patch.object(store_type, 'release_verify_claim', return_value=0):
                                with self.assertRaises(SystemExit):
                                    self.run_verify()
                            self.assertEqual(self.rows()[-1]['state'], 'claimed')
                            self.assertNotIn('_verdict', self.rows()[-1]['payload'])
                        else:
                            self.run_verify()
                        if action == 'timeout':
                            clock.return_value += 750
                    self.run_verify()
                    self.run_verify()
                _, review = self.rows()
                self.assertEqual((calls, self._transitions()), (list(script), []))
                self.assertEqual((review['state'], review['reason']),
                                 ('done', 'auto_reverify_stopped' if exhausted else 'verified'))
                self.assertEqual(len(counts), 2 if exhausted else 3)
                self.assert_status('generated' if exhausted else 'verified')

    def test_retroactive_quota_does_not_erase_an_earlier_unsettled_paid_entry(self):
        now = time.time()
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        quota = SimpleNamespace(returncode=1, stdout=json.dumps({'_providerLimit': {
            'code': 'rate_limit_error', 'resetAt': now + 90}}), stderr='')
        counts = []
        reply = self._review_provider(iter((PASS, quota, PASS)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=reply) as invoke, \
                mock.patch.object(time, 'time', return_value=now) as clock:
            with mock.patch.object(worker, '_record_raw_verdict', side_effect=OSError('first undecided reply')):
                with self.assertRaises(OSError):
                    self.run_verify()
            self.run_verify()
            _, waiting = self.rows()
            self.run_verify()
            self.assertEqual((invoke.call_count, self.rows()[-1]), (2, waiting))
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                slots, = (row['payload'] for key, row in store.suppression_rows('paid_attempt').items()
                          if key.startswith(f"verify:{waiting['job_id']}:"))
            self.assertEqual(slots['segmentEntries'], 1)
            self.assertNotIn('transport', slots)
            clock.return_value = now + 90
            with mock.patch.object(worker, '_record_raw_verdict', side_effect=OSError('second undecided reply')):
                with self.assertRaises(OSError):
                    self.run_verify()
            self.run_verify()
            self.run_verify()
            self.assertEqual(invoke.call_count, 3)
        _, stopped = self.rows()
        self.assertEqual((counts, self._transitions()), (['pass', 'pass'], []))
        self.assertEqual((stopped['job_id'], stopped['state'], stopped['reason']),
                         (waiting['job_id'], 'done', 'auto_reverify_stopped'))
        self.assert_status('generated')

    def test_retroactive_unknown_model_closes_after_either_kind_of_first_negative(self):
        for answer in (FAIL, {**INCONCLUSIVE, 'reasons': ['insufficient_evidence']}):
            with self.subTest(verdict=answer['verdict']):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                fake = self.fake(answer)
                self.run_verify()
                self.run_verify()
                self.assertEqual((len(fake.calls), len(self.rows()), self._transitions()), (1, 2, []))
                receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
                self.assertEqual((receipt['state'], receipt['reason']), ('stopped', 'model_identity_unavailable'))
                raw = self.rows()[-1]['payload']['_verdict']
                proof = self._suppressions('verify_verdict')[CARD_REL]['payload']
                expected = 'insufficient_evidence' if answer['verdict'] == 'inconclusive' else None
                self.assertEqual((raw.get('inconclusiveReasonClass'), proof.get('inconclusiveReasonClass')),
                                 (expected, expected))
                details = verify.match_verify_outcome(verify.verify_outcome_index(self.root), CARD_REL,
                                                      hashlib.sha256(self.card.read_bytes()).hexdigest(),
                                                      [self.project.revision(self.source)])
                self.assertEqual((details.get('autoReverifyReason'), details.get('inconclusiveReasonClass')),
                                 ('model_identity_unavailable', expected))
                self.assert_status('generated')

    def test_retroactive_source_deletion_after_the_first_negative_prevents_a_second_call(self):
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.workspace import api as workspace

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        counts = []
        sha = self.project.revision(self.source)['sha256']
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            self.assertEqual(self.rows()[-1]['state'], 'queued')
            self.source.unlink()
            retired = lifecycle.retire_deleted_source(self.root, self.config(), workspace.selected(self.root),
                                                     self.project.raw_name, SOURCE_REL, sha)
            self.assertEqual((retired['state'], self.card.exists()), ('retired', False))
            self.run_verify()
            self.run_verify()
        self.assertEqual((counts, len(self.rows()), self._transitions()), (['inconclusive'], 3, []))
        self.assertEqual((self.rows()[-1]['state'], self.rows()[-1]['reason']), ('done', 'auto_reverify_stopped'))

    def test_retroactive_interruption_after_an_unpaid_probe_exhausts_j1_only(self):
        for code, reason in ((75, 'admission'), (127, 'cli_absent')):
            with self.subTest(code=code):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                marker = {'_notStarted': {'version': 1, 'reason': reason}}
                unpaid = SimpleNamespace(returncode=code, stdout=json.dumps(marker), stderr='')
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE, unpaid, INCONCLUSIVE)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid, \
                        mock.patch.object(worker, '_record_raw_verdict', side_effect=OSError('raw write stopped')):
                    with self.assertRaises(OSError):
                        self.run_verify()
                    self.run_verify()
                    with self.assertRaises(OSError):
                        self.run_verify()
                    for _ in range(3):
                        self.run_verify()
                j1 = self.rows()[-1]
                self.assertEqual((paid.call_count, counts, len(self.rows()), j1['state'], j1['reason'],
                                  self._transitions()),
                                 (3, ['inconclusive', 'inconclusive'], 2, 'done', 'auto_reverify_stopped', []))
                saved = self._suppressions('verify_recheck')[CARD_REL]['payload']
                self.assertEqual((saved['state'], saved['reason'], saved['j1'], saved.get('j2')),
                                 ('stopped', 'requeue_exhausted', j1['job_id'], None))
                self.assert_status('generated')

    def test_retroactive_first_prepay_gate_does_not_create_a_paid_attempt(self):
        from memvane.wiki.engines import api as engines

        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        now = time.time()
        quota = SimpleNamespace(returncode=1, stdout=json.dumps({'_providerLimit': {
            'code': 'rate_limit_error', 'resetAt': now + 90}}), stderr='')
        with mock.patch('memvane.runtime.api.provider_run', return_value=quota) as foreign:
            engines.call_paid(self.root, 'claude', 'compile:foreign:claude', 'fixture',
                              lambda: engines.run_extractor(engines.builtin_adapter_argv('claude'),
                                                            {'engine': 'claude'}, 1, self.root))
            foreign.assert_called_once()
        counts = []
        provider = self._review_provider(iter((PASS,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid, \
                mock.patch.object(time, 'time', return_value=now) as clock:
            for _ in range(3):
                self.run_verify()
            paid.assert_not_called()
            j1 = self.rows()[-1]
            self.assertEqual((len(self.rows()), j1['state']), (2, 'queued'))
            self.assertFalse(any(key.startswith(f"verify:{j1['job_id']}:")
                                 for key in self._suppressions('paid_attempt')))
            clock.return_value = now + 90
            self.run_verify()
            self.run_verify()
        self.assertEqual((counts, len(self.rows()), self._transitions()), (['pass'], 2, []))
        self.assert_status('verified')

    def test_retroactive_two_rows_reach_but_do_not_exceed_sixteen_potential_entries(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        counts = []
        trusted_missing = SimpleNamespace(returncode=127,
                                          stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}', stderr='')
        trusted_admission = SimpleNamespace(returncode=75,
                                            stdout='{"_notStarted":{"version":1,"reason":"admission"}}', stderr='')
        for wait in (None, trusted_missing, trusted_admission):
            if wait is not None:
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                counts.clear()
            with self.subTest(wait=wait):
                self._run_retroactive_segments(counts, wait)

    def test_failed_retroactive_and_automatic_followups_do_not_open_a_third_row(self):
        for ending in ('timeout', 'interrupted'):
            with self.subTest(ending=ending):
                self.setUp()
                self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
                self._run_retroactive_segments([], None, ending=ending)
        self.setUp()
        self._publish_real_card()
        self._run_retroactive_segments([], None, ending='timeout', ordinary_first=True)

    def _run_retroactive_segments(self, counts, wait, *, ending=None, ordinary_first=False):
        script = []
        finals = (PASS,) if ordinary_first else (INCONCLUSIVE, PASS)
        if ordinary_first:
            script.append(('completed', INCONCLUSIVE))
        for final in finals:
            for index, complete in enumerate(('timeout', 'timeout', 'timeout', final)):
                script.append(('interrupted', final))
                if wait is not None:
                    script.append(('unpaid', wait))
                if final is PASS and index == 3 and ending:
                    script.append(('interrupted', PASS) if ending == 'interrupted' else ('completed', 'timeout'))
                    continue
                script.append(('completed', complete))
        replies = iter(script)
        record_raw = worker._record_raw_verdict
        last = None

        def provider(*args, **kwargs):
            nonlocal last
            last, answer = next(replies)
            if answer == 'timeout':
                counts.append('timeout')
                raise subprocess.TimeoutExpired('fixture verifier', 1)
            return self._review_provider(iter((answer,)), counts)(*args, **kwargs)

        def record(*args):
            if last == 'interrupted':
                raise OSError('raw verdict commit interrupted')
            return record_raw(*args)

        observed = time.time()
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider), \
                mock.patch.object(worker, '_record_raw_verdict', side_effect=record), \
                mock.patch.object(time, 'time') as wall:
            if ordinary_first:
                wall.return_value = observed
                self.run_verify()
            for final in finals:
                for elapsed in (0, 30, 150, 750):
                    if elapsed:
                        wall.return_value = observed + elapsed - 1
                        before = list(counts)
                        self.run_verify()
                        self.assertEqual(counts, before)
                    wall.return_value = observed + elapsed
                    with self.assertRaises(OSError):
                        self.run_verify()
                    if wait is not None:
                        self.run_verify()
                    if final is PASS and elapsed == 750 and ending == 'interrupted':
                        with self.assertRaises(OSError):
                            self.run_verify()
                    else:
                        self.run_verify()
                observed += 900
            self.run_verify()
            self.run_verify()
        self.assert_status('generated' if ending else 'verified')
        self.assertEqual((len(self.rows()), len(counts), counts.count('timeout')),
                         (2, 9, 4) if ordinary_first else (3, 16, 7 if ending == 'timeout' else 6))
        self.assertEqual(len(self._transitions()), 0 if ending else 1)
        if ending:
            second = self.rows()[-1]
            self.assertEqual((second['state'], second['reason']), ('done', 'auto_reverify_stopped'))
            self.assertNotIn('_verdict', second['payload'])
            receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
            self.assertEqual((receipt['j2'], receipt['state']), (second['job_id'], 'stopped'))
