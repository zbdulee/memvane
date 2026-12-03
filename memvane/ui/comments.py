"""User feedback comments attached to dashboard views or picked UI elements."""
from __future__ import annotations

from datetime import datetime, timezone
import re
import secrets

from memvane.ui import platform_io
from memvane.ui.types import (
    COMMENT_STATUSES,
    COMMENTS_FILE,
    COMMENTS_LOCK_FILE,
    COMMENTS_SCHEMA,
    MAX_COMMENT_BODY_CHARS,
    MAX_COMMENT_HASH_CHARS,
    MAX_COMMENT_TEXT_CHARS,
    MAX_COMMENTS,
    TABS,
    TARGET_ID,
)

COMMENT_ID = re.compile(r'cmt_[0-9a-f]{12}')
MAX_COMMENT_FILE_BYTES = 512 * 1024
# The old writer could fill all 200 rows with text escaping to six bytes per character.
MAX_LEGACY_COMMENT_FILE_BYTES = 8 * 1024 * 1024


class CommentError(ValueError):
    """Invalid input or state limit on UI feedback comments."""


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _comments_path(home=None, *, create=False):
    return platform_io.ui_dir(home, create=create) / COMMENTS_FILE


def _lock_path(home=None):
    return platform_io.ui_dir(home, create=True) / COMMENTS_LOCK_FILE


def _clean_text(value, limit):
    if value is None:
        return None
    if not isinstance(value, str):
        raise CommentError('ui_comment_invalid')
    text = value.strip()
    return text[:limit] if text else None


def _clean_route_hash(value):
    text = _clean_text(value, MAX_COMMENT_HASH_CHARS)
    if text is None:
        return None
    if not text.startswith('#'):
        raise CommentError('ui_comment_invalid')
    return text


def _clean_element(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise CommentError('ui_comment_invalid')
    selector = _clean_text(raw.get('selector'), MAX_COMMENT_TEXT_CHARS)
    tag = _clean_text(raw.get('tag'), 40)
    if selector is None or tag is None:
        raise CommentError('ui_comment_invalid')
    return {
        'selector': selector,
        'tag': tag.lower(),
        'ariaLabel': _clean_text(raw.get('ariaLabel'), MAX_COMMENT_TEXT_CHARS),
        'textSnippet': _clean_text(raw.get('textSnippet'), MAX_COMMENT_TEXT_CHARS),
    }


def _clean_context(raw, bundle_version=None):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise CommentError('ui_comment_invalid')
    tab = raw.get('tab')
    if tab is not None and tab not in TABS:
        raise CommentError('ui_comment_invalid')
    target_id = raw.get('targetId')
    if target_id is not None and (not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id)):
        raise CommentError('ui_comment_invalid')
    kind = raw.get('checkoutKind')
    if kind is not None and kind not in ('main', 'worktree'):
        raise CommentError('ui_comment_invalid')
    return {
        'tab': tab,
        'routeHash': _clean_route_hash(raw.get('routeHash')),
        'targetId': target_id,
        'projectName': _clean_text(raw.get('projectName'), MAX_COMMENT_TEXT_CHARS),
        'checkoutKind': kind,
        'branch': _clean_text(raw.get('branch'), MAX_COMMENT_TEXT_CHARS),
        'bundleVersion': _clean_text(bundle_version, 64),
        'element': _clean_element(raw.get('element')),
    }


def _read_rows(home=None):
    try:
        data = platform_io.read_private_json(_comments_path(home), max_bytes=MAX_LEGACY_COMMENT_FILE_BYTES)
    except FileNotFoundError:
        return []
    if data is None:
        return []
    if data.get('schema') != COMMENTS_SCHEMA or not isinstance(data.get('comments'), list):
        raise CommentError('ui_comments_malformed')
    return [row for row in data['comments'] if isinstance(row, dict)]


def _document(rows):
    return {'schema': COMMENTS_SCHEMA, 'comments': rows}


def _recovery_limit(rows):
    # While above the normal ceiling, accept only strictly smaller documents.
    size = len(platform_io.private_json_bytes(_document(rows)))
    return max(MAX_COMMENT_FILE_BYTES, size - 1)


def _write_rows(rows, home, *, limit):
    try:
        platform_io.write_private_json(_comments_path(home, create=True), _document(rows), max_bytes=limit)
    except platform_io.UiStateRefused as exc:
        if str(exc) == 'ui_file_too_large':
            raise CommentError('ui_comments_limit_reached') from exc
        raise


def _counts(rows):
    open_count = sum(1 for row in rows if row.get('status') == 'open')
    return open_count, len(rows) - open_count


def list_comments(home=None, *, status='all'):
    """Return ``{'comments', 'openCount', 'resolvedCount'}`` sorted newest first."""
    if status not in ('all', *COMMENT_STATUSES):
        raise CommentError('ui_comment_status_invalid')
    if platform_io.fixture_live_home(home):
        return {'comments': [], 'openCount': 0, 'resolvedCount': 0}
    try:
        rows = _read_rows(home)
    except (platform_io.UiStateRefused, CommentError):
        rows = []
    open_count, resolved_count = _counts(rows)
    filtered = rows if status == 'all' else [row for row in rows if row.get('status') == status]
    ordered = sorted(reversed(filtered), key=lambda row: str(row.get('createdAt') or ''), reverse=True)
    return {'comments': ordered, 'openCount': open_count, 'resolvedCount': resolved_count}


def create_comment(payload, *, bundle_version=None, home=None):
    """Validate and persist a new UI feedback comment."""
    if not isinstance(payload, dict):
        raise CommentError('ui_comment_invalid')
    body = _clean_text(payload.get('body'), MAX_COMMENT_BODY_CHARS)
    if body is None:
        raise CommentError('ui_comment_body_required')
    context = _clean_context(payload.get('context'), bundle_version=bundle_version)
    with platform_io.server_lock(_lock_path(home)):
        rows = _read_rows(home)
        if len(rows) >= MAX_COMMENTS:
            raise CommentError('ui_comments_limit_reached')
        now = _now_iso()
        item = {
            'id': f'cmt_{secrets.token_hex(6)}',
            'status': 'open',
            'body': body,
            'createdAt': now,
            'updatedAt': now,
            'context': context,
        }
        rows.append(item)
        _write_rows(rows, home, limit=MAX_COMMENT_FILE_BYTES)
        return item


def _validate_update(comment_id, status, body):
    if not isinstance(comment_id, str) or not COMMENT_ID.fullmatch(comment_id):
        raise CommentError('ui_comment_invalid')
    if status is not None and status not in COMMENT_STATUSES:
        raise CommentError('ui_comment_status_invalid')
    cleaned_body = _clean_text(body, MAX_COMMENT_BODY_CHARS) if body is not None else None
    if body is not None and cleaned_body is None:
        raise CommentError('ui_comment_body_required')
    if status is None and cleaned_body is None:
        raise CommentError('ui_comment_invalid')
    return cleaned_body


def update_comment(comment_id, *, status=None, body=None, home=None):
    """Update ``status`` and/or ``body`` of an existing comment."""
    cleaned_body = _validate_update(comment_id, status, body)
    with platform_io.server_lock(_lock_path(home)):
        rows = _read_rows(home)
        for row in rows:
            if row.get('id') != comment_id:
                continue
            limit = _recovery_limit(rows)
            if status is not None:
                row['status'] = status
            if cleaned_body is not None:
                row['body'] = cleaned_body
            row['updatedAt'] = _now_iso()
            _write_rows(rows, home, limit=limit)
            return row
    raise CommentError('ui_comment_not_found')


def delete_comment(comment_id, *, home=None):
    """Delete an existing comment by id."""
    if not isinstance(comment_id, str) or not COMMENT_ID.fullmatch(comment_id):
        raise CommentError('ui_comment_invalid')
    with platform_io.server_lock(_lock_path(home)):
        rows = _read_rows(home)
        kept = [row for row in rows if row.get('id') != comment_id]
        if len(kept) == len(rows):
            raise CommentError('ui_comment_not_found')
        _write_rows(kept, home, limit=_recovery_limit(rows))
    return {'deleted': True, 'id': comment_id}


def mutate_http(action, body, *, bundle_version, home=None):
    """Execute create/update/delete HTTP payload and return ``(status, data, error)``."""
    try:
        if action == 'create':
            return 200, {'comment': create_comment(body, bundle_version=bundle_version, home=home)}, None
        if action == 'update':
            item = update_comment(body.get('id'), status=body.get('status'), body=body.get('body'), home=home)
            return 200, {'comment': item}, None
        return 200, delete_comment(body.get('id'), home=home), None
    except platform_io.UiStateRefused as exc:
        return 409, None, str(exc)
    except CommentError as exc:
        code = str(exc)
        status = 409 if code == 'ui_comments_limit_reached' else (404 if code == 'ui_comment_not_found' else 400)
        return status, None, code


def comments_list_handler(handler, query):
    status = (query.get('status') or ['all'])[0]
    try:
        return handler._json(200, list_comments(handler.app.home, status=status))
    except CommentError as exc:
        return handler._error(400, str(exc))


def _comments_mutate_handler(handler, action):
    if handler.app.preferences().get('feedbackCommentsEnabled') is not True:
        return handler._error(403, 'ui_comments_disabled')
    body = handler._body()
    if body is None:
        return None
    code, data, err = mutate_http(action, body, bundle_version=handler.app.bundle_version, home=handler.app.home)
    if err is not None:
        return handler._error(code, err)
    handler.app.hub.broadcast('comments_updated', {'ts': _now_iso()})
    return handler._json(code, data)


def comments_create_handler(handler, query):
    return _comments_mutate_handler(handler, 'create')


def comments_update_handler(handler, query):
    return _comments_mutate_handler(handler, 'update')


def comments_delete_handler(handler, query):
    return _comments_mutate_handler(handler, 'delete')


ROUTES = (
    ('GET', re.compile(r'/api/comments'), comments_list_handler),
    ('POST', re.compile(r'/api/comments'), comments_create_handler),
    ('POST', re.compile(r'/api/comments/update'), comments_update_handler),
    ('POST', re.compile(r'/api/comments/delete'), comments_delete_handler),
)
