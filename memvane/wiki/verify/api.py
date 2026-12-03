"""Public wiki verification operations."""
from __future__ import annotations


def compile_intent_id(result):
    from memvane.wiki.verify.intent_ack import _compile_intent_id as implementation
    return implementation(result)


def supersede_compile_intent(path):
    from memvane.wiki.verify.intent_ack import _supersede_compile_intent as implementation
    return implementation(path)


def run(root, config, compile_cfg, produced_targets=None, *, now=None):
    from memvane.wiki.verify.wiki_verify_worker import run as implementation
    return implementation(root, config, compile_cfg, produced_targets=produced_targets, now=now)


def enqueue_review(root, job, image=None, *, generation=None):
    from memvane.wiki.verify.review_queue import enqueue_review as implementation
    return implementation(root, job, image, generation=generation)


def publish_first_card(root, wiki_root, job, image, *, review, manifest):
    from memvane.wiki.verify.review_queue import publish_first_card as implementation
    return implementation(root, wiki_root, job, image, review=review, manifest=manifest)


def pending_source_review(root, config, revision, *, reuse=True):
    from memvane.wiki.verify.review_queue import pending_source_review as implementation
    return implementation(root, config, revision, reuse=reuse)


def source_body_hash(text):
    from memvane.wiki.verify.verify_ledger import source_body_hash as implementation
    return implementation(text)


def stamp_verification(path, status, engine, mode, body_hash, source_spans=None):
    from memvane.wiki.verify.verification_stamp import stamp_verification as implementation
    return implementation(path, status, engine, mode, body_hash, source_spans=source_spans)



def v1_reviews(root, config):
    from memvane.wiki.verify.review_queue import v1_reviews as implementation
    return implementation(root, config)


def reload_unreviewed(root, config):
    from memvane.wiki.verify.review_queue import reload_unreviewed as implementation
    return implementation(root, config)


def enqueue_manual_review(root, config, target_rel, *, engine=None):
    """Explicit re-verify of one card (never from a background loop): see ``review_queue``."""
    from memvane.wiki.verify.review_queue import enqueue_manual_review as implementation
    return implementation(root, config, target_rel, engine=engine)


def enqueue_manual_recompile(root, config, target_rel):
    """Explicit forced recompile of one card's source (never from a background loop)."""
    from memvane.wiki.verify.review_queue import enqueue_manual_recompile as implementation
    return implementation(root, config, target_rel)


def latest_verify_outcomes(project_root):
    """Read-only ``{target_path: {verdict, result, reasons, engine, ts, jobState, jobReason}}``."""
    from memvane.wiki.verify.review_queue import latest_verify_outcomes as implementation
    return implementation(project_root)


def v1_pending_verify_count(project_root):
    """Non-empty lines of the 1.x ``verify-queue.jsonl`` while a 1.x cutover is pending, else 0."""
    from memvane.wiki.verify.review_queue import v1_pending_verify_count as implementation
    return implementation(project_root)
