# 진단

설치 이벤트와 trace 기록을 다룬다. 진단 기록 실패는 hook을 실패시키지 않는다.

구현: `diagnostic_trace.py`, `event_log.py`, `job_telemetry.py`, `event_queries.py`, `event_summary.py`, `slo.py`, `search_need_slo.py`.

설치의 `events.lock`을 공유 모드로 얻지 못하면 bounded retry 뒤 행을 버리고 `events.refused.json`의 `refused`에 1을 더하며 마지막 사유를 `events_lock_busy`로 남긴다. 카운터 잠금은 한 번만 시도한다. 카운터가 잠겨 있거나 쓰기에 실패하면 그 증분은 남지 않는다. 같은 프로세스가 다음 행을 쓰면 그때까지 버린 행 수를 `dropped`에 싣는다.

단일 설치의 `memvane:logs` 텍스트 헤더는 누적 거절 건수와 마지막 사유를 표시한다. 출시 smoke Q1 수집기는 사유와 관계없이 고정 시점의 건수와 수집 시점의 건수를 비교한다. 대시보드와 이벤트 집계는 `events.jsonl` 행을 사용한다.

## 이벤트 조회 (읽기 전용)

`event_log.read`가 돌려준 행을 파일 없이 가공한다. 쓰기와 파일 열기는 하지 않는다. `slo.install_size`와 `identity` 줄만 설치의 `route.json`과 위키 root 이름을 읽는다.

- `api.query_events(rows, view, *, hours, event, raw)`: `view`는 `recalls`·`errors`·`events`·`None`이다. `raw=True`면 먼저 가시성 규칙을 적용한다. `diagnostic.part` 행은 버리고, `diagnostic.header`는 고정 metadata만 남기고, 구형 설치가 저장한 `prompt.text`는 지운다.
- `api.summarize_events(rows, hours, *, unified)`: `memvane:logs` summary 화면의 줄 목록이다. 이벤트 수, hook 지연 백분위, recall semantic 비율(`semantic`·`fullCoverage`, `vectorSource`별), 단계 중앙값, sync 연속 실패와 점유 줄(설치별), 마지막 publish·error, teacher·학습 줄을 담는다. `recall` 지연 백분위·단계 중앙값·semantic 비율 집계에서 프롬프트 검색 게이트가 건너뛴 행(`needDecision == 'skip'`)은 제외하고, 판정 행이 있으면 `search need:` 요약 줄을 추가한다. 저장된 문자열은 모두 terminal escape를 거친다.
- `api.slo_lines(rows, hours, *, state_root, text)`: 설치 하나의 SLO 줄이다. 기본은 dict 목록이고 `text=True`면 escape된 문자열이다. semantic 줄은 `SEMANTIC_USED = ('complete', 'partial')`, `fullCoverage`, `arenaFullCoverage`, `partial` 건수, `vectorSource == 'arena'` 비율을 센다. 프롬프트 검색 게이트가 건너뛴 행(`needDecision == 'skip'`)은 `hook`·`stage`·`semantic`·`selector`·`host` 줄 집계에서 제외하고, `search_need_slo.py`의 `search_need_line`이 별도 `searchNeed` 줄(`skipRate`·`shadowSkipRate`·`skipMsP50`·`skipMsP95`·`savedMsP50`·`shadowHighCosine`·`shadowSelectorAnswered`·`manualAfterSkip`·`reaskAfterSkip`)을 계산한다.
- `api.reassemble_diagnostic(rows, diagnostic_id)`: 명시적으로 요청할 때만 진단 본문을 재조립한다. 결과는 `complete`, `incomplete`(ID 오류·누락·200행 초과·결함), `unavailable`(재조립기 실패) 중 하나다.

`sourceCurrentnessMs`는 카드 인용 목록의 파싱을 시작하기 전부터 원문 길이·SHA 확인이 끝날 때까지의 벽시계 경과 시간이다. `stage.sourceCurrentnessTarget`은 이 단계의 p50 목표인 100ms다.

escape 규칙: 제어·format(Bidi 제어 포함)·surrogate·줄/문단 구분 문자는 `\xNN`·`\uNNNN` 형태 텍스트가 된다. JSON 출력은 같은 문자를 `\u` escape로 바꾼다. 저장된 바이트는 바꾸지 않는다.

`skills/logs/scripts/logs.py`는 이 함수로 화면을 그린다. `--all`의 다중 대상 해석(`registry.log_targets`)과 `--register`, `--learning-check`는 상위 도메인을 쓰므로 skill에 남는다. `skills/logs/scripts/logs_slo.py`는 `slo.py`의 이름을 다시 내보낸다.

`wiki.compile.write` 오류는 후보 작성기의 고정 실패 코드, 검사 결과 코드와 프로세스 종료 코드를 기록한다. 카드 제목·본문·작성기의 stderr는 기록하지 않는다.
