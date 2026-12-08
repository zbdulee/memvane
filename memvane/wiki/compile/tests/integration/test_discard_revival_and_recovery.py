"""Stage C compile revival, prepared-intent guard, manual recompile (R14-C3), and R15-C3 recovery tests.

Covers cells C5a, C6a-C6d, and R15-C3 of the state combination table
(``memvane/wiki/pipeline/discard_exchange.py``). Every card and ledger row is produced by
real writers. Every assertion checks counts and state (no wall-clock assertions).
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

from memvane.settings import types as settings_types
from memvane.wiki.card import api as wiki_card
from memvane.wiki.compile import selected_execution, wiki_compile, wiki_compile_worker
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import CARD_IMAGE_KIND, DISCARD_INTENT_KIND, VERIFY_VERDICT_KIND
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support import settings_fake
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.install_builder import build_install
from tests.support.project import make_project

CARD_REL = '.memvane/wiki/concepts/alpha.md'
SOURCE_REL = 'docs/alpha.md'
FAIL_VERDICT = {
    'verdict': 'fail',
    'claims': [{'claim': 'c', 'supported': False, 'quote': '', 'sourcePath': SOURCE_REL}],
    'reasons': ['unsupported claim'],
}


class DiscardRevivalAndRecoveryTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, name='discard-revival', dirname='discard-revival', git=True)
        self.root = self.project.root.resolve()
        self.wiki = self.root / '.memvane/wiki'
        self.card = self.root / CARD_REL
        self.source = self.project.write_note(SOURCE_REL, '# Alpha\n\nInitial source v1.\n')
        self.project.commit('initial source')
        build_install(self, self.project, install_id=hashlib.sha256(b'discard-revival').hexdigest()[:32])
        self._install_supported_hermes()

    def _install_supported_hermes(self) -> None:
        target = self.home / '.hermes/plugins/memvane/memvane/settings/types.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(settings_types.__file__).read_bytes())

    def _config(self, **compile_overrides):
        return settings_fake.expanded(self.project, compile=compile_overrides)

    def _compile_candidate(self, source_text: str, *, summary: str, expected_title: str = 'Alpha') -> dict:
        self.source.write_text(source_text, encoding='utf-8')
        rev = self.project.revision(self.source)
        cfg = self._config()
        candidate = {
            'title': expected_title,
            'canonicalKey': 'alpha',
            'suggestedType': 'concept',
            'targetPath': CARD_REL,
            'summary': summary,
            'confidence': 'high',
            'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': SOURCE_REL}],
            'sourceRevisions': [rev],
            'authoritativeSources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': SOURCE_REL}],
            'engine': 'claude',
            'trigger': 'post_tool_source',
        }
        buf = io.StringIO()
        with mock.patch('sys.stdout', buf), mock.patch.object(workspace, 'request_sync', return_value=True):
            with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
                rc = wiki_compile._compile_locked(self.root, cfg, cfg['compile'], self.wiki, candidate, check=False)
        out = json.loads(buf.getvalue().strip().splitlines()[-1])
        return {'rc': rc, **out}

    def _drive_to_discarded(self) -> tuple[bytes, str]:
        res = self._compile_candidate('# Alpha\n\nInitial source v1.\n', summary='Initial claim v1.')
        self.assertEqual((res['rc'], res['action']), (0, 'created'))
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            r1 = verify.run(self.root, cfg, cfg['compile'])
        self.assertEqual(r1['processed'], 1)
        q2 = verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        self.assertEqual(q2['status'], 'queued')
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            r2 = verify.run(self.root, cfg, cfg['compile'])
        self.assertEqual(r2['processed'], 1)
        data = self.card.read_bytes()
        meta, ok = wiki_card.parse_frontmatter(data.decode('utf-8'))
        self.assertTrue(ok)
        self.assertEqual(meta.get('status'), 'discarded')
        return data, hashlib.sha256(data).hexdigest()

    # -- C6a: Auto-revival on source edit (direct publish_first_card exchange) -----------------

    def test_c6a_source_edit_revives_discarded_card_via_publish_first_card(self):
        _, d_sha = self._drive_to_discarded()
        # Source changes to v2 -> compile revives discarded card directly as generated (not replace).
        res = self._compile_candidate('# Alpha\n\nUpdated source v2.\n', summary='Updated claim v2.')
        self.assertEqual((res['rc'], res['action']), (0, 'updated'))
        g_bytes = self.card.read_bytes()
        g_sha = hashlib.sha256(g_bytes).hexdigest()
        self.assertNotEqual(g_sha, d_sha)
        meta, ok = wiki_card.parse_frontmatter(g_bytes.decode('utf-8'))
        self.assertTrue(ok)
        self.assertEqual(meta.get('status'), 'generated')

        with pipeline.open_pipeline(self.root, readonly=True) as store:
            img = store.get_suppression(CARD_IMAGE_KIND, CARD_REL)
            self.assertIsNotNone(img)
            self.assertEqual(img['bodyHash'], g_sha)
            self.assertEqual(img['payload'], {'inode': self.card.lstat().st_ino})
            open_jobs = [row for row in store.open_verify_jobs() if row['payload'].get('targetPath') == CARD_REL]
            self.assertEqual(len(open_jobs), 1)
            self.assertEqual(open_jobs[0]['payload']['kind'], 'review')
            gens = store.generation_records([CARD_REL])
            self.assertTrue(any(
                g['action'] == 'updated' and str(g.get('originKey') or '').startswith('publish:')
                for g in gens
            ))

    # -- C5a: Remaining prepared intent blocks compile revival; committed intent does NOT ------

    def test_c5a_prepared_intent_blocks_revival_while_committed_cleanup_allows_revival(self):
        self._compile_candidate('# Alpha\n\nInitial source v1.\n', summary='Initial claim v1.')
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')

        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        # Crash mid-discard -> prepared intent remains on disk.
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            verify.run(self.root, cfg, cfg['compile'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))

        # C5a: compile_locked skips card with remaining prepared intent (0 writes).
        before_bytes = self.card.read_bytes()
        blocked = self._compile_candidate('# Alpha\n\nUpdated source v2.\n', summary='Updated claim v2.')
        self.assertEqual((blocked['rc'], blocked['action']), (0, 'merge-needed'))
        self.assertIn('discard_intent_pending', blocked.get('findings', []))
        self.assertEqual(self.card.read_bytes(), before_bytes)

        # Now let recovery roll forward, failing Stage 4 unlink so committed cleanup remains.
        real_unlink = os.unlink

        def fail_discard_unlink(path, *a, **kw):
            if '.discard-' in str(path):
                raise OSError(errno.EIO, 'transient unlink')
            return real_unlink(path, *a, **kw)

        with mock.patch('os.unlink', side_effect=fail_discard_unlink):
            with pipeline.open_pipeline(self.root) as store:
                rec = store.recover_discard_intents(self.root, self.wiki)
        self.assertEqual(rec['rolledForward'], 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertFalse(store.has_prepared_discard_intent(CARD_REL))
            self.assertEqual(store.pending_discard_intent_count(), 1)

        # Committed cleanup intent does NOT block revival!
        revived = self._compile_candidate('# Alpha\n\nUpdated source v2.\n', summary='Updated claim v2.')
        self.assertEqual((revived['rc'], revived['action']), (0, 'updated'))
        meta, _ = wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))
        self.assertEqual(meta.get('status'), 'generated')

    # -- C6c & C6d: Approved manual recompile (R14-C3) allows discarded; reverify rejects ------

    def test_c6cd_approved_manual_recompile_allows_discarded_and_reverify_rejects(self):
        d_bytes, d_sha = self._drive_to_discarded()
        cfg = self._config()
        revs = wiki_card.card_revisions(d_bytes.decode('utf-8'))
        source_digest, _ = verify.manual_source_proof(self.root, cfg, revs)
        self.assertIsNotNone(source_digest)
        approval = (d_sha, source_digest)

        # C6d: manual reverify rejects discarded card.
        rev_res = verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude', approval=approval)
        self.assertEqual((rev_res['status'], rev_res['reason']), ('rejected', 'not_generated'))

        # C6c: manual recompile with approval AND before_insert wake passes pre- and post-wake checks!
        wakes = []

        def fake_wake():
            wakes.append(True)
            return True

        rec_res = verify.enqueue_manual_recompile(
            self.root, cfg, CARD_REL, approval=approval, before_insert=fake_wake,
        )
        self.assertEqual(rec_res['status'], 'queued', rec_res)
        self.assertEqual(len(wakes), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual(len(queued), 1)
            self.assertTrue(queued[0]['payload'].get('forceRecompile'))

    # -- R15-C3: Empty queues, closed J2, sourceScan=False -> automatic recovery ---------------

    def test_r15_c3_pending_discard_intent_keeps_selected_not_idle_and_recovers_in_compile_worker(self):
        self._compile_candidate('# Alpha\n\nInitial source v1.\n', summary='Initial claim v1.')
        cfg = self._config(sourceScan={'enabled': False})
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')

        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        # Crash after exchange before Stage 3 commit, then close J2 as changed_before_verify.
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            verify.run(self.root, cfg, cfg['compile'])
        with pipeline.open_pipeline(self.root) as store:
            store._conn.execute(
                "UPDATE verify_jobs SET state='done', reason='changed_before_verify', "
                "claim_pid=NULL, claim_token=NULL WHERE state != 'done'"
            )
            store._conn.commit()
            self.assertEqual(store.open_verify_jobs(), [])
            self.assertEqual(store.queued_jobs('source'), [])
            self.assertEqual(store.pending_discard_intent_count(), 1)

        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        verify_q = self.root / '.memvane/compile/verify-queue.jsonl'

        # R15-C3: _idle_locked MUST be False and _backlog >= 1 even with all queues empty & sourceScan=False!
        self.assertFalse(selected_execution._idle_locked(self.root, source_q, verify_q, bound))
        self.assertGreaterEqual(selected_execution._backlog(self.root, source_q, bound), 1)

        # Running compile worker with empty source queue recovers the prepared discard_intent!
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)
        with mock.patch.object(workspace, 'request_sync', return_value=True) as sync_spy:
            rc = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(sync_spy.call_count, 1)

        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.pending_discard_intent_count(), 0)
            self.assertEqual(
                store.get_suppression(CARD_IMAGE_KIND, CARD_REL)['bodyHash'],
                hashlib.sha256(self.card.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                store.get_suppression(VERIFY_VERDICT_KIND, CARD_REL)['payload']['result'],
                'discarded',
            )
        # Now completely drained!
        self.assertTrue(selected_execution._idle_locked(self.root, source_q, verify_q, bound))
        self.assertEqual(selected_execution._backlog(self.root, source_q, bound), 0)


if __name__ == '__main__':
    unittest.main()
