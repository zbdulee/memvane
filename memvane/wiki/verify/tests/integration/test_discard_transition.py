"""Stage C state-table regression tests: 2 consecutive negative reviews -> status: discarded.

Covers cells C1, C2, C3, C4a-C4e, C5b-C5d, and R15-C2 of the state combination table
(``memvane/wiki/pipeline/discard_exchange.py``). Every card and ledger row is produced by
real writers (including released ``v1.1.12`` and ``v1.1.13`` bundles via ``git archive``).
Every assertion checks counts and state (no wall-clock assertions).
"""
from __future__ import annotations

import errno
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from memvane.route import api as route_api
from memvane.settings import types as settings_types
from memvane.wiki.card import api as wiki_card
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import (
    CARD_IMAGE_KIND,
    DISCARD_IMAGE_LINK_KIND,
    DISCARD_INTENT_KIND,
    FENCE_GLOBAL_PUBLISH,
    PRESERVED_DISCARD_TEMP_KIND,
    VERIFY_VERDICT_KIND,
)
from memvane.wiki.verify import api as verify
from memvane.wiki.verify import wiki_verify_worker as worker
from memvane.wiki.verify.tests.support import (
    CARD_REL,
    FAIL,
    HASH,
    INCONCLUSIVE,
    PASS,
    SOURCE,
    SOURCE_REL,
    VerifyCase,
    card_text,
)
from memvane.wiki.workspace import api as workspace
from tests.support.case import require_fixture_env, scaled

REPO_ROOT = Path(__file__).resolve().parents[5]


@lru_cache(maxsize=4)
def _tagged_bundle(tag: str) -> Path:
    dest = Path(tempfile.mkdtemp(prefix=f'mv-stagec-{tag}-', dir=require_fixture_env()))
    archive = subprocess.run(
        ['git', 'archive', tag, 'memvane', 'entry', 'package.json',
         'plugin.json', 'plugin.yaml', '.codex-plugin', '.claude-plugin'],
        cwd=REPO_ROOT, capture_output=True, timeout=scaled(30), check=True,
    )
    subprocess.run(['tar', '-x', '-C', str(dest)], input=archive.stdout, timeout=scaled(30), check=True)
    return dest


def _run_tagged_python(tag: str, code: str, env_extra: dict | None = None) -> dict:
    bundle = _tagged_bundle(tag)
    env = {**os.environ, 'PYTHONPATH': str(bundle), 'PYTHONDONTWRITEBYTECODE': '1', **(env_extra or {})}
    proc = subprocess.run(
        [sys.executable, '-B', '-c', code],
        cwd=bundle, env=env, capture_output=True, text=True, timeout=scaled(60), check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f'tagged {tag} failed ({proc.returncode}): {proc.stderr}\n{proc.stdout}')
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    if not Path(out['source']).is_relative_to(bundle):
        raise AssertionError(f'expected {tag} bundle source under {bundle}, got {out["source"]}')
    return out


class StageCDiscardTransitionTests(VerifyCase):
    def _transitions(self):
        return [row['transition'] for row in pipeline.log_rows(self.root, 'verify_log')
                if row.get('event') == 'wiki.verify.transition']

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
                    self.assertEqual(self.run_verify()['processed'], 0)
                self.assert_status(end)
                self.assertEqual((len(counts), len(self.rows())), (2, 2))
                self.assertEqual(self._transitions()[0]['to'], transition)
                if end == 'generated':
                    proof = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                    self.assertEqual((proof['negativeStreak']['count'], proof['negativeStreak']['jobId']),
                                     (1, self.rows()[-1]['job_id']))

    def test_verify_input_change_closes_the_same_automatic_review_before_charging(self):
        self._publish_real_card()
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE,)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            jid = self.rows()[-1]['job_id']
            changed = self.config(maxSourceChars=1000)
            self.run_verify(config=changed)
            self.run_verify()
        self.assert_status('generated')
        self.assertEqual((counts, len(self.rows())), (['inconclusive'], 2))
        self.assertEqual((self.rows()[-1]['job_id'], self.rows()[-1]['reason']), (jid, 'auto_reverify_stopped'))
        self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['reason'], 'verify_input_changed')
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
                self.assertEqual(store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)['verifyJobs'], 0)
                self.assertIsNotNone(store.verify_job(first['job_id']))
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
                    self.run_verify()
                self.assert_status('verified')
                self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 2))

    def test_first_review_zero_charge_receipt_outlives_the_terminal_job_and_resumes(self):
        missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                  stderr='')
        self._publish_real_card()
        old, = self.rows()
        with mock.patch('memvane.runtime.api.provider_run', return_value=missing) as adapter, \
                mock.patch.object(worker, 'verification_environment', return_value='absent') as environment:
            self.run_verify()
            self.run_verify()
            self.assertEqual((adapter.call_count, self.rows()[0]['state']), (2, 'dropped'))
            self.assertEqual(self._suppressions('verify_recheck')[CARD_REL]['payload']['state'], 'initial_unpaid')
            at = time.time() + 31 * 86400
            pipeline.maintain(self.root, wiki_root=self.card.parents[1], source_roots=[self.root], now=lambda: at)
            self.assertEqual(self.rows(), [])
            self.assertEqual(self._suppressions('paid_attempt'), {})
            self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
            environment.return_value = 'repaired'
            self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 1)
        rebound, = self.rows()
        self.assertNotEqual(rebound['job_id'], old['job_id'])
        counts = []
        provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            self.run_verify()
        self.assertEqual((counts, len(self.rows())), (['inconclusive', 'pass'], 2))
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

    def _review_provider(self, replies, counts):
        from memvane.wiki.engines import api as engines

        def provider(_argv, *, input, **_kwargs):
            reply = next(replies)
            if isinstance(reply, SimpleNamespace):
                return reply
            counts.append(reply['verdict'])
            payload = json.loads(input)
            invocation = engines.planned_verify_invocation(payload['engine'], payload)
            answer = {**reply, '_qmd': {'verifyInvocation': invocation}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(answer), stderr='')

        return provider

    def test_automatic_review_waits_for_a_new_environment_after_proven_cli_absence(self):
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
            for _ in range(3):
                self.run_verify()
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

    def test_general_environment_resume_does_not_take_an_automatic_job(self):
        image, origin, _ = self._first_card_payload()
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
                store.resume_environment_reviews(lambda _job: 'new')
                self.assertEqual(store.verify_job(pending[other_target])['state'], 'queued')
                self.assertEqual(store.verify_job(pending[CARD_REL])['state'], 'deferred')
            self.assertEqual(verify.enqueue_manual_review(self.root, self.config(), CARD_REL)['reason'], 'already_queued')
            phase.update({CARD_REL: 'repaired', other_target: 'repaired'})
            environment.return_value = 'new'
            self.run_verify()
        self.assertEqual(counts, ['inconclusive', 'pass', 'pass'])
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self._transitions()[0]['secondJobId'], pending[CARD_REL])
        self.assert_status('verified')
        self.assertIn('status: verified', other.read_text(encoding='utf-8'))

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
        provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider), \
                mock.patch('memvane.wiki.pipeline.discard_exchange.reserve_followup',
                           side_effect=OSError('reservation transaction interrupted')):
            self.run_verify()
        self.assertEqual(counts, ['inconclusive'])
        only, = self.rows()
        self.assertEqual((only['state'], only['payload']['_verdict']['verdict']), ('queued', 'inconclusive'))
        self.assertEqual(self._suppressions('verify_recheck'), {})
        with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
            self.run_verify()
            self.assertEqual(counts, ['inconclusive'])
            self.assertEqual(len(self.rows()), 2)
            self.run_verify()
        self.assertEqual(len(self._transitions()), 1)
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
                    self.assertEqual(self._transitions(), [])
                else:
                    self.assertEqual(len(counts), 2 + paid_second)
                    self.assertEqual(len(self._transitions()), 1)

    def test_second_pass_recovery_uses_the_original_render_and_audits_once(self):
        publish_card = pipeline.publish_card
        for after_publish in (False, True):
            with self.subTest(after_publish=after_publish):
                self.setUp()
                self._publish_real_card()
                counts = []
                provider = self._review_provider(iter((INCONCLUSIVE, PASS)), counts)

                def interrupted(*args, **kwargs):
                    if after_publish:
                        published = publish_card(*args, **kwargs)
                        self.assertEqual(published.state, 'published')
                    raise SystemExit('verify writer interrupted')

                with mock.patch('memvane.runtime.api.provider_run', side_effect=provider):
                    self.run_verify()
                    with mock.patch.object(pipeline, 'publish_card', side_effect=interrupted):
                        with self.assertRaises(SystemExit):
                            self.run_verify()
                    self.assertEqual(self._transitions(), [])
                    self.assertEqual(counts, ['inconclusive', 'pass'])
                    rendered = self.rows()[-1]['payload']['_verdict']['rendered']
                    self.run_verify()
                    self.run_verify()
                self.assertEqual(self.card.read_text(encoding='utf-8'), rendered)
                self.assertEqual((len(self._transitions()), len(counts), len(self.rows())), (1, 2, 2))

    def _publish_released_inconclusive(self, claims):
        image, job, manifest = self._first_card_payload()
        args = {'root': str(self.root), 'job': job, 'manifest': manifest, 'image': image.decode(),
                'config': self.config(), 'verdict': {**INCONCLUSIVE, 'claims': claims}}
        result = _run_tagged_python('v1.1.16', f"""
import json
from pathlib import Path
from unittest.mock import patch
from memvane.wiki.verify import api as verify, wiki_verify_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.workspace import api as workspace
values = json.loads({json.dumps(args)!r})
root, config = Path(values['root']), values['config']
with workspace.card_write_lock(root), workspace.mutation_lock(root):
    assert verify.publish_first_card(root, root / '.memvane/wiki', values['job'], values['image'].encode(),
                                     review=True, manifest=values['manifest'])
with patch.object(engines, 'run_extractor', return_value=(values['verdict'], None, 0)) as fake:
    assert worker.run(root, config, config['compile'])['processed'] == 1
    print(json.dumps({{'source': worker.__file__, 'calls': fake.call_count}}))
""")
        self.assertEqual(result['calls'], 1)
        self.assert_status('generated')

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
            self.run_verify()
            self.run_verify()
        self.assert_status('verified')
        self.assertEqual(counts, ['fail', 'pass'])
        transition, = self._transitions()
        self.assertEqual((transition['from'], transition['to']), ('fail', 'verified'))
        self.assertNotEqual(transition['firstJobId'], old_id)
        self.assertEqual(pipeline.verify_transition_counts(self.root)['retroactive'], {'fail→verified': 1})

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

    def _run_retroactive_segments(self, counts, wait):
        script = []
        for final in (INCONCLUSIVE, PASS):
            for complete in ('timeout', 'timeout', 'timeout', final):
                script.append(('interrupted', final))
                if wait is not None:
                    script.append(('unpaid', wait))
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
            for _ in range(2):
                for elapsed in (0, 30, 150, 750):
                    wall.return_value = observed + elapsed
                    with self.assertRaises(OSError):
                        self.run_verify()
                    if wait is not None:
                        self.run_verify()
                    self.run_verify()
                observed += 900
            self.run_verify()
        self.assert_status('verified')
        self.assertEqual((len(self.rows()), len(counts), counts.count('timeout')), (3, 16, 6))
        self.assertEqual(len(self._transitions()), 1)

    def _first_card_payload(self):
        self.project.write_note(SOURCE_REL, SOURCE)
        rev = self.project.revision(self.source)
        rev_lines = 'sourceRevisions:\n' + '\n'.join('  - ' + item for item in wiki_card.dump_source_revisions([rev]))
        text = card_text('generated', source_hash=HASH, extra_fm=rev_lines)
        image = text.encode('utf-8')
        sources = [{'kind': 'file', 'path': SOURCE_REL, 'collection': self.project.raw_name}]
        job = {
            'ts': '2026-07-04T00:00:00Z',
            'kind': 'review',
            'targetPath': CARD_REL,
            'expectedTargetHash': hashlib.sha256(image).hexdigest(),
            'sources': sources,
            'sourceRevisions': [rev],
            'authoritativeSources': sources,
            'sourceHash': HASH,
            'engine': 'claude',
            'trigger': 'post_tool_source',
        }
        manifest = {
            'action': 'created', 'targetPath': CARD_REL, 'sourceHash': HASH,
            'status': 'generated', 'engine': 'claude',
        }
        return image, job, manifest

    def _publish_real_card(self, *, review: bool = True) -> tuple[bytes, dict]:
        """Publish a generated card through the real ``publish_first_card`` writer."""
        image, job, manifest = self._first_card_payload()
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            ok = verify.publish_first_card(
                self.root, self.root / '.memvane/wiki', job, image, review=review, manifest=manifest,
            )
        self.assertTrue(ok)
        return image, job

    def _enqueue_manual_review_row(self) -> dict:
        cfg = self.config()
        res = verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        self.assertEqual(res['status'], 'queued', res)
        return res

    def _install_hermes_bundle(self, types_bytes: bytes) -> Path:
        plugin = self.home / '.hermes/plugins/memvane'
        target = plugin / 'memvane/settings/types.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(types_bytes)
        return plugin

    def _suppressions(self, kind: str) -> dict:
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.suppression_rows(kind)

    def _discard_temps(self) -> list[Path]:
        if not self.card.parent.is_dir():
            return []
        return sorted(p for p in self.card.parent.iterdir() if p.name.startswith('.discard-'))

    # -- C1: Normal 2 consecutive negative reviews (current & tagged v1.1.12/v1.1.13 cards) ----

    def test_c1_two_consecutive_negatives_discard_and_settle_ownership(self):
        for second_verdict in (FAIL, INCONCLUSIVE):
            with self.subTest(second=second_verdict['verdict']):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                orig_bytes, _ = self._publish_real_card(review=True)
                fake1 = self.fake(FAIL)
                with mock.patch.object(worker, 'reindex_wiki') as reindex:
                    r1 = self.run_verify()
                self.assertEqual((r1['processed'], len(fake1.calls)), (1, 1))
                self.assert_status('generated')
                self.assertEqual(self.card.read_bytes(), orig_bytes)
                self.assertEqual(reindex.call_count, 0)
                v1 = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                self.assertEqual(v1['negativeStreak']['count'], 1)
                self.assertEqual(self.rows()[-1]['reason'], 'kept')

                self._enqueue_manual_review_row()
                fake2 = self.fake(second_verdict)
                with mock.patch.object(worker, 'reindex_wiki') as reindex:
                    r2 = self.run_verify()
                self.assertEqual((r2['processed'], len(fake2.calls)), (1, 1))
                self.assert_status('discarded')
                self.assertEqual(reindex.call_count, 1)
                self.assertEqual(self.rows()[-1]['reason'], 'discarded')
                self.assertEqual(self._discard_temps(), [])
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                v2 = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                self.assertEqual(v2['result'], 'discarded')
                self.assertNotIn('negativeStreak', v2)
                d_bytes = self.card.read_bytes()
                self.assertEqual(
                    self._suppressions(CARD_IMAGE_KIND)[CARD_REL]['bodyHash'],
                    hashlib.sha256(d_bytes).hexdigest(),
                )
                self.assertEqual(
                    self._suppressions(CARD_IMAGE_KIND)[CARD_REL]['payload'],
                    {'inode': self.card.lstat().st_ino},
                )

    def test_c1_card_written_by_released_v1112_and_v1113_transitions_cleanly(self):
        for tag in ('v1.1.12', 'v1.1.13'):
            with self.subTest(tag=tag):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self.project.write_note(SOURCE_REL, SOURCE)
                rev = self.project.revision(self.source)
                rev_lines = 'sourceRevisions:\n' + '\n'.join(
                    '  - ' + item for item in wiki_card.dump_source_revisions([rev])
                )
                text = card_text('generated', source_hash=HASH, extra_fm=rev_lines)
                script = '\n'.join([
                    'import hashlib, json',
                    'from pathlib import Path',
                    'from memvane.wiki.verify import api as verify',
                    'from memvane.wiki.workspace import api as ws',
                    f'root = Path({str(self.root)!r})',
                    f'img = {text!r}.encode("utf-8")',
                    f'rev = {rev!r}',
                    f'sources = [{{"kind":"file","path":{SOURCE_REL!r},"collection":{self.project.raw_name!r}}}]',
                    f'job = {{"ts":"2026-07-04T00:00:00Z","kind":"review","targetPath":{CARD_REL!r},'
                    '"expectedTargetHash":hashlib.sha256(img).hexdigest(),"sources":sources,'
                    '"sourceRevisions":[rev],"authoritativeSources":sources,'
                    f'"sourceHash":{HASH!r},"engine":"claude","trigger":"post_tool_source"}}',
                    f'manifest = {{"action":"created","targetPath":{CARD_REL!r},"sourceHash":{HASH!r},'
                    '"status":"generated","engine":"claude"}',
                    'with ws.card_write_lock(root), ws.mutation_lock(root):',
                    '    ok = verify.publish_first_card(root, root/".memvane/wiki", job, img, review=True, manifest=manifest)',
                    'assert ok',
                    'print(json.dumps({"source": verify.__file__}))',
                ])
                _run_tagged_python(tag, script)
                self.fake(FAIL)
                self.assertEqual(self.run_verify()['processed'], 1)
                self.assert_status('generated')
                self._enqueue_manual_review_row()
                self.fake(FAIL)
                with mock.patch.object(worker, 'reindex_wiki') as reindex:
                    self.assertEqual(self.run_verify()['processed'], 1)
                self.assert_status('discarded')
                self.assertEqual(reindex.call_count, 1)

    # -- C2: pass, mixed older bundles, redirect, official downgrade + re-upgrade ---------------

    def test_c2_older_host_bundle_and_redirect_block_streak_and_keep_generated(self):
        for tag in ('v1.1.12', 'v1.1.13'):
            with self.subTest(tag=tag):
                self.setUp()
                old_types = (_tagged_bundle(tag) / 'memvane/settings/types.py').read_bytes()
                self._install_hermes_bundle(old_types)
                self._publish_real_card(review=True)
                self.fake(FAIL)
                self.assertEqual(self.run_verify()['processed'], 1)
                self.assert_status('generated')
                v1 = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                self.assertNotIn('negativeStreak', v1)
                self._enqueue_manual_review_row()
                self.fake(FAIL)
                self.assertEqual(self.run_verify()['processed'], 1)
                self.assert_status('generated')

        # Mixed two-host case: Hermes is current, while Claude official listing reports a v1.1.13 bundle.
        self.setUp()
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        old_claude_root = self.home / '.claude/plugins/cache/memvane/1.1.13'
        old_claude_types = old_claude_root / 'memvane/settings/types.py'
        old_claude_types.parent.mkdir(parents=True, exist_ok=True)
        old_claude_types.write_bytes((_tagged_bundle('v1.1.13') / 'memvane/settings/types.py').read_bytes())
        installed_json = self.home / '.claude/plugins/installed_plugins.json'
        installed_json.parent.mkdir(parents=True, exist_ok=True)
        installed_json.write_text(json.dumps({
            'version': 2,
            'plugins': {'memvane@memvane': [{
                'scope': 'user', 'installPath': str(old_claude_root), 'version': '1.1.13',
            }]},
        }), encoding='utf-8')
        fake_bin = self.tmp / 'fake-bin'
        fake_bin.mkdir(parents=True, exist_ok=True)
        claude_cli = fake_bin / 'claude'
        claude_cli.write_text(
            '#!/bin/sh\n'
            f'printf \'%s\\n\' \'{json.dumps([{"id": "memvane@memvane", "scope": "user", "enabled": True, "installPath": str(old_claude_root)}])}\'\n',
            encoding='utf-8',
        )
        claude_cli.chmod(0o755)
        self._publish_real_card(review=True)
        self.fake(FAIL)
        with mock.patch.dict(os.environ, {'PATH': f'{fake_bin}:{os.environ.get("PATH", "")}'}):
            self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

        self.setUp()
        self._publish_real_card(review=True)
        self.fake(FAIL)
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.tmp / 'redirected-claude')}):
            self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

    def test_c2_pass_clears_streak_and_downgrade_reupgrade_resets_to_count_1(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']['count'], 1)

        # Official downgrade to v1.1.13 verifier followed by re-upgrade: intervening v1.1.13
        # verify_jobs row & verdict overwrite forces count=1 restart on the next new negative.
        self._enqueue_manual_review_row()
        cfg = self.config()
        v13_out = _run_tagged_python(
            'v1.1.13',
            f'import json; from pathlib import Path; '
            f'from memvane.wiki.engines import api as eng; '
            f'from memvane.wiki.verify import api as verify; '
            f'eng.run_extractor = lambda *a, **kw: ({FAIL!r}, None, 0); '
            f'cfg = {cfg!r}; '
            f'res = verify.run(Path({str(self.root)!r}), cfg, cfg["compile"]); '
            f'print(json.dumps({{"source": verify.__file__, "res": res}}))',
        )
        self.assertEqual(v13_out['res']['processed'], 1)
        self.assert_status('generated')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

        # Re-upgraded bundle with changed hostFingerprint resets to count=1 (never immediate discard).
        plugin_types = self.home / '.hermes/plugins/memvane/memvane/settings/types.py'
        plugin_types.write_bytes(plugin_types.read_bytes() + b'\n# official reinstall marker\n')
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        streak = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']
        self.assertEqual(streak['count'], 1)

        # pass clears streak immediately and promotes to verified.
        self._enqueue_manual_review_row()
        self.fake(PASS)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('verified')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

    # -- C3: replace, stale_revision, source_unknown, requeue_exhausted, DB error --------------

    def test_c3_stale_revision_preserves_streak_and_exhausted_clears_it(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.assertEqual(self.run_verify()['processed'], 1)
        j1_streak = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']
        self.assertEqual(j1_streak['count'], 1)

        # stale_revision during 2nd verify keeps negativeStreak + records publishHeld.
        self._enqueue_manual_review_row()
        orig_source = self.source.read_bytes()

        def mutate_source_during_verify(payload, argv):
            self.source.write_text('# Source edited mid-verify\n', encoding='utf-8')
            return FAIL

        self.fake(mutate_source_during_verify)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        v_stale = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
        self.assertEqual(v_stale['publishHeld'], 'source_changed_during_verify')
        self.assertEqual(v_stale['negativeStreak'], j1_streak)

        # Restore source and test DB error on streak commit -> queued/streak_write_failed, 0 repay.
        self.source.write_bytes(orig_source)
        self._enqueue_manual_review_row()
        fake_db = self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        with mock.patch.object(
            store_cls,
            'commit_negative_kept_and_finish',
            side_effect=sqlite3.OperationalError('db busy'),
        ):
            r_err = self.run_verify()
        self.assertEqual((r_err['processed'], len(fake_db.calls)), (0, 1))
        self.assertEqual(self.rows()[-1]['state'], 'queued')
        self.assertEqual(self.rows()[-1]['reason'], 'streak_write_failed')

        # Retry succeeds with 0 additional paid calls (uses saved _verdict) and resets count=1
        # because stale_revision inserted an intervening verify_jobs row after J1.
        r_retry = self.run_verify()
        self.assertEqual((r_retry['processed'], len(fake_db.calls)), (1, 1))
        self.assert_status('generated')
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']['count'], 1)

        # requeue_exhausted via real repeated dead claims (no direct SQL mutation) clears negativeStreak.
        self._enqueue_manual_review_row()
        dead_pid = 999999
        with mock.patch.dict(os.environ, {'QMD_FORCE_DEAD_PIDS': str(dead_pid)}):
            for idx in range(4):
                with pipeline.open_pipeline(self.root) as store:
                    batch = store.claim_verify_batch(dead_pid, f'dead-tok-{idx}', budget=1)
                    self.assertEqual(len(batch['claimed']), 1)
                    if idx < 3:
                        rec = store.recover_dead_claims('verify')
                        self.assertEqual(rec['exhausted'], [])
            self.run_verify()
        self.assertEqual(self.rows()[-1]['state'], 'dropped')
        self.assertEqual(self.rows()[-1]['reason'], 'requeue_exhausted')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

    # -- C4a-C4e: Crash recovery, tagged verifier preemption, committed cleanup, exchange unsupported --

    def test_c4a_orphan_sweep_removes_only_aged_discarded_temp(self):
        self._publish_real_card(review=False)
        d_text = self.card.read_text(encoding='utf-8').replace('status: generated', 'status: discarded', 1)
        s_text = self.card.read_text(encoding='utf-8')
        orphan_d = self.card.with_name('.discard-orphan1.tmp')
        orphan_s = self.card.with_name('.discard-orphan2.tmp')
        orphan_d.write_text(d_text, encoding='utf-8')
        orphan_s.write_text(s_text, encoding='utf-8')
        old_ts = os.stat(orphan_d).st_mtime - 120.0
        os.utime(orphan_d, (old_ts, old_ts))
        os.utime(orphan_s, (old_ts, old_ts))
        self.run_verify()
        self.assertFalse(orphan_d.exists(), 'aged discarded orphan temp must be swept')
        self.assertTrue(orphan_s.exists(), 'non-discarded generated temp must be preserved')

    def test_c4b_prepared_crash_before_exchange_rolls_back_and_next_verify_pass_reuses_verdict(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        orig_bytes, _ = self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        fake2 = self.fake(FAIL)
        # Crash right after prepared intent commit, before rename_exchange.
        with mock.patch('memvane.kernel.atomic_rename.rename_exchange', side_effect=OSError(errno.EIO, 'crash')):
            r = self.run_verify()
        self.assertEqual((r['processed'], len(fake2.calls)), (0, 1))
        self.assert_status('generated')
        self.assertEqual(self.card.read_bytes(), orig_bytes)
        self.assertEqual(len(self._suppressions(DISCARD_INTENT_KIND)), 1)
        self.assertEqual(len(self._discard_temps()), 1)

        # Next full verify.run() recovers the unexchanged prepared intent (rollback) and settles
        # open J2 by reusing its saved raw _verdict with 0 additional paid calls!
        with mock.patch.object(worker, 'reindex_wiki') as reindex:
            r2 = self.run_verify()
        self.assertEqual((r2['processed'], len(fake2.calls)), (1, 1))
        self.assertEqual(reindex.call_count, 1)
        self.assert_status('discarded')
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

    def test_review_p1_2_io_unknown_fences_only_its_target(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        image, job = self._publish_real_card()
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
        with mock.patch.object(store_cls, '_commit_discard_stage3',
                               side_effect=sqlite3.OperationalError('crash after exchange')):
            self.run_verify()
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND)[CARD_REL]['payload']['state'], 'prepared')
        other = '.memvane/wiki/concepts/other.md'
        other_image = image.replace(b'Concept', b'Other concept')
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            self.assertTrue(verify.publish_first_card(
                self.root, self.root / '.memvane/wiki', {**job, 'targetPath': other}, other_image,
                review=False, manifest={'targetPath': other, 'action': 'created', 'engine': 'claude'}))
        path = self.card
        lstat = os.lstat

        def io_unknown(entry, *args, **kwargs):
            if entry in (path, str(path)):
                raise PermissionError(errno.EACCES, 'fixture cannot see prepared card')
            return lstat(entry, *args, **kwargs)

        config = self.config()
        with mock.patch.object(os, 'lstat', io_unknown):
            reload = verify.reconcile_unreviewed(self.root, config)
            self.assertEqual(reload['queued'], 1, reload)
            kept = pipeline.maintain(self.root, wiki_root=self.root / '.memvane/wiki', source_roots=[self.root],
                                     now=lambda: time.time() + 35 * 86400)
            self.assertIn('audit', kept)
            fake = self.fake(PASS)
            self.run_verify()
            self.assertEqual(len(fake.calls), 1)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(store.pending_discard_intent_count(schedulable=True), 0)
                self.assertTrue(store.discard_blocks_source(job['sourceRevisions'][0]))
        self.assertIn('status: verified', (self.root / other).read_text())
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertFalse(self._suppressions(DISCARD_INTENT_KIND))
        self.assert_status('discarded')

    def test_c4c_crash_after_exchange_preempted_by_released_v1112_and_v1113_verifiers_rolls_forward(self):
        for tag in ('v1.1.12', 'v1.1.13'):
            with self.subTest(tag=tag):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card(review=True)
                self.fake(FAIL)
                self.run_verify()
                self._enqueue_manual_review_row()
                fake2 = self.fake(FAIL)
                with pipeline.open_pipeline(self.root, readonly=True) as s:
                    store_cls = type(s)
                # Crash right after rename_exchange(S->D), before Stage 3 commit.
                with mock.patch.object(
                    store_cls,
                    '_commit_discard_stage3',
                    side_effect=sqlite3.OperationalError('crash before stage3 commit'),
                ):
                    r = self.run_verify()
                self.assertEqual((r['processed'], len(fake2.calls)), (0, 1))
                self.assert_status('discarded')
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND)[CARD_REL]['payload']['state'], 'prepared')
                d_bytes = self.card.read_bytes()
                d_sha = hashlib.sha256(d_bytes).hexdigest()

                # Released tagged verifier runs first and closes J2 as changed_before_verify.
                cfg = self.config()
                script = (
                    'import json; from pathlib import Path; '
                    'from memvane.wiki.verify import api as verify; '
                    f'root = Path({str(self.root)!r}); cfg = {cfg!r}; '
                    'res = verify.run(root, cfg, cfg["compile"]); '
                    'print(json.dumps({"source": verify.__file__, "res": res}))'
                )
                _run_tagged_python(tag, script)
                self.assertEqual((self.rows()[-1]['state'], self.rows()[-1]['reason']), ('done', 'changed_before_verify'))
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND)[CARD_REL]['payload']['state'], 'prepared')

                # New worker recovers prepared intent independently of J2 state -> rolls forward + reindex!
                with mock.patch.object(worker, 'reindex_wiki') as reindex:
                    self.run_verify()
                self.assertEqual(reindex.call_count, 1)
                self.assert_status('discarded')
                self.assertEqual(self._discard_temps(), [])
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                self.assertEqual(self._suppressions(CARD_IMAGE_KIND)[CARD_REL]['bodyHash'], d_sha)
                self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['result'], 'discarded')

    def test_c4d_committed_cleanup_retries_unlink_and_post_unlink_fsync_dir(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)

        # Fail Stage 4 unlink transiently -> Stage 3 committed, cleanup intent stays at target\njobId.
        real_unlink = os.unlink

        def fail_discard_unlink(path, *a, **kw):
            if '.discard-' in str(path):
                raise OSError(errno.EIO, 'transient unlink error')
            return real_unlink(path, *a, **kw)

        with mock.patch('os.unlink', side_effect=fail_discard_unlink):
            r = self.run_verify()
        self.assertEqual(r['processed'], 1)
        self.assert_status('discarded')
        intents = self._suppressions(DISCARD_INTENT_KIND)
        self.assertEqual(len(intents), 1)
        cleanup_key = next(iter(intents))
        self.assertIn('\n', cleanup_key)
        self.assertEqual(intents[cleanup_key]['payload']['state'], 'committed')
        self.assertEqual(len(self._discard_temps()), 1)

        # Next recovery: unlink succeeds, then fsync_dir fails -> committed intent STILL stays!
        with mock.patch('memvane.kernel.atomic_rename.fsync_dir',
                        side_effect=OSError(errno.EIO, 'fsync failed')):
            with pipeline.open_pipeline(self.root) as store:
                rec1 = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec1['cleaned'], rec1['deferred']), (0, 1))
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(len(self._suppressions(DISCARD_INTENT_KIND)), 1)

        # Next recovery: temp is already absent, fsync_dir runs and succeeds -> intent removed!
        with mock.patch('memvane.kernel.atomic_rename.fsync_dir') as fsync_spy:
            with pipeline.open_pipeline(self.root) as store:
                rec2 = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec2['cleaned'], rec2['deferred']), (1, 0))
        self.assertEqual(fsync_spy.call_count, 1)
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

    def test_c4e_exchange_unsupported_and_hosts_changed_close_kept_without_streak(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with mock.patch('memvane.kernel.atomic_rename.rename_exchange',
                        side_effect=OSError(errno.ENOSYS, 'no exchange')):
            r = self.run_verify()
        self.assertEqual(r['processed'], 1)
        self.assert_status('generated')
        self.assertEqual(self.rows()[-1]['reason'], 'kept')
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

        # hosts_changed under lock -> done/kept without streak.
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with mock.patch.object(route_api, 'bundle_fingerprint', return_value='changed-under-lock'):
            r2 = self.run_verify()
        self.assertEqual(r2['processed'], 1)
        self.assert_status('generated')
        self.assertEqual(self.rows()[-1]['reason'], 'kept')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

    def test_p1_1_post_exchange_fsync_einval_or_enotsup_preserves_intent_and_rolls_forward(self):
        for err in (errno.EINVAL, errno.ENOTSUP):
            with self.subTest(errno=err):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                orig_bytes, _ = self._publish_real_card(review=True)
                self.fake(FAIL)
                self.run_verify()
                self._enqueue_manual_review_row()
                fake2 = self.fake(FAIL)

                real_exchange = __import__('memvane.kernel.atomic_rename', fromlist=['rename_exchange']).rename_exchange
                real_fsync = os.fsync
                exchanged = {'done': False}

                def track_exchange(*a, **kw):
                    res = real_exchange(*a, **kw)
                    exchanged['done'] = True
                    return res

                def fail_fsync_after_exchange(fd):
                    if exchanged['done']:
                        exchanged['done'] = False
                        raise OSError(err, 'post-exchange dir fsync error')
                    return real_fsync(fd)

                with mock.patch('memvane.kernel.atomic_rename.rename_exchange', side_effect=track_exchange), \
                        mock.patch('os.fsync', side_effect=fail_fsync_after_exchange):
                    r = self.run_verify()
                # Must NOT misclassify as exchange_unsupported: live=D, S temp and prepared intent stay!
                self.assertEqual((r['processed'], len(fake2.calls)), (0, 1))
                self.assert_status('discarded')
                d_sha = hashlib.sha256(self.card.read_bytes()).hexdigest()
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND)[CARD_REL]['payload']['state'], 'prepared')
                temps = self._discard_temps()
                self.assertEqual(len(temps), 1)
                self.assertEqual(temps[0].read_bytes(), orig_bytes)

                # Recovery rolls forward cleanly, settling card_image=D, verdict=discarded, temp=gone.
                with mock.patch.object(worker, 'reindex_wiki') as reindex:
                    self.run_verify()
                self.assertEqual((len(fake2.calls), reindex.call_count), (1, 1))
                self.assert_status('discarded')
                self.assertEqual(self._discard_temps(), [])
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                self.assertEqual(self._suppressions(CARD_IMAGE_KIND)[CARD_REL]['bodyHash'], d_sha)
                self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['result'], 'discarded')

    # -- C5b-C5d: Ambiguous rollback, user edit fail-closed, real retention J1 reset ----------

    def test_c5b_ambiguous_prepared_rolls_back_to_generated(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        orig_bytes, _ = self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            self.run_verify()
        self.assert_status('discarded')
        # Preserve exact D inode while driving the real publish_card ownership writer to record a
        # different card_image (no direct set_suppression): live==D, temp==S, card_image!=S -> rollback.
        saved_d = self.card.with_name('saved-d-inode.bak')
        os.link(self.card, saved_d)
        self.card.unlink()
        alt_text = card_text('generated', source_hash='alt999')
        out = pipeline.publish_card(
            self.root, self.root / '.memvane/wiki',
            self.card.relative_to(self.root / '.memvane/wiki').as_posix(),
            alt_text.encode('utf-8'),
            expected_target_sha=None,
        )
        self.assertEqual(out.state, 'published')
        self.card.unlink()
        os.link(saved_d, self.card)
        saved_d.unlink()

        with pipeline.open_pipeline(self.root) as store:
            rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec['rolledBack'], rec['rolledForward']), (1, 0))
        self.assert_status('generated')
        self.assertEqual(self.card.read_bytes(), orig_bytes)
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

    def test_c5b_c5c_c5d_ambiguous_user_edit_real_retention_and_live_sha_mismatch(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        orig_bytes, orig_sha = self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()

        # C5d-1: Real 30-day retention writer (`pipeline.maintain`) prunes J1 -> next negative resets to count=1.
        future_ts = time.time() + 31 * 86400
        ret = pipeline.maintain(
            self.root, wiki_root=self.root / '.memvane/wiki', source_roots=[self.root],
            now=lambda: future_ts,
        )
        self.assertGreaterEqual(ret['terminal'].get('verifyJobs', 0), 1)
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']['count'], 1)

        # C5d-2: Live card SHA changes mid-verify before exchange -> conflict_user_edited (0 discard writes).
        self._enqueue_manual_review_row()

        def edit_live_mid_verify(payload, argv):
            self.card.write_bytes(orig_bytes + b'\n<!-- user note -->\n')
            return FAIL

        self.fake(edit_live_mid_verify)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        self.assertIn(b'user note', self.card.read_bytes())
        self.assertEqual(self.rows()[-1]['reason'], 'changed_during_verify')

        # Restore original card via fresh publish for C5c + C5b + fence tests.
        self.setUp()
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        orig_bytes, _ = self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            self.run_verify()
        # C5c: User edits live card after crash -> live matches neither S nor D -> fail-closed.
        user_edit = self.card.read_text(encoding='utf-8') + '\n## Human Note\nKeep me.\n'
        self.card.write_text(user_edit, encoding='utf-8')
        img_before = self._suppressions(CARD_IMAGE_KIND)[CARD_REL]
        with pipeline.open_pipeline(self.root) as store:
            rec_c5c = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec_c5c['rolledBack'], rec_c5c['rolledForward']), (1, 0))
        self.assertEqual(self.card.read_text(encoding='utf-8'), user_edit)
        self.assertEqual(self._suppressions(CARD_IMAGE_KIND)[CARD_REL], img_before)
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

        # Fenced publish keeps card generated and requeues without extra paid call.
        self.setUp()
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        fake_fence = self.fake(FAIL)
        with pipeline.open_pipeline(self.root) as store:
            store.set_fence(FENCE_GLOBAL_PUBLISH, 'test-fence')
        r_fence = self.run_verify()
        self.assertEqual((r_fence['processed'], len(fake_fence.calls)), (0, 1))
        self.assertEqual(self.rows()[-1]['reason'], 'publish_fenced')
        self.assert_status('generated')
        with pipeline.open_pipeline(self.root) as store:
            store.clear_fence(FENCE_GLOBAL_PUBLISH)

    def test_p2_1_source_edit_during_host_check_and_retention_before_prepared_tx(self):
        # (a) Source edited while host bundle lookup runs -> stale_revision, generated kept, 0 extra verify.
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        j1_streak = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']
        self._enqueue_manual_review_row()
        fake2 = self.fake(FAIL)
        real_check = route_api.check_host_bundles

        def edit_source_during_host_check(*a, **kw):
            res = real_check(*a, **kw)
            self.source.write_text('# Alpha\n\nEdited during 120s host check.\n', encoding='utf-8')
            return res

        with mock.patch.object(route_api, 'check_host_bundles', side_effect=edit_source_during_host_check):
            r = self.run_verify()
        self.assertEqual((r['processed'], len(fake2.calls)), (1, 1))
        self.assert_status('generated')
        self.assertEqual(self.rows()[-1]['reason'], 'stale_revision')
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak'], j1_streak)

        # (b) Real retention prunes J1 AFTER inspect_negative_streak and BEFORE prepared tx -> count=1 restart!
        self.setUp()
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        fake_r = self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        real_inspect = store_cls.inspect_negative_streak
        pruned = {'done': False}

        def inspect_then_run_real_retention(store_self, *a, **kw):
            decision = real_inspect(store_self, *a, **kw)
            if decision['action'] == 'discard' and not pruned['done']:
                pruned['done'] = True
                future_ts = time.time() + 31 * 86400
                pipeline.maintain(
                    self.root, wiki_root=self.root / '.memvane/wiki', source_roots=[self.root],
                    now=lambda: future_ts,
                )
            return decision

        with mock.patch.object(store_cls, 'inspect_negative_streak', inspect_then_run_real_retention):
            r2 = self.run_verify()
        self.assertTrue(pruned['done'])
        self.assertEqual((r2['processed'], len(fake_r.calls)), (1, 1))
        self.assert_status('generated')
        self.assertEqual(self.rows()[-1]['reason'], 'kept')
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
        streak2 = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']
        self.assertEqual((streak2['count'], streak2['jobId']), (1, self.rows()[-1]['job_id']))

    def test_p2_2_non_regular_temp_and_live_settle_with_audit_while_io_error_defers(self):
        # (a) committed cleanup temp replaced by a directory and a symlink -> preserved, settled, 0 deferred.
        for kind in ('dir', 'symlink'):
            with self.subTest(committed_kind=kind):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card(review=True)
                self.fake(FAIL)
                self.run_verify()
                self._enqueue_manual_review_row()
                self.fake(FAIL)
                real_unlink = os.unlink

                def fail_once(path, *a, **kw):
                    if '.discard-' in str(path):
                        raise OSError(errno.EIO, 'transient')
                    return real_unlink(path, *a, **kw)

                with mock.patch('os.unlink', side_effect=fail_once):
                    self.run_verify()
                intents = self._suppressions(DISCARD_INTENT_KIND)
                cleanup_key = next(iter(intents))
                temp_path = self.card.with_name(intents[cleanup_key]['payload']['tempName'])
                real_unlink(temp_path)
                if kind == 'dir':
                    temp_path.mkdir()
                else:
                    target_outside = self.tmp / 'keep-me.txt'
                    target_outside.write_text('do not delete', encoding='utf-8')
                    os.symlink(target_outside, temp_path)

                with pipeline.open_pipeline(self.root) as store:
                    rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
                    audits = store.query_audit('verify_log', target_path=CARD_REL)
                self.assertEqual((rec['cleaned'], rec['deferred']), (1, 0))
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                self.assertTrue(os.path.lexists(temp_path), f'{kind} at temp path must be preserved')
                self.assertTrue(any(
                    a['payload'].get('reason') == 'non_regular_temp_node' for a in audits
                ))

        # (b) prepared intent with symlink at live -> preserved, settled with audit, 0 deferred.
        self.setUp()
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with mock.patch('memvane.kernel.atomic_rename.rename_exchange', side_effect=OSError(errno.EIO, 'crash')):
            self.run_verify()
        outside = self.tmp / 'live-sym-target.md'
        outside.write_text('human symlink target', encoding='utf-8')
        self.card.unlink()
        os.symlink(outside, self.card)
        with pipeline.open_pipeline(self.root) as store:
            rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
            audits = store.query_audit('verify_log', target_path=CARD_REL)
        self.assertEqual((rec['settledNonRegular'], rec['deferred']), (1, 0))
        self.assertTrue(self.card.is_symlink())
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
        self.assertEqual(self._discard_temps(), [])
        self.assertTrue(any(a['payload'].get('reason') == 'non_regular_node' for a in audits))

    def test_p2_3_custom_wiki_path_discards_and_recovers_cleanly(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self.project.write_note(SOURCE_REL, SOURCE)
        custom_wiki = (self.root / 'notes/wiki').resolve()
        custom_card = custom_wiki / 'concepts/alpha.md'
        custom_rel = 'notes/wiki/concepts/alpha.md'
        cfg = self.config()
        cfg['wikiPath'] = 'notes/wiki'

        rev = self.project.revision(self.source)
        rev_lines = 'sourceRevisions:\n' + '\n'.join('  - ' + item for item in wiki_card.dump_source_revisions([rev]))
        text = card_text('generated', source_hash=HASH, extra_fm=rev_lines)
        image = text.encode('utf-8')
        sources = [{'kind': 'file', 'path': SOURCE_REL, 'collection': self.project.raw_name}]
        job = {
            'ts': '2026-07-04T00:00:00Z', 'kind': 'review', 'targetPath': custom_rel,
            'expectedTargetHash': hashlib.sha256(image).hexdigest(),
            'sources': sources, 'sourceRevisions': [rev], 'authoritativeSources': sources,
            'sourceHash': HASH, 'engine': 'claude', 'trigger': 'post_tool_source',
        }
        manifest = {'action': 'created', 'targetPath': custom_rel, 'sourceHash': HASH,
                    'status': 'generated', 'engine': 'claude'}
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            ok = verify.publish_first_card(self.root, custom_wiki, job, image, review=True, manifest=manifest)
        self.assertTrue(ok)
        self.assertTrue(custom_card.is_file())

        self.fake(FAIL)
        r1 = verify.run(self.root, cfg, cfg['compile'])
        self.assertEqual(r1['processed'], 1)
        q2 = verify.enqueue_manual_review(self.root, cfg, custom_rel, engine='claude')
        self.assertEqual(q2['status'], 'queued')

        # Crash before Stage 3 to verify recovery also uses the explicit wiki-relative path!
        self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        with mock.patch.object(store_cls, '_commit_discard_stage3', side_effect=sqlite3.OperationalError('crash')):
            verify.run(self.root, cfg, cfg['compile'])
        intent = self._suppressions(DISCARD_INTENT_KIND)[custom_rel]['payload']
        self.assertEqual((intent['rel'], intent['targetPath']), ('concepts/alpha.md', custom_rel))

        with mock.patch.object(worker, 'reindex_wiki') as reindex:
            verify.run(self.root, cfg, cfg['compile'])
        self.assertEqual(reindex.call_count, 1)
        meta, ok = wiki_card.parse_frontmatter(custom_card.read_text(encoding='utf-8'))
        self.assertTrue(ok)
        self.assertEqual(meta.get('status'), 'discarded')
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
        self.assertEqual(
            self._suppressions(CARD_IMAGE_KIND)[custom_rel]['bodyHash'],
            hashlib.sha256(custom_card.read_bytes()).hexdigest(),
        )

    # -- R15-C2: Second discard on same target never overwrites prior committed cleanup -------

    def test_r15_c2_second_discard_preserves_prior_committed_cleanup_intent(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        real_unlink = os.unlink

        def fail_discard_unlink(path, *a, **kw):
            if '.discard-' in str(path):
                raise OSError(errno.EIO, 'transient unlink error')
            return real_unlink(path, *a, **kw)

        with mock.patch('os.unlink', side_effect=fail_discard_unlink):
            self.run_verify()
        self.assert_status('discarded')
        j2_intents = self._suppressions(DISCARD_INTENT_KIND)
        self.assertEqual(len(j2_intents), 1)
        j2_key = next(iter(j2_intents))
        j2_temp = self.card.with_name(j2_intents[j2_key]['payload']['tempName'])
        self.assertTrue(j2_temp.exists())

        # Card revives via real publish_first_card(expected_target_sha=D) while j2 cleanup is still pending!
        d_bytes = self.card.read_bytes()
        rev = self.project.revision(self.source)
        rev_lines = 'sourceRevisions:\n' + '\n'.join('  - ' + item for item in wiki_card.dump_source_revisions([rev]))
        g2_text = card_text('generated', source_hash='def456', extra_fm=rev_lines)
        g2_bytes = g2_text.encode('utf-8')
        sources = [{'kind': 'file', 'path': SOURCE_REL, 'collection': self.project.raw_name}]
        j3_job = {
            'ts': '2026-07-04T00:01:00Z', 'kind': 'review', 'targetPath': CARD_REL,
            'expectedTargetHash': hashlib.sha256(g2_bytes).hexdigest(),
            'sources': sources, 'sourceRevisions': [rev], 'authoritativeSources': sources,
            'sourceHash': 'def456', 'engine': 'claude', 'trigger': 'post_tool_source',
        }
        manifest = {'action': 'updated', 'targetPath': CARD_REL, 'sourceHash': 'def456',
                    'status': 'generated', 'engine': 'claude'}
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            ok = verify.publish_first_card(
                self.root, self.root / '.memvane/wiki', j3_job, g2_bytes,
                review=True, manifest=manifest, expected_target_sha=hashlib.sha256(d_bytes).hexdigest(),
            )
        self.assertTrue(ok)
        self.assert_status('generated')

        # Two more negatives (J3 -> J4) while unlink STILL fails transiently -> BOTH cleanup keys exist!
        with mock.patch('os.unlink', side_effect=fail_discard_unlink):
            self.fake(FAIL)
            self.run_verify()
            self._enqueue_manual_review_row()
            self.fake(FAIL)
            self.run_verify()
        self.assert_status('discarded')
        both_intents = self._suppressions(DISCARD_INTENT_KIND)
        self.assertEqual(len(both_intents), 2)
        self.assertIn(j2_key, both_intents)
        self.assertEqual(len(self._discard_temps()), 2)

        # Once transient I/O clears, recovery cleans BOTH J2 and J4 temps cleanly!
        with pipeline.open_pipeline(self.root) as store:
            rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec['cleaned'], rec['deferred']), (2, 0))
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

    def _setup_post_exchange_prepared_intent(self) -> tuple[bytes, str, Path]:
        """Leave live == D, temp == S, card_image == S, and an unsettled prepared intent."""
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        s_sha = hashlib.sha256(self.card.read_bytes()).hexdigest()
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
        with mock.patch.object(
            store_cls, '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash after exchange before stage3'),
        ):
            self.run_verify()
        intents = self._suppressions(DISCARD_INTENT_KIND)
        self.assertIn(CARD_REL, intents)
        self.assertEqual(intents[CARD_REL]['payload']['state'], 'prepared')
        d_bytes = self.card.read_bytes()
        self.assert_status('discarded')
        temp_path = self.card.with_name(intents[CARD_REL]['payload']['tempName'])
        self.assertTrue(temp_path.is_file())
        return d_bytes, s_sha, temp_path

    def test_p2_b_post_exchange_unproved_regular_temp_neither_swaps_nor_commits(self):
        d_bytes, s_sha, temp_path = self._setup_post_exchange_prepared_intent()
        # Replace displaced S with an unexpected regular file U (cannot prove U was displaced by exchange).
        u_bytes = b'---\ntitle: Unexpected U\nstatus: generated\n---\n\nUnverified content U.\n'
        temp_path.unlink()
        temp_path.write_bytes(u_bytes)

        with pipeline.open_pipeline(self.root) as store:
            rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
            audits = store.query_audit('verify_log', target_path=CARD_REL)
            img = store.get_suppression(CARD_IMAGE_KIND, CARD_REL)
            verdict = store.get_suppression(VERIFY_VERDICT_KIND, CARD_REL)
        self.assertEqual(
            (rec['rolledForward'], rec['rolledBack'], rec['settledAmbiguous'], rec['deferred']),
            (0, 0, 1, 0),
        )
        # Never swap U into live, never unlink U, and never promote card_image or verdict to discarded.
        self.assertEqual(self.card.read_bytes(), d_bytes)
        self.assertEqual(temp_path.read_bytes(), u_bytes)
        self.assertEqual(img['bodyHash'], s_sha)
        self.assertNotEqual(verdict['payload'].get('result'), 'discarded')
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
        self.assertTrue(any(
            a['payload'].get('result') == 'discard_recovery_settled'
            and a['payload'].get('reason') == 'unproved_displaced_regular_temp'
            for a in audits
        ))

    def test_p2_b_post_exchange_non_regular_or_absent_temp_neither_swaps_nor_commits(self):
        for kind in ('symlink', 'dir', 'absent'):
            with self.subTest(temp_kind=kind):
                self.setUp()
                d_bytes, s_sha, temp_path = self._setup_post_exchange_prepared_intent()
                temp_path.unlink()
                if kind == 'symlink':
                    outside = self.tmp / 'keep-symlink-target.md'
                    outside.write_text('outside target', encoding='utf-8')
                    os.symlink(outside, temp_path)
                elif kind == 'dir':
                    temp_path.mkdir()

                with pipeline.open_pipeline(self.root) as store:
                    rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
                    audits = store.query_audit('verify_log', target_path=CARD_REL)
                    img = store.get_suppression(CARD_IMAGE_KIND, CARD_REL)
                    verdict = store.get_suppression(VERIFY_VERDICT_KIND, CARD_REL)
                self.assertEqual((rec['rolledForward'], rec['rolledBack'], rec['deferred']), (0, 0, 0))
                if kind in ('symlink', 'dir'):
                    self.assertEqual(rec['settledNonRegular'], 1)
                    self.assertTrue(os.path.lexists(temp_path), f'{kind} at temp path must be preserved')
                    expected_reason = 'unproved_displaced_non_regular_temp'
                else:
                    self.assertEqual(rec['settledAmbiguous'], 1)
                    expected_reason = 'unproved_displaced_absent_temp'
                self.assertEqual(self.card.read_bytes(), d_bytes)
                self.assertEqual(img['bodyHash'], s_sha)
                self.assertNotEqual(verdict['payload'].get('result'), 'discarded')
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                links = self._suppressions(DISCARD_IMAGE_LINK_KIND)
                self.assertIn(CARD_REL, links)
                self.assertEqual(links[CARD_REL]['bodyHash'], hashlib.sha256(d_bytes).hexdigest())
                self.assertEqual(links[CARD_REL]['payload']['toInode'], self.card.lstat().st_ino)
                self.assertEqual(links[CARD_REL]['payload']['fromSha'], s_sha)
                self.assertTrue(any(
                    a['payload'].get('result') == 'discard_recovery_settled'
                    and a['payload'].get('reason') == expected_reason
                    for a in audits
                ))

    def test_p2_3_preserved_unproved_discarded_temp_survives_real_verify_orphan_sweeps(self):
        d_bytes, s_sha, temp_path = self._setup_post_exchange_prepared_intent()
        # Replace temp with a DIFFERENT-inode regular file that satisfies real _is_discarded_auto_card
        # and is older than DISCARD_ORPHAN_MIN_AGE_SECONDS (60s).
        unproved_text = d_bytes.decode('utf-8').replace('claim', 'unproved claim', 1)
        self.assertTrue(worker._is_discarded_auto_card(unproved_text))
        unproved_bytes = unproved_text.encode('utf-8')
        temp_path.unlink()
        temp_path.write_bytes(unproved_bytes)
        old_ts = os.stat(temp_path).st_mtime - 300.0
        os.utime(temp_path, (old_ts, old_ts))
        unproved_ino = temp_path.lstat().st_ino
        unproved_sha = hashlib.sha256(unproved_bytes).hexdigest()

        # Also plant an unrelated aged discarded orphan to confirm the real sweep actively runs.
        unrelated_orphan = self.card.with_name('.discard-unrelated99.tmp')
        unrelated_orphan.write_bytes(unproved_bytes)
        os.utime(unrelated_orphan, (old_ts, old_ts))

        # Pass 1 through real verify.run: settles the prepared intent AND runs same-pass orphan sweep
        # with real _is_discarded_auto_card. Passes 2 and 3 run subsequent orphan sweeps with 0 intents.
        for _ in range(3):
            self.run_verify()
            self.assertFalse(unrelated_orphan.exists(), 'unrelated aged discarded orphan must be swept')
            self.assertTrue(temp_path.is_file(), 'preserved unproved discarded temp must survive orphan sweep')
            self.assertEqual(temp_path.lstat().st_ino, unproved_ino)
            self.assertEqual(temp_path.read_bytes(), unproved_bytes)
            self.assertEqual(self.card.read_bytes(), d_bytes)

        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
        preserved = self._suppressions(PRESERVED_DISCARD_TEMP_KIND)
        temp_rel = temp_path.relative_to(self.root / '.memvane/wiki').as_posix()
        self.assertIn(temp_rel, preserved)
        self.assertEqual(preserved[temp_rel]['bodyHash'], unproved_sha)
        self.assertEqual(preserved[temp_rel]['payload']['inode'], unproved_ino)
        self.assertEqual(self._suppressions(CARD_IMAGE_KIND)[CARD_REL]['bodyHash'], s_sha)

    def test_p2_2_non_regular_live_with_unproved_discarded_temp_preserves_u_across_sweeps(self):
        for live_kind in ('dir', 'symlink'):
            with self.subTest(live_kind=live_kind):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self._publish_real_card(review=True)
                self.fake(FAIL)
                self.run_verify()
                self._enqueue_manual_review_row()
                self.fake(FAIL)
                # Real writer creates prepared intent + temp(D) and crashes before exchange.
                with mock.patch('memvane.kernel.atomic_rename.rename_exchange',
                                side_effect=OSError(errno.EIO, 'crash before exchange')):
                    self.run_verify()
                intents = self._suppressions(DISCARD_INTENT_KIND)
                self.assertIn(CARD_REL, intents)
                temp_path = self.card.with_name(intents[CARD_REL]['payload']['tempName'])
                d_text = temp_path.read_text(encoding='utf-8')

                # Replace live card with a non-regular node (dir or symlink).
                self.card.unlink()
                if live_kind == 'dir':
                    self.card.mkdir()
                else:
                    outside = self.tmp / 'live-symlink-target.md'
                    outside.write_text('outside symlink target', encoding='utf-8')
                    os.symlink(outside, self.card)

                # Replace temp with an unproved regular discarded-format file U (different inode & SHA, >60s old).
                u_text = d_text.replace('claim', 'unproved nonregular live claim', 1)
                self.assertTrue(worker._is_discarded_auto_card(u_text))
                u_bytes = u_text.encode('utf-8')
                temp_path.unlink()
                temp_path.write_bytes(u_bytes)
                old_ts = os.stat(temp_path).st_mtime - 300.0
                os.utime(temp_path, (old_ts, old_ts))
                u_ino = temp_path.lstat().st_ino
                u_sha = hashlib.sha256(u_bytes).hexdigest()

                # Plant a genuine unrelated aged orphan to confirm the real sweep actively runs.
                unrelated_orphan = self.card.with_name('.discard-unrelated-nr.tmp')
                unrelated_orphan.write_bytes(u_bytes)
                os.utime(unrelated_orphan, (old_ts, old_ts))

                # Pass 1 (same-pass sweep) + Passes 2 & 3 (subsequent sweeps) through real verify.run:
                for _ in range(3):
                    self.run_verify()
                    self.assertFalse(unrelated_orphan.exists(), 'unrelated aged orphan must be swept')
                    self.assertTrue(temp_path.is_file(), f'unproved temp U must survive with live={live_kind}')
                    self.assertEqual(temp_path.lstat().st_ino, u_ino)
                    self.assertEqual(temp_path.read_bytes(), u_bytes)
                    self.assertTrue(self.card.is_dir() if live_kind == 'dir' else self.card.is_symlink())

                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                preserved = self._suppressions(PRESERVED_DISCARD_TEMP_KIND)
                temp_rel = temp_path.relative_to(self.root / '.memvane/wiki').as_posix()
                self.assertIn(temp_rel, preserved)
                self.assertEqual(preserved[temp_rel]['bodyHash'], u_sha)
                self.assertEqual(preserved[temp_rel]['payload']['inode'], u_ino)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    audits = store.query_audit('verify_log', target_path=CARD_REL)
                self.assertTrue(any(
                    a['payload'].get('reason') == 'non_regular_node'
                    and a['payload'].get('liveKind') == 'non_regular'
                    and a['payload'].get('tempKind') == 'regular'
                    and a['payload'].get('tempInode') == u_ino
                    and a['payload'].get('tempSha') == u_sha
                    for a in audits
                ))


if __name__ == '__main__':
    unittest.main()
