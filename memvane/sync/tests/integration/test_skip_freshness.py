"""Freshness compares only sources admitted by the current skip policy."""
import unittest
from unittest.mock import patch

from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project


class SkipFreshness(FixtureCase):
    def ready(self, *, name='fixture', ident='4' * 32, card=False):
        project = make_project(self.home, name=name, dirname=name, skip_paths=['output'])
        note = project.write_note('notes/allowed.md', 'Original allowed note.\n')
        project.write_note('output/generated.md', 'Generated and excluded.\n')
        if card:
            project.write_card('concepts/card.md', title='Allowed note',
                               body='Original allowed note.\n', sources=[note])
        project.commit()
        install = build_install(self, project, upto='ready', install_id=ident)
        return project, install

    def head(self, install):
        with install.db() as db:
            return db.execute('SELECT g.gen_id,h.epoch FROM s_heads h JOIN s_generations g '
                              'ON g.view_id=h.view_id AND g.ordinal=h.ordinal').fetchone()

    def test_empty_wiki_keeps_generation_and_finalizes_with_excluded_sources(self):
        project, install = self.ready()
        before = self.head(install)
        project.write_note('output/generated.md', 'Changed but still excluded.\n')
        idle = install.run_sync()
        self.assertEqual(idle['state'], 'unchanged', idle)
        self.assertEqual(self.head(install), before)
        self.assertEqual(install.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(install.activate()['status'], 'selected')

    def test_existing_selected_install_does_not_republish_every_pass(self):
        _project, install = self.ready(card=True)
        self.assertEqual(install.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(install.activate()['status'], 'selected')
        install.settle()
        before = self.head(install)
        for _ in range(2):
            result = install.run_sync()
            self.assertEqual(result['state'], 'unchanged', result)
            self.assertEqual(self.head(install), before)

    def test_u20_staged_new_policy_reseals_and_filters_recall_before_publication(self):
        import json
        from memvane.journal import api as journal
        from memvane.sync import product_sync_worker as worker
        from tests.support.wiki_handoff import build_released_skip_paths_install, released_cursor_writer

        install, project, decision, cursor, _initial = build_released_skip_paths_install(self, rules=('build',))
        hidden = project.publish_card('concepts/policy-seal.md', title='Control plane',
                                      body='policysealhideprobe\n', sources=[project.root / 'docs/note.md'])
        cards = [project.publish_card(f'concepts/{name}.md', title=f'Published card {name}',
                                      body='A previously published card.\n', sources=[project.root / 'docs/omit/b.md'])
                 for name in ('first', 'second')]
        released = released_cursor_writer(self, decision, 'publish')
        self.assertEqual(released['state'], 'indexed')
        old_head = released['generation']
        before = journal.inspect_journal(install.journal)['reader']
        baseline = cursor.read_bytes()
        saved_image = hidden.read_bytes()
        self.assertIn('policysealhideprobe', install.recall('policysealhideprobe'))
        project.write_settings(skip_paths=['build/', '/docs/note.md'])
        cursor.chmod(0o644)
        for card in cards:
            with card.open('a', encoding='utf-8') as body:
                body.write('\nA staged update on a legacy head.\n')
        with patch.object(worker, 'SCHEMA3_MAX_INGEST', 1):
            staged = install.run_sync()
        self.assertEqual((staged['state'], staged['reason']), ('pending', 'schema3_changes_staged'))
        self.assertEqual(self.head(install)[0], old_head)
        self.assertEqual(cursor.read_bytes(), baseline)
        self.assertNotEqual(journal.inspect_journal(install.journal)['reader'], before)
        self.assertNotIn('policysealhideprobe', install.recall('policysealhideprobe'))
        self.assertEqual(hidden.read_bytes(), saved_image)
        cursor.chmod(0o600)
        result = install.run_sync()
        self.assertEqual(result['state'], 'indexed')
        self.assertNotEqual(self.head(install)[0], old_head)
        discovery = result['wikiDiscovery']
        self.assertEqual((discovery['mode'], discovery['cursorReason'], discovery['rediscoveredRevisions']),
                         ('full', 'schema', 2))
        self.assertEqual(len(json.loads(cursor.read_bytes())['pending']), 2)
        self.assertEqual(discovery.get('queued', 0), 0)
        with install.db() as db:
            self.assertEqual(db.execute("SELECT eligible FROM s_cards WHERE path='concepts/policy-seal.md' "
                                        "AND gen_to IS NULL").fetchall(), [(0,)])
        self.assertEqual(install.run_sync()['wikiDiscovery']['mode'], 'delta')

    def test_allowed_changes_and_skip_policy_changes_remain_stale(self):
        for index, change in enumerate(('modify', 'add', 'delete', 'unskip', 'new-skip'), 1):
            with self.subTest(change=change):
                project, install = self.ready(name='case%d' % index, ident=str(index) * 32)
                note = project.root / 'notes/allowed.md'
                if change == 'modify':
                    note.write_text('Changed allowed note.\n', encoding='utf-8')
                elif change == 'add':
                    project.write_note('notes/added.md', 'New allowed note.\n')
                elif change == 'delete':
                    note.unlink()
                elif change == 'unskip':
                    project.write_settings(skip_paths=[])
                else:
                    project.write_settings(skip_paths=['output', 'not-present'])
                result = install.finalize()
                self.assertEqual((result['status'], result.get('reason')),
                                 ('initial_build_pending', 'initial_build_out_of_date'), result)

    def test_s23_s24_capacity_preserves_published_card_and_later_admits_the_tail(self):
        from memvane.store import types as limits

        project, install = self.ready(card=True)
        self.assertEqual(install.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(install.activate()['status'], 'selected')
        install.settle()
        first = project.wiki / 'concepts/card.md'
        second_text = project.card_text(title='Overflow note', body='A verified second card.\n',
                                        sources=[project.root / 'notes/allowed.md'])
        tail = project.publish_card_text('concepts/aa-overflow.md', second_text)
        self.assertTrue(tail.is_file())

        def members():
            with install.db() as db:
                return db.execute('SELECT path,eligible FROM s_cards WHERE gen_to IS NULL ORDER BY path').fetchall()

        before = self.head(install)
        cap = first.stat().st_size + tail.stat().st_size - 1
        with patch.object(limits, 'MAX_WIKI_BYTES', cap):
            self.assertEqual(install.run_sync()['state'], 'unchanged')
            self.assertEqual(members(), [('concepts/card.md', 1)])
            self.assertEqual(self.head(install), before)
            self.assertTrue(tail.is_file())
            first.unlink()
            self.assertEqual(install.run_sync()['state'], 'indexed')
            self.assertEqual(members(), [('concepts/aa-overflow.md', 1)])
            self.assertEqual(install.run_sync()['state'], 'unchanged')

    def test_s24_hidden_published_card_consumes_bytes_and_dashboard_counts_the_tail(self):
        from memvane.store import types as limits
        from memvane.ui.wiki_adapters import _publication_usage
        from memvane.wiki.workspace import api as workspace

        project, install = self.ready(card=True)
        self.assertEqual(install.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(install.activate()['status'], 'selected')
        install.settle()
        first = project.wiki / 'concepts/card.md'
        source = project.write_note('notes/tail.md', 'Another eligible source.\n')
        tail = project.publish_card('concepts/aa-overflow.md', title='Overflow note',
                                    body='This card would fit by itself.\n', sources=[source])
        total = first.stat().st_size + tail.stat().st_size
        with patch.object(limits, 'MAX_WIKI_BYTES', total), \
                patch.object(workspace, 'selected', wraps=workspace.selected) as selected:
            usage = _publication_usage(project.root, True)
            self.assertEqual((usage['members'], usage['bytes'], usage['unselectedMembers']), (2, total, 0))
            selected.assert_not_called()
        project.write_settings(skip_paths=['/notes/allowed.md'])
        with patch.object(limits, 'MAX_WIKI_BYTES', total - 1):
            self.assertEqual(install.run_sync()['state'], 'indexed')
            published = self.head(install)
            with install.db() as db:
                rows = db.execute('SELECT path,eligible FROM s_cards WHERE gen_to IS NULL').fetchall()
            self.assertEqual(rows, [('concepts/card.md', 0)])
            with patch.object(workspace, 'selected', wraps=workspace.selected) as selected:
                usage = _publication_usage(project.root, True)
            selected.assert_called_once_with(project.root)
            self.assertEqual((usage['members'], usage['unselectedMembers'], usage['unselectedBytes']),
                             (1, 1, tail.stat().st_size))
            self.assertEqual(usage['totalBytes'] - usage['maxBytes'], 1)
            self.assertTrue(tail.is_file())
            self.assertEqual(install.run_sync()['state'], 'unchanged')
            self.assertEqual(self.head(install), published)

    def test_activate_refuses_changes_after_finalize(self):
        for index, change in enumerate(('allowed', 'skip-policy'), 1):
            with self.subTest(change=change):
                project, install = self.ready(name='activate%d' % index, ident=str(index + 5) * 32)
                self.assertEqual(install.finalize()['status'], 'initial_build_finalized')
                if change == 'allowed':
                    project.write_note('notes/allowed.md', 'Changed after finalize.\n')
                else:
                    project.write_settings(skip_paths=['output', 'not-present'])
                with self.assertRaisesRegex(Exception, '^initial_build_out_of_date$'):
                    install.activate()


if __name__ == '__main__':
    unittest.main()
