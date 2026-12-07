"""Overview banner rows in words: registry trouble, an install's last-day warnings, preparing worktree views."""
from __future__ import annotations

from memvane.ui.types import RESOURCE_DEFERRED_BURST, RESOURCE_DEFERRED_SUFFIX

REGISTRY_TROUBLE = ('absent', 'busy', 'recovery_required')


def resource_deferred(code):
    """A ``laya_vector_*_resource_deferred`` note: the resource admission put the query embedding off."""
    return code.startswith('laya_vector_') and code.endswith(RESOURCE_DEFERRED_SUFFIX)


def row_codes(row):
    """An event row's reason and notes."""
    notes = row.get('notes') if isinstance(row.get('notes'), list) else ()
    return [code for code in (row.get('reason'), *notes) if isinstance(code, str)]


def deferred_recalls(rows):
    """Prompt and edit recall rows with a resource-deferred vector note, each row once."""
    return sum(1 for row in rows if row.get('event') in ('recall', 'recall.edit')
               and any(map(resource_deferred, row_codes(row))))


def view_preparing_row(row):
    """A recall that found its checkout's view not yet published."""
    return row.get('event') in ('recall', 'recall.edit') and (
        row.get('reason') == 'view_preparing' or 'laya_view_preparing' in row_codes(row))


def registry_alerts(snapshot, rescan_failure=None):
    """Registry alerts: a registry that cannot be read, or a stale one the automatic rescan failed to refresh.

    A stale or incomplete snapshot alone is no alert: the server rescans it in the background.
    """
    status = snapshot.get('status')
    alerts = []
    if status in REGISTRY_TROUBLE:
        code = 'registry_' + status
        alerts.append({'code': code, 'severity': 'warn', 'scope': {'kind': 'global'},
                       'message': str(snapshot.get('reason') or code), 'retryInSeconds': None})
    elif status == 'ok' and snapshot.get('stale') and isinstance(rescan_failure, str):
        alerts.append({'code': 'registry_rescan_failed', 'severity': 'warn', 'scope': {'kind': 'global'},
                       'message': f'등록 정보를 자동으로 다시 읽지 못했습니다({rescan_failure}).',
                       'retryInSeconds': None})
    return alerts


def install_alerts(install_id, digest):
    """Banner rows of one install's last-day warnings, in words."""
    scope = {'kind': 'install', 'installId': install_id}
    alerts = []
    for code, count in digest['warnings'].items():
        if resource_deferred(code):
            continue  # counted per recall row below
        if code == 'wiki_store_capacity_near':
            message = f'위키 게시 용량의 90% 기준에 걸린 새 카드 추출 {count}건이 대기 중입니다.'
        elif code == 'prune_clock_ahead':
            message = '오래된 카드가 많아 나이 정리를 보류했습니다. 시스템 시계의 UTC 시각을 확인하세요.'
        else:
            message = f'최근 24시간에 {count}회 기록되었습니다.'
        alerts.append({'code': code, 'severity': 'warn', 'scope': scope, 'message': message,
                       'retryInSeconds': None})
    deferred = digest.get('resourceDeferred24h', 0)
    if deferred:
        recent = digest.get('resourceDeferredRecent', 0)
        burst = recent >= RESOURCE_DEFERRED_BURST
        message = f'머신 부하가 높아 recall {deferred}회가 벡터 대신 키워드 검색만 사용했습니다.'
        if burst:
            message += f' 최근 1시간에만 {recent}회입니다.'
        alerts.append({'code': 'laya_vector_resource_deferred', 'severity': 'warn' if burst else 'info',
                       'scope': scope, 'message': message, 'retryInSeconds': None})
    return alerts


def view_alert(node):
    return {'code': 'view_preparing', 'severity': 'info',
            'scope': {'kind': 'target', 'targetId': node['targetId']},
            'message': f'연결 worktree {node["displayRoot"]}의 위키 view를 준비하는 중이라 '
                       '이 체크아웃의 recall은 아직 컨텍스트를 주지 않습니다.',
            'retryInSeconds': None}


def worktree_views(install_id, digest, nodes, view_states, candidates):
    """Probe candidates and alerts of an install's linked worktree nodes.

    Only an install whose ``digest`` counts a ``view_preparing`` recall in the
    last 24 h has candidates: each ``ready`` node, as ``(targetId, installId,
    displayRoot, storePath)`` with the main checkout's proved store. One the
    last probe found preparing becomes
    ``view_preparing`` with an alert.
    """
    alerts = []
    store_path = digest.get('_storePath') if digest else None
    if not digest or not digest.get('viewPreparing24h') or not isinstance(store_path, str):
        return alerts
    for node in nodes:
        if node['viewState'] != 'ready':
            continue
        candidates.append((node['targetId'], install_id, node['displayRoot'], store_path))
        if view_states.get(node['targetId']) == 'preparing':
            node['viewState'] = 'view_preparing'
            alerts.append(view_alert(node))
    return alerts
