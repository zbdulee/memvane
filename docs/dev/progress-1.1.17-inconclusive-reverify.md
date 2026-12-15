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

작업 worktree의 CGC에서 `find_callers`·`find_importers`를 조회하고, 출시 태그 소스와 SQL을 대조한다. `publish_card`·`enqueue_manual_review`의 기본 결과가 20건에서 잘리거나 동적 import·SQL이 빠지는 경우 소스 검색으로 보완한다.

| 원장·파일 | 제품 writer | 제품 reader와 호출부 |
| --- | --- | --- |
| `verify_jobs` 생성 | `queues._insert_job`의 `append_jobs` ← `review_queue.enqueue_review` ← `publish_first_card`/compile 교체. `decisions.import_v1_ledgers`. `review_reload._queue_unsettled`(초기·이력 복구·통과 재개). `store._append_manual` ← `append_verify_unless_open` ← UI 단건·일괄 `enqueue_manual_review`. 일반 큐의 `plan_jobs`·`finish_claim`도 generic 삽입 호출부이며, 제품의 verify 삽입 호출은 앞 네 경로다. [큐](../../memvane/wiki/pipeline/queues.py#L78) · [이관 tx](../../memvane/wiki/pipeline/decisions.py#L545) · [직접 삽입](../../memvane/wiki/pipeline/review_reload.py#L598) · [수동 tx](../../memvane/wiki/pipeline/store.py#L677) | verify worker·reload·`pending_source_review`, compile worker·`selected_execution`·`supersession._open_targets`, sync `_has_open_wiki_work`와 held-pass 조회, lifecycle prune·census, UI `wiki_adapters`·`wiki_generated_summary`·`wiki_actions`, `pipeline.summary`와 `app.entry_commands` 원장 상태 명령. [큐 판독](../../memvane/wiki/pipeline/verify_queue.py#L174) · [sync](../../memvane/sync/product_sync_worker.py#L1704) · [UI](../../memvane/ui/wiki_generated_summary.py#L57) · [원장 요약](../../memvane/wiki/pipeline/summary.py) |
| `verify_jobs` 상태·`_verdict` | `verify_queue`의 claim·supersede·환경 재개·`record_verify_verdict`·`finish_verify_job`·release, `store._recover_dead_claims`, `discard_exchange`의 raw pass·kept·교환 확정/복구·미지원 abort, `retention.prune_terminal`과 영구 삭제 정산. verify worker는 `_record_raw_verdict`·`_publish_pass`·`_commit_kept_atomic`에서 호출한다. [상태 writer](../../memvane/wiki/pipeline/verify_queue.py#L70) · [claim 재개](../../memvane/wiki/pipeline/store.py#L448) · [discard writer](../../memvane/wiki/pipeline/discard_exchange.py#L67) | `verdict_proof`의 활성·종결 결과, `review_reload._verify_jobs_status`, `discard_exchange._streak_matches_in_cur`, `decisions.work_availability`·provider/transport gate, `retention`, open-target 조회와 UI/CLI 위임 호출. 현 worker는 영수증과 pending/claim/due를 해석하고, UI 결과와 원장 summary에서는 활성 J2 한 건을 기존 queued/claimed/deferred 표현으로 변환한다. 종료 이후에는 저장된 판정과 중단 사유를 보여 준다. 현 `verdict_proof.verify_outcome_index/match_verify_outcome`은 동일 세대·proof의 `verify_recheck`를 함께 읽어 `verifyOutcome.jobReason`과 대기 상태를 보강하며, 기존 `_terminal_job_for`와 판정 선택은 그대로 둔다. [결과 판독](../../memvane/wiki/verify/verdict_proof.py#L381) · [작업 가능성](../../memvane/wiki/pipeline/decisions.py#L265) |
| `card_generations` | `insert_generation`의 네 호출부는 `finish_publish_txn`(live publish), `append_jobs`(교체 예약 후보), `import_v1_ledgers`(manifest), `append_generation`(일반 쓰기 API)이다. `prune_generations`가 삭제한다. 현 설계의 최초 행 연결·승계 writer는 기존 reconcile/수동 insert 트랜잭션 안에서 해당 세대의 `row_json.initialReviewJobId`만 CAS로 갱신한다. 같은 세대 ID·origin·proof에서 값이 비어 있거나 정확히 승계 원 ID와 일치해야 하며, 삽입과 갱신은 함께 성공해야 한다. [삽입](../../memvane/wiki/pipeline/decisions.py#L46) · [게시](../../memvane/wiki/pipeline/store.py#L625) · [정리](../../memvane/wiki/pipeline/retention.py#L143) | `generations/latest_generation/generation_records` ← compile 대상 해결·중복/소스 증명, `review_queue._engines`, `verdict_proof`·`review_reload._target_ledger_evidence`, `discard_exchange._latest_publish_gen_in_cur`, `publish.card_recovery_state`, dedup·supersession·lifecycle 소유 판정, 원장 요약. 출시 `_latest_publish_gen_in_cur`와 `_is_explicit_disabled_creation`은 기존 action·SHA·revision·reviewState만 읽고, `generation_records`·`prune_generations`의 기존 행 ID·origin·순서도 유지된다. [판독 API](../../memvane/wiki/pipeline/decisions.py#L591) · [reload 조인](../../memvane/wiki/pipeline/review_reload.py#L499) |
| `publish_txns` | `publish.publish_card`의 temp → `begin_publish_txn` → 교환/rename → `finish_publish_txn`. `_apply`·`_finish_then_drop_temp`·`recover_publishes`·`_recover_one`이 상태를 마감하고 `prune_terminal`이 정리한다. 제품의 `publish_card` 호출부는 첫 카드·verify 통과·dedup keeper·lifecycle 출처 patch다. [게시](../../memvane/wiki/pipeline/publish.py#L246) · [verify](../../memvane/wiki/verify/wiki_verify_worker.py#L730) · [출처 patch](../../memvane/wiki/lifecycle/wiki_source_retire.py#L767) | `open_publish_txns`, `recover_card_intents`, `card_recovery_state`, `blocked_card_targets`, `summary`, `prune_terminal` 및 위 호출을 경유하는 compile·verify·reload·UI·dedup. publish의 wiki-relative 경로와 verify의 project-relative 경로를 혼용하지 않는다. [복구](../../memvane/wiki/pipeline/publish.py#L286) · [열린 txn](../../memvane/wiki/pipeline/store.py#L671) |
| `suppressions` 중 검수·게시 판정 | `write_review_suppression` ← `set_suppression`(verify verdict 저장), raw pass·kept·discard 정산/abort, `finish_verify_job`(중단), reload 보호본 복원·audit 복구, retention 승격. `card_image`는 publish 확정의 `remember_card_image`와 discard stage 3, `discard_intent`/image link/temp 보존은 discard exchange·recovery, provider/paid-attempt는 `engines.execution` → `decisions`. `supersession`·dedup·tombstone/pruned revision·영구 삭제 영수증은 각 완료·정리 writer가 기록한다. [판정 쓰기](../../memvane/wiki/pipeline/review_reload.py#L367) · [이미지](../../memvane/wiki/pipeline/decisions.py#L78) · [discard 복구](../../memvane/wiki/pipeline/discard_recovery.py#L324) · [정리](../../memvane/wiki/pipeline/retention.py#L277) | 검수 proof·streak·기존 통과 재개, publish/discard 복구, compile·dedup·lifecycle 소유 조회 및 원문 복구, transport admit/wake, retention·UI. `card_image_matches`의 제품 호출부는 dedup `machine_owned_in_store`, lifecycle `_run_census`·`_preview_ownership`·`_collect_candidates`·`_retire_ownership_error`·`_retire_one_deleted_card`·`_classify_one_card`·`_unlink_owned`·휴지통 `card_owned`, discard `inspect_negative_streak`다. [이미지 비교](../../memvane/wiki/pipeline/records.py#L84) · [재검수 분류](../../memvane/wiki/pipeline/review_reload.py#L414) · [provider gate](../../memvane/wiki/pipeline/decisions.py#L418) |
| `suppressions.paid_attempt` (유료 검수 진입과 실패) | `engines.execution._start_paid_attempt/call_paid/complete_attempt` → `decisions.track_paid_attempt/note_transport_failure`. `provider_attempt_allowed` → `_remember_duplicate_probe`, `clear_transport_failures`(due만 해제), `retention._obsolete_progress`(닫힌 작업의 삭제)도 같은 kind를 쓴다. 제품 호출부는 verify의 `_paid_verdict/_obtain_verdict`, compile의 `job_extraction._attempts/complete_extraction/split_over_budget`이다. 구간 카운터와 claim별 결과 비교 갱신을 세 제품 경로에 적용한다. | `_start_paid_attempt`가 진입·종결·due를 읽고, verify claim/backlog와 compile dispatch가 `job_provider_availability`·`transport_job_wait`를 사용한다. `_quota_duplicate`와 `_remember_duplicate_probe`는 중복 probe를, `_obsolete_progress`는 job 생존·종결을 확인한다. 0회 유료 증명은 현재 진입만 보지 않고 앞선 모든 시도를 묶는다. [실행 writer](../../memvane/wiki/engines/execution.py#L353) · [원장 reader와 writer](../../memvane/wiki/pipeline/decisions.py#L397) · [compile 호출](../../memvane/wiki/compile/job_extraction.py#L119) · [정리](../../memvane/wiki/pipeline/retention.py#L500) |
| 내장 adapter의 미실행 표식 | `entry.run`의 Claude·Codex·Hermes 등록 진입점 → 각 adapter `main` → `lib.run_adapter`·`run_isolated_detailed`·`_run_isolated_admitted`. `runtime_admission.provider/provider_popen`의 spawn 전 분기에서만 원인을 전달한다. worker 자체의 spawn 전 예외에는 child 표식 대신 실행 계층이 타입을 붙인다. | `execution.run_extractor`가 실행한 argv와 구조화 stdout·종료 코드·현재 claim을 대조한다. `_paid_verdict/_process_claimed_review`가 승인된 분류를 슬롯 반환과 환경 대기/최초 승계의 근거로 넘긴다. custom stdout·stderr와 출시 adapter의 bare exit code는 증명 출처에 포함하지 않는다. [argv 해석](../../memvane/wiki/engines/execution.py#L40) · [entry 등록](../../entry/run.py#L28) · [내부 spawn](../../memvane/wiki/engines/extractors/lib.py#L454) · [adapter 출력](../../memvane/wiki/engines/extractors/lib.py#L642) · [runtime 진입](../../memvane/runtime/runtime_admission.py#L126) |
| `backfill_checkpoints` | 기존 `FrozenWork.prepare/remember_split/write_sibling/settled` → `put/delete_backfill_checkpoint`와 `prune_terminal`이 저장·삭제한다. 일반 compile도 `process_job/_publish_extracted`와 `split_over_budget`에서 같은 checkpoint writer를 사용한다. | `backfill_checkpoint`·resumed compile/split·retention이 같은 source job ID와 revision/route의 응답·게시 진행을 읽는다. source 행이 열린 동안 응답·진행·split 선택을 보존하고, 과거 revision과 사라진 소유 claim은 재사용하지 않는다. [checkpoint](../../memvane/wiki/compile/backfill_work.py#L117) · [원장 IO](../../memvane/wiki/pipeline/decisions.py#L737) · [보존](../../memvane/wiki/pipeline/retention.py#L202) |
| 카드 writer 재시도 due | 현재 claim의 compile worker가 형제별 시도·due를 기존 `backfill_checkpoints`에 기록한다. | `selected_execution.work_availability`와 backlog 판정이 같은 source ID·revision·route의 checkpoint due를 읽어 해당 형제를 실행 가능 작업에서 제외한다. 실행 가능 작업이 없으면 `writer_retry_wait`와 가장 이른 `nextDue`를 [compile dispatch](../../memvane/app/runtime_dispatch.py#L518)로 전달하고, [`runtime_wake_policy.settle`](../../memvane/runtime/runtime_wake_policy.py#L154)이 기존 `laya-compile` wake 한 건을 그 due에 예약한다. 이 대기는 진척·stall·실패 시도 집계에서 제외한다. [작업 가능성](../../memvane/wiki/compile/selected_execution.py#L219) · [backlog](../../memvane/wiki/compile/selected_execution.py#L388) |
| `audit_events`·frontmatter status | `verify_worker.log_verdict` → `PipelineAuditLog.append`, publish·discard·이관/retention·dedup/retire 경계의 이벤트. 카드 상태 작성은 compile `markdown_page`/생성·부활·교체, verify `render_verification_text`/publish, `_execute_discard_exchange`, 수동 wiki-compile 및 자동 compile에 공통인 `_compile_locked`. dedup keeper fold·출처 patch는 이미지와 출처 증명을 바꿀 수 있다. 삭제 writer는 dedup loser, lifecycle retire/delete·prune, 휴지통 apply다. [렌더](../../memvane/wiki/compile/wiki_compile.py#L590) · [통과 stamp](../../memvane/wiki/verify/verification_stamp.py) · [폐기](../../memvane/wiki/verify/wiki_verify_worker.py#L926) · [수동 compile](../../memvane/wiki/compile/wiki_compile.py#L977) · [휴지통](../../memvane/wiki/lifecycle/wiki_trash_apply.py#L302) | 감사는 `review_reload`/ `verdict_proof`의 복구 및 진단·UI, retention. status는 verify·manual/reload·compile·dedup·supersession·lifecycle census와 삭제/휴지통 증명, UI list/detail와 action, recall/색인 신뢰 검사가 읽는다. `generated`와 `discarded`가 `verified` 증명으로 해석되지 않는 경계를 검사한다. [감사 조회](../../memvane/wiki/pipeline/review_reload.py#L499) · [검수](../../memvane/wiki/verify/wiki_verify_worker.py#L1071) · [신뢰](../../memvane/wiki/card/trust.py#L80) · [UI](../../memvane/ui/wiki_list_cards.py#L85) |

**시험 호출부.** CGC에서 publish/verify를 직접 호출하는 `test_review_rows`, `test_discard_transition`, `test_verify_repair_regressions`, `test_pipeline_store`, `test_pipeline_summary`, `test_single_rename_publish`, `test_retention`과, compile의 `test_review_reload`·`test_age_prune`·`test_superseded_revision`·`test_discard_revival_and_recovery`, lifecycle의 `test_wiki_auto_maintenance`·`test_lifecycle_retire_races`·`test_wiki_source_retire`, UI의 `test_wiki_verify_actions`·`test_wiki_api`·`test_wiki_discarded_ui`·`test_wiki_trash_empty`·`test_wiki_trash_isolation`, sync의 `test_sync_discard_intent_wake`·`test_sync_publish_held_wake`를 확인했다. 유료 진입 경계는 verify `test_wiki_verify_worker`, compile `test_compile_loop_110`·`test_checkout_fingerprints`, engines `test_adapter_entry`·`test_adapter_effort`·`test_adapter_isolation`이 사용한다. 이 호출부는 제품 writer 인벤토리에서 제외한다. 아래 회귀 계획에서 writer 실출력을 만드는 fixture만 판정 입력으로 가져온다.

**유료 진입 CGC 대조.** 이 worktree와 `v1.1.16^{commit}`에서 직접 호출 결과가 같다. `track_paid_attempt`는 `execution._start_paid_attempt`(368), `call_paid`(401), `complete_attempt`(411)가 직접 호출한다. `engines.api.call_paid`의 제품 호출은 verify `_paid_verdict`(638), compile `_attempts`(135), `split_over_budget`(299)다. 시험 호출은 `test_adapter_effort.test_r3_claude_quota_keeps_token_refresh_and_releases_on_account_change`의 네 호출이다. `engines.execution`의 import는 `engines.api`와 `extractors.lib`가 사용한다. [진입 writer](../../memvane/wiki/engines/execution.py#L353) · [검수](../../memvane/wiki/verify/wiki_verify_worker.py#L638) · [추출](../../memvane/wiki/compile/job_extraction.py#L135) · [split](../../memvane/wiki/compile/job_extraction.py#L299)

**paid-attempt reader와 writer.** `call_paid`만 `note_transport_failure` 및 `clear_transport_failures`를 호출한다. `provider_attempt_allowed`의 두 확인이 중복 probe 기록을 쓰고, `_new_quota_work`·`_duplicate_probe_refresh_ids`는 `_quota_duplicate`를 읽는다. `job_provider_availability`는 `transport_job_wait`의 대기를 compile `_claim_order`, verify `eligible`, `_count_available_jobs`에 전달한다. `has_waiting_work`는 `selected_execution._quota_work`와 `_claim_order`가 읽는다. `maintain`의 `_obsolete_progress`는 source/verify 행 생존·종결을 보며 slot을 정리한다. 완료 호출은 verify `_obtain_verdict`, compile `complete_extraction`과 `split_over_budget`에서 온다. `test_wiki_verify_worker`·`test_compile_loop_110`·`test_checkout_fingerprints`가 transport lookup과 원장을 검사한다. [원장](../../memvane/wiki/pipeline/decisions.py#L254) · [중복·대기](../../memvane/wiki/pipeline/decisions.py#L397) · [보존](../../memvane/wiki/pipeline/retention.py#L500)

### 업그레이드 입력의 writer·reader

- 기존 JSONL은 `migrate`·`v1_reviews`·`v1_verdicts`·`import_v1_ledgers`가 이관한다. SQLite는 1.1.17이 기존 `verify_jobs`·generation·intent·`suppressions`를 읽고 미정산 작업을 복구한다. 정확한 현재 세대·원문과 결속된 판정만 소급 후보로 쓴다(C09–C11, C24–C27, C30, R12). [JSONL 이관](../../memvane/wiki/pipeline/migrate.py#L136) · [SQLite 분류](../../memvane/wiki/pipeline/review_reload.py#L414)
- `paid_attempt` 제품 writer가 있는 출시 태그는 `v1.1.16`이다(로컬 1.x 전 태그 소스 대조). `track_paid_attempt`가 진입·결과·완료 삭제를, `note_transport_failure`가 JSON 전체와 backoff를, `_remember_duplicate_probe`가 quota 표시를, `clear_transport_failures`가 due 해제를 쓴다. `maintain → _obsolete_progress`가 종결·부재 행을 정리한다. reader도 현 CGC의 아래 인벤토리와 같다. 이 writer가 남긴 기존 행은 1.1.17의 진입 전에 정규화한다.

## 설계

### 예약과 연속 판정

1. **게시 세대의 첫 판정임을 증명한 review를 J1로 인정한다.** 신규 생성·부활에서 `publish_first_card`가 넣은 review의 실제 `jobId`를 기존 publish generation JSON의 `initialReviewJobId`에 기록한다. 검수를 끈 채 게시했다면 기존 `reviewState='unreviewed_disabled'`와 정확한 카드 SHA·revision digest가 최초 미검수의 증명이다. 이 증명과 현재 세대에 남은 검수 기록을 함께 확인하고, 기존 reconcile `queue`나 이미 승인된 수동 writer가 실제 첫 행을 넣을 때 같은 트랜잭션에서 그 ID를 한 번 연결한다. 두 경로는 같은 조건을 사용한다. `unreviewed_disabled`는 게시 시점의 증명이다. 업데이트 입력에서 검수 이력이 유실된 세대는 이력 불명으로 다룬다. 연결된 행이 아래 미실행 증명으로 유료 진입 0회 환경 소진으로 확정되면, 기존 환경 복구 reconcile이 후속 일반 review를 넣는 트랜잭션에서 그 행으로 최초 ID를 옮긴다. `_verdict`가 없거나 마지막 응답이 127이라는 사실만으로 유료 진입 0회를 단정할 수 없다. 앞선 모든 시도의 진입·실패 내역과 terminal 사유로 검사하고, timeout·중단 등 청구 가능성이 남은 시도나 이력 소실이 있으면 넘겨주지 않는다. 출시 행의 bare 75·127과 요약만으로는 과거 시도를 입증하지 못한다(C30). 출시 writer가 `producing_engine_unavailable` 분기에서 두 claim 모두 후보를 만들지 않았음을 행과 claim 이력으로 증명할 수 있으면 기존 승계를 적용한다(C25). 기존 paid-attempt 기록은 실행 중 증거로 쓰고, 후속 127이나 키 변경이 앞선 청구 가능성을 지우지 않게 한다. 연결된 최초 행의 유료 진입 0회가 확정되면 `dropped/requeue_exhausted`와 같은 트랜잭션에서 기존 `verify_recheck` 영수증에 `initial_unpaid`를 쓴다. 대상·게시 origin·revision proof·기존 최초 행 ID·실패한 `engineEnvironment`와 전체 시도의 무과금 종료 요약을 묶는다. 이 쓰기가 성공해야 행을 닫는다. 복구가 늦어 terminal 행과 paid-attempt가 사라져도 명시적 영수증이 승계 증명이다. 환경 복구 시 기존 일반 reconcile 삽입과 최초 ID 변경, 영수증의 승계 완료를 한 트랜잭션에서 비교 후 갱신한다. 일치하는 영수증 하나는 한 행에만 승계되고, J2가 예약된 영수증과는 상태로 구분한다. 이미 증명된 후속 판정이나 경쟁 행이 있으면 그 행의 기존 처리가 우선한다. 게시가 끝나 실제 이미지와 일치하는 세대의 origin·revision·연결 ID가 맞아야 한다. 이전 판정, 다른 열린 verify 행, 경쟁하는 후속 행 또는 이미 J2를 예약·정산한 영수증이 있으면 예약하지 않는다. 시간·동일 바이트·trigger는 최초 판정의 증명이 될 수 없다. [비활성 생성 증명](../../memvane/wiki/pipeline/review_reload.py#L308) · [기존 reconcile 삽입](../../memvane/wiki/pipeline/review_reload.py#L598) · [호출 진입 증거](../../memvane/wiki/pipeline/decisions.py#L502)
2. **적격 J1 종결과 J2 예약을 한 트랜잭션으로 기록한다.** fresh한 J1의 유효한 `inconclusive`에 대해 현재 카드와 검수 입력을 증명하면 `done/kept`·J2·예약 영수증을 함께 쓴다. J1의 `negativeStreak`는 기존 호스트·소유·세대 증명이 허용할 때만 같은 tx에 기록한다. 첫 판정 당시 호스트 목록을 확인할 수 없거나 폐기를 지원하지 않는 호스트가 있어도, 동일 카드와 검수 입력을 증명할 수 있으면 J2를 예약한다. 같은 생성 pass에서는 J2를 claim하지 않는다. 다음 compile pass에서 정상 verify 예산을 받으며 backoff가 있으면 due 이후에 실행한다. 열린 J2만 있어도 기존 `laya-compile` wake·idle·backlog 판단에서 찾는다. 예약·claim·정산의 쓰기 성공을 확인하고 commit 후 wake가 빠지면 기존 owner가 원장으로 재발견한다.
3. **J2의 동등성 조건을 고정한다.** 대상의 canonical 경로, 같은 `publish:` origin·generation ID, 카드 SHA+inode와 canonical revision digest를 대조한다. **변경**은 자동 재검수에 다음 검수 입력의 동등성을 추가로 요구하는 것이다. 실제 선택한 verify engine, adapter의 종류·실행 모드(호스트 기본 선택 또는 명시 지정), adapter가 넘긴 정규화한 provider/model ID, 적용된 effort 또는 adapter가 선언한 effort 미지원 값, 검수 프롬프트 템플릿 해시, 유효 `maxSourceChars`, 실제 snapshot에서 원문별 전달 범위·절단 여부·전달 바이트 해시가 같아야 한다. 모델 ID는 adapter가 명시적으로 호출한 ID 기준이다. 모델을 호스트 기본값에 맡겨 `None`이거나 외부 adapter에서 관찰할 수 없으면 증명 불가로 종결한다(U3). 실제 호출 경계에서 J1 입력 증명을 raw 결과와 함께 기록한다. J2 유료 호출 직전과 raw 결과를 기록할 때 실제 실행 증명을 대조한다. 멈췄던 게시를 재개할 때는 이 실행 증명을 재사용한다. 설치 호스트 bundle fingerprint의 일치와 J1 행·streak의 연속성은 부정 판정의 폐기 자격에서 검사한다. 이 증명만 달라지거나 사라져도 같은 J2의 예약·환경 복구 대기·검수 실행·통과 게시를 유지한다. CLI 경로·바이너리 바이트·mtime, cooldown, quota, timeout은 동등성 해시에 넣지 않는다. CLI가 자동 업데이트돼도 나머지 조건이 같으면 J2를 이어간다. 다른 엔진이나 effort로 fallback하는 입력은 기존 J2의 허용 범위 밖이다. `verification_environment`와 기존 provider/backoff 키의 의미는 그대로다.
4. **J2 판정을 정산하고, 연속 부정의 폐기 자격은 별도로 확인한다.** `pass`는 raw 결과와 렌더를 먼저 J2 행에 저장하고 stamp·publish CAS 성공 또는 정확한 게시 복구 뒤 V를 정산한다. 이 게시에 J1의 행 생존이나 이전 호스트 fingerprint와의 일치는 필요하지 않다. 부정 판정은 기존 `inspect_negative_streak`·`_streak_matches_in_cur`·교환 직전 재확인을 따른다.
   - 같은 세대·proof·호스트에서 J1 행이 남고 다른 verify 행이 끼지 않아 `discard`를 충족하면 기존 교환으로 D를 정산한다.
   - 이전 호스트 fingerprint가 다르거나 J1 행·연속성이 사라져 `first_negative`가 되면 기존 `done/kept`로 G를 유지한다. 현재 호스트와 세대를 증명할 수 있으면 J2 ID를 기준으로 `negativeStreak.count=1`을 기록한다. 호스트 인벤토리나 교환 직전 호스트 동일성이 불확실하면 기존 kept 경로대로 streak 없이 G를 유지한다. 어느 경우든 새 J1을 만들거나 자동 J3를 예약하지 않는다. J2의 정산 영수증은 그 세대의 자동 예약을 닫는다.
   - 위와 달리 다른 writer가 실제로 카드·세대를 교체하거나 더 새 검수의 유료 처리·유효 판정이 우선하면 이전 J2의 중복 작업을 닫는다. 호출 없이 종결된 중간 행은 폐기 연속성은 끊어도 유효한 J2 판정을 막지 않는다.

   게시·폐기·보존 정산 전까지 기존 판정 proof가 유지된다. J2가 `done/kept`로 정산될 때에는 기존 kept writer로 J2 판정과 새 streak 또는 streak 없음, J2 종결·영수증을 함께 확정한다. 저장된 verdict나 이미 반영된 게시/교환을 복구할 때 유료 호출은 0회다. [기존 부정 정산](../../memvane/wiki/verify/wiki_verify_worker.py#L977) · [폐기 연속성 검사](../../memvane/wiki/pipeline/discard_exchange.py#L114) · [교환 직전 호스트 확인](../../memvane/wiki/verify/wiki_verify_worker.py#L958) · [경합 시 기존 kept 분기](../../memvane/wiki/verify/wiki_verify_worker.py#L891)

5. **유료 통과의 게시 보류는 기존 무과금 재개 계약을 따른다.** 유효한 raw `pass` 뒤 원문이 잠시 달라지거나 `source_unknown` 정산 재시도가 소진되면 동일 J2 행에 raw 결과를 두고 기존 영수증에 `publish_held` 사유를 기록한다. 기존 `resume_pass_publish`와 같은 freshness 판정, 판정 재사용 및 publish CAS를 사용하되 새 일반 행을 삽입하지 않는다. 같은 게시 origin·카드 이미지·원문 revision이 복원되고 현재 route·제외 정책과 게시 권한이 허용되면 기존 J2가 게시만 실행한다. 이미 검수한 입력의 호스트/모델 증명은 저장값을 쓰며, 게시 재개가 새 검수나 폐기 streak를 만들지 않는다. 다른 writer의 결과가 먼저 게시되거나 원래 이미지/세대가 교체되면 이 통과는 그 카드에 게시하지 않는다. 이 경우 J2를 종료한다. 보류 중에는 원문 갱신을 막거나 backoff 소진을 반복하지 않는다. 현 reconcile·wake는 기존 held-pass의 freshness 후보 조회에 이 영수증을 포함하고, 정확한 원문이 복원돼 게시할 수 있을 때에만 같은 J2를 깨운다. 원문이 돌아오지 않으면 게시 보류가 유지되며, 세대·이미지 교체나 원문 삭제가 확인되면 기존 refresh/retire 흐름이 우선한다. 부정 raw가 원문 변경으로 미정산된 경우에는 기존 계약처럼 판정 근거를 보존하고, 원문 복원만으로 유료 호출이나 `discarded` 전환을 재개하지 않는다. [기존 원문 변경 처리](../../memvane/wiki/verify/wiki_verify_worker.py#L783) · [기존 통과 재개 분류](../../memvane/wiki/pipeline/review_reload.py#L446) · [held-pass wake](../../memvane/sync/product_sync_worker.py#L1684)

   **검수기가 일시적으로 없어서 유료 진입 0회로 끝난 J2는 환경이 복구되면 같은 행을 재개한다.** 내장 CLI 미실행 127 소진과 기존 `extractor_unavailable`·`producing_engine_unavailable` 종료에서 A27과 같은 전체 시도의 증명을 요구한다. 실제 진입 뒤 미실행 표식을 승인하면 그 진입만 원장에 무과금으로 확정한다. 후보가 없어 호출 경계에 도달하지 않은 경우에는 진입 없음으로 기록한다. 증명 없는 75·127은 이 대기나 대체 엔진 경로에 넣지 않고 아래 슬롯 제한으로 처리한다(E4). 확인된 사전 admission 75는 CLI 부재와 구별해 기존 자원 대기를 유지한다(B45). 기존 검수 행을 `deferred`로 전환해 claim을 해제하고 `verify_recheck` 영수증에 `engine_unavailable` 대기, 실패 환경과 무과금 종료 요약을 저장한다. 기존 `verification_environment`와 실행기 가용 여부를 같은 실행 문맥에서 관측한다. 127이 확인한 실행 불가 환경과 실행 가능한 환경은 구분한다. 대기 중 같은 환경이나 실행 불가 환경에서는 claim·wake 요청·재개 기록을 추가하지 않는다. 기존 `offeredEnvironment`는 sync wake 힌트의 중복을 막는다. verify worker가 claim 직전 자신의 실행 환경을 다시 관측하고, 제안과 일치하는 실행 가능한 미시도 환경에서만 같은 J2를 한 번 재개한다. 실행 문맥이 다르면 제안을 소진시키지 않고 claim 없이 놓아준다. 나중에 일치하는 실제 worker가 실행할 수 있다. 실제 worker에서 관측한 환경만 시도 집합에 기록하고 같은 J2의 실행 예약과 한 트랜잭션에서 확정한다. 이전 환경으로 돌아오는 경우도 막기 위해 시도 집합을 영수증에 보존한다. 현 reconcile·wake·backlog는 이 조건에 맞는 행만 실행할 작업으로 세며, 같은 세대·원문·검수 입력과 기존 claim 조건을 다시 확인한다. 이전 호스트 fingerprint만 달라지면 이 재개를 유지한다. 시각·PID·다시 켠 pass 횟수는 환경 값에 들어가지 않는다. 환경 관측 해시는 재개 조건에만 쓰고 3번의 검수 입력 동등성 해시나 기존 paid-attempt 키를 바꾸지 않는다. 다시 127로 소진되면 시도한 환경 기록을 남겨 대기한다. 유료 진입이 한 번이라도 있었거나 가능성을 배제할 수 없으면 이 환경별 재개를 사용하지 않는다. [환경 식별](../../memvane/wiki/verify/wiki_verify_worker.py#L116) · [기존 환경 재개](../../memvane/wiki/pipeline/verify_queue.py#L45)

   **나머지 미정산 J2는 같은 종료 writer로 닫는다.** 유료 진입 0회를 증명할 수 없는 검수기 미실행 종료, invalid output, 전송·정산·dead-claim 소진, 검수 입력·소유 증명 상실, 교환 실패에서 게시를 보류할 수 있는 유료 통과 조건이 성립하지 않으면 J2를 `done/auto_reverify_stopped`로 닫고 같은 트랜잭션에서 영수증에 종료 사유를 남긴다. 환경 복구 대기·게시 보류·미정산 종료 모두 J1의 `verify_verdict`, 세대별 `verify_proof`와 streak를 유지한다. 일반 review의 halted 쓰기, `_finish_non_verdict`, `_persist_paid_verdict`, 미지원 discard abort의 kept proof, raw pass의 조기 슬롯 갱신은 이 J2 경로에서 호출하지 않는다. 감사에는 정산 전 J2의 raw verdict나 기존 복구 분기가 읽는 result를 내보내지 않는다. `auto_reverify_stopped`는 출시 retention의 판정 승격과 현재 reconcile의 판정 및 `unpaid_close` 분류에서 제외된다. 현재 reconcile은 동일 세대·proof의 영수증을 먼저 읽고 새 일반 review(J3) 삽입을 차단한다. 일반 review의 기존 `requeue_exhausted` 재분류는 유지한다.
6. **저장된 raw 판정은 claim 소진 뒤 한 번 더 무과금으로 정산한다.** 카드 intent 복구가 먼저다. 현 구현에서 최초 게시 연결이 있는 J1이 raw `inconclusive`를 저장했거나 J2가 유효한 raw 판정을 저장했고, 해당 결과가 현재 입력과 일치하면, 네 번째 dead claim 뒤 기존 `_drop_exhausted_claims` 대신 동일 행을 마지막 정산 전용으로 재청구한다. 기존 `attempt_count`에 다섯 번째 claim을 기록하고 adapter 실행을 건너뛴다. J1 `inconclusive`는 2번의 예약 트랜잭션, J2는 4번의 정산을 사용한다. 다섯 번째 정산 전용 claim은 한 번만 허용한다. 중단되거나 `refresh_unresolved`·`card_unreadable`·`source_policy_incompatible`로 일반 `queued`를 반환해도 다시 claim 이력을 열지 않는다. 복구할 게시·교환이 없으면 사유를 영수증에 확정한다. 5번의 유효 `pass` 원문 복원 대기는 별도의 무과금 게시 재개로 유지한다. J1이 같은 세대에 묶인 raw `inconclusive`면 `done/kept`·그 판정의 proof·미정산 사유를 한 트랜잭션에 보존한다. 이 종료에서는 streak를 확정하거나 J2를 예약하지 않는다. J2는 5번의 게시 보류 조건이나 미정산 종료 조건을 적용한다. raw 판정이 없는 소진은 마지막 정산 전용 claim 대상에서 빠진다.
7. **같은 입력의 연속 실행을 차단한다.** J1→J2 키는 대상·게시 origin·proof·J1 ID다. 활성 J2는 저장된 같은 job/attempt 키와 기존 전송 backoff를 쓰며, 일시 I/O·intent 복구에 due가 없으면 유계 정산 일정(30/120/600초)을 적용한다. 원문 변경·삭제는 기존 refresh/retire가 처리한다. 게시 보류에서는 기존 J2의 저장된 통과만 재사용한다. 환경 복구 대기는 외부에서 실행 조건이 바뀐 경우에만 5번의 재개를 사용한다. 동일 입력에서는 관측·대기만 하고 새 wake나 검수를 만들지 않는다. 실제 종료한 예약은 원문이나 환경을 복원해도 다시 큐잉하지 않는다. 원장 쓰기 자체가 불가하면 결과를 보고하지 못하므로 owner의 I/O 복구 후 정산한다. 정상 기회에는 J1·J2 두 번의 판정이 있다. J2의 유효 판정이 정산되면 같은 세대의 환경 제안을 끝낸다. 호스트가 바뀌거나 J2가 새 streak의 count=1이 된 뒤에도 제안 이력과 종결 영수증은 남아 추가 자동 검수의 근거가 생기지 않는다. 실패 복구·새 세대까지 포함한 카드 전체의 유료 호출 상한은 두지 않는다.

### 전송 실패와 중단의 진입 제한

- **유료 진입은 같은 `paid_attempt` writer로 제한한다.** 일반 review·replace, 일반 J2, 소급 J1/J2, compile 추출과 split에 적용한다. `track_paid_attempt`가 같은 key·proof의 기존 JSON에서 `interrupted`를 구간별 미정산 진입 수 `segmentEntries`로 대체한다. 원장 행과 현재 claim을 비교해 최대 두 진입을 한 칸씩 예약하고, 커밋 성공을 확인한 뒤 호출한다. 이미 두 칸이면 `paid_attempt_stalled`로 종료한다. raw나 체크포인트가 확정된 작업은 기존 무과금 정산을 먼저 시도한다. claim 반환·시간 경과·호스트 변경은 카운터를 유지한다.
- **확인된 무과금 또는 별도 quota 결과는 현재 진입만 되돌린다.** provider 사전 gate·admit 거절은 슬롯을 쓰지 않는다. 아래 미실행 증명이 있는 `resource_deferred` 또는 127은 해당 claim의 예약 한 칸만 돌려준다. 앞선 미기록 진입은 유지한다. 증명 없는 75·127은 잠재 유료 응답 실패로 분류해 그 슬롯을 유지하고, 같은 구간에 슬롯이 하나 남았으면 한 번 더 시도한다. 미실행이 증명되지 않은 결과로 두 슬롯이 차면 다음 adapter 진입 없이 E4로 닫고 미실행을 확인할 수 없었다고 기록한다. 이 분류는 기존 75 대기·127 fallback·전송 구간 초기화·quota 표식 해석보다 먼저 적용한다. quota 슬롯 반환 및 provider gate 갱신은 worker가 직접 관측했거나 실제 argv로 신원을 확인한 내장 adapter가 현재 호출의 공급자 거절 증거로 생성한 정형 결과에만 허용한다. custom adapter의 `_providerLimit`·배너·갱신된 `resetAt`은 잠재 유료 실패로 세고 이미 예약한 슬롯과 전송 구간, provider gate를 유지한다(R30Q). 인정된 결과는 gate와 같은 tx에서 현재 슬롯만 반환하고 별도 probe로 센다. 중단 뒤 복구에서 결과 분류가 불명하면 예약은 잠재 유료 진입으로 남긴다. 같은 claim의 중복 반환, 늦은 구 claim의 결과, 현재 job·proof와 맞지 않는 결과는 진입 카운터를 바꾸지 못한다.
- **새 구간은 기존 transport writer의 실패 기록으로만 연다.** 현재 claim의 실제 전송 실패를 `transport.count`에 한 번 반영하는 트랜잭션에서만 `segmentEntries`를 초기화한다. 네 번째 전송 실패는 같은 트랜잭션에서 terminal을 확정한다. 검수는 현재 raw 판정을 확정한 뒤 정리한다. Compile 추출의 카운터는 같은 입력의 응답 재추출 자격이 닫히고 원본 행의 게시 또는 실패 정산이 확인될 때까지 보존한다. 결과 저장 전의 예외, 실패 기록의 rollback, 다른 작업 성공에 따른 자기 행 due 해제, 독립 quota·자원 gate의 해제는 이전 슬롯을 지우지 못한다. 취소된 옛 행의 결과를 다른 행의 proof로 옮기지 않는다.
- **한 행의 비용 증명은 다른 엔진·proof 키로 옮겨 초기화하지 않는다.** 일반 J2와 소급 J2는 이미 정해진 검수 입력을 쓴다. 소급 J1은 adapter가 실제로 진입하기 전에 영수증에 엔진·proof 키를 결속한다. 전체 진입이 0회 유료였다고 증명되는 CLI 부재만 기존 무과금 환경 복구를 따른다. 청구 가능 진입이나 직접 quota probe가 있으면 남은 진입은 같은 키로만 허용한다. 새 설정·원문 또는 청구 가능 진입 뒤 대체 엔진만 가용한 상태에서는 기존 불일치·미정산 처리를 쓰며 같은 행을 새 키로 재개하지 않는다(R28). 예약 전 중단, 소진, 증명 없는 실행 실패를 새 자동 행으로 승계하지 않는다.

#### 무과금 미실행 증명

- **worker가 adapter의 spawn 전 실패를 관측한 경우.** 등록된 후보가 없어 호출 경계에 들어가지 않았거나 사전 gate에서 거절되면 예약 슬롯이 없다. 슬롯을 예약한 뒤에는 worker의 실행 계층이 자기 adapter child를 띄우기 전에 관측한 `ResourceDeferred` 또는 실제 spawn의 `FileNotFoundError`만 타입 있는 미실행 결과로 넘긴다. 예외의 단계가 불명하거나 child가 시작된 뒤면 이 결과를 만들지 않는다. 이 경우 adapter가 시작되지 않았으므로 child stdout이나 adapter 종류에 의존하지 않는다(B46).
- **adapter 프로세스가 시작된 경우.** 제품 planner가 현재 worker의 번들에서 선택한 내장 adapter이며, 실제로 실행한 argv가 같은 engine의 `builtin_adapter_argv(engine)`와 일치할 때만 그 프로세스의 표식을 읽는다. 설정의 엔진 이름·사용자 argv·payload의 `capabilityDeclared`만으로는 신원을 인정하지 않는다. 허용하는 stdout은 내장 adapter가 직접 생성한 단일 JSON `{"_notStarted":{"version":1,"reason":"cli_absent"}}` 또는 reason이 `admission`인 같은 형식이다. 현재 호출이 소유한 stdout 전체를 작은 크기 한도로 읽고 형식과 버전·원인·종료 코드 쌍(`cli_absent`/127, `admission`/75)을 모두 확인한다. stderr, 감사 로그, CLI·모델 stdout, custom adapter의 모방 표식, 예상과 다른 번들의 표식이나 단독 종료 코드는 받지 않는다.
- **표식은 내장 adapter 호출 전체에서 CLI spawn이 0회라야 발행한다.** Claude·Codex·Hermes가 공유하는 `lib.run_adapter`에서 CLI 탐색 실패, spawn 전 실행 파일 소실·변경, `provider/provider_popen`의 spawn 전 admission 거절을 타입으로 받는다. `provider_lease_invalid`도 spawn 전으로 확인되면 해당한다. CLI child가 한 번이라도 시작했거나 시작 여부가 불명이면 이후 effort fallback의 spawn 전 실패, child가 돌려준 75·127, child 출력에 같은 JSON이 들어 있는 경우에도 표식을 내지 않는다. 내장 adapter의 정상 판정 JSON은 기존 경로를 쓴다. [내장 조립](../../memvane/wiki/engines/extractors/lib.py#L642) · [spawn과 admission](../../memvane/wiki/engines/extractors/lib.py#L454) · [worker의 실행 전 예외](../../memvane/wiki/engines/execution.py#L79)
- **실행 분류는 현재 job·claim에 한 번만 결속한다.** 검증된 결과의 출처와 원인만 기존 paid-attempt 진입 결과에 기록한다. 슬롯 반환은 이 기록과 같은 비교 갱신으로 커밋한다. 최초 연결 일반 J1도 이 분류를 기존 무과금 증명의 입력으로 쓰고, 전체 진입의 무과금 결론은 기존 `verify_recheck` 영수증에 남긴다. 현재 worker는 구 adapter의 bare 75·127을 이 증명으로 승격하지 않는다. 이 분류를 일반 검수·추출·split에서 함께 사용한다.

### 일반 검수·compile의 유료 재진입 수정

**1.1.17에 일반 경로를 포함한다.** `main@33a94ad9`와 `v1.1.16`은 같은 writer를 쓴다. 성공 응답 뒤 raw·체크포인트·카드 쓰기 전에 예외가 나면 verify `finally` 또는 source `remaining`이 같은 행을 반환한다. 다음 시도의 spawn 전 75가 직전 `interrupted`를 삭제하면 같은 키로 다시 청구 가능하다. 일반 verify의 `claim_lost` 및 source의 정상 반환도 dead-claim 회수 횟수로 보호되지 않는다. compile의 split도 같은 writer를 호출한다. [verify 반환](../../memvane/wiki/verify/wiki_verify_worker.py#L1279) · [claim_lost](../../memvane/wiki/verify/wiki_verify_worker.py#L1036) · [source 반환](../../memvane/wiki/compile/wiki_compile_worker.py#L1877) · [split](../../memvane/wiki/compile/job_extraction.py#L281)

- **카운터 전이는 `track_paid_attempt` 한 곳에서 결정한다.** 호출 직전 진입을 쓰고 현재 claim/예약 표식의 결과만 한 번 인정한다. 직접 spawn 전 예외 또는 번들 신원과 구조화 미실행 결과는 해당 진입 1만 뺀다. 입증된 공급자 quota 결과는 현재 슬롯만 별도 probe로 확정한다. 활성 추출의 슬롯은 누적하고, 실제 transport 실패를 확정한 tx에서만 다음 구간을 연다. 검수 raw 저장 및 compile 종결에서는 기존 완료/정리 경로를 사용한다. 후자는 기존 `note_transport_failure` writer에서 같은 예약을 확인하고 실패 누적과 카운터 초기화를 함께 기록한다. 다른 비종결 유료 실패·증명 없는 75/127·예외·`claim_lost`는 이전 진입을 유지한다. 두 슬롯을 다 쓰면 현재 경로의 기존 stalled·정산·split fallback을 사용한다. 진입/반환 쓰기에 실패하면 예약을 되돌렸다고 가정하지 않는다. verify·compile·split에 별도 카운터나 스키마를 추가하지 않는다.
- **일반 compile도 첫 카드 writer 전에 응답을 체크포인트한다.** 기존 `FrozenWork.prepare`·`remember_split`·`write_sibling`과 `backfill_checkpoints` 저장 형식을 재사용한다. 일반 행의 binding은 실제 source job ID·선택 route·원문 revision·선택 engine/유료 proof를 포함한다. 목록의 작업을 읽을 때 source ID·route·revision으로 같은 checkpoint를 찾아 저장된 engine/응답 digest를 확인한다. 위키에 쓰기 전에 검사한 응답과 진행 상태를 현재 claim으로 커밋한다. 응답 저장을 유료 추출 단계의 완료로 보되 `complete_attempt`로 진입 기록을 지우는 시점은 원본 행의 정상 게시 또는 실패 정산 이후다. 이때까지 현재 구간에 사용한 슬롯과 `transport.count`를 보존한다. 다음 pass는 추출부터 들어가지 않고 저장된 응답에서 완료된 형제·카드 intent를 복구하고 남은 writer만 실행한다. 응답을 한 번 저장하면 정상 보존 반환 뒤에도 같은 답으로 남은 게시만 끝낼 수 있다. 일반 verify의 raw 선저장·게시 재개에는 같은 원칙을 적용한다. [compile 진입과 완료](../../memvane/wiki/compile/wiki_compile_worker.py#L1010) · [기존 응답 저장](../../memvane/wiki/compile/backfill_work.py#L117)
- **보존 반환은 같은 revision의 게시만 다시 실행한다.** discard 대기는 intent가 끝난 뒤, 일시 writer 거부는 기존 writer 재시도와 같은 카드 소유 조건을 통과한 뒤, split/over-budget 보존은 claim과 원문 freshness를 다시 확인한 뒤 저장 응답으로 마무리한다(P16–P18). 이번 pass에 준비가 되지 않으면 기존 의존성·보존 사유로 표시한다. 보존만으로 `paid_attempt_stalled`·refresh 완료를 기록하지 않는다. 확정된 거절은 아래 분류와 정산을 적용한다. 실제 writer 완료 뒤에만 해당 revision의 정상 refresh를 정산한다. 원문 교체가 확정되면 이전 응답으로 게시하지 않는다. 정리 writer는 열린 source 행의 checkpoint를 삭제하지 않는다. 소유 행 종결 또는 proof 대체가 확인된 뒤에만 정리한다. checkpoint의 저장 실패·상한 초과·검증 실패는 게시 전에 표면화하고, 승인된 응답과 슬롯을 조용히 버리거나 같은 키를 새 유료 구간으로 초기화하지 않는다(P07, P20). [기존 보존 분기](../../memvane/wiki/compile/wiki_compile_worker.py#L1274) · [보존 정리](../../memvane/wiki/pipeline/retention.py#L202)
- **split은 저장된 추출 응답의 분할 계획 하나로 진행한다.** 처음 합법적인 over-budget 요구가 나타날 때 파티션과 키를 같은 checkpoint에 결속한다. 첫 writer가 보류돼 다음 pass에서 처음 split이 필요해져도 그 계획을 사용할 수 있다. 같은 source job·revision·route의 분할 기회는 한 번이다. 잠재 유료 split 진입 여부를 응답 이미지와 별도로 checkpoint의 진행 상태에 보존한다. generation 응답을 무효화해도 이미 청구 가능했던 분할 기회는 돌아오지 않는다. 이전 응답의 split 답은 새 partition에 재사용하지 않는다. 분할 응답 자체가 거절되거나 이미 분할 기회를 썼으면 기존 원본 후보를 사용한다. 원본 fallback도 응답 때문에 거절됐을 때 아래 generation 응답 무효화를 적용한다(P25). 직접 사전 gate나 미실행이 증명된 진입에서는 기존 대기·예산과 같은 계획으로 진행할 수 있다. 실제 진입은 기존 paid-attempt에 예약하고, 정상 split 또는 실패의 결과를 확인할 수 있으면 현재 claim·proof에 결속하여 카드 쓰기와 재개 freshness 확인 전에 checkpoint에 저장한다. 이후 보존·재시작은 그 결과를 재사용한다. 응답이 저장되지 않은 잠재 유료 진입은 반복 분할하지 않고 기존 원본 fallback을 사용한다. fallback 쓰기가 보존을 반환하면 같은 원본 후보로 게시만 이어간다. 다른 파티션으로 새 호출을 열거나 말단 쓰기 실패가 split 성공을 지운 것으로 보지 않는다(P09–P12, P18). [기존 한 번의 분할과 원본 fallback](../../memvane/wiki/compile/job_extraction.py#L281)
- **업데이트 입력은 최초 청구 전에 한 번 정규화한다.** 카드 게시/교환과 저장된 raw·체크포인트는 기존 복구를 먼저 따른다. 레거시 terminal과 `transport.count/due`는 유지한다. 같은 proof에 `segmentEntries`가 없으면 `entered=true`와 `interrupted=true`가 함께 남았을 때 2, `entered=true`만 남았을 때 1, 나머지는 0으로 시작한다. `attempts`는 75·127·quota로 결과를 기록한 진입까지 누적하므로 슬롯에 사용하지 않는다. 이전 writer가 삭제한 과거 중단 흔적은 복원할 수 없다. 흔적이 없는 활성 키는 남은 구간에 최대 2회 추가 진입할 수 있으며, 업그레이드 후의 상한은 유지된다. 0슬롯 정규화는 과거 전체 무과금의 증명이 아니므로 A27/C30의 첫 판정 승계에는 쓰지 않는다. 종류·버전·job/proof를 확인한 정규화와 첫 진입을 같은 tx로 처리한다. 남은 슬롯이 없거나 terminal인 작업은 원본·카드를 유지하고 저장 결과로 정산할 수 있을 때만 무과금 재개한다(P13–P14, P19). [이전 형식](../../memvane/wiki/pipeline/decisions.py#L502)
- **같은 입력의 전송·중단 포함 최대값.** 한 key·proof에는 완료된 전송 실패 세 번과 마지막 구간 한 번, 각 구간 2회로 최대 8회다. 저장되지 않은 응답과 확인된 미실행 결과가 교대할 때는 전송 구간이 진행되지 않아 최대 2회다. 공급자 probe는 소급 계산과 같이 별도 센다. 키의 단위와 행 전체의 최대는 아래와 같다.

| 경로 | 키의 범위 | 같은 입력의 행 전체 최대 |
| --- | --- | --- |
| 일반 verify | job ID·엔진과 카드/원문 proof. 고정 설정에서 선택 엔진 1개, 키당 8회 | `review/replace` 행당 8회 |
| compile 추출 | source job ID·`generation`·엔진·원문/route proof. 키당 8회 | 지정 엔진은 8회, 미확인 호스트의 기존 최대 3개 후보는 합계 최대 24회 |
| compile split | 같은 source job ID·선택 엔진·고정 `split:<partition>`·원문/route proof. 공통 writer는 최대 8회까지 표현하지만 제품 분할 계획은 잠재 유료 진입 1회 | 응답 무효화 후에도 같은 revision/route의 source 행당 최대 1회 |
| compile 카드 writer | 저장 응답 digest와 미완료 형제 키당 판정에 도달했을 수 있는 실행 최대 4회. 사전 보류가 증명된 실행은 이 수에 포함하지 않는다. | 남은 형제 키 수 `S`에 대해 최대 `4S`회 |
| 카드 writer의 dedup judge | 새 페이지 writer의 시도당 `D`회, 형제 키당 최초 포함 `4D`회, 재시도 증분 `3D`회 | 최초 포함 `4DS`회, 재시도 증분 `3DS`회의 잠재 유료 adapter 진입 |

`D`는 고정 설정의 `dedupPairsPerCompile`(기본 1, judge 비활성 시 0)이다. writer는 새 페이지에서만 judge를 실행하며, 후보 쌍마다 adapter에 최대 한 번 진입한다. `S`는 해당 source 행에서 처리할 미완료 writer 키 수다. 한 저장 응답의 일반 게시에서는 `S ≤ cardsPerSource`다. split과 응답 교체가 있으면 기존 분할·추출 규칙에서 허용한 새 형제 키도 합산하고, 완료된 형제나 같은 checkpoint를 재생한 키를 중복 계산하지 않는다. 읽기 전용 후보 검사는 judge를 실행하지 않는다. [writer의 쌍 예산](../../memvane/wiki/compile/wiki_compile.py#L834) · [새 페이지 호출](../../memvane/wiki/compile/wiki_compile.py#L1267) · [쌍당 엔진 선택](../../memvane/wiki/dedup/wiki_dedup_judge.py#L137) · [adapter 실행](../../memvane/wiki/dedup/wiki_dedup_judge.py#L236)

새 원문 revision·카드 세대·검수 설정 변경은 각각 기존 작업 정체성 규칙을 따른다. 표의 추출·split·writer 내 judge 비용은 경로별 adapter 진입을 센 값이다. 후속 verify·dedup scan을 합친 카드 예산은 없다. 제품 키가 없는 직접 호출을 SQLite source 행당 계산에 넣지 않는다.

#### Writer 거절 분류와 응답 교체

| 분류 | 실제 writer의 근거 | checkpoint와 정산 |
| --- | --- | --- |
| 일시 — 작성 의존성 | 내장 writer가 잠금 획득 단계에서 따로 확인한 실패, `discard_intent_pending`, capacity·보류된 over-budget, source/checkout 일시 불명, `deferred/pipeline_migration_pending`·`deferred/pending_refresh_unknown` | source 행·checkpoint를 유지하고 기존 의존성 해소 뒤 같은 writer만 재개한다. 안전한 route와 freshness가 확인된 경우에만 게시한다. 추가 유료 추출·split 0회(P16–P18, P28). |
| 일시 — 관리 경로 | `safe_managed_dir` 또는 `compile_dir(root)` 검사가 반환한 `unsafe_managed_path`·`unsafe_compile_path`. 경로가 루트 밖을 가리키거나 관리 디렉터리로 확인되지 않는 등 현재 파일시스템 상태에서 발생한다. | 같은 source 행·checkpoint·refresh pending을 보존한다. 기존 wake에서 경로만 재확인하며, 안전한 관리 경로가 복구되면 같은 응답으로 writer만 재개한다(P23, P26–P27). |
| 구조화된 쓰기 실패 | `write-failed/replacement_render_failed`, `write-failed/history_row_incompatible`, 사유 없는 정형 `write-failed`, 잠금 획득 실패인지 구분할 수 없는 `card_write_lock_unavailable` | 기존 publish·교환 intent를 먼저 복구한다. 남은 경우 같은 응답을 아래 유한 일정에서 재실행하고, 소진하면 해당 revision을 `writer_write_failed`로 실패 정산한다. 실제 정형 사유를 진단에 남긴다(P29, P33). |
| 구조화되지 않은 writer 실패 | 유효한 writer 결과 없이 종료 코드가 0이 아님, 잘린 JSON·파싱 오류·인식할 수 없는 응답, 실행 예외에 결과가 없음 | 이전 publish/queue 효과를 확인한 뒤 같은 응답을 아래 유한 일정에서 재실행한다. 소진하면 `writer_process_failed`로 실패 정산한다. 새 추출·split은 열지 않는다(P30–P31). |
| 영구 — 현재 정책 기준 | `secret_like`, `source_folder_excluded`, `target_source_folder_excluded` | 기존 정책 사유를 기록하고 동일 revision의 실패로 정산한다. 재추출 0회. |
| 응답 결정적 | 같은 설정과 신뢰 경계에서 실제 `lint_candidate`가 반환한 `missing_title`, `missing_summary`, `transcript_like`, `too_many_lines`, 후보 경로·제목에서 재현되는 `unsafe_target_path`. 같은 응답의 실패 원인이 후보와 무관한 루트 소유권·파일시스템 상태면 일시 관리 경로 분류를 사용한다. | 그 응답의 checkpoint를 무효화하고 같은 키의 현재 구간에 남은 추출 슬롯만 쓴다. 슬롯을 모두 쓰면 `writer_response_rejected`로 해당 revision을 실패 정산한다(P21–P22, P24–P25). |

분류는 현재 child의 정형 `action/reason/findings`와 worker가 직접 관측한 조건에 따른다. `compile_candidate`가 종료 코드만으로 결과를 버리기 전에 허용된 경로·지연·쓰기 실패 결과를 읽는다. 구조화되지 않은 실패는 경로 대기나 응답 무효화를 실행할 근거로 쓰지 않는다. `secret_like`와 경로 안전 위반은 기존 쓰기 차단을 유지하고 건수와 코드만 노출한다. [writer stdout 처리](../../memvane/wiki/compile/wiki_compile_worker.py#L546) · [거절 집계](../../memvane/wiki/compile/wiki_compile_worker.py#L1089) · [lint](../../memvane/wiki/compile/wiki_compile.py#L461) · [compile 경로 검사](../../memvane/wiki/compile/wiki_compile.py#L1214)

- **관리 경로를 복구할 때까지 설치 owner의 compile wake 하나를 유지한다.** 자동 재확인은 최초 관측 이후 300초 간격으로 기존 설치 측 `laya-compile` wake의 due를 사용한다. unsafe 경로에서는 읽기 전용 경계 검사만 수행하며, 카드 writer·compile 원장 쓰기·source claim·정산·추출·split 진입은 모두 0회다. SQLite를 안전하게 열 수 없어도 프로젝트 밖의 기존 wake와 진단으로 `compile_paths_unavailable`을 전달한다. 이 결과는 owner/dispatch의 명시적 환경 대기로 처리해 일반 retry cap·missing-target 삭제에 소비하지 않는다. 같은 입력의 자동 wake 재요청과 owner 재시작은 due를 유지한다. 같은 작업에 대한 명시적 수동 요청은 기존 `laya-compile` wake의 due를 `pull_due=True`로 즉시 당겨 owner가 읽기 전용 경로 검사를 하게 하며, 복구가 확인되면 기존 응답의 writer를 재개한다(P32). [수동 wake](../../memvane/runtime/runtime_work.py#L700) 경로 오너와 안전한 디렉터리가 복원되면 기존 run lock과 source ID·revision·route·checkpoint를 다시 확인하고, 저장된 답의 미완료 writer를 이어서 실행한다. 설치된 프로젝트 자체의 삭제나 route 교체는 기존 소유권 규칙을 따른다. 두 경로 거절은 첫 유료 판단 전에 반환된다. 프로젝트 원장이 차단된 사이에는 설치 측 보류 기록으로 다음 확인 시각만 유지하고, 그 기록을 게시나 유료 진입의 증거로 사용하지 않는다. 대시보드와 wake 진단에는 「위키 또는 compile 경로 복구 대기. 프로젝트 안의 관리 디렉터리를 복원하고 다시 요청하면 저장된 응답으로 재개합니다」와 다음 확인 시각을 표시한다. 외부를 가리키는 실제 타깃과 원문·응답은 기록하지 않는다(P23, P26–P27). [owner 전달](../../memvane/wiki/compile/selected_execution.py#L174) · [wake 일정](../../memvane/runtime/runtime_wake_policy.py#L158) · [작성기 진단](../../memvane/ui/wake_details.py#L70)
- **판정에 도달했을 수 있는 writer 실행은 형제 키마다 최초 포함 네 번이다.** 같은 source job·revision·route·응답 digest와 미완료 형제 키에 최초 시도와 각 실패 뒤 30·120·600초 간격의 재시도 3회를 둔다. 매번 현재 claim으로 시도와 due를 기존 checkpoint에 예약한 뒤 writer를 호출한다. 재시작·출력 변형·claim token 교체로 횟수를 초기화하지 않는다. 결과를 기록하기 전 중단도 예약을 유지하고, 기존 publish·replace intent·형제 진행을 먼저 복구한다. 확인된 완료는 재실행 없이 정산한다. 미완료라면 이전 dedup judge 진입 여부가 불명이어도 같은 일정에서 재실행한다. 이때 writer 내 judge의 잠재 유료 진입을 비용 표에 포함하고 추출·split은 재호출하지 않는다. 분할의 `own_rejects`나 원본 fallback도 이 보존 결과를 덮어쓰지 않으며, due에는 저장된 분할 답의 같은 형제부터 이어간다(P11). 기존 writer 예약으로 범위를 제한하므로 판정마다 별도 checkpoint나 복구 경로를 추가할 필요가 없다(P29–P31, P34).
- **예약 반환은 현재 시도가 judge 전에 보류됐음을 확인한 경우에만 한다.** 현재 claim과 예약에 결속된 분기에서 안전 경로·이관·refresh 확인 등 사전 보류를 확인하면 그 시도의 예약만 돌려주고 일시 분기로 이관한다. `card_write_lock_unavailable`은 잠금 획득과 실제 쓰기 전체를 감싼 OSError에서 나올 수 있어, 그 출력만 남으면 판정에 도달한 것으로 셈한다(P33). 기존 효과까지 확인한 뒤 네 번째 실패에서 정산한다. 정형 실패는 `writer_write_failed`, 결과 없는 실패는 `writer_process_failed`를 같은 event ID·sha의 컴파일 실패로 기록하고, 커밋 확인 뒤 행을 닫는다. 두 사유는 만료에 의한 자동 재개 대상에서 제외한다. 정산 쓰기가 실패하면 다음 pass에는 정산만 재시도한다. 같은 이벤트의 완료된 게시를 보존하고 `resolved`는 쓰지 않는다. 사유 코드·횟수·마지막 실패를 표시하며 새 원문 또는 명시적 수동 재컴파일에서 새 작업을 연다. [잠금·쓰기 OSError 처리](../../memvane/wiki/compile/wiki_compile.py#L1017)

- **응답 무효화와 다음 단계는 현재 claim에서 한 번 확정한다.** source ID·revision/route·engine/proof·응답 digest를 비교해 거절 사유와 무효 상태, 재추출 가능 또는 실패 종료를 같이 커밋한다. 답만 재생 대상에서 제외하고 `segmentEntries`·`transport.count/due`·분할 사용 상태는 유지한다. 새 응답을 받을 때도 그 거절을 남긴 같은 엔진과 키를 쓰며, 슬롯 소진을 이유로 다른 엔진이나 새 source 행을 열지 않는다. 무효화 tx 전 중단은 같은 답의 분류를 다시 수행하며, tx 뒤 중단은 이미 확정한 다음 단계만 읽는다. 결과를 게시한 형제의 현재 revision·카드 소유 증명은 응답과 별도로 보존한다. 새 응답이 같은 대상으로 와도 중복 publish·verify enqueue를 건너뛰고, 나머지 응답을 교체할 때 완료한 형제를 retire하지 않는다(P24–P25).
- **소진은 게시 성공과 구분해 정산한다.** 슬롯이 없으면 기존 `process_job_settled`/refresh 원장 경로에서 최신 event ID·같은 source sha에 `writer_response_rejected`를 기록한다. 일정 시간이 지났다고 재개하는 사유에 넣지 않는다. 카드를 증명하지 못한 revision의 실패 정산이므로 `resolved`로 쓰지 않고 기존 카드·원본을 보존한다. 정산 쓰기가 실패하면 실패 종결을 먼저 기록한 checkpoint에서 무과금 정산만 다시 시도한다. 확인된 실패 정산 뒤 source 행을 닫는다. 다음 pass의 같은 event에서 새 큐·추출은 0회다. 새 원문 revision·이벤트 또는 명시적 수동 재컴파일의 새 source job으로 다시 열 수 있다. 이 변경 후에도 전송 실패만 다음 구간을 열 수 있어 같은 키 8회·추출 행 8/24회·split 1회·소급 정상 2회 및 실패 포함 16회는 그대로다. [refresh 종결](../../memvane/wiki/compile/wiki_compile_worker.py#L1318) · [event/revision 정산](../../memvane/wiki/compile/refresh_settlement.py#L76)

#### 릴리스 노트 초안

> 위키 검수와 compile 추출·분할에서 응답 저장 전 중단 뒤, 검수기 미실행이 반복돼도 같은 작업이 유료 호출을 계속 시도하지 않도록 제한합니다. 공유 프로젝트의 모든 호스트를 1.1.17로 업데이트하고 이전 MemVane 세션과 백그라운드 worker를 정상 종료한 뒤 새 버전에서 작업을 재개하세요. 업데이트 뒤 구 worker 잔존·혼재 실행과 다운그레이드는 지원하지 않습니다. 기존 위키·원장은 그대로 사용하며, 실행 여부를 확인할 수 없는 이전 작업은 종료 사유를 표시합니다.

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

### 최소 영속 데이터

- **기존 큐 상태를 재사용한다.** SQLite 컬럼·설정 키·wake kind·payload `kind`·큐 상태는 그대로다. `review`의 `queued/claimed/deferred`와 기존 `verify_recheck`로 자동 J2와 소급 단계를 구별한다. 오너 reconcile이 환경/게시 복구가 가능한 `deferred`를 전환한다. claim·정산·보류 wake·reconcile은 기존 큐 상태와 함께 영수증을 본다. 영수증 소유 행의 `deferred → queued`는 자동 재검수 reconcile의 CAS만 수행한다. 일반 환경 재개 및 일반 판정 복구는 해당 job을 제외하고, 영수증의 J1/J2 ID와 CAS가 불일치하면 호출 없이 복구한다(P15). 판정은 기존 `done/verified`·`done/discarded`·`done/kept`, 미정산 종료는 `done/auto_reverify_stopped`로 기록한다.
- 기존 `suppressions`에 **대상별 새 kind 하나**(예시 `verify_recheck`)로 활성·종결 영수증을 둔다. 기존 `verify_verdict` 슬롯이나 `verify_proof`의 해석은 그대로다. 예약 tx는 영수증과 J2를 함께 쓰며, 정산 시에는 `jobId` 및 원래 세대에 대한 CAS로 종결한다. 영수증은 J1/J2 ID·게시 origin·revision 증명·상태/중단 사유를 담는다. `publish_held`와 검수기 환경 복구 대기도 이 영수증을 사용하며, 해당 J2는 claim을 해제하고 `deferred`로 보존한다. 원문 갱신·원문 삭제 및 refresh 정산을 제어하는 reader는 게시 보류 행을 차단 대상으로 세지 않는다. 현재 retention은 보류가 유효한 동안 J2 raw와 현재 게시 세대 증명을 보존한다. 최초 게시에는 연결됐지만 일부 자격을 충족하지 못한 유효 `inconclusive`와 J1의 마지막 정산 실패도 같은 영수증에 J2 ID 없이 종료 이유를 남긴다. 현재 retention은 예약이 실행 중이거나 환경 복구·게시를 기다리는 동안 J1을 보호한다. 동일 세대 종결 기록은 보존하고, 새 실제 세대 또는 확인된 영구 삭제 후에만 옛 기록을 치운다. 판정하기 전에 0회 유료로 닫힌 최초 행의 승계는 A30의 영수증을 사용한다. `verify_jobs`에 J2가 있으므로 기존 paid-attempt의 job 연결과 일시 오류 내역을 재사용한다.
- **무과금 영수증은 나이로 정리하지 않는다.** 초기 행 종료와 같은 tx에 쓴 `verify_recheck`는 같은 게시 세대에 남긴다. 교체 세대 또는 영구 삭제가 증명될 때 CAS로 정리한다. terminal 행과 paid-attempt가 30일 뒤 정리돼도 승계 증명은 남는다(A30). [정리](../../memvane/wiki/pipeline/retention.py#L500)
- 예약 직전과 claim/정산 시점에 열린 행·현재 이미지·후속 verify 이력을 검사한다. 수동 action은 열린 예약을 기존 거절 경로로 처리한다. 더 새 판정이나 실제 이미지 교체가 우선하면 기존 J2를 닫는다. 기존 run → mutation/card 잠금 → 원장 tx 순서를 따른다.
- J2는 기존 `publish_txns`·`discard_intent`를 사용한다. 재시작 뒤 디스크와 원장 이미지를 대조해 같은 intent를 0회로 마무리한다. 보류 reader는 `deferred`와 영수증을 같이 읽고, 기존 환경 재개·raw 판정 reconcile의 새 행 삽입을 막는다.
- 프로세스 간 같은 파일 판정에서 `st_dev`는 쓰지 않는다. canonical 경로·inode·바이트 SHA와 기록된 source proof가 같다. 프로세스 안에서 안전한 fd/경로를 읽고 비교할 때에는 기존 장치 경계를 지킨다. 같은 SHA의 dedup keeper·ABA·재생성에서는 게시 origin 또는 실제 교체 이력으로 구분한다. `publish_txns`의 미정산 이미지가 있으면 publish/discard 복구가 먼저 실행되며 그 이미지를 새로운 generated 입력으로 다시 청구하지 않는다.

### 기존 inconclusive 카드의 소급 검수

아래 대상 선정과 공개 사이에 [B단계의 인용 사전검사](#인용-사전검사와-재생성-인계)를 적용한다. C09·C27 및 R12를 포함해 소급 행을 실행하는 칸은 별도 조건이 없으면 인용 검사 통과를 전제로 한다.

1. **대상은 rollout 시점의 현재 입력으로 고정한다.** main owner가 기존 1.x 이관과 미정산 게시 복구를 먼저 마친다. 현재 디스크에서 기계 작성 `generated`이고, 현재 원문 revision이 모두 fresh하며 검수 정책상 허용되는 카드만 본다. 같은 카드 SHA·revision digest에 결속된 가장 최근의 실제 `inconclusive` 판정과 현재 게시 origin 또는 정확히 이관된 `v1-manifest:` 세대가 필요하다. 단순 표시·시각·경로·`legacy_history_unverified`는 판정 증거가 아니다. 최신 판정이 이미 바뀌었거나 활성 검수·미정산 교환·소유/경로 불명·검색 제외가 있으면 이번 계획에서 제외를 확정한다. 계획 시점에 활성 검수가 있던 카드도 일반 경로로 계속 처리하며, 그 판정이 나중에 `inconclusive`여도 같은 소급 계획에서는 재평가하거나 등록하지 않는다(R19). 구 카드의 exact proof는 `v1_verdicts`/판정 복구를 재사용한다. 논리상 세대와 이미지가 맞아도 최신 폐기 writer의 신뢰 가능한 소유 이미지와 게시 증명이 없으면 일반 검수·통과 게시는 가능하지만 기존 폐기 gate는 적용된다.
2. **선정 결과와 예상 호출을 작업 전에 공개한다.** 프로젝트별 1회 inventory를 기존 SQLite `pipeline_meta`의 계획 표지와 대상별 `verify_recheck` 영수증에 함께 확정한다. cutoff 전에 확정된 기존 판정을 모은 목록이며, 이후 일반 검수가 기록한 `inconclusive`를 새 소급 후보로 추가하지 않는다. 스캔과 원장 예약 사이에 세대·판정·열린 작업이 변한 대상은 커밋에서 제외한다. 계획에 적격 N, 사유별 확정 제외 건수, 적격 중 실행 대기 건수·사유, 새 판정·기존 판정 구분을 넣는다. 로그와 대시보드에 **정상 판정 최대 카드당 2회·총 2N회**와 **같은 입력에서 전송 실패·중단 재시도 포함 최대 카드당 16회·총 16N회**를 함께 표시한다. 각각 판정 없이 건너뛴 대상은 실제 호출이 더 적다. 직접 공급자 제한 probe의 별도 건수와 청구 불확실성도 수치 옆에 표시한다. 사전 자원 거절·실행기 미실행은 이전 재시도 수를 되돌리지 않는다(아래 호출 계산). 같은 계획 ID의 로그 기록을 확인하고 대시보드 원장 요약에서 그 수치를 읽을 수 있게 커밋한 뒤에만 최초 검수를 claim한다. 정상 최대 2회와 전송 실패·중단 포함 최대 16회 공개 및 카드당 예산 컷오프 미적용은 사용자 승인 범위다. 이 결정이 실행 승인을 갈음한다. 중단 뒤에는 계획 ID와 원장 값으로 공개 여부를 복구하며 후보를 다시 늘리지 않는다.
3. **한 대상의 진입과 단계 변경은 원장에서 비교 후 갱신한다.** 현재 카드 경로·게시 origin·revision proof·고정 계획 ID로 대상 영수증을 묶는다. 첫 claim 전 재검증을 통과하면 J1에 해당하는 새 첫 행 하나와 영수증의 연결을 한 tx에 쓴다. 새 첫 행과 J2는 기존 큐 상태를 쓰며 영수증에서 소급 여부와 단계를 구별한다. 기존 `initialReviewJobId`는 유지한다. 소급 J1의 부정 정산에서는 기존 streak가 같은 proof·호스트와 일치해도 연속성 조회에서 제외한다. 기존 kept writer로 소급 J1 기준 count=1을 폐기 호스트·세대 증명이 허용할 때 기록하고 첫 종결·J2 예약과 함께 커밋한다. 폐기 연속성은 소급 J2에서 같은 영수증의 새 J1을 기준으로 조회한다(C27). 보류·완료 영수증은 일반 reconcile보다 먼저 확인하며, 원문·이미지 교체로 끝난 대상이나 사용한 대상의 기록을 보존한다. 고정 계획의 같은 멤버를 다시 추가하거나 새 최초 작업으로 돌리지 않는다. 동일 카드에서 다른 신규 세대는 일반 검수 경로의 대상이다.
4. **현 환경에서 새 판정을 정산한다.** 소급 첫 `pass`는 1회에서 V로 끝난다. 첫 `fail` 또는 `inconclusive`는 현재 엔진·모델·입력 환경을 기록하고 같은 범위의 J2 한 행을 예약한다. 두 번째 통과는 V, 연속 두 부정은 기존 폐기 조건을 모두 만족할 때 D, 미충족이면 기존 kept로 G다. 모델 ID를 확인할 수 없으면 새 첫 `inconclusive`에서 J2를 건너뛰고 카드 상세에 이유를 표시한다. 모델 증명을 요구하는 소급의 첫 `fail`도 같은 폐기 안전 조건 때문에 J2를 실행하지 않는다. 정상 호출과 전송 실패·중단 재시도 수는 아래 계산을 따른다. 기존 paid-attempt·backoff와 유효 raw 판정의 무과금 재개를 새 J1·J2 각각에 적용한다.
5. **재개는 신규 예약을 늘리지 않는다.** 기존 원장 이관과 카드 intent 복구 뒤 계획을 확정한다. 이후 영수증과 raw 결과를 재사용한다. 같은 세대·원문에 저장된 통과는 0회로 게시하고, 유료 진입이 없었다고 증명된 CLI 부재만 환경별 한 번 같은 행을 재개한다. 더 새 일반 작업이나 원문 변경·삭제가 확인되면 옛 소급 항목을 닫는다. retention·owner 재시작·환경 전환에도 계획과 완료 영수증이 남는다.

#### 소급 계획의 호출 계산

- **정상은 카드당 1–2회다.** 첫 통과면 J1 한 번, 첫 부정 뒤 두 번째 판정이 가능하면 J1과 J2 각 한 번이다. 실행 전 취소나 증명 실패는 더 적을 수 있다. 계획의 정상 최대는 `2N`이다.
- **전송 실패·중단의 합산 최대는 같은 행당 8회, 카드당 16회다.** 같은 job·엔진·proof에 대해 기록이 끝난 전송 실패 세 번은 30·120·600초 뒤에 재시도한다. 네 번째 시도 구간에서는 판정을 저장하거나 네 번째 전송 실패로 종결한다. 각 구간은 잠재 유료 진입 슬롯 두 개만 쓴다. 두 중단 사이에 확인된 무과금이나 quota 결과가 들어와도 닫는 슬롯은 그 결과를 낸 진입 하나뿐이다. 이 때문에 전송 실패나 유효 판정 기록 없이 미정산 진입을 두 번 하면 다음 잠재 유료 진입이 차단된다. 전송 실패를 커밋하면 다음 구간에서 두 슬롯을 다시 쓸 수 있지만 `transport.count`는 누적된다. 따라서 구간 4개 × 최대 2회 = 행당 8회다. 예외 뒤 `finally`가 claim을 반환하면 dead-claim 소진 전에 이 수에 도달할 수 있다. raw 없이 강제 종료한 claim은 기존 dead-claim 기준에서 더 일찍 멈춘다. raw를 저장한 후의 정산 전용 claim은 모두 0회다. J1이 마지막 구간에 유효 부정을 저장하고 J2도 8회를 쓰는 조합이 실제 최대 `16N`을 달성한다. 무과금 결과를 끼우거나 원장을 재개해도 같은 최대가 유지된다(R22–R24, R26–R29). [전송 실패와 중단 기록](../../memvane/wiki/pipeline/decisions.py#L480) · [adapter 진입](../../memvane/wiki/engines/execution.py#L353) · [죽은 claim 소진](../../memvane/wiki/pipeline/queues.py#L198) · [예외 뒤 claim 반환](../../memvane/wiki/verify/wiki_verify_worker.py#L1278)
- **비용 표시는 실제 청구액이나 카드 수명 전체의 호출 한도가 아니다.** 두 최대치의 단위는 청구 가능 adapter 진입이다. 타임아웃·기록 전 중단은 실제 청구 여부를 모르므로 각각 1회로 센다. 사전 gate, 확인된 자원 거절·실행기 미실행 127, 저장 판정 정산은 0회다. `16N`은 전송/중단 경로의 최대다. 공급자 gate가 허용하고 worker 직접 관측 또는 신원이 확인된 내장 adapter 증거로 제한 응답을 승인한 진입은 별도 probe로 가산한다. 변경 없는 quota 응답에는 기존 제한의 첫 관측과 timed probe를 합쳐 6회째에 due가 소진된다(R25). 새 reset·auth 등 기존 gate가 받는 별도 증거에서만 새 probe 기회가 생긴다. 이런 결과가 기존 미정산 진입을 되돌리거나 전송 구간을 다시 열지는 않는다(R27). 새 공급자 증거에 대한 정책, 0회 유료 환경 복구 및 일반 신규 세대의 기존 검수를 유지한다. 종료 행·완료 영수증은 같은 계획이나 환경 변경으로 다시 열지 않는다. [공급자 probe 간격](../../memvane/wiki/pipeline/decisions.py#L199) · [공급자 입장 심사](../../memvane/wiki/pipeline/decisions.py#L418)

## 상태 조합표

각 칸은 별도 fixture다. E1–E5는 아래 live 합격 예외다. `G/V/D/Ø`는 대상의 `generated/verified/discarded/부재`다. `J2=1`은 J2의 실제 행 ID가 하나, `J2=0`은 자동 재검수 행이 없음을 뜻한다. “닫힘”은 열린 J2=0이며, 사용자 관측에는 이유가 남는다. 표의 호출 수는 **fixture 시작부터** 센 검수 adapter 진입 수다. 전송 timeout처럼 실제 청구 여부를 관찰할 수 없는 호출은 잠재 유료 1회로 세고, 증명된 spawn 전 127·admission 거절·backoff 대기는 0이다. 증명 없는 75·127은 잠재 유료로 센다. baseline J1 1회를 더하는 표기와 업데이트 전 fixture의 호출을 명시한다. 추출·dedup 판정은 검수 호출과 별도 카운터다.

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
| A12 | J1 뒤 자동 verify를 끄거나 선택 route/skipPaths에서 제외. route 선택을 해제한 pass도 실행 | G, 경로 제외 시 J2 미정산 종료·재예약 0(E2). 선택 route 부재 중에는 owner·호출 0이며, 제외하는 route를 선택한 뒤 기존 J2를 종료한다 | 1 |
| A13 | 생성 당시 verify off, 활성화 후 정확한 `unreviewed_disabled` 증거로 reconcile `queue`가 최초 `inconclusive` | enable 전 검수 0행, enable 뒤 첫 행 ID 연결·J2=1, J2 `pass`로 V | 2 |
| A14 | J1 뒤 dedup loser를 보관·삭제 | J2 닫힘, 대상 Ø·keeper 유지, loser 결과 전이 0 | 대상 1 |
| A15 | J1 뒤 dedup이 keeper 이미지/인용을 변경, 같은 target | 옛 J2 닫힘. 새 scan에서 큐 자격이 있으면 일반 초기 검수로 처리한다. 이전 게시 이력만 남은 keeper는 이력 미확인으로 G를 보존한다. | 옛 1 + 새 일반 검수가 실행되면 1 |
| A16 | J1 뒤 모든 인용 원문이 실제로 삭제됨 | J2 닫힘·기존 retire 보관 1·Ø, 원문 부재가 부정 판정으로 집계되는 건수 0 | 1 |
| A17 | J1 뒤 원문 변경, refresh의 실제 `replace`가 `pass` | 옛 J2 닫힘·새 replace 1·V | 옛 1 + 새 1 |
| A18 | J1 뒤 원문 변경, supersession `held_truncated` 또는 `held_ratio`, 대상 후보 미반환 | 옛 J2 닫힘, 기존 G·supersession 종결, 해당 대상의 새 verify 행 0(E3) | 대상 1 |
| A19 | J2 유료 호출 전 A→B가 관측된 뒤 A로 복원, 동일 live 세대 | 판정이 없는 옛 J2 종결 기록 유지·G(E3). 저장 `pass`가 있는 복원은 B31. refresh가 새로 게시한 세대에서만 초기 검수 | 옛 1 |
| A20 | 같은 초/같은 바이트/같은 revision의 두 실제 publish(삭제 후 재생성), 서로 다른 origin | 구 J2 종결, 새 J1/J2 각 1. 새 J1 `inconclusive`, J2 `pass`에서 V | 이전 J1을 포함해 3 |
| A21 | 재부팅 후 `st_dev`만 달라지고 inode·SHA·scope·호스트 proof 일치 | 기존 J2=1 재개, 둘째 `fail`로 D | 2 |
| A22 | J1와 후보는 같은 카드지만 inode 또는 revision proof 불일치 | J2 닫힘, 새 디스크 이미지 보존, 구 증명으로 게시/폐기 0. 최종 이미지가 G면 E3 | 1 |
| A23 | dedup keeper G를 새 바이트로 게시한 뒤 reconcile 일반 `queue`가 `inconclusive` | 새 일반 review 1행·J2=0·G(E1). 기존 publish origin이나 같은 path로 최초 review를 추정하지 않음 | 새 이미지의 검수 1 |
| A24 | 업데이트 전 SQLite writer가 게시 generation을 쓰고 검수 이력의 terminal·감사가 실제로 정리됨. 업데이트 후 `queue_current_history_missing`의 판정은 `inconclusive` | 게시 증명과 이력 부재를 확인한 복구 review 1행. 최초 연결 증명 불가·J2=0·G(E1) | 업데이트 전 1 + 현 1 |
| A25 | 현재 일반 review에 raw `pass`를 남긴 뒤 원문이 변했다가 복원되어 `resume_pass_publish` | 저장 pass로 V 1·J2=0, 재개 행의 adapter 진입 0 | 최초 1 |
| A26 | 정확한 `unreviewed_disabled` 증명이 있는 생성 세대에서 enable 후 reconcile보다 승인된 직접 수동 writer가 먼저 행을 넣고 `inconclusive` | 같은 최초 ID 연결, 수동 J1 1·자동 J2 1, J2 `pass`로 V. reconcile의 중복 일반 행 0 | 2 |
| A27 | 최초 연결 일반 review에서 실제 내장 adapter가 CLI를 찾지 못해 검증된 spawn 전 127을 두 번 반환. CLI 복구 뒤 reconcile 새 행이 `inconclusive` | 두 결과가 각각 미실행으로 커밋되고 청구 가능 진입 0, 최초 종료와 무과금 영수증 1개가 함께 확정. 최초 ID 승계 1·J2=1, J2 `pass`로 V | 내장 127 0 + 첫 판정 1 + J2 1 |
| A28 | 최초 연결 review가 timeout으로 청구 가능 진입을 남긴 뒤 확인된 내장 미실행 127 두 번. 계획 확정 이후 같은 환경 복구 writer의 새 일반 행이 `inconclusive` | timeout 뒤 원격 판정 도달 여부가 불명이라 최초 연결을 넘기지 않음. 일반 행 1·J2=0·G(E1). 이유는 미확정 이력이며 호출 수 자체가 자격을 막는 조건은 아님 | 잠재 유료 timeout 1 + 일반 판정 1 |
| A29 | 업데이트 입력에 `unreviewed_disabled`와 해당 세대의 유효한 기존 `inconclusive`가 함께 남음 | 기존 판정 우선. 일반 최초 행 증분·J2 0. 현재 G와 결속된 확정 판정만 소급 계획으로 처리(C09) | 이관 처리 0 |
| A30 | A27의 무과금 최초 행 종료 뒤 31일 이상 지나 현 retention이 실제 terminal 행과 paid-attempt를 제거한 다음 CLI 복구 | 원래 행·attempt 각 0, 무과금 영수증 1이 세대에 남아 최초 ID 승계 1회·J2=1, J2 `pass`로 V. 복구 후 반복 pass에서도 추가 승계 0 | 127은 0 + 첫 판정 1 + J2 1 |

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
| B22 | discard 교환 후 live D, displaced temp가 다른 바이트라 rollback과 확정 모두 증명 실패 | 기존 복구가 안전 실패를 기록. 디스크 D·보존 temp 1개, D 확정 receipt 0, J2 미정산 종료·재예약 0(E3, 디스크 D도 성공 집계에서 제외) | 2 |
| B23 | J2가 확인된 내장 미실행 127을 한 번 반환한 뒤, 다음 pass 전에 동일 입력의 CLI 복구와 `pass` | 첫 pass에 유지하며 J1 proof 불변. 같은 J2가 V·종결, 일반 J3=0 | 2 |
| B24 | 실제 내장 adapter가 CLI 탐색 실패로 spawn 전 127 표식을 두 pass 연속 반환. 같은 세대·검수 입력에서 CLI 복구 | 회차마다 검증된 미실행 결과를 커밋해 `segmentEntries=0`. G·환경 복구 대기·E4 0, 새 환경 제안 1회·같은 J2로 `pass` 게시 1회·V. J3·J2 추가 행 0. 호스트 변경 경로는 B37–B38 | J1 1 + 내장 127 0 + J2 1 |
| B25 | J2가 `invalid_verdict` 또는 `invalid_extractor_json`으로 소진 | J2 미정산 종료·G(E4). 두 proof에서 J1의 판정과 streak 유지, reconcile 삽입 0 | 2 |
| B26 | J2 raw `pass` 뒤 `source_unknown` 정산 재시도 소진. 이미지·세대는 같고 같은 원문의 읽기가 나중에 회복 | G에서 게시 보류, J1 proof·streak 유지. 불명 pass에서는 실행 0, 읽기 회복 뒤 같은 J2로 V 1·J3 0 | 2 |
| B27 | J1 raw `inconclusive` 저장 후 네 dead claims. 다섯 번째 정산 전용 claim에서 성공하고 J2는 `pass` | J1의 동일 행이 `done/kept`와 J2 1개를 커밋. J1 재호출 0·V | 2 |
| B28 | J2 raw `fail` 저장 후 네 dead claims. 다섯 번째 정산 전용 claim에서 성공 | 동일 J2·추가 호출 0, 기존 J1 streak로 D 확정 1 | 2 |
| B29 | J1 raw `inconclusive` 저장 후 마지막 정산 전용 claim까지 중단. 복구할 intent 없음. 별도 변형은 J1 전 동일 바이트로 외부 inode 교체, 다른 변형은 잠금 밖 동시 `verify.run()` 둘이 같은 소진 claim 목록을 받음 | G(E4), raw J1의 판정과 세대 proof 및 종결 영수증 1, J2와 reconcile 추가 0. 동일 바이트 교체는 `card_ownership_changed`로 종결. 동시 호출은 먼저 닫은 쪽의 `done/auto_reverify_stopped`와 `inconclusive` 판정을 뒤 호출이 `dropped`·`requeue_exhausted`로 덮어쓰지 않음 | 각 1 |
| B30 | J2 raw `fail` 저장 후 마지막 정산 전용 claim까지 중단. 복구할 intent 없음 | J2 미정산 종료·G(E4), 두 proof에서 J1 판정·streak 유지, reconcile 삽입 0 | 2 |
| B31 | J2 raw `pass` 직후 A→B 변경을 관측한 뒤 refresh가 새 이미지를 게시하기 전에 A로 복원 | B에서 게시 보류, A로 복원 시 같은 J2가 raw와 동일 세대로 V 1·J3 0. 현 reconcile은 대기 중 재호출 0 | 2 |
| B33 | 게시 보류 중 refresh가 바뀐 원문의 새 세대/이미지를 실제 검수 통과로 게시 | 옛 J2는 닫힘, 옛 통과로 새 세대를 다시 게시한 횟수 0. 새 세대 V 1·일반 J3 0 | 옛 2 + 새 1 |
| B34 | B24의 유료 진입 0회 소진 뒤 실패 환경을 그대로 두고 pass와 현 retention 이후에도 같은 환경 관측 | G·같은 J2 대기, claim·wake·새 제안·J3 삽입 모두 0. 현 retention에서 J1과 영수증 유지. | J1 1 |
| B35 | B24에서 실패 환경 A 뒤 실행 가능으로 관측된 B를 한 번 제안했으나 B도 내장 adapter의 실행 파일 변경·소실로 spawn 전 127 표식을 내며 소진. A→B를 다시 관측한 뒤 새로운 실행 가능 환경 C에서 `pass` | A·B 소진 뒤 `segmentEntries=0`·E4 0. A·B 재관측의 제안·claim·호출 0. B와 C 각각 추가 제안 1회, 같은 J2=1·V·J3=0 | J1 1 + A/B 127 0 + C의 J2 1 |
| B36 | J2가 먼저 timeout으로 청구 가능 진입을 남긴 뒤 확인된 내장 미실행 127 소진. 그 뒤 CLI 환경 복구 | J2 미정산 종료·G(E4), 무과금 증명과 환경 재개 제안 0. 원래 J1 proof·streak 유지, J3=0 | J1 1 + 잠재 유료 timeout 1 |
| B37 | B24의 내장 spawn 전 127 소진 및 대기 중 PATH 설정·플러그인 갱신으로 호스트 fingerprint가 달라지고 CLI 복구. 검수 입력은 유지, J2 답은 `pass` | 대기 시 `segmentEntries=0`·E4 0, 새 환경 제안 1회, 기존 J2로 V 1. D 0·J3 0 | J1 1 + 127 0 + J2 1 |
| B38 | B37과 같은 복구에서 J2 답이 부정, 새 호스트 인벤토리 확인 성공. 정산 뒤 호스트 및 CLI 환경을 다시 바꿈 | 기존 J2로 `done/kept`·G(E2), 폐기 0, J2 기준 count=1. 정산 후 새 환경 제안·추가 호출·J3 모두 0 | J1 1 + 127 0 + J2 1 |
| B41 | B24에서 CLI 실행 불가 환경은 그대로이고 host fingerprint만 A→B→A로 바뀜 | 같은 J2 대기 유지. 기존 환경이므로 새 제안·claim·wake·J3 0 | J1 1 |
| B42 | J2 자신의 첫 호출이 일시 quota를 관측. due 뒤 같은 J2가 `pass` | quota 관측 어댑터 진입 1, due 전 추가 0, 회복 뒤 V·새 행 0 | J1 1 + quota 관측 1 + J2 재개 1 |
| B43 | J2의 raw 부정 저장 뒤 네 dead claims, 마지막 정산 전용 claim이 `refresh_unresolved` 등으로 `queued`를 반환 | 정산 전용 claim은 1회, 열린 J2 0·사유 보존·G(E4). 다음 pass 추가 claim·호출 0 | 2 |
| B44 | B35 대기 중 sync는 실행 가능 B를 보지만 실제 verify worker의 PATH는 이미 실패한 A | 첫 worker가 B를 소진시키지 않음. 같은 잘못된 힌트의 반복 wake 0, B로 실행한 worker가 기존 J2를 1회 재개해 V | J1 1 + 불일치 0 + J2 1 |
| B45 | 실제 내장 adapter가 CLI spawn 전에 내부 provider admission에서 `provider_lease_invalid` 또는 `provider_inside_compute`로 75 표식을 반환. 자원 복구 뒤 같은 입력에서 `pass` | 각 시도 종료 시 `segmentEntries=0`·CLI 실행 0·E4 0. 기존 자원 대기에서 같은 J2로 V, 환경 소진 영수증·J3 0 | J1 1 + 내장 75 0 + J2 1 |
| B46 | 별도 fixture에서 worker의 adapter spawn 전 admission 거절 또는 후보 선택 뒤 adapter 실행 파일이 없어져 spawn 실패. 앞선 청구 가능 이력 없이 실행기 복구 | worker 출처의 타입 있는 미실행 결과로 이번 슬롯만 반환·`segmentEntries=0`. 75는 자원 대기, 127 두 번은 같은 J2 환경 대기. 둘 다 E4 0·같은 J2에서 V·J3 0 | 각 J1 1 + 사전 실패 0 + J2 1 |

### 설정·호스트·업그레이드 입력 및 수동 액션

| 칸 | writer 순서와 상태 조합 | 기대 행·종료 상태 | 유료 검수 호출 |
| --- | --- | --- | --- |
| C01 | J1 뒤 verify engine·adapter 실행 모드·모델·effort·프롬프트·`maxSourceChars` 중 하나 변경 | 입력 불일치로 J2 미정산 종료·G(E2). 기존 토큰 또는 backoff 키 교체 0 | 1 |
| C02 | 달라진 설정을 J2 유료 구간 뒤 정산에서 발견 | 구 J2 미정산 종료·G(E2), 현재 설정으로 같은 J2 재청구 또는 폐기 0 | 2 |
| C03 | J1 당시 모델 ID 미확인 또는 소유·세대 증명 실패 | 최초 부정은 기존 kept·G, J2=0. 검수 모델 증명 실패는 E2, 소유·세대 증명 실패는 E3. 호스트 인벤토리만 불가한 경로는 C22 | 1 |
| C04 | 같은 세대·검수 입력에서 J1→J2 사이 호스트 설치·설정 또는 bundle 업데이트가 fingerprint를 바꿈 | 같은 J2 실행. `pass`는 V, 부정은 D 0·`done/kept`·G(E2). 현재 호스트를 증명하면 J2 기준 count=1. 원래 fingerprint 복원 뒤 재예약 0 | 각 결과 2 |
| C09 | 구→현 SQLite `v1.1.16/15`: 구 writer가 `done/kept`+streak와 현재 G에 맞는 `inconclusive` proof를 소급 목록 확정 전에 남김 | 과거 판정을 이식하지 않고 소급 새 첫 행 1. 새 첫 `pass`에서 V·새 J2=0 | 구 1 + 현 1 |
| C10 | 구→현 JSONL `v1.1.2`: 원문 그대로인 G에 실제 `inconclusive` 로그가 있으나 이관 증명으로 정확한 현재 세대/이미지를 연결할 수 없음 | `legacy_history_unverified` 보존·G(E1), 소급 대상 0·호출 0. 이관 후 출시 SQLite가 실제로 확정 판정을 남긴 경우는 R12 | 구 1 + 현 0 |
| C11 | 구→현 공개 JSONL의 미완료 첫 카드(`v1.1.0` writer). 별도 `v1.1.2` writer는 미완료 카드를 private hold에 둔다. | JSONL은 미완료 import 1건 → 현 첫 `inconclusive`·G·J2=0. private hold는 JSONL import 대상이 아니며 G에서 이력 미확인으로 보존한다. | JSONL 구 0 + 현 1, private hold 구 0 + 현 자동 0 |
| C14 | 현 UI/직접 reverify의 preview가 J1 전에 있고 apply는 J2 예약 후 | 버튼 자격/승인 창 재확인 및 열린 J2 검사, 추가 수동 행 0, J2 `pass`로 V | 2 |
| C16 | 수동 원문 재추출 승인/실제 게시가 J2 claim 전에 동일 target에 도착 | 새 이미지 우선, 기존 J2 0회·종결, 새 regular verify `pass`로 V | 옛 1 + 새 1 |
| C17 | 휴지통 비우기 preview를 J1→J2 사이에 시작, J2 `fail`로 D | preview 목록에 G 0건, 기존 plan은 새 D를 삭제하지 않음. 새 preview/apply만 D→Ø, 재생성 검수 0 | 2 |
| C18 | 휴지통 D 비우기 preview 직후 수동/자동 새 원문 재컴파일이 D→G를 먼저 게시 | stale preview 대상 0건 삭제, 새 J1 `inconclusive`·J2 `pass`로 V. 이전 세대 기록은 옛 J2 재생성에 쓰이지 않음 | 이전 D까지 2 + 새 2 |
| C21 | J1→J2 사이 같은 verify adapter·model·effort에서 외부 CLI 바이너리만 자동 업데이트 | 동등성 유지, 같은 J2가 `fail`이면 D·종결 | 2 |
| C22 | J1 당시부터 호스트 인벤토리를 확인할 수 없거나 폐기 미지원 호스트가 섞임. 세대와 검수 입력 증명은 정상, J2까지 호스트 제약 유지 | J2=1. `pass`는 V, 부정은 D 0·streak 없음·`done/kept`·G(E2). J3 0 | 각 결과 2 |
| C23 | J2의 부정을 처음 확인할 때 폐기 자격을 충족했지만, 교환 직전 호스트 fingerprint가 바뀜 | 기존 `wiki_hosts_changed` kept 처리로 D 0·streak 없음·G(E2). 저장 판정으로 정산하며 J3 0 | 2 |
| C24 | 업데이트 전에 raw `inconclusive`와 `dropped/requeue_exhausted`가 남았고 현재 이미지의 최초 게시 연결은 증명 불가 | 업데이트 뒤 판정 이력으로 표시·최초 연결 0·J2=0. 소급은 확정 판정이 현재 세대와 결속된 경우만 후보(E1) | 업데이트 전 1 + 현 0 |
| C25 | 출시 `v1.1.16`이 호스트 모드 최초 행에서 후보 선택 전 `producing_engine_unavailable`로 끝냄. 30일 이내 terminal의 동일 사유·전체 claim 수 2·해당 job의 paid-attempt 부재로 양쪽 모두 후보 없는 분기임을 입증한 뒤 내장 후보 복구 | 출시 영수증 0, 현 reconcile에서 무과금 결론 영속화 후 승계 1·J2 1·V. 새 표식이 없는 출시 adapter 종료와 구별(C30) | 후보 없는 최초 행 0 + 새 첫 판정 1 + J2 1 |
| C26 | C25의 구 원장을 31일 이상 정리한 뒤 내장 후보 복구. 무과금 영수증과 전체 시도 내역 없음 | 최초 승계 0. 계획 확정 뒤 기존 일반 환경 복구 행의 `inconclusive`를 기존대로 G(E1)에 기록, J2 0 | 후보 없는 최초 행 0 + 일반 판정 1 |
| C27 | C09의 출시 J1·같은 호스트 fingerprint·카드 SHA·revision이 모두 남아 있고 소급 새 J1 답은 `fail`, J2 답은 `pass` | 소급 첫 부정 뒤 G·D 0·새 J1 기준 count=1·J2 한 행. 새 J2가 V로 정산, 과거 판정을 넣은 폐기 intent 0 | 구 1 + 현 2 |
| C30 | 출시 `v1.1.16`의 실제 내장 adapter가 CLI 탐색 실패로 bare 127을 두 번 반환. 30일 이내 terminal·paid-attempt가 남아 있을 때 CLI 복구 | 출시 종료 코드·요약만으로 미실행 승계를 승인하지 않음. 최초 무과금 영수증·승계·J2=0. 계획 확정 뒤 기존 일반 복구 행의 `inconclusive`는 G(E1) | 구 fixture의 CLI 실행 0 + 현 일반 판정 1 |

### 기존 카드 소급 검수

| 칸 | 상태 조합 | 기대 행·종료 상태 | 이 작업의 추가 유료 검수 호출 |
| --- | --- | --- | --- |
| R01 | 인용 검사 통과 G 3장, stale·활성 검수·proof 불명 각 1장, 같은 revision의 인용 검사 실패 G 1장. 계획 공개 시점까지 실행 | 같은 계획 ID의 시작 전 로그와 UI에 적격 3·확정 제외 4(인용 실패 1 포함)·실행 대기 0·정상 최대 6·전송 실패/중단 포함 최대 48을 표시. 별도 재생성 인계 1건의 추출 1회·새 세대 첫 검수 1회도 표시. 공개 전 두 경로의 claim은 0 | 0 |
| R02 | 정확한 기존 G의 새 첫 `pass` | 새 J1=1·J2=0·V 1·종결 영수증 1 | 1 |
| R03 | 새 첫 `fail`, 둘째 `fail`. 현재 같은 호스트와 세대의 폐기 proof 충족 | 첫 판정으로 G·count=1. 둘째에서 D 1, 기존 부정은 집계 0 | 2 |
| R04 | 새 첫 `inconclusive`, 둘째 `pass` | 기존 판정은 집계 0. 새 J1/J2 각 1·V | 2 |
| R05 | 새 첫 `inconclusive`, 둘째도 `inconclusive`. 두 판정 환경과 폐기 proof 일치 | 새 두 행에서만 D 1, 소급 J3 0 | 2 |
| R06 | 확인된 모델 ID 없이 새 첫 `inconclusive` | G·종료 사유 표시·J2=0, 후속 자동 과금 0 | 1 |
| R07 | 인용 검사 뒤 계획 tx, 공개 뒤 첫 enqueue 전에 각각 중단 | 롤백 뒤에는 미공개 계획과 claim 0. 커밋 뒤에는 같은 검사 결과·계획 ID·예상 호출을 복구. 공개 전 claim 0, 재개 뒤 새 J1 1·`pass`로 V | 1 |
| R08 | 첫 부정 raw 커밋 뒤 J2 예약 전 종료, 이어서 J2 `pass`를 쓰고 교환 전 종료 | 저장 판정 재사용 2건, J1/J2 각 1, V 1, 재개 추가 호출 0 | 2 |
| R09 | 예산 공개 뒤 새 첫 호출 전에 원문 변경 | 해당 소급 영수증 종료, 기존 refresh가 독립적으로 처리. 구 세대로 J1 유료 진입 0 | 0 |
| R10 | 소급 첫 부정 뒤 J2 호출 전에 원문 삭제 | J2 닫힘·기존 retire로 Ø, 삭제된 원문에 대한 J2 호출 0 | 1 |
| R11 | 소급 J2 `pass` 뒤 원문이 잠시 바뀌었다가 같은 세대에 복원 | `publish_held` 1 후 기존 J2로 V 1, 세 번째 호출 0 | 2 |
| R12 | `v1.1.2` writer가 만든 카드 세대를 이관한 뒤 출시 `v1.1.16`의 일반 review가 같은 이미지·revision에 확정 `inconclusive`를 기록. 폐기 소유 proof는 부족하고 소급 두 판정은 부정 | 새 J1/J2 각 1·G kept·D 0, 기존 판정으로 임의 폐기 0 | 2 |
| R15 | 두 번째 부정 뒤 `done/kept`, 이후 현 보존 정리와 호스트/CLI A→B→A, owner 재시작 | 계획·종결 증명 유지, 대상 재선정·J3·추가 유료 진입 모두 0 | 처음 2 + 이후 0 |
| R16 | 대기에서 증명된 내장 미실행 127 뒤 B로 재개했으나 중단 없이 원격 timeout 4회로 같은 J1의 기존 backoff가 소진. 환경을 다시 바꿈 | 환경 재개 경로는 잠재 청구 첫 진입 후 반복 제안 0. 30/120/600초 due 전 재진입 0, 동일 행 E4 종결, 최초 행/계획 재생성 0. N=1 공개값은 정상 최대 2·전송 실패/중단 포함 최대 16 | 127 0 + 잠재 유료 4 |
| R17 | 같은 경로·같은 바이트여도 실제 다른 origin으로 삭제 후 재생성 | 옛 소급 기록을 새 세대에 적용 0, 같은 계획에 새 세대 소급 등록 0. 새 세대는 일반 경로 | 구 소급 0 |
| R18 | 소급 첫 `fail`, 둘째 `pass` | 첫 fail도 현 정책의 소급 판정 1회로 결속. 같은 세대에서 새 J2로 V | 2 |
| R19 | R01에서 활성 일반 검수 때문에 제외한 카드의 일반 행이 계획 확정 뒤 `inconclusive`로 끝남. 이어서 owner 재시작·계획 재개 | 제외 사유와 계획 ID·N 고정, 해당 카드의 소급 재평가·추가 영수증·소급 J1/J2 모두 0. 일반 처리에서 나온 판정은 유지 | 일반 1 + 소급 0 |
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
| R30Q | R30과 같은 custom 경계에서 유료 호출 뒤 매번 달라지는 미래 `resetAt`을 담은 `_providerLimit` 또는 배너를 두 번 출력 | 소스 신원 검증 실패로 슬롯 반환·gate 갱신·transport 구간 초기화 모두 0. 시계를 새 reset 뒤로 보내도 G(E4)·세 번째 진입·J2=0 | 잠재 유료 2, quota probe 0 |
| R31 | 실제 내장 adapter의 fixture CLI가 시작된 뒤 75 또는 127과 표식 모양의 내용을 반환. 별도 75 fixture는 첫 spawn 뒤 effort fallback을 시도하다 사전 admission에서 거절 | 내장 신원은 일치하되 호출 전체에서 spawn 0 조건 실패. adapter가 미실행 표식을 발행하지 않음. 같은 결과 두 번은 잠재 유료 슬롯 2개, G(E4)·환경 재개·세 번째 진입·J2=0 | 각 잠재 유료 2 |
| R32 | 실행 경계에서 실제 내장 adapter 결과의 JSON 버전·원인/코드 쌍·stdout 단일 기록 조건 중 하나를 깨뜨리거나, 구 내장 번들의 bare 결과를 사용 | 미실행 승인·슬롯 반환 0. 동일 실패 두 번째 뒤 G(E4), 환경 복구 영수증·J2·추가 호출 0 | 각 잠재 유료 2 |

기본표는 A 30개·B 42개·C 19개·R 30개·P 35개로 총 156개다. [B단계 보완표](#b단계-설계-보완)의 추가 칸도 같은 카운터를 쓴다. 각 경우를 마친 뒤 같은 입력의 후속 pass에서 행·상태·호출 카운터를 확인한다. due 대기는 due 전 0, due 뒤 예정된 재개만 허용한다.

### 일반 경로의 같은 키 재진입

| 칸 | 입력·계측 조건 | 기대 행·종료 상태 | 잠재 유료 진입 |
| --- | --- | --- | --- |
| P01 | 일반 verify 성공 응답 뒤 raw 커밋 전 예외와 확인된 spawn 전 75를 N≥3주기 번갈아 주입 | 같은 job·proof에서 슬롯 2개 뒤 stalled·G. 75의 자기 슬롯만 반환, 새 verify·J2 0. 증명된 127 변형에서 기존 환경 소진이 먼저 닫아도 과거 유료 진입이 있으면 자동 승계 0 | 75는 2, 127은 최대 2 |
| P02 | 일반 verify의 실제 `record_verify_verdict` 쓰기가 `claim_lost`로 끝난 뒤 같은 행을 재청구. 매번 75를 끼움 | 판정/영수증에는 성공 0, 원래 행은 2회 뒤 닫히며 더 새 claim을 옛 결과가 정산하지 않음 | 2 |
| P03 | 일반 verify raw `pass` 커밋 뒤 카드 게시에서 N번 `OSError`, 이어서 쓰기 복구 | raw 1개, 기존 `publish_write_failed` 뒤 같은 판정으로 V·게시 1, 재검수 호출 0 | 1 |
| P04 | 일반 verify에서 미정산 진입 뒤 기록된 timeout을 세 구간 반복, 마지막 구간도 미정산 진입 뒤 정상 판정 | due 전 호출 0, 키와 행 하나에 카운터 최대 8. 이후 무과금 게시 | 8 |
| P05 | compile 추출 응답 뒤 정산 예외와 확인된 spawn 전 75 교대 N≥3주기, 지정 엔진 1개 | `finish_claim`이 source ID 유지, 기존 stalled로 마감. 같은 원문 후속 회복에서 새 source ID 재투입 0 | 2 |
| P06 | 추출 응답 뒤 기존 route 재확인/claim 결과 확정에 실패. 실제 source row가 복구되고 같은 설정·입력으로 재진입 | 오래된 claim의 결과 저장·삭제 0, 정상 반환/복구 뒤 남은 슬롯 유지. 소진 후 기존 source 정산 1·새 행 0 | 최대 2 |
| P07 | 일반 추출 응답 뒤 첫 checkpoint 커밋에 반복 `OSError` 주입 | 카드 writer 진입·완료 삭제·정상 refresh 정산 0. 같은 proof의 미정산 진입 두 개 뒤 다음 호출 0, 저장 실패로 표면화·원본/기존 카드 유지 | 2 |
| P08 | 일반·frozen·capacity compile의 답 커밋 후 writer 실패 1–3번과 복구. frozen·capacity는 4회 소진, frozen은 출시 reader의 같은 키 재생도 구성 | 저장 답의 미완료 형제만 남은 writer 일정으로 재개. 대기 중 보존 정리도 예약을 보존하고 due를 checkpoint에서 읽는다. 정상 정산은 게시 뒤 1, 소진 시 실패 정산 1. 출시 reader도 보존된 답으로 형제만 마무리한다 | 각 추출 1·재추출 0, 현 writer의 judge는 형제 키당 최대 `4D` |
| P09 | 저장된 추출 답의 split에서 확인된 spawn 전 75 뒤 한 번 잠재 유료 진입. 응답 저장 전 예외가 나고 원본 fallback 쓰기도 일시 실패. 별도 변형은 분할 계획 저장 뒤 유료 예약 전에 예외 또는 claim 경합 | 같은 source ID·같은 분할 계획. 미실행만 되돌리고 미정산 유료 split은 반복하지 않는다. 원본 writer 복구 뒤 같은 저장 후보로 정산. 예약 전 실패는 원장에 잠재 유료 진입 증거가 없을 때만 분할 기회를 돌려주고 다음 pass에서 split을 실행 | 각 추출 1 + split 1. 예약 전 실패의 유료 진입 0 |
| P10 | split 응답이 돌아온 뒤 checkout authority 상실 또는 split checkpoint 쓰기 실패. 같은 source 작업을 재개 | 이전 claim 완료 삭제·저장 승인 0. 추가 split 진입 없이 기존 원본 fallback을 사용. 동일 proof의 확정 split 답이 있던 대조군은 그 답으로 게시 | 각 split 1 |
| P11 | split 체크포인트 커밋 뒤 `_write_split`의 같은 형제 카드 쓰기에서 `OSError` 1–3번, 이어서 복구 | 분할 답과 완료 형제 재사용, 일정 소진 전 원본 fallback 0. 남은 writer 일정에서 같은 revision 게시 1, 이후 추출/split 진입 0 | 추출 1 + split 1, judge 형제 키당 최대 `4D` |
| P12 | 고정 원문/route에서 지정 엔진 또는 미확인 호스트 fallback. transport·미정산 응답을 교차하고 저장 답 뒤 분할 요구를 재관측 | generation 키 8·행 8/24 이하. 같은 source/revision의 분할 기회 하나만 유지. 다른 파티션·재시작·반복 보존·응답 무효화로 분할 사용 이력 초기화 0 | 추출 최대 8/24, split 최대 1 |
| P13 | 업데이트 전에 `v1.1.16` 실제 writer가 `entered`만 또는 `entered/interrupted` 모두 남기고 종료. verify·generation·split을 각각 구성 | 같은 proof 슬롯 1/2를 이관하고 정규화 재시작으로 초기화하지 않음. verify/generation은 같은 구간에 각각 최대 1/0회 추가. 새 split의 같은 파티션에 과거 미정산 유료 진입이 있으면 원본 fallback으로 재개 | verify/추출 최대 1 또는 0, 같은 split 키 0 |
| P14 | 기존 writer가 전송 실패·terminal·저장 raw/체크포인트를 각각 남긴 업그레이드 입력 | `transport.count/due` 보존, terminal 그대로, 저장 답 재사용. 직전 진입이 기록된 `entered=false`는 슬롯 0. 누적 `attempts`와 슬롯을 분리 | terminal·저장 답 0, 열린 전송 구간에 최대 2 |
| P15 | 같은 `deferred` 상태에서 일반 replace의 환경 대기와 일반 자동 또는 소급 J2의 게시/환경 대기를 함께 만들고 기존 wake·일반 reload·자동 reconcile을 교차 실행 | 일반 replace는 기존 resume 규칙, 영수증 소유 J2는 자동 reconcile만 CAS로 같은 ID를 재개. 일반 J3 삽입·저장 판정 재호출·다른 작업으로의 게시 0. P15a–P15d에서 양쪽 순서와 경합을 확인 | 저장 판정 재개 0 / 입증된 무과금 환경 재개 뒤 J2 최초 유료 1 |
| P16 | 같은 revision의 일반 compile writer가 늦게 보이는 `discard_intent_pending`을 반환하고 해당 source를 intent에 결속. 다음 세 pass가 pre-extract에서 차단 | 동일 checkpoint·source ID, writer 거절 1·후속 원문 차단 3·대기 중 refresh 성공/skip 0. intent 정산 뒤 새 revision 게시·정산 각 1, 추가 추출 0 | 추출 1 |
| P17 | 첫 일반 응답으로 형제 일부를 게시한 뒤 다음 형제가 판정 전 잠금 파일 열기·획득 단계의 `OSError`로 `partialCompile`을 N≥3회 반환하고 복구. `card_write_lock`의 기본 blocking 경합은 잠금을 기다린다. 잠금 이후 쓰기 실패는 P29·P33으로 분리 | 같은 checkpoint·source ID, 이미 쓴 형제의 중복 게시 0. 남은 형제 게시 1·정상 refresh 정산 1, 응답 무효화·추가 추출 0 | 추출 1, 대기 중 judge 0, 남은 형제 첫 정상 writer의 judge 최대 `D` |
| P18 | 같은 revision의 over-budget 분할 응답을 저장한 뒤 원문 읽기가 일시 불명이라 `_finish_over_budget`에서 보존. 동일 revision을 다시 확인 | checkpoint의 원래 응답과 분할 답으로 재개. 대기 중 refresh 성공/skip 0, 재관측 뒤 원문을 대표하는 카드 게시·정산 각 1, 추가 추출·split 0 | 추출 1 + split 1 |
| P19 | `v1.1.16` 실제 verify·source writer가 승인 대기 75를 최소 두 번 반환해 열린 행과 `entered=false`, `attempts≥2`를 남김. CLI 부재 변형은 열린 verify 127 1회 또는 열린 compile 127 반복으로 구성. 업데이트 뒤 실행 환경 복구 | `segmentEntries=0`에서 같은 job 재개, stalled 0. 일반 verify는 V, compile은 같은 revision 게시·정산 1. bare 과거 코드의 전 경과를 무과금 영수증으로 승격하지 않음 | 업그레이드 뒤 각 해당 단계 1 |
| P20 | 체크포인트 커밋 뒤 owner 재시작·retention. 동일 source 행이 열려 있는 fixture와 route/revision이 바뀐 fixture를 각각 처리 | 동일 proof는 응답·형제 진행을 보존하고 동일 revision 게시·정산 1. 변경 proof에는 옛 응답으로 게시 0, 새 입력은 기존 큐 규칙으로 처리. 종결 후에만 기존 체크포인트 정리 | 같은 입력의 추가 호출 0, 변경 proof의 새 작업 별도 |
| P21 | 동일 revision의 첫 generation 답에서 실제 writer가 허용 목록의 응답 lint 사유를 하나씩 반환. 남은 슬롯 한 개로 받은 두 번째 답은 유효함 | 첫 checkpoint의 재생 0·무효화 1. 같은 source/engine/proof의 두 번째 슬롯만 사용·게시 1·정상 refresh 1. 후속 pass에 보류·추가 호출 0 | 각 추출 2 |
| P22 | 같은 키의 두 generation 답이 각각 같은 또는 다른 응답 lint 사유로 거절 | 세 번째 호출·게시·열린 source 행 0. `writer_response_rejected`와 해당 event/sha의 실패 정산 1, `resolved` 0. 다음 pass 추가 0, 원문 변경·명시적 수동 재컴파일에서만 새 요청 | 각 추출 2 |
| P23 | 같은 revision의 유료 추출 답이 저장된 뒤 실제 writer가 종료 코드 1과 정형 `unsafe_compile_path` 또는 `unsafe_managed_path`를 반환. 원장은 안전하게 접근 가능하고 관리 경로를 복원함 | 행·checkpoint·refresh pending 유지. 경로 복구 뒤 같은 답·proof로 정상 게시와 정산 각 1, 실패 정산·추가 추출·추가 split 0 | 최초 추출 1, 대기 중 judge 0, 정상 writer에서 형제 키당 최대 `D` |
| P24 | 첫 응답 무효화 커밋 전후에 각각 중단. 별도 fixture는 두 번째 응답 거절 종료 표지 뒤 refresh 실패 정산 쓰기에서 중단 | 슬롯 초기화·중복 무효화 0. 성공 변형은 같은 키에서 정상 게시 1, 실패 변형은 재개에서 무과금 실패 정산 1·열린 행 0. 실패 정산을 쓰기 전에는 source 행을 닫지 않음 | 각 추출 최대 2 |
| P25 | 첫 응답으로 같은 revision의 일부 형제가 이미 게시되고 split도 한번 잠재 유료 진입한 뒤, 남은 원본 후보를 writer가 응답 lint로 거절. 두 번째 답에 이미 게시한 형제와 새 분할 요구가 들어옴 | 이미 완료한 형제의 publish·verify enqueue 증분과 retire 0. 같은 source job의 분할 기회는 소진 유지, 새 partition 추출 0. 남은 후보는 원본 fallback으로 1회 정산 | 추출 2 + split 1 |
| P26 | 유료 답을 저장한 뒤 재마운트·symlink 교체 등으로 관리 경로와 프로젝트 원장 접근이 막힘. 같은 프로젝트의 안전한 관리 경로를 복구 | 경로 차단 중 프로젝트 원장 열기/쓰기·writer 재실행·원본 행 삭제 0. 설치측 wake·진단만 유지. 복구 뒤 기존 원장과 같은 source ID·proof의 답으로 게시·정산 각 1, 실패 정산 0 | 최초 추출 1, 대기 중 judge 0, 정상 writer에서 형제 키당 최대 `D` |
| P27 | P23 또는 P26에서 관리 경로가 여러 due와 owner 재시작을 지나 계속 안전하지 않음. 중복 wake 요청과 due 전 pass도 실행 | 프로젝트 wake 1·300초마다 읽기 전용 경로 검사 1, 자동 요청의 due 전 검사 0. 복구 안내와 다음 확인 시각 표시, retry cap·source claim·writer·원장 쓰기·실패 정산 0. 행과 checkpoint 보존 | 대기 중 추가 호출 0 |
| P28 | 동일 proof의 저장 답에 실제 writer가 `pipeline_migration_pending` 또는 `pending_refresh_unknown`을 반환. 이관 또는 refresh 읽기 복구 | 저장 답·source 행 유지. 상태가 확인되기 전 정상/실패 정산 0. 복구 뒤 같은 답의 게시·정산 각 1, 새 추출·split 0 | 각 최초 추출 1, 대기 중 judge 0, 정상 writer에서 형제 키당 최대 `D` |
| P29 | 실제 writer가 정형 `write-failed`를 반환. 사유 없는 결과와 `replacement_render_failed`, `history_row_incompatible`를 각각 구성하고, 별도 복구 fixture에서 due 뒤 writer 성공 | 같은 형제 키의 writer 최대 4회. 실패 반복에서는 `writer_write_failed`와 세부 사유를 실패 정산·열린 행 0. 성공 fixture는 기존 답으로 게시·정산 1. 기존 intent에 반영된 결과가 있으면 복구 후 중복 게시 0 | 최초 추출 1, 추가 추출·split 0, judge 형제 키당 최대 `4D` |
| P30 | 같은 응답·미완료 형제의 실제 writer child가 비정형 nonzero 또는 잘린 JSON으로 반복 종료. judge 활성·비활성, 시도 예약 직후/실패 정산 커밋 전 중단을 각각 구성 | 첫 시도와 30·120·600초 일정에서만 실행. due마다 해당 프로젝트 wake 1건이 예약되어 다른 요청 없이 실행되며, due 전 이 형제의 writer 실행·진척/stall 집계·wake 실패 시도 증분은 각각 0. 4회 소진 뒤 해당 event/sha에 `writer_process_failed` 실패 정산 1·열린 행 0. 시계·owner·exit code 변경으로 초기화되지 않고 다섯 번째 writer와 새 추출·split 0 | 최초 추출 1, judge 최대 `4D`(재시도 증분 `3D`), 비활성 0 |
| P31 | 기본 judge가 활성인 실제 새 페이지 writer가 판정 전후에 정형 결과 없이 중단. 한 fixture는 확인 가능한 게시 효과 없이 중단하고 다음 due에서 writer가 성공하며, 대조군은 기존 intent에서 완료 효과를 확인 | 미완료는 같은 저장 답·형제 키로 due 이후 writer를 실행해 카드 게시·verify enqueue·정산 각 1, 실패 정산 0. 완료 대조군은 효과를 복구해 정산만 하고 writer·judge·중복 게시·검수 enqueue 증분 0 | 최초 추출 1, 추가 추출·split 0. 한 번 재시도할 때 judge 최초 포함 최대 `2D`, 재시도 증분 `D` |
| P32 | P27의 읽기 전용 확인 직후 경로를 복구하고, 다음 자동 due 전에 같은 작업의 수동 요청을 중복 제출. 경로를 고치지 않은 대조군도 실행 | 기존 wake 1건의 due를 요청 시각으로 당기고 같은 source ID를 유지한다. 복구 시 owner가 경로 검사 1회 뒤 같은 답으로 게시·정산 각 1, 신규 source 행 0. 대조군은 검사 후 300초 자동 점검을 다시 예약하고 writer·정산 0 | 대기 중 추가 호출 0. 복구 뒤 추가 추출·split 0, 정상 writer의 judge 형제 키당 최대 `D` |
| P33 | 실제 writer의 judge 뒤 쓰기에서 `OSError`를 반복 주입해 `card_write_lock_unavailable`을 반환. 중간에 판정 전 경로 차단도 끼움 | 판정 전 경로 보류는 자기 예약만 반환. 모호한 실패마다 예약 1 유지, 기존 효과가 없으면 4회 뒤 `writer_write_failed` 정산 1·열린 행 0. 경로를 반복 복구해도 다섯 번째 판정 진입 0 | 최초 추출 1, 추가 추출·split 0, judge 최대 `4D` |
| P34 | 같은 source 행과 저장 답에 미완료 신규 형제 `S≥2`. 각 writer에서 `D`개의 쌍을 판정한 직후 3회 중단하고 네 번째에 성공. 형제 처리 사이 owner 재시작 | 각 키에 독립 예약 4개, 전체 writer `4S`회. 완료된 형제의 재실행 0, 카드 게시·verify enqueue 각 `S`, 정상 refresh 정산 1·열린 행 0 | 최초 추출 1, 추가 추출·split 0, judge `4DS`(재시도 증분 `3DS`) |
| P35 | 한 compile 응답에 같은 canonical 카드로 해석되는 형제 두 개 | 첫 형제가 카드를 게시하고 둘째는 기존 교체 갱신을 예약. 같은 응답의 형제 번호를 구분한다. target 기반 완료 재생은 같은 source checkpoint의 이전 `imageDigest`가 쓴 세대에만 적용 | 추출 1, 새 `review` 1행과 `replace` 1행. 두 행이 같은 pass에 대기하면 새 교체가 첫 행을 supersede해 실제 검수 1회(통과 fixture) |
| P36 | frozen·capacity writer가 새 카드를 게시한 뒤 응답이 유실됨 | 예약과 일치하는 generation에서 writer due 전에도 효과를 복구한다. source 정산 1, 해당 카드의 generation 1·열린 review 1·replace 0. writer 재실행 0 | 최초 추출 1, writer 1, judge 최대 `D`. 기존 review가 이후 실행될 때 검수 1 |
| P37 | capacity의 writer 재시도 대기 행 단독 및 그 뒤 실행 가능한 다른 source가 도착 | 단독 대기는 writer due를 wake로 반환하고 실패 집계 0. 실행 가능 source는 대기 행보다 먼저 배치에 진입. capacity 예약 보존 | 대기 행 호출 증분 0, 별도 실행 가능 source 추출 1 |
| P38 | capacity 형제의 예약과 writer 사이에 소유자가 바뀌고 이전 소유자 결과가 늦게 도착 | 현재 소유자 예약의 횟수와 due를 유지. 오래된 쓰기는 거절하고 4번째 시도 뒤 실패 정산 1 | 최초 추출 1, judge 최대 `4D` |
| P39 | frozen 백필 항목이 완료 형제 없이 writer 실패로 끝남. 최종 실패 뒤 코호트 정산 직전 중단, 같은 revision의 표식 없는 일반 job이 앞서 실패하는 변형 | 현재 항목 skipped 1·settled 0, 코호트 complete_with_skips. owner가 source 행을 직접 종결할 때 해당 checkpoint도 정리 | job당 최초 추출 1. 두 job 변형은 추출 3(백필 1·일반 2)·judge 0. 응답 거절 직후 추가 호출 0. 반복 writer 실패의 judge는 최대 `4D` |
| P40 | 구 writer가 backfill 원장에 저장한 capacity 답을 이관하기 전에 source claim이 교체됨 | 구 claim 이관 0·원래 행 1 보존, 현재 claim 이관 뒤 구 행 0·capacity 답 1. 재생 완료 후 카드 1·두 checkpoint 0 | 준비 답 이후 추출 0 |
| P41 | 같은 revision의 capacity 카드가 게시된 뒤 카드가 사라지고 같은 원문·같은 capacity 답으로 새 source 행이 첫 writer 응답을 효과 없이 잃음 | ticket은 source 행 ID와 형제 키를 묶는다. 새 행은 이전 행의 generation을 재생하지 않고 재시도에서 카드를 다시 쓴다. 카드 파일 1·generation 2·열린 source 행 0 | 새 행의 추출 1, writer 3(원 게시·응답 유실·재시도) |
| P42 | P41과 같은 새 source 행의 답이 이전 행과 달라 `imageDigest`가 다르고 같은 canonical 대상으로 해석됨 | ticket이 있는 예약은 digest 없이 정확한 형제 효과만 재생한다. 이전 행의 generation을 target으로 재생하지 않고 새 답의 카드를 쓴다. 카드 본문은 새 답·generation 2·열린 source 행 0 | 새 행의 추출 1, writer 2 |

### live 합격과 종료 예외

동일 세대·동일 검수 입력에서 적격 J1·J2의 판정이 정산되면 열린 행은 0개다. 통과는 V, 연속 부정으로 폐기 자격을 충족하면 D가 된다. 두 번째 부정이 폐기 자격을 충족하지 못하면 G를 유지하고 사유별로 기록한다. 아래는 **같은 입력에서 G가 남을 수 있는 명시적 합격 예외**다. 예외 카드는 자동 처리 성공 건수에서 빼고 사유별 개수를 따로 확인한다. 다음 pass에서 같은 이유의 활성 보류를 새로 쓰거나 추가 유료 호출을 일으키면 실패다. due가 있는 작업(B15·B17 등), 원문 복원을 기다리는 게시 보류(B26, B31, B33), 환경 복구 대기(B24, B34–B35, B37–B38, B41, B46의 127), 외부 조건 대기(E5), 종료를 구분한다. 환경 복구 대기에는 검수기가 실행되지 않았고, 실행 가능한 새 환경을 확인하면 같은 검수를 다시 시작한다고 표시한다. 원문을 수정할 필요는 없다. 호스트 변경과 이전 검수 행 정리는 이 대기를 끝내지 않는다. 게시 보류 중 카드 상세에는 검수 통과가 저장됐고 같은 원문이 돌아오면 추가 검수 없이 게시된다고 표시한다. 다른 revision으로 처리하면 그 revision의 검수 결과가 별도로 적용된다.

카드 상세는 `verifyOutcome.jobReason`과 기존 상태 안내에서 예외 사유·다음 행동을 보여 준다. 증명 가능한 예약에는 기존 열린 상태를 표시한다. 예약이 없던 이전 버전 카드 등에는 영수증 대신 검수 결과와 최초 게시 연결의 부재를 읽어 안내한다. 화면에서 `inconclusive`의 수동 **다시 검수** 버튼은 계속 닫혀 있다. 일반 수동 기능의 기존 자격은 그대로 적용한다.

| 예외 | 적용과 사용자에게 보이는 결과 | 사용자가 할 수 있는 다음 행동 |
| --- | --- | --- |
| E1. 현재 세대에서 첫 판정 증명 불가 | A23–A24, A28, C10–C11, C24, C26, C30. 기존 판정 옆에 현재 세대 최초 검수로 증명되지 않아 자동 재검수가 예약되지 않았다고 표시한다. | 인용 원문을 확인한다. 원문에 필요한 보완을 하면 이후 자동 생성·검수나, 자격을 충족하는 기존 재컴파일 흐름이 새 세대를 처리한다. 기존 이력은 증명 가능한 `inconclusive`만 소급 목록에 포함한다. |
| E2. 검수 비활성·제외·호스트/입력 증명 불일치 | A12, C01–C03의 입력 사유와 C04·C22–C23·B38의 폐기 자격 미충족. 검수 설정·검수 입력 문제와 유효한 부정 뒤 호스트 증명이 다르거나 불충분해 폐기하지 않은 경우를 구분해 표시한다. R28은 다른 엔진에서 새 청구를 시작할 수 없는 사유를 표시한다. R06·R21은 카드 상세에 모델 ID를 확인할 수 없어 새 J2를 예약하지 않았다고 표시한다. | 검수 설정·제외 규칙·호스트/모델을 점검한다. 열린 예약은 그 worker가 증명 일치 시 이어받는다. 같은 세대의 닫힌 예약은 환경을 복원해도 재개되지 않는다. 필요한 원문 변경으로 실제 새 세대를 만들면 그 입력에서 최초 검수가 가능하다. |
| E3. 원문·이미지·연속성/게시 증명 상실 | A18–A19, A22, B13–B14, B22·C03의 소유/세대 사유에서 G가 남는 경우. 원문 변경 등 관측된 사유 또는 경합·정산 불가를 표시한다. 불확정 D(B22)도 별도 표시한다. | 카드의 stale·삭제/보관 표시와 원문을 확인한다. 원문 경로·권한 또는 게시 충돌을 해결한다. 원문 재추출이 열려 있는 대상은 기존 **재컴파일**을 사용하고, 실제 변경은 기존 refresh가 처리한다. |
| E4. 실행·정산 실패 소진 | B08, B16, B18, B25, B29–B30, B36, B43, R16, R23–R24·R26·R29의 소진, R27과 R30–R32·R30Q. 실패한 단계와 최종 사유(검수기 실행 여부 미확인·잘못된 응답·전송/정산 중단)를 기존 판정과 함께 표시한다. 증명되지 않은 adapter 75·127은 실행 여부를 확인할 수 없어 자동 재개가 종료됐다고 표시한다. | 실패 사유를 확인한다. 검수기나 계정 상태를 고쳐도 이 카드 세대의 자동 재검수는 다시 시작하지 않는다. 원문 변경 등이 실제 새 카드 게시로 이어질 때 그 세대가 최초 검수 대상이 된다. |
| E5. 외부 조건 대기 | R25는 공급자 probe가 소진된 사유와 계정·공급자 한도를 표시한다. B45와 B46의 75는 입증된 실행 전 자원 대기를 표시하고 회복 뒤 같은 행을 사용한다. 같은 관측에서는 새 claim·wake·호출 0이다. | R25는 계정·공급자 제한 상태를 확인한다. 입증된 admission 75는 자원·lease가 회복되면 기존 worker가 이어받는다. 기존 gate가 허용하는 새 복구 증거가 생기면 같은 행으로 이어간다. |

판정 성공·예외는 이번 버전의 새 J1과 승인된 소급 새 J1에서 측정하고, 과거 `inconclusive` 기록은 소급 대상 집계에만 사용한다. A05–A06·A09–A10처럼 애초에 자동 재검수 대상이 없는 일반 작업은 분모에서 뺀다. U2 확정대로 잘린 원문은 두 검수에 같은 전달 범위를 쓰며, 동일 범위에서 연속 부정과 기존 폐기 요건을 충족하면 D로 정산한다(A04).

## 결정됨

| 항목 | 확정 내용 |
| --- | --- |
| U1. 기존 카드 소급 | 실행 승인 완료. 후보 규모는 약 15장이며, 적격 N은 인용 사전검사를 통과한 현재 G로 고정한다. 기존 판정을 연속성에 넣지 않고 현 환경에서 새 판정을 시작한다. 인용 실패는 유료 검수 없이 기존 재생성으로 인계한다. 실행 전에 같은 입력의 정상 최대 2N회와 전송 실패·중단 포함 최대 16N회, 사전검사 제외·재생성 인계 건수를 로그와 대시보드에 공개한다. 수치는 청구 가능 진입이며, 실제 adapter의 확인된 공급자 제한 probe는 별도 진입으로 표시한다. 카드당 호출 예산 컷오프는 두지 않는다. |
| U4. 일반 유료 진입과 업데이트 | 공통 진입 수정은 1.1.17에 포함한다. 1.1.17은 기존 데이터의 최초 이관과 정규화를 지원한다. 실행 버전 혼재에 대한 보장 범위는 릴리스 노트 초안을 따른다. |
| U3. 확인할 수 없는 모델 ID | 첫 `inconclusive`로 종료하고 자동 재검수는 건너뛴다. 카드 상세에 이유를 보여 준다. |

`inconclusive` 카드의 수동 **다시 검수**는 계속 닫혀 있다. 같은 호스트·세대의 연속 부정 폐기 규칙과 기존 유료 재시도 경계가 적용된다.

## 회귀 시험 계획

실제 모델과 live 경로를 사용하지 않는 격리된 project·HOME·원장에, compile/verify/dedup/lifecycle/UI 제품 진입점이 만든 행과 파일을 사용한다. 검수 adapter의 응답·exit code·호출 카운터와 시스템 시계·fault 경계만 제어한다. 중단 시험은 writer 호출 사이에서 종료하거나 특정 쓰기를 실패시키고, 재개는 별도 프로세스와 새 DB 연결로 수행한다. 행을 직접 INSERT/UPDATE해서 판정 입력을 만들지 않는다. assertion용 DB 읽기는 fixture에만 한다.

| 칸 | 입력을 만드는 writer 및 각 칸에서의 단정 |
| --- | --- |
| A01–A09 | `wiki_compile` → `publish_first_card` → `wiki_verify_worker.run`. `test_review_rows`, `test_verify_outcomes`, `test_discard_transition`의 실제 writer 구성을 사용한다. 표의 J1/J2 개수, J1의 `_verdict`·`negativeStreak`, 최종 상태와 판정별 호출 수를 확인한다. A04는 전달된 실제 입력의 `truncated=true`와 prefix 증명을 검사하고, A05/A06은 판정·J2가 0인지 확인한다. |
| A10–A13 | `_enqueue_replace_update`, `_publish_revived_card` 및 verify 설정이 꺼진 실제 compile 실행. A10 pending blob의 존재→제거와 카드 SHA 유지, A11 세대 origin 교체, A12 활성 행 0과 닫힌 사유, A13 최초 0행→일반 review 1행의 최초 ID 연결과 J2 1행·V를 확인한다. 같은 세대의 재실행에서도 최초 ID를 다시 연결하거나 유료 호출을 추가하지 않는지 확인한다. |
| A14–A19, A22 | 먼저 실제 compile/verify writer로 J1 판정을 정산해 제품 예약 writer가 J2를 만들게 한다. 그 상태에서 실제 dedup `merge_entry_locked`, lifecycle `retire_deleted_source`·refresh, compile supersession/renewal writer를 차례로 실행해 기존 J2의 0회 정산을 확인한다. 당사자가 만든 보관 파일, keeper/freshness 상태, `replace` 행 개수, supersession outcome과 옛 J2의 종결 사유를 판독한다. A18의 두 held 분기를 각각 실행한다. ABA는 파일 작성/원상복구로 만들고 sealed event가 실제로 기록된 뒤 J2를 판단한다. |
| A20–A21 | 실제 writer의 두 publish와 verify 행에 같은 초·같은 ns를 주고 UUID와 rowid 정렬도 교차한다. origin 연결과 동일 inode의 재부팅 관측에서 유료 2회를 단정한다. |
| A23–A29 | 실제 dedup keeper publish와 skip 이후의 초기 reconcile(A23), 업데이트 전 SQLite publish·verify 및 terminal·감사 정리 후 1.1.17 복구(A24), 원문 복원 뒤 `resume_pass_publish`(A25), 승인된 수동 API(A26), 일반 127 소진 뒤 복구 reconcile(A27–A28)을 사용한다. A26에서는 승인 수동 writer와 reconcile을 경합시켜 한 세대의 최초 연결 CAS와 실제 행 삽입이 하나만 커밋되는지 확인한다. A27에서는 최초 행 종료와 무과금 영수증 기록이 같은 트랜잭션인지 확인한다. 후속 환경 재개에서는 일반 행 삽입·최초 ID 승계·영수증 갱신이 함께 확정되는지 확인한다. A28에서는 writer가 남긴 원격 판정 도달 불명의 timeout이 후속 127 뒤에도 남아 최초 ID가 바뀌지 않는다. A29에서는 출시 verify writer가 실제로 쓴 구 판정 proof가 비활성 생성 표식보다 우선하는지 확인한다. 각 칸의 최초 연결 여부, 일반 review·J2 개수와 호출 수를 단정한다. A24에서는 오래된 이력만 삭제되고 현재 게시 이미지·원장 generation 증명이 남아 `reloadReason=current_history_missing`에서 실제 새 행이 생겨야 한다. |
| A30 | 현 최초 writer에서 유료 진입 없이 두 번 127을 발생시켜 terminal·무과금 영수증을 실제로 커밋한다. 31일 넘긴 시계로 현 `maintain`을 실행한다. terminal·paid-attempt 각 0과 영수증 1을 먼저 단정한다. CLI 복구 뒤 현 reconcile이 연결을 한 번만 승계하는지, J2 1개·V·유료 2회인지 확인한다. |
| B01–B08 | 큐 append, 생성 txn, raw verdict, 예약 txn, wake, claim, paid entry, adapter 반환 사이를 각각 중단한다. `test_single_rename_publish` 및 `test_pipeline_store`의 경계와 실제 child worker를 기반으로 각 칸에서 open/terminal 행·intent 개수와 표의 호출 수를 검사한다. B02의 두 경계에서 같은 이미지로 J1 두 건이 과금되지 않는지 확인한다. |
| B09–B14, B22 | `process_row`·`publish_card`·discard exchange의 실제 temp/txn/rename·확정 writer로 준비하고 owner를 재시작한다. 기존 rollback/roll-forward 중 일치하는 경로가 정산되는지 검사한다. corruption/ABA는 제품 쓰기와 OS 연산의 경합으로 재현한다. 동일 input으로 재개해도 저장된 판정이 새 유료 호출이 되지 않고, 한도가 지난 복구는 열린 J2 0 및 이유를 표시해야 한다. |
| B15–B18, B23–B25, B42, C01–C04, C21 | `engines.call_paid` 바깥의 adapter IO를 교체하고 실제 `provider_attempt_allowed`·`track_paid_attempt`·`note_transport_failure`가 기록한다. 반영한 시계를 due 직전·직후로 지나게 한다. 대상별 attempt 키 개수·시간/terminal 여부와 J2 한 건을 비교한다. 호스트/설정은 파일과 CLI 관측의 실제 입력을 바꾼다. 비용에 영향을 주는 변경과 조회 불가를 분리하고 J2 이후 상태를 확인한다. B17·B42의 gate 출처를 구분해 해당 대상의 quota 관측 호출 증분 0·1을 검사한다. B18은 호스트·J1 증명과 무관한 실제 실행 gate에서 유료 진입 0을 단정한다. C04는 동일한 검수 입력을 유지하고 호스트 fingerprint만 바꾼 뒤 `pass`와 부정을 각각 정산한다. |
| B19–B20 | `test_retention`·`test_age_prune`의 writer·시계를 사용한다. 활성 J1 및 영수증 보존, 종결 뒤 감사/terminal 정리와 유료 재진입 0을 단정한다. |
| B26, B31, B33 | 새 J2 정산 writer로 raw `pass`를 기록하고 원문 변경 또는 읽기 실패를 실제 freshness 입력 경계에 주입한다. 정산 재시도 소진·원문 재관측·retention·reconcile 뒤에도 기존 J1 proof와 같은 J2 raw가 유지되는지 확인한다. 원문이 불명/변경 상태인 반복 pass에서 claim·wake·유료 진입이 추가되지 않아야 하며, 원문을 복원하면 기존 held-pass wake와 publish CAS가 같은 J2로 정확히 한 번 V를 게시한다. B33에서는 원문 갱신이 막히지 않고 새 세대의 실제 publish만 한 번 일어나야 한다. |
| B27–B30, B43 | writer가 raw verdict를 저장한 다음 서로 다른 child process에서 정산 직전 강제 중단을 반복한다. 네 번째 dead claim 뒤 다섯 번째 토큰·카운터와 adapter 증분 0을 먼저 검사하고, 그 claim이 끝났거나 다시 죽은 다음 recovery pass에서 각 칸의 종결 결과·열린 행·J2·영수증 개수를 단정한다. B43은 정산이 `queued`를 반환해도 여섯 번째 claim이 0임을 확인한다. |
| B34–B36, B44 | B24와 함께 실제 127·timeout 종료 writer를 사용한다. 현재 wake와 현 reconcile을 반복하고, 새 실행 환경 레코드를 재관측하기 전후에 환경 제안 수, 기존 J2 ID, claim·wake·유료 호출·J3 수를 단정한다. B35에서는 B의 무과금 재실패 뒤 프로세스를 바꾸고 A→B→C를 관측해 앞서 제안한 환경을 건너뛰는지 검사한다. B36에서는 실제 timeout으로 남은 과거 진입 증거가 마지막 127이나 환경 변경에도 재개를 막는지 검사한다. B24·B34–B35는 실제 worker의 환경 소비와 실행 예약이 함께 커밋되는지 확인한다. B44는 sync 힌트와 verify PATH를 실제 별도 프로세스로 분리해, 불일치가 B를 소진시키지 않고 일치 실행은 한 번만 유료 진입하는지 확인한다. |
| B37–B38, B41 | 내장 CLI 부재 뒤 bundle/config와 CLI 가용 환경을 바꾼다. fingerprint 변화와 검수 입력 동일성을 확인하고 같은 J2의 V 또는 kept와 유료 2회를 단정한다. B41에서 실패 환경을 유지하면 제안·claim·호출 증분 0이다. |
| C22–C23 | 기존 inventory·discard exchange 경계로 폐기 자격을 제어한다. C22는 J1 당시부터 호스트 증명을 유효하지 않게 하고, 같은 J2가 통과 시 V에 도달하는지와 부정 시 streak 없이 kept로 닫히는지를 각각 확인한다. C23은 실제 교환 precheck에서 호스트 증명을 바꿔 기존 `wiki_hosts_changed`와 같은 kept 정산·폐기 intent 0·재검수 호출 0을 검사한다. |
| C09–C11, C24–C27, C30, R12 | 업그레이드 전 실제 JSONL/SQLite writer로 이력·증명·미완료 행을 구성하고 종전 실행기를 종료한 뒤 1.1.17 이관·복구·소급을 구동한다. 세대 결속, terminal/영수증 보존 여부, 실제 후속 호출을 각각 확인한다. |
| C14–C18 | `test_wiki_verify_actions`·`test_wiki_trash_empty`의 실제 preview/apply 및 현재 worker가 쓴 행으로 승인을 교차한다. 단건/일괄마다 열린 행/거부 이유, 새 recompile/replace 행과 호출 수, 휴지통 계획의 예상 SHA와 실제 삭제/보관 개수를 단정한다. |

| R01–R06, R18–R19, R21, C27 | 실제 구 compile·verify writer로 기존 판정과 카드 이미지를 만들고 현 계획 writer가 선택한다. 첫 adapter 진입 전에 로그·UI에 같은 계획 ID·적격/확정 제외·실행 대기 건수와 정상 2N·전송/중단 16N·별도 gate 안내가 있는지 확인한다. R19는 일반 writer가 활성 행을 마쳐도 계획 멤버·영수증·호출이 늘지 않음을 단정한다. 새 J1/J2 개수·판정·폐기·streak·호출을 각각 단정한다. R06·R21은 `verifyOutcome.jobReason`과 J2=0을, C27은 이전 streak가 유효한 상태에서도 첫 부정이 D 0·새 J1 count=1인지 확인한다. |
| R07–R11, R17 | 계획·삽입·raw·교환 사이를 actual writer와 별도 프로세스에서 중단한다. 실제 source refresh/retire 또는 publish writer로 원문/세대를 바꾼다. 같은 ID 복구 여부, 구 이미지에 붙는 호출 수, 변경된 세대로의 오귀속 0, 보관과 restored pass 게재 개수를 확인한다. |
| R15–R16 | 현재 retention과 환경 변경 뒤 완료 영수증이 유료 진입을 열지 않는지 확인한다. R16은 같은 행의 전송 retry 소진과 N=1의 두 표시값을 검사한다. |
| R22–R25 | R22–R23은 adapter 결과 뒤 `record_verify_verdict` 앞에서 예외를 주입해 실제 `release_verify_claim`이 같은 행을 반환하도록 한다. 실제 transport writer와 fake clock으로 30/120/600초의 due와 누적값, adapter 진입 8회씩과 16회의 카드 합계를 확인한다. R24는 별도 프로세스를 실제 종료해 남은 claim을 recovery writer로 다루고, 4번째 dead claim에서 raw 없이는 더 청구하지 않음을 단정한다. R25는 기존 provider 응답 writer의 probe 카운트 0–5, 소진 뒤 due 없음과 추가 claim·호출 0을 확인한다. 각 fixture에서 공개된 계산 범위와 실제 호출 수를 대조한다. |
| R26–R29 | 검수기의 실제 response/exception 경계와 내장 spawn 전 표식 경로를 거치고 현 `track_paid_attempt`·`note_transport_failure`·raw 저장 writer를 실행한다. `resource_deferred`·미실행 127에서 이번 슬롯만 반환되는지, 별도 quota 분류가 gate와 함께 확정되는지, due/호스트/claim 변경으로 초기화되지 않는지 확인한다. 원장 쓰기 실패와 중복·지연 결과는 기존 원장/claim writer를 통과시켜 결과를 대조한다. 각 칸에서 슬롯·전송 횟수·별도 probe·결과 상태·유료 진입·새 행 수를 단정한다. |
| B45–B46, R30–R32 | `test_adapter_entry`·`test_adapter_isolation`·`test_adapter_effort`의 격리 번들·fixture CLI를 사용한다. B24·B35·B37·A27은 실제 내장 adapter entry의 탐색 실패·spawn 직전 소실을 이용해 표식과 CLI spawn 0, 원장 승인 횟수, 승계 또는 같은 J2의 V와 E4 0을 단정한다. B45는 내장 내부 admission, B46은 worker 자체의 spawn 전 실패를 주입해 결과 출처가 구별되는지 확인한다. R30·R30Q의 custom fixture는 실행 API 경계에 연결한다. R30Q는 매 호출 새 reset을 제시하고 시계를 넘겨 provider gate·슬롯·실제 호출이 바뀌지 않는지 확인한다. R31은 CLI가 한 번 시작한 뒤의 75·127과 fallback의 미실행을 구별한다. R32는 같은 claim의 실제 stdout transport에서 형식·코드·버전 불일치를 확인한다. 모두 실제 writer로 슬롯·종결 영수증·환경 재개·유료 진입을 확인한다. |

B08, B14, B16, B18, B22, B25, B30, B36, B43 및 C01–C02의 적격 J2 미정산 fixture에서는 종료 전후의 J1 `verify_verdict`·`verify_proof`에서 `result=inconclusive`와 `negativeStreak`가 그대로인지 확인한다. 일반 review 판정 복구용 audit에서 J2 증거 0, J2 `done/auto_reverify_stopped` 1, 실제 이유를 담은 영수증 1을 단정한다. 대표 B16 종료에 retention으로 J1·J2와 종결 유료 시도 행을 제거한 뒤 reconcile과 worker를 한 pass씩 실행한다. 새 CLI를 관측한 뒤 같은 reconcile과 worker를 다시 실행해 J3과 추가 호출이 각각 0임을 확인한다. C03은 동일한 카드 바이트의 inode가 바뀌었을 때 J2 0, `card_ownership_changed` 종료 영수증과 상세 결과 각 1을 확인한다. B38·C04의 부정 정산에서는 `done/kept` 1과 J2 ID 기준 count=1을, C22·C23의 부정 정산에서는 streak 부재를 확인한다. 각 경우 폐기 교환·자동 J3·같은 입력으로 추가 과금은 0이다. E1–E5 칸마다 카드 상세가 해당 사유·다음 행동을 표시하고, 정상 결과 수와 예외 수를 혼동하지 않는지 확인한다.


**일반 경로 회귀.** `test_wiki_verify_worker`의 실제 enqueue·claim·raw/claim 반환으로 P01–P04를 구성한다. `test_compile_loop_110`의 source enqueue·`finish_claim`·카드 writer와 기존 freeze/split checkpoint, `test_discard_revival_and_recovery`의 split fixture로 P05–P12·P16–P18·P20을 구성한다. 실제 discard intent와 일시 writer 거부, split 답 저장 후 원문 읽기 불명을 거친 뒤 같은 source ID·proof의 게시/refresh 정산 각 1과 추가 추출·split 0을 확인한다. writer 안의 judge는 칸별 시도 수로 따로 확인한다. P20은 저장 직후 다른 프로세스로 재개하고 retention과 원문 변경을 각각 실행한다. P13–P14·P19는 출시 writer가 작성한 원장을 닫은 뒤 1.1.17만 열며, 실제 legacy `entered/interrupted`·`attempts`와 이관 결과를 비교한다. P15는 기존 환경 복구 writer와 영수증 소유 CAS를 교차해 새 행·중복 호출 0을 단정한다. P21–P26은 실제 writer의 lint·정형 경로 거절·영구 정책 거절과 source/refresh writer를 사용한다. 응답 무효화와 실패 정산 경계마다 중단을 주입하고 슬롯 유지, 같은 키의 추가 진입, 게시된 형제·분할 사용 증거 보존 및 같은 event/sha의 실패 정산 한 번을 확인한다. 원문 수정과 기존 수동 재컴파일 진입점은 새 요청을 열고 이전 checkpoint에 합쳐지지 않아야 한다. P23·P26–P27은 격리 프로젝트의 실제 관리 경로를 바꾸고 source/refresh 원장 writer와 설치측 wake를 각각 관측한다. 저장된 답·job ID·정산 개수와 300초 due 전후 진입 수 및 대시보드 안내를 단정한다. P32는 다음 자동 due 전 수동 요청으로 기존 wake의 due가 요청 시각으로 당겨지는지 확인한다. 같은 source ID와 wake 1건, 복구 시 게시 1·추가 추출 0, 미복구 시 읽기 전용 확인만 한 뒤 자동 due 재예약을 단정한다. P28–P31·P33–P34는 실제 작성기와 checkpoint writer를 사용한다. 실제 쓰기와 intent 기록 전후에 구조화 지연·쓰기 오류·child 종료를 주입하고, 시계와 새 claim으로 기존 due와 예약을 재생한다. P30은 compile dispatch와 owner wake도 구동해 외부 wake 없이 각 due에 한 번씩 실행되며, due 전 진척·stall·실패 시도 집계가 늘지 않는지 확인한다. 실제 `judge_new_page_duplicate`에서 가짜 adapter 진입만 세어 형제 키당 writer 4회·judge `4D`회와 여러 형제의 `4S`·`4DS`를 단정한다. 활성·비활성 judge, 완료 효과가 이미 있는 경우, 판정 뒤 OSError와 사전 경로 보류가 교대하는 경우를 각각 시험한다. due 전 writer 재실행, 다섯 번째 판정, 중복 게시·검수 enqueue, 추가 추출·split은 모두 0이어야 한다. 정산 성공·실패 사유와 열린 행 개수도 칸대로 확인한다. 제품 구현과 회귀 실행은 남아 있다.

## A단계 구현 확인

### CGC 영향

작업 worktree를 인덱싱한 뒤 `find_callers`·`find_importers`를 조회하고, `v1.1.16`의 `decisions`, `execution`, `queues`, `backfill_work`, `retention` 소스를 대조한다. 그래프에서 잘리는 결과와 동적 import는 소스에서 확인한다. 이 절은 일반 검수·compile 경로를 다룬다.

| 경계 | 제품 쓰기·읽기 | 시험 진입점 |
| --- | --- | --- |
| `paid_attempt`와 공급자 gate | verify `_paid_verdict`·`_obtain_verdict`, compile `_attempts`·`_run_split` → `engines.api` → `execution.call_paid/complete_attempt` → `track_paid_attempt/note_transport_failure`. `queues.finish_claim`은 source 소유 행을 지우는 tx에서 완료된 진행을 정리하고, transport 소진 영수증은 기존 retention으로 정리한다. `provider_attempt_allowed`, `transport_job_wait`, `clear_transport_failures`, `retention._obsolete_progress`도 이 원장을 읽거나 쓴다. 출시 `v1.1.16`은 `track_paid_attempt`, `note_transport_failure`, `_remember_duplicate_probe`, `clear_transport_failures`, `_obsolete_progress`에서 이전 `entered/interrupted` 형식을 쓴다. | `test_wiki_verify_worker`의 raw 실패·실제 claim 반환·출시 writer 이관, `test_compile_loop_110`의 source claim 반환과 응답 저장 오류, `test_adapter_effort`의 75·127·quota 출처 |
| `backfill_checkpoints`·`card_generations` | `process_job` → `backfill_work.CompileWork.prepare/invalidate/write_sibling/remember_split` → `put_backfill_checkpoint`가 source claim을 확인한다. `split_over_budget`에서 `_write_split`은 매 작성 라운드의 후보를 복사해 원장의 분할 응답과 형제 키를 보존한다. `wiki_compile`은 실제 예약을 확인하고 게시 또는 교체 generation에 `compileSibling`을 남긴다. `compile_sibling_result`가 이 효과를 재사용하고 `compile_writer_due`가 예약 시각을 읽는다. `finish_claim`·`prune_terminal`은 소유권과 정리를 함께 판정한다. 출시 reader/writer는 `FrozenWork`·`CapacityWork`, `put/delete_backfill_checkpoint`, `prune_terminal`, `finish_publish_txn`·`append_jobs`다. | `test_compile_loop_110`의 실제 writer lint·게시 crash·형제별 judge, `test_discard_revival_and_recovery`의 분할 형제 게시 효과 보존, 기존 `test_backfill_checkpoint`와 `test_age_prune`의 backfill·capacity |
| `laya-compile` wake | `selected_execution.work_availability`가 source checkpoint의 due를 확인한다. `runtime_dispatch._run_target`이 대기 결과와 due를 전달하고 `runtime_wake_policy.settle`과 `runtime_work.drain`이 기존 wake를 유지한다. `wiki_actions.apply_wiki_action`은 같은 source가 이미 열리고 관리 경로 복구 대기가 설치 wake에 기록된 경우 `request(..., pull_due=True)`로 확인을 앞당긴다. 출시 writer는 `WakeQueue.offer/drain`, reader는 `due_rows`와 owner dispatch다. | `test_runtime_wake_queue`의 명시적 경로 재확인·in-flight wake와 writer due, `test_compile_loop_110`의 `selected_execution`, `test_wiki_verify_actions`의 일반 중복 요청 1건 확인 |

일반 source 진행 정리는 source 행을 제거하는 tx에 결속한다. 완료한 게시와 교체는 같은 generation 행의 `compileSibling`으로 복구한다. Frozen과 capacity 형제는 처음 예약한 source 행 ID와 형제 키를 묶은 ticket으로 정확히 일치하는 효과를 찾는다. 같은 원문과 답을 가진 새 source 행은 이전 예약을 이어받지 않은 경우 새 ticket을 쓴다. 기존 capacity 답은 원문과 route가 같은 source를 재발견할 때 재사용할 수 있도록 기존 capacity 원장에 보존한다.

| 조합표 | 집중 회귀 |
| --- | --- |
| P01–P04, P13–P15, P19 | `test_wiki_verify_worker`에서 같은 job의 미확정 응답, claim 반환, raw 후 게시 재개, 전송 wait, v1.1.16의 실제 deferral과 미정산 진입을 비교한다. 일반 replace와 자동 재검수가 함께 있는 P15는 B단계에서 다룬다. |
| P05–P12, P16–P18, P20 | `test_compile_loop_110`의 응답 저장 실패, source 보존·정산과 `test_discard_revival_and_recovery`·`test_age_prune`의 split·discard intent·동일 revision 재개를 사용한다. `test_checkout_fingerprints`는 P12의 전송 소진 뒤 남는 영수증과 실패 원인별 독립 source proof를 확인한다. |
| P21–P26, P28–P34 | `test_compile_loop_110`에서 실제 card writer의 lint, 게시 후 중단과 generation 복구, due별 형제 실행과 judge를 센다. `test_discard_revival_and_recovery`의 P31 변형은 분할 형제 게시 이후 transaction 실패를 주입하고, 복구 뒤 같은 generation 목록과 추가 검수 0회를 단정한다. `test_runtime_wake_queue`에서 P27·P30·P32의 owner wake와 due를 센다. |
| B46과 무과금 증명 경계 | `test_adapter_effort`·`test_adapter_isolation`에서 실제 argv 신원과 구조화 결과, custom 표식 및 공급자 gate 동작을 비교한다. `test_backfill_worker_boundary`의 fallback 정산은 실행된 어댑터에서 설정 오류를 반환하는 경우를 사용한다. 자동 영수증과 소급 정산은 B단계에서 다룬다. |

### A단계 상태표와 회귀 시험

표의 호출 수는 테스트 adapter 진입으로 확인한다. P15의 자동 재검수 교차 경로는 B단계 범위다.

| 칸 | 시험 파일과 메서드 |
| --- | --- |
| P01 | `memvane/wiki/verify/tests/integration/test_wiki_verify_worker.py::Transient.test_p01_interrupted_answers_keep_slots_through_unpaid_deferrals` |
| P02 | `memvane/wiki/verify/tests/integration/test_wiki_verify_worker.py::Transient.test_p02_claim_loss_keeps_the_previous_paid_entry` |
| P03 | `memvane/wiki/verify/tests/integration/test_wiki_verify_worker.py::RecordedVerdict.test_a_failed_publish_keeps_the_row_and_reuses_the_recorded_verdict` |
| P04 | `memvane/wiki/verify/tests/integration/test_wiki_verify_worker.py::Transient.test_p04_four_transport_segments_admit_at_most_eight_paid_entries` |
| P05 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p05_interrupted_checkpoint_and_unpaid_deferral_cannot_repeat_paid_entry` |
| P06·P07 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p06_p07_uncommitted_extraction_cannot_open_a_third_slot` |
| P08 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p08_p20_saved_answer_survives_writer_failure_and_retention_until_source_settles` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_frozen_checkpoint_retains_real_writer_failure` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_capacity_checkpoint_retains_real_writer_failure` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p33_p34_each_sibling_has_its_own_bounded_judge_retries` (분할 writer의 실제 judge 호출을 계수한다) |
| P09·P10 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p09_p10_split_interruption_preserves_one_paid_entry_and_recovers_original` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_split_checkpoint_is_written_before_the_paid_slot_is_reserved` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p09_split_recovers_when_the_paid_reservation_never_commits` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p11_p18_saved_split_reuses_its_answer_after_freshness_and_writer_failures` (checkout 권한 상실 변형) · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p10_paid_split_loses_its_claim_and_the_original_job_replays_unsplit` (유료 분할 응답 뒤 claim 소유권 상실) |
| P11·P18 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p11_p18_saved_split_reuses_its_answer_after_freshness_and_writer_failures` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p33_p34_each_sibling_has_its_own_bounded_judge_retries` (분할 writer의 실제 judge 호출을 계수한다) |
| P12 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p12_generation_transport_segments_bound_unknown_host_fallback_and_split` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p25_changed_answer_does_not_enqueue_a_replacement_for_published_sibling` |
| P13·P19 | `memvane/wiki/verify/tests/integration/test_wiki_verify_worker.py::Transient.test_p13_p19_release_deferrals_and_interrupted_entries_normalize_differently` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p13_p19_release_generation_worker_preserves_only_unsettled_slots` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p13_p19_release_split_worker_only_preserves_a_plausible_paid_entry` |
| P14 | `memvane/wiki/verify/tests/integration/test_wiki_verify_worker.py::Transient.test_p13_p19_release_deferrals_and_interrupted_entries_normalize_differently` · `memvane/wiki/compile/tests/integration/test_frozen_target_hint_replay.py::FrozenTargetHintReplay.test_p14_v1116_frozen_checkpoint_survives_current_worker_return` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p14_v1116_capacity_checkpoint_replays_without_extraction` |
| P16 | `memvane/wiki/compile/tests/integration/test_discard_revival_and_recovery.py::DiscardRevivalAndRecoveryTests.test_p2_2_failed_publish_finish_before_discard_wait_sets_partial_compile_and_completes_a` |
| P17 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p17_lock_acquisition_recovery_does_not_rerun_a_finished_sibling` |
| P20 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p08_p20_saved_answer_survives_writer_failure_and_retention_until_source_settles` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p20_old_checkpoint_cannot_publish_after_source_revision_changes` |
| P21 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p21_response_rejection_reextracts_only_the_remaining_slot` |
| P22 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p22_response_rejection_settles_and_cannot_bill_a_third_generation` |
| P23·P28 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p17_p23_p28_before_judge_writer_failures_reuse_the_same_answer` |
| P24 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p24_invalidation_crash_reuses_the_rejected_answer_only_before_commit` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p24_failed_terminal_refresh_commit_retries_only_settlement` |
| P25 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p25_changed_answer_does_not_enqueue_a_replacement_for_published_sibling` |
| P26 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p26_waits_for_managed_path_repair_without_reextracting` |
| P27·P32 | `memvane/runtime/tests/integration/test_runtime_wake_queue.py::DrainThroughSeam.test_p27_p32_compile_paths_wake_pulls_due_and_preserves_inflight_request` |
| P29 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p29_structured_writer_failures_finish_on_fourth_try_or_reuse_saved_answer` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p29_writer_history_and_replacement_render_failures_reuse_saved_answers` |
| P30 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p30_writer_wait_is_durable_through_four_attempts` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p30_p31_interrupted_writer_without_a_publish_effect_waits_and_retries` · `memvane/runtime/tests/integration/test_runtime_wake_queue.py::DrainThroughSeam.test_p30_writer_deadline_does_not_count_wake_failures_or_progress_stall` |
| P31 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p30_p31_interrupted_writer_without_a_publish_effect_waits_and_retries` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p31_recovers_the_effect_of_a_writer_whose_response_was_lost` |
| P33 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p33_pre_judge_path_refusal_preserves_the_failed_writer_attempts` |
| P34 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p33_p34_each_sibling_has_its_own_bounded_judge_retries` |
| P35 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p35_same_answer_siblings_still_enqueue_a_replacement` |
| 미실행 표식 | `memvane/wiki/engines/tests/unit/test_adapter_isolation.py::AdapterIsolationTests.test_builtin_publishes_not_started_only_before_any_cli_spawn` |
| 손상된 checkpoint | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_a_corrupt_compile_checkpoint_settles_only_its_source_without_another_paid_call` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_a_malformed_checkpoint_state_does_not_block_source_discovery_or_retention` |
| P36 | `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_frozen_lost_writer_reply_stays_bounded` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_capacity_lost_writer_reply_stays_bounded` |
| P37 | `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_capacity_retry_is_deferred_to_writer_due` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_due_writer_does_not_take_a_runnable_source_batch_slot` |
| P38 | `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_capacity_stale_owner_cannot_rewind_paid_writer_attempts` |
| P39 | `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_frozen_checkpoint_bounds_paid_judge_after_writer_failure` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_frozen_response_rejection_remains_skipped_after_settlement_restart` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_frozen_writer_rejection_after_one_sibling_reports_settled` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_frozen_writer_checkpoint_is_cleaned_if_its_claim_finishes_elsewhere` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_markerless_source_failure_skips_the_dispatched_backfill_item` |
| P40 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_legacy_capacity_checkpoint_migrates_only_for_the_current_claim` |
| P41 | `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_capacity_new_source_row_does_not_replay_an_earlier_rows_generation` |
| P42 | `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_capacity_reservation_replays_only_its_exact_sibling_effect` |

### CGC 영향

| 기호 | 제품 호출부·reader | 시험 호출부·writer 근거 |
| --- | --- | --- |
| `terminal_source_work` | `process_job`·`_pause_checkpoint`가 0장 종결의 `_backfillSkipped`를 세운다. `_main_locked` → `intake.settle_job`이 코호트 항목을 정산한다. 현 writer와 v1.1.16 `intake.wiki_backfill.settle_job` 모두 표식 없는 동일 revision의 정산 권한을 확인한다. | `AgePrune.test_markerless_source_failure_skips_the_dispatched_backfill_item`은 backfill dispatch와 `append_source_jobs`로 열린 행 둘을 만든다. |
| `_write_round_candidate`, `FrozenWork.writer_ticket/write_sibling`, `CapacityWork._save`, `compile_sibling_context/result` | `_publish_round` → `_write_round_candidate` → `write_sibling`이 예약과 결과를 쓴다. `compile_candidate` → writer `main` → `_bind_writer_ticket`이 claim과 예약을 읽고, `_compile_history`의 manifest를 게시·교체 tx가 generation에 쓴다. `_writer_preflight_result`·`write_sibling`이 확정 효과를 읽는다. `compile_writer_due`·`has_waiting_work`는 기존 count/due를 조회한다. v1.1.16 `FrozenWork._save`와 `CapacityWork._save`가 읽고 쓰는 기존 checkpoint의 단계와 이미지 형식은 그대로다. | `AgePrune`의 두 lost-reply 시험은 실제 writer와 verify worker를 실행한다. `CompileLoop.test_legacy_capacity_checkpoint_migrates_only_for_the_current_claim`은 구 `CapacityWork`(bb15954a)의 실제 writer와 현재 이관을 호출한다. v1.1.16 suppression 입력은 별도 P14 시험으로 확인한다. |
| `_account_for_write` | 일반·초기 backfill·capacity의 `_publish_round` | `AgePrune`가 초기 backfill·capacity의 실제 정형 오류를 만들고 저장 답을 재사용한다. |
| `_compile_locked`, `compile_sibling_context`, `compile_sibling_result` | `wiki_compile.main`은 active 예약의 digest를 읽는다. `CompileWork.write_sibling`은 정확한 ticket을 읽고 `_writer_preflight_result`는 이전 digest의 동일 canonical 대상을 조회한다. `_publish_round` → `_write_round_candidate`가 `imageDigest`와 형제 순번을 묶는다. | `CompileLoop.real_writer`가 예약 인자를 전달한다. 최초/부활 게시 writer는 publish origin과 `reviewState`를 남긴다. 교체 writer는 교체 verify 행과 origin 없는 generation을 같은 tx에 넣는다. 두 writer 모두 `_compile_history`의 `compileSibling`·`compileAnswerDigest`를 보존한다. 출시 v1.1.16의 게시·교체 writer에는 두 필드가 없다. |
| `CompileWork.open`, `FrozenWork.answer`, `backfill_checkpoint` | `open_compile_work` → `process_job`, `_extract_for_job`, frozen/capacity checkpoint reader, `compile_writer_due`, `has_waiting_work`, `compile_sibling_context`, `backfill_checkpoint_bindings` | 현재 checkpoint writer는 `FrozenWork._save`, `CompileWork`의 답·분할·형제 예약·종결 기록, `CapacityWork._save`다. 파싱할 수 없는 상태는 scheduling과 정리에서 보존하고 실제 source owner가 `compile_checkpoint_corrupt` 정산으로 닫는다. `finish_claim`·retention이 완료 기록을 정리한다. 출시 v1.1.16의 `FrozenWork`·`CapacityWork`는 별도 소유 proof로 저장한다. P14는 출시 writer가 저장한 답을 현재 worker가 추가 추출 없이 게시하는 것을 확인한다. |
| `_run_split`, `_split_answer`, `call_paid` | `_run_split`과 `_split_answer`가 `_previous_split_entry`로 증명을 읽는다. `split_over_budget`가 `_split_answer`를 호출한다. 추출 `_attempts`와 검수 `_paid_verdict`도 `call_paid`를 호출한다. | `CompileLoop`가 유료 slot 쓰기 전 실패, 저장 답 재생과 권한 상실을 구분한다. 출시 archive의 `split_over_budget`·추출 worker·검수 worker가 구 `track_paid_attempt`와 `note_transport_failure` 행을 쓴다. 현 `track_paid_attempt`가 구 `entered/interrupted`를 진입 수로 이관한다. |
| `record_verify_verdict` | `_record_raw_verdict` 및 게시 보류 저장 | `Transient.test_p02_claim_loss_keeps_the_previous_paid_entry`가 claim 반환 후 같은 실제 writer의 거부를 확인한다. 출시 v1.1.16의 `_record_raw_verdict`도 같은 판정 행 writer를 사용한다. |

CodeGraphContext는 `repo_path`가 있어도 같은 이름의 다른 worktree 결과를 반환할 수 있다. 이 worktree의 절대 경로로 caller와 callee를 모두 제한하고, 동적 메서드 호출과 import는 `rg`로 확인한다.

일반·frozen·capacity의 카드 쓰기는 `_publish_round → _write_round_candidate → FrozenWork.write_sibling`에서 형제별 예약을 저장한 뒤 writer를 호출한다. 일반·frozen은 `put_backfill_checkpoint`, capacity는 `capacity_answer` suppression에 같은 `writerAttempts`를 저장한다. 현재 frozen source ID는 checkout binding과 분리해 checkpoint에 저장하므로 열린 행이 있으면 `prune_terminal`이 이를 보존한다. `work_availability → _writer_or_verify_due → compile_writer_due`는 예약 자체에서 다음 wake를 읽는다. `compile_writer_due`는 일반 checkpoint 키를 조회하고, `_resume_writer_due`는 보존된 partial 행의 frozen source ID 또는 capacity의 경로·route·revision으로 예약을 찾는다. `finish_claim`과 출시 `FrozenWork.open`은 같은 source payload를 읽고 frozen 키를 그대로 유지한다. 실제 재진입은 저장 예약에서만 승인한다. capacity는 `put_capacity_checkpoint`가 답과 예약을 저장하는 트랜잭션에서 source claim을 확인한다. 이전 저장 형식의 답을 가져올 때도 이 만료 검사를 거쳐 새 위치에 저장하고 기존 행을 정리한다. `has_waiting_work`는 capacity 예약을 포함하고 `_claim_order`는 due가 남은 행을 실행 가능 행 뒤로 보낸다. `finish_claim`은 checkout binding에 있는 source ID와 frozen 최상위 source ID를 모두 정리한다. v1.1.16 `FrozenWork.write_sibling`과 capacity writer는 답과 성공한 형제를 저장한다. 현재 reader는 출시 행에 `writerAttempts`가 없으면 첫 예약부터 시작한다. `AgePrune`은 열린 실제 source와 checkpoint에서 due와 보존 정리 전후의 최대 네 번을 각각 확인한다. `FrozenTargetHintReplay`는 v1.1.15 writer도 기존 frozen 키의 유료 응답을 재생해 재추출이 0인지 확인한다.

## B단계 설계 보완

기본표의 자동 예약, 폐기 증명, 환경별 재개 및 호출 한도에 아래 관측과 소급 사전검사를 적용한다. U1의 후보 규모는 약 15장이고 실제 적격 N은 인용 검사와 소유권 확인 뒤 확정한다. U3은 모델 ID 미확인 시 첫 판정으로 종료하고 카드 상세에 사유를 표시한다. 검수 프롬프트는 기존 템플릿을 사용한다. 분류·사전검사·전이 기록의 유료 adapter 진입은 모두 0회다. 같은 revision의 검사 실패를 처리하는 재생성 비용은 소급 검수 2N/16N과 별도로 표시한다. 구현은 보완 설계 승인 뒤 시작한다.

### inconclusive 사유 기록

- 유효한 `inconclusive`의 기존 검수 응답에서만 `inconclusiveReasonClass`를 계산한다. 기존 `_validated_verdict`의 검증이 먼저다. 이미 받은 사유 문자열의 정확한 코드 토큰 `infra`·`insufficient_evidence`·`partial_support`와, 실제 `supported` 값이 `true`와 `false`로 모두 존재하는 구조화 claim의 `partial_support` 증거를 사용한다. 코드 토큰은 trim과 ASCII 대소문자 정규화 뒤 전체 일치로만 인정한다. 자유문장·번역·부분 일치·누락과 서로 충돌하는 신호는 `unknown`이다. 전달 원문이 잘렸다는 관측만으로 사유를 추정하지 않는다.
- raw 판정 tx에 열거값을 함께 쓰고, 해당 판정이 종결되면 기존 `verify_verdict`의 같은 proof 및 감사 결과에 그 값을 전달한다. 교체 행과 정산 전 raw를 조회할 때는 그 행의 값을 쓴다. 이관된 값이 없으면 기존 `inconclusive`를 읽을 때 `unknown`으로 표시한다. timeout·127·형식 오류처럼 유효한 판정이 없는 결과는 기존 실행 실패 이유를 보존한다.
- 사유는 관측 필드다. 자동 예약 자격, U3, 폐기 연속성, 엔진 선택, 동등성 해시, retry·quota·cooldown, 소급 N에는 기존 판정과 proof를 사용한다. 같은 저장 답의 재개에서는 같은 열거값을 재사용한다. 호출 경계에서 읽는 모델·프롬프트와 기존 결과 파싱 규칙을 적용한다. [판정 검증과 저장](../../memvane/wiki/verify/wiki_verify_worker.py#L681)

### 인용 사전검사와 재생성 인계

1. **기존 판정에 묶인 인용을 사용한다.** 이관 및 미정산 카드 intent 복구 뒤, 계획 확정 전에 수행한다. 같은 현재 카드 SHA·게시 origin·canonical revision digest와 최신 확정 `inconclusive`에 정확히 연결된 review 행의 기존 raw `_verdict.claims`에서 `sourcePath`와 비어 있지 않은 `quote`를 가져온다. 인용이 있는 모든 claim을 검사하며 최소 하나의 검증 가능한 인용이 필요하다. 인용이 없었던 claim은 인용 검사 관측에서 빼고, 이 검사를 주장 전체의 검수 증명으로 사용하지 않는다. 이전 세대의 claim, `reasons` 문자열, `sourceSpans`의 해시만으로 인용을 복원하지 않는다. 출시판 종결 `verify_verdict`는 raw claim을 보존하지 않는 경로가 있으므로 exact proof만 남고 인용을 복구할 수 없는 경우에는 `quote_evidence_missing`으로 제외한다. [raw·종결 판정](../../memvane/wiki/verify/wiki_verify_worker.py#L822) · [종결 proof의 필드](../../memvane/wiki/verify/verdict_proof.py#L66)
2. **경로·원문 SHA·범위·문자열을 결정적으로 비교한다.** 기존 안전한 snapshot·route·skipPaths 규칙 아래 인용의 canonical 경로가 해당 proof의 원문 하나에 정확히 연결돼야 한다. 같은 읽기에서 전체 원문 바이트의 SHA-256을 저장 revision의 SHA와 대조하고, UTF-8로 안정적으로 읽힌 텍스트를 검사한다. 기록에 줄 범위가 있으면 1부터 시작하는 양끝 포함 정수 범위가 실제로 존재해야 하며 그 안에서 인용이 일치해야 한다. 범위가 없으면 같은 snapshot에서 유일한 일치를 찾아 줄 범위를 계산한다. 범위 밖의 일치나 여러 일치는 승인하지 않는다. 바이트 해시는 정규화 전에 정확히 비교한다. 문자열은 정확히 대조한 뒤 CRLF→LF와 Unicode NFC를 양쪽에 같은 순서로 적용한 대조까지만 허용한다. 공백 접기·대소문자 치환·부분 추정·의미 모델을 사용하지 않는다. 기존 claim 수·인용 길이·파일 읽기 한도를 넘거나 안정 읽기 조건을 충족하지 못하면 일부 인용만 승인하는 대신 확인 불가로 분류한다. [기존 인용 위치 계산과 한도](../../memvane/wiki/card/source_spans.py#L84) · [원문 snapshot](../../memvane/wiki/verify/wiki_verify_worker.py#L574)
3. **실패와 확인 불가를 N에서 제외한다.** 인용 없음, 경로·범위·문자열 불일치, 원문 SHA 변경, 읽기 불명을 각각 사유별로 집계한다. 최초 계획 tx는 대상과 같은 proof의 인용 결과 및 실패 대상별 재생성 인계를 한 번 확정한다. 기존 `verify_recheck`를 쓰되 소급 결정·인계 값은 별도 payload 필드에 결속한다. 다른 J1/J2 영수증의 상태·소유권·종결 증거를 덮지 않는다. 기존 정책에 따라 원문 삭제·제외·검수 경합으로 이미 제외된 대상에는 인용 인계를 만들지 않고 해당 흐름이 우선한다. 계획의 적격 N에는 검사 통과 대상만 들어가며, UI와 시작 전 로그는 인용 검사 제외와 재생성 인계 상태를 구별한다. plan commit 및 첫 claim 전에 같은 이미지·최신 판정·revision을 대조한다. 공개 뒤 입력이 달라지면 같은 영수증을 유료 0회로 취소한다. 기존 공개 계획의 N과 2N/16N은 그 시점의 스냅샷으로 보존하고, 실제 실행 가능 수에는 취소를 반영한다. 같은 계획에서 취소를 새 대상으로 채우지 않는다.
4. **같은 revision의 실패는 계획과 카드 세대당 재생성을 한 번 예약한다.** 일반 lifecycle은 변경 없는 현재 형식의 G를 다시 넣지 않는다. 계획 공개 뒤 인계 오너가 `verify_recheck` payload의 계획 ID·canonical 카드·게시 origin·revision proof와 현재 G·원문을 다시 대조한다. 검사에 실패한 인용의 경로 대신 기존 카드가 선언한 검증 가능한 원문 중 기존 수동 재컴파일과 같은 순서로 하나를 고른다. 같은 원문·revision의 열린 강제 재컴파일이 있으면 그 ID에 합류한다. 일반 작업은 같은 revision의 이력이 있으면 추출을 생략하므로, 그 카드 전용이 아닌 강제 재컴파일이 없으면 전용 `forceRecompile` 행을 하나 넣는다. 영수증의 소비 CAS와 source ID 연결·삽입을 한 원장 tx에 둔다. 중단 후에는 그 연결을 재사용한다. 원문이 바뀌거나 삭제된 경우 인계를 닫고 기존 refresh/retire에 넘긴다. 원문·route를 안전하게 확인할 수 없거나 제외된 경우에는 인계를 이유와 함께 닫는다. [원문이 바뀐 경우의 기존 enqueue](../../memvane/wiki/lifecycle/wiki_lifecycle.py#L484) · [수동 재컴파일 원문과 행](../../memvane/wiki/verify/manual_requeue.py#L218) · [원장 삽입](../../memvane/wiki/pipeline/store.py#L692)
5. **계획에서 연 작업은 추출 한 번과 실제 새 세대의 첫 검수 한 번을 센다.** 계획 공개 전 로그와 UI에서 이 건수와 2N/16N을 구분한다. 인계 작업은 기존 추출·writer·첫 검수 경로를 사용한다. 기존 안전한 writer가 영수증의 현재 G 한 장을 갱신할 때만 게시하며, 유료 split·새 페이지 judge·응답 결정적 거절 뒤 재추출로 확장하지 않는다. source claim과 게시 직전에 원래 G와 원문 revision을 다시 확인한다. 기존 paid-attempt와 J1 행을 인계에 연결해 같은 작업에서 추출과 첫 검수에 각각 잠재 유료 진입을 한 번만 허용한다. 증명된 미실행은 기존 무과금 증명과 due 규칙을 사용한다. 잠재 유료 진입 뒤 중단되면 저장된 답과 게시 intent만 복구한다. 복구할 답·효과가 없거나 같은 세대가 한 번 더 검사에 실패하면 재진입 없이 사유를 종결 기록하고 열린 인계를 0건으로 만든다. G가 남으면 카드 상세에 종결 이유를 표시한다. 같은 G의 영수증은 source 행 보존 정리 뒤에도 유지한다. 실제 새 세대가 게시되면 같은 계획에 다시 선정되지 않는다. 그 세대에서 생기는 정규 자동 J2는 일반 최초 판정 정책의 별도 작업이다. 독립적으로 먼저 열린 일반 source 작업에 합류한 경우 그 작업의 호출은 일반 경로에서만 센다.

- 나중에 승인된 계획도 같은 canonical 카드·게시 origin·revision proof에 이미 소비한 재생성의 종결 영수증이 있는지 확인한다. 계획 확정과 source 삽입 CAS에서 이 영수증을 확인하면 같은 G의 인계를 다시 열지 않는다. 필요한 재생성은 원문 변경이나 기존 수동 재컴파일 경로에서 시작한다(R47).
- 최초 사전검사에서 일시 I/O로 원문을 읽지 못하면 계획 확정 전에 같은 후보와 proof를 다음 pass에서 한 번만 확인한다. 계획 초안에 확인 대기와 재확인 사용 여부를 남겨 owner 재시작으로 횟수가 늘지 않게 한다. 재확인이 이미 시작됐고 결과가 남지 않았거나 I/O 실패가 반복되면 이번 계획에서 `일시 확인 불가`로 제외를 확정하고 열린 인계 0으로 닫는다. 이 사유는 나중에 승인된 계획에서 다시 확인할 수 있다. 재확인에서 읽기가 복구되면 같은 입력 증명을 대조해 인용 검사 결과로 선정이나 인계를 확정한다. 최초 검사와 재확인 중에는 소급 claim과 유료 호출이 각각 0이다(R38).

사전검사는 같은 원문 revision에 인용을 결속한다. 검수에 전달하는 원문 범위와 절단 규칙은 기존 J1/J2 입력 동등성 검사를 따른다.

### 1차→2차 판정 전이 기록

- 동일 영수증이 소유한 J1·J2를 기준으로 J2의 유효 판정이 V·D·kept로 정산되는 순간 한 건을 기록한다. 공통 키는 계획 구분(일반 자동 또는 소급)·게시 세대·J1/J2 ID다. 첫 판정과 둘째 판정의 실제 값, 해당하는 `inconclusiveReasonClass`, 둘째 정산(`verified`·`discarded`·`kept`)을 각각 남긴다. 같은 카드에서 J2가 두 부정 조건으로 폐기되면 `inconclusive→discarded`로 센다. 둘째 판정이 `inconclusive`이고 G에 남으면 `inconclusive→inconclusive`로 센다. 둘째 `fail`로 보존된 G는 `inconclusive→kept(fail)`로 구별한다. 소급 첫 `fail`은 같은 모양으로 별도 집계한다. 소급 이전의 과거 판정은 전이의 첫 판정으로 세지 않는다.
- 기존 `verify_recheck` 종결 CAS를 전이의 단일 writer로 삼는다. V/D에서 실제 교환이나 기존 intent 복구가 확인되고 나서, kept에서는 실제 proof·종결 갱신과 함께 `audit_events`의 기존 `verify_log` kind에 전용 `event=wiki.verify.transition` payload를 같은 tx로 append한다. 감사 payload의 전이 값은 전용 블록에 넣고, 기존 감사 복구 reader가 사용하는 최상위 `result`·`verdict` 및 대상 식별 필드 형태를 사용하지 않는다. 호스트 정보 원문·인용·카드 본문을 복제하지 않는다. CAS 재시도·교환 복구·같은 초의 다른 영수증을 원장 키로 구별한다. rollback은 전이 0건, 재개 성공은 1건이다. raw 답, `publish_held`, 미실행 대기, U3·정산 소진·취소에서 전이 0건이다.
- `memvane:logs`는 기존 확인된 프로젝트 route에서 읽기 전용으로 사건 종류를 조회해 일반·소급의 전이를 집계한다. 기존 `verify_log`의 시간·건수 보존 범위에서 조회하고 읽기 불가와 조회 범위의 0건을 구분한다. 감사 정리는 집계 범위에만 영향을 준다. 전이의 전용 payload는 기존 검수 이력 복구나 유료 예약의 증거에 쓰지 않는다. [기존 감사 reader](../../memvane/wiki/pipeline/store.py#L506) · [로그 진입점](../../skills/logs/scripts/logs.py)

### 보완 조합표

아래에서 **현**은 이번 자동 검수 또는 소급 처리를 뜻한다. 각 줄의 유료 수는 해당 fixture의 판정 진입 수이고, 사전검사·인계 예약·전이 기록·이미 저장된 답의 게시 재개는 0회다. 재생성의 추출과 새 세대 첫 검수는 해당하는 칸에 별도 표기한다.

| 칸 | 입력과 경합 | 기대 결과 | 유료 검수 호출 |
| --- | --- | --- | --- |
| A31 | 현재 일반 J1의 유효 `inconclusive`, 사유 코드 `infra`·`insufficient_evidence` 각 fixture | 각각 같은 분류를 raw와 종결에 기록. 자격에 맞는 동일 J2 1개, 그 통과로 V. retry·engine·proof 변화 0 | 각 2 |
| A32 | J1 `inconclusive`, 구조화 true/false claim 혼재. 별도 fixture는 부분 지지 코드만 있음 | 둘 다 `partial_support`, 일반 J2 1개. 같은 환경에서 둘째 부정이면 D, 분류에 따른 우회 0 | 각 2 |
| A33 | J1 `inconclusive`, 빈 사유·번역 문장·서로 충돌한 코드 각 fixture | `unknown`과 최초 판정을 보존, 자격 있는 J2 1개. J2 통과로 V | 각 2 |
| A34 | J1의 먼저 기록된 transport timeout 뒤 같은 행에서 유효 `inconclusive`, 이어서 J2 통과 | timeout에는 분류 없음, 유효 판정에만 분류 1건. transport 기록과 기존 due 유지 | J1 잠재 유료 1 + J1 판정 1 + J2 1 = 3 |
| A35 | `kind: replace` 유효 `inconclusive`, 별도 fixture는 일반 review의 invalid verdict | replace는 교체 행에만 사유 분류·기존 V 유지·J2 0. invalid 응답은 비판정·사유 분류 없음·J2 0 | 각 1 |
| B47 | J1 raw 분류 저장 뒤 예약 tx 전 종료. 별도 fixture는 예약 tx rollback | 재개가 같은 클래스와 J1로 J2 한 행을 확정. J1 재호출 0, J2 통과 전 전이 0 | 각 2 |
| B48 | J2 raw `pass` 저장 뒤 publish 전 종료, 같은 답으로 V 확인 | 미정산 중 전이 0. V 확인과 종결 후 `inconclusive→verified` 1건 | 2 |
| B49 | J2의 V 또는 D 교환 뒤 종결 tx 전, 그리고 종결 tx rollback에서 중단 | 실제 효과를 원래 행으로 복구. 영수증 정산과 감사 append가 함께 확정되고 전이 정확히 1건. 두 번째 게시·교환·adapter 0 | 각 2 |
| B50 | 종결 tx 직후 프로세스 종료. 같은 세대 반복 replay, 이후 두 다른 세대가 같은 초에 독립 정산 | 첫 행 재정산으로 추가 전이 0. 이후 두 세대는 다른 J1/J2 키로 각 1건. 감사 정리 뒤 작업 재예약 0 | 최초 경로 2 / 다른 두 세대 각 2 |
| B51 | 둘째 `inconclusive`. 같은 호스트인 폐기 자격 충족 fixture와 호스트가 바뀐 kept fixture | D에는 `inconclusive→discarded` 1건, kept에는 `inconclusive→inconclusive` 1건. 양쪽 모두 raw 둘째 판정 보존·J3 0 | 각 2 |
| B52 | 둘째 `fail`이 호스트 증명 소실로 G에 머묾 | `inconclusive→kept(fail)` 1건. D·J3 및 `inconclusive→inconclusive` 집계 0 | 2 |
| B53 | J2가 환경 불가로 유료 0회 대기. 별도 종료 fixture는 같은 구간에서 raw 없이 두 번 중단(B08), 또는 네 구간마다 중단 뒤 timeout으로 소진(R23) | 미정산 중 전이 0. 환경이 실제 복구된 같은 J2가 V를 정산한 fixture에서만 1건. 종료 두 변형은 J2 종결 1·전이 0·J3 0 | 환경 대기 J1 1, 복구 포함 2 / 종료 J1 1 + J2 잠재 유료 2 또는 8 = 3 또는 9 |
| B54 | J2 raw 부정 뒤 A→B가 관측되고, 새 카드 이미지의 일반 검수 1회가 통과해 먼저 게시됨 | 옛 J2를 미정산으로 닫고 새 V 유지. 옛 raw에 대한 V/D/kept 전이 0 | 옛 2 + 새 일반 검수 1 |
| C31 | 업그레이드 뒤 옛 `inconclusive` leaf에 분류·전이 없음. 인용 검사 통과 후 소급 새 J1 `inconclusive`·J2 통과 | 옛 분류 표시는 `unknown`, 옛 판정에 대해 전이 0. 새 영수증 안의 전이만 1건 | 기존 판정 1 + 현 소급 2 |
| C32 | 일반 최초 `inconclusive`가 유효하나 실제 verify 모델 ID가 미확인 | 사유 분류는 기존 응답에서 계산해 기록. 카드 상세의 U3 이유, J2·전이·자동 재시도 0 | 1 |
| C33 | C32 종결 후 모델/호스트 관측 값이 바뀐 채 같은 proof에서 reconcile을 반복 | 기존 J1·U3 사유를 읽고 같은 세대의 J2·전이 추가 0. 승인된 별도 소급 멤버나 실제 새 세대만 기존 진입 자격을 판단 | 최초 1 + 이후 0 |
| R33 | 최신 기존 `inconclusive`와 정확히 연결된 raw에 원문·줄 범위·인용이 정확히 맞음 | 인용 통과 1·N=1·공개 최대 2/16. 공개 뒤 새 J1 통과로 V, J2/전이 0 | 기존 1 + 현 1 |
| R34 | 같은 SHA의 원문 snapshot에서 CRLF/LF·NFC만 달라짐. 범위가 없고 정규화 일치가 유일함 | 줄 범위 확정·N=1, 새 두 판정에서만 전이 1건. 사전검사 호출 0 | 기존 1 + 현 2 |
| R35 | 실 출시 writer의 `inconclusive` suppression은 남았지만 terminal raw가 retention으로 삭제되거나 claim에 비어 있지 않은 인용 없음. 카드와 같은 revision의 원문은 증명됨 | `quote_evidence_missing`·N=0·재생성 source 행 1. 예전 통과나 다른 세대 인용 대입 0. 새 세대 첫 통과로 V·열린 인계 0 | 각 기존 검수 1 + 소급 0 + 추출 1 + 새 세대 첫 검수 1 |
| R36 | 현재 판정의 인용 경로가 대상 revision에 없거나, 줄 범위가 원문 밖이거나, 범위가 없고 유일 일치도 없음. 선언된 원문 SHA는 그대로 | 각 경로·범위 사유로 N=0. 선언된 원문의 같은 revision에 source 행 1. 원래 G의 새 세대 첫 통과로 V·열린 인계 0 | 각 기존 검수 1 + 소급 0 + 추출 1 + 새 세대 첫 검수 1 |
| R37 | 같은 경로의 원문 SHA가 바뀜. 별도 같은 revision fixture에서 인용 문자열 불일치 또는 동일 인용 여러 곳 | 각 N=0. SHA 변경은 기존 refresh가 소유하고 같은 revision 인계 0. 문자열·위치 불일치는 같은 revision source 행 1·새 세대 첫 통과로 V·열린 인계 0 | 각 기존 검수 1 + 소급 0. SHA 변경은 일반 refresh의 추출 1 + 새 세대 첫 검수 1. 같은 revision은 인계의 추출 1 + 새 세대 첫 검수 1 |
| R38 | 최초 인용 검사에서 일시 I/O로 원문을 읽지 못함. 다음 pass에서 같은 원문을 읽고 인용이 통과하거나, I/O 실패가 반복되거나, 재확인 시작 뒤 결과 없이 중단되는 변형. 별도 fixture에서 경로가 제외되거나 계획 뒤 원문이 삭제됨. 선정·인계 판단까지만 실행 | 같은 계획에서 재확인 최대 1회. 복구 후 인용 통과는 N=1. 재확인 실패·미정산은 이번 계획에서 `일시 확인 불가`·N=0·열린 인계 0으로 끝내고, 같은 계획의 후속 pass와 owner 재시작에서 재확인 0. 제외와 삭제는 기존 제외/retire가 소유. 이 fixture에서 새 source 행과 소급 claim은 각각 0 | 각 기존 검수 1 + 현 0. 최초 검사·재확인·선정에서 유료 호출 0 |
| R39 | 같은 revision 인계에서 계획 tx 및 인계 소비/source 삽입 tx의 커밋 전후 중단. 별도 fixture에서 추출 또는 첫 검수의 답을 저장한 직후 중단 | 롤백 때 삽입 0. 복구 후 같은 계획 N=0·인계 1·source ID 1. 저장 답으로 게시만 재개해 V 1·열린 인계 0. 각 replay에서 추가 행과 호출 0 | 각 기존 검수 1 + 소급 0 + 추출 1 + 새 세대 첫 검수 1 |
| R40 | 인용 검사 통과 직후부터 계획 commit 전에 카드 이미지·최신 판정·revision 중 하나 변경 | old proof를 제외해 계획 N=0, 이후 기존 refresh 또는 새 판정이 우선. 오래된 인용 검사 통과로 claim 0 | 기존 1 + 현 소급 0 |
| R41 | 계획 N=1 공개 후 첫 claim 전에 원문 변경, 별도 fixture는 원문 삭제 | 기존 공개 최대 2/16을 스냅샷으로 보존. 현재 실행 가능 0·취소 1, 소급 J1/J2·전이 0. 일반 refresh/retire가 담당 | 각 기존 1 + 현 소급 0 |
| R42 | 인계 전에 같은 source·revision의 강제 또는 비강제 작업이 열림. 별도 fixture는 원문이 바뀌어 새 revision 일반 refresh를 예약 | 강제 작업과만 합류한다. 이력이 있는 비강제 작업은 무과금 종료하고 전용 인계가 한 번 실행된다. 변경한 revision은 새 refresh가 소유한다. V 1·열린 인계 0 | 기존 검수 1 + 실행한 추출 1 + 첫 검수 1 |
| R43 | 인용 검사 통과·N=1, 새 첫 판정 `inconclusive`에서 모델 ID를 확인할 수 없음 | 소급 J1 1·J2 0, U3 사유와 첫 분류만 표시, 전이 0. 같은 환경 재관측·재시작에서도 추가 0 | 기존 1 + 현 1 |
| R44 | 같은 revision의 재생성 추출이 유효 후보를 내지 않아 원래 G가 남음. source 행 보존 정리 뒤에도 같은 원래 세대의 인용 검사 실패를 반복해서 관측 | 카드 상세와 인계 영수증에 재생성 실패 종결. N=0, 원래 세대 G 1, 인계 종결 1, 추가 source 행·검수·열린 인계 0 | 기존 검수 1 + 소급 0 + 추출 1 + 새 세대 첫 검수 0 |
| R45 | 같은 revision 인계 작업에서 추출의 잠재 유료 진입 뒤 저장 답 없이 중단. 별도 fixture는 새 G를 게시한 뒤 첫 검수의 잠재 유료 진입에서 같은 중단 | 각 기존 checkpoint·intent를 확인하고 복구할 답이 없으면 단계별 이유를 종결 기록. 각각 원래/새 G 1·열린 인계 0. 새 G의 카드 상세에 「재생성 세대 첫 검수 1회 소진」 표시. 반복 pass에서 동일 단계 진입과 새 source·검수 행 0 | 기존 검수는 각 1, 소급 각 0. 추출 중단은 잠재 추출 1 + 새 세대 검수 0, 검수 중단은 추출 1 + 잠재 새 세대 첫 검수 1 |
| R46 | 같은 revision 인계 source를 예약한 뒤 claim 전에 원문을 변경. 별도 fixture는 추출 답을 저장한 뒤 게시 전에 원문을 삭제. 기존 refresh/retire 인계까지만 실행 | 원래 인계 종결·열린 인계 0. 기존 refresh 또는 retire에 소유권 인계. 구 revision의 새 세대 게시와 검수는 0 | 각 기존 검수 1 + 소급 0 + 인계 첫 검수 0. claim 전 변경은 인계 추출 0, 게시 전 삭제는 인계 추출 1 |
| R47 | R44에서 재생성을 종결한 G와 같은 revision을, 기존 source 행 보존 정리 뒤 승인된 다른 계획에서 다시 만남 | 계획 ID가 달라도 같은 카드 세대의 종결 영수증 1을 읽음. 새 계획의 이 카드에 대한 N=0, 새 인계·source 행·검수 행 0. 반복 pass와 재시작 뒤에도 같은 G 1·열린 인계 0 | 기존 검수 1 + 이전 계획 추출 1. 이전 계획의 새 세대 첫 검수 0. 새 계획의 추출·검수 각 0 |
| P15a | 다른 카드의 일반 replace와 무과금 대기 J2를 같은 상태로 만들고 일반 resume·일반 reload를 먼저 실행 | 일반 replace만 기존 조건으로 같은 ID가 재개. J2는 CAS 없이 움직이지 않고 J3 0. 자동 reconcile 뒤 기존 J2가 한 번 실행 | 준비 J1 1 + 재개 일반 replace 1 + J2 1 |
| P15b | 다른 카드의 일반 replace와 소급 J2의 무과금 복구 대기에서 자동 reconcile부터 실행. 뒤이어 일반 resume·sync 보고가 같은 힌트를 봄 | 기존 J2 한 행과 한 claim, 일반 replace는 독립적으로 같은 ID를 사용. 두 reader의 중복 enqueue·중복 wake·서로의 proof 변경 0 | 이전 판정 1 + 현 소급 J1/J2 2 + 일반 replace 1 |
| P15c | J2 raw `pass` 게시 보류 중 같은 대상의 일반 replace가 새 이미지 게시를 먼저 완료 | J2 옛 이미지의 V 게시 0, 새 이미지 V 1, J2를 닫고 옛 J2의 전이 0. 이미 저장된 결과의 재호출·J3 0 | 옛 J1/J2 2 + 일반 replace 기존 검수 1 + 복구 0 |
| P15d | 정상 J2의 자동 CAS 제안 뒤 재시작, 별도 fixture는 오래된 claim 또는 일반 wake가 같은 target을 사용 | 영수증의 job ID와 현재 claim의 CAS를 대조. 일치하는 자동 owner만 저장 답을 게시해 전이 1건, 오래된 claim의 쓰기·호출·추가 행 0 | 준비 J1/J2 2 + 게시 재개 0 |

보완표는 A 5개·B 8개·C 3개·R 15개·P15 교차 4개를 포함한다. 기본표의 P36–P42까지 합쳐 총 198개다. 기본표에서 R01·R07·P15의 사전 조건과 단정을 보강한다.

### 보완 시험 진입점

- A31–A35·C31–C33·R43은 실제 verify writer에 가짜 adapter 응답을 공급한다. raw·종결 proof·감사의 열거값과 카드 상세의 이유, 유료 진입 및 예약 건수를 각각 센다. 출시 입력은 실제 태그 writer와 retention reader를 거친다. 일반 invalid·replace가 전이나 자동 J2를 열지 않는 것도 단정한다.
- B47–B54는 기존 raw writer, publish/discard intent, 종결 CAS의 실제 쓰기를 경계마다 중단한다. 조회는 `memvane:logs`의 readonly reader를 격리 프로젝트에서 호출하고, 원장 사건 수 및 집계와 adapter 호출 수를 대조한다. 같은 초·로그 보존 정리·유료 판정 미정산에서 기존 카드의 판정 이력과 전이를 별개로 센다.
- R33–R42·R44–R47은 실제 카드·source snapshot·과거 review writer로 인용을 만든다. 실제 archive/retention을 사용해 raw가 없는 입력을 구성한다. 계획·소비 tx의 전후와 추출·검수의 답 쓰기 경계를 중단하고 claim·게시 앞에서 원문을 변경하거나 삭제한다. 로그·UI의 사유별 숫자, 동일 source ID와 종결 영수증, 후속 pass의 새 행 0을 확인한다. R38은 일시 I/O 변형의 재확인 횟수와 제외 사유를, R45는 새 G의 카드 상세 이유를, R47은 계획 변경 뒤 인계와 호출의 증분 0을 단정한다. 사전검사와 인계 예약의 adapter 진입 0, 소급 최대치와 재생성 추출·검수의 별도 집계를 단정한다.
- P15a–P15d는 기존 `resume_environment_reviews`와 일반 reload·sync wake, 새 자동 reconcile을 모두 사용한다. 각각의 실제 publish/replace writer가 남긴 job ID·claim·proof, `deferred` 소유·wake 및 완료 결과를 비교한다. 동일 대상의 실제 교환과 오래된 claim에서 다른 writer의 값을 덮지 않는지 확인한다. [기존 환경 재개](../../memvane/wiki/pipeline/verify_queue.py#L70) · [일반 복구 분류](../../memvane/wiki/pipeline/review_reload.py#L433)

## B단계 구현 확인

### CGC 영향과 영속 데이터

| 영속 데이터·기호 | 제품 writer·reader | 시험 호출부와 출시 입력 |
| --- | --- | --- |
| 첫 게시 `card_generations.initialReviewJobId`, `_publishOrigin` | `wiki_compile`의 첫 게시와 부활 → `publish_first_card` → `append_first_review`와 `publish_card` → `finish_publish_txn`. `_queue_unsettled`·`_append_manual`의 `bind_first_review`가 비활성 게시나 무과금 증거가 있는 첫 행을 결속한다. `reserve_followup`·`_published_generation_matches`·`_generation_entry`·상세 조회가 읽는다. | `test_review_rows`, `test_discard_transition`, `test_compile_loop_110`가 실제 큐와 게시를 거친다. v1.1.16 `publish_first_card`는 `_publishOrigin`과 게시 generation을 쓰며 `initialReviewJobId`는 없다. v1.1.2 JSONL manifest는 이관 writer가 읽는다. |
| `verify_jobs._verdict`, `verifyInput`, `inconclusiveReasonClass` | `run_adapter`·`emit_verdict`의 내장 실행 모델·effort·프롬프트 해시 → `run_extractor` → `_invoke_review_plan`·`_with_observed_verify_input` → `_record_raw_verdict`·`record_verify_verdict`. `process_row`, `_commit_kept_atomic`, `verdict_row_from_job`, `match_verify_outcome`가 정산 및 조회에 쓴다. | `test_adapter_effort`·`test_adapter_isolation`은 실제 adapter 경계를 사용한다. `test_discard_transition`·`test_wiki_verify_worker`는 가짜 provider 위의 실제 raw writer를 사용한다. v1.1.16 `_record_raw_verdict`는 raw와 기존 `verify_verdict`를 쓰며 실행 동등성 및 사유 분류 필드는 없다. |
| `verify_recheck`, 기존 `verify_jobs` 상태와 paid-attempt | `commit_negative_kept_and_finish`는 최초 행·영수증·두 번째 행을 함께 쓴다. `claim_verify_batch`, `recover_dead_claims`, `stop_exhausted_auto_review`, `finish_verify_job`, `_commit_discard_stage3`가 큐와 정산 경계를 소유한다. `resume_auto_reviews`는 자동 환경·게시 보류를 재개한다. `review_reload`, `selected_execution`, `product_sync_worker`, `prune_terminal`·`prune_absent_progress`, 카드 상세가 읽는다. `_start_paid_attempt`·`track_paid_attempt`는 새 세대 재생성의 단일 잠재 진입을 기존 원장에 둔다. | `test_pipeline_store`·`test_retention`과 `test_discard_transition`의 제품 writer fixture가 사용한다. v1.1.16 `claim_verify_batch`·`finish_verify_job`·`_commit_discard_stage3`·`track_paid_attempt`는 기존 원장만 쓴다. 구 worker 동시 실행은 지원하지 않는다. |
| `stop_exhausted_review`, `_first_review_anchor` | `recover_dead_claims`·`stop_exhausted_auto_review`는 마지막 정산 claim 소진 시 유료 J1의 판정을 `write_review_suppression`으로 보존한다. 이미지와 원장 inode가 달라도 publish 세대와 원문 proof가 이어지면 `write_receipt`가 소유권 변경을 기록한다. `record_unpaid_first`·`reserve_followup`도 anchor를 읽고 `review_reload`의 reconcile·카드 상세가 영수증과 판정을 읽는다. v1.1.16은 `commit_negative_kept_and_finish` 등에서 기존 `verify_verdict`를 쓰며 이 영수증을 읽지 않는다. | `AutomaticRecheckTests.test_unowned_first_verdict_survives_settlement_exhaustion_without_recharging`은 실제 publish, claim, dead-owner 회수, reconcile을 거친다. |
| `stop_exhausted_auto_review(already_settled)`, `drop_jobs(claimed_only)` | 제품 호출부는 `wiki_verify_worker._drop_exhausted_claims`(`already_settled=True`와 `claimed_only=True`를 넘김)와 `_process_claimed_review`(기본값)다. `drop_jobs`의 다른 제품 호출부 `ledger_queue.claim`은 기본값이라 동작이 같다. 잠금 밖 동시 `verify.run()`이 같은 소진 claim 목록을 받으면 먼저 닫은 쪽의 `done/auto_reverify_stopped`와 J1 판정을 뒤 호출이 일반 review로 덮어쓰지 않는다. 쓰기 반환값은 Rule 1(`stop_exhausted_auto_review`는 영수증과 같은 tx)이다. | `AutomaticRecheckTests`의 `test_concurrent_verify_run_cannot_reopen_a_settled_exhausted_automatic_review`(J1 raw 판정)와 `test_concurrent_verify_run_cannot_overwrite_the_verdict_of_a_settled_second_review`(판정 없는 J2)가 실제 `claim_verify_batch`·`recover_dead_claims`로 만든 소진 목록을 두 번 처리한다. `test_pipeline_store`의 `test_claimed_only_drop_leaves_a_row_another_owner_settled`가 `claimed_only`를 단정하고, `test_pipeline_store`·`test_manual_requeue`·`test_wiki_auto_maintenance`·`test_pipeline_summary`·`test_retention`의 `drop_jobs` 호출은 기본값을 쓴다. |
| 소급 `pipeline_meta.wiki_verify_retroactive_1117`, 소급·재생성 영수증, source 작업 | `prepare_plan` → `publish_recheck_plan`·`consume_recheck_plan_entry`. `process_job`·`_attempts`·`_publish_extracted`와 `compile_sibling_context`·`_writer_preflight_result`가 한 G와 source claim에 결속한다. `publish_first_card`가 새 세대와 첫 검수를 쓰고 `finish_claim`이 인계를 닫는다. `pipeline_summary`·`wiki_adapters`·대시보드가 공개값을 읽는다. | 출시 v1.1.16 archive의 실제 게시·검수 writer를 사용한 `test_discard_transition`과 `test_compile_loop_110`로 소급 입력을 만든다. 출시 `_insert_job`·`finish_claim`·`FrozenWork`는 기존 source 행과 checkpoint를 쓴다. 출시 writer는 소급 표지나 영수증을 쓰지 않는다. |
| `audit_events.kind=verify_log`의 `wiki.verify.transition`·`wiki.verify.retroactive.plan` | `settle_followup`·`publish_plan`이 같은 트랜잭션에 쓴다. `verify_transition_counts`·`skills/logs/scripts/logs.py verify-transitions`·`prune_audit`가 읽는다. 상태 복구 reader에는 기존 `verdict`·`result` 필드를 제공하지 않는다. | `test_discard_transition`가 트랜잭션 경계와 한 건의 전이를 대조한다. v1.1.16 `log_verdict`는 일반 검수 감사 행을 쓴다. |
| 카드 frontmatter `status`, `publish_txns`, discard intent | `publish_first_card`·`publish_card`·`_commit_verified_image`·`discard_card_exchange`가 기존 게시 스탬프와 저장 intent를 사용한다. `recover_card_intents`·`process_row`·`auto_resume_state`와 freshness·lifecycle·대시보드가 상태를 읽는다. | `test_discard_transition`·`test_wiki_verify_worker`·`test_compile_loop_110`이 게시 및 교환을 확인한다. v1.1.16의 `publish_card`·`stamp_verification`·`discard_card_exchange`가 같은 게시·상태 구조를 쓴다. |
| 자동 claim·비판정·단일 재생성 슬롯 | `_commit_verified_image`는 `_publish_pass`가 넘긴 `automatic_review_claim_current`에서 현재 claim과 영수증을 다시 확인한다. `_obtain_verdict`의 `_finish_non_verdict`는 자동 경로의 기존 판정 proof를 보존하고 `finish_verify_job`에서 종결한다. `track_paid_attempt`은 단일 슬롯 소진을 기록하고 `finish_claim`의 `settle_regeneration_source`가 이를 읽는다. | `test_discard_transition`·`test_compile_loop_110`가 만료 claim, 잘못된 자동 응답, 응답 저장 전 중단을 계수한다. 출시 v1.1.16은 현재 J1/J2 소유권과 단일 재생성 슬롯을 쓰지 않는다. |

제품 호출 관계에서 `_publish_extracted`는 `process_job`에서 호출되며, `regeneration_candidates`는 일반 writer의 `build_identity_index`·`lookup_identity`를 사용한다. `_bind_writer_ticket`을 호출하는 writer `main`은 재생성용 추출 응답의 명시 경로를 제거하고, `_writer_preflight_result`가 일반 identity 해석 결과와 인계 대상을 대조한다. `reject_regeneration_source`·`drop_jobs`·`finish_claim`은 source 소유권 아래 `settle_regeneration_source`를 호출한다. `prepare_plan`·`_publish_current_plan`이 사용하는 `_current_member`는 일시 I/O와 변경된 입력을 구분한다. 저장 pass의 재개를 읽는 verify worker와 wake reader는 기존 원문 복귀 계약을 따른다. 추출 답이 비면 `finish_claim`이 `regeneration_no_card`를 정산한다. `_last_raw`의 제품 호출부는 `_inventory → _proposal`이다. `verify_job_records`와 `verify_verdict`를 읽으며, `v1.1.2`의 native hold 완료는 JSONL 감사로 이관한다. 이관된 manifest에는 `v1.1.16 enqueue_manual_review`·`record_verify_verdict`가 현재 카드 SHA·전체 원문 revision·raw·종결 판정을 남긴다. 해당 행의 게시 origin이 비어 있어도 동일한 manifest·원문 범위 안에서 인용 검사에 쓸 수 있다.

| 칸과 검증 범위 | 기대 상태와 유료 진입 |
| --- | --- |
| R35 후보 identity | `[다른 후보, 일치 후보]`는 원래 카드만 게시한다. 미일치·여러 일치는 `regeneration_candidate_rejected`로 닫고 원본을 보존한다. 소급 검수 0, 각 추출 1, 게시한 경우의 첫 검수 1, 거절 검수 0. |
| R38 공개 후 I/O | 공개 인원과 비용을 고정한다. 소비가 일시적으로 실패하면 영수증에 표시하고 다음 pass에 한 번만 다시 읽는다. 실패가 반복되면 `plan_input_unavailable`로 끝낸다. 재확인과 종료 모두 유료 0. |
| R42 합류 | 실제 처리 revision 또는 예약 revision이 동일한 강제 source에 합류한다. revision 없는 행, 비강제 행과 다른 카드의 전용 인계는 합류 대상에서 제외한다. 정확히 합류한 작업이 기존 이미지의 같은 source revision으로 교체를 예약하면 `regenerated_pending_review`로 인계를 닫는다. 일반 추출 1과 교체 검수 1, 인계 추가 0. |
| R45 source claim과 후속 검수 | source claim 소진 시 drop tx에서 `regeneration_source_exhausted`로 닫는다. 잠재 유료 진입 전 중단 fixture는 추출·검수 각 0. 재생성 세대에서 J1이 `inconclusive`이면 단일 슬롯 표지는 J1에서만 쓴다. J2 전송 실패 fixture는 추출 1·첫 검수 1·같은 J2의 timeout과 통과 각 1. |

`consume_plan_entry`는 `append_compile_unless_open`이 쓴 강제 행과 일반 intake가 쓴 관측 행을 구분한다. `process_job → capture_current_source`와 `_publish_extracted`는 변경 입력을 같은 source claim 아래 `reject_regeneration_source`에서 닫는다. 이 writer는 `regeneration_input_changed`를 영수증에 저장하고, `verify_outcome_index`와 카드 상세가 사유를 읽는다. `_inventory → _proposal`은 같은 origin의 종결 영수증을 읽고 다시 선별하지 않으며 `publish_plan`에서도 같은 검사를 트랜잭션 안에서 수행한다. `CompileLoop`는 v1.1.16 게시·검수 writer와 현재 intake·소급 source writer를 사용한다. 출시 태그의 원장은 인계 표지와 새 종결 사유 없이 읽힌다.

### B단계 시험 매핑

구조 검사는 등록된 제품 모듈과 기존 크기·공개 API 한도를 사용한다. 기존 `review_reload`에는 세대 결속, `verify_queue`에는 소급·재개 트랜잭션, `review_queue`에는 후보 수집과 계획 공개, `verification_stamp`에는 원문 스냅샷·인용 검사, `verdict_proof`에는 proof와 전이 조회를 둔다. 예약 rollback 시험은 격리 fixture의 SQLite 트리거로 실제 삽입을 실패시키며, 판정용 행은 실제 writer가 만든다.

표의 메서드는 실제 writer가 쓴 행, 가짜 어댑터의 유료 진입 수, 원장·카드 상태를 대조한다. 같은 메서드가 여러 칸에 있는 경우에는 칸 설명의 변형을 확인한다.

| 칸과 확인 범위 | 시험 파일과 메서드 |
| --- | --- |
| A01–A03 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_automatic_recheck_runs_once_for_the_publish_generation` |
| A12 (검수 비활성) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_verify_disabled_after_the_first_verdict_closes_the_unpaid_followup` |
| A13·A26 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_both_first_review_writers_bind_the_disabled_publication` |
| A20 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_same_time_and_bytes_from_a_new_publication_create_a_distinct_automatic_review` |
| A30 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_first_review_zero_charge_receipt_outlives_the_terminal_job_and_resumes` |
| A31–A33 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_reason_class_is_observational_for_all_valid_first_verdicts` |
| B01 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_first_queue_commit_without_publication_cannot_become_the_automatic_anchor` |
| B03, B47 (예약 rollback) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_uncommitted_automatic_reservation_reuses_the_saved_first_verdict` |
| B05–B08 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_second_review_replays_after_each_pre_raw_crash_boundary` |
| B09, B10·B48–B49 (게시 전후 재개) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_second_pass_recovery_uses_the_original_render_and_audits_once` |
| B19–B20 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_retention_keeps_the_first_review_while_its_followup_is_open` |
| B24, B34·B53 (실패 환경 반복과 복구) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_automatic_review_waits_for_a_new_environment_after_proven_cli_absence` |
| B31 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_automatic_pass_waits_for_the_same_source_and_reuses_the_answer` |
| B51 (호스트 변경 후 kept), B52, C04 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_host_fingerprint_limits_only_automatic_discard` |
| C01 (엔진·선택 모드·adapter·모델·effort·프롬프트·원문 길이) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_verify_input_change_closes_the_same_automatic_review_before_charging` |
| C03 (모델 ID), C32 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_unknown_model_keeps_the_first_inconclusive_and_records_why` |
| C09·C27, R18·R33 (v1.1.16 첫 `fail` 변형) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_plan_publishes_its_estimate_before_the_first_claim` |
| R22·R26 (16회, 75/127 교대) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_two_rows_reach_but_do_not_exceed_sixteen_potential_entries` |
| R35 (인용 없는 판정과 보존 정리로 raw가 없어진 판정) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_r35_missing_quote_regenerates_the_same_card_with_one_extraction_and_one_first_review` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_pruned_raw_quote_regenerates_the_proved_source_once` |
| P15a·P15b (일반/자동 resume 순서) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_general_environment_resume_does_not_take_an_automatic_job` |
| A04 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_both_reviews_receive_the_same_truncated_source_prefix` |
| A05·A08–A09 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_valid_first_pass_fail_and_unusable_outputs_do_not_open_an_automatic_review` |
| A17 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_a_current_replacement_wins_while_an_older_automatic_row_is_queued` |
| A19·A22 (원문·inode·revision proof 변경) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_pre_call_source_change_and_inode_replacement_close_without_recharging` |
| R02·R07 (공개와 최초 삽입 사이) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_inventory_and_first_enqueue_survive_a_commit_boundary` |
| R38 (한 번 복구·반복 읽기 실패) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_inventory_rechecks_quote_io_once_before_publication` |
| R09·R40–R41 (원문 변경) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_change_before_and_after_publication_cannot_bill_the_old_revision` |
| B15–B16 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_automatic_second_review_transport_due_and_fourth_failure_are_bounded` |
| B27–B30·B43 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_final_settlement_claim_replays_saved_verdicts_without_reopening_paid_attempts` |
| P15d (이전 claim의 게시 차단) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_old_claim_cannot_publish_the_saved_second_verdict` |
| A07·A34 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_first_transport_failure_has_no_reason_class_and_only_valid_retry_opens_a_followup` |
| B25 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_invalid_automatic_answer_closes_instead_of_reopening_the_first_review` |
| R03–R05 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_first_negative_does_not_combine_with_a_released_negative` |
| R06·R21·R43 (U3 종결과 영수증) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_unknown_model_closes_after_either_kind_of_first_negative` |
| R10 (원문 삭제 뒤 둘째 예약의 종결) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_source_deletion_after_the_first_negative_prevents_a_second_call` |
| R34·R36–R37 (인용 정규화·경로·범위·문자열·중복 위치) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_quote_normalization_and_range_failures_do_not_spend_an_extra_review` |
| R44 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_r44_regeneration_with_an_empty_answer_is_not_bought_after_retention` |
| R45 (추출과 첫 검수 중단) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_r45_regeneration_interrupted_before_saving_the_answer_is_not_bought_again` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_r45_regenerated_card_keeps_the_reason_its_first_review_was_spent` |
| R35 (일치 후보 하나의 선택, 미일치·다중 일치 거절) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_selects_the_identity_match_after_an_unrelated_candidate` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_rejects_no_identity_match_even_with_an_explicit_path` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_rejects_two_matching_candidates_instead_of_choosing_one` |
| R38 (계획 공개 뒤 일시 I/O) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_published_regeneration_member_retries_one_transient_io_failure` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_published_regeneration_member_closes_after_repeated_io_failure` |
| R42 (정확한 revision의 강제 작업 합류와 교체 대기 표시) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_joins_exact_source_revision_and_recognizes_its_pending_review` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_revisionless_source_job_does_not_claim_a_regeneration_member` |
| R45 (source claim 소진, 새 첫 검수와 후속 전송 재시도) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_exhausted_regeneration_source_closes_its_receipt_without_a_paid_call` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regenerated_first_review_leaves_transport_retry_available_to_followup` |
| A06 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_first_verifier_absence_closes_without_a_paid_entry_or_followup` |
| A10·A35 (교체와 invalid) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_verified_replacement_inconclusive_is_observed_without_a_followup` · `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_valid_first_pass_fail_and_unusable_outputs_do_not_open_an_automatic_review` |
| A11 | `memvane/wiki/compile/tests/integration/test_discard_revival_and_recovery.py::DiscardRevivalAndRecoveryTests.test_c6a_source_edit_revives_discarded_card_via_publish_first_card` |
| A12 (새 skipPaths) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_new_source_skip_rule_closes_the_unpaid_followup` |
| A14·A15·A23 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_dedup_merge_closes_loser_or_changed_keeper_followup_without_adopting_its_proof` |
| A16 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_source_retirement_disposes_of_pending_review_without_a_negative` |
| A21 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_a_pending_followup_matches_its_card_across_a_boot_device_change` |
| A24 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_released_history_after_retention_cannot_become_an_automatic_first_verdict` |
| A25 (같은 저장 판정의 일반 게시 재개와 J2 0) | `memvane/wiki/compile/tests/integration/test_verify_repair_regressions.py::VerifyRepairRegressions.test_paid_pass_during_source_change_resumes_publish_without_repaying` |
| A28·B36 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_previous_paid_timeout_cannot_be_erased_by_cli_absence` |
| A29 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_released_inconclusive_overrides_a_disabled_generation_marker` |
| B02 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_interrupted_first_publication_only_pays_for_the_committed_generation` |
| B11·B12·B22·B49 (폐기 writer 경계) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_saved_automatic_verdict_survives_each_discard_writer_boundary` |
| B13 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_negative_followup_cannot_discard_after_source_aba_or_card_cas_loss` |
| B14·B26 (원문 stat/read 및 저장 pass) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_automatic_source_io_retries_are_bounded_and_a_saved_pass_resumes` |
| B17·B18·B42 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_followup_provider_gate_distinguishes_prior_own_and_permanent_limits` |
| B23·B35·B37·B38·B41·B44 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_followup_recovery_across_cli_and_host_environments` |
| B33·B54·P15c | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_new_replacement_supersedes_a_paid_old_followup` |
| B45–B46 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_automatic_followup_releases_only_authorized_presubmit_failures` |
| B53 (J2 유료 소진 두 가지) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_second_review_replays_after_each_pre_raw_crash_boundary` · `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_failed_retroactive_and_automatic_followups_do_not_open_a_third_row` |
| C02·C21–C23 | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_automatic_discards_depend_on_host_proof_and_observed_verifier_input` |
| C10–C11 | `memvane/wiki/compile/tests/integration/test_verify_repair_regressions.py::VerifyRepairRegressions.test_released_jsonl_completed_and_unfinished_reviews_have_distinct_upgrade_outcomes` |
| C14 | `memvane/ui/tests/wiki/test_wiki_verify_actions.py::ManualActionTests.test_old_reverify_preview_cannot_add_a_row_after_automatic_followup_is_queued` |
| C17 | `memvane/ui/tests/wiki/test_wiki_trash_empty.py::TrashPreviewApplyTests.test_trash_plan_does_not_delete_a_card_discarded_after_preview` |
| C18 | `memvane/ui/tests/wiki/test_wiki_trash_empty.py::TrashPreviewApplyTests.test_old_trash_plan_keeps_a_revived_generation_through_both_new_reviews` |
| C25·C26·C30 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_released_first_unavailability_recovers_only_with_live_no_candidate_evidence` |
| C31 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_first_negative_does_not_combine_with_a_released_negative` |
| P15 (두 소유자와 원래 verdict를 확인하는 분할 fixture) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_general_environment_resume_does_not_take_an_automatic_job` · `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_new_replacement_supersedes_a_paid_old_followup` · `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_old_claim_cannot_publish_the_saved_second_verdict` |
| R01·R19 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_inventory_publishes_one_fixed_mixed_roster_before_any_paid_work` |
| R08·R11 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_resume_keeps_saved_pass_and_does_not_buy_it_again` |
| R12 | `memvane/wiki/compile/tests/integration/test_verify_repair_regressions.py::VerifyRepairRegressions.test_sqlite_release_verdict_after_jsonl_migration_can_admit_a_retroactive_plan` |
| R15 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_kept_receipt_prevents_payment_after_retention_and_host_round_trip` |
| R16 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_environment_recovery_keeps_the_four_transport_deadlines` |
| R17 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_new_publish_does_not_inherit_the_old_retroactive_plan_member` |
| R23 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_failed_retroactive_and_automatic_followups_do_not_open_a_third_row` |
| R24 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_dead_claim_recovers_paid_work_only_within_the_claim_budget` |
| R25 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_same_quota_signal_allows_only_five_timed_probes` |
| R27 (사전 gate와 기존 유료 슬롯을 각각 계수) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_quota_does_not_erase_an_earlier_unsettled_paid_entry` · `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_followup_provider_gate_distinguishes_prior_own_and_permanent_limits` |
| R28 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_verifier_cannot_switch_engines_after_an_interrupted_entry` |
| R29 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_no_charge_slot_return_is_claim_owned_and_exactly_once` |
| R30·R30Q·R32 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_untrusted_quota_and_unconfirmed_exits_spend_two_slots` |
| R47 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_a_later_approved_plan_respects_the_completed_regeneration_receipt` |
| A18 | `memvane/wiki/compile/tests/integration/test_superseded_revision.py::SupersededRevision.test_truncated_supersession_does_not_buy_old_followup` · `memvane/wiki/compile/tests/integration/test_superseded_revision.py::SupersededRevision.test_ratio_supersession_does_not_buy_old_followup` |
| C16 | `memvane/wiki/compile/tests/integration/test_discard_revival_and_recovery.py::DiscardRevivalAndRecoveryTests.test_approved_manual_recompile_replaces_the_card_without_calling_the_old_followup` |
| C24 | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_upgrade_keeps_released_exhausted_raw_negative_as_history_only` |
| R07 (계획 트랜잭션 rollback) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_plan_transaction_rolls_back_members_and_public_report_together` |
| R31 (실제 adapter는 spawn 뒤 미실행 표식이 없는 같은 75/127을 반환한다. R32의 worker fixture가 그 반환을 두 번 소비해 종결한다) | `memvane/wiki/engines/tests/unit/test_adapter_isolation.py::AdapterIsolationTests.test_started_cli_cannot_supply_its_own_not_started_marker` · `memvane/wiki/engines/tests/unit/test_adapter_isolation.py::AdapterIsolationTests.test_builtin_publishes_not_started_only_before_any_cli_spawn` · `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_untrusted_quota_and_unconfirmed_exits_spend_two_slots` |
| R36–R37 (잘못된 인용 뒤 재추출과 새 판정 계수) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_bad_quote_path_regenerates_the_proved_source_once` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_bad_quote_range_regenerates_the_proved_source_once` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_missing_quote_text_regenerates_the_proved_source_once` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_ambiguous_quote_regenerates_the_proved_source_once` |
| R38 (재확인 예약 뒤 중단) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_quote_io_recheck_interrupted_mid_pass_is_not_reopened` |
| R39 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_handoff_recovers_plan` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_handoff_recovers_before_source_commit` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_handoff_recovers_after_source_commit` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_handoff_recovers_saved_extraction` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_handoff_recovers_saved_verdict` |
| R42 (인계 소비 전 새 revision의 수동 작업) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_changed_source_before_handoff_consumption_leaves_new_manual_job_as_only_owner` |
| R46 | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_stops_when_source_changes_before_claim` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_regeneration_stops_when_source_is_deleted_after_checkpoint`· `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_stale_regeneration_claim_leaves_the_new_revision_refresh_unsettled` |
| P08 (frozen·capacity 실제 judge 상한, 보존 정리·due, 출시 reader의 재추출 0) | `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_frozen_checkpoint_bounds_paid_judge_after_writer_failure` · `memvane/wiki/compile/tests/integration/test_age_prune.py::AgePrune.test_capacity_checkpoint_bounds_paid_judge_after_writer_failure` · `memvane/wiki/compile/tests/integration/test_frozen_target_hint_replay.py::FrozenTargetHintReplay.test_released_worker_resumes_a_current_frozen_job` · `memvane/wiki/compile/tests/integration/test_frozen_target_hint_replay.py::FrozenTargetHintReplay.test_released_worker_resumes_a_legacy_job_returned_by_current` |
| P22 (새 revision과 수동 재컴파일) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p22_only_a_new_source_revision_or_a_manual_request_reopens_settled_work` |
| P27·P32 (실제 dispatch와 source·checkpoint 유지) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p27_p32_restarted_dispatcher_reuses_the_writer_checkpoint_after_path_repair` |
| P30 (2쌍 judge와 예약 직후 중단) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p30_judge_runs_only_in_four_writer_reservations` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_p30_owner_exit_after_reservation_keeps_the_slot` |
| A10·A17·A35·B33 (compile refresh의 실제 교체 writer) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_compile_verified_refresh_keeps_the_approved_image_on_inconclusive` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_compile_replacement_supersedes_an_unpaid_followup` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_compile_replacement_supersedes_a_saved_pass_followup` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_compile_replacement_supersedes_a_saved_negative_followup` |
| A12 (route 선택 해제 및 새 route의 제외) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_an_unselected_route_cannot_launch_a_pending_followup` |
| A27 (종결 verify 및 attempt 보존) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_first_review_resumes_from_a_changed_cli_with_unpruned_zero_charge_evidence` |
| B04·B47 (예약 앞 종료와 커밋 이후 wake 유실) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_first_recheck_commit_survives_lost_wake_or_interruption_before_reservation` |
| B50 (같은 초 정산 2건과 감사 삭제 뒤 재예약 0) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_same_second_followup_settlements_remain_independent_after_audit_cleanup` |
| B29 (동일 바이트 inode 교체) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_unowned_first_verdict_survives_settlement_exhaustion_without_recharging` |
| B29 (동시 `verify.run()`) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_concurrent_verify_run_cannot_reopen_a_settled_exhausted_automatic_review` · `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_concurrent_verify_run_cannot_overwrite_the_verdict_of_a_settled_second_review` · `memvane/wiki/pipeline/tests/unit/test_pipeline_store.py::JobQueueTests.test_claimed_only_drop_leaves_a_row_another_owner_settled` |
| C03 (소유권), C33 (호스트·검수 관측 변경) | `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_first_verdict_cannot_bind_an_automatic_job_to_an_unowned_generation` · `memvane/wiki/verify/tests/integration/test_automatic_recheck.py::AutomaticRecheckTests.test_reconcile_keeps_the_u3_receipt_after_verifier_observations_change` |
| C09·R33 (첫 통과 변형) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_inventory_and_first_enqueue_survive_a_commit_boundary` |
| R26 (J1 두 번째 중단 조기 종료) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_interruption_after_an_unpaid_probe_exhausts_j1_only` |
| R27 (소급 J1 사전 공급자 gate와 슬롯 증분 0) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_retroactive_first_prepay_gate_does_not_create_a_paid_attempt` |
| R37 (source SHA 변경 뒤 일반 refresh) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_retroactive_quote_source_sha_change_leaves_extraction_to_the_new_refresh` |
| R41 (첫 claim 전에 원문 삭제 후 retire) | `memvane/wiki/verify/tests/integration/test_retroactive_recheck.py::RetroactiveRecheckTests.test_published_retroactive_member_retires_on_deletion_before_the_first_claim` |
| R42 (이력이 있는 비강제 작업과 전용 강제 인계) | `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_recheck_regeneration_does_not_join_a_superseded_plain_revision_job` · `memvane/wiki/compile/tests/integration/test_compile_loop_110.py::CompileLoop.test_recheck_regeneration_does_not_join_the_other_cards_handoff` |

A·B 설계표의 칸과 매핑을 대조하고 시험 메서드는 소스 AST에서 찾는다. 코드 블록은 매핑으로 세지 않는다. 실제 dedup·publish·discard·sync·dispatch 경계를 가로지르는 고립 시험은 호출부별 G1 예외를 사용한다.

```sh
python3 -B - <<'PY'
import ast
import re
from pathlib import Path

doc = Path('docs/dev/progress-1.1.17-inconclusive-reverify.md').read_text()
doc = re.sub(r'^```[^\n]*\n.*?^```[ \t]*$', '', doc, flags=re.M | re.S)

def section(start, end):
    return doc.split(f'\n{start}\n', 1)[1].split(f'\n{end}\n', 1)[0]
key = r'[ABCPR]\d{2}(?:[a-d]|Q)?'
cells = set()
for design in (section('## 상태 조합표','## 회귀 시험 계획'), section('### 보완 조합표','### 보완 시험 진입점')):
    cells.update(re.findall(rf'^\| ({key}) \|', design, re.M))
mapped = set()
unresolved = []
lookup = {}
count = 0
for mapping in (section('### A단계 상태표와 회귀 시험','### CGC 영향'), section('### B단계 시험 매핑','## 코디네이터에게 요청할 SQL')):
    for label, details in re.findall(r'^\| ([^|]+) \| ([^\n]+) \|$', mapping, re.M):
        links = re.findall(r'`([^\x60]+\.py)::(\w+)\.(test_\w+)`', details)
        if not links:
            continue
        for id in re.findall(key, label):
            mapped.add(id)
        for prefix, lower, upper in re.findall(r'([ABCPR])(\d\d)[–-]\1(\d\d)', label):
            mapped.update(f'{prefix}{n:02d}' for n in range(int(lower), int(upper)+1))
        for path, cls, method in links:
            if path not in lookup:
                lookup[path] = {(item.name, fun.name) for item in ast.parse(Path(path).read_text()).body
                                if isinstance(item, ast.ClassDef) for fun in item.body if isinstance(fun, ast.FunctionDef)}
            if (cls, method) not in lookup[path]:
                unresolved.append((path, cls, method))
            count += 1
print(f'cells={len(cells)} mapped={len(cells & mapped)} missing={len(cells - mapped)} '
      f'unresolved={len(unresolved)} links={count} files={len(lookup)}')
assert cells and cells <= mapped and not unresolved, (sorted(cells - mapped), unresolved)
PY
```

결과는 `cells=198 mapped=198 missing=0 unresolved=0 links=210 files=14`이다.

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
