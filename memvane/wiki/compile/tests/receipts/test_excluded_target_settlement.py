"""A card whose source folder is excluded by ``skipPaths`` settles its refresh instead of retrying.

The real writer rejects a candidate with ``target_source_folder_excluded`` when the
existing target card cites a source under an excluded folder. Only a settings change
lifts that, so the job ends permanently: one extraction, an empty queue, a settled
event. Every assertion is a count of extractor calls, queue rows, settled events or
card files; the writer runs in this process against the selected decision whose
``skipPaths`` the test changes.
"""
import argparse
import hashlib
import io
import json
import os
import runpy
import subprocess
import sys
import time
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from memvane.wiki.card import api as wiki_freshness
from memvane.wiki.card.types import AUTO_END
from memvane.wiki.compile import backfill_work
from memvane.wiki.compile import job_extraction
from memvane.wiki.compile import source_result
from memvane.wiki.compile import selected_execution as execution
from memvane.wiki.compile import wiki_compile as compiler
from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.compile.tests.release_tags import archived_tag
from memvane.wiki.compile.tests.writer_answer import compile_candidate_answer
from memvane.wiki.engines import api as engines
from memvane.wiki.intake import api as intake
from memvane.wiki.lifecycle import api as lifecycle
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import PAID_ATTEMPT_KIND, SOURCE_EXTRACTION_RESULT_KIND, PipelineError
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from memvane.wiki.workspace.types import MAX_REQUEUE_COUNT
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.queue_files import pending_text
from tests.support.settings_fake import expanded, use_config
from tests.support.wiki_handoff import verify_rows

SOURCE = 'docs/canoe-route.md'
PASSES = 4

EXCLUDED = 'docs/build/old-notes.md'
TARGET = '.memvane/wiki/concepts/canoe-route.md'
FREE = '.memvane/wiki/concepts/paddle-care.md'
REASON = 'target_source_folder_excluded'
_DEAD_OWNER = 4242421


class ExcludedTargetSettlement(FixtureCase):
    # U01: released verified cards (the open job's source and the others).
    U01_CARDS = 50

    def setUp(self):
        super().setUp()
        self.project = make_project(self.home)
        self.project.write_note(SOURCE, 'Synthetic source for the compile loop.\n')
        self.project.git('add', '--', '.memvane/settings.json', 'docs')
        self.project.git('commit', '-qm', 'fixture')
        self.install = build_install(self, self.project)
        self.config = expanded(self.project, compile={
            'budget': {'extractorPerRun': 10},
            'extractor': {'builtins': ['claude']}, 'verify': {'enabled': False}})
        use_config(self, self.project, self.config)
        self.root = self.project.root
        self.bound = workspace.selected(self.root)
        self.compile_dir = self.root / '.memvane/compile'
        self.compile_dir.mkdir(parents=True, exist_ok=True)
        self.queue = self.compile_dir / 'source-queue.jsonl'
        self.calls = []
        self.answer = {'candidates': []}
        self.project.write_note(EXCLUDED, 'Synthetic note under a folder that is later excluded.\n')
        self.decision = {
            'state': 'candidate', 'projectRoot': str(self.root),
            'installId': 'a' * 32, 'scopeId': 'b' * 32, 'storeIncarnation': 'c' * 32,
            'recallSettings': {'skipPaths': []},
            'collections': [{'name': self.project.raw_name, 'role': 'raw', 'sourceRoot': str(self.root)},
                            {'name': self.project.wiki_name, 'role': 'wiki', 'sourceRoot': str(self.project.wiki)}]}
        self.writes = []

    # -- driving (the selected execution with the worker child run in this process) ---
    def edit(self, text):
        (self.root / SOURCE).write_text(text, encoding='utf-8')
        event = wiki_freshness.record_pending_refresh(self.root, SOURCE, 'claude')
        self.assertIsNotNone(event)
        return event

    def extract(self, argv, payload, timeout, root):
        self.calls.append(payload['source']['path'])
        return json.loads(json.dumps(self.answer)), None, 0

    def worker_pass(self):
        output = io.StringIO()
        with patch.object(engines, 'run_extractor', side_effect=self.extract), \
                patch.object(worker, 'gather_similar_pages', return_value=[]), \
                patch.object(worker, '_run_verify_pass'), \
                patch.object(workspace, 'request_compile'), \
                patch.object(worker, 'compile_candidate', side_effect=self.real_writer), \
                redirect_stdout(output):
            worker._main_locked(argparse.Namespace(json=True, flush_all=True), self.root,
                                self.config, self.config['compile'], self.queue, workspace.selected(self.root))
        return json.loads(output.getvalue())

    def selected_pass(self):
        real = execution.subprocess.run

        def child(argv, **kwargs):
            if 'wiki-compile-worker' not in argv:
                return real(argv, **kwargs)
            with patch.object(execution.subprocess, 'run', real):
                report = self.worker_pass()
            return SimpleNamespace(returncode=0, stdout=json.dumps(report), stderr='')
        with patch.object(execution.subprocess, 'run', side_effect=child), \
                patch.object(workspace, 'claim_lifecycle', return_value=None):
            return execution.run(self.root)

    def settled(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.settled_refreshes()

    def assert_attempted_once(self, event, *, calls):
        """More passes attempt nothing again, the queue is empty and the event is settled."""
        states = [self.selected_pass()['state'] for _ in range(PASSES)]
        self.assertEqual(states, ['drained'] * PASSES)
        self.assertEqual(len(self.calls), calls)
        self.assertEqual([line for line in pending_text(self.queue).splitlines() if line.strip()], [])
        self.assertEqual(list(self.settled()), [event['eventId']])
        self.assertEqual(self.settled()[event['eventId']]['reason'], REASON)

    # -- the real writer, in process --------------------------------------------------
    def real_writer(self, root, candidate, *, writer=compiler, final_reason=None, check=False):
        """``worker.compile_candidate`` in this process: its ``--budget-final`` and ``--check`` flags and answer check."""
        output = io.StringIO()
        bound = (self.decision, {'productRouteAllowed': True})
        with workspace.card_write_lock(root), workspace.mutation_lock(root), \
                patch.object(workspace, 'selected', return_value=bound), \
                patch.object(workspace, 'recheck'), patch.object(execution, 'recheck'), \
                patch.object(writer, 'judge_new_page_duplicate',
                             return_value=(None, None, {'outcome': 'unavailable', 'reason': 'fixture'})), \
                patch.object(writer, 'find_wiki_semantic_match', return_value=(None, None)), \
                patch.object(workspace, 'request_sync'), \
                patch.object(workspace, 'append_activity'), redirect_stdout(output):
            code = writer._compile_locked(root, self.config, self.config['compile'], self.project.wiki, candidate,
                                          budget_final=final_reason, check=check)
        result = compile_candidate_answer(code, output.getvalue())
        if not check:
            self.writes.append((candidate.get('targetPath'), result.get('action') if result else None))
        return result

    def exclude(self, *paths):
        self.decision['recallSettings']['skipPaths'] = list(paths)

    def seed_card(self, target, title, key, *sources, writer=compiler):
        """A card the real writer created from ``sources`` while nothing was excluded."""
        revisions = [self.project.revision(self.root / rel) for rel in sources]
        refs = [{k: item[k] for k in ('kind', 'path', 'collection')} for item in revisions]
        result = self.real_writer(self.root, {
            'trigger': 'post_tool_source', 'engine': 'claude', 'title': title, 'canonicalKey': key,
            'summary': 'Synthetic seed fact.', 'suggestedType': 'concept', 'confidence': 'high',
            'targetPath': target, 'sources': refs, 'sourceRevisions': revisions}, writer=writer)
        self.assertEqual(result['action'], 'created')
        self.writes.clear()
        return self.root / target

    def candidate(self, target, title, key):
        return {'title': title, 'canonicalKey': key, 'summary': 'Revised synthetic fact.',
                'suggestedType': 'concept', 'confidence': 'high', 'targetPath': target}

    def cards(self):
        return sorted(path.name for path in (self.root / '.memvane/wiki/concepts').glob('*.md'))

    # -- (a) one candidate, rejected -------------------------------------------------
    def test_a_single_rejected_candidate_settles_without_another_extraction(self):
        card = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        before = card.read_bytes()
        self.exclude('docs/build')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        event = self.edit('Edited canoe route source.\n')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.writes, [(TARGET, 'rejected')])
        self.assert_attempted_once(event, calls=1)
        self.assertEqual(card.read_bytes(), before)
        # The job is not kept for a retry with the partial-compile marker.
        self.assertEqual([row for row in pipeline.log_rows(self.root, 'candidate')
                          if row.get('reason') == 'writer_rejected'], [])

    # -- (b) one card written, one rejected -------------------------------------------
    def test_a_written_card_stays_published_beside_a_rejected_one(self):
        blocked = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        before = blocked.read_bytes()
        self.exclude('docs/build')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route'),
                                      self.candidate(FREE, 'Paddle care', 'paddle-care')]}
        event = self.edit('Edited canoe route source.\n')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.writes, [(TARGET, 'rejected'), (FREE, 'created')])
        self.assert_attempted_once(event, calls=1)
        self.assertEqual(self.cards(), ['canoe-route.md', 'paddle-care.md'])
        self.assertEqual(blocked.read_bytes(), before)
        self.assertIn('Paddle care', (self.root / FREE).read_text(encoding='utf-8'))
        # No second write for any candidate on the passes that followed.
        self.assertEqual(len(self.writes), 2)

    # -- (c) the exclusion is lifted -------------------------------------------------
    def test_removing_the_exclusion_lets_the_next_compile_write_the_card(self):
        card = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        before = card.read_bytes()
        self.exclude('docs/build')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        first = self.edit('Edited canoe route source.\n')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assert_attempted_once(first, calls=1)

        # An update of an existing card is a reviewed replacement, so the writer needs verify on.
        self.config['compile']['verify']['enabled'] = True
        self.exclude()
        second = self.edit('Edited again after the folder was included.\n')
        self.assertNotEqual(second['eventId'], first['eventId'])
        self.selected_pass()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.writes, [(TARGET, 'rejected'), (TARGET, 'updated')])
        # The update of an existing card is a reviewed replacement: one replace row, the card as it was.
        row, = verify_rows(self.root)
        self.assertEqual((row['payload']['kind'], row['payload']['targetPath']), ('replace', TARGET))
        self.assertEqual(card.read_bytes(), before)
        self.selected_pass()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([line for line in pending_text(self.queue).splitlines() if line.strip()], [])

    def test_s31_policy_recovery_settles_every_eligible_target_with_one_extraction(self):
        second_source = 'docs/internal/anchors.md'
        self.project.write_note(second_source, 'Additional anchor notes.\n')
        first_image = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        second_image = self.seed_card(FREE, 'Paddle care', 'paddle-care', SOURCE, second_source)
        before = {path: path.read_bytes() for path in (first_image, second_image)}
        candidates = [self.candidate(TARGET, 'Canoe route', 'canoe-route'),
                      self.candidate(FREE, 'Paddle care', 'paddle-care')]
        self.set_source_rules('docs/build', 'docs/internal')
        self.answer = {'candidates': [dict(candidate, unusedFixturePadding='x' * (256 * 1024))
                                      for candidate in candidates]}
        self.edit('Refreshed facts for both targets.\n')
        self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        self.assertEqual({item['target'] for item in receipt['payload']['pending']}, {TARGET, FREE})
        self.assertTrue(all('replay' not in item for item in receipt['payload']['pending']))
        self.assertEqual((self.calls, verify_rows(self.root)), ([SOURCE], []))

        self.config['compile']['verify']['enabled'] = True
        self.set_source_rules()
        self.answer = {'candidates': candidates}
        self.edit('Refreshed facts for both targets.\n')
        self.worker_pass()
        reviews = verify_rows(self.root)
        self.assertCountEqual([(row['payload']['kind'], row['payload']['targetPath']) for row in reviews],
                              [('replace', TARGET), ('replace', FREE)])
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        quote = 'Refreshed facts for both targets.'
        fake = FakeEngines({'verify': {'verdict': 'pass', 'reasons': [],
            'claims': [{'claim': quote, 'quote': quote, 'supported': True}]}})
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET, FREE])
        self.assertEqual([call['task'] for call in fake.calls], ['verify', 'verify'])
        for target in (TARGET, FREE):
            self.assertIn(b'\nstatus: verified\n', (self.root / target).read_bytes())
        self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE, SOURCE], '', []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        self.assertEqual(receipt['payload']['outcome'], 'policy_reconciled')
        self.assertNotIn('pending', receipt['payload'])

    def test_s31_policy_recovery_keeps_a_sibling_until_its_own_rule_is_lifted(self):
        second_source = 'docs/internal/anchors.md'
        self.project.write_note(second_source, 'Additional anchor notes.\n')
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.seed_card(FREE, 'Paddle care', 'paddle-care', SOURCE, second_source)
        candidates = [self.candidate(TARGET, 'Canoe route', 'canoe-route'),
                      self.candidate(FREE, 'Paddle care', 'paddle-care')]
        self.set_source_rules('docs/build', 'docs/internal')
        self.answer = {'candidates': [dict(candidate, unusedFixturePadding='x' * (256 * 1024))
                                      for candidate in candidates]}
        text = 'The same raw bytes recover both targets in separate passes.\n'
        self.edit(text)
        self.worker_pass()

        self.config['compile']['verify']['enabled'] = True
        first_verified = None
        for rules, target, candidate, pending in ((('docs/internal',), TARGET, candidates[0], [FREE]),
                                                    ((), FREE, candidates[1], [])):
            self.set_source_rules(*rules)
            self.edit(text)
            self.answer = {'candidates': [candidate]}
            self.worker_pass()
            review, = verify_rows(self.root)
            self.assertEqual((review['payload']['kind'], review['payload']['targetPath']), ('replace', target))
            self.verify_candidate(target, 'The same raw bytes recover both targets in separate passes.')
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
                self.assertEqual([item['target'] for item in row['payload'].get('pending', ())], pending)
            current = (self.root / TARGET).read_bytes()
            if first_verified is None:
                first_verified = current
            self.assertEqual(current, first_verified)
        self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)),
                         ([SOURCE, SOURCE, SOURCE], '', []))

    def test_s31_an_auxiliary_round_keeps_the_earlier_excluded_candidate(self):
        from memvane.learning import api as learning
        from memvane.wiki.compile import source_result

        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.set_source_rules('docs/build')
        oversized = dict(self.candidate(None, 'Two topics', 'two-topics'),
                         summary='An oversized original with two topics.')
        oversized.pop('targetPath')
        part = self.candidate(None, 'Alpha', 'alpha')
        part.pop('targetPath')
        base = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route'), oversized]}

        split = []

        def extract(argv, payload, timeout, root):
            self.answer = {'candidates': [part]} if 'split' in payload else base
            split.extend(['split'] if 'split' in payload else [])
            return ExcludedTargetSettlement.extract(self, argv, payload, timeout, root)

        checkpoint = source_result.checkpoint

        def then_move_route(*args, **kwargs):
            checkpoint(*args, **kwargs)
            if split:
                # The route moves after the split answer's checkpoint, before the split round
                # rechecks it: the first round's excluded candidate is pending already.
                self.project.write_settings(skip_paths=['docs/build', '/unrelated/'])

        def measure(text, _tokenizer=None, *, failure_fields=False):
            over = 'oversized original' in text
            result = {'size': 701 if over else 100, 'budget': 700, 'method': 'tokenizer',
                      'fits': not over, 'reason': 'over_budget' if over else None}
            return (result, {}) if failure_fields else result

        self.edit('A source with a pending refresh.\n')
        with patch.object(self, 'extract', side_effect=extract), \
                patch.object(learning, 'measure_card', side_effect=measure):
            with patch.object(source_result, 'checkpoint', side_effect=then_move_route), \
                    self.assertRaisesRegex(ValueError, 'host_decision_changed|selected_compile_proof_changed'):
                self.worker_pass()
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            pending = row['payload']['pending']
            self.assertEqual(([item['target'] for item in pending], len({item['ordinal'] for item in pending})),
                             ([TARGET, None], 2))
            self.set_source_rules('docs/build', '/unrelated/')
            self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        self.assertEqual([item['target'] for item in row['payload'].get('pending', ())], [TARGET])
        self.assertIn('alpha.md', self.cards())

    def test_s31_a_route_change_keeps_a_candidate_waiting_for_its_split(self):
        from memvane.learning import api as learning

        oversized = dict(self.candidate(None, 'Two topics', 'two-topics'),
                         summary='An oversized original with two topics.')
        later = self.candidate(None, 'Beta', 'beta')
        part = self.candidate(None, 'Alpha', 'alpha')
        for item in (oversized, later, part):
            item.pop('targetPath')
        base = {'candidates': [oversized, later]}

        def extract(argv, payload, timeout, root):
            self.answer = {'candidates': [part]} if 'split' in payload else base
            return ExcludedTargetSettlement.extract(self, argv, payload, timeout, root)

        def measure(text, _tokenizer=None, *, failure_fields=False):
            over = 'oversized original' in text
            result = {'size': 701 if over else 100, 'budget': 700, 'method': 'tokenizer',
                      'fits': not over, 'reason': 'over_budget' if over else None}
            return (result, {}) if failure_fields else result

        writer = self.real_writer

        def then_move_route(root, candidate, **kwargs):
            result = writer(root, candidate, **kwargs)
            if (result or {}).get('action') == 'split-required':
                # The first round refused the original for a split; the route moves before the next write.
                self.project.write_settings(skip_paths=['/unrelated/'])
            return result

        self.edit('A source with a pending refresh.\n')
        with patch.object(self, 'extract', side_effect=extract), \
                patch.object(learning, 'measure_card', side_effect=measure):
            with patch.object(self, 'real_writer', side_effect=then_move_route), \
                    self.assertRaisesRegex(ValueError, 'host_decision_changed|selected_compile_proof_changed'):
                self.worker_pass()
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(sorted((item['ordinal'], item['replay']['title']) for item in row['payload']['pending']),
                             [(0, 'Two topics'), (1, 'Beta')])
            self.set_source_rules('/unrelated/')
            self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        # Recovery replays without a new split extraction: the original is written on its final pass.
        self.assertEqual((row['payload'].get('pending'), self.cards(), self.calls),
                         (None, ['beta.md', 'two-topics.md'], [SOURCE]))

    def test_s31_a_route_change_in_the_manual_round_keeps_the_split_candidate(self):
        from memvane.learning import api as learning

        card = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE)
        card.write_text(card.read_text().replace(AUTO_END, AUTO_END + '\nHand-written oversized notes.\n', 1))
        oversized = dict(self.candidate(None, 'Two topics', 'two-topics'),
                         summary='An oversized original with two topics.')
        oversized.pop('targetPath')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route'), oversized]}

        def measure(text, _tokenizer=None, *, failure_fields=False):
            over = 'oversized' in text
            result = {'size': 701 if over else 100, 'budget': 700, 'method': 'tokenizer',
                      'fits': not over, 'reason': 'over_budget' if over else None}
            return (result, {}) if failure_fields else result

        writer, recheck = self.real_writer, workspace.recheck
        reasons = []

        def refused(root, candidate, **kwargs):
            result = writer(root, candidate, **kwargs)
            reasons.append((result or {}).get('reason'))
            return result

        def moved(bound, **kwargs):
            # Both refusals are in: the route moves before the manual-section round rechecks it.
            if len(reasons) == 2:
                raise ValueError('host_decision_changed')
            return recheck(bound, **kwargs)

        self.edit('A source with a pending refresh.\n')
        with patch.object(learning, 'measure_card', side_effect=measure):
            with patch.object(self, 'real_writer', side_effect=refused), \
                    patch.object(workspace, 'recheck', side_effect=moved), \
                    self.assertRaisesRegex(ValueError, 'host_decision_changed'):
                self.worker_pass()
            self.assertEqual(reasons, ['manual_section_over_budget', 'over_budget'])
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(sorted((item['ordinal'], item['replay']['title']) for item in row['payload']['pending']),
                             [(1, 'Two topics'), (2, 'Canoe route')])
            # The replay updates the seeded card, which queues a replace review instead of a silent merge-needed.
            self.config['compile']['verify']['enabled'] = True
            self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        self.assertEqual((row['payload'].get('pending'), self.cards(), self.calls),
                         (None, ['canoe-route.md', 'two-topics.md'], [SOURCE]))

    # -- every point where a split job holds a paid answer or a candidate (progress doc 「split·라운드 checkpoint 표」)
    @staticmethod
    def over_budget(text, _tokenizer=None, *, failure_fields=False):
        over = 'oversized original' in text
        result = {'size': 701 if over else 100, 'budget': 700, 'method': 'tokenizer',
                  'fits': not over, 'reason': 'over_budget' if over else None}
        return (result, {}) if failure_fields else result

    def part(self, title, key=None, target=None):
        card = self.candidate(target, title, key or title.lower().replace(' ', '-') or 'untitled')
        if target is None:
            card.pop('targetPath')
        return card

    def original(self, title, target=None):
        return dict(self.part(title, target=target), summary=f'An oversized original about {title}.')

    def source_receipt(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        return row['payload']

    def split_job(self, originals, parts, move_at, *, rules=()):
        """Run a job whose oversized originals wait for a split; the route moves at ``move_at``.

        ``move_at`` is ``'split'`` (during the split extraction) or ``(kind, title, nth)``: after
        the nth real writer call of that kind (``check`` or ``write``) for that title. Returns the
        checkpointed pending (target, title) pairs; the caller then lifts the move and recovers.
        """
        from memvane.learning import api as learning

        writer, seen, moved = self.real_writer, {}, []

        def move(point):
            if point == move_at and not moved:
                moved.append(point)
                self.project.write_settings(skip_paths=[*rules, '/unrelated/'])

        def extract(argv, payload, timeout, root):
            self.answer = {'candidates': parts} if 'split' in payload else {'candidates': originals}
            answer = ExcludedTargetSettlement.extract(self, argv, payload, timeout, root)
            move('split' if 'split' in payload else 'source')
            return answer

        def write(root, candidate, *, check=False, **kwargs):
            result = writer(root, candidate, check=check, **kwargs)
            key = ('check' if check else 'write', candidate.get('title'))
            seen[key] = seen.get(key, 0) + 1
            move((*key, seen[key]))
            return result

        self.edit('A source with a pending refresh.\n')
        self.recover = lambda: self.recover_split(extract, rules)
        with patch.object(self, 'extract', side_effect=extract), \
                patch.object(learning, 'measure_card', side_effect=self.over_budget), \
                patch.object(self, 'real_writer', side_effect=write), \
                self.assertRaisesRegex(ValueError, 'host_decision_changed|selected_compile_proof_changed'):
            self.worker_pass()
        self.assertEqual(moved, [move_at])
        payload = self.source_receipt()
        ordinals = [item['ordinal'] for item in payload['pending']]
        self.assertEqual(len(set(ordinals)), len(ordinals))
        self.assertGreater(payload['candidateCount'], max(ordinals))
        return sorted(((item['target'], item.get('replay', {}).get('title')) for item in payload['pending']),
                      key=lambda pair: (pair[0] or '', pair[1] or ''))

    def recover_split(self, extract, rules):
        from memvane.learning import api as learning

        self.set_source_rules(*rules, '/unrelated/')
        with patch.object(self, 'extract', side_effect=extract), \
                patch.object(learning, 'measure_card', side_effect=self.over_budget):
            self.worker_pass()
        return self.source_receipt().get('pending'), self.cards()

    def test_s31_a_route_change_during_the_split_extraction_keeps_its_candidates(self):
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.set_source_rules('docs/build')
        pending = self.split_job([self.candidate(TARGET, 'Canoe route', 'canoe-route'), self.original('Two topics')],
                                 [self.part('Alpha')], 'split', rules=('docs/build',))
        self.assertEqual((pending, self.calls), ([(None, 'Two topics'), (TARGET, None)], [SOURCE, SOURCE]))
        pending, cards = self.recover()
        # The paid split answer is kept: recovery writes its part without another extraction.
        self.assertEqual(([item['target'] for item in pending], 'alpha.md' in cards, self.calls),
                         ([TARGET], True, [SOURCE, SOURCE]))

    def test_s31_a_route_change_between_the_dry_run_originals_keeps_every_original(self):
        self.assert_split_recovery([self.original('Zero'), self.original('One')], [self.part('Alpha')],
                                   ('check', 'Zero', 1), [(None, 'One'), (None, 'Zero')], ['alpha.md'])

    def assert_split_recovery(self, originals, parts, move_at, pending, cards):
        self.assertEqual(self.split_job(originals, parts, move_at), pending)
        self.assertEqual(self.recover(), (None, cards))
        self.assertEqual(self.calls, [SOURCE, SOURCE])

    def test_s31_a_route_change_before_the_dry_run_of_unverified_parts_keeps_the_original(self):
        self.assert_split_recovery([self.original('Two topics')], [self.part('', 'bad'), self.part('Good Part')],
                                   ('check', 'Two topics', 1), [(None, 'Two topics')], ['two-topics.md'])

    def test_s31_a_route_change_between_the_dry_run_parts_keeps_the_original(self):
        self.assert_split_recovery([self.original('Two topics')], [self.part('Alpha Part'), self.part('Beta Part')],
                                   ('check', 'Alpha Part', 1), [(None, 'Two topics')],
                                   ['alpha-part.md', 'beta-part.md'])

    def test_s31_a_route_change_in_the_verified_split_round_keeps_its_remaining_parts(self):
        self.assert_split_recovery([self.original('Two topics')], [self.part('Alpha Part'), self.part('Beta Part')],
                                   ('write', 'Alpha Part', 1), [(None, 'Beta Part')],
                                   ['alpha-part.md', 'beta-part.md'])

    def test_s31_a_route_change_in_the_fallback_round_keeps_its_remaining_originals(self):
        self.assert_split_recovery([self.original('Zero'), self.original('One')], [], ('write', 'Zero', 2),
                                   [(None, 'One')], ['one.md', 'zero.md'])

    def test_s31_candidate_count_covers_the_ordinals_of_a_later_round(self):
        from memvane.learning import api as learning

        def extract(argv, payload, timeout, root):
            self.answer = {'candidates': [self.part('Alpha')] if 'split' in payload else [self.original('Two topics')]}
            return ExcludedTargetSettlement.extract(self, argv, payload, timeout, root)

        self.edit('A source with a pending refresh.\n')
        with patch.object(self, 'extract', side_effect=extract), \
                patch.object(learning, 'measure_card', side_effect=self.over_budget):
            self.worker_pass()
        payload = self.source_receipt()
        # Ordinal 0 is the original, ordinal 1 the split part; a dry run takes none.
        self.assertEqual((payload['outcome'], payload['candidateCount'], self.cards(), self.calls),
                         ('cards_written', 2, ['alpha.md'], [SOURCE, SOURCE]))

    def test_s31_frozen_group_settles_each_target_as_its_rule_allows(self):
        sibling_source = 'docs/internal/anchors.md'
        self.project.write_note(sibling_source, 'Additional anchor notes.\n')
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.seed_card(FREE, 'Paddle care', 'paddle-care', SOURCE, sibling_source)
        candidates = [self.candidate(TARGET, 'Canoe route', 'canoe-route'),
                      self.candidate(FREE, 'Paddle care', 'paddle-care')]
        self.set_source_rules('docs/build', 'docs/internal')
        self.answer = {'candidates': [dict(item, unusedFixturePadding='x' * (256 * 1024))
                                      for item in candidates]}
        text = 'A single recovery response names both targets.'
        self.edit(text + '\n')
        self.worker_pass()
        self.set_source_rules()
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': candidates}
        self.edit(text + '\n')
        with patch.object(worker, '_publish_round', side_effect=OSError('stop before first publication')):
            with self.assertRaisesRegex(OSError, 'stop before first publication'):
                self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root)), ([SOURCE, SOURCE], []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(row['payload']['recovery']['ordinals'], [0, 1])
        for rules, available, pending in ((('docs/internal',), TARGET, [FREE]), ((), FREE, [])):
            self.set_source_rules(*rules)
            self.edit(text + '\n')
            self.worker_pass()
            self.assertEqual([row['payload']['targetPath'] for row in verify_rows(self.root)], [available])
            self.verify_candidate(available, text)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
                self.assertEqual([item['target'] for item in row['payload'].get('pending', ())], pending)
        self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE, SOURCE], '', []))

    def start_recovery_transport(self, *, failures):
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.exclude('docs/build')
        prior = self.candidate(TARGET, 'Canoe route', 'canoe-route')
        prior['unusedFixturePadding'] = 'x' * (256 * 1024)
        self.answer = {'candidates': [prior]}
        self.edit('Edited canoe route source.\n')
        self.selected_pass()
        self.assertEqual(len(self.calls), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(receipt['payload']['outcome'], 'target_excluded')
            self.assertNotIn('replay', receipt['payload']['pending'][0])
        self.exclude()
        self.config['compile']['verify']['enabled'] = True
        self.edit('Edited canoe route source.\n')  # Existing raw SHA, new event from the real writer.
        trace = self.tmp / 'transport-count.txt'
        script = self.tmp / 'transport.py'
        expected = json.dumps({'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]})
        script.write_text(
            "import sys\nfrom pathlib import Path\n"
            "sys.stdin.read()\n"
            f"path = Path({str(trace)!r})\n"
            "count = int(path.read_text()) + 1 if path.exists() else 1\n"
            "path.write_text(str(count))\n"
            f"if count <= {failures}: sys.exit(69)\n"
            f"print({expected!r})\n")
        self.extract = engines.run_extractor
        return trace, script

    def test_t52_policy_recovery_uses_the_existing_cli_transport_schedule(self):
        trace, script = self.start_recovery_transport(failures=2)
        now = time.time()
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]):
            for elapsed, count in ((0, 1), (29, 1), (30, 2), (149, 2), (150, 3)):
                with patch.object(time, 'time', return_value=now + elapsed):
                    self.worker_pass()
                self.assertEqual(int(trace.read_text()), count)
        self.assertEqual([(row['payload']['kind'], row['payload']['targetPath']) for row in verify_rows(self.root)],
                         [('replace', TARGET)])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            final, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(final['payload']['outcome'], 'policy_reconciled')
        self.assertEqual(pending_text(self.queue), '')
        self.assertEqual(pipeline.log_rows(self.root, 'candidate')[-1]['action'], 'updated')
        self.verify_candidate(TARGET, 'Edited canoe route source.')
        self.assert_current_publication(source_count=1, eligible=(TARGET,))
        self.assertEqual(lifecycle.run_pass(str(self.root), now=now + 8 * 86400)['enqueued'], 0)
        self.set_source_rules('/' + SOURCE)
        self.set_source_rules()
        self.edit('Edited canoe route source.\n')
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]):
            self.worker_pass()
        self.assertEqual((int(trace.read_text()), verify_rows(self.root), pending_text(self.queue)), (3, [], ''))

    def test_t52_transport_checkpoint_survives_the_source_worker_stopping_before_settlement(self):
        trace, script = self.start_recovery_transport(failures=1)
        now = time.time()
        invoke = job_extraction._call_generation

        def stop_after_transport(*args, **kwargs):
            invoke(*args, **kwargs)
            raise OSError('owner stopped after transport evidence')

        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]):
            with patch.object(job_extraction, '_call_generation', side_effect=stop_after_transport), \
                    patch.object(time, 'time', return_value=now):
                with self.assertRaisesRegex(OSError, 'after transport evidence'):
                    self.worker_pass()
            self.assertEqual(int(trace.read_text()), 1)
            with patch.object(time, 'time', return_value=now + 29):
                self.worker_pass()
            self.assertEqual(int(trace.read_text()), 1)
            with patch.object(time, 'time', return_value=now + 30):
                self.worker_pass()
            self.assertEqual(int(trace.read_text()), 2)
        self.verify_candidate(TARGET, 'Edited canoe route source.')
        self.assertEqual((pending_text(self.queue), verify_rows(self.root)), ('', []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            terminal, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(terminal['payload']['outcome'], 'policy_reconciled')

    def test_t46_a_protected_target_image_is_preserved_without_recovery_spending(self):
        extract = self.extract
        self.start_recovery_transport(failures=0)
        self.extract = extract
        card = self.root / TARGET
        before = card.read_bytes()
        image = before.replace(AUTO_END.encode(), b'Human-maintained card.\n', 1)
        self.assertNotEqual(image, before)
        card.write_bytes(image)
        self.worker_pass()
        self.assertEqual((self.calls, card.read_bytes(), verify_rows(self.root), pending_text(self.queue)),
                         ([SOURCE], image, [], ''))

    def test_t46_a_current_verified_image_needs_no_recovery_admission(self):
        extract = self.extract
        self.start_recovery_transport(failures=0)
        self.extract = extract
        self.publish_current_target()
        before = (self.root / TARGET).read_bytes()
        self.edit('Edited canoe route source.\n')
        self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root), (self.root / TARGET).read_bytes()), ([SOURCE], [], before))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((result['payload']['outcome'], result['payload']['reason']),
                             ('policy_reconciled', 'already_compiled_revision'))

    def test_t46_deleted_target_settles_its_policy_receipt_before_paid_admission(self):
        self.config['compile']['triggers'].append('post_sync_source')
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.exclude('docs/build')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit('Edited canoe route source.\n')
        self.selected_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        self.assertEqual((self.calls, receipt['payload']['outcome']), ([SOURCE], 'target_excluded'))
        self.exclude()
        (self.root / TARGET).unlink()
        cursor, _ = self.discovery_observation(self.bound[0])
        cursor.unlink(missing_ok=True)
        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        report = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((report['mode'], report['receiptHits'], report.get('queued', 0)), ('full', 1, 0))
        self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE], '', []))

    def publish_current_target(self):
        revision = self.project.revision(self.root / SOURCE)
        candidate = self.candidate(TARGET, 'Canoe route', 'canoe-route')
        result = self.real_writer(self.root, {**candidate, 'trigger': 'post_tool_source', 'engine': 'claude',
            'sources': [{key: revision[key] for key in ('path', 'collection', 'kind')}],
            'sourceRevisions': [revision]})
        self.assertEqual(result['action'], 'updated')
        self.verify_candidate(TARGET, 'Edited canoe route source.')

    def test_t52_reserved_retry_observes_the_new_verified_target_before_dispatch(self):
        trace, script = self.start_recovery_transport(failures=1)
        now = time.time()
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]):
            with patch.object(time, 'time', return_value=now):
                self.worker_pass()
            self.assertEqual(int(trace.read_text()), 1)
            self.publish_current_target()
            image = (self.root / TARGET).read_bytes()
            with patch.object(time, 'time', return_value=now + 31):
                self.worker_pass()
        self.assertEqual((int(trace.read_text()), (self.root / TARGET).read_bytes() == image,
                          pending_text(self.queue), verify_rows(self.root)), (1, True, '', []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((row['payload']['outcome'], row['payload']['reason']),
                             ('policy_reconciled', 'already_compiled_revision'))

    def test_t41_two_durable_timeouts_keep_the_source_entry_available_for_success(self):
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit('The transport eventually returns this source.\n')
        extract = self.extract

        def timeouts(argv, payload, timeout, root):
            if len(self.calls) < 2:
                self.calls.append(payload['source']['path'])
                return None, 'extractor_timeout', None
            return extract(argv, payload, timeout, root)

        self.extract = timeouts
        now = time.time()
        for elapsed, expected in ((0, 1), (29, 1), (30, 2), (149, 2), (150, 3)):
            with patch.object(time, 'time', return_value=now + elapsed):
                self.worker_pass()
            self.assertEqual(self.calls, [SOURCE] * expected)
            if expected < 3:
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    rows = store.suppression_rows('paid_attempt')
                    state, = (row['payload'] for key, row in rows.items() if key.startswith('source-extract:'))
                    self.assertEqual((state['entered'], state['retryUsed']), (False, False))
        self.verify_candidate(TARGET, 'transport eventually returns')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(result['payload']['outcome'], 'cards_written')
        self.assertEqual(pending_text(self.queue), '')

    def test_t42_unknown_engine_attempt_can_fall_back_without_consuming_the_crash_slot(self):
        real_extractor = engines.run_extractor  # The adapter boundary, captured before the pass patches it.
        self.config['compile']['extractor']['builtins'] = ['claude', 'codex']
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        invoked = []

        def fallback(argv, payload, timeout, root):
            invoked.append(payload['engine'])
            if len(invoked) == 1:
                # The execution boundary attaches cli_absent evidence to an unspawned 127.
                with patch('memvane.runtime.api.provider_run', side_effect=FileNotFoundError(argv[0])):
                    return real_extractor(argv, payload, timeout, root)
            return self.answer, None, 0

        self.extract = fallback
        self.project.write_note(SOURCE, 'Same source reaches the second adapter.\n')
        event = wiki_freshness.record_pending_refresh(self.root, SOURCE, 'unknown')
        self.assertIsNotNone(event)
        self.selected_pass()
        self.assertCountEqual(invoked, ['claude', 'codex'])
        self.verify_candidate(TARGET, 'source reaches the second adapter')
        self.selected_pass()
        self.assertEqual((len(invoked), pending_text(self.queue), verify_rows(self.root)), (2, '', []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(result['payload']['outcome'], 'cards_written')

    def test_policy_recovery_invalid_json_is_not_resent_after_receipt_write_failure(self):
        from memvane.wiki.compile import source_result

        self.start_recovery_transport(failures=0)
        invoked = []

        def invalid(argv, payload, timeout, root):
            invoked.append(payload['source']['path'])
            return None, 'invalid_extractor_json', 0

        self.extract = invalid
        with patch.object(source_result, 'settled', side_effect=OSError('receipt write interrupted')):
            with self.assertRaisesRegex(OSError, 'receipt write interrupted'):
                self.worker_pass()
        self.worker_pass()
        self.assertEqual((invoked, pending_text(self.queue)), ([SOURCE], ''))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((result['payload']['outcome'], result['payload']['reason']),
                             ('policy_reconciled', 'invalid_extractor_json'))

    def test_t49_preflight_deferral_keeps_policy_recovery_available(self):
        self.start_recovery_transport(failures=0)
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        calls = []

        def deferred_once(argv, payload, timeout, root):
            calls.append(payload['source']['path'])
            if len(calls) == 1:
                return None, 'resource_deferred', 75
            return self.answer, None, 0

        self.extract = deferred_once
        self.worker_pass()
        self.assertEqual((len(calls), verify_rows(self.root)), (1, []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            attempts = store.suppression_rows('paid_attempt')
            recovery, = (item['payload'] for key, item in attempts.items() if ':policy-recovery:' in key)
            # An unconfirmed exit spends one of the attempt's two entries and leaves the second available.
            self.assertEqual((recovery['segmentEntries'], recovery['terminal'], 'reservation' in recovery),
                             (1, False, False))
        self.worker_pass()
        self.verify_candidate(TARGET, 'Edited canoe route source.')
        self.worker_pass()
        self.assertEqual((calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE, SOURCE], '', []))

    def test_t49_policy_recovery_replays_a_durable_answer_after_the_owner_stops(self):
        extract = self.extract
        self.start_recovery_transport(failures=0)
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.extract = extract
        before = (self.root / TARGET).read_bytes()

        with patch.object(worker, '_publish_round', side_effect=OSError('owner stopped after freezing the answer')):
            with self.assertRaisesRegex(OSError, 'after freezing the answer'):
                self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root), (self.root / TARGET).read_bytes()),
                         ([SOURCE, SOURCE], [], before))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(receipt['payload']['outcome'], 'target_excluded')
        self.worker_pass()
        review, = verify_rows(self.root)
        self.assertEqual((review['payload']['kind'], review['payload']['targetPath']), ('replace', TARGET))
        self.verify_candidate(TARGET, 'Edited canoe route source.')
        self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE, SOURCE], '', []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(receipt['payload']['outcome'], 'policy_reconciled')

    def test_t39_branch_round_trip_is_free_until_retention_proves_the_revision_absent(self):
        text = 'A feature-only revision that returns after retention.\n'
        self.project.git('switch', '-qc', 'feature')
        self.edit(text)
        self.project.git('add', '--', SOURCE)
        self.project.git('commit', '-qm', 'feature source')
        self.install.run_sync()
        self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            key, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)
            before = store.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key)
        self.assertEqual((self.calls, before['payload']['outcome']), ([SOURCE], 'no_candidates'))

        def complete_observation(removed):
            for _ in range(32):
                result = pipeline.maintain(self.root, wiki_root=self.project.wiki, source_roots=[self.root])
                observation = result['receiptRetention']
                if observation['reason'] == 'complete':
                    self.assertEqual(observation['removed'], removed)
                    return
                self.assertIn(observation['reason'], ('empty', 'observation_over_budget'))
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key), before)
            self.fail(f'Retention did not finish the fixture page: {observation}')

        self.project.git('switch', '-q', 'main')
        complete_observation(0)
        self.project.git('switch', '-q', 'feature')
        self.install.run_sync()
        self.edit(text)
        self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key), before)
        self.assertEqual((self.calls, verify_rows(self.root)), ([SOURCE], []))

        self.project.git('switch', '-q', 'main')
        self.project.git('branch', '-D', 'feature')
        complete_observation(1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key))
        self.install.run_sync()
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit(text)
        self.worker_pass()
        self.verify_candidate(TARGET, 'A feature-only revision that returns after retention.')
        self.edit(text)
        self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root), pending_text(self.queue)), ([SOURCE, SOURCE], [], ''))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key)['payload']['outcome'],
                             'cards_written')

    def test_t53_stash_pop_rediscovery_reuses_the_real_extraction_receipt(self):
        self.config['compile']['triggers'].append('post_sync_source')
        self.set_source_rules('/' + SOURCE, '/docs/build/')
        rel = 'docs/stash-note.md'
        self.project.write_note(rel, 'These source bytes will return from a stash.\n')
        self.assertIsNotNone(wiki_freshness.record_pending_refresh(self.root, rel, 'claude'))
        self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root)), ([rel], []))
        self.project.git('stash', 'push', '--include-untracked', '-m', 'save extracted source', '--', rel)
        self.assertFalse((self.root / rel).exists())
        pipeline.maintain(self.root, wiki_root=self.project.wiki, source_roots=[self.root])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(receipt['payload']['source']['path'], rel)
        self.project.git('stash', 'pop')
        cursor, _ = self.discovery_observation(self.bound[0])
        cursor.unlink()
        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        report = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((report['mode'], report['receiptHits'], report.get('queued', 0)), ('full', 1, 0))
        self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root), pending_text(self.queue)), ([rel], [], ''))

    def test_t49_ambiguous_policy_attempt_is_settled_without_resending(self):
        self.start_recovery_transport(failures=0)
        calls = []

        def ambiguous(argv, payload, timeout, root):
            calls.append(payload['source']['path'])
            raise OSError('owner stopped after provider entry')

        self.extract = ambiguous
        with self.assertRaisesRegex(OSError, 'owner stopped after provider entry'):
            self.worker_pass()
        self.worker_pass()
        self.worker_pass()
        self.assertEqual((calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE], '', []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((result['payload']['outcome'], result['payload']['reason']),
                             ('policy_reconciled', 'policy_recovery_interrupted'))

    def test_t47_discovery_never_settles_a_new_edit_with_the_previous_revision_receipt(self):
        self.config['compile']['triggers'].append('post_sync_source')
        self.edit('Revision with no candidates.\n')
        self.selected_pass()
        self.assertEqual(self.calls, [SOURCE])
        cursor, _ = self.discovery_observation(self.bound[0])
        cursor.unlink()
        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        events = []
        snapshot = wiki_freshness.snapshot_bytes

        def move_source(path, *, strict=False):
            if strict and path == self.root / SOURCE and not events:
                events.append(self.edit('A new edit reaches the provider.\n'))
            return snapshot(path, strict=strict)

        with patch.object(wiki_freshness, 'snapshot_bytes', side_effect=move_source):
            result = self.install.run_sync()
        self.assertEqual(result['wikiDiscovery']['receiptHits'], 0)
        event, = events
        self.assertNotIn(event['eventId'], self.settled())
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.selected_pass()
        self.verify_candidate(TARGET, 'new edit reaches the provider')
        self.selected_pass()
        self.assertEqual((self.calls, pending_text(self.queue)), ([SOURCE, SOURCE], ''))

    def test_t52_t54_terminal_transport_recovery_opens_only_a_changed_raw_revision(self):
        trace, script = self.start_recovery_transport(failures=4)
        self.config['compile']['triggers'].append('session_start_source')
        now = time.time()
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]):
            for elapsed, count in ((0, 1), (30, 2), (150, 3), (750, 4)):
                with patch.object(time, 'time', return_value=now + elapsed):
                    self.worker_pass()
                self.assertEqual(int(trace.read_text()), count)
            self.assertEqual((pending_text(self.queue), verify_rows(self.root)), ('', []))
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                terminal, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
                self.assertEqual(terminal['payload']['reason'], 'policy_recovery_transport_exhausted')
            with patch.object(time, 'time', return_value=now + 8 * 24 * 60 * 60):
                self.assertEqual(lifecycle.run_pass(str(self.root))['enqueued'], 0)
                self.assertEqual(pending_text(self.queue), '')
                self.edit('Edited canoe route source.\n')
                self.selected_pass()
                self.assertEqual(int(trace.read_text()), 4)
                self.edit('A different source revision for the stale card.\n')
                self.selected_pass()
                self.assertEqual(int(trace.read_text()), 5)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    results = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)
                    self.assertIn(terminal, results.values())
                    written, = (row for row in results.values() if row != terminal)
                    self.assertEqual(written['payload']['outcome'], 'cards_written')
                self.verify_candidate(TARGET, 'different source revision')
                self.selected_pass()
        self.assertEqual((int(trace.read_text()), pending_text(self.queue), verify_rows(self.root)), (5, '', []))

    def test_t54_manual_recompile_updates_a_terminal_receipt_without_changing_raw_bytes(self):
        trace, script = self.start_recovery_transport(failures=4)
        now = time.time()
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]):
            for elapsed in (0, 30, 150, 750):
                with patch.object(time, 'time', return_value=now + elapsed):
                    self.worker_pass()
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                (key, terminal), = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).items()
                self.assertEqual(terminal['payload']['reason'], 'policy_recovery_transport_exhausted')
            self.assertEqual((int(trace.read_text()), verify_rows(self.root), pending_text(self.queue)), (4, [], ''))

            card_image = (self.root / TARGET).read_bytes()
            revisions = wiki_freshness.card_revisions(card_image.decode('utf-8'))
            source_digest, _ = verify.manual_source_proof(self.root, self.config, revisions)
            self.assertIsNotNone(source_digest)
            approved = (hashlib.sha256(card_image).hexdigest(), source_digest)
            with patch.object(workspace, 'request_compile'):
                admitted = verify.enqueue_manual_recompile(self.root, self.config, TARGET,
                                                            approval=approved, before_insert=lambda: True)
            self.assertEqual(admitted['status'], 'queued', admitted)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                queued, = store.queued_jobs('source')
                self.assertTrue(queued['payload']['forceRecompile'])
            self.worker_pass()
            self.assertEqual(int(trace.read_text()), 5)
            self.verify_candidate(TARGET, 'Edited canoe route source.')
            self.assert_current_publication(source_count=1, eligible=(TARGET,))
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                (written_key, written), = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).items()
                self.assertEqual((written_key, written['bodyHash'], written['payload']['outcome']),
                                 (key, terminal['bodyHash'], 'cards_written'))
            self.edit('Edited canoe route source.\n')
            self.worker_pass()
        self.assertEqual((int(trace.read_text()), pending_text(self.queue), verify_rows(self.root)), (5, '', []))

    def tagged_writer(self, name, *, domain='compile'):
        repo = Path(__file__).resolve().parents[5]
        path = self.tmp / (name + '.py')
        path.write_bytes(subprocess.check_output([
            'git', '-C', str(repo), 'show', f'v1.1.16:memvane/wiki/{domain}/{name}.py']))
        return SimpleNamespace(**runpy.run_path(str(path), run_name=f'memvane.wiki.{domain}.{name}_tag'))

    def test_s08_s13_and_t08_excluded_review_closes_unpaid_and_reloads_same_image(self):
        self.config['compile']['verify']['enabled'] = True
        self.config['compile']['triggers'].append('post_sync_source')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit('Synthetic source for the compile loop.\n')
        self.worker_pass()
        self.assertEqual(self.calls, [SOURCE])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            extracted, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(extracted['payload']['outcome'], 'cards_written')
        self.calls.clear()  # Count the review and re-inclusion separately from initial extraction.
        card = self.root / TARGET
        original = card.read_bytes()
        before, = verify_rows(self.root)
        self.assertEqual(before['payload']['targetPath'], TARGET)
        fake = FakeEngines({'verify': {'verdict': 'pass', 'reasons': [],
            'claims': [{'claim': 'Synthetic seed fact.', 'quote': 'Synthetic source', 'supported': True}]}})
        settings = {**self.bound[0]['recallSettings'], 'skipPaths': ['/' + SOURCE]}
        excluded = ({**self.bound[0], 'recallSettings': settings}, self.bound[1])
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor), \
                patch.object(workspace, 'selected', return_value=excluded), patch.object(workspace, 'recheck'):
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
        ended, = verify_rows(self.root, states=('done',))
        self.assertEqual((ended['reason'], ended['payload'].get('_verdict')), ('source_folder_excluded', None))
        self.assertEqual((fake.calls, self.calls, verify_rows(self.root)), ([], [], []))
        self.assertEqual(card.read_bytes(), original)
        self.set_source_rules('/' + SOURCE)
        cursor, _ = self.discovery_observation(self.bound[0])
        cursor.unlink()
        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        self.set_source_rules()
        self.assertEqual(pending_text(self.queue), '')
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
            self.assertEqual(worker.reload_unreviewed_cards(self.root, self.config, selected_route=self.bound)['queued'], 1)
            pending, = verify_rows(self.root)
            self.assertEqual(pending['payload']['expectedTargetHash'], before['payload']['expectedTargetHash'])
            self.assertEqual(pending['payload']['sourceHash'], before['payload']['sourceHash'])
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
            self.assertEqual(worker.reload_unreviewed_cards(self.root, self.config, selected_route=self.bound)['queued'], 0)
        self.assertEqual(([call['task'] for call in fake.calls], self.calls), (['verify'], []))
        self.assertEqual(verify_rows(self.root), [])
        self.assertIn(b'\nstatus: verified\n', card.read_bytes())
        self.assert_current_publication(source_count=1, eligible=(TARGET,))

    def set_source_rules(self, *rules):
        self.exclude(*rules)
        self.config['skipPaths'] = list(rules)
        self.project.write_settings(skip_paths=rules)
        self.install.run_sync()
        self.bound = workspace.selected(self.root)

    def assert_current_publication(self, *, source_count, eligible):
        self.install.run_sync()
        with self.install.db() as db:
            count, = db.execute('SELECT count(*) FROM s_sources WHERE path=? AND gen_to IS NULL', (SOURCE,)).fetchone()
            cards = db.execute('SELECT path FROM s_cards WHERE gen_to IS NULL AND eligible=1').fetchall()
        self.assertEqual(count, source_count)
        self.assertCountEqual([path for path, in cards],
                              [str(Path(path).relative_to('.memvane/wiki')) for path in eligible])

    def verify_candidate(self, target, quote):
        fake = FakeEngines({'verify': {'verdict': 'pass', 'reasons': [],
            'claims': [{'claim': quote, 'quote': quote, 'supported': True}]}})
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[target])
        self.assertEqual([call['task'] for call in fake.calls], ['verify'])
        self.assertIn(b'\nstatus: verified\n', (self.root / target).read_bytes())

    def tagged_card_writers(self):
        return (self.tagged_writer('wiki_compile'), self.tagged_writer('verification_stamp', domain='verify'),
                self.tagged_writer('publish', domain='pipeline'))

    def tag_publish_verified(self, *, source=SOURCE, target=TARGET, title='Canoe route', writers=None):
        tag, stamp, publisher = self.tagged_card_writers() if writers is None else writers
        rev = self.project.revision(self.root / source)
        candidate = {**self.candidate(target, title, Path(target).stem),
                     'sourceRevisions': [rev], 'sources': [{k: rev[k] for k in ('kind', 'path', 'collection')}]}
        draft = tag.markdown_page(candidate, 'Fixture marker legacycanoeprobe.', 'generated', [], 'a' * 16)
        text = stamp.render_verification_text(draft, 'verified', 'codex', 'cross-engine',
                                             wiki_freshness.card_body_hash(draft), None,
                                             datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertIsNotNone(text)
        path = self.root / target
        path.parent.mkdir(parents=True, exist_ok=True)
        self.assertEqual(publisher.publish_card(self.root, self.project.wiki,
                                                path.relative_to(self.project.wiki), text).state, 'published')
        return path

    def test_s06_s14_released_legacy_card_is_hidden_and_returns_without_rewriting(self):
        card = self.tag_publish_verified()
        image = card.read_bytes()
        self.install.run_sync()

        def eligible():
            with self.install.db() as db:
                return db.execute('SELECT eligible FROM s_cards WHERE path=? AND gen_to IS NULL',
                                  ('concepts/canoe-route.md',)).fetchall()

        with self.install.db() as db:
            attestations = db.execute('SELECT a.verification_kind, f.binding_state FROM card_attestations a '
                                      'JOIN attestation_sources s USING(trust_digest) '
                                      'JOIN source_fingerprints f USING(fingerprint_id)').fetchall()
        self.assertEqual(attestations, [('legacy_verified', 'legacy_unbound')])
        self.assertEqual(eligible(), [(1,)])
        self.set_source_rules('/' + SOURCE)
        self.assertEqual(eligible(), [(0,)])
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.set_source_rules()
        self.assertEqual(eligible(), [(1,)])
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(card.read_bytes(), image)
        self.assertEqual((self.calls, verify_rows(self.root)), ([], []))
        self.assertEqual(pending_text(self.queue), '')

    def discovery_observation(self, decision):
        from memvane.wiki.intake import wiki_discovery

        return (wiki_discovery._paths(decision)[0],
                wiki_discovery._raw_snapshot(decision, [self.project.raw_name]))

    def use_released_cursor(self):
        decision = self.bound[0]
        cursor, _observed = self.discovery_observation(decision)
        cursor.unlink()
        released = self.tagged_writer('wiki_discovery', domain='intake')
        snapshot = released._raw_snapshot(decision, [self.project.raw_name])
        released.seed_source_snapshot(decision, snapshot, generation='released-source-state')
        return snapshot

    def test_u11_lifecycle_and_upgrade_discovery_share_the_same_revision_job(self):
        self.exercise_u11('session_start')

    def test_u11_different_triggers_reuse_the_verified_revision(self):
        self.exercise_u11('sync')

    def test_u11_same_receipt_prevents_repeat_extraction_when_card_proofs_are_absent(self):
        self.exercise_u11('sync', lose_proofs=True)

    def exercise_u11(self, grant_kind, *, lose_proofs=False):
        from memvane.wiki.compile import supersession
        self.config['compile']['triggers'].extend(['session_start_source', 'post_sync_source'])
        seed = self.bound[0]
        grant = intake.record_grant(seed, 'session_start', engine='claude')
        self.assertTrue(intake.activate_grant(seed, 'session_start', grant))
        self.install.run_sync()
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.calls, [SOURCE])
        self.calls.clear()

        fresh = 'rebuild/a.md'
        self.project.write_note(fresh, 'The released card cites these old bytes.\n')
        card = self.tag_publish_verified(source=fresh)
        self.set_source_rules('build', '/docs/')
        self.project.write_note(fresh, 'New verified content for both producers.\n')
        old = card.read_bytes()
        previous = self.use_released_cursor()
        self.assertTrue(any(key.endswith('/' + fresh) for key in previous))
        decision = self.bound[0]
        grant = intake.record_grant(decision, grant_kind, engine='claude')
        self.assertTrue(intake.activate_grant(decision, grant_kind, grant))
        with patch.dict(os.environ, {'QMD_ENGINE': 'claude'}):
            self.assertEqual(lifecycle.run_pass(str(self.root))['enqueued'], 1)
        self.install.run_sync()
        rows = [json.loads(line) for line in pending_text(self.queue).splitlines()]
        row, = rows
        self.assertEqual(row['source']['path'], fresh)
        self.config['compile']['verify']['enabled'] = True
        self.config['compile']['budget']['extractorPerRun'] = 1
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.selected_pass()
        self.verify_candidate(TARGET, 'both producers')
        self.assertNotEqual(card.read_bytes(), old)
        self.assertEqual((self.calls, self.cards(), verify_rows(self.root)), ([fresh], ['canoe-route.md'], []))
        if lose_proofs:
            self.answer = {'candidates': [self.candidate(FREE, 'Paddle care', 'paddle-care')]}
            replay = wiki_freshness.record_pending_refresh(self.root, fresh, 'claude')
            self.assertIsNotNone(replay)
            with patch.object(worker, 'selected_compiled_revision_card', return_value=None), \
                    patch.object(supersession, 'recorded', return_value=False):
                self.selected_pass()
            self.assertEqual(verify_rows(self.root), [])
            self.assertEqual(self.calls, [fresh])
            self.assertEqual(self.settled()[replay['eventId']]['reason'], 'source_extraction_recorded')
        self.install.run_sync()
        final = self.selected_pass()
        self.assertEqual(final['state'], 'drained', (final, pending_text(self.queue), self.calls,
                                                    pipeline.log_rows(self.root, 'candidate'), verify_rows(self.root)))
        self.assertEqual(self.calls, [fresh])

    def test_u09_tagged_retirement_receipt_and_archive_survive_reentry(self):
        self.tag_publish_verified()
        self.install.run_sync()
        self.use_released_cursor()
        original = (self.root / SOURCE).read_bytes()
        sha = self.project.revision(self.root / SOURCE)['sha256']
        self.project.git('rm', '-q', '--', SOURCE)
        self.project.commit('delete the released source', everything=False)
        tag = self.tagged_writer('wiki_source_retire', domain='lifecycle')
        result = tag.retire_deleted_source(self.root, self.config, workspace.selected(self.root),
                                           self.project.raw_name, SOURCE, sha)
        self.assertEqual(result['state'], 'retired')

        def receipts():
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                return store.meta_get('retirement.receipts.v1')

        archive, = (self.compile_dir / 'retired-wiki').glob('**/*.md')
        saved = (archive.read_bytes(), receipts())
        self.assertIsNotNone(saved[1])
        (self.root / SOURCE).write_bytes(original)
        self.install.run_sync()
        self.set_source_rules('/' + SOURCE)
        self.set_source_rules()
        self.assertEqual((archive.read_bytes(), receipts()), saved)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.cards(), self.calls, verify_rows(self.root)), ([], [], []))

    def test_u09_tagged_merged_loser_stays_archived_on_reentry(self):
        kept = self.tag_publish_verified()
        dropped = self.tag_publish_verified(target=FREE, title='Paddle care')
        removed_image = dropped.read_text()
        self.install.run_sync()
        tag_api = self.tagged_writer('api', domain='pipeline')
        winner, loser = [path.relative_to(self.project.wiki).as_posix() for path in (kept, dropped)]
        self.assertEqual(tag_api.queue_dedup_pairs(self.root, [{'pageA': winner, 'pageB': loser, 'score': .95}]), 1)
        entry, = tag_api.dedup_queue(self.root)
        writer = self.tagged_writer('wiki_dedup_resolve', domain='dedup')
        result = writer.resolve_entry(self.root, self.project.wiki, self.compile_dir, entry, 'merge', loser,
                                      laya_bound=workspace.selected(self.root))
        self.assertEqual(result['action'], 'deleted')
        self.assertFalse(dropped.exists())
        archived, = (self.compile_dir / 'dedup-recovery').iterdir()
        self.assertEqual(json.loads(archived.read_text())['content'], removed_image)
        archived_bytes = archived.read_bytes()
        saved = pipeline.log_rows(self.root, 'dedup_deleted')
        self.assertEqual(len(saved), 1)
        image = kept.read_bytes()
        self.use_released_cursor()
        self.install.run_sync()
        self.set_source_rules('/' + SOURCE)
        self.set_source_rules()
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.cards(), self.calls), (['canoe-route.md'], []))
        self.assertEqual((pipeline.log_rows(self.root, 'dedup_deleted'), kept.read_bytes()), (saved, image))
        self.assertEqual(archived.read_bytes(), archived_bytes)

    def test_u09_current_extraction_receipt_keeps_the_merged_loser_archived_across_cursor_loss(self):
        self.config['compile']['verify']['enabled'] = True
        self.config['compile']['triggers'].append('post_sync_source')
        self.answer = {'candidates': [self.candidate(path, title, slug) for path, title, slug in (
            (TARGET, 'Canoe route', 'canoe-route'), (FREE, 'Paddle care', 'paddle-care'))]}
        self.edit('One observed source for the two cards.\n')
        self.worker_pass()
        quote = 'One observed source'
        fake = FakeEngines({'verify': {'verdict': 'pass', 'reasons': [],
            'claims': [{'claim': quote, 'quote': quote, 'supported': True}]}})
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor) as adapter:
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET, FREE])
        self.assertCountEqual([call.args[1]['card']['path'] for call in adapter.call_args_list], [TARGET, FREE])
        self.assertEqual([call['task'] for call in fake.calls], ['verify', 'verify'])
        for rel in (TARGET, FREE):
            self.assertIn(b'\nstatus: verified\n', (self.root / rel).read_bytes())
        self.install.run_sync()
        loser = self.root / FREE
        image = loser.read_text()
        winner_rel, loser_rel = [(self.root / rel).relative_to(self.project.wiki).as_posix()
                                 for rel in (TARGET, FREE)]
        self.assertEqual(pipeline.queue_dedup_pairs(self.root, [
            {'pageA': winner_rel, 'pageB': loser_rel, 'score': .95}]), 1)
        repo = Path(__file__).resolve().parents[5]
        finished = subprocess.run([sys.executable, '-B', str(repo / 'entry/run.py'), 'wiki-dedup-resolve',
                                   '--cwd', str(self.root), '--index', '0', '--action', 'merge', '--delete', loser_rel],
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertEqual(json.loads(finished.stdout)['action'], 'deleted')
        self.assertEqual(pipeline.dedup_queue(self.root), [])
        archived, = (self.compile_dir / 'dedup-recovery').iterdir()
        saved = archived.read_bytes()
        self.assertEqual(json.loads(saved)['content'], image)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            initial, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        current = workspace.selected(self.root)[0]
        cursor, _ = self.discovery_observation(current)
        cursor.unlink()
        grant = intake.record_grant(current, 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(current, 'sync', grant))
        report = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((report['mode'], report['receiptHits'], report.get('queued', 0)), ('full', 1, 0))
        self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(list(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()), [initial])
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor) as adapter:
            verify.run(self.root, self.config, self.config['compile'])
        adapter.assert_not_called()
        self.assertEqual((self.calls, verify_rows(self.root), self.cards(), archived.read_bytes()),
                         ([SOURCE], [], ['canoe-route.md'], saved))
        self.assert_current_publication(source_count=1, eligible=(TARGET,))

    def test_u01_released_open_job_reuses_an_already_verified_source(self):
        writers = self.tagged_card_writers()
        card = self.tag_publish_verified(writers=writers)
        image = card.read_bytes()
        count = self.U01_CARDS
        for index in range(count - 1):
            name = f'legacy-{index:03d}'
            source = f'docs/{name}.md'
            self.project.write_note(source, f'Released fixture source {index}.\n')
            self.tag_publish_verified(source=source, target=f'.memvane/wiki/concepts/{name}.md', title=name,
                                      writers=writers)
        self.assertEqual(len(self.use_released_cursor()), count)
        self.bound = workspace.selected(self.root)
        queued = self.released_enqueue(self.root / SOURCE, bound=self.bound)
        self.assertEqual(queued['queued'], 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            original, = store.queued_jobs('source')
        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        for _ in range(12):
            step = self.install.run_sync()
            if step['state'] != 'pending':
                break
        self.assertIn(step['state'], ('indexed', 'unchanged'), step)
        report = step['wikiDiscovery']
        self.assertEqual((report['mode'], report['rediscoveredRevisions'], report['workerFreeKeys'],
                          report.get('queued', 0)), ('full', count, count, 0))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source', states=('queued', 'claimed')), [original])
        with self.install.db() as db:
            cards = db.execute('SELECT COUNT(*) FROM s_cards WHERE gen_to IS NULL AND eligible=1').fetchone()[0]
            members = db.execute('SELECT COUNT(*) FROM s_sources WHERE gen_to IS NULL').fetchone()[0]
        self.assertEqual((members, cards), (count, count))
        self.assertEqual(self.selected_pass()['state'], 'drained')
        reused = [row for row in pipeline.log_rows(self.root, 'candidate')
                  if row.get('reason') == 'already_compiled_revision']
        self.assertEqual(len(reused), 1)
        self.assertEqual((self.calls, verify_rows(self.root), card.read_bytes()), ([], [], image))
        self.assertEqual(pending_text(self.queue), '')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), {})
        next_sync = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((next_sync['mode'], next_sync.get('queued', 0)), ('delta', 0))

    def test_u01_open_edits_require_the_current_event_and_verified_bytes(self):
        stale = 'docs/stale.md'
        self.project.write_note(stale, 'Release bytes.\n')
        writers = self.tagged_card_writers()
        self.tag_publish_verified(writers=writers)
        self.tag_publish_verified(source=stale, target=FREE, writers=writers)
        self.use_released_cursor()
        for rel in (SOURCE, stale):
            self.assertEqual(self.released_enqueue(self.root / rel, bound=self.bound)['queued'], 1)
        event = self.edit((self.root / SOURCE).read_text())
        self.project.write_note(stale, 'Changed since release.\n')
        report = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((report['mode'], report['workerFreeKeys']), ('full', 0))
        unresolved = wiki_freshness.unresolved_pending_refreshes_strict(self.root)
        self.assertIn((SOURCE, event['eventId']), [(row['sourcePath'], row['eventId']) for row in unresolved])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.queued_jobs('source')), 2)
            self.assertEqual(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), {})

    def test_s15_lifecycle_refreshes_a_stale_legacy_card_on_reentry(self):
        card = self.tag_publish_verified()
        self.install.run_sync()
        before = card.read_bytes()
        self.set_source_rules('/' + SOURCE)
        self.project.write_note(SOURCE, 'Updated input for a legacy card.\n')
        self.assertEqual(lifecycle.run_pass(str(self.root))['enqueued'], 0)
        self.set_source_rules()
        with patch.dict(os.environ, {'QMD_ENGINE': 'claude'}):
            self.assertEqual(lifecycle.run_pass(str(self.root))['enqueued'], 1)
            self.assertEqual(lifecycle.run_pass(str(self.root))['enqueued'], 0)
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.selected_pass()
        self.verify_candidate(TARGET, 'Updated input')
        self.assertEqual((self.calls, self.cards()), ([SOURCE], ['canoe-route.md']))
        self.assertNotEqual(card.read_bytes(), before)
        self.assertEqual(list((self.compile_dir / 'retired-wiki').glob('**/*.md')), [])

    def test_s27_stale_legacy_source_with_a_tag_settlement_is_rediscovered_once(self):
        card = self.tag_publish_verified()
        image = card.read_bytes()
        self.config['compile']['triggers'].append('post_sync_source')
        self.install.run_sync()
        event = self.edit('New revision whose old compile could not produce a candidate.\n')
        sha = self.project.revision(self.root / SOURCE)['sha256']
        completed = self.tagged_writer('refresh_settlement').settle(self.root, event, sha, 'missing_candidates')
        self.assertTrue(completed)
        self.use_released_cursor()
        self.install.run_sync()
        self.set_source_rules('/' + SOURCE)
        cursor, _ = self.discovery_observation(self.bound[0])
        cursor.unlink()
        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        self.set_source_rules()
        job, = [json.loads(line) for line in pending_text(self.queue).splitlines()]
        self.assertEqual(job['contentRevision'], sha)
        self.assertEqual(lifecycle.run_pass(str(self.root))['enqueued'], 0)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        with self.install.db() as db:
            row = db.execute('SELECT eligible FROM s_cards WHERE path=? AND gen_to IS NULL',
                             ('concepts/canoe-route.md',)).fetchone()
            source = db.execute('SELECT count(*) FROM s_sources WHERE path=? AND gen_to IS NULL', (SOURCE,)).fetchone()
        self.assertEqual((row, source), ((0,), (1,)))
        self.assertEqual(card.read_bytes(), image)
        self.assertEqual(self.calls, [SOURCE])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((result['bodyHash'], result['payload']['outcome']), (sha, 'no_candidates'))
        self.set_source_rules('/' + SOURCE)
        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        self.set_source_rules()
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.calls, [SOURCE])
        self.assertEqual(pending_text(self.queue), '')

    def test_s05_only_the_negated_file_reenters_and_publishes_a_card(self):
        other = 'docs/neighbor.md'
        self.project.write_note(other, 'A still excluded neighbor.\n')
        self.set_source_rules('docs/', '!/' + SOURCE)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.project.write_note(SOURCE, 'Only the negated source can enter.\n')
        decision = self.bound[0]
        grant = intake.record_grant(decision, 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(decision, 'sync', grant))
        self.set_source_rules('docs/*', '!/' + SOURCE)
        self.assertEqual(len(pending_text(self.queue).splitlines()), 1)
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.selected_pass()
        self.verify_candidate(TARGET, 'negated source')
        self.install.run_sync()
        with self.install.db() as db:
            membership = {row[0] for row in db.execute('SELECT path FROM s_sources WHERE gen_to IS NULL')}
            eligible = db.execute('SELECT path FROM s_cards WHERE gen_to IS NULL AND eligible=1').fetchall()
        self.assertEqual(membership & {SOURCE, other}, {SOURCE})
        self.assertEqual(eligible, [('concepts/canoe-route.md',)])
        self.assertEqual((self.calls, self.cards(), verify_rows(self.root)), ([SOURCE], ['canoe-route.md'], []))

    def released_enqueue(self, source, *, bound=None, pending_only=False):
        from memvane.wiki.compile.tests.release_tags import archived_tag

        repository = Path(__file__).resolve().parents[5]
        bundle = archived_tag(repository, self.tmp, 'v1.1.16')
        module = 'memvane/wiki/intake/wiki_compile_enqueue.py'
        self.assertEqual((bundle / module).read_bytes(), subprocess.check_output([
            'git', '-C', str(repository), 'show', 'v1.1.16:' + module]))
        payload = {'hook_event_name': 'PostToolUse', 'cwd': str(self.root),
                   'engine': 'claude', 'tool_input': {'file_path': str(source)}}
        program = '''
import json, sys
from unittest.mock import patch
from memvane.wiki.intake.wiki_compile_enqueue import enqueue_payload
from memvane.wiki.workspace import api as workspace

payload, decision, pending = json.load(sys.stdin)
bound = tuple(decision) if decision is not None else None
with patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'request_compile'):
    print(json.dumps(enqueue_payload(payload, pending_only=pending, selected_route=bound)))
'''
        process = subprocess.run([sys.executable, '-B', '-c', program], cwd=bundle,
                                 input=json.dumps([payload, bound, pending_only]),
                                 env={**os.environ, 'PYTHONPATH': str(bundle)}, capture_output=True, text=True)
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def test_s21_tagged_pending_only_event_recovers_without_a_new_event(self):
        fresh = 'docs/recorded-by-release.md'
        source = self.project.write_note(fresh, 'A source the released edit hook observed.\n')
        result = self.released_enqueue(source, pending_only=True)
        self.assertEqual((result['reason'], result['queued']), ('pending_recorded', 1))
        event, = wiki_freshness.unresolved_pending_refreshes(self.root)
        self.assertEqual(pending_text(self.queue), '')
        self.set_source_rules('/' + fresh)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, self.cards(), self.settled()), ([], [], {}))
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes(self.root), [event])
        self.set_source_rules()
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        job = json.loads(pending_text(self.queue))
        self.assertEqual(job['pendingRefresh']['eventId'], event['eventId'])
        self.selected_pass()
        self.verify_candidate(TARGET, 'released edit hook')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, wiki_freshness.unresolved_pending_refreshes(self.root)), ([fresh], []))

    def test_t19_same_second_events_keep_distinct_ids_and_use_one_revision(self):
        from memvane.kernel import paths

        self.project.write_note(SOURCE, 'Same bytes in both events.\n')
        stamp = paths.now_iso()
        first, second = '2' * 32, '1' * 32
        with patch.object(paths, 'now_iso', return_value=stamp), \
                patch.object(uuid, 'uuid4', side_effect=[SimpleNamespace(hex=first), SimpleNamespace(hex=second)]):
            written = [wiki_freshness.record_pending_refresh(self.root, SOURCE, 'claude') for _ in range(2)]
        self.assertEqual([(event['eventId'], event['ts']) for event in written], [(first, stamp), (second, stamp)])
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 0)
        job = json.loads(pending_text(self.queue))
        self.assertEqual(job['pendingRefresh']['eventId'], second)
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.selected_pass()
        self.verify_candidate(TARGET, 'both events')
        self.assertEqual((self.calls, self.cards(), wiki_freshness.unresolved_pending_refreshes(self.root)),
                         ([SOURCE], ['canoe-route.md'], []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(receipt['payload']['outcome'], 'cards_written')
            self.assertEqual(store.queued_jobs('source'), [])
        self.assert_current_publication(source_count=1, eligible=(TARGET,))

    def test_s26_settled_same_sha_does_not_retry_after_exclusion(self):
        self.config['compile']['triggers'].append('post_sync_source')
        event = self.edit('An unchanged source whose extraction fails.\n')

        def fail(_argv, payload, _timeout, _root):
            self.calls.append(payload['source']['path'])
            return None, 'invalid_extractor_json', 0

        with patch.object(self, 'extract', side_effect=fail):
            self.assertEqual(self.selected_pass()['state'], 'drained')
        before = self.settled()
        self.assertEqual(list(before), [event['eventId']])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((result['payload']['outcome'], result['payload']['reason']),
                             ('terminal_failure', 'invalid_extractor_json'))
        for rules in (('/' + SOURCE,), (), (), ('/' + SOURCE,), ()):
            if not rules:
                cursor, _ = self.discovery_observation(self.bound[0])
                cursor.unlink()
            grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
            self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
            self.set_source_rules(*rules)
            self.assertEqual(self.selected_pass()['state'], 'drained')
            self.assertEqual((self.calls, self.cards(), verify_rows(self.root)), ([SOURCE], [], []))
            self.assertEqual(pending_text(self.queue), '')
            self.assertEqual(self.settled(), before)
            self.assert_current_publication(source_count=0 if rules else 1, eligible=())
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(list(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()), [result])

    def test_s29_two_changed_or_added_sources_publish_after_directory_reentry(self):
        self.config['compile']['triggers'].extend(['session_start_source', 'post_sync_source'])
        grant = intake.record_grant(self.bound[0], 'session_start', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'session_start', grant))
        self.install.run_sync()
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.calls, [SOURCE])
        self.calls.clear()
        staying = 'docs/still.md'
        added = 'docs/added.md'
        self.project.write_note(staying, 'No change while excluded.\n')
        settled = wiki_freshness.record_pending_refresh(self.root, staying, 'claude')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, self.settled()[settled['eventId']]['reason']), ([staying], 'not_refreshed'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipts = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertCountEqual([(item['payload']['source']['path'], item['payload']['outcome']) for item in receipts],
                                  [(SOURCE, 'no_candidates'), (staying, 'no_candidates')])
        self.calls.clear()
        decision = workspace.selected(self.root)[0]
        cursor, baseline = self.discovery_observation(decision)
        cursor.unlink()
        self.assertEqual(len(baseline), 2)
        intake.seed_source_snapshot(decision, baseline, generation='before-exclusion')
        self.set_source_rules('docs/')
        self.project.write_note(SOURCE, 'Changed source during exclusion.\n')
        self.project.write_note(added, 'Added source during exclusion.\n')
        self.install.run_sync()
        self.assertEqual(json.loads(cursor.read_bytes())['rawSnapshot'], {})
        self.assertEqual(pending_text(self.queue), '')
        with self.install.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM s_sources WHERE gen_to IS NULL').fetchone(), (0,))

        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        self.set_source_rules()
        rows = [json.loads(line) for line in pending_text(self.queue).splitlines()]
        self.assertCountEqual([row['source']['path'] for row in rows], [SOURCE, added])
        expected = {SOURCE: [TARGET, 'Canoe route', 'canoe-route'], added: [FREE, 'Paddle care', 'paddle-care']}
        self.config['compile']['verify']['enabled'] = True

        def extract(_argv, payload, _timeout, _root):
            path = payload['source']['path']
            self.calls.append(path)
            return {'candidates': [self.candidate(*expected[path])]}, None, 0

        quote = 'source during exclusion'
        fake = FakeEngines({'verify': {'verdict': 'pass', 'reasons': [],
                                      'claims': [{'claim': quote, 'quote': quote, 'supported': True}]}})
        with patch.object(self, 'extract', side_effect=extract):
            self.selected_pass()
            with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
                verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET, FREE])
            self.install.run_sync()
            self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertCountEqual(self.calls, [SOURCE, added])
        self.assertEqual([call['task'] for call in fake.calls], ['verify', 'verify'])
        with self.install.db() as db:
            membership = db.execute('SELECT path FROM s_sources WHERE gen_to IS NULL').fetchall()
            eligible = db.execute('SELECT path FROM s_cards WHERE eligible=1 AND gen_to IS NULL').fetchall()
        self.assertCountEqual(membership, [(SOURCE,), (staying,), (added,)])
        self.assertCountEqual(eligible, [('concepts/canoe-route.md',), ('concepts/paddle-care.md',)])
        self.assertEqual((verify_rows(self.root), pending_text(self.queue)), ([], ''))

    def test_t32_interrupted_unknown_policy_does_not_requeue_completed_work(self):
        self.config['compile']['verify']['enabled'] = True
        self.config['compile']['triggers'].append('post_sync_source')
        failed_source = 'docs/failing-notes.md'
        generated_source = 'docs/paddle-notes.md'
        legacy_source = 'docs/legacy-notes.md'
        (self.root / EXCLUDED).unlink()
        self.project.write_note(failed_source, 'A terminal compile failure.\n')
        self.project.write_note(generated_source, 'Unproven paddle advice.\n')
        self.project.write_note(legacy_source, 'The previous legacy citation.\n')
        legacy = self.tag_publish_verified(source=legacy_source)
        self.project.write_note(legacy_source, 'The current legacy citation.\n')
        self.set_source_rules()
        empty = self.edit('No extractable candidate.\n')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.calls, [SOURCE])
        failed = wiki_freshness.record_pending_refresh(self.root, failed_source, 'claude')

        def invalid(_argv, payload, _timeout, _root):
            self.calls.append(payload['source']['path'])
            return None, 'invalid_extractor_json', 0

        with patch.object(self, 'extract', side_effect=invalid):
            self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.settled()[failed['eventId']]['reason'], 'invalid_extractor_json')
        self.answer = {'candidates': [self.candidate(FREE, 'Paddle care', 'paddle-care')]}
        rejected_event = wiki_freshness.record_pending_refresh(self.root, generated_source, 'claude')
        waiting = self.selected_pass()
        self.assertEqual((waiting['state'], waiting['compilePass']['sourceRemaining']), ('pending', 0))
        review, = verify_rows(self.root)
        self.assertEqual((review['state'], review['payload']['targetPath']), ('queued', FREE))
        generated = self.root / FREE
        fake = FakeEngines({'verify': {'verdict': 'fail', 'reasons': ['Unsupported advice.'],
                                      'claims': [{'claim': 'Advice', 'quote': '', 'supported': False}]}})
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[FREE])
        completed, = verify_rows(self.root, states=('done',))
        self.assertEqual((completed['reason'], completed['payload']['_verdict']['verdict']), ('kept', 'fail'))
        self.answer = {'candidates': []}
        legacy_event = wiki_freshness.record_pending_refresh(self.root, legacy_source, 'claude')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertCountEqual(self.calls, [SOURCE, failed_source, generated_source, legacy_source])
        originals = tuple(path.read_bytes() for path in (generated, legacy))
        self.assertIn(b'\nstatus: generated\n', originals[0])

        current = workspace.selected(self.root)[0]
        cursor, baseline = self.discovery_observation(current)
        cursor.unlink()
        intake.seed_source_snapshot(current, baseline, generation='before-unknown')
        self.assertEqual(len(baseline), 4)
        self.assertEqual(len(fake.calls), 1)
        self.install.run_sync()

        def published_counts():
            with self.install.db() as db:
                return (db.execute('SELECT count(*) FROM s_sources WHERE gen_to IS NULL').fetchone()[0],
                        db.execute('SELECT count(*) FROM s_cards WHERE eligible = 1 AND gen_to IS NULL').fetchone()[0])

        self.assertEqual(published_counts(), (4, 0))
        rules = ['*[[:space:]]*']
        self.project.write_settings(skip_paths=rules)
        with patch.object(intake, 'drain_after_sync', side_effect=OSError('stop just after the head')):
            with self.assertRaisesRegex(OSError, 'stop just after the head'):
                self.install.run_sync()
        self.assertEqual(published_counts(), (0, 0))
        self.assertEqual(json.loads(cursor.read_bytes())['rawSnapshot'], baseline)
        self.set_source_rules(*rules)
        self.assertEqual(json.loads(cursor.read_bytes())['rawSnapshot'], {})
        self.exclude()
        self.config['skipPaths'] = []
        self.project.write_settings(skip_paths=[])
        report = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((report['rediscoveredRevisions'], report['receiptHits'], report.get('queued', 0)), (4, 4, 0))
        self.assertEqual(published_counts(), (4, 0))
        self.assertEqual(json.loads(cursor.read_bytes())['rawSnapshot'], baseline)
        self.assertEqual(json.loads(cursor.read_bytes())['pending'], {})
        self.assertEqual(worker.reload_unreviewed_cards(self.root, self.config, selected_route=self.bound)['queued'], 0)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertCountEqual(self.calls, [SOURCE, failed_source, generated_source, legacy_source])
        self.assertEqual((len(fake.calls), pending_text(self.queue)), (1, ''))
        self.assertEqual(verify_rows(self.root, states=('done',)), [completed])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            states = {event['event_id']: event['state'] for event in store.refresh_rows()}
            self.assertEqual(states, {empty['eventId']: 'settled', failed['eventId']: 'settled',
                                      rejected_event['eventId']: 'resolved', legacy_event['eventId']: 'settled'})
            self.assertEqual(len(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)), 4)
        self.assertEqual(tuple(path.read_bytes() for path in (generated, legacy)), originals)

    def test_s30_lifecycle_does_not_refresh_the_hidden_mixed_card(self):
        self.config['compile']['verify']['enabled'] = True
        card = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.verify_candidate(TARGET, 'Synthetic source')
        old = card.read_bytes()
        self.set_source_rules('/' + EXCLUDED)
        event = self.edit('Paddle advice only.\n')
        self.assertEqual(lifecycle.run_pass(str(self.root))['enqueued'], 0)
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes(self.root), [event])
        self.assertEqual(pending_text(self.queue), '')
        self.answer = {'candidates': [self.candidate(FREE, 'Paddle care', 'paddle-care')]}
        self.selected_pass()
        self.verify_candidate(FREE, 'Paddle advice only.')
        self.assertEqual((self.calls, self.cards()), ([SOURCE], ['canoe-route.md', 'paddle-care.md']))
        self.assertEqual(card.read_bytes(), old)
        self.assertEqual(lifecycle.run_pass(str(self.root))['enqueued'], 0)
        self.assertEqual(list((self.compile_dir / 'retired-wiki').glob('**/*.md')), [])
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, verify_rows(self.root)), ([SOURCE], []))

    def test_t06_unrelated_rule_change_after_generation_reuses_the_paid_answer(self):
        self.edit('A source with a pending refresh.\n')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        invoke = self.extract

        def change_settings(*args):
            result = invoke(*args)
            self.project.write_settings(skip_paths=['/unrelated/'])
            return result

        with patch.object(self, 'extract', side_effect=change_settings):
            with self.assertRaisesRegex(ValueError, 'host_decision_changed|selected_compile_proof_changed'):
                self.worker_pass()
        self.set_source_rules('/unrelated/')
        self.worker_pass()
        self.assertEqual((self.calls, self.cards()), ([SOURCE], ['canoe-route.md']))

    def test_t07_reexclusion_after_capacity_checkpoint_preserves_the_answer_for_reentry(self):
        from memvane.wiki.compile import source_result

        self.edit('A source with a pending refresh.\n')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        checkpoint = source_result.checkpoint

        def then_exclude(*args, **kwargs):
            checkpoint(*args, **kwargs)
            self.project.write_settings(skip_paths=['/' + SOURCE])

        with patch.object(source_result, 'checkpoint', side_effect=then_exclude):
            with self.assertRaisesRegex(ValueError, 'host_decision_changed|selected_compile_proof_changed'):
                self.worker_pass()
        self.set_source_rules('/' + SOURCE)
        self.worker_pass()
        self.set_source_rules()
        self.edit('A source with a pending refresh.\n')
        self.worker_pass()
        self.assertEqual((self.calls, self.cards()), ([SOURCE], ['canoe-route.md']))

    def test_t06_t07_policy_change_during_extraction_keeps_the_refresh_for_reentry(self):
        event = self.edit('A source with a pending refresh.\n')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}

        extract = self.extract

        def then_exclude(*args):
            answer = extract(*args)
            self.exclude('/' + SOURCE)
            self.config['skipPaths'] = ['/' + SOURCE]
            self.project.write_settings(skip_paths=['/' + SOURCE])
            return answer

        with patch.object(self, 'extract', side_effect=then_exclude):
            with self.assertRaisesRegex(ValueError, 'host_decision_changed|selected_compile_proof_changed'):
                self.worker_pass()
        self.assertEqual((self.calls, self.cards(), verify_rows(self.root)), ([SOURCE], [], []))
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes(self.root), [event])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(result['payload']['outcome'], 'source_excluded_after_extract')
            candidate, = result['payload']['pending']
            self.assertIn('replay', candidate)
        self.set_source_rules('/' + SOURCE)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, self.settled()), ([SOURCE], {}))
        self.assert_current_publication(source_count=0, eligible=())
        self.set_source_rules()
        self.config['compile']['verify']['enabled'] = True
        self.selected_pass()
        self.verify_candidate(TARGET, 'pending refresh')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, self.cards(), verify_rows(self.root)), ([SOURCE], ['canoe-route.md'], []))
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes(self.root), [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(result['payload']['outcome'], 'policy_reconciled')
            self.assertNotIn('pending', result['payload'])
            self.assertEqual(store.queued_jobs('source'), [])
        self.assert_current_publication(source_count=1, eligible=(TARGET,))

    def test_s12_t23_replace_row_survives_a_stop_before_source_ack(self):
        self.config['compile']['verify']['enabled'] = True
        card = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE)
        self.verify_candidate(TARGET, 'Synthetic source')
        image = card.read_bytes()
        self.set_source_rules('/' + SOURCE)
        self.edit('The source was edited during the exclusion.\n')
        self.set_source_rules()
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        with patch.object(worker, '_settle_claimed_source', side_effect=RuntimeError('stop before source ACK')):
            with self.assertRaisesRegex(RuntimeError, 'stop before source ACK'):
                self.worker_pass()
        pending, = verify_rows(self.root)
        self.assertEqual(pending['payload']['kind'], 'replace')
        self.assertIsNotNone(pending['image'])
        self.assertEqual(card.read_bytes(), image)
        self.assertEqual(self.calls, [SOURCE])
        self.verify_candidate(TARGET, 'edited during the exclusion')
        self.assertNotEqual(card.read_bytes(), image)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, verify_rows(self.root)), ([SOURCE], []))

    def test_u27_pending_replace_proof_leaves_the_only_grant_slot_for_the_tail(self):
        from memvane.wiki.intake import wiki_discovery

        self.config['compile']['triggers'].append('post_sync_source')
        self.config['compile']['verify']['enabled'] = True
        self.tag_publish_verified()
        self.set_source_rules('/docs/build/')
        self.project.write_note(SOURCE, 'The large review already covers these bytes.\n')
        revision = self.project.revision(self.root / SOURCE)
        candidate = self.candidate(TARGET, 'Canoe route', 'canoe-route')
        result = self.real_writer(self.root, {**candidate, 'trigger': 'post_tool_source', 'engine': 'claude',
            'sources': [{key: revision[key] for key in ('path', 'collection', 'kind')}],
            'sourceRevisions': [revision]})
        self.assertEqual(result['action'], 'updated')
        review, = verify_rows(self.root)
        self.assertEqual(review['payload']['kind'], 'replace')
        tail = 'docs/z-eligible.md'
        self.project.write_note(tail, 'This revision needs one paid slot.\n')
        cursor, _ = self.discovery_observation(self.bound[0])
        cursor.unlink()
        write = wiki_discovery._write

        def fail_cursor(target, data):
            if target == cursor:
                raise OSError('persistent cursor replacement failure')
            return write(target, data)

        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        with patch.object(wiki_discovery, '_write', side_effect=fail_cursor), \
                patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            discovery = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((discovery['workerFreeKeys'], discovery['queued'], discovery['cursorWrite']), (1, 1, 'retry'))
        rows = [json.loads(line) for line in pending_text(self.queue).splitlines()]
        self.assertEqual([item['source']['path'] for item in rows], [tail])
        self.assertEqual((self.calls, verify_rows(self.root)), ([], [review]))

    def test_u27_live_verified_proof_and_fifty_replacements_do_not_spend_the_tail_grant(self):
        from memvane.wiki.intake import wiki_discovery

        self.config['compile']['triggers'].append('post_sync_source')
        self.config['compile']['verify']['enabled'] = True
        self.config['compile']['budget']['verifyPerRun'] = 1
        writers = self.tagged_card_writers()
        self.set_source_rules('/docs/build/', '/' + SOURCE)
        for number in range(50):
            source = f'docs/a-{number:02d}.md'
            name = f'a-{number:02d}'
            target = f'.memvane/wiki/concepts/{name}.md'
            self.project.write_note(source, f'Previously verified fact {number}.\n')
            self.tag_publish_verified(source=source, target=target, title=f'Fact {number}', writers=writers)
            self.project.write_note(source, f'Replacement fact {number}.\n')
            revision = self.project.revision(self.root / source)
            result = self.real_writer(self.root, {**self.candidate(target, f'Fact {number}', name),
                'trigger': 'post_tool_source', 'engine': 'claude', 'sourceRevisions': [revision],
                'sources': [{key: revision[key] for key in ('path', 'collection', 'kind')}]})
            self.assertEqual(result['action'], 'updated')
        self.project.write_note('docs/b-verified.md', 'Live verified source.\n')
        self.tag_publish_verified(source='docs/b-verified.md', target=FREE, title='Verified source', writers=writers)
        with pipeline.open_pipeline(self.root) as store:
            reserved = store.claim_verify_batch(os.getpid(), uuid.uuid4().hex, budget=50)
        self.assertEqual(len(reserved['claimed']), 50)
        reviews = verify_rows(self.root)
        self.assertEqual(len(reviews), 50)
        self.assertEqual({row['state'] for row in reviews}, {'claimed'})
        tail = 'docs/z-eligible.md'
        tail_target = '.memvane/wiki/concepts/eligible-tail.md'
        self.project.write_note(tail, 'This revision needs the only paid slot.\n')
        self.answer = {'candidates': [self.candidate(tail_target, 'Eligible tail', 'eligible-tail')]}
        cursor, _ = self.discovery_observation(self.bound[0])
        cursor.unlink()
        write = wiki_discovery._write

        def fail_cursor(target, data):
            if target == cursor:
                raise OSError('persistent cursor replacement failure')
            return write(target, data)

        with patch.object(wiki_discovery, '_write', side_effect=fail_cursor), \
                patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'}):
            grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
            self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
            result = self.install.run_sync()['wikiDiscovery']
            self.assertEqual((result['workerFreeKeys'], result['queued'], result['cursorWrite']), (51, 1, 'retry'))
            queued, = (json.loads(line) for line in pending_text(self.queue).splitlines())
            self.assertEqual(queued['source']['path'], tail)
            self.worker_pass()
            self.verify_candidate(tail_target, 'This revision needs the only paid slot.')
            for _ in range(2):
                current = workspace.selected(self.root)[0]
                grant = intake.record_grant(current, 'sync', engine='claude')
                self.assertTrue(intake.activate_grant(current, 'sync', grant))
                check = self.install.run_sync()['wikiDiscovery']
                self.assertEqual((check['workerFreeKeys'], check.get('queued', 0), check['receiptHits']), (51, 0, 1))
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([tail], '', reviews))

    def test_t22_first_review_row_without_its_card_is_closed_after_exclusion(self):
        called = self.edit('Source for a first publication interrupted after queueing.\n')
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        with patch.object(pipeline, 'publish_card', side_effect=RuntimeError('stop after review row')):
            with self.assertRaisesRegex(RuntimeError, 'stop after review row'):
                self.worker_pass()
        row, = verify_rows(self.root)
        self.assertEqual((row['payload']['targetPath'], self.cards()), (TARGET, []))
        self.set_source_rules('/' + SOURCE)
        fake = FakeEngines({})
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, fake.calls, self.cards(), verify_rows(self.root)), ([SOURCE], [], [], []))
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes(self.root), [called])

    def test_t17_t25_publish_recovery_acks_the_same_intent_without_reverification(self):
        from memvane.sync import compile_intents

        self.edit('A source for an interrupted verification publication.\n')
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.selected_pass()
        self.assertEqual(self.calls, [SOURCE])
        before, = verify_rows(self.root)
        self.assertIn('sourceFingerprints', before['payload'])
        fake = FakeEngines({'verify': {'verdict': 'pass', 'reasons': [], 'claims': [
            {'claim': 'Verification publication.', 'quote': 'verification publication', 'supported': True}]}})
        publish = pipeline.publish_card

        def stop_after_file(*args, **kwargs):
            self.assertEqual(publish(*args, **kwargs).state, 'published')
            raise RuntimeError('stop after card publication')

        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
            with patch.object(pipeline, 'publish_card', side_effect=stop_after_file):
                with self.assertRaisesRegex(RuntimeError, 'stop after card publication'):
                    verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
            self.assertIn(b'\nstatus: verified\n', (self.root / TARGET).read_bytes())
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
        self.assertEqual([call['task'] for call in fake.calls], ['verify'])
        intents = self.install.state / 'provenance-intents'
        intent, = intents.glob('compile-*.json')
        with patch.object(compile_intents, '_ack', return_value=False) as interrupted:
            first = self.install.run_sync()
        interrupted.assert_called_once()
        self.assertEqual(first['state'], 'indexed')
        self.assertTrue(intent.is_file())
        again = self.install.run_sync()
        self.assertEqual(again['provenance']['consumed'], 1)
        self.assertEqual(again['generation'], first['generation'])
        self.assertFalse(intent.exists())
        self.assertEqual((self.calls, verify_rows(self.root)), ([SOURCE], []))

    def test_s20_t05_queued_refresh_is_inactive_then_recovers_the_same_event(self):
        event = self.edit('Edited while allowed.\n')
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        self.assertEqual(len(pending_text(self.queue).splitlines()), 1)
        self.set_source_rules('/' + SOURCE)
        for _ in range(2):
            self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, self.cards(), self.settled()), ([], [], {}))
        self.assertEqual(pending_text(self.queue).splitlines(), [])
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes(self.root), [event])
        self.set_source_rules()
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 0)
        recovery = json.loads(pending_text(self.queue))
        self.assertEqual(recovery['pendingRefresh']['eventId'], event['eventId'])
        self.selected_pass()
        self.assertEqual(self.calls, [SOURCE])
        self.assertEqual(verify_rows(self.root)[0]['payload']['targetPath'], TARGET)
        fake = FakeEngines({'verify': {'verdict': 'pass', 'reasons': [],
            'claims': [{'claim': 'Edited while allowed.', 'quote': 'Edited while allowed.', 'supported': True}]}})
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
        self.assertEqual([call['task'] for call in fake.calls], ['verify'])
        self.assertIn(b'\nstatus: verified\n', (self.root / TARGET).read_bytes())
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes(self.root), [])
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.calls, [SOURCE])

    def test_t09_t10_paid_review_stays_unpublished_until_source_is_included(self):
        self.config['compile']['verify']['enabled'] = True
        card = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE)
        original = card.read_bytes()

        def pass_then_exclude(_payload, _argv):
            self.project.write_settings(skip_paths=['/' + SOURCE])
            self.config['skipPaths'] = ['/' + SOURCE]
            return {'verdict': 'pass', 'reasons': [], 'claims': [
                {'claim': 'Synthetic seed fact.', 'quote': 'Synthetic source', 'supported': True}]}

        fake = FakeEngines({'verify': pass_then_exclude})
        with patch.object(engines, 'run_extractor', side_effect=fake.run_extractor):
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
            self.assertEqual(card.read_bytes(), original)
            self.assertEqual(verify_rows(self.root), [])
            ended, = verify_rows(self.root, states=('done',))
            self.assertEqual(ended['payload']['_verdict']['verdict'], 'pass')
            self.set_source_rules('/' + SOURCE)
            self.assertEqual(worker.reload_unreviewed_cards(self.root, self.config, selected_route=self.bound)['queued'], 0)
            self.set_source_rules()
            self.assertEqual(worker.reload_unreviewed_cards(self.root, self.config, selected_route=self.bound)['queued'], 1)
            verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
            self.assertEqual(worker.reload_unreviewed_cards(self.root, self.config, selected_route=self.bound)['queued'], 0)
        self.assertEqual([call['task'] for call in fake.calls], ['verify'])
        self.assertEqual((self.calls, verify_rows(self.root)), ([], []))
        self.assertIn(b'\nstatus: verified\n', card.read_bytes())

    def test_s22_reopens_the_same_sha_once_without_waiting_for_cooldown(self):
        self.exercise_s22(publish=True)

    def test_s22_does_not_repay_for_a_settled_reentry_after_another_toggle(self):
        self.exercise_s22(publish=False)

    def test_s31_second_target_exclusion_creates_exactly_one_more_resume(self):
        self.exercise_s22(publish=True, reexclude=True)

    def exercise_s22(self, *, publish, reexclude=False):
        tag = self.tagged_writer('wiki_compile')
        # Patching the namespace used by the tagged function also patches its two lookup helpers.
        tag._compile_locked.__globals__.update(
            judge_new_page_duplicate=lambda *_a, **_k: (None, None, {'outcome': 'unavailable'}),
            find_wiki_semantic_match=lambda *_a, **_k: (None, None))
        card = self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED, writer=tag)
        before = card.read_bytes()
        first = self.edit('Edited canoe route source.\n')
        sha = self.project.revision(self.root / SOURCE)['sha256']
        self.exclude('docs/build')
        candidate = self.candidate(TARGET, 'Canoe route', 'canoe-route')
        revision = self.project.revision(self.root / SOURCE)
        result = self.real_writer(self.root, {**candidate, 'trigger': 'post_tool_source', 'engine': 'claude',
            'sources': [{key: revision[key] for key in ('path', 'collection', 'kind')}],
            'sourceRevisions': [revision]}, writer=tag)
        self.assertEqual(result.get('reason'), REASON)
        self.assertTrue(self.tagged_writer('refresh_settlement').settle(self.root, first, sha, REASON))
        def scan():
            settings = {**self.bound[0]['recallSettings'], **self.decision['recallSettings']}
            bound = ({**self.bound[0], 'recallSettings': settings}, self.bound[1])
            with patch.object(workspace, 'selected', return_value=bound), \
                    patch.object(workspace, 'recheck'), patch.object(workspace, 'request_compile'), \
                    patch('memvane.wiki.lifecycle.wiki_lifecycle._recently_refreshed', return_value=True):
                return lifecycle.run_pass(str(self.root))['enqueued']

        self.assertEqual(scan(), 0)
        self.assertEqual(card.read_bytes(), before)
        self.exclude()
        self.assertEqual(scan(), 1)
        recovered, = wiki_freshness.unresolved_pending_refreshes(self.root)
        self.assertEqual(recovered['sourcePath'], SOURCE)
        self.assertNotEqual(recovered['eventId'], first['eventId'])
        self.assertEqual(scan(), 0)
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 0)
        earlier_calls = []
        if reexclude:
            self.exclude('docs/build')
            self.answer = {'candidates': [candidate]}
            self.selected_pass()
            self.assertEqual(self.calls, [SOURCE])
            self.assertEqual(self.settled()[recovered['eventId']]['reason'], REASON)
            self.assertEqual(verify_rows(self.root), [])
            self.assertEqual(scan(), 0)
            self.exclude()
            self.assertEqual(scan(), 1)
            resumed, = wiki_freshness.unresolved_pending_refreshes(self.root)
            self.assertNotIn(resumed['eventId'], {first['eventId'], recovered['eventId']})
            self.assertEqual(scan(), 0)
            self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
            earlier_calls = [SOURCE]
        if publish:
            self.config['compile']['verify']['enabled'] = True
            self.answer = {'candidates': [candidate]}
        report = self.selected_pass()
        expected_calls = earlier_calls if reexclude else [SOURCE]
        self.assertEqual(self.calls, expected_calls, (report, pipeline.log_rows(self.root, 'candidate')))
        self.assertEqual(pending_text(self.queue).splitlines(), [])
        self.assertEqual(card.read_bytes(), before)
        if publish:
            row, = verify_rows(self.root)
            self.assertEqual((row['payload']['kind'], row['payload']['targetPath']), ('replace', TARGET))
            verify_host = FakeEngines({'verify': {'verdict': 'pass', 'reasons': [],
                'claims': [{'claim': 'Synthetic seed fact.', 'quote': 'Edited canoe route source.',
                            'supported': True}]}})
            with patch.object(engines, 'run_extractor', side_effect=verify_host.run_extractor):
                verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
                verify.run(self.root, self.config, self.config['compile'], produced_targets=[TARGET])
            self.assertEqual([call['task'] for call in verify_host.calls], ['verify'])
            self.assertIn(b'\nstatus: verified\n', card.read_bytes())
            self.assertEqual(verify_rows(self.root), [])
        for rules in (('docs/build',), (), ()):
            self.exclude(*rules)
            self.assertEqual(scan(), 0)
            self.selected_pass()
        self.assertEqual(self.calls, expected_calls)

    def test_t36_t38_lock_busy_after_receipt_retries_only_the_discovery_ack(self):
        decision, cursor, _key, _revision = self.discovery_claim_before_ack()
        first = self.worker_with_busy_discovery(decision)
        self.assertEqual((first['processed'], first['completed'], first['remaining']), (1, 0, 1))
        self.assertEqual(self.calls, [SOURCE])
        self.assertEqual(json.loads(pending_text(self.queue))['_discoveryAckPending'], {'acknowledge': True})
        self.assertEqual(len(json.loads(cursor.read_bytes())['pending']), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            before, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(before['payload']['outcome'], 'no_candidates')
        second = self.worker_pass()
        self.assertEqual((second['completed'], second['remaining']), (1, 0))
        self.assertEqual((self.calls, verify_rows(self.root), self.cards()), ([SOURCE], [], []))
        self.assertEqual((json.loads(cursor.read_bytes())['pending'], pending_text(self.queue)), ({}, ''))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(list(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()), [before])
        cursor.unlink()
        decision = workspace.selected(self.root)[0]
        grant = intake.record_grant(decision, 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(decision, 'sync', grant))
        discovered = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((discovered['mode'], discovered['receiptHits'], discovered.get('queued', 0)), ('full', 1, 0))
        self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root), self.cards(), pending_text(self.queue)),
                         ([SOURCE], [], [], ''))

        for rules, members in ((('/' + SOURCE,), 0), ((), 1)):
            self.set_source_rules(*rules)
            self.assert_current_publication(source_count=members, eligible=())
        self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root), pending_text(self.queue)), ([SOURCE], [], ''))

    def test_t38_verified_backfill_result_survives_the_claim_ack_and_cursor_loss(self):
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        decision, cursor, _key, sha = self.discovery_claim_before_ack(marked=True)
        first = self.worker_with_busy_discovery(decision)
        self.assertEqual((first['completed'], first['remaining'], self.calls), (0, 1, [SOURCE]))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((receipt['bodyHash'], receipt['payload']['outcome']), (sha, 'cards_written'))
        self.verify_candidate(TARGET, 'A changed revision with no viable candidate.')
        card = (self.root / TARGET).read_bytes()
        cursor.unlink()
        self.worker_pass()
        current = workspace.selected(self.root)[0]
        grant = intake.record_grant(current, 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(current, 'sync', grant))
        report = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((report['receiptHits'], report.get('queued', 0)), (1, 0))
        self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root), self.cards(), (self.root / TARGET).read_bytes()),
                         ([SOURCE], [], ['canoe-route.md'], card))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(list(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()), [receipt])

    def test_t37_interrupted_base_retries_once_and_then_writes_a_terminal_receipt(self):
        self.edit('Source with two interrupted extractor entries.\n')

        def stop_after_entry(argv, payload, timeout, root):
            self.calls.append(payload['source']['path'])
            raise OSError('stopped after provider entry')

        self.extract = stop_after_entry
        for _ in range(2):
            with self.assertRaisesRegex(OSError, 'stopped after provider entry'):
                self.worker_pass()
            self.assertEqual(len(pending_text(self.queue).splitlines()), 1)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), {})
        for _ in range(2):
            self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root), self.cards()),
                         ([SOURCE, SOURCE], '', [], []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((result['payload']['outcome'], result['payload']['reason']),
                             ('interrupted', 'paid_attempt_stalled'))

    def test_t37_replacement_jobs_and_engines_share_two_ambiguous_entries(self):
        self.edit('A single revision survives three queue identities.\n')
        ids = []

        def stop(argv, payload, timeout, root):
            self.calls.append((payload['source']['path'], payload['engine']))
            raise OSError('ambiguous provider entry')

        with patch.object(self, 'extract', side_effect=stop), \
                patch.object(worker, 'resolve_extractor_argv', return_value=['fixture-extractor']):
            for engine, trigger in (('codex', 'post_sync_source'), ('claude', 'post_tool_source')):
                with self.assertRaisesRegex(OSError, 'ambiguous provider entry'):
                    self.worker_pass()
                with pipeline.open_pipeline(self.root) as store:
                    row, = store.claim_jobs('source', os.getpid(), 'replacement')
                    ids.append(row['jobId'])
                    store.finish_claim('source', 'replacement', [])
                    self.assertEqual(store.append_jobs('source', [dict(row['payload'], engine=engine,
                                                                        trigger=trigger)]), 1)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                row, = store.queued_jobs('source')
                ids.append(row['jobId'])
            self.worker_pass()
        self.assertEqual((len(set(ids)), self.calls, pending_text(self.queue), verify_rows(self.root)),
                         (3, [(SOURCE, 'claude'), (SOURCE, 'codex')], '', []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(row['payload']['outcome'], 'interrupted')
        self.edit('An independent revision after two ambiguous entries.\n')
        self.worker_pass()
        self.assertEqual(self.calls[-1], SOURCE)
        self.assertEqual(len(self.calls), 3)

    def test_t37_interrupted_base_recovers_once_and_verifies_the_accepted_answer(self):
        self.config['compile']['verify']['enabled'] = True
        self.edit('A successful recovery after an interrupted extraction.\n')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        extract = self.extract

        def stop_once(argv, payload, timeout, root):
            if not self.calls:
                self.calls.append(payload['source']['path'])
                raise OSError('stopped after provider entry')
            return extract(argv, payload, timeout, root)

        self.extract = stop_once
        with self.assertRaisesRegex(OSError, 'stopped after provider entry'):
            self.worker_pass()
        self.assertEqual((self.calls, verify_rows(self.root)), ([SOURCE], []))
        self.worker_pass()
        review, = verify_rows(self.root)
        self.assertEqual(review['payload']['targetPath'], TARGET)
        self.verify_candidate(TARGET, 'successful recovery after an interrupted extraction')
        self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE, SOURCE], '', []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
        self.assertEqual(result['payload']['outcome'], 'cards_written')

    def test_t37_known_writer_deferral_leaves_the_revision_crash_retry_unused(self):
        from memvane.wiki.pipeline.types import PAID_ATTEMPT_KIND

        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit('Checkpointed generation with a known writer rejection.\n')
        with patch.object(self, 'real_writer', return_value={'action': 'rejected', 'reason': 'writer_rejected'}):
            self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            slot, = [row for key, row in store.suppression_rows(PAID_ATTEMPT_KIND).items()
                     if key.startswith('source-extract:')]
            self.assertEqual((self.calls, slot['payload']['entered'], slot['payload']['retryUsed']),
                             ([SOURCE], False, False))

    def test_t44_repeat_writer_rejection_closes_the_durable_answer_without_another_extraction(self):
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit('The candidate cannot cross the same writer check twice.\n')
        now = time.time()
        remaining = []
        with patch.object(self, 'real_writer', return_value={'action': 'rejected', 'reason': 'writer_rejected'}) as writer:
            # The job's CompileWork retries the writer on its 30/120/600 second ladder, then closes.
            for elapsed in (0, 31, 152, 753, 754, 755):
                with patch.object(time, 'time', return_value=now + elapsed):
                    remaining.append(self.worker_pass()['remaining'])
        self.assertEqual((remaining, self.calls, writer.call_count), ([1, 1, 1, 0, 0, 0], [SOURCE], 4))
        self.assertEqual((self.cards(), verify_rows(self.root), pending_text(self.queue)), ([], [], ''))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((receipt['payload']['outcome'], receipt['payload']['reason']),
                             ('terminal_failure', 'writer_write_failed'))

    def test_t36_target_exclusion_retries_without_acknowledging_the_revision(self):
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.exercise_unacknowledged_discovery_retry(REASON, calls=[SOURCE])

    def test_t36_excluded_backfill_source_retries_without_acknowledging_the_revision(self):
        self.exercise_unacknowledged_discovery_retry('source_folder_excluded', marked=True)

    def test_t36_settled_backfill_job_retries_without_acknowledging_the_revision(self):
        self.exercise_unacknowledged_discovery_retry('initial_backfill_already_settled', marked=True)

    def discovery_claim_before_ack(self, *, marked=False):
        from memvane.wiki.intake import wiki_discovery

        self.config['compile']['triggers'].append('post_sync_source')
        decision = workspace.selected(self.root)[0]
        cursor, baseline = self.discovery_observation(decision)
        cursor.unlink()
        intake.seed_source_snapshot(decision, baseline, generation='before-edit')
        self.project.write_note(SOURCE, 'A changed revision with no viable candidate.\n')
        _path, observed = self.discovery_observation(decision)
        key = self.project.raw_name + '/' + SOURCE
        grant = intake.record_grant(decision, 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(decision, 'sync', grant))
        if marked:
            # A grant on an up-to-date cursor dispatches only initial backfill.
            cursor.unlink()
            intake.seed_source_snapshot(decision, observed, generation='after-edit')
            dispatched = intake.drain_after_sync(decision, intake.observe_grants(decision),
                                                  recheck=lambda: None, view_generation='after-edit',
                                                  raw_snapshot=observed)
            self.assertEqual(dispatched['initialBackfill']['dispatched'], 1)
            self.assertIn('initialBackfill', json.loads(pending_text(self.queue)))
            # Sync rebuilds the damaged cursor while the dispatched job is
            # still waiting in the queue. The dispatch has spent its grant.
            cursor.write_bytes(b'{"schema":')
            result = self.install.run_sync()
            self.assertEqual(result['wikiDiscovery']['rediscoveredRevisions'], 1)
            self.assertEqual(json.loads(cursor.read_bytes())['pending'], {key: observed[key]})
            return decision, cursor, key, observed[key]
        write = wiki_discovery._write

        def stop_before_ack(path, state):
            if path == cursor and not state['pending']:
                raise OSError('stop before cursor ACK')
            return write(path, state)

        with patch.object(wiki_discovery, '_write', side_effect=stop_before_ack):
            result = intake.drain_after_sync(decision, intake.observe_grants(decision), recheck=lambda: None,
                                             view_generation='after-edit', raw_snapshot=observed)
        self.assertEqual(result['cursorWrite'], 'retry')
        row = json.loads(pending_text(self.queue))
        self.assertEqual((row['source']['path'], 'initialBackfill' in row), (SOURCE, False))
        return decision, cursor, key, observed[key]

    def worker_with_busy_discovery(self, decision):
        from memvane.wiki.intake import wiki_discovery

        lock = wiki_discovery._paths(decision)[2]
        settle = intake.settle_job

        def settle_with_busy_cursor(*args, **kwargs):
            with wiki_discovery._locked(lock, 0), patch.object(wiki_discovery, 'WORKER_LOCK_SECONDS', 0):
                return settle(*args, **kwargs)

        with patch.object(intake, 'settle_job', side_effect=settle_with_busy_cursor):
            return self.worker_pass()

    def exercise_unacknowledged_discovery_retry(self, reason, *, marked=False, calls=()):
        self.set_source_rules('/' + EXCLUDED)
        decision, cursor, key, revision = self.discovery_claim_before_ack(marked=marked)
        if reason == 'source_folder_excluded':
            self.project.write_settings(skip_paths=['/' + EXCLUDED, '/' + SOURCE])
        if reason == 'initial_backfill_already_settled':
            intake.settle_job(workspace.selected(self.root), json.loads(pending_text(self.queue)))
        first = self.worker_with_busy_discovery(decision)
        self.assertEqual((first['processed'], first['completed'], first['remaining']), (1, 0, 1))
        self.assertIn(reason, {row.get('reason') for row in pipeline.log_rows(self.root, 'candidate')})
        self.assertEqual(json.loads(pending_text(self.queue))['_discoveryAckPending'], {'acknowledge': False})
        before = cursor.read_bytes()
        with patch.object(intake, 'settle_job', wraps=intake.settle_job) as settle:
            second = self.worker_pass()
        self.assertEqual([call.kwargs['acknowledge_discovery'] for call in settle.call_args_list], [False])
        self.assertEqual((second['completed'], second['remaining']), (1, 0))
        self.assertEqual((self.calls, verify_rows(self.root), pending_text(self.queue)), (list(calls), [], ''))
        self.assertEqual(cursor.read_bytes(), before)
        state = json.loads(before)
        self.assertEqual(state['pending'][key], revision)
        self.project.write_settings(skip_paths=[] if reason == REASON else ['/' + EXCLUDED])
        decision = workspace.selected(self.root)[0]
        _path, observed = self.discovery_observation(decision)
        grant = intake.record_grant(decision, 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(decision, 'sync', grant))
        intake.drain_after_sync(decision, intake.observe_grants(decision), recheck=lambda: None,
                                view_generation='reentry', raw_snapshot=observed)
        jobs = [json.loads(line) for line in pending_text(self.queue).splitlines()]
        self.assertEqual([(job['source']['path'], job['contentRevision']) for job in jobs
                          if job['source']['path'] == SOURCE], [(SOURCE, revision)])


    # -- main 통합 (progress doc 「main 통합: job 범위 답과 인계」) --------------------------
    # Each job keeps its own CompileWork. These cells drive the real claim path and writers:
    # a dead owner's claim dropped past the requeue limit, a new event of the same revision,
    # the policy recovery's binding row and a row the v1.1.16 worker wrote.
    def source_receipt(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            rows = list(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values())
        return rows[0]['payload'] if rows else None

    def open_job_id(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            job, = store.queued_jobs('source')
        return job['jobId']

    def drop_exhausted_claim(self):
        """A dead owner's claim past the requeue limit: the worker's own claim drops the job."""
        with pipeline.open_pipeline(self.root) as store:
            for attempt in range(MAX_REQUEUE_COUNT + 1):
                self.assertEqual(len(store.claim_jobs('source', _DEAD_OWNER, uuid.uuid4().hex)), 1)
                if attempt < MAX_REQUEUE_COUNT:
                    store.recover_dead_claims('source', lambda _pid: False, max_attempts=MAX_REQUEUE_COUNT + 1)
        with patch.dict(os.environ, {'QMD_FORCE_DEAD_PIDS': str(_DEAD_OWNER)}):
            self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            states = [row[0] for row in store._conn.execute('SELECT state FROM compile_jobs')]
        self.assertIn('dropped', states)

    def stop_first(self, stops):
        def extract(argv, payload, timeout, root):
            self.calls.append(payload['source']['path'])
            if len(self.calls) <= stops:
                raise OSError('owner stopped after provider entry')
            return json.loads(json.dumps(self.answer)), None, 0
        self.extract = extract

    # -- H1: claim exhausted, dropped, then a new event of the same revision -------------
    def test_h1_a_new_event_after_a_dropped_owner_spends_only_the_revision_retry(self):
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.stop_first(1)
        text = 'A revision whose first owner is dropped.\n'
        self.edit(text)
        with self.assertRaisesRegex(OSError, 'owner stopped'):
            self.worker_pass()
        dropped = self.open_job_id()
        self.drop_exhausted_claim()
        self.edit(text)
        for _ in range(2):
            self.worker_pass()
        self.assertEqual((self.calls, self.cards(), pending_text(self.queue)), ([SOURCE, SOURCE], ['canoe-route.md'], ''))
        self.assertEqual(self.source_receipt()['outcome'], 'cards_written')
        self.assertNotEqual(self.source_receipt()['jobId'], dropped)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertFalse(any(key.startswith('source-extract:') for key in store.suppression_rows(PAID_ATTEMPT_KIND)))

    # -- H2: the replacement owner stops too: a third job is not paid --------------------
    def test_h2_an_interruption_between_the_drop_and_the_new_answer_closes_the_revision(self):
        self.stop_first(2)
        text = 'A revision whose two owners stop after provider entry.\n'
        dropped = []
        for _ in range(2):
            self.edit(text)
            with self.assertRaisesRegex(OSError, 'owner stopped'):
                self.worker_pass()
            dropped.append(self.open_job_id())
            self.drop_exhausted_claim()
        self.edit(text)
        for _ in range(2):
            self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE, SOURCE], '', []))
        self.assertEqual(self.source_receipt()['outcome'], 'interrupted')
        self.assertEqual(len({*dropped, self.source_receipt()['jobId']}), 3)
        # A source edit is a new revision with its own admission.
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit('A new revision after the interrupted one.\n')
        self.worker_pass()
        self.assertEqual((len(self.calls), self.cards()), (3, ['canoe-route.md']))

    # -- H3: the policy recovery's paid row outlives its dropped job ---------------------
    def test_h3_a_left_policy_recovery_entry_settles_the_next_job_unpaid(self):
        trace, script = self.start_recovery_transport(failures=0)
        stopped = []

        def stop(argv, payload, timeout, root):
            stopped.append(payload['source']['path'])
            raise OSError('owner stopped after provider entry')

        self.extract = stop
        with self.assertRaisesRegex(OSError, 'owner stopped'):
            self.worker_pass()
        dropped = self.open_job_id()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            first, = (key for key in store.suppression_rows(PAID_ATTEMPT_KIND) if ':policy-recovery:' in key)
        self.assertTrue(first.startswith(f'compile:{dropped}:'))
        self.drop_exhausted_claim()
        self.extract = lambda *args: self.fail('a left recovery entry is not sent again')
        self.edit('Edited canoe route source.\n')
        for _ in range(2):
            self.worker_pass()
        self.assertEqual((stopped, pending_text(self.queue), verify_rows(self.root)), ([SOURCE], '', []))
        self.assertEqual((self.source_receipt()['outcome'], self.source_receipt()['reason']),
                         ('policy_reconciled', 'policy_recovery_interrupted'))
        self.assertNotEqual(self.source_receipt()['jobId'], dropped)

    # -- H4: a v1.1.16 worker's entered row, then the current worker -----------------------
    def test_h4_a_released_entered_row_leaves_one_current_extraction(self):
        text = 'A revision the released worker entered.\n'
        self.edit(text)
        repo = Path(__file__).resolve().parents[5]
        bundle = archived_tag(repo, self.tmp, 'v1.1.16')
        manifest = bundle / 'plugin.json'
        if not manifest.exists():
            manifest.write_bytes(subprocess.check_output(['git', 'show', 'v1.1.16:plugin.json'], cwd=repo))
        result = subprocess.run([sys.executable, '-B', '-c', '''
import argparse, contextlib, io, json, sys
from pathlib import Path
from unittest.mock import patch
from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.workspace import api as workspace

assert Path(worker.__file__).is_relative_to(Path.cwd())
root, queue, config, route = json.load(sys.stdin)
root, queue, route = Path(root), Path(queue), tuple(route)
def extract(*_args):
    raise OSError('interrupted released adapter invocation')
with patch.object(engines, 'run_extractor', side_effect=extract), patch.object(workspace, 'request_compile'), \\
        patch.object(worker, '_run_verify_pass'):
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            worker._main_locked(argparse.Namespace(json=True, flush_all=True), root, config,
                                config['compile'], queue, route)
    except OSError:
        pass
'''], input=json.dumps([str(self.root), str(self.queue), self.config, self.bound]), cwd=bundle,
            text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            legacy, = (row['payload'] for key, row in store.suppression_rows(PAID_ATTEMPT_KIND).items()
                       if key.startswith('compile:'))
        self.assertIs(legacy['entered'], True)
        self.drop_exhausted_claim()
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit(text)
        for _ in range(2):
            self.worker_pass()
        self.assertEqual((self.calls, self.cards(), pending_text(self.queue)), ([SOURCE], ['canoe-route.md'], ''))
        self.assertEqual(self.source_receipt()['outcome'], 'cards_written')

    # -- C: a writer terminal closes the same input, and both escapes stay open ------------
    def test_c_writer_terminal_closes_the_same_input_and_keeps_both_escapes(self):
        self.config['compile']['triggers'].append('post_sync_source')
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE)
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        text = 'A revision the writer cannot accept.\n'
        self.edit(text)
        now = time.time()
        with patch.object(self, 'real_writer', return_value={'action': 'rejected', 'reason': 'writer_rejected'}):
            for elapsed in (0, 31, 152, 753, 754):
                with patch.object(time, 'time', return_value=now + elapsed):
                    self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue)), ([SOURCE], ''))
        self.assertEqual((self.source_receipt()['outcome'], self.source_receipt()['reason']), ('terminal_failure', 'writer_write_failed'))
        # The same input settles closed: a hook event and a full sync sweep pay nothing.
        event = self.edit(text)
        self.worker_pass()
        self.assertEqual((self.calls, self.settled()[event['eventId']]['reason']), ([SOURCE], 'source_extraction_recorded'))
        cursor, _ = self.discovery_observation(self.bound[0])
        cursor.unlink()
        grant = intake.record_grant(self.bound[0], 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.bound[0], 'sync', grant))
        report = self.install.run_sync()['wikiDiscovery']
        self.assertEqual((report['receiptHits'], report.get('queued', 0)), (1, 0))
        self.worker_pass()
        self.assertEqual(self.calls, [SOURCE])
        # An approved manual recompile extracts the same revision again.
        self.config['compile']['verify']['enabled'] = True
        card_image = (self.root / TARGET).read_bytes()
        revisions = wiki_freshness.card_revisions(card_image.decode('utf-8'))
        source_digest, _ = verify.manual_source_proof(self.root, self.config, revisions)
        with patch.object(workspace, 'request_compile'):
            admitted = verify.enqueue_manual_recompile(self.root, self.config, TARGET, before_insert=lambda: True,
                                                        approval=(hashlib.sha256(card_image).hexdigest(), source_digest))
        self.assertEqual(admitted['status'], 'queued', admitted)
        self.worker_pass()
        self.assertEqual(self.calls, [SOURCE, SOURCE])
        # A source edit is a new revision with its own extraction.
        self.edit('A later revision of the same source.\n')
        self.worker_pass()
        self.assertEqual(self.calls, [SOURCE, SOURCE, SOURCE])

    # -- D: after a completion receipt, the next event of the revision is unpaid ----------
    def test_d_a_completion_receipt_settles_the_next_event_of_the_revision_unpaid(self):
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        text = 'A revision with a written card.\n'
        self.edit(text)
        self.worker_pass()
        self.assertEqual((self.calls, self.source_receipt()['outcome']), ([SOURCE], 'cards_written'))
        event = self.edit(text)
        self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue)), ([SOURCE], ''))
        self.assertIn(event['eventId'], self.settled())

    # -- r4 리뷰: 정책 복구의 유료 행, claim fence, CompileWork 재시도 -----------------------
    # Every cell drives the real worker and writer. The paid row under the binding's job key
    # is the recovery's one opportunity: deletion paths, claims and retries keep it bounded.
    def recovery_rows(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return {key: row['payload'] for key, row in store.suppression_rows(PAID_ATTEMPT_KIND).items()
                    if ':policy-recovery:' in key}

    def stop_recovery_entry(self):
        """H3's start: the recovery job enters the provider and its owner stops."""
        self.start_recovery_transport(failures=0)
        stopped = []

        def stop(argv, payload, timeout, root):
            stopped.append(payload['source']['path'])
            raise OSError('owner stopped after provider entry')

        self.extract = stop
        with self.assertRaisesRegex(OSError, 'owner stopped'):
            self.worker_pass()
        self.assertEqual(len(self.recovery_rows()), 1)
        return stopped

    def assert_next_job_settles_unpaid(self, stopped):
        self.extract = lambda *args: self.fail('a left recovery entry is not sent again')
        self.edit('Edited canoe route source.\n')
        for _ in range(2):
            self.worker_pass()
        self.assertEqual((stopped, pending_text(self.queue), verify_rows(self.root)), ([SOURCE], '', []))
        self.assertEqual((self.source_receipt()['outcome'], self.source_receipt()['reason']),
                         ('policy_reconciled', 'policy_recovery_interrupted'))
        self.assertEqual(self.recovery_rows(), {})

    # P1-1 b1: thirty days of retention after the owner was dropped.
    def test_r4_b1_retention_keeps_a_left_recovery_entry_until_its_receipt_settles(self):
        stopped = self.stop_recovery_entry()
        self.drop_exhausted_claim()
        later = time.time() + 31 * 86400
        report = pipeline.maintain(self.root, wiki_root=self.project.wiki, source_roots=[self.root],
                                   now=lambda: later)
        self.assertNotIn('stopped', report)
        self.assertEqual(len(self.recovery_rows()), 1)
        self.assert_next_job_settles_unpaid(stopped)

    # P1-1 b2: the owner ends normally while its source is excluded (finish_claim, zero days).
    def test_r4_b2_a_finished_owner_keeps_its_recovery_entry_across_a_source_toggle(self):
        stopped = self.stop_recovery_entry()
        self.set_source_rules('/' + SOURCE)
        self.worker_pass()
        self.assertEqual(pending_text(self.queue), '')
        self.assertEqual(len(self.recovery_rows()), 1)
        self.set_source_rules()
        self.assert_next_job_settles_unpaid(stopped)

    # P1-1 b3: three transport failures, a toggle, then the schedule continues to four sends.
    def test_r4_b3_transport_failures_survive_a_source_toggle(self):
        trace, script = self.start_recovery_transport(failures=10)
        now = time.time()
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]):
            for elapsed in (0, 30, 150):
                with patch.object(time, 'time', return_value=now + elapsed):
                    self.worker_pass()
            self.assertEqual(int(trace.read_text()), 3)
            self.set_source_rules('/' + SOURCE)
            with patch.object(time, 'time', return_value=now + 151):
                self.worker_pass()
            self.assertEqual(pending_text(self.queue), '')
            self.set_source_rules()
            self.edit('Edited canoe route source.\n')
            for elapsed in (152, 749, 750, 1400, 2100):
                with patch.object(time, 'time', return_value=now + elapsed):
                    self.worker_pass()
        self.assertEqual(int(trace.read_text()), 4)
        self.assertEqual((self.source_receipt()['outcome'], self.source_receipt()['reason']),
                         ('policy_reconciled', 'policy_recovery_transport_exhausted'))
        self.assertEqual((pending_text(self.queue), verify_rows(self.root), self.recovery_rows()), ('', [], {}))

    def cross_job_recovery(self, *, failures):
        """Job A's recovery records one transport failure and is dropped; a new event's job owns the next send."""
        trace, script = self.start_recovery_transport(failures=failures)
        now = time.time()
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]), \
                patch.object(time, 'time', return_value=now):
            self.worker_pass()
        self.assertEqual(int(trace.read_text()), 1)
        first = self.open_job_id()
        self.drop_exhausted_claim()
        self.edit('Edited canoe route source.\n')
        key, = self.recovery_rows()
        self.assertTrue(key.startswith(f'compile:{first}:'))
        return trace, script, now

    def steal_claim(self):
        job_id = job_extraction.SOURCE_JOB_ID.get()
        self.assertIsNotNone(job_id)
        with pipeline.open_pipeline(self.root) as store, store._write_tx() as cur:
            cur.execute('UPDATE compile_jobs SET claim_token=? WHERE job_id=?', (uuid.uuid4().hex, job_id))

    def lose_claim_around_reserve(self, trace, script, now, *, before):
        reserve = source_result.reserve

        def reserve_losing_claim(*args, **kwargs):
            if before:
                self.steal_claim()
            binding = reserve(*args, **kwargs)
            if not before:
                self.steal_claim()
            return binding

        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]), \
                patch.object(source_result, 'reserve', side_effect=reserve_losing_claim), \
                patch.object(time, 'time', return_value=now + 31):
            try:
                self.worker_pass()
            except (OSError, PipelineError):
                pass  # The worker that lost its claim may stop; only the provider entries count.
        self.assertEqual(int(trace.read_text()), 1)
        payload, = self.recovery_rows().values()
        self.assertEqual(payload['transport']['count'], 1)

    # P2-1 a1: the replacement owner loses its claim before the provider call.
    def test_r4_a1_a_lost_claim_before_the_cross_job_recovery_call_sends_nothing(self):
        self.lose_claim_around_reserve(*self.cross_job_recovery(failures=1), before=False)

    def test_r4_a1_a_lost_claim_before_the_cross_job_reservation_sends_nothing(self):
        self.lose_claim_around_reserve(*self.cross_job_recovery(failures=1), before=True)

    # P2-1 a2: the claim is lost while the provider runs; its failure belongs to no owner.
    def test_r4_a2_a_lost_claim_during_the_cross_job_call_keeps_the_transport_count(self):
        trace, script, now = self.cross_job_recovery(failures=2)
        run = self.extract

        def lose_then_send(*args):
            self.steal_claim()
            return run(*args)

        self.extract = lose_then_send
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]), \
                patch.object(time, 'time', return_value=now + 31):
            try:
                self.worker_pass()
            except (OSError, PipelineError):
                pass
        self.assertEqual(int(trace.read_text()), 2)
        payload, = self.recovery_rows().values()
        self.assertEqual(payload['transport']['count'], 1)

    # P3-1: the replacement job reports the bound recovery's transport wait.
    def test_r4_p3_1_a_replacement_job_waits_for_the_bound_recovery_transport(self):
        trace, script, now = self.cross_job_recovery(failures=1)
        with patch.object(worker, 'resolve_extractor_argv', return_value=[sys.executable, str(script)]), \
                patch.object(time, 'time', return_value=now + 5):
            self.worker_pass()
        self.assertEqual(int(trace.read_text()), 1)
        job_id = self.open_job_id()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            category, due = store.job_provider_availability('source', job_id, ('claude',),
                                                            store.provider_limits(), now + 6)
        self.assertEqual(category, 'settlementWaiting')
        self.assertAlmostEqual(due, now + 30, delta=1)

    # P3-2 (design check): a policy recovery's one paid generation is spent by a writer response rejection.
    def test_r4_p3_2_a_rejected_recovery_response_spends_the_one_paid_generation(self):
        self.start_recovery_transport(failures=0)
        sent = []

        def respond(argv, payload, timeout, root):
            sent.append(payload['source']['path'])
            return {'candidates': [{'title': 'Canoe route', 'targetPath': TARGET}]}, None, 0

        self.extract = respond
        for _ in range(3):
            self.worker_pass()
        self.assertEqual((sent, pending_text(self.queue), verify_rows(self.root)), ([SOURCE], '', []))
        self.assertEqual((self.source_receipt()['outcome'], self.source_receipt()['reason']),
                         ('policy_reconciled', 'writer_response_rejected'))

    def recovery_answered(self):
        """The recovery's paid answer, then a writer that finds the target in a different state."""
        self.start_recovery_transport(failures=0)
        answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}

        def respond(argv, payload, timeout, root):
            self.calls.append(payload['source']['path'])
            return json.loads(json.dumps(answer)), None, 0

        self.extract = respond

    def rewrite_target(self):
        """The target's machine section changes to a newer image; it stays a card the recovery could write.

        Returns the new image and the review rows at that point."""
        card = self.root / TARGET
        before = card.read_bytes()
        self.assertIn(b'Synthetic seed fact.', before)
        card.write_bytes(before.replace(b'Synthetic seed fact.', b'A newer synthetic fact.', 1))
        return card.read_bytes(), verify_rows(self.root)

    # P1-2 4A: the target image changes while the recovery's answer is written.
    def test_r4_4a_a_target_changed_under_the_recovery_writer_closes_without_a_stale_write(self):
        self.recovery_answered()
        writer, images = self.real_writer, []

        def change_then_write(root, candidate, **kwargs):
            if candidate.get('_policyRecovery') and not images:
                images.append(self.rewrite_target())
            return writer(root, candidate, **kwargs)

        with patch.object(self, 'real_writer', side_effect=change_then_write):
            self.assert_recovery_closed_without_writing_after(images)

    def assert_recovery_closed_without_writing_after(self, images):
        """``images`` holds the (card image, review rows) the target has after the other writer."""
        now = time.time()
        for elapsed in (0, 35, 160, 800):
            with patch.object(time, 'time', return_value=now + elapsed):
                self.worker_pass()
        card = self.root / TARGET
        image, reviews = images[0]
        self.assertEqual(card.read_bytes() if card.exists() else None, image)
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE, SOURCE], '', reviews))
        self.assertEqual(self.source_receipt()['outcome'], 'policy_reconciled')

    # P1-2 4B: the target is deleted while the recovery's answer is written.
    def test_r4_4b_a_target_deleted_under_the_recovery_writer_is_not_resurrected(self):
        self.recovery_answered()
        writer, images = self.real_writer, []

        def delete_then_write(root, candidate, **kwargs):
            if candidate.get('_policyRecovery') and not images:
                (self.root / TARGET).unlink()
                images.append((None, []))
            return writer(root, candidate, **kwargs)

        with patch.object(self, 'real_writer', side_effect=delete_then_write):
            self.assert_recovery_closed_without_writing_after(images)

    def stop_after_recovery_answer(self):
        self.recovery_answered()
        with patch.object(worker, '_publish_round', side_effect=OSError('stop before the first write')):
            with self.assertRaisesRegex(OSError, 'stop before the first write'):
                self.worker_pass()
        self.assertEqual(self.source_receipt()['outcome'], 'target_excluded')

    # P1-2: the owner stops with the recovery's answer held; the target changes before it resumes.
    def test_r4_4c_a_held_recovery_answer_is_not_bound_to_a_newer_target_image(self):
        self.stop_after_recovery_answer()
        self.assert_recovery_closed_without_writing_after([self.rewrite_target()])
        self.assertEqual(self.source_receipt()['reason'], 'policy_recovery_target_changed')

    def test_r4_4d_a_held_recovery_answer_does_not_resurrect_a_deleted_target(self):
        self.stop_after_recovery_answer()
        (self.root / TARGET).unlink()
        self.assert_recovery_closed_without_writing_after([(None, [])])
        self.assertEqual(self.source_receipt()['reason'], 'policy_recovery_target_changed')

    def owner_passes(self, count, stop='owner stopped after provider entry'):
        """Worker passes whose provider entries all stop; an owner that stopped returns its job."""
        for _ in range(count):
            try:
                self.worker_pass()
            except OSError as exc:
                self.assertEqual(str(exc), stop)

    def reclaimed_owners(self, first_job_passes):
        """Job A stops on its own claims and is dropped; job B, a new event, stops and is claimed again."""
        self.stop_first(10)
        text = 'A revision whose owners stop after provider entry.\n'
        self.edit(text)
        self.owner_passes(first_job_passes)
        self.drop_exhausted_claim()
        self.edit(text)
        self.owner_passes(4)
        self.assertEqual((self.calls, pending_text(self.queue), verify_rows(self.root)), ([SOURCE, SOURCE], '', []))
        self.assertEqual(self.source_receipt()['outcome'], 'interrupted')

    # P2-2 3A: A enters once and is dropped; B enters, stops and is claimed again.
    def test_r4_3a_a_replacement_job_reclaimed_after_its_stop_is_not_paid_a_third_time(self):
        self.reclaimed_owners(1)

    # P2-2 3B: A enters twice across two claims and is dropped; B gets no paid entry.
    def test_r4_3b_two_unreturned_entries_of_one_job_close_the_revision_for_the_next(self):
        self.reclaimed_owners(2)

    # P2-2 3C: an unknown host falls back after returned answers it cannot use; no crash retry is spent.
    def test_r4_3c_fallback_after_returned_unusable_answers_keeps_the_crash_retry(self):
        self.config['compile']['extractor']['builtins'] = ['claude', 'codex', 'hermes']
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        invoked = []

        def extract(argv, payload, timeout, root):
            invoked.append(payload['engine'])
            if len(invoked) < 3:
                return {'notes': 'no candidates'}, None, 0
            return json.loads(json.dumps(self.answer)), None, 0

        self.extract = extract
        self.project.write_note(SOURCE, 'A source two adapters answer without candidates.\n')
        self.assertIsNotNone(wiki_freshness.record_pending_refresh(self.root, SOURCE, 'unknown'))
        for _ in range(2):
            self.worker_pass()
        self.assertEqual((len(invoked), len(set(invoked)), self.cards(), pending_text(self.queue)),
                         (3, 3, ['canoe-route.md'], ''))
        self.assertEqual(self.source_receipt()['outcome'], 'cards_written')

    # P2-2 3D: answers lost before their checkpoint spend the crash retry; the next entry closes the revision.
    def test_r4_3d_answers_lost_before_their_checkpoint_close_the_revision_with_both_escapes(self):
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE)
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        prepare, lost = backfill_work.CompileWork.prepare, []

        def lose(work, extracted, engine):
            if not work.has_answer and len(lost) < 3:
                lost.append(engine)
                raise OSError('owner stopped after answer')
            return prepare(work, extracted, engine)

        with patch.object(backfill_work.CompileWork, 'prepare', lose):
            self.edit('A revision whose answers are lost before their checkpoint.\n')
            self.owner_passes(4, stop='owner stopped after answer')
        self.assertEqual((self.calls, len(lost), pending_text(self.queue), verify_rows(self.root)),
                         ([SOURCE, SOURCE], 2, '', []))
        self.assertEqual(self.source_receipt()['outcome'], 'interrupted')
        # Escape 1: an approved manual recompile extracts the same revision again.
        self.config['compile']['verify']['enabled'] = True
        card_image = (self.root / TARGET).read_bytes()
        revisions = wiki_freshness.card_revisions(card_image.decode('utf-8'))
        source_digest, _ = verify.manual_source_proof(self.root, self.config, revisions)
        with patch.object(workspace, 'request_compile'):
            admitted = verify.enqueue_manual_recompile(self.root, self.config, TARGET, before_insert=lambda: True,
                                                        approval=(hashlib.sha256(card_image).hexdigest(), source_digest))
        self.assertEqual(admitted['status'], 'queued', admitted)
        self.worker_pass()
        self.assertEqual((len(self.calls), self.source_receipt()['outcome']), (3, 'cards_written'))
        # Escape 2: a source edit is a new revision with its own extraction.
        self.edit('A later revision of the same source.\n')
        self.worker_pass()
        self.assertEqual(len(self.calls), 4)

    # P2-3: a survivor refresh of a recorded revision is not taken over by its open policy recovery.
    def test_r4_b1_survivor_refresh_is_not_taken_over_by_an_open_policy_recovery(self):
        deleted, shared = 'docs/deleted.md', '.memvane/wiki/concepts/shared-card.md'
        self.project.write_note(deleted, 'A co-source that is deleted later.\n')
        self.seed_card(TARGET, 'Canoe route', 'canoe-route', SOURCE, EXCLUDED)
        self.seed_card(shared, 'Shared card', 'shared-card', SOURCE, deleted)
        self.exclude('docs/build')
        self.answer = {'candidates': [self.candidate(TARGET, 'Canoe route', 'canoe-route')]}
        self.edit('Edited canoe route source.\n')
        self.worker_pass()
        self.assertEqual([item['target'] for item in self.source_receipt()['pending']], [TARGET])
        self.writes.clear()
        self.exclude()
        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [self.candidate(shared, 'Shared card', 'shared-card')]}
        revision = self.project.revision(self.root / deleted)['sha256']
        # The deletion is committed: no branch still shows the co-source (retirement's lineage check).
        self.project.git('add', '--', deleted)
        self.project.git('commit', '-qm', 'co-source')
        self.project.git('rm', '-q', '--', deleted)
        self.project.git('commit', '-qm', 'delete co-source')
        changed = {self.project.raw_name: {'root': str(self.root), 'created': [], 'updated': [],
                                           'deleted': [deleted], 'revisions': {deleted: revision}}}
        with patch.object(workspace, 'request_compile'):
            self.assertEqual(intake.enqueue_changed_sources(str(self.root), self.config, changed,
                                                            engine='claude')['queued'], 1)
        for _ in range(2):
            self.worker_pass()
        # The survivor refresh extracts once and writes the shared card, not the recovery's target.
        self.assertEqual((self.calls, self.writes), ([SOURCE, SOURCE], [(shared, 'updated')]))
        self.assertEqual([row['payload']['targetPath'] for row in verify_rows(self.root)], [shared])
        self.verify_candidate(shared, 'Revised synthetic fact.')
        for _ in range(PASSES):
            self.worker_pass()
        self.assertEqual((self.calls, pending_text(self.queue)), ([SOURCE, SOURCE], ''))
        self.assertNotIn(deleted, (self.root / shared).read_text(encoding='utf-8'))
        # The open recovery stays for a later job of the revision.
        self.assertEqual((self.source_receipt()['outcome'], [item['target'] for item in self.source_receipt()['pending']]),
                         ('target_excluded', [TARGET]))


@unittest.skipUnless(os.environ.get('MEMVANE_SCALE_TESTS') == '1', 'requires MEMVANE_SCALE_TESTS=1 (npm run test:scale)')
class ExcludedTargetSettlementLarge(ExcludedTargetSettlement):
    """U01 at full size: 500 released verified cards. The other tests have no size."""
    U01_CARDS = 500


for _name in dir(ExcludedTargetSettlement):
    if _name.startswith('test_') and _name != 'test_u01_released_open_job_reuses_an_already_verified_source':
        setattr(ExcludedTargetSettlementLarge, _name, None)
del _name
