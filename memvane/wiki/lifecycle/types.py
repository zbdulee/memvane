"""Shared values for this domain."""
from __future__ import annotations

UNTRACKED = 'untracked'

# Wall clock of one lifecycle run (``wiki_lifecycle.run``), inside the child's
# ``LIFECYCLE_SECONDS`` (300 s) with room left for the dedup scan and git.
# The wiki has no card-count bound; measured locally, judging 20,000 synthetic
# cards takes about 3 s.
RUN_SECONDS = 180.0

# Age pruning (``wiki_prune``): runs only while the wiki holds more than
# ``PRUNE_CARD_LIMIT`` cards and stops once it is back at the limit. It fully
# deletes (no ``retired-wiki/`` copy) machine cards whose frontmatter ``updated``
# is more than ``PRUNE_AGE_DAYS`` old, oldest first, at most
# ``MAX_PRUNE_PER_RUN`` per lifecycle run.
PRUNE_CARD_LIMIT = 10_000
PRUNE_AGE_DAYS = 730
MAX_PRUNE_PER_RUN = 500
PRUNE_REASON = 'pruned_by_age'
# A wall clock decades ahead must not authorize mass age pruning.
PRUNE_CLOCK_MAX_GAP_DAYS = 5 * 366
PRUNE_CLOCK_RATIO_GAP_DAYS = 3 * 365
PRUNE_CLOCK_CONFIRM_SECONDS = 24 * 3600

# The wiki lint (``wiki_lint``) shares the child's time limit: it gets at most
# ``LINT_SECONDS`` and leaves ``LINT_RESERVE_SECONDS`` of it to the dedup scan.
LINT_SECONDS = 20.0
LINT_RESERVE_SECONDS = 70.0
# How much of a card the lint reads: the dashboard's card limit.
LINT_CARD_BYTES = 256 * 1024
