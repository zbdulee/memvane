"""The shared `related` rule: cleaning, resolution order and the ambiguous and missing cells."""
from __future__ import annotations

import unittest

from memvane.wiki.card import types as card

RELS = ('concepts/a.md', 'concepts/b.md', 'concepts/dup.md', 'decisions/dup.md', 'concepts/token.md',
        'concepts/gone.md', 'concepts/csharp.md', 'concepts/env.md', 'concepts/dotenv.md')
KEYS = (('concepts/a.md', 'alpha'), ('concepts/b.md', 'dup-key'), ('concepts/token.md', 'b'),
        ('concepts/csharp.md', 'c#'), ('concepts/env.md', 'env'), ('concepts/dotenv.md', '.env'))


class RelatedRuleTests(unittest.TestCase):
    def resolve(self, name, keys=KEYS, collections=('proj-wiki',)):
        return card.RelatedResolver(RELS, keys, collections).candidates(name)

    def test_values_are_cleaned_and_listed_once(self):
        value = [' [[a]] ', '[[b|label]]', '.memvane/wiki/concepts/a.md', 'a', '', '  ', 3, '[[]]']
        self.assertEqual(card.related_values(value), ['a', 'b', 'concepts/a.md'])
        self.assertEqual(card.related_values('a'), ['a'])
        self.assertEqual(card.related_values(None), [])

    def test_resolution_order(self):
        for name, expected in (
                ('concepts/a.md', ['concepts/a.md']),
                ('concepts/a', ['concepts/a.md']),
                ('proj-wiki/concepts/a.md', ['concepts/a.md']),
                ('Alpha', ['concepts/a.md']),
                # The key wins over the stem of another card.
                ('b', ['concepts/token.md']),
                ('b.md', ['concepts/b.md']),
                ('wrong/folder/gone.md', ['concepts/gone.md']),
                ('auth/token', ['concepts/token.md'])):
            self.assertEqual(self.resolve(name), expected, name)

    def test_the_collection_prefix_needs_the_collection_name(self):
        self.assertEqual(self.resolve('other/decisions/dup'), ['concepts/dup.md', 'decisions/dup.md'])
        self.assertEqual(self.resolve('proj-wiki/decisions/dup'), ['decisions/dup.md'])

    def test_keys_compare_without_slug_folding(self):
        self.assertEqual(self.resolve('C++'), [])
        self.assertEqual(self.resolve('C#'), ['concepts/csharp.md'])
        self.assertEqual(self.resolve('env'), ['concepts/env.md'])
        self.assertEqual(self.resolve('.env'), ['concepts/dotenv.md'])

    def test_ambiguous_and_missing(self):
        two = (('concepts/a.md', 'dup'), ('concepts/b.md', 'dup'))
        self.assertEqual(self.resolve('dup'), ['concepts/dup.md', 'decisions/dup.md'])
        # Two live cards with the key end the search, although one card has the stem.
        same = (('concepts/a.md', 'token'), ('concepts/b.md', 'token'))
        self.assertEqual(self.resolve('token', keys=same), ['concepts/a.md', 'concepts/b.md'])
        self.assertEqual(self.resolve('dup', keys=two), ['concepts/a.md', 'concepts/b.md'])
        self.assertEqual(self.resolve('nowhere'), [])

    def test_identity_of_frontmatter(self):
        self.assertEqual(card.card_identity({'canonicalKey': ' Alpha  Key '}), (True, 'alpha key'))
        for status in ('discarded', 'superseded'):
            self.assertEqual(card.card_identity({'canonicalKey': 'a', 'status': status}), (False, 'a'))
        self.assertEqual(card.card_identity({}), (True, ''))

    def test_surrogates_are_escaped(self):
        self.assertEqual(card.related_values(['\ud800']), ['\\ud800'])
        self.assertEqual(card.card_identity({'canonicalKey': '\ud800'}), (True, '\\ud800'))


if __name__ == '__main__':
    unittest.main()
