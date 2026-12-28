# MemVane 대시보드와 전역 Selector 요구사항

이 문서는 Overview, Runtime, Wiki에서 접수한 요청의 범위와 완료 기준을 정의한다. 현재 동작의 기준은 MemVane 1.1.12이다.

## Overview

| 피드백 | 요구사항 | 완료 기준 |
| --- | --- | --- |
| `cmt_f8ea4d8c8b8c` | 색인 동기화의 역할을 표시한다. | 선택한 설치의 원문과 위키의 생성·수정·삭제를 반영하는 백그라운드 색인 동기화를 예약한다는 설명을 확인할 수 있다. 요청이 접수되면 예약 상태를 표시한다. |
| `cmt_f8ea4d8c8b8c` | 제외 경로 `skipPaths`의 조회·변경을 전용 스킬로 제공한다. | 선택한 프로젝트의 제외 경로를 조회·추가·삭제할 수 있다. 다른 설정 키를 보존한다. 변경 사항은 후속 색인 동기화에 반영한다. |
| `cmt_f8ea4d8c8b8c` | 상세 진단을 디버깅 기간 동안 기본으로 켠다. 프로젝트 영역의 진단 체크박스는 제거한다. | 별도의 진단 설정이 없는 온보딩 프로젝트에서 상세 진단이 설치별 로컬 로그에 기록된다. 사유 코드와 상세 진단을 오류 영역에서 읽을 수 있다. |
| `cmt_f8ea4d8c8b8c` | 왼쪽 프로젝트 트리의 행 오른쪽에서 프로젝트 설정을 해제한다. | 해제할 프로젝트 이름과 범위를 확인한 뒤에만 MemVane 연결을 해제한다. 확인 대화상자에서 취소하면 아무 변경도 발생하지 않는다. 프로젝트 파일과 기존 색인은 보존한다. |
| `cmt_0417f6aacc8e` | 왼쪽 프로젝트 트리 행 오른쪽의 텍스트 버튼을 접근 가능한 `···` 프로젝트 작업 메뉴로 통합하고, Overview의 중복 작업 버튼은 상태·설명으로 대체한다. | 각 `ready` main 프로젝트 행 오른쪽에 `···` 메뉴 트리거(`aria-haspopup="menu"`, `aria-expanded`, `aria-controls`)를 둔다. 메뉴 항목은 **색인 동기화 요청**과 **프로젝트 설정 해제**로 구성한다. Overview에는 중복 동기화 버튼을 두지 않는다. 마지막 색인 게시 시각은 항상 보이고, 자동 동기화와 트리 메뉴 안내는 「설명」을 펼치면 보인다. 키보드(`Enter`/`Space`/`ArrowDown`/`ArrowUp`/`Home`/`End`/`Escape`·`Tab`), 외부 클릭 닫힘, `Escape` 시 트리거 포커스 복귀, 단일 메뉴 열림, 프로젝트별 스코프를 보장한다. |
| `cmt_bd6a874523f3` | 최근 오류에 코드 목록과 설명을 추가한다. 원인이 비어 있는 이벤트는 발생 지점에서 보강한다. | 코드의 의미와 다음 확인 위치를 확인할 수 있다. 알려진 작업과 보류 원인은 로그에 고정 코드 및 관측 가능한 상태로 기록한다. 당시 원인이 기록되지 않은 기존 이벤트는 그 사실을 표시한다. |
| `cmt_af1c20d84609` | 프로젝트와 워크트리 현황에서 SLO의 `over` 기준을 명시한다. | 최근 24시간의 설치별 **기준 초과** 판정을 표시하고, 초과한 지표와 계산에 사용한 실제 기준값을 볼 수 있다. |

### 프로젝트 메뉴와 색인 동기화 의미

- 일반 파일 편집 후 색인 동기화와 위키 유지보수는 백그라운드에서 자동으로 실행된다.
- 프로젝트 트리 `···` 메뉴의 **색인 동기화 요청**은 사용자가 요청한 즉시 예약 기능이며 자동 위키 운영의 선행 조건이 아니다.
- 요청은 해당 설치의 `main` 체크아웃을 기준으로 `laya-sync` wake를 예약한다. `main`과 연결 worktree view에 해당 범위의 원문·위키 변경을 반영하는 스캔이며, UI는 **예약 등록**(`queued`)과 **실제 게시 완료**(마지막 `wake.sync` 시각 갱신)를 구분해 표시한다.
- **프로젝트 설정 해제**는 기존 이름·프로젝트 경로·상태 경로 확인 모달을 거치며 취소 시 무변경, 승인 시 작업 폴더와 기존 색인을 보존한다.
- 상세 진단은 예외 메시지와 프로세스 stderr를 포함할 수 있다. 유효한 프로젝트 설정에서 생략값은 켜짐이며 명시적인 `diagnostics.enabled: false`만 끈다.

## Runtime

| 피드백 | 요구사항 | 완료 기준 |
| --- | --- | --- |
| `cmt_9ea73e1140a0` | 로컬 계정의 프로젝트들이 Selector 모델 하나를 사용한다. | 학습을 사용하는 프로젝트의 유효한 후보 학습 사례를 모아 만든 활성 모델 하나를 각 프로젝트가 읽는다. Recall 시에는 요청 프로젝트의 카드만 후보로 사용한다. |
| `cmt_9ea73e1140a0` | 새 학습용 정답 사례가 1건 이상이면 몇 시간 간격으로 유휴 상태를 확인하고 학습한다. | 사례가 없으면 반복 학습하지 않는다. 유휴 및 자원 조건을 만족하면 전역 학습을 실행한다. 최초 구현의 점검 간격은 3시간으로 잡는다. |
| `cmt_9ea73e1140a0` | 학습이 끝난 모델을 바로 교체하고 모델명 뒤에 학습 날짜를 붙인다. | 새 artifact가 정상적으로 로드되는 것을 확인한 직후 전역 활성 모델을 전환한다. 활성 모델명 뒤에 학습 완료 날짜를 표시한다. 저장이나 로드에 실패하면 기존 모델로 계속 응답한다. |
| `cmt_5442c830b516` | 기존 화면의 100건 기준을 설명한다. | 현재 기본 프로젝트 정책에서 100건은 유효한 학습 사례 기준이며, 모델 교체에는 별도 평가 기준이 있음을 표시한다. 전역 정책 화면에는 1건·유휴·점검 주기를 표시한다. |
| `cmt_028403847bc9` | 대시보드의 읽기 전용 안전 스위치를 제거한다. | 설치된 대시보드에서 별도 설정을 변경하지 않고 설정과 작업 제어를 사용할 수 있다. 프로젝트 연결 해제처럼 확인이 필요한 동작은 대상과 영향을 확인한다. |
| `cmt_b6b445a99385` | Runtime의 프로젝트 학습 카드에서 수동 **무결성 점검 실행** 버튼과 전용 UI 호출·로딩·결과 표시를 제거하고, 공용 모델 경로 카드의 제목과 Teacher/라벨링 표현을 실제 집계에 맞게 다듬는다. | 일반 대시보드(공용·프로젝트 전용 Selector 카드 공통)에 **무결성 점검 실행** 버튼과 `POST /api/installs/<id>/learning/check` 호출 경로를 두지 않는다. 페이지 진입·주기 새로고침은 `GET /api/installs/<id>/learning` 읽기 전용 경량 경로(`check_invariants=False`)만 사용한다. 진단용 `POST /api/installs/<id>/learning/check` API·개발 도구 호환성과 학습 수집·평가·자동 실행 계약은 유지한다. 공용 모델 경로 카드 제목은 **학습용 편집 사례**로 표시하고, 해당 카드의 Teacher/라벨링은 **정답 판정** 중심으로 설명하며 실제 집계 의미와 공용/프로젝트 전용 scope 차이를 유지한다. |

현행 공유 학습은 전역 활성 포인터를 통해 여러 프로젝트의 사례를 통합 학습하고, 교체 직전 기여 프로젝트의 유효성을 확인한다. 학습 완료 시각을 기록하고 대시보드의 로컬 시간대로 날짜를 표시한다.

## Wiki

위키 카드는 정책상 기계 전용이며 사람은 편집하지 않는다([공통 개발 규칙](dev/contexts/working-rules.md)). 아래 표의 사람 편집·수동 블록 보존 항목은 현재 코드의 기존 동작 기록이며 새 설계의 계약이 아니다.

| 피드백 | 요구사항·질문 | 현재 동작과 화면 기준 |
| --- | --- | --- |
| `cmt_a927f4c71b4f` | 700토큰을 넘으면 Recall에 어떤 영향이 있고 자동 분할되는가? | 700토큰은 Selector의 카드 본문 목표다. 예산을 넘으면 Selector는 본문 앞부분으로 채점할 수 있다. 카드 생성·갱신 때 분할을 한 차례 요청하며, 남아 있는 긴 카드는 자동으로 소급 분할하지 않는다. 임베딩 색인의 분할은 별도 단계에서 처리한다. |
| `cmt_9bcc9c921339` | 검수 이력이 없는 카드가 검수 큐에서 순서대로 처리되는가? | 새 기계 카드의 정상 생성 경로는 게시 전에 검수 작업을 기록한다. 열린 작업이 없고 아직 대기열 등록 전인 카드는 화면에서 **대기열 등록 전**으로 구분해 **검수 대기**로 오인하지 않게 하며, 다음 자동 유지보수 주기에서 적격 여부를 확인해 대기열에 올린다. |
| `cmt_b34ee7f262be` | 위키 카드 생성·검수·재검수·재추출·중복 정리·1.x 이관은 전부 자동이며 UI에서 수동 실행 버튼을 제거한다. | Wiki 원장 요약, `generated` 카드 요약, 카드 상세, 1.x 이관 알림에 수동 실행 버튼과 클릭형 상태 배지를 두지 않는다. 툴바의 조회 필터와 검색만 유지한다. 대기·처리 중·완료·정상 게시 보류(`publishHeld`, 검수 완료·기록 불일치와 구분)·보류/실패(사유 포함)·중복 처리·**보관 후 카드 삭제(코드상 retire) 완료**(`retiredCount`, 보관 스캔 후 단일 원장 스냅샷으로 디렉터리 영속성까지 확정된 완료 영수증만 집계하며 파일 부재 단독 추정을 하지 않고 별도 색인 동기화와 구분)·**카드 보관본(삭제 미확정)**(`retiredUnconfirmedCount`, 미확정 영수증·대기 intent·롤백·영수증 없는 이전 보관본 등 0 초과 시 별도 표시)을 실제 큐/원장으로 표시한다. 완료·보관 개수는 처리 현황의 펼침 안에 두고, 게시 보류는 정상 상태라 무채색으로 적는다. 대시보드를 닫아도 백그라운드에서 계속 처리된다. 기존 내부 API/CLI 호환 경로는 외부 호출 호환용으로만 유지하고 정상 UI·자동 worker는 호출하지 않는다. |
| `cmt_1b69196b2823` | 검수 이력이 없는 기계 소유 `generated` 카드와 1.x 미완료 작업은 자동으로 처리하되, 동일 카드·원문 revision의 중복 유료 검수를 막는다. | 최종 판정(`pass`/`fail`/`inconclusive`/`invalid_verdict`/`invalid_extractor_json`)과 검수 중 원문 변경(`stale_revision`)으로 게시가 보류된 유료 판정은 `(targetPath, cardSha256, canonical sourceRevisions)` 증명 해시(`verify_verdict`)로 보존되며 30일 작업 보존 정리 전 승격을 거쳐 정리 이후에도 중복 유료 호출을 막는다. 검수 중 `pass`가 보류된 카드(`result=publish_held`)는 UI 목록·상세·요약 집계(`publishHeld`)에서 정상 **게시 보류**로 표시해 검수 완료·기록 불일치(`verdictPassedMismatch`)와 구분하며, 원문이 다시 일치할 때만 이전 유료 판정을 재사용해 무과금으로 게시(`resume_pass_publish`)하고 변경된 원문이 유지되는 동안은 반복 적재·과금하지 않는다. `dropped/requeue_exhausted` 재시도 한도 초과 중단도 같은 증명 해시에 중단 상태로 보존해 보존 정리 뒤 재적재로 cap이 무력화되지 않게 하며, 판정 완료(`reviewed`)와 중단(`halted`)을 구분한다. `source_folder_excluded`·일시 장애 같은 비판정 사유는 완료 처리하지 않아 조건이 바뀌거나 회복되면 자동 흐름이 재개된다. `card_generations` 보존 정리는 실 게시 행(`publish:*`/`v1-manifest:*`)과 replacement enqueue 이력을 별도 파티션으로 유지해 반복 교체가 게시 증거를 밀어내지 않으며, `verify.enabled=False`로 생성한 현재 writer 카드는 게시 트랜잭션에 `reviewState='unreviewed_disabled'`를 원자적으로 기록해 재활성화 시 `이전 이력 미확인`으로 오분류하지 않고 1회 검수한다. 1.x/이전 2.0 카드에서 `verify_jobs`가 만료됐더라도 일치하는 `verify_jobs._verdict`와 남은 `verify_log`·`card_image`/`card_generations` 증거로 신뢰할 수 있는 판정을 먼저 회수하고, 모든 검수 기록이 소실돼 미검수를 증명할 수 없는 과거 동일 revision은 `이전 이력 미확인`(`legacy_history_unverified`)으로 보존해 재과금하지 않는다. `path`·`status`·`mtime`·나이 단독으로 판정을 연결하지 않는다. 1.x 이관 시 이미지 증명과 원문 freshness 판단을 분리해 엔진 일시 불가 행·일시적 원문 읽기/스냅샷 불가(`UNKNOWN`→`source_unknown`) 교체 행과 미완료 교체 이미지(`pending_blob`)·동일 초 미선점 큐를 모두 내구 보존하고 원문·엔진 회복 시 자동 재개하며, 명시적 `jobKind='review'`·`cardSha256`·`sourceRevisionsDigest`가 있는 1.x `verify-log.jsonl` 최종 판정만 확정 이관하고 증거가 불완전한 과거 판정은 `이전 이력 미확인`으로 보존해 수동 편집본 오귀속을 막는다. `mtime`만 바뀐 경우는 재검수하지 않으며, 원문 내용이 바뀐 경우에만 자동 재생성 후 새 revision 검수로 이어진다. |
| `cmt_282d452e1cc3` | 검수할 수 없는 기계 생성 카드는 복구본과 사유를 남기고 활성 위키·색인에서 자동 삭제된다. | 순수 기계 소유(`auto_writable_text(..., automatic_source=True)` 및 strict `card_image_matches`), `main` checkout, git history 작업 없음, branch lineage 안전성, 대량 삭제 가드, 카드·위키 잠금 아래 archive 전·후 원문 부재·Git lineage·최신 `skipPaths` 경계·카드 `(inode, 전체 바이트)` identity 재검증을 모두 통과하고 재검수와 원문 재생성이 모두 영구 불가능하며 인용 원문의 영구 부재가 증명된 `generated` 카드만 `retire_card(..., strict_ownership=True)`로 `.memvane/compile/retired-wiki/`에 복구본과 사유를 남기고 2단계 영수증(`retirement.intents.v1`→미확정 `retirement.receipts.v1`→임시 파일 삭제·디렉터리 `fsync` 후 확정)과 안전한 detach·롤백(`rename_noreplace`)으로 활성 위키에서 제거한 뒤 별도 색인 동기화(`laya-sync`)를 요청한다. 살아 있는 적격 원문이 있으면 먼저 재생성 경로에 연결한다. 파일 원문 기록이 없어 원문 부재와 기계 소유를 확정할 수 없는 `UNPROVEN` 레거시 카드, 사람 편집, 수동 보존 블록, `sources`/`sourceRevisions`(파손 포함)/`sourceSpans` 중 하나라도 `skipPaths`에 걸린 카드·혼합 원문, 소유권 미증명, 포맷 파손만 있고 원문 부재가 미증명인 카드, archive·detach 중 원문 재등장·HEAD 이동·외부 편집·일시 오류·불완전 관측, `fail`/`inconclusive` 판정 카드는 보존한다. 디렉터리 동기화 확정 전 삭제는 `state='unconfirmed'` 영수증과 intent로 기록해 재시작 시 회복하며, 대시보드 `retiredCount`(삭제 완료)는 보관 스캔 이후 단일 원장 스냅샷으로 확인한 확정 영수증만 집계하고 파일 부재 단독으로 완료를 추정하지 않으며, 미확정 영수증·대기 intent·롤백·영수증 없는 이전 보관 복구본은 `retiredUnconfirmedCount`로 분리 표시하고 활성 위키 제거 확정과 별도 색인 반영을 구분해 안내한다. lifecycle 요청은 claim과 완료 ack를 분리하고, census·삭제·백필 중 중단이나 cap·보류 잔여 진행은 `laya-compile` wake와 지수 백오프로 재시작 후 자동 복구된다. |
| `cmt_be0dcf2906f0` | 중복 후보 자동 판정·병합이 staged/idle/backoff 상태에서 멈추지 않고 재개되며 실제 상태를 화면에 표시한다. | `dedup_pairs`에 대기 행이 남아 있으면 새 lifecycle 요청이 없어도 자동 재개하며, `coalesced` 상태의 지연 요청(`delay > 0`)도 `laya-compile` wake를 예약한다. 중복 판정 결론(`skip`/`merge`)과 진행 단계를 `dedup_pairs.payload_json["_review"]` 체크포인트에 카드 스냅샷 증거·route 범위와 함께 영속 보존하며, 체크포인트 쓰기가 실패하면 keeper 게시와 loser 정리 전에 즉시 멈춘다. 자동 판정은 호출 전에 쌍의 `judgeAttempts`와 `judgeDue`를 저장한다. 예약 실패 시 호출하지 않고 판정 저장 시 예약을 지운다. 중단 시 예약이 남으며 판정 쓰기 실패에는 `dedup_judge` 전역 식힘도 적용한다. `verdict_recorded`·`keeper_publishing`이 저장된 뒤 중단되면 재시작 시 추가 유료 판정·이중 게시 없이 멱등 정산한다. 유사도만으로 삭제하지 않고 보존 카드에 고유 내용·출처·별칭을 게시한 뒤 복구 경로로 정리한다. `distinct`/`unclear`/보호 판정은 본문 변경 전까지 재호출을 억제하고, 영구 스냅샷 불가 카드는 무한 재시도 없이 정리하며 일시 오류만 백오프 재시도한다. Wiki 화면에 중복 후보 대기·검토 중·병합 완료·중복 아님/보존·식힘 보류 상태를 표시한다. |

### 위키 상태별 자동 처리 · 유료 중복 방지 · 삭제 기준표

| 카드·큐 상태 | 자동 처리 동작 | 유료 호출 여부 | 삭제·보존 규칙 |
| --- | --- | --- | --- |
| 신규 적격 원문 | 기존 sync/compile 경로로 `generated` 카드 생성 + `(card, sourceRevisions)` review 행 1건 등록 → 자동 검수 | 1회 추출 + 1회 검수 | `pass` 시 `verified` 승격 |
| 현재 writer `verify.enabled=False` 생성 후 재활성화 | 게시 트랜잭션의 `reviewState='unreviewed_disabled'`로 신규 미검수 식별 → 재활성화 시 1회 자동 적재·검수 | 재활성화 시 1회(이후 0회) | `이전 이력 미확인`으로 오분류하지 않음 |
| 미검수 기계 소유 fresh `generated` 카드(열린 작업 없음) | `reconcile_unreviewed`가 revision당 review 행 1건 자동 등록(이미 열린 행 재사용, `skipPaths` 제외) | 1회 검수 | 열린 작업 전까지 UI는 **대기열 등록 전**으로 표시 |
| 1.x 미완료 큐 + `verify-log.jsonl` | 다음 자동 sync/compile 기회에 `migrate_from_v1` 자동 이관; 이미지 증명과 원문 freshness 판단을 분리해 엔진 일시 불가 행·원문 일시 읽기 불가(`UNKNOWN`→`source_unknown`) 행·`pending_blob` 교체 이미지·동일 초 미선점 행 내구 보존 후 회복 시 자동 재개; 명시적 `jobKind='review'`+`cardSha256`+`sourceRevisionsDigest` 판정만 확정 이관, 불완전 증거는 `이전 이력 미확인` 보존 | 미완료만 1회, 증명된 판정·불완전 이력은 0회 | path·status 단독 연결 및 수동 편집본 오귀속 금지 |
| 검수 중 원문 변경(`stale_revision`, A→B / A→B→A) | 유료 판정을 `verify_verdict`에 즉시 보존; B 유지 중 반복 적재·과금 없으며 UI 목록·상세·요약(`publishHeld`)에 정상 **게시 보류**로 표시(기록 불일치와 구분); A 복원 시 `fail`/`inconclusive`는 재검수 생략, 보류된 `pass`(`publish_held`)는 이전 판정 재사용으로 무과금 게시(`resume_pass_publish`) | 최초 1회(A 복원·B 유지 추가 0회) | `fail`/`inconclusive` 보존, `pass`는 A 일치 확인 후 `verified` 승격 |
| 동일 `cardSha256` + 동일 `sourceRevisions`에 최종 판정 존재(`pass`/`fail`/`inconclusive`/unusable) | `verify_verdict` 및 terminal 행으로 재적재·재검수 생략(30일 `prune_terminal` 전 `verify_verdict` 승격 및 `card_generations` 게시 행 별도 보존으로 30일·90일 정리 이후에도 유지) | 0회 | `fail`/`inconclusive`로 카드 삭제 금지 |
| 원문 `mtime`만 변경(내용·크기·sha256 동일) | canonical `sourceRevisions`에서 `mtimeNs` 제외 → 동일 revision으로 판정 유지 | 0회 | 무변경 보존 |
| 원문 바이트 변경(`source_changed`) | 자동 refresh/재생성 후 새 revision 검수; `supersession`은 증명된 `verified`(`verifiedBodyHash`) 구버전만 새 카드 `verified` 통과 + 비율/소유권 가드 충족 시 삭제되며 `generated` 카드는 `REFRESHABLE`로 보존 | 새 revision 1회 | `verified` 구버전은 `retired-wiki/` 보관 후 제거, `generated` 카드는 supersession으로 자동 삭제되지 않음 |
| 이전 버전 검수 이력 만료(동일 revision) | 일치하는 `verify_jobs._verdict`와 남은 `verify_log`·`card_image`/`card_generations` 증거로 판정을 먼저 회수해 `verify_verdict`에 보존하고, 모든 기록이 소실돼 미검수를 증명할 수 없으면 `이전 이력 미확인`으로 보존 | 0회 | 동일 revision 보존, 원문 내용 변경 시 정상 새 revision 검수 |
| dead-claim 재시도 한도 초과(`dropped/requeue_exhausted`) | 자동 재적재 루프를 중단하고 증명 해시(`verify_verdict`, `result=requeue_exhausted`)에 중단 상태를 영속 보존(판정 완료와 구분) | 0회 | 카드 보존(`검수 중단` · `재시도 한도 초과(자동 중단)`), 원문 변경 시 새 revision으로 재개 |
| `skipPaths` 제외 또는 일시 장애(`source_folder_excluded`·식힘·timeout·권한) | 판정 완료로 간주하지 않으며 조건 변경·회복 시 자동 적재·검수 재개 | 회복 시 실행 | 보존(삭제·영구 완료 처리 금지) |
| 깨진/누락 `sourceRevisions` + 살아 있는 적격 비제외 원문 | `REGENERATE_UNVERIFIABLE`로 원문 재생성 큐에 먼저 연결 | 재생성 1회 | 재생성 완료 전 삭제 금지 |
| 깨진/누락 `sourceRevisions` + 인용 원문 영구 부재 증명 + 재생성 영구 불가 + 순수 기계 소유 + main checkout + 잠금 아래 archive 전·후 원문/git/mass-delete/`skipPaths`/identity 재검증 통과 | `UNVERIFIABLE` → `retire_card(..., strict_ownership=True)`로 `retired-wiki/` 보관 + 2단계 영수증(`retirement.intents.v1`→미확정 `retirement.receipts.v1`→임시 파일 삭제·디렉터리 `fsync` 후 확정) + 별도 `laya-sync` 색인 동기화 요청 | 0회 | 활성 위키 파일 제거·영속성 확정 시 `retiredCount` 증가(미확정 디렉터리 동기화는 `retiredUnconfirmedCount`에 남기고 재시작 시 회복), 복구본·사유 보존 |
| 파일 원문 기록 없는 비세션 레거시(`UNPROVEN`) / 사람 편집 / 수동 블록 / `skipPaths`(`sources`·파손 `sourceRevisions`·`sourceSpans`·혼합 원문 포함) / 소유권 미증명 / 포맷 파손 단독 / archive·detach 중 원문 재등장·HEAD 이동·외부 편집 / 불완전 관측·일시 오류 / git 이력 작업 중 / mass-delete 가드 발동 | `UNPROVEN`·`KEEP`·`HELD`·`UNDECIDABLE`, 제외 또는 `rename_noreplace` 롤백·`retirement.aborted.v1` 기록으로 보존 | 0회 | 절대 자동 삭제·덮어쓰기 금지; 남은 복구본·미확정 영수증은 `retiredUnconfirmedCount`로 분리 표시 |
| lifecycle 실행 중단·미완료(claim 후 예외/SIGKILL, cap/deadline/route 보류) | 완료 ack 전 중단·잔여 진행을 유지해 `laya-compile` wake와 지수 백오프로 재시작 후 자동 재개 | 재개 대상만 | 정상 완료 시 `drained`로 후속 wake 0 |
| 중복 후보(`dedup_pairs` staged/idle/backoff 및 중단 복구) | 다음 compile pass에서 자동 재개; `_review` 체크포인트 쓰기 실패 시 keeper 게시·loser 정리 전에 중단하고, 호출 전 예약 실패 시 실행 생략, 판정 미저장 시 쌍별 대기와 판정 쓰기 실패 시 `dedup_judge` 식힘 적용; 체크포인트와 증거·route 범위가 일치하면 skip 종결 또는 `keeper_published` 이후 loser 정리를 추가 판정·이중 게시 없이 멱등 재개; CLI 식힘 시 다음 후보 CLI fallback 후 전부 식힘이면 `engines_cooling` 백오프; 영구 스냅샷 불가는 건너뛰고 종료 | 저장 판정과 증거 일치 시 추가 0회, 미저장 시 최대 3시간 간격으로 재시도 | 유사도 단독 삭제 금지; keeper 게시 후 loser 복구 경로 정리; 사용자 편집·verdict 변경 시 양쪽 보존(`kept_separate`) |

## 확인 방법

- 진단 설정이 없는 프로젝트와 명시적으로 끈 프로젝트의 로그를 격리 테스트에서 비교한다.
- 왼쪽 프로젝트 트리의 `···` 메뉴에서 키보드 탐색, 외부 클릭, `Escape` 포커스 복귀, 단일 메뉴 열림, 프로젝트별 **색인 동기화 요청**(예약 vs 게시 완료 구분)과 **프로젝트 설정 해제**(취소/승인, 파일·색인 보존)를 확인한다. Overview에 중복 동기화 버튼이 없고 「설명」에서 동기화 안내를 읽을 수 있는지 확인한다.
- Wiki 화면(원장 요약, `generated` 상태 바, 카드 목록, 카드 상세, 1.x 이관 알림)에 수동 실행 버튼과 클릭형 상태 배지가 없고, 대기열 등록 전/대기/처리 중/보류·사유/실패/판정 유보/중복 처리/보관됨 상태가 실제 원장과 일치하는지 확인한다.
- 합성 fixture와 stub 엔진으로 미검수 자동 적재, 30일 retention 이후 유료 중복 방지, `mtime` 전용 변경, 1.x 동일 초 큐 및 증명 기반 판정 이관, 검수 불가 카드의 재생성 우선·엄격 삭제·사람 편집 보호, 중복 후보 staged/cooling/coalesced 재개를 검증한다.
- 실제 이벤트 writer로 사유 코드가 있는 작업과 SLO 기준이 넘는 표본을 만들고, Overview의 설명과 관측값을 대조한다.
- Runtime의 공용 모델 경로 카드(**학습용 편집 사례**)와 프로젝트 전용 카드(**학습(Selector) 모니터**) 모두에서 수동 **무결성 점검 실행** 버튼과 `POST /api/installs/<id>/learning/check` 호출이 없음을 확인하고, 일반 `GET /api/installs/<id>/learning`이 경량 읽기 전용(`check_invariants=False`)으로 유지되며 진단용 `POST /api/installs/<id>/learning/check` API 계약이 보존됨을 확인한다.
- 서로 다른 두 프로젝트의 실제 writer가 만든 학습 사례로 전역 작업 하나와 모델 전환을 확인한다.
