"""Regression suite for wiki verification verdicts, 1.x queue/image cutover, retention, and disabled-verify creation.

Every test drives real product writers (including released ``v1.1.0`` / ``v1.1.2`` / ``v1.1.6`` / ``v1.1.12``
tags) and stub verifiers (zero live models, zero paid calls, zero production paths).
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest import mock

from memvane.wiki.card import types as card_types
from memvane.wiki.compile import wiki_compile as writer, wiki_compile_worker as worker
from memvane.wiki.compile.tests.integration.test_review_reload import FAIL, PASS, ReviewReload
from memvane.wiki.engines import api as engines_api
from memvane.wiki.engines.api import run_extractor as real_extractor
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import DAY_NS, VERIFY_VERDICT_KIND
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.project import Project
from tests.support.settings_fake import expanded

REPO = Path(__file__).resolve().parents[5]
INCONCLUSIVE = {'verdict': 'inconclusive', 'claims': [], 'reasons': ['unclear']}


def trusted_limit(root, evidence, engine='claude'):
    proc = SimpleNamespace(returncode=1, stdout=json.dumps({'_providerLimit': evidence}), stderr='')
    with mock.patch('memvane.runtime.api.provider_run', return_value=proc):
        return real_extractor(engines_api.builtin_adapter_argv(engine), {'engine': engine}, 1, root)


class VerifyRepairRegressions(ReviewReload):
    def test_f12_recovery_snapshot_tolerates_a_new_boot_device_but_rejects_a_swap_during_read(self):
        self.fresh_project()
        card = self.compile_card('alpha')
        target = card.relative_to(self.root).as_posix()
        real_lstat, real_open = Path.lstat, os.open
        actual = real_lstat(card)
        # The device follows the open of the card for its content read, not the count of lstat
        # calls: Path.is_symlink calls Path.lstat before Python 3.14 and os.path.islink from 3.14 on.
        shift = {'before': 0, 'after': 0}
        read = []

        def open_card(path, *args, **kwargs):
            if kwargs.get('dir_fd') is None and os.fspath(path) == os.fspath(card):
                read.append(card)
            return real_open(path, *args, **kwargs)

        def observe(path):
            if path != card:
                return real_lstat(path)
            offset = shift['after' if read else 'before']
            return SimpleNamespace(st_dev=actual.st_dev + offset, st_ino=actual.st_ino, st_mode=actual.st_mode,
                                   st_size=actual.st_size, st_mtime_ns=actual.st_mtime_ns,
                                   st_ctime_ns=actual.st_ctime_ns)

        def recovery_state(store, before, after):
            shift.update(before=before, after=after)
            read.clear()
            with mock.patch.object(Path, 'lstat', observe), \
                    mock.patch.object(os, 'open', open_card):
                try:
                    return store.card_recovery_state(self.root, self.wiki, target)
                finally:
                    self.assertEqual(read, [card])

        with pipeline.open_pipeline(self.root, readonly=True) as store:
            original = store.card_recovery_state(self.root, self.wiki, target)
            self.assertEqual(recovery_state(store, 1, 1), original)
            with self.assertRaisesRegex(ValueError, 'card_snapshot_changed'):
                recovery_state(store, 0, 1)

    def test_h5_f2_f3_reconcile_settles_publish_before_reading_card_history(self):
        for review in (False, True):
            for renamed in (False, True):
                with self.subTest(review=review, renamed=renamed):
                    self.fresh_project()
                    self.config = expanded(self.project, compile={'verify': {'enabled': review}})
                    target = '.memvane/wiki/concepts/alpha.md'
                    path = self.root / target
                    real_publish, real_sync = pipeline.publish_card, os.fsync

                    def stop_before_rename():
                        raise SystemExit

                    def halt_after_rename(fd):
                        if path.exists() and os.path.samestat(os.fstat(fd), path.parent.stat()):
                            raise SystemExit
                        real_sync(fd)

                    def stop_publish(*args, **kwargs):
                        if not renamed:
                            return real_publish(*args, **{**kwargs, 'lock_context': stop_before_rename})
                        with mock.patch.object(os, 'fsync', halt_after_rename):
                            return real_publish(*args, **kwargs)

                    with mock.patch.object(pipeline, 'publish_card', stop_publish), self.assertRaises(SystemExit):
                        self.compile_card('alpha')
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        waiting = store.card_recovery_state(self.root, self.wiki, target)
                    self.assertEqual(len(waiting['openIntents']['publishes']), 1)
                    self.assertIsNone(waiting['generation'])
                    self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False}})
                    report = self.reload()
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        done = store.card_recovery_state(self.root, self.wiki, target)
                    self.assertFalse(any(done['openIntents'].values()))
                    self.assertEqual(done['generation']['cardSha256'], done['currentSha256'])
                    self.assertEqual((report['queued'], report['open']), (int(not review), int(review)))
                    fake = self.fake(FAIL)
                    self.run_verify()
                    self.assertEqual(len(fake.calls), 1)
                    self.assertEqual(self.reload()['queued'], 0)

    def test_h06_h07_same_bytes_replay_and_recreation_have_distinct_outcomes(self):
        self.fresh_project()
        path = self.compile_card('alpha')
        original = self.fake(FAIL)
        self.run_verify()
        self.assertEqual(len(original.calls), 1)
        target = path.relative_to(self.root).as_posix()
        inode = path.stat().st_ino
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            generation, = store.generations(target_path=target)
            previous, = store.generation_records([target])
        published = pipeline.publish_card(self.root, self.wiki, path.relative_to(self.wiki), path.read_bytes(),
                                          expected_target_sha=self.sha('alpha'), generation=generation)
        self.assertEqual((published.state, path.stat().st_ino), ('published', inode))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            state = store.card_recovery_state(self.root, self.wiki, target)
        self.assertEqual(state['generation']['id'], previous['id'])
        self.assertEqual(self.reload()['queued'], 0)
        self.run_verify()
        self.assertEqual(len(original.calls), 1)
        content = path.read_bytes()
        path.unlink()
        generation = {k: v for k, v in generation.items() if k != 'initialReviewJobId'}
        recreated = pipeline.publish_card(self.root, self.wiki, path.relative_to(self.wiki), content,
                                           generation=generation)
        self.assertEqual(recreated.state, 'published')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            state = store.card_recovery_state(self.root, self.wiki, target)
        self.assertGreater(state['generation']['id'], previous['id'])
        self.assertEqual(self.reload()['queued'], 1)
        second = self.fake(FAIL)
        self.run_verify()
        self.assertEqual(len(second.calls), 1)
        self.assertEqual(self.reload()['queued'], 0)

    def test_f5_f15_verify_retries_then_h21_recovers_only_a_closed_unreturned_review(self):
        for resumes in (True, False):
            with self.subTest(resumes=resumes):
                self.fresh_project()
                self.compile_card('alpha')
                replies = [SystemExit, (FAIL, None, 0) if resumes else SystemExit]
                with mock.patch.object(engines_api, 'run_extractor', side_effect=replies) as invoke:
                    with self.assertRaises(SystemExit):
                        self.run_verify()
                    self.assertEqual(self.open_rows(), ['alpha.md'])
                    if resumes:
                        self.run_verify()
                    else:
                        with self.assertRaises(SystemExit):
                            self.run_verify()
                    self.run_verify()
                self.assertEqual(invoke.call_count, 2)
                result = self.records()[0]
                self.assertEqual((result['state'], result['reason']), ('done', 'kept') if resumes
                                 else ('dropped', 'requeue_exhausted'))
                self.assertEqual(self.reload()['queued'], int(not resumes))
                fake = self.fake(PASS)
                self.run_verify()
                self.assertEqual(len(fake.calls), int(not resumes))
                self.assertEqual(self.reload()['queued'], 0)

    def test_f16_quota_gate_does_not_consume_other_engines_or_retry_at_early_wake(self):
        from memvane.wiki.compile.selected_execution import work_availability

        self.fresh_project()
        self.compile_card('alpha', engine='claude')
        self.compile_card('beta', engine='codex')
        now = time.time() + 1
        calls = []

        def reply(_argv, payload, _timeout, _root):
            calls.append(payload['engine'])
            if payload['engine'] == 'claude' and calls.count('claude') == 1:
                return trusted_limit(self.root, {'code': 'rate_limit_error', 'resetAt': now + 90})
            return FAIL, None, 0

        with mock.patch('time.time', return_value=now), mock.patch.object(engines_api, 'run_extractor', reply):
            self.run_verify(2)
            self.assertEqual(calls, ['claude', 'codex'])
            status = work_availability(self.root, self.config)
            self.assertEqual((status['runnable']['verify'], status['quotaOnly']['verify'], status['nextDue']),
                             (0, 1, now + 90))
        with mock.patch('time.time', return_value=now + 90), mock.patch.object(engines_api, 'run_extractor', reply):
            self.run_verify(2)
        self.assertEqual(calls, ['claude', 'codex', 'claude'])
        self.assertEqual(engines_api.provider_limits(self.root), {})

    def test_claude_account_limit_banner_from_the_cli_holds_the_row_after_one_call(self):
        self.fresh_project()
        self.compile_card('alpha')
        reset = time.localtime(time.time() + 3 * 86400)
        banner = f"You've hit your weekly limit · resets {time.strftime('%b %d', reset)}, 1pm (Asia/Seoul)"
        cli, calls = self.home / 'claude-cli', self.home / 'claude-calls'
        cli.write_text(f'#!{sys.executable}\nwith open({str(calls)!r}, "a") as log:\n    log.write("x")\n'
                       f'print({banner!r})\nraise SystemExit(1)\n', encoding='utf-8')
        cli.chmod(0o700)
        now = time.time()
        with mock.patch.dict(os.environ, {'MEMVANE_EXTRACTOR_CLAUDE_BIN': str(cli)}), \
                mock.patch.object(time, 'time', return_value=now) as clock:
            for elapsed in (0, 30, 150, 750):
                clock.return_value = now + elapsed
                self.run_verify()
        self.assertEqual(calls.read_text(), 'x')
        limits = engines_api.provider_limits(self.root)
        self.assertEqual(set(limits), {'claude'})
        self.assertGreater(limits['claude']['due'], now + 86400)
        self.assertEqual([row[1] for row in self.rows()], ['queued'])

    def test_other_successes_do_not_reset_transport_failure_count(self):
        self.fresh_project()
        self.config['compile'].setdefault('budget', {})['verifyPerRun'] = 1
        alpha = self.compile_card('alpha')
        original = alpha.read_bytes()
        observed = time.time()
        calls = []

        def reply(_argv, payload, _timeout, _root):
            name = Path(payload['card']['path']).name
            calls.append(name)
            return (None, 'extractor_timeout', None) if name == 'alpha.md' else (PASS, None, 0)

        with mock.patch.object(engines_api, 'run_extractor', reply):
            for count in range(1, 5):
                with mock.patch.object(time, 'time', return_value=observed + count):
                    self.run_verify()
                    self.assertEqual(calls.count('alpha.md'), count)
                    other = self.compile_card(f'early-{count}')
                    self.run_verify()
                    self.assertEqual(calls[-1], other.name)
            for index in range(3):
                with mock.patch.object(time, 'time', return_value=observed + 86400 * (index + 1)):
                    other = self.compile_card(f'late-{index}')
                    self.run_verify(3)
                    self.assertEqual(calls[-1], other.name)

        row = next(row for row in self.records() if row['targetPath'].endswith('/alpha.md'))
        self.assertEqual((row['state'], row['reason']), ('dropped', 'requeue_exhausted'))
        self.assertEqual(calls.count('alpha.md'), 4)
        self.assertEqual(len(calls), 11)
        self.assertEqual(alpha.read_bytes(), original)
        self.assertEqual(self.open_rows(), [])
        self.assertEqual(engines_api.provider_limits(self.root), {})

    def test_f16_no_reset_reaches_signal_only_and_permanent_quota_does_not_probe(self):
        for code, waits in (('rate_limit_error', [600, 1200, 2400, 4800, 7200]),
                            ('subscription_inactive', [])):
            with self.subTest(code=code):
                self.fresh_project()
                self.compile_card('alpha')
                now = time.time()
                with mock.patch.object(engines_api, 'run_extractor', return_value=trusted_limit(self.root, {'code': code})) as invoke:
                    for delay in waits:
                        with mock.patch.object(time, 'time', return_value=now):
                            self.run_verify(2)
                            self.assertEqual(engines_api.provider_limits(self.root)['claude']['due'], now + delay)
                        now += delay
                    with mock.patch.object(time, 'time', return_value=now):
                        self.run_verify(2)
                    self.assertIsNone(engines_api.provider_limits(self.root)['claude']['due'])
                    with mock.patch.object(time, 'time', return_value=now + 86400):
                        if not waits:
                            self.compile_card('beta')
                        self.run_verify(2)
                    self.assertEqual(invoke.call_count, len(waits) + 1)
                self.assertEqual(self.open_rows(), ['alpha.md'] if waits else ['alpha.md', 'beta.md'])

    def test_f16_new_work_reopens_only_one_codex_probe_without_reset(self):
        from memvane.wiki.compile.selected_execution import work_availability

        self.fresh_project()
        self.config['compile'].setdefault('budget', {})['verifyPerRun'] = 1
        auth = self.tmp / 'codex-home'
        auth.mkdir()
        (auth / 'auth.json').write_text(json.dumps({'tokens': {'account_id': 'same-account'}}))
        self.compile_card('alpha', engine='codex')
        calls = []
        now_ns = time.time_ns()
        recovered = False

        def reply(_argv, payload, timeout, root):
            calls.append(Path(payload['card']['path']).name)
            if recovered:
                return PASS, None, 0
            result = trusted_limit(root, {'code': 'usage_limit_reached'}, 'codex')
            self.assertEqual(result, ({'code': 'usage_limit_reached'}, 'provider_limit', 1))
            return result

        with mock.patch.dict(os.environ, {'CODEX_HOME': str(auth)}), \
                mock.patch.object(time, 'time', side_effect=lambda: now_ns / 1e9), \
                mock.patch.object(time, 'time_ns', side_effect=lambda: now_ns), \
                mock.patch.object(engines_api, 'run_extractor', reply):
            for delay in (600, 1200, 2400, 4800, 7200):
                self.run_verify()
                now_ns += delay * 10**9
            self.run_verify()
            self.assertIsNone(engines_api.provider_limits(self.root)['codex']['due'])
            now_ns += 86400 * 10**9
            self.run_verify(2)
            self.assertEqual(calls, ['alpha.md'] * 6)

            with pipeline.open_pipeline(self.root) as store:
                original, = store.queued_jobs('verify')
                store.append_jobs('verify', [original['payload']])
            now_ns += 10**9
            held_observation = engines_api.provider_limits(self.root)['codex']['observedNs']
            self.run_verify(2)
            self.assertEqual(calls, ['alpha.md'] * 6)
            self.assertEqual(self.open_rows(), ['alpha.md'])
            self.assertEqual(engines_api.provider_limits(self.root)['codex']['observedNs'], held_observation)
            status = work_availability(self.root, self.config)
            self.assertEqual((status['runnable']['verify'], status['quotaOnly']['verify']), (0, 1))

            now_ns += 10**9
            with pipeline.open_pipeline(self.root) as store:
                store.append_jobs('verify', [original['payload']])
            now_ns += 10**9
            self.compile_card('beta', engine='codex')
            self.compile_card('gamma', engine='codex')
            now_ns += 10**9
            self.run_verify(4)
            probes = set(calls[6:])
            self.assertIn(probes, ({'beta.md'}, {'gamma.md'}))
            self.assertEqual(len(calls), 7)
            self.assertEqual(self.open_rows(), ['alpha.md', 'beta.md', 'gamma.md'])
            self.assertIsNone(work_availability(self.root, self.config)['nextDue'])

            now_ns += 86400 * 10**9
            recovered = True
            self.compile_card('delta', engine='codex')
            now_ns += 10**9
            self.run_verify(5)
            self.assertEqual(calls[7], 'delta.md')
            self.assertCountEqual(calls[7:], ['alpha.md', 'beta.md', 'gamma.md', 'delta.md'])
            self.assertEqual(engines_api.provider_limits(self.root), {})
            self.assertEqual(self.open_rows(), [])
        self.assertEqual([self.status(name) for name in ('alpha', 'beta', 'gamma', 'delta')], ['verified'] * 4)

    def test_f16_native_reauthentication_clears_only_its_engine_gate(self):
        import hashlib
        from memvane.wiki.compile.selected_execution import work_availability

        self.fresh_project()
        self.compile_card('alpha', engine='claude')
        self.compile_card('beta', engine='codex')
        claude, codex = self.tmp / 'test-claude-login', self.tmp / 'test-codex-login'
        claude.mkdir()
        codex.mkdir()
        profile = claude / '.claude.json'
        profile.write_text(json.dumps({'oauthAccount': {'accountUuid': 'fixture-old'}}))
        codex_auth = codex / 'auth.json'
        codex_auth.write_text(json.dumps({'tokens': {'account_id': 'fixture-codex', 'access_token': 'before'}}))
        scope = hashlib.sha256(b'test shared account').hexdigest()
        first_calls = []

        def initial(_argv, payload, _timeout, _root):
            first_calls.append(payload['engine'])
            return trusted_limit(self.root, {'code': 'subscription_inactive', 'scopeHash': scope,
                                             'affectedEngines': ['claude', 'codex']})

        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(claude), 'CODEX_HOME': str(codex)}):
            with mock.patch.object(engines_api, 'run_extractor', initial):
                self.run_verify(2)
                self.run_verify(2)
            self.assertEqual(first_calls, ['claude'])
            self.assertEqual(set(engines_api.provider_limits(self.root)), {'claude', 'codex'})
            codex_auth.write_text(json.dumps({'tokens': {'account_id': 'fixture-codex', 'access_token': 'after'}}))
            engines_api.refresh_provider_auth(self.root)
            self.assertEqual(set(engines_api.provider_limits(self.root)), {'claude', 'codex'})
            profile.write_text(json.dumps({'oauthAccount': {'accountUuid': 'fixture-new'}}))
            status = work_availability(self.root, self.config)
            self.assertEqual((status['runnable']['verify'], status['quotaOnly']['verify']), (1, 1))
            fake = self.fake(FAIL)
            self.run_verify(2)
            self.run_verify(2)
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual(set(engines_api.provider_limits(self.root)), {'codex'})

    def _verifier_path(self, directory):
        return {'PATH': os.pathsep.join((str(directory), '/usr/bin', '/bin')),
                'MEMVANE_EXTRACTOR_CLAUDE_BIN': '', 'QMD_EXTRACTOR_CLAUDE_BIN': '',
                'FIXTURE_VERIFIER_CALLS': str(self.tmp / 'verifier-calls')}

    def _install_fixture_verifier(self, directory):
        executable = directory / 'claude'
        executable.write_text('#!/bin/sh\n'
                              'printf "verify\\n" >> "$FIXTURE_VERIFIER_CALLS"\n'
                              f"printf '%s\\n' '{json.dumps(PASS)}'\n", encoding='utf-8')
        executable.chmod(0o700)

    def test_review_p2_2_environment_change_reopens_one_review(self):
        self.fresh_project()
        self.compile_card('alpha')
        engines_api.set_extractor_cli('claude', phase='verify')
        bin_dir = self.tmp / 'new-cli'
        bin_dir.mkdir()
        with mock.patch.dict(os.environ, self._verifier_path(bin_dir)):
            self.assertIsNone(engines_api.extractor_binary_identity('claude', self.root))
            with mock.patch.object(engines_api, 'run_extractor', wraps=engines_api.run_extractor) as invoke:
                self.run_verify(3)
                self.assertEqual(invoke.call_count, 2)
                self.assertEqual((self.records()[0]['state'], self.records()[0]['reason']),
                                 ('dropped', 'requeue_exhausted'))
                self.assertEqual(self.reload()['queued'], 0)
                self.assertEqual(self.reload()['queued'], 0)
                self._install_fixture_verifier(bin_dir)
                self.assertEqual(self.reload()['queued'], 1)
                self.assertEqual(self.reload()['queued'], 0)
                self.run_verify(2)
                self.assertEqual(invoke.call_count, 3)
        self.assertEqual((self.tmp / 'verifier-calls').read_text().splitlines(), ['verify'])
        self.assertEqual(self.status('alpha'), 'verified')

    def test_review_p2_2_environment_change_resumes_the_same_replacement(self):
        scratch = self.tmp / 'replacement-engine-recovery'
        scratch.mkdir()
        legacy = self.released('v1.1.0', 'tagged_v1_same_second_and_pending.py', 'pending_replace', scratch)
        self.use(Project(Path(legacy['root']), 'project', []))
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        engines_api.set_extractor_cli('claude', phase='verify')
        original = self.sha('alpha')
        without_cli, with_cli = self.tmp / 'no-cli', self.tmp / 'yes-cli'
        without_cli.mkdir()
        with_cli.mkdir()
        self._install_fixture_verifier(with_cli)
        with mock.patch.dict(os.environ, self._verifier_path(without_cli)):
            self.assertIsNone(engines_api.extractor_binary_identity('claude', self.root))
            with mock.patch.object(engines_api, 'run_extractor', wraps=engines_api.run_extractor) as invoke:
                self.run_verify(3)
                self.assertEqual(invoke.call_count, 2)
            row, = self.records()
            self.assertEqual((row['state'], row['reason']), ('deferred', 'requeue_exhausted'))
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(store.job_blob('verify', row['jobId']).decode(), legacy['pendingBytes'])
            self.assertEqual(self.sha('alpha'), original)
            for _ in range(2):
                self.assertFalse(verify.has_runnable_deferred_reviews(self.root, self.config))
        with mock.patch.dict(os.environ, self._verifier_path(with_cli)):
            self.assertTrue(verify.has_runnable_deferred_reviews(self.root, self.config))
            self.run_verify(2)
            self.assertFalse(verify.has_runnable_deferred_reviews(self.root, self.config))
        self.assertEqual((self.tmp / 'verifier-calls').read_text().splitlines(), ['verify'])
        settled, = self.records()
        self.assertEqual((settled['jobId'], settled['state'], settled['reason']), (row['jobId'], 'done', 'verified'))
        self.assertIn('Updated replacement summary.', (self.wiki / 'concepts/alpha.md').read_text(encoding='utf-8'))

    def test_review_p2_1_old_proofs_and_orphan_paid_attempt_are_bounded(self):
        from memvane.wiki.pipeline.types import PAID_ATTEMPT_KIND, VERIFY_PROOF_KIND

        self.fresh_project()
        path = self.compile_card('alpha')
        target = path.relative_to(self.root).as_posix()
        image = path.read_bytes()
        revision = self.project.revision(self.root / 'docs/alpha.md')
        sources = [{key: revision[key] for key in ('kind', 'path', 'collection')}]
        fake = self.fake(FAIL)
        self.run_verify()
        for step in range(6):
            data = image.replace(b'Alpha fact.', f'Alpha fact {step}.'.encode())
            job = {'kind': 'review', 'targetPath': target, 'sources': sources, 'sourceRevisions': [revision],
                   'expectedTargetHash': hashlib.sha256(data).hexdigest(), 'engine': 'claude'}
            self.assertTrue(verify.publish_first_card(
                self.root, self.wiki, job, data, review=True, expected_target_sha=self.sha('alpha'),
                manifest={'action': 'updated', 'targetPath': target, 'engine': 'claude'}))
            self.run_verify()
        self.assertEqual(len(fake.calls), 7)
        orphan = self.compile_card('orphan')
        with mock.patch.object(engines_api, 'run_extractor', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.run_verify()
        self.assertTrue(orphan.is_file())
        (self.root / 'docs/orphan.md').write_text('Source changed before review could finish.')
        self.run_verify()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.suppression_rows(VERIFY_PROOF_KIND)), 7)
            self.assertEqual(len(store.suppression_rows(PAID_ATTEMPT_KIND)), 1)
        report = pipeline.maintain(self.root, wiki_root=self.wiki, source_roots=[self.root],
                                   now=lambda: time.time() + 91 * 86400)
        self.assertEqual(report['suppressions'], 3, report)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.suppression_rows(VERIFY_PROOF_KIND)), 5)
            self.assertFalse(store.suppression_rows(PAID_ATTEMPT_KIND))
            self.assertIsNotNone(store.get_suppression(VERIFY_VERDICT_KIND, target))

    def test_h4_h11_f13_released_retention_then_current_review(self):
        for writer_tag, expected in ((None, (0, 1, 0)), ('v1.1.15', (1, 0, 1))):
            with self.subTest(writer=writer_tag):
                self.fresh_project()
                path = self.compile_card('alpha')
                if writer_tag:
                    run = self.released(writer_tag, 'tagged_released_pipeline.py', 'verify', self.root, 1, 'fail')
                    self.assertEqual(len(run['calls']), 1)
                else:
                    initial = self.fake(FAIL)
                    self.run_verify()
                    self.assertEqual(len(initial.calls), 1)
                rel = path.relative_to(self.root).as_posix()
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertIsNotNone(store.get_suppression(VERIFY_VERDICT_KIND, rel))
                outside = self.tmp / 'alpha-away.md'
                path.rename(outside)
                retained = self.released('v1.1.15', 'tagged_released_pipeline.py', 'maintain', self.root, 91)
                self.assertEqual(retained['rows']['verify_verdict'], 0)
                self.assertEqual(self.records(), [])
                if writer_tag:
                    path.write_bytes(outside.read_bytes())
                    self.assertNotEqual(path.stat().st_ino, outside.stat().st_ino)
                    outside.unlink()
                else:
                    outside.rename(path)
                fake = self.fake(FAIL)
                report = self.reload()
                self.run_verify()
                self.assertEqual((report['queued'], report['reviewed'], len(fake.calls)), expected, report)
                self.assertEqual(report['legacyUnverified'], 0)
                self.assertEqual(self.reload()['queued'], 0)
                self.run_verify()
                self.assertEqual(len(fake.calls), expected[-1])

    def test_f12_f13_tagged_retention_in_a_different_checkout_then_recovery(self):
        for tag, expected_slot, new_boot in (('v1.1.12', 1, False), ('v1.1.15', 0, True)):
            with self.subTest(tag=tag, new_boot=new_boot):
                self.fresh_project()
                self.project.git('init', '-q')
                self.project.commit('empty view', everything=False)
                away = self.project.git('rev-parse', 'HEAD').strip()
                path = self.compile_card('alpha')
                first = self.fake(FAIL)
                self.run_verify()
                self.assertEqual(len(first.calls), 1)
                target = path.relative_to(self.root).as_posix()
                self.project.git('add', '-f', target, 'docs/alpha.md')
                self.project.commit('view with card', everything=False)
                self.project.git('checkout', '-q', '--detach', away)
                self.assertFalse(path.exists())
                days = 0 if tag == 'v1.1.12' else 91
                result = self.released(tag, 'tagged_released_pipeline.py', 'maintain', self.root, days)
                self.assertEqual(result['rows']['verify_verdict'], expected_slot)
                self.project.git('checkout', '-q', 'main')
                real_lstat = Path.lstat
                actual = real_lstat(path)

                def observe(entry):
                    if entry != path or not new_boot:
                        return real_lstat(entry)
                    return SimpleNamespace(st_dev=actual.st_dev + 1, st_ino=actual.st_ino,
                                           st_mode=actual.st_mode, st_size=actual.st_size,
                                           st_mtime_ns=actual.st_mtime_ns, st_ctime_ns=actual.st_ctime_ns)

                with pipeline.open_pipeline(self.root, readonly=True) as store, mock.patch.object(Path, 'lstat', observe):
                    self.assertEqual(store.card_recovery_state(self.root, self.wiki, target)['currentSha256'],
                                     self.sha('alpha'))
                with mock.patch.object(Path, 'lstat', observe):
                    report = self.reload()
                self.assertEqual((report['queued'], report['reviewed']), (0, 1), report)
                self.run_verify()
                self.assertEqual(len(first.calls), 1)

    def records(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.verify_job_records()

    def outcome(self, name: str):
        text = (self.wiki / f'concepts/{name}.md').read_text(encoding='utf-8')
        match = card_types.AUTO_START_RE.search(text)
        return verify.match_verify_outcome(
            verify.verify_outcome_index(self.root),
            f'.memvane/wiki/concepts/{name}.md',
            self.sha(name),
            [self.project.revision(self.root / f'docs/{name}.md')],
            source_hash=match.group(1) if match else None,
        )

    def _run_stale_round_trip(self, answer: dict, *, retain_days: int = 0) -> tuple[dict | None, dict, int]:
        self.fresh_project()
        original = 'Alpha source, original bytes.'
        self.compile_card('alpha', original)

        def mutate_then_answer(_payload, _argv):
            if len(fake.calls) == 1:
                self.project.write_note('docs/alpha.md', 'Changed while verifier model ran.')
            return answer

        fake = self.fake(mutate_then_answer)
        self.run_verify()
        rec = self.records()[0]
        self.assertEqual((rec['state'], rec['reason'], rec['payload']['_verdict']['verdict']),
                         ('done', 'stale_revision', answer['verdict']))
        self.assertEqual(self.status('alpha'), 'generated')
        if retain_days:
            with pipeline.open_pipeline(self.root) as store:
                store.prune_terminal(time.time_ns() + retain_days * DAY_NS)
                if retain_days >= 90:
                    store.prune_audit(time.time_ns() + retain_days * DAY_NS)
        self.project.write_note('docs/alpha.md', original)
        before_reconcile = self.outcome('alpha')
        reconcile = self.reload()
        self.run_verify()
        return before_reconcile, reconcile, len(fake.calls)

    # -- 1. Paid verdict preservation across A -> B -> A, crash, and 30d/90d retention -----------

    def test_paid_fail_and_inconclusive_during_source_change_reuse_verdict_on_revert(self):
        for answer, expected_result in ((FAIL, 'kept'), (INCONCLUSIVE, 'inconclusive')):
            for retain_days in (0, 31, 91):
                with self.subTest(verdict=answer['verdict'], retain_days=retain_days):
                    before, reconcile, calls = self._run_stale_round_trip(answer, retain_days=retain_days)
                    self.assertIsNotNone(before)
                    self.assertEqual((before['verdict'], before['result']), (answer['verdict'], expected_result))
                    self.assertEqual((reconcile['reviewed'], reconcile['queued']), (1, 0))
                    self.assertEqual(calls, 1)
                    self.assertEqual(self.status('alpha'), 'generated')

    def test_paid_pass_during_source_change_resumes_publish_without_repaying(self):
        for retain_days in (0, 31, 91):
            with self.subTest(retain_days=retain_days):
                before, reconcile, calls = self._run_stale_round_trip(PASS, retain_days=retain_days)
                self.assertIsNotNone(before)
                self.assertEqual((before['verdict'], before['result']), ('pass', 'publish_held'))
                self.assertEqual(reconcile['queued'], 1)
                self.assertEqual(calls, 1)
                self.assertEqual(self.status('alpha'), 'verified')
                # Subsequent reconcile + verify spend zero additional calls.
                self.assertEqual(self.reload()['queued'], 0)
                self.run_verify()
                self.assertEqual(calls, 1)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.open_verify_jobs(), [])
                    self.assertEqual(store.suppression_rows('verify_recheck'), {})

    def test_released_jsonl_completed_and_unfinished_reviews_have_distinct_upgrade_outcomes(self):
        native = self.tmp / f'v112-native-{self.next()}'
        native.mkdir()
        native_data = self.released('v1.1.2', 'tagged_v1_consumed.py', native, 'native')
        self.use(Project(Path(native_data['root']), 'project', []))
        alpha = '.memvane/wiki/concepts/alpha.md'
        self.assertEqual(sum(path == alpha for path, _ in native_data['log']), 1)
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        with mock.patch.object(engines_api, 'run_extractor') as paid:
            self.run_verify(2)
            paid.assert_not_called()
        self.assertEqual((self.status('alpha'), self.outcome('alpha')['result']),
                         ('generated', 'legacy_history_unverified'))

        scratch = self.tmp / f'v112-upgrade-{self.next()}'
        scratch.mkdir()
        data = self.released('v1.1.0', 'tagged_v1_consumed.py', scratch)
        self.use(Project(Path(data['root']), 'project', []))
        alpha, beta = (f'.memvane/wiki/concepts/{name}.md' for name in ('alpha', 'beta'))
        self.assertEqual(sum(path == alpha and verdict == 'inconclusive' for path, verdict in data['log']), 1)
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            pending = [row for row in store.open_verify_jobs() if row['payload']['targetPath'] == beta]
        self.assertEqual(len(pending), 1)
        calls = []

        def answer(payload, _argv):
            calls.append(payload['card']['path'])
            return INCONCLUSIVE

        self.fake(answer)
        self.run_verify(3)
        self.assertEqual((calls.count(alpha), calls.count(beta)), (0, 1))
        self.assertEqual((self.status('alpha'), self.status('beta')), ('generated', 'generated'))
        self.assertEqual(self.outcome('alpha')['result'], 'legacy_history_unverified')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.open_verify_jobs(), [])
            self.assertIsNone(store.get_suppression('verify_recheck', alpha))
            self.assertIsNone(store.get_suppression('verify_recheck', beta))
            self.assertEqual(store.verify_job(pending[0]['jobId'])['state'], 'done')

    def test_sqlite_release_verdict_after_jsonl_migration_can_admit_a_retroactive_plan(self):
        scratch = self.tmp / f'v112-to-v1116-{self.next()}'
        scratch.mkdir()
        data = self.released('v1.1.2', 'tagged_v1_consumed.py', scratch, 'native')
        self.use(Project(Path(data['root']), 'project', []))
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        target = data['pendingTarget']
        result = self.released('v1.1.16', 'tagged_released_pipeline.py', 'verify', self.root, '3', 'inconclusive',
                               'source_quote', target)
        self.assertEqual(result['calls'].count(target), 1)
        self.assertEqual(self.status('beta'), 'generated')
        counts = []

        def answer(_argv, payload, _timeout, _cwd):
            from memvane.wiki.engines import api as engines
            counts.append(payload['card']['path'])
            identity = engines.planned_verify_invocation(payload['engine'], payload)
            return {**FAIL, '_qmd': {'verifyInvocation': identity}}, None, 0

        with mock.patch.object(engines_api, 'run_extractor', side_effect=answer):
            self.run_verify(5)
        self.assertEqual((counts.count(target), self.status('beta')), (2, 'generated'),
                         pipeline.pipeline_summary(self.root).get('recheckPlan'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.open_verify_jobs(), [])
            receipt = store.get_suppression('verify_recheck', target)['payload']
        self.assertEqual((receipt['state'], receipt['reason']), ('settled', 'kept'))

    def test_crash_after_record_verdict_and_legacy_stale_row_verdict_never_repay(self):
        self.fresh_project()
        original = 'Alpha crash-proof source.'
        self.compile_card('alpha', original)
        fake = self.fake(PASS)
        with mock.patch.object(pipeline, 'publish_card', side_effect=RuntimeError('crash before publish')):
            with self.assertRaises(RuntimeError):
                self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.status('alpha'), 'generated')
        # Restart resumes from recorded _verdict and publishes with 0 additional calls.
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.status('alpha'), 'verified')

        # Simulate a legacy v1.1.12 done/stale_revision row with _verdict and no verify_verdict row.
        self.fresh_project()
        self.compile_card('alpha', original)

        def mutate_then_fail(_payload, _argv):
            self.project.write_note('docs/alpha.md', 'Mutated during v1.1.12 verify.')
            return FAIL

        fake2 = self.fake(mutate_then_fail)
        self.run_verify()
        with pipeline.open_pipeline(self.root) as store:
            store._conn.execute('DELETE FROM suppressions WHERE kind = ?', (VERIFY_VERDICT_KIND,))
            store._conn.commit()
        self.project.write_note('docs/alpha.md', original)
        outcome = self.outcome('alpha')
        self.assertIsNotNone(outcome)
        self.assertEqual((outcome['verdict'], outcome['result']), ('fail', 'kept'))
        res = self.reload()
        self.assertEqual((res['reviewed'], res['queued']), (1, 0))
        self.run_verify()
        self.assertEqual(len(fake2.calls), 1)

    # -- 2. 1.x queue/claimed & pending replacement migration durability + same-second precision -

    def test_v1_cutover_preserves_queue_across_transient_engine_unavailability(self):
        for tag in ('v1.1.0', 'v1.0.24'):
            with self.subTest(tag=tag):
                written = self.v1_project(tag)
                self.assertEqual(len(written), 5)
                with mock.patch.object(engines_api, 'resolve_extractor_argv', return_value=None):
                    self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
                self.assertFalse(pipeline.needs_v1_migration(self.root))
                self.assertEqual(self.open_rows(), ['alpha.md', 'beta.md', 'delta.md', 'gamma.md'])
                self.assertTrue(all(r['reason'] == 'producing_engine_unavailable' for r in self.records()))
                # Reconcile sees open rows (0 duplicates, 0 legacyUnverified).
                reconcile = self.reload()
                self.assertEqual((reconcile['open'], reconcile['queued'], reconcile['legacyUnverified']), (4, 0, 0))
                # Once engine recovers, all 4 cards verify cleanly with 1 call each.
                fake = self.fake(PASS)
                self.run_verify(2)
                self.assertEqual(len(fake.calls), 4)
                self.assertEqual([self.status(n) for n in ('alpha', 'beta', 'gamma', 'delta')], ['verified'] * 4)

    def test_v1_pending_replacement_image_migrates_durably_and_survives_restart(self):
        scratch = self.tmp / f'pending-replace-{self.next()}'
        scratch.mkdir()
        data = self.released('v1.1.0', 'tagged_v1_same_second_and_pending.py', 'pending_replace', scratch)
        self.use(Project(Path(data['root']), 'project', []))
        pending_file = self.root / data['pendingPath']
        self.assertTrue(pending_file.is_file())
        real_unlink = Path.unlink

        def crash_on_pending_unlink(path_obj, *args, **kwargs):
            if path_obj.resolve() == pending_file.resolve():
                raise RuntimeError('crash after commit')
            return real_unlink(path_obj, *args, **kwargs)

        # Crash after SQLite commit before removing 1.x files, with engine temporarily unavailable.
        with mock.patch.object(engines_api, 'resolve_extractor_argv', return_value=None), \
                mock.patch.object(Path, 'unlink', autospec=True, side_effect=crash_on_pending_unlink):
            with self.assertRaises(RuntimeError):
                pipeline.migrate_from_v1(
                    self.root, wiki_root=self.wiki,
                    reviews=verify.v1_reviews(self.root, self.config),
                    verdicts=verify.v1_verdicts(self.root, self.config),
                )
        # Marker committed AND legacy files still remain on disk -> restart cleans up with 0 duplicates.
        self.assertTrue(pipeline.v1_migration_marked(self.root))
        self.assertTrue(pipeline.needs_v1_migration(self.root, wiki_root=self.wiki))
        self.assertTrue(pending_file.exists())
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        self.assertFalse(pending_file.exists())
        self.assertFalse(pipeline.needs_v1_migration(self.root, wiki_root=self.wiki))
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]['payload']['kind'], recs[0]['payload']['expectedTargetHash']),
                         ('replace', data['expectedTargetHash']))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.job_blob('verify', recs[0]['jobId']).decode('utf-8'), data['pendingBytes'])
        # Engine recovers -> replacement image is verified and exchanged into live card.
        fake = self.fake(PASS)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertIn('Updated replacement summary.', (self.wiki / 'concepts/alpha.md').read_text(encoding='utf-8'))
        self.assertEqual(self.status('alpha'), 'verified')

    def test_v1_pending_replacement_survives_transient_source_unreadable_and_resumes(self):
        import errno
        scratch = self.tmp / f'pending-replace-unknown-{self.next()}'
        scratch.mkdir()
        data = self.released('v1.1.0', 'tagged_v1_same_second_and_pending.py', 'pending_replace', scratch)
        self.use(Project(Path(data['root']), 'project', []))
        pending_file = self.root / data['pendingPath']
        source_file = (self.root / 'docs/alpha.md').resolve()
        self.assertTrue(pending_file.is_file())
        live_before = (self.wiki / 'concepts/alpha.md').read_text(encoding='utf-8')
        real_open = Path.open

        def fail_source_open(path_obj, *args, **kwargs):
            if path_obj.resolve() == source_file:
                raise OSError(errno.EIO, 'transient read io')
            return real_open(path_obj, *args, **kwargs)

        # Transient source snapshot failure during 1.x migration must preserve replace row & blob.
        with mock.patch.object(Path, 'open', autospec=True, side_effect=fail_source_open):
            self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        self.assertFalse(pending_file.exists())
        self.assertFalse(pipeline.needs_v1_migration(self.root, wiki_root=self.wiki))
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]['state'], recs[0]['reason'], recs[0]['payload']['kind']),
                         ('queued', 'source_unknown', 'replace'))
        self.assertEqual(recs[0]['payload']['expectedTargetHash'], data['expectedTargetHash'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.job_blob('verify', recs[0]['jobId']).decode('utf-8'), data['pendingBytes'])
        # While source remains unreadable, verify holds with 0 paid calls and keeps blob.
        fake = self.fake(PASS)
        with mock.patch.object(Path, 'open', autospec=True, side_effect=fail_source_open):
            self.run_verify()
        self.assertEqual(len(fake.calls), 0)
        recs_held = self.records()
        self.assertEqual((recs_held[0]['state'], recs_held[0]['reason']), ('queued', 'source_unknown'))
        self.assertEqual((self.wiki / 'concepts/alpha.md').read_text(encoding='utf-8'), live_before)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.job_blob('verify', recs_held[0]['jobId']).decode('utf-8'), data['pendingBytes'])
        # Once source recovers, replacement resumes automatically with 1 paid call and exchanges card.
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertIn('Updated replacement summary.', (self.wiki / 'concepts/alpha.md').read_text(encoding='utf-8'))
        self.assertEqual(self.status('alpha'), 'verified')
        self.assertEqual((self.records()[0]['state'], self.records()[0]['reason']), ('done', 'verified'))

        # Negative control: genuinely STALE (changed source) 1.x replacement is still discarded.
        scratch2 = self.tmp / f'pending-replace-stale-{self.next()}'
        scratch2.mkdir()
        data2 = self.released('v1.1.0', 'tagged_v1_same_second_and_pending.py', 'pending_replace', scratch2)
        self.use(Project(Path(data2['root']), 'project', []))
        (self.root / 'docs/alpha.md').write_text('Source changed after 1.x compile.\n', encoding='utf-8')
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        self.assertEqual(self.records(), [])

    def _assert_v1_replace_survives_source_error(self, label: str, patch_factory):
        from memvane.wiki.compile import selected_execution
        scratch = self.tmp / f'pending-replace-{label}-{self.next()}'
        scratch.mkdir()
        data = self.released('v1.1.0', 'tagged_v1_same_second_and_pending.py', 'pending_replace', scratch)
        self.use(Project(Path(data['root']), 'project', []))
        pending_file = self.root / data['pendingPath']
        source_file = (self.root / 'docs/alpha.md').resolve()
        live_before = (self.wiki / 'concepts/alpha.md').read_text(encoding='utf-8')
        self.assertTrue(pending_file.is_file())
        with patch_factory(source_file):
            self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        self.assertFalse(pending_file.exists())
        self.assertFalse(pipeline.needs_v1_migration(self.root, wiki_root=self.wiki))
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]['state'], recs[0]['reason'], recs[0]['payload']['kind']),
                         ('queued', 'source_unknown', 'replace'))
        self.assertEqual(recs[0]['payload']['expectedTargetHash'], data['expectedTargetHash'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.job_blob('verify', recs[0]['jobId']).decode('utf-8'), data['pendingBytes'])
        compile_dir = self.root / '.memvane/compile'
        bound = ({'recallSettings': {'skipPaths': []}}, {})
        self.assertFalse(selected_execution._idle_locked(
            self.root, compile_dir / 'source-queue.jsonl', compile_dir / 'verify-queue.jsonl',
            bound, include_lifecycle=False))
        # While resolve/stat error persists, verify holds with 0 paid calls and keeps pending_blob.
        fake = self.fake(PASS)
        with patch_factory(source_file):
            self.run_verify()
        self.assertEqual(len(fake.calls), 0)
        held = self.records()
        self.assertEqual((held[0]['state'], held[0]['reason']), ('queued', 'source_unknown'))
        self.assertEqual((self.wiki / 'concepts/alpha.md').read_text(encoding='utf-8'), live_before)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.job_blob('verify', held[0]['jobId']).decode('utf-8'), data['pendingBytes'])
        # Once error clears, normal verify resumes automatically with 1 paid call and settles idle.
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertIn('Updated replacement summary.', (self.wiki / 'concepts/alpha.md').read_text(encoding='utf-8'))
        self.assertEqual(self.status('alpha'), 'verified')
        self.assertEqual((self.records()[0]['state'], self.records()[0]['reason']), ('done', 'verified'))
        self.assertTrue(selected_execution._idle_locked(
            self.root, compile_dir / 'source-queue.jsonl', compile_dir / 'verify-queue.jsonl',
            bound, include_lifecycle=False))

    def test_v1_replace_and_current_verify_survive_resolve_and_stat_errors_vs_true_missing_outside(self):
        import errno
        real_resolve, real_stat = Path.resolve, Path.stat

        def patch_resolve(source_file: Path):
            def fail_resolve(path_obj, *args, **kwargs):
                if path_obj.name == source_file.name and path_obj.parent.name == 'docs':
                    raise OSError(errno.EIO, 'transient resolve failure')
                return real_resolve(path_obj, *args, **kwargs)
            return mock.patch.object(Path, 'resolve', autospec=True, side_effect=fail_resolve)

        def patch_stat(source_file: Path):
            def fail_stat(path_obj, *args, **kwargs):
                if path_obj == source_file:
                    raise PermissionError(errno.EACCES, 'transient stat denied')
                return real_stat(path_obj, *args, **kwargs)
            return mock.patch.object(Path, 'stat', autospec=True, side_effect=fail_stat)

        # Real v1.1.0 writer pending replacement survives transient resolve() and stat() errors.
        self._assert_v1_replace_survives_source_error('resolve-eio', patch_resolve)
        self._assert_v1_replace_survives_source_error('stat-eacces', patch_stat)

        # Negative controls on real v1.1.0 writer: verified missing (ENOENT) and outside_root drop row.
        for kind in ('missing', 'outside_root'):
            scratch = self.tmp / f'pending-replace-{kind}-{self.next()}'
            scratch.mkdir()
            data = self.released('v1.1.0', 'tagged_v1_same_second_and_pending.py', 'pending_replace', scratch)
            self.use(Project(Path(data['root']), 'project', []))
            src = self.root / 'docs/alpha.md'
            if kind == 'missing':
                src.unlink()
            else:
                outside = (self.tmp / f'outside-v1-{self.next()}.md').resolve()
                outside.write_text('outside content\n', encoding='utf-8')
                src.unlink()
                src.symlink_to(outside)
            self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
            self.assertEqual(self.records(), [])

        # Current verify job: transient resolve/stat holds as queued/source_unknown; true ENOENT closes stale_revision.
        self.fresh_project()
        self.compile_card('alpha', 'Current verify transient test.\n')
        src = (self.root / 'docs/alpha.md').resolve()
        fake = self.fake(PASS)
        for patch_factory in (patch_resolve, patch_stat):
            with patch_factory(src):
                self.run_verify()
            self.assertEqual(len(fake.calls), 0)
            self.assertEqual((self.records()[0]['state'], self.records()[0]['reason']), ('queued', 'source_unknown'))
        due = self.records()[0]['payload']['_settlementRetry']['due']
        self.run_verify()
        self.assertEqual(len(fake.calls), 0)
        with mock.patch.object(time, 'time', return_value=due):
            self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.status('alpha'), 'verified')

        self.fresh_project()
        self.compile_card('beta', 'Truly deleted before verify.\n')
        (self.root / 'docs/beta.md').unlink()
        fake2 = self.fake(PASS)
        self.run_verify()
        self.assertEqual(len(fake2.calls), 0)
        self.assertEqual((self.records()[0]['state'], self.records()[0]['reason']), ('done', 'stale_revision'))

    def test_v1_already_marked_with_leftover_files_imports_missing_work_idempotently(self):
        self.v1_project('v1.1.0')
        # Simulate an older release that set migrated_from_v1_at without importing verify-queue.jsonl
        # and crashed before removing legacy files.
        with pipeline.open_pipeline(self.root) as store:
            store.meta_set('migrated_from_v1_at', str(time.time()))
        self.assertTrue(pipeline.v1_migration_marked(self.root))
        self.assertTrue(pipeline.needs_v1_migration(self.root, wiki_root=self.wiki))
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        self.assertEqual(self.open_rows(), ['alpha.md', 'beta.md', 'delta.md', 'gamma.md'])
        self.assertFalse(pipeline.needs_v1_migration(self.root, wiki_root=self.wiki))

    def test_v1_same_second_compile_vs_subsecond_audit_preserves_new_revision(self):
        scratch = self.tmp / f'same-second-{self.next()}'
        scratch.mkdir()
        data = self.released('v1.1.0', 'tagged_v1_same_second_and_pending.py', 'same_second', scratch)
        self.use(Project(Path(data['root']), 'project', []))
        self.assertEqual((data['queueTs'], data['audit'][0][2]),
                         ('2026-07-04T00:00:10Z', '2026-07-04T00:00:10.400000Z'))
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]['state'], 'queued')
        reconcile = self.reload()
        self.assertEqual((reconcile['open'], reconcile['reviewed'], reconcile['queued']), (1, 0, 0))
        before = self.outcome('alpha')
        self.assertIsNotNone(before)
        self.assertIsNone(before['verdict'])
        self.assertEqual(before['jobState'], 'queued')
        fake = self.fake(PASS)
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.status('alpha'), 'verified')

    # -- 3. 1.x verdict without SHA proof never attributed to manually edited live bytes --------

    def test_v1_verdict_without_sha_proof_is_never_attributed_to_manual_edit(self):
        scratch = self.tmp / f'human-edited-v1-{self.next()}'
        scratch.mkdir()
        data = self.released('v1.1.0', 'tagged_v1_consumed.py', scratch)
        self.use(Project(Path(data['root']), 'project', []))
        card = self.wiki / 'concepts/alpha.md'
        original = self.sha('alpha')
        card.write_text(card.read_text(encoding='utf-8') + '\n## Manual addition after verification\nClaim.\n',
                        encoding='utf-8')
        edited = self.sha('alpha')
        self.assertNotEqual(original, edited)
        self.assertIs(worker.migrate_v1_state(self.root, self.config), True)
        outcome = self.outcome('alpha')
        self.assertIsNotNone(outcome)
        self.assertIsNone(outcome['verdict'])
        self.assertEqual(outcome['result'], 'legacy_history_unverified')
        receipt = verify.verify_outcome_index(self.root)['verdicts']['.memvane/wiki/concepts/alpha.md']['payload']
        self.assertIsNone(receipt['verdict'])
        self.assertEqual(receipt['origin'], 'v1_log_unproved')
        reconcile = self.reload()
        self.assertEqual((reconcile['reviewed'], reconcile['legacyUnverified'], reconcile['queued']), (0, 2, 0))

    # -- 4. v1.1.12 original fail + 5 unpublished replacements + retention & UI role ------------

    def test_v1112_original_fail_with_five_replacements_survives_retention_and_keeps_role(self):
        self.fresh_project()
        self.compile_card('alpha', 'Original source.')
        first = self.released('v1.1.12', 'tagged_released_pipeline.py', 'verify', self.root, 1, 'fail')
        self.assertEqual(len(first['calls']), 1)
        live = self.sha('alpha')
        for idx in range(5):
            self.compile_card('alpha', f'Replacement {idx}, different source revision.')
            res = self.released('v1.1.12', 'tagged_released_pipeline.py', 'verify', self.root, 1, 'inconclusive')
            self.assertEqual(len(res['calls']), 1)
            self.assertEqual(self.sha('alpha'), live)
        self.project.write_note('docs/alpha.md', 'Original source.')
        # Before retention: matching review job's _verdict='fail' beats 5 roleless replacement logs.
        before_ret = self.outcome('alpha')
        self.assertEqual((before_ret['verdict'], before_ret['result']), ('fail', 'kept'))
        # Retention: publish generation is NOT evicted by 5 replacement enqueues, and
        # prune_terminal promotes the revision-confirmed fail/kept verdict before deletion.
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.prune_generations(), 0)
            store.prune_terminal(time.time_ns() + 31 * DAY_NS)
            store.prune_audit(time.time_ns() + 91 * DAY_NS)
        after_ret = self.outcome('alpha')
        self.assertEqual((after_ret['verdict'], after_ret['result']), ('fail', 'kept'))
        from memvane.wiki.engines import api as engines
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.home / 'engine-settings')}):
            engines.set_extractor_cli('claude', phase='verify', home=self.home)
            reconcile = self.reload()
            fake = self.fake(FAIL)
            self.run_verify()
        self.assertEqual((reconcile['reviewed'], reconcile['queued'], len(fake.calls)), (1, 0, 0))

    def test_pre_upgrade_v1112_evicted_generation_and_jobs_report_current_gap_without_rebilling(self):
        self.fresh_project()
        self.compile_card('alpha', 'Original source.')
        self.released('v1.1.12', 'tagged_released_pipeline.py', 'verify', self.root, 1, 'fail')
        # Simulate pre-upgrade v1.1.12 retention having deleted verify_jobs and evicted publish: generation
        # while leaving card_image and roleless verify_log rows.
        with pipeline.open_pipeline(self.root) as store:
            store._conn.execute('DELETE FROM verify_jobs')
            store._conn.execute("DELETE FROM card_generations WHERE origin_key LIKE 'publish:%'")
            store._conn.commit()
        outcome = self.outcome('alpha')
        self.assertIsNotNone(outcome)
        self.assertIsNone(outcome['verdict'])
        self.assertEqual(outcome['result'], 'current_history_missing')
        from memvane.wiki.engines import api as engines
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.home / 'engine-settings')}):
            engines.set_extractor_cli('claude', phase='verify', home=self.home)
            reconcile = self.reload()
            fake = self.fake(PASS)
            self.run_verify()
        self.assertEqual((reconcile['legacyUnverified'], reconcile['queued'], len(fake.calls)), (0, 0, 0))

    # -- 5. Current writer verify-disabled creation evidence & external auto entry point --------

    def test_current_writer_verify_disabled_queues_once_on_reenable_with_controls(self):
        self.fresh_project()
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False},
                                                      'verify': {'enabled': False}})
        self.compile_card('alpha', 'Alpha created while verify disabled.')
        # Compile a card citing a folder excluded by skipPaths ('private').
        secret_note = self.project.write_note('private/secret.md', 'Secret source under skipPaths.')
        secret_rev = self.project.revision(secret_note)
        secret_cand = {
            'sources': [{k: secret_rev[k] for k in ('kind', 'collection', 'path')}],
            'sourceRevisions': [secret_rev], 'summary': 'Secret fact.', 'title': 'Secret',
            'targetPath': '.memvane/wiki/concepts/secret.md', 'engine': 'claude',
            'trigger': 'post_tool_source',
        }
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(writer._compile_locked(self.root, self.config, self.config['compile'],
                                                    self.wiki, secret_cand), 0, out.getvalue())
        self.assertEqual(self.records(), [])
        # Not misclassified as legacy_history_unverified.
        self.assertIsNone(self.outcome('alpha'))

        # Re-enable verify with skipPaths excluding private/.
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False}})
        selected_route = ({'recallSettings': {'skipPaths': ['private']}}, {})
        fake = self.fake(PASS)
        reconcile = worker.reload_unreviewed_cards(self.root, self.config, selected_route=selected_route)
        self.assertEqual((reconcile['queued'], reconcile['legacyUnverified']), (1, 0))
        self.assertEqual(self.open_rows(), ['alpha.md'])
        self.run_verify()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual((self.status('alpha'), self.status('secret')), ('verified', 'generated'))
        # Idempotent second reconcile: 0 new calls.
        self.assertEqual(worker.reload_unreviewed_cards(
            self.root, self.config, selected_route=selected_route)['queued'], 0)

        # Processing failure proof preservation on another disabled-verify card.
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False},
                                                      'verify': {'enabled': False}})
        self.compile_card('gamma', 'Gamma created disabled then invalid verdict.')
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False}})
        bad = self.fake({'verdict': 'pass', 'claims': [], 'reasons': []})
        self.assertEqual(
            worker.reload_unreviewed_cards(self.root, self.config, selected_route=selected_route)['queued'], 1)
        self.run_verify()
        self.assertEqual(len(bad.calls), 1)
        self.assertEqual(
            worker.reload_unreviewed_cards(self.root, self.config, selected_route=selected_route)['queued'], 0)
        # Source change creates a new revision that verifies normally once cooldown expires.
        pipeline.set_cooldown(self.root, 'verify_engine', 0, key='claude')
        self.compile_card('gamma', 'Gamma source updated.')
        good = self.fake(PASS)
        self.run_verify()
        self.assertEqual(len(good.calls), 1)
        self.assertEqual(self.status('gamma'), 'verified')

    def test_external_auto_worker_entry_point_verifies_disabled_creation_once(self):
        from tests.support.install_builder import build_install
        from tests.support.project import make_project
        self.use(make_project(self.home, name='ext-auto', dirname='ext-auto', git=True))
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False},
                                                      'verify': {'enabled': False}})
        self.compile_card('alpha', 'Alpha verified via external wiki-compile-worker.')
        self.assertEqual(self.records(), [])
        self.project.commit('initial disabled-verify card')
        build_install(self, self.project, install_id='a' * 32)
        calls_file = self.tmp / 'stub-claude-calls.log'
        stub = self.tmp / 'stub-claude.py'
        stub.write_text(
            f'#!{sys.executable}\n'
            'import json, pathlib, sys\n'
            f'pathlib.Path({str(calls_file)!r}).open("a", encoding="utf-8").write("call\\n")\n'
            f'sys.stdout.write(json.dumps({PASS!r}))\n',
            encoding='utf-8',
        )
        os.chmod(stub, stat.S_IRWXU)
        env = {k: v for k, v in os.environ.items() if k not in ('QMD_SANDBOX', 'GEMINI_SANDBOX')}
        env.update({
            'HOME': str(self.home),
            'XDG_CONFIG_HOME': str(self.home / 'xdg'),
            'QMD_SETUP_GUARD_FIXTURE': '1',
            'MEMVANE_EXTRACTOR_CLAUDE_BIN': str(stub),
        })
        cmd = [sys.executable, '-B', str(REPO / 'entry/run.py'),
               'wiki-compile-worker', '--cwd', str(self.root), '--json', '--flush-all']
        first = subprocess.run(cmd, cwd=str(REPO), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertEqual(self.status('alpha'), 'verified')
        self.assertEqual(len(calls_file.read_text(encoding='utf-8').splitlines()), 1)
        second = subprocess.run(cmd, cwd=str(REPO), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        self.assertEqual(len(calls_file.read_text(encoding='utf-8').splitlines()), 1)


if __name__ == '__main__':
    import unittest
    unittest.main()
