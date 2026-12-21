"""Enter the wiki ledger cutover under the compile owner and provider fences."""
import json
import os
import sqlite3

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.settings import types as settings_types
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as cp


def queue_recovered_reviews(root, config, report):
    from memvane.wiki.verify import api as verify
    counts = verify.reconcile_unreviewed(root, config, selected_route=cp.selected(root), recovered=True)
    # Rule 2: report only the recovery claims that actually enter the durable queue.
    if counts and counts.get('queued'):
        report['remaining'] += counts['queued']


def upgrade_needed(root):
    if not pipeline.pipeline_db_path(root).exists():
        return False
    with pipeline.open_pipeline(root, readonly=True) as store:
        return store.image_history_upgrade_needed()


def print_upgrade_result(args, reason):
    if args.json:
        result = {'processed': 0, 'remaining': 0, 'migration': reason}
        if reason in ('upgrade_owner_active', 'card_recovery_pending') or reason.startswith('upgrade_failed:'):
            result.update(state='deferred', reason=reason.split(':', 1)[0])
        print(json.dumps(result, ensure_ascii=False))
    return 0


def complete_upgrade(root, config, selected_route, migrate_v1_state, recover_intents):
    from contextlib import nullcontext
    from memvane.runtime import api as runtime
    from memvane.wiki.dedup import api as dedup
    from memvane.wiki.lifecycle import api as lifecycle

    if pipeline.pipeline_db_path(root).exists():
        with pipeline.open_pipeline(root, readonly=True) as store:
            if store.image_history_complete():
                return migrate_v1_state(root, config)
    needed = upgrade_needed(root)
    # The previous adapter and CLI inherit the provider lease, including after owner exit.
    fence = (nullcontext() if not needed or os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1'
             else runtime.coordinator().quiesce_provider())
    wiki_root = (root / config.get('wikiPath', settings_types.WIKI_REL)).resolve()
    try:
        with fence:
            migrated = migrate_v1_state(root, config)
            if migrated is not True:
                return migrated
            if needed:
                if not recover_intents(root, config, selected_route)['ready']:
                    return 'card_recovery_pending'
                if not lifecycle.recover_pending_retirements(root, wiki_root, selected_route):
                    return 'card_recovery_pending'
                dedup.recover_published_merges(str(root))
            with cp.card_write_lock(root), cp.mutation_lock(root):
                # Rule 1: no ordinary work can observe a partially converted ledger.
                # External wiki publishes have no project-relative image ownership.
                prefix = os.path.relpath(wiki_root, root)
                with pipeline.open_pipeline(root) as store:
                    while not store.convert_image_history(prefix):
                        pass
        return True
    except ResourceDeferred:
        return 'upgrade_owner_active'
    except (OSError, ValueError, sqlite3.Error) as exc:
        return 'upgrade_failed:' + type(exc).__name__
