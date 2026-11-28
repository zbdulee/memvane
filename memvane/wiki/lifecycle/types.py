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
# Triggers of cards the compiler wrote on its own from a source file (the
# compile ``supersession.AUTO_SOURCE_TRIGGERS``; the initial backfill writes
# these too). A card written for another trigger (``manual``, a session
# summary, an explicit approval) is never pruned.
MACHINE_TRIGGERS = frozenset(('post_tool_source', 'post_sync_source', 'session_start_source'))
