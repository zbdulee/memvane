"""Public wiki intake operations."""
from __future__ import annotations

from memvane.wiki.intake.types import (QUEUE_SCAN_MAX_BYTES, SESSION_START_ACCEPTED_TRIGGERS,
                                        GrantUncertain, HOOK_LOCK_SECONDS, POST_TOOL_TRIGGER)


def scan_collections(roots, scope, index, max_files=200, max_bytes=5000000, *, wiki_only=False):
    from memvane.wiki.intake.source_scan import scan_collections as implementation
    return implementation(roots, scope, index, max_files, max_bytes, wiki_only=wiki_only)


def collection_roots(roots):
    from memvane.wiki.intake.source_scan import _collection_roots as implementation
    return implementation(roots)


def schema3_wiki_cards(root, *, limits=None, select_paths=None, usage=None, preferred=(), bounded=False, selected=None, deadline=None):
    """``(sorted card paths, skipped count)`` of the regular ``.md`` cards under a wiki root.

    Dot segments, the root meta pages and links are not cards; a file the
    store would not admit (not owned, linked, over ``MAX_BODY``) is counted in
    ``skipped`` and never read. More than ``MAX_MEMBERS`` cards raises
    ``IndexContractError('schema3_wiki_too_many_cards')``. An optional
    ``(members, bytes)`` limit bounds the same census for admission callers.
    For a bounded census, ``selected`` can be a zero-argument route resolver
    called only when head membership can affect which cards fit.
    """
    from memvane.wiki.intake.source_scan import schema3_wiki_cards as implementation
    return implementation(root, limits=limits, select_paths=select_paths, usage=usage,
                          preferred=preferred, bounded=bounded, selected=selected, deadline=deadline)


def schema3_sources(decision, handle, deadline, *, raw_scan=None):
    """``{project-relative path: (sha256, byte_length, tracked_state)}`` of the raw roots.

    ``tracked_state`` is ``tracked``, ``untracked`` or ``unknown``. A completed
    scan also sets ``raw_scan['snapshot']`` (``{collection/relative: sha256}``);
    a scan over its bounds returns ``{}`` and sets no snapshot.
    """
    from memvane.wiki.intake.source_scan import schema3_sources as implementation
    return implementation(decision, handle, deadline, raw_scan=raw_scan)



def record_grant(decision, kind, *, engine=None, wait=HOOK_LOCK_SECONDS):
    from memvane.wiki.intake.wiki_discovery import record_grant as implementation
    return implementation(decision, kind, engine=engine, wait=wait)



def activate_grant(decision, kind, grant, *, wait=HOOK_LOCK_SECONDS):
    from memvane.wiki.intake.wiki_discovery import activate_grant as implementation
    return implementation(decision, kind, grant, wait=wait)



def revoke_grant(decision, grant, *, wait=HOOK_LOCK_SECONDS):
    from memvane.wiki.intake.wiki_discovery import revoke_grant as implementation
    return implementation(decision, grant, wait=wait)



def observe_grants(decision):
    from memvane.wiki.intake.wiki_discovery import observe_grants as implementation
    return implementation(decision)



def seed_source_snapshot(decision, baseline, *, generation, replace_inert=False):
    from memvane.wiki.intake.wiki_discovery import seed_source_snapshot as implementation
    return implementation(decision, baseline, generation=generation, replace_inert=replace_inert)


def drain_after_sync(decision, observed, *, recheck, view_generation=None, raw_snapshot=None,
                     previous_generation=None):
    from memvane.wiki.intake.wiki_discovery import drain_after_sync as implementation
    return implementation(decision, observed, recheck=recheck, view_generation=view_generation,
                          raw_snapshot=raw_snapshot, previous_generation=previous_generation)


def supersession_witness(root, decision, revision, payload):
    from memvane.wiki.intake.discovery_policy import supersession_witness as implementation
    return implementation(root, decision, revision, payload)



def enqueue_payload(payload, *, pending_only=False, selected_route=None):
    from memvane.wiki.intake.wiki_compile_enqueue import enqueue_payload as implementation
    if selected_route is None:
        return implementation(payload, pending_only=pending_only)
    return implementation(payload, pending_only=pending_only, selected_route=selected_route)



def enqueue_changed_sources(project_root, config, changed_files, *, session_start=False, initial_backfill=None, engine=None):
    from memvane.wiki.intake.wiki_compile_enqueue import enqueue_changed_sources as implementation
    return implementation(project_root, config, changed_files, session_start=session_start, initial_backfill=initial_backfill, engine=engine)



def source_record(path_value, cwd, project_root, config, engine, trigger=POST_TOOL_TRIGGER, *, policy_required=False):
    from memvane.wiki.intake.wiki_compile_enqueue import _source_record as implementation
    return implementation(path_value, cwd, project_root, config, engine, trigger, policy_required=policy_required)



def queued_revision_keys(path, limit=None):
    from memvane.wiki.intake.wiki_compile_enqueue import _queued_revision_keys as implementation
    return implementation(path, limit)



def append_source_jobs(path, records):
    from memvane.wiki.intake.wiki_compile_enqueue import _append_jsonl as implementation
    return implementation(path, records)



def coalesce_claimed_jobs(rows, *, source_ids=None):
    from memvane.wiki.intake.wiki_source_intent import coalesce_claimed_jobs as implementation
    return implementation(rows, source_ids=source_ids)


def revision_key(record):
    from memvane.wiki.intake.wiki_source_intent import revision_key as implementation
    return implementation(record)



def settled_job(bound, job):
    from memvane.wiki.intake.wiki_backfill import settled_job as implementation
    return implementation(bound, job)



def settle_job(bound, job, *, acknowledge_discovery=False):
    from memvane.wiki.intake.wiki_backfill import settle_job as implementation

    if acknowledge_discovery and bound is not None and 'journalPath' in bound[0]:
        from memvane.wiki.intake.discovery_claim import acknowledge_claim
        from memvane.wiki.workspace.api import recheck
        acknowledge_claim(bound[0], [(None, job)], recheck=lambda: recheck(bound))
    return implementation(bound, job, settle_pending=acknowledge_discovery)



def reconcile_discards(bound, *, claimed_rows=None):
    from memvane.wiki.intake.wiki_backfill import reconcile_discards as implementation
    return implementation(bound, claimed_rows=claimed_rows)



def write_discard_receipt(job):
    from memvane.wiki.intake.wiki_backfill import write_discard_receipt as implementation
    return implementation(job)



def notify(paths, *, cwd, host, origin):
    from memvane.wiki.intake.external_edits import notify as implementation
    return implementation(paths, cwd=cwd, host=host, origin=origin)



def drain(decision, *, recheck, owner=None):
    from memvane.wiki.intake.external_edits import drain as implementation
    return implementation(decision, recheck=recheck, owner=owner)
