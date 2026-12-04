"""Recoverable selected-wiki retirement after a proved raw source deletion."""
from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import sqlite3
import stat
import time
from pathlib import Path

from memvane.wiki.card.api import archive_card
from memvane.wiki.workspace import api as cp
from memvane.settings import types as project_types
from memvane.wiki.card import api as wiki_card
from memvane.wiki.workspace import api as workspace_files
from memvane.wiki.workspace import api as wiki_selected_laya
from memvane.wiki.card import api as yaml_scalars
from memvane.wiki.pipeline import api as pipeline
from memvane.settings.api import is_wiki_meta_page

from memvane.wiki.card.types import AUTO_START_RE, FRONTMATTER_RE
MAX_CARD_BYTES = 5_000_000
# Wall clock of one whole-wiki scan under the card and wiki locks. The wiki has
# no card-count bound; at about 1 ms a card (20,000 cards in about 4 s) this
# scan ends long before the bound, which only stops a pathological wiki
# (``blocked``: the caller keeps its row or retries on the next run).
SCAN_SECONDS = 60.0




_LINEAGE_CACHE: dict = {}
LINEAGE_CACHE_SECONDS = 60.0


def _lineage_for(root: Path):
    """``(judge|None, hold_reason|None)``, reused per process while HEAD holds still.

    The compile worker retires one ``sourceDelete`` row per call; one judge
    keeps its HEAD tree and branch-tip lookups bounded across those rows.
    """
    import time
    from memvane.wiki.lifecycle import git_branch_safety
    cached = _LINEAGE_CACHE.get(str(root))
    if (cached is not None and time.monotonic() - cached[1] < LINEAGE_CACHE_SECONDS
            and cached[0].still_valid()):
        return cached[0], None
    judge, reason = git_branch_safety.deletion_gate(root)
    if judge is not None:
        _LINEAGE_CACHE[str(root)] = (judge, time.monotonic())
    else:
        _LINEAGE_CACHE.pop(str(root), None)
    return judge, reason


def _lineage_blockers(lineage, rel: str, cards) -> list:
    """``[(card, reason)]`` of every one of ``cards`` that must keep ``rel``."""
    if lineage is None:
        return []
    blockers = []
    for card in cards:
        verdict, reason = lineage.judge(rel, card)
        if verdict != 'retire':
            blockers.append((card, reason))
    return blockers


HELD_STATE_VERSION = 1
MAX_HELD_STATE = 4096


def _held_state_path(root: Path) -> Path:
    """Last logged hold per source: a derived, rebuildable file outside the 1.x contract."""
    return workspace_files.state_dir() / (
        workspace_files.project_key(str(root), None) + '-wiki-held.json')


def _held_state(root: Path) -> tuple[Path, dict]:
    path = _held_state_path(root)
    state = workspace_files.read_state(path)
    held = state.get('held') if state.get('version') == HELD_STATE_VERSION else None
    return path, held if isinstance(held, dict) else {}


def _save_held_state(path: Path, held: dict) -> None:
    if len(held) > MAX_HELD_STATE:
        held = dict(sorted(held.items())[-MAX_HELD_STATE:])
    try:
        # Ignored: losing it only logs one held line again on the next pass.
        workspace_files.write_state_atomic(path, {'version': HELD_STATE_VERSION, 'held': held})
    except Exception:  # noqa: BLE001
        pass


def _log_held_change(root, selected, rel, citing, blockers, wiki_root) -> None:
    """Log the cards that hold a citing bundle once per change of that set.

    Runs under the card and wiki locks, so the lifecycle and the compile
    worker see one state; repeated passes over the same held bundle, in one
    lifecycle run or across runs, log nothing new.
    """
    path, held = _held_state(root)
    names = sorted(Path(card).relative_to(wiki_root).as_posix() for card, _ in blockers)
    if not blockers or len(citing) < 2:
        if rel in held:
            del held[rel]
            _save_held_state(path, held)
        return
    if held.get(rel) == names:
        return
    texts = dict(citing)
    written = [_record_held(root, selected, card, texts[card], reason, wiki_root)
               for card, reason in blockers]
    if all(written):
        held[rel] = names
        _save_held_state(path, held)


def _coverage_stamp(root, proof):
    stamps = []
    for revision in proof:
        try:
            path = (root / revision['path']).resolve(strict=True)
            info = path.stat()
            stamps.append([str(path), info.st_dev, info.st_ino, info.st_mode, info.st_size,
                           info.st_ctime_ns, info.st_mtime_ns])
        except (OSError, RuntimeError):
            stamps.append(None)
    return stamps


def _coverage_page_stamp(card):
    from memvane.store.types import MAX_BODY
    info = card.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_size > MAX_BODY or card.resolve() != card):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def _coverage_candidate(root, card, proof, row_path, decision, skips):
    """Re-read the actual image and verify its complete current source proof."""
    try:
        page = _coverage_page_stamp(card)
        if page is None:
            return None
        source = _coverage_stamp(root, proof)
        text = _read_retire_page(card)
        current = [yaml_scalars.normalize_source_revision(item) for item in wiki_card.card_revisions(text)]
        if current != proof:
            return None
        if not wiki_card.verified_wiki_row({'path': row_path, 'body': text}, decision,
                                           source_skip_paths=skips, current_source=True):
            return None
        if page == _coverage_page_stamp(card) and source == _coverage_stamp(root, proof):
            return page, source
    except (OSError, RuntimeError, ValueError, UnicodeError):
        pass
    return None


def _coverage_still_valid(root, evidence):
    try:
        return all(page_stamp == _coverage_page_stamp(card)
                   and source_stamp == _coverage_stamp(root, proof)
                   for card, proof, (page_stamp, source_stamp) in evidence)
    except (OSError, RuntimeError, ValueError):
        return False


def _uncovered_shared_cards(root, wiki_root, selected, shared_cards, observed, retiring,
                            key, deleted, deadline, wiki_signature, coverage):
    from memvane.store import api as store
    if time.monotonic() >= deadline:
        return {'state': 'retire_scan_deadline', 'survivors': []}
    if not shared_cards:
        return None
    wiki_name = next((item['name'] for item in selected[0]['collections']
                      if item['role'] == 'wiki' and Path(item['sourceRoot']).resolve() == wiki_root), None)
    if wiki_name is None:
        return {'state': 'blocked', 'survivors': []}
    expired = {'state': 'retire_scan_deadline', 'survivors': []}
    groups = []
    present = {}
    for card, text, revisions in shared_cards:
        if time.monotonic() >= deadline:
            return expired
        survivors = set()
        for item in revisions:
            identity = key(item)
            if identity == deleted:
                continue
            if identity not in present:
                source = root / item['path']
                present[identity] = source.exists() or source.is_symlink()
            if present[identity]:
                survivors.add(identity)
        groups.append((card, text, survivors))

    # Every card carrying the deleted path is ineligible as independent
    # coverage. Index the remaining cards once, then verify each candidate
    # once even when thousands of old cards cite the same surviving source.
    skips = tuple(selected[0].get('recallSettings', {}).get('skipPaths', ()))
    admitted = set(store.admitted_paths(None, (card.relative_to(wiki_root).as_posix()
                                              for card, _ in observed), patterns=skips))
    candidates = defaultdict(list)
    proofs = {}
    for card, proof in observed:
        if time.monotonic() >= deadline:
            return expired
        if card.relative_to(wiki_root).as_posix() not in admitted or any(item is None for item in proof):
            continue
        identities = {key(item) for item in proof}
        if deleted not in identities:
            for identity in identities:
                if present.get(identity):
                    candidates[identity].append(card)
                    proofs[card] = proof
    state_key = workspace_files.project_key(str(root), 'shared-retire\n' + str(wiki_root) + '\n' + deleted[1])
    checkpoint = workspace_files.state_dir() / (state_key + '-wiki-source-coverage.json')
    signature = [wiki_signature, list(deleted), selected[0].get('scopeId'),
                 selected[0].get('collections'), selected[0].get('recallSettings')]
    previous = workspace_files.read_state(checkpoint)
    saved = previous.get('checked') if previous.get('signature') == signature else None
    saved = saved if isinstance(saved, dict) else {}
    checked = {}
    covered = {}
    trusted = {}

    # A positive checkpoint only orders probes. It cannot authorize a retirement.
    def hint(card):
        prior = saved.get(card.relative_to(wiki_root).as_posix())
        return not (isinstance(prior, list) and len(prior) == 2 and prior[0] is True)

    for identity, pages in candidates.items():
        for card in sorted(pages, key=hint):
            if time.monotonic() >= deadline:
                # Losing it only repeats read-only checks. Mutation still
                # needs complete coverage and the ordinary archive guards.
                if checked:
                    workspace_files.write_state_atomic(checkpoint, {
                        'signature': signature, 'checked': {**saved, **checked}})
                return expired
            if card not in trusted:
                rel = card.relative_to(wiki_root).as_posix()
                stamp = _coverage_stamp(root, proofs[card])
                held = saved.get(rel)
                if (isinstance(held, list) and len(held) == 2 and held[0] is False
                        and held[1] == stamp):
                    trusted[card] = None
                else:
                    trusted[card] = _coverage_candidate(root, card, proofs[card], wiki_name + '/' + rel,
                                                        selected[0], skips)
                    if stamp != _coverage_stamp(root, proofs[card]):
                        return expired
                checked[rel] = [trusted[card] is not None, stamp]
            if trusted[card]:
                covered[identity] = card
                break
    shared = set()
    for card, text, survivors in groups:
        if time.monotonic() >= deadline:
            if checked:
                workspace_files.write_state_atomic(checkpoint, {
                    'signature': signature, 'checked': {**saved, **checked}})
            return expired
        if survivors <= covered.keys():
            retiring.append((card, text))
            witnesses = {covered[identity] for identity in survivors}
            coverage[card] = (survivors, [(page, proofs[page], trusted[page]) for page in sorted(witnesses)])
        else:
            shared.update(survivors)
    if previous:
        # The cursor is derived. A failed unlink only retains checked proofs.
        try:
            checkpoint.unlink(missing_ok=True)
        except OSError:
            pass
    return {'state': 'shared_pending', 'survivors': sorted(shared)} if shared else None


def _read_retire_page(card):
    return card.read_bytes().decode('utf-8')


def _read_source_proof(card, wiki_root):
    subpath = card.relative_to(wiki_root)
    if any(part.startswith('.') for part in subpath.parts) or is_wiki_meta_page(subpath):
        return None
    if card.is_symlink() or card.resolve() != card or card.stat().st_size > MAX_CARD_BYTES:
        raise ValueError('unsafe_retire_page')
    text = _read_retire_page(card)
    if not wiki_card.card_sources_allowed(text, ()):
        return None
    match = FRONTMATTER_RE.match(text)
    if match is None:
        return None
    revisions = wiki_card.frontmatter_source_revisions(match.group(1))
    normalized = [yaml_scalars.normalize_source_revision(item) for item in revisions]
    return normalized or None


def _retirement_census(root, wiki_root, deadline):
    from memvane.wiki.lifecycle import census_progress
    state_key = workspace_files.project_key(str(root), 'source-retire\n' + str(wiki_root))
    checkpoint = workspace_files.state_dir() / (state_key + '-wiki-source-census.json')
    cards = sorted(wiki_root.rglob('*.md'))
    signature = census_progress.wiki_token(wiki_root, cards)
    previous = workspace_files.read_state(checkpoint)
    start = previous.get('seen', 0)
    rows = previous.get('rows')
    if previous.get('signature') != signature:
        start, rows = 0, {}
    elif (type(start) is not int or not 0 <= start <= len(cards)
          or not _valid_proof_prefix(rows, wiki_root, cards, start)):
        logging.getLogger(__name__).warning('discarding invalid wiki source census')
        start, rows = 0, {}
    for index in range(start, len(cards)):
        if index > start and time.monotonic() >= deadline:
            workspace_files.write_state_atomic(checkpoint, {'signature': signature, 'seen': index, 'rows': rows})
            return None
        card = cards[index]
        proof = _read_source_proof(card, wiki_root)
        if proof is not None:
            rows[card.relative_to(wiki_root).as_posix()] = proof
    if time.monotonic() >= deadline:
        workspace_files.write_state_atomic(checkpoint, {'signature': signature, 'seen': len(cards), 'rows': rows})
        return None
    if previous:
        workspace_files.write_state_atomic(checkpoint, {'signature': signature, 'seen': len(cards), 'rows': rows})
    return signature, [(wiki_root / path, proof) for path, proof in rows.items()]


def _valid_proof_prefix(rows, wiki_root, cards, start):
    if not isinstance(rows, dict) or len(rows) > start:
        return False
    prefix = {card.relative_to(wiki_root).as_posix() for card in cards[:start]}
    return all(path in prefix and isinstance(proof, list) and proof
               and all(item is None or (isinstance(item, dict)
                                         and isinstance(item.get('collection'), str)
                                         and isinstance(item.get('path'), str)) for item in proof)
               for path, proof in rows.items())


def retire_deleted_source(root: Path, config: dict, selected, collection: str,
                          rel: str, prior_hash: str, *, lineage=None, deadline=None) -> dict:
    """Archive single-source machine cards; defer shared cards for regeneration.

    No source bytes or model call are needed. A shared card is never unlinked
    while it may still be the only completed account of another live source.
    The caller retains its queue row on ``shared_pending`` or ``blocked``.

    In a git checkout the absence must be a deletion in HEAD's lineage for
    every citing card (``git_branch_safety.LineageJudge``); a source that is
    only invisible on this branch, a linked worktree, an in-progress
    rebase/merge/cherry-pick/bisect or an unanswerable git returns
    ``held_branch`` and nothing is retired. ``lineage`` is the caller's
    per-run judge; without it one is opened here.
    """
    deadline_hit = {'state': 'retire_scan_deadline', 'survivors': []}
    if deadline is not None and time.monotonic() >= deadline:
        return deadline_hit
    root = Path(root).resolve()
    if not wiki_card.card_sources_allowed({'path': rel}, report=True):
        return {'state': 'blocked', 'survivors': []}
    source = root / rel
    if source.is_symlink() or source.exists():
        return {'state': 'source_reappeared', 'survivors': []}
    if lineage is None:
        lineage, hold = _lineage_for(root)
        if hold is not None:
            return {'state': 'held_branch', 'survivors': [], 'reason': hold}
    elif not lineage.still_valid():
        return {'state': 'held_branch', 'survivors': [], 'reason': 'git_state_changed'}
    wiki_root = (root / config.get('wikiPath', project_types.WIKI_REL)).resolve()
    if wiki_root.is_symlink() or not wiki_root.is_dir():
        return {'state': 'blocked', 'survivors': []}
    from memvane.settings import api as source_label
    label = source_label.resolver(root, config)

    def key(item):
        # A renamed raw collection's old label resolves by path (recall rule).
        return label(item['collection'], item['path']), item['path']
    deleted = key({'collection': collection, 'path': rel})
    expired = False
    sync_scheduled = False
    with ExitStack() as after_unlock, cp.card_write_lock(root), workspace_files.mutation_lock(root):
        wiki_selected_laya.recheck(selected)
        skips = _effective_skip_paths(root, selected)
        scan_deadline = time.monotonic() + SCAN_SECONDS
        deadline = scan_deadline if deadline is None else min(deadline, scan_deadline)
        try:
            census = _retirement_census(root, wiki_root, deadline)
        except (OSError, ValueError, UnicodeError):
            return {'state': 'blocked', 'survivors': []}
        if census is None:
            return deadline_hit
        signature, observed = census
        try:
            ledger = pipeline.open_pipeline(root, readonly=True)
        except FileNotFoundError:
            ledger = None
        except (OSError, ValueError, sqlite3.Error):
            return {'state': 'blocked', 'survivors': []}
        try:
            with ledger if ledger is not None else nullcontext():
                classified = _classify_retirements(root, wiki_root, observed, key, deleted, deadline, ledger,
                                                   skip_paths=skips)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            return {'state': 'blocked', 'survivors': []}
        if isinstance(classified, dict):
            return classified
        retiring, shared_cards, ownership_blockers = classified

        citing = retiring + [(card, text) for card, text, _ in shared_cards]
        blockers = _lineage_blockers(lineage, rel, [card for card, _ in citing])
        if lineage is not None or ownership_blockers:
            # The whole bundle stays while any card holds; name those cards.
            _log_held_change(root, selected, rel, citing, blockers or ownership_blockers, wiki_root)
        if blockers:
            return {'state': 'held_branch', 'survivors': [], 'reason': blockers[0][1]}
        if ownership_blockers:
            return {'state': 'held_ownership', 'survivors': [], 'reason': 'card_image_unproved'}
        coverage = {}
        pending = _uncovered_shared_cards(root, wiki_root, selected, shared_cards, observed,
                                          retiring, key, deleted, deadline, signature, coverage)
        if pending is not None:
            return pending
        if source.is_symlink() or source.exists():
            return {'state': 'source_reappeared', 'survivors': []}
        for card, text in retiring:
            if time.monotonic() >= deadline:
                expired = True
                break
            survivors, _ = coverage.get(card, ((), ()))
            outcome = _retire_one_deleted_card(
                root, wiki_root, selected, card, text, prior_hash, source, rel, lineage, coverage)
            if outcome == 'shared_pending':
                return {'state': 'shared_pending', 'survivors': sorted(survivors)}
            if outcome == 'gone':
                continue
            if outcome not in ('retired', 'retired_unconfirmed'):
                return {'state': outcome if outcome in ('source_reappeared', 'held_branch', 'held_ownership')
                        else 'blocked', 'survivors': []}
            if not sync_scheduled:
                # Even a later hold or fsync failure leaves this path absent.
                after_unlock.callback(wiki_selected_laya.request_sync, root, selected)
                sync_scheduled = True
            _record_retired(root, config, selected, card, text, 'source_deleted')
        if not sync_scheduled:
            # Also reconciles an old sidecar row whose canonical card disappeared.
            after_unlock.callback(wiki_selected_laya.request_sync, root, selected)
    return deadline_hit if expired else {'state': 'retired', 'survivors': []}


def _post_retire_deleted_check(root, selected, card, text, source, rel, lineage, evidence):
    wiki_selected_laya.recheck(selected)
    if not _text_allowed_under_lock(root, selected, text):
        return 'blocked'
    if not _coverage_still_valid(root, evidence):
        return 'shared_pending'
    try:
        source.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return 'blocked'
    else:
        return 'source_reappeared'
    if lineage is not None and not lineage.recheck_retire_paths([rel], card):
        return 'held_branch'
    return None


def _retire_one_deleted_card(root, wiki_root, selected, card, text, prior_hash,
                             source, rel, lineage, coverage):
    from memvane.wiki.lifecycle import prune_unlink
    try:
        loaded = prune_unlink.read_regular_bytes(card, max_bytes=MAX_CARD_BYTES)
    except FileNotFoundError:
        return 'gone'
    except OSError:
        return 'blocked'
    data = text.encode('utf-8')
    if loaded is None or card.is_symlink() or card.resolve() != card or loaded[1] != data:
        return 'blocked'
    before = loaded[0]
    try:
        owned = pipeline.card_image_matches(root, card, text, retirement_wiki_root=wiki_root, require_read=True)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return 'blocked'
    if not owned:
        return 'held_ownership'
    survivors, evidence = coverage.get(card, ((), ()))
    if not _coverage_still_valid(root, evidence):
        return 'shared_pending'
    if not archive_card(root, card, text, prior_hash):
        return 'blocked'
    post_check = lambda: _post_retire_deleted_check(root, selected, card, text, source, rel, lineage, evidence)  # noqa: E731
    return prune_unlink.retire_detach_and_commit(
        root, card, data, before.st_ino, archive_hash=prior_hash, reason='source_deleted',
        post_detach_check=post_check)


def _classify_one_card(root, wiki_root, card, normalized, ledger, skip_paths,
                       retiring, shared_cards, ownership_blockers) -> bool:
    text = _read_retire_page(card)
    writable, findings = wiki_card.auto_writable_text(text)
    if (skip_paths and wiki_card.card_has_excluded_source(text, skip_paths)) or (
            not writable and 'non_qmd_created_by' in findings):
        return True
    if not writable or any(item is None for item in normalized):
        return False
    if not pipeline.card_image_matches(
            root, card, text, store=ledger, retirement_wiki_root=wiki_root, require_read=True):
        ownership_blockers.append((card, 'card_image_unproved'))
    if len(normalized) > 1:
        shared_cards.append((card, text, normalized))
    else:
        retiring.append((card, text))
    return True


def _classify_retirements(root, wiki_root, observed, key, deleted, deadline, ledger, *, skip_paths=()):
    if skip_paths is None:
        return {'state': 'blocked', 'survivors': []}
    retiring, shared_cards, ownership_blockers = [], [], []
    for card, normalized in observed:
        if time.monotonic() >= deadline:
            return {'state': 'retire_scan_deadline', 'survivors': []}
        # A source may have several historical card revisions. The deleted
        # path, not only the last observed revision, is retired once absence
        # is rechecked under this mutation lock.
        if not any(item is not None and key(item) == deleted for item in normalized):
            continue
        if not _classify_one_card(root, wiki_root, card, normalized, ledger, skip_paths,
                                  retiring, shared_cards, ownership_blockers):
            return {'state': 'blocked', 'survivors': []}

    return retiring, shared_cards, ownership_blockers


def retire_card(root: Path, wiki_root: Path, selected, card: Path,
                expected: str, proof_hash: str, *, strict_ownership: bool = False,
                verify_before_detach=None) -> str:
    """Archive and safely detach/remove one machine card whose bytes are still ``expected``.

    The judgement is repeated under the card and wiki locks so a concurrent
    compiler rewrite, source reappearance, git/settings change or human edit is
    never retired. When ``strict_ownership`` is True, pure machine authorship
    (``automatic_source=True``) and a positive ``card_image`` ledger match are
    required. ``verify_before_detach(stage)`` runs under those locks before
    archival and again after archival/detach. ``retired_unconfirmed`` counts as
    a completed retirement with unconfirmed directory durability.
    """
    return _unlink_owned(root, wiki_root, selected, card, expected, archive_hash=proof_hash,
                         action='retired', reason=proof_hash, strict_ownership=strict_ownership,
                         verify_before_detach=verify_before_detach)


def delete_card(root: Path, wiki_root: Path, selected, card: Path, expected: str,
                reason: str, *, allowed=None, compile_cfg=None) -> str:
    """Unlink one machine card whose bytes are still ``expected``, with no archive copy.

    The same locks, path checks, byte comparison and ownership recheck as
    ``retire_card``. ``allowed()`` runs under those locks just before the rename.
    False returns ``held`` and leaves the card. The caller reports the run's
    activity and requests the laya-sync wake.
    """
    return _unlink_owned(root, wiki_root, selected, card, expected, archive_hash=None,
                         action='deleted', reason=reason, allowed=allowed, compile_cfg=compile_cfg)


def _skip_strings(values) -> tuple[str, ...]:
    return tuple(item for item in values if isinstance(item, str) and item)


def _route_skip_paths(selected) -> tuple[str, ...] | None:
    if not isinstance(selected, (tuple, list)) or not selected or not isinstance(selected[0], dict):
        return None
    recall = selected[0].get('recallSettings')
    if not isinstance(recall, dict) or not isinstance(recall.get('skipPaths'), (list, tuple)):
        return None
    raw = recall['skipPaths']
    if any(not isinstance(item, str) or not item for item in raw):
        return None
    return tuple(raw)


def _read_live_settings_skip_paths(root: Path) -> tuple[str, tuple[str, ...] | None]:
    """Read this checkout's own ``.memvane/settings.json`` without upward fallback.

    Returns ``('minimal', skips)``, ``('absent', None)``, ``('legacy', None)``,
    or ``('invalid', None)`` when the file is corrupt, non-regular, symlinked,
    unreadable, has duplicate keys, or fails minimal settings validation.
    """
    from memvane.route import api as route_api, types as route_types
    from memvane.settings import api as settings

    resolved = Path(root).resolve()
    folder = settings.folder(resolved)
    if folder.is_symlink():
        return 'invalid', None
    cfg_path = folder / project_types.SETTINGS
    if not os.path.lexists(cfg_path):
        return 'absent', None
    try:
        raw_bytes = route_api.read_regular(cfg_path, route_types.MAX_SETTINGS_BYTES)
        parsed = json.loads(raw_bytes.decode('utf-8'), object_pairs_hook=route_api.pairs)
    except (OSError, ValueError, UnicodeDecodeError):
        return 'invalid', None
    if not isinstance(parsed, dict):
        return 'invalid', None
    if settings.is_minimal_settings(parsed):
        return 'minimal', _skip_strings(parsed.get('skipPaths') or ())
    if 'collections' in parsed and 'name' not in parsed:
        return 'legacy', None
    return 'invalid', None


def _selected_skip_paths(selected, live_skips: tuple[str, ...]) -> tuple[str, ...] | None:
    route_skips = _route_skip_paths(selected)
    if route_skips is not None:
        return live_skips if live_skips == route_skips else None
    decision = selected[0] if isinstance(selected, (tuple, list)) and selected else None
    if not isinstance(decision, dict) or 'recallSettings' in decision:
        return None
    return live_skips


def _effective_skip_paths(root: Path, selected) -> tuple[str, ...] | None:
    """Active ``skipPaths`` under lock; None unless live settings confirm agreement."""
    status, live_skips = _read_live_settings_skip_paths(root)
    if selected is not None:
        return _selected_skip_paths(selected, live_skips) if status == 'minimal' else None
    if status == 'minimal':
        return live_skips
    return () if status in ('absent', 'legacy') else None


def _text_allowed_under_lock(root: Path, selected, text: str) -> bool:
    if not wiki_card.card_sources_allowed(text, ()):
        return False
    skips = _effective_skip_paths(root, selected)
    return skips is not None and not (skips and wiki_card.card_has_excluded_source(text, skips))


def _retire_ownership_error(root: Path, wiki_root: Path, card: Path, text: str, *, strict_ownership: bool) -> str | None:
    if strict_ownership:
        meta, ok = wiki_card.parse_frontmatter(text)
        if not (ok and meta.get('status') == 'generated'):
            return 'blocked'
    if not wiki_card.auto_writable_text(text, automatic_source=strict_ownership)[0]:
        return 'blocked'
    try:
        owned = pipeline.card_image_matches(
            root, card, text,
            retirement_wiki_root=None if strict_ownership else wiki_root,
            require_read=True)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return 'blocked'
    return None if owned else 'held_ownership'


def _live_matches_before(card: Path, before: os.stat_result, data: bytes) -> str | None:
    from memvane.wiki.lifecycle import prune_unlink
    try:
        loaded = prune_unlink.read_regular_bytes(card, max_bytes=MAX_CARD_BYTES)
    except FileNotFoundError:
        return 'gone'
    except OSError:
        return 'card_changed'
    if (loaded is None or loaded[0].st_dev != before.st_dev
            or loaded[0].st_ino != before.st_ino or loaded[1] != data):
        return 'card_changed'
    return None


def _post_retire_owned_check(root, selected, text, verify_before_detach):
    wiki_selected_laya.recheck(selected)
    if not _text_allowed_under_lock(root, selected, text):
        return 'blocked'
    return verify_before_detach('post_detach') if verify_before_detach is not None else None


def _retire_owned_locked(root, wiki_root, selected, card, subpath, before, data, text, *,
                         archive_hash, reason, strict_ownership, verify_before_detach) -> str:
    from memvane.wiki.lifecycle import prune_unlink
    err = _retire_ownership_error(root, wiki_root, card, text, strict_ownership=strict_ownership)
    if err is not None:
        return err
    pre_err = verify_before_detach('pre_archive') if verify_before_detach is not None else None
    if pre_err is not None:
        return pre_err
    if archive_hash is not None and not archive_card(root, card, text, archive_hash):
        return 'blocked'
    proof = archive_hash or reason
    digest = prune_unlink.archive_digest(root, card, text, proof)
    target = card.relative_to(root).as_posix()
    post_check = lambda: _post_retire_owned_check(root, selected, text, verify_before_detach)  # noqa: E731
    live_err = _live_matches_before(card, before, data)
    if live_err is not None:
        prune_unlink.record_archive_aborted(root, digest, target, live_err)
        return 'gone' if live_err == 'gone' else 'blocked'
    try:
        pre_detach_err = post_check()
    except ValueError:
        prune_unlink.record_archive_aborted(root, digest, target, 'route_changed')
        raise
    if pre_detach_err is not None:
        prune_unlink.record_archive_aborted(root, digest, target, pre_detach_err)
        return pre_detach_err
    outcome = prune_unlink.retire_detach_and_commit(
        root, card, data, before.st_ino, archive_hash=proof, reason=reason,
        post_detach_check=post_check)
    if outcome == 'retired_unconfirmed':
        logging.getLogger(__name__).warning(
            'wiki retirement directory durability unconfirmed for %s', subpath)
    return outcome


def _unlink_owned(root, wiki_root, selected, card, expected, *, archive_hash, action, reason,
                  allowed=None, compile_cfg=None, strict_ownership: bool = False,
                  verify_before_detach=None) -> str:
    root = Path(root).resolve()
    wiki_root = Path(wiki_root)
    if wiki_root.is_symlink() or not wiki_root.is_dir():
        return 'blocked'
    with cp.card_write_lock(root), workspace_files.mutation_lock(root):
        wiki_selected_laya.recheck(selected)
        try:
            subpath = card.relative_to(wiki_root)
        except ValueError:
            return 'blocked'
        if any(part.startswith('.') for part in subpath.parts) or is_wiki_meta_page(subpath):
            return 'blocked'
        from memvane.wiki.lifecycle import prune_unlink
        try:
            loaded = prune_unlink.read_regular_bytes(card, max_bytes=MAX_CARD_BYTES)
        except FileNotFoundError:
            return 'gone'
        except OSError:
            return 'blocked'
        if loaded is None or card.is_symlink() or card.resolve() != card:
            return 'blocked'
        before, data = loaded
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError:
            return 'blocked'
        if text != expected:
            return 'changed'
        if not _text_allowed_under_lock(root, selected, text):
            return 'blocked'
        if action == 'deleted':
            if (not wiki_card.auto_writable_text(text, automatic_source=True)[0]
                    or not pipeline.card_image_matches(root, card, text)):
                return 'blocked'
            revisions = prune_unlink.compatible_revisions(root, wiki_card.card_revisions(text), compile_cfg or {})
            if revisions is None:
                return 'prune_legacy_guard_unproved'
            action = prune_unlink.detach(root, card, data, before.st_ino, revisions, allowed=allowed)
            if action not in ('deleted', 'deleted_unconfirmed'):
                return action
        else:
            action = _retire_owned_locked(
                root, wiki_root, selected, card, subpath, before, data, text,
                archive_hash=archive_hash, reason=reason, strict_ownership=strict_ownership,
                verify_before_detach=verify_before_detach)
    if action in ('retired', 'retired_unconfirmed'):
        _record_retired(root, None, selected, card, text, reason, wiki_root=wiki_root)
    return action


def _record_held(root, selected, card, text, reason, wiki_root) -> bool:
    """One ``wiki`` held event naming a card that kept a citing bundle; never raises."""
    try:
        rel = Path(card).relative_to(wiki_root).as_posix()
        meta, _ = wiki_card.parse_frontmatter(text)
        title = str(meta.get('title') or Path(card).stem)
        # Checked only to keep the held state unchanged on failure, so the next
        # pass logs it again; no decision reads the line.
        return bool(workspace_files.append_activity(root, 'held', rel, title, bound=selected,
                                                    reason=reason))
    except Exception:
        return False


def _record_retired(root, config, selected, card, text, reason, *, wiki_root=None,
                    action='retired') -> None:
    """One ``wiki`` retired (or ``deleted``) event; never fails the removal."""
    try:
        if wiki_root is None:
            wiki_root = (root / (config or {}).get('wikiPath',
                                                   project_types.WIKI_REL)).resolve()
        rel = Path(card).relative_to(wiki_root).as_posix()
        meta, _ = wiki_card.parse_frontmatter(text)
        title = str(meta.get('title') or Path(card).stem)
        # Ignored (rule 3): a log line no judgement reads; the card is already gone.
        workspace_files.append_activity(root, action, rel, title, bound=selected, reason=reason)
    except Exception:
        pass


def record_source_revisions(root: Path, wiki_root: Path, selected, card: Path,
                            expected: str, revisions: list) -> str:
    """Record ``revisions`` as the source proof of one card whose bytes are still ``expected``.

    This is the single write seam for "card X was generated from these source
    revisions". Today the proof lives in the card's ``sourceRevisions``
    frontmatter block (``wiki_card.insert_source_revisions``, which refuses
    a card that already declares the key or has no ``sources``); moving the
    proof to another store replaces only this function. The same card and wiki
    locks, path checks, byte comparison and ownership recheck as
    ``retire_card`` guard the write, so a concurrent compiler rewrite or a
    human edit is never stamped.

    A schema3-selected install records nothing (``schema3_selected``): the
    rewritten card would be a new blob whose provenance no store holds.
    """
    if not wiki_card.card_sources_allowed({'sourceRevisions': revisions}, report=True):
        return 'blocked'
    root = Path(root).resolve()
    wiki_root = Path(wiki_root)
    if wiki_root.is_symlink() or not wiki_root.is_dir():
        return 'blocked'
    with cp.card_write_lock(root), workspace_files.mutation_lock(root):
        wiki_selected_laya.recheck(selected)
        if selected is not None and 'journalPath' in selected[0]:
            return 'schema3_selected'
        try:
            subpath = card.relative_to(wiki_root)
        except ValueError:
            return 'blocked'
        if (any(part.startswith('.') for part in subpath.parts)
                or is_wiki_meta_page(subpath)):
            return 'blocked'
        try:
            info = card.lstat()
        except FileNotFoundError:
            return 'gone'
        if (not stat.S_ISREG(info.st_mode) or card.is_symlink()
                or card.resolve() != card or info.st_size > MAX_CARD_BYTES):
            return 'blocked'
        try:
            raw = card.read_bytes()
            text = raw.decode('utf-8')
        except (OSError, UnicodeDecodeError):
            return 'blocked'
        if not wiki_card.card_sources_allowed(text, ()):
            return 'blocked'
        if text != expected:
            return 'changed'
        if not wiki_card.auto_writable_text(text)[0]:
            return 'blocked'
        def publish(patched):
            updated = datetime.now(timezone.utc).date()
            patched = wiki_card.render_frontmatter_fields(patched, {'updated': updated})
            if patched is None:
                return False
            return pipeline.publish_card(root, wiki_root, subpath, patched, lock_context=nullcontext,
                                         expected_target_sha=hashlib.sha256(raw).hexdigest()).state == 'published'
        try:
            if not wiki_card.insert_source_revisions(card, revisions, expected_text=text, publish=publish):
                return 'blocked'
        except (OSError, ValueError, sqlite3.Error):
            return 'blocked'
    return 'recorded'
