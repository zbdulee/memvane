"""A compile pass that cannot read the Git skipPaths policy holds its work and pays nothing twice.

State table: docs/dev/progress-1.1.20-intake.md (cells C*, W*, R*, I*).
"""
import argparse
from contextlib import redirect_stdout
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

from memvane.wiki.card import api as wiki_freshness
from memvane.wiki.compile import selected_execution as execution
from memvane.wiki.compile import source_result
from memvane.wiki.compile import wiki_compile as compiler
from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.intake import wiki_compile_enqueue as enqueue
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.git_policy import GitPolicy, released_module
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.queue_files import pending_text
from tests.support.settings_fake import expanded, use_config

SOURCE = 'docs/canoe-route.md'
HELD = 'source_policy_unavailable'


class SourcePolicyUnavailable(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home)
        self.project.write_settings(skip_paths=['/docs/private/'])
        self.project.write_note(SOURCE, 'Synthetic canoe route.\n')
        self.project.git('add', '--', '.memvane/settings.json', 'docs')
        self.project.git('commit', '-qm', 'fixture')
        build_install(self, self.project)
        self.config = expanded(self.project, compile={
            'triggers': ['post_tool_source', 'post_sync_source'],
            'extractor': {'builtins': ['claude']}, 'verify': {'enabled': False}})
        self.config['skipPaths'] = ['/docs/private/']
        use_config(self, self.project, self.config)
        self.root = self.project.root
        self.bound = workspace.selected(self.root)
        self.assertEqual(self.bound[0]['recallSettings']['skipPaths'], ['/docs/private/'])
        (self.root / '.memvane/compile').mkdir(parents=True, exist_ok=True)
        self.queue = self.root / '.memvane/compile/source-queue.jsonl'
        self.policy = GitPolicy(self)
        self.calls = []
        self.answer = {'candidates': [self.candidate('canoe-route')]}

    def candidate(self, key):
        return {'title': key, 'canonicalKey': key, 'summary': 'Synthetic fact about ' + key + '.',
                'suggestedType': 'concept', 'confidence': 'high',
                'targetPath': '.memvane/wiki/concepts/' + key + '.md'}

    def enqueue(self, module=enqueue):
        changed = {self.project.raw_name: {'root': str(self.root), 'created': [SOURCE], 'updated': [], 'deleted': []}}
        with patch.object(workspace, 'request_compile'):
            result = module.enqueue_changed_sources(str(self.root), self.config, changed, engine='claude')
        self.assertEqual(result['queued'], 1, result)

    def edit(self):
        (self.root / SOURCE).write_text('Edited canoe route.\n', encoding='utf-8')
        return wiki_freshness.record_pending_refresh(self.root, SOURCE, 'claude')

    def extract(self, argv, payload, timeout, root):
        self.calls.append(payload['source']['path'])
        return json.loads(json.dumps(self.answer)), None, 0

    def writer_child(self, argv, *, input, **_kwargs):
        output = io.StringIO()
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root), redirect_stdout(output):
            code = compiler._compile_locked(self.root, self.config, self.config['compile'], self.project.wiki,
                                            json.loads(input), check='--check' in argv)
        return SimpleNamespace(returncode=code, stdout=output.getvalue(), stderr='')

    def worker_pass(self):
        output = io.StringIO()
        with patch.object(engines, 'run_extractor', side_effect=self.extract), \
                patch.object(worker, 'subprocess', SimpleNamespace(run=self.writer_child)), \
                patch.object(compiler, 'judge_new_page_duplicate',
                             return_value=(None, None, {'outcome': 'unavailable', 'reason': 'fixture'})), \
                patch.object(compiler, 'find_wiki_semantic_match', return_value=(None, None)), \
                patch.object(worker, 'gather_similar_pages', return_value=[]), \
                patch.object(worker, '_run_verify_pass'), patch.object(workspace, 'request_compile'), \
                patch.object(workspace, 'request_sync'), redirect_stdout(output):
            worker._main_locked(argparse.Namespace(json=True, flush_all=True), self.root,
                                self.config, self.config['compile'], self.queue, self.bound)
        return json.loads(output.getvalue())

    def idle(self):
        return execution._idle_locked(self.root, self.queue, self.queue.with_name('verify-queue.jsonl'), self.bound)

    def cards(self):
        return sorted(path.stem for path in (self.project.wiki / 'concepts').glob('*.md'))

    def queued(self):
        return len(pending_text(self.queue).splitlines())

    def receipts(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return [row['payload']['outcome'] for row in
                    store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()]

    def settled(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.settled_refreshes()

    def reasons(self):
        return [row.get('reason') for row in pipeline.log_rows(self.root, 'candidate')]

    def assert_written_once(self, *cards):
        self.worker_pass()
        self.assertEqual((self.calls, self.cards(), self.queued()), ([SOURCE], sorted(cards), 0))
        self.worker_pass()
        self.assertEqual((self.calls, self.receipts()), ([SOURCE], ['cards_written']))

    def check_job_held(self):
        with self.policy.unreadable():
            for _ in range(3):
                self.worker_pass()
                self.assertEqual((self.calls, self.cards(), self.queued()), ([], [], 1))
                # No progress: the wake backs off and its counted retries are capped.
                self.assertEqual((self.idle(), execution._backlog(self.root, self.queue, self.bound)), (False, 1))
        self.assertEqual(self.reasons(), [HELD] * 3)
        self.assert_written_once('canoe-route')

    def test_c1_a_job_waits_for_the_policy_and_then_writes_its_card(self):
        self.enqueue()
        self.check_job_held()

    def test_c2_a_job_the_1_1_19_sync_queued_waits_too(self):
        self.enqueue(released_module(self.tmp, 'v1.1.19', 'memvane.wiki.intake.wiki_compile_enqueue'))
        self.check_job_held()

    def test_c3_a_deletion_job_waits_and_a_readable_exclusion_still_ends_its_job(self):
        job = {'source': {'kind': 'file', 'path': SOURCE, 'collection': self.project.raw_name}, 'sourceDelete': True}
        seen = []

        def validate(bound):
            return worker.validate_source(self.root, self.config, job, bound, lambda *row: seen.append(row))

        with self.policy.unreadable():
            self.assertEqual(validate(self.bound), (False, True, []))
        excluding = {**self.bound[0], 'recallSettings': {**self.bound[0]['recallSettings'], 'skipPaths': ['/' + SOURCE]}}
        self.assertEqual(validate((excluding, self.bound[1])), (True, False, []))
        self.assertEqual(seen, [('deferred', HELD), ('skipped', 'source_folder_excluded')])

    def test_w1_a_paid_answer_outlives_more_unreadable_writes_than_the_writer_ladder_has(self):
        self.enqueue()
        with self.policy.during(compiler, '_compile_locked'):
            for _ in range(6):
                self.worker_pass()
                self.assertEqual((self.calls, self.cards(), self.queued(), self.receipts()), ([SOURCE], [], 1, []))
        self.assert_written_once('canoe-route')

    def test_w2_the_second_card_of_an_answer_is_written_by_a_later_pass(self):
        self.answer['candidates'].append(self.candidate('paddle-care'))
        self.enqueue()
        with self.policy.during(compiler, '_compile_locked', calls=(2,)):
            self.worker_pass()
        self.assertEqual((self.calls, self.cards(), self.queued(), self.receipts()),
                         ([SOURCE], ['canoe-route'], 1, []))
        self.assert_written_once('canoe-route', 'paddle-care')

    def test_w3_an_unreadable_policy_is_not_a_policy_rejection_of_the_revision(self):
        revision = self.project.revision(self.root / SOURCE)
        with self.policy.unreadable():
            self.assertIs(source_result._source_excluded(self.root, self.bound, revision), False)

    def test_r1_recovery_settles_nothing_it_could_not_check(self):
        event = self.edit()
        for patched in (self.policy.unreadable(), self.policy.during(worker, '_source_record')):
            with patched:
                self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 0)
            self.assertEqual((self.settled(), self.queued()), ({}, 0))
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes(self.root), [event])
        self.assert_written_once('canoe-route')

    def test_i1_an_owed_event_keeps_the_wake_and_a_settled_one_does_not(self):
        from memvane.wiki.compile import refresh_settlement

        event = self.edit()
        self.assertIs(self.idle(), False)
        with self.policy.unreadable():
            self.assertIsNone(self.idle())
            self.assertIsNone(execution._backlog(self.root, self.queue, self.bound))
        sha = self.project.revision(self.root / SOURCE)['sha256']
        self.assertTrue(refresh_settlement.settle(self.root, event, sha, 'not_refreshed'))
        with self.policy.unreadable():
            self.assertIs(self.idle(), True)
            self.assertEqual(execution._backlog(self.root, self.queue, self.bound), 0)
