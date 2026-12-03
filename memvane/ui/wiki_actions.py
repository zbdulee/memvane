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
