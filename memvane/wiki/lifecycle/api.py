"""Public lifecycle operations."""
from __future__ import annotations

from memvane.kernel.paths import GIT_TIMEOUT_SECONDS
from memvane.wiki.lifecycle.types import UNTRACKED


def tracked_states(root, paths, head_oid, *, budget=GIT_TIMEOUT_SECONDS):
    from memvane.wiki.lifecycle.git_branch_safety import tracked_states as implementation
    return implementation(root, paths, head_oid, budget=budget)


def run_lifecycle(project):
    from memvane.wiki.lifecycle.wiki_lifecycle_request import run_lifecycle as implementation
    return implementation(project)


def retire_card(root, wiki_root, selected, card, expected, proof_hash, *,
                strict_ownership=False, verify_before_detach=None):
    from memvane.wiki.lifecycle.wiki_source_retire import retire_card as implementation
    return implementation(root, wiki_root, selected, card, expected, proof_hash,
                          strict_ownership=strict_ownership, verify_before_detach=verify_before_detach)


def retirement_counts(main_root, *, state_root=None):
    """Read-only confirmed retirement vs unconfirmed archive counts."""
    from memvane.wiki.lifecycle.prune_unlink import retirement_counts as implementation
    return implementation(main_root, state_root=state_root)


def retire_deleted_source(root, config, selected, collection, rel, prior_hash, *, lineage=None, deadline=None):
    from memvane.wiki.lifecycle.wiki_source_retire import retire_deleted_source as implementation
    return implementation(root, config, selected, collection, rel, prior_hash, lineage=lineage, deadline=deadline)


def run_pass(cwd, *, now=None):
    """One lifecycle run in this process (``wiki_lifecycle.run``); the child runs the same."""
    from memvane.wiki.lifecycle.wiki_lifecycle import run as implementation
    return implementation(cwd, now=now)


def dry_run(cwd, *, now=None):
    """The read-only lifecycle census (``wiki_lifecycle.dry_run``)."""
    from memvane.wiki.lifecycle.wiki_lifecycle import dry_run as implementation
    return implementation(cwd, now=now)


def lint_summary(root):
    """The last wiki lint result of ``root`` (``wiki_lint.summary``); None where the lint is off."""
    from memvane.wiki.lifecycle.wiki_lint import summary as implementation
    return implementation(root)


def preview_wiki_trash(targets):
    """Seal the wiki trash of proved main targets within one apply call's bounds (no CLI, no writes)."""
    from memvane.wiki.lifecycle.wiki_trash import preview_wiki_trash as implementation
    return implementation(targets)


def refresh_wiki_trash_inventory(targets):
    """Run the official host listings for projects with trash and an inventory cache miss."""
    from memvane.wiki.lifecycle.wiki_trash import refresh_wiki_trash_inventory as implementation
    return implementation(targets)


def empty_wiki_trash(targets, preview_sha256, plan):
    from memvane.wiki.lifecycle.wiki_trash_apply import empty_wiki_trash as implementation
    return implementation(targets, preview_sha256, plan)


def trash_preview(run):
    from memvane.wiki.lifecycle.wiki_trash_service import preview as implementation
    return implementation(run)


def trash_apply(run, preview_sha256):
    from memvane.wiki.lifecycle.wiki_trash_service import apply as implementation
    return implementation(run, preview_sha256)


def trash_refresh(run_action, notify):
    from memvane.wiki.lifecycle.wiki_trash_service import refresh as implementation
    return implementation(run_action, notify)


def settle_permanent_deletions(root, wiki_root, *, now=None):
    from memvane.wiki.lifecycle.wiki_trash_apply import settle_permanent_deletions as implementation
    return implementation(root, wiki_root, now=now)


def recover_pending_retirements(root, wiki_root, selected):
    from memvane.wiki.lifecycle.prune_unlink import has_pending_retire_intents, recover_retirements

    # Rule 1: only cleared detach intents allow the upgrade to read the owned image.
    recover_retirements(root, wiki_root, selected, lambda _message: None)
    return not has_pending_retire_intents(root)


def settle_absent_proofs(root, wiki_root, *, now=None):
    from memvane.wiki.lifecycle.wiki_trash_apply import settle_absent_proofs as implementation
    return implementation(root, wiki_root, now=now)


def card_visibility_change(root, old_policy, new_policy):
    """``{hidden, unhidden, unhiddenBytes, truncated, usage}`` of the cards a skip policy change affects."""
    from memvane.wiki.lifecycle.wiki_lifecycle_preview import card_visibility_change as implementation
    return implementation(root, old_policy, new_policy)
