"""Minimal `.memvane/settings.json` inspection, skipPaths card-visibility preview, and locked apply."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import stat

from memvane.ui.action_runner import ActionError, preview_digest
from memvane.ui import read_adapters

MAX_SETTINGS_BYTES = 64 * 1024
MAX_SAMPLE_CARDS = 50
_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_O_DIRECTORY = getattr(os, 'O_DIRECTORY', 0)


def _resolve_main_target(target_id, home):
    target = read_adapters.resolve_target(target_id, home=home)
    if target.get('kind') != 'main':
        raise read_adapters.TargetError('main_target_required', 400)
    return target


def _read_raw_settings(project_root):
    """Read ``<project_root>/.memvane/settings.json`` with O_NOFOLLOW; returns ``(raw, parsed, sha256)``."""
    root_fd = os.open(project_root, os.O_RDONLY | _O_DIRECTORY)
    try:
        memvane_fd = os.open('.memvane', os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=root_fd)
        try:
            file_fd = os.open('settings.json', os.O_RDONLY | _O_NOFOLLOW, dir_fd=memvane_fd)
            try:
                info = os.fstat(file_fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SETTINGS_BYTES:
                    raise ActionError('settings_file_invalid', 409)
                raw = os.read(file_fd, MAX_SETTINGS_BYTES + 1)
            finally:
                os.close(file_fd)
        finally:
            os.close(memvane_fd)
    except OSError as exc:
        raise ActionError('settings_unreadable', 409, {'errno': exc.errno}) from None
    finally:
        os.close(root_fd)
    try:
        parsed = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise ActionError('settings_file_invalid', 409) from None
    if not isinstance(parsed, dict):
        raise ActionError('settings_file_invalid', 409)
    return raw, parsed, hashlib.sha256(raw).hexdigest()


def _clean_skip_paths(value):
    from memvane.settings import api as settings
    cleaned = settings.SkipPaths.patterns(value, strict=True)
    if not isinstance(value, list) or cleaned is None:
        raise ActionError('skip_paths_invalid', 400)
    return cleaned


def _validate_proposed(raw_current, proposed, folder):
    from memvane.settings import api as settings_api
    if not settings_api.is_minimal_settings(raw_current):
        raise ActionError('non_minimal_settings_unsupported', 409)
    if not isinstance(proposed, dict) or not set(proposed) <= {'skipPaths', 'diagnostics'}:
        raise ActionError('settings_keys_invalid', 400)
    merged = dict(raw_current)
    if 'skipPaths' in proposed:
        cleaned = _clean_skip_paths(proposed['skipPaths'])
        if cleaned:
            merged['skipPaths'] = cleaned
        else:
            merged.pop('skipPaths', None)
    if 'diagnostics' in proposed:
        diag = proposed['diagnostics']
        if diag is None:
            merged.pop('diagnostics', None)
        elif type(diag) is bool:
            merged['diagnostics'] = {'enabled': diag}
        else:
            raise ActionError('diagnostics_flag_invalid', 400)
    try:
        settings_api.expand_minimal_settings(merged, folder=folder)
    except (ValueError, TypeError) as exc:
        raise ActionError('settings_validation_failed', 400, {'reason': str(exc)}) from None
    return merged


def _card_visibility_diff(project_root, old_skip, new_skip):
    from memvane.settings import api as settings_api
    from memvane.store.types import MAX_WIKI_BYTES
    from memvane.wiki.lifecycle.api import card_visibility_change
    old_policy = settings_api.SkipPaths.policy(project_root, old_skip, physical=True)
    new_policy = settings_api.SkipPaths.policy(project_root, new_skip, physical=True)
    change = card_visibility_change(Path(project_root) / '.memvane' / 'wiki', old_policy, new_policy)
    return {
        'hiddenCards': change['hidden'][:MAX_SAMPLE_CARDS],
        'hiddenCardsTotal': len(change['hidden']),
        'unhiddenCards': change['unhidden'][:MAX_SAMPLE_CARDS],
        'unhiddenCardsTotal': len(change['unhidden']),
        'unhiddenCardsBytes': change['unhiddenBytes'],
        'visibilityCountsTruncated': change['truncated'],
        'wikiCapacity': change['usage'],
        'maxWikiBytes': MAX_WIKI_BYTES,
        'skipPolicyObservation': {'before': old_policy, 'after': new_policy},
    }


def _public_fields(raw):
    diagnostic = raw.get('diagnostics')
    if isinstance(diagnostic, dict):
        diagnostic = diagnostic.get('enabled')
    return {
        'name': raw.get('name') if isinstance(raw.get('name'), str) else '',
        'skipPaths': list(raw.get('skipPaths') or []),
        'diagnostics': diagnostic if type(diagnostic) is bool else None,
    }


def read_project_settings(target_id, *, home=None):
    """Read current `.memvane/settings.json` summary for a proved main checkout."""
    from memvane.settings import api as settings_api
    target = _resolve_main_target(target_id, home)
    _raw, parsed, _sha = _read_raw_settings(target['targetRoot'])
    minimal = bool(settings_api.is_minimal_settings(parsed))
    issues = settings_api.SkipPaths.issues(parsed.get('skipPaths'))
    policy = settings_api.SkipPaths.policy(target['targetRoot'], parsed.get('skipPaths'))
    return {
        'targetId': target['targetId'],
        'installId': target['installId'],
        'minimal': minimal,
        'editable': minimal,
        'settings': _public_fields(parsed),
        # The file's own learning blocks, and apart from them whether this
        # machine's local learning profile supplies the effective ones.
        'hasLearningBlocks': bool('contextLearning' in parsed or 'sharedLearning' in parsed),
        'hasLocalLearning': _has_local_learning(target['targetRoot']),
        'rawKeys': sorted(str(k) for k in parsed),
        'skipPathIssues': issues,
        'skipPathsUncertain': len(issues) + int(bool(policy) and policy.get('ignoreCase') is None),
        'wikiDiscovery': _latest_discovery(target),
        'policyRecoveryExhausted': _policy_recovery_exhausted(target['targetRoot']),
    }


def _latest_discovery(target):
    rows = read_adapters._raw_events(Path(target['stateRoot'])) or []
    latest = next((row for row in reversed(rows)
                   if row.get('event') == 'sync.profile' and row.get('install') == target['installId']), {})
    if not isinstance(result := latest.get('wikiDiscovery'), dict):
        return None
    fields = {key: result[key] for key in ('mode', 'state', 'reason', 'cursorReason', 'cursorWrite', 'cursorArchive')
              if isinstance(result.get(key), str)}
    fields.update((key, result[key]) for key in ('rediscoveredRevisions', 'receiptHits', 'workerFreeKeys', 'pendingRevisions')
                  if type(result.get(key)) is int and result[key] >= 0)
    return fields


def _policy_recovery_exhausted(root):
    import sqlite3
    from memvane.wiki.pipeline import api as pipeline

    try:
        with pipeline.open_pipeline(Path(root), readonly=True) as ledger:
            return ledger.source_recovery_exhausted()
    except FileNotFoundError:
        return 0
    except (OSError, RuntimeError, sqlite3.Error):
        return None


def _has_local_learning(root):
    from memvane.settings import api as settings_api
    found = settings_api.find_project_config(str(root))
    return (found.get('projectRoot') == str(Path(root).resolve())
            and found.get('localLearning') is not None)


def _build_preview(target, parsed, file_sha, proposed):
    folder = Path(target['targetRoot']).name or 'project'
    merged = _validate_proposed(parsed, proposed, folder)
    old_view = _public_fields(parsed)
    new_view = _public_fields(merged)
    old_skip, new_skip = old_view['skipPaths'], new_view['skipPaths']
    diff = _card_visibility_diff(target['targetRoot'], old_skip, new_skip)
    policy_observation = diff.pop('skipPolicyObservation')
    digest = preview_digest({
        'action': 'settings',
        'targetId': target['targetId'],
        'fileSha256': file_sha,
        'merged': merged,
        'policy': policy_observation,
        'effect': diff,
    })
    return {
        'status': 'preview',
        'targetId': target['targetId'],
        'installId': target['installId'],
        'current': old_view,
        'proposed': new_view,
        'changes': {
            'skipPathsOrderChanged': old_skip != new_skip and Counter(old_skip) == Counter(new_skip),
            'skipPathsAdded': [p for p in new_skip if p not in set(old_skip)],
            'skipPathsRemoved': [p for p in old_skip if p not in set(new_skip)],
            'diagnosticsChanged': old_view['diagnostics'] != new_view['diagnostics'],
        },
        **diff,
        'previewSha256': digest,
    }, merged


def preview_project_settings(target_id, proposed, *, home=None):
    """Compute a dry-run preview and ``previewSha256`` for proposed settings changes."""
    target = _resolve_main_target(target_id, home)
    _raw, parsed, file_sha = _read_raw_settings(target['targetRoot'])
    preview, _merged = _build_preview(target, parsed, file_sha, proposed)
    return preview


def _write_settings_atomic(project_root, merged):
    from memvane.kernel.atomic_rename import atomic_json
    atomic_json(Path(project_root) / '.memvane' / 'settings.json', merged, mode=0o644, pretty=True)


def apply_project_settings(target_id, proposed, expected_preview_sha, *, home=None):
    """Apply validated minimal settings under ``settings_lock`` when ``previewSha256`` matches."""
    from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
    from memvane.settings import api as settings_api
    require_cached_plugin_for_live_write()
    target = _resolve_main_target(target_id, home)
    project_root = target['targetRoot']
    with settings_api.settings_lock(project_root):
        _raw, parsed, file_sha = _read_raw_settings(project_root)
        preview, merged = _build_preview(target, parsed, file_sha, proposed)
        if preview['previewSha256'] != expected_preview_sha:
            return {'status': 'rejected', 'reason': 'settings_preview_changed', 'preview': preview}
        _write_settings_atomic(project_root, merged)
        return {
            'status': 'applied',
            'targetId': target['targetId'],
            'installId': target['installId'],
            'settings': _public_fields(merged),
            'previewSha256': expected_preview_sha,
        }
