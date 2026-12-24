import {safeText} from '../text';

const ERROR_CODES: Readonly<Record<string, string>> = {
  target_deferred: '작업을 끝내지 못해 다시 시도합니다. 행의 상세 진단에서 보류 사유와 기록 코드를 확인하세요.',
  target_preparing: '임베딩 서비스가 시작될 때까지 동기화를 기다립니다. 잠시 후 Overview에서 동기화 상태를 다시 확인하세요.',
  target_preparing_stalled: '임베딩 서비스가 5분 이상 준비되지 않았습니다. Runtime 탭에서 임베딩 서비스 상태를 확인하세요.',
  target_child_failed: '백그라운드 작업 프로세스가 실패했습니다. 행의 상세 진단에 기록된 종료 상태와 stderr를 확인하세요.',
  target_launch_failed: '백그라운드 작업을 실행하지 못했거나 실행 제한 시간을 넘었습니다. Runtime 탭과 MemVane 로그를 확인하세요.',
  target_entry_unavailable: '백그라운드 작업 진입점을 찾을 수 없습니다. 설치된 플러그인 번들과 Runtime 상태를 확인하세요.',
  target_result_invalid: '백그라운드 작업이 읽을 수 없는 결과를 반환했습니다. 상세 진단 또는 MemVane 로그를 확인하세요.',
  target_journal_changed: '작업 도중 프로젝트의 색인 연결이 바뀌었습니다. Overview에서 상태 재스캔을 실행한 뒤 상태를 확인하세요.',
  route_unproved: '프로젝트의 MemVane 연결 정보를 확인하지 못했습니다. Overview의 프로젝트 상태와 .memvane/settings.json을 확인하세요.',
  view_preparing: '이 체크아웃에서 읽을 수 있는 색인이 아직 게시되지 않았습니다. Overview에서 색인을 동기화한 뒤 다시 확인하세요.',
  checkout_changed: 'Recall 처리 중 체크아웃이 바뀌어 컨텍스트를 넣지 않았습니다. 작업이 끝난 뒤 다시 시도하세요.',
  reader_settings_resealing: '프로젝트 설정이 바뀌어 새 색인을 게시하는 중입니다. 동기화가 끝나면 Recall을 다시 확인하세요.',
  route_settings_changed: '프로젝트 이름 등 색인 연결에 사용한 설정이 바뀌었습니다. .memvane/settings.json과 연결 상태를 확인하세요.',
  learning_profile_rebind_required: '설치된 학습 런타임과 프로젝트 학습 프로필의 연결을 갱신해야 합니다. Runtime 탭의 학습 상태를 확인하세요.',
  wiki_store_capacity_near: '위키 카드 수나 전체 크기가 색인 저장 한도에 가까워 새 카드 추출을 미루고 있습니다. Wiki 탭과 skipPaths 설정을 확인하세요.',
};

export function errorCodeExplanation(code: string): string | undefined {
  return Object.hasOwn(ERROR_CODES, code) ? ERROR_CODES[code] : undefined;
}

export function errorCodeNote(code: string): string {
  if (!code) return '당시 이벤트에 원인 코드가 기록되지 않았습니다. 상세 진단 또는 MemVane 로그를 확인하세요.';
  return errorCodeExplanation(code) ?? '상세 진단이나 MemVane 로그에서 무슨 일이 있었는지 확인하세요.';
}

export function ErrorCodeGuide({observed}: {observed: readonly string[]}) {
  const unknown = [...new Set(observed)].filter(code => code && errorCodeExplanation(code) === undefined);
  const codes = [...Object.keys(ERROR_CODES), ...unknown];
  return (
    <details class="code-guide">
      <summary>오류 코드와 설명</summary>
      <dl>
        {codes.map(code => (
          <div key={code}>
            <dt class="mono">{safeText(code)}</dt>
            <dd>{errorCodeExplanation(code) ?? '이 코드의 상세 진단 또는 MemVane 로그를 확인하세요.'}</dd>
          </div>
        ))}
      </dl>
    </details>
  );
}
