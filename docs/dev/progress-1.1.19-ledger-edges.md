# 1.1.19 위키 원장의 남은 경계 설계

범위는 [ROADMAP](../ROADMAP.md#위키-카드-생애-원장의-남은-경계)의 다섯 항목이다. [1.1.18 위키 원장 설계](progress-1.1.18-wiki-ledger.md)의 생애·보정 규칙을 확장하고, 그 설계의 커밋 2~4는 다루지 않는다. 기준 코드는 `8d444069`이며 위키 원장 writer는 v1.1.18 태그와 같다. 「확인한 현재 동작」은 그 기준 코드의 관측이고, 나머지는 이 레인의 구현이다.

표기: T는 v1.1.17 writer, R은 v1.1.18 writer, N은 이 설계의 writer다. 「호출」은 유료 검수 호출 수다. 슬롯 한도 2는 엔진별 값이며 표는 단일 엔진 기준이다. **구분 없는 생애**는 `card_lineage`의 `ambiguous: true`인 생애다. T가 게시한 카드의 게시 기록이 30일 뒤 정리되고 나서 전환되면 생긴다. 생애 키는 `retained:<경로>`인데 남은 검수 job과 영수증은 `publish:<txn>`을 가리킨다. 나머지는 **구분되는 생애**다.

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
| 첫 검수 연결이 있는 카드에서 재개가 두 번 이상 이어짐 | `bind_first_review`가 다른 job을 보고 멈춰 `verify_recheck`가 `initial_unpaid`에 남는다. 환경이 처음 실패한 환경과 다르면 매 pass `queue`를 낸다 |
| 보정 job이 진입 없이 CLI 부재로 종결 | `dropped/requeue_exhausted`와 보정 행의 `result`가 남는다. 환경이 바뀌어도 `used`로 판정돼 재적재 0. 이력을 잃은 T 카드는 총 호출 0으로 닫힌다 |
| 보정 job이 진입 없이 `card_missing`으로 종결, 카드 복귀 | 위와 같이 `used`. 검수 영수증이 없어 사유도 남지 않는다 |
| 부재 정리로 판정·감사 행이 사라진 뒤 같은 바이트를 새 inode로 복원 | `queued` 1, `currentHistoryMissing` 1. `card_lineage`가 남아 있어도 같다. `review_recovery`가 남아 있으면 0 |
| 종결 일반 job이 둘이고 미반환 진입이 오래된 쪽에만 있음 | 보정 자격이 없다고 판정한다. `_closed_unreturned_job`이 job 목록을 읽는 cursor로 영수증을 다시 조회해 첫 job 뒤에서 순회가 끝난다. 최신 job에 있으면 찾는다 |

환경 재개 반복의 원인은 claim 중단 자체가 아니다. 유료 슬롯을 소진한 종결(`_failed_verification`의 `paid_attempt_stalled`)은 `verify_verdict`를 쓰지 않는다. 그래서 옛 환경 대기 영수증이 남고, `_review_payload_status`가 환경이 다르다는 이유로 매 pass `queue`를 낸다. claim 소진은 `_save_review_verdict`가 환경 없는 행으로 덮어써 반복하지 않는다. 첫 검수 경로의 `initial_unpaid`도 같은 성질의 대기 영수증이다. 종결 경로마다 쓰기를 더하는 대신 재개가 대기 영수증을 소비하게 한다.

## 공통 규칙

1. **검수 권리는 유료 진입이 소비한다.** 환경 재개권과 보정권은 job이 진입 없이 닫히면 돌아온다. 진입 뒤 답 없이 닫히면 돌아오지 않는다. 환경 재개권은 생애·입력 단위로 센다. 한 번 재개된 생애·입력에 유료 진입이 있으면, 그 뒤의 환경 변경은 일반 검수를 열지 않는다. 예외는 claim 한도 종결 하나다. 진입 전에 계속 죽는 job은 환경이나 카드가 바뀌지 않아도 반복될 수 있어 사유를 남기고 닫는다.
2. **사유는 남은 증거의 집합으로 정한다.** 같은 생애·입력의 종결 job 전체를 보고 가장 강한 증거 하나를 고른다. 사건 순서와 종결 경로는 조건이 아니다.
3. **영수증은 그 영수증을 읽는 job과 함께 산다.** `verify:` 유료 영수증은 job 행이 있는 동안 남는다.
4. **한 단계의 실패가 다음 단계의 정산을 막지 않는다.** 읽지 못한 상태는 「남은 일 있음」으로 보고한다.

**진입 증거**는 그 job의 `verify:<jobId>:` 영수증에 `segmentEntries` 1 이상, `reservation`, `terminal`, `transport`, `potentiallyPaid` 중 하나가 있는 것이다. 예약을 provider 호출보다 먼저 쓰므로 영수증이 없으면 진입도 없다. 재개와 보정이 같은 함수로 판정한다.

## 1. 환경 재개의 유료 재진입 상한

**대기 영수증의 소비.** 일반 검수 job을 넣는 모든 트랜잭션이 같은 생애·입력의 대기 영수증을 소비한다. 자동 재개, 무과금 재등록, 수동 재검수를 가리지 않는다.

- 같은 생애·proof의 `verify_verdict`와 `verify_proof` 중 `engineEnvironment`가 있고 판정이 없는 행을 지운다. 판정이 있는 행은 유료 응답이라 남긴다.
- 「같은 생애」는 아래 「생애 대조」의 규칙이다. 구분 없는 생애에서는 기록된 origin이 무엇이든 같은 생애다. 소비가 reader보다 좁게 대조하면 reader가 읽는 대기를 소비하지 못해, 재개와 유료 진입이 끝없이 반복된다.
- `verify_recheck`의 `initial_unpaid`는 `initial_resumed`로 바꾼다. `bind_first_review`의 결속 성공 여부와 무관하다. 결속이 두 영수증을 읽으므로 소비는 결속 뒤에 한다.
- 소비는 `_insert_job` 한 곳에서 한다. 모든 삽입 지점이 이 함수를 지난다(「CGC 영향」의 삽입 지점 표).
- 새 job이 CLI 부재로 닫히면 새 대기 영수증을 쓴다. 그래서 소비가 대기를 잃게 하지 않는다.

**재개.** `_queue_unsettled`가 대기 영수증 때문에 넣는 job에만 `_environmentResume: true`를 쓴다. 수동 재검수와 무과금 재등록에는 표지가 없다. 영수증에는 표지를 두지 않는다.

**보존 정리의 승격.** `_promote_pruned_verify_verdicts`는 종결 job을 지우기 전에 판정과 대기를 영수증으로 옮긴다. 같은 target·proof·생애에 더 새로운 검수 job이 하나라도 있으면 대기 영수증은 옮기지 않는다. 새 job의 상태는 따지지 않으며, 같은 정리에서 함께 지워지는 job도 센다. 새 job이 그 대기를 이미 소비했기 때문이다. 판정의 승격 조건은 그대로다.

**재개권 소진.** 같은 생애·입력의 보정 행이 있으면 소진이다. 보정 행이 없으면, 일반 검수 job 중 `_environmentResume`가 있는 job이 하나 이상이고 진입 증거가 있는 job이 하나 이상일 때 소진이다. 두 job은 달라도 된다. 자동 등록과 수동 재검수를 모두 세고 보정·자동 재검수 job은 뺀다.

판정은 `finish_verify_job`이 CLI 부재로 일반 검수를 닫을 때 한 번 한다. 소진이면 `engineEnvironment` 없는 `requeue_exhausted`를 쓰고, 아니면 대기 영수증을 쓴다. 대기 영수증이 있다는 것은 재개권이 남았다는 뜻이고, 재개 직전에 다시 판정하지 않는다. 열린 job이 있는 동안에는 대기 영수증이 없으므로 대기 중에 소진되는 경우가 없다. 종결 때 확정하는 다른 이유는 대기가 보존 기한보다 길어질 수 있어서다. 그동안 job 행이 사라지면 진입 여부를 다시 판정할 수 없다.

| 일반 검수 job의 종결 | 소진 아님 | 소진 |
|---|---|---|
| CLI 부재 | 대기 영수증. 환경이 바뀌면 재개 1건 | 다음 pass가 증거 규칙 적용 |
| 무과금 사유(`card_missing` 등) | 영수증 없음. 미반환이 증명되면 보정 1건, 아니면 일반 재등록 | 왼쪽과 같음 |
| 슬롯 소진, claim 한도 | 증거 규칙 적용 | 왼쪽과 같음 |

첫 검수가 1회 미반환 뒤 CLI 부재로 닫혀도 재개된 적이 없으면 대기한다. 1.1.18의 P08 「환경 대기와 미반환」 동작이다.

- **범위.** 생애 origin과 입력 proof(카드 SHA와 인용 revision)다. 환경 해시는 대기 해제 조건일 뿐 횟수를 세는 키가 아니다. 새 생애나 새 입력은 별도 검수다.
- **두 번째 환경 변경.** 생애·입력에 유료 진입이 없었으면 일반 검수 1건을 다시 연다. 진입이 있었으면 일반 검수를 열지 않는다. 미반환이 증명될 때 보정 1건만 열리고, 그 보정은 CLI가 없으면 아래 규칙대로 기다린다.
- **수동 재검수.** 언제나 넣을 수 있고 CLI가 있으면 바로 검수한다. 수동 job이 CLI 부재로 닫히면 자동 job과 같은 소진 판정을 받는다. 소진됐거나 보정권을 이미 쓴 생애에서는 환경이 바뀌어도 자동 재개하지 않는다.
- **보존 기한 뒤에는 상한이 다시 열린다.** 유료 진입 이력은 job 행과 `verify:` 영수증에서 세고, 둘은 종결 30일 뒤 지워진다. 그 뒤의 수동 재검수나 카드 복귀는 이전 진입을 모른 채 판정한다(E11d, E19b). 외부 사건 하나마다 아래 유료 상한이 한 번 더 적용될 수 있다. 외부 사건 없이 다시 열리지는 않는다. 자동 경로는 소진을 종결 때 영수증에 확정하고, 보정 행은 지우지 않기 때문이다. 정리 뒤에도 상한을 지키려면 진입 수를 새 기록으로 남겨야 해서 두지 않는다.
- **R 행.** 대기 영수증은 그대로 대기로 읽고 재개 때 소비한다. 이미 반복 중이던 카드는 재개 1건을 더 받는다. 옛 job payload의 `_engineEnvironment`로 제공 여부를 추정하지 않는다. 최초 자동 적재 job도 같은 필드를 가져 재개 job과 구분되지 않는다.

**생애 대조.** 한 job이나 영수증이 이 카드의 것인지 묻는 자리는 모두 origin을 대조한다. 구분되는 생애에서는 origin이 같거나 비어 있어야 한다. 구분 없는 생애에서는 어느 생애의 기록인지 증명할 수 없어 reader가 모두 받는다. `review_recovery.py`의 대기 소비·승격과 job 대조는 `_same_life` 하나로 판정한다. 나머지는 자리마다 조건을 따로 쓴다. `_suppression_status`는 구분 없는 생애의 영수증을 현재 생애의 것으로 바꿔 읽고, `match_verify_outcome`(`verdict_proof.py`)은 UI와 sync가 읽는 판정에, `_published_generation_matches`(`wiki_verify_worker.py`)는 실행할 job과 반영할 판정에 각자의 조건을 쓴다. 이 셋은 구분 없는 생애의 일반 검수 기록에 `_same_life`와 같은 답을 낸다. 다른 점은 아래 표에 있다.

| 자리 | 하는 일 | 구분 없는 생애에서 |
|---|---|---|
| `_suppression_status` | 대기·판정 영수증을 읽음 | 모든 origin을 받음 |
| `_verify_jobs_status`, `generation_audit` | job·감사 행으로 검수 여부 판정 | 모든 origin을 받음 |
| `match_verify_outcome`(자체 조건) | job과 판정 행을 카드에 대응시켜 UI·sync에 돌려줌 | job과 표시용 판정 행은 모든 origin을 받음. `verify_proof` 사본은 현재 생애의 키로만, `verify_recheck`는 origin이 같을 때만 읽음 |
| `_published_generation_matches`(자체 조건) ← `_kept_card_changed`, `_commit_verified_image`, `process_row` 2곳 | worker가 job을 실행하고 판정을 반영하기 전에 카드의 생애와 대조 | 보정이 아닌 job은 모든 origin을 받음. 보정 job은 `retained:` 키와 같아야 함 |
| `_same_ordinary_review` ← `_closed_unreturned_job`, `_resume_spent` | 정산 증거와 소진 판정 | 모든 origin을 받음 |
| `consume_environment_wait` | 대기 영수증(`verify_verdict`, `verify_proof`)과 `initial_unpaid` 소비 | 모든 origin을 받음 |
| `wait_superseded` | 보존 정리의 대기 승격 | 모든 origin을 받음 |
| `_current_recheck_status`, `bind_first_review`, `_first_review_anchor`, `record_unpaid_first`, `_released_unavailable_first` | 첫 검수 결속과 `initial_unpaid` 읽기 | origin이 같아야 함. 쓰는 쪽과 읽는 쪽이 같은 조건이라 `publish:` 영수증은 읽히지도 결속되지도 않음. 유료 영향 0 |
| `_restore_or_protect_review_row` | 표시용 행과 생애별 사본의 교체 | origin이 같아야 함. 시험한 순서에서는 다른 값을 만나지 않음 |
| `recovery_key` | 보정 행의 키 | 항상 `retained:` 키. T는 보정 행을 쓰지 않고, 생애가 구분 없는 쪽으로 바뀌는 일은 전환 때뿐이라 키가 갈라지지 않음 |
| `_settle_permanent_deletion`, `reserve_followup`, 자동 재검수의 origin 조건 | 삭제 정산과 후속 검수 | origin이 같아야 함. 대기 영수증을 읽거나 지우지 않음 |

`_published_generation_matches`는 job에 origin이 없으면 통과시키고, `card_lineage`가 없는 카드는 origin이 있는 마지막 생성 행과 비교한다.

구분되는 생애에서는 job의 `_publishOrigin`이 원장의 현재 생애보다 먼저다. 새 생애의 첫 검수 job은 카드를 게시하기 전에 저장되므로, 그때 원장은 아직 이전 생애를 가리킨다. 원장을 따르면 게시되지 못한 새 생애가 이전 생애의 대기를 지운다(E24). 구분 없는 생애에서는 worker가 그 job을 이 카드의 검수로 실행하므로 대기를 소비한다(E24b).

**반복하지 않는 이유.** 자동으로 일반 검수를 여는 길은 셋이다.

1. 환경 재개는 대기 영수증을 하나 소비하고 표지를 남긴다. 그 뒤 생애·입력에 진입이 생기면 소진이라 새 대기 영수증이 생기지 않는다. 소비한 영수증은 보존 정리도 되살리지 않는다. 진입이 없는 재개는 매번 환경 변경 하나를 쓰고 호출은 0이다.
2. 무과금 재등록은 카드나 원문이 사라졌다 돌아오는 외부 변화 하나를 쓴다. 입력이 그대로면 무과금 사유로 닫히지 않는다.
3. 보정은 생애·입력마다 진입 1회다.

**유료 상한.** 카드 부재, 수동 재검수, 보존 정리 없이 환경 변경과 실패만 반복될 때 한 생애·입력의 진입 수다. 엔진 하나 기준이며 가짜 provider로 실제 worker를 돌려 쟀다.

| | 대기로 닫히는 첫 검수 | 재개 | 보정 | 합계 |
|---|---|---|---|---|
| transport 실패 없음 | 1 | 2 | 1 | 4 |
| transport 실패 있음 | 7 | 8 | 1 | 16 |

- 일반 job 하나의 상한은 transport가 없으면 2회, 있으면 8회다. transport 실패는 슬롯 계수를 0으로 되돌리고 네 번째에 job을 닫는다. 그래서 오류 1회와 transport 1회를 네 번 번갈아 8회가 된다.
- 첫 검수가 슬롯이나 transport 한도를 다 쓰면 대기하지 않고 증거 규칙으로 닫힌다. 대기로 닫히는 job의 진입은 한도보다 1 적다.
- 보정은 `single_entry`라 transport 실패도 1회로 닫힌다.
- 업그레이드 입력에는 1.1.18이 이미 쓴 진입이 더해진다. 이전 진입 4회의 반복 카드는 업그레이드 뒤 3회를 더 써 합계 7이다(E15). 재개 job이 열린 채 업그레이드한 카드는 합계 5다(E16).
- transport 재시도는 30초, 2분, 10분을 기다린다. 이 한도와 간격은 바꾸지 않는다.

### 보정이 진입 없이 닫힐 때

보정 job도 규칙 1을 따른다. 지금은 보정 행이 있으면 무조건 `used`라서, 호출 없이 닫힌 보정이 카드를 사유 없이 닫는다.

| 보정 job의 종결 | 결과 |
|---|---|
| 진입 없이 CLI 부재 | 같은 job을 `deferred/requeue_exhausted`로 두고 관측 환경을 `_settlementRetry`에 남긴다. 환경이 바뀌면 `resume_environment_reviews`가 같은 job ID를 다시 큐에 넣는다. 보정 행과 키는 그대로다 |
| 진입 없이 무과금 사유 또는 새 job에 대체됨 | 보정 행을 지운다. 카드가 돌아오면 남은 증거로 다시 판정한다. 대체는 `resume_environment_reviews`와 `claim_verify_batch`가 각각 닫으므로 두 곳에서 같은 정산을 한다 |
| 진입 뒤 판정 없이 무과금 사유 | `review_recovery_interrupted` |
| claim 한도 | 현재대로 `requeue_exhausted`로 닫고 보정권을 쓴 것으로 본다 |

기다림을 고른 이유는 교체 검수(`replace`)가 이미 같은 상태와 재개 경로를 쓰기 때문이다. 새 상태, 새 영수증, 새 wake 조건이 필요 없다. 사유로 닫으면 CLI를 잠시 못 찾은 카드가 유료 호출 없이 보정을 잃는다. 대기 중인 보정은 열린 job이라 자동 적재가 새 보정이나 일반 검수를 겹쳐 넣지 않는다. 새 생애의 job이 생기면 기존 규칙이 대기 중인 보정을 `superseded`로 닫는다.

- **한계.** 돌아온 보정권은 남은 증거로 다시 판정한다. 미반환을 증명하던 job 행이 그 사이 정리되면 규칙 1대로 돌아온 권리를 쓸 수 없고 `review_evidence_missing`으로 닫힌다(R05). 호출은 0이고 수동 재검수가 가능하다. 권리를 따로 남기려면 증거를 새로 저장해야 해서 두지 않는다.
- 재개해도 claim 횟수는 이어서 센다. 환경이 여러 번 바뀐 뒤의 보정은 한 번 죽어도 claim 한도에 닿아 호출 없이 닫힐 수 있다. 사유는 `requeue_exhausted`다.
- R이 이미 닫은 보정 행은 되살리지 않는다. 진입 뒤 닫힌 행과 구분할 증거가 보존 정리로 사라질 수 있고, 수동 재검수가 가능하다. 추가 호출은 0이다.

## 2. 종결 사유

`_closed_unreturned_job`이 (job, 미증명) 대신 원인 하나를 돌려준다. 여러 job의 증거가 다르면 표에서 위에 있는 원인이 이긴다. job 목록을 먼저 모두 읽은 뒤 job마다 영수증을 조회해, 오래된 job의 증거도 판정에 들어간다.

| 순위 | 증거 | 결과 |
|---|---|---|
| 1 | 미반환 진입이 1건 이상 증명됨 | 보정 검수 1건 |
| 2 | T 영수증에서 반환 결과가 앞선 진입을 가림 | `review_unreturned_entry_unproved` |
| 3 | 같은 생애·입력의 종결 job 행이 없음 | `review_evidence_missing` (신규) |
| 4 | 종결된 transport 영수증이 있음 | `review_transport_exhausted` (신규) |
| 5 | job과 영수증이 남아 있고 위 증거가 없음 | `review_no_unreturned_entry` |

- `review_transport_exhausted`는 writer를 가리지 않는다. T 행에서는 앞선 미반환 여부를 알 수 없다는 뜻이 함께 있다. 화면 문구는 이 차이를 말하지 않는다.
- `review_evidence_missing`은 대조할 job 행이 없다는 사실만 말한다. 보존 정리로 지워진 경우와 처음부터 행이 없던 경우를 구분하지 않는다. 안내 문구도 만료라고 쓰지 않는다.
- 영수증 부재의 뜻을 하나로 만들려고 보존 조건을 바꾼다. `_obsolete_progress`는 `verify:` 영수증을 job 행이 사라진 뒤에만 지운다. 지금은 종결 job이 남아 있어도 영수증을 지울 수 있어, 영수증 부재가 무진입인지 정리인지 구분되지 않는다. `compile:` 영수증의 조건은 유지한다.
- 종결 job이 일부만 정리됐으면 남은 행으로 판정한다. 그때 `review_no_unreturned_entry`는 남은 증거에서 찾지 못했다는 뜻이다.
- R이 job을 남긴 채 영수증을 이미 지운 행은 구분할 수 없어 `review_no_unreturned_entry`로 남는다. 추가 호출은 0이다.
- **증거 없는 `unpaid_close`에는 정산 사유를 두지 않는다.** 이 상태는 정산되지 않고 일반 검수로 다시 등록된다(H14). 사유를 붙여 닫으면 잠시 사라졌다 돌아온 카드가 검수를 잃는다. 원인은 종결 job의 `reason`(`card_missing` 등)에 이미 있다. 그 행이 30일 뒤 정리되면 원인 기록도 사라지지만 일반 재등록은 그대로 된다(E11b).

정산 트랜잭션은 `verify_log` 감사 행 하나(`result: skipped`, `reason: <사유>`, 판정 없음)를 함께 쓴다. 지금은 정산이 `suppressions`에만 남아 CLI에서 보이지 않는다. `recover_audit_verdict`와 `has_unpaid_skip_audit`는 이 행을 판정이나 무과금 증거로 읽지 않는다.

| 사유 reader | 현재 | 변경 |
|---|---|---|
| `review_reload._review_payload_status` | 알 수 없는 `result`를 `reviewed`로 읽음 | 유지. 새 사유도 재적재 0 |
| `verdict_proof._outcome_from_verdict` → `match_verify_outcome` | `result`를 그대로 전달. job 행이 없으면 `done/<사유>` | 유지 |
| `ui/wiki_generated_summary._is_halted_outcome` | `review_*`를 모름. job 행이 있는 30일은 중단, 그 뒤와 `unpaid_close`는 재검수 가능으로 집계 | 네 정산 사유와 `review_recovery_interrupted`를 중단으로 집계 |
| `ui/wiki_actions._bulk_match`, `_history_gap` | 사유를 구분하지 않음 | 유지. 수동 재검수는 계속 가능 |
| `ui/src/components/WikiCardActions.tsx`의 `DEFERRED_REASON_LABELS`, `isHaltedVerify`, `statusGuidance`, `formatOutcomeResult` | `review_*` 문구가 없어 코드가 그대로 보임 | 네 정산 사유와 `review_recovery_interrupted`의 문구 추가, `isHaltedVerify`에 다섯 사유 포함, `ui/dist` 재생성 |
| `lifecycle._needs_auto_verify_or_publish`, `product_sync_worker._publish_held_card_resumable` | `publish_held`만 구분 | 유지 |
| CLI `wiki-ledger verify-log`, `audit` | 정산이 보이지 않음 | 위 감사 행으로 표시 |
| 설치 이벤트 로그 `compile.verify_pass` | 오류만 기록 | 사유를 싣지 않음 |
| `pipeline/README.md`, `verify/README.md`, `docs/release.md` | 사유 목록과 알려진 한계 | 구현과 함께 갱신 |

## 3. 보존 행과 옛 생애 영수증의 회수

회수는 1.1.19의 범위가 아니다. 1.1.18 설계 커밋 2의 브랜치별 카드 확인을 선행 조건으로 [ROADMAP의 열린 항목](../ROADMAP.md#11x-열린-항목-110-이월)에 둔다. 행마다 지울 수 있는 조건은 다음과 같다.

| 행 | 유료 경로와의 관계 | 회수 조건 |
|---|---|---|
| `card_image_transition` | 유료 판정이 읽지 않는다. 제품 reader는 `repin_image`의 같은 txn 중복 확인이다 | 어떤 checkout·index·ref도 그 이미지를 갖지 않음. 커밋 2의 view 증거로 판정 |
| `card_lineage` | `ambiguous` 생애의 보정 1회와 일반 검수를 가른다 | 경로당 한 행이고 새 생애가 덮는다. 부재만으로 지우지 않음 |
| `review_recovery` | 있으면 같은 생애·입력의 재적재를 막는다. 지우면 같은 바이트의 복원이 유료 검수 1건을 연다 | 진입한 보정의 행은 지우지 않음. 진입 없는 행은 1절대로 삭제 |
| 옛 생애의 `permanent_deletion` | 정산이 옛 origin의 판정·보정·전이를 지운다 | 기존 조건(모든 view에서 경로 부재)만 유지 |

- **교체로 회수하지 않는 이유.** 현재 checkout의 live 카드는 새 생애여도 다른 브랜치가 옛 생애의 바이트를 가질 수 있다. 1.1.18 설계의 커밋 2~4는 그 바이트의 생애와 판정을 이 행들로 찾는다. 여기서 ref 탐색을 더하면 커밋 2의 view 판정과 규칙이 둘이 된다.
- **부재로 LINEAGE를 지우지 않는 이유.** `current_publish_generation`은 LINEAGE가 맞지 않으면 SHA와 revision이 같은 최신 게시 생애로 되돌아가며 inode를 보지 않는다. 카드 소유는 frontmatter로 판정되므로 새 inode의 복원본도 적재 대상이다.
- **이미 있는 노출.** 부재 정리(`prune_absent_progress`)는 지금도 판정을 지우고, 감사 행까지 만료된 뒤 같은 바이트가 저장소 밖에서 돌아오면 일반 검수 1건이 열린다. LINEAGE를 남겨도 막히지 않는다. 생애당 반복이 아니라 복원마다 1건이고 원문이 최신일 때만 생긴다. 이 레인은 바꾸지 않는다.
- **미룬 결과.** 게시마다 TRANSITION 한 행이 늘어난다. 합성 카드의 한 행은 483바이트였다. 옛 생애의 `permanent_deletion`은 새 생애가 사는 동안 미정산으로 남아 부재 확인을 되풀이한다. 유료 호출과 카드 처리에는 영향이 없다. 휴지통에서 지운 카드가 모든 view에서 사라지면 기존 정산이 세 kind를 지운다.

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
| E01 | T/R/N, 구분 없는 생애 3종 · 대기 영수증, 환경 같음 또는 관측 불가 | 대기. 영수증과 job 변경 0 | 0 | 0, 대기 |
| E02 | T/R/N, 구분 없는 생애 3종 · 대기, 환경 변경, 응답 정상 | 영수증 소비와 재개 job 1을 함께 커밋, 판정 저장 | 1 | 0, 종결 |
| E03 | T/R/N, 구분 없는 생애 3종 · 재개 job이 두 번 진입하고 응답 없이 중단 | 슬롯 소진 종결 → 보정 1건, 판정 저장 | 2+1 | 0, 종결 |
| E04 | N · E03의 보정도 응답 없이 중단 | `review_recovery_interrupted` | 2+1 | 0, 종결 |
| E05 | N · 재개 job이 예약 전에 반복 중단 | claim 한도 종결 → `review_no_unreturned_entry` | 0 | 0, 종결 |
| E06 | N, 구분 없는 생애 3종 · 재개 job에서 반환 오류 2회 | `review_no_unreturned_entry` | 2 | 0, 종결 |
| E07 | N, 구분 없는 생애 3종 · 재개 job에서 transport 실패 4회 | `review_transport_exhausted` | 4 | 0, 종결 |
| E08 | N · 재개 job의 무효 출력 | `invalid_extractor_json` 종결 | 1 | 0, 종결 |
| E09 | N, 구분 없는 생애 3종 · 재개 job이 1회 미반환 뒤 CLI 부재로 종결 | 대기 영수증 0, 보정 1건. CLI가 없으면 R01로 이어짐 | 1+1 | 0, 종결 |
| E09b | N, 구분 없는 생애 3종 · 재개 job이 반환 오류 1회 뒤 CLI 부재로 종결 | `review_no_unreturned_entry` | 1 | 0, 종결 |
| E09c | N · 재개 job이 transport 실패 1회 뒤 CLI 부재로 종결 | `review_no_unreturned_entry`. transport 한도에는 닿지 않음 | 1 | 0, 종결 |
| E10 | N, 구분 없는 생애 3종 · 생애·입력에 진입이 없고 재개 job이 CLI 부재로 종결 | 새 대기 영수증. 환경이 다시 바뀌면 재개 1건 | 0 → 1 | 0, 종결 |
| E10b | N · 첫 검수가 1회 미반환 뒤 CLI 부재, 재개 job은 진입 없이 CLI 부재로 종결 | 소진. 오래된 job의 미반환으로 보정 1건, 일반 재개 0 | 1+1 | 0, 종결 |
| E11 | N · 재개 job A가 진입 없이 `card_missing`으로 종결, 카드 복귀 | 영수증 0, 일반 job B 등록 1 | 0 → 1 | 0, 종결 |
| E11a | N · E11의 B가 CLI 부재로 종결. B는 자동 등록과 수동 재검수 각각 | B의 대기 영수증. 환경이 바뀌면 재개 1건 | 0 → 1 | 0, 종결 |
| E11b | N · E11의 A가 닫힌 뒤 카드가 다른 브랜치에만 있고 보존 기한이 지나 job 행 삭제, 카드 복귀 | 일반 검수 1건 | 0 → 1 | 0, 종결 |
| E11c | N · 재개 job A가 반환 오류 1회 뒤 `card_missing`, B는 진입 없이 CLI 부재. B는 자동 등록과 수동 재검수 각각 | 소진. `review_no_unreturned_entry`, 환경이 바뀌어도 재적재 0 | 1 | 0, 종결 |
| E11d | N · E11c에서 A의 job 행이 정리된 뒤 수동 B가 CLI 부재 | **상한이 다시 열림.** B의 대기 영수증. 환경이 바뀌면 재개 1건 | 1 → 2 | 0, 종결 |
| E12 | N · 재개 job이 열린 동안 환경 변경 | 새 job 0. 열린 job이 이어짐 | 0 | 0, 열린 job 진행 |
| E13 | N · 정산 뒤 환경 변경 | 재적재 0 | 0 | 0, 종결 |
| E14 | N · 재개 트랜잭션 커밋 전 / 후 중단 | 전: 영수증 그대로, job 0, 다음 pass가 재개 1. 후: 영수증 0, job 1 | 각 1 | 0, 종결 |
| E15 | R, R이 쓴 구분 없는 생애 · 재개 job이 이미 여러 번 소진됨 | 재개 1건 추가 뒤 E03과 같음 | 2+1 | 0, 종결 |
| E16 | R, R이 쓴 구분 없는 생애 · 재개 job이 열린 채 업그레이드 | 표지가 없어 남은 슬롯을 쓰고 종결. 남은 대기 영수증으로 재개 1건 뒤 E03 | 남은 슬롯(≤2)+2+1 | 0, 종결 |
| E17 | N · 재개 job 소진 뒤 검수를 끄고 보존 기한 경과, 다시 켬 | 소진 job이 환경 없는 영수증으로 승격 → `review_evidence_missing` | 0 | 0, 종결 |
| E18 | N · 구분되는 생애에서 같은 초에 같은 바이트로 태어난 새 생애 | 새 origin의 첫 검수. 옛 영수증은 적용되지 않음 | 1 | 0, 종결 |
| E19 | N, 구분 없는 생애 3종 · 재개 job이 열린 동안 옛 대기 job이 보존 정리됨, 재개 job 소진 | 대기 영수증이 되살아나지 않음. 보정 1건 | 2+1 | 0, 종결 |
| E19b | N · 재개 job이 반환 오류 1회 뒤 `card_missing`으로 닫히고, 두 job이 같은 정리에서 지워짐, 카드 복귀 | **상한이 다시 열림.** 대기 영수증 0. 이력을 잃은 카드로 일반 검수 1건 | 1 → 2 | 0, 종결 |
| E19c | T→N · 같은 바이트로 두 번 태어난 구분 없는 생애. 첫 생애의 대기 job과 둘째 생애의 재개 job이 서로 다른 origin | 대기 job의 보존 정리가 대기를 되살리지 않음. 재개 job 소진 뒤 보정 1건 | 2+1 | 0, 종결 |
| E20 | N · 첫 검수 연결이 있는 카드에서 진입 없는 재개가 두 번 이상 이어진 뒤 E03 | `initial_unpaid`가 매번 소비됨. E03과 같음 | 2+1 | 0, 종결 |
| E21 | T/R/N · 첫 검수가 1회 미반환 뒤 CLI 부재로 종결, 환경 변경 | 재개 1건, 보정 0(P08과 같음) | 1+1 | 0, 종결 |
| E22 | N, 구분 없는 생애 3종 · 대기 중 수동 재검수가 유료로 소진 | 삽입 때 대기 영수증 소비. 환경이 바뀌어도 일반 재개 0, 증거 규칙으로 종결 | 2 + 미반환이면 1 | 0, 종결 |
| E22b | N, 구분 없는 생애 3종 · 대기 중 수동 재검수가 진입 없이 CLI 부재로 종결 | 새 대기 영수증 1. 환경이 바뀌면 재개 1건 | 0 → 1 | 0, 종결 |
| E22c | N, 구분 없는 생애 · 보정까지 끝난 뒤 수동 재검수가 CLI 부재로 종결 | 보정 행이 있어 소진. 대기 영수증 0 | 3 → 3 | 0, 종결 |
| E23 | N, 구분 없는 생애 · 대기 중 카드 바이트가 바뀌고 새 입력의 검수 등록 | 옛 입력의 대기 영수증 유지. 새 입력은 별도 검수 | 0 | 새 입력의 job 진행 |
| E24 | N · 대기 중 같은 바이트의 새 생애가 첫 검수 job만 저장하고 게시 전에 중단 | 대기 영수증 유지. 새 job은 카드와 맞지 않아 호출 없이 닫히고, 환경이 바뀌면 재개 1건 | 0 → 1 | 0, 종결 |
| E24b | 구분 없는 생애 · E24와 같음 | 새 job을 이 카드의 검수로 실행하고 대기 소비 | 2+1 | 0, 종결 |

「구분 없는 생애 3종」은 T의 대기 뒤 전환, 전환 뒤 R의 대기, 전환 뒤 N의 대기다.

### 보정의 진입 없는 종결

R09를 뺀 각 행은 종결 job의 미반환에서 온 보정, 이력을 잃은 T 카드의 보정, 구분 없는 생애에서 미반환으로 소진된 보정에 각각 적용한다.

| ID | writer · 이력 | 결과 | 호출 | 다음 pass |
|---|---|---|---|---|
| R01 | N · 보정이 진입 없이 CLI 부재, 환경 같음 | 같은 job이 `deferred`. 새 job 0 | 0 | 0, 대기 |
| R02 | N · R01에서 환경 변경 | 같은 job ID로 재개, 판정 저장. 보정 행 1 | 1 | 0, 종결 |
| R03 | N · R02에서 다시 CLI 부재 | R01로 돌아감 | 0 | 0, 대기 |
| R04 | N · 보정이 진입 없이 `card_missing`으로 종결, 카드 복귀 | 보정 행 삭제 뒤 보정 1건 | 1 | 0, 종결 |
| R05 | N · R04에서 job 행이 정리된 뒤 카드 복귀 | 이력을 잃은 카드는 보정 1건. 소진 영수증이 승격된 카드는 `review_evidence_missing`(위 한계) | 1 / 0 | 0, 종결 |
| R06 | N · 보정이 진입한 뒤 카드 부재로 종결 | `review_recovery_interrupted` | 1 | 0, 종결 |
| R06b | N · 보정이 진입한 뒤 사용자가 그 엔진을 허용 목록에서 뺌 | 엔진이 없어 슬롯을 확인할 수 없음. 첫 진입의 영수증으로 `review_recovery_interrupted`. 엔진을 되돌려도 다시 진입하지 않음 | 1 | 0, 종결 |
| R07 | N · 재개된 적 없는 생애의 R01에서 수동 재검수, 그 job도 CLI 부재. 대기 중인 보정을 닫는 곳은 `resume_environment_reviews` | 보정은 `superseded`, 보정 행 삭제. 수동 job의 대기 영수증으로 재개 1건 | 0 → 1 | 0, 종결 |
| R08 | N · R01을 여러 번 거친 보정이 예약 전에 중단 | claim 한도에서 `requeue_exhausted` | 0 | 0, 종결 |
| R09 | R · 진입 없이 닫힌 보정 행 | 바꾸지 않음. 수동 재검수 가능 | 0 | 0, 종결 |
| R10 | N · 종결과 보정 행 변경의 커밋 전 / 후 중단 | 전: job은 claim된 채 남아 회수됨. 후: 둘 다 반영 | 0 | R01 또는 R04 |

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
| job 행 없음 | T/N · 미반환 2회 소진, 검수를 끈 채 보존 기한 경과 | `review_evidence_missing`. 보정 0 | 이전 2, 이후 0 | 0, 종결 |
| job만 남음 | N · 종결 job은 보존 예외로 남고 영수증은 기한 초과 | 영수증 유지, 증거대로 판정 | 증거에 따라 0 또는 1 | 0, 종결 |
| 정산 중단 | N · 정산 커밋 전 / 후 | 전: 사유와 감사 행 0, 다음 pass가 정산. 후: 각 1 | 0 | 0, 감사 행 1 유지 |
| R이 정산한 행 | R · `review_no_unreturned_entry` 기록 | 바꾸지 않음 | 0 | 0, 종결 |

### 보존

| ID | writer · 이력 | 결과 | 호출 | 다음 pass |
|---|---|---|---|---|
| C01 | T→N · `retained:` 생애가 살아 있거나 새 생애로 교체됨, 기한 경과 | TRANSITION·RECOVERY 유지, LINEAGE는 현재 생애 한 행 | 0 | 0, 유지 |
| C02 | T→N · 다른 브랜치만 옛 생애의 바이트를 가짐 | C01과 같음 | 0 | 0, 유지 |
| C03 | N · 옛 생애의 `permanent_deletion`, 새 생애가 살아 있음 | 미정산 유지 | 0 | 0, 유지 |
| C04 | N · C03의 새 생애도 모든 view에서 사라지고 job 정리됨 | 기존 정산이 옛 origin의 행을 삭제 | 0 | 0, 정산 0 |
| C05 | N · 부재 정리 뒤 같은 바이트를 새 inode로 복원, 감사 행 만료, 보정 이력 없음 | 일반 검수 1건(`currentHistoryMissing` 1). 현재 동작 | 1 | 0, 종결 |
| C06 | N · C05에서 진입한 보정 행이 있음 | 재적재 0 | 0 | 0, 종결 |

유지되는 행은 작업 대기가 아니라 증거 보관이다. 열린 job과 유료 경로가 없고 카드 처리를 막지 않는다.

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
- E와 R 행은 `compile/tests/integration/test_review_paid_rights.py`에, 구분 없는 생애의 E 행은 `test_review_forgotten_life.py`에, 종결 사유와 C05·C06·X02는 `test_review_settlement_causes.py`에, P08 무효 출력은 `compile/tests/cells/test_wiki_ledger_history.py`에 둔다. 공통 fixture는 `compile/tests/ledger_fixture.py`다. 상태는 실제 T·R·N writer 자식 프로세스가 쓴다. R writer는 `archived_tag`에 `v1.1.18`을 넘기고, 이 함수는 태그 대신 고정한 커밋을 풀어 태그가 없는 checkout에서도 돈다.
- `tagged_image_history.py`의 `transport` mode는 `extractor_timeout`을 돌려주고, `returned-error-stop`은 영수증 커밋 직후, `unavailable-before-close`와 `unavailable-after-close`는 종결 커밋 전후에 종료한다. 답이나 오류를 돌려주는 mode도 진입을 기록해 유료 합계를 직접 단정한다.
- X01~X04의 단계 격리는 `compile/tests/integration/test_owner_busy.py`에 둔다. C01~C04는 동작을 바꾸지 않아 기존 시험을 쓴다.
- **임의 순서 시험.** 고정 seed로 환경 변경, CLI 부재, 진입 뒤 중단, 예약 전 중단, 반환 오류, 무과금 환급을 섞어 진입 4회 이하와 소진 뒤 새 재개 job 0건을 단정한다. transport 실패를 더한 순서는 16회 이하를 따로 단정하고, 두 상한에 닿는 고정 순서를 하나씩 둔다. 카드 부재, 수동 재검수, 보존 정리를 더한 순서는 진입이 `4 × (1 + 외부 사건 수)` 이하임을 단정한다. 모든 순서는 환경을 세 번 바꾼 뒤 열린 job과 대기가 없고 판정이나 사유가 있으며 더는 진입하지 않음을 단정한다. 구분되는 생애와 구분 없는 생애를 번갈아 쓴다.
- **시계.** `test_wiki_ledger_lifecycle.py`는 전역 시계를 바꾸지 않는다. 휴지통 영수증의 만료 시각은 원장에 쓰인 `updated_ns`에서 계산하고, writer 재시도는 `backfill_work`의 `time` 이름만 오프셋을 더해 흐르게 한다. 쓰는 곳이 하나라 공용 clock은 두지 않는다. 보존 기한은 정리 함수의 `now` 인자로 넘긴다. 같은 초 충돌을 일부러 만드는 `test_automatic_recheck.py`의 고정 시각과 다른 도메인의 patch는 그대로 둔다.
- **v1.1.17 시험 지원 코드.** `test_wiki_ledger_lifecycle.py`는 `ReleasedWriter` 대신 `archived_tag`를 쓴다. 이 함수는 `memvane/`와 `package.json`만 풀어 `tests.support`가 저장소 쪽에서 온다. `ReleasedWriter`는 학습·runtime 시험이 태그 전체의 import를 쓰므로 바꾸지 않는다.

## CGC 영향

`1119-ledger-edges` 인덱스에 Cypher `CALLS`와 `find_importers`를 돌렸다. 제품 / 시험 호출부다.

| 바꾸는 기호 | 제품 호출부 | 시험 호출부 |
|---|---|---|
| `_queue_unsettled` | `reconcile_reviews`, `reload_reviews` | 0 |
| `_classify_payload` | `_queue_unsettled` | 0 |
| `_review_payload_status` | `_suppression_status` → `_classify_payload` | 0 |
| `_closed_unreturned_job`, `_unreturned_job_evidence` | `recovery_admission` | 0 |
| `recovery_admission` | `_classify_payload`, `_classify_unsettled`, `_resolve_review_status` | 0 |
| `write_review_suppression`(호출만 추가) | 13 | 0 |
| `_process_claimed_review` | `wiki_verify_worker.run` | 0. `run` 경유 |
| `finish_recovery_review` | `finish_verify_job` | 0 |
| `resume_environment_reviews` | `wiki_verify_worker.run` | `test_automatic_recheck.py` |
| `_insert_job`(소비 추가) | `plan_jobs`, `append_jobs`, `append_first_review`, `finish_claim`, `_queue_unsettled`, `_append_manual`, `queue_recovery`, `import_v1_ledgers`, `reserve_followup`, `consume_plan_entry` | 0 |
| `_promote_pruned_verify_verdicts` | `prune_terminal` | 0. `prune_terminal` 경유 |
| `_append_manual` | `append_compile_unless_open`, `append_verify_unless_open` | 0 |
| `claim_verify_batch`(대체된 보정 행 삭제) | `wiki_verify_worker.run` | CGC 4. `rg`로 시험 파일 17개 |
| `bind_first_review`(바꾸지 않음, 소비는 그 뒤) | `_queue_unsettled`, `_append_manual` | 0 |
| `finish_verify_job` | `_finish_claim_report` | CGC 0. 실제 큐 시험이 간접 실행 |
| `_obsolete_progress` | `maintain` → `_retention_pass` | 0. `maintain` 경유 시험이 있음 |
| `_run_verify_pass` | `_main_locked` 3곳 | `test_wiki_ledger_history.py`, `test_superseded_revision.py`, `test_owner_busy.py`, `test_review_settlement_causes.py` |
| `_print_busy_report` | `_main` | `test_wiki_ledger_history.py`, `test_owner_busy.py` |
| `isolated_step`, `STEP_FAILED`, `_verify_diagnostic`(신규 모듈 `compile/verify_steps.py`) | `_run_verify_pass` 3곳. `_verify_diagnostic`은 `isolated_step` | 0. `_run_verify_pass` 경유 |
| `consume_environment_wait`(신규) | `_insert_job` → `_bind_review` | 0. 삽입 지점 경유 |
| `close_retry`, `held_recovery`(신규) | `finish_verify_job` | 0. 실제 worker 경유 |
| `settle_superseded_recoveries`(신규) | `resume_environment_reviews`, `claim_verify_batch` | 0. 실제 worker 경유 |
| `wait_superseded`(신규) | `_promote_pruned_verify_verdicts` → `_is_spent_wait` | 0. `prune_terminal` 경유 |
| `_same_life`(신규) | `_same_ordinary_review`, `consume_environment_wait` 2곳, `wait_superseded`, `_verify_jobs_status` | 0. 실제 worker 경유 |
| `_review_life`(신규) | `consume_environment_wait`, `_resume_spent`, `wait_superseded` | 0. 실제 worker 경유 |
| `_recovery_used`(신규) | `recovery_admission`, `_resume_spent` | 0. 실제 worker 경유 |
| `_verify_jobs_status` | `review_reload._classify_payload` | 0 |
| `_is_halted_outcome` | `_generated_bucket`, `_closed_detail_key` | 0 |
| `_has_result`(신규) | `_is_halted_outcome`, `_is_legacy_unverified`, `_generated_bucket`, `_closed_detail_key` 2곳 | 0 |
| `_is_legacy_unverified` | 같은 파일 2곳, `wiki_actions`의 `_arm_bulk_review`, `_bulk_candidates`, `_single_preview`, `wiki_adapters.legacy_reverify_unqueued` | 0 |
| `match_card_outcome`(반환값 그대로) | `OutcomeIndex.match`, `wiki_adapters.wiki_card` | 0 |
| `_quick_is_generated`, `_record_generated_detail`(동작 유지) | 같은 파일의 집계 | 0. `run-wiki` 경유 |

`verify` 큐에 행을 넣는 지점은 모두 `_insert_job`을 지난다. CGC의 호출부 5곳과 `rg "_insert_job\("`로 찾은 나머지를 합쳤다.

| 삽입 지점 | 넣는 job | 대기 영수증 |
|---|---|---|
| `review_reload._queue_unsettled` | 재개, 무과금 재등록, 이력을 잃은 카드의 검수 | 소비 |
| `review_reload._queue_unsettled`(`resume_pass`) | 저장된 통과 판정의 게시 재시도 | 소비. 대기와 판정은 같은 키를 쓰므로 함께 있지 않음 |
| `store._append_manual` ← `append_verify_unless_open` ← `manual_requeue` | 수동 재검수 | 소비 |
| `queues.append_jobs` ← `review_queue.enqueue_review`, `ledger_queue` | 새 카드 바이트의 검수, 교체 | 일반 검수면 소비 |
| `queues.append_first_review` ← `review_queue.publish_first_card` | 첫 검수 | 소비를 거치지만 구분되는 생애에서는 job의 origin이 새것이라 지울 행이 없음(E24) |
| `queues.plan_jobs`, `queues.finish_claim` | 호출자가 넘긴 행 | 일반 검수면 소비 |
| `decisions.import_v1_ledgers` | v1 원장의 미종결 검수 | 일반 검수면 소비 |
| `review_recovery.queue_recovery` | 보정 | 건드리지 않음. 대기 중에는 보정을 넣지 않음 |
| `verify_queue.reserve_followup`, `verify_queue.consume_plan_entry` | 자동 재검수 | 건드리지 않음 |

`review_recovery`의 importer는 `decisions`, `queues`, `retention`, `review_reload`, `verify_queue`다.

**CGC가 놓친 부분.** `prune_absent_progress`는 시험 호출부 1곳만, `record_permanent_deletions`, `collect_permanent_deletions`, `settle_permanent_deletions`, `settle_absent_proofs`는 0건으로 나온다. `api.py`의 지연 import와 중첩 함수 안의 호출이 빠진다. `rg`로 `wiki_trash_apply.py`의 정산·휴지통 writer와 `wiki_compile_worker._retention_pass`를 확인했다. `maintain`은 이름이 같은 학습 함수와 `pipeline/api.py`의 다른 함수가 섞여 나와 `rg`로 걸렀다.

| 기록 | writer | reader |
|---|---|---|
| `verify_verdict`, `verify_proof` | `write_review_suppression`과 그 호출자 13곳, `record_terminal_verdict`, `migrate`. R도 같음 | `_suppression_status`, `match_verify_outcome`, 보존 정리, UI |
| `paid_attempt` (`verify:`) | `track_paid_attempt`, `note_transport_failure`. T·R 같은 함수, T에는 `unreturnedEntries`가 없음 | `_unreturned_job_evidence`, `verify_never_entered`, `_released_unavailable_first`, `_obsolete_progress` |
| `verify_jobs`의 `deferred/requeue_exhausted` | `_process_claimed_review`(`replace`, N은 보정 포함) | `resume_environment_reviews`, `_environment_review_rows`, `has_waiting_work`, `work_availability`, `_open_review_blocks`, UI 열린 job 집계. 종류를 가리지 않음 |
| job payload `_environmentResume`(신규) | `_queue_unsettled` | 재개권 소진 판정(`finish_verify_job`). T·R 행에는 없음 |
| `verify_recheck` | `write_receipt` 호출자 | `_current_recheck_status`, `bind_first_review` |
| `review_recovery` | `queue_recovery`, `finish_recovery`. N은 진입 없는 종결에서 삭제 | `recovery_admission`, `paid_review_allowed` |
| `card_image_transition` | `published_image`, `_convert_card`, `repin_image` | `repin_image`, 정산 삭제, 종류별 개수 요약 |
| `card_lineage` | 위 셋 | `image_lineage` → 검수 판정, 원장 조회 |
| `permanent_deletion` | `record_permanent_deletions`, `_settle_permanent_deletion` | `collect_permanent_deletions`, `has_permanent_deletion_receipts` |

`review_reload.py`는 800줄이다. 새 판정은 `review_recovery.py`에 둔다.

## 사용자 결정

2026-12-23에 확정한 결정이다.

1. **두 번째 환경 변경.** 이미 유료 진입이 있던 생애·입력에는 보정 1건만 연다.
2. **정산 사유의 화면 의미.** 정산된 카드를 사유와 함께 「자동 중단」으로 집계한다. 수동 재검수는 계속 가능하다.
3. **증거 없는 `unpaid_close`.** 정산 사유를 두지 않고 일반 검수로 돌려보낸다.
4. **보존 행과 옛 영수증의 회수.** 1.1.19에서 하지 않고 다음 버전으로 미룬다. 살아 있는 생애의 TRANSITION도 줄이지 않는다.

새 설정 키, 새 저장소, 새 `suppressions` kind는 없다.

## 확인하지 못한 것

- 상한은 가짜 provider와 엔진 하나로 잰 값이다. 임의 순서 시험은 종료 증명이 아니라 표본이다.
- X02의 `remaining` 보고가 만드는 wake 수는 시험으로 묶지 않았다. 재시도 간격은 바꾸지 않은 기존 wake 정책이 정한다.
- 화면 문구는 타입 검사와 빌드로만 확인했다. 브라우저에서 보지 않았다.
