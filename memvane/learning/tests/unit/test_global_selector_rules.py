"""Unit tests for pure global selector scheduling, batching, identity, and display-name rules."""
from __future__ import annotations

from datetime import timedelta, timezone
import unittest

from memvane.learning.context_learning import global_selector_rules as rules


class GlobalSelectorRulesTest(unittest.TestCase):
    def test_constants_pin_one_case_trigger_and_three_hour_interval(self):
        self.assertEqual(rules.MIN_FRESH_GOLD, 1)
        self.assertEqual(rules.CHECK_INTERVAL_SECONDS, 10800)
        self.assertEqual(rules.POLICY_SUMMARY, {
            'minFreshGold': 1, 'checkIntervalSeconds': 10800, 'idleRequired': True,
        })

    def test_completion_timestamp_and_local_date_display_preserve_internal_identity(self):
        # 2026-12-03T16:30:00+00:00 is 2026-12-04 in KST (+09:00) and 2026-12-03 in UTC.
        epoch = 1796315400.0
        iso = rules.format_completed_at(epoch)
        self.assertEqual(iso, '2026-12-03T16:30:00+00:00')
        cycle_id = 'global-' + 'a' * 20
        kst = timezone(timedelta(hours=9))
        self.assertEqual(rules.local_date_string(iso, tz=timezone.utc), '2026-12-03')
        self.assertEqual(rules.local_date_string(iso, tz=kst), '2026-12-04')
        self.assertEqual(rules.format_model_display_name(cycle_id, iso, tz=timezone.utc),
                         f'{cycle_id} (2026-12-03)')
        self.assertEqual(rules.format_model_display_name(cycle_id, iso, tz=kst),
                         f'{cycle_id} (2026-12-04)')
        self.assertEqual(rules.format_model_display_name('base', None), 'base')
        # Internal cycle_id stays pure without embedded dates.
        self.assertIsNotNone(rules.CYCLE_RE.fullmatch(cycle_id))

    def test_select_training_batch_triggers_on_one_fresh_and_skips_when_none(self):
        def item(proj, rid, ts):
            key = rules.case_evidence_key(proj, rid, '1' * 64, '2' * 64, 'fam')
            return {'project_root': proj, 'request_id': rid, 'captured_at': ts, 'evidence_key': key}

        a1 = item('/proj-a', 'r1', 100.0)
        b1 = item('/proj-b', 'r1', 200.0)
        self.assertIsNone(rules.select_training_batch([], set()))
        batch, fresh = rules.select_training_batch([a1], set())
        self.assertEqual((len(batch), len(fresh)), (1, 1))
        self.assertIsNone(rules.select_training_batch([a1], {a1['evidence_key']}))
        # Second project adds 1 fresh case: batch includes fresh + replay of earlier project.
        batch2, fresh2 = rules.select_training_batch([a1, b1], {a1['evidence_key']})
        self.assertEqual([c['project_root'] for c in fresh2], ['/proj-b'])
        self.assertEqual(sorted(c['project_root'] for c in batch2), ['/proj-a', '/proj-b'])

        many = [item('/proj-a', f'r-{i}', float(i)) for i in range(rules.MAX_TRAIN_BATCH + 1)]
        capped_batch, all_fresh = rules.select_training_batch(many, set())
        self.assertEqual(len(capped_batch), rules.MAX_TRAIN_BATCH)
        self.assertEqual(len(all_fresh), rules.MAX_TRAIN_BATCH + 1)

    def test_excluded_keys_are_neither_fresh_nor_replayed(self):
        def item(rid, ts):
            return {'project_root': '/proj-a', 'request_id': rid, 'captured_at': ts,
                    'evidence_key': rules.case_evidence_key('/proj-a', rid, '1' * 64, '2' * 64, 'fam')}
        old, blocked, new = item('r0', 1.0), item('r1', 2.0), item('r2', 3.0)
        self.assertIsNone(rules.select_training_batch([blocked], set(), excluded={blocked['evidence_key']}))
        batch, fresh = rules.select_training_batch([old, blocked, new], {old['evidence_key']},
                                                   excluded={blocked['evidence_key']})
        self.assertEqual(([c['request_id'] for c in batch], [c['request_id'] for c in fresh]), (['r2', 'r0'], ['r2']))

    def test_schedule_due_enforces_three_hour_cadence(self):
        due, rem = rules.schedule_due(None, now=1000.0)
        self.assertEqual((due, rem), (True, 0.0))
        schedule = {'nextCheckAtEpoch': 1000.0 + 10800.0}
        due, rem = rules.schedule_due(schedule, now=1000.0 + 3600.0)
        self.assertEqual((due, rem), (False, 7200.0))
        due, rem = rules.schedule_due(schedule, now=1000.0 + 10800.0)
        self.assertEqual((due, rem), (True, 0.0))

    def test_pointer_summary_exposes_completed_at_and_display_name(self):
        cycle_id = 'global-' + 'b' * 20
        pointer = {
            'schema_version': 1,
            'schema': rules.SCHEMA,
            'scope': 'global',
            'cycle_id': cycle_id,
            'artifact_path': f'/tmp/global-selector/cycles/{cycle_id}/candidate.artifact',
            'artifact_sha256': 'c' * 64,
            'base_artifact_path': '/tmp/base.artifact',
            'base_artifact_sha256': 'd' * 64,
            'model_input_view': 'tool-edit-8192-choice-v1',
            'model_identity_sha256': 'e' * 64,
            'completed_at': '2026-12-03T16:30:00+00:00',
            'completed_at_epoch': 1796315400.0,
            'contributing_projects': ['/proj-a', '/proj-b'],
            'case_count': 2,
            'application': {'schema': rules.APPLY_SCHEMA, 'id': 'f' * 32},
        }
        self.assertTrue(rules.valid_pointer(pointer))
        kst = timezone(timedelta(hours=9))
        summary = rules.pointer_summary(pointer, tz=kst)
        self.assertEqual(summary['cycle_id'], cycle_id)
        self.assertEqual(summary['artifact_sha256'], 'c' * 64)
        self.assertEqual(summary['completedAt'], '2026-12-03T16:30:00+00:00')
        self.assertEqual(summary['completedDate'], '2026-12-04')
        self.assertEqual(summary['displayName'], f'{cycle_id} (2026-12-04)')
        self.assertEqual(summary['contributingProjects'], ['/proj-a', '/proj-b'])
        self.assertEqual(summary['caseCount'], 2)

    def test_job_refs_resumable_distinguishes_resumable_and_superseded_batches(self):
        fam = 'a' * 64
        r1 = {'projectRoot': '/p', 'requestId': 'r1', 'inputSha256': '1' * 64, 'goldSha256': '2' * 64}
        r2 = {'projectRoot': '/p', 'requestId': 'r2', 'inputSha256': '3' * 64, 'goldSha256': '4' * 64}
        k1 = rules.case_evidence_key('/p', 'r1', '1' * 64, '2' * 64, fam)
        k2 = rules.case_evidence_key('/p', 'r2', '3' * 64, '4' * 64, fam)
        self.assertTrue(rules.job_refs_resumable(fam, [r1], set()))
        self.assertTrue(rules.job_refs_resumable(fam, [r1, r2], {k2}))
        self.assertFalse(rules.job_refs_resumable(fam, [r1], {k1}))
        self.assertFalse(rules.job_refs_resumable(fam, [r1, r2], {k1}))
        self.assertFalse(rules.job_refs_resumable(fam, [r1, r2], {k1, k2}))


if __name__ == '__main__':
    unittest.main()
