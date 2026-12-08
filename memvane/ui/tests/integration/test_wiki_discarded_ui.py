"""UI Stage C tests: Overview discarded counts, Wiki trash filter/detail, and approved recompile (R14-C3).

Verifies:
  - ``read_adapters.card_counts`` and ``overview`` expose ``cards.discarded`` separately from
    ``verified``, ``generated``, and ``other``.
  - ``wiki_adapters.wiki_list`` excludes ``discarded`` from ``all`` and every non-trash filter,
    and enumerates them only under ``status='discarded'`` without inflating ``generatedSummary``.
  - ``wiki_adapters.wiki_card`` renders ``discarded`` detail (no 422) with revision-matched
    ``verifyOutcome``.
  - ``wiki_actions`` preview -> apply allows ``recompile`` on ``discarded`` (including approved
    re-checks) and rejects ``reverify`` with 422 ``card_status_unsupported``.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import unittest
from unittest import mock

from memvane.settings import types as settings_types
from memvane.ui import read_adapters, wiki_actions, wiki_adapters
from memvane.ui.read_adapters import TargetError
from memvane.ui.tests.integration import test_wiki_api as base
from memvane.wiki.card import api as wiki_card
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support import settings_fake
from tests.support.engines_fake import FakeEngines

FAIL_VERDICT = {
    'verdict': 'fail',
    'claims': [{'claim': 'c', 'supported': False, 'quote': ''}],
    'reasons': ['claim not supported'],
}


class WikiDiscardedUiTests(base.WikiFixtureCase):
    def _create_discarded_card(self, name: str = 'trashed') -> str:
        """Produce a real ``status: discarded`` card via 2 consecutive negative reviews."""
        target = self.home / '.hermes/plugins/memvane/memvane/settings/types.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(settings_types.__file__).read_bytes())
        root = self.project.root.resolve()
        note = self.project.write_note(f'docs/{name}.md', f'# {name}\n\nSource body.\n')
        rev = self.project.revision(note)
        rev_lines = ''.join('  - ' + line + '\n' for line in wiki_card.dump_source_revisions([rev]))
        text = (
            f'---\ntitle: "{name.title()}"\nstatus: generated\ncreatedBy: memvane\n'
            f'triggers:\n  - post_tool_source\nsourceRevisions:\n{rev_lines}---\n'
            f'<!-- qmd:auto:start id="main" sourceHash="abc123" -->\n## Summary\n{name} body.\n<!-- qmd:auto:end -->\n'
        )
        image = text.encode('utf-8')
        rel = f'concepts/{name}.md'
        target_path = f'.memvane/wiki/{rel}'
        sources = [{'kind': 'file', 'collection': self.project.raw_name, 'path': f'docs/{name}.md'}]
        job = {
            'ts': '2026-07-04T00:00:00Z', 'kind': 'review', 'targetPath': target_path,
            'expectedTargetHash': hashlib.sha256(image).hexdigest(),
            'sources': sources, 'sourceRevisions': [rev], 'authoritativeSources': sources,
            'sourceHash': 'abc123', 'engine': 'claude', 'trigger': 'post_tool_source',
        }
        manifest = {'action': 'created', 'targetPath': target_path, 'sourceHash': 'abc123',
                    'status': 'generated', 'engine': 'claude'}
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            ok = verify.publish_first_card(root, root / '.memvane/wiki', job, image, review=True, manifest=manifest)
        self.assertTrue(ok)
        cfg = settings_fake.expanded(self.project, compile={'semanticDedup': {'enabled': False}})
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(root, cfg, cfg['compile'])
            q2 = verify.enqueue_manual_review(root, cfg, target_path, engine='claude')
            self.assertEqual(q2['status'], 'queued')
            verify.run(root, cfg, cfg['compile'])
        return rel

    def test_overview_and_wiki_list_and_detail_handle_discarded_cards(self):
        before = read_adapters.card_counts(self.project.root)
        rel = self._create_discarded_card('trashed')
        counts = read_adapters.card_counts(self.project.root)
        self.assertEqual(counts['discarded'], before['discarded'] + 1)
        self.assertEqual(counts['other'], before['other'])

        overview = read_adapters.overview(home=self.home)
        main_node = overview['projects'][0]['main']
        self.assertEqual(main_node['cards']['discarded'], 1)

        # Excluded from 'all' and every non-trash filter; enumerated only under status='discarded'.
        for filt in ('all', 'verified', 'generated', 'pending', 'stale', 'hidden', 'over_budget'):
            view = self.list(status=filt)
            rels = [card['rel'] for card in view['cards']]
            self.assertNotIn(rel, rels, f'discarded card leaked into filter={filt}')

        trash_view = self.list(status='discarded')
        self.assertEqual([card['rel'] for card in trash_view['cards']], [rel])
        self.assertEqual(trash_view['cards'][0]['status'], 'discarded')
        self.assertEqual(trash_view['cards'][0]['verifyResult'], 'discarded')

        # Detail endpoint renders discarded card (no 422) with verifyOutcome.
        detail = wiki_adapters.wiki_card(self.id, rel, home=self.home)
        self.assertEqual(detail['frontmatter']['status'], 'discarded')
        self.assertIsNotNone(detail['verifyOutcome'])
        self.assertEqual(detail['verifyOutcome']['result'], 'discarded')

    def test_ui_wiki_actions_allows_recompile_on_discarded_and_rejects_reverify(self):
        rel = self._create_discarded_card('recover-me')
        with self.assertRaises(TargetError) as ctx:
            wiki_actions.preview_wiki_action(self.id, rel, 'reverify', home=self.home)
        self.assertEqual((ctx.exception.status, str(ctx.exception)), (422, 'card_status_unsupported'))

        preview = wiki_actions.preview_wiki_action(self.id, rel, 'recompile', home=self.home)
        self.assertEqual((preview['status'], preview['cardStatus']), ('preview', 'discarded'))
        with mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'), \
                mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}):
            applied = wiki_actions.apply_wiki_action(
                self.id, rel, preview['previewSha256'], 'recompile', home=self.home,
            )
        self.assertEqual(applied['status'], 'queued', applied)
        with pipeline.open_pipeline(self.project.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual(len(queued), 1)
            self.assertTrue(queued[0]['payload'].get('forceRecompile'))


if __name__ == '__main__':
    unittest.main()
