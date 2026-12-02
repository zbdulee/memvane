import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from tests.support.case import FixtureCase
from tests.support.project import make_project
from tests.support.queue_files import replace_queue
from memvane.wiki.pipeline import api as pipeline


class GenerationWorkerEntryTests(FixtureCase):
    def test_builtin_worker_passes_source_limit_and_writes_card(self):
        self.check_generation('claude', 'codex', 'gpt-6.2-sol')

    def test_codex_job_can_generate_and_queue_claude_verification(self):
        self.check_generation('codex', 'claude', 'claude-haiku-5-5')

    def test_generation_cli_overrides_the_shared_choice(self):
        self.check_generation('claude', 'codex', 'gpt-6.2-sol', stage='codex')

    def test_generation_host_follows_the_job_host(self):
        self.check_generation('codex', 'codex', 'gpt-6-luna', stage='host', effort='low')

    def check_generation(self, origin, chosen, model, *, stage=None, effort='medium'):
        project = make_project(self.home, git=False)
        settings_path = self.home / '.config/memvane/extractor-settings.json'
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({
            'cli': 'claude' if stage is not None else chosen,
            'models': {chosen: model},
            'reasoningEffort': {chosen: {'generation': 'medium'}},
        }), encoding='utf-8')
        if stage is not None:
            from memvane.wiki.engines import api as engines
            with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(settings_path.parent.parent)}):
                engines.set_extractor_cli(stage, phase='generation', home=self.home)
        source = project.write_note('docs/source.md', 'Durable source facts.\n' + 'x' * 14000)
        queue = project.root / '.memvane/compile/source-queue.jsonl'
        queue.parent.mkdir(parents=True)
        job = {'ts': '2026-08-03T00:00:00Z', 'trigger': 'post_tool_source', 'engine': origin,
               'cwd': str(project.root), 'source': {'kind': 'file', 'path': 'docs/source.md',
                                                     'collection': project.raw_name}}
        replace_queue(queue, [job])
        log = self.tmp / 'fake-cli-args.json'
        fake = self.tmp / 'extractor-fake'
        fake.write_text('#!/usr/bin/env python3\nimport json,os,sys\n'
                        'open(os.environ["FIXTURE_ARG_LOG"],"a").write(json.dumps(sys.argv[1:])+"\\n")\n'
                        'print(json.dumps({"candidates":[{"title":"Dispatch Guard Decision",'
                        '"summary":"A durable synthetic project fact.","suggestedType":"decision",'
                        '"confidence":"high","targetPath":".memvane/wiki/decisions/dispatch-guard-decision.md"}]}))\n')
        fake.chmod(0o700)
        root = Path(__file__).resolve().parents[5]
        env = dict(os.environ, FIXTURE_ARG_LOG=str(log), XDG_CONFIG_HOME=str(settings_path.parent.parent))
        env[f'MEMVANE_EXTRACTOR_{chosen.upper()}_BIN'] = str(fake)
        if origin != chosen:
            env[f'MEMVANE_EXTRACTOR_{origin.upper()}_BIN'] = '/nonexistent/fixture-origin'
        result = subprocess.run([sys.executable, '-B', str(root / 'entry/run.py'), 'wiki-compile-worker',
                                 '--cwd', str(project.root), '--json', '--flush-all'],
                                text=True, capture_output=True, env=env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(log.exists(), result.stdout + result.stderr)
        args = json.loads(log.read_text().splitlines()[0])
        self.assertEqual(args[args.index('--model') + 1], model)
        if chosen == 'codex':
            self.assertIn('model_reasoning_effort=' + effort, args)
        else:
            self.assertEqual(args[args.index('--effort') + 1], effort)
        prompt = ' '.join(args)
        self.assertIn('SOURCE FILE: docs/source.md (truncated: true', prompt)
        self.assertIn('up to 120 lines and within the CARD BUDGET', prompt)
        self.assertIn('x' * (12000 - len('Durable source facts.\n')), prompt)
        self.assertNotIn('x' * (12001 - len('Durable source facts.\n')), prompt)
        self.assertTrue((project.wiki / 'decisions/dispatch-guard-decision.md').exists(), result.stdout)
        self.assertNotIn('missing_extractor', json.dumps(pipeline.log_rows(project.root, 'candidate')))
        with pipeline.open_pipeline(project.root, readonly=True) as ledger:
            queued = ledger.queued_jobs('verify', states=('queued',))
        self.assertEqual([row['payload']['engine'] for row in queued], [chosen])
