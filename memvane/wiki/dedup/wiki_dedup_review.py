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

    pairs = local_pairs(root, wiki, bound, deadline, accept)
    if pairs:
        pipeline.queue_dedup_pairs(root, pairs)


def run(cwd: str, *, deadline=None, local_pairs=None) -> None:
    if deadline is None:
        deadline = time.monotonic() + judge.DEFAULT_TIMEOUT
    found = settings.find_project_config(cwd)
    root, config = Path(found['projectRoot']).resolve(), found['config']
    compile_cfg = config.get('compile', {})
    if config.get('indexing') is not True or not settings.compile_active(compile_cfg):
        return
    if not compile_cfg.get('semanticDedup', {}).get('enabled', True):
        return
    bound = workspace.selected(root)
    if bound is None:
        return
    wiki = safe_managed_dir(root, config.get('wikiPath', settings_types.WIKI_REL))
    selected_wiki = next(item['sourceRoot'] for item in bound[0]['collections'] if item['role'] == 'wiki')
    if wiki is None or str(wiki) != selected_wiki:
        return
    if local_pairs is not None and deadline - time.monotonic() > 7:
        _queue_local_pairs(root, wiki, bound, local_pairs,
                           min(deadline - 2, time.monotonic() + 6))
    rows = pipeline.dedup_queue(root)
    if not rows:
        return
    folder = settings.compile_dir(root, create=True)
    if folder is None:
        return
    cli = engines.extractor_settings()['cli']
    candidates = ('codex', 'claude', 'hermes') if cli == 'host' else (cli,)
    available = [item for item in candidates if judge.is_available(compile_cfg, item)]
    if not available:
        scan.log('DEFER: duplicate review CLI unavailable')
        return

    # One project worker drains the queue, without holding card locks while a
    # CLI runs. The resolver rechecks both file images under its write locks.
    limit = judge.max_pairs_per_scan(compile_cfg)
    judged = 0
    for row in rows:
        if judged >= limit or deadline - time.monotonic() <= 2:
            break
        entry = {key: row[key] for key in ('pageA', 'pageB', 'score')}
        pair = (entry['pageA'], entry['pageB'])
        if resolver.pair_missing(wiki, entry):
            result = resolver.resolve_entry(root, wiki, folder, entry, 'skip', None, laya_bound=bound)
        else:
            snapshots = {rel: resolver.card_snapshot(wiki, rel) for rel in pair}
            if any(value is None for value in snapshots.values()):
                continue
            max_chars = max(500, _positive_int(judge.judge_cfg_of(compile_cfg).get('maxCharsPerPage'),
                                            judge.DEFAULT_MAX_CHARS))
            pages = [{'path': rel, 'content': scan.extract_body_text(snapshots[rel][1])} for rel in pair]
            # A truncated comparison cannot authorize moving a whole card.
            if (any(not page['content'] or len(page['content']) > max_chars for page in pages)
                    or any(card_status(snapshot[1]) in scan.EXCLUDED_STATUSES
                           for snapshot in snapshots.values())):
                action, loser = 'skip', None
            else:
                judged += 1
                verdict, info = judge_with_cli(root, compile_cfg, pages, available, deadline)
                if info.get('outcome') != judge.OUTCOME_OK:
                    scan.log(f"DEFER: duplicate review ({info.get('reason', 'judge_unavailable')})")
                    break
                owned = ([rel for rel in pair if machine_owned(root, wiki, rel, snapshots[rel])]
                         if verdict == 'duplicate' else [])
                loser = owned[-1] if verdict == 'duplicate' and owned else None
                action = 'merge' if loser else 'skip'
            result = resolver.resolve_entry(root, wiki, folder, entry, action, loser,
                                            laya_bound=bound, reviewed=snapshots)
        if result['action'] == 'rejected' or (result['action'] == 'kept_separate'
                                              and not result['recorded']):
            scan.log(f"DEFER: duplicate resolution ({result['reason']})")
            continue
        if result['action'] == 'skipped' and not result.get('recorded') and not resolver.pair_missing(wiki, entry):
            continue
        pipeline.finish_dedup_pair(root, row['pairKey'])


def judge_with_cli(root, compile_cfg, pages, available, deadline):
    # An absent binary made no model call. A paid failure keeps the pair
    # queued instead of paying a second CLI for the same work in this pass.
    while available:
        remaining = int(deadline - time.monotonic()) - 2
        if remaining <= 0:
            break
        verdict, info = judge.judge_pair(root, review_config(compile_cfg, remaining), *pages, available[0])
        if info.get('reason') != 'cli_absent':
            return verdict, info
        available.pop(0)
    return None, {"outcome": judge.OUTCOME_UNAVAILABLE, "reason": "cli_absent"}
