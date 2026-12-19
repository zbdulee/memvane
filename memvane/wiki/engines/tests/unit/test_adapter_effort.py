import contextlib
from datetime import datetime, timezone
import io
import json
import os
import sys
import time
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

from tests.support.case import FixtureCase
from memvane.wiki.engines.extractors import claude_adapter, codex_adapter, hermes_adapter, lib


class AdapterEffortTests(unittest.TestCase):
    def test_f16_adapter_forwards_only_provider_limit_evidence(self):
        failure = json.dumps({'error': {'code': 'rate_limit_exceeded', 'retry_after': 30,
                                        'message': 'private provider response'}})
        code, output, err, calls = self.run_adapter('codex', [('', 1, failure)])
        self.assertEqual((code, len(calls)), (1, 1))
        self.assertEqual(json.loads(output), {'_providerLimit': {'code': 'rate_limit_exceeded',
                                                                  'retryAfter': 30}})
        self.assertNotIn('private provider response', err)
        _, output, _, _ = self.run_adapter('codex', [('', 1, 'Error: network unavailable')])
        self.assertEqual(output, '')

    def test_f16_shared_quota_records_explicit_scope_without_exporting_account_identifier(self):
        failure = {'error': {'code': 'usage_limit_reached', 'scope': 'subscription', 'provider': 'example',
                             'account_id': 'private-account', 'affected_engines': ['codex', 'hermes', 'unknown']}}
        _, output, err, _ = self.run_adapter('codex', [('', 1, json.dumps(failure))])
        evidence = json.loads(output)['_providerLimit']
        self.assertEqual(evidence['affectedEngines'], ['codex', 'hermes'])
        self.assertRegex(evidence['scopeHash'], '^[0-9a-f]{64}$')
        self.assertNotIn('private-account', output + err)

    def run_adapter(self, engine, outcomes):
        payload = {'source': {'path': 'docs/x.md', 'content': 'secret source'}, 'wiki': {},
                   '_qmd': {'reasoningEffort': {'requested': 'high'}}}
        builder = {
            'claude': claude_adapter.build_command,
            'codex': codex_adapter.build_command,
            'hermes': hermes_adapter.build_command,
        }[engine]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(lib, 'read_payload', return_value=payload), \
                patch.object(lib, 'resolve_bin', return_value=sys.executable), \
                patch.object(lib, 'run_isolated_detailed', side_effect=outcomes) as invoke, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = lib.run_adapter(engine, 'UNUSED', builder, engine=engine, supports_effort=True)
        return code, out.getvalue(), err.getvalue(), invoke.call_args_list

    def test_effort_option_rejection_retries_once_without_effort(self):
        code, output, _, calls = self.run_adapter('claude', [
            (None, 2, "unknown option '--effort'"), ('{"candidates":[]}', 0, '')])
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn('--effort', calls[0].args[0])
        self.assertNotIn('--effort', calls[1].args[0])
        for call in calls:
            argv = call.args[0]
            self.assertEqual(argv[argv.index('--model') + 1], 'claude-haiku-5-5')
        self.assertEqual(json.loads(output)['_qmd']['reasoningEffort'],
                         {'requested': 'high', 'applied': None,
                          'status': 'retried_without_effort', 'reason': 'effort_option_rejected'})
        self.assertNotIn('secret source', output)

    def test_hermes_retries_legacy_cli_only_when_reasoning_flag_is_rejected(self):
        code, output, _, calls = self.run_adapter('hermes', [
            (None, 2, 'hermes: error: unrecognized arguments: --reasoning high'),
            ('{"candidates":[]}', 0, ''),
        ])
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn('--reasoning', calls[0].args[0])
        self.assertNotIn('--reasoning', calls[1].args[0])
        self.assertEqual(json.loads(output)['_qmd']['reasoningEffort']['status'], 'retried_without_effort')

    def test_hermes_profile_fallback_keeps_the_call_and_reports_only_a_reason(self):
        cases = (
            (None, 'hermes_profile_config_missing'),
            ('model:\n  provider: openrouter\n  default: "broken\n', 'hermes_profile_config_invalid'),
            ('model:\n  provider: openrouter\n  token: fixture-secret\n', 'hermes_profile_model_missing'),
        )
        for config, reason in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temp:
                profile = Path(temp) / '.hermes'
                if config is not None:
                    profile.mkdir()
                    (profile / 'config.yaml').write_text(config, encoding='utf-8')
                with patch.dict(os.environ, {'HOME': temp}, clear=True):
                    code, _, error, calls = self.run_adapter('hermes', [('{"candidates":[]}', 0, '')])
                self.assertEqual((code, len(calls)), (0, 1))
                argv = calls[0].args[0]
                self.assertIn('--ignore-user-config', argv)
                self.assertEqual((argv.count('--provider'), argv.count('--model')), (0, 0))
                self.assertEqual(error.splitlines(), [f'hermes_profile_model_fallback: {reason}'])

    def test_hermes_named_home_and_memvane_model_precedence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'hermes'
            profile = root / 'profiles' / 'fixture'
            profile.mkdir(parents=True)
            (root / 'active_profile').write_text('wrong', encoding='utf-8')
            (profile / 'config.yaml').write_text('model:\n  provider: openrouter\n  model: profile-model\n',
                                                 encoding='utf-8')
            env = {'HOME': temp, 'HERMES_HOME': str(profile)}
            with patch.dict(os.environ, env, clear=True):
                from memvane.wiki.engines import user_settings
                user_settings.set_cli('hermes', phase='generation')
                _, _, error, calls = self.run_adapter('hermes', [('{"candidates":[]}', 0, '')])
                self.assertEqual(calls[0].args[0][-4:], ['--provider', 'openrouter', '--model', 'profile-model'])
                self.assertEqual(error, '')
                user_settings.set_model('hermes', 'anthropic:explicit-model', phase='generation')
                with patch('memvane.wiki.engines.hermes_profile.profile_model') as read_profile:
                    _, _, error, calls = self.run_adapter('hermes', [('{"candidates":[]}', 0, '')])
                read_profile.assert_not_called()
                self.assertEqual(calls[0].args[0][-4:], ['--provider', 'anthropic', '--model', 'explicit-model'])
                self.assertEqual(error, '')

    def test_user_model_and_effort_override_and_default_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / '.config/memvane'
            folder.mkdir(parents=True)
            (folder / 'extractor-settings.json').write_text(json.dumps({
                'phaseClis': {'generation': 'codex'},
                'models': {'codex': 'gpt-6.2-sol'},
                'reasoningEffort': {'codex': {'generation': 'low'}},
            }), encoding='utf-8')
            with patch.dict(os.environ, {
                'HOME': temp, 'XDG_CONFIG_HOME': str(folder.parent),
                'MEMVANE_EXTRACTOR_TIMEOUT': '17', 'QMD_EXTRACTOR_TIMEOUT': '21',
            }):
                code, output, _, calls = self.run_adapter('codex', [('{"candidates":[]}', 0, '')])
        self.assertEqual(code, 0)
        argv, timeout = calls[0].args
        self.assertEqual(argv[argv.index('--model') + 1], 'gpt-6.2-sol')
        self.assertIn('model_reasoning_effort=low', argv)
        self.assertEqual(timeout, 17)
        self.assertEqual(json.loads(output)['_qmd']['reasoningEffort']['applied'], 'low')

    def test_host_phase_uses_default_model_and_requested_effort(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / '.config/memvane'
            folder.mkdir(parents=True)
            (folder / 'extractor-settings.json').write_text(json.dumps({
                'phaseClis': {'generation': 'host'},
                'models': {'codex': 'gpt-6.2-sol'},
                'reasoningEffort': {'codex': {'generation': 'low'}},
            }), encoding='utf-8')
            with patch.dict(os.environ, {'HOME': temp, 'XDG_CONFIG_HOME': str(folder.parent)}):
                code, output, _, calls = self.run_adapter('codex', [('{"candidates":[]}', 0, '')])
        self.assertEqual(code, 0)
        argv, _timeout = calls[0].args
        self.assertEqual(argv[argv.index('--model') + 1], 'gpt-6-luna')
        self.assertIn('model_reasoning_effort=high', argv)
        self.assertEqual(json.loads(output)['_qmd']['reasoningEffort']['applied'], 'high')

    def test_generic_or_other_engine_rejection_does_not_retry(self):
        for engine, stderr in (('claude', 'network failure'),
                               ('codex', "unknown option '--effort'")):
            with self.subTest(engine=engine):
                code, _, _, calls = self.run_adapter(engine, [(None, 2, stderr)])
                self.assertEqual(code, 2)
                self.assertEqual(len(calls), 1)


class ProviderRecovery(FixtureCase):
    def test_hermes_fallback_reason_uses_the_existing_extractor_stderr_event(self):
        from memvane.wiki.engines import execution

        builtin = execution._builtin_adapter_argv('hermes')
        payload = {'engine': 'hermes'}
        marker = 'hermes_profile_model_fallback: '
        cases = (
            (builtin, marker + 'hermes_profile_config_missing\n', 'hermes_profile_config_missing'),
            (builtin, marker + 'untrusted field\n', None),
            (['custom'], marker + 'hermes_profile_config_missing\n', None),
        )
        for argv, stderr, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic), \
                    patch('memvane.runtime.api.provider_run', return_value=SimpleNamespace(
                        returncode=0, stdout='{"candidates": []}', stderr=stderr)), \
                    patch('memvane.diagnostics.api.emit') as log:
                _, reason, code = execution.run_extractor(argv, payload, 1, self.home)
            self.assertEqual((reason, code, log.call_count), (None, 0, 1))
            self.assertEqual(log.call_args.args, ('compile.extractor',))
            self.assertEqual(log.call_args.kwargs['reason'], diagnostic)
            self.assertNotIn(stderr.strip(), str(log.call_args))

    def test_untrusted_adapter_cannot_return_slots_by_changing_quota_or_exit_markers(self):
        from memvane.wiki.engines import api as engines_api, execution
        from memvane.wiki.pipeline import api as pipeline
        from tests.support.project import make_project

        root = make_project(self.home, git=False).root
        cases = (
            (75, {'_notStarted': {'version': 1, 'reason': 'admission'}}),
            (127, {'_notStarted': {'version': 1, 'reason': 'cli_absent'}}),
            (1, {'_providerLimit': {'code': 'rate_limit_error', 'resetAt': time.time() + 600}}),
        )
        for code, stdout in cases:
            with self.subTest(code=code):
                key = f'custom-{code}'
                adapter = ['/synthetic/custom-adapter']
                response = SimpleNamespace(returncode=code, stdout=json.dumps(stdout), stderr='')
                with mock.patch('memvane.runtime.api.provider_run', return_value=response) as invoke:
                    for _ in range(6):
                        engines_api.call_paid(root, 'claude', key, 'fixture',
                            lambda: execution.run_extractor(adapter, {'engine': 'claude'}, 1, root))
                self.assertEqual(invoke.call_count, 2)
                with pipeline.open_pipeline(root, readonly=True) as store:
                    progress = store.get_suppression('paid_attempt', key)['payload']
                    self.assertEqual((progress['segmentEntries'], progress['terminal']), (2, True))
                    self.assertNotIn('transport', progress)
                    self.assertEqual(store.provider_limits(), {})

    def test_r3_claude_quota_keeps_token_refresh_and_releases_on_account_change(self):
        from memvane.wiki.engines import api as engines_api, execution
        from tests.support.project import make_project

        root = make_project(self.home, git=False).root
        now = datetime(2026, 12, 9, 10, tzinfo=timezone.utc).timestamp()
        folder = self.home / '.claude'
        folder.mkdir()
        profile = self.home / '.claude.json'
        profile.write_text(json.dumps({'oauthAccount': {'accountUuid': 'old-account'}}))
        credentials = folder / '.credentials.json'
        credentials.write_text(json.dumps({'claudeAiOauth': {'scopes': ['user:inference'], 'accessToken': 'old'}}))
        calls = []

        def limit_result(engine, limit):
            adapter = engines_api.builtin_adapter_argv(engine)
            completed = SimpleNamespace(returncode=1, stdout=json.dumps({'_providerLimit': limit}), stderr='')
            with mock.patch('memvane.runtime.api.provider_run', return_value=completed):
                return execution.run_extractor(adapter, {'engine': engine}, 1, root)

        def rejected():
            calls.append('claude')
            limit = execution.extract_limit('claude', '', "You've hit your limit · resets 3pm (UTC)")
            return limit_result('claude', limit)

        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': ''}), \
                mock.patch.object(time, 'time', return_value=now):
            engines_api.call_paid(root, 'claude', 'attempt-1', 'fixture', rejected)
            self.assertEqual(engines_api.provider_limits(root)['claude']['due'], now + 5 * 3600)
            engines_api.call_paid(root, 'claude', 'attempt-2', 'fixture', rejected)
            self.assertEqual(calls, ['claude'])
            engines_api.call_paid(root, 'codex', 'attempt-3', 'fixture',
                                  lambda: limit_result('codex', {'code': 'billing_not_active'}))
            with mock.patch.object(time, 'time', return_value=now + 5 * 3600):
                engines_api.call_paid(root, 'claude', 'attempt-4', 'fixture',
                                      lambda: limit_result('claude', {'code': 'subscription_inactive'}))
            self.assertIsNone(engines_api.provider_limits(root)['claude']['due'])
            credentials.write_text(json.dumps({'claudeAiOauth': {'scopes': ['user:inference'], 'accessToken': 'new'}}))
            engines_api.refresh_provider_auth(root)
            self.assertEqual(set(engines_api.provider_limits(root)), {'claude', 'codex'})
            contents = credentials.read_bytes()
            credentials.unlink()
            engines_api.refresh_provider_auth(root)
            self.assertEqual(set(engines_api.provider_limits(root)), {'claude', 'codex'})
            credentials.write_bytes(contents)
            profile.write_text(json.dumps({'oauthAccount': {'accountUuid': 'new-account'}}))
            engines_api.refresh_provider_auth(root)
            self.assertEqual(set(engines_api.provider_limits(root)), {'codex'})
