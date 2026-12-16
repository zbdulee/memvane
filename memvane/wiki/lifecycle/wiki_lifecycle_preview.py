"""Read-only lifecycle census."""
from pathlib import Path
import sqlite3

from memvane.settings import api as qmd_config
from memvane.wiki.card import api as wc
from memvane.wiki.lifecycle import wiki_lifecycle as lifecycle
from memvane.wiki.pipeline import api as pipeline


def _preview_ownership(report, root, wiki_root, pages, infos, now):
    from memvane.wiki.lifecycle import wiki_prune
    try:
        with pipeline.open_pipeline_preview(root) as store:
            report["prune"] = wiki_prune.report(root, wiki_root, pages, max_bytes=lifecycle.MAX_CARD_BYTES,
                                                now=now, preview_store=store)
            lifecycle.hold_unproved_ownership(
                infos, wiki_root,
                lambda card, text: pipeline.card_image_matches(
                    root, card, text, store=store, retirement_wiki_root=wiki_root),
                strict_image_matches=lambda card, text: pipeline.card_image_matches(
                    root, card, text, store=store))
        return
    except FileNotFoundError:
        report["prune"] = wiki_prune.report(root, wiki_root, pages, max_bytes=lifecycle.MAX_CARD_BYTES, now=now)
        return
    except (OSError, ValueError, sqlite3.Error):
        report["pruneLedger"] = "unavailable"
    report["prune"] = wiki_prune.report(root, wiki_root, pages, max_bytes=lifecycle.MAX_CARD_BYTES, now=now)
    lifecycle.hold_unproved_ownership(infos, wiki_root, lambda card, text: False,
                                      strict_image_matches=lambda card, text: False)


def dry_run(cwd: str, *, now=None) -> dict:
    """Read-only census of every card with the same judgement and guard as `run`.

    Writes nothing (no card, lifecycle state, log, lock, queue or archive) and
    does not consult the selected route, so it can be pointed at a project
    before the lifecycle is installed there. It does run the same read-only
    git judgement, so `held` counts cards the run would keep. `changed` cards are those whose
    recorded source hash differs (they would be regenerated, not deleted).
    """
    found = qmd_config.find_project_config(cwd)
    root = Path(found["projectRoot"]).resolve()
    config = found["config"]
    compile_cfg = config.get("compile") if isinstance(config.get("compile"), dict) else {}
    scan_cfg = compile_cfg.get("sourceScan") if isinstance(compile_cfg.get("sourceScan"), dict) else {}
    report = {"dryRun": True, "projectRoot": str(root), "indexing": config.get("indexing") is True,
              "sourceScanEnabled": bool(scan_cfg.get("enabled", True)), "cards": 0,
              "counts": {"keep": 0, "changed": 0, "backfill": 0, "missing": 0,
                         "legacyMissing": 0, "retire": 0, "undecidable": 0, "manual": 0},
              "undecidableReasons": {}, "held": 0, "heldReasons": {}, "gitSkip": None,
              "skip": None, "guard": None, "prune": None}
    wiki_root = wc.wiki_root_of(root, config)
    if wiki_root is None or wiki_root.is_symlink():
        report["skip"] = "unsafe_wiki_path"
        return report
    if not wiki_root.is_dir():
        report["skip"] = "no_wiki"
        return report
    pages = lifecycle.card_paths(wiki_root)
    report["cards"] = len(pages)
    allow_roots = wc.allow_roots_of(config)
    known = lifecycle.known_collections(config)
    label = qmd_config.resolver(root, config)
    skip_paths = qmd_config.SkipPaths.policy(root, qmd_config.SkipPaths.for_generation(config), physical=True)
    infos = {page: lifecycle.inspect_card(page, root, allow_roots, known, label, skip_paths=skip_paths)
             for page in pages}
    facts, git_hold = lifecycle.git_facts(root)
    if facts is not None:
        from memvane.wiki.lifecycle import git_branch_safety
        report["gitSkip"] = ("linked_worktree" if facts["linked"]
                             else git_branch_safety.operation_in_progress(facts))
    by_rel = {page.relative_to(wiki_root).as_posix(): info for page, info in infos.items()}
    lifecycle.hold_invisible_sources(by_rel, wiki_root, root, facts, git_hold)
    _preview_ownership(report, root, wiki_root, pages, by_rel, now)
    counts = report["counts"]
    reasons = report["undecidableReasons"]
    names = {lifecycle.KEEP: "keep", lifecycle.BACKFILL: "backfill", lifecycle.MISSING: "missing",
             lifecycle.LEGACY_MISSING: "legacyMissing", lifecycle.UNPROVEN: "undecidable",
             lifecycle.UNVERIFIABLE: "retire", lifecycle.REGENERATE_UNVERIFIABLE: "changed",
             lifecycle.UNDECIDABLE: "undecidable"}
    for info in infos.values():
        if info is None:
            counts["manual"] += 1
            continue
        state = info["state"]
        reason = info.get("reason")
        if state == lifecycle.HELD:
            # Counted under its judged category; `held` says how many survive.
            report["held"] += 1
            why = reason.split(": ", 1)[-1] if reason else "unknown"
            report["heldReasons"][why] = report["heldReasons"].get(why, 0) + 1
            state, reason = info["heldFrom"], None
        if state == lifecycle.KEEP:
            changed = lifecycle.changed_sources(info)
            if changed is None:
                state, reason = lifecycle.UNDECIDABLE, "source_unreadable"
            elif changed:
                counts["changed"] += 1
                continue
        counts[names[state]] += 1
        if state in (lifecycle.UNDECIDABLE, lifecycle.UNPROVEN):
            reasons[reason or "unknown"] = reasons.get(reason or "unknown", 0) + 1
    report["guard"] = lifecycle.guard_verdict(infos)
    return report


def card_visibility_change(root, old_policy, new_policy):
    """Cards a skip policy change hides or shows again, read within the wiki byte bound."""
    from memvane.store.api import regular
    from memvane.store.types import MAX_BODY, MAX_WIKI_BYTES
    from memvane.wiki.intake.api import schema3_wiki_cards
    usage = {}
    if not root.is_symlink():
        schema3_wiki_cards(root, usage=usage, bounded=True)
    hidden, unhidden = [], []
    unhidden_bytes = read_bytes = 0
    truncated = usage.get('unselectedMembers', 0) > 0
    for rel in usage.get('paths', ()):
        try:
            raw, _, _ = regular(root, rel, MAX_BODY)
            body = raw.decode('utf-8')
        except (OSError, UnicodeError, ValueError):
            continue
        read_bytes += len(raw)
        if read_bytes > MAX_WIKI_BYTES:
            truncated = True
            break
        was_hidden = not wc.card_sources_allowed(body, old_policy, declared_only=True)
        now_hidden = not wc.card_sources_allowed(body, new_policy, declared_only=True)
        if not was_hidden and now_hidden:
            hidden.append(rel)
        elif was_hidden and not now_hidden:
            unhidden.append(rel)
            unhidden_bytes += len(raw)
    usage.pop('paths', None)
    return dict(hidden=hidden, unhidden=unhidden, unhiddenBytes=unhidden_bytes, truncated=truncated, usage=usage)
