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


def verification_environment(root, compile_cfg, engine):
    from memvane.wiki.verify.wiki_verify_worker import verification_environment as implementation
    return implementation(root, compile_cfg, engine)


def verify_provider_engines(compile_cfg, job):
    from memvane.wiki.verify.wiki_verify_worker import verify_provider_engines as implementation
    return implementation(compile_cfg, job)


def has_runnable_deferred_reviews(root, config=None):
    from memvane.wiki.verify.review_queue import has_runnable_deferred_reviews as implementation
    return implementation(root, config)


def review_policy_known(root, skip_paths=None, *, config=None):
    from memvane.wiki.verify.wiki_verify_worker import review_policy_known as implementation
    return implementation(root, skip_paths, config=config)


def remember_deferred_review_offer(root):
    from memvane.wiki.verify.review_queue import remember_deferred_review_offer as implementation
    return implementation(root)


def regeneration_review_current(root, config, job, guard):
    from memvane.wiki.verify.review_queue import auto_resume_state

    return bool(job and auto_resume_state(root, config, {**job, '_autoReverify': guard}, True) == 'ready')


def enqueue_review(root, job, image=None, *, generation=None):
    from memvane.wiki.verify.review_queue import enqueue_review as implementation
    return implementation(root, job, image, generation=generation)


def publish_first_card(root, wiki_root, job, image, *, review, manifest, expected_target_sha=None):
    from memvane.wiki.verify.review_queue import publish_first_card as implementation
    return implementation(root, wiki_root, job, image, review=review, manifest=manifest,
                          expected_target_sha=expected_target_sha)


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


def v1_verdicts(root, config):
    from memvane.wiki.verify.verdict_proof import v1_verdicts as implementation
    return implementation(root, config)


def reload_payloads(root, config, *, selected_route=None):
    from memvane.wiki.verify.review_queue import reload_payloads as implementation
    return implementation(root, config, selected_route=selected_route)


def reload_unreviewed(root, config):
    from memvane.wiki.verify.review_queue import reload_unreviewed as implementation
    return implementation(root, config)


def reconcile_unreviewed(root, config, *, selected_route=None, recovered=False):
    from memvane.wiki.verify.review_queue import reconcile_unreviewed as implementation
    return implementation(root, config, selected_route=selected_route, recovered=recovered)


def verify_outcome_index(project_root, *, target_paths=None):
    """Read-only revision-bound verify index; ``target_paths`` reads only those cards' ledger rows."""
    from memvane.wiki.verify.verdict_proof import verify_outcome_index as implementation
    if target_paths is None:
        return implementation(project_root)
    return implementation(project_root, target_paths)


def verify_transition_counts(project_root):
    from memvane.wiki.verify.verdict_proof import verify_transition_counts as implementation

    return implementation(project_root)


def match_verify_outcome(index, target_path, card_sha256, revisions, *, source_hash=None):
    from memvane.wiki.verify.verdict_proof import match_verify_outcome as implementation
    return implementation(index, target_path, card_sha256, revisions, source_hash=source_hash)


def manual_source_proof(root, config, revisions):
    """Digest and freshness of the current sources named by a card."""
    from memvane.wiki.verify.review_queue import manual_source_proof as implementation
    return implementation(root, config, revisions)


def manual_engine_context(root):
    """Read producing engine evidence once for a locked batch of manual requests."""
    from memvane.wiki.verify.review_queue import _latest_engines
    return _latest_engines(root)


def enqueue_manual_review(root, config, target_rel, *, engine=None, approval=None,
                          before_insert=None, progress=None, engine_context=None):
    """Explicit re-verify of one card (never from a background loop): see ``review_queue``."""
    from memvane.wiki.verify.review_queue import enqueue_manual_review as implementation
    if approval is None:
        return implementation(root, config, target_rel, engine=engine)
    return implementation(root, config, target_rel, engine=engine, approval=approval,
                          before_insert=before_insert, progress=progress, engine_context=engine_context)


def enqueue_manual_recompile(root, config, target_rel, *, approval=None, before_insert=None,
                             progress=None, engine_context=None):
    """Explicit forced recompile of one card's source (never from a background loop)."""
    from memvane.wiki.verify.review_queue import enqueue_manual_recompile as implementation
    if approval is None:
        return implementation(root, config, target_rel)
    return implementation(root, config, target_rel, approval=approval, before_insert=before_insert,
                          progress=progress, engine_context=engine_context)


def latest_verify_outcomes(project_root):
    """Read-only ``{target_path: {verdict, result, reasons, engine, ts, jobState, jobReason}}``."""
    from memvane.wiki.verify.review_queue import latest_verify_outcomes as implementation
    return implementation(project_root)


def v1_pending_verify_count(project_root):
    """Non-empty lines of the 1.x ``verify-queue.jsonl`` while a 1.x cutover is pending, else 0."""
    from memvane.wiki.verify.review_queue import v1_pending_verify_count as implementation
    return implementation(project_root)
