# MemVane 코드 지도

저장소를 처음 보는 개발자가 프로세스 경계, 주요 실행 흐름, 작업별 파일 위치, 혼동하기 쉬운 이름과 도메인 용어를 바로 찾도록 정리한 안내다. 세부 설계는 [상위 아키텍처](architecture.md)와 [기능별 흐름도](architecture/flows/README.md)를 본다.

## 1. 프로세스 지도

호스트 훅과 백그라운드 작업은 `entry/run.py`(`main`)의 명령 표를 통해 서로 다른 OS 프로세스로 나뉜다.

| 프로세스 | 누가 무엇으로 띄우는가 | 수명·시간 한도 | 보유 락 | 코드 시작점 |
| --- | --- | --- | --- | --- |
| 훅 분류기 (`hook-classify`·`classify`) | `hooks/run-hook`이 모든 훅 이벤트마다 실행한다. Hermes는 `hermes_adapter/core_bridge.py` `_laya_route_state`가 실행한다. | 단발 종료(호스트 훅 timeout 안). | 없음(읽기 전용) | `memvane/host/route_input.py` `main` |
| 훅 응답기 (`hook-serve`) | `hooks/run-hook`이 선택된 route일 때 `exec` 교체한다. Hermes는 `hermes_adapter/core_bridge.py`에서 인프로세스 호출한다. | `hook_budget.arm(watchdog=False)` 기본 18초(`QMD_HOOK_TOTAL_SECONDS` 2~20초). 호스트 timeout은 `gate` 3초, `recall`·`posttool` 22초, 그 외 5초. | 세션 파일 비차단 `flock`, `events.lock` 공유 `flock` | `memvane/host/host_response.py` `main` |
| Wake 워커 (`runtime-work worker`) | `runtime_work.wake`(훅·CLI·타이머·모니터)가 기동한다. | 실행 가능한 wake를 처리한 뒤 종료한다. 번들 인계(`handoff`)는 `HANDOFF_SECONDS`(180초) 대기한다. | `runtime-worker.lock`(인계 시 `runtime-worker-handoff.lock`) | `memvane/app/entry_commands.py` `runtime_work` → `memvane/runtime/runtime_work.py` `main` |
| Wake 타이머 (`runtime-work timer`) | `runtime_work._arm_timer`가 지연 wake·전역 Selector 대기 시 기동한다. | 최대 `TIMER_MAX_SECONDS`(3,600초) 실행한다. 만료(`expired`)·번들 변경 등 재무장 조건이 남을 때만 후속 타이머를 띄운다. | `runtime-wake-timer.lock` | `memvane/runtime/runtime_work.py` `timer` → `memvane/runtime/runtime_wake_timer.py` `timer` |
| Wake 실행 자식 (`wake laya-sync`·`laya-compile`) | `runtime_dispatch.run`이 새 세션·파이프 감시로 기동한다. | 작업 1회 후 종료한다. 바깥 `_run_target`에 `SYNC_SECONDS`·`COMPILE_SECONDS`(각 86,400초) 상한이 있다. | `laya-sync`: 설치 `sync.lock`·`owner.lock`. `laya-compile`: 없음(수명주기 뒤 워커에 위임). | `memvane/app/wake_entry.py` `main` → `memvane/sync/product_sync_worker.py` `run` / `memvane/wiki/compile/selected_execution.py` `run` |
| 위키 컴파일 워커 (`wiki-compile-worker`) | `selected_execution._run`이 선행 수명주기 뒤 작업이 남으면 `subprocess.run`으로 기동한다. | 배치 1회 후 종료한다. 자체 timeout은 없고 바깥 `laya-compile`의 86,400초 상한에 속한다. | 프로젝트 `.compile-run.lock` | `memvane/wiki/compile/wiki_compile_worker.py` `main` → `_main` → `_main_locked` |
| 위키 추출 어댑터·호스트 CLI (`extractor-*`) | 워커·검수기·중복 판정기가 `execution.run_extractor`(cwd=프로젝트 루트)로 기동한다. 기본 어댑터는 `lib.run_isolated_detailed`로 호스트 CLI를 다시 띄운다. | 단발 종료(추출기 `timeout` 설정값). 사용자 정의 `argv` 직접 호출은 기본 어댑터를 거치지 않는 별도 경로다. | `provider.lock` admission. 기본 어댑터는 임시 디렉터리와 `QMD_SANDBOX=1`을 호스트 CLI에 적용한다. | `memvane/wiki/engines/execution.py` `run_extractor` → `memvane/wiki/engines/extractors/lib.py` `run_isolated_detailed` |
| 위키 카드 작성기 (`wiki-compile`) | `wiki_compile_worker.py` `compile_candidate`가 후보 건당 기동한다. | 단발 종료. 자체 subprocess timeout이 없다. | 프로젝트 `.card-write.lock` | `memvane/wiki/compile/wiki_compile.py` `main` → `_compile_locked` |
| 상주 서비스 (`resident-service`) | `resident_service.ensure_service`(recall·sync·학습·setup)가 기동한다. | 번들이 교체되거나 제거되면 진행 중인 작업을 정리하고 종료한다(`DRAIN_BUDGET_SECONDS` 한도). Selector 모델은 900초(`IDLE_RELEASE_SECONDS`) 동안 요청이 없으면 메모리에서 내린다. | `service.lock`, `successor.lock`, `service-lease.lock`, `<socket>.resident.lock` | `memvane/app/entry_commands.py` `resident_service` → `memvane/resident/resident_service.py` `main` |
| 임베딩 워커 (`laya_local_embed_worker.mjs`) | 상주 서비스가 `start_owned_embed_service`로 Node `--serve`를 기동한다. | 상주한다. 미바인딩 유휴 `RECLAIM_SECONDS`(60초) 뒤 회수하며, 응답 한도는 query 15초·document 320초다. | `<socket>.lock` | `memvane/provider/adapters/local_embed_service.py` `start_owned_embed_service` → `memvane/provider/adapters/laya_local_embed_worker.mjs` |
| 런타임 모니터 (`runtime-monitor`) | 상주 서비스 내 추론 스레드(`inference_service._serve`)의 `Supervisor.tick`이 부모 파이프와 묶어 기동한다. | 부모 파이프 종료·설치 제거·번들 변경 시 종료한다. 대기 5초·유휴 30초 주기로 확인한다. | `runtime-monitor.lock` | `memvane/runtime/runtime_monitor.py` `main` |
| 학습 캡처 감독·워커 (`learning-capture` → `learning-capture-worker`) | `capture_dispatch.dispatch`가 편집 recall 출력 flush 직후 감독을 detached 기동한다. 감독이 워커를 실행한다. | 감독이 `CAPTURE_SECONDS`(45초) 대기한다. 초과 시 SIGTERM·SIGKILL 각 `STOP_SECONDS`(5초)로 회수한다. | CPU 공유 lease fd 상속 | `memvane/app/capture_entry.py` `learning_capture`, `learning_capture_worker` |
| 학습 공유 워커·트레이너 (`learning-shared`, `adapter.py`) | `shared_dispatch.learning_worker_step`이 `run-owned-worker` 또는 `run-owned-training`을 기동한다. 학습 시 `LocalTrainer`가 `adapter.py` 자식을 띄운다. | pass·배치 1회 후 종료한다. 자원 압박 시 커서 경계에서 양보한다. | `full-worker.lock`, `shared-worker.lock`, `project-worker.lock`, 전역 `trainer.lock`·`compute.lock`·`provider.lock` | `memvane/app/entry_commands.py` `learning_shared` → `memvane/learning/context_learning/shared.py` `main` |
| 기본 Teacher CLI 자식 (`claude`·`codex`) | `default_teacher._call`이 `teacher_hosts.invoke`로 격리된 호스트 CLI를 건당 기동한다. | 단발 종료. 동의 `timeoutSeconds`와 워커 `safetySeconds` 중 작은 값을 전달한다. | `provider_popen` admission, 격리 임시 디렉터리 | `memvane/learning/context_learning/default_teacher.py` `_call` → `memvane/learning/context_learning/teacher_hosts.py` `invoke` |
| 합성 보정 실행기 (`calibrate_synthetic`, 개발 전용) | 개발자가 `model-test` 가드 아래에서 명시적으로 실행한다. `LocalTrainer`가 `adapter.py predict`를 띄운다. | 단발 종료. 자체 한도는 300초(`max_seconds=300`)다. | 개발 가드 `model-test` 체크포인트 검증 | `memvane/learning/project_learning_setup.py` `calibrate_synthetic` |
| Selector 유지보수 (`selector-maintenance`) | `selector_maintenance.request`(SessionStart·온보딩·sync·전역 스윕·수동 선택) 또는 `learning` wake의 `due_selector_maintenance`가 기동한다. | `MAINTENANCE_SECONDS`(1,800초 `ITIMER_REAL`) 한도 단발 종료. | `learning-prepare.lock`, `selector-warm.lock`, `learning-profile.lock` | `memvane/app/entry_commands.py` `selector_maintenance` → `memvane/learning/selector_maintenance.py` `run` |
| 대시보드 열기 CLI (`ui open`) | SessionStart opt-in 시 `host_response._maybe_auto_open_ui`가 detached 기동한다(`memvane:ui` 스킬도 실행). | 서버 확보와 브라우저 열기 후 종료한다. | `memvane/ui/lifecycle.py` `ensure_server` 호출 시 `server.lock` | `memvane/ui/cli.py` `main` → `open_dashboard` |
| 로컬 웹 대시보드 서버 (`ui serve`) | `memvane/ui/lifecycle.py` `ensure_server`가 detached 기동한다(수동 포그라운드 실행 가능). | 유휴 `idleShutdownMinutes`(기본 30분) 뒤 자동 종료한다. | `server.lock`(시작·교체 조율), `preferences.lock`, `comments.lock` | `memvane/ui/cli.py` `main` → `memvane/ui/server.py` `serve` |
| 설치·온보딩 CLI (`setup`) | `entry/setup.py` 또는 `entry/run.py setup`을 스킬·사용자가 수동 실행한다. | 단발 종료. | `laya-install.lock`, `.install-update.lock` | `memvane/app/setup_entry.py` `main` |

## 2. 핵심 실행 흐름 3가지

### 2-1. 프롬프트 입력 → 위키 카드 주입

1. **[프로세스: 호스트 → `hooks/run-hook` → `hook-classify`]** 호스트가 `hooks/run-hook recall <engine>`을 실행한다. `run-hook`은 sandbox 가드를 확인하고 stdin payload를 임시 파일에 저장한 뒤 `entry/run.py hook-classify`를 호출한다.
2. **[route 판정]** `memvane/host/route_input.py` `main` → `select_hook_route` → `memvane/journal/route_selection.py` `select_route`가 프로젝트 route(`candidate`·`preview`·`worktree`·`legacy`·`blocked`)를 판정한다.
3. **[프로세스 교체: `exec` → `hook-serve`]** 선택된 route면 `run-hook`이 `exec`로 `entry/run.py hook-serve`를 실행한다. `memvane/host/host_response.py` `main`이 route 재검사 전에 `hook_budget.arm(watchdog=False, export=False)`으로 전체 deadline을 건다.
4. **[동기 읽기 준비]** `host_response.py` `serve_selected` → `memvane/recall/selected_recall.py` `serve_endpoint_recall` → `serve_schema3_recall`이 세션 기주입 제외 목록(`memvane/host/session_cards.py`)을 불러온다. 이어 `memvane/journal/journal_reader.py`로 reader endpoint와 schema3 view head를 확인한다.
5. **[FTS 검색과 검색 게이트]** `memvane/recall/reader_dispatch.py` `_query_persisted_schema3`이 `memvane/store/view/view_reader.py`로 FTS 어휘 검색을 먼저 실행한다. 이어 `memvane/recall/domain/search_need.py` `decide`가 검색 게이트를 판정한다. `skip`이면 FTS 결과가 있어도 임베딩·RRF 없이 빈 결과를 즉시 반환한다.
6. **[프로세스 경계: AF_UNIX 소켓 → 상주 서비스·임베딩 워커]** 계속 검색할 때는 `approved_query_vector`가 상주 서비스(`memvane/resident/resident_service.py`)를 통해 임베딩 워커(`laya_local_embed_worker.mjs`)에서 질의 벡터를 받아온다. 이어 `memvane/vectorcache/arena.py`·`scan.py`와 store로 exact semantic 결과를 구하고 RRF로 합친다.
7. **[프로세스 경계: AF_UNIX 소켓 → 상주 서비스 내 추론 스레드]** `memvane/recall/verified_rows.py` `_serve_verified_rows` → `_select_verified_cards`가 `memvane/learning/context_learning/selection_read.py` `select_published` → `live_select.py` `choose` → `inference_service.py` `predict`를 호출한다. 상주 서비스의 추론 스레드(`inference_service.py` `_serve` → `inference_score.py` `infer`)가 최대 3장을 고른다. 준비된 Selector가 없거나 실패하면 RRF 순위를 그대로 쓴다.
8. **[원문 검증·출력]** `memvane/recall/verified_rows.py` `filter_current_sources`가 최종 카드 원문의 SHA-256과 길이를 요청 체크아웃의 허용 raw root에서 확인한다. 검색 시점과 같은 checkout digest·게시 head도 재확인한다. `host_response.py` `render_context`·`host_payload`가 호스트 JSON을 stdout으로 출력하고 `memvane/diagnostics/event_log.py`에 `recall` 이벤트를 남긴다.

### 2-2. 원문 수정 → 위키 카드 게시·색인 반영

1. **[프로세스: 호스트 → `hook-serve` (`compile`)]** 편집 후 PostToolUse `compile` 훅이 `memvane/host/host_response.py` `main`에 들어온다. `_record_edit_compile` → `memvane/wiki/intake/wiki_compile_enqueue.py` `enqueue_payload`(`pending_only=True`) → `memvane/wiki/card/wiki_freshness.py` `record_pending_refresh`가 `.memvane/compile/edit-inbox.jsonl`에 편집 메타데이터를 기록한다. 처리할 항목이나 기록 실패가 있으면 `laya-compile` wake를 요청한다.
2. **[프로세스: 호스트 → `hook-serve` (`index`)]** PostToolUse `index` 훅은 `_request_selected_sync`로 `laya-sync` wake를 요청한다. 다른 등록 프로젝트의 파일이면 `memvane/wiki/intake/external_edits.py` `notify`로 그 프로젝트에도 변경을 알린다.
3. **[프로세스 경계: Wake 워커 → `wake laya-compile`]** `memvane/runtime/runtime_work.py` `drain`이 `memvane/app/wiring.py` `laya_compile` → `memvane/app/runtime_dispatch.py` `run` → `_run_target`(86,400초 상한)을 거친다. 이 경로가 `entry/run.py wake laya-compile <project>`(`memvane/app/wake_entry.py` `main`)를 새 세션 자식으로 띄운다.
4. **[선행 수명주기와 조건부 워커 기동]** `wake_entry.py` `main`이 `memvane/wiki/compile/selected_execution.py` `run` → `_run`을 호출한다. `_run`은 `_pre_worker_lifecycle`로 선행 수명주기 처리를 실행한다. 컴파일·검수 작업이 남으면 `subprocess.run`으로 `entry/run.py wiki-compile-worker`를 띄운다(별도 timeout 인자 없음).
5. **[프로세스 경계: `wiki-compile-worker` 큐 인입]** `memvane/wiki/compile/wiki_compile_worker.py` `_main`이 `try_run_lock`으로 `.compile-run.lock`을 잡은 뒤 `_main_locked`에 들어간다. `recover_pending_refreshes`가 `edit-inbox.jsonl`을 `.memvane/compile/wiki-pipeline.sqlite3`의 source 큐로 옮긴다. 각 작업은 `process_job_settled` → `process_job` → `_extract_for_job` → `memvane/wiki/compile/job_extraction.py` `extract`로 진행한다.
6. **[프로세스 경계: 워커 → `extractor-*` 어댑터 → 격리된 호스트 CLI]** `memvane/wiki/engines/execution.py` `call_paid` → `run_extractor`가 프로젝트 루트를 `cwd`로 `entry/run.py extractor-{claude,codex,hermes}`를 실행한다. 기본 어댑터 내부의 `memvane/wiki/engines/extractors/lib.py` `run_isolated_detailed`가 임시 디렉터리와 `QMD_SANDBOX=1`로 실제 호스트 CLI를 띄워 후보 카드 JSON을 얻는다. 사용자 정의 `argv` 직접 호출은 이 격리를 거치지 않는 별도 경로다.
7. **[프로세스 경계: `wiki-compile` 작성기 — 신규 카드]** `wiki_compile_worker.py` `compile_candidate`가 자체 timeout 없이 `entry/run.py wiki-compile`(`memvane/wiki/compile/wiki_compile.py` `main` → `_compile_locked`)을 실행한다. `.card-write.lock` 아래에서 경로·예산(`memvane/learning/wiki_card_budget.py`)·비밀정보를 검사한다. 신규 카드(및 `discarded` 부활·재생성)는 `memvane/wiki/verify/review_queue.py` `publish_first_card`가 검수 설정을 반영해 게시하고 `laya-sync`를 요청한다.
8. **[기존 카드 갱신의 교체 행 등록]** 기존 카드의 일반 갱신은 `_compile_locked`가 `_enqueue_replace_update`로 분기한다. 이 함수는 교체 이미지를 검수 행에 넣고 기존 카드를 그대로 둔다. 검수가 비활성 상태면 `verified_replacement_requires_review`로 멈춘다.
9. **[프로세스 경계: 자동 검수 CLI → 교체·확정 게시]** 같은 worker pass의 `_run_verify_pass`가 `memvane/wiki/verify/wiki_verify_worker.py` `run`을 호출한다. 검수가 활성이고 대상이 있으면 `execution.call_paid` → `run_extractor`로 격리된 호스트 CLI를 띄워 원문 대조 검수를 수행한다. 통과하면 `_publish_pass` → `memvane/wiki/pipeline/publish.py` `publish_card`가 `status: verified` 카드(교체본 포함)를 원자적으로 게시하고 `reindex_wiki`로 `laya-sync` wake를 요청한다.
10. **[프로세스 경계: `wake laya-sync` → 색인 세대 게시]** Wake 워커가 `entry/run.py wake laya-sync <project>`를 띄우면 `memvane/sync/product_sync_worker.py` `run` → `_publish_schema3` → `_publish_changed_view`가 `memvane/store/view/view_store.py` `ViewStore`에 변경 카드를 적재한다. 벡터가 모두 준비되지 않은 회차(`lexical_first`)에서는 `_publish_generation`으로 lexical head를 먼저 게시한다. 이후 벡터를 채울 수 있으면 `_schema3_rows_vector_publish`로 벡터 세대를 이어서 게시한다.

### 2-3. 학습 사례 수집 → 활성 Selector 승격

1. **[프로세스: 호스트 → `hook-serve` (`posttool`)]** 편집 직후 PostToolUse `posttool` 훅이 `memvane/host/edit_recall.py` `serve`로 편집 recall을 수행한다. 후보 풀과 선택 결과는 `host_response.py`의 `_LEARNING_CAPTURE` 슬롯에 담긴다.
2. **[프로세스 경계: `learning-capture` 감독 → `learning-capture-worker`]** 훅이 응답을 stdout에 flush한 뒤 `memvane/host/capture_dispatch.py` `dispatch`가 캡처 감독(`entry/run.py learning-capture`, `memvane/app/capture_entry.py` `learning_capture`)을 detached 자식으로 띄운다. 감독이 `learning-capture-worker`를 실행한다.
3. **[사례 검증·저장·조건부 wake 예약]** 워커는 `memvane/learning/context_learning/learning.py` `capture_recall` → `seam.py` `observe_published` → `_store`로 후보 풀·스냅샷을 검증해 로컬 DB(`store.py` `capture`, `learning.sqlite3`)에 쓴다. 공유 학습이 활성이고 `shared_queue.py` `enqueue`(공유 `shared-learning.sqlite3`)가 `queued`를 반환하면 `shared_run.py` `launch`로 `learning` wake를 예약한다.
4. **[프로세스 경계: Wake 워커 → `learning-shared` 자식]** `runtime_work.py` `drain`이 `wiring.py` `learning` → `shared_dispatch.py` `learning_worker_step`을 실행한다. `learning_worker_step`은 `full-worker.lock` 아래에서 두 서브커맨드를 조율한다. 전체 실행은 `run-owned-worker`(`shared.py` `_run_owned_worker` → `shared_run.py` `run` → `project_worker.py` `run`)를 띄우고, 자원 압박 양보 뒤 재개는 `run-owned-training`(`shared.py` `_run_owned_training` → `shared_run.py` `run_training_pending`, `shared_run.run` 미호출)만 실행한다.
5. **[프로세스 경계: 기본 Teacher CLI 호출]** 전체 실행의 기본 Teacher 경로는 `project_worker.py` `_default_teacher_pass` → `general_teacher.py`가 재노출한 `default_teacher.py` `process_pending_default` → `_call` → `teacher_hosts.py` `invoke`로 이어진다. `teacher_isolation.py`·`egress_guard.py` 검사 뒤 격리된 Claude/Codex CLI를 호출해 카드만 보고 생성한 정답(`gold`)을 저장한다.
6. **[학습 분기: 프로젝트 학습 vs 전역 위임]** `shared_run.py` `run_training_pending`은 전역 위임 대상이면 `global_selector.handoff_from_project`로 넘긴다. 프로젝트 학습이면 `shared_train.py` `train_due` → `automatic_staging.py` `train_due_staged`를 실행한다. 계정 전역 학습은 Wake 워커의 `wiring.py` `global_selector` → `global_selector.py` `run_wake` → `run_cycle`이 맡는다.
7. **[프로세스 경계: 로컬 트레이너 `adapter.py` 자식]** 프로젝트 학습과 전역 학습 모두 `local_cycle.py` `VerifiedLayaTrainer`로 `adapter.py` `train` 자식을 띄운다. `training_cursor.py` `UpdateCursor`가 optimizer 경계마다 해시 고정 커서와 완료 영수증을 기록한다.
8. **[프로젝트 후보 순차 평가]** 프로젝트 후보는 `shared_run.py` `run_training_pending` → `automatic_staging.py` `evaluate_pending`으로 후속 gold 사례를 평가한다. 순차 평가 사례와 분할 규칙은 `prequential.py`가 제공한다.
9. **[자동 적용·포인터 전환·활성화]** `shared.py` `_profile_apply`는 `autoApply`가 허용된 경우에만 `candidate_apply.py` `apply_candidate`를 호출한다. 서비스에서 후보 로드(`prepare`)를 확인하고 `active-checkpoint.json` 포인터를 바꾼 뒤, 별도 단계로 서비스 `activate`를 완료한다. 전역 Selector의 적용은 `global_selector_locks.py` `locked_contributor_commit` 아래 `global_selector_apply.py` `apply_candidate`의 별도 경로를 따른다.

## 3. "X를 바꾸고 싶다, 어디를 보면 되는가"

| 바꾸고 싶은 것 | 먼저 볼 파일과 함수 |
| --- | --- |
| 훅 이벤트 매핑·호스트 timeout | `hooks/hooks.json`, `hooks/hooks-codex.json`, `hooks/run-hook`, `hermes_adapter/plugin.py` `register`, `hermes_adapter/core_bridge.py` |
| 훅 route 분류·미온보딩 안내·실패 종료 코드 | `memvane/host/route_input.py` `select_hook_payload`, `memvane/journal/route_selection.py` `select_route`, `memvane/host/onboarding_notice.py` |
| 훅 전체 시간 예산·`queryTimeout` | `memvane/kernel/hook_budget.py` `arm`, `memvane/settings/types.py` `DEFAULT_CONFIG`, `memvane/learning/context_learning/selection_read.py` `select_published` |
| 프롬프트 recall 검색·RRF 융합·원문 검증 | `memvane/recall/selected_recall.py` `serve_schema3_recall`, `memvane/recall/reader_dispatch.py` `_query_persisted_schema3`, `memvane/recall/verified_rows.py` `filter_current_sources` |
| L3 프롬프트 검색 필요 게이트 규칙 | `memvane/recall/domain/search_need.py` `decide` |
| 편집 시 recall(PostToolUse `posttool`) 필터·예산 | `memvane/host/edit_recall.py` `serve`, `choose_cards`, `memvane/host/session_cards.py` |
| `skipPaths` 패턴 해석·제외 원문 정책 | `memvane/settings/skip_patterns.py` `policy`, `matches`, `memvane/settings/source_exclusion.py`, `memvane/settings/source_text.py` `is_source_text` |
| 프로젝트 온보딩·활성화·초기 빌드 복구 | `memvane/app/setup_entry.py` `main`, `memvane/install/application/onboarding_workflow.py` `prepare_fresh_wiki_origin`, `onboarding_activation.py` `select_origin` |
| 색인 전체 스캔·schema3 view 게시·worktree view | `memvane/sync/product_sync_worker.py` `run`, `_publish_schema3`, `_publish_changed_view`, `memvane/store/view/view_store.py` `ViewStore` |
| 벡터 캐시 arena 형식·Compaction·SIMD 스캔 | `memvane/vectorcache/arena.py`, `writer.py`, `scan.py`, `memvane/sync/vector_cache.py` |
| 임베딩 런타임 프로비저닝·재봉인·Node 워커 | `memvane/provider/embed_runtime.py`, `memvane/provider/adapters/reattest.py`, `local_embed_service.py` `start_owned_embed_service`, `laya_local_embed_worker.mjs` |
| 위키 원문 변경 감지·grant·백필·외부 편집 라우팅 | `memvane/wiki/intake/wiki_discovery.py`, `wiki_backfill.py`, `wiki_compile_enqueue.py` `enqueue_payload`, `external_edits.py` |
| 위키 추출 프롬프트·CLI 실행·모델 카탈로그 | `memvane/wiki/compile/job_extraction.py` `extract`, `memvane/wiki/engines/execution.py` `run_extractor`, `extractors/lib.py` `run_isolated_detailed`, `model_catalog.py`, `extractors/{claude,codex,hermes}_adapter.py` |
| 위키 카드 쓰기 규칙·frontmatter·신뢰 판정·예산 | `memvane/wiki/compile/wiki_compile.py` `_compile_locked`, `memvane/wiki/card/trust.py`, `frontmatter_render.py`, `memvane/learning/wiki_card_budget.py` |
| 위키 자동 검수·재검수·SQLite 원장·원자적 교환 게시 | `memvane/wiki/verify/wiki_verify_worker.py` `run`, `review_queue.py`, `memvane/wiki/pipeline/store.py` `PipelineStore`, `publish.py` `publish_card` |
| 위키 수명주기(갱신·원문 삭제 retire·lint)·중복 병합 | `memvane/wiki/lifecycle/wiki_lifecycle.py` `run`, `wiki_source_retire.py`, `wiki_lint.py`, `memvane/wiki/dedup/wiki_dedup_scan.py` `run`, `wiki_dedup_resolve.py` `resolve_entry` |
| 자원 admission·Wake 큐·재시도·상주 서비스 드레인 | `memvane/runtime/resource_coordination.py` `Coordinator`, `runtime_work.py` `drain`, `runtime_wake_policy.py`, `memvane/resident/resident_service.py` `Service` |
| 학습 Teacher·로컬 학습·평가·전역 Selector 승격·롤백 | `memvane/learning/context_learning/default_teacher.py`, `shared_train.py` `train_due`, `automatic_staging.py` `evaluate_pending`, `candidate_rollback.py` `restore`, `global_selector.py` `run_cycle` |
| 이벤트 로그 스키마·진단 trace·SLO 집계 | `memvane/diagnostics/event_log.py`, `diagnostic_trace.py`, `slo.py`, `skills/logs/scripts/logs.py` |
| 로컬 웹 대시보드 API·제어 액션·프론트엔드 | `memvane/ui/server.py` `Handler`, `action_handlers.py`, `wiki_actions.py`, `ui/src/` |

## 4. 헷갈리기 쉬운 이름

- **`memvane/learning/context_learning/resident.py` ≠ 상주 서비스**: 공유 상주 서비스는 `memvane/resident/resident_service.py`다. `context_learning/resident.py`의 90초 소켓 워커(`predict` → `_launch`)는 제품 호출자가 없는 레거시 경로다. 현재 추론 서비스는 `inference_service.py` `_ensure`로 공유 서비스를 확보하고 `resident_service.py`가 `serve_inference(..., hosted=True)`를 실행한다. `resident.py`에서는 wire·admission·footprint 도우미만 쓴다.
- **`memvane/wiki/pipeline/` ≠ 컴파일 실행 흐름**: `wiki/pipeline`은 `.memvane/compile/wiki-pipeline.sqlite3` SQLite 원장과 원자적 카드 교환 게시·복구 저장소(`PipelineStore`, `publish_card`)다. 실제 컴파일 흐름 오케스트레이션은 `memvane/wiki/compile/`(`selected_execution.py`, `wiki_compile_worker.py`, `wiki_compile.py`)에 있다.
- **`memvane/learning/context_learning/shared.py`**: 공유 정책·DB 스키마·CLI(`main`)를 담는다. 역할별로 쪼개진 `shared_cases.py`·`shared_queue.py`·`shared_train.py`·`shared_run.py`·`shared_dispatch.py`의 이름도 그대로 재노출한다. 순수 학습 규칙은 `shared_train_rules.py`에 따로 있다.
- **`claude_adapter.py`·`codex_adapter.py`가 두 곳에 존재**: `memvane/learning/context_learning/{claude,codex}_adapter.py`는 학습 Teacher CLI 호출·스트림 검사기다. `memvane/wiki/engines/extractors/{claude,codex}_adapter.py`는 위키 추출용 CLI 어댑터(`entry/run.py extractor-*`)다.
- **`publish`의 두 가지 뜻**: 위키 카드 게시는 `.memvane/wiki/` 파일 원자적 교환과 원장 정산(`memvane/wiki/pipeline/publish.py` `publish_card`, `review_queue.py` `publish_first_card`)이다. 색인 세대 게시는 `memvane-db` schema3 view의 새 lexical/vector 세대 head 전환(`memvane/sync/product_sync_worker.py` `_publish_schema3`, `memvane/store/view/view_store.py`)이다.
- **`wiki_compile.py` vs `wiki_compile_worker.py` vs `wiki_extract.py`**: `wiki_compile_worker.py`가 큐를 소비하는 배치 오케스트레이터다. `wiki_compile.py`는 후보 1건을 검사·기록하는 자식 CLI이고, `wiki_extract.py`는 수동 compact 요약 JSON을 후보로 바꾸는 브리지다.
- **`learning.py` ≠ 학습 트레이너·추론기**: `memvane/learning/context_learning/learning.py`는 MemVane view 기준 `ready`·`capture_recall` 브리지다. 학습 진입점은 `shared_train.py`·`automatic_staging.py`·`local_cycle.py`이고, 라이브 추론 점수 계산은 `inference_service.py` → `inference_score.py`에서 `adapter.py`로 이어진다.
- **코드의 `retire` = 화면·문서의 카드 삭제**: `wiki_source_retire.py` 등 코드의 `retire`는 원문이 사라진 기계 생성 카드를 `retired-wiki/`에 보관하고 `.memvane/wiki/`에서 지우는 동작이다.
- **`QMD_*` 환경변수·`laya-*` wake 이름**: 호환을 위해 코드와 계약에 남은 내부 식별자다. 외부 `qmd` 도구를 쓰지 않으며, `laya-sync`·`laya-compile`은 현재 MemVane의 색인·위키 wake 종류 이름이다.

## 5. `memvane/learning/context_learning/` 모듈 분류

평탄한 폴더의 모든 Python 파일을 목적별로 묶었다(같은 디렉터리의 `locks/`는 macOS arm64 잠금 파일 폴더다).

- **패키지·캡처·저장소·마이그레이션**: `__init__.py`, `contracts.py`, `store.py`, `learning_db.py`, `safe_source.py`, `compact_input.py`, `corpus.py`, `learning.py`, `seam.py`, `invariants.py`, `case_rotation.py`, `prompt_retirement.py`, `edit_git_migration.py`
- **실시간 선택·추론 서비스**: `selection_port.py`, `selection_read.py`, `live_select.py`, `pairing.py`, `edit_segments.py`, `inference_client.py`, `inference_service.py`, `inference_score.py`, `inference_identity.py`, `inference_timing.py`, `idle_release.py`, `warm_lifecycle.py`, `adapter_binding.py`, `resident.py`(도우미·레거시 워커)
- **공유 큐·워커 디스패치·상태 기계**: `shared.py`, `shared_cases.py`, `shared_queue.py`, `shared_run.py`, `shared_train.py`, `shared_train_rules.py`, `shared_dispatch.py`, `project_worker.py`, `worker_retry.py`, `learning_queue.py`, `evaluation_queue.py`, `learning_retry.py`, `jobs.py`, `schedule.py`, `state_model.py`
- **Teacher·정답(Gold) 생성·격리**: `teacher.py`, `default_teacher.py`, `general_teacher.py`, `general_gold_ledger.py`, `teacher_hosts.py`, `teacher_isolation.py`, `teacher_consent.py`, `teacher_budget.py`, `teacher_model_tiers.py`, `teacher_state.py`, `teacher_stream.py`, `transport.py`, `egress_guard.py`, `capabilities.py`, `claude_adapter.py`, `codex_adapter.py`
- **코호트·오프라인 데이터셋·검토 라벨·순차 평가**: `automatic_cohort.py`, `general_cohort.py`, `prequential.py`, `offline.py`, `dataset.py`, `raw.py`, `selection_gold.py`(로컬 검토자 선택 라벨 증명), `selection_queue.py`, `cycle_policy.py`, `pool.py`(shadow 후보 풀 확장 정책, 현재 제품 호출부 없음)
- **로컬 학습·스테이징·후보 적용·롤백**: `adapter.py`, `local_cycle.py`, `automatic_staging.py`, `training_cursor.py`, `training_source.py`, `training_watch.py`, `trainer_footprint.py`, `candidate_apply.py`, `candidate_close.py`, `candidate_rollback.py`, `manual_selection.py`
- **전역 Selector(계정 단위)**: `global_selector.py`, `global_selector_apply.py`, `global_selector_diagnostics.py`, `global_selector_hint.py`, `global_selector_locks.py`, `global_selector_read.py`, `global_selector_recovery.py`, `global_selector_rules.py`, `global_selector_sweep.py`, `global_selector_wake.py`
- **프로필·실행 승인·런타임·자원 보정**: `learning_profile.py`, `project_scope.py`, `runtime_authorization.py`, `runtime_installer.py`, `runtime_setup.py`, `selector_heal.py`, `host_inventory.py`, `host_self.py`, `calibration.py`, `bounded_calibration.py`

## 6. 도메인 공통 용어집

- **`route`**: 프로젝트 `.memvane/` 기록으로 판정한 훅 진입 분류(`legacy`·`candidate`·`preview`·`worktree`·`blocked`). 선택된 route만 작업한다(`memvane/journal/route_selection.py`).
- **`selection`**: 두 문맥으로 쓰인다. (1) 설치 journal이 활성으로 지정한 reader endpoint 선택(`memvane/journal/journal_reader.py`), (2) recall에서 Selector 모델이 후보 카드 중 최대 3장을 고르는 단계(`memvane/learning/context_learning/selection_read.py`).
- **`journal`**: 설치 상태 루트의 `journal.sqlite`(`memvane/journal/install_journal.py`). 온보딩·활성화·endpoint 교체와 reader 선택 이력을 원자적으로 보관한다.
- **`ledger`**: 영역별 영속 원장이다. 위키는 `.memvane/compile/wiki-pipeline.sqlite3`(`memvane/wiki/pipeline/store.py`)다. 학습은 teacher dispatch 원장(`general_gold_ledger.py`)과 전역 Selector 일정 원장(`global_selector_wake.py`)이다.
- **`generation`**: (1) 색인 세대 — `memvane-db` schema3 view의 불변 스냅샷(`gen_id`). (2) 위키 카드 세대 — `wiki-pipeline.sqlite3`의 `card_generations` 이미지 이력.
- **`view`**: 체크아웃(main 또는 연결 worktree)별 위키 카드 집합과 게시 head(`memvane/store/view/view_store.py`). 연결 worktree는 자기 view만 읽으며 main으로 폴백하지 않는다.
- **`endpoint`**: journal이 발급·증명한 읽기 대상(`VerifiedEndpoint`, `memvane/journal/journal_reader.py`). recall은 선택된 reader endpoint의 schema3 view를 pin해 읽는다.
- **`grant`**: (1) 위키 discovery 권한 — SessionStart·성공한 Bash 후 provisional로 기록했다가 훅 통과 후 활성화하는 1회성 ID(`memvane/wiki/intake/wiki_discovery.py`). (2) 학습 실행 승인(`memvane/learning/context_learning/runtime_authorization.py`).
- **`attestation`**: 설치된 플러그인 코드·임베딩 런타임·모델·학습 어댑터의 SHA-256과 신원 증명(`memvane/provider/adapters/reattest.py`, `memvane/learning/context_learning/inference_identity.py`).
- **`receipt`**: 중단 후 재진입 시 유료 호출·학습·정리를 중복 실행하지 않기 위한 해시 고정 완료 영수증이다(원문 추출 `memvane/wiki/pipeline/source_results.py`, 학습 커서 `training_cursor.py`, 설치 정리 `memvane/install/project_cleanup_evidence.py`).
- **`cohort`**: 학습·검증 노출 분리를 위해 묶은 사례·문서 집합(`automatic_cohort.py`, `general_cohort.py`)이다. 위키에서는 초기 백필 시 고정한 기존 원문 집합(`memvane/wiki/intake/wiki_backfill.py`)을 가리킨다.
- **`gold`**: 정답 선택 라벨이다. 자동 경로는 Teacher CLI가 편집 사례의 후보 카드만 보고 생성한다(`default_teacher.py`, `general_gold_ledger.py`). 오프라인 검토 경로는 로컬 검토자가 0~3장을 증명한다(`selection_gold.py`).
- **`wake`**: 훅이 무거운 작업을 직접 실행하지 않고 `runtime-work` SQLite 큐에 넣는 영속 작업 요청(`laya-sync`, `laya-compile`, `learning`, `global-selector`, `auto`).
