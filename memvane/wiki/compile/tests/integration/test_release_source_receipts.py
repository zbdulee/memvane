"""A release's completed queue rows provide no current source result receipt.

U02 runs at a small size here; ``ReleasedSourceReceiptsLarge`` repeats it at
full size when ``MEMVANE_SCALE_TESTS=1`` (``npm run test:scale``).
"""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import unittest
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
from tests.support.wiki_handoff import released_cursor_writer, released_source_batch, verify_rows


class ReleasedSourceReceipts(FixtureCase):
    # U02: released sources and the paid batch per grant (sources / batch grants).
    SOURCES, BATCH = 60, 10

    def test_u02_release_empty_extractions_are_rediscovered_once_then_only_an_edit_is_paid(self):
        size, batch_size = self.SOURCES, self.BATCH
        project = make_project(self.home)
        sources = [f'docs/notes-{i:03d}.md' for i in range(size)]
        for path in sources:
            project.write_note(path, f'Original source for {path}.\n')
        project.commit()
        install = build_install(self, project)
        decision = install.select()
        cfg = expanded(project, compile={'triggers': ['post_sync_source'], 'verify': {'enabled': False},
                                        'extractor': {'builtins': ['codex']}, 'budget': {'extractorPerRun': batch_size}})
        use_config(self, project, cfg)
        cursor = Path(released_cursor_writer(self, decision, 'path')['path'])
        cursor.unlink()
        released_cursor_writer(self, decision, 'seed')
        released_source_batch(self, project, cfg, sources)
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            self.assertEqual(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), {})

        def sync():
            route = install.select()
            grant = intake.record_grant(route, 'sync', engine='codex')
            self.assertTrue(intake.activate_grant(route, 'sync', grant))
            return install.run_sync()['wikiDiscovery']

        args = argparse.Namespace(json=False, flush_all=True)
        queue = project.root / '.memvane/compile/source-queue.jsonl'
        extraction, reviews = [], []
        changed = 'A second revision worth publishing.'

        def invoke(_argv, payload, _timeout, _root):
            if payload.get('task') == 'verify':
                reviews.append(payload['sources'][0]['path'])
                return {'verdict': 'pass', 'reasons': [],
                        'claims': [{'claim': changed, 'quote': changed, 'supported': True}]}, None, 0
            rel = payload['source']['path']
            extraction.append(rel)
            if len(extraction) <= len(sources):
                return {'candidates': []}, None, 0
            return {'candidates': [{'title': 'Edited source', 'canonicalKey': 'edited-source',
                                    'summary': changed, 'suggestedType': 'concept', 'confidence': 'high'}]}, None, 0

        def compile_batch():
            self.assertEqual(worker._main_locked(args, project.root, cfg, cfg['compile'], queue,
                                                 workspace.selected(project.root)), 0)
            self.assertEqual(workspace.read_queue(queue), [])

        with patch.object(engines, 'run_extractor', side_effect=invoke), \
                patch.object(worker, 'gather_similar_pages', return_value=[]), \
                patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': str(batch_size)}):
            for batch in range(size // batch_size):
                report = sync()
                self.assertEqual(report['queued'], batch_size)
                if batch == 0:
                    self.assertEqual((report['mode'], report['rediscoveredRevisions'], report['receiptHits']),
                                     ('full', size, 0))
                compile_batch()
            self.assertEqual(Counter(extraction), Counter(sources))
            self.assertEqual(reviews, [])
            with pipeline.open_pipeline(project.root, readonly=True) as store:
                outcomes = [r['payload']['outcome'] for r in store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()]
                self.assertEqual(outcomes, ['no_candidates'] * len(sources))
            cursor.unlink()
            report = sync()
            # The first full sweep already handed off its first batch of keys.
            # Delta passes settled the remaining jobs while the cursor was writable.
            self.assertEqual((report['mode'], report['rediscoveredRevisions'], report['receiptHits'],
                              report.get('queued', 0)), ('full', size, size - batch_size, 0))
            cursor.unlink()
            complete = sync()
            self.assertEqual((complete['receiptHits'], complete.get('queued', 0)), (size, 0))
            project.write_note(sources[0], changed + '\n')
            cfg['compile']['verify']['enabled'] = True
            self.assertEqual(sync()['queued'], 1)
            compile_batch()
            self.assertEqual((extraction[size:], reviews), ([sources[0]], [sources[0]]))
            self.assertEqual(sync().get('queued', 0), 0)
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            outcomes = Counter(r['payload']['outcome'] for r in store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values())
            self.assertEqual(outcomes, {'no_candidates': size, 'cards_written': 1})
        self.assertEqual(verify_rows(project.root), [])

    def test_u22_release_executes_an_existing_job_and_current_full_sweep_reuses_the_receipt(self):
        project = make_project(self.home)
        rel = 'docs/topic.md'
        note = project.write_note(rel, 'Release compatibility fixture.\n')
        project.commit()
        install = build_install(self, project)
        decision = install.select()
        cfg = expanded(project, compile={'triggers': ['post_sync_source'], 'verify': {'enabled': False},
                                        'extractor': {'builtins': ['codex']}})
        use_config(self, project, cfg)
        queue = project.root / '.memvane/compile/source-queue.jsonl'
        args = argparse.Namespace(json=False, flush_all=True)
        record = intake.source_record(str(note), str(project.root), str(project.root), cfg, 'codex',
                                      trigger='post_sync_source')
        self.assertIsNotNone(record)
        intake.append_source_jobs(queue, [record])
        with patch.object(engines, 'run_extractor', return_value=({'candidates': []}, None, 0)) as adapter:
            worker._main_locked(args, project.root, cfg, cfg['compile'], queue, workspace.selected(project.root))
        self.assertEqual(adapter.call_count, 1)
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            before = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)
            self.assertEqual(len(before), 1)
        cursor = Path(released_cursor_writer(self, decision, 'path')['path'])
        intake.append_source_jobs(queue, [record])
        released_source_batch(self, project, cfg, [rel], existing=True)
        cursor.unlink()
        released_cursor_writer(self, decision, 'seed')
        grant = intake.record_grant(decision, 'sync', engine='codex')
        self.assertTrue(intake.activate_grant(decision, 'sync', grant))
        report = install.run_sync()['wikiDiscovery']
        self.assertEqual((report['mode'], report['receiptHits'], report.get('queued', 0)), ('full', 1, 0))
        self.assertEqual((workspace.read_queue(queue), verify_rows(project.root)), ([], []))
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            self.assertEqual(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), before)


@unittest.skipUnless(os.environ.get('MEMVANE_SCALE_TESTS') == '1', 'requires MEMVANE_SCALE_TESTS=1 (npm run test:scale)')
class ReleasedSourceReceiptsLarge(ReleasedSourceReceipts):
    """U02 at full size: 500 released sources in 10 grants of 50."""
    SOURCES, BATCH = 500, 50
    # U22 has no size; the default class runs it.
    test_u22_release_executes_an_existing_job_and_current_full_sweep_reuses_the_receipt = None
