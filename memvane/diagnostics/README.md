# 진단

설치 이벤트와 trace 기록을 다룬다. 진단 기록 실패는 hook을 실패시키지 않는다.

구현: `diagnostic_trace.py`, `event_log.py`, `refusal_counter.py`, `job_telemetry.py`, `event_queries.py`, `event_summary.py`, `slo.py`, `search_need_slo.py`.

설치의 `events.lock`을 공유 모드로 얻지 못하면 bounded retry 뒤 행을 버리고 `events.refused.json`의 `refused`에 1을 더하며 마지막 사유를 `events_lock_busy`로 남긴다. 같은 프로세스가 다음 행을 쓰면 그때까지 버린 행 수를 `dropped`에 싣는다.

### 거절 카운터 호환성

새 writer는 `events.refused.lock`과 현재 카운터 파일의 잠금을 각각 한 번만 비차단으로 시도한다. 카운터 파일 잠금은 1.x writer와의 공유 경계다. 첫 카운터는 덮어쓰기 금지 rename으로 게시한다. 파일시스템이나 플랫폼이 해당 rename을 지원하지 않으면 같은 디렉터리에서 하드 링크로 게시한다. 이후 갱신은 같은 디렉터리에서 rename으로 교체한다. 잠금 경합이나 쓰기 실패로 증분이 빠질 수 있다. 동시 writer는 같은 시도를 두 번 세지 않는다. 새 writer와 동시에 구버전 writer가 열어 둔 inode를 갱신하면 그 증분이 보이지 않을 수 있다. 구버전 writer가 직접 쓰는 동안에는 구버전의 부분 읽기 가능성도 적용된다.

| 실행 경로 | 쓰거나 읽는 필드 | 혼용 시 동작 |
|---|---|---|
| 현재 `event_log._write` → `_count_refusal` | `refused`, `lastReason`, `lastTs`와 선택 필드 `lastNonBusyReason`, `lastNonBusyTs` | 기존 파일에서 누적 건수를 이어간다. `events_lock_busy`가 와도 이전의 마지막 비경합 사유를 보존한다. |
| 출시 1.x `event_log._count_refusal` | `refused`, `lastReason`, `lastTs` | 누적 건수를 이어 쓰며 선택 필드를 남기지 않는다. 새 writer는 구버전의 마지막 사유가 비경합이면 그 사유에서 복원한다. |
| 현재 `event_log.inspect` → 단일 설치 `skills/logs/scripts/logs.py`의 `main`·`_header` | 누적 건수, 마지막 사유와 마지막 비경합 사유 | 마지막 사유가 경합이면 이전 비경합 사유도 표시한다. `writable`은 로그 파일 상태로 판단한다. |
| 출시 1.x `event_log.inspect` 및 단일 설치 logs 헤더 | `refused`, `lastReason`, `lastTs` | 새 사유 문자열과 누적 건수를 표시한다. 추가 키를 읽지 않는다. |
| 현재 및 출시 `v1.1.16`의 `release_smoke_aged.py` 원격 `refused_count` → 고정·수집·`log_span` | 정수 `refused` | 사유 및 추가 키와 관계없이 고정 시점과 수집 시점의 건수를 비교한다. |
| logs 통합 `_target_status`·이벤트 집계·대시보드 | 파일 상태·크기 및 `events.jsonl` | 카운터 상세는 집계나 UI 상태에 쓰지 않는다. |

## 이벤트 조회 (읽기 전용)

`event_log.read`가 돌려준 행을 파일 없이 가공한다. 쓰기와 파일 열기는 하지 않는다. `slo.install_size`와 `identity` 줄만 설치의 `route.json`과 위키 root 이름을 읽는다.

- `api.query_events(rows, view, *, hours, event, raw)`: `view`는 `recalls`·`errors`·`events`·`None`이다. `raw=True`면 먼저 가시성 규칙을 적용한다. `diagnostic.part` 행은 버리고, `diagnostic.header`는 고정 metadata만 남기고, 구형 설치가 저장한 `prompt.text`는 지운다.
- Recall 이벤트가 4,096바이트를 넘으면 selector 진단값과 상관 키를 차례로 줄인 뒤 카드 목록을 줄인다. 한도 안에서 상관 키와 카드 기록을 최대한 보존한다.
- `api.summarize_events(rows, hours, *, unified)`: `memvane:logs` summary 화면의 줄 목록이다. 이벤트 수, hook 지연 백분위, recall semantic 비율(`semantic`·`fullCoverage`, `vectorSource`별), 단계 중앙값, sync 연속 실패와 점유 줄(설치별), 마지막 publish·error, teacher·학습 줄, 경로가 없어 기다리는 Selector 줄(`selector waiting`, 보존된 행 전체에서 설치별 마지막 유지보수 행)을 담는다. `recall` 지연 백분위·단계 중앙값·semantic 비율 집계에서 프롬프트 검색 게이트가 건너뛴 행(`needDecision == 'skip'`)은 제외하고, 판정 행이 있으면 `search need:` 요약 줄을 추가한다. 저장된 문자열은 모두 terminal escape를 거친다.
- `api.slo_lines(rows, hours, *, state_root, text)`: 설치 하나의 SLO 줄이다. 기본은 dict 목록이고 `text=True`면 escape된 문자열이다. semantic 줄은 `SEMANTIC_USED = ('complete', 'partial')`, `fullCoverage`, `arenaFullCoverage`, `partial` 건수, `vectorSource == 'arena'` 비율을 센다. 프롬프트 검색 게이트가 건너뛴 행(`needDecision == 'skip'`)은 `hook`·`stage`·`semantic`·`selector`·`host` 줄 집계에서 제외하고, `search_need_slo.py`의 `search_need_line`이 별도 `searchNeed` 줄(`skipRate`·`shadowSkipRate`·`skipMsP50`·`skipMsP95`·`savedMsP50`·`shadowHighCosine`·`shadowSelectorAnswered`·`manualAfterSkip`·`reaskAfterSkip`)을 계산한다.
- `slo.lock_line(rows, hours)`: 계정 runtime 로그의 `lock.stall` 행으로 `locks` 줄 하나를 만든다. 같은 (`lock`, `recordedPid`, `recordedSince`, `recordedUptime`)은 한 건으로 세고, 건수·잠금별 건수와 마지막 이벤트의 값을 담는다. 잠금 이름과 kind가 `types.STALL_KINDS`에 있고 값의 형식이 맞고 시각이 실제 날짜이며 `heldSeconds`가 `types.STALL_SECONDS` 이상인 행만 읽는다. 목표는 없다(`shown`). 잠금이 계정 단위라 `api.slo_lines`에는 들어가지 않고 `memvane:logs --slo`의 텍스트 출력에만 붙는다.
- `api.reassemble_diagnostic(rows, diagnostic_id)`: 명시적으로 요청할 때만 진단 본문을 재조립한다. 결과는 `complete`, `incomplete`(ID 오류·누락·200행 초과·결함), `unavailable`(재조립기 실패) 중 하나다.

`sourceCurrentnessMs`는 카드 인용 목록의 파싱을 시작하기 전부터 원문 길이·SHA 확인이 끝날 때까지의 벽시계 경과 시간이다. `stage.sourceCurrentnessTarget`은 이 단계의 p50 목표인 100ms다.

escape 규칙: 제어·format(Bidi 제어 포함)·surrogate·줄/문단 구분 문자는 `\xNN`·`\uNNNN` 형태 텍스트가 된다. JSON 출력은 같은 문자를 `\u` escape로 바꾼다. 저장된 바이트는 바꾸지 않는다.

`skills/logs/scripts/logs.py`는 이 함수로 화면을 그린다. `--all`의 다중 대상 해석(`registry.log_targets`)과 `--register`, `--learning-check`는 상위 도메인을 쓰므로 skill에 남는다. `skills/logs/scripts/logs_slo.py`는 `slo.py`의 이름을 다시 내보낸다.

`wiki.compile.write` 오류는 후보 작성기의 고정 실패 코드, 검사 결과 코드와 프로세스 종료 코드를 기록한다. 카드 제목·본문·작성기의 stderr는 기록하지 않는다.
