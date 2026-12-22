# 1.1.18 위키 원장 설계

범위는 브랜치별 검색 제외, 검수 이력 판정, 삭제 보류 카드의 강등과 재검수, 원장과 디스크의 불일치 감지다. 기준 코드는 `d3cc22fb`다. 독립 리뷰와 확정된 사용자 결정을 반영한다. ROADMAP과 이 문서는 삭제 보류 카드에 같은 합격 기준을 적용한다.

## 현재 판정

| 항목 | 판정과 제품 진입점 |
|---|---|
| 브랜치에 원문이 남은 카드 | [`LineageJudge._judge`](../../memvane/wiki/lifecycle/git_branch_safety.py#L313)가 계보를 판단하고 [`retire_deleted_source`](../../memvane/wiki/lifecycle/wiki_source_retire.py#L360)가 묶음의 `held_branch` 및 파일 삭제를 정한다. [`recheck_retire_paths`](../../memvane/wiki/lifecycle/git_branch_safety.py#L216)는 파일 분리 앞뒤의 계보 재확인을 맡는다. sync의 [`classify_cards`](../../memvane/sync/view_ingest.py#L22)와 [`_source_verdict`](../../memvane/sync/view_ingest.py#L35)는 원문 부재를 근거로 별도 검색 제외를 게시하지 않는다. recall은 [`filter_current_sources`](../../memvane/recall/verified_rows.py#L530)에서 선택한 카드의 인용 원문을 대조한다. |
| 이전 이력 미확인 | 자동 회차의 [`_classify_payload`](../../memvane/wiki/pipeline/review_reload.py#L549), 조회의 [`match_verify_outcome`](../../memvane/wiki/verify/verdict_proof.py#L610) → [`classify_review_history`](../../memvane/wiki/pipeline/api.py#L81)가 [`is_legacy_history_unverified`](../../memvane/wiki/pipeline/review_reload.py#L322)를 호출한다. [`current_publish_generation`](../../memvane/wiki/pipeline/review_reload.py#L340)은 정확한 첫 게시 및 `card_image`와 묶인 현재 계보 이미지를 확인한다. dedup keeper, verify pass, 비-schema3 lifecycle revision backfill은 같은 생애의 이미지 전이를 확정한다. 현재 계보의 이력 공백은 `current_history_missing`이다. live 카드 상태와 남은 판정 증거에 따라 H08·H16·H17에서 UI와 자동 재적재의 도달 범위를 확인한다. |
| 삭제 보류 강등 | [`record_after`](../../memvane/wiki/compile/supersession.py#L388)가 추출 결과와 이전 인용 카드를 대조하고, [`recorded`](../../memvane/wiki/compile/supersession.py#L273)는 원문 revision의 기존 시도 증거를 확인한다. [`_pending`](../../memvane/wiki/compile/supersession.py#L450) 및 [`_settle_one`](../../memvane/wiki/compile/supersession.py#L486)의 삭제 재개는 `pending` 작업을 대상으로 한다. `_settle_one`도 다시 쓴 카드가 검수된 뒤 `held_ratio`, 소유 불일치는 `held_ownership`, 원문 이동은 `source_changed`를 기록한다. `held_ratio`와 `held_truncated`는 이전 이미지와 인용을 유지한다. |
| 원장과 디스크 불일치 | [`remember_card_image`](../../memvane/wiki/pipeline/decisions.py#L112)는 확정 게시 때 전체 카드 SHA와 inode를 기록한다. [`card_image_matches`](../../memvane/wiki/pipeline/records.py#L84)는 일부 변경·삭제의 소유권 가드다. [`admit_job`](../../memvane/wiki/compile/source_result.py#L197)과 [`selected_compiled_revision_card`](../../memvane/wiki/compile/wiki_compile_worker.py#L287)는 원문 쪽의 추출 또는 게시 증거를 처리한다. 최신 `card_image`와 디스크를 회차별로 대조해 복구 작업을 여는 진입점은 이 경로에 없다. |

## 공통 판정과 구현 순서

- 카드 논리 키는 프로젝트 기준 상대 경로다. 생성 생애는 실제 첫 게시의 origin과 generation ID, 이미지 전이는 게시 txn ID, 검수는 생애와 전체 입력 카드 SHA 및 정렬한 `(collection, path, sha256, size)` 인용 집합으로 묶는다. Git 관측은 binding, checkout, branch, 기준 게시 head와 함께 묶는다. 같은 초·같은 바이트의 다른 생애는 구분한다. 동일 바이트 no-op과 같은 작업 재개는 새 생애를 만들지 않는다.
- owner는 열린 publish·discard·retirement·dedup 단계를 먼저 복구한다. 원장 스냅샷, 안전한 fd 읽기, Git·원문 관측에서 완료·재개·신규 작업·종결을 판정하고, 부수 효과 직전 lock 아래에서 디스크 증거와 원장의 CAS를 재확인한다. 경로 정규화가 별개 대상을 합치면 해당 관측을 종결한다. 다른 증거로 바뀌면 옛 작업을 정산하고 이미 지불한 결과는 그 입력에 묶어 둔다. UI는 같은 판정 결과를 읽는다.
- 플러그인 설치는 위키 유료 호출 승인이다. 카드당 누적 상한은 없다. 작업의 단계·생애·입력 증거로 재진입을 가르고, 같은 phase의 완료나 과금 미상 영수증을 보존해 자동 반복을 막는다. 중단 때 확정 결과는 재사용한다. 일반 추출·검수는 최초 미응답 뒤 기존 재시도 슬롯 한 번을 유지한다. 확정 무과금은 해당 슬롯만 환급한다. 이 슬롯이 남아 있거나 기존 job이 열려 있으면 새 보정을 만들지 않는다.
- 보류 상태에는 다음 작업·전진 커서·조건 변경 중 하나가 필요하다. 무진전 마감이나 일시 오류는 새 예산으로 한 번 재관측하고 또 같은 증거라면 사유를 남겨 종결한다. 정상 quota 대기는 기존 due 조건을 쓰며 동일 due에서 작업을 증식시키지 않는다.
- 업그레이드 진입은 이전 owner/자식의 종료 및 독점 writer fence를 확인한다. 살아 있으면 그 owner epoch에 `upgrade_owner_active`로 판정하고 변환·보존 정리·신규 큐잉은 0건이다. 기존 owner 종료 신호나 lease 재검증으로 epoch가 바뀌면 진입을 다시 판정한다. 열린 intent를 복구한 뒤 각 배치의 변환 결과와 진행 커서를 같은 DB 트랜잭션으로 커밋한다. 완료 마커는 마지막 배치와 함께 커밋하고 시작 시 다시 읽는다. 마커 전까지 변환 reader는 변환된 증거를 사용하지 않으며 retention은 해당 범위를 건너뛴다. 1.1.17 결과·큐·intent를 이관하는 이유는 데이터 유실과 재과금 방지다. 같은 설치에서의 혼용은 지원 범위 밖이다.
- 커밋 1은 이력 판정, 생애·이미지 전이, 이미지 재고정 계약, 보존 이관, T 업그레이드·중단 회귀다. 커밋 2는 브랜치 후보 제외와 기존 view 게시 경합이다. 커밋 3은 공통 원문 한도, 업그레이드 재과금 가드, 삭제 보류 강등·전용 검수·삭제 정산과 설정 문서 갱신이다. 커밋 4는 불일치 감지·복구다. 강등 삭제와 불일치 복구는 커밋 1의 재고정 및 CAS를 함께 쓴다.

### 브랜치 view의 검색 제외

**확정.** [ROADMAP](../ROADMAP.md#다른-브랜치에-원문이-남은-카드의-삭제)은 증명된 현재 브랜치 view에서만 후보 적격성을 해제한다. 활성 카드와 다른 view는 유지한다. 원문이 정확한 revision으로 돌아오면 같은 카드 바이트도 후보로 복귀한다. 선택 후 현재성 검사는 그대로 적용한다.

후보 제외는 현재 checkout의 binding·canonical raw root와 인용 경로를 확정하고, 완전한 raw 스캔과 게시 직전 파일 재검증에서 해당 인용 하나가 디스크에 없다고 증명하면 적용한다. 커밋 전 삭제도 포함한다. HEAD/index가 그 경로를 추적하거나 카드의 마지막 커밋이 미확인인 경우에도 후보 적격성을 해제한다. 미관측, alias, 접근 오류는 부재 증거가 될 수 없다. 다른 ref 보유와 Git 삭제 계보는 파일을 삭제할 때 [`DeletionProof.prove`](../../memvane/wiki/lifecycle/git_branch_safety.py#L675)에서 판단한다. 이때 `source_tracked_in_head`·`card_commit_unknown`은 기존 삭제 보류 사유다. B03은 커밋 전 파일 보존과 후보·주입 제외를 함께 확인한다.

별도 제외 저장소는 provenance 독립 조회가 가능하지만 writer·reader·보존 정리와 head 간 일관성 경계가 하나 더 생긴다. 기존 [`_source_verdict`와 `_reclassified`](../../memvane/sync/view_ingest.py#L35)를 확장한다. 관련 ref나 HEAD/index 증거가 달라지면 같은 raw snapshot이라도 종전 재분류를 그대로 쓰지 않는다. 같은 SHA의 carry 항목과 cold/changed 카드 적재 모두 증명된 부재를 `False`로 받아 `trust_digest`가 없는 기존 stage item을 쓴다. 순위에 쓰는 어휘·벡터와 Selector 모두 같은 적격성을 사용한다. 부재 증거는 기존 stage job의 capture/scan 증거에 묶고 새 저장소를 두지 않는다.

현재 view의 ref 이름·OID와 활성 worktree, symbolic HEAD 및 OID, 경로별 index stage와 Git 작업 표지, canonical raw root·binding·policy, source 부재 및 카드 SHA를 stage 전과 head 전환 직전에 재확인한다. 현재 HEAD/index는 관측이 같은 checkout에서 끝났는지 확인하는 용도다. 기존 [`_rows_publish`](../../memvane/store/view/view_rows.py#L634)의 checkout·카드·head CAS가 달라지면 기존 stage를 폐기하고 재관측한다. 외부 Git은 제품 lock을 공유하지 않는다. 게시 증명 시점 이후의 이동은 다음 checkout 관측과 기존 recall 현재성 검사에서 처리한다.

### 이전 이력 미확인

실제 생성과 기계 게시 전이를 같은 생애에 묶는다. dedup keeper·verify pass·lifecycle 원문 revision backfill 게시도 전이 역할과 새 이미지 증거를 확정한다. 동일 검수 입력의 terminal 결과 또는 그 결과가 쓴 출력에 대한 명시적 연결이 있을 때 결론을 이전한다. 증거 변화는 별도 판정 대상으로 둔다. retention은 판정 이관을 원본 job 정리와 같은 트랜잭션에 넣는다. 현재 계보 증거의 공백은 `current_history_missing`이고, `legacy_history_unverified`는 1.x 이관 입력을 가리킨다.

T의 `card_image`와 게시 txn을 inode·전체 SHA로 연결할 수 있으면 그 생애를 이관한다. 같은 바이트를 다시 게시한 T 행은 temp inode가 live에 놓인 증거가 있어야 생애를 증명한다. T 보존 정리로 연결이 사라지면 해당 경로를 기존 생애 하나로 묶고 판정 공백은 `current_history_missing`으로 표시한다. 같은 생애·입력의 종결 증거는 재사용한다. `verified` 카드는 자동 적재하지 않는다. 종결 증거가 없는 `generated` 카드에는 생애와 전체 입력 proof에 결속한 복구 검수 1회를 열며 동일 입력의 재등록은 0회다.

**현재 동작.** 기준 및 T의 일반 첫 검수는 같은 job·engine·입력 proof에서 두 슬롯을 쓴다. [`_invoke_review_plan`](../../memvane/wiki/verify/wiki_verify_worker.py#L625)의 예약 후 provider 응답과 [`_obtain_verdict`](../../memvane/wiki/verify/wiki_verify_worker.py#L1171)의 `_verdict` 저장 전에 죽으면, [`recover_dead_claims`](../../memvane/wiki/pipeline/queues.py#L239)가 기존 claim을 큐로 되돌리고 [`_reserve_paid_slot`](../../memvane/wiki/pipeline/source_results.py#L27)이 남은 두 번째 슬롯을 허용한다. 기존 job이 queued/claimed/deferred인 동안 [`_classify_payload`](../../memvane/wiki/pipeline/review_reload.py#L549)는 `open`이다. 첫 미응답 직후의 추가 비용은 기존 재시도 1회이고, 이력 공백과 새 보정 비용은 0이다. 두 번째 미응답 직후에는 `segmentEntries=2`여도 아직 `terminal`과 job 종결이 없을 수 있다. 다음 진입에서 provider 호출 0회로 stall을 기록하고 원래 job이 닫힌 뒤에만 별도 보정을 평가한다.

**확정 · 종결된 미응답 검수 보정.** compile owner는 같은 생애와 입력 proof에 대해 아래 조건을 한 원장 쓰기 트랜잭션에서 확인한다.

1. 원 일반 검수 job이 `done` 또는 `dropped`로 종결되고 claim이 해제된다.
2. 같은 카드 revision에 열린 검수 job이나 claim이 없다.
3. 그 revision에 반환된 유효 판정 증거가 없다.
4. 원 job의 영수증에 유료 가능성이 있는 미반환 진입이 1건 이상 남아 있다.
5. 보정 키가 비어 있다.

T와 N은 같은 조건을 쓴다. 확인된 무과금은 해당 진입만 환급한다. 현재 writer의 미반환 계수와 T 영수증이 증명하는 남은 진입만 센다. T 영수증에서 반환된 유료 가능성 때문에 과거 진입을 구분할 수 없으면 남은 예약이 증명하는 진입만 쓴다. 환급과 중단의 순서, 예약의 현재 유무, 시도 한도에 도달한 방식은 보정 조건이 아니다. 미반환 진입 없이 재회수 한도로 종결된 검수는 `review_no_unreturned_entry`로 정산한다. 같은 엔진에서 반환 오류나 무효 출력이 앞선 T 진입을 가리면 `review_unreturned_entry_unproved`로 정산한다. 유효 판정이나 보정 영수증은 기존 결과를 유지한다. CLI 부재로 소진된 검수는 첫 검수 연결 유무와 관계없이 환경 증거를 유지한다. 같은 환경에서는 보정과 재적재를 대기하고, CLI 환경이 바뀌면 일반 검수를 다시 큐에 넣는다. 재개 job이 환경 영수증을 갱신하지 않고 claim 회수 한도로 닫히면, 다음 pass에서도 이전 환경과 비교해 다시 적재한다.

보정 통과 시 `verified`·fresh recall 후보로 복귀한다. 판정 불가 또는 보정 미응답은 `generated`·비노출로 정산한다. 새 유료 진입은 1회 이하고 다른 보정을 생성하지 않는다. 게시가 Git 추적 바이트를 바꾸면 unstaged 변경이 생긴다.

이전 job의 재진입을 차단하는 인계 영수증과 보정 job을 같은 트랜잭션에서 확정한다. 예약 직전 claim 확인과 자동 등록은 그 영수증을 읽는다. verify가 기존 job을 먼저 claim했거나 큐에 되돌렸다면 인계 CAS가 실패하고 보정 키는 생성되지 않는다. 기존 재시도 슬롯이 남은 H13에서 기존 경로를 유지한다. 열린 두 번째 슬롯이 아직 job 종결로 이어지지 않은 H20도 보정 0이다.

보정 키는 생애·입력 SHA·정렬한 인용 revision·보정 목적이다. 엔진·branch 이름·기본 입력 한도만 바뀌어 보정 키가 늘어나지 않는다. 전용 job은 예약 후 확정 무과금 증거가 없으면 그 1회 진입을 소비하며, 응답 없이 중단되면 `review_recovery_interrupted`로 종결한다. 확정 무과금 환급만 같은 job을 다시 열 수 있다. 저장된 판정은 게시만 이어 쓴다. 전용 job의 소진·남은 증거는 같은 생애에 남기고 보정의 입력으로 다시 쓰지 않는다. 기존 일반 검수 두 슬롯과 `_regenerationReview` 단일 진입은 계속 별도 목적이다.

### 삭제 보류 카드의 강등과 재검수

**확정 · [ROADMAP 합격 기준](../ROADMAP.md#삭제-보류-카드의-강등과-재검수).** `held_ratio`·`held_truncated`에서 강등 대상임이 증명된 카드 중 옛 revision을 인용한 `verified` 카드는 0장이다. 전용 유료 검수는 대상 카드당 1회 이하다. 다른 사유와 대상임을 증명하지 못한 카드는 사유별로 집계한다. 절단된 anchors만으로 unreturned 집합을 완성하지 않는다.

**소유 보류 재개(D13).** compile owner의 이미지 재고정 직후, 또는 해당 재고정 증거가 남은 뒤 중단 복구에서, card/workspace lock과 source·card·branch 재검증을 거쳐 전용 전이 writer가 `supersession(path)`과 보호 `supersession_proof`의 예상 body_hash 및 전체 payload, 재고정한 `card_image`를 한 원장 트랜잭션에서 CAS한다. `held_ownership`·`card_image_unproved`와 해당 `heldCards` 항목을 확인하고 복구한 카드만 목록에서 빼며, 그 카드의 wiki 기준 상대 경로가 다시 검사되는 위치로 cursor를 되돌린다. 나머지 보류 카드·확정 삭제 수·재작성 증거는 유지한다. 두 행의 outcome을 `pending`으로 기록하면서 원문 revision·canonical 카드 경로·생애·복원한 전체 이미지 SHA로 된 전이 영수증을 같은 트랜잭션에 한 번 쓴다. 새 inode 값만 달라져도 같은 영수증을 쓴다. 다시 소유 증명을 잃으면 기존 settle이 보류로 정산하고, 같은 영수증은 재전이하지 않는다.

intake의 [`_settle_revision_guards`](../../memvane/wiki/intake/discovery_policy.py#L151)는 이전 원문 추출을 정산할 수 있다. D13 커밋과 intake 스냅샷 조회의 순서에 관계없이 intake ACK는 같은 revision의 추출 이벤트에만 적용한다. 이전 payload를 복원할 때는 보호 proof와 primary 부재를 쓰기 시점에 재검증해 새 `pending`을 덮을 수 없게 한다. settle은 intake ACK와 별개로 이 `pending`을 읽으며, owner는 기존 영속 backlog로 다음 wake를 예약한다.

강등 intent와 전용 검수 행을 묶어 `generated` 게시와 검수 활성화를 재개 가능하게 한다. 최신 인용·provenance와 실제 검수 입력의 coverage를 기록한다. 전체 입력의 pass는 최신 인용으로 `verified`, 전체 입력의 확정 fail은 원본을 `retired-wiki/`에 보관하고 활성 카드를 삭제한다. 경합은 저장된 판정을 옛 입력에 묶고, inconclusive/invalid는 generated 사유로 정산한다. 전용 행은 일반 첫 부정 재검수·재생성으로 넘기지 않는다. 삭제는 [`retire_card`](../../memvane/wiki/lifecycle/wiki_source_retire.py#L558)와 [`retire_detach_and_commit`](../../memvane/wiki/lifecycle/prune_unlink.py#L445)의 소유·파일 CAS·보관 계약을 이용한다.

**확정 · 공통 원문 한도 50,000자.** 추출과 검수가 공유하는 `compile.maxSourceChars`의 기본값을 12,000자에서 50,000자로 바꾼다. 설정에 명시한 값은 그대로 적용한다. 새 검수 전용 키는 추가하지 않는다. 앞으로 실행되는 추출과 검수 모두 최대 입력이 길어져, 더 긴 원문에 대한 호출당 토큰 비용이 늘 수 있다. 다른 목적으로 쓰는 recall·검색 본문·dedup의 12,000자 등은 범위 밖이다.

`held_truncated`의 강등 대상 중 현재 원문이 유효 한도에 완전히 들어오는 카드는 전용 검수 1회를 실행한다. pass면 최신 revision으로 `verified`·fresh recall 후보, 확정 fail이면 보관 후 삭제한다. 한도를 넘어가는 카드는 `generated`·검색 제외로 정산한다. 추출과 검수 호출은 0이고 별도 작업이 없으면 다음 pass에서도 같은 상태다. 이 전환의 비용은 검수에만 든다. 원래 답을 만든 시점의 coverage와 새 입력의 coverage를 따로 보존한다. 설정이 커졌다는 이유로 과거의 절단된 답을 전체 원문을 본 결과로 승격하거나 그 부정 판정만으로 삭제하지 않는다.

**구현 범위.** [제품 기본값](../../memvane/settings/types.py#L191), [설정 유효화](../../memvane/settings/config.py#L511), [테스트용 기본값 헬퍼](../../memvane/wiki/compile/wiki_compile_defaults.py#L111) 및 [추출](../../memvane/wiki/compile/wiki_compile_worker.py#L993)·[검수 및 attempt 정산](../../memvane/wiki/verify/wiki_verify_worker.py#L670)·[discovery](../../memvane/wiki/intake/discovery_policy.py#L158)의 일반 원문 한도 fallback을 같은 기본값에서 읽도록 한다. 연령 정리의 legacy 호환 창은 아래 U10에서 별도로 고정한다. [compile README의 12,000자 유지 근거](../../memvane/wiki/compile/README.md#L48)를 50,000자 운영 이유·비용·업그레이드 규칙으로 교체한다. [설정 문서](../settings.md#위키-모델과-effort)에 공통 설정 키, 기본값, 명시값의 우선순위, 추출·검수 비용과 업그레이드 동작을 설명한다. 컴파일 답을 복구할 때 `FrozenWork.prepare`가 답과 함께 저장한 입력 한도·실제 잘림 여부를 읽는다. `wiki_compile_worker`가 현재 설정으로 계산한 `source_truncated` 대신 저장값을 `supersession.record_after`에 넘긴다. 구 답에 저장값이 없다면 오래된 전체 입력을 추정하지 않고 coverage 미증명으로 정산한다. 미증명 coverage에서는 보관 삭제 후보를 만들거나 유료 추출을 재실행하지 않는다.

#### 50,000자 입력과 시간 제한

추출·검수의 기존 기본 timeout은 각각 120초다([설정](../../memvane/settings/types.py#L216), [검수](../../memvane/wiki/verify/wiki_verify_worker.py#L703)). 50,000자 한도는 12,000자의 약 4.17배다. 긴 payload에서 호출당 지연이 늘 수 있다. 권위 원문 목록에는 모델 후보의 `MAX_SOURCES` 컷을 적용하지 않으므로, 세 원문이 각각 50,000자라면 본문만 150,000자에 이른다. 실제 입력량과 모델 응답 시간은 본문 길이에 비례한다고 가정하지 않는다.

초기 구현은 120초와 사용자 명시 timeout을 유지한다. 어댑터가 반환한 [`extractor_timeout`](../../memvane/wiki/engines/execution.py#L134)은 기존 transport 실패 정산을 사용한다([실패 정산](../../memvane/wiki/engines/execution.py#L474)). 같은 엔진의 transport 실패는 [30초·120초·600초 대기 뒤 마지막 실패에서 종결](../../memvane/wiki/pipeline/decisions.py#L513)한다. `unconfirmed_extractor_exit`는 어댑터 종료 신호를 확정 무과금으로 입증하지 못한 경우다. worker 중단으로 응답 없이 잃은 예약과도 별도로 계수한다. 긴 입력으로 transport 재시도가 늘면 추가 비용이 생길 수 있다. H19/H21은 원 job의 두 미응답 증거를 요구한다. 원문 한도 변경으로 transport 실패 횟수나 미응답 슬롯을 초기화하지 않는다. U09에서 120초 직전·직후, 응답 미확정 재진입, 동일 입력 최종 종결을 구별한다.

길이 구간과 원문 수별 실측에서 120초를 넘는 호출이나 유료 재시도가 늘면, 구현 후속 범위에서 추출·검수의 timeout을 별도로 유계 조정하는 안을 평가한다. 입력 길이에 일괄 비례해 늘리지 않는다. 조정을 채택하면 유효 timeout을 job/attempt 실행 증거에 고정한다. 기존 job·예약·frozen 답은 기존 한도 및 timeout으로 이어 쓰고, 신규 요청만 변경 값을 쓴다. 그 경우 설정 문서와 업그레이드 소비 슬롯 시험을 함께 변경한다.

#### 한도 변경과 재과금 방지

- source revision은 전체 파일의 collection·경로·SHA·길이로 비교한다. [추출 영수증 키](../../memvane/wiki/pipeline/types.py#L67)와 카드 원문 검증은 한도를 포함하지 않는다. 기본값 변경은 원문 수정 이벤트나 force recompile을 일으키지 않는다. 기존 카드의 verified 상태, 성공·빈 후보·실패·정책 종결 영수증과 discovery 진행은 같은 revision이면 계속 읽는다. 12,000자 기준에서 증명된 카드나 작업을 50,000자 기준의 새로운 extraction 대상으로 일괄 적재하지 않는다. 예외는 확정된 `held_truncated` 전용 검수와 별도 증거가 있는 drift 복구다.
- 업그레이드 fence에서 기존 대기/진행 job의 입장 proof와 유효 입력 한도 및 관측된 절단 여부를 고정한다. 실제 기록의 입력 한도를 우선하며, 값이 없으면 설정 명시값이나 구 기본값 및 기존 attempt proof가 일치할 때만 과거 한도를 복원한다. 호출 전부터 대기한 작업은 이미 적재된 원래 작업으로, 영수증이 없고 적격일 때 구 입력으로 기존 1회만 시작한다. 유료 응답이나 frozen checkpoint가 있으면 기존 답과 coverage로 기존 writer·형제 cursor·판정 게시만 잇는다. 새 기본값은 저장된 답에 대한 새 추출·split을 열지 않는다.
- 진행 검수의 [paid proof](../../memvane/wiki/verify/wiki_verify_worker.py#L589)는 입력 한도를 포함한다. 대기·미응답 재개·판정 저장 후 정산은 동일 job·입력 한도로 이어 쓴다. 50,000자 hash로 attempt 행을 새로 만들어 이미 쓴 슬롯을 초기화하지 않는다. 확정 판정을 다시 과금 없이 게시하고, 과거 실행 proof를 정확히 잇지 못한 미결 작업은 원장에 사유를 남겨 기본값 변경만으로 재진입하지 않는다.
- J2는 [`reserve_followup`](../../memvane/wiki/pipeline/verify_queue.py#L450)이 저장한 `_autoReverify.input.maxSourceChars`를 유효 입력 창의 우선값으로 사용한다. 구 J1 결과에서 업그레이드 뒤 새 J2를 예약해도 같은 창을 복사한다. [`_paid_verdict`](../../memvane/wiki/verify/wiki_verify_worker.py#L664)의 snapshot/load, [`_verify_input`](../../memvane/wiki/verify/wiki_verify_worker.py#L596)의 예상·관측 비교 및 예약과 [`_obtain_verdict`](../../memvane/wiki/verify/wiki_verify_worker.py#L1171)의 정산 attempt proof에 모두 같은 값을 넣는다. `_retroReview`는 계획의 engine anchor를 그대로 적용하고, 구 plan에서 대기 중인 항목이나 이미 열린 job은 plan/입장 당시의 유효 창으로 이어 쓴다. 아직 job이 없는 구 plan의 창도 upgrade에서 plan 항목에 연결해 [`consume_plan_entry`](../../memvane/wiki/pipeline/verify_queue.py#L559)가 사용한다. 실제 정책·모델·원문 불일치 가드는 유지한다. 창을 증명할 수 없는 항목은 원인을 기록해 종결한다. 새 기본값 때문에만 유효한 검수가 `verify_input_changed`로 닫히거나 새 유료 슬롯을 얻지 않는다.
- [worker의 `verify` 억제](../../memvane/wiki/compile/wiki_compile_worker.py#L207)와 [discovery의 `_verify_source_suppressed`](../../memvane/wiki/intake/discovery_policy.py#L187)는 1.x 이관 행에 입력 창과 전체 revision이 없을 때 항상 12,000자로 잘라 기존 해시를 비교한다. 같은 checkout의 전체 원문 변경 신호가 없으면 일치한 억제를 유지한다. cursor 재구축·전체 재스캔·기본값 변경만으로 기존 억제가 풀리지 않는다. 앞 12,000자가 같아도 이후의 전체 revision 변경이 저장 fingerprint나 검증된 편집 이벤트로 확인되면 그 새 revision에는 옛 억제를 적용하지 않는다. 첫 관측이나 불완전 스캔을 편집 증거로 쓰지 않는다. 전체 revision과 기존 창이 기록된 억제는 기록의 정확한 값을 사용한다.
- [`prune_unlink.compatible_revisions`](../../memvane/wiki/lifecycle/prune_unlink.py#L28)는 보관 후 retire 절차와 별개인 연령 정리의 legacy mirror 가드다. 설정 기본값을 채우기 전에 명시 여부를 구별한다. 설정이 비어 있는 경우 이 가드만 12,000자 호환 창을 유지하고 명시값은 기존 규칙으로 읽는다. 기본값 상향만으로 12,000–50,000자 원문에 `compatHash`를 새로 달거나 `prune_legacy_guard_unproved` 범위를 넓히지 않는다. 열린 prune intent와 기존 mirror/영수증을 보존한다. N의 compile/discovery는 `pruned_revision`의 전체 원문 proof로 판단한다. `pruned_by_age` mirror는 1.x 검수 억제 예외와 분리한다. 같은 설치의 이전 번들 공존은 지원 범위 밖이다.

### 원장과 디스크 카드의 불일치

main owner는 intent 복구 후 source receipt skip보다 먼저 관측한다. 현재 branch의 live 바이트와 정확한 raw 인용 revision을 함께 검증한다. 현재 proof로 설명되는 바이트는 원장 마지막 경로 이미지와 달라도 drift 0이다. 현재 proof에는 맞지 않으나 inode·파일 경로·raw 관측이 완전하고 관리 대상 세대가 증명되면 drift 1이다. 경합·마감·소유 불명은 `uncertain`으로 따로 집계한다. A↔B 전환에서 다른 branch의 blob을 복원 입력으로 쓰지 않는다.

증명된 이미지 전이의 view 키는 `(binding, checkout, branch, origin, image SHA, 인용 revision digest)`다. branch는 symbolic HEAD의 전체 ref 이름, detached HEAD는 실제 [checkout 키](../../memvane/store/checkout/checkout_view.py#L190)와 같은 `detached:<HEAD OID>`다. 이름 변경·ref 삭제 뒤 동일 OID를 checkout하면 새 view를 관측하며 지난 view의 head 권한을 넘기지 않는다. 기존 이미지·인용 증거는 현재 checkout의 트리·index·파일·원문 및 같은 binding·생애가 일치할 때 새 view에 연결한다. 해당 이름의 ref 재사용이나 detached OID 이동은 별도 관측으로 재검증한다.

비용 중복 판정은 `(binding, canonical 카드 경로, origin, 입력 이미지 SHA, 인용 revision digest, 목적)`을 사용한다. ref 이름과 checkout 전환 횟수는 포함하지 않는다. 같은 파일·원문·생애가 증명되면 rename/detach/ref 삭제·재생성 자체는 새 검수나 추출을 열지 않는다. 정상 A/B 전환은 원장 참조만 맞추며 유료 0이다. 새 생애나 실제 새 입력은 별도 판단한다(D09–D10).

**이미지 재고정.** [`remember_card_image`](../../memvane/wiki/pipeline/decisions.py#L112)는 현재 기존 `card_image`가 교체 expected와 다르면 기존 행을 유지한다. 새 복구 작업은 작업 ID·검증된 생애·branch·관측 raw 증거, 이전 원장 SHA·inode, 라이브의 expected 전체 SHA·inode와 새 이미지 SHA를 `publish_txns`에 넣는다. publish lock 아래 fd와 경로를 검증하고 교체 뒤 밀려난 파일도 그 expected 값인지 확인한다. 먼저 generated를 게시하는 복구는 그 단계의 이미지와 중간 상태를 함께 확정해 검수 의도가 열려 있는 동안 새 drift 작업을 차단한다. 살아 있는 새 이미지의 SHA·inode 및 원장 CAS가 모두 맞으면 [`finish_publish_txn`](../../memvane/wiki/pipeline/store.py#L626) 트랜잭션에서 `card_image`, 전이 증거, 해당 단계 정산을 함께 확정한다. 중단 복구는 같은 txn과 동일 expected를 사용한다. 경합으로 증명이 깨지면 롤백하거나 `drift_unproved`로 정산하며 미확정 출력을 다음 유료 작업의 seed로 삼지 않는다. 증명된 no-op은 temp inode 대신 이미 live인 inode를 기록한다.

같은 전체 SHA에 inode만 바뀐 canonical 정규 파일은 최신 생애와 branch proof 및 `unowned_card` 부재, 안정적인 fd·원장 CAS 조건으로 파일 쓰기 없이 inode를 다시 묶는다. 재부팅 사이 dev 차이는 영속 대조에서 배제하고 동일 실행 fd·경로 전후 대조에는 현재 dev를 쓴다. 같은 경로의 ownership 복구 뒤 원문 삭제와 supersession 정산이 각각 진행된다(D12–D13). 최소 증거가 없으면 활성 작업을 닫은 `drift_unproved`다. 새 source revision, checkout/branch proof, 소유 증거 확보 또는 명시적 재생성 작업에서만 다시 판정한다.

정확한 현재 출력의 CAS 복원은 유료 0회다. 정확한 후보가 있으면 검수 1회다. 후보가 없어 재추출을 고르면 원문 revision·복구 목적 단위로 한 작업을 만들고 동일 원문의 다른 불일치 대상도 참가시킨다. 같은 원문에 기존 추출 claim·완료 응답이 있으면 우선 재개하거나 재사용한다. 기존 성공 영수증은 유지한다. 일반 [원문 진입 가드](../../memvane/wiki/pipeline/source_results.py#L42)는 성공 영수증이 있으면 재추출을 막는다. 복구 예약만 정확한 기존 영수증 CAS와 원문·복구 작업의 별도 phase에서 그 입력을 한 번 사용할 수 있다. 일반 추출 guard와 성공 영수증은 유지한다. 호출 예약을 진입 전에, 완전한 응답을 첫 카드 쓰기 전에 원장에 저장한다. 다음 카드나 다음 pass는 저장한 응답을 쓴다.

추출 응답은 [`_publish_round`](../../memvane/wiki/compile/wiki_compile_worker.py#L1132)이 나누는 원문 단위의 답이다. 게시 대상은 원문·카드별 소유와 경로 정책을 충족한 후보 전체다. 대상 외 후보도 정상 create/replace·검수·dedup 및 supersession 범위가 된다. 기존 verified replacement는 검수 후 교체하고, 새 카드가 생기거나 다른 기존 카드가 변경·정상 삭제될 수 있다. 유료 검수 `R`은 응답에서 새 검수가 필요한 서로 다른 적격 반환 카드 수다. 중복·기존 exact 판정·검수 행 없는 merge-needed는 빼고, 추가 dedup 판정 등은 따로 센다. 표의 추출 1회는 split이나 미응답이 없는 기본 경로다. 기존 split·재시도 비용은 별도로 계수한다.

대상 카드가 정확히 다시 쓰일 후보로 돌아오지 않으면 `drift_target_unreturned`로 원래 대상과 proof를 정산한다. 대상 파일과 frontmatter는 유지하고 stale 후보는 제외한다. 이 부재만으로 대상 삭제·추가 추출을 열지 않으며 이 작업의 일반 supersession이 대상 파일을 지우는 것도 막는다. 다른 적격 반환 후보는 기존 checkpoint에서 정산한다. 새 원문 revision 또는 명시적 재생성에서 새 판단을 한다(D15).

**확정 · 정답본과 검수 후보가 없는 불일치는 자동 재생성.** 현재 원문의 revision과 소유 증거가 유효할 때 원문 단위로 새 추출하고 적격 반환 후보의 정상 게시·검수를 이어 쓴다. 같은 응답의 형제 카드도 create/replace 대상으로 처리한다. pass는 `verified`·fresh recall 후보, 대상 미반환은 기존 상태·비노출로 정산한다. split·재시도 없는 정상 경로의 유료 호출은 추출 1회와 새 검수 `R`회이며, 추가 split/retry/dedup은 다른 경계로 계수한다. 자동 재생성은 대상 외 추적 카드도 변경·삭제할 수 있고 새 카드는 untracked로 남을 수 있다.

**확정 · Git 관리 카드 파일의 복구·강등 쓰기를 허용한다.** 일반 위키 생성·검수와 dedup keeper도 이미 [첫 카드 게시](../../memvane/wiki/verify/review_queue.py#L113), [검수 게시](../../memvane/wiki/verify/wiki_verify_worker.py#L827), [dedup 게시](../../memvane/wiki/dedup/wiki_dedup_resolve.py#L116)에서 같은 종류의 Git 변경을 만든다. 이번 결정은 복구·강등이 더하는 쓰기를 다룬다. exact 복원은 `verified`·fresh 후보·유료 0회이고, 새 검수나 추출은 해당 작업의 상태와 비용을 따른다. 제품은 자동 stage하지 않는다. 추적 카드의 unstaged 변경으로 충돌하는 `switch`/`checkout`·`pull`/`rebase`가 거절될 수 있고, 이후 사용자의 `commit -a`/`add .`에 카드가 포함될 수 있다.

D11에서는 상대 branch에 대상 카드의 다른 바이트가 있을 때 실제 `git switch` 실패를 기록한다. 제품은 사용자의 Git 작업을 자동으로 수행하지 않는다. 실패 뒤 기존 branch에서 정산된 복구 출력과 비용을 재사용한다. 사용자가 정상 Git 작업으로 차이를 해소하고 전환하면 새 view를 관측한다. 차이 해소 전까지 같은 branch의 추가 유료 0이다.

## 상태 조합표

`N`은 구현 후 1.1.18 writer, `T`는 출시 태그 `v1.1.17^{commit}=037b2200` writer다. 작업 기준 코드는 태그와 `memvane/`이 같다. `N/T`는 양쪽에 있는 seed writer를 각각 실행하고 판정은 N에서 한다. `T→N`은 T가 남긴 실제 입력을 N이 읽어 1.1.18 전용 단계를 시작한다. N 전용 중단점은 N만 쓴다. T 프로세스는 P16의 활성 owner 관측에서만 열려 있고, N의 변환 진입 전에는 종료한다. 현행 판정과 기본 비용의 비교에는 기준 SHA 또는 T writer를 실제로 재개한다. `R`은 원문 단위 응답에서 새 검수가 필요한 적격 반환 카드 수다.

표의 숫자는 해당 경계에 들어오기 **전**의 seed 비용을 뺀 추가 유료 `추출/검수/dedup 판정` 호출 수다. 화살표는 중단 또는 경합 pass와 바로 다음 재개/정산 pass 결과다. 커서가 전진하는 관측은 마지막 조각까지 진행한 뒤 입력을 한 번 더 같게 돌려 새 활성 보류·행·유료 호출이 0인지 확인한다. 분리/게시 등 멱등 효과는 수량 1, 보류·정산 기록은 작업당 최신 상태 1에 수렴해야 한다.

### 세대 이력, 보존, 충돌

| 칸 | writer · 세대 및 관측 | 기대 결과 | 유료 |
|---|---|---|---|
| H01 | N/T · `created`, 검수 켠 첫 게시, 열린 행과 이미지 | 기존 행 재개 → `verified` 1. reload 중복 0 | 0/1/0 |
| H02 | N/T · `created`, 검수 꺼짐 + `unreviewed_disabled`, 다시 켬 | 같은 생애에 검수 1개 생성 → `verified`. legacy 0 | 0/1/0 |
| H03 | N/T · `updated` 발행(폐기 카드 부활), 원문·옛 생애 verdict 존재 | 새 생애 검수 재개. 옛 판정 이전 0 | 0/1/0 |
| H04 | N/T · replace enqueue의 `updated`, pending blob 미게시 | 새 live 생애 0. 같은 replacement 행 재개 → 게시 | 0/1/0 |
| H05 | N/T · paid pass/kept 후 큐 보존 정리 전 → 후, audit 유무 각 실행 | 같은 확정 판정 유지/게시 재개. terminal 이관 1, legacy 0 | 0/0/0 |
| H06 | N/T · 동일 초·바이트의 서로 다른 `created`, 첫 결과 후 실제 카드 삭제·재생성 (제품 writer로 두 origin) | 새 생애만 검수. UUID/id 결합으로 두 origin 구분 | 0/1/0 |
| H07 | N/T · 같은 초·같은 바이트 게시 재호출과 큐 claim 재개, inode 동일 | 같은 생애의 검수·지불 증거 재사용. 새 유효 생애 0 | 0/0/0 |
| H08 | N/T · `generated` keeper에 dedup 전이, 첫 게시 SHA와 keeper SHA가 다름, 기존 verify job은 다른 proof | 검수 공백을 현행 전이로 분류. 정확한 새 입력 검수 생성. `legacy_history_unverified` 0. 별도로 기준 SHA의 두 판정 결과를 각각 기록 | 0/1/0 |
| H09 | N/T · dedup loser 삭제 직후 및 pair/audit 보존 정리 뒤 | loser 재생성 0, keeper/보관본 수 유지 | 0/0/0 |
| H10 | N/T · 원문이 사라져 카드 삭제 확정 전후 및 보존 정리 뒤 | 보관본 1, 활성 카드·열린 작업 0, 같은 바이트로 부활 0 | 0/0/0 |
| H11 | N/T · 수동 unlink 뒤 같은 원문 pass, 이어서 실제 원문 edit | 동일 원문 정산 → 새 revision에서만 카드 생성 | 1/1/0 |
| H12 | N/T · 확정 휴지통 영수증 → mature proof cleanup, 중간 중단 후 재개 | 해당 생애의 판정만 정리. 같은 초·같은 경로의 다른 생애를 지우지 않고 자동 부활 0 | 0/0/0 |
| H13 | T→N · T 첫 검수 미응답, 예약 1·`_verdict` 없음. compile이 죽은 claim, 복귀한 큐, verify가 다시 선점한 claim을 각각 관측. 동일한 큐·claim 상태에서 순서만 다른 조합은 같은 `open` 분기를 공유 | 기존 job·proof가 두 번째 슬롯에서 재시도한다. 성공 시 기존 경로 게시. open 상태의 이력 공백·보정 키·신규 보정 행 0 | 재개 검수 0/1/0 · 보정 0/0/0 |
| H14 | N/T · verify job의 근거 없는 stale/missing 종료 후 같은 generation proof 복원 | 무과금 증거를 바탕으로 새 검수 생성, 같은 입력에서 행 1 | 0/1/0 |
| H15 | T · 태그 owner가 실제 1.x 이관을 실행한 상태, provenance 미증명 | 이관 이력 미확인으로 정산. current-history 수에 포함하지 않음 | 0/0/0 |
| H16 | N/T · 실제 verify pass stamp → terminal verify job·audit의 보존 정리 전/후. verified 출력 SHA≠최초 생성 SHA | UI는 정확한 연결 증거 회수 또는 `current_history_missing` 표시. 이미 verified라 자동 generated reload 등록 0, legacy 0, 기존 상태 유지 | 0/0/0 |
| H17 | N/T · sourceRevisions 없는 기계 카드의 비-schema3 lifecycle backfill 게시 및 reload, schema3 거절 각각 | 비-schema3는 전이 연결, generated이고 실제 새 검수 입력이 준비된 경우에만 검수 1. 기존 exact 결과는 재사용. schema3는 게시·새 행 0 | 새 검수 0/1/0 · 기존 결과/거절 0/0/0 |
| H18 | N · H19/H21 보정 job 생성 직후 / 확인된 무과금 / 유료 보정 진입 미응답 / 판정 커밋 뒤 중단 각각 | 기존 job으로 첫 슬롯 / 환급한 동일 슬롯 / `review_recovery_interrupted` 종결 / 저장 판정 게시. 기존 job 재진입·새 보정 키·미응답 뒤 재호출 각각 0 | 각 0/1/0 · 0/1/0 · 0/0/0 · 0/0/0 |
| H19 | T→N · 종결된 일반 검수에 미반환 1·2건. 환급→미반환, 미반환→환급→예약 전 중단, paid slot·dead claim 소진을 각각 관측 | 동일 revision에 열린 job·유효 판정·보정 키가 없으면 보정 인계와 신규 job 각각 1. 다음 동일 pass 보정·유료 호출 0 | 0/1/0 |
| H20 | N/T · 미반환 진입이 남아 있고 원 claim 또는 job이 열림 | 열린 동안 보정 0. 원 job 종결 뒤 H19/H21의 상태 조건을 검사 | 열린 동안 0/0/0 |
| H21 | N · H19와 같은 순서 조합. T/N의 유효 판정 반환, 무과금만 확인, 별도 엔진의 환급, 유효 판정 없이 `done`인 조합도 대조 | 원 job이 종결되고 미반환 증거가 있으면 보정 1. 유효 판정·열린 job은 기존 경로를 유지하며, 미반환 없이 소진하면 `review_no_unreturned_entry`로 정산 | 대상 0/1/0 · 대조 0/0/0 |
| H21 증명 불가 | T/N · 미반환 뒤 같은 엔진의 반환 오류 또는 무효 출력 | T는 앞선 진입을 구분할 수 없어 `review_unreturned_entry_unproved`로 정산한다. N은 미반환 1건을 증명해 보정 job 하나를 만든다. 종결 다음의 동일 pass는 0 | T 0/0/0 · N 0/1/0 |
| H21 T transport 소진 | T · 미반환 이후 같은 엔진 transport가 슬롯 계수를 지우고 일반 검수가 재회수 한도로 소진 | 미반환 진입을 복원할 수 없어 보정 0. `review_no_unreturned_entry` 기록 | 0/0/0 |
| H21 T 무과금 종결과 증명 불가 | T · 유효 판정과 열린 job이 없고 `unpaid_close`의 일반 검수에 혼합 슬롯 영수증이 남음 | `review_unreturned_entry_unproved` 기록. 일반 재적재와 보정 각각 0 | 0/0/0 |
| H22 | T→N · 보존 정리로 실제 게시와 no-op을 구분하는 txn 연결이 없음. 같은 입력의 종결 판정은 남음 | 기존 생애 하나와 해당 판정 유지. 다음 동일 pass의 신규 작업과 호출 0 | 0/0/0 |
| H23 | T→N · 동일한 게시 연결 공백이 있고 종결 판정이 없는 fresh `generated` | 기존 생애 하나, `current_history_missing`, 복구 검수 키 1개. 다음 동일 pass의 신규 작업과 호출 0 | 0/1/0 |

### 영속 쓰기 사이의 중단과 재부팅

| 칸 | writer · 중단 경계 | 기대 결과 | 유료 |
|---|---|---|---|
| P01 | N/T · first review 큐 커밋 → temp/txn 생성 전 | 카드 없는 행 종결 → 원래 compile 재개. 저장된 답을 사용해 한 번 생성. 답 부재·과금 불명은 P08 | 0/1/0 |
| P02 | N/T · publish temp fsync → `begin_publish_txn` 전 | 소유 txn 없는 temp 정리 → 저장 답에서 게시 재개 | 0/1/0 |
| P03 | N/T · publish txn 커밋 → rename 전 | intent 재개 → 카드 생성과 image/generation 확정 1 | 0/1/0 |
| P04 | N/T · rename → image/generation/txn 정산 전, `st_dev` 변화 유/무 | 영속 inode·SHA로 롤포워드. 중복 생성·검수 0, 기존 검수 1 | 0/1/0 |
| P05 | N/T · txn 정산 → temp 정리 전 | 경로별 temp 정리만 재개. 새 이미지·세대 0 | 0/0/0 |
| P06 | N/T · `_verdict` 커밋 → verify publish/terminal 정산 전, 재부팅 포함 | 저장 판정 재사용 → `verified` 또는 이미 확정 확인 | 0/0/0 |
| P07 | N/T · verify 카드 exchange → verify queue terminal 전에 중단 (게시 txn 확정 전/후 각 실행) | 게시 복구 → 기존 verify 행 정산. 같은 생애 판정·게시 중복 0 | 0/0/0 |
| P08 | N/T · 일반 추출·검수에서 확정 무과금 / 최초 미응답 뒤 claim 회수 / 재시도도 미응답 / 별도 `_regenerationReview` 단일 진입 각각 | 무과금은 해당 예약 환급·재개. 일반 미응답은 기존 verify 슬롯 또는 추출의 원문 revision source guard에 남은 한 번으로 재개. 두 진입 뒤 stall 또는 단일 진입 소진은 종결. H19는 원 job 종결 뒤의 별도 정책 | 환급·첫 재개는 추출 1/0/0 또는 검수 0/1/0 · 소진 0/0/0 |
| P08 환경 대기 | T/N · 첫 검수 연결이 있거나 없는 일반 검수가 CLI 부재로 소진 | 같은 환경에서 대기 영수증 변경과 적재 각각 0. CLI 설치 후 일반 검수 적재 1, 보정 0. 다음 pass의 적재와 호출 각각 0 | 동일 환경 0/0/0 · 설치 후 0/1/0 · 다음 0/0/0 |
| P08 환경 대기와 미반환 | T/N · 첫 검수 연결 없는 일반 검수에 미반환 1건이 남고 재시도가 CLI 부재로 소진 | 같은 환경에서는 대기 영수증 변경·적재·보정 각각 0. CLI 설치 후 일반 검수 적재 1, 보정 0. 재개 검수 통과 뒤 적재·추가 호출 각각 0 | 동일 환경 0/0/0 · 설치 후 0/1/0 · 통과 뒤 0/0/0 |
| P09 | N/T · dedup verdict·keeper 계획 → keeper 게시 → loser 보관 → pair 완료 사이 각각 | checkpoint 재개. keeper 1, loser 보관 1, 열린 pair 0 | 0/0/0 |
| P10 | N/T · 보관 파일 fsync → retire intent, intent → 파일 분리, 분리 → 미확정 영수증, 영수증 → 분리본 삭제, 삭제 → dir fsync/확정 사이 각각 | 영수증 전은 롤백 후 새 증거로 삭제, 영수증 후는 삭제 재개 또는 기존 파일 존재에 따라 롤백. 확정 보관본 1 또는 증명된 롤백 | 0/0/0 |
| P11 | N/T · 검수 행 보존 정리에서 판정 승격과 큐 삭제 사이, 별도 audit 정리 전/후 | 동일 트랜잭션 롤백 또는 둘 다 확정. 다시 정리해도 판정 1 | 0/0/0 |
| P12 | N/T · frozen/backfill 답과 형제 checkpoint → 큐/카드 게시 중단, 현재 판정이 supersession/복구로 들어옴 | 기존 답·형제 진행 재개, 이미 게시된 경로 변경 0. seed에서 답 완료 | 0/0/0 |
| P13 | N/T · discard intent 준비 → exchange → image·queue 확정 → temp 정리 사이 각각, 재부팅 포함 | discard 복구 선행. 과금 없는 기존 전이 재개, drift/강등 작업 생성 0 | 0/0/0 |
| P14 | T→N · 첫 변환 배치에서 row → 커서 사이, 배치 커밋 → 다음 배치 전 각각 중단 | 배치·커서 동시 롤백 또는 확정. 재개 뒤 대상 생애별 전이 1, 완료 마커 1, 중복 잔여 0 | 0/0/0 |
| P15 | T→N · 마지막 변환 배치와 완료 마커 commit → owner 재시작 | 마커 1, 변환된 행은 그대로, 재변환·신규 작업 각각 0 | 0/0/0 |
| P16 | T→N · T owner가 실제 claim을 보유한 동안 N 진입 → T 종료 및 epoch 변경 | 생존 시 `upgrade_owner_active` 1과 변환·정리·신규 큐잉 각각 0. 종료 증명 뒤 기존 claim을 정산하고 마커 1 | 0/0/0 |
| P17 | T→N · 배치 변환이 필요한 상태에서 retention 시도(변환 fence 획득 전/진행 중/완료 뒤) | fence 전후에 삭제 순서를 검증. 변환 시작 뒤 마커 전 증거 제거 0, 완료 뒤 이관 증거 1과 고아 0 | 0/0/0 |
| P18 | N · 전이 게시의 파일 교체 → 전이+image+작업 완료 트랜잭션 직전 및 직후 중단 | txn 재개 또는 완료 재인식. exact 출력만 전이·image·영수증 각각 1, 다음 미확정·drift 0 | 0/0/0 |
### 공통 원문 한도 업그레이드

| 칸 | writer · 12,000 → 50,000 업그레이드 입력 | 기대 결과 | 유료 |
|---|---|---|---|
| U01 | T→N · 12,000자 설정에서 게시 및 검수를 완료한 카드, 원문 길이 ≤12,000 / 12,000 초과 각각, 전체 revision은 동일 | 안정적 기존 상태·fresh recall 유지. 기본값만 바뀐 새 source 작업·검수 0 | 0/0/0 |
| U02 | T→N · 같은 전체 revision의 성공·빈 후보·실패·정책 종결 추출 영수증과 겹치는 source 발견 이벤트 각각 | 영수증과 discovery 진행 재사용. 원문 변경 이벤트·새 추출 작업 0, 구 영수증 삭제 0 | 0/0/0 |
| U03 | T→N · 기존 source job에 유료 응답 checkpoint, 일부 형제 게시. 구 창에서 절단되지만 50,000자 안에 드는 원문에서 저장된 잘림 여부 있음/없음 각각 | 저장 답·coverage·형제 cursor로 남은 게시를 재개한다. 저장된 절단이면 `record_after`에 그 값을 넘겨 `held_truncated` 판정을 보존한다. 값이 없으면 coverage 미증명으로 정산하고 삭제 후보를 만들지 않는다. 양쪽 모두 새 추출·split 0, 남은 후보의 미실행 검수만 진행 | 0/R/0 (기존 미실행 검수만) |
| U04 | T→N · (a) 첫 예약 전 대기 source/일반 verify, (b) `reserve_followup`이 쓴 대기·지연 J2, (c) `publish_plan`·`consume_plan_entry`의 대기 retro plan 항목 또는 열린 `_retroReview` | 적격이면 (a)는 구 입장 한도, (b)는 저장된 `_autoReverify.input.maxSourceChars`, (c)는 입증된 구 plan·입장 한도와 engine anchor로 원 작업을 실행한다. 기본값만 바뀐 경우 `verify_input_changed` 0. 입증 실패는 사유와 `generated`·검색 제외로 종결 | (a) 1/0/0 또는 0/1/0 · (b)/(c) 0/1/0 · 입증 실패 0/0/0 |
| U05 | T→N · (a) 추출·일반 검수·J2·retro가 구 한도에서 예약한 뒤 응답 전 중단, (b) 12,000자 J1 답 저장 뒤 중단, N에서 첫 J2 예약 | (a)는 같은 proof로 남은 슬롯만 재개한다. (b)는 J1 정산이 저장된 `verifyInput`으로 J2를 한 번 예약하고 그 창으로 호출한다. 두 경우 모두 새 기본값만으로 `verify_input_changed`·새 attempt 키를 만들지 않는다. 응답이 이미 저장된 job 자체는 게시·정산만 잇는다. 소진·미증명은 증거와 사유를 남기고 닫는다. H19–H21 보정 자격은 별도로 판정한다 | (a) 여유 추출 1/0/0 또는 검수 0/1/0 · (b) J1 0/0/0, 적격 J2 0/1/0 · 소진/미증명 0/0/0 |
| U06 | T→N · (a) 결과 저장 claim·terminal 검수 증거, (b) 1.x `verify-skipped.jsonl`에서 T가 이관한 `bodyHash`만 있는 `verify` 행과 동일한 12,000자 초과 원문, (c) (b)와 앞 12,000자가 같고 뒷부분의 전체 revision 변경이 증명된 대조 입력 | (a)는 저장 판정을 게시·정산만 한다. (b)는 cursor 재구축·전체 재스캔 뒤에도 worker·discovery 모두 고정 12,000자 해시를 비교해 억제를 유지한다. (c)는 실제 원문 변경에 기존 추출 admission을 적용한다. 변경 증거가 없으면 (b)로 판정한다 | (a)/(b) 0/0/0 · (c) 최초 1/0/0 및 정상 적격 후속 검수 |
| U07 | T→N · 구 창의 `held_truncated`와 같은 원문, 명시값 없는 50,000자 기본값 도입. 50,000자 정확히 / 50,001자 각각 | 한도 이내는 강등 검수 1회, 초과는 generated·검색 제외로 정산. 과거 답의 coverage는 유지한다. 모두 새 추출 0 | 이내 0/1/0 · 초과 0/0/0 |
| U08 | T→N · 실제 원문 변경 또는 명시적 재컴파일. 설정 미기재 / 명시 12,000자 / 별도 명시값 각각 | 신규 적격 입력에서만 새 추출. 미기재의 유효 한도는 50,000자, 명시값은 그대로 쓰고 일반 후속 검수도 같은 값 사용 | 정상 최초 추출 1/0/0 및 실제 적격 후속 검수 수 |
| U09 | N · 50,000자 근처 원문의 단일 엔진 추출·일반 검수. 시계를 제어해 120초 전 정상 응답 / 매번 timeout 반환 / 입증 불가한 종료 신호 / 예약 후 worker 중단을 구분 | 기본 실행 제한은 단계별 120초다. 정상 응답은 저장·게시, timeout은 기존 transport 대기 3회 뒤 종결한다. 입증 불가한 종료 신호는 환급 없이 정산하고, 예약 후 중단은 원 job의 claim 복귀와 남은 미응답 슬롯을 사용한다. 대기 중 및 종결 후 새 일반 호출 0, 별도 보정은 H19/H21에서 판정한다 | 정상 1/0/0 또는 0/1/0 · timeout 최초 1/0/0 또는 0/1/0, 유예 만료마다 같은 수로 3회 · 미응답은 기존 슬롯이 남은 pass만 1/0/0 또는 0/1/0 · 대기/소진 후 0/0/0 |
| U10 | T→N · age prune의 같은 전체 revision과 활성 intent/영수증. minimal settings 프로젝트의 11,999자 / 12,000자 정확히 / 12,001–50,000자, 그리고 prune 호출에 유효한 명시 큰 한도가 주어지는 대조 | minimal settings에는 `compile.maxSourceChars`를 적을 수 없으므로 항상 미기재로 판정한다. 11,999자에는 연속 관측·검수 활성 등 기존 가드 충족 시 `compatHash` 유지. 12,000자 이상은 미기재에서 계속 `prune_legacy_guard_unproved`이며 mirror를 쓰지 않는다. 명시값을 받은 경로는 기존 경계로 판단한다. 열린 intent와 기존 영수증을 재사용하고 N의 추출 억제는 `pruned_revision` 전체 proof로 유지한다 | 0/0/0 |

### Git·게시·경로 경합

| 칸 | writer · 관측 | 기대 결과 | 유료 |
|---|---|---|---|
| B01 | N/T · A에서 증명된 부재, B의 tip 원문 보유, 각 view 기게시 | A만 기존 stage에 trust 해제 게시. B head와 corpus, 활성 카드 불변 | 0/0/0 |
| B02 | N/T · B checkout이나 A에 정확한 revision 복원 | 대상 view 후보 자격 복원. 기존 카드에 대한 검수 생성 0 | 0/0/0 |
| B03 | N/T · 커밋 전 디스크 부재가 완전 증명됐고 HEAD/index가 원문을 추적하거나 마지막 카드 commit 미확인(각 실행), 이어 현재 원문 복원 | 현재 view 후보만 제외, 활성 카드와 다른 view 유지, 인용 부재 카드 주입 0. 정확한 revision 복원 뒤 후보 자격 회복. Git 계보 가드는 활성 삭제를 보류 | 0/0/0 |
| B04 | N/T · 다중 인용, 한 원문만 B에 남고 A는 증명된 부재 | A에서 카드 한 장 제외, 다른 인용이나 다른 view 파일 수정 0 | 0/0/0 |
| B05 | N · stage → publish 직전에 현재 checkout의 ref 교체·삭제·이름 변경, 또는 다른 ref만 이동·삭제 각각 | 현재 view 증거가 바뀌면 stage를 폐기하고 재관측. 관련 없는 ref만 바뀌고 raw 부재·현재 checkout 증거가 일치하면 기존 stage를 이어 게시 | 0/0/0 |
| B06 | N · 같은 경계에 symbolic HEAD 변경(동일 OID 포함), detached/reset, Git 작업 개시 각각 | 이전 checkout 증거 폐기 → 대상 checkout 안정 시 재개 또는 Git 작업 조건 종결 | 0/0/0 |
| B07 | N · 같은 경계에 index 단계 추가 또는 원문 디스크 복원(각 실행) | 증거 폐기 → 기존 검색 적격성 유지 또는 복원, 삭제 0 | 0/0/0 |
| B08 | N/T · sibling worktree, hardlink·symlink·대소문자·Unicode 별칭 (파일 시스템별 실제 alias/별개 경로 각각) | 같은 정체로 확인한 정상 경로만 재평가. 모호/경계 밖이면 사유 정산, 다른 대상의 delta·삭제 0 | 0/0/0 |
| B09 | N/T · 불완전 raw scan, FIFO/권한 오류, 탐색 중 deadline, 게시 직전 deadline 각각 | 남은 커서/새 관측으로 재개. 반복된 무진전 입력은 uncertain 정산. 이전 head 유지 | 0/0/0 |
| B10 | N · stage 커밋 → head CAS 전, head CAS → wake ACK 전 각각 | checkout·원문 증거 재관측 후 재개, 이미 완료된 effect 세대 1 | 0/0/0 |
| B11 | N/T · 삭제 분리 직전/뒤 다른 ref 보유·HEAD·index 변경 각각 | 영수증 확정 전에 검증 거절 또는 롤백. 보관 미확정과 활성 1, 다음 pass 동일 삭제 0 | 0/0/0 |

### 강등과 불일치

| 칸 | writer · 관측 | 기대 결과 | 유료 |
|---|---|---|---|
| S01 | N/T · `record_after` 즉시 `held_ratio`(경계 아래·정확히 절반·초과), 또는 `pending` → 재작성 카드 검수 통과 → 실제 Git이 옛 카드를 복원해 확대된 census에서 `_settle_one`이 `held_ratio` 기록 | 초과일 때만 강등 모수, generated → pass면 최신 verified, 예전 인용 verified 0. settle 분모는 기존·현재 중 큰 값 | 강등 검수 0/1/0 (카드당) · 미해당 0/0/0 |
| S02 | N/T · `held_ratio`, 완전한 증거의 fail | generated → 보관 및 삭제, 기존 두 번째 부정·재생성 경로 호출 0 | 0/1/0 |
| S03 | N/T · 유효 원문 한도를 넘어 `held_truncated`, 기본 50,000자 초과 또는 명시한 공통 한도 초과 | 증명된 대상은 generated·검색 제외로 정산. 검수·삭제·다음 동일 입력 재시작 0 | 0/0/0 |
| S04 | N/T · `incomplete`/불완전 keep 또는 `held_no_rewrite`/`held_review_failed`/미증명 소유 각각 | 합격 모수 밖 사유별 집계, 기존 이미지와 상태 유지, stale 최종 반환 0, 강등·삭제 0 | 0/0/0 |
| S05 | N · 강등 intent+행 커밋 → 교체 직전, 교체 → verify claim 가능 전 각각 | 생성 중간 상태를 검색에서 제외, 검수 행 하나를 활성화해 재개 | 0/1/0 |
| S06 | N · 검수 시작/결과 저장 뒤 원문·카드·binding 변경(각 실행) | 옛 입력 verdict 게시/삭제 0. 해당 작업 종결 → 새 입력만 독립 판단 | 시작 전 0/0/0 · 결과 도착까지 0/1/0 |
| S07 | N · fail 저장 → retire intent/보관 → active 분리 → 영수증 확정 사이 각각 | P10 경계 규칙 재사용, 동일 fail로 삭제 재개 | 0/0/0 |
| S08 | N · inconclusive/invalid·quota 미도래·검수 비활성(각 실행) | verdict 수신은 generated 사유로 정산. quota는 기존 due까지 새 행 0. 비활성은 설정 변경 대기 | 수신 0/1/0 · 미도래/비활성 0/0/0 |
| S09 | T→N · T 보류·정상 큐 seed, N의 보류 증거 전환 중단, 같은 원문에 정상 검수/dedup 작업이 먼저 있음 | 대상 변경 전 기존 작업을 재개·정산하고 다시 대조. 일치할 때만 새 강등 작업 1 | 동일 기저 작업 외 강등 검수 0/1/0 또는 대상 변경 0/0/0 |
| S10 | T→N 또는 N · `held_truncated`의 현재 revision이 공통 한도 내로 들어온 상태, U07 포함 | 대상별 전용 검수 하나만 활성화. pass는 최신 verified·fresh 후보, 전체 입력의 확정 fail은 보관 삭제. 이전 추출 결과 재사용 | 0/1/0 |
| S11 | N · S10 전용 검수의 첫 진입 미응답 또는 결과 저장 후 재개, 초과 판정과 동일 입력 대조 | 미응답은 generated·비노출 종결, 저장 결과는 게시/삭제만 재개, 초과는 검색 제외 유지. 두 번째 보정이나 검수 재등록은 0 | 경계 이후 0/0/0 |
| S12 | N/T · supersession scan 중 마감, 기존 `_scan_timed_out`의 retry/더 긴 예산도 각각 | 쓰기·강등 없이 커서 새 관측. 동일 무진전 반복이면 `supersession_scan_unproved`로 정산, 작업 증식 0 | 0/0/0 |
| S13 | N/T · 후보 또는 source의 대소문자·Unicode·hardlink·symlink 별칭, 증명 가능/모호 각각 | canonical 동일 대상은 한 번만 S01/S03으로 넘김. 모호한 경로는 `supersession_scan_unproved`, 동명이인 쓰기·삭제 0 | 판정 pass 0/0/0 |
| S14 | N/T · supersession scan의 EACCES/EIO/노드 변화, 재관측 회복 유/무 | 오류로 누락된 목록에서 강등하지 않음. 안정되면 이어 판정, 반복 오류는 `supersession_scan_unproved`, 변경 0 | 경합 pass 0/0/0 |
| D01 | N/T · 최신 생애·브랜치 증거의 이미지 SHA 일치, inode/dev 둘 다/각각 변함 | 내용 drift 0. inode를 현재 정규 파일로 원장 CAS 재고정. dev만 바뀌면 갱신 불필요. D12/D13의 삭제 경로가 재개 가능 | 0/0/0 |
| D02 | N/T · Git 전환 뒤 원문은 현재 B, 카드만 옛 revision. B 원문과 일치하는 완료 이미지가 있음 | drift 1 → B 결과 CAS 복원, card_image 재고정·최신 인용, 다음 pass drift·stale 각각 0 | 0/0/0 |
| D03 | N/T · 현재 생애로 설명되지 않는 이미지, 증명된 후보·검수 입력은 완전, 완료 출력 없음 | drift 1 → generated → 유효 pass의 verified+image 재고정+영수증 한 번. 다음 pass drift·stale·추가 호출 0 | 0/1/0 |
| D04 | N/T · drift와 정상 원문 추출 영수증, 정답본·검수 후보 없음. 같은 원문에 복구 대상과 정상 반환 카드가 여럿 | 원문 단위 자동 재생성. 대상·적격 형제 create/replace·검수, 다른 unreturned는 정상 supersession 판정. 대상 pass·image 정산 뒤 drift·stale 0 | 1/R/0, 일반 split/retry/dedup은 별도 |
| D05 | N/T · 보관·dedup 삭제·사용자 unlink로 live 경로 부재(각 실행) | 부재 사유 정산, 동일 revision 자동 재생성 0 | 0/0/0 |
| D06 | N/T · 비교 도중 ref/HEAD/index 변경·alias·마감·접근 오류(각 실행) | uncertain으로만 계수, 쓰기 0 → 안정되면 해당 D칸으로 재개 또는 동일 실패 종결 | 경합 pass 0/0/0 |
| D07 | N · 복구 작업 commit → 큐 반영, 파일 교체 → 이미지·작업 완료 트랜잭션 전, view head → wake ACK 전 각각 | 동일 작업 재개, 게시·image·영수증 확정 1, 정산 뒤 drift 0. 커밋 전 재개 시 P18의 동일 CAS | 결과 저장 이후 0/0/0 |
| D08 | T→N · `card_image` 부재/잘못된 생애/명시적 `unowned_card`, 원문 최신 각각 | `drift_unproved` 종결 1, 활성 작업·자동 복원·삭제 0. 새 source revision·checkout/소유 proof·명시적 재생성에서 다시 판정 | 0/0/0 |
| D09 | N/T · 기존 원장 마지막은 A, 동일 checkout에서 검수 증거가 있는 B의 카드와 일치하는 B 원문으로 전환 | B 이미지로 원장만 재고정. drift 0·fresh recall 후보·Git 변경 0, A 증거 유지 | 0/0/0 |
| D10 | N/T · (a) 증명된 A↔B 반복 (b) 한 proof는 D14에서 보정 (c) 같은 proof로 branch rename·detached 전환·ref 삭제 후 동일 OID checkout·이름 재사용 각각 | a) 정상 전환의 drift·유료·Git 변경 0. b) 이미 보정한 값의 0회 복원 및 Git 차이 계수. c) 새 view 권한을 현재 checkout에서 확인하고 같은 생애·증거의 보정 키 0, 같은 이름/다른 proof는 재검증 | 증명된 전환 0/0/0 · b 보정까지 총 0/1/0 |
| D11 | N · B의 추적 카드 복구로 HEAD와 다른 unstaged 이미지가 생기고 다른 branch Git 버전도 다름, 실제 `git switch`·`commit -a`·`git add .` 각각. 일반 생성·검수 게시를 기준선으로 별도 실행 | 복구 뒤 fresh 후보, unstaged 1·제품 stage 0. 충돌 switch 거절 및 이전 branch 유지, 같은 pass 추가 과금 0. Git 차이 해소 후 새 view 수렴. 일반 게시와 복구 모두 commit/add fixture는 카드 포함 | exact 복구 경계 0/0/0 · 기준선 정상 게시 비용 별도 |
| D12 | N/T · D01에서 재고정 후 원문 삭제, lineage와 ownership 증명 | 원문·카드 삭제 정산, 확정 보관본 1, 활성 카드 0 | 0/0/0 |
| D13 | T→N · T의 `held_ownership/card_image_unproved`와 D01 재고정. (a) 전이 커밋 전 중단 (b) 커밋 뒤 settle 전 중단 (c) intake의 기존 held/pending 스냅샷 정산 및 proof 복원 경합 | a) 재고정 증거로 동일 CAS 재개 b) `heldCards`에서 해당 카드만 제외한 pending 및 영수증 1 c) intake ACK가 삭제 작업을 지우거나 되돌리지 않는다. 원문·카드 증거 유지 시 확정 보관본 1·활성 대상 0·추출/검수 재개 0 | 0/0/0 |
| D14 | N/T · HEAD/index/disk의 B 카드·원문 인용이 일치하고 생애는 증명되나 정확한 검수 결과가 없음 | 검수 후보를 1개 정산해 pass 게시·image 재고정. 재전환 후 추가 호출 0, 추적 바이트 변경은 unstaged | 0/1/0 |
| D15 | N · D04의 답에 복구 대상이 없고 적격 형제는 있음/없음 각각, checkpoint 이후 중단 포함 | 대상은 `drift_target_unreturned` 정산 1, 파일·frontmatter 유지·stale 비노출, 대상 보관 삭제 0. 형제만 답에서 create/replace·검수, 다음 동일 관측은 추가 작업·호출 0 | 형제 있음 1/R/0 · 없음 1/0/0, 일반 split/retry/dedup은 별도 |

## 영속 writer와 reader

CodeGraphContext는 main 체크아웃의 정확한 로컬 경로를 `repo_path`로 지정해 조회한다. 기준 색인 `b39a5d09`의 `memvane/`은 대상 HEAD와 같다. `find_callers`로 `remember_card_image` ← `finish_publish_txn` ← `publish._apply/_recover_one`, `classify_review_history` ← `match_verify_outcome` ← UI/lifecycle/sync, `record_after` ← `_publish_extracted`, `retire_deleted_source` ← compile/lifecycle, `classify_cards` ← sync 연결을 확인한다. 그래프가 다른 worktree를 함께 반환하는 결과는 main 파일로 거른다. 호출 제한, 동적 alias/mixin 및 SQL·파일 경로는 `rg`와 소스·태그 대조로 보완한다. 예를 들어 그래프에서 `reconcile_reviews` 호출이 비지만 `pipeline.api.reload_reviews`가 구현을 별칭 import해 호출한다.

아래 경로는 달리 적지 않으면 `memvane/` 기준이다. T는 아래 실제 writer와 동일한 코드 경로를 쓴다. SQLite 스키마는 [`wiki/pipeline/schema.py`](../../memvane/wiki/pipeline/schema.py)에 고정된다.

| 영속 데이터 | 현행/T writer | 제품 reader 및 정리 |
|---|---|---|
| `compile_jobs` 및 claim, source revision, job ID·token | `wiki/intake`의 `api.append_source_jobs`, 수동 `wiki/verify/manual_requeue.enqueue_manual_recompile`, `pipeline/store.append_compile_unless_open`, `pipeline/queues`의 `_insert_job/claim_jobs/finish_claim/recover_dead_claims` | `wiki_compile_worker`의 `claim_queue/_main_locked/_dedup_source_batch`, `selected_execution`, `retention.prune_terminal`, `pipeline.summary` |
| `verify_jobs`: review/replace, `pending_blob`, `_publishOrigin`, `_verdict`, 재시도·claim | `verify/review_queue.publish_first_card/enqueue_review/reconcile_unreviewed`, `pipeline/review_reload._queue_unsettled`, `verify/manual_requeue`, `pipeline/verify_queue`의 claim·verdict·finish 및 재검수 예약/정산, `pipeline/discard_exchange` | `verify/wiki_verify_worker.process_row`, `verify/review_queue.pending_source_review/auto_resume_state`, `review_reload._verify_jobs_status`, `verdict_proof.verify_outcome_index`, `compile/supersession._open_targets`, lifecycle/idle/backlog·UI 요약, `retention.prune_terminal` |
| `verify_jobs` 및 `verify_recheck`의 `_autoReverify.input`·`_retroReview`와 retro plan 상태 | `pipeline/verify_queue.reserve_followup`이 J1의 `verifyInput`을 J2에 복사하고 `publish_plan/consume_plan_entry`가 구 plan 증거를 보존·소비해 retro job을 쓴다. `settle_followup`이 결과를 쓴다. | `verify/wiki_verify_worker._review_attempts`가 저장된 engine/mode 및 retro engine을 고른다. `_paid_verdict`는 snapshot/load, `_invoke_review_plan/_with_observed_verify_input`은 `_verify_input`의 기대·관측 비교, `_verify_attempt_identity`는 예약 proof, `_obtain_verdict`는 완료 정산 proof에 유효 창을 읽는다. N은 U04/U05의 고정 값을 모두에 전달한다. |
| `card_generations`: id, origin, target, source hash, action, row JSON, review state, card SHA, revision digest, 최초 review ID | `verify/review_queue._first_card_generation/publish_first_card` → `pipeline/store.finish_publish_txn` → `pipeline/decisions.insert_generation`. `wiki_compile`의 교체 큐 기록은 `append_generation`. `pipeline/migrate`의 이관은 `import_v1_ledgers` 같은 생애에서 바이트를 바꾸고 새 generation을 쓰지 않는 writer는 `dedup/wiki_dedup_resolve._publish_keeper`, `verify/wiki_verify_worker._commit_verified_image`, 비-schema3의 `lifecycle/wiki_source_retire.record_source_revisions`다. | `review_reload._target_ledger_evidence/current_publish_generation/_first_review_anchor`, `verify/verdict_proof._ledger_rows`, `verify/review_queue._engines`, `discard_exchange._latest_publish_gen_in_cur`, `publish.card_recovery_state`, `retention.prune_generations/permanent_deletion_candidate` |
| `publish_txns` + `.publish-*.tmp` | `pipeline/publish.publish_card/_apply/_recover_one`와 `store.begin_publish_txn/finish_publish_txn`. 진입은 compile/첫 게시, verify pass, dedup keeper·label transfer, lifecycle/원문 revision 갱신 | `pipeline/publish.recover_publishes/recover_card_intents/card_recovery_state`, `decisions._release_card_image`, `verify/wiki_verify_worker._published_generation_matches`, `wiki/dedup/wiki_dedup_review._classify_merge_checkpoint`, `selected_execution`, `retention.prune_terminal` |
| `suppressions`: `card_image`, `unowned_card`, `discard_intent`, `discard_image_link`, `preserved_discard_temp`; `.discard-*.tmp` | `pipeline/decisions.remember_card_image`, `pipeline/discard_exchange.discard_card_exchange/_commit_discard_stage3`, `pipeline/discard_recovery.recover_discard_intents` | `pipeline/records.card_image_matches/_retirement_image_allows`, `publish.card_recovery_state`, `review_reload`, `verify/verdict_proof`, `discard_exchange.inspect_negative_streak/blocked_card_targets`, lifecycle retire/prune/trash/preview, dedup scan, compile idle/retention |
| `suppressions`: `verify_verdict`, `verify_proof`, `verify_recheck`, `verify` | `verify/verdict_proof.record_terminal_verdict`, `verify/wiki_verify_worker._record_raw_verdict`, `pipeline/discard_exchange`, `review_reload.write_review_suppression/write_receipt/bind_first_review`, `verify_queue.reserve_followup/settle_followup`, `retention._promote_pruned_verify_verdicts`, `migrate` | `review_reload._suppression_status/_current_recheck_status`, `verdict_proof.match_verify_outcome` → `ui/wiki_generated_summary.match_card_outcome`, `ui/wiki_actions`, `wiki_lifecycle._needs_auto_verify_or_publish`, `sync/product_sync_worker._publish_held_card_resumable`; compile `verify_suppression_hash` 및 intake `_verify_source_suppressed`가 legacy `verify.bodyHash`를 비교, 보존 정리 |
| `suppressions`: `supersession`, `supersession_proof`, `source_extraction_result`, `capacity_answer`; `backfill_checkpoints` | `compile/supersession._record/_record_witness`, `record_after` 및 `_settle_one`의 `held_ratio/held_ownership/source_changed`, `pipeline/decisions.restore_supersession`, `compile/source_result.write` → `pipeline/source_results.write_source_result`, `compile/backfill_work` → `queues.put_backfill_checkpoint` 및 capacity 상태, intake의 frozen 작업 writer | `supersession.recorded/_pending/settle`, `wiki/intake/discovery_policy._settle_revision_guards`의 행 및 proof 읽기·정산, `source_result.admit_job/read`, `backfill_work.FrozenWork`, `selected_execution`, `pipeline/retention`의 pending·obsolete·capacity·terminal 정리 |
| `suppressions`: `provider_limit`, `paid_attempt`; `cooldowns`, `pipeline_fences` | `pipeline/decisions.note_provider_limit/track_paid_attempt/note_transport_failure`, compile/verify/dedup 엔진 경로 → `store.set_cooldown`, 원장 `set_fence` | `decisions.provider_attempt_allowed/work_availability`, compile/verify admission·`selected_execution`, `pipeline/retention`. fence는 cutover/가용성 요약의 인접 상태이며 새 이력 증거에 사용하지 않는다. |
| `suppressions`: `pruned_revision`, `prune_intent`, `permanent_deletion`; `pipeline_meta` retirement intent/receipt/aborted, retention cursor, cutover/reload/verify plan 마커 | `wiki/lifecycle/prune_unlink`, `wiki_prune`, `wiki_trash_apply` → `retention.record_permanent_deletions`, `pipeline/records`, `migrate.migrate_from_v1`, `review_reload`, `verify_queue.publish_plan`, `pipeline/store.meta_update_many` | `prune_unlink.recover_retirements/retirement_counts`, lifecycle/compile idle, `retention.collect_permanent_deletions/_settle_permanent_deletion`, `migrate.needs_v1_migration`, verify reload/plan 및 UI 요약. `wiki_source_retire`의 연령 삭제 분기가 `compatible_revisions`를 읽고 `prune_receipts`가 guard가 증명된 경우에만 legacy mirror를 쓴다. compile/discovery는 `pruned_revision`을 전체 revision으로 비교한다. |
| `dedup_pairs`: reviewed verdict, keeper 계획/게시, loser 보관 체크포인트; `suppressions(dedup)` | `wiki/dedup/wiki_dedup_scan`, `wiki_dedup_review` 및 `wiki_dedup_resolve` → `pipeline/decisions.enqueue_dedup_pair/update_dedup_pair_payload/set_dedup_pair_state`, `wiki_dedup_records` | `wiki_dedup_review._classify_merge_checkpoint`, `wiki_dedup_resolve._resume_merge_after_publish/remove_duplicate`, dedup status/CLI, `retention` |
| `refresh_events`와 `edit-inbox.jsonl[.consuming-*]` | hook의 `wiki/card/wiki_freshness.record_pending_refresh`, 흡수 → `pipeline/store.absorb_refresh_events`, `compile/refresh_settlement` 및 `store.settle_refresh/resolve_refresh` | `wiki_freshness.unresolved_pending_refreshes_strict`, `compile/wiki_compile_worker.recover_pending_refreshes`, verify publish gate, idle/backlog, summary |
| `audit_events`: `verify_log`, `dedup_deleted`, compile/retire/migration 등 | `pipeline/records.AuditLog` → `store.append_audit`, 게시 txn의 동시 audit writer | `review_reload.recover_audit_verdict/generation_audit`, `verdict_proof.verify_outcome_index`, `app/entry_commands` 조회, UI 및 `retention.prune_audit`. dedup의 body audit은 판정 증거로 승격하지 않는다. |
| 카드 원본과 frontmatter `status`, `sources`, `sourceRevisions`, `sourceSpans`, 검수·관리 블록·`verifiedBodyHash`·dedup labels | `compile/wiki_compile`의 first/revive/replace, `verify/wiki_verify_worker._publish_pass`, `pipeline/discard_exchange`, `lifecycle/wiki_source_retire.record_source_revisions`, `dedup/wiki_dedup_resolve._publish_keeper/transfer_labels`, Git checkout | `wiki/card/yaml_scalars`·`trust.verified_wiki_locations/card_sources_allowed`, verify, supersession scan, retire/prune/dedup, sync ingest와 recall 및 UI |
| `retired-wiki/` MD/메타, `.retire-*.tmp`, dedup 보관 MD·JSON | `lifecycle/wiki_source_retire._retire_one_deleted_card/_retire_owned_locked` → `prune_unlink.retire_detach_and_commit`, `dedup/wiki_dedup_records.record_recovery` 및 `wiki_dedup_resolve._archive_for_reviewed` | retire recovery/되돌림, archive count, trash writer `wiki_trash_apply`의 영구 삭제와 proof cleanup |
| 참조/HEAD/index, Git operation marker·worktree, 로컬 raw와 설정·binding | Git checkout/index/ref writer, 사용자 원문·설정, install/journal binding writer | `lifecycle/git_branch_safety.LineageJudge/DeletionProof`, `branch_tips.BranchTips`, `store/checkout/checkout_view.capture_view/capture_matches`, intake raw scan, sync, lifecycle·verify pre/post 검사, recall |
| U10 연령 정리의 `settings.json` 내 `compile.maxSourceChars` 명시 여부 | 사용자 설정 파일. `settings/config.expand_minimal_settings`는 `maxSourceChars` 없는 compile 블록을 만들고 `compile_config`가 일반 기본값을 채운다. | N의 `settings/config._find_project_config_unsafe`가 같은 파일 관측에서 정규화 전, 지원되는 설정의 명시값만 `find_project_config` 결과에 별도로 싣는다. `wiki_lifecycle.run`은 이 값 또는 미기재 상태를 `wiki_prune.run_step → prune → wiki_source_retire.delete_card → _unlink_owned → prune_unlink.compatible_revisions`로 전달한다. 가드는 미기재 시 12,000자를 쓰고, 검수 활성화는 정규화된 `compile_cfg`에서 읽는다. 현재 minimal 프로젝트는 항상 미기재이며, 지원하지 않는 설정 파일에서 명시값을 가져오지 않는다. |
| schema3 view `worktrees/source_fingerprints/card_attestations`, blob, `s_sources/s_attestation_sources/s_stage_jobs/s_stage_items/s_generations/s_heads/s_cards` 및 lexical/vector 파생 데이터 | `sync/product_sync_worker._publish_schema3_view/_publish_changed_view`, `view_ingest.classify_cards/ingest_members/manifest_sources` → `store/application/view_sync.put_source_fingerprints`, `store/view/view_rows._rows_prepare/_rows_publish` | `read_view_baseline`, `store/view/view_reader`, vector 탐색, `recall/selected_recall`, dry run, lifecycle의 coverage 조회, intake discovery·UI |
| 발견/원문 스냅샷 커서와 compile intent 파일, lifecycle 요청·census·coverage·유지 위치, runtime wake | `sync/view_ingest.prepare_raw_cursor`와 `product_sync_worker._after_sync`의 intake discovery, `verify/wiki_verify_worker._write_compile_intent`, `wiki/workspace/lifecycle_requests.request/claim/ack/release` 및 `lifecycle/wiki_source_retire`의 scan writer, compile/lifecycle → runtime wake enqueue | `sync/compile_intents.consume`, `wiki/intake`의 discovery와 tombstone, `lifecycle/census_progress.lifecycle_census`, compile idle 및 `product_sync_worker._has_open_wiki_work`, runtime dispatch·ACK. `*-wiki-held.json`은 `wiki_source_retire._log_held_change`의 표시 중복 방지다. |
| 1.x 원장 파일 및 숨김 교체 파일 | 1.x 출시 writer. N/T는 `migrate`로 가져온 뒤 정리한다. | `pipeline/migrate.migrate_from_v1` + `verify/review_queue.v1_reviews` + `verify/verdict_proof.v1_verdicts`. H15는 현재/T owner의 이관 결과를 입력으로 삼는다. |

| 1.1.18 추가 상태 | writer와 트랜잭션 | reader와 보존 |
|---|---|---|
| 이미지 전이 및 보정 증거, current `card_image`, 복구 작업·expected 증거 | compile owner의 준비 → 기존 `begin_publish_txn`; `finish_publish_txn`이 이미지와 완료 행을 함께 확정. 정상 branch 전환 및 inode 재고정은 증명된 live 이미지의 원장 CAS | publish 복구, history/reload에서의 분기·전이 조회, drift·ownership 가드. 동일 생애의 완료 증거가 retention에서 사라져 루프가 생기지 않게 하며, 회수는 해당 이미지와 남은 참조가 정산된 뒤 |
| H13–H21 검수 인계 영수증·보정 키, 강등 검수 job 및 coverage·조건부 재개/종결 | compile owner가 종결된 원 job·proof·미반환 진입 1건 이상·열린 claim/유효 판정/보정 키 부재 CAS로 이전 경로를 닫고 단일 진입 보정 job을 함께 활성화. writer 버전은 조건에 두지 않는다 | verify 예약·claim과 자동 등록은 같은 권한을 읽는다. supersession·drift·상태 조회도 해당 작업 증거를 읽으며 사용 중인 판정·예약은 prune에서 제외 |
| D13 소유 보류 재개 및 전이 영수증 | compile owner의 이미지 재고정 직후 전용 writer가 `supersession`·`supersession_proof`·`card_image`를 CAS해 대상만 `heldCards`에서 해제하고 두 행의 pending과 영수증을 함께 기록 | `pending_supersessions`/`_settle_one`이 삭제를 잇는다. intake는 추출 이벤트만 ACK하고 이전 proof 복구 CAS가 새 pending을 되돌리지 않는다. 영수증은 동일 대상·입력의 재전이를 막고 retention은 진행 중인 증거를 지운 상태로 정산하지 않는다. |
| D04/D15 원문 단위 복구 응답·대상별 처리 | compile owner의 현재 원문·작업·영수증 CAS로 유료 응답 및 모든 후보를 보존하고 기존 writer로 적격 결과를 게시 | compile replay, verify, supersession, drift 상태 조회. 대상 미반환 영수증과 형제 진행을 분리한다. |
| 기존 view의 부재 증거 및 trust 변경 | sync owner가 같은 `s_stage_jobs`와 `s_stage_items`에 봉인하고 head CAS로 게시 | `_rows_publish`의 재관측, 기존 head reader. 취소 stage는 기존 stage 수명 주기에 따라 제거 |
| upgrade 대상·배치 커서·완료 마커 | compile owner는 독점 fence 안에서 `pipeline_meta` 커서와 변환 행을 같은 트랜잭션에 기록 | owner 진입, 보존 정리의 마커/진행 fence, 읽기 경로의 변경된 판정 공개 게이트 |
| 구 job·retro plan의 입력 창, 실제 coverage·원문 proof(U01–U10) | upgrade 및 정상 compile/verify owner가 대기·진행 job 및 retro plan의 유효 창을 고정한다. `FrozenWork.prepare`는 checkpoint의 답과 입력 한도·잘림 여부를 같이 쓴다. 별도 timeout 조정을 채택하면 job/attempt에도 유효 timeout을 고정한다. | `consume_plan_entry` 및 verify 예약·비교·정산, compile replay의 `_publish_extracted → supersession.record_after`, intake/compile 억제와 prune guard. 구 영수증 키·기존 답의 coverage·사용 슬롯을 유지한다. |

## 시험 계획

`case_id`와 writer 조합을 각각 subtest로 돌린다. slash로 묶인 별도 경계도 개별 subtest다. 제품 진입점과 실제 원장 writer를 호출하고 provider 응답, 시계·dev 및 중단 지점에서만 관측을 제어한다. N 전용 중간 phase는 N이 쓴 뒤 중단한다.

| 칸 | 시험 이름 및 seed writer | runner |
|---|---|---|
| H01–H08, H13–H23 | `test_wiki_ledger_review_history[case_id,writer]`. 생성·교체·부활과 verify worker, dedup keeper 전이 및 비-schema3 lifecycle backfill, 실제 retention을 쓴다. H13은 T의 실제 provider 진입 지점에서 가짜 adapter의 진입 신호를 확인하고 verdict 커밋 전 worker를 중단한다. 예약 1, live 생애 1, verdict 0을 확인한 뒤 기존 job을 실제 재개해 비용을 대조한다. H19/H20/H21/P08의 진입 순서와 종결, H21의 T 증명 불가와 N 보정은 `test_review_correction_depends_on_closed_revision_evidence`가 T/N 실제 writer로 시험한다. P08 환경 대기는 `test_environment_wait_survives_reconciliation_with_and_without_first_review`가 T/N의 일반 검수와 첫 검수로 시험한다. 미반환과 환경 대기의 교차는 `test_environment_wait_defers_correction_after_unreturned_entry`로 시험한다. `test_p08_review_refund_does_not_spend_the_remaining_unreturned_slot`은 원 job의 재시도 슬롯과 별도 보정을 대조한다. H18은 보정의 단일 진입과 무과금 환급을 확인한다. H15 선행 입력은 1.x writer가 쓴다. H22/H23은 T 보존 정리 뒤 종결 판정의 유무에 따라 호출 0/1회와 다음 pass 0회를 단정한다. | `memvane/wiki/compile/tests/run-cells.test.mjs` |
| H09–H12, P10, B11 | `test_wiki_ledger_deleted_generations[case_id,writer]`, `test_wiki_ledger_retire_fence[B11,writer]`. dedup/원문 삭제/retirement/휴지통 writer와 실제 Git을 거친다. 보관본과 확정 영수증, 생애별 판정, 분리 직전/뒤 Git 경합을 시험한다. | `memvane/wiki/lifecycle/tests/run.test.mjs` |
| P01–P08, P13–P18 | `test_wiki_ledger_publish_and_verify_resume[case_id,writer]`, `test_wiki_ledger_upgrade_fence[case_id,writer]`. 누적 row 수, 이전 owner와 retention의 경합을 확인한다. publish·claim·paid attempt 경계마다 외부 프로세스에서 중단하고 새 owner로 연다. | wiki/compile의 신규 `run-resume.test.mjs`, `resumecells` tier |
| U01–U10 | `test_compile_max_source_chars_upgrade[case_id,writer]`. T의 카드·영수증·frozen checkpoint·예약/판정, `reserve_followup`·`publish_plan/consume_plan_entry`, `v1.0.24`의 1.x 검수 억제 writer와 T 이관, age prune의 intent/영수증 writer를 사용한다. U03은 stored coverage 유무, U04/U05는 업그레이드 직전·직후 예약/실행, U06은 cursor 재구축·재스캔과 검증된 뒷부분 수정, U07은 50,000/50,001 경계, U09는 가짜 provider·시계와 실제 attempt/cooldown, U10은 12,000 앞뒤와 explicit 값의 mirror/primary를 단정한다. 다음 pass의 호출 수를 별도로 잰다. | wiki/compile의 신규 `run-resume.test.mjs`, `resumecells` tier |
| P09 | `test_wiki_ledger_dedup_resume[P09,writer]`. reviewed merge workflow로 실제 checkpoint와 보관본을 생성한다. | `memvane/wiki/dedup/tests/run.test.mjs` |
| P11 | `test_wiki_ledger_promote_before_prune[P11,writer]`. verify terminal 및 audit writer 후 시계 주입으로 실제 retention을 실행하고 트랜잭션 내/커밋 뒤를 구별한다. | `memvane/wiki/pipeline/tests/run.test.mjs` |
| P12, S01–S14 | `test_wiki_ledger_supersession_recovery[case_id,writer]`. intake enqueue → worker의 실제 frozen/supersession/verify writer. `test_superseded_revision.py`, `tagged_frozen_upgrade.py`의 fixture를 사용한다. S01은 `record_after`와 `_settle_one` writer가 만든 두 보류 경로를 구분한다. scan 경합은 실제 Git 경로·errno·마감 관측으로 제어한다. | wiki/compile의 신규 `run-supersession.test.mjs`, `supersessioncells` tier |
| B01–B10 | `test_wiki_ledger_branch_view_publication[case_id,writer]`. 실제 worktree의 sync head와 lexical/vector/Selector 후보, recall 결과를 확인한다. N 전용 stage에서는 실제 Git ref/index 명령을 stage와 publish 사이에 맞춘다. | `memvane/sync/tests/run.test.mjs` |
| D01–D15 | `test_wiki_ledger_image_recovery[case_id,writer]`. 실제 compile/verify publish, dedup, retire writer 및 Git checkout을 사용한다. SHA·inode·blob·원문, 다음 pass drift·stale·추가 과금 수와 Git status를 함께 단정한다. branch rename·detach·삭제, 실제 dirty switch와 커밋 혼입, D13 전이 양쪽과 intake 정산, D15 대상 미반환 및 형제 게시를 각각 친다. | wiki/compile의 신규 `run-image.test.mjs`, `imagecells` tier |

wiki/compile 원장 상태 시험은 `run-cells`의 한 칸당 단정 방식을 따른다. 역사 칸은 기존 `cells` tier에 추가하고 중단·supersession·이미지 칸은 세 tier로 먼저 나눈다. 신규 runner를 구현할 때 tier를 CI 수집과 affected 분배에 등록한다. 베이스의 [기록 소요](../../tests/support/durations.json)와 아래 초기 계획 추정으로 runner 경계를 정한다. 하위 경계 수는 시험 작성 전 추정이며 두 writer 실행을 포함한다. 구현 후 실제 모듈별 소요를 기록하고 3.13 합계의 2배가 1,260초를 넘는 묶음은 다시 나눈다.

| runner 묶음 | 기준 3.13 기록 | 신규 예상 하위 케이스 수 × 초 | 합계 추정 / 3.9 추정 |
|---|---:|---:|---:|
| compile cells | 434.1초 | 39 × 5초 | 629.1초 / 1,258.2초 |
| compile resume | 0초 | 89 × 5초 | 445초 / 890초 |
| compile supersession | 0초 | 48 × 6초 | 288초 / 576초 |
| compile image | 0초 | 54 × 6초 | 324초 / 648초 |
| sync | 380.4초 | 38 × 6초 | 608.4초 / 1,216.8초 |
| lifecycle | 103.3초 | 34 × 6초 | 307.3초 / 614.6초 |
| pipeline | 256.3초 | 8 × 6초 | 304.3초 / 608.6초 |
| dedup | 29.5초 | 8 × 6초 | 77.5초 / 155초 |

태그는 기존 [`tests/release_tags.archived_tag`](../../memvane/wiki/compile/tests/release_tags.py#L15)를 재사용한다. archive tag의 commit과 별도 Python의 실제 import 위치를 단정한다. fixture HOME은 격리하고 T의 행·파일은 실제 제품 writer로 생성한다. SQL 합성은 사용하지 않는다. 시각 고정과 `st_dev` 변화는 각각 writer 시계와 관측 경계에서 제어한다. 시스템 3.9와 3.13에서 각 runner의 모듈을 guard로 돌린다.

## live 합격 관측

승인된 격리 smoke fixture에서만 실행한다. 실제 ledger/카드 운영 데이터를 읽지 않는다. 측정 키는 제품 로그의 checkout·branch·view generation과 작업의 source revision·publication origin·txn/job ID다. 원문 본문이나 인증 값을 진단에 싣지 않는다.

- 브랜치 사례는 RQA-WIKI-02 삭제 단계에 A/B를 추가한다. 원문이 없는 A의 새 head에서 대상 카드의 eligible, 검색 후보 및 주입은 각각 0이다. 커밋 전 디스크 부재는 B03에서 카드 보존과 후보 제외를 동시에 확인한다. B의 head·활성 카드·보관 수가 유지되고, B를 다시 열거나 A에 동일 revision을 복원하면 실제 주입을 확인한다. recall 최종 필터로만 사라진 결과는 후보 제외의 증거로 세지 않는다.
- 이력은 제품 생성·업데이트·dedup·삭제를 거쳐 보존 정리 전후의 UI 이유와 reload 카운트를 대조한다. 현재 writer만 사용한 경로에서 `legacy_history_unverified`는 0이다. T 입력으로 이어 쓴 유료 verdict와 archive 수는 재개 전후 동일하다.
- 강등은 `held_ratio` 및 `held_truncated`별 후보·강등·검수 개시·저장 verdict·재게시·삭제 영수증을 같은 origin과 revision으로 연결한다. 한 정상 보류 작업의 유료 검수는 1회 이하다. 판정을 낼 수 없는 종료는 사유와 `generated`를 확인한다. 공통 50,000자 도입만으로 새 추출 0인지, 새 한도 안에서 보류 검수는 1회이고 초과 카드는 검색 제외인지 계수한다. 강등 대상임을 증명한 카드에서 옛 revision을 인용한 `verified`가 0인지 확인한다. 나머지 카드는 사유별 개수를 보고한다.
- 50,000자 입력은 원문 본문 길이 구간(12,000자 이하와 50,000자 근처 포함)과 권위 원문 수, 추출·검수 단계, 엔진별로 성공과 timeout 시간 분포(p50/p95/p99), transport timeout·종료 미확정·cooldown·소진·보정 건수, 유료 진입/재시도 수를 기록한다. 이미 완료한 구 revision의 재추출 0과 정상 장문·한도 직전·미응답 재개 각각의 비용을 대조한다. 120초 변경 여부는 장문 지연과 추가 호출 관측으로 판단한다.
- 불일치 합격 fixture는 D02다. B의 최신 원문을 유지한 Git 전환이 카드만 옛 이미지로 돌릴 때 `drift` 1을 확인한다. 복구 허용 조건의 다음 pass에서 옛 revision 카드·미해결 drift·새 활성 보류·재호출은 각각 0이다. D09/D10에서 양쪽 원문과 검수 카드가 일치하면 반복 전환에도 drift·유료 호출·Git 변경이 0이다. D11에서 쓰기 선택별 unstaged·staged 수와 실제 전환 거절·커밋 혼입, D15에서 대상 미반환과 형제 게시를 기록한다. 강제 경합은 `uncertain`만 증가한다. 검수·추출 호출 수는 모델 경계의 attempted/succeeded와 원장 정산을 대조한다.
- PASS는 목표 head, durable 상태, 호출 수, 다음 동일 입력 pass를 모두 관측했을 때 기록한다. 증거가 관측 기대와 다르면 FAIL이다. 환경 또는 권한으로 fixture나 호출 경계 관측이 불가능하면 BLOCKED다.

독립 리뷰는 네 항목의 공통 판정, T 입력을 만드는 실제 writer, 경합 전후 증거 및 멱등화·비용을 이 표의 칸 단위로 확인한다. 네 사용자 결정과 ROADMAP의 강등 합격 기준을 적용한다.
