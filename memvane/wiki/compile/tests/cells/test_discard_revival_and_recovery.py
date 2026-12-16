"""Stage C compile revival, prepared-intent guard, manual recompile (R14-C3), and R15-C3 recovery tests.

Covers cells C5a, C6a-C6d, and R15-C3 of the state combination table
(``memvane/wiki/pipeline/discard_exchange.py``). Every card and ledger row is produced by
real writers. Every assertion checks counts and state (no wall-clock assertions).
"""
from __future__ import annotations

import argparse
import errno
from functools import lru_cache
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from memvane.learning import api as learning
from memvane.settings import types as settings_types
from memvane.wiki.card import api as wiki_card
from memvane.wiki.compile import backfill_work, selected_execution, supersession, wiki_compile, wiki_compile_worker
from memvane.wiki.intake import api as wiki_intake
from memvane.wiki.lifecycle import api as wiki_lifecycle
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import (
    CAPACITY_ANSWER_KIND, CARD_IMAGE_KIND, DISCARD_IMAGE_LINK_KIND, DISCARD_INTENT_KIND,
    SOURCE_EXTRACTION_RESULT_KIND, VERIFY_VERDICT_KIND, source_result_key,
)
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support import settings_fake
from tests.support.case import FixtureCase, require_fixture_env, scaled
from tests.support.engines_fake import FakeEngines
from tests.support.install_builder import build_install
from tests.support.project import make_project

REPO_ROOT = Path(__file__).resolve().parents[5]
CARD_REL = '.memvane/wiki/concepts/alpha.md'
SOURCE_REL = 'docs/alpha.md'
FAIL_VERDICT = {
    'verdict': 'fail',
    'claims': [{'claim': 'c', 'supported': False, 'quote': '', 'sourcePath': SOURCE_REL}],
    'reasons': ['unsupported claim'],
}
PASS_VERDICT = {
    'verdict': 'pass',
    'claims': [{'claim': 'Updated claim', 'supported': True, 'quote': 'Updated source', 'sourcePath': SOURCE_REL}],
    'reasons': [],
}


@lru_cache(maxsize=2)
def _tagged_bundle(tag: str) -> Path:
    dest = Path(tempfile.mkdtemp(prefix=f'mv-stagec-compile-{tag}-', dir=require_fixture_env()))
    archive = subprocess.run(
        ['git', 'archive', tag, 'memvane', 'entry', 'package.json',
         'plugin.json', 'plugin.yaml', '.codex-plugin', '.claude-plugin'],
        cwd=REPO_ROOT, capture_output=True, timeout=scaled(30), check=True,
    )
    subprocess.run(['tar', '-xf', '-'], input=archive.stdout, cwd=dest, timeout=scaled(30), check=True)
    return dest


def _run_tagged_python(tag: str, script: str) -> dict:
    bundle = _tagged_bundle(tag)
    env = {**os.environ, 'PYTHONPATH': str(bundle)}
    proc = subprocess.run(
        [sys.executable, '-B', '-c', script],
        cwd=bundle, capture_output=True, text=True, env=env, timeout=scaled(30), check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert str(bundle) in str(out.get('source', '')), out
    return out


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
        from memvane.wiki.engines import api as engines

        called = []
        answers = iter(({'verdict': 'inconclusive', 'claims': [], 'reasons': ['not enough evidence']}, PASS_VERDICT))

        def invoke(_argv, data, _timeout, _root):
            answer = next(answers)
            called.append(answer['verdict'])
            identity = engines.planned_verify_invocation(data['engine'], data)
            return {**answer, '_qmd': {'verifyInvocation': identity}}, None, 0

        cfg = self._config()
        with mock.patch.object(engines, 'run_extractor', side_effect=invoke), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                second, = store.open_verify_jobs()
            self.assertEqual((second['payload']['_autoReverify']['j1'], called),
                             (open_jobs[0]['jobId'], ['inconclusive']))
            verify.run(self.root, cfg, cfg['compile'])
            verify.run(self.root, cfg, cfg['compile'])
        self.assertEqual(called, ['inconclusive', 'pass'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.open_verify_jobs(), [])
            self.assertEqual(store.verify_job(second['jobId'])['reason'], 'verified')
        self.assertEqual(wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))[0]['status'], 'verified')

    # -- P1-2 & C5a: Prepared intent defers worker before extraction; recovery revives S2 ------

    def test_c5a_p1_2_prepared_intent_defers_worker_with_zero_extractions_then_revives_s2(self):
        self._compile_candidate('# Alpha\n\nInitial source v1.\n', summary='Initial claim v1.')
        cfg = self._config(sourceScan={'enabled': False})
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')

        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        # Crash mid-discard -> prepared intent remains on disk; released v1.1.13 verifier closes J2.
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            verify.run(self.root, cfg, cfg['compile'])
        _run_tagged_python(
            'v1.1.13',
            f'import json; from pathlib import Path; from memvane.wiki.verify import api as verify; '
            f'cfg = {cfg!r}; res = verify.run(Path({str(self.root)!r}), cfg, cfg["compile"]); '
            f'print(json.dumps({{"source": verify.__file__, "res": res}}))',
        )
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))

        # Direct writer check: _compile_locked emits deferred (exit 1), never merge-needed (exit 0).
        before_bytes = self.card.read_bytes()
        deferred_direct = self._compile_candidate('# Alpha\n\nUpdated source v2.\n', summary='Updated claim v2.')
        self.assertEqual((deferred_direct['rc'], deferred_direct['action']), (1, 'deferred'))
        self.assertEqual(deferred_direct.get('reason'), 'discard_intent_pending')
        self.assertEqual(self.card.read_bytes(), before_bytes)

        # Real worker queue path (P1-2): S2 edit + pending refresh + queued source job.
        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        wiki_card.record_pending_refresh(self.root, SOURCE_REL, 'claude')
        with pipeline.open_pipeline(self.root) as store:
            store.append_jobs('source', [{
                'ts': '2026-07-04T00:05:00Z',
                'source': {'kind': 'file', 'collection': self.project.raw_name, 'path': SOURCE_REL},
                'engine': 'claude',
                'trigger': 'post_tool_source',
                'selectedRoute': workspace.route_identity(bound),
            }])

        extract_payload = {
            'candidates': [{
                'title': 'Alpha',
                'canonicalKey': 'alpha',
                'suggestedType': 'concept',
                'targetPath': CARD_REL,
                'summary': 'Updated claim v2.',
                'confidence': 'high',
                'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': SOURCE_REL}],
            }],
        }
        pass_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'Updated claim v2.', 'supported': True, 'quote': 'Updated source v2.',
                        'sourcePath': SOURCE_REL}],
            'reasons': [],
        }
        fake_revive = FakeEngines({'extract': extract_payload, 'verify': pass_verdict}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        # Pass 1: transient recovery I/O failure -> worker MUST defer BEFORE extraction (0 extract calls),
        # preserving BOTH the source job and S2's unresolved pending refresh!
        with mock.patch.object(store_cls, 'recover_discard_intents',
                               side_effect=OSError(errno.EIO, 'transient recovery io')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc1 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc1, 0)
        self.assertEqual([c['task'] for c in fake_revive.calls], [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.queued_jobs('source')), 1)
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))
        self.assertEqual(len(wiki_card.unresolved_pending_refreshes(self.root)), 1)

        # Pass 2: I/O recovers -> worker settles prepared intent, then revives S2 with 1 extract + 1 verify!
        with mock.patch.object(workspace, 'request_sync', return_value=True) as sync_spy:
            rc2 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc2, 0)
        self.assertEqual([c['task'] for c in fake_revive.calls], ['extract', 'verify'])
        self.assertGreaterEqual(sync_spy.call_count, 1)
        meta, ok = wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))
        self.assertTrue(ok)
        self.assertEqual(meta.get('status'), 'verified')
        self.assertEqual(wiki_card.unresolved_pending_refreshes(self.root), [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.pending_discard_intent_count(), 0)
            self.assertEqual(store.queued_jobs('source'), [])
            self.assertEqual(
                store.get_suppression(CARD_IMAGE_KIND, CARD_REL)['bodyHash'],
                hashlib.sha256(self.card.read_bytes()).hexdigest(),
            )

    def test_c5a_committed_cleanup_does_not_block_revival(self):
        self._compile_candidate('# Alpha\n\nInitial source v1.\n', summary='Initial claim v1.')
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        real_unlink = os.unlink

        def fail_discard_unlink(path, *a, **kw):
            if '.discard-' in str(path):
                raise OSError(errno.EIO, 'transient unlink')
            return real_unlink(path, *a, **kw)

        with mock.patch('os.unlink', side_effect=fail_discard_unlink), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertFalse(store.has_prepared_discard_intent(CARD_REL))
            self.assertEqual(store.pending_discard_intent_count(), 1)

        revived = self._compile_candidate('# Alpha\n\nUpdated source v2.\n', summary='Updated claim v2.')
        self.assertEqual((revived['rc'], revived['action']), (0, 'updated'))
        meta, _ = wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))
        self.assertEqual(meta.get('status'), 'generated')

    def test_review_p1_2_unrelated_source_compiles_while_discard_stays_prepared(self):
        # Card A comes from source A (docs/alpha.md) and retains an unsettled prepared discard_intent.
        self._compile_candidate('# Alpha\n\nInitial source A.\n', summary='Initial claim A.')
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
        with mock.patch.object(
            store_cls, '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            verify.run(self.root, cfg, cfg['compile'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))

        # Source B and its resulting card are independent of the prepared intent.
        source_b_rel = 'docs/beta.md'
        self.project.write_note(source_b_rel, '# Beta\n\nIndependent claim for beta.\n')
        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        wiki_card.record_pending_refresh(self.root, source_b_rel, 'claude')
        with pipeline.open_pipeline(self.root) as store:
            store.append_jobs('source', [{
                'ts': '2026-07-04T00:05:30Z',
                'source': {'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel},
                'engine': 'claude',
                'trigger': 'post_tool_source',
                'selectedRoute': workspace.route_identity(bound),
            }])

        extract_payload = {
            'candidates': [{
                'title': 'Beta',
                'canonicalKey': 'beta',
                'suggestedType': 'concept',
                'summary': 'Independent claim for beta.',
                'confidence': 'high',
                'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
            }],
        }
        pass_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'Independent claim for beta.', 'supported': True,
                        'quote': 'Independent claim for beta.', 'sourcePath': source_b_rel}],
            'reasons': [],
        }
        fake = FakeEngines({'extract': extract_payload, 'verify': pass_verdict}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        with mock.patch.object(store_cls, 'recover_discard_intents',
                               side_effect=OSError(errno.EIO, 'transient recovery io')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            self.assertEqual(wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound), 0)
        self.assertEqual([c['task'] for c in fake.calls], ['extract', 'verify'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source'), [])
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))
        self.assertEqual(wiki_card.unresolved_pending_refreshes(self.root), [])
        self.assertIn('status: verified', (self.card.parent / 'beta.md').read_text())

        from memvane.wiki.compile import selected_execution
        waiting = selected_execution._backlog(self.root, source_q, bound)
        real_lstat = os.lstat

        def unreadable(path, *args, **kwargs):
            if path == self.card:
                raise PermissionError(errno.EACCES, 'fixture intent target is unobservable')
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(os, 'lstat', unreadable), pipeline.open_pipeline(self.root) as store:
            for _ in range(2):
                store.recover_card_intents(self.root, self.card.parent.parent)
            self.assertEqual(store.pending_discard_intent_count(schedulable=True), 0)
        self.assertEqual(selected_execution._backlog(self.root, source_q, bound), waiting)

        with mock.patch.object(workspace, 'request_sync', return_value=True):
            self.assertEqual(wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound), 0)
        self.assertEqual([c['task'] for c in fake.calls], ['extract', 'verify'])
        self.assertIn('status: discarded', self.card.read_text())
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.pending_discard_intent_count(), 0)


    def test_c5a_concurrent_post_extract_discard_pending_defers_without_repeat_billing(self):
        # J1 fails so J2 is ready to crash into a prepared discard_intent concurrently during Source B extraction.
        self._compile_candidate('# Alpha\n\nInitial source A.\n', summary='Initial claim A.')
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
            self.assertFalse(store.has_prepared_discard_intent(CARD_REL))

        source_b_rel = 'docs/beta.md'
        self.project.write_note(source_b_rel, '# Beta\n\nConcurrent update for alpha.\n')
        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        wiki_card.record_pending_refresh(self.root, source_b_rel, 'claude')
        with pipeline.open_pipeline(self.root) as store:
            store.append_jobs('source', [{
                'ts': '2026-07-04T00:05:30Z',
                'source': {'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel},
                'engine': 'claude',
                'trigger': 'post_tool_source',
                'selectedRoute': workspace.route_identity(bound),
            }])

        extract_payload = {
            'candidates': [{
                'title': 'Alpha',
                'canonicalKey': 'alpha',
                'suggestedType': 'concept',
                'summary': 'Concurrent update for alpha.',
                'confidence': 'high',
                'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
            }],
        }
        pass_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'Concurrent update for alpha.', 'supported': True,
                        'quote': 'Concurrent update for alpha.', 'sourcePath': source_b_rel}],
            'reasons': [],
        }
        fake = FakeEngines({'extract': extract_payload, 'verify': FAIL_VERDICT}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        real_run_extractor = wiki_compile_worker.run_extractor
        raced = {'done': False}

        def extract_then_concurrent_discard_crash(*a, **kw):
            out = real_run_extractor(*a, **kw)
            if not raced['done']:
                raced['done'] = True
                # Concurrent J2 crashes after exchange before Stage 3 -> prepared intent appears post-extraction!
                with mock.patch.object(
                    store_cls, '_commit_discard_stage3',
                    side_effect=sqlite3.OperationalError('concurrent crash before stage3'),
                ):
                    verify.run(self.root, cfg, cfg['compile'])
            return out

        # Pass 1: no prepared intent before extract -> extracts once -> concurrent prepared intent appears ->
        # writer emits deferred/discard_intent_pending -> job preserved with existing partialCompile=True
        # (and no new payload keys, keeping frozen-backfill binding unchanged).
        # Keep recover_discard_intents failing transiently so the piggybacked verify pass at the end of
        # Pass 1 does not immediately clear the newly created prepared intent before Pass 1.5 runs.
        with mock.patch.object(wiki_compile_worker, 'run_extractor',
                               side_effect=extract_then_concurrent_discard_crash), \
                mock.patch.object(store_cls, 'recover_discard_intents',
                                  side_effect=OSError(errno.EIO, 'transient recovery io')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc1 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc1, 0)
        self.assertTrue(raced['done'])
        self.assertEqual([c['task'] for c in fake.calls if c['task'] == 'extract'], ['extract'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual(len(queued), 1)
            payload = queued[0]['payload']
            source_id = queued[0]['jobId']
            self.assertIs(payload.get('partialCompile'), True)
            self.assertNotIn('_deferredDiscardTargets', payload)
            self.assertEqual(store.suppression_rows(CAPACITY_ANSWER_KIND), {})
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))
            # Frozen-backfill binding remains identical to v1.1.12/v1.1.13 (no new excluded keys).
            self.assertEqual(
                backfill_work._source_binding({'source': {'path': source_b_rel}, 'engine': 'claude'}),
                {'source': {'path': source_b_rel}, 'engine': 'claude'},
            )
        self.assertEqual(len(wiki_card.unresolved_pending_refreshes(self.root)), 1)

        # Pass 1.5 & 1.6: while recovery keeps failing transiently, project-wide pre-extract deferral
        # prevents ANY repeated extraction (0 extra extract calls across repeated retries!).
        for _ in range(2):
            with mock.patch.object(store_cls, 'recover_discard_intents',
                                   side_effect=OSError(errno.EIO, 'still failing')), \
                    mock.patch.object(workspace, 'request_sync', return_value=True):
                rc_wait = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
            self.assertEqual(rc_wait, 0)
        self.assertEqual([c['task'] for c in fake.calls if c['task'] == 'extract'], ['extract'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual([row['jobId'] for row in store.queued_jobs('source')], [source_id])

        # Pass 2: recovery succeeds and the saved extraction publishes Card A.
        fake2 = FakeEngines({'extract': extract_payload, 'verify': pass_verdict}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            rc2 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc2, 0)
        self.assertEqual([c['task'] for c in fake2.calls], ['verify'])
        meta, ok = wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))
        self.assertTrue(ok)
        self.assertEqual(meta.get('status'), 'verified')
        self.assertEqual(wiki_card.unresolved_pending_refreshes(self.root), [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.pending_discard_intent_count(), 0)
            self.assertEqual(store.queued_jobs('source'), [])

    def test_t44_partial_discard_wait_reopens_the_source_only_after_the_intent_settles(self):
        # Card A comes from source A (docs/alpha.md) and fails J1 so J2 can crash into prepared after C writes.
        self._compile_candidate('# Alpha\n\nInitial source A.\n', summary='Initial claim A.')
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
            self.assertFalse(store.has_prepared_discard_intent(CARD_REL))

        # Source B arrives via real sync/discovery enqueue (NO pending refresh!).
        source_b_rel = 'docs/beta.md'
        self.project.write_note(source_b_rel, '# Beta\n\nNew claim C from beta.\nUpdated claim A from beta.\n')
        enq = wiki_intake.enqueue_changed_sources(
            self.root, cfg,
            {self.project.raw_name: {'root': str(self.root), 'created': [source_b_rel], 'updated': []}},
            engine='claude',
        )
        self.assertEqual(enq['queued'], 1)
        self.assertEqual(wiki_card.unresolved_pending_refreshes(self.root), [])

        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        card_c = self.wiki / 'concepts/gamma.md'

        extract_payload = {
            'candidates': [
                {
                    'title': 'Gamma',
                    'canonicalKey': 'gamma',
                    'suggestedType': 'concept',
                    'summary': 'New claim C from beta.',
                    'confidence': 'high',
                    'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                },
                {
                    'title': 'Alpha',
                    'canonicalKey': 'alpha',
                    'suggestedType': 'concept',
                    'summary': 'Updated claim A from beta.',
                    'confidence': 'high',
                    'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                },
            ],
        }
        pass_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'New claim C from beta.', 'supported': True,
                        'quote': 'New claim C from beta.', 'sourcePath': source_b_rel}],
            'reasons': [],
        }

        real_compile_candidate = wiki_compile_worker.compile_candidate
        injected = {'done': False}

        def compile_c_then_crash_a(root, candidate, **kw):
            out = real_compile_candidate(root, candidate, **kw)
            if not injected['done'] and isinstance(out, dict) and out.get('action') == 'created':
                injected['done'] = True
                # Leave a real prepared discard_intent on Card A AFTER C is created and BEFORE A is written
                # (budget.verifyPerRun=1 with produced_targets=None claims only the oldest backlog row: Card A).
                FakeEngines({'verify': FAIL_VERDICT}).install(self)
                one_card_compile = {**cfg['compile'], 'budget': {**cfg['compile'].get('budget', {}), 'verifyPerRun': 1}}
                with mock.patch.object(
                    store_cls, '_commit_discard_stage3',
                    side_effect=sqlite3.OperationalError('crash after exchange on A'),
                ):
                    verify.run(self.root, cfg, one_card_compile)
                # Restore PASS verdict so piggybacked verify at end of Pass 1 verifies Card C!
                FakeEngines({'extract': extract_payload, 'verify': pass_verdict}).install(self)
            return out

        before_settlement = FakeEngines({'extract': extract_payload, 'verify': pass_verdict}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        # Pass 1: C is created & verified; A hits discard_wait -> job kept with partialCompile=True.
        with mock.patch.object(wiki_compile_worker, 'compile_candidate', side_effect=compile_c_then_crash_a), \
                mock.patch.object(store_cls, 'recover_discard_intents',
                                  side_effect=OSError(errno.EIO, 'transient recovery io')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc1 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc1, 0)
        self.assertEqual([call['task'] for call in before_settlement.calls], ['extract'])
        self.assertTrue(injected['done'])
        self.assertTrue(card_c.is_file())
        c_meta, c_ok = wiki_card.parse_frontmatter(card_c.read_text(encoding='utf-8'))
        self.assertTrue(c_ok)
        self.assertEqual(c_meta.get('status'), 'verified')
        self.assertNotIn('Updated claim A from beta.', self.card.read_text(encoding='utf-8'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual(len(queued), 1)
            payload = queued[0]['payload']
            self.assertIs(payload.get('partialCompile'), True)
            self.assertNotIn('_deferredDiscardTargets', payload)
            self.assertEqual(store.suppression_rows(CAPACITY_ANSWER_KIND), {})
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))

        # Pass 2: recovery settles A's prepared intent -> partialCompile bypasses already_compiled_revision
        # so Card A is updated & verified and the source queue drains completely!
        pass_a_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'Updated claim A from beta.', 'supported': True,
                        'quote': 'Updated claim A from beta.', 'sourcePath': source_b_rel}],
            'reasons': [],
        }
        after_settlement = FakeEngines({'extract': extract_payload, 'verify': pass_a_verdict}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            rc2 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc2, 0)
        # The job's CompileWork replays the paid answer after the intent settles.
        self.assertEqual([call['task'] for call in after_settlement.calls], ['verify'])
        a_text = self.card.read_text(encoding='utf-8')
        a_meta, a_ok = wiki_card.parse_frontmatter(a_text)
        self.assertTrue(a_ok)
        self.assertEqual(a_meta.get('status'), 'verified')
        self.assertIn('Updated claim A from beta.', a_text)
        c_meta2, c_ok2 = wiki_card.parse_frontmatter(card_c.read_text(encoding='utf-8'))
        self.assertTrue(c_ok2)
        self.assertEqual(c_meta2.get('status'), 'verified')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.pending_discard_intent_count(), 0)
            self.assertEqual(store.queued_jobs('source'), [])
            self.assertEqual(store.open_verify_jobs(), [])
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((receipt['payload']['source']['path'], receipt['payload']['outcome']),
                             (source_b_rel, 'cards_written'))

    def test_p2_2_failed_publish_finish_before_discard_wait_sets_partial_compile_and_completes_a(self):
        # Card A comes from source A (docs/alpha.md) and fails J1 so J2 can crash into prepared after C renames.
        self._compile_candidate('# Alpha\n\nInitial source A.\n', summary='Initial claim A.')
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
            self.assertFalse(store.has_prepared_discard_intent(CARD_REL))

        # Source B arrives via real sync/discovery enqueue (NO pending refresh!).
        source_b_rel = 'docs/beta.md'
        self.project.write_note(source_b_rel, '# Beta\n\nNew claim C from beta.\nUpdated claim A from beta.\n')
        enq = wiki_intake.enqueue_changed_sources(
            self.root, cfg,
            {self.project.raw_name: {'root': str(self.root), 'created': [source_b_rel], 'updated': []}},
            engine='claude',
        )
        self.assertEqual(enq['queued'], 1)
        self.assertEqual(wiki_card.unresolved_pending_refreshes(self.root), [])

        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        card_c = self.wiki / 'concepts/gamma.md'

        extract_payload = {
            'candidates': [
                {
                    'title': 'Gamma',
                    'canonicalKey': 'gamma',
                    'suggestedType': 'concept',
                    'summary': 'New claim C from beta.',
                    'confidence': 'high',
                    'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                },
                {
                    'title': 'Alpha',
                    'canonicalKey': 'alpha',
                    'suggestedType': 'concept',
                    'summary': 'Updated claim A from beta.',
                    'confidence': 'high',
                    'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                },
            ],
        }
        pass_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'New claim C from beta.', 'supported': True,
                        'quote': 'New claim C from beta.', 'sourcePath': source_b_rel}],
            'reasons': [],
        }

        real_compile_candidate = wiki_compile_worker.compile_candidate
        injected = {'c_failed_finish': False, 'a_crashed': False}

        def compile_c_fail_finish_then_crash_a(root, candidate, **kw):
            if not injected['c_failed_finish'] and candidate.get('canonicalKey') == 'gamma':
                injected['c_failed_finish'] = True
                # The writer renames C but cannot finish its publish transaction.
                buf = io.StringIO()
                with mock.patch('sys.stdout', buf), \
                        mock.patch.object(
                            store_cls, 'finish_publish_txn',
                            side_effect=sqlite3.OperationalError('transient finish_publish_txn error'),
                        ), \
                        mock.patch.object(workspace, 'request_sync', return_value=True), \
                        workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
                    rc_c = wiki_compile._compile_locked(self.root, cfg, cfg['compile'], self.wiki, candidate)
                self.assertEqual(rc_c, 1)
                result = json.loads(buf.getvalue().strip())
                self.assertEqual(result.get('action'), 'write-failed')
                self.assertTrue(card_c.is_file(), 'Card C file rename must succeed before finish_publish_txn fails')

                # Leave a real prepared discard_intent on Card A AFTER C's rename and BEFORE A writes
                # (verifyPerRun=1 with produced_targets=None claims only the oldest backlog row: Card A).
                injected['a_crashed'] = True
                FakeEngines({'verify': FAIL_VERDICT}).install(self)
                one_card_compile = {**cfg['compile'], 'budget': {**cfg['compile'].get('budget', {}), 'verifyPerRun': 1}}
                with mock.patch.object(
                    store_cls, '_commit_discard_stage3',
                    side_effect=sqlite3.OperationalError('crash after exchange on A'),
                ):
                    verify.run(self.root, cfg, one_card_compile)
                # Restore PASS verdict so piggybacked verify at end of Pass 1 verifies Card C!
                FakeEngines({'extract': extract_payload, 'verify': pass_verdict}).install(self)
                return result
            return real_compile_candidate(root, candidate, **kw)

        FakeEngines({'extract': extract_payload, 'verify': pass_verdict}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        # Pass 1: C pauses the sibling round. Verify recovers C's transaction
        # and verifies it while the source row and A's discard remain open.
        with mock.patch.object(wiki_compile_worker, 'compile_candidate',
                               side_effect=compile_c_fail_finish_then_crash_a), \
                mock.patch.object(store_cls, 'recover_discard_intents',
                                  side_effect=OSError(errno.EIO, 'transient recovery io')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc1 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc1, 0)
        self.assertTrue(injected['c_failed_finish'] and injected['a_crashed'])
        self.assertTrue(card_c.is_file())
        c_meta, c_ok = wiki_card.parse_frontmatter(card_c.read_text(encoding='utf-8'))
        self.assertTrue(c_ok)
        self.assertEqual(c_meta.get('status'), 'verified')
        self.assertNotIn('Updated claim A from beta.', self.card.read_text(encoding='utf-8'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual(len(queued), 1)
            payload = queued[0]['payload']
            self.assertIs(payload.get('partialCompile'), True)
            self.assertNotIn('_deferredDiscardTargets', payload)
            self.assertEqual(store.suppression_rows(CAPACITY_ANSWER_KIND), {})
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))
            cand_audits = store.query_audit('candidate')
            self.assertEqual(
                sum(a['payload'].get('action') == 'deferred'
                    and a['payload'].get('reason') == 'writer_retry_wait' for a in cand_audits), 1)
            self.assertFalse(any(a['payload'].get('action') == 'compile_failed' for a in cand_audits))

        # P16: both the pre-extract guard and a late lock-time refusal retain the saved answer.
        fake_wait = FakeEngines({'extract': extract_payload, 'verify': pass_verdict}).install(self)
        due = time.time() + 31

        def discard_audits():
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                return [row['payload'] for row in store.query_audit('candidate')
                        if row['payload'].get('reason') == 'discard_intent_pending']

        with mock.patch.object(store_cls, 'recover_discard_intents',
                               side_effect=OSError(errno.EIO, 'still failing')), \
                mock.patch.object(workspace, 'request_sync', return_value=True), \
                mock.patch.object(time, 'time', return_value=due):
            rc_wait = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
            late = discard_audits()
            self.assertEqual(sum(row.get('targetPath') == CARD_REL for row in late), 1)
            for _ in range(3):
                self.assertEqual(wiki_compile_worker._main_locked(
                    args, self.root, cfg, cfg['compile'], source_q, bound, recovered=True), 0)
            after = discard_audits()
            self.assertEqual((len(after) - len(late), sum(row.get('targetPath') == CARD_REL for row in after)),
                             (3, 1))
        self.assertEqual(rc_wait, 0)
        self.assertEqual(fake_wait.calls, [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            current, = store.queued_jobs('source')
            self.assertEqual(current['jobId'], queued[0]['jobId'])
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))

        # Pass 2: recovery settles A's prepared intent -> partialCompile prevents already_compiled_revision
        # from consuming B despite verified C, so Card A is revived/updated & verified and queues drain!
        pass_a_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'Updated claim A from beta.', 'supported': True,
                        'quote': 'Updated claim A from beta.', 'sourcePath': source_b_rel}],
            'reasons': [],
        }
        fake2 = FakeEngines({'extract': extract_payload, 'verify': pass_a_verdict}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            rc2 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc2, 0)
        self.assertEqual([c['task'] for c in fake2.calls], ['verify'])
        a_text = self.card.read_text(encoding='utf-8')
        a_meta, a_ok = wiki_card.parse_frontmatter(a_text)
        self.assertTrue(a_ok)
        self.assertEqual(a_meta.get('status'), 'verified')
        self.assertIn('Updated claim A from beta.', a_text)
        c_meta2, c_ok2 = wiki_card.parse_frontmatter(card_c.read_text(encoding='utf-8'))
        self.assertTrue(c_ok2)
        self.assertEqual(c_meta2.get('status'), 'verified')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.pending_discard_intent_count(), 0)
            self.assertEqual(store.queued_jobs('source'), [])
            self.assertEqual(store.open_verify_jobs(), [])

    def test_post_extract_discard_wait_after_merge_needed_sets_partial_compile_and_completes_a(self):
        # Card A (from docs/alpha.md) fails J1 so J2 is ready; Card D (from docs/delta.md) is an unrelated card
        # whose explicit targetPath collision triggers real writer merge-needed without writing any card.
        self._compile_candidate('# Alpha\n\nInitial source A.\n', summary='Initial claim A.')
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')

        # Create unrelated Card D via real writer so Candidate 0 produces real merge-needed.
        delta_rel = 'docs/delta.md'
        delta_card_rel = '.memvane/wiki/concepts/delta.md'
        delta_src = self.project.write_note(delta_rel, '# Delta\n\nUnrelated delta note.\n')
        delta_rev = self.project.revision(delta_src)
        delta_cand = {
            'title': 'Delta', 'canonicalKey': 'delta', 'suggestedType': 'concept',
            'targetPath': delta_card_rel, 'summary': 'Unrelated delta summary.', 'confidence': 'high',
            'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': delta_rel}],
            'sourceRevisions': [delta_rev],
            'authoritativeSources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': delta_rel}],
            'engine': 'claude', 'trigger': 'post_tool_source',
        }
        buf_d = io.StringIO()
        with mock.patch('sys.stdout', buf_d), mock.patch.object(workspace, 'request_sync', return_value=True), \
                workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            rc_d = wiki_compile._compile_locked(self.root, cfg, cfg['compile'], self.wiki, delta_cand)
        self.assertEqual(rc_d, 0)

        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
            self.assertFalse(store.has_prepared_discard_intent(CARD_REL))

        # Source B arrives via real sync/discovery enqueue (NO pending refresh).
        source_b_rel = 'docs/beta.md'
        self.project.write_note(source_b_rel, '# Beta\n\nUpdated claim A from beta.\n')
        enq = wiki_intake.enqueue_changed_sources(
            self.root, cfg,
            {self.project.raw_name: {'root': str(self.root), 'created': [source_b_rel], 'updated': []}},
            engine='claude',
        )
        self.assertEqual(enq['queued'], 1)

        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        extract_payload = {
            'candidates': [
                {
                    # Explicit targetPath points to Card D with mismatched identity/source -> real merge-needed!
                    'title': 'Unrelated Gamma',
                    'canonicalKey': 'unrelated-gamma',
                    'suggestedType': 'concept',
                    'targetPath': delta_card_rel,
                    'summary': 'Conflicting candidate targeting delta.',
                    'confidence': 'high',
                    'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                },
                {
                    'title': 'Alpha',
                    'canonicalKey': 'alpha',
                    'suggestedType': 'concept',
                    'summary': 'Updated claim A from beta.',
                    'confidence': 'high',
                    'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                },
            ],
        }
        pass_a_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'Updated claim A from beta.', 'supported': True,
                        'quote': 'Updated claim A from beta.', 'sourcePath': source_b_rel}],
            'reasons': [],
        }

        real_compile_candidate = wiki_compile_worker.compile_candidate
        injected = {'merged': False}

        def compile_merge_needed_then_crash_a(root, candidate, **kw):
            out = real_compile_candidate(root, candidate, **kw)
            if not injected['merged'] and isinstance(out, dict) and out.get('action') == 'merge-needed':
                injected['merged'] = True
                FakeEngines({'verify': FAIL_VERDICT}).install(self)
                one_card_compile = {**cfg['compile'], 'budget': {**cfg['compile'].get('budget', {}), 'verifyPerRun': 1}}
                with mock.patch.object(
                    store_cls, '_commit_discard_stage3',
                    side_effect=sqlite3.OperationalError('crash after exchange on A'),
                ):
                    verify.run(self.root, cfg, one_card_compile)
                FakeEngines({'extract': extract_payload, 'verify': pass_a_verdict}).install(self)
            return out

        FakeEngines({'extract': extract_payload, 'verify': pass_a_verdict}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        # Pass 1: Candidate 0 returns merge-needed (passive audit only, 0 cards written); Candidate 1 hits
        # discard_wait -> post-extract discard_wait always sets partialCompile=True regardless of write outcomes.
        with mock.patch.object(wiki_compile_worker, 'compile_candidate',
                               side_effect=compile_merge_needed_then_crash_a), \
                mock.patch.object(store_cls, 'recover_discard_intents',
                                  side_effect=OSError(errno.EIO, 'transient recovery io')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc1 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc1, 0)
        self.assertTrue(injected['merged'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual(len(queued), 1)
            self.assertIs(queued[0]['payload'].get('partialCompile'), True)
            self.assertNotIn('_deferredDiscardTargets', queued[0]['payload'])
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))
            self.assertGreaterEqual(len(store.query_audit('merge_needed')), 1)

        # Pass 2: recovery settles A's prepared intent -> job completes, Card A is revived & verified, queue drains!
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            rc2 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc2, 0)
        a_text = self.card.read_text(encoding='utf-8')
        a_meta, a_ok = wiki_card.parse_frontmatter(a_text)
        self.assertTrue(a_ok)
        self.assertEqual(a_meta.get('status'), 'verified')
        self.assertIn('Updated claim A from beta.', a_text)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.pending_discard_intent_count(), 0)
            self.assertEqual(store.queued_jobs('source'), [])

    def _setup_split_source_b(self):
        self._compile_candidate('# Alpha\n\nInitial source A.\n', summary='Initial claim A.')
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
            self.assertFalse(store.has_prepared_discard_intent(CARD_REL))

        source_b_rel = 'docs/beta.md'
        self.project.write_note(source_b_rel, '# Beta\n\nNew claim C from beta.\nUpdated claim A from beta.\n')
        enq = wiki_intake.enqueue_changed_sources(
            self.root, cfg,
            {self.project.raw_name: {'root': str(self.root), 'created': [source_b_rel], 'updated': []}},
            engine='claude',
        )
        self.assertEqual(enq['queued'], 1)
        self.assertEqual(wiki_card.unresolved_pending_refreshes(self.root), [])

        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        card_c = self.wiki / 'concepts/gamma.md'
        card_orig = self.wiki / 'concepts/combined-beta.md'

        def extract_split_answer(payload, _argv):
            if 'split' not in payload:
                return {
                    'candidates': [{
                        'title': 'Combined Beta',
                        'canonicalKey': 'combined-beta',
                        'suggestedType': 'concept',
                        'summary': 'An oversized original covering Gamma and Alpha.',
                        'confidence': 'high',
                        'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                    }],
                }
            return {
                'candidates': [
                    {
                        'title': 'Gamma',
                        'canonicalKey': 'gamma',
                        'suggestedType': 'concept',
                        'summary': 'New claim C from beta.',
                        'confidence': 'high',
                        'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                    },
                    {
                        'title': 'Alpha',
                        'canonicalKey': 'alpha',
                        'suggestedType': 'concept',
                        'summary': 'Updated claim A from beta.',
                        'confidence': 'high',
                        'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': source_b_rel}],
                    },
                ],
            }

        def measure_for_split(text, _tokenizer=None, *, failure_fields=False):
            oversized = 'oversized original' in text
            result = {
                'size': 701 if oversized else 100,
                'budget': 700,
                'method': 'tokenizer',
                'fits': not oversized,
                'reason': 'over_budget' if oversized else None,
            }
            return (result, {}) if failure_fields else result

        def pass_verdict_by_card(payload, _argv):
            card_content = payload['card']['content']
            if 'title: "Gamma"' in card_content:
                return {
                    'verdict': 'pass',
                    'claims': [{'claim': 'New claim C from beta.', 'supported': True,
                                'quote': 'New claim C from beta.', 'sourcePath': source_b_rel}],
                    'reasons': [],
                }
            return {
                'verdict': 'pass',
                'claims': [{'claim': 'Updated claim A from beta.', 'supported': True,
                            'quote': 'Updated claim A from beta.', 'sourcePath': source_b_rel}],
                'reasons': [],
            }

        return (cfg, store_cls, bound, source_q, card_c, card_orig,
                extract_split_answer, measure_for_split, pass_verdict_by_card)

    def _run_inprocess_compile(self, cfg, root, candidate, *, final_reason=None, check=False):
        buf = io.StringIO()
        if check:
            with mock.patch('sys.stdout', buf), mock.patch.object(workspace, 'request_sync', return_value=True):
                rc = wiki_compile._compile_locked(root, cfg, cfg['compile'], self.wiki, candidate, check=True)
        else:
            with mock.patch('sys.stdout', buf), mock.patch.object(workspace, 'request_sync', return_value=True), \
                    workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
                rc = wiki_compile._compile_locked(
                    root, cfg, cfg['compile'], self.wiki, candidate, budget_final=final_reason,
                )
        lines = buf.getvalue().strip().splitlines()
        parsed = json.loads(lines[-1]) if lines else None
        discard_deferred = (
            rc == 1
            and isinstance(parsed, dict)
            and parsed.get('action') == 'deferred'
            and parsed.get('reason') == 'discard_intent_pending'
        )
        return rc, parsed, (parsed if ((rc == 0 and isinstance(parsed, dict)) or discard_deferred) else None)

    def test_split_writer_failed_publish_finish_before_discard_wait_sets_partial_compile_and_completes_a(self):
        # Card A comes from source A (docs/alpha.md) and fails J1 so J2 can crash into prepared after split C renames.
        (cfg, store_cls, bound, source_q, card_c, card_orig,
         extract_split_answer, measure_for_split, pass_verdict_by_card) = self._setup_split_source_b()
        injected = {'c_failed_finish': False, 'a_crashed': False}

        def inprocess_writer(root, candidate, *, final_reason=None, check=False):
            if (not check and final_reason == 'split_part_over_budget'
                    and not injected['c_failed_finish'] and candidate.get('canonicalKey') == 'gamma'):
                injected['c_failed_finish'] = True
                # The split writer renames C but cannot finish its publish transaction.
                buf = io.StringIO()
                with mock.patch('sys.stdout', buf), \
                        mock.patch.object(
                            store_cls, 'finish_publish_txn',
                            side_effect=sqlite3.OperationalError('transient split finish_publish_txn error'),
                        ), \
                        mock.patch.object(workspace, 'request_sync', return_value=True), \
                        workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
                    rc_c = wiki_compile._compile_locked(
                        root, cfg, cfg['compile'], self.wiki, candidate, budget_final=final_reason,
                    )
                self.assertEqual(rc_c, 1)
                result = json.loads(buf.getvalue().strip())
                self.assertEqual(result.get('action'), 'write-failed')
                self.assertTrue(card_c.is_file(), 'Split Card C rename must succeed before finish_publish_txn fails')

                # Leave a real prepared discard_intent on Card A before split part A writes.
                injected['a_crashed'] = True
                FakeEngines({'verify': FAIL_VERDICT}).install(self)
                one_card_compile = {**cfg['compile'], 'budget': {**cfg['compile'].get('budget', {}), 'verifyPerRun': 1}}
                with mock.patch.object(
                    store_cls, '_commit_discard_stage3',
                    side_effect=sqlite3.OperationalError('crash after exchange on A'),
                ):
                    verify.run(self.root, cfg, one_card_compile)
                FakeEngines({'extract': extract_split_answer, 'verify': pass_verdict_by_card}).install(self)
                return result
            return self._run_inprocess_compile(cfg, root, candidate, final_reason=final_reason, check=check)[2]

        fake1 = FakeEngines({'extract': extract_split_answer, 'verify': pass_verdict_by_card}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        # Pass 1: the split's dry run passes, then C pauses the sibling round.
        # Verify recovers and verifies C while A and the original stay unwritten.
        with mock.patch.object(learning, 'measure_card', side_effect=measure_for_split), \
                mock.patch.object(wiki_compile_worker, 'compile_candidate', side_effect=inprocess_writer), \
                mock.patch.object(store_cls, 'recover_discard_intents',
                                  side_effect=OSError(errno.EIO, 'transient recovery io')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc1 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc1, 0)
        self.assertTrue(injected['c_failed_finish'] and injected['a_crashed'])
        self.assertEqual([c['task'] for c in fake1.calls if c['task'] == 'extract'], ['extract', 'extract'])
        self.assertFalse(card_orig.exists(), 'Original fallback must not publish after discard_wait')
        self.assertTrue(card_c.is_file())
        c_meta, c_ok = wiki_card.parse_frontmatter(card_c.read_text(encoding='utf-8'))
        self.assertTrue(c_ok)
        self.assertEqual(c_meta.get('status'), 'verified')
        self.assertNotIn('Updated claim A from beta.', self.card.read_text(encoding='utf-8'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual(len(queued), 1)
            payload = queued[0]['payload']
            self.assertIs(payload.get('partialCompile'), True)
            self.assertNotIn('_deferredDiscardTargets', payload)
            self.assertEqual(store.suppression_rows(CAPACITY_ANSWER_KIND), {})
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))
            split_skips = [
                a['payload'] for a in store.query_audit('candidate')
                if a['payload'].get('action') == 'skipped' and a['payload'].get('reason') == 'split_not_writable'
            ]
            self.assertEqual(len(split_skips), 1)
            self.assertEqual(split_skips[0].get('writtenOriginals'), [])
            c_target = card_c.relative_to(self.root).as_posix()
            c_generations = store.generation_records([c_target])
            self.assertTrue(c_generations)

        # Pass 1.5: keep the same measured budget so the stored split remains in use.
        fake_wait = FakeEngines({'extract': extract_split_answer, 'verify': pass_verdict_by_card}).install(self)
        with mock.patch.object(learning, 'measure_card', side_effect=measure_for_split), \
                mock.patch.object(wiki_compile_worker, 'compile_candidate', side_effect=inprocess_writer), \
                mock.patch.object(store_cls, 'recover_discard_intents',
                               side_effect=OSError(errno.EIO, 'still failing')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc_wait = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc_wait, 0)
        self.assertEqual(fake_wait.calls, [])

        # Pass 2: recovery settles A's prepared intent -> partialCompile prevents already_compiled_revision
        # from consuming Source B despite verified C -> base+split resume updates & verifies A and drains queues!
        fake2 = FakeEngines({'extract': extract_split_answer, 'verify': pass_verdict_by_card}).install(self)
        with mock.patch.object(learning, 'measure_card', side_effect=measure_for_split), \
                mock.patch.object(wiki_compile_worker, 'compile_candidate', side_effect=inprocess_writer), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc2 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc2, 0)
        self.assertEqual([c['task'] for c in fake2.calls], ['verify'])
        a_text = self.card.read_text(encoding='utf-8')
        a_meta, a_ok = wiki_card.parse_frontmatter(a_text)
        self.assertTrue(a_ok)
        self.assertEqual(a_meta.get('status'), 'verified')
        self.assertIn('Updated claim A from beta.', a_text)
        c_meta2, c_ok2 = wiki_card.parse_frontmatter(card_c.read_text(encoding='utf-8'))
        self.assertTrue(c_ok2)
        self.assertEqual(c_meta2.get('status'), 'verified')
        self.assertFalse(card_orig.exists())
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.generation_records([c_target]), c_generations)
            self.assertEqual(store.pending_discard_intent_count(), 0)
            self.assertEqual(store.queued_jobs('source'), [])
            self.assertEqual(store.open_verify_jobs(), [])

    def test_split_dry_run_discard_wait_aborts_fallback_sets_partial_compile_and_completes_a(self):
        # Card A comes from source A (docs/alpha.md); X (Combined Beta) and C (Gamma) are distinct from A.
        (cfg, store_cls, bound, source_q, card_c, card_orig,
         extract_split_answer, measure_for_split, pass_verdict_by_card) = self._setup_split_source_b()
        injected = {'a_crashed': False}
        dry_run_checks = []
        fake1_holder = {}

        def extract_then_crash_a_before_dry_run(payload, argv):
            out = extract_split_answer(payload, argv)
            if 'split' in payload and not injected['a_crashed']:
                injected['a_crashed'] = True
                # Real J2 writer leaves prepared discard_intent on A after split answer returns
                # and BEFORE the second dry-run checks split parts [C, A].
                fake1_holder['fake'].responses['verify'] = FAIL_VERDICT
                one_card_compile = {**cfg['compile'], 'budget': {**cfg['compile'].get('budget', {}), 'verifyPerRun': 1}}
                with mock.patch.object(
                    store_cls, '_commit_discard_stage3',
                    side_effect=sqlite3.OperationalError('crash after exchange on A before dry-run'),
                ):
                    verify.run(self.root, cfg, one_card_compile)
                fake1_holder['fake'].responses['verify'] = pass_verdict_by_card
            return out

        def inprocess_writer(root, candidate, *, final_reason=None, check=False):
            rc, parsed, result = self._run_inprocess_compile(
                cfg, root, candidate, final_reason=final_reason, check=check,
            )
            if check:
                dry_run_checks.append((candidate.get('canonicalKey'), rc, parsed))
            return result

        fake1 = FakeEngines({'extract': extract_then_crash_a_before_dry_run, 'verify': pass_verdict_by_card}).install(self)
        fake1_holder['fake'] = fake1
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        # Pass 1: oversized X -> split [C, A] -> J2 leaves real prepared on A -> dry-run 1 (X) is written,
        # Dry-run 2 (A) names its blocked target. The worker aborts original fallback X and
        # preserves source B with partialCompile=True.
        with mock.patch.object(learning, 'measure_card', side_effect=measure_for_split), \
                mock.patch.object(wiki_compile_worker, 'compile_candidate', side_effect=inprocess_writer), \
                mock.patch.object(store_cls, 'recover_discard_intents',
                                  side_effect=OSError(errno.EIO, 'transient recovery io')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc1 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc1, 0)
        self.assertTrue(injected['a_crashed'])
        self.assertEqual([c['task'] for c in fake1.calls if c['task'] == 'extract'], ['extract', 'extract'])
        self.assertEqual(dry_run_checks, [
            ('combined-beta', 0, {'action': 'written', 'findings': []}),
            ('gamma', 0, {'action': 'written', 'findings': []}),
            ('alpha', 0, {'action': 'deferred', 'findings': ['discard_intent_pending'],
                          'targetPath': CARD_REL}),
        ])
        self.assertFalse(card_orig.exists(), 'Original fallback X must not publish when split dry-run hits discard_wait')
        self.assertFalse(card_c.exists(), 'Split C must not publish when dry-run hits discard_wait')
        self.assertNotIn('Updated claim A from beta.', self.card.read_text(encoding='utf-8'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual(len(queued), 1)
            payload = queued[0]['payload']
            self.assertIs(payload.get('partialCompile'), True)
            self.assertNotIn('_deferredDiscardTargets', payload)
            self.assertEqual(store.suppression_rows(CAPACITY_ANSWER_KIND), {})
            self.assertTrue(store.has_prepared_discard_intent(CARD_REL))
            cand_audits = [a['payload'] for a in store.query_audit('candidate')]
            self.assertTrue(any(
                a.get('action') == 'deferred' and a.get('reason') == 'discard_intent_pending'
                for a in cand_audits
            ))
            split_skips = [
                a for a in cand_audits
                if a.get('action') == 'skipped' and a.get('reason') == 'split_not_writable'
            ]
            self.assertEqual(len(split_skips), 1)
            self.assertEqual(split_skips[0].get('writtenOriginals'), [])

        # Pass 1.5: keep the same measured budget while A's discard remains pending.
        fake_wait = FakeEngines({'extract': extract_split_answer, 'verify': pass_verdict_by_card}).install(self)
        with mock.patch.object(learning, 'measure_card', side_effect=measure_for_split), \
                mock.patch.object(wiki_compile_worker, 'compile_candidate', side_effect=inprocess_writer), \
                mock.patch.object(store_cls, 'recover_discard_intents',
                               side_effect=OSError(errno.EIO, 'still failing')), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc_wait = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc_wait, 0)
        self.assertEqual(fake_wait.calls, [])

        # Pass 2: recovery settles A's prepared intent -> base+split resume publishes C & revives A, verifies both,
        # and drains source/verify/intent queues completely without publishing X.
        fake2 = FakeEngines({'extract': extract_split_answer, 'verify': pass_verdict_by_card}).install(self)
        with mock.patch.object(learning, 'measure_card', side_effect=measure_for_split), \
                mock.patch.object(wiki_compile_worker, 'compile_candidate', side_effect=inprocess_writer), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc2 = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc2, 0)
        self.assertEqual([c['task'] for c in fake2.calls], ['dedup', 'verify', 'verify'])
        a_text = self.card.read_text(encoding='utf-8')
        a_meta, a_ok = wiki_card.parse_frontmatter(a_text)
        self.assertTrue(a_ok)
        self.assertEqual(a_meta.get('status'), 'verified')
        self.assertIn('Updated claim A from beta.', a_text)
        c_text = card_c.read_text(encoding='utf-8')
        c_meta, c_ok = wiki_card.parse_frontmatter(c_text)
        self.assertTrue(c_ok)
        self.assertEqual(c_meta.get('status'), 'verified')
        self.assertIn('New claim C from beta.', c_text)
        self.assertFalse(card_orig.exists())
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.pending_discard_intent_count(), 0)
            self.assertEqual(store.queued_jobs('source'), [])
            self.assertEqual(store.open_verify_jobs(), [])

    def test_split_normal_fallback_records_written_originals_titles(self):
        (cfg, _store_cls, bound, source_q, _card_c, card_orig,
         extract_split_answer, measure_for_split, _pass_verdict_by_card) = self._setup_split_source_b()

        def extract_empty_split(payload, argv):
            if 'split' in payload:
                return {'candidates': []}
            return extract_split_answer(payload, argv)

        def inprocess_writer(root, candidate, *, final_reason=None, check=False):
            return self._run_inprocess_compile(cfg, root, candidate, final_reason=final_reason, check=check)[2]

        pass_orig_verdict = {
            'verdict': 'pass',
            'claims': [{'claim': 'An oversized original covering Gamma and Alpha.', 'supported': True,
                        'quote': 'New claim C from beta.', 'sourcePath': 'docs/beta.md'}],
            'reasons': [],
        }
        FakeEngines({'extract': extract_empty_split, 'verify': pass_orig_verdict}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)

        with mock.patch.object(learning, 'measure_card', side_effect=measure_for_split), \
                mock.patch.object(wiki_compile_worker, 'compile_candidate', side_effect=inprocess_writer), \
                mock.patch.object(workspace, 'request_sync', return_value=True):
            rc = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc, 0)
        self.assertTrue(card_orig.is_file())
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source'), [])
            split_skips = [
                a['payload'] for a in store.query_audit('candidate')
                if a['payload'].get('action') == 'skipped' and a['payload'].get('reason') == 'split_empty'
            ]
            self.assertEqual(len(split_skips), 1)
            self.assertEqual(split_skips[0].get('writtenOriginals'), ['Combined Beta'])

    def test_p2_4_ambiguous_absent_temp_settlement_then_revival_verify_and_source_retire(self):
        # 1. Real writer creates Card A (S, generated, card_image == S).
        self._compile_candidate('# Alpha\n\nInitial source A.\n', summary='Initial claim A.')
        s_sha = hashlib.sha256(self.card.read_bytes()).hexdigest()
        cfg = self._config()
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_cls = type(store)
        # 2. Crash after exchange before Stage 3 -> live == D, temp == S, prepared intent remains.
        with mock.patch.object(
            store_cls, '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash after exchange before stage3'),
        ):
            verify.run(self.root, cfg, cfg['compile'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            intent = store.suppression_rows(DISCARD_INTENT_KIND)[CARD_REL]['payload']
        temp_path = self.card.with_name(intent['tempName'])
        self.assertTrue(temp_path.is_file())
        # 3. Temp becomes absent before recovery -> recovery settles ambiguously without rolling forward!
        temp_path.unlink()
        d_bytes = self.card.read_bytes()
        d_ino = self.card.lstat().st_ino
        d_sha = hashlib.sha256(d_bytes).hexdigest()
        with pipeline.open_pipeline(self.root) as store:
            rec = store.recover_discard_intents(self.root, self.wiki)
            img = store.get_suppression(CARD_IMAGE_KIND, CARD_REL)
            link = store.get_suppression(DISCARD_IMAGE_LINK_KIND, CARD_REL)
        self.assertEqual((rec['rolledForward'], rec['settledAmbiguous'], rec['deferred']), (0, 1, 0))
        # Safety: card_image remains S (unproved D is NOT promoted and unapproved deletion is blocked).
        self.assertEqual(img['bodyHash'], s_sha)
        self.assertIsNotNone(link)
        self.assertEqual((link['bodyHash'], link['payload']['toInode']), (d_sha, d_ino))
        self.assertFalse(pipeline.card_image_matches(
            self.root, self.card, self.card.read_text(encoding='utf-8'), retirement_wiki_root=self.wiki,
        ))

        # 4. Approved compile revival (D -> G) carries ownership via S->D link and consumes the link!
        revived = self._compile_candidate('# Alpha\n\nRevived source v2.\n', summary='Revived claim v2.')
        self.assertEqual((revived['rc'], revived['action']), (0, 'updated'))
        self.project.commit('revive source v2')
        g_sha = hashlib.sha256(self.card.read_bytes()).hexdigest()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.get_suppression(CARD_IMAGE_KIND, CARD_REL)['bodyHash'], g_sha)
            self.assertIsNone(store.get_suppression(DISCARD_IMAGE_LINK_KIND, CARD_REL))

        # 5. Approved verify (G -> V) promotes ownership to V!
        pass_v2 = {
            'verdict': 'pass',
            'claims': [{'claim': 'Revived claim v2.', 'supported': True,
                        'quote': 'Revived source v2.', 'sourcePath': SOURCE_REL}],
            'reasons': [],
        }
        FakeEngines({'verify': pass_v2}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        meta, ok = wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))
        self.assertTrue(ok)
        self.assertEqual(meta.get('status'), 'verified')
        v_sha = hashlib.sha256(self.card.read_bytes()).hexdigest()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.get_suppression(CARD_IMAGE_KIND, CARD_REL)['bodyHash'], v_sha)

        # 6. Delete source in git lineage -> real source-retire succeeds with ZERO held_ownership!
        deleted_rev = self.project.revision(self.source)['sha256']
        self.source.unlink()
        self.project.commit('delete alpha source')
        bound = workspace.selected(self.root)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            retire_out = wiki_lifecycle.retire_deleted_source(
                self.root, cfg, bound, self.project.raw_name, SOURCE_REL, deleted_rev,
            )
        self.assertEqual(retire_out['state'], 'retired')
        self.assertFalse(self.card.exists())

    # -- C6b: S2 settled -> S3 edit revives through real worker + verify + sync ----------------

    def test_c6b_settled_s2_revives_on_s3_edit_through_real_worker(self):
        self._drive_to_discarded()
        cfg = self._config(sourceScan={'enabled': False})
        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'

        # S2 edit settled via real supersession writer (simulating prior settled compile pass on S2).
        self.source.write_text('# Alpha\n\nIntermediate source s2.\n', encoding='utf-8')
        s2_rev = self.project.revision(self.source)
        outcomes = supersession.Outcomes(self.root, s2_rev, [], 1)
        supersession.record_after(
            self.root,
            {'source': {'kind': 'file', 'collection': self.project.raw_name, 'path': SOURCE_REL}, 'engine': 'claude'},
            s2_rev, bound, pipeline.audit_log(self.root, 'candidate'), outcomes, False,
        )
        self.assertTrue(supersession.recorded(self.root, s2_rev))

        # S3 edit bypasses S2 supersession and revives discarded card end-to-end (1 extract, 1 verify).
        self.source.write_text('# Alpha\n\nUpdated source s3.\n', encoding='utf-8')
        wiki_card.record_pending_refresh(self.root, SOURCE_REL, 'claude')
        with pipeline.open_pipeline(self.root) as store:
            store.append_jobs('source', [{
                'ts': '2026-07-04T00:06:00Z',
                'source': {'kind': 'file', 'collection': self.project.raw_name, 'path': SOURCE_REL},
                'engine': 'claude',
                'trigger': 'post_tool_source',
                'selectedRoute': workspace.route_identity(bound),
            }])
        fake = FakeEngines({
            'extract': {'candidates': [{
                'title': 'Alpha', 'canonicalKey': 'alpha', 'suggestedType': 'concept',
                'targetPath': CARD_REL, 'summary': 'Updated claim s3.', 'confidence': 'high',
                'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': SOURCE_REL}],
            }]},
            'verify': {
                'verdict': 'pass',
                'claims': [{'claim': 'Updated claim s3.', 'supported': True,
                            'quote': 'Updated source s3.', 'sourcePath': SOURCE_REL}],
                'reasons': [],
            },
        }).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)
        with mock.patch.object(workspace, 'request_sync', return_value=True) as sync_spy:
            rc = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc, 0)
        self.assertEqual([c['task'] for c in fake.calls], ['extract', 'verify'])
        self.assertGreaterEqual(sync_spy.call_count, 1)
        meta, ok = wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))
        self.assertTrue(ok)
        self.assertEqual(meta.get('status'), 'verified')
        self.assertEqual(wiki_card.unresolved_pending_refreshes(self.root), [])

    # -- C6c & C6d: Approved manual recompile end-to-end (R14-C3); reverify rejects ------------

    def _write_empty_automatic_result(self):
        cfg = self._config(sourceScan={'enabled': False})
        self.assertIsNotNone(wiki_card.record_pending_refresh(self.root, SOURCE_REL, 'claude'))
        fake = FakeEngines({'extract': {'candidates': []}}).install(self)
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)
        self.assertEqual(wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], queue,
                                                          workspace.selected(self.root)), 0)
        self.assertEqual([call['task'] for call in fake.calls], ['extract'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            key, row = next(iter(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).items()))
        self.assertEqual(row['payload']['outcome'], 'no_candidates')
        return key, row

    def test_c6cd_t45_approved_manual_recompile_replaces_the_automatic_receipt(self):
        key, original = self._write_empty_automatic_result()
        d_bytes, d_sha = self._drive_to_discarded()
        cfg = self._config(sourceScan={'enabled': False})
        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        revs = wiki_card.card_revisions(d_bytes.decode('utf-8'))
        source_digest, _ = verify.manual_source_proof(self.root, cfg, revs)
        self.assertIsNotNone(source_digest)
        approval = (d_sha, source_digest)
        revision, = revs
        self.assertEqual((key, original['bodyHash']), (source_result_key(revision), revision['sha256']))

        # C6d: manual reverify rejects discarded card with 0 paid calls.
        rev_res = verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude', approval=approval)
        self.assertEqual((rev_res['status'], rev_res['reason']), ('rejected', 'not_generated'))

        # C6c: manual recompile with approval AND before_insert wake passes pre- and post-wake checks,
        # then real compile worker + verify + sync recovers the discarded card to verified (1/1)!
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

        fake = FakeEngines({
            'extract': {'candidates': [{
                'title': 'Alpha', 'canonicalKey': 'alpha', 'suggestedType': 'concept',
                'targetPath': CARD_REL, 'summary': 'Recovered claim v1.', 'confidence': 'high',
                'sources': [{'kind': 'file', 'collection': self.project.raw_name, 'path': SOURCE_REL}],
            }]},
            'verify': {
                'verdict': 'pass',
                'claims': [{'claim': 'Recovered claim v1.', 'supported': True,
                            'quote': 'Initial source v1.', 'sourcePath': SOURCE_REL}],
                'reasons': [],
            },
        }).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)
        with mock.patch.object(workspace, 'request_sync', return_value=True) as sync_spy:
            rc = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc, 0)
        self.assertEqual([c['task'] for c in fake.calls], ['extract', 'verify'])
        self.assertGreaterEqual(sync_spy.call_count, 1)
        meta, ok = wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))
        self.assertTrue(ok)
        self.assertEqual(meta.get('status'), 'verified')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source'), [])
            results = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)
            self.assertEqual(list(results), [key])
            self.assertEqual(results[key]['payload']['outcome'], 'cards_written')
            self.assertEqual(
                store.get_suppression(CARD_IMAGE_KIND, CARD_REL)['bodyHash'],
                hashlib.sha256(self.card.read_bytes()).hexdigest(),
            )

    def test_approved_manual_recompile_replaces_the_card_without_calling_the_old_followup(self):
        from memvane.wiki.engines import api as engines

        self.assertEqual(self._compile_candidate('# Alpha\n\nInitial source v1.\n', summary='Old claim.')['action'],
                         'created')
        cfg = self._config(sourceScan={'enabled': False})
        bound = workspace.selected(self.root)

        def uncertain(_argv, payload, _timeout, _cwd):
            identity = engines.planned_verify_invocation(payload['engine'], payload)
            return {'verdict': 'inconclusive', 'claims': [], 'reasons': ['uncertain'],
                    '_qmd': {'verifyInvocation': identity}}, None, 0

        with mock.patch.object(engines, 'run_extractor', side_effect=uncertain) as paid:
            verify.run(self.root, cfg, cfg['compile'])
            paid.assert_called_once()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            prior, = store.open_verify_jobs()
            self.assertIn('_autoReverify', prior['payload'])
        self.source.write_text('# Alpha\n\nUpdated source v2.\n', encoding='utf-8')
        current = self.card.read_text(encoding='utf-8')
        revisions = wiki_card.card_revisions(current)
        source_digest, _ = verify.manual_source_proof(self.root, cfg, revisions)
        self.assertIsNotNone(source_digest)
        approved = verify.enqueue_manual_recompile(
            self.root, cfg, CARD_REL, approval=(hashlib.sha256(current.encode()).hexdigest(), source_digest))
        self.assertEqual(approved['status'], 'queued')

        fake = FakeEngines({'extract': {'candidates': [{
            'title': 'Alpha', 'canonicalKey': 'alpha', 'summary': 'Updated claim v2.',
        }]}, 'verify': PASS_VERDICT}).install(self)
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            self.assertEqual(wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], queue, bound), 0)
            verify.run(self.root, cfg, cfg['compile'])
        self.assertEqual([call['task'] for call in fake.calls], ['extract', 'verify'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.open_verify_jobs(), [])
            closed = store.verify_job(prior['jobId'])
            self.assertEqual(closed['state'], 'done')
            self.assertNotIn('_verdict', closed['payload'])
        self.assertEqual(wiki_card.parse_frontmatter(self.card.read_text(encoding='utf-8'))[0]['status'], 'verified')

    def test_t45_failed_manual_recompile_keeps_the_automatic_receipt_and_discard(self):
        key, original = self._write_empty_automatic_result()
        d_bytes, d_sha = self._drive_to_discarded()
        cfg = self._config(sourceScan={'enabled': False})
        revisions = wiki_card.card_revisions(d_bytes.decode('utf-8'))
        source_digest, _ = verify.manual_source_proof(self.root, cfg, revisions)
        rec = verify.enqueue_manual_recompile(self.root, cfg, CARD_REL, approval=(d_sha, source_digest),
                                              before_insert=lambda: True)
        self.assertEqual(rec['status'], 'queued', rec)
        fake = FakeEngines({'extract': {'wrongKey': []}}).install(self)
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)
        for _ in range(2):
            self.assertEqual(wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], queue,
                                                              workspace.selected(self.root)), 0)
        self.assertEqual(([call['task'] for call in fake.calls], self.card.read_bytes()), (['extract'], d_bytes))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND), {key: original})
            self.assertEqual((store.queued_jobs('source'), store.open_verify_jobs()), ([], []))

   
    # -- P2-2: ledger='unreadable' returns None (not 0) for idle/backlog -----------------------

    def test_p2_2_unreadable_ledger_returns_none_for_pending_discards_idle_and_backlog(self):
        bound = workspace.selected(self.root)
        self.assertIsNotNone(bound)
        source_q = self.root / '.memvane/compile/source-queue.jsonl'
        verify_q = self.root / '.memvane/compile/verify-queue.jsonl'
        db = pipeline.pipeline_db_path(self.root)
        db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db) as conn:
            conn.execute('CREATE TABLE foreign_only (x INT)')
        self.assertIsNone(selected_execution._pending_discard_intents(self.root))
        self.assertIsNone(selected_execution._backlog(self.root, source_q, bound))
        self.assertIsNone(selected_execution._idle_locked(self.root, source_q, verify_q, bound))

    # -- R15-C3: Empty queues, real v1.1.13 closed J2, sourceScan=False -> automatic recovery --

    def test_r15_c3_pending_discard_intent_keeps_selected_not_idle_and_recovers_in_compile_worker(self):
        self._compile_candidate('# Alpha\n\nInitial source v1.\n', summary='Initial claim v1.')
        cfg = self._config(sourceScan={'enabled': False})
        fake = FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')

        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        # Crash after exchange before Stage 3 commit, then real v1.1.13 verifier closes J2.
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            verify.run(self.root, cfg, cfg['compile'])
        _run_tagged_python(
            'v1.1.13',
            f'import json; from pathlib import Path; from memvane.wiki.verify import api as verify; '
            f'cfg = {cfg!r}; res = verify.run(Path({str(self.root)!r}), cfg, cfg["compile"]); '
            f'print(json.dumps({{"source": verify.__file__, "res": res}}))',
        )
        calls_before_recovery = len(fake.calls)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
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

        # Running compile worker with empty source queue recovers the prepared discard_intent (0 paid calls)!
        args = argparse.Namespace(cwd=str(self.root), json=False, flush_all=True)
        with mock.patch.object(workspace, 'request_sync', return_value=True) as sync_spy:
            rc = wiki_compile_worker._main_locked(args, self.root, cfg, cfg['compile'], source_q, bound)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.calls), calls_before_recovery)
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
