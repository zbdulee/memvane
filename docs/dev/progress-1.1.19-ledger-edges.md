# 1.1.19 위키 원장의 남은 경계 설계

범위는 [ROADMAP](../ROADMAP.md#위키-카드-생애-원장의-남은-경계)의 다섯 항목이다. [1.1.18 위키 원장 설계](progress-1.1.18-wiki-ledger.md)의 생애·보정 규칙을 확장하고, 그 설계의 커밋 2~4는 다루지 않는다. 기준 코드는 `8d444069`이며 위키 원장 writer는 v1.1.18 태그와 같다. 이 문서는 설계이고 제품 코드는 바꾸지 않은 상태다.

표기: T는 v1.1.17 writer, R은 v1.1.18 writer, N은 이 설계의 writer다. 「호출」은 유료 검수 호출 수다. 슬롯 한도 2는 엔진별 값이며 표는 단일 엔진 기준이다.

## 확인한 현재 동작

합성 fixture와 실제 T·R writer 자식 프로세스로 관측했다. provider 응답은 가짜이고 유료 호출은 없다.

| 관측 | 결과 |
|---|---|
| 환경 재개 job이 유료 진입 뒤 죽기를 반복(T·R writer, 첫 검수 연결 유무 각각) | 재개 job마다 진입 2회 뒤 `dropped/requeue_exhausted`. 다음 pass가 새 job을 넣는다. 환경을 바꾸지 않은 14회차에 진입 10회, 상한 없음 |
| 같은 재개 job이 예약 전에 죽기를 반복 | claim 4회 뒤 `review_no_unreturned_entry`로 정산. 진입 0회, 반복 없음 |
| 재개 job에서 반환 오류 2회 또는 transport 실패 4회 | 둘 다 3회차까지 매번 새 job을 넣는다. 죽지 않아도 같은 반복이 생긴다 |
| T·R의 transport 4회 종결 | 영수증에 `transport.count=4`, `terminal=true`가 있는데 사유는 `review_no_unreturned_entry` |
| T의 미반환 1회 뒤 transport 4회 | T 영수증에서 미반환 계수가 사라져 위와 같은 행이 된다. R은 `unreturnedEntries=1`을 남겨 보정 1건을 만든다 |
| 검수 종결 뒤 32일 시점의 보존 정리, 그다음 재적재 | job과 영수증이 지워진다. R에서 미반환 2건이 있었는데도 `review_no_unreturned_entry` |
| T의 `unpaid_close`와 혼합 영수증 | 반환 오류 영수증 커밋과 job 종결 사이에서 중단해야 만들어진다. 그 사이 중단이 없으면 `dropped/requeue_exhausted`로 닫힌다 |
| `_unsettled_refreshes` 또는 `upgrade_needed`의 sqlite 예외 | busy 보고가 `OperationalError`로 끝난다 |
| `queue_recovered_reviews`의 sqlite 예외 | `supersession.settle` 호출 0회, 검수 보고가 `{}`로 바뀐다 |

환경 재개 반복의 원인은 claim 중단 자체가 아니다. 유료 슬롯을 소진한 종결(`_failed_verification`의 `paid_attempt_stalled`)은 `verify_verdict`를 쓰지 않는다. 그래서 옛 환경 대기 영수증이 남고, `_review_payload_status`가 환경이 다르다는 이유로 매 pass `queue`를 낸다. claim 소진은 `_save_review_verdict`가 환경 없는 행으로 덮어써 반복하지 않는다. 종결 경로마다 쓰기를 더하는 대신 재개가 대기 영수증을 소비하게 한다.

## 공통 규칙

1. **재개권은 하나다.** 환경 재개는 생애와 입력 proof마다 일반 검수 1건을 연다. 그 job이 유료 진입 없이 CLI 부재로 닫히면 재개권을 돌려받는다.
2. **사유는 남은 증거의 집합으로 정한다.** 같은 생애·입력의 종결 job 전체를 보고 가장 강한 증거 하나를 고른다. 사건 순서와 종결 경로는 조건이 아니다.
3. **증거는 그 증거를 읽는 대상과 함께 산다.** 유료 영수증은 job 행이 있는 동안, 생애 증거는 그 생애가 끝날 때까지 남는다.
4. **한 단계의 실패가 다음 단계의 정산을 막지 않는다.** 읽지 못한 상태는 「남은 일 있음」으로 보고한다.

## 1. 환경 재개의 유료 재진입 상한

**표지.** `verify_verdict`와 생애에 묶인 `verify_proof` 행에 `environmentResume: {jobId, environment}`를 둔다. ROADMAP의 `offeredEnvironment`는 이미 `_settlementRetry`와 `verify_recheck`에서 wake 힌트로 쓰이므로 다른 이름을 쓴다. 새 저장소나 kind는 없다.

**쓰기.** `_queue_unsettled`가 `queue` 판정으로 job을 넣는 트랜잭션에서, 같은 proof의 대기 영수증(`engineEnvironment`)이 있으면 그 필드를 지우고 표지를 쓴다. 첫 검수 경로(`initial_unpaid` → `initial_resumed`)도 같은 곳을 지난다. `finish_verify_job`이 CLI 부재로 새 대기 영수증을 쓸 때는 기존 표지를 옮긴다. 표지의 job이 지금 닫는 job이고 `verify_never_entered`가 참이면 표지를 뺀다.

**판정.**

| 영수증 | 관측 환경 | 판정 |
|---|---|---|
| 대기, 표지 없음 | 대기 환경과 같거나 관측 불가 | 대기 |
| 대기, 표지 없음 | 다름 | 일반 검수 1건 재개 |
| 대기, 표지 있음 | 대기 환경과 같거나 관측 불가 | 대기 |
| 대기, 표지 있음 | 다름 | `halted`. 아래 2절의 증거 규칙으로 보정 1건 또는 사유 정산 |
| 소비됨(표지만 있음) | 무관 | 종결 job의 상태를 따른다. `unpaid_close`는 일반 재등록, 나머지는 증거 규칙. 종결 job 행이 없으면 `halted` |

- **범위.** 생애 origin, 입력 proof(카드 SHA와 인용 revision), 재개 job ID다. 환경 해시는 기록이며 판정 키가 아니다. 새 생애나 새 입력은 별도 검수다.
- **두 번째 환경 변경.** 재개 job이 유료 진입 없이 CLI 부재로 닫혔으면 일반 검수 1건을 다시 연다. 유료 진입이 있었으면 일반 검수를 열지 않고, 미반환이 증명될 때 보정 1건만 연다. 정산이 끝난 뒤의 환경 변경은 아무것도 열지 않는다.
- **상한.** 환경 변경 뒤 한 생애·입력의 미반환 진입은 재개 job 2회와 보정 1회다. 환경 해시 수에 비례하지 않는다.
- **환경 해시 집합을 쓰지 않는 이유.** host마다 PATH가 달라 CLI 있음과 없음이 번갈아 관측될 수 있다. 해시 집합은 무과금으로 끝난 정상 환경까지 막거나, CLI 갱신마다 상한을 늘린다.
- **R 행.** 표지가 없는 대기 영수증은 재개권이 남은 것으로 본다. 이미 반복 중이던 카드는 재개 1건을 더 받고 그 뒤 상한 안에 든다. 옛 job payload의 `_engineEnvironment`로 제공 여부를 추정하지 않는다. 최초 자동 적재 job도 같은 필드를 가져 재개 job과 구분되지 않는다.

## 2. 종결 사유

`_closed_unreturned_job`이 (job, 미증명) 대신 원인 하나를 돌려준다. 여러 job의 증거가 다르면 표에서 위에 있는 원인이 이긴다.

| 순위 | 증거 | 결과 |
|---|---|---|
| 1 | 미반환 진입이 1건 이상 증명됨 | 보정 검수 1건 |
| 2 | T 영수증에서 반환 결과가 앞선 진입을 가림 | `review_unreturned_entry_unproved` |
| 3 | 같은 생애·입력의 종결 job 행이 없음 | `review_evidence_expired` (신규) |
| 4 | 종결된 transport 영수증이 있음 | `review_transport_exhausted` (신규) |
| 5 | job과 영수증이 남아 있고 위 증거가 없음 | `review_no_unreturned_entry` |

- `review_transport_exhausted`는 writer를 가리지 않는다. T 행에서는 앞선 미반환 여부를 알 수 없다는 뜻이 함께 있으며 안내 문구에 적는다.
- `review_evidence_expired`를 시계 없이 판정하려고 보존 조건을 바꾼다. `_obsolete_progress`는 `verify:` 영수증을 job 행이 사라진 뒤에만 지운다. 지금은 종결 job이 남아 있어도 영수증을 지울 수 있어, 영수증 부재가 무진입인지 정리인지 구분되지 않는다. `compile:` 영수증의 조건은 유지한다.
- 종결 job이 일부만 정리됐으면 남은 행으로 판정한다. 그때 `review_no_unreturned_entry`는 남은 증거에서 찾지 못했다는 뜻이다.
- R이 job을 남긴 채 영수증을 이미 지운 행은 구분할 수 없어 `review_no_unreturned_entry`로 남는다. 추가 호출은 0이다.
- **증거 없는 `unpaid_close`에는 정산 사유를 두지 않는다.** 이 상태는 정산되지 않고 일반 검수로 다시 등록된다(H14). 사유를 붙여 닫으면 잠시 사라졌다 돌아온 카드가 검수를 잃는다. 원인은 종결 job의 `reason`(`card_missing` 등)에 이미 있다. 그 행이 30일 뒤 정리되면 원인 기록도 사라진다.

정산 트랜잭션은 `verify_log` 감사 행 하나(`result: skipped`, `reason: <사유>`, 판정 없음)를 함께 쓴다. 지금은 정산이 `suppressions`에만 남아 CLI에서 보이지 않는다. `recover_audit_verdict`와 `has_unpaid_skip_audit`는 이 행을 판정이나 무과금 증거로 읽지 않는다.

| 사유 reader | 현재 | 변경 |
|---|---|---|
| `review_reload._review_payload_status` | 알 수 없는 `result`를 `reviewed`로 읽음 | 유지. 새 사유도 재적재 0 |
| `verdict_proof._outcome_from_verdict` → `match_verify_outcome` | `result`를 그대로 전달. job 행이 없으면 `done/<사유>` | 유지 |
| `ui/wiki_generated_summary._is_halted_outcome` | `review_*`를 모름. job 행이 있는 30일은 중단, 그 뒤와 `unpaid_close`는 재검수 가능으로 집계 | 정산 사유 묶음을 중단으로 집계 |
| `ui/wiki_actions._bulk_match`, `_history_gap` | 사유를 구분하지 않음 | 유지. 수동 재검수는 계속 가능 |
| `ui/src/components/WikiCardActions.tsx`의 `DEFERRED_REASON_LABELS`, `isHaltedVerify`, `statusGuidance`, `formatOutcomeResult` | `review_*` 문구가 없어 코드가 그대로 보임 | 네 정산 사유와 `review_recovery_interrupted`의 문구 추가, `ui/dist` 재생성 |
| `lifecycle._needs_auto_verify_or_publish`, `product_sync_worker._publish_held_card_resumable` | `publish_held`만 구분 | 유지 |
| CLI `wiki-ledger verify-log`, `audit` | 정산이 보이지 않음 | 위 감사 행으로 표시 |
| 설치 이벤트 로그 `compile.verify_pass` | 오류만 기록 | 사유를 싣지 않음 |
| `pipeline/README.md`, `verify/README.md`, `docs/release.md` | 사유 목록과 알려진 한계 | 구현과 함께 갱신 |

## 3. 보존 행과 옛 생애 영수증의 회수

**생애 종료**는 다음 둘 중 하나이고, 행이 `TERMINAL_RETENTION_NS`보다 오래됐을 때 회수한다.

- **교체.** 같은 경로에 증명된 live 카드가 있다. 현재 파일의 SHA와 inode가 `card_image`와 같고, `card_lineage`의 origin이 행의 origin과 다르며, 열린 intent와 열린 검수 job이 없다.
- **부재.** `settle_absent_proofs`의 기존 증명이 성립한다. 모든 checkout, index, ref에 경로가 없고 복원 가능한 보관본과 열린 intent가 없다.

| 행 | 교체 | 부재 | 유료 경로가 열리지 않는 근거 |
|---|---|---|---|
| `card_image_transition` | 회수 | 회수 | 제품 reader는 `repin_image`의 같은 txn 중복 확인뿐이다. 유료 판정은 읽지 않는다 |
| `review_recovery` | 회수 | 회수 | 현재 생애의 origin으로만 조회한다. 끝난 origin은 다시 현재가 되지 않는다. 새 게시는 `publish:<txn>`을 쓰고, `retained:<경로>`는 업그레이드 변환에서만 생긴다 |
| `card_lineage` | 해당 없음(경로당 한 행을 새 생애가 덮음) | 회수 | 같은 바이트가 돌아와도 inode가 달라 기계 소유로 증명되지 않는다. 같은 증명으로 이미 `verify_verdict`를 지우고 있어 노출이 늘지 않는다 |
| `verify_proof` | 기존 조건 유지 | 기존 조건 유지 | 변경 없음 |
| `permanent_deletion` | 정산 | 기존 조건으로 정산 | 아래 참조 |

- 현재 생애의 행은 `retained:` origin이라도 회수하지 않는다. LINEAGE를 지우면 `ambiguous` 생애의 보정 이력이 끊겨 검수가 다시 열린다.
- 복원 가능한 보관본이 있는 경로는 교체로도 `permanent_deletion`을 정산하지 않는다. 기존 `prove`의 조건이다.
- 교체로 정산하는 `permanent_deletion`은 옛 origin의 판정·전이·보정만 지운다. 원문 부재를 증명하지 않았으므로 `supersession` 행은 건드리지 않는다. 그 행은 기존 보존 조건을 따른다.
- `_settle_permanent_deletion`의 job 가드는 같은 경로의 모든 job 대신, `_publishOrigin`이 옛 origin이거나 없는 job만 본다. 새 생애의 job은 새 origin을 가져 옛 판정을 승격시키지 않는다.
- 정산한 `permanent_deletion` 행은 `settled: true`로 남기지 않고 같은 트랜잭션에서 지운다. 이 표시를 읽는 판정이 없다. R이 남긴 `settled: true` 행은 보존 기한 뒤 지운다.
- 정리 위치는 기존 두 커서(`suppression_batch`, `prune_absent_progress`)다. 새 커서와 새 저장소는 없다.
- 살아 있는 생애의 TRANSITION은 게시마다 한 행씩 늘어난다. 1.1.18 설계 커밋 2의 view 증거가 이 행을 읽을 예정이라 여기서 줄이지 않는다.

## 4. sqlite 예외

- **busy 보고.** `_print_busy_report`가 큐, 미정산 refresh, 업그레이드 확인을 한 번에 감싼다. `(OSError, ValueError, sqlite3.Error)`면 `busy: true`와 `wakeAfterSeconds: 30`을 낸다. 확인하지 못한 업그레이드는 `upgrade_owner_active`로 보고하지 않는다. 원장 쓰기와 유료 호출은 0이다.
- **검수 pass.** `_run_verify_pass`의 `verify.run`, `queue_recovered_reviews`, `supersession.settle`을 각각 격리한다. 실패한 단계마다 기존 `compile.verify_pass` 오류 이벤트 한 줄을 남기고 다음 단계로 간다. `verify.run`이 돌려준 보고는 뒤 단계의 실패로 버리지 않는다.
- `verify.run`이 실패해도 `settle`을 돌린다. `settle`은 원장에 확정된 판정과 열린 job만 보고, 원장을 읽지 못하면 스스로 0건으로 끝난다.
- `queue_recovered_reviews`가 실패하면 `remaining`을 1 이상으로 보고한다. 다음 pass 첫머리의 `reload_unreviewed_cards`가 같은 정산을 다시 하므로 재시도 표지는 두지 않는다.

## 상태표

「다음 pass」는 같은 입력으로 다시 돌렸을 때다. 「환경 같음」 대기는 환경 변경이 전진 조건이다.

### 환경 재개

| ID | writer · 이력 | 결과 | 호출 | 다음 pass |
|---|---|---|---|---|
| E01 | T/R/N · 대기 영수증, 환경 같음 | 대기. 영수증과 job 변경 0 | 0 | 0, 대기 |
| E02 | T/R/N · 대기, 환경 변경, 응답 정상 | 재개 job 1과 표지를 함께 커밋, 판정 저장 | 1 | 0, 종결 |
| E03 | N · 재개 job이 두 번 진입하고 응답 없이 중단 | 슬롯 소진 종결 → 보정 1건, 판정 저장 | 2+1 | 0, 종결 |
| E04 | N · E03의 보정도 응답 없이 중단 | `review_recovery_interrupted` | 2+1 | 0, 종결 |
| E05 | N · 재개 job이 예약 전에 반복 중단 | claim 한도 종결 → `review_no_unreturned_entry` | 0 | 0, 종결 |
| E06 | N · 재개 job에서 반환 오류 2회 | `review_no_unreturned_entry` | 2 | 0, 종결 |
| E07 | N · 재개 job에서 transport 실패 4회 | `review_transport_exhausted` | 4 | 0, 종결 |
| E08 | N · 재개 job의 무효 출력 | `invalid_extractor_json` 종결 | 1 | 0, 종결 |
| E09 | N · 재개 job이 1회 미반환 뒤 CLI 부재로 종결 | 표지를 가진 대기. 환경이 다시 바뀌면 보정 1건 | 1+1 | 0, 종결 |
| E10 | N · 재개 job이 진입 없이 CLI 부재로 종결 | 표지 없는 대기. 환경이 다시 바뀌면 일반 재개 1건 | 0 → 1 | 0, 종결 |
| E11 | N · 재개 job이 진입 없이 `card_missing`으로 종결, 카드 복귀 | 일반 검수 재등록 1 | 0 → 1 | 0, 종결 |
| E12 | N · 재개 job이 열린 동안 환경 변경 | 새 job 0. 열린 job이 이어짐 | 0 | 0, 열린 job 진행 |
| E13 | N · 정산 뒤 환경 변경 | 재적재 0 | 0 | 0, 종결 |
| E14 | N · 재개 트랜잭션 커밋 전 / 후 중단 | 전: 영수증 그대로, job 0, 다음 pass가 재개 1. 후: job 1과 표지 | 각 1 | 0, 종결 |
| E15 | R · 재개 job이 이미 여러 번 소진됨 | 재개 1건 추가 뒤 E03과 같음 | 2+1 | 0, 종결 |
| E16 | R · 재개 job이 열린 채 업그레이드 | 남은 슬롯을 쓰고 종결. 표지가 없어 재개 1건 추가 뒤 E03 | 남은 슬롯(≤2)+2+1 | 0, 종결 |
| E17 | N · 재개 job 소진 뒤 검수를 끄고 보존 기한 경과, 다시 켬 | `review_evidence_expired` | 0 | 0, 종결 |
| E18 | N · 같은 초에 같은 바이트로 태어난 새 생애 | 새 origin의 첫 검수. 옛 표지는 적용되지 않음 | 1 | 0, 종결 |

### 종결 사유

| ID | writer · 이력 | 결과 | 호출 | 다음 pass |
|---|---|---|---|---|
| H21 T transport 소진 | T · transport 실패 4회 | `review_transport_exhausted`, 보정 0 | 이전 4, 이후 0 | 0, 종결 |
| H21 T transport 소진(앞선 미반환) | T · 미반환 1회 뒤 transport 실패 4회 | 같음. 앞선 미반환은 T 영수증으로 복원되지 않음 | 이전 5, 이후 0 | 0, 종결 |
| 위와 같은 순서 | N · 미반환 1회 뒤 transport 실패 4회 | 보정 1건 | 이전 5, 이후 1 | 0, 종결 |
| H21 T 무과금 종결과 증명 불가 | T · 미반환 1회, 반환 오류의 영수증 커밋 직후 중단, 카드 부재로 종결 | `review_unreturned_entry_unproved`. 재등록과 보정 0 | 이전 2, 이후 0 | 0, 종결 |
| 위와 같은 순서 | N | 보정 1건 | 이전 2, 이후 1 | 0, 종결 |
| `unpaid_close`, 진입 없음 | T/N · 카드 부재로 종결, 카드 복귀 | 일반 검수 재등록 1 | 1 | 0, 종결 |
| P08 무효 출력 | T · 미반환 1회와 무효 출력 1회 | `review_unreturned_entry_unproved` | 이전 2, 이후 0 | 0, 종결 |
| P08 무효 출력 | N · 같은 순서 | 보정 1건 | 이전 2, 이후 1 | 0, 종결 |
| 보존 정리 뒤 | T/N · 미반환 2회 소진, 검수를 끈 채 보존 기한 경과 | `review_evidence_expired`. 보정 0 | 이전 2, 이후 0 | 0, 종결 |
| job만 남음 | N · 종결 job은 보존 예외로 남고 영수증은 기한 초과 | 영수증 유지, 증거대로 판정 | 증거에 따라 0 또는 1 | 0, 종결 |
| 정산 중단 | N · 정산 커밋 전 / 후 | 전: 사유와 감사 행 0, 다음 pass가 정산. 후: 각 1 | 0 | 0, 감사 행 1 유지 |
| R이 정산한 행 | R · `review_no_unreturned_entry` 기록 | 바꾸지 않음 | 0 | 0, 종결 |

### 회수

| ID | writer · 이력 | 결과 | 호출 | 다음 pass |
|---|---|---|---|---|
| C01 | T→N · `retained:` 생애가 살아 있음, 기한 경과 | 세 kind 모두 유지 | 0 | 0, 유지 |
| C02 | T→N · `retained:` 생애 뒤 새 게시, 기한 전 / 후 | 전: 유지. 후: 옛 TRANSITION·RECOVERY 회수, 새 LINEAGE 유지 | 0 | 0, 회수 0 |
| C03 | T→N · `retained:` 카드가 모든 view에서 사라짐, 기한 경과 | LINEAGE 포함 회수 | 0 | 0, 회수 0 |
| C04 | N · C03에서 다른 ref에 경로가 남음 | 유지. ref가 바뀌면 재판정 | 0 | 0, 유지 |
| C05 | N · 옛 생애의 `permanent_deletion`, 새 생애가 살아 있고 자기 검수 job을 가짐 | 옛 행 정산과 영수증 삭제. 새 생애 판정과 `supersession` 유지 | 0 | 0, 정산 0 |
| C06 | R · C05에서 origin 없는 옛 job이 남음 | job 보존 정리까지 보류, 그 뒤 정산 | 0 | job 정리 뒤 정산 |
| C07 | N · 새 생애에 열린 검수 job이나 intent가 있음 | 보류. 종결 뒤 C05 | 0 | 종결 뒤 정산 |
| C08 | N · live 바이트나 inode가 `card_image`와 다름 | 유지. 불일치가 풀리거나 카드가 사라지면 재판정 | 0 | 0, 유지 |
| C09 | R · `settled: true` 행, 기한 경과 | 삭제 | 0 | 0, 회수 0 |
| C10 | N · 정산 트랜잭션 커밋 전 / 후 중단 | 전: 모두 유지. 후: 모두 회수 | 0 | 0, 회수 0 |
| C11 | N · 회수 뒤 옛 카드와 같은 바이트의 파일이 돌아옴 | 기계 소유로 증명되지 않아 자동 검수 0 | 0 | 0 |

C04와 C08의 유지는 작업 대기가 아니라 증거 보관이다. 열린 job과 유료 경로가 없고 카드 처리를 막지 않는다.

### 예외

| ID | 상황 | 결과 | 호출 | 다음 pass |
|---|---|---|---|---|
| X01 | busy 중 refresh 조회 또는 업그레이드 확인이 sqlite 오류 | `busy`와 30초 뒤 wake. 종료 코드 0 | 0 | 정상 보고 |
| X02 | `queue_recovered_reviews`가 sqlite 오류 | 오류 이벤트 1, supersession 정산 실행, 검수 보고 유지 | 0 | 첫머리 재적재가 보정 또는 정산 1 |
| X03 | `verify.run`이 오류 | 오류 이벤트 1, supersession 정산 실행 | 0 | 큐의 기존 재시도 |
| X04 | `supersession.settle`이 예외 | 오류 이벤트 1, 검수 보고 유지 | 0 | 다음 pass가 정산 |

재부팅으로 바뀌는 `st_dev`는 이 행들에 저장되거나 대조되지 않는다. 같은 초·같은 바이트의 행은 origin, job ID, txn으로 구분하며 시각을 판정 키로 쓰지 않는다.

## 시험 계획

- 모든 칸은 job 수, 진입 기록 수, 사유, 남은 행 수로 단정하고 같은 입력의 pass를 두 번 더 돌린다.
- E와 H21·P08 행은 `compile/tests/cells/test_wiki_ledger_history.py`에 둔다. 상태는 실제 T·R·N writer 자식 프로세스가 쓴다. R writer는 `archived_tag`에 `v1.1.18`을 넘긴다.
- `tagged_image_history.py`에 두 mode를 더한다. `transport`는 `extractor_timeout`을 돌려주고, `returned-error-stop`은 영수증 커밋 직후 종료한다. 지금은 두 H21 행을 만들 mode가 없다.
- `same-engine-invalid`는 진입 기록이 1이고 유료 합계는 2다. 무효 출력 mode도 진입을 기록하게 해 합계를 직접 단정한다.
- C 행은 `lifecycle/tests/integration/test_wiki_ledger_lifecycle.py`와 `pipeline/tests/integration/test_retention.py`, X 행은 `compile/tests/integration/test_owner_busy.py`에 둔다.
- `test_h12_mature_trash_proof_settles_only_the_older_life`는 `settled` 표시를 단정한다. 행 삭제 단정으로 바꾼다.
- **시계.** `tests/support`에 지정한 모듈의 `time` 이름만 바꾸는 clock을 둔다. 시각은 실제 시계에 오프셋을 더해 흐르게 한다. 원장 시험(`test_wiki_ledger_lifecycle.py`의 `time.time_ns` 2곳, `time.time` 1곳)과 새 시험에 적용한다. 같은 초 충돌을 일부러 만드는 `test_automatic_recheck.py`의 고정 시각과 다른 도메인의 patch는 그대로 둔다.
- **v1.1.17 시험 지원 코드.** `test_wiki_ledger_lifecycle.py`는 `ReleasedWriter` 대신 `archived_tag`를 쓴다. 이 함수는 `memvane/`와 `package.json`만 풀어 `tests.support`가 저장소 쪽에서 온다. `ReleasedWriter`는 학습·runtime 시험이 태그 전체의 import를 쓰므로 바꾸지 않는다.

## CGC 영향

`1119-ledger-edges` 인덱스에 Cypher `CALLS`와 `find_importers`를 돌렸다. 제품 / 시험 호출부다.

| 바꾸는 기호 | 제품 호출부 | 시험 호출부 |
|---|---|---|
| `_queue_unsettled` | `reconcile_reviews`, `reload_reviews` | 0 |
| `_review_payload_status` | `_suppression_status` → `_classify_payload` | 0 |
| `_closed_unreturned_job`, `_unreturned_job_evidence` | `recovery_admission` | 0 |
| `recovery_admission` | `_classify_payload`, `_classify_unsettled`, `_resolve_review_status` | 0 |
| `write_review_suppression`(호출만 추가) | 13 | 0 |
| `finish_verify_job` | `_finish_claim_report` | CGC 0. 실제 큐 시험이 간접 실행 |
| `_obsolete_progress` | `maintain` → `_retention_pass` | 0. `maintain` 경유 시험이 있음 |
| `_settle_permanent_deletion` | `collect_permanent_deletions` | 0 |
| `_run_verify_pass` | `_main_locked` 3곳 | `test_wiki_ledger_history.py`, `test_superseded_revision.py` |
| `_print_busy_report` | `_main` | `test_wiki_ledger_history.py` |
| `_is_halted_outcome` | `_generated_bucket`, `_closed_detail_key` | 0 |

`review_recovery`의 importer는 `decisions`, `queues`, `retention`, `review_reload`, `verify_queue`다.

**CGC가 놓친 부분.** `prune_absent_progress`는 시험 호출부 1곳만, `record_permanent_deletions`, `collect_permanent_deletions`, `settle_permanent_deletions`, `settle_absent_proofs`는 0건으로 나온다. `api.py`의 지연 import와 중첩 함수 안의 호출이 빠진다. `rg`로 `wiki_trash_apply.py`의 정산·휴지통 writer와 `wiki_compile_worker._retention_pass`를 확인했다. `maintain`은 이름이 같은 학습 함수와 `pipeline/api.py`의 다른 함수가 섞여 나와 `rg`로 걸렀다.

| 기록 | writer | reader |
|---|---|---|
| `verify_verdict`, `verify_proof` | `write_review_suppression`과 그 호출자 13곳, `record_terminal_verdict`, `migrate`. R도 같음 | `_suppression_status`, `match_verify_outcome`, 보존 정리, UI |
| `paid_attempt` (`verify:`) | `track_paid_attempt`, `note_transport_failure`. T·R 같은 함수, T에는 `unreturnedEntries`가 없음 | `_unreturned_job_evidence`, `verify_never_entered`, `_released_unavailable_first`, `_obsolete_progress` |
| `verify_recheck` | `write_receipt` 호출자 | `_current_recheck_status`, `bind_first_review` |
| `review_recovery` | `queue_recovery`, `finish_recovery` | `recovery_admission`, `paid_review_allowed` |
| `card_image_transition` | `published_image`, `_convert_card`, `repin_image` | `repin_image`, 정산 삭제, 종류별 개수 요약 |
| `card_lineage` | 위 셋 | `image_lineage` → 검수 판정, 원장 조회 |
| `permanent_deletion` | `record_permanent_deletions`, `_settle_permanent_deletion` | `collect_permanent_deletions`, `has_permanent_deletion_receipts` |

`review_reload.py`는 800줄이다. 새 판정은 `review_recovery.py`에 둔다.

## 사용자 결정이 필요한 항목

1. **두 번째 환경 변경.** 추천은 1절대로 유료 진입이 있었던 카드에 보정 1건만 여는 것이다. 대안은 새 환경 해시마다 일반 검수 1건을 여는 것이며, CLI 갱신마다 상한이 최대 2회씩 늘어난다.
2. **정산 사유의 화면 의미.** 추천은 사유 문구를 더하고 정산된 카드를 「자동 중단」으로 집계하는 것이다. 30일 뒤 「재검수 가능」으로 집계가 바뀌던 카드가 계속 「자동 중단」에 남는다. 수동 재검수는 그대로 된다.
3. **증거 없는 `unpaid_close`.** 추천은 ROADMAP의 별도 사유를 빼는 것이다. 결과는 2절에 적었다.
4. **살아 있는 생애의 TRANSITION.** 추천은 커밋 2가 필요한 이력 범위를 정할 때까지 남기는 것이다. 그동안 게시마다 한 행이 늘어난다.

새 설정 키와 새 저장소는 없다.

## 확인하지 못한 것

- 새 규칙은 구현 전이며 상태표의 N 결과는 설계 기대값이다. 「확인한 현재 동작」의 행만 관측값이다.
- X02의 `remaining` 보고 뒤 실제 wake 횟수는 관측하지 않았다. 구현 때 원장이 계속 실패하는 경우의 wake 수를 시험으로 묶는다.
- C11은 코드에서 읽은 결과다. 회수 뒤 파일 복원은 실행하지 않았다.
