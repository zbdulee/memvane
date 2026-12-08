"""Lifecycle Stage C tests: ``count_recall_ineligible`` excludes ``discarded`` cards."""
from __future__ import annotations

import unittest

from memvane.wiki.lifecycle import census_progress
from tests.support.case import FixtureCase


class DiscardCensusTests(FixtureCase):
    def test_count_recall_ineligible_excludes_discarded_cards(self):
        wiki = self.tmp / '.memvane/wiki/concepts'
        wiki.mkdir(parents=True)
        verified = wiki / 'v.md'
        generated = wiki / 'g.md'
        discarded = wiki / 'd.md'
        base = (
            '---\ntitle: "Card"\nstatus: {status}\ncreatedBy: memvane\n'
            'sourceRevisions:\n  - {{kind: "file", path: "docs/a.md", collection: "raw", sha256: "'
            + 'a' * 64 + '", size: 10}}\n---\nBody.\n'
        )
        verified.write_text(base.format(status='verified'), encoding='utf-8')
        generated.write_text(base.format(status='generated'), encoding='utf-8')
        discarded.write_text(base.format(status='discarded'), encoding='utf-8')
        self.assertEqual(census_progress.count_recall_ineligible([verified, generated, discarded]), 1)


if __name__ == '__main__':
    unittest.main()
