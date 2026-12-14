# 1.1.17 출시 smoke Q1 자동 판정 설계

Q1의 자동 값은 참고용이다. 자동 게이트는 이번 편집을 받은 제품 hook, 그 요청을 처리한 sync pass, 해당 원문 revision을 실제로 게시한 view를 제품이 연결할 수 있을 때 사용한다. prompt SHA, 도착 세대와 시간 범위를 조합한 관측은 이 귀속을 입증하기 어렵다. 아래는 제품 변경 제안이다.

## 식별자와 writer

| 필드 | 의미와 최초 기록 위치 |
|---|---|
| `requestId` | 성공한 PostToolUse의 `index` hook 한 번에 발급하는 UUID. `host_response._serve_selected_once`가 실제 tool 결과·route를 검증한 뒤 발급한다. 한 hook의 여러 원문은 request id와 원문 키의 쌍으로 구분한다. |
| `sourceRevision` | collection과 정규화한 원문 키의 digest, 원문 전체의 SHA-256과 길이. hook은 성공한 편집 직후 검증된 root에서 안전하게 읽고 같은 파일인지 전후 확인한다. worker는 게시한 source 관측에서 독립적으로 계산한다. 읽기 상한 초과, 모호한 collection 매핑, 읽는 중 파일 변경은 관측 불가다. |
| `editNonceSha256` | Claude Edit hook은 `old_string`에 없고 `new_string`에 정확히 한 번 들어간 시도 표식을 찾는다. 표식은 `MEMVANEQ1-` 뒤에 소문자 16진수 32자를 붙인 ASCII 토큰이다. 앞뒤는 문자열 경계 또는 영문자·숫자·밑줄·하이픈 이외의 문자다. 새 표식이 하나로 식별되고 `sourceRevision`을 계산한 바이트에도 정확히 한 번 있으면 표식의 SHA-256을 기록한다. 기존 anchor에 들어 있던 이전 표식은 새 표식으로 세지 않는다. |
| `editEffectSha256` | hook이 받은 실제 `new_string`의 SHA-256. Edit 문맥을 확인할 때 쓰는 보조 증거다. |
| `viewBinding` | `installId`·`scopeId`·`storeIncarnation`과 worktree/branch 키의 digest 및 store `viewId`. hook에서 checkout을 고정하고 worker는 실제 publish handle의 정체성을 확인한다. |
| `syncPassId` | 개별 worker 호출 UUID. dispatcher가 child 실행 전에 생성한다. 재시도는 동일 request id와 새 pass id를 쓴다. |
| `generation`, `previousGeneration`, `ordinal` | 실제 commit으로 전진한 view head, 직전 head와 view 내 순번. `product_sync_worker._publish_generation`이 CAS 게시 성공 뒤 확인한다. lexical·vector가 각각 게시되면 두 head를 구분한다. |

| 이벤트 및 writer | 증거 행 |
|---|---|
| `index` · `host_response._emit_trace` | `proofVersion: 1`, request·revision·binding과 `editNonceSha256`, host session, 확인된 wake offer 상태. `editEffectSha256`은 보조 필드다. 기존 요약을 유지하고 요청별 행에 `proofKind: request_offer`를 붙인다. |
| `sync.profile` · `product_sync_worker._run_measured_sync` | `syncPassId`와 기존 성능·view 상태. 요청별 시작·결과 행은 이 id를 참조한다. |
| `index.publish` · `product_sync_worker._publish_generation` | `proofKind: source_revision`과 proof version, 두 id, revision·binding, 실제 게시 세대·직전 세대·순번. commit된 source 관측을 확인하고 직전 head에 없던 revision의 첫 게시만 기록한다. |
| `wake.sync` · `runtime_dispatch.run/_event` | pass 요약에 `syncPassId`, 요청별 `proofKind: request_result`에 두 id와 revision·binding·확인된 게시 세대 및 처리 상태. 조회의 일반 `indexed`와 요청의 `published`를 구분한다. |

원문·prompt 본문·절대 경로는 기록하지 않는다. 원문 키는 hook·scanner·collector에서 같은 규칙으로 정규화한다. 동시에 여러 요청이 들어와도 요청·원문별 고정 크기 행을 사용해 4096바이트 제한을 지킨다. dispatcher의 기존 `index.publish`는 `indexed` 종료의 호환 요약으로 유지한다. discovery나 vector가 `deferred`여도 실제 lexical commit에서 출발한 증거는 남는다. vector가 같은 revision을 물려받아도 첫 게시로 재기록하지 않는다.

## hook에서 게시까지

1. 성공한 checkout 내부 편집에서 hook은 install 전용 위치에 원자적으로 요청 증거 파일을 생성한다. 별도 schema를 사용하고 owner-only 열기, 횟수·크기 제한, 중복 id의 내용 일치를 적용한다. 파일 또는 hash 증거가 없더라도 제품 sync의 wake는 기존대로 제공한다. 해당 요청의 자동 판정은 근거가 없으면 보류한다.
2. hook은 원래의 프로젝트 target으로 `runtime.api.request('laya-sync', ...)`를 호출한다. 큐는 kind와 target으로 병합하므로 request payload를 넣을 자리가 없다. 증거 파일이 id를 운반하고 wake는 worker가 읽을 기회를 제공한다. offer가 승인되거나 overflow에 보관되면 결과를 hook 행에 남긴다. offer를 거절한 요청 파일이 다른 pass에서 보이더라도 collector는 승인 행이 없는 요청을 채택하지 않는다.
3. dispatcher는 실행 bundle의 capability를 확인하고 `syncPassId`를 child에 넘긴다. owner 아래에서 view별 요청 집합을 원문 스캔 전에 동결하고 pass 시작을 기록한다. 이미 스캔을 시작한 pass에는 새 요청을 소급해 붙이지 않는다. queue retry·overflow·handoff는 같은 요청 파일을 읽는다. linked 편집에는 main owner의 wake를 사용하면서 linked binding을 유지한다. SessionStart·수동 update, 광범위한 Bash, 경계 밖 편집은 이 직접 편집 증거를 만들지 않는다. wake 종류·target·DDL·settings 키·기존 inbox는 유지한다.
4. worker는 실제 게시한 view의 source 관측과 요청 revision을 비교한 뒤 게시 증거를 쓴다. pass가 `unchanged`이면 `already_present`, 명시적으로 다른 편집에 대체됐으면 `superseded`, 증명 중이면 `deferred`를 기록한다. 새 head가 없는 상태에서 게시 증거를 만들지 않는다. dispatcher는 child 결과와 route를 검증해 같은 id로 정산한다. 현재 child 결과를 버리는 `pending/deferred/blocked` 분기와 예외에서도 이미 맡은 요청을 식별한다. 예외를 귀속할 수 없으면 미완료로 기록한다.
5. 자동 판정에는 요청별 durable 시작·정산 기록을 함께 요구한다. 캡처, pass 시작, 최초 게시, pass 결과를 검증 가능한 상태 전이로 남긴다. 로그 쓰기 또는 counter 증가에 실패해도 pass 중단은 시작 상태로 남아야 한다. publish 직후 receipt 기록 전에 죽으면 재시도에서 나중 head에 과거 요청을 붙이지 않는다. 해당 시도는 보류하고 새 revision으로 측정한다. 수집 전의 활성 증거를 보존하고 공간 한도와 만료로 추적 못 한 경우를 수집기에 드러낸다. 증거 실패는 제품 sync를 막지 않는다.

## 자동 판정

- 업데이트 직후 시도 전에 hook·resident·dispatcher의 실행 bundle 버전과 후보 capability를 확인한다. 구버전 실행이 남아 있으면 후보 bundle로 세션·서비스를 다시 시작한 뒤 실행 버전을 재확인한다. 확인될 때까지 편집 프롬프트를 보내지 않고 사전 점검을 `BLOCKED`로 기록한다.
- 편집마다 새 nonce를 발급하고 시도 기록에 보관한다. 승격용 프롬프트 생성기는 추가할 문단에 nonce를 한 번만 넣고 전송 전에 그 개수를 확인한다. 수집기는 편집 전 install·scope·incarnation·worktree·branch·view와 head를 고정하고, 기존 원문에 nonce가 없는지 확인한다. 해당 프롬프트 turn이 끝난 뒤부터 다음 프롬프트를 보내기 전까지, nonce가 정확히 한 번 있는 파일의 안정된 바이트에서 SHA-256과 길이를 구한다. 이 관측과 앞 편집의 view 게시를 모두 확인한 뒤 다음 편집을 보낸다.
- 같은 host session과 원문 키에서 `editNonceSha256`이 이번 nonce의 SHA-256과 같고 `sourceRevision`의 SHA-256·길이가 수집기의 편집 후 관측과 같은 hook 요청을 하나 고른다. 이 결속에서는 모델이 고른 anchor·공백·문맥 범위를 허용한다. nonce나 바이트가 모호하면 해당 시도를 `BLOCKED`로 종료한다. 새 측정은 nonce를 다시 발급하고 편집 전 파일부터 관측한다.
- 선택한 요청의 승인된 offer, 동결된 pass의 시작과 `sync.profile`, 요청별 `wake.sync` 결과, `index.publish` 증거를 request·revision·binding·pass id로 연결한다. 정산된 generation과 게시 행이 일치해야 한다. 고정 view의 store 관측으로 실제 head가 전진했고 그 generation에 revision이 포함됐음을 확인한다. 이후 vector 세대로 앞서도 첫 게시의 source 관측 구간이 남아 있으면 검증할 수 있다.
- hook의 완료 행보다 worker 행이 먼저 쓰여도 id 연결은 성립한다. 순서는 상태 전이와 세대 ordinal로 판정한다. 시각은 join에 쓰지 않으며 monotonic deadline은 대기 한도에만 쓴다. 기존 recall 기준은 update 후 5개 표본의 `pinMs`·`lexicalMs`·`stillCurrentMs` 중앙값 각각 50 ms 이하다.
- 시도 전후 byte cursor와 파일 identity·크기를 고정하고 읽는다. 회전, 복사 중 교체, 절단·파싱 실패·누락 또는 `dropped`가 보이면 새 시도로 측정한다. 거절 카운터는 설치 전체의 보조 기록으로 남긴다. 증가나 읽기 실패만으로 판정을 바꾸지 않으며, 같은 값도 완전성을 입증하지 못한다. 이번 시도의 지원 hook·dispatcher·child 실행 bundle을 검증하고, 모든 요청과 맡은 pass의 durable 정산을 확인한 뒤 경계를 닫는다. 종료되지 않은 실행이나 필수 행 누락이 있으면 보류한다.
- 출시 1.x는 같은 로그·카운터에 쓰며 증거 파일과 새 필드를 모른다. 필드 없는 요약 행은 기존 집계가 계속 읽는다. 해당 행의 pid나 시각으로 출처를 추정하는 대신, 요청의 id 사슬과 고정 view head의 `previousGeneration`·`ordinal` CAS 연속성으로 이번 편집을 증명한다. 시도 시작 head에서 해당 요청의 게시까지 설명되지 않는 head가 없고 필수 증거가 완결되면 필드 없는 행은 판정에서 제외한다. 구버전 worker가 먼저 head를 바꿔 `already_present`만 남으면 자동 판정은 보류한다. 구버전 baseline은 비교 자료로 둔다.

| 증거 상태 | 기대 판정 |
|---|---|
| 후보의 모든 편집이 같은 요청·revision·view·pass·실제 게시로 결속되고 로그·정산·recall 기준을 만족 | PASS |
| 모델이 고른 anchor 때문에 실제 `new_string`이 프롬프트의 문단과 다름. 이번 nonce가 `new_string`에 한 번 있고 hook과 수집기의 편집 후 바이트가 일치하며 나머지 기준 충족 | PASS |
| nonce가 없거나 중복, 또는 hook과 수집기가 서로 다른 편집 후 바이트를 관측 | BLOCKED. 해당 시도를 종료하고 새 측정에는 새 nonce와 사전 관측을 사용 |
| 병합 wake가 각 요청의 정확한 revision을 게시하거나, 확정 lexical 게시가 같은 revision의 vector 게시로 이어짐. 각 첫 도달 증거 보존 | PASS |
| 같은 로그에 구버전 행이 있어도, 요청 id 사슬이 완결되고 고정 view의 시작 head부터 해당 게시까지 CAS 연속성이 증명됨 | PASS |
| 증거가 완전하고 이번 요청이 terminal 실패, 잘못된 revision/view 게시 또는 명시적 supersession으로 기대 revision 미게시 | FAIL |
| 이번 요청과 결속된 pass가 실패하거나, 완전한 recall 표본의 중앙값이 기준 초과 | FAIL |
| 이전 시도·중복 일치·이미 게시된 바이트·pass 동결 전의 게시·terminal 결과 없이 대기 종료 | BLOCKED |
| 이번 요청의 증거가 완결됐고 거절 건수만 변하거나 읽히지 않음 | 나머지 기준에 따라 PASS/FAIL. 거절 건수 상태는 보조 기록 |
| 회전·불안정한 복사·누락이나 절단·`dropped`·미정산 pass | BLOCKED |
| 같은 turn의 후속 편집이나 다른 세션의 동시 편집 뒤 수집 바이트가 nonce를 담은 Edit hook의 revision과 다름 | BLOCKED. 증거를 닫고 새 nonce로 다시 측정 |
| 첫 게시의 source 관측 구간이 GC되어 그 세대에서 revision을 독립 확인할 수 없음 | BLOCKED. 관측이 유지되는 동안 새 시도를 수집 |
| 이번 시도에 구버전 hook/worker가 참여하거나 실행 bundle·writer 출처를 입증할 수 없음 | BLOCKED |

손실이나 출처 불명으로 결론이 달라질 수 있으면 `BLOCKED`가 우선한다. `FAIL`에는 이번 시도에 귀속된 기대 위반 증거가 필요하다.

## CGC 영향

CodeGraphContext에서 worktree의 caller/importer와 파일별 이벤트·카운터 참조를 조회한다. 문자열 안에 있는 원격 Python reader, 실행 argv, 운영 문서의 사용처는 파일 검색으로 대조한다.

| 계약 | writer 및 전달 | reader와 영향 |
|---|---|---|
| `events.refused.json` | `diagnostics.event_log.emit → _write → _count_refusal`. 호출 사유는 잠금 안전 검사, 잠금 열기 실패, stat 실패, 비정규 로그 파일, hard cap, 공유 잠금 경합, 로그 안전 검사, 로그 열기 실패, short write, 쓰기 실패다. 출시 1.x와 같은 설치 안에서 경로와 기존 필드를 공유한다. | `event_log.inspect`를 호출하는 단일 설치 `skills/logs/scripts/logs.py`의 `main/_header`는 가장 최근 사유와 마지막 비경합 사유를 표시한다. `_target_status`와 통합 요약은 파일 상태·크기와 이벤트 행을 읽는다. 시험 호출은 진단의 `test_diagnostic_records.py`와 `test_event_refusal_counter.py`에 있다. 버전별 쓰기·읽기 계약은 [진단 README](../../memvane/diagnostics/README.md#거절-카운터-호환성)를 따른다. |
| Q1의 카운터 사용 | `release_smoke_aged.py` 원격 코드의 `refused_count`를 `aged_run_label`의 pin과 `aged_collect/read_rows`가 호출한다. | `log_span`은 합계 차이를 gap으로 남기며 `release_smoke.aged_edit_check`는 불완전한 증거로 기록한다. `aged_reference`는 별도 실패 근거가 없을 때 이 gap으로 `BLOCKED`를 보고하고, 실패 근거가 있으면 `FAIL`에 보류 사유를 함께 남긴다. `verdict`에는 참고값으로 나타난다. 운영자는 release의 독립 Q1 절차대로 합계 변화에 보류한다. 사유를 허용 목록으로 검사하는 reader는 없다. |
| hook 증거 | Claude/Codex index hook 및 Hermes `core_bridge.post_tool_call` → `host_response._serve_selected_once/_serve_worktree` → `_request_selected_sync/_request_worktree_sync`. `_edit_targets`·편집 성공·route 재검증과 진단 emitter를 사용한다. | worker 증거 파일 loader와 smoke collector. provider recovery와 외부 편집 `wiki.intake.external_edits.notify/drain`은 현재 wake를 유지한다. `host/edit_recall.py`의 request id는 별도 편집 recall 용도다. |
| wake와 child | `runtime.api.request → runtime_work.request → WakeQueue.offer/_upsert` → `runtime_work.drain`/resident dispatch → `app/runtime_dispatch.run/_run_target` → `entry/run.py wake` → `sync.api.run`. | 실행 bundle이 이해하는 경우에 child 인자·결과를 확장한다. drain의 병합·overflow·retry·drop, dispatcher의 실패·child 정리 분기와 기존 queue reader를 확인한다. |
| 원문 관측 및 게시 | `product_sync_worker._run_sync/_run_measured_sync/_run_schema3` → main·linked `_publish_schema3_view` → `_publish_changed_view/_fill_unchanged_view/_schema3_rows_vector_publish` → `_publish_generation`. `store.application.view_sync.put_source_fingerprints`, `ViewStore.publish_generation`, `view_rows._rows_publish`로 관측·head를 검증한다. `wiki_discovery._raw_snapshot`은 discovery cursor용이다. | `runtime_dispatch._event`, `diagnostics.event_summary.lines`, `slo.sync_runs/_sync/_contention/_owner/_publish_delays/_deferral_waits/_linked`, `event_queries`, `ui.read_adapters.install_digest`, `ui.wake_details.wake_deferral_detail`, `release_smoke`의 Q1/Q2 sync 판정·상태 출력. 기존 pass/게시 집계에는 호환 요약만 센다. 요청별 증거는 collector가 `proofKind`로 고른다. |
| 증거 파일 및 smoke 산출물 | hook capture, sync의 시작·게시 writer, dispatcher 정산 writer. `aged_run_label/aged_collect/write_aged`가 시도 기록·수집본·`aged.json`을 쓴다. | worker recover/expiry, install cleanup의 `project_cleanup_files.py` 소유권·allowlist, collector, `aged_edit_check/aged_reference/verdict`, release gate 템플릿과 운영 절차. |

## 시험 계획과 결정 항목

| 시험 | 확인할 결과 |
|---|---|
| 실제 hook → 기존 wake → child와 store CAS → 고정 view 및 로그 → collector → 디스크의 `aged.json` → verdict | 3회 고유 편집이 정확히 연결되고 시간 값을 같게 하거나 뒤집어도 판정 동일. 구버전 baseline은 분리. |
| 한 번만 들어가는 nonce를 요청하고 모델이 고른 anchor 길이와 공백을 바꿔 Edit 수행 | 치환 해시가 달라도 nonce와 각 시도의 실제 revision이 맞으면 `PASS`. nonce 누락·중복이나 다른 바이트 관측은 그 시도를 종료하고, 새 nonce에서 다시 판정할 수 있음을 확인. |
| 최신·과거 wake 경쟁, 병합·retry·overflow·handoff, 동일 경로의 다른 revision, 동일 bytes 중복, main/linked | 스캔 이전에 동결한 일치 request/view만 귀속. 과거 시도·세대·잘못된 view의 행은 채택하지 않음. |
| prepare 중단, CAS 직후 중단, lexical 뒤 deferred, vector 후속 게시, 정산 전 child/dispatcher 중단 | 미게시 증거를 만들지 않음. 첫 게시 증거의 유지와 불완전 시도 보류를 확인. |
| 별도 프로세스의 공유 잠금 획득 거절, counter lock 거절, 회전·파일 교체·short write, 관측 경계 뒤 append | 관측 손실과 필수 행·정산 누락은 보류. 증거가 완결되면 카운터 차이만으로 판정을 바꾸지 않음. |
| 출시 태그와 후보가 같은 state를 쓰는 조합 | 출시 reader는 기존 합계와 요약을 처리. 구버전이 시도에 참여하면 자동 보류. Python 양쪽 focused와 담당자가 실행하는 설치 smoke로 확인. |

| 결정 항목 | 기본 제안 | 다른 선택과 영향 |
|---|---|---|
| 요청·pass 증거 저장 | install별 디렉터리에 요청당 JSON 파일 하나. 원자적 교체로 pass 시작과 정산을 보존하고 install cleanup allowlist에 증거 디렉터리를 추가 | append-only JSONL은 쓰기 경로가 단순하지만 재시도 중복 제거, 잠금, 회전 및 활성 요청 보존이 필요 |
| 보존 한도 | install당 완료 요청 512개 또는 7일 중 먼저 닿는 한도 적용. 활성 요청·참조 증거는 정산과 수집을 우선하고 상한 때문에 더 받을 수 없으면 관측 불가 기록 | 더 짧거나 작은 한도는 디스크 사용을 줄이고 지연 수집을 더 자주 `BLOCKED`로 만듦. 확정값은 실제 smoke의 최대 수집 지연과 요청량을 보고 정함 |
| 최초 지원 host | aged Claude Edit fixture 한정 | Codex·Hermes 동시 지원은 host마다 성공한 tool 변경과 실행 bundle을 증명해야 함. Bash·다중 checkout 편집은 변경 귀속 계약도 필요 |

수동 판정과 자동 판정을 병행해 상태표를 검증한 뒤 출시 게이트 편입 여부를 결정한다.
