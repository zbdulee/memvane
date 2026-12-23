"""Real source, card, retirement and trash writers across the ledger cutover."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import memvane
from memvane.route import api as route
from memvane.wiki.compile import wiki_compile as writer, wiki_compile_worker as worker
from memvane.wiki.compile.tests.release_tags import archived_tag
from memvane.wiki.engines import api as engines
from memvane.wiki.lifecycle import api as lifecycle, prune_unlink, wiki_source_retire
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import (
    DAY_NS, PERMANENT_DELETION_KIND, SOURCE_EXTRACTION_RESULT_KIND, TERMINAL_RETENTION_NS,
)
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase, require_fixture_env, scaled
from tests.support.project import make_project
from tests.support.settings_fake import expanded


REPO = Path(__file__).resolve().parents[5]
TAG = 'v1.1.17'
TARGET = '.memvane/wiki/concepts/decision.md'
QUOTE = 'The handbook records a durable decision.'


def source_pass(root, config, bound, source, calls, *, queued=None):
    """Run the source worker and its normal compile child with a fixture provider."""
    wiki = root / '.memvane/wiki'
    def answer(_argv, payload, *_args):
        task = 'verify' if payload.get('task') == 'verify' else 'extract'
        calls.append(task)
        if task == 'extract' and queued == 'unpaid':
            from memvane.wiki.engines.execution import _InvocationReason

            return None, _InvocationReason('resource_deferred', 'admission'), 75
        if task == 'extract' and queued == 'lost':
            with (root / 'extraction-entries').open('ab') as evidence:
                evidence.write(b'x')
            os._exit(41)
        if task == 'verify':
            return {'verdict': 'pass', 'claims': [{'claim': 'Decision', 'supported': True,
                    'sourcePath': source['path'], 'quote': QUOTE}], 'reasons': []}, None, 0
        return {'candidates': [{'title': 'Decision', 'summary': QUOTE, 'targetPath': TARGET,
                               'canonicalKey': 'decision', 'suggestedType': 'concept',
                               'confidence': 'high'}]}, None, 0

    def compile_child(project, candidate, final_reason=None, check=False):
        with workspace.card_write_lock(project), workspace.mutation_lock(project), \
                redirect_stdout(io.StringIO()) as output:
            result = writer._compile_locked(project, config, config['compile'], wiki, candidate,
                                            budget_final=final_reason, check=check)
        lines = output.getvalue().splitlines()
        return json.loads(lines[-1]) if result == 0 and lines else None

    job = {'ts': '2026-12-13T00:00:00Z', 'trigger': 'post_sync_source', 'cwd': str(root),
           'source': source, 'engine': 'claude', 'selectedRoute': workspace.route_identity(bound)}
    with ExitStack() as scope, patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'recheck'), \
            patch.object(workspace, 'schema3_checkout', return_value=None), \
            patch.object(workspace, 'request_sync'), patch.object(workspace, 'request_compile'), \
            patch.object(worker, 'gather_similar_pages', return_value=[]), \
            patch.object(worker, 'compile_candidate', side_effect=compile_child), \
            patch.object(engines, 'run_extractor', side_effect=answer):
        if queued in (None, 'admit'):
            with pipeline.open_pipeline(root) as store:
                assert store.append_jobs('source', [job]) == 1
        if queued == 'admit':
            return None
        if queued in ('p01', 'p02'):
            from memvane.wiki.pipeline import publish
            from memvane.wiki.pipeline.store import PipelineStore

            def stop(*_args, **_kwargs):
                os._exit(41)

            scope.enter_context(patch.object(publish, '_write_temp', stop) if queued == 'p01'
                                else patch.object(PipelineStore, 'begin_publish_txn', stop))
        queue = root / '.memvane/compile/source-queue.jsonl'
        args = SimpleNamespace(json=True, flush_all=True)
        with redirect_stdout(io.StringIO()) as output:
            assert worker._main_locked(args, root, config, config['compile'], queue, bound) == 0
        if queued is None:
            verify.run(root, config, config['compile'])
    return json.loads(output.getvalue().splitlines()[-1])


def retire(root, config, bound, rev, stop=None):
    with ExitStack() as scope:
        scope.enter_context(patch.object(workspace, 'recheck'))
        scope.enter_context(patch.object(workspace, 'request_sync'))
        if stop is not None:
            owner, method, after = {
                'archive': (wiki_source_retire, 'archive_card', True),
                'intent': (prune_unlink, '_save_retire_intent', True),
                'detach': (prune_unlink, '_move_retire', True),
                'receipt': (prune_unlink, '_commit_retire_receipt', True),
                'unlink': (prune_unlink, '_confirm_retire_receipt', False),
            }[stop]
            write = getattr(owner, method)

            def interrupt(*args, **kwargs):
                if after:
                    assert write(*args, **kwargs)
                os._exit(41)

            scope.enter_context(patch.object(owner, method, interrupt))
        return lifecycle.retire_deleted_source(root, config, bound, rev['collection'], rev['path'], rev['sha256'])


def trash(root, bound):
    targets = [{'targetId': 'fixture', 'targetRoot': str(root), 'installId': bound[0]['installId'],
                'stateRoot': Path.home() / 'fixture-state'}]
    with patch.object(route, 'check_host_bundles', return_value=([], 'fixture-hosts')), \
            patch.object(route, 'bundle_fingerprint', return_value='fixture-hosts'), \
            patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'recheck'), \
            patch.object(workspace, 'request_compile'), \
            patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'):
        preview = lifecycle.preview_wiki_trash(targets)
        assert preview['totals']['archives'] == 2, preview
        return lifecycle.empty_wiki_trash(targets, preview['previewSha256'], preview['plan'])


class WikiLedgerLifecycle(FixtureCase):
    def new_project(self, name):
        project = self.project = make_project(self.home, dirname=name, git=True)
        self.root, self.wiki = project.root.resolve(), project.wiki.resolve()
        self.config = expanded(project, compile={'semanticDedup': {'enabled': False},
                                                 'extractor': {'builtins': ['claude']}})
        roots = {project.raw_name: str(self.root), project.wiki_name: str(self.wiki)}
        self.bound = ({'state': 'candidate', 'projectRoot': str(self.root), 'installId': 'a' * 32,
                       'generation': 'g-' + 'b' * 32, 'scopeId': 'c' * 32, 'storeIncarnation': 'd' * 32,
                       'collections': [{'name': label, 'role': role, 'sourceRoot': roots[label]}
                                       for label, role in ((project.raw_name, 'raw'), (project.wiki_name, 'wiki'))],
                       'collectionRoots': roots, 'recallSettings': {'skipPaths': []}},
                      {'productRouteAllowed': True})

    def on_writer(self, release, action, argument, *, stop=None, now=None):
        tree = archived_tag(REPO, self.tmp, TAG) if release else REPO
        args = {'root': str(self.root), 'config': self.config, 'bound': self.bound,
                'action': action, 'argument': argument, 'stop': stop, 'now': now}
        child = subprocess.run([sys.executable, '-B', __file__], cwd=tree,
                               env={**os.environ, 'PYTHONPATH': os.pathsep.join(map(str, (tree, REPO)))},
                               input=json.dumps(args), text=True, capture_output=True, timeout=scaled(40))
        self.assertEqual(child.returncode, 41 if stop else 0, child.stderr + child.stdout)
        return None if stop else json.loads(child.stdout.splitlines()[-1])

    def write_source(self, relative):
        path = self.project.write_note(relative, QUOTE + '\n')
        self.project.git('add', relative)
        self.project.commit('record fixture source', everything=False)
        return self.project.revision(path)

    def remove_source(self, revision):
        self.project.git('rm', revision['path'])
        self.project.commit('remove fixture source', everything=False)

    def convert(self):
        from memvane.wiki.compile import ledger_upgrade

        lock = workspace.try_compile_run_lock(self.root)
        self.assertIsNotNone(lock)
        try:
            with patch.object(workspace, 'selected', return_value=self.bound), \
                    patch.object(workspace, 'recheck'), patch.object(workspace, 'request_sync'):
                self.assertIs(ledger_upgrade.complete_upgrade(self.root, self.config, self.bound,
                              worker.migrate_v1_state, worker._recover_discard_intents_pass), True)
        finally:
            os.close(lock)

    def test_h11_manual_unlink_replays_the_receipt_until_the_source_changes(self):
        for released in (True, False):
            with self.subTest(released=released):
                self.new_project(f'unlink-{released}')
                revision = self.write_source('docs/unlink.md')
                self.assertEqual(self.on_writer(released, 'source', revision)['calls'], ['extract', 'verify'])
                target = self.root / TARGET
                self.assertTrue(target.is_file())
                target.unlink()
                self.convert()
                same = self.on_writer(False, 'source', revision)
                self.assertEqual((same['calls'], same['outcome']['remaining'], target.exists()), ([], 0, False))
                source = self.root / revision['path']
                source.write_text(QUOTE + '\nAnother actual source revision.\n')
                changed = self.project.revision(source)
                self.assertEqual(self.on_writer(False, 'source', changed)['calls'], ['extract', 'verify'])
                self.assertIn('\nstatus: verified\n', target.read_text())
                self.assertEqual(self.on_writer(False, 'source', changed)['calls'], [])
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    old, new = store.generation_records([TARGET])
                    self.assertNotEqual(old['originKey'], new['originKey'])
                    self.assertEqual(store.open_verify_jobs(), [])

    def test_h10_p10_tagged_retirement_replays_each_durable_boundary(self):
        for phase in ('archive', 'intent', 'detach', 'receipt', 'unlink'):
            with self.subTest(phase=phase):
                self.new_project(f'retire-{phase}')
                revision = self.write_source('docs/retire.md')
                self.assertEqual(self.on_writer(True, 'source', revision)['calls'], ['extract', 'verify'])
                self.remove_source(revision)
                self.on_writer(True, 'retire', revision, stop=phase)
                target = self.root / TARGET
                self.assertEqual(target.exists(), phase in ('archive', 'intent'))
                self.convert()
                if target.exists():
                    self.assertEqual(self.on_writer(False, 'retire', revision)['state'], 'retired')
                self.assertFalse(target.exists())
                for _ in range(2):
                    self.assertEqual(self.on_writer(False, 'retire', revision)['state'], 'retired')
                    self.assertEqual(self.on_writer(False, 'source', revision)['calls'], [])
                with pipeline.open_pipeline(self.root) as store:
                    store.prune_terminal(time.time_ns() + 31 * DAY_NS)
                    self.assertEqual(store.open_verify_jobs(), [])
                counts = lifecycle.retirement_counts(self.root)
                self.assertEqual((counts['retiredCount'], counts['retiredUnconfirmedCount']), (1, 0))

    def test_p08_extraction_refund_and_two_unreturned_entries_cross_the_cutover(self):
        for release in (True, False):
            with self.subTest(release=release):
                self.new_project(f'extract-{release}')
                revision = self.write_source('docs/extraction.md')
                self.assertEqual(self.on_writer(release, 'admit', revision)['calls'], [])
                self.on_writer(release, 'lost', revision, stop='provider')
                self.convert()
                self.assertEqual(self.on_writer(False, 'unpaid', revision)['calls'], ['extract'])
                self.assertEqual((self.root / 'extraction-entries').read_bytes(), b'x')
                self.on_writer(False, 'lost', revision, stop='provider')
                for _ in range(2):
                    self.assertEqual(self.on_writer(False, 'resume', revision)['calls'], [])
                self.assertEqual((self.root / 'extraction-entries').read_bytes(), b'xx')
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.queued_jobs('source', states=('queued', 'claimed', 'deferred')), [])
                    proof, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
                    self.assertEqual((proof['payload']['outcome'], proof['payload']['reason']),
                                     ('interrupted', 'paid_attempt_stalled'))
                self.assertFalse((self.root / TARGET).exists())

    def test_p01_p02_a_tagged_worker_reuses_the_saved_answer_after_publication_exit(self):
        for phase in ('p01', 'p02'):
            with self.subTest(phase=phase):
                self.new_project(phase)
                revision = self.write_source('docs/answered.md')
                self.assertEqual(self.on_writer(True, 'admit', revision)['calls'], [])
                self.on_writer(True, phase, revision, stop='publish')
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    row, = store.queued_jobs('source', states=('claimed',))
                    self.assertEqual(len(store.verify_job_records([TARGET])), 1)
                    self.assertEqual(store.open_publish_txns(), [])
                    self.assertEqual(store.generation_records([TARGET]), [])
                    binding, = store._conn.execute('SELECT binding_digest FROM backfill_checkpoints').fetchone()
                    checkpoint = store.backfill_checkpoint(binding)
                    entry, = checkpoint['state']['writerAttempts'].values()
                    self.assertEqual((checkpoint['state']['stage'], entry['count']), ('siblings', 1))
                    self.assertIsNotNone(checkpoint['image'])
                target = self.root / TARGET
                self.assertFalse(target.exists())
                from memvane.wiki.pipeline.publish import ORPHAN_TEMP_MIN_AGE_SECONDS
                for temp in target.parent.glob('.publish-*.tmp'):
                    stamp = time.time() - ORPHAN_TEMP_MIN_AGE_SECONDS - 1
                    os.utime(temp, (stamp, stamp))
                self.convert()
                # The orphan review must settle before the original source answer can publish.
                resumed = self.on_writer(False, 'resume', revision, now=entry['due'] - 1)
                self.assertEqual((resumed['calls'], resumed['outcome']['remaining'],
                                  resumed['outcome']['verifyProcessed']), ([], 1, 1))
                resumed = self.on_writer(False, 'resume', revision, now=entry['due'] + 1)
                self.assertEqual(resumed['calls'], ['verify'], resumed)
                self.assertEqual(resumed['outcome']['remaining'], 0)
                self.assertEqual(self.on_writer(False, 'resume', revision)['calls'], [])
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.queued_jobs('source', states=('queued', 'claimed', 'deferred')), [])
                    final, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
                    self.assertEqual((final['payload']['jobId'], final['payload']['outcome']),
                                     (row['jobId'], 'cards_written'))
                    self.assertEqual(len(store.generation_records([TARGET])), 1)
                    self.assertEqual(store.open_verify_jobs(), [])
                self.assertEqual(list(target.parent.glob('.publish-*.tmp')), [])

    def test_h12_mature_trash_proof_settles_only_the_older_life(self):
        self.new_project('same-card')
        old = self.write_source('docs/old.md')
        self.assertEqual(self.on_writer(True, 'source', old)['calls'], ['extract', 'verify'])
        self.remove_source(old)
        self.assertEqual(self.on_writer(True, 'retire', old)['state'], 'retired')
        self.convert()
        removed = trash(self.root, self.bound)
        self.assertEqual(removed['deletedArchives'], 2, removed)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            old_key, = store.suppression_rows(PERMANENT_DELETION_KIND)
            self.assertEqual(len(store.protected_review_records([TARGET])), 1)
        new = self.write_source('docs/new.md')
        self.assertEqual(self.on_writer(False, 'source', new)['calls'], ['extract', 'verify'])
        self.remove_source(new)
        self.assertEqual(self.on_writer(False, 'retire', new)['state'], 'retired')
        removed = trash(self.root, self.bound)
        self.assertEqual(removed['deletedArchives'], 2, removed)
        with pipeline.open_pipeline(self.root) as store:
            store.prune_terminal(time.time_ns() + 31 * DAY_NS)
            self.assertEqual(len(store.protected_review_records([TARGET])), 2)
            receipts = store.suppression_rows(PERMANENT_DELETION_KIND)
        older = receipts.pop(old_key)['updatedNs']
        newer = max(receipt['updatedNs'] for receipt in receipts.values())
        # Halfway between the two receipts' maturity, whatever the real time between them.
        mature = ((older + newer) // 2 + TERMINAL_RETENTION_NS) / 10**9
        settled_at = (newer + TERMINAL_RETENTION_NS) / 10**9 + 1
        self.on_writer(False, 'trash-settle', mature, stop='cleanup')
        self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=lambda: mature), 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipts = store.suppression_rows(PERMANENT_DELETION_KIND)
            self.assertTrue(receipts.pop(old_key)['payload']['settled'])
            retained, = receipts.values()
            self.assertFalse(retained['payload'].get('settled'))
            self.assertEqual(len(store.protected_review_records([TARGET])), 1)
        both_mature = lambda: settled_at
        self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=both_mature), 2)
        self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=both_mature), 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.protected_review_records([TARGET]), {})
        for revision in (old, new):
            self.assertEqual(self.on_writer(False, 'source', revision)['calls'], [])
        self.assertFalse((self.root / TARGET).exists())


if __name__ == '__main__':
    home = require_fixture_env()
    assert Path(memvane.__file__).resolve().is_relative_to(Path.cwd())
    options = json.load(sys.stdin)
    root = Path(options['root'])
    assert root.resolve().is_relative_to(home)
    config, bound, rev = (options[key] for key in ('config', 'bound', 'argument'))
    calls = []
    with ExitStack() as scope, redirect_stdout(io.StringIO()):
        if options['now'] is not None:
            # Only the writer retry reads this clock, and it keeps flowing.
            shift = options['now'] - time.time()
            scope.enter_context(patch('memvane.wiki.compile.backfill_work.time',
                                      SimpleNamespace(**{**vars(time), 'time': lambda: time.time() + shift})))
        if options['action'] == 'retire':
            result = retire(root, config, bound, rev, options['stop'])
        elif options['action'] == 'trash-settle':
            from memvane.wiki.pipeline.retention import RetentionMixin

            settle = RetentionMixin._settle_permanent_deletion

            def interrupt(store, receipt, item):
                assert settle(store, receipt, item) == 1
                os._exit(41)

            with patch.object(RetentionMixin, '_settle_permanent_deletion', interrupt):
                result = lifecycle.settle_permanent_deletions(root, root / '.memvane/wiki', now=lambda: rev)
        else:
            source = {key: rev[key] for key in ('kind', 'collection', 'path')}
            queued = options['action'] if options['action'] != 'source' else None
            result = {'outcome': source_pass(root, config, bound, source, calls, queued=queued), 'calls': calls}
    print(json.dumps(result))
