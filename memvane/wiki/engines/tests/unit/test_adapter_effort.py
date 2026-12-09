import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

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
                patch.object(lib, 'resolve_bin', return_value='/synthetic/cli'), \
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
