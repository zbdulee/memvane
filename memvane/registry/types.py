"""Registry limits shared by installation discovery."""

MAX_STATE_ENTRIES = 512
# Entries of the installs base a backfill pass reads at most; a larger base is not walked.
MAX_BASE_ENTRIES = 4096

RECONCILE_ROWS = 32
RECONCILE_SECONDS = 2.0
BACKFILL_PAGE = 32
BUSY_MS = 250

HOOK_ROWS = 4
HOOK_SECONDS = 0.5
HOOK_BACKFILL_PAGE = 8
HOOK_BUSY_MS = 50
