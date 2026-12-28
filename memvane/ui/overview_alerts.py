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


def registry_alerts(snapshot):
    """Registry alerts: a registry that cannot be read. A stale snapshot is the banner's note, not an alert."""
    status = snapshot.get('status')
    if status not in REGISTRY_TROUBLE:
        return []
    code = 'registry_' + status
    return [{'code': code, 'severity': 'warn', 'scope': {'kind': 'global'},
             'message': str(snapshot.get('reason') or code), 'retryInSeconds': None}]


def view_check_alerts(view_check):
    """After the last explicit view check, some linked worktrees have no result (limit, time budget, unjudged)."""
    if not view_check or view_check['known'] >= view_check['total']:
        return []
    message = f'연결 worktree {view_check["total"]}개 중 {view_check["known"]}개의 상태를 확인했습니다.'
    if view_check['unjudged']:
        message += f' 이번 재스캔에서 {view_check["unjudged"]}개는 판정하지 못했습니다.'
    return [{'code': 'view_check_partial', 'severity': 'info', 'scope': {'kind': 'global'},
             'message': message + ' 상태 재스캔을 다시 실행하면 나머지를 이어서 확인합니다.',
             'retryInSeconds': None}]


def install_alerts(install_id, digest):
    """Banner rows of one install's last-day warnings, in words."""
    scope = {'kind': 'install', 'installId': install_id}
    alerts = []
    for code, count in digest['warnings'].items():
        if resource_deferred(code):
            continue  # counted per recall row below
        if code == 'wiki_store_capacity_near':
            message = f'위키 카드가 저장 한도의 90%에 닿아 새 카드 추출 {count}건이 대기 중입니다.'
        elif code == 'prune_clock_ahead':
            message = '시스템 시계가 앞서 있을 수 있어 오래된 카드 정리를 보류했습니다. 시스템 시계의 UTC 시각이 맞는지 확인하세요.'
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
            'message': f'연결 worktree {node["displayRoot"]}의 위키 색인을 준비하는 중이라 '
                       '이 체크아웃의 recall은 아직 컨텍스트를 주지 않습니다.',
            'retryInSeconds': None}


def unchecked_alert(install_id, count):
    return {'code': 'view_preparing_unchecked', 'severity': 'info',
            'scope': {'kind': 'install', 'installId': install_id},
            'message': f'최근 24시간에 연결 worktree의 recall {count}회가 컨텍스트 없이 끝났습니다. '
                       '그때 위키 색인을 준비하는 중이었습니다. 상태 재스캔을 실행하면 지금 준비 중인 worktree를 확인할 수 있습니다.',
            'retryInSeconds': None}


def worktree_views(install_id, digest, nodes, view_states, candidates):
    """Probe candidates and alerts of an install's linked worktree nodes.

    Only an install whose ``digest`` counts a ``view_preparing`` recall in the
    last 24 h has candidates: each ``ready`` node, as ``(targetId, installId,
    displayRoot, storePath)`` with the main checkout's proved store. One the
    last explicit check found preparing becomes ``view_preparing`` with an
    alert naming its path; while some candidate has no standing result, the
    install gets one ``view_preparing_unchecked`` line with the recall count.
    """
    alerts = []
    store_path = digest.get('_storePath') if digest else None
    if not digest or not digest.get('viewPreparing24h') or not isinstance(store_path, str):
        return alerts
    unchecked = 0
    for node in nodes:
        if node['viewState'] != 'ready':
            continue
        candidates.append((node['targetId'], install_id, node['displayRoot'], store_path))
        state = view_states.get(node['targetId'])
        if state == 'preparing':
            node['viewState'] = 'view_preparing'
            alerts.append(view_alert(node))
        elif state is None:
            unchecked += 1
    if unchecked:
        alerts.append(unchecked_alert(install_id, digest['viewPreparing24h']))
    return alerts
