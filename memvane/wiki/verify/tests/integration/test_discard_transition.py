"""Stage C state-table regression tests: 2 consecutive negative reviews -> status: discarded.

Covers cells C1, C2, C3, C4a-C4e, C5b-C5d, and R15-C2 of the state combination table
(``memvane/wiki/pipeline/discard_exchange.py``). Every card and ledger row is produced by
real writers (including released ``v1.1.12`` and ``v1.1.13`` bundles via ``git archive``).
Every assertion checks counts and state (no wall-clock assertions).
"""
from __future__ import annotations

import errno
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from memvane.route import api as route_api
from memvane.settings import types as settings_types
from memvane.wiki.card import api as wiki_card
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import (
    CARD_IMAGE_KIND,
    DISCARD_INTENT_KIND,
    FENCE_GLOBAL_PUBLISH,
    UNOWNED_CARD_KIND,
    VERIFY_VERDICT_KIND,
)
from memvane.wiki.verify import api as verify
from memvane.wiki.verify import wiki_verify_worker as worker
from memvane.wiki.verify.tests.support import (
    CARD_REL,
    FAIL,
    HASH,
    INCONCLUSIVE,
    PASS,
    SOURCE,
    SOURCE_REL,
    VerifyCase,
    card_text,
)
from memvane.wiki.workspace import api as workspace
from tests.support.case import require_fixture_env, scaled

REPO_ROOT = Path(__file__).resolve().parents[5]


@lru_cache(maxsize=4)
def _tagged_bundle(tag: str) -> Path:
    dest = Path(tempfile.mkdtemp(prefix=f'mv-stagec-{tag}-', dir=require_fixture_env()))
    archive = subprocess.run(
        ['git', 'archive', tag, 'memvane', 'entry', 'package.json',
         'plugin.json', 'plugin.yaml', '.codex-plugin', '.claude-plugin'],
        cwd=REPO_ROOT, capture_output=True, timeout=scaled(30), check=True,
    )
    subprocess.run(['tar', '-x', '-C', str(dest)], input=archive.stdout, timeout=scaled(30), check=True)
    return dest


def _run_tagged_python(tag: str, code: str, env_extra: dict | None = None) -> dict:
    bundle = _tagged_bundle(tag)
    env = {**os.environ, 'PYTHONPATH': str(bundle), 'PYTHONDONTWRITEBYTECODE': '1', **(env_extra or {})}
    proc = subprocess.run(
        [sys.executable, '-B', '-c', code],
        cwd=bundle, env=env, capture_output=True, text=True, timeout=scaled(60), check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f'tagged {tag} failed ({proc.returncode}): {proc.stderr}\n{proc.stdout}')
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    if not Path(out['source']).is_relative_to(bundle):
        raise AssertionError(f'expected {tag} bundle source under {bundle}, got {out["source"]}')
    return out


class StageCDiscardTransitionTests(VerifyCase):
    def _publish_real_card(self, *, review: bool = True) -> tuple[bytes, dict]:
        """Publish a generated card through the real ``publish_first_card`` writer."""
        self.project.write_note(SOURCE_REL, SOURCE)
        rev = self.project.revision(self.source)
        rev_lines = 'sourceRevisions:\n' + '\n'.join('  - ' + item for item in wiki_card.dump_source_revisions([rev]))
        text = card_text('generated', source_hash=HASH, extra_fm=rev_lines)
        image = text.encode('utf-8')
        sources = [{'kind': 'file', 'path': SOURCE_REL, 'collection': self.project.raw_name}]
        job = {
            'ts': '2026-07-04T00:00:00Z',
            'kind': 'review',
            'targetPath': CARD_REL,
            'expectedTargetHash': hashlib.sha256(image).hexdigest(),
            'sources': sources,
            'sourceRevisions': [rev],
            'authoritativeSources': sources,
            'sourceHash': HASH,
            'engine': 'claude',
            'trigger': 'post_tool_source',
        }
        manifest = {
            'action': 'created', 'targetPath': CARD_REL, 'sourceHash': HASH,
            'status': 'generated', 'engine': 'claude',
        }
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            ok = verify.publish_first_card(
                self.root, self.root / '.memvane/wiki', job, image, review=review, manifest=manifest,
            )
        self.assertTrue(ok)
        return image, job

    def _enqueue_manual_review_row(self) -> dict:
        cfg = self.config()
        res = verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        self.assertEqual(res['status'], 'queued', res)
        return res

    def _install_hermes_bundle(self, types_bytes: bytes) -> Path:
        plugin = self.home / '.hermes/plugins/memvane'
        target = plugin / 'memvane/settings/types.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(types_bytes)
        return plugin

    def _suppressions(self, kind: str) -> dict:
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.suppression_rows(kind)

    def _discard_temps(self) -> list[Path]:
        if not self.card.parent.is_dir():
            return []
        return sorted(p for p in self.card.parent.iterdir() if p.name.startswith('.discard-'))

    # -- C1: Normal 2 consecutive negative reviews (current & tagged v1.1.12/v1.1.13 cards) ----

    def test_c1_two_consecutive_negatives_discard_and_settle_ownership(self):
        for second_verdict in (FAIL, INCONCLUSIVE):
            with self.subTest(second=second_verdict['verdict']):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                orig_bytes, _ = self._publish_real_card(review=True)
                fake1 = self.fake(FAIL)
                with mock.patch.object(worker, 'reindex_wiki') as reindex:
                    r1 = self.run_verify()
                self.assertEqual((r1['processed'], len(fake1.calls)), (1, 1))
                self.assert_status('generated')
                self.assertEqual(self.card.read_bytes(), orig_bytes)
                self.assertEqual(reindex.call_count, 0)
                v1 = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                self.assertEqual(v1['negativeStreak']['count'], 1)
                self.assertEqual(self.rows()[-1]['reason'], 'kept')

                self._enqueue_manual_review_row()
                fake2 = self.fake(second_verdict)
                with mock.patch.object(worker, 'reindex_wiki') as reindex:
                    r2 = self.run_verify()
                self.assertEqual((r2['processed'], len(fake2.calls)), (1, 1))
                self.assert_status('discarded')
                self.assertEqual(reindex.call_count, 1)
                self.assertEqual(self.rows()[-1]['reason'], 'discarded')
                self.assertEqual(self._discard_temps(), [])
                self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
                v2 = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                self.assertEqual(v2['result'], 'discarded')
                self.assertNotIn('negativeStreak', v2)
                d_bytes = self.card.read_bytes()
                self.assertEqual(
                    self._suppressions(CARD_IMAGE_KIND)[CARD_REL]['bodyHash'],
                    hashlib.sha256(d_bytes).hexdigest(),
                )
                self.assertEqual(
                    self._suppressions(CARD_IMAGE_KIND)[CARD_REL]['payload'],
                    {'inode': self.card.lstat().st_ino},
                )

    def test_c1_card_written_by_released_v1112_and_v1113_transitions_cleanly(self):
        for tag in ('v1.1.12', 'v1.1.13'):
            with self.subTest(tag=tag):
                self.setUp()
                self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
                self.project.write_note(SOURCE_REL, SOURCE)
                rev = self.project.revision(self.source)
                rev_lines = 'sourceRevisions:\n' + '\n'.join(
                    '  - ' + item for item in wiki_card.dump_source_revisions([rev])
                )
                text = card_text('generated', source_hash=HASH, extra_fm=rev_lines)
                script = '\n'.join([
                    'import hashlib, json',
                    'from pathlib import Path',
                    'from memvane.wiki.verify import api as verify',
                    'from memvane.wiki.workspace import api as ws',
                    f'root = Path({str(self.root)!r})',
                    f'img = {text!r}.encode("utf-8")',
                    f'rev = {rev!r}',
                    f'sources = [{{"kind":"file","path":{SOURCE_REL!r},"collection":{self.project.raw_name!r}}}]',
                    f'job = {{"ts":"2026-07-04T00:00:00Z","kind":"review","targetPath":{CARD_REL!r},'
                    '"expectedTargetHash":hashlib.sha256(img).hexdigest(),"sources":sources,'
                    '"sourceRevisions":[rev],"authoritativeSources":sources,'
                    f'"sourceHash":{HASH!r},"engine":"claude","trigger":"post_tool_source"}}',
                    f'manifest = {{"action":"created","targetPath":{CARD_REL!r},"sourceHash":{HASH!r},'
                    '"status":"generated","engine":"claude"}',
                    'with ws.card_write_lock(root), ws.mutation_lock(root):',
                    '    ok = verify.publish_first_card(root, root/".memvane/wiki", job, img, review=True, manifest=manifest)',
                    'assert ok',
                    'print(json.dumps({"source": verify.__file__}))',
                ])
                _run_tagged_python(tag, script)
                self.fake(FAIL)
                self.assertEqual(self.run_verify()['processed'], 1)
                self.assert_status('generated')
                self._enqueue_manual_review_row()
                self.fake(FAIL)
                with mock.patch.object(worker, 'reindex_wiki') as reindex:
                    self.assertEqual(self.run_verify()['processed'], 1)
                self.assert_status('discarded')
                self.assertEqual(reindex.call_count, 1)

    # -- C2: pass, mixed older bundles, redirect, official downgrade + re-upgrade ---------------

    def test_c2_older_host_bundle_and_redirect_block_streak_and_keep_generated(self):
        for tag in ('v1.1.12', 'v1.1.13'):
            with self.subTest(tag=tag):
                self.setUp()
                old_types = (_tagged_bundle(tag) / 'memvane/settings/types.py').read_bytes()
                self._install_hermes_bundle(old_types)
                self._publish_real_card(review=True)
                self.fake(FAIL)
                self.assertEqual(self.run_verify()['processed'], 1)
                self.assert_status('generated')
                v1 = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
                self.assertNotIn('negativeStreak', v1)
                self._enqueue_manual_review_row()
                self.fake(FAIL)
                self.assertEqual(self.run_verify()['processed'], 1)
                self.assert_status('generated')

        self.setUp()
        self._publish_real_card(review=True)
        self.fake(FAIL)
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.tmp / 'redirected-claude')}):
            self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

    def test_c2_pass_clears_streak_and_fingerprint_change_resets_to_count_1(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']['count'], 1)

        # Official bundle update/downgrade-reupgrade changes hostFingerprint -> resets to count=1.
        plugin_types = self.home / '.hermes/plugins/memvane/memvane/settings/types.py'
        plugin_types.write_bytes(plugin_types.read_bytes() + b'\n# official reinstall marker\n')
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        streak = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']
        self.assertEqual(streak['count'], 1)

        # pass clears streak immediately and promotes to verified.
        self._enqueue_manual_review_row()
        self.fake(PASS)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('verified')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

    # -- C3: replace, stale_revision, source_unknown, requeue_exhausted, DB error --------------

    def test_c3_stale_revision_preserves_streak_and_exhausted_clears_it(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.assertEqual(self.run_verify()['processed'], 1)
        j1_streak = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']
        self.assertEqual(j1_streak['count'], 1)

        # stale_revision during 2nd verify keeps negativeStreak + records publishHeld.
        self._enqueue_manual_review_row()
        orig_source = self.source.read_bytes()

        def mutate_source_during_verify(payload, argv):
            self.source.write_text('# Source edited mid-verify\n', encoding='utf-8')
            return FAIL

        self.fake(mutate_source_during_verify)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        v_stale = self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']
        self.assertEqual(v_stale['publishHeld'], 'source_changed_during_verify')
        self.assertEqual(v_stale['negativeStreak'], j1_streak)

        # Restore source and test DB error on streak commit -> queued/streak_write_failed, 0 repay.
        self.source.write_bytes(orig_source)
        self._enqueue_manual_review_row()
        fake_db = self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        with mock.patch.object(
            store_cls,
            'commit_negative_kept_and_finish',
            side_effect=sqlite3.OperationalError('db busy'),
        ):
            r_err = self.run_verify()
        self.assertEqual((r_err['processed'], len(fake_db.calls)), (0, 1))
        self.assertEqual(self.rows()[-1]['state'], 'queued')
        self.assertEqual(self.rows()[-1]['reason'], 'streak_write_failed')

        # Retry succeeds with 0 additional paid calls (uses saved _verdict) and resets count=1
        # because stale_revision inserted an intervening verify_jobs row after J1.
        r_retry = self.run_verify()
        self.assertEqual((r_retry['processed'], len(fake_db.calls)), (1, 1))
        self.assert_status('generated')
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']['count'], 1)

        # requeue_exhausted clears negativeStreak.
        self._enqueue_manual_review_row()
        j_id = self.rows()[-1]['job_id']
        with pipeline.open_pipeline(self.root) as store:
            store._conn.execute(
                "UPDATE verify_jobs SET state='claimed', claim_pid=999999, attempt_count=4 WHERE job_id=?",
                (j_id,),
            )
            store._conn.commit()
        with mock.patch.dict(os.environ, {'QMD_FORCE_DEAD_PIDS': '999999'}):
            self.run_verify()
        self.assertEqual(self.rows()[-1]['state'], 'dropped')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

    # -- C4a-C4e: Crash recovery, tagged verifier preemption, committed cleanup, exchange unsupported --

    def test_c4a_orphan_sweep_removes_only_aged_discarded_temp(self):
        self._publish_real_card(review=False)
        d_text = self.card.read_text(encoding='utf-8').replace('status: generated', 'status: discarded', 1)
        s_text = self.card.read_text(encoding='utf-8')
        orphan_d = self.card.with_name('.discard-orphan1.tmp')
        orphan_s = self.card.with_name('.discard-orphan2.tmp')
        orphan_d.write_text(d_text, encoding='utf-8')
        orphan_s.write_text(s_text, encoding='utf-8')
        old_ts = os.stat(orphan_d).st_mtime - 120.0
        os.utime(orphan_d, (old_ts, old_ts))
        os.utime(orphan_s, (old_ts, old_ts))
        self.run_verify()
        self.assertFalse(orphan_d.exists(), 'aged discarded orphan temp must be swept')
        self.assertTrue(orphan_s.exists(), 'non-discarded generated temp must be preserved')

    def test_c4b_prepared_crash_before_exchange_rolls_back(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        orig_bytes, _ = self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        # Crash right after prepared intent commit, before rename_exchange.
        with mock.patch('memvane.kernel.atomic_rename.rename_exchange', side_effect=OSError(errno.EIO, 'crash')):
            r = self.run_verify()
        self.assertEqual(r['processed'], 0)
        self.assert_status('generated')
        self.assertEqual(self.card.read_bytes(), orig_bytes)
        self.assertEqual(len(self._suppressions(DISCARD_INTENT_KIND)), 1)
        self.assertEqual(len(self._discard_temps()), 1)

        # Next run recovers prepared unexchanged intent -> rollback (temp unlinked, intent cleared),
        # then finishes J2 cleanly (0 extra paid calls).
        with pipeline.open_pipeline(self.root) as store:
            rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec['rolledBack'], rec['rolledForward']), (1, 0))
        self.assert_status('generated')
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

    def test_c4c_crash_after_exchange_preempted_by_released_v1113_verifier_rolls_forward(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        fake2 = self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        # Crash right after rename_exchange(S->D), before Stage 3 commit.
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3 commit'),
        ):
            r = self.run_verify()
        self.assertEqual((r['processed'], len(fake2.calls)), (0, 1))
        self.assert_status('discarded')
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND)[CARD_REL]['payload']['state'], 'prepared')
        d_bytes = self.card.read_bytes()
        d_sha = hashlib.sha256(d_bytes).hexdigest()

        # Released v1.1.13 verifier runs first and closes J2 as changed_before_verify.
        cfg = self.config()
        script = (
            'import json; from pathlib import Path; '
            'from memvane.wiki.verify import api as verify; '
            f'root = Path({str(self.root)!r}); cfg = {cfg!r}; '
            'res = verify.run(root, cfg, cfg["compile"]); '
            'print(json.dumps({"source": verify.__file__, "res": res}))'
        )
        _run_tagged_python('v1.1.13', script)
        self.assertEqual((self.rows()[-1]['state'], self.rows()[-1]['reason']), ('done', 'changed_before_verify'))
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND)[CARD_REL]['payload']['state'], 'prepared')

        # New worker recovers prepared intent independently of J2 state -> rolls forward + reindex!
        with mock.patch.object(worker, 'reindex_wiki') as reindex:
            self.run_verify()
        self.assertEqual(reindex.call_count, 1)
        self.assert_status('discarded')
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
        self.assertEqual(self._suppressions(CARD_IMAGE_KIND)[CARD_REL]['bodyHash'], d_sha)
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['result'], 'discarded')

    def test_c4d_committed_cleanup_retries_unlink_and_post_unlink_fsync_dir(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)

        # Fail Stage 4 unlink transiently -> Stage 3 committed, cleanup intent stays at target\njobId.
        real_unlink = os.unlink

        def fail_discard_unlink(path, *a, **kw):
            if '.discard-' in str(path):
                raise OSError(errno.EIO, 'transient unlink error')
            return real_unlink(path, *a, **kw)

        with mock.patch('os.unlink', side_effect=fail_discard_unlink):
            r = self.run_verify()
        self.assertEqual(r['processed'], 1)
        self.assert_status('discarded')
        intents = self._suppressions(DISCARD_INTENT_KIND)
        self.assertEqual(len(intents), 1)
        cleanup_key = next(iter(intents))
        self.assertIn('\n', cleanup_key)
        self.assertEqual(intents[cleanup_key]['payload']['state'], 'committed')
        self.assertEqual(len(self._discard_temps()), 1)

        # Next recovery: unlink succeeds, then fsync_dir fails -> committed intent STILL stays!
        with mock.patch('memvane.kernel.atomic_rename.fsync_dir',
                        side_effect=OSError(errno.EIO, 'fsync failed')):
            with pipeline.open_pipeline(self.root) as store:
                rec1 = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec1['cleaned'], rec1['deferred']), (0, 1))
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(len(self._suppressions(DISCARD_INTENT_KIND)), 1)

        # Next recovery: temp is already absent, fsync_dir runs and succeeds -> intent removed!
        with mock.patch('memvane.kernel.atomic_rename.fsync_dir') as fsync_spy:
            with pipeline.open_pipeline(self.root) as store:
                rec2 = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec2['cleaned'], rec2['deferred']), (1, 0))
        self.assertEqual(fsync_spy.call_count, 1)
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

    def test_c4e_exchange_unsupported_and_hosts_changed_close_kept_without_streak(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with mock.patch('memvane.kernel.atomic_rename.rename_exchange',
                        side_effect=OSError(errno.ENOTSUP, 'no exchange')):
            r = self.run_verify()
        self.assertEqual(r['processed'], 1)
        self.assert_status('generated')
        self.assertEqual(self.rows()[-1]['reason'], 'kept')
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

        # hosts_changed under lock -> done/kept without streak.
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with mock.patch.object(route_api, 'bundle_fingerprint', return_value='changed-under-lock'):
            r2 = self.run_verify()
        self.assertEqual(r2['processed'], 1)
        self.assert_status('generated')
        self.assertEqual(self.rows()[-1]['reason'], 'kept')
        self.assertNotIn('negativeStreak', self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload'])

    # -- C5b-C5d: Ambiguous rollback, user edit fail-closed, pruned J1 reset ------------------

    def test_c5b_ambiguous_prepared_rolls_back_to_generated(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        orig_bytes, _ = self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            self.run_verify()
        self.assert_status('discarded')
        # Mark unowned_card -> ambiguous prepared state must roll back D -> S(generated).
        with pipeline.open_pipeline(self.root) as store:
            store.set_suppression(UNOWNED_CARD_KIND, CARD_REL, 'x' * 64, {})
            rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec['rolledBack'], rec['rolledForward']), (1, 0))
        self.assert_status('generated')
        self.assertEqual(self.card.read_bytes(), orig_bytes)
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})

    def test_c5c_and_c5d_fenced_pruned_j1_and_live_mismatch(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()

        # C5d: 30-day retention pruned J1 -> next negative resets to count=1 (stays generated).
        j1_id = self.rows()[-1]['job_id']
        with pipeline.open_pipeline(self.root) as store:
            store._conn.execute('DELETE FROM verify_jobs WHERE job_id = ?', (j1_id,))
            store._conn.commit()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        self.assertEqual(self.run_verify()['processed'], 1)
        self.assert_status('generated')
        self.assertEqual(self._suppressions(VERIFY_VERDICT_KIND)[CARD_REL]['payload']['negativeStreak']['count'], 1)

        # Fenced publish keeps card generated and requeues without extra paid call.
        self._enqueue_manual_review_row()
        fake_fence = self.fake(FAIL)
        with pipeline.open_pipeline(self.root) as store:
            store.set_fence(FENCE_GLOBAL_PUBLISH, 'test-fence')
        r_fence = self.run_verify()
        self.assertEqual((r_fence['processed'], len(fake_fence.calls)), (0, 1))
        self.assertEqual(self.rows()[-1]['reason'], 'publish_fenced')
        self.assert_status('generated')
        with pipeline.open_pipeline(self.root) as store:
            store.clear_fence(FENCE_GLOBAL_PUBLISH)

    # -- R15-C2: Second discard on same target never overwrites prior committed cleanup -------

    def test_r15_c2_second_discard_preserves_prior_committed_cleanup_intent(self):
        self._install_hermes_bundle(Path(settings_types.__file__).read_bytes())
        self._publish_real_card(review=True)
        self.fake(FAIL)
        self.run_verify()
        self._enqueue_manual_review_row()
        self.fake(FAIL)
        real_unlink = os.unlink

        def fail_discard_unlink(path, *a, **kw):
            if '.discard-' in str(path):
                raise OSError(errno.EIO, 'transient unlink error')
            return real_unlink(path, *a, **kw)

        with mock.patch('os.unlink', side_effect=fail_discard_unlink):
            self.run_verify()
        self.assert_status('discarded')
        j2_intents = self._suppressions(DISCARD_INTENT_KIND)
        self.assertEqual(len(j2_intents), 1)
        j2_key = next(iter(j2_intents))
        j2_temp = self.card.with_name(j2_intents[j2_key]['payload']['tempName'])
        self.assertTrue(j2_temp.exists())

        # Card revives via real publish_first_card(expected_target_sha=D) while j2 cleanup is still pending!
        d_bytes = self.card.read_bytes()
        rev = self.project.revision(self.source)
        rev_lines = 'sourceRevisions:\n' + '\n'.join('  - ' + item for item in wiki_card.dump_source_revisions([rev]))
        g2_text = card_text('generated', source_hash='def456', extra_fm=rev_lines)
        g2_bytes = g2_text.encode('utf-8')
        sources = [{'kind': 'file', 'path': SOURCE_REL, 'collection': self.project.raw_name}]
        j3_job = {
            'ts': '2026-07-04T00:01:00Z', 'kind': 'review', 'targetPath': CARD_REL,
            'expectedTargetHash': hashlib.sha256(g2_bytes).hexdigest(),
            'sources': sources, 'sourceRevisions': [rev], 'authoritativeSources': sources,
            'sourceHash': 'def456', 'engine': 'claude', 'trigger': 'post_tool_source',
        }
        manifest = {'action': 'updated', 'targetPath': CARD_REL, 'sourceHash': 'def456',
                    'status': 'generated', 'engine': 'claude'}
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            ok = verify.publish_first_card(
                self.root, self.root / '.memvane/wiki', j3_job, g2_bytes,
                review=True, manifest=manifest, expected_target_sha=hashlib.sha256(d_bytes).hexdigest(),
            )
        self.assertTrue(ok)
        self.assert_status('generated')

        # Two more negatives (J3 -> J4) while unlink STILL fails transiently -> BOTH cleanup keys exist!
        with mock.patch('os.unlink', side_effect=fail_discard_unlink):
            self.fake(FAIL)
            self.run_verify()
            self._enqueue_manual_review_row()
            self.fake(FAIL)
            self.run_verify()
        self.assert_status('discarded')
        both_intents = self._suppressions(DISCARD_INTENT_KIND)
        self.assertEqual(len(both_intents), 2)
        self.assertIn(j2_key, both_intents)
        self.assertEqual(len(self._discard_temps()), 2)

        # Once transient I/O clears, recovery cleans BOTH J2 and J4 temps cleanly!
        with pipeline.open_pipeline(self.root) as store:
            rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual((rec['cleaned'], rec['deferred']), (2, 0))
        self.assertEqual(self._discard_temps(), [])
        self.assertEqual(self._suppressions(DISCARD_INTENT_KIND), {})


if __name__ == '__main__':
    unittest.main()
