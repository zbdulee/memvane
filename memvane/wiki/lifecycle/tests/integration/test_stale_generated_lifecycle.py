"""`status: generated` cards whose source changed or vanished (stale generated cards).

Every card is written by the product's publish writer (`publish_card`, which
records the card image), and every history is a real git repository.

State table (one row per combination; the cell is the test that asserts it).
`paid` counts compile worker runs the row can cause; none of the rows loops.

| card (generated, plugin-owned) | source                               | lifecycle action                       | paid        | test |
|--------------------------------|--------------------------------------|----------------------------------------|-------------|------|
| recorded sha                   | bytes changed                        | enqueue `updated`, record cooldown     | 1 per 7 d   | test_changed_source_is_enqueued_once_per_cooldown |
| recorded sha                   | changed, same revision already queued| record cooldown, no second row         | 1 per 7 d   | test_already_queued_revision_still_starts_the_cooldown |
| recorded sha                   | changed, cooldown expired            | enqueue again                          | 1           | test_changed_source_is_enqueued_once_per_cooldown |
| recorded sha                   | changed, new bytes during cooldown   | enqueue (a new sha is a new revision)  | 1           | test_changed_source_is_enqueued_once_per_cooldown |
| recorded sha                   | changed, enqueue cap hit             | enqueue what fits, cursor stays before the first deferred card | 0 for deferred | test_cap_deferred_card_is_retried_next_run |
| recorded sha                   | changed, skipPaths policy unreadable at enqueue | nothing queued, no cooldown   | 0           | test_an_unreadable_policy_at_enqueue_starts_no_cooldown |
| recorded sha                   | changed, cap 0 (nothing queued)      | cursor advances, no stall              | 0           | test_a_cap_that_queues_nothing_does_not_stall_the_cursor |
| recorded sha                   | deleted, deletion in HEAD lineage    | retire to `retired-wiki/`              | 0           | test_deleted_source_in_head_lineage_retires_to_archive |
| recorded sha                   | deleted, source on unmerged branch   | HELD (`source_on_other_branch`)        | 0           | test_deleted_source_only_on_an_unmerged_branch_is_held |
| recorded sha, human edited     | deleted, deletion in HEAD lineage    | HELD (`card_image_unproved`)           | 0           | test_human_edited_generated_card_is_not_retired |
| `createdBy` human              | deleted or changed                   | outside the lifecycle                  | 0           | test_human_card_is_outside_the_lifecycle |
"""
import json
from unittest.mock import patch

from memvane.wiki.intake import api as wiki_compile_enqueue
from memvane.wiki.lifecycle import wiki_lifecycle as lifecycle, wiki_retire_guards
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.git_policy import GitPolicy
from tests.support.project import make_project
from tests.support.queue_files import pending_text, replace_queue
from tests.support.settings_fake import expanded, use_config

BODY = '<!-- qmd:auto:start id="main" sourceHash="a" -->\nfact\n<!-- qmd:auto:end -->\n'


class StaleGeneratedLifecycle(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home)
        self.root = self.project.root
        self.project.git('add', '--', '.memvane/settings.json')
        self.project.git('commit', '-qm', 'initial')
        use_config(self, self.project, expanded(self.project))
        env = patch.dict('os.environ', {
            'QMD_SYNC_STATE_DIR': str(self.home / 'state'),
            'QMD_WIKI_LIFECYCLE_LOG': str(self.home / 'lifecycle.log'),
            'QMD_SOURCE_SCAN_MAX': '', 'QMD_SYNC_COMPILE_MAX': '', 'QMD_ENGINE': 'claude'})
        env.start()
        self.addCleanup(env.stop)

    # -- fixtures ----------------------------------------------------------------
    def commit(self, message, *paths):
        self.project.git('add', '--', *paths)
        self.project.git('commit', '-qm', message)

    def source(self, name, text):
        return self.project.write_note('docs/' + name, text)

    def card(self, name, source, created_by='qmd-auto-context'):
        """A generated card whose recorded revision is the source's current bytes."""
        return self.project.publish_card('concepts/' + name, title='Card ' + name, body=BODY,
                                         sources=(source,), status='generated',
                                         created_by=created_by)

    def bound(self):
        return ({'projectRoot': str(self.root), 'installId': 'a' * 32,
                 'scopeId': 'b' * 32, 'storeIncarnation': 'c' * 32,
                 'recallSettings': {'skipPaths': []},
                 'collectionRoots': {self.project.raw_name: str(self.root),
                                     self.project.wiki_name: str(self.project.wiki)},
                 'collections': [{'name': self.project.raw_name, 'role': 'raw', 'sourceRoot': str(self.root)},
                                 {'name': self.project.wiki_name, 'role': 'wiki',
                                  'sourceRoot': str(self.project.wiki)}]}, {})

    def run_selected(self):
        with patch.object(workspace, 'selected', return_value=self.bound()), \
             patch.object(workspace, 'recheck'), \
             patch.object(workspace, 'request_sync', return_value=True), \
             patch.object(workspace, 'request_compile'):
            return lifecycle.run(str(self.root))

    def queue_path(self):
        return self.root / '.memvane/compile/source-queue.jsonl'

    def queued_paths(self):
        rows = [json.loads(line) for line in pending_text(self.queue_path()).splitlines() if line.strip()]
        return sorted(row['source']['path'] for row in rows)

    def drain_queue(self):
        replace_queue(self.queue_path(), [])

    def archives(self):
        return sorted((self.root / '.memvane').rglob('retired-wiki/*.md'))

    def state_file(self):
        (path,) = sorted((self.home / 'state').glob('*-wiki-lifecycle.json'))
        return path

    def age_refresh_state(self, seconds):
        path = self.state_file()
        state = json.loads(path.read_text(encoding='utf-8'))
        for row in state['refreshed'].values():
            row['ts'] -= seconds
        path.write_text(json.dumps(state), encoding='utf-8')

    def cursor(self):
        return json.loads(self.state_file().read_text(encoding='utf-8'))['cursor']

    # -- changed source ----------------------------------------------------------
    def test_changed_source_is_enqueued_once_per_cooldown(self):
        source = self.source('a.md', 'first\n')
        card = self.card('a.md', source)
        source.write_text('second edit\n', encoding='utf-8')
        first = self.run_selected()
        self.assertEqual((first['enqueued'], self.queued_paths()), (1, ['docs/a.md']))
        self.assertTrue(card.exists())
        # The worker drained the row but the card still records the old hash.
        self.drain_queue()
        self.assertEqual((self.run_selected()['enqueued'], self.queued_paths()), (0, []))
        # New bytes are a new revision: the cooldown is per source hash.
        source.write_text('third edit\n', encoding='utf-8')
        self.assertEqual(self.run_selected()['enqueued'], 1)
        self.drain_queue()
        # The same hash is tried again only after the 7-day cooldown.
        self.age_refresh_state(lifecycle.REFRESH_RETRY_SECONDS - 60)
        self.assertEqual(self.run_selected()['enqueued'], 0)
        self.age_refresh_state(120)
        self.assertEqual(self.run_selected()['enqueued'], 1)
        self.assertTrue(card.exists())

    def test_already_queued_revision_still_starts_the_cooldown(self):
        source = self.source('a.md', 'first\n')
        card = self.card('a.md', source)
        source.write_text('second edit\n', encoding='utf-8')
        revision = self.project.revision(source)
        changed = {}
        wiki_retire_guards.add_change(changed, self.root, revision, revision['sha256'], 'updated')
        # An edit hook or sync queued this exact revision before the lifecycle run.
        with patch.object(workspace, 'selected', return_value=self.bound()), \
             patch.object(workspace, 'request_compile'):
            outcome = wiki_compile_enqueue.enqueue_changed_sources(
                str(self.root), lifecycle.regeneration_config(expanded(self.project)), changed,
                session_start=True)
        self.assertEqual(outcome['queued'], 1)
        first = self.run_selected()
        self.assertEqual((first['enqueued'], self.queued_paths()), (0, ['docs/a.md']))
        # The worker finished the row; the card is still stale (rejected or unchanged output).
        self.drain_queue()
        second = self.run_selected()
        self.assertEqual((second['enqueued'], self.queued_paths()), (0, []))
        self.assertTrue(card.exists())

    def test_an_unreadable_policy_at_enqueue_starts_no_cooldown(self):
        from memvane.wiki.intake import wiki_compile_enqueue as enqueue

        source = self.source('a.md', 'first\n')
        card = self.card('a.md', source)
        source.write_text('second edit\n', encoding='utf-8')
        bound = self.bound()
        bound[0]['recallSettings']['skipPaths'] = ['/docs/private/']
        policy = GitPolicy(self)
        with patch.object(self, 'bound', return_value=bound):
            with policy.during(enqueue, 'compile_candidates'):
                held = self.run_selected()
            self.assertEqual((held['judged'], held['enqueued'], self.queued_paths()), (1, 0, []))
            self.assertEqual(json.loads(self.state_file().read_text(encoding='utf-8'))['refreshed'], {})
            self.assertEqual((self.run_selected()['enqueued'], self.queued_paths()), (1, ['docs/a.md']))
        self.assertTrue(card.exists())

    def stale_cards(self, count):
        cards = []
        for index in range(count):
            source = self.source('s%d.md' % index, 'first %d\n' % index)
            cards.append(self.card('s%d.md' % index, source))
            source.write_text('second %d\n' % index, encoding='utf-8')
        return cards

    def test_cap_deferred_card_is_retried_next_run(self):
        self.stale_cards(4)
        with patch.dict('os.environ', {'QMD_SOURCE_SCAN_MAX': '2', 'QMD_SYNC_COMPILE_MAX': '1'}):
            first = self.run_selected()
            self.assertEqual((first['enqueued'], first['deferred'], self.queued_paths()),
                             (1, 1, ['docs/s0.md']))
            # The deferred card is the next one judged, not one rotation away.
            self.assertEqual(self.cursor(), 'concepts/s0.md')
            self.drain_queue()
            second = self.run_selected()
            self.assertEqual((second['enqueued'], self.queued_paths()), (1, ['docs/s1.md']))
            self.drain_queue()
            third = self.run_selected()
            self.assertEqual((third['enqueued'], self.queued_paths()), (1, ['docs/s2.md']))

    def test_a_cap_that_queues_nothing_does_not_stall_the_cursor(self):
        self.stale_cards(4)
        with patch.dict('os.environ', {'QMD_SOURCE_SCAN_MAX': '2', 'QMD_SYNC_COMPILE_MAX': '0'}):
            first = self.run_selected()
            self.assertEqual((first['enqueued'], self.queued_paths()), (0, []))
            self.assertEqual(self.cursor(), 'concepts/s1.md')

    # -- deleted source ----------------------------------------------------------
    def test_deleted_source_in_head_lineage_retires_to_archive(self):
        source = self.source('gone.md', 'source before deletion\n')
        card = self.card('gone.md', source)
        before = card.read_bytes()
        self.commit('source and card', 'docs/gone.md', '.memvane/wiki/concepts/gone.md')
        self.project.git('rm', '-q', '--', 'docs/gone.md')
        self.project.git('commit', '-qm', 'delete source')
        result = self.run_selected()
        self.assertFalse(card.exists())
        self.assertEqual((result['retired'], result['held']), (1, 0))
        self.assertEqual([path.read_bytes() for path in self.archives()], [before])

    def test_deleted_source_only_on_an_unmerged_branch_is_held(self):
        self.project.git('checkout', '-qb', 'feature')
        source = self.source('only-feature.md', 'feature-only source\n')
        self.commit('feature source', 'docs/only-feature.md')
        card = self.card('only-feature.md', source)
        self.project.git('checkout', '-q', 'main')
        self.assertFalse(source.exists())
        result = self.run_selected()
        self.assertTrue(card.exists())
        self.assertEqual((result['retired'], result['held'], self.archives()), (0, 1, []))
        self.assertIn('source_on_other_branch', (self.home / 'lifecycle.log').read_text(encoding='utf-8'))
        # A second run holds again without retiring or queueing anything.
        again = self.run_selected()
        self.assertEqual((again['retired'], again['held'], again['enqueued']), (0, 1, 0))
        self.assertEqual(self.queued_paths(), [])

    # -- human protection --------------------------------------------------------
    def test_human_edited_generated_card_is_not_retired(self):
        source = self.source('gone.md', 'source before deletion\n')
        card = self.card('gone.md', source)
        self.commit('source and card', 'docs/gone.md', '.memvane/wiki/concepts/gone.md')
        self.project.git('rm', '-q', '--', 'docs/gone.md')
        self.project.git('commit', '-qm', 'delete source')
        edited = card.read_text(encoding='utf-8') + '\nA person added this note.\n'
        card.write_text(edited, encoding='utf-8')
        result = self.run_selected()
        self.assertEqual(card.read_text(encoding='utf-8'), edited)
        self.assertEqual((result['retired'], result['held'], self.archives()), (0, 1, []))

    def test_human_card_is_outside_the_lifecycle(self):
        gone = self.source('gone.md', 'gone\n')
        human_gone = self.card('human-gone.md', gone, created_by='human')
        changed = self.source('changed.md', 'first\n')
        human_changed = self.card('human-changed.md', changed, created_by='human')
        self.commit('sources and cards', 'docs/gone.md', 'docs/changed.md',
                    '.memvane/wiki/concepts/human-gone.md', '.memvane/wiki/concepts/human-changed.md')
        self.project.git('rm', '-q', '--', 'docs/gone.md')
        self.project.git('commit', '-qm', 'delete source')
        changed.write_text('second\n', encoding='utf-8')
        result = self.run_selected()
        self.assertTrue(human_gone.exists() and human_changed.exists())
        self.assertEqual((result['retired'], result['enqueued'], result['held'], self.queued_paths()),
                         (0, 0, 0, []))
