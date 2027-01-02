"""Discovery and the first backfill keep their baseline while Git cannot answer the skipPaths policy.

State table: docs/dev/progress-1.1.20-intake.md (cells D*, B*).
"""
import hashlib
from unittest.mock import patch

from memvane.settings import api as settings
from memvane.settings.types import SkipPolicyUnavailable
from memvane.runtime import api as runtime
from memvane.wiki.intake import wiki_backfill as backfill
from memvane.wiki.intake import wiki_compile_enqueue as enqueue
from memvane.wiki.intake import wiki_discovery as discovery
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.git_policy import GitPolicy, released_module
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config

RULES = ['/docs/private/']
HELD = ('retry', 'source_policy_unavailable')


class SourcePolicyUnavailable(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home)
        self.root = self.project.root
        self.source = self.project.write_note('docs/note.md', 'initial\n')
        state = self.home / 'state'
        state.mkdir(mode=0o700)
        name = self.project.raw_name
        self.decision = {'scopeId': 'a' * 32, 'storeIncarnation': 'b' * 32, 'installId': 'c' * 32,
                         'storePath': str(state / 'store.sqlite'), 'journalPath': str(state / 'journal.sqlite'),
                         'projectRoot': str(self.root), 'localSkipPaths': RULES,
                         'recallSettings': {'skipPaths': RULES},
                         'collections': [
                             {'name': name, 'role': 'raw', 'sourceRoot': str(self.root)},
                             {'name': self.project.wiki_name, 'role': 'wiki', 'sourceRoot': str(self.project.wiki)}],
                         'collectionRoots': {name: str(self.root), self.project.wiki_name: str(self.project.wiki)}}
        self.bound = self.decision, {}
        self.key = name + '/docs/note.md'
        self.config = expanded(self.project, compile={
            'mode': 'auto-wiki', 'triggers': ['post_sync_source'], 'extractor': {'builtins': ['codex']}})
        self.config['skipPaths'] = RULES
        use_config(self, self.project, self.config)
        for name, value in (('selected', self.bound), ('recheck', None), ('request_compile', None),
                            ('request_sync', True)):
            active = patch.object(workspace, name, return_value=value)
            active.start()
            self.addCleanup(active.stop)
        active = patch.object(runtime, 'request', return_value={'status': 'queued'})
        active.start()
        self.addCleanup(active.stop)
        self.policy = GitPolicy(self)

    def snapshot(self):
        return {self.key: hashlib.sha256(self.source.read_bytes()).hexdigest()}

    def accept(self):
        grant = discovery.record_grant(self.decision, 'sync', engine='codex')
        self.assertTrue(discovery.activate_grant(self.decision, 'sync', grant))
        return grant

    def grants(self):
        return discovery.observe_grants(self.decision)['grants']['sync']

    def cursor(self):
        return discovery._read(discovery._paths(self.decision)[0])

    def drain(self, generation='g2', previous='g1'):
        return discovery.drain_after_sync(self.decision, discovery.observe_grants(self.decision),
                                          recheck=lambda: None, view_generation=generation,
                                          raw_snapshot=self.snapshot(), previous_generation=previous)

    def queued(self):
        queue = workspace.safe_queue_path(self.root)
        return [job['source']['path'] for _, job in workspace.read_queue(queue)]

    def seed_and_add(self):
        """A seeded cursor, then a source it has never seen."""
        discovery.seed_source_snapshot(self.decision, {}, generation='g1')
        return self.accept()

    def assert_next_drain_queues(self):
        self.assertEqual((self.drain()['queued'], self.queued(), self.grants()), (1, ['docs/note.md'], []))
        self.assertEqual(self.drain('g3', 'g2')['state'], 'drained')
        self.assertEqual(self.queued(), ['docs/note.md'])

    def test_d1_an_unreadable_enqueue_keeps_the_new_source_and_its_grant(self):
        grant = self.seed_and_add()
        with self.policy.during(enqueue, 'compile_candidates'):
            for _ in range(2):
                result = self.drain()
                self.assertEqual((result['state'], result['reason']), HELD)
                self.assertEqual((self.queued(), self.grants()), ([], [grant]))
        self.assert_next_drain_queues()

    def test_d2_a_wholly_unreadable_pass_writes_no_cursor(self):
        grant = self.seed_and_add()
        before = self.cursor()
        with self.policy.unreadable():
            result = self.drain()
        self.assertEqual((result['state'], result['reason']), HELD)
        self.assertEqual((self.cursor(), self.grants()), (before, [grant]))
        self.assert_next_drain_queues()

    def test_d3_the_cursor_1_1_19_saved_without_a_policy_is_rediscovered(self):
        self.seed_and_add()
        released = released_module(self.tmp, 'v1.1.19', 'memvane/wiki/intake/discovery_policy.py')
        with self.policy.unreadable(), patch.object(discovery, '_policy_digest', released.policy_digest):
            self.assertEqual(self.drain()['state'], 'drained')
        self.assertEqual((self.queued(), self.grants()), ([], []))
        self.accept()
        result = self.drain('g3', 'g2')
        self.assertEqual((result['cursorReason'], result['queued']), ('policy_changed', 1))
        self.assertEqual(self.queued(), ['docs/note.md'])

    def start(self):
        return backfill.discover(self.decision, self.snapshot(), self.config, ('sync',), {'sync': 'codex'})

    def dispatch(self, row):
        return backfill.dispatch(self.decision, row, self.snapshot(), self.config, recheck=lambda: None)

    def install_exists(self):
        (self.home / 'state/journal.sqlite').touch()

    def test_b1_no_cohort_is_frozen_without_a_policy(self):
        self.install_exists()
        with self.policy.unreadable(), self.assertRaisesRegex(discovery.DiscoveryBusy, HELD[1]):
            self.start()
        self.assertFalse(backfill._path(self.decision).exists())
        self.assertEqual(list(self.start()['items']), [self.key])

    def test_b2_an_open_cohort_keeps_its_items_and_dispatches_later(self):
        self.install_exists()
        row = self.start()
        with self.policy.unreadable():
            for step in (self.start, lambda: self.dispatch(row)):
                with self.assertRaisesRegex(discovery.DiscoveryBusy, HELD[1]):
                    step()
                self.assertEqual(backfill._load(self.decision)['items'][self.key]['stage'], 'pending')
        self.assertEqual((self.dispatch(self.start())['dispatched'], self.queued()), (1, ['docs/note.md']))

    def test_p1_only_a_required_policy_refuses(self):
        with self.policy.unreadable():
            held = settings.SkipPaths.policy(self.root, RULES)
            self.assertTrue(settings.excluded_source('docs/note.md', held))
            with self.assertRaises(SkipPolicyUnavailable):
                settings.SkipPaths.policy(self.root, RULES, required=True)
            self.assertEqual(settings.SkipPaths.policy(self.root, [], required=True), ())
        self.assertFalse(settings.excluded_source('docs/note.md',
                                                  settings.SkipPaths.policy(self.root, RULES, required=True)))
