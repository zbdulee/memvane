# 1.1.19 첫 색인 대기 시간 설계

범위는 ROADMAP 「첫 색인의 대기 시간」이다. 기준 코드는 `8d444069`다. 이 문서는 구현 전 설계이며 제품 코드는 바꾸지 않았다. 소유자 결정이 필요한 항목은 「소유자 결정」에 모았다.

## 현재 동작

| 항목 | 사실 |
|---|---|
| 순서 | `runtime_wake_policy.next_row`가 (종류 등급, 기한, id)로 고른다. `laya-sync`와 `laya-compile`은 같은 등급이다. |
| 회차 | `_publish_changed_view`가 `SCHEMA3_MAX_INGEST`(64장)에서 멈춘다. `_run_cold_build`도 같은 상한을 쓴다. |
| 재시도 | `deferred:pending:schema3_progress_ingest`는 30초 뒤 기한이 되고 실패로 세지 않는다. 그 밖의 미완료는 `attempts`를 1 올리고 5·10·20…300초로 미룬다. 144회에서 `retry_cap`으로 지운다. |
| 양보 | `_initial_build_waiting`은 `record['progress']`를 읽는다. `build_record.read_v1`은 `schema`·`epoch`·`phase`·`identity`·`reason`·`updatedNs`만 허용하므로 이 조건은 제품에서 참이 되지 않는다. 시험은 `build_lookup`을 가짜 레코드로 바꿔 통과한다. ROADMAP과 `docs/runtime-resource-coordination.md`는 이 양보를 동작하는 것으로 적고 있다. |
| 진단 | `_diagnostic_route`는 `select_route(action='update')`만 쓴다. 선택 전 설치는 `legacy`라 진단이 남지 않는다. `diagnostic_consent`와 `memvane:logs`의 state root 해석은 `preview` 경로를 받아들인다. |

## 측정

합성 프로젝트, 임시 HOME, 개발용 macOS 호스트 1대, 구성마다 1회 실행이다. 카드 본문은 약 1.2 KB다. 시간은 회차 wall이고 RSS는 회차 뒤 최대치다.

| 구성 | 회차 | 회차 시간 | prepare | 최대 RSS |
|---|---|---|---|---|
| 751장, 상한 64 | 12 | 1.2~1.7초 | 0.18~0.39초 | 321 MiB(한 프로세스 누적) |
| 751장, 장수 상한 없음 | 1 | 11.4초 | 0.50초 | 309 MiB |
| 3,000장, 장수 상한 없음 | 2(1,821 + 1,179) | 32.2초, 23.9초 | 1.9초, 2.2초 | 1,021 MiB(한 프로세스 누적) |
| 751장, 장수 상한 없음, 아래 메모리 수정 적용 | 1 | 10.4초 | 0.43초 | 61 MiB |
| 3,000장, 장수 상한 없음, 아래 메모리 수정 적용 | 2(1,953 + 1,047) | 32.1초, 19.3초 | 1.7초, 1.9초 | 98 MiB |

- 상한 64에서 751장은 재대기가 11번이고, 30초씩 최소 5분 30초를 쉰다.
- 카드 1장마다 약 0.34 MiB가 회수되지 않는다. `tracemalloc`이 가리킨 곳은 `checkout_view._cache_filesystem`이다. 이 함수는 호출마다 `ctypes.Structure` 하위 클래스를 새로 정의한다. 카드 100장에 클래스 3,500개가 남는다. 클래스를 모듈에서 한 번만 정의한 스크래치 패치로 증가가 사라진다.
- 회차는 wake마다 새 프로세스라 제품에서는 회차가 끝나면 메모리가 돌아온다. 지금은 64장 상한이 증가를 약 22 MiB로 묶는다. 상한만 빼면 한 회차가 약 660 MiB까지 커진다.
- `build_lookup` 1회는 포인터가 있으면 104 µs, 없으면 36 µs다.

## 설계

### 1. 첫 색인 행의 판정

- `install.api`에 `initial_build_waiting(target) -> bool`을 둔다. `build_lookup(target)`의 레코드가 v1이고 phase가 `registered` 또는 `building`이면 참이다. 예외는 모두 거짓이다.
- 큐 행에는 표시를 남기지 않는다. 포인터와 `build.json`을 고를 때마다 다시 읽으므로 낡은 표시가 생기지 않는다. `ready`가 기록되면 다음 선택부터 우선순위가 없다.
- 판정은 hook 밖 worker의 `drain`에서만 돈다. 기한이 된 `laya-sync` 행마다 1회이고, 큐 상한 255행에서 약 27 ms다. hook·`_wake`·timer·`offer`는 판정하지 않는다.
- `runtime`은 `install`을 import할 수 없으므로 `on_drop`과 같은 길로 callback을 넘긴다: `app/entry_commands.py` → `runtime.api.runtime_main(initial_build=)` → `runtime_work.main` → `_drain_and_rewake`·`_handoff_worker` → `drain`. callback이 없으면 모든 행이 일반 순서다.
- 포인터를 읽지 못하면 일반 순서와 30초 재시도로 돈다. 작업은 유실되지 않는다.

### 2. 순서

- `next_row(due, first=frozenset())`의 키는 (`id in first`이면 0, 아니면 1), 종류 등급, 기한, id다. 인자 하나로 부르는 호출은 결과가 같다.
- `first`는 판정이 참이고 `attempts < INITIAL_BUILD_FAILURE_CAP`인 행이다.
- 첫 색인이 여러 개면 기한이 이른 것부터다. 회차 직후 기한이 현재 시각이 되므로 서로 한 회차씩 번갈아 돈다.
- `learning`·`global-selector`·`auto` 행은 첫 색인과 compile 뒤에 온다.
- 선택은 자식 프로세스가 끝난 뒤에만 일어난다. 실행 중인 compile과 sync는 중단하지 않는다.
- drain의 60초·8회 한도는 그대로다. 한도에 닿으면 `_drain_and_rewake`가 바로 다음 worker를 띄우고, 그 worker도 같은 순서로 고른다.

### 3. 회차 예산

- `_run_cold_build`가 `_publish_schema3_view`·`_publish_changed_view`에 `cold_build=True`를 넘긴다. 이때 장수 상한은 `len(cards.paths)`다. 선택된 설치는 새 브랜치나 연결 worktree의 cold view를 포함해 64장 상한을 유지한다. compile intent 소비의 64건 상한도 그대로다.
- 첫 색인의 넣기 시간은 스캔이 끝난 때부터 30초(`SCHEMA3_PASS_SECONDS - SCHEMA3_PUBLISH_RESERVE`)다. 스캔이 느려도 회차마다 최소 1장을 넣는다.
- 넣기가 끝나면 prepare·publish에 새로 45초를 준다. 현재는 64장을 넣는 데 약 1초만 쓰므로 prepare에 약 44초가 남는다. 예비 15초를 그대로 쓰면 이 여유가 줄어든다. prepare는 회원 1명당 약 0.72 ms이고, `MAX_MEMBERS` 20,000장이면 약 14.4초로 추정한다(선형 외삽, 미측정).
- 회차의 상한은 스캔(기존 45초 기한) + 넣기 30초 + prepare·publish 45초다. 기한을 넘긴 마지막 카드 1장이 더해질 수 있다.
- 메모리는 `MAX_WIKI_BYTES` 64 MiB, 카드 1장 4 MiB, 회원 20,000장이 묶는다. 카드 본문은 지금도 회차마다 전부 읽으므로 장수 상한과 무관하다.
- `checkout_view._cache_filesystem`의 `DarwinStatFS`를 모듈 수준에서 한 번만 정의한다. 장수 상한을 빼기 전에 들어가야 하는 선행 커밋이다. 반환값과 비-darwin 경로는 같다.

### 4. 재대기와 실패 수

- `settle(..., initial=False)`에 판정 결과를 넘긴다. `initial`이고 `deferred:pending:schema3_progress_ingest`면 `due=now`, `count=0`, `reset=True`를 돌려준다. `_settle_row`는 `reset`이면 `attempts`를 0으로 쓴다. 새 진행 코드는 만들지 않는다.
- 이 결과는 prepare가 끝난 회차만 낸다. 다음 회차가 그 카드들을 이어받으므로 즉시 재대기는 카드 수로 유한하다.
- 실패 수는 기존 `attempts` 열이다. `INITIAL_BUILD_FAILURE_CAP = 3`을 제안한다. 세 번째 실패 뒤 일반 순서로 돌아간다. 기존 지연(5·10·20…300초)과 144회 삭제는 그대로다.
- 상한 뒤에도 진척이 있으면 `attempts`가 0이 되고 우선순위가 돌아온다.
- `owner_busy`는 기존대로 센다. 프로젝트 폴더 부재와 `target_preparing`은 기존대로 세지 않는다.
- `drain` 시작 때의 `running` → `pending` 복구는 `attempts`를 바꾸지 않는다.

### 5. 상태 안내

`index-build-status` 결과에 `wake`를 더한다. 기존 필드는 그대로다.

| 필드 | 값 |
|---|---|
| `state` | `running`, `waiting`, `none`(행이 없음), `unknown`(큐를 읽지 못함) |
| `attempts` | 연속 실패 수 |
| `first` | 다른 프로젝트보다 먼저 고르는 상태인지 |
| `retryInSeconds` | 기한까지 남은 시간, 기한이 지났으면 0 |
| `ahead` | `{running: 종류 또는 null, waiting: {종류: 수}}`. 프로젝트 이름과 경로는 싣지 않는다 |

- `ahead.waiting`은 `drain`과 같은 정렬 키로 이 행보다 먼저 뽑힐 기한 도달 행을 센다. 계산은 `runtime_wake_policy`의 순수 함수다.
- 읽기는 기존 `wake_cancel_status`의 읽기 전용 연결을 쓴다. `initial` 키워드를 받을 때만 `ahead`를 더하므로 `build-wake-status` 출력은 같다.
- 용량 초과 보관 행은 `waiting`이고, 큐의 모든 행이 앞에 있는 것으로 센다.
- phase가 `ready`가 아닌데 `none`이면 setup skill이 `index-build-rescan`을 안내한다.
- worker가 강제 종료되면 다음 worker가 뜰 때까지 `running`이 남는다. 상태 조회는 worker 잠금을 건드리지 않으므로 이 차이를 알 수 없다. skill 안내에 처리한 수가 함께 멈춰 있으면 다시 조회하라고 적는다.
- setup skill 4단계는 대기·실행, 앞선 작업의 종류와 수, 처리한 카드 수를 알리고, 실행 중인 compile은 끝까지 기다린다고 설명한다.

### 6. 실패 진단

- `_diagnostic_route`는 `update` 경로가 `legacy`일 때만 `select_route(project, action='recall')`을 한 번 더 부르고, state가 `preview`인 경우만 쓴다. 설치 ID·journal 경로·state root 대조는 두 경로에 똑같이 적용한다.
- 동의 판정, 4 KB stderr 보관, 진단 ID 발급, `memvane:logs` 조회는 기존 코드가 그대로 맡는다. 이벤트에는 `trace_unavailable`과 `diagnostic_id`만 남는다.
- 동의가 꺼져 있으면 진단을 만들지 않는다. 진단 실패는 wake 결과를 바꾸지 않는다.

## 상태표

모든 칸에서 유료 호출은 0이다. 첫 색인은 lexical만 만들고 provider와 생성 CLI를 부르지 않는다. 시험 이름은 구현 때 추가할 이름이고, (기존)은 이미 있는 시험이다.

### 판정

| 칸 | 포인터·레코드 | 순서 | 결과 | 시험 |
|---|---|---|---|---|
| P1 | 포인터 없음 | 일반 | 기존 sync | `test_predicate_absent_pointer_is_ordinary` |
| P2 | 포인터 손상, 레코드와 불일치 | 일반 | 자식이 같은 오류로 실패 → 실패로 세고 144회에서 삭제 | `test_predicate_unreadable_pointer_is_ordinary` |
| P3 | `registered` | 우선 | 생성 | `test_registered_build_runs_before_an_earlier_compile` |
| P4 | `building`, head 없음 | 우선 | 재개 | `test_building_build_runs_again_after_a_partial_pass` |
| P5 | `building`, head 있음(rescan, finalize의 재빌드) | 우선 | 재개 후 `ready` | `test_rescan_of_a_published_build_is_first_until_ready` |
| P6 | `ready`, 선택 전 | 일반 | `unchanged`로 ACK | `test_ready_build_is_ordinary` |
| P7 | 선택된 설치 | 일반 | 기존 sync, 64장 상한 | `test_selected_cold_view_keeps_the_ingest_cap` |
| P8 | restore로 포인터가 치워짐 | 일반 | 기존 처리 | `test_retired_pointer_is_ordinary` |
| P9 | 프로젝트 폴더 없음 | 우선, 부재 간격만큼 지연 | 24시간·3회 관측 뒤 `target_missing` 삭제 | `test_missing_project_backs_off_and_lets_others_run` |
| P10 | callback 없음 또는 예외 | 일반 | 보류 없음 | `test_failing_predicate_never_stops_the_drain` |

### 회차 결과

| 칸 | 결과 | `attempts` | 다음 기한 | 시험 |
|---|---|---|---|---|
| R1 | 카드가 남고 진척 있음, 실패 수 < 3 | 0 | 즉시, 우선 | `test_partial_pass_is_due_at_once_and_picked_again` |
| R2 | 카드가 남고 진척 있음, 실패 수 ≥ 3 | 0 | 즉시, 우선 복귀 | `test_progress_after_the_cap_restores_priority` |
| R3 | 자식 실패, 누적 1·2 | +1 | 5·10초 뒤, 우선 | `test_failure_backs_off_and_others_run_meanwhile` |
| R4 | 자식 실패, 누적 3 이상 | +1 | 기존 지연, 일반 순서 | `test_failure_cap_returns_to_ordinary_order` |
| R5 | 누적 144 | 삭제 | 없음, 상태는 `none` | `test_status_none_after_retry_cap` |
| R6 | `owner_busy`, 자원 부족 | +1 | 기존 지연 | `test_owner_busy_counts_toward_the_cap` |
| R7 | 다른 호스트만 처리 가능 | 유지 | 300초 뒤 재확인, 그동안 후보에서 빠짐 | `test_other_host_row_does_not_hold_the_queue` |
| R8 | 완료 | 행 삭제 | 새 revision이 있으면 일반 순서로 1회 | `test_completion_ends_priority` |
| R9 | 회차 중 새 요청 | R1~R6과 같음 | 행은 하나, revision만 증가 | `test_request_during_a_pass_keeps_one_row` |
| R10 | 스캔이 30초를 넘음 | 0 | 최소 1장을 넣고 R1 | `test_slow_scan_still_ingests` |
| R11 | prepare가 45초를 넘음 | +1 | R3 → R4 → R5 | `test_prepare_deadline_counts_as_failure` |
| R12 | 선택된 sync의 진척 | 유지 | 30초 뒤(기존) | `test_runtime_wake_policy`(기존) |

### 중단과 업그레이드

| 칸 | 중단 지점·입력 | 다음 회차 | 시험 |
|---|---|---|---|
| I1 | blob 저장 뒤, prepare 앞 | 재개. 같은 카드를 다시 확인하고 같은 blob을 쓴다 | `test_stop_before_prepare_reingests_without_new_blobs` |
| I2 | prepare 뒤, `build.json` 기록 앞 | 재개. 넣은 카드는 다시 넣지 않는다 | `test_stop_before_phase_write_resumes_carry` |
| I3 | head 게시 뒤, `ready` 기록 앞 | 새 세대 없이 `ready` | `test_a_build_with_an_existing_lexical_head_resumes_to_ready`(기존) |
| I4 | `ready` 기록 뒤, wake 정산 앞 | 일반 순서로 `unchanged` ACK | `test_stop_before_ack_ends_with_one_unchanged_pass` |
| I5 | worker가 죽어 `running` 행이 남음 | `pending`으로 복구, `attempts` 유지 | `test_dead_worker_row_keeps_its_failure_count` |
| I6 | 진단 저장 실패 | wake 정산은 같음, 이벤트에 진단 ID 없음 | `test_diagnostic_failure_leaves_the_wake_unchanged` |
| U1 | v1.1.18 행, `attempts` 0, 기한 30초 뒤 | 기한에 우선 선택 | `test_released_rows_are_read_as_they_are` |
| U2 | v1.1.18 행, `attempts` ≥ 3 | 일반 순서로 1회 실행, 진척이 있으면 R2 | `test_released_rows_are_read_as_they_are` |
| U3 | v1.1.18이 남긴 `building` 레코드와 준비된 세대 | 재개 | `test_released_partial_build_resumes` |
| U4 | 재부팅으로 `st_dev`가 바뀜 | 판정은 포인터와 레코드의 필드만 대조하므로 같음 | `test_predicate_ignores_device_numbers` |
| U5 | 같은 초에 쓴 같은 바이트의 행 | 행 id와 revision으로만 구분하므로 같음 | R9와 같은 시험 |

`git diff --stat v1.1.18 HEAD`는 `.memvane/settings.json`과 `docs/ROADMAP.md`만 보인다. 따라서 v1.1.18의 writer는 기준 코드의 writer와 같다. U1~U3의 시험 입력은 기준 코드의 `WakeQueue`·`settle`·cold build가 쓴다.

같은 입력으로 끝없이 보류되는 칸은 없다. 반복 실패는 144회, 폴더 부재는 24시간에서 끝난다. R7은 기존 계약대로 새 호스트를 기다리며 다른 행을 막지 않는다.

## 합격 기준과 시험

| ROADMAP 합격 | 시험 |
|---|---|
| 기한이 이른 다른 프로젝트의 compile보다 먼저, 카드가 남은 회차 직후에도 다시 | P3, R1을 실제 큐와 `drain`으로 이어서 확인 |
| 반복 실패는 상한 뒤 일반 순서, 다른 행 실행 | R3, R4 |
| 751장은 예산이 남은 회차를 64장에서 끝내지 않음 | `test_751_card_build_ignores_the_card_cap`: 회차마다 `ingested > 64` 또는 `pending == 0`. 시간은 단정하지 않는다 |
| 동의한 프로젝트에서 진단 ID로 오류를 읽음, 이벤트에 stderr 없음 | `test_unselected_build_failure_is_readable_by_id`, 동의가 꺼진 짝 시험 `test_unselected_build_without_consent_keeps_no_trace` |
| 메모리 | `test_filesystem_probe_defines_no_type_per_call`: 반복 호출 뒤 `ctypes.Structure` 하위 클래스 수가 늘지 않음 |

바뀌는 기존 시험:

- `memvane/sync/tests/integration/test_initial_build_priority.py`의 `test_build_status_reports_bounded_ingest_and_vector_progress`: 첫 색인이 `SCHEMA3_MAX_INGEST`를 쓰지 않으므로 넣기 시간을 줄여 2/3장 상태를 만든다.
- `memvane/install/tests/integration/test_initial_build.py`의 `test_phase_moves_registered_to_ready_and_status_only_reads_it`와 `test_rescan_moves_a_ready_unselected_build_back_to_building_with_one_wake`: 상태 전체를 비교하므로 `wake`를 더한다.
- `memvane/runtime/tests/unit/test_runtime_wake_policy.py`: 기존 단정은 유지하고 `first`·`initial` 경우를 더한다.
- 양보 코드를 지우면 `test_initial_build_priority.py`의 `Waiting` 클래스와 `test_initial_builds_never_probe_for_other_builds`, `test_schema3_vectors.py`의 양보 시험 2개를 지우고, `pull_first` 시험은 runtime으로 옮긴다. `pull_first`는 `test_lifecycle_restart_recovery.py`가 쓰므로 남긴다.

`test_schema3_sync_publish.py`와 `test_skip_freshness.py`에서 `SCHEMA3_MAX_INGEST`를 바꾸는 시험은 선택된 설치를 다루므로 바뀌지 않는다.

## 영속 기록의 writer와 reader

| 기록 | writer | reader | 변경 |
|---|---|---|---|
| `runtime-wakes.sqlite3`의 `wakes` | `runtime_work`의 `offer`·`_upsert`·`pull_first`·`_promote_overflow`·`_drop_retired`·`_leave_for_other_host`·`_settle_row`·`drain` | `drain`, `pending`, `snapshot_readonly`, `wake_cancel.status`, `resource_coordination`의 sync/compile 조회, `ui/runtime_adapters.py`, `project_cleanup_evidence.py`, `product_sync_worker._initial_build_waiting` | 열 추가 없음. `attempts`를 0으로 되돌리는 경우가 하나 늘어난다 |
| `build.json` | `create_v1`; `advance_v1`(cold build, rescan, `onboarding_activation`의 재빌드) | `lookup`, `read_v1`, `route_selection._preview_route`, `initial_build_status`, `onboarding_notice` | 없음. 판정 reader가 늘어난다 |
| `initial-builds/<sha>.json` | `register_project`, `retire_project_pointer`(`onboarding_restore`, `project_cleanup`) | `lookup` | 없음 |
| `runtime-wake-failures.json` | `_record_failure_detail` | `snapshot_readonly` | 없음 |
| 설치의 `events.jsonl`과 비공개 진단 | `runtime_dispatch._event`, `_record_build_progress`, `diagnostics.capture` | `memvane:logs`, `build_progress_events` | 선택 전 설치의 `wake.sync` 줄에 `diagnostic_id`가 붙을 수 있다 |

## CGC 영향

CodeGraphContext의 이 worktree 색인에서 호출부를 조회했다. `drain`·`settle`·`main`처럼 흔한 이름은 다른 정의와 섞이므로 `rg`로 대조했다. 첫 조회 한 건이 100행에서 잘려 빠진 기호는 나눠서 다시 조회했다.

| 기호 | 제품 호출부 | 시험 호출부 | 영향 |
|---|---|---|---|
| `next_row` | `drain` | `test_runtime_wake_policy`, `test_retired_wake_kinds` | 선택 인자 추가 |
| `settle` | `drain` | 정책·compile 진행·학습 wake 시험과 `support.py` | 선택 인자 추가, 기존 반환값 유지 |
| `_settle_row` | `drain` | 없음 | `reset` 처리 |
| `drain` | `_drain_and_rewake` | runtime·learning 시험 다수 | 선택 인자 추가 |
| `_drain_and_rewake`, `_handoff_worker` | `main`, `_handoff_worker` | 없음 | 인자 전달 |
| `runtime_main` | `app/entry_commands.py`, `ui/runtime_adapters.py`, `install/project_cleanup_evidence.py` | 6개 모듈 | 선택 인자 추가 |
| `wake_cancel_status` | `install/runtime_wake_cancel.py` → `install.api.wake_status` | `test_build_wake_status` | 선택 인자 추가 |
| `_publish_schema3_view` | `_publish_schema3`, `_run_cold_build` | `test_initial_build_priority`(patch) | 키워드 추가 |
| `_publish_changed_view` | `_publish_schema3_view` | 없음 | 키워드 추가 |
| `ingest_members` | `_publish_changed_view` | 없음 | 서명 유지 |
| `_run_cold_build` | `product_sync_worker.run` | 없음 | 첫 색인 예산 |
| `_cache_filesystem` | `checkout_view` 안 2곳 | `test_checkout_view`, `test_checkout_cache` | 서명·반환값 유지 |
| `_diagnostic_route` | `_diagnostic_fields` | 없음 | `preview` 경로 추가 |
| `initial_build_status` | `app/setup_entry.py`, `onboarding_workflow.index_origin_status` | `test_initial_build`, `test_initial_build_priority` | `wake` 필드 추가 |

`index-origin-status`도 `initial_build_status`를 포함하므로 같은 `wake`를 보인다.

함께 고칠 문서: `memvane/{runtime,sync,app,install}/README.md`, `docs/runtime-resource-coordination.md`, `skills/setup/SKILL.md`.

## 구현 순서

1. `_cache_filesystem`의 클래스 정의 이동과 개수 시험.
2. 판정·순서·재대기·실패 상한.
3. 첫 색인 회차 예산.
4. 상태와 setup skill.
5. 선택 전 설치의 진단.
6. 양보 코드 정리(결정에 따름)와 문서.

## 소유자 결정

| 번호 | 결정할 것 | 추천 |
|---|---|---|
| D1 | 연속 실패 상한 | 3. 실패 사이 지연이 5·10초라 일시 오류를 넘기고, 다른 작업은 그 사이에도 돈다 |
| D2 | 동작하지 않는 양보 코드 | 삭제. 실행 중인 sync의 벡터 채우기 구간(`SCHEMA3_VECTOR_SECONDS`, 240초)만큼 첫 색인이 기다릴 수 있지만, 실행 중인 compile을 기다리는 것과 같은 계약이다. 살리려면 새 판정 함수를 조건으로 쓰면 된다. 결정 전에는 그대로 둔다 |
| D3 | `index-build-status`의 새 `wake` 필드와 의미 | 위 표대로 추가 |
| D4 | 첫 색인 회차의 시간: 스캔 뒤 넣기 30초, prepare·publish 45초 | 채택. 45초 예산을 전체로 묶으면 큰 위키에서 prepare 여유가 지금보다 줄어든다 |
| D5 | rescan과 finalize의 재빌드(P5)도 우선할지 | 우선. ROADMAP 문구는 게시된 색인이 없는 설치지만, 선택 전에는 recall이 비어 있고 `ready`에서 끝난다 |
| D6 | `_cache_filesystem` 수정을 이 항목에 넣을지 | 포함. ROADMAP 범위 문구에는 없지만 장수 상한 제거의 선행 조건이다 |

## 미확인과 한계

- 측정은 호스트 1대에서 구성마다 1회다. 큰 카드, 느린 디스크, 다른 OS, 시스템 Python 3.9의 메모리는 재지 않았다.
- 20,000장의 prepare 시간은 외삽값이다.
- `target_child_failed` 외의 `wake.drop`·`target_preparing_stalled` 이벤트는 선택 전 설치에서 `update` 경로로 찾으므로 설치 로그에 남지 않을 수 있다. 이 항목의 범위에 넣지 않았다.
- `SYNC_SECONDS`는 86,400초다. 응답하지 않는 첫 색인 자식은 그동안 큐를 막는다. 기존 동작이며 이 설계는 바꾸지 않는다.
