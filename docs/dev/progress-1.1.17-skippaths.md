# MemVane 1.1.17 skipPaths 설계

## 결정 요약

- 1.1.17의 `.memvane/settings.json`에서 `skipPaths`는 순서가 있는 Git ignore 패턴 배열이다. 파일 하나도 제외할 수 있다. 스캔·색인·compile·verify·recall·편집 캡처·대시보드가 같은 프로젝트 상대 경로와 정책으로 판단한다. 설정 파일은 한 곳에서 원자적으로 교체한다.
- 매칭기는 순수 Python `pathspec 1.1.1`의 `GitIgnoreSpec`을 번들에 포함한다. Git과의 차이는 좁은 어댑터로 맞추고 Git 대조 시험을 통과한 뒤 적용한다. 실행 환경에서 pip나 선택 의존성 설치가 필요 없다.
- 제외 원문을 인용하는 카드는 해당 view의 recall에서 즉시 숨기고 디스크에 보존한다(D2, 현행 유지). 원문은 모두 허용되고 위키 출력 경로 때문에만 숨었던 카드는 기존 증거와 용량 한도에 맞춰 복귀시키고 결과 수를 표시한다.
- discovery cursor는 원문 비교를 줄이는 최적화다. cursor의 상태를 믿을 수 없으면 현재 허용 범위를 전체 재발견한다. revision별 추출 결과는 기존 `suppressions`의 `source_extraction_result`에 저장한다. 이 영수증과 현재 검증 카드가 자동 추출 비용의 관문이다.
- 업데이트하면 기존 배열을 수정하지 않고 곧바로 Git ignore 패턴으로 적용한다. 첫 완전 스캔은 전체를 다시 발견하고 영수증과 현재 검증 카드가 없는 적격 원문에 승인된 일회 추출 비용을 적용한다. 카드 용량을 넘으면 한도 안에서 게시한다. 1.1.17로 업데이트한 뒤 구 hook·worker가 남은 설치는 지원하지 않는다.
- 설계 전환의 정적 대조 기준은 `db7fcf47`와 출시 태그 `v1.1.16`이다. 상태 조합표는 구현 전에 리뷰할 기대 결과다.

## Writer·reader 목록

아래 경로는 저장소 루트 기준이다. 설정 값, 선택 route, store 세대, 위키 원장은 서로 별개의 쓰기 경계다.

| 경계 | 제품 writer와 전달 경로 | 제품 reader와 바뀌는 판정 |
|---|---|---|
| 프로젝트 설정 | 사용자·Git checkout과 `skills/skip-paths/SKILL.md`의 편집. `memvane/ui/project_settings.py`의 `apply_project_settings → _write_settings_atomic`은 `settings_lock` 아래 preview SHA를 재검사한다. `ui/action_handlers.py`와 `ui/cli.py`에서 진입한다. 학습 복구 `memvane/learning/project_learning_recovery.py:recover`도 검증한 백업의 설정 전체를 복원하는 경로다. | `settings/config.py:_minimal_skip_paths → is_minimal_settings / expand_minimal_settings → find_project_config / load_project_config`, `generation_skip_paths`, `settings/api.py` 공개 함수, `settings/types.py:DEFAULT_CONFIG`. `install/application/onboarding_workflow.py`의 초기 설정·raw scan 검증, `learning/context_learning/{learning,project_scope}.py`의 설정 capture·프로젝트 서명도 소비한다. |
| 선택 route와 worktree | `memvane/route/index_host_route.py:_selected_settings_supported / _multi_settings_supported / _classify_v4`가 검증한 `recallSettings.skipPaths`를 봉인한다. `memvane/journal/route_selection.py:_checkout_settings / _worktree_route`가 연결 checkout의 `worktreeSettings`와 main route를 내보낸다. | `memvane/host/host_response.py`가 edit checkout을 전달하고 `host/edit_recall.py:_proved_skip_paths / edit_scope / _skipped`가 edit·capture를 거른다. `sync/product_sync_worker.py`의 연결 view 재기준화, `store/view/view_store.py:_skip_patterns`의 연결 설정 재관측, `ui/wiki_adapters.py:_skip_paths` 및 병합, 위키 compile·verify·수명 주기와 recall에도 같은 설정 증명을 전달해야 한다. 지금은 edit와 dashboard의 병합 순서와 중복 처리부터 다르다. |
| sync 관측과 discovery | `memvane/sync/product_sync_worker.py:_publish_schema3_view` → `wiki/intake/api.py:schema3_sources → source_scan.py:schema3_sources`, `store/application/view_sync.py:put_source_fingerprints`. `wiki/intake/wiki_discovery.py:_raw_snapshot / _state_doc`가 관측과 pending을 기록한다. 설치 초기 빌드도 같은 스캔 경계를 쓴다. | `_after_sync → drain_after_sync → _drain_once`는 스캔과 함께 증명한 정책으로 기존 SHA를 유지할 경로와 실제 부재를 구별한다. `wiki/intake/{wiki_discovery,external_edits,wiki_backfill,wiki_compile_enqueue}.py`의 발행·backfill·이벤트 소비와 `sync/view_ingest.py:classify_cards / _source_verdict`, `sync/compile_intents.py`의 provenance ingest는 현재 허용 관측을 쓴다. |
| discovery `MAX_PENDING` 초과 | `wiki_discovery._drain_once`는 완료된 revision과 활성 큐를 먼저 대조한 뒤 남은 작업에 기존 한도를 적용한다. | cursor를 기록하지 못해도 다음 grant에서 원장을 읽어 미등록 tail을 찾는다(U14). |
| store stage·head·fill | `memvane/store/view/view_rows.py:_rows_prepare → _stage_value`가 `scan_digest`와 `skip_digest`에 패턴을 묶고 `s_stage_jobs` 및 변경 행을 쓴다. `_rows_publish`가 stage를 재구성해 head를 바꾼다. `view_fill.py:_job`도 fill 커서에 패턴을 묶는다. | `store/view/view_store.py:_skip_patterns / _derive / _card`, `view_values.py:skip_patterns / skipped`, `store/application/store_ops.py:admitted_paths`, `view_sync.py:head_same / prepublish_targets`, `store/blob/blob_store.py`의 trust ingest, compiled·`legacy_verified` 분기. 현 store는 양끝 슬래시 제거·집합·정렬 뒤 완전 일치·경로 접두·요소와 전체의 `fnmatchcase`를 쓴다. `_derive`의 원문 membership과 카드 member 양쪽, 카드 scan의 `admitted_paths`에 적용된다. 새 적격성은 원문 증명으로 결정한다. |
| compile 큐·게시 | `wiki/intake/wiki_compile_enqueue.py:_source_record / enqueue_payload`, `wiki/intake/wiki_backfill.py`, discovery·external edit·lifecycle enqueue가 source/refresh 행 또는 깨우기 요청을 쓴다. `wiki/compile/{selected_execution,wiki_compile_worker,wiki_compile}.py`의 worker와 잠금 안 게시기가 카드·`review`·`replace`를 쓴다. 수동 `wiki-compile` 진입점도 같은 게시기를 거친다. | `wiki/compile/job_source.py`의 claim·source proof, `capacity.py`의 적격 카드 수, `wiki_compile_retrieval.py`의 후보·대상 힌트·cache 서명, `selected_execution.py`의 quota/backlog/idle, `wiki_compile_worker.py`의 제외 settlement 및 `refresh_settlement.py`, `wiki_compile.py`의 live 원문과 대상 카드 재검사. 명시적 검수·재생성도 정책 증명을 거친다. |
| 카드 trust·verify·수명 주기 | `wiki/compile/wiki_compile.py`가 카드 frontmatter를 쓴다. `wiki/verify/review_queue.py`의 `reconcile_unreviewed`와 구형 검수 이관, `wiki_verify_worker.py`가 판정·`publish_held`·compile intent를 쓴다. `wiki/pipeline`의 queue writer, `publish.py`, `review_reload.py`, discard recovery가 영속 작업을 정산한다. | `wiki/card/{api,trust}.py`의 `verified_wiki_row / verified_wiki_locations / card_sources_allowed / card_has_excluded_source`. `wiki/verify/review_queue.py:_skip_paths_of`와 worker의 정규 원문·추가 선언 원문 검사. `wiki/lifecycle/{wiki_lifecycle,wiki_lifecycle_preview,wiki_card_inspect,wiki_source_retire,wiki_retire_guards,census_progress}.py` 및 `wiki/dedup/wiki_dedup_resolve.py`의 검사, 커서·보류·삭제·병합. `sync/product_sync_worker.py:_has_resumable_publish_held / _has_open_wiki_work`도 재개 가능 여부를 읽는다. |
| recall | `memvane/journal`의 reader endpoint와 sync의 공개 head가 검색 입력을 제공한다. | `memvane/recall/{selected_recall,verified_rows,recall_scope,reader_dispatch,dry_run}.py`, `store/view/view_reader.py`와 edit recall. 현재 schema3는 적격 세대를 질의하고 최종 선택 카드의 원문 지문·checkout·head를 재확인한다. 설정 재봉인 중에는 빈 응답으로 끝나는 경로가 있다. 새 정책은 Selector·capture로 넘기기 전과 반환 직전에 인용 경로를 확인한다. 요청 안에서는 Git 옵션을 한 번 관측하고 기존 head·checkout의 최종 재확인을 유지한다. `legacy_verified`의 `legacy_unbound`도 예외 없이 확인한다. |
| 대시보드 | `ui/src/api/{client,types}.ts`가 설정 읽기·미리보기·저장 요청을 전달한다. | `project_settings.py:_build_preview / apply_project_settings`는 현재 정책과 카드 영향만 검증한다. `ProjectSkipPaths.tsx`는 최근 sync의 재발견·무료 처리·미처리 건수와 cursor 상태를 표시한다. cursor 변환이 설정 쓰기 조건에 들어가지 않는다. |
| 추출 결과 | `wiki_compile_worker.process_job_settled`에서 기존 pipeline DB에 실제 읽은 revision의 결과를 commit한다. | `_drain_once`·backfill·compile의 유료 입장과 pipeline retention이 읽는다. 카드 검수·검색 trust와 별도로 판정한다. |
| 학습 capture와 별도 발송 경계 | `host/edit_recall.py`에서 편집 경로를 메모리로 넘기고 `learning/context_learning/seam.py:_edit_capture`와 `contracts.py`가 v5 sample에 경로 해시와 본문을 저장한다. | 기존 `shared_cases.py:_case_active`는 v5 편집 원문을 다시 증명하지 않는다. `{default_teacher,general_teacher}.py`가 이미 저장된 사례에 같은 검사를 쓰고 `teacher_hosts.py:_Run.launch`가 외부 발송한다. 이 설계의 정책 적용은 새 capture까지다. 이미 저장된 사례의 발송 차단은 별도 항목으로 분리한다(T29). |

`store.api.admitted_paths`가 위키 상대 경로에 적용되는 제품 호출부는 네 곳이다. sync `product_sync_worker.py:_publish_schema3_view`와 설치 `application/onboarding_activation.py:finalize_initial_build`의 카드 scan은 현행 경로 필터를 걷고 일반 안전·타입 검사로 카드 목록을 만든다. compile `capacity.py:admission`과 store `_derive`는 그 목록에서 아래 용량 규칙으로 고른 **same view manifest member 집합**을 센다. 원문 정책은 그 집합에서 후보 적격성을 결정한다. lifecycle `wiki_source_retire.py:_uncovered_shared_cards`는 제한된 manifest에 실제로 들어가며 모든 출처가 허용되고 현 바이트가 검증된 독립 카드를 coverage로 쓴다(S19). coverage가 새로 생겨도 원문 삭제·소유·브랜치·다량 삭제 가드는 그대로 검사한다.

### CGC 영향

정확한 worktree를 CGC에 색인한 뒤 `repo_path`를 지정해 설정·매칭·세대·검수/recall·대시보드 경계 기호의 `find_callers`와 `find_all_callers`(깊이 3), 변경 모듈의 `find_importers`를 조회했다. 문자열 키, 지연 import, alias, API 전달은 `rg`로 대조했다.

| 기호·모듈 | 제품 호출·import 대조 | 시험 호출·import 대조 |
|---|---|---|
| `settings.source_exclusion.excluded_source`, `settings.api.excluded_source` | implementation importer는 `settings/api.py` 한 곳. 동명 조회의 직접 결과에 `_skipped`, `_card_visibility_diff`, `_verified_wiki_locations`, `validate_source`, `_source_record`, `_compile_locked`, `_eligible`, quota/backlog/idle이 있다. `source_text` alias를 쓰는 lifecycle과 dashboard adapter 및 sync resume은 정적 대조로 추가했다. | intake `test_source_eligibility`, `test_external_owner`, `test_source_enqueue`, `test_external_edit_notification`, `test_external_edit_install_routing`; compile `test_revision_skip`, `test_excluded_target_settlement`, `test_selected_retrieval`, `test_retrieval_overlay`, `test_wiki_auto_maintenance`; verify `test_excluded_selected_sources`, `test_verify_repair_regressions`. |
| `_minimal_skip_paths`, `generation_skip_paths`, `settings.config/api`, 연결 `edit_scope` | 최소 검증의 직접 호출은 `is_minimal_settings`와 `expand_minimal_settings`. `generation_skip_paths`는 `validate_source`, `_source_record`, lifecycle `run`/`dry_run` 등이 소비하고, 지연 import하는 verify·UI·sync에서도 사용한다. `edit_scope`를 `edit_query`가 호출한다. `worktreeSettings` producer 실제 이름은 `_checkout_settings`다. | settings `test_config_contract`·`test_minimal_config`, route `test_route_values`, journal `test_journal_reader`·`test_reader_lease`, install `test_fresh_wiki_origin`·`test_ops_119`, host `test_edit_recall`·`test_edit_recall_linked_124`·`test_priority3_review_regressions`, learning `test_local_learning_settings`·`test_settings_learning_keys`·`test_context_learning_inference_service`. |
| `skip_patterns`, `_skip_patterns`, `skipped`, `_rows_prepare`, `prepare_generation`, `view_values` | `_skip_patterns`는 `admitted_paths`, `head_same`, `prepublish_targets`, `_rows_prepare`, `_rows_publish`가 호출하고 `skip_patterns`를 부른다. `_rows_prepare`만 대상으로 한 caller 조회는 0건이다. view 공개 메서드의 위임 호출과 sync/설치 진입점은 소스로 확인했다. `skipped`라는 이름의 다른 모듈·시험 결과는 경로로 제거했다. | store `test_view_generations`·`test_view_delta_115`·`test_s_card_sources`·`test_s_incremental_publish`·`test_blob_provenance`·`test_blob_store`, sync `test_schema3_sync_publish`·`test_skip_freshness`·`test_sync_publish_held_wake`. |
| `card_sources_allowed`, `verified_wiki_locations`, `wiki.card.api`, `filter_current_sources` | ingest `_source_verdict`와 blob `legacy_card_evidence`가 위치를 확인하고 `verified_rows`와 dry-run/selected recall이 최종 원문을 검사한다. enqueue·compile publisher·retrieval·dedup·lifecycle의 API 사용과 alias는 제품 표에 포함했다. | recall `test_dry_run_recall` 및 원문 currentness 시험, lifecycle `test_wiki_source_retire`·`test_lifecycle_retire_races`·`test_wiki_lifecycle`·`test_publish_held_resume_wake`, dedup `test_automatic_wiki_dedup`, compile의 tag writer·상태 이관·target settlement 시험. |
| `preview_project_settings`, `apply_project_settings`, `ui.project_settings` | UI handler·CLI 호출 확인. module importer 조회 0건은 `from memvane.ui import project_settings` 및 다중 import를 놓친 결과로 정적 대조했다. | `test_phase2_actions`, `test_wiki_api`, `ui/tests/tagged_bundles.py`, 수동 skill과 e2e query/update 시험. |

동명 결과, 공개 API wrapper, 20개 상한이 있는 모듈 조회는 결과 개수를 영향 범위의 총합으로 쓰지 않는다. `_checkout_settings → _worktree_route → select_route`, `_write_settings_atomic`의 호출부 `apply_project_settings`, `source_scan`의 importer `intake/api.py`·`wiki_discovery.py`를 CGC에서 확인했다. `schema3_sources`에서 CGC가 찾은 `finalize_initial_build`·`activate_origin_selection`에 sync의 `_schema3_sources` alias를 정적 대조로 더했다. `_classify_v4`·`_rows_publish`의 caller 0건도 공개 API와 직접 위임 소스로 보완했다. 학습 의사결정과 Selector에 들어가는 후보 경계는 `learning/context_learning/{compact_input,seam}.py`까지 대조한다. 원문 스캔에서 `source_scan.py:_walk / scan_collections`는 guard용 fd 관측도 담당하므로, 새 패턴을 입력받는 raw 경로만 일찍 제외하고 일반 스캔·wiki 경로의 공용 동작을 유지한다.

`admitted_paths`를 다시 조회해 위 제품 호출부 네 곳과 `test_age_prune.py:test_shared_coverage_excludes_a_card_skipped_by_selected_publication`을 확인했다. `store_ops`의 importer는 `store/api.py`다. refresh는 `settled_refreshes → refresh_settlement._stored` 및 `_recently_refreshed → _enqueue_present_sources / _apply_window`를 확인했다. 기존 시험은 `test_age_prune`, `test_compile_loop_110`, `test_excluded_target_settlement`다. 학습은 `_case_active`에서 default·general teacher와 `test_edit_git_119`의 호출부를 확인했다.

S22에서 `_apply_window`와 `_enqueue_refreshes`의 직접 호출부는 각각 lifecycle `run` 한 곳이다. `refresh_events` writer는 `record_refresh` 및 hook inbox의 `absorb_refresh_events`, 정산의 `settle_event`, 완료의 `resolve_pending_event`다. `refresh_rows`는 카드 freshness의 `_events`와 intake의 event ID 조회가 읽고, `settled_refreshes`는 compile의 `_stored` 및 discovery의 `_settled_event_ids`와 S22가 읽는다. 새 event는 기존 `recover_pending_refreshes`에서 source job으로 이어진다. S22 시험은 출시 `wiki_compile._compile_locked`와 `refresh_settlement.settle`로 같은 SHA의 대상 제외 원장을 만들고, 현재 `run`·recovery·검수가 읽는다. 새 설계의 sync는 출시 cursor 증거를 변환하지 않고 현재 원장과 관측으로 발견한다.

`wiki_lifecycle`의 `_apply_window`와 `_collect_stale_refreshes`는 `wiki_retire_guards`에서 기존 `settled_refreshes` 행을 card API `unresolved_pending_refreshes_strict`의 최신 event와 대조하고, 대상으로 돌아온 작업을 기록한다. 정산 만료 판정 `pipeline.types.refresh_settlement_expired`는 compile 복구와 lifecycle이 함께 쓴다. 대상 제외 회수는 미시도와 paid 정책 결과를 구분한다. 미시도는 허용되면 처음 발송하고, paid 결과는 무료 정리 경로로 보낸다. 일반 실패의 기존 정산은 유지한다. `test_excluded_target_settlement`의 S22·S26·S27 시험이 이 경계를 확인한다.

`_publish_schema3_view`의 CGC 제품 호출은 `_run_cold_build`와 `_publish_schema3`의 main·연결 view 경로다. 거절된 stage는 `view_rows._rows_prepare`의 쓰기를 읽으며, 같은 오래된 설정으로 reader 재봉인을 시도하기 전에 반환한다. `_serve_verified_rows`의 직접 caller는 `serve_schema3_recall`과 `serve`다. `recheck_view`는 recall과 dry run에서 기존 reader seal·head를 쓰지 않고 조회한다. `test_schema3_sync_publish`와 `test_schema3_recall`은 제품 entry에서 stage·head를 만든 뒤 경합을 주입한다.

`recheck_view`는 `recall/tests/unit/test_verified_rows.py`에서도 증명된 reader record를 건네 마감 판정을 검사한다. 재부팅 fixture의 caller는 `journal/tests/integration/test_reboot_identity.py`와 `learning/tests/integration/test_local_learning_settings.py`다. 이 fixture는 모의 `stat`에서 장치 번호를 바꾸면서 실제 `scandir`의 fd 지원 여부를 보존한다.

대시보드 원문 조회는 `server._wiki_source → wiki_source → _read_below`를 거친다. 다른 `_read_below` 호출은 `read_card_below`의 카드 조회·재시도다. 원문 조회는 no-follow로 연 경로에만 정책을 평가한 뒤 내용을 읽고, 카드 조회는 기존 인자를 쓴다. `test_wiki_api`는 심볼릭 링크, 제외 경로와 원문 조회의 상태를 구분하고, `test_wiki_list_reads`는 출시 writer가 만든 카드의 현재 용량 수치와 기존 DTO 필드를 함께 검사한다.

정확한 worktree를 구현 레인에서 CGC에 1,938개 파일로 처음 색인한다. 제품 변경의 직접 영향에는 `_excluded → process_row`, `_skip_paths_of → reconcile_unreviewed`, `_effective_skip_paths`의 수명 주기 호출부 6곳, `_linked_decision → _publish_schema3`, `drain_after_sync`의 호출부 12곳, `_settings_identity`의 직접 호출부 7곳이 있다. 동명 기호와 직접 집계에서 빠지는 `validate_source` 공개 위임은 코드와 시험의 import로 대조한다. 출시 writer 입력은 `v1.1.16:memvane/wiki/intake/wiki_discovery.py`의 `seed_source_snapshot`·`_state_doc`·`_drain_once` 및 `view_rows.py`의 `_stage_value`에서 온다. 현재 snapshot의 `discovery_policy.observed_delta`·`filter_pending_paths`는 현 discovery writer가, pending·검수 증거는 compile·verify·lifecycle과 reader가 소비한다. 변경한 `ViewStoreHandle.prepare_generation`의 정책 인자를 prepare 호출부와 함께 확인한다.

## 매칭기 명세

### 기준 위치와 패턴

기준은 checkout의 프로젝트 루트 하나다. 설정 파일은 그 루트의 `.memvane/settings.json`에 있다. `/a`는 `.memvane/a` 대신 프로젝트의 `a`를 가리킨다. 실제 `.gitignore`, 중첩 ignore 파일, `.git/info/exclude`, 전역 excludes, 추적 여부는 이 목록에 합치지 않는다. 기존 허용 raw root·숨김 경로·symlink 금지와 Git 자체 제외를 적용하는 호출부의 제한은 먼저 적용하며 `!`가 그 제한을 해제할 수 없다.

기존 `wiki_source=True` 검사는 `\x85`·U+2028·U+2029가 들어간 원문 경로를 패턴 매칭 전에 거절한다. `card_has_excluded_source`의 빈 배열 빠른 반환을 유지한다. 빈 배열이더라도 입장 지점의 별도 `incompatible_source`와 raw 경로 검증을 수행해 JSONL 레코드 경계가 깨지는 인용을 제외한다(T33).

`_minimal_skip_paths`, route 검증, view values, UI apply는 한 배열 검증을 공유한다. 키가 없으면 빈 배열이다. 값은 순서·중복·원본 공백을 보존하고 복사한다. store의 현행 개수·길이 제한과 UI 제한이 달라 한도를 합의하기 전에는 가장 좁은 기존 쓰기 한도를 적용하고, 초과나 읽기 오류를 빈 목록으로 바꾸지 않는다. Git이 무시하는 유효한 no-op 행과 잘못된 JSON·타입·한도 초과를 구별한다. 편집 skill도 위치를 유지하며 literal 제외와 패턴 입력을 구별한다. 추가·삭제·재정렬 시 관계없는 설정과 패턴을 보존한다.

연결 checkout에서는 main 패턴을 동일한 프로젝트 상대 좌표로 rebase한 뒤 main 정책과 연결 checkout 로컬 정책을 각각 평가하고 제외 결과를 OR 한다. `!`는 같은 목록에서만 앞선 패턴을 뒤집는다. main의 제외를 연결 checkout이 낮추지 못하고, main·다른 연결 view에 로컬 설정이 역전파되지 않는다. 로컬 설정이 빠졌으면 main만 사용한다. 로컬 설정이 있는데 읽거나 검증할 수 없으면 그 view의 영향받는 읽기·쓰기를 중단하고 사유를 보고한다.

| 문법 | 기대 판정 |
|---|---|
| 빈 줄, 주석, 이스케이프 | 배열의 빈 문자열 및 빈 줄은 무시한다. 첫 바이트의 `#`만 주석이다. `\\#a`·`\\!a`는 파일명의 첫 문자 `#`·`!`을 가리킨다. 앞 공백은 유효하다. |
| 줄 끝 공백 | Git과 같이 이스케이프되지 않은 끝 ASCII 공백을 버리고 이스케이프된 공백은 보존한다. 탭과 Unicode 공백에 일반 `strip`을 적용하지 않는다. 배열 원소는 패턴 한 줄이다. LF·NUL을 원소 내부에 넣지 못한다. Git 파일 비교용 CRLF와 BOM은 fixture의 파일 입력 형식으로 따로 다룬다. |
| 시작 또는 중간 `/` | `/build`, `docs/build`, `/docs/build`는 루트에 고정된다. 끝의 슬래시만 있는 단일 요소 `build/`는 모든 깊이에서 매칭한다. `/` 단독은 무시한다. `build`는 모든 깊이에서 이름 전체가 같은 파일 및 디렉터리와 매칭한다. |
| 끝 `/` | 디렉터리만 매칭한다. `build/`는 `build`라는 일반 파일이나 symlink 이름을 매칭하지 않는다. 제외된 디렉터리 아래 파일은 상위 판정으로 제외한다. |
| `*`, `?`, `[...]` | 경로 요소 내에서 각각 0개 이상, 1개, 집합·범위에 속하는 1개 바이트다. `/`는 건너지 않는다. 일반 집합·정방향 바이트 범위·부정 클래스와 이스케이프를 받는다. POSIX 문자 클래스와 역순 범위의 적용은 아래 예외 규칙을 따른다. |
| `**` | `**/a`는 루트 포함 모든 깊이, `a/**/b`는 0개 이상 중간 디렉터리, `a/**`는 `a`의 내용 전체다. `a/*`가 제외한 바로 아래 디렉터리는 아래도 제외된다. 요소에 붙은 연속 별표는 아래 예외 규칙을 따른다. |
| `!` 및 순서 | 해당 노드에 마지막으로 매칭한 유효 패턴이 이긴다. `build/\n!build/keep.md`는 상위가 제외여서 계속 숨긴다. `build/*\n!build/keep.md`는 `keep.md`를 재포함한다. 상위도 다시 포함하려면 `!build/` 같은 별도 규칙이 필요하다. `build/**\n!build/keep.md`에서 `build` 자체는 포함돼 있다. |

### pathspec 어댑터와 알려진 차이

번들 `GitIgnoreSpec`의 요소 전용 glob translator를 사용한다. 줄·경로 요소의 분리, 바이트 대소문자 비교, 상위 디렉터리 순회와 마지막 규칙 선택은 어댑터가 담당한다. `PathSpec.from_lines('gitwildmatch', …)`는 폐기 예정 alias이며, 일반 PathSpec backend의 순서 모델을 쓴다. `PathSpec.from_lines('gitignore', …)`는 문서형 basic 구현이다. 업그레이드 문서의 `foo/*` 하위 파일 및 `/` 단독 처리도 다르다. `GitIgnoreSpec`의 이름만으로 Git과의 동일성을 보장하지 않는다. [업그레이드 가이드](https://python-path-specification.readthedocs.io/en/stable/upgrading.html) · [1.1.1 구현](https://python-path-specification.readthedocs.io/en/stable/_modules/pathspec/patterns/gitignore/spec.html) · [Git ignore 명세](https://git-scm.com/docs/gitignore)

리뷰 요약의 대조 수는 10/34다. 같은 scratch 스크립트를 Apple Git 2.39.5와 시스템 Python 3.9.6에서 재실행한 출력은 46개 경로 중 15개 차이, 12개 패턴 묶음이다. 아래 표는 재실행에서 나온 15개를 모두 포함한다.

| 패턴·대상 | 차이 수 | Git / pathspec 단독 결과 | 어댑터 판정 |
|---|---:|---|---|
| `build/` + `!build/keep.md`, `build/keep.md` | 1 | 제외 / 포함 | `build` 디렉터리에서 제외로 종료 |
| `docs/` + `!docs/a.md`, `docs/a.md` | 1 | 제외 / 포함 | `docs` 디렉터리에서 제외로 종료 |
| `docs/*/` + `!docs/sub/a.md`, `docs/sub/a.md` | 1 | 제외 / 포함 | `docs`는 통과, `docs/sub` 디렉터리에서 종료 |
| `d` + `!d/a.md`, `d/a.md` | 1 | 제외 / 포함 | 끝 슬래시가 없어도 `d` 디렉터리 자체에 매칭 |
| `ab**/f.md`, `abx/y/f.md` | 1 | 제외 / 포함 | 요소 안 연속 별표는 배열을 거절 |
| `foo\\  `, 공백 1개·2개짜리 이름 | 2 | 1개만 제외 / 둘 다 예외 | 뒤에서 비이스케이프 ASCII 공백만 제거한 뒤 literal 공백을 보존 |
| 끝 탭 `foo\t`, 탭 있는 이름과 없는 이름 | 2 | 탭 있는 이름만 제외 / 반대 | Git 줄 전처리에 `rstrip()`을 쓰지 않고 탭은 그대로 컴파일 |
| `[[:alpha:]].md`, `a.md` | 1 | 제외 / 포함 | POSIX 문자 클래스는 배열을 거절 |
| `[z-a].md`, `z.md`와 `a.md` | 2 | `z.md`만 제외 / 둘 다 예외 | 역순 범위는 배열을 거절 |
| `!` 단독, `a.md` | 1 | 포함 / 예외 | 컴파일 전에 no-op 처리 |
| `?.md`, `é.md` | 1 | 포함 / 제외 | 문자 1개 대신 UTF-8 바이트 1개를 대조 |
| `Docs/a.md`, `docs/a.md`, ignorecase on | 1 | 제외 / 포함 | Git 설정에 따라 ASCII 바이트 접기 |

1. **줄을 정규화한다.** 순서를 보존한다. 첫 줄 UTF-8 BOM, 줄 끝 CRLF의 CR, 오른쪽의 비이스케이프 ASCII 공백만 Git 파일 읽기와 같이 제거한다. 끝 공백 앞의 연속 backslash가 홀수면 해당 공백을 보존한다. 원본 줄은 설정과 preview에 그대로 둔다. pathspec은 여기서 정규화된 줄을 다시 `rstrip()` 하지 않는 parser 진입을 사용한다. 이 변경과 아래 직접 매칭 모드는 vendored translator의 국소 패치다.
2. **규칙에서 경로 하나에 대한 정규식을 만든다.** pathspec의 세그먼트·escape·glob translator를 공유하고 일반 말단의 `(?:(?P<ps_d>/)|$)`를 직접 매칭 모드에서 `\\Z`로 emit한다. `*`·`**`·`**/*`의 shortcut은 전체 노드 이름을 수용하는 정규식으로 emit한다. 끝 `/`는 translator에 넘기기 전에 떼고 디렉터리 타입 조건으로 저장한다. 인접한 `**` 요소를 upstream과 같이 정리한 뒤 끝 `/**`를 자손 조건으로 분리한다. 이때 원래의 시작·중간 슬래시 기준을 그대로 전달해 `build/**`의 stem을 루트에 고정한다. `/**`는 빈 stem, 즉 root의 strict 자손을 매칭한다. `build/**`는 `build` 자신과 매칭하지 않는다. `foo/*`는 `foo/bar`에 직접 매칭하고 그 노드가 제외라면 하위 전체가 막힌다. pathspec이 생성한 후손 매칭 정규식을 노드 정규식으로 간주하지 않는다.
3. **엄격한 경로 요소를 평가한다.** 루트부터 실제 타입의 prefix들을 순서대로 방문한다. 각 prefix에서 규칙을 뒤에서부터 평가해 처음 일치한 제외/재포함이 해당 노드의 결과다. 끝 `/**`는 정규화된 stem을 strict ancestor 중 하나가 직접 매칭할 때만 현재 노드에 일치한다. 끝 슬래시 규칙은 현재 디렉터리에만 직접 일치한다. 상위가 제외면 아래 규칙을 실행하지 않는다. 같은 목록의 부정이 해당 디렉터리를 다시 포함하는 경우 다음 요소로 내려간다. pathspec backend의 leaf 직접 매칭 우선순위를 프로젝트 판정에는 쓰지 않는다.
4. **Git 바이트 비교를 쓴다.** 패턴과 경로 모두 UTF-8을 1바이트↔1문자 형태로 전달하고 고정 `re.ASCII` 및 ignorecase일 때만 `re.IGNORECASE`를 쓴다. 집합·부정 클래스는 슬래시를 넘지 못하도록 보장한다. 다중 바이트 경계, escaped character, 클래스에서 Git 대조가 실패하면 적용을 차단한다. 경로의 실제 파일 시스템 철자는 아래 증명에서 결정한다.
5. **D4의 네 문법을 거절한다.** 요소 안에 붙은 연속 별표, POSIX 문자 클래스, 역순 범위, 백슬래시로 이스케이프한 경로 구분자는 설정 apply에서 기존 `skip_paths_invalid`로 거절한다. preview는 view·줄 번호·문법을 표시한다.

업데이트 시 읽는 기존 배열과 수동 편집은 JSON 배열 검증과 문법 검증을 분리한다. 구조가 유효한 배열에서 D4 미지원 줄만 발견하면 그 줄이 영향을 줄 수 있는 원문에 **판정 불가**를 적용한다. 슬래시로 루트 기준이 확정된 줄에서 미지원 토큰 앞의 완전한 literal 디렉터리 요소까지만 범위 증명에 쓴다. 그 디렉터리 자체와 자손을 포함하고 checkout의 경로·비교 옵션으로 증명한다. 예를 들어 `docs/[[:alpha:]].md`는 `docs/` 아래다. 범위를 증명할 수 없는 상대 패턴·이스케이프 경계는 그 설정을 적용하는 checkout의 raw root만 사용한다. 순서에 따른 부정 규칙도 불확실 범위에서 공개를 허용하지 않는다. 여러 줄은 범위를 합치고 main 상속은 영향을 받는 view에만 전파한다.

판정 불가 원문과 그 원문에 의존하는 카드에만 새 색인·compile·verify·recall·새 capture를 막는다. 기존 디스크 카드와 refresh 증거는 보존하며 삭제 후보로 만들지 않는다. 범위 밖은 나머지 정상 패턴으로 sync·compile·recall을 계속한다. 전체 raw root가 불확실해도 안전한 빈 원문·후보 집합의 세대를 게시할 수 있고 대시보드는 계속 쓴다. 대시보드가 invalid current를 읽고 **수정한 proposed만** 검증할 수 있게 한다. 문제를 고친 뒤 검증·재스캔하고 새로 자격을 얻은 원문은 같은 복구 경로를 탄다(T30).

### 대소문자·별칭

패턴 대조는 checkout의 유효 `core.ignorecase`를 읽어 Git과 같은 ASCII 바이트 대소문자 비교를 사용한다. 각 Git checkout의 정책 관측 경계마다 `memvane.kernel.paths.run_git`로 `git config --includes --type=bool --get core.ignorecase`를 한 번 실행한다. Git이 그 checkout의 설정 우선순위와 `include`·`includeIf`를 해석한다. `ok=(0, 1)`에서 정상 출력 `true`·`false`를 사용하고 stdout·stderr가 모두 빈 exit 1만 미설정(`false`)으로 처리한다. 설정 오류·Git 실패·마감은 해당 목록의 판정 불가로 처리한다. 비-Git 프로젝트는 subprocess 없이 `false`를 쓴다. 조회에는 기존 Git 환경과 호출자의 남은 마감을 쓰고, 같은 관측 경계 안에서는 모든 파일과 카드에 값을 재사용한다. 봉인·게시 재검증은 해당 경계에서 다시 읽는다. recall의 최종 경계는 요청에서 한 번 관측한 Git 옵션을 공유하고 reader seal·head·checkout·원문을 재확인한다. 유효값도 정책 digest에 넣어 배열이 그대로인 T34의 변경을 감지한다.

경로 객체는 열린 root 아래 실제 디렉터리 엔트리의 철자로 확인한다. no-follow component walk와 법적 상대 경로 검증을 경로 문자열 매칭보다 앞에 둔다. 호출자가 가진 철자와 열거된 철자가 다르면 해당 파일 시스템의 이름 동치 후보에서 같은 부모의 엔트리 하나를 찾고 로컬 fd·inode·현재 dev로 확인한다. 확인한 실제 철자를 매칭·영속 표기의 기준으로 쓴다. inode 일치만으로 서로 다른 hardlink 이름을 합치지 않는다. symlink·`..`·루트 밖·장치 경계·모호한 alias는 원문 입장과 recall 모두 거부한다. `core.ignorecase=false`로 둔 대소문자 무시 FS에서도 별칭 표기만 바꿔 제외를 우회할 수 없다. 대소문자를 구분하는 FS에서 `A.md`와 `a.md`가 둘 다 실재하면 별도 경로다.

NFC/NFD는 파일 시스템이 하나의 이름으로 확인해 줄 때만 동일한 엔트리로 해석한다. 모든 경로·패턴에 일괄 NFC 변환을 하면 NFD·NFC를 구별하는 FS에서 원문이 합쳐진다. 매칭 입력은 실제 경로의 Git 표기와 일치시킨다. macOS의 `core.precomposeunicode` on/off에서 Git의 경로 표기에 차이가 생기면 그 표현을 어댑터에 반영한다. alias 해석 결과가 달라지면 cache 서명과 증명을 무효화한다. 재부팅 간 영속 inode·경로·기록은 `st_dev` 차이만으로 지우지 않는다.

### 번들링·검증 경계

- [PyPI 1.1.1 sdist](https://pypi.org/project/pathspec/1.1.1/#files) SHA-256 `17db5ecd524104a120e173814c90367a96a98d07c45b2e10c2f3919fff91bf5a`, [upstream v1.1.1](https://github.com/cpburnz/python-pathspec/tree/v1.1.1) 커밋 `ecf71a99ca739479d450b9830f43416ea0c519c7`. sdist의 `pathspec/`을 `memvane/_vendor/pathspec/`에 두고 원본 `LICENSE`와 출처·해시·변경 목록을 담은 `NOTICE`를 함께 배포한다. sdist의 `Requires-Python: >=3.9`를 확인한다.
- upstream은 패키지 내부에서 `from pathspec…` 절대 import를 쓴다. 번들에서는 재현 가능한 도구로 그 import 접두사만 `memvane._vendor.pathspec`로 치환한다. `sys.path`·`sys.modules` 전역 별칭으로 설치된 다른 패키지를 가리지 않는다. 번들에서 선택 모듈 `re2`·`hyperscan` probe가 일어나는지도 검사하고 필요할 때만 lazy import가 되도록 최소 수정한다. 그 외 원본 파일은 그대로 두고, 동치 시험을 위한 수정은 분리해서 기록한다.
- MPL-2.0은 해당 파일 단위로 적용한다. 배포한 covered 파일과 수정본의 대응 소스를 MPL-2.0으로 제공하고 통지·저작권 표시를 유지한다. MemVane MIT 파일과 별도다. bundle NOTICE에는 배포 태그에서 대응 소스를 찾는 방법을 넣는다. [MPL 2.0 본문](https://www.mozilla.org/MPL/2.0/)
- `tests/structure/context-map.json`에서 `memvane/_vendor/pathspec/`를 외부 소스 prefix로 분류한다. 제품 rank·도메인에는 넣지 않는다. `structure_guard.py`·`v1_guard.py`의 제품 import 그래프·G4 줄 수·G5 필수 파일과 품질 지표에서 이 경로만 제외한다. settings 어댑터 한 곳에서만 vendor를 import하도록 검사하고, `hook_import_graph`의 지연 import와 `import_all`의 Python 3.9 smoke를 유지한다. `ruff.toml`의 `extend-exclude`와 `scripts/code_quality.mjs`의 jscpd `--ignore`에 정확한 prefix만 넣고 Ruff complexity의 적용도 확인한다.
- `scripts/affected_tests.mjs`에서는 미분류 `memvane/` 전체 선택보다 앞에서 이 prefix를 settings 영향으로 보낸다. matcher 동치 시험, settings 제품 runner, 구조·hook import·manifest·릴리스 smoke guard를 직접 선택한다. `affected-tests.test.mjs`에서 vendor 파일 단독 변경의 계획과 어댑터 변경의 기존 도메인 역참조를 각각 단정한다.
- `tests/memvane-naming-guard.test.mjs`의 제품 명칭 검사에서 이 upstream 경로만 제외한다. `test-timing.test.mjs`의 load-scale 금지 검사와 `tests/structure/release-smoke.test.mjs`의 금지 import·비공개 이름 검사는 vendor까지 유지한다. `tests/oss-launch-readiness.test.mjs`의 공개 문서 계약은 기존대로 적용하고, 라이선스·NOTICE와 번들 포함은 manifest/릴리스 파일 트리 검사에서 확인한다. vendor 업데이트가 구조·실행·배포 검사에서 모두 빠지는 포괄 예외는 두지 않는다.
- host manifest는 [릴리스 계약](contexts/release.md)에 따른다. 경로별 manifest나 복사 목록이 있는 번들은 vendor·LICENSE·NOTICE를 포함시키고, provider 전용 attestation SHA 목록은 목적에 따라 분리한다. 출시 smoke의 파일 트리 해시(`scripts/release_smoke.py`)에는 vendor의 추적 파일과 라이선스가 들어가야 한다. Claude Code·Codex·Hermes·Antigravity의 실제 설치 번들에서 vendor import와 파일 포함을 확인한다.
- no-op 정책은 vendor를 import하지 않는다. matcher는 필요 시 lazy import한다. 정규식은 프로세스 내 제한된 cache에 순서·중복을 보존한 패턴과 Git 비교 옵션·matcher 버전으로 저장한다. 시점이 중요한 alias·raw proof는 조회/작업 단위에서만 재사용한다. 합성 환경의 시스템 Python 3.9.6 한 번 측정은 import 61.01ms, 100개 compile 2.76ms였다. 실제 호스트에서는 cold/warm·낮은 hook 잔여 예산·큰 배열·실패 입력으로 별도 측정하고 cache를 세대 또는 디스크 간에 공유하지 않는다.
- 직접 구현은 Git wildmatch와 Unicode·Git 버전 차이를 모두 유지해야 한다. 런타임 `git check-ignore` 호출은 정확한 대조 도구지만 설정 배열을 위한 임시 저장소와 subprocess·Git config 격리가 필요하며 비-Git 프로젝트와 hook 예산에 부담이 있다. vendoring은 API를 프로세스 안에서 재사용하고 차이만 시험으로 관리한다. 그 차이가 좁은 보정으로 해결되는지는 구현 전 Git 대조 spike로 확인한다.

## 기존 항목의 해석과 discovery 기준선

배열의 값·순서·설정 파일을 그대로 유지한다. `build`는 `rebuild`의 부모 경로 일부에도 맞던 값이지만 Git ignore에서는 이름이 정확히 `build`인 요소만 맞는다. `docs/a.md`는 루트 기준 개별 파일을 제외하고 `build/`는 모든 깊이에서 이름이 정확히 `build`인 디렉터리를 제외한다. 이때 위키 생성과 편집 캡처의 포함 범위가 바뀌고, 위키 출력 경로로만 숨긴 카드도 원문 자격과 용량을 충족하면 돌아올 수 있다. [설정 안내](../settings.md#원문-제외-패턴) · [릴리스 노트](../release.md#1117-release-note)

1. **발견 cursor는 스캔 최적화다.** 현재 스키마의 private cursor가 같은 프로젝트·collection 귀속과 진행점을 증명하면 기존 diff와 pending을 사용한다. 누락·손상(JSON, 모드, 소유권, 귀속 포함)·다른 스키마·누락된 관측 회차·진행점 또는 현재 정책 digest 불일치이면 이번 완전한 허용 raw 관측의 모든 원문을 다시 발견한다(Watchman fresh-instance 방식). v1 cursor의 SHA·pending·spent grants, 출시 reader seal·head membership은 인계 증거로 쓰지 않는다. 연속 회차에서 writer가 본 base→새 head의 정상 진전과 누락된 회차를 구분한다. base가 현재 head에 뒤처졌어도 그 사이 관측을 같은 회차에서 증명할 수 없으면 전체 발견으로 간다. 현재 cursor에는 현재 정책의 `policyDigest`를 함께 기록한다. 정책 변경 시에는 이전 cursor가 같은 SHA를 기억해도 새로 포함된 원문을 전체 발견으로 확인한다. 처음 설치는 기존 `activate_origin_selection → seed_source_snapshot`으로 **현재 스키마**의 최적화 cursor를 쓸 수 있다. 그 초기 seed도 추출 영수증을 만들지 않는다.
2. **관측과 cursor 쓰기를 분리한다.** 허용 관측과 grant가 유효하면 cursor를 읽거나 쓸 수 없는 회차에도 원장 조회·무료 정산·작업 등록은 진행한다. cursor의 보관·교체 시도는 grant·큐의 정확성과 분리한다. 현재의 공용 discovery lock이 실제 grant 작업으로 경합하면 관측과 게시만 진행하고 해당 grant는 잠금이 풀린 뒤 full 모드로 소비한다. grant·큐·원장의 기존 잠금·검증은 그대로 적용한다. 읽을 수 있는 손상본은 `<cursor>.damaged-<sha256>` 이름에 0600 no-replace 보관하고, 동일 바이트는 기존 보관본을 대조해 재사용한다. 보관할 수 없는 항목은 몸체를 따라 열거나 삭제하지 않고 그대로 둔다. 보관 또는 교체 실패를 기록하고 cursor 쓰기만 다음 정상 pass에서 재시도한다. cursor 보관·쓰기 오류만으로 별도 wake를 만들지 않는다. 기존 queue와 grant writer는 유지한다. grant를 읽거나 사용한 grant의 소비를 durable하게 확정할 수 없는 저장 장애에서는 새 유료 dispatch가 0이다. 원장이나 큐 자체가 읽기 불가이면 그 회차의 유료 호출은 0이며 정상적인 권한·저장 복구 뒤 진행한다.
3. **정산 영수증이 추출을 재사용한다.** 현재 허용 원문마다 완전 스캔의 SHA·바이트 길이로 `(collection, 정규화 원문 키, sha256, size)` 조회 후보를 만든다. 실제 원문의 안정 읽기와 정책·귀속 확인 뒤 현재 revision의 결과 영수증이나 검증 카드를 적용한다(Bazel action cache 방식). 파일 시스템이 같은 실제 경로임을 증명한 별칭만 합치고, collection·다른 프로젝트 DB 사이에는 증거를 공유하지 않는다.
4. **비용과 배치.** 업그레이드 첫 완전 스캔은 기존 배열이 같아도 현재 허용 원문 전부를 발견한다. 출시 완료 큐·cursor·refresh나 삭제 기록에서 결과 영수증을 소급 생성하지 않는다. 영수증·현 verified와 별도 기존 무료 증거가 없는 적격 원문은 기본 추출 1회를 입장시킨다. 정상 전송·fallback·분할·partial 흐름의 비용과 중단 후 추가 발송은 별도로 센다. Cursor 교체가 계속 실패하는 경우에도 기존 원장의 배치 진행 위치가 전진한다. 완전 관측이 없는 pass는 이 위치를 쓰지 않고 N9 게시 규칙을 적용한다.
5. **설정 저장과 관측.** 대시보드는 기존 preview·설정 lock 검증 뒤 저장한다. 설정 쓰기와 reader 재봉인은 discovery와 독립적으로 진행한다. `sync.profile.wikiDiscovery`와 대시보드 discovery 진단에는 `mode=delta|full|scan_unavailable`, `reason`(missing·schema·invalid·lagging·busy·raw_scan_unavailable 등), `rediscoveredRevisions`, `receiptHits`, `verifiedHits`, `pendingRevisions`, `cursorWrite=written|retry|not_needed`와 보관 결과를 남긴다. durable cursor에 접근할 수 없어도 해당 회차의 결과·이벤트에서 세는 값이다. 후보 수는 유료 사용량의 추정치이며 실제 추출·검수 호출 수는 각각의 기존 정산에서 집계한다.

### 추출 결과 영수증과 작업 정산

| 필드 | 계약 |
|---|---|
| kind·key | `source_extraction_result`, canonical JSON `[collection,projectRelativePath,sha256,size]`. 현재 선택된 pipeline DB 안에서 실제 raw root에 속하는 프로젝트 상대 POSIX 경로와 정확한 SHA-256·바이트 길이를 쓴다. 기존 `suppressions`의 `PRIMARY KEY(kind,key)`와 트랜잭션을 쓰며 DDL과 DB 버전은 유지한다. |
| body_hash | 읽은 원문 바이트의 SHA-256. key와 payload의 collection·경로·SHA·size와 교차 검증한다. 동일 위치의 A→B→A는 두 revision을 다시 발견할 수 있는 동안 두 행을 유지한다. |
| payload | `version`, `source={collection,path,sha256,size}`, `outcome`, `jobId`, `candidateCount`(한 job의 1차·수동 섹션·split 라운드를 통틀어 쓴 후보 ordinal 수). 실패 결과는 `reason`을 더한다. Git 프로젝트의 확인된 `blobOid={format,oid}`를 같은 행에 저장할 수 있다. 후보 본문·원문 원본이나 provider 응답 envelope·권한 토큰은 저장하지 않는다. |
| 완료 결과 | `cards_written`, `no_candidates`, `terminal_failure`, `interrupted`. 원문 revision의 일반 자동 source job을 무료 정산할 근거다. 결과에 맞는 현 카드/verify/publish intent가 있으면 기존 코드가 끝낸다. 이미 종결된 카드의 병합·삭제는 해당 revision을 다시 만드는 근거가 되지 않는다. |
| 정책 거절 결과 | `target_excluded`(writer가 대상 카드의 제외 원문 때문에 거절), `source_excluded_after_extract`(추출 뒤 선택 route가 바뀌어 남은 후보를 쓰지 못함, 주로 원문 제외). 완료 결과와 같이 그 revision의 결과다. 동일 revision의 자동 job은 카드를 쓰지 않고 끝나며, 제외를 풀어도 다시 열리지 않는다(J1·J2). 예외는 survivor refresh다. 그 원문을 함께 인용하던 공유 카드의 다른 원문이 지워지면 공유 카드 갱신을 위해 그 revision을 한 번 다시 추출한다(B1). |
| 쓰기/읽기 | 첫 유효 결과를 insert-if-absent한다. 이후 기존 행의 digest·payload와 원문 tuple을 대조한 CAS로 승인된 수동 결과만 반영한다. 같은 초·바이트라도 이벤트·job ID는 각자의 정산 키를 유지한다. 잘못된 키나 읽기 오류는 paid miss로 쓰지 않는다. 원장 전체가 읽기 불가이면 그 회차 유료 admission은 0이다. |
| 보존 | 기간이나 카드 수로 만료시키지 않는다. 모든 관련 view·branch에서 해당 revision의 부재를 증명하면 결과 행과 종결되지 않은 공유 슬롯을 정리한다. 카드 병합·삭제·필터 제외만으로 삭제하지 않는다. |

- **writer.** `_process_claimed_job → process_job_settled → _settle_claimed_source`가 일반 ACK·후보 0·정책 거절·초기 backfill의 공통 경계다. Stable read의 실제 tuple을 사용한다. 응답 뒤 원문이 바뀌면 응답은 이전 tuple에만 귀속한다. 후보·verify 입장의 기존 checkpoint 또는 정책 거절 상태를 durable하게 쓴 뒤 결과를 commit하고, 이후 `intake.settle_job`의 discovery/backfill ACK, claim 제거와 paid entry 정리를 한다. 미호출 정책 거절·예산 대기·cursor의 큐 delivery ACK는 결과 영수증을 만들지 않는다.
- **reader 및 무료 증명.** Discovery의 완전 스캔 SHA·size는 bulk 조회의 후보 키다. `_drain_once`·backfill은 현재 선택 route·collection 귀속, no-follow 안정 읽기의 실제 SHA·size, 현재 정책을 대조한 뒤에만 해당 revision의 무료 결과를 적용한다. 같은 회차에서 증명한 스캔의 안정 읽기 증거는 현재 capture/경로·파일 식별 증명과 함께 재사용한다. SQLite 정산 직전 현재 capture·정책·이벤트의 귀속을 재확인하고, 그 revision이 확인되지 않는 pending event는 닫지 않는다. `process_job`도 이미 큐에 있는 일, lifecycle·hook·backfill에서 같은 순서로 판단한다. 현재 검증 카드 hit는 실제 카드 이미지·정책·원문 일치와 refresh/deletion 규칙까지 확인한다. `supersession.recorded`, `pruned_revision`, verify suppression·discard admission의 기존 우선순위와 무료 종료는 그대로 병행한다. 태그의 기존 증거는 해당 guard에만 사용하며 영수증으로 소급 변환하지 않는다(U25).
- **정책이 작업을 막은 경우(J1).** 추출을 마친 revision의 후보를 정책이 막으면 그 결과를 정책 거절 영수증으로 남긴다. writer가 대상 카드의 제외 원문으로 거절하면 `target_excluded`, 쓰기 전 route 재확인(`recheck_publication`, 추출 직후의 `_check_extraction_attempt`)이 실패하고 그 시점 선택 route의 skipPaths가 원문을 제외하거나 앞 라운드가 이미 skipPaths 거절을 만났으면 `source_excluded_after_extract`다. 쓰지 않은 후보가 남아 있을 때 그 밖의 증명 변경(관계없는 규칙 변경, authority 변경)과 skipPaths 판정 자체의 실패는 영수증을 남기지 않고 예외만 내며, job은 main처럼 재시도한다(얼린 답이 있으면 그 답을 쓰고, 추출 직후 얼리기 전이면 다음 job이 다시 추출한다). 쓰지 않은 후보가 없으면(후보 0개이거나 모두 쓴 뒤) 쓰기 전 재확인 실패는 증명 변경의 종류와 무관하게 일반 결과(`no_candidates`, 앞 라운드가 쓴 뒤면 `cards_written`)를 남기고 그 revision을 닫는다(r7 P2-2, 후속). 영수증에는 후보 본문을 남기지 않는다. 그 revision의 영수증이 있으면 얼린 답이 없는 자동 compile job은 `admit_job`에서 카드를 쓰지 않고 `source_extraction_recorded`로 끝난다. 정책 거절 영수증(`target_excluded`·`source_excluded_after_extract`, `SOURCE_POLICY_OUTCOMES`)이 있으면 얼린 답을 가진 job(`continuing`·`admitted`: `CompileWork`·`CapacityWork`·backfill checkpoint)도 그 답을 실행하지 않고 같은 사유로 끝나며, 유료 split·재추출도 열지 않는다. 다만 그 원문을 함께 인용하던 공유 카드의 다른 원문이 지워지면, 삭제 job이 만든 survivor refresh(`forceRecompile`)는 공유 카드 갱신을 위해 그 revision을 한 번 다시 추출하고(얼린 답이 있으면 그 답으로 이어 쓴다) 영수증은 첫 결과 그대로 남는다(B1·R5-P2-3). 공동 원문 삭제라는 별도 사건이고 그 시점에는 제외가 풀려 있어 유지하는 예외다(사용자 결정, r7 P1). 다른 job의 일반 영수증에서는 결정 C대로 자기 답을 가진 job이 이어 쓴다. 근거: 해제 뒤의 무료 재생과 유료 재추출은 각각 대상 image 울타리·저장 답과 영수증의 대조·job 경계를 넘는 시도 키를 따로 둬야 했고, r4~r6 세 라운드 연속으로 그 경계에서 stale 덮어쓰기·삭제 카드 부활·유료 split이 재현됐다.
- **제외 해제(J2).** 제외를 풀어도 영수증의 결과를 다시 쓰지 않는다. 정책 거절 영수증은 그대로 그 revision의 결과이며, 같은 입력의 다음 event·lifecycle 7일 재진입은 발송 없이 `source_extraction_recorded`로 정산된다. 카드를 쓰지 않았으므로 그 event는 카드 freshness에서 resolve되지 않고 정산 기록으로 닫힌다. discovery(`settle_receipts`)도 정책 거절 영수증을 완료 결과와 같이 무료 정산한다.
- **카드가 돌아오는 경로.** 정책 거절 영수증의 카드는 원문의 다음 revision(새 영수증 행)이나 승인된 수동 재컴파일(같은 키의 결과 CAS 갱신)로 다시 만들어진다. 각각 유료 추출 1회다. 그 원문을 함께 인용하던 공유 카드는 다른 원문이 지워질 때 survivor refresh로도 갱신된다(유료 추출 1회, 영수증은 그대로). 사용자 안내는 `docs/settings.md`「원문 제외 패턴」, `skills/skip-paths/SKILL.md`, README에 한 문장씩 있다(T54).
- **수동 재컴파일.** `manual_requeue.enqueue_manual_recompile → _compile_record → append_compile_unless_open`의 승인된 `trigger=manual_recompile`과 해당 job의 `forceRecompile=True`를 함께 증명하면 자동 receipt·revision crash 상한을 건너뛴다. 기존 수동 job의 attempt 키·budget·전송·분할·권한·정책 검증은 유지한다. 내부 survivor refresh의 `forceRecompile`은 수동 입장을 얻지 못하고, 기록된 revision의 영수증 skip만 건너뛴다(아래 「forceRecompile writer」 표). 자동 재검수의 재생성 job(`_recheckRegeneration`)은 수동처럼 영수증·revision crash 상한을 건너뛰고 main의 `single_entry` 1회 상한을 따른다. 수동 성공의 카드/무후보 terminal 결과는 durable publish/verify 증거 뒤 동일 key의 결과를 CAS로 갱신하고 상세 사유와 이전 수동 job과의 경합은 기존 publisher의 CAS에서 판정한다. 수동 실패·거절은 기존 자동 결과를 덮어쓰지 않는다. 같은 job 재생은 기존 paid attempt 규칙에 따른다(T45).

### 발견과 무료 정산의 전진

완전한 raw 스캔으로 정렬 키를 만들고 receipt·활성 job·검사 예정 페이지의 카드/refresh 증거를 해당 키 집합으로 batch 조회한다. 키마다 `selected_compiled_revision_card`의 전체 이벤트·카드 순회를 반복하지 않는다. 페이지에서는 활성 job의 기존 진입점, 현재 검증 카드/기존 suppression·영수증의 무료 경로, 새 유료 후보를 분류한다. Stable read가 필요한 무료 후보를 처리하는 무료 경로는 source enqueue 상한(기본 50)에 들어가지 않는다. 활성 검수 행과 기대 카드 이미지·원문 tuple을 페이지 단위로 읽어 `proof_progress.reuse_source_revision`의 `awaiting_pending_verification`을 발송 전에 판정한다. discovery에서 확정할 수 없는 기존 guard는 같은 worker의 발송 전 확인을 무료 경로로 실행한다. job 전달이 필요하면 기존 큐 writer에 probe 전용 식별자를 주며, probe에는 발송 권한이 없다. 무료 종료와 기존 진행 인계는 paid grant·cap을 쓰지 않는다. 발송 필요가 증명된 키만 그 위치의 paid 후보가 되며 아직 입장하지 못했으면 앞서가지 않는다. Probe는 `supersession.mark_attempt`와 유료 진입 전에서 끝난다. 활성 probe를 재사용하고 확정한 무료 판정이나 paid 입장 필요를 기존 정산 경계에 남긴다. 검사 중인 키나 paid 입장 전의 키를 건너뛰지 않는다. 검수 상태가 현재와 같으면 기존 판정 증거를 재사용한다. `workerFreeKeys`와 `paidEnqueued`를 분리 집계한다(U27). 발견자의 `_append_unqueued → plan_enqueue`에는 검증된 무료 키를 전달하지 않는다. SQLite 안에서 활성 job과 경합해 이미 인계됐음을 확인한 키도 discovery의 paid cap에 포함하지 않는다. 일반 hook 큐의 cap 계약은 유지한다. Grant당 paid enqueue 1회·`MAX_PENDING`·기존 worker budget은 유지한다.

`pipeline_meta`의 프로젝트 scope·view/branch·collection 귀속·현재 정책에 묶인 full 모드 진행점 `{afterKey,endKey}`를 사용한다. 이는 scan cursor와 별도로 쓰는 **배치 진행 위치**다. View/branch 귀속별로 한 행만 유지한다. Retention은 완전한 ref·worktree 관측에서 그 branch ref가 사라졌고 어떤 checkout·활성 작업도 그 범위를 사용하지 않을 때 진행 행을 CAS로 삭제한다. 관측이 불완전하거나 ref가 재생성되면 보존한다. 이미 삭제한 범위가 다시 열리면 처음부터 스캔하고 기존 revision 영수증으로 정산한다(U28). Raw root나 정책이 달라지면 같은 행에 새 관측의 범위와 위치를 시작한다. 무료 정산이 durable하거나 job을 durable하게 전달/인계한 연속 prefix까지만 전진한다. 큐를 갱신하는 분기는 `source_queue.enqueue → plan_jobs`의 SQLite 경계에서 batch 위치도 반영한다. 무료 정산 분기는 원장 정산과 위치를 같은 트랜잭션에 commit하거나, 정산 증거를 재확인한 다음 CAS로 위치를 올린다. 전진 직전 프로세스 중단은 같은 key의 durable 결과나 활성 job을 확인하고 이어 간다. 상한에 걸린 첫 미등록 paid 키는 넘기지 않는다. 페이지 마감 전 마지막 commit된 키 다음부터 이어 가고, 증명 불가가 해당 키에 국한되면 진단으로 그 observation을 닫고 다음 키를 검사한다. `endKey`까지 끝나면 그 sweep을 종료한다. 코드가 기록한 sweep 뒤쪽이나 앞선 처리 구간에 생긴 키는 다음 sweep의 현재 관측에 들어간다. 무료 페이지에서 마감되면 아직 유료 batch를 쓰지 않은 accepted grant를 보존하고 기존 continuation을 사용한다. 유료 batch commit 이후에는 기존 규칙대로 grant를 소비한다. 무료 정산은 유효한 sync/compile wake에서 진행하며 paid grant를 소모하지 않는다. 새 grant가 없으면 미입장 유료 작업은 큐에 넣지 않는다. Cursor의 영구 쓰기 실패 하나로 앞쪽 무료 키나 미등록 tail을 매번 처음부터 처리하지 않는다(U14·U15·U26). 진행 행은 `afterKey`까지의 raw 관측 digest를 함께 둔다. 그 앞 구간의 원문이 추가·삭제·편집되면 진행점을 버리고 처음부터 관측한다. 뒤쪽 변경은 진행점을 유지한다(U26). 카드 증명은 store와 같은 적격 카드 집합 전체를 읽어야 성립한다. 읽지 못한 카드 하나가 원문을 옛 revision으로 인용할 수 있기 때문이다. 쓰는 중인 카드는 그 회차를 `retry`로 돌리고, 30초 마감은 그 회차의 카드 증명을 비워 worker의 무료 확인으로 넘긴다(U27).

### 중단과 정상 paid 작업을 구분하는 기준

Revision의 `paid_attempt` namespace `source-extract:<revisionKeyDigest>`는 **자동 추출의 중단 복구에서만** 사용하는 공유 슬롯이다. 기존 provider limit·transport 일정·budget 검사를 통과한 후 실제 provider 진입 직전에, 현재 원장 결과 및 살아 있는 claim을 같은 트랜잭션에서 재확인하고 기존 호출 key/단계·claim·paid 진입을 기록한다. 예약 뒤 실제 미발송을 writer가 확정하면 예약을 취소할 수 있고, 그 증거가 없으면 모호한 진입으로 센다. 현재 owner가 처리 중이거나 응답·생성/게시 자료가 durable하면 새 예약을 만들지 않고 기존 단계만 재생한다. 이전 owner가 종료됐고 `entered`에 해당하는 응답이나 현 결과가 durable하지 않음을 기존 claim 회수 규칙에서 증명했을 때만 그 **한 호출**의 재발송에 revision 공유 슬롯 1개를 쓴다. 발송 전에 종료됐는지 증명하지 못한 구간도 같은 슬롯으로 센다. 두 번째 모호한 종료에서 안전한 base checkpoint가 없으면 `interrupted` 결과로 종결한다. Base가 durable하고 split만 미결이면 split 단계만 실패 처리한다. 같은 job 안의 재진입은 main의 `segmentEntries`가 판정한다. 이 슬롯은 job·claim과 무관하게 이미 `entered`인 진입을 만난 provider 진입을 센다(`SourceResultsMixin._reserve_source_entry`, V3·A1). Trigger·새 job ID·cursor 초기화는 그 슬롯을 재설정하지 않는다. 완료 영수증이 있는 revision을 다시 추출하는 job(survivor refresh)에는 이 슬롯을 두지 않고 그 job의 attempt 상한만 적용한다.

`call_paid → _start_paid_attempt / track_paid_attempt`의 기존 job/엔진/scope 키는 정상 계약대로 유지한다. 회수로 job ID가 바뀌어도 아직 진행 중인 호출은 checkpoint가 가리킨 원래 key·단계·전송 횟수로 이어가며 새 재시도 예산을 부여하지 않는다. `note_transport_failure`가 반환을 30·120·600초 전송 retry 일정으로 원자 기록했다면 해당 응답은 처리된 실패다. 외부 과금 여부가 불명확한 timeout이라도 내구 기록이 있는 전송 실패는 중단 복구 슬롯을 쓰지 않는다. unknown-host fallback의 다음 engine, 정상 split의 `split:<partition>`, discard C5a·`partialCompile`의 검증된 다음 writer 단계는 각각 기존 admission·budget과 attempt 키로 진행한다. Partial은 해당 blocker 해소·카드/작업 진행 변경을 기존 증거로 확인한 경우에만 재개한다. 동일 writer 거절/동일 입력으로 진행이 멈춘 경우 추가 base/split 발송을 만들지 않고 그 작업의 기존 실패 결과로 정산한다. 이렇게 정상 단계들의 호출 수는 revision 전체 2회에 묶이지 않는다. 한 job 안의 엔진 변경·전송 segment·split은 main의 attempt 키별 상한(`segmentEntries` 2회 진입에서 terminal, split 기회 1회)을 따르고, 다른 job ID가 같은 revision에 다시 들어오는 중단 복구만 revision 전체에서 **추가 발송 1회 이하**로 더한다(T37·T41~T44·T48·H1·H2).

자동 compile base/split은 유계 기존 answer checkpoint 또는 후보 writer의 durable 완료/실패 증거를 먼저 기록하고 유료 응답을 소비한다. 성공한 base 답변을 checkpoint하기 전에 split을 시작하지 않는다. Split 기회는 job의 `CompileWork`에서 1회다(`begin_split`·`splitUsed`). 응답 없이 중단된 split은 다시 요청하지 않고 `split_over_budget`의 기존 `split_reason` 실패 경로로 원래 후보를 candidate writer에 넘긴다. 현재 원문·정책·대상·용량 가드를 통과한 원래 후보가 게시되면 정상 `cards_written`으로 정산하고 검수는 기존 경로에 맡긴다. Fallback 쓰기 증거 이전에 base checkpoint를 지우지 않는다(T48). 현재 `job_extraction.complete_extraction` 및 `split_over_budget`의 성공 뒤 `complete_attempt` 삭제는 해당 단계의 durable 인계와 **공유 슬롯을 보존한 경우**에만 실행한다. 최종 source ACK 전에는 결과 또는 이어서 쓸 durable 다음 단계가 있어야 한다. 공유 슬롯은 terminal 결과를 확인한 뒤 삭제할 수 있다. Verify의 `_obtain_verdict`와 dedup의 별도 유료 계약은 그대로 유지하며 자동 source 전용 paid key/정리 경로와 구분한다. 결함 지점마다 처리는 T37·T38·T48에 적는다.

### 영수증 삭제의 부재 증명

정리 단위는 **정규화 경로에 해당 revision이 남아 있는지**다. Writer는 안정 읽기 바이트에 Git blob 헤더를 붙여 저장소 object format의 OID를 계산한다. 영수증과 처리 중인 공유 슬롯에 OID를 기록하며 revision key는 유지한다. Git의 보호 범위는 로컬 branch(`refs/heads/*`), 로컬에 저장된 원격 추적 ref(`refs/remotes/*`), tag(`refs/tags/*`), `refs/stash`와 stash reflog의 모든 살아 있는 항목이다. Commit/tree 태그는 peel한 tree 경로를, blob 태그는 OID를 확인한다. Stash의 각 항목은 worktree tree와 index·untracked 부모 tree까지 읽는다. 일반 브랜치·HEAD reflog, 가져오지 않은 원격 ref, 그 밖의 임시 ref namespace는 범위에서 제외한다. 선택 HEAD, 연결 worktree의 detached HEAD, 등록 view·worktree의 index(충돌 단계 포함)와 untracked를 포함한 작업 트리도 확인한다. `LineageJudge`의 안전 Git 실행을 이용하고 카드 retire의 병합 예외는 적용하지 않는다. Writer는 CRLF가 있는 바이트에 LF로 바꾼 blob OID(`lfOid`)도 기록하므로 줄 끝 변환(`text`·`eol`·`core.autocrlf`)은 두 OID 대조로 판정한다. CRLF가 있는 영수증의 경로에 두 OID와 다른 일반 파일 blob이 tree나 index에 있으면, 그 blob의 단독 LF를 CRLF로 바꾼 바이트의 OID를 함께 대조한다. `text eol=crlf`·`core.eol=crlf`·`core.autocrlf=true`가 CRLF+LF 혼합 blob을 모두 CRLF로 checkout하는 경우다. 다른 범위에서 이미 보호된 영수증은 이 대조를 생략한다. 먼저 `cat-file --batch-check`로 크기를 읽어 B바이트 blob 중 B ≤ 영수증 크기 ≤ 2B인 것만 본문을 읽는다. 본문 읽기는 Git 호출당 2 MiB, 한 대조당 8 MiB까지다. 누락되거나 blob이 아닌 객체와 혼자 2 MiB를 넘는 blob의 영수증은 보존한다. 8 MiB에 밀린 blob의 영수증은 그 pass에서만 보존하고 다음 sweep에서 다시 대조한다. 따라서 크기가 고정된 입력이 매 sweep 같은 페이지를 보류시키지 않는다. 내용 자체를 바꾸는 속성(`filter`·`ident`·`working-tree-encoding`)이 tree 조상 `.gitattributes`나 현재 checkout의 `git check-attr`(작업 트리·`info/attributes`·전역·시스템 파일 포함)에 있으면 그 범위에서 경로가 있는 한 부재를 단정하지 않는다. Tree 대조는 저장소의 `core.ignorecase`·`core.precomposeunicode` 규칙으로 이름을 맞춘다. 작업 트리는 no-follow 안정 읽기의 SHA·크기로 비교한다. 비Git은 전체 연결 raw root와 작업 트리의 안정 읽기로만 확인한다(T39·T53).

- **페이지와 실행 상한.** Retention pass 전체에서 Git subprocess **최대 32회**, wall time **250ms에서 시작해 시간 초과 pass마다 두 배로 늘리는 적응 예산(`retention.sourceResultSeconds`, 상한 4초)**, 영수증 **최대 64행**, Git 객체 읽기 **호출당 최대 512개**를 배정한다. 모든 Git 호출과 파일 읽기에는 남은 시간을 적용한다. Ref·stash·worktree 목록은 페이지로 읽어 scope 이름과 실제 OID·작업 트리 식별자의 정렬된 manifest를 만든다. 동일 tree OID는 합친다. 한 배치는 root tree 최대 512개와 페이지의 모든 경로를 묶고, 깊이마다 필요한 디렉터리 객체를 `git cat-file --batch` 호출로 한 번씩 읽는다. 응답 헤더의 OID·type·크기를 순서대로 검증한다. 시간이나 응답 크기 한도에 닿으면 그 배치가 읽은 root tree 수의 절반으로 줄여 같은 위치에서 이어 간다. Git 호출 수 한도는 그 pass에서 tip 해석이나 앞 배치가 진전한 뒤라면 배치 크기를 유지한다. 한 pass의 첫 배치가 호출 수를 다 쓰면 root tree 수를 절반으로 줄인다. Root tree 하나로도 호출 수나 응답 크기 한도를 넘으면 바로 그 페이지를 미증명으로 보존하고 다음 페이지로 넘어간다. 경로는 tree 객체를 단계별로 직접 읽어 찾는다. 온전한 tree에 해당 이름이 없으면 그 아래 경로 전체의 부재가 증명되고, 중간 디렉터리가 없는 오래된 ref도 같은 방식으로 부재를 증명한다. 객체 누락·손상이나 잘린 응답은 미증명이다. Worktree에서는 `ls-files -s`를 경로 묶음별로 읽고 작업 트리 관측을 각각 이어간다. 입출력은 기존 bounded read 한도 안에서 처리한다.
- **Git 밖 프로젝트.** 프로젝트 root와 등록된 source root 전부에서 영수증 경로의 현재 파일을 SHA-256과 크기로 대조하고, 어디에도 같은 revision이 없을 때만 삭제한다. Source root를 모르면 판정하지 않는다. 관측 전후의 stat이 다르면 삭제하지 않고 다음 pass에 다시 본다. Root가 링크를 거치거나 Git 저장소 안에 있어 이 방식으로 증명할 수 없는 페이지는 보존하고 다음 페이지로 넘어간다.
- **회차 사이 진전.** 기존 `pipeline_meta`에 pipeline DB당 retention 진행 행 하나를 둔다. Manifest digest와 목록 위치, 현재 영수증 페이지의 상한·행 버전, immutable tree·index·작업 트리의 검사 및 재확인 위치를 쓴다. 영수증 페이지를 고정하고 마지막으로 확인한 연속 위치까지 CAS로 commit한다. Tip 쪽 필요 질의는 페이지의 서로 다른 경로 수와 tree 수의 곱이며, 같은 경로의 여러 revision은 OID 응답을 공유한다. 예산 종료나 중단 뒤에 같은 페이지의 위치부터 이어간다. 진행 행이 깨졌거나 DB·scope·페이지 귀속이 어긋나면 증거로 사용하지 않고 새 관측을 시작한다. 시간이나 읽기 한도에 닿는 배치는 더 작게 나누고 완료한 응답 prefix를 재사용한다. 단독으로 읽을 수 없는 scope·경로는 미증명 사유와 함께 관련 행을 보존하고 다음 영수증 페이지를 진행한다. `receiptRetention`에 `observation_over_budget`·미증명 사유·tip/worktree 수·완료 위치를 구분해 남긴다. 안정적이고 읽을 수 있는 경우 매 pass가 목록·검사·재확인 중 적어도 한 단위를 마치므로 ref와 영수증 총수는 pass 횟수만 늘린다. 완료 페이지의 증거를 비우고 다음 페이지로 전진한다. Sweep 시작에 행 상한을 두어 중간 삽입이 현재 페이지를 밀어내지 않게 한다(T50·T51).

- **삭제 전 재확인.** 현재 manifest 전체 digest와 검사한 digest를 대조하고 index·작업 트리 증거가 같은지 확인한다. 재확인도 페이지와 위치를 보존하며 해당 행의 모든 scope가 끝난 뒤에만 삭제할 수 있다. Ref가 추가·변경되거나 index·작업 트리가 바뀌면 새 scope와 변경 관측을 검사에 넣는다. 그대로인 immutable tree 관측은 OID·경로별로 재사용한다. 최종 적용 전에 변경·미확인이 있거나 활성 revision 작업이 있으면 삭제하지 않는다. `retention.maintain → prune_suppressions`는 검증한 범위의 현재 digest와 행의 key·`updated_ns`·hash·payload를 commit 직전에 다시 비교하고 CAS한다. 보호 범위 어디에도 동일 revision이 없을 때만 결과와 고아 paid 슬롯을 지운다. 기간·카드 삭제·불완전 스캔은 부재 증거에서 제외한다. 최종 Git 관측 뒤 SQLite commit 전에는 외부 ref/index/checkout이 변할 수 있다. 이 창에서 같은 revision이 돌아오면 이미 지운 영수증을 복원하지 못해 일반 첫 발견 비용이 revision당 최대 1/1 든다. 다음 pass는 새 영수증으로 정산한다(T39·T50·T51·T53).

### 출시 원장 공유와 지원 범위

v1.1.16의 `pipeline/schema.py`에 kind 값 CHECK가 없고 `PipelineStore._validate_schema / _init_or_validate`는 app ID·user version만 확인한다. `decisions.set_suppression`의 `SUPPRESSION_KINDS`는 **그 setter의 쓰기 검증**이다. 출시 setter로 새 kind를 입력하면 거절되지만, 출시 worker가 새 행을 읽어 열거나 다른 kind를 쓰는 데에는 영향을 주지 않는다. 출시 `summary._table`은 알려진 kind 초기값에 `group_counts` 결과를 더한다. 출시 `retention.maintain`의 `suppression_batch`는 새 행도 페이지에 포함한다. `source_gone`과 `_obsolete_progress`가 새 kind에 대해 false이므로 삭제하지 않는다. 기존 paid attempt의 새 prefix도 출시 `_PAID_JOB`에 맞지 않아 만료되지 않는다. 직접 DELETE 경로는 각자의 기존 kind를 지정한다. 따라서 원장 공유가 곧 구 worker의 영수증 적용을 뜻하지 않는다(U21·U22).

태그와 현재 `wiki_discovery._paths`는 같은 파일을 가리킨다. v1.1.16의 `_validate_state`는 다른 schema를 `state_corrupt`로 거절한다. 현→구로 실행한 태그 discovery는 현재 cursor를 소비하지 못하고 기존 blocked 규칙에 따라 해당 회차 grant를 닫는다. 이미 큐에 들어간 job은 별도 compile worker가 실행할 수 있다. 구 worker는 새 영수증 검사 없이 기존 비용 정책을 적용한다. 구→현은 새 worker가 v1 cursor를 버리고 첫 완전 스캔을 사용한다. 현→구→현의 혼재도 행 보존을 시험한다. 두 버전 동시 실행 및 롤백 후 과금 상한은 지원 계약의 범위 밖이다. 구 worker 호출을 막기 위해 공용 DB 포맷이나 출시 코드를 수정하지 않는다.

### 원문 관측 불완전 시 게시(N9)

`prove_raw_policy_for_publication → store.api.head_same(policy_only=True)`는 스캔에서 capture한 **현재 skip 정책**과 store writer의 재관측만 비교한다. 일반 `head_same`의 HEAD·digest·정상 관측 동등성 비교는 유지한다. 실제 정책 또는 capture 경합이 생긴 stage는 폐기하고 새 관측으로 다시 준비한다. 안정된 정책의 한도 초과·읽기 실패 회차는 raw discovery·부재 증명·유료 입장에 사용하지 않는다.

1. **manifest의 source 입력.** 완전 스캔이면 기존 `put_source_fingerprints`를 쓴다. 불완전 스캔이면 writer가 pin한 **같은 view의 직전 head** source membership을 carry 한다. `read_view_baseline`의 `{path,observation_id}`를 `s_source_observations → s_source_content`로 검증한다. worktree·branch·경로·SHA·size·tracked state·observed binding이 증명된 **기존 observation ID 자체**를 store 내부 carry 입력으로 넘긴다. `_derive`는 이를 기존 present revision으로 비교하고, `_rows_source_objects`와 source delta 작성기는 이미 있는 observation ID를 재사용한다. 예전 fingerprint row의 별도 retention에 의존하거나 새 fingerprint·scan ID·trust를 쓰지 않는다. FTS와 vector coverage도 같은 적격 집합을 사용한다. Stage에는 기존 source delta와 source digest로 기록하고 `_rows_publish`에서 기존 base-head CAS와 현재 관측 검증을 적용한다. 현재 제외 경로는 `_derive`에서 source와 카드 적격성에서 제외한다.
2. **기존 카드와 새 카드.** 현재 정책상 허용되고 기존 카드 바이트·trust가 일치하는 compiled verified는 그 인용의 관측을 carry 하여 `_card`의 raw membership 요건을 계속 충족한다. Recall은 Selector·capture 전과 반환 직전에 현재 파일과 인용의 live SHA·size·route·정책을 검사한다. 바뀌거나 없어졌거나 제외된 원문의 카드가 carry만으로 통과하지 못한다. 직전 head에 필요한 source가 없다면(새 view, 처음 보는 인용, 앞선 정책에서 걸러졌던 인용) 다른 view의 증거를 옮기지 않는다. 같은 view의 기존 attestation 인용을 독립 no-follow 안정 읽기로 다시 증명할 수 있으면 그 경로만 관측으로 추가한다. 전체 raw 스캔을 대신할 발견 근거로는 쓰지 않는다. 아직 증명하지 못한 카드만 해당 pass의 적격 후보에서 뺀다. 제한된 재확인은 기존 stage 배치·deadline에 맞춰 진행하고 완료 단위를 stage에 기록한다. 재확인하지 못한 개별 후보가 기존 carry 집합의 게시를 지연시키지 않는다. 새/변경 카드의 정상 ingest는 이어가되 기존 증거와 현재 검증 없이 compiled trust를 승격하지 않는다.
3. **결과.** 크기 초과·읽기 실패가 이어져도 현재 정책으로 각각의 commit 뒤 위키 stage를 게시한다. 원문 관측이 있던 같은 view의 허용 verified 카드에 대해서는 U23·U24의 membership 1·recall 1을 유지한다. 적격하지 않은 카드나 증거 없는 view는 각자의 0으로 수렴하고 기존 verified 카드를 함께 떨어뜨리지 않는다. 다음 동일 pass는 carry한 관측과 카드가 같으면 변경 없음이다. 이 carry는 게시·recall에만 사용하며 discovery cursor 판정, receipt 적중, 새 유료 작업이나 원문 삭제 증명이 아니다. 출시 head에서 carry하는 경우에도 출시 digest나 seal을 사용하는 예외 분기는 없다. 현재 정책·head를 재검증하는 stage 마지막 검사를 유지한다(T24·U23·U24).

## 상태 조합표

### 판정과 쓰기 경계

1. **스냅샷과 재비교.** matcher 버전·원문 루트·순서 있는 main/로컬 패턴·Git 비교 옵션을 한 입력으로 만들고 기존 `skip_digest`·stage의 `scan_digest`·fill job identity의 입력으로 쓴다. 설정 자체는 기존 route가 봉인한다. 함께 관측한 capture·ref·HEAD·index·스캔·base head를 게시 직전에 재비교한다. 제품 writer는 공유 잠금 순서에서 마지막 증명을 확인한다. 외부 Git·수동 파일 편집이 그 뒤에 경합하면 recall이 live proof와 대조해 숨기고 다음 sync가 head를 교체한다. 요청 수락 직전과 반환 직전을 검사한다. 이미 발송한 요청은 설정 편집으로 회수할 수 없다.
2. **정책과 유료 정산.** enqueue/claim, 모델 수락 전, 게시 직전은 같은 정책을 평가한다. 아직 발송하지 못한 일은 기존 pending으로 반환하고 영수증을 쓰지 않는다. 이미 추출한 동일 revision이 제외로 끝나면 T06·T07의 정책 거절 결과를 기록하고 그 revision을 닫는다(J1). 미호출 검수는 `source_folder_excluded`로 닫고 허용된 현재 generated 세대는 `review_reload`로 재개한다. 기존 paid verify pass의 `verify_jobs.payload_json._verdict` 및 `publish_held` 재생은 유지한다.
3. **제외 해제와 재발견.** 현재 cursor diff에서 신규·변경 및 새로 포함된 경로를 찾는다. 미사용 cursor에서는 현재 허용 전체를 찾는다. active source job이나 pending refresh를 재사용하고, 완료 영수증이나 검증 카드가 있는 revision을 무료 정산한다. 정책 거절 결과는 현재 정책·대상 관측에 따라 무료 정리한다. 현재 정책에서 미시도인 대상 복귀 S22는 C의 live 이미지·인용·revision으로 증명한 기존 경로를 사용한다.
4. **발견·회수 경계.** 새 writer가 이미 본 제외 동안에는 최신 미해결 event를 기존 `pending`에 두고, 없으면 기존 refresh writer로 1건을 만든다. claim이 있으면 기존 반환 경로와 `pendingRefresh`를 사용한다. 특정 대상 C로 막힌 작업은 기존 source job의 `targetPath`에 검증한 대상을 보존하고 같은 행을 반환한다. 이벤트만 있든 큐까지 있든 현재 원문과 그 대상의 인용을 검사해 제외된 동안 idle·discovery·claim 모두 runnable에서 뺀다. 따라서 제외를 관측한 sync 없이 설정을 다시 풀어도 이미 남겨 둔 작업을 한 번 소비한다.
5. **작업 ID와 멱등성.** 현재 열린 `pending` event를 입장시키고, 없는 경우 기존 writer로 신규 event를 기록한다. 대상 복귀(S22)는 view·B의 revision·C의 검증한 카드 경로와 SHA·이전 대상 정산 event ID를 사용한다. 작업 ID가 바뀌어도 paid entry와 결과 영수증의 키는 같은 원문 revision이다. S31처럼 재제외가 미시도면 다시 재개하고, 이미 추출을 끝낸 revision은 해제 뒤에도 영수증으로 닫힌다(J2). 활성 job과 durable delivery의 ACK는 의도한 큐 진행만 보증한다.
6. **현재 관측과 cursor.** 정상 diff는 제외·판정 불가인 경로의 앞선 SHA와 pending을 동결할 수 있다. full 모드는 현재 허용 경로만 발견하고, 제외·불확실 경로의 본문을 읽지 않는다. 어떤 모드에서도 이번 관측에 경로가 빠진 사실만으로 삭제하지 않는다. 부재는 별도로 증명한다. 해제 후 기존 결과는 영수증이나 현 카드로 확인하며 제외 기간의 실제 새 revision만 새 비용을 낸다.
7. **가시성과 쓰기 경계.** `schema3_sources → _publish_schema3_view → _after_sync → drain_after_sync`가 허용 관측, 고정 대상 판정에 필요한 동일 route·checkout의 정책 증명과 스캔 완료 여부를 호출 메모리로 전달한다. 스캔 신뢰를 잃으면 이전 snapshot과 pending을 전진시키지 않는다. publisher와 discovery는 기존 stage/head proof를 재확인하고, `_state_doc`가 기존 `rawSnapshot`·`pending`·`baseGen`을 한 번에 교체한다. 이전 SHA를 stage의 현 원문 증명으로 올리지 않는다. head 게시 뒤 snapshot 쓰기 전 중단되면 다음 sync는 전체 발견과 원장 정산으로 수렴한다. N9 carry는 이 원장 정산의 입력이 아니다. 설정 저장 후 wake 유실은 다음 sync 또는 기존 reader 재봉인 wake가 회수한다. 인용 하나라도 제외면 FTS·semantic·Selector·새 capture·최종 반환에서 숨긴다. 허용 카드의 live 원문 증명은 refresh event 상태와 별개로 유지한다. 앞서 저장된 학습 사례의 teacher 재사용은 별도 범위다(T29).
8. **정책 적용 버전.** 새 정책의 해시 domain으로 stage/head/fill을 증명한다. 기존 정책 해시로 준비한 stage와 fill은 누락된 작업을 재사용하지 않고 현 규칙으로 다시 준비한다. 기존 카드의 내용과 인용 원문은 현재 바이트와 trust 증명으로 평가한다.

S15의 fixture는 인용 경로가 증명된 `legacy_verified`에 현재 바이트가 맞지 않는 경우다. 기록한 경로가 실제로 없으면 원문 삭제·브랜치 보류의 기존 증명을 쓴다. 파싱 가능한 인용 경로가 전혀 없는 이미지는 검증 카드로 인정할 수 없으므로 S15 입력으로 쓰지 않는다. 처리 단위는 기존 최대 64행 stage 페이지와 검수 행 1개다. 검사가 그 단위를 완료하기 전에 마감되면 그 단위의 commit을 생략하고 다음 fresh owner 회차에서 같은 단위부터 재개한다(T16).

기존 테이블과 파일에 다음 계약을 둔다. 현재 discovery `schema` 태그는 전환 전 개발 cursor와 구분한다. DB의 DDL은 유지한다.

| 기존 저장 위치와 키 | writer → reader 계약 |
|---|---|
| store의 `s_stage_jobs.scan_digest`, 세대 `skip_digest`, fill job ID | `view_rows._rows_prepare / _rows_publish`와 fill writer가 기존 칸에 새 입력의 해시를 남긴다. `head_same`·publish·fill 재개가 이 증명을 요구한다. 기존 abandon 및 정리 절차는 다시 쓸 수 없는 stage에 적용한다. |
| `refresh_events`, source 큐, `lifecycle.refreshed` | 기존 writer로 기록한다. 발견자는 event ID를 상태 전체에서 조회하고 recovery·claim은 source·target 자격으로 실행을 결정한다. 실행 중인 작업은 기존 ID로 종결한다. 이전 정산 사유나 큐 완료 상태만으로 유료 여부를 정하지 않는다. |
| `verify_jobs.payload_json._verdict`·`pending_blob`, 기존 `publish_held`, 게시 txn | verify worker가 먼저 판정을 commit한다. `review_reload`·publish recovery는 같은 이미지와 세대에 기록된 판정만 현재 정책으로 소비한다. |
| discovery `memvane-wiki-discovery-v3` | writer는 같은 전달 경로의 `_state_doc → _write`. 유효한 `rawSnapshot`·`pending`·`baseGen`·`policyDigest`·`spentGrants`만 diff 최적화에 쓴다. stale·무효 cursor를 읽으면 현재 raw 관측과 원장으로 재발견한다. |
| `suppressions`, `pipeline_meta` | `source_extraction_result`와 기존 paid attempt의 추가 발송 슬롯을 사용한다. `pipeline_meta`는 full 모드 배치 위치를 저장한다. |

### 카드 용량과 단계적 게시

한 번의 스캔으로 확보한 안전한 전체 카드 목록을 용량 산정과 manifest 선택에 함께 쓴다. `MAX_MEMBERS`(20,000장), `MAX_WIKI_BYTES`(64MiB)는 **manifest의 전체 member**에 적용한다. 원문 제외로 검색에서 숨긴 카드, 미검수 카드, trust 증거가 없는 카드도 manifest에 들어가면 개수와 바이트를 센다. `capacity.admission`의 90% 문턱과 store `_derive`의 하드 한도는 같은 view·base head·파일 목록·바이트 증명을 사용한다. FTS/semantic 후보 수는 별도 표시한다.

설정은 즉시 적용한다. 안전하게 다시 관측된 기존 head 카드를 먼저, 나머지를 위키 상대 경로의 바이트 순서로 선택한다. 한도를 넘기는 카드는 건너뛰고 다음 카드를 검사한다. 스캔이 끝나면 한도 이내의 manifest를 게시하고, 빠진 카드는 디스크에 둔다. 빠진 카드는 현 회차에서 용량 미선택으로 종결하며 카드 job·별도 재시도 wake를 만들지 않는다. 다음 스캔에서 실제 용량이 생기면 같은 순서로 남은 카드를 단계적으로 포함한다. 예를 들어 기존 lifecycle이 불필요한 원문의 카드를 보관·제거하면 빈자리가 생긴다. 검색에서 더 숨기는 동작은 전체 member 용량을 줄이지 않는다. 카드가 한도 자체보다 커서 어느 회차에도 맞지 않으면 파일을 보존하고 용량 진단을 표시한다.

로그와 대시보드는 전체와 게시·미선택 각각의 개수·바이트, 다시 공개할 수 있는 카드 수·바이트와 하드 한도를 표시한다. 재삽입은 기존 live 증명을 쓰며 유료 검수를 새로 요구하지 않는다. overflow 중에는 새 카드나 순증가를 입장시키지 않고 기존 바이트 이내의 교체를 허용한다. `proof_progress`의 무료 재사용은 이 차단보다 먼저 실행한다. 같은 목록으로 다시 sync하면 동일한 집합으로 변경 없음에 도달한다(S23·S24).

대시보드 위키 목록은 파일 메타데이터로 용량을 집계한다. 모든 카드가 한도에 들어가면 그 집계를 바로 반환하고, 한도를 넘으면 기존 head의 카드 목록을 조회해 우선순위를 적용한다.

### 표 읽는 법

- 비용은 합성 fixture의 **추출/검수** 유료 호출 수다. 별도 명시가 없으면 사건 직전부터 회복 회차와 한 번 더 실행한 뒤까지의 신규 호출을 합산한다. 발견·재개 fixture에는 기존 accepted discovery grant를 제공하고, 모의 모델은 유효 후보 1장과 판정 `pass`를 반환한다. 모델에 전송되기 전에 중단된 호출은 0이다. T52는 전달 전 오류와 일시 실패를 포함한 전송 시도 수도 유료 호출과 별도로 센다. 이미 진행 중인 호출은 T행에서 따로 센다. 기존 capture의 teacher 비용은 이 두 수에 포함되지 않으며 T29에서 별도로 센다.
- **색인**은 원문 membership과 이에 의존하는 위키 적격 후보를 가리킨다. **recall 가능**은 질의가 적중하고 기존 SHA/길이·view·검수 증명까지 일치하는 fixture에서의 후보다. 색인 head 교체 전에도 live 정책에서 제외된 내용은 반환하지 않는다. 지속 중인 정당한 lifecycle 보류와 달리 정책 제외는 처리 완료 상태이며 같은 입력에서 반복 wake·과금을 일으키지 않는다.
- S행은 원문·카드 이력을 고정한다. T행은 쓰기 중단 또는 관측 경합을 삽입한다. U행은 업그레이드·전체 발견과 출시 혼재의 경계를 검증한다. 대표 조합은 위험이 달라지는 상태를 분리하고, 중복 조합은 불변 규칙(동일 정책·receipt·종료 상태)을 재사용한다. 예컨대 계속 포함·현재 verified·설정 무관 편집은 T03에서도 S10의 0/0과 후보 1을 유지한다.

### 원문·카드 이력 (31칸)

| 칸 | 원문·시점과 기존 이력 | 색인·recall 및 큐·카드 수렴 | 추출/검수 |
|---|---|---|---|
| S01 | 새 제외 파일 A, 카드 없음. 같은 디렉터리 B는 계속 포함, verified 1장 | A membership 0, 큐·카드 0. B membership·후보 각 1, 기존 카드 그대로 | 0/0 |
| S02 | 새 제외 파일 A에 verified 1장 | A membership 0, 후보 0. 카드·세대 1개 보존, 활성 refresh/review 0 | 0/0 |
| S03 | 새 제외 경로가 디렉터리, 자손 A·B, 자손 verified 2장, 경계 `build-old/c.md` verified 1장 | 자손 membership·후보 각 0, 카드 2장 보존. 경계 membership·후보 각 1 | 0/0 |
| S04 | `build/` 아래 파일의 부정 규칙 추가, 기존부터 제외, 카드는 없음 | 상위 제외 유지. membership·후보·큐·카드 모두 0 | 0/0 |
| S05 | 상위는 살아 있고 `managed/*` 아래 A만 재포함, 기본 fixture의 기존 증거 없음. `managed`는 별도 raw 제한이 없는 디렉터리 | A membership 1. 행 하나가 소비돼 generated→verified 1장과 recall 후보 1개, 다른 자손 0 | 1/1 |
| S06 | 새 제외 A에 `legacy_verified` 1장, attestation은 legacy_unbound | 선언/attestation 실제 경로로 A 확인. membership·적격·Selector 입력·recall 각 0. 카드 1장 보존 | 0/0 |
| S07 | A만 새 제외, 다중 인용 A+B verified 1장 | A membership 0, B membership 1, 카드 후보 0. 카드 1장 보존, B 때문에 이 카드를 다시 추출·검수하지 않음 | 0/0 |
| S08 | 새 제외 A에 generated 1장, review 대기·미호출 | membership·후보 0. 카드 유지, review `source_folder_excluded` 종결 1건, runnable 0 | 0/0 |
| S09 | 계속 제외 A, 요청이 대소문자/NFD 별칭 또는 symlink로 바뀜 | 같은 엔트리의 표기는 A를 평가하고 symlink는 거부. membership·큐·후보 0. 다른 inode를 합치지 않음 | 0/0 |
| S10 | 계속 포함 A, 정책의 다른 literal이나 주석만 변함, verified 1장 | 동일한 A membership·후보·카드 각 1. refresh/review 추가 0, 새 정책 증명으로 수렴 | 0/0 |
| S11 | 제외 해제 A, SHA 동일, verified 1장과 완전한 증명. 제외 중에도 마지막 SHA가 snapshot에 있고 미완료 작업 없음 | membership 1, 새 head와 live SHA 증명이 맞으면 후보 0→1. 새 event·큐·카드 재작성 0 | 0/0 |
| S12 | 제외 해제 A, SHA 바뀜, 기존 verified 1장 | A membership 1. 이전 카드는 stale로 후보 0. refresh 1개가 replace→검수→게시해 새 세대 후보 1, 같은 SHA 재등록 0 | 1/1 |
| S13 | 현 writer 추출 영수증이 있는 A와 generated 1장, `source_folder_excluded`로 종결된 미호출 review. 같은 SHA로 제외 해제 | membership 1. 전부 재발견해도 추출 0. `review_reload`가 같은 세대 검수 1회, 통과·게시 뒤 후보 1 | 0/1 |
| S14 | v1.1.16이 쓴 카드 1장을 1.1.17이 처음 `legacy_verified`로 ingest. A를 제외·해제하고 SHA·live 증명 일치, 미완료 작업 없음 | membership 1, 새 head·live 증명에서 후보 1. event·큐 0, legacy 표지·카드 바이트 유지 | 0/0 |
| S15 | v1.1.16이 쓴 카드가 A의 이전 SHA를 인용하고 1.1.17이 처음 `legacy_verified`로 ingest. A의 SHA는 제외 기간에 그대로이며 해제 시 단일 원문과 현재 지문을 증명함 | 기존 lifecycle의 stale 원문 재생성 경로로 refresh 1개. membership 1, 옛 후보 0, 새 검수·게시 뒤 후보 1. metadata 결손만으로 archive하지 않음 | 1/1 |
| S16 | 새 제외 A, 다른 브랜치의 원문 때문에 원래 삭제 보류였던 카드 1장 | 현재 view membership·후보 0. 기존 카드·삭제 보류 이력 1건 보존, 정책으로 삭제·강등하지 않음. 다른 view의 현재 checkout과 정책으로 독립 판단 | 0/0 |
| S17 | 연결 checkout L에서만 A 제외 또는 main만 A 제외, 각 view에 동일 revision 카드 | 로컬만 제외하면 L의 membership·후보 0, main과 sibling 각 1. main에서 제외하면 상속 대상 모두 0, L의 `!A`에도 그대로. 카드 바이트·원문·다른 view의 로컬 정책은 그대로 | 0/0 |
| S18 | 이전 head에서 출력 경로 `decisions/foo.md`로만 숨긴 카드 C. A는 업데이트 뒤에도 허용되고 C의 live SHA와 일치. 열린 refresh 없음 | 새 head에서 원문 membership 1·후보 1, 카드 바이트 재작성 0. discovery event·큐 0. 사후 집계에 다시 공개한 카드 1장과 그 바이트 표시 | 0/0 |
| S19 | 기존 카드 M의 원문 한 개가 삭제됨. 유효한 독립 카드 C만 M의 남은 원문을 전부 포함하며, 구 store가 C의 출력 경로를 숨겼음. 기존 삭제·소유·브랜치 가드는 통과 | C가 출처 기준 coverage 1장으로 인정되어 M은 기존 archive writer로 1장 삭제. C 유지·후보 1, 삭제된 원문 membership 0. 기존 coverage 없는 shared refresh 0 | 0/0 |
| S20 | A@SHA2가 제외 전에 lifecycle refresh로 등록돼 `refreshed[A]`도 남음. worker가 claim 후 제외를 관측, 7일 안에 SHA2 그대로 해제 | 제외 동안 event 1개는 `pending`, runnable 0. 해제 뒤 첫 runnable pass에서 같은 작업 1개, membership 1·새 verified 후보 1. 기존 cooldown 기록 유지, 두 번째 pass의 유료 호출 0 | 1/1 |
| S21 | 마지막 v1.1.16 스캔 뒤 생긴 A에 그 태그의 hook `pending_only` event만 있고 카드·job 없음. A가 새 규칙에서 제외된 동안 완전한 sync를 하고 같은 SHA에서 해제 | 제외 중 runnable·membership 0, 기존 pending event 1 보존. 해제 시 같은 event로 job 1개, 새 event 0, membership·새 후보 각 1. 다음 동일 입력 추가 호출 0 | 1/1 |
| S22 | B는 계속 포함이고 v1.1.16이 쓴 카드 C는 A+B를 인용한다. 태그의 B refresh가 `target_source_folder_excluded`로 정산됐다. 업데이트 후 A만 제외 상태에서 해제한다. C가 인용한 B의 SHA는 현재 B와 다르고 A의 별도 verified 카드 1장은 현재 증명이 맞음 | 실제 C 의존 관계로 B의 대상 복귀 event·큐 각 1, 7일 cooldown 대기 0. C는 stale 후보 0→새 verified 1. A source queue 0, A·B membership 각 1. 다음 회차와 성공 뒤 같은 B·C의 재토글에서 추가 과금 0 | 1/1 |
| S23 | 업데이트 후 다시 공개할 카드를 모두 넣으면 manifest가 `MAX_WIKI_BYTES`를 1바이트 넘음. 넘치는 카드 C는 현재 verified 증명 보유 | 새 의미 즉시 적용, 한도 안 head 1 게시. C는 미선택 1·후보 0·디스크 파일 1, 사후 집계에 전체와 게시·미선택 수·바이트 표시. 동일 입력의 다음 회차 변경·새 wake 0. 기존 lifecycle로 용량 확보 후 정상 sync가 C를 기존 증명으로 후보 1에 넣는다 | 0/0 |
| S24 | 활성 view의 raw 제외 해제와 동시에 안전한 카드 파일 1장이 늘어 전체가 하드 한도를 초과. 기존 head는 한도에 딱 맞고 A의 SHA와 증명 카드 그대로, 미완료 작업 없음 | 기존 head 카드 우선으로 초과 1장만 manifest·후보에서 빠지고 디스크에 남음. 숨긴 기존 member도 합계에 포함. 해제 event·큐 0. 경고와 함께 게시 1회, 다음 pass 변경 없음, `generation_too_large` 반복 0 | 0/0 |
| S25 | 후보 0으로 처리한 현 writer의 원문 500개, 영수증 500개, 완료 source 큐 행은 retention으로 제거. 디렉터리를 제외했다가 그대로 해제. cursor 누락도 독립 검사 | 제외 중 membership 0. 해제 후 membership 500·paid 큐 0. 전체 발견 500의 영수증 hit 500, 새 후보·추가 호출 0 | 0/0 |
| S26 | 카드 없이 유료 terminal failure로 정산된 A와 현 writer의 영수증 1건, SHA 불변 제외·해제 | membership 1, 후보 0. cursor 유무와 무관하게 영수증의 결과로 정산한다 | 0/0 |
| S27 | 태그 writer의 `legacy_unbound` 카드와 불일치하는 A@SHA2. SHA2는 태그에서 일반 실패 정산됐고 아직 영수증이 없다. 업데이트 뒤 제외된 A를 해제 | 허용 시 새 작업 1, stale 카드는 후보 0. 무후보 시험에서 결과 영수증 1, 동일 revision의 다음 전체 발견과 토글 유료 호출 0 | 1/0 |
| S28 | S25의 500개를 두 번 제외·해제. 각 해제에서 cursor를 제거하고 태그가 아닌 현재 원장을 사용 | 두 회차 각각 membership 500·영수증 hit 500, 유료 큐·카드 생성 0 | 0/0 |
| S29 | 현 writer의 A·B 영수증이 있고 제외 중 A는 편집, C는 추가, B는 SHA 불변. 해제 때 전체 재발견 | A·C만 각각 새 revision으로 처리한다. B 무료 정산. 최종 membership 3·신규 verified 후보 2 | 2/2 |
| S30 | S07에서 A는 계속 제외. C는 A+B를 함께 인용한 verified 1장이고 C 대상 기존 refresh는 없음. 허용된 B만 새 SHA로 편집해 정규 추출이 독립적인 B 전용 카드 D를 반환 | A membership 0, B 1. lifecycle의 `inspect_card`가 A 제외로 C를 stale 검사 전에 건너뛴다. C 대상 B refresh event·큐는 각 0이며, A가 계속 제외인 동안 B를 다시 편집해도 C 대상 신규·대체 event는 0. `supersession.citation`에서 C는 `PROTECTED`이며 retire 대상·archive·분리 intent와 recall 후보 0, 디스크 이미지 1. B→D만 추출·검수 각 1, D 후보 1. 동일 입력의 다음 회차 추가 호출 0 | 1/1 |
| S31 | C(A+B)가 B@SHA1을 인용. B@SHA2 후보가 A에서 온 내용을 포함하고, A·B 허용 중 검증·checkpoint한 직후 A가 제외되어 쓰기 실패. 발송 전 제외는 대조군 | paid 거절 영수증 1(후보 본문 없음). A 해제 뒤 같은 revision의 event·재개 job은 발송·쓰기 없이 `source_extraction_recorded`로 정산(J1·J2). split 라운드 중 관계없는 규칙 변경은 영수증 없이 재시도해 얼린 답과 split 응답을 쓴다(추가 추출 0). 미시도 분기는 해제 뒤 처음 추출. C는 다음 revision(1회 추출)이나 수동 재컴파일로 돌아온다(T54) | paid 최초 1/0·해제 0/0·다음 revision 1/1, 미시도 최초 0/0·해제 1/1, 관계없는 규칙 변경 1/1 |

### 설정 변경, 관측 경합과 중단 재개 (53칸)

| 칸 | 고정 입력과 쓰기 사이의 경계 | 색인·recall 및 큐·카드 수렴 | 추출/검수 |
|---|---|---|---|
| T01 | S02, 새 정책이 prepare 봉인 전에 보임 | 처음 준비한 stage에서 A membership·후보 0, 기존 카드 1. 이전 정책을 쓴 stage 0 | 0/0 |
| T02 | S02, 옛 정책으로 stage ready 후 새 정책 저장 또는 stage 쓰기 후 중단 | 옛 stage 게시 0, 활성 head 포인터 유지. live recall 0. abandon/정리 후 새 stage 1개 게시, membership 0 | 0/0 |
| T03 | S10, 정책 증명만 바뀌고 해당 원문 판정 동일 | 옛 stage 불채택, 새 증명에서 membership·후보 그대로 1, 큐 추가 0. 불필요한 재생성 없이 해당 새 증명 적용 완료 | 0/0 |
| T04 | S01, 제외가 compile 큐 행 쓰기 전 확정 | 원문 membership·A job·카드·후보 0. B 유지 | 0/0 |
| T05 | S01, source 행 commit 직후 또는 claim 직후 제외, 모델 호출 전 | 기존 refresh event를 `pending`에 두고 원래 작업을 반환. runnable·카드·후보·membership 0. 동일 정책에서 event 추가 0 | 0/0 |
| T06 | S01, paid 응답의 후보 1장을 허용 상태에서 검증·checkpoint한 직후 A가 제외. 대조는 관계없는 규칙 변경 | A 제외는 `source_excluded_after_extract` 영수증 1(후보 본문 없음), 카드·review·membership·후보 0, 같은 revision의 refresh 유료 재진입 0. 관계없는 규칙 변경은 영수증을 남기지 않고 main처럼 다음 job이 다시 추출해 카드를 쓴다(`cards_written`) | 제외 1/0, 관계없는 규칙 변경 2/0 |
| T07 | T06 뒤 A 제외 해제 | membership 1, 카드 0. 열린 event는 `source_extraction_recorded`로 정산되고 job이 얼린 답(`CompileWork`·`CapacityWork`)도 실행하지 않는다(J1). 큐 0. 카드는 다음 revision·수동 재컴파일로 돌아온다 | 해제 0/0, 다음 revision 1/1 |
| T08 | S08, 검수 발송 전 제외. 검수 worker는 별칭 표기의 A를 받음 | canonical A에 같은 제외 적용. review 1건 `source_folder_excluded` 종결, 판정·새 카드·후보·membership 0, 기존 generated 1장 유지 | 0/0 |
| T09 | S08, 검수 pass 응답을 기록한 뒤 제외, publish 전 | 검수 판정 기록 1, 기존 generated 1, 활성 publish wake·후보·membership 0. 파일을 verified로 바꾸지 않음 | 0/1 |
| T10 | T09 뒤 제외 해제, 카드·대상·원문 증명이 일치 | 검수 판정 기록 재생으로 게시 1회, 후보·membership 1, 추가 판단·추출 0 | 0/0 |
| T11 | S12, 제외 해제 저장 직후 깨우기 전 중단. 이전 완료 discovery snapshot은 제외 전 A@SHA1을 보존, 현재 A는 SHA2 | 다음 sync가 SHA 차이만 기존 `pending`에 한 번 적재. 이전 카드 후보 0→새 후보 1, membership 1. 다음 pass 추가 호출 0 | 1/1 |
| T12 | S20 또는 S21, 해제 뒤 source job commit과 discovery/큐 확인 사이에서 중단 | 같은 원문·revision의 기존 job과 event ID를 찾아 refresh 1개만 소비. 현재 membership·verified 후보 각 1. 동일 전환에서 중복 event·재과금 0 | 1/1 |
| T13 | S02, sync publish 마지막 검증 직전 ref 이동. HEAD·index가 처음과 다른 view를 만들거나 같은 ref를 다시 가리킴 | capture/branch/base 증명 깨진 stage 게시 0. 새 view에서 fresh prepare를 거치고 A membership·후보 0. 다른 view에 카드 변경 0 | 0/0 |
| T14 | S02, sync publish 마지막 검증 직전 HEAD만 이동(ref 이름 동일) | 옛 HEAD 증거의 head 게시 0, 새 HEAD의 stage 1개 게시. A membership·후보 0 | 0/0 |
| T15 | S02, sync나 verify의 마지막 검증 직전 index만 바뀜. 같은 바이트도 stage/track 상태가 달라짐 | 변경 전 증명으로 게시 0. 새 관측으로 stage 1개 게시, A membership·후보 0. 미호출 verify는 0, 이전 결제 영수증 0개인 fixture | 0/0 |
| T16 | S02, 첫 회차가 원문 1개·카드 1개의 proof 단위에 착수하기 직전 만료. 두 번째 회차에는 그 한 단위를 모두 검사할 예산을 줌 | 1회차 head·카드 이동 0, 완료하지 않은 cursor 유지. 2회차는 기존 stage 페이지 또는 검수 행 1개를 끝내고 제외 확정. 최종 membership·후보·runnable 0. 한 단위를 시작할 남은 예산을 기준으로 끊고 완료된 단위만 전진 | 0/0 |
| T17 | T09의 pass 기록 이후 publish 준비·파일 교체·원장 확정 사이 중단, A는 다시 허용, 동일 proof | 준비만 남았으면 같은 증거로 게시, 교체됐으면 실제 카드·intent 이미지 대조로 finalize. verified 세대 및 공개 head 각각 1, 중복 intent 0, membership·후보 1 | 0/0 |
| T18 | S10, 재부팅으로 dev만 바뀜. inode·경로·바이트·checkout은 같음 | fresh fd는 새 dev로 증명, 영속 기록의 dev 변화로 삭제·재생성하지 않음. membership·후보 1 | 0/0 |
| T19 | S12, 같은 초·같은 바이트의 refresh/source 행 두 개가 각각 현재 writer로 생성됨 | 서로 다른 event ID 유지, revision paid 입장·결과 영수증 각 1, 새 verified 세대 1. 두 번째 event는 무료 정산 | 1/1 |
| T21 | S02, reader가 이전 head를 pin한 뒤 A 제외 확정. 또는 publish 마지막 관측 직후 외부 설정 교체 | Selector/capture 전 및 반환 직전 재대조. 해당 관측 전에 변경된 fixture에선 오래된 head가 일시 보이더라도 A 반환·새 Selector/capture 입력 0. 불안정 응답 종료 뒤 한 번 재봉인, 최종 membership 0 | 0/0 |
| T22 | S05, 첫 카드의 review 준비 기록 후 파일 쓰기 전 중단, 재개 전 A 제외 | 현재 증명으로 준비 작업을 재생하지 않음. 기존 준비 행과 source claim을 기존 정산·회수 경로로 닫는다. 생성 파일·runnable·membership·후보 0, 두 번째 추출 0 | 1/0 |
| T23 | S12, replace pending_blob/카드 세대 기록 후 source consume ack 전 중단, 계속 포함 | 기존 verified 바이트와 신규 blob의 증명을 대조해 review 1·게시 1로 완료. membership·후보 1. 같은 revision 재추출 0 | 1/1 |
| T24 | S02, scan 또는 stage/cursor 쓰기 경계에서 중단. 원문이 다음 pass에도 한도 초과. 허용 B는 직전 head와 bytes 일치 | 반 페이지는 버리고 새 정책으로 게시한다. 직전 head의 B 관측 carry로 membership·recall 각 1, A 정책 제외로 각 0. view 다른 head와 새 paid job/삭제 0 | 0/0 |
| T25 | T10, verified 카드·compile intent 기록 후 view 게시와 intent ack 사이 중단 | 같은 view·카드 증명으로 ingest 1회 적용. 이전 의도 ack만 복구하고 신규 원문·후보 각 1. 추가 모델 0 | 0/0 |
| T26 | S11, 설정 preview 뒤 배열 순서만 바뀌거나 main 상속값·원문 철자가 바뀌어 preview SHA 불일치 | 사용자 설정 덮어쓰기 0, 해당 preview로 생긴 큐·카드 변화 0. 현재 실제 정책으로 membership·후보를 유지하고 새 preview 제시 | 0/0 |
| T27 | recall의 Selector 전 live 정책 증명에서 hook 마감 초과 | 기존 `source_hook_deadline` 사유로 빈 응답. Selector 발송·새 capture·반환 후보 0, 게시 head·큐·카드 변경 0. 다음 recall은 새 예산으로 다시 검사 | 0/0 |
| T28 | 선택 중에는 허용되어 Selector에 요청한 뒤 반환 직전의 live 정책 증명이 마감을 초과 | 이미 관측한 Selector 요청 1회, 추가 요청·반환 후보·새 capture 0. 기존 `source_hook_deadline` 사유로 해당 응답을 끝냄. 게시 head·큐·카드 변경 0 | 0/0 |
| T29 | **별도 학습 항목의 현재 동작.** A 편집을 이미 v5로 capture했고 동의·grant가 유효함. 다음 default teacher 회차 전에 파일 A를 제외 | 새 capture·원문 membership·recall 후보 0. 기존 sample의 편집 경로는 해시뿐이라 그 경로의 제외를 현재 teacher가 다시 검사하지 못한다. 허용된 기존 case가 provider까지 도달하는 fixture의 teacher 발송은 1회. 이 표의 제품 변경은 기존 사례 회수·teacher 발송 정책을 포함하지 않음 | 0/0 |
| T30 | 수동 JSON 편집이 `docs/[[:alpha:]].md`를 추가함. A=`docs/a.md`, B=`notes/b.md` 각각 현재 verified 1장, A의 미호출 refresh 1개. D4의 거절 정책 적용 | sync는 A membership·후보 0, B 각 1인 세대를 게시. A compile·verify runnable과 paid 호출 0; B는 정상 입장. live recall도 A 0·B 1. 대시보드는 두 카드와 A의 판정 불가를 보이고 `skip_paths_invalid`에 view·줄·`docs/` 표시. 줄을 지우고 검증·sync하면 A event 1개가 같은 revision 증명으로 무료 resolve되고 A 후보 1 | 0/0 |
| T31 | S21에서 큐 commit 뒤 cursor ACK 전 중단. 현재 worker가 후보 0으로 종료한 뒤 cursor를 잃고 재발견 | 영수증 1·membership 1·후보 0. 이후 전체 발견과 재토글에서 해당 revision 무료, 쓴 큐 0 | 1/0, 이후 0/0 |
| T32 | 미지원 상대 패턴이 전체 raw root에 적용됨. 현재 writer가 no-candidate·terminal 실패·검수 부정·stale 카드 입력을 각각 추출하고 영수증 4개 기록. head→cursor 경계 중단 뒤 패턴만 수정 | 판정 불가 동안 membership·후보 0. 수정 뒤 전체 발견 4·영수증 hit 4·membership 4·paid job/검수 0 | 0/0 |
| T33 | `\x85`·U+2028·U+2029 각각을 원문 이름 및 인용에 넣고 빈 배열과 원문에 매칭하지 않는 비어 있지 않은 배열을 비교 | 빈 배열의 `card_has_excluded_source`는 false, 비어 있지 않을 때 `wiki_source=True`는 true. 두 배열에서 별도 원문 호환 검사로 해당 원문의 membership·새 큐·검수 입장·recall 후보 모두 0, 해당 fixture의 독립 정상 원문·verified 후보는 각각 1 | 0/0 |
| T34 | 배열 `['/docs/a.md']`와 실제 `Docs/a.md`의 SHA는 그대로. checkout의 유효 `core.ignorecase`만 false→true→false. true 전환 직전에 이전 정책의 stage가 준비됨 | true에서 이전 digest의 stage 게시 0, live recall과 새 head의 A 후보·membership 0, 기존 verified 카드 1장 보존. false로 돌아오면 같은 SHA의 후보·membership 각 1, 새 event·큐 0. 파일별 Git subprocess 0 | 0/0 |
| T35 | T13 경합으로 두 ref 사이에 checkout. 옛 ref는 추적된 설정이 A를 허용하고 A@SHA1의 verified 카드 1장 보유. 새 ref는 같은 설정 파일에서 A를 제외하고 원문은 SHA2 | 옛 stage 게시와 전환 중 A의 live recall 반환 모두 0. fresh prepare가 새 설정과 새 checkout을 함께 확인한 head 1을 게시하고 A membership·후보·SHA2 추출 신청 모두 0. 기존 카드 1과 다른 view의 head는 그대로 | 0/0 |
| T36 | paid 결과 commit 뒤 실제 discovery/backfill ACK lock 경합 또는 추출 전 미시도 경합 | 완료·정책 거절 결과가 있으면 ACK만 재시도하고 해제 뒤 재발견도 영수증으로 정산한다. 미시도만 허용된 뒤 유료 입장 | paid 후보 없음/대상 제외 최초 1/0·ACK 재시도 0/0·해제 0/0. 미시도 경합 0/0 |
| T37 | 첫 자동 base 호출 뒤 내구 응답·영수증 전 owner 중단. 대조군에서 replacement job의 발송도 같은 경계에서 중단 | 같은 revision의 미결 호출 한 번만 재발송. 두 번째 모호한 종료에서 `interrupted` 결과를 써 job 종결. 정상 transport·fallback·split·partial 호출은 T41~T44 기준 | base 합계 최대 2/1, 두 종료 대조 최대 2/0. 이후 0/0 |
| T38 | 영수증 commit 다음 경계들(backfill settle·claim ACK·cursor 교체 직전)에서 각각 종료 | 완전 스캔에서 같은 revision을 발견해 원장만 읽고 기존 정산으로 수렴. receipt 1·중복 카드 없음 | 최초 단일 후보 1/1, 재생 0/0 |
| T39 | feature branch tip에만 후보 0 원문 20개와 그 blob의 영수증이 있음. main에서 retention 후 feature 복귀. 별도 대조는 모든 범위에서 해당 revision 부재 | main에서 20행 보존, feature에서 무료 hit 20. 미확인 scope·checkout 변환 불명·CAS 경합에서도 보존. 완전 부재 대조에서 활성 작업이 없고 CAS가 맞는 행만 삭제 | 왕복·유지·삭제 0/0, 완전 부재 후 실제 재등장은 최초 최대 1/1 |
| T40 | v3의 baseGen이 현재 head보다 늦고 같은 pass 진행을 증명할 수 없다. 허용 원문 2개 중 1개의 현 결과 영수증만 존재 | 현재 전체 발견 2, 무료 1·새 작업 1. 다음 pass는 완료 경로 2개를 무료로 정산한다. 옛 head 원문 membership을 조회하지 않는다 | 1/1, 이후 0/0 |
| T41 | base engine의 durable timeout 반환 2번 뒤 기존 전송 일정에서 성공 | 정상 전송 실패 카운터·wake를 유지한다. 세 번째 호출 성공·결과 1, 공유 crash 슬롯 소비 0 | 발송 기준 3/1, timeout 과금 여부는 공급자 기록 별도 |
| T42 | unknown host의 첫 CLI가 유효 후보를 못 내고 둘째 CLI가 성공 | 기존 engine별 fallback key·총 시도와 timeout 정책 유지. crash 슬롯 소비 0, 성공 영수증 1 | 실제 두 CLI 발송 fixture 2/1 |
| T43 | 정상 base 후보 1장이 용량 분할 대상, 기존 split 호출이 적합한 후보 하나로 대체 | 별도 정상 split stage·영수증 1, crash 슬롯 0 | 2/1 |
| T44 | 응답 직후 discard intent가 C5a fence로 남아 `partialCompile` 사용 | intent 대기 pass 추가 호출 0. 실제 settle 후 기존 다음 base 단계가 한 번 실행, 앞선 sibling 재게시 0. 동일 writer 거절 대조군은 증명된 다음 단계 없이 재진입하면 종결, 반복 발송 0 | 최초·해결 후 base 합계 2/1, 대기/무진행 추가 0/0 |
| T45 | 자동 `interrupted` 또는 완료 영수증이 있는 동일 revision의 폐기 카드. 사용자가 승인한 수동 force job | 기존 수동 attempt와 검수 적용. 성공 결과로 자동 영수증 CAS 갱신. 실패 대조군은 이전 영수증 그대로. 이후 자동 발견 paid 0 | 수동 단일 후보 성공 1/1, 이후 자동 0/0 |
| T46 | S31의 대상 제외 영수증(`target_excluded`) 뒤 A·B가 모두 허용된다. 대조는 대상 카드 삭제 뒤 전체 재발견 | 해제 뒤 같은 revision의 event는 발송·쓰기 없이 `source_extraction_recorded`, 영수증은 그대로. 대상 바이트 보존. 삭제 대조는 discovery가 영수증으로 정산(`receiptHits` 1, 큐 0). 7일 후 및 동일 SHA 토글에서 추가 paid·refresh 0. C는 다음 revision이나 수동 재컴파일로 돌아온다(T54) | 최초 1/0, 해제 0/0, 이후 0/0 |
| T47 | 완전 스캔 A@SHA1의 영수증을 조회한 뒤 무료 정산 직전 A@SHA2로 편집, 신규 event 있음 | stable 재대조에서 SHA1의 결과로 SHA2 event를 닫지 않는다. 다음 현재 관측의 A@SHA2만 처리 | SHA1 대조 0/0, 새 SHA2 1/1 |
| T48 | base 답변 checkpoint 후 split 호출 중단. 대조군은 공유 슬롯을 쓴 두 번째 split도 응답 전 중단. 원래 후보 한 장은 현재 writer 가드를 충족 | base 재발송 0. 두 번째 모호한 종료는 split 실패다. `split_over_budget`가 checkpoint의 원래 후보를 게시하고 검수 1, 결과 `cards_written` 1. split 추가 enqueue 0 | split 복구 성공 3/1, 이중 중단 원본 게시 3/1, 이후 0/0 |
| T49 | 정책 거절 영수증을 쓴 job이 답을 `CompileWork`·`CapacityWork`에 얼린 채 멈추고, 해제 뒤 같은 job이 재개된다. 대조는 그 사이 대상 image 변경·삭제, split이 필요한 원본(r6 PROBE-1A~1D) | 재개 job은 얼린 답을 열지만 실행하지 않고 `source_extraction_recorded`로 끝난다. 쓰기·verify·split 0, 지운 카드 부활 0, 영수증 그대로, 큐 0. 다음 revision은 1회 추출로 C를 갱신 | 최초 1/0, 재개 0/0, 다음 revision 1/1 |
| T50 | 같은 경로의 SHA 100개를 실제 추출 writer가 정산. 완전한 tip·index·worktree에 최신 blob 하나만 남음. 별도 대조는 옛 blob 하나를 연결 worktree 또는 index에 유지 | 여러 bounded pass에서 과거 99행과 부재가 확정된 고아 paid 슬롯만 삭제. 최신 1행 또는 대조의 보호된 2행 유지. 관측 한도·경합 대조는 해당 행 삭제 0, 다음 행으로 전진. 최신 revision 재발견 무료 | 0/0 |
| T51 | 서로 다른 tree 320개, worktree 8개, 서로 다른 경로의 영수증 4,096행. 대조는 창 이전이나 최종 Git 관측~SQLite commit 사이의 ref/index 변경 | 안정 입력에서 4,095행 삭제·1행 보존. 부모 tree 증거를 갖춘 fixture에서 페이지당 20,480질의·512씩 40배치, 가짜 마감이 pass당 8배치를 허용하면 64페이지에 OID pass 약 320회다. 목록·부모 증명·index·재확인 pass는 별도 계수한다. 실제 250ms가 먼저 차면 pass 수는 늘어난다. 창 이전의 변경은 재확인 | 안정·창 이전 변경 0/0, 창 안에 실제 복귀한 revision당 최대 1/1, 다음 0/0 |
| T52 | (정책 해제 뒤 유료 전송 일정 칸.) 정책 해제가 유료 호출을 만들지 않으므로 이 칸은 비어 있다. 일반 추출의 전송 일정은 T41 | 해당 없음 | 해당 없음 |
| T53 | 원문 변경을 무후보로 정산한 뒤 stash. 그 revision은 이전 stash reflog 항목 또는 untracked 부모에만 존재. 다른 무료 증거는 없음. 별도 대조는 원격 추적 ref 또는 tag만 해당 revision 보유 | 영수증 삭제 0. stash apply/pop 또는 해당 ref checkout 뒤 receipt hit 1, 새 유료 작업 0. 모든 stash·원격 추적 ref·tag 및 작업 트리에서 빠지면 다음 완전 증명에서 삭제 가능 | stash 전 최초 1/0 별도. 보존·복귀·삭제 0/0 |
| T54 | T46의 정책 거절 영수증 뒤 동일 입력을 반복(lifecycle 7일, 같은 revision의 새 event). 별도로 원문 revision을 바꾸거나 실제 manual recompile writer를 실행 | 동일 입력 pending·새 발송·검수 0, event는 `source_extraction_recorded`. 수동은 같은 키의 결과 CAS 갱신 1개(`cards_written`), 새 SHA는 새 영수증 행 1개. 각각 C 갱신·검수·recall 후보 1 | 동일 입력 0/0, 수동과 새 SHA 각 1/1, 그 다음 각 0/0 |

### 업그레이드·전체 재발견·영수증 (28칸)

| 칸 | 고정 입력과 쓰기 사이의 경계 | 색인·큐·카드·원장 수렴 | 추출/검수 |
|---|---|---|---|
| U01 | 설정 불변 첫 업그레이드. 태그의 현 revision verified 카드 500장, v1 cursor와 열린 job 1 | 허용 원문 500개 재발견·membership 500, 무료 증명 500. 열린 job과 중복 경로를 합쳐 무료 정산, 새 paid job과 소급 영수증 0. 다음 회차 변경 없음 | 0/0 |
| U02 | 설정 불변 첫 업그레이드. 태그 후보 0의 현재 일치 원문 500개, 현 verified·결과 영수증·기존 supersession/prune/verify 무료 증거 없음 | 전체 발견 500, accepted grant와 배치 한도로 각각 한번 처리해 새 후보 없음 영수증 500. 현재 뒤늦은 전체 발견은 무료. 실제 편집은 새 tuple만 연다 | 첫 발견 500/0, 이후 0/0. 실제 편집에서 새 후보 한 장은 1/1 |
| U03 | 태그가 파일 rule로 다르게 해석한 A와 허용 B를 남김. 첫 새 관측에서 A는 제외, B는 현재 검증 카드 없음 | A membership·runnable·capture 0, 카드 보존. B만 발견·등록, 중단해도 원장·현 증거에 따라 같은 작업을 정산한다 | A 0/0, B 최초 최대 1/1, 이후 0/0 |
| U04 | 태그의 옛 제외 A·B가 현재도 제외. 설정 해제 뒤 A는 현재 verified, B는 증명 없음 | 첫 전체 발견에는 둘 다 없음. 해제 뒤 2개 발견, A 무료 정산, B 결과 영수증 1. 다음 동일 바이트 토글에서 새 호출 없음 | 해제 B 1/1, 이후 0/0 |
| U05 | v1 snapshot·`no_sources`·`not_a_compile_source`의 A/B를 현 스캔에서 허용. B만 현 verified, A는 기타 기존 무료 종료 근거도 없음 | 출시 SHA나 정산을 권한으로 쓰지 않고 둘을 발견한다. A만 paid, B 무료. `MAX_PENDING+1` 대조군에서 현재 원장 위치로 마지막 키까지 처리 | A 1/1, B 0/0. 대조군 미처리 적격 키당 최대 1/1 |
| U06 | 태그 pending A@SHA2 및 이전 사용 grant가 cursor에만 있다. 현재 승인되지 않은 상태, 이후 새 accepted grant | 첫 회차 durable 큐 0, 현재 관측은 남는다. 새 grant로 A 1개를 처리한다. 기존 활성 큐나 refresh 이벤트가 있으면 새 이벤트와 합친다 | grant 전 0/0, 이후 1/1, 동일 입력 다음 0/0 |
| U07 | 태그 종료 뒤 첫 관측 전에 A@SHA1→SHA2. 카드·영수증은 SHA1만 일치 | 현재 SHA2만 발견한다. 새 큐·결과 영수증 1, SHA1 영수증의 소급 추가 0 | 1/1, 이후 0/0 |
| U08 | 설치의 cursor 없음. 현재 허용 500개 중 영수증/verified 합집합 499개, 나머지는 무후보 | 전체 발견 500, 무료 499, 새 작업·결과 영수증 각각 1. cursor 쓰기 성공 여부와 무관하게 다음 전체 발견에 paid 0 | 1/0, 이후 0/0 |
| U09 | 현재 영수증 기록 뒤 카드 병합 또는 확정 삭제. 원문은 존재, cursor를 제거해 다시 발견. 별도 대조군은 태그에서 같은 이력으로 시작 | 영수증이 있으면 같은 revision 무료 정산. keeper만 자격에 따라 후보 1, loser/삭제 카드 자동 복원 0. 태그 대조군에 verified keeper도 없으면 새 영수증을 소급 seed하지 않고 기존 retire·discard 규칙으로 거절되는 요청과 새로 적격인 작업을 구분한다 | 현재 0/0. 태그 대조군에서 기존 강제 정리 계약이 닫는 작업은 0/0, 그 밖의 적격 키당 최대 1/1 |
| U10 | 첫 sync 전에 대시보드로 `build`를 삭제. tag baseGen이 지연됐거나 v1 파일을 읽기 불가 | 적용 200·설정 쓰기 1, cursor·head·reader 현황 확인을 기다리지 않는다. 첫 새 스캔은 새 배열로 A/B를 발견한다. B는 현 verified, A는 증명 없음 | 적용 0/0, 첫 발견 A 1/1·B 0/0 |
| U11 | 처음 본 같은 SHA에 discovery와 lifecycle job이 trigger 또는 claim 경계에서 경합. 현재 카드 없음 | 같은 revision의 paid 입장 키 1. 한 job이 호출하고 같은 영수증으로 다른 job도 무료 정산. 중단은 T37의 유한 규칙을 따른다 | 정상 합계 1/1, 이후 0/0 |
| U12 | 설정 동일/변경, 출시 증거 일치/불일치. 현재 A만 새 유료 적격, B는 현재 verified, C는 현재 제외. 태그 무료 증거 대조는 U25 | 옛 증거별 분기 없이 허용 A/B만 발견. 현 증거·원장 결과에 따라 처리하고 C 입장 0 | A 1/1, B/C 0/0, 다음 A 0/0 |
| U13 | 첫 새 sync에서 cursor EIO 또는 ENOSPC. 대조군의 공용 discovery flock은 다른 grant 소비가 잡고 있다 | current stage·reader 흐름 진행, 모드 full. cursor I/O 실패의 다음 회차도 이미 완료된 키는 무료. 실제 공용 락 경합에서는 grant를 남겨 잠금 해제 뒤 전체 발견과 원장 정산을 끝낸다 | cursor I/O 실패에서 최초 미처리 적격 키당 최대 1/1, 공용 락 경합 회차 0/0, 완료 뒤 0/0 |
| U14 | 현재 허용·제외 pending과 신규가 `MAX_PENDING`을 넘음. 정렬 앞쪽에 verified/기존 무료 증거가 기본 enqueue 상한 50 이상, cursor 영구 쓰기 실패 | 무료 키는 paid enqueue 상한을 쓰지 않는다. 다음 grant가 원장 batch 위치에서 tail을 계속 처리하며 아직 입장하지 않은 키는 ACK 0. 제외 runnable 0 | 무료 키 0/0, 처음 미처리 적격 키당 최대 1/1 |
| U15 | 보관/교체 불가가 이어지는 v3(다른 소유자·hardlink·ENOSPC 등). 원장·큐·grant 정상. 앞쪽 무료 키 100개 뒤 증명 없는 원문 60개 | 손상 파일을 덮지 않는다. 마감 때문에 첫 페이지에서 끊겨도 원장 위치를 전진시킨다. 50개씩 허용하는 다음 2개 paid batch에서 50+10을 처리한다. 이후 영구 cursor 실패에도 같은 입력 paid 0 | 무료 100개 0/0, 적격 60개 단일 후보 fixture 60/60, 이후 0/0 |
| U16 | 출시 head가 이미 새 head로 바뀌었거나 reader가 재봉인된 뒤 첫 discovery. v1/무효 cursor | stage 전후에 의존하지 않고 현재 전체 발견. 출시 증거 누락으로 정지하지 않는다. 무료/paid 판정은 U12와 동일 | 최초 미처리 적격 키당 최대 1/1, 이후 0/0 |
| U17 | v1 마지막 태그 drain이 lock으로 빠져 base가 지연됐거나 membership pin deadline. 설정 불변 | v1 자료를 읽어서 증명하지 않는다. 첫 완전 스캔에서 전부 발견하고, 현 증명 키만 무료. 다음 같은 입력은 원장으로 수렴한다 | 최초 미처리 적격 키당 최대 1/1, 이후 0/0 |
| U18 | 현재 v3 cursor의 JSON 손상 또는 0644. head는 출시 형식과 현재 형식 각각. 출시되지 않은 중간 형식(v2)의 업그레이드 경로는 없다(v1.1.16은 v1을 쓴다). 원문 2개 중 한 개는 영수증, 한 개는 없음 | 손상본 바이트 1건 무덮어쓰기 보관, 전체 발견 2, 무료 1·새 작업 1. 동일 보관본·교체 재시도는 새 보관본을 만들지 않는다. 다시 손상되면 둘 다 무료 | 1/1, 다시 손상 0/0 |
| U19 | 현재/출시 cursor 모드 오류 또는 실제 flock을 잡은 채 대시보드 적용 | 기존 preview·설정 lock 검증 후 저장 1. cursor 사유 409 없음. flock을 해제한 뒤 sync가 U15/U18 진단을 기록한다 | 적용 0/0, 후속 U15/U18 |
| U20 | 출시 head 위 새 카드 stage 진행, 설정(topN 또는 `skipPaths`) 변경 | 기존 `resettle_selection` 재봉인에 이른 staged pass에서 새 설정 반영. 정책 제외 카드는 recall의 live 검사로 숨김. discovery 때문에 재봉인을 미루지 않으며 다음 완료 stage가 새 head를 게시한다 | stage 0/0, 후속 discovery는 U12 |
| U21 | 구→현. 태그가 실제 DB·cursor·완료 job을 쓰고 종료. 현재 설정에서 A/B 허용, B만 verified | 기존 DB를 같은 버전으로 열고 출시 큐를 소급 seed하지 않는다. v1 cursor 대신 전체 발견, 유효한 A 결과 영수증은 새 worker가 처음 기록, B 무료 | 태그 비용 별도. 새 worker A 1/1·B 0/0, 이후 0/0 |
| U22 | 현→구→현. 새 영수증 1과 동일 revision job을 둔 사본을 태그에서 open·summary·retention·인정 kind 쓰기 뒤 사용 | 원장 열기와 타 kind 쓰기는 성공하고 새 행은 retention 후 바이트 동일. 태그 generic setter에 새 kind를 직접 주면 거절. 현재 cursor는 태그 discovery에서 거절되지만 출시 기존 worker가 이미 있던 적격 job의 유료 호출을 할 수 있다. 현재 복귀가 v1이나 현재 무효 cursor를 발견하면 새 행으로 무료 정산한다 | 태그의 카드 없는 단일 적격 job fixture 최대 1/1. 혼재 전체 상한은 지원 범위 밖. 현재 복귀 0/0 |
| U23 | 현재 head의 허용 compiled verified A 한 장과 인용 membership 1. 한도 초과/별도 읽기 실패가 계속되고 Git commit. 현재 바이트 일치 | 현재 정책 검증과 기존 head carry로 새 head 게시, A membership 1·recall 1. 변경 바이트/신규 미증명 카드는 후보에서 제외. 새 raw scan proof·삭제·유료 입장 0. 다음 동일 pass 변경 없음 | 0/0 |
| U24 | U23의 태그 head 대조군. 허용 A와 현 규칙으로 새 제외되는 별도 B, 둘 다 직전 membership이 있고 A live bytes 일치 | release digest/HEAD 동등성이 아니라 같은 view의 관측으로 A membership·후보 1을 유지해 게시한다. B membership·후보 0. 태그 seal의 discovery 사용, 새 신뢰·삭제로의 승격 0. 다음 동일 pass 변경 없음 | 0/0 |
| U25 | 태그 원장의 같은 revision에 실제 writer가 만든 supersession·prune·verify suppression이 각각 있음 | 기존 우선순위로 현재 guard가 일치하는 경우 무료 종결, 해당 기존 행 유지·새 결과 영수증 소급 생성 0. 하나가 현재 경로/바이트와 다르면 그 guard는 miss | 일치 0/0, 별도 무증거 적격 fixture 1/1 |
| U26 | cursor 영구 쓰기 실패. 정렬 앞 2,000개는 유효 verified/무료 증거, 뒤 1,000개는 무후보 적격. 매 pass를 페이지 마감으로 잘라 반복 | 무료 후보 스캔/정산은 paid 상한 0칸, `pipeline_meta`가 매 페이지 뒤 전진. 뒤 1,000개가 상한 50의 paid batch 20개에서 각각 한번 실행되고 영수증으로 잇는다. 모두 정산한 뒤 다음 full sweep에서도 paid 0 | 1000/0, 이후 0/0 |
| U27 | cursor 영구 쓰기 실패. 앞 50개에 현재 revision의 살아 있는 pending verify, 다른 하나는 worker 확인에서 무료 종료. 뒤 1개는 새 적격 원문. 기존 검수는 fixture 안에서 보류 후 별도 실행 | 각 sweep에서 무료 51, 앞쪽의 paid cap·grant 소비 0. 첫 grant가 뒤 원문 1개를 인계하고 다음 2 sweep의 paid·추가 검수 등록 0. 상태가 바뀌면 새 관측으로 free guard를 다시 판정 | 무료 51개 0/0, 뒤 단일 후보 1/1, 다음 0/0. 기존 검수 호출은 기존 작업에만 귀속 |
| U28 | branch scope 진행 행과 영수증을 실제 sweep으로 기록. 다른 branch로 이동한 뒤 이전 branch ref 삭제. 같은 revision은 현재 tip에도 존재. 부재 불명 또는 활성 scope는 대조군 | 안정적인 ref 부재와 미사용이 확인되면 orphan progress 1행 삭제. 활성/불명 대조에서는 삭제 0. branch를 같은 blob으로 다시 만들면 full sweep과 receipt hit 각 1, 중복 유료 job 0 | 0/0 |

## 결정됨

| 결정 | 확정 동작 | 미선택 분기와 영향 |
|---|---|---|
| D1. 기존 배열 해석 | 배열을 그대로 두고 Git ignore 의미를 즉시 적용한다. 비용은 새 정책의 첫 완전 스캔에 있는 현재 증명 없는 적격 원문당 한 번 승인한다. 다시 공개 가능한 카드 수·바이트와 발견·무료 정산·추가 추출 가능 수를 표시한다. | 배열 자동 변환이나 출시 증거 인계는 설계 범위 밖이다. |
| D2. 기존 카드 처리 | **현행 유지.** 새로 제외된 원문을 인용하는 기존 카드는 recall에서 즉시 숨기고 디스크에 보존한다. 다시 포함할 때 현재 revision의 증명을 재사용한다. | **미선택.** 별도 승인으로 디스크에서도 삭제하면 다른 view·병합·복구에 영향이 있고 해제 때 재추출할 수 있다. 새 head부터 숨기면 그 전 live recall에서 기존 카드가 나올 수 있다. |
| D4. Git 문법 지원 범위 | 요소 안 연속 별표, POSIX 클래스, 역순 범위, 이스케이프한 경로 구분자를 거절한다. 수동 편집의 판정 불가는 영향받는 원문과 의존 카드에 적용한다(T30). | **미선택.** 네 문법을 모두 지원하면 Git 패턴을 유지할 수 있으며 추가 translator 및 Git 버전별 동치·hook 예산 검증이 필요하다. |

이미 저장된 v5 편집 사례의 teacher 재사용 제어는 [ROADMAP 1.1.x](../ROADMAP.md#11x-열린-항목-110-이월)에 둔다. v5는 경로의 해시만 저장하므로 여러 파일의 실제 편집 경로를 사후 판정할 수 없다. 발송 전의 원문 증명과 증명할 수 없는 사례의 처리 정책은 학습 후속 항목이다(T29).

### 기존 상태표에서 달라지는 칸

`db7fcf47`의 86개 ID를 유지한다. 바뀌는 기대값은 S13·S25~S29·S31, T06·T07·T09·T10·T19·T24·T31·T32·T36~T39, U01~U20·U23·U24에 반영한다. S13의 무과금 근거는 현재 결과 영수증, S25~S29의 근거는 결과 영수증 또는 첫 발견 과금으로 바뀐다. S31·T07·T36·T46은 정책 거절 영수증을 그 revision의 결과로 닫고, T49는 얼린 답을 가진 job이 그 영수증에서 멈추는 것을 정한다. T52는 비운다. T24는 불완전 관측이어도 안정된 새 정책에서 위키 게시가 완료된다. T48은 split 이중 중단에서 원래 후보를 써서 최대 3/1이다. 다른 S/T 칸의 호출 수와 가시성 계약은 유지한다.

기존 U05·U10·U12·U16·U17의 출시 증거 일치/불일치 특례, U06의 v1 pending·spent grants 상속, U08의 무과금 ACK 기준선, U13의 변환 lock에 의한 head 보류, U19의 v1 적용 409, U20의 재봉인 생략을 제거한다. 같은 ID의 새 행은 해당 fixture를 현재 계약으로 다시 정의한다. 옛 86칸 이후 추가한 ID는 T37~T48, U21~U26이다. T49·T50·U27·U28은 얼린 답을 가진 job의 정책 영수증 정지, revision 보존, worker 무료 판정, scope 정리를 다룬다. T51·T52·T53은 대형 저장소 정리, 비운 칸, stash·원격 추적 ref 왕복을 다룬다. T54는 정책 거절 영수증 이후 수동·새 revision 입력을 다룬다. S 31칸, T 53칸, U 28칸으로 총 112칸이다.

### r4 지적의 처리와 구현 규모

| 지적 | 새 설계에서의 판정과 구현 항목 |
|---|---|
| A N-P2-1 | 옛 seal 보존 의존을 제거한다. cursor의 일시 읽기·쓰기 실패는 full 모드와 cursor retry를 기록하며 위키 게시를 허용한다(U13). |
| A N-P2-2 / B N10 | 대시보드의 cursor 변환·membership pin·upgrade 409를 제거한다. 첫 sync의 현재 관측과 영수증으로 비용을 판정한다(U10·U19). |
| A N-P3-1 / B N11 | `legacyDiscoveryHead` 조건의 재봉인 생략을 제거해 staged recall의 불필요한 공백을 없앤다(U20). |
| A N-P3-2 | 0644도 포함한 full 모드는 승인된 설계다. 현 verified/영수증이 있으면 비용 0, 아직 없는 적격 키만 첫 처리 비용을 낸다(U18). |
| A N-P3-3 | 보관·교체 실패가 discovery를 막는 분기를 제거한다. 원본에 쓰거나 unsafe 파일을 따라가지 않고 현재 관측만 사용한다(U15). |
| A N-P3-4 / B N13 | 무료 기준선 U08 경로를 제거하고 full/delta/scan_unavailable, 발견·무료·신규 수 및 cursor 쓰기 결과를 노출한다. UI 타입과 표시는 최근 sync의 결과를 사용한다. |
| A N-P3-5 / B N12 | 출시 head 위든 새 head 위든 v3 손상은 동일한 전체 발견이다. pending 키가 ACK된 빈 기준선으로 바뀌지 않는다(U18). |
| A N-P3-6 / B N14 | 시험에서 실제 flock을 유지한 채 settings apply 200과 다음 sync의 full 모드를 검사한다. 제거 대상 변환 lock의 mock을 대조 입력으로 사용하지 않는다(U19). |
| B N9 | 별도 구현 항목. 불완전 raw 스캔의 게시 검사에서 HEAD 동등성·출시 digest 조건을 제거한다. 현재 정책 경합과 신뢰·삭제 보호는 유지한다(U23·U24·T24). |

### 설계 r1 지적 대응

| 지적 | 적용 규칙과 닫히는 상태 칸 |
|---|---|
| P2-1 | 「추출 결과 영수증과 작업 정산」이 완료와 정책 거절을 나눈다. 정책 거절 영수증은 그 revision의 결과라 해제 뒤 같은 입력은 무료로 정산되고, 카드는 다음 revision·수동 재컴파일로 돌아온다(J1·J2). S31·T06·T07·T36·T46에서 대상 stale에 대한 7일 반복 job 0을 잰다. |
| P2-2 | 「발견과 무료 정산의 전진」에서 무료 키 cap 0과 `pipeline_meta`의 bounded sweep 위치를 정한다. U14·U15·U26은 cap보다 긴 무료 prefix와 마감·영구 cursor 오류 뒤 tail까지 접근한다. |
| P2-3 | 「중단과 정상 paid 작업을 구분하는 기준」에서 transport·fallback·split·partial 정상 키와 owner 중단 추가 슬롯을 구분하고 `complete_attempt` 뒤 증거 유실을 차단한다. T37·T38·T41~T44·T48. |
| P2-4 | 승인된 수동 `manual_recompile`만 자동 결과·crash 슬롯을 건너뛴다. 성공 결과의 영수증 CAS와 실패 대조는 T45다. |
| P2-5 | 「영수증 삭제의 부재 증명」에서 모든 관련 view·branch를 대조한다. T39의 feature→main→feature는 0/0이며 전체 부재·재등장과 별도다. |
| P2-6 | 「원문 관측 불완전 시 게시」에서 같은 view의 기존 observation ID와 trust를 carry한다. T24·U23·U24의 직전 허용 compiled verified는 membership 1·recall 1을 유지하고 HEAD·출시 digest 때문에 게시를 멈추지 않는다. |
| P3-1 | 「구현 대상 CGC 영향」에서 `snapshot_missing`·`PREVIOUS_STATE_SCHEMA`·`valid_upgrade_report`·`upgrade=`·`rebuiltRevisions` 제거, paid engine/verify와 `proof_progress` 경계를 명시한다. U08·U15·U18·U20, T37·T38·T48. |
| P3-2 | 「추출 결과 영수증과 작업 정산」의 reader에서 조회 후보와 현재 stable read/정책·이벤트 확인을 구분한다. T47에서 SHA1의 hit가 SHA2 event를 닫지 못한다. |
| P3-3 | 기존 supersession·pruned_revision·verify suppression의 판정을 유지하고 소급 생성 없이 병행한다. U02·U05·U12의 paid fixture와 무료 증거 U25를 구분한다. |
| P3-4 | T09·T10의 `verify_jobs.payload_json._verdict`는 **검수 판정 기록**으로 쓴다. `source_extraction_result`는 추출 결과 영수증이다. |

### 설계 r2 지적 대응

| 지적 | 현재 규칙과 상태표 |
|---|---|
| N-P2-1 | S31은 해당 시점에 허용한 A 내용을 C 후보에 보존한다. 보존 불가이면 T46에서 무료로 닫고 C는 다음 revision이나 수동 재컴파일로 돌아온다. 현재 원문이 존재하는 stale 카드를 정책 정리에서 archive하지 않는다. |
| N-P2-2 | 「영수증 삭제의 부재 증명」의 경로·revision 단위 증명과 pass 한도를 적용한다. T39는 feature 왕복 0/0, T50은 100행 중 부재한 99행 정리 0/0이다. |
| N-P2-3 | T48은 split만 모호하면 기존 원본 fallback을 재사용한다. 이중 중단은 원본 후보 게시로 3/1이다. Base 자체를 잃은 T37의 2/0과 분리한다. |
| P3-1 | U28은 사용하지 않는 삭제 branch의 `pipeline_meta` 행을 CAS로 지운다. 복귀 시 영수증으로 무료 정산한다. |
| P3-2 | N9 carry 기준을 같은 view의 직전 게시 세대로 명시한다. Git commit 이후 carry와 live SHA를 확인하는 U23·U24의 동작은 유지한다. |
| P3-3 | U27은 pending verify와 worker 확인의 무료 키가 full sweep에서 paid cap·grant를 쓰지 않음을 단정한다. `workerFreeKeys`와 `paidEnqueued`를 따로 센다. |

### 설계 r3 지적 대응

| 지적 | 현재 규칙과 상태표 |
|---|---|
| N3-P2-1 | 「영수증 삭제의 부재 증명」이 `cat-file --batch-check`로 여러 tree와 경로를 묶고, `pipeline_meta`에서 같은 페이지의 완료 위치부터 잇는다. T51은 대형 저장소의 진전·부재 CAS·회차 예산을 단정한다. |
| N3-P2-2 | 정책 해제는 유료 호출을 만들지 않으므로 유료 접수·전송 실패의 구분은 일반 추출 경로(T37·T41)에만 있다. |
| P3-1 | 보호 범위는 로컬·원격 추적·tag·stash와 stash reflog, 현재 및 연결 checkout이다. T53은 이전 stash·untracked 부모와 원격 추적 ref·tag의 revision 재등장이 0/0임을 확인한다. |

### 설계 r4 지적 대응

| 지적 | 현재 규칙과 상태표 |
|---|---|
| N4-P2-1 | 일반 CLI `call_paid → note_transport_failure`의 비127 분류와 기존 4회 상한을 적용한다(T41). T54는 정책 종결 뒤 같은 입력 0과 새 SHA·수동 1/1을 확인한다. |
| P3-1 | T51은 관측 후 commit 전에 재등장한 revision의 최대 1/1을 명시한다. 관측에서 확인한 변경은 다시 증명한다. |
| P3-2 | T51의 완전한 OID 배치 처리량과 예상 OID pass 횟수를 별도로 기록한다. Index 등 다른 단계와 실제 시간 한도의 영향은 나눠 센다. |

### 구현 규모

| 영향 모듈 | 예상 제품 코드 변경 규모 |
|---|---|
| `wiki/intake/{discovery_policy,wiki_discovery,api,types,discovery_claim,source_queue}.py`, `sync/{product_sync_worker,view_ingest}.py`, `ui/project_settings.py` | 변환, 복수 rebuild, 예외·409와 재봉인 생략 약 180~250줄 삭제. full fallback, 보관·진단·원장 위치 연동 약 85~150줄 추가. |
| `wiki/pipeline/{api,types,decisions,retention,store}.py`, `wiki/compile/{wiki_compile_worker,job_extraction,backfill_work,proof_progress}.py`, `wiki/intake/wiki_backfill.py`, `wiki/lifecycle/{wiki_lifecycle,wiki_retire_guards,git_branch_safety}.py` | 결과 영수증 CAS와 전용 읽기, 원장 batch·revision 부재 및 scope 정리, 검수 무료 판정과 split fallback 연동 약 310~490줄 추가. |
| `wiki/engines/{api,execution}.py`, `wiki/verify/{manual_requeue,wiki_verify_worker}.py` | 자동 source 전용 중단 슬롯과 전송/정상 attempt 구분, checkpoint 직후 삭제 순서 및 수동 유료 경계 약 60~110줄 추가 예상. Verify는 호출부·경계 테스트 대상이다. |
| `store/{api,application/view_sync,view/view_store,view/view_rows}.py`, `sync/view_ingest.py`, `ui/src/{api/types.ts,components/ProjectSkipPaths.tsx}` | N9 정책 비교·이전 observation carry·진단 UI 약 55~105줄 추가. 기존 DDL과 tag reader/writer는 유지한다. 전체 약 180~250줄 삭제, 510~855줄 추가 예상이다. 시험은 제외한 추산이다. |

## 회귀 시험 계획

### Git 대조와 번들 성능

1. 임시 repo/HOME을 만들고 시스템·전역 설정과 `core.excludesFile`을 격리한다. 패턴 배열을 순서 그대로 루트 `.gitignore`의 UTF-8 바이트로 쓰고, 파일·디렉터리·심볼릭 링크를 타입대로 실제로 만든다. `git check-ignore --no-index -z -v -n --stdin`의 NUL 레코드를 읽는다. `!`로 다시 포함된 항목 및 패턴 없는 레코드는 포함, 종료 128은 fixture 오류다. 디렉터리 질의는 Git이 실제 타입을 읽도록 이름에 인공 슬래시를 붙이지 않는 경우와, slash 입력의 차이를 따로 검증한다. 추적 파일에서도 `--no-index`를 사용한다. [git-check-ignore](https://git-scm.com/docs/git-check-ignore)
2. 명세 표 전 항목에 양성·음성과 마지막 일치 행을 둔다. 중첩 제외→재포함, 상위 예외, `build/**`와 `build/`, 두 차례 부정과 중복 규칙, no-op·앞 공백·끝 공백/탭·BOM, 독립 `**`, 클래스와 비ASCII 바이트 수를 검증한다. 예외 표의 요소 안 연속 별표·POSIX 클래스·역순 범위·이스케이프 구분자는 preview/apply의 전체 거절과 수동 편집의 fail-closed까지 단정한다. `core.ignorecase` on/off, `core.precomposeunicode` on/off, 대소문자 구분/무시 APFS와 Linux, repo 설정 없는 정상 프로젝트, 실제로 다른 엔트리와 같은 엔트리의 alias를 시험한다. Git 패턴 matcher와 raw admission 제한은 별도 assertion으로 확인한다.
3. Apple Git 2.39.5와 시스템 Python 3.9.6에서 리뷰 스크립트를 재실행해 46개 경로와 차이 15개를 확인했다. 구현된 어댑터는 받아들인 모든 행에서 Git과 제외 여부가 동일해야 한다. 다른 지원 Git 버전과의 차이도 동일 기준을 사용한다. 제품 어댑터 검증은 구현 단계 작업이다.
4. 시스템 Python 3.9와 배포 지원 Python에서 각 host의 설치된 bundle로 entry import, 편집 hook·수동 recall·sync를 실행한다. 빈 정책은 pathspec 로드 0회, cache hit는 재컴파일 0회, 배열 재배열·Git 설정 변경은 각각 cache key 변경 1회를 확인한다. cold/warm import와 규칙 수·깊이별 p50/p95를 기존 hook budget과 대조한다. 라이선스·대응 소스 위치·vendor 파일 manifest/해시·zip 또는 cached bundle 복사 결과도 확인한다.

### 실제 writer로 만드는 상태 fixture

모든 project/HOME/SQLite/checkout/설정과 provider는 격리한다. fixture용 provider는 실제 entry 뒤에서 서명이 맞는 모의 답을 돌려주고 요청 kind·stable key·개수를 기록한다. production writer로 설정, 원문, stage, frontmatter, queue, review/replace, receipt, suppression, transaction을 만든다. 테스트에서 checkpoint 직전·직후 잠금과 process barrier를 삽입할 수 있다. SQLite `INSERT/UPDATE`나 손으로 만든 frontmatter로 판정 근거를 대체하지 않는다.

| 표의 칸 | 실행할 실제 writer·중단 지점 | 각 칸에서 단정할 개수와 상태 |
|---|---|---|
| S01~S05, S09~S10, T01~T05, T24, T26 | 프로젝트 설정 API/skill과 원자적 파일 변경, sync owner와 raw discovery, compile enqueue/claim을 정상 호출한다. T24는 source observation, 첫/마지막 stage page와 cursor commit 앞뒤를 각각 끊고 새 store 객체로 읽는다. T26은 dashboard preview/apply와 Git·linked 설정 변경을 끼운다. | A/B별 membership, FTS·semantic 적격 수, dataset head·stage 게시/abandon 수, 디스크 카드 수, queued/claimed/settled 수, preview mismatch 결과·설정 바이트를 표대로 단정한다. S01의 A는 추출/검수뿐 아니라 fingerprint 쓰기·카드 embed도 0, B는 기존 상태를 유지한다. |
| S06~S08, S11~S15, T06~T12, T17, T19, T22~T23, T25 | 정상 compile로 생성·replace·검수 진입, schema3 ingest로 카드의 유래를 만든다. 설정을 추출 발송 전/응답 뒤, 검수 결과·파일·원장·cursor commit 사이에서 바꾼다. | T06의 영수증 1과 T07의 호출 0, 미호출 source/verify에서 영수증 0을 구분한다. 이미 남은 검수·게시 증거는 기존 ACK로 재생한다. |
| S11·S13·S14·S15·S18 추가 가시성 | 실제 sync의 제외·해제 사이 A의 snapshot SHA가 같은지 확인한다. S14·S15는 v1.1.16 compile·verify가 쓴 카드를 1.1.17에서 처음 ingest한다. S13은 실제 generated writer와 unpaid verify 정산을 거친다. S18은 SHA·compile 입장 변화 없이 출력 경로만 되살린다. | S11·S14·S18의 새 event·큐·카드 재작성·과금 0, 현재 증명에 따른 후보 1. S15는 stale 카드의 기존 lifecycle refresh로 1/1. S13은 기존 generated 하나에서 검수 1회·추출과 추가 세대 0·검수 후 후보 1. `already_compiled_revision`은 T30처럼 실제 event를 회수하는 경우에 따로 확인한다. |
| S18~S19 | S18은 출력 경로로만 숨긴 기존 head와 현재 지문이 맞는 카드를 준비한다. S19는 Git에서 원문을 삭제하고 기존 lifecycle archive를 거친다. | S18의 공개 후보 1장·바이트 및 새 작업 0, S19의 archive 1과 shared refresh 0을 확인한다. |
| S20~S22·S31, T05·T12·T31 | 실제 lifecycle·hook writer와 출시 정산 job을 사용한다. 대상 제외를 발송 전과 응답 후에 각각 넣고 같은 SHA에서 해제한다. no-candidate job commit 뒤 cursor를 제거하는 대조를 둔다. | 미시도만 해제 후 첫 발송한다. 정책 거절 영수증이 있는 revision은 해제 뒤 발송·쓰기 0이다(T46). 얼린 답을 가진 job의 정지는 T49에서 확인한다. T31 기존 작업과 receipt 1, 후속 등록·호출 0. |
| S23~S24 | 실제 카드 writer로 하드 한도를 1바이트 넘기는 fixture와 수동 저장 경합을 만든다. 동일 입력 sync를 반복하고, Git에 남지 않은 별도 원문을 기존 lifecycle로 보관·제거해 용량을 확보한다. | 설정 즉시 적용, 첫 head 게시 1, 같은 스캔에서 capacity와 manifest 합계 일치. 빠진 카드 1·추가 wake 0·두 번째 head 변경 0. 공간이 확보된 다음 정규 sync에서 기존 증명으로 복귀 1·추가 추출과 검수 0. |
| S30 | S07을 실제 compile 및 verify writer로 만들고 B만 편집한다. 기존 lifecycle pass를 실행하고 B의 정상 compile에서 별도 B 전용 D를 쓰고 검수한다. 같은 pass를 재실행한 뒤 A 제외를 유지한 채 B를 다시 편집하고 lifecycle을 재실행한다. | C 대상 B refresh event·큐 각 0, 두 번째 B 편집에서 신규·대체 event 0. C의 retire 대상·archive·분리 0, 이미지 1·후보 0. 첫 B→D만 1/1로 후보 1, 같은 입력의 다음 회차 추가 호출 0. 두 번째 B 편집에서는 lifecycle만 실행해 C 대상 효과를 따로 센다. |
| S16~S17, T13~T16, T18, T21, T27~T28 | 두 Git ref와 두 연결 checkout, index/HEAD/ref 변경 및 alias를 사용한다. Git 명령과 fake monotonic으로 경합을 만든다. T16은 확정 1개 분량을 다음 회차에 주고, T27~T28은 Selector 전·반환 직전만 각각 만료시킨다. dev 변화는 같은 inode를 반환하는 관측 경계만 바꿔 writer/reopen을 실행한다. | view별 head/eligible·recall·Selector·capture, 기존 삭제 보류 기록, stale publish 0과 호출 수를 단정한다. recall 두 타임아웃 모두 반환·capture 0, Selector는 각각 0회와 1회다. |
| T29 (후속 항목의 현재 동작 확인) | 실제 v5 capture writer와 기존 default teacher entry를 격리 환경에서 사용하고 모의 provider의 stdin 진입을 관찰한다. | 설정 저장 뒤 신규 capture 0과 이전 허용 사례에서만 teacher 입력 1을 따로 센다. 본 기능 합격 조건에서 기존 사례의 egress 차단을 주장하지 않는다. |
| T30 | 미지원 문법 네 가지를 대시보드 apply와 수동 파일 교체에 각각 사용한다. 정상 B와 A에 걸린 기존 큐는 실제 writer에서 만든다. | 한정된 디렉터리에서는 A만 원문·후보·runnable 0, B 각 1. 진단의 뷰·줄 번호·범위를 읽고 수정한 뒤 해당 event가 `already_compiled_revision`으로 resolve하는지와 새 event 0, 과금 0을 단정한다. |
| S25~S29, T32 | 출시와 현재 writer로 후보 없음·일반 실패·검수 부정·stale 카드를 만든다. 큐 retention 후, cursor 제거 후, 전체 판정 불가 해제 후에 각각 관측한다. | 현재 영수증 hit와 카드 hit는 0/0. S27은 태그 종료 뒤 아직 영수증 없는 revision 1건만 1/0. S29는 실제 변경·추가만 2/2. |
| T33~T35 | T33은 세 줄 구분자가 든 파일을 만들고 제품의 원문 enqueue·실제 인용 입력 writer를 거절 경계까지 실행한다. T34는 실제 Git `include`·`includeIf`와 worktree 설정의 우선순위를 써서 값만 바꾸고 조회 횟수를 센다. T35는 T13의 신호 지점에서 추적된 설정과 SHA가 다른 ref로 실제 checkout한다. | T33의 기존 helper 반환값과 두 설정에서 입장 0, T34의 값별 정책 digest·stage 게시·membership·live recall 및 관측 경계당 조회 1, T35의 stale publish 및 중간 후보 0·fresh head 1·다른 view 무변경을 단정한다. 세 칸 모두 추출·검수 0이다. |
| U01~U12, U16~U17·U21 | v1.1.16의 실제 설정·sync·compile·verify·retention writer로 cursor·카드·열린/완료 행을 만든다. 설정 불변, UI 변경, `baseGen` 지연, 첫 sync 전후 중단을 독립 입력으로 둔다. | 출시 seed·seal·membership 읽기 없이 현재 허용 revision을 발견한다. 기존 완료 행에서 소급 영수증 0. 증명별로 무료 수와 최초 비용을 분리한다. |
| U13~U15·U18~U20, T40 | 실제 잠금과 v3 writer에 대해 JSON 절단·0644·hardlink 또는 보관/교체 실패를 주입한다. pending·동결·신규를 상한보다 많이 준다. | 정상 raw 스캔에서 발견과 안전한 게시가 계속되고, 보관 원본과 CAS를 확인한다. cursor를 못 쓰는 두 번째 pass도 앞선 완료를 건너뛴다. UI apply는 cursor 사유 409가 0이다. |
| U22 | 현재 worker가 영수증을 쓴 동일 DB를 격리된 태그 worker로 종류 검증, summary, `maintain`, 적격 기존 job 순으로 열고 현재 worker로 복귀한다. 삭제 판정 대조군의 원문은 없어도 새 kind는 유지한다. | 태그 generic setter의 새 kind 거절, 원장 open 성공, receipt 레코드 바이트와 `updated_ns` 불변, 기존 kind writer 성공. 태그의 호출과 현재 복귀 hit를 따로 센다. |
| U23~U24, T24 | 현재와 태그 head를 각각 게시하고 원문 한도 초과/읽기 실패 후 실제 Git commit과 현재 정책 고정을 만든다. 별도 대조는 정책을 쓰기 경계에서 바꾼다. | 현재 head 게시·다음 동일 관측 변경 없음. 동일 view의 허용 compiled 카드 A는 carried membership 1·recall 1, 실제 raw 바이트 불일치는 반환 0. 새 신뢰·삭제·paid 0, 실제 정책 경합이면 변경 전 stage 게시 0. |
| T19, T36~T39 | 현재 정산 writer로 같은 초·같은 바이트의 별도 event와 다른 trigger를 만들고, 실제 과금 entry/응답/receipt/claim ACK 경계에서 중단한다. 부재 CAS에는 원문 삭제·복귀와 다른 branch를 쓴다. | 한 revision 결과 1건, 중단 상한과 다음 회차 0, 같은 키의 반복 발송 차단. 실제 부재에서만 삭제하고 다른 경우 `updated_ns`·hash·payload를 보존한다. |
| T41~T44·T48 | 기존 engine worker에서 fake transport timeout 일정, 2 CLI fallback, overflow split, C5a intent 정산과 durable base checkpoint 뒤 split 중단을 실행한다. | 정상 호출은 공유 crash 슬롯 0, 중단 추가 발송 최대 1. T48 이중 중단에서 기존 원본으로 게시 1, 검수 1, 결과 `cards_written` 1, 그 뒤 paid 0. |
| T46·T49 | 실제 candidate writer와 정책 토글로 정책 거절 영수증을 만들고, 답을 얼린 직후 원문을 제외해 job을 멈춘다. 재개 전 대상 image를 바꾸거나 지운다. | 해제 0/0(`source_extraction_recorded`), 쓰기·split 0, 지운 카드 부활 0, 다음 revision 1/1. |
| T50 | 원문 한 경로의 100 revision을 실제 source writer로 정산하고 브랜치·index·worktree의 blob 존재를 서로 독립적으로 구성한다. | 부재 99 삭제·현재 1 보존, 보호 대조는 2 보존. pass당 Git 32회·250ms 예산을 가짜 시계와 timeout으로 단정하고 불명·CAS 경합에서 행 유지. |
| T51 | 실제 writer의 대형 영수증 fixture에서 ref·tip 질의를 여러 pass로 나누고 증거 commit 뒤 프로세스를 다시 연다. Ref 추가·index 변경을 삭제 전 넣는 대조를 만든다. | 매 pass의 완료 위치와 subprocess·질의·시간 한도, 미완료/경합 행의 삭제 0, 완전 부재 4,095행 삭제를 단정한다. |
| T52 | 비어 있다. | 해당 없음. |
| T53 | 실제 Git stash를 여러 개 쌓아 이전 항목과 untracked 부모에 서로 다른 원문 키를 보존한다. Git writer로 원격 추적 ref·tag도 독립적으로 저장한다. | stash/ref만 가진 revision의 영수증 보존, pop/checkout 뒤 같은 SHA hit와 추가 과금 0, 모든 보호 경로가 사라진 뒤에만 삭제. |
| T54 | T46의 실제 종결 행에서 manual recompile writer를 호출하거나 raw writer로 revision을 바꾼다. | 동일 입력 신규 큐 0, 수동 갱신 1 또는 새 SHA 영수증 insert 1, 각각 추출·검수 1. |
| T45~T47 | 실제 승인 writer로 수동 재컴파일을 쓰고, 정책 거절 영수증·충돌된 카드 이미지·stable read 직전 새 revision을 각각 주입한다. | 수동만 자동 상한 예외, 성공의 receipt CAS 갱신, 오래된 SHA의 신규 event 정산 0, 동일 정책·target의 7일 반복 호출/등록 0. |
| U25~U26, T39 | 태그의 기존 무료 guards와 현재 영수증을 각각 조성한다. 현재 원장의 full 페이지를 끊어 앞 2,000 무료 키와 뒤 1,000 최초 paid 키를 처리한다. 다른 branch·연결 checkout·실제 부재를 각각 확인한다. | 기존 guard 소급 seed 0, 유료 tail 1,000개 각 1회, 다음 full sweep 0. 영수증 branch 왕복 비용 0/0. |
| U27·U28 | 실제 verify writer로 pending과 worker 무료 판정 입력을 만들고, 현재 sweep에서 scope 행을 쓴 뒤 ref를 삭제한다. | cursor 실패를 반복해도 무료 키의 grant 소비 0, paid tail 1회. 미사용 branch scope 삭제 1·대조 0, 같은 revision 재발견 0/0. |

업그레이드 fixture는 기존 태그 harness(`wiki/compile/tests/release_tags.py`, `wiki/intake/tests/tagged_cursor_input.py`, `wiki/pipeline/tests/tagged_v1_ledgers.py`)를 사용한다. 과금 횟수는 synthetic provider의 실제 진입을 센다. 동일 DB·원장을 다른 프로세스로 다시 열어 durable 상태를 확인한다. 이 문서의 현재 단계는 정적 소스 대조와 회귀 계획이다.

### 칸별 회귀 시험

시험 경로는 저장소 루트를 기준으로 쓴다. 각 칸은 실행하는 시험과 대조하는 상태를 함께 적는다. `test_discovery_grant_scale.py`(U08·U15·U26), `test_source_retention_scale.py`(T51), `test_release_source_receipts.py`의 U02, `test_excluded_target_settlement.py`의 U01 첫 시험은 도메인 검사에서 작은 규모로 같은 개수·상태·유료 호출 수·페이지 상한을 단정한다. 같은 시험의 전체 규모(499개 영수증과 1건 누락, 무료 100개와 유료 60개, 무료 키 2,000개와 50개 배치 20회, archive tree 320개와 만료 영수증 4,095개, release 원문 500개, 출시 verified 카드 500장)는 각 모듈의 `*Large` 클래스가 `MEMVANE_SCALE_TESTS=1`일 때만 실행하며, `npm run test:scale`이 `tests/e2e/wiki-receipt-scale.test.mjs`로 돌린다. T29는 `test_teacher_payload_121.py`에서 직접 실행하는 기존 사례 발송 대조군이다.

| 칸 | 시험 |
|---|---|
| S01 | `memvane/host/tests/integration/test_edit_recall.py`<br>`test_s01_t04_file_rule_is_applied_to_edit_query_before_capture`<br>제외 파일의 편집 hook에서 recall·capture 진입 여부를 이웃 파일과 대조한다. |
| S02 | `memvane/store/tests/integration/test_s_card_sources.py`<br>`test_s02_s11_s18_t01_citation_policy_preserves_card_and_reuses_current_proof`<br>제외 전후 동일 카드 바이트와 현재 head의 원문 membership·후보를 대조한다. |
| S03 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_s03_s04_s07_s10_skip_policy_counts_descendants_and_mixed_citations`<br>제외 디렉터리 아래 원문과 카드 경로를 목록으로 대조한다. |
| S04 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_s03_s04_s07_s10_skip_policy_counts_descendants_and_mixed_citations`<br>중첩 디렉터리에서 제외한 자손과 남긴 이웃의 수를 비교한다. |
| S05 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s05_only_the_negated_file_reenters_and_publishes_a_card`<br>부정 패턴으로 다시 허용한 원문 하나만 처리해 카드 게시를 확인한다. |
| S06 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s06_s14_released_legacy_card_is_hidden_and_returns_without_rewriting`<br>태그 writer의 verified 카드가 제외 시 숨겨지고 해제 시 같은 바이트로 돌아온다. |
| S07 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_s03_s04_s07_s10_skip_policy_counts_descendants_and_mixed_citations`<br>두 원문 중 하나가 제외된 혼합 카드와 각 원문의 membership을 따로 확인한다. |
| S08 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s08_s13_and_t08_excluded_review_closes_unpaid_and_reloads_same_image`<br>제외된 원문의 검수 행을 유료 판정 없이 종결하고 generated 파일을 대조한다. |
| S09 | `memvane/settings/tests/unit/test_skip_patterns.py`<br>`test_s09_canonical_or_distinct_file_spelling_and_symlink_rejection`<br>`memvane/wiki/intake/tests/integration/test_source_enqueue.py`<br>`test_s09_sync_does_not_enqueue_symlinked_input`<br>`memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_s09_text_symlink_fails_a_skip_aware_raw_scan_without_changing_cursor`<br>동일 엔트리의 다른 표기, 독립된 파일, 심볼릭 링크의 원문 판정을 대조한다. |
| S10 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_s03_s04_s07_s10_skip_policy_counts_descendants_and_mixed_citations`<br>혼합 인용 카드의 게시 자격을 각 원문의 제외 판정과 대조한다. |
| S11 | `memvane/store/tests/integration/test_s_card_sources.py`<br>`test_s02_s11_s18_t01_citation_policy_preserves_card_and_reuses_current_proof`<br>원문 제외를 풀고 같은 revision 증거로 카드가 다시 검색되는지 확인한다. |
| S12 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s12_t23_replace_row_survives_a_stop_before_source_ack`<br>replace 검수 행을 남긴 시점에 중단한 뒤 재개해 같은 대상을 처리한다. |
| S13 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s08_s13_and_t08_excluded_review_closes_unpaid_and_reloads_same_image`<br>같은 image hash로 검수 1회. 추출 영수증 기록 뒤 cursor 삭제·재발견에서 추출 0, 최종 membership·후보 각 1. |
| S14 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s06_s14_released_legacy_card_is_hidden_and_returns_without_rewriting`<br>태그 verified 이미지와 지문을 읽고 제외 왕복 전후 바이트를 비교한다. |
| S15 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s15_lifecycle_refreshes_a_stale_legacy_card_on_reentry`<br>옛 revision을 인용한 카드를 해제한 뒤 lifecycle refresh와 후속 검수로 갱신한다. |
| S16 | `memvane/wiki/lifecycle/tests/integration/test_lifecycle_stale_branch_tips.py`<br>`test_s16_a_newly_excluded_source_on_another_branch_preserves_its_held_card`<br>다른 branch가 보호하는 원문의 카드는 제외 뒤에도 파일과 보류 이력을 유지한다. |
| S17 | `memvane/store/tests/integration/test_blob_store.py`<br>`test_s17_linked_view_can_bind_with_inherited_settings`<br>`memvane/sync/tests/integration/test_schema3_worktree_view.py`<br>`test_s17_linked_rules_are_local_and_cannot_reinclude_a_main_exclusion`<br>연결 checkout의 로컬 규칙과 상속 규칙을 적용해 각 view의 후보를 대조한다. |
| S18 | `memvane/store/tests/integration/test_s_card_sources.py`<br>`test_s02_s11_s18_t01_citation_policy_preserves_card_and_reuses_current_proof`<br>카드 출력 경로가 과거 규칙과 일치해도 현재 인용이 허용되면 검색된다. |
| S19 | `memvane/wiki/compile/tests/cells/test_age_prune.py`<br>`test_s19_skip_paths_apply_to_coverage_citations_not_output_paths`<br>실제 archive writer에서 남는 카드의 인용이 삭제 대상의 나머지 원문을 모두 덮는지 확인한다. |
| S20 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s20_t05_queued_refresh_is_inactive_then_recovers_the_same_event`<br>제외 중 유지한 이벤트 ID 하나로 해제 후 원문 작업을 재개한다. |
| S21 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s21_tagged_pending_only_event_recovers_without_a_new_event`<br>출시 편집 hook이 남긴 이벤트를 현재 worker가 같은 ID로 회수한다. |
| S22 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s22_reopens_the_same_sha_once_without_waiting_for_cooldown`<br>`test_s22_does_not_repay_for_a_settled_reentry_after_another_toggle`<br>대상의 원문을 다시 허용하고 cooldown 안에서 같은 SHA를 한 번 갱신한다. |
| S23 | `memvane/sync/tests/integration/test_skip_freshness.py`<br>`test_s23_s24_capacity_preserves_published_card_and_later_admits_the_tail`<br>한도에서 빠진 카드를 디스크에 보존하고 공간을 확보한 뒤 다시 게시한다. |
| S24 | `memvane/sync/tests/integration/test_skip_freshness.py`<br>`test_s23_s24_capacity_preserves_published_card_and_later_admits_the_tail`<br>`test_s24_hidden_published_card_consumes_bytes_and_dashboard_counts_the_tail`<br>기존 게시 카드와 새 카드를 함께 관측해 한도 초과 시 기존 카드가 유지되는지 확인한다. |
| S25 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_s25_s28_receipts_reuse_previously_extracted_directory_on_each_toggle`<br>제외 디렉터리를 다시 열면 이전 추출 영수증으로 같은 원문을 정산한다. |
| S26 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s26_settled_same_sha_does_not_retry_after_exclusion`<br>실제 terminal 영수증 1. cursor를 삭제한 재포함에서 추가 추출·검수·후보 0, membership 1과 영수증 유지. |
| S27 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s27_stale_legacy_source_with_a_tag_settlement_is_rediscovered_once`<br>출시 writer가 정산한 새 SHA만 한 번 추출. 태그 카드 바이트 보존·후보 0, membership·무후보 영수증 각 1, 다음 토글 0/0. |
| S28 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_s25_s28_receipts_reuse_previously_extracted_directory_on_each_toggle`<br>같은 디렉터리를 반복해서 제외·허용한 뒤 원문별 누적 추출 수를 대조한다. |
| S29 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s29_two_changed_or_added_sources_publish_after_directory_reentry`<br>허용한 원문 3개 중 수정·추가 두 건만 추출·검수 각 2. 검증 후보 2와 빈 source·verify 큐를 확인. |
| S30 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s30_lifecycle_does_not_refresh_the_hidden_mixed_card`<br>숨긴 혼합 카드의 원문을 다시 편집하고 그 대상의 추가 refresh·archive 수를 확인한다. |
| S31 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s31_j2_lifted_targets_stay_closed_and_the_next_revision_writes_them`<br>`test_s31_a_second_target_exclusion_closes_the_revision_after_its_paid_answer`<br>두 대상의 규칙을 하나씩 풀어도 각 event는 발송·쓰기 없이 `source_extraction_recorded`로 정산되고 영수증은 그대로다. 다음 revision이 한 번 추출해 두 대상을 쓴다. 재제외 뒤의 대상 복귀도 영수증으로 닫힌다. 추가 시험 `memvane/wiki/compile/tests/unit/test_compile_decisions.py` `test_retention_pages_are_bounded_in_bytes`: 보존 정리 페이지는 1MiB 이하로 나뉜다. `test_s31_an_auxiliary_round_closes_the_revision_without_another_split`: 앞 라운드가 대상 제외 거절을 만난 job의 route 이동은 `source_excluded_after_extract`로 닫히고 복구 pass는 split·추출·쓰기 0이다. `test_s31_an_unrelated_rule_change_before_the_split_retries_the_frozen_answer`·`test_s31_a_proof_change_in_the_manual_round_retries_the_frozen_answer`: 원문이 허용된 채 증명이 바뀌면 영수증 없이 재시도한다. 1차 라운드는 split 1회로 `alpha.md`·`beta.md`를 쓰고, 수동 섹션 라운드는 원문 추출 1회 그대로 writer 사다리를 끝까지 돌아 `terminal_failure`로 끝난다(이 fixture의 수동 섹션 쓰기는 이동이 없어도 실패한다). 「split·라운드 checkpoint 표」의 R4~R9: `test_s31_a_route_change_during_the_split_extraction_closes_the_revision`<br>`test_s31_an_unrelated_rule_change_between_the_dry_run_originals_retries_the_frozen_split`<br>`test_s31_an_unrelated_rule_change_before_the_dry_run_of_unverified_parts_retries_the_frozen_split`<br>`test_s31_an_unrelated_rule_change_between_the_dry_run_parts_retries_the_frozen_split`<br>`test_s31_an_unrelated_rule_change_in_the_verified_split_round_writes_the_remaining_part`<br>`test_s31_an_unrelated_rule_change_in_the_fallback_round_writes_the_remaining_original`<br>`test_s31_candidate_count_covers_the_ordinals_of_a_later_round` |
| T01 | `memvane/store/tests/integration/test_s_card_sources.py`<br>`test_s02_s11_s18_t01_citation_policy_preserves_card_and_reuses_current_proof`<br>게시한 인용 원문의 설정을 바꾼 뒤 이전 카드 바이트와 현재 검색 결과를 대조한다. |
| T02 | `memvane/store/tests/integration/test_s_card_sources.py`<br>`test_t02_policy_changed_after_stage_is_refused_then_new_stage_publishes`<br>stage 이후 설정을 바꾸면 이전 stage 게시가 거절되고 새 stage가 게시된다. |
| T03 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_t03_comment_change_rejects_the_old_stage_and_preserves_eligible_card`<br>규칙 주석만 바꿔 이전 stage를 거절한 뒤 허용 카드가 복귀하는지 확인한다. |
| T04 | `memvane/host/tests/integration/test_edit_recall.py`<br>`test_s01_t04_file_rule_is_applied_to_edit_query_before_capture`<br>편집 파일이 제외됐을 때 query hook에서 capture로 전달된 요청을 센다. |
| T05 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s20_t05_queued_refresh_is_inactive_then_recovers_the_same_event`<br>이미 큐에 넣은 refresh를 제외·해제한 뒤 원래 이벤트와 추출 수를 확인한다. |
| T06 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t06_t07_a_source_excluded_during_extraction_closes_the_revision`<br>발송 중 원문 제외에서 추출 1·검수 0, `source_excluded_after_extract` 1(후보 본문 없음), membership·후보 0. 같은 차단에서 새 추출 없음. 추가 시험 `test_t06_an_unrelated_rule_change_after_generation_retries_like_main`: 추출 직후 관계없는 규칙이 바뀌면 영수증이 없고, 다음 pass가 다시 추출(유료 2)해 카드를 쓰며 영수증은 `cards_written`, 큐 0이다. |
| T07 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t06_t07_a_source_excluded_during_extraction_closes_the_revision`<br>제외 해제 뒤 추출·검수·카드 0, event는 `source_extraction_recorded`, 큐 0, membership 1. 추가 시험 `test_t07_reexclusion_after_the_answer_checkpoint_closes_the_revision`: 답 checkpoint 직후 제외 뒤 해제해도 유료 1/0 다음 0/0이다. |
| T08 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s08_s13_and_t08_excluded_review_closes_unpaid_and_reloads_same_image`<br>제외가 먼저 적용된 검수 행의 종결 사유와 유료 호출 수를 확인한다. |
| T09 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t09_t10_paid_review_stays_unpublished_until_source_is_included`<br>검수 응답 뒤 원문을 제외하고 판정이 게시되지 않는지 검사한다. |
| T10 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t09_t10_paid_review_stays_unpublished_until_source_is_included`<br>제외를 해제한 뒤 이미 받은 검수 결과의 게시와 재호출 수를 대조한다. |
| T11 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_t11_t12_first_pass_after_rule_write_recovers_the_queued_sha_once`<br>설정 저장 직후 첫 sync에서 이미 큐에 있는 SHA를 추적한다. |
| T12 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_t11_t12_first_pass_after_rule_write_recovers_the_queued_sha_once`<br>같은 SHA를 다시 스캔하고 중복 큐와 남은 cursor 작업을 확인한다. |
| T13 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_t13_ref_moves_after_stage_and_requires_a_fresh_scan`<br>stage 뒤 branch ref를 바꾸고 이전 관측이 게시되지 않는지 확인한다. |
| T14 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_t14_head_moves_under_the_same_ref_after_stage`<br>같은 ref 이름 아래 HEAD가 이동한 경우 새 head로 재검사한다. |
| T15 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_t15_index_membership_changes_without_moving_head`<br>HEAD를 유지한 채 index membership만 바꿔 이전 stage의 게시 여부를 확인한다. |
| T16 | `memvane/store/tests/integration/test_s_card_sources.py`<br>`test_t16_expiry_before_the_stage_page_keeps_the_previous_head`<br>stage 페이지 직전 기한을 소진하고 기존 head를 다시 읽는다. |
| T17 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t17_t25_publish_recovery_acks_the_same_intent_without_reverification`<br>카드 파일 게시 직후 중단하고 같은 검수 intent의 재개·호출 수를 확인한다. |
| T18 | `memvane/store/tests/integration/test_s_card_sources.py`<br>`test_t18_device_renumbering_keeps_the_published_source_and_card`<br>파일 신원을 유지한 device 번호 변경에서 기존 원문과 카드가 보존된다. |
| T19 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t19_same_second_events_keep_distinct_ids_and_use_one_revision`<br>한 시각의 두 실제 이벤트 ID를 유지. worker 추출·검수·영수증·최종 후보 각 1, source 큐 0. |
| T21 | `memvane/recall/tests/integration/test_schema3_recall.py`<br>`test_t21_settings_change_after_read_never_reaches_selection`<br>카드 읽기 뒤 설정이 바뀌면 Selector 호출 전에 후보를 거절한다. |
| T22 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t22_first_review_row_without_its_card_is_closed_after_exclusion`<br>카드 파일이 없는 첫 검수 행을 원문 제외 뒤 종결하고 결과 행을 확인한다. |
| T23 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_s12_t23_replace_row_survives_a_stop_before_source_ack`<br>replace 작성과 source ACK 사이의 중단 뒤 같은 검수 행을 재사용한다. |
| T24 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_t24_rule_change_filters_carried_sources_with_an_over_bound_scan`<br>`test_interrupted_publish_keeps_the_old_head_and_the_next_pass_resumes`<br>`memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t38_verified_backfill_result_survives_the_claim_ack_and_cursor_loss`<br>원문 관측 후, 첫 stage 페이지 전, 마지막 페이지 후와 head 게시 전에 각각 중단해 이전 head를 확인한다. 재실행은 한도 밖 허용 원문만 이어받고 제외 카드의 검색·신규 큐는 0이다. |
| T25 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t17_t25_publish_recovery_acks_the_same_intent_without_reverification`<br>sync ACK를 중단한 뒤 같은 generation에서 intent 하나만 소비한다. |
| T26 | `memvane/ui/tests/integration/test_phase2_actions.py`<br>`test_t26_settings_preview_cannot_overwrite_a_reordered_array`<br>`test_t26_blank_patterns_are_part_of_the_preview_and_saved_order`<br>배열 순서·빈 줄을 바꾼 뒤 기존 preview로 덮어쓸 수 없는지 검사한다. |
| T27 | `memvane/recall/tests/integration/test_schema3_recall.py`<br>`test_t27_t28_policy_deadline_fences_selection_and_return`<br>Selector 진입 전 정책 증명 기한이 끝나면 호출과 반환을 모두 중단한다. |
| T28 | `memvane/recall/tests/integration/test_schema3_recall.py`<br>`test_t27_t28_policy_deadline_fences_selection_and_return`<br>Selector 이후 반환 직전 기한이 끝나면 선택한 결과를 전달하지 않는다. |
| T29 | `memvane/learning/tests/integration/test_teacher_payload_121.py`<br>`test_t29_preexisting_v5_edit_case_remains_admitted_after_the_path_is_excluded`<br>설정 저장 전 작성한 v5 사례의 teacher 입력과 제외 뒤 새 편집 capture를 대조한다. |
| T30 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_t30_bad_pattern_is_scoped_to_its_known_prefix_and_recovers_in_place`<br>`memvane/ui/tests/integration/test_phase2_actions.py`<br>`test_t30_manual_unsupported_pattern_reports_line_and_scope`<br>미지원 줄의 실제 디렉터리 범위와 줄 번호를 확인하고 설정 복구 뒤 다시 관측한다. |
| T31 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_t31_claim_advances_the_cursor_before_the_job_can_be_consumed`<br>`memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t36_t38_lock_busy_after_receipt_retries_only_the_discovery_ack`<br>큐 commit 뒤 cursor ACK를 잃고 정산한 동일 SHA가 전체 발견과 재토글에서 추가 추출·후보 없이 membership 1을 유지한다. |
| T32 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t32_interrupted_unknown_policy_does_not_requeue_completed_work`<br>`memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_t32_invalid_rule_over_the_root_preserves_four_same_sha_inputs`<br>네 원문을 다시 허용할 때 무효 규칙, head 직후 중단, 보류 검수와 부정 판정을 거쳐 같은 SHA 네 개의 membership·영수증과 추가 유료 호출 0을 대조한다. |
| T33 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_t33_policy_exclusions_do_not_enter_the_cursor_or_pending_capacity`<br>허용되지 않는 원문 경로가 cursor와 pending 한도를 쓰는지 검사한다. |
| T34 | `memvane/store/tests/integration/test_s_card_sources.py`<br>`test_t34_effective_ignorecase_change_invalidates_previous_stage`<br>`memvane/wiki/intake/tests/integration/test_source_enqueue.py`<br>`test_t34_a_sync_batch_observes_the_skip_policy_once`<br>유효 Git 설정이 바뀐 stage를 거절하고 sync 배치의 정책 조회 횟수를 센다. |
| T35 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_t35_changed_ref_carries_new_settings_and_source_bytes`<br>checkout 전환으로 달라진 설정·원문 바이트로 현재 view를 다시 게시한다. |
| T36 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t36_excluded_backfill_source_retries_without_acknowledging_the_revision`<br>`test_t36_settled_backfill_job_retries_without_acknowledging_the_revision`<br>`test_t36_t38_lock_busy_after_receipt_retries_only_the_discovery_ack`<br>`test_t36_target_exclusion_retries_without_acknowledging_the_revision`<br>영수증 commit 뒤 ACK 락이 바쁘면 큐·정산을 재확인하고 추출은 반복하지 않는다. 해제 뒤 재발견에서 대상 제외 영수증은 정산되고(큐 0), 미시도 revision만 다시 큐에 든다. |
| T37 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t37_interrupted_base_retries_once_and_then_writes_a_terminal_receipt`<br>`memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t37_interrupted_base_recovers_once_and_verifies_the_accepted_answer`<br>한 번 중단 뒤 복구는 2/1·결과 영수증 1, 두 번 중단은 2/0과 interrupted 영수증 1. 다음 pass 0. 추가 시험 `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py` `test_t37_replacement_jobs_and_engines_share_two_ambiguous_entries`: 회수로 job ID 3개·엔진 2개가 바뀌어도 모호한 진입은 revision당 2회로 끝난다. 추가 시험 `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py` `test_t37_known_writer_deferral_leaves_the_revision_crash_retry_unused`: 응답 뒤 알려진 보류는 crash 재시도 슬롯을 쓰지 않는다. |
| T38 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t36_t38_lock_busy_after_receipt_retries_only_the_discovery_ack`<br>`test_t38_verified_backfill_result_survives_the_claim_ack_and_cursor_loss`<br>`memvane/wiki/compile/tests/cells/test_compile_loop_110.py`<br>`test_t38_a_lost_refresh_settlement_reuses_the_result_receipt`<br>refresh 정산, backfill 정산 및 claim ACK에서 중단한 뒤 cursor를 삭제해도 기존 영수증과 검수된 후보 수를 유지한다. |
| T39 | `memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t39_branch_round_trip_retains_receipts_until_the_revisions_disappear`<br>`memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t39_branch_round_trip_is_free_until_retention_proves_the_revision_absent`<br>`memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t39_receipt_replaced_by_the_writer_survives_the_delete_cas`<br>feature 왕복과 미완료 관측에서 영수증을 보존한다. 완전 부재 뒤 첫 재등장은 1/1, 다음 회차는 0/0이며 원장 교체 CAS 경합의 삭제는 0이다. |
| T40 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_t40_lagging_current_cursor_rediscovery_uses_receipts_per_revision`<br>현재 cursor가 늦으면 full 모드에서 현재 revision 영수증별로 정산한다. |
| T41 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t41_two_durable_timeouts_keep_the_source_entry_available_for_success`<br>두 번의 내구 전송 실패와 재시도 기한을 거쳐 base 성공 횟수를 확인한다. |
| T42 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t42_unknown_engine_attempt_can_fall_back_without_consuming_the_crash_slot`<br>두 extractor를 순서대로 실행하고 정상 fallback의 공유 중단 슬롯 사용 여부를 확인한다. |
| T43 | `memvane/wiki/compile/tests/receipts/test_superseded_revision.py`<br>`test_t43_budget_split_publishes_only_the_replacement_parts`<br>base·split 2, 대체 후보 검수 1, 원본 후보 0, cards_written 영수증 1과 공유 슬롯 0. |
| T44 | `memvane/wiki/compile/tests/cells/test_discard_revival_and_recovery.py`<br>`test_t44_partial_discard_wait_reopens_the_source_only_after_the_intent_settles`<br>`memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t44_repeat_writer_rejection_closes_the_durable_answer_without_another_extraction`<br>`memvane/wiki/compile/tests/cells/test_discard_revival_and_recovery.py`<br>`test_c5a_concurrent_post_extract_discard_pending_defers_without_repeat_billing`<br>미결 discard intent와 반복 writer 거절에서 각각 재진입 허용 여부와 발송 수를 센다. |
| T45 | `memvane/wiki/compile/tests/cells/test_discard_revival_and_recovery.py`<br>`test_c6cd_t45_approved_manual_recompile_replaces_the_automatic_receipt`<br>`memvane/wiki/compile/tests/cells/test_discard_revival_and_recovery.py`<br>`test_t45_failed_manual_recompile_keeps_the_automatic_receipt_and_discard`<br>실제 자동 무후보 영수증을 승인 수동 성공이 대체하고 1/1. 실패 1/0은 기존 영수증과 폐기 이미지 유지, 다음 큐 0. |
| T46 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t46_j2_a_lifted_exclusion_closes_unpaid_with_the_policy_receipt`<br>`test_t46_deleted_target_settles_its_policy_receipt_before_paid_admission`<br>해제 뒤 같은 revision의 event는 발송·쓰기 없이 `source_extraction_recorded`, 영수증·대상 바이트 그대로다. 대상을 지운 뒤의 전체 재발견도 영수증으로 정산한다. |
| T47 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t47_discovery_never_settles_a_new_edit_with_the_previous_revision_receipt`<br>안정 읽기 직전 원문을 바꾼 뒤 이전 영수증이 새 이벤트를 닫지 않는지 확인한다. |
| T48 | `memvane/wiki/compile/tests/receipts/test_superseded_revision.py`<br>`test_t48_two_interrupted_splits_publish_the_checkpointed_original`<br>`memvane/wiki/compile/tests/receipts/test_superseded_revision.py`<br>`test_t48_interrupted_split_recovers_without_requesting_the_original_again`<br>base 재발송 0. 복구 split 성공과 이중 중단 뒤 원본 게시는 각각 추출 3·검수 1·영수증 1, 이후 0. |
| T49 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_j1_a_frozen_compile_work_stops_at_the_receipt_after_the_lift`<br>`test_j1_a_frozen_answer_is_not_written_over_a_newer_target_image`<br>`test_j1_a_frozen_answer_does_not_resurrect_a_deleted_target`<br>`test_j1_a_frozen_oversized_answer_pays_no_split`<br>`test_j1_a_frozen_capacity_answer_stops_at_the_receipt`<br>얼린 답(`CompileWork`·`CapacityWork`)을 연 재개 job이 정책 거절 영수증에서 멈춘다: 발송·split·쓰기 0, 지운 카드 부활 0, 영수증 그대로, 큐 0. |
| T50 | `memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t50_retention_reaps_old_revisions_while_the_path_remains`<br>`memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t51_worktree_observation_resumes_after_the_git_budget`<br>`memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t50_deadline_prevents_a_new_git_process_at_250_milliseconds`<br>한 경로 100행에서 99행 삭제, index·worktree 보호 대조 포함. 250ms에서 새 Git 실행 0, 실제 Git 호출 상한 32. 추가 시험 `memvane/wiki/pipeline/tests/integration/test_retention.py` `test_t50_attributes_without_a_content_filter_still_reap_old_revisions`: `* text=auto`에서는 옛 revision 3행을 삭제하고 CRLF 현재 revision 1행을 보존한다. `filter` 속성에서는 4행 모두 보존한다. `test_t50_crlf_checkout_of_a_mixed_line_ending_blob_keeps_its_receipt`: `*.md text eol=crlf`에서 CRLF+LF 혼합 blob을 checkout하면 디스크가 모두 CRLF가 되어 `oid`·`lfOid` 어느 쪽도 blob과 같지 않다. tree나 index가 그 blob을 가지면 blob의 단독 LF를 CRLF로 바꾼 바이트의 OID를 대조해 1행을 보존하고, 마지막 보유자가 사라진 뒤 1행을 삭제한다. `test_t50_attribute_blobs_are_read_in_bounded_chunks_with_their_trailers`: `.gitattributes` blob 읽기도 호출당 `MAX_QUERIES` 이하로 나누고, 개행 트레일러가 어긋난 응답은 페이지를 보존·건너뛴다. `test_t50_non_git_receipts_follow_the_files_under_every_source_root`·`test_t50_an_unproved_non_git_page_is_kept_and_the_sweep_moves_on`: Git 밖 프로젝트는 source root 없이는 판정하지 않고(`nongit_roots_unknown`), 관측 중 stat이 바뀌면 삭제 0(`observation_changed`), 다른 source root로 옮긴 원문은 보존하고 사라진 원문 1행만 삭제한다. 링크를 거친 root처럼 증명할 수 없는 페이지는 보존하고 cursor를 넘긴다.<br>`memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t50_checkout_blobs_too_large_to_convert_do_not_hold_the_page`<br>`memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t50_converted_blobs_are_read_within_their_byte_bounds` |
| T51 | `memvane/wiki/pipeline/tests/integration/test_source_retention_scale.py`<br>`test_t51_batches_many_distinct_trees_across_retention_passes`<br>`memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t51_worktree_observation_resumes_after_the_git_budget`<br>`memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t51_final_observation_rejects_a_new_ref_or_index_entry`<br>320 tree·worktree 8개·4,096행에서 4,095행 삭제·1행 보존, 32회·64행·512 OID 상한. ref/index 변동 전 재확인에서 삭제 0. `test_t51_call_cap_halves_the_tree_batch_until_the_sweep_completes`: 한 pass의 첫 배치가 Git 호출 32회를 다 쓰면 다음 pass의 root tree 배치를 절반으로 줄여(질의 상한 4로 축소한 fixture) 만료 16행을 모두 삭제한다. `test_t51_a_path_deeper_than_the_git_budget_keeps_its_page_and_the_sweep_moves_on`: root tree 하나로도 32회 안에 끝나지 않는 깊이 28 경로는 페이지를 보존하고 cursor를 넘겨 sweep이 끝난다. `test_t51_output_limit_and_timeout_halve_the_batch_and_resume`: 한 번의 시간 초과·출력 상한은 배치를 절반으로 줄여 이어서 삭제하고, root tree 하나에서도 출력 상한이면 페이지를 보존·건너뛴다.<br>`memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t51_output_over_the_bound_at_one_root_tree_unproves_the_page_at_once` |
| T52 | 비어 있다(시험 없음). |
| T53 | `memvane/wiki/pipeline/tests/integration/test_retention.py`<br>`test_t53_old_stash_reflog_keeps_the_exact_source_receipt`<br>`test_t53_untracked_stash_remote_and_tag_protect_until_the_last_scope_disappears`<br>`memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t53_stash_pop_rediscovery_reuses_the_real_extraction_receipt`<br>이전 stash 항목, untracked 부모, 원격 ref와 tag가 유일한 보호자인 경우를 검사한다. stash pop 후 추출은 0이고 마지막 보호 ref가 사라져야 정리한다. 추가 시험 `memvane/wiki/pipeline/tests/integration/test_retention.py` `test_t53_checkout_aliases_protect_receipts_until_their_last_tree_is_gone`: precomposeunicode·ignorecase alias tree가 남아 있는 동안 보존 1, tag 삭제 뒤 삭제 1이다. |
| T54 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_t54_j2_a_policy_receipt_returns_only_with_a_manual_recompile_or_the_next_revision`<br>정책 거절 영수증 뒤 lifecycle·같은 revision event는 발송 0이고, 승인된 수동 재컴파일이 같은 키를 `cards_written`으로 갱신하며, 새 revision이 한 번 추출한다. |
| U01 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_u01_released_open_job_reuses_an_already_verified_source`<br>`test_u01_open_edits_require_the_current_event_and_verified_bytes`<br>출시 카드의 무료 증명·membership·eligible 각 500, 같은 열린 작업 1건, 유료 호출·소급 영수증 0이다. 다른 이벤트나 변경된 바이트는 무료 증명에서 빠진다. |
| U02 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u02_full_discovery_does_not_treat_tag_snapshot_as_an_extraction`<br>`memvane/wiki/compile/tests/receipts/test_release_source_receipts.py`<br>`test_u02_release_empty_extractions_are_rediscovered_once_then_only_an_edit_is_paid`<br>태그 worker가 무후보로 끝낸 500개를 현재 worker가 50개씩 열 번 처리한다. 다음 전체 발견은 500 hit이고 실제 편집 한 건만 추출·검수한다. |
| U03 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u03_file_rule_filters_the_tag_snapshot_without_touching_the_neighbor`<br>`memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u03_u05_u10_settings_apply_reopens_only_the_unproved_source`<br>`memvane/host/tests/integration/test_edit_recall.py`<br>`test_s01_t04_file_rule_is_applied_to_edit_query_before_capture`<br>출시 파일 규칙으로 남은 원문과 허용 이웃을 분리하고, 첫 현재 게시·검색·편집 capture에서 제외 원문을 걸러낸다. 카드 바이트는 유지한다. |
| U04 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u04_u05_old_exclusion_is_rediscovered_when_current_policy_allows_it`<br>`memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u04_source_policy_removal_reuses_one_card_and_creates_one_receipt`<br>설정으로 제외한 docs/notes-private 원문 두 개를 다시 허용하면 현 verified 한 건은 무료이고 나머지 한 건만 추출·검수한다. |
| U05 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u04_u05_old_exclusion_is_rediscovered_when_current_policy_allows_it`<br>`test_u05_bounded_diff_keeps_the_unaccepted_tail`<br>`memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u03_u05_u10_settings_apply_reopens_only_the_unproved_source`<br>출시 스캔·설정 변경 뒤 두 원문 중 증거가 없는 한 건만 추출한다. 한도를 넘는 입력에서는 미등록 tail이 다음 grant에 들어간다. |
| U06 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u06_tagged_pending_revision_is_rediscovered_even_if_its_sha_is_known`<br>`memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u06_tag_pending_waits_for_a_current_grant_before_extracting_the_new_revision`<br>추가 시험 `test_u06_release_acknowledged_grant_cannot_admit_a_new_source`와 `test_u06_expiry_uses_the_grant_writer_when_the_cursor_is_missing_or_damaged`는 출시 ACK 직후 중단, cursor 손상·누락에서 구 승인 1건의 만료 사유 `grant_expired_on_upgrade`와 구 승인으로 등록된 작업 0건을 확인한다. 태그가 남긴 pending을 새 full에서 한 건으로 관측하고 grant 전에는 큐 0, 승인 뒤 추출·검수 각 1, 후속 큐 0을 확인한다. |
| U07 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u07_edit_after_the_tag_scan_is_rediscovered`<br>`memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u07_only_an_edit_after_the_released_scan_uses_a_paid_entry`<br>출시 cursor SHA와 옛 카드 유지 중 발생한 실제 편집 한 건만 새 영수증·검수로 이어지며 이후 full은 무료다. |
| U08 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u08_missing_or_damaged_cursor_rediscovery_preserves_raw_files`<br>`memvane/wiki/compile/tests/integration/test_discovery_grant_scale.py`<br>`test_u08_missing_cursor_reuses_every_exact_receipt_and_extracts_the_single_miss`<br>cursor가 없을 때 500개 중 기존 영수증 499개를 재사용한다. 나머지 한 건만 추출해 다음 전체 발견에서 유료 작업이 없다. |
| U09 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_u09_tagged_merged_loser_stays_archived_on_reentry`<br>`test_u09_tagged_retirement_receipt_and_archive_survive_reentry`<br>`test_u09_current_extraction_receipt_keeps_the_merged_loser_archived_across_cursor_loss`<br>출시 retire·dedup 근거와 archive를 유지한다. 현재 두 카드의 검수는 대상마다 1회이며 병합 뒤 cursor 손실은 추가 추출·검수 0회, keeper만 1장이다. |
| U10 | `memvane/ui/tests/integration/test_phase2_actions.py`<br>`test_u10_u19_settings_write_leaves_a_release_or_damaged_cursor_to_discovery`<br>`memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u03_u05_u10_settings_apply_reopens_only_the_unproved_source`<br>tag base 지연과 손상 cursor 각각에서 대시보드가 설정을 한 번 쓴다. 다음 sync는 두 허용 원문 중 현 카드가 없는 원문만 추출·검수한다. |
| U11 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_u11_different_triggers_reuse_the_verified_revision`<br>`test_u11_lifecycle_and_upgrade_discovery_share_the_same_revision_job`<br>`test_u11_same_receipt_prevents_repeat_extraction_when_card_proofs_are_absent`<br>lifecycle·discovery 트리거가 같은 revision을 인계해도 동일 큐 작업·현 카드·무후보 영수증 중 해당 증거로 중복 발송을 막는다. |
| U12 | `memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u12_tagged_install_discovers_only_allowed_revisions_and_reuses_current_card`<br>설정 변경 여부와 태그 base 지연 여부의 네 조합에서 허용 membership 2, 현 카드 무료 1, 추출·검수 각 1과 다음 큐 0을 대조한다. |
| U13 | `memvane/wiki/intake/tests/integration/test_discovery_cursor_publication.py`<br>`test_u13_busy_grant_keeps_the_release_cursor_but_publishes_current_head`<br>`memvane/wiki/compile/tests/integration/test_discovery_grant_scale.py`<br>`test_u15_unwritable_cursor_recovers_new_cards_in_two_grants`<br>실제 공용 락에서 이전 cursor와 승인한 grant를 유지한 채 새 head를 게시한다. 락 해제 뒤 전체 발견한 원문 세 개가 한 번 인계된다. |
| U14 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u14_u26_permanent_cursor_write_failure_advances_past_free_pages`<br>`memvane/wiki/compile/tests/integration/test_discovery_grant_scale.py`<br>`test_u26_unwritable_cursor_exhausts_every_paid_batch_after_the_free_pages`<br>쓰기 실패한 cursor에서 정렬된 무료 페이지와 제외 항목은 유료 한도를 쓰지 않고 다음 grant가 원장 위치의 미등록 tail을 인계한다. |
| U15 | `memvane/wiki/intake/tests/integration/test_discovery_cursor_publication.py`<br>`test_u15_busy_current_cursor_keeps_the_new_head_and_retries_discovery`<br>`test_u15_current_cursor_archive_failure_does_not_stop_publication`<br>`memvane/wiki/compile/tests/integration/test_discovery_grant_scale.py`<br>`test_u15_unwritable_cursor_recovers_new_cards_in_two_grants`<br>cursor의 잠금·손상본 보관 실패에도 head를 게시한다. 무료 100개와 유료 60개는 두 배치 50·10으로 처리되고 검수된 카드 60장을 확인한다. |
| U16 | `memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u16_u17_release_cursor_behind_the_head_is_never_evidence_of_extraction`<br>`test_u12_tagged_install_discovers_only_allowed_revisions_and_reuses_current_card`<br>태그 writer가 이미 새 head를 게시한 설치에서 전체 스캔한 허용 원문을 현 카드로 다시 판정한다. U12의 지연·정상 base 대조에서도 같은 결과가 나온다. |
| U17 | `memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u16_u17_release_cursor_behind_the_head_is_never_evidence_of_extraction`<br>`test_u12_tagged_install_discovers_only_allowed_revisions_and_reuses_current_card`<br>태그 drain의 공용 락으로 cursor base가 전 세대에 남는다. 첫 full은 현 revision을 전부 찾고 현 카드가 있는 형제는 무료로 정산한다. |
| U18 | `memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u18_damaged_current_cursor_is_archived_and_rediscovered_once`<br>`memvane/wiki/intake/tests/integration/test_discovery_cursor_publication.py`<br>`test_u18_failed_cursor_replace_preserves_and_reuses_the_first_archive`<br>태그·현재 head 각각에서 v2·v3 writer가 쓴 cursor의 JSON 절단·0644를 대조한다. 손상본 1개를 보존하고 기존 영수증 1개와 새 추출·검수 1개로 수렴한다. |
| U19 | `memvane/ui/tests/integration/test_phase2_actions.py`<br>`test_u10_u19_settings_write_leaves_a_release_or_damaged_cursor_to_discovery`<br>실제 대시보드 적용 전후 cursor 바이트와 다음 sync의 손상 진단을 대조한다. |
| U20 | `memvane/sync/tests/integration/test_skip_freshness.py`<br>`test_u20_staged_new_policy_reseals_and_filters_recall_before_publication`<br>태그 head 위 stage에서 reader 재봉인과 제외 카드 recall 0, 다음 sync의 새 head 게시를 대조한다. |
| U21 | `memvane/wiki/pipeline/tests/integration/test_v1_migration.py`<br>`test_u21_u22_release_ledger_validation_and_retention_preserve_current_receipts`<br>`memvane/wiki/compile/tests/integration/test_discovery_upgrade_install.py`<br>`test_u21_release_worker_finishes_before_current_discovery_checks_the_verified_sibling`<br>tag worker의 무후보 완료 행과 현재 verified 형제를 한 설치에서 읽는다. 첫 현재 full에서 태그 완료 원문만 추출·검수하고 형제는 무료다. |
| U22 | `memvane/wiki/pipeline/tests/integration/test_v1_migration.py`<br>`test_u21_u22_release_ledger_validation_and_retention_preserve_current_receipts`<br>`memvane/wiki/compile/tests/receipts/test_release_source_receipts.py`<br>`test_u22_release_executes_an_existing_job_and_current_full_sweep_reuses_the_receipt`<br>실제 태그 worker가 기존 큐 작업을 처리하고 태그 retention을 실행해도 현재 영수증은 보존되며 현재 full의 hit 1·신규 큐 0이다. |
| U23 | `memvane/sync/tests/integration/test_schema3_sync_publish.py`<br>`test_u23_over_bound_scan_publishes_commit_with_previous_observations`<br>한도를 넘은 raw scan에서 직전 view의 관측을 이어 게시하고 다음 pass의 head를 비교한다. |
| U24 | `memvane/wiki/intake/tests/integration/test_discovery_cursor_publication.py`<br>`test_u24_over_bound_scan_publishes_after_release_head`<br>태그 head의 예전 membership을 현재 허용 규칙으로 걸러 제외 원문과 허용 원문의 결과를 대조한다. |
| U25 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_u09_tagged_retirement_receipt_and_archive_survive_reentry`<br>`memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u25_released_verify_guard_leaves_the_first_paid_slot_for_the_tail`<br>`test_u25_released_supersession_witness_spends_no_slot_while_its_card_is_unchanged`<br>출시 prune·검수 억제·supersession의 실제 근거가 유지된 원문은 paid slot을 쓰지 않는다. 보호 이미지와 tail의 독립 입장을 검사한다. |
| U26 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u14_u26_permanent_cursor_write_failure_advances_past_free_pages`<br>`memvane/wiki/compile/tests/integration/test_discovery_grant_scale.py`<br>`test_u26_unwritable_cursor_exhausts_every_paid_batch_after_the_free_pages`<br>branch별 원장 위치를 무료 1,000개 두 페이지와 유료 50개 스무 배치에서 직접 대조한다. 3,000개 전체를 다시 발견해 추가 추출·검수·큐가 없다. 추가 시험 `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py` `test_u26_unrelated_source_changes_do_not_restart_an_unwritable_cursor_sweep`: 진행점 뒤쪽의 새 원문은 sweep을 다시 시작하지 않는다. 추가 시험 `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py` `test_u26_edit_before_the_resumed_key_restarts_the_unwritable_cursor_sweep`: 진행점 앞 원문이 바뀌면 처음부터 다시 관측해 편집 1건을 큐에 넣는다(큐 1, 1). |
| U27 | `memvane/wiki/compile/tests/receipts/test_excluded_target_settlement.py`<br>`test_u27_pending_replace_proof_leaves_the_only_grant_slot_for_the_tail`<br>`test_u27_live_verified_proof_and_fifty_replacements_do_not_spend_the_tail_grant`<br>실제로 선점한 교체 검수 50과 현재 verified 카드 1을 두 후속 sweep에서도 무료로 확인한다. 첫 grant의 큐에는 tail 1개만 들어가 추출·검수 1/1을 낸다. 기존 검수 50행은 그대로다. 추가 시험 `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py` `test_u27_unusable_receipt_is_local_to_its_revision`: 손상 영수증 1행은 그 revision만 보류하고 이웃 영수증 1건과 새 원문 1건은 정상 처리한다. 추가 시험 `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py` `test_u27_unrelated_wiki_symlink_preserves_the_verified_sources_free_slot`: store가 색인하지 않는 wiki symlink는 무료 증명을 막지 않는다. 추가 시험 `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py` `test_u27_card_being_written_retries_and_a_slow_walk_degrades_to_worker_proofs`: 쓰는 중인 카드는 `retry`, 30초 마감은 그 회차를 worker 확인으로 넘겨 무료 0·큐 1·대기 1이다. |
| U28 | `memvane/wiki/intake/tests/integration/test_wiki_discovery_cursor.py`<br>`test_u28_deleted_branch_scope_drops_progress_and_reuses_receipts`<br>활성 job과 Git 부재 불명은 branch 진행 행을 보존한다. ref 삭제·미사용을 확인한 뒤에만 정리하고 branch 재생성 뒤에는 기존 두 영수증을 재사용한다. |

### 구현 대상 CGC 영향

정확한 worktree를 지정한 CGC `find_callers`·`find_importers`와 `rg`, v1.1.16 태그 소스를 대조했다. 호출 수 상한과 공개 API 위임은 정적 소스로 보완한다.

| 기호·모듈 | 제거 또는 유지할 경로와 영향 |
|---|---|
| 옛 증명 | `old_settings_proved`와 `previous_head_paths`의 직접 caller는 `discovery_policy.upgrade_baseline`, 그 caller는 `migrate_cursor`다. 이 네 함수를 제거한다. `migrate_cursor`의 두 호출은 `discovery_policy.upgrade_source_snapshot`과 `wiki_discovery._drain_once`다. 전용 변환 함수·API 위임과 `read_upgrade_state`, `validate_previous_cursor`, `upgrade_lock`, `_rebuild(rebuild/recover)`를 제거하고 `_drain_once`의 full 모드와 최선 노력 보관으로 수렴한다. 기초 cursor I/O의 안전 검증은 유지한다. `_drain_once`의 `DiscoveryBlocked('snapshot_missing')`와 `PREVIOUS_STATE_SCHEMA` 분기를 full 모드로 대체한다. `_validate_state`의 기존 `upgrade` 선택 필드·`valid_upgrade_report`, `_state_doc(..., upgrade=)`와 `discovery_claim.acknowledge_claim`의 전달을 제거한다. `state_corrupt`·`state_binding_mismatch`·`state_roots_changed`는 손상/귀속 실패 cursor의 full 원인이며 grant/원장 오류와 구분한다. `discovery_policy` importer는 `wiki_discovery.py`와 `discovery_claim.py`다. |
| 선택된 writer | `intake.api.seed_source_snapshot`의 제품 진입은 온보딩의 `activate_origin_selection`, sync `view_ingest.prepare_raw_cursor`, 대시보드 `_preserve_upgrade_input`이다. 온보딩 초기 seed만 유지한다. `prepare_raw_cursor`의 직접 호출부는 `product_sync_worker._publish_schema3_view` 하나다. 스캔 데이터 전달·진단을 유지하고 `legacy_head`, `legacyDiscoveryHead` 및 `_run_schema3`의 예외적인 재봉인 생략을 제거한다. 기본 `journal.resettle_selection`과 recall의 `_v1_reader_evidence`는 유지한다. |
| 대시보드와 타입 | `_preserve_upgrade_input`의 직접 호출부 `read_project_settings`·`apply_project_settings`에서 변환과 cursor DB read를 걷는다. `DiscoveryUpgradeBusy/Blocked`의 특별 처리·`skip_paths_upgrade_unavailable` 409·`source_snapshot_upgrade_report` 및 `wikiDiscoveryUpgrade`를 제거한다. 일반 설정 preview SHA 충돌·설정 lock·read-only 오류와 설정 writer는 유지한다. `view_ingest.finish_raw_cursor_result`와 `product_sync_worker._pass_fields`는 `rebuiltRevisions` 기반 선택을 제거하고 `mode`·`receiptHits`·`cursorWrite` 상태를 sync 결과·profile/UI에 싣는다. |
| 원장·정산 | `_process_claimed_job → process_job_settled → _settle_claimed_source`의 실제 결과를 receipt writer로 연결한다. 기존 `_commit_source_claim`, `intake.settle_job`, `discovery_claim.acknowledge_claim`, `wiki_backfill.settle_job`은 전달/claim/event 정산을 담당한다. `_drain_once`, `process_job`, `wiki_backfill.discover/dispatch`에서 결과를 확인한다. `retention.suppression_batch`의 제품 caller는 `maintain`이다. 테스트 호출은 `test_rt5_unknown_or_rewritten_suppressions_are_kept`에서 확인했다. 출시 writer·reader는 「출시 원장 공유와 지원 범위」에 포함한다. |
| 유료 engine·free reuse | CGC에서 `_start_paid_attempt`의 caller는 `call_paid`, `track_paid_attempt`의 직접 caller는 `_start_paid_attempt`·`call_paid`·`complete_attempt`다. `complete_attempt`는 `job_extraction.complete_extraction`·`split_over_budget`·verify의 `_obtain_verdict`가 부른다. Source의 실제 invoke와 `note_transport_failure`의 전송 실패 commit을 revision crash 슬롯(`source-extract:`)과 연결한다. Verify 경계는 기존 호출 횟수 대조군으로 둔다. `proof_progress.reuse_source_revision`의 제품 caller는 `process_job`이다. `proof_progress` importer 0건은 묶음 import를 정적 대조해 보완한다. |
| 배치·수동·retention | `source_queue.enqueue → plan_jobs`의 SQLite writer가 발견의 batch 위치와 작업을 연결한다. `manual_requeue._compile_record`의 직접 caller `enqueue_manual_recompile`에서만 승인된 수동 입장 증거를 기존 queue writer로 전달한다. Batch의 무료 판정은 `proof_progress.reuse_source_revision`의 `pending_source_review`를 포함한다. 영수증과 고아 scope 정리는 `retention.maintain`에서 manifest와 검증 위치를 `pipeline_meta`에 쓰고 `LineageJudge`의 안전 Git 실행을 이용하되 `_unmerged_tips`의 retire 예외로 모든 branch를 대체하지 않는다. |
| N9 | `store.api.head_same`의 제품 호출은 `finalize_initial_build`, `activate_origin_selection`, `_publish_schema3_view`, `prove_raw_policy_for_publication`이다. 마지막 호출부의 `policy_only`만 변경한다. 정책을 다시 읽는 `view_store._skip_patterns`와 stage의 `view_rows._rows_prepare/_rows_publish` 마지막 검증은 유지한다. `read_view_baseline → _rows_baseline → _rows_open_sources`를 같은 view의 직전 게시 세대에서 가져오는 carry 입력으로 확장한다. `_rows_open_sources`는 `_rows_prepare/_rows_publish`와 기존 store 회귀 시험도 읽는다. `put_source_fingerprints`는 완전 관측과 독립적으로 검증된 단일 원문에만 사용한다. `view_ingest` importer는 `product_sync_worker.py`다. |
| 갱신하는 시험 자리 | 변환 직호출의 `test_wiki_discovery_cursor.py` U03·U05/U10·U06·U08, 출시 설치·게시 복구 U13/U15~U18, `test_phase2_actions.py` U10/U19, `test_skip_freshness.py` U20, `test_excluded_target_settlement.py` T36과 관련 S/T/U를 새 fixture/기대값으로 바꾼다. 전송/중단은 engine·compile·verify 대조군, 수동은 manual requeue, 부재는 retention 및 실제 branch checkout, N9는 store·sync·recall fixture와 연결한다. 태그 드라이버는 상태 생성·혼재 검증에 유지한다. |

`memvane/`과 `ui/src/`에서 `old_settings_proved`, `previous_head_paths`, `upgrade_source_snapshot`, `legacyDiscoveryHead`, `DiscoveryUpgradeBusy`, `DiscoveryUpgradeBlocked`, `_preserve_upgrade_input`, `skip_paths_upgrade_unavailable`의 제품 참조는 0개다. 그래프에서 내부 함수와 지역 import의 호출이 잡히지 않는 자리는 다음 정적 연결로 보완한다.

| 영속 입력 | writer · reader |
|---|---|
| v3 cursor와 손상본 | `wiki_discovery._drain_once → discovery_policy.save_cursor`와 `discovery_claim.acknowledge_claim`이 cursor를 쓴다. `discovery_policy.read_cursor`, discovery 관측, claim ACK가 cursor를 읽는다. 손상본은 `save_cursor`의 보관 경로가 보존하며 운영 판정에는 읽히지 않는다. `test_discovery_cursor_publication.py`가 교체 실패와 보관 수를 확인한다. |
| 추출 결과 | 실제 source queue claim의 `source_result.write`·`reserve`가 `SourceResultsMixin.write_source_result`를 호출한다. `_defer_discard_wait`는 대상 intent에 원문을 결합한다. discard 대기 뒤에는 job의 `CompileWork`가 저장한 답과 쓰기 결과를 재추출 없이 재생한다. `job_extraction._check_extraction_attempt`는 결과 뒤 바뀐 정책을 `source_result.rejected_after_extract`로 대조한다. `source_result.admit_job`, `refresh_settlement`, `discovery_policy.settle_receipts`, `wiki_backfill.discover`가 같은 revision의 결과를 읽는다. 태그 `wiki.pipeline.api.open_pipeline`·`maintain`·generic `set_suppression`의 읽기와 쓰기는 `test_v1_migration.py`에서 별도 프로세스로 실행한다. |
| 위치와 정리 | discovery full sweep의 `finish_discovery`·queue settlement가 `pipeline_meta` 위치를 쓴다. `retention.maintain → source_receipt_retention.collect → _observe_page`는 `_write_progress`로 tree·path 위치를, `_resume_worktrees`로 checkout별 index·작업 트리 스냅샷을 쓴다. 같은 manifest와 영수증 페이지인 다음 pass만 스냅샷을 잇는다. `_collect_page`는 마지막 ref 관측과 `_recheck_worktrees`의 파일 신원을 확인한 뒤 `prune_suppressions`의 행 CAS를 수행한다. `test_retention.py`는 연결 worktree·index·변경 경계를, `test_source_retention_scale.py`는 tree 320개·worktree 8개·영수증 4,096행을 검증한다. |
| 무료 증거 | `_drain_once`가 `settle_receipts`를 유일하게 호출한다. `settle_receipts`는 영수증, 교체 검수 이미지, 일치하는 현 verified 이미지 및 prune·verify·supersession 원장 근거를 배치에서 대조한다. `supersession.recorded`와 배치 쪽이 `supersession_witness`를 사용하고, `verify.api.source_body_hash`와 배치 쪽은 `engines.api.source_body_hash`로 같은 bounded 본문을 해시한다. 이미 존재하는 `suppression_rows`, `supersession_proof`, `restore_supersession`, `pruned_revision`, `settle_event`의 writer와 키 형식은 유지한다. U25는 실제 출시 검수·supersession writer를 입력으로 쓰며, U27은 태그 카드 writer와 현재 교체 검수 writer의 결과를 함께 검사한다. |
| 정책 거절 영수증 | `rejected_after_extract`(추출 직후·`recheck_publication`)와 `record_publication`(writer의 `target_excluded`)이 쓰고, `process_job → admit_job`이 읽는다. 얼린 답을 가진 job도 정책 거절 결과에서 멈춘다(T49). 출시 원장 포맷과 tag writer의 허용 kind는 그대로다. |


### 정책 영수증과 검증 fixture의 CGC 대조

- `process_job → admit_job`이 원문 revision의 영수증을 읽고, 정책 거절 결과면 `admitted` job도 끝낸다. `_publish_round → recheck_publication → rejected_after_extract`가 route 이동 때 `_source_excluded`(현재 선택 route의 `SkipPaths.policy`·`excluded_source`)로 원문 제외를 판정해 제외일 때만 정책 거절 영수증을 쓴다.

- 영수증 리뷰 r1 수정의 CGC 대조(`repo_path`=이 worktree). `_blob_oid`의 호출자는 `crash_guard`·`write` 둘이며, `blobOid.lfOid`의 writer는 `write`(영수증)·`rejected_after_extract`(guard 값)·`_reserve_source_entry`(공유 slot)이고 reader는 `source_receipt_retention._entry → _blob_oids` 하나다. `_tree_decisions`의 호출자는 `_observe_page`, `_indexed_and_live`·`_checkout_options`의 호출자는 `_observed_worktree`·`_manifest`뿐이다. `retention.sourceResults` 진행 행(`directory-entries-v2`)의 writer·reader도 이 모듈뿐이다. `_observe_card_proofs`의 호출자는 `_live_verified_sources`, `_drain_once`의 호출자는 `_drain_locked`다. `discovery.fullProgress:*`의 writer는 `finish_discovery`·`_checkpoint_skipped`·`queue_settlement`(`plan_jobs`의 settle), reader는 `_drain_once`·`has_discovery_scopes`·`prune_discovery_scopes`다. v1.1.15·v1.1.16 태그에는 `blobOid`·`fullProgress`·`retention.sourceResults`의 writer·reader가 없다.
- 영수증 리뷰 r2 수정의 CGC 대조(`repo_path`=이 worktree). `_descendants`의 호출자는 `_tree_decisions`, `_indexed_and_live`의 호출자는 `_observed_worktree`, `_nongit_page`의 호출자는 `collect` 하나씩이며 모두 모듈 안이다. 새 `_objects`·`_crlf_checkouts`·`_converted_candidates`·`_call_cap_limit`·`_skip_page`도 이 모듈만 부른다. `retention.sourceResultCursor`의 writer는 `_skip_page`(Git·Git 밖 미증명 페이지)·`_finish_sweep`·`prune_suppressions`, `retention.sourceResults`의 `queryLimit` writer는 `_write_progress`이고 reader는 `_observe_page`다. 진행 행 형식(`directory-entries-v2`)은 그대로다.
- `rejected_after_extract`의 호출자는 `job_extraction._check_extraction_attempt`(추출 직후, 후보 순서가 곧 ordinal)와 `recheck_publication` 둘이고, `recheck_publication`의 호출자는 `_publish_round` 하나다. `_publish_round`는 CGC가 호출자를 찾지 못하는 `partial`(`_publish_extracted`의 `compile_round`)로만 불리며, `compile_round`는 1차 라운드·`_finish_over_budget`의 수동 섹션 라운드·`job_extraction.split_over_budget`→`_split_expected`·`_write_split`·원본 최종 쓰기에 쓰인다(`rg`로 보완). 영수증의 `candidateCount`는 남은 ordinal 중 가장 큰 값 + 1이다. split 요청 payload는 `_`로 시작하는 내부 키(`_candidate`·`_ordinal`)를 빼므로 partition digest는 그대로다.
- 영수증 리뷰 r3 수정의 CGC 대조(`repo_path`=이 worktree, `rg`로 보완). `split_over_budget`의 호출자는 `_finish_over_budget` 하나이고 새 인자 `recheck`는 그곳의 `recheck_publication`(대기 원본·제외 후보) 호출이다. `_keep_split`은 `split_over_budget`만 부르고, frozen work의 `splitAnswer` writer는 여전히 `remember_split` 하나, reader는 `split_answer`다. `_write_split`·`_split_expected`의 호출자는 `split_over_budget`·`_write_split`이며, 실제 파트 라운드가 사본을 받아 `write_sibling`의 결과 키(`_write_round_candidate`의 `[index, final_reason, original, sourceRefreshEventId]`)가 기억한 응답과 일치한다. `_publish_round`의 새 키워드 `owing`은 `_finish_over_budget`의 수동 섹션 라운드만 넘긴다. `record_publication`의 호출자는 `_publish_extracted` 하나이고 `candidateCount`의 reader는 없다. 보존 정리의 `_crlf_checkouts` 호출자는 `_tree_decisions`·`_indexed_and_live`이고, 새 `_object_sizes`·`_byte_chunks`·`_converted_matches`는 `_crlf_checkouts`만 부른다. `uiSourceFiles`·`uiSourceDigest`의 호출자는 `ui/vite.config.ts`의 `sourceDigest` plugin과 `tests/structure/static.test.mjs` 두 시험이다. 시험 helper `compile_candidate_answer`는 `test_excluded_target_settlement`·`test_unusable_target_hint`의 in-process writer가 쓴다.
- 구조 가드 대조. `source_result.recheck_publication`의 호출자는 `wiki_compile_worker._publish_round` 하나다(선택 route 재확인이 실패하면 `rejected_after_extract`로 그 revision의 결과를 남긴다). `wiki/card` api 이름 한도는 48이다. `_latest_discovery`의 호출자는 `project_settings`의 설정 응답, `_publication_usage`의 제품 호출자는 `wiki_adapters`의 overview 응답 하나씩이다. `_publication_usage`는 `memvane/sync/tests/integration/test_skip_freshness.py`의 S24 시험도 직접 부른다. `tests/support/source_receipts.py`는 실제 compile worker와 추출 job으로 영수증을 쓰는 fixture이고, 이유를 단 시험 예외로 등록한다.

### split·라운드 checkpoint 표

한 job의 후보 ordinal은 실제로 쓰는 라운드(1차·수동 섹션·split 파트·원본 최종 쓰기)마다 이어서 매긴다. Dry run은 ordinal을 쓰지 않는다. 아래 지점마다 선택 route를 다시 확인한다. Route 재확인이 실패하면 남은 후보(split을 기다리는 원본 `_RoundState.awaiting` 포함)가 있을 때 `rejected_after_extract`가 판정한다. 그 시점 skipPaths가 원문을 제외하거나 앞 라운드가 skipPaths 거절을 만났으면 `source_excluded_after_extract` 영수증(`candidateCount` 포함, 후보 본문 없음)을 남기고, 복구 pass는 얼린 답(`CompileWork`, 용량 `BUDGET` job은 `CapacityWork`)을 실행하지 않고 끝난다(J1). 그 밖의 증명 변경은 영수증 없이 예외만 내고, 복구 pass가 얼린 답과 기억한 split 응답으로 남은 후보를 쓴다. 남은 후보가 없으면 재확인 실패는 일반 결과(`cards_written`·`no_candidates`)를 남긴다(r7 P2-2). 이동 전에 쓴 카드는 그대로 남는다. 아래 R2·R3·R5~R8 시험은 관계없는 규칙 변경을, R4는 앞 라운드의 대상 제외 거절을 쓴다. 유료 열은 원문 추출/split 추출 호출 수다.

| 칸 | 지점(유료 응답·후보 확정) | route 이동 시 남은 후보 | 복구 뒤 기대 | 시험 |
|---|---|---|---|---|
| R1 | 1차 추출 응답 직후(`_check_extraction_attempt`) | 응답의 모든 후보 | 추가 추출·쓰기 없이 종결. 유료 1/0 | `test_t06_t07_a_source_excluded_during_extraction_closes_the_revision` |
| R2 | 1차 라운드의 각 쓰기 직전 | 현재와 이후 후보, split·수동 섹션으로 거절된 후보 | 영수증 없음. 재시도가 split 1회로 원본 대신 파트와 나머지 후보를 쓴다. 유료 1/1 | `test_s31_an_unrelated_rule_change_before_the_split_retries_the_frozen_answer` |
| R3 | 수동 섹션 라운드의 각 쓰기 직전 | 남은 수동 후보, split 대기 원본 | 영수증 없음. 재시도가 이동 없는 job과 같이 writer 사다리를 돌고 `terminal_failure`로 끝난다(fixture의 수동 섹션 쓰기 실패). 시드 카드 바이트 그대로, 큐 0. 유료 1/0 | `test_s31_a_proof_change_in_the_manual_round_retries_the_frozen_answer` |
| R4 | split 추출 응답 직후(`split_over_budget`) | split 대기 원본, 제외 후보 | 파트 쓰기 0, 추가 split 0. 유료 1/1 | `test_s31_a_route_change_during_the_split_extraction_closes_the_revision` |
| R5 | split 응답 checkpoint 뒤 원본 dry run(`_split_expected`) | split 대기 원본 전부, 제외 후보 | 앞 라운드 제외 거절이 있으면 영수증으로 닫힘(쓰기·추가 split 0). 없으면 재시도가 기억한 split 응답을 쓴다. 유료 1/1 | `test_s31_an_auxiliary_round_closes_the_revision_without_another_split`<br>`test_s31_an_unrelated_rule_change_between_the_dry_run_originals_retries_the_frozen_split` |
| R6 | 파트 dry run(`_write_split`의 예측) | split 대기 원본 | 영수증 없음. 재시도가 기억한 split 응답으로 파트(검증 실패면 원본)를 쓴다. 유료 1/1 | `test_s31_an_unrelated_rule_change_before_the_dry_run_of_unverified_parts_retries_the_frozen_split`<br>`test_s31_an_unrelated_rule_change_between_the_dry_run_parts_retries_the_frozen_split` |
| R7 | 검증한 파트 쓰기 라운드의 각 쓰기 직전 | 남은 파트 | 영수증 없음. 이동 전 파트는 남고 재시도가 남은 파트를 쓴다. 유료 1/1 | `test_s31_an_unrelated_rule_change_in_the_verified_split_round_writes_the_remaining_part` |
| R8 | 원본 최종 쓰기 라운드(split 불가·빈 split)의 각 쓰기 직전 | 남은 원본 | 영수증 없음. 이동 전 원본은 남고 재시도가 남은 원본을 쓴다. 유료 1/1 | `test_s31_an_unrelated_rule_change_in_the_fallback_round_writes_the_remaining_original` |
| R9 | 정상 종료(`record_publication`) | 해당 없음. `candidateCount`는 job이 매긴 ordinal 수 | dry run이 ordinal을 쓰지 않아 원본 0·파트 1로 2 | `test_s31_candidate_count_covers_the_ordinals_of_a_later_round` |
| R10 | 답 checkpoint 뒤 재제외 | 남은 후보 | 해제 뒤에도 얼린 답을 실행하지 않는다. 추가 추출 0 | `test_t07_reexclusion_after_the_answer_checkpoint_closes_the_revision`, T49의 `test_j1_*` |

R1~R10의 시험은 `CompileWork` 구조에서 통과한다. 시험의 writer는 `compile_candidate`와 같이 `--budget-final`·`--check`를 전달하고 종료 코드·응답을 같은 규칙으로 읽는다(`memvane/wiki/compile/tests/writer_answer.py`). 따라서 dry run은 카드를 만들지 않는다.

### 영수증 리뷰의 추가 상태 조합

| 칸 | 입력과 중단 경계 | 기대 상태와 호출 수 |
|---|---|---|
| T39·T50·T53 | 오래된 ref의 경로 표기가 checkout의 대소문자·Unicode 표기와 다르거나, 해당 디렉터리 자체가 없다. | 살아 있는 revision 삭제 0, 모든 범위에서 경로가 없으면 삭제 1. 보존 검사 유료 0/0. |
| T46 | 해제 뒤 대상이 현재 원문의 검증 카드로 교체된다. | 발송 0, verify 0, `source_extraction_recorded`, 현재 이미지 보존. |
| S31·T51 | 한 revision에 정책으로 막힌 ordinal이 다수다. 과거 큰 행도 보존 정리 대상으로 남아 있다. | 영수증은 `candidateCount`만 남기고 후보 본문을 두지 않는다. 페이지 정리는 1MiB 이하, 유료 0/0. |
| U10·U19 | 선택된 설치에서 v1·손상 cursor를 발견하고 각각 full sync를 끝낸다. | 설정 조회가 최신 sync의 재발견·무료·미처리 수와 cursor 쓰기 결과를 표시한다. 조회 유료 0/0. |
| T50 | 루트 `.gitattributes`가 `* text=auto`이고 현재 revision만 CRLF로 작업 트리에 있다. 대조는 `filter` 속성. | 옛 revision 삭제 3·현재 보존 1. `filter` 대조는 4행 모두 보존. 유료 0/0. |
| U26 | Cursor 쓰기 실패 중 진행점 앞 원문이 편집되고 이어서 cursor가 다시 쓰기 가능해진다. | 진행점을 버리고 편집 revision 1건을 큐에 넣는다. 첫 grant 큐 1, 다음 grant 큐 1. 편집 유실 0. |
| U27 | 적격 카드가 쓰는 중이거나 카드 순회가 30초를 넘는다. | 쓰는 중이면 `retry`·큐 0. 마감이면 카드 증명 0, 증명이 필요했던 원문은 worker 확인으로 큐 1. 유료는 worker 재사용으로 0. |
| U27 | 영수증 1행이 손상(`version` 2)됐다. | 그 revision만 보류하고 `invalidReceipts` 1, 이웃 영수증 무료 1, 새 원문 큐 1. |

## main 통합: job 범위 답과 인계

main a89941b9(#313)의 `CompileWork`(job 범위 답·split 기회 1회·writer 재시도 사다리·응답 거절 보존)와 유료 진입 슬롯(`reservation`·`segmentEntries`·신뢰 증거만 환불)을 기준으로 둔다. skipPaths의 답·split 메모·writer 결과는 그 job의 `CompileWork`에만 둔다. 원문 revision 범위에 남는 것은 `source_extraction_result` 영수증과 다른 job의 재진입을 세는 `source-extract:` 슬롯뿐이다. 통합 전 커밋 110개는 `backup/mv-1117-skippaths-69ba2e1e` 브랜치(`git log eca35093..backup/mv-1117-skippaths-69ba2e1e`)에 있다.

### 통합 지점

| 지점 | main 계약 | skipPaths 계약 | 통합 | 근거 시험 |
|---|---|---|---|---|
| `execution.call_paid`·`_start_paid_attempt`·`_settle_paid_attempt` | 진입마다 `reservation`, attempt 키마다 2회 진입에서 terminal, 신뢰 증거 없는 75·127·한도 응답은 `unconfirmed_extractor_exit`로 슬롯 소비 | revision crash 슬롯 | `_PaidEntry`가 claim fence·`single_entry`·crash 슬롯을 함께 전달한다. 닫힌 슬롯은 `paid_attempt_stalled` 하나로 읽는다. | `test_p12_…`, `test_t37_…`, R5-P1-2 |
| `decisions.track_paid_attempt`·`_reserve_paid_slot`·`note_transport_failure` | job 범위 attempt 행 | revision crash 슬롯 예약·해제 | 진입 예약 안에서 `_reserve_source_entry`를 같은 트랜잭션으로 부르고 진입 직전 값(`before`)을 남긴다. 미반환 진입 뒤의 재진입은 job·claim과 무관하게 revision 슬롯이 센다(A1). 신뢰 증거가 있는 환불(`no_charge`)은 그 진입 직전 값으로 되돌리고, 반환 증거만 슬롯을 푼다. | `test_t37_replacement_jobs_and_engines_share_two_ambiguous_entries`, H1·H2, R4-3A~3D |
| `wiki_compile_worker.process_job` → `open_compile_work` → `source_result.admit_job` → `finish_job` | job의 `CompileWork`를 열고 답이 있으면 이어 쓴다 | 영수증으로 같은 revision의 자동 추출 차단 | 자기 답을 가진 job(`admitted`)은 다른 job의 일반 영수증으로 멈추지 않고 정책 거절 영수증에서만 멈춘다(J1). survivor refresh(`forceRecompile`)는 정책 거절 영수증을 포함해 영수증으로 멈추지 않는다(B1, r7 P1의 의도된 예외). 영수증이 있는 revision에는 crash 슬롯을 두지 않는다. `CompileWork`의 paid attempt는 retention이 닫힌 job과 함께 정리하므로 `complete_extraction`을 부르지 않는다. | `test_markerless_source_failure_skips_the_dispatched_backfill_item`(main, 무변경), M5·M6(main, 무변경), D |
| `_publish_extracted`·`_publish_round`·`_pause_checkpoint` | `writer_control`·`checkpoint_waits`, 사다리 끝의 `terminal_source_work` | ordinal·route 재확인·정책 거절 계정·영수증 기록 | ordinal과 정책 거절은 라운드에서, 사다리 terminal은 `source_result.writer_terminal`이 `terminal_failure`로 남긴다. 체크포인트 뒤 owner가 멈춘 경우에도 다음 job 시작의 `terminal_source_work`에서 같은 영수증을 쓴다. | `test_t44_repeat_writer_rejection_…`, C |
| `source_result.writer_rejected` | — | 같은 입력의 writer 거절 2회로 종결 | 용량 `CapacityWork` job에만 남는다. `CompileWork` job은 main 사다리로 종결한다. | `test_t44_…` |
| `_defer_discard_wait` | 의도 정산 뒤 저장한 답을 재생(재추출 0) | 새 base 재추출(`base_after_discard`) | main 재생을 따른다. discard 대기 뒤 새 base 단계는 없다. | `test_t44_partial_discard_wait_reopens_the_source_only_after_the_intent_settles`(`['verify']`) |
| `job_extraction.split_over_budget`·`_run_split`·`_keep_split` | split 기회 1회, 중단된 split은 원본 최종 쓰기 | split 응답 기억·route 이동 계정 | 기억은 `CompileWork`의 split memo에 둔다. 응답 없이 중단된 split은 재요청하지 않는다. | `test_t48_interrupted_split_publishes_the_checkpointed_original`, R4~R7 |
| `process_job_settled`·`_settle_claimed_source` | writer terminal 사유의 Rule 1 정산 | discovery ACK·제외 사유 | main 정산 뒤 같은 경계에서 `intake.settle_job`을 부른다. | `test_selected_execution_queue` |
| `wiki_verify_worker._commit_verified_image`·`_publish_pass` | 카드 잠금 아래 게시 | 게시 직전 원문 제외 확인 | 같은 잠금 안에서 자동 확인 → 제외 확인 → `publish_card` 순서다. 제외 확인은 `_publish_pass`가 ContextVar로 넘겨 main의 위치 인자 9개 시그니처를 유지한다. | verify 도메인(`test_old_claim_cannot_publish_the_saved_second_verdict` 무변경) |
| `source_result.manual` | 재검수 재생성의 `single_entry` | 수동 재컴파일만 영수증 우회 | `_recheckRegeneration` job도 수동으로 본다. | `test_automatic_recheck`(main) |

### forceRecompile writer

| writer | 행 | 같은 revision의 반복 상한 |
|---|---|---|
| `wiki_compile_worker._retire_source_for_job`(survivor refresh) | 공유 카드의 원문이 삭제될 때 살아 있는 원문마다 한 행 | 삭제 job마다 한 번. `sharedEnqueued` 표식과 같은 append, `queued_revision_keys`로 재예약을 막는다. 삭제된 원문 수만큼 유한하다. |
| `manual_requeue._compile_record`(승인된 수동 재컴파일) | `trigger=manual_recompile` | 사용자 승인 1건마다 1행(`append_compile_unless_open`). 수동 입장이다. |
| `verdict_proof`의 재검수 계획(`_recheckRegeneration`) | `_compile_record` 행 + 재생성 표식 | 계획마다 1행, main `single_entry` 1회. |
| v1.1.16 출시 writer | survivor refresh와 같은 코드 | 위와 같다. |

상한이 없는 writer가 없으므로 우회 조건은 `forceRecompile`이다.

### 결정

- **A1.** 미반환 진입 뒤의 재진입은 job·claim과 무관하게 revision crash 슬롯이 센다(연속 미반환 진입 2회가 상한). 그 사이에 내구 반환 증거(전송 실패·반환된 실패·답 checkpoint, 쓰지 않은 반환 답의 fallback 전 기록)가 있으면 `entered`·`retryUsed`가 풀리고 main 슬롯이 판정한다. 반환된 실패는 revision 슬롯을 풀므로, `paid_attempt_stalled` 시점에 슬롯이 `entered`이면 마지막 유료 진입이 반환되지 않은 것이라 결과를 `interrupted`로 쓴다(T37, H2).
- **B1.** 자동 `forceRecompile` job은 영수증 skip만 건너뛴다. 정책 거절 영수증에서도 같다(r7 P1, 사용자 결정으로 유지). 영수증은 insert-if-absent라 첫 결과가 남는다.
- **C.** writer 사다리 terminal은 revision 영수증 `terminal_failure`로 남는다(사용자 결정: 영수증은 revision별 추출 결과, 같은 revision 자동 재추출 차단). main의 `test_markerless_source_failure_skips_the_dispatched_backfill_item`은 자기 답을 가진 backfill job이 다른 job의 일반 영수증으로 멈추지 않게 해 기대값 변경 없이 통과한다. 정책 거절 영수증에서는 그런 job도 멈춘다(J1).
- **D.** `test_partial_retry_survives_resave_and_recovered_claim`은 main 기대(추출 2회)를 따른다. 회수된 partial job과 같은 revision의 새 event job은 각자의 `CompileWork`를 갖고, 완료 영수증이 기록되기 전이라 새 job이 한 번 더 추출한다.
- **인계.** 원 job을 닫고 새 job을 만드는 트랜잭션(`finish_claim`)은 source id 없이 돌려받은 행에만 새 id를 만들고, worker는 durable job마다 source id를 넘긴다. 다른 job ID로 이어지는 경우는 claim 소진 drop 뒤의 새 event뿐이라 답 인계는 구현하지 않는다.

### 인계와 탈출 경로 칸

| 칸 | 입력과 중단 경계 | 기대 결과와 유료 호출 | 시험(`test_excluded_target_settlement.py`) |
|---|---|---|---|
| H1 | job A가 provider 진입 뒤 멈추고 claim 소진으로 drop, 같은 revision의 새 event job B | B가 revision crash 슬롯 1회로 추출, `cards_written`. 유료 2 | `test_h1_a_new_event_after_a_dropped_owner_spends_only_the_revision_retry` |
| H2 | A·B가 모두 진입 뒤 멈추고 drop, 새 event job C | C는 슬롯 소진으로 `interrupted`. 유료 2. 원문 편집(새 revision)은 1회 추출 | `test_h2_an_interruption_between_the_drop_and_the_new_answer_closes_the_revision` |
| H4 | v1.1.16 worker가 진입 뒤 멈춘 `entered` 행, claim 소진 drop, 새 event | 출시 행은 그 job 키에만 있어 현 worker가 1회 추출, `cards_written`. 유료 출시 1 + 현 1 | `test_h4_a_released_entered_row_leaves_one_current_extraction` |
| C | writer 사다리 terminal(`writer_write_failed`) 뒤 같은 입력의 hook event와 전체 sync | event는 `source_extraction_recorded`로 정산, sync는 `receiptHits` 1·큐 0(설정 화면의 `wikiDiscovery`). 승인된 수동 재컴파일 1회 추출, 원문 편집 1회 추출 | `test_c_writer_terminal_closes_the_same_input_and_keeps_both_escapes` |
| D | `cards_written` 뒤 같은 revision의 새 event | 발송 없이 정산. 유료 0 | `test_d_a_completion_receipt_settles_the_next_event_of_the_revision_unpaid` |

writer가 merge-needed를 출력 없이 끝내는 경로(`wiki_compile._enqueue_replace_update`의 검수 비활성·wiki 미해석)는 `CompileWork`에서 `writer_process_failed` 사다리로 읽힌다. main에 이미 있는 동작이며 이 통합에서 바꾸지 않는다.

### 정책 영수증과 crash 슬롯 칸(r4·r5·r6)

모든 칸은 실제 worker·writer가 쓴 행으로 돌고 개수·상태로 단정한다. 시험은 `test_excluded_target_settlement.py`(정책 영수증·crash 슬롯)와 `test_retention.py`(보존 정리)에 있다. 유료 수는 최초 추출 1을 뺀 값이다.

| 칸 | 입력과 중단 경계 | 기대 결과와 유료 호출 | 시험 |
|---|---|---|---|
| J2 | 정책 거절 영수증, 제외 해제 뒤 같은 revision의 event | 발송·쓰기 없이 `source_extraction_recorded`, 영수증 그대로. 유료 0 | `test_t46_j2_a_lifted_exclusion_closes_unpaid_with_the_policy_receipt` |
| J2-탈출 | J2 뒤 lifecycle 7일·같은 revision event, 수동 재컴파일, 원문 편집 | 같은 입력 0, 수동 1(같은 키 `cards_written`), 새 revision 1 | `test_t54_j2_a_policy_receipt_returns_only_with_a_manual_recompile_or_the_next_revision` |
| J1-1A·1B | `source_excluded_after_extract`를 쓴 job이 `CompileWork`를 얼린 채 멈추고, 해제 전에 대상 image가 바뀌거나 지워진다(r6 PROBE-1A·1B) | 재개 job이 답을 열지만 실행하지 않는다. 쓰기 0, 새 image 보존, 지운 카드 부활 0, 영수증 그대로, 큐 0. 유료 0 | `test_j1_a_frozen_answer_is_not_written_over_a_newer_target_image`, `test_j1_a_frozen_answer_does_not_resurrect_a_deleted_target` |
| J1-1C·1D | 얼린 답에 split이 필요한 원본이 있거나(PROBE-1C) 대상이 그대로다(PROBE-1D). 대조는 용량 `CapacityWork` 답 | split·쓰기 0, 영수증 그대로. 다음 revision 1회 추출로 C 갱신. 유료 0(다음 revision 1) | `test_j1_a_frozen_oversized_answer_pays_no_split`, `test_j1_a_frozen_compile_work_stops_at_the_receipt_after_the_lift`, `test_j1_a_frozen_capacity_answer_stops_at_the_receipt` |
| R5-P2-3 | 정책 거절 영수증이 있는 revision의 survivor refresh(`forceRecompile`) | refresh가 공유 카드만 갱신하고 영수증은 첫 결과 그대로. 유료 refresh 1 | `test_r4_b1_survivor_refresh_extracts_a_recorded_revision_and_keeps_its_receipt` |
| R5-P1-2 | job A 미반환 진입 뒤 drop, job B는 신뢰 증거가 있는 `resource_deferred` 환불 뒤 미반환 진입, drop, job C | 환불이 진입 직전 값을 되돌려 B의 두 번째 진입이 retry를 쓰고 C는 발송 없이 `interrupted`. 미반환 진입 2(환불 1 별도) | `test_r5_p1_2_a_no_charge_refund_does_not_reopen_the_revision_crash_retry` |
| R4-3A | job A 미반환 진입 1회 뒤 drop, 새 event job B 진입 뒤 멈추고 재claim | B의 재claim은 slot 소진으로 `interrupted`. 유료 2 | `test_r4_3a_a_replacement_job_reclaimed_after_its_stop_is_not_paid_a_third_time` |
| R4-3B | job A가 두 claim에 걸쳐 미반환 진입 2회 뒤 drop, 새 event job B | B 발송 0, `interrupted`. 유료 2 | `test_r4_3b_two_unreturned_entries_of_one_job_close_the_revision_for_the_next` |
| R4-3C | unknown host, 앞의 두 CLI가 후보 없는 답을 반환, 세 번째가 정상 답 | 쓰지 않은 반환 답은 fallback 전에 슬롯을 푼다. 3회 호출, `cards_written`. 크래시 없는 정상 경로는 revision retry를 쓰지 않는다 | `test_r4_3c_fallback_after_returned_unusable_answers_keeps_the_crash_retry` |
| R4-3D | 답이 반환됐지만 `CompileWork` 저장 전 owner가 멈춤, 반복 | 두 번째 진입이 retry를 쓰고 세 번째는 발송 없이 `interrupted`. 유료 2. 승인된 수동 재컴파일 1회, 원문 편집 1회 추출 | `test_r4_3d_answers_lost_before_their_checkpoint_close_the_revision_with_both_escapes` |
| R4-P2-4a | Git 프로세스 하나가 40 ms(가짜 시계)라 한 page가 250 ms를 넘음 | 시간 초과 pass마다 다음 예산이 두 배(`retention.sourceResultSeconds`, 상한 4초). 4회 이내에 page가 끝나 옛 revision 4개 삭제 | `test_r4_p2_4_a_slow_git_doubles_the_next_budget_until_a_page_completes` |
| R4-P2-4b | 어떤 예산도 맞지 않는 Git, 이후 빠른 host | 예산은 4초에서 멈춘다. 빠른 pass가 끝나면 절반씩 250 ms로 돌아온다 | `test_r4_p2_4_the_pass_budget_stops_at_its_cap_and_a_fast_pass_returns_it` |
| R4-P2-4c | 빈 sweep에 죽은 branch 범위, 느린 Git | manifest 1회로 범위를 정리한다. 시간 초과는 `observation_over_budget`으로 예산을 키운다 | `test_r4_p2_4_an_empty_sweep_prunes_a_dead_branch_scope_under_slow_git` |
| R5-P2-1a | `maintain`이 영수증 보존 정리(`collect`)를 도는 동안 기다리지 않는 카드 writer가 두 카드 잠금을 잡는다 | 네 pass 모두 잠금 획득, 옛 revision 2개 삭제. `collect`는 카드 잠금 밖에서 돈다 | `test_r5_p2_1_receipt_retention_runs_while_a_card_writer_takes_both_locks` |
| R5-P2-1b | Git 호출 상한(`MAX_GIT`)에서 끊긴 pass | `observation_over_budget`이어도 시간 예산을 키우지 않는다 | `test_r5_p2_1_a_pass_stopped_by_its_git_call_cap_keeps_its_time_budget` |

### r5 지적의 처리

| 지적 | 처리 | 근거 |
|---|---|---|
| P1-1 `CapacityWork`에서 `policyRecovery` 메타 유실 | J3로 사라진다 | 재생이 없다. 얼린 답(`CompileWork`·`CapacityWork`)은 정책 거절 영수증에서 실행되지 않는다(J1-1A~1D) |
| P1-2 `no_charge` 환불이 `retryUsed`를 초기화 | 수정 | `_reserve_source_entry`가 `before`를 저장하고 `_release_source_entry(refund=True)`가 그 값으로 되돌린다. R5-P1-2(수정 전 코드에서 미반환 진입 3) |
| P2-1 `collect`가 카드 잠금 안에서 최대 4초 | 수정 | `maintain`이 `collect`를 `_card_locks` 밖에서 부른다. Git 호출 상한 pass는 예산을 키우지 않는다. R5-P2-1a·b |
| P2-2 정책 복구 `terminal_source_work`·`_policy_recovery_hold` 2회 과금 | 사라진다 | 정책 해제에 유료 경로도 재생도 없다 |
| P2-3 cross-job 정책 복구 쿼터 보류·`provider_attempt_allowed` | 사라진다 | `:policy-recovery:` 키·`_source_recovery_prefixes`·`policy_recovery_prefix`·`claim_job`이 없다. 시도 키는 언제나 현재 job의 것이다 |
| P3-1 `source_results.py` 구 주석 | 수정 | 미반환 진입 뒤 재진입을 job·claim과 무관하게 센다는 주석 |
| P3-2 retention 삭제 연동(M3) 시험 공백 | 사라진다 | `drop_recovery_attempts`가 없다 |
| P3-3 4A·4B와 4C·4D 종료 사유 불일치 | J3로 사라진다 | `replay_unavailable`·`policy_reconciled`가 없다. 정책 거절 영수증이 그대로 결과다 |

### r6 지적의 처리

사용자 결정(2026-12-16): 정책 경로에서 r4·r5·r6 세 라운드 연속 지적이 나와 무료 재생도 제거한다(J1~J3). 리뷰 수정은 P1까지만 한다. J1의 범위는 두 main 계약 시험으로 정한다. 얼린 답을 가진 job은 정책 거절 영수증에서만 멈추고 다른 job의 일반 영수증에서는 이어 쓴다(`test_markerless_source_failure_skips_the_dispatched_backfill_item`). 정책 거절 영수증은 skipPaths가 실제로 원문을 제외할 때만 쓰고, 쓰지 않은 후보가 남은 채 그 밖의 증명이 바뀌면 main처럼 재시도해 얼린 답을 쓴다(후보가 남지 않았으면 일반 결과로 닫힌다. `test_compile_loop_110`의 `test_p11_p18_saved_split_reuses_its_answer_after_freshness_and_writer_failures`, authority_lost).

| 지적 | 처리 | 근거 |
|---|---|---|
| P1-1 얼린 일반 답(`CompileWork`)이 정책 영수증과 공존할 때 `admitted` 우회로 stale 쓰기·삭제 카드 부활·유료 split | 수정(J1) | `admit_job(admitted)`가 정책 거절 영수증이면 얼린 답을 가진 job도 끝낸다. J1-1A~1D와 `CapacityWork` 칸. `admitted` 우회를 되돌린 mutation은 다섯 칸 모두 실패(쓰기·부활·split) |
| P2-1 저장 재생 답의 `writer_terminal` 정산 누락 2건 | J3로 사라진다 | 저장 재생 답(`_policyReplay`)과 `_frozen_replay`가 없다. `writer_terminal`은 `terminal_failure`만 insert-if-absent한다 |
| P2-2 `record_publication`의 재제외 조기 종결·부분 삭제 미정산 | J3로 사라진다 | `pending`·`resolved`·`replay_moved`·`account_rejection`이 없다. `record_publication`은 첫 결과만 쓴다 |
| P2-3 모델 출력의 `_policyRecovery`·`_policyReplay` | J3로 사라진다 | 두 키를 읽는 코드(`_policy_target_result`의 울타리, `_frozen_replay`)가 없어 모델이 보내도 의미가 없다 |
| P3-1 시험 공백(M6 `_replayable`, M7 `writer_terminal` 저장 재생, `CapacityWork` 4C·4D) | M6·M7은 대상 코드와 함께 사라진다. `CapacityWork` 경로는 J1 칸으로 | `test_j1_a_frozen_capacity_answer_stops_at_the_receipt`가 실제 용량 admission으로 `CapacityWork`를 만든다 |
| P3-2 174·184행 구 문장 | 수정 | crash 슬롯은 job·claim과 무관하게 센다(V3·A1). retention 시간 예산은 250ms에서 시작해 상한 4초까지 두 배로 늘린다 |

### 보존 정리 시험의 시계

`memvane/wiki/pipeline/tests/integration/test_retention.py`에서 실제 Git으로 한 pass의 결과(`complete`·`observation_over_budget`)를 단정하는 시험은 `git_clock`으로 돈다. `git_clock`은 pass의 합산 wall time(모듈 시계)을 고정하고, pass 예산 `SECONDS`를 `MAX_SECONDS`(4초)로 주입해 각 Git subprocess의 timeout을 상한으로 둔다. `Budget.git`은 남은 예산을 각 Git 프로세스의 subprocess timeout으로 넘기므로, 시계만 고정하면 느린 호스트에서 Git 하나가 250ms를 넘겨 pass가 시간 초과로 끝난다. 주입하면 pass는 Git 호출 수(`MAX_GIT`, `MAX_QUERIES`)로 끝나고, 시간 초과는 Git 프로세스 하나가 4초를 넘을 때만 남는다. 대상은 `sweep`, T39 두 칸, T51 worktree·최종 관측, T53 stash reflog·untracked scope, r5 call cap 칸이다. 예산의 두 배·상한·반감은 모듈 시계를 주입하는 `slow_sweep` 칸(r4 P2-4)이 따로 단정한다. 여러 pass의 제거 수 합만 보는 실제 시계 칸(T50 reap·attribute, T53 alias, r5 writer lock)은 적응 예산이 몇 pass 안에 끝까지 가므로 그대로 둔다.

### r7 남은 지적

- P1(정책 거절 영수증이 있어도 공동 원문 삭제의 자동 survivor refresh가 그 revision을 다시 추출하거나 얼린 답으로 공유 카드를 쓴다): 의도된 예외로 유지한다(사용자 결정). 공동 원문 삭제라는 별도 사건이고, 그 시점에 원문은 제외가 풀려 있다. B1·R5-P2-3 칸이 이 동작을 단정한다.
- P2-1(Git 정책 관측 실패가 `ignoreCase=None`으로 남아 `excluded_source`의 fail-closed 거절이 `source_excluded_after_extract` 영수증이 됨): 후속. 영수증 판단에 정책 관측 증명과 실제 패턴 일치를 함께 요구한다.
- P2-2(쓰지 않은 후보가 없을 때 관계없는 증명 변경도 일반 결과 영수증으로 revision을 닫음): 후속. 지금 동작은 위 J1 설명에 적었다.
- P2-3(`test:affected` 묶음 채움이 runner별 Python 3.9 추정을 합하지 않음): 후속. 다른 도메인 runner 둘의 3.9 추정 합이 900초를 넘는 묶음을 나눈다.

### 무료 재생 삭제의 CGC 영향(r6)

삭제한 기호와 그 호출부(`repo_path`=이 worktree, 리뷰 사본 결과는 제외, `eligible_recovery_targets`처럼 CGC 결과가 깨지는 기호는 `rg`로 보완).

| 삭제한 기호 | 제품 호출부(함께 삭제·수정) | 시험 호출부 |
|---|---|---|
| `source_result.RECOVERY`·`PolicyRecovery`·`plan_job`·`policy_candidate`·`_bound_replays`·`_replayable`·`_replay_candidate`·`settled`·`_blocked_candidates`·`_verified_ordinals`·`_open_ordinals`·`POLICY_RESULTS`·`REPLAY_LIMIT`·`REPLAY_UNAVAILABLE` | `admit_job`, `finish_job`, `record_publication`, `rejected_after_extract`, `job_extraction.extraction_retry_available` | `test_compile_decisions`(`test_retention_pages_are_bounded_in_bytes`로 재작성), 영수증 시험의 K·R5·H3 칸(J1·J2 칸으로 재정의) |
| `REPLAY_MARK`(`_policyReplay`)·`_frozen_replay`·`replayed` | `split_allowed`, `writer_terminal`, `finish_job` | T49·R5-4C·4D 칸(J1 칸으로 재정의) |
| `account_rejection`, `_RoundState.excluded_candidates`·`replay_moved` | `wiki_compile_worker._publish_round`(정책 거절 표시는 main의 `_account_permanent_rejection`이 `excluded_rejected`로 한다) | 없음 |
| writer 울타리 `_policyRecovery`(`policy_recovery_target_changed`) | `wiki_compile._policy_target_result`(인자 `candidate` 제거), `backfill_work.writer_disposition` | R5-4A·4B 칸(J1 칸으로 재정의) |
| `card.policy_recovery` 모듈, `card.api.recovery_target`·`eligible_recovery_targets` | `source_result`, `intake.discovery_policy.settle_receipts`(정책 분기와 `policy_paths` 인자 제거) | 없음. card api 이름 한도 50→48(`v1_guard`, `static.test.mjs`) |
| `types.SOURCE_RESULT_OUTCOMES`의 `policy_reconciled` | `source_result.read`, `discovery_policy.settle_receipts` | 없음 |

바꾼 기호.

| 기호 | 제품 호출부 | 시험 호출부 |
|---|---|---|
| `admit_job(root, job, observed, selected_route, claim, cpath, *, admitted)` → `(finished, guard)` | `wiki_compile_worker.process_job` | J1·J2 칸, C·D, H1·H2·H4, main `test_markerless_source_failure_skips_the_dispatched_backfill_item` |
| `recheck_publication(…, excluded)`, `rejected_after_extract(…, excluded)`(원문이 제외되지 않은 증명 변경은 기록 없음), 새 `_source_excluded(root, current, revision)` | `_publish_round`, `_publish_extracted`의 `recheck`, `job_extraction._check_extraction_attempt` | S31 route 이동 칸, R1~R10, T06, main `test_compile_loop_110`(authority_lost) |
| `writer_terminal(root, job, observed, reason, source_id)` | `process_job`(저장 terminal), `_pause_checkpoint` | C, T44 |
| `finish_job`·`_finish_job`(`recovery` 제거) | `process_job` | 영수증 시험 전체 |

영속 데이터의 writer·reader.

| 데이터 | writer | reader |
|---|---|---|
| `suppressions` `source_extraction_result`(`outcome`·`jobId`·`candidateCount`·`blobOid`·`reason`) | `source_result.write`(`record_publication`·`writer_terminal`·`writer_rejected`·`_finish_job`의 실패 결과)·`rejected_after_extract` | `source_result.read`·`admit_job`, `discovery_policy.settle_receipts`, `refresh_settlement`, `wiki_backfill.discover`, `source_receipt_retention` |
| `suppressions` `paid_attempt` `source-extract:` 슬롯의 `entered`·`retryUsed`·`before` | `_reserve_source_entry`, `_release_source_entry` | `_reserve_source_entry`, `paid_attempt_stalled` 판정(`job_extraction`) |
| `backfill_checkpoints`·`capacity_answer`의 얼린 답 | `CompileWork.prepare`·`CapacityWork.prepare` | `process_job`(정책 거절 영수증이면 열고 실행하지 않음) |

v1.1.16 출시 writer는 `source_extraction_result`·`source-extract:` 슬롯을 쓰지 않는다. 출시되지 않은 빌드가 쓴 영수증의 `pending`·`resolved`, `policy_reconciled` 결과, 얼린 답의 `_policyReplay`는 읽지 않는다. `policy_reconciled` 행은 무효 영수증이다. `admit_job`은 그 revision의 자동 job을 `source_extraction_result_invalid`로 건너뛰고, discovery는 그 revision을 `invalidReceipts`로 세고 pending에서 뺀다. 그 행은 출시되지 않은 빌드만 쓴다.

### 정책 복구 삭제의 CGC 영향

삭제한 기호와 그 호출부(`repo_path`=이 worktree, 리뷰 사본 결과는 제외, 새 기호는 `rg`로 보완).

| 삭제한 기호 | 제품 호출부(함께 삭제) | 시험 호출부 |
|---|---|---|
| `source_result.reserve`·`recovery_attempt_key` | `job_extraction._call_generation` | `test_excluded_target_settlement` r4 A1·A2(삭제) |
| `source_result.plan_recovery`·`bind_recovery_target`·`publication_candidates`·`_checkpoint_group`·`_capture_group_target`·`recovery_engines`·`_held_recovery_applies`·`_close_held_recovery`·`RECOVERY_TERMINAL` | `plan_job`, `wiki_compile_worker._extract_for_job`·`_publish_round`·`_publish_extracted`·`_SETTLING`, `admit_job` | 같은 시험 파일의 정책 복구 칸(삭제) |
| `types.policy_recovery_prefix`, `source_results.drop_recovery_attempts`·`_source_recovery_prefixes`·`source_recovery_exhausted`·`owns_source_claim` | `write_source_result`, `retention.prune_suppressions`, `decisions.transport_job_wait`, `ui.project_settings._policy_recovery_exhausted` | 없음 |
| `execution._policy_recovery_hold`, `_PaidEntry.policy_recovery`·`claim_job`·`stalled` | `execution._start_paid_attempt`·`_settle_paid_attempt` | 없음 |
| `call_paid(policy_recovery, claim_job)`, `track_paid_attempt`·`note_transport_failure`·`_owns_paid_claim`의 `claim_job` | `job_extraction._call_generation`·`_run_split`, `wiki_verify_worker._invoke_review_plan`(기본값), `queues._require_checkpoint_claim` | engines `test_adapter_effort`, verify `test_automatic_recheck`·`test_retroactive_recheck`(인자 없이 호출, 무변경) |
| `queues.finish_claim`의 `:policy-recovery:` 예외, `retention._obsolete_progress`의 예외 | worker claim 종료, `retention.maintain` | ui `test_overview`·`test_wiki_verify_actions`, compile `test_age_prune`·`test_compile_loop_110`(무변경) |
| `extractors.lib.render_existing_context_section`의 `policyRecoveryTargets` | `_extract_for_job`이 쓰던 wiki 맥락 | engines 시험(main과 같은 출력) |
| UI `policyRecoveryExhausted` | `ProjectSkipPaths.tsx` `SkipPathsStatus`, `types.ts` | 없음 |

r5에서 바꾼 기호 중 재생 전용 기호는 위 r6 삭제 표에 있다. 남은 기호(`_reserve_source_entry`·`_release_source_entry(refund)`, `write_source_result`, `retention.maintain`·`Budget.capped`·`_adapt_budget`)와 영속 데이터는 r6 표가 현재 상태다.
