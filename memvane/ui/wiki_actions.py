"""Preview and apply manual wiki recovery against approved card and source bytes."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
from threading import Lock
import time

from memvane.ui import read_adapters, wiki_adapters
from memvane.ui.action_runner import preview_digest, valid_sha256
from memvane.ui.read_adapters import TargetError

ACTIONS = ('reverify', 'recompile')
BULK_SAMPLE_LIMIT = 20
_BULK_ITEMS_PER_CALL = 128
_BULK_SECONDS_PER_CALL = 18
_BULK_WAKE_DELAY = 30
_BULK_APPROVAL_SECONDS = 24 * 60 * 60
_BULK_META = 'ui-wiki-bulk-v1:'
_OPEN_JOB_STATES = ('queued', 'claimed', 'deferred')
_preview_plans = OrderedDict()
_preview_lock = Lock()


def _target(target_id, action, home):
    if action not in ACTIONS:
        raise TargetError('wiki_action_invalid', 400)
    target = read_adapters.resolve_target(target_id, home=home)
    if target.get('kind') != 'main':
        raise TargetError('main_target_required', 400)
    return target


def _proof(root, config, data, parsed):
    from memvane.wiki.verify import api as wiki_verify
    revisions = wiki_adapters._revisions(parsed['block'])
    sources, stale_reason = wiki_verify.manual_source_proof(root, config, revisions)
    return (hashlib.sha256(data).hexdigest(), sources), stale_reason, len(revisions)


def _single_preview(target_id, rel, action, home):
    target = _target(target_id, action, home)
    root = target['targetRoot']
    data, effective_rel = wiki_adapters.read_card_below(target, rel)
    parsed = wiki_adapters._parse_card(data)
    status = parsed['scalars'].get('status')
    allowed = ('verified', 'generated', 'discarded') if action == 'recompile' else ('verified', 'generated')
    if status not in allowed:
        raise TargetError('card_status_unsupported', 422)
    approval, stale_reason, _ = _proof(root, wiki_adapters.project_config(root), data, parsed)
    preview = {
        'status': 'preview',
        'action': action,
        'targetId': target_id,
        'rel': effective_rel,
        'targetPath': f'.memvane/wiki/{effective_rel}',
        'cardStatus': status,
        'staleReason': stale_reason,
        'verifyOutcome': wiki_adapters.verify_outcome_of(wiki_adapters.verify_outcomes(root), effective_rel),
        'cardSha256': approval[0],
        'previewSha256': preview_digest({'action': f'wiki_{action}', 'targetId': target_id,
                                         'rel': effective_rel, 'approval': approval}),
    }
    return root, preview, approval


def preview_wiki_action(target_id, rel, action, *, home=None):
    """Side-effect-free preview of ``action`` on the card at wiki-relative ``rel``."""
    return _single_preview(target_id, rel, action, home)[1]


def _enqueue(action, root, config, target_path, approval, **kwargs):
    from memvane.wiki.verify import api as wiki_verify
    enqueue = wiki_verify.enqueue_manual_review if action == 'reverify' else wiki_verify.enqueue_manual_recompile
    return enqueue(Path(root), config, target_path, approval=approval, **kwargs)


def apply_wiki_action(target_id, rel, preview_sha256, action, *, home=None):
    """Enqueue the approved card and its approved current source revisions."""
    from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
    from memvane.runtime import api as runtime
    from memvane.settings import api as settings
    require_cached_plugin_for_live_write()
    root, preview, approval = _single_preview(target_id, rel, action, home)
    if preview['previewSha256'] != preview_sha256:
        return {'status': 'rejected', 'reason': 'wiki_action_preview_changed', 'targetId': target_id,
                'rel': preview['rel'], 'targetPath': preview['targetPath'], 'engine': None}
    result = _enqueue(action, root, settings.load_project_config(str(root)), preview['targetPath'], approval)
    wake = runtime.request('laya-compile', root, pull_due=True) if result['status'] == 'queued' else None
    return {**result, 'targetId': target_id, 'rel': preview['rel'], 'wake': wake}


def _bulk_match(action, stale_reason, nrev, outcome):
    if outcome and outcome.get('jobState') in _OPEN_JOB_STATES:
        return False
    verdict = outcome.get('verdict') if outcome else None
    if action == 'recompile':
        if stale_reason == 'source_deleted':
            return nrev > 1
        return stale_reason is not None or verdict == 'fail'
    return stale_reason is None and verdict != 'fail' and nrev > 0


def _bulk_candidates(target, action):
    root = target['targetRoot']
    config = wiki_adapters.project_config(root)
    outcomes = wiki_adapters.verify_outcomes(root)
    entries, _ = wiki_adapters._scan_cards(root)
    items = []
    for rel, path in entries:
        if not wiki_adapters._quick_is_generated(path):
            continue
        try:
            data, effective_rel = wiki_adapters.read_card_below(target, rel)
        except TargetError:
            continue  # A vanished or unsafe card cannot be approved.
        parsed = wiki_adapters._parse_card(data)
        if parsed['scalars'].get('status') != 'generated':
            continue
        approval, stale, nrev = _proof(root, config, data, parsed)
        if approval[1] and _bulk_match(action, stale, nrev, wiki_adapters.verify_outcome_of(outcomes, effective_rel)):
            items.append((effective_rel, approval))
    return sorted(items)


def _bulk_token(target_id, action, items, prefix):
    digest = preview_digest({'action': f'wiki_{action}_bulk', 'targetId': target_id, 'items': items, 'prefix': prefix})
    return prefix + digest[len(prefix):]


def preview_wiki_bulk_action(target_id, action, *, home=None):
    """Preview a fixed set of generated cards, without writing the ledger."""
    items = _bulk_candidates(_target(target_id, action, home), action)
    prefix = f'{int(time.time()):08x}' + secrets.token_hex(4)
    sha = _bulk_token(target_id, action, items, prefix)
    with _preview_lock:
        _preview_plans[sha] = items
        if len(_preview_plans) > 4:
            _preview_plans.popitem(last=False)
    return {
        'status': 'preview', 'action': action, 'targetId': target_id, 'count': len(items),
        'sampleRels': [rel for rel, _ in items[:BULK_SAMPLE_LIMIT]], 'previewSha256': sha,
    }


def bulk_preview_items(sha, *, consume=False):
    """Forward the preview's already scanned plan to the action subprocess."""
    with _preview_lock:
        return _preview_plans.pop(sha, None) if consume else _preview_plans.get(sha)


def _stored_items(root, key):
    from memvane.wiki.pipeline import api as pipeline
    try:
        with pipeline.open_pipeline(root, readonly=True) as store:
            raw = store.meta_get(key)
    except FileNotFoundError:
        return None
    return None if raw is None else json.loads(raw)


class _BulkRetry(RuntimeError):
    pass


class _CompileWake:
    def __init__(self, root, *, more):
        self.root = root
        self.more = more
        self.result = None
        self.armed = False

    def arm(self):
        if self.armed:
            return False
        from memvane.runtime import api as runtime
        from memvane.ui.platform_io import test_process
        # A compile pass cannot drain or ACK this wake while the run lock is
        # held. Offer before the first insert, so SIGKILL cannot lose the wake.
        try:
            options = {'delay': _BULK_WAKE_DELAY} if self.more else {'pull_due': True}
            self.result = runtime.request('laya-compile', self.root, **options)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise _BulkRetry('wiki_action_wake_unavailable') from exc
        accepted = self.result is not None and self.result.get('status') in (
            'queued', 'deferred_queue_capacity_retained')
        if not accepted and not (self.result is None and test_process()):
            raise _BulkRetry('wiki_action_wake_unavailable')
        self.armed = True
        return True


def _bulk_progress(store, key):
    raw = store.meta_get(key)
    if raw is not None:
        return json.loads(raw)
    return {'cursor': 0, 'queued': 0, 'alreadyQueued': 0, 'rejected': 0, 'rejectedReasons': {}}


def _skip_bulk_item(progress, reason):
    if reason == 'ledger_unavailable':
        raise _BulkRetry(reason)
    if reason == 'already_queued':
        progress['alreadyQueued'] += 1
    else:
        progress['rejected'] += 1
        reasons = progress['rejectedReasons']
        reasons[reason] = reasons.get(reason, 0) + 1


def _tally_bulk(action, root, config, items, store, key, deadline):
    from memvane.wiki.verify import api as wiki_verify
    progress = _bulk_progress(store, key)
    start = progress['cursor']
    stop = min(start + _BULK_ITEMS_PER_CALL, len(items))
    engines = wiki_verify.manual_engine_context(Path(root)) if stop > start else None
    wake = _CompileWake(root, more=stop < len(items))
    for rel, approval in items[start:stop]:
        if time.monotonic() >= deadline:
            break
        advanced = {**progress, 'cursor': progress['cursor'] + 1, 'queued': progress['queued'] + 1}
        res = _enqueue(action, root, config, f'.memvane/wiki/{rel}', approval,
                       before_insert=wake.arm, progress=(key, json.dumps(advanced)), engine_context=engines)
        if res['status'] == 'queued':
            progress = advanced  # In the same transaction as the queued row.
        else:
            progress['cursor'] += 1
            _skip_bulk_item(progress, str(res.get('reason') or res['status']))
            store.meta_set(key, json.dumps(progress))  # No row to commit alongside this skip.
    if start == progress['cursor'] and start < len(items):
        raise _BulkRetry('wiki_action_apply_retry')
    return progress, wake.result


def _apply_bulk_items(target_id, action, root, items, key, deadline):
    from memvane.settings import api as settings
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.workspace import api as workspace
    result = {'action': action, 'targetId': target_id}
    if not items:
        return {**result, 'status': 'noop', 'queued': 0, 'alreadyQueued': 0, 'rejected': 0,
                'rejectedReasons': {}, 'wake': None, 'remaining': 0}
    fd = workspace.try_compile_run_lock(Path(root))
    if fd is None:
        raise _BulkRetry('wiki_action_busy')
    try:
        with pipeline.open_pipeline(root) as store:
            if store.meta_get(key) is None:
                cutoff = f'{int(time.time()) - _BULK_APPROVAL_SECONDS:08x}'
                store.meta_delete_range(_BULK_META, _BULK_META + cutoff)
                store.meta_set(key, json.dumps(items))
            progress, wake = _tally_bulk(action, root, settings.load_project_config(str(root)), items,
                                         store, key + ':progress', deadline)
    finally:
        os.close(fd)
    remaining = len(items) - progress.pop('cursor')
    return {**result, **progress, 'status': 'queued' if progress['queued'] else 'noop',
            'wake': wake, 'remaining': remaining}


def apply_wiki_bulk_action(target_id, preview_sha256, action, *, home=None, preview_items=None):
    """Apply one bounded part of an approval. Retrying uses the original plan and cursor."""
    from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
    require_cached_plugin_for_live_write()
    deadline = time.monotonic() + _BULK_SECONDS_PER_CALL
    target = _target(target_id, action, home)
    rejected = {'status': 'rejected', 'targetId': target_id, 'action': action}
    if not valid_sha256(preview_sha256):
        return {**rejected, 'reason': 'wiki_action_preview_changed'}
    now = int(time.time())
    if not now - _BULK_APPROVAL_SECONDS <= int(preview_sha256[:8], 16) <= now:
        return {**rejected, 'reason': 'wiki_action_preview_changed'}
    key = _BULK_META + preview_sha256
    root = target['targetRoot']
    try:
        items = _stored_items(root, key)
        if items is None:
            items = preview_items if preview_items is not None else _bulk_candidates(target, action)
        if _bulk_token(target_id, action, items, preview_sha256[:16]) != preview_sha256:
            return {**rejected, 'reason': 'wiki_action_preview_changed'}
        return _apply_bulk_items(target_id, action, root, items, key, deadline)
    except _BulkRetry as exc:
        return {**rejected, 'reason': str(exc)}
    except (OSError, ValueError, sqlite3.Error):
        return {**rejected, 'reason': 'ledger_unavailable'}
