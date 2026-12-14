"""Automatic follow-up ownership and restart tests, driven by real writers."""

from __future__ import annotations

import errno
from contextlib import ExitStack
import hashlib
import json
import os
import pathlib
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest import mock

from memvane.route import api as route_api
from memvane.settings import types as settings_types
from memvane.wiki.card import api as wiki_card
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import (
    DISCARD_INTENT_KIND,
    VERIFY_PROOF_KIND,
    VERIFY_VERDICT_KIND,
)
from memvane.wiki.verify import api as verify
from memvane.wiki.verify import wiki_verify_worker as worker
from memvane.wiki.verify.tests.recheck_support import RecheckCase
from memvane.wiki.verify.tests.support import (
    CARD_REL,
    FAIL,
    HASH,
    INCONCLUSIVE,
    PASS,
    SOURCE,
    SOURCE_REL,
    card_text,
)
from memvane.wiki.workspace import api as workspace


class AutomaticRecheckTests(RecheckCase):
    def verify_after_owner_restart(self, *, environment=None, produced=None):
        child = subprocess.run([sys.executable, '-B', '-c', '''
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from unittest import mock
from memvane.wiki.verify import api as verify
from memvane.wiki.verify import wiki_verify_worker as worker

root, config, environment, produced = json.load(sys.stdin)
probe = mock.patch.object(worker, 'verification_environment', return_value=environment) if environment else nullcontext()
with probe, mock.patch('memvane.runtime.api.provider_run') as paid:
    result = verify.run(Path(root), config, config['compile'], produced)
    paid.assert_not_called()
print(json.dumps(result))
'''], input=json.dumps([str(self.root), self.config(), environment, produced]),
                               cwd=Path(__file__).resolve().parents[5], capture_output=True, text=True, timeout=60)
        self.assertEqual(child.returncode, 0, child.stderr)
        return json.loads(child.stdout.splitlines()[-1])

    def test_automatic_recheck_runs_once_for_the_publish_generation(self):
        from memvane.wiki.engines import api as engines

        for response, final in ((PASS, 'verified'), (FAIL, 'discarded'), (INCONCLUSIVE, 'discarded')):
            with self.subTest(second=response['verdict']):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card()
                first_id = self.rows()[0]['job_id']
                first = {**INCONCLUSIVE, 'reasons': [' INSUFFICIENT_EVIDENCE ']}
                answers = iter((first, response))

                def provider(_argv, *, input, **_kwargs):
                    payload = json.loads(input)
                    invocation = engines.planned_verify_invocation('claude', payload)
                    answer = {**next(answers), '_qmd': {'verifyInvocation': invocation}}
                    return SimpleNamespace(returncode=0, stdout=json.dumps(answer), stderr='')

                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as adapter:
                    self.assertEqual(self.run_verify()['processed'], 1)
                    self.assertEqual(adapter.call_count, 1)
                    self.assert_status('generated')
                    first_row, queued = self.rows()
                    self.assertEqual((first_row['job_id'], first_row['state'], queued['state']),
                                     (first_id, 'done', 'queued'))
                    self.assertEqual(first_row['payload']['_verdict']['inconclusiveReasonClass'],
                                     'insufficient_evidence')
                    self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'][
                        'inconclusiveReasonClass'], 'insufficient_evidence')
                    self.assertEqual(self._transitions(), [])
                    self.assertEqual(self.run_verify()['processed'], 1)
                    self.assertEqual(self.run_verify()['processed'], 0)
                self.assert_status(final)
                self.assertEqual((adapter.call_count, len(self.rows())), (2, 2))
                transition, = self._transitions()
                self.assertEqual((transition['firstJobId'], transition['secondJobId'], transition['to']),
                                 (first_id, queued['job_id'], final))

    def test_unknown_model_keeps_the_first_inconclusive_and_records_why(self):
        self._publish_real_card()
        fake = self.fake({**INCONCLUSIVE, 'reasons': ['infra', 'insufficient_evidence']})
        for _ in range(3):
            self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assert_status('generated')
        job, = self.rows()
        self.assertEqual(job['payload']['_verdict']['inconclusiveReasonClass'], 'unknown')
        receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
        self.assertEqual((receipt['state'], receipt['reason'], receipt['j1']),
                         ('stopped', 'model_identity_unavailable', job['job_id']))
        self.assertEqual(self._transitions(), [])

    def test_reconcile_keeps_the_u3_receipt_after_verifier_observations_change(self):
        from memvane.wiki.engines import api as engines

        self._publish_real_card()
        fake = self.fake(INCONCLUSIVE)
        self.run_verify()
        before = self._suppressions('verify_recheck')
        original = self.rows()
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.home / '.config')}):
            cli = self.home / 'fixture-verify'
            observation = worker.verification_environment(self.root, self.config()['compile'], 'claude')
            host_before = worker._host_discard_state(self.root, None)
            self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
            self.assertNotEqual(worker._host_discard_state(self.root, None), host_before)
            cli.write_text('#!/bin/sh\nexit 1\n')
            cli.chmod(0o700)
            engines.set_extractor_model('claude', 'claude-sonnet-4-6', phase='verify')
            with mock.patch.dict(os.environ, {'MEMVANE_EXTRACTOR_CLAUDE_BIN': str(cli)}):
                self.assertNotEqual(worker.verification_environment(self.root, self.config()['compile'], 'claude'),
                                    observation)
                for _ in range(3):
                    self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
                    self.assertEqual(self.run_verify()['processed'], 0)
        self.assertEqual((self.rows(), self._suppressions('verify_recheck'), self._transitions()),
                         (original, before, []))
        self.assertEqual((len(fake.calls), before[CARD_REL]['payload']['reason']), (1, 'model_identity_unavailable'))
        self.assert_status('generated')

    def test_first_verdict_cannot_bind_an_automatic_job_to_an_unowned_generation(self):
        self._publish_real_card()
        temporary = self.card.with_name('outside-writer.tmp')
        temporary.write_bytes(self.card.read_bytes())
        os.replace(temporary, self.card)
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            self.run_verify()
            for _ in range(3):
                self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
                self.assertEqual(self.run_verify()['processed'], 0)
            paid.assert_called_once()
        first, = self.rows()
        self.assertEqual((first['state'], first['reason'], self._transitions()), ('done', 'kept', []))
        saved = self._suppressions('verify_recheck')[CARD_REL]['payload']
        self.assertEqual((saved['j1'], saved.get('j2'), saved['state'], saved['reason']),
                         (first['job_id'], None, 'stopped', 'card_ownership_changed'))
        evidence = verify.verify_outcome_index(self.root, target_paths=[CARD_REL])
        digest = hashlib.sha256(self.card.read_bytes()).hexdigest()
        outcome = verify.match_verify_outcome(evidence, CARD_REL, digest,
                                               [self.project.revision(self.source)], source_hash=HASH)
        self.assertEqual(outcome['autoReverifyReason'], 'card_ownership_changed')
        self.assert_status('generated')

    def test_unowned_first_verdict_survives_settlement_exhaustion_without_recharging(self):
        self._publish_real_card()
        original_inode = self.card.stat().st_ino
        content = self.card.read_bytes()
        temporary = self.card.with_name('outside-writer.tmp')
        temporary.write_bytes(content)
        os.replace(temporary, self.card)
        observed_inode = self.card.stat().st_ino
        self.assertNotEqual(observed_inode, original_inode)
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, INCONCLUSIVE)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            with mock.patch.object(worker, '_stale_after_verdict', side_effect=SystemExit('saved raw verdict')):
                with self.assertRaisesRegex(SystemExit, 'saved raw verdict'):
                    self.run_verify()
            first, = self.rows()
            jid = first['job_id']
            self.assertEqual(first['payload']['_verdict']['verifyInode'], observed_inode)
            with pipeline.open_pipeline(self.root) as store:
                for attempt in (2, 3, 4, 5):
                    dead, = store.claim_verify_batch(2**31 - 1, f'fixture-dead-{attempt}', budget=1)['claimed']
                    self.assertEqual((dead['jobId'], dead['attempts']), (jid, attempt))
                    if attempt < 5:
                        self.assertEqual(store.recover_dead_claims('verify', is_alive=lambda _: False)['requeued'], 1)
            self.run_verify()
            self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
            self.assertEqual(self.run_verify()['processed'], 0)
            paid.assert_called_once()
        first, = self.rows()
        self.assertEqual((first['job_id'], first['state'], first['reason'], counts),
                         (jid, 'done', 'auto_reverify_stopped', ['inconclusive']))
        saved = self._suppressions('verify_recheck')[CARD_REL]['payload']
        self.assertEqual((saved['j1'], saved.get('j2'), saved['state'], saved['reason']),
                         (jid, None, 'stopped', 'card_ownership_changed'))
        verdicts = self._suppressions(VERIFY_VERDICT_KIND)
        self.assertEqual((len(verdicts), verdicts[CARD_REL]['payload']['result']), (1, 'inconclusive'))
        self.assertEqual(len(self._suppressions(VERIFY_PROOF_KIND)), 1)
        self.assertEqual((self.card.stat().st_ino, self.card.read_bytes(), self._transitions()),
                         (observed_inode, content, []))
        self.assert_status('generated')

    def test_concurrent_verify_run_cannot_reopen_a_settled_exhausted_automatic_review(self):
        # Two verify.run() callers outside .compile-run.lock read the same exhausted claim list.
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, INCONCLUSIVE)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            with mock.patch.object(worker, '_stale_after_verdict', side_effect=SystemExit('saved raw verdict')):
                with self.assertRaisesRegex(SystemExit, 'saved raw verdict'):
                    self.run_verify()
            first, = self.rows()
            jid = first['job_id']
            exhausted = self._exhaust_dead_claims(jid, (2, 3, 4, 5))
            self._drop_exhausted_twice(exhausted, jid, 'inconclusive')
            paid.assert_called_once()
        row, = self.rows()
        self.assertEqual((row['state'], row['reason'], counts), ('done', 'auto_reverify_stopped', ['inconclusive']))
        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)

    def test_concurrent_verify_run_cannot_overwrite_the_verdict_of_a_settled_second_review(self):
        # The J2 claim has no raw verdict of its own: an ordinary drop would record requeue_exhausted over J1's.
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            self.run_verify()
            first, second = self.rows()
            self.assertEqual((first['state'], second['state'], counts), ('done', 'queued', ['inconclusive']))
            exhausted = self._exhaust_dead_claims(second['job_id'], (1, 2, 3, 4))
            self._drop_exhausted_twice(exhausted, second['job_id'], 'inconclusive')
            paid.assert_called_once()
        first, second = self.rows()
        self.assertEqual((first['state'], second['state'], second['reason']), ('done', 'done', 'auto_reverify_stopped'))

    def _exhaust_dead_claims(self, job_id, attempts):
        with pipeline.open_pipeline(self.root) as store:
            for attempt in attempts:
                if attempt > attempts[0]:
                    self.assertEqual(store.recover_dead_claims('verify', is_alive=lambda _: False)['requeued'], 1)
                dead, = store.claim_verify_batch(2**31 - 1, f'fixture-dead-{attempt}', budget=1)['claimed']
                self.assertEqual((dead['jobId'], dead['attempts']), (job_id, attempt))
            exhausted = store.recover_dead_claims('verify', is_alive=lambda _: False)['exhausted']
        self.assertEqual([item['jobId'] for item in exhausted], [job_id])
        return exhausted

    def _drop_exhausted_twice(self, exhausted, job_id, verdict):
        log_path = pipeline.audit_log(self.root, 'verify_log')
        with pipeline.open_pipeline(self.root) as store:
            worker._drop_exhausted_claims(self.root, store, exhausted, log_path)
        settled = ([row['state'] for row in self.rows() if row['job_id'] == job_id],
                   self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['result'])
        self.assertEqual(settled, (['done'], verdict))
        with pipeline.open_pipeline(self.root) as store:
            worker._drop_exhausted_claims(self.root, store, exhausted, log_path)
        self.assertEqual(([(row['state'], row['reason']) for row in self.rows() if row['job_id'] == job_id],
                          self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['result']),
                         ([('done', 'auto_reverify_stopped')], verdict))

    def test_reason_class_is_observational_for_all_valid_first_verdicts(self):
        fixtures = (
            ([' INFRA '], [], 'infra', PASS),
            (['insufficient_evidence'], [], 'insufficient_evidence', PASS),
            ([], [{'supported': True}, {'supported': False}], 'partial_support', INCONCLUSIVE),
            (['partial_support'], [], 'partial_support', INCONCLUSIVE),
            ([], [], 'unknown', PASS),
            (['원문에서 확인할 근거 부족'], [], 'unknown', PASS),
            (['infra', 'insufficient_evidence'], [], 'unknown', PASS),
        )
        for reasons, claims, classified, second in fixtures:
            with self.subTest(reasons=reasons, claims=claims):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card()
                first = {'verdict': 'inconclusive', 'reasons': reasons, 'claims': claims}
                counts = []
                provider = self._review_provider(iter((first, second)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    self.assertEqual(len(self.rows()), 2)
                    self.assertEqual(self.rows()[0]['payload']['_verdict']['inconclusiveReasonClass'], classified)
                    self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'][
                        'inconclusiveReasonClass'], classified)
                    self.assertEqual(self._transitions(), [])
                    self.run_verify()
                    self.run_verify()
                self.assertEqual(len(counts), 2)
                self.assert_status('verified' if second is PASS else 'discarded')
                self.assertEqual(self._transitions()[0]['first']['inconclusiveReasonClass'], classified)

    def test_host_fingerprint_limits_only_automatic_discard(self):
        for second, end, transition in ((PASS, 'verified', 'verified'), (FAIL, 'generated', 'kept(fail)'),
                                        (INCONCLUSIVE, 'generated', 'inconclusive')):
            with self.subTest(second=second['verdict']):
                self.setUp()
                self._publish_real_card()
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE, second)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider), \
                        mock.patch.object(worker, '_host_discard_state', return_value=(True, ([], 'old'))) as hosts:
                    self.assertEqual(self.run_verify()['processed'], 1)
                    self.assert_status('generated')
                    hosts.return_value = True, ([], 'new')
                    self.assertEqual(self.run_verify()['processed'], 1)
                    hosts.return_value = True, ([], 'old')
                    for _ in range(3):
                        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
                        self.assertEqual(self.run_verify()['processed'], 0)
                self.assert_status(end)
                self.assertEqual((len(counts), len(self.rows())), (2, 2))
                self.assertEqual(self._transitions()[0]['to'], transition)
                if end == 'generated':
                    proof = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                    self.assertEqual((proof['negativeStreak']['count'], proof['negativeStreak']['jobId']),
                                     (1, self.rows()[-1]['job_id']))

    def test_verify_input_change_closes_the_same_automatic_review_before_charging(self):
        from memvane.wiki.engines import api as engines

        for aspect in ('limit', 'engine', 'mode', 'adapter', 'model', 'effort', 'prompt'):
            with self.subTest(aspect=aspect):
                self.setUp()
                self._publish_real_card()
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid, \
                        mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.home / '.config')}):
                    if aspect in ('model', 'effort'):
                        engines.set_extractor_cli('claude', phase='verify')
                    config = self.config(verify={'builtins': ['claude', 'codex']})
                    self.run_verify(config=config)
                    jid = self.rows()[-1]['job_id']
                    initial = self._first_review_records()
                    with ExitStack() as patches:
                        if aspect in ('engine', 'mode'):
                            engines.set_extractor_cli('codex' if aspect == 'engine' else 'claude', phase='verify')
                        elif aspect == 'model':
                            engines.set_extractor_model('claude', 'claude-sonnet-4-6', phase='verify')
                        elif aspect == 'effort':
                            engines.set_extractor_effort('claude', 'verify', 'high')
                        elif aspect == 'adapter':
                            patches.enter_context(mock.patch.object(engines, 'resolve_extractor_argv',
                                                                    return_value=['/test/untrusted-adapter']))
                        elif aspect == 'prompt':
                            original = engines.planned_verify_invocation

                            def changed_prompt(engine, payload):
                                return {**original(engine, payload), 'prompt': hashlib.sha256(b'changed prompt').hexdigest()}

                            patches.enter_context(mock.patch.object(engines, 'planned_verify_invocation',
                                                                    side_effect=changed_prompt))
                        if aspect == 'limit':
                            config['compile']['maxSourceChars'] = 1000
                        self.run_verify(config=config)
                    self.run_verify(config=config)
                    self.assertEqual(paid.call_count, 1)
                self.assert_stopped_followup(jid, initial, 'verify_input_changed')
                self.assert_status('generated')
                self.assertEqual((counts, len(self.rows())), (['inconclusive'], 2))
                self.assertEqual((self.rows()[-1]['job_id'], self.rows()[-1]['reason']), (jid, 'auto_reverify_stopped'))
                receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
                self.assertEqual(receipt['reason'], 'verify_input_changed')
                self.assertEqual(self._transitions(), [])

    def test_retention_keeps_the_first_review_while_its_followup_is_open(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, FAIL)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            first, second = self.rows()
            with pipeline.open_pipeline(self.root) as store:
                pruned = store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)
                self.assertEqual((pruned['verifyJobs'], pruned['publishTxns']), (0, 1))
                self.assertIsNotNone(store.verify_job(first['job_id']))
                store.prune_audit(time.time_ns() + 91 * 86400 * 10**9)
            self.assertEqual(self.log(), [])
            self.run_verify()
            self.assert_status('discarded')
            with pipeline.open_pipeline(self.root) as store:
                self.assertEqual(store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)['verifyJobs'], 2)
                store.prune_audit(time.time_ns() + 91 * 86400 * 10**9)
            self.run_verify()
        self.assertEqual((counts, self.rows()), (['inconclusive', 'fail'], []))
        receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
        self.assertEqual((receipt['j2'], receipt['state']), (second['job_id'], 'settled'))

    def test_both_first_review_writers_bind_the_disabled_publication(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                self.setUp()
                self._publish_real_card(review=False)
                self.assertEqual(self.rows(), [])
                if manual:
                    self._enqueue_manual_review_row()
                else:
                    self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 1)
                queued, = self.rows()
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.latest_generation(CARD_REL)['initialReviewJobId'], queued['job_id'])
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    if manual:
                        pairs = [(row['job_id'], row['state']) for row in self.rows()]
                        self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
                        self.assertEqual([(row['job_id'], row['state']) for row in self.rows()], pairs)
                    self.run_verify()
                self.assert_status('verified')
                self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 2))

    def test_first_review_zero_charge_receipt_outlives_the_terminal_job_and_resumes(self):
        self.check_first_unpaid_review_resume(retain_terminal=False)

    def test_first_review_resumes_from_a_changed_cli_with_unpruned_zero_charge_evidence(self):
        self.check_first_unpaid_review_resume(retain_terminal=True)

    def check_first_unpaid_review_resume(self, *, retain_terminal):
        missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                  stderr='')
        cli = self.home / 'fixture-claude'
        config = self.config(verify={'builtins': ['claude']})
        self._publish_real_card()
        old, = self.rows()
        with mock.patch.dict(os.environ, {'MEMVANE_EXTRACTOR_CLAUDE_BIN': str(cli)}), \
                mock.patch('memvane.runtime.api.provider_run', return_value=missing) as adapter:
            self.run_verify(config=config)
            self.run_verify(config=config)
            self.assertEqual((adapter.call_count, self.rows()[0]['state']), (2, 'dropped'))
            self._assert_no_charge_attempt(old['job_id'], 'cli_absent')
            self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['state'], 'initial_unpaid')
            if not retain_terminal:
                at = time.time() + 31 * 86400
                pipeline.maintain(self.root, wiki_root=self.card.parents[1], source_roots=[self.root], now=lambda: at)
                self.assertEqual(self.rows(), [])
                self.assertEqual(self._suppressions('paid_attempt'), {})
            self.assertEqual(verify.reconcile_unreviewed(self.root, config)['queued'], 0)
            cli.write_text('#!/bin/sh\nexit 1\n')
            cli.chmod(0o700)
            self.assertEqual(verify.reconcile_unreviewed(self.root, config)['queued'], 1)
            rebound, = [row for row in self.rows() if row['state'] == 'queued']
            self.assertNotEqual(rebound['job_id'], old['job_id'])
            counts = []
            provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
            with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                self.run_verify(config=config)
                self.run_verify(config=config)
                for _ in range(3):
                    self.assertEqual(verify.reconcile_unreviewed(self.root, config)['queued'], 0)
                    self.assertEqual(self.run_verify(config=config)['processed'], 0)
        self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 2 + int(retain_terminal)))
        transition, = self._transitions()
        self.assertEqual(transition['firstJobId'], rebound['job_id'])
        self.assert_status('verified')

    def test_verify_disabled_after_the_first_verdict_closes_the_unpaid_followup(self):
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            self.assertEqual(len(self.rows()), 2)
            self.run_verify(verify={'enabled': False})
            self.run_verify()
        self.assert_status('generated')
        self.assertEqual((len(counts), self.rows()[-1]['reason']), (1, 'auto_reverify_stopped'))
        self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['reason'], 'verify_disabled')
        self.assertEqual(self._transitions(), [])

    def test_new_source_skip_rule_closes_the_unpaid_followup(self):
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            self.run_verify()
            _, pending = self.rows()
            with mock.patch.object(workspace, 'selected', return_value=({'recallSettings': {'skipPaths': ['docs']}}, {})), \
                    mock.patch.object(workspace, 'recheck'):
                self.run_verify()
            self.run_verify()
            self.assertEqual(paid.call_count, 1)
        self.assert_status('generated')
        self.assertEqual((len(self.rows()), self.rows()[-1]['job_id'], self.rows()[-1]['state']),
                         (2, pending['job_id'], 'done'))
        self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['reason'], 'source_folder_excluded')
        self.assertEqual(self._transitions(), [])

    def test_an_unselected_route_cannot_launch_a_pending_followup(self):
        from memvane.wiki.compile import api as compile_api

        self._publish_real_card()
        original = ({'projectRoot': str(self.root), 'recallSettings': {'skipPaths': []}}, {})
        excluded = ({'projectRoot': str(self.root), 'recallSettings': {'skipPaths': ['docs']}}, {})
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid, \
                mock.patch.object(workspace, 'recheck'):
            with mock.patch.object(workspace, 'selected', return_value=original):
                self.run_verify()
            first, waiting = self.rows()
            for _ in range(3):
                self.assertEqual(compile_api.run(self.root),
                                 {'state': 'deferred', 'reason': 'selected_compile_route_unavailable'})
            self.assertEqual(self.rows(), [first, waiting])
            with mock.patch.object(workspace, 'selected', return_value=excluded):
                self.run_verify()
                self.run_verify()
            paid.assert_called_once()
        self.assertEqual((self.rows()[-1]['job_id'], self.rows()[-1]['state'], self._transitions()),
                         (waiting['job_id'], 'done', []))
        self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['reason'], 'source_folder_excluded')
        self.assert_status('generated')

    def test_same_time_and_bytes_from_a_new_publication_create_a_distinct_automatic_review(self):
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, INCONCLUSIVE, PASS)), counts)
        stamp = time.time_ns()
        original, job, manifest = self._first_card_payload()
        wiki = self.card.parents[1]
        with mock.patch.object(time, 'time_ns', return_value=stamp), \
                mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
                self.assertTrue(verify.publish_first_card(self.root, wiki, job, original, review=True, manifest=manifest))
            self.run_verify()
            first, obsolete = self.rows()
            self.card.unlink()
            with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
                self.assertTrue(verify.publish_first_card(self.root, wiki, job, original, review=True, manifest=manifest))
            self.assertEqual(self.card.read_bytes(), original)
            self.run_verify()
            self.run_verify()
        self.assert_status('verified')
        self.assertEqual(counts, ['inconclusive', 'inconclusive', 'pass'])
        old_first, old_second, new_first, new_followup = self.rows()
        self.assertEqual((old_first['job_id'], old_second['job_id'], old_second['reason']),
                         (first['job_id'], obsolete['job_id'], 'superseded'))
        self.assertNotEqual(old_first['payload']['_publishOrigin'], new_first['payload']['_publishOrigin'])
        self.assertEqual(self._transitions()[0]['secondJobId'], new_followup['job_id'])

    def test_both_reviews_receive_the_same_truncated_source_prefix(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card()
        config = self.config(maxSourceChars=20)
        counts, snippets = [], []
        reply = self._review_provider(iter((INCONCLUSIVE, INCONCLUSIVE)), counts)

        def provider(argv, *, input, **kwargs):
            snippets.append(json.loads(input)['sources'])
            return reply(argv, input=input, **kwargs)

        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify(config=config)
            self.run_verify(config=config)
        self.assertEqual(counts, ['inconclusive', 'inconclusive'])
        self.assertEqual(snippets[0], snippets[1])
        self.assertTrue(snippets[0][0]['truncated'])
        self.assert_status('discarded')

    def test_valid_first_pass_fail_and_unusable_outputs_do_not_open_an_automatic_review(self):
        bad_json = SimpleNamespace(returncode=0, stdout='garbage fixture output', stderr='')
        empty_pass = {**PASS, 'claims': []}
        for answer, status, reason, verdict in ((PASS, 'verified', 'verified', 'pass'),
                                                 (FAIL, 'generated', 'kept', 'fail'),
                                                 (empty_pass, 'generated', 'invalid_verdict', None),
                                                 (bad_json, 'generated', 'invalid_extractor_json', None)):
            with self.subTest(reason=reason):
                self.setUp()
                self._publish_real_card()
                counts = []
                adapter = self._review_provider(iter((answer,)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=adapter) as native:
                    self.run_verify()
                    self.run_verify()
                native.assert_called_once()
                self.assert_status(status)
                row, = self.rows()
                self.assertEqual((row['state'], row['reason']), ('done', reason))
                self.assertEqual((row['payload'].get('_verdict') or {}).get('verdict'), verdict)
                if verdict == 'fail':
                    proof = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                    self.assertEqual((proof['negativeStreak']['count'], proof['negativeStreak']['jobId']),
                                     (1, row['job_id']))
                if verdict is None:
                    self.assertNotIn('inconclusiveReasonClass', row['payload'].get('_verdict') or {})
                self.assertEqual((self._suppressions('verify_recheck'), self._transitions()), ({}, []))

    def test_pre_call_source_change_and_inode_replacement_close_without_recharging(self):
        for changed in ('source', 'inode', 'revision_proof'):
            with self.subTest(changed=changed):
                self.setUp()
                self._publish_real_card()
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    self.assertEqual(len(self.rows()), 2)
                    if changed == 'source':
                        self.source.write_text('Another source revision.\n', encoding='utf-8')
                    elif changed == 'inode':
                        spare = self.card.with_name('test-replacement.tmp')
                        spare.write_bytes(self.card.read_bytes())
                        os.replace(spare, self.card)
                    else:
                        inode = self.card.stat().st_ino
                        sha = self.project.revision(self.source)['sha256']
                        original = self.card.read_bytes()
                        changed_proof = original.replace(sha.encode(), b'0' * 64)
                        self.assertNotEqual(original, changed_proof)
                        self.card.write_bytes(changed_proof)
                    self.run_verify()
                    if changed == 'source':
                        self.source.write_text(SOURCE, encoding='utf-8')
                    self.run_verify()
                self.assert_status('generated')
                self.assertEqual((counts, len(self.rows()), self._transitions()), (['inconclusive'], 2, []))
                self.assertEqual(self.rows()[-1]['reason'], 'auto_reverify_stopped')
                if changed == 'revision_proof':
                    self.assertEqual((self.card.stat().st_ino, self.card.read_bytes()), (inode, changed_proof))

    def test_a_current_replacement_wins_while_an_older_automatic_row_is_queued(self):
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            original = self.card.read_bytes()
            _, pending = self.rows()
            _, replacement, _ = self._first_card_payload()
            next_source = SOURCE + '\nA newer source paragraph.\n'
            self.source.write_text(next_source, encoding='utf-8')
            revision = self.project.revision(self.source)
            rev_lines = 'sourceRevisions:\n' + '\n'.join('  - ' + item for item in wiki_card.dump_source_revisions([revision]))
            image = card_text('generated', source_hash=HASH, extra_fm=rev_lines).encode()
            replacement.update(kind='replace', sourceRevisions=[revision], expectedTargetHash=hashlib.sha256(original).hexdigest())
            self.assertTrue(verify.enqueue_review(self.root, replacement, image))
            self.run_verify()
            self.run_verify()
        self.assert_status('verified')
        superseded = next(row for row in self.rows() if row['job_id'] == pending['job_id'])
        self.assertEqual((superseded['state'], superseded['reason']), ('done', 'superseded'))
        self.assertEqual((counts, len(self.rows()), self._transitions()), (['inconclusive', 'pass'], 3, []))

    def test_invalid_automatic_answer_closes_instead_of_reopening_the_first_review(self):
        invalid = SimpleNamespace(returncode=0, stdout='invalid fixture output', stderr='')
        for answer, reason in (({**PASS, 'claims': []}, 'invalid_verdict'), (invalid, 'invalid_extractor_json')):
            with self.subTest(reason=reason):
                self.setUp()
                self._publish_real_card()
                provider = self._review_provider(iter((INCONCLUSIVE, answer)), [])
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as adapter:
                    self.run_verify()
                    original = self._first_review_records()
                    self.run_verify()
                    self.run_verify()
                    self.assertEqual(adapter.call_count, 2)
                first, second = self.rows()
                self.assertEqual(first['payload']['_verdict']['verdict'], 'inconclusive')
                self.assertEqual((second['state'], second['reason']), ('done', 'auto_reverify_stopped'))
                self.assertIsNone(second['payload'].get('_verdict'))
                self.assert_stopped_followup(second['job_id'], original, reason)
                self.assertEqual(self._transitions(), [])
                self.assert_status('generated')

    def test_first_transport_failure_has_no_reason_class_and_only_valid_retry_opens_a_followup(self):
        self._publish_real_card()
        first = {**INCONCLUSIVE, 'reasons': ['infra']}
        counts = []
        good = self._review_provider(iter((first, PASS)), counts)

        def provider(*args, **kwargs):
            if not counts:
                counts.append('timeout')
                raise subprocess.TimeoutExpired('fixture verifier', 1)
            return good(*args, **kwargs)

        base = time.time()
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider), \
                mock.patch.object(time, 'time', return_value=base) as wall:
            self.run_verify()
            saved, = self.rows()
            self.assertIsNone(saved['payload'].get('_verdict'))
            self.assertEqual(self._suppressions('verify_recheck'), {})
            wall.return_value = base + 29
            self.run_verify()
            self.assertEqual(counts, ['timeout'])
            wall.return_value = base + 30
            self.run_verify()
            closed, following = self.rows()
            self.assertEqual((closed['job_id'], closed['payload']['_verdict']['inconclusiveReasonClass']),
                             (saved['job_id'], 'infra'))
            self.assertEqual(following['state'], 'queued')
            self.run_verify()
            self.run_verify()
        self.assertEqual((counts, len(self._transitions())), (['timeout', 'inconclusive', 'pass'], 1))
        self.assert_status('verified')

    def test_automatic_review_waits_for_a_new_environment_after_proven_cli_absence(self):
        from memvane.wiki.verify import review_queue

        missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                  stderr='')
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, missing, missing, PASS)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as adapter, \
                mock.patch.object(worker, 'verification_environment', return_value='absent') as environment:
            self.run_verify()
            jid = self.rows()[-1]['job_id']
            self.run_verify()
            self.run_verify()
            with pipeline.open_pipeline(self.root) as store:
                self.assertEqual(store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)['verifyJobs'], 0)
                self.assertEqual(len(store.suppression_rows('verify_recheck')), 1)
            before = [(row['job_id'], row['attempt_count']) for row in self.rows()]
            for _ in range(3):
                self.assertFalse(review_queue.has_runnable_deferred_reviews(self.root, self.config()))
                self.run_verify()
            self.assertEqual([(row['job_id'], row['attempt_count']) for row in self.rows()], before)
            self.assertEqual(adapter.call_count, 3)
            self.assertEqual((self.rows()[-1]['job_id'], self.rows()[-1]['state']), (jid, 'deferred'))
            self.assertEqual(self._transitions(), [])
            self.assertEqual(counts, ['inconclusive'])
            environment.return_value = 'repaired'
            self.run_verify()
            self.run_verify()
        self.assert_status('verified')
        self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 2))
        self.assertEqual(self._transitions()[0]['secondJobId'], jid)

    def test_followup_provider_gate_distinguishes_prior_own_and_permanent_limits(self):
        from memvane.wiki.engines import api as engines

        for gate in ('prior', 'own', 'permanent'):
            with self.subTest(gate=gate):
                self.setUp()
                self._publish_real_card()
                now = time.time()
                counts = []
                response = SimpleNamespace(
                    returncode=1, stdout=json.dumps({'_providerLimit': {
                        'code': 'subscription_inactive' if gate == 'permanent' else 'rate_limit_error',
                        **({} if gate == 'permanent' else {'resetAt': now + 90})}}), stderr='')
                replies = (INCONCLUSIVE, PASS) if gate != 'own' else (INCONCLUSIVE, response, PASS)
                provider = self._review_provider(iter(replies), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid, \
                        mock.patch.object(time, 'time', return_value=now) as clock:
                    self.run_verify()
                    first, followup = self.rows()
                    initial = self._first_review_records()
                    if gate != 'own':
                        # The real engine execution records a shared gate under a different operation key.
                        with mock.patch('memvane.runtime.api.provider_run', return_value=response) as foreign:
                            engines.call_paid(self.root, 'claude', 'compile:other-job:claude', 'other-proof',
                                              lambda: engines.run_extractor(engines.builtin_adapter_argv('claude'),
                                                                            {'engine': 'claude'}, 1, self.root))
                        foreign.assert_called_once()
                    self.run_verify()
                    self.run_verify()
                    self.assertEqual((paid.call_count, counts, self._transitions()),
                                     (2 if gate == 'own' else 1, ['inconclusive'], []))
                    if gate == 'prior':
                        self.assertFalse(any(key.startswith(f"verify:{followup['job_id']}:")
                                             for key in self._suppressions('paid_attempt')))
                    clock.return_value = now + 90
                    self.run_verify()
                    self.run_verify()
                one, two = self.rows()
                self.assertEqual((one['job_id'], two['job_id']), (first['job_id'], followup['job_id']))
                if gate == 'permanent':
                    self.assert_status('generated')
                    self.assertEqual((paid.call_count, two['state'], two['reason'], self._transitions()),
                                     (1, 'done', 'auto_reverify_stopped', []))
                    self.assert_stopped_followup(two['job_id'], initial, 'permanent_provider_gate')
                else:
                    self.assert_status('verified')
                    self.assertEqual((paid.call_count, counts, len(self._transitions())),
                                     (3 if gate == 'own' else 2, ['inconclusive', 'pass'], 1))

    def test_a_pending_followup_matches_its_card_across_a_boot_device_change(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card()
        counts = []
        native = self._review_provider(iter((INCONCLUSIVE, FAIL)), counts)
        ledger = pipeline.pipeline_db_path(self.root)
        paths = self.card, self.compile_dir, ledger
        probes = {path.stat().st_ino: path for path in paths}
        original_device = self.card.stat().st_dev
        observed_paths = set()

        class FileStat:
            def __init__(self, observed):
                self.observed = observed
                self.st_dev = observed.st_dev + 1

            def __getattr__(self, field):
                return getattr(self.observed, field)

        def after_reboot(observe):
            def observe_new_device(*args, **kwargs):
                observed = observe(*args, **kwargs)
                if observed.st_dev == original_device:
                    if observed.st_ino in probes:
                        observed_paths.add(probes[observed.st_ino])
                    return FileStat(observed)
                return observed
            return observe_new_device

        with mock.patch('memvane.runtime.api.provider_run', side_effect=native) as paid:
            self.run_verify()
            first, followup = self.rows()
            with ExitStack() as patches:
                accessor = getattr(pathlib, '_NormalAccessor', None)
                for name in ('stat', 'lstat', 'fstat'):
                    observe = getattr(os, name)
                    patches.enter_context(mock.patch.object(os, name, after_reboot(observe)))
                    # Python 3.9 binds os.stat/lstat when pathlib imports its accessor.
                    if accessor is not None and hasattr(accessor, name):
                        patches.enter_context(mock.patch.object(accessor, name, staticmethod(after_reboot(observe))))
                self.assertTrue(all(path.stat().st_dev == original_device + 1 for path in paths))
                observed_paths.clear()
                reports = [self.run_verify(), self.run_verify()]
                self.assertEqual(observed_paths, set(paths))
            self.assertEqual(paid.call_count, 2, reports)
        self.assert_status('discarded')
        saved = self.rows()
        self.assertEqual([row['job_id'] for row in saved], [first['job_id'], followup['job_id']])
        self.assertEqual((counts, saved[-1]['reason']), (['inconclusive', 'fail'], 'discarded'))

    def test_source_retirement_disposes_of_pending_review_without_a_negative(self):
        from memvane.wiki.lifecycle import api as lifecycle

        _, job = self._publish_real_card()
        config = self.config()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            self.run_verify()
            _, followup = self.rows()
            self.source.unlink()
            outcome = lifecycle.retire_deleted_source(
                self.root, config, workspace.selected(self.root), self.project.raw_name, SOURCE_REL,
                job['sourceRevisions'][0]['sha256'])
            self.assertEqual(outcome['state'], 'retired')
            self.assertFalse(self.card.exists())
            self.run_verify()
            self.run_verify()
            self.assertEqual(paid.call_count, 1)
        self.assertEqual((len(self.rows()), self.rows()[-1]['job_id'], self.rows()[-1]['state']),
                         (2, followup['job_id'], 'done'))
        archive_count = lifecycle.retirement_counts(self.root)
        self.assertEqual((archive_count['retiredCount'], archive_count['retiredArchiveCount']), (1, 1))
        self.assertEqual((counts, self._transitions()), (['inconclusive'], []))

    def test_dedup_merge_closes_loser_or_changed_keeper_followup_without_adopting_its_proof(self):
        from memvane.wiki.dedup import wiki_dedup_resolve

        other = '.memvane/wiki/concepts/alternate.md'
        for mode in ('loser', 'keeper_with_ancestry', 'keeper_without_ancestry'):
            with self.subTest(mode=mode):
                self.setUp()
                wiki = self.root / '.memvane/wiki'
                if mode == 'keeper_without_ancestry':
                    image, job, _ = self._first_card_payload()
                    self.assertEqual(pipeline.publish_card(self.root, wiki, Path(CARD_REL).relative_to('.memvane/wiki'),
                                                           image).state, 'published')
                    self.assertTrue(verify.enqueue_review(self.root, job))
                else:
                    self._publish_real_card()
                image, job, manifest = self._first_card_payload(target=other, source_rel='docs/alternate.md')
                image = image.replace(b'Test Card', b'Alternate Label')
                job['expectedTargetHash'] = hashlib.sha256(image).hexdigest()
                with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
                    self.assertTrue(verify.publish_first_card(self.root, wiki, job, image, review=False, manifest=manifest))
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE, INCONCLUSIVE)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
                    self.run_verify()
                    old = self.rows()
                    self.assertEqual(len(old), 1 if mode == 'keeper_without_ancestry' else 2)
                    primary, alternate = (Path(name).relative_to('.memvane/wiki').as_posix()
                                          for name in (CARD_REL, other))
                    deleted = primary if mode == 'loser' else alternate
                    merge = wiki_dedup_resolve.resolve_entry(
                        self.root, wiki, self.compile_dir, {'pageA': primary, 'pageB': alternate, 'score': 0.95},
                        'merge', deleted)
                    self.assertEqual((merge['action'], (wiki / deleted).exists()), ('deleted', False))
                    self.assertEqual(len(pipeline.log_rows(self.root, 'dedup_deleted')), 1)
                    self.run_verify()
                    if mode != 'keeper_without_ancestry':
                        self.assertEqual(self.rows()[-1]['state'], 'done')
                    self.assertEqual(paid.call_count, 1)
                    self.assertEqual(self._transitions(), [])
                    if mode == 'loser':
                        self.assertTrue((self.root / other).exists())
                        self.assertEqual(len(self.rows()), 2)
                        continue
                    reconcile = verify.reconcile_unreviewed(self.root, self.config())
                    if mode == 'keeper_with_ancestry':
                        self.assertEqual((reconcile['queued'], reconcile['legacyUnverified']), (0, 1), reconcile)
                    else:
                        self.assertEqual(reconcile['queued'], 1, reconcile)
                    self.run_verify()
                    self.run_verify()
                self.assert_status('generated')
                if mode == 'keeper_with_ancestry':
                    self.assertEqual((counts, len(self.rows()), self._transitions()), (['inconclusive'], 2, []))
                    continue
                self.assertEqual((counts, len(self.rows()), self._transitions()),
                                 (['inconclusive', 'inconclusive'], 2, []))

    def test_first_verifier_absence_closes_without_a_paid_entry_or_followup(self):
        self._publish_real_card()
        missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                  stderr='')
        with mock.patch('memvane.runtime.api.provider_run', return_value=missing) as adapter:
            for _ in range(4):
                self.run_verify()
        first, = self.rows()
        self.assertEqual((first['state'], first['reason'], first['attempt_count']), ('dropped', 'requeue_exhausted', 2))
        self.assertNotIn('_verdict', first['payload'])
        self.assertEqual(adapter.call_count, 2)
        self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['state'], 'initial_unpaid')
        self._assert_no_charge_attempt(first['job_id'], 'cli_absent')
        self.assert_status('generated')

    def test_automatic_discards_depend_on_host_proof_and_observed_verifier_input(self):
        for case, second in (('C02', FAIL), ('C21', FAIL), ('C22-pass', PASS), ('C22-negative', FAIL),
                             ('C23', FAIL)):
            with self.subTest(case=case):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card()
                counts = []
                invoke = self._review_provider(iter((INCONCLUSIVE, second)), counts)

                def adapter(*args, **kwargs):
                    response = invoke(*args, **kwargs)
                    if case == 'C02' and len(counts) == 2:
                        body = json.loads(response.stdout)
                        body['_qmd']['verifyInvocation']['model'] = 'changed-fixture-model'
                        response.stdout = json.dumps(body)
                    return response

                cli = self.home / 'verify-fixture-cli'
                cli.write_text('#!/bin/sh\nexit 80\n', encoding='utf-8')
                cli.chmod(0o700)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=adapter), \
                        mock.patch.dict(os.environ, {'MEMVANE_EXTRACTOR_CLAUDE_BIN': str(cli)}):
                    if case.startswith('C22'):
                        with mock.patch.object(worker, '_host_discard_state', return_value=(False, None)):
                            self.run_verify()
                            self.assertEqual(len(self.rows()), 2)
                            self.run_verify()
                    else:
                        self.run_verify()
                        self.assertEqual(len(self.rows()), 2)
                        initial = self._first_review_records()
                        if case == 'C21':
                            cli.write_text('#!/bin/sh\nexit 81\n', encoding='utf-8')
                        if case == 'C23':
                            with mock.patch.object(route_api, 'bundle_fingerprint', return_value='new-under-lock'):
                                self.run_verify()
                        else:
                            self.run_verify()
                    self.run_verify()
                end = {'C21': 'discarded', 'C22-pass': 'verified'}.get(case, 'generated')
                self.assert_status(end)
                self.assertEqual((counts, len(self.rows())), (['inconclusive', second['verdict']], 2))
                first_row, second_row = self.rows()
                self.assertEqual(second_row['state'], 'done')
                if case == 'C02':
                    self.assertIsNone(second_row['payload'].get('_verdict'))
                    self.assert_stopped_followup(second_row['job_id'], initial, 'verify_input_changed')
                else:
                    self.assertEqual(self._transitions()[0]['firstJobId'], first_row['job_id'])
                if case in ('C22-negative', 'C23'):
                    self.assertEqual(second_row['reason'], 'kept')
                    self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])
                if case == 'C23':
                    self.assertEqual(sum(row.get('discardBlocked') == 'wiki_hosts_changed' for row in self.log()), 1)

    def test_verified_replacement_inconclusive_is_observed_without_a_followup(self):
        self._publish_real_card()
        counts = []
        verdict = {**INCONCLUSIVE, 'reasons': ['insufficient_evidence']}
        provider = self._review_provider(iter((PASS, verdict)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            visible = self.card.read_bytes()
            self._enqueue_new_revision('A replacement with insufficient evidence.\n')
            self.assertTrue(self.rows()[-1]['has_blob'])
            self.run_verify()
            self.run_verify()
        self.assertEqual(counts, ['pass', 'inconclusive'])
        self.assertEqual(self.card.read_bytes(), visible)
        _, replaced = self.rows()
        self.assertEqual((replaced['state'], replaced['reason'], replaced['has_blob']), ('done', 'kept', 0))
        self.assertEqual(replaced['payload']['_verdict']['inconclusiveReasonClass'], 'insufficient_evidence')
        self.assertEqual((self._transitions(), self._suppressions('verify_recheck')), ([], {}))

    def _enqueue_new_revision(self, source):
        visible = self.card.read_bytes()
        image, job, _ = self._first_card_payload(source)
        job.update(kind='replace', expectedTargetHash=hashlib.sha256(visible).hexdigest())
        self.assertTrue(verify.enqueue_review(self.root, job, image))

    def test_new_replacement_supersedes_a_paid_old_followup(self):
        for second in (PASS, FAIL):
            with self.subTest(verdict=second['verdict']):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card()
                counts = []
                new_source = SOURCE + '\nA newer source generation.\n'
                reply = self._review_provider(iter((INCONCLUSIVE, second, PASS)), counts)

                def invoke(*args, **kwargs):
                    result = reply(*args, **kwargs)
                    if len(counts) == 2:
                        self.source.write_text(new_source, encoding='utf-8')
                    return result

                with mock.patch('memvane.runtime.api.provider_run', side_effect=invoke):
                    self.run_verify()
                    self.run_verify()
                    self.assert_status('generated')
                    first, old_followup = self.rows()
                    self.assertEqual(old_followup['payload']['_verdict']['verdict'], second['verdict'])
                    self._enqueue_new_revision(new_source)
                    self.run_verify()
                    self.run_verify()
                self.assert_status('verified')
                self.assertEqual((counts, len(self.rows()), self._transitions()),
                                 (['inconclusive', second['verdict'], 'pass'], 3, []))
                self.assertEqual([row['job_id'] for row in self.rows()[:2]], [first['job_id'], old_followup['job_id']])
                self.assertEqual((self.rows()[1]['state'], self.rows()[2]['reason']), ('done', 'verified'))

    def test_negative_followup_cannot_discard_after_source_aba_or_card_cas_loss(self):
        for change in ('source', 'card'):
            with self.subTest(change=change):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card()
                counts = []
                reply = self._review_provider(iter((INCONCLUSIVE, FAIL)), counts)

                def invoke(*args, **kwargs):
                    result = reply(*args, **kwargs)
                    if len(counts) == 2:
                        path = self.source if change == 'source' else self.card
                        path.write_bytes(path.read_bytes() + b'\nA physical edit during the review.\n')
                    return result

                with mock.patch('memvane.runtime.api.provider_run', side_effect=invoke):
                    self.run_verify()
                    self.run_verify()
                    if change == 'source':
                        self.source.write_text(SOURCE, encoding='utf-8')
                    self.run_verify()
                self.assert_status('generated')
                self.assertEqual((counts, len(self.rows()), self._transitions()), (['inconclusive', 'fail'], 2, []))
                self.assertEqual(self.rows()[-1]['state'], 'done')
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

    def test_followup_recovery_across_cli_and_host_environments(self):
        from memvane.wiki.verify import review_queue

        missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                  stderr='')
        for case, outages, result in (('B23', 1, PASS), ('B35', 4, PASS), ('B37', 2, PASS),
                                      ('B38', 2, FAIL), ('B41', 2, PASS), ('B44', 2, PASS)):
            with self.subTest(case=case):
                self.setUp()
                self._publish_real_card()
                counts = []
                provider = self._review_provider(iter([INCONCLUSIVE, *([missing] * outages), result]), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as adapter, \
                        mock.patch.object(worker, 'verification_environment', return_value='A') as environment, \
                        mock.patch.object(worker, '_host_discard_state', return_value=(True, ([], 'old'))) as hosts:
                    self.run_verify()
                    first, second = self.rows()
                    first_proof = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                    for _ in range(min(outages, 2)):
                        self.run_verify()
                        self._assert_no_charge_attempt(second['job_id'], 'cli_absent')
                        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'], first_proof)
                    if outages > 1:
                        self.assertEqual(self.rows()[-1]['state'], 'deferred')
                    if case == 'B35':
                        environment.return_value = 'B'
                        for _ in range(2):
                            self.run_verify()
                            self._assert_no_charge_attempt(second['job_id'], 'cli_absent')
                        self.assertEqual(self.rows()[-1]['state'], 'deferred')
                        for observed in ('A', 'B'):
                            environment.return_value = observed
                            self.run_verify()
                            self.assertEqual(adapter.call_count, 5)
                        saved = self._suppressions('verify_recheck')[CARD_REL]['payload']
                        self.assertEqual(saved['failedEnvironments'], ['A', 'B'])
                    if case in ('B37', 'B38', 'B41'):
                        hosts.return_value = True, ([], 'new')
                    if case == 'B41':
                        for bundle in ('new', 'old'):
                            hosts.return_value = True, ([], bundle)
                            self.assertFalse(review_queue.has_runnable_deferred_reviews(self.root, self.config()))
                            self.run_verify()
                        self.assertEqual(self.rows()[-1]['state'], 'deferred')
                        self.assertEqual(adapter.call_count, 3)
                    if case == 'B44':
                        environment.return_value = 'B'
                        self.assertTrue(review_queue.has_runnable_deferred_reviews(self.root, self.config()))
                        review_queue.remember_deferred_review_offer(self.root)
                        self.assertFalse(review_queue.has_runnable_deferred_reviews(self.root, self.config()))
                        self.assertEqual(self.verify_after_owner_restart(environment='A')['processed'], 0)
                        self.assertEqual(self.rows()[-1]['state'], 'deferred')
                        environment.return_value = 'A'
                        self.run_verify()
                        self.assertEqual((adapter.call_count, self.rows()[-1]['state']), (3, 'deferred'))
                    environment.return_value = 'C' if case == 'B35' else 'B'
                    self.run_verify()
                    environment.return_value = 'after-closure'
                    self.run_verify()
                    self.assertEqual(adapter.call_count, 2 + outages)
                self.assertEqual(counts, ['inconclusive', result['verdict']])
                settled = self.rows()
                self.assertEqual([row['job_id'] for row in settled], [first['job_id'], second['job_id']])
                self.assertEqual((settled[-1]['state'], settled[-1]['reason']),
                                 ('done', 'kept' if case == 'B38' else 'verified'))
                self.assert_status('generated' if case == 'B38' else 'verified')
                if case == 'B38':
                    streak = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']
                    self.assertEqual((streak['count'], streak['jobId']), (1, second['job_id']))

    def test_automatic_followup_releases_only_authorized_presubmit_failures(self):
        from memvane.kernel.resource_deferred import ResourceDeferred

        def missing(*_args, **_kwargs):
            raise FileNotFoundError('fixture selected adapter was removed')

        def deferred(*_args, **_kwargs):
            raise ResourceDeferred('provider_inside_compute')

        def mark(reason):
            return SimpleNamespace(returncode=75, stdout=json.dumps({'_notStarted': {'version': 1,
                                            'reason': 'admission'}}), stderr=reason)

        for rejected, tries, proof in ((lambda *_a, **_k: mark('provider_lease_invalid'), 1, 'admission'),
                                       (lambda *_a, **_k: mark('provider_inside_compute'), 1, 'admission'),
                                       (deferred, 1, 'admission'), (missing, 2, 'cli_absent')):
            with self.subTest(proof=proof, rejected=rejected):
                self.setUp()
                self._publish_real_card()
                calls = []
                provider = self._review_provider(iter((INCONCLUSIVE, PASS)), calls)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as adapter, \
                        mock.patch.object(worker, 'verification_environment', return_value='A') as environment:
                    self.run_verify()
                    jid = self.rows()[-1]['job_id']
                    adapter.side_effect = rejected
                    for _ in range(tries):
                        self.run_verify()
                        self._assert_no_charge_attempt(jid, proof)
                    self.assertEqual(self.rows()[-1]['state'], 'queued' if tries == 1 else 'deferred')
                    environment.return_value = 'B'
                    adapter.side_effect = provider
                    self.run_verify()
                    self.run_verify()
                self.assertEqual((calls, len(self.rows())), (['inconclusive', 'pass'], 2))
                self.assertEqual(self.rows()[-1]['job_id'], jid)
                self.assert_status('verified')

    def test_previous_paid_timeout_cannot_be_erased_by_cli_absence(self):
        missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                  stderr='')
        for first_job in (False, True):
            with self.subTest(first_job=first_job):
                self.setUp()
                self._publish_real_card()
                counts = []
                replies = iter((('timeout', missing, missing, INCONCLUSIVE) if first_job
                                else (INCONCLUSIVE, 'timeout', missing, missing)))

                def invoke(*args, **kwargs):
                    reply = next(replies)
                    if reply == 'timeout':
                        counts.append('timeout')
                        raise subprocess.TimeoutExpired('fixture', 1)
                    return self._review_provider(iter((reply,)), counts)(*args, **kwargs)

                clock = time.time()
                with mock.patch('memvane.runtime.api.provider_run', side_effect=invoke) as adapter, \
                        mock.patch.object(worker, 'verification_environment', return_value='A') as environment, \
                        mock.patch.object(time, 'time', return_value=clock) as wall:
                    self.run_verify()
                    if not first_job:
                        initial = self._first_review_records()
                        self.run_verify()
                    wall.return_value = clock + 30
                    self.run_verify()
                    self.run_verify()
                    self.assertEqual(adapter.call_count, 3 if first_job else 4)
                    environment.return_value = 'B'
                    if first_job:
                        verify.reconcile_unreviewed(self.root, self.config())
                    self.run_verify()
                    self.run_verify()
                self.assertEqual((counts, len(self.rows()), self._transitions()),
                                 ((['timeout', 'inconclusive'] if first_job else ['inconclusive', 'timeout']), 2, []))
                self.assert_status('generated')
                self.assertEqual(self.rows()[-1]['reason'], 'kept' if first_job else 'auto_reverify_stopped')
                if not first_job:
                    self.assert_stopped_followup(self.rows()[-1]['job_id'], initial, 'requeue_exhausted')

    def test_general_environment_resume_does_not_take_an_automatic_job(self):
        for automatic_first in (False, True):
            with self.subTest(automatic_first=automatic_first):
                self.setUp()
                self._check_environment_owners(automatic_first)

    def _check_environment_owners(self, automatic_first):
        from memvane.wiki.verify import review_queue

        image, origin, _ = self._first_card_payload()
        if automatic_first:
            self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        else:
            self._publish_real_card()
        other_target = '.memvane/wiki/concepts/ordinary-replacement.md'
        other = self.root / other_target
        original = image.replace(b'status: generated', b'status: verified')
        other.write_bytes(original)
        replacement = {**origin, 'targetPath': other_target, 'kind': 'replace',
                       'expectedTargetHash': hashlib.sha256(original).hexdigest()}
        missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                  stderr='')
        counts = []

        def provider(argv, *, input, **kwargs):
            target = json.loads(input)['card']['path']
            label = phase[target]
            response = missing if label == 'away' else PASS if label == 'repaired' else INCONCLUSIVE
            return self._review_provider(iter((response,)), counts)(argv, input=input, **kwargs)

        phase = {CARD_REL: 'first', other_target: 'away'}
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider), \
                mock.patch.object(worker, 'verification_environment', return_value='old') as environment:
            self.run_verify()
            self.assertTrue(verify.enqueue_review(self.root, replacement, image))
            phase[CARD_REL] = 'away'
            self.run_verify()
            self.run_verify()
            with pipeline.open_pipeline(self.root) as store:
                pending = {row['payload']['targetPath']: row['jobId']
                           for row in store.queued_jobs('verify', states=('deferred',))}
                self.assertEqual(set(pending), {CARD_REL, other_target})
                if automatic_first:
                    store.resume_auto_reviews(lambda _job: 'new', lambda job, publish: review_queue.auto_resume_state(
                        self.root, self.config(), job, publish))
                    active, held = CARD_REL, other_target
                else:
                    store.resume_environment_reviews(lambda _job: 'new')
                    active, held = other_target, CARD_REL
                self.assertEqual(store.verify_job(pending[active])['state'], 'queued')
                self.assertEqual(store.verify_job(pending[held])['state'], 'deferred')
            verify.reload_unreviewed(self.root, self.config())
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                active_jobs = store.queued_jobs('verify', states=('queued', 'deferred'))
                self.assertEqual({row['jobId'] for row in active_jobs}, set(pending.values()))
            self.assertEqual(verify.enqueue_manual_review(self.root, self.config(), CARD_REL)['reason'], 'already_queued')
            phase.update({CARD_REL: 'repaired', other_target: 'repaired'})
            environment.return_value = 'new'
            if automatic_first:
                from memvane.runtime import api as runtime
                from memvane.sync import product_sync_worker

                service = self.tmp / 'review-sync-wake'
                service.mkdir(mode=0o700)
                queue = runtime.wake_queue(service)
                decision = {'projectRoot': str(self.root)}
                with mock.patch.object(workspace, 'request_compile',
                                       side_effect=lambda root, *_args, **_kw: queue.offer('laya-compile', str(root))):
                    for _ in range(2):
                        product_sync_worker._wake_capacity_jobs(decision, {}, None)
                wake, = queue.pending()
                self.assertEqual((wake['kind'], wake['target']), ('laya-compile', str(self.root)))
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual({row['jobId'] for row in store.queued_jobs('verify', states=('queued', 'deferred'))},
                                     set(pending.values()))
                self.assertEqual(self._transitions(), [])
            self.run_verify()
        self.assertEqual(counts, ['inconclusive', 'pass', 'pass'])
        self.assertEqual(len(self.rows()), 4 if automatic_first else 3)
        transition, = self._transitions()
        self.assertEqual(transition['secondJobId'], pending[CARD_REL])
        self.assertEqual(bool(transition['planId']), automatic_first)
        self.assert_status('verified')
        self.assertIn('status: verified', other.read_text(encoding='utf-8'))

    def test_old_claim_cannot_publish_the_saved_second_verdict(self):
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
        publish = worker._commit_verified_image

        def release_and_publish(root, config, job, live, wiki, rendered, expected, store, authorize):
            token, = store._conn.execute("SELECT claim_token FROM verify_jobs WHERE state='claimed'").fetchone()
            self.assertEqual(store.release_verify_claim(token), 1)
            return publish(root, config, job, live, wiki, rendered, expected, store, authorize)

        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            second = self.rows()[-1]['job_id']
            with mock.patch.object(worker, '_commit_verified_image', side_effect=release_and_publish):
                self.run_verify()
            self.assert_status('generated')
            self.assertEqual(self.rows()[-1]['payload']['_verdict']['verdict'], 'pass')
            self.assertEqual(self._transitions(), [])
            self.assertEqual(self.verify_after_owner_restart(produced=[CARD_REL])['processed'], 1)
        self.assert_status('verified')
        self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 2))
        self.assertEqual(self._transitions()[0]['secondJobId'], second)

    def test_automatic_pass_waits_for_the_same_source_and_reuses_the_answer(self):
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)

        def change_source_after_answer(*args, **kwargs):
            answer = provider(*args, **kwargs)
            if counts == ['inconclusive', 'pass']:
                self.source.write_text('Different bytes while verifying.\n', encoding='utf-8')
            return answer

        with mock.patch('memvane.runtime.api.provider_run', side_effect=change_source_after_answer):
            self.run_verify()
            jid = self.rows()[-1]['job_id']
            self.run_verify()
            self.assert_status('generated')
            self.assertEqual((self.rows()[-1]['state'], self.rows()[-1]['reason']), ('deferred', 'publish_held'))
            self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['verdict'], 'inconclusive')
            self.assertEqual(self._transitions(), [])
            self.run_verify()
            self.source.write_text(SOURCE, encoding='utf-8')
            self.run_verify()
        self.assert_status('verified')
        self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 2))
        self.assertEqual(self._transitions()[0]['secondJobId'], jid)

    def test_uncommitted_automatic_reservation_reuses_the_saved_first_verdict(self):
        self._publish_real_card()
        counts = []
        first = {**INCONCLUSIVE, 'reasons': ['insufficient_evidence']}
        provider = self._review_provider(iter((first, PASS)), counts)
        with pipeline.open_pipeline(self.root) as store:
            # Fault injection only. The production writer supplies both verify rows.
            store._conn.executescript("CREATE TRIGGER reject_followup BEFORE INSERT ON verify_jobs "
                                      "WHEN json_type(NEW.payload_json,'$._autoReverify')='object' "
                                      "BEGIN SELECT RAISE(ABORT,'fixture reservation rollback'); END;")
        try:
            with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                self.run_verify()
        finally:
            with pipeline.open_pipeline(self.root) as store:
                store._conn.executescript('DROP TRIGGER reject_followup;')
        self.assertEqual(counts, ['inconclusive'])
        only, = self.rows()
        self.assertEqual((only['state'], only['payload']['_verdict']['verdict']), ('queued', 'inconclusive'))
        self.assertEqual(only['payload']['_verdict']['inconclusiveReasonClass'], 'insufficient_evidence')
        self.assertEqual(self._suppressions('verify_recheck'), {})
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            self.assertEqual(counts, ['inconclusive'])
            self.assertEqual(len(self.rows()), 2)
            receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
            self.assertEqual((receipt['j1'], receipt['first']['inconclusiveReasonClass'], self._transitions()),
                             (only['job_id'], 'insufficient_evidence', []))
            self.run_verify()
        self.assertEqual(len(self._transitions()), 1)
        self.assert_status('verified')

    def test_first_recheck_commit_survives_lost_wake_or_interruption_before_reservation(self):
        for point in ('before', 'after'):
            with self.subTest(point=point):
                self.setUp()
                self._publish_real_card()
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    store_type = type(store)
                commit = store_type.commit_negative_kept_and_finish
                first = {**INCONCLUSIVE, 'reasons': ['insufficient_evidence']}
                counts = []
                provider = self._review_provider(iter((first, PASS)), counts)

                def interrupt(*args, **kwargs):
                    if point == 'after':
                        self.assertTrue(commit(*args, **kwargs))
                    raise SystemExit(point)

                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as adapter:
                    with mock.patch.object(store_type, 'commit_negative_kept_and_finish', interrupt):
                        with self.assertRaises(SystemExit):
                            self.run_verify()
                    first_row = self.rows()[0]
                    self.assertEqual(first_row['payload']['_verdict']['inconclusiveReasonClass'], 'insufficient_evidence')
                    self.assertEqual((adapter.call_count, len(self.rows())), (1, 2 if point == 'after' else 1))
                    if point == 'before':
                        self.run_verify()
                    _, followup = self.rows()
                    receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
                    self.assertEqual((receipt['j1'], receipt['j2'], receipt['first']['inconclusiveReasonClass']),
                                     (first_row['job_id'], followup['job_id'], 'insufficient_evidence'))
                    self.assertEqual((self._transitions(), adapter.call_count), ([], 1))
                    self.run_verify()
                    self.run_verify()
                self.assertEqual((adapter.call_count, len(self.rows()), len(self._transitions())), (2, 2, 1))
                self.assert_status('verified')

    def test_first_queue_commit_without_publication_cannot_become_the_automatic_anchor(self):
        image, job, manifest = self._first_card_payload()
        wiki = self.root / '.memvane/wiki'
        with mock.patch.object(pipeline, 'publish_card', side_effect=OSError('publish interrupted')):
            self.assertFalse(verify.publish_first_card(self.root, wiki, job, image, review=True, manifest=manifest))
        abandoned, = self.rows()
        with mock.patch('memvane.runtime.api.provider_run') as adapter:
            self.run_verify()
            adapter.assert_not_called()
        self.assertEqual(self.rows()[0]['reason'], 'card_missing')
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            self.run_verify()
        self.assertEqual((len(self.rows()), counts), (3, ['inconclusive', 'pass']))
        self.assertNotEqual(self._transitions()[0]['firstJobId'], abandoned['job_id'])
        self.assert_status('verified')

    def test_interrupted_first_publication_only_pays_for_the_committed_generation(self):
        for point in ('before_rename', 'after_rename'):
            with self.subTest(point=point):
                self.setUp()
                image, job, manifest = self._first_card_payload()
                with pipeline.open_pipeline(self.root) as store:
                    store_type = type(store)
                failure = SystemExit('writer interruption')
                if point == 'before_rename':
                    patcher = mock.patch('memvane.wiki.pipeline.publish.rename_noreplace', side_effect=failure)
                else:
                    patcher = mock.patch.object(store_type, 'finish_publish_txn', side_effect=failure)
                with patcher, self.assertRaises(SystemExit):
                    verify.publish_first_card(self.root, self.root / '.memvane/wiki', job, image,
                                              review=True, manifest=manifest)
                interrupted, = self.rows()
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual((len(store.open_publish_txns()), store.generation_records([CARD_REL])), (1, []))
                self.assertEqual(self.card.exists(), point == 'after_rename')
                counts = []
                reply = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=reply):
                    self.run_verify()
                    self.run_verify()
                    self.run_verify()
                self.assert_status('verified')
                self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 2))
                transition, = self._transitions()
                self.assertEqual(transition['firstJobId'], interrupted['job_id'])
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.open_publish_txns(), [])
                    generated, = store.generation_records([CARD_REL])
                    self.assertEqual(generated['initialReviewJobId'], interrupted['job_id'])

    def test_saved_automatic_verdict_survives_each_discard_writer_boundary(self):
        for point in ('temp', 'prepare', 'exchange', 'stage3', 'cleanup', 'ambiguous'):
            with self.subTest(point=point):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card()
                counts = []
                invoke = self._review_provider(iter((INCONCLUSIVE, FAIL)), counts)
                with pipeline.open_pipeline(self.root) as store:
                    store_type = type(store)
                error = OSError(errno.EIO, 'discard writer interrupted')
                if point == 'temp':
                    patcher = mock.patch('memvane.wiki.pipeline.publish._write_temp', side_effect=error)
                elif point == 'exchange':
                    patcher = mock.patch('memvane.kernel.atomic_rename.rename_exchange', side_effect=error)
                elif point == 'cleanup':
                    unlink = os.unlink

                    def stop_cleanup(path, *args, **kwargs):
                        if '.discard-' in str(path):
                            raise error
                        return unlink(path, *args, **kwargs)

                    patcher = mock.patch('os.unlink', side_effect=stop_cleanup)
                else:
                    symbol = '_commit_prepared_intent' if point == 'prepare' else '_commit_discard_stage3'
                    patcher = mock.patch.object(store_type, symbol, side_effect=error)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=invoke):
                    self.run_verify()
                    jid = self.rows()[-1]['job_id']
                    initial = self._first_review_records()
                    with patcher:
                        self.run_verify()
                    self.assertEqual(self.rows()[-1]['payload']['_verdict']['verdict'], 'fail')
                    if point == 'ambiguous':
                        temp, = self._discard_temps()
                        temp.unlink()
                        temp.write_bytes(b'Unproved displaced file.')
                    else:
                        self.assertEqual(len(self._transitions()), int(point == 'cleanup'))
                    if point == 'prepare':
                        orphan, = self._discard_temps()
                        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                        old = orphan.stat().st_mtime - 120
                        os.utime(orphan, (old, old))
                    for _ in range(3):
                        self.run_verify()
                self.assert_status('discarded')
                self.assertEqual((counts, len(self.rows()), self.rows()[-1]['job_id']),
                                 (['inconclusive', 'fail'], 2, jid))
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                self.assertEqual(self.rows()[-1]['state'], 'done')
                if point == 'ambiguous':
                    self.assertEqual(temp.read_bytes(), b'Unproved displaced file.')
                    self.assert_stopped_followup(jid, initial, 'changed_before_verify')
                    self.assertEqual(sum(row.get('reason') == 'unproved_displaced_regular_temp' for row in self.log()), 1)
                    self.assertEqual(len(self._suppressions('preserved_discard_temp')), 1)
                    receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
                    self.assertEqual((receipt['state'], receipt['j2']), ('stopped', jid))
                else:
                    self.assertEqual((self._discard_temps(), self.rows()[-1]['reason']), ([], 'discarded'))
                    self.assertEqual([row['secondJobId'] for row in self._transitions()], [jid])

    def test_automatic_source_io_retries_are_bounded_and_a_saved_pass_resumes(self):
        for fault in ('source_probe', 'card_read', 'pending_refresh', 'after_answer'):
            with self.subTest(fault=fault):
                self.setUp()
                self._publish_real_card()
                counts = []
                atom = time.time()
                reply = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=reply), \
                        mock.patch.object(time, 'time', return_value=atom) as wall:
                    self.run_verify()
                    jid = self.rows()[-1]['job_id']
                    first = self._first_review_records()
                    after_answer = fault == 'after_answer'
                    if after_answer:
                        real = worker.source_freshness

                        def source_freshness(*args):
                            return {'state': 'unknown'} if len(counts) == 2 else real(*args)

                        patcher = mock.patch.object(worker, 'source_freshness', side_effect=source_freshness)
                    elif fault == 'source_probe':
                        patcher = mock.patch.object(worker, 'snapshot_revision_evidence',
                                                    return_value=([], {'state': 'unknown'}, {}))
                    elif fault == 'pending_refresh':
                        patcher = mock.patch.object(worker.wiki_freshness, 'unresolved_pending_refreshes_strict',
                                                    return_value=None)
                    else:
                        patcher = mock.patch.object(worker, '_read_review_image',
                                                    return_value=(None, ('queued', 'card_unreadable', False)))
                    with patcher:
                        for due in (0, 0, 30, 150, 151):
                            wall.return_value = atom + due
                            self.run_verify()
                    row = self.rows()[-1]
                    self.assertEqual((row['job_id'], row['state']), (jid, 'deferred' if after_answer else 'done'))
                    receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
                    self.assertEqual((receipt['state'], receipt['reason']),
                                     ('deferred', 'publish_held') if after_answer else ('stopped', 'requeue_exhausted'))
                    if after_answer:
                        self.assertEqual(self._first_review_records(), first)
                    else:
                        self.assert_stopped_followup(jid, first, 'requeue_exhausted')
                    self.assertEqual(self._transitions(), [])
                    self.assert_status('generated')
                    self.assertEqual(counts, ['inconclusive', 'pass'] if after_answer else ['inconclusive'])
                    self.run_verify()
                    self.run_verify()
                self.assertEqual((len(self.rows()), self.rows()[-1]['job_id']), (2, jid))
                self.assert_status('verified' if after_answer else 'generated')
                self.assertEqual((len(counts), len(self._transitions())), (2, 1) if after_answer else (1, 0))

    def test_second_review_replays_after_each_pre_raw_crash_boundary(self):
        for boundary, paid_second, result in (('claim', 0, 'verified'), ('entered', 0, 'verified'),
                                               ('answered', 1, 'verified'), ('answered_twice', 2, 'generated')):
            with self.subTest(boundary=boundary):
                self.setUp()
                self._publish_real_card()
                counts = []
                provider = self._review_provider(iter([INCONCLUSIVE] + [PASS] * (2 if paid_second else 1)), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    jid = self.rows()[-1]['job_id']
                    initial = self._first_review_records()
                    symbol = {'claim': 'call_paid', 'entered': 'run_extractor'}.get(boundary)
                    patcher = (mock.patch.object(worker.engines, symbol, side_effect=OSError(boundary)) if symbol
                               else mock.patch.object(worker, '_record_raw_verdict', side_effect=OSError(boundary)))
                    with patcher:
                        for _ in range(2 if boundary == 'answered_twice' else 1):
                            with self.assertRaises(OSError):
                                self.run_verify()
                    self.assertEqual(len(counts), 1 + paid_second)
                    self.run_verify()
                    self.run_verify()
                self.assert_status(result)
                self.assertEqual((self.rows()[-1]['job_id'], len(self.rows())), (jid, 2))
                if result == 'generated':
                    self.assertEqual((len(counts), self.rows()[-1]['reason']), (3, 'auto_reverify_stopped'))
                    self.assert_stopped_followup(jid, initial, 'requeue_exhausted')
                else:
                    self.assertEqual(len(counts), 2 + paid_second)
                    self.assertEqual(len(self._transitions()), 1)

    def test_second_pass_recovery_uses_the_original_render_and_audits_once(self):
        for point in ('before_temp', 'saved_intent', 'after_exchange', 'after_publish_tx', 'before_verify_tx'):
            with self.subTest(point=point):
                self.setUp()
                self._publish_real_card()
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    store_type = type(store)
                if point in ('before_temp', 'before_verify_tx'):
                    patcher = mock.patch.object(pipeline, 'publish_card')
                    real = pipeline.publish_card
                elif point in ('saved_intent', 'after_exchange'):
                    patcher = mock.patch('memvane.wiki.pipeline.publish._exchange')
                    real, _ = patcher.get_original()
                else:
                    real = store_type.finish_publish_txn
                    patcher = mock.patch.object(store_type, 'finish_publish_txn', autospec=True)

                def interrupted(*args, **kwargs):
                    if point in ('after_exchange', 'after_publish_tx', 'before_verify_tx'):
                        real(*args, **kwargs)
                    raise SystemExit('verify writer interrupted')

                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    with patcher as fault:
                        fault.side_effect = interrupted
                        with self.assertRaises(SystemExit):
                            self.run_verify()
                    self.assertEqual(self._transitions(), [])
                    self.assertEqual(counts, ['inconclusive', 'pass'])
                    rendered = self.rows()[-1]['payload']['_verdict']['rendered']
                    self.run_verify()
                    self.run_verify()
                self.assertEqual(self.card.read_text(encoding='utf-8'), rendered)
                self.assertEqual((len(self._transitions()), len(counts), len(self.rows())), (1, 2, 2))
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual((store.open_verify_jobs(), store.open_publish_txns()), ([], []))

    def test_same_second_followup_settlements_remain_independent_after_audit_cleanup(self):
        stamp = time.time_ns()
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, PASS, INCONCLUSIVE, INCONCLUSIVE, PASS, PASS)), counts)
        wiki = self.card.parents[1]
        other_cards = [f'.memvane/wiki/concepts/independent-{index}.md' for index in (1, 2)]
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_type = type(store)
        finish = store_type.finish_verify_job

        def stop_after_settlement(store, job_id, token, state, reason, **kwargs):
            committed = finish(store, job_id, token, state, reason, **kwargs)
            if reason == 'verified':
                self.assertTrue(committed)
                raise SystemExit('after final verify transaction')
            return committed

        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            self.run_verify()
            with mock.patch.object(store_type, 'finish_verify_job', stop_after_settlement):
                with self.assertRaises(SystemExit):
                    self.run_verify()
            settled, = self._transitions()
            for _ in range(2):
                self.assertEqual(self.run_verify()['processed'], 0)
            self.assertEqual((paid.call_count, self._transitions()), (2, [settled]))
            with mock.patch.object(time, 'time_ns', return_value=stamp):
                for index, target in enumerate(other_cards, 1):
                    image, job, manifest = self._first_card_payload(target=target,
                                                                    source_rel=f'docs/independent-{index}.md')
                    with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
                        self.assertTrue(verify.publish_first_card(self.root, wiki, job, image,
                                                                 review=True, manifest=manifest))
                for _ in range(3):
                    self.run_verify()
            later = [transition for transition in self._transitions()
                     if transition['secondJobId'] != settled['secondJobId']]
            self.assertEqual((paid.call_count, len(later), len(self.rows())), (6, 2, 6))
            for field in ('firstJobId', 'secondJobId', 'publishOrigin'):
                self.assertEqual(len({transition[field] for transition in later}), 2)
            self.assertEqual([entry['to'] for entry in later], ['verified', 'verified'])
            for target in other_cards:
                self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))
            with pipeline.open_pipeline(self.root) as store:
                receipts = store.suppression_rows('verify_recheck')
                timestamps = [row['created_ns'] for row in store.query_audit('verify_log')
                              if row['target_path'] in other_cards and
                              row['payload'].get('event') == 'wiki.verify.transition']
                self.assertEqual(timestamps, [stamp, stamp])
                store.prune_audit(stamp + 91 * 86400 * 10**9)
            for _ in range(3):
                self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
                self.assertEqual(self.run_verify()['processed'], 0)
            self.assertEqual((paid.call_count, self._transitions(), self._suppressions('verify_recheck')),
                             (6, [], receipts))

    def test_final_settlement_claim_replays_saved_verdicts_without_reopening_paid_attempts(self):
        variants = (('first', 'commit'), ('second', 'commit'), ('first', 'dead'),
                    ('second', 'dead'), ('second', 'blocked'))
        for phase, outcome in variants:
            with self.subTest(phase=phase, outcome=outcome):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card()
                counts = []
                answers = (INCONCLUSIVE, PASS) if phase == 'first' else (INCONCLUSIVE, FAIL)
                provider = self._review_provider(iter(answers), counts)
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    if phase == 'second':
                        self.run_verify()
                        original = self._first_review_records()
                    with mock.patch.object(worker, '_stale_after_verdict', side_effect=SystemExit('saved raw verdict')):
                        with self.assertRaises(SystemExit):
                            self.run_verify()
                    jid = self.rows()[-1]['job_id']
                    dead_pid = 2**31 - 1
                    with pipeline.open_pipeline(self.root) as store:
                        for attempt in (2, 3, 4):
                            dead, = store.claim_verify_batch(dead_pid, f'fixture-dead-{attempt}', budget=1)['claimed']
                            self.assertEqual((dead['jobId'], dead['attempts']), (jid, attempt))
                            self.assertEqual(store.recover_dead_claims('verify', is_alive=lambda _: False)['requeued'], 1)
                        self.assertEqual(store.verify_job(jid)['reason'], 'settlement_only_final')
                        if outcome == 'dead':
                            last, = store.claim_verify_batch(dead_pid, 'fixture-final-dead', budget=1)['claimed']
                            self.assertEqual((last['jobId'], last['attempts']), (jid, 5))
                    if outcome == 'blocked':
                        with mock.patch.object(worker.wiki_freshness, 'unresolved_pending_refreshes_strict', return_value=None):
                            self.run_verify()
                    else:
                        self.run_verify()
                    self.run_verify()
                terminal = next(row for row in self.rows() if row['job_id'] == jid)
                self.assertEqual(terminal['state'], 'done')
                if outcome == 'commit':
                    self.assertEqual((counts, len(self._transitions())), (list(reply['verdict'] for reply in answers), 1))
                    self.assert_status('verified' if phase == 'first' else 'discarded')
                else:
                    self.assertEqual((len(counts), self._transitions()), (1 if phase == 'first' else 2, []))
                    self.assertEqual(terminal['reason'], 'auto_reverify_stopped')
                    self.assert_status('generated')
                    self.assertEqual(len(self.rows()), 1 if phase == 'first' else 2)
                    if phase == 'second':
                        self.assert_stopped_followup(jid, original, 'verify_settlement_exhausted')
                    else:
                        receipt = self._suppressions('verify_recheck')[CARD_REL]['payload']
                        self.assertEqual((receipt['state'], receipt['j1'], receipt.get('j2')), ('stopped', jid, None))
                    with pipeline.open_pipeline(self.root) as store:
                        self.assertEqual(store.claim_verify_batch(os.getpid(), 'no-sixth', budget=1)['claimed'], [])

    def test_automatic_second_review_transport_due_and_fourth_failure_are_bounded(self):
        for terminal in (False, True):
            with self.subTest(terminal=terminal):
                self.setUp()
                self._publish_real_card()
                counts = []
                remaining = 4 if terminal else 1
                reply = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)

                def provider(*args, **kwargs):
                    nonlocal remaining
                    if counts and remaining > 0:
                        remaining -= 1
                        counts.append('timeout')
                        raise subprocess.TimeoutExpired('fixture verifier', 1)
                    return reply(*args, **kwargs)

                base = time.time()
                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider), \
                        mock.patch.object(time, 'time', return_value=base) as wall:
                    self.run_verify()
                    jid = self.rows()[-1]['job_id']
                    initial = self._first_review_records()
                    self.run_verify()
                    for offset in ((30, 150, 750) if terminal else (30,)):
                        before = len(counts)
                        wall.return_value = base + offset - 1
                        self.run_verify()
                        self.assertEqual(len(counts), before)
                        wall.return_value = base + offset
                        self.run_verify()
                    self.run_verify()
                    if terminal:
                        self.assert_stopped_followup(jid, initial, 'requeue_exhausted')
                self.assertEqual((len(self.rows()), self.rows()[-1]['job_id']), (2, jid))
                self.assertEqual(counts, ['inconclusive'] + ['timeout'] * (4 if terminal else 1) + ([] if terminal else ['pass']))
                self.assert_status('generated' if terminal else 'verified')
                self.assertEqual(len(self._transitions()), int(not terminal))
                if terminal:
                    self.assert_closed_followup_after_retention_and_cli_recovery(initial, counts)

    def _first_review_records(self):
        latest = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]
        proofs = self._suppressions(VERIFY_PROOF_KIND)
        self.assertEqual(latest['payload']['result'], 'inconclusive')
        self.assertTrue(proofs)
        return latest, proofs

    def assert_stopped_followup(self, jid, initial, reason):
        first, second = self.rows()
        self.assertEqual((second['job_id'], second['state'], second['reason']),
                         (jid, 'done', 'auto_reverify_stopped'))
        saved = self._suppressions('verify_recheck')[CARD_REL]['payload']
        self.assertEqual((saved['state'], saved['j1'], saved['j2'], saved['reason']),
                         ('stopped', first['job_id'], jid, reason))
        self.assertEqual(self._first_review_records(), initial)
        self.assertEqual(self._transitions(), [])

    def assert_closed_followup_after_retention_and_cli_recovery(self, initial, counts):
        saved = self._suppressions('verify_recheck')
        expected_calls = list(counts)
        at = time.time() + 31 * 86400
        cli = self.home / 'recover-claude'
        with mock.patch.dict(os.environ, {'MEMVANE_EXTRACTOR_CLAUDE_BIN': str(cli)}), \
                mock.patch('memvane.runtime.api.provider_run') as paid:
            pipeline.maintain(self.root, wiki_root=self.card.parents[1], source_roots=[self.root], now=lambda: at)
            self.assertEqual((self.rows(), self._suppressions('paid_attempt')), ([], {}))
            config = self.config(verify={'builtins': ['claude']})
            observation = worker.verification_environment(self.root, config['compile'], 'claude')
            self.assertEqual(verify.reconcile_unreviewed(self.root, config)['queued'], 0)
            self.assertEqual(self.run_verify(config=config)['processed'], 0)
            cli.write_text('#!/bin/sh\nexit 1\n')
            cli.chmod(0o700)
            self.assertNotEqual(worker.verification_environment(self.root, config['compile'], 'claude'),
                                observation)
            self.assertEqual(verify.reconcile_unreviewed(self.root, config)['queued'], 0)
            self.assertEqual(self.run_verify(config=config)['processed'], 0)
            paid.assert_not_called()
        self.assertEqual((counts, self.rows(), self._suppressions('verify_recheck'), self._first_review_records()),
                         (expected_calls, [], saved, initial))
