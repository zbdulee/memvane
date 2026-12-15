"""The discovery cursor can remain unwritable across a source backlog.

The default class runs each contract at a small size; ``DiscoveryGrantScaleLarge``
repeats it at full size when ``MEMVANE_SCALE_TESTS=1`` (``npm run test:scale``).
"""
import argparse
import collections
import json
import os
import unittest
from unittest.mock import patch

from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.intake import api as intake
from memvane.wiki.intake import wiki_discovery
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND
from memvane.wiki.workspace import api as workspace, types as workspace_types
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.source_receipts import extract_sources
from tests.support.settings_fake import expanded, use_config
from tests.support.wiki_handoff import released_cursor_writer, verify_rows


class DiscoveryGrantScale(FixtureCase):
    # Paid batch per grant; U08 free receipts; U15 free and paid sources (two grants);
    # U26 free pages and paid batches of an unwritable cursor.
    BATCH, U08_FREE, U15_SIZES, U26_PAGE, U26_PAGES, U26_BATCHES = 5, 49, (10, 6), 20, 2, 4

    def test_u08_missing_cursor_reuses_every_exact_receipt_and_extracts_the_single_miss(self):
        self.assert_bounded_recovery('missing', free_count=self.U08_FREE, paid_count=1, reverify=False, damaged=False)

    def test_u15_unwritable_cursor_recovers_new_cards_in_two_grants(self):
        free_count, paid_count = self.U15_SIZES
        self.assertEqual(-(-paid_count // self.BATCH), 2)
        self.assert_bounded_recovery('damaged', free_count=free_count, paid_count=paid_count, reverify=True, damaged=True)

    def assert_bounded_recovery(self, dirname, *, free_count, paid_count, reverify, damaged):
        batch_size = self.BATCH
        project = make_project(self.home, dirname=dirname)
        free = [f'docs/a-{index:04d}.md' for index in range(free_count)]
        paid = [f'docs/z-{index:04d}.md' for index in range(paid_count)]
        for index, rel in enumerate(free + paid):
            project.write_note(rel, f'Unique field notes for observation number {index}.\n')
        project.git('add', '--', 'docs', '.memvane/settings.json')
        project.commit(everything=False)
        install = build_install(self, project)
        cfg = expanded(project, compile={'triggers': ['post_sync_source'], 'verify': {'enabled': reverify},
                                       'budget': {'extractorPerRun': batch_size, 'verifyPerRun': batch_size},
                                       'extractor': {'builtins': ['codex']}})
        use_config(self, project, cfg)
        selected = workspace.selected(project.root)
        cursor = project.root / released_cursor_writer(self, selected[0], 'path')['path']
        cursor.unlink()
        if damaged:
            cursor.mkdir()
        queue = workspace.safe_queue_path(project.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        extract_sources(project, free)

        def sync():
            bound = workspace.selected(project.root)[0]
            grant = intake.record_grant(bound, 'sync', engine='codex')
            self.assertTrue(intake.activate_grant(bound, 'sync', grant))
            return install.run_sync()['wikiDiscovery']

        extraction, reviews = [], []

        def invoke(_argv, payload, _timeout, _root):
            if payload.get('task') == 'verify':
                source, = payload['sources']
                rel = source['path']
                reviews.append(rel)
                quote = (project.root / rel).read_text().strip()
                return {'verdict': 'pass', 'reasons': [],
                        'claims': [{'claim': quote, 'quote': quote, 'supported': True}]}, None, 0
            rel = payload['source']['path']
            extraction.append(rel)
            if not reverify:
                return {'candidates': []}, None, 0
            slug = rel.rsplit('/', 1)[1].removesuffix('.md')
            return {'candidates': [{'title': 'Field record ' + slug, 'canonicalKey': 'field-record-' + slug,
                                    'summary': (project.root / rel).read_text().strip(),
                                    'suggestedType': 'concept', 'confidence': 'high'}]}, None, 0

        args = argparse.Namespace(json=False, flush_all=True)
        with patch.object(engines, 'run_extractor', side_effect=invoke), \
                patch.object(worker, 'gather_similar_pages', return_value=[]), \
                patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': str(batch_size)}):
            if damaged:
                with patch.object(wiki_discovery, 'MAX_PENDING', free_count):
                    first = sync()
                self.assertEqual((first.get('queued', 0), first['receiptHits'], first['cursorWrite'], first['overflow']),
                                 (0, free_count, 'retry', paid_count))
            for offset in range(0, len(paid), batch_size):
                report = sync()
                batch = paid[offset:offset + batch_size]
                self.assertEqual(report['queued'], len(batch))
                if not damaged:
                    self.assertEqual((report['rediscoveredRevisions'], report['receiptHits']),
                                     (free_count + paid_count, free_count))
                self.assertEqual([row['source']['path'] for _, row in workspace.read_queue(queue)], batch)
                worker._main_locked(args, project.root, cfg, cfg['compile'], queue, workspace.selected(project.root))
                self.assertEqual(workspace.read_queue(queue), [])
            if not damaged:
                cursor.unlink()
            for _ in range(2):
                self.assertEqual(sync().get('queued', 0), 0)
        self.assertEqual(collections.Counter(extraction), collections.Counter(paid))
        self.assertCountEqual(reviews, paid if reverify else [])
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            written = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)
            self.assertEqual(len(written), free_count + paid_count)
            self.assertEqual(store.queued_jobs('source'), [])
        self.assertEqual(verify_rows(project.root), [])
        if damaged:
            self.assertTrue(cursor.is_dir())

    def test_u26_unwritable_cursor_exhausts_every_paid_batch_after_the_free_pages(self):
        page, batch_size, batches = self.U26_PAGE, self.BATCH, self.U26_BATCHES
        project = make_project(self.home, dirname='grant-scale')
        free = [f'docs/a-{index:04d}.md' for index in range(page * self.U26_PAGES)]
        paid = [f'docs/z-{index:04d}.md' for index in range(batch_size * batches)]
        self.assertEqual(len(paid), page)
        for rel in free + paid:
            project.write_note(rel, f'Fixture evidence for {rel}.\n')
        project.git('add', '--', 'docs', '.memvane/settings.json')
        project.commit(everything=False)
        install = build_install(self, project)
        cfg = expanded(project, compile={'triggers': ['post_sync_source'], 'verify': {'enabled': False},
                                       'budget': {'extractorPerRun': batch_size}, 'extractor': {'builtins': ['codex']}})
        use_config(self, project, cfg)
        selected = workspace.selected(project.root)
        branch = project.git('symbolic-ref', 'HEAD').strip()
        progress_key = f'discovery.fullProgress:{selected[0]["scopeId"]}:{branch}'
        cursor = project.root / released_cursor_writer(self, selected[0], 'path')['path']
        cursor.unlink()
        cursor.mkdir()
        queue = workspace.safe_queue_path(project.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        extract_sources(project, free)

        def accepted_sync():
            current = workspace.selected(project.root)[0]
            grant = intake.record_grant(current, 'sync', engine='codex')
            self.assertTrue(intake.activate_grant(current, 'sync', grant))
            return install.run_sync()['wikiDiscovery']

        calls = []

        def extract(_argv, payload, _timeout, _root):
            calls.append(payload['source']['path'])
            return {'candidates': []}, None, 0

        args = argparse.Namespace(json=False, flush_all=True)
        with patch.object(engines, 'run_extractor', side_effect=extract), \
                patch.object(worker, 'gather_similar_pages', return_value=[]), \
                patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': str(batch_size)}):
            with patch.object(wiki_discovery, 'MAX_PENDING', page):
                for index in range(self.U26_PAGES):
                    report = accepted_sync() if index == 0 else install.run_sync()['wikiDiscovery']
                    self.assertEqual((report.get('queued', 0), report['receiptHits'], report['cursorWrite']),
                                     (0, page, 'retry'))
                    with pipeline.open_pipeline(project.root, readonly=True) as store:
                        self.assertEqual(json.loads(store.meta_get(progress_key))['afterKey'],
                                         f'{project.raw_name}/{free[(index + 1) * page - 1]}')
            for index in range(batches):
                report = install.run_sync()['wikiDiscovery'] if index == 0 else accepted_sync()
                self.assertEqual((report['queued'], report['cursorWrite']), (batch_size, 'retry'))
                self.assertEqual(report['receiptHits'], 0)
                with pipeline.open_pipeline(project.root, readonly=True) as store:
                    after = json.loads(store.meta_get(progress_key))['afterKey']
                expected = f'{project.raw_name}/{paid[batch_size * (index + 1) - 1]}' if index < batches - 1 else ''
                self.assertEqual(after, expected)
                self.assertEqual(worker._main_locked(args, project.root, cfg, cfg['compile'], queue,
                                                      workspace.selected(project.root)), 0)
                self.assertEqual(len(calls), batch_size * (index + 1))
            for _ in range(2):
                report = accepted_sync()
                self.assertEqual((report.get('queued', 0), report['cursorWrite'], report['receiptHits']),
                                 (0, 'retry', len(free) + len(paid)))
        self.assertEqual(collections.Counter(calls), collections.Counter(paid))
        self.assertEqual((verify_rows(project.root), list(project.wiki.rglob('*.md'))), ([], []))
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source'), [])
            self.assertEqual(len(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)), len(free) + len(paid))
        self.assertTrue(cursor.is_dir())


@unittest.skipUnless(os.environ.get('MEMVANE_SCALE_TESTS') == '1', 'requires MEMVANE_SCALE_TESTS=1 (npm run test:scale)')
class DiscoveryGrantScaleLarge(DiscoveryGrantScale):
    """Full size: 499 receipts and one miss, 100 free and 60 paid, 2,000 free keys and 20 batches of 50."""
    BATCH, U08_FREE, U15_SIZES, U26_PAGE, U26_PAGES, U26_BATCHES = 50, 499, (100, 60), 1000, 2, 20
