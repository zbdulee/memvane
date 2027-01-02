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

    def assert_hermes_profile(self, env, *, model=None, reason=None):
        with patch.dict(os.environ, env, clear=True):
            code, _, error, calls = self.run_adapter('hermes', [('{"candidates":[]}', 0, '')])
        self.assertEqual((code, len(calls)), (0, 1))
        argv = calls[0].args[0]
        self.assertIn('--ignore-user-config', argv)
        count = int(model is not None)
        self.assertEqual((argv.count('--provider'), argv.count('--model')), (count, count))
        if model is not None:
            self.assertEqual((argv[argv.index('--provider') + 1], argv[argv.index('--model') + 1]), model)
        self.assertEqual(error.splitlines(), [f'hermes_profile_model_fallback: {reason}'] if reason else [])

    def write_hermes_config(self, profile, config):
        profile.mkdir(parents=True, exist_ok=True)
        path = profile / 'config.yaml'
        path.write_text(config, encoding='utf-8')
        path.chmod(0o600)

    def test_hermes_profile_fallback_keeps_the_call_and_reports_only_a_reason(self):
        unsupported = 'hermes_profile_route_unsupported'
        cases = (
            (None, 'hermes_profile_config_missing'),
            ('model:\n  provider: openrouter\n  default: "broken\n', 'hermes_profile_config_invalid'),
            ('model:\n  provider: openrouter\n  token: fixture-secret\n', 'hermes_profile_model_missing'),
            ('model:\n  provider: custom\n  default: local-fixture\n', unsupported),
            ('model:\n  provider: custom:fixture\n  default: local-fixture\n', unsupported),
            ('model:\n  provider: OpenRouter\n  default: profile-model\n', unsupported),
            ('model:\n  provider: ${FIXTURE_PROVIDER}\n  default: profile-model\n', unsupported),
            ('model:\n  provider: openrouter\n  default: "vendor/${env:FIXTURE_MODEL}"\n', unsupported),
        )
        for config, reason in cases:
            with self.subTest(config=config), tempfile.TemporaryDirectory() as temp:
                if config is not None:
                    self.write_hermes_config(Path(temp) / '.hermes', config)
                env = {'HOME': temp, 'FIXTURE_PROVIDER': 'openrouter', 'FIXTURE_MODEL': 'profile-model'}
                self.assert_hermes_profile(env, reason=reason)

    def test_hermes_active_profile_uses_umask_002_and_022_markers(self):
        for umask, mode in ((0o002, 0o664), (0o022, 0o644)):
            with self.subTest(umask=oct(umask)), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / '.hermes'
                self.write_hermes_config(root, 'model:\n  provider: anthropic\n  default: root-model\n')
                self.write_hermes_config(root / 'profiles' / 'fixture',
                                         'model:\n  provider: openrouter\n  default: active-model\n')
                marker = root / 'active_profile'
                previous = os.umask(umask)
                try:
                    tmp = marker.with_suffix('.tmp')
                    tmp.write_text('fixture\n', encoding='utf-8')
                    tmp.replace(marker)
                finally:
                    os.umask(previous)
                self.assertEqual(marker.stat().st_mode & 0o777, mode)
                self.assert_hermes_profile({'HOME': temp}, model=('openrouter', 'active-model'))

    def test_hermes_rejected_active_profile_does_not_use_the_root_model(self):
        unreadable = 'hermes_profile_config_unreadable'
        invalid = 'hermes_profile_config_invalid'
        cases = (
            ('world-writable', unreadable), ('symlink', unreadable), ('dangling', unreadable),
            ('read-error', unreadable), ('invalid-name', invalid), ('invalid-utf8', invalid),
            ('deleted', 'hermes_profile_config_missing'),
        )
        for variant, reason in cases:
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / '.hermes'
                self.write_hermes_config(root, 'model:\n  provider: anthropic\n  default: root-model\n')
                self.write_hermes_config(root / 'profiles' / 'fixture',
                                         'model:\n  provider: openrouter\n  default: active-model\n')
                marker = root / 'active_profile'
                if variant in ('symlink', 'dangling'):
                    target = root / 'selection'
                    if variant == 'symlink':
                        target.write_text('fixture\n', encoding='utf-8')
                        target.chmod(0o644)
                    marker.symlink_to(target)
                else:
                    contents = {'invalid-name': b'../fixture\n', 'invalid-utf8': b'\xff'}.get(variant, b'fixture\n')
                    marker.write_bytes(contents)
                    marker.chmod(0o666 if variant == 'world-writable' else 0o644)
                if variant == 'deleted':
                    tombstone = root / 'profiles' / '.deleted' / 'fixture'
                    tombstone.parent.mkdir()
                    tombstone.touch()
                if variant == 'read-error':
                    stream = mock.MagicMock()
                    stream.__enter__.return_value = stream
                    stream.read.side_effect = PermissionError
                    with patch('memvane.wiki.engines.user_settings._open_owned_file', return_value=stream):
                        self.assert_hermes_profile({'HOME': temp}, reason=reason)
                else:
                    self.assert_hermes_profile({'HOME': temp}, reason=reason)

    def test_hermes_unusable_config_does_not_pass_model_args(self):
        unreadable = 'hermes_profile_config_unreadable'
        cases = (
            ('group-writable', unreadable), ('directory', unreadable), ('fifo', unreadable),
            ('oversize', 'hermes_profile_config_invalid'), ('relative-home', unreadable),
        )
        for variant, reason in cases:
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / '.hermes'
                env = {'HOME': temp}
                if variant == 'relative-home':
                    env['HERMES_HOME'] = 'relative-fixture'
                elif variant in ('directory', 'fifo'):
                    root.mkdir()
                    if variant == 'directory':
                        (root / 'config.yaml').mkdir()
                    else:
                        os.mkfifo(root / 'config.yaml', 0o600)
                else:
                    config = ('#' * (256 * 1024 + 1) if variant == 'oversize'
                              else 'model:\n  provider: openrouter\n  default: active-model\n')
                    self.write_hermes_config(root, config)
                    if variant == 'group-writable':
                        (root / 'config.yaml').chmod(0o664)
                self.assert_hermes_profile(env, reason=reason)

    def test_hermes_pinned_process_uses_its_home_while_one_shot_uses_the_native_marker(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / '.hermes'
            home = root / 'nested-home'
            self.write_hermes_config(home, 'model:\n  provider: anthropic\n  default: pinned-model\n')
            self.write_hermes_config(root / 'profiles' / 'fixture',
                                     'model:\n  provider: openrouter\n  default: active-model\n')
            marker = root / 'active_profile'
            marker.write_text('fixture\n', encoding='utf-8')
            marker.chmod(0o644)
            env = {'HOME': temp, 'HERMES_HOME': str(home)}
            cases = (
                ({}, ('openrouter', 'active-model')),
                ({'INVOCATION_ID': 'fixture'}, ('openrouter', 'active-model')),
                ({'HERMES_GATEWAY_PROFILE_PIN': 'false'}, ('openrouter', 'active-model')),
                ({'HERMES_SUPERVISED_CHILD': '1'}, ('anthropic', 'pinned-model')),
                ({'HERMES_S6_SUPERVISED_CHILD': '1'}, ('anthropic', 'pinned-model')),
                ({'HERMES_GATEWAY_EXTERNAL_SUPERVISOR': 'yes'}, ('anthropic', 'pinned-model')),
                ({'HERMES_GATEWAY_PROFILE_PIN': ' True '}, ('anthropic', 'pinned-model')),
            )
            for markers, model in cases:
                with self.subTest(markers=markers):
                    self.assert_hermes_profile({**env, **markers}, model=model)

    def test_hermes_named_home_and_memvane_model_precedence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'hermes'
            profile = root / 'profiles' / 'fixture'
            profile.mkdir(parents=True)
            (root / 'active_profile').write_text('wrong', encoding='utf-8')
            self.write_hermes_config(profile, 'model:\n  provider: openrouter\n  model: profile-model\n')
            env = {'HOME': temp, 'HERMES_HOME': str(profile)}
            with patch.dict(os.environ, env, clear=True):
                from memvane.wiki.engines import user_settings
                user_settings.set_cli('hermes', phase='generation')
                _, _, error, calls = self.run_adapter('hermes', [('{"candidates":[]}', 0, '')])
                self.assertEqual(calls[0].args[0][-4:], ['--provider', 'openrouter', '--model', 'profile-model'])
                self.assertEqual(error, '')
                user_settings.set_model('hermes', 'anthropic:explicit-model', phase='generation')
                with patch('memvane.wiki.engines.user_settings.profile_model') as read_profile:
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
    def test_extractor_stderr_event_needs_a_failed_exit_or_a_fallback_reason(self):
        from memvane.wiki.engines import execution

        builtin = execution._builtin_adapter_argv('hermes')
        payload = {'engine': 'hermes'}
        marker = 'hermes_profile_model_fallback: '
        cases = (
            (builtin, 0, marker + 'hermes_profile_config_missing\n', 'hermes_profile_config_missing', 1),
            (builtin, 0, marker + 'hermes_profile_route_unsupported\n', 'hermes_profile_route_unsupported', 1),
            (builtin, 0, marker + 'untrusted field\n', None, 0),
            (['custom'], 0, marker + 'hermes_profile_config_missing\n', None, 0),
            (builtin, 2, marker + 'untrusted field\n', None, 1),
            (['custom'], 2, marker + 'hermes_profile_config_missing\n', None, 1),
            (['custom'], 2, '', None, 0),
        )
        for argv, rc, stderr, diagnostic, events in cases:
            with self.subTest(argv=argv, rc=rc, stderr=stderr), \
                    patch('memvane.runtime.api.provider_run', return_value=SimpleNamespace(
                        returncode=rc, stdout='{"candidates": []}', stderr=stderr)), \
                    patch('memvane.diagnostics.api.emit') as log:
                _, reason, code = execution.run_extractor(argv, payload, 1, self.home)
            self.assertEqual((reason, code, log.call_count), ('extractor_failed' if rc else None, rc, events))
            if not events:
                continue
            self.assertEqual(log.call_args.args, ('compile.extractor',))
            self.assertEqual(log.call_args.kwargs['rc'], rc)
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


class ClaudeLimitBannerTests(unittest.TestCase):
    """Only an account-wide limit printed by a failed CLI gates the engine."""

    def test_account_limit_banners_are_limits(self):
        from memvane.wiki.engines import execution

        for name in ('limit', 'usage limit', 'session limit', 'weekly limit', '5-hour limit',
                     'monthly spend limit', "org's monthly usage limit", 'org’s monthly spend limit'):
            with self.subTest(name=name):
                for line in (f"You've hit your {name}", f'Error: You’ve hit your {name} · resets 1pm (UTC)'):
                    self.assertEqual(execution.extract_limit('claude', line, '')['code'], 'usage_limit_reached')

    def test_model_fast_mode_and_quoted_text_are_not_limits(self):
        from memvane.wiki.engines import execution

        for line in ("You've hit your Opus limit · resets 1pm (UTC)", "You've hit your Sonnet limit",
                     "You've hit your fast limit", "You've hit your channel's monthly spend limit.",
                     "You've hit your weekly limitation", "You've hit your weekly spend limit",
                     "The card says You've hit your weekly limit", '- "You\'ve hit your session limit"'):
            with self.subTest(line=line):
                self.assertIsNone(execution.extract_limit('claude', line, ''))
        self.assertIsNone(execution.extract_limit('codex', "You've hit your weekly limit", ''))

    def test_successful_answer_quoting_a_banner_is_not_a_limit(self):
        from memvane.wiki.engines import execution

        answer = json.dumps({'candidates': []}) + "\nYou've hit your weekly limit"
        response = SimpleNamespace(returncode=0, stdout=answer, stderr='')
        with mock.patch('memvane.runtime.api.provider_run', return_value=response):
            _, reason, _ = execution.run_extractor(['/synthetic'], {'engine': 'claude'}, 1, Path('.'))
        self.assertEqual(reason, 'invalid_extractor_json')

    def test_banner_reset_names_a_time_a_date_or_a_weekday(self):
        from memvane.wiki.engines import execution

        now = datetime(2026, 12, 28, 10, tzinfo=timezone.utc)  # a Monday
        cases = {'1pm': (12, 28, 13), '9:30am': (12, 29, 9), 'Dec 31, 1pm': (12, 31, 13),
                 'Dec 31 at 1pm': (12, 31, 13), 'Jan 2, 2027, 12am': (1, 2, 0), 'Jan 2 at 12am': (1, 2, 0),
                 'Thu 12:00am': (12, 31, 0), 'Mon 1pm': (12, 28, 13), 'Mon 9am': (1, 4, 9),
                 'Thursday at 1pm': (12, 31, 13)}
        with mock.patch.object(time, 'time', return_value=now.timestamp()):
            for label, (month, day, hour) in cases.items():
                with self.subTest(label=label):
                    found = execution.extract_limit(
                        'claude', f"You've hit your weekly limit · resets {label} (UTC)", '')
                    due = datetime.fromtimestamp(found['resetAt'], timezone.utc)
                    self.assertEqual((due.month, due.day, due.hour), (month, day, hour))
                    self.assertEqual(execution._limit_fields(found), found)
            unparsed = execution.extract_limit('claude', "You've hit your monthly spend limit · resets Jan 1", '')
        self.assertEqual(unparsed, {'code': 'usage_limit_reached'})
