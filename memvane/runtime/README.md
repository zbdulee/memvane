# 런타임

wake 큐, admission, lease와 자원 정책을 다룬다. wake kind는 `laya-sync`·`laya-compile`·`learning`·`global-selector`·`auto`다. 알 수 없는 wake kind는 보존하고, 출시 전 빌드가 남긴 `index`·`update`·`cleanup` 행만 큐를 읽을 때 `retired_kind` 사유(`runtime-wake-drops.json`)로 지운다. `offer(delay=...)` 지연 상한은 전역 Selector의 3시간 점검 주기를 수용하는 `MAX_OFFER_DELAY`(10,800초)다.

`runtime_main(['snapshot-readonly'[, root]], execute=collector)`는 wake 큐를 읽기만 한 스냅샷 dict를 `collector`에 넘기고 0을 돌려준다. `wakes`·`wake_overflow`·`wake_meta`를 `PRAGMA query_only`로, `runtime-wake-failures.json`·`drops`·`overflow`·`preparing`·`deferred` 파일을 그대로 읽는다. `service_root(create=False)`라 디렉터리를 만들지 않고, `WakeQueue.pending()`과 달리 행을 지우거나 승격하지 않으며 lease를 잡지 않는다. `QMD_SETUP_GUARD_FIXTURE=1`에서는 테스트 runtime root나 platform temp 안의 명시 root만 읽고 계정 홈의 큐는 `fixture_blocked`로 답한다.

구현: `claude_home.py`, `host_bundle.py`, `host_inventory.py`, `lock_holder.py`, `qa_model_budget.py`, `resource_controls.py`, `resource_platform.py`, `runtime_admission.py`, `runtime_cpu.py`, `runtime_handlers.py`, `runtime_lease.py`, `runtime_monitor.py`, `runtime_wake_policy.py`, `runtime_work.py`, `wake_cancel.py`, `wake_wait.py`.

selector 유지보수의 재시도 예약은 기존 `learning` kind와 canonical project
target을 사용한다. `laya-sync` 행의 due는 학습 backoff로 미루지 않는다.

큐는 게시된 색인이 없거나 다시 만드는 중인 프로젝트의 첫 색인 행을 가장 먼저
고른다(`runtime_wake_policy.first_rows`). 첫 색인인지는 `drain`이 받은
`initial_build` callback이 답한다(app이 `install.api.initial_build_waiting`을
넣는다). callback이 없거나 예외를 내면 일반 순서다. 첫 색인이 여러 개면 기한이
이른 것부터 한 회차씩 번갈아 돈다. 실행 중인 작업은 중단하지 않는다.
카드가 남은 회차는 남은 수가 최저치보다 줄었을 때만 바로 다시 기한이 되고 실패
수를 0으로 되돌린다. 줄지 않은 회차와 실패는 세며, 연속 3회
(`INITIAL_BUILD_FAILURE_CAP`)부터 일반 순서로 돌아가고 기존 backoff와 retry cap을
따른다. 최저치는 `runtime-wake-progress.json`에 두고 중간 실패에는 지우지 않는다.
기록의 `of`는 센 작업(view와 첫 빌드·재빌드 구분)이다. 다른 브랜치나 게시된
색인의 재빌드는 자기 최저치로 시작한다.

`laya-compile`의 `deferred:pending:compile_progress`는 backlog(source 큐 행과
시도할 refresh 이벤트)가 pass 앞보다 줄어든 pass다. 남은 작업은 30초 뒤
재시도하고 기존 실패 횟수를 늘리지 않는다. 선택 실행은 pass 뒤의 backlog를
결과에 싣고, 큐는 wake별 최저치(`floor`)와 "최저치를 갱신하지 못한 연속
pass 수"를 큐 옆 `runtime-wake-progress.json`에 둔다. 최저치를 갱신한 pass는
그 수를 0으로 되돌리므로 계속 줄어드는 backlog는 크기와 무관하게 무집계로
이어진다. 줄었다가 되돌아오는 backlog가 연속 120회
(`COMPILE_PROGRESS_STREAK_CAP`)를 넘으면 그 뒤는 집계되는 재시도이고 기존
retry cap을 따른다. backlog를 싣지 않는 worker의 답은 매 pass를 센다. 다른
결과가 나오면 기록을 지운다. 무진척 pending과 실제 실패는 기존 retry cap을
따른다. wake kind·저장 형식은 그대로이며, 이 detail을 모르는 구 worker는
기존 실패 집계 규칙으로 처리한다.

`laya-compile`이 compile run 잠금 경합을 확인하면 `deferred:deferred:owner_busy`로
유예한다. worker 시작 시의 경합과 종료 뒤 idle 확인 시의 경합 모두 현재 실패
횟수에 따른 backoff를 사용하며, 실패 횟수를 늘리거나 wake를 폐기하지 않는다.

wake 이벤트의 `outcome`은 dispatcher(`memvane/app/runtime_dispatch.py`)가 정한다.
다음 pass로 일을 넘긴 정상 handoff는 `progress`다: `laya-sync`의
`schema3_progress_ingest`·`schema3_progress_vector`·`schema3_vector_budget`·
`schema3_vector_content_busy`와 `laya-compile`의 `compile_progress`. 그 밖의
미완료는 `failed`다. main view를 게시한 `laya-sync` pass는 연결 view가
기다려도 `indexed`·`unchanged`로 ACK되고 대기는 `linked` 필드에 남는다.

백그라운드 프로세스는 호스트 설치 기록과 경로·manifest를 확인한 최신 1.x 번들에서 실행한다. 자기 번들이 사라지거나 바뀌면 timer와 worker는 기존 wake를 보존하고 후속 프로세스에 넘긴다. 설치 기록을 확인할 수 없으면 기존 큐를 남긴 채 재시도하며, 백그라운드 번들 목록 확인 실패는 1시간이 아니라 짧은 재시도 간격(60초→300초→3600초 백오프, 설치 기록 변경 시 초기화) 뒤 다시 확인한다. 프로젝트의 journal·provider 증명은 후속 worker가 다시 수행한다.

`claude_home.py`는 `plugins`가 계정의 `~/.claude/plugins`로 이어지는 Claude 프로필이면 계정 폴더에서 설치를 찾고, 기록의 `installPath`를 `kernel/bundle_paths.claude_install_root`로 판정한다.

백그라운드 프로세스는 wake 큐 옆 `runtime-host-inventory.json`에 호스트 설정과 실행 파일별 목록 결과를 최대 8개 공유한다. 시작 기록은 300초 동안 유효하며 큐 쓰기 잠금은 파일을 읽고 쓸 때만 잡는다. 목록 명령 한도는 호스트당 120초다. 다른 프로세스가 읽는 동안에는 설치 여부를 모르는 상태로 처리하고 제거 유예 300초는 각 프로세스가 직접 센다. 큐 DB 잠금 경합 중에는 제거를 판단하지 않고 같은 설치 기록의 부재 시각만 보관한다. 공유 저장이 불가능하면 프로세스 안에서 결과와 재시도 간격을 유지한다. 완료된 목록 실패는 설치 로그 경로가 있는 다음 비종료 프로젝트 wake에서 `runtime.bundle` 이벤트로 최대 한 번 남긴다. 훅의 빠른 조회는 이 파일을 읽지 않는다.

`wake_cancel.py`는 한 (kind, target)의 wake 행과 overflow 여부, 큐 DB에 남아 있을 수 있는 `wake_cancellations` 감사 행을 읽기 전용으로 보여 준다(install의 `build-wake-status`). `initial_build`를 받으면 `drain`과 같은 순서로 계산한 자리(`place`: 우선 여부, 기한까지 남은 초, 실행 중인 다른 작업의 종류, 먼저 뽑힐 행의 종류별 수)를 더한다. wake 행을 지우는 경로는 없다.

`Coordinator`의 gate(`provider.lock`·`control.lock`·`trainer.lock`·`compute.lock`)가 다른 holder에게 잡혀 있으면 `learning_compute_busy`(기한이 있는 대기는 `learning_inference_deadline`)로 미루고, `ResourceDeferred.report`의 `gate`에 그 gate 이름(`provider`·`control`·`trainer`·`compute`)을 싣는다. 사유 코드는 gate와 무관하게 같다. 색인·초기 빌드·recall 경로(`index_check`, `index_activity`)는 학습 gate나 추론 demand를 기다리지 않고 `index-recovery.json`으로 별도 hysteresis 상태를 유지하며, 거절 사유는 `index_deferred_resource`를 쓴다. `trainer.lock`이 잡힌 상태를 확인하면 `index-demand.json`(TTL 10초)을 기록한다. 학습 잠금이나 회수 가능량을 확인할 수 없으면 실제 가용 메모리로 판정한다. 프로젝트 trainer의 활성 RSS 예약은 색인 admission에 `total_mib` 상한까지 더한다. 전역 Selector 학습은 색인에 RSS credit을 게시하지 않고 `priority_work()`는 커밋된 group 경계에서 확인한다. 전역 trainer 부모의 hard stop과 프로젝트 trainer의 양보 기한은 계속 적용한다.

`lock_holder.py`는 `runtime-worker.lock`과 `compute.lock`의 보유자를 잠금 파일 앞 256바이트의 기록(pid, kind, 획득 시각, 부팅 뒤 경과 초)으로 남긴다. 보유자는 잠금을 얻은 뒤 이미 연 descriptor에 쓰고 닫기 전에 해제 표시로 덮는다. kind는 worker lease가 `worker`와 실행 중인 wake kind, compute가 `inference`·`apply`·`preparation`·`step`·`startup`이다. 잠금 여부는 flock만 정하며 기록과 관측의 실패는 획득·거절을 바꾸지 않는다. 거절된 경합자는 기록을 한 번 읽는다. 기록이 `STALL_SECONDS`(600초) 이상 묵었으면 `lock.stall` 이벤트를 계정 runtime 로그(`<runtime root>/events.jsonl`)에 쓰고, 다음 64바이트에 그 기록의 표시(pid와 부팅 뒤 경과 초)를 남겨 다시 쓰지 않는다. 동시에 거절된 경합자나 표시 전에 죽은 경합자는 같은 이벤트를 두 번 남길 수 있어 읽는 쪽이 기록 단위로 센다. 이벤트의 `recordedPid`·`recordedKind`·`recordedSince`·`recordedUptime`·`heldSeconds`는 적힌 값이며 지금 누가 쥐었는지의 증명이 아니다. 잠겨 있는데 `pidAlive: false`면 descriptor를 물려받은 자식이 쥐었거나, 기록을 남기지 못한 다른 프로세스가 쥔 것이다. pid가 재사용되면 `true`일 수 있다. 기록이 없는 보유자(v1.1.19, 쓰기 실패)는 이벤트가 없고 여러 버전을 섞어 쓰는 경우는 지원하지 않는다. 시계는 잠자기 시간을 세지 않는다.

다른 도메인이 쓰는 자원 핸들(`Coordinator`, `WakeQueue`, `Supervisor`, `TrainingGuard`)의 공개 멤버는 `types.py`의 Protocol에 적힌 것뿐이다.

`drain`은 집은 `laya-sync` 행에 `wake_wait.py`가 만든 `wait`(`waitMs`, `waitReason`)를 실어 app이 `wake.sync` 이벤트에 남긴다. 대기는 행의 due부터, 실패한 시도가 due를 미뤘으면 그 시도가 끝난 때부터 집은 때까지다. `waitReason`은 그중 가장 긴 구간의 사유다: 실패한 시도의 backoff는 사유 코드에 따라 `resource_admission`·`owner_busy`·`retry_backoff`, due 뒤에 worker가 다른 wake를 실행한 시간은 `owner_busy`, 나머지는 `dispatcher_idle`이다. 시도가 끝난 때는 `runtime-wake-failures.json`의 `at`과 `runtime-wake-preparing.json`의 `last`에서 읽고, 둘 다 없으면 시도 횟수의 backoff로 되짚는다. worker가 이어서 일한 구간(`busy`, 벽시계 시작·끝)은 `runtime-worker.lock`의 보유자 기록과 해제 표시에 실려 다음 worker로 넘어간다. 측정이 실패하면 필드만 빠지고 실행 순서와 due는 바뀌지 않는다.

복구 대기(`resource-recovery.json`·`index-recovery.json`)의 `rejected_at`·`last_observed`는 `lock_holder.uptime`(부팅 뒤 깨어 있던 초) 기준이다. macOS 시스템 Python 3.9의 `time.monotonic`은 프로세스마다 0 근처에서 시작하므로 프로세스 사이에 저장·비교하는 값에 쓰지 않는다. 다른 부팅, 미래 값, 벽시계와 어긋나는 값은 버리고 대기 한 번을 새로 센다. 관측의 신선도(`observed_at_mono`)는 한 프로세스 안에서만 비교하며 `time.monotonic`이다.

`writerFloor` 미달(`writer_floor`)이나 다른 메이저(`state_format_mismatch`)로 처리할 수 없는 wake 행은 due·시도 횟수·reason을 그대로 둔 채 `pending`으로 돌려놓는다. 그 사실은 큐 옆 `runtime-wake-deferred.json`에 행 revision·플러그인 버전·재확인 시각(300초 뒤)으로 남고, 같거나 낮은 버전의 호스트는 그 revision을 재확인 시각까지 due로 보지 않는다(worker·timer 기동 없음). 더 높은 버전의 호스트는 행의 원래 due에 처리한다. 그 기록을 쓸 수 없거나 이 호스트의 플러그인 버전을 읽을 수 없으면 행의 due를 재확인 시각으로 미뤄 worker를 연달아 다시 띄우지 않는다. 이때는 더 높은 버전의 호스트도 그 시각까지 기다린다. 호스트 설치 경로 밖의 사본은 live wake 큐를 열지 않는다.
