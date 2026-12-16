# MemVane 1.1.17 자원 admission과 전역 Selector 재시도 설계

기준은 `73117ef6`, 출시 입력은 `v1.1.16` (`cd660415`)이다. 질의는 현재 자원으로 판정한다. resident cold start와 배치에는 유한한 회복 대기를 적용한다. 전역 Selector는 원장의 재시도 시각을 기준으로 런타임 wake를 복구한다.

## 코드로 확인한 원인

### A. 회복 간격과 실제 관측자

- `Coordinator.index_check`는 startup/cleanup barrier와 회수 가능 trainer RSS를 검사하고 `_admit`에 index latch를 넘긴다. hard 거절은 `paused:true`를 쓴다. 이후 기준을 통과해도 관측 간격이 7초를 넘으면 `_recovery_wait`가 안정 구간을 다시 시작한다. calm은 연속 5초, busy 표본을 포함한 구간은 연속 60초가 필요하다. 프롬프트 단위 query만 관측하면 현재 자원이 충분해도 latch가 풀리지 않는다. `admit_query`는 provider가 있는 vector 경로에서 한 번 호출된다. provider가 이미 absent이면 이 호출 없이 키워드로 간다. Wiki compile overlay도 같은 query admission을 사용한다. [resource_coordination.py:226](../../memvane/runtime/resource_coordination.py#L226), [resource_coordination.py:266](../../memvane/runtime/resource_coordination.py#L266), [selected_recall.py:67](../../memvane/recall/selected_recall.py#L67), [embed_resident.py:468](../../memvane/resident/embed_resident.py#L468), [wiki_compile_retrieval.py:415](../../memvane/wiki/compile/wiki_compile_retrieval.py#L415)
- 제품 sync는 vector acquire에서 `index_activity`를 한 번 거친다. `_selected_service`는 제품 기본 starter에서 socket을 probe하고 ready면 attach한다. 1277행 admission callback은 주입된 starter 경로에서만 전달되고 제품 attach에서는 실행되지 않는다. 같은 pass의 provider를 재사용하며, sealed spec이 현재 spec과 같으면 acquire 자체를 건너뛴다. 따라서 제품 sync는 연속 관측자 역할을 맡지 않는다. 이미 바인딩된 warm resident는 tick에서 cold admission을 건너뛴다. 정상 warm 운영에서도 최신 색인과 함께라면 query가 당시 유일한 index latch 관측자일 수 있다. resident는 등록된 cold load의 cheap check와 실제 launch 직전에 `default_admit`을 적용하고 거절 뒤 5초부터 다시 시도한다. 이는 다음 실행 가능 시각이며 probe와 스케줄 지연까지 포함해 7초 안의 실제 표본을 보장하지 않는다. 제보된 0.71은 index 상한 1.0에서 busy다. 당시 resident 등록·채택·attestation의 진행 지점은 미확정이다. [product_sync_worker.py:225](../../memvane/sync/product_sync_worker.py#L225), [product_sync_worker.py:1267](../../memvane/sync/product_sync_worker.py#L1267), [product_sync_worker.py:1482](../../memvane/sync/product_sync_worker.py#L1482), [resident_service.py:692](../../memvane/resident/resident_service.py#L692), [resident_service.py:1038](../../memvane/resident/resident_service.py#L1038), [resident_service.py:1355](../../memvane/resident/resident_service.py#L1355), [resident_service.py:1430](../../memvane/resident/resident_service.py#L1430)
- 학습용 `resource-recovery.json`도 같은 규칙을 사용한다. drain의 조건은 `clock() < deadline`이고 최대 60초다. drain이 새 busy 창을 시작하면 5초짜리 가짜 시계에서 표본 12개(0–55초), dispatch 0회, `paused:true`로 종료한다. 앞 실행의 관측이나 monitor 표본이 이어지면 회복할 수 있다. monitor는 표본과 `check` 뒤 5초를 쉰다. probe·check·스케줄 지연의 합이 2초를 넘으면 7초 간격을 넘긴다. 따라서 두 경로 모두 단독으로 연속 창을 보장하지 않는다. 운영의 project/global 미룸 전체가 latch에 의해 생겼는지는 미확정이다. [runtime_work.py:305](../../memvane/runtime/runtime_work.py#L305), [runtime_work.py:323](../../memvane/runtime/runtime_work.py#L323), [runtime_wake_policy.py:34](../../memvane/runtime/runtime_wake_policy.py#L34), [runtime_monitor.py:18](../../memvane/runtime/runtime_monitor.py#L18), [runtime_monitor.py:43](../../memvane/runtime/runtime_monitor.py#L43)

### B. 전역 wake가 삭제되는 경로와 프로젝트 handoff

1. `drain → wiring.global_selector → run_automatic_learning → run_wake → run_cycle`로 진입한다. 첫 미룸의 동일 키 delayed re-offer는 running 행의 revision을 바꾸므로 이전 ACK 뒤에도 남는다. 재실행에서 `eligible_projects → _inspect_namespace → project_scope.require`로 진입하면 `@prepared`의 checkpoint가 `Coordinator.step` 등에서 `ResourceDeferred`를 받을 수 있다. 이 타입은 `ValueError` 하위 클래스다. `_inspect_namespace`의 86행은 이를 `None`으로 바꾼다. 마지막 후보가 이렇게 빠지면 `_recover_without_projects`가 `no_eligible_projects`를 반환하고 `run_wake`가 ACK를 반환한다. 신규 revision이 없어서 drain이 기존 wake를 삭제한다. 이 분기에서는 `lastCheck`와 `global_jobs`를 갱신하는 학습 경로에 도달하지 않는다. 같은 호출문 근처의 `learning_profile.require`는 `@prepared`가 없으며, 이 재현의 preparation 진입점은 `project_scope.require`다. [resource_deferred.py:9](../../memvane/kernel/resource_deferred.py#L9), [project_scope.py:359](../../memvane/learning/context_learning/project_scope.py#L359), [learning_profile.py:263](../../memvane/learning/context_learning/learning_profile.py#L263), [runtime_admission.py:252](../../memvane/runtime/runtime_admission.py#L252), [runtime_admission.py:285](../../memvane/runtime/runtime_admission.py#L285), [global_selector_read.py:63](../../memvane/learning/context_learning/global_selector_read.py#L63), [global_selector.py:499](../../memvane/learning/context_learning/global_selector.py#L499), [global_selector.py:596](../../memvane/learning/context_learning/global_selector.py#L596), [global_selector.py:720](../../memvane/learning/context_learning/global_selector.py#L720), [runtime_work.py:370](../../memvane/runtime/runtime_work.py#L370)
2. 빈 프로젝트 목록에서 open apply journal이 있으면 `abandon_pending`은 포인터 게시 전에는 journal을 rejected로 닫고, 게시 후라면 incumbent를 복원한다. 목록의 거짓 음수가 기여자 철회로 바뀌는 경로다. 같은 누락은 게시 직전과 복구의 `verify_contributors`에도 영향을 준다. `collect_gold_cases`는 DB·I/O·값 오류에서 해당 namespace를 건너뛴다. 모두 누락되면 `no_new_gold`가 ACK되고, 일부 누락이면 부분 batch를 고를 수 있다. `_current_config`와 `_case_active`도 예외를 `None`/false로 바꾸므로 전역 판정 경계에서 함께 구분해야 한다. [global_selector.py:139](../../memvane/learning/context_learning/global_selector.py#L139), [global_selector.py:468](../../memvane/learning/context_learning/global_selector.py#L468), [global_selector_apply.py:434](../../memvane/learning/context_learning/global_selector_apply.py#L434), [global_selector_read.py:156](../../memvane/learning/context_learning/global_selector_read.py#L156), [shared.py:288](../../memvane/learning/context_learning/shared.py#L288), [shared_cases.py:76](../../memvane/learning/context_learning/shared_cases.py#L76)
3. 독립 합성 재현에서는 02:36+10,800초의 delayed wake가 저장되고 05:36에 `learning_deferred_inference`를 주입하자 wake 0행, 기존 schedule·job 값 그대로였다. 이번 작업에서도 격리된 synthetic queue·가짜 시각에서 scope 거절과 gold SQLite 오류를 각각 주입해 같은 결과를 확인했다. 운영 증상과 부합하는 삭제 경로다. 당시 실제 실행에 이 예외가 들어왔다는 라이브 증거는 없다. 별도 소멸 가능성도 있다. re-offer receipt가 거절·미등록인데 현재 실행이 ACK하거나, 등록 예외·`busy`·`apply_deferred` 등이 counted retry로 288회 누적되면 일반 cap에서 drop한다(최대 300초 backoff 기준 약 24시간). 기존 running 키는 큐 포화 속에서도 갱신할 수 있어서 포화만으로 해당 관측의 삭제를 설명할 수 없다. [global_selector.py:208](../../memvane/learning/context_learning/global_selector.py#L208), [global_selector.py:507](../../memvane/learning/context_learning/global_selector.py#L507), [runtime_work.py:154](../../memvane/runtime/runtime_work.py#L154), [runtime_work.py:348](../../memvane/runtime/runtime_work.py#L348), [runtime_wake_policy.py:31](../../memvane/runtime/runtime_wake_policy.py#L31), [runtime_wake_policy.py:220](../../memvane/runtime/runtime_wake_policy.py#L220)
4. 외부 발행 경로는 default-teacher 프로젝트의 `_global_handoff → handoff_from_project → schedule_if_needed`다. 이 흐름은 eligible 프로젝트·미소비 gold·family를 확인한 뒤 `schedule_due`를 부른다. `schedule_due`는 저장 시각을 비교할 뿐이고 `retry_at`을 읽는 제품 재조정 경로는 없다. load/CPU가 **0.8 초과 1.0 이하**면 runtime 공용 probe를 통과해도 default-teacher 프로젝트 worker가 202–205행에서 즉시 `deferred_resource`로 끝날 수 있다. scope grant, Teacher 대기, 포인터 복구도 381행의 handoff보다 앞선다. `_settle_owned`는 retry 시 자식의 crash budget인 `starts`를 0으로 돌려 재요청한다. runtime wake의 `attempts`를 직접 쓰지 않으며, 별도의 `worker_retry.again`과 runtime settlement가 회차를 센다. 따라서 `attempts=33`은 반복 미룸과 양립하나 그 수치로 당시 부하나 조기 반환 지점을 확정할 수 없다. 특히 제보된 index의 0.71은 그 불일치 구간 밖이다. [runtime_work.py:56](../../memvane/runtime/runtime_work.py#L56), [runtime_work.py:379](../../memvane/runtime/runtime_work.py#L379), [project_learning_setup.py:484](../../memvane/learning/project_learning_setup.py#L484), [project_worker.py:202](../../memvane/learning/context_learning/project_worker.py#L202), [shared_dispatch.py:264](../../memvane/learning/context_learning/shared_dispatch.py#L264), [shared_run.py:381](../../memvane/learning/context_learning/shared_run.py#L381), [global_selector.py:666](../../memvane/learning/context_learning/global_selector.py#L666), [global_selector_rules.py:151](../../memvane/learning/context_learning/global_selector_rules.py#L151)
5. 일반 오류는 1·2회 때 job `deferred`, cycle `failed`다. 현재 UI의 이력은 cycle을 읽으므로 이 일반 오류가 「자원 보류」로 표시된다는 의심은 기각한다. 실제 자원·우선 작업·명시적 trainer 양보(`ResourceDeferred` 분기는 332–335행)는 모두 cycle `deferred`라 같은 라벨을 쓴다. `_supersede_obsolete_jobs`는 `_record_activated`에서만 호출되고, 활성화 journal 정산 복구도 이 함수로 들어간다. 소비 등으로 ref가 더 이상 resumable하지 않은 행만 처리한다. 마지막 활성화가 없는 동안 batch id가 바뀌면 이전 deferred job을 정리할 별도 경로가 없다. [global_selector.py:259](../../memvane/learning/context_learning/global_selector.py#L259), [global_selector.py:283](../../memvane/learning/context_learning/global_selector.py#L283), [global_selector.py:416](../../memvane/learning/context_learning/global_selector.py#L416), [global_selector.py:442](../../memvane/learning/context_learning/global_selector.py#L442), [global_selector_read.py:192](../../memvane/learning/context_learning/global_selector_read.py#L192), [local_cycle.py:332](../../memvane/learning/context_learning/local_cycle.py#L332), [GlobalSelectorSection.tsx:17](../../ui/src/components/GlobalSelectorSection.tsx#L17)

### C. 전역 학습 시작 메모리

- 전역 `record_footprint(groot, policy['trainerArgv'], resources.get('peak_rss_mib'))`는 argv 리스트와 scalar 또는 `None`을 넘긴다. helper는 `policy` dict와 `observed_peak_rss_kib`·`resource_samples`가 든 dict를 받는다. 세 번째 인자의 `.get`부터 실패해 helper가 삼킨다. `LocalTrainer`가 실제 내보낸 키 그대로 `record(groot, policy, resources)`에 넘기는 경로가 필요하다. 이 결함으로 전역 trainer의 정상 완료가 전역 footprint를 남기지 않는다. 이미 유효한 footprint나 명시적 `adaptiveMemory`가 있는 입력에는 별도 분기가 있으므로 모든 경우에 cold 상한을 쓴다는 주장은 기각한다. [global_selector.py:323](../../memvane/learning/context_learning/global_selector.py#L323), [global_selector.py:338](../../memvane/learning/context_learning/global_selector.py#L338), [local_cycle.py:253](../../memvane/learning/context_learning/local_cycle.py#L253), [trainer_footprint.py:51](../../memvane/learning/context_learning/trainer_footprint.py#L51), [trainer_footprint.py:82](../../memvane/learning/context_learning/trainer_footprint.py#L82)
- 측정·adaptive profile이 없는 기본 승인 정책은 `maxRssMib=4096`과 `minAvailableMib=1024`를 더해 5,120MiB를 요구한다. 동일 머신의 available이 계속 약 3.7GB에 머문다면 첫 학습은 이 조건에서 계속 자원 미룸이다. 추가 운영 관측은 이 머신의 학습 측정 0건과 Selector 로드 측정만 보고한다. 그 관측에서 실제 trainer peak와 05:36의 가용량은 알 수 없다. 문서 예시 peak 1,945MiB도 headroom과 reserve를 더하면 3,942MiB여서 약 3.7GB를 넘는다. 현재 preflight는 비adaptive인 경우 관측 ready의 load·pressure·최소 1,024MiB만으로 진행하여 attempts를 올린다. 직후 `training(admission_view(...), report)`는 additive memory로 거절하고, 이 veto가 `_admit`에 도달하면 학습 latch도 pause한다. 같은 synthetic sample로 두 판정과 writer 인자 계약을 확인했다. [project_learning_setup.py:482](../../memvane/learning/project_learning_setup.py#L482), [global_selector.py:357](../../memvane/learning/context_learning/global_selector.py#L357), [global_selector.py:523](../../memvane/learning/context_learning/global_selector.py#L523), [resource_report.py:21](../../memvane/runtime/resource_report.py#L21), [resource_coordination.py:89](../../memvane/runtime/resource_coordination.py#L89), [learning README:52](../../memvane/learning/README.md#L52)

## admission 정책

- Query는 `admit_query`에서 fresh 관측으로 기존 startup/cleanup, 회수 가능 RSS와 index demand, load·memory·OS pressure를 한 번 확인한다. latch I/O는 0회다. resident cold start는 cheap check와 actual launch에서 각각 같은 index 배치 회복 규칙을 적용한다. warm attach는 기존 socket·증명 규칙을 따른다.
- **공유 학습 latch는 `_admit`의 같은 규칙을 쓴다.** drain과 monitor는 기존 `Coordinator.check(POLICY, report)`를 유지한다. 부모 `training`과 `TrainingGuard.step`도 같은 `resource-recovery.json`을 쓴다. fresh 표본으로 확인된 `load_per_cpu > 1.0` 또는 `os_memory_pressure`만 새 `paused:true` 기록이나 기존 거절 시각 갱신의 근거가 된다. `memory_reserve` 또는 1.0 이하의 개별 CPU 거절만 있으면 해당 작업을 미루고 공유 pause는 만들거나 연장하지 않는다. 현재 작업의 load 판정은 그 작업의 승인 상한을 사용한다. 낮은 개별 CPU 상한의 60초 wake 대기는 유지한다. CPU와 OS pressure는 검증된 원시 관측으로 판단한다. 공용 `ready:false` 하나로 CPU·OS 거절을 지우거나 stale/unknown 표본을 공유 거절로 기록하지 않는다. Sync와 resident는 별도의 index latch와 EMBED 정책을 사용한다. provider와 `_Preparation.checkpoint`의 borrowed·foreground·비foreground 호출은 현재 관측을 유지한다. [runtime_work.py:316](../../memvane/runtime/runtime_work.py#L316), [runtime_monitor.py:44](../../memvane/runtime/runtime_monitor.py#L44), [resource_report.py:21](../../memvane/runtime/resource_report.py#L21), [resource_coordination.py:243](../../memvane/runtime/resource_coordination.py#L243)
- 마지막 적격 거절부터 경과한 시간을 현재 승인 가능 표본과 함께 판단한다. 학습 calm은 `load_per_cpu <= min(maxLoadPerCpu, 1.0) × 0.65`다. index calm은 기존 EMBED 상한의 65%다. calm만 관측되면 5초를 적용한다. 이미 paused인 동안 기본 판정을 통과한 busy 표본은 drain·monitor를 포함한 어느 공통 호출에서도 sticky busy를 기록한다. 이후 calm이 와도 같은 거절 시각부터 60초까지 유지한다. 새 공유 veto는 새 창을 시작한다. 이 방식은 연속 표본 간격을 요구하지 않는다. 현재 표본은 기존 2초 이내여야 하며, 저장된 표본보다 먼저 찍혔거나 같은 timestamp인 관측은 회복을 갱신하거나 해제하지 않는다. 부팅 변경이나 수면·시계 변경으로 저장 경과를 검증할 수 없으면 첫 fresh good에서 새 창을 한 번 잡는다. [resource_coordination.py:226](../../memvane/runtime/resource_coordination.py#L226), [shared.py:143](../../memvane/learning/context_learning/shared.py#L143)
- **비용이 큰 cold start는 긴 공백 뒤 재확인한다.** 최근 index 거절로 paused이고 마지막 관측에서 300초를 초과한 cold start는 첫 fresh good으로 재확인 창을 연다. 기존 resident의 5초 재시도 tick이 그 창의 잔여 5초/60초 안에서 새 표본을 공급하며, attestation/Popen은 창을 통과한 뒤 실행한다. 보류마다 앞의 관측 기준점을 다시 잡지 않는다. 마지막 cold 표본이 300초 이상 멈춘 경우의 재확인은 resident의 CPU 실행 기회가 돌아온 뒤 진행한다. 이 300초 보호는 resident cold start에만 적용한다. 일반 sync/learning은 60초 cooldown 뒤 fresh 표본으로 판정한다.
- **회복 미룸은 일반 backoff를 쓰지 않는다.** 판정은 남은 기한을 함께 전달한다. `resource_recovery_hysteresis`는 전역 job의 10,800초 기한을 다시 쓰지 않고 해당 wake만 남은 5/60초 이내로 미룬다. 같은 이유로 프로젝트 train/evaluate는 `LearningQueue.defer`/evaluation defer의 일반 300초 대신 잔여 기한을 저장한다. claim의 시도 횟수는 기존 미실행 정산대로 돌려준다. 다음 fresh 표본에서 현재 hard 조건과 같이 재검증한다. 개별 CPU 거절에는 같은 wake/backoff 경로에서 60초를 적용한다. child가 step 거절을 기존 `trainer_failed:learning_yield`로 접어서 전달하면 종료 원인을 다시 추측하지 않고 동일 resume wake에 60초를 적용한다. [resource_coordination.py:479](../../memvane/runtime/resource_coordination.py#L479)
- 1.1.16 `paused:false`에는 현재 판정을 적용하고 `true`는 위 fallback 창을 사용한다. 잔여 `stable_since`는 마지막 거절을 증명하지 못한다. private regular JSON 손상은 현재 판정을 적용해 cache를 원자적으로 다시 만든다. 안전하지 않은 경로를 따라가거나 권한을 바꾸지 않는다. 진동 방지 상태를 읽거나 쓰지 못하면 진단을 기록한다. 현재 hard gate는 그대로 적용하고 resident는 안전하지 않은 파일에 손대지 않는 범위에서 기존 cold retry를 사용한다. startup/cleanup barrier의 실제 미해결 상태는 계속 veto한다. 기존 control lock 및 짧은 비차단 index 상태 갱신 구간에서 읽기·결정·atomic replace·부모 fsync를 수행한다.
- **dispatch는 실행할 단계의 기준만 확인한다.** Runtime의 1.0은 공용 dispatch 관측이다. `shared_dispatch._full_step`·`_training_step`은 기존 요청·settled 상태를 먼저 처리하고, 새 owned child를 띄울 때 프로젝트의 현재 load와 해당 단계에 필요한 최소 가용량을 같은 helper로 확인한다. 이 preflight보다 먼저 `starts`를 올리지 않는다. full worker는 Teacher 자체 정책을 적용한다. training-only worker는 준비·권한·포인터 복구 뒤 `_global_handoff`를 포함한 기존 분기를 다시 판단한다. `TRAINING_HANDOFF`는 Teacher 다음 단계라는 표지이므로 additive trainer reserve 적용 근거가 아니다. `run_training_pending`이 default-teacher 위임을 실제 선택하면 전역 예약을 실행한다. 실제 로컬 train/evaluate가 선택됐을 때만 해당 additive envelope를 검사한다. 전역 trainer는 전역 wake에서 자체 memory gate를 통과해야 한다. `globalSelector:false` 또는 일반 로컬 교육 경로도 실제 로컬 작업을 선택한 시점에 같은 gate를 탄다. [shared_dispatch.py:199](../../memvane/learning/context_learning/shared_dispatch.py#L199), [shared.py:375](../../memvane/learning/context_learning/shared.py#L375), [shared_run.py:300](../../memvane/learning/context_learning/shared_run.py#L300), [shared_run.py:366](../../memvane/learning/context_learning/shared_run.py#L366)
- **프로젝트의 preflight 미룸은 `WakeRetry`로 전달한다.** `wiring.learning`은 현재 `running`·`started` 외 status를 완료로 해석할 수 있다. 새 preflight는 `deferred_resource`를 이 bool 식에 넘기는 대신 typed retry로 반환한다. `wiring.learning`은 `learning_worker_step`의 typed 결과를 status 조회·maintenance와의 완료 결합 전에 그대로 반환하고, 여기에서 전파되는 알려진 `ResourceDeferred`도 같은 결과로 바꾼다. 기존 eligible/settled 판정은 selector maintenance도 완료한 경우에만 ACK한다. `wake_policy.settle`이 uncounted pending으로 정산하므로 revision을 잃거나 wake cap에 닿지 않는다. 전역 timer는 model-free 재조정을 하고, 실제 전역 `run_wake`의 compute gate와 `auto`의 공용 정책은 기존 경계에 둔다. [wiring.py:57](../../memvane/app/wiring.py#L57), [wiring.py:72](../../memvane/app/wiring.py#L72), [runtime_wake_policy.py:154](../../memvane/runtime/runtime_wake_policy.py#L154)
- **전역 preflight와 training은 같은 envelope를 쓴다.** 전역 anchor를 정한 뒤 한 번 선택한 `admission_view`로 preflight에서 additive fit을 판정한다. gate에 들어갈 때 fresh sample과 같은 view를 사용한다. scope·demand·우선 작업·리스·startup/cleanup은 실제 실행에서 다시 확인한다. 알려진 자원 veto는 job attempt의 이력을 만들기 전에 처리한다. 새 job이 아직 없으면 schedule로 재예약하고, 기존 job이 있으면 같은 id의 reason/due만 갱신한다. `_ensure_job_rows`를 admission 성공 뒤 trainer 동작 직전의 쓰기로 이동한다. model request의 identity와 실행 중 RSS 상한은 승인된 원 정책을 쓴다.
- **첫 학습 예산은 실측에서 정한다.** 동일 모델 SHA·trainer(실행 환경과 adapter 식별)·입력 view·device에서 대표 상한의 합성 gold로 한 학습 job을 완료한다. 제품의 128그룹 경계에서 yield하면 같은 job의 cursor로 다음 trainer 프로세스를 시작한다. 각 프로세스의 process-group 최고 RSS를 재고, 그중 최대치를 MiB로 올림해 `trainer_footprint.envelope`의 여유 규칙 `max(1024, ceil(1.5 × peak), ceil(peak) + 512)`을 적용한다. `estimateSource`에 측정 UTC 날짜·모델 SHA·프로세스당 그룹 상한·완료까지 시작한 프로세스 수를 기록한다. 원본 측정의 trainer·view·device·shape·guard 결과를 연결한다. 같은 식별자가 확인되는 전역·프로젝트에서 프로세스당 128그룹 이하인 경로에 이 값을 적용한다. system reserve는 승인된 정책대로 별도 합산한다.
- **측정과 완료 기준.** 분리된 개발 검증 환경에서 아래 명령을 실행한다. attestation은 실제 model/trainer를 확인한다. 제품 `VerifiedLayaTrainer`는 매 프로세스에서 coordinator `training`·상속 lease·`TrainingGuard`·RSS monitor(`require_monitor=True`)를 사용한다. 프로세스마다 cold load 또는 cursor 재개, optimizer 그룹 범위, 최종 artifact 저장 여부, 시작·종료와 유효 RSS 표본 2개 이상을 기록한다. 정상 완료와 artifact completion의 요청·파일 해시를 확인한다. 일치하는 승인 측정이 없는 기본 정책의 시작 예산은 5,120MiB다. 기존 예측 전용 `laya-load-footprint.json`, 호환성 smoke, 제품 watch를 지나지 않는 LP-2 값은 학습 측정의 근거에서 제외한다. [개발 자원 보호:102](../development-resource-safety.md#L102), [measure_admission_rss.py](../../memvane/learning/tests/model/measure_admission_rss.py)

  ```sh
  QMD_MEASURE_ADMISSION_RSS=1 npm run dev:guard -- --kind model-test --max-seconds 1800 -- node --test memvane/learning/tests/model/admission-rss.test.mjs
  ```

- **승인 실측.** 2026-12-14 UTC의 MPS 모델 시험(`model-test` passed, 86초)은 `tool-edit-8192-choice-v1`에서 합성 gold 128건, 건당 후보 3개, 총 192 optimizer 그룹을 완료한다. 첫 프로세스는 cold load 뒤 0→128 그룹에서 양보하며 최고 2,098,992KiB를 기록한다. 두 번째는 cursor를 재개해 128→192 그룹과 artifact 저장·검증을 마치며 최고 1,199,120KiB를 기록한다. 최대를 올림한 2,050MiB의 envelope는 3,075MiB이고 기본 reserve를 더한 시작 기준은 4,099MiB다. 모델 SHA, adapter SHA, runtime SHA, view, MPS가 일치하고 프로세스당 128그룹으로 제한된 학습만 이 값을 사용할 수 있다. 가용량 3,788MiB에서의 판정은 `memory_reserve`다. [trainer_footprint.py:52](../../memvane/learning/context_learning/trainer_footprint.py#L52)

  명령은 `QMD_LAYA_PYTHON`과 `QMD_LAYA_MODEL`이 설정된 격리 환경에서 실행한다. 전역 학습과 v2 프로젝트 학습은 `learning_control`을 전달해서 같은 cursor 경계를 사용한다. v2 승인 없이 실행되는 기존 `shared_train`의 trainer는 `learning_control`을 내리지 않는다. 이 실행과 직접 CLI 학습의 adapter guard 없는 분기는 128그룹을 넘길 수 있으므로 기존 5,120MiB 기준을 적용한다. [global_selector.py:314](../../memvane/learning/context_learning/global_selector.py#L314), [automatic_staging.py:250](../../memvane/learning/context_learning/automatic_staging.py#L250), [shared_train.py:221](../../memvane/learning/context_learning/shared_train.py#L221), [adapter.py:476](../../memvane/learning/context_learning/adapter.py#L476), [training_cursor.py:154](../../memvane/learning/context_learning/training_cursor.py#L154)

- **첫 성공 이후와 초과 대응.** 검증된 `trained` 응답과 artifact 확인 뒤 `record(groot, policy, resources)`로 해당 설치·측정 식별자의 최대 raw peak를 기록한다. 프로젝트·전역 모두 최초 실측과 설치별 실측 중 큰 값으로 갱신한다. **raw peak가 승인 RSS 상한 이하면** 시작 예산은 `min(maxRssMib, envelope(peak)) + reserve`다. 여유분 때문에 estimate가 상한을 넘으면 상한을 적용하고 진단에 clipping 여부를 남긴다. 예를 들어 raw 3,000MiB와 여유 포함 4,500MiB에서 승인 상한이 4,096MiB면, reserve 1,024MiB를 더한 5,120MiB가 시작 기준이다. **raw peak 자체가 승인 상한을 넘은 것이 확인되면** 같은 정책·shape 자동 시작을 차단하고, 중단·cleanup 결과와 확인한 peak를 남긴다. 실패 중 관측된 peak는 성공 footprint의 근거에서 제외한다. 검증한 작은 shape 또는 재승인된 예산으로 다시 판정한다. 시작 추정값은 실행 ceiling과 요청 identity를 바꾸지 않는다. [trainer_footprint.py:29](../../memvane/learning/context_learning/trainer_footprint.py#L29), [trainer_footprint.py:82](../../memvane/learning/context_learning/trainer_footprint.py#L82), [test_context_learning_footprint_admission.py:104](../../memvane/learning/tests/unit/test_context_learning_footprint_admission.py#L104)
- **가드의 범위.** `max_rss_mib`는 관측된 프로세스 그룹 RSS가 ceiling을 넘으면 정리 경로로 보낸다. OS watch는 압력/가용량과 소유 process를 감시하고, `TrainingGuard.step`은 새 compute 단계 직전에 fresh OS 상태·demand·승인 policy와 실제 올린 모델의 credit을 다시 확인한다. 샘플 사이의 짧은 spike, step 사이/초기 load·allocator 내부, process group 밖이나 별도 GPU 메모리, OS가 먼저 OOM 처리하는 경우에는 peak를 놓치거나 중단이 늦을 수 있다. 자체 관측 최고치에 여유분·shape 검증·모니터 부재 시 중단을 함께 적용한다. [global_selector.py:247](../../memvane/learning/context_learning/global_selector.py#L247), [local_cycle.py:267](../../memvane/learning/context_learning/local_cycle.py#L267), [local_cycle.py:348](../../memvane/learning/context_learning/local_cycle.py#L348), [training_watch.py:22](../../memvane/learning/context_learning/training_watch.py#L22), [resource_coordination.py:470](../../memvane/runtime/resource_coordination.py#L470)

## 전역 job과 wake의 재조정

1. **조회 결과의 근거를 보존한다.** Worker의 eligibility·gold·기여자 재검증은 확인된 비대상과 확인을 마치지 못한 대상을 구분한다. `ResourceDeferred`는 `ValueError`보다 먼저 처리해서 원래 reason/report를 넘긴다. 일시 DB·I/O·inventory 오류도 같은 재시도 경로에 싣는다. `_target_family` 포인터 읽기, `_current_config`, `_case_active`의 아래쪽 읽기 오류까지 전역 경로에 전달한다. inventory 상한에서 잘린 namespace는 철회 근거로 사용하지 않고 열린 apply의 contributor는 ref로 직접 확인한다. 기존 dashboard·recall 조회의 best-effort 읽기 계약에는 이 strict 경로를 적용하지 않는다. 관련 namespace를 확인할 수 없으면 해당 batch의 신규 선택·활성화·폐기를 미룬다. 다른 family임이 확인된 namespace만 현재 후보 판정에서 제외할 수 있다. 성공한 완전 조회만 `no_eligible_projects`·`no_new_gold`로 끝낼 수 있다. journal 폐기에는 기존 journal의 실제 contributor의 철회 증거가 필요하다. 빈 목록 한 개로 포인터를 되돌리지 않는다. 회전의 `rotation_membership` 조회 오류는 기존 `rotate_quietly` 경계로 전파해 삭제 0건을 유지한다.
2. **미룸은 원장 또는 동일 revision에 남는다.** 전역 handler(`run_wake`)는 다음 기한을 원장에 쓴 pass를 ACK하고, 원장을 쓰지 못한 pass만 `WakeRetry`(`global_ledger_unwritable`)로 같은 revision을 살린다(아래 「R」). 프로젝트 `wiring.learning`은 현재 bool의 완료/종결과 구분되는 `WakeRetry` 결과를 `runtime/types.py`에서 전달한다. `wake_policy.settle`이 이를 bool·일반 cap보다 먼저 처리해 `count=0`으로 정산한다. 거절/경합/일시 apply 미룸은 정해진 유한 간격으로 한 건만 재시도한다. runtime wake revision을 대조해서 claim한 행에만 due/attempts/reason을 쓰고, 새 revision은 그 값을 모두 보존하며 running에서 pending으로만 복원한다. 일반 예외와 다른 wake에 대한 cap은 계속 적용한다. job의 실제 학습 실패 한도도 유지한다.
3. **원장 시계가 실행 기한이다.** `global_jobs.retry_at`과 pending journal, job이 없을 때의 `nextCheckAtEpoch`가 실행 의무를 정한다. 10,800초는 새 gold cadence와 실제 trainer 오류의 재시도에 적용한다. due의 확인 실패·일시 preflight 스파이크는 원장에 그 재시도 지연(60·300초) 이상의 보류(`global_wake_holds`) 또는 정확한 회복 잔여 시간을 남긴다. apply 경합·회복 대기는 60초 뒤, 부족이 계속 확인되는 cold memory는 최대 300초 뒤 다시 검사하며 적용 자체의 검증 실패 누계는 기존 journal 한도로 종결한다. 기존 open job의 학습 due·attempts·failures·receipt·pointer는 그대로다. 일반적 resource 미룸이 3시간을 새로 밀거나 monitor가 5초마다 동일 apply를 재실행할 경로를 막는다. wall이 역행해 저장된 due가 정책의 최대 미래 간격보다 멀면 해당 UTC due만 `now + interval`로 한 번 당겨 저장한다. 회복 cache 시계와 wake backoff는 monotonic을 사용한다. 재부팅에서 플랫폼 `st_dev`가 달라져도 기존 job/schedule의 경로와 권한·내용을 검증해 회수하고, 전 실행의 flock은 재사용하지 않는다.
4. **model-free 복구와 기동을 분리한다.** 기존 timer가 `global-selector.lock`을 비차단으로 잡아 고정 코드 정규화, journal/receipt 보호, 원장 due 확인만 한다. 유효성을 확인하기 위해 모델 hash·적용·eligibility가 필요한 일은 compute admission을 거친 `run_cycle`에서 처리한다. timer의 점검은 원장 기한이 지났을 때만 지금 실행 행을 `if_missing`으로 insert한다. running 포함 기존 행이 있거나 전역 실행 lock이 걸려 있으면 offer/revision 변경을 하지 않는다(v1.1.16 writer가 남긴 미래 delayed 행만 지금으로 당긴다). primary와 overflow가 가득 차면 원장 기한을 그대로 두고 timer의 다음 15초 tick에서 다시 확인한다.
5. **기동 힌트와 예약 시각은 짧은 락 하나로 직렬화한다.** 기존 owner-private `global-schedule.json`에 `reconcilePending`을 유지하고, 이 파일의 모든 read-modify-write에 별도 `global-schedule.lock`을 비차단으로 사용한다. 현재 `schedule_if_needed`는 schedule 읽기와 wake 등록을 하고, `write_schedule`은 락 없이 이전 파일을 읽어 덮어쓴다. 새 코드의 handoff 예약, apply/학습 완료 기록, timer idle 처리 모두 같은 메타데이터 writer를 사용한다. 학습 전역 락은 이 경로의 선행 조건이 아니다. 현재 전역 owner나 apply lock을 이미 보유한 경로는 짧은 락을 한 방향으로만 요청하며, 짧은 락 안에서 학습·apply·queue owner lock을 기다리거나 eligibility·trainer·artifact 검증을 하지 않는다. 최신 schedule을 읽고 변경 필드만 합친다. 점검 기한은 기존의 더 이른 의무를 덮어쓰지 않으며, 명시적 해제만 `nextCheckAtEpoch`를 비운다. [global_selector.py:649](../../memvane/learning/context_learning/global_selector.py#L649), [global_selector.py:666](../../memvane/learning/context_learning/global_selector.py#L666), [global_selector_apply.py:595](../../memvane/learning/context_learning/global_selector_apply.py#L595)

   같은 파일의 `scheduleSeq`는 성공한 메타데이터 쓰기마다 1 증가한다. 1.1.16의 필드 없음만 0에서 시작한다. 값이 손상되거나 읽히지 않으면 해제를 미루고 기존 의무를 다시 확인한다. handoff가 같은 기한을 게시해도 새 요청의 seq를 증가시킨다. gold 스캔 전에 seq를 읽고, B23의 gold 0과 B46의 활성화 뒤 잔여 gold 0을 처리할 때 짧은 락 안에서 현재 seq와 대조한다. 일치할 때만 그 스캔에 근거해 `nextCheckAtEpoch` 해제와 idle 판정을 쓴다. 달라졌으면 파일·seq·wake를 그대로 두고 겹친 handoff의 기한에 다시 처리한다. 잔여 gold가 있는 경우에도 더 이른 예약은 보존한다.

   새 job·apply intent 또는 점검 기한을 게시하는 writer는 이 짧은 락에서 pending을 먼저 영속화한다. timer가 idle을 쓸 때는 기존 순서대로 `global-selector.lock`을 `LOCK_NB`로 획득해 idle 판정과 짧은 스케줄 쓰기가 끝날 때까지 유지한다. `run_cycle`이 보유하고 있거나 의무 존재를 확인하지 못하면 clear 없이 돌아간다. 전역 실행 경합이 없는 hook·resident는 기존 schedule snapshot과 timer lease로 기동을 판단한다. idle의 false에서는 timer spawn 0회다. 1.1.16은 첫 off-hook 확인에서 필요한 wake만 원래 기한으로 재조정한다.

   활성화 직전에는 기존 `nextCheckAtEpoch`에 후속 확인이 가능한 현재 기한을 남긴다. 더 이른 기한은 그대로 둔다. 이 기록은 journal과 row가 모두 종결된 뒤 프로세스가 멈춰 lock이 풀려도 잔여 gold 확인을 깨운다. 별도 상태 파일 없이 기존 pending·due와 `scheduleSeq`를 사용한다. 정상 후속 확인이 끝나면 같은 seq일 때 기한을 해제하거나 다음 점검 시각으로 바꾼다.
6. **옛 행은 actual evidence를 확인한 뒤 정리한다.** 첫 admitted pass에서 모든 열린 옛 id의 `cycles/<id>/train.json`과 `candidate.artifact`, DB trained evidence·열린 apply journal을 현재 batch 선택 전에 대조한다. DB가 `queued`/ `deferred`여도 검증된 receipt는 같은 id로 복원한다. artifact·receipt 읽기 오류나 확인되지 않은 재개 증거는 처리 대기다. evidence가 명백히 없고 완전한 사용자 범위 확인으로 대체·소비·철회가 증명될 때만 이전 행을 닫는다. 확정 전까지 rotation은 열린 journal·완료 receipt의 참조를 보호하며 확인할 수 없는 증거는 삭제 계획을 보류한다. 불명확한 inventory는 보호를 유지한다. timer의 모델 없는 원장 확인과 `run_cycle`의 처리 상태는 전역 lock으로 보호한다. 예약 메타데이터 writer와 handoff는 별도 짧은 락을 따르고, queue 트랜잭션은 handler 진입 전에 닫는다. 1.1.16의 기동 힌트가 없어도 model-free 점검이 기존 wake가 없는 열린 의무를 그 기한에 지금 실행 행으로 등록한다. 미래 기한은 큐에 두지 않는다. timer가 새 검증 pass를 앞당기지 않는다. 옛 행의 대체 판정은 다음 정상 compute admission과 기한을 통과한 pass에서 수행한다. UI 이력은 `ORDER BY started_at DESC, rowid DESC`로 읽는다. 실제 저장 시각이 같을 때만 일반 SQLite rowid 테이블의 현재 DB 삽입 순서를 보조 기준으로 쓴다. 재작성된 DB 사이에 rowid 순서를 약속하지 않으며, 소비는 id/evidence key로 판단한다. [global_selector_read.py:202](../../memvane/learning/context_learning/global_selector_read.py#L202), [global_selector.py:92](../../memvane/learning/context_learning/global_selector.py#L92), [global_selector.py:409](../../memvane/learning/context_learning/global_selector.py#L409)
7. **활성화 이후 정산은 apply 예외 경계 밖에서 수행한다.** 현재 `_finish_committed`는 journal이 activated가 된 뒤 `on_activated`를 호출하고 그 반환값을 읽지 않는다. 그 안의 `_record_activated` schedule 락 오류는 `apply_candidate:573`에 걸려 `apply_blocked`로 오분류될 수 있다. 전역 정상 apply와 `_resume_pending_commit` 모두 `_execute_cycle_locked`로 적용 결과를 반환한 뒤 기존 `_reconcile_activated_journal`로 DB 적용·소비를 정산한다. `_record_activated`에는 SQL 정산만 남긴다. lastTrained/다음 점검 쓰기와 활성화 뒤 새 gold 스캔은 그 후속 단계에서 실행하고 스캔 전 seq로 해제한다. 짧은 락 경합·일시 SQLite 오류는 이 단계에서 `WakeRetry`로 반환한다. 이미 게시된 포인터와 activated journal은 보존하고, 다음 wake는 같은 journal의 idempotent 정산과 잔여 gold 검사부터 시작한다. 이 경로에서 가짜 `apply_blocked`·일반 실패 증가·ACK·재학습은 0이다. [global_selector.py:283](../../memvane/learning/context_learning/global_selector.py#L283), [global_selector.py:442](../../memvane/learning/context_learning/global_selector.py#L442), [global_selector.py:596](../../memvane/learning/context_learning/global_selector.py#L596), [global_selector_apply.py:403](../../memvane/learning/context_learning/global_selector_apply.py#L403), [global_selector_apply.py:573](../../memvane/learning/context_learning/global_selector_apply.py#L573)
8. **프로젝트 위임의 미완료도 재시도한다.** `handoff_from_project`와 `_global_handoff`는 `busy`·`deferred_resource`를 유지하고 `ResourceDeferred` 또는 일시 SQLite 경합은 기존 `RETRY`에 속하는 `deferred_resource`로 반환한다. 증명된 no-gold/no-eligible 결과만 `global_selector_idle`을 받는다. 프로젝트 worker에는 기존 cycle 결과로 전달해 `_settle_owned`의 training-only 재시도 경로를 사용하고, 완료한 Teacher를 다시 실행하거나 위임 과정에서 로컬 trainer를 시작하지 않는다. [global_selector.py:688](../../memvane/learning/context_learning/global_selector.py#L688), [shared_run.py:300](../../memvane/learning/context_learning/shared_run.py#L300), [runtime/types.py:49](../../memvane/runtime/types.py#L49), [project_worker.py:255](../../memvane/learning/context_learning/project_worker.py#L255), [shared_dispatch.py:264](../../memvane/learning/context_learning/shared_dispatch.py#L264)
9. **현재 상태와 학습 이력을 구분한다.** 이전 표시의 `deferred`는 cycle의 `failed` 우선, cycle의 `deferred`면 고정 reason으로 분류한다. 예전 failures가 양수라도 그 이후 자원 미룸을 실패로 바꾸지 않는다. 모르는 reason은 상태 확인 대기로 읽는다. job·cycle 상태 전환은 한 SQL 트랜잭션이다. UI의 이력에는 안전한 사건 분류만 노출한다. 조회 성공 후 wake가 없으면 job의 라벨과 원장의 재시도 시각(재시도 job), 「점검 예약됨」(즉시 실행할 job)을 보이고, 조회 오류면 「대기열 확인 불가」로 표시한다.

| 사건 | job / cycle | failures | UI | 다음 실행 |
| --- | --- | --- | --- | --- |
| 실제 load·memory·OS pressure·회복 대기 | `deferred_resource` / `deferred_resource` | 유지 | 자원 보류 | 원장 due에 1건 |
| 우선 색인·foreground demand·compute 경합·명시적 trainer yield | `deferred_priority` / `deferred_priority` | 유지 | 우선 작업 대기. 경합·양보는 세부 코드로 표시 | 원장 due에 1건 |
| 정리/관측/등록 상태를 판정할 수 없는 일시 장애 | `deferred_recovery` / `deferred_recovery` | 유지 | 상태 확인 대기 | 원장 due에 1건 |
| 일반 학습 오류 1·2회 | `retry_failed` / `failed` | +1 | 학습 실패 · 재시도 대기 | 원장 due에 1건 |
| 일반 학습 오류(`trainer_os_error:<errno>` 포함) 3회 | `blocked` / `failed` | +1 | 학습 중단 | block의 `updated_at`+1일에 `queued`로 재개(failures 0, attempts 유지). 그때까지 compute wake 0, 재개 시각에 점검이 지금 실행 wake 1건을 등록. batch가 소비됐거나 활성 family가 아니면 재개 0 |
| attempts 30회 도달 뒤의 학습 오류 3회, apply 차단, 메모리 상한 fence | `blocked` / `failed` 또는 `rejected` | 학습 오류만 +1 | 학습 중단·적용 차단·메모리 상한 초과 | 0건(종결). 새 gold는 다른 batch로 학습 |
| 이전 지연 batch가 대체되거나 소비·철회됨, 활성 family가 아닌 열린 job·재개 대기 block | `superseded` / `rejected` | 유지 | 대체됨 | 0건 |

학습 오류의 block은 원인 해소를 직접 관측하지 않는다. 하루 뒤 같은 batch를 다시 학습해 해소 여부를 확인한다. 그 사이 선택이 정확히 그 batch를 다시 만들 때만 그 키를 빼고 다음 batch를 고른다. 새 gold가 들어와 batch가 달라지면 block된 키도 새 batch에 섞여 학습되고, 그 batch가 적용되면 block 행은 소비되어 재개하지 않는다. `attempts`는 실제 trainer 시도만 센다. yield·자원 미룸은 시작에서 더한 1을 돌려준다. `attempts`가 30에 닿은 batch의 block과 apply 차단·fence는 재개하지 않는다(`trainer_attempts_exhausted`). 1.1.16 writer의 학습 오류 block도 같은 규칙으로 `updated_at`+1일에 재개하고, attempts가 30 이상이면 재개하지 않는다.

다음 깨움 시각은 `global_selector_wake.next_due` 한 곳이 정한다. 열린 journal은 즉시다. 열린 job이 있으면 다음 pass가 재개할 job(trained 우선, 없으면 가장 최근)의 `retry_at`을 쓴다(queued·trained는 즉시, 철회 확인 보류는 그 기한). 더 오래된 열린 job은 그 pass가 supersede하므로 기다리지 않고, `nextCheckAtEpoch`는 그 job을 연 pass가 남긴 힌트라 무시한다. 열린 일이 없으면 재개 대기 block의 `updated_at`+1일과 scan 의무 `nextCheckAtEpoch` 중 이른 값을 쓴다. 다른 family 행, 소비된 batch, 종결 행은 의무가 없다. 활성 family는 포인터가 있으면 포인터의 family, compute pass에서는 inventory 첫 프로젝트의 family다. wall이 역행해 기한이 정책 간격(열린 job·scan 3시간, 재개 1일)보다 멀면 `now`+간격으로 한 번 당겨 저장한다. pass가 기한이 지난 의무를 남기고 끝나면 그 의무의 보류(`global_wake_holds`)가 기한을 뒤로 미룬다(아래 「R」). 큐에는 미래 기한을 두지 않고 점검이 기한에 지금 실행 wake를 넣으며, 점검은 역행 clamp 말고는 `nextCheckAtEpoch`를 고쳐 쓰지 않는다. compute pass는 활성 family가 정해지면 다른 family의 열린 job과 재개 대기 block을 supersede하고, supersede한 job의 commit 전 journal은 `superseded`로 닫는다. inventory는 256개 경계 안의 eligible 프로젝트에 열린 journal·열린 job의 기여자를 strict 직접 검사로 더한다. 기여 namespace 경로가 정상 namespace 디렉터리가 아니면(부재·파일·symlink·권한 오류) `_inspect_namespace`가 `None`으로 보고 철회로 분류하고, trained 증거가 있는 batch는 3시간 뒤 같은 관측일 때 닫는다. UI는 block을 「학습 중단」으로 표시하고, 재개할 block이면 재개 예정 시각을 함께 보인다.

## 상태 조합과 회귀 시험

### A. 표본과 latch — 480칸

아래 48행 × 호출자 5종 × 초기 writer 2종이다. writer는 새 코드와 `v1.1.16`을 뜻한다. `없음`은 각 writer가 아직 만들지 않은 빈 fixture, `손상`은 해당 writer가 만든 private 파일에 잘림을 주입한 fixture다. 모든 표본은 별도 표의 예외를 제외하면 fresh이고 startup/cleanup·권한·lease·pressure 조건을 통과한다. calm은 index 상한 또는 학습의 `min(maxLoadPerCpu, 1.0)`의 65% 이하이고, busy는 그 경계를 넘으면서 현재 작업의 load 판정을 통과한 경우다. 초과는 현재 작업의 load 상한 초과다. 메모리는 각 호출의 정책·회수량을 반영한 reserve+additional 판정이다. 간격은 상호 관측된 마지막 표본과의 차이다. 창 없는 상태에서 두 간격은 같은 최초 판정을 낸다.

| 코드 | 이번 판정·상태 | 동일한 자원 표본을 다시 넣을 때 | 회귀 시험과 단정 |
| --- | --- | --- | --- |
| P | 통과 1회. query의 latch 읽기/쓰기 0회, 배치의 없거나 열린 latch는 그대로 | 다음도 통과 | `test_admission_passes_current_observation[A-ID, caller, writer]` — ready 2회와 latch 바이트 동일. query는 latch read를 호출하면 시험 실패 |
| PR | 통과 1회, 손상된 private regular latch를 `paused:false`로 1회 교체 | 다음도 통과, 추가 교체 0회 | `test_admission_repairs_corrupt_cache_on_pass[A-ID, caller, writer]` — 통과 2, 교체 1 |
| FC / FM / FCM | CPU 초과 / 메모리 부족 / 둘 다로 미룸 1회. 둘 다면 판정 사유는 선행 `cpu_pressure`. query 쓰기 0. sync·resident cold start는 마지막 거절 기록. 학습 A 칸은 공통 1.0 이하의 개별 load·memory veto여서 cache 쓰기 0. 1.0을 넘는 공통 CPU veto와 OS pressure는 W09·W21에서 확인 | 같은 hard veto의 표본은 계속 안전하게 거절한다. 회복 가능한 첫 표본은 P 또는 적격 거절 시각에 따른 C5/B60으로 판정한다 | `test_admission_hard_veto_then_recovers[A-ID, caller, writer]` — ready=false 2회, CPU/메모리 사유 2개, 회복 뒤 ready=true와 최종 latch 확인 |
| C5 | 마지막 공유 거절에서 현재 calm 표본까지 5초 미만이면 미룸, 5초부터 통과 | ≤7초 표본은 5초 경계에서 해제, >7초면 다음 8초 표본에서 해제 | `test_admission_recovery_calm_uses_fresh_sample[A-ID, caller, writer]` — 재사용한 관측은 경과 0, ≤7초는 +4/+5/+7, >7초는 +8 첫 fresh 관측 판정, 종료 `paused:false` |
| B60 | 회복 중 승인 가능 busy 표본 이후 calm도 마지막 공유 거절+60초까지 미룸. 60초와 현재 승인 조건을 모두 충족하면 통과 | ≤7초 표본은 60초에 해제, >7초(8초씩)는 64초에서 해제 | `test_admission_recovery_busy_progresses_across_gaps[A-ID, caller, writer]` — 5초 간격이면 미룸 12 및 통과 1, 8초 간격이면 미룸 8 및 통과 1, 마지막 latch false |

`C5/B60`의 0초 fixture는 공유 거절 직후 첫 good 표본 또는 1.1.16의 `paused:true`를 처음 읽은 표본이다. 유효한 마지막 거절 시각이 있으면 첫 good 표본에서도 그동안 흐른 시간을 센다. 표의 learning load·memory veto는 OS pressure 정상인 개별 정책 조건이다. 공유 OS/CPU veto, sticky busy와 지연된 첫 good은 W09·W21·W22와 C01–C05가 확인한다. 항목별 파라미터 이름은 표의 A-ID, 호출자, writer로 고정한다. 각 호출자는 자기 경계로 판정한다: recall은 `selected_recall._make_vector_source`와 키워드 fallback(같은 입력의 `v1.1.16` 실행 결과와 대조), resident는 `Service._load_attested`, sync는 `index_activity`, 프로젝트 학습은 실제 `run-project` worker pass, 전역 학습은 `_check_idle_and_resources`·`training`·`_defer_before_start`다(`test_admission_matrix_1117`·`test_admission_matrix_learning_1117`). sync와 전역은 P·FC·FM·C5·B60 대표 칸(A01·A05·A02·A13·A15, 현재 writer)을 실제 `sync.run`과 `run_cycle`로 한 번 더 확인한다(`SyncAdmissionEntry`·`GlobalAdmissionEntry`). FC/FM 뒤 첫 회복 표본(+1초)은 recall이 통과, index 호출자는 방금 기록한 거절 시각으로 미룸, 학습 호출자는 개별 veto를 기록하지 않아 통과하되 `v1.1.16` paused latch는 anchor가 없어 그 표본에서 창을 새로 시작해 미룬다. 미룸 부작용은 recall 키워드 응답 1·임베딩 0·admission 경계에서 새 wake 0(키워드 응답의 기존 provider fallback `pull_due`는 1.1.16과 같은 별도 경로이며 그 개수도 1.1.16과 같다), resident load 0·기존 채택 재시도 1, sync 대상 재시도 1, 프로젝트 learning worker 재시도 1, 전역 canonical wake 또는 원장 복구 의무 1이다. 전역 preflight에서 batch admission까지 아직 도달하지 않았으면 schedule에서 그 의무를 복구한다. 어느 호출자도 admission 미룸으로 실제 작업 실패 횟수를 늘리지 않는다.

| ID | 간격 | 부하 | 메모리 | latch | Recall | Resident 기동 | Sync | 프로젝트 학습 | 전역 학습 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A01 | ≤7s | calm | 충분 | 없음 | P | P | P | P | P |
| A02 | ≤7s | calm | 부족 | 없음 | FM | FM | FM | FM | FM |
| A03 | ≤7s | busy | 충분 | 없음 | P | P | P | P | P |
| A04 | ≤7s | busy | 부족 | 없음 | FM | FM | FM | FM | FM |
| A05 | ≤7s | 초과 | 충분 | 없음 | FC | FC | FC | FC | FC |
| A06 | ≤7s | 초과 | 부족 | 없음 | FCM | FCM | FCM | FCM | FCM |
| A07 | ≤7s | calm | 충분 | false | P | P | P | P | P |
| A08 | ≤7s | calm | 부족 | false | FM | FM | FM | FM | FM |
| A09 | ≤7s | busy | 충분 | false | P | P | P | P | P |
| A10 | ≤7s | busy | 부족 | false | FM | FM | FM | FM | FM |
| A11 | ≤7s | 초과 | 충분 | false | FC | FC | FC | FC | FC |
| A12 | ≤7s | 초과 | 부족 | false | FCM | FCM | FCM | FCM | FCM |
| A13 | ≤7s | calm | 충분 | true | P | C5 | C5 | C5 | C5 |
| A14 | ≤7s | calm | 부족 | true | FM | FM | FM | FM | FM |
| A15 | ≤7s | busy | 충분 | true | P | B60 | B60 | B60 | B60 |
| A16 | ≤7s | busy | 부족 | true | FM | FM | FM | FM | FM |
| A17 | ≤7s | 초과 | 충분 | true | FC | FC | FC | FC | FC |
| A18 | ≤7s | 초과 | 부족 | true | FCM | FCM | FCM | FCM | FCM |
| A19 | ≤7s | calm | 충분 | 손상 | P | PR | PR | PR | PR |
| A20 | ≤7s | calm | 부족 | 손상 | FM | FM | FM | FM | FM |
| A21 | ≤7s | busy | 충분 | 손상 | P | PR | PR | PR | PR |
| A22 | ≤7s | busy | 부족 | 손상 | FM | FM | FM | FM | FM |
| A23 | ≤7s | 초과 | 충분 | 손상 | FC | FC | FC | FC | FC |
| A24 | ≤7s | 초과 | 부족 | 손상 | FCM | FCM | FCM | FCM | FCM |
| A25 | >7s | calm | 충분 | 없음 | P | P | P | P | P |
| A26 | >7s | calm | 부족 | 없음 | FM | FM | FM | FM | FM |
| A27 | >7s | busy | 충분 | 없음 | P | P | P | P | P |
| A28 | >7s | busy | 부족 | 없음 | FM | FM | FM | FM | FM |
| A29 | >7s | 초과 | 충분 | 없음 | FC | FC | FC | FC | FC |
| A30 | >7s | 초과 | 부족 | 없음 | FCM | FCM | FCM | FCM | FCM |
| A31 | >7s | calm | 충분 | false | P | P | P | P | P |
| A32 | >7s | calm | 부족 | false | FM | FM | FM | FM | FM |
| A33 | >7s | busy | 충분 | false | P | P | P | P | P |
| A34 | >7s | busy | 부족 | false | FM | FM | FM | FM | FM |
| A35 | >7s | 초과 | 충분 | false | FC | FC | FC | FC | FC |
| A36 | >7s | 초과 | 부족 | false | FCM | FCM | FCM | FCM | FCM |
| A37 | >7s | calm | 충분 | true | P | C5 | C5 | C5 | C5 |
| A38 | >7s | calm | 부족 | true | FM | FM | FM | FM | FM |
| A39 | >7s | busy | 충분 | true | P | B60 | B60 | B60 | B60 |
| A40 | >7s | busy | 부족 | true | FM | FM | FM | FM | FM |
| A41 | >7s | 초과 | 충분 | true | FC | FC | FC | FC | FC |
| A42 | >7s | 초과 | 부족 | true | FCM | FCM | FCM | FCM | FCM |
| A43 | >7s | calm | 충분 | 손상 | P | PR | PR | PR | PR |
| A44 | >7s | calm | 부족 | 손상 | FM | FM | FM | FM | FM |
| A45 | >7s | busy | 충분 | 손상 | P | PR | PR | PR | PR |
| A46 | >7s | busy | 부족 | 손상 | FM | FM | FM | FM | FM |
| A47 | >7s | 초과 | 충분 | 손상 | FC | FC | FC | FC | FC |
| A48 | >7s | 초과 | 부족 | 손상 | FCM | FCM | FCM | FCM | FCM |

### W. Latch 중단과 필수 veto — 24칸

| ID | 입력·중단 | 복구 관측과 기대 상태 | 회귀 시험 |
| --- | --- | --- | --- |
| W01 | sync가 새 hard 거절 상태를 쓰기 직전에 죽음 | 이전 파일 그대로. 같은 hard 표본은 거절 1회 및 paused 1개, 거절 시각 기준으로 회복 | `test_index_crash_before_latch_set_refuses_current_pressure` — 중단 직후 파일 0, 재관측 veto 1 뒤 paused=true, +5초 승인 |
| W02 | sync가 hard 거절의 atomic replace·fsync 뒤에 죽음 | paused 1개. 마지막 거절부터 5초/60초가 지난 fresh 표본에서 통과 1회 | `test_index_crash_after_latch_set_reuses_pause` — 저장된 rejected_at=1,000과 +8초 승인, paused=false |
| W03 | 프로젝트 trainer의 approved clear 쓰기 전 중단 | 같은 부팅의 이미 경과한 창은 유효. 다음 fresh 표본에서 1회 통과하고 false 1개 | `test_learning_crash_before_clear_reapplies_transition` — 실제 `owner.training` 경로에서 중단 시 paused=true, +6초 승인 뒤 paused=false |
| W04 | 전역 trainer의 approved clear replace·fsync 뒤 중단 | 다음 fresh 표본은 즉시 통과 1회. 같은 전역 job과 wake는 B03 경로로 복구 | `test_global_crash_after_clear_keeps_open_latch` — 중단과 다음 trainer lease 모두 paused=false |
| W05 | index replace 직후, 부모 fsync 전 중단 | old/new 두 이미지 각각에서 fresh good은 최대 한 회복 창 뒤 통과. 부분 JSON 0개 | `test_index_latch_directory_sync_boundary[A-old,A-new]` — 두 fsync 경계에서 old=false/new=true와 +16초 승인 각각 1회 |
| W06 | learning latch에 symlink/권한 위반을 주입 | 링크 대상 읽기·쓰기 0, latch 장애 진단 1, 현재 정상 표본 통과 1. 현재 hard 상태는 계속 veto | `test_unsafe_latch_is_diagnostic_only` — 경고 1개, 링크와 대상 바이트 보존, 대상 `os.open`·`read_private_json` 0회, 정상/과부하 판정 각각 참/거짓 |
| W07 | latch 원자적 쓰기가 실패 | job 시작 허용 여부는 현재 자원으로 판정. hard 거절시 실행 0, 다음 정상 표본 통과 1, 장애 진단 1 | `test_unwritable_latch_cannot_override_resource_veto` — 강제 쓰기 거절에서 과부하 거절 1회, 정상 승인 1회, 경고 1개 |
| W08 | 이전 부팅의 paused, 새 boot id | 새 anchor 1. 첫 fresh good 미룸, 새 창 기한에서 통과 1. 예전 값으로 승인 0 | `test_recovery_reanchors_after_boot_change` — 첫 fresh 거절과 boot-b·rejected_at=1,120, +5초 승인 |
| W09 | learning에 공유 OS veto → 승인 가능 busy → 개별 메모리 veto → calm | OS veto 시각 1개와 sticky busy 유지. 개별 메모리 거절은 timestamp 갱신 0. calm도 같은 시각부터 60초가 차야 승인 1 | `test_learning_busy_cooldown_survives_job_specific_memory_veto` — memory_reserve에서 sticky 레코드 동일, 15·59·60초 승인 배열 거짓·거짓·참 |
| W10 | stale/unknown/OS pressure 또는 startup/cleanup barrier | latch 무관 bypass 0, 실제 시작 0, 조건 회복 후 A 표 적용 | `test_current_admission_preserves_hard_guards` — stale과 OS pressure 사유, startup/cleanup 각각 예외, 해소 뒤 승인 |
| W11 | 약한 정책의 preflight 또는 다른 learning 정책과 교차 실행 | 개별 정책 veto로 공유 타임스탬프 갱신 0. 같은 학습의 부모·step은 공유 OS veto를 관측하고 새 정상 표본으로 1회 회복 | `test_learning_preflight_and_policy_variants_do_not_reset_batch` — preparation 뒤 1,000 유지, 새 trainer OS veto 뒤 1,002, +5초 step 승인 |
| W12 | query 두 번, resident cheap/launch 두 번 사이에 부하가 바뀜 | 첫 query vector 1, 다음 query는 fallback 1, launch 재검사 veto로 Popen 0, proof 비용 및 startup 실패 횟수는 기존 의미, resident 다음 채택 예약 1 | `test_recall_and_cold_launch_use_each_fresh_admission` — 두 query의 memo 결과, forward/attest 각 1, launch 0, 실패 0과 retry_at |
| W13 | index latch lock 경합 | 짧게 미룸, hard-veto timestamp 갱신 0, 락 반환 뒤 정상 판정 1 | `test_index_latch_contention_does_not_record_pressure` — 경합 중 파일 없음과 거절, 락 반환 뒤 승인 1회 |
| W14 | sync가 batch pause 쓰는 중 query 요청 | query latch I/O 0, 현재 정상 표본으로 vector 1. 배치는 독립 대기 | `test_query_is_independent_of_concurrent_index_batch_write` — read를 금지한 상태에서 query 승인 1회·batch 거절 1회 |
| W15 | paused resident, 300초 초과 공백 이후 첫 정상 표본 | 먼저 attestation·Popen 0, 현 창에 재시도 1, 다음 정상 창에서 Popen 1 | `test_resident_cold_start_reconfirms_after_long_gap` + `test_resident_worker_proof_and_launch_wait_for_cold_cooldown` — 301·305·306초 cold admission이 거짓·거짓·참, proof와 launcher 0→0→1 |
| W16 | resident 정상→초과→정상 진동 | 실제 새 veto가 기한 갱신. cooldown 안 hash/Popen 0, 해제 후 1 | `test_resident_cold_start_debounces_pressure_flaps` + `test_resident_worker_proof_and_launch_wait_for_cold_cooldown` — 새 veto 뒤 2·5·6초 cold admission이 거짓·거짓·참, proof와 launcher 0→0→1 |
| W17 | 두 fresh 관측이 역순 커밋되거나 같은 timestamp | 기존 기한 보존, reset 0·중복 승인 0 | `test_reordered_observation_cannot_reset_or_clear_newer_state` — 역순·같은 timestamp에서 기존 상태 동일, +5초 승인 |
| W18 | 같은 boot에서 monotonic 또는 wall 역행 | 유효 시간으로 새 창 1, 조기 실행 0 | `test_cooldown_reanchors_on_clock_epoch_change` — wall 역행 뒤 rejected_at=1,010, 재관측 1회 거절과 +5초 승인 |
| W19 | macOS sleep 형상의 wall 진행·monotonic 정지 | wall-only 경과로 승인 0, fresh 창 1 | `test_cooldown_does_not_use_wall_only_sleep_as_elapsed` — wall +1,800·mono +1의 거절과 1,001 reanchor, +5초 승인 |
| W20 | 1.1.16 writer가 쓴 populated stable_since·last_observed | 옛 시각으로 승인 0, 새 창 1, 잔여 기한 뒤 승인 1 | `test_v1116_latch_ignores_populated_legacy_observation_clock` — 출시 stable_since=1,001, 두 번째 writer의 1,300 reanchor와 +5초 승인 |
| W21 | 학습 OS veto t=0, 정상 메모리에서 fresh CPU load 3.0 t=10, calm t=12 | 공통 CPU veto로 기준점을 t=10으로 갱신. t=12 시작 0, busy가 선행하지 않았다면 t=15의 fresh calm에서 시작 1 | `test_learning_host_cpu_veto_refreshes_shared_cooldown` — 새 CPU veto가 rejected_at=1,010, t=12 거절·t=15 승인 |
| W22 | 공유 veto t=0, drain/monitor의 승인 가능 busy t=5, 다른 쪽의 calm t=10, t=60 정상 | t=5에 `busy:true` 기록 1. t=10에도 sticky 유지, dispatch/wake 0. t=60에서 dispatch 및 해제 1. gap 리셋 0 | `test_busy_observation_keeps_cooldown_sticky_when_load_drops` — 5초 busy와 10초 calm 모두 거절, sticky=true와 60초 승인 |
| W23 | 학습 정책 `maxLoadPerCpu=2.0`, 공유 pause 뒤 현재 표본 load 1.2 | calm 경계 0.65. 기본 정책 통과 표본이어도 busy로 남아 +5초 시작 0, +60초의 유효 표본에서 시작 1 | `test_learning_recovery_calm_threshold_never_exceeds_shared_cpu_reference` — 승인 상한 2.0에서 1.2 표본이 +5초 busy, +60초 승인 |
| W24 | drain/monitor의 메모리 부족 또는 0.8 작업의 0.9 CPU 거절, 공통 pressure 정상 | unpaused fixture에는 공유 pause 쓰기 0. paused fixture는 기존 거절 시각·busy 단정 유지. 해당 작업 wake만 미루고 공유 창 만기 뒤 현재 기준을 통과하면 실행 1 | `test_local_memory_and_cpu_vetoes_do_not_refresh_shared_learning_pause` — 개별 veto에서 파일 없음, 기존 paused 바이트 동일, 만기 승인 |

### B. 전역 job·schedule·wake 재조정 — 109칸

각 행은 한 검증 시나리오다. `1 wake`는 canonical 키가 primary 또는 overflow에 합계 1행 있다는 뜻이다. `1 의무`는 그 기한의 재조정 후보가 원장이나 schedule에 1개 남고 실행 가능한 runtime lifecycle이 이를 재검사한다는 뜻이다. 모든 시각 경계는 가짜 wall/monotonic 시계와 주입한 worker/timer tick으로 진행한다. 중단은 writer 커밋 직전/직후 fault point에서 프로세스 경계를 만들고 같은 fixture를 새 프로세스 또는 새 객체로 연다.

| ID | 출발 상태·중단 | 이번 판정 | 다음 관측·기대 개수 | 회귀 시험 |
| --- | --- | --- | --- | --- |
| B01 | 원장의 미룸 job이 due 전에 다시 실행될 수 있는 trainer 양보 | 양보는 attempts를 돌려주고 기한은 원장에만 | ACK 뒤 큐 0, 원장 기한 = job retry_at, 기한 전 점검 offer 0, 기한에 같은 id 1회 실행 | `LedgerWakeRecovery.test_global_yield_leaves_the_ledger_due_and_no_wake` — 양보 뒤 (deferred_resource, 0, 0)·큐 0·원장 기한=retry_at, timer 점검 offer 0, 기한 dispatch에서 같은 id 적용(attempts 1)·학습 2 |
| B02 | job 커밋 직전 프로세스 종료, 기존 wake running | 다음 owner가 running 회수 | job 변경 0, 1 wake. 기존 receipt/cleanup 확인 뒤 실제 trainer 최대 1 | `test_global_crash_before_job_commit_reclaims_running_wake` — 중단 뒤 running 1과 DB 없음, 다음 drain이 원래 revision을 한 번 처리 |
| B03 | 학습 오류가 미래 retry_at을 커밋한 직후 프로세스 종료, 기존 running 남음 | running 회수, 기한 전 pass는 변경 없이 ACK | 기한 1초 전 trainer 0, 기한에 기존 job id 1회 | `LedgerWakeRecovery.test_global_crash_after_job_commit_before_offer` — `_record_train_error` 커밋 뒤 중단, 회수한 wake 1개, 기한 전 실행 0, 기한에 같은 job 적용·attempts 2 |
| B04 | B03과 같은 커밋 뒤 종료, 큐에는 기존 행 없음 | 점검이 원장 기한에 1 의무 발견 | 기한 전 점검 offer 0, 기한에 offer 1, 동일 job 1회, 프로젝트 학습 호출 0 | `LedgerWakeRecovery.test_global_orphan_retry_recovers_from_empty_queue` — 새 빈 큐에서 점검 offer 0, 기한에 기존 id 1회 적용 |
| B05 | wake 등록 커밋 뒤 worker/timer spawn 전 종료 | 다음 lifecycle이 기존 행을 그대로 실행 | 1 wake, 추가 wake 0, 1회 dispatch | `test_global_wake_commit_before_spawn_survives_restart` — 새 queue 객체에서 점검 뒤 행 동일, 원래 revision 1회 |
| B06 | 기한이 아직인 job을 담은 pass | pass는 wake를 offer하지 않고 원장 기한을 남김 | 큐 0, offer 호출 0, 원장 기한 = job retry_at, 그 기한에 dispatch 1·학습 1 | `test_global_pass_offers_no_wake_of_its_own` |
| B07 | primary full, 원장 기한이 됨 | 점검의 offer가 overflow에 접수, 승격은 즉시 실행 | 기한 전 overflow 0, 기한 뒤 승격 행 1(due=now), dispatch 1, 남은 행 0 | `test_global_retained_wake_runs_after_promotion` |
| B08 | primary+overflow full, 기존 전역 행 없음 | 원장 기한 보존, 다음 점검 재시도 | 포화에서 wake 0, 공간 확보 뒤 1, 최초 기한과 job attempts 그대로 | `test_global_dropped_offer_reconciles_after_capacity_frees` — 포화 시 전역 pending 0, 공간 반환 시 같은 원장 튜플과 행 1 |
| B09 | DB 잠김·일시 읽기 실패 | 확정 처리 보류 | superseded 0·trainer 0, 1 의무. 잠금 해제 후 1회 dispatch | `test_global_reconcile_retries_transient_store_failure` — 배타 lock 중 큐 0, 해제 뒤 원래 job·due 보존과 dispatch 1회 |
| B10 | job 없이 preflight 미룸 뒤 schedule commit, wake 사라짐 | scan 기한이 원장에 남음 | 현재 job insert 0. 기한에 점검 offer 1, 자원 정상에서 job 1·trainer 1 | `test_global_schedule_only_retry_recovers_without_project_handoff` — 미룸에서 job/cycle 없음, 기한 뒤 trainer·job 각각 1 |
| B11 | 1.1.16 현재 `learning_deferred_resource`, retry overdue, 전역 wake 없음 | 자동 재조정 및 동일 cycle의 재시도 | 활성화 뒤 첫 실행에서 trainer 1, 새 job 0, failures 유지. dry UI reader는 쓰기 0 | `test_v1116_global_resource_retry_auto_recovers_current_job` — read-only inspect의 DB 바이트 동일, 동일 id attempts 1→2·failures=0·trainer 1 |
| B12 | 1.1.16 현재 `learning_deferred_priority_work`, retry overdue | 우선 작업 대기로 해석하고 1 wake | 우선 작업 중 trainer 0·failures 유지, 해제 후 같은 id trainer 1 | `test_v1116_global_priority_retry_uses_priority_state` — 우선 작업 중 trainer 0과 deferred_priority 유지, 이후 같은 id applied 및 trainer 1 |
| B13 | 1.1.16 현재 `trainer_failed:learning_yield`, retry overdue | 명시적 양보로 해석하고 기존 증거 확인 | failures 증가 0, 같은 id, 가짜 trainer 재개 1 또는 완료 receipt 재사용 시 0 | `test_v1116_global_yield_retry_preserves_recovery_evidence` — 출시 manifest의 project·requestId와 같은 모델 입력 1회 및 원본 소비 키, 기존 id applied·failures=0 |
| B14 | 1.1.16 일반 실패 기록, failures=2, retry overdue | `retry_failed` 및 「학습 실패 · 재시도 대기」 | 다음 실패에서 failures=3, blocked 1, wake 0 | `test_v1116_global_failed_retry_becomes_blocked_at_three` — 실패 2회에서 retry_failed, 세 번째 실패 후 blocked·wake 0 |
| B15 | 1.1.16의 대체된 deferred job N개와 현재 due job 1개, wake 없음 | 첫 pass에서 현재 job만 예약, 확정된 옛 행 N개 supersede | 옛 job trainer 0, rotate 보호 해제 N 묶음, 현재 trainer 1, consumption 중복 0 | `test_v1116_global_first_pass_supersedes_old_deferred_jobs` — 옛 id만 superseded, 최신 id applied, trainer 1·소비 개수 단정 |
| B16 | 1.1.16의 due 이전 current deferred와 due 지난 obsolete deferred | 이전 행 닫기, 현재 retry_at까지 예약 | 현 job trainer 0→1, 옛 job trainer 0, wake 최대 1, DB DDL 0 | `test_v1116_global_future_current_retry_does_not_use_old_due` — 기존 원장과 현재 retry_at 유지, due 전 trainer 0과 이후 1 |
| B17 | 1.1.16의 이미 blocked/applied 또는 열린 apply receipt | terminal은 제외, receipt는 적용 복구 우선 | 이미 terminal의 trainer 0·retry 0. receipt는 적용 최대 1 및 trainer 0 | `test_v1116_global_activation_and_terminal_rows_do_not_retrain` — 1.1.16 학습 오류 block은 wake 0·schedule pending·`resumeAt`=block+1일로 기다린다. applied 행은 1.1.16 `apply_candidate`가 실제 활성화해 남긴 행(pointer cycle_id·journal `activated`)이고, 그 소비로 block이 의무를 잃는다. 1.1.16 활성화가 남긴 scan 힌트의 pass 1회가 trainer 0으로 끝나고 timer pass는 idle(wake 0)이 된다. 2일 뒤 dispatch에서도 blocked 행과 소비 키 2개가 동일하며 trainer와 wake 0. 열린 receipt는 B40에서 확인 |
| B18 | 프로젝트 `learning` pending(시도 33), Teacher/권한/자원에서 handoff 전에 반환 | 독립 재조정이 전역 overdue job을 발행 | 별도 전역 wake 1, 프로젝트 revision/attempts 변화 0, 전역 wake dispatch 1 | `test_global_orphan_recovery_is_independent_of_project_learning` — 프로젝트 attempts=33 행 전체 동일, dispatch 1회가 실행한 kind는 `global-selector` 하나 |
| B19 | 최근 결함 1·2회, 그 사이 성공한 wake 등록 | 다음 due 예약 및 실패 라벨 | failures 1→2, 1 wake. 이후 검증·적용 성공 시 job applied, wake 0 | `test_global_retryable_failure_has_failure_label_and_can_apply` — failures=1·2와 retry_failed 뒤 동일 id applied, wake 0 |
| B20 | timer reconcile과 foreground/worker re-offer가 같은 job을 발견, running의 신 revision 도착 | revision 확인, canonical coalesce | 1 wake, 기존 settlement가 신 revision을 지우는 횟수 0, trainer 1 | `test_global_reconcile_coalesces_concurrent_offers_and_ack` — 재등록 revision 보존, 정산 뒤 전역 행 하나, 이후 trainer 1 |
| B21 | 이전 contributors가 일시 오프라인 또는 DB 미확인 | 현·옛 job 후보 유지, 재점검 1 | 미확정 중 종결 0, 확인된 철회/대체면 old superseded 1 또는 현재 유효 cycle 재시도 1 | `test_global_retry_does_not_supersede_on_incomplete_inventory` — 인벤토리 오류 동안 두 행 보존, 복구 뒤 옛 행 superseded와 trainer 1 |
| B22 | 정상 재기동에서 schedule 조정 직전/직후 중단 | 다음 pass가 같은 기한을 재조정 | due 전에 조기 trainer 0, 이미 처리된 job 재훈련 0, 기한에 1 wake 이하 | `LedgerWakeRecovery.test_global_job_due_wins_across_schedule_write_crash` — `schedule_if_needed`의 schedule 쓰기 전·후 중단에서 동일 원장 due, 조기 dispatch 0·정시 1 |
| B23 | 과거 due schedule, seq 확인 후 유효한 미소비 gold 0, 해제까지 seq 동일 | 다음 점검 값 명시적 해제, queued wake 종결 | eligibility 검사 1, clear 1, trainer 및 timer 재등록 0. 동시 handoff로 seq 변경 시 B56 | `test_global_empty_check_clears_due_schedule_without_spin` — gold scan 한 번, seq +1, due null, 남은 wake와 추가 trainer 0 |
| B24 | OS/공용 dispatch admission 미룸 상태에서 전역 job 재조정 | model-free timer는 wake 복구, 실제 run_cycle은 compute gate 대기 | 모델 증명·apply·trainer 0, wake 1. 자원 회복하면 actual cycle 1 | `test_global_timer_reconciles_without_bypassing_dispatch_preflight` — 압박 동안 dispatch/증명/trainer 각 0과 wake 1, 해소 후 trainer 1 |
| B25 | due wake, 마지막 eligible namespace의 scope 준비가 `ResourceDeferred(learning_deferred_inference)` | 확인 미완료, wake는 ACK, scan 기한과 보류가 원장에 남음 | 큐 0·trainer 0·schedule 동일, 원장 기한 = now+60, 그 기한에 학습 1 | `test_global_due_scope_resource_deferred_keeps_the_obligation` |
| B26 | due wake, `collect_gold_cases`에서 한 namespace의 SQLite lock | DB 일시 오류, 거짓 idle 금지, 보류가 원장에 남음 | 모두 누락되거나 다른 후보가 일부 있어도 거짓 idle/새 batch 0, 큐 0, 원장 기한 now+60, 잠금 해제 뒤 선택 1회 | `test_global_gold_read_error_preserves_due_wake_and_batch` — 큐 0·원장 기한 now+60·trainer 0, 다음 trainer 1. `test_global_one_locked_namespace_holds_the_batch_without_a_partial_job` — 두 namespace 중 하나만 잠겨도 job·cycle 0, 해제 뒤 두 namespace 사례를 담은 batch 1 |
| B27 | `_case_active`의 private DB read 오류 또는 `_current_config` 일시 I/O | 확인 미완료로 전달 | confirmed revocation 0, rotation 보호 유지, wake 1, 복구 후 동일 case 또는 config 선택 1회 | `test_global_nested_case_and_config_reads_fail_retryably` — DB와 설정 오류에 각각 하나의 pending reason, 두 오류 해소 뒤 trainer 1 |
| B28 | contributor 확인이 잠시 미뤄지고 open apply journal이 `intent`/ `prepared` | 확인 대기, abandon 및 ACK 0 | old pointer·journal bytes 그대로, archive reject 0, 회복 후 apply 1회 | `test_global_precommit_inventory_deferral_preserves_apply_intent` — intent·포인터 그대로, 소비 0→1 및 trainer 추가 0 |
| B29 | contributor 확인 미룸, pointer는 이미 게시됐고 journal 활성화 이전 | 확인 대기, 복원·ACK 0 | 포인터·journal 유지, consumption 0→1, trainer 재실행 0 | `test_global_postcommit_inventory_deferral_does_not_restore_incumbent` — 게시 뒤 journal·pointer 유지, 소비 0→1 및 trainer 추가 0 |
| B30 | 실제 기여자의 철회 증명을 정상적으로 읽음 | eligible=false 확정, 기존 보호 동작 적용 | journal reject 또는 incumbent 복원 1, 무의미한 wake 0, 소비/학습 0 | `test_global_confirmed_contributor_revocation_can_finish` — restore 뒤 rejected journal, pointer 없음, 새 trainer·소비·wake 0 |
| B31 | wake attempts=287에서 scope/DB/lock/apply 일시 미룸 반복 | 각 pass는 원장에 기한을 남기고 ACK | retry_cap 0, 매번 큐 0·원장 기한 > now, 회복 뒤 적용 1 | `LedgerWakeRecovery.test_global_transient_failures_keep_the_obligation_in_the_ledger` — attempts=287 행 뒤 실제 원인 다섯(`project_scope.require`의 `ResourceDeferred`, inventory EIO, gold SQLite lock, `global-schedule.lock` 보유, `global-apply.lock` 보유) 각각 큐 0·원장 기한 > now, 이어서 applied·학습 1 |
| B32 | 프로젝트 handoff에서 `busy`·`deferred_resource`·`ResourceDeferred` 또는 일시 SQLite 경합 | 기존 RETRY 호환 결과를 project worker와 _settle_owned까지 전달 | idle/완료 0, 프로젝트 training-only wake 1, Teacher 재실행 0, 회복 뒤 전역 handoff 1 | `test_project_global_handoff_propagates_transient_inventory` — 실제 원인 셋(inventory EIO, SQLite lock, schedule lock)마다 retry status·60초와 Teacher 호출 증가 0, 재호출에서 전역 등록과 wake 각각 1 |
| B33 | lastTrained null, 미룸 job N개, 새 유효 batch로 확정 | 현재 batch만 유지, 옛 행은 적용 전에 종결 | 적용 0한 상태에서 옛 superseded N, 현재 open 1. 기존 pointer/consumption 변경 0 | `test_global_obsolete_deferred_jobs_close_before_first_activation` — 적용 직전 옛 job superseded·새 job trained, active 없음·소비 0 |
| B34 | 다른 family로 확정된 namespace만 읽기 불가, 현재 batch의 확인은 완전 | 현재 batch 진행 | 현 trainer 1, 관계없는 행에 대한 supersede·revocation 0, 잘못된 source 포함 0 | `test_global_unrelated_family_does_not_block_verified_batch` — 다른 family의 정책 읽기 0, 현재 프로젝트 소스만 검증, trainer 1·supersede 0 |
| B35 | canonical wake 0, pointer-committed journal과 trained 행만 존재 | timer가 적용 복구 1회 예약 | force training 0, durable journal 이어서 apply 1, 원장·소비 중복 0 | `test_global_timer_recovers_apply_journal_without_wake` — prepared journal만 있을 때 빈 큐→1, 기존 id applied·소비 1·추가 trainer 0 |
| B36 | 모든 runtime 프로세스 종료, 이후 정상 hook 또는 resident 시작 | 첫 lifecycle 신호부터 reconcile | 기동 전 dispatch 0, 이후 timer 1·canonical wake 최대 1, 동일 cycle 1회 | `test_global_recovery_starts_on_next_supported_lifecycle` — 정상 entry 전 빈 큐·trainer 0, 첫 진입 timer spawn 1, 기존 id 적용. 실제 진입점은 `test_start_owner_recovery_1117`(host `_start_owner`의 `hook_wake(recover=…)`)와 `test_tick_selector_recovery_1117`(resident `_tick_loop`의 의무 있을 때만 recover) |
| B37 | 1.1.16의 unknown defer reason | 상태 확인 대기 | job 1·wake 1, failures 유지 | `test_v1116_unknown_defer_reason_retains_retry_and_safe_label` — 원래 원장과 실패 횟수 유지, deferred_recovery 표시와 wake 1 |
| B38 | 1.1.16 일반 오류 1·2회 뒤 자원 미룸 | 현재 cycle의 자원 사유로 분류 | 기존 failures 유지, trainer 0, due wake 1 | `test_v1116_resource_defer_after_failure_retains_failure_count` — 실패 기록 후 자원 보류에서 failures 유지, trainer 0·wake 1 |
| B39 | 1.1.16 중단된 queued, valid train receipt 없음 | 권한·cleanup·due 재검사 | 새 row 0, clean/ready 뒤 같은 id trainer 1 | `test_v1116_interrupted_queued_job_resumes_without_receipt` — 출시 queued 한 행을 같은 id로 적용, trainer 1 |
| B40 | 1.1.16 queued, train receipt·artifact 쓰고 DB commit 전 중단, 새 gold가 batch 변경 | 옛 id의 완료 증거를 복원 | 옛 supersede 0·trainer 0·apply 1, 남은 gold 기한 1 | `test_v1116_old_completed_receipt_wins_over_new_batch_after_crash` — 같은 receipt로 옛 id applied·소비 1·trainer 0, 잔여 원장 기한=가짜 UTC+10,800 |
| B41 | 정규화/supersede commit 뒤 offer 또는 schedule 쓰기 전 중단 | armed hint 복구 | 옛 상태 동일, 현재 job 예약 1, 중복 소비 0 | `test_global_reconcile_commit_before_offer_recovers_from_armed_hint` — 의무 보존 후 원장 기한에 wake 단일 회복 |
| B42 | 재부팅 뒤 st_dev 변경과 기존 flock 해제 | 새 owner가 durable 상태 회수 | stale owner 0, wake 1, 동일 job 실행 1 | `test_global_pending_job_reopens_after_device_number_changes` — `os.stat`·`fstat`·`lstat`의 st_dev를 함께 옮긴 재부팅에서 낡은 worker 진입은 runtime_lease_changed, 새 lease·bundle로 기존 id 적용 1 |
| B43 | wall 역행으로 due가 미래 간격 상한 초과 | UTC due만 한 번 clamp | 두 재조정에서 rebase 1, due 전 dispatch 실행 0, 새 due에서 1 | `test_global_retry_wall_rollback_does_not_extend_beyond_interval` — 재조정 2회에 동일 clamp 1, due 전 dispatch 실행 0·정시 실행 1 |
| B44 | 같은 초의 started_at으로 cycle 둘 생성 | 동일 시간에서 DB rowid 역순 | 먼저 삽입한 id가 어휘순으로 뒤에 오더라도 나중 삽입한 cycle이 먼저 표시. 소비 중복 0 | `test_global_same_second_cycles_have_deterministic_history_and_consumption` — 같은 started_at의 역방향 두 id 표시와 소비 0 |
| B45 | 1.1.16 idle 상태의 전역 파일 존재 | 최초 off-hook 확인에서 hint false | bootstrap spawn 1, 이후 hook/idle monitor spawn 0 | `test_global_idle_hint_prevents_repeat_hook_timer_spawn` — 출시 idle 상태 첫 timer 시작 1, 이후 힌트 false로 재등록 0 |
| B46 | 활성화 뒤 새 스캔이 잔여 gold 0을 확인하고 seq 동일 | 활성화 후속 단계에서만 next 해제 | 소비 정산 1, lastTrained 반영 1, +3h wake 0. seq 변경은 B57, 도중 중단은 B58 | `test_global_activation_only_schedules_remainder_when_proven` — 활성화 후 소비 1·lastTrained 기록 및 잔여 0에서 wake 0. 잔여 1의 다음 due는 B40 |
| B47 | due 순간의 짧은 CPU/메모리 spike | 기존 gate 및 짧은 재검사 | job/schedule +10800 갱신 0, 회복 뒤 훈련 1, apply의 조기 dispatch 0 | `test_global_transient_preflight_never_advances_three_hour_cadence` — 메모리 미룸 300초 중 원장 due·attempts·failures 동일, trainer/verify 0→1 pass |
| B48 | running wake와 전역 owner lock 점유 | timer의 offer 건너뜀 | revision·due·reason 변화 0, 완료 뒤 중복 dispatch 0 | `test_global_reconcile_does_not_reoffer_running_job` — running 중 revision·due·reason 동일과 ACK 뒤 빈 큐. `test_global_reconcile_skips_while_the_owner_holds_the_selector_lock` — `global-selector.lock` 보유 중 `reconcile_wake`의 schedule 읽기·offer 0 |
| B49 | retry 정산 전 최신 revision 등록 | 최신 필드를 보존하고 pending | 신 revision 1, 덮어쓰기 0, 다음 실행 1 | `test_global_uncounted_settlement_preserves_newer_revision_fields` — 정산 뒤 기존보다 큰 revision의 행을 pending으로 보존, 이후 trainer 1 |
| B50 | rotation_membership DB 잠김, 열린 refs 존재 | 회전 보류 | 삭제 0, 읽기 회복 뒤 정상 계획 1 | `test_global_rotation_skips_deletion_on_retryable_read_failure` — 실제 배타 SQLite 잠금에서 삭제 0, 해제 뒤 nothing_closed·보호 증거 동일 |
| B51 | 완료 receipt의 같은 bytes/id를 다시 읽음 | 동일 evidence 재사용 | trainer·apply·consume 추가 0 | `test_global_same_bytes_completion_is_idempotent` — 같은 cycle 재확인 뒤 manifest·verifier·소비의 추가 실행 0 |
| B52 | 전역 run_cycle이 장기 실행 lock 보유 중, 독립 프로젝트 handoff와 완료 writer가 schedule을 수정 | 하나의 짧은 메타데이터 lock에서 필드 병합 | long lock 대기 0, handoff의 pending/due와 완료 lastTrained를 모두 보존. wake 최대 1 | `test_global_schedule_handoff_merges_without_training_lock` — 전역 락 점유 중 메타데이터 2회 쓰기, seq+1·이른 due와 lastTrained 병합 |
| B53 | timer가 idle 검토하는 동안 새 게시자가 true를 쓰고 job/apply intent를 커밋 | 동일 짧은 lock에 clear와 게시 직렬화 | idle 먼저면 writer가 true로 되돌림. writer 먼저면 clear 0, 의무 1, 기존 wake 또는 복구 1 | `test_global_idle_clear_cannot_erase_a_concurrent_obligation` — 과거 seq의 idle 쓰기 거절, 새 schedule 보존과 wake 복구 |
| B54 | handoff의 schedule lock 경합 또는 pending fsync 이후 비대기 DB 경합 | RETRY 호환 pending, 새 의무를 커밋하지 않음 | 블로킹·조기 ACK·위임 idle 0, 기존 wake 1. release 뒤 짧은 재시도로 의무 1 | `test_global_metadata_contention_retries_without_losing_wake` — schedule 락 보유 시 deferred_resource·쓰기/큐 변화 0, 해제 뒤 등록 1 |
| B55 | 1.1.16에서 미래 due인 retryable job 1개, wake 없음 | model-free bootstrap 1회로 원래 due 복구 | due 전 run_cycle·trainer 0, due에 run_cycle 1. schedule의 후속 점검과 독립 | `LedgerWakeRecovery.test_v1116_bootstrap_reconciles_future_job_at_original_due` — `ReleasedWriter`의 1.1.16 job을 실제 `reconcile_wake`가 원래 due로 wake 1, 실제 `run_wake` dispatch는 due 전 0·정시 1, 같은 job 적용 |
| B56 | B23의 gold 0 결과 뒤 다른 프로젝트가 handoff를 게시 | seq 불일치로 stale clear 건너뜀 | seq 증가 1, 새 pending/due·canonical wake 1 보존. 같은 숫자 기한을 새로 게시한 경우도 동작 | `test_empty_gold_scan_does_not_clear_newer_handoff_schedule` — 오래된 seq로 clear 금지, 새 due·pending 전역 행 1 |
| B57 | B46의 잔여 gold 스캔이 0을 읽은 뒤 동시 handoff | 활성화 뒤 clear도 seq 불일치면 no-op | 새 예약 1 유지, 소비 중복 0. 다음 유효 스캔에서만 새 일정 판단 | `test_post_activation_empty_scan_preserves_newer_handoff` — 활성화 스캔 도중 신 seq·due 보존, 소비 1, 이후 추가 trainer 0 |
| B58 | journal activated·job 적용 완료 뒤 잔여 확인 전 timer가 idle 시도, 이어서 worker 종료 모의 | 이전 idle snapshot이 있어도 전역 LOCK_NB 실패 1·clear 0. worker 종료로 lock 반환 뒤 기존 due로 재등록 | 활성화 전후에 clear 0, 기존 기한의 follow-up 1, 확인 후 실제 잔여면 예약 1. 학습·적용 재실행과 소비 중복 0 | `test_idle_timer_cannot_clear_incomplete_activation_followup` — 락 경합 중 schedule 동일·wake 0, 종료 후 wake 1 및 소비 총 1 |
| B59 | 새 apply·resume이 activated 반환 후 schedule lock 경합 | 기존 apply 경계 밖의 미룸, 원장 보류 | applied 포인터 보존, blocked 0, 큐 0·원장 기한 > now. 락 풀리면 후속 완료 1·trainer/apply 추가 0. no_new_gold에서도 pointer의 completed_at_epoch로 lastTrainedAtEpoch 기록 1 | `test_activated_schedule_contention_returns_retry_without_apply_block` — 경합 후 blocked 0·큐 0, 활성 pointer와 verifier 호출 수 유지 및 lastTrained 기록 |
| B60 | activated journal 직후 적용 원장 또는 잔여 조회의 SQLite 경합 | 원장을 쓰지 못한 pass는 `WakeRetry`(`global_ledger_unwritable`)로 같은 행 유지 | 손실/rollback/blocked 0, 행 1(reason `global_ledger_unwritable`, attempts 0). 재개 뒤 적용 원장과 소비 1회, 후속 일정 완료 1. no_new_gold에서도 pointer의 completed_at_epoch로 lastTrainedAtEpoch 기록 1 | `test_activated_sqlite_contention_reconciles_without_second_apply` — SQLite 경합 후 blocked 0·pending 1, 적용/소비 1·verify 호출 추가 0 및 lastTrained 기록 |
| B61 | 열린 job이 apply 차단·fence로 종결되거나 학습 오류 3회로 block | apply 차단·fence는 같은 seq의 pending·과거 due 해제. 학습 오류 block은 `nextCheckAtEpoch` 없이 pending 유지, 재개 기한은 원장의 block+1일 | 종결: idle tick 4회 wake 0·trainer 0, 새 gold 없는 handoff는 `no_new_gold`로 wake 0. 학습 오류 block: tick 4회 wake 0·trainer 0·`scheduleSeq` 변화 0 | `test_global_apply_blocked_settles_schedule_without_timer_spin`·`test_global_failure_block_settles_schedule_without_timer_spin` |
| B62 | 1.1.16 receipt가 재개 가능한데 더 오래된 열린 job이 남았거나, receipt의 사례가 이미 소비됨 | 열린 job 전부를 분류: 재개 불가·읽기 불가·대체·소비된 job은 `superseded`, 선택 batch만 재개 | supersede 누락 0, 소비 사례 재적용 0, 같은 사례 학습 1회 | `test_v1116_resumed_receipt_still_closes_older_obsolete_jobs`·`test_v1116_receipt_of_consumed_cases_is_superseded_not_applied` |
| B63 | 기여 프로젝트 삭제, grant 만료, namespace 256개 초과 | 확인된 비대상으로 제외(삭제·만료), 초과분은 정렬 순서로 결정적 절단 | 영구 보류 0, 남은 프로젝트로 batch 1, 같은 입력 다음 pass도 같은 결과 | `test_global_deleted_project_is_excluded_without_permanent_hold`·`test_global_expired_grant_is_excluded_without_permanent_hold`·`test_global_inventory_over_cap_is_truncated_without_permanent_hold` |
| B64 | 실제 training 자식(`_run_owned_training`)의 전역 handoff가 `global-schedule.lock` 보유로 계속 `deferred_resource` | `_settle_owned`가 기대 결과도 `again`으로 계수 | Teacher pass의 미룸 1회 포함 상한 4에서 자식 결과가 retry·retry·정산, 다음 자식은 idle. 재기동 wake 2(60초), 상태 outcome `deferred_resource`, 로컬 trainer·전역 wake 0 | `ProjectAdmission.test_training_child_handoff_retry_is_counted_until_settled` |
| B65 | trainer 생성·호출·artifact 해시의 `OSError` | `trainer_os_error:<errno 이름>`, errno 없으면 `trainer_os_error:<예외 타입>` 실패로 계수 | 3회째 blocked(`trainer_os_error:ENOENT`), 3시간 간격 2회, 무계수 60초 재시도 0, 이후 하루 뒤 재개만 대기 | `test_global_trainer_os_error_is_counted_until_blocked`·`test_global_trainer_os_error_without_errno_is_named_by_its_type` |
| B66 | 1.1.16 writer의 열린 job이 시작 전 자원 veto를 만남 | job id·attempts 유지, reason·retry_at만 이번 veto로 갱신 | 같은 job due=now+잔여, attempts·failures 증가 0 | `test_v1116_job_deferred_before_start_takes_the_new_reason_and_due` |
| B67 | 열린 receipt의 기여자가 inventory 256개 경계 밖 | 경계 밖 기여자를 strict 직접 검사 | 재개 1, 영구 보류 0 | `test_global_receipt_beyond_the_inventory_bound_still_resumes` |
| B68 | 같은 전역 키가 overflow에 남은 상태에서 새 입력 offer | overflow 행은 v1.1.16과 같은 규칙(`at`=offer 시각), 승격은 즉시 실행, 점검은 그 행을 바꾸지 않음 | 승격 행 due=now·reason 없음, 점검 뒤 revision 동일, dispatch 1·적용 1 | `test_r04_overflow_new_gold_runs_at_promotion` |
| B69 | 전역 DB 파일만 있고 `global_jobs`·`global_cycles` 테이블 없음 | 빈 원장으로 읽음 | UI 상태 unreadable 0, currentJob 없음 | `test_global_inspection_reads_an_empty_database_without_tables` |
| B70 | 1.1.16 receipt가 apply 차단으로 종결될 때 그 뒤 들어온 fresh gold가 있음(코드 r2 P2-1) | 종결 정산이 남은 fresh를 다시 세어 의무 유지 | schedule pending 1·원장 기한 +3시간·큐 0, trainer 0. 기한에 새 batch 학습·적용 1, 옛 job blocked 유지, 소비 2, 이후 idle | `GlobalBlockedRecovery.test_blocked_old_job_keeps_the_current_batch_obligation` |
| B71 | 남은 gold가 apply 차단된 batch의 키뿐 | 선택 0, 의무 해제 | schedule idle, handoff `no_new_gold`, tick 4회 wake 0·trainer 추가 0 | `test_only_a_blocked_batch_settles_idle` |
| B72 | 선택 앞 창(최대 크기 1)이 apply 차단된 batch와 같음(코드 r2 P3-3) | `select_unblocked`가 그 batch 키를 빼고 다시 선택 | 다음 batch(다른 사례 1개) 학습·적용 1, 차단 batch 재형성 0, 이후 `no_new_gold` | `test_a_blocked_front_window_steps_to_the_next_batch`·단위 `test_excluded_keys_are_neither_fresh_nor_replayed` |
| B73 | trained receipt의 기여 namespace 삭제(코드 r2 P2-2·감사 r2 P1-1 probe 1) | 첫 관측은 `global_contributor_revoked` 표지와 3시간 보류, 3시간 뒤 같은 관측이면 supersede | `global_inventory_unverified` 60초 반복 0, 원장 기한 +3시간, 확인 뒤 superseded 1·남은 gold 학습 | `test_deleted_contributor_namespace_supersedes_after_one_confirmation` |
| B74 | B73의 namespace가 확인 간격 안에 돌아옴(언마운트, 코드 r2 P3-1) | 표지 해제 후 같은 receipt 재개 | 재학습 0, 같은 job 적용 1 | `test_a_contributor_back_within_the_confirmation_keeps_the_trained_candidate` |
| B75 | namespace 기록이 읽는 중 바뀜(`input_changed`, 코드 r2 P3-1) | strict 조회의 일시 미룸, 철회 아님 | revoked 표지 0, 같은 job 유지, 다음 관측에서 적용 | `test_a_record_changing_during_the_read_holds_without_revoking` |
| B76 | prepared journal의 모든 기여 namespace 삭제, eligible 프로젝트 0 | `_empty_inventory`가 journal을 apply 차단으로 정산 | 보류·WakeRetry 0, job blocked, schedule idle, tick 4회 wake 0 | `test_pending_journal_of_deleted_namespaces_settles_without_a_hold` |
| B77 | 학습 오류 3회 block(코드 r2 P3-2, U2) | retry_at=block+1일, schedule pending, block+1일에 `queued`(failures 0, attempts 유지) | 하루 동안 3시간 timer 확인 7회에 wake 0·compute 0, block+1일에 점검 offer 1, 재학습 1·적용 1·attempts 4, 이후 idle | `test_trainer_failure_block_is_rearmed_after_a_day` |
| B78 | apply 차단 block 뒤 2일 | 재개하지 않음 | retry_at 0, 2일 뒤 dispatch에서도 blocked·trainer 추가 0 | `test_final_blocks_are_never_rearmed` |
| B79 | 학습 오류 block이 재개된 뒤 다시 3회 실패해 attempts가 `ATTEMPT_LIMIT`에 닿음(상한 6으로 주입) | `trainer_attempts_exhausted`, retry_at 0으로 종결 | 학습 6회 뒤 blocked(6,3), schedule idle, wake 0, 2일 뒤에도 trainer 추가 0 | `test_a_batch_out_of_attempts_stays_blocked` |
| B80 | 증거 없는 deferred job의 프로젝트 삭제, eligible 프로젝트 0(코드 r2 P3-4) | `close_without_inventory`가 대체 증명 뒤 supersede | superseded 1, currentJob `superseded`, schedule idle, tick 4회 wake 0 | `test_deferred_job_of_a_deleted_project_closes_without_fresh_gold` |
| B81 | prepared journal 뒤 한 기여 namespace 삭제, 다른 프로젝트에 새 gold(감사 r2 P1-1 probe 1b) | 보류 1회(3시간), 확인 뒤 옛 job supersede | 보류 `WakeRetry` reason `global_contributor_unverified`, 확인 pass에서 superseded·새 batch 적용 1, 소비는 남은 프로젝트만 | `test_prepared_journal_of_a_deleted_namespace_holds_once_then_the_rest_trains` |
| B82 | 열린 journal의 기여자가 inventory 256개 경계 밖(감사 r2 P2-2 경계) | `with_open_contributors`가 strict 직접 검사 | 보류 0, journal 재개·적용 1 | `test_open_journal_beyond_the_inventory_bound_resumes_without_a_hold` |
| B83 | 1.1.16 deferred job의 한 기여자 삭제, 남은 사례는 이미 소비(감사 r2 P2-2 probe 2a) | 남은 batch가 풀리지 않으면 supersede | 열린 job 0, schedule idle, pending 0, trainer 추가 0 | `test_deferred_job_of_a_deleted_contributor_closes_when_the_rest_is_consumed` |
| B84 | 유일한 프로젝트의 trained receipt(`queued`+`train.json`)가 남은 채 프로젝트 삭제, eligible 프로젝트 0(감사 r2 P2-2 probe 2b) | `close_without_inventory`가 표지·3시간 보류 뒤 확인 | 첫 pass 표지와 원장 기한 +3시간, 확인 pass에서 superseded·trainer 0, schedule idle, tick 4회 wake 0 | `test_receipt_of_the_only_deleted_project_closes_after_one_confirmation` |
| B85 | 학습 오류 block 뒤 프로젝트 삭제, block+1일(구현 r3 P1-1) | 재개 기한 pass가 `rearm` 뒤 inventory 0으로 `close_without_inventory`에 넘김 | 하루 동안 compute 0, 재개 pass 1에서 superseded(attempts 3·failures 0), 이후 wake 0·schedule idle. 모든 pass 뒤 원장 기한 > 종료 시각 | `GlobalWakePlan.test_a_day_old_block_of_a_deleted_project_settles_without_a_spin` |
| B86 | 학습 오류 block의 하루 대기(구현 r3 P2-1) | model-free 대기, `nextCheckAtEpoch` 덮어쓰기 0 | 30분 timer pass 47회에 `eligible_projects` 호출 0·`scheduleSeq` 변화 0·schedule `(True, None)`·wake 0, block+1일에 점검 offer 1, 재학습·적용 1. currentJob `resumeAt`=block+1일 | `test_the_rearm_wait_runs_no_compute_pass_and_keeps_its_due`·UI `a scheduled wake shows a blocked job as stopped until its rearm, and a retry as a retry` |
| B87 | 학습 오류 block의 사례를 새 batch가 소비(구현 r3 P2-2) | 소비된 block은 의무 0 | 적용 뒤 schedule idle·wake 0, timer pass 4회 compute 0, `resumeAt` 없음, block 행 유지 | `test_a_consumed_block_owes_no_wake` |
| B88 | 1.1.16 writer의 다른 family 학습 오류 block, 활성 family 적용 뒤 2일(구현 r3 P2-3) | 활성 family를 정한 pass가 다른 family block을 supersede. 포인터가 있으면 점검도 다른 family 행에 의무를 두지 않음 | 재개 0, compute 0, trainer 추가 0, 행 `superseded`(family 그대로). 포인터 뒤에 쓰인 다른 family block은 하루 뒤에도 원장 기한이 scan 의무(+3시간) 그대로, 행 blocked 유지 | `test_a_block_of_another_family_is_never_rearmed` |
| B89 | 1.1.16 writer의 다른 family 열린 deferred job, 포인터 없음 | 첫 pass가 활성 family를 정하고 그 job을 supersede | compute 1에 활성 family batch 적용, 옛 job superseded, 이후 idle | `test_an_open_job_of_another_family_closes_in_the_next_pass` |
| B90 | 두 프로젝트 batch의 prepared journal 뒤 한 namespace 삭제, 남은 프로젝트 새 gold 0(구현 r3 P2-4) | 보류 3시간 뒤 job supersede와 journal `rejected` | job superseded, journal `rejected`·cycle_id 같음, inspect pending 없음, rotation 보호 0, schedule idle | `test_a_superseded_job_rejects_its_open_journal` |
| B91 | 1.1.16 receipt의 유일한 기여자가 inventory 256개 경계 밖(구현 r3 P2-5) | `with_open_contributors`가 열린 job 기여자를 strict 직접 검사 | compute 1에 같은 job 적용, trainer 0, 이후 idle | `test_a_receipt_past_the_inventory_bound_resumes` |
| B92 | 1.1.16 deferred job(증거 없음)의 기여자가 경계 밖 | 같은 직접 검사로 학습 | compute 1에 학습·적용 1(attempts 2), 이후 idle | `test_a_queued_job_past_the_inventory_bound_trains` |
| B93 | trained receipt의 기여 namespace가 일반 파일(구현 r3 P2-6) | 정상 디렉터리 아님은 철회 | 첫 pass 표지·원장 기한 +3시간, 확인 pass에서 superseded·남은 프로젝트 학습 1, 60초 반복 0 | `test_a_file_at_a_contributor_namespace_is_a_revocation` |
| B94 | 같은 namespace가 깨진 symlink | B93과 같은 분류 | B93과 같음 | `test_a_dangling_link_at_a_contributor_namespace_is_a_revocation` |
| B95 | 같은 namespace의 권한 0(읽기 거부) | B93과 같은 분류(`_inspect_namespace`의 `PermissionError`는 확인된 비대상) | B93과 같음 | `test_an_unreadable_contributor_namespace_is_a_revocation` |
| B96 | trainer yield 3회 뒤 학습 오류 3회, `ATTEMPT_LIMIT` 6으로 주입(구현 r3 P3-1) | yield는 시작에서 더한 attempts를 돌려줌 | yield 뒤 (`deferred_priority`, attempts 0), 오류 3회 뒤 (blocked, 3, 3)·reason `trainer_failed`·retry_at=+1일, 소진 0 | `test_yields_do_not_spend_the_attempt_limit` |
| B97 | 1.1.16 writer가 자원 미룸 27회와 오류 3회로 남긴 block(attempts 30) | 재개 조건 `attempts<30` 불충족 | 2일 뒤 dispatch에서도 (blocked, 30, 3), trainer 0, schedule idle, wake 0 | `test_a_v1116_block_out_of_attempts_is_never_rearmed` |
| B98 | 철회 확인 보류 뒤 wall이 20,000초 역행(구현 r3 P3-2) | 보류 기한을 `now`+3시간으로 한 번 당겨 저장 | 원장 retry_at=now+3시간, 그 기한까지 offer 0 | `test_a_revocation_hold_after_the_clock_steps_back_waits_one_interval` |
| B99 | 학습 오류 block 뒤 wall이 20,000초 역행 | 재개 기준 `updated_at`을 `now`로 한 번 당겨 저장 | 역행 시각+1일에 재학습·적용 1(compute 1) | `test_a_rearm_after_the_clock_steps_back_waits_one_day` |
| B100 | trained receipt의 기여 namespace가 옮겨진 실재 디렉터리를 가리키는 symlink | B93과 같은 분류(symlink는 namespace가 아니다) | B93과 같음 | `test_a_link_to_a_real_namespace_is_a_revocation` |
| B101 | 1.1.16 writer의 열린 자원 미룸 job(이전 배치) + gold 추가 뒤 같은 writer의 학습 오류 3회 block(재개 가능, 더 큰 배치)(구현 r4 P1-1) | 열린 job의 fresh 키가 건너뛴 block 키의 부분집합이면 대체로 닫는다 | dispatch 1에 (superseded, 1, 0)·(blocked, 3, 3), trainer 0, 큐 0, 원장 기한 = block의 `updated_at`+1일 | `test_r14_resumable_overlap_closes_in_one_pass` |
| B102 | 1.1.16 writer의 queued job, pass가 진행 없이 끝나기를 5회(r5 P2-5) | pass 종료 보류가 같은 상태에서 2배 | dispatch 간격 0·60·120·240·480초, trainer 0 | `test_r09_passes_without_progress_back_off` |
| B103 | B101의 block을 자원 미룸 27회+오류 3회(attempts 30 최종)로, 2일 뒤 | B101과 같은 정리 | dispatch 1에 (superseded, 1, 0)·(blocked, 30, 3), trainer 0, 큐 0, 원장 기한 없음 | `test_r15_final_overlap_closes_and_owes_nothing` |
| B104 | 같은 상태로 정산 13회, 이어서 상태 변경 | 보류 60·120·240·480초…상한 86,400초, 보류 안의 재정산은 보류 유지, 상태가 바뀌면 60초 | 백오프 [60, 120, 240, 480, …, 86,400], 재정산 변화 0, 변경 뒤 60 | `test_r08_hold_doubles_while_the_state_holds_and_resets_on_change` |
| B105 | 보류 중 wall이 2일 역행(r5 P2-5) | 보류 `until`을 `now`+백오프로 CAS 한 번 | 저장 1회, 다음 점검 변화 0, 그 시각 dispatch 1 | `test_r07_rollback_sets_the_hold_once` |
| B106 | 1.1.16 writer의 queued job과 열린 journal, 빈 큐, 50ms 늦게 깨는 실제 timer(r5 P1-1) | 점검이 원장 기한(즉시)에 offer | dispatch [1], 학습 1, 원장 applied·journal activated, 큐 0 | `test_r01_late_timer_dispatches_a_released_queued_job_once`·`test_r02_late_timer_dispatches_an_open_journal_once` |
| B107 | live 시계에서 trainer가 600초 걸려 실패하기를 3회(구현 r4 P2-2) | 오류 시각 = trainer 종료 시각, 기한은 원장에만 | 1회째 (retry_failed, updated_at=종료 시각), 원장 기한 = retry_at, 큐 0. 3회째 (blocked, updated_at=종료 시각), 원장 기한 = 종료 시각+86,400초 | `test_r16_trainer_errors_are_stamped_at_the_trainer_end` |
| B108 | 포인터 없음, 1.1.16 writer의 다른 family block(3, 3)이 재개 기한 지남(구현 r4 P3-1). 모든 프로젝트가 inventory 경계 밖이면 contributor가 확인되는 block의 family(r5 P3-1) | family를 먼저 정하고 그 family만 rearm | 구 family 행 (superseded, 3, 3), 학습 1(배치 크기 일치). 경계 밖: (good, applied, 4, 0)·(stale, superseded, 3, 3) | `test_r17_no_pointer_rearms_only_the_chosen_family`·`test_r10_out_of_bound_first_family_keeps_the_other_familys_failures` |
| B109 | 1.1.16 writer의 Selector delayed 행(R7). 원장 기한보다 이른 행, 늦은 행 | 이른 행: 원장만 읽고 pass 없이 ACK. 늦은 행: 원장 기한에 점검이 지금으로 당김 | 이른 행: dispatch 1·Selector pass 0·trainer 0, 이후 행 0. 늦은 행: dispatch 1·학습 1, 이후 행 0 | `test_r11_released_early_delayed_wake_is_acked_without_a_pass`·`test_r12_released_late_delayed_wake_is_pulled_to_the_ledger_due` |

### M. 전역 wake 계산 열거 — 276칸

`GlobalWakeMatrix.test_every_cell_wakes_later_and_settles`가 job 상태 13 × inventory 6 × family(활성·다른) × wall(정상·역행)을 모두 돈다. 행은 실제 writer가 쓴다: journal·applied는 compute pass, receipt는 1.1.16 `finish_child`, 나머지는 `_ensure_job_rows`·`_persist_trained_evidence`·`_record_train_error`·`_record_fenced`·`_supersede_obsolete_jobs`다. 역행 칸은 행을 20,000초 뒤 시각으로 쓰고 wall을 기준 시각에 둔다. 다른 family 칸은 family `d`×64로 쓴 job이고, pass가 쓰는 상태(job 없음·journal·applied)는 활성 family만 있다(—). 각 칸은 점검과 그 점검이 넣은 지금 실행 wake의 dispatch를 최대 14회 돈다. 모든 칸에서 큐의 전역 행은 due ≤ 점검 시각(지금 실행)이고, pass가 끝나면 큐가 비고 원장 기한은 없거나 종료 시각보다 늦다. 14회 안에 의무가 0이 되고, 이어 같은 drive를 한 번 더 돌면 compute 0·wake 0이다. 값은 `<compute 실행 수>:<칸 job의 최종 상태>`이고 `-`는 칸의 job 행이 없다는 뜻이다. compute 실행 수는 dispatch한 pass의 수이며, 칸마다 trainer 호출 수는 단정하지 않는다.

| job 상태 | inventory | 활성 family·정상 | 활성 family·역행 | 다른 family·정상 | 다른 family·역행 |
| --- | --- | --- | --- | --- | --- |
| job 없음(gold만) | 정상 | `0:-` | `0:-` | — | — |
| job 없음(gold만) | namespace 부재 | `0:-` | `0:-` | — | — |
| job 없음(gold만) | 256개 경계 밖 | `0:-` | `0:-` | — | — |
| job 없음(gold만) | 프로젝트 삭제 | `0:-` | `0:-` | — | — |
| job 없음(gold만) | namespace가 파일 | `0:-` | `0:-` | — | — |
| job 없음(gold만) | 깨진 symlink | `0:-` | `0:-` | — | — |
| `queued`(증거 없음) | 정상 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| `queued`(증거 없음) | namespace 부재 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| `queued`(증거 없음) | 256개 경계 밖 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| `queued`(증거 없음) | 프로젝트 삭제 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| `queued`(증거 없음) | namespace가 파일 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| `queued`(증거 없음) | 깨진 symlink | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 1.1.16 trained receipt | 정상 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 1.1.16 trained receipt | namespace 부재 | `2:superseded` | `2:superseded` | `2:superseded` | `2:superseded` |
| 1.1.16 trained receipt | 256개 경계 밖 | `1:applied` | `1:applied` | `2:superseded` | `2:superseded` |
| 1.1.16 trained receipt | 프로젝트 삭제 | `2:superseded` | `2:superseded` | `2:superseded` | `2:superseded` |
| 1.1.16 trained receipt | namespace가 파일 | `2:superseded` | `2:superseded` | `2:superseded` | `2:superseded` |
| 1.1.16 trained receipt | 깨진 symlink | `2:superseded` | `2:superseded` | `2:superseded` | `2:superseded` |
| trained 증거 | 정상 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| trained 증거 | namespace 부재 | `2:superseded` | `2:superseded` | `2:superseded` | `2:superseded` |
| trained 증거 | 256개 경계 밖 | `1:applied` | `1:applied` | `2:superseded` | `2:superseded` |
| trained 증거 | 프로젝트 삭제 | `2:superseded` | `2:superseded` | `2:superseded` | `2:superseded` |
| trained 증거 | namespace가 파일 | `2:superseded` | `2:superseded` | `2:superseded` | `2:superseded` |
| trained 증거 | 깨진 symlink | `2:superseded` | `2:superseded` | `2:superseded` | `2:superseded` |
| prepared journal | 정상 | `1:applied` | `1:applied` | — | — |
| prepared journal | namespace 부재 | `1:blocked` | `1:blocked` | — | — |
| prepared journal | 256개 경계 밖 | `1:applied` | `1:applied` | — | — |
| prepared journal | 프로젝트 삭제 | `1:blocked` | `1:blocked` | — | — |
| prepared journal | namespace가 파일 | `1:blocked` | `1:blocked` | — | — |
| prepared journal | 깨진 symlink | `1:blocked` | `1:blocked` | — | — |
| 자원 미룸 | 정상 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 자원 미룸 | namespace 부재 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 자원 미룸 | 256개 경계 밖 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 자원 미룸 | 프로젝트 삭제 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 자원 미룸 | namespace가 파일 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 자원 미룸 | 깨진 symlink | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 우선순위 양보 | 정상 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 우선순위 양보 | namespace 부재 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 우선순위 양보 | 256개 경계 밖 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 우선순위 양보 | 프로젝트 삭제 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 우선순위 양보 | namespace가 파일 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 우선순위 양보 | 깨진 symlink | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 상태 확인 대기 | 정상 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 상태 확인 대기 | namespace 부재 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 상태 확인 대기 | 256개 경계 밖 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 상태 확인 대기 | 프로젝트 삭제 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 상태 확인 대기 | namespace가 파일 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 상태 확인 대기 | 깨진 symlink | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 학습 오류 1회 | 정상 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 학습 오류 1회 | namespace 부재 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 학습 오류 1회 | 256개 경계 밖 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 학습 오류 1회 | 프로젝트 삭제 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 학습 오류 1회 | namespace가 파일 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 학습 오류 1회 | 깨진 symlink | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 학습 오류 block | 정상 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 학습 오류 block | namespace 부재 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 학습 오류 block | 256개 경계 밖 | `1:applied` | `1:applied` | `1:superseded` | `1:superseded` |
| 학습 오류 block | 프로젝트 삭제 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 학습 오류 block | namespace가 파일 | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| 학습 오류 block | 깨진 symlink | `1:superseded` | `1:superseded` | `1:superseded` | `1:superseded` |
| fence block | 정상 | `0:blocked` | `0:blocked` | `0:blocked` | `0:blocked` |
| fence block | namespace 부재 | `0:blocked` | `0:blocked` | `0:blocked` | `0:blocked` |
| fence block | 256개 경계 밖 | `0:blocked` | `0:blocked` | `0:blocked` | `0:blocked` |
| fence block | 프로젝트 삭제 | `0:blocked` | `0:blocked` | `0:blocked` | `0:blocked` |
| fence block | namespace가 파일 | `0:blocked` | `0:blocked` | `0:blocked` | `0:blocked` |
| fence block | 깨진 symlink | `0:blocked` | `0:blocked` | `0:blocked` | `0:blocked` |
| `superseded` | 정상 | `0:superseded` | `0:superseded` | `0:superseded` | `0:superseded` |
| `superseded` | namespace 부재 | `0:superseded` | `0:superseded` | `0:superseded` | `0:superseded` |
| `superseded` | 256개 경계 밖 | `0:superseded` | `0:superseded` | `0:superseded` | `0:superseded` |
| `superseded` | 프로젝트 삭제 | `0:superseded` | `0:superseded` | `0:superseded` | `0:superseded` |
| `superseded` | namespace가 파일 | `0:superseded` | `0:superseded` | `0:superseded` | `0:superseded` |
| `superseded` | 깨진 symlink | `0:superseded` | `0:superseded` | `0:superseded` | `0:superseded` |
| `applied` | 정상 | `0:applied` | `0:applied` | — | — |
| `applied` | namespace 부재 | `0:applied` | `0:applied` | — | — |
| `applied` | 256개 경계 밖 | `0:applied` | `0:applied` | — | — |
| `applied` | 프로젝트 삭제 | `0:applied` | `0:applied` | — | — |
| `applied` | namespace가 파일 | `0:applied` | `0:applied` | — | — |
| `applied` | 깨진 symlink | `0:applied` | `0:applied` | — | — |

활성 family의 열린 job은 정상·경계 밖 inventory에서 학습·적용 1회, 기여자가 없거나 정상 디렉터리가 아니면 supersede한다. trained 증거가 있으면 철회 확인 보류 3시간 뒤 두 번째 pass에서 닫는다. prepared journal은 기여자가 사라지면 `_empty_inventory`가 apply 차단으로 정산한다. 학습 오류 block은 하루 model-free 대기 뒤 재학습하고, 다른 family 행은 첫 pass에서 supersede한다. fence block·`superseded`·`applied`는 compute 0이다.

### C. 관측자·정책·footprint — 27칸

| ID | 입력 | 이번 및 다음 판정·단정 | 회귀 시험 |
| --- | --- | --- | --- |
| C01 | 마지막 index veto 뒤 첫 fresh good이 calm, +5초 또는 +8초 | 두 간격 모두 첫 good에서 허용 1, 새 window reset 0. +4초는 미룸 1 | `test_index_cooldown_finishes_on_first_fresh_calm_observation` — 각 초기 거절 뒤 +4초 거절, fresh +5·+8초 승인과 latch 해제 |
| C02 | 마지막 learning 공유 veto t=0. 첫 drain은 기본 정책 통과 busy 표본을 t=0~55에, 다음 drain은 t=65에 얻음 | 기존 `Coordinator.check`가 같은 latch에서 sticky를 기록. 첫 drain dispatch 0, t=65에 dispatch·pause 해제 각 1. 실제 veto가 계속되면 dispatch 0 | `test_learning_busy_cooldown_matures_between_bounded_drains` — 첫 bounded drain runs=0, 다음 drain runs=1과 latch 해제 |
| C03 | 공유 pause 뒤 monitor가 기본 정책 통과 busy 표본을 t=0,8,…,64에서 관측. due wake 1 | t=56까지 spawn 0, 마지막 t=64에서 wake·pause 해제 각 1. 별도 probe·gap 리셋 0 | `test_monitor_slow_probe_cannot_restart_batch_cooldown` — 8초 tick의 앞쪽 wake 0, 경계 후 wake 1과 latch 해제 |
| C04 | 제품 sync warm attach의 unsealed fill 및 sealed current | fill acquire의 latch 판정 1·1277 callback 0, sealed current는 둘 다 0. 주입 starter에서 callback 호출을 별도로 단정 | `test_selected_sync_observes_once_per_acquire_not_per_fill` — 실제 fill의 index_check 1·추가 표본 0, current는 추가 호출 0, 주입 starter는 재검사 1 |
| C05 | learning strict 0.8 또는 높은 메모리 정책과 낮은 메모리 정책 교차 | strict 반환은 미룸, 다른 정책이 기준 충족 시 통과. 공유 latch 추가 쓰기 0, 정책 키 0 | `test_project_specific_veto_does_not_repause_other_training` — 별도 cap의 CPU·메모리 거절당 공유 파일 미생성, 다른 lease 1회 |
| C06 | 기본 프로젝트 load 0.9, 공용 runtime은 ready, 기존 전역 due도 있음 | 프로젝트 spawn·`starts` 증가 0, 해당 wake는 uncounted pending 1. 전역 제어 pass 실행 1. load 0.8에서 프로젝트 spawn 1 | `test_scoped_project_preflight_uses_enrolled_load_limit` — load 0.9는 pending·attempts=0·Popen 0, 전역 처리 1, 0.8에서 Popen·starts 1 |
| C07 | footprint/profile 없는 fresh 전역 요청, 1,024–5,119MiB available | preflight도 `memory_reserve`; job·cycle·trainer 0, schedule retry 1. 기존 due job 변형은 attempts·failures 유지 | `test_global_cold_preflight_matches_training_reserve_without_attempt` — 5,119에서 job/cycle/trainer 0과 schedule+300, 기존 원장의 보존은 B47 |
| C08 | 전역 preflight는 5,120MiB 통과, launch 전 새 표본은 5,119MiB | acquire 직전 memory veto, 새 job/attempt/trainer 0. 같은 policy로 다음 5,120MiB에서 trainer 1 | `test_global_training_rechecks_the_same_envelope_with_a_fresh_sample` — 표본 5,120→5,119에서 job/trainer 0, 다음 정상 표본에서 attempt·trainer 1 |
| C09 | 가짜 trainer 정상 종료, 원본 telemetry peak 1,945MiB와 샘플 2개 | 유효 footprint 1, 이후 estimate peak 2,918·필요량 3,942MiB. 원래 runtime RSS cap 4,096MiB 유지 | `test_global_trainer_records_observed_footprint_with_policy_and_resources` — 정확한 원본 telemetry로 record 1, 시작 예산 3,942와 child cap 4,096 |
| C10 | 샘플 1개·실패/미측정·손상·다른 증명 또는 프로세스당 128그룹을 넘길 수 있는 경로, 첫 학습 available 3,788MiB | 선택한 envelope는 5,120MiB, trainer 0, 진단에 required/available 1건. 같은 가용량의 다음 표본에서도 hard veto | `test_global_first_training_keeps_default_without_valid_memory_evidence` + `test_uncoordinated_shared_and_cli_training_keep_the_conservative_floor` — 무효 실측은 5,120 요구, legacy/직접은 5,119 호출 0·5,120 호출 1 |
| C11 | 기존 reviewed adaptive profile 있음 또는 scope/device가 다른 예산 | 승인된 profile만 기존 검증의 additive 평가로 사용해 충분하면 1회, 부정합 예산은 조기 trainer 0. footprint 적용으로 profile을 재작성하는 횟수 0 | `test_global_admission_uses_only_reviewed_cold_memory_envelope` — 기기 불일치 veto, 승인 profile 1 lease, 증명 probe 0·footprint 바이트 동일 |
| C12 | Teacher 정상 종료 뒤 default-teacher 위임 및 pending TRAINING_HANDOFF, 로컬 train reserve 미달 | training-only worker는 기존 최소 gate 뒤 실제 위임 수행 1, 로컬 trainer 0, 전역 wake 1. 전역 trainer는 별도 자원 평가 | `test_training_only_child_can_handoff_without_local_trainer_reserve` — 출시된 Teacher handoff 상태에서 Popen 1은 training-only, 전역 wake 1·로컬 trainer 0 |
| C13 | 같은 모델·runtime·adapter·view·device에서 단일 job의 cold·resume·artifact 저장을 모두 측정, 설치별 측정 없음 | yield 경계가 있는 경로는 프로세스별 peak의 최대에서 시작 예산을 계산한다. 그룹 상한 또는 identity 불일치 시 적용 0. 날짜·모델 SHA·그룹 상한·프로세스 수를 표시 | `test_global_and_matching_project_use_reviewed_first_training_estimate`는 식별자별 일치·불일치를 단정한다. `test_reviewed_mps_measurement_sets_bounded_training_start_budget`은 승인 peak 2,050·envelope 3,075·출처·4,098 거절·4,099 승인·그룹 무제한 경로 적용 0을 단정한다 |
| C14 | 첫 정상 완료 및 유효 peak telemetry | 설치별 writer 1, 초기 측정과 max 반영. cap과 기존 요청 identity 차이 0 | `test_global_trainer_records_observed_footprint_with_policy_and_resources` + `test_peak_above_initial_estimate_raises_next_admission_floor` — record 1회와 원래 child 정책 유지, 설치 peak 우선 및 file bytes 미변경 |
| C15 | 설치 실측이 최초 추정치보다 큼, 여유 포함 승인 상한 이내 | 추정치 인상 1, 새 required 미만 시작 0, 경계에서 1. 같은 값 재기록 0 | `test_peak_above_initial_estimate_raises_next_admission_floor` — 설치 peak가 최초 추정 초과, 3,941 거절·3,942 허용 및 동일 값 파일 바이트 유지 |
| C16 | raw peak 자체가 승인 상한 초과 | raw 초과 시 중단/cleanup 1, 성공 footprint 0, fence 1. 같은 job은 원장 종결(`blocked`, `training_peak_above_approved_cap`)로 끝나 재시작·wake 0. 새 gold의 새 shape는 실행 1 | 전역 `test_training_peak_above_approved_cap_blocks_the_profile` — job blocked·fence 파일 1·같은 batch handoff `no_new_gold`·idle tick trainer 0·새 gold 학습 1. 프로젝트 `TrainerDeferrals.test_a_peak_above_the_approved_cap_blocks_the_shape_and_new_gold_trains`. UI `학습 중단 · 메모리 상한 초과` |
| C17 | 전역 3시간 지난 첫 legacy latch 또는 프로젝트 cooldown | 잔여 5/60초로 예약, 추가 10800/300초 backoff 0, 기한 뒤 승인 시 실행 1. 열린 job은 reason과 due만 잔여로 갱신 | `test_batch_recovery_retry_uses_remaining_time_not_job_backoff` — 회복 잔여 4초의 pending wake와 job due=now+4, attempts·failures 유지, 만기 trainer 1. `test_v1116_paused_latch_three_hours_old_uses_the_fallback_window` — 1.1.16 writer의 3시간 지난 paused latch에서 due 5·job `('deferred_resource','resource_recovery_hysteresis',now+5,1,0)` |
| C18 | 부모 measured view와 자식 원 정책, 또는 nonforeground preparation | 자식 OS veto를 부모가 관측. preparation latch I/O 0, 정책별 키 0 | `test_parent_and_training_step_share_pressure_cooldown_with_distinct_envelopes` — 같은 공유 latch에서 자식 거절을 부모가 확인하고 preparation은 공유 파일 무변경 |
| C19 | raw 2,731 또는 3,000MiB, 추정 envelope 4,097 또는 4,500MiB, cap 4,096 | 진단 1, admission peak 4,096, 필요량 5,120. 그 경계에서 런타임 및 trainer 시작 1, 영구 차단 0 | `test_estimated_margin_over_cap_still_allows_training_at_capped_budget` — 두 raw peak에서 cap 4,096과 clipped=true, 5,119 거절·5,120 lease 승인 |
| C20 | `wiring.learning`의 실제 dispatcher에서 새 preflight 미룸 또는 확인된 ResourceDeferred, maintenance done | typed uncounted pending 1, ACK·삭제·starts 증가 0. 기존 cap 직전에도 유지, due와 정상 probe 뒤 worker 1 | `test_learning_wiring_propagates_preflight_retry_without_ack` — 일반 정산으로 attempts=287을 만든 뒤 typed 오류에서 같은 revision·attempts 유지·spawn 0, due에 spawn·starts 1 |
| C21 | 위임 비활성화 또는 일반 로컬 프로필, Teacher 다음 training-only, 5,120MiB 미만 | 실제 train/evaluate 분기에서 additive veto, trainer 0·미룸 1, 기존 권한 및 maintenance 적용 | `test_training_only_local_path_still_checks_additive_budget` — 실제 training-only 자식이 evaluation branch에서 memory_reserve, deferred 1·evaluated 0 |
| C22 | 0.8 정책에서 0.79↔0.85 진동, 다른 작업은 자체 cap에 들어옴 | 0.85 CPU 거절은 해당 wake만 60초 예약, 시도·공유 timestamp 증가 0. 60초 전 .79에 spawn 0, 이후 fresh 정상은 1. 다른 작업은 자기 기준으로 진행 | `test_project_cpu_boundary_throttles_its_wake_without_cross_policy_latch` — 0.85에서 60초 pending·공유 latch 없음, 0.79 즉시 spawn 0·due에 1 |
| C23 | 손상된 `trainerArgv`(세 문자열 아님) | cold 측정 생략, 기본 예산 유지. TypeError 0, 기본 envelope 1 | `test_malformed_trainer_argv_keeps_the_default_budget` |
| C24 | 프로젝트 trainer의 진행 없는 `ResourceDeferred` | job defer의 delay는 `WakeRetry` 잔여, 결과에 `retryInSeconds`. 진행 있음은 `PROGRESS_SECONDS`, 진행 없음은 거절 잔여, failures 증가 0 | `TrainerDeferrals.test_a_trainer_yield_without_progress_comes_back_with_its_own_delay` |
| C25 | `trainerArgv`가 list가 아님(None·정수·문자열·tuple, 감사 r2 P3-5) | `_cold_measurement` 단독 호출이 None. TypeError 0 | `test_cold_measurement_alone_refuses_a_trainer_argv_that_is_not_a_list` |
| C26 | fence 1개 기록 뒤 `check_limit` 단독 호출(감사 r2 P3-1) | 같은 shape만 `training_peak_above_approved_cap` 거절(rawPeakMib=cap+1), 다른 shape 통과 | `test_check_limit_alone_refuses_only_the_fenced_shape` |
| C27 | fence 파일 읽기 거부(EACCES) 중 새 상한 초과 표본(감사 r2 P3-1) | `record_limit` True, 기존 fence 바이트 그대로 | `test_record_limit_keeps_an_unreadable_fence_file_as_it_is` |

합계 916칸이다(A 480, W 24, B 109, M 276, C 27). A·W·C는 실제 `Coordinator` writer와 admission을 호출하고 시계·관측·실행 seam에 입력을 주입한다. 출시 입력은 `git archive v1.1.16`으로 푼 전체 트리에서 별도 Python으로 실행한 출시 writer가 기록한다. 현재 코드는 임시 DB·latch·영수증 파일만 이어서 읽는다. 손상은 실제 writer의 파일을 잘라 주입한다. `ResourceDeferred`나 일반 예외는 probe/trainer seam에 주입한다. `global_jobs` 직접 INSERT·status 강제 변경 없이 여러 cycle을 만든다. 일시 조건이 해소된 뒤 정산이나 실행이 영구 미룸에 남는 칸은 0개다. 배치/질의 admission 자체는 A에서 판정한다. worker·timer·실제 요청과 대시보드 라벨은 W·B·C 및 UI 라벨 시험에서 확인한다. 선택 키와 due 외에 job/cycle 상태, trainer/Popen, queue revision, 보호 case 수, apply 및 consumption 개수를 단정한다. 벽시계 sleep과 실제 모델 호출은 사용하지 않는다.

## CodeGraphContext 영향 확인

`73117ef6`의 관련 추적 파일 57개와 `v1.1.16`의 56개를 `git archive`에서 추출해 별도 그래프에 색인한다. 두 버전 합계 113파일의 색인이 완료된다. `find_callers`·`find_importers`와 경로를 제한한 `CALLS` 조회를 대조한다. 이름이 같은 테스트 대역, 두 스냅샷 사이에 연결된 edge, JSX 요소와 callback 인자, lazy import 및 SQL 문자열은 `rg`·`git grep`·태그의 대응 파일과 대조해 정리한다. 아래 등록 지점과 영속 쓰기·읽기 지점은 두 버전에서 같다. 배포된 1.1.16의 소스 기준이며 아래 기준과 구현 스냅샷의 reader/writer를 함께 대조한다.

구현 경계를 포함하는 격리 스냅샷도 `codegraphcontext update`로 다시 색인한다(94파일, 함수 1,972개, CALLS 13,580개). `CALLS` 조회에서 admission·latch, Selector 재조정·적용, `WakeQueue.offer`·`wake_queue`를 확인하고, 간접 호출과 SQLite writer는 아래 소스 위치와 대조한다. 시험 기반의 두 번째 프로젝트 등록은 `setUp → add_second_project → _enroll_second_project`를 그래프에서 확인한다. 상속된 fixture 호출은 소스에서 대조한다. 기존 전역 Selector 통합 시험의 두 프로젝트 등록은 유지하고, admission 회귀는 B34에서만 두 번째 프로젝트의 실제 등록과 gold를 요구한다. [test_global_selector.py:153](../../memvane/learning/tests/integration/test_global_selector.py#L153), [global_admission_fixture.py:99](../../memvane/learning/tests/integration/global_admission_fixture.py#L99), [test_global_admission_handoff_1117.py:26](../../memvane/learning/tests/globalwake/test_global_admission_handoff_1117.py#L26)

| 심볼 | 제품 호출·전달 | 시험 호출·검증과 구현 영향 |
| --- | --- | --- |
| `Coordinator.index_check` | `index_activity`와 `product_sync_worker._schema3_vector_context`의 주입 starter callback은 batch 모드다. 운영 warm attach는 `index_activity`만 통과한다. `embed_resident.admit_query`는 query 모드, `resident_service.default_admit`는 cold 모드다. `runtime/types.py:97`의 Protocol과 `runtime/api.py:162`의 경계 반영 | `runtime/tests/integration/test_index_admission_119.py:62,90,119`의 락 격리·sync 회복·reclaim, `learning/tests/integration/test_training_yield_resume_119.py:116,211`의 index demand/양보, embed/owner 대역의 계약. 대역 정의 `tests/support/sync_harness.py:27`, `sync/tests/support.py:62`, `resident/tests/unit/test_fixture_admission.py:19`. [resource_coordination.py:266](../../memvane/runtime/resource_coordination.py#L266), [product_sync_worker.py:1273](../../memvane/sync/product_sync_worker.py#L1273) |
| `Coordinator._admit`, `_recovery_wait` | `check_owned_preparation:179`, `check:304`, `index_check:310`, `preparation_step:409`, `training:421`, `step:437`, `activity:451`에서 `_admit`을 호출한다. `_recovery_wait:243`는 `_admit:284`의 상태 갱신에서 호출한다. `runtime_work.drain`·`runtime_monitor.run`·`runtime_admission`의 preflight, startup/provider/preparation/step, `TrainingGuard.step`, `automatic_staging`의 두 training 호출, `local_cycle`의 step과 전역 `_train_artifact`가 이를 사용한다 | `runtime/tests/unit/test_context_learning_recovery_latch.py`, `test_runtime_hardening.py:30,43,55`, `test_platform_resource_policy.py:135`, `runtime/tests/integration/test_index_admission_119.py:90`, `test_training_guard.py`, `test_runtime_resources.py`, `test_runtime_monitor.py`, `learning/tests/integration/test_context_learning_coordination.py:34`. 기존 sparse gap 무한 reset·손상 파일 fail-closed 단정은 A·W의 캐시 계약으로 교체. startup/cleanup 오류 단정은 유지 |
| `admit_query` | `resident.api:10`의 forwarder를 `selected_recall._make_vector_source.vector_source:80`, `wiki_compile_retrieval.query_provider:418`이 호출한다. 구현의 fixture branch는 `provider/fixture_port.py:220`의 명시 거절 seam으로 분기한다 | `resident/tests/integration/test_embed_resident.py:127`, `resident/tests/unit/test_fixture_admission.py:41,47`, `runtime/tests/integration/test_index_admission_119.py:83`, `recall/tests/integration/test_priority3_admission_fixture.py:19,28`, `test_search_need_l3.py:122`, `host/tests/integration/test_read_proof_hooks.py:50,80,122`, `wiki/compile/tests/integration/test_retrieval_overlay.py:58`, `tests/support/test_support.py:155`와 `tests/support/fake_provider.py:28`의 fixture API 검사 |
| `default_admit` | `Service.__init__:711` 기본 callback → `_load_attested:1362,1393` → `default_start_worker:700` → `embed_resident.start_attested_worker:614` → provider start와 GPU→CPU restart에서 callback 실행 | `test_owner_contention.py:29,174`의 순서·격리, `test_admission_recovery.py:21`의 실제 retry window, `resident/tests/model/resident_embed_smoke.py:44`의 전달. provider 시작·재시작에서 각각 최신 관측 1회. [local_embed_service.py:186](../../memvane/provider/adapters/local_embed_service.py#L186), [local_embed_service.py:309](../../memvane/provider/adapters/local_embed_service.py#L309) |
| `_record_train_error` | 직접 호출은 `_ensure_trained:574`다. `_execute_cycle_locked` → `run_cycle` → `run_wake`의 상태 계약으로 전달한다 | `test_global_selector.py`가 `run_cycle`과 `run_wake`를 통해 간접 검증한다. B06·B11–B15·B19에서 실제 writer의 retry_at, job/cycle, wake를 함께 단정 |
| `_offer_wake`, `schedule_due` | `_offer_wake:227`는 `_ensure_trained:546`, `_finish_schedule:611`, `schedule_if_needed:743`에서 호출한다. `schedule_due`의 현재 소비자는 `_ensure_trained:543`과 `schedule_if_needed:740`이다. 전역 dispatch와 프로젝트 handoff 외에 독립 reconcile을 연결한다 | `test_global_selector_rules.py:56`에서 `schedule_due` 직접, `test_global_selector.py:269,395,741,802,853`에서 cycle·handoff·재개·remaining wake 간접. `app/tests/unit/test_runtime_handlers.py:61`과 런타임 `test_runtime_wake_queue.py`의 실제 등록/ACK 계약. `test_worker_teacher_121.py:102`, `test_carry_122.py:66`의 프로젝트 위임도 점검 |
| `GlobalSelectorSection` | `globalStatus:105`를 `GlobalSelectorCard:233`과 `ProjectGlobalSelectorBanner:332`가 공유한다. `globalSelectorRetryLabel`의 소비자는 상태 fallback, 예약 wake 상태, `RecentGlobalCycles:193` 세 곳이다. `RuntimePage.tsx:24,540,789`가 card와 프로젝트 banner 및 opt-out banner를 가져온다. `runtime_adapters._global_selector_state:368`와 `learning_overview:669`가 `learning.api.inspect_project`의 결과를 runtime/project DTO로 전달한다. `ui/src/api/types.ts:682`와 배포 UI bundle도 후속 구현의 영향 범위다 | 기존 `ui/tests/integration/test_runtime_learning_api.py:169,236,261,390`은 조회·wake 라벨·DTO를 검증한다. `global-selector-retry.test.mjs`가 네 retry 상태의 실제 라벨과 terminal의 미분류를 단정하고, B11–B15·B19는 원장 상태의 DTO를 확인한다. [GlobalSelectorSection.tsx:178](../../ui/src/components/GlobalSelectorSection.tsx#L178), [RuntimePage.tsx:718](../../ui/src/pages/RuntimePage.tsx#L718) |

import 경계는 다음과 같다. `resource_coordination`은 runtime의 `api`·`resource_report`·`runtime_admission`·`runtime_work`가 직접 참조하고, learning/sync/resident의 coordinator는 runtime API로 받는다. `embed_resident`와 `resident_service`는 `resident.api` 및 서로의 launch/adopt 코드를 참조한다. `global_selector`는 `learning/api.py`·`project_inspection.py`·`shared_run.py`·`case_rotation.py`·`selection_read.py`·`live_select.py`·`global_selector_apply.py`에서 읽거나 호출한다. `global_selector_rules`는 `global_selector`·`global_selector_apply`·`global_selector_read`·`selection_read`·`live_select`가, `global_selector_read`는 `global_selector`·`global_selector_apply`가 사용한다. 기존 active pointer reader는 새 retry status를 근거로 모델을 바꾸지 않는다. [runtime/api.py:162](../../memvane/runtime/api.py#L162), [resident/api.py:6](../../memvane/resident/api.py#L6), [selection_read.py:42](../../memvane/learning/context_learning/selection_read.py#L42), [live_select.py:61](../../memvane/learning/context_learning/live_select.py#L61)

| 영속 상태 | 현재·1.1.16 writer | 현재·1.1.16 reader 및 1.1.17 영향 |
| --- | --- | --- |
| `index-recovery.json` | `Coordinator._admit:255`의 hard pause, `_recovery_wait:234,239,241`의 window/reset/clear, 공통 `_save_private:170` | `_admit:251`만 제품 파일을 읽는다. `index_check`의 sync·resident·query 경로는 위 표에 있다. `test_index_admission_119.py:97,126,142,148`의 파일 생성 확인 및 시험 초기화. 새 코드는 sync batch와 resident cold start에서 읽고 쓴다 |
| `resource-recovery.json` | 동일 writer, `_admit:243`의 기본 파일명에서 호출 | `_admit:251`의 판정과 `project_worker._record_deferral:79`의 진단 `latchPaused`. 새 판정은 drain/monitor 및 배치 공통의 공유 pause 조건을 적용한다. 진단은 현재 epoch/정책 판정 결과를 먼저 사용하고, 기초 필드가 없으면 unknown으로 표시한다. `test_context_learning_recovery_latch.py:35,43`의 직접 확인, `test_context_learning_coordination.py:34`의 손상 주입, `test_index_admission_119.py:66,98`의 격리 시험 |
| `global_jobs` | `global_selector._db:87` 스키마, `_ensure_job_rows:402,404,407` id 생성/attempt, `_record_train_error:420–424` retry/failures, `_persist_trained_evidence:310` trained, `_record_activated:290` applied, `_supersede_obsolete_jobs:262,273` superseded, `_record_apply_blocked:567` blocked | `_blocked_job:393` status/reason, `_ensure_job_rows:402` 존재, `_record_train_error:420` failures, `_supersede_obsolete_jobs:262` open job manifest, `global_selector_read._db_rotation_state:274`→`rotation_membership`→`case_rotation.py:85,151`의 보호/시그니처. 현재 writer 외에 retry_at을 소비하는 제품 경로는 없다. 새 runnable 조회, supersede, 회전과 상태 진단이 같은 open status 분류를 공유한다 |
| `global_cycles`의 UI 상태 | jobs와 같은 트랜잭션의 `_ensure_job_rows:409`, `_record_train_error:425`, `_persist_trained_evidence:308`, `_record_activated:292`, `_supersede_obsolete_jobs:276`, `_record_apply_blocked:569` | `global_selector_read._recent_cycles:192`, `_db_rotation_state:258`의 applied consumption, `global_selector._existing_trained:369`, `_consumed_keys:216`과 `_reconcile_activated_journal:442`의 게시 복원. UI 이력의 reason 그룹과 현재 job의 retry 상태를 실제 원장에서 파생 |
| `global-schedule.json` | `global_selector_apply.write_schedule:595`를 `_record_activated:296`과 `_ensure_trained:527,541`에서 호출. 새 schedule 완료 쓰기는 `_execute_cycle_locked`의 활성화 후속에서 처리하고 기동 힌트·handoff·idle까지 짧은 `global-schedule.lock`과 `scheduleSeq`로 직렬화 | `read_schedule:584`의 writer merge, `_ensure_trained:517`, `schedule_if_needed:681`, `global_selector_read.inspect_global_state:239`, 새 timer/hook·resident의 bounded snapshot. 현재 due와 마지막 성공 시각은 독립 필드 |
| `runtime-wakes.sqlite3`의 전역 키 | `WakeQueue.offer:154`, `_upsert:218`, `_promote_overflow:293`, `drain:312,342,370–380` | `drain`, `timer:609`, `runtime_monitor.run`, `runtime_work.snapshot_readonly:743`→`runtime_adapters._runtime_snapshot:161`→`RuntimePage.globalSelectorWake:718`. 독립 reconcile은 runtime의 기존 timer/worker lease와 같은 revision-scoped settle을 사용한다. 읽기 전용 snapshot은 재조정을 시작하지 않는다 |
| `WakeQueue.offer`의 `now` | 전역 `_offer_wake`는 전달받은 queue의 시계로 재등록한다. `global_selector_recovery._reconcile_locked`는 timer가 받은 `now`를 전달한다. `WakeQueue.put`은 받은 `now`를 넘기며, `runtime_work.request`는 기본 queue를 만든다. hook·worker·timer에서도 기본 queue 시계를 사용한다 | `runtime.api.wake_queue(root, wall=…)`의 가짜 시계는 `global_admission_fixture.GlobalWakeFixture.setUp`, `LedgerRecovery.setUp`·재기동 시험, runtime 행렬의 drain·monitor 시험에서 주입한다. `offer(now=…)`의 명시값이 우선이며, 그 외에는 `pending`과 동일한 `wall`을 사용한다. `test_delayed_offer_uses_injected_wall_unless_now_is_supplied`는 가짜 시계에 더한 기한과 명시 시각에 더한 기한을 함께 확인한다. B40은 실제 재등록 경로에서 1 wake와 `now + 10,800`을 단정한다. [runtime_work.py:155](../../memvane/runtime/runtime_work.py#L155), [runtime/api.py:23](../../memvane/runtime/api.py#L23), [global_selector.py:227](../../memvane/learning/context_learning/global_selector.py#L227), [global_selector_recovery.py:74](../../memvane/learning/context_learning/global_selector_recovery.py#L74) |

### 추가 영향 지도

두 고정 소스 스냅샷의 CodeGraphContext에서 `_inspect_namespace`, `eligible_projects`, `collect_gold_cases`, `verify_contributors`, `_recover_without_projects`, `_check_idle_and_resources`, `_train_artifact`, `_supersede_obsolete_jobs`의 edge를 확인한다. `admission_view` 및 `_settle_owned`는 공유 그래프를 추가 조회한 뒤 정확한 기준 파일을 대조한다. `record`의 동명 심볼, 함수 alias, Protocol 및 JSX로 미해석된 경로는 import·정의·테스트 소스로 대조한다. r2 처리에서는 `_global_handoff`·`_recent_cycles`의 caller와 공유 그래프의 `learning_worker_step`·`run_training_pending`을 추가 확인했다. `write_schedule` 호출은 `global_selector._write_schedule` alias를 기준 소스에서 확인했다.

| 변경 경계 | 제품 호출·writer/reader | 기존 검증 및 추가 확인 |
| --- | --- | --- |
| 전역 strict 조회·apply·회전 | `_inspect_namespace → eligible_projects`의 caller는 `_execute_cycle_locked`·`schedule_if_needed`·`verify_contributors`. `collect_gold_cases`는 앞의 두 실행 경로와 `_schedule_remaining_after_resume`에서 읽는다. `verify_contributors`는 publish callback·`locked_contributor_commit`·`_resume_pending_commit`에 전달된다. `_current_config`·`_case_active`의 strict 소비는 전역 증명 경로에 두고, `rotation_membership` 예외는 `rotate_quietly`에서 보류한다. journal writer는 `_prepare_and_commit`·`_finish_committed`·`_reject_before_commit`·`_restore_incumbent_and_reject`. reader는 `run_cycle`의 활성화 정산/재개, `rotation_membership`·`inspect_global_state`와 apply 자체, 새 timer의 모델 없는 recovery 확인이다 | `learning/tests/integration/test_global_selector.py:411,475,741,802,853`, B25–B30·B35·B40·B50. [global_selector.py:139](../../memvane/learning/context_learning/global_selector.py#L139), [global_selector_apply.py:366](../../memvane/learning/context_learning/global_selector_apply.py#L366), [case_rotation.py:229](../../memvane/learning/context_learning/case_rotation.py#L229) |
| hook·resident·timer | 공통 `host_response._start_owner:675`와 `_serve_selected_once:1153`의 정상 hook 경로, Hermes `core_bridge.recall_context:212`·`session_update:255`, `runtime_work.hook_wake:734`와 기존 wake/successor, `resident_service._tick_loop:1000`의 기존 30초 bundle check가 기동 힌트 소비 범위다. hint·scheduleSeq는 짧은 `global-schedule.lock` 아래 schedule/handoff/idle 메타데이터 writer가 갱신하고, timer는 model-free 복구와 idle clear에서 `global-selector.lock`을 먼저 비차단 획득하고 `global-schedule.lock`을 그다음 획득한다. reader는 timer 및 bounded hook/resident 검사와 기존 schedule 표시다 | `test_host_bundle_handoff.py:318`에서 hook process 스캔 0, `test_runtime_monitor.py:102`에서 빈 큐 resource probe와 worker spawn 0, `resident/tests/integration/test_project_cleanup_tick.py`의 lifecycle. B36·B41·B45–B48에서 idle/armed/bundle handoff 확인 |
| typed retry·Protocol | `app/wiring.learning:57,72–73`는 `learning_worker_step`의 typed retry를 maintenance의 bool ACK 분기 전에 전달한다. `shared_dispatch._full_step:159`·`_training_step:199`는 starts 쓰기 전 공용 자식 preflight. `shared._run_owned_worker:375`의 Teacher 완료와 `_run_owned_training:406` 뒤 `run_training_pending:336`→`_global_handoff:300,381`가 실제 handler를 고른다. `runtime_wake_policy.RETRY_CAPS:45`, `needs_compute_admission:100`, `settle:154`와 `runtime_work.drain:359–380`에 typed 결과가 영향을 준다. 프로젝트 retry 상태는 `state_model.M9:391`와 `CYCLE_RESULTS:583`에, 새 wake reason은 `ui/runtime_adapters._wake_state:180`에 연결한다. `CoordinatorHandle`과 `TrainingGuardHandle`, `WakeQueueHandle` 구조 검사도 대조한다 | `test_wake_handlers.py:69,97`의 maintenance와 owned step, `test_learning_full_worker.py`·`test_m08_worker_request.py:72,161,385`·`test_m09_wake.py:133`의 worker/settlement, `test_runtime_wake_policy.py:66,140`과 `test_retired_wake_kinds.py:45`의 cap. 프로젝트 전역 위임은 `test_worker_teacher_121.py:102`와 C12·C20–C22. UI `test_runtime_learning_api.py:261`과 두 DTO 경로 |
| 전역·프로젝트 메모리 | `trainer_footprint.record` 호출은 `global_selector._train_artifact:338`와 `automatic_staging._train_pinned:256` 이후 성공 경로다. `_peak`/ `admission_view`는 global train, project train/evaluate가 읽는다. `LocalTrainer.observed`·`last_resources`가 표본을 제공하고 `TrainingGuard.step`은 원 정책과 실제 credit을 읽는다. 새 측정 출처는 승인된 입구 정책의 view에 연결한다. `resident.laya-load-footprint`는 독립적인 추론 캐시다 | `test_context_learning_footprint_admission.py:89–115`, `test_context_learning_candidate_apply.py:149–166`, `test_learning_trainer_telemetry.py:198`, C07–C11·C13–C18. 1.1.16 파일에 새 측정 증명이 없으면 기본 시작 예산을 사용하고 현재 guard와 정책을 다시 판정한다 |
| 활성화 후속·프로젝트 위임 | `apply_candidate:573` 및 `resume_committed:476–479`의 적용 예외 처리 밖에서 `_execute_cycle_locked`가 `_reconcile_activated_journal`→`_record_activated` SQL 정산과 schedule 후속을 수행한다. `_schedule_remaining_fresh`·`_schedule_remaining_after_resume`의 해제는 스캔 전 scheduleSeq를 대조한다. `handoff_from_project:688–694`→`_global_handoff:300–312`→`project_worker.run`/owned training→`_settle_owned`는 기존 RETRY 상태를 유지한다 | B23·B32·B46·B54·B56–B60, `test_global_selector.py`의 적용/복구 경계와 프로젝트 위임 시험. [global_selector_apply.py:573](../../memvane/learning/context_learning/global_selector_apply.py#L573), [global_selector.py:688](../../memvane/learning/context_learning/global_selector.py#L688) |

## 업그레이드와 확정한 운영 범위

지원하는 전환은 1.1.16이 이미 쓴 latch·job·schedule의 첫 1.1.17 pass다. A/W와 B11–B17 및 B37–B44가 이 입력을 포함한다. DDL 변경이나 수동 DB/schedule 수정 없이 해석하고 다시 기록한다. 별도 이전 버전 실행 모드와 혼용 호환 계층은 두지 않는다.

모든 런타임 프로세스가 종료되면 다음 정상 hook 또는 resident 기동이 첫 복구 기회다. 로그인·부팅 시 자체 기동하는 서비스는 범위 밖이다. 첫 학습의 시작 envelope는 일치하는 workload의 승인 실측을 사용한다. 기본 정책에서 shared trainer의 그룹 무제한 호출과 직접 CLI는 실측 적용 대상에서 제외되며 시작 기준은 5,120MiB다.

## 리뷰 r1 처리

독립 리뷰는 `ab73789d`의 설계를 기준으로 확인한다. 설계에 11건을 반영한다. P1-5의 300초 공백 후 재확인은 cold start에만 적용한다. 배치 전체에 같은 공백 리셋을 두면 드문 반복 관측에서 다시 고착되므로, 다른 배치는 최대 60초 뒤 현재 2초 이내 표본으로 판단한다.

| 번호 | 판정 | 변경 위치 | 관련 칸·시험 |
| --- | --- | --- | --- |
| P0-1 | 수용 | 부모·step의 회복 reason은 잔여 기한을 wake와 프로젝트 defer에 전달한다. 전역 3시간·프로젝트 5분 일반 재시도를 다시 적용하지 않는다 | C02·C17 `test_batch_recovery_retry_uses_remaining_time_not_job_backoff` |
| P0-2 | 수용 | measured `admission_view`와 child 원 정책의 차이를 확인했다. 정책 키를 제거하고 공유 OS veto를 양쪽이 읽는다. `_Preparation`의 three branches는 현재 관측이다 | W11·C05·C18 `test_parent_and_training_step_share_pressure_cooldown_with_distinct_envelopes` |
| P1-3 | 수용 | 기존 schedule의 pending 필드를 짧은 메타데이터 락에서 선행 기록한다. 1.1.16 최초 확인 이후 idle hook은 timer를 띄우지 않고, 활성화는 실제 남은 fresh gold에서만 다음 3시간 점검을 예약한다 | B41·B45·B46 `test_global_idle_hint_prevents_repeat_hook_timer_spawn` |
| P1-4 | 수용 | timer의 model-free 복구와 compute admission이 적용되는 `run_cycle`을 분리한다. 짧은 스파이크·apply 경합에 bounded pending due를 사용한다 | B24·B47 `test_global_timer_reconciles_without_bypassing_dispatch_preflight` |
| P1-5 | 수용 | 기존 resident cold start의 회복 보호를 유지한다. 300초 초과 공백에서 cold 재확인, 실제 관측 역전에서 신 상태를 보존한다. Sync/learning은 거절 시각과 현재 표본의 경과 규칙으로 통일한다 | W15–W20·C01–C04 `test_resident_cold_start_reconfirms_after_long_gap` |
| P1-6 | 수용 | typed uncounted retry, revision을 대조하는 UPDATE, 포화 후 기존 timer tick에서 같은 키 부재를 재확인한다 | B06·B08·B20·B31·B49 `test_global_uncounted_settlement_preserves_newer_revision_fields` |
| P1-7 | 수용 | timer와 run/apply의 전역 실행 lock과 짧은 schedule lock 분리, 기존 primary/overflow key skip, 옛 receipt/artifact 우선 복구, 조회 실패의 전파와 회전 중단을 명시한다 | B25–B30·B40·B48·B50 `test_v1116_old_completed_receipt_wins_over_new_batch_after_crash` |
| P2-8 | 수용 | warm bind 및 sealed sync의 관측 생략을 원인 A에 넣고 `drain:348` 실행과 trainer 양보 `local_cycle:332` 근거를 보강한다 | A25–A48·C04 `test_selected_sync_observes_once_per_acquire_not_per_fill` |
| P2-9 | 수용 | 1.1.16 unknown/혼합 reason·queued receipt, crash/clock/sleep/재부팅·동초 정렬과 동시 파일 관측을 추가한다. W 제목과 간격별 단정을 정리한다 | W13–W20·B37–B44·B51, A의 간격별 parameter |
| P2-10 | 수용 | 추가 영향 지도에 hook/Resident·typed settle·state model·Protocol·UI와 대역을 명시한다 | B24·B36·B45·B49, 직접 계약 시험 |
| P2-11 | 수용 | 중복 연속 관측 창과 다중 정책 키를 제거한다. 기존 timer와 schedule의 힌트를 사용하고 전역 학습의 compute admission을 유지한다 | C05·C18·B24·B45 `test_project_specific_veto_does_not_repause_other_training` |

## 리뷰 r2 처리

리뷰 기준은 `ac78bcb0`이다. 소스 대조에서 전체 학습 락과 schedule read-modify-write가 별도로 동작하는 점을 확인했다. 격리된 확인에서는 현재 `wiring.learning`이 mock preflight `deferred_resource`를 ACK하는 결과, 이미 구현된 CPU busy 유지와 3,000MiB peak의 상한 적용, 동일 시작 시각 SQLite 행의 삽입 순서를 각각 확인했다. 아래 시험은 새 설계의 구현 검증 조건이다.

| 번호 | 판정 | 변경 위치와 근거 | 관련 칸·시험 |
| --- | --- | --- | --- |
| P1-1 | 수용 | 「전역 job과 wake의 재조정」의 schedule 쓰기·idle clear를 하나의 짧은 비차단 락에 둔다. 전역 실행 락 보유 중에도 독립 handoff는 이 락으로 기록할 수 있다. 기존 `schedule_if_needed`는 읽기·offer 경로이고, 새 pending/due를 쓰는 시점부터 기존 schedule writer와 같은 락을 사용한다 | B41·B52–B54 `test_global_schedule_handoff_merges_without_training_lock`·`test_global_idle_clear_cannot_erase_a_concurrent_obligation` |
| P1-2 | 수용 | 「admission 정책」에 확인된 공통 CPU 과부하와 sticky busy를 복원한다. 프로젝트 승인 부하 범위가 0.1~4여서 1.0 이하의 개별 CPU veto는 해당 wake의 60초 대기로 처리한다. 정책 키와 공동 파일의 개별 RSS 상태는 추가하지 않는다 | W09·W21·W22·C22 `test_learning_host_cpu_veto_refreshes_shared_cooldown`·`test_busy_observation_keeps_cooldown_sticky_when_load_drops` |
| P1-3 | 수용 | 「첫 성공 이후와 초과 대응」에서 raw peak 초과와 여유분 추정 초과를 구분한다. 기존 `admission_view`의 상한 적용을 유지한다 | C16·C19 `test_estimated_margin_over_cap_still_allows_training_at_capped_budget` |
| P1-4 | 수용 | 「dispatch는 실행할 단계의 기준만 확인한다」에서 실제 위임과 로컬 train/evaluate를 나눈다. 「프로젝트의 preflight 미룸」과 typed settle에서 `wiring.learning`의 ACK 경계를 명시한다 | C06·C12·C20·C21 `test_learning_wiring_propagates_preflight_retry_without_ack`·`test_training_only_child_can_handoff_without_local_trainer_reserve` |
| P2-5 | 수용 | C12와 C13 사이의 폐기 문단을 제거한다. 최초 model-free 조회는 열린 의무의 기존 due를 재사용하고, 미래 기한은 유지한다 | B11·B16·B55 `test_v1116_bootstrap_reconciles_future_job_at_original_due` |
| P2-6 | 수용 | 원인 C와 영향 절의 `local_cycle.py:253`·`global_selector.py:338`로 교정한다. UI의 정확히 같은 `started_at`은 현재 SQLite 테이블의 `rowid DESC`로 정렬한다 | B44 `test_global_same_second_cycles_have_deterministic_history_and_consumption` |

## 리뷰 r3 처리

리뷰 기준은 `6268a9a0`이다. 기존 코드의 apply catch와 위임 wrapper에 일시 상태를 넣어, 활성화 콜백의 락 경합이 `apply_blocked`로 되고 위임 미룸은 두 wrapper에서 모두 `global_selector_idle`이 되는 것을 격리 입력으로 확인했다. 아래 시험은 새 계약의 검증 조건이다.

| 번호 | 판정 | 변경 위치와 근거 | 관련 칸·시험 |
| --- | --- | --- | --- |
| P1-1 | 수용 | 「admission 정책」에서 drain·monitor의 `Coordinator.check`를 유지한다. 공유 latch의 새 pause를 기록하는 단일 조건으로 정리하고 이미 열린 창의 sticky busy 기록은 같은 경로로 처리한다 | C02·C03·W22·W24 `test_learning_busy_cooldown_matures_between_bounded_drains`·`test_busy_observation_keeps_cooldown_sticky_when_load_drops` |
| P1-2 | 수용 | 기존 schedule에 `scheduleSeq`를 추가하고 gold 0 및 활성화 후 해제에 스캔 전 seq를 대조한다. timer는 전역 락을 비차단으로 보유한 경우에만 idle을 쓴다. apply 전의 기존 due로 중단 뒤 후속 확인을 되살린다 | B23·B46·B56–B58 `test_empty_gold_scan_does_not_clear_newer_handoff_schedule`·`test_idle_timer_cannot_clear_incomplete_activation_followup` |
| P1-3 | 수용 | schedule/원장 후속을 적용 예외 경계 밖 `_execute_cycle_locked`로 옮기고, 게시 뒤 경합은 `WakeRetry`로 넘긴다. 두 위임 wrapper는 RETRY 상태를 보존하고 영향 지도에 `apply_candidate:573` 및 `handoff_from_project` 경계를 명시한다 | B32·B54·B59·B60 `test_activated_schedule_contention_returns_retry_without_apply_block`·`test_project_global_handoff_propagates_transient_inventory` |
| P2-4 | 수용 | hint writer의 짧은 `global-schedule.lock`과 timer idle의 전역 락 조건을 구분한다. 학습 calm 경계는 `min(maxLoadPerCpu, 1.0) × 0.65`로 통일한다 | W23·B52·B58 `test_learning_recovery_calm_threshold_never_exceeds_shared_cpu_reference` |

## 구현 리뷰 r1 처리

리뷰 기준은 구현 HEAD `88ad779f`다. 코드 리뷰(G)와 감사 리뷰(U)의 지적을 모두 재현한 뒤 고친다. 각 수정의 회귀 시험은 수정 전 코드에서 실패한다.

| 번호 | 판정 | 변경 위치와 근거 | 관련 칸·시험 |
| --- | --- | --- | --- |
| G1 P1 | 수용 | `_publish_pending`·`_settle_terminal`이 blocked·apply_blocked·실패 종결에서 같은 `scheduleSeq`의 pending과 과거 due를 해제한다 | B61 |
| G2 P2 | 수용 | `older_complete_batch`가 열린 job 전부를 분류해 재개 불가·대체·소비된 job을 모두 supersede한다. `_execute_cycle_locked`가 소비 키와 현재 batch id를 넘긴다 | B62 |
| G3 P2 | 수용 | `_train_pinned`의 trainer `ResourceDeferred`: 상한 초과는 `_block_over_cap`, 진행 없음은 `WakeRetry` 잔여로 defer하고 `retryInSeconds`를 낸다 | C16·C24 |
| G4 P2 | 수용 | overflow 행은 v1.1.16과 같은 규칙(`at`=offer 시각, 승격 즉시 실행)이고 전역 의무의 기한은 원장에 있다 | B68 |
| G5 P3 | 수용 | `_defer_before_start`의 schedule 쓰기, `hook_wake`·timer의 `_timer_available` 반환값에 분류 주석 | — |
| G6 P3 | 수용 | `_cold_measurement`가 세 문자열 argv만 받는다 | C23 |
| G7 P3 | 수용 | `_current_job`이 테이블 존재를 확인한다 | B69 |
| U1 P1 | 수용 | `_inspect_namespace`: 부재·형식 오류·grant 만료는 확인된 비대상, `OSError`·`sqlite3.Error`만 일시. 256개 초과는 결정적 절단. `_settle_owned`는 기대 결과도 `again`으로 계수 | B63·B64 |
| U2 P2 | 수용 | `_train_artifact`가 trainer `OSError`를 `trainer_os_error:<errno>` 실패로 계수 | B65 |
| U3 P2 | 수용 | 전역 `_record_fenced`, 프로젝트 `FINAL_BLOCKS`의 `training_peak_above_approved_cap`. UI는 `currentJob.blockedReason`으로 「메모리 상한 초과」를 표시 | C16 |
| U4 P2 | 수용 | A 행렬을 호출자별 경계로 나누고 sync·전역 대표 칸을 실제 진입으로 확인한다. recall fallback `pull_due`는 1.1.16 실행과 대조 | A 절 |
| U5 P2 | 수용 | 손으로 만든 handler 결과를 지우고 실제 `run_wake`·fault 지점·실제 lock/EIO/SQLite 원인으로 다시 쓴다 | B01·B03·B04·B22·B31 |
| U6 P3 | 수용 | 1.1.16 `apply_candidate`의 실제 활성화로 applied 행을 만든다 | B17 |
| U7 P3 | 수용 | host `_start_owner`와 resident `_tick_loop`의 복구 진입 시험, hook import 모듈 수 단정 | `test_start_owner_recovery_1117`·`test_tick_selector_recovery_1117` |
| U8 P3 | 수용 | owner lock 보유 중 reconcile 생략 단정 | B48 |
| U9 P3 | 수용 | 한 namespace만 잠긴 부분 batch | B26 |
| U10 P3 | 수용 | B32 원인 3종, B06 거절 3종, B42 일관된 st_dev 이동 | B06·B32·B42 |
| U11 P3 | 수용 | `record_limit`이 bool을 돌려주고 strict 읽기 실패에서 다른 fence를 덮지 않는다. 분류 주석 교정 | C16 |
| U12 P3 | 수용 | `_defer_before_start`가 열린 job의 reason·retry_at을 갱신한다 | B66·C17 |
| U13 P3 | 수용 | C17 1.1.16 latch, W06 대상 열기·읽기 0, W03 `owner.training` | C17·W03·W06 |
| U14 P3 | 수용 | hook 경로는 경량 `global_selector_hint.recovery_pending`만 import한다(60ms→8ms). 경계 밖 receipt 기여자는 strict 직접 검사 | B67·U7 시험 |

### 구현 리뷰 r1 영향 (CodeGraphContext, 이 worktree 색인)

| 심볼 | 제품 호출부 | 시험 호출부 |
| --- | --- | --- |
| `older_complete_batch` | `_execute_cycle_locked`(인자 `consumed`·`current`·`scan` 추가) | released 1117 G2 시험 |
| `_resolve_batch`·`_job_refs` (신규) | `older_complete_batch` | 같은 시험 경로 |
| `_defer_before_start` | `_ensure_trained`의 preflight veto와 `training` 거절 두 곳 | A 행렬 global 칸, B66, C17 |
| `_record_fenced` (신규) | `_ensure_trained`의 `check_limit` 거절과 trainer `record_limit` 참 | C16 |
| `_publish_pending`·`_settle_terminal` (신규) | `_ensure_trained`, `_execute_cycle_locked` 종결 4곳, `global_selector_recovery`의 재개 | B61 |
| `check_limit` | `train_due_staged`, `_ensure_trained` | `test_estimated_margin_over_cap_still_allows_training_at_capped_budget` |
| `record_limit`(bool 반환)·`over_cap` (신규) | `_train_pinned`, `_ensure_trained`. `over_cap`은 `record_limit` 내부 | C16·C24 |
| `_block_over_cap` (신규) | `train_due_staged`, `_train_pinned` | m04 `TrainerDeferrals` |
| `_inspect_namespace` | `eligible_projects`, `verify_contributors`, `_resolve_batch` | handoff 1117 U1·U14 시험 |
| `_settle_owned` | `shared._run_owned_worker`·`_run_owned_training` | `test_m08_worker_request`의 `child_ends`·`ends`·`test_a_result_that_is_not_a_retry_clears_the_count`, B64 |
| `recovery_pending` (`global_selector_hint`로 이동, recovery가 재수출) | `learning.api.run_automatic_learning`, `runtime_work.hook_wake` | host·resident 1117 시험 |
| `learning_state_base`·`_support_dir`·`_support_parts` (hint로 이동, `runtime_setup` 재수출) | `runtime_setup`의 기존 importer 그대로 | 변화 없음 |
| `_current_job` | `global_selector_read`의 상태 요약 | B69, UI `GlobalSelectorSection` |
| `locked_contributor_commit`·`_lock_single_contributor`·`_enter_reader_lifetime`·`_acquire_contributor_locks` (`global_selector_locks`로 이동, 동작 동일) | `_resume_pending_commit`·`_execute_cycle_locked`의 `commit_with_contributors` 콜백. 최종 확인은 `global_selector.verify_contributors`를 모듈 속성으로 불러 시험 대역이 그대로 닿는다 | `test_global_selector`의 적용 시험, B26·B40 |
| `global_selector_hint._read_hint` (신규) | `recovery_pending`. 소유자 전용 일반 파일만 64KiB까지 읽고, 의심되면 예외로 off-hook pass에 넘긴다 | host·resident 1117 시험 |
| `_cold_measurement` | `trainer_footprint.admission_view` | C23 |
| `LearningQueue.FINAL_BLOCKS` | `LearningQueue.block`의 허용 reason과 종결 판정 | m04 |

영속 상태: `global_jobs`의 새 writer는 `_record_fenced`(blocked, `training_peak_above_approved_cap`)와 `_defer_before_start`의 열린 job UPDATE이고, reader는 기존 `_current_job`·`_job_state`·`older_complete_batch`다. 1.1.16 writer의 행은 released 1117 시험이 같은 경로로 읽는다. `learning_jobs`의 새 종결 reason은 `_block_over_cap`이 `LearningQueue.block`으로 쓰고, `rearm`은 `REARMED_REASON`만 다시 열어 이 행을 열지 않는다. `global-schedule.json`의 해제는 `_publish_pending`·`_settle_terminal`이 `write_schedule(complete_scan_seq=…)`로만 쓴다. `runtime-wakes.sqlite3`의 `wake_overflow` writer는 `WakeQueue.offer`(`runtime_work.py:184`), reader는 `_promote_overflow`·종류 정리·`wake_cancel`이다.

## 구현 리뷰 r2 처리

리뷰 기준은 `53afbc84`다. 코드 리뷰 r2(이하 「코드」)와 감사 r2(이하 「감사」)의 지적을 함께 처리한다. 같은 원인의 지적은 한 줄에 묶는다. 각 수정의 회귀 시험은 수정 전 코드에서 실패하고, 수정을 되돌린 mutation에서 다시 실패한다.

| 번호 | 판정 | 변경 위치와 근거 | 관련 칸·시험 |
| --- | --- | --- | --- |
| 코드 P2-1 | 수용 | 종결 정산 `_settle_terminal`이 `remaining_fresh`로 남은 fresh를 다시 세어 의무를 유지한다. 학습 오류 block만 남으면 `rearm_due`의 재개 기한을 schedule에 둔다 | B61·B70·B71 |
| 코드 P2-2 = 감사 P1-1 | 수용 | `verify_contributors`가 namespace 부재(`lexists` 거짓)를 `global_contributor_revoked`로, 존재하지만 디렉터리가 아닌 경우만 일시로 분류한다. trained receipt는 `_revocation_hold`의 표지·3시간 확인 뒤 supersede한다. 코드 리뷰 probe는 B73, 감사 probe 1은 B73, probe 1b는 B81 | B73·B81 |
| 코드 P3-1 | 수용 | `_inspect_namespace`의 strict `input_changed`는 일시 미룸이다. 부재 판정은 3시간 뒤 같은 관측이어야 확정한다(언마운트 복귀 보존) | B74·B75 |
| 코드 P3-2 | 수용(U2 복구 경로) | 학습 오류 block은 `updated_at`+1일에 `rearm_blocked`가 `queued`로 되돌린다(failures 0, attempts 유지). attempts 30이면 `trainer_attempts_exhausted`로 종결. apply 차단·fence는 `retry_at=0`으로 재개하지 않는다. 설계 표 아래 문단에 복구 조건을 적는다 | B65·B77·B78·B79 |
| 코드 P3-3 | 수용 | `select_unblocked`가 block된 batch의 키를 빼고 다시 선택한다. `select_training_batch(excluded=)`는 그 키를 fresh·replay 모두에서 뺀다 | B72 |
| 코드 P3-4 ≈ 감사 P2-2 | 수용 | 증거 없는 열린 job은 대체 batch가 풀리지 않으면 supersede한다. eligible 프로젝트 0이면 `_empty_inventory`가 `close_without_inventory`로 열린 job 전부를 같은 규칙으로 닫는다. 경계 밖 기여자만 남은 열린 journal은 `journal_contributors`가 strict 직접 검사한다. 감사 probe 2a는 B83, probe 2b는 B84, 부수 경계는 B82 | B80·B82·B83·B84 |
| 감사 P2-1 | 수용 | B61–B69를 B절 B60 뒤로 옮기고 C23·C24를 4열로 합친다. r1의 칸 확인은 문서 전체에서 ID 접두어 개수만 셌기 때문에 다른 표에 들어간 행과 열 초과를 놓쳤다. 이제 확인은 절마다 표 머리의 열 수, ID 글자·연번, 제목의 칸 수를 대조한다(`53afbc84` 문서에서 11행과 B 칸 수 불일치를 잡는다) | 표 구조 |
| 감사 P2-3 | 수용 | B03·B04는 실제 `_record_train_error`가 미래 retry_at을 커밋한 직후 중단하고 due 1초 전 실행 0·`row['due']==saved[4]`를 단정한다. B31은 `project_scope.require`의 `ResourceDeferred`를 다섯째 원인으로 넣고 모든 원인에서 `wake['revision']`을 단정한다. B55는 `ReleasedWriter`의 1.1.16 job과 실제 `run_wake`로 다시 쓴다 | B03·B04·B31·B55 |
| 감사 P3-1 | 수용 | `record_limit`의 읽기 거부 시 기존 fence 보존과 `check_limit` 단독 거절을 단위 시험으로 단정한다 | C26·C27 |
| 감사 P3-2 | 수용 | B64를 직접 `_settle_owned` 호출 대신 실제 `_run_owned_training`이 `global-schedule.lock` 보유 중 handoff하는 경로로 다시 쓴다 | B64 |
| 감사 P3-3 | 수용 | B65가 `trainer_os_error:ENOENT`와 errno 없는 `trainer_os_error:OSError`를 단정한다 | B65 |
| 감사 P3-4 | 수용 | B68에 승격 뒤 drain 한 번의 실행 순서·잔여 0을 더하고, B36에 host·resident 진입 시험을 적는다 | B36·B68 |
| 감사 P3-5 | 수용 | `_cold_measurement`가 list가 아닌 `trainerArgv`를 거절한다 | C25 |

1.1.16 writer의 학습 오류 block은 retry_at을 block+3시간으로 썼으므로 재개 기준은 retry_at이 아니라 `updated_at`이다(`test_v1116_global_activation_and_terminal_rows_do_not_retrain`·`test_v1116_global_failed_retry_becomes_blocked_at_three`). apply 차단 batch를 같은 키로 다시 선택하지 않으므로, 새 gold 없는 handoff와 다음 pass는 `no_new_gold`를 낸다(`test_load_failure_keeps_incumbent_and_recall_falls_back_cleanly`, C16).

### 구현 리뷰 r2 영향 (CodeGraphContext, 이 worktree 색인)

| 심볼 | 제품 호출부 | 시험 호출부 |
| --- | --- | --- |
| `select_unblocked` (신규) | `_execute_cycle_locked`, `schedule_if_needed`, `remaining_fresh` | B70–B72 |
| `select_training_batch(excluded=)` | `select_unblocked`만 `excluded`를 넘긴다. 기존 호출 형태는 그대로 | `test_global_selector_rules`, fixture `release_job`·`release_receipt`, `test_global_selector`의 세 시험 |
| `remaining_fresh` (신규) | `_settle_terminal`, `_after_activation` | B61·B70 |
| `rearm_blocked`·`rearm_due` (신규) | `_execute_cycle_locked`의 선택 전 / `_finish_schedule`의 남은 fresh 0일 때 | B65·B77–B79, released·apply 1117의 1.1.16 block 시험 |
| `_revocation_hold`·`_clear_revocation` (신규) | `older_complete_batch`의 증거 있는 job 분기 | B73·B74·B81·B84 |
| `close_without_inventory` (신규) | `_empty_inventory` | B80·B84 |
| `journal_contributors` (신규) | `_execute_cycle_locked`의 eligible 프로젝트 0일 때 | B82 |
| `older_complete_batch` | `_execute_cycle_locked`(WakeRetry 반환 추가), `close_without_inventory` | released 1117, B80–B84 |
| `verify_contributors` | `_resume_pending_commit`, `_empty_inventory`, `_execute_cycle_locked`의 publish 콜백, `_obsolete_contributors` | B73·B81 |
| `verify_single_ref`·`_strict_case_active` (`global_selector_read`로 이동, 동작 동일) | `verify_contributors` | 기존 strict 시험 |
| `_inspect_namespace` | `eligible_projects`, `journal_contributors`, `_resolve_batch` | B63·B75·B82 |
| `_settle_terminal`·`_finish_schedule`·`_empty_inventory` (`home`·`queue` 전달) | `_execute_cycle_locked` 종결 4곳·`_empty_inventory` / `_settle_terminal`·`_after_activation`·`_empty_inventory`·`_execute_cycle_locked` | B61·B70·B76 |
| `_record_train_error` | `_ensure_trained`의 trainer 예외 | B03·B04·B65·B77·B79 |
| `_record_apply_blocked` (retry_at 0) | `_resume_pending_commit` 3곳, `_execute_cycle_locked` | B78, `test_load_failure_keeps_incumbent_and_recall_falls_back_cleanly` |
| `_cold_measurement` | `admission_view` | C23·C25 |
| `record_limit`·`check_limit` (변경 없음, 시험 추가) | `_ensure_trained`, `automatic_staging.train_due_staged`·`_train_pinned` | C26·C27 |

영속 상태: `global_jobs`의 새 writer는 `rearm_blocked`(blocked→queued, failures 0, reason NULL), `_revocation_hold`(열린 job의 `reason='global_contributor_revoked'`·retry_at), `_clear_revocation`(표지 해제), `close_without_inventory`·`older_complete_batch`의 supersede이고, `_record_train_error`는 block의 retry_at을 +1일 또는 0(소진), `_record_apply_blocked`·`_record_fenced`는 0으로 쓴다. reader는 `rearm_due`·`_blocked_batches`·`_open_job_due`·`_current_job`·`_recent_cycles`다. `_open_job_due`는 표지가 붙은 queued job을 즉시 due로 읽고, 1.1.16 `deferred` 상태에 표지가 붙으면 `effective_job_status`가 상태 확인 대기로 옮긴다. 1.1.16 writer의 block 행(retry_at=block+3시간)은 `updated_at`으로 재개 기한을 계산한다. `global-schedule.json`은 `_finish_schedule`이 재개 기한을 `nextCheckAtEpoch`로 쓰고, wake는 3시간 상한으로 그 기한까지 이어진다.

## 구현 리뷰 r3 처리

리뷰 기준은 `8d661f35`다. r3 지적 대부분은 깨움 시각을 정하는 계산이 `_open_job_due`·`rearm_due`·`_revocation_hold`·`_finish_schedule`·`_reconcile_locked`에 흩어져 각자 하한·family·소비·역행을 다르게 다룬 데서 나왔다. 그래서 자리별로 고치지 않고 계산을 `global_selector_wake` 한 모듈로 모았다. contributor 확인은 「정상 디렉터리가 아닌 모든 상태」를 한 분류로 묶었다. M절 열거 시험이 모든 상태 조합에서 지연 > 0과 유한 회차 정산을 단정한다. 각 회귀 시험은 수정 전 코드에서 실패하고, 수정을 되돌린 mutation에서 다시 실패한다.

| 번호 | 판정 | 변경 위치와 근거 | 관련 칸·시험 |
| --- | --- | --- | --- |
| P1-1 | 수용 | `wake.wake_delay`가 모든 wake 지연을 하한 1초 이상으로 만든다(`_reconcile_locked`·`_finish_schedule`·`_offer_wake`·철회 보류 `WakeRetry`). 재개 기한 pass는 `wake.rearm`으로 block을 `queued`로 되돌린 뒤 inventory를 본다. inventory가 0이면 `close_without_inventory`가 같은 pass에서 그 job을 닫는다 | B85, M절 |
| P2-1 | 수용 | 재개 대기는 model-free다. `next_due`는 3시간보다 먼 기한에 wake를 만들지 않고 timer pass가 기한 3시간 전에 그 시각의 wake를 등록한다. `nextCheckAtEpoch`는 scan 의무만 담고, timer는 역행 clamp 말고는 고쳐 쓰지 않는다. 재개 기한은 원장(`updated_at`+1일)에서 읽는다. UI는 block을 어떤 wake보다 먼저 「학습 중단 · <시각> 재개 예정」으로 표시한다(`currentJob.resumeAt`) | B61·B77·B86 |
| P2-2 | 수용 | `_owing`이 `job_refs_resumable`로 소비된 batch를 의무에서 뺀다. B17의 `pending == []` 단정을 되살렸다 | B17·B87 |
| P2-3 | 수용 | 재개·의무 계산은 활성 family만 본다. compute pass는 `close_other_families`로 다른 family의 열린 job과 재개 대기 block을 supersede한다 | B88·B89 |
| P2-4 | 수용 | `_close_obsolete`가 먼저 `_reject_orphan_journal`을 부른다. supersede할 job의 commit 전 journal은 `abandon_pending(reason='superseded')`로 닫고, apply가 바쁘면 `global_apply_busy`로 미룬다 | B90 |
| P2-5 | 수용 | `with_open_contributors`가 열린 journal과 열린 job의 기여 namespace를 256개 경계와 무관하게 strict 직접 검사해 inventory에 더한다. 경계 밖 기여자만 남은 receipt·job도 재개 또는 닫힘 경로로 간다 | B82·B91·B92 |
| P2-6 | 수용 | `verify_contributors`는 namespace 경로를 `_inspect_namespace`(strict)로만 분류한다. 부재·파일·깨진 symlink·실재 디렉터리를 가리키는 symlink·권한 거부는 모두 `None`이고 `verify_single_ref`가 `global_contributor_revoked`로 읽는다. 일시 미룸으로 보내던 `is_dir` 분기는 없다. `_inspect_namespace`는 `PermissionError`를 확인된 비대상으로 본다 | B93·B94·B95·B100 |
| P3-1 | 수용 | `_record_train_error`는 미룸(`ResourceDeferred`)에서 시작에 더한 attempts 1을 돌려준다. 재개 조건 `rearmable`에 `attempts < ATTEMPT_LIMIT`가 있다 | B96·B97 |
| P3-2 | 수용 | 열린 job due는 `now`+3시간, 철회 보류는 `now`+3시간, 재개 기준 `updated_at`은 `now`로 한 번 당겨 저장한다 | B43·B98·B99 |
| P3-3 | 수용 | 설계 문단을 `select_unblocked`의 실제 규칙(같은 batch를 다시 만들 때만 제외, 새 gold와 섞이면 새 batch로 학습)으로 고쳤다 | B70·B72 |
| P3-4 | 수용 | B07·B18·B43을 dispatch 실행 수로 다시 적었다 | B07·B18·B43 |

수정을 하나씩 되돌린 mutation 20개는 모두 해당 시험에서 실패한다: 하한 제거(M절), model-free 대기·`resumeAt`(B86), 소비 필터(B87), family 필터·다른 family 정리(B88·B89), journal 정리(B90), 경계 밖 기여자(B91·B92), `is_dir` 미룸 복원(B93–B95), 양보 환불·시도 상한(B96·B97), 역행 clamp 3곳(B43·B98·B99), UI의 block 우선과 재개 시각(UI 시험). B100의 실재 디렉터리 symlink는 이전 코드도 철회로 분류했으므로 mutation 대상이 아니라 분류를 고정하는 시험이다.

r2 표의 `rearm_blocked`·`rearm_due`·`_open_job_due`는 `global_selector_wake`의 `rearm`·`next_due`로, `journal_contributors`는 `with_open_contributors`로 대체됐다. 기존 시험은 하한 1초에 맞춰 fixture `timer_pass`(재조정 뒤 하한만큼 시계 진행)로 dispatch 시점을 맞췄고, 재개 대기 시험(B61·B77·B17)은 wake 없는 대기로 다시 적었다.

### 구현 리뷰 r3 영향 (CodeGraphContext, 이 worktree 색인 + 새 기호는 `rg`)

| 심볼 | 제품 호출부 | 시험 호출부 |
| --- | --- | --- |
| `global_selector_wake.next_due` (신규) | `_reconcile_locked`(포인터 family), `_finish_schedule`(anchor family) | B61·B77·B85–B87, M절 |
| `global_selector_wake.rearm` (신규) | `_execute_cycle_locked`의 inventory 전 | B77·B85·B97·B99 |
| `global_selector_wake.resume_at` (신규) | `_current_job` → `_inspect_envelope` → `inspect_global_selector` | B17·B86·B87 |
| `global_selector_wake.wake_delay` (신규) | `_reconcile_locked`, `_finish_schedule`, `older_complete_batch`의 철회 보류 | M절 전체 |
| `with_open_contributors` (신규) | `_execute_cycle_locked` | B82·B91·B92 |
| `close_other_families` (신규) | `_execute_cycle_locked`의 재개 블록 뒤 | B88·B89 |
| `_reject_orphan_journal` (신규) | `_close_obsolete` ← `older_complete_batch` | B90 |
| `verify_contributors` (`is_dir` 분기 제거) | `_resume_pending_commit`, `_empty_inventory`, `_execute_cycle_locked`의 publish 콜백 | B93–B95·B100 |
| `_pointer_family` (신규) | `_current_job` | B86 |
| `verify_contributors` | `_resume_pending_commit`, `_empty_inventory`, `_execute_cycle_locked`의 publish 콜백 | B73·B81·B93–B95 |
| `_inspect_namespace` (`PermissionError` 분류) | `eligible_projects`, `with_open_contributors`, `_resolve_batch` | B95 |
| `_reconcile_locked` | `reconcile_wake` ← `learning.api` 전역 재조정(runtime wake timer) | ledger·handoff·recovery 1117 |
| `_finish_schedule`·`_settle_terminal`·`_after_activation`·`_empty_inventory` (`family` 인자) | `_execute_cycle_locked` 종결 경로 | B61·B70·B76, `test_global_selector`의 `test_p2_rotation_pending_recovery_remainder_wake_and_effective_parity`(`_finish_schedule` 직접 호출, 남은 fresh 1의 3시간 wake), handoff 1117의 `_finish_schedule` patch |
| `_record_train_error` (attempts 환불) | `_ensure_trained`의 trainer 예외 | B03·B04·B65·B79·B96 |
| `_offer_wake` (하한) | `schedule_if_needed`, handoff | handoff·ledger·recovery 1117(fixture `dispatch_due`·`timer_pass`) |
| UI `globalSelectorBlockedLabel`·`globalSelectorJobStatus` (신규) | `statusForScheduledWake`·`statusFromState` ← `globalStatus` ← `GlobalSelectorCard` | `global-selector-retry.test.mjs` |

영속 상태: `global_jobs`의 writer는 `wake.rearm`(blocked→queued, failures 0, retry_at 0, reason NULL), `wake._open_row_due`(역행 clamp의 retry_at과 1.1.16 상태 정규화), `wake._rearm_row_due`(역행 시 `updated_at`=now), `close_other_families`·`_close_obsolete`의 supersede, `_record_train_error`(미룸 시 attempts−1)다. `global-apply.json`의 새 writer는 `_reject_orphan_journal`(`abandon_pending`)이다. `global-schedule.json`의 `nextCheckAtEpoch`는 `_finish_schedule`이 scan 의무로만 쓰고 `_reconcile_locked`는 역행 clamp로만 쓴다. reader는 `next_due`·`resume_at`·`_current_job`·`_blocked_batches`다. 1.1.16 writer의 행(block의 retry_at=block+3시간, attempts 30 block, 다른 family job, receipt)은 B17·B88·B89·B91·B97이 출시 writer로 만든다.

## main 통합 (a89941b9, #313 재검수)

이 브랜치는 main `a89941b9` 위의 커밋 하나다. 원래 커밋 37개는 `backup/mv-1117-admission-91f0b923`(`eca35093..91f0b923`)에 있다. 충돌은 세 파일에서 났고, 두 쪽 동작을 모두 둔다.

| 파일 | 통합 지점 | 근거 |
| --- | --- | --- |
| `memvane/runtime/runtime_wake_policy.py` | `settle`의 순서: `_handler_outcome`(handler가 정상 반환한 값: `WakeRetry`는 revision 범위 재시도, 그 밖의 참은 ACK) → laya-sync·compile 진행 → `_compile_wait_due`(laya-compile `DispatchFailure`의 `owner_busy`·`compile_paths_unavailable`·`writer_retry_wait`의 `next_due`) → 나머지 오류 | 두 판정은 입력이 겹치지 않는다. `_handler_outcome`은 `error is None`일 때만, `_compile_wait_due`는 laya-compile의 `DispatchFailure`일 때만 값을 낸다. 전역 Selector의 깨움 계산(`global_selector_wake.next_due`)은 handler와 timer 재조정 안에서 끝나 `WakeRetry` 지연, 새 offer, 원장 기한 정렬(`WakeQueue.align`)로만 queue에 닿고, compile writer의 재시도 due(`nextDue` → `next_due`)는 오류 경로로만 닿는다. 같은 행을 두 규칙이 동시에 정하지 않는다 |
| `memvane/runtime/runtime_work.py` | `_settle_row`의 세 갈래: ACK(revision 범위 삭제와 새 revision 재대기), revision 범위 재시도(`WakeRetry`: attempts·reason 계수 없음, 실행 중 들어온 새 revision 보존), 계수 재시도(#313의 경로 재확인 규칙: `compile_paths_unavailable` 대기 중 들어온 수동 요청 revision은 `MIN(due,:due)`로 즉시 실행 유지) | #313의 `drain` 계수 갈래 UPDATE를 그대로 `_settle_row`의 마지막 갈래로 옮겼다. revision 범위 갈래는 전역 Selector(`run_wake`)와 프로젝트 learning(`shared_dispatch._spawn_preflight`의 자원 미룸, `wiring.learning`이 전달하는 trainer `ResourceDeferred`)이 쓴다. 이 갈래는 handler가 정상 반환한 `WakeRetry`에서만 생기고 경로 재확인 규칙은 laya-compile `DispatchFailure`의 계수 갈래에만 있으므로, 두 규칙은 같은 행을 정하지 않는다(`test_learning_wiring_propagates_preflight_retry_without_ack`). `_upsert`는 #313의 `wake_policy.offer_update`를 쓰고, 이 브랜치의 overflow 승격(`_promote_overflow`의 전역 Selector `at` 보존)과 `offer(if_missing=)`는 그 위에서 그대로 동작한다 |
| `ui/dist/assets/app.js` | 병합된 `ui/src`(양쪽 `api/types.ts` 추가 필드 포함)로 다시 빌드 | 산출물이라 소스에서 만든다. main에 dist 원본 digest 가드는 없다 |

`tests/support/durations.json`은 자동 병합으로 이 브랜치가 바꾼 모듈은 이 브랜치 값, 나머지는 main 값이다(양쪽이 같은 모듈을 바꾼 경우는 없다). `tests/structure/v1_guard.py`·`memvane/runtime/runtime_admission.py`·`memvane/runtime/tests/integration/test_runtime_wake_queue.py`·`ui/src/api/types.ts`는 충돌 없이 합쳐졌고 main 시험은 고치지 않았다.

### main 통합 영향 (CodeGraphContext, 이 worktree 색인)

| 심볼 | 제품 호출부 | 시험 |
| --- | --- | --- |
| `runtime_wake_policy.settle` | `runtime_work.drain` | runtime `test_runtime_wake_queue`·wake policy 단위 시험, #313 compile writer 재시도 시험, learning 전역 Selector 1117 시험 |
| `runtime_wake_policy._handler_outcome` | `settle` | 위와 같음 |
| `runtime_wake_policy._compile_wait_due` | `settle` | #313 시험(runtime·wiki compile) |
| `runtime_work._settle_row` | `drain` | runtime·learning 1117 시험 |
| `runtime_wake_policy.offer_update` | `runtime_work._upsert` ← `WakeQueue.offer`·`_promote_overflow` | runtime `test_runtime_wake_queue` |
| compile writer 재시도 due(`nextDue`) | `wiki/compile/backfill_work` → `selected_execution` → `app/runtime_dispatch`(`DispatchFailure.next_due`) → `_compile_wait_due` | #313 시험 |
| `global_selector_wake.next_due` | `global_selector._finish_schedule`, `global_selector_recovery._reconcile_locked` | learning 1117 시험 |

## 구현 리뷰 r4 처리

| r4 지적 | 처리 | 회귀 시험 |
| --- | --- | --- |
| P1-1 | `select_unblocked(held=)`가 건너뛴 block 배치의 fresh 키를 모으고, `older_complete_batch`의 `_classify_job`은 증거 없는 열린 job의 키가 그 부분집합이면 대체로 닫는다. 증거가 모자라면 `_park`로 `deferred_recovery`(`global_batch_unselectable`, +3시간) 명시 대기 | B101·B103 |
| P2-1 | 큐에 미래 기한을 두지 않는다. 점검이 원장 기한에 지금 실행 행을 넣는다(아래 R2) | B105 |
| P2-2 | trainer 예외의 기록 시각은 live 시계에서 trainer 종료 시각이고 그 기한은 원장에만 있다. 조기 종결 정산도 `endedAt`을 쓴다 | B107 |
| P3-1 | 포인터 없는 pass는 eligible을 먼저 읽어 family를 정한 뒤 그 family만 `rearm`한다 | B108 |
| P3-2 | main 통합 표의 revision 범위 갈래에 프로젝트 learning(`_spawn_preflight`, `wiring.learning`)을 적고, learning README에 uncounted `WakeRetry`를 반영 | 문서 |

## 구현 리뷰 r5 처리: 전역 Selector 복구는 주기 점검이다

전역 Selector의 기한은 원장에만 있다. 원장은 `global-selector.sqlite3`(`global_jobs`·`global_cycles`·`global_consumption`·`global_wake_holds`), 열린 apply journal, `global-schedule.json`이다. 런타임 wake 큐의 전역 행은 "지금 실행" 요청이다. 미래 기한을 큐에 두지 않는 방식은 Kubernetes informer의 resync와 같은 level-triggered 재동기화다.

- **R1 기한의 원천.** 재시도(`retry_failed`), 자원·우선 미룸(`deferred_*`), 철회 확인 보류(`global_contributor_revoked`), preflight 미룸, 재개 대기 block, scan 기한, pass 종료 보류는 모두 원장에 쓴다. 전역 handler(`run_wake`)는 원장을 쓴 pass를 ACK한다. 원장을 쓰지 못한 pass(`global_ledger_unwritable`)만 runtime의 uncounted 재시도(`WakeRetry`, 60초)로 같은 행을 되돌린다. 전역 경로는 지연(delayed) 행을 만들지 않는다.
- **R2 점검.** `global_selector_recovery.reconcile_wake`가 점검이다. `global-selector.lock`을 비차단으로 잡고(실행 중 pass가 있으면 아무것도 하지 않는다) 원장만 읽는다. Selector·모델·inventory는 읽지 않는다. 원장 기한(`global_selector_wake.next_due`)이 `now` 이하일 때만 `offer(if_missing=True)`로 지금 실행할 행 하나를 넣고, 기존 행(pending·running·overflow)은 바꾸지 않는다. 기한 전에는 offer하지 않는다. 점검은 runtime timer(`runtime_wake_timer.timer`)가 매 반복 부른다. 주기는 기존 `TIMER_CHUNK_SECONDS`(15초)다. 원장에 의무가 남아 있는 동안 점검이 참을 돌려 timer가 살아 있고, 한 시간 수명이 끝나면 `runtime_work.main`이 `recovery_pending`으로 후속 timer를 띄운다. resident `Service._tick_loop`의 30초 확인과 hook 시작은 metadata 힌트 `recovery_pending`(SQLite를 열지 않는다)으로 timer만 띄운다. 새 주기를 두지 않는 이유: 원장 기한은 60초~1일 단위의 학습 재시도라 15초 해상도로 충분하고, 기존 timer는 이미 owner lease·수명·재기동을 갖춰 새 주기는 같은 장치를 하나 더 만들 뿐이다.
- **R3 새 입력.** 프로젝트 handoff(`schedule_if_needed`)는 fresh gold의 durable 입력 세대(`family`와 fresh evidence key 집합의 SHA-256)를 `global-schedule.json`의 `inputDigest`와 비교한다. 같으면 아무것도 쓰거나 offer하지 않는다(`input: unchanged`). 다르면 scan 기한을 더 이른 쪽으로 쓰고, 기한이 지났으면 그 자리에서 plain offer로 지금 실행 행을 넣는다(실행 중 행이면 새 revision이 ACK 뒤 다시 실행된다). offer가 등록된 뒤에만 `inputDigest`를 저장하므로 등록 실패는 다음 handoff가 다시 시도한다. 기한 전이면 세대와 기한만 쓰고 점검이 기한에 offer한다.
- **R4 시계 역행.** 원장 기한이 정책 간격보다 멀면 `now`+간격으로 한 번 기록한다. 간격은 열린 job·철회 보류·scan 3시간, 재개 대기 block 1일, 보류(`global_wake_holds`)는 그 백오프다. 모두 86,400초 이하다. 보류의 `until`은 읽은 값과 같을 때만 바꾸는 CAS(`UPDATE … WHERE until=?`)로 쓴다. job의 `retry_at`·`updated_at` clamp는 job id로만 쓰고, 그 writer들은 `global-selector.lock`으로 직렬화된다. 기록한 뒤에는 다음 점검이 같은 기한을 읽는다.
- **R5 pass 종료 보류.** pass가 끝나면(결과·예외와 무관하게, `global-selector.lock` 안에서) `settle_pass`가 원장 기한을 다시 계산한다. 그 기한이 여전히 지났으면 기한을 정한 의무 하나(열린 journal·job·재개 block은 그 job, 아니면 scan)에 `global_wake_holds` 행을 쓴다: `until` = 종료 시각+백오프. 백오프는 60초에서 시작해 같은 상태면 2배, 상한 86,400초다. 상태는 job이면 (status, attempts, failures, reason, cycle status, 열린 journal의 phase·apply id), scan이면 (`nextCheckAtEpoch`, `inputDigest`)다. 상태가 바뀌면 보류는 효력이 없고 다음 보류는 60초부터다. pass 밖으로 나온 `ResourceDeferred`는 그 재시도 지연(60·300초)보다 짧게 보류하지 않는다. 닫힌 job의 보류 행은 다음 정산이 지운다. `reconcilePending`이 false인데 기한이 남으면 정산이 힌트를 먼저 켠다.
- **R6 runtime 공용 코드.** `WakeQueue`·`_settle_row`·overflow·`WakeRetry`에는 Selector 전용 분기와 공용 추가가 없다. overflow `at`은 offer 시각이고 승격은 즉시 실행이며, 이 규칙은 v1.1.16과 같다.
- **R7 출시 행.** v1.1.16 writer가 남긴 Selector delayed 행(reason `delayed`, 미래 due)은 지우지 않는다(runtime README 계약: wake 행을 지우는 경로는 없다). 그 행이 due에 dispatch되면 `run_wake`가 Selector·모델 로드 전에 원장만 읽고(`global_selector_recovery.released_delay_not_due`: `next_due(write=False)`, query_only 연결, 역행 clamp도 쓰지 않는다) 원장 기한이 아직이면 pass 없이 ACK한다. 원장 기한이 먼저 오면 점검의 plain offer가 그 행을 지금으로 당긴다. 새 코드는 Selector delayed 행을 만들지 않으므로 같은 행이 다시 생기지 않는다. 업그레이드 뒤 한 번뿐인 worker spawn은 허용한다.

### 원장 상태 × 점검 시점 × 새 입력 × 출시 행

점검 시점은 기한 전(`now`<기한), 기한 후(`now`≥기한), 역행(기한>`now`+간격)이다. "offer 1"은 점검이 지금 실행 행 1개를 넣는다는 뜻이고, 그 행의 dispatch가 pass 1회다. 칸의 시험은 실제 writer(현재 writer 또는 v1.1.16 `ReleasedWriter`)가 쓴 행으로 주입 시각에서 개수·상태를 단정한다. R01–R17은 `memvane/learning/tests/globalwake/test_global_admission_resync_1117.py`의 `test_rNN_*`다.

| 원장 상태 | 기한 전 | 기한 후 | 역행 | 시험 |
| --- | --- | --- | --- | --- |
| 의무 없음 | offer 0, `reconcilePending=false` 기록 | (기한 없음) | (기한 없음) | B17·B23, R15 |
| scan 기한(`nextCheckAtEpoch`) | offer 0 | offer 1, pass가 scan을 정산 | 기한을 `now`+3시간으로 저장, offer 0 | R06(job 없는 preflight 미룸), B43 |
| 열린 job `queued`/`trained`, 보류 없음 | (즉시) | offer 1, dispatch 1 | (즉시) | R01 (r5 P1-1) |
| 열린 job `retry_failed`/`deferred_*` | offer 0, Selector pass 0 | offer 1 | `retry_at`=`now`+3시간 저장 | R13, B43 |
| 철회 확인 보류 | offer 0 | offer 1, 같은 관측이면 닫음 | `now`+3시간 저장 | B73·B98 |
| 열린 journal | (즉시) | offer 1, dispatch 1 | (즉시) | R02 (r5 P1-1), B90 |
| 재개 대기 block(`updated_at`+1일) | offer 0 | offer 1, pass가 rearm 후 학습 | `updated_at`=`now` 저장 | B61·B99, R10·R17 |
| 최종 block·소비·다른 family | offer 0(의무 없음) | offer 0 | offer 0 | B97·B88, R15 |
| 보류, 같은 상태 | offer 0 | offer 1, 진행 없으면 보류 2배(60·120·240·480초, 상한 1일) | `until`=`now`+백오프로 한 번 저장 | R07 (r5 P2-5)·R08은 `settle_pass` 직접 호출, R09는 handler 전체 |
| 보류, 상태 바뀜 | 보류 무효: 원 기한으로 판정 | 원 기한으로 판정, 다음 보류 60초 | — | R08(`settle_pass` 직접 호출) |

| 새 입력 | 결과 | 시험 |
| --- | --- | --- |
| 없음 | 위 표 | — |
| 새 세대, scan 기한 지남 | handoff가 offer 1. pass 실행 중이면 새 revision이 ACK 뒤 dispatch 1 | R03 (r5 P2-1, job 재시도 전 run-now 행이 연 대기 pass) |
| 새 세대, scan 기한 전 | offer 0, scan 기한=min(기존, 새 기한), 기한에 점검이 offer 1 | 회귀 시험 없음(R13은 열린 job의 재시도 기한만 다룬다) |
| 같은 세대 재위임 4회 | 쓰기 0·offer 0, 원장 동일, trainer 추가 0. 새 case 1개면 offer 1 | R05 (r5 P2-3) |
| 큐 포화 | overflow `at`=offer 시각, 승격 즉시 실행, 점검이 행을 바꾸지 않음 | R04 (r5 P2-2, `MAX_WAKES=1`·schedule 읽기 mock) |

| 출시 writer 큐 행 | 원장 기한 전 | 원장 기한 후 | 시험 |
| --- | --- | --- | --- |
| 없음 | offer 0 | offer 1 | R01 |
| delayed 행이 원장보다 이름 | 점검 offer 0. 그 due에 dispatch 1, Selector pass 0·trainer 0·원장 DB 바이트 변화 0으로 ACK, 이후 행 0 | — | R11 (r5 P3-2) |
| delayed 행이 원장보다 늦음 | 유지 | 점검이 지금으로 당김, dispatch 1·학습 1, 이후 행 0 | R12 |

출시 writer의 overflow 행과 공유 자원 admission 거절 칸은 이 표에 없다(「r6 남은 지적」 P2-5·P2-6).

preflight 미룸은 probe가 끝난 시각(live 시계)에서 그 지연을 원장에 쓴다(job 있음: `retry_at`, 없음: scan 기한). 큐에 기한이 없으므로 원장과 큐가 갈라질 수 없다(r5 P2-4). R06은 job이 없는 경우를 단정한다. 기존 job의 preflight 미룸은 released 1117의 `test_v1116_job_deferred_before_start_takes_the_new_reason_and_due`가 cycle을 직접 구동해 단정한다.

### 지운 코드

- D1: `memvane/runtime/runtime_wake_align.py`(`queue_snapshot`·`queue_align`·`place`), `WakeQueue.snapshot`·`align`·`offer(earliest=)`, `runtime_work.request(earliest=, due=, seen=, low=)`, `WakeRetry.due`, `_settle_row`의 `new_input` 표지, `global_selector_wake.claimed_snapshot`·`align`·`wake_delay`, `global_selector`의 `_wake_snapshot`·`_align_wake`, `run_cycle(claimed=)`·`_execute_cycle_locked(seen=)`, `_finish_schedule(scan=)`의 큐 정렬. 시험 `memvane/runtime/tests/integration/test_wake_align_1117.py`, runtime `test_earlier_retained_selector_offer_moves_the_overflow_due_forward`.
- D2: `global_wake_pace` 테이블과 `global_selector_wake.pace`·`held`·`fingerprint`·`inventory_digest`·`create_pace_table`. 시험 `test_global_admission_pace_1117.py`(B101·B103·B107·B108은 R14–R17로 옮김, B102·B104·B109·B105·B106은 지운 장치의 시험이라 R07–R09·R04가 대신한다).
- runtime의 `runtime_wake_policy.py`·`api.py`·`types.py`는 이 브랜치의 첫 커밋 c2e56015와 바이트가 같다. `runtime_work.py`는 c2e56015에 있던 Selector 전용 overflow 기한 저장·승격 분기(3줄 추가·9줄 삭제)를 뺀 만큼 다르다.

### r5 지적별 처리

| r5 지적 | 구조적 처리 | 회귀 시험(개수·상태) |
| --- | --- | --- |
| P1-1 늦게 깨는 timer에서 즉시 job·journal이 실행되지 않음 | 점검이 원장 기한(즉시)을 보고 offer, 큐 기한 비교 없음 | R01(출시 queued job): dispatch [1], trainer 1, (2, 0) applied, 큐 0. R02(현재 writer의 prepared journal): dispatch [1], 누적 trainer 1, journal activated |
| P2-1 대기 pass 중 새 gold가 다음 pass를 잃음 | handoff의 plain offer가 실행 중 행에 새 revision을 남김 | R03: handoff `scheduled`, 다음 행 due=now·attempts 0, dispatch 1·학습 2 |
| P2-2 overflow 새 입력이 원장 기한으로 밀림 | 점검은 기존 행을 바꾸지 않음, overflow는 v1.1.16 규칙 | R04(`MAX_WAKES=1`, schedule 읽기 mock): 승격 행 due=now, 점검 뒤 revision 동일, dispatch 1·적용 1 |
| P2-3 같은 gold 재위임마다 offer | durable 입력 세대 비교 | R05: 4회 offer 0·원장 동일, 새 case offer 1·학습 2 |
| P2-4 preflight 미룸 기한이 큐와 원장에서 갈라짐 | 기한은 원장에만, probe 종료 시각 기준 | R06(job 없음): scan 기한 start+317 하나, job 0, 큐 0, 그 시각 dispatch 1·학습 1 |
| P2-5 역행 뒤 보류가 매 점검 다시 기록됨 | 보류 `until` CAS clamp 한 번 | R07(보류는 `settle_pass` 직접 호출로 씀): 역행 2일 뒤 `until`=now+백오프 저장 1회, 재점검 변화 0, 그 끝에 dispatch 1·학습 1 |
| P3-1 경계 밖 첫 family가 다른 family의 실패 이력을 지움 | `due_block_family`: contributor가 확인되는 재개 block의 family만 rearm | R10: (good, applied, 4, 0)·(stale, superseded, 3, 3), 학습 1 |
| P3-2 출시 delayed 행 | R7(B안) | R11·R12 |
| P3-3 문서 링크 | handoff 시험 링크를 `globalwake/` 경로로 고침 | 문서 |

### r5 영향 (CodeGraphContext, 이 worktree 색인 + 새 기호는 `rg`)

`codegraphcontext update`로 이 worktree를 다시 색인하고 `CALLS`를 조회했다. 별칭 호출(`_offer_wake`·`_wake_registered`·`_write_schedule`)과 runtime dispatch 표의 문자열 진입은 `rg`로 보완했다.

| 심볼 | 제품 호출부 | 시험 호출부 |
| --- | --- | --- |
| `global_selector_wake.next_due`·`owed`·`_owed_db`·`_held`(`write=` 추가, 기본 참) | `_finish_schedule`, `global_selector_recovery.released_delay_not_due`, `global_selector_recovery._reconcile_locked`, `settle_pass` | fixture `ledger_due`(1117 시험 전부), `test_rereview_final_lock_defer_resume_and_real_restore_rejection` |
| `global_selector_wake.settle_pass`·`_hold`(신규) | `global_selector.run_cycle` | R07·R08 |
| `global_selector_wake.create_hold_table`(신규) | `global_selector._db` | 간접(모든 전역 시험) |
| `global_selector_wake.offer`(`_offer_wake`)·`registered`(`_wake_registered`) | `schedule_if_needed` | `test_global_selector`·`test_project_admission_1117`·handoff 1117의 `_offer_wake` 패치 |
| `global_selector_recovery._reconcile_locked`·`_offer_due`, `reconcile_wake` | `reconcile_wake` ← `learning.api`의 reconcile 진입 ← `runtime_wake_timer.timer` | ledger·resync·recovery 1117, fixture `reconcile`·`dispatch_due` |
| `global_selector_recovery.due_block_family`(신규) | `global_selector._execute_cycle_locked` | R10 |
| `global_selector.run_cycle(queue=)` | `run_wake` (프로젝트 `schedule._run_due_cycle_locked`·`context_learning_cli.execute`의 `run_cycle`은 다른 모듈의 함수) | fixture `cycle`·`dispatch` |
| `global_selector.run_wake`·`global_selector_recovery.released_delay_not_due`(신규) | `learning.api`의 `global-selector` handler ← runtime `drain` | fixture `dispatch`, R11·R12 |
| `global_selector.schedule_if_needed` | `handoff_from_project` ← 프로젝트 `_global_handoff` | R03·R04·R05, ledger 1117 |
| `global_selector._finish_schedule(remaining=)` | `_settle_terminal`, `_after_activation`, `_empty_inventory`, `_execute_cycle_locked` | `test_global_selector`(직접 호출 1곳) |
| `global_selector_apply.write_schedule(input_digest=)` | `global_selector._write_schedule` 별칭 ← `schedule_if_needed`·`_finish_schedule`·`_defer_before_start`, `recovery._reconcile_locked`·정리 경로, `wake.settle_pass` | host `test_start_owner_recovery_1117`, resident `test_tick_selector_recovery_1117`, ledger·recovery·handoff·wake·resync 1117 |
| 지운 D1·D2 기호 | 남은 참조 0(`rg`) | 시험 파일 2개와 runtime 시험 1개 삭제 |

영속 데이터:

- `global_wake_holds`(원장 DB, 신규): writer `wake._hold`(upsert·닫힌 job 행 삭제)와 `wake._held`(역행 CAS), reader `wake._holds` ← `_owed_db`. 테이블은 `global_selector._db`가 만든다. 1.1.16 DB에는 없고 없으면 보류 없음으로 읽는다(`_holds`가 테이블 존재를 확인).
- `global-schedule.json`의 `inputDigest`(신규 필드): writer `write_schedule`(모든 쓰기가 이어 씀) ← `schedule_if_needed`, reader `schedule_if_needed`·`global_selector_recovery.released_delay_not_due`·`recovery._reconcile_locked`·`wake.settle_pass`. 1.1.16 파일에는 없어 첫 handoff가 새 세대로 본다(offer 1).
- `global_jobs.retry_at`·`updated_at`: writer는 기존 writer와 점검의 역행 clamp(`wake._open_row_due`·`_rearm_row_due`, job id로 쓰고 `global-selector.lock`으로 직렬화)다.
- runtime 큐 `wakes`·`wake_overflow`: writer·reader는 `offer`·`_upsert`·`_promote_overflow`·`drain`·`_settle_row`다. overflow `at`=offer 시각, 승격은 즉시 실행이며 v1.1.16과 같은 규칙이다. 전역 경로의 writer는 `recovery._offer_due`·`wake.offer`이고 둘 다 지연 없는 offer다. v1.1.16 writer(`ReleasedWriter`)가 쓴 delayed 행의 reader는 `_offer_due`(당기기 판단)와 `run_wake`(ACK 판단)다.

### 남은 위험

- 열린 job이 있는 동안 새 gold의 handoff offer가 등록되지 않으면(큐 포화 등) 그 입력은 `inputDigest`를 쓰지 않아 다음 handoff가 다시 시도하지만, 다음 handoff가 없으면 원장 기한(열린 job의 `retry_at`)까지 기다린다.
- 점검 해상도는 timer 주기(15초)다. timer가 떠 있지 않은 동안의 기한은 resident tick·hook 시작의 `recovery_pending` 힌트가 timer를 띄울 때 처리된다.
- v1.1.16 delayed 행은 업그레이드 뒤 한 번 worker spawn을 일으킬 수 있다(Selector·모델 로드 0).

## r6 남은 지적

구현 리뷰 r6에는 P0·P1이 없다. 아래 항목은 머지를 막지 않는 후속 항목이다. 리뷰 규칙의 P2(드문 경계 조건의 결함)와 P3이며, 주석·문서 정정은 이 문서와 resync 시험 주석에 반영되어 있다.

| 지적 | 위치 | 영향 |
| --- | --- | --- |
| P2-1 동시 handoff | `global_selector.schedule_if_needed`, `global_selector_apply.write_schedule` | 비교와 `inputDigest` 기록이 schedule lock 밖에서 갈라져, 같은 세대를 두 handoff가 각각 offer할 수 있다(dispatch 2·trainer 1). 서로 다른 세대가 역순으로 기록되면 오래된 세대가 남을 수 있다. |
| P2-2 새 gold와 job 보류 | `global_selector_wake._state`·`_owed_db` | 열린 job·journal의 보류 상태에 입력 세대가 없어, 새 gold 직후 진행 없는 pass가 이전 백오프를 이어서 두 배로 늘린다. |
| P2-3 역행 clamp와 보류 식별 | `global_selector_recovery._reconcile_locked`, `global_selector_wake._open_row_due`·`_rearm_row_due` | scan 보류 상태에 `nextCheckAtEpoch`가 들어 있어 역행 clamp가 보류를 무효로 만든다(1일 보류가 3시간으로 줄 수 있다). job clamp는 job id로만 쓴다. |
| P2-4 손상된 보류 행 | `global_selector_wake._holds`·`_held` | TEXT·비유한 `until`·`backoff` 한 행에서 점검이 예외로 끝나 만기를 놓친다. `inputDigest` 형식도 검사하지 않는다. |
| P2-5 출시 overflow 승격 | `runtime_work._promote_overflow`, `global_selector_recovery.released_delay_not_due` | v1.1.16 delayed overflow는 승격 때 reason 없이 due=now가 되어, 원장 기한 전 Selector pass(열린 journal이면 apply verifier)를 실행한다. |
| P2-6 공유 admission 뒤의 ACK | `runtime_work.drain`, `runtime_wake_policy.needs_compute_admission` | 모델 없는 출시 행 ACK와 정상 Selector 행이 공유 compute admission 거절에 막혀, 행을 둔 채 worker 기동을 반복한다. |
| P3-1 UI 실제 만기 | `global_selector_read.inspect_global_state`, `ui/src/components/GlobalSelectorSection.tsx` | 화면이 보류를 합친 원장 기한과 의무 종류를 보여 주지 않고, 큐가 비면 상태가 유휴로 나온다. |
| P3-2 family 선택 전 gold 검증 | `global_selector_recovery.due_block_family` | namespace만 확인하고 block의 gold를 확인하지 않아, gold가 철회된 앞선 family의 실패 수를 rearm이 초기화할 수 있다. |
| P3-3 점검 쿼리 범위 | `global_selector_wake._consumed`·`_owed_db`, `global_selector._db` | 15초 점검이 소비 키 전부와 종료된 job 전부를 읽고, 출시 원장의 첫 점검이 쓰기 연결로 보류 테이블을 만든다. |
| P3-4 시험 보강 | `test_global_admission_resync_1117.py` | R02의 최종 job·큐, R06의 기존 job 느린 probe, R13의 기한 전 새 handoff와 이후 dispatch·trainer, R16의 둘째 오류·셋째 시도·실패 수를 단정하지 않는다. |
