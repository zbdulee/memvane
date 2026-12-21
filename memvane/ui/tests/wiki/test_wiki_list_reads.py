"""Wiki list reads of verify rows: targeted and whole-index reads and the released reader.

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
from memvane.ui.tests.wiki import test_wiki_api as base
from memvane.ui.tests.tagged_bundles import old_bundle
from tests.support.case import scaled


class WikiListReadCase(base.WikiFixtureCase):
    """Helpers of the Wiki list read tests (this module and ``test_wiki_card_digests``)."""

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

    def _peak(self, **kwargs):
        """``(view, [(rel, bytes asked)], traced peak bytes)`` of one list."""
        import tracemalloc
        tracemalloc.start()
        try:
            view, read = self._list_reads(**kwargs)
            return view, read, tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    def _outcome_reads(self, **kwargs):
        with mock.patch.object(wiki_adapters, 'verify_outcome_index',
                               wraps=wiki_adapters.verify_outcome_index) as spy:
            view = self.list(**kwargs)
        return view, [call.args[1] for call in spy.call_args_list]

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


class WikiListReadTests(WikiListReadCase):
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

    def test_list_matches_the_released_reader_over_released_writer_rows(self):
        from memvane.store.types import MAX_MEMBERS, MAX_WIKI_BYTES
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
        missing_history = {'concepts/gen00.md', 'concepts/gen01.md'}
        self.assertEqual({card['rel'] for card in released[0]['cards']
                          if card['verifyResult'] == 'legacy_history_unverified'}, missing_history)
        self.assertEqual(released[0]['generatedSummary']['legacyUnverified'], 0)
        published = list(self.project.wiki.rglob('*.md'))
        self.assertEqual(len(published), 18)
        expected_bytes = sum(path.stat().st_size for path in published)
        capacity = {'members': 18, 'totalMembers': 18, 'maxMembers': MAX_MEMBERS, 'unselectedMembers': 0,
                    'bytes': expected_bytes, 'totalBytes': expected_bytes, 'maxBytes': MAX_WIKI_BYTES,
                    'unselectedBytes': 0}
        missing = 'current_history_missing'
        expected_views = [{
            **view, 'publicationUsage': capacity,
            'cards': [{**card, 'verifyResult': missing, 'verifyJobReason': missing}
                      if card['rel'] in missing_history else card for card in view['cards']],
        } for view in released]
        wiki_card_digest.clear()
        self.addCleanup(wiki_card_digest.clear)
        with mock.patch.object(wiki_card_digest, 'RACY_SECONDS', -1.0):
            for _ in ('cold', 'warm'):
                views = [json.loads(json.dumps(self.list(status=status, q=q, limit=limit)))
                         for status, q, limit in queries]
                self.assertEqual(views, expected_views)
        # A card the plan did not name (it changed between the plan and the match) reads the whole index.
        from memvane.ui import wiki_list_cards
        real_plan = wiki_list_cards._planned_cards

        def short_plan(*args):
            return [rel for rel in real_plan(*args) if rel != 'concepts/gen05.md']
        with mock.patch.object(wiki_list_cards, '_planned_cards', short_plan):
            view, reads = self._outcome_reads(status='all', limit=200)
        self.assertEqual((json.loads(json.dumps(view)), len(reads), reads[1]), (expected_views[0], 2, None))

    def test_without_sqlite_json_functions_the_list_and_the_card_read_the_whole_index(self):
        import sqlite3
        from memvane.ui.tests.tagged_wiki_fixture import _publish
        from memvane.wiki.pipeline import api as pipeline
        root = self.project.root.resolve()
        for name in ('json-a', 'json-b'):
            _publish(root, {'collection': self.project.raw_name}, name)
        real_connect = sqlite3.connect

        def without_json(*args, **kwargs):
            # SQLite built without JSON1: any json_* function or json_each table fails to prepare.
            conn = real_connect(*args, **kwargs)
            conn.set_authorizer(lambda action, arg1, arg2, *_: sqlite3.SQLITE_DENY if (
                (action == 31 and str(arg2).startswith('json')) or (action == 20 and str(arg1).startswith('json'))
            ) else sqlite3.SQLITE_OK)
            return conn
        rel = 'concepts/json-a.md'
        with_json = self.list(limit=1), wiki_adapters.wiki_card(self.id, rel, home=self.home)
        self.assertEqual(with_json[1]['verifyOutcome']['jobState'], 'queued')
        with mock.patch('sqlite3.connect', without_json):
            with pipeline.open_pipeline(root, readonly=True) as store, self.assertRaises(sqlite3.DatabaseError):
                store.verify_job_records(['.memvane/wiki/' + rel])
            view, reads = self._outcome_reads(limit=1)
            card = wiki_adapters.wiki_card(self.id, rel, home=self.home)
        self.assertEqual(len(reads), 1)
        self.assertIsNotNone(reads[0])
        self.assertEqual((view['cards'], view['generatedSummary']),
                         (with_json[0]['cards'], with_json[0]['generatedSummary']))
        self.assertEqual(card['verifyOutcome'], with_json[1]['verifyOutcome'])
