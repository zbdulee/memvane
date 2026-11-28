"""Age pruning past the card limit (``wiki_prune``), one test per state-table cell.

State table: ``docs/dev/progress-wiki-stale-retire.md``, section "카드 상한 제거와 초과
정리". Every card comes from this release's compile writer through the compile worker
(fake host CLI) and the real verify worker; its ``updated`` is the writer's own date
(``wiki_compile.today``) and the prune's clock (``wiki_prune.today``) is moved forward.
``PRUNE_CARD_LIMIT`` is lowered so a handful of cards stands for 10,000; one test runs the
real limit with 10,001 copies of a writer card. Paid calls are the fake CLI's calls.
"""
from __future__ import annotations

import contextlib
from datetime import date, timedelta
import io
import json
import os
import shutil
from unittest import mock

from memvane.wiki.compile import wiki_compile as writer, wiki_compile_worker as worker
from memvane.wiki.lifecycle import api as lifecycle, types as lifecycle_types, wiki_prune
from memvane.wiki.lifecycle import wiki_source_retire
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config

BASE = date(2024, 1, 1)
PASS = {'verdict': 'pass', 'claims': [{'claim': 'c', 'supported': True, 'quote': 'q'}], 'reasons': []}


class AgePrune(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root.resolve()
        self.wiki = self.root / '.memvane/wiki'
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
        self.fake = FakeEngines({'extract': lambda payload, argv: {'candidates': self.answers.pop(0)},
                                 'verify': PASS}).install(self)
        self.activity = []
        self.written_on = BASE
        from memvane.diagnostics import api as event_log
        real_wiki_event = event_log.wiki

        def activity(state_root, action, rel, title, **kwargs):
            self.activity.append((action, rel.rsplit('/', 1)[-1][:-3], kwargs.get('reason')))
            return real_wiki_event(state_root, action, rel, title, **kwargs)
        self.lifecycle_log = self.home / 'lifecycle.log'
        for item in (mock.patch.dict(os.environ, {'QMD_DIRTY_QUEUE': str(self.root / 'dirty-queue'),
                                                  'QMD_SYNC_STATE_DIR': str(self.home / 'scan-state'),
                                                  'QMD_WIKI_LIFECYCLE_LOG': str(self.lifecycle_log),
                                                  'QMD_SOURCE_SCAN_MAX': '', 'QMD_ENGINE': 'claude'}),
                     mock.patch.object(workspace, 'selected', side_effect=lambda _root: self.bound),
                     mock.patch.object(workspace, 'recheck'),
                     mock.patch.object(workspace, 'request_sync'),
                     mock.patch.object(workspace, 'request_compile'),
                     mock.patch.object(event_log, 'wiki', side_effect=activity),
                     mock.patch.object(worker, 'gather_similar_pages', return_value=[]),
                     mock.patch.object(worker, 'compile_candidate', side_effect=self.write),
                     mock.patch.object(writer, 'today', side_effect=lambda: self.written_on.isoformat()),
                     mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 4)):
            item.start()
            self.addCleanup(item.stop)

    # -- writers -------------------------------------------------------------------------------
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

    def job(self, rel):
        return {'ts': '2026-11-28T00:00:00Z', 'trigger': 'session_start_source', 'engine': 'claude',
                'cwd': str(self.root), 'source': {'kind': 'file', 'path': rel, 'collection': self.project.raw_name},
                'selectedRoute': workspace.route_identity(self.bound)}

    def compile(self, rel, *titles, day=0):
        """One paid extraction of ``rel`` answering ``titles``, written on ``BASE + day``."""
        self.written_on = BASE + timedelta(days=day)
        self.answers.append([{'title': t, 'summary': f'Durable decision about {t.lower()}.'} for t in titles])
        before = len(self.log())
        result = worker.process_job_settled(self.root, self.config, self.config['compile'], self.job(rel))
        return result, [row.get('reason') for row in self.log()[before:] if row.get('reason')]

    def cards_of(self, count, *, day=0, step=0, verify=True, prefix='topic'):
        """``count`` sources with one card each; card ``i`` is written on ``day + i * step``."""
        for index in range(count):
            rel = f'docs/{prefix}-{index}.md'
            self.project.write_note(rel, f'# {prefix} {index}\n\nDurable decision {index}.\n')
            self.assertEqual(self.compile(rel, f'{prefix.title()} {index}', day=day + index * step)[0][:2],
                             (True, False))
        if verify:
            self.run_verify()
        self.fake.calls.clear()

    def direct(self, rel, title, *, trigger, day=0):
        """The writer's call for one card of ``rel`` as it is now, with ``trigger``."""
        self.written_on = BASE + timedelta(days=day)
        revision = self.project.revision(self.root / rel)
        ref = {k: revision[k] for k in ('kind', 'path', 'collection')}
        result = self.write(self.root, {'title': title, 'summary': f'Durable decision about {title.lower()}.',
                                        'sources': [ref], 'authoritativeSources': [ref],
                                        'sourceRevisions': [revision], 'engine': 'claude', 'trigger': trigger})
        self.assertEqual(result['action'], 'created', result)

    def run_verify(self):
        for _ in range(20):
            worker._run_verify_pass(self.root, self.config, self.config['compile'])
            if not self.open_rows():
                return
        self.fail(f'verify rows left open: {self.open_rows()}')

    # -- lifecycle -----------------------------------------------------------------------------
    def lifecycle(self, age_days):
        """One lifecycle run on ``BASE + age_days``."""
        with mock.patch.object(wiki_prune, 'today', return_value=BASE + timedelta(days=age_days)):
            return lifecycle.run_pass(str(self.root))

    # -- observation ---------------------------------------------------------------------------
    def log(self):
        return pipeline.log_rows(self.root, 'candidate')

    def calls(self, task):
        return sum(1 for call in self.fake.calls if call['task'] == task)

    def cards(self):
        return sorted(path.stem for path in self.wiki.rglob('*.md') if path.parent != self.wiki)

    def path(self, name):
        return next(self.wiki.rglob(f'{name}.md'))

    def open_rows(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            rows = store.queued_jobs('verify', states=('queued', 'claimed'))
        return sorted(row['payload']['targetPath'].rsplit('/', 1)[-1][:-3] for row in rows)

    def pruned(self):
        return [name for action, name, reason in self.activity if action == 'deleted' and reason == 'pruned_by_age']

    def queue_rows(self):
        from tests.support.queue_files import pending_text
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        return [json.loads(line) for line in pending_text(queue).splitlines() if line.strip()]

    def archived(self):
        return sorted((self.root / '.memvane/compile/retired-wiki').glob('*'))

    # -- the real limits -----------------------------------------------------------------------
    def test_the_real_limits_and_plan(self):
        self.assertEqual((lifecycle_types.PRUNE_AGE_DAYS, lifecycle_types.MAX_PRUNE_PER_RUN,
                          lifecycle_types.PRUNE_REASON), (730, 500, 'pruned_by_age'))
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 10_000):
            self.assertEqual([wiki_prune.plan(count, [None] * found) for count, found in
                              ((10_000, 600), (10_001, 600), (10_600, 600), (11_000, 600), (10_300, 7))],
                             [0, 1, 500, 500, 7])

    def test_10001_writer_cards_prune_exactly_one_at_the_real_limit(self):
        self.cards_of(1)
        card = self.path('topic-0')
        for index in range(10_000):
            shutil.copyfile(card, card.with_name(f'topic-copy-{index:05}.md'))
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 10_000):
            reports = []
            for age in (730, 731):
                with mock.patch.object(wiki_prune, 'today', return_value=BASE + timedelta(days=age)):
                    report = lifecycle.dry_run(str(self.root))
                reports.append((report['cards'], report['prune']['candidates'], report['prune']['wouldDelete']))
            self.assertEqual(reports, [(10_001, 0, 0), (10_001, 10_001, 1)])
            result = self.lifecycle(731)
            self.assertEqual((result['pruned'], result['cards']), (1, 10_000))
            # Same ``updated`` everywhere: the path breaks the tie (``topic-0`` < ``topic-copy-*``).
            self.assertEqual(self.pruned(), ['topic-0'])
            self.assertEqual(self.lifecycle(731)['pruned'], 0)

    # -- cells ---------------------------------------------------------------------------------
    def test_at_the_limit_nothing_is_pruned(self):
        self.cards_of(4)
        result = self.lifecycle(731 + 365)
        self.assertEqual((result['cards'], result['pruned'], 'prune' in result), (4, 0, False))
        self.assertEqual((self.cards(), self.pruned()), ([f'topic-{i}' for i in range(4)], []))

    def test_over_the_limit_the_oldest_go_until_the_limit_and_the_lifecycle_still_runs(self):
        self.cards_of(6, step=1)
        # A young card's source changes: the judgement after the prune enqueues it.
        self.project.write_note('docs/topic-5.md', '# topic 5\n\nEdited.\n')
        result = self.lifecycle(5 + 731)
        self.assertEqual((result['pruned'], result['cards'], result['prune']['candidates']), (2, 4, 6))
        self.assertEqual(self.pruned(), ['topic-0', 'topic-1'])
        self.assertEqual(self.cards(), ['topic-2', 'topic-3', 'topic-4', 'topic-5'])
        self.assertEqual((result['judged'], result['examined'], result['enqueued']), (4, 4, 1))
        self.assertEqual([row['source']['path'] for row in self.queue_rows()], ['docs/topic-5.md'])
        # Full deletion: no retired-wiki copy and no retirement line.
        self.assertEqual(self.archived(), [])
        self.assertNotIn('retired', [action for action, _, _ in self.activity])
        self.assertIn('PRUNE cards=6 limit=4 candidates=6 planned=2 deleted=2', self.lifecycle_log.read_text())
        again = self.lifecycle(5 + 731)
        self.assertEqual((again['pruned'], again['cards'], 'prune' in again), (0, 4, False))
        self.assertEqual(self.calls('extract'), 0)

    def test_updated_boundary_729_730_731_days(self):
        self.cards_of(5)
        for age in (729, 730):
            result = self.lifecycle(age)
            self.assertEqual((result['prune']['candidates'], result['pruned']), (0, 0), age)
        result = self.lifecycle(731)
        self.assertEqual((result['prune']['candidates'], result['pruned'], result['cards']), (5, 1, 4))
        self.assertEqual(self.pruned(), ['topic-0'])

    def test_human_edits_manual_and_unreadable_updated_are_never_candidates(self):
        self.cards_of(2, prefix='machine', day=10)
        self.cards_of(5)
        self.project.write_note('docs/manual.md', '# manual\n\nDurable decision.\n')
        self.direct('docs/manual.md', 'Manual Card', trigger='manual')
        outside = self.path('topic-0')
        outside.write_text(outside.read_text(encoding='utf-8') + '\nA note a person wrote.\n', encoding='utf-8')
        inside = self.path('topic-1')  # verified: an edit inside the managed block breaks verifiedBodyHash
        text = inside.read_text(encoding='utf-8')
        self.assertIn('\nverifiedBodyHash: ', text)
        inside.write_text(text.replace('Durable decision about topic 1.', 'A person rewrote this.'),
                          encoding='utf-8')
        for name, old, new in (('topic-2', f'updated: {BASE.isoformat()}\n', ''),
                               ('topic-3', f'updated: {BASE.isoformat()}', 'updated: someday'),
                               ('topic-4', f'updated: {BASE.isoformat()}', 'updated: ""')):
            card = self.path(name)
            body = card.read_text(encoding='utf-8')
            self.assertIn(old, body)
            card.write_text(body.replace(old, new, 1), encoding='utf-8')
        before = {name: self.path(name).read_bytes() for name in self.cards()}
        # 8 cards, limit 4: only the two untouched machine cards can go.
        result = self.lifecycle(10 + 731)
        self.assertEqual((result['prune']['candidates'], result['pruned'], result['cards']), (2, 2, 6))
        self.assertEqual(self.pruned(), ['machine-0', 'machine-1'])
        self.assertEqual({name: self.path(name).read_bytes() for name in self.cards()},
                         {name: data for name, data in before.items() if not name.startswith('machine')})

    def test_a_card_with_an_open_verify_row_is_held(self):
        self.cards_of(4, day=5)
        self.project.write_note('docs/pending.md', '# pending\n\nDurable decision.\n')
        self.compile('docs/pending.md', 'Pending', day=0)  # oldest, review still queued
        self.assertEqual(self.open_rows(), ['pending'])
        result = self.lifecycle(5 + 731)
        self.assertEqual((result['prune']['verifyHeld'], result['prune']['candidates'], result['pruned']),
                         (1, 4, 1))
        self.assertEqual(self.pruned(), ['topic-0'])
        self.assertIn('pending', self.cards())

    def test_at_most_max_prune_per_run_cards_a_run(self):
        self.cards_of(9, step=1)
        with mock.patch.object(lifecycle_types, 'MAX_PRUNE_PER_RUN', 2):
            runs = [self.lifecycle(8 + 731)['pruned'] for _ in range(4)]
        self.assertEqual(runs, [2, 2, 1, 0])
        self.assertEqual(self.pruned(), [f'topic-{i}' for i in range(5)])
        self.assertEqual(len(self.cards()), 4)

    def test_bytes_changed_right_before_the_delete_keep_the_card(self):
        self.cards_of(5, step=1)
        real = wiki_source_retire.delete_card
        edited = []

        def edit_then_delete(root, wiki_root, selected, card, expected, reason, *, allowed=None):
            if not edited:  # a person saves the first candidate after the census read it
                card.write_text(expected + '\nA late human note.\n', encoding='utf-8')
                edited.append(card.stem)
            return real(root, wiki_root, selected, card, expected, reason, allowed=allowed)
        with mock.patch.object(wiki_source_retire, 'delete_card', side_effect=edit_then_delete):
            result = self.lifecycle(4 + 731)
        self.assertEqual((result['prune']['skipped'], result['pruned'], result['cards']), (1, 1, 4))
        self.assertEqual((edited, self.pruned()), (['topic-0'], ['topic-1']))
        self.assertTrue(self.path('topic-0').read_text(encoding='utf-8').endswith('A late human note.\n'))
        # The edited card is a person's card now: never a candidate again.
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 1), \
                mock.patch.object(wiki_prune, 'today', return_value=BASE + timedelta(days=4 + 731)):
            report = lifecycle.dry_run(str(self.root))
        self.assertEqual((report['prune']['candidates'], report['prune']['wouldDelete']), (3, 3))

    def test_a_pruned_card_is_not_paid_for_again_until_its_source_changes(self):
        self.cards_of(4, day=5)
        self.project.write_note('docs/old.md', '# old\n\nDurable decision.\n')
        self.compile('docs/old.md', 'Old', day=0)
        self.run_verify()
        self.fake.calls.clear()
        self.assertEqual(self.lifecycle(5 + 731)['pruned'], 1)
        self.assertEqual(self.pruned(), ['old'])
        # Same bytes: no lifecycle run enqueues the source; nothing is paid.
        self.assertEqual([self.lifecycle(5 + 731)['enqueued'] for _ in range(2)], [0, 0])
        self.assertEqual((self.queue_rows(), self.calls('extract')), ([], 0))
        # The source changes: its next job is extracted again and the card comes back.
        self.project.write_note('docs/old.md', '# old\n\nDurable decision, revised.\n')
        result, _ = self.compile('docs/old.md', 'Old', day=900)
        self.assertEqual((result[:2], self.calls('extract')), ((True, False), 1))
        self.assertIn('old', self.cards())

    def test_a_same_bytes_job_after_a_partial_prune_is_proven_by_the_surviving_card(self):
        self.cards_of(4, day=5)
        self.project.write_note('docs/old.md', '# old\n\nDurable decision.\n')
        self.compile('docs/old.md', 'Old Alpha', day=0)
        self.direct('docs/old.md', 'Old Beta', trigger='session_start_source', day=3)
        self.run_verify()
        self.fake.calls.clear()
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 5):
            self.assertEqual(self.lifecycle(5 + 731)['pruned'], 1)
        self.assertEqual(self.pruned(), ['old-alpha'])
        result, reasons = self.compile('docs/old.md', 'Old Alpha', day=900)
        self.assertEqual((result[:2], reasons, self.calls('extract')), ((True, False), ['already_compiled_revision'], 0))
        self.assertNotIn('old-alpha', self.cards())
        self.answers.clear()

    def test_an_interrupted_pass_resumes_without_overshooting_the_limit(self):
        self.cards_of(7, step=1)
        real = wiki_source_retire.delete_card
        seen = []

        def crash_on_second(*args, **kwargs):
            seen.append(args[3].stem)
            if len(seen) == 2:
                raise KeyboardInterrupt('killed between two deletions')
            return real(*args, **kwargs)
        with mock.patch.object(wiki_source_retire, 'delete_card', side_effect=crash_on_second), \
                self.assertRaises(KeyboardInterrupt):
            self.lifecycle(6 + 731)
        self.assertEqual((self.pruned(), len(self.cards())), (['topic-0'], 6))
        result = self.lifecycle(6 + 731)
        self.assertEqual((result['pruned'], result['cards']), (2, 4))
        self.assertEqual(self.pruned(), ['topic-0', 'topic-1', 'topic-2'])

