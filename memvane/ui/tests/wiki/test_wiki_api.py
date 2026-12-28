"""Wiki browser reads over a real selected install, its linked worktree and its registry rows.

The install is built and selected through the install use cases and registered
the way setup registers it (``registry.api.after_setup``); cards come from the
project fixture's card writer and the ledger rows from the pipeline's own
writers. Nothing here writes a registry row, a ledger row or a route by hand.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import time
from unittest import mock

from memvane.registry import api as registry
from memvane.ui import wiki_adapters
from memvane.ui.read_adapters import TargetError
from memvane.ui.types import target_id
from tests.support.case import FixtureCase

AUTO = ('<!-- qmd:auto:start id="main" sourceHash="abc123" -->\n'
        '## Summary\nAuto text.\n<!-- qmd:auto:end -->\n')


def tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob('*')):
        if path.is_file() and not path.is_symlink() and not path.name.endswith(('-wal', '-shm')):
            digest.update(str(path).encode() + path.read_bytes())
    return digest.hexdigest()


class WikiFixtureCase(FixtureCase):
    """A selected install with six cards, a linked worktree and a changed source."""

    def setUp(self):
        super().setUp()
        from tests.support.install_builder import build_install
        from tests.support.project import make_project
        self.project = make_project(self.home, name='wikiproj', dirname='wikiproj', skip_paths=['private'])
        self.project.write_note('notes.md', 'line one\nline two\nline three\n')
        self.project.write_note('drift.md', 'original\n')
        self.project.write_note('private/secret.md', 'hidden source\n')
        self.project.write_card('concepts/alpha.md', title='Alpha', body='Alpha body.\n' + AUTO
                                + '\n## Notes\nManual tail.\n', sources=[self.project.root / 'notes.md'])
        self.project.write_card('concepts/beta.md', title='Beta', body='Beta body.\n', status='generated')
        self.project.write_card('concepts/drift.md', title='Drift', body='Drift.\n', sources=[self.project.root / 'drift.md'])
        self.project.write_card('concepts/secret.md', title='Secret', body='Hidden.\n',
                                sources=[self.project.root / 'private' / 'secret.md'])
        self.project.write_card('concepts/long.md', title='Long', body='word ' * 1200 + '\n',
                                status='generated')
        self.project.write_card('concepts/human.md', title='Human', body='No status.\n', status='draft')
        self.project.commit()
        self.worktree = self.project.linked_worktree('wt', 'feature')
        self.install = build_install(self, self.project, install_id='e' * 32)
        outcome = registry.after_setup('activate-index-origin', str(self.project.root), str(self.install.state),
                                       {'status': 'selected', 'phase': 'selected'})
        self.assertIn(outcome['status'], ('registered', 'unchanged'), outcome)
        self.id = self.install.install_id
        self.wt_id = target_id(self.id, str(self.worktree.root), 'worktree')
        # The drift card's source changes after the card recorded its revision.
        (self.project.root / 'drift.md').write_text('changed\n', encoding='utf-8')

    def list(self, target=None, **kwargs):
        return wiki_adapters.wiki_list(target or self.id, home=self.home, **kwargs)

    def rels(self, view):
        return [card['rel'] for card in view['cards']]


class WikiApiTests(WikiFixtureCase):
    def test_main_list_filters_and_ledger(self):
        before = tree_digest(self.project.root / '.memvane')
        view = self.list()
        self.assertEqual(tree_digest(self.project.root / '.memvane'), before)
        self.assertEqual((view['targetId'], view['ledgerFrom'], view['truncated']), (self.id, self.id, False))
        self.assertEqual(self.rels(view), ['concepts/alpha.md', 'concepts/beta.md', 'concepts/drift.md',
                                           'concepts/long.md', 'concepts/secret.md'])
        self.assertEqual(set(view['ledger']), {'compileJobs', 'verifyJobs', 'publishTxns', 'refreshEvents',
                                               'dedupPairs', 'v1PendingMigration', 'v1VerifyQueueCount'})
        self.assertEqual((view['ledger']['v1PendingMigration'], view['ledger']['v1VerifyQueueCount']), (False, 0))
        self.assertTrue(all(isinstance(count, int) for key, count in view['ledger'].items()
                            if key != 'v1PendingMigration'))
        alpha = view['cards'][0]
        self.assertEqual(set(alpha), {'rel', 'title', 'status', 'tokens', 'overBudget', 'stale', 'staleReason',
                                      'hidden', 'updatedAt', 'verifyVerdict', 'verifyResult', 'verifyJobState',
                                      'verifyJobReason'})
        self.assertEqual((alpha['verifyVerdict'], alpha['verifyResult'], alpha['verifyJobState'],
                          alpha['verifyJobReason']), (None, None, None, None))
        self.assertIsNone(alpha['staleReason'])
        self.assertEqual((alpha['title'], alpha['status'], alpha['stale'], alpha['hidden']),
                         ('Alpha', 'verified', False, False))
        # Unqueued generated cards without an open verify job or publish txn are NOT reported as pending.
        expected = {
            'verified': ['concepts/alpha.md', 'concepts/drift.md', 'concepts/secret.md'],
            'generated': ['concepts/beta.md', 'concepts/long.md'],
            'pending': [],
            'stale': ['concepts/drift.md'],
            'hidden': ['concepts/secret.md'],
            'over_budget': ['concepts/long.md'],
        }
        for status, rels in expected.items():
            self.assertEqual(self.rels(self.list(status=status)), rels, status)
        # beta and long have no sourceRevisions (unactionable); neither is awaitingQueue or openJobs.
        self.assertEqual(view['generatedSummary']['unactionable'], 2)
        self.assertEqual(view['generatedSummary']['openJobs'], 0)
        self.assertEqual(view['retiredCount'], 0)
        self.assertEqual(view['dedupStatus']['queued'], 0)
        self.assertEqual(self.rels(self.list(q='manual tail')), ['concepts/alpha.md'])
        limited = self.list(limit=2)
        self.assertEqual((len(limited['cards']), limited['truncated']), (2, True))
        for kwargs, code in (({'status': 'nope'}, 'status_invalid'), ({'limit': 0}, 'limit_invalid'),
                             ({'limit': 'x'}, 'limit_invalid'), ({'q': 'x' * 300}, 'q_invalid')):
            with self.assertRaises(TargetError) as caught:
                self.list(**kwargs)
            self.assertEqual((str(caught.exception), caught.exception.status), (code, 400))

    def test_stale_cards_name_a_deleted_or_a_changed_source(self):
        self.project.write_note('gone.md', 'about to go\n')
        self.project.write_card('concepts/gone.md', title='Gone', body='Gone.\n',
                                sources=[self.project.root / 'gone.md'])
        # Two sources: the changed one comes first, the deleted one still names the card.
        self.project.write_card('concepts/mixed.md', title='Mixed', body='Mixed.\n',
                                sources=[self.project.root / 'drift.md', self.project.root / 'gone.md'],
                                status='generated')
        (self.project.root / 'drift.md').write_text('original\n', encoding='utf-8')
        self.project.write_card('concepts/drift.md', title='Drift', body='Drift.\n',
                                sources=[self.project.root / 'drift.md'])
        (self.project.root / 'drift.md').write_text('changed again\n', encoding='utf-8')
        (self.project.root / 'gone.md').unlink()
        view = self.list(status='stale')
        self.assertEqual({card['rel']: (card['stale'], card['staleReason']) for card in view['cards']}, {
            'concepts/drift.md': (True, 'source_changed'),
            'concepts/gone.md': (True, 'source_deleted'),
            'concepts/mixed.md': (True, 'source_deleted'),
        })
        fresh = {card['rel']: (card['stale'], card['staleReason']) for card in self.list()['cards']
                 if card['rel'] in ('concepts/alpha.md', 'concepts/beta.md')}
        self.assertEqual(fresh, {'concepts/alpha.md': (False, None), 'concepts/beta.md': (False, None)})

    def test_each_source_is_checked_once_in_one_pass(self):
        from memvane.settings import api as settings
        from memvane.wiki.card import api as card_api
        root = self.project.root
        names = ('a.md', 'b.md', 'c.md', 'd.md')
        for name in names:
            self.project.write_note(name, f'{name} first\n')
        rev = {name: self.project.revision(root / name) for name in names}
        self.project.write_note('a.md', 'a changed\n')
        self.project.write_note('d.md', 'd changed\n')
        (root / 'b.md').unlink()
        config = settings.load_project_config(str(root))
        for order, reason, calls in (
                (('a.md', 'b.md', 'c.md'), 'source_deleted', 2),  # changed, then deleted: stop there
                (('a.md', 'c.md', 'd.md'), 'source_changed', 3),  # each source once, none twice
                (('c.md', 'b.md'), 'source_deleted', 2),
                (('c.md',), None, 1)):
            with self.subTest(order=order), mock.patch.object(card_api, 'check_card',
                                                              wraps=card_api.check_card) as spy:
                self.assertEqual(wiki_adapters._stale_reason([rev[name] for name in order], root, config), reason)
                self.assertEqual(spy.call_count, calls)
                self.assertEqual([len(call.args[0]['sourceRevisions']) for call in spy.call_args_list],
                                 [1] * calls)

    def test_worktree_lists_its_own_cards_and_reads_the_ledger_from_main(self):
        self.worktree.write_card('concepts/feature.md', title='Feature', body='Only here.\n')
        view = self.list(self.wt_id)
        self.assertEqual((view['targetId'], view['ledgerFrom']), (self.wt_id, self.id))
        self.assertIn('concepts/feature.md', self.rels(view))
        self.assertNotIn('concepts/feature.md', self.rels(self.list()))
        self.assertEqual(view['ledger'], self.list()['ledger'])

    def test_card_detail_splits_auto_and_manual_blocks(self):
        detail = wiki_adapters.wiki_card(self.id, 'concepts/alpha.md', home=self.home)
        front = detail['frontmatter']
        self.assertEqual((front['status'], front['createdBy']), ('verified', 'memvane'))
        self.assertEqual(list(front['sourceRevisions']), ['notes.md'])
        self.assertEqual(len(front['sourceRevisions']['notes.md']), 64)
        self.assertEqual((front['sourceSpans'], front['related'], front['aliases']), ([], [], []))
        self.assertEqual([block['kind'] for block in detail['blocks']], ['manual', 'auto', 'manual'])
        self.assertIn('Alpha body.', detail['blocks'][0]['markdown'])
        self.assertEqual(detail['blocks'][1]['markdown'], '## Summary\nAuto text.')
        self.assertIn('Manual tail.', detail['blocks'][2]['markdown'])
        self.assertNotIn('qmd:auto', ''.join(block['markdown'] for block in detail['blocks']))
        for rel, code, status in (('../x.md', 'rel_invalid', 400), ('/etc/passwd.md', 'rel_invalid', 400),
                                  ('concepts/alpha.txt', 'rel_invalid', 400),
                                  ('concepts/none.md', 'card_not_found', 404),
                                  ('concepts/human.md', 'card_status_unsupported', 422)):
            with self.assertRaises(TargetError) as caught:
                wiki_adapters.wiki_card(self.id, rel, home=self.home)
            self.assertEqual((str(caught.exception), caught.exception.status), (code, status), rel)

    def test_card_detail_resolves_related_and_refuses_a_symlinked_card(self):
        card = self.project.wiki / 'concepts' / 'gamma.md'
        card.write_text('---\ntitle: "Gamma"\nstatus: generated\ncreatedBy: memvane\naliases:\n  - "G"\n'
                        'related:\n  - "alpha"\n  - "missing-card"\n  - "[[the drift key|Drift]]"\n'
                        '  - "gone key"\n  - "twin key"\n---\n# Gamma\n', encoding='utf-8')
        for name, front in (('gone', 'status: discarded\ncanonicalKey: "gone key"'),
                            ('one', 'status: generated\ncanonicalKey: "twin key"'),
                            ('two', 'status: generated\ncanonicalKey: "twin key"')):
            (self.project.wiki / 'concepts' / f'{name}.md').write_text(f'---\n{front}\n---\n# K\n',
                                                                      encoding='utf-8')
        keyed = self.project.wiki / 'concepts' / 'keyed.md'
        keyed.write_text('---\nstatus: generated\ncanonicalKey: "The Drift Key"\n---\n# K\n', encoding='utf-8')
        detail = wiki_adapters.wiki_card(self.id, 'concepts/gamma.md', home=self.home)
        self.assertEqual(detail['frontmatter']['related'], [
            {'name': 'alpha', 'rel': 'concepts/alpha.md'},
            {'name': 'missing-card', 'rel': None},
            {'name': 'the drift key', 'rel': 'concepts/keyed.md'},
            # Only a discarded card has the key; two live cards share the key.
            {'name': 'gone key', 'rel': None},
            {'name': 'twin key', 'rel': None}])
        self.assertEqual(detail['frontmatter']['aliases'], ['G'])
        self.assertEqual(detail['blocks'], [{'kind': 'manual', 'markdown': '# Gamma'}])
        outside = Path(tempfile.mkdtemp(dir=self.home)) / 'outside.md'
        outside.write_text('---\nstatus: verified\n---\nleak\n', encoding='utf-8')
        os.symlink(outside, self.project.wiki / 'concepts' / 'link.md')
        with self.assertRaises(TargetError) as caught:
            wiki_adapters.wiki_card(self.id, 'concepts/link.md', home=self.home)
        self.assertEqual(str(caught.exception), 'path_escape_refused')
        self.assertNotIn('concepts/link.md', self.rels(self.list()))

    def test_source_reads_lines_and_highlights_inside_the_checkout(self):
        view = wiki_adapters.wiki_source(self.id, 'notes.md', highlights='2-3,9-12', home=self.home)
        self.assertEqual((view['targetId'], view['rel'], view['truncated']), (self.id, 'notes.md', False))
        self.assertEqual(view['lines'], ['line one', 'line two', 'line three'])
        self.assertEqual(view['highlights'], [{'startLine': 2, 'endLine': 3}])
        listed = wiki_adapters.wiki_source(self.id, 'notes.md', highlights=[{'startLine': 1, 'endLine': 1}],
                                           home=self.home)
        self.assertEqual(listed['highlights'], [{'startLine': 1, 'endLine': 1}])
        big = self.project.write_note('big.md', 'x' * 100 + '\n')
        big.write_bytes(b'y\n' * (wiki_adapters.SOURCE_LIMIT // 2 + 10))
        self.assertTrue(wiki_adapters.wiki_source(self.id, 'big.md', home=self.home)['truncated'])
        with self.assertRaises(TargetError) as caught:
            wiki_adapters.wiki_source(self.id, 'notes.md', highlights='3-1', home=self.home)
        self.assertEqual(str(caught.exception), 'highlights_invalid')

    def test_source_refuses_escapes_denied_skipped_and_binary_files(self):
        outside_dir = Path(tempfile.mkdtemp(dir=self.home))
        (outside_dir / 'leak.md').write_text('leak\n', encoding='utf-8')
        os.symlink(outside_dir / 'leak.md', self.project.root / 'link.md')
        os.symlink(outside_dir, self.project.root / 'linkdir')
        self.project.write_note('bin.dat', 'x')
        (self.project.root / 'bin.dat').write_bytes(b'abc\x00def')
        cases = (
            ('link.md', 'path_escape_refused', 403),
            ('linkdir/leak.md', 'path_escape_refused', 403),
            ('.memvane/settings.json', 'source_denied', 403),
            ('.git/HEAD', 'source_denied', 403),
            ('private/secret.md', 'source_skipped', 403),
            ('bin.dat', 'source_binary_refused', 400),
            ('missing.md', 'source_not_found', 404),
            ('../wikiproj/notes.md', 'rel_invalid', 400),
            (str(self.project.root / 'notes.md'), 'rel_invalid', 400),
            ('a\u2028b.md', 'rel_invalid', 400),
            ('concepts', 'not_a_regular_file', 400),
        )
        os.mkdir(self.project.root / 'concepts')
        for rel, code, status in cases:
            with self.assertRaises(TargetError) as caught:
                wiki_adapters.wiki_source(self.id, rel, home=self.home)
            self.assertEqual((str(caught.exception), caught.exception.status), (code, status), rel)

    def test_source_allows_a_system_symlink_above_the_target_root(self):
        # macOS ``/tmp`` -> ``/private/tmp``: an ancestor symlink above the proved root is not an escape.
        parent = Path(tempfile.mkdtemp(dir=self.home))
        alias = parent / 'alias'
        os.symlink(self.project.root.parent, alias)
        fd = wiki_adapters._open_below(str(alias / self.project.root.name), ['notes.md'])
        try:
            self.assertEqual(os.read(fd, 8), b'line one')
        finally:
            os.close(fd)
        if Path('/tmp').is_symlink():
            real = Path(tempfile.mkdtemp(dir='/tmp'))
            try:
                (real / 'f.md').write_text('ok\n', encoding='utf-8')
                fd = wiki_adapters._open_below(str(real), ['f.md'])
                os.close(fd)
            finally:
                (real / 'f.md').unlink()
                real.rmdir()

    def test_worktree_source_reads_its_own_checkout(self):
        self.worktree.write_note('wt-only.md', 'worktree text\n')
        view = wiki_adapters.wiki_source(self.wt_id, 'wt-only.md', home=self.home)
        self.assertEqual(view['lines'], ['worktree text'])
        with self.assertRaises(TargetError) as caught:
            wiki_adapters.wiki_source(self.id, 'wt-only.md', home=self.home)
        self.assertEqual(str(caught.exception), 'source_not_found')
        with self.assertRaises(TargetError) as caught:
            wiki_adapters.wiki_source(self.wt_id, 'private/secret.md', home=self.home)
        self.assertEqual(str(caught.exception), 'source_skipped')

    def test_collection_prefixed_card_rel_resolves_and_case_variants_are_denied(self):
        from memvane.ui import read_adapters
        collection = read_adapters.resolve_target(self.id, home=self.home)['wikiCollections'][0]
        view = wiki_adapters.wiki_card(self.id, f'{collection}/concepts/alpha.md', home=self.home)
        self.assertEqual(view['rel'], 'concepts/alpha.md')
        with self.assertRaises(TargetError) as caught:
            wiki_adapters.wiki_card(self.id, 'other-collection/concepts/alpha.md', home=self.home)
        self.assertEqual((str(caught.exception), caught.exception.status), ('card_not_found', 404))
        for denied_rel in ('.MemVane/settings.json', '.GIT/config'):
            with self.assertRaises(TargetError) as caught:
                wiki_adapters.wiki_source(self.id, denied_rel, home=self.home)
            self.assertEqual((str(caught.exception), caught.exception.status), ('source_denied', 403), denied_rel)
        source_rel = 'Private/secret.md'
        # A case-insensitive lookup reaches the source, which skipPaths then excludes.
        case_variant_exists = (self.project.root / source_rel).is_file()
        expected = ('source_skipped', 403) if case_variant_exists else ('source_not_found', 404)
        with self.assertRaises(TargetError) as caught:
            wiki_adapters.wiki_source(self.id, source_rel, home=self.home)
        self.assertEqual((str(caught.exception), caught.exception.status), expected)

    def test_wiki_list_counts_generated_summary_even_when_truncated(self):
        self.project.write_note('gamma-src.md', 'gamma source\n')
        before = self.list(status='generated')['generatedSummary']
        self.project.write_card(
            'concepts/gamma.md', title='Gamma', body='G\n', status='generated',
            sources=[self.project.root / 'gamma-src.md'],
        )
        (self.project.root / 'gamma-src.md').write_text('gamma changed\n', encoding='utf-8')
        listed = self.list(status='generated', limit=1)
        self.assertTrue(listed['truncated'])
        self.assertEqual(len(listed['cards']), 1)
        self.assertEqual(listed['generatedSummary']['total'], before['total'] + 1)
        self.assertEqual(listed['generatedSummary']['recompileEligible'], before['recompileEligible'] + 1)

    def _publish_generated_for_review(self, name: str, body: str | None = None):
        from memvane.wiki.card import api as wiki_card
        from memvane.wiki.verify import api as verify
        from memvane.wiki.workspace import api as workspace

        root = self.project.root.resolve()
        wiki = root / '.memvane/wiki'
        note = self.project.write_note(f'{name}-src.md', body if body is not None else f'{name} body\n')
        rev = self.project.revision(note)
        rev_lines = ''.join('  - ' + line + '\n' for line in wiki_card.dump_source_revisions([rev]))
        text = (
            f'---\ntitle: "{name.title()}"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
            'triggers:\n  - post_tool_source\nsourceRevisions:\n' + rev_lines + '---\n' + AUTO
        )
        image = text.encode('utf-8')
        target_path = f'.memvane/wiki/concepts/{name}.md'
        sources = [{k: rev[k] for k in ('kind', 'collection', 'path')}]
        job = {
            'ts': '2026-07-04T00:00:00Z', 'kind': 'review', 'targetPath': target_path,
            'expectedTargetHash': hashlib.sha256(image).hexdigest(),
            'sources': sources, 'sourceRevisions': [rev], 'authoritativeSources': sources,
            'sourceHash': 'abc123', 'engine': 'claude', 'trigger': 'post_tool_source',
        }
        manifest = {
            'action': 'created', 'targetPath': target_path, 'sourceHash': 'abc123',
            'status': 'generated', 'engine': 'claude',
        }
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            ok = verify.publish_first_card(root, wiki, job, image, review=True, manifest=manifest)
        self.assertTrue(ok)
        return note, rev

    def test_generated_summary_aligns_halted_requeue_exhausted_and_legacy_unverified_records(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify
        from tests.support.engines_fake import FakeEngines
        from tests.support.settings_fake import expanded

        root = self.project.root.resolve()
        cfg = expanded(self.project, compile={'semanticDedup': {'enabled': False}})

        self._publish_generated_for_review('halted')
        dead_pid = 999_992
        with mock.patch.dict(os.environ, {'QMD_FORCE_DEAD_PIDS': str(dead_pid)}):
            for attempt in range(4):
                with pipeline.open_pipeline(root) as store:
                    store.recover_dead_claims('verify')
                    store.claim_verify_batch(dead_pid, f'tok-{attempt}', budget=5)
            FakeEngines({'verify': {'verdict': 'pass', 'claims': [{'claim': 'c', 'supported': True, 'quote': 'q'}],
                                    'reasons': []}}).install(self)
            verify.run(root, cfg, cfg['compile'])

        view = self.list(status='generated')
        summary = view['generatedSummary']
        self.assertEqual(summary['haltedJobs'], 1)
        self.assertEqual(summary['reverifyEligible'], 0)
        self.assertEqual(summary['awaitingQueue'], 0)
        self.assertEqual(view['pipelineStatus']['verifyDropped'], 1)
        halted_card = next(c for c in view['cards'] if c['rel'] == 'concepts/halted.md')
        self.assertEqual((halted_card['verifyJobState'], halted_card['verifyJobReason']),
                         ('dropped', 'requeue_exhausted'))

        # The settled reason keeps the card in the same bucket, also after the job row expires.
        from memvane.wiki.pipeline.types import DAY_NS

        for expired in (False, True):
            if expired:
                with pipeline.open_pipeline(root) as store:
                    store.prune_terminal(time.time_ns() + 31 * DAY_NS)
            self.assertEqual(verify.reconcile_unreviewed(root, cfg)['queued'], 0)
            view = self.list(status='generated')
            self.assertEqual((view['generatedSummary']['haltedJobs'], view['generatedSummary']['reverifyEligible']),
                             (1, 0))
            card = next(c for c in view['cards'] if c['rel'] == 'concepts/halted.md')
            self.assertEqual(card['verifyResult'], 'review_no_unreturned_entry')

    def test_wiki_list_separates_completed_retirement_receipts_from_archive_only_copies(self):
        import json
        from memvane.wiki.card import api as wiki_card
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.workspace import api as workspace

        root = self.project.root.resolve()
        wiki = root / '.memvane/wiki'
        # 1. Real completed retirement (writes durable receipt in pipeline_meta).
        retire_note = self.project.write_note('retire-done.md', 'done source\n')
        rev_lines = ''.join('  - ' + line + '\n'
                            for line in wiki_card.dump_source_revisions([self.project.revision(retire_note)]))
        retire_text = (
            '---\ntitle: "Retire Done"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
            'triggers:\n  - post_tool_source\nsourceRevisions:\n' + rev_lines + '---\n' + AUTO
        )
        retire_card_path = self.project.publish_card_text('concepts/retire-done.md', retire_text)
        self.project.commit('add retire-done')
        retire_note.unlink()
        self.project.commit('delete retire-done')
        bound = workspace.selected(root)
        outcome = lifecycle.retire_card(
            root, wiki, bound, retire_card_path, retire_card_path.read_text(encoding='utf-8'),
            'lifecycle:unverifiable_card', strict_ownership=True,
        )
        self.assertEqual(outcome, 'retired')
        self.assertFalse(retire_card_path.exists())

        # 2. Archive-only copy where active card still exists (no receipt, no retired event).
        active_card = wiki / 'concepts/alpha.md'
        active_text = active_card.read_text(encoding='utf-8')
        self.assertTrue(wiki_card.archive_card(root, active_card, active_text, 'archive-only-race'))

        # 3. Receiptless legacy v1.1.12 archive copy (active card absent, no receipt) stays preserved as unconfirmed.
        legacy_dir = root / '.memvane/compile/retired-wiki'
        legacy_rel = '.memvane/wiki/concepts/legacy-retired.md'
        legacy_body = '# legacy retired card\n'
        legacy_proof = 'legacy-source-deleted'
        legacy_digest = hashlib.sha256((legacy_rel + '\0' + legacy_proof + '\0' + legacy_body).encode()).hexdigest()
        (legacy_dir / f'{legacy_digest}.md').write_text(legacy_body, encoding='utf-8')
        (legacy_dir / f'{legacy_digest}.json').write_text(
            json.dumps({'path': legacy_rel, 'proofHash': legacy_proof}, sort_keys=True), encoding='utf-8')

        before = tree_digest(root / '.memvane')
        view = self.list()
        self.assertEqual(tree_digest(root / '.memvane'), before)
        self.assertEqual(view['retiredCount'], 1)
        self.assertEqual(view['retiredArchiveCount'], 3)
        self.assertEqual(view['retiredUnconfirmedCount'], 2)
        self.assertEqual(view['pipelineStatus']['retiredCount'], 1)
        self.assertEqual(view['pipelineStatus']['retiredArchiveCount'], 3)
        self.assertEqual(view['pipelineStatus']['retiredUnconfirmedCount'], 2)

    def test_wiki_list_and_detail_report_publish_held_distinct_from_mismatch(self):
        from memvane.wiki.engines import api as engines_api
        from memvane.wiki.verify import api as verify
        from tests.support.settings_fake import expanded

        root = self.project.root.resolve()
        wiki = root / '.memvane/wiki'
        cfg = expanded(self.project, compile={'semanticDedup': {'enabled': False}})

        held_note, _ = self._publish_generated_for_review('held', 'Original A content.\n')

        def mutate_source_during_verify(*_args, **_kwargs):
            held_note.write_text('Changed B content during verify.\n', encoding='utf-8')
            return ({'verdict': 'pass', 'claims': [{'claim': 'c', 'supported': True, 'quote': 'Original A'}],
                     'reasons': []}, None, 0)

        with mock.patch.object(engines_api, 'run_extractor', side_effect=mutate_source_during_verify):
            verify.run(root, cfg, cfg['compile'])

        # Second card: real ledger mismatch control (verdict=pass, result=verified while file stays generated).
        self._publish_generated_for_review('mismatch', 'Mismatch control source.\n')
        mismatch_path = wiki / 'concepts/mismatch.md'
        generated_bytes = mismatch_path.read_bytes()
        pass_ans = ({'verdict': 'pass',
                     'claims': [{'claim': 'c', 'supported': True, 'quote': 'Mismatch control source.'}],
                     'reasons': []}, None, 0)
        with mock.patch.object(engines_api, 'run_extractor', return_value=pass_ans):
            verify.run(root, cfg, cfg['compile'])
        self.assertIn('status: verified', mismatch_path.read_text(encoding='utf-8'))
        mismatch_path.write_bytes(generated_bytes)

        view = self.list(status='generated')
        summary = view['generatedSummary']
        self.assertEqual(summary['publishHeld'], 1)
        self.assertEqual(summary['verdictPassedMismatch'], 1)
        by_rel = {c['rel']: c for c in view['cards']}
        self.assertEqual((by_rel['concepts/held.md']['verifyVerdict'], by_rel['concepts/held.md']['verifyResult']),
                         ('pass', 'publish_held'))
        self.assertEqual((by_rel['concepts/mismatch.md']['verifyVerdict'],
                          by_rel['concepts/mismatch.md']['verifyResult']),
                         ('pass', 'verified'))
        detail = wiki_adapters.wiki_card(self.id, 'concepts/held.md', home=self.home)
        self.assertEqual((detail['verifyOutcome']['verdict'], detail['verifyOutcome']['result']),
                         ('pass', 'publish_held'))
        mismatch_detail = wiki_adapters.wiki_card(self.id, 'concepts/mismatch.md', home=self.home)
        self.assertEqual((mismatch_detail['verifyOutcome']['verdict'], mismatch_detail['verifyOutcome']['result']),
                         ('pass', 'verified'))

    def test_wiki_list_excludes_unconfirmed_dir_fsync_retirement_until_recovered(self):
        from memvane.wiki.card import api as wiki_card
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.workspace import api as workspace

        root = self.project.root.resolve()
        wiki = root / '.memvane/wiki'
        note = self.project.write_note('retire-fsync.md', 'fsync source\n')
        rev_lines = ''.join('  - ' + line + '\n'
                            for line in wiki_card.dump_source_revisions([self.project.revision(note)]))
        text = (
            '---\ntitle: "Retire Fsync"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
            'triggers:\n  - post_tool_source\nsourceRevisions:\n' + rev_lines + '---\n' + AUTO
        )
        card_path = self.project.publish_card_text('concepts/retire-fsync.md', text)
        self.project.commit('add retire-fsync')
        note.unlink()
        self.project.commit('delete retire-fsync')
        bound = workspace.selected(root)
        parent_ino = card_path.parent.stat().st_ino
        real_fsync = os.fsync

        def fail_parent_fsync(fd):
            if os.fstat(fd).st_ino == parent_ino:
                raise OSError('dir fsync EIO')
            return real_fsync(fd)

        with mock.patch.object(os, 'fsync', side_effect=fail_parent_fsync):
            outcome = lifecycle.retire_card(
                root, wiki, bound, card_path, card_path.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
            )
        self.assertEqual(outcome, 'retired_unconfirmed')
        before = self.list()
        self.assertEqual((before['retiredCount'], before['retiredArchiveCount'], before['retiredUnconfirmedCount']),
                         (0, 1, 1))
        self.assertEqual((before['pipelineStatus']['retiredCount'],
                          before['pipelineStatus']['retiredArchiveCount'],
                          before['pipelineStatus']['retiredUnconfirmedCount']), (0, 1, 1))

        # Ledger read outage while unconfirmed must NOT promote the archive copy to retiredCount=1.
        import sqlite3
        with mock.patch.object(pipeline, 'open_pipeline',
                               side_effect=sqlite3.OperationalError('database is locked')):
            during_err = self.list()
        self.assertEqual((during_err['retiredCount'], during_err['retiredArchiveCount'],
                          during_err['retiredUnconfirmedCount']), (0, 1, 1))
        self.assertEqual((during_err['pipelineStatus']['retiredCount'],
                          during_err['pipelineStatus']['retiredUnconfirmedCount']), (0, 1))

        receipts_key = 'retirement.receipts.v1'
        with pipeline.open_pipeline(root) as store:
            saved_receipts = store.meta_get(receipts_key)
            store.meta_set(receipts_key, 'not-json')
        try:
            during_corrupt = self.list()
            self.assertEqual((during_corrupt['retiredCount'], during_corrupt['retiredArchiveCount'],
                              during_corrupt['retiredUnconfirmedCount']), (0, 1, 1))
        finally:
            with pipeline.open_pipeline(root) as store:
                store.meta_set(receipts_key, saved_receipts or '{}')

        lifecycle.run_pass(root)
        after = self.list()
        self.assertEqual((after['retiredCount'], after['retiredArchiveCount'], after['retiredUnconfirmedCount']),
                         (1, 1, 0))
        self.assertEqual((after['pipelineStatus']['retiredCount'],
                          after['pipelineStatus']['retiredUnconfirmedCount']), (1, 0))

        # Receiptless legacy archive pair (active card absent, no receipt) stays preserved as unconfirmed.
        legacy_note = self.project.write_note('retire-legacy.md', 'legacy source\n')
        legacy_revs = ''.join('  - ' + line + '\n'
                              for line in wiki_card.dump_source_revisions([self.project.revision(legacy_note)]))
        legacy_text = (
            '---\ntitle: "Legacy Retire"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
            'triggers:\n  - post_tool_source\nsourceRevisions:\n' + legacy_revs + '---\n' + AUTO
        )
        legacy_card = self.project.publish_card_text('concepts/retire-legacy.md', legacy_text)
        self.assertTrue(wiki_card.archive_card(root, legacy_card, legacy_text, 'legacy-ui-proof'))
        legacy_card.unlink()
        with_legacy = self.list()
        self.assertEqual((with_legacy['retiredCount'], with_legacy['retiredArchiveCount'],
                          with_legacy['retiredUnconfirmedCount']), (1, 2, 1))

        # Interleaved wiki_list during an in-flight detach (live card absent, then rolled back) never overcounts.
        race_note = self.project.write_note('retire-race.md', 'race source\n')
        race_revs = ''.join('  - ' + line + '\n'
                            for line in wiki_card.dump_source_revisions([self.project.revision(race_note)]))
        race_text = (
            '---\ntitle: "Retire Race"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
            'triggers:\n  - post_tool_source\nsourceRevisions:\n' + race_revs + '---\n' + AUTO
        )
        race_card = self.project.publish_card_text('concepts/retire-race.md', race_text)
        self.project.commit('add retire-race')
        race_note.unlink()
        self.project.commit('delete retire-race')
        in_flight = []

        def check_list_mid_detach(stage):
            if stage == 'post_detach':
                if race_card.exists():
                    return None
                self.assertFalse(race_card.exists())
                snap = self.list()
                in_flight.append((snap['retiredCount'], snap['retiredArchiveCount'], snap['retiredUnconfirmedCount']))
                return 'source_reappeared'
            return None

        rb_out = lifecycle.retire_card(
            root, wiki, bound, race_card, race_card.read_text(encoding='utf-8'),
            'lifecycle:unverifiable_card', strict_ownership=True,
            verify_before_detach=check_list_mid_detach,
        )
        self.assertEqual(rb_out, 'source_reappeared')
        self.assertTrue(race_card.exists())
        self.assertEqual(in_flight, [(1, 3, 2)])
        after_rb = self.list()
        self.assertEqual((after_rb['retiredCount'], after_rb['retiredArchiveCount'],
                          after_rb['retiredUnconfirmedCount']), (1, 3, 2))

    def test_retired_cards_count_ignores_symlinks_and_orphans_until_real_retirement(self):
        import json
        from memvane.wiki.card import api as wiki_card
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.workspace import api as workspace

        root = self.project.root.resolve()
        wiki = root / '.memvane/wiki'
        retired = root / '.memvane/compile/retired-wiki'
        retired.mkdir(mode=0o700, parents=True, exist_ok=True)
        retired.chmod(0o700)
        (retired / 'old-card.md').write_text('# archived\n', encoding='utf-8')
        outside = self.tmp / 'outside-retired.md'
        outside.write_text('# outside\n', encoding='utf-8')
        os.symlink(outside, retired / 'symlink.md')
        self.assertEqual(wiki_adapters._retired_cards_count(str(root)), 0)
        self.assertEqual(wiki_adapters._retirement_counts(str(root)),
                         {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1})

        rel = '.memvane/wiki/concepts/legacy-gone.md'
        body = '# legacy retired\n'
        proof = 'legacy-proof'
        digest = hashlib.sha256((rel + '\0' + proof + '\0' + body).encode()).hexdigest()
        (retired / f'{digest}.md').write_text(body, encoding='utf-8')
        (retired / f'{digest}.json').write_text(
            json.dumps({'path': rel, 'proofHash': proof}, sort_keys=True), encoding='utf-8')
        self.assertEqual(wiki_adapters._retired_cards_count(str(root)), 0)
        self.assertEqual(wiki_adapters._retirement_counts(str(root)),
                         {'retiredCount': 0, 'retiredArchiveCount': 2, 'retiredUnconfirmedCount': 2})

        note = self.project.write_note('retire-confirmed.md', 'confirmed source\n')
        rev_lines = ''.join('  - ' + line + '\n'
                            for line in wiki_card.dump_source_revisions([self.project.revision(note)]))
        text = (
            '---\ntitle: "Retire Confirmed"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
            'triggers:\n  - post_tool_source\nsourceRevisions:\n' + rev_lines + '---\n' + AUTO
        )
        card = self.project.publish_card_text('concepts/retire-confirmed.md', text)
        self.project.commit('add retire-confirmed')
        note.unlink()
        self.project.commit('delete retire-confirmed')
        outcome = lifecycle.retire_card(
            root, wiki, workspace.selected(root), card, card.read_text(encoding='utf-8'),
            'lifecycle:unverifiable_card', strict_ownership=True,
        )
        self.assertEqual(outcome, 'retired')
        self.assertEqual(wiki_adapters._retired_cards_count(str(root)), 1)
        self.assertEqual(wiki_adapters._retirement_counts(str(root)),
                         {'retiredCount': 1, 'retiredArchiveCount': 3, 'retiredUnconfirmedCount': 2})
