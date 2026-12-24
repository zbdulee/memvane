"""Format the bounded evidence on wake events for the dashboard."""

import re

_WAKE_DEFERRED = re.compile(
    r'deferred:(pending|deferred|blocked|indexed|drained|unchanged|unlabeled):'
    r'([a-z0-9_.-]{1,80})(?::[a-z0-9_.:-]{1,161})?'
)
_FINDING_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}')
_COMPILE_HOLDS = {
    'worker_busy': '다른 위키 워커가 작업 중입니다.',
    'extractor_budget': '이번 회차의 추출 호출 예산을 다 썼습니다.',
}
_WAKE_REASONS = {
    'compile_paths_unavailable': '위키 폴더나 compile 폴더가 복구되기를 기다립니다. 프로젝트 안의 관리 디렉터리를 복원하고 다시 요청하면 저장된 응답으로 이어서 처리합니다.',
    'writer_retry_wait': '저장된 응답으로 카드 쓰기를 다시 시도할 예정입니다.',
    'compile_backlog_not_reduced': '이번 회차가 끝났지만 남은 위키 원문·갱신 대기가 줄어들지 않았습니다.',
    'compile_backlog_unmeasured': '이번 회차가 끝났지만 원문·갱신 대기 수를 측정하지 못해 진행 여부를 확인할 수 없습니다.',
    'compile_extractor_budget': '이번 회차의 추출 호출 예산을 다 써서 남은 작업을 다음 회차로 넘겼습니다.',
    'compile_verify_pending': '추출을 기다리는 원문은 없지만 카드 검수 대기열에 남은 작업이 있습니다.',
    'compile_work_remaining': '추출을 기다리는 원문은 없지만 위키에서 처리할 작업이 남아 있습니다.',
    'schema3_progress_ingest': '변경된 위키 문서를 색인에 반영 중입니다.',
    'schema3_progress_vector': '의미 검색 벡터를 채우는 중입니다.',
    'schema3_ingest_backlog': '변경된 위키 문서를 색인에 차례로 반영하는 중입니다.',
    'schema3_view_preparing': '첫 색인을 준비하는 중입니다.',
    'schema3_vector_budget': '이번 회차의 벡터 생성 시간 예산을 다 써서 다음 회차에 이어서 처리합니다.',
    'schema3_vector_deadline': '벡터 생성 제한 시간이 다 되어 다음 회차에 이어서 처리합니다.',
    'schema3_vector_content_busy': '다른 작업이 같은 문서의 벡터를 생성 중이라 다음 회차에 다시 시도합니다.',
    'schema3_pass_budget': '이번 색인 동기화 회차의 처리 예산을 다 써서 다음 회차에 이어서 처리합니다.',
    'owner_busy': '다른 작업이 같은 색인을 사용 중입니다.',
}
_WORK_STATES = {
    'pending': '미완료',
    'deferred': '보류',
    'blocked': '진행 차단',
    'unlabeled': '세부 상태 미기록',
}


def _compile_pass_lines(value):
    counts = value if isinstance(value, dict) else {}
    return [
        f'{label}  {count:,}건'
        for key, label in (('processed', '처리'), ('sourceRemaining', '잔여 원문'))
        if type(count := counts.get(key)) is int and 0 <= count <= 2**53 - 1
    ]


def wake_deferral_detail(row):
    if row.get('event') not in ('wake.compile', 'wake.sync') or row.get('reason') != 'target_deferred':
        return None
    raw = row.get('detail')
    parsed = _WAKE_DEFERRED.fullmatch(raw) if isinstance(raw, str) else None
    state, reason = parsed.groups() if parsed else ('unlabeled', 'unlabeled')
    summary = row.get('compilePass')
    hold = summary.get('hold') if isinstance(summary, dict) else None
    hold_text = _COMPILE_HOLDS.get(hold) if isinstance(hold, str) else None
    text = hold_text or _WAKE_REASONS.get(reason, reason)
    lines = [
        '작업 상태  ' + _WORK_STATES.get(state, state),
        '보류 사유  ' + (text if text != 'unlabeled' else '기존 이벤트에 원인 코드가 없습니다.'),
    ]
    if parsed:
        lines.append(f'기록 코드  deferred:{state}:{reason}')
    ms = row.get('ms')
    if type(ms) is int and 0 <= ms <= 2**53 - 1:
        lines.append(f'소요 시간  {ms // 1000}.{ms % 1000:03d}초')
    lines.extend(_compile_pass_lines(summary))
    return '\n'.join(lines)


def writer_failure_detail(row):
    if row.get('event') != 'wiki.compile.write':
        return None
    lines = []
    reason = row.get('reason')
    if isinstance(reason, str) and _FINDING_CODE.fullmatch(reason):
        lines.append(f'작성기 실패 코드  {reason}')
    findings = row.get('findings')
    if isinstance(findings, list):
        codes = [code for code in findings[:12] if isinstance(code, str) and _FINDING_CODE.fullmatch(code)]
        if codes:
            lines.append('후보 검사 결과  ' + ', '.join(codes))
    exit_code = row.get('writerExitCode')
    if type(exit_code) is int and -255 <= exit_code <= 255:
        lines.append(f'프로세스 종료 코드  {exit_code}')
    return '\n'.join(lines) or None
