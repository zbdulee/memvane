"""Scale the real retention writer and Git evidence without wall-clock assertions.

The default class runs the contract at a small size; ``SourceRetentionScaleLarge``
repeats it at full size when ``MEMVANE_SCALE_TESTS=1`` (``npm run test:scale``).
"""
import collections
import math
import os
import subprocess
import unittest
from unittest.mock import patch

from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND
from memvane.wiki.pipeline.tests.integration.test_retention import source_receipt
from tests.support.case import FixtureCase
from tests.support.project import make_project
from tests.support.source_receipts import extract_sources


class SourceRetentionScale(FixtureCase):
    # Archive branches (each its own root tree), linked worktrees, expired receipts. The
    # expired receipts and the protected one fill whole pages: a short last page restarts
    # the sweep from the first key, so only a full last page ends it with 'empty'.
    BRANCHES, WORKTREES, EXPIRED = 40, 2, 191

    def test_t51_batches_many_distinct_trees_across_retention_passes(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        self.assertEqual((self.EXPIRED + 1) % receipts.PAGE_SIZE, 0)
        project = make_project(self.home, dirname='receipt-branches')
        script = []
        for index in range(self.BRANCHES):
            script.extend((f'commit refs/heads/archive-{index}',
                           'committer Fixture <fixture@example.invalid> 1 +0000',
                           'data 0', 'M 100644 inline docs/present.txt',
                           'data 4', f'{index:03}\n', ''))
        subprocess.run(['git', 'fast-import', '--quiet'], cwd=project.root,
                       input='\n'.join(script).encode(), capture_output=True, check=True, timeout=10)
        self.assertEqual(len(project.git('branch', '--list', 'archive-*').splitlines()), self.BRANCHES)
        project.write_note('docs/current.md', 'Current revision.\n')
        protected = source_receipt(project, 'docs/current.md')
        project.git('add', '--', 'docs/current.md')
        project.git('commit', '-qm', 'retain current source')
        for index in range(self.WORKTREES):
            project.git('worktree', 'add', '--detach', str(self.home / f'receipt-linked-{index}'), 'HEAD')
        expired = [f'docs/expired-{index:04}.md' for index in range(self.EXPIRED)]
        for index, rel in enumerate(expired):
            project.write_note(rel, f'Revision without a protected ref: {index}.\n')
        extract_sources(project, expired)
        for rel in expired:
            (project.root / rel).unlink()
        query_counts, removed, completed, reasons = [], 0, 0, []
        git = receipts.Budget.git

        def limit_queries(budget, root, args, **kwargs):
            if args[0] == 'cat-file':
                query_counts.append(kwargs.get('requests', b'').count(b'\0'))
            return git(budget, root, args, **kwargs)

        with patch.object(receipts.Budget, 'git', limit_queries), \
                patch.object(receipts.time, 'monotonic', return_value=0):
            for _ in range(8 * math.ceil(self.EXPIRED / receipts.PAGE_SIZE) + 40):
                with pipeline.open_pipeline(project.root) as ledger:
                    result = receipts.collect(ledger, project.root)
                    self.assertLessEqual(result['gitCalls'], 32)
                    self.assertLessEqual(result['removed'], 64)
                    removed += result['removed']
                    reasons.append(result['reason'])
                    completed += result['reason'] == 'complete'
                    if result['reason'] == 'empty':
                        break
                    if result['reason'] != 'complete':
                        self.assertEqual((result['removed'], result['reason']), (0, 'observation_over_budget'))
            else:
                self.fail(f'receipt sweep did not complete: removed {removed}, passes {collections.Counter(reasons)}')
        self.assertEqual((removed, completed), (self.EXPIRED, math.ceil(self.EXPIRED / receipts.PAGE_SIZE)))
        # One Git read covers every archive root tree and never exceeds 512 objects.
        self.assertGreaterEqual(max(query_counts), self.BRANCHES)
        self.assertLessEqual(max(query_counts), receipts.MAX_QUERIES)
        with pipeline.open_pipeline(project.root, readonly=True) as ledger:
            self.assertEqual(list(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)), [protected])


@unittest.skipUnless(os.environ.get('MEMVANE_SCALE_TESTS') == '1', 'requires MEMVANE_SCALE_TESTS=1 (npm run test:scale)')
class SourceRetentionScaleLarge(SourceRetentionScale):
    """Full size: 320 archive trees, 7 linked worktrees and 4,095 expired receipts (64 pages)."""
    BRANCHES, WORKTREES, EXPIRED = 320, 7, 4095
