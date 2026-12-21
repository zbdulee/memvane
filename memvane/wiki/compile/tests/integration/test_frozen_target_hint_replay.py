"""A frozen backfill answer the released worker left half-written finishes on the current worker.

The released writer (v1.1.12+rev.3, 07daaade) rejects an extractor ``targetPath`` that names the
raw source (``docs/qa/alpha.md``) as ``unsafe_target_path``. An initialBackfill job stores its paid
answer in ``backfill_checkpoints`` before the first write, and a retry replays that answer for the
siblings still unwritten, so the released worker rejected the same candidate on every pass and the
job stayed ``partialCompile``. The state here comes from the released dispatch, worker and writer
run from an archive of that commit. The current worker then retries it once: no extraction, no
second write of the published sibling, one new card, the checkpoint settled and the queue empty.
Every assertion is a count or a stage.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from memvane.wiki.pipeline import api as pipeline
from tests.support.case import FixtureCase
from tests.support.project import make_project
from tests.support.queue_files import pending_text
from tests.support.settings_fake import expanded, use_config

REPO = Path(__file__).resolve().parents[5]
TESTS = Path(__file__).resolve().parents[1]
DISPATCH = TESTS / 'tagged_backfill_return.py'
WORKER = TESTS / 'tagged_frozen_hint.py'
UPGRADE_WORKER = TESTS / 'tagged_frozen_upgrade.py'
RELEASE = 'v1.1.12+rev.3'
RELEASE_COMMIT = '07daaadef72ec75922b99145245433d68dcc7bf4'
SHARED_RELEASE = 'v1.1.15'
SHARED_RELEASE_COMMIT = 'f03a5904f5e8b04a3a8ed4a9c01d5f30ea68f873'

SOURCE = 'docs/qa/alpha.md'
SIBLING_CARD = '.memvane/wiki/concepts/paddle-care.md'
HINTED_CARD = '.memvane/wiki/concepts/canoe-route.md'
ANSWER = {'candidates': [
    {'title': 'Paddle care', 'canonicalKey': 'paddle-care', 'summary': 'Synthetic paddle fact.',
     'suggestedType': 'concept', 'confidence': 'high'},
    {'title': 'Canoe route', 'canonicalKey': 'canoe-route', 'summary': 'Synthetic canoe fact.',
     'suggestedType': 'concept', 'confidence': 'high', 'targetPath': SOURCE},
]}


class FrozenTargetHintReplay(FixtureCase):
    def release_tree(self, tag=RELEASE, revision=RELEASE_COMMIT):
        archive = subprocess.run(['git', 'archive', revision, 'memvane', 'entry', 'package.json'],
                                 cwd=REPO, check=True, capture_output=True).stdout
        commit = subprocess.run(['git', 'get-tar-commit-id'], input=archive, check=True,
                                capture_output=True).stdout.decode().strip()
        self.assertEqual(commit, revision)
        tree = self.tmp / tag
        tree.mkdir()
        subprocess.run(['tar', '-x', '-C', str(tree)], input=archive, check=True)
        self.assertEqual(json.loads((tree / 'package.json').read_text(encoding='utf-8'))['version'],
                         tag.split('+', 1)[0][1:])
        return tree

    def child(self, tree, script, request):
        request = {'home': str(self.home), **request}
        child = subprocess.run([sys.executable, '-B', str(script)], cwd=str(tree), input=json.dumps(request),
                               env={**os.environ, 'PYTHONPATH': str(tree), 'PYTHONNOUSERSITE': '1'},
                               encoding='utf-8', capture_output=True)
        self.assertEqual(child.returncode, 0, child.stderr)
        return json.loads(child.stdout)

    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, dirname='frozen-hint', git=False)
        self.root = self.project.root
        source = self.project.write_note(SOURCE, 'Synthetic canoe and paddle notes.\n')
        self.key = self.project.raw_name + '/' + SOURCE
        self.snapshot = {self.key: self.project.revision(source)['sha256']}
        state = self.tmp / 'state'
        state.mkdir(mode=0o700)
        journal = state / 'install-journal.sqlite'
        journal.touch()
        roots = {self.project.raw_name: str(self.root), self.project.wiki_name: str(self.project.wiki)}
        decision = {'scopeId': 'a' * 32, 'storeIncarnation': 'b' * 32, 'installId': 'c' * 32,
                    'projectRoot': str(self.root), 'journalPath': str(journal),
                    'recallSettings': {'skipPaths': []}, 'storePath': str(state / 'store.sqlite'),
                    'collectionRoots': roots,
                    'collections': [{'name': name, 'role': role, 'sourceRoot': roots[name]}
                                    for name, role in ((self.project.raw_name, 'raw'),
                                                       (self.project.wiki_name, 'wiki'))]}
        self.bound = [decision, {'productRouteAllowed': True}]
        self.state = state
        use_config(self, self.project, expanded(self.project, compile={
            'mode': 'auto-wiki', 'triggers': ['post_sync_source'], 'extractor': {'builtins': ['codex']},
            'semanticDedup': {'enabled': False}, 'verify': {'enabled': False}}))
        from memvane.settings import api as settings
        self.config = settings.find_project_config(self.root)['config']
        self.queue = self.root / '.memvane/compile/source-queue.jsonl'

    def worker(self, tree):
        return self.child(tree, WORKER, {'queue': str(self.queue), 'bound': self.bound,
                                         'config': self.config, 'answer': ANSWER})

    def jobs(self):
        return [json.loads(line) for line in pending_text(self.queue).splitlines() if line.strip()]

    def checkpoints(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            keys = [row[0] for row in store._conn.execute('SELECT binding_digest FROM backfill_checkpoints')]
            return [store.backfill_checkpoint(key)['state'] for key in keys]

    def cohort_stage(self):
        cohort, = self.state.glob('*.backfill.json')
        return json.loads(cohort.read_bytes())['items'][self.key]['stage']

    def cards(self):
        return sorted(path.relative_to(self.root).as_posix()
                      for path in (self.root / '.memvane/wiki').rglob('*.md')
                      if path.name not in ('index.md', 'log.md'))

    def writer_rejections(self):
        return [row for row in pipeline.log_rows(self.root, 'candidate') if row.get('reason') == 'writer_rejected']

    def test_released_checkpoint_survives_current_worker_return(self):
        released = self.release_tree(SHARED_RELEASE, SHARED_RELEASE_COMMIT)
        self.check_frozen_return(released, released, REPO)

    def test_p14_v1116_frozen_checkpoint_survives_current_worker_return(self):
        released = self.release_tree('v1.1.16', 'cd660415e6e33ffebf20e5362ab61f14efa6a305')
        self.check_frozen_return(released, released, REPO, stamped=True)

    def test_released_worker_resumes_a_current_frozen_job(self):
        released = self.release_tree(SHARED_RELEASE, SHARED_RELEASE_COMMIT)
        self.check_frozen_return(REPO, REPO, released)

    def test_released_worker_resumes_a_legacy_job_returned_by_current(self):
        released = self.release_tree(SHARED_RELEASE, SHARED_RELEASE_COMMIT)
        self.check_frozen_return(released, REPO, released)

    def test_p12_tagged_frozen_answer_and_sibling_cross_the_ledger_upgrade(self):
        release = self.release_tree('v1.1.17', '037b2200b3e5545566695227d04b1f52f2dbf7a8')
        self.check_frozen_return(release, release, REPO, stamped=True, upgrade=True)

    def check_frozen_return(self, producer, checkpoint_writer, consumer, *, stamped=None, upgrade=False):
        stamped = producer == REPO if stamped is None else stamped
        request = {'queue': str(self.queue), 'bound': self.bound, 'config': self.config}
        dispatched = self.child(producer, DISPATCH, dict(request, phase='dispatch', snapshot=self.snapshot))
        self.assertEqual(dispatched['initialBackfill']['dispatched'], 1, dispatched)
        job, = self.jobs()
        if stamped:
            self.assertIs(type(job['_enqueuedNs']), int)
        else:
            self.assertNotIn('_enqueuedNs', job)

        answer = {'candidates': [ANSWER['candidates'][0], dict(ANSWER['candidates'][1], targetPath=HINTED_CARD)]}
        blocked = self.root / HINTED_CARD
        blocked.mkdir(parents=True)

        first = self.child(checkpoint_writer, UPGRADE_WORKER, dict(request, answer=answer, flush=True))
        self.assertEqual((first['extracts'], first['report']['remaining']), (1, 1), first)
        pending, = self.jobs()
        frozen, = self.checkpoints()
        self.assertEqual(frozen['stage'], 'siblings')
        self.assertEqual([result['action'] for result in frozen['results'].values()], ['created'])
        if checkpoint_writer == REPO:
            attempt, = frozen['writerAttempts'].values()
            self.assertEqual(attempt['count'], 1)
            self.assertGreater(attempt['due'], 0)
        self.assertEqual(self.cohort_stage(), 'dispatched')
        sibling = (self.root / SIBLING_CARD).read_bytes()
        inode = (self.root / SIBLING_CARD).stat().st_ino

        if upgrade:
            from memvane.wiki.compile import wiki_compile_worker as owner

            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertFalse(store.image_history_complete())
                original, = store.generation_records([SIBLING_CARD])
            lock = owner.try_run_lock(self.root)
            self.assertIsNotNone(lock)
            try:
                self.assertIs(owner._upgrade_wiki_ledger(self.root, self.config, self.bound), True)
            finally:
                os.close(lock)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertTrue(store.image_history_complete())
                self.assertEqual(store.current_image_lineage(SIBLING_CARD)['originKey'], original['originKey'])
            self.assertEqual(self.checkpoints(), [frozen])

        # An unready batch follows the current worker's claim/return path without consuming the answer.
        returned = self.child(REPO, UPGRADE_WORKER, dict(request, answer=answer, flush=False))
        self.assertEqual((returned['extracts'], returned['report']['remaining']), (0, 1), returned)
        queued, = self.jobs()
        self.assertEqual(self.checkpoints(), [frozen])

        blocked.rmdir()
        resume = dict(request, answer=answer, flush=True)
        if upgrade:
            attempt, = frozen['writerAttempts'].values()
            resume['now'] = attempt['due'] + 1
        resumed = self.child(consumer, UPGRADE_WORKER, resume)
        self.assertEqual((resumed['extracts'], resumed['report']['completed'],
                          resumed['report']['remaining']), (0, 1, 0), resumed)
        self.assertEqual(queued, pending)
        for payload in (queued, frozen['binding']['sourceJob']):
            if stamped:
                self.assertEqual(payload['_enqueuedNs'], job['_enqueuedNs'])
            else:
                self.assertNotIn('_enqueuedNs', payload)
        self.assertEqual(self.cards(), sorted([SIBLING_CARD, HINTED_CARD]))
        self.assertEqual((self.root / SIBLING_CARD).read_bytes(), sibling)
        self.assertEqual(self.checkpoints(), [])
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.cohort_stage(), 'settled')
        if upgrade:
            again = self.child(REPO, UPGRADE_WORKER, dict(request, answer=answer, flush=True))
            self.assertEqual((again['extracts'], again['report']['remaining']), (0, 0))
            self.assertEqual((self.root / SIBLING_CARD).stat().st_ino, inode)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(len(store.generation_records([SIBLING_CARD])), 1)

    def test_released_frozen_rejection_finishes_on_the_current_worker(self):
        tree = self.release_tree()
        # The released dispatch freezes the cohort item and queues its initialBackfill job.
        dispatched = self.child(tree, DISPATCH, {'phase': 'dispatch', 'queue': str(self.queue), 'bound': self.bound,
                                                 'config': self.config, 'snapshot': self.snapshot})
        self.assertEqual(dispatched['initialBackfill']['dispatched'], 1, dispatched)
        job, = self.jobs()
        self.assertEqual(job['contentRevision'], self.snapshot[self.key])

        released = self.worker(tree)
        self.assertEqual((released['status'], released['extracts'], released['providerCalls']), (0, 1, 0))
        self.assertEqual([(w['title'], w['hint'], w['action']) for w in released['writes']],
                         [('Paddle care', None, 'created'), ('Canoe route', SOURCE, 'rejected')])
        self.assertIn('unsafe_target_path', released['writes'][1]['findings'])
        kept, = self.jobs()
        self.assertEqual((kept['initialBackfill'], kept.get('partialCompile')), (job['initialBackfill'], True))
        frozen, = self.checkpoints()
        self.assertEqual(frozen['stage'], 'siblings')
        self.assertEqual([result['action'] for result in frozen['results'].values()], ['created'])
        self.assertEqual(self.cohort_stage(), 'dispatched')
        self.assertEqual(self.cards(), [SIBLING_CARD])
        self.assertEqual(len(self.writer_rejections()), 1)
        sibling = (self.root / SIBLING_CARD).read_bytes()

        current = self.worker(REPO)
        self.assertEqual((current['status'], current['extracts'], current['providerCalls']), (0, 0, 0))
        # Only the rejected sibling reaches the writer, without the hint, and it creates its card.
        self.assertEqual([(w['title'], w['hint'], w['action']) for w in current['writes']],
                         [('Canoe route', None, 'created')])
        self.assertEqual(self.cards(), sorted([SIBLING_CARD, HINTED_CARD]))
        self.assertEqual((self.root / SIBLING_CARD).read_bytes(), sibling)
        self.assertEqual(self.checkpoints(), [])
        self.assertEqual(self.jobs(), [])
        self.assertEqual(len(self.writer_rejections()), 1)
        self.assertEqual(self.cohort_stage(), 'settled')
        self.assertEqual((current['report']['processed'], current['report']['completed'],
                          current['report']['remaining']), (1, 1, 0))
