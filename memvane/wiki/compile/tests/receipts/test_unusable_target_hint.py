"""An automatic extractor's ``targetPath`` that names no wiki card is a hint to ignore, not a rejection.

Observed answer: the extractor returned the raw source path (``docs/qa/alpha.md``) as ``targetPath``.
The writer rejected it as ``unsafe_target_path`` on every pass, and a frozen backfill answer replays the
same candidate, so the job stayed in ``partialCompile`` without a card. The worker now forwards a hint
only when it names a path inside the wiki; the writer's own path checks stay as they were. Every
assertion counts extractor calls, writer calls, queue rows or card files; the writer runs in this
process against a real project.
"""
import argparse
import io
import json
from contextlib import redirect_stdout
from unittest.mock import patch

from memvane.wiki.card import api as wiki_freshness
from memvane.wiki.compile import selected_execution as execution
from memvane.wiki.compile import wiki_compile as compiler
from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.compile.tests.writer_answer import compile_candidate_answer
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.queue_files import pending_text
from tests.support.settings_fake import expanded, use_config
from tests.support.wiki_handoff import verify_rows

SOURCE = 'docs/canoe-route.md'
CARD = '.memvane/wiki/concepts/canoe-route.md'
PASSES = 3


class UnusableTargetHint(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home)
        self.project.write_note(SOURCE, 'Synthetic source for the compile loop.\n')
        self.project.git('add', '--', '.memvane/settings.json', 'docs')
        self.project.git('commit', '-qm', 'fixture')
        build_install(self, self.project)
        self.config = expanded(self.project, compile={
            'budget': {'extractorPerRun': 10},
            'extractor': {'builtins': ['claude']}, 'verify': {'enabled': False}})
        use_config(self, self.project, self.config)
        self.root = self.project.root
        self.bound = workspace.selected(self.root)
        self.queue = self.root / '.memvane/compile/source-queue.jsonl'
        self.queue.parent.mkdir(parents=True, exist_ok=True)
        self.decision = {
            'state': 'candidate', 'projectRoot': str(self.root),
            'installId': 'a' * 32, 'scopeId': 'b' * 32, 'storeIncarnation': 'c' * 32,
            'recallSettings': {'skipPaths': []},
            'collections': [{'name': self.project.raw_name, 'role': 'raw', 'sourceRoot': str(self.root)},
                            {'name': self.project.wiki_name, 'role': 'wiki', 'sourceRoot': str(self.project.wiki)}]}
        self.calls = []
        self.writes = []

    def extract(self, argv, payload, timeout, root):
        self.calls.append(payload['source']['path'])
        return json.loads(json.dumps(self.answer)), None, 0

    def real_writer(self, root, candidate, *, final_reason=None, check=False):
        """``worker.compile_candidate`` in this process: its ``--budget-final`` and ``--check`` flags and answer check."""
        output = io.StringIO()
        bound = (self.decision, {'productRouteAllowed': True})
        with workspace.card_write_lock(root), workspace.mutation_lock(root), \
                patch.object(workspace, 'selected', return_value=bound), \
                patch.object(workspace, 'recheck'), patch.object(execution, 'recheck'), \
                patch.object(compiler, 'judge_new_page_duplicate',
                             return_value=(None, None, {'outcome': 'unavailable', 'reason': 'fixture'})), \
                patch.object(compiler, 'find_wiki_semantic_match', return_value=(None, None)), \
                patch.object(workspace, 'request_sync'), \
                patch.object(workspace, 'append_activity'), redirect_stdout(output):
            code = compiler._compile_locked(root, self.config, self.config['compile'], self.project.wiki, candidate,
                                            budget_final=final_reason, check=check)
        result = compile_candidate_answer(code, output.getvalue())
        if not check:
            self.writes.append((candidate.get('targetPath'), result.get('action') if result else None))
        return result

    def worker_pass(self):
        output = io.StringIO()
        with patch.object(engines, 'run_extractor', side_effect=self.extract), \
                patch.object(worker, 'gather_similar_pages', return_value=[]), \
                patch.object(worker, '_run_verify_pass'), \
                patch.object(workspace, 'request_compile'), \
                patch.object(worker, 'compile_candidate', side_effect=self.real_writer), \
                redirect_stdout(output):
            worker._main_locked(argparse.Namespace(json=True, flush_all=True), self.root,
                                self.config, self.config['compile'], self.queue, self.bound)
        return json.loads(output.getvalue())

    def edit(self):
        (self.root / SOURCE).write_text('Edited canoe route source.\n', encoding='utf-8')
        event = wiki_freshness.record_pending_refresh(self.root, SOURCE, 'claude')
        self.assertIsNotNone(event)
        return event

    def candidate(self, target):
        item = {'title': 'Canoe route', 'canonicalKey': 'canoe-route', 'summary': 'Synthetic canoe fact.',
                'suggestedType': 'concept', 'confidence': 'high'}
        if target is not None:
            item['targetPath'] = target
        return item

    def run_passes(self, target):
        self.answer = {'candidates': [self.candidate(target)]}
        self.edit()
        for _ in range(PASSES):
            self.worker_pass()

    def queue_rows(self):
        return [line for line in pending_text(self.queue).splitlines() if line.strip()]

    def cards(self):
        return sorted(path.relative_to(self.root).as_posix()
                      for path in (self.root / '.memvane/wiki').rglob('*.md')
                      if path.name not in ('index.md', 'log.md'))

    def assert_settled_with_card(self):
        self.assertEqual(self.cards(), [CARD])
        # One extraction, one write that carried no hint, an empty queue, nothing kept for a retry.
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.writes, [(None, 'created')])
        self.assertEqual(self.queue_rows(), [])
        self.assertEqual([row for row in pipeline.log_rows(self.root, 'candidate')
                          if row.get('reason') == 'writer_rejected'], [])
        self.assertFalse((self.root.parent / 'escape.md').exists())

    def test_the_raw_source_path_as_target_path_still_creates_the_card(self):
        self.run_passes(SOURCE)
        self.assert_settled_with_card()

    def test_absolute_hint_is_dropped_before_the_writer(self):
        self.run_passes(str(self.root.parent / 'escape.md'))
        self.assert_settled_with_card()

    def test_traversal_hint_is_dropped_before_the_writer(self):
        self.run_passes('../escape.md')
        self.assert_settled_with_card()

    def test_hidden_directory_hint_is_dropped_before_the_writer(self):
        self.run_passes('.git/config')
        self.assert_settled_with_card()
        self.assertTrue((self.root / '.git').is_dir())

    def test_a_project_relative_wiki_hint_is_forwarded_unchanged(self):
        self.run_passes(CARD)
        self.assertEqual(self.cards(), [CARD])
        self.assertEqual(self.writes, [(CARD, 'created')])

    def test_a_wiki_relative_hint_is_forwarded_unchanged(self):
        self.run_passes('concepts/canoe-route.md')
        self.assertEqual(self.cards(), [CARD])
        self.assertEqual(self.writes, [('concepts/canoe-route.md', 'created')])

    def seed_card(self, title, key, source):
        """A card the real writer created at ``CARD`` from ``source``."""
        revision = self.project.revision(self.root / source)
        result = self.real_writer(self.root, {
            'trigger': 'post_tool_source', 'engine': 'claude', 'title': title, 'canonicalKey': key,
            'summary': 'Synthetic seed fact.', 'suggestedType': 'concept', 'confidence': 'high',
            'targetPath': CARD, 'sources': [{k: revision[k] for k in ('kind', 'path', 'collection')}],
            'sourceRevisions': [revision]})
        self.assertEqual(result['action'], 'created')
        self.writes.clear()
        self.config['compile']['verify']['enabled'] = True
        return (self.root / CARD).read_bytes()

    def test_a_dropped_hint_never_replaces_an_unrelated_card_at_the_slug(self):
        self.project.write_note('docs/old.md', 'Synthetic unrelated source.\n')
        before = self.seed_card('Existing topic', 'existing-topic', 'docs/old.md')
        self.run_passes(SOURCE)
        self.assertEqual(self.writes, [(None, 'merge-needed')])
        self.assertEqual((self.root / CARD).read_bytes(), before)
        self.assertEqual(verify_rows(self.root), [])
        self.assertEqual(self.queue_rows(), [])

    def test_a_wiki_hint_naming_the_same_card_still_updates_it(self):
        before = self.seed_card('Canoe route', 'canoe-route', SOURCE)
        self.run_passes(CARD)
        self.assertEqual(self.writes, [(CARD, 'updated')])
        # An update of an existing card is a reviewed replacement: one replace row, the card as it was.
        row, = verify_rows(self.root)
        self.assertEqual((row['payload']['kind'], row['payload']['targetPath']), ('replace', CARD))
        self.assertEqual((self.root / CARD).read_bytes(), before)

    def test_a_list_suggested_type_is_written_as_a_concept(self):
        self.answer = {'candidates': [{**self.candidate(SOURCE), 'suggestedType': []}]}
        self.edit()
        for _ in range(PASSES):
            self.worker_pass()
        self.assert_settled_with_card()
