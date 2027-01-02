"""Context learning on a selected route: corpus fingerprint, capture and training gate.

Every check runs on a project onboarded through the 1.0 install use cases
(``tests.support.install_builder``) with the fixture provider. Learning reads
the selected route and the sealed view head only; nothing here patches the
route or the store.

The onboarded install is built once per class (``tests.support.seed_case.SeedHome``)
and restored, inode-checked, after every test. The one test that commits and
republishes the project (it changes git history) runs in a fresh HOME.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from unittest.mock import patch

from memvane.learning.context_learning import corpus, learning, shared, shared_dispatch, shared_run
from memvane.learning.context_learning.contracts import digest
from memvane.learning.context_learning.runtime_setup import learning_state_base
from memvane.learning.tests.support.seed import forget_path_keyed_caches
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.seed_case import SeedHome, fresh_home, uses_fresh_home

PROMPT = 'Which card keeps the bridge marker?'
TOPICS = ('bridge', 'harbor', 'lantern')
EDIT = ('Field notes about the bridge and the harbor. The bridge card keeps its marker and '
        'the harbor card keeps another one; this paragraph was just written by the author '
        'and is long enough to be an edit recall query.\n')


def edit_payload(text=EDIT, paths=('notes.md',), request_id='edit-request-1', **extra):
    """The capture payload the posttool edit recall hands to the capture child."""
    return {'prompt': text, 'context_origin': 'tool_edit', 'session_id': 'edit-session',
            'edit_event': {'path_sha256': digest('\n'.join(paths)), 'operation': 'write',
                           'session_id': 'edit-session', 'tool_use_id': 'tool-1',
                           'truncated': False, 'injected_ids': []},
            '_memvane_request_id': request_id, '_memvane_edit_paths': list(paths), **extra}


def _card(fixture, note, topic, extra=''):
    return fixture.write_card(
        f'concepts/{topic}.md', title=topic.title() + ' card', sources=[note],
        body=f'The {topic} card keeps marker zq{topic}x.{extra}\n')


def _onboarded(case):
    """The onboarded project of ``case.home``: (fixture, note, settled install)."""
    fixture = make_project(case.home, name='learning')
    note = fixture.write_note('notes.md', 'Field notes about the bridge and the harbor.\n')
    for topic in TOPICS:
        _card(fixture, note, topic)
    fixture.commit('fixture')
    install = build_install(case, fixture)
    install.settle()
    return fixture, note, install


class SelectedRoute(FixtureCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        def build(builder):
            fixture, note, install = _onboarded(builder)
            return {'fixture': fixture, 'note': note, 'install': install,
                    'decision': dict(install.decision),
                    'plan_result': dict(install.plan_result) if install.plan_result is not None else None}
        cls._seed = SeedHome.create(cls, build, allow_in_place_reset=True)

    def setUp(self):
        if uses_fresh_home(self):
            super().setUp()
            self.fixture, self.note, self.install = _onboarded(self)
        else:
            seed = self._seed
            seed.attach(self)
            forget_path_keyed_caches(self)
            from tests.support.fake_provider import FixtureProvider
            self.fixture_provider = FixtureProvider(2).install(self)
            self.fixture, self.note, self.install = (seed.state['fixture'], seed.state['note'],
                                                     seed.state['install'])
            self.install.case = self
            self.install.provider = self.fixture_provider
            self.install.decision = dict(seed.state['decision'])
            self.install.plan_result = (dict(seed.state['plan_result'])
                                        if seed.state['plan_result'] is not None else None)
        self.project = self.fixture.root.resolve()
        from memvane.settings import api as settings
        self.settings = settings.find_project_config(str(self.project))['config']

    def write_card(self, topic, extra=''):
        return _card(self.fixture, self.note, topic, extra)

    def republish(self, message):
        self.fixture.commit(message)
        self.install.settle()

    def snapshot(self):
        return corpus.snapshot(self.project, self.settings)

    def private_state(self):
        """The prepared per-user selection parent and this project's state directory."""
        parent = learning_state_base() / 'live-selection'
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return parent / digest(str(self.project))

    def pool(self, current):
        """The verified rows a selected recall scores, read back from the snapshot's head."""
        rows = []
        for index, (collection, relative, revision) in enumerate(current['material']['activeDocuments']):
            path = self.fixture.wiki / relative
            body = path.read_text(encoding='utf-8')
            self.assertEqual(hashlib.sha256(body.encode('utf-8')).hexdigest(), revision)
            rows.append({'scope': self.install.decision['scopeId'], 'generation': current['generation'],
                         'path': collection + '/' + relative, 'hash': revision, 'body': body,
                         'score': 1 / (index + 1)})
        return rows

    @fresh_home  # It commits and republishes: new git history and a new generation.
    def test_corpus_fingerprint_reads_the_selected_head_only(self):
        self.assertTrue(learning.ready(self.project))
        first, again = self.snapshot(), self.snapshot()
        self.assertIsNotNone(first)
        self.assertEqual(first['material']['schema'], 'laya-corpus-snapshot-v1')
        self.assertEqual(first['fingerprint'], again['fingerprint'])
        expected = sorted([self.fixture.wiki_name, 'concepts/%s.md' % topic,
                           hashlib.sha256((self.fixture.wiki / 'concepts' / ('%s.md' % topic)).read_bytes()).hexdigest()]
                          for topic in TOPICS)
        self.assertEqual(sorted(first['material']['activeDocuments']), expected)
        # A raw-only change publishes a new generation with the same wiki rows.
        self.fixture.write_note('notes-extra.md', 'Unrelated raw note.\n')
        self.republish('raw only')
        raw_only = self.snapshot()
        self.assertEqual(raw_only['fingerprint'], first['fingerprint'])
        self.assertNotEqual(raw_only['generation'], first['generation'])
        self.write_card('harbor', ' Revised.')
        self.republish('revised card')
        revised = self.snapshot()
        self.assertNotEqual(revised['fingerprint'], first['fingerprint'])

    def test_a_project_without_a_selected_route_has_no_corpus(self):
        other = make_project(self.home, name='other', dirname='other')
        other.write_note('notes.md', 'Not onboarded.\n')
        other.commit('fixture')
        self.assertFalse(learning.ready(other.root))
        self.assertIsNone(corpus.snapshot(other.root.resolve(), self.settings))

    def test_capture_stores_the_scored_pool_with_the_head_fingerprint(self):
        current = self.snapshot()
        pool = self.pool(current)
        state = self.private_state()
        status = learning.capture_recall('codex', self.install.decision, edit_payload(),
                                         self.settings, pool, [pool[0]])
        self.assertEqual(status, 'stored')
        with closing(sqlite3.connect(state / 'learning.sqlite3')) as db:
            (raw,), = db.execute('SELECT body FROM samples').fetchall()
        sample = json.loads(raw)
        self.assertEqual(sample['schema_version'], 5)
        self.assertEqual((sample['request_id'], sample['prompt']['text']), ('edit-request-1', EDIT))
        self.assertEqual(sample['edit_event']['after_sha256'],
                         hashlib.sha256(self.note.read_bytes()).hexdigest())
        self.assertNotIn('notes.md', raw)
        self.assertEqual(sample['host'], 'codex')
        self.assertEqual([c['candidate_id'] for c in sample['candidates']], [row['path'] for row in pool])
        self.assertEqual(sample['sampling']['baseline_selected_ids'], [pool[0]['path']])
        self.assertEqual(sample['sampling']['index_revision'], current['fingerprint'])
        self.assertTrue(sample['sampling']['complete_within_returned_bound'])

    def test_capture_honors_setting_and_hook_budget(self):
        pool = self.pool(self.snapshot())
        disabled = dict(self.settings)
        disabled['contextLearning'] = {**disabled['contextLearning'], 'capture': False}
        self.assertEqual(learning.capture_recall('codex', self.install.decision, {'prompt': PROMPT},
                                                 disabled, pool, []), 'disabled')
        self.assertEqual(learning.capture_recall('codex', self.install.decision, {'prompt': PROMPT},
                                                 self.settings, pool, [], started=time.monotonic() - 60),
                         'capture_deadline')
        self.assertFalse((learning_state_base() / 'live-selection' / digest(str(self.project))).exists())

    def test_capture_sources_join_request_id_and_do_not_change_the_sample(self):
        from memvane.learning.context_learning.contracts import validate_request
        pool = self.pool(self.snapshot())
        state = self.private_state()
        sources = {row['path']: source for row, source in zip(pool, ('store', 'python', 'lexical'))}
        payload = edit_payload('private capture prompt marker ' * 8,
                               _memvane_semantic_sources=sources)
        self.assertEqual(learning.capture_recall('codex', self.install.decision, payload,
                                                self.settings, pool, pool[:1]), 'stored')
        with closing(sqlite3.connect(state / 'learning.sqlite3')) as db:
            sample = json.loads(db.execute('SELECT body FROM samples').fetchone()[0])
        validate_request(sample)
        self.assertEqual(set(sample), {'schema_version', 'request_id', 'host', 'context_origin',
                                       'prompt', 'candidates', 'sampling', 'edit_event'})
        events = [row for row in self.install.events() if row.get('event') == 'learning.capture.sources']
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event['request_id'], sample['request_id'])
        self.assertEqual(event['candidates'], [{'id_sha256': digest(row['path']), 'source': sources[row['path']]}
                                              for row in pool])
        raw = json.dumps(event)
        self.assertNotIn(payload['prompt'], raw)
        for row in pool:
            self.assertNotIn(row['body'], raw)

    def test_disabled_capture_has_no_source_event(self):
        pool = self.pool(self.snapshot())
        settings = dict(self.settings, contextLearning={'capture': False})
        self.assertEqual(learning.capture_recall('codex', self.install.decision,
                         {'prompt': 'find', '_memvane_semantic_sources': {pool[0]['path']: 'store'}},
                         settings, pool, []), 'disabled')
        self.assertFalse(any(row.get('event') == 'learning.capture.sources' for row in self.install.events()))

    def test_stale_incremental_row_stays_private(self):
        current = self.snapshot()
        pool = self.pool(current)
        newer = pool[0]['body'] + 'Incremental edit.\n'
        pool[0] = {**pool[0], 'generation': 'gen-incremental',
                   'hash': hashlib.sha256(newer.encode('utf-8')).hexdigest(), 'body': newer}
        state = self.private_state()
        status = learning.capture_recall('codex', self.install.decision, edit_payload(),
                                         self.settings, pool, [])
        self.assertEqual(status, 'stored')
        with closing(sqlite3.connect(state / 'learning.sqlite3')) as db:
            sample = json.loads(db.execute('SELECT body FROM samples').fetchone()[0])
        self.assertEqual(sample['sampling']['snapshot_failures'],
                         [{'candidate_id': pool[0]['path'], 'reason': 'candidate_index_stale'}])
        self.assertFalse(sample['sampling']['complete_within_returned_bound'])

    def main_view_case(self, *, main_recall=None, snapshots=()):
        """``(status, event row)`` of a linked session whose pool has one branch card.

        ``snapshots`` replaces the main head snapshot of each successive read.
        """
        main = self.pool(self.snapshot())
        body = main[0]['body'] + 'Branch text.\n'
        linked = [dict(main[0], body=body, hash=hashlib.sha256(body.encode()).hexdigest()), *main[1:]]
        payload = edit_payload(_memvane_view='linked')
        payload['edit_event']['injected_ids'] = [linked[0]['path'], linked[1]['path']]
        found = {'decision': self.install.decision, 'settings': self.settings, 'pool': main,
                 'selected': main[1:2], 'selection': 'selector'}
        real, queue = learning.corpus_snapshot, list(snapshots)

        def snapshot(*args, **kwargs):
            change = queue.pop(0) if queue else (lambda value: value)
            return change(real(*args, **kwargs))

        with patch.object(learning, 'corpus_snapshot', side_effect=snapshot):
            status = learning.capture_recall(
                'codex', self.install.decision, payload, self.settings, linked, linked[:1],
                main_recall=main_recall or (lambda *_args: found))
        row = [row for row in self.install.events() if row.get('event') == 'learning.capture'][-1]
        return status, row

    def test_a_diverged_case_logs_its_own_id_and_the_main_selection(self):
        from memvane.learning.context_learning import prequential
        state = self.private_state()
        status, row = self.main_view_case()
        self.assertEqual((status, row['outcome'], row['viewDiverged'], row['selection']),
                         ('stored', 'stored', True, 'selector'))
        with closing(sqlite3.connect(state / 'learning.sqlite3')) as db:
            (raw,), = db.execute('SELECT body FROM samples').fetchall()
        sample = json.loads(raw)
        self.assertNotIn('Branch text', raw)
        self.assertEqual(sample['request_id'], row['request_id'])
        self.assertNotEqual(sample['request_id'], 'edit-request-1')
        # Only the card whose bytes both views share was shown to the agent.
        self.assertEqual(sample['edit_event']['injected_ids'], [sample['candidates'][1]['candidate_id']])
        from memvane.diagnostics import api as diagnostics
        self.assertTrue(diagnostics.emit('recall.edit', decision=self.install.decision,
                                         request_id='edit-request-1', selection='default_rank'))
        kinds = prequential.recall_selections(self.project)
        self.assertEqual((kinds['edit-request-1'], kinds[sample['request_id']]),
                         ('default_rank', 'selector'))
        # Without its own row (log rotated) the case is unknown, never the worktree search's kind.
        with patch('memvane.diagnostics.api.build_progress_events', return_value=[
                {'event': 'recall.edit', 'request_id': 'edit-request-1', 'selection': 'default_rank'}]):
            self.assertIsNone(prequential.recall_selection(self.project, sample['request_id']))

    def test_a_diverged_case_without_a_usable_main_view_stores_nothing(self):
        state = self.private_state()

        def gone(_current):
            return None

        def moved(current):
            current['material']['activeDocuments'][0][2] = '0' * 64
            return current

        def same(current):
            return current

        def fails(*_args):
            raise RuntimeError('private text')

        for reason, options in (
                ('main_recall_failed', {'main_recall': lambda *_args: 'main_recall_failed'}),
                ('capture_unavailable', {'main_recall': fails}),
                ('edit_main_snapshot_unavailable', {'snapshots': (same, gone)}),
                ('edit_main_head_moved', {'snapshots': (same, moved)})):
            with self.subTest(reason=reason):
                status, row = self.main_view_case(**options)
                self.assertEqual((status, row['outcome'], row['reason'], row['viewDiverged']),
                                 ('edit_view_diverged', 'edit_view_diverged', reason, True))
                self.assertNotIn('request_id', row)
        with patch('memvane.learning.context_learning.seam.TEACHER_MAX_INPUT_BYTES', 10):
            self.assertEqual(self.main_view_case()[1]['reason'], 'edit_capture_oversize')
        # An unreadable main snapshot is no difference: it is named itself and nothing is searched.
        searched = []
        status, row = self.main_view_case(main_recall=lambda *args: searched.append(args),
                                          snapshots=(gone,))
        self.assertEqual((status, searched), ('edit_main_snapshot_unavailable', []))
        self.assertNotIn('viewDiverged', row)
        self.assertFalse((state / 'learning.sqlite3').exists())

    def test_prompt_recall_cases_are_retired(self):
        pool = self.pool(self.snapshot())
        self.private_state()
        self.assertEqual(learning.capture_recall('codex', self.install.decision, {'prompt': PROMPT},
                                                 self.settings, pool, pool[:1]),
                         'prompt_capture_retired')
        self.assertFalse((self.private_state() / 'learning.sqlite3').exists())

    def test_edit_capture_refusals_store_nothing(self):
        pool = self.pool(self.snapshot())
        state = self.private_state()
        (self.project / '.gitignore').write_text('ignored.md\n', encoding='utf-8')
        (self.project / 'ignored.md').write_text(EDIT, encoding='utf-8')
        cases = (('edit_git_ignored', edit_payload(paths=('ignored.md',)), pool),
                 ('edit_pool_too_small', edit_payload(), pool[:1]),
                 ('edit_capture_oversize', edit_payload('x' * 8192),
                  [dict(row, body=row['body']) for row in pool]),
                 ('edit_capture_egress', edit_payload(EDIT + 'api_key = sk-proj-' + 'A' * 24 + '\n'),
                  pool),
                 ('prompt_capture_retired', {'prompt': EDIT}, pool))
        for status, payload, rows in cases:
            with self.subTest(status=status):
                with patch('memvane.learning.context_learning.seam.TEACHER_MAX_INPUT_BYTES',
                           8192 if status == 'edit_capture_oversize' else 65536):
                    self.assertEqual(learning.capture_recall('codex', self.install.decision, payload,
                                                             self.settings, rows, rows[:1]), status)
        self.assertFalse((state / 'learning.sqlite3').exists())

    def test_training_gate_accepts_only_a_verified_selected_route(self):
        lock = self.tmp / 'lease.lock'

        def run_owned(project):
            fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
            with patch.object(shared, '_owned_root', return_value=(project, self.settings, self.tmp)), \
                    patch.object(shared_dispatch, '_check_owned_lease'), \
                    patch.object(shared_dispatch, '_training_worker_state', return_value={'outcome': None}), \
                    patch.object(shared_run, 'run_training_pending', return_value={'status': 'trained'}), \
                    patch.object(shared_dispatch, '_settle_owned', side_effect=lambda _r, _n, _s, result, _p: result):
                return shared._run_owned_training(project, fd)

        self.assertEqual(run_owned(self.project), {'status': 'trained'})
        other = make_project(self.home, name='other', dirname='other')
        other.commit('fixture')
        self.assertEqual(run_owned(other.root.resolve()), {'status': 'setup_in_progress'})
        self.assertFalse(learning.ready(other.root))


if __name__ == '__main__':
    import unittest
    unittest.main()
