"""Real card publication, queue rows and resolution with a fixture judge."""
from __future__ import annotations

import os
from unittest import mock

from memvane.wiki.card.types import AUTO_START_TEMPLATE
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.project import make_project


class AutomaticDedup(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root
        self.wiki = self.project.wiki
        self.wiki.mkdir(exist_ok=True)
        self.keeper = self.wiki / 'handwritten.md'
        self.keeper.write_text('---\ntitle: Handwritten\n---\n\nHuman notes.\n', encoding='utf-8')
        self.loser = self.project.publish_card_text('generated.md',
            '---\ntitle: Generated\ncreatedBy: memvane\nstatus: generated\n'
            'triggers:\n  - post_sync_source\nsources:\n  - {kind: file, path: docs/a.md}\n---\n\n'
            + AUTO_START_TEMPLATE.format(source_hash='a' * 64) + '\nExtra fact: port 3939.\n<!-- qmd:auto:end -->\n')
        state = self.home / 'state'
        state.mkdir(mode=0o700)
        self.bound = ({'collections': [{'role': 'wiki', 'sourceRoot': str(self.wiki)}],
                       'journalPath': str(state / 'journal.sqlite'), 'installId': 'a' * 32,
                       'recallSettings': {'skipPaths': []}}, {})
        pipeline.queue_dedup_pairs(self.root, [
            {'pageA': 'handwritten.md', 'pageB': 'generated.md', 'score': 0.97}])

    def review(self, verdict, **kwargs):
        from memvane.wiki.dedup import wiki_dedup_review
        with mock.patch.object(workspace, 'selected', return_value=self.bound), \
                mock.patch.object(workspace, 'recheck'), mock.patch.object(workspace, 'request_sync'), \
                mock.patch.object(wiki_dedup_review.judge, 'is_available', return_value=True), \
                mock.patch.object(wiki_dedup_review.judge, 'judge_pair', side_effect=verdict) as call:
            self.retry_delay = wiki_dedup_review.run(str(self.root), **kwargs)
        return call

    @staticmethod
    def duplicate(*args):
        return 'duplicate', {'outcome': 'ok'}

    def test_keeps_human_card_and_folds_generated_content_before_deletion(self):
        self.assertEqual(self.review(self.duplicate).call_count, 1)
        self.assertFalse(self.loser.exists())
        content = self.keeper.read_text(encoding='utf-8')
        self.assertIn('Human notes.', content)
        self.assertIn('Extra fact: port 3939.', content)
        self.assertIn('docs/a.md', content)
        self.assertIn('Generated', content)
        self.assertTrue(list((self.root / '.memvane/compile/dedup-recovery').glob('*.json')))
        self.assertEqual(pipeline.dedup_queue(self.root), [])

    @mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': ''})
    def test_automatic_review_uses_the_dedup_cli_only(self):
        engines.set_extractor_cli('codex', home=self.home)
        engines.set_extractor_cli('hermes', phase='semanticDedup', home=self.home)
        call = self.review(lambda *args: (None, {'outcome': 'unavailable', 'reason': 'cli_absent'}))
        self.assertEqual([invocation.args[-1] for invocation in call.call_args_list], ['hermes'])
        self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)

    @mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': ''})
    def test_background_review_inherits_the_legacy_cli_until_a_phase_is_selected(self):
        def unavailable(*_args):
            return None, {'outcome': 'unavailable', 'reason': 'cli_absent'}

        engines.set_extractor_cli('claude', home=self.home)
        self.assertEqual([call.args[-1] for call in self.review(unavailable).call_args_list], ['claude'])
        engines.set_extractor_cli('host', phase='semanticDedup', home=self.home)
        self.assertEqual([call.args[-1] for call in self.review(unavailable).call_args_list],
                         ['codex', 'claude', 'hermes'])

    def test_preserves_a_card_edited_during_judgment(self):
        def edited(*args):
            self.loser.write_text(self.loser.read_text(encoding='utf-8') + '\nHuman edit.\n', encoding='utf-8')
            return self.duplicate()

        self.review(edited)
        self.assertIn('Human edit.', self.loser.read_text(encoding='utf-8'))
        self.assertNotIn('Extra fact', self.keeper.read_text(encoding='utf-8'))
        self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)


    def test_discovers_unpublished_human_cards_without_a_vector(self):
        from memvane.wiki.compile import api as compile_api
        row = pipeline.dedup_queue(self.root)[0]
        pipeline.finish_dedup_pair(self.root, row['pairKey'])
        self.keeper.write_text('The database retry window is ten minutes.\n', encoding='utf-8')
        other = self.wiki / 'also-human.md'
        other.write_text('The database retry window is ten minutes.\n', encoding='utf-8')
        call = self.review(self.duplicate, local_pairs=compile_api.local_duplicate_pairs)
        self.assertEqual(call.call_count, 1)
        self.assertTrue(self.keeper.exists())
        self.assertTrue(other.exists())
        self.assertEqual(pipeline.dedup_queue(self.root), [])

    def test_preserves_pair_if_keeper_publication_fails(self):
        with mock.patch.object(pipeline, 'publish_card', side_effect=OSError('write failed')):
            self.review(self.duplicate)
        self.assertTrue(self.loser.exists())
        self.assertNotIn('Extra fact', self.keeper.read_text(encoding='utf-8'))
        self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)

    def test_timeout_preserves_the_queued_pair(self):
        self.review(lambda *args: (None, {'outcome': 'transient', 'reason': 'timeout'}))
        self.assertTrue(self.loser.exists())
        self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)

    def test_next_pass_finishes_pairs_beyond_the_default_budget(self):
        for number in range(8):
            rel_a, rel_b = f'a-{number}.md', f'b-{number}.md'
            for rel in (rel_a, rel_b):
                (self.wiki / rel).write_text('Matching handwritten note.\n', encoding='utf-8')
            pipeline.queue_dedup_pairs(self.root, [{'pageA': rel_a, 'pageB': rel_b, 'score': 1.0}])
        self.assertEqual(self.review(self.duplicate).call_count, 8)
        self.assertEqual(self.retry_delay, 30)
        self.assertEqual(len(pipeline.dedup_queue(self.root)), 1)
        self.assertEqual(self.review(self.duplicate).call_count, 1)
        self.assertEqual(self.retry_delay, 0)
        self.assertEqual(pipeline.dedup_queue(self.root), [])

    def test_a_persistent_alias_collision_settles_without_rebilling(self):
        (self.wiki / 'third.md').write_text('---\ntitle: Generated\n---\nThird card.\n', encoding='utf-8')
        self.assertEqual(self.review(self.duplicate).call_count, 1)
        self.assertTrue(self.keeper.exists())
        self.assertTrue(self.loser.exists())
        self.assertEqual(pipeline.dedup_queue(self.root), [])
        self.assertEqual(self.review(self.duplicate).call_count, 0)

    def test_verified_legacy_body_without_digest_is_preserved(self):
        from memvane.wiki.card import api as card
        row = pipeline.dedup_queue(self.root)[0]
        pipeline.finish_dedup_pair(self.root, row['pairKey'])
        source = self.project.write_note('legacy.md', 'Extra fact: port 3939.\n')
        revisions = card.dump_source_revisions([self.project.revision(source)])
        text = self.loser.read_text(encoding='utf-8').replace(
            'status: generated\n', 'status: verified\nsourceRevisions:\n  - ' + revisions[0] + '\n')
        older = self.project.publish_card_text('legacy-verified.md', text)
        pipeline.queue_dedup_pairs(self.root, [
            {'pageA': 'handwritten.md', 'pageB': older.name, 'score': 0.97}])
        self.assertEqual(self.review(self.duplicate).call_count, 1)
        self.assertTrue(older.exists())
        self.assertEqual(pipeline.dedup_queue(self.root), [])


    def test_same_body_in_a_foreign_keeper_does_not_replace_a_verified_card(self):
        from memvane.wiki.card import api as card
        row = pipeline.dedup_queue(self.root)[0]
        pipeline.finish_dedup_pair(self.root, row['pairKey'])
        source = self.project.write_note('verified.md', 'Extra fact: port 3939.\n')
        revisions = card.dump_source_revisions([self.project.revision(source)])
        verified = self.loser.read_text(encoding='utf-8').replace(
            'status: generated\n', 'status: verified\nsourceRevisions:\n  - ' + revisions[0] + '\n')
        trusted = self.project.publish_card_text('trusted.md', verified)
        foreign = verified.replace('createdBy: memvane\n', '').replace('title: Generated', 'title: Handwritten')
        self.keeper.write_text(foreign, encoding='utf-8')
        pipeline.queue_dedup_pairs(self.root, [
            {'pageA': self.keeper.name, 'pageB': trusted.name, 'score': 0.99}])
        self.assertEqual(self.review(self.duplicate).call_count, 1)
        self.assertTrue(trusted.exists())
        self.assertEqual(self.keeper.read_text(encoding='utf-8'), foreign)
        self.assertEqual(pipeline.dedup_queue(self.root), [])
