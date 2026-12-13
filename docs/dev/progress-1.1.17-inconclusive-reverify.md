# 1.1.17 첫 판정 inconclusive 카드의 자동 재검수

## 경로 확인

**기준 `33a94ad9`에서 첫 `kind: review`가 유효한 `inconclusive`로 종결되면, 같은 게시 세대·카드 바이트·원문·호스트 환경에서 두 번째 유료 검수를 자동 예약하는 경로가 없다.** 원문이나 카드가 바뀐 뒤의 검수와, 중단된 검수 행을 재개하는 경로는 존재한다. 이 결론은 소스 및 출시 태그 대조 결과다. 실제 발생 건수는 미확인이다. 이 기준에는 `memvane/wiki/README.md`가 없어 verify·pipeline·compile 및 관련 하위 도메인 문서를 따른다.

이 문서에서 **J1**은 최초 판정을 낸 검수 행, **J2**는 그 판정을 이어받는 별도 검수 행이다. 같은 호스트·같은 세대의 연속 두 부정은 `discarded` 전환 조건이다. 파일 삭제는 휴지통 또는 lifecycle의 별도 동작이다.

| 확인한 경로 | 실제 writer에서 도달하는 결과 |
| --- | --- |
| 생성·부활 | `wiki_compile._compile_locked`와 `_publish_revived_card`가 `publish_first_card`를 부른다. `kind: review`를 먼저 쓰고 같은 tx ID의 `publish:…` 생성 이력과 이미지를 게시한다. 최초 부정은 유효한 증명·호스트일 때 `negativeStreak(count=1, jobId, genId, hostFingerprint)`와 `done/kept`를 한 트랜잭션에 기록한다. 여기에는 새 행 삽입이 없다. [compile](../../memvane/wiki/compile/wiki_compile.py#L1106) · [첫 카드 writer](../../memvane/wiki/verify/review_queue.py#L84) · [부정 처리](../../memvane/wiki/verify/wiki_verify_worker.py#L977) · [종결 트랜잭션](../../memvane/wiki/pipeline/discard_exchange.py#L85) |
| 교체 | 갱신 경로 `_enqueue_replace_update`는 `kind: replace`와 후보 이미지를 쓰지만, 보이는 첫 카드의 J2가 아니다. 부정이면 교체본만 정리하고 `done/kept`로 끝난다. [교체 writer](../../memvane/wiki/compile/wiki_compile.py#L1131) · [교체 부정 처리](../../memvane/wiki/verify/wiki_verify_worker.py#L1022) |
| claim 복구·실패·backoff | `recover_dead_verify_claims`, `claim_verify_batch`, `finish_verify_job`, `release_verify_claim`은 미종결 행을 돌려 쓴다. 전송 실패와 잘못된 응답은 유효한 판정 전에 닫히거나 같은 행에서 재시도된다. `resume_environment_reviews`의 대상은 환경 불가로 보류된 교체 행이다. 확정된 `done/kept`를 다시 claim하는 경로는 없다. [claim](../../memvane/wiki/pipeline/store.py#L448) · [큐와 환경 재개](../../memvane/wiki/pipeline/verify_queue.py#L38) · [실패 분기](../../memvane/wiki/verify/wiki_verify_worker.py#L670) · [정산 재시도](../../memvane/wiki/verify/wiki_verify_worker.py#L1184) |
| 1.x 이관·복구 스캔 | `v1_reviews`는 실제 미완료 JSONL 작업과 교체 이미지를 변환하고 `import_v1_ledgers`가 큐에 쓴다. `reload_unreviewed`와 실제 compile pass의 `reconcile_unreviewed`는 대상 스캔 후 원장 판정을 거친다. `verify_verdict` 또는 일치하는 종결 행에서 `reviewed`, 복구 가능한 감사 이력에서 `reviewed`, 저장된 통과에서만 `resume_pass`다. 앞의 두 경우 큐 증분은 0이고, 통과 재개 행에는 저장된 `_verdict`가 들어간다. 별도로 `_review_payload_status`는 `requeue_exhausted`의 저장 `engineEnvironment`가 달라지면 `queue`를 반환하고 새 일반 review를 삽입한다. 정상 `done/kept`의 `inconclusive`는 그 분기에 들어가지 않는다. `current_history_missing`는 현재 게시 세대에 맞는 이력이 없을 때의 초기 검수 복구다. 이력 없는 대상을 두 번째 부정으로 취급하는 경로는 아니다. [이관](../../memvane/wiki/pipeline/migrate.py#L136) · [후보 생성](../../memvane/wiki/verify/review_queue.py#L441) · [스캔 진입](../../memvane/wiki/compile/wiki_compile_worker.py#L1640) · [환경 변경 분기](../../memvane/wiki/pipeline/review_reload.py#L433) · [분류와 삽입](../../memvane/wiki/pipeline/review_reload.py#L558) |
| 보존 정리 | 현재 `prune_terminal`은 일치하는 종결 review의 판정을 승격·보호한 뒤 행을 지운다. 정상 J1은 이미 증명 행이 있다. 옛 보존 정리나 증명 부재로 생긴 이력 소실은 별도 회귀 대상이다. 증명·J1 행이 없으면 기존 폐기 streak도 성립하지 않는다. [보존 정리](../../memvane/wiki/pipeline/retention.py#L84) · [streak 검증](../../memvane/wiki/pipeline/discard_exchange.py#L115) |
| lifecycle·원문 변경 | `_needs_auto_verify_or_publish`는 판정 없음 또는 미게시 `pass`만 센다. 원문 변경은 `_enqueue_refreshes` → compile source 작업 → 새 추출·새 카드 또는 교체 검수로 이어진다. 삭제는 소유·원문 부재 증명으로 보관 후 제거한다. 같은 SHA의 refresh에 대한 중복 방지와 유료 검수의 두 번째 판정은 별개다. [lifecycle 힌트](../../memvane/wiki/lifecycle/wiki_lifecycle.py#L716) · [refresh](../../memvane/wiki/lifecycle/wiki_lifecycle.py#L503) · [재개](../../memvane/wiki/compile/wiki_compile_worker.py#L1388) · [원문 삭제](../../memvane/wiki/lifecycle/wiki_source_retire.py#L350) |
| dedup·supersession | dedup은 keeper 게시·이름표 이전과 loser 보관·삭제, dedup 원장 정산을 쓴다. 검수 행 생성은 없다. keeper 게시로 실제 카드가 달라져 정규 스캔에서 새 증명으로 잡힐 수 있다. supersession은 바뀐 원문 revision의 대체 카드 게시를 기다리거나 `held_ratio`·`held_truncated` 등으로 끝나며, 기존 J1에서 J2를 만들지 않는다. [dedup 게시](../../memvane/wiki/dedup/wiki_dedup_resolve.py#L107) · [dedup 제거](../../memvane/wiki/dedup/wiki_dedup_resolve.py#L639) · [supersession](../../memvane/wiki/compile/supersession.py#L418) |
| 수동 | fresh하고 열린 행이 없는 `inconclusive` 카드는 화면에서 `unactionable`이다. 다만 직접 preview/apply나 내부 API는 일반 수동 경로에서 그 판정을 거절하지 않는다. `enqueue_manual_review`가 기존 `done/kept` 뒤 실제 새 행을 넣을 수 있으며 `append_verify_unless_open`은 `queued/claimed`를 막는다. 따라서 수동으로는 도달 가능하지만 정상 화면의 자동 경로 근거가 아니다. [요약](../../memvane/ui/wiki_generated_summary.py#L122) · [서버 액션](../../memvane/ui/wiki_actions.py#L61) · [writer](../../memvane/wiki/verify/manual_requeue.py#L163) · [열린 행 검사](../../memvane/wiki/pipeline/store.py#L677) |

`is_legacy_history_unverified` 자체의 조건과 reconcile 결과를 구분한다. 정확한 현재 `publish:` 이미지·revision이 있으면 `_classify_payload`의 `not current` 조건을 지나지 않고, 이력이 빠졌으면 `queue_current_history_missing` 후보가 된다. 옛 `publish:` 메타데이터에 정확한 증명이 없는 경우 등에는 legacy 표시가 가능하다. 어느 쪽도 정상 `inconclusive`의 반복 검수로 취급하지 않는다. [legacy 분류 함수](../../memvane/wiki/pipeline/review_reload.py#L315) · [reconcile 분기](../../memvane/wiki/pipeline/review_reload.py#L558) · [화면 판정](../../memvane/wiki/verify/verdict_proof.py#L581)

## CGC 영향

정확한 worktree를 인덱싱하고 `find_callers`, `find_importers`, 테이블 이름 `find_code`를 조회했다. 기존 태그 그래프의 `v1.1.12+rev.2`·`+rev.3`·`v1.1.15` 호출을 대조하고, 로컬의 전체 1.x 태그 43개에서 writer·상태 SQL을 검색했다. 인덱스가 보고한 미해결 call edge는 1,089건이다. `publish_card`·`enqueue_manual_review`의 기본 CGC 결과는 20건에서 잘렸고, `reconcile_reviews`·`empty_wiki_trash`의 일부 제품 호출은 alias·함수 안 import 때문에 빠졌다. 아래 목록은 정확한 HEAD와 태그의 소스 검색으로 그런 빠진 호출과 동적 SQL을 보완한다.

| 원장·파일 | 제품 writer | 제품 reader와 호출부 |
| --- | --- | --- |
| `verify_jobs` 생성 | `queues._insert_job`의 `append_jobs` ← `review_queue.enqueue_review` ← `publish_first_card`/compile 교체. `decisions.import_v1_ledgers`. `review_reload._queue_unsettled`(초기·이력 복구·통과 재개). `store._append_manual` ← `append_verify_unless_open` ← UI 단건·일괄 `enqueue_manual_review`. 일반 큐의 `plan_jobs`·`finish_claim`도 generic 삽입 호출부이며, 제품의 verify 삽입 호출은 앞 네 경로다. [큐](../../memvane/wiki/pipeline/queues.py#L78) · [이관 tx](../../memvane/wiki/pipeline/decisions.py#L545) · [직접 삽입](../../memvane/wiki/pipeline/review_reload.py#L598) · [수동 tx](../../memvane/wiki/pipeline/store.py#L677) | verify worker·reload·`pending_source_review`, compile worker·`selected_execution`·`supersession._open_targets`, sync `_has_open_wiki_work`와 held-pass 조회, lifecycle prune·census, UI `wiki_adapters`·`wiki_generated_summary`·`wiki_actions`, `pipeline.summary`와 `app.entry_commands` 원장 상태 명령. [큐 판독](../../memvane/wiki/pipeline/verify_queue.py#L174) · [sync](../../memvane/sync/product_sync_worker.py#L1704) · [UI](../../memvane/ui/wiki_generated_summary.py#L57) · [원장 요약](../../memvane/wiki/pipeline/summary.py) |
| `verify_jobs` 상태·`_verdict` | `verify_queue`의 claim·supersede·환경 재개·`record_verify_verdict`·`finish_verify_job`·release, `store._recover_dead_claims`, `discard_exchange`의 raw pass·kept·교환 확정/복구·미지원 abort, `retention.prune_terminal`과 영구 삭제 정산. verify worker는 `_record_raw_verdict`·`_publish_pass`·`_commit_kept_atomic`에서 호출한다. [상태 writer](../../memvane/wiki/pipeline/verify_queue.py#L70) · [claim 재개](../../memvane/wiki/pipeline/store.py#L448) · [discard writer](../../memvane/wiki/pipeline/discard_exchange.py#L67) | `verdict_proof`의 활성·종결 결과, `review_reload._verify_jobs_status`, `discard_exchange._streak_matches_in_cur`, `decisions.work_availability`·provider/transport gate, `retention`, open-target 조회와 UI/CLI 위임 호출. 현 worker는 전용 상태를 pending/claim/due로 해석하고, UI 결과와 원장 summary에서는 활성 J2 한 건을 기존 queued/claimed/deferred 표현으로 변환한다. 종료 이후에는 저장된 판정과 중단 사유를 보여 준다. 현 `verdict_proof.verify_outcome_index/match_verify_outcome`은 동일 세대·proof의 `verify_recheck`를 함께 읽어 `verifyOutcome.jobReason`과 대기 상태를 보강하며, 기존 `_terminal_job_for`와 판정 선택은 그대로 둔다. 출시 UI는 새 영수증을 해석하지 않아 기존 판정이나 기존 job 상태를 표시한다. [결과 판독](../../memvane/wiki/verify/verdict_proof.py#L381) · [작업 가능성](../../memvane/wiki/pipeline/decisions.py#L265) |
| `card_generations` | `insert_generation`의 네 호출부는 `finish_publish_txn`(live publish), `append_jobs`(교체 예약 후보), `import_v1_ledgers`(manifest), `append_generation`(일반 쓰기 API)이다. `prune_generations`가 삭제한다. 현 설계의 최초 행 연결·승계 writer는 기존 reconcile/수동 insert 트랜잭션 안에서 해당 세대의 `row_json.initialReviewJobId`만 CAS로 갱신한다. 같은 세대 ID·origin·proof에서 값이 비어 있거나 정확히 승계 원 ID와 일치해야 하며, 삽입과 갱신은 함께 성공해야 한다. [삽입](../../memvane/wiki/pipeline/decisions.py#L46) · [게시](../../memvane/wiki/pipeline/store.py#L625) · [정리](../../memvane/wiki/pipeline/retention.py#L143) | `generations/latest_generation/generation_records` ← compile 대상 해결·중복/소스 증명, `review_queue._engines`, `verdict_proof`·`review_reload._target_ledger_evidence`, `discard_exchange._latest_publish_gen_in_cur`, `publish.card_recovery_state`, dedup·supersession·lifecycle 소유 판정, 원장 요약. 출시 `_latest_publish_gen_in_cur`와 `_is_explicit_disabled_creation`은 기존 action·SHA·revision·reviewState만 읽고, `generation_records`·`prune_generations`의 기존 행 ID·origin·순서도 유지된다. [판독 API](../../memvane/wiki/pipeline/decisions.py#L591) · [reload 조인](../../memvane/wiki/pipeline/review_reload.py#L499) |
| `publish_txns` | `publish.publish_card`의 temp → `begin_publish_txn` → 교환/rename → `finish_publish_txn`. `_apply`·`_finish_then_drop_temp`·`recover_publishes`·`_recover_one`이 상태를 마감하고 `prune_terminal`이 정리한다. 제품의 `publish_card` 호출부는 첫 카드·verify 통과·dedup keeper·lifecycle 출처 patch다. [게시](../../memvane/wiki/pipeline/publish.py#L246) · [verify](../../memvane/wiki/verify/wiki_verify_worker.py#L730) · [출처 patch](../../memvane/wiki/lifecycle/wiki_source_retire.py#L767) | `open_publish_txns`, `recover_card_intents`, `card_recovery_state`, `blocked_card_targets`, `summary`, `prune_terminal` 및 위 호출을 경유하는 compile·verify·reload·UI·dedup. publish의 wiki-relative 경로와 verify의 project-relative 경로를 혼용하지 않는다. [복구](../../memvane/wiki/pipeline/publish.py#L286) · [열린 txn](../../memvane/wiki/pipeline/store.py#L671) |
| `suppressions` 중 검수·게시 판정 | `write_review_suppression` ← `set_suppression`(verify verdict 저장), raw pass·kept·discard 정산/abort, `finish_verify_job`(중단), reload 보호본 복원·audit 복구, retention 승격. `card_image`는 publish 확정의 `remember_card_image`와 discard stage 3, `discard_intent`/image link/temp 보존은 discard exchange·recovery, provider/paid-attempt는 `engines.execution` → `decisions`. `supersession`·dedup·tombstone/pruned revision·영구 삭제 영수증은 각 완료·정리 writer가 기록한다. [판정 쓰기](../../memvane/wiki/pipeline/review_reload.py#L367) · [이미지](../../memvane/wiki/pipeline/decisions.py#L78) · [discard 복구](../../memvane/wiki/pipeline/discard_recovery.py#L324) · [정리](../../memvane/wiki/pipeline/retention.py#L277) | 검수 proof·streak·기존 통과 재개, publish/discard 복구, compile·dedup·lifecycle 소유 조회 및 원문 복구, transport admit/wake, retention·UI. `card_image_matches`의 제품 호출부는 dedup `machine_owned_in_store`, lifecycle `_run_census`·`_preview_ownership`·`_collect_candidates`·`_retire_ownership_error`·`_retire_one_deleted_card`·`_classify_one_card`·`_unlink_owned`·휴지통 `card_owned`, discard `inspect_negative_streak`다. [이미지 비교](../../memvane/wiki/pipeline/records.py#L84) · [재검수 분류](../../memvane/wiki/pipeline/review_reload.py#L414) · [provider gate](../../memvane/wiki/pipeline/decisions.py#L418) |
| `suppressions.paid_attempt` (유료 검수 진입과 실패) | `engines.execution._start_paid_attempt/call_paid/complete_attempt` → `decisions.track_paid_attempt/note_transport_failure`. `provider_attempt_allowed` → `_remember_duplicate_probe`, `clear_transport_failures`(due만 해제), `retention._obsolete_progress`(닫힌 작업의 삭제)도 같은 kind를 쓴다. 제품 호출부는 verify의 `_paid_verdict/_obtain_verdict`, compile의 `job_extraction._attempts/complete_extraction/split_over_budget`이다. 설계의 구간 카운터와 claim별 결과 비교 갱신은 전용 상태의 검수만 적용한다. | `_start_paid_attempt`가 진입·종결·due를 읽고, verify claim/backlog와 compile dispatch가 `job_provider_availability`·`transport_job_wait`를 사용한다. `_quota_duplicate`와 `_remember_duplicate_probe`는 중복 probe를, `_obsolete_progress`는 job 생존·종결을 확인한다. 0회 유료 증명은 현재 진입만 보지 않고 앞선 모든 시도를 묶는다. [실행 writer](../../memvane/wiki/engines/execution.py#L353) · [원장 reader와 writer](../../memvane/wiki/pipeline/decisions.py#L397) · [compile 호출](../../memvane/wiki/compile/job_extraction.py#L119) · [정리](../../memvane/wiki/pipeline/retention.py#L500) |
| 내장 adapter의 미실행 표식 | `entry.run`의 Claude·Codex·Hermes 등록 진입점 → 각 adapter `main` → `lib.run_adapter`·`run_isolated_detailed`·`_run_isolated_admitted`. `runtime_admission.provider/provider_popen`의 spawn 전 분기에서만 원인을 전달한다. worker 자체의 spawn 전 예외에는 child 표식 대신 실행 계층이 타입을 붙인다. | `execution.run_extractor`가 실행한 argv와 구조화 stdout·종료 코드·현재 claim을 대조한다. `_paid_verdict/_process_claimed_review`가 승인된 분류를 슬롯 반환과 환경 대기/최초 승계의 근거로 넘긴다. custom stdout·stderr와 출시 adapter의 bare exit code는 증명 출처에 포함하지 않는다. [argv 해석](../../memvane/wiki/engines/execution.py#L40) · [entry 등록](../../entry/run.py#L28) · [내부 spawn](../../memvane/wiki/engines/extractors/lib.py#L454) · [adapter 출력](../../memvane/wiki/engines/extractors/lib.py#L642) · [runtime 진입](../../memvane/runtime/runtime_admission.py#L126) |
| `audit_events`·frontmatter status | `verify_worker.log_verdict` → `PipelineAuditLog.append`, publish·discard·이관/retention·dedup/retire 경계의 이벤트. 카드 상태 작성은 compile `markdown_page`/생성·부활·교체, verify `render_verification_text`/publish, `_execute_discard_exchange`, 수동 wiki-compile 및 자동 compile에 공통인 `_compile_locked`. dedup keeper fold·출처 patch는 이미지와 출처 증명을 바꿀 수 있다. 삭제 writer는 dedup loser, lifecycle retire/delete·prune, 휴지통 apply다. [렌더](../../memvane/wiki/compile/wiki_compile.py#L590) · [통과 stamp](../../memvane/wiki/verify/verification_stamp.py) · [폐기](../../memvane/wiki/verify/wiki_verify_worker.py#L926) · [수동 compile](../../memvane/wiki/compile/wiki_compile.py#L977) · [휴지통](../../memvane/wiki/lifecycle/wiki_trash_apply.py#L302) | 감사는 `review_reload`/ `verdict_proof`의 복구 및 진단·UI, retention. status는 verify·manual/reload·compile·dedup·supersession·lifecycle census와 삭제/휴지통 증명, UI list/detail와 action, recall/색인 신뢰 검사가 읽는다. `generated`와 `discarded`가 `verified` 증명으로 해석되지 않는 경계를 검사한다. [감사 조회](../../memvane/wiki/pipeline/review_reload.py#L499) · [검수](../../memvane/wiki/verify/wiki_verify_worker.py#L1071) · [신뢰](../../memvane/wiki/card/trust.py#L80) · [UI](../../memvane/ui/wiki_list_cards.py#L85) |

**시험 호출부.** CGC에서 publish/verify를 직접 호출하는 `test_review_rows`, `test_discard_transition`, `test_verify_repair_regressions`, `test_pipeline_store`, `test_pipeline_summary`, `test_single_rename_publish`, `test_retention`과, compile의 `test_review_reload`·`test_age_prune`·`test_superseded_revision`·`test_discard_revival_and_recovery`, lifecycle의 `test_wiki_auto_maintenance`·`test_lifecycle_retire_races`·`test_wiki_source_retire`, UI의 `test_wiki_verify_actions`·`test_wiki_api`·`test_wiki_discarded_ui`·`test_wiki_trash_empty`·`test_wiki_trash_isolation`, sync의 `test_sync_discard_intent_wake`·`test_sync_publish_held_wake`를 확인했다. 유료 진입 경계는 verify `test_wiki_verify_worker`, compile `test_compile_loop_110`·`test_checkout_fingerprints`, engines `test_adapter_entry`·`test_adapter_effort`·`test_adapter_isolation`이 사용한다. 이 호출부는 제품 writer 인벤토리에서 제외한다. 아래 회귀 계획에서 writer 실출력을 만드는 fixture만 판정 입력으로 가져온다.

### 출시 1.x writer·reader

| 로컬 태그 집단 | 공유 상태를 쓰고 읽는 경로 |
| --- | --- |
| `v1.0.0…v1.0.24`, `v1.1.0…v1.1.2` | JSONL 계열. compile의 `_verify_job`·`_compile_locked`가 verify queue와 generated manifest를 기록하고 verify worker가 claim·판정 log 및 카드 게시·복구를 처리한다. 끝쪽 태그는 `first_card`, `pending_handoff`, `promotion`, `queue_publication`으로 첫 카드·교체·미정산 이미지 경계를 나눈다. 현재 `migrate`, `review_queue.v1_reviews`와 `verdict_proof.v1_verdicts`가 가져오는 쪽이다. 옛 worker는 현재 SQLite J2를 직접 소비하지 않지만 같은 카드 디스크를 바꿀 수 있다. [현재 JSONL reader](../../memvane/wiki/pipeline/migrate.py#L136) · [변환](../../memvane/wiki/verify/review_queue.py#L338) |
| `v1.1.4…v1.1.11` | SQLite 전환 계열. `review_queue.enqueue_review/publish_first_card`, `store.begin/finish_publish_txn`, `decisions.insert_generation/import_v1_ledgers`, `verify_queue.claim_verify_batch/finish_verify_job`, verify worker, dedup·lifecycle·retention이 같은 원장/카드를 사용한다. 최신 판정 보강을 전제하지 않는다. |
| `v1.1.12`, `+rev.2`, `+rev.3`, `v1.1.13`, `v1.1.14` | 같은 SQLite writer/reader에 reload·reconcile, `record_verify_verdict`, proof·보존 경로가 있다. `kind: replace` 이미지, 증명과 맞지 않는 같은 바이트 또는 잃은 판정 이력은 그대로 이어받지 않는다. `v1.1.12+rev.2/+rev.3`의 실제 compile → publish, raw verdict와 publish 복구 엣지를 태그 그래프에서 확인했다. |
| `v1.1.15`, `v1.1.16` | 직전 그룹에 `discard_exchange.commit_negative_kept_and_finish`·`inspect_negative_streak`·`_commit_discard_stage3` 및 discard recovery/휴지통이 추가된다. `v1.1.16`은 세대별 proof, 미정산 기록, 보존 승격과 환경/전송 재개 분기를 함께 쓴다. 이 작업의 verify·pipeline 소스는 `v1.1.16^{commit}`과 동일하다. `v1.1.15` CGC에서 `_commit_kept_atomic` → 종결 writer 연결을 확인했다. |
| `v1.1.16`의 같은 키 `paid_attempt` | `decisions.track_paid_attempt`는 결과가 있는 분기에서 `entered=False`·`interrupted` 삭제를 쓰고, `note_transport_failure`는 JSON을 기존 필드만으로 다시 만든다. 결과 기록은 알 수 없는 새 카운터를 보존할 수 있어도 진입 제한에서 읽지 않으며, 전송 기록은 그 필드를 지우고 `complete_attempt`는 행을 지운다. 전용 verify 상태는 구 `claim_verify_batch/recover_dead_claims`에 보이지 않아 그 키로 진입·해제·전송 writer가 호출되지 않는다. 구 retention은 job이 존재하고 비종결이면 같은 attempt를 유지한다. 다른 행의 구 성공 writer가 같은 엔진의 `transport.due`를 앞당길 수 있고, 그 UPDATE는 카운터를 유지한다. 일반 `queued/claimed` 행에서는 구 writer가 그대로 진입하고 덮어쓸 수 있다(C28–C29). |

태그 행은 `git grep <ref> -- memvane/wiki`로 재확인할 수 있다. 주요 기준점은 `v1.1.2:memvane/wiki/compile/wiki_compile.py:1033,1393`, `v1.1.4:memvane/wiki/verify/review_queue.py:44`, `v1.1.14:memvane/wiki/pipeline/review_reload.py:476`, `v1.1.15:memvane/wiki/verify/wiki_verify_worker.py:919`, `v1.1.16:memvane/wiki/pipeline/review_reload.py:558`이다. 태그 묶음은 저장 형식별 검증 단위다. 실행 parity는 대표 writer/reader 전환 시험에서 확인한다.

**출시 코드의 일반 검수에도 무한 재진입 경로가 있다.** `main@33a94ad9`와 `v1.1.16`에서 같은 코드다. 일반 `review`의 유료 응답 뒤 raw 저장 전 예외가 나면 `finally`가 같은 job을 `queued`로 반환한다. 다음 claim에서 런타임이 subprocess 실행 전에 `ResourceDeferred`를 내면, 공통 paid writer는 이전 `entered/interrupted`를 없애고 worker는 같은 job을 보존한다. 이 두 결과를 반복하면 같은 job·엔진·proof로 각 주기에서 한 번씩 잠재 유료 진입한다. 완료된 전송 실패가 없고, claim이 정상 반환되어 dead-claim 소진도 없다. 127 단독 반복에는 별도의 동일 사유 소진이 있으므로, 출시 결함의 증명에는 `resource_deferred` 조합을 사용한다. 소스에서 도달성을 확인한 경로에 해당하며 실제 고객 청구 빈도는 여기서 관측하지 않는다. compile 역시 같은 writer를 호출하므로 일반 행의 worker별 정산과 함께 별도 긴급 수정에서 확인한다. [paid writer](../../memvane/wiki/pipeline/decisions.py#L502) · [실행 전 자원 거절](../../memvane/wiki/engines/execution.py#L79) · [자원 대기](../../memvane/wiki/verify/wiki_verify_worker.py#L467) · [raw 저장](../../memvane/wiki/verify/wiki_verify_worker.py#L1034) · [claim 반환](../../memvane/wiki/verify/wiki_verify_worker.py#L1279)

## 설계

### 예약과 연속 판정

1. **게시 세대의 첫 판정임을 증명한 review를 J1로 인정한다.** 신규 생성·부활에서 `publish_first_card`가 넣은 review의 실제 `jobId`를 기존 publish generation JSON의 `initialReviewJobId`에 기록한다. 검수를 끈 채 게시했다면 기존 `reviewState='unreviewed_disabled'`와 정확한 카드 SHA·revision digest가 최초 미검수의 증명이다. 이 증명과 현재 세대에 남은 검수 기록을 함께 확인하고, 기존 reconcile `queue`나 이미 승인된 수동 writer가 실제 첫 행을 넣을 때 같은 트랜잭션에서 그 ID를 한 번 연결한다. 두 경로는 같은 조건을 사용한다. `unreviewed_disabled`는 게시 시점의 증명이다. 검수 이력을 보존하지 않는 구 writer가 이미 같은 세대를 소비했을 가능성을 배제할 수 없는 조합은 이력 불명으로 다룬다. 연결된 행이 아래 미실행 증명으로 유료 진입 0회 환경 소진으로 확정되면, 기존 환경 복구 reconcile이 후속 일반 review를 넣는 트랜잭션에서 그 행으로 최초 ID를 옮긴다. `_verdict`가 없거나 마지막 응답이 127이라는 사실만으로 유료 진입 0회를 단정할 수 없다. 앞선 모든 시도의 진입·실패 내역과 terminal 사유로 검사하고, timeout·중단 등 청구 가능성이 남은 시도나 이력 소실이 있으면 넘겨주지 않는다. 출시 행의 bare 75·127과 요약만으로는 과거 시도를 입증하지 못한다(C30). 출시 writer가 `producing_engine_unavailable` 분기에서 두 claim 모두 후보를 만들지 않았음을 행과 claim 이력으로 증명할 수 있으면 기존 승계를 적용한다(C25). 기존 paid-attempt 기록은 실행 중 증거로 쓰고, 후속 127이나 키 변경이 앞선 청구 가능성을 지우지 않게 한다. 연결된 최초 행의 유료 진입 0회가 확정되면 `dropped/requeue_exhausted`와 같은 트랜잭션에서 기존 `verify_recheck` 영수증에 `initial_unpaid`를 쓴다. 대상·게시 origin·revision proof·기존 최초 행 ID·실패한 `engineEnvironment`와 전체 시도의 무과금 종료 요약을 묶는다. 이 쓰기가 성공해야 행을 닫는다. 복구가 늦어 terminal 행과 paid-attempt가 사라져도 명시적 영수증이 승계 증명이다. 환경 복구 시 기존 일반 reconcile 삽입과 최초 ID 변경, 영수증의 승계 완료를 한 트랜잭션에서 비교 후 갱신한다. 일치하는 영수증 하나는 한 행에만 승계되고, J2가 예약된 영수증과는 상태로 구분한다. 이미 증명된 후속 판정이나 경쟁 행이 있으면 그 행의 기존 처리가 우선한다. 게시가 끝나 실제 이미지와 일치하는 세대의 origin·revision·연결 ID가 맞아야 한다. 이전 판정, 다른 열린 verify 행, 경쟁하는 후속 행 또는 이미 J2를 예약·정산한 영수증이 있으면 예약하지 않는다. 시간·동일 바이트·trigger는 최초 판정의 증명이 될 수 없다. [비활성 생성 증명](../../memvane/wiki/pipeline/review_reload.py#L308) · [기존 reconcile 삽입](../../memvane/wiki/pipeline/review_reload.py#L598) · [호출 진입 증거](../../memvane/wiki/pipeline/decisions.py#L502)
2. **적격 J1 종결과 J2 예약을 한 트랜잭션으로 기록한다.** fresh한 J1의 유효한 `inconclusive`에 대해 현재 카드와 검수 입력을 증명하면 `done/kept`·J2·예약 영수증을 함께 쓴다. J1의 `negativeStreak`는 기존 호스트·소유·세대 증명이 허용할 때만 같은 tx에 기록한다. 첫 판정 당시 호스트 목록을 확인할 수 없거나 폐기를 지원하지 않는 호스트가 있어도, 동일 카드와 검수 입력을 증명할 수 있으면 J2를 예약한다. 같은 생성 pass에서는 J2를 claim하지 않는다. 다음 compile pass에서 정상 verify 예산을 받으며 backoff가 있으면 due 이후에 실행한다. 열린 J2만 있어도 기존 `laya-compile` wake·idle·backlog 판단에서 찾는다. 예약·claim·정산의 쓰기 성공을 확인하고 commit 후 wake가 빠지면 기존 owner가 원장으로 재발견한다.
3. **J2의 동등성 조건을 고정한다.** 대상의 canonical 경로, 같은 `publish:` origin·generation ID, 카드 SHA+inode와 canonical revision digest를 대조한다. **변경**은 자동 재검수에 다음 검수 입력의 동등성을 추가로 요구하는 것이다. 실제 선택한 verify engine, adapter의 종류·실행 모드(호스트 기본 선택 또는 명시 지정), adapter가 넘긴 정규화한 provider/model ID, 적용된 effort 또는 adapter가 선언한 effort 미지원 값, 검수 프롬프트 템플릿 해시, 유효 `maxSourceChars`, 실제 snapshot에서 원문별 전달 범위·절단 여부·전달 바이트 해시가 같아야 한다. 모델 ID는 adapter가 명시적으로 호출한 ID 기준이다. 모델을 호스트 기본값에 맡겨 `None`이거나 외부 adapter에서 관찰할 수 없으면 증명 불가로 종결한다(U3). 실제 호출 경계에서 J1 입력 증명을 raw 결과와 함께 기록한다. J2 유료 호출 직전과 raw 결과를 기록할 때 실제 실행 증명을 대조한다. 멈췄던 게시를 재개할 때는 이 실행 증명을 재사용한다. 설치 호스트 bundle fingerprint의 일치와 J1 행·streak의 연속성은 부정 판정의 폐기 자격에서 검사한다. 이 증명만 달라지거나 사라져도 같은 J2의 예약·환경 복구 대기·검수 실행·통과 게시를 유지한다. CLI 경로·바이너리 바이트·mtime, cooldown, quota, timeout은 동등성 해시에 넣지 않는다. CLI가 자동 업데이트돼도 나머지 조건이 같으면 J2를 이어간다. 다른 엔진이나 effort로 fallback하는 입력은 기존 J2의 허용 범위 밖이다. `verification_environment`와 기존 provider/backoff 키의 의미는 그대로다.
4. **J2 판정을 정산하고, 연속 부정의 폐기 자격은 별도로 확인한다.** `pass`는 raw 결과와 렌더를 먼저 J2 행에 저장하고 stamp·publish CAS 성공 또는 정확한 게시 복구 뒤 V를 정산한다. 이 게시에 J1의 행 생존이나 이전 호스트 fingerprint와의 일치는 필요하지 않다. 부정 판정은 기존 `inspect_negative_streak`·`_streak_matches_in_cur`·교환 직전 재확인을 따른다.
   - 같은 세대·proof·호스트에서 J1 행이 남고 다른 verify 행이 끼지 않아 `discard`를 충족하면 기존 교환으로 D를 정산한다.
   - 이전 호스트 fingerprint가 다르거나 J1 행·연속성이 사라져 `first_negative`가 되면 기존 `done/kept`로 G를 유지한다. 현재 호스트와 세대를 증명할 수 있으면 J2 ID를 기준으로 `negativeStreak.count=1`을 기록한다. 호스트 인벤토리나 교환 직전 호스트 동일성이 불확실하면 기존 kept 경로대로 streak 없이 G를 유지한다. 어느 경우든 새 J1을 만들거나 자동 J3를 예약하지 않는다. J2의 정산 영수증은 그 세대의 자동 예약을 닫는다.
   - 위와 달리 다른 writer가 실제로 카드·세대를 교체하거나 더 새 검수의 유료 처리·유효 판정이 우선하면 이전 J2의 중복 작업을 닫는다. 호출 없이 종결된 중간 행은 폐기 연속성은 끊어도 유효한 J2 판정을 막지 않는다.

   게시·폐기·보존 정산 전까지 기존 판정 proof가 유지된다. J2가 `done/kept`로 정산될 때에는 기존 kept writer로 J2 판정과 새 streak 또는 streak 없음, J2 종결·영수증을 함께 확정한다. 저장된 verdict나 이미 반영된 게시/교환을 복구할 때 유료 호출은 0회다. [기존 부정 정산](../../memvane/wiki/verify/wiki_verify_worker.py#L977) · [폐기 연속성 검사](../../memvane/wiki/pipeline/discard_exchange.py#L114) · [교환 직전 호스트 확인](../../memvane/wiki/verify/wiki_verify_worker.py#L958) · [경합 시 기존 kept 분기](../../memvane/wiki/verify/wiki_verify_worker.py#L891)

5. **유료 통과의 게시 보류는 기존 무과금 재개 계약을 따른다.** 유효한 raw `pass` 뒤 원문이 잠시 달라지거나 `source_unknown` 정산 재시도가 소진되면 동일 J2 행에 raw 결과를 두고 기존 영수증에 `publish_held` 사유를 기록한다. 기존 `resume_pass_publish`와 같은 freshness 판정, 판정 재사용 및 publish CAS를 사용하되 새 일반 행을 삽입하지 않는다. 같은 게시 origin·카드 이미지·원문 revision이 복원되고 현재 route·제외 정책과 게시 권한이 허용되면 기존 J2가 게시만 실행한다. 이미 검수한 입력의 호스트/모델 증명은 저장값을 쓰며, 게시 재개가 새 검수나 폐기 streak를 만들지 않는다. 다른 writer의 결과가 먼저 게시되거나 원래 이미지/세대가 교체되면 이 통과는 그 카드에 게시하지 않는다. 이 경우 J2를 종료한다. 보류 중에는 원문 갱신을 막거나 backoff 소진을 반복하지 않는다. 현 reconcile·wake는 기존 held-pass의 freshness 후보 조회에 이 영수증을 포함하고, 정확한 원문이 복원돼 게시할 수 있을 때에만 같은 J2를 깨운다. 원문이 돌아오지 않으면 게시 보류가 유지되며, 세대·이미지 교체나 원문 삭제가 확인되면 기존 refresh/retire 흐름이 우선한다. 부정 raw가 원문 변경으로 미정산된 경우에는 기존 계약처럼 판정 근거를 보존하고, 원문 복원만으로 유료 호출이나 `discarded` 전환을 재개하지 않는다. [기존 원문 변경 처리](../../memvane/wiki/verify/wiki_verify_worker.py#L783) · [기존 통과 재개 분류](../../memvane/wiki/pipeline/review_reload.py#L446) · [held-pass wake](../../memvane/sync/product_sync_worker.py#L1684)

   **검수기가 일시적으로 없어서 유료 진입 0회로 끝난 J2는 환경이 복구되면 같은 행을 재개한다.** 내장 CLI 미실행 127 소진과 기존 `extractor_unavailable`·`producing_engine_unavailable` 종료에서 A27과 같은 전체 시도의 증명을 요구한다. 실제 진입 뒤 미실행 표식을 승인하면 그 진입만 원장에 무과금으로 확정한다. 후보가 없어 호출 경계에 도달하지 않은 경우에는 진입 없음으로 기록한다. 증명 없는 75·127은 이 대기나 대체 엔진 경로에 넣지 않고 아래 슬롯 제한으로 처리한다(E4). 확인된 사전 admission 75는 CLI 부재와 구별해 기존 자원 대기를 유지한다(B45). 기존 `auto_reverify` 행에서 claim을 해제하고 `verify_recheck` 영수증에 `engine_unavailable` 대기, 실패 환경과 무과금 종료 요약을 저장한다. 기존 `verification_environment`와 실행기 가용 여부를 같은 실행 문맥에서 관측한다. 127이 확인한 실행 불가 환경과 실행 가능한 환경은 구분한다. 대기 중 같은 환경이나 실행 불가 환경에서는 claim·wake 요청·재개 기록을 추가하지 않는다. 기존 `offeredEnvironment`는 sync wake 힌트의 중복을 막는다. verify worker가 claim 직전 자신의 실행 환경을 다시 관측하고, 제안과 일치하는 실행 가능한 미시도 환경에서만 같은 J2를 한 번 재개한다. 실행 문맥이 다르면 제안을 소진시키지 않고 claim 없이 놓아준다. 나중에 일치하는 실제 worker가 실행할 수 있다. 실제 worker에서 관측한 환경만 시도 집합에 기록하고 같은 J2의 실행 예약과 한 트랜잭션에서 확정한다. 이전 환경으로 돌아오는 경우도 막기 위해 시도 집합을 영수증에 보존한다. 현 reconcile·wake·backlog는 이 조건에 맞는 행만 실행할 작업으로 세며, 같은 세대·원문·검수 입력과 기존 claim 조건을 다시 확인한다. 이전 호스트 fingerprint가 달라졌거나 구 retention이 J1 행을 지운 것만으로는 이 재개를 중단하지 않는다. 시각·PID·다시 켠 pass 횟수는 환경 값에 들어가지 않는다. 환경 관측 해시는 재개 조건에만 쓰고 3번의 검수 입력 동등성 해시나 기존 paid-attempt 키를 바꾸지 않는다. 다시 127로 소진되면 시도한 환경 기록을 남겨 대기한다. 유료 진입이 한 번이라도 있었거나 가능성을 배제할 수 없으면 이 환경별 재개를 사용하지 않는다. [환경 식별](../../memvane/wiki/verify/wiki_verify_worker.py#L116) · [기존 환경 재개](../../memvane/wiki/pipeline/verify_queue.py#L45)

   **나머지 미정산 J2는 같은 종료 writer로 닫는다.** 유료 진입 0회를 증명할 수 없는 검수기 미실행 종료, invalid output, 전송·정산·dead-claim 소진, 검수 입력·소유 증명 상실, 교환 실패에서 게시를 보류할 수 있는 유료 통과 조건이 성립하지 않으면 J2를 `done/auto_reverify_stopped`로 닫고 같은 트랜잭션에서 영수증에 종료 사유를 남긴다. 환경 복구 대기·게시 보류·미정산 종료 모두 J1의 `verify_verdict`, 세대별 `verify_proof`와 streak를 유지한다. 일반 review의 halted 쓰기, `_finish_non_verdict`, `_persist_paid_verdict`, 미지원 discard abort의 kept proof, raw pass의 조기 슬롯 갱신은 이 J2 경로에서 호출하지 않는다. 감사에는 정산 전 J2의 raw verdict나 기존 복구 분기가 읽는 result를 내보내지 않는다. `auto_reverify_stopped`는 출시 retention의 판정 승격과 현재 reconcile의 판정 및 `unpaid_close` 분류에서 제외된다. 현재 reconcile은 동일 세대·proof의 영수증을 먼저 읽고, 구 reconcile은 J1의 기존 `inconclusive` proof에서 `reviewed`를 받는다. 둘 다 새 일반 review(J3)를 삽입하지 않는다. 일반 review의 기존 `requeue_exhausted` 재분류는 유지한다.
6. **저장된 raw 판정은 claim 소진 뒤 한 번 더 무과금으로 정산한다.** 카드 intent 복구가 먼저다. 현 구현에서 최초 게시 연결이 있는 J1이 raw `inconclusive`를 저장했거나 J2가 유효한 raw 판정을 저장했고, 해당 결과가 현재 입력과 일치하면, 네 번째 dead claim 뒤 기존 `_drop_exhausted_claims` 대신 동일 행을 마지막 정산 전용으로 재청구한다. 기존 `attempt_count`에 다섯 번째 claim을 기록하고 adapter 실행을 건너뛴다. J1 `inconclusive`는 2번의 예약 트랜잭션, J2는 4번의 정산을 사용한다. 다섯 번째 정산 전용 claim은 한 번만 허용한다. 중단되거나 `refresh_unresolved`·`card_unreadable`·`source_policy_incompatible`로 일반 `queued`를 반환해도 다시 claim 이력을 열지 않는다. 복구할 게시·교환이 없으면 사유를 영수증에 확정한다. 5번의 유효 `pass` 원문 복원 대기는 별도의 무과금 게시 재개로 유지한다. J1이 같은 세대에 묶인 raw `inconclusive`면 `done/kept`·그 판정의 proof·미정산 사유를 한 트랜잭션에 보존한다. 이 종료에서는 streak를 확정하거나 J2를 예약하지 않는다. J2는 5번의 게시 보류 조건이나 미정산 종료 조건을 적용한다. raw 판정이 없는 소진은 마지막 정산 전용 claim 대상에서 빠진다.
7. **같은 입력의 연속 실행을 차단한다.** J1→J2 키는 대상·게시 origin·proof·J1 ID다. 활성 J2는 저장된 같은 job/attempt 키와 기존 전송 backoff를 쓰며, 일시 I/O·intent 복구에 due가 없으면 유계 정산 일정(30/120/600초)을 적용한다. 원문 변경·삭제는 기존 refresh/retire가 처리한다. 게시 보류에서는 기존 J2의 저장된 통과만 재사용한다. 환경 복구 대기는 외부에서 실행 조건이 바뀐 경우에만 5번의 재개를 사용한다. 동일 입력에서는 관측·대기만 하고 새 wake나 검수를 만들지 않는다. 실제 종료한 예약은 원문이나 환경을 복원해도 다시 큐잉하지 않는다. 원장 쓰기 자체가 불가하면 결과를 보고하지 못하므로 owner의 I/O 복구 후 정산한다. 정상 기회에는 J1·J2 두 번의 판정이 있다. J2의 유효 판정이 정산되면 같은 세대의 환경 제안을 끝낸다. 호스트가 바뀌거나 J2가 새 streak의 count=1이 된 뒤에도 제안 이력과 종결 영수증은 남아 추가 자동 검수의 근거가 생기지 않는다. 실패 복구·새 세대까지 포함한 카드 전체의 유료 호출 상한은 두지 않는다.

### 전송 실패와 중단의 진입 제한

- **전용 verify 행의 실제 유료 진입을 기존 `paid_attempt`로 제한한다.** 상태가 `auto_reverify`인 일반 J2 및 소급 J1·J2가 대상이다. 같은 job·엔진·proof의 기존 JSON에 `segmentEntries`를 둔다. 기존 claim token과 원장 row를 비교해 호출 직전에 최대 두 진입을 한 슬롯씩 예약·커밋하고 쓰기 성공을 확인한다. 두 슬롯이 차면 세 번째 호출 직전에 `paid_attempt_stalled`로 기존 미정산 종결을 사용한다(E4). raw가 저장됐으면 이전과 같이 무과금 정산을 먼저 시도한다. 예약 후 호출 전 중단도 입증된 무과금 결과가 없으면 슬롯이 남는다. claim 반환·dead-claim 복구·시간 경과·호스트 변경은 이 값을 변경하지 않는다.
- **확인된 무과금 또는 별도 quota 결과는 현재 진입만 되돌린다.** provider 사전 gate·admit 거절은 슬롯을 쓰지 않는다. 아래 미실행 증명이 있는 `resource_deferred` 또는 127은 해당 claim의 예약 한 칸만 돌려준다. 앞선 미기록 진입은 유지한다. 증명 없는 75·127은 잠재 유료 응답 실패로 분류해 그 슬롯을 유지하고, 같은 구간에 슬롯이 하나 남았으면 한 번 더 시도한다. 미실행이 증명되지 않은 결과로 두 슬롯이 차면 다음 adapter 진입 없이 E4로 닫고 미실행을 확인할 수 없었다고 기록한다. 이 분류는 기존 75 대기·127 fallback·전송 구간 초기화·quota 표식 해석보다 먼저 적용한다. adapter에서 실제 수신한 quota 거절은 공급자 gate 결과와 같은 트랜잭션으로 이 진입을 quota probe로 확정하고 현재 슬롯만 반환한다. 이 probe는 별도 호출 수에 센다. 중단 뒤 복구에서 결과 분류가 불명하면 예약은 잠재 유료 진입으로 남긴다. 같은 claim의 중복 반환, 늦은 구 claim의 결과, 현재 job·proof와 맞지 않는 결과는 진입 카운터를 바꾸지 못한다.
- **새 구간은 기존 transport writer의 실패 기록으로만 연다.** 현재 claim의 실제 전송 실패를 `transport.count`에 한 번 반영하는 트랜잭션에서만 `segmentEntries`를 초기화한다. 네 번째 전송 실패는 같은 트랜잭션에서 terminal을 확정한다. 성공은 현재 `_verdict`를 확정한 뒤에만 기존 `complete_attempt`로 행을 정리한다. 결과 저장 전의 예외, 실패 기록의 rollback, 다른 작업 성공에 따른 자기 행 due 해제, 독립 quota·자원 gate의 해제는 이전 슬롯을 지우지 못한다. 취소된 옛 행의 결과를 다른 행의 proof로 옮기지 않는다.
- **한 행의 비용 증명은 다른 엔진·proof 키로 옮겨 초기화하지 않는다.** 일반 J2와 소급 J2는 이미 정해진 검수 입력을 쓴다. 소급 J1은 adapter가 실제로 진입하기 전에 영수증에 엔진·proof 키를 결속한다. 전체 진입이 0회 유료였다고 증명되는 CLI 부재만 기존 무과금 환경 복구를 따른다. 청구 가능 진입이나 직접 quota probe가 있으면 남은 진입은 같은 키로만 허용한다. 새 설정·원문 또는 청구 가능 진입 뒤 대체 엔진만 가용한 상태에서는 기존 불일치·미정산 처리를 쓰며 같은 행을 새 키로 재개하지 않는다(R28). 예약 전 중단, 소진, 증명 없는 실행 실패를 새 자동 행으로 승계하지 않는다.
- **혼재 시에는 전용 상태가 이 제한의 쓰기 경계다.** claim·release·전송 대기 중에도 그 상태를 유지한다. 일반 상태로 잠시 변환해서 구 worker에게 넘기지 않는다. 구 일반 writer는 카운터를 적용하지 않고 같은 키를 변경할 수 있으므로, 기존 일반 verify·compile 행에 적용된 상한으로 계산하지 않는다. 일반 행의 보정과 구 writer 배제는 별도 긴급 수정 범위다(C28–C29).

#### 무과금 미실행 증명

- **worker가 adapter의 spawn 전 실패를 관측한 경우.** 등록된 후보가 없어 호출 경계에 들어가지 않았거나 사전 gate에서 거절되면 예약 슬롯이 없다. 슬롯을 예약한 뒤에는 worker의 실행 계층이 자기 adapter child를 띄우기 전에 관측한 `ResourceDeferred` 또는 실제 spawn의 `FileNotFoundError`만 타입 있는 미실행 결과로 넘긴다. 예외의 단계가 불명하거나 child가 시작된 뒤면 이 결과를 만들지 않는다. 이 경우 adapter가 시작되지 않았으므로 child stdout이나 adapter 종류에 의존하지 않는다(B46).
- **adapter 프로세스가 시작된 경우.** 제품 planner가 현재 worker의 번들에서 선택한 내장 adapter이며, 실제로 실행한 argv가 같은 engine의 `builtin_adapter_argv(engine)`와 일치할 때만 그 프로세스의 표식을 읽는다. 설정의 엔진 이름·사용자 argv·payload의 `capabilityDeclared`만으로는 신원을 인정하지 않는다. 허용하는 stdout은 내장 adapter가 직접 생성한 단일 JSON `{"_notStarted":{"version":1,"reason":"cli_absent"}}` 또는 reason이 `admission`인 같은 형식이다. 현재 호출이 소유한 stdout 전체를 작은 크기 한도로 읽고 형식과 버전·원인·종료 코드 쌍(`cli_absent`/127, `admission`/75)을 모두 확인한다. stderr, 감사 로그, CLI·모델 stdout, custom adapter의 모방 표식, 예상과 다른 번들의 표식이나 단독 종료 코드는 받지 않는다.
- **표식은 내장 adapter 호출 전체에서 CLI spawn이 0회라야 발행한다.** Claude·Codex·Hermes가 공유하는 `lib.run_adapter`에서 CLI 탐색 실패, spawn 전 실행 파일 소실·변경, `provider/provider_popen`의 spawn 전 admission 거절을 타입으로 받는다. `provider_lease_invalid`도 spawn 전으로 확인되면 해당한다. CLI child가 한 번이라도 시작했거나 시작 여부가 불명이면 이후 effort fallback의 spawn 전 실패, child가 돌려준 75·127, child 출력에 같은 JSON이 들어 있는 경우에도 표식을 내지 않는다. 내장 adapter의 정상 판정 JSON은 기존 경로를 쓴다. [내장 조립](../../memvane/wiki/engines/extractors/lib.py#L642) · [spawn과 admission](../../memvane/wiki/engines/extractors/lib.py#L454) · [worker의 실행 전 예외](../../memvane/wiki/engines/execution.py#L79)
- **실행 분류는 현재 job·claim에 한 번만 결속한다.** 검증된 결과의 출처와 원인만 기존 paid-attempt 진입 결과에 기록한다. 슬롯 반환은 이 기록과 같은 비교 갱신으로 커밋한다. 최초 연결 일반 J1도 이 분류를 기존 무과금 증명의 입력으로 쓰고, 전체 진입의 무과금 결론은 기존 `verify_recheck` 영수증에 남긴다. 현재 worker는 구 adapter의 bare 75·127을 이 증명으로 승격하지 않는다. 새 전용 행의 claim 범위와 구 worker의 일반 큐 동작은 앞의 혼재 규칙을 따른다.

### J1 행 출처와 예약 자격

| 실제 review writer | 예약 자격 |
| --- | --- |
| `publish_first_card` 신규 생성·부활 | 게시된 `initialReviewJobId`와 맞는 행에만 자격이 있다(A01–A04, A11). 게시 전 orphan 행에는 없다(B01–B02). |
| reconcile `queue` | 최초 증명이 없는 일반 스캔과 검수 비활성 생성 후 활성화를 구분한다. 정확한 `unreviewed_disabled` 증명으로 처음 삽입하는 행의 ID를 연결하며, 일반 스캔의 이력 부재만으로는 연결하지 않는다(A13, A23). |
| reconcile `queue_current_history_missing` | 과거 유료 판정 유무를 증명할 수 없다. 기존 이력 복구의 판정에 J2를 연결하지 않는다(A24). |
| `resume_pass_publish` | 기존 일반 행의 저장된 통과를 게시한다. J2의 저장 통과도 동일한 게시 조건을 사용하며 기존 J2만 재개한다(A25, B26, B31). |
| 출시 1.x import·직접 수동 reverify | 이관 행에는 현 게시의 최초 증명이 없다. 기존 카드의 확정 `inconclusive`는 아래 소급 대상 판정으로 넘긴다(C09–C11). 이미 승인된 직접 수동 writer가 `unreviewed_disabled` 세대의 첫 행을 넣을 때는 같은 최초 연결 규칙을 적용한다(A26). 그 증명이 없는 수동 행은 기존 검수만 한다. |
| `requeue_exhausted` + 환경 변경의 일반 review | 최초 ID가 연결된 일반 행의 무과금 영수증과 환경 변경이 증명될 때만 기존 reconcile 새 행으로 연결을 넘긴다(A27–A28, A30). 무과금 127로 대기 중인 J2는 새 일반 행 없이 같은 J2를 재개한다(B24, B34–B35). |
| compile `kind: replace` | 후보 blob의 교체 검수 경로다. J2는 없다(A10). |

### 최소 영속 데이터와 혼용

- 제안은 **SQLite 컬럼·설정 키·wake kind·검수 payload의 `kind` 추가 없이**, 기존 `review`에 J2 연결 메타데이터와 **전용 `verify_jobs.state` 한 값**(예시 `auto_reverify`)을 쓴다. 게시 세대에는 `initialReviewJobId` 하나를 더 두고 J1에는 원시 판정과 환경·입력 증명을 함께 둔다. J2는 대기·claim·backoff 동안 전용 상태를 유지하고 claim PID/token을 써서 구 worker의 `queued` claim·`claimed` dead-claim 복구 대상에 들어가지 않는다. 기존 정산 CAS는 `state+token`을 검사하는 경로를 확장하고, 판정의 정산은 기존 `done/verified`·`done/discarded`·`done/kept`로 닫고, 미정산 종료는 `done/auto_reverify_stopped`로 닫는다. 필터 없는 원장 소비자와 구 `_NEWER`(모든 상태)도 호환 시험에 넣는다. 구가 새 상태를 소비하지 않는 것과, 그 행이 구 버전의 supersession·요약에 보이는 것은 서로 다른 문제다.
- 기존 `suppressions`에 **대상별 새 kind 하나**(예시 `verify_recheck`)로 활성·종결 영수증을 둔다. 기존 `verify_verdict` 슬롯이나 `verify_proof`의 해석은 그대로다. 예약 tx는 영수증과 J2를 함께 쓰며, 정산 시에는 `jobId` 및 원래 세대에 대한 CAS로 종결한다. 영수증은 J1/J2 ID·게시 origin·revision 증명·상태/중단 사유를 담는다. `publish_held`와 검수기 환경 복구 대기도 이 영수증을 사용하며, 해당 J2는 claim을 해제한 채 기존 전용 상태로 보존한다. 원문 갱신·원문 삭제 및 refresh 정산을 제어하는 reader는 게시 보류 행을 차단 대상으로 세지 않는다. 현재 retention은 보류가 유효한 동안 J2 raw와 현재 게시 세대 증명을 보존한다. 최초 게시에는 연결됐지만 일부 자격을 충족하지 못한 유효 `inconclusive`와 J1의 마지막 정산 실패도 같은 영수증에 J2 ID 없이 종료 이유를 남긴다. 현재 retention은 예약이 실행 중이거나 환경 복구·게시를 기다리는 동안 J1을 보호한다. 동일 세대 종결 기록은 보존하고, 새 실제 세대 또는 확인된 영구 삭제 후에만 옛 기록을 치운다. 구 retention이 이미 판정한 J1을 지우면 영수증과 현재 게시 이미지로 같은 J2의 실행 자격을 확인한다. 이 영수증을 삭제된 J1 행의 대용으로 쓰지 않으므로 부정의 폐기 연속성은 성립하지 않는다(B21, B39–B40). 판정하기 전에 0회 유료로 닫힌 최초 행의 승계는 A30의 영수증을 사용한다. `verify_jobs`에 J2가 있으므로 기존 paid-attempt의 job 연결과 일시 오류 내역을 재사용한다.
- **무과금 영수증은 나이로 정리하지 않는다.** 초기 행 종료와 같은 tx에 쓴 `verify_recheck`를 동일 게시 세대에서 유지하고, 교체된 세대 또는 영구 삭제가 증명될 때 기존 CAS 정리로 수거한다. 로컬의 SQLite 출시 태그 전체를 대조했다. `v1.1.4…v1.1.15`(두 rev 포함)는 `maintain`에서 `source_gone`이 고른 행만 삭제하며 알 수 없는 kind에는 False를 반환한다(`v1.1.4:memvane/wiki/pipeline/retention.py:170,203`, `v1.1.15:memvane/wiki/pipeline/retention.py:300,330`). `v1.1.16`도 `source_gone`은 False를 반환하고 `_obsolete_progress`는 `paid_attempt`·`verify_proof`·`supersession_proof`만 분기한다. 부재 정리와 영구 삭제 정산의 kind 조회에도 `verify_recheck`는 없다. 따라서 30일이 지나 `prune_terminal`과 `_obsolete_progress`가 최초 행과 paid-attempt를 지워도 이 영수증은 남는다. JSONL 출시 계열은 이 SQLite kind를 소비하지 않는다. [터미널 정리](../../memvane/wiki/pipeline/retention.py#L164) · [부재 정리](../../memvane/wiki/pipeline/retention.py#L277) · [영구 삭제 정산](../../memvane/wiki/pipeline/retention.py#L373) · [진척 정리](../../memvane/wiki/pipeline/retention.py#L500)
- 구 worker가 새 상태를 직접 청구할 수 없더라도, 옛 수동 reverify나 source→compile은 별개 행/이미지를 쓸 수 있다. 예약 직전과 claim/정산 시점에 열린 행·최신 live 이미지·후속 verify 이력을 검사한다. 현재 수동 action은 활성 J2를 다른 열린 행처럼 거절한다. 출시 worker의 더 새 유료 검수·유효 판정이나 다른 게시 이미지가 우선하면 J2를 명시 종결한다. 잠금 순서는 기존 run → mutation/card 잠금 → 원장 tx를 따른다. 구 워커 중 현재와 같은 저장소 writer를 병행할 때 어떤 경로가 잠금을 공유하는지 태그 fixture에서 검증한다.
- 새 J2는 기존 `publish_txns`/`discard_intent` 이미지를 사용한다. 구 read/write 복구가 정상 publish 또는 discard 교환을 마무리할 수 있다. 가령 `v1.1.16`의 discard stage 3 복구는 `queued/claimed/deferred`만 종결하므로, 구가 디스크·`card_image`·판정만 확정하고 전용 J2 행을 남기는 상태를 허용한다. 신 worker는 동일 intent의 커밋과 일치하는 카드·원장 이미지·J2 연결을 재검증해 영수증/행만 0회로 닫는다. 새 J2의 raw pass만 남고 txn이 아직 없으면 구 reconcile은 J1 proof를 읽고 건너뛰며, 신 worker가 저장된 raw로 게시를 재개한다. 원문 복원이 필요한 게시 보류도 같은 방식이다. 시작된 publish txn은 기존 구 복구가 마칠 수 있다. 구 worker가 폐기 상태를 지원하지 않는 조합에서는 기존 호스트 capability로 폐기 교환을 제한한다. 현 worker의 같은 J2 검수와 정상 통과 게시는 기존 route·쓰기 자격을 따른다. 호스트 marker에 의한 설치 호환성과 실제로 행을 claim하는 구 프로세스의 차단은 각각 검증한다. [claim](../../memvane/wiki/pipeline/verify_queue.py#L86) · [구와 동일한 stage 3 조건](../../memvane/wiki/pipeline/discard_exchange.py#L240) · [호스트 관측](../../memvane/route/host_bundles.py#L519)
- 프로세스 간 같은 파일 판정에서 `st_dev`는 쓰지 않는다. canonical 경로·inode·바이트 SHA와 기록된 source proof가 같다. 프로세스 안에서 안전한 fd/경로를 읽고 비교할 때에는 기존 장치 경계를 지킨다. 같은 SHA의 dedup keeper·ABA·재생성에서는 게시 origin 또는 실제 교체 이력으로 구분한다. `publish_txns`의 미정산 이미지가 있으면 publish/discard 복구가 먼저 실행되며 그 이미지를 새로운 generated 입력으로 다시 청구하지 않는다.

### 기존 inconclusive 카드의 소급 검수

1. **대상은 rollout 시점의 현재 입력으로 고정한다.** main owner가 기존 1.x 이관과 미정산 게시 복구를 먼저 마친다. 현재 디스크에서 기계 작성 `generated`이고, 현재 원문 revision이 모두 fresh하며 검수 정책상 허용되는 카드만 본다. 같은 카드 SHA·revision digest에 결속된 가장 최근의 실제 `inconclusive` 판정과 현재 게시 origin 또는 정확히 이관된 `v1-manifest:` 세대가 필요하다. 단순 표시·시각·경로·`legacy_history_unverified`는 판정 증거가 아니다. 최신 판정이 이미 바뀌었거나 활성 검수·미정산 교환·소유/경로 불명·검색 제외가 있으면 이번 계획에서 제외를 확정한다. 계획 시점에 활성 검수가 있던 카드도 일반 경로로 계속 처리하며, 그 판정이 나중에 `inconclusive`여도 같은 소급 계획에서는 재평가하거나 등록하지 않는다(R19). 구 카드의 exact proof는 `v1_verdicts`/판정 복구를 재사용한다. 논리상 세대와 이미지가 맞아도 최신 폐기 writer의 신뢰 가능한 소유 이미지와 게시 증명이 없으면 일반 검수·통과 게시는 가능하지만 기존 폐기 gate는 적용된다.
2. **선정 결과와 예상 호출을 작업 전에 공개한다.** 프로젝트별 1회 inventory를 기존 SQLite `pipeline_meta`의 계획 표지와 대상별 `verify_recheck` 영수증에 함께 확정한다. cutoff 전에 확정된 기존 판정을 모은 목록이며, 이후 일반 검수가 기록한 `inconclusive`를 새 소급 후보로 추가하지 않는다. 스캔과 원장 예약 사이에 세대·판정·열린 작업이 변한 대상은 커밋에서 제외한다. 계획에 적격 N, 사유별 확정 제외 건수, 적격 중 실행 대기 건수·사유, 새 판정·기존 판정 구분을 넣는다. 로그와 대시보드에 **정상 판정 최대 카드당 2회·총 2N회**와 **같은 입력에서 전송 실패·중단 재시도 포함 최대 카드당 16회·총 16N회**를 함께 표시한다. 각각 판정 없이 건너뛴 대상은 실제 호출이 더 적다. 직접 공급자 제한 probe의 별도 건수와 청구 불확실성도 수치 옆에 표시한다. 사전 자원 거절·실행기 미실행은 이전 재시도 수를 되돌리지 않는다(아래 호출 계산). 같은 목록에서 구 호스트 때문에 실행 대기 중인 대상은 N에 포함한다. 같은 계획 ID의 로그 기록을 확인하고 대시보드 원장 요약에서 그 수치를 읽을 수 있게 커밋한 뒤에만 최초 검수를 claim한다. 이 결정이 실행 승인을 갈음한다. 중단 뒤에는 계획 ID와 원장 값으로 공개 여부를 복구하며 후보를 다시 늘리지 않는다.
3. **한 대상의 진입과 단계 변경은 원장에서 비교 후 갱신한다.** 현재 카드 경로·게시 origin·revision proof·고정 계획 ID로 대상 영수증을 묶는다. 첫 claim 전 재검증을 통과하면 J1에 해당하는 새 첫 행 하나와 영수증의 연결을 한 tx에 쓴다. 새 첫 행과 J2 모두 기존 `auto_reverify` 상태를 쓰고 영수증에서 소급 여부와 단계만 구별한다. 기존 `initialReviewJobId`는 유지한다. 소급 J1의 부정 정산에서는 기존 streak가 같은 proof·호스트와 일치해도 연속성 조회에서 제외한다. 기존 kept writer로 소급 J1 기준 count=1을 폐기 호스트·세대 증명이 허용할 때 기록하고 첫 종결·J2 예약과 함께 커밋한다. 폐기 연속성은 소급 J2에서 같은 영수증의 새 J1을 기준으로 조회한다(C27). 보류·완료 영수증은 일반 reconcile보다 먼저 확인하며, 원문·이미지 교체로 끝난 대상이나 사용한 대상의 기록을 보존한다. 고정 계획의 같은 멤버를 다시 추가하거나 새 최초 작업으로 돌리지 않는다. 동일 카드에서 다른 신규 세대는 일반 검수 경로의 대상이다.
4. **현 환경에서 새 판정을 정산한다.** 소급 첫 `pass`는 1회에서 V로 끝난다. 첫 `fail` 또는 `inconclusive`는 현재 엔진·모델·입력 환경을 기록하고 같은 범위의 J2 한 행을 예약한다. 두 번째 통과는 V, 연속 두 부정은 기존 폐기 조건을 모두 만족할 때 D, 미충족이면 기존 kept로 G다. 모델 ID를 확인할 수 없으면 새 첫 `inconclusive`에서 J2를 건너뛰고 카드 상세에 이유를 표시한다. 모델 증명을 요구하는 소급의 첫 `fail`도 같은 폐기 안전 조건 때문에 J2를 실행하지 않는다. 정상 호출과 전송 실패·중단 재시도 수는 아래 계산을 따른다. 기존 paid-attempt·backoff와 유효 raw 판정의 무과금 재개를 새 J1·J2 각각에 적용한다.
5. **재개와 혼용은 신규 예약을 늘리지 않는다.** 원시 결과·영수증·게시 intent의 중단 경계에서는 기존 무과금 복구와 동일한 J1/J2 ID를 사용한다. 소급 J1의 저장된 통과도 5번의 무과금 게시 재개 규칙을 따른다. 유료 진입 0으로 확인된 CLI 불가에만 기존 환경 대기와 실제 실행 환경별 한 번의 재개를 적용한다. 구 worker는 두 행의 전용 상태와 영수증을 처리하지 않는다. 기존 판정 proof를 정산 전까지 유지한다. 초기 SQLite처럼 proof를 읽지 않는 구 버전의 일반 reload나 수동 작업은 기존 호환 경로이므로, 더 새 실제 작업이 있으면 현재 예약 전에 보류하고 그 결과나 이미지 교체가 확인되면 옛 소급 항목을 닫는다. 구 JSONL pending·이관이 미완료면 계획/실행을 앞서지 않게 한다. 기존 판정 proof를 읽지 않는 출시 writer를 병행할 수 있는 호스트의 중복 위험을 배제할 수 없으면, 계획과 카드 상세에 `실행 대기 · 구 검수 호스트` 및 확인된 호스트·버전을 표시하고 소급 paid claim을 막는다(E5). 사용자가 해당 호스트를 proof를 읽는 지원 버전으로 업그레이드한 뒤 정상 owner pass에서 호환성과 열린 작업을 다시 확인한다. 기존 소급 계획의 멤버와 영수증으로 재개하며 재선정·새 승인은 없다. 업그레이드 전 동일 호스트 관측에서 claim·wake·호출은 모두 0이다(R20). 원문을 바꾸거나 삭제하면 오래된 이미지에 새 요청을 내지 않는다. 이미 저장된 통과는 동일 세대·동일 원문으로 복원될 때에만 기존 무과금 게시를 재개한다. 구·현 retention, 호스트/환경 전환, owner 재시작에도 고정 목록 또는 완료 기록이 과금을 다시 여는 입력이 되지 않는다.

#### 소급 계획의 호출 계산

- **정상은 카드당 1–2회다.** 첫 통과면 J1 한 번, 첫 부정 뒤 두 번째 판정이 가능하면 J1과 J2 각 한 번이다. 실행 전 취소나 증명 실패는 더 적을 수 있다. 계획의 정상 최대는 `2N`이다.
- **전송 실패·중단의 합산 최대는 같은 행당 8회, 카드당 16회다.** 같은 job·엔진·proof에 대해 기록이 끝난 전송 실패 세 번은 30·120·600초 뒤에 재시도한다. 네 번째 시도 구간에서는 판정을 저장하거나 네 번째 전송 실패로 종결한다. 각 구간은 잠재 유료 진입 슬롯 두 개만 쓴다. 두 중단 사이에 확인된 무과금이나 quota 결과가 들어와도 닫는 슬롯은 그 결과를 낸 진입 하나뿐이다. 이 때문에 전송 실패나 유효 판정 기록 없이 미정산 진입을 두 번 하면 다음 잠재 유료 진입이 차단된다. 전송 실패를 커밋하면 다음 구간에서 두 슬롯을 다시 쓸 수 있지만 `transport.count`는 누적된다. 따라서 구간 4개 × 최대 2회 = 행당 8회다. 예외 뒤 `finally`가 claim을 반환하면 dead-claim 소진 전에 이 수에 도달할 수 있다. raw 없이 강제 종료한 claim은 기존 dead-claim 기준에서 더 일찍 멈춘다. raw를 저장한 후의 정산 전용 claim은 모두 0회다. J1이 마지막 구간에 유효 부정을 저장하고 J2도 8회를 쓰는 조합이 실제 최대 `16N`을 달성한다. 무과금 결과를 끼우거나 원장을 재개해도 같은 최대가 유지된다(R22–R24, R26–R29). [전송 실패와 중단 기록](../../memvane/wiki/pipeline/decisions.py#L480) · [adapter 진입](../../memvane/wiki/engines/execution.py#L353) · [죽은 claim 소진](../../memvane/wiki/pipeline/queues.py#L198) · [예외 뒤 claim 반환](../../memvane/wiki/verify/wiki_verify_worker.py#L1278)
- **비용 표시는 실제 청구액이나 카드 수명 전체의 호출 한도가 아니다.** 두 최대치의 단위는 청구 가능 adapter 진입이다. 타임아웃·기록 전 중단은 실제 청구 여부를 모르므로 각각 1회로 센다. 사전 gate, 확인된 자원 거절·실행기 미실행 127, 저장 판정 정산은 0회다. `16N`은 전송/중단 경로의 최대다. 공급자 gate가 허용하고 실제 adapter 호출이 제한 응답으로 확인된 진입은 별도 probe로 가산한다. 변경 없는 quota 응답에는 기존 제한의 첫 관측과 timed probe를 합쳐 6회째에 due가 소진된다(R25). 새 reset·auth 등 기존 gate가 받는 별도 증거에서만 새 probe 기회가 생긴다. 이런 결과가 기존 미정산 진입을 되돌리거나 전송 구간을 다시 열지는 않는다(R27). 새 공급자 증거에 대한 정책, 0회 유료 환경 복구 및 일반 신규 세대의 기존 검수를 유지한다. 종료 행·완료 영수증은 같은 계획이나 환경 변경으로 다시 열지 않는다. [공급자 probe 간격](../../memvane/wiki/pipeline/decisions.py#L199) · [공급자 입장 심사](../../memvane/wiki/pipeline/decisions.py#L418)

## 상태 조합표

각 칸은 별도 fixture다. E1–E5는 아래 live 합격 예외다. `G/V/D/Ø`는 대상의 `generated/verified/discarded/부재`다. `J2=1`은 J2의 실제 행 ID가 하나, `J2=0`은 자동 재검수 행이 없음을 뜻한다. “닫힘”은 열린 J2=0이며, 사용자 관측에는 이유가 남는다. 표의 호출 수는 **fixture 시작부터** 센 검수 adapter 진입 수다. 전송 timeout처럼 실제 청구 여부를 관찰할 수 없는 호출은 잠재 유료 1회로 세고, 증명된 spawn 전 127·admission 거절·backoff 대기는 0이다. 증명 없는 75·127은 잠재 유료로 센다. baseline J1 1회를 더하는 표기와 출시 writer의 호출을 명시한다. 추출·dedup 판정은 검수 호출과 별도 카운터다.

### 입력과 카드 세대

| 칸 | writer와 상태 조합 | 기대 행·종료 상태 | 유료 검수 호출 |
| --- | --- | --- | --- |
| A01 | 현재 `created`, 완전한 원문에서 근거 부족 `inconclusive → pass` | J1 뒤 G·J2=1, 다음 pass에서 V·J2 닫힘, 통과 게시 1회 | 2 |
| A02 | 현재 `created`, `inconclusive → fail`, 같은 세대·환경 | J2=1, D·`done/discarded`, 활성 파일 1개 | 2 |
| A03 | 현재 `created`, `inconclusive → inconclusive`, 같은 세대·환경 | J2=1, D·`done/discarded`, 세 번째 행 0 | 2 |
| A04 | compile/worker가 실제 잘린 원문을 전달, 유효 `inconclusive`, 다음 답도 `inconclusive` | A03과 동일, 저장된 두 입력의 절단 및 범위 일치(U2) | 2 |
| A05 | 첫 응답 형식 오류 또는 근거 없는 `pass`, 한 engine | 유효 J1 판정 0·J2=0, 기존 비판정 정산·G | 1 |
| A06 | 첫 engine의 내장 CLI 미실행 127이 확인되고 대체 engine 없음 | 유효 J1 판정 0·J2=0·G, 같은 불가 상태를 재평가한 review는 기존 `dropped/requeue_exhausted` | 0 |
| A07 | 첫 행 전송 실패 1회 뒤 due에 같은 행 `inconclusive`, J2 `pass` | backoff 중 J2=0, J1 종결 뒤 J2=1, V | 3 |
| A08 | 정상 최초 `pass` | V, J2=0 | 1 |
| A09 | 정상 최초 `fail` | G·기존 streak 1, J2=0 | 1 |
| A10 | `updated`가 살아 있는 verified 카드에 `kind: replace` pending blob을 쓰고 `inconclusive` | V 원본·교체 행 1 `done/kept`·blob 없음·J2=0 | 1 |
| A11 | 새 원문으로 D를 실제 생성 writer가 G로 부활해 새 `publish:… updated`, `inconclusive → pass` | 새 세대에 J2=1·V, 이전 D 판정과 결합 0 | 부활부터 2 |
| A12 | J1 뒤 자동 verify를 끄거나 선택 route/skipPaths에서 제외 | G, J2 미정산 종료·재예약 0(E2) | 1 |
| A13 | 생성 당시 verify off, 활성화 후 정확한 `unreviewed_disabled` 증거로 reconcile `queue`가 최초 `inconclusive` | enable 전 검수 0행, enable 뒤 첫 행 ID 연결·J2=1, J2 `pass`로 V | 2 |
| A14 | J1 뒤 dedup loser를 보관·삭제 | J2 닫힘, 대상 Ø·keeper 유지, loser 결과 전이 0 | 대상 1 |
| A15 | J1 뒤 dedup이 keeper 이미지/인용을 변경, 같은 target | 옛 J2 닫힘, 새 증명은 정규 초기 검수만. 새 scan에서 적격이고 `pass`를 내면 V 1 | 옛 1 + 새 1 |
| A16 | J1 뒤 모든 인용 원문이 실제로 삭제됨 | J2 닫힘·기존 retire 보관 1·Ø, 원문 부재가 부정 판정으로 집계되는 건수 0 | 1 |
| A17 | J1 뒤 원문 변경, refresh의 실제 `replace`가 `pass` | 옛 J2 닫힘·새 replace 1·V | 옛 1 + 새 1 |
| A18 | J1 뒤 원문 변경, supersession `held_truncated` 또는 `held_ratio`, 대상 후보 미반환 | 옛 J2 닫힘, 기존 G·supersession 종결, 해당 대상의 새 verify 행 0(E3) | 대상 1 |
| A19 | J2 유료 호출 전 A→B가 관측된 뒤 A로 복원, 동일 live 세대 | 판정이 없는 옛 J2 종결 기록 유지·G(E3). 저장 `pass`가 있는 복원은 B31. refresh가 새로 게시한 세대에서만 초기 검수 | 옛 1 |
| A20 | 같은 초/같은 바이트/같은 revision의 두 실제 publish(삭제 후 재생성), 서로 다른 origin | 구 J2 종결, 새 J1/J2 각 1. 새 J1 `inconclusive`, J2 `pass`에서 V | 이전 J1을 포함해 3 |
| A21 | 재부팅 후 `st_dev`만 달라지고 inode·SHA·scope·호스트 proof 일치 | 기존 J2=1 재개, 둘째 `fail`로 D | 2 |
| A22 | J1와 후보는 같은 카드지만 inode 또는 revision proof 불일치 | J2 닫힘, 새 디스크 이미지 보존, 구 증명으로 게시/폐기 0. 최종 이미지가 G면 E3 | 1 |
| A23 | dedup keeper G를 새 바이트로 게시한 뒤 reconcile 일반 `queue`가 `inconclusive` | 새 일반 review 1행·J2=0·G(E1). 기존 publish origin이나 같은 path로 최초 review를 추정하지 않음 | 새 이미지의 검수 1 |
| A24 | 현 publish로 정확한 generation을 쓰고, 구 SQLite writer가 `inconclusive` 및 terminal·감사 삭제를 실제 실행. 현 `queue_current_history_missing`도 `inconclusive` | 복구 review 1행, `initialReviewJobId` 불일치로 J2=0·G(E1) | 구 1 + 현 1 |
| A25 | 현재 일반 review에 raw `pass`를 남긴 뒤 원문이 변했다가 복원되어 `resume_pass_publish` | 저장 pass로 V 1·J2=0, 재개 행의 adapter 진입 0 | 최초 1 |
| A26 | 정확한 `unreviewed_disabled` 증명이 있는 생성 세대에서 enable 후 reconcile보다 승인된 직접 수동 writer가 먼저 행을 넣고 `inconclusive` | 같은 최초 ID 연결, 수동 J1 1·자동 J2 1, J2 `pass`로 V. reconcile의 중복 일반 행 0 | 2 |
| A27 | 최초 연결 일반 review에서 실제 내장 adapter가 CLI를 찾지 못해 검증된 spawn 전 127을 두 번 반환. CLI 복구 뒤 reconcile 새 행이 `inconclusive` | 두 결과가 각각 미실행으로 커밋되고 청구 가능 진입 0, 최초 종료와 무과금 영수증 1개가 함께 확정. 최초 ID 승계 1·J2=1, J2 `pass`로 V | 내장 127 0 + 첫 판정 1 + J2 1 |
| A28 | 최초 연결 review가 timeout으로 청구 가능 진입을 남긴 뒤 확인된 내장 미실행 127 두 번. 계획 확정 이후 같은 환경 복구 writer의 새 일반 행이 `inconclusive` | timeout 뒤 원격 판정 도달 여부가 불명이라 최초 연결을 넘기지 않음. 일반 행 1·J2=0·G(E1). 이유는 미확정 이력이며 호출 수 자체가 자격을 막는 조건은 아님 | 잠재 유료 timeout 1 + 일반 판정 1 |
| A29 | `unreviewed_disabled` 세대를 구 writer가 먼저 검수해 `inconclusive`. 그 판정은 소급 목록을 고정한 뒤에 생김 | 최초 생성 표식이 있어도 정산된 구 판정이 우선. 현 일반 삽입 0·J2=0·G(E1) | 구 1 + 현 0 |
| A30 | A27의 무과금 최초 행 종료 뒤 31일 이상 지나 현 또는 `v1.1.16` retention이 실제 terminal 행과 paid-attempt를 제거한 다음 CLI 복구 | 원래 행·attempt 각 0, 무과금 영수증 1이 세대에 남아 최초 ID 승계 1회·J2=1, J2 `pass`로 V. 복구 후 반복 pass에서도 추가 승계 0 | 127은 0 + 첫 판정 1 + J2 1 |

### 쓰기 중단과 재개

| 칸 | 중단 주입 지점 또는 조건 | 기대 행·종료 상태 | 유료 검수 호출 |
| --- | --- | --- | --- |
| B01 | 첫 카드 review 큐 커밋 후 publish intent 전 | orphan J1은 기존 `card_missing`·0회, 실제 생성 재시도 뒤 새 J1/J2 각 1, `pass`로 V | 2 |
| B02 | 생성 temp/intent 후 rename 전 또는 rename 후 이미지·generation commit 전 | 준비/교환 경계별 복구로 미정산 이미지를 정산하거나 버리고 재생성. 최종 실제 G 한 세대의 J1/J2만 호출, `pass`로 V | 2 |
| B03 | J1 raw `_verdict` 커밋 뒤 streak/종결/J2 트랜잭션 전 또는 트랜잭션 rollback | J1을 재심사하지 않고 정산 재개, J2=1, `pass`로 V | 2 |
| B04 | J1 종결·증명·J2·영수증 커밋 직후 wake 전에 종료 | 다음 owner pass에서 동일 J2=1, `pass`로 V. 재예약 0 | 2 |
| B05 | J2 claim 뒤 paid-attempt entry 전 종료 | 같은 J2→재claim, 다른 J2 0, `pass`로 V | 2 |
| B06 | J2 entry 커밋 후 첫 호출 직전에 종료 | 최초 진입 0, 재개 1회 호출·`pass`, V. 같은 ID 유지 | 2 |
| B07 | J2 답 도착 후 원시 `_verdict` 쓰기 전 1회 종료 | 첫 호출을 판정에 합치지 않고 같은 전송 구간의 interrupted attempt로 검수 1회 재시도, 재개 답 `pass`로 V | 3 |
| B08 | B07 위치에서 연속 두 번 종료 | 같은 구간의 슬롯 2개를 써 다음 entry에 fence가 닫음, J2 1개 `done/auto_reverify_stopped`·G, 추가 예약 0(E4) | 3 |
| B09 | J2 raw `pass` 쓰기 뒤 publish intent 전 또는 명시적 publish 실패 | `_verdict` 재사용, 즉시/유계 backoff 뒤 기존 게시 성공 시 V, 두 번째 adapter 호출 0 | 2 |
| B10 | J2 `pass` temp/intent → 교환 → publish 정산 → verify 행/영수증 정산 사이 각 중단 | 단계별 복구로 V·게시 1회·J2 닫힘, 두 번째 stamp나 재검수 0 | 2 |
| B11 | J2 raw 부정 판정 후 discard temp 또는 prepared 직전 | raw 재사용, discard 예약/교환 1건·D·J2 닫힘 | 2 |
| B12 | discard prepared 뒤 교환 전, 교환 뒤 stage 3 전, stage 3 뒤 temp cleanup 전 각각 종료 | recovery가 각 단계에 맞게 재개/정리, 충돌 없는 fixture의 최종 D 1·열린 intent/J2 0 | 2 |
| B13 | J2 유료 부정 뒤 원문이 바뀌었다가 복원되거나, 유료 결과 뒤 publish/discard CAS에서 카드 이미지가 달라진 것이 확인됨 | 이전 결과로 최종 상태를 쓰는 횟수 0, 원래 J2는 닫힘, 신 이미지/refresh는 기존 writer가 소유(G면 E3). 원문 복원만으로 부정은 폐기로 전환되지 않음 | 옛 2 |
| B14 | J2 호출 전 source·Git·디스크 I/O 불명 또는 게시 미확정이 여러 pass 유지 | 고정 이유로 유계 due 재시도 후 J2 미정산 종료·G(E3). fixture는 원장을 쓸 수 있고 최종 열린 J2=0 | 1 |
| B15 | J2 전송 실패 1회 및 due 전 반복 pass, 첫 due 뒤 `pass` | 30초 전 추가 0, 같은 J2·attempt 키로 1회 재개·V | 3 |
| B16 | J2 동일 입력·engine이 4회 연속 전송 실패 | 30/120/600초 뒤 같은 키로 재개. 중단이 없는 J2 네 번째 실패 뒤 미정산 종료·G(E4), 이후 신규 행/호출 0 | 5 |
| B17 | 다른 행에서 먼저 생긴 일시 quota/provider gate가 J2를 호출 전에 막고, due 뒤 인증/한도 회복과 `pass` | gate 중 J2 실행 0, due/회복 뒤 J2 하나가 V | 이 카드 2 |
| B18 | 같은 세대·검수 입력에서 인증 거부나 영구 provider gate가 유료 진입을 막음 | J2 미정산 종료·G(E4), 재예약 0. 전체 미실행 증명이 있는 127·`extractor_unavailable`·`producing_engine_unavailable`은 B24 계열 환경 대기 | 1 |
| B19 | retention이 J2 앞에서 audit/옛 publish txns를 정리하고 현재 J1 pin 유지 | 같은 J2`fail`에서 D·종결, audit 없어도 원장 증명 일치 | 2 |
| B20 | J2가 V/D에 종결된 뒤 터미널 행 및 audit 정리, 현재 영수증 생존 | 열린 J2=0·V/D 유지·동일 세대 추가 판정 0 | 2 |
| B21 | 구 retention이 J2 실행 전 J1 행을 제거. 카드 이미지·세대·검수 입력과 예약 영수증 유지 | 같은 J2 실행. `pass`는 V, 부정은 D 0·`done/kept`·G(E3), 현재 호스트를 증명한 fixture에서는 J2 기준 count=1. J1 행 복원·J3 삽입 0 | 각 결과 2 |
| B22 | discard 교환 후 live D, displaced temp가 다른 바이트라 rollback과 확정 모두 증명 실패 | 기존 복구가 안전 실패를 기록. 디스크 D·보존 temp 1개, D 확정 receipt 0, J2 미정산 종료·재예약 0(E3, 디스크 D도 성공 집계에서 제외) | 2 |
| B23 | J2가 확인된 내장 미실행 127을 한 번 반환한 뒤, 다음 pass 전에 동일 입력의 CLI 복구와 `pass` | 첫 pass에 유지하며 J1 proof 불변. 같은 J2가 V·종결, 일반 J3=0 | 2 |
| B24 | 실제 내장 adapter가 CLI 탐색 실패로 spawn 전 127 표식을 두 pass 연속 반환. 같은 세대·검수 입력에서 CLI 복구 | 회차마다 검증된 미실행 결과를 커밋해 `segmentEntries=0`. G·환경 복구 대기·E4 0, 새 환경 제안 1회·같은 J2로 `pass` 게시 1회·V. J3·J2 추가 행 0. 호스트 변경·J1 정리 경로는 B37–B40 | J1 1 + 내장 127 0 + J2 1 |
| B25 | J2가 `invalid_verdict` 또는 `invalid_extractor_json`으로 소진 | J2 미정산 종료·G(E4). 두 proof에서 J1의 판정과 streak 유지, reconcile 삽입 0 | 2 |
| B26 | J2 raw `pass` 뒤 `source_unknown` 정산 재시도 소진. 이미지·세대는 같고 같은 원문의 읽기가 나중에 회복 | G에서 게시 보류, J1 proof·streak 유지. 불명 pass에서는 실행 0, 읽기 회복 뒤 같은 J2로 V 1·J3 0 | 2 |
| B27 | J1 raw `inconclusive` 저장 후 네 dead claims. 다섯 번째 정산 전용 claim에서 성공하고 J2는 `pass` | J1의 동일 행이 `done/kept`와 J2 1개를 커밋. J1 재호출 0·V | 2 |
| B28 | J2 raw `fail` 저장 후 네 dead claims. 다섯 번째 정산 전용 claim에서 성공 | 동일 J2·추가 호출 0, 기존 J1 streak로 D 확정 1 | 2 |
| B29 | J1 raw `inconclusive` 저장 후 마지막 정산 전용 claim까지 중단. 복구할 intent 없음 | G(E4), raw J1을 근거로 관측 가능한 종결 영수증 1·J2=0, 추가 호출 0 | 1 |
| B30 | J2 raw `fail` 저장 후 마지막 정산 전용 claim까지 중단. 복구할 intent 없음 | J2 미정산 종료·G(E4), 두 proof에서 J1 판정·streak 유지, reconcile 삽입 0 | 2 |
| B31 | J2 raw `pass` 직후 A→B 변경을 관측한 뒤 refresh가 새 이미지를 게시하기 전에 A로 복원 | B에서 게시 보류, A로 복원 시 같은 J2가 V 1·J3 0. 구 reconcile은 대기 중 재호출 0 | 2 |
| B32 | 게시 보류 중 구 retention이 J1 terminal 행·감사를 지운 뒤 원문 A가 돌아옴. 동일 카드 이미지·게시 origin, 더 최근 판정 0 | J2 raw와 동일 세대 증명으로 V 1·J3 0. 이 게시에는 J1 행 복원을 요구하지 않음 | 2 |
| B33 | 게시 보류 중 refresh가 바뀐 원문의 새 세대/이미지를 실제 검수 통과로 게시 | 옛 J2는 닫힘, 옛 통과로 새 세대를 다시 게시한 횟수 0. 새 세대 V 1·일반 J3 0 | 옛 2 + 새 1 |
| B34 | B24의 유료 진입 0회 소진 뒤 실패 환경을 그대로 두고 현·출시 pass를 반복. 현 retention 이후에도 같은 환경 관측 | G·같은 J2 대기, claim·wake·새 제안·J3 삽입 모두 0. 현 retention에서 J1과 영수증 유지. 구 worker도 대기 J2를 claim하지 않음 | J1 1 |
| B35 | B24에서 실패 환경 A 뒤 실행 가능으로 관측된 B를 한 번 제안했으나 B도 내장 adapter의 실행 파일 변경·소실로 spawn 전 127 표식을 내며 소진. A→B를 다시 관측한 뒤 새로운 실행 가능 환경 C에서 `pass` | A·B 소진 뒤 `segmentEntries=0`·E4 0. A·B 재관측의 제안·claim·호출 0. B와 C 각각 추가 제안 1회, 같은 J2=1·V·J3=0 | J1 1 + A/B 127 0 + C의 J2 1 |
| B36 | J2가 먼저 timeout으로 청구 가능 진입을 남긴 뒤 확인된 내장 미실행 127 소진. 그 뒤 CLI 환경 복구 | J2 미정산 종료·G(E4), 무과금 증명과 환경 재개 제안 0. 원래 J1 proof·streak 유지, J3=0 | J1 1 + 잠재 유료 timeout 1 |
| B37 | B24의 내장 spawn 전 127 소진 및 대기 중 PATH 설정·플러그인 갱신으로 호스트 fingerprint가 달라지고 CLI 복구. 검수 입력은 유지, J2 답은 `pass` | 대기 시 `segmentEntries=0`·E4 0, 새 환경 제안 1회, 기존 J2로 V 1. D 0·J3 0 | J1 1 + 127 0 + J2 1 |
| B38 | B37과 같은 복구에서 J2 답이 부정, 새 호스트 인벤토리 확인 성공. 정산 뒤 호스트 및 CLI 환경을 다시 바꿈 | 기존 J2로 `done/kept`·G(E2), 폐기 0, J2 기준 count=1. 정산 후 새 환경 제안·추가 호출·J3 모두 0 | J1 1 + 127 0 + J2 1 |
| B39 | B24 대기 31일 이상. `v1.1.16` retention이 J1 terminal 행을 삭제한 뒤 CLI가 복구됨. 이미지와 검수 입력이 같고 J2 답은 `pass` | J1 행 수 0에서 기존 J2로 V 1, 새 환경 제안 1회. J1 복원·J3 생성 0 | J1 1 + 127 0 + J2 1 |
| B40 | B39와 같은 정리·복구에서 J2 답이 부정. 정산 뒤 CLI 환경을 다시 바꿈 | 기존 J2로 `done/kept`·G(E3), 폐기 0, 현재 호스트가 증명되면 J2 기준 count=1. 정산 후 새 제안·추가 호출·J3 모두 0 | J1 1 + 127 0 + J2 1 |
| B41 | B24에서 CLI 실행 불가 환경은 그대로이고 host fingerprint만 A→B→A로 바뀜 | 같은 J2 대기 유지. 기존 환경이므로 새 제안·claim·wake·J3 0 | J1 1 |
| B42 | J2 자신의 첫 호출이 일시 quota를 관측. due 뒤 같은 J2가 `pass` | quota 관측 어댑터 진입 1, due 전 추가 0, 회복 뒤 V·새 행 0 | J1 1 + quota 관측 1 + J2 재개 1 |
| B43 | J2의 raw 부정 저장 뒤 네 dead claims, 마지막 정산 전용 claim이 `refresh_unresolved` 등으로 `queued`를 반환 | 정산 전용 claim은 1회, 열린 J2 0·사유 보존·G(E4). 다음 pass 추가 claim·호출 0 | 2 |
| B44 | B35 대기 중 sync는 실행 가능 B를 보지만 실제 verify worker의 PATH는 이미 실패한 A | 첫 worker가 B를 소진시키지 않음. 같은 잘못된 힌트의 반복 wake 0, B로 실행한 worker가 기존 J2를 1회 재개해 V | J1 1 + 불일치 0 + J2 1 |
| B45 | 실제 내장 adapter가 CLI spawn 전에 내부 provider admission에서 `provider_lease_invalid` 또는 `provider_inside_compute`로 75 표식을 반환. 자원 복구 뒤 같은 입력에서 `pass` | 각 시도 종료 시 `segmentEntries=0`·CLI 실행 0·E4 0. 기존 자원 대기에서 같은 J2로 V, 환경 소진 영수증·J3 0 | J1 1 + 내장 75 0 + J2 1 |
| B46 | 별도 fixture에서 worker의 adapter spawn 전 admission 거절 또는 후보 선택 뒤 adapter 실행 파일이 없어져 spawn 실패. 앞선 청구 가능 이력 없이 실행기 복구 | worker 출처의 타입 있는 미실행 결과로 이번 슬롯만 반환·`segmentEntries=0`. 75는 자원 대기, 127 두 번은 같은 J2 환경 대기. 둘 다 E4 0·같은 J2에서 V·J3 0 | 각 J1 1 + 사전 실패 0 + J2 1 |

### 설정·호스트·출시 혼용 및 수동 액션

| 칸 | writer 순서와 상태 조합 | 기대 행·종료 상태 | 유료 검수 호출 |
| --- | --- | --- | --- |
| C01 | J1 뒤 verify engine·adapter 실행 모드·모델·effort·프롬프트·`maxSourceChars` 중 하나 변경 | 입력 불일치로 J2 미정산 종료·G(E2). 기존 토큰 또는 backoff 키 교체 0 | 1 |
| C02 | 달라진 설정을 J2 유료 구간 뒤 정산에서 발견 | 구 J2 미정산 종료·G(E2), 현재 설정으로 같은 J2 재청구 또는 폐기 0 | 2 |
| C03 | J1 당시 모델 ID 미확인 또는 소유·세대 증명 실패 | 최초 부정은 기존 kept·G, J2=0. 검수 모델 증명 실패는 E2, 소유·세대 증명 실패는 E3. 호스트 인벤토리만 불가한 경로는 C22 | 1 |
| C04 | 같은 세대·검수 입력에서 J1→J2 사이 호스트 설치·설정 또는 bundle 업데이트가 fingerprint를 바꿈 | 같은 J2 실행. `pass`는 V, 부정은 D 0·`done/kept`·G(E2). 현재 호스트를 증명하면 J2 기준 count=1. 원래 fingerprint 복원 뒤 재예약 0 | 각 결과 2 |
| C05 | 현→구 SQLite `v1.1.16/15`: 현 J1과 J2 예약 직후 구 compile·verify 반복 | 구 J2 claim 0·G(E2의 구 worker 대기), 현으로 돌아와 proof 일치·`pass`라면 V(호스트 환경 자체가 바뀐 시험은 C04) | 구 +0, 현 복귀 뒤 총 2 |
| C06 | 현→구 SQLite `v1.1.4/12+rev.2/14`: 동일 초 정상 보존·새 상태 행 판독 | 구 J2 claim 0·신규 구 자동 행 0 기대·G(E2의 구 worker 대기). 현 복귀 뒤 호환 시험을 통과한 조합만 J2 1회 실행 | 구 +0, 현 복귀 뒤 총 2 |
| C07 | 현→구 `v1.1.16/15`: 현 J2 `pass` 후 publish txn을 남겨 구가 재개 | 구가 같은 저장 결과를 게시하거나 다음 현 worker가 마감, V·J2 종결, 새 유료 값 0 | 2 |
| C08 | 현→구 `v1.1.16/15`: 현 J2 discard prepared/교환 후 구 recovery | 구가 D를 확정한 경우 다음 현 pass가 행만 닫음. 교환 전 안전 롤백이면 같은 raw 판정 재개 또는 겹친 새 writer로 미정산 종료(G면 E3) | 2 |
| C09 | 구→현 SQLite `v1.1.16/15`: 구 writer가 `done/kept`+streak와 현재 G에 맞는 `inconclusive` proof를 소급 목록 확정 전에 남김 | 과거 판정을 이식하지 않고 소급 새 첫 행 1. 새 첫 `pass`에서 V·새 J2=0 | 구 1 + 현 1 |
| C10 | 구→현 JSONL `v1.1.2`: 원문 그대로인 G에 실제 `inconclusive` 로그가 있으나 이관 증명으로 정확한 현재 세대/이미지를 연결할 수 없음 | `legacy_history_unverified` 보존·G(E1), 소급 대상 0·호출 0. 이관 후 출시 SQLite가 실제로 확정 판정을 남긴 경우는 R12 | 구 1 + 현 0 |
| C11 | 구→현 `v1.1.2` 미완료 첫 카드, 이관 후 현이 첫 답 `inconclusive`를 기록. 기존 publish 세대 증명은 없음 | 미완료 import 1건 → 현 최초 paid 1회, G·J2=0(현재 discard의 세대 요건 유지, E1) | 구 0 + 현 1 |
| C12 | 현→구 JSONL `v1.1.2`가 기존 카드에 독립 갱신을 씀 | 구 auto J2=0. 현 복귀 시 구 이미지가 실제 달라졌으면 옛 J2 닫힘, 새 카드에 대한 구 `replace` 통과는 독립적으로 V | 현 J1 1 + 구 교체 검수 1 |
| C13 | 같은 시각·바이트·revision에서, 구 writer가 예약 뒤 일반 행을 실제 삽입·claim하고 `pass` | 새 J2는 연속성 부재로 닫힘. 구 verify 행 1개가 V를 게시 | J1 1 + 구 1 |
| C14 | 현 UI/직접 reverify의 preview가 J1 전에 있고 apply는 J2 예약 후 | 버튼 자격/승인 창 재확인 및 열린 J2 검사, 추가 수동 행 0, J2 `pass`로 V | 2 |
| C15 | 구 직접 reverify가 현 J2 예약 뒤 같은 카드에 행을 실제 삽입 | 일반 수동 검수를 우선하고 옛 J2는 추가 호출 없이 닫힘, 수동 `pass`에서 V·게시 1 | J1 1 + 수동 1 |
| C16 | 수동 원문 재추출 승인/실제 게시가 J2 claim 전에 동일 target에 도착 | 새 이미지 우선, 기존 J2 0회·종결, 새 regular verify `pass`로 V | 옛 1 + 새 1 |
| C17 | 휴지통 비우기 preview를 J1→J2 사이에 시작, J2 `fail`로 D | preview 목록에 G 0건, 기존 plan은 새 D를 삭제하지 않음. 새 preview/apply만 D→Ø, 재생성 검수 0 | 2 |
| C18 | 휴지통 D 비우기 preview 직후 수동/자동 새 원문 재컴파일이 D→G를 먼저 게시 | stale preview 대상 0건 삭제, 새 J1 `inconclusive`·J2 `pass`로 V. 이전 세대 기록은 옛 J2 재생성에 쓰이지 않음 | 이전 D까지 2 + 새 2 |
| C19 | J2 시작 전 출시 워커가 미정산 교체 이미지를 복구하고 현재 publish proof와 다른 live 이미지를 확정 | 예약이 가리키는 이미지 불일치로 구 J2 종결, 확정한 이미지를 그대로 둠, 재예약 0(G면 E3) | 대상 J1 1 + 구 교체 1 |
| C20 | 같은 시각의 현 J2와 구 수동 행에서 구 `_NEWER`가 승인된 수동 행을 유료 진입 없이 superseded로 정산 | 수동 요청 미실행을 카드 상세에 명시. 별도 J2의 부정은 D 0·`done/kept`·G(E3), 현재 호스트 증명 시 J2 기준 count=1. 재예약 0 | J1 1 + 수동 0 + J2 1 |
| C21 | J1→J2 사이 같은 verify adapter·model·effort에서 외부 CLI 바이너리만 자동 업데이트 | 동등성 유지, 같은 J2가 `fail`이면 D·종결 | 2 |
| C22 | J1 당시부터 호스트 인벤토리를 확인할 수 없거나 폐기 미지원 호스트가 섞임. 세대와 검수 입력 증명은 정상, J2까지 호스트 제약 유지 | J2=1. `pass`는 V, 부정은 D 0·streak 없음·`done/kept`·G(E2). J3 0 | 각 결과 2 |
| C23 | J2의 부정을 처음 확인할 때 폐기 자격을 충족했지만, 교환 직전 호스트 fingerprint가 바뀜 | 기존 `wiki_hosts_changed` kept 처리로 D 0·streak 없음·G(E2). 저장 판정으로 정산하며 J3 0 | 2 |
| C24 | 소급 목록 확정 뒤 출시 `v1.1.16` worker가 raw `inconclusive` 있는 새 일반 J1의 dead-claim 소진을 처리 | 구 writer가 streak 없이 `dropped/requeue_exhausted` 기록. 현 복귀에서 G(E1), 추가 J2·당일 소급 0 | 최초 1 + 이후 0 |
| C25 | 출시 `v1.1.16`이 호스트 모드 최초 행에서 후보 선택 전 `producing_engine_unavailable`로 끝냄. 30일 이내 terminal의 동일 사유·전체 claim 수 2·해당 job의 paid-attempt 부재로 양쪽 모두 후보 없는 분기임을 입증한 뒤 내장 후보 복구 | 출시 영수증 0, 현 reconcile에서 무과금 결론 영속화 후 승계 1·J2 1·V. 새 표식이 없는 출시 adapter 종료와 구별(C30) | 후보 없는 최초 행 0 + 새 첫 판정 1 + J2 1 |
| C26 | C25의 구 원장을 31일 이상 정리한 뒤 내장 후보 복구. 무과금 영수증과 전체 시도 내역 없음 | 최초 승계 0. 계획 확정 뒤 기존 일반 환경 복구 행의 `inconclusive`를 기존대로 G(E1)에 기록, J2 0 | 후보 없는 최초 행 0 + 일반 판정 1 |
| C27 | C09의 출시 J1·같은 호스트 fingerprint·카드 SHA·revision이 모두 남아 있고 소급 새 J1 답은 `fail`, J2 답은 `pass` | 소급 첫 부정 뒤 G·D 0·새 J1 기준 count=1·J2 한 행. 새 J2가 V로 정산, 과거 판정을 넣은 폐기 intent 0 | 구 1 + 현 2 |
| C28 | 현 전용 J2에서 유료 응답 뒤 raw 저장 전 예외로 슬롯 한 칸이 남음. `v1.1.16` worker의 claim·죽은 claim 복구·31일 retention 뒤 현이 같은 J2에 재진입해 `pass` | 구 claim·호출·직접 attempt 변경·슬롯 정리 모두 0. 같은 J2·proof·카운터로 재개해 V, J3 0. 별도 구 성공 fixture의 전역 due 해제는 진행 슬롯·전송 횟수 증분 0 | J1 1 + 현 J2 2 + 구 0 |
| C29 | 일반 `queued` review의 같은 키에 `v1.1.16` worker가 교대 진입. 응답 후 raw 전 예외와 `resource_deferred`를 반복. 별도 writer 호환 fixture에서 현 전용 writer가 실제로 쓴 attempt의 같은 키에 구 전송 writer를 직접 호출 | 구 결과 writer가 `entered/interrupted`를 초기화하고 같은 job 재진입을 막지 못함. 기존 전송 writer는 새 필드가 든 같은 키의 JSON을 다시 써 해당 필드를 지움. 일반 큐에는 전용 보호를 주장하지 않으며, 일반 행의 출시 결함을 별도로 검증 | 반복 N주기에서 잠재 유료 N회, 안전 상한 없음 |
| C30 | 출시 `v1.1.16`의 실제 내장 adapter가 CLI 탐색 실패로 bare 127을 두 번 반환. 30일 이내 terminal·paid-attempt가 남아 있을 때 CLI 복구 | 출시 종료 코드·요약만으로 미실행 승계를 승인하지 않음. 최초 무과금 영수증·승계·J2=0. 계획 확정 뒤 기존 일반 복구 행의 `inconclusive`는 G(E1) | 구 fixture의 CLI 실행 0 + 현 일반 판정 1 |

### 기존 카드 소급 검수

| 칸 | 상태 조합 | 기대 행·종료 상태 | 이 작업의 추가 유료 검수 호출 |
| --- | --- | --- | --- |
| R01 | 확정 기존 G 3장, stale·활성 검수·proof 불명 각 1장 | 같은 계획 ID의 시작 전 로그와 UI에 적격 3·확정 제외 3·실행 대기 0·정상 최대 6·전송 실패/중단 포함 최대 48, 다른 gate 범위와 청구 불확실성 표시. 공개 전에 소급 claim 0 | 0 |
| R02 | 정확한 기존 G의 새 첫 `pass` | 새 J1=1·J2=0·V 1·종결 영수증 1 | 1 |
| R03 | 새 첫 `fail`, 둘째 `fail`. 현재 같은 호스트와 세대의 폐기 proof 충족 | 첫 판정으로 G·count=1. 둘째에서 D 1, 기존 부정은 집계 0 | 2 |
| R04 | 새 첫 `inconclusive`, 둘째 `pass` | 기존 판정은 집계 0. 새 J1/J2 각 1·V | 2 |
| R05 | 새 첫 `inconclusive`, 둘째도 `inconclusive`. 두 판정 환경과 폐기 proof 일치 | 새 두 행에서만 D 1, 소급 J3 0 | 2 |
| R06 | 확인된 모델 ID 없이 새 첫 `inconclusive` | G·종료 사유 표시·J2=0, 후속 자동 과금 0 | 1 |
| R07 | 계획을 기록하는 tx 및 공개 뒤/첫 enqueue 전에 각각 중단 | 고정 ID·예상 호출 유지, 공개 전 claim 0, 재개 뒤 새 J1 1·`pass`로 V | 1 |
| R08 | 첫 부정 raw 커밋 뒤 J2 예약 전 종료, 이어서 J2 `pass`를 쓰고 교환 전 종료 | 저장 판정 재사용 2건, J1/J2 각 1, V 1, 재개 추가 호출 0 | 2 |
| R09 | 예산 공개 뒤 새 첫 호출 전에 원문 변경 | 해당 소급 영수증 종료, 기존 refresh가 독립적으로 처리. 구 세대로 J1 유료 진입 0 | 0 |
| R10 | 소급 첫 부정 뒤 J2 호출 전에 원문 삭제 | J2 닫힘·기존 retire로 Ø, 삭제된 원문에 대한 J2 호출 0 | 1 |
| R11 | 소급 J2 `pass` 뒤 원문이 잠시 바뀌었다가 같은 세대에 복원 | `publish_held` 1 후 기존 J2로 V 1, 세 번째 호출 0 | 2 |
| R12 | `v1.1.2` writer가 만든 카드 세대를 이관한 뒤 출시 `v1.1.16`의 일반 review가 같은 이미지·revision에 확정 `inconclusive`를 기록. 폐기 소유 proof는 부족하고 소급 두 판정은 부정 | 새 J1/J2 각 1·G kept·D 0, 기존 판정으로 임의 폐기 0 | 2 |
| R13 | 현 예약 전후 `v1.1.16` worker가 reconcile·retention 수행. 원문 그대로 | 구 worker가 두 전용 행에 claim·호출 0. 현 worker에서 `inconclusive → pass` 순으로 V, 추가 예약 0 | 2 |
| R14 | 초기 SQLite 1.x reload가 현 소급 claim 이전 경쟁 일반 행을 실제로 넣어 먼저 검수 통과 | 현 소급 J1/J2 claim 0, 영수증 종결, 구 writer의 V 1만 게시 | 현 0 + 구 경합 1 |
| R15 | 두 번째 부정 뒤 `done/kept`, 이후 현·구 보존 정리와 호스트/CLI A→B→A, owner 재시작 | 계획·종결 증명 유지, 대상 재선정·J3·추가 유료 진입 모두 0 | 처음 2 + 이후 0 |
| R16 | 대기에서 증명된 내장 미실행 127 뒤 B로 재개했으나 중단 없이 원격 timeout 4회로 같은 J1의 기존 backoff가 소진. 환경을 다시 바꿈 | 환경 재개 경로는 잠재 청구 첫 진입 후 반복 제안 0. 30/120/600초 due 전 재진입 0, 동일 행 E4 종결, 최초 행/계획 재생성 0. N=1 공개값은 정상 최대 2·전송 실패/중단 포함 최대 16 | 127 0 + 잠재 유료 4 |
| R17 | 같은 경로·같은 바이트여도 실제 다른 origin으로 삭제 후 재생성 | 옛 소급 기록을 새 세대에 적용 0, 같은 계획에 새 세대 소급 등록 0. 새 세대는 일반 경로 | 구 소급 0 |
| R18 | 소급 첫 `fail`, 둘째 `pass` | 첫 fail도 현 정책의 소급 판정 1회로 결속. 같은 세대에서 새 J2로 V | 2 |
| R19 | R01에서 활성 일반 검수 때문에 제외한 카드의 일반 행이 계획 확정 뒤 `inconclusive`로 끝남. 이어서 owner 재시작·계획 재개 | 제외 사유와 계획 ID·N 고정, 해당 카드의 소급 재평가·추가 영수증·소급 J1/J2 모두 0. 일반 처리에서 나온 판정은 유지 | 일반 1 + 소급 0 |
| R20 | 확정 적격 G 1장에 기존 종료 판정 행은 retention으로 사라지고 proof는 남음. proof를 읽지 않는 `v1.1.11` 호스트가 병행 가능하지만 구 경쟁 행은 아직 없음 | 로그와 UI에 같은 계획의 적격 1·실행 대기 1과 구 호스트·업그레이드 안내(E5). 같은 관측에서는 claim·wake 0. 해당 호스트 업그레이드 후 정상 owner가 대기 0으로 바꾸고 같은 멤버·영수증에서 첫 `pass`로 V; 새 계획·J2·추가 예약 0 | 대기 0 + 재개 1 |
| R21 | 확인된 모델 ID 없이 소급 새 첫 `fail` | 새 J1 `done/kept`·G, 모델 ID 미확인 사유와 종결 영수증 1, D·J2·후속 자동 호출 0 | 1 |
| R22 | 소급 J1과 J2 각각에서 답 뒤 raw 저장 전에 예외로 claim 반환 → 다음 claim에서 timeout을 세 번 반복. 네 번째 구간도 한 번 예외 반환 뒤 J1은 `inconclusive`, J2는 `pass` | 두 행 각각 전송 카운트 1·2·3 유지, due 전 호출 0. 같은 두 job·attempt 키, 각 8번째 호출의 판정만 저장. V 1, 추가 행·진입 0. 단일 카드 공개값 정상 최대 2·전송 실패/중단 포함 최대 16 | J1 8 + J2 8 = 16 |
| R23 | R22에서 J2의 마지막 재진입도 timeout 또는, 별도 fixture에서 네 번째 구간 두 진입이 모두 raw 없이 예외 반환 | 첫 variant는 timeout 4회로 terminal, 둘째는 같은 구간의 미정산 진입 두 번 뒤 다음 입장 fence로 terminal. 둘 다 G(E4)·J2 종결 1, 원시 결과·J3·추가 진입 0 | 각 J1 8 + J2 8 = 16 |
| R24 | 소급 J1의 1번째와 3번째 claim을 paid entry 뒤 raw 커밋 전에 강제 종료. 2·4·5번째 전송 timeout 뒤 6번째에 `pass`. 별도 fixture는 4번째 유료 claim 뒤 강제 종료 | 기존 dead-claim 기준으로 1·3번째는 복구. 6번째 `pass`에서 V·J2 0. 4번째 claim이 죽은 variant는 raw가 없어 정산 전용 claim 없이 E4, 이후 adapter 진입 0 | 통과 6 / 조기 소진 4 |
| R25 | 소급 J1 adapter가 동일 일시 quota 응답을 반복하고 새 reset·auth·공유 성공 증거 없음 | 기존 gate가 due 전 진입을 막음. 최초 관측과 5개 timed probe 뒤 공급자 due 소진. 동일 행의 추가 claim·유료 진입·새 행 0. 카드 상세에 공급자 제한 대기와 계정/한도 상태 확인 안내. 변경 없는 gate의 직접 관측 횟수는 한 행 기준이며 전송 실패·중단 수치 16과 별도로 표시 | 같은 gate 직접 quota 관측 6 |
| R26 | R22의 각 전송 구간에서 raw 전 예외 뒤 내장 adapter가 발행한 spawn 전 admission 75 또는 CLI 부재 127 표식을 한 번 끼움. 별도 fixture에서 두 번째 유료 진입도 raw 전 예외 | 무과금 결과는 현재 슬롯 하나만 반환. 누적 transport 값과 앞선 슬롯 유지. 모든 구간을 마치면 V·각 8회. 같은 구간의 두 번째 유료 중단 뒤에는 다음 호출 0·E4 종결. 첫 구간에서 조기 종결한 fixture는 J2=0 | V 16 / 첫 구간 종결 2, 무과금 응답 0 |
| R27 | 소급 J1의 첫 유료 응답 뒤 raw 전에 예외. 다음 진입은 유효한 공급자 제한 응답, quota due 뒤 두 번째 유료 응답도 raw 전에 예외 | quota 거절 확정은 그 probe 슬롯만 반환. 다음 진입 전 제한, 전송 카운트 0, G(E4)·J2=0, 추가 호출 0. 두 번째 fixture는 adapter 전에 공급자 gate에 걸려 슬롯 증분과 호출 모두 0 | 첫 fixture 잠재 유료 2 + 별도 quota probe 1 / 사전 gate의 증분 0 |
| R28 | 소급 J1의 첫 잠재 유료 진입이 중단된 뒤 비용 증명이 다른 엔진만 시도 가능해짐 | 다른 엔진 키 생성·청구 0. 원래 행을 입력 불일치 사유로 닫고 기존 G 유지(E2), J2=0·같은 계획 재개 0 | 1 |
| R29 | J1의 첫 호출 뒤 예외 반환. 다음 진입은 내장 adapter의 spawn 전 admission 75로 확인됐지만 슬롯 반환 tx 전에 예외로 claim 반환. 별도 fixture에서 반환 완료 후 같은 claim 응답을 중복 처리 | 첫 fixture는 무과금 결과 증명 미커밋으로 슬롯 2개 유지, 세 번째 진입 없이 E4. 둘째는 중복 반환을 거절하고 슬롯 1개를 유지하며 같은 키의 다음 `pass`로 V | 첫 1 / 둘째 2 |
| R30 | 소급 J1 실행 경계에 custom adapter fixture를 연결. 각각 CLI를 띄운 뒤 75 또는 127로 두 번 종료하며 bare code 또는 내장 JSON을 흉내 낸 stdout을 반환 | 미실행 승인·슬롯 반환·전송 초기화·quota 처리·대체 엔진·환경 대기 0. 두 번째 종료 뒤 원래 행 G(E4)로 닫히고 이후 adapter 진입·J2=0 | 각 잠재 유료 2 |
| R31 | 실제 내장 adapter의 fixture CLI가 시작된 뒤 75 또는 127과 표식 모양의 내용을 반환. 별도 75 fixture는 첫 spawn 뒤 effort fallback을 시도하다 사전 admission에서 거절 | 내장 신원은 일치하되 호출 전체에서 spawn 0 조건 실패. adapter가 미실행 표식을 발행하지 않음. 같은 결과 두 번은 잠재 유료 슬롯 2개, G(E4)·환경 재개·세 번째 진입·J2=0 | 각 잠재 유료 2 |
| R32 | 실행 경계에서 실제 내장 adapter 결과의 JSON 버전·원인/코드 쌍·stdout 단일 기록 조건 중 하나를 깨뜨리거나, 구 내장 번들의 bare 결과를 사용 | 미실행 승인·슬롯 반환 0. 동일 실패 두 번째 뒤 G(E4), 환경 복구 영수증·J2·추가 호출 0 | 각 잠재 유료 2 |

표는 A 30개·B 46개·C 30개·R 32개로 총 138개다. 각 재개 칸은 최종 상태에 도달한 뒤 같은 입력·시계로 한 pass를 더 돌려 대상별 행 수·status·호출 카운터가 유지되는지 확인한다. 명시된 due 앞의 pass에서는 실행하지 않고, due 뒤 첫 정상 pass에는 재개하거나 종료한다.

### live 합격과 종료 예외

동일 세대·동일 검수 입력에서 적격 J1·J2의 판정이 정산되면 열린 행은 0개다. 통과는 V, 연속 부정으로 폐기 자격을 충족하면 D가 된다. 두 번째 부정이 폐기 자격을 충족하지 못하면 G를 유지하고 사유별로 기록한다. 아래는 **같은 입력에서 G가 남을 수 있는 명시적 합격 예외**다. 예외 카드는 자동 처리 성공 건수에서 빼고 사유별 개수를 따로 확인한다. 다음 pass에서 같은 이유의 활성 보류를 새로 쓰거나 추가 유료 호출을 일으키면 실패다. due가 있는 작업(B15·B17 등), 원문 복원을 기다리는 게시 보류(B26, B31–B33), 환경 복구 대기(B24, B34–B35, B37–B41, B46의 127), 외부 조건 대기(E5), 종료를 구분한다. 환경 복구 대기에는 검수기가 실행되지 않았고, 실행 가능한 새 환경을 확인하면 같은 검수를 다시 시작한다고 표시한다. 원문을 수정할 필요는 없다. 호스트 변경과 이전 검수 행 정리는 이 대기를 끝내지 않는다. 게시 보류 중 카드 상세에는 검수 통과가 저장됐고 같은 원문이 돌아오면 추가 검수 없이 게시된다고 표시한다. 다른 revision으로 처리하면 그 revision의 검수 결과가 별도로 적용된다.

카드 상세는 `verifyOutcome.jobReason`과 기존 상태 안내에서 예외 사유·다음 행동을 보여 준다. 증명 가능한 예약에는 기존 열린 상태를 표시한다. 예약이 없던 이전 버전 카드 등에는 영수증 대신 검수 결과와 최초 게시 연결의 부재를 읽어 안내한다. 화면에서 `inconclusive`의 수동 **다시 검수** 버튼은 계속 닫혀 있다. 일반 수동 기능의 기존 자격은 그대로 적용한다.

| 예외 | 적용과 사용자에게 보이는 결과 | 사용자가 할 수 있는 다음 행동 |
| --- | --- | --- |
| E1. 현재 세대에서 첫 판정 증명 불가 | A23–A24, A28–A29, C10–C11, C24, C26, C30. 기존 판정 옆에 현재 세대 최초 검수로 증명되지 않아 자동 재검수가 예약되지 않았다고 표시한다. | 인용 원문을 확인한다. 원문에 필요한 보완을 하면 이후 자동 생성·검수나, 자격을 충족하는 기존 재컴파일 흐름이 새 세대를 처리한다. 기존 이력은 증명 가능한 `inconclusive`만 소급 목록에 포함한다. |
| E2. 검수 비활성·제외·호스트/입력 증명 불일치 | A12, C01–C03의 입력 사유와 C04·C22–C23·B38의 폐기 자격 미충족. 검수 설정·검수 입력 문제와 유효한 부정 뒤 호스트 증명이 다르거나 불충분해 폐기하지 않은 경우를 구분해 표시한다. C05–C06에서 구 worker만 도는 동안 구 화면에는 기존 J1 판정이 표시된다. R28은 다른 엔진에서 새 청구를 시작할 수 없는 사유를 표시한다. R06·R21은 카드 상세에 모델 ID를 확인할 수 없어 새 J2를 예약하지 않았다고 표시한다. | 검수 설정·제외 규칙·호스트/모델을 점검한다. C05–C06은 지원하는 현 worker의 실행을 확인한다. 열린 예약은 그 worker가 증명 일치 시 이어받는다. 같은 세대의 닫힌 예약은 환경을 복원해도 재개되지 않는다. 필요한 원문 변경으로 실제 새 세대를 만들면 그 입력에서 최초 검수가 가능하다. |
| E3. 원문·이미지·연속성/게시 증명 상실 | A18–A19, A22, B13–B14, B21–B22, B40, C03의 소유/세대 사유, C08, C19–C20에서 G가 남는 경우. B21·B40·C20은 부정 판정을 기록했고 연속성을 증명할 수 없어 폐기하지 않았다고 표시한다. 원문 변경 등 관측된 사유 또는 경합·정산 불가를 표시한다. 불확정 D(B22)도 별도 표시한다. | 카드의 stale·삭제/보관 표시와 원문을 확인한다. 원문 경로·권한 또는 게시 충돌을 해결한다. 원문 재추출이 열려 있는 대상은 기존 **재컴파일**을 사용하고, 실제 변경은 기존 refresh가 처리한다. C20에는 「요청한 수동 재검수는 다른 작업이 먼저 등록돼 실행되지 않음」을 표시하고, 별도로 실행된 자동 재검수에 수동 요청의 성공을 귀속하지 않는다. |
| E4. 실행·정산 실패 소진 | B08, B16, B18, B25, B29–B30, B36, B43, R16, R23–R24·R26·R29의 소진, R27과 R30–R32. 실패한 단계와 최종 사유(검수기 실행 여부 미확인·잘못된 응답·전송/정산 중단)를 기존 판정과 함께 표시한다. 증명되지 않은 adapter 75·127은 실행 여부를 확인할 수 없어 자동 재개가 종료됐다고 표시한다. | 실패 사유를 확인한다. 검수기나 계정 상태를 고쳐도 이 카드 세대의 자동 재검수는 다시 시작하지 않는다. 원문 변경 등이 실제 새 카드 게시로 이어질 때 그 세대가 최초 검수 대상이 된다. |
| E5. 외부 조건 대기 | R20은 계획·카드 상세에 구 검수 호스트와 버전, 지원 버전이 필요하다는 이유를 표시한다. R25는 공급자 probe가 소진된 사유와 계정·공급자 한도를 표시한다. B45와 B46의 75는 입증된 실행 전 자원 대기를 표시하고 회복 뒤 같은 행을 사용한다. 같은 관측에서는 새 claim·wake·호출 0이다. | R20은 해당 호스트를 지원 버전으로 업그레이드하고 정상 owner pass를 실행한다. 같은 소급 멤버가 호환성·입력·경합 재확인 뒤 재개한다. R25는 계정·공급자 제한 상태를 확인한다. 입증된 admission 75는 자원·lease가 회복되면 기존 worker가 이어받는다. 기존 gate가 허용하는 새 복구 증거가 생기면 같은 행으로 이어간다. |

판정 성공·예외는 이번 버전의 새 J1과 승인된 소급 새 J1에서 측정하고, 과거 `inconclusive` 기록은 소급 대상 집계에만 사용한다. A05–A06·A09–A10처럼 애초에 자동 재검수 대상이 없는 일반 작업은 분모에서 뺀다. U2 확정대로 잘린 원문은 두 검수에 같은 전달 범위를 쓰며, 동일 범위에서 연속 부정과 기존 폐기 요건을 충족하면 D로 정산한다(A04).

## 결정됨

| 항목 | 확정 내용 |
| --- | --- |
| U1. 기존 카드 소급 | 실행 승인 완료. 적격한 기존 G는 과거 판정을 연속성에 넣지 않고 현 환경에서 새 판정을 시작한다. 실행 전 로그와 대시보드에 적격 N, 정상 판정 최대 카드당 2회·총 2N회, 같은 입력에서 전송 실패·중단 재시도 포함 최대 카드당 16회·총 16N회를 함께 공개한다. 수치는 청구 가능 진입이며, 실제 adapter의 확인된 공급자 제한 probe는 별도 진입으로 표시한다. 카드당 호출 예산 컷오프는 두지 않는다. |
| U3. 확인할 수 없는 모델 ID | 첫 `inconclusive`로 종료하고 자동 재검수는 건너뛴다. 카드 상세에 이유를 보여 준다. |

`inconclusive` 카드의 수동 **다시 검수**는 계속 닫혀 있다. 같은 호스트·세대의 연속 부정 폐기 규칙과 기존 유료 재시도 경계가 적용된다.

## 회귀 시험 계획

실제 모델과 live 경로를 사용하지 않는 격리된 project·HOME·원장에, compile/verify/dedup/lifecycle/UI 제품 진입점이 만든 행과 파일을 사용한다. 검수 adapter의 응답·exit code·호출 카운터와 시스템 시계·fault 경계만 제어한다. 중단 시험은 writer 호출 사이에서 종료하거나 특정 쓰기를 실패시키고, 재개는 별도 프로세스와 새 DB 연결로 수행한다. 행을 직접 INSERT/UPDATE해서 판정 입력을 만들지 않는다. assertion용 DB 읽기는 fixture에만 한다.

| 칸 | 입력을 만드는 writer 및 각 칸에서의 단정 |
| --- | --- |
| A01–A09 | `wiki_compile` → `publish_first_card` → `wiki_verify_worker.run`. `test_review_rows`, `test_verify_outcomes`, `test_discard_transition`의 실제 writer 구성을 사용한다. 표의 J1/J2 개수, J1의 `_verdict`·`negativeStreak`, 최종 상태와 판정별 호출 수를 확인한다. A04는 전달된 실제 입력의 `truncated=true`와 prefix 증명을 검사하고, A05/A06은 판정·J2가 0인지 확인한다. |
| A10–A13 | `_enqueue_replace_update`, `_publish_revived_card` 및 verify 설정이 꺼진 실제 compile 실행. A10 pending blob의 존재→제거와 카드 SHA 유지, A11 세대 origin 교체, A12 활성 행 0과 닫힌 사유, A13 최초 0행→일반 review 1행의 최초 ID 연결과 J2 1행·V를 확인한다. 같은 세대의 재실행에서도 최초 ID를 다시 연결하거나 유료 호출을 추가하지 않는지 확인한다. |
| A14–A19, A22 | 먼저 실제 compile/verify writer로 J1 판정을 정산해 제품 예약 writer가 J2를 만들게 한다. 그 상태에서 실제 dedup `merge_entry_locked`, lifecycle `retire_deleted_source`·refresh, compile supersession/renewal writer를 차례로 실행해 기존 J2의 0회 정산을 확인한다. 당사자가 만든 보관 파일, keeper/freshness 상태, `replace` 행 개수, supersession outcome과 옛 J2의 종결 사유를 판독한다. A18의 두 held 분기를 각각 실행한다. ABA는 파일 작성/원상복구로 만들고 sealed event가 실제로 기록된 뒤 J2를 판단한다. |
| A20–A21, C13, C20 | 두 publish와 verify 행을 실제 writer에서 만들고 시계만 고정한다. 같은 초와 같은 ns를 각각 시험하며, job ID 정렬이 rowid 정렬과 다른 fixture도 만든다(일관된 UUID 입력을 주되 삽입은 writer). 새 publish origin·세대 ID와 J1/J2 행의 연결을 단정한다. A21에서는 프로세스 재시작과 검증 경계의 장치 관측만 바꾸고 같은 inode에서 2회로 끝나는지 확인한다. C20에서는 구 행이 실제로 무호출 종결된 뒤 J2가 실행되고, 중간 행은 폐기 연속성만 무효화하는지 확인한다. |
| A23–A29 | 실제 dedup keeper publish와 skip 이후의 초기 reconcile(A23), 현재 publish 뒤 구 SQLite `v1.1.4` verify 및 terminal·감사 정리(A24), 원문 복원 뒤 `resume_pass_publish`(A25), 승인된 수동 API(A26), 일반 127 소진 뒤 복구 reconcile(A27–A28)을 사용한다. A26에서는 승인 수동 writer와 reconcile을 경합시켜 한 세대의 최초 연결 CAS와 실제 행 삽입이 하나만 커밋되는지 확인한다. A27에서는 최초 행 종료와 무과금 영수증 기록이 같은 트랜잭션인지 확인한다. 후속 환경 재개에서는 일반 행 삽입·최초 ID 승계·영수증 갱신이 함께 확정되는지 확인한다. A28에서는 writer가 남긴 원격 판정 도달 불명의 timeout이 후속 127 뒤에도 남아 최초 ID가 바뀌지 않는다. A29에서는 출시 verify writer가 실제로 쓴 구 판정 proof가 비활성 생성 표식보다 우선하는지 확인한다. 각 칸의 최초 연결 여부, 일반 review·J2 개수와 호출 수를 단정한다. A24에서는 오래된 이력만 삭제되고 현재 게시 이미지·원장 generation 증명이 남아 `reloadReason=current_history_missing`에서 실제 새 행이 생겨야 한다. |
| A30 | 현 최초 writer에서 유료 진입 없이 두 번 127을 발생시켜 terminal·무과금 영수증을 실제로 커밋한다. 31일 넘긴 시계로 현 `maintain`과 `v1.1.16` 태그의 실제 `maintain`을 각각 실행한다. terminal·paid-attempt 각 0과 영수증 1을 먼저 단정한다. CLI 복구 뒤 현 reconcile이 연결을 한 번만 승계하는지, J2 1개·V·유료 2회인지 확인한다. |
| B01–B08 | 큐 append, 생성 txn, raw verdict, 예약 txn, wake, claim, paid entry, adapter 반환 사이를 각각 중단한다. `test_single_rename_publish` 및 `test_pipeline_store`의 경계와 실제 child worker를 기반으로 각 칸에서 open/terminal 행·intent 개수와 표의 호출 수를 검사한다. B02의 두 경계에서 같은 이미지로 J1 두 건이 과금되지 않는지 확인한다. |
| B09–B14, B22 | `process_row`·`publish_card`·discard exchange의 실제 temp/txn/rename·확정 writer로 준비하고 owner를 재시작한다. 기존 rollback/roll-forward 중 일치하는 경로가 정산되는지 검사한다. corruption/ABA는 제품 쓰기와 OS 연산의 경합으로 재현한다. 동일 input으로 재개해도 저장된 판정이 새 유료 호출이 되지 않고, 한도가 지난 복구는 열린 J2 0 및 이유를 표시해야 한다. |
| B15–B18, B23–B25, B42, C01–C04, C21 | `engines.call_paid` 바깥의 adapter IO를 교체하고 실제 `provider_attempt_allowed`·`track_paid_attempt`·`note_transport_failure`가 기록한다. 반영한 시계를 due 직전·직후로 지나게 한다. 대상별 attempt 키 개수·시간/terminal 여부와 J2 한 건을 비교한다. 호스트/설정은 파일과 CLI 관측의 실제 입력을 바꾼다. 비용에 영향을 주는 변경과 조회 불가를 분리하고 J2 이후 상태를 확인한다. B17·B42의 gate 출처를 구분해 해당 대상의 quota 관측 호출 증분 0·1을 검사한다. B18은 호스트·J1 증명과 무관한 실제 실행 gate에서 유료 진입 0을 단정한다. C04는 동일한 검수 입력을 유지하고 호스트 fingerprint만 바꾼 뒤 `pass`와 부정을 각각 정산한다. |
| B19–B21 | `test_retention`·`test_age_prune` 방식으로 실제 epoch와 제품 `maintain`을 사용한다. 현재·출시 정리를 모두 실행한다. 제거된 감사/terminal/J1/txn 건수와 보호 generation/판정/영수증 건수를 차례로 확인하고, B21은 출시 writer가 J1 실제 행만 정리해도 같은 J2가 판정을 내는지 확인한다. 부정 fixture에서 J1 없는 연속 부정이 폐기되지 않고 J2 기준 count=1로 정산되는지 별도로 확인한다. |
| B26, B31–B33 | 새 J2 정산 writer로 raw `pass`를 기록하고 원문 변경 또는 읽기 실패를 실제 freshness 입력 경계에 주입한다. 정산 재시도 소진·원문 재관측·구 retention·현/구 reconcile 뒤에도 기존 J1 proof와 같은 J2 raw가 유지되는지 확인한다. 원문이 불명/변경 상태인 반복 pass에서 claim·wake·유료 진입이 추가되지 않아야 하며, 원문을 복원하면 기존 held-pass wake와 publish CAS가 같은 J2로 정확히 한 번 V를 게시한다. B33에서는 원문 갱신이 막히지 않고 새 세대의 실제 publish만 한 번 일어나야 한다. |
| B27–B30, B43 | writer가 raw verdict를 저장한 다음 서로 다른 child process에서 정산 직전 강제 중단을 반복한다. 네 번째 dead claim 뒤 다섯 번째 토큰·카운터와 adapter 증분 0을 먼저 검사하고, 그 claim이 끝났거나 다시 죽은 다음 recovery pass에서 각 칸의 종결 결과·열린 행·J2·영수증 개수를 단정한다. B43은 정산이 `queued`를 반환해도 여섯 번째 claim이 0임을 확인한다. |
| B34–B36, B44 | B24와 함께 실제 127·timeout 종료 writer를 사용한다. 현재 wake와 현·구 reconcile을 반복하고, 새 실행 환경 레코드를 재관측하기 전후에 환경 제안 수, 기존 J2 ID, claim·wake·유료 호출·J3 수를 단정한다. B35에서는 B의 무과금 재실패 뒤 프로세스를 바꾸고 A→B→C를 관측해 앞서 제안한 환경을 건너뛰는지 검사한다. B36에서는 실제 timeout으로 남은 과거 진입 증거가 마지막 127이나 환경 변경에도 재개를 막는지 검사한다. B24·B34–B35는 실제 worker의 환경 소비와 실행 예약이 함께 커밋되는지 확인한다. B44는 sync 힌트와 verify PATH를 실제 별도 프로세스로 분리해, 불일치가 B를 소진시키지 않고 일치 실행은 한 번만 유료 진입하는지 확인한다. |
| B37–B41 | B24의 같은 작업을 실제 127 writer로 대기시킨다. B37–B38은 실제 bundle/config 바이트와 CLI 가용 환경을 바꿔 호스트 fingerprint·실행 가용성 변화, 동일 모델·프롬프트·원문을 각각 확인한다. B39–B40은 출시 `v1.1.16` `maintain`으로 J1 행을 31일 뒤 지운 뒤 실행기를 복구한다. 각 쌍에서 동일 J2 ID·V 또는 `done/kept`·폐기 0·총 유료 2회를 단정한다. `done/kept`가 다시 환경 제안으로 이어지지 않는지 새 실행 환경의 후속 pass에서 확인한다. B41에서는 호스트 설정만 A→B→A로 바꾸고 실행기는 같은 불가 상태로 둬 제안·claim·wake·호출 증가가 0인지 확인한다. |
| C22–C23 | 기존 inventory·discard exchange 경계로 폐기 자격을 제어한다. C22는 J1 당시부터 호스트 증명을 유효하지 않게 하고, 같은 J2가 통과 시 V에 도달하는지와 부정 시 streak 없이 kept로 닫히는지를 각각 확인한다. C23은 실제 교환 precheck에서 호스트 증명을 바꿔 기존 `wiki_hosts_changed`와 같은 kept 정산·폐기 intent 0·재검수 호출 0을 검사한다. |
| C05–C13, C19–C20, C24–C26, C30 | 로컬 태그 내용으로 격리한 `tagged_writer.py`, `tagged_released_pipeline.py`, `tagged_v1_reviews.py`, `tagged_v1_same_second_and_pending.py`, pipeline의 `tagged_v1_ledgers.py`를 확장한다. JSONL은 v1.1.2의 compile/verify/promotion 실제 파일, SQLite는 v1.1.4·v1.1.12+rev.2·+rev.3·v1.1.14·v1.1.15·v1.1.16의 실제 enqueue/claim/정산/retention을 사용한다. 정상 pass뿐 아니라 같은 J2를 둔 채 구 worker의 죽은 claim 복구·reload·보존·UI 검수와 다시 현 worker까지 돌린다. 두 방향의 호출 카운터를 각각 보존하고, 저장 판정 재개가 있다면 그 행의 `_verdict` 재사용을 확인한다. 미정산 prepared/교환/rollback 각각에서 최종 이미지와 원장 proof를 대조한다. C24는 출시 claim 소진 writer가 새 J1을 닫는 경로를, C25–C26은 출시 후보 미선택의 claim 증명과 retention 전후 차이를 검증한다. C30은 출시 adapter의 bare 127이 terminal·paid-attempt 보존 중에도 충분하지 않음을 검증한다. 구 대시보드가 기존 verdict를 표시하고 현 대시보드가 `verify_recheck`의 사유까지 읽는지도 확인한다. |
| C14–C18 | `test_wiki_verify_actions`·`test_wiki_trash_empty`의 실제 preview/apply 및 현재·구 worker가 쓴 행으로 승인을 교차한다. 단건/일괄마다 열린 행/거부 이유, 새 recompile/replace 행과 호출 수, 휴지통 계획의 예상 SHA와 실제 삭제/보관 개수를 단정한다. |

| R01–R06, R18–R19, R21, C27 | 실제 구 compile·verify writer로 기존 판정과 카드 이미지를 만들고 현 계획 writer가 선택한다. 첫 adapter 진입 전에 로그·UI에 같은 계획 ID·적격/확정 제외·실행 대기 건수와 정상 2N·전송/중단 16N·별도 gate 안내가 있는지 확인한다. R19는 일반 writer가 활성 행을 마쳐도 계획 멤버·영수증·호출이 늘지 않음을 단정한다. 새 J1/J2 개수·판정·폐기·streak·호출을 각각 단정한다. R06·R21은 `verifyOutcome.jobReason`과 J2=0을, C27은 이전 streak가 유효한 상태에서도 첫 부정이 D 0·새 J1 count=1인지 확인한다. |
| R07–R11, R17 | 계획·삽입·raw·교환 사이를 actual writer와 별도 프로세스에서 중단한다. 실제 source refresh/retire 또는 publish writer로 원문/세대를 바꾼다. 같은 ID 복구 여부, 구 이미지에 붙는 호출 수, 변경된 세대로의 오귀속 0, 보관과 restored pass 게재 개수를 확인한다. |
| R12–R16 | v1.1.2 카드 이관, 구 SQLite 일반 review·reload/retention을 실제 태그 writer로 구동한다. 구/현 claim·호출 개수를 따로 기록한다. 현재 소급 대상의 정산 뒤 기기 환경과 시계를 바꾸고 반복 pass로 대상·새 J1/J2·J3 증가 0과 총 비용을 단정한다. R16은 같은 행의 전송 retry 소진과 N=1의 두 표시값을 함께 검사한다. |
| R20 | 출시 `v1.1.16`의 판정·retention writer로 proof만 남기고 `v1.1.11` 호스트 capability를 실제 marker 관측으로 구성한다. 업그레이드 전 기존 계획·영수증과 표시를 보존하고 adapter 진입 0을 단정한다. 호스트를 지원 번들로 교체하고 정상 owner pass에서 같은 계획·영수증으로 한 번만 재개한다. 경쟁 행이 있는 경우는 R14를 유지한다. |
| R22–R25 | R22–R23은 adapter 결과 뒤 `record_verify_verdict` 앞에서 예외를 주입해 실제 `release_verify_claim`이 같은 행을 반환하도록 한다. 실제 transport writer와 fake clock으로 30/120/600초의 due와 누적값, adapter 진입 8회씩과 16회의 카드 합계를 확인한다. R24는 별도 프로세스를 실제 종료해 남은 claim을 recovery writer로 다루고, 4번째 dead claim에서 raw 없이는 더 청구하지 않음을 단정한다. R25는 기존 provider 응답 writer의 probe 카운트 0–5, 소진 뒤 due 없음과 추가 claim·호출 0을 확인한다. 각 fixture에서 공개된 계산 범위와 실제 호출 수를 대조한다. |
| R26–R29 | 검수기의 실제 response/exception 경계와 내장 spawn 전 표식 경로를 거치고 현 `track_paid_attempt`·`note_transport_failure`·raw 저장 writer를 실행한다. `resource_deferred`·미실행 127에서 이번 슬롯만 반환되는지, 별도 quota 분류가 gate와 함께 확정되는지, due/호스트/claim 변경으로 초기화되지 않는지 확인한다. 원장 쓰기 실패와 중복·지연 결과는 기존 원장/claim writer를 통과시켜 결과를 대조한다. 각 칸에서 슬롯·전송 횟수·별도 probe·결과 상태·유료 진입·새 행 수를 단정한다. |
| B45–B46, R30–R32 | `test_adapter_entry`·`test_adapter_isolation`·`test_adapter_effort`의 격리 번들·fixture CLI를 사용한다. B24·B35·B37·A27은 실제 내장 adapter entry의 탐색 실패·spawn 직전 소실을 이용해 표식과 CLI spawn 0, 원장 승인 횟수, 승계 또는 같은 J2의 V와 E4 0을 단정한다. B45는 내장 내부 admission, B46은 worker 자체의 spawn 전 실패를 주입해 결과 출처가 구별되는지 확인한다. R30의 custom fixture는 실행 API 경계에 연결해 현재 제품 planner가 custom adapter를 선택한다고 가정하지 않는다. R31은 CLI가 한 번 시작한 뒤의 75·127과 fallback의 미실행을 구별한다. R32는 같은 claim의 실제 stdout transport에서 형식·코드·버전 불일치를 확인한다. 모두 실제 writer로 슬롯·종결 영수증·환경 재개·유료 진입을 확인한다. |
| C28–C29 | 출시 SQLite 태그의 실제 verify claim·release·recover·retention과 `track_paid_attempt/note_transport_failure`를 실행한다. 전용 행은 구 writer가 claim·rewrite하지 않고 31일 뒤 현이 같은 슬롯을 이어받는지 확인한다. 일반 행은 최신 보호의 적용 범위 바깥이라는 점을 확인하고, `v1.1.16`의 무과금 응답 뒤 반복 진입과 전송 writer의 동일 키 덮어쓰기를 격리 fixture에서 재현한다. 같은 키 덮어쓰기는 별도 격리 원장에 현 전용 writer가 쓴 행에 구 writer만 직접 호출해 검증한다. 구 worker가 전용 큐를 실제로 claim한 것으로 해석하지 않는다. |

B08, B14, B16, B18, B22, B25, B30, B36, B43 및 C01–C02의 적격 J2 미정산 fixture에서는 종료 전후의 J1 `verify_verdict`·`verify_proof`에서 `result=inconclusive`와 `negativeStreak`가 그대로인지 확인한다. 일반 review 판정 복구용 audit에서 J2 증거 0, J2 `done/auto_reverify_stopped` 1, 실제 이유를 담은 영수증 1을 단정한다. CLI 복구와 현·출시 retention 뒤 같은 proof로 현·구 reconcile을 각각 한 pass 더 실행해 일반 J3 삽입과 호출이 0인지 확인한다. C03처럼 J2에 자격이 없으면 신규 판정·streak 쓰기 0을 확인한다. B21·B38·B40·C04·C20의 부정 정산에서는 `done/kept` 1과 J2 ID 기준 count=1을, C22·C23의 부정 정산에서는 streak 부재를 확인한다. 각 경우 폐기 교환·자동 J3·같은 입력으로 추가 과금은 0이다. E1–E5 칸마다 카드 상세가 해당 사유·다음 행동을 표시하고, 정상 결과 수와 예외 수를 혼동하지 않는지 확인한다.

**승인 전 우선 검증.** C05–C08, C12–C13, C19–C20 및 B21–B22은 정적 근거만으로 전체 순서를 확정하기 어려운 칸이다. 특히 구 `_NEWER`가 알 수 없는 상태의 더 최신 행도 본다는 점, 구 recovery가 정산한 파일과 새 J2 상태의 불일치, 오래된 보존 정리와 export된 호스트 인벤토리의 구 프로세스 경계가 해당한다. 각 칸의 표 수치가 깨지면 호환 상태를 지원 조합으로 발표하기 전에 차단하거나 원장 저장 설계를 다시 검토한다. A30은 구·현 retention 뒤 영수증으로 승계할 수 있는지를 우선 확인한다. B24와 B34–B41은 환경 제안 중복, 호스트 변경·J1 정리 뒤 같은 J2 재개 및 일반 review writer 우회를, B26–B33은 저장된 판정의 추가 과금을 우선 확인한다. 소급 판정 writer 구현과 출시 혼재·보존 경계의 회귀 실행은 남아 있다. 사용자 결정 대기 항목은 없다.

## 코디네이터에게 요청할 SQL

운영 발생 건수가 필요할 때만 원장 소유자가 승인된 읽기 전용 연결에서 실행한다. 워커는 live 원장을 읽지 않는다. 출력은 건수만 전달한다. 이 집계로 현재 디스크의 `generated` 여부·원문·호스트를 증명할 수 없으며, rowid의 뒤쪽 행은 과거에 정리된 행을 복원하지 못한다. 첫 번째 질의에서 `same_proof_later`는 보수적으로 같은 카드 SHA 및 source revision JSON 값과 게시 origin이 같은 후속 review만 센다. 둘째 질의는 연결된 현재/1.x 이력 표시의 표본을 나눈다.

```sql
WITH candidates AS (
  SELECT key AS target,
         json_extract(payload_json, '$.cardSha256') AS card_sha,
         json_extract(payload_json, '$.publishOrigin') AS origin,
         json_extract(payload_json, '$.negativeStreak.jobId') AS first_id,
         json_extract(payload_json, '$.negativeStreak.genId') AS gen_id
  FROM suppressions
  WHERE kind = 'verify_verdict'
    AND json_extract(payload_json, '$.verdict') = 'inconclusive'
    AND json_extract(payload_json, '$.result') = 'inconclusive'
), classified AS (
  SELECT c.*,
         j.rowid AS first_row,
         EXISTS (
           SELECT 1 FROM card_generations AS g
           WHERE g.id = c.gen_id AND g.target_path = c.target
             AND g.origin_key = c.origin
             AND json_extract(g.row_json, '$.cardSha256') = c.card_sha
         ) AS generation_proved,
         EXISTS (
           SELECT 1 FROM verify_jobs AS n
           WHERE n.target_path = c.target AND n.rowid > j.rowid
             AND COALESCE(json_extract(n.payload_json, '$.kind'), 'review') = 'review'
             AND json_extract(n.payload_json, '$.expectedTargetHash') = c.card_sha
             AND json_extract(n.payload_json, '$.sourceRevisions')
                 = json_extract(j.payload_json, '$.sourceRevisions')
             AND json_extract(n.payload_json, '$._publishOrigin') = c.origin
         ) AS same_proof_later,
         EXISTS (
           SELECT 1 FROM verify_jobs AS o
           WHERE o.target_path = c.target AND o.state IN ('queued','claimed','deferred')
         ) AS any_open
  FROM candidates AS c
  LEFT JOIN verify_jobs AS j
    ON j.job_id = c.first_id AND j.target_path = c.target
   AND j.state = 'done' AND j.reason = 'kept'
   AND json_extract(j.payload_json, '$._verdict.verdict') = 'inconclusive'
)
SELECT CASE WHEN first_id IS NULL THEN 'no_streak_anchor'
            WHEN first_row IS NULL THEN 'no_live_first_job'
            WHEN NOT generation_proved THEN 'generation_not_proved'
            ELSE 'proved_first_job' END AS evidence,
       same_proof_later, any_open, COUNT(*) AS cards
FROM classified
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3;

WITH latest_writes AS (
  SELECT target_path, origin_key,
         ROW_NUMBER() OVER (PARTITION BY target_path ORDER BY id DESC) AS rank
  FROM card_generations
  WHERE action IN ('created','updated')
    AND (origin_key LIKE 'publish:%' OR origin_key LIKE 'v1-manifest:%')
)
SELECT CASE WHEN g.origin_key LIKE 'publish:%' THEN 'publish'
            WHEN g.origin_key LIKE 'v1-manifest:%' THEN 'v1_manifest'
            ELSE 'no_generation' END AS latest_write,
       COUNT(*) AS saved_legacy_history
FROM suppressions AS s
LEFT JOIN latest_writes AS g ON g.target_path = s.key AND g.rank = 1
WHERE s.kind = 'verify_verdict'
  AND json_extract(s.payload_json, '$.result') = 'legacy_history_unverified'
GROUP BY 1
ORDER BY 1;
```
