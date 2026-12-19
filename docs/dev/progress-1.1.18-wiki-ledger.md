# 1.1.18 위키 원장 설계

범위는 브랜치별 검색 제외, 검수 이력 판정, 삭제 보류 카드의 강등과 재검수, 원장과 디스크의 불일치 감지다. 기준 코드는 `d3cc22fb`다. 상태 조합표는 독립 리뷰와 사용자 결정 뒤 확정한다.

## 현재 판정

| 항목 | 판정과 제품 진입점 |
|---|---|
| 브랜치에 원문이 남은 카드 | [`LineageJudge._judge`](../../memvane/wiki/lifecycle/git_branch_safety.py#L313)가 계보를 판단하고 [`retire_deleted_source`](../../memvane/wiki/lifecycle/wiki_source_retire.py#L360)가 묶음의 `held_branch` 및 파일 삭제를 정한다. [`recheck_retire_paths`](../../memvane/wiki/lifecycle/git_branch_safety.py#L216)는 파일 분리 앞뒤의 계보 재확인을 맡는다. sync의 [`classify_cards`](../../memvane/sync/view_ingest.py#L22)와 [`_source_verdict`](../../memvane/sync/view_ingest.py#L35)는 원문 부재를 근거로 별도 검색 제외를 게시하지 않는다. recall은 [`filter_current_sources`](../../memvane/recall/verified_rows.py#L530)에서 선택한 카드의 인용 원문을 대조한다. |
| 이전 이력 미확인 | 자동 회차의 [`_classify_payload`](../../memvane/wiki/pipeline/review_reload.py#L575), 조회의 [`match_verify_outcome`](../../memvane/wiki/verify/verdict_proof.py#L608) → [`classify_review_history`](../../memvane/wiki/pipeline/api.py#L81)가 [`is_legacy_history_unverified`](../../memvane/wiki/pipeline/review_reload.py#L317)를 호출한다. 둘 다 [`current_publish_generation`](../../memvane/wiki/pipeline/review_reload.py#L349)이 인정한 정확한 첫 게시 이미지는 `current_history_missing` 경로에서 다룬다. `publish:` 계보가 있어도 마지막 실게시 세대의 원본 카드 SHA와 현재 카드 SHA가 어긋나면 이 보호를 받지 않는다. 예를 들어 dedup keeper writer는 교체 게시를 하면서 generation 인자를 넘기지 않는다. 이 축은 정적 도달 후보이며 현재 writer만의 제품 재현은 H08에서 확인한다. |
| 삭제 보류 강등 | [`record_after`](../../memvane/wiki/compile/supersession.py#L388)가 추출 결과와 이전 인용 카드를 대조하고, [`recorded`](../../memvane/wiki/compile/supersession.py#L273)는 원문 revision의 기존 시도 증거를 확인한다. [`_pending`](../../memvane/wiki/compile/supersession.py#L450) 및 [`_settle_one`](../../memvane/wiki/compile/supersession.py#L486)의 삭제 재개는 `pending` 작업을 대상으로 한다. `held_ratio`와 `held_truncated`는 이전 이미지와 인용을 유지한다. |
| 원장과 디스크 불일치 | [`remember_card_image`](../../memvane/wiki/pipeline/decisions.py#L112)는 확정 게시 때 전체 카드 SHA와 inode를 기록한다. [`card_image_matches`](../../memvane/wiki/pipeline/records.py#L84)는 일부 변경·삭제의 소유권 가드다. [`admit_job`](../../memvane/wiki/compile/source_result.py#L197)과 [`selected_compiled_revision_card`](../../memvane/wiki/compile/wiki_compile_worker.py#L287)는 원문 쪽의 추출 또는 게시 증거를 처리한다. 최신 `card_image`와 디스크를 회차별로 대조해 복구 작업을 여는 진입점은 이 경로에 없다. |

## 공통 판정과 구현 순서

- 판정 단위는 작업 목적과 대상 세대다. 카드 논리 키는 프로젝트 기준 상대 경로다. 생성 생애는 실제 첫 게시의 origin과 generation ID, 이미지 전이는 별도의 게시 txn ID, 검수는 그 생애와 정확한 입력 카드 SHA 및 정렬한 `(collection, path, sha256, size)` 인용 집합으로 묶는다. 원문과 view 관측을 더하는 작업은 전체 원문 revision, binding, checkout, branch, 기준 게시 세대와 관측 증거를 함께 묶는다. 정규화가 별개 경로를 합치면 비교를 끝낸다. 같은 초·같은 바이트라도 다른 생애는 다른 작업이다. 동일 바이트 no-op 게시와 동일 생애 재개는 새 생애를 만들지 않는다.
- owner는 열린 publish·discard·retirement·dedup 단계를 먼저 복구한다. 원장과 안전한 fd 읽기, Git/원문 관측을 같은 판정 입력에 모아야 한다. 그다음 완료, 이어 쓰기, 신규 작업, 또는 사유가 있는 종결을 정한다. 부수 효과 직전에 원장 CAS와 lock 아래에서 현재 대상을 다시 확인한다. 증거가 바뀌면 옛 증거를 폐기하고 이미 지불한 결과는 그 입력에 묶어 둔다. 읽기 전용 UI는 같은 판정 결과를 표시한다.
- 기계 카드의 다른 바이트는 복구·재생성·삭제 판단의 입력이다. 기존 엄격한 경로·skipPaths·파일 종류·정체성 검사는 계속 적용한다. 전체 바이트 SHA와 영속 canonical 경로·inode를 확인하고 재부팅 전후 비교에서 `st_dev`는 배제한다. 같은 실행의 fd 대 경로와 전후 확인에서는 현재 dev도 확인한다. inode만 바뀐 동일 바이트 교체는 **내용 불일치** 집계와 별개의 소유 증거 문제다.
- `보류 → 재개`에는 다음 작업, 커서 또는 바뀌어야 할 증거가 있어야 한다. 동일 관측으로 같은 보류를 다시 만들 수 없다. 진도가 나면 다음 조각을, 마감이나 일시 오류로 진도가 없으면 새 예산의 재관측을 한 번 예약한다. 같은 증거에서 다시 진도가 없으면 사유가 있는 종결 상태에 두고 새 checkout/원문/설정/엔진 조건이나 승인된 작업으로만 다시 연다. 정상적인 provider quota 대기는 기존 due 조건을 따른다. 동일 due 관측으로 보류 행을 다시 만들지 않는다. 중단된 유료 호출은 기존 `paid_attempt`의 no-charge·완료·과금 미확정 구분을 먼저 적용하고, 미확정인 동일 요청을 자동으로 다시 보내지 않는다.
- 1.1.18 owner는 이전 owner 종료를 확인한 뒤 최초 복구·변환을 한 번 수행한다. 1.1.17의 판정·응답·큐·intent를 정확한 증거에 묶어 이어 쓰는 이유는 유료 재호출과 데이터 유실 방지다. 상태를 새 의미로 바꾸는 변환은 각 작업에 대해 원자적이고 재실행 가능해야 한다. 같은 설치에서 서로 다른 버전의 owner를 동시에 실행하는 계약은 두지 않는다. 오래된 형식을 버전만으로 합격시키지 않는다.
- 커밋 1은 이력 판정이다. 공통 생애·이미지 연결, 보존 정리 전 판정 이관, UI/큐 판정 일치, 직전 writer와 중단 회귀를 먼저 넣는다. 커밋 2는 브랜치 제외와 게시 경합 시험이다. 커밋 3은 삭제 보류 강등과 전용 검수·삭제 정산이다. 커밋 4는 불일치 감지·복구이며 1의 생애와 3의 쓰기·검수 복구를 재사용한다. 각 커밋은 활성 entry를 통과하는 회귀와 진단을 포함한다.

### 브랜치 view의 검색 제외

선택지는 선택 후 원문 검사 유지, 증명된 현재 view의 후보 제외, 활성 카드 삭제다. **추천 및 사용자 결정 필요.** 증명된 현재 view에서만 lexical·vector·Selector 후보 적격성을 해제한다. 활성 카드, 다른 view의 head, 해당 view들의 카드 증거를 유지한다. 원문이 돌아오면 같은 바이트의 카드도 재평가하고, 원문이 검증 가능한 revision이면 복귀시킨다. 선택 후 현재성 검사는 그대로 적용한다.

현재 worktree·branch의 전체 raw 관측, disk 부재, HEAD/index의 미추적, 다른 로컬 ref 보유와 현재 저장소·worktree 정체를 view 게시 입력으로 쓴다. `source_tracked_in_head`나 `card_commit_unknown`을 `source_on_other_branch`로 치환하지 않는다. Git 경로 증명과 삭제용 사용자 정책은 [`DeletionProof.prove`](../../memvane/wiki/lifecycle/git_branch_safety.py#L675)와 별도 판정이다. 후자의 삭제 결론 없이 view만 좁힐 수 있다. 혼합 인용의 경우 한 인용의 부재를 증명하면 카드 후보를 제외하고, 그 중 하나라도 검증 불능이면 그 사실만으로 새 제외를 쓰지 않는다.

부재와 다른 ref의 증거를 view별 적격성 delta에 봉인한다. ref 이름·OID/활성 worktree 샘플, HEAD의 symbolic ref와 OID, 경로별 index 상태(stage 포함), Git 작업 표지, canonical raw root·binding·policy, 원문 경로 부재 및 디스크 카드 SHA를 stage 전과 head 전환 트랜잭션 직전 재확인한다. 기존 [`_rows_publish`](../../memvane/store/view/view_rows.py#L634)의 checkout·카드·head CAS에 판정 대상 원문과 refs를 보강한다. 관측 전후가 일치하지 않으면 그 계획을 폐기하고 다시 계산한다. Git 명령이 제품 락을 따르지 않으므로 외부 Git을 묶는 원자성은 제공할 수 없다. 보장 경계는 commit 직전까지 검증한 관측이며 이후의 이동은 새 checkout 관측 및 현재성 검사에서 처리한다.

### 이전 이력 미확인

선택지는 이력 공백마다 재검수, 이관 이력과 현재 생애를 구분한 증거 이관, 화면 표기만 변경이다. **추천.** 실제 생성 및 기계 게시 전이의 원장을 유지하고, 확인된 terminal 결과를 검수 큐와 함께 정산하거나 retention이 같은 트랜잭션에서 이전한다. dedup keeper·verify stamp 등 generation을 새로 만들지 않는 게시에도 이미지 전이의 역할과 생애 연결을 남긴다. 바이트를 바꾸면서 판정 근거까지 바뀌면 그 연결은 소유권과 이력에만 쓰고, 결론 재사용에는 전체 SHA·인용 proof나 그 결론이 쓴 출력에 대한 명시적 연결이 필요하다. 현재 writer에서 예상치 못한 공백은 `current_history_missing`으로 표시하고 입수 가능한 증거를 회수한다. 1.x 유입만 `legacy_history_unverified`가 될 수 있다. 최초 원문 이관 마커나 시각 하나로 구분하지 않는다.

**사용자 결정 필요.** 직전 writer의 현재 계보는 증명되나 과금 여부를 재구성할 수 없는 경우 사유를 남겨 자동 정산을 멈추는 안을 추천한다. 대안은 같은 증거에 대한 자동 유료 검수다. 확정된 무과금 종료는 적격 시 새 검수, 확정된 유료 통과는 이어 쓰기, 검수 설정 꺼짐은 설정 변경 대기로 정리한다. 이력 H08의 원인과 비용 변화는 구현 전에 실제 writer로 확인한다.

### 삭제 보류 카드의 강등과 재검수

선택지는 원문 전체 재추출, 보류에서 카드별 재검수, 종전대로 다음 원문 수정까지 유지다. **추천.** `held_ratio`·`held_truncated`에 대해 완전하게 기록된 returned 집합과 검증된 현재 원문을 다시 대조한다. 동일 원문 작업에서 다시 나오지 않은 정확한 카드만 `generated`로 낮추고 별도 목적의 검수 행을 만든다. 다른 보류 사유와 불완전한 answer/returned 집합은 이 승격 경로에서 종결 사유로 기록한다. 직전의 보류도 같은 판정에 넣되 절단된 anchors만으로 집합을 완전하다고 가정하지 않는다. 완전한 returned 정보와 안정적인 후보 census의 교집합만 쓴다.

강등 계획과 검수 행은 복구 가능한 publish intent로 묶는다. 검수용 후보 이미지에는 합쳐진 최신 인용과 재계산한 provenance가 필요하다. `generated`는 검수 전 상태이며 예전 verified attestation을 재사용할 수 없다. 전용 행은 통상의 첫 부정 자동 재검수·재생성 대상에서 제외한다. 유효한 pass는 최신 인용과 검수 증거로 `verified` 게시, 완전한 입력을 본 확정 fail은 원본 보관 후 활성 카드 삭제다. 둘 다 같은 결과를 다시 지불하지 않는다. 삭제 writer는 [`retire_card`](../../memvane/wiki/lifecycle/wiki_source_retire.py#L558)와 [`retire_detach_and_commit`](../../memvane/wiki/lifecycle/prune_unlink.py#L445)의 소유·CAS·보관·복구 프로토콜을 쓰고, 이 작업의 카드·전체 원문 재확인을 넘긴다. 일반 검수의 부정 판정 정책과 별도로, 이 행은 원래 삭제 보류 결정을 정산한다.

**사용자 결정 필요.** 완전한 검수 입력이 기존 제품 예산에 드는 경우 한 요청으로 판정하는 안을 추천한다. 근거가 포함되지 않은 절단 입력에서 부정으로 삭제하지 않는다. 원문이 예산에 안 들거나 verdict가 inconclusive/invalid이면 사유를 남겨 `generated`로 정산한다. 더 큰 단일 요청이나 구간별 검수를 선택하면 새 입력 정책과 회귀 칸이 필요하다. 비용은 카드별 누적 상한 대신 검수 작업 ID와 입력 증거로 통제한다. 정상 경로의 한 보류 작업은 한 유료 검수에 종결한다. 다른 생애나 새 원문에는 새 입력이 생긴다.

### 원장과 디스크 카드의 불일치

선택지는 관측만, 정확한 게시 결과 복원 후 필요한 경우 재검수 또는 재추출, 불일치 시 무조건 재추출이다. **추천.** main owner가 복구 후 source receipt skip보다 먼저 완전한 카드 관측과 `card_image`를 비교한다. 브랜치 view의 변경은 그 view의 후보 판단에만 반영한다. 허용된 main 작업도 원문 현재성, 열린 intent, 삭제·dedup 정산 및 정책을 먼저 확인한다. Git checkout과 다른 바이트 변경 모두 같은 비교를 받는다. 비교 중간에 관측 경합 또는 마감이 생긴 부분은 `uncertain`이며 불일치 count에 넣지 않는다.

정확한 게시 결과와 바이트가 같은 증거로 구해지면 CAS 복원한다. `card_image` 해시만으로 바이트를 복원할 수 없으므로 검수 결과 이미지 또는 view blob을 같은 생애·전체 SHA·인용 증거로 증명한다. 일치하는 완료 결과가 없고 기존 후보 본문을 검수 입력으로 증명하면 검수로 돌린다. 후보도 없고 현재 원문이 유효하면 이 불일치 작업의 증거에 한해 기존 same-revision 추출 영수증을 넘는 재추출을 허용한다. 정상 receipt를 일괄 지우지 않는다. 보관·삭제 완료나 dedup loser, 수동으로 비운 카드 경로는 같은 원문 관측으로 되살리지 않는다. 실제 원문 변경 및 승인된 수동 재컴파일은 새 작업이다.

**사용자 결정 필요.** 원문 변경 없이 일어나는 증거 제한적 자동 재추출이 유료 호출을 만들 수 있다. 완전한 불일치 증명과 그 대상의 일정한 진전이 확보되는 경우에만 허용하는 안을 추천한다. 대안은 복원·재검수까지 자동, 재추출은 승인 진입으로 남기는 방식이다.

## 상태 조합표

`N`은 현재 기준 writer, `T`는 `v1.1.17^{commit}=037b2200` writer다. 현재 기준과 태그 사이의 `memvane/` diff는 비어 있다. 모든 `N/T` 칸은 같은 사례를 두 writer 입력으로 각각 실행한다. `N → T 변환`을 만들지 않는다. T 입력은 태그 프로세스가 종료·닫은 원장과 파일을 현재 구현이 연다. `N` 시험은 구현 후 현재 writer가 쓴 행으로 돌린다. 기준 코드의 현상 재현은 별도로 기준 SHA writer를 그대로 사용한다.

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
| H13 | T · 표시 가능한 현행 계보지만 당시 과금 불명, matching job·result 회수 불가 | 과금 증거 불명으로 정산. 활성 보류와 legacy 0 | 0/0/0 |
| H14 | N/T · verify job의 근거 없는 stale/missing 종료 후 같은 generation proof 복원 | 무과금 증거를 바탕으로 새 검수 생성, 같은 입력에서 행 1 | 0/1/0 |
| H15 | T · 태그 owner가 실제 1.x 이관을 실행한 상태, provenance 미증명 | 이관 이력 미확인으로 정산. current-history 수에 포함하지 않음 | 0/0/0 |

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
| P08 | N/T · 모델 요청 직전 무과금 증명/전송 후 결과 커밋 전(추출과 검수 각 실행) | 무과금이면 기존 작업 1회 재개. 전송 후 미확정이면 증거 부족 종결, 자동 재호출 0 | 추출 1/0/0 또는 검수 0/1/0 · 미확정 0/0/0 |
| P09 | N/T · dedup verdict·keeper 계획 → keeper 게시 → loser 보관 → pair 완료 사이 각각 | checkpoint 재개. keeper 1, loser 보관 1, 열린 pair 0 | 0/0/0 |
| P10 | N/T · 보관 파일 fsync → retire intent, intent → 파일 분리, 분리 → 미확정 영수증, 영수증 → 분리본 삭제, 삭제 → dir fsync/확정 사이 각각 | 영수증 전은 롤백 후 새 증거로 삭제, 영수증 후는 삭제 재개 또는 기존 파일 존재에 따라 롤백. 확정 보관본 1 또는 증명된 롤백 | 0/0/0 |
| P11 | N/T · 검수 행 보존 정리에서 판정 승격과 큐 삭제 사이, 별도 audit 정리 전/후 | 동일 트랜잭션 롤백 또는 둘 다 확정. 다시 정리해도 판정 1 | 0/0/0 |
| P12 | N/T · frozen/backfill 답과 형제 checkpoint → 큐/카드 게시 중단, 현재 판정이 supersession/복구로 들어옴 | 기존 답·형제 진행 재개, 이미 게시된 경로 변경 0. seed에서 답 완료 | 0/0/0 |
| P13 | N/T · discard intent 준비 → exchange → image·queue 확정 → temp 정리 사이 각각, 재부팅 포함 | discard 복구 선행. 과금 없는 기존 전이 재개, drift/강등 작업 생성 0 | 0/0/0 |

### Git·게시·경로 경합

| 칸 | writer · 관측 | 기대 결과 | 유료 |
|---|---|---|---|
| B01 | N/T · A에서 증명된 부재, B의 tip 원문 보유, 각 view 기게시 | A만 검색 제외 delta 게시. B head와 corpus, 활성 카드 불변 | 0/0/0 |
| B02 | N/T · B checkout이나 A에 정확한 revision 복원 | 대상 view 후보 자격 복원. 기존 카드에 대한 검수 생성 0 | 0/0/0 |
| B03 | N/T · 디스크에서만 지움, HEAD/인덱스 추적 지속 또는 마지막 카드 commit 미확인(각 실행) | 관측 정산. 새 제외 delta·파일 삭제 0. 반환 단계는 인용 부재 제외 | 0/0/0 |
| B04 | N/T · 다중 인용, 한 원문만 B에 남고 A는 증명된 부재 | A에서 카드 한 장 제외, 다른 인용이나 다른 view 파일 수정 0 | 0/0/0 |
| B05 | N/T · stage → publish 직전에 다른 ref 이동/삭제·동일 OID의 ref 교체(각 실행) | 이전 stage 보류·폐기 → 새 ref 집합으로 다시 판정. 확인된 부재만 새 head에 반영 | 0/0/0 |
| B06 | N/T · 같은 경계에 symbolic HEAD 변경(동일 OID 포함), detached/reset, Git 작업 개시 각각 | 이전 checkout 증거 폐기 → 대상 checkout 안정 시 재개 또는 Git 작업 조건 종결 | 0/0/0 |
| B07 | N/T · 같은 경계에 index 단계 추가 또는 원문 디스크 복원(각 실행) | 증거 폐기 → 기존 검색 적격성 유지 또는 복원, 삭제 0 | 0/0/0 |
| B08 | N/T · sibling worktree, hardlink·symlink·대소문자·Unicode 별칭 (파일 시스템별 실제 alias/별개 경로 각각) | 같은 정체로 확인한 정상 경로만 재평가. 모호/경계 밖이면 사유 정산, 다른 대상의 delta·삭제 0 | 0/0/0 |
| B09 | N/T · 불완전 raw scan, FIFO/권한 오류, 탐색 중 deadline, 게시 직전 deadline 각각 | 남은 커서/새 관측으로 재개. 반복된 무진전 입력은 uncertain 정산. 이전 head 유지 | 0/0/0 |
| B10 | N/T · stage 커밋 → head CAS 전, head CAS → wake ACK 전 각각 | checkout·원문 증거 재관측 후 재개, 이미 완료된 effect 세대 1 | 0/0/0 |
| B11 | N/T · 삭제 분리 직전/뒤 다른 ref 보유·HEAD·index 변경 각각 | 영수증 확정 전에 검증 거절 또는 롤백. 보관 미확정과 활성 1, 다음 pass 동일 삭제 0 | 0/0/0 |

### 강등과 불일치

| 칸 | writer · 관측 | 기대 결과 | 유료 |
|---|---|---|---|
| S01 | N/T · `held_ratio`, 후보가 실제 가드 경계(3장 이상 및 과반) 안, pass | 후보별 generated → 최신 인용 verified, 예전 인용 verified 0 | 0/1/0 (카드당) |
| S02 | N/T · `held_ratio`, 완전한 증거의 fail | generated → 보관 및 삭제, 기존 두 번째 부정·재생성 경로 호출 0 | 0/1/0 |
| S03 | N/T · `held_truncated`, 전체 원문 검수 입력 가능/불가능 (각 실행) | 가능은 pass 또는 확정 fail. 불가능은 generated·coverage 사유 정산, 삭제 0 | 0/1/0 또는 0/0/0 |
| S04 | N/T · 출력 일부와 anchors만 있음, keep 증거 불완전 또는 `held_no_rewrite`/`held_review_failed` | 후보 집합 미확정 사유 정산, 강등·삭제 0 | 0/0/0 |
| S05 | N/T · 강등 intent+행 커밋 → 교체 직전, 교체 → verify claim 가능 전 각각 | 생성 중간 상태를 검색에서 제외, 검수 행 하나를 활성화해 재개 | 0/1/0 |
| S06 | N/T · 검수 시작/결과 저장 뒤 원문·카드·binding 변경(각 실행) | 옛 입력 verdict 게시/삭제 0. 해당 작업 종결 → 새 입력만 독립 판단 | 시작 전 0/0/0 · 결과 도착까지 0/1/0 |
| S07 | N/T · fail 저장 → retire intent/보관 → active 분리 → 영수증 확정 사이 각각 | P10 경계 규칙 재사용, 동일 fail로 삭제 재개 | 0/0/0 |
| S08 | N/T · inconclusive/invalid·quota 미도래·검수 비활성(각 실행) | verdict 수신은 generated 사유로 정산. quota는 기존 due까지 새 행 0. 비활성은 설정 변경 대기 | 수신 0/1/0 · 미도래/비활성 0/0/0 |
| S09 | T · 보류 증거 전환 중단, 같은 원문에 정상 검수/dedup 작업이 먼저 있음 | 대상 변경 전 기존 작업을 재개·정산하고 다시 대조. 일치할 때만 새 강등 작업 1 | 동일 기저 작업 외 강등 검수 0/1/0 또는 대상 변경 0/0/0 |
| D01 | N/T · 이미지 해시 같음, inode/dev 둘 다/각각 변함(각 실행) | 내용 불일치 0. 현재 증거 재확인, 미증명 소유권으로 삭제 0 | 0/0/0 |
| D02 | N/T · Git 복귀/다른 바이트 기록, 완료된 최신 결과 blob과 정확한 근거 있음 | drift 1 → CAS 복원, 최신 인용, 다음 pass stale 0 | 0/0/0 |
| D03 | N/T · 다른 바이트의 현재 원문, 쓸 수 있는 후보·검수 입력은 완전, 기존 publish 결과 없음 | drift 1 → generated 검수 1 → 최신 인용 verified | 0/1/0 |
| D04 | N/T · 다른 바이트, 정상 추출 영수증은 있으나 복원·검수 후보 없음 | drift 1 → 대상 한정 재추출 및 검수 후 정산. 같은 입력 회차 재호출 0 | 1/1/0 |
| D05 | N/T · 보관·dedup 삭제·사용자 unlink로 live 경로 부재(각 실행) | 부재 사유 정산, 동일 revision 자동 재생성 0 | 0/0/0 |
| D06 | N/T · 비교 도중 ref/HEAD/index 변경·alias·마감·접근 오류(각 실행) | uncertain으로만 계수, 쓰기 0 → 안정되면 해당 D칸으로 재개 또는 동일 실패 종결 | 경합 pass 0/0/0 |
| D07 | N/T · 복구 작업 commit → 큐 반영, 게시 성공 → 작업 정산 전, view head → wake ACK 전 각각 | 동일 작업 ID로 재개, 완료 이미지 및 기존 유료 결과 재사용 | 결과 저장 이후 0/0/0 |
| D08 | T · `card_image` 부재/잘못된 생애의 이미지/`unowned_card`, 원문 최신(각 실행) | 증거가 확정될 때까지 uncertain 사유 정산, 경로/시간만으로 복원·삭제 0 | 0/0/0 |

## 영속 writer와 reader

CodeGraphContext는 main 체크아웃의 정확한 로컬 경로를 `repo_path`로 지정해 조회한다. 기준 색인 `b39a5d09`의 `memvane/`은 대상 HEAD와 같다. `find_callers`로 `remember_card_image` ← `finish_publish_txn` ← `publish._apply/_recover_one`, `classify_review_history` ← `match_verify_outcome` ← UI/lifecycle/sync, `record_after` ← `_publish_extracted`, `retire_deleted_source` ← compile/lifecycle, `classify_cards` ← sync 연결을 확인한다. 그래프가 다른 worktree를 함께 반환하는 결과는 main 파일로 거른다. 호출 제한, 동적 alias/mixin 및 SQL·파일 경로는 `rg`와 소스·태그 대조로 보완한다. 예를 들어 그래프에서 `reconcile_reviews` 호출이 비지만 `pipeline.api.reload_reviews`가 구현을 별칭 import해 호출한다.

아래 경로는 달리 적지 않으면 `memvane/` 기준이다. T는 아래 실제 writer와 동일한 코드 경로를 쓴다. SQLite 스키마는 [`wiki/pipeline/schema.py`](../../memvane/wiki/pipeline/schema.py)에 고정된다.

| 영속 데이터 | 현행/T writer | 제품 reader 및 정리 |
|---|---|---|
| `compile_jobs` 및 claim, source revision, job ID·token | `wiki/intake`의 `api.append_source_jobs`, 수동 `wiki/verify/manual_requeue.enqueue_manual_recompile`, `pipeline/store.append_compile_unless_open`, `pipeline/queues`의 `_insert_job/claim_jobs/finish_claim/recover_dead_claims` | `wiki_compile_worker`의 `claim_queue/_main_locked/_dedup_source_batch`, `selected_execution`, `retention.prune_terminal`, `pipeline.summary` |
| `verify_jobs`: review/replace, `pending_blob`, `_publishOrigin`, `_verdict`, 재시도·claim | `verify/review_queue.publish_first_card/enqueue_review/reconcile_unreviewed`, `pipeline/review_reload._queue_unsettled`, `verify/manual_requeue`, `pipeline/verify_queue`의 claim·verdict·finish 및 재검수 예약/정산, `pipeline/discard_exchange` | `verify/wiki_verify_worker.process_row`, `verify/review_queue.pending_source_review/auto_resume_state`, `review_reload._verify_jobs_status`, `verdict_proof.verify_outcome_index`, `compile/supersession._open_targets`, lifecycle/idle/backlog·UI 요약, `retention.prune_terminal` |
| `card_generations`: id, origin, target, source hash, action, row JSON, review state, card SHA, revision digest, 최초 review ID | `verify/review_queue._first_card_generation/publish_first_card` → `pipeline/store.finish_publish_txn` → `pipeline/decisions.insert_generation`. `wiki_compile`의 교체 큐 기록은 `append_generation`. `pipeline/migrate`의 이관은 `import_v1_ledgers` | `review_reload._target_ledger_evidence/current_publish_generation`, `verify/verdict_proof._ledger_rows`, `verify/review_queue._engines`, `discard_exchange._latest_publish_gen_in_cur`, `publish.card_recovery_state`, `retention.prune_generations/permanent_deletion_candidate` |
| `publish_txns` + `.publish-*.tmp` | `pipeline/publish.publish_card/_apply/_recover_one`와 `store.begin_publish_txn/finish_publish_txn`. 진입은 compile/첫 게시, verify pass, dedup keeper·label transfer, lifecycle/원문 revision 갱신 | `pipeline/publish.recover_publishes/recover_card_intents/card_recovery_state`, `decisions._release_card_image`, `verify/wiki_verify_worker._published_generation_matches`, `wiki/dedup/wiki_dedup_review._classify_merge_checkpoint`, `selected_execution`, `retention.prune_terminal` |
| `suppressions`: `card_image`, `unowned_card`, `discard_intent`, `discard_image_link`, `preserved_discard_temp`; `.discard-*.tmp` | `pipeline/decisions.remember_card_image`, `pipeline/discard_exchange.discard_card_exchange/_commit_discard_stage3`, `pipeline/discard_recovery.recover_discard_intents` | `pipeline/records.card_image_matches/_retirement_image_allows`, `publish.card_recovery_state`, `review_reload`, `verify/verdict_proof`, `discard_exchange.inspect_negative_streak/blocked_card_targets`, lifecycle retire/prune/trash/preview, dedup scan, compile idle/retention |
| `suppressions`: `verify_verdict`, `verify_proof`, `verify_recheck`, `verify` | `verify/verdict_proof.record_terminal_verdict`, `verify/wiki_verify_worker._record_raw_verdict`, `pipeline/discard_exchange`, `review_reload.write_review_suppression/write_receipt/bind_first_review`, `verify_queue.reserve_followup/settle_followup`, `retention._promote_pruned_verify_verdicts`, `migrate` | `review_reload._suppression_status/_current_recheck_status`, `verdict_proof.match_verify_outcome` → `ui/wiki_generated_summary.match_card_outcome`, `ui/wiki_actions`, `wiki_lifecycle._needs_auto_verify_or_publish`, `sync/product_sync_worker._publish_held_card_resumable`; compile `verify_suppression_hash`, 보존 정리 |
| `suppressions`: `supersession`, `supersession_proof`, `source_extraction_result`, `capacity_answer`; `backfill_checkpoints` | `compile/supersession._record/_record_witness`, `compile/source_result.write` → `pipeline/source_results.write_source_result`, `compile/backfill_work` → `queues.put_backfill_checkpoint` 및 capacity 상태, intake의 frozen 작업 writer | `supersession.recorded/_pending/settle`, `source_result.admit_job/read`, `backfill_work.FrozenWork`, `selected_execution`, `pipeline/retention`의 pending·obsolete·capacity·terminal 정리 |
| `suppressions`: `provider_limit`, `paid_attempt`; `cooldowns`, `pipeline_fences` | `pipeline/decisions.note_provider_limit/track_paid_attempt/note_transport_failure`, compile/verify/dedup 엔진 경로 → `store.set_cooldown`, 원장 `set_fence` | `decisions.provider_attempt_allowed/work_availability`, compile/verify admission·`selected_execution`, `pipeline/retention`. fence는 cutover/가용성 요약의 인접 상태이며 새 이력 증거에 사용하지 않는다. |
| `suppressions`: `pruned_revision`, `prune_intent`, `permanent_deletion`; `pipeline_meta` retirement intent/receipt/aborted, retention cursor, cutover/reload/verify plan 마커 | `wiki/lifecycle/prune_unlink`, `wiki_prune`, `wiki_trash_apply` → `retention.record_permanent_deletions`, `pipeline/records`, `migrate.migrate_from_v1`, `review_reload`, `verify_queue.publish_plan`, `pipeline/store.meta_update_many` | `prune_unlink.recover_retirements/retirement_counts`, lifecycle/compile idle, `retention.collect_permanent_deletions/_settle_permanent_deletion`, `migrate.needs_v1_migration`, verify reload/plan 및 UI 요약 |
| `dedup_pairs`: reviewed verdict, keeper 계획/게시, loser 보관 체크포인트; `suppressions(dedup)` | `wiki/dedup/wiki_dedup_scan`, `wiki_dedup_review` 및 `wiki_dedup_resolve` → `pipeline/decisions.enqueue_dedup_pair/update_dedup_pair_payload/set_dedup_pair_state`, `wiki_dedup_records` | `wiki_dedup_review._classify_merge_checkpoint`, `wiki_dedup_resolve._resume_merge_after_publish/remove_duplicate`, dedup status/CLI, `retention` |
| `refresh_events`와 `edit-inbox.jsonl[.consuming-*]` | hook의 `wiki/card/wiki_freshness.record_pending_refresh`, 흡수 → `pipeline/store.absorb_refresh_events`, `compile/refresh_settlement` 및 `store.settle_refresh/resolve_refresh` | `wiki_freshness.unresolved_pending_refreshes_strict`, `compile/wiki_compile_worker.recover_pending_refreshes`, verify publish gate, idle/backlog, summary |
| `audit_events`: `verify_log`, `dedup_deleted`, compile/retire/migration 등 | `pipeline/records.AuditLog` → `store.append_audit`, 게시 txn의 동시 audit writer | `review_reload.recover_audit_verdict/generation_audit`, `verdict_proof.verify_outcome_index`, `app/entry_commands` 조회, UI 및 `retention.prune_audit`. dedup의 body audit은 판정 증거로 승격하지 않는다. |
| 카드 원본과 frontmatter `status`, `sources`, `sourceRevisions`, `sourceSpans`, 검수·관리 블록·`verifiedBodyHash`·dedup labels | `compile/wiki_compile`의 first/revive/replace, `verify/wiki_verify_worker._publish_pass`, `pipeline/discard_exchange`, `lifecycle/wiki_source_retire.record_source_revisions`, `dedup/wiki_dedup_resolve._publish_keeper/transfer_labels`, Git checkout | `wiki/card/yaml_scalars`·`trust.verified_wiki_locations/card_sources_allowed`, verify, supersession scan, retire/prune/dedup, sync ingest와 recall 및 UI |
| `retired-wiki/` MD/메타, `.retire-*.tmp`, dedup 보관 MD·JSON | `lifecycle/wiki_source_retire._retire_one_deleted_card/_retire_owned_locked` → `prune_unlink.retire_detach_and_commit`, `dedup/wiki_dedup_records.record_recovery` 및 `wiki_dedup_resolve._archive_for_reviewed` | retire recovery/되돌림, archive count, trash writer `wiki_trash_apply`의 영구 삭제와 proof cleanup |
| 참조/HEAD/index, Git operation marker·worktree, 로컬 raw와 설정·binding | Git checkout/index/ref writer, 사용자 원문·설정, install/journal binding writer | `lifecycle/git_branch_safety.LineageJudge/DeletionProof`, `branch_tips.BranchTips`, `store/checkout/checkout_view.capture_view/capture_matches`, intake raw scan, sync, lifecycle·verify pre/post 검사, recall |
| schema3 view `worktrees/source_fingerprints/card_attestations`, blob, `s_sources/s_attestation_sources/s_generations/s_heads/s_cards` 및 lexical/vector 파생 데이터 | `sync/product_sync_worker._publish_schema3_view/_publish_changed_view`, `view_ingest.classify_cards/ingest_members/manifest_sources` → `store/application/view_sync.put_source_fingerprints`, `store/view/view_rows._rows_prepare/_rows_publish` | `read_view_baseline`, `store/view/view_reader`, vector 탐색, `recall/selected_recall`, dry run, lifecycle의 coverage 조회, intake discovery·UI |
| 발견/원문 스냅샷 커서와 compile intent 파일, lifecycle 요청·census·coverage·유지 위치, runtime wake | `sync/view_ingest.prepare_raw_cursor`와 `product_sync_worker._after_sync`의 intake discovery, `verify/wiki_verify_worker._write_compile_intent`, `wiki/workspace/lifecycle_requests.request/claim/ack/release` 및 `lifecycle/wiki_source_retire`의 scan writer, compile/lifecycle → runtime wake enqueue | `sync/compile_intents.consume`, `wiki/intake`의 discovery와 tombstone, `lifecycle/census_progress.lifecycle_census`, compile idle 및 `product_sync_worker._has_open_wiki_work`, runtime dispatch·ACK. `*-wiki-held.json`은 `wiki_source_retire._log_held_change`의 표시 중복 방지다. |
| 1.x 원장 파일 및 숨김 교체 파일 | 1.x 출시 writer. N/T는 `migrate`로 가져온 뒤 정리한다. | `pipeline/migrate.migrate_from_v1` + `verify/review_queue.v1_reviews` + `verify/verdict_proof.v1_verdicts`. H15는 현재/T owner의 이관 결과를 입력으로 삼는다. |

추가 영속 쓰기는 기존 `publish_txns`의 단계와 목적, 생애에 묶인 이미지 전이·정산 증거, 조건부 재개 행, view별 검색 적격성 증거, 마이그레이션 완료 마커다. 새 phase의 유일한 writer는 compile 또는 sync owner이고 UI는 읽기만 한다. 열린 intent와 유료 판정 보호 행은 보존 정리보다 우선한다. 빨리 끝난 intent·지표는 정리할 수 있지만 동일 입력을 다시 열지 않게 하는 증거는 그 논리 생애에 남긴다.

## 시험 계획

`case_id`는 표 칸 ID이고, 한 칸에 나열된 하위 경계도 별도 subtest로 돈다. 아래 함수명은 구현 때 추가하거나 확장하는 시험 이름이다. 실제 파일은 표에 있는 runner의 tier에서 발견돼야 한다. 제품 진입점과 원장 writer는 그대로 호출하고 Git 명령·파일 연산 뒤의 중단점, 가짜 provider와 시간·장치 관측만 제어한다.

| 칸 | 시험 이름 및 seed writer | runner |
|---|---|---|
| H01–H08, H13–H15 | `test_wiki_ledger_review_history[case_id,writer]`. compile 생성/교체/부활과 verify 처리, dedup keeper 전이, 실제 retention으로 seed를 쓴다. H13은 T의 실제 유료 경계 직후 응답 확정 전 중단과 keeper 전이를 이용해 부족한 증거 상태를 찾는다. 도달할 수 없는 조합은 writer 불변과 경계를 시험에서 증명한다. H15의 1.x 선행 입력도 `tagged_v1_same_second_and_pending.py` 계열로 1.x writer가 쓴다. UI outcome과 다음 worker reload 카운트를 함께 단정한다. | `memvane/wiki/compile/tests/run.test.mjs` |
| H09–H12, P10 | `test_wiki_ledger_deleted_generations[case_id,writer]`. dedup resolver, 삭제/retirement/휴지통 제품 진입, 수동 unlink와 실제 Git·원문 edit를 통해 작업을 만든다. 기록된 삭제 영수증과 archive, 두 세대의 보호 판정을 확인한다. | `memvane/wiki/lifecycle/tests/run.test.mjs` |
| P01–P08, P13 | `test_wiki_ledger_publish_and_verify_resume[case_id,writer]`. first/revive publish, verify worker, 실제 queue/intent/paid attempt writer. `.tmp` 앞뒤에서 subprocess를 중단하고 새 프로세스로 연다. | `memvane/wiki/compile/tests/run-cells.test.mjs` |
| P09 | `test_wiki_ledger_dedup_resume[P09,writer]`. reviewed merge workflow로 실제 checkpoint와 보관본 생성. | `memvane/wiki/dedup/tests/run.test.mjs` |
| P11 | `test_wiki_ledger_promote_before_prune[P11,writer]`. verify terminal 및 audit writer 후 시계 주입으로 실제 retention을 실행한다. 트랜잭션 안에서 중단한 결과와 커밋 후 결과를 공통 조회로 검사한다. | `memvane/wiki/pipeline/tests/run.test.mjs` |
| P12, S01–S09 | `test_wiki_ledger_supersession_recovery[case_id,writer]`. intake enqueue → worker의 실제 frozen/supersession/verify writer. `test_superseded_revision.py`, `tagged_frozen_upgrade.py`의 실행 방식을 따른다. S01 가드 경계의 아래/정확히 절반/초과를 별도 subtest로 둔다. 직전 writer로 실제 hold를 만들고 새 owner가 resume한다. | `memvane/wiki/compile/tests/run-receipts.test.mjs` |
| B01–B10 | `test_wiki_ledger_branch_view_publication[case_id,writer]`. 실제 worktree와 view sync를 거쳐 head, lexical/vector/Selector 후보, recall 결과를 대조한다. 동등 OID의 symbolic HEAD 변경, 다른 view 보존, 정상적인 부재 복원을 같이 확인한다. | `memvane/sync/tests/run.test.mjs` |
| B11 | `test_wiki_ledger_retire_fence[B11,writer]`. `retire_deleted_source`의 실제 두 경계에 Git·원문 변화를 삽입한다. 시도한 보관과 확정 삭제를 구별한다. | `memvane/wiki/lifecycle/tests/run.test.mjs` |
| D01–D08 | `test_wiki_ledger_image_recovery[case_id,writer]`. 실제 compile/verify publish와 dedup/retire writer, Git checkout 이후 owner 재개. SHA·inode·blob·원문 receipt, `drift`와 `uncertain` 수, 다음 pass 추가 비용 및 stale 수를 함께 단정한다. | `memvane/wiki/compile/tests/run-receipts.test.mjs` |

태그 fixture는 `git archive v1.1.17`로 임시 디렉터리에 소스만 풀고 별도 Python에서 정확한 import 경로와 태그 commit을 확인한다. 같은 fixture HOME에서 태그 프로세스는 행·파일을 커밋/닫고 종료한다. crash 사례는 표의 경계에서 프로세스를 중단하고 다음 프로세스가 제품 API로 복구한다. 직접 SQL 삽입, fixture에 손으로 기록한 판정·generation row로 대체하지 않는다. 시각 고정은 실제 writer의 시계 주입, `st_dev` 변화는 읽기 관측 경계 주입으로 재현한다. 경로 경합 fixture는 실제 Git ref/index 명령을 stage와 publish 사이에 동기화한다. 마감은 개수와 상태로 단정한다. 시스템 3.9와 3.13은 해당 runner의 모듈을 guard로 각각 실행한다.

## live 합격 관측

승인된 격리 smoke fixture에서만 실행한다. 실제 ledger/카드 운영 데이터를 읽지 않는다. 측정 키는 제품 로그의 checkout·branch·view generation과 작업의 source revision·publication origin·txn/job ID다. 원문 본문이나 인증 값을 진단에 싣지 않는다.

- 브랜치 사례는 RQA-WIKI-02 삭제 단계에 A/B를 추가한다. 원문이 없는 A의 새 head에서 대상 카드의 eligible, 검색 후보 및 주입은 각각 0이다. B의 head·활성 카드·보관 수가 유지되고, B를 다시 열거나 A에 동일 revision을 복원하면 실제 주입을 확인한다. recall 최종 필터로만 사라진 결과는 후보 제외의 증거로 세지 않는다.
- 이력은 제품 생성·업데이트·dedup·삭제를 거쳐 보존 정리 전후의 UI 이유와 reload 카운트를 대조한다. 현재 writer만 사용한 경로에서 `legacy_history_unverified`는 0이다. T 입력으로 이어 쓴 유료 verdict와 archive 수는 재개 전후 동일하다.
- 강등은 `held_ratio` 및 `held_truncated`별 후보·강등·검수 개시·저장 verdict·재게시·삭제 영수증을 같은 origin과 revision으로 연결한다. 한 정상 보류 작업의 유료 검수는 1회 이하다. 판정을 낼 수 없는 종료는 사유와 `generated`를 확인한다. 옛 revision을 인용한 `verified`는 0이다.
- 불일치는 Git으로 카드 파일을 되돌려 재현한다. 안정 상태에서 `drift` 1, 강제 경합 상태에서는 `uncertain`만 증가한다. 정산 pass의 `drift` 미해결 수, 같은 입력의 새 활성 보류, 옛 revision을 인용한 카드, 재호출이 각각 0이다. 검수·추출 호출 수는 모델 경계의 attempted/succeeded와 원장 정산을 대조한다.
- PASS는 목표 head, durable 상태, 호출 수, 다음 동일 입력 pass를 모두 관측했을 때 기록한다. 증거가 관측 기대와 다르면 FAIL이다. 환경 또는 권한으로 fixture나 호출 경계 관측이 불가능하면 BLOCKED다.

독립 리뷰는 네 항목의 공통 판정, T 입력을 만드는 실제 writer, 경합 전후 증거 및 멱등화·비용을 이 표의 칸 단위로 확인한다. 사용자가 결정할 선택지와 리뷰 지적을 반영해 확정한 뒤 구현한다.
