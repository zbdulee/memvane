"""Resumable card censuses bound to the observed wiki and source namespace."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import stat

from memvane.settings import api as source_text

# frontmatter만 보는 ineligible 집계의 읽기 창(실코퍼스 frontmatter는 수백 바이트).
FRONTMATTER_READ_LIMIT = 16384


def card_paths(wiki_root: Path, *, onerror=None) -> list[Path]:
    """Regular `.md` cards under `wiki_root`; never follows symlinks or dot paths.

    ``onerror`` receives the ``OSError`` of a directory or card that was skipped.
    """
    found = []
    for directory, dirnames, filenames in os.walk(wiki_root, followlinks=False, onerror=onerror):
        base = Path(directory)
        dirnames[:] = sorted(name for name in dirnames
                             if not name.startswith(".") and not (base / name).is_symlink())
        for name in filenames:
            if (not name.endswith(".md") or name.startswith(".")
                    or source_text.is_wiki_meta_page(base / name, wiki_root)):
                continue
            path = base / name
            try:
                info = path.lstat()
            except OSError as exc:
                if onerror is not None:
                    onerror(exc)
                continue
            if stat.S_ISREG(info.st_mode):
                found.append(path)
    return sorted(found)


def _stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return [info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def wiki_token(wiki_root, pages) -> str:
    digest = hashlib.sha256()
    for path in pages:
        signature = [path.relative_to(wiki_root).as_posix(), _stamp(path)]
        digest.update(json.dumps(signature, separators=(',', ':')).encode())
    return digest.hexdigest()


def _git_token(facts, git_hold):
    if facts is None:
        return git_hold
    git_dir, common_dir = Path(facts['gitDir']), Path(facts['commonDir'])
    paths = [git_dir / name for name in ('HEAD', 'index')]
    paths += [common_dir / 'packed-refs', common_dir / 'refs']
    paths.extend(sorted((common_dir / 'refs').rglob('*')))
    return [[str(path), _stamp(path)] for path in paths]


def _observe_parents(root, info, observed):
    if not info:
        return
    sources = [(item, None) for item in info['missing']] + info['present']
    for item, resolved in sources:
        source = root / item['path']
        key = source.relative_to(root).as_posix() if source.is_relative_to(root) else str(source)
        observed[key] = None if resolved is None else _stamp(source)
        parents = [source.parent]
        if resolved is not None:
            parents.append(resolved.parent)
        for parent in parents:
            while parent.is_relative_to(root):
                key = parent.relative_to(root).as_posix()
                if key in observed:
                    break
                observed[key] = _stamp(parent)
                if observed[key] is not None or parent == root:
                    break
                parent = parent.parent


def _valid_census(state, count, verdict):
    seen = state.get('seen')
    totals = state.get('totals')
    return (type(seen) is int and 0 <= seen <= count
            and isinstance(totals, dict) and totals.keys() == verdict.keys()
            and all(type(totals[key]) is int and 0 <= totals[key] <= seen
                    for key in verdict if key != 'tripped')
            and type(totals['tripped']) is bool
            and totals['wouldDelete'] == (
                totals['missingCards'] + totals['legacyMissingCards'] + totals.get('unverifiableCards', 0)
            )
            and totals['wouldDelete'] <= totals['decidedCards'])


def lifecycle_census(root, wiki_root, rels, window, checkpoint, *, inspect, qualify, deadline,
                     facts, git_hold, skip_paths=()):
    """Judge a new slice, then apply the mass-delete guard only to a complete census."""
    from memvane.wiki.lifecycle import wiki_lifecycle as lifecycle
    token = [4, wiki_token(wiki_root, (wiki_root / rel for rel in rels)),
             _git_token(facts, git_hold), skip_paths if isinstance(skip_paths, dict) else list(skip_paths)]
    empty = lifecycle.guard_verdict({})
    parents = checkpoint.get('parents') if isinstance(checkpoint, dict) else None
    previous = {}
    if isinstance(checkpoint, dict) and checkpoint.get('token') == token:
        if not isinstance(parents, dict) or not _valid_census(checkpoint, len(rels), empty):
            logging.getLogger(__name__).warning('discarding invalid wiki guard census')
        elif all(_stamp(root / rel) == stamp for rel, stamp in parents.items()):
            previous = checkpoint
    parents = previous.get('parents', {})
    seen = previous.get('seen', 0)
    totals = previous.get('totals', empty)
    totals['tripped'] = lifecycle.guard_tripped(totals)
    # Ordinary runs judge the entire census. After a deadline the next pass
    # reads only the missing suffix. Action batches have their own cursor.
    fresh, _ = lifecycle.judge_cards(rels[seen:], [], deadline, inspect)
    if not fresh and window and not totals.get('tripped'):
        fresh, _ = lifecycle.judge_cards(window, [], deadline, inspect)
    lineage = qualify(fresh)
    if seen < len(rels):
        seen += len(fresh)
        batch = lifecycle.guard_verdict(fresh)
        totals = {key: totals[key] + value for key, value in batch.items() if key != 'tripped'}
        totals['tripped'] = lifecycle.guard_tripped(totals)
        for info in fresh.values():
            _observe_parents(root, info, parents)
    if seen == len(rels) and any(_stamp(root / rel) != stamp for rel, stamp in parents.items()):
        seen, totals, parents = 0, lifecycle.guard_verdict({}), {}
    if seen == len(rels) and not totals['tripped'] and not all(rel in fresh for rel in window):
        window_infos, _ = lifecycle.judge_cards(
            [rel for rel in window if rel not in fresh], [], deadline, inspect)
        if window_infos:
            lineage = qualify(window_infos) or lineage
            fresh.update(window_infos)
    window = [rel for rel in window if rel in fresh]
    checkpoint = {'token': token, 'seen': seen, 'totals': totals, 'parents': parents}
    return fresh, window, lineage, checkpoint


def count_recall_ineligible(pages: list[Path]) -> int:
    """Cards `wiki_card.is_auto_trusted_card` rejects, over **all** cards (not the window).

    This is the user-facing total behind the `wiki-ineligible` notice, so a
    partial count would report a wrong number. The judgement is recall's own.
    """
    from memvane.wiki.card import api as wiki_card

    ineligible = 0
    for page in pages:
        try:
            with open(page, "r", encoding="utf-8", errors="replace") as handle:
                head = handle.read(FRONTMATTER_READ_LIMIT)
        except OSError:
            ineligible += 1
            continue
        if not head.startswith("---"):
            ineligible += 1
            continue
        end = head.find("\n---", 3)
        meta = wiki_card.parse_frontmatter_scalars(head[4:end] if end > 0 else head)
        if str(meta.get("status") or "").strip() == "discarded":
            continue
        meta["sourceRevisions"] = ["present"] if "\nsourceRevisions:\n" in head else []
        if not wiki_card.is_auto_trusted_card(meta):
            ineligible += 1
    return ineligible
