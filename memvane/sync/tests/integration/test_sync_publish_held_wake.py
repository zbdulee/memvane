"""Regression tests for ``product_sync_worker._has_open_wiki_work`` on ``publish_held`` cards."""
from __future__ import annotations

import hashlib
import os
from unittest import mock

from memvane.sync import product_sync_worker
from memvane.wiki.verify import api as verify
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project

AUTO_MARKER = '<!-- qmd:auto:start id="main" sourceHash="abc123" -->\nFact.\n<!-- qmd:auto:end -->\n'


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
        # Drive the real verify worker with a mid-verify A -> B source change so it writes
        # the real proof-bound verify_verdict (result='publish_held', pendingPublish=True).
        from memvane.settings import api as settings
        from tests.support.engines_fake import FakeEngines
        cfg = settings.find_project_config(str(root))['config']
        revisions = [project.revision(src)]
        job = {
            'ts': '2026-12-04T12:00:00Z', 'kind': 'review', 'targetPath': target,
            'expectedTargetHash': hashlib.sha256(card.read_bytes()).hexdigest(),
            'sources': [{'kind': 'file', 'collection': project.raw_name, 'path': 'docs/alpha.md'}],
            'sourceRevisions': revisions, 'sourceHash': 'abc123', 'engine': 'claude', 'trigger': 'post_tool_source',
        }
        self.assertTrue(verify.enqueue_review(root, job))
        pass_ans = {'verdict': 'pass', 'claims': [{'claim': 'c', 'supported': True, 'quote': 'source A'}], 'reasons': []}

        def mutate_mid_verify(_payload, _argv):
            src.write_text('source B\n', encoding='utf-8')
            return pass_ans

        fake = FakeEngines({'verify': mutate_mid_verify}).install(self)
        verify.run(root, cfg, cfg['compile'])
        self.assertEqual(len(fake.calls), 1)
        self.assertIn('status: generated', card.read_text(encoding='utf-8'))

        env = {'QMD_SYNC_STATE_DIR': str(self.home / 'scan-sync-ph')}
        with mock.patch.dict(os.environ, env):
            # 1. Source still at B (stale) -> False (no repeated wake).
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))

            # 2. Source reverts B -> A (fresh) -> True (sync wakes laya-compile automatically).
            src.write_text('source A\n', encoding='utf-8')
            self.assertTrue(product_sync_worker._has_open_wiki_work(root))

            # 3. Excluded by skipPaths -> False.
            self.assertFalse(product_sync_worker._has_open_wiki_work(root, skip_paths=['docs/']))

            # 4. Obsolete card (verified, human-edited bytes, or deleted) -> False.
            original = card.read_text(encoding='utf-8')
            card.write_text(original.replace('status: generated', 'status: verified', 1), encoding='utf-8')
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))
            card.write_text(original + '\n## Manual\nNote.\n', encoding='utf-8')
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))
            card.unlink()
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))
