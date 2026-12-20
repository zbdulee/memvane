"""A card the v1.1.17 compiler wrote needs no new extraction after the prompt templates change.

Cell C1 of docs/dev/progress-1.1.18-prompt-rules.md: the compile admission key and the source
result receipt hold no prompt template, so a full sync sweep reuses the released receipt.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.intake import api as intake
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config
from tests.support.wiki_handoff import released_cursor_writer, verify_rows

RELEASE = 'v1.1.17'
REPO = Path(__file__).resolve().parents[5]
SUMMARY = 'Release compatibility fixture keeps its durable claim.'


class PromptTemplateReceipts(FixtureCase):
    def test_release_compile_receipt_needs_no_new_extraction(self):
        project = make_project(self.home)
        rel = 'docs/topic.md'
        project.write_note(rel, SUMMARY + '\n')
        project.commit()
        install = build_install(self, project)
        decision = install.select()
        cfg = expanded(project, compile={'triggers': ['post_sync_source'], 'verify': {'enabled': False},
                                        'extractor': {'builtins': ['codex']}})
        use_config(self, project, cfg)
        bundle = self.home / RELEASE
        bundle.mkdir()
        archive = subprocess.run(['git', 'archive', RELEASE, 'memvane', 'entry', 'package.json', 'plugin.json',
                                  'plugin.yaml', '.codex-plugin', '.claude-plugin'],
                                 cwd=REPO, capture_output=True, check=True)
        subprocess.run(['tar', '-x', '-C', str(bundle)], input=archive.stdout, check=True)
        cursor = Path(released_cursor_writer(self, decision, 'path', ref=RELEASE)['path'])
        candidate = {'title': 'Topic', 'canonicalKey': 'topic', 'summary': SUMMARY,
                     'suggestedType': 'concept', 'confidence': 'high'}
        result = subprocess.run(
            [sys.executable, '-B', str(REPO / 'memvane/wiki/compile/tests/tagged_card_compile.py')],
            cwd=bundle, capture_output=True, text=True,
            env={**os.environ, 'PYTHONPATH': os.pathsep.join(map(str, (bundle, REPO)))},
            input=json.dumps({'root': str(project.root), 'config': cfg, 'path': rel, 'candidate': candidate}))
        self.assertEqual(result.returncode, 0, result.stderr)
        released = json.loads(result.stdout.splitlines()[-1])
        self.assertTrue(Path(released['source']).is_relative_to(bundle))
        self.assertEqual((released['calls'], released['rows']), ([rel], []))
        wiki = project.root / '.memvane/wiki'
        cards = sorted(wiki.rglob('*.md'))
        images = {path: path.read_bytes() for path in cards}
        self.assertTrue(any(SUMMARY in image.decode('utf-8') for image in images.values()))
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            receipts = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)
        self.assertEqual([row['payload']['outcome'] for row in receipts.values()], ['cards_written'])
        # The release queued the card's first review; that row is the release's, not new work.
        reviews = verify_rows(project.root)
        self.assertEqual([row['payload']['kind'] for row in reviews], ['review'])

        cursor.unlink()
        released_cursor_writer(self, decision, 'seed', ref=RELEASE)
        grant = intake.record_grant(decision, 'sync', engine='codex')
        self.assertTrue(intake.activate_grant(decision, 'sync', grant))
        queue = project.root / '.memvane/compile/source-queue.jsonl'
        args = argparse.Namespace(json=False, flush_all=True)
        with patch.object(engines, 'run_extractor') as adapter, \
                patch.object(worker, 'gather_similar_pages', return_value=[]):
            report = install.run_sync()['wikiDiscovery']
            self.assertEqual((report['mode'], report['receiptHits'], report.get('queued', 0)), ('full', 1, 0))
            self.assertEqual(worker._main_locked(args, project.root, cfg, cfg['compile'], queue,
                                                 workspace.selected(project.root)), 0)
            adapter.assert_not_called()
        self.assertEqual((workspace.read_queue(queue), verify_rows(project.root)), ([], reviews))
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source', states=('queued', 'claimed')), [])
            self.assertEqual(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), receipts)
        self.assertEqual(sorted(wiki.rglob('*.md')), cards)
        self.assertEqual({path: path.read_bytes() for path in cards}, images)
