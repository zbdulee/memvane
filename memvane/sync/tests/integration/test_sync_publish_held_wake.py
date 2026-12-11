"""Regression tests for ``product_sync_worker._has_open_wiki_work`` on held verify and v1 replace rows."""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

from memvane.sync import product_sync_worker
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.install_builder import build_install
from tests.support.project import Project, make_project
from tests.support.settings_fake import expanded

REPO = Path(__file__).resolve().parents[4]
V1_PENDING_WRITER = REPO / 'memvane/wiki/compile/tests/tagged_v1_same_second_and_pending.py'
AUTO_MARKER = '<!-- qmd:auto:start id="main" sourceHash="abc123" -->\nFact.\n<!-- qmd:auto:end -->\n'
PASS = {'verdict': 'pass', 'claims': [{'claim': 'c', 'supported': True, 'quote': 'q'}], 'reasons': []}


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

    def _v1_pending_replace(self, label: str) -> tuple[dict, Project, Path, Path, dict]:
        bundle = self.tmp / 'v1.1.0-bundle'
        if not bundle.exists():
            bundle.mkdir()
            archive = subprocess.run(
                ['git', '-C', str(REPO), 'archive', 'v1.1.0', 'memvane', 'package.json'],
                check=True, capture_output=True,
            )
            subprocess.run(['tar', '-x', '-C', str(bundle)], input=archive.stdout, check=True)
        scratch = self.tmp / f'v1-pending-{label}'
        scratch.mkdir()
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO)))}
        child = subprocess.run(
            [sys.executable, '-B', str(V1_PENDING_WRITER), str(bundle), 'pending_replace', str(scratch)],
            cwd=bundle, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        data = json.loads(child.stdout.splitlines()[-1])
        project = Project(Path(data['root']), 'project', [])
        root = project.root.resolve()
        wiki = root / '.memvane/wiki'
        cfg = expanded(project, compile={'semanticDedup': {'enabled': False}})
        return data, project, root, wiki, cfg

    def _migrate_v1_public(self, root: Path, wiki: Path, cfg: dict) -> dict:
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            return pipeline.migrate_from_v1(
                root, wiki_root=wiki,
                reviews=verify.v1_reviews(root, cfg),
                verdicts=verify.v1_verdicts(root, cfg),
            )

    def _verify_records(self, root: Path) -> list[dict]:
        with pipeline.open_pipeline(root, readonly=True) as store:
            return store.verify_job_records()

    def test_has_open_wiki_work_detects_lifecycle_and_dedup(self):
        project = make_project(self.home, name='sync-open', dirname='sync-open', git=False)
        root = project.root.resolve()
        decision = {'state': 'candidate', 'projectRoot': str(root), 'collections': [{'role': 'wiki'}]}
        self.assertFalse(product_sync_worker._has_open_wiki_work(root))
        with mock.patch.dict(os.environ, {'QMD_SYNC_STATE_DIR': str(self.home / 'sync-lc-state')}):
            with mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}):
                self.assertEqual(workspace.request_lifecycle(decision, 'session_start'), 'recorded')
            self.assertTrue(product_sync_worker._has_open_wiki_work(root))
            claimed = workspace.claim_lifecycle(root)
            self.assertTrue(product_sync_worker._has_open_wiki_work(root))
            workspace.claim_lifecycle(root, ack=claimed)
            self.assertFalse(product_sync_worker._has_open_wiki_work(root))
        with pipeline.open_pipeline(root) as store:
            store.enqueue_dedup_pair('concepts/a.md', 'concepts/b.md', 0.9,
                                     {'pageA': 'concepts/a.md', 'pageB': 'concepts/b.md', 'score': 0.9})
        self.assertTrue(product_sync_worker._has_open_wiki_work(root))

    def test_sync_wakes_a_parked_replacement_only_after_the_cli_is_available(self):
        from memvane.wiki.engines import api as engines

        data, _project, root, wiki, cfg = self._v1_pending_replace('cli-path-change')
        self._migrate_v1_public(root, wiki, cfg)
        engines.set_extractor_cli('claude', phase='verify')
        with_cli, without_cli = self.tmp / 'cli-present', self.tmp / 'cli-absent'
        with_cli.mkdir()
        without_cli.mkdir()
        executable = with_cli / 'claude'
        log = self.tmp / 'cli-wake-calls'
        executable.write_text('#!/bin/sh\n'
                              'printf "verify\\n" >> "$FIXTURE_VERIFY_CALLS"\n'
                              f"printf '%s\\n' '{json.dumps(PASS)}'\n", encoding='utf-8')
        executable.chmod(0o700)
        env = {'MEMVANE_EXTRACTOR_CLAUDE_BIN': '', 'QMD_EXTRACTOR_CLAUDE_BIN': '',
               'FIXTURE_VERIFY_CALLS': str(log)}
        decision = {'projectRoot': str(root)}
        with mock.patch.dict(os.environ, env), mock.patch.object(workspace, 'request_compile') as wake:
            os.environ['PATH'] = os.pathsep.join((str(without_cli), '/usr/bin', '/bin'))
            self.assertIsNone(engines.extractor_binary_identity('claude', root))
            for _ in range(2):
                verify.run(root, cfg, cfg['compile'])
            parked, = self._verify_records(root)
            self.assertEqual((parked['state'], parked['reason']), ('deferred', 'requeue_exhausted'))
            for _ in range(2):
                product_sync_worker._wake_capacity_jobs(decision, {}, None)
            wake.assert_not_called()
            with mock.patch.object(pipeline, 'open_pipeline', side_effect=OSError('fixture ledger read failed')):
                self.assertIsNone(verify.has_runnable_deferred_reviews(root, cfg))
                product_sync_worker._wake_capacity_jobs(decision, {}, None)
            wake.assert_called_once()
            wake.reset_mock()
            self.assertFalse(log.exists())
            with pipeline.open_pipeline(root, readonly=True) as store:
                self.assertEqual(store.job_blob('verify', parked['jobId']).decode(), data['pendingBytes'])

            os.environ['PATH'] = os.pathsep.join((str(with_cli), '/usr/bin', '/bin'))
            product_sync_worker._wake_capacity_jobs(decision, {}, None)
            wake.assert_called_once_with(root, (decision, {}), owner=None)
            worker_env = {'PATH': os.pathsep.join((str(without_cli), '/usr/bin', '/bin'))}
            with mock.patch.dict(os.environ, worker_env):
                verify.run(root, cfg, cfg['compile'])
            self.assertEqual(self._verify_records(root)[0]['state'], 'deferred')
            product_sync_worker._wake_capacity_jobs(decision, {}, None)
            self.assertEqual(wake.call_count, 1)
            for _ in range(2):
                verify.run(root, cfg, cfg['compile'])
                product_sync_worker._wake_capacity_jobs(decision, {}, None)
            self.assertEqual(wake.call_count, 1)
        self.assertEqual(log.read_text().splitlines(), ['verify'])
        settled, = self._verify_records(root)
        self.assertEqual((settled['jobId'], settled['state'], settled['reason']),
                         (parked['jobId'], 'done', 'verified'))

    def test_has_open_wiki_work_tracks_v1_pending_replace_across_source_errors_and_recovery(self):
        real_resolve, real_stat = Path.resolve, Path.stat

        def patch_resolve(source_file: Path):
            def fail_resolve(path_obj, *args, **kwargs):
                if path_obj.name == source_file.name and path_obj.parent.name == 'docs':
                    raise OSError(errno.EIO, 'transient resolve failure')
                return real_resolve(path_obj, *args, **kwargs)
            return mock.patch.object(Path, 'resolve', autospec=True, side_effect=fail_resolve)

        def patch_stat(source_file: Path):
            def fail_stat(path_obj, *args, **kwargs):
                if path_obj == source_file:
                    raise PermissionError(errno.EACCES, 'transient stat denied')
                return real_stat(path_obj, *args, **kwargs)
            return mock.patch.object(Path, 'stat', autospec=True, side_effect=fail_stat)

        # 1. Real v1.1.0 writer -> current public migration/verify -> sync wake across EIO and EACCES.
        for label, patch_factory in (('resolve-eio', patch_resolve), ('stat-eacces', patch_stat)):
            with self.subTest(error=label):
                data, _project, root, wiki, cfg = self._v1_pending_replace(label)
                pending_file = root / data['pendingPath']
                source_file = (root / 'docs/alpha.md').resolve()
                card_path = wiki / 'concepts/alpha.md'
                live_before = card_path.read_text(encoding='utf-8')
                self.assertTrue(pending_file.is_file())
                self.assertTrue(product_sync_worker._has_open_wiki_work(root))

                with patch_factory(source_file):
                    self._migrate_v1_public(root, wiki, cfg)
                self.assertFalse(pending_file.exists())
                self.assertFalse(pipeline.needs_v1_migration(root, wiki_root=wiki))
                recs = self._verify_records(root)
                self.assertEqual(len(recs), 1)
                self.assertEqual((recs[0]['state'], recs[0]['reason'], recs[0]['payload']['kind']),
                                 ('queued', 'source_unknown', 'replace'))
                self.assertEqual(recs[0]['payload']['expectedTargetHash'], data['expectedTargetHash'])
                with pipeline.open_pipeline(root, readonly=True) as store:
                    self.assertEqual(store.job_blob('verify', recs[0]['jobId']).decode('utf-8'), data['pendingBytes'])
                self.assertTrue(product_sync_worker._has_open_wiki_work(root))

                # While the source read error persists, verify holds with 0 calls and sync keeps waking.
                fake = FakeEngines({'verify': PASS}).install(self)
                with patch_factory(source_file):
                    verify.run(root, cfg, cfg['compile'])
                self.assertEqual(len(fake.calls), 0)
                held = self._verify_records(root)
                self.assertEqual((held[0]['state'], held[0]['reason']), ('queued', 'source_unknown'))
                self.assertEqual(card_path.read_text(encoding='utf-8'), live_before)
                with pipeline.open_pipeline(root, readonly=True) as store:
                    self.assertEqual(store.job_blob('verify', held[0]['jobId']).decode('utf-8'), data['pendingBytes'])
                self.assertTrue(product_sync_worker._has_open_wiki_work(root))

                # Once source recovers, verify processes the replacement and sync stops waking.
                verify.run(root, cfg, cfg['compile'])
                self.assertEqual(len(fake.calls), 1)
                updated_text = card_path.read_text(encoding='utf-8')
                self.assertIn('Updated replacement summary.', updated_text)
                self.assertIn('\nstatus: verified\n', updated_text)
                done = self._verify_records(root)
                self.assertEqual((done[0]['state'], done[0]['reason']), ('done', 'verified'))
                self.assertFalse(product_sync_worker._has_open_wiki_work(root))

        # 2. Control: source changed while held -> verify closes stale_revision (0 calls) and sync stops waking.
        data, _project, root, wiki, cfg = self._v1_pending_replace('stale-after-hold')
        source_file = (root / 'docs/alpha.md').resolve()
        with patch_resolve(source_file):
            self._migrate_v1_public(root, wiki, cfg)
        self.assertTrue(product_sync_worker._has_open_wiki_work(root))
        source_file.write_text('Source changed after hold.\n', encoding='utf-8')
        fake_stale = FakeEngines({'verify': PASS}).install(self)
        verify.run(root, cfg, cfg['compile'])
        self.assertEqual(len(fake_stale.calls), 0)
        self.assertEqual((self._verify_records(root)[0]['state'], self._verify_records(root)[0]['reason']),
                         ('done', 'stale_revision'))
        self.assertFalse(product_sync_worker._has_open_wiki_work(root))

        # 3. Negative controls on real v1.1.0 writer: stale/missing/outside_root drop row -> sync does not wake.
        for kind in ('stale', 'missing', 'outside_root'):
            with self.subTest(control=kind):
                _data, _project, root, wiki, cfg = self._v1_pending_replace(f'control-{kind}')
                src = root / 'docs/alpha.md'
                if kind == 'stale':
                    src.write_text('Changed before cutover.\n', encoding='utf-8')
                elif kind == 'missing':
                    src.unlink()
                else:
                    outside = (self.tmp / f'outside-{kind}.md').resolve()
                    outside.write_text('outside content\n', encoding='utf-8')
                    src.unlink()
                    src.symlink_to(outside)
                self._migrate_v1_public(root, wiki, cfg)
                self.assertEqual(self._verify_records(root), [])
                self.assertFalse(product_sync_worker._has_open_wiki_work(root))
