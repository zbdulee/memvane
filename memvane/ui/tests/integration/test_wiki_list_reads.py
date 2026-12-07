"""Wiki list reads over a large card set: card digests, verify rows and the released reader.

Same install fixture as ``test_wiki_api`` (its ``setUp``); cards come from the
project fixture's card writer and ledger rows from the released writers.
Every assertion is on counts, read paths and DTO equality.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

from memvane.ui import wiki_adapters
from memvane.ui.tests.integration import test_wiki_api as base
from memvane.ui.tests.tagged_bundles import old_bundle
from tests.support.case import scaled


class WikiListReadTests(base.WikiFixtureCase):
    def _bulk_cards(self, count=40):
        """``count`` more cards (every fourth generated); returns the rel of each generated one."""
        generated = []
        for index in range(count):
            status = 'generated' if index % 4 == 0 else 'verified'
            self.project.write_card(f'bulk/c{index:02d}.md', title=f'C{index}', body=f'Bulk {index}.\n',
                                    status=status)
            if status == 'generated':
                generated.append(f'bulk/c{index:02d}.md')
        return generated

    def _list_reads(self, **kwargs):
        """``(view, [(wiki rel, bytes asked)])`` of one list; the generated-prefix file check is never run."""
        from memvane.ui import wiki_card_digest
        with mock.patch.object(wiki_card_digest, 'read_proved', wraps=wiki_card_digest.read_proved) as spy, \
                mock.patch.object(wiki_adapters, '_quick_is_generated', side_effect=AssertionError):
            view = self.list(**kwargs)
        return view, [(str(call.args[0]).split('/.memvane/wiki/')[1], call.args[2]) for call in spy.call_args_list]

    def _cache(self, racy):
        from memvane.ui import wiki_card_digest
        wiki_card_digest.clear()
        self.addCleanup(wiki_card_digest.clear)
        return mock.patch.object(wiki_card_digest, 'RACY_SECONDS', racy)

    def test_list_rereads_only_cards_whose_change_identifier_moved(self):
        from memvane.ui import wiki_card_digest
        generated = self._bulk_cards()
        rels = [rel for rel, _ in wiki_adapters._scan_cards(self.project.root)[0]]
        head, whole = wiki_card_digest.HEAD_BYTES, wiki_adapters.CARD_LIMIT + 1
        # limit 5: the first six listed cards are read whole, after them only generated-head cards.
        matched = [f'bulk/c{index:02d}.md' for index in range(6)]
        matched += [rel for rel in generated if rel not in matched] + ['concepts/beta.md', 'concepts/long.md']
        expected = sorted([(rel, head) for rel in rels] + [(rel, whole) for rel in matched])
        # A card changed inside the racy window is never kept: every list reads it again.
        with self._cache(float('inf')):
            first, read = self._list_reads(limit=5)
            self.assertEqual(sorted(read), expected)
            self.assertEqual(sorted(self._list_reads(limit=5)[1]), expected)
        with self._cache(-1.0):
            cold, read = self._list_reads(limit=5)
            self.assertEqual((sorted(read), cold), (expected, first))
            warm, read = self._list_reads(limit=5)
            self.assertEqual((read, warm), ([], first))
            self.assertTrue(all('text' not in digest for _, _, digest in wiki_card_digest.cached_entries()))
            found, read = self._list_reads(limit=5, q='bulk 3')
            self.assertEqual(found['cards'][0]['rel'], 'bulk/c03.md')
            self.assertEqual({size for _, size in read}, {whole})
            self.project.write_card('bulk/c01.md', title='C1', body='Edited.\n', status='generated')
            (self.project.wiki / 'bulk' / 'c04.md').unlink()
            after, read = self._list_reads(limit=5)
            self.assertEqual(sorted(read), [('bulk/c01.md', head), ('bulk/c01.md', whole)])
            self.assertNotIn('bulk/c04.md', self.rels(after))
            self.assertEqual(after['generatedSummary']['total'], first['generatedSummary']['total'])
            wiki_card_digest.clear()
            fresh, read = self._list_reads(limit=5)
            self.assertEqual((fresh, len(read)), (after, len(expected) - 1))

    def test_a_cold_list_holds_one_card_text_at_a_time_and_caches_within_its_byte_budget(self):
        import tracemalloc
        from memvane.ui import wiki_card_digest
        size, count = 200 * 1024, 40
        for index in range(count):
            self.project.write_card(f'big/b{index:02d}.md', title=f'B{index}', body='x' * size + '\n')
        with self._cache(-1.0):
            tracemalloc.start()
            try:
                view, read = self._list_reads(limit=1)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            whole = [rel for rel, asked in read if asked > wiki_card_digest.HEAD_BYTES]
            # Two cards fill limit 1; the generated-head cards behind them are the small fixture cards.
            self.assertEqual(whole, ['big/b00.md', 'big/b01.md', 'concepts/beta.md', 'concepts/long.md'])
            self.assertEqual(len(read) - len(whole), len(wiki_adapters._scan_cards(self.project.root)[0]))
            self.assertLess(peak, 12 * size, peak)
            self.assertEqual(self.rels(view), ['big/b00.md'])
            self.assertTrue(all('text' not in digest for _, _, digest in wiki_card_digest.cached_entries()))
            self.assertLessEqual(wiki_card_digest.cached_bytes(), wiki_card_digest.MAX_CACHE_BYTES)
            budget = 4 * 1024
            with mock.patch.object(wiki_card_digest, 'MAX_CACHE_BYTES', budget):
                wiki_card_digest.clear()
                self.list(limit=1)
                self.assertTrue(0 < wiki_card_digest.cached_bytes() <= budget)
                self.assertLess(len(wiki_card_digest.cached_entries()), count)

    def test_a_card_read_through_a_swapped_name_is_not_cached_under_the_old_identifier(self):
        from memvane.ui import read_adapters
        self.project.write_card('concepts/other.md', title='Other', body='Elsewhere.\n')
        other = str(self.project.wiki / 'concepts' / 'other.md')
        real_open = read_adapters._open_nofollow

        def swapped(path, flags=os.O_RDONLY):
            # The directory above alpha is swapped for the read only: the descriptor is another file.
            return real_open(other if str(path).endswith('/concepts/alpha.md') else path, flags)
        with self._cache(-1.0):
            with mock.patch.object(read_adapters, '_open_nofollow', swapped):
                fooled = self.list(limit=1)['cards'][0]
            self.assertEqual((fooled['rel'], fooled['title']), ('concepts/alpha.md', 'Other'))
            view, read = self._list_reads(limit=1)
            self.assertIn(('concepts/alpha.md', wiki_adapters.CARD_LIMIT + 1), read)
            self.assertEqual(view['cards'][0]['title'], 'Alpha')
            self.assertEqual(self._list_reads(limit=1)[1], [])

    def _outcome_reads(self, **kwargs):
        with mock.patch.object(wiki_adapters, 'verify_outcome_index',
                               wraps=wiki_adapters.verify_outcome_index) as spy:
            view = self.list(**kwargs)
        return view, [call.args[1] for call in spy.call_args_list]

    def test_list_reads_verify_rows_of_listed_and_generated_cards_only(self):
        generated = self._bulk_cards()
        view, reads = self._outcome_reads(limit=5)
        self.assertEqual(len(reads), 1)
        # Cards before the sixth kept one (when the limit fills) plus every generated card.
        expected = {f'.memvane/wiki/bulk/c{index:02d}.md' for index in range(6)}
        expected |= {f'.memvane/wiki/{rel}' for rel in generated + ['concepts/beta.md', 'concepts/long.md']}
        self.assertEqual(set(reads[0]), expected)
        self.assertLess(len(expected), len(wiki_adapters._scan_cards(self.project.root)[0]))
        self.assertEqual(view['generatedSummary']['total'], len(generated) + 2)
        # The ledger, the sources or the search text decide the limit: one whole-index read.
        for kwargs in ({'status': 'pending'}, {'status': 'stale'}, {'q': 'bulk'}):
            self.assertEqual(self._outcome_reads(limit=5, **kwargs)[1], [None], kwargs)

    def test_a_failed_ledger_read_keeps_what_an_earlier_read_found(self):
        from memvane.ui.wiki_generated_summary import OutcomeIndex
        answers = [{'jobs': {'.memvane/wiki/a.md': [1]}, 'verdicts': {}, 'logs': {}, 'reloadMarked': True},
                   {'jobs': {}, 'verdicts': {}, 'logs': {}, 'readFailed': True}]
        outcomes = OutcomeIndex(lambda paths: answers.pop(0))
        outcomes.ensure(['a.md'])
        outcomes.ensure_all()
        self.assertEqual((outcomes.index['jobs'], outcomes.index['reloadMarked']),
                         ({'.memvane/wiki/a.md': [1]}, True))
        self.assertEqual((outcomes.reads, outcomes.covers('b.md')), (2, True))

    def _released(self, tag, mode, *args):
        bundle = old_bundle(tag)
        script = Path(__file__).resolve().parents[1] / 'tagged_wiki_fixture.py'
        child = subprocess.run([sys.executable, '-B', str(script), mode, *map(str, args)],
                               env=dict(os.environ, PYTHONPATH=str(bundle)), cwd=bundle,
                               capture_output=True, text=True, timeout=scaled(120))
        self.assertEqual(child.returncode, 0, child.stderr)
        out = json.loads(child.stdout.strip().splitlines()[-1])
        self.assertTrue(Path(out['source']).is_relative_to(bundle))
        return out

    def test_list_matches_the_released_reader_over_released_writer_rows(self):
        from memvane.ui import wiki_card_digest
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify
        from tests.support.settings_fake import expanded
        root = self.project.root.resolve()
        names = [f'gen{index:02d}' for index in range(12)]
        plan = {'cards': names, 'collection': self.project.raw_name,
                'verdicts': {'gen02': 'fail', 'gen03': 'inconclusive'},
                'config': expanded(self.project, compile={'semanticDedup': {'enabled': False},
                                                          'verify': {'maxPerRun': 4}})}
        plan_path = Path(self.tmp) / 'plan.json'
        plan_path.write_text(json.dumps(plan), encoding='utf-8')
        self._released('v1.1.13', 'write', root, plan_path)
        targets = [f'.memvane/wiki/concepts/{name}.md' for name in names]
        full = verify.verify_outcome_index(root)
        self.assertTrue(full['verdicts'] and full['logs'] and full['generations'])
        self.assertEqual({rec['state'] for target in targets for rec in full['jobs'].get(target, ())},
                         {'done', 'queued'})
        for target in targets:
            only = verify.verify_outcome_index(root, target_paths=[target])
            for key in ('jobs', 'logs', 'auditLogs', 'generations', 'verdicts', 'cardImages'):
                self.assertLessEqual(set(only[key]), {target}, key)
                self.assertEqual(only[key].get(target), full[key].get(target), (target, key))
            with pipeline.open_pipeline(root, readonly=True) as store:
                rows = store.verify_job_records([target])
            self.assertEqual({row['targetPath'] for row in rows}, {target})
            self.assertEqual([row['jobId'] for row in rows], [rec['jobId'] for rec in full['jobs'][target]])
        queries = [['all', '', 200], ['generated', '', 3], ['pending', '', 200], ['all', 'gen0', 2],
                   ['stale', '', 200], ['verified', '', 1]]
        queries_path = Path(self.tmp) / 'queries.json'
        queries_path.write_text(json.dumps(queries), encoding='utf-8')
        released = self._released('v1.1.13', 'list', self.home, self.id, queries_path)['views']
        self.assertEqual(released[0]['generatedSummary']['verdictFailed'], 1)
        self.assertGreater(released[0]['generatedSummary']['queuedJobs'], 0)
        wiki_card_digest.clear()
        self.addCleanup(wiki_card_digest.clear)
        with mock.patch.object(wiki_card_digest, 'RACY_SECONDS', -1.0):
            for _ in ('cold', 'warm'):
                views = [json.loads(json.dumps(self.list(status=status, q=q, limit=limit)))
                         for status, q, limit in queries]
                self.assertEqual(views, released)
        # A card the plan did not name (it changed between the plan and the match) reads the whole index.
        from memvane.ui import wiki_list_cards
        real_plan = wiki_list_cards._planned_cards

        def short_plan(*args):
            return [rel for rel in real_plan(*args) if rel != 'concepts/gen05.md']
        with mock.patch.object(wiki_list_cards, '_planned_cards', short_plan):
            view, reads = self._outcome_reads(status='all', limit=200)
        self.assertEqual((json.loads(json.dumps(view)), len(reads), reads[1]), (released[0], 2, None))
