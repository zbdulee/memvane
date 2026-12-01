"""Format the bounded evidence on wake events for the dashboard."""

import re

_WAKE_DEFERRED = re.compile(
    r'deferred:(pending|deferred|blocked|indexed|drained|unchanged|unlabeled):'
    r'([a-z0-9_.-]{1,80})(?::[a-z0-9_.:-]{1,161})?'
)
_FINDING_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}')
_COMPILE_HOLDS = {
    'worker_busy': '다른 위키 워커가 작업 중입니다.',
    'extractor_budget': '이번 회차의 추출 호출 예산에 도달했습니다.',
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
    text = _COMPILE_HOLDS.get(hold) if isinstance(hold, str) else None
    lines = [
        '작업 상태  ' + _WORK_STATES.get(state, state),
        '보류 사유  ' + (text or (reason if reason != 'unlabeled' else '세부 원인 미기록')),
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
