"""Phase 2 control HTTP handlers (preview -> previewSha256 -> subprocess apply)."""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets

from memvane.ui import project_settings, read_adapters, runtime_adapters, wiki_actions, wiki_adapters
from memvane.ui.action_runner import ActionError, preview_digest, valid_sha256
from memvane.ui.sse import now_iso
from memvane.wiki.lifecycle import api as lifecycle

_TARGET_RE = r'([0-9a-f]{32}(?:(?::|%3[Aa])[0-9a-f]{12})?)'


def _norm(fn):
    return lambda handler, target_id, query: fn(handler, target_id.replace('%3A', ':').replace('%3a', ':'), query)


def _require_query_empty(handler, query):
    if query:
        handler._error(400, 'query_invalid')
        return False
    return True


def _require_writable(handler):
    if not handler.app.read_only():
        return True
    reason = handler.app.read_only_reason()
    handler._json(403, {'error': 'ui_read_only', 'code': 'ui_read_only', 'reason': reason})
    return False


def _read_json_body(handler, query):
    if not _require_query_empty(handler, query):
        return None
    return handler._body()


def _send_action_error(handler, exc):
    payload = {'error': str(exc), 'code': str(exc)}
    if exc.detail is not None:
        payload['detail'] = exc.detail
    handler._json(exc.status, payload)


def _run(handler, args, *, stdin_payload=None, timeout=60):
    try:
        return handler.app.run_action(args, stdin_payload=stdin_payload, timeout=timeout)
    except ActionError as exc:
        _send_action_error(handler, exc)
        return None


def _broadcast_runtime(handler):
    handler.app.hub.broadcast('runtime_updated', {'ts': now_iso()})


def _install_target_root(install_id, home):
    row = read_adapters._install(install_id, home)
    return row['targetRoot']


def _main_target(target_id, home):
    target = read_adapters.resolve_target(target_id, home=home)
    if target.get('kind') != 'main':
        raise read_adapters.TargetError('main_target_required', 400)
    return target


# ---------------------------------------------------------------- sync & settings


def action_sync(handler, target_id, query):
    if not _require_query_empty(handler, query) or not _require_writable(handler):
        return None
    read_adapters.resolve_target(target_id, home=handler.app.home)
    ran = _run(handler, ['ui', 'action-sync', '--target', target_id])
    if ran is None:
        return None
    code, result = ran
    if code != 0:
        return handler._json(409, {'error': result.get('error') or result.get('reason') or 'sync_failed',
                                   'code': 'action_sync_failed', 'result': result})
    _broadcast_runtime(handler)
    return handler._json(200, result)


def get_project_settings(handler, target_id, query):
    if not _require_query_empty(handler, query):
        return None
    try:
        return handler._json(200, project_settings.read_project_settings(target_id, home=handler.app.home))
    except ActionError as exc:
        return _send_action_error(handler, exc)


def preview_project_settings(handler, target_id, query):
    body = _read_json_body(handler, query)
    if body is None:
        return None
    try:
        return handler._json(200, project_settings.preview_project_settings(target_id, body, home=handler.app.home))
    except ActionError as exc:
        return _send_action_error(handler, exc)


def apply_project_settings(handler, target_id, query):
    if not _require_writable(handler):
        return None
    body = _read_json_body(handler, query)
    if body is None:
        return None
    sha = body.get('previewSha256')
    proposed = body.get('proposed')
    if not valid_sha256(sha) or not isinstance(proposed, dict):
        return handler._error(400, 'settings_apply_invalid')
    ran = _run(handler, ['ui', 'action-settings-apply', '--target', target_id, '--preview-sha256', sha],
               stdin_payload=proposed)
    if ran is None:
        return None
    code, result = ran
    status = result.get('status')
    if status == 'rejected' or code != 0:
        return handler._json(409, result)
    _broadcast_runtime(handler)
    return handler._json(200, result)


# ---------------------------------------------------------------- cleanup (GC)


def _gc_runtime_summary(result):
    rows = [row for row in result.get('generations', ()) if isinstance(row, dict)]
    removable = [row.get('generation') for row in rows
                 if row.get('action') in ('remove', 'remove_stale_staging') and isinstance(row.get('generation'), str)]
    reclaimable = sum(int(row.get('bytes') or 0) for row in rows
                      if row.get('action') in ('remove', 'remove_stale_staging'))
    sha = preview_digest({'scope': 'index_runtime', 'generations': sorted(removable)})
    return {
        'scope': 'index_runtime',
        'previewSha256': sha,
        'removableCount': len(removable),
        'reclaimableBytes': reclaimable,
        'result': result,
    }


def _default_cleanup_summary(result):
    installs = [row for row in result.get('installs', ()) if isinstance(row, dict) and row.get('action') == 'remove']
    runtime = result.get('indexRuntime') if isinstance(result.get('indexRuntime'), dict) else {}
    gens = [row for row in runtime.get('generations', ())
            if isinstance(row, dict) and row.get('action') in ('remove', 'remove_stale_staging')]
    reclaimable = sum(int(row.get('bytes') or 0) for row in installs) + sum(int(row.get('bytes') or 0) for row in gens)
    return {
        'scope': 'default',
        'previewSha256': result.get('previewSha256'),
        'removableCount': len(installs) + len(gens),
        'reclaimableBytes': reclaimable,
        'result': result,
    }


def preview_cleanup(handler, query):
    body = _read_json_body(handler, query)
    if body is None:
        return None
    scope = body.get('scope', 'default')
    if scope not in ('default', 'index_runtime'):
        return handler._error(400, 'cleanup_scope_invalid')
    cmd = ['setup', 'state-cleanup'] if scope == 'default' else ['setup', 'gc-index-runtime']
    ran = _run(handler, cmd)
    if ran is None:
        return None
    _code, result = ran
    summary = _default_cleanup_summary(result) if scope == 'default' else _gc_runtime_summary(result)
    return handler._json(200, summary)


def apply_cleanup(handler, query):
    if not _require_writable(handler):
        return None
    body = _read_json_body(handler, query)
    if body is None:
        return None
    scope, sha = body.get('scope', 'default'), body.get('previewSha256')
    if scope not in ('default', 'index_runtime') or not valid_sha256(sha):
        return handler._error(400, 'cleanup_apply_invalid')
    if scope == 'index_runtime':
        check = _run(handler, ['setup', 'gc-index-runtime'])
        if check is None:
            return None
        if _gc_runtime_summary(check[1])['previewSha256'] != sha:
            return handler._json(409, {'status': 'rejected', 'reason': 'gc_preview_changed'})
        cmd = ['setup', 'gc-index-runtime', '--approve-index-runtime-gc']
    else:
        cmd = ['setup', 'state-cleanup', '--approve-state-cleanup', sha]
    ran = _run(handler, cmd, timeout=120)
    if ran is None:
        return None
    _code, result = ran
    if result.get('status') in ('rejected', 'blocked'):
        return handler._json(409, result)
    runtime_adapters.invalidate_disk_cache(handler.app.home)
    _broadcast_runtime(handler)
    return handler._json(200, {'scope': scope, 'result': result})


# ---------------------------------------------------------------- learning actions


def _teacher_preview(install_id, target_root, enabled):
    from memvane.learning import api as learning
    inspection = learning.inspect_project(target_root, check_invariants=False)
    teacher_info = inspection.get('teacher') if isinstance(inspection, dict) else {}
    current_enabled = not bool((teacher_info or {}).get('off'))
    return {
        'status': 'preview',
        'installId': install_id,
        'currentEnabled': current_enabled,
        'targetEnabled': enabled,
        'previewSha256': preview_digest({
            'action': 'teacher',
            'installId': install_id,
            'projectRoot': target_root,
            'enabled': enabled,
        }),
    }


def preview_learning_teacher(handler, install_id, query):
    body = _read_json_body(handler, query)
    if body is None:
        return None
    if set(body) != {'enabled'} or type(body.get('enabled')) is not bool:
        return handler._error(400, 'teacher_toggle_invalid')
    target_root = _install_target_root(install_id, handler.app.home)
    return handler._json(200, _teacher_preview(install_id, target_root, body['enabled']))


def apply_learning_teacher(handler, install_id, query):
    if not _require_writable(handler):
        return None
    body = _read_json_body(handler, query)
    if body is None:
        return None
    enabled, sha = body.get('enabled'), body.get('previewSha256')
    if type(enabled) is not bool or not valid_sha256(sha):
        return handler._error(400, 'teacher_apply_invalid')
    target_root = _install_target_root(install_id, handler.app.home)
    expected = _teacher_preview(install_id, target_root, enabled)['previewSha256']
    if sha != expected:
        return handler._json(409, {'status': 'rejected', 'reason': 'teacher_preview_changed'})
    action = 'teacher-on' if enabled else 'teacher-off'
    ran = _run(handler, ['setup', action, '--project', target_root])
    if ran is None:
        return None
    code, result = ran
    if code != 0:
        return handler._json(409, result)
    _broadcast_runtime(handler)
    return handler._json(200, result)


def _rollback_preview(install_id, target_root, handler):
    ran = _run(handler, ['setup', 'restore-previous-model', '--project', target_root, '--plan'])
    if ran is None:
        return None
    _code, plan = ran
    sha = preview_digest({'action': 'rollback', 'installId': install_id, 'plan': plan})
    return {'status': 'preview', 'installId': install_id, 'plan': plan, 'previewSha256': sha}


def preview_learning_rollback(handler, install_id, query):
    if not _require_query_empty(handler, query):
        return None
    target_root = _install_target_root(install_id, handler.app.home)
    preview = _rollback_preview(install_id, target_root, handler)
    return None if preview is None else handler._json(200, preview)


def apply_learning_rollback(handler, install_id, query):
    if not _require_writable(handler):
        return None
    body = _read_json_body(handler, query)
    if body is None:
        return None
    sha = body.get('previewSha256')
    if not valid_sha256(sha):
        return handler._error(400, 'rollback_apply_invalid')
    target_root = _install_target_root(install_id, handler.app.home)
    preview = _rollback_preview(install_id, target_root, handler)
    if preview is None:
        return None
    if preview['previewSha256'] != sha:
        return handler._json(409, {'status': 'rejected', 'reason': 'rollback_preview_changed', 'preview': preview})
    ran = _run(handler, ['setup', 'restore-previous-model', '--project', target_root])
    if ran is None:
        return None
    code, result = ran
    if code != 0:
        return handler._json(409, result)
    _broadcast_runtime(handler)
    return handler._json(200, result)


# ---------------------------------------------------------------- restore & onboarding


def _restore_preview(target):
    return {
        'status': 'preview',
        'targetId': target['targetId'],
        'installId': target['installId'],
        'projectRoot': target['targetRoot'],
        'stateRoot': target['stateRoot'],
        'previewSha256': preview_digest({
            'action': 'restore',
            'targetId': target['targetId'],
            'projectRoot': target['targetRoot'],
            'stateRoot': target['stateRoot'],
        }),
    }


def preview_restore(handler, target_id, query):
    if not _require_query_empty(handler, query):
        return None
    target = _main_target(target_id, handler.app.home)
    return handler._json(200, _restore_preview(target))


def apply_restore(handler, target_id, query):
    if not _require_writable(handler):
        return None
    body = _read_json_body(handler, query)
    if body is None:
        return None
    sha = body.get('previewSha256')
    if not valid_sha256(sha):
        return handler._error(400, 'restore_apply_invalid')
    target = _main_target(target_id, handler.app.home)
    preview = _restore_preview(target)
    if sha != preview['previewSha256']:
        return handler._json(409, {'status': 'rejected', 'reason': 'restore_preview_changed'})
    ran = _run(handler, [
        'setup', 'restore-index-origin',
        '--project', target['targetRoot'],
        '--state-root', target['stateRoot'],
        '--approve-index-origin-restore',
    ])
    if ran is None:
        return None
    code, result = ran
    if code != 0:
        return handler._json(409, result)
    _broadcast_runtime(handler)
    return handler._json(200, result)


def _valid_project_dir(raw):
    if not isinstance(raw, str) or not raw or '\x00' in raw or not os.path.isabs(raw):
        return None
    path = Path(raw)
    if path.is_symlink() or not path.is_dir():
        return None
    return str(path.resolve())


def _onboarding_digest(project_path, install_id, state_root, origin_sha, provider_sha):
    return preview_digest({
        'action': 'onboarding',
        'projectPath': project_path,
        'installId': install_id,
        'stateRoot': state_root,
        'originSha256': origin_sha,
        'providerSha256': provider_sha,
    })


def preview_onboarding(handler, query):
    from memvane.kernel import memvane_paths
    body = _read_json_body(handler, query)
    if body is None:
        return None
    project_path = _valid_project_dir(body.get('projectPath'))
    if project_path is None:
        return handler._error(400, 'onboarding_project_invalid')
    install_id = secrets.token_hex(16)
    state_root = str(memvane_paths.state_base(handler.app.home) / 'installs' / install_id)
    plan_ran = _run(handler, ['setup', 'plan-fresh-wiki-origin', '--project', project_path])
    if plan_ran is None:
        return None
    if plan_ran[0] != 0 or plan_ran[1].get('status') != 'review_required':
        return handler._json(409, plan_ran[1])
    review_ran = _run(handler, ['setup', 'review-index-provider', '--project', project_path, '--state-root', state_root])
    if review_ran is None:
        return None
    if review_ran[0] != 0 or review_ran[1].get('status') != 'review_required':
        return handler._json(409, review_ran[1])
    origin_sha = plan_ran[1].get('proposalSha256')
    provider_sha = review_ran[1].get('proposalSha256')
    sha = _onboarding_digest(project_path, install_id, state_root, origin_sha, provider_sha)
    return handler._json(200, {
        'status': 'preview',
        'projectPath': project_path,
        'installId': install_id,
        'stateRoot': state_root,
        'originPlan': plan_ran[1],
        'providerReview': review_ran[1],
        'originSha256': origin_sha,
        'providerSha256': provider_sha,
        'previewSha256': sha,
    })


def apply_onboarding(handler, query):
    if not _require_writable(handler):
        return None
    body = _read_json_body(handler, query)
    if body is None:
        return None
    step = body.get('step')
    project_path = _valid_project_dir(body.get('projectPath'))
    state_root = body.get('stateRoot')
    install_id = body.get('installId')
    if step not in ('prepare', 'status', 'finalize', 'activate') or project_path is None or not isinstance(state_root, str):
        return handler._error(400, 'onboarding_step_invalid')
    if step == 'status':
        cmd = ['setup', 'index-build-status', '--project', project_path, '--state-root', state_root]
    elif step == 'finalize':
        cmd = ['setup', 'finalize-index-origin', '--project', project_path, '--state-root', state_root]
    else:
        origin_sha, provider_sha, sha = body.get('originSha256'), body.get('providerSha256'), body.get('previewSha256')
        if not (valid_sha256(sha) and isinstance(install_id, str)
                and _onboarding_digest(project_path, install_id, state_root, origin_sha, provider_sha) == sha):
            return handler._error(400, 'onboarding_preview_invalid')
        if step == 'prepare':
            cmd = ['setup', 'prepare-fresh-wiki-origin', '--project', project_path, '--install-id', install_id,
                   '--state-root', state_root, '--accepted-origin-sha256', str(origin_sha),
                   '--accepted-provider-sha256', str(provider_sha)]
        else:
            cmd = ['setup', 'activate-index-origin', '--project', project_path,
                   '--state-root', state_root, '--approve-index-origin-activation']
    ran = _run(handler, cmd, timeout=120)
    if ran is None:
        return None
    if step == 'activate' and ran[0] == 0:
        _broadcast_runtime(handler)
    return handler._json(200 if ran[0] == 0 else 409, ran[1])


# ---------------------------------------------------------------- wiki card recovery


def _wiki_rel(handler, query):
    """``(body, rel)`` of a wiki card action request, or None after the error was sent."""
    body = _read_json_body(handler, query)
    if body is None:
        return None
    parts = wiki_adapters._rel_parts(body.get('rel'), suffix='.md')
    return body, '/'.join(parts)


def _wiki_preview(action):
    def handle(handler, target_id, query):
        parsed = _wiki_rel(handler, query)
        if parsed is None:
            return None
        return handler._json(200, wiki_actions.preview_wiki_action(
            target_id, parsed[1], action, home=handler.app.home))
    return handle


def _wiki_apply(action):
    def handle(handler, target_id, query):
        if not _require_writable(handler):
            return None
        parsed = _wiki_rel(handler, query)
        if parsed is None:
            return None
        body, rel = parsed
        sha = body.get('previewSha256')
        if not valid_sha256(sha):
            return handler._error(400, 'wiki_action_invalid')
        _main_target(target_id, handler.app.home)
        ran = _run(handler, ['ui', f'action-wiki-{action}', '--target', target_id, f'--rel={rel}',
                             '--preview-sha256', sha])
        if ran is None:
            return None
        code, result = ran
        if code != 0 or result.get('status') != 'queued':
            reason = result.get('reason') or result.get('error') or 'wiki_action_failed'
            return handler._json(409, {**result, 'error': reason, 'code': reason})
        _broadcast_runtime(handler)
        return handler._json(200, result)
    return handle


def _wiki_bulk_preview(action):
    def handle(handler, target_id, query):
        return handler._json(200, wiki_actions.preview_wiki_bulk_action(
            target_id, action, home=handler.app.home))
    return handle


def _wiki_bulk_apply(action):
    def handle(handler, target_id, query):
        if not _require_writable(handler):
            return None
        body = _read_json_body(handler, query)
        if body is None:
            return None
        sha = body.get('previewSha256')
        if not valid_sha256(sha):
            return handler._error(400, 'wiki_action_invalid')
        _main_target(target_id, handler.app.home)
        args = ['ui', f'action-wiki-{action}-bulk', '--target', target_id, '--preview-sha256', sha]
        items = wiki_actions.bulk_preview_items(sha)
        if items is not None:
            args.append('--plan-stdin')
        ran = _run(handler, args, stdin_payload=items)
        if ran is None:
            return None
        code, result = ran
        if code != 0 or result.get('status') not in ('queued', 'noop'):
            reason = result.get('reason') or result.get('error') or 'wiki_action_failed'
            return handler._json(409, {**result, 'error': reason, 'code': reason})
        wiki_actions.bulk_preview_items(sha, consume=True)
        _broadcast_runtime(handler)
        return handler._json(200, result)
    return handle


def _wiki_trash(step):
    def handle(handler, query):
        if step != 'preview' and not _require_writable(handler):
            return None
        body = _read_json_body(handler, query)
        if body is None:
            return None
        run = lambda args, **kwargs: _run(handler, args, **kwargs)  # noqa: E731
        if step == 'preview':
            out = lifecycle.trash_preview(run)
        elif step == 'refresh':
            hub = handler.app.hub
            out = lifecycle.trash_refresh(handler.app.run_action,
                                          lambda: hub.broadcast('runtime_updated', {'ts': now_iso()}))
        elif not valid_sha256(body.get('previewSha256')):
            return handler._error(400, 'wiki_trash_invalid')
        else:
            out = lifecycle.trash_apply(run, body['previewSha256'])
        if out is not None and step == 'apply' and out[0] == 200:
            _broadcast_runtime(handler)
        return None if out is None else handler._json(*out)
    return handle


ROUTES = (
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/sync'), _norm(action_sync)),
    ('GET', re.compile(rf'/api/targets/{_TARGET_RE}/actions/settings'), _norm(get_project_settings)),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/settings/preview'), _norm(preview_project_settings)),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/settings/apply'), _norm(apply_project_settings)),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/restore/preview'), _norm(preview_restore)),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/restore/apply'), _norm(apply_restore)),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/wiki-reverify/preview'), _norm(_wiki_preview('reverify'))),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/wiki-reverify/apply'), _norm(_wiki_apply('reverify'))),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/wiki-recompile/preview'), _norm(_wiki_preview('recompile'))),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/wiki-recompile/apply'), _norm(_wiki_apply('recompile'))),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/wiki-reverify-bulk/preview'), _norm(_wiki_bulk_preview('reverify'))),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/wiki-reverify-bulk/apply'), _norm(_wiki_bulk_apply('reverify'))),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/wiki-recompile-bulk/preview'), _norm(_wiki_bulk_preview('recompile'))),
    ('POST', re.compile(rf'/api/targets/{_TARGET_RE}/actions/wiki-recompile-bulk/apply'), _norm(_wiki_bulk_apply('recompile'))),
    ('POST', re.compile(r'/api/actions/cleanup/preview'), preview_cleanup),
    ('POST', re.compile(r'/api/actions/cleanup/apply'), apply_cleanup),
    ('POST', re.compile(r'/api/actions/wiki-trash/preview'), _wiki_trash('preview')),
    ('POST', re.compile(r'/api/actions/wiki-trash/refresh-inventory'), _wiki_trash('refresh')),
    ('POST', re.compile(r'/api/actions/wiki-trash/apply'), _wiki_trash('apply')),
    ('POST', re.compile(r'/api/installs/([0-9a-f]{32})/actions/learning/teacher/preview'), preview_learning_teacher),
    ('POST', re.compile(r'/api/installs/([0-9a-f]{32})/actions/learning/teacher/apply'), apply_learning_teacher),
    ('POST', re.compile(r'/api/installs/([0-9a-f]{32})/actions/learning/rollback/preview'), preview_learning_rollback),
    ('POST', re.compile(r'/api/installs/([0-9a-f]{32})/actions/learning/rollback/apply'), apply_learning_rollback),
    ('POST', re.compile(r'/api/onboarding/preview'), preview_onboarding),
    ('POST', re.compile(r'/api/onboarding/apply'), apply_onboarding),
)
