"""Sealed complete vector coverage and pinned exact lanes; no model/provider IO."""
from contextlib import closing
from dataclasses import replace
import sqlite3
import struct
import time
import unittest
from unittest import mock

from memvane.store.blob import blob_fill
from memvane.store.blob import blob_lease as leases
from memvane.store.tests import support as sets
from memvane.store.tests.support import VectorCase


class VectorChecks(VectorCase):
    def test_reader_factory_preserves_exact_results(self):
        store,repository,handle,manifest,recipe,profile,_gen,pin=self.ready()
        expected_exact=store.search_exact(pin,[1.0,0.0],10,profile_id=profile)
        reader=self.Store.open_reader(store._path,repository=repository,scope_id=store._scope)
        self.addCleanup(reader.close)
        read_handle=reader.capture_view(handle.worktree_id)
        read_pin=reader.pin_view(read_handle)
        self.assertEqual(reader.search_exact(read_pin,[1.0,0.0],10,profile_id=profile),expected_exact)
        self.assertEqual(reader._db.execute('PRAGMA query_only').fetchone()[0],1)
        reader.release(read_pin)
        filler=blob_fill.ContentFiller(reader)
        blob=manifest['members'][0]['blob_sha']
        calls=[]
        with mock.patch.object(leases,'acquire',side_effect=AssertionError('unexpected lock')):
            with self.assertRaisesRegex(ValueError,'reader_write_forbidden'):
                with filler.claim_content(blob,recipe,profile):
                    self.fail('reader granted content lease')
            with self.assertRaisesRegex(ValueError,'reader_write_forbidden'):
                filler.ensure_content(blob,recipe,profile,chunker=lambda *_:calls.append('chunk'),
                    embedder=lambda *_:calls.append('embed'),write_fence=lambda:calls.append('fence'))
        self.assertEqual(calls,[])

    def test_01_lexical_default_seals_zero_vector_coverage(self):
        store, _, h, manifest, r, p = self.configured(body=b'# Alpha\nhello lexical\n')
        self.fill(store, h, manifest, r, p)
        base = store.head(h)
        gen = store.prepare_generation(h, manifest, expected_head=base)
        store.publish_generation(h, gen, expected_head=base)
        # Complete sets exist, yet a generation without a vector spec seals lexical coverage.
        self.assertEqual(tuple(store._db.execute('SELECT coverage,recipe_id,profile_id FROM s_generations WHERE gen_id=?', (gen,)).fetchone()), ('lexical', None, None))
        pin = store.pin_view(h)
        self.assertEqual(len(store.search(pin, 'hello', 10)), 1)

    def test_02_full_coverage_pins_members_and_deterministic_cosine_order(self):
        store, _, h, manifest, r, p = self.configured(3)
        for member in manifest['members']:
            self.put_vectors(store, member['blob_sha'], r, p, [[1.0, 0.0]])
        gen, pin = self.publish(store, h, manifest, r, p)
        self.assertEqual(tuple(store._db.execute('SELECT coverage,recipe_id,profile_id FROM s_generations WHERE gen_id=?', (gen,)).fetchone()), ('complete', r, p))
        rows = store.search_exact(pin, [1.0, 0.0], 10, profile_id=p)
        self.assertEqual([row['path'] for row in rows], sorted(row['path'] for row in manifest['members']))
        self.assert_rows(rows, pin)
        for row in rows:
            self.assertAlmostEqual(row['score'], 1.0, places=6)
            self.assertEqual(row['blob_sha'], next(m['blob_sha'] for m in manifest['members']
                                                   if m['path'] == row['path']))

    def test_03_missing_member_set_never_publishes_partial_coverage(self):
        store, _, h, manifest, r, p = self.configured(2)
        self.put_vectors(store, manifest['members'][0]['blob_sha'], r, p, [[1.0, 0.0]])
        head = store.head(h)
        self.bounded_refusal(store.prepare_generation, h, manifest, expected_head=head,
                             vector_spec=dict(recipe_id=r, profile_id=p))
        self.assertEqual(store.head(h), head)
        self.assertEqual(self.generations(store), 1)

    def test_04_mixed_profile_sets_do_not_complete_one_profile(self):
        store, _, h, manifest, r, p = self.configured(2)
        other = sets.profile(); other['model_sha'] = '8' * 64
        p2 = store.register_profile(other)
        head = store.head(h)
        self.put_vectors(store, manifest['members'][0]['blob_sha'], r, p, [[1.0, 0.0]])
        self.put_vectors(store, manifest['members'][1]['blob_sha'], r, p2, [[1.0, 0.0]])
        for profile_id in (p, p2):
            with self.subTest(profile=profile_id):
                self.bounded_refusal(store.prepare_generation, h, manifest, expected_head=store.head(h),
                                     vector_spec=dict(recipe_id=r, profile_id=profile_id))
        self.assertEqual(store.head(h), head)

    def test_05_set_digest_spoof_refuses_the_pinned_lanes(self):
        store, _, h, manifest, r, p, _, pin = self.ready()
        self.damage('embedding_sets', 'UPDATE embedding_sets SET set_digest=?', ('f' * 64,))
        self.bounded_refusal(store.search_exact, pin, [1.0, 0.0], 10, profile_id=p)

    def test_05b_set_digest_spoof_refuses_the_first_complete_prepare(self):
        # A head already sealed complete under the spec validated its sets at its own prepare
        # (they are immutable, and pinned lanes re-check them: test_05); the first one re-reads all.
        store, _, h, manifest, r, p, _, _ = self.ready(lexical=True)
        self.fill(store, h, manifest, r, p)
        self.damage('embedding_sets', 'UPDATE embedding_sets SET set_digest=?', ('f' * 64,))
        self.bounded_refusal(store.prepare_generation, h, manifest, expected_head=store.head(h),
                             vector_spec=dict(recipe_id=r, profile_id=p))

    def test_06_vector_rows_are_immutable_and_damaged_rows_refuse_the_pinned_lanes(self):
        # Format 4 keeps no per-generation vector reference rows: the complete
        # generation reads the immutable embedding sets, and a pinned read
        # re-checks every row it scores.
        store, _, _, _, _, p, gen, pin = self.ready()
        with closing(sqlite3.connect(self.db)) as db, db:
            with self.assertRaises(sqlite3.Error):
                db.execute('DELETE FROM vectors')
            with self.assertRaises(sqlite3.Error):
                db.execute('INSERT OR REPLACE INTO vectors SELECT * FROM vectors')
        self.assertEqual(store._db.execute('SELECT coverage FROM s_generations WHERE gen_id=?', (gen,)).fetchone()[0],
                         'complete')
        self.damage('vectors', 'DELETE FROM vectors')
        self.bounded_refusal(store.search_exact, pin, [1.0, 0.0], 10, profile_id=p)

    def test_07_later_shared_cache_growth_cannot_upgrade_an_old_lexical_pin(self):
        store, _, h, manifest, r, p, old_gen, pin = self.ready(lexical=True)
        seal = tuple(store._db.execute('SELECT * FROM s_generations WHERE gen_id=?', (old_gen,)).fetchone())
        self.assertTrue(store.search(pin, 'hello', 10))
        self.fill(store, h, manifest, r, p)
        self.assertEqual(tuple(store._db.execute('SELECT * FROM s_generations WHERE gen_id=?',
                                                (old_gen,)).fetchone()), seal)
        _, fresh = self.publish(store, h, manifest, r, p)
        self.assertEqual(len(store.search_exact(fresh, [1.0, 0.0], 10, profile_id=p)), 1)
        # One FTS head per view: the old lexical pin no longer reads once the head moved.
        self.assertEqual(self.refused(store.search, pin, 'hello', 10).reason,
                         'view_head_changed')

    def test_07b_a_lexical_pin_refuses_exact_search_until_the_recipe_is_named(self):
        store, _, h, manifest, r, p, _, pin = self.ready(lexical=True)
        self.fill(store, h, manifest, r, p)
        # Filled sets do not stand in for the sealed coverage the pinned generation lacks.
        self.assertEqual(self.refused(store.search_exact, pin, [1.0, 0.0], 10, profile_id=p).reason,
                         'vector_coverage_absent')
        rows = store.search_exact(pin, [1.0, 0.0], 10, profile_id=p, partial_recipe_id=r)
        self.assertEqual(len(rows), 1)

    def test_08_head_swap_refuses_the_old_vector_pin_and_binds_the_new_profile(self):
        # Format 4 (design decision 2): lexical first, then the fill over that
        # head, then the complete generation; the old pin refuses after the swap.
        store, _, h, _, r, p, first, old = self.ready()
        manifest = self.snapshot(store, h, scan_id='2' * 32, body=b'# New\nhello replacement snapshot\n')
        self.lexical(store, h, manifest)
        self.fill(store, h, manifest, r, p)
        second, fresh = self.publish(store, h, manifest, r, p)
        self.assertEqual(self.refused(store.search_exact, old, [1.0, 0.0], 10, profile_id=p).reason,
                         'view_head_changed')
        b = store.search_exact(fresh, [1.0, 0.0], 10, profile_id=p)
        self.assertEqual({row['gen_id'] for row in b}, {second})
        self.assertNotEqual(first, second)
        self.assertIn('replacement snapshot', b[0]['body'])
        self.assert_rows(b, fresh)

    def test_09_other_view_head_and_rows_remain_independent(self):
        store, main, linked, a, b = self.pair('vector-views')
        ma = self.snapshot(store, a, root=main)
        mb = self.snapshot(store, b, root=linked)
        r = store.register_recipe(sets.recipe()); p = store.register_profile(sets.profile())
        self.lexical(store, a, ma); self.lexical(store, b, mb)
        self.fill(store, a, ma, r, p)
        self.fill(store, b, mb, r, p)
        _, pb = self.publish(store, b, mb, r, p)
        before = store.head(b)
        # This case checks view isolation, not latency. Deadline behavior is
        # covered separately; the product default remains two seconds.
        gb = store.search_exact(pb, [1.0, 0.0], 10, profile_id=p, deadline_seconds=10)
        _, pa = self.publish(store, a, ma, r, p)
        self.assertEqual(store.head(b), before)
        self.assertEqual(store.search_exact(pb, [1.0, 0.0], 10, profile_id=p, deadline_seconds=10), gb)
        self.assert_rows(gb, pb)
        self.assert_rows(store.search_exact(pa, [1.0, 0.0], 10, profile_id=p, deadline_seconds=10), pa)
        self.assertEqual(len(self.calls['embedder']), 1, 'two views share immutable content, not publication')

    def test_10_path_and_eligibility_filters_precede_float_work_budget(self):
        store, _, h, manifest, r, p = self.configured(publish=False)
        self.add_member(store, h, manifest, 'private/b.md', b'# B\nhello private\n', 'B')
        self.add_member(store, h, manifest, 'public/c.md', b'# C\nhello public\n', 'C')
        self.add_member(store, h, manifest, 'hidden/untrusted.md', b'# Untrusted\nhello hidden\n', 'Untrusted')
        manifest['members'][-1]['trust_digest'] = None
        self.lexical(store, h, manifest)
        self.assert_status(self.fill(store, h, manifest, r, p), 3, True)
        _, pin = self.publish(store, h, manifest, r, p)
        all_rows = store.search_exact(pin, [1.0, 0.0], 10, profile_id=p, max_float_work=6)
        self.assertEqual(len(all_rows), 3, 'ineligible member is excluded before work calculation')
        self.bounded_refusal(store.search_exact, pin, [1.0, 0.0], 1, profile_id=p, max_float_work=2)
        for filters in [dict(path_prefixes=['public']),
                        dict(excluded_paths=['cards/a.md', 'private/b.md'])]:
            rows = store.search_exact(pin, [1.0, 0.0], 1, profile_id=p, max_float_work=2, **filters)
            self.assertEqual([row['path'] for row in rows], ['public/c.md'])
        self.assertEqual(store.search_exact(pin, [1.0, 0.0], 1, profile_id=p,
                                            max_float_work=1, path_prefixes=[]), [])

    def test_11_work_counts_every_chunk_times_dimension_with_exact_boundary(self):
        store, _, h, manifest, r, p = self.configured()
        blob = manifest['members'][0]['blob_sha']; body = store.document(blob)['body']
        pieces = [sets.chunk(body[:4]), sets.chunk(body[4:], seq=1, position=4)]
        self.put_vectors(store, blob, r, p, [[1.0, 0.0], [0.0, 1.0]], pieces=pieces)
        _, pin = self.publish(store, h, manifest, r, p)
        self.assertEqual(len(store.search_exact(pin, [1.0, 0.0], 1, profile_id=p, max_float_work=4)), 1)
        self.bounded_refusal(store.search_exact, pin, [1.0, 0.0], 1, profile_id=p, max_float_work=3)

    def test_12_invalid_query_profile_pin_and_spec_refuse_instead_of_degrading(self):
        store, repository, h, manifest, r, p, _, pin = self.ready()
        for query in ([1.0], [1.0, 0.0, 1.0], [0.0, 0.0], [float('nan'), 1.0],
                      [float('inf'), 1.0], ['1', 0.0], [True, 1.0]):
            with self.subTest(query=query):
                self.bounded_refusal(store.search_exact, pin, query, 1, profile_id=p)
        for kwargs in (dict(max_float_work=0), dict(max_float_work=True),
                       dict(deadline_seconds=0), dict(deadline_seconds=float('inf')),
                       dict(deadline_seconds=10**1000),
                       dict(path_prefixes=['../bad']), dict(excluded_paths='cards/a.md')):
            with self.subTest(kwargs=kwargs):
                self.bounded_refusal(store.search_exact, pin, [1.0, 0.0], 1, profile_id=p, **kwargs)
        other = sets.profile(); other['model_sha'] = '9' * 64
        p2 = store.register_profile(other)
        self.bounded_refusal(store.search_exact, pin, [1.0, 0.0], 1, profile_id=p2)
        self.bounded_refusal(store.search_exact, replace(pin, epoch=pin.epoch + 1), [1.0, 0.0], 1, profile_id=p)
        other_store = self.reopen(repository)
        self.bounded_refusal(other_store.search_exact, pin, [1.0, 0.0], 1, profile_id=p)
        for vector_spec in ({}, dict(recipe_id=r), dict(recipe_id=r, profile_id=p, extra=True)):
            self.bounded_refusal(store.prepare_generation, h, manifest, expected_head=store.head(h),
                                 vector_spec=vector_spec)
        store.release(pin)
        self.bounded_refusal(store.search_exact, pin, [1.0, 0.0], 1, profile_id=p)


    def test_16_query_vector_keyword_matches_the_public_api(self):
        store, _, _, _, _, p, _, pin = self.ready()
        self.assertEqual(store.search_exact(pin, query_vector=[1, 0], limit=10, profile_id=p),
                         store.search_exact(pin, [1, 0], 10, profile_id=p))

    def test_17b_vector_bytes_changed_after_prepare_never_serve_from_the_pin(self):
        store, _, h, manifest, r, p = self.configured()
        self.fill(store, h, manifest, r, p)
        base = store.head(h)
        gen = store.prepare_generation(h, manifest, expected_head=base,
                                       vector_spec=dict(recipe_id=r, profile_id=p))
        self.damage('vectors', 'UPDATE vectors SET embedding=?', (struct.pack('<ff', 0.5, 1.0),))
        try:
            store.publish_generation(h, gen, expected_head=base)
        except self.Error:
            self.assertEqual(store.head(h), base)
            return
        pin = store.pin_view(h)
        self.addCleanup(store.release, pin)
        self.bounded_refusal(store.search_exact, pin, [1.0, 0.0], 10, profile_id=p)


if __name__ == '__main__':
    unittest.main()
