"""A new project's initial build: the per-user sync owner, its phases and its reported progress.

Every selected sync and every initial build share one per-user owner. An
initial build waits briefly for it (``sync_owner(wait=True)``) instead of a
single try. (Its place in the wake queue:
``memvane/runtime/tests/integration/test_first_index_wakes.py``.)
"""
from contextlib import contextmanager
import os
import unittest
from unittest import mock

from memvane.sync import product_sync_worker as worker
from memvane.sync.tests.support import ingest_at_most
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project


class BuildOwner(FixtureCase):
    def setUp(self):
        super().setUp()
        self.fixture = make_project(self.home)
        note = self.fixture.write_note('notes/heron.md', 'The emerald heron nests by the pond.\n')
        self.fixture.write_card('heron.md', title='Emerald heron', body='The emerald heron.\n', sources=[note])
        self.fixture.commit('fixture')
        self.target = build_install(self, self.fixture, upto='prepared')

    def owner(self, claim=None):
        calls = []
        real = worker.sync_owner

        @contextmanager
        def recorded(path, **kwargs):
            calls.append((os.path.basename(str(path)), kwargs))
            if claim is None:
                with real(path, **kwargs) as held:
                    yield held
            else:
                yield claim()
        return calls, mock.patch.object(worker, 'sync_owner', recorded)

    def test_the_build_defers_when_the_owner_stays_busy(self):
        calls, busy = self.owner(claim=lambda: None)
        with busy:
            result = self.target.run_sync()
        self.assertEqual(result, {'state': 'deferred', 'reason': 'owner_busy'})
        self.assertEqual(calls, [('store.sqlite', {'wait': True})])
        from memvane.install.api import build_lookup
        self.assertEqual(build_lookup(str(self.project_root()))['phase'], 'registered')

    def test_the_build_waits_for_the_owner_and_reaches_ready(self):
        calls, owned = self.owner()
        with owned:
            results = self.target.build()
        self.assertEqual(results[-1].get('buildPhase'), 'ready', results)
        self.assertTrue(calls)
        self.assertTrue(all(kwargs == {'wait': True} for _name, kwargs in calls), calls)

    def test_lexical_build_activates_before_vectors_and_then_seals_them(self):
        from memvane.journal.api import inspect_journal
        from memvane.sync import api as sync
        from memvane.sync.tests.support import Coordinator

        for name in ('egret', 'tern'):
            note = self.fixture.write_note('notes/' + name + '.md', name + ' nests by the pond.\n')
            self.fixture.write_card(name + '.md', title=name, body=name + ' nests by the pond.\n', sources=[note])
        self.fixture.commit('three cards')
        # The provider lane cannot start; the first complete lexical head
        # must still make this install ready to finalize and activate.
        result = sync.run(self.fixture.root, coordinator=Coordinator(refuse='cpu_pressure'),
                          report={}, start_service=self.target.provider.start_service)
        self.assertEqual((result.get('buildPhase'), result.get('vector', {}).get('state')),
                         ('ready', 'off'), result)
        self.assertEqual(result['ingested'], 3)
        self.assertEqual(self.target.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(self.target.activate()['status'], 'selected')
        reader = inspect_journal(self.target.journal)['reader']
        self.assertEqual((reader['vector_profile'], reader['vector_recipe']), (None, None))
        self.target.provider.admit_queries()
        self.assertIn('heron.md', self.target.recall('emerald heron'))
        event = [row for row in self.target.events() if row.get('event') == 'recall'][-1]
        self.assertEqual(event.get('vector_fallback'), 'selected_view_vectors_pending')

        result = self.target.run_sync()
        self.assertEqual(result['vector']['state'], 'published', result)
        reader = inspect_journal(self.target.journal)['reader']
        self.assertTrue(reader['vector_profile'])
        self.assertTrue(reader['vector_recipe'])
        self.assertIn('heron.md', self.target.recall('emerald heron'))
        event = [row for row in self.target.events() if row.get('event') == 'recall'][-1]
        self.assertEqual(event.get('semantic'), 'complete')

    def test_a_build_with_an_existing_lexical_head_resumes_to_ready(self):
        from memvane.install.api import build_lookup
        real_publish = worker._publish_schema3_view

        def old_build_result(*args, **kwargs):
            result = real_publish(*args, **kwargs)
            return {**result, 'state': 'pending', 'reason': 'schema3_vector_deadline'}

        # Model a 1.0.0 pass which published a lexical head but kept the
        # build in progress while its vector fill was incomplete.
        with mock.patch.object(worker, '_publish_schema3_view', side_effect=old_build_result):
            result = self.target.run_sync()
        self.assertIsNotNone(result['generation'])
        self.assertEqual(build_lookup(str(self.fixture.root))['phase'], 'building')
        resumed = self.target.run_sync()
        self.assertEqual((resumed['generation'], resumed['buildPhase']), (result['generation'], 'ready'))
        from memvane.install.api import initial_build_status
        self.assertEqual(initial_build_status(str(self.target.state))['progress']['ingest'],
                         {'done': 1, 'total': 1})
        self.assertEqual(self.target.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(self.target.activate()['status'], 'selected')
        self.assertIn('heron.md', self.target.recall('emerald heron'))

    def test_build_status_reports_bounded_ingest_and_vector_progress(self):
        from memvane.install.api import initial_build_status
        for name in ('egret', 'tern'):
            note = self.fixture.write_note('notes/' + name + '.md', name + ' nests by the pond.\n')
            self.fixture.write_card(name + '.md', title=name, body=name + ' nests by the pond.\n', sources=[note])
        self.fixture.commit('three cards')
        with ingest_at_most(2):
            pending = self.target.run_sync()
        self.assertEqual(pending['state'], 'pending')
        status = initial_build_status(str(self.target.state))
        self.assertIn('progress', status)
        self.assertEqual(status['progress']['ingest'], {'done': 2, 'total': 3})
        self.assertEqual(status['progress']['stage'], 'ingest')
        self.target.run_sync()
        status = initial_build_status(str(self.target.state))
        self.assertEqual(status['progress']['ingest'], {'done': 3, 'total': 3})
        self.assertEqual(self.target.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(self.target.activate()['status'], 'selected')
        self.target.run_sync()
        before = (self.target.state / 'events.jsonl').read_bytes()
        status = initial_build_status(str(self.target.state))
        self.assertEqual(status['progress']['vector'], {'done': 3, 'total': 3})
        self.assertEqual(status['progress']['stage'], 'complete')
        self.assertEqual((self.target.state / 'events.jsonl').read_bytes(), before)

    def project_root(self):
        return self.fixture.root


if __name__ == '__main__':
    unittest.main()
