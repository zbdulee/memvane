# 1.1.18 전역 Selector 학습의 예약과 완료

## 현재 동작

| 원인 | 판정과 결과 |
| --- | --- |
| 예약 중 잠금 경합 | `schedule_if_needed`가 엄격 inventory를 읽는 동안 `project_scope.require`의 준비 admission이 `control.lock`에서 경합한다. `Coordinator._gate`가 `learning_compute_busy`를 내면 `handoff_from_project`가 프로젝트 재시도 결과를 반환한다. 이 경로에는 전역 `nextCheckAtEpoch` 쓰기가 없다. `shared_dispatch._settle_owned`가 프로젝트 `learning` wake를 다시 넣는 동안에만 재시도가 이어진다. `memvane/learning/context_learning/global_selector.py:717,754`, `memvane/learning/context_learning/project_scope.py:360`, `memvane/runtime/resource_coordination.py:326`, `memvane/learning/context_learning/shared_dispatch.py:296`. |
| 업데이트 뒤 설치 불일치 | `project_scope._binding`이 namespace 승인에 기록된 설치와 현재 프로젝트에서 선택된 번들을 대조한다. `host_bundles._codex_cache_root`는 호스트가 보고한 버전의 캐시 경로를 해석한다. `global_selector_read._inspect_namespace`가 이 판정의 제외 결과를 전역 inventory에 반영한다. `memvane/learning/context_learning/project_scope.py:263`, `memvane/route/host_bundles.py:391`, `memvane/learning/context_learning/global_selector_read.py:128`. |
| 첫 그룹 전 양보와 작업 교체 | `TrainingGuard.poll`과 `step`이 수요·admission에 따라 학습을 양보시킨다. `run_updates`는 optimizer group이 끝나야 `UpdateCursor.commit`을 호출한다. `older_complete_batch`와 `close_other_families`는 재개 증거와 기여 사례, family를 판정해 작업을 이어 가거나 `superseded`로 닫는다. `memvane/runtime/resource_coordination.py:505,517`, `memvane/learning/context_learning/training_cursor.py:96,157`, `memvane/learning/context_learning/global_selector_recovery.py:230,274,311`. |

작업 머신 관측에서 동의 프로젝트 9개 중 7개가 제외 상태다. 전역 작업 7개 모두 재개 증거 없이 `superseded` 상태이며, 그중 3개에는 첫 그룹 전 양보 기록이 있다. 완료 작업과 활성 전역 모델은 각각 0개다.

## 원인별 설계

아래 상태 조합과 시험은 각 추천안을 기준으로 한다.

### 잠금 경합 뒤 예약

| 선택지 | 비용·위험·영향 호출부 |
| --- | --- |
| **추천. 전역 일정에 inventory 재시도 기록** | `global-schedule.json`의 `scheduleSeq`와 `reconcilePending`을 재사용한다. `schedule_if_needed`, `handoff_from_project`, `write_schedule`, `_reconcile_locked`, `_execute_cycle_locked`, `settle_pass`가 같은 예약을 읽는다. 일정 레코드와 유효 만기를 함께 갱신해야 한다. 프로젝트 재시도 상한이나 큐 행 유실 뒤에도 전역 timer가 복구한다. |
| 프로젝트 worker 재시도만 연장 | 변경은 `_settle_owned`와 `worker_retry.again`에 집중된다. 프로젝트마다 같은 전역 inventory를 다시 읽고, owner가 중단되거나 wake가 유실되면 전역 timer에 남는 근거가 없다. |
| 별도 SQLite 의무 | `_db`, `wake.owed`, timer와 상태 화면에 inventory 의무를 추가한다. 원장 안에서 원자적으로 정산할 수 있지만, 첫 예약과 DB 쓰기 사이에 hook용 hint를 따로 켜야 하고 정산 단위가 하나 더 생긴다. |

- strict inventory가 잠금 경합을 반환하면 schedule lock 아래 `nextCheckAtEpoch`, `reconcilePending=true`, `scheduleSeq`와 inventory 재시도 사유·간격을 한 번에 쓴다. 제안 필드는 `inventoryRetry={reason,backoff}`다. `inputDigest`는 확인한 fresh gold 세대에서만 쓴다. 이미 앞서 만기인 scan은 당기거나 밀지 않는다. 보류가 살아 있는 동안 같은 handoff가 시각을 연장하거나 wake를 offer하지 않는다.
- 첫 간격은 60초다. 실제 만기 pass가 같은 경합으로 끝날 때만 두 배로 늘려 3시간에서 멈춘다. 성공한 inventory가 본 `scheduleSeq`에 대해서만 보류를 지우고, fresh gold 수에 따라 일반 일정으로 정산한다. 벽시계가 뒤로 뛰면 sequence CAS로 만기를 한 번 당긴다. inventory 보류 상태의 식별에는 만기 자체를 넣지 않는다. 다시 읽은 동일 행은 같은 의무다.
- 영속 쓰기 전에 끊기거나 schedule lock·IO가 거절하면 프로젝트 handoff가 미완으로 남고 기존 `learning` 재시도를 쓴다. 성공은 전역 의무가 영속화된 뒤에만 반환한다. 저장 뒤에는 timer가 만기에 `global-selector` wake를 `if_missing`으로 등록한다. 등록 뒤 project ACK가 끊겨도 재호출은 같은 의무를 쓴다. 큐가 가득 차 offer가 유실되면 timer는 동일 scan 의무에 최소 60초의 등록 hold를 원장에 남긴다. 큐가 ACK를 끝내도 다음 timer가 원장 기한을 다시 본다. 동일 시각의 반복 timer는 dispatch 0 또는 1이다.
- 만기 pass는 inventory를 다시 평가한다. 실제 잠금 보유가 계속되면 다음 만기까지 제한된 간격으로 보류하고 사유를 남긴다. 읽기 성공 뒤 사례가 없으면 의무를 닫는다. 열린 apply/job이 우선일 때 scan 의무는 유지하고 그 작업의 정산 뒤 다시 본다. apply와 학습의 admission을 통과해야 실행한다.

### 업데이트 뒤 namespace 설치 기록

| 선택지 | 비용·위험·영향 호출부 |
| --- | --- |
| **추천. 증명한 현재 선택으로 기존 승인 기록 갱신** | 활성화·업데이트의 `selector_maintenance._settle_namespace`에서 기존 `default_renewal.renew`의 intent·CAS를 쓴다. 다섯 target의 승인 digest를 맞추고 history 경로의 stale 호스트 목록을 재확인해야 한다. `project_scope.require`, `learning_profile.require`, Recall, 전역 inventory와 최종 기여 검증 모두 같은 승인 결과를 쓴다. |
| 버전 경로 대신 설치 정체성을 승인에 저장 | 장기적으로 승인의 설치 키를 안정화할 수 있다. `project_scope.proposal/require`, `host_self.selection`, `default_renewal_plan.plan`, profile 및 launcher의 런타임 증명을 함께 바꾼다. 설치 소스·권한과 실행 번들 증명을 분리하는 schema 전환 비용이 크고, 정체성만 일치하는 다른 실행 바이트를 허가할 위험이 있다. |

- 먼저 현재 프로젝트에 유효한 호스트 선택의 출처·설치 범위·계정·실행 번들 바이트를 확인한다. 저장된 이전 *경로*의 존재는 이전 세대 판단의 전제에서 빼고, 이전 승인 envelope와 release/공식 설치 출처·승인 내용의 연결을 검증한다. 공식 Codex 목록 자체가 없는 버전 캐시를 가리키면 활성화·업데이트 owner가 해당 호스트의 선택 증거를 갱신한 뒤 목록을 다시 읽는다. 디렉터리의 최고 버전이나 다른 호스트가 보고한 버전으로 선택을 추정하는 경로를 두지 않는다. 갱신 후에도 증명이 없으면 `history_project_codex_record_missing`을 명시적 제외 사유로 정산한다. 비활성·철회·출처 변경도 명시적 제외다.
- `default_renewal_plan.plan`은 기존 namespace·cohort·operations·만료·동의와 모델 family를 유지한 채 설치 및 파생 digest를 계산한다. `default_renewal`이 intent → `shared-policy.json` → `live-selector.json` → `project-learning-authorization.json` → profile install journal → profile → intent 제거 순으로 정산한다. 부분 쓰기 동안 strict inventory는 열린 검증된 intent를 갱신 대기로 분류한다. 갱신 owner가 게시 또는 rollback을 끝내고 기존 프로젝트 wake 경로로 재점검을 넘긴다. 원장에는 그동안 해당 namespace의 작업을 철회로 닫을 근거가 생기지 않는다. 검증된 갱신 owner가 없거나 CAS 충돌이 정산되면 제외 사유를 남긴다.
- 전환은 활성화·업데이트의 기존 owner가 수행한다. 전역 inventory의 읽기는 namespace를 수정하지 않는다. 고정된 family·namespace·사례 근거로 열린 전역 job을 다시 검증한다. 오래된 `superseded` 행의 일괄 재개는 하지 않는다. 같은 결정적 ID를 다시 시작하는 경우는 현재 배치로 재선택된 미소비·유효 gold에 한하며 `_ensure_job_rows`가 새 시도를 기록한다.
- 구현 전 확인할 부분은 Codex 목록을 현재 선택과 일치시키는 로컬 제품 진입점이다. 공식 호스트 응답이 갱신되지 않는 fixture는 제외로 끝내고, 현재 선택을 다시 입증하는 fixture에서만 갱신을 허용한다. 작업 머신의 7개는 실패 사유별 개수까지 주어진다. 각 프로젝트의 실제 승인 형식과 호스트 목록은 확인이 필요하다.

### 첫 optimizer group과 재개

| 선택지 | 비용·위험·영향 호출부 |
| --- | --- |
| **추천. 첫 그룹 커밋 보장 기회를 job에 기록** | 기존 group/head/RNG 형식을 쓰고, soft 양보 횟수와 첫 그룹 보호 기회는 job에 기록한다. `_ensure_trained`, `_record_train_error`, `adapter.train`, `run_updates`, `TrainingGuard`, recovery의 배치 선택에 영향을 준다. 첫 그룹 전의 부하 우선순위와 한도를 정해야 한다. |
| 그룹 계획·초기 head부터 저장하고 매번 양보 | 초기 계산 일부를 이어 갈 수 있다. `adapter.train`, `UpdateCursor`, pair 배치 계획과 초기 모델 로더에 새로운 저장·복구 형식이 필요하다. 계획을 저장해도 group을 계속 중단하면 optimizer 업데이트가 0인 상태가 이어진다. |
| 첫 그룹까지 항상 학습 우선 | 구현은 guard의 soft stop 경계에 집중된다. 첫 시도부터 foreground와 경쟁하기 쉬우며, 준비부터 그룹까지의 실제 비용은 모델·입력에 따라 달라진다. |

**사용자 결정 필요.** 첫 그룹 전 index 우선 양보가 연속될 때 허용할 지연과 상한을 정한다. 추천은 동일 job·그룹 0에서 soft 양보 2회 후, 다음 admitted slice에 첫 그룹 기회를 1회 주는 방식이다. 각 보호 구간의 시작·종료에 gate와 자원 상태를 확인하고 compute를 계속 쥔 채 다음 준비 단계로 넘어가지 않는다. 첫 slice의 총 soft 보호 예산은 10초를 제안한다. 구현 전에 실제 모델의 준비·group 비용으로 교정한다. 강제 정지 기준과 foreground admission의 기한은 기존 기준을 따른다. 예산 안에 첫 그룹을 끝내지 못하면 soft 양보로 분류하되, 같은 그룹에서 보호 기회를 3회 소진하면 `blocked`와 `global_first_group_budget_exhausted`를 남긴다. 같은 job의 새 입력 없는 자동 재무장은 하지 않는다. 평소에는 기존 색인 우선순위를 따르고, 연속 soft 양보만으로 job이 사라지는 경우에 보호가 작동한다.

- 보호 대상은 advisory index 수요에 의한 양보다. foreground·취소·OS 압력·RSS·admission·소유권 실패는 보호 여부와 무관하게 즉시 양보·중단한다. 공용 `learning_yield` 문자열만으로 soft를 세지 않는다. `Coordinator.training`의 admission과 `TrainingGuard`·부모 monitor가 advisory 사유를 공유하고, global 호출에서 발급한 유한 claim과 기존 trainer lease를 함께 확인한다. 보호가 hard 거절로 끝난 경우 soft 예산 소진으로 세지 않는다. 소유 프로세스 사망으로 정산이 없으면 job에 기록된 1회 기회가 소진된 것으로 본다.
- 첫 optimizer group의 커밋은 첫 업데이트 직후 같은 group 경계에 둔다. `UpdateCursor.commit`은 head slot의 파일과 디렉터리를 동기화한 뒤 `cursor.json`을 바꾸고 동기화한다. 이 지점까지 도달한 group만 진척이다. 독립 `group-plan.json`은 첫 group 전에 원자적으로 기록한다. 이후 slice는 검증된 head·RNG·`next_group`에서 이어 가고 그룹 경계에서만 일반 soft 양보를 받아들인다. 보호·횟수 정보는 제어 메타데이터에 두고 학습 request identity나 그룹 digest에 섞지 않는다.
- job 시작·보호 claim·soft 양보 결과는 `global_jobs`의 시도 세대와 함께 갱신한다. 같은 세대의 정산을 재실행해도 한 번만 센다. 양보 횟수는 검증된 cursor 전진 또는 교체 세대에서 0으로 시작한다. v1.1.17의 열린 job은 카운터 0으로 전환한다. job의 고정 manifest로 학습 사례를 복원하고, 검증된 진행 증거를 우선한다. 증거가 없는 시작·양보 job도 원래 사례가 유효하면 최신 배치보다 앞서 만기에 1회 선택한다. 선택된 job이 만기 전이면 그 만기를 보존한다. 학습 재개와 `wake.next_due`는 같은 열린 job 순서를 써서 다른 job의 만기로 반복 기동하지 않는다.
- `_classify_job`은 파일 존재와 확정 진척을 구분한다. 공유 가능한 최신 배치의 등장만으로 재개 가능한 같은 family job을 `superseded`로 닫지 않는다. 유효한 job은 고정 manifest로 재개하고, 다른 작업에서 이미 사례를 소비했거나 기여 철회·family 교체가 확인되면 기존 저널 우선순위를 지켜 닫는다. 철회 확인 대기는 정해진 만기에 재검사한 뒤 정산한다. 실제 cursor 오류는 trainer 오류 경로와 유한 실패 상한으로 끝낸다. `_park`가 증거 없는 유효 batch를 같은 사유로 계속 연기하는 경로는 고정 batch 재선택으로 끝낸다.
- 최종 cursor가 유효하면 `training_cursor.recover_completed` 경로를 전역에도 연결한다. 요청·독립 plan·head가 모두 일치할 때만 모델 실행 없이 최종 artifact와 완료표를 복구한다. 마지막 group 이후의 artifact → 완료표 → `train.json` → trained 원장 → apply 순을 따라, 더 뒤의 검증된 쓰기부터 재개한다. 신뢰할 receipt가 없는 최종 바이트는 기존 격리 규칙 뒤에 cursor에서 복구한다. 활성 저널이 있으면 원장 정산이 학습보다 먼저다.

### ROADMAP 인터페이스

- **학습 설정 플래그 정리**가 정의하는 참여 함수의 결과로 전체 inventory와 고정 manifest, 최종 기여를 검증한다. 이 문서의 설치 갱신은 참여 정책을 정하기 전에도 같은 승인 증명을 쓴다. 플래그 레인은 갱신 재검사와 철회 확정을 구별하는 입력을 유지한다.
- **전역 Selector 즉시 학습**은 예약·재개 계약을 먼저 사용 가능하게 만든 뒤 붙인다. 승인된 요청이 기존 `global-selector` wake로 들어오면 동일한 job 식별·재개·admission을 거친다. 일정 우회 표시의 저장과 미리보기 판정은 버튼 레인의 인터페이스 결정이다.
- **자원 admission과 전역 Selector**와는 schedule CAS, input 세대, `wake.next_due/settle_pass`, dispatch ACK 계약을 먼저 맞춘다. 공유 원장·기한 writer를 하나로 합친 뒤 테스트한다. 큐 overflow, resource backoff, 외부 자원 판정은 admission 레인이 맡고, 이 설계는 inventory 재시도와 첫 그룹 진척이 그 결과를 소비하는 계약만 정한다.

## 상태 조합표와 회귀 시험

`C`는 이 설계의 제품 writer, `17`은 태그 `v1.1.17`(`037b2200`)의 writer다. `C/17`은 각 writer로 도달 가능한 같은 경계를 독립 실행한다. 새 상태 필드를 쓰는 칸은 `C`만 실행한다. job의 `attempts`는 admission·양보 처리로 달라지므로, 표의 **실행 수**는 관측 경계 이후 실제 trainer 실행 수의 증가다. 사전에 생성한 학습 시도는 세지 않는다. 그룹 복구는 별도로 optimizer 업데이트 수를 단정한다. 완료는 `applied` job 1개, 일치하는 활성 저널·포인터 1쌍, 해당 batch의 고유 소비 키 수로 확인한다.

각 칸에서 나머지 입력은 유효한 단일 family와 학습 가능한 고정 gold를 기본으로 둔다. 최종 검증·승인과 자원 admission은 명시된 경합·철회·실패에서만 다르게 주입한다. 미완료 한 slice와 별도의 새 batch를 명시한 칸 외에는, 원래 batch의 나머지 group이 다음 admitted slice에서 완료되는 fixture를 쓴다.

### 일정, 프로젝트 handoff와 wake

| ID | writer · 이력과 중단 경계 | 기대 결과 · 실행 수 | 회귀 시험 / runner |
| --- | --- | --- | --- |
| S01 | C/17 · 프로젝트 gold 커밋 뒤 첫 handoff 전 중단 | 프로젝트 owner 재개 → 예약 → 완료, 1. teacher 재호출 0, gold 행 수도 유지. | `test_gold_commit_survives_handoff_interruption` / run-project |
| S02 | C · `control.lock` 경합 뒤 전역 일정 쓰기 전에 중단 또는 schedule lock 경합 | 프로젝트 재시도 유지 → 전역 예약 1개 → 만기에 완료, 1. 이전 프로젝트 ACK 0. | `test_inventory_busy_before_schedule_commit_retains_project_wake` / run-wake |
| S03 | C · inventory 보류 쓰기 뒤 project worker 상태 기록·ACK 전 중단, 같은 초 같은 gold handoff 2회 | 보류 1개, 만기·sequence 유지. 상한에 도달한 프로젝트 wake 없이 timer → 완료, 1. | `test_inventory_busy_commit_then_duplicate_handoff` / run-wake |
| S04 | C · 두 만기 pass에서 같은 경합, 3시간 상한 및 벽시계 역행 포함 | 만기 전 실행 0. 실제 경합 pass마다 논리 만기 전진·한도 유지, 같은 tick 재호출로 sequence 증가 0. 경합 해제 뒤 완료, 1. | `test_inventory_backoff_advances_only_on_attempt_and_clamps_once` / run-wake |
| S05 | C/17 · 유효 일정과 gold 세대 쓰기 전후 또는 일정 쓰기 뒤 offer 전 중단 | 프로젝트 재개 또는 timer가 예약 하나 등록 → 완료, 1. 정상 cadence 전 trainer 0. | `test_schedule_commit_boundaries_converge_on_one_dispatch` / run-wake |
| S06 | C/17 · offer 뒤 ACK 전 중단, pending·running·overflow 각각에서 owner 재기동 | 같은 의무에 동시 실행 0, 회수/승격 뒤 완료, 1. 만기 전 큐 행이 먼저 나오는 경우 실행 0. | `test_wakes_survive_owner_stop_and_overflow_without_early_train` / run-wake |
| S11 | C · 큐 수용량 초과로 offer 유실, 등록 hold 쓰기 전후 | 원장 일정 유지. hold 만기 전 추가 등록 0, 공간이 생긴 뒤 wake 1·완료, 실행 1. | `test_full_wake_queue_paces_registration_without_losing_scan` / run-wake |
| S07 | C/17 · 완료 정산과 새 gold의 같은 초 handoff 교차, 뒤 offer가 같은 바이트·기한 발생 | 새 `scheduleSeq`/행 revision 보존 → 다음 예약 한 건, 새 batch 실행 1. 이미 완료한 batch 실행 0. | `test_old_ack_and_schedule_cas_keep_newer_same_second_intent` / run-wake |
| S08 | C/17 · 보류 뒤 inventory 재검증 성공, 적격 gold 없음 | scan 정산 완료, 예약·wake 0, 실행 0. 같은 내용의 다음 점검도 의무 0. | `test_inventory_empty_settles_retry` / run-wake |
| S09 | C · 열린 job·journal과 inventory 예약 중첩 | journal → 고정 job → 대기 scan 순. 앞선 항목의 정산 뒤 scan 예약 유지, 각 유효 batch 1회, 폐기 scan 0회. | `test_open_work_settlement_preserves_inventory_retry` / run-recovery |
| S10 | 17 · 기존 완료·superseded 원장과 fresh gold가 있으나 일정 파일에 만기 없음 | 활성화·업데이트가 해당 프로젝트 재점검을 1회 넘김 → 예약 → 유효 batch 완료, 1. 기존 완료 batch 실행 0. | `test_upgrade_requests_inventory_for_gold_without_scan_due` / run-project |

### 학습 namespace와 호스트 선택

| ID | writer · 이력과 중단 경계 | 기대 결과 · 실행 수 | 회귀 시험 / runner |
| --- | --- | --- | --- |
| I01 | C/17 · 초기 승인과 현재 번들이 일치, 동일 입력 활성화 두 번 | 적격 1, 동일 approval에서 추가 승인 0 → 완료, 1. | `test_same_selection_activation_keeps_one_namespace` / run-project |
| I02 | 17 → C · 이전 승인 root와 새 공식 선택이 다름. 이전 캐시 존재·정리 두 변형 | current bundle 증명 → 승인 갱신 1 → 원래 namespace에서 예약/재개 → 완료, 1. 권한·family 증가 0. | `test_upgrade_rebinds_verified_default_namespace_with_or_without_old_cache` / run-project |
| I03 | 17 → C · 호스트 목록이 사라진 버전 경로를 가리킴, owner refresh 뒤 현재 선택 확인 | inventory 재확인 → 승인 갱신 1 → 완료, 1. | `test_codex_listing_refresh_restores_inventory_member` / run-project |
| I04 | 17 → C · refresh 후에도 현재 선택을 증명할 수 없음, 또는 실제 비활성·출처 변경 | 제외 정산 완료, 그 namespace 실행 0. 열린 기여 job은 확인 절차 뒤 superseded, 다른 유효 namespace는 예약 가능. | `test_codex_unproved_selection_excludes_without_endless_hold` / run-project |
| I05 | C/17 · renewal intent 전 중단, intent 후 각각의 다섯 target 쓰기 전·후 중단, 마지막 target 후 intent 제거 전 중단 | 반쪽 승인으로 실행 0. owner가 같은 목표 CAS를 완료하면 한 namespace로 다시 예약/재개 → 완료, 1. 모든 중단 지점 매개변수화. | `test_renewal_each_publish_boundary_fences_then_recovers` / run-project |
| I06 | C/17 · 철회 또는 settings 변경 뒤 rollback intent, 역순의 각 target 쓰기 전·후 또는 intent 제거 전 중단 | rollback 완료 및 철회된 기여 job superseded, 실행 0. profile에 신규 권한 0. | `test_renewal_each_restore_boundary_settles_revocation` / run-project |
| I07 | C/17 · 승인·host evidence 동일 바이트를 같은 초 다시 쓰거나, 재부팅으로 `st_dev`만 변함 | 같은 설치·namespace로 예약/재개 → 완료, 1. 실제 inode/출처 교체의 음성 대조는 검증 실패로 종료, 실행 0. | `test_namespace_revalidation_distinguishes_reboot_from_replacement` / run-project |
| I08 | C/17 · authority CAS가 실제 다른 목표와 경합하고 owner가 정산 | 권한을 확장하지 않고 구독 제외 사유를 남김, 해당 job superseded, 실행 0. 안전하게 복구할 수 있는 원본은 rollback만 한다. | `test_renewal_conflict_settles_without_approving_new_authority` / run-project |

### 시작, 양보, 게시와 중단 복구

| ID | writer · 이력과 중단 경계 | 기대 결과 · 실행 수 | 회귀 시험 / runner |
| --- | --- | --- | --- |
| J01 | C/17 · schedule hint 뒤 job/cycle SQL 트랜잭션 전·중단·직후, trainer 시작 전 | 트랜잭션은 둘 다 보이거나 둘 다 없음. 예약/재개 후 완료, 1. 같은 사이클 시작 1개. | `test_job_cycle_atomic_start_recovers_without_duplicate_training` / run-recovery |
| J02 | C/17 · 시작 뒤 plan 전, plan 영속화 직후 또는 head 임시 파일·slot 교체 뒤 cursor 전 중단 | 유효 cursor가 없으면 고정 manifest의 group 0에서 재개 → 완료, 1. 새 batch가 와도 원래 job의 superseded 0. 커밋 안 된 업데이트의 재계산 1회까지 허용. | `test_uncommitted_first_group_restarts_pinned_batch` / run-scenario |
| J03 | C/17 · `next_group=1` cursor 쓰기 뒤 양보 원장 쓰기 전·후 중단, 다음 head slot 뒤 cursor 교체 전 중단 포함 | 재개 → 완료, 1. 첫 group 재실행 0, cursor가 가리키는 head·RNG 유지. | `test_first_commit_is_authority_across_yield_write_boundaries` / run-scenario |
| J04 | C · soft 양보 2회, 제3 slice에 index advisory 수요 지속 | 보류 뒤 보호 1회, 총 실행 3, 첫 group 커밋 1, superseded 0. fixture는 제3 slice가 완료한다. | `test_soft_yield_gets_one_admitted_first_group_window` / run-scenario |
| J05 | C · 보호 claim 저장 후 실행 전 사망 또는 다음 slice 정산 전 사망. 같은 세대 정산을 같은 초에 중복 호출 | 동일 claim 한 번 소모. 남은 기회에서 재개 → 완료, 이후 실행 1. 중복 정산·예산 증가 0. | `test_first_group_claim_is_restart_safe_and_idempotent` / run-recovery |
| J06 | C · soft 보호 예산 반복 소진, 동일 job·그룹 0 | 3번째 보호 종료에서 terminal `blocked`, 보호 구간 실행 3, 뒤 같은 입력 실행 0. 실패 사유 1개. | `test_exhausted_first_group_budget_settles_job` / run-scenario |
| J07 | C · 보호 예정인데 foreground·자원 admission·소유권 거절. 보호 구간 내부의 hard 중단도 별도 주입 | 진입 거절 실행 0, 내부 중단 실행 1. soft 예산 차감 0, hard 사유 보류 → 해제 뒤 실행 1·완료. | `test_first_group_window_preserves_hard_admission` / run |
| J08 | C/17 · 최초 또는 중간 양보 행 둘이 같은 초·바이트, 이후 cursor의 실제 진행 없음/있음 | 같은 시도 정산은 한 번, 다른 시도는 별개. 진행 없음은 유한 보호·실패 상한, 진행 있음은 다음 group만 실행 1·완료. | `test_yield_attempt_identity_is_independent_of_wall_and_bytes` / run-recovery |
| J09 | C/17 · 같은 family 신규 gold와 열린 선행 job, 또는 확인된 소비·철회·family 교체 | 유효한 선행 job 재개 1, 후속 예약 1. 이미 소비/무효/교체된 선행 job superseded, 이전 job 실행 0. | `test_recovery_replaces_only_ineligible_pinned_jobs` / run-recovery |
| J10 | C/17 · 증거가 있는 job에서 철회 확인 보류 쓰기 전후, 보류 도중 원상회복/같은 철회 확인 | 만기 전 실행 0. at-due 확인에서 superseded·실행 0, 원상회복은 같은 job 실행 1·완료. | `test_confirmed_revocation_hold_rechecks_then_settles` / run-recovery |
| J11 | C/17 · 마지막 cursor → 최종 artifact → `candidate.completed.json` → trainer 임시 receipt → `train.json` → trained SQL의 각 경계에서 중단 | 검증된 완료 cursor 또는 trained 증거로 재개 → 완료; 이후 실행 0, 검증된 artifact 해시 유지. 임시 receipt만으로는 성공 마감 0. | `test_completed_cursor_and_receipt_boundaries_do_not_retrain` / run-recovery |
| J12 | C/17 · trained 원장 → 일정 hint → apply intent → resident prepare → prepared 저널 → 포인터 → `pointer_committed` → resident activate → activated 저널의 각 경계 | apply만 재개하여 완료, 학습 실행 0. 포인터 교체 한 번, 활성 journal과 포인터 일치. resident 재기동 변형 포함. | `test_each_apply_boundary_recovers_without_trainer` / run-recovery |
| J13 | C/17 · 활성 저널 뒤 소비·job/cycle 정산 전·중·후, 이후 schedule 및 wake ACK 중단 | 완료 정산을 멱등 수행, 소비 키는 각각 1행, 실행 0. 잔여 gold가 있으면 다음 예약 1. | `test_activation_then_consumption_and_ack_are_idempotent` / run-recovery |
| J14 | C/17 · superseded 처리에서 미커밋 journal reject → schedule hint → DB close 사이, 또는 적용 롤백에서 incumbent 포인터 복원 → reject 사이 | 미커밋 cycle 하나만 superseded, 적용 실패는 `blocked`로 완료 정산. 기존 활성 포인터 보존, 실행 0. | `test_supersession_and_apply_restore_boundaries_settle` / run-recovery |
| J15 | C/17 · 같은 초, artifact 바이트가 같은 서로 다른 case batch / 동일 batch 재호출 | 다른 `job_id` 2개, 소비 키 고유, 각 batch 실행 1. 동일 batch 재호출 실행 0. | `test_same_second_same_artifact_distinguishes_jobs_by_evidence` / run-recovery |
| J16 | C/17 · 재부팅으로 프로젝트/namespace 파일 `st_dev`만 바뀜, partial cursor와 완료 journal을 각각 준비 | partial 작업 재개 1·완료, 완료 작업 실행 0·정산. fd와 path가 한 프로세스 안에서 달라지는 대조는 진행 0. | `test_reboot_preserves_cursor_and_apply_recovery` / run-recovery |
| J17 | 17 → C · 열린 `queued`·`deferred_priority` job과 재개 파일 없음, 또는 기존 superseded와 유효한 미소비 gold | 열린 작업 재개 1·완료. 기존 superseded는 먼저 이력으로 판정한 뒤 현재 배치가 정확히 같은 ID를 다시 고른 경우만 재시작 1. 순서가 바뀐 새 배치는 새 ID. | `test_v1117_evidenceless_open_work_resumes_from_manifest` / run-recovery |
| J18 | C/17 · plan/head/cursor가 writer 중단으로 불완전, 또는 다른 job에서 쓴 실제 파일과 섞임 | 미커밋 임시 파일만 있으면 재개 1·완료. 확정된 cursor의 증거 불일치는 게시 0, 실제 trainer 오류를 유한 상한에서 `blocked`로 정산, 자동 재무장 뒤에도 기존 시도 상한 준수. | `test_incomplete_or_mismatched_cursor_has_finite_resolution` / run-scenario |

임시 HOME에서 실제 프로젝트 gold 기록, 승인·갱신, runtime queue, 전역 schedule/ledger, cursor, apply writer를 제품 진입점으로 호출한다. 중단은 write 앞뒤 fault 주입 및 subprocess 종료로 만든다. 업그레이드 칸은 `git`의 로컬 태그 소스를 별도 fixture 디렉터리에 풀어 태그 subprocess에서 작성하고 현재 reader가 같은 HOME을 연다. 태그 writer의 모델 입력은 fixture artifact·작은 모델/결정적 trainer로 제한하고, cursor 칸에서는 실제 `UpdateCursor`와 완료표 writer를 쓴다. 상태를 조립할 때 JSON·SQL을 직접 만들어 판정 경로에 넘기지 않는다. 같은 초는 주입한 clock, 재부팅은 이전 epoch의 stat 증거를 다른 `st_dev`로 주입해 만든다. 진행 표시는 완료 마커와 trainer/optimizer/dispatch 호출 수로 단정한다.

같은 초·같은 바이트, `st_dev`, 두 writer 축은 서로 영향을 주는 경계에서 교차한다. schedule은 sequence와 queue revision, job은 manifest·cycle ID와 시도 세대, cursor는 group·head 해시, 활성 모델은 apply ID·포인터로 구별한다. CAS의 동일 파일 바이트는 멱등 완료로 읽는다. 한 프로세스 안의 fd/path 검증은 현재 dev도 확인한다. 동일한 정상 입력에서 보류만 되풀이하는 경로는 없으며, 외부 잠금·hard admission이 계속 불가한 칸은 다음 만기 순번과 관측 사유를 남긴다.

## 영속 writer와 reader

현재 경로는 `b39a5d09` 기준이다. 표의 `selector`, `recovery`, `wake`, `apply`, `read`, `hint`는 각각 `memvane/learning/context_learning/global_selector{,_recovery,_wake,_apply,_read,_hint}.py`를 가리킨다. 나머지는 모듈의 실제 파일 이름이다. 태그 열의 이름은 `git grep`과 `git show`로 확인한 실제 v1.1.17 writer다. 해당 태그와 기준 커밋 사이에서 아래 제품 모듈의 소스 차이는 없다. 설계가 추가하는 필드는 기존 소유 함수에 배치한다.

| 영속 기록 | 현재 writer | 현재 reader·판정 | v1.1.17 fixture writer |
| --- | --- | --- | --- |
| `global-schedule.json` | `apply.write_schedule` ← `selector.schedule_if_needed/_publish_pending/_finish_schedule/_defer_before_start`, `recovery._reconcile_locked/_revocation_hold/_close_obsolete`, `wake.settle_pass` | `apply.read_schedule` ← `write_schedule`, `read._schedule_summary`, `selector.schedule_if_needed/_ensure_trained/_after_activation/_execute_cycle_locked`, `recovery._reconcile_locked/released_delay_not_due`, `wake.settle_pass`. Hook과 timer 복구는 `hint.recovery_pending/_read_hint`에서 hint만 읽는다. | `apply.write_schedule`, 실제 handoff·pass·timer 진입 |
| `global_jobs`·`global_cycles` | `selector._db/_ensure_job_rows/_defer_before_start/_record_train_error/_record_fenced/_persist_trained_evidence/_record_activated/_supersede_obsolete_jobs/_record_apply_blocked`, `recovery._revocation_hold/_clear_revocation/_park`, `wake._open_row_due/_rearm_row_due/rearm` | `selector._job_state/_blocked_job/_record_train_error/_existing_trained/_ensure_job_rows/_reconcile_activated_journal`, `recovery._ledger_tables/_blocked_batches/_open_roots/due_block_family/close_other_families/_revocation_hold/older_complete_batch/close_without_inventory`, `wake._job_row/_owed_db/rearm/resume_at/_hold`, `read._recent_cycles/_current_job/_db_rotation_state`. `apply._artifact_in_global_cycles`는 폴더와 artifact를 검증한다. | 같은 SQL writer. `run_cycle`·recovery·`rearm`으로 중간 상태를 낸다. |
| `global_consumption` | `selector._db/_record_activated` | `selector._consumed_keys/_reconcile_activated_journal`, `wake._consumed` ← `_owed_db/rearm/resume_at`, `read._db_rotation_state` ← `rotation_membership` → `case_rotation` | `selector._record_activated` |
| `global_wake_holds` | `wake.create_hold_table/_hold/_held` | `wake._holds` ← `_owed_db/_hold`. `next_due`, `settle_pass`, `resume_at`가 만기·표시를 계산한다. | `wake._hold/_held` |
| `resume/group-plan.json`, 두 head slot·pending, `resume/cursor.json` | `training_cursor.UpdateCursor.__init__/commit`, `adapter.train`의 `_save_head` callback. `run_updates`가 commit을 부른다. | `UpdateCursor.__init__/head`, `recover_completed`, `adapter.train`, `recovery._has_evidence` ← `_classify_job`. 공용/project 호출부는 `automatic_staging._train_once`와 cursor 검증, `worker_retry.snapshot/_groups`, `project_training_inspection`의 그룹 상태 probe다. | `UpdateCursor.__init__/commit` |
| `candidate.artifact`, `candidate.completed.json`, `train.json`과 임시 receipt | `adapter.train/_save_head/main`, `training_cursor.recover_completed/record_completion`, `local_cycle.LocalTrainer.call`의 receipt rename, `selector._train_artifact/_quarantine_uncertain`. 공용/project writer는 `automatic_staging._train_once`. | `training_cursor.completion/recover_completed`, `selector._train_artifact/_existing_trained/_quarantine_uncertain`, `recovery._has_evidence`, `apply._artifact_in_global_cycles`. 로드 경로는 `apply.validate_global_apply_envelope`와 resident 추론 검증. | `adapter.main/train`, `UpdateCursor.commit`, `recover_completed/record_completion`, `LocalTrainer.call` |
| 전역 `global-apply.json`, 적용 archive, `active-checkpoint.json` | `apply._prepare_and_commit/commit_pointer/_finish_committed/publish_activated/_archive/_reject_before_commit/_restore_incumbent_and_reject/_record_post_commit_failure`가 `put_private`로 쓴다. | `apply.read_pointer/read_journal/_validate_activated_pointer/readable/read_request_pointer/_load_apply_record/apply_candidate/abandon_pending/resume_committed/_reconcile_prior_journal/commit_pointer`, `selector._target_family/_reconcile_activated_journal/_resume_pending_commit/_empty_inventory`, `recovery._open_roots/_reject_orphan_journal`, `wake._open_journal`, `read._pointer_family/_pending_summary/rotation_membership/inspect_global_state/project_selector_status/active_for_project`. 외부 판정은 `selection_read`, `inference_service`, 상태 화면을 거친다. | 같은 `apply` writer를 `apply_candidate`와 `resume_committed`로 실행 |
| 승인과 파생 파일 5개, setup journal, renewal intent | `project_scope.activate`, `learning_profile.activate`, `project_learning_setup.activate/_write`, `default_enrollment._prepare_namespace/_activate_profile`, `default_renewal.renew/_publish/_restore/_drop`, `default_teacher_enable._start/_put/_forward/_rollback/restore`, `project_learning_recovery.recover/_restore_bytes`. | `project_scope.present/_envelope/_binding/require/owner`, `learning_profile.present/_pending/_check_scope/require/selection_enabled`, `default_renewal._read_targets/_chain/_resume/renew/restore_stopped`, `default_renewal_plan._authority/plan`, `default_teacher_enable._read_all/_intent/_blocked/_resume/restore`, `default_enrollment._activated_profile/authorized/profile_kind/profile_kind_readonly`, `project_learning_recovery.recover`, `project_inspection._grant`·`project_training_inspection.progress/history`, `shared._policy/_current_config`, `selector_heal`, `runtime_authorization`. 전역 판정은 `read._namespace_ready/_verified_namespace`와 `selector.verify_contributors`에서 이 증명을 사용한다. | `project_learning_setup.activate`(scope/profile), `default_renewal.renew/_publish/_restore`, `default_teacher_enable.run/restore` |
| 설치 선택·carry 증거 및 설정/동의 입력 | 호스트 CLI가 설치·enabled·marketplace 기록을 쓴다. MemVane 쪽 writer는 `default_enrollment.record/carry_forward`와 등록 시 namespace binding 쓰기, `project_learning_setup.activate`, `learning_profile.activate`, `default_teacher_enable._put/_forward/_rollback`. | `host_self.selection`, `host_inventory._project_claude_selection/_project_codex_selection`, `host_bundles.claude_selected/codex_selected/_codex_cache_root`, `project_scope._installed_binding/_settings_scope/_registry_binding`, `default_enrollment.selected_namespace/authorized`, `default_renewal._renewal_namespace/_chain`, `default_renewal_plan.plan`, `read.namespace_withdrawn/_settings_opted_in`, `global_selector_locks._enter_reader_lifetime/_lock_single_contributor`, `teacher_consent.require_consent_v2`. | 태그의 `default_enrollment.record/carry_forward`, `project_learning_setup.activate`, `default_teacher_enable.run`; 설치 영역은 fixture 호스트의 목록/캐시 writer로 만든다. |
| 프로젝트 gold와 handoff | `default_teacher._call/_confirm_parked`가 gold와 시도 정산을 트랜잭션에 쓴다. `case_rotation`·프로젝트 처리기가 사례의 보존/철회를 쓴다. `shared_dispatch.write_full_worker_request/_full_step/_training_step/_settle_owned/learning_worker_step`가 `full-worker-request.json`, full/training worker 상태 및 ACK를 쓰고, `worker_retry.again/_clear`가 `worker-retry.json`을 갱신한다. | `read._collect_project_cases/collect_gold_cases/_strict_case_active/verify_single_ref`, `shared_run._global_handoff/run_training_pending`, `shared_dispatch._full_worker_request/_full_worker_state/_training_worker_state/_full_step/_training_step/learning_worker_step`, `shared._run_owned_worker/_run_owned_training`, `worker_retry._saved/snapshot/again`. 전역 완료는 이 프로젝트 카운터로 판정하지 않는다. | `default_teacher._call/_confirm_parked`, `shared_dispatch`의 같은 상태 writer, `worker_retry.again` |
| `runtime-wakes.sqlite3`의 wakes·wake_meta·overflow | `WakeQueue.connect/offer/pull_first`, `runtime_work._next_revision/_upsert/_leave_for_other_host/_drop_retired/_promote_overflow/_settle_row/drain`. `request`와 timer가 큐 등록을 호출한다. | `WakeQueue.offer/pending/pull_first`, 위 SQL 정산 함수, `runtime_work.snapshot_readonly`, `recovery._offer_due/released_delay_not_due`, `selector.run_wake`, `app.wiring.learning/global_selector`, `shared_dispatch.learning_worker_step`. | `WakeQueue.offer`, `runtime_work.drain/_settle_row/_promote_overflow`; 글로벌·프로젝트 kind를 각각 쓴다. |
| 자원 판정의 영속 입력 | `trainer_footprint.record/record_limit`, `Coordinator`와 runtime admission이 소유하는 자원 latch·수요 기록 | `trainer_footprint._peak/_limits/check_limit/admission_view`, `selector._ensure_trained`, `Coordinator.check/training/step/demand/priority_work`, `TrainingGuard.step/poll`. 이 변경은 소유 admission API의 결과를 사용한다. | `trainer_footprint.record/record_limit`와 태그 coordinator의 제품 API |

### CodeGraphContext 호출부

`find_callers`는 main 체크아웃(`b39a5d09`)을 `repo_path`로 지정했다. 그래프의 누락·동명 충돌·결과 상한은 `rg`로 정의, import 별칭, 메서드 호출과 `patch` 문자열을 대조했다. 예를 들어 `handoff_from_project`, `close_other_families`, `_write_schedule`, `run_wake`, `UpdateCursor.commit`의 모듈 간 호출은 소스로 보완했다. 공용 `require`, `offer`, `commit`은 실제 대상 모듈의 호출만 반영한다. 이전 릴리스는 로컬 태그 소스에서 확인했다.

| 변경 지점 | 제품 호출부 | 시험 호출부 및 판정 |
| --- | --- | --- |
| 예약·handoff | `shared_run.run_training_pending → _global_handoff → selector.handoff_from_project → schedule_if_needed`. worker 종료는 `shared._run_owned_worker/_run_owned_training → shared_dispatch._settle_owned → worker_retry.again`. | `test_global_admission_handoff_1117`의 `test_project_global_handoff_propagates_transient_inventory`, `test_global_metadata_contention_retries_without_losing_wake`, `test_global_one_locked_namespace_holds_the_batch_without_a_partial_job`; `test_global_admission_resync_1117.test_r05_same_gold_handoffs_offer_nothing`; `test_m08_worker_request`의 `drive/step/ends/child_ends/retry`. 프로젝트 승인 범위와 프로젝트 wake 종료 조건을 함께 단정한다. |
| 일정·timer·wake | `app.entry_commands`의 timer callback과 `learning.api.run_automatic_learning → recovery.reconcile_wake → _reconcile_locked → wake.next_due/_offer_due`. `app.wiring.global_selector → learning.api.run_automatic_learning → selector.run_wake → run_cycle → wake.settle_pass`. `hint.recovery_pending`은 `learning.api.run_automatic_learning`과 `runtime_work.hook_wake`에서 읽는다. `learning.api.inspect_project`의 전역 상태 진입은 `selector.inspect_global_selector → read.inspect_global_state`로 이어진다. | `global_admission_fixture.ledger_due/dispatch_due/timer_pass`, `test_global_admission_ledger_1117`의 commit-before-offer·동시 정산·동초 소비 시험, `test_global_admission_resync_1117`의 R07·R08·R11, `test_start_owner_recovery_1117`, `test_tick_selector_recovery_1117`, `test_global_admission_recovery_1117`의 schedule-only retry 시험. 원장 만기, queue revision, dispatch 수를 대조한다. |
| namespace·설치 | `project_scope.proposal/require`와 `default_renewal_plan.plan → project_scope._binding`, `read._verified_namespace`, `project_worker.run`, `runtime_authorization`, `shared_run`이 `require`를 사용한다. `selector_maintenance._settle_namespace → renew/restore_stopped`; `host_self.selection → host_inventory._project_codex_selection → _codex_selected → route.select_host_bundles → codex_selected → _codex_cache_root`. `eligible_projects`는 `schedule_if_needed/_execute_cycle_locked/remaining_fresh`에서 읽고, `_inspect_namespace`는 기여 검증 및 recovery의 `_resolve_batch/with_open_contributors/due_block_family`도 사용한다. | `test_default_renewal`, `renewal_fixture.interrupted`, `test_local_learning_settings.interrupt_renewal`과 renewal 중단·원복 시험, `test_host_inventory_119`의 maintenance 및 외부 reader 분기, `test_default_teacher_enable_121`, `test_global_admission_handoff_1117`의 unrelated-family·삭제·만료 시험과 `test_global_selector` 통합 시험. 정상 갱신·제외·캐시가 없는 업그레이드를 실제 writer로 비교한다. |
| trainer·cursor | `selector._ensure_trained → _train_artifact/_existing_trained/_record_train_error`; `adapter.train → TrainingGuard/UpdateCursor/run_updates/recover_completed`; `run_updates → UpdateCursor.commit`; `automatic_staging._train_once → completion/recover_completed/record_completion`. `worker_retry.snapshot`과 `project_training_inspection`은 cursor 진척을 관찰한다. `LocalTrainer.call`의 monitor와 adapter stop 처리가 같은 soft/hard 의미를 사용해야 한다. | `test_context_learning_coordination`의 committed-updates·checkpoint·reload 시험, `test_learning_runtime_resources.test_pressure_rise_stops_after_committed_optimizer_group`, `test_learning_training_watch`의 cursor·artifact 복구 시험, `test_training_yield_resume_119`, `test_global_admission_wake_1117.test_yields_do_not_spend_the_attempt_limit`. 기존 local 호출도 기존 그룹 경계를 검증한다. |
| 복구·게시 | `selector._execute_cycle_locked → recovery.close_other_families/older_complete_batch`; `close_without_inventory → older_complete_batch → _classify_job → _has_evidence`, `_park/_revocation_hold/_clear_revocation/_close_obsolete`; `_close_obsolete → selector._supersede_obsolete_jobs`. `_execute_cycle_locked → apply.apply_candidate`; `_resume_pending_commit → apply.resume_committed`; `_reconcile_activated_journal → _record_activated`. `case_rotation`은 열린 batch의 보호와 소비 상태를 읽는다. | `test_global_admission_apply_1117`의 inventory deferral·동일 바이트·dev 재검증, `test_global_admission_released_1117`의 yield/retry, `test_global_admission_blocked_1117`의 receipt revoke·inventory cap, `test_global_selector`의 적용 회복·rotation 시험. superseded 이유, trainer 0회 게시 복구와 소비 키의 유일성을 단정한다. |

## Live 합격 관측

배포 전후에 같은 동의 프로젝트 집합과 같은 관측 시작점을 쓴다. 설치 선택·namespace의 원문과 사례 내용은 집계 대상에서 제외한다. 아래 `learning.global_selector`는 구현 시 추가하는 진단 이벤트 이름이다. 이미 있는 `learning.selector.maintenance`와 `learning.teacher` 이벤트로 설치 갱신과 gold 적재 시점을 대조한다.

| 합격 조건 | 셀 필드와 개수 |
| --- | --- |
| 업데이트 뒤 전역 대상 유지 | inventory pass마다 `eligibleProjects`, `excludedProjectsByReason`을 남긴다. 같은 동의·설치 정체성 집합에서 두 설치 사유(`project_scope_installation_changed`, `history_project_codex_record_missing`)로 빠진 프로젝트 수를 전후 비교한다. 현재 선택이 증명되는 프로젝트의 새 제외 수는 0이다. `learning.selector.maintenance`의 outcome/reason별 개수와 renewal 정산 수를 대조한다. |
| 새 gold 뒤 다음 점검 기록 | 새 `learning.teacher` gold 이벤트 뒤의 schedule `nextCheckAtEpoch`, `scheduleSeq`, `reconcilePending`, 확인한 경우 `inputDigest`를 집계한다. 새 gold로 예약한 세대 수, pending인 scan 수, `learning_compute_busy` 등 사유별 보류 수, 만기당 `global-selector` dispatch 수를 센다. 큐 수만으로 예약 여부를 판정하지 않는다. |
| 7일 안에 완료·활성 모델 또는 사유 개수 | `global_cycles.status='applied'` 및 관측창의 `completed_at`을 가진 고유 cycle 수가 1 이상이고, `active-checkpoint.json`의 `cycle_id/artifact_sha256`가 활성 journal의 포인터와 맞는 모델 1개가 있어야 한다. 완료가 없으면 `global_jobs.status/reason`, schedule inventory 보류, `global_wake_holds`, apply phase·reason을 이어 `learning.global_selector`의 `phase/outcome/reason/jobId/attemptSeq`로 분류한다. 예약 실패는 `scheduleSeq` 또는 프로젝트 wake revision, 첫 group 전후 양보는 `nextGroup`, 재개는 고유 시도, superseded는 고유 job으로 센다. 각 미완 의무에 대응하는 사유 개수와 미분류 개수를 함께 남기고 미분류는 0을 요구한다. |

관측에는 원장과 로그의 해당 판정 필드만 필요하다. 시험에서는 7일 경과를 기다리는 대신 가짜 clock과 원장 행·dispatch·trainer·소비·모델 포인터 수를 대조한다.
