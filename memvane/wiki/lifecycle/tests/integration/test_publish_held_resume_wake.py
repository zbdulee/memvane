"""Regression tests for auto-resume wake detection of ``publish_held`` verify outcomes."""
from __future__ import annotations

import hashlib
import os
from unittest import mock

from memvane.settings import api as settings
from memvane.wiki.lifecycle import wiki_lifecycle
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project

AUTO_MARKER = '<!-- qmd:auto:start id="main" sourceHash="abc123" -->\nFact.\n<!-- qmd:auto:end -->\n'
HELD_PASS = {
    'verdict': 'pass', 'result': 'publish_held', 'reasons': [],
    'engine': 'claude', 'ts': '2026-12-04T12:00:00Z',
    'jobState': 'done', 'jobReason': 'source_changed_during_verify',
}


class PublishHeldResumeWake(FixtureCase):
    def _fixture(self, name: str):
        project = make_project(self.home, name=name, dirname=name, git=True)
        root = project.root.resolve()
        src = project.write_note('docs/alpha.md', 'source A\n')
        card = project.publish_card(
            'concepts/alpha.md', title='Alpha', body=AUTO_MARKER,
            sources=(src,), status='generated', created_by='qmd-auto-context',
        )
        project.commit('initial card')
        build_install(self, project, install_id=hashlib.sha256(name.encode()).hexdigest()[:32])
        cfg = settings.find_project_config(str(root))['config']
        return project, root, cfg, src, card

    def test_needs_auto_verify_or_publish_predicate_boundaries(self):
        with_engine = {'engine': 'claude'}
        no_engine = {'engine': None}
        # Unreviewed requires resolvable engine.
        self.assertTrue(wiki_lifecycle._needs_auto_verify_or_publish(with_engine, None))
        self.assertFalse(wiki_lifecycle._needs_auto_verify_or_publish(no_engine, None))
        # publish_held (pass) resumes zero-cost publish even without verifier engine resolution.
        self.assertTrue(wiki_lifecycle._needs_auto_verify_or_publish(with_engine, HELD_PASS))
        self.assertTrue(wiki_lifecycle._needs_auto_verify_or_publish(no_engine, HELD_PASS))
        # Open job already queued/claimed/deferred does not double-trigger.
        for open_state in ('queued', 'claimed', 'deferred'):
            self.assertFalse(wiki_lifecycle._needs_auto_verify_or_publish(
                with_engine, {**HELD_PASS, 'jobState': open_state}))
        # Terminal/non-resumable outcomes never trigger repeated wakes.
        for non_resumable in (
            {'verdict': 'fail', 'result': 'kept', 'jobState': 'done'},
            {'verdict': 'inconclusive', 'result': 'inconclusive', 'jobState': 'done'},
            {'verdict': 'pass', 'result': 'verified', 'jobState': 'done'},
            {'verdict': None, 'result': 'requeue_exhausted', 'jobState': 'dropped'},
            {'verdict': None, 'result': 'legacy_history_unverified', 'jobState': None},
        ):
            self.assertFalse(wiki_lifecycle._needs_auto_verify_or_publish(with_engine, non_resumable))

    def test_count_unreviewed_generated_wakes_on_restored_source_and_stays_quiet_when_stale_or_obsolete(self):
        project, root, cfg, src, card = self._fixture('publish-held-lc')
        bound = workspace.selected(root)
        env = {'QMD_SYNC_STATE_DIR': str(self.home / 'scan-ph'),
               'QMD_WIKI_LIFECYCLE_LOG': str(self.home / 'lc-ph.log')}

        with mock.patch.dict(os.environ, env), \
                mock.patch.object(verify, 'match_verify_outcome', return_value=HELD_PASS):
            # 1. Source stays at B (stale) -> reload_payloads skips it -> 0 (no repeated wake).
            src.write_text('source B\n', encoding='utf-8')
            self.assertEqual(wiki_lifecycle._count_unreviewed_generated(root, cfg, selected_route=bound), 0)

            # 2. Source reverts B -> A (fresh proof matches publish_held) -> 1 (auto compile wake!).
            src.write_text('source A\n', encoding='utf-8')
            self.assertEqual(wiki_lifecycle._count_unreviewed_generated(root, cfg, selected_route=bound), 1)
            with mock.patch.object(workspace, 'request_sync', return_value=True), \
                    mock.patch.object(workspace, 'request_compile'):
                ran = wiki_lifecycle.run(str(root))
            self.assertEqual(ran['unreviewedGenerated'], 1)

            # 3. verify.enabled=False -> 0 (no repeated wake).
            disabled_cfg = {**cfg, 'compile': {**(cfg.get('compile') or {}), 'verify': {'enabled': False}}}
            self.assertEqual(wiki_lifecycle._count_unreviewed_generated(root, disabled_cfg, selected_route=bound), 0)

            # 4. skipPaths excludes the source -> 0 (no repeated wake).
            project.write_settings(skip_paths=['docs/'])
            excl_bound = workspace.selected(root)
            self.assertEqual(wiki_lifecycle._count_unreviewed_generated(root, cfg, selected_route=excl_bound), 0)
            project.write_settings(skip_paths=[])
            bound = workspace.selected(root)

            # 5. Obsolete cards: non-machine-owned edit, already verified, or deleted -> 0 (no repeated wake).
            original = card.read_text(encoding='utf-8')
            card.write_text(original.replace('createdBy: qmd-auto-context', 'createdBy: human', 1), encoding='utf-8')
            self.assertEqual(wiki_lifecycle._count_unreviewed_generated(root, cfg, selected_route=bound), 0)
            card.write_text(original.replace('status: generated', 'status: verified', 1), encoding='utf-8')
            self.assertEqual(wiki_lifecycle._count_unreviewed_generated(root, cfg, selected_route=bound), 0)
            card.unlink()
            self.assertEqual(wiki_lifecycle._count_unreviewed_generated(root, cfg, selected_route=bound), 0)
