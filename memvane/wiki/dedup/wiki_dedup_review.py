"""Review queued card pairs during a bounded background lifecycle pass."""
from __future__ import annotations

from math import ceil
from pathlib import Path
import sqlite3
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

# A judging attempt is on the pair row before the call. Every stored verdict drops both keys.
ATTEMPT_KEYS = ('judgeAttempts', 'judgeDue')
MAX_ATTEMPT_SECONDS = 10800
CLOCK_SLACK_SECONDS = 60
MIN_JUDGE_SECONDS = 30


def machine_owned(root, wiki, rel, snapshot):
    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            return resolver.machine_owned_in_store(root, wiki, rel, snapshot, store)
    except FileNotFoundError:
        return False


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


def _local_pair_suppressed(root, wiki, route_scope, suppression_rows, key, left, left_text, right, right_text):
    row = suppression_rows.get(key[0] + '\n' + key[1])
    if row is None:
        return False
    hashes = (scan.body_hash(left_text), scan.body_hash(right_text))
    ordered = hashes if key[0] == left else hashes[::-1]
    if row.get('bodyHash') != ordered[0] + ':' + ordered[1]:
        return False
    payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
    if payload.get('evidence') is None:
        return True
    snapshots = {rel: resolver.card_snapshot(wiki, rel) for rel in (left, right)}
    if any(value is None for value in snapshots.values()):
        return False
    evidence = resolver.pair_evidence(root, wiki, snapshots)
    return resolver.suppression_matches(row, (left, right), evidence, route_scope)


def _recover_discard_intents(root: Path, wiki: Path, bound=None) -> None:
    """Fast-path recovery of pending Stage C ``discard_intent`` rows under card+mutation locks."""
    from contextlib import contextmanager

    @contextmanager
    def card_locks():
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            yield

    try:
        if not pipeline.pipeline_db_path(root).exists():
            return
        with pipeline.open_pipeline(root) as store:
            if store.pending_discard_intent_count() == 0:
                return
            report = store.recover_discard_intents(root, wiki, lock_context=card_locks)
    except (OSError, ValueError, sqlite3.Error):
        # 3번 기준: 일시 실패 시 intent가 남아 다음 pass가 재시도하고 prepared 카드는 아래에서 건너뛴다.
        return
    if report.get('rolledForward') and bound is not None:
        workspace.request_sync(root, bound)


def _pair_has_prepared_discard(root: Path, wiki: Path, pair: tuple[str, str]) -> bool:
    try:
        if not pipeline.pipeline_db_path(root).exists():
            return False
        with pipeline.open_pipeline(root, readonly=True) as store:
            return any(
                store.has_prepared_discard_intent(scan._target_key(root, wiki, rel))
                for rel in pair
            )
    except (FileNotFoundError, OSError, ValueError, sqlite3.Error):
        return False


def _queue_local_pairs(root, wiki, bound, local_pairs, deadline):
    known = {scan.pair_key(row['pageA'], row['pageB']) for row in pipeline.dedup_queue(root)}
    suppression_rows = scan.dedup_suppression_rows(root)
    prepared_discards = scan._prepared_discard_targets(root)
    route_scope = resolver.route_scope_of(wiki, bound)

    def accept(left, left_text, right, right_text):
        if any(card_status(text) in scan.EXCLUDED_STATUSES for text in (left_text, right_text)):
            return False
        if any(scan._target_key(root, wiki, rel) in prepared_discards for rel in (left, right)):
            return False
        key = scan.pair_key(left, right)
        if key in known:
            return False
        if _local_pair_suppressed(root, wiki, route_scope, suppression_rows, key, left, left_text, right, right_text):
            return False
        known.add(key)
        return True

    def enqueue(pair):
        # Zero means the pair is already durable. A write error must abort the overlay too.
        pipeline.queue_dedup_pairs(root, [pair])

    return local_pairs(root, wiki, bound, deadline, accept, enqueue)


def runnable_sweep(root):
    from memvane.wiki.dedup.sweep_state import sweep_pending
    try:
        return sweep_pending(root) and review_context(str(root), create=False) is not None
    except (OSError, ValueError, sqlite3.Error):
        return False


def review_context(cwd, *, create=True):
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
    rel = config.get('wikiPath', settings_types.WIKI_REL)
    if create:
        wiki = safe_managed_dir(root, rel)
    else:
        wiki = (root / rel).resolve()
        if not wiki.is_relative_to(root) or not wiki.is_dir():
            return None
    selected_wiki = next(item['sourceRoot'] for item in bound[0]['collections'] if item['role'] == 'wiki')
    if wiki is None or str(wiki) != selected_wiki:
        return None
    folder = settings.compile_dir(root, create=create)
    return (root, wiki, folder, bound, compile_cfg) if folder is not None else None


def run(cwd: str, *, deadline=None, local_pairs=None, revisit=None, more=False) -> int:
    """Return the delay in seconds for another pass, or zero when settled."""
    context = review_context(cwd)
    if context is None:
        return 0
    root, wiki, folder, bound, compile_cfg = context
    _recover_discard_intents(root, wiki, bound)
    if deadline is None:
        deadline = time.monotonic() + judge.DEFAULT_TIMEOUT
    scanning = local_pairs is not None and _queue_local_pairs(
        root, wiki, bound, local_pairs, time.monotonic() + 6)
    rows = pipeline.dedup_queue(root)
    if not rows:
        return 30 if scanning else 0
    cli = engines.extractor_settings()['backgroundDedupCli']
    candidates = ('codex', 'claude', 'hermes') if cli == 'host' else (cli,)
    available = [item for item in candidates if judge.is_available(compile_cfg, item)]
    return max(30 if scanning else 0,
               drain_pairs(root, wiki, folder, bound, compile_cfg, rows, available, deadline, revisit,
                           scanning or more))


def _pair_entry(row: dict) -> dict:
    raw_payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
    base_payload = {key: value for key, value in raw_payload.items() if key not in ('_review', *ATTEMPT_KEYS)}
    attempt = {}
    count, due = raw_payload.get('judgeAttempts'), raw_payload.get('judgeDue')
    if type(count) is int and count >= 0:
        attempt['judgeAttempts'] = count
    if type(due) in (int, float):
        attempt['judgeDue'] = due
    return {
        **base_payload,
        'pageA': row['pageA'],
        'pageB': row['pageB'],
        'score': row['score'],
        'pairKey': row['pairKey'],
        '_review': raw_payload.get('_review'),
        '_basePayload': base_payload,
        '_attempt': attempt,
    }


def recover_published_merges(cwd):
    """Resume stored keeper work before opening any fresh comparison."""
    context = review_context(cwd)
    if context is None:
        return
    root, wiki, folder, bound, compile_cfg = context
    for row in pipeline.dedup_queue(root):
        entry = _pair_entry(row)
        checkpoint = entry['_review']
        if isinstance(checkpoint, dict) and checkpoint.get('stage') in ('keeper_publishing', 'keeper_published'):
            _, _, result = review_pair(root, wiki, folder, bound, compile_cfg, entry, [], time.monotonic() + 6)
            if result is not None and finishable(wiki, entry, result):
                # Rule 3: the checkpoint is durable, so a lost pair close only repeats settlement.
                _finish_pair(root, entry, result, bound)


def _finish_pair(root: Path, entry, result, bound, revisit=None) -> bool:
    # Only pair_missing can finish a skip without a durable suppression.
    if revisit and result['action'] == 'skipped' and not result.get('recorded'):
        revisit(root, bound, entry['pageA'], entry['pageB'])
    try:
        closed = pipeline.finish_dedup_pair(root, entry['pairKey'])
    except (OSError, ValueError, sqlite3.Error):
        return False
    # A plain sync offer can pull a delayed compile forward. Only a durable
    # close may wake sync for a missing card that has not itself changed.
    if closed and result.get('_syncAfterMutation'):
        workspace.request_sync(root, bound)
    return bool(closed)


def drain_pairs(root, wiki, folder, bound, compile_cfg, rows, available, deadline, revisit, scanning=False):
    limit = judge.max_pairs_per_scan(compile_cfg)
    if limit <= 0:
        return 0
    judged = retry = waiting = 0
    logged_short_pass = False
    # The fewest failed attempts go first, so pairs that always fail cannot use up every pass.
    for entry in sorted(map(_pair_entry, rows), key=lambda entry: entry['_attempt'].get('judgeAttempts', 0)):
        if judged >= limit or deadline - time.monotonic() <= 2:
            return max(retry, 30)
        called, delay, result = review_pair(root, wiki, folder, bound, compile_cfg, entry, available, deadline)
        judged += called
        if result is None and available and not called:
            if delay is None and not logged_short_pass:
                scan.log('DEFER: duplicate review (insufficient time)')
                logged_short_pass = True
            delay = delay or 30
            waiting = min(waiting or delay, delay)  # This pair alone waits; the others keep their pace.
            continue
        retry = max(retry, delay)
        if result is None:
            break  # the CLI failed or is unavailable, so defer the rest of this batch too
        if finishable(wiki, entry, result):
            if not _finish_pair(root, entry, result, bound, revisit):
                retry = max(retry, 30)
        else:
            scan.log(f"DEFER: duplicate resolution ({result.get('reason', 'write_failed')})")
            retry = max(retry, 60)
            if delay:
                break
    return retry or (0 if scanning else waiting)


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


def _recover_keeper_publish_if_needed(root, wiki, checkpoint) -> dict[str, str]:
    if not (isinstance(checkpoint, dict) and checkpoint.get('stage') == 'keeper_publishing'):
        return {}
    try:
        outcomes = pipeline.recover_publishes(root, wiki)
        _recover_discard_intents(root, wiki)
    except (OSError, ValueError, sqlite3.Error):
        return {}
    return {item.tx_id: item.state for item in outcomes}


def _classify_merge_checkpoint(checkpoint, pair, evidence, supp_ok, recovered_txns):
    stage = checkpoint.get('stage')
    keeper, loser = checkpoint.get('keeper'), checkpoint.get('loser')
    rec_evidence = checkpoint.get('evidence')
    if keeper not in pair or loser not in pair or keeper == loser or not isinstance(rec_evidence, dict):
        return 'stale', None
    if stage == 'verdict_recorded':
        if supp_ok:
            return 'reuse_skip', {'action': 'skip', 'reason': 'suppression_conflict', 'fromSuppression': True}
        if rec_evidence == evidence and evidence[loser]['machineOwned']:
            return 'reuse_merge', checkpoint
        return 'stale', None
    if stage == 'keeper_publishing':
        return _classify_publishing_checkpoint(checkpoint, keeper, loser, rec_evidence,
                                               evidence, supp_ok, recovered_txns)
    if stage == 'keeper_published':
        keeper_ok = resolver._resume_keeper_matches(checkpoint, evidence[keeper])
        loser_ok = evidence[loser] == rec_evidence.get(loser) and evidence[loser]['machineOwned']
        if keeper_ok and loser_ok and not supp_ok:
            return 'resume_after_publish', checkpoint
        return 'conflict_after_publish', checkpoint
    if stage == 'loser_archived':
        return 'conflict_after_publish', checkpoint
    return 'stale', None


def _classify_publishing_checkpoint(checkpoint, keeper, loser, rec_evidence, evidence, supp_ok, recovered_txns):
    if rec_evidence == evidence:
        if supp_ok:
            return 'reuse_skip', {'action': 'skip', 'reason': 'suppression_conflict', 'fromSuppression': True}
        if evidence[loser]['machineOwned']:
            return 'reuse_merge', checkpoint
        return 'stale', None
    if evidence[keeper] == rec_evidence.get(keeper):
        # Keeper is still at its exact pre-merge image: publish did not land while loser changed.
        return 'stale', None
    planned = checkpoint.get('plannedKeeperSha256')
    if planned is not None and evidence[keeper]['rawSha256'] == planned:
        if evidence[loser] == rec_evidence.get(loser) and evidence[loser]['machineOwned'] and not supp_ok:
            return 'resume_after_publish', checkpoint
        return 'conflict_after_publish', checkpoint
    tx_state = recovered_txns.get(checkpoint.get('publishTxId') or '')
    if tx_state in ('aborted', 'conflict_user_edited'):
        return 'stale', None
    return 'conflict_after_publish', checkpoint


def _classify_checkpoint(root, entry, evidence, route_scope, recovered_txns):
    pair = (entry['pageA'], entry['pageB'])
    pair_key = entry.get('pairKey') or '\n'.join(sorted(pair))
    checkpoint = entry.get('_review') if isinstance(entry.get('_review'), dict) else None
    supp_ok = resolver.suppression_matches(scan.dedup_suppression(root, pair_key), pair, evidence, route_scope)
    if checkpoint is None:
        if supp_ok:
            return 'reuse_skip', {'action': 'skip', 'reason': 'suppressed', 'fromSuppression': True}
        return 'none', None
    if (checkpoint.get('version') != resolver.REVIEW_CHECKPOINT_VERSION
            or checkpoint.get('stage') not in resolver.REVIEW_STAGES
            or checkpoint.get('routeScope') != route_scope):
        return 'stale', None
    action = checkpoint.get('action')
    if action in ('skip', 'kept_separate'):
        if checkpoint.get('evidence') == evidence:
            return 'reuse_skip', checkpoint
        return 'stale', None
    if action == 'merge':
        return _classify_merge_checkpoint(checkpoint, pair, evidence, supp_ok, recovered_txns)
    return 'stale', None


def _apply_reused_checkpoint(root, wiki, folder, bound, entry, snapshots, mode, checkpoint):
    pair_key = entry.get('pairKey') or '\n'.join(sorted((entry['pageA'], entry['pageB'])))
    base_payload = entry.get('_basePayload') or {}
    meta = {
        'pairKey': pair_key,
        'basePayload': base_payload,
        'verdict': checkpoint.get('verdict') if isinstance(checkpoint, dict) else None,
        'reason': checkpoint.get('reason') if isinstance(checkpoint, dict) else None,
        'checkpoint': checkpoint,
    }
    if mode == 'reuse_skip':
        return 0, 0, resolver.resolve_entry(root, wiki, folder, entry, 'skip', None,
                                            laya_bound=bound, reviewed=snapshots, review_meta=meta)
    if mode == 'reuse_merge':
        return 0, 0, resolver.resolve_entry(root, wiki, folder, entry, 'merge', checkpoint['loser'],
                                            laya_bound=bound, reviewed=snapshots, review_meta=meta)
    if mode == 'resume_after_publish':
        meta['resumeStage'] = 'keeper_published'
        return 0, 0, resolver.resolve_entry(root, wiki, folder, entry, 'merge', checkpoint['loser'],
                                            laya_bound=bound, reviewed=snapshots, review_meta=meta)
    meta['verdict'] = 'conflict'
    meta['reason'] = 'merge_conflict_card_changed'
    return 0, 0, resolver.resolve_entry(root, wiki, folder, entry, 'kept_separate', None,
                                        laya_bound=bound, reviewed=snapshots, review_meta=meta)


def review_pair(root, wiki, folder, bound, compile_cfg, entry, available, deadline):
    checkpoint = entry.get('_review') if isinstance(entry.get('_review'), dict) else None
    recovered_txns = _recover_keeper_publish_if_needed(root, wiki, checkpoint)
    if resolver.pair_missing(wiki, entry):
        return 0, 0, resolver.resolve_entry(root, wiki, folder, entry, 'skip', None, laya_bound=bound,
                                            defer_sync=True)
    pair = (entry['pageA'], entry['pageB'])
    if _pair_has_prepared_discard(root, wiki, pair):
        scan.log('SKIP: duplicate pair deferred while discard_intent prepared')
        return 0, 60, None
    snapshots = {rel: resolver.card_snapshot(wiki, rel) for rel in pair}
    if any(value is None for value in snapshots.values()):
        return _unsnapshottable_outcome(wiki, snapshots)
    evidence = resolver.pair_evidence(root, wiki, snapshots)
    route_scope = resolver.route_scope_of(wiki, bound)
    mode, active = _classify_checkpoint(root, entry, evidence, route_scope, recovered_txns)
    if mode in ('reuse_skip', 'reuse_merge', 'resume_after_publish', 'conflict_after_publish'):
        return _apply_reused_checkpoint(root, wiki, folder, bound, entry, snapshots, mode, active)
    pair_key = entry.get('pairKey') or '\n'.join(sorted(pair))
    base_payload = entry.get('_basePayload') or {}
    if mode == 'stale':
        resolver.save_review_checkpoint(root, pair_key, base_payload, None)
    return _judge_and_resolve(root, wiki, folder, bound, compile_cfg, entry, pair, snapshots,
                              evidence, pair_key, base_payload, available, deadline)


def _can_judge_pair(pages, snapshots, max_chars: int) -> bool:
    # A truncated comparison cannot authorize moving a whole card.
    return (all(0 < len(page['content']) <= max_chars for page in pages)
            and all(card_status(snapshot[1]) not in scan.EXCLUDED_STATUSES
                    for snapshot in snapshots.values()))


def _hold_unpersisted_verdict(root: Path, options: dict, result: dict, *, paid: bool) -> int:
    """Apply the existing ``dedup_judge`` cooldown when a paid verdict failed to persist."""
    if not (paid and isinstance(result, dict) and result.get('checkpointSaved') is False):
        return 0
    seconds = max(30, _positive_int(options.get('cooldownSeconds'), judge.DEFAULT_COOLDOWN_SECONDS))
    # 1번 기준: 판정 영수증 저장 전 중단 시 기존 전역 식힘 계약으로 동일 쌍의 무조건 재호출을 막는다.
    cooled = judge.set_cooldown(root, seconds)
    suffix = '' if cooled else ' (cooldownWriteFailed=true)'
    scan.log(f"DEFER: dedup checkpoint write failed; holding judge {seconds}s{suffix}")
    return seconds


def _reserve_attempt(root, bound, entry, pair_key, seconds, deadline) -> bool | None:
    """Store that a judgement starts, under the locks its verdict will need. None: too little time is left."""
    if deadline - time.monotonic() < MIN_JUDGE_SECONDS:
        return None
    count = entry['_attempt'].get('judgeAttempts', 0)
    wait = min(seconds << min(count, 9), MAX_ATTEMPT_SECONDS)
    with workspace.card_write_lock(root), workspace.mutation_lock(root):
        workspace.recheck(bound)
        if deadline - time.monotonic() < MIN_JUDGE_SECONDS:
            return None  # Checked here because the wait for the locks has no limit.
        # Rule 1: without this row a lost verdict would be paid for again on every wake.
        return scan.save_review_checkpoint(root, pair_key, {
            **entry['_basePayload'], 'judgeAttempts': count + 1, 'judgeDue': time.time() + wait}, None)


def _made_no_call(info) -> bool:
    reason = info.get('reason')
    return not info.get('mayHaveRun') and (
        info.get('outcome') == judge.OUTCOME_UNAVAILABLE or reason in ('cooldown', 'engines_cooling')
        or getattr(reason, 'evidence', None) == 'admission')


def _judge_and_resolve(root, wiki, folder, bound, compile_cfg, entry, pair, snapshots,
                       evidence, pair_key, base_payload, available, deadline):
    options = judge.judge_cfg_of(compile_cfg)
    max_chars = max(500, _positive_int(options.get('maxCharsPerPage'), judge.DEFAULT_MAX_CHARS))
    pages = [{'path': rel, 'content': scan.extract_body_text(snapshots[rel][1])} for rel in pair]
    can_judge = _can_judge_pair(pages, snapshots, max_chars)
    verdict = None
    loser = None
    if can_judge:
        if not available:
            scan.log('DEFER: duplicate review CLI unavailable')
            return 0, 0, None
        delay = max(30, _positive_int(options.get('cooldownSeconds'), judge.DEFAULT_COOLDOWN_SECONDS))
        wait = entry['_attempt'].get('judgeDue', 0) - time.time()
        if 0 < wait <= MAX_ATTEMPT_SECONDS + CLOCK_SLACK_SECONDS:  # A longer wait means the clock went back.
            return 0, max(30, min(ceil(wait), delay)), None
        if judge.cooldown_active(root):
            return 1, delay, None
        stored = _reserve_attempt(root, bound, entry, pair_key, delay, deadline)
        if stored is None:
            return 0, None, None  # The pass logs the time shortage once and continues free work.
        if not stored:
            scan.log('DEFER: duplicate review (attempt not stored)')
            return 1, delay, None
        verdict, info = judge_with_cli(root, compile_cfg, pages, available, deadline)
        if info.get('outcome') != judge.OUTCOME_OK:
            scan.log(f"DEFER: duplicate review ({info.get('reason', 'judge_unavailable')})")
            if _made_no_call(info):
                # Rule 3: a lost rollback only delays this pair.
                scan.save_review_checkpoint(root, pair_key, {**base_payload, **entry['_attempt']}, None)
            return 1, delay if info.get('outcome') == judge.OUTCOME_TRANSIENT else 0, None
        if verdict == 'duplicate':
            owned = [rel for rel in pair if evidence[rel]['machineOwned']]
            loser = owned[-1] if owned else None
    action = 'merge' if loser else 'skip'
    meta = {
        'pairKey': pair_key,
        'basePayload': base_payload,
        'verdict': verdict or 'unjudgeable',
        'reason': None if can_judge else 'unjudgeable',
    }
    result = resolver.resolve_entry(root, wiki, folder, entry, action, loser,
                                    laya_bound=bound, reviewed=snapshots, review_meta=meta)
    return int(can_judge), _hold_unpersisted_verdict(root, options, result, paid=can_judge), result


def judge_with_cli(root, compile_cfg, pages, available, deadline):
    # Keep trying after 127, retaining the reservation if any candidate may have run.
    saw_cooling = ran = False
    while available:
        remaining = int(deadline - time.monotonic()) - 2
        if remaining <= 0:
            break
        verdict, info = judge.judge_pair(root, review_config(compile_cfg, remaining), *pages, available[0])
        reason = info.get('reason')
        ran = ran or info.get('mayHaveRun', False)
        if reason not in ('cli_absent', 'engines_cooling'):
            return verdict, {**info, 'mayHaveRun': ran}
        if reason == 'engines_cooling':
            saw_cooling = True
        available.pop(0)
    if ran:
        return None, {"outcome": judge.OUTCOME_TRANSIENT, "reason": "unconfirmed_extractor_exit", "mayHaveRun": True}
    if saw_cooling:
        return None, {"outcome": judge.OUTCOME_TRANSIENT, "reason": "engines_cooling"}
    return None, {"outcome": judge.OUTCOME_UNAVAILABLE, "reason": "cli_absent"}
