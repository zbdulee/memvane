"""Cards a newer extraction of their source no longer produces: re-extract, then retire.

State table: ``docs/dev/progress-wiki-stale-retire.md`` (lane C, H and C cells). Every card
and verify row comes from a real writer: this release's compile writer (in process, the
way the worker's ``wiki-compile`` child runs it) or the released 1.1.6 writer, and the
real verify worker. The legacy state "one verified sibling proves the new revision, the
other cards still cite the old one" is what the released worker left behind when an
extraction of the new revision produced only some of the cards: the writer is called
for those cards alone. Paid calls are the fake host CLI's calls (``extract``/``verify``).
"""
from __future__ import annotations

import contextlib
import argparse
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from unittest import mock

from memvane.learning import api as learning
from memvane.wiki.compile import supersession, wiki_compile as writer, wiki_compile_worker as worker
from memvane.wiki.compile.tests.release_tags import archived_tag
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import DAY_NS, SOURCE_EXTRACTION_RESULT_KIND
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config

REPO = Path(__file__).resolve().parents[5]
TESTS = Path(__file__).resolve().parents[1]
CLAIM = {'claim': 'c', 'supported': True, 'quote': 'q'}
PASS = {'verdict': 'pass', 'claims': [CLAIM], 'reasons': []}
FAIL = {'verdict': 'fail', 'claims': [{**CLAIM, 'supported': False}], 'reasons': ['contradicted']}
REV1 = '# Source\n\nDurable decision: cards cite source.\n'
REV2 = '# Source\n\nDurable decision: cards cite source.\n\nSecond revision.\n'
REV3 = '# Source\n\nDurable decision: cards cite source.\n\nThird revision.\n'


def card(title, **extra):
    return {'title': title, 'summary': f'Durable decision about {title.lower()}.', **extra}


class SupersededRevision(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root.resolve()
        self.wiki = self.root / '.memvane/wiki'
        self.source = self.project.write_note('docs/source.md', REV1)
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False},
                                                      'extractor': {'builtins': ['claude']}})
        use_config(self, self.project, self.config)
        raw, wiki = self.project.raw_name, self.project.wiki_name
        self.decision = {
            'state': 'candidate', 'projectRoot': str(self.root),
            'installId': 'a' * 32, 'generation': 'g-' + 'b' * 32,
            'scopeId': 'c' * 32, 'storeIncarnation': 'd' * 32,
            'collections': [{'name': raw, 'role': 'raw', 'sourceRoot': str(self.root)},
                            {'name': wiki, 'role': 'wiki', 'sourceRoot': str(self.wiki)}],
            'collectionRoots': {raw: str(self.root), wiki: str(self.wiki)},
            'recallSettings': {'skipPaths': []},
        }
        self.bound = (self.decision, {'productRouteAllowed': True})
        self.answers = []
        self.verdicts = {}
        self.fake = FakeEngines({'extract': self.extract, 'verify': self.judge}).install(self)
        self.activity = []
        from memvane.diagnostics import api as event_log
        real_wiki_event = event_log.wiki

        def activity(state_root, action, rel, title, **kwargs):
            # The install event log line of every wiki card activity (retirements included).
            self.activity.append((action, rel, kwargs.get('reason')))
            return real_wiki_event(state_root, action, rel, title, **kwargs)
        for item in (mock.patch.dict(os.environ, {'QMD_DIRTY_QUEUE': str(self.root / 'dirty-queue')}),
                     mock.patch.object(workspace, 'selected', side_effect=lambda _root: self.bound),
                     mock.patch.object(workspace, 'recheck'),
                     mock.patch.object(workspace, 'request_sync'),
                     mock.patch.object(workspace, 'request_compile'),
                     mock.patch.object(event_log, 'wiki', side_effect=activity),
                     mock.patch.object(worker, 'gather_similar_pages', return_value=[]),
                     mock.patch.object(worker, 'compile_candidate', side_effect=self.write)):
            item.start()
            self.addCleanup(item.stop)

    # -- writers -----------------------------------------------------------------------------
    def extract(self, payload, argv):
        return {'candidates': self.answers.pop(0)}

    def judge(self, payload, argv):
        content = payload['card']['content']
        for title, verdict in self.verdicts.items():
            if f'title: "{title}"' in content:
                return verdict
        return PASS

    def write(self, root, candidate, final_reason=None, check=False):
        """The compile worker's ``wiki-compile`` child, run in this process."""
        with workspace.card_write_lock(root), workspace.mutation_lock(root), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = writer._compile_locked(root, self.config, self.config['compile'], self.wiki,
                                          candidate, budget_final=final_reason, check=check)
        if code != 0:
            return None
        lines = out.getvalue().splitlines()
        return json.loads(lines[-1]) if lines else {}

    def direct(self, titles, *, trigger='post_tool_source', extra_sources=(), **fields):
        """The released worker's writer call for some cards of the source as it is now."""
        revisions = [self.project.revision(self.source)] + [self.project.revision(p) for p in extra_sources]
        refs = [{k: item[k] for k in ('kind', 'path', 'collection')} for item in revisions]
        for title in titles:
            result = self.write(self.root, {**card(title, **fields), 'sources': refs,
                                            'authoritativeSources': refs[:1], 'sourceRevisions': revisions,
                                            'engine': 'claude', 'trigger': trigger})
            self.assertIn(result['action'], ('created', 'updated'), result)

    def released_writer(self, tag, *titles):
        return self.released('tagged_superseded_cards.py', *titles, tag=tag)['actions']

    def released(self, script, *args, tag='v1.1.6'):
        bundle = archived_tag(REPO, self.tmp, tag)
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO)))}
        child = subprocess.run(
            [sys.executable, '-B', str(TESTS / script), str(bundle), str(self.root),
             json.dumps(self.config), json.dumps(self.bound), *map(str, args)],
            cwd=bundle, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr)
        return json.loads(child.stdout.splitlines()[-1])

    # -- worker --------------------------------------------------------------------------------
    def job(self, trigger='session_start_source'):
        return {'ts': '2026-11-28T00:00:00Z', 'trigger': trigger, 'engine': 'claude', 'cwd': str(self.root),
                'source': {'kind': 'file', 'path': 'docs/source.md', 'collection': self.project.raw_name},
                'selectedRoute': workspace.route_identity(self.bound)}

    def process(self, *answers):
        self.answers.extend(answers)
        before = len(self.log())
        result = worker.process_job_settled(self.root, self.config, self.config['compile'], self.job())
        return result, [row.get('reason') for row in self.log()[before:] if row.get('reason')]

    def process_claim(self):
        args = argparse.Namespace(json=False, flush_all=True)
        with mock.patch.object(workspace, 'schema3_checkout', return_value=None), \
                mock.patch.object(worker, '_run_verify_pass', return_value={}):
            self.assertEqual(worker._main_locked(args, self.root, self.config, self.config['compile'],
                                                 self.root / worker.DEFAULT_SOURCE_QUEUE, self.bound), 0)

    def run_verify(self):
        """The worker's verify pass (reviews, then ``supersession.settle``) until no row is open."""
        for _ in range(20):
            worker._run_verify_pass(self.root, self.config, self.config['compile'])
            if not self.open_rows():
                return
        self.fail(f'verify rows left open: {self.open_rows()}')

    def record(self):
        """The outcome of the source's supersession row for its current bytes, else None."""
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row = store.get_suppression('supersession', 'docs/source.md')
        if row is None:
            return None
        current = row['bodyHash'] == self.project.revision(self.source)['sha256']
        return row['payload']['outcome'] if current else None

    def measure_for_split(self, text, _tokenizer=None, *, failure_fields=False):
        oversized = "oversized original" in text
        result = {"size": 701 if oversized else 100, "budget": 700, "method": "tokenizer",
                  "fits": not oversized, "reason": "over_budget" if oversized else None}
        return (result, {}) if failure_fields else result

    def test_review_p1_1_returned_source_checks_its_live_cards(self):
        self.direct(['Original'])
        self.run_verify()
        self.source.write_text(REV2)
        self.process([card('Alpha')])
        self.run_verify()
        revision_a = self.project.revision(self.source)
        self.assertTrue(supersession.recorded(self.root, revision_a, self.bound))
        self.source.write_text(REV3)
        self.process([card('Beta')])
        self.run_verify()
        revision_b = self.project.revision(self.source)
        self.assertFalse((self.wiki / 'concepts/alpha.md').exists())
        self.source.write_text(REV2)
        self.assertFalse(supersession.recorded(self.root, revision_a, self.bound))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.get_suppression('supersession', revision_a['path'])['bodyHash'],
                             revision_b['sha256'])
        extracted = len([entry for entry in self.fake.calls if entry['task'] == 'extract'])
        self.process([card('Alpha')])
        self.run_verify()
        self.assertEqual(len([entry for entry in self.fake.calls if entry['task'] == 'extract']), extracted + 1)
        self.assertEqual(self.status('alpha'), 'verified')

    def test_review_p1_1_source_restore_after_confirmed_retirement_is_not_skipped(self):
        from memvane.wiki.lifecycle import api as lifecycle

        self.direct(['Original'])
        self.run_verify()
        self.source.write_text(REV2)
        self.process([card('Alpha')])
        self.run_verify()
        revision = self.project.revision(self.source)
        self.source.unlink()
        result = lifecycle.retire_deleted_source(self.root, self.config, self.bound, revision['collection'],
                                                 revision['path'], revision['sha256'])
        self.assertEqual(result['state'], 'retired', result)
        self.source.write_text(REV2)
        self.assertFalse(supersession.recorded(self.root, revision, self.bound))
        extracted = len([entry for entry in self.fake.calls if entry['task'] == 'extract'])
        self.process([card('New Alpha')])
        self.run_verify()
        self.assertEqual(len([entry for entry in self.fake.calls if entry['task'] == 'extract']), extracted + 1)
        self.assertEqual(self.status('new-alpha'), 'verified')

    def test_review_r2_p2_a_surviving_anchor_cannot_replace_a_written_card(self):
        other = self.project.write_note('docs/other.md', 'Another source.\n')
        self.direct(['Original'])
        self.direct(['Shared'], extra_sources=[other])
        self.run_verify()
        self.source.write_text(REV2)
        self.config['compile']['maxSourceChars'] = 20
        self.process([card('Alpha')])
        self.run_verify()
        revision = self.project.revision(self.source)
        original_bytes = self.path('original').read_bytes()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            payload = store.get_suppression('supersession', revision['path'])['payload']
        self.assertEqual(payload['written'], ['.memvane/wiki/concepts/alpha.md'])
        self.assertIn('.memvane/wiki/concepts/original.md', payload['anchors'])
        self.assertTrue(supersession.recorded(self.root, revision, self.bound))

        self.source.unlink()
        self.path('alpha').unlink()
        with mock.patch.object(self, 'source', other):
            self.direct(['Alpha'])
            self.run_verify()
        self.source.write_text(REV2)
        self.assertEqual(self.path('original').read_bytes(), original_bytes)
        self.assertTrue(self.path('shared').is_file())
        self.assertFalse(supersession.recorded(self.root, revision, self.bound))
        extracted = self.calls('extract')
        self.process([card('Restored')])
        self.run_verify()
        self.assertEqual(self.calls('extract'), extracted + 1)
        self.assertEqual(self.status('restored'), 'verified')

    def test_old_proofs_of_absent_written_cards_are_collected(self):
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.pipeline.types import SUPERSESSION_PROOF_KIND

        self.direct(['Original'])
        self.run_verify()
        self.source.write_text(REV2)
        self.process([card('Written')])
        self.run_verify()
        self.direct(['Winner', 'Loser'])
        self.run_verify()
        target, loser = (self.path(slug).relative_to(self.root).as_posix() for slug in ('written', 'loser'))
        with pipeline.open_pipeline(self.root) as store:
            store.enqueue_dedup_pair('concepts/loser.md', 'concepts/winner.md', 0.95)
            self.assertTrue(store.protected_review_records([target, loser]))
            self.assertIsNotNone(store.get_suppression('supersession', 'docs/source.md'))
        merged = subprocess.run([sys.executable, '-B', str(REPO / 'entry/run.py'), 'wiki-dedup-resolve',
                                 '--cwd', str(self.root), '--index', '0', '--action', 'merge',
                                 '--delete', 'concepts/loser.md'], text=True, capture_output=True, timeout=30)
        self.assertEqual(merged.returncode, 0, merged.stderr)
        self.assertFalse((self.root / loser).exists())
        written_path = self.root / target
        written_path.unlink()
        mature = lambda: time.time() + 91 * 86400
        original_lstat = os.lstat

        def denied(path, *args, **kwargs):
            if os.fspath(path) in ('written.md', str(written_path)):
                raise PermissionError('fixture target is unobservable')
            return original_lstat(path, *args, **kwargs)

        with mock.patch.object(os, 'lstat', denied):
            lifecycle.settle_absent_proofs(self.root, self.wiki, now=mature)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNotNone(store.get_suppression('verify_verdict', target))
            self.assertTrue(store.protected_review_records([target]))
            self.assertIsNone(store.get_suppression('verify_verdict', loser))
        self.assertGreater(lifecycle.settle_absent_proofs(self.root, self.wiki, now=mature), 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.get_suppression('verify_verdict', target))
            self.assertFalse(store.protected_review_records([target, loser]))
            self.assertIsNone(store.get_suppression('supersession', 'docs/source.md'))
            self.assertFalse(store.suppression_rows(SUPERSESSION_PROOF_KIND))

    def test_review_p2_1_superseded_source_proof_requires_current_file_evidence(self):
        from memvane.wiki.pipeline.types import SUPERSESSION_PROOF_KIND

        self.direct(['Alpha'])
        self.run_verify()
        for text in (REV2, REV3):
            self.source.write_text(text)
            self.process([card('Alpha', targetPath='.memvane/wiki/concepts/alpha.md')])
            self.run_verify()
        when = lambda: time.time() + 91 * 86400
        stat_source = Path.stat

        def unreadable(path, *args, **kwargs):
            if path == self.source:
                raise PermissionError('fixture source lookup did not complete')
            return stat_source(path, *args, **kwargs)

        with pipeline.open_pipeline(self.root, readonly=True) as store:
            initial = store.suppression_rows(SUPERSESSION_PROOF_KIND)
            self.assertEqual(len(initial), 2)
        with mock.patch.object(Path, 'stat', unreadable):
            pipeline.maintain(self.root, wiki_root=self.wiki, source_roots=[self.root], now=when)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.suppression_rows(SUPERSESSION_PROOF_KIND), initial)
        pipeline.maintain(self.root, wiki_root=self.wiki, source_roots=[self.root], now=when)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            remaining, = store.suppression_rows(SUPERSESSION_PROOF_KIND).values()
            self.assertEqual(remaining['bodyHash'], self.project.revision(self.source)['sha256'])

    def test_h13_permanent_trash_receipt_and_retention_require_complete_absence(self):
        from memvane.route import api as route
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.pipeline.types import PERMANENT_DELETION_KIND, SUPERSESSION_PROOF_KIND

        self.project.git('init', '-q')
        self.direct(['Alpha'])
        self.run_verify()
        self.source.write_text(REV2)
        self.process([card('Beta')])
        self.run_verify()
        self.assertEqual(self.record(), 'retired')
        revision = self.project.revision(self.source)
        target = '.memvane/wiki/concepts/beta.md'
        self.project.git('add', 'docs/source.md')
        self.project.commit('source revision', everything=False)
        source_tip = self.project.git('rev-parse', 'HEAD').strip()
        self.project.git('rm', 'docs/source.md')
        self.project.commit('delete source', everything=False)
        answer = lifecycle.retire_deleted_source(self.root, self.config, self.bound, self.project.raw_name,
                                                 revision['path'], revision['sha256'])
        self.assertEqual(answer['state'], 'retired', answer)
        self.assertFalse((self.root / target).exists())
        with pipeline.open_pipeline(self.root) as store:
            self.assertTrue(store.protected_review_records([target]))
            receipts = json.loads(store.meta_get('retirement.receipts.v1'))
            retired, = [item for item in receipts.values() if item['path'] == target]
            self.assertIsNotNone(store.permanent_deletion_candidate(self.root, self.wiki, retired, [revision]),
                                 store.card_recovery_state(self.root, self.wiki, target))
            self.assertEqual(len(store.suppression_rows(SUPERSESSION_PROOF_KIND)), 1)
            store.prune_terminal(time.time_ns() + 31 * DAY_NS)

        mature = lambda: time.time() + 31 * 86400
        self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=mature), 0)
        targets = [{'targetId': 'fixture', 'targetRoot': str(self.root), 'installId': self.decision['installId'],
                    'stateRoot': self.home / 'fixture-state'}]
        with mock.patch.object(route, 'check_host_bundles', return_value=([], 'fixture-hosts')), \
                mock.patch.object(route, 'bundle_fingerprint', return_value='fixture-hosts'), \
                mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'):
            preview = lifecycle.preview_wiki_trash(targets)
            self.assertEqual(preview['totals']['archives'], 4, preview)
            counts = lifecycle.empty_wiki_trash(targets, preview['previewSha256'], preview['plan'])
        self.assertEqual((counts['deletedArchives'], counts['durabilityErrors']), (4, 0))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipts = store.suppression_rows(PERMANENT_DELETION_KIND).values()
            self.assertEqual({entry['payload']['targetPath'] for entry in receipts},
                             {target, '.memvane/wiki/concepts/alpha.md'})
            self.assertTrue(store.protected_review_records([target]))
        self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki), 0)

        calls = len(self.fake.calls)
        self.project.git('tag', 'still-restorable', source_tip)
        self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=mature), 2)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNotNone(store.get_suppression('verify_verdict', target))
        from memvane.kernel import paths as kernel_paths
        with mock.patch.object(kernel_paths, 'run_git', wraps=kernel_paths.run_git) as git:
            self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=mature), 0)
        self.assertFalse(any('ls-tree' in call.args[0] for call in git.call_args_list))
        self.project.git('tag', '-d', 'still-restorable')
        self.source.parent.mkdir(exist_ok=True)
        real_lstat = os.lstat

        def unknown_source(path, *args, **kwargs):
            if path == 'source.md' and kwargs.get('dir_fd') is not None:
                raise PermissionError('synthetic directory lookup failure')
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(os, 'lstat', side_effect=unknown_source):
            self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=mature), 0)
        self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=mature), 4)
        self.assertEqual(lifecycle.settle_permanent_deletions(self.root, self.wiki, now=mature), 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.get_suppression('verify_verdict', target))
            self.assertIsNone(store.get_suppression('supersession', revision['path']))
            self.assertFalse(store.suppression_rows(SUPERSESSION_PROOF_KIND))
            self.assertTrue(all(entry['payload']['settled']
                                for entry in store.suppression_rows(PERMANENT_DELETION_KIND).values()))
        self.assertEqual(len(self.fake.calls), calls)

    def test_h13_external_archive_unlink_supplies_no_permanent_deletion_receipt(self):
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.pipeline.types import PERMANENT_DELETION_KIND

        self.direct(['Alpha'])
        self.run_verify()
        target = '.memvane/wiki/concepts/alpha.md'
        revision = self.project.revision(self.source)
        self.source.unlink()
        answer = lifecycle.retire_deleted_source(self.root, self.config, self.bound, self.project.raw_name,
                                                 revision['path'], revision['sha256'])
        self.assertEqual(answer['state'], 'retired', answer)
        archive = self.root / '.memvane/compile/retired-wiki'
        files = sorted(archive.iterdir())
        self.assertEqual(len(files), 2)
        for path in files:
            path.unlink()
        self.assertEqual(lifecycle.settle_permanent_deletions(
            self.root, self.wiki, now=lambda: time.time() + 31 * 86400), 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNotNone(store.get_suppression('verify_verdict', target))
            self.assertFalse(store.suppression_rows(PERMANENT_DELETION_KIND))

    def test_t43_budget_split_publishes_only_the_replacement_parts(self):
        self.answers.extend(([card('Original', summary='An oversized original with two topics.')],
                             [card('Alpha')]))
        with pipeline.open_pipeline(self.root) as store:
            store.append_jobs('source', [self.job()])
        with mock.patch.object(learning, 'measure_card', side_effect=self.measure_for_split):
            self.process_claim()
        self.assertEqual(self.calls('extract'), 2)
        self.assertEqual(self.cards(), ['alpha'])
        self.assertEqual([name for _kind, name in self.open_rows()], ['alpha'])
        self.assertTrue(self.sha('alpha'))
        self.run_verify()
        self.process_claim()
        self.assertEqual((self.calls('extract'), self.calls('verify'), self.status('alpha')), (2, 1, 'verified'))
        self.assertEqual(self.open_rows(), [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source'), [])
            result, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(result['payload']['outcome'], 'cards_written')
            self.assertFalse(any(key.startswith('source-extract:') for key in store.suppression_rows('paid_attempt')))

    def test_t48_interrupted_split_publishes_the_checkpointed_original(self):
        # The job's CompileWork grants one split chance: a split whose owner stopped is not requested again.
        def stop_split(payload, _argv):
            if 'split' in payload:
                raise OSError('split owner stopped')
            return {'candidates': [card('Original', summary='An oversized original.')]}

        self.fake.responses['extract'] = stop_split
        with pipeline.open_pipeline(self.root) as store:
            store.append_jobs('source', [self.job()])
        with mock.patch.object(learning, 'measure_card', side_effect=self.measure_for_split):
            with self.assertRaisesRegex(OSError, 'split owner stopped'):
                self.process_claim()
            self.assertEqual((self.calls('extract'), self.cards()), (2, []))
            self.process_claim()
        self.run_verify()
        self.process_claim()
        self.assertEqual((self.calls('extract'), self.calls('verify'), self.cards()), (2, 1, ['original']))
        self.assertEqual(self.status('original'), 'verified')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source'), [])
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual(receipt['payload']['outcome'], 'cards_written')

    def test_budget_split_does_not_publish_after_source_changes(self):
        def answer(payload, _argv):
            if 'split' not in payload:
                return {'candidates': [card('Original', summary='An oversized original.')]}
            self.source.write_text(REV2, encoding='utf-8')
            return {'candidates': [card('Alpha'), card('Beta')]}

        self.fake.responses['extract'] = answer
        with mock.patch.object(learning, 'measure_card', side_effect=self.measure_for_split):
            outcome, reasons = self.process()
        self.assertEqual(outcome, (False, True, []))
        self.assertEqual(self.calls('extract'), 2)
        self.assertIn('source_changed_during_extract', reasons)
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.open_rows(), [])

    # -- observation ---------------------------------------------------------------------------
    def log(self):
        return pipeline.log_rows(self.root, 'candidate')

    def calls(self, task):
        return sum(1 for call in self.fake.calls if call['task'] == task)

    def cards(self):
        return sorted(path.stem for path in self.wiki.rglob('*.md'))

    def path(self, name):
        return next(self.wiki.rglob(f'{name}.md'))

    def sha(self, name):
        return self.project.revision(self.source)['sha256'] in self.path(name).read_text(encoding='utf-8')

    def status(self, name):
        return 'verified' if '\nstatus: verified\n' in self.path(name).read_text(encoding='utf-8') else 'generated'

    def open_rows(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            rows = store.queued_jobs('verify', states=('queued', 'claimed'))
        return sorted((row['payload']['kind'], row['payload']['targetPath'].rsplit('/', 1)[-1][:-3])
                      for row in rows)

    def archived(self):
        folder = self.root / '.memvane/compile/retired-wiki'
        if not folder.is_dir():
            return []
        return sorted((json.loads(path.read_text())['path'].rsplit('/', 1)[-1][:-3],
                       json.loads(path.read_text())['proofHash']) for path in folder.glob('*.json'))

    def retired(self):
        return sorted((rel.rsplit('/', 1)[-1][:-3], reason)
                      for action, rel, reason in self.activity if action == 'retired')

    # -- fixtures ------------------------------------------------------------------------------
    def legacy_state(self, *, titles=('alpha', 'beta', 'gamma'), rev1=None, released=None):
        """Every card verified at REV1, then only ``alpha`` re-written and verified at REV2."""
        if released:
            self.assertEqual(self.released_writer(released, *[t.title() for t in titles]),
                             ['created'] * len(titles))
        else:
            self.assertEqual(self.process([card(t.title()) for t in titles])[0][:2], (True, False))
        if rev1:
            rev1()
        self.run_verify()
        self.assertEqual({self.status(t) for t in titles}, {'verified'})
        self.project.write_note('docs/source.md', REV2)
        if released:
            self.assertEqual(self.released_writer(released, 'Alpha'), ['updated'])
        else:
            self.direct(['Alpha'])
        self.run_verify()
        self.assertEqual((self.status('alpha'), self.sha('alpha')), ('verified', True))
        self.assertEqual(self.open_rows(), [])
        self.fake.calls.clear()
        self.activity.clear()

    # -- H3/H4: the sibling proof no longer hides superseded cards -----------------------------
    def test_lane_c_after_released_retention_matches_main_settle(self):
        self.assertEqual(self.released_writer('v1.1.6', '--verify', 'Alpha', 'Beta', 'Gamma'),
                         ['created'] * 3)
        self.project.write_note('docs/source.md', REV2)
        self.assertEqual(self.released_writer('v1.1.6', '--verify', 'Alpha'), ['updated'])
        self.assertEqual(self.released('tagged_retirement.py', 'retain',
                                       time.time() + 31 * 86400)['terminal']['publishTxns'], 7)
        self.assertEqual(self.process([card('Gamma')])[0][:2], (True, False))
        verify.run(self.root, self.config, self.config['compile'])
        self.assertEqual((self.record(), self.open_rows(), self.calls('extract'), self.calls('verify')),
                         ('pending', [], 1, 1))

        state = self.root / '.memvane'
        saved = self.tmp / 'pre-settle'
        shutil.copytree(state, saved)
        retired = self.released('tagged_retirement.py', 'settle')
        baseline = (retired, self.record(), self.cards(), self.archived())
        self.assertEqual(baseline, (1, 'retired', ['alpha', 'gamma'], [('beta', 'superseded_by_revision')]))
        shutil.rmtree(state)
        saved.rename(state)
        retired = supersession.settle(self.root, self.bound)
        self.assertEqual((retired, self.record(), self.cards(), self.archived()), baseline)
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 1))

    def test_h3_h4_superseded_card_retires_after_the_rewrite_passes_review(self):
        self.legacy_state()
        alpha = self.path('alpha').read_bytes()
        result, reasons = self.process([card('Beta')])
        self.assertEqual(result[:2], (True, False))
        self.assertNotIn('already_compiled_revision', reasons)
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 0))
        self.assertEqual(self.open_rows(), [('replace', 'beta')])
        # Nothing retires before the rewritten card passed review.
        self.assertEqual((self.cards(), self.archived(), self.record()),
                         (['alpha', 'beta', 'gamma'], [], 'pending'))
        # H4: the same bytes again: the recorded attempt keeps the skip; nothing is paid.
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.run_verify()
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 1))
        self.assertEqual((self.status('beta'), self.sha('beta')), ('verified', True))
        self.assertEqual(self.cards(), ['alpha', 'beta'])
        self.assertEqual(self.archived(), [('gamma', 'superseded_by_revision')])
        self.assertEqual(self.retired(), [('gamma', 'superseded_by_revision')])
        self.assertEqual(self.record(), 'retired')
        self.assertEqual(self.path('alpha').read_bytes(), alpha)
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.run_verify()
        self.assertEqual((self.calls('extract'), self.calls('verify'), len(self.archived())), (1, 1, 1))

    def test_h3_cards_of_the_released_writer_converge_the_same_way(self):
        self.legacy_state(released='v1.1.6')
        result, reasons = self.process([card('Gamma')])
        self.assertEqual(result[:2], (True, False))
        self.assertEqual((self.calls('extract'), self.open_rows()), (1, [('replace', 'gamma')]))
        self.run_verify()
        self.assertEqual(self.archived(), [('beta', 'superseded_by_revision')])
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 1))

    def test_git_policy_hold_does_not_wake_supersession_waiting_for_review(self):
        from memvane.kernel.paths import GitUnavailable
        from memvane.sync import product_sync_worker as sync
        from memvane.wiki.compile import selected_execution as execution

        self.legacy_state()
        self.process([card('Beta')])
        self.assertEqual((self.open_rows(), self.record()), ([('replace', 'beta')], 'pending'))
        self.decision['recallSettings']['skipPaths'] = ['unrelated/']
        self.config['skipPaths'] = ['unrelated/']
        self.project.write_settings(skip_paths=['unrelated/'])
        source_queue = self.root / worker.DEFAULT_SOURCE_QUEUE
        verify_queue = source_queue.with_name('verify-queue.jsonl')
        marker = self.root / '.git'
        marker.write_text('broken gitdir\n', encoding='utf-8')
        baseline_sync = workspace.request_sync.call_count
        with mock.patch('memvane.kernel.paths.run_git', side_effect=GitUnavailable('git_call_failed')) as git:
            for trial in range(5):
                with self.subTest(trial=trial):
                    with pipeline.open_pipeline(self.root) as store:
                        if trial == 1:
                            store.note_provider_limit('claude', {'code': 'usage_limit_reached'})
                        self.assertEqual(store.has_waiting_work(), trial > 0)
                    self.assertTrue(execution._idle_locked(self.root, source_queue, verify_queue, self.bound))
                    self.assertEqual(execution._backlog(self.root, source_queue, self.bound), 0)
                    sync._wake_capacity_jobs(self.decision, self.bound[1], None)
                    self.assertEqual(worker._run_verify_pass(self.root, self.config, self.config['compile'])['remaining'], 0)
                    self.assertEqual((self.open_rows(), self.record()), ([('replace', 'beta')], 'pending'))
            self.assertEqual((workspace.request_compile.call_count, workspace.request_sync.call_count - baseline_sync), (0, 0))
            self.assertEqual((self.calls('verify'), self.archived()), (0, []))

            independent = self.project.write_note('docs/independent.md', REV1)
            revision = self.project.revision(independent)
            alpha = self.path('alpha').relative_to(self.root).as_posix()
            supersession._record(self.root, revision, 'pending', worker.candidate_log(self.root), self.job(),
                                 written=[alpha], wouldRetire=1)
            independent.write_text(REV2, encoding='utf-8')
            self.assertFalse(execution._idle_locked(self.root, source_queue, verify_queue, self.bound))
            self.assertEqual(execution._backlog(self.root, source_queue, self.bound), 1)
            worker._run_verify_pass(self.root, self.config, self.config['compile'])
            with pipeline.open_pipeline(self.root) as store:
                outcome = store.get_suppression('supersession', revision['path'])['payload']['outcome']
                self.assertEqual(outcome, 'source_changed')
                store.clear_provider_limit('claude', started_ns=time.time_ns(), shared=False)

            marker.unlink()
            marker.mkdir()
            git.side_effect = None
            git.return_value = subprocess.CompletedProcess([], 0, stdout=b'false\n', stderr=b'')
            sync._wake_capacity_jobs(self.decision, self.bound[1], None)
            self.assertEqual(workspace.request_compile.call_count, 1)
            self.assertFalse(execution._idle_locked(self.root, source_queue, verify_queue, self.bound))
            self.run_verify()
            self.run_verify()
        self.assertEqual((self.calls('verify'), self.open_rows(), self.record()), (1, [], 'retired'))
        self.assertEqual(self.archived(), [('gamma', 'superseded_by_revision')])

    def test_rejected_sibling_cannot_prove_that_an_old_card_should_retire(self):
        self.legacy_state()
        rejected = card('Rejected', summary='Contains sk-' + 'synthetic' * 3)
        result, reasons = self.process([card('Beta'), rejected])
        self.assertEqual(result[:2], (True, False))
        self.assertIn('writer_secret_rejected', reasons)
        self.assertEqual(self.open_rows(), [('replace', 'beta')])
        self.run_verify()
        self.assertEqual((self.cards(), self.archived(), self.record()),
                         (['alpha', 'beta', 'gamma'], [], 'incomplete'))
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 1))

    # -- H1/H2: every card comes back ----------------------------------------------------------
    def test_h1_single_card_refresh_replaces_it_and_retires_nothing(self):
        self.process([card('Alpha')])
        self.run_verify()
        self.project.write_note('docs/source.md', REV2)
        self.fake.calls.clear()
        self.assertEqual(self.process([card('Alpha')])[0][:2], (True, False))
        self.assertEqual((self.calls('extract'), self.open_rows(), self.archived()),
                         (1, [('replace', 'alpha')], []))
        self.run_verify()
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.assertEqual((self.calls('extract'), self.calls('verify'), self.archived()), (1, 1, []))

    def test_h2_every_card_returned_is_replaced_and_none_retires(self):
        self.legacy_state()
        self.process([card('Beta'), card('Gamma')])
        self.assertEqual(self.open_rows(), [('replace', 'beta'), ('replace', 'gamma')])
        self.assertEqual((self.calls('extract'), self.record()), (1, 'settled'))
        self.run_verify()
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.assertEqual((self.calls('extract'), self.calls('verify'), self.archived()), (1, 2, []))

    # -- H5: a failed replacement review --------------------------------------------------------
    def test_h5_failed_replacement_keeps_every_card_and_is_not_extracted_again(self):
        self.legacy_state()
        self.verdicts['Beta'] = FAIL
        self.process([card('Beta')])
        self.run_verify()
        self.assertEqual((self.status('beta'), self.sha('beta'), self.open_rows()), ('verified', False, []))
        # The verified gamma is not retired while its sibling's rewrite failed review.
        self.assertEqual((self.cards(), self.archived(), self.record()),
                         (['alpha', 'beta', 'gamma'], [], 'held_review_failed'))
        # The lifecycle retry (after REFRESH_RETRY_SECONDS) pays nothing for the same bytes.
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 1))
        # A new edit is a new attempt.
        self.project.write_note('docs/source.md', REV3)
        self.direct(['Alpha'])
        self.verdicts.clear()
        self.run_verify()
        self.process([card('Beta')])
        self.assertEqual(self.calls('extract'), 2)

    def test_h6_source_change_ends_a_pending_attempt_without_retirement(self):
        self.legacy_state()
        self.process([card('Beta')])
        old = self.project.revision(self.source)['sha256']
        self.project.write_note('docs/source.md', REV3)
        self.run_verify()  # the replacement review ends stale_revision; settle sees new bytes
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row = store.get_suppression('supersession', 'docs/source.md')
        self.assertEqual((row['bodyHash'], row['payload']['outcome']), (old, 'source_changed'))
        self.assertEqual((self.archived(), self.calls('verify')), ([], 0))

    # -- G5/G3: generated cards without a body digest are refreshed, never retired ------------
    def stale_revision_state(self):
        self.process([card('Alpha'), card('Beta'), card('Gamma')])
        self.project.write_note('docs/source.md', REV2)
        self.run_verify()  # every first-card review ends done/stale_revision, unpaid
        self.assertEqual(self.calls('verify'), 0)
        self.assertEqual({self.status(t) for t in ('alpha', 'beta', 'gamma')}, {'generated'})
        self.direct(['Alpha'])
        self.run_verify()
        self.assertEqual((self.status('alpha'), self.sha('alpha')), ('verified', True))
        self.fake.calls.clear()

    def test_g5_stale_revision_generated_cards_converge_without_retirement(self):
        self.stale_revision_state()
        self.process([card('Beta')])
        self.assertEqual((self.calls('extract'), self.open_rows()), (1, [('replace', 'beta')]))
        self.run_verify()
        self.assertEqual((self.status('beta'), self.process()[1]), ('verified', ['already_compiled_revision']))
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 1))
        self.assertEqual((self.archived(), self.status('gamma'), self.record()), ([], 'generated', 'settled'))

    def test_g3_rowless_generated_cards_converge_without_retirement(self):
        self.stale_revision_state()
        with pipeline.open_pipeline(self.root) as store:
            store.prune_terminal(time.time_ns() + 31 * DAY_NS)
            self.assertEqual(store.queued_jobs('verify', states=('queued', 'claimed', 'done', 'dropped')), [])
        self.process([card('Gamma')])
        self.assertEqual((self.calls('extract'), self.open_rows()), (1, [('replace', 'gamma')]))
        self.run_verify()
        self.assertEqual((self.archived(), self.process()[1]), ([], ['already_compiled_revision']))
        self.assertEqual(self.calls('extract'), 1)

    # -- protected cards neither force an extraction nor retire ---------------------------------
    def test_human_manual_and_shared_cards_neither_force_extraction_nor_retire(self):
        other = self.project.write_note('docs/other.md', 'Other source.\n')

        def protected():
            self.direct(['Delta'], trigger='manual')
            self.direct(['Epsilon'], extra_sources=[other])
        self.legacy_state(titles=('alpha', 'beta', 'gamma', 'zeta'), rev1=protected)
        beta = self.path('beta')
        beta.write_text(beta.read_text(encoding='utf-8') + '\n## Notes\n\nHand-written note.\n', encoding='utf-8')
        gamma = self.path('gamma')
        gamma.write_text(gamma.read_text(encoding='utf-8').replace(
            'Durable decision about gamma.', 'Durable decision about gamma, corrected.'), encoding='utf-8')
        zeta = self.path('zeta')
        zeta.write_text(zeta.read_text(encoding='utf-8').replace('createdBy: memvane', 'createdBy: editor'),
                        encoding='utf-8')
        before = {name: self.path(name).read_bytes() for name in self.cards()}
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.assertEqual(self.calls('extract'), 0)
        # One verified superseded card makes the source worth one extraction; only it retires.
        self.direct(['Eta'])  # at REV2
        self.run_verify()
        self.project.write_note('docs/source.md', REV3)
        self.direct(['Alpha'])
        self.run_verify()
        self.fake.calls.clear()
        self.process([card('Alpha')])
        self.run_verify()
        self.assertEqual(self.archived(), [('eta', 'superseded_by_revision')])
        self.assertEqual({name: self.path(name).read_bytes() for name in before if name != 'alpha'},
                         {name: data for name, data in before.items() if name != 'alpha'})

    # -- fail-closed: nothing retires unless the extraction finished ---------------------------
    def assert_nothing_retired(self):
        self.run_verify()
        self.assertEqual((self.archived(), self.retired()), ([], []))
        self.assertIn('gamma', self.cards())

    def assert_not_paid_again(self):
        calls = self.calls('extract')
        self.assertEqual(self.process()[1], ['already_compiled_revision'])
        self.assertEqual(self.calls('extract'), calls)

    def test_failed_extraction_retires_nothing_and_keeps_the_job(self):
        self.legacy_state()
        with mock.patch.object(worker, 'run_extractor', return_value=(None, 'extractor_timeout', None)):
            self.assertEqual(self.process()[0][:2], (False, True))
        self.assertEqual(self.record(), None)
        self.assert_nothing_retired()

    def test_unusable_answer_is_recorded_and_not_bought_again(self):
        self.legacy_state()
        self.fake.responses['extract'] = lambda payload, argv: 'not an object'
        self.assertEqual(self.process()[0][:2], (True, False))
        self.assertEqual(self.record(), 'failed')
        self.assert_nothing_retired()
        self.assert_not_paid_again()

    def test_budget_deferral_retires_nothing(self):
        self.legacy_state()
        token = worker._EXTRACTOR_BUDGET.set({'remaining': 0})
        try:
            result, reasons = self.process()
        finally:
            worker._EXTRACTOR_BUDGET.reset(token)
        self.assertEqual((result[:2], reasons, self.calls('extract'), self.record()),
                         ((False, True), ['extractor_budget_deferred'], 0, None))
        self.assert_nothing_retired()

    def test_capped_answer_retires_nothing_and_is_not_bought_again(self):
        self.legacy_state()
        self.config['compile'].setdefault('budget', {})['cardsPerSource'] = 1
        self.assertEqual(self.process([card('Beta'), card('Gamma Two')])[0][:2], (True, False))
        self.assertEqual((self.open_rows(), self.record()), ([('replace', 'beta')], 'incomplete'))
        self.assert_nothing_retired()
        self.assert_not_paid_again()

    def test_empty_answer_retires_nothing_and_is_not_bought_again(self):
        self.legacy_state()
        self.assertEqual(self.process([])[0][:2], (True, False))
        self.assertEqual(self.record(), 'incomplete')
        self.assert_nothing_retired()
        self.assert_not_paid_again()

    def test_non_object_candidate_makes_the_answer_incomplete(self):
        self.legacy_state()
        self.process([card('Beta'), 'not a card'])
        self.assertEqual(self.record(), 'incomplete')
        self.assert_nothing_retired()

    def test_rejected_candidate_retires_nothing(self):
        self.legacy_state()
        rejected = {'title': 'Beta', 'summary': 'user: hello\nassistant: hi\nuser: again\nassistant: ok'}
        self.assertEqual(self.process([rejected])[0][:2], (False, True))
        self.assert_nothing_retired()

    def test_source_change_during_extraction_retires_nothing(self):
        self.legacy_state()

        def edit(payload, argv):
            self.project.write_note('docs/source.md', REV3)
            return {'candidates': [card('Beta')]}
        self.fake.responses['extract'] = edit
        self.assertEqual(self.process()[0][:2], (False, True))
        self.assert_nothing_retired()

    def test_truncated_source_holds_retirement_and_is_not_bought_again(self):
        self.legacy_state()
        self.config['compile']['maxSourceChars'] = 20
        reasons = self.process([card('Beta')])[1]
        self.assertIn('superseded_held_truncated', reasons)
        self.assertEqual(self.record(), 'held_truncated')
        self.assert_nothing_retired()
        self.assert_not_paid_again()

    def test_merge_needed_cards_stay_and_the_rest_retire(self):
        self.legacy_state(titles=('alpha', 'beta', 'gamma', 'delta'),
                          rev1=lambda: self.direct(['Gamma'], targetPath='concepts/gamma-copy.md'))
        self.assertIn('gamma-copy', self.cards())
        # Gamma is ambiguous (gamma and gamma-copy carry the title); Alpha is rewritten.
        self.process([card('Gamma'), card('Alpha')])
        self.assertEqual((self.open_rows(), self.record()), ([('replace', 'alpha')], 'pending'))
        self.run_verify()
        self.assertEqual(self.archived(), [('beta', 'superseded_by_revision'),
                                           ('delta', 'superseded_by_revision')])
        self.assertIn('gamma', self.cards())
        self.assertIn('gamma-copy', self.cards())
        self.assert_not_paid_again()

    def test_merge_needed_only_answer_retires_nothing_without_a_reviewed_rewrite(self):
        self.legacy_state(titles=('alpha', 'beta', 'gamma', 'delta'),
                          rev1=lambda: self.direct(['Gamma'], targetPath='concepts/gamma-copy.md'))
        self.process([card('Gamma')])
        self.assertEqual((self.open_rows(), self.record()), ([], 'held_no_rewrite'))
        self.run_verify()
        self.assertEqual((self.calls('verify'), self.archived()), (0, []))
        self.assert_not_paid_again()

    # -- the recorded attempt holds without a proving card ---------------------------------------
    def all_verified_then_rev2(self):
        self.process([card('Alpha'), card('Beta'), card('Gamma')])
        self.run_verify()
        self.project.write_note('docs/source.md', REV2)
        self.fake.calls.clear()

    def test_no_proof_failed_review_is_not_bought_again(self):
        self.all_verified_then_rev2()
        self.verdicts['Alpha'] = FAIL
        self.process([card('Alpha')])
        self.run_verify()
        self.assertEqual(self.record(), 'held_review_failed')
        self.assertEqual(self.process([card('Alpha')])[1], ['supersession_recorded'])
        self.assertEqual((self.calls('extract'), self.calls('verify'), self.record()), (1, 1, 'held_review_failed'))

    def test_truncated_anchors_are_not_a_reuse_witness(self):
        self.all_verified_then_rev2()
        with mock.patch.object(supersession, 'MAX_RECORDED_CARDS', 2):
            self.process([])
            revision = self.project.revision(self.source)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                payload = store.get_suppression('supersession', revision['path'])['payload']
            self.assertEqual((len(payload['anchors']), payload['anchorsTruncated']), (2, True))
            self.assertFalse(supersession.recorded(self.root, revision, self.bound))

    def test_no_proof_empty_answer_is_not_bought_again(self):
        self.all_verified_then_rev2()
        self.process([])
        self.assertEqual(self.record(), 'incomplete')
        self.assertEqual(self.process([])[1], ['supersession_recorded'])
        self.assertEqual(self.calls('extract'), 1)

    def test_no_proof_unusable_answer_is_recorded(self):
        self.all_verified_then_rev2()
        self.fake.responses['extract'] = lambda payload, argv: 'not an object'
        self.process()
        self.assertEqual(self.record(), 'failed')
        self.assertEqual(self.process()[1], ['supersession_recorded'])
        self.assertEqual(self.calls('extract'), 1)

    def test_forced_and_partial_jobs_still_extract_recorded_bytes(self):
        self.all_verified_then_rev2()
        self.process([])
        self.assertEqual(self.record(), 'incomplete')
        self.answers.append([card('Alpha')])
        worker.process_job_settled(self.root, self.config, self.config['compile'],
                                   {**self.job(), 'forceRecompile': True})
        self.assertEqual(self.calls('extract'), 2)

    # -- the attempt's card lists ----------------------------------------------------------------
    def test_more_than_twenty_rewritten_cards_are_all_kept_out_of_retirement(self):
        titles = ('alpha',) + tuple(f'card{index:02d}' for index in range(22))
        self.config['compile'].setdefault('budget', {})['cardsPerSource'] = 25
        self.legacy_state(titles=titles)
        self.process([card(title.title()) for title in titles[1:22]])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            payload = store.get_suppression('supersession', 'docs/source.md')['payload']
        self.assertEqual((payload['outcome'], len(payload['written'])), ('pending', 21))
        self.run_verify()
        self.assertEqual(self.archived(), [('card21', 'superseded_by_revision')])

    def test_an_attempt_naming_too_many_cards_is_incomplete(self):
        self.legacy_state()
        with mock.patch.object(supersession, 'MAX_RECORDED_CARDS', 1):
            self.process([card('Beta'), card('Gamma')])
        self.assertEqual(self.record(), 'incomplete')
        self.assert_nothing_retired()

    # -- settle rechecks the source before every retirement --------------------------------------
    def test_a_source_edit_during_retirement_stops_it(self):
        from memvane.wiki.lifecycle import api as lifecycle
        self.legacy_state(titles=('alpha', 'beta', 'gamma', 'delta'))
        self.process([card('Beta')])
        old = self.project.revision(self.source)['sha256']
        real = lifecycle.retire_card

        def retire_then_edit(*args):
            outcome = real(*args)
            self.project.write_note('docs/source.md', REV3)
            return outcome
        with mock.patch.object(lifecycle, 'retire_card', side_effect=retire_then_edit):
            self.run_verify()
        self.assertEqual(len(self.archived()), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row = store.get_suppression('supersession', 'docs/source.md')
        self.assertEqual((row['bodyHash'], row['payload']['outcome']), (old, 'source_changed'))

    # -- pages the compiler did not write --------------------------------------------------------
    def test_scan_skips_pages_without_frontmatter_or_utf8(self):
        self.legacy_state()
        (self.wiki / 'notes').mkdir(exist_ok=True)
        (self.wiki / 'notes/plain.md').write_bytes('메모 노트\n'.encode('cp949'))
        (self.wiki / 'notes/legacy.md').write_bytes(b'---\n' + '제목: 메모\n'.encode('cp949') + b'---\n')
        found = supersession.scan(self.root, self.bound, self.project.revision(self.source))
        self.assertEqual((found['unreadable'], sorted(c.stem for c, _ in found['superseded'])),
                         (1, ['beta', 'gamma']))

    # -- ratio guard and the per-pass cap -------------------------------------------------------
    def larger_wiki(self, count=12):
        filler = self.project.write_note('docs/filler.md', 'Filler source.\n')
        revision = self.project.revision(filler)
        for index in range(count):
            result = self.write(self.root, {
                **card(f'Filler {index}'), 'sources': [{k: revision[k] for k in ('kind', 'path', 'collection')}],
                'sourceRevisions': [revision], 'engine': 'claude', 'trigger': 'post_tool_source'})
            self.assertEqual(result['action'], 'created')

    def test_ratio_guard_holds_a_source_whose_answer_drops_most_cards(self):
        self.legacy_state(titles=('alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta'), rev1=self.larger_wiki)
        reasons = self.process([card('Beta')])[1]
        guarded, = [row for row in self.log() if row.get('reason') == 'superseded_retire_guarded']
        self.assertEqual((guarded['wouldRetire'], guarded['supersededCards']), (4, 5))
        self.assertIn('superseded_retire_guarded', reasons)
        self.assertEqual(self.record(), 'held_ratio')
        self.run_verify()
        self.assertEqual(self.archived(), [])
        self.assert_not_paid_again()
        # Released retention removes the base slot during checkout absence.
        bundle = archived_tag(REPO, self.tmp, 'v1.1.12')
        saved = self.tmp / 'source-away.md'
        self.source.rename(saved)
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO)))}
        child = subprocess.run([sys.executable, '-B', str(TESTS / 'tagged_released_pipeline.py'), str(bundle),
                                'maintain', str(self.root)], cwd=bundle, env=env, capture_output=True,
                               text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(json.loads(child.stdout.splitlines()[-1])['rows']['supersession'], 0)
        saved.rename(self.source)
        self.assert_not_paid_again()
        self.assertEqual(self.record(), 'held_ratio')

    def _check_supersession_holds_unreturned_card(self, hold):
        from memvane.wiki.engines import api as engines

        self.direct(['Beta', 'Gamma', 'Delta', 'Epsilon', 'Zeta', 'Theta'])
        self.larger_wiki()
        self.run_verify()
        self.direct(['Alpha'])
        alpha = self.path('alpha').relative_to(self.root).as_posix()

        def uncertain(_argv, payload, _timeout, _cwd):
            identity = engines.planned_verify_invocation(payload['engine'], payload)
            return {'verdict': 'inconclusive', 'claims': [], 'reasons': ['uncertain'],
                    '_qmd': {'verifyInvocation': identity}}, None, 0

        with mock.patch.object(engines, 'run_extractor', side_effect=uncertain) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_called_once()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            older, = store.open_verify_jobs()
            self.assertEqual(older['payload']['targetPath'], alpha)
        self.project.write_note('docs/source.md', REV2)
        if hold == 'held_truncated':
            self.config['compile']['maxSourceChars'] = 20
        self.fake.calls.clear()
        self.process([card('Beta')])
        self.run_verify()
        self.assertEqual((self.record(), self.status('alpha'), self.archived()), (hold, 'generated', []))
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 1))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual([row for row in store.open_verify_jobs() if row['payload']['targetPath'] == alpha], [])
            rows = [row for row in store.queued_jobs('verify', states=('done', 'dropped'))
                    if row['payload']['targetPath'] == alpha]
            self.assertEqual(len(rows), 2)
            current = store.verify_job(older['jobId'])
            self.assertEqual(current['state'], 'done')
            self.assertNotIn('_verdict', current['payload'])

    def test_truncated_supersession_does_not_buy_old_followup(self):
        self._check_supersession_holds_unreturned_card('held_truncated')

    def test_ratio_supersession_does_not_buy_old_followup(self):
        self._check_supersession_holds_unreturned_card('held_ratio')

    def test_ratio_guard_lets_half_of_the_cards_retire(self):
        titles = ('alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta', 'eta')
        self.legacy_state(titles=titles, rev1=self.larger_wiki)
        self.process([card('Beta'), card('Gamma'), card('Delta')])
        self.assertEqual(self.record(), 'pending')
        self.run_verify()
        self.assertEqual([name for name, _ in self.archived()], ['epsilon', 'eta', 'zeta'])

    def test_settle_retires_at_most_the_pass_cap_and_finishes_on_the_next_pass(self):
        self.legacy_state(titles=('alpha', 'beta', 'gamma', 'delta'))
        self.process([card('Beta')])
        with mock.patch.object(supersession, 'MAX_RETIRE_PER_RUN', 1):
            self.run_verify()
            self.assertEqual((len(self.archived()), self.record()), (1, 'pending'))
            self.run_verify()
        self.assertEqual([name for name, _ in self.archived()], ['delta', 'gamma'])
        self.assertEqual(self.record(), 'retired')

    def test_settle_error_is_logged_and_the_pass_goes_on(self):
        from memvane.wiki.lifecycle import api as lifecycle
        self.legacy_state()
        self.process([card('Beta')])
        with mock.patch.object(lifecycle, 'retire_card', side_effect=ValueError('selected_route_changed')):
            self.run_verify()  # the review still runs and passes
        self.assertEqual((self.status('beta'), self.sha('beta'), self.archived()), ('verified', True, []))
        self.assertIn('superseded_retire_error', [row.get('reason') for row in self.log()])
        self.assertEqual(self.record(), 'pending')
        self.run_verify()
        self.assertEqual(self.archived(), [('gamma', 'superseded_by_revision')])

    # -- released readers of the ledger row ------------------------------------------------------
    def test_released_ledger_readers_keep_and_ignore_the_supersession_row(self):
        self.legacy_state()
        self.process([card('Beta')])
        self.assertEqual(self.record(), 'pending')
        for tag in ('v1.1.4', 'v1.1.6'):
            bundle = archived_tag(REPO, self.tmp, tag)
            env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO)))}
            for command in ('maintain',) + (('summary',) if tag == 'v1.1.6' else ()):
                child = subprocess.run(
                    [sys.executable, '-B', str(TESTS / 'tagged_released_pipeline.py'), str(bundle), command,
                     str(self.root)], cwd=bundle, env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual(child.returncode, 0, child.stderr)
                data = json.loads(child.stdout.splitlines()[-1])
                if command == 'maintain':
                    self.assertEqual(data['rows']['supersession'], 1, tag)
                else:
                    self.assertEqual(data['byKind']['supersession'], 1)
        self.assertEqual(self.record(), 'pending')
