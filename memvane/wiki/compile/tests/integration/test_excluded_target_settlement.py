"""A card whose source folder is excluded by ``skipPaths`` settles its refresh instead of retrying.

The real writer rejects a candidate with ``target_source_folder_excluded`` when the
existing target card cites a source under an excluded folder. Only a settings change
lifts that, so the job ends permanently: one extraction, an empty queue, a settled
event. Every assertion is a count of extractor calls, queue rows, settled events or
card files; the writer runs in this process against the selected decision whose
``skipPaths`` the test changes.
"""
import argparse
import io
import json
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from memvane.wiki.card import api as wiki_freshness
from memvane.wiki.compile import selected_execution as execution
from memvane.wiki.compile import wiki_compile as compiler
from memvane.wiki.compile import wiki_compile_worker as worker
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
PASSES = 4

EXCLUDED = 'docs/build/old-notes.md'
TARGET = '.memvane/wiki/concepts/canoe-route.md'
FREE = '.memvane/wiki/concepts/paddle-care.md'
REASON = 'target_source_folder_excluded'


class ExcludedTargetSettlement(FixtureCase):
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
                                self.config, self.config['compile'], self.queue, self.bound)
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
    def real_writer(self, root, candidate, **_kwargs):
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
            compiler._compile_locked(root, self.config, self.config['compile'], self.project.wiki, candidate)
        result = json.loads(output.getvalue())
        self.writes.append((candidate.get('targetPath'), result.get('action')))
        return result

    def exclude(self, *paths):
        self.decision['recallSettings']['skipPaths'] = list(paths)

    def seed_card(self, target, title, key, *sources):
        """A card the real writer created from ``sources`` while nothing was excluded."""
        revisions = [self.project.revision(self.root / rel) for rel in sources]
        refs = [{k: item[k] for k in ('kind', 'path', 'collection')} for item in revisions]
        result = self.real_writer(self.root, {
            'trigger': 'post_tool_source', 'engine': 'claude', 'title': title, 'canonicalKey': key,
            'summary': 'Synthetic seed fact.', 'suggestedType': 'concept', 'confidence': 'high',
            'targetPath': target, 'sources': refs, 'sourceRevisions': revisions})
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
        self.assertEqual(pipeline.log_rows(self.root, 'candidate')[-1]['action'], 'updated')
