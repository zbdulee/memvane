"""Wiki list card reads: which cards are read, what a request and the cache hold, and racing writers.

Same install fixture as ``test_wiki_api`` (its ``setUp``). Every assertion is on
read paths and counts, cached entries and traced bytes, and DTO equality.
"""
from __future__ import annotations

import os
from unittest import mock

from memvane.ui import wiki_adapters
from memvane.ui.tests.wiki import test_wiki_list_reads as reads


class WikiCardDigestTests(reads.WikiListReadCase):
    def test_list_rereads_only_cards_whose_change_identifier_moved(self):
        from memvane.ui import wiki_card_digest
        generated = self._bulk_cards()
        rels = [rel for rel, _ in wiki_adapters._scan_cards(self.project.root)[0]]
        head, whole = wiki_card_digest.HEAD_BYTES, wiki_adapters.CARD_LIMIT + 1
        # limit 5: the first six listed cards are read whole, after them the head, and whole only generated ones.
        planned = [f'bulk/c{index:02d}.md' for index in range(6)]
        behind = [rel for rel in rels if rel not in planned]
        matched = [rel for rel in generated if rel not in planned] + ['concepts/beta.md', 'concepts/long.md']
        expected = sorted([(rel, whole) for rel in planned + matched] + [(rel, head) for rel in behind])
        # A card changed inside the racy window is never kept: the plan and the match each read it.
        with self._cache(float('inf')):
            first, read = self._list_reads(limit=5)
            twice = sorted(expected + [(rel, whole) for rel in planned] + [(rel, head) for rel in behind])
            self.assertEqual(sorted(read), twice)
            self.assertEqual(sorted(self._list_reads(limit=5)[1]), twice)
        with self._cache(-1.0):
            cold, read = self._list_reads(limit=5)
            self.assertEqual((sorted(read), cold), (expected, first))
            warm, read = self._list_reads(limit=5)
            self.assertEqual((read, warm), ([], first))
            self.assertTrue(all('text' not in digest for _, _, digest in wiki_card_digest.cached_entries()))
            found, read = self._list_reads(limit=5, q='bulk 3')
            self.assertEqual(found['cards'][0]['rel'], 'bulk/c03.md')
            self.assertEqual({size for _, size in read}, {whole})
            self.project.write_card('bulk/c01.md', title='C1', body='Edited.\n', status='generated')
            (self.project.wiki / 'bulk' / 'c04.md').unlink()
            after, read = self._list_reads(limit=5)
            self.assertEqual(read, [('bulk/c01.md', whole)])
            self.assertNotIn('bulk/c04.md', self.rels(after))
            self.assertEqual(after['generatedSummary']['total'], first['generatedSummary']['total'])
            wiki_card_digest.clear()
            fresh, read = self._list_reads(limit=5)
            self.assertEqual((fresh, len(read)), (after, len(expected) - 1))

    def test_a_cold_list_holds_one_card_text_at_a_time_and_caches_within_its_byte_budget(self):
        from memvane.ui import wiki_card_digest
        size, count = 200 * 1024, 40
        for index in range(count):
            self.project.write_card(f'big/b{index:02d}.md', title=f'B{index}', body='x' * size + '\n')
        with self._cache(-1.0):
            view, read, peak = self._peak(limit=1)
            whole = [rel for rel, asked in read if asked > wiki_card_digest.HEAD_BYTES]
            # Two cards fill limit 1; the generated-head cards behind them are the small fixture cards.
            self.assertEqual(whole, ['big/b00.md', 'big/b01.md', 'concepts/beta.md', 'concepts/long.md'])
            self.assertEqual(len(read) - len(whole), len(wiki_adapters._scan_cards(self.project.root)[0]) - 2)
            self.assertLess(peak, 12 * size, peak)
            self.assertEqual(self.rels(view), ['big/b00.md'])
            self.assertTrue(all('text' not in digest for _, _, digest in wiki_card_digest.cached_entries()))
            self.assertLessEqual(wiki_card_digest.cached_bytes(), wiki_card_digest.MAX_CACHE_BYTES)
            budget = 4 * 1024
            with mock.patch.object(wiki_card_digest, 'MAX_CACHE_BYTES', budget):
                wiki_card_digest.clear()
                self.list(limit=1)
                self.assertTrue(0 < wiki_card_digest.cached_bytes() <= budget)
                self.assertLess(len(wiki_card_digest.cached_entries()), count)

    def test_a_cold_list_holds_one_card_title_at_a_time(self):
        from memvane.ui import wiki_card_digest
        size, count = 200 * 1024, 40
        # Python keeps these 30,000 characters in about 120 KiB, four times their count.
        self.project.write_card('aa/wide.md', title='\U0001f600' * 30000, body='Wide.\n', status='generated')

        def cold_peak():
            # No card fills limit 1 of `generated` but the wide one: every big title is parsed and dropped.
            wiki_card_digest.clear()
            return self._peak(status='generated', limit=1)
        with self._cache(-1.0):
            self.project.write_card('big/t00.md', title='T' * size, body='Short.\n')
            one = cold_peak()[2]
            for index in range(1, count):
                self.project.write_card(f'big/t{index:02d}.md', title='T' * size, body='Short.\n')
            view, read, peak = cold_peak()
            self.assertEqual(self.rels(view), ['aa/wide.md'])
            self.assertEqual(len([rel for rel, _ in read if rel.startswith('big/')]), 2 * count)
            # Forty titles cost what one does: each is dropped before the next is parsed.
            self.assertLess(peak, one + 2 * size, (one, peak))
            entries = {path.split('/.memvane/wiki/')[1]: digest
                       for _, path, digest in wiki_card_digest.cached_entries()}
            # Its digest is over an entry's bytes: the cache keeps the head check and the identity.
            self.assertEqual(set(entries['aa/wide.md']), {'quick', 'identity'})
            self.assertEqual({entries[f'big/t{index:02d}.md']['quick'] for index in range(count)}, {False})
            # Titles that each fit an entry stop at the request's budget while it reads them.
            budget = 64 * 1024
            with mock.patch.object(wiki_card_digest, 'MAX_ENTRY_BYTES', 2 * size), \
                    mock.patch.object(wiki_card_digest, 'MAX_CACHE_BYTES', budget):
                peak = cold_peak()[2]
                self.assertLessEqual(wiki_card_digest.cached_bytes(), budget)
            self.assertLess(peak, one + 2 * size, (one, peak))

    def test_the_last_listed_root_takes_the_place_of_older_roots(self):
        from memvane.ui import wiki_card_digest
        with self._cache(-1.0):
            self.list(self.wt_id, limit=1)
            worktree = wiki_card_digest.cached_bytes()
            wt_roots = {root for root, _, _ in wiki_card_digest.cached_entries()}
            wiki_card_digest.clear()
            self.list(limit=1)
            main = wiki_card_digest.cached_bytes()
            with mock.patch.object(wiki_card_digest, 'MAX_CACHE_BYTES', max(main, worktree) + 1):
                self.list(self.wt_id, limit=1)
                roots = {root for root, _, _ in wiki_card_digest.cached_entries()}
                self.assertEqual((roots, wiki_card_digest.cached_bytes()), (wt_roots, worktree))

    def test_a_card_read_through_a_swapped_name_is_read_again_and_never_used(self):
        from memvane.ui import read_adapters
        self.project.write_card('concepts/other.md', title='Other', body='Elsewhere.\n')
        other = str(self.project.wiki / 'concepts' / 'other.md')
        real_open = read_adapters._open_nofollow
        swaps = []

        def swapped(path, flags=os.O_RDONLY):
            # The directory above alpha is swapped while it is read: the descriptor is another file.
            if str(path).endswith('/concepts/alpha.md') and swaps and swaps[0] > 0:
                swaps[0] -= 1
                path = other
            return real_open(path, flags)
        alpha = ('concepts/alpha.md', wiki_adapters.CARD_LIMIT + 1)
        with self._cache(-1.0), mock.patch.object(read_adapters, '_open_nofollow', swapped):
            swaps[:] = [1]
            view, read = self._list_reads(limit=1)
            self.assertEqual((view['cards'][0]['title'], read.count(alpha)), ('Alpha', 2))
            self.assertEqual(self._list_reads(limit=1)[1], [])
            from memvane.ui import wiki_card_digest
            wiki_card_digest.clear()
            swaps[:] = [10 ** 6]
            view, read = self._list_reads(limit=1)
            self.assertNotIn('concepts/alpha.md', self.rels(view))
            self.assertNotIn('Other', [card['title'] for card in view['cards'] if card['rel'] != 'concepts/other.md'])
            self.assertEqual(read.count(alpha), 4)
            swaps[:] = [0]
            view, read = self._list_reads(limit=1)
            self.assertEqual((view['cards'][0]['title'], read), ('Alpha', [alpha]))
            self.assertEqual(self._list_reads(limit=1)[1], [])

    def test_a_card_published_after_the_plan_counts_by_its_current_head(self):
        from memvane.ui import wiki_list_cards
        from memvane.ui.tests.tagged_wiki_fixture import _publish
        root = self.project.root.resolve()
        late = self.project.wiki / 'concepts' / 'zz-late.md'
        self.project.write_card('concepts/zz-late.md', title='Late', body='Late.\n')
        real_load = wiki_list_cards._load_outcomes

        def publish_after_plan(*args):
            real_load(*args)
            # The planned list saw a verified head; the generated card and its review row land now.
            late.unlink()
            _publish(root, {'collection': self.project.raw_name}, 'zz-late')
        with self._cache(-1.0):
            before = self.list(limit=1)
            with mock.patch.object(wiki_list_cards, '_load_outcomes', publish_after_plan):
                raced, reads = self._outcome_reads(limit=1)
            from memvane.ui import wiki_card_digest
            wiki_card_digest.clear()
            settled = self.list(limit=1)
        summary = raced['generatedSummary']
        self.assertEqual(summary, settled['generatedSummary'])
        self.assertEqual((summary['total'], summary['queuedJobs']),
                         (before['generatedSummary']['total'] + 1, before['generatedSummary']['queuedJobs'] + 1))
        self.assertEqual([paths is None for paths in reads], [False, True])

    def test_a_short_read_is_read_on_to_the_asked_length(self):
        from memvane.ui import wiki_card_digest
        self._bulk_cards(8)

        class ShortReads:
            # The digest module's os, whose read returns at most 100 bytes a call.
            def __getattr__(self, name):
                return getattr(os, name)

            def read(self, fd, size):
                return os.read(fd, min(size, 100))
        with self._cache(-1.0):
            expected, read = self._list_reads(limit=3)
            wiki_card_digest.clear()
            with mock.patch.object(wiki_card_digest, 'os', ShortReads()):
                view, short = self._list_reads(limit=3)
            self.assertEqual((view, sorted(short)), (expected, sorted(read)))
            self.assertEqual(self._list_reads(limit=3)[1], [])

    def _linking_card(self):
        path = self.project.wiki / 'concepts' / 'linking.md'
        path.write_text('---\nstatus: generated\nrelated:\n  - "bulk key"\n---\n# L\n', encoding='utf-8')
        keyed = self.project.wiki / 'zzz' / 'keyed.md'
        keyed.parent.mkdir()
        keyed.write_text('---\nstatus: generated\ncanonicalKey: "bulk key"\n---\n# K\n', encoding='utf-8')
        return [{'name': 'bulk key', 'rel': 'zzz/keyed.md'}]

    def _related(self):
        """``(related, rels read)`` of one card detail."""
        from memvane.ui import wiki_card_digest
        with mock.patch.object(wiki_card_digest, 'read_proved', wraps=wiki_card_digest.read_proved) as spy:
            front = wiki_adapters.wiki_card(self.id, 'concepts/linking.md', home=self.home)['frontmatter']
        return front['related'], [str(call.args[0]).split('/.memvane/wiki/')[1] for call in spy.call_args_list]

    def test_related_reads_each_card_once_and_the_list_still_reads_after_it(self):
        self._bulk_cards(8)
        expected = self._linking_card()
        count = len(wiki_adapters._scan_cards(self.project.root)[0])
        with self._cache(-1.0):
            related, read = self._related()
            self.assertEqual((related, len(read)), (expected, count))
            self.assertEqual(self._related(), (expected, []))
            # Identity entries serve the head check of the cards past the limit.
            view = self.list(limit=1)
            self.assertEqual((len(view['cards']), view['truncated']), (1, True))
            self.assertEqual(self._related(), (expected, []))
