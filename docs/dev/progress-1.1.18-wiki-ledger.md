# 1.1.18 위키 원장 설계

범위는 브랜치별 검색 제외, 검수 이력 판정, 삭제 보류 카드의 강등과 재검수, 원장과 디스크의 불일치 감지다. 기준 코드는 `d3cc22fb`다. 상태 조합표는 독립 리뷰와 사용자 결정 뒤 확정한다.

## 현재 판정

| 항목 | 판정과 제품 진입점 |
|---|---|
| 브랜치에 원문이 남은 카드 | [`LineageJudge._judge`](../../memvane/wiki/lifecycle/git_branch_safety.py#L313)가 계보를 판단하고 [`retire_deleted_source`](../../memvane/wiki/lifecycle/wiki_source_retire.py#L360)가 묶음의 `held_branch` 및 파일 삭제를 정한다. [`recheck_retire_paths`](../../memvane/wiki/lifecycle/git_branch_safety.py#L216)는 파일 분리 앞뒤의 계보 재확인을 맡는다. sync의 [`classify_cards`](../../memvane/sync/view_ingest.py#L22)와 [`_source_verdict`](../../memvane/sync/view_ingest.py#L35)는 원문 부재를 근거로 별도 검색 제외를 게시하지 않는다. recall은 [`filter_current_sources`](../../memvane/recall/verified_rows.py#L530)에서 선택한 카드의 인용 원문을 대조한다. |
| 이전 이력 미확인 | 자동 회차의 [`_classify_payload`](../../memvane/wiki/pipeline/review_reload.py#L575), 조회의 [`match_verify_outcome`](../../memvane/wiki/verify/verdict_proof.py#L608) → [`classify_review_history`](../../memvane/wiki/pipeline/api.py#L81)가 [`is_legacy_history_unverified`](../../memvane/wiki/pipeline/review_reload.py#L317)를 호출한다. 둘 다 [`current_publish_generation`](../../memvane/wiki/pipeline/review_reload.py#L349)이 인정한 정확한 첫 게시 이미지는 `current_history_missing` 경로에서 다룬다. `publish:` 계보가 있어도 마지막 실게시 세대의 원본 카드 SHA와 현재 카드 SHA가 어긋나면 이 보호를 받지 않는다. dedup keeper, verify pass 및 비-schema3 lifecycle revision backfill writer는 교체 게시에 generation 인자를 넘기지 않는다. live 카드 상태와 남은 판정 증거에 따라 H08·H16·H17에서 UI와 자동 재적재의 도달 범위를 확인한다. |
| 삭제 보류 강등 | [`record_after`](../../memvane/wiki/compile/supersession.py#L388)가 추출 결과와 이전 인용 카드를 대조하고, [`recorded`](../../memvane/wiki/compile/supersession.py#L273)는 원문 revision의 기존 시도 증거를 확인한다. [`_pending`](../../memvane/wiki/compile/supersession.py#L450) 및 [`_settle_one`](../../memvane/wiki/compile/supersession.py#L486)의 삭제 재개는 `pending` 작업을 대상으로 한다. `_settle_one`도 다시 쓴 카드가 검수된 뒤 `held_ratio`, 소유 불일치는 `held_ownership`, 원문 이동은 `source_changed`를 기록한다. `held_ratio`와 `held_truncated`는 이전 이미지와 인용을 유지한다. |
| 원장과 디스크 불일치 | [`remember_card_image`](../../memvane/wiki/pipeline/decisions.py#L112)는 확정 게시 때 전체 카드 SHA와 inode를 기록한다. [`card_image_matches`](../../memvane/wiki/pipeline/records.py#L84)는 일부 변경·삭제의 소유권 가드다. [`admit_job`](../../memvane/wiki/compile/source_result.py#L197)과 [`selected_compiled_revision_card`](../../memvane/wiki/compile/wiki_compile_worker.py#L287)는 원문 쪽의 추출 또는 게시 증거를 처리한다. 최신 `card_image`와 디스크를 회차별로 대조해 복구 작업을 여는 진입점은 이 경로에 없다. |

## 공통 판정과 구현 순서

- 카드 논리 키는 프로젝트 기준 상대 경로다. 생성 생애는 실제 첫 게시의 origin과 generation ID, 이미지 전이는 게시 txn ID, 검수는 생애와 전체 입력 카드 SHA 및 정렬한 `(collection, path, sha256, size)` 인용 집합으로 묶는다. Git 관측은 binding, checkout, branch, 기준 게시 head와 함께 묶는다. 같은 초·같은 바이트의 다른 생애는 구분한다. 동일 바이트 no-op과 같은 작업 재개는 새 생애를 만들지 않는다.
- owner는 열린 publish·discard·retirement·dedup 단계를 먼저 복구한다. 원장 스냅샷, 안전한 fd 읽기, Git·원문 관측에서 완료·재개·신규 작업·종결을 판정하고, 부수 효과 직전 lock 아래에서 디스크 증거와 원장의 CAS를 재확인한다. 경로 정규화가 별개 대상을 합치면 해당 관측을 종결한다. 다른 증거로 바뀌면 옛 작업을 정산하고 이미 지불한 결과는 그 입력에 묶어 둔다. UI는 같은 판정 결과를 읽는다.
- 플러그인 설치는 위키 유료 호출 승인이다. 카드당 누적 상한은 없다. 작업의 단계·생애·입력 증거로 재진입을 가르고, 같은 phase의 완료나 과금 미상 영수증을 보존해 자동 반복을 막는다. 중단 때 확정 결과는 재사용하고, 무과금 증명이 있으면 기존 단계를 이어 쓴다. H13의 과금 미상 보정은 이전 호출과 구별되는 멱등 단계다.
- 보류 상태에는 다음 작업·전진 커서·조건 변경 중 하나가 필요하다. 무진전 마감이나 일시 오류는 새 예산으로 한 번 재관측하고 또 같은 증거라면 사유를 남겨 종결한다. 정상 quota 대기는 기존 due 조건을 쓰며 동일 due에서 작업을 증식시키지 않는다.
- 업그레이드 진입은 이전 owner/자식의 종료 및 독점 writer fence를 확인한다. 살아 있으면 그 owner epoch에 `upgrade_owner_active`로 판정하고 변환·보존 정리·신규 큐잉은 0건이다. 기존 owner 종료 신호나 lease 재검증으로 epoch가 바뀌면 진입을 다시 판정한다. 열린 intent를 복구한 뒤 각 배치의 변환 결과와 진행 커서를 같은 DB 트랜잭션으로 커밋한다. 완료 마커는 마지막 배치와 함께 커밋하고 시작 시 다시 읽는다. 마커 전까지 변환 reader는 변환된 증거를 사용하지 않으며 retention은 해당 범위를 건너뛴다. 1.1.17 결과·큐·intent를 이관하는 이유는 데이터 유실과 재과금 방지다. 같은 설치에서의 혼용은 지원 범위 밖이다.
- 커밋 1은 이력 판정, 생애·이미지 전이, 이미지 재고정 계약, 보존 이관, T 업그레이드·중단 회귀다. 커밋 2는 브랜치 후보 제외와 기존 view 게시 경합이다. 커밋 3은 삭제 보류 강등·전용 검수·삭제 정산이다. 커밋 4는 불일치 감지·복구다. 강등 삭제와 불일치 복구는 커밋 1의 재고정 및 CAS를 함께 쓴다.

### 브랜치 view의 검색 제외

**확정.** [ROADMAP](../ROADMAP.md#다른-브랜치에-원문이-남은-카드의-삭제)은 증명된 현재 브랜치 view에서만 후보 적격성을 해제한다. 활성 카드와 다른 view는 유지한다. 원문이 정확한 revision으로 돌아오면 같은 카드 바이트도 후보로 복귀한다. 선택 후 현재성 검사는 그대로 적용한다.

현재 checkout·branch의 완전한 raw 관측, disk 부재, HEAD/index 미추적, 다른 로컬 ref의 원문 보유, 저장소·worktree 정체를 함께 확인한다. 인용 하나의 부재를 완전히 증명하면 그 카드의 후보 적격성을 해제할 수 있다. 검증 불능 인용만으로는 제외를 쓰지 않는다. `source_tracked_in_head`·`card_commit_unknown`은 다른 ref 보유 증명으로 승격하지 않는다. 파일 삭제는 [`DeletionProof.prove`](../../memvane/wiki/lifecycle/git_branch_safety.py#L675)의 별도 판정에 따른다.

별도 제외 저장소는 provenance 독립 조회가 가능하지만 writer·reader·보존 정리와 head 간 일관성 경계가 하나 더 생긴다. 기존 [`_source_verdict`와 `_reclassified`](../../memvane/sync/view_ingest.py#L35)를 확장한다. 관련 ref나 HEAD/index 증거가 달라지면 같은 raw snapshot이라도 종전 재분류를 그대로 쓰지 않는다. 같은 SHA의 carry 항목과 cold/changed 카드 적재 모두 증명된 부재를 `False`로 받아 `trust_digest`가 없는 기존 stage item을 쓴다. 순위에 쓰는 어휘·벡터와 Selector 모두 같은 적격성을 사용한다. 부재 증거는 기존 stage job의 capture/scan 증거에 묶고 새 저장소를 두지 않는다.

ref 이름·OID와 활성 worktree, symbolic HEAD 및 OID, 경로별 index stage와 Git 작업 표지, canonical raw root·binding·policy, source 부재 및 카드 SHA를 stage 전과 head 전환 직전에 재확인한다. 기존 [`_rows_publish`](../../memvane/store/view/view_rows.py#L634)의 checkout·카드·head CAS가 달라지면 기존 stage를 폐기하고 재관측한다. 외부 Git은 제품 lock을 공유하지 않는다. 게시 증명 시점 이후의 이동은 다음 checkout 관측과 기존 recall 현재성 검사에서 처리한다.

### 이전 이력 미확인

실제 생성과 기계 게시 전이를 같은 생애에 묶는다. dedup keeper·verify pass·lifecycle 원문 revision backfill 게시도 전이 역할과 새 이미지 증거를 확정한다. 동일 검수 입력의 terminal 결과 또는 그 결과가 쓴 출력에 대한 명시적 연결이 있을 때 결론을 이전한다. 증거 변화는 별도 판정 대상으로 둔다. retention은 판정 이관을 원본 job 정리와 같은 트랜잭션에 넣는다. 현재 계보 증거의 공백은 `current_history_missing`이고, `legacy_history_unverified`는 1.x 이관 입력을 가리킨다.

H13의 과금 미상 입력은 T 소스에서 도달한다. 첫 게시 후 [`_invoke_review_plan`](../../memvane/wiki/verify/wiki_verify_worker.py#L625)이 `paid_attempt` 예약을 커밋한 뒤 [`call_paid`](../../memvane/wiki/engines/execution.py#L434)가 외부 호출에 들어간다. 호출 관측 직후 프로세스를 중단하면 [`_obtain_verdict`](../../memvane/wiki/verify/wiki_verify_worker.py#L1171)의 `_verdict` 쓰기 전 상태가 남는다. 이때 첫 게시 계보, 원래 verify job, 예약은 존재하고 판정과 과금 결과는 없다. [`recover_dead_claims`](../../memvane/wiki/pipeline/queues.py#L239)의 큐 반환보다 앞에서 판정할 수 있으며 dedup은 필요하지 않다. H13은 실제 writer의 한 중단 경계로 정적 도달을 확정한다. 발생 빈도는 계측 전 미상이다.

**사용자 결정 필요.** 직전 writer의 과금 미상 검수 처리.

- **추천 · 보정 검수 자동 실행.** `generated` → pass면 `verified`·fresh recall 후보, 그 외 일반 검수 상태와 비노출. 이전 job을 재송신하지 않고 같은 생애·입력 증거에 연결된 새 보정 작업으로 추가 유료 검수 1회. 대상이 여러 장이면 적격 건수만큼 실행한다.
- **사유와 함께 정산.** `generated`·recall 비노출, 새 원문 또는 명시적 재검수에서 새 작업을 연다. 추가 유료 0회.

보정 작업 생성과 이전 claim 종결·보정 키 기록을 한 트랜잭션으로 확정한다. 키는 생애·SHA·인용 revision 및 H13 보정 목적이다. 과금 미상 보정 호출도 다시 중단되면 같은 키는 `review_recovery_interrupted`로 종결한다. 결과를 기록했으면 게시만 재개한다. 확정 무과금에 한해 같은 작업에서 다시 진입한다.

### 삭제 보류 카드의 강등과 재검수

이 항목의 합격 모수는 ROADMAP 현재 동작에 명시된 `held_ratio`·`held_truncated` 중 완전한 대상 목록과 안전한 기계 이미지가 증명된 카드다. 이 모수에서 옛 revision의 `verified` 0장을 검사한다. `incomplete`·`held_no_rewrite`·`held_review_failed`·`held_ownership`, 두 대상 사유에서도 미증명인 카드는 각각 집계하고 합격 모수에 섞지 않는다. 직접 관측한 unreturned 교집합을 쓰며 절단된 anchors로 집합을 완성하지 않는다. `held_ownership`의 이미지 재고정 성공은 원래 삭제 정산 경로를 한 번 재개한다(D13).

강등 intent와 전용 검수 행을 묶어 `generated` 게시와 검수 활성화를 재개 가능하게 한다. 최신 인용·provenance와 실제 검수 입력의 coverage를 기록한다. 전체 입력의 pass는 최신 인용으로 `verified`, 전체 입력의 확정 fail은 원본을 `retired-wiki/`에 보관하고 활성 카드를 삭제한다. 경합은 저장된 판정을 옛 입력에 묶고, inconclusive/invalid는 generated 사유로 정산한다. 전용 행은 일반 첫 부정 재검수·재생성으로 넘기지 않는다. 삭제는 [`retire_card`](../../memvane/wiki/lifecycle/wiki_source_retire.py#L558)와 [`retire_detach_and_commit`](../../memvane/wiki/lifecycle/prune_unlink.py#L445)의 소유·파일 CAS·보관 계약을 이용한다.

같은 설정에서 추출과 검수는 같은 `compile.maxSourceChars`를 읽는다([추출](../../memvane/wiki/compile/wiki_compile_worker.py#L993), [검수](../../memvane/wiki/verify/wiki_verify_worker.py#L670)). 따라서 기본값 12,000에서 잘린 원문은 같은 설정의 검수에서도 잘린다. 기본안에서 강등 대상으로 증명된 `held_truncated` 카드 전부는 검수 없이 generated가 되고 recall에서 빠진다. 전용 강등은 `recallVerifiedOnly` 설정과 무관하게 후보 적격성을 해제하므로 기존 verified attestation을 다시 붙이지 않는다.

**사용자 결정 필요.** 절단된 원문의 검수 입력.

- **추천 · 기존 설정 적용.** 같은 설정에서는 해당 카드 전부 `generated`·recall 비노출·유료 0회. 설정 상향 뒤 전체 원문이 들어오면 카드별 유료 검수 1회, pass는 `verified`·fresh 후보 복귀, fail은 보관 삭제·비노출.
- **더 큰 단일 검수 입력.** 검수 전용 한도에서 모든 원문과 프롬프트가 provider 예산에 드는 카드만 유료 검수 1회. pass는 `verified`·fresh 후보, fail은 보관 삭제·비노출, 입력이 여전히 초과하면 `generated`·비노출·유료 0회.
- **`sourceSpans` 구간 검수.** 전체 원문 SHA와 현재 절대 위치를 확인하고 모든 주장에 대응하는 인용 구간이 필요한 문맥과 함께 예산에 들면 유료 검수 1회. 모든 주장과 인용이 확인되는 pass만 `verified`·fresh 후보, fail/모호/누락은 `generated`·비노출. 구간 증명 불가면 유료 0회.

### 원장과 디스크 카드의 불일치

main owner는 intent 복구 후 source receipt skip보다 먼저 관측한다. 현재 branch의 live 바이트와 정확한 raw 인용 revision을 함께 검증한다. 현재 proof로 설명되는 바이트는 원장 마지막 경로 이미지와 달라도 drift 0이다. 현재 proof에는 맞지 않으나 inode·파일 경로·raw 관측이 완전하고 관리 대상 세대가 증명되면 drift 1이다. 경합·마감·소유 불명은 `uncertain`으로 따로 집계한다. A↔B 전환에서 다른 branch의 blob을 복원 입력으로 쓰지 않는다.

같은 경로의 증명된 이미지 전이를 `(binding, branch, origin, image SHA, 인용 revision digest)`로 유지한다. checkout 직후 카드 바이트와 원문이 branch의 정확한 완료 증거에 부합하면 파일은 그대로 두고 현재 `card_image`가 참조하는 이미지를 맞춘다. 반복 전환은 각 증거를 재사용한다. A/B가 각각 증명되면 유료 0회로 전환 횟수와 무관하다. 증거 공백에서 허용된 보정 단계는 서로 다른 바이트·원문 proof당 한 번 열리고, 같은 binding의 동일 증거를 이미 정산했다면 branch 이름·전환 횟수만으로 다시 열리지 않는다. 이전 단계·verdict 이후 실제 새 생애나 원문은 새 작업이다. 참고로 branch별 증명은 독립적이고, 같은 물리 카드에 대한 유료 보정은 그 근거를 공유할 수 있을 때 영수증을 재사용한다.

**이미지 재고정.** [`remember_card_image`](../../memvane/wiki/pipeline/decisions.py#L112)는 현재 기존 `card_image`가 교체 expected와 다르면 기존 행을 유지한다. 새 복구 작업은 작업 ID·검증된 생애·branch·관측 raw 증거, 이전 원장 SHA·inode, 라이브의 expected 전체 SHA·inode와 새 이미지 SHA를 `publish_txns`에 넣는다. publish lock 아래 fd와 경로를 검증하고 교체 뒤 밀려난 파일도 그 expected 값인지 확인한다. 먼저 generated를 게시하는 복구는 그 단계의 이미지와 중간 상태를 함께 확정해 검수 의도가 열려 있는 동안 새 drift 작업을 차단한다. 살아 있는 새 이미지의 SHA·inode 및 원장 CAS가 모두 맞으면 [`finish_publish_txn`](../../memvane/wiki/pipeline/store.py#L626) 트랜잭션에서 `card_image`, 전이 증거, 해당 단계 정산을 함께 확정한다. 중단 복구는 같은 txn과 동일 expected를 사용한다. 경합으로 증명이 깨지면 롤백하거나 `drift_unproved`로 정산하며 미확정 출력을 다음 유료 작업의 seed로 삼지 않는다. 증명된 no-op은 temp inode 대신 이미 live인 inode를 기록한다.

같은 전체 SHA에 inode만 바뀐 canonical 정규 파일은 최신 생애와 branch proof 및 `unowned_card` 부재, 안정적인 fd·원장 CAS 조건으로 파일 쓰기 없이 inode를 다시 묶는다. 재부팅 사이 dev 차이는 영속 대조에서 배제하고 동일 실행 fd·경로 전후 대조에는 현재 dev를 쓴다. 같은 경로의 ownership 복구 뒤 원문 삭제와 supersession 정산이 각각 진행된다(D12–D13). 최소 증거가 없으면 활성 작업을 닫은 `drift_unproved`다. 새 source revision, checkout/branch proof, 소유 증거 확보 또는 명시적 재생성 작업에서만 다시 판정한다.

정확한 현재 출력을 확보하면 CAS 복원에 유료 0회, 정확한 후보가 있으면 검수 1회, 후보가 없고 현재 raw가 유효하면 버전·대상에 묶어 재추출하는 선택지를 둔다. Git이 보정 전의 추적 바이트를 다시 꺼내면 이미 보정한 출력을 검증·복원한다. 이 경우 파일 쓰기 선택에 따라 Git 차이가 생길 수 있어 호출 수와 별개로 집계한다. 기존 성공 영수증은 유지한다. 복구 완료 뒤 이미지와 영수증을 대조해 동일 입력 drift·과금 0을 확인한다. 파일 부재, 확정 retire·dedup 삭제는 관측만 정산한다. 원문이 실제로 바뀌거나 수동 재컴파일이 시작되면 새 작업이다.

**사용자 결정 필요.** 증명된 불일치의 유료 재추출 범위.

- **추천 · 대상 한정 자동 복구.** 복원·재검수 후보가 없는 카드는 재추출 및 검수로 `generated`→pass 시 현재 인용의 `verified`·fresh 후보가 된다. 정상 경로는 추출 1회·검수 1회. 같은 작업 영수증 이후 추가 호출 0회.
- **후보 복원·검수까지만 자동.** 복원할 이미지나 검수 후보가 없으면 디스크 상태 유지·stale 후보 제외·유료 0회. 명시적 재컴파일을 시작하면 그 작업은 추출 1회·검수 1회로 같은 복구 결과를 낼 수 있다.

**사용자 결정 필요.** Git 추적 카드의 복구가 worktree 차이를 만드는 경우.

- **추천 · 현재 branch 증거가 있는 CAS 쓰기 허용.** 정확한 이미지 복원은 `verified`·fresh 후보·유료 0회, 재검수/재추출 게시의 상태와 비용은 위 선택을 따른다. HEAD와 결과가 다르면 대상 파일만 unstaged 1개, staged 변경 0개다.
- **dirty write 없이 후보 제외 유지.** 추적 카드 바이트와 index 유지·stale 후보 제외·유료 0회. 체크아웃이나 사용자가 카드와 원문을 다시 맞추면 정확한 proof를 확인해 후보에 복귀한다.

## 상태 조합표

`N`은 구현 후 1.1.18 writer, `T`는 출시 태그 `v1.1.17^{commit}=037b2200` writer다. 작업 기준 코드는 태그와 `memvane/`이 같다. `N/T`는 양쪽에 있는 seed writer를 각각 실행하고 판정은 N에서 한다. `T→N`은 T가 남긴 실제 입력을 N이 읽어 1.1.18 전용 단계를 시작한다. N 전용 중단점은 N만 쓴다. T 프로세스는 P16의 활성 owner 관측에서만 열려 있고, N의 변환 진입 전에는 종료한다. 현행 판정의 별도 재현에는 기준 SHA writer를 쓴다.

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
| H13 | T→N · T 첫 검수의 예약 커밋 및 provider 진입 관측 → `_verdict` 전에 중단. 생애·기존 job과 과금 미상 예약 존재 | 추천은 기존 job 종결과 보정 키 1개 생성 → 검수 pass면 verified·fresh 후보. 대안은 generated·비노출 종결. 양쪽 legacy 0, 동일 pass 신규 보정 0 | 추천 0/1/0 · 대안 0/0/0 |
| H14 | N/T · verify job의 근거 없는 stale/missing 종료 후 같은 generation proof 복원 | 무과금 증거를 바탕으로 새 검수 생성, 같은 입력에서 행 1 | 0/1/0 |
| H15 | T · 태그 owner가 실제 1.x 이관을 실행한 상태, provenance 미증명 | 이관 이력 미확인으로 정산. current-history 수에 포함하지 않음 | 0/0/0 |
| H16 | N/T · 실제 verify pass stamp → terminal verify job·audit의 보존 정리 전/후. verified 출력 SHA≠최초 생성 SHA | UI는 정확한 연결 증거 회수 또는 `current_history_missing` 표시. 이미 verified라 자동 generated reload 등록 0, legacy 0, 기존 상태 유지 | 0/0/0 |
| H17 | N/T · sourceRevisions 없는 기계 카드의 비-schema3 lifecycle backfill 게시 및 reload, schema3 거절 각각 | 비-schema3는 전이 연결, generated이고 실제 새 검수 입력이 준비된 경우에만 검수 1. 기존 exact 결과는 재사용. schema3는 게시·새 행 0 | 새 검수 0/1/0 · 기존 결과/거절 0/0/0 |
| H18 | N · H13 보정 job 생성 직후 / 보정 호출 진입 직후 / 보정 판정 커밋 뒤 중단 각각 | 기존 보정 키 1개로 claim 재개 / `review_recovery_interrupted` 생성 및 비노출 정산 / 게시만 재개. 두 번째 보정 키 0 | 호출 전 0/1/0 · 호출/판정 뒤 0/0/0 |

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
| P08 | N/T · 모델 요청 직전 무과금 증명/전송 후 결과 커밋 전(추출과 검수 각 실행) | 무과금이면 기존 작업 재개. 전송 후 미확정이면 기존 호출을 종결. T의 qualifying 첫 검수 보정은 별도 H13 | 추출 1/0/0 또는 검수 0/1/0 · 기존 미확정 재호출 0/0/0 |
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

### Git·게시·경로 경합

| 칸 | writer · 관측 | 기대 결과 | 유료 |
|---|---|---|---|
| B01 | N/T · A에서 증명된 부재, B의 tip 원문 보유, 각 view 기게시 | A만 기존 stage에 trust 해제 게시. B head와 corpus, 활성 카드 불변 | 0/0/0 |
| B02 | N/T · B checkout이나 A에 정확한 revision 복원 | 대상 view 후보 자격 복원. 기존 카드에 대한 검수 생성 0 | 0/0/0 |
| B03 | N/T · 디스크에서만 지움, HEAD/인덱스 추적 지속 또는 마지막 카드 commit 미확인(각 실행) | 관측 정산. 새 제외 delta·파일 삭제 0. 반환 단계는 인용 부재 제외 | 0/0/0 |
| B04 | N/T · 다중 인용, 한 원문만 B에 남고 A는 증명된 부재 | A에서 카드 한 장 제외, 다른 인용이나 다른 view 파일 수정 0 | 0/0/0 |
| B05 | N · stage → publish 직전에 다른 ref 이동/삭제·동일 OID의 ref 교체(각 실행) | 이전 stage 보류·폐기 → 새 ref 집합으로 다시 판정. 확인된 부재만 새 head에 반영 | 0/0/0 |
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
| S03 | N/T · `held_truncated`, 추출과 검수의 동일 `maxSourceChars`, 안정적인 강등 모수 | 모수 전원 generated·recall 비노출로 정산. 검수·삭제 0, 옛 verified 0 | 0/0/0 |
| S04 | N/T · `incomplete`/불완전 keep 또는 `held_no_rewrite`/`held_review_failed`/미증명 소유 각각 | 합격 모수 밖 사유별 집계, 기존 이미지와 상태 유지, stale 최종 반환 0, 강등·삭제 0 | 0/0/0 |
| S05 | N · 강등 intent+행 커밋 → 교체 직전, 교체 → verify claim 가능 전 각각 | 생성 중간 상태를 검색에서 제외, 검수 행 하나를 활성화해 재개 | 0/1/0 |
| S06 | N · 검수 시작/결과 저장 뒤 원문·카드·binding 변경(각 실행) | 옛 입력 verdict 게시/삭제 0. 해당 작업 종결 → 새 입력만 독립 판단 | 시작 전 0/0/0 · 결과 도착까지 0/1/0 |
| S07 | N · fail 저장 → retire intent/보관 → active 분리 → 영수증 확정 사이 각각 | P10 경계 규칙 재사용, 동일 fail로 삭제 재개 | 0/0/0 |
| S08 | N · inconclusive/invalid·quota 미도래·검수 비활성(각 실행) | verdict 수신은 generated 사유로 정산. quota는 기존 due까지 새 행 0. 비활성은 설정 변경 대기 | 수신 0/1/0 · 미도래/비활성 0/0/0 |
| S09 | T→N · T 보류·정상 큐 seed, N의 보류 증거 전환 중단, 같은 원문에 정상 검수/dedup 작업이 먼저 있음 | 대상 변경 전 기존 작업을 재개·정산하고 다시 대조. 일치할 때만 새 강등 작업 1 | 동일 기저 작업 외 강등 검수 0/1/0 또는 대상 변경 0/0/0 |
| S10 | N/T · S03 이후 설정 상향 또는 승인된 검수 전용 단일 입력 상향 각각, 전체 원문과 프롬프트가 한도 이내/밖 | 이내는 pass 시 verified·fresh 후보, fail 시 보관 삭제. 초과는 generated 유지·비노출 | 이내 0/1/0 · 초과 0/0/0 |
| S11 | N · 구간 검수 선택, 현재 전체 SHA와 모든 주장 인용·절대 위치의 증명 유/무 | 증명 완료 및 pass는 verified·fresh 후보. 확정 부정 포함 나머지는 generated·비노출, 부분 증거로 삭제 0 | 증명 0/1/0 · 증거 불가 0/0/0 |
| S12 | N/T · supersession scan 중 마감, 기존 `_scan_timed_out`의 retry/더 긴 예산도 각각 | 쓰기·강등 없이 커서 새 관측. 동일 무진전 반복이면 `supersession_scan_unproved`로 정산, 작업 증식 0 | 0/0/0 |
| S13 | N/T · 후보 또는 source의 대소문자·Unicode·hardlink·symlink 별칭, 증명 가능/모호 각각 | canonical 동일 대상은 한 번만 S01/S03으로 넘김. 모호한 경로는 `supersession_scan_unproved`, 동명이인 쓰기·삭제 0 | 판정 pass 0/0/0 |
| S14 | N/T · supersession scan의 EACCES/EIO/노드 변화, 재관측 회복 유/무 | 오류로 누락된 목록에서 강등하지 않음. 안정되면 이어 판정, 반복 오류는 `supersession_scan_unproved`, 변경 0 | 경합 pass 0/0/0 |
| D01 | N/T · 최신 생애·브랜치 증거의 이미지 SHA 일치, inode/dev 둘 다/각각 변함 | 내용 drift 0. inode를 현재 정규 파일로 원장 CAS 재고정. dev만 바뀌면 갱신 불필요. D12/D13의 삭제 경로가 재개 가능 | 0/0/0 |
| D02 | N/T · Git 전환 뒤 원문은 현재 B, 카드만 옛 revision. B 원문과 일치하는 완료 이미지가 있고 파일 쓰기 허용 | drift 1 → B 결과 CAS 복원, card_image 재고정·최신 인용, 다음 pass drift·stale 각각 0 | 0/0/0 |
| D03 | N/T · 현재 생애로 설명되지 않는 이미지, 증명된 후보·검수 입력은 완전, 완료 출력 없음 | drift 1 → generated → 유효 pass의 verified+image 재고정+영수증 한 번. 다음 pass drift·stale·추가 호출 0 | 0/1/0 |
| D04 | N/T · drift와 정상 추출 영수증, 복원·검수 후보 없음 | 자동 허용 시 추출·검수 결과와 image를 정산해 다음 pass drift·stale 0. 승인 진입 방식을 고르면 stale 후보 제외·파일 유지, 같은 입력 대기행 0 | 자동 1/1/0 · 승인 전 0/0/0 |
| D05 | N/T · 보관·dedup 삭제·사용자 unlink로 live 경로 부재(각 실행) | 부재 사유 정산, 동일 revision 자동 재생성 0 | 0/0/0 |
| D06 | N/T · 비교 도중 ref/HEAD/index 변경·alias·마감·접근 오류(각 실행) | uncertain으로만 계수, 쓰기 0 → 안정되면 해당 D칸으로 재개 또는 동일 실패 종결 | 경합 pass 0/0/0 |
| D07 | N · 복구 작업 commit → 큐 반영, 파일 교체 → 이미지·작업 완료 트랜잭션 전, view head → wake ACK 전 각각 | 동일 작업 재개, 게시·image·영수증 확정 1, 정산 뒤 drift 0. 커밋 전 재개 시 P18의 동일 CAS | 결과 저장 이후 0/0/0 |
| D08 | T→N · `card_image` 부재/잘못된 생애/명시적 `unowned_card`, 원문 최신 각각 | `drift_unproved` 종결 1, 활성 작업·자동 복원·삭제 0. 새 source revision·checkout/소유 proof·명시적 재생성에서 다시 판정 | 0/0/0 |
| D09 | N/T · 기존 원장 마지막은 A, 동일 checkout에서 검수 증거가 있는 B의 카드와 일치하는 B 원문으로 전환 | B 이미지로 원장만 재고정. drift 0·fresh recall 후보·Git 변경 0, A 증거 유지 | 0/0/0 |
| D10 | N/T · A↔B를 여러 번 전환, 두 proof 확정 / 한 proof는 D14에서 보정(각 실행) | 두 증명된 쌍은 전환마다 생애·파일 변경·drift 각각 0. B 보정 정책은 이후 증거·저장 출력을 재사용하며 B가 옛 바이트로 다시 전환되면 0원 CAS 복원의 Git 차이를 별도 기록 | 둘 다 확정 0/0/0 · B 보정까지 총 0/1/0 |
| D11 | N · clean checkout의 추적 카드에 B만 오래됐다는 증명, CAS 자동 허용 / clean 우선 선택 각각 | 허용은 최신 B 이미지 복원·fresh 후보·unstaged 1 staged 0. 유지 선택은 파일 불변·stale 후보 제외·Git 변경 0 | 0/0/0 |
| D12 | N/T · D01에서 재고정 후 원문 삭제, lineage와 ownership 증명 | 원문·카드 삭제 정산, 확정 보관본 1, 활성 카드 0 | 0/0/0 |
| D13 | T→N · `_settle_one`의 `held_ownership/card_image_unproved`를 실제 inode 교체로 만들고 D01 재고정 | 정확한 기존 삭제 대상만 이전 정산 재개. 확정 보관본 1, 활성 카드 0. 새 선행 검수 0 | 0/0/0 |
| D14 | N/T · HEAD/index/disk의 B 카드·원문 인용이 일치하고 생애는 증명되나 정확한 검수 결과가 없음 | 해당 proof의 보정 1개로 pass 게시·image 재고정, 재전환 후 추가 호출 0. Git 쓰기 금지 선택은 파일 유지·proof 미확정 후보 제외 | 쓰기 허용 0/1/0 · 금지 0/0/0 |

## 영속 writer와 reader

CodeGraphContext는 main 체크아웃의 정확한 로컬 경로를 `repo_path`로 지정해 조회한다. 기준 색인 `b39a5d09`의 `memvane/`은 대상 HEAD와 같다. `find_callers`로 `remember_card_image` ← `finish_publish_txn` ← `publish._apply/_recover_one`, `classify_review_history` ← `match_verify_outcome` ← UI/lifecycle/sync, `record_after` ← `_publish_extracted`, `retire_deleted_source` ← compile/lifecycle, `classify_cards` ← sync 연결을 확인한다. 그래프가 다른 worktree를 함께 반환하는 결과는 main 파일로 거른다. 호출 제한, 동적 alias/mixin 및 SQL·파일 경로는 `rg`와 소스·태그 대조로 보완한다. 예를 들어 그래프에서 `reconcile_reviews` 호출이 비지만 `pipeline.api.reload_reviews`가 구현을 별칭 import해 호출한다.

아래 경로는 달리 적지 않으면 `memvane/` 기준이다. T는 아래 실제 writer와 동일한 코드 경로를 쓴다. SQLite 스키마는 [`wiki/pipeline/schema.py`](../../memvane/wiki/pipeline/schema.py)에 고정된다.

| 영속 데이터 | 현행/T writer | 제품 reader 및 정리 |
|---|---|---|
| `compile_jobs` 및 claim, source revision, job ID·token | `wiki/intake`의 `api.append_source_jobs`, 수동 `wiki/verify/manual_requeue.enqueue_manual_recompile`, `pipeline/store.append_compile_unless_open`, `pipeline/queues`의 `_insert_job/claim_jobs/finish_claim/recover_dead_claims` | `wiki_compile_worker`의 `claim_queue/_main_locked/_dedup_source_batch`, `selected_execution`, `retention.prune_terminal`, `pipeline.summary` |
| `verify_jobs`: review/replace, `pending_blob`, `_publishOrigin`, `_verdict`, 재시도·claim | `verify/review_queue.publish_first_card/enqueue_review/reconcile_unreviewed`, `pipeline/review_reload._queue_unsettled`, `verify/manual_requeue`, `pipeline/verify_queue`의 claim·verdict·finish 및 재검수 예약/정산, `pipeline/discard_exchange` | `verify/wiki_verify_worker.process_row`, `verify/review_queue.pending_source_review/auto_resume_state`, `review_reload._verify_jobs_status`, `verdict_proof.verify_outcome_index`, `compile/supersession._open_targets`, lifecycle/idle/backlog·UI 요약, `retention.prune_terminal` |
| `card_generations`: id, origin, target, source hash, action, row JSON, review state, card SHA, revision digest, 최초 review ID | `verify/review_queue._first_card_generation/publish_first_card` → `pipeline/store.finish_publish_txn` → `pipeline/decisions.insert_generation`. `wiki_compile`의 교체 큐 기록은 `append_generation`. `pipeline/migrate`의 이관은 `import_v1_ledgers` 같은 생애에서 바이트를 바꾸고 새 generation을 쓰지 않는 writer는 `dedup/wiki_dedup_resolve._publish_keeper`, `verify/wiki_verify_worker._commit_verified_image`, 비-schema3의 `lifecycle/wiki_source_retire.record_source_revisions`다. | `review_reload._target_ledger_evidence/current_publish_generation/_first_review_anchor`, `verify/verdict_proof._ledger_rows`, `verify/review_queue._engines`, `discard_exchange._latest_publish_gen_in_cur`, `publish.card_recovery_state`, `retention.prune_generations/permanent_deletion_candidate` |
| `publish_txns` + `.publish-*.tmp` | `pipeline/publish.publish_card/_apply/_recover_one`와 `store.begin_publish_txn/finish_publish_txn`. 진입은 compile/첫 게시, verify pass, dedup keeper·label transfer, lifecycle/원문 revision 갱신 | `pipeline/publish.recover_publishes/recover_card_intents/card_recovery_state`, `decisions._release_card_image`, `verify/wiki_verify_worker._published_generation_matches`, `wiki/dedup/wiki_dedup_review._classify_merge_checkpoint`, `selected_execution`, `retention.prune_terminal` |
| `suppressions`: `card_image`, `unowned_card`, `discard_intent`, `discard_image_link`, `preserved_discard_temp`; `.discard-*.tmp` | `pipeline/decisions.remember_card_image`, `pipeline/discard_exchange.discard_card_exchange/_commit_discard_stage3`, `pipeline/discard_recovery.recover_discard_intents` | `pipeline/records.card_image_matches/_retirement_image_allows`, `publish.card_recovery_state`, `review_reload`, `verify/verdict_proof`, `discard_exchange.inspect_negative_streak/blocked_card_targets`, lifecycle retire/prune/trash/preview, dedup scan, compile idle/retention |
| `suppressions`: `verify_verdict`, `verify_proof`, `verify_recheck`, `verify` | `verify/verdict_proof.record_terminal_verdict`, `verify/wiki_verify_worker._record_raw_verdict`, `pipeline/discard_exchange`, `review_reload.write_review_suppression/write_receipt/bind_first_review`, `verify_queue.reserve_followup/settle_followup`, `retention._promote_pruned_verify_verdicts`, `migrate` | `review_reload._suppression_status/_current_recheck_status`, `verdict_proof.match_verify_outcome` → `ui/wiki_generated_summary.match_card_outcome`, `ui/wiki_actions`, `wiki_lifecycle._needs_auto_verify_or_publish`, `sync/product_sync_worker._publish_held_card_resumable`; compile `verify_suppression_hash`, 보존 정리 |
| `suppressions`: `supersession`, `supersession_proof`, `source_extraction_result`, `capacity_answer`; `backfill_checkpoints` | `compile/supersession._record/_record_witness`, `record_after` 및 `_settle_one`의 `held_ratio/held_ownership/source_changed`, `pipeline/decisions.restore_supersession`, `compile/source_result.write` → `pipeline/source_results.write_source_result`, `compile/backfill_work` → `queues.put_backfill_checkpoint` 및 capacity 상태, intake의 frozen 작업 writer | `supersession.recorded/_pending/settle`, `wiki/intake/discovery_policy._settle_revision_guards`의 행 및 proof 읽기·정산, `source_result.admit_job/read`, `backfill_work.FrozenWork`, `selected_execution`, `pipeline/retention`의 pending·obsolete·capacity·terminal 정리 |
| `suppressions`: `provider_limit`, `paid_attempt`; `cooldowns`, `pipeline_fences` | `pipeline/decisions.note_provider_limit/track_paid_attempt/note_transport_failure`, compile/verify/dedup 엔진 경로 → `store.set_cooldown`, 원장 `set_fence` | `decisions.provider_attempt_allowed/work_availability`, compile/verify admission·`selected_execution`, `pipeline/retention`. fence는 cutover/가용성 요약의 인접 상태이며 새 이력 증거에 사용하지 않는다. |
| `suppressions`: `pruned_revision`, `prune_intent`, `permanent_deletion`; `pipeline_meta` retirement intent/receipt/aborted, retention cursor, cutover/reload/verify plan 마커 | `wiki/lifecycle/prune_unlink`, `wiki_prune`, `wiki_trash_apply` → `retention.record_permanent_deletions`, `pipeline/records`, `migrate.migrate_from_v1`, `review_reload`, `verify_queue.publish_plan`, `pipeline/store.meta_update_many` | `prune_unlink.recover_retirements/retirement_counts`, lifecycle/compile idle, `retention.collect_permanent_deletions/_settle_permanent_deletion`, `migrate.needs_v1_migration`, verify reload/plan 및 UI 요약 |
| `dedup_pairs`: reviewed verdict, keeper 계획/게시, loser 보관 체크포인트; `suppressions(dedup)` | `wiki/dedup/wiki_dedup_scan`, `wiki_dedup_review` 및 `wiki_dedup_resolve` → `pipeline/decisions.enqueue_dedup_pair/update_dedup_pair_payload/set_dedup_pair_state`, `wiki_dedup_records` | `wiki_dedup_review._classify_merge_checkpoint`, `wiki_dedup_resolve._resume_merge_after_publish/remove_duplicate`, dedup status/CLI, `retention` |
| `refresh_events`와 `edit-inbox.jsonl[.consuming-*]` | hook의 `wiki/card/wiki_freshness.record_pending_refresh`, 흡수 → `pipeline/store.absorb_refresh_events`, `compile/refresh_settlement` 및 `store.settle_refresh/resolve_refresh` | `wiki_freshness.unresolved_pending_refreshes_strict`, `compile/wiki_compile_worker.recover_pending_refreshes`, verify publish gate, idle/backlog, summary |
| `audit_events`: `verify_log`, `dedup_deleted`, compile/retire/migration 등 | `pipeline/records.AuditLog` → `store.append_audit`, 게시 txn의 동시 audit writer | `review_reload.recover_audit_verdict/generation_audit`, `verdict_proof.verify_outcome_index`, `app/entry_commands` 조회, UI 및 `retention.prune_audit`. dedup의 body audit은 판정 증거로 승격하지 않는다. |
| 카드 원본과 frontmatter `status`, `sources`, `sourceRevisions`, `sourceSpans`, 검수·관리 블록·`verifiedBodyHash`·dedup labels | `compile/wiki_compile`의 first/revive/replace, `verify/wiki_verify_worker._publish_pass`, `pipeline/discard_exchange`, `lifecycle/wiki_source_retire.record_source_revisions`, `dedup/wiki_dedup_resolve._publish_keeper/transfer_labels`, Git checkout | `wiki/card/yaml_scalars`·`trust.verified_wiki_locations/card_sources_allowed`, verify, supersession scan, retire/prune/dedup, sync ingest와 recall 및 UI |
| `retired-wiki/` MD/메타, `.retire-*.tmp`, dedup 보관 MD·JSON | `lifecycle/wiki_source_retire._retire_one_deleted_card/_retire_owned_locked` → `prune_unlink.retire_detach_and_commit`, `dedup/wiki_dedup_records.record_recovery` 및 `wiki_dedup_resolve._archive_for_reviewed` | retire recovery/되돌림, archive count, trash writer `wiki_trash_apply`의 영구 삭제와 proof cleanup |
| 참조/HEAD/index, Git operation marker·worktree, 로컬 raw와 설정·binding | Git checkout/index/ref writer, 사용자 원문·설정, install/journal binding writer | `lifecycle/git_branch_safety.LineageJudge/DeletionProof`, `branch_tips.BranchTips`, `store/checkout/checkout_view.capture_view/capture_matches`, intake raw scan, sync, lifecycle·verify pre/post 검사, recall |
| schema3 view `worktrees/source_fingerprints/card_attestations`, blob, `s_sources/s_attestation_sources/s_stage_jobs/s_stage_items/s_generations/s_heads/s_cards` 및 lexical/vector 파생 데이터 | `sync/product_sync_worker._publish_schema3_view/_publish_changed_view`, `view_ingest.classify_cards/ingest_members/manifest_sources` → `store/application/view_sync.put_source_fingerprints`, `store/view/view_rows._rows_prepare/_rows_publish` | `read_view_baseline`, `store/view/view_reader`, vector 탐색, `recall/selected_recall`, dry run, lifecycle의 coverage 조회, intake discovery·UI |
| 발견/원문 스냅샷 커서와 compile intent 파일, lifecycle 요청·census·coverage·유지 위치, runtime wake | `sync/view_ingest.prepare_raw_cursor`와 `product_sync_worker._after_sync`의 intake discovery, `verify/wiki_verify_worker._write_compile_intent`, `wiki/workspace/lifecycle_requests.request/claim/ack/release` 및 `lifecycle/wiki_source_retire`의 scan writer, compile/lifecycle → runtime wake enqueue | `sync/compile_intents.consume`, `wiki/intake`의 discovery와 tombstone, `lifecycle/census_progress.lifecycle_census`, compile idle 및 `product_sync_worker._has_open_wiki_work`, runtime dispatch·ACK. `*-wiki-held.json`은 `wiki_source_retire._log_held_change`의 표시 중복 방지다. |
| 1.x 원장 파일 및 숨김 교체 파일 | 1.x 출시 writer. N/T는 `migrate`로 가져온 뒤 정리한다. | `pipeline/migrate.migrate_from_v1` + `verify/review_queue.v1_reviews` + `verify/verdict_proof.v1_verdicts`. H15는 현재/T owner의 이관 결과를 입력으로 삼는다. |

| 1.1.18 추가 상태 | writer와 트랜잭션 | reader와 보존 |
|---|---|---|
| 이미지 전이 및 보정 증거, current `card_image`, 복구 작업·expected 증거 | compile owner의 준비 → 기존 `begin_publish_txn`; `finish_publish_txn`이 이미지와 완료 행을 함께 확정. 정상 branch 전환 및 inode 재고정은 증명된 live 이미지의 원장 CAS | publish 복구, history/reload에서의 분기·전이 조회, drift·ownership 가드. 동일 생애의 완료 증거가 retention에서 사라져 루프가 생기지 않게 하며, 회수는 해당 이미지와 남은 참조가 정산된 뒤 |
| H13 보정 키·강등 검수 job 및 coverage·조건부 재개/종결 | compile owner가 claim·입력 CAS, 의도 행 활성화 및 영수증 이관 | verify·supersession·drift·상태 조회. 열린 intent와 사용 중인 판정·예약은 prune에서 제외 |
| 기존 view의 부재 증거 및 trust 변경 | sync owner가 같은 `s_stage_jobs`와 `s_stage_items`에 봉인하고 head CAS로 게시 | `_rows_publish`의 재관측, 기존 head reader. 취소 stage는 기존 stage 수명 주기에 따라 제거 |
| upgrade 대상·배치 커서·완료 마커 | compile owner는 독점 fence 안에서 `pipeline_meta` 커서와 변환 행을 같은 트랜잭션에 기록 | owner 진입, 보존 정리의 마커/진행 fence, 읽기 경로의 변경된 판정 공개 게이트 |

## 시험 계획

`case_id`와 writer 조합을 각각 subtest로 돌린다. slash로 묶인 별도 경계도 개별 subtest다. 제품 진입점과 실제 원장 writer를 호출하고 provider 응답, 시계·dev 및 중단 지점에서만 관측을 제어한다. N 전용 중간 phase는 N이 쓴 뒤 중단한다.

| 칸 | 시험 이름 및 seed writer | runner |
|---|---|---|
| H01–H08, H13–H18 | `test_wiki_ledger_review_history[case_id,writer]`. 생성·교체·부활과 verify worker, dedup keeper 전이 및 비-schema3 lifecycle backfill, 실제 retention을 쓴다. H13은 T의 실제 provider 진입 지점에서 가짜 adapter의 진입 신호를 확인하고 verdict 커밋 전 worker를 중단한다. 예약 1, live 생애 1, verdict 0과 N의 보정 행 수를 확인한다. H15 선행 입력은 1.x writer가 쓴다. UI/자동 reload를 모두 단정한다. | `memvane/wiki/compile/tests/run-cells.test.mjs` |
| H09–H12, P10, B11 | `test_wiki_ledger_deleted_generations[case_id,writer]`, `test_wiki_ledger_retire_fence[B11,writer]`. dedup/원문 삭제/retirement/휴지통 writer와 실제 Git을 거친다. 보관본과 확정 영수증, 생애별 판정, 분리 직전/뒤 Git 경합을 시험한다. | `memvane/wiki/lifecycle/tests/run.test.mjs` |
| P01–P08, P13–P18 | `test_wiki_ledger_publish_and_verify_resume[case_id,writer]`, `test_wiki_ledger_upgrade_fence[case_id,writer]`. 누적 row 수, 이전 owner와 retention의 경합을 확인한다. publish·claim·paid attempt 경계마다 외부 프로세스에서 중단하고 새 owner로 연다. | wiki/compile의 신규 `run-resume.test.mjs`, `resumecells` tier |
| P09 | `test_wiki_ledger_dedup_resume[P09,writer]`. reviewed merge workflow로 실제 checkpoint와 보관본을 생성한다. | `memvane/wiki/dedup/tests/run.test.mjs` |
| P11 | `test_wiki_ledger_promote_before_prune[P11,writer]`. verify terminal 및 audit writer 후 시계 주입으로 실제 retention을 실행하고 트랜잭션 내/커밋 뒤를 구별한다. | `memvane/wiki/pipeline/tests/run.test.mjs` |
| P12, S01–S14 | `test_wiki_ledger_supersession_recovery[case_id,writer]`. intake enqueue → worker의 실제 frozen/supersession/verify writer. `test_superseded_revision.py`, `tagged_frozen_upgrade.py`의 fixture를 사용한다. S01은 `record_after`와 `_settle_one` writer가 만든 두 보류 경로를 구분한다. scan 경합은 실제 Git 경로·errno·마감 관측으로 제어한다. | wiki/compile의 신규 `run-supersession.test.mjs`, `supersessioncells` tier |
| B01–B10 | `test_wiki_ledger_branch_view_publication[case_id,writer]`. 실제 worktree의 sync head와 lexical/vector/Selector 후보, recall 결과를 확인한다. N 전용 stage에서는 실제 Git ref/index 명령을 stage와 publish 사이에 맞춘다. | `memvane/sync/tests/run.test.mjs` |
| D01–D14 | `test_wiki_ledger_image_recovery[case_id,writer]`. 실제 compile/verify publish, dedup, retire writer 및 Git checkout을 사용한다. SHA·inode·blob·원문, 다음 pass drift·stale·추가 과금 수와 Git status를 함께 단정한다. | wiki/compile의 신규 `run-image.test.mjs`, `imagecells` tier |

wiki/compile 원장 상태 시험은 `run-cells`의 한 칸당 단정 방식을 따른다. 역사 칸은 기존 `cells` tier에 추가하고 중단·supersession·이미지 칸은 세 tier로 먼저 나눈다. 신규 runner를 구현할 때 tier를 CI 수집과 affected 분배에 등록한다. 베이스의 [기록 소요](../../tests/support/durations.json)와 아래 초기 계획 추정으로 runner 경계를 정한다. 하위 경계 수는 시험 작성 전 추정이며 두 writer 실행을 포함한다. 구현 후 실제 모듈별 소요를 기록하고 3.13 합계의 2배가 1,260초를 넘는 묶음은 다시 나눈다.

| runner 묶음 | 기준 3.13 기록 | 신규 예상 하위 케이스 수 × 초 | 합계 추정 / 3.9 추정 |
|---|---:|---:|---:|
| compile cells | 434.1초 | 34 × 5초 | 604.1초 / 1,208.2초 |
| compile resume | 0초 | 50 × 5초 | 250초 / 500초 |
| compile supersession | 0초 | 48 × 6초 | 288초 / 576초 |
| compile image | 0초 | 44 × 6초 | 264초 / 528초 |
| sync | 380.4초 | 34 × 6초 | 584.4초 / 1,168.8초 |
| lifecycle | 103.3초 | 34 × 6초 | 307.3초 / 614.6초 |
| pipeline | 256.3초 | 8 × 6초 | 304.3초 / 608.6초 |
| dedup | 29.5초 | 8 × 6초 | 77.5초 / 155초 |

태그는 기존 [`tests/release_tags.archived_tag`](../../memvane/wiki/compile/tests/release_tags.py#L15)를 재사용한다. archive tag의 commit과 별도 Python의 실제 import 위치를 단정한다. fixture HOME은 격리하고 T의 행·파일은 실제 제품 writer로 생성한다. SQL 합성은 사용하지 않는다. 시각 고정과 `st_dev` 변화는 각각 writer 시계와 관측 경계에서 제어한다. 시스템 3.9와 3.13에서 각 runner의 모듈을 guard로 돌린다.

## live 합격 관측

승인된 격리 smoke fixture에서만 실행한다. 실제 ledger/카드 운영 데이터를 읽지 않는다. 측정 키는 제품 로그의 checkout·branch·view generation과 작업의 source revision·publication origin·txn/job ID다. 원문 본문이나 인증 값을 진단에 싣지 않는다.

- 브랜치 사례는 RQA-WIKI-02 삭제 단계에 A/B를 추가한다. 원문이 없는 A의 새 head에서 대상 카드의 eligible, 검색 후보 및 주입은 각각 0이다. B의 head·활성 카드·보관 수가 유지되고, B를 다시 열거나 A에 동일 revision을 복원하면 실제 주입을 확인한다. recall 최종 필터로만 사라진 결과는 후보 제외의 증거로 세지 않는다.
- 이력은 제품 생성·업데이트·dedup·삭제를 거쳐 보존 정리 전후의 UI 이유와 reload 카운트를 대조한다. 현재 writer만 사용한 경로에서 `legacy_history_unverified`는 0이다. T 입력으로 이어 쓴 유료 verdict와 archive 수는 재개 전후 동일하다.
- 강등은 `held_ratio` 및 `held_truncated`별 후보·강등·검수 개시·저장 verdict·재게시·삭제 영수증을 같은 origin과 revision으로 연결한다. 한 정상 보류 작업의 유료 검수는 1회 이하다. 판정을 낼 수 없는 종료는 사유와 `generated`를 확인한다. 강등 합격 모수에서 옛 revision을 인용한 `verified`는 0이다. 다른 보류 사유·미증명 후보는 사유별 별도 수치다.
- 불일치 합격 fixture는 D02다. B의 최신 원문을 유지한 Git 전환이 카드만 옛 이미지로 돌릴 때 `drift` 1을 확인한다. 복구 허용 조건의 다음 pass에서 옛 revision 카드·미해결 drift·새 활성 보류·재호출은 각각 0이다. D09/D10에서 양쪽 원문과 검수 카드가 일치하면 반복 전환에도 drift·유료 호출·Git 변경이 0이다. D11에서 쓰기 선택별 unstaged·staged 수를 기록한다. 강제 경합은 `uncertain`만 증가한다. 검수·추출 호출 수는 모델 경계의 attempted/succeeded와 원장 정산을 대조한다.
- PASS는 목표 head, durable 상태, 호출 수, 다음 동일 입력 pass를 모두 관측했을 때 기록한다. 증거가 관측 기대와 다르면 FAIL이다. 환경 또는 권한으로 fixture나 호출 경계 관측이 불가능하면 BLOCKED다.

독립 리뷰는 네 항목의 공통 판정, T 입력을 만드는 실제 writer, 경합 전후 증거 및 멱등화·비용을 이 표의 칸 단위로 확인한다. 사용자가 결정할 선택지와 리뷰 지적을 반영해 확정한 뒤 구현한다.
