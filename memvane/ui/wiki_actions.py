"""Manual wiki card recovery actions: re-verify and re-compile one card (preview -> apply).

Both actions need the main checkout (the wiki ledger is install-wide). The
preview reads the live card through the proved target's no-follow boundary and
binds its SHA-256 into ``previewSha256``; apply recomputes it and only then
enqueues the ledger row through the wiki verify domain's public API. The
``laya-compile`` wake is requested only when a row was actually queued.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from memvane.ui import read_adapters, wiki_adapters
from memvane.ui.action_runner import preview_digest
from memvane.ui.read_adapters import TargetError

ACTIONS = ('reverify', 'recompile')
BULK_SAMPLE_LIMIT = 20
_OPEN_JOB_STATES = ('queued', 'claimed', 'deferred')


def preview_wiki_action(target_id, rel, action, *, home=None):
    """Side-effect-free preview of ``action`` on the card at wiki-relative ``rel``."""
    if action not in ACTIONS:
        raise TargetError('wiki_action_invalid', 400)
    target = read_adapters.resolve_target(target_id, home=home)
    if target.get('kind') != 'main':
        raise TargetError('main_target_required', 400)
    root = target['targetRoot']
    data, effective_rel = wiki_adapters.read_card_below(target, rel)
    parsed = wiki_adapters._parse_card(data)
    status = parsed['scalars'].get('status')
    if status not in wiki_adapters.CARD_STATUSES:
        raise TargetError('card_status_unsupported', 422)
    target_path = f'.memvane/wiki/{effective_rel}'
    card_sha256 = hashlib.sha256(data).hexdigest()
    stale_reason = wiki_adapters._stale_reason(
        wiki_adapters._revisions(parsed['block']), root, wiki_adapters.project_config(root))
    return {
        'status': 'preview',
        'action': action,
        'targetId': target_id,
        'rel': effective_rel,
        'targetPath': target_path,
        'cardStatus': status,
        'staleReason': stale_reason,
        'verifyOutcome': wiki_adapters.verify_outcome_of(wiki_adapters.verify_outcomes(root), effective_rel),
        'cardSha256': card_sha256,
        'previewSha256': preview_digest({'action': f'wiki_{action}', 'targetId': target_id,
                                         'rel': effective_rel, 'cardSha256': card_sha256}),
    }


def _enqueue(action, root, config, target_path):
    from memvane.wiki.verify import api as wiki_verify
    enqueue = wiki_verify.enqueue_manual_review if action == 'reverify' else wiki_verify.enqueue_manual_recompile
    return enqueue(Path(root), config, target_path)


def apply_wiki_action(target_id, rel, preview_sha256, action, *, home=None):
    """Enqueue the ledger row when the card is still the one previewed; wake compile iff queued."""
    from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
    from memvane.runtime import api as runtime
    from memvane.settings import api as settings
    require_cached_plugin_for_live_write()
    preview = preview_wiki_action(target_id, rel, action, home=home)
    if preview['previewSha256'] != preview_sha256:
        return {'status': 'rejected', 'reason': 'wiki_action_preview_changed', 'targetId': target_id,
                'rel': preview['rel'], 'targetPath': preview['targetPath'], 'engine': None}
    root = read_adapters.resolve_target(target_id, home=home)['targetRoot']
    result = _enqueue(action, root, settings.load_project_config(str(root)), preview['targetPath'])
    wake = runtime.request('laya-compile', root, pull_due=True) if result.get('status') == 'queued' else None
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
        data, effective_rel = wiki_adapters.read_card_below(target, rel)
        parsed = wiki_adapters._parse_card(data)
        if parsed['scalars'].get('status') != 'generated':
            continue
        revs = wiki_adapters._revisions(parsed['block'])
        sr = wiki_adapters._stale_reason(revs, root, config)
        if _bulk_match(action, sr, len(revs), wiki_adapters.verify_outcome_of(outcomes, effective_rel)):
            items.append((effective_rel, hashlib.sha256(data).hexdigest()))
    return sorted(items)


def _bulk_plan(target_id, action, *, home=None):
    if action not in ACTIONS:
        raise TargetError('wiki_action_invalid', 400)
    target = read_adapters.resolve_target(target_id, home=home)
    if target.get('kind') != 'main':
        raise TargetError('main_target_required', 400)
    items = _bulk_candidates(target, action)
    sha = preview_digest({'action': f'wiki_{action}_bulk', 'targetId': target_id,
                          'items': [[rel, digest] for rel, digest in items]})
    preview = {
        'status': 'preview',
        'action': action,
        'targetId': target_id,
        'count': len(items),
        'sampleRels': [rel for rel, _ in items[:BULK_SAMPLE_LIMIT]],
        'previewSha256': sha,
    }
    return target, items, preview


def preview_wiki_bulk_action(target_id, action, *, home=None):
    """Side-effect-free preview of bulk ``reverify`` or ``recompile`` on all eligible generated cards."""
    return _bulk_plan(target_id, action, home=home)[2]


def _tally_bulk(action, root, config, items):
    queued, already, rejected, reasons = 0, 0, 0, {}
    for rel, _ in items:
        res = _enqueue(action, root, config, f'.memvane/wiki/{rel}')
        if res.get('status') == 'queued':
            queued += 1
        elif res.get('reason') == 'already_queued':
            already += 1
        else:
            rejected += 1
            code = str(res.get('reason') or res.get('status') or 'rejected')
            reasons[code] = reasons.get(code, 0) + 1
    return queued, already, rejected, reasons


def apply_wiki_bulk_action(target_id, preview_sha256, action, *, home=None):
    """Enqueue all previewed bulk cards and request ``laya-compile`` once when any row queued."""
    from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
    from memvane.runtime import api as runtime
    from memvane.settings import api as settings
    require_cached_plugin_for_live_write()
    target, items, preview = _bulk_plan(target_id, action, home=home)
    if preview['previewSha256'] != preview_sha256:
        return {'status': 'rejected', 'reason': 'wiki_action_preview_changed',
                'targetId': target_id, 'action': action}
    if not items:
        return {'status': 'noop', 'action': action, 'targetId': target_id,
                'queued': 0, 'alreadyQueued': 0, 'rejected': 0, 'rejectedReasons': {}, 'wake': None}
    root = target['targetRoot']
    config = settings.load_project_config(str(root))
    queued, already, rejected, reasons = _tally_bulk(action, root, config, items)
    wake = runtime.request('laya-compile', root, pull_due=True) if queued > 0 else None
    return {
        'status': 'queued' if queued > 0 else 'noop',
        'action': action,
        'targetId': target_id,
        'queued': queued,
        'alreadyQueued': already,
        'rejected': rejected,
        'rejectedReasons': reasons,
        'wake': wake,
    }
