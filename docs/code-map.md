# MemVane 코드 지도

저장소를 처음 보는 개발자가 프로세스 경계, 주요 실행 흐름, 작업별 파일 위치, 혼동하기 쉬운 이름과 도메인 용어를 바로 찾도록 정리한 안내다. 세부 설계는 [상위 아키텍처](architecture.md)와 [기능별 흐름도](architecture/flows/README.md)를 본다.

## 1. 프로세스 지도

호스트 훅과 백그라운드 작업은 `entry/run.py`(`main`)의 명령 표를 통해 서로 다른 OS 프로세스로 나뉜다.

| 프로세스 | 누가 무엇으로 띄우는가 | 수명·시간 한도 | 보유 락 | 코드 시작점 |
| --- | --- | --- | --- | --- |
| 훅 분류기 (`hook-classify`) | `hooks/run-hook`이 모든 훅 이벤트마다 실행 | 단발 종료(호스트 훅 timeout 안) | 없음(읽기 전용) | `memvane/host/route_input.py` `main` |
| 훅 응답기 (`hook-serve`) | `hooks/run-hook`이 선택된 route일 때 `exec` 교체(Hermes는 `hermes_adapter/plugin.py` `register`에서 인프로세스 호출) | `hook_budget.arm` 기본 18초(`QMD_HOOK_TOTAL_SECONDS` 2~20초); 호스트 timeout `gate` 3초, `recall`·`posttool` 22초, 그 외 5초 | 편집 recall 세션 파일 비차단 `flock`, `events.lock` 공유 `flock` | `memvane/host/host_response.py` `main` |
| Wake 워커 (`runtime-work worker`) | `runtime_work.wake`(훅·CLI·타이머·모니터) | 큐가 빌 때까지 실행 후 종료(번들 인계 `handoff`는 `HANDOFF_SECONDS` 180초 대기) | `runtime-worker.lock`(인계 시 `runtime-worker-handoff.lock`) | `memvane/app/entry_commands.py` `runtime_work` → `memvane/runtime/runtime_work.py` `main` |
| Wake 타이머 (`runtime-work timer`) | `runtime_work._arm_timer`(지연 wake·전역 Selector 일정 대기) | 최대 `TIMER_MAX_SECONDS`(3600초) 뒤 후속 타이머 기동 후 종료 | `runtime-wake-timer.lock` | `memvane/runtime/runtime_work.py` `timer` → `memvane/runtime/runtime_wake_timer.py` `timer` |
| Wake 실행 자식 (`wake laya-sync`·`laya-compile`) | `runtime_dispatch.run`(Wake 워커가 새 세션·파이프 감시로 기동) | 작업 1회 후 종료(안전 상한 `SYNC_SECONDS`·`COMPILE_SECONDS` 각 86400초) | `laya-sync`: 설치 `sync.lock`·`owner.lock`, `laya-compile`: `.compile-run.lock` | `memvane/app/wake_entry.py` `main` → `memvane/sync/product_sync_worker.py` `run` / `memvane/wiki/compile/wiki_compile_worker.py` `main` |
| 위키 추출기·작성기 (`extractor-*`, `wiki-compile`) | `wiki_compile_worker.py`가 건당 `run_extractor`·`compile_candidate`로 기동 | 단발 종료(추출기 timeout 설정값) | 작성·검수·삭제·dedup은 프로젝트 `.card-write.lock` | `memvane/wiki/engines/execution.py` `run_extractor`, `memvane/wiki/compile/wiki_compile.py` `main` |
| 상주 서비스 (`resident-service`) | `resident_service.ensure_service`(recall·sync·학습·setup) | 상주(번들 교체·제거 시 `DRAIN_BUDGET_SECONDS` 내 drain 후 종료; 내부 스레드 `inference_service._serve`가 학습 추론 호스팅, 유휴 `IDLE_RELEASE_SECONDS` 900초 뒤 모델 메모리 해제) | `service.lock`, `successor.lock`, `service-lease.lock`, `<socket>.resident.lock` | `memvane/app/entry_commands.py` `resident_service` → `memvane/resident/resident_service.py` `main` |
| 임베딩 워커 (`laya_local_embed_worker.mjs`) | 상주 서비스가 `start_owned_embed_service`로 Node `--serve` 기동 | 상주(미바인딩 유휴 `RECLAIM_SECONDS` 60초 회수; query 15초, document 320초 응답 한도) | `<socket>.lock` | `memvane/provider/adapters/local_embed_service.py` `start_owned_embed_service` → `memvane/provider/adapters/laya_local_embed_worker.mjs` |
| 런타임 모니터 (`runtime-monitor`) | 상주 서비스의 `Supervisor.tick`이 부모 파이프와 묶어 기동 | 부모 파이프 종료 또는 번들 변경 시 종료(대기 5초, 유휴 30초 주기) | `runtime-monitor.lock` | `memvane/runtime/runtime_monitor.py` `main` |
| 학습 캡처 감독·워커 (`learning-capture` → `learning-capture-worker`) | `capture_dispatch.dispatch`(편집 recall 출력 flush 직후) | 감독이 `CAPTURE_SECONDS`(45초) + `STOP_SECONDS`(5초) 한도로 자식 회수 | CPU 공유 lease fd 상속 | `memvane/app/capture_entry.py` `learning_capture`, `learning_capture_worker` |
| 학습 공유 워커·트레이너 (`learning-shared`, `adapter.py`) | `shared_dispatch.learning_worker_step`(Wake 워커 `learning` 처리); 학습 시 `LocalTrainer`가 `adapter.py` 자식 기동 | pass·배치 1회 후 종료(자원 압박 시 커서 경계에서 양보) | `full-worker.lock`, `shared-worker.lock`, `project-worker.lock`, 전역 `trainer.lock`·`compute.lock`·`provider.lock` | `memvane/app/entry_commands.py` `learning_shared` → `memvane/learning/context_learning/shared.py` `main` |
| Selector 유지보수 (`selector-maintenance`) | `selector_maintenance.request`(SessionStart·learning wake) | `MAINTENANCE_SECONDS`(1800초 `ITIMER_REAL`) 한도 단발 종료 | `learning-profile.lock` 등 준비 락 | `memvane/app/entry_commands.py` `selector_maintenance` → `memvane/learning/selector_maintenance.py` `run` |
| 로컬 웹 대시보드 (`ui serve`) | `ui/lifecycle.ensure_server`(`memvane:ui` 스킬·SessionStart opt-in) | 유휴 `idleShutdownMinutes`(기본 30분) 뒤 자동 종료 | `server.lock`, `preferences.lock`, `comments.lock` | `memvane/ui/cli.py` `main` → `memvane/ui/server.py` `serve` |
| 설치·온보딩 CLI (`setup`) | `entry/setup.py` 또는 `entry/run.py setup`(스킬·사용자 수동 실행) | 단발 종료 | `laya-install.lock`, `.install-update.lock` | `memvane/app/setup_entry.py` `main` |

## 2. 핵심 실행 흐름 3가지

### 2-1. 프롬프트 입력 → 위키 카드 주입

1. **[프로세스: 호스트 → `hooks/run-hook` → `hook-classify`]** 호스트가 `hooks/run-hook recall <engine>`을 실행한다. `run-hook`은 sandbox 가드를 확인하고 stdin payload를 임시 파일에 저장한 뒤 `entry/run.py hook-classify`를 실행한다. `memvane/host/route_input.py` `main` → `select_hook_route` → `memvane/journal/route_selection.py` `select_route`가 프로젝트 route(`candidate`·`preview`·`worktree`·`legacy`·`blocked`)를 판정한다.
2. **[프로세스 교체: `exec` → `hook-serve`]** 선택된 route면 `run-hook`이 `exec`로 `entry/run.py hook-serve`를 실행한다. `memvane/host/host_response.py` `main` → `serve_selected` → `serve_endpoint_recall`이 `hook_budget.arm`으로 전체 deadline을 걸고 세션 기주입 카드 제외 목록(`memvane/host/session_cards.py`)을 불러온다.
3. **[동기 읽기]** `memvane/recall/selected_recall.py` `serve_endpoint_recall` → `serve_schema3_recall`이 `memvane/journal/journal_reader.py`의 선택된 reader endpoint와 schema3 view head를 확인하고, `memvane/recall/reader_dispatch.py` `_query_persisted_schema3`로 검색을 실행한다.
4. **[프로세스 경계: AF_UNIX 소켓 → 상주 서비스·임베딩 워커]** `_query_persisted_schema3`은 먼저 `memvane/store/view/view_reader.py`로 FTS 어휘 검색을 돌리고, `memvane/recall/domain/search_need.py` `decide`로 검색 필요 여부를 판정한다. 이어 `approved_query_vector`가 상주 서비스(`memvane/resident/resident_service.py`)를 통해 임베딩 워커(`laya_local_embed_worker.mjs`)에서 질의 벡터를 받아오고, `memvane/vectorcache/arena.py`·`scan.py`와 store로 exact semantic 검색을 수행해 RRF로 합친다.
5. **[프로세스 경계: AF_UNIX 소켓 → 상주 서비스 내 학습 추론 스레드]** `memvane/recall/verified_rows.py` `_serve_verified_rows` → `_select_verified_cards`가 `memvane/learning/context_learning/selection_read.py` `select_published` → `live_select.py` `choose` → `inference_service.py` `predict`를 호출한다. 상주 서비스의 추론 스레드(`inference_service.py` `_serve` → `inference_score.py` `infer`)가 최대 3장의 카드 ID를 고른다. 준비된 Selector가 없거나 실패하면 RRF 순위를 그대로 쓴다.
6. **[원문 검증·출력]** `memvane/recall/verified_rows.py` `filter_current_sources`가 최종 카드가 인용하는 원문의 SHA-256과 길이를 요청 체크아웃의 허용 raw root에서 확인해 불일치 카드를 제외하고, 검색 시점과 같은 checkout digest·게시 head를 재확인한다. `memvane/host/host_response.py` `render_context`·`host_payload`가 호스트 JSON을 stdout으로 출력하고 `memvane/diagnostics/event_log.py`에 `recall` 이벤트를 남긴다.

### 2-2. 원문 수정 → 위키 카드 게시·색인 반영

1. **[프로세스: 호스트 → `hook-serve`]** 편집 후 PostToolUse `index`·`compile` 훅이 `memvane/host/host_response.py` `main`에 들어온다. `compile`은 `_record_edit_compile` → `memvane/wiki/intake/wiki_compile_enqueue.py` `enqueue_payload`(`pending_only=True`) → `memvane/wiki/card/wiki_freshness.py` `record_pending_refresh`로 `.memvane/compile/edit-inbox.jsonl`에 메타데이터만 남기고(SQLite 원장은 열지 않음) `runtime_work.request('laya-compile', ...)`을 호출한다. `index`는 `_request_selected_sync`로 `laya-sync` wake를 넣고, 다른 온보딩 프로젝트 파일이면 `memvane/wiki/intake/external_edits.py`로 소유 프로젝트에 알린다.
2. **[프로세스 경계: Wake 워커 → `wake laya-compile`]** `memvane/runtime/runtime_work.py` `drain`이 `memvane/app/wiring.py` `laya_compile` → `memvane/app/runtime_dispatch.py` `run`을 거쳐 `entry/run.py wake laya-compile <project>`(`memvane/app/wake_entry.py` `main`)를 새 세션 자식으로 띄운다.
3. **[큐 인입·추출 실행]** `memvane/wiki/compile/wiki_compile_worker.py` `main` → `_main_locked`가 `.compile-run.lock`을 잡고 `recover_pending_refreshes`로 `edit-inbox.jsonl`을 `.memvane/compile/wiki-pipeline.sqlite3`의 source 큐로 옮긴다. 각 작업은 `process_job_settled` → `process_job` → `_extract_for_job` → `memvane/wiki/compile/job_extraction.py` `extract`로 진행해 원문 경로·체크아웃·영수증·억제를 확인한다.
4. **[프로세스 경계: `extractor-*` → 호스트 CLI]** `memvane/wiki/engines/execution.py` `call_paid` → `run_extractor`가 `entry/run.py extractor-{claude,codex,hermes}`를 `QMD_SANDBOX=1` 격리 임시 디렉터리에서 띄워 후보 카드 JSON을 얻는다.
5. **[프로세스 경계: `wiki-compile` 자식]** `wiki_compile_worker.py` `compile_candidate`가 `entry/run.py wiki-compile`(`memvane/wiki/compile/wiki_compile.py` `main` → `_compile_locked`)을 실행한다. `.card-write.lock` 아래에서 대상 경로·예산(`memvane/learning/wiki_card_budget.py`)·비밀정보를 검사한 뒤 `memvane/wiki/verify/review_queue.py` `publish_first_card` 또는 `memvane/wiki/pipeline/publish.py` `publish_card`로 `.memvane/wiki/`에 카드를 원자적으로 기록하고 verify 큐에 넣는다.
6. **[프로세스 경계: 자동 검수 CLI → 교환 게시]** 같은 worker pass의 `_run_verify_pass`가 `memvane/wiki/verify/wiki_verify_worker.py` `run`을 호출하고, `execution.py` `run_extractor`로 격리된 호스트 CLI를 띄워 원문 대조 검수를 수행한다. 통과하면 `publish.py` `publish_card`가 `status: verified` 교체본을 원자적으로 교환 게시하고 `reindex_wiki`로 `laya-sync` wake를 요청한다.
7. **[프로세스 경계: `wake laya-sync` → 색인 세대 게시]** Wake 워커가 `entry/run.py wake laya-sync <project>`를 띄우면 `memvane/sync/product_sync_worker.py` `run` → `_publish_schema3`이 `memvane/store/view/view_store.py` `ViewStore`에 변경 카드를 적재하고, 임베딩 워커로 벡터를 채운 뒤 새 색인 세대 head를 게시해 이후 recall에 노출한다.

### 2-3. 학습 사례 수집 → 활성 Selector 승격

1. **[프로세스: 호스트 → `hook-serve` (`posttool`)]** 편집 직후 PostToolUse `posttool` 훅이 `memvane/host/edit_recall.py` `serve`로 편집 recall을 수행하고 후보 풀과 선택 결과를 `host_response.py`의 `_LEARNING_CAPTURE` 슬롯에 담는다.
2. **[프로세스 경계: `learning-capture` 감독 → `learning-capture-worker`]** 훅 응답을 stdout에 flush한 직후 `memvane/host/capture_dispatch.py` `dispatch`가 `entry/run.py learning-capture`(`memvane/app/capture_entry.py` `learning_capture`)를 detached 자식으로 띄우고, 감독은 `learning-capture-worker`를 실행한다. `memvane/learning/context_learning/learning.py` `capture_recall` → `seam.py` `observe_published`가 후보 풀·스냅샷을 검증해 `store.py` `capture`(사유 `learning.sqlite3`)와 `shared_queue.py` `enqueue`(공유 `shared-learning.sqlite3`)에 저장하고 `shared_run.py` `launch`로 `learning` wake를 예약한다.
3. **[프로세스 경계: Wake 워커 → `learning-shared` 자식]** `runtime_work.py` `drain`이 `wiring.py` `learning` → `shared_dispatch.py` `learning_worker_step`을 거쳐 `entry/run.py learning-shared run-owned-worker`(`shared.py` `_run_owned_worker` → `shared_run.py` `run` → `project_worker.py` `run`)를 띄운다.
4. **[프로세스 경계: Teacher CLI 호출]** `project_worker.py` `_default_teacher_pass` → `default_teacher.py` `process_pending_default`가 `teacher_isolation.py`·`egress_guard.py` 검사 후 `teacher_hosts.py` 또는 `transport.py` `run_teacher`로 격리된 Claude/Codex CLI를 호출해 카드만 보고 생성한 정답(`gold`)을 저장한다.
5. **[프로세스 경계: 로컬 트레이너 `adapter.py` 자식]** `shared_run.py` `run_training_pending` → `shared_train.py` `train_due` → `automatic_staging.py` `train_due_staged`(계정 전역 학습은 `wiring.py` `global_selector` → `global_selector.py` `run_wake` → `run_cycle`)가 `local_cycle.py` `VerifiedLayaTrainer`를 통해 `adapter.py` `train`을 자식으로 실행한다. `training_cursor.py` `UpdateCursor`가 optimizer 그룹 경계마다 해시 고정 커서와 완료 영수증을 기록한다.
6. **[순차 평가·활성 포인터 전환]** `prequential.py`가 후속 gold 사례로 후보를 순차 평가(`evaluate_pending`)하고 승격 기준을 통과하면 `candidate_apply.py` `apply_candidate`(전역 Selector는 `global_selector_locks.py` `locked_contributor_commit` 아래 `global_selector_apply.py` `apply_candidate`)가 상주 서비스의 추론 스레드에 새 모델 로드를 검증한 뒤 활성 포인터(`active-checkpoint.json` 또는 전역 포인터)를 원자적으로 전환한다.

## 3. "X를 바꾸고 싶다, 어디를 보면 되는가"

| 바꾸고 싶은 것 | 먼저 볼 파일과 함수 |
| --- | --- |
| 훅 이벤트 매핑·호스트 timeout | `hooks/hooks.json`, `hooks/hooks-codex.json`, `hooks/run-hook`, `hermes_adapter/plugin.py` `register` |
| 훅 route 분류·미온보딩 안내·실패 종료 코드 | `memvane/host/route_input.py` `select_hook_payload`, `memvane/journal/route_selection.py` `select_route`, `memvane/host/onboarding_notice.py` |
| 훅 전체 시간 예산·`queryTimeout` | `memvane/kernel/hook_budget.py` `arm`, `memvane/settings/types.py` `DEFAULT_CONFIG`, `memvane/learning/context_learning/selection_read.py` `select_published` |
| 프롬프트 recall 검색·RRF 융합·원문 검증 | `memvane/recall/selected_recall.py` `serve_schema3_recall`, `memvane/recall/reader_dispatch.py` `_query_persisted_schema3`, `memvane/recall/verified_rows.py` `filter_current_sources` |
| L3 프롬프트 검색 필요 게이트 규칙 | `memvane/recall/domain/search_need.py` `decide` |
| 편집 시 recall(PostToolUse `posttool`) 필터·예산 | `memvane/host/edit_recall.py` `serve`, `choose_cards`, `memvane/host/session_cards.py` |
| `skipPaths` 패턴 해석·제외 원문 정책 | `memvane/settings/skip_patterns.py` `policy`, `matches`, `memvane/settings/source_exclusion.py`, `memvane/settings/source_text.py` `is_source_text` |
| 프로젝트 온보딩·활성화·초기 빌드 복구 | `memvane/app/setup_entry.py` `main`, `memvane/install/application/onboarding_workflow.py` `prepare_fresh_wiki_origin`, `onboarding_activation.py` `select_origin` |
| 색인 전체 스캔·schema3 view 게시·worktree view | `memvane/sync/product_sync_worker.py` `run`, `_publish_schema3`, `memvane/store/view/view_store.py` `ViewStore` |
| 벡터 캐시 arena 형식·Compaction·SIMD 스캔 | `memvane/vectorcache/arena.py`, `writer.py`, `scan.py`, `memvane/sync/vector_cache.py` |
| 임베딩 런타임 프로비저닝·재봉인·Node 워커 | `memvane/provider/embed_runtime.py`, `memvane/provider/adapters/reattest.py`, `local_embed_service.py` `start_owned_embed_service`, `laya_local_embed_worker.mjs` |
| 위키 원문 변경 감지·grant·백필·외부 편집 라우팅 | `memvane/wiki/intake/wiki_discovery.py`, `wiki_backfill.py`, `wiki_compile_enqueue.py` `enqueue_payload`, `external_edits.py` |
| 위키 추출 프롬프트·CLI 실행·모델 카탈로그 | `memvane/wiki/compile/job_extraction.py` `extract`, `memvane/wiki/engines/execution.py` `run_extractor`, `model_catalog.py`, `extractors/{claude,codex,hermes}_adapter.py` |
| 위키 카드 쓰기 규칙·frontmatter·신뢰 판정·예산 | `memvane/wiki/compile/wiki_compile.py` `_compile_locked`, `memvane/wiki/card/trust.py`, `frontmatter_render.py`, `memvane/learning/wiki_card_budget.py` |
| 위키 자동 검수·재검수·SQLite 원장·원자적 교환 게시 | `memvane/wiki/verify/wiki_verify_worker.py` `run`, `review_queue.py`, `memvane/wiki/pipeline/store.py` `PipelineStore`, `publish.py` `publish_card` |
| 위키 수명주기(갱신·원문 삭제 retire·lint)·중복 병합 | `memvane/wiki/lifecycle/wiki_lifecycle.py` `run`, `wiki_source_retire.py`, `wiki_lint.py`, `memvane/wiki/dedup/wiki_dedup_scan.py` `run`, `wiki_dedup_resolve.py` `resolve_entry` |
| 자원 admission·Wake 큐·재시도·상주 서비스 드레인 | `memvane/runtime/resource_coordination.py` `Coordinator`, `runtime_work.py` `drain`, `runtime_wake_policy.py`, `memvane/resident/resident_service.py` `Service` |
| 학습 Teacher·로컬 학습·전역 Selector 승격·롤백 | `memvane/learning/context_learning/default_teacher.py`, `shared_train.py` `train_due`, `prequential.py`, `candidate_rollback.py` `restore`, `global_selector.py` `run_cycle` |
| 이벤트 로그 스키마·진단 trace·SLO 집계 | `memvane/diagnostics/event_log.py`, `diagnostic_trace.py`, `slo.py`, `skills/logs/scripts/logs.py` |
| 로컬 웹 대시보드 API·제어 액션·프론트엔드 | `memvane/ui/server.py` `Handler`, `action_handlers.py`, `wiki_actions.py`, `ui/src/` |

## 4. 헷갈리기 쉬운 이름

- **`memvane/learning/context_learning/resident.py` ≠ 상주 서비스**: 공유 상주 서비스는 `memvane/resident/resident_service.py`다. `context_learning/resident.py`는 프로젝트 단위 유휴 만료(90초) 재순위 소켓 워커와 wire/footprint 도우미이며, 현재 추론 서비스는 상주 서비스가 `inference_service.py` `_serve`를 호스팅해 실행한다.
- **`memvane/wiki/pipeline/` ≠ 컴파일 실행 흐름**: `wiki/pipeline`은 `.memvane/compile/wiki-pipeline.sqlite3` SQLite 원장과 원자적 카드 교환 게시·복구 저장소(`PipelineStore`, `publish_card`)다. 실제 컴파일 흐름 오케스트레이션은 `memvane/wiki/compile/`(`wiki_compile_worker.py`, `wiki_compile.py`)에 있다.
- **`memvane/learning/context_learning/shared.py`**: 공유 정책·DB 스키마·CLI(`main`)를 담으면서 역할별로 쪼개진 `shared_cases.py`·`shared_queue.py`·`shared_train.py`·`shared_run.py`·`shared_dispatch.py`의 이름을 그대로 다시 내보낸다(re-export). 순수 학습 규칙은 `shared_train_rules.py`에 따로 있다.
- **`claude_adapter.py`·`codex_adapter.py`가 두 곳에 존재**: `memvane/learning/context_learning/{claude,codex}_adapter.py`는 학습 Teacher CLI 호출·스트림 검사기이고, `memvane/wiki/engines/extractors/{claude,codex}_adapter.py`는 위키 추출용 CLI 어댑터(`entry/run.py extractor-*`)다.
- **`publish`의 두 가지 뜻**: 위키 카드 게시는 `.memvane/wiki/` 파일 원자적 교환과 원장 정산(`memvane/wiki/pipeline/publish.py` `publish_card`, `review_queue.py` `publish_first_card`)이고, 색인 세대 게시는 `memvane-db` schema3 view의 새 lexical/vector 세대 head 전환(`memvane/sync/product_sync_worker.py` `_publish_schema3`, `memvane/store/view/view_store.py`)이다.
- **`wiki_compile.py` vs `wiki_compile_worker.py` vs `wiki_extract.py`**: `wiki_compile_worker.py`가 큐를 소비하는 배치 오케스트레이터이고, `wiki_compile.py`는 후보 1건을 검사·기록하는 자식 CLI이며, `wiki_extract.py`는 수동 compact 요약 JSON을 후보로 바꾸는 브리지다.
- **`learning.py` ≠ 학습 트레이너**: `memvane/learning/context_learning/learning.py`는 MemVane view 기준 `ready`·`capture_recall` 브리지다. 실제 모델 학습·추론 코드는 `adapter.py`·`local_cycle.py`·`shared_train.py`다.
- **코드의 `retire` = 화면·문서의 카드 삭제**: `wiki_source_retire.py` 등 코드의 `retire`는 원문이 사라진 기계 생성 카드를 `retired-wiki/`에 보관하고 `.memvane/wiki/`에서 지우는 동작이다.
- **`QMD_*` 환경변수·`laya-*` wake 이름**: 호환을 위해 코드와 계약에 남은 내부 식별자다. 외부 `qmd` 도구를 쓰지 않으며, `laya-sync`·`laya-compile`은 현재 MemVane의 색인·위키 wake 종류 이름이다.

## 5. `memvane/learning/context_learning/` 모듈 분류

평탄한 폴더의 모든 Python 파일을 목적별로 한 줄씩 묶었다(같은 디렉터리의 `locks/`는 macOS arm64 잠금 파일 폴더다).

- **패키지·캡처·저장소·마이그레이션**: `__init__.py`, `contracts.py`, `store.py`, `learning_db.py`, `safe_source.py`, `compact_input.py`, `edit_segments.py`, `corpus.py`, `pool.py`, `learning.py`, `seam.py`, `invariants.py`, `case_rotation.py`, `prompt_retirement.py`, `edit_git_migration.py`
- **실시간 선택·추론 서비스**: `selection_port.py`, `selection_read.py`, `live_select.py`, `pairing.py`, `inference_client.py`, `inference_service.py`, `inference_score.py`, `inference_identity.py`, `inference_timing.py`, `idle_release.py`, `warm_lifecycle.py`, `adapter_binding.py`, `resident.py`
- **공유 큐·워커 디스패치·상태 기계**: `shared.py`, `shared_cases.py`, `shared_queue.py`, `shared_run.py`, `shared_train.py`, `shared_train_rules.py`, `shared_dispatch.py`, `project_worker.py`, `worker_retry.py`, `learning_queue.py`, `evaluation_queue.py`, `learning_retry.py`, `jobs.py`, `schedule.py`, `state_model.py`
- **Teacher·정답(Gold) 생성·격리**: `teacher.py`, `default_teacher.py`, `general_teacher.py`, `general_gold_ledger.py`, `teacher_hosts.py`, `teacher_isolation.py`, `teacher_consent.py`, `teacher_budget.py`, `teacher_model_tiers.py`, `teacher_state.py`, `teacher_stream.py`, `transport.py`, `egress_guard.py`, `capabilities.py`, `claude_adapter.py`, `codex_adapter.py`, `selection_gold.py`
- **코호트·오프라인 데이터셋·순차 평가**: `automatic_cohort.py`, `general_cohort.py`, `prequential.py`, `offline.py`, `dataset.py`, `raw.py`, `selection_queue.py`, `cycle_policy.py`
- **로컬 학습·스테이징·후보 적용·롤백**: `adapter.py`, `local_cycle.py`, `automatic_staging.py`, `training_cursor.py`, `training_source.py`, `training_watch.py`, `trainer_footprint.py`, `candidate_apply.py`, `candidate_close.py`, `candidate_rollback.py`, `manual_selection.py`
- **전역 Selector(계정 단위)**: `global_selector.py`, `global_selector_apply.py`, `global_selector_diagnostics.py`, `global_selector_hint.py`, `global_selector_locks.py`, `global_selector_read.py`, `global_selector_recovery.py`, `global_selector_rules.py`, `global_selector_sweep.py`, `global_selector_wake.py`
- **프로필·실행 승인·런타임·자원 보정**: `learning_profile.py`, `project_scope.py`, `runtime_authorization.py`, `runtime_installer.py`, `runtime_setup.py`, `selector_heal.py`, `host_inventory.py`, `host_self.py`, `calibration.py`, `bounded_calibration.py`

## 6. 도메인 공통 용어집

- **`route`**: 프로젝트 `.memvane/` 기록으로 판정한 훅 진입 분류(`legacy`·`candidate`·`preview`·`worktree`·`blocked`). 선택된 route만 작업한다(`memvane/journal/route_selection.py`).
- **`selection`**: 두 문맥으로 쓰인다. (1) 설치 journal이 활성으로 지정한 reader endpoint 선택(`memvane/journal/journal_reader.py`), (2) recall에서 Selector 모델이 후보 카드 중 최대 3장을 고르는 단계(`memvane/learning/context_learning/selection_read.py`).
- **`journal`**: 설치 상태 루트의 `journal.sqlite`(`memvane/journal/install_journal.py`). 온보딩·활성화·endpoint 교체와 reader 선택 이력을 원자적으로 보관한다.
- **`ledger`**: 영역별 영속 원장. 위키는 `.memvane/compile/wiki-pipeline.sqlite3`(`memvane/wiki/pipeline/store.py`), 학습은 teacher dispatch 원장(`general_gold_ledger.py`)과 전역 Selector 일정 원장(`global_selector_wake.py`)이다.
- **`generation`**: (1) 색인 세대 — `memvane-db` schema3 view의 불변 스냅샷(`gen_id`), (2) 위키 카드 세대 — `wiki-pipeline.sqlite3`의 `card_generations` 이미지 이력.
- **`view`**: 체크아웃(main 또는 연결 worktree)별 위키 카드 집합과 게시 head(`memvane/store/view/view_store.py`). 연결 worktree는 자기 view만 읽으며 main으로 폴백하지 않는다.
- **`endpoint`**: journal이 발급·증명한 읽기 대상(`VerifiedEndpoint`, `memvane/journal/journal_reader.py`). recall은 선택된 reader endpoint의 schema3 view를 pin해 읽는다.
- **`grant`**: (1) 위키 discovery 권한 — SessionStart·성공한 Bash 후 provisional로 기록했다가 훅 통과 후 활성화하는 1회성 ID(`memvane/wiki/intake/wiki_discovery.py`), (2) 학습 실행 승인(`memvane/learning/context_learning/runtime_authorization.py`).
- **`attestation`**: 설치된 플러그인 코드·임베딩 런타임·모델·학습 어댑터의 SHA-256과 신원 증명(`memvane/provider/adapters/reattest.py`, `memvane/learning/context_learning/inference_identity.py`).
- **`receipt`**: 중단 후 재진입 시 유료 호출·학습·정리를 중복 실행하지 않기 위한 해시 고정 완료 영수증(원문 추출 영수증 `memvane/wiki/pipeline/source_results.py`, 학습 커서 영수증 `training_cursor.py`, 설치 정리 영수증 `memvane/install/project_cleanup_evidence.py`).
- **`cohort`**: 학습·검증 노출 분리를 위해 묶은 사례·문서 집합(`automatic_cohort.py`, `general_cohort.py`) 또는 초기 위키 백필 시 고정한 기존 원문 집합(`memvane/wiki/intake/wiki_backfill.py`).
- **`gold`**: Teacher CLI가 편집 사례의 후보 카드만 보고 생성한 정답 선택 라벨(`default_teacher.py`, `selection_gold.py`, `general_gold_ledger.py`).
- **`wake`**: 훅이 무거운 작업을 직접 실행하지 않고 `runtime-work` SQLite 큐에 넣는 영속 작업 요청(`laya-sync`, `laya-compile`, `learning`, `global-selector`, `auto`).
