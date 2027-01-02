# MemVane 코드 지도

저장소를 처음 보는 개발자가 프로세스 경계, 주요 실행 흐름, 작업별 파일 위치, 혼동하기 쉬운 이름과 도메인 용어를 바로 찾도록 정리한 안내다. 세부 설계는 [상위 아키텍처](architecture.md)와 [기능별 흐름도](architecture/flows/README.md)를 본다.

## 1. 프로세스 지도

호스트 훅과 백그라운드 작업은 `entry/run.py`(`main`)의 명령 표를 통해 서로 다른 OS 프로세스로 나뉜다.

| 프로세스 | 누가 무엇으로 띄우는가 | 수명·시간 한도 | 보유 락 | 코드 시작점 |
| --- | --- | --- | --- | --- |
| 훅 분류기 (`hook-classify`·`classify`) | `hooks/run-hook`이 sandbox·headless 가드를 통과한 이벤트마다 실행한다. Hermes는 `hermes_adapter/core_bridge.py` `_laya_route_state`가 실행한다. | 단발 종료(호스트 훅 timeout 안). Hermes는 `recall` 3초, 그 외 2초로 제한한다. | 없음(읽기 전용) | `memvane/host/route_input.py` `main` |
| 훅 응답기 (`hook-serve`) | `hooks/run-hook`이 선택된 route일 때 `exec` 교체한다. Hermes는 이 프로세스를 띄우지 않고 `hermes_adapter/core_bridge.py`가 `serve_selected`를 인프로세스로 호출한다. | `hook_budget.arm(watchdog=False)` 기본 18초(`QMD_HOOK_TOTAL_SECONDS` 2~20초). 호스트 timeout은 `gate` 3초, `recall`·`posttool` 22초, 그 외 5초. | 세션 파일 비차단 `flock`, `events.lock` 공유 `flock` | `memvane/host/host_response.py` `main` |
| Wake 워커 (`runtime-work worker`) | `runtime_work.wake`(훅·CLI·타이머·모니터)가 기동한다. | 실행 가능한 wake를 처리한 뒤 종료한다. 번들 인계(`handoff`)는 `HANDOFF_SECONDS`(180초) 대기한다. | `runtime-worker.lock`(인계 시 `runtime-worker-handoff.lock`) | `memvane/app/entry_commands.py` `runtime_work` → `memvane/runtime/runtime_work.py` `main` |
| Wake 타이머 (`runtime-work timer`) | `runtime_work._arm_timer`가 지연 wake·전역 Selector 대기 시 기동한다. | 최대 `TIMER_MAX_SECONDS`(3,600초) 실행한다. 만료(`expired`)·번들 변경 등 재무장 조건이 남을 때만 후속 타이머를 띄운다. | `runtime-wake-timer.lock` | `memvane/runtime/runtime_work.py` `timer` → `memvane/runtime/runtime_wake_timer.py` `timer` |
| Wake 실행 자식 (`wake laya-sync`·`laya-compile`) | `runtime_dispatch.run`이 새 세션·파이프 감시로 기동한다. | 작업 1회 후 종료한다. 바깥 `_run_target`에 `SYNC_SECONDS`·`COMPILE_SECONDS`(각 86,400초) 상한이 있다. | `laya-sync`: 설치 `sync.lock`·`owner.lock`. `laya-compile`: 남은 일이 있는지 확인할 때 `.compile-run.lock`을 잠깐 잡는다. | `memvane/app/wake_entry.py` `main` → `memvane/sync/product_sync_worker.py` `run` / `memvane/wiki/compile/selected_execution.py` `run` |
| 위키 컴파일 워커 (`wiki-compile-worker`) | `selected_execution._run`이 선행 처리에서 끝나지 않은 회차에 `subprocess.run`으로 기동한다. | 배치 1회 후 종료한다. 자체 timeout은 없고 바깥 `laya-compile`의 86,400초 상한에 속한다. | 프로젝트 `.compile-run.lock`(배치 동안 유지) | `memvane/wiki/compile/wiki_compile_worker.py` `main` → `_main` → `_main_locked` |
| 위키 추출 어댑터·호스트 CLI (`extractor-*`) | 워커·검수기·중복 판정기가 `execution.run_extractor`(cwd=프로젝트 루트)로 기동한다. 기본 어댑터는 `lib.run_isolated_detailed`로 호스트 CLI를 다시 띄운다. | 단발 종료(추출기 `timeout` 설정값). 사용자 정의 `argv` 직접 호출은 기본 어댑터를 거치지 않는 별도 경로다. | `provider.lock` admission. 기본 어댑터는 임시 디렉터리와 `QMD_SANDBOX=1`을 호스트 CLI에 적용한다. | `memvane/wiki/engines/execution.py` `run_extractor` → `memvane/wiki/engines/extractors/lib.py` `run_isolated_detailed` |
| 위키 카드 작성기 (`wiki-compile`) | `wiki_compile_worker.py` `compile_candidate`가 후보 건당 기동한다. | 단발 종료. 자체 subprocess timeout이 없다. | 프로젝트 `.card-write.lock` | `memvane/wiki/compile/wiki_compile.py` `main` → `_compile_locked` |
| 상주 서비스 (`resident-service`) | `resident_service.ensure_service`(recall·sync·학습·setup)가 기동한다. | 번들이 교체되거나 제거되면 진행 중인 작업을 정리하고 종료한다(`DRAIN_BUDGET_SECONDS` 한도). Selector 모델은 900초(`IDLE_RELEASE_SECONDS`) 동안 요청이 없으면 메모리에서 내린다. | `service.lock`, `successor.lock`, `service-lease.lock`, `<socket>.resident.lock` | `memvane/app/entry_commands.py` `resident_service` → `memvane/resident/resident_service.py` `main` |
| 임베딩 워커 (`laya_local_embed_worker.mjs`) | 상주 서비스가 `start_owned_embed_service`로 Node `--serve`를 기동한다. | 상주한다. 미바인딩 유휴 `RECLAIM_SECONDS`(60초) 뒤 회수하며, 응답 한도는 query 15초·document 320초다. | `<socket>.lock` | `memvane/provider/adapters/local_embed_service.py` `start_owned_embed_service` → `memvane/provider/adapters/laya_local_embed_worker.mjs` |
| 런타임 모니터 (`runtime-monitor`) | 상주 서비스 내 추론 스레드(`inference_service._serve`)의 `Supervisor.tick`이 부모 파이프와 묶어 기동한다. | 부모 파이프 종료·설치 제거·번들 변경 시 종료한다. 대기 5초·유휴 30초 주기로 확인한다. | `runtime-monitor.lock` | `memvane/runtime/runtime_monitor.py` `main` |
| 학습 캡처 감독·워커 (`learning-capture` → `learning-capture-worker`) | `capture_dispatch.dispatch`가 편집 recall 출력 flush 뒤 CPU 공유 lease를 얻으면 감독을 detached 기동한다. 감독이 워커를 실행한다. | 감독이 `CAPTURE_SECONDS`(45초) 대기한다. 초과 시 SIGTERM·SIGKILL 각 `STOP_SECONDS`(5초)로 회수한다. | CPU 공유 lease fd 상속 | `memvane/app/capture_entry.py` `learning_capture`, `learning_capture_worker` |
| 학습 공유 워커·트레이너 (`learning-shared`, `adapter.py`) | `shared_dispatch.learning_worker_step`이 `run-owned-worker` 또는 `run-owned-training`을 기동한다. 학습 시 `LocalTrainer`가 `adapter.py` 자식을 띄운다. | pass·배치 1회 후 종료한다. 자원 압박 시 커서 경계에서 양보한다. | `full-worker.lock`, `shared-worker.lock`, `project-worker.lock`, 전역 `trainer.lock`·`compute.lock`·`provider.lock` | `memvane/app/entry_commands.py` `learning_shared` → `memvane/learning/context_learning/shared.py` `main` |
| 기본 Teacher CLI 자식 (`claude`·`codex`) | `default_teacher._call`이 `teacher_hosts.invoke`로 격리된 호스트 CLI를 건당 기동한다. | 단발 종료. 동의 `timeoutSeconds`와 워커 `safetySeconds` 중 작은 값을 전달한다. | `provider_popen` admission, 격리 임시 디렉터리 | `memvane/learning/context_learning/default_teacher.py` `_call` → `memvane/learning/context_learning/teacher_hosts.py` `invoke` |
| 합성 보정 실행기 (`calibrate_synthetic`, 개발 전용) | 개발자가 `model-test` 가드 아래에서 명시적으로 실행한다. `LocalTrainer`가 `adapter.py predict`를 띄운다. | 단발 종료. 자체 한도는 300초(`max_seconds=300`)다. | 개발 가드 `model-test` 체크포인트 검증 | `memvane/learning/project_learning_setup.py` `calibrate_synthetic` |
| Selector 유지보수 (`selector-maintenance`) | `selector_maintenance.request`(SessionStart·온보딩·sync·전역 스윕·수동 선택·롤백) 또는 `learning` wake의 `due_selector_maintenance`가 기동한다. | `MAINTENANCE_SECONDS`(1,800초 `ITIMER_REAL`) 한도 단발 종료. | `learning-prepare.lock`, `selector-warm.lock`, `learning-profile.lock` | `memvane/app/entry_commands.py` `selector_maintenance` → `memvane/learning/selector_maintenance.py` `run` |
| 대시보드 열기 CLI (`ui open`) | SessionStart opt-in 시 `host_response._maybe_auto_open_ui`가 detached 기동한다(`memvane:ui` 스킬도 실행). | 서버를 확보하고, 조건에 따라 브라우저를 열거나 열린 화면에 알린 뒤 종료한다. | `memvane/ui/lifecycle.py` `ensure_server` 호출 시 `server.lock` | `memvane/ui/cli.py` `main` → `open_dashboard` |
| 로컬 웹 대시보드 서버 (`ui serve`) | `memvane/ui/lifecycle.py` `ensure_server`가 detached 기동한다(수동 포그라운드 실행 가능). | 유휴 `idleShutdownMinutes`(기본 30분) 뒤 자동 종료한다. | `server.lock`(시작·교체 조율), `preferences.lock`, `comments.lock` | `memvane/ui/cli.py` `main` → `memvane/ui/server.py` `serve` |
| 설치·온보딩 CLI (`setup`) | `entry/setup.py` 또는 `entry/run.py setup`을 스킬·사용자가 수동 실행한다. | 단발 종료. | `laya-install.lock`, `.install-update.lock` | `memvane/app/setup_entry.py` `main` |

## 2. 핵심 실행 흐름 3가지

Claude·Codex의 command hook을 기준으로, 흐름마다 어느 프로세스가 어느 파일로 넘어가는지 적는다. 분기 조건과 실패 동작은 각 절에 링크한 흐름 문서와 도메인 README를 본다. Hermes는 `hermes_adapter/core_bridge.py`에서 같은 도메인 코드로 들어온다.

### 2-1. 프롬프트 입력 → 위키 카드 주입

자세한 흐름: [위키 색인과 검색](architecture/flows/03-wiki-index-search.md), [recall](../memvane/recall/README.md)

| 단계 | 프로세스 | 볼 코드 |
| --- | --- | --- |
| route 분류 | `hook-classify` | `hooks/run-hook` → `memvane/host/route_input.py` `main` → `memvane/journal/route_selection.py` `select_route` |
| 훅 deadline 시작, recall 진입 | `hook-serve` | `memvane/host/host_response.py` `main` → `_serve_selected_recall` → `memvane/recall/selected_recall.py` `serve_endpoint_recall` |
| 어휘 검색, 검색 게이트 | `hook-serve` | `memvane/recall/reader_dispatch.py` `_query_persisted_schema3`, `memvane/recall/domain/search_need.py` `decide` |
| 질의 임베딩 | `hook-serve` → 상주 서비스 → 임베딩 워커 | `memvane/recall/reader_dispatch.py` `approved_query_vector`, `memvane/resident/resident_service.py` |
| semantic 검색, 순위 결합 | `hook-serve` | `memvane/recall/reader_dispatch.py` `_query_persisted_schema3` → `_fused_sources` |
| 최종 카드 선택 | `hook-serve` → 상주 서비스의 추론 스레드 | `memvane/recall/verified_rows.py` `_select_verified_cards` → `memvane/learning/context_learning/live_select.py` `choose` → `inference_service.py` `predict` |
| 원문 최신성 확인 | `hook-serve` | `memvane/recall/verified_rows.py` `filter_current_sources` |
| 응답 작성, 이벤트 기록 | `hook-serve` | `memvane/host/host_response.py` `render_context`·`host_payload`·`_event_scope` |

### 2-2. 원문 수정 → 위키 카드 게시·색인 반영

자세한 흐름: [원문에서 위키까지](architecture/flows/02-source-to-wiki.md), [위키 컴파일](../memvane/wiki/compile/README.md), [검수](../memvane/wiki/verify/README.md)

편집 뒤에는 `compile` 훅과 `index` 훅이 따로 실행된다. 훅은 할 일을 기록하고 wake만 요청하며, 카드 생성과 색인은 Wake 워커가 띄운 자식이 한다.

| 단계 | 프로세스 | 볼 코드 |
| --- | --- | --- |
| 편집 기록(`compile` 훅) | `hook-serve` | `memvane/host/host_response.py` `_record_edit_compile` → `memvane/wiki/intake/wiki_compile_enqueue.py` `enqueue_payload` |
| 색인 요청(`index` 훅) | `hook-serve` | `memvane/host/host_response.py` `_request_selected_sync`. 프로젝트 밖 파일은 `memvane/wiki/intake/external_edits.py` `notify` |
| 컴파일 회차 시작, 선행 처리 | `wake laya-compile` | `memvane/wiki/compile/selected_execution.py` `run` → `_pre_worker_lifecycle` |
| 큐 소비, 작업별 처리 | `wiki-compile-worker` | `memvane/wiki/compile/wiki_compile_worker.py` `_main_locked` → `process_job` |
| 후보 카드 추출(유료 호출) | `wiki-compile-worker` → `extractor-*` → 호스트 CLI | `memvane/wiki/engines/execution.py` `call_paid`·`run_extractor`, `memvane/wiki/engines/extractors/lib.py` |
| 후보 검사, 새 카드 게시 또는 교체본 등록 | `wiki-compile` | `memvane/wiki/compile/wiki_compile.py` `_compile_locked`·`_enqueue_replace_update`, `memvane/wiki/verify/review_queue.py` `publish_first_card` |
| 원문 대조 검수, 통과본 게시 | `wiki-compile-worker`(검수 호출은 `extractor-*` → 호스트 CLI) | `memvane/wiki/verify/wiki_verify_worker.py` `run` → `_publish_pass` → `memvane/wiki/pipeline/publish.py` `publish_card` |
| 색인 세대 게시 | `wake laya-sync` | `memvane/sync/product_sync_worker.py` `run` → `_publish_changed_view`, `memvane/store/view/view_store.py` |

새 카드는 작성기가 바로 게시할 수 있지만, 이미 게시된 카드의 일반 갱신은 검수를 통과한 뒤에 바뀐다.

### 2-3. 학습 사례 수집 → 활성 Selector 승격

자세한 흐름: [학습](architecture/flows/04-learning.md), [학습 도메인](../memvane/learning/README.md)

아래 단계는 한 번에 이어서 실행되지 않는다. 사례를 저장한 뒤에는 학습·평가·적용이 저장된 상태를 이어받으므로, 한 회차가 평가나 적용부터 시작할 수 있다.

| 단계 | 프로세스 | 볼 코드 |
| --- | --- | --- |
| 편집 recall, 캡처 시작 | `hook-serve` | `memvane/host/edit_recall.py` `serve`, `memvane/host/capture_dispatch.py` `dispatch` |
| 사례 검증·저장, 공유 큐 등록 | `learning-capture-worker` | `memvane/learning/context_learning/learning.py` `capture_recall` → `seam.py` `observe_published`·`_store`. 연결 worktree의 pool이 main head와 다르면 `memvane/host/main_view_recall.py`가 main view를 다시 검색한다 |
| 학습 회차 조율 | Wake 워커 → `learning-shared` | `memvane/learning/context_learning/shared_dispatch.py` `learning_worker_step`, `shared.py` `main`, `project_worker.py` `run`. 자원 관측은 `memvane/runtime/api.py`의 `resource_report` |
| 정답(`gold`) 생성 | `learning-shared` → Teacher CLI | `memvane/learning/context_learning/default_teacher.py` `_call` → `teacher_hosts.py` `invoke` |
| 프로젝트 재개·평가·학습 판단 | `learning-shared` | `memvane/learning/context_learning/shared_run.py` `run_training_pending`, `automatic_staging.py` `evaluate_pending`, `shared_train.py` `train_due` |
| 전역 학습 판단 | Wake 워커 | `memvane/learning/context_learning/global_selector.py` `run_wake` |
| 모델 학습 | 프로젝트는 `learning-shared`, 전역은 Wake 워커 → `adapter.py train` 자식 | `memvane/learning/context_learning/local_cycle.py` `VerifiedLayaTrainer` → `adapter.py` `train` |
| 프로젝트 Selector 적용 | `learning-shared` | `memvane/learning/context_learning/shared_run.py` `_profile_apply` → `candidate_apply.py` `apply_candidate` |
| 전역 Selector 적용 | Wake 워커 | `memvane/learning/context_learning/global_selector_apply.py` `apply_candidate` |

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

- **Selector 추론 서비스**: `inference_service.py`의 `_ensure`가 공유 상주 서비스를 확보하고, `memvane/resident/resident_service.py`가 `serve_inference(..., hosted=True)`를 실행한다. `context_learning/resident.py`는 소켓 메시지, 추론 입장, 메모리 사용량 기록에 필요한 공용 함수를 제공한다. 학습 상태 디렉터리 검사와 잠금은 `memvane/kernel/atomic_rename.py`에 있다.
- **`memvane/wiki/pipeline/` ≠ 컴파일 실행 흐름**: `wiki/pipeline`은 `.memvane/compile/wiki-pipeline.sqlite3` SQLite 원장과 원자적 카드 교환 게시·복구 저장소(`PipelineStore`, `publish_card`)다. 실제 컴파일 흐름 오케스트레이션은 `memvane/wiki/compile/`(`selected_execution.py`, `wiki_compile_worker.py`, `wiki_compile.py`)에 있다.
- **`memvane/learning/context_learning/shared.py`**: CLI(`main`)와 lease를 상속한 워커 자식의 진입점을 담는다. 호출부는 역할별 정의 모듈을 참조한다. `shared_root.py`는 루트 검증·정책·동의·DB 스키마를 맡고, 입력·재개·학습 주기와 후보 회귀 판정은 `shared_train_rules.py`에 있다.
- **`claude_adapter.py`·`codex_adapter.py`가 두 곳에 존재**: `memvane/learning/context_learning/{claude,codex}_adapter.py`는 학습 Teacher CLI 호출·스트림 검사기다. `memvane/wiki/engines/extractors/{claude,codex}_adapter.py`는 위키 추출용 CLI 어댑터(`entry/run.py extractor-*`)다.
- **`publish`의 두 가지 뜻**: 위키 카드 게시는 `.memvane/wiki/` 파일 원자적 교환과 원장 정산(`memvane/wiki/pipeline/publish.py` `publish_card`, `review_queue.py` `publish_first_card`)이다. 색인 세대 게시는 `memvane-db` schema3 view의 새 lexical/vector 세대 head 전환(`memvane/sync/product_sync_worker.py` `_publish_schema3`, `memvane/store/view/view_store.py`)이다.
- **`wiki_compile.py` vs `wiki_compile_worker.py` vs `wiki_extract.py`**: `wiki_compile_worker.py`가 큐를 소비하는 배치 오케스트레이터다. `wiki_compile.py`는 후보 1건을 검사·기록하는 자식 CLI이고, `wiki_extract.py`는 수동 compact 요약 JSON을 후보로 바꾸는 브리지다.
- **`learning.py` ≠ 학습 트레이너·추론기**: `memvane/learning/context_learning/learning.py`는 MemVane view 기준 `ready`·`capture_recall` 브리지다. 학습 진입점은 `shared_train.py`·`automatic_staging.py`·`local_cycle.py`이고, 라이브 추론 점수 계산은 `inference_service.py` → `inference_score.py`에서 `adapter.py`로 이어진다.
- **코드의 `retire` = 화면·문서의 카드 삭제**: `wiki_source_retire.py` 등 코드의 `retire`는 원문이 사라진 기계 생성 카드를 `retired-wiki/`에 보관하고 `.memvane/wiki/`에서 지우는 동작이다.
- **`QMD_*` 환경변수·`laya-*` wake 이름**: 호환을 위해 코드와 계약에 남은 내부 식별자다. 외부 `qmd` 도구를 쓰지 않으며, `laya-sync`·`laya-compile`은 현재 MemVane의 색인·위키 wake 종류 이름이다.

## 5. `memvane/learning/context_learning/` 모듈 분류

평탄한 폴더의 모든 Python 파일을 목적별로 묶었다(같은 디렉터리의 `locks/`는 macOS arm64 잠금 파일 폴더다).

- **패키지·캡처·저장소·마이그레이션**: `__init__.py`, `contracts.py`, `store.py`, `learning_db.py`, `safe_source.py`, `compact_input.py`, `corpus.py`, `learning.py`, `seam.py`, `invariants.py`, `case_rotation.py`, `prompt_retirement.py`, `edit_git_migration.py`
- **실시간 선택·추론 서비스**: `selection_port.py`, `selection_read.py`, `live_select.py`, `pairing.py`, `inference_client.py`, `inference_service.py`, `inference_score.py`, `inference_identity.py`, `inference_timing.py`, `idle_release.py`, `warm_lifecycle.py`, `adapter_binding.py`, `resident.py`(추론 서비스 공용 도우미)
- **공유 큐·채점·학습**: `shared_queue.py`(capture·상태·예측), `shared_cases.py`(사례·출처·채점), `shared_train.py`와 `shared_train_rules.py`(학습 실행과 판정), `shared_root.py`(루트와 DB)
- **공유 워커·상태 기계**: `shared.py`(CLI와 자식 진입점), `shared_run.py`(pass와 적용 연결), `shared_dispatch.py`(요청·시작·정산), `project_worker.py`, `worker_retry.py`, `learning_queue.py`, `evaluation_queue.py`, `jobs.py`, `schedule.py`, `state_model.py`
- **Teacher·정답(Gold) 생성·격리**: `teacher.py`, `default_teacher.py`, `general_teacher.py`, `general_gold_ledger.py`, `teacher_hosts.py`, `teacher_isolation.py`, `teacher_consent.py`, `teacher_budget.py`, `teacher_model_tiers.py`, `teacher_state.py`, `teacher_stream.py`, `transport.py`, `egress_guard.py`, `claude_adapter.py`, `codex_adapter.py`
- **코호트·오프라인 데이터셋·검토 라벨·순차 평가**: `automatic_cohort.py`, `general_cohort.py`, `prequential.py`, `offline.py`, `dataset.py`, `raw.py`, `selection_gold.py`(로컬 검토자 선택 라벨 증명), `selection_queue.py`, `cycle_policy.py`
- **로컬 학습·스테이징·후보 적용·롤백**: `adapter.py`, `bundle_adapter.py`(실행 중인 번들의 어댑터 경로와 `running_adapter`), `edit_segments.py`(`adapter.py segment`의 토큰 창 분할 도우미), `local_cycle.py`, `automatic_staging.py`, `training_cursor.py`, `training_source.py`, `training_watch.py`, `trainer_footprint.py`, `candidate_apply.py`, `candidate_close.py`, `candidate_rollback.py`, `manual_selection.py`
- **전역 Selector(계정 단위)**: `global_selector.py`, `global_selector_apply.py`, `global_selector_diagnostics.py`, `global_selector_handoff.py`, `global_selector_hint.py`, `global_selector_locks.py`, `global_selector_read.py`, `global_selector_recovery.py`, `global_selector_rules.py`, `global_selector_sweep.py`, `global_selector_wake.py`
- **프로필·실행 승인·런타임**: `learning_profile.py`, `project_scope.py`, `runtime_authorization.py`, `runtime_installer.py`, `runtime_setup.py`, `selector_heal.py`, `host_inventory.py`, `host_self.py`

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
