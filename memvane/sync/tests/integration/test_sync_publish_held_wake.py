"""Regression tests for ``product_sync_worker._has_open_wiki_work`` on ``publish_held`` cards."""
from __future__ import annotations

import hashlib
import os
from unittest import mock

from memvane.sync import product_sync_worker
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project

AUTO_MARKER = '<!-- qmd:auto:start id="main" sourceHash="abc123" -->\nFact.\n<!-- qmd:auto:end -->\n'
HELD_PASS = {
    'verdict': 'pass', 'result': 'publish_held', 'reasons': [],
    'engine': 'claude', 'ts': '2026-12-04T12:00:00Z',
    'jobState': 'done', 'jobReason': 'source_changed_during_verify',
}


class SyncPublishHeldWake(FixtureCase):
    def test_has_open_wiki_work_wakes_only_for_fresh_resumable_publish_held_card(self):
        project = make_project(self.home, name='sync-ph', dirname='sync-ph', git=True)
        root = project.root.resolve()
        src = project.write_note('docs/alpha.md', 'source A\n')
        card = project.publish_card(
            'concepts/alpha.md', title='Alpha', body=AUTO_MARKER,
            sources=(src,), status='generated', created_by='qmd-auto-context',
        )
        project.commit('initial card')
        build_install(self, project, install_id='c' * 32)
        target = '.memvane/wiki/concepts/alpha.md'
        card_sha = hashlib.sha256(card.read_bytes()).hexdigest()
        # Seed a verify_verdict suppression shaped exactly like verify branch ed5cdd23.
        self.assertTrue(pipeline.set_suppression(root, 'verify_verdict', target, 'proof-placeholder', {
            'targetPath': target, 'cardSha256': card_sha, 'verdict': 'pass',
            'result': 'publish_held', 'pendingPublish': True,
            'publishHeld': 'source_changed_during_verify',
            'recorded': {'verdict': 'pass', 'engine': 'claude', 'reasons': []},
        }))

        env = {'QMD_SYNC_STATE_DIR': str(self.home / 'scan-sync-ph')}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(verify, 'match_verify_outcome', return_value=HELD_PASS):
            # 1. Source still at B (stale) -> False (no repeated wake).
            src.write_text('source B\n', encoding='utf-8')
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))

            # 2. Source reverts B -> A (fresh) -> True (sync wakes laya-compile automatically).
            src.write_text('source A\n', encoding='utf-8')
            self.assertTrue(product_sync_worker._has_open_wiki_work(root))

            # 3. Excluded by skipPaths -> False.
            self.assertFalse(product_sync_worker._has_open_wiki_work(root, skip_paths=['docs/']))

            # 4. Obsolete card (verified, human-edited, or deleted) -> False.
            original = card.read_text(encoding='utf-8')
            card.write_text(original.replace('status: generated', 'status: verified', 1), encoding='utf-8')
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))
            card.write_text(original + '\n## Manual\nNote.\n', encoding='utf-8')
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))
            card.unlink()
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))
