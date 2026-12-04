"""Review queued card pairs during a bounded background lifecycle pass."""
from __future__ import annotations

import hashlib
from pathlib import Path
import time

from memvane.kernel.paths import safe_managed_dir
from memvane.settings import api as settings, types as settings_types
from memvane.wiki.card import api as card
from memvane.wiki.dedup import wiki_dedup_judge as judge
from memvane.wiki.dedup import wiki_dedup_resolve as resolver
from memvane.wiki.dedup import wiki_dedup_scan as scan
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace


def machine_owned(root, wiki, rel, snapshot):
    inode, text = snapshot
    if not card.auto_writable_text(text, automatic_source=True)[0]:
        return False
    path = wiki / rel
    with pipeline.open_pipeline(root, readonly=True) as store:
        if store.get_suppression('unowned_card', path.relative_to(root).as_posix()) is not None:
            return False
        if pipeline.card_image_matches(root, path, text, store=store):
            return True
        image = store.get_suppression('card_image', path.relative_to(root).as_posix())
        return image is None and store.release_card_image_matches(
            rel, inode, hashlib.sha256(text.encode('utf-8')).hexdigest(), require_creation=True) is True


def _positive_int(value, fallback):
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return fallback


def review_config(compile_cfg, remaining):
    semantic = compile_cfg.get('semanticDedup', {})
    options = judge.judge_cfg_of(compile_cfg)
    timeout = min(_positive_int(options.get('timeout'), judge.DEFAULT_TIMEOUT), remaining)
    return {**compile_cfg, 'semanticDedup': {**semantic, 'judge': {**options, 'timeout': timeout}}}


def card_status(text):
    meta, _ = card.parse_frontmatter(text)
    return str(meta.get('status') or '').strip().lower()


def _queue_local_pairs(root, wiki, bound, local_pairs, deadline):
    known = {scan.pair_key(row['pageA'], row['pageB']) for row in pipeline.dedup_queue(root)}
    suppressions = scan.load_skip_suppressions(root)

    def accept(left, left_text, right, right_text):
        if any(card_status(text) in scan.EXCLUDED_STATUSES for text in (left_text, right_text)):
            return False
        key = scan.pair_key(left, right)
        if key in known:
            return False
        hashes = (scan.body_hash(left_text), scan.body_hash(right_text))
        if suppressions.get(key) == (hashes if key[0] == left else hashes[::-1]):
            return False
        known.add(key)
        return True

    pairs, pending = local_pairs(root, wiki, bound, deadline, accept)
    if pairs:
        pipeline.queue_dedup_pairs(root, pairs)
    return pending


def review_context(cwd):
    found = settings.find_project_config(cwd)
    root, config = Path(found['projectRoot']).resolve(), found['config']
    compile_cfg = config.get('compile', {})
    if config.get('indexing') is not True or not settings.compile_active(compile_cfg):
        return None
    if not compile_cfg.get('semanticDedup', {}).get('enabled', True):
        return None
    bound = workspace.selected(root)
    if bound is None:
        return None
    wiki = safe_managed_dir(root, config.get('wikiPath', settings_types.WIKI_REL))
    selected_wiki = next(item['sourceRoot'] for item in bound[0]['collections'] if item['role'] == 'wiki')
    if wiki is None or str(wiki) != selected_wiki:
        return None
    folder = settings.compile_dir(root, create=True)
    return (root, wiki, folder, bound, compile_cfg) if folder is not None else None


def run(cwd: str, *, deadline=None, local_pairs=None) -> int:
    """Return the delay in seconds for another pass, or zero when settled."""
    context = review_context(cwd)
    if context is None:
        return 0
    root, wiki, folder, bound, compile_cfg = context
    if deadline is None:
        deadline = time.monotonic() + judge.DEFAULT_TIMEOUT
    scanning = local_pairs is not None and (
        deadline - time.monotonic() <= 7
        or _queue_local_pairs(root, wiki, bound, local_pairs, time.monotonic() + 6))
    rows = pipeline.dedup_queue(root)
    if not rows:
        return 30 if scanning else 0
    cli = engines.extractor_settings()['backgroundDedupCli']
    candidates = ('codex', 'claude', 'hermes') if cli == 'host' else (cli,)
    available = [item for item in candidates if judge.is_available(compile_cfg, item)]
    if not available:
        scan.log('DEFER: duplicate review CLI unavailable')
        return 30 if scanning else 0
    return max(30 if scanning else 0,
               drain_pairs(root, wiki, folder, bound, compile_cfg, rows, available, deadline))


def drain_pairs(root, wiki, folder, bound, compile_cfg, rows, available, deadline):
    limit = judge.max_pairs_per_scan(compile_cfg)
    if limit <= 0:
        return 0
    judged = retry = 0
    for row in rows:
        if judged >= limit or deadline - time.monotonic() <= 2:
            return max(retry, 30)
        entry = {key: row[key] for key in ('pageA', 'pageB', 'score')}
        called, delay, result = review_pair(root, wiki, folder, bound, compile_cfg, entry, available, deadline)
        judged += called
        if delay:
            retry = max(retry, delay)
        if result is None:
            if delay or not available:
                break  # the CLI failed, so defer the rest of this batch too
            continue
        if finishable(wiki, entry, result):
            if not pipeline.finish_dedup_pair(root, row['pairKey']):
                retry = max(retry, 30)
        else:
            scan.log(f"DEFER: duplicate resolution ({result.get('reason', 'write_failed')})")
            retry = max(retry, 60)
    return retry


def finishable(wiki, entry, result):
    if result['action'] == 'rejected':
        return False
    if result.get('recorded') or result['action'] == 'deleted':
        return True
    return result['action'] == 'skipped' and resolver.pair_missing(wiki, entry)


def _snapshot_transient_error(wiki: Path, rel: str) -> bool:
    """True when reading ``rel`` failed due to a transient OS error (not oversize/symlink/encoding)."""
    path = wiki / rel
    try:
        if not path.is_relative_to(wiki) or path.resolve() != path or path.suffix != '.md':
            return False
        info = path.lstat()
        if not info.st_mode or path.is_symlink() or info.st_nlink != 1 or info.st_size > 128 * 1024:
            return False
        path.read_bytes().decode('utf-8')
    except UnicodeError:
        return False
    except OSError:
        return True
    except ValueError:
        return False
    return False


def _unsnapshottable_outcome(wiki, snapshots):
    missing_rels = [rel for rel, value in snapshots.items() if value is None]
    if any(_snapshot_transient_error(wiki, rel) for rel in missing_rels):
        return 0, 60, None
    scan.log('SKIP: duplicate pair unsnapshottable (kept separate)')
    return 0, 0, {'action': 'skipped', 'recorded': True, 'reason': 'card_unsnapshottable'}


def review_pair(root, wiki, folder, bound, compile_cfg, entry, available, deadline):
    if resolver.pair_missing(wiki, entry):
        return 0, 0, resolver.resolve_entry(root, wiki, folder, entry, 'skip', None, laya_bound=bound)
    pair = (entry['pageA'], entry['pageB'])
    snapshots = {rel: resolver.card_snapshot(wiki, rel) for rel in pair}
    if any(value is None for value in snapshots.values()):
        return _unsnapshottable_outcome(wiki, snapshots)
    options = judge.judge_cfg_of(compile_cfg)
    max_chars = max(500, _positive_int(options.get('maxCharsPerPage'), judge.DEFAULT_MAX_CHARS))
    pages = [{'path': rel, 'content': scan.extract_body_text(snapshots[rel][1])} for rel in pair]
    # A truncated comparison cannot authorize moving a whole card.
    can_judge = (all(0 < len(page['content']) <= max_chars for page in pages)
                 and all(card_status(snapshot[1]) not in scan.EXCLUDED_STATUSES
                         for snapshot in snapshots.values()))
    loser = None
    if can_judge:
        verdict, info = judge_with_cli(root, compile_cfg, pages, available, deadline)
        if info.get('outcome') != judge.OUTCOME_OK:
            scan.log(f"DEFER: duplicate review ({info.get('reason', 'judge_unavailable')})")
            delay = _positive_int(options.get('cooldownSeconds'), judge.DEFAULT_COOLDOWN_SECONDS)
            return 1, max(30, delay) if info.get('outcome') == judge.OUTCOME_TRANSIENT else 0, None
        if verdict == 'duplicate':
            owned = [rel for rel in pair if machine_owned(root, wiki, rel, snapshots[rel])]
            loser = owned[-1] if owned else None
    action = 'merge' if loser else 'skip'
    result = resolver.resolve_entry(root, wiki, folder, entry, action, loser,
                                    laya_bound=bound, reviewed=snapshots)
    return int(can_judge), 0, result


def judge_with_cli(root, compile_cfg, pages, available, deadline):
    # An absent or cooling binary made no model call, so try the next candidate.
    # A paid failure keeps the pair queued instead of paying a second CLI in this pass.
    saw_cooling = False
    while available:
        remaining = int(deadline - time.monotonic()) - 2
        if remaining <= 0:
            break
        verdict, info = judge.judge_pair(root, review_config(compile_cfg, remaining), *pages, available[0])
        reason = info.get('reason')
        if reason not in ('cli_absent', 'engines_cooling'):
            return verdict, info
        if reason == 'engines_cooling':
            saw_cooling = True
        available.pop(0)
    if saw_cooling:
        return None, {"outcome": judge.OUTCOME_TRANSIENT, "reason": "engines_cooling"}
    return None, {"outcome": judge.OUTCOME_UNAVAILABLE, "reason": "cli_absent"}
