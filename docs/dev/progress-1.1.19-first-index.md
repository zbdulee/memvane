# 1.1.19 첫 색인 대기 시간 설계

범위는 ROADMAP 「첫 색인의 대기 시간」이다. 기준 코드는 `8d444069`다. 이 문서는 독립 리뷰와 확정된 결정을 반영한 설계와 구현 근거다. 「현재 동작」과 「측정」의 상한 64 행은 기준 코드의 값이다.

## 현재 동작(기준 코드)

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
- 첫 색인 행은 다른 프로젝트의 compile뿐 아니라 선택된 프로젝트의 `laya-sync`보다도 앞선다. 선택된 프로젝트는 직전 색인으로 recall을 제공하지만 첫 색인 전에는 recall이 비어 있기 때문이다.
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

- 진척은 남은 카드 수가 지금까지의 최저치보다 줄어든 회차다. 넣은 카드 수만으로는 진척으로 보지 않는다.
- `_run_cold_build`는 카드가 남은 결과에 `backlog`(남은 카드 수)를 싣는다. `_run_target`은 이미 `backlog`를 `DispatchFailure`에 옮긴다. `drain`은 첫 색인의 `deferred:pending:schema3_progress_ingest`도 `_observe_progress`에 넘기고, 그 값을 `settle(progress=)`로 전달한다. compile이 쓰는 최저치 기록(`PROGRESS_FILE`)을 그대로 쓰며 새 저장소는 없다.
- `settle(..., initial=False)`에 판정 결과를 넘긴다. `initial`이고 `progress == 0`(최저치를 낮춤)이면 `due=now`, `count=0`, `reset=True`다. `_settle_row`는 `reset`이면 `attempts`를 0으로 쓴다.
- `initial`인데 최저치를 낮추지 못했거나 `backlog`가 없으면 일반 실패처럼 세고 미룬다. 따라서 세 번 이어지면 일반 순서로 돌아가고 144회에서 지워진다. 최저치 파일을 쓰지 못한 회차도 센다.
- 최저치 기록에는 센 작업을 뜻하는 `of`가 있다. 값은 `first_` 또는 `rescan_`에 `viewId`를 붙인 고정 문자열이다. `viewId`는 저장소·worktree 등록과 브랜치의 digest라서 설치와 브랜치가 바뀌면 달라지고 커밋이나 카드 편집에는 그대로다. `rescan_`은 게시된 head가 있는 재빌드다. `of`가 다르면 옛 최저치를 쓰지 않는다. `_run_cold_build`의 결과는 이 값을 `backlogOf`로 싣고 디스패처가 `DispatchFailure.backlog_of`로 옮긴다. 새 저장소는 없고 기존 JSON에 필드 하나가 늘어난다.
- 첫 색인 행의 최저치 기록은 ACK와 삭제에서만 지운다. 중간의 실패가 기록을 지우면 다음 회차가 새 최저치로 인정되어 실패 수가 0으로 돌아가기 때문이다.
- 즉시 재대기는 남은 수가 줄어드는 동안만 이어지므로 처음 남은 카드 수로 유한하다.
- 실패 수는 기존 `attempts` 열이다. 상한은 `INITIAL_BUILD_FAILURE_CAP = 3`이다. 세 번째 실패 뒤 일반 순서로 돌아간다. 기존 지연(5·10·20…300초)과 144회 삭제는 그대로다.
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

- `ahead`와 `retryInSeconds`는 `drain`처럼 행을 `_own_view`에 통과시킨 뒤 계산한다. 다른 호스트에 남긴 행은 재확인 시각까지 기한이 되지 않는다.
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
- `drop_event`도 같은 경로 조회를 쓴다. 선택 전 설치의 `retry_cap` 삭제가 설치 로그에 `wake.drop`으로 남는다.

### 7. sync owner 경합

`owner.lock`은 사용자(UID)마다 하나다. 첫 색인 회차는 자식 프로세스가 도는 시간 대부분 이 잠금을 쥔다. 다른 wake(sync·compile·학습)는 worker lease 때문에 첫 색인과 동시에 돌지 않는다. 경합은 lease 밖의 프로세스에서만 생긴다.

측정(합성 카드 400장, 상한 64, 실제 `wake laya-sync` 자식을 쉬지 않고 이어 실행, 10 ms 간격 관측, 1회): 보유 구간은 1.5~3.9초, 회차 사이 빈 구간은 0.12~0.22초다.

| 호출부 | 실행 위치 | `owner_busy` 뒤 | 유료 작업 |
|---|---|---|---|
| `onboarding_activation.finalize_initial_build`, `activate_origin_selection` | setup | `owner_busy`로 거절, 쓴 것 없음. 사용자가 다시 실행 | 없음 |
| `onboarding_restore` | setup | 같음 | 없음 |
| `wiki_selected_laya._compile_proof` | compile wake | lease로 직렬이라 첫 색인과 겹치지 않음 | 없음 |
| 같은 함수 | 수동 `wiki-compile`의 시작 확인 | `ResourceDeferred`로 종료, 카드 없음 | 유료 판정 전이라 0 |
| 같은 함수 | 수동 `wiki-compile`의 게시 직전 `recheck` | `ResourceDeferred`로 종료, stdout 없음, 카드 없음 | **유실**. 끝난 중복 판정이 남지 않아 다시 실행하면 다시 호출한다 |
| 같은 함수 | UI 위키 휴지통·게시 용량 조회 | 다음 호출이 이어서 처리하거나 용량을 비워 표시 | 없음 |
| `wiki_compile_retrieval._schema3_search` | compile wake, 수동 `wiki-compile` | wake는 직렬. 수동은 유료 판정 전에 종료 | 0 |
| `selector_maintenance.request` | SessionStart·sync 뒤 | `deferred` 이벤트. 다음 SessionStart나 sync가 다시 요청 | 없음 |
| `selector_maintenance.due_request` | 학습 wake | lease로 직렬 | 없음 |
| `selector_maintenance._publish_running` | 분리된 maintenance 프로세스 | `publish_owner_busy`. 요청 행의 지연(60초부터 두 배씩, 최대 1시간) 뒤 다시 실행. 로컬 준비 단계를 다시 확인 | 없음(로컬 모델) |
| `selector_maintenance._record_request_result` | 같은 프로세스, `wait=True` 3초 | 요청 행을 미정산으로 두고 학습 wake가 다시 확인 | 없음 |
| `project_cleanup`, `state_cleanup` | resident 유지보수, setup | `busy`로 두고 다음 회차에 다시 시도 | 없음 |
| `dispatch_target` | worker | lease로 직렬. 실패로 세고 다시 시도 | 없음 |

유실 칸은 실제 `wiki_compile.main`과 `sync_owner`로 재현했다. 판정이 끝난 뒤 owner가 바쁘면 카드 없이 끝나고, 두 번째 실행에서 판정이 2회째 호출된 뒤 카드가 생긴다. 모델 호출은 가짜로 바꿨다. 이 칸은 선택된 sync가 owner를 쥐는 지금도 있다.

- 첫 색인 회차가 이미 돌고 있으면 수동 실행은 시작 확인에서 비용 없이 끝난다. 유실은 판정 중에 새 owner가 잡을 때만 생긴다.
- 장수 상한을 빼면 751장의 회차가 12번에서 1번으로 줄어 owner를 쥐는 총시간도 줄어든다. 총 노출이 준다는 판단은 751장 측정에서 나온 추정이다(「구현 뒤 비교」). 대신 큰 색인에서는 보유 구간이 수십 초로 이어진다.

회차 사이에 별도의 틈을 넣지 않는다. 한 번만 시도하는 호출의 성공 비율은 틈 g초, 회차 P초일 때 g/(P+g)다. P가 35초일 때 2초를 쉬어도 약 5%이고, 3,000장 색인은 회차마다 2초씩 늦어진다. 빈 구간을 보장하려면 대기자를 알리는 새 장치가 필요하다. setup skill은 큰 첫 색인 중에는 다른 프로젝트의 finalize·활성화가 `owner_busy`일 수 있고, 잠시 뒤 다시 하면 된다고 안내한다.

### 8. handoff 180초

- 새 요청이 바쁜 worker를 만나면 handoff 프로세스 하나가 worker lease를 최대 180초(`HANDOFF_SECONDS`) 기다린다. 목적은 새 번들이 옛 worker의 자리를 넘겨받는 것이다.
- `drain`은 자식을 시작하기 전에만 60초 한도를 본다. 첫 색인이 이어질 때 lease 보유 시간은 최대 60초 + 회차 상한 120초(스캔 45 + 넣기 30 + prepare·publish 45)로 180초와 같다. 자식 시작과 마지막 카드 시간이 더해지면 넘을 수 있다. 측정한 3,000장 회차는 32초 이하라 약 92초다.
- 대기가 끝나면 handoff 프로세스는 아무것도 바꾸지 않고 끝난다. wake 행은 이미 큐에 있고, 옛 worker가 끝날 때 다음 worker를 띄운다. 다음 요청은 새 handoff를 만든다. 유실은 없고 번들 교체가 한 drain만큼 늦어질 수 있다.
- 지금도 몇 분짜리 compile에서 같은 일이 생긴다. `HANDOFF_SECONDS`는 바꾸지 않는다.

## 상태표

모든 칸에서 유료 호출은 0이다. 첫 색인은 lexical만 만들고 provider와 생성 CLI를 부르지 않는다. (기존)은 기준 코드에 있던 시험이다.

### 판정

| 칸 | 포인터·레코드 | 순서 | 결과 | 시험 |
|---|---|---|---|---|
| P1 | 포인터 없음 | 일반 | 기존 sync | `test_predicate_follows_the_registered_phase` |
| P2 | 포인터 손상, 레코드와 불일치 | 일반 | 자식이 같은 오류로 실패 → 실패로 세고 144회에서 삭제 | `test_predicate_is_false_for_an_unreadable_or_retired_pointer` |
| P3 | `registered` | 우선 | 생성 | `test_registered_build_runs_before_an_earlier_compile` |
| P4 | `building`, head 없음 | 우선 | 재개 | `test_building_build_runs_again_after_a_partial_pass` |
| P5 | `building`, head 있음(rescan, finalize의 재빌드) | 우선 | 재개 후 `ready` | `test_rescan_of_a_published_build_is_first_until_ready` |
| P6 | `ready`, 선택 전 | 일반 | `unchanged`로 ACK | `test_predicate_follows_the_registered_phase` |
| P7 | 선택된 설치 | 일반 | 기존 sync, 64장 상한 | `test_selected_cold_view_keeps_the_ingest_cap` |
| P8 | restore로 포인터가 치워짐 | 일반 | 기존 처리 | `test_predicate_is_false_for_an_unreadable_or_retired_pointer` |
| P9 | 프로젝트 폴더 없음 | 우선, 부재 간격만큼 지연 | 24시간·3회 관측 뒤 `target_missing` 삭제 | `test_missing_project_backs_off_and_lets_others_run` |
| P10 | callback 없음 또는 예외 | 일반 | 보류 없음 | `test_failing_predicate_never_stops_the_drain` |
| P11 | 큐가 255행이라 wake가 `wake_overflow`로 감 | 자리가 날 때까지 후보가 아님 | 자리가 나면 기한이 지난 행으로 승격되고 우선. 상태는 `waiting` | `test_overflowed_build_is_first_once_promoted` |
| P12 | 보관도 1,024행으로 가득 참 | 행 없음 | 상태 `none`, rescan 안내 | `test_status_shows_the_wake_and_the_work_ahead_without_naming_projects`(행이 없는 큐) |
| P13 | 기한이 이른 선택된 프로젝트의 `laya-sync`가 있음 | 우선 | 첫 색인 먼저, 그다음 sync | `test_build_runs_before_a_selected_sync` |

### 회차 결과

| 칸 | 결과 | `attempts` | 다음 기한 | 시험 |
|---|---|---|---|---|
| R1 | 남은 수가 최저치보다 줄어듦, 실패 수 < 3 | 0 | 즉시, 우선 | `test_partial_pass_is_due_at_once_and_picked_again` |
| R2 | 남은 수가 최저치보다 줄어듦, 실패 수 ≥ 3 | 0 | 즉시, 우선 복귀 | `test_progress_after_the_cap_restores_priority` |
| R3 | 자식 실패, 누적 1·2 | +1 | 5·10초 뒤, 우선 | `test_failure_backs_off_and_others_run_meanwhile` |
| R4 | 자식 실패, 누적 3 이상 | +1 | 기존 지연, 일반 순서 | `test_failure_cap_returns_to_ordinary_order` |
| R5 | 누적 144 | 삭제 | 없음, 상태는 `none` | `test_laya_retry_cap_drops_instead_of_retrying_forever`(기존), `test_first_index_progress_is_immediate_only_when_the_backlog_shrank` |
| R6 | `owner_busy`, 자원 부족 | +1 | 기존 지연 | `test_owner_busy_counts_toward_the_cap` |
| R7 | 다른 호스트만 처리 가능 | 유지 | 300초 뒤 재확인, 그동안 후보에서 빠짐 | `test_other_host_row_does_not_hold_the_queue` |
| R8 | 완료 | 행 삭제 | 새 revision이 있으면 일반 순서로 1회 | `test_completion_ends_priority` |
| R9 | 회차 중 새 요청 | R1~R6과 같음 | 행은 하나, revision만 증가 | `test_request_during_a_pass_keeps_one_row` |
| R10 | 스캔이 30초를 넘음 | 0 | 최소 1장을 넣고 R1 | `test_slow_scan_still_ingests` |
| R11 | prepare가 45초를 넘음 | +1 | R3 → R4 → R5 | `test_prepare_deadline_counts_as_failure` |
| R12 | 선택된 sync의 진척 | 유지 | 30초 뒤(기존) | `test_runtime_wake_policy`(기존) |
| R13 | 카드를 넣었지만 남은 수가 최저치 이상 | +1 | 기존 지연, 누적 3에서 일반 순서 | `test_ingest_without_a_lower_backlog_counts` |
| R14 | R13과 자식 실패가 번갈아 나옴 | +1씩 | 최저치 기록이 남아 R4로 감 | `test_failure_between_passes_keeps_the_floor` |
| R15 | 빌드 중 브랜치 전환 | 0 | 새 view를 자기 최저치로 처음부터 넣는다. R1을 거쳐 `ready` | `test_branch_switch_during_a_build_reaches_ready`, `test_other_work_does_not_inherit_the_floor` |
| R16 | 빌드 중 카드 편집·추가 | 남은 수가 줄면 0, 아니면 +1 | 바뀐 카드만 다시 넣는다. 같은 브랜치에 카드가 한꺼번에 늘면 남은 수가 최저치 아래로 내려갈 때까지 세고, 그 뒤 R2로 돌아온다 | `test_card_edit_during_a_build_is_reingested_once` |
| R17 | 첫 빌드의 `ready` 뒤 ACK 전에 worker가 죽고 재스캔이 이어짐(`first_`→`rescan_`) | 0 | `of`가 달라 끝난 첫 빌드의 최저치를 물려받지 않는다 | `test_rescan_of_a_published_build_is_first_until_ready` |
| R19 | 카드를 남긴 회차가 있던 재빌드의 `ready` 뒤, ACK 전에 worker가 죽거나 ACK의 `_clear_missing` 쓰기가 실패하고, 최저치가 남은 채 같은 브랜치의 재스캔이 이어짐(`rescan_`→`rescan_`) | 남은 수가 옛 최저치 이상이면 +1 | `of`가 같아 옛 최저치를 물려받는다. 회차마다 기존 지연을 따르고 3회 뒤 우선순위를 잃는다. 넣은 카드는 남으므로 일반 순서로 이어 가고, 남은 수가 옛 최저치 아래로 내려가면 R2로 돌아오며, 전부 넣으면 `ready`다 | 없음(코드 대조) |
| R18 | 최저치 파일을 쓰지 못함 | +1 | 기존 지연, 누적 3에서 일반 순서 | `test_progress_that_cannot_be_recorded_counts` |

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

R10과 R11의 시험은 시계와 상수를 patch해 결정적으로 만든다.

같은 입력으로 끝없이 보류되는 칸은 없다. 반복 실패는 144회, 폴더 부재는 24시간에서 끝난다. R7은 기존 계약대로 새 호스트를 기다리며 다른 행을 막지 않는다.

## 합격 기준과 시험

| ROADMAP 합격 | 시험 |
|---|---|
| 기한이 이른 다른 프로젝트의 compile보다 먼저, 카드가 남은 회차 직후에도 다시 | P3, R1을 실제 큐와 `drain`으로 이어서 확인 |
| 반복 실패는 상한 뒤 일반 순서, 다른 행 실행 | R3, R4 |
| 751장은 예산이 남은 회차를 64장에서 끝내지 않음 | `test_751_card_build_ignores_the_card_cap`: 회차마다 `ingested > 64` 또는 `pending == 0`. 시간은 단정하지 않는다 |
| 동의한 프로젝트에서 진단 ID로 오류를 읽음, 이벤트에 stderr 없음 | `test_unselected_build_failure_is_readable_by_id`, 동의가 꺼진 짝 시험 `test_unselected_build_without_consent_keeps_no_trace` |
| 메모리 | `test_filesystem_probe_defines_no_type_per_call`: darwin에서만 실행한다. 반복 호출과 `gc.collect()` 뒤 `ctypes.Structure` 하위 클래스 수가 늘지 않음. 다른 OS에서는 함수가 바로 `None`을 돌려주므로 건너뛴다 |

바뀌는 기존 시험:

- `memvane/sync/tests/integration/test_initial_build_priority.py`의 `test_build_status_reports_bounded_ingest_and_vector_progress`: 첫 색인이 `SCHEMA3_MAX_INGEST`를 쓰지 않으므로 넣기 시간을 줄여 2/3장 상태를 만든다.
- `memvane/install/tests/integration/test_initial_build.py`의 `test_phase_moves_registered_to_ready_and_status_only_reads_it`와 `test_rescan_moves_a_ready_unselected_build_back_to_building_with_one_wake`: 상태 전체를 비교하므로 `wake`를 더한다.
- `memvane/runtime/tests/unit/test_runtime_wake_policy.py`: 기존 단정은 유지하고 `first`·`initial` 경우를 더한다.
- 양보 코드와 함께 `test_initial_build_priority.py`의 `Waiting` 클래스와 `test_initial_builds_never_probe_for_other_builds`, `test_schema3_vectors.py`의 양보 시험 2개를 지운다.
- `pull_first`의 제품 호출부는 양보 코드뿐이다. 메서드와 `runtime/types.py`의 Protocol 선언을 지우고, `test_lifecycle_restart_recovery.py`는 `offer(pull_due=True)`로 행을 당긴다.
- `test_runtime_dispatch.py`는 `laya_sync_yield_priority`를 임의의 지연 사유로 쓰므로 남아 있는 사유로 바꾼다.

`test_schema3_sync_publish.py`와 `test_skip_freshness.py`에서 `SCHEMA3_MAX_INGEST`를 바꾸는 시험은 선택된 설치를 다루므로 바뀌지 않는다.

## 영속 기록의 writer와 reader

| 기록 | writer | reader | 변경 |
|---|---|---|---|
| `runtime-wakes.sqlite3`의 `wakes` | `runtime_work`의 `offer`·`_upsert`·`_promote_overflow`·`_drop_retired`·`_leave_for_other_host`·`_settle_row`·`drain` | `drain`, `pending`, `snapshot_readonly`, `wake_cancel.status`, `resource_coordination`의 sync/compile 조회, `ui/runtime_adapters.py`, `project_cleanup_evidence.py` | 열 추가 없음. `attempts`를 0으로 되돌리는 경우가 하나 늘어난다 |
| `build.json` | `create_v1`; `advance_v1`(cold build, rescan, `onboarding_activation`의 재빌드) | `lookup`, `read_v1`, `route_selection._preview_route`, `initial_build_status`, `onboarding_notice` | 없음. 판정 reader가 늘어난다 |
| `initial-builds/<sha>.json` | `register_project`, `retire_project_pointer`(`onboarding_restore`, `project_cleanup`) | `lookup` | 없음 |
| `runtime-wake-progress.json`(`PROGRESS_FILE`) | `_observe_progress`, `_clear_missing` | `_observe_progress` | 첫 색인 행의 최저치도 기록. 행마다 `of`가 붙는다. `of`가 없는 기존 compile 행은 그대로 읽힌다 |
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
| `drop_event` | `app/wiring.py` → `on_drop` | `test_runtime_dispatch` | `preview` 경로 추가 |
| `_observe_progress` | `drain` | 없음 | 첫 색인 진행과 `backlog_of`도 받음 |
| `_own_view` | `drain`, `_wake` | 없음 | 상태 조회가 추가로 부름 |
| `_initial_build_waiting`, `_owner_blocked` | 벡터 채우기의 `call` | `test_initial_build_priority`, `test_schema3_vectors`(patch) | 삭제, `yield_to_builds` 인자도 삭제 |
| `WakeQueue.pull_first` | `_initial_build_waiting` | `test_initial_build_priority`, `test_lifecycle_restart_recovery` | 삭제 |
| `first_rows` | `drain`, `wake_cancel._place` | `test_runtime_wake_policy` | 새 함수. 실행과 상태 조회가 같은 규칙을 쓴다 |
| `rows_ahead`, `_runs_before`, `_order` | `wake_cancel._place`, `next_row` | `test_first_index_wakes`(상태 조회를 거침) | 새 함수 |
| `measured_progress`, `ends_progress` | `drain` | `test_first_index_wakes`(`drain`을 거침) | 새 함수. compile의 기존 판정은 그대로다 |
| `_initial_builds` | `drain`, `wake_cancel._place` | `test_first_index_wakes`(`drain`을 거침) | 새 함수. callback 예외는 일반 순서다 |
| `initial_build_waiting` | `app/entry_commands.py`(callback), `install/runtime_wake_cancel.build_wake` | `test_initial_build`, `test_first_index_passes` | 새 API |
| `build_wake` | `initial_build_status` | `test_initial_build`(상태 조회를 거침) | 새 함수 |
| `_install_route` | `_diagnostic_route`, `drop_event` | `test_first_index_dispatch`(호출부를 거침) | 새 함수. `stall_event`는 부르지 않는다 |
| `_with_backlog`, `_ingest_pass` | `_publish_schema3_view`, `_publish_changed_view` | `test_first_index_passes`(회차를 거침) | 새 함수 |
| `initial_build_status` | `app/setup_entry.py`, `onboarding_workflow.index_origin_status` | `test_initial_build`, `test_initial_build_priority` | `wake` 필드 추가 |

`index-origin-status`도 `initial_build_status`를 포함하므로 같은 `wake`를 보인다.

함께 고친 문서: `memvane/{runtime,sync,app,install}/README.md`, `docs/runtime-resource-coordination.md`, `skills/setup/SKILL.md`.

## 구현 뒤 비교

합성 카드, 임시 HOME, 같은 개발용 호스트다. 회차마다 실제 `wake laya-sync` 자식을 쉬지 않고 이어 실행했다. owner 보유는 10 ms 간격으로 관측했고, 메모리는 자식별 최대 RSS 중 가장 큰 값이다. 큐의 재대기 시간은 들어 있지 않다. 기준 코드는 회차 사이에 30초씩 쉬므로 751장이면 11번, 5분 30초가 더 든다.

| 구성 | 회차 | 회차 시간 합 | 최대 RSS | owner 보유 합 | 가장 긴 연속 보유 |
|---|---|---|---|---|---|
| 751장, 기준 코드(2회 실행) | 12 | 18.3초, 18.0초 | 67 MiB | 16.8초, 16.5초 | 1.62초, 1.67초 |
| 751장, 구현(2회 실행) | 1 | 10.7초, 10.4초 | 48 MiB | 10.6초, 10.3초 | 10.6초, 10.3초 |
| 3,000장, 구현(1회 실행) | 2 | 42.6초 | 78 MiB | 42.3초 | 31.4초 |

보유 합은 약 38% 줄고 연속 보유는 약 6배로 길어진다. 다른 프로세스가 한 번만 시도하는 owner 획득은 첫 색인이 도는 동안 거의 실패한다.

## 확정된 결정

| 번호 | 결정 |
|---|---|
| D1 | 연속 실패 상한은 3이다 |
| D2 | 동작하지 않는 양보 코드와 `pull_first`를 삭제한다 |
| D3 | `index-build-status`에 `wake`를 더한다 |
| D4 | 넣기 30초, prepare·publish 45초를 준다 |
| D5 | rescan과 finalize의 재빌드도 우선한다 |
| D6 | `_cache_filesystem`의 메모리 수정을 이 항목에 넣고 커밋을 나눈다 |
| D7 | 수동 `wiki-compile`의 유료 판정 유실은 이 항목에서 고치지 않는다. ROADMAP 「수동 위키 저장의 유료 판정 보존」이 맡는다 |

## 미확인과 한계

- 측정은 호스트 1대에서 했다. 「구현 뒤 비교」의 751장만 2회 실행이고 나머지는 구성마다 1회다. 큰 카드, 느린 디스크, 다른 OS, 시스템 Python 3.9의 메모리는 재지 않았다.
- 20,000장의 prepare 시간은 외삽값이다.
- 수동 `wiki-compile`이 `owner_busy`로 끝나면 stdout이 비어 있어 skill이 사유를 보여 주지 못한다. 이 항목의 범위에 넣지 않았다.
- owner 빈 구간은 자식을 직접 이어 실행해 쟀다. `drain`의 정산과 디스패처 시간은 포함하지 않는다.
- `SYNC_SECONDS`는 86,400초다. 응답하지 않는 첫 색인 자식은 그동안 큐를 막는다. 기존 동작이며 이 설계는 바꾸지 않는다.
