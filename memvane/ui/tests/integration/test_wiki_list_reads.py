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
        """``(view, card paths read)`` of one list; the generated-prefix file check is never run."""
        from memvane.ui import read_adapters
        with mock.patch.object(read_adapters, '_read_small', wraps=read_adapters._read_small) as spy, \
                mock.patch.object(wiki_adapters, '_quick_is_generated', side_effect=AssertionError):
            view = self.list(**kwargs)
        return view, [str(call.args[0]) for call in spy.call_args_list if '/.memvane/wiki/' in str(call.args[0])]

    def test_list_rereads_only_cards_whose_change_identifier_moved(self):
        from memvane.ui import wiki_card_digest
        self._bulk_cards()
        wiki_card_digest.clear()
        self.addCleanup(wiki_card_digest.clear)
        cards = len(wiki_adapters._scan_cards(self.project.root)[0])
        # A card changed inside the racy window is never kept: every list reads it again.
        with mock.patch.object(wiki_card_digest, 'RACY_SECONDS', float('inf')):
            first, read = self._list_reads(limit=5)
            self.assertEqual(len(read), cards)
            self.assertEqual(len(self._list_reads(limit=5)[1]), cards)
        with mock.patch.object(wiki_card_digest, 'RACY_SECONDS', -1.0):
            cold, read = self._list_reads(limit=5)
            self.assertEqual((len(read), cold), (cards, first))
            warm, read = self._list_reads(limit=5)
            self.assertEqual((read, warm), ([], first))
            self.assertEqual(self._list_reads(limit=5, q='bulk 3')[0]['cards'][0]['rel'], 'bulk/c03.md')
            self.project.write_card('bulk/c01.md', title='C1', body='Edited.\n', status='generated')
            (self.project.wiki / 'bulk' / 'c04.md').unlink()
            after, read = self._list_reads(limit=5)
            self.assertEqual([path.split('/.memvane/wiki/')[1] for path in read], ['bulk/c01.md'])
            self.assertNotIn('bulk/c04.md', self.rels(after))
            self.assertEqual(after['generatedSummary']['total'], first['generatedSummary']['total'])
            self.assertEqual(self.list(limit=5, status='generated')['cards'][0]['rel'], 'bulk/c00.md')
            wiki_card_digest.clear()
            fresh, read = self._list_reads(limit=5)
            self.assertEqual((fresh, len(read)), (after, cards - 1))

    def test_list_reads_verify_rows_of_listed_and_generated_cards_only(self):
        generated = self._bulk_cards()
        with mock.patch.object(wiki_adapters, 'verify_outcome_index',
                               wraps=wiki_adapters.verify_outcome_index) as spy:
            view = self.list(limit=5)
        self.assertEqual(spy.call_count, 1)
        loaded = {path for call in spy.call_args_list for path in call.args[1]}
        # Cards before the sixth kept one (when the limit fills) plus every generated card.
        expected = {f'.memvane/wiki/bulk/c{index:02d}.md' for index in range(6)}
        expected |= {f'.memvane/wiki/{rel}' for rel in generated + ['concepts/beta.md', 'concepts/long.md']}
        self.assertEqual(loaded, expected)
        self.assertLess(len(loaded), len(wiki_adapters._scan_cards(self.project.root)[0]))
        self.assertEqual(view['generatedSummary']['total'], len(generated) + 2)
        with mock.patch.object(wiki_adapters, 'verify_outcome_index',
                               wraps=wiki_adapters.verify_outcome_index) as spy:
            self.list(status='pending', limit=5)
        # A filter only the ledger decides reads every listed card's rows, in batches of whole cards.
        self.assertEqual({path for call in spy.call_args_list for path in call.args[1]},
                         {f'.memvane/wiki/{rel}' for rel, _ in wiki_adapters._scan_cards(self.project.root)[0]
                          if rel != 'concepts/human.md'})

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
