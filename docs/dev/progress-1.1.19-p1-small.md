# Store 상한과 소급 검수 집계

Store의 세대별 적격 카드 목록은 기존 조회 경로에서 읽는다. 호출처가 없는 별도 적격 카드 카운터는 두지 않는다.

소급 검수 계획은 프로젝트 루트와 선택 경로의 `skipPaths`로 원문을 확인한다. 제외 원문이 있는 카드는 `card_ineligible`로 집계한다. 게시한 계획은 입력이 바뀌어도 다시 만들지 않는다. 제외 카드에 계획 항목, 검수 행, 재생성 작업을 만들지 않으므로 다음 회차에도 계획에서 발생하는 유료 호출은 0건이다.

## 소급 검수 계획과 Git 정책 조회

| 계획 상태 | Git 정책 조회 성공 | 이번 회차 조회 실패 | 계속 조회 실패 |
|---|---|---|---|
| 첫 계획 | 전체 대상을 확인해 한 번 게시한다. 원문 I/O 재확인이 필요하면 준비 상태를 저장한다. | 원장과 큐를 유지한다. 다음 자연 회차에서 조회한다. | 자연 회차에서만 다시 조회하며 자체 wake를 만들지 않는다. |
| 이미 게시 | 검수 회차의 정책 관측으로 같은 계획의 미소비 검수 항목과 열린 검수 행을 재개한다. 미소비 재생성 항목은 원문 추출을 큐에 넣기 전에 정책을 다시 확인한다. 허용 경로는 기존 호출 한도 안에서 검수하고, 저장한 통과 판정은 0회로 게시한다. 제외 경로는 기존 규칙으로 0회에 정산한다. | 계획 항목, 열린 검수 행과 저장 판정을 보존한다. 큐에 넣은 뒤 조회에 실패하면 생성한 검수 행을 보류한다. 이 회차의 추가 유료 호출은 0회다. | 자연 회차에서만 확인한다. 검수에서 자체 wake와 유료 호출은 0회다. |
| 준비 후 미게시 (`retry`, `rechecking`) | 기록한 한 번의 원문 I/O 재확인을 재개한다. 이미 시작한 재확인은 다시 시작하지 않고 `source_io`로 집계해 게시한다. | 준비 상태와 `planId`를 유지한다. 다음 자연 회차에서 조회한다. | 준비 상태를 유지하고 자체 wake를 만들지 않는다. |

계획 조회·준비·게시의 유료 호출은 모든 칸에서 0건이다. 게시 뒤의 기존 소비 단계만 계획 항목을 큐에 넣는다. `skipPaths`가 없거나 Git 프로젝트가 아니면 기존 정책으로 진행한다.

`retry` 저장 전에 중단되면 다음 자연 회차에서 목록을 만든다. `retry` 저장 뒤에는 같은 식별자로 재개한다. 목록·집계·게시 표지와 감사 행은 한 트랜잭션으로 기록한다. 게시 뒤 큐 삽입과 항목 정산은 같은 트랜잭션이다. 현재 writer와 v1.1.18 writer가 남긴 게시 표지는 같은 값으로 읽는다. 정책 조회 실패는 카드 이력, `st_dev`, 같은 초에 저장한 같은 바이트와 무관하게 미게시 상태를 유지한다. 조회가 가능하면 기존 카드와 원문 증명을 다시 적용한다.

| 검수 상태 | 정책을 읽을 수 없는 회차 | 정책을 다시 읽는 회차 |
|---|---|---|
| 게시한 항목을 큐에 넣기 전 | 회차 시작 때 조회가 실패하면 항목을 보존한다. 시작 뒤 실패하면 큐에 넣은 같은 항목의 검수 행을 보존한다. 유료 호출 0회. | 같은 항목을 현재 증명으로 대조해 소비하거나, 이미 만들어진 행을 재개한다. 적격 검수 행은 한 번 만든다. |
| 게시한 재생성 항목을 큐에 넣기 전 | 회차 시작 뒤 조회에 실패해도 재생성 계획 항목을 보존한다. 원문 추출 큐는 이 실패를 경로 제외로 종결하므로 이 시점에는 행을 만들지 않는다. 유료 호출 0회. | 같은 재생성 항목을 현재 증명으로 대조해 원문 추출 행에 한 번 연결한다. 연결 자체는 0회다. |
| 첫 검수·교체·소급 검수·자동 재검수·보정 행 | 아직 선점하지 않은 행은 보존한다. 선점 뒤 실패를 관측하면 선점 이전 상태로 반환한다. 유료 호출 0회. | 같은 행을 기존 자격과 예산으로 재개한다. 허용 경로의 정상 판정은 1회 호출하고 제외 경로는 0회에 닫는다. |
| 판정을 저장한 뒤 게시 전 | 판정과 대기 이미지를 보존한다. 추가 유료 호출 0회. | 같은 판정으로 게시를 재개한다. 추가 유료 호출 0회. |
| 누락 검수 복구 전 | 검수 행을 만들거나 1회성 복구 표지를 쓰지 않는다. 유료 호출 0회. | 기존 생애와 입력 증명으로 행을 복구한다. 복구 자체는 0회다. |
| 열린 검수를 기다리는 대체 정리 | 해당 대체 정리 기록을 유지하고 compile의 유휴 판정과 작업량에서 제외한다. 제공자 한도 조회의 유무와 관계없이 이 기록의 wake와 유료 호출은 0회다. 기다리는 검수가 없는 대체 정리는 처리한다. | 같은 검수 행이 통과하면 대체 정리를 한 번 완료한다. 대체 정리 자체의 유료 호출은 0회다. |

v1.1.18과 현재 writer가 만든 열린 행과 영수증에 같은 규칙을 적용한다. Git 정책 보류는 `st_dev`와 같은 초의 동일한 카드 바이트를 판정 근거로 쓰지 않는다. 읽기가 복구되면 생성·갱신·삭제·병합·보존 정리 이후의 기존 카드 증명과 원문 대조가 자격을 판정한다.

## CGC 영향

- 제품과 시험에서 적격 카드 카운터의 호출은 0곳이다. 기존 FTS 델타 시험은 충돌 시 롤백, corpus 조회 횟수, 종료 전후 FTS와 seal의 원자성을 검증한다. 검색과 세대 롤백 시험도 각각 벡터 예산과 세대·원문·벡터 복원을 검증한다.
- 제품의 `wiki_verify_worker.run` 한 곳이 `prepare_plan`을 호출하고, `prepare_plan` 한 곳이 `_inventory`를 호출한다. `prepare_plan`은 미게시 목록과 미소비 재생성 항목의 정책을 확인한다. 조회를 보류하면 `None`을 돌려주므로 worker는 claim을 잡지 않는다. 일반 검수 직전에 정책을 읽을 수 없게 되면 `process_row`의 실행 전 검사 또는 `_publish_sources_excluded`의 게시 전 검사에서 배치를 멈춘다. `_skip_paths_of`는 `reload_payloads`에서도 쓴다.
- `selected_execution._idle_locked`와 `_quota_work`, `product_sync_worker._has_open_wiki_work`와 `_has_resumable_publish_held`는 정책을 읽을 수 없는 검수를 wake 후보에서 뺀다. `has_runnable_deferred_reviews`는 대기 중인 계획과 검수 행에 같은 규칙을 적용한다. `supersession.pending_work`의 제품 호출처는 `_idle_locked`의 일반·제공자 한도 경로와 `_backlog`다. 세 곳 모두 열린 검수 행의 대상 경로와 대체 정리 기록의 `written`을 대조한다. 제품 writer인 `supersession._record`와 기존 검수 원장의 행 형식은 그대로 사용한다.
- 시험은 `test_compile_loop_110.py`에서 `_inventory`를 직접 호출하고 `test_retroactive_recheck.py`에서 worker와 실행 가능 판정을 확인한다. 다른 실행 가능 판정 시험은 `test_automatic_recheck.py`, `test_verify_repair_regressions.py`, `test_sync_publish_held_wake.py`에 있다.
- 현재와 v1.1.18의 `prepare_plan`이 준비·재확인 표지를 쓰고, pipeline의 `publish_plan`이 게시 표지·집계·항목·감사 행을 쓴다. `prepare_plan`, `has_recheck_plan_work`, `public_plan`, `consume_plan_entry`가 표지를 읽는다. `pipeline_summary`는 `public_plan`과 `has_recheck_plan_work` 결과를 표시와 sync 판정에 전달한다.
- 현재와 v1.1.18의 `claim_verify_batch`, `record_verify_verdict`, `finish_verify_job`, `release_verify_claim`, `reload_reviews`는 검수 행·판정·복구 표지를 쓴다. 검수 worker가 행과 저장 판정을 읽고, compile의 원장 가용성 조회와 sync의 `pipeline_summary`가 대기 상태를 읽는다. 조회 실패로 선점을 반환하면 예산에 쓰는 선점 횟수도 돌려놓는다.
- 제품의 `view_accel_search.search`가 `vectorcache.api.score_sets`를 거쳐 `scan.score_sets`를 호출한다. 직접 시험 호출처는 `test_arena.py`다. 현재와 v1.1.18의 스캔과 store 검색이 `vectorCache`를 측정하고 host 이벤트 writer가 측정값을 쓴다. `diagnostics.slo`와 UI의 SLO 표시가 측정값을 읽는다. 커버리지를 모르는 마감에서는 앞선 시도의 값을 지운다.
- 제품의 `reader_dispatch.attempt`가 `_unsearched_fallback`을 호출하고 `selected_recall.serve_schema3_recall`이 `_search_trace`로 진단을 옮긴다. `dry_run._empty`와 `_dry_run_schema3`는 `_timings`에서 내부 진단 값을 뺀다. compile의 `_schema3_search`도 reader를 호출하며 계측을 전달하지 않는다. `test_semantic_deadline_110.py`는 폴백 직접 호출과 실제 이벤트를 확인한다.
- 현재와 v1.1.18의 `host_response._EventTrace`와 `_emit_trace`가 `diagnostics.event_log.emit`으로 `notes`를 쓴다. SLO(`diagnostics.slo`), 로그 스킬(`logs.py`), UI(`read_adapters._recall_item`, `overview_alerts`, `RecallPage`)가 기존 문자열 목록을 읽는다. 폴백 마감 note는 고정 사유 코드다.
