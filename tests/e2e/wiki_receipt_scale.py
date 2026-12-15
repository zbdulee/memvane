"""Full-size wiki receipt contracts: the large classes of four domain modules.

The domain suites run the same tests at a small size and skip these classes.
``tests/e2e/wiki-receipt-scale.test.mjs`` runs one class per process with
``MEMVANE_SCALE_TESTS=1`` (``npm run test:scale``).
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from memvane.wiki.compile.tests.integration import test_discovery_grant_scale as grant
from memvane.wiki.compile.tests.integration import test_excluded_target_settlement as settlement
from memvane.wiki.compile.tests.integration import test_release_source_receipts as release
from memvane.wiki.pipeline.tests.integration import test_source_retention_scale as retention

CLASSES = {
    'grant': grant.DiscoveryGrantScaleLarge,
    'retention': retention.SourceRetentionScaleLarge,
    'release': release.ReleasedSourceReceiptsLarge,
    'settlement': settlement.ExcludedTargetSettlementLarge,
}

if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CLASSES[sys.argv[1]])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    # A skipped class would pass vacuously: every test must run and pass.
    ran = result.testsRun - len(result.skipped)
    print(f'WIKI_RECEIPT_SCALE {sys.argv[1]} ran={ran} skipped={len(result.skipped)}')
    sys.exit(0 if result.wasSuccessful() and ran > 0 and not result.skipped else 1)
