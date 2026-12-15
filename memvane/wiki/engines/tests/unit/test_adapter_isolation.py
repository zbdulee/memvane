import contextlib
import io
import json
import os
import subprocess
import sys
from unittest.mock import Mock, patch

from tests.support.case import FixtureCase
from memvane.wiki.engines.extractors import claude_adapter, lib


class AdapterIsolationTests(FixtureCase):
    def test_builtin_publishes_not_started_only_before_any_cli_spawn(self):
        from memvane.runtime import api as runtime
        from memvane.kernel.resource_deferred import ResourceDeferred

        payload = {'source': {'path': 'docs/source.md', 'content': 'Fixture note.'},
                   '_qmd': {'reasoningEffort': {'requested': 'high'}}}
        child = Mock(pid=12345, returncode=2, stdout=None, stderr=None)
        child.communicate.return_value = ('', "unknown option '--effort'")
        child.poll.return_value = 2
        for code, error, reason in ((75, ResourceDeferred('admission'), 'admission'),
                                    (127, FileNotFoundError('fixture CLI'), 'cli_absent')):
            for started in (False, True):
                with self.subTest(code=code, started=started):
                    out = io.StringIO()
                    attempts = [child, error] if started else [error]
                    with patch.object(lib, 'read_payload', return_value=payload), \
                            patch.object(lib, 'resolve_bin', return_value=sys.executable), \
                            patch.object(runtime, 'provider', return_value=contextlib.nullcontext()), \
                            patch.object(runtime, 'provider_popen', side_effect=attempts) as spawn, \
                            contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        rc = lib.run_adapter('claude', 'UNUSED', claude_adapter.build_command,
                                             engine='claude', supports_effort=True)
                    self.assertEqual((rc, spawn.call_count), (code, len(attempts)))
                    self.assertEqual(out.getvalue(), '' if started else json.dumps(
                        {'_notStarted': {'version': 1, 'reason': reason}}) + '\n')

    def test_started_cli_cannot_supply_its_own_not_started_marker(self):
        from memvane.runtime import api as runtime

        for code, reason in ((75, 'admission'), (127, 'cli_absent')):
            with self.subTest(code=code):
                output = io.StringIO()
                child = Mock(pid=12345, returncode=code, stdout=None, stderr=None)
                child.communicate.return_value = (json.dumps({'_notStarted': {'version': 1, 'reason': reason}}), '')
                child.poll.return_value = code
                payload = {'source': {'path': 'docs/source.md', 'content': 'Fixture note.'}}
                with patch.object(lib, 'read_payload', return_value=payload), \
                        patch.object(lib, 'resolve_bin', return_value=sys.executable), \
                        patch.object(runtime, 'provider', return_value=contextlib.nullcontext()), \
                        patch.object(runtime, 'provider_popen', return_value=child) as spawn, \
                        contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                    actual = lib.run_adapter('claude', 'UNUSED', claude_adapter.build_command,
                                             engine='claude', supports_effort=True)
                self.assertEqual((actual, output.getvalue(), spawn.call_count), (code, '', 1))

    def test_path_resolution_prefers_path_then_fnm_then_explicit_override(self):
        preferred = self.home / 'bin'
        preferred.mkdir()
        fallback = self.home / '.local/share/fnm/node-versions/v99.0.0/installation/bin'
        fallback.mkdir(parents=True)
        for folder in (preferred, fallback):
            executable = folder / 'codex'
            executable.write_text('#!/bin/sh\nexit 0\n')
            executable.chmod(0o700)
        with patch.dict(os.environ, {'HOME': str(self.home), 'PATH': str(preferred)}, clear=True):
            self.assertEqual(lib.resolve_bin('codex', 'FIXTURE_OVERRIDE'), str(preferred / 'codex'))
            os.environ['PATH'] = str(self.home / 'missing')
            self.assertEqual(lib.resolve_bin('codex', 'FIXTURE_OVERRIDE'), str(fallback / 'codex'))
            os.environ['FIXTURE_OVERRIDE'] = '/explicit/codex'
            self.assertEqual(lib.resolve_bin('codex', 'FIXTURE_OVERRIDE'), '/explicit/codex')

    def test_extractor_override_prefers_new_name_and_accepts_legacy_name(self):
        with patch.dict(os.environ, {'QMD_EXTRACTOR_CODEX_BIN': '/legacy/codex'}, clear=True):
            self.assertEqual(lib.resolve_bin('codex', 'MEMVANE_EXTRACTOR_CODEX_BIN'), '/legacy/codex')
            os.environ['MEMVANE_EXTRACTOR_CODEX_BIN'] = '/current/codex'
            self.assertEqual(lib.resolve_bin('codex', 'MEMVANE_EXTRACTOR_CODEX_BIN'), '/current/codex')

    def test_binary_identity_uses_adapter_path_and_detects_replacement(self):
        directory = self.tmp / 'bin'
        directory.mkdir()
        executable = directory / 'codex'
        executable.write_text('#!/bin/sh\nexit 0\n')
        executable.chmod(0o700)
        with patch.dict(os.environ, {'PATH': str(directory)}, clear=True):
            first = lib.binary_identity('codex', 'FIXTURE_OVERRIDE', self.tmp)
            self.assertEqual(first[0], str(executable))
            self.assertEqual(lib.binary_identity('codex', 'FIXTURE_OVERRIDE', self.tmp), first)
            replacement = directory / 'replacement'
            replacement.write_bytes(executable.read_bytes())
            replacement.chmod(0o700)
            replacement.replace(executable)
            current = lib.binary_identity('codex', 'FIXTURE_OVERRIDE', self.tmp)
            self.assertEqual(current[0], first[0])
            self.assertNotEqual(current[1], first[1])

    def test_adapter_checks_executable_identity_at_launch(self):
        from memvane.runtime import api as runtime

        executable = self.tmp / 'codex'
        replacement = self.tmp / 'replacement'
        for file in (executable, replacement):
            file.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            file.chmod(0o700)
        with patch.dict(os.environ, {'PATH': str(self.tmp), 'FIXTURE_OVERRIDE': ''}):
            command, snapshot = lib._adapter_binary('codex', 'FIXTURE_OVERRIDE')
            self.assertEqual(lib.binary_identity('codex', 'FIXTURE_OVERRIDE', self.tmp)[0], command)

            def replace_at_launch(_argv, *, before_launch, **_options):
                replacement.replace(executable)
                before_launch()
                self.fail('Provider launch must reject the changed file')

            with patch.object(runtime, 'provider_popen', side_effect=replace_at_launch) as spawn:
                self.assertEqual(lib._run_isolated_admitted([command], 10, executable_snapshot=snapshot),
                                 (None, lib.CLI_ABSENT, ''))
            spawn.assert_called_once()

    def test_audit_records_child_identity_without_prompt_or_stderr(self):
        from memvane.runtime import api as runtime
        for code in (0, -9):
            with self.subTest(code=code):
                child = Mock(pid=12345, returncode=code, stdout=None, stderr=None)
                child.communicate.return_value = ('{"candidates":[]}', 'PRIVATE_CREDENTIAL')
                child.poll.return_value = code
                stderr = io.StringIO()
                with patch.object(runtime, 'provider_popen', return_value=child) as spawn, \
                        contextlib.redirect_stderr(stderr):
                    out, status, private = lib._run_isolated_admitted(['/synthetic/cli', 'PRIVATE_PROMPT'], 10)
                self.assertEqual(status, code)
                self.assertEqual(private, 'PRIVATE_CREDENTIAL')
                self.assertEqual(spawn.call_args.kwargs['env']['QMD_SANDBOX'], '1')
                audit = json.loads(stderr.getvalue())
                self.assertEqual(audit['event'], 'extractor_cli_exit')
                self.assertEqual(audit['pid'], 12345)
                self.assertEqual(audit['childReturncode'], code)
                self.assertEqual(audit['signal'], 'SIGKILL' if code == -9 else None)
                self.assertNotIn('PRIVATE_PROMPT', stderr.getvalue())
                self.assertNotIn('PRIVATE_CREDENTIAL', stderr.getvalue())
                self.assertEqual(out, '{"candidates":[]}')

    def test_timeout_has_own_cleanup_origin(self):
        from memvane.runtime import api as runtime
        from memvane.kernel import process
        child = Mock(pid=12345, returncode=-9, stdout=None, stderr=None)
        child.communicate.side_effect = [subprocess.TimeoutExpired('synthetic', 1), ('', '')]
        child.poll.return_value = -9
        stderr = io.StringIO()
        with patch.object(runtime, 'provider_popen', return_value=child), \
                patch.object(process, 'stop_owned') as stop, contextlib.redirect_stderr(stderr):
            _, status, _ = lib._run_isolated_admitted(['/synthetic/cli'], 1)
        self.assertEqual(status, 124)
        stop.assert_called_once_with(child)
        audit = json.loads(stderr.getvalue())
        self.assertTrue(audit['timedOut'])
        self.assertEqual(audit['terminationOrigin'], 'adapter_timeout')
