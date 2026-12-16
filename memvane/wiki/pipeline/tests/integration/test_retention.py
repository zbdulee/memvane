"""Retention of ledger rows (pipeline/retention.py), one test per state-table cell RT1-RT9."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from memvane.wiki.pipeline import api as pipeline, retention
from memvane.wiki.pipeline.schema import DDL_STATEMENTS
from memvane.wiki.pipeline.types import (DAY_NS, PIPELINE_APP_ID, PIPELINE_USER_VERSION,
                                         SOURCE_EXTRACTION_RESULT_KIND)
from tests.support.case import FixtureCase
from tests.support.project import make_project
from tests.support.source_receipts import extract_sources

NOW = 2_000_000_000.0
NOW_NS = int(NOW * 10**9)


class Clock:
    """Writers stamp rows with ``time.time_ns``/``time.time``; the test moves this clock."""

    def __init__(self, ns):
        self.ns = ns

    def __enter__(self):
        self._patches = [patch.object(time, 'time_ns', lambda: self.ns),
                         patch.object(time, 'time', lambda: self.ns / 10**9)]
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in self._patches:
            item.stop()


@contextlib.contextmanager
def git_clock(receipts):
    """Freeze the pass's summed wall time and give each real Git subprocess the capped budget as its timeout.

    Budget.git passes the remaining budget to subprocess as the timeout, so a frozen clock alone still times
    a slow Git out at 250 ms. With the cap injected a pass ends on its Git call count; a time-out is left
    only for a single Git process slower than MAX_SECONDS (4 s).
    """
    with patch.object(receipts.time, 'monotonic', return_value=0), \
            patch.object(receipts, 'SECONDS', receipts.MAX_SECONDS):
        yield


def source_receipt(project, rel):
    key, = extract_sources(project, [rel])
    return key


class RetentionTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root
        self.wiki = self.project.wiki
        self.wiki.mkdir(parents=True, exist_ok=True)

    def maintain(self, **kwargs):
        roots = kwargs.pop('source_roots', [self.root])
        with pipeline.open_pipeline(self.root) as store:
            return retention.maintain(store, wiki_root=self.wiki, source_roots=roots,
                                      now=lambda: NOW, **kwargs)

    def audit_ids(self, kind):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return [row['id'] for row in store.query_audit(kind)]

    def test_t53_checkout_aliases_protect_receipts_until_their_last_tree_is_gone(self):
        import unicodedata
        from memvane.wiki.pipeline.source_receipt_retention import collect

        project = make_project(self.home, dirname='tree-aliases')
        project.git('config', 'core.precomposeunicode', 'true')
        project.git('config', 'core.ignorecase', 'true')
        project.commit()
        rel = 'docs/' + unicodedata.normalize('NFD', 'éNote.md')
        note = project.write_note(rel, 'Recoverable through a checkout alias.\n')
        key = source_receipt(project, rel)
        oid = project.git('hash-object', '-w', '--', rel).strip()
        project.git('update-index', '--add', '--cacheinfo', f'100644,{oid},docs/ÉNOTE.md')
        project.git('tag', 'alias-tree', project.git('write-tree').strip())
        project.git('read-tree', 'HEAD')
        note.unlink()
        with pipeline.open_pipeline(project.root) as ledger:
            self.assertEqual(collect(ledger, project.root)['removed'], 0)
            self.assertIn(key, ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))
            project.git('tag', '-d', 'alias-tree')
            removed = sum(collect(ledger, project.root)['removed'] for _ in range(8))
            self.assertEqual(removed, 1)

    def test_t50_retention_reaps_old_revisions_while_the_path_remains(self):
        from memvane.wiki.pipeline.source_receipt_retention import collect

        project = make_project(self.home, dirname='receipt-retention')
        rel = 'docs/receipt.md'
        for revision in range(100):
            project.write_note(rel, f'Observed revision {revision}.\n')
            latest = source_receipt(project, rel)
        project.commit()
        with pipeline.open_pipeline(project.root) as ledger:
            reports = [collect(ledger, project.root) for _ in range(20)]
            self.assertEqual(sum(report['removed'] for report in reports), 99, reports)
            self.assertEqual(list(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)), [latest])

    def test_t50_attributes_without_a_content_filter_still_reap_old_revisions(self):
        from memvane.wiki.pipeline.source_receipt_retention import collect

        for attributes, kept in (('* text=auto\n', 1), ('*.md filter=fixture\n', 4)):
            with self.subTest(attributes=attributes):
                project = make_project(self.home, dirname=f'receipt-attributes-{kept}')
                project.write_note('.gitattributes', attributes)
                rel = 'docs/receipt.md'
                for revision in range(3):
                    project.write_note(rel, f'Old revision {revision}.\n')
                    source_receipt(project, rel)
                project.write_note(rel, 'Current revision with CRLF.\r\n')
                latest = source_receipt(project, rel)
                project.commit()
                with pipeline.open_pipeline(project.root) as ledger:
                    removed = sum(collect(ledger, project.root)['removed'] for _ in range(20))
                    rows = ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)
                self.assertEqual((removed, len(rows)), (4 - kept, kept))
                self.assertIn(latest, rows)

    def test_t50_attribute_blobs_are_read_in_bounded_chunks_with_their_trailers(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        gone = [f'd{index}/gone.md' for index in range(3)]
        git = receipts.Budget.git
        for tamper in (False, True):
            with self.subTest(tamper=tamper):
                project = make_project(self.home, dirname=f'receipt-attribute-chunks-{tamper}')
                for rel in gone:
                    project.write_note(rel, f'Extracted then deleted: {rel}.\n')
                keys = set(extract_sources(project, gone))
                for rel in gone:
                    (project.root / rel).unlink()
                # Two root trees per batch reach six distinct directory .gitattributes blobs.
                for branch in range(6):
                    for index in range(3):
                        project.write_note(f'd{index}/.gitattributes', f'*.md text=auto diff=b{branch}d{index}\n')
                    project.commit(f'branch {branch}')
                    project.git('branch', f'b{branch}')
                blob_calls = []

                def observed(budget, root, args, **kwargs):
                    data = git(budget, root, args, **kwargs)
                    if args[0] == 'cat-file' and b' blob ' in data.split(b'\n', 1)[0]:
                        blob_calls.append(len(kwargs['requests'].replace(b'\0', b'\n').split()))
                        if tamper:
                            data = data[:-1] + b'X'
                    return data

                with patch.object(receipts, 'MAX_QUERIES', 2), patch.object(receipts.Budget, 'git', observed):
                    reports, _ = self.sweep(project, 20, receipts)
                with pipeline.open_pipeline(project.root) as ledger:
                    kept = keys & set(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))
                reasons = {report['reason'] for report in reports}
                self.assertTrue(blob_calls)
                self.assertLessEqual(max(blob_calls), 2, blob_calls)
                self.assertEqual((kept == keys, 'observation_unproved' in reasons), (tamper, tamper), reports)

    def test_t50_crlf_checkout_of_a_mixed_line_ending_blob_keeps_its_receipt(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        rel = 'docs/mixed.md'
        for holder in ('tree', 'index'):
            with self.subTest(holder=holder):
                project = make_project(self.home, dirname=f'receipt-mixed-eol-{holder}')
                project.write_note('.gitattributes', '*.md text eol=crlf\n')
                project.commit()
                mixed = self.home / f'mixed-{holder}.bin'
                mixed.write_bytes(b'line1\r\nline2\n')
                blob = project.git('hash-object', '-w', '--no-filters', str(mixed)).strip()
                (project.root / 'docs').mkdir()
                project.git('update-index', '--add', '--cacheinfo', f'100644,{blob},{rel}')
                project.git('checkout', '--', rel)
                # Checkout wrote the blob's lone LF as CRLF: neither recorded OID names the blob.
                self.assertEqual((project.root / rel).read_bytes(), b'line1\r\nline2\r\n')
                key = source_receipt(project, rel)
                (project.root / rel).unlink()
                if holder == 'tree':
                    project.git('tag', 'mixed-tree', project.git('write-tree').strip())
                    project.git('read-tree', 'HEAD')
                reports, _ = self.sweep(project, 12, receipts)
                with pipeline.open_pipeline(project.root) as ledger:
                    self.assertIn(key, ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), reports)
                if holder == 'tree':
                    project.git('tag', '-d', 'mixed-tree')
                else:
                    project.git('read-tree', 'HEAD')
                reports, _ = self.sweep(project, 12, receipts)
                self.assertEqual(sum(report['removed'] for report in reports), 1, reports)

    def crlf_sweep(self, project, kept, gone, receipts):
        """Sweep to the end: ``kept`` receipts stay, ``gone`` ones go, and no pass holds or skips the page."""
        reports, _ = self.sweep(project, 6, receipts)
        with pipeline.open_pipeline(project.root) as ledger:
            rows = set(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))
        reasons = [report['reason'] for report in reports]
        self.assertEqual((rows & (kept | gone), sum(report['removed'] for report in reports)),
                         (kept, len(gone)), reports)
        self.assertFalse({'observation_over_budget', 'observation_unproved'} & set(reasons), reports)

    def crlf_receipts(self, project, bodies):
        for rel, body in bodies.items():
            (project.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (project.root / rel).write_bytes(body)
        return dict(zip(bodies, extract_sources(project, list(bodies))))

    def test_t50_checkout_blobs_too_large_to_convert_do_not_hold_the_page(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        for name, count, current in (('one-large', 1, 5 * 1024 * 1024), ('many-in-window', 48, 108 * 1024)):
            with self.subTest(name):
                project = make_project(self.home, dirname=f'receipt-crlf-{name}')
                bodies = {f'docs/n{index:02}.md': b'%02d receipt line\r\n' % index * (current // 18 if count > 1 else 1)
                          for index in range(count)}
                keys = set(self.crlf_receipts(project, bodies).values())
                project.write_note('docs/other.md', 'Extracted then deleted.\n')
                keys.add(source_receipt(project, 'docs/other.md'))
                (project.root / 'docs/other.md').unlink()
                for index, rel in enumerate(bodies):
                    # HEAD and the index hold different LF bytes at each CRLF receipt's path.
                    (project.root / rel).write_bytes(b'%02d current line\n' % index * (current // 18))
                project.commit()
                self.crlf_sweep(project, set(), keys, receipts)

    def test_t50_converted_blobs_are_read_within_their_byte_bounds(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        git = receipts.Budget.git
        for name, bounds in (('missing', {}), ('blob-bound', {'CONVERT_CHUNK_BYTES': 10}),
                             ('chunk-bound', {'CONVERT_CHUNK_BYTES': 14}), ('page-bound', {'CONVERT_PAGE_BYTES': 14}),
                             ('protected-elsewhere', {})):
            with self.subTest(name):
                project = make_project(self.home, dirname=f'receipt-crlf-{name}')
                keys = self.crlf_receipts(project, {'docs/a.md': b'line1\r\nline2\r\nend\r\n',
                                                     'docs/b.md': b'line3\r\nline4\r\nend\r\n'})
                project.write_note('docs/other.md', 'Extracted then deleted.\n')
                gone = {source_receipt(project, 'docs/other.md')}
                (project.root / 'docs/other.md').unlink()
                if name == 'protected-elsewhere':
                    # A branch holds the receipts' own bytes: no conversion needs reading.
                    project.commit()
                    project.git('branch', 'keep')
                # 14 bytes each: a lone-LF rewrite could reach the receipts' 19 bytes.
                (project.root / 'docs/a.md').write_bytes(b'other1\nother2\n')
                (project.root / 'docs/b.md').write_bytes(b'other3\nother4\n')
                project.commit()
                blobs = {project.git('rev-parse', f'HEAD:{rel}').strip().encode() for rel in keys}
                read = []

                def counted(budget, root, args, **kwargs):
                    if args[:3] == ['cat-file', '-z', '--batch'] and set(kwargs['requests'].split(b'\0')[:-1]) <= blobs:
                        read.append(14 * len(kwargs['requests'].split(b'\0')[:-1]))
                    return git(budget, root, args, **kwargs)

                if name == 'missing':
                    blob = project.git('rev-parse', 'HEAD:docs/a.md').strip()
                    (project.root / '.git/objects' / blob[:2] / blob[2:]).unlink()
                    kept, gone = {keys['docs/a.md']}, gone | {keys['docs/b.md']}
                elif name in ('blob-bound', 'protected-elsewhere'):
                    kept = set(keys.values())
                else:
                    # A blob over the call or page bound waits for a pass with room; each is then read.
                    kept, gone = set(), gone | set(keys.values())
                with patch.multiple(receipts, **bounds) if bounds else contextlib.nullcontext(), \
                        patch.object(receipts.Budget, 'git', counted):
                    self.crlf_sweep(project, kept, gone, receipts)
                self.assertLessEqual(max(read, default=0), 14 if name in ('chunk-bound', 'page-bound') else 28, read)
                self.assertEqual(bool(read), name not in ('blob-bound', 'protected-elsewhere'), read)

    def test_t51_output_over_the_bound_at_one_root_tree_unproves_the_page_at_once(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-output-one-tree')
        project.write_note('docs/gone.md', 'Extracted then deleted.\n')
        key = source_receipt(project, 'docs/gone.md')
        (project.root / 'docs/gone.md').unlink()
        project.commit()
        git = receipts.Budget.git

        def over(budget, root, args, **kwargs):
            if args[:3] == ['cat-file', '-z', '--batch']:
                raise receipts.OutputLimit('source_retention_fixture')
            return git(budget, root, args, **kwargs)

        with patch.object(receipts.Budget, 'git', over):
            reports, _ = self.sweep(project, 4, receipts)
        with pipeline.open_pipeline(project.root) as ledger:
            self.assertIn(key, ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))
        self.assertEqual([report['reason'] for report in reports], ['observation_unproved', 'empty'], reports)

    def test_t51_worktree_observation_resumes_after_the_git_budget(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-linked-worktrees')
        rel = 'docs/receipt.md'
        project.write_note(rel, 'Current content.\n')
        keep = source_receipt(project, rel)
        project.commit()
        checkouts = [self.home / f'receipt-checkout-{index}' for index in range(14)]
        for checkout in checkouts:
            project.git('worktree', 'add', '--detach', str(checkout), 'HEAD')
        project.write_note(rel, 'Only an index holds these bytes.\n')
        indexed = source_receipt(project, rel)
        (checkouts[-1] / rel).write_bytes((project.root / rel).read_bytes())
        project.git('-C', str(checkouts[-1]), 'add', '--', rel)
        (checkouts[-1] / rel).write_text('Current content.\n')
        project.write_note(rel, 'An untracked checkout holds these bytes.\n')
        live = source_receipt(project, rel)
        (checkouts[-2] / rel).write_bytes((project.root / rel).read_bytes())
        project.write_note(rel, 'No scope holds these bytes.\n')
        source_receipt(project, rel)
        project.git('checkout', 'HEAD', '--', rel)

        reports = []
        with git_clock(receipts):
            for _ in range(20):
                with pipeline.open_pipeline(project.root) as ledger:
                    report = receipts.collect(ledger, project.root)
                    reports.append(report)
                    self.assertLessEqual(report['gitCalls'], 32)
                    if report['removed']:
                        self.assertEqual(set(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)),
                                         {keep, indexed, live})
                        break
        self.assertEqual(sum(report['removed'] for report in reports), 1, reports)
        self.assertIn('observation_over_budget', {report['reason'] for report in reports})

    def sweep(self, project, passes, receipts):
        reports, limits = [], []
        with git_clock(receipts):
            for _ in range(passes):
                with pipeline.open_pipeline(project.root) as ledger:
                    reports.append(receipts.collect(ledger, project.root))
                    limits.append(json.loads(ledger.meta_get(receipts.PROGRESS) or '{}').get('queryLimit'))
                    self.assertLessEqual(reports[-1]['gitCalls'], receipts.MAX_GIT)
                if reports[-1]['reason'] == 'empty':
                    break
        return reports, limits

    def test_t51_call_cap_halves_the_tree_batch_until_the_sweep_completes(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-call-cap')
        gone = [f'd{index:02}/a/b/gone.md' for index in range(16)]
        for rel in gone:
            project.write_note(rel, f'Extracted then deleted: {rel}.\n')
        expired = set(extract_sources(project, gone))
        for rel in gone:
            (project.root / rel).unlink()
        for branch in range(12):
            for index in range(16):
                project.write_note(f'd{index:02}/a/b/keep.md', f'Branch {branch} directory {index}.\n')
            project.commit(f'branch {branch}')
            project.git('branch', f'b{branch}')
        # Four root trees x 16 paths read 64 new trees per level in 4-object calls: 49 calls.
        with patch.object(receipts, 'MAX_QUERIES', 4):
            reports, limits = self.sweep(project, 40, receipts)
        with pipeline.open_pipeline(project.root) as ledger:
            remaining = set(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))
        self.assertEqual((sum(report['removed'] for report in reports), remaining & expired), (16, set()), reports)
        self.assertEqual(reports[0]['reason'], 'observation_over_budget')
        self.assertLess(min(limit for limit in limits if limit is not None), 4, limits)

    def test_t51_output_limit_and_timeout_halve_the_batch_and_resume(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        git = receipts.Budget.git
        cases = (('timeout_once', TimeoutError, 1), ('output_once', receipts.OutputLimit, 1),
                 ('output_always', receipts.OutputLimit, None))
        for name, error, failures in cases:
            with self.subTest(name):
                project = make_project(self.home, dirname=f'receipt-{name}')
                gone = ['docs/a.md', 'docs/b.md']
                for rel in gone:
                    project.write_note(rel, f'Extracted then deleted: {rel}.\n')
                keys = set(extract_sources(project, gone))
                for rel in gone:
                    (project.root / rel).unlink()
                for branch in range(3):
                    project.write_note('docs/keep.md', f'Branch {branch}.\n')
                    project.commit(f'branch {branch}')
                    project.git('branch', f'b{branch}')
                raised = []

                def failing(budget, root, args, **kwargs):
                    if args[:3] == ['cat-file', '-z', '--batch'] and (failures is None or len(raised) < failures):
                        raised.append(args)
                        raise error('source_retention_fixture')
                    return git(budget, root, args, **kwargs)

                with patch.object(receipts, 'MAX_QUERIES', 2), patch.object(receipts.Budget, 'git', failing):
                    reports, limits = self.sweep(project, 12, receipts)
                with pipeline.open_pipeline(project.root) as ledger:
                    kept = keys & set(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))
                reasons = [report['reason'] for report in reports]
                self.assertEqual((reasons[0], limits[0]), ('observation_over_budget', 1), reports)
                if failures is None:
                    # One root tree still over the output bound: the page is kept and skipped.
                    self.assertEqual((kept, reasons[1:]), (keys, ['observation_unproved', 'empty']), reports)
                else:
                    self.assertEqual((kept, reasons[-1]), (set(), 'empty'), reports)

    def test_t51_a_path_deeper_than_the_git_budget_keeps_its_page_and_the_sweep_moves_on(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-deep-path')
        rel = '/'.join(f'l{depth:02}' for depth in range(28)) + '/gone.md'
        project.write_note(rel, 'Extracted then deleted far below the root.\n')
        key = source_receipt(project, rel)
        (project.root / rel).unlink()
        project.write_note(str(Path(rel).with_name('keep.md')), 'The directory chain stays.\n')
        project.commit()
        reports, _ = self.sweep(project, 12, receipts)
        with pipeline.open_pipeline(project.root) as ledger:
            self.assertIn(key, ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))
        reasons = [report['reason'] for report in reports]
        self.assertIn('observation_unproved', reasons)
        self.assertEqual(reasons[-1], 'empty', reasons)

    def test_t50_non_git_receipts_follow_the_files_under_every_source_root(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        other = self.home / 'other-source-root'
        other.mkdir()
        names = ('docs/live.md', 'docs/moved.md', 'docs/gone.md')
        for rel in names:
            self.project.write_note(rel, f'Non-Git source {rel}.\n')
        live, moved, gone = extract_sources(self.project, names)
        (other / 'docs').mkdir()
        (self.root / 'docs/moved.md').rename(other / 'docs/moved.md')
        (self.root / 'docs/gone.md').unlink()

        def rows():
            return set(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))

        with pipeline.open_pipeline(self.root) as ledger:
            self.assertEqual(receipts.collect(ledger, self.root)['reason'], 'nongit_roots_unknown')
            checked = receipts._checked_file

            def edited_during_observation(*args):
                # The same bytes again: only the stat stamp moves.
                (self.root / 'docs/live.md').write_text('Non-Git source docs/live.md.\n')
                return checked(*args)

            with patch.object(receipts, '_checked_file', side_effect=edited_during_observation):
                report = receipts.collect(ledger, self.root, source_roots=[self.root, other])
            self.assertEqual((report['reason'], rows()), ('observation_changed', {live, moved, gone}))
            report = receipts.collect(ledger, self.root, source_roots=[self.root, other])
            self.assertEqual((report['reason'], report['removed'], rows()), ('complete', 1, {live, moved}))
            # A short page wraps the sweep: the next pass sees the same two live receipts.
            report = receipts.collect(ledger, self.root, source_roots=[self.root, other])
            self.assertEqual((report['removed'], rows()), (0, {live, moved}))

    def test_t50_an_unproved_non_git_page_is_kept_and_the_sweep_moves_on(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        self.project.write_note('docs/gone.md', 'Non-Git source behind a link.\n')
        key = source_receipt(self.project, 'docs/gone.md')
        (self.root / 'docs/gone.md').unlink()
        alias = self.home / 'linked-root'
        alias.symlink_to(self.root)
        with pipeline.open_pipeline(self.root) as ledger:
            reasons = [receipts.collect(ledger, alias, source_roots=[alias])['reason'] for _ in range(2)]
            self.assertIn(key, ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND))
        self.assertEqual(reasons, ['observation_unproved', 'empty'])

    def test_t39_branch_round_trip_retains_receipts_until_the_revisions_disappear(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-branch-round-trip')
        project.write_note('docs/anchor.md', 'The parent tree exists on both branches.\n')
        project.git('add', '--', 'docs/anchor.md')
        project.git('commit', '-qm', 'shared parent')
        project.git('switch', '-qc', 'feature')
        keys = set()
        for index in range(20):
            path = f'docs/feature-{index}.md'
            project.write_note(path, f'Feature revision {index}.\n')
            keys.add(source_receipt(project, path))
        project.git('add', '--', 'docs')
        project.git('commit', '-qm', 'feature sources')
        with git_clock(receipts):
            for branch in ('main', 'feature', 'main'):
                project.git('switch', '-q', branch)
                with pipeline.open_pipeline(project.root) as ledger:
                    self.assertEqual(receipts.collect(ledger, project.root)['removed'], 0)
                    self.assertEqual(set(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)), keys)
            project.git('branch', '-D', 'feature')
            with pipeline.open_pipeline(project.root) as ledger:
                self.assertEqual(receipts.collect(ledger, project.root)['removed'], 20)
                self.assertEqual(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), {})

    def test_t39_receipt_replaced_by_the_writer_survives_the_delete_cas(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-retention-race')
        project.write_note('docs/anchor.md', 'Parent evidence on main.\n')
        project.git('add', '--', 'docs/anchor.md')
        project.commit(everything=False)
        rel = 'docs/raced.md'
        project.write_note(rel, 'A completed source revision.\n')
        key = source_receipt(project, rel)
        (project.root / rel).unlink()
        with pipeline.open_pipeline(project.root) as ledger, git_clock(receipts):
            original = ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key)
            prune = ledger.prune_suppressions

            def write_new_result(*args, **kwargs):
                payload = dict(original['payload'], outcome='terminal_failure')
                self.assertTrue(ledger.write_source_result(payload['source'], payload, expected=original))
                return prune(*args, **kwargs)

            with patch.object(ledger, 'prune_suppressions', side_effect=write_new_result):
                result = receipts.collect(ledger, project.root)
            self.assertEqual((result['reason'], result['removed']), ('complete', 0))
            surviving = ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key)
            self.assertEqual(surviving['payload']['outcome'], 'terminal_failure')
            self.assertEqual(receipts.collect(ledger, project.root)['removed'], 1)

    def test_t51_final_observation_rejects_a_new_ref_or_index_entry(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        manifest = receipts._manifest
        for scope in ('ref', 'index'):
            with self.subTest(scope=scope), git_clock(receipts):
                project = make_project(self.home, dirname='receipt-fence-' + scope)
                project.write_note('docs/anchor.md', 'Shared parent evidence.\n')
                project.git('add', '--', 'docs/anchor.md')
                project.commit(everything=False)
                rel = 'docs/raced.md'
                project.write_note(rel, 'The blob returns before the final observation.\n')
                key = source_receipt(project, rel)
                blob = project.git('hash-object', '-w', '--', rel).strip()
                (project.root / rel).unlink()
                visits = []

                def restore_during_manifest(root, budget):
                    visits.append(root)
                    if len(visits) == 2:
                        if scope == 'ref':
                            project.git('update-ref', 'refs/tags/raced', blob)
                        else:
                            project.git('update-index', '--add', '--cacheinfo', f'100644,{blob},{rel}')
                    return manifest(root, budget)

                with pipeline.open_pipeline(project.root) as ledger:
                    before = ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key)
                    with patch.object(receipts, '_manifest', side_effect=restore_during_manifest):
                        result = receipts.collect(ledger, project.root)
                    self.assertEqual((len(visits), result['reason'], result['removed']), (2, 'observation_changed', 0))
                    self.assertEqual(receipts.collect(ledger, project.root)['removed'], 0)
                    self.assertEqual(ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key), before)
                    if scope == 'ref':
                        project.git('update-ref', '-d', 'refs/tags/raced')
                    else:
                        project.git('update-index', '--force-remove', '--', rel)
                    self.assertEqual(receipts.collect(ledger, project.root)['removed'], 1)

    def test_t50_deadline_prevents_a_new_git_process_at_250_milliseconds(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-deadline')
        with patch.object(receipts.time, 'monotonic', side_effect=[0, 0.125, 0.250]), \
                patch.object(receipts.subprocess, 'run', wraps=subprocess.run) as command:
            budget = receipts.Budget()
            budget.git(project.root, ['rev-parse', '--show-toplevel'])
            with self.assertRaisesRegex(TimeoutError, 'source_retention_budget'):
                budget.git(project.root, ['rev-parse', '--show-toplevel'])
            self.assertEqual((budget.calls, command.call_count), (1, 1))
            self.assertAlmostEqual(command.call_args.kwargs['timeout'], 0.125)

    def test_t53_old_stash_reflog_keeps_the_exact_source_receipt(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-stash')
        rel = 'docs/receipt.md'
        project.write_note(rel, 'Committed content.\n')
        project.commit()
        project.write_note(rel, 'Old stashed revision.\n')
        key = source_receipt(project, rel)
        project.git('stash', 'push', '-m', 'old receipt')
        project.write_note(rel, 'New stashed revision.\n')
        project.git('stash', 'push', '-m', 'new receipt')
        with pipeline.open_pipeline(project.root) as ledger, git_clock(receipts):
            report = receipts.collect(ledger, project.root)
            self.assertEqual((report['removed'], report['reason']), (0, 'complete'), report)
            self.assertIsNotNone(ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key))
        project.git('stash', 'pop', 'stash@{1}')
        with pipeline.open_pipeline(project.root) as ledger:
            self.assertIsNotNone(ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key))

    def test_t53_untracked_stash_remote_and_tag_protect_until_the_last_scope_disappears(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        for number, scope in enumerate(('stash', 'refs/remotes/fixture/saved', 'refs/tags/saved')):
            with self.subTest(scope=scope), git_clock(receipts):
                project = make_project(self.home, dirname=f'receipt-scope-{number}')
                project.write_note('docs/anchor.md', 'Parent tree evidence.\n')
                project.git('add', '--', 'docs/anchor.md')
                project.commit(everything=False)
                rel = 'docs/recover.md'
                contents = 'The revision is present in just one saved scope.\n'
                project.write_note(rel, contents)
                key = source_receipt(project, rel)
                if scope == 'stash':
                    project.git('stash', 'push', '--include-untracked', '-m', 'save untracked revision', '--', rel)
                else:
                    project.git('switch', '-qc', 'temporary')
                    project.git('add', '--', rel)
                    project.commit(everything=False)
                    project.git('update-ref', scope, 'HEAD')
                    project.git('switch', '-q', 'main')
                    project.git('branch', '-D', 'temporary')
                self.assertFalse((project.root / rel).exists())
                with pipeline.open_pipeline(project.root) as ledger:
                    self.assertEqual(receipts.collect(ledger, project.root)['removed'], 0)
                    before = ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key)
                    self.assertIsNotNone(before)
                    if scope == 'stash':
                        project.git('stash', 'pop')
                    else:
                        project.git('restore', '--source=' + scope, '--', rel)
                        project.git('update-ref', '-d', scope)
                    self.assertEqual((project.root / rel).read_text(), contents)
                    self.assertEqual(receipts.collect(ledger, project.root)['removed'], 0)
                    self.assertEqual(ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key), before)
                    (project.root / rel).unlink()
                    self.assertEqual(receipts.collect(ledger, project.root)['removed'], 1)
                    self.assertIsNone(ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key))

    def test_rt1_audit_age_limit_per_kind(self):
        old, recent = NOW_NS - 91 * DAY_NS, NOW_NS - 29 * DAY_NS
        for stamp in (old, NOW_NS - 31 * DAY_NS, recent):
            with Clock(stamp):
                pipeline.audit_log(self.root, 'verify_log').append({'n': stamp})
                pipeline.audit_log(self.root, 'dedup_deleted').append({'n': stamp})
        self.maintain()
        self.assertEqual([r['n'] for r in pipeline.log_rows(self.root, 'verify_log')],
                         [NOW_NS - 31 * DAY_NS, recent])
        self.assertEqual([r['n'] for r in pipeline.log_rows(self.root, 'dedup_deleted')], [recent])

    def test_rt2_audit_row_limit_keeps_newest_and_same_second_rows_order_by_id(self):
        limits = {'default': (90 * DAY_NS, 4), 'dedup_deleted': (30 * DAY_NS, 2)}
        with Clock(NOW_NS):  # every row in the same second, same bytes
            for _ in range(7):
                pipeline.audit_log(self.root, 'candidate').append({'same': 1})
                pipeline.audit_log(self.root, 'dedup_deleted').append({'same': 1})
        before = self.audit_ids('candidate')
        with patch.object(retention, 'AUDIT_RETENTION', limits):
            self.maintain()
        self.assertEqual(self.audit_ids('candidate'), before[-4:])
        self.assertEqual(len(self.audit_ids('dedup_deleted')), 2)

    def test_rt3_interrupted_pass_resumes_to_the_same_result(self):
        def seed(root):
            with Clock(NOW_NS - 100 * DAY_NS):
                for i in range(3):
                    pipeline.audit_log(root, 'verify_log').append({'i': i})
            with pipeline.open_pipeline(root) as store, Clock(NOW_NS):
                for i in range(8):
                    store.append_generation({'targetPath': 'concepts/a.md', 'action': 'updated', 'i': i})
        seed(self.root)
        with patch.object(retention.RetentionMixin, 'prune_generations',
                          side_effect=sqlite3.OperationalError('crash')):
            report = self.maintain()
        self.assertEqual(report['stopped'], 'OperationalError')
        self.assertEqual(pipeline.log_rows(self.root, 'verify_log'), [])  # committed before the crash
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.all_generations()), 8)  # untouched
        self.maintain()
        other = make_project(self.home, name='ref', dirname='ref', git=False)
        seed(other.root)
        with pipeline.open_pipeline(other.root) as store:
            retention.maintain(store, wiki_root=other.wiki, source_roots=[other.root], now=lambda: NOW)
        with pipeline.open_pipeline(self.root, readonly=True) as a, \
                pipeline.open_pipeline(other.root, readonly=True) as b:
            self.assertEqual(a.all_generations(), b.all_generations())

    def test_rt4_generations_keep_newest_five_per_card_by_id(self):
        with pipeline.open_pipeline(self.root) as store, Clock(NOW_NS):
            for i in range(7):
                store.append_generation({'targetPath': 'concepts/a.md', 'action': 'updated', 'i': i})
            store.append_generation({'targetPath': 'concepts/b.md', 'action': 'created'})
            for _ in range(6):  # same bytes, same second, no target: grouped by canonical key
                store.append_generation({'canonicalKey': 'k', 'action': 'created'})
            store.append_generation({'action': 'created'})  # no identity at all: kept alone
        self.maintain()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            rows = store.all_generations()
        self.assertEqual([r['i'] for r in rows if r.get('targetPath') == 'concepts/a.md'], [2, 3, 4, 5, 6])
        self.assertEqual(sum(r.get('targetPath') == 'concepts/b.md' for r in rows), 1)
        self.assertEqual(sum(r.get('canonicalKey') == 'k' for r in rows), 5)
        self.assertEqual(sum(set(r) == {'action'} for r in rows), 1)

    def test_rt5_suppressions_go_only_when_the_source_is_proven_gone(self):
        other_root = self.home / 'raw-b'
        (other_root / 'docs').mkdir(parents=True)
        (other_root / 'docs/second.md').write_text('x')
        self.project.write_note('docs/kept.md', 'x')
        (self.wiki / 'concepts').mkdir(exist_ok=True)
        for name in ('a.md', 'b.md'):
            (self.wiki / 'concepts' / name).write_text('x')
        with Clock(NOW_NS - 400 * DAY_NS):  # age never deletes
            for key in ('docs/kept.md', 'docs/gone.md', 'docs/second.md', '../docs/gone.md', '/abs/gone.md'):
                self.assertTrue(pipeline.set_suppression(self.root, 'verify', key, 'h', {}))
            for key in ('concepts/a.md\nconcepts/b.md', 'concepts/a.md\nconcepts/missing.md'):
                self.assertTrue(pipeline.set_suppression(self.root, 'dedup', key, 'h:h', {}))
            # A compile supersession attempt is keyed by its source path, like a verify row.
            for key in ('docs/kept.md', 'docs/gone.md'):
                self.assertTrue(pipeline.set_suppression(self.root, 'supersession', key, 'h', {'outcome': 'settled'}))
        self.assertTrue(pipeline.set_suppression(self.root, 'verify', 'docs/kept.md', 'newer', {}))
        self.maintain(source_roots=[self.root, other_root])
        self.assertEqual(pipeline.suppressions(self.root, 'verify'),
                         {'docs/kept.md': 'newer', 'docs/second.md': 'h', '../docs/gone.md': 'h',
                          '/abs/gone.md': 'h'})
        self.assertEqual(set(pipeline.suppressions(self.root, 'dedup')), {'concepts/a.md\nconcepts/b.md'})
        self.assertEqual(set(pipeline.suppressions(self.root, 'supersession')), {'docs/kept.md', 'docs/gone.md'})

    def test_rt5_unknown_or_rewritten_suppressions_are_kept(self):
        self.assertTrue(pipeline.set_suppression(self.root, 'verify', 'docs/gone.md', 'h', {}))
        # No source roots (no selected route): nothing is proven gone.
        self.maintain(source_roots=[])
        self.assertIn('docs/gone.md', pipeline.suppressions(self.root, 'verify'))
        # Unreadable root: unknown, kept.
        real = Path.lstat

        def denied(path):
            if str(path).endswith('docs/gone.md'):
                raise PermissionError('denied')
            return real(path)
        with patch.object(Path, 'lstat', denied):
            self.maintain()
        self.assertIn('docs/gone.md', pipeline.suppressions(self.root, 'verify'))
        # Rewritten between the batch read and the delete: kept.
        with pipeline.open_pipeline(self.root) as store, Clock(NOW_NS):
            store.set_suppression('verify', 'docs/gone.md', 'h', {'pass': 'old'})
            batch = store.suppression_batch()
            store.set_suppression('verify', 'docs/gone.md', 'h', {'pass': 'new'})
            self.assertEqual(store.prune_suppressions(batch, batch), 0)
            self.assertEqual(store.get_suppression('verify', 'docs/gone.md')['payload'], {'pass': 'new'})

    def test_rt5_cursor_walks_suppressions_in_batches(self):
        for i in range(5):
            self.assertTrue(pipeline.set_suppression(self.root, 'verify', f'docs/gone{i}.md', 'h', {}))
        with patch.object(retention, '_PROOF_RETENTION_BATCH', 2):
            counts = []
            for _ in range(3):
                counts.append(self.maintain()['suppressions'])
        self.assertEqual(counts, [2, 2, 1])
        self.assertEqual(pipeline.suppressions(self.root, 'verify'), {})

    def test_rt6_cooldowns_keep_one_active_row_per_key(self):
        with Clock(NOW_NS - 10**9 * 3600):
            self.assertTrue(pipeline.set_cooldown(self.root, 'compile', 60))  # expired by NOW
        with Clock(NOW_NS):
            self.assertTrue(pipeline.set_cooldown(self.root, 'dedup_judge_engine', 600, key='codex'))
            self.assertTrue(pipeline.set_cooldown(self.root, 'dedup_judge_engine', 900, key='codex'))
        self.maintain()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.cooldowns('compile'), {})
            self.assertEqual(list(store.cooldowns('dedup_judge_engine')), ['codex'])

    def test_rt7_terminal_rows_go_after_thirty_days_and_open_rows_stay(self):
        old, recent = NOW_NS - 31 * DAY_NS, NOW_NS - DAY_NS
        source = lambda n: {'cwd': str(self.root), 'source': {'collection': 'raw', 'path': n + '.md'}, 'n': n}
        with pipeline.open_pipeline(self.root) as store:
            with Clock(old):
                store.append_jobs('source', [source('dropped-old'), source('queued-old')])
                ids = {r['payload']['n']: r['jobId'] for r in store.queued_jobs('source')}
                store.drop_jobs('source', [ids['dropped-old']], 'requeue_exhausted')
                # The older row of t/q.md is claimed, a newer row is reviewed, then the
                # interrupted claim returns the older row to the queue.
                store.append_jobs('verify', [{'targetPath': 't/q.md', 'n': 'queued-older'}])
                first = store.claim_verify_batch(1, 'tok-a', budget=1)['claimed']
            with Clock(old + 1):
                store.append_jobs('verify', [{'targetPath': 't/q.md', 'n': 'done-newer'}])
                store.append_jobs('verify', [{'targetPath': 't/x.md', 'n': 'done-alone'}])
                for row in store.claim_verify_batch(1, 'tok-b', budget=2)['claimed']:
                    self.assertTrue(store.finish_verify_job(row['jobId'], 'tok-b', 'done', 'kept'))
                self.assertEqual(store.release_verify_claim('tok-a'), len(first))
                store.enqueue_dedup_pair('a.md', 'b.md', 0.9)
                store.set_dedup_pair_state(store.dedup_pair_key('a.md', 'b.md'), 'done')
                store.put_backfill_checkpoint('d' * 64, {'stage': 'claimed'}, b'raw')
            with Clock(recent):
                store.append_jobs('source', [source('dropped-recent')])
                recent_id = [r['jobId'] for r in store.queued_jobs('source') if r['payload']['n'] == 'dropped-recent']
                store.drop_jobs('source', recent_id, 'requeue_exhausted')
        self.maintain()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            states = ('queued', 'claimed', 'done', 'dropped')
            compile_rows = [r['payload']['n'] for r in store.queued_jobs('source', states=states)]
            verify_rows = [r['payload']['n'] for r in store.queued_jobs('verify', states=states)]
            self.assertEqual(sorted(compile_rows), ['dropped-recent', 'queued-old'])
            # The newer done row still supersedes the older queued row, so it stays.
            self.assertEqual(sorted(verify_rows), ['done-newer', 'queued-older'])
            self.assertEqual(store.dedup_pairs(state='done'), [])
            self.assertIsNone(store.backfill_checkpoint('d' * 64))

    def test_rt7_settled_publish_txns_go_and_publishing_stays(self):
        target = self.wiki / 'concepts/card.md'
        target.parent.mkdir(exist_ok=True)
        with Clock(NOW_NS - 31 * DAY_NS):
            outcome = pipeline.publish_card(self.root, self.wiki, 'concepts/card.md', b'card\n')
        self.assertEqual(outcome.state, 'published')
        with pipeline.open_pipeline(self.root) as store, Clock(NOW_NS - 31 * DAY_NS):
            open_tx = store.begin_publish_txn('concepts/other.md', '.publish-x.tmp', 1, 'a' * 64)
        self.maintain()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            rows = store._conn.execute('SELECT tx_id, state FROM publish_txns').fetchall()
        self.assertEqual([(r['tx_id'], r['state']) for r in rows], [(open_tx, 'publishing')])

    def test_rt8_new_ledger_is_incremental_and_a_dev_ledger_is_converted_once(self):
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store._conn.execute('PRAGMA auto_vacuum').fetchone()[0], 2)
        self.assertEqual(self.maintain()['vacuum'], 'incremental')
        other = make_project(self.home, name='dev', dirname='dev', git=False)
        db = pipeline.pipeline_db_path(other.root)
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db), isolation_level=None)  # a database made before auto_vacuum
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute(f'PRAGMA application_id={PIPELINE_APP_ID}')
        conn.execute(f'PRAGMA user_version={PIPELINE_USER_VERSION}')
        for stmt in DDL_STATEMENTS:
            conn.execute(stmt)
        self.assertEqual(conn.execute('PRAGMA auto_vacuum').fetchone()[0], 0)
        conn.close()
        with pipeline.open_pipeline(other.root) as store:
            self.assertEqual(retention.maintain(store, wiki_root=other.wiki, source_roots=[],
                                                now=lambda: NOW)['vacuum'], 'converted')
            self.assertEqual(store._conn.execute('PRAGMA auto_vacuum').fetchone()[0], 2)

    def test_m1_checkout_absence_does_not_retire_verify_evidence(self):
        from memvane.wiki.pipeline.types import VERIFY_VERDICT_KIND

        card = self.project.wiki / 'concepts/gamma.md'
        card.parent.mkdir(parents=True, exist_ok=True)
        card.write_text('# Gamma\n', encoding='utf-8')
        self.assertFalse(retention.source_gone(
            VERIFY_VERDICT_KIND, '.memvane/wiki/concepts/gamma.md',
            wiki_root=self.project.wiki, source_roots=(self.project.root,),
        ))
        card.unlink()
        self.assertFalse(retention.source_gone(
            VERIFY_VERDICT_KIND, '.memvane/wiki/concepts/gamma.md',
            wiki_root=self.project.wiki, source_roots=(self.project.root,),
        ))

    # -- r4 P2-4: a pass whose Git processes outlast the budget still makes progress ------------
    def slow_sweep(self, project, receipts, seconds_per_call, passes, *, scopes=()):
        """Each Git process costs ``seconds_per_call`` of the module clock; real Git still answers."""
        clock, git = [0.0], receipts.Budget.git

        def slow(budget, *args, **kwargs):
            clock[0] += seconds_per_call
            return git(budget, *args, **kwargs)

        reports, budgets = [], []
        with patch.object(receipts.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(receipts.Budget, 'git', slow):
            for _ in range(passes):
                with pipeline.open_pipeline(project.root) as ledger:
                    for scope in scopes:
                        ledger.meta_set(scope, '{}')
                    scopes = ()
                    reports.append(receipts.collect(ledger, project.root))
                    budgets.append(ledger.meta_get('retention.sourceResultSeconds'))
        return reports, budgets

    def old_revisions(self, dirname, count):
        project = make_project(self.home, dirname=dirname)
        rel = 'docs/receipt.md'
        for revision in range(count):
            project.write_note(rel, f'Observed revision {revision}.\n')
            latest = source_receipt(project, rel)
        project.commit()
        return project, latest

    def test_r4_p2_4_a_slow_git_doubles_the_next_budget_until_a_page_completes(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project, latest = self.old_revisions('receipt-slow-git', 5)
        # 40 ms a process: one page needs more Git processes than 250 ms admits.
        reports, budgets = self.slow_sweep(project, receipts, 0.040, 8)
        reasons = [report['reason'] for report in reports]
        self.assertEqual(sum(report['removed'] for report in reports), 4, reports)
        self.assertIn('complete', reasons)
        stalled = reasons[:reasons.index('complete')]
        self.assertEqual(set(stalled), {'observation_over_budget'}, reports)
        self.assertLessEqual(len(stalled), 4, reports)
        self.assertEqual(budgets[0], str(receipts.SECONDS * 2))
        with pipeline.open_pipeline(project.root, readonly=True) as ledger:
            self.assertEqual(list(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)), [latest])

    def test_r4_p2_4_the_pass_budget_stops_at_its_cap_and_a_fast_pass_returns_it(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project, _latest = self.old_revisions('receipt-capped-git', 3)
        # Ten seconds a process: no budget fits, and the budget stays at its cap.
        reports, budgets = self.slow_sweep(project, receipts, 10.0, 8)
        self.assertEqual({report['reason'] for report in reports}, {'observation_over_budget'}, reports)
        self.assertEqual(budgets[-1], str(receipts.MAX_SECONDS))
        # A fast host completes the page, and each fast pass halves the budget back to its floor.
        reports, budgets = self.slow_sweep(project, receipts, 0.0, 8)
        self.assertEqual(sum(report['removed'] for report in reports), 2, reports)
        self.assertEqual(budgets[-1], str(receipts.SECONDS))

    def test_r4_p2_4_an_empty_sweep_prunes_a_dead_branch_scope_under_slow_git(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project = make_project(self.home, dirname='receipt-slow-sweep')
        project.commit()
        dead = 'discovery.fullProgress:fixture:refs/heads/gone'
        # 40 ms a process: the scope prune completes once the doubled budget admits one manifest.
        reports, _budgets = self.slow_sweep(project, receipts, 0.040, 4, scopes=(dead,))
        with pipeline.open_pipeline(project.root, readonly=True) as ledger:
            self.assertIsNone(ledger.meta_get(dead))
        self.assertEqual(reports[-1]['reason'], 'empty', reports)

    # -- r5 P2-1: the receipt sweep holds no card lock, and a call cap does not grow its budget ----
    def test_r5_p2_1_receipt_retention_runs_while_a_card_writer_takes_both_locks(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts
        from memvane.wiki.workspace import api as workspace

        project, latest = self.old_revisions('receipt-unlocked', 3)
        collect, free = receipts.collect, []

        def observe(store, root, **kwargs):
            # A card writer that does not wait takes both card locks while the Git sweep runs.
            try:
                with workspace.card_write_lock(root, blocking=False), workspace.mutation_lock(root, blocking=False):
                    free.append(True)
            except BlockingIOError:
                free.append(False)
            return collect(store, root, **kwargs)

        reports = []
        with patch.object(receipts, 'collect', side_effect=observe):
            for _ in range(4):
                with pipeline.open_pipeline(project.root) as store:
                    reports.append(retention.maintain(store, wiki_root=project.wiki, source_roots=[project.root],
                                                      now=lambda: NOW, project_root=project.root))
        self.assertEqual(free, [True] * 4)
        self.assertEqual(sum(report['receiptRetention']['removed'] for report in reports), 2, reports)
        with pipeline.open_pipeline(project.root, readonly=True) as ledger:
            self.assertEqual(list(ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)), [latest])

    def test_r5_p2_1_a_pass_stopped_by_its_git_call_cap_keeps_its_time_budget(self):
        from memvane.wiki.pipeline import source_receipt_retention as receipts

        project, _latest = self.old_revisions('receipt-call-capped', 3)
        with patch.object(receipts, 'MAX_GIT', 1), git_clock(receipts), pipeline.open_pipeline(project.root) as ledger:
            report = receipts.collect(ledger, project.root)
            budget = ledger.meta_get(receipts.BUDGET)
        self.assertEqual((report['reason'], report['removed'], budget), ('observation_over_budget', 0, None), report)
