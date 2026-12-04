"""Public application entrypoints for ``memvane.wiki.pipeline``."""
from __future__ import annotations as _annotations


def pipeline_db_path(project_root):
    from memvane.wiki.pipeline.store import pipeline_db_path as implementation
    return implementation(project_root)


def open_pipeline(project_root, *, readonly=False, timeout_ms=None):
    from memvane.wiki.pipeline.store import open_pipeline as implementation
    return implementation(project_root, readonly=readonly, timeout_ms=timeout_ms)


def open_pipeline_preview(project_root):
    from memvane.wiki.pipeline.store import open_pipeline_preview as implementation
    return implementation(project_root)


def pipeline_db_path_in(compile_dir):
    from pathlib import Path
    from memvane.wiki.pipeline.types import DB_NAME
    return Path(compile_dir) / DB_NAME


def open_pipeline_dir(compile_dir, *, readonly=False, timeout_ms=None):
    from memvane.wiki.pipeline.store import open_pipeline_dir as implementation
    return implementation(compile_dir, readonly=readonly, timeout_ms=timeout_ms)


def publish_card(project_root, wiki_root, target_path, content, *, expected_target_sha=None,
                 audit_kind=None, audit_payload=None, tx_id=None, lock_context=None,
                 generation=None):
    from memvane.wiki.pipeline.publish import publish_card as implementation
    return implementation(
        project_root, wiki_root, target_path, content,
        expected_target_sha=expected_target_sha,
        audit_kind=audit_kind, audit_payload=audit_payload, tx_id=tx_id, lock_context=lock_context,
        generation=generation,
    )


def recover_publishes(project_root, wiki_root, *, lock_context=None):
    from memvane.wiki.pipeline.publish import recover_publishes as implementation
    return implementation(project_root, wiki_root, lock_context=lock_context)


def needs_v1_migration(project_root, *, wiki_root=None):
    from memvane.wiki.pipeline.migrate import needs_v1_migration as implementation
    return implementation(project_root, wiki_root=wiki_root)


def v1_migration_marked(project_root):
    from memvane.wiki.pipeline.migrate import v1_migration_marked as implementation
    return implementation(project_root)


def migrate_from_v1(project_root, *, wiki_root=None, reviews=None, verdicts=None):
    from memvane.wiki.pipeline.migrate import migrate_from_v1 as implementation
    return implementation(project_root, wiki_root=wiki_root, reviews=reviews, verdicts=verdicts)


def review_reload_marked(project_root):
    """True once the one-time review reload committed (absent ledger: False)."""
    from memvane.wiki.pipeline.store import open_pipeline, pipeline_db_path
    from memvane.wiki.pipeline.types import REVIEW_RELOAD_MARKER
    if not pipeline_db_path(project_root).exists():
        return False
    with open_pipeline(project_root, readonly=True) as store:
        return store.meta_get(REVIEW_RELOAD_MARKER) is not None


def reload_reviews(project_root, payloads):
    from memvane.wiki.pipeline.review_reload import reload_reviews as implementation
    from memvane.wiki.pipeline.store import open_pipeline
    with open_pipeline(project_root) as store:
        return implementation(store, payloads)


def reconcile_reviews(project_root, payloads):
    from memvane.wiki.pipeline.review_reload import reconcile_reviews as implementation
    from memvane.wiki.pipeline.store import open_pipeline
    with open_pipeline(project_root) as store:
        return implementation(store, payloads)


def recover_audit_verdict(logs, card_sha, rev_digest, source_hash, card_image, generations):
    from memvane.wiki.pipeline.review_reload import recover_audit_verdict as implementation
    return implementation(logs, card_sha, rev_digest, source_hash, card_image, generations)


def has_unpaid_skip_audit(logs, card_sha, rev_digest, source_hash, card_image, generations):
    from memvane.wiki.pipeline.review_reload import has_unpaid_skip_audit as implementation
    return implementation(logs, card_sha, rev_digest, source_hash, card_image, generations)


def is_legacy_history_unverified(card_sha, source_hash, card_image, generations, reload_marked, *,
                                 rev_digest=None, logs=()):
    from memvane.wiki.pipeline.review_reload import is_legacy_history_unverified as implementation
    return implementation(card_sha, source_hash, card_image, generations, reload_marked,
                          rev_digest=rev_digest, logs=logs)


def audit_log(project_root, kind):
    from memvane.wiki.pipeline.records import AuditLog
    return AuditLog(project_root, kind)


def log_rows(project_root, kind):
    from memvane.wiki.pipeline.records import log_rows as implementation
    return implementation(project_root, kind)


def suppressions(project_root, kind):
    from memvane.wiki.pipeline.records import suppressions as implementation
    return implementation(project_root, kind)


def set_suppression(project_root, kind, key, body_hash, payload):
    from memvane.wiki.pipeline.records import set_suppression as implementation
    return implementation(project_root, kind, key, body_hash, payload)


def card_image_matches(project_root, card, text, *, store=None, retirement_wiki_root=None, require_read=False):
    from memvane.wiki.pipeline.records import card_image_matches as implementation
    return implementation(project_root, card, text, store=store, retirement_wiki_root=retirement_wiki_root,
                          require_read=require_read)


def pruned_revision(project_root, revision, *, observe=False, regenerate=False):
    from memvane.wiki.pipeline.records import pruned_revision as implementation
    return implementation(project_root, revision, observe=observe, regenerate=regenerate)


def record_pruned_revisions(project_root, target_path, revisions, *, deleted, identity):
    from memvane.wiki.pipeline.prune_receipts import record_pruned_revisions as implementation
    return implementation(project_root, target_path, revisions, deleted=deleted, identity=identity)


def pending_prunes(project_root):
    from memvane.wiki.pipeline.prune_receipts import pending_prunes as implementation
    return implementation(project_root)


def prune_files(project_root, intent):
    from memvane.wiki.pipeline.prune_receipts import prune_files as implementation
    return implementation(project_root, intent)


def clear_prune_intent(project_root, intent):
    from memvane.wiki.pipeline.prune_receipts import clear_prune_intent as implementation
    return implementation(project_root, intent)


def cooling_keys(project_root, scope):
    from memvane.wiki.pipeline.records import cooling_keys as implementation
    return implementation(project_root, scope)


def cooldown_active(project_root, scope, key='global'):
    from memvane.wiki.pipeline.records import cooldown_active as implementation
    return implementation(project_root, scope, key)


def set_cooldown(project_root, scope, seconds, key='global'):
    from memvane.wiki.pipeline.records import set_cooldown as implementation
    return implementation(project_root, scope, seconds, key)


def queue_dedup_pairs(project_root, pairs):
    from memvane.wiki.pipeline.records import queue_dedup_pairs as implementation
    return implementation(project_root, pairs)


def dedup_queue(project_root):
    from memvane.wiki.pipeline.records import dedup_queue as implementation
    return implementation(project_root)


def finish_dedup_pair(project_root, pair_key):
    from memvane.wiki.pipeline.records import finish_dedup_pair as implementation
    return implementation(project_root, pair_key)


def pipeline_summary(project_root):
    """Read-only counts of the ledger tables and the hook edit inbox; creates and locks nothing."""
    from memvane.wiki.pipeline.summary import pipeline_summary as implementation
    return implementation(project_root)


def maintain(project_root, *, wiki_root, source_roots):
    """One bounded retention pass; the caller holds ``.compile-run.lock``."""
    from memvane.wiki.pipeline.retention import maintain as implementation
    from memvane.wiki.pipeline.store import open_pipeline
    with open_pipeline(project_root) as store:
        return implementation(store, wiki_root=wiki_root, source_roots=source_roots)
