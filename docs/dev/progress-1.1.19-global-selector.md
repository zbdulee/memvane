# 1.1.19 전역 Selector 일정·admission·즉시 학습 설계

대상은 [ROADMAP](../ROADMAP.md) 1.1.19의 「전역 Selector 일정의 남은 경계」, 「자원 admission과 전역 Selector」, 「전역 Selector 즉시 학습」이다. 이 문서는 설계이고 제품 코드는 `v1.1.18`과 같다. 파일:줄은 `8d444069` 기준이며 `global_selector*.py`는 `memvane/learning/context_learning/`에 있다.

근거 표기: **재현**은 합성 fixture에서 실행해 관측한 값, **코드**는 읽고 판정한 값이다. 재현에는 가짜 trainer와 주입 시계를 쓴다. 실제 학습·모델 로드·유료 호출은 없다.

## 결론

세 항목은 규칙 하나를 공유한다.

> **원장의 만기는 모든 의무의 만기 중 가장 이른 값이고, 그 값을 바꾸는 것은 증거뿐이다.** 증거는 새 gold 세대, pass의 정산, 갱신 정산, 사용자의 즉시 학습 승인 넷이다. 전역 wake는 원장 만기가 지났을 때만 pass를 연다.

- 미정산 갱신에 막힌 일은 만기가 없다(보류). 정산이 일정을 한 번 당긴다.
- 끝까지 읽은 scan은 pass가 정산한다. 그러면 지난 scan 만기는 「아직 읽지 않은 입력」만 뜻하고, 열린 job 옆에서도 그대로 셀 수 있다.
- 즉시 학습은 만기를 현재로 쓰는 한 번의 원장 쓰기다. 새 wake kind, settings 키, 즉시 실행 표시가 필요 없다.

## ROADMAP 주장 판정

### 전역 Selector 일정의 남은 경계

| 주장 | 판정 | 근거 |
|---|---|---|
| 정산되지 않는 갱신에서 3시간마다 빈 pass | 맞다 | 재현: pass 5회, 간격 모두 10,800초, trainer 0. `_finish_schedule`(`global_selector.py:513`)이 `pending_renewals`만으로 다음 scan을 남긴다. 상위 버전 소유이면 `_request_owned`가 `version_behind`로 건너뛴다(`selector_maintenance.py:190`) |
| 판정 없는 sweep 대상이 tick마다 만기를 당김 | 맞다 | 재현: tick 3회 모두 만기가 약 3시간 뒤에서 현재로 바뀌고 `scheduleSeq`가 1씩 는다(경로 증명·요청은 대역). `global_selector_sweep.py:63` |
| 미정산 namespace의 열린 job이 다른 scan을 하루까지 늦춤 | 맞다 | 재현: job만 의무로 잡히고 다음 만기가 60초에서 두 배씩 늘어 86,400초가 된다. pass 13회, trainer 0. `global_selector_wake.py:162-166` |
| I24 전용 회귀가 없다 | 맞다 | 코드: `progress-1.1.18-global-selector.md`의 I24 행이 「전용 회귀 없음」이고 시험에도 혼합 job·journal 칸이 없다 |
| J20 부하성 실패 | 미확인 | 실패를 재현하지 않았다. `admitted_index == [0]` 단정(`test_selector_optimizer_boundary_1118.py`)은 trainer 결과를 메시지에 담지 않아 실패 원인을 가를 수 없다 |

### 자원 admission과 전역 Selector

| 항목 | 판정 | 근거 |
|---|---|---|
| P2-1 handoff 직렬화 | 맞다 | 재현: gold 1건을 읽은 handoff가 2건을 읽은 handoff보다 늦게 쓰면 `inputDigest`가 옛 세대로 돌아가고, 같은 입력의 세 번째 handoff가 wake를 다시 낸다. offer와 digest 쓰기 사이 중단은 wake와 만기가 남아 trainer 1로 정상 회복한다. `global_selector.py:707-722` |
| P2-2 새 gold와 보류 | 맞다(범위가 좁다) | 재현: 하루 보류 중 새 gold를 넘겨도 원장 만기는 86,400초 뒤 그대로다. handoff가 낸 wake가 살아 있으면 그 wake가 곧 pass를 연다. wake가 사라지거나 그 pass가 미뤄질 때 늦어진다 |
| P2-3 벽시계 역행 | 맞다 | 재현: scan 보류 3,840초 상태에서 하루 역행하면 `nextCheckAtEpoch` 보정이 보류 상태 문자열을 바꿔 보류가 풀리고, 다음 보류가 60초부터 다시 시작한다. 코드: job 보정은 `job_id`만 조건으로 쓴다(`global_selector_wake.py:85,94`) |
| P2-4 손상 값 | 맞고 더 심하다 | 재현: 문자열 `until`·`backoff`는 `TypeError`로 **runtime timer를 끝낸다**(`reconcile_wake`가 잡지 않는다). `backoff`가 매우 크거나 무한이면 영구 보류, 음수면 0초 보류가 되어 매 tick 깨운다. 손상된 `inputDigest`는 다음 handoff가 교체한다 |
| P2-5 overflow 승격 | 맞다 | 재현: 원장 만기가 10,700초 뒤인데 승격 행의 만기는 현재이고 사유가 없다. pass 1회가 `waiting_interval`로 끝난다. trainer 0. `runtime_work.py:292-301` |
| P2-6 공유 admission | 맞다 | 재현: 자원 관측이 거절되면 handler 0회, 12번 60초를 자고 행이 남으며 후속 worker 기동 1회. `runtime_work.py:337-370,697-716` |
| P3-1 만기 표시 | 맞다 | 코드: 화면 값은 `nextCheckAtEpoch`와 최신 job의 `retry_at`이다. 보류, 저널, 오래된 열린 job은 나오지 않는다(`global_selector_read.py:417-440`) |
| P3-2 family 자격 | 맞다 | 재현: manifest의 gold 참조를 없는 사례로 바꿔도 `due_block_family`가 family를 돌려주고 실패 수가 0으로 재설정된다 |
| P3-3 점검 범위 | 맞다 | 재현: 만기 전 점검 1회가 쓰기 연결 1개를 연다. 코드: 모든 job과 소비 행을 읽고 `_db`가 연결마다 DDL을 실행한다 |
| P3-4 단정 보강 | 맞다 | 코드: R02·R06·R13·R16의 주석이 빠진 단정을 적고 있다 |

ROADMAP에 없는 손상 칸도 재현했다. 모두 commit 2 범위다.

- `global-schedule.json`이 잘린 JSON이면 점검은 계속 「확인 불가」를 돌려주고 wake를 내지 않으며 handoff는 예외로 끝난다. 스스로 회복하지 않는다.
- `nextCheckAtEpoch`가 문자열이면 첫 점검이 의무를 지운다. 다음 새 gold까지 학습하지 않는다.
- `namespace-sweep.json`이 손상되면 sweep이 매 tick 실패하고 회복하지 않는다.
- 차단 job의 `updated_at`이 문자열이면 timer가 `TypeError`로 끝난다.

### 전역 Selector 즉시 학습

- wake만 넣으면 학습하지 않는다. 재현: scan 만기가 2시간 30분 뒤면 pass 1회, `waiting_interval`, trainer 0. 만기를 현재로 쓰면 wake를 두 번 넣어도 큐 행 1, pass 1, trainer 1, `applied`다.
- 재시도를 기다리는 job은 일정만 당겨도 `waiting_interval`이다. job의 `retry_at`까지 당겨야 trainer 1이다(재현). `_ensure_trained`가 job 행이 있으면 그 `retry_at`을 읽기 때문이다(`global_selector.py:427-433`).
- 새 gold가 없으면 `no_new_gold`, trainer 0이다(재현).
- **판정: 일정 파일에 즉시 실행 표시를 두지 않는다.** 만기 자체가 표시다.

## 설계

### 1. 만기 계산 (`global_selector_wake.py`)

1. `_owed_db`는 저널, 열린 job, 재장전 대기, scan의 만기를 모두 모아 최솟값을 고른다. 열린 job이 scan을 가리는 분기를 없앤다. 열린 job끼리의 순서(`ordered_open_jobs`)는 유지한다.
2. 기여 namespace가 미정산이면 그 저널·job은 의무에서 뺀다. 이미 있던 보류 행은 지운다. 저널이 빠지면 적용을 기다리는 다른 `trained` job도 뺀다. 적용 자리가 하나이기 때문이다. 다른 namespace의 학습은 계속한다.
3. 보류 상태는 job·저널이면 `[status, attempts, failures, reason, cycle, journal, inputDigest]`, scan이면 `[inputDigest]`다. 만기 값은 상태에 넣지 않는다.
4. 보류 행은 `until`이 유효한 시각이고 `60 ≤ backoff ≤ 86,400`일 때만 쓴다. 아니면 없는 행으로 보고 다음 보류가 덮어쓴다.
5. 보정 쓰기는 읽은 `status`·`retry_at`·`updated_at`을 조건으로 건다. 바뀌었으면 쓰지 않고 다음 점검이 다시 본다. 숫자가 아닌 `updated_at`은 현재 시각으로, 숫자가 아닌 `failures`·`attempts`는 재장전 불가로 본다.
6. 점검은 읽기 전용 연결로 계산하고 보정이 필요할 때만 쓰기 연결을 연다. job은 열린 상태와 재장전 후보만, 소비 행은 그 job의 evidence key만 primary key로 읽는다.

### 2. scan의 정산 (`global_selector.py`)

- inventory를 끝까지 읽은 pass는 자기 `scheduleSeq`로 scan을 정산한다. job을 남기고 끝나면 scan 만기를 비운다. 남은 fresh gold는 그 job이 적용되거나 차단될 때 `remaining_fresh`가 다시 만기로 만든다. job 없이 자원으로 미뤄지면 지금처럼 재시도 시각을 scan 만기로 쓴다.
- pass 도중 handoff가 들어오면 sequence가 달라져 정산이 쓰이지 않고 새 만기가 남는다.
- inventory를 확인하지 못해 보존한 scan(`preserve`)은 그대로 두고 `settle_pass`가 보류한다. 보류하지 않으면 1항 때문에 tick마다 pass가 열린다.
- scan 정산은 보류 행 `scan`을 먼저 지우고 일정을 쓴다. 그 사이 중단되면 만기가 남아 pass 1회가 다시 돈다.
- `_finish_schedule`은 `pending_renewals`만으로 만기를 남기지 않는다. 단 sweep 파일에 기록되지 않은 미정산 namespace가 있으면 3시간 만기를 유지한다. `remember_target`이 잠금이나 상한 때문에 기록하지 못한 경우다.

### 3. 갱신 대기 (`global_selector_sweep.py`)

- `namespace-sweep.json`에 `unsettled` 목록을 더한다. 대상 중 갱신이 아직 정산되지 않은 namespace다. `renewal_execution_changed`처럼 stamp만 지켜보는 대상은 넣지 않는다. 넣으면 철회 확인이 멈춘다.
- tick은 만기를 쓰지 않는다. 만기는 namespace가 `unsettled`에 새로 들어가거나 빠질 때 한 번만 현재로 쓴다. 순서는 일정, 그다음 sweep 파일이다. 사이에서 중단되면 다음 tick이 같은 쓰기를 반복하고, 추가 pass는 최대 1회다. pass 안에서 `remember_target`이 넣은 항목은 만기를 쓰지 않는다.
- 상위 버전 소유와 학습 끔 대기는 요청 없이 대상에 남긴다. `selector_maintenance`에 이 두 사유를 쓰기 없이 판정하는 함수를 두고 `_request_owned`도 같은 함수를 쓴다. 대상을 버리면 pass가 다시 등록하는 순환이 생기고, 요청을 계속하면 tick마다 진단 행이 쌓인다.
- `_renewal_status`는 `pending`을 돌려주는 모든 분기에서 `remember_target`을 부른다.
- 손상된 sweep 파일은 빈 상태로 보고 현재 버전의 열거를 다시 한다.

### 4. handoff와 일정 파일 (`global_selector.py`, `global_selector_apply.py`)

- handoff는 inventory 전에 `scheduleSeq`를 읽고, 만기와 `inputDigest`를 일정 잠금 안에서 한 번에 비교·기록한 뒤 wake를 낸다. sequence가 다르면 inventory부터 한 번 더 읽는다. 또 다르면 `global_schedule_busy`로 기존 `defer_inventory` 경로에 맡긴다.
- `write_schedule`에 `expect_seq`를 더한다. `complete_scan_seq`와 달리 만기는 `min`으로 합친다.
- `inputDigest`는 소문자 SHA-256 형식일 때만 인정한다. `null`이 아닌 잘못된 `nextCheckAtEpoch`는 현재 만기로 본다.
- 형식이 손상된 일정 파일은 점검이 Selector 잠금 아래에서 `nextCheckAtEpoch=now`인 새 파일로 바꾼다. sequence는 `int(now)`에서 시작해 옛 pass의 정산과 겹치지 않는다. 소유자·권한·링크 검사에 실패한 파일은 바꾸지 않고 사유를 남긴다.

### 5. wake 처리와 admission (`global_selector.py`, `memvane/runtime/`)

- `run_wake`는 행의 사유와 무관하게 읽기 전용 원장을 먼저 본다. 만기가 없거나 뒤면 pass 없이 ACK한다. `released_delay_not_due`의 `delayed` 조건을 없애는 변경이고, 승격 행과 v1.1.16 지연 행이 같은 규칙을 탄다. 새 gold는 handoff가 scan 만기를 현재로 쓰므로 열린 job의 재시도가 뒤여도 pass가 열린다.
- 공유 자원 판정은 ACK 판정 뒤로 옮긴다. `drain`은 `global-selector`를 바로 실행하고 `admit` 호출자를 행에 실어 준다. `run_wake`는 만기가 지난 경우에만 이를 부르고, 거절이면 `WakeRetry(사유, 60~300초)`를 돌려준다. worker는 자지 않고 뒤 행으로 넘어간다.
- **공유 판정 자체는 없애지 않는다.** 적용 단계의 모델 로드(`service_load_verifier` → `handle_apply_command`)는 우선순위와 compute 잠금만 보고 메모리를 판정하지 않는다. `needs_compute_admission`에서 kind만 빼면 `trained` job의 적용이 메모리 판정 없이 시작한다.
- `learning`·`auto`는 60초 안의 대기를 유지한다. 예산이 끝날 때 거절된 행의 만기를 60~300초 뒤로 옮겨 후속 worker 연속 기동을 막는다. 시도 수는 늘리지 않는다.
- `reconcile_wake`는 `TypeError`도 잡는다. 값 검증이 우선이고 이 처리는 다른 프로젝트의 timer가 함께 죽지 않게 하는 경계다.

### 6. 표시와 family (P3)

- `inspect_global_state`에 `owed: {kind, dueAt, jobId}`를 더한다. `kind`는 `apply`·`train`·`rearm`·`scan`·`renewal`이다. 값은 `wake.owed(write=False)`에서 온다. 의무가 없고 `unsettled`가 있으면 `renewal`이고 `dueAt`은 비운다.
- `due_block_family`는 `verify_contributors`로 gold 참조까지 확인한다. 철회가 증명된 차단 job은 `superseded`로 닫는다. 건너뛰기만 하면 만기가 남아 빈 pass가 매일 반복된다. 잠금·I/O 때문에 확인하지 못하면 닫지 않고 보류한다.

### 7. 즉시 학습

서버 로직은 새 `global_selector_manual.py`에 두고 기존 `learning-shared` 명령의 `global-train-preview`, `global-train-apply <sha>`로 부른다.

**미리보기**는 원장과 일정을 바꾸지 않는다. 다만 inventory 확인이 갱신 대상을 sweep 파일에 기록할 수 있어 읽기 전용 모드에서는 미리보기도 403이다.

| 판정 | 조건 | 승인 |
|---|---|---|
| `ready` | 만기가 있는 scan, 재시도 대기 job, 적용 대기 job·저널 | 가능 |
| `already_training` | `global-selector.lock`이 잡혀 있다 | 불가 |
| `no_new_gold` | 원장에 의무가 없다 | 불가 |
| `renewal_pending` | 미정산 갱신에 막힌 의무만 있다 | 불가 |
| `blocked` | trainer 실패 3회 뒤 재장전 대기. 재개 시각을 함께 준다 | 불가 |
| `revocation_check` | 철회 재확인 대기 job만 있다 | 불가 |
| `no_eligible_projects` | 기본 학습 등록 프로젝트가 없다 | 불가 |

- 메모리 값은 학습 시작과 같은 `admission_view`로 구한다. 가용량, 시작 기준(`minAvailableMib` + 추정치), 측정 peak와 그 출처, 판정과 사유를 준다.
- 자원 판정은 공유 정책과 학습 정책을 순수 함수 `decision()`으로 각각 보고 더 엄격한 결과를 쓴다. 회복 대기 파일은 읽기만 한다. `Coordinator.check`는 그 파일을 쓰므로 부르지 않는다. 보류 판정이어도 승인할 수 있다. 시작 시점에 다시 판정하기 때문이다.
- `previewSha256`은 의무의 종류와 id, job의 상태·시도·실패 수, `inputDigest`를 묶는다. 메모리와 만기는 넣지 않는다. 넣으면 확인하는 사이 항상 달라진다.

**승인**은 Selector 잠금을 비차단으로 잡고 같은 digest를 다시 계산한다.

1. job이면 `retry_at`을 현재로 쓴다. 읽은 상태와 `retry_at`이 조건이고 철회 재확인 대기는 제외한다. 그 job의 보류 행도 같은 트랜잭션에서 지운다.
2. 일정을 `reconcilePending=true`로 쓴다. scan이면 만기를 현재로 쓰고 `scan` 보류 행을 지운다.
3. 잠금을 놓고 기존 `global-selector` wake를 낸다. 큐가 가득 차도 원장 만기는 남고 timer가 다시 낸다.

중복 클릭은 학습 전이면 같은 값을 다시 쓰고 큐 행 1개를 유지한다. 학습 중이면 `already_training`, 끝난 뒤면 `preview_changed`다. 어느 경우에도 trainer는 1회다. 첫 색인 행이 있으면 그 행이 먼저 실행된다.

job이 없는 자원 보류는 사유가 진단 로그에만 남는다. 일정 파일에 `deferReason`을 더해 `_defer_before_start`가 만기와 함께 쓰고, 다음 정산이 지운다. 화면은 이 값을 읽는다.

**화면 요소**(배치는 ui-copy 레인의 Runtime 구조를 따른다)

- 전역 Selector 영역의 `즉시 학습` 버튼. 읽기 전용이면 숨기고, 승인할 수 없는 상태면 끄고 이유를 보인다.
- 기존 확인 창에 가용 메모리, 시작 기준, 측정 peak(없으면 「측정 전, 정책 상한 기준」), 지금 판정과 사유, 대상 작업.
- 승인 뒤 「학습 요청됨」. 보류되면 사유와 다음 시각. 앞선 작업이 있으면 대기 안내.
- 상태 줄에 원장 만기와 작업 종류(P3-1).

### UI 줄 수 상한

`memvane/ui`의 시험 밖 Python은 7,988줄이고 상한은 8,000줄이다.

| 상태 | 줄 수 |
|---|---:|
| 기준, first-index, ui-copy | 7,988 |
| ledger-edges(`54d08531`) | 7,994 |
| wiki-lint(`67da41eb`) | 8,000 |
| 위 레인을 모두 합침 | **8,006** |

두 레인의 합만으로 상한을 넘는다. 이 레인은 상한을 올리지 않고 `action_handlers.py`의 반복을 합친다. 쓰기 확인과 본문 읽기 5곳을 `_writable_body`로, 실행·409·방송·200 꼬리 3곳을 `_apply`로 모으면 490줄에서 468줄이 되고, 새 처리기 2개와 경로 2개를 더해 485줄이다(메모리 안 시제품으로 센 값, 동작 시험은 하지 않았다). 합계는 8,001줄이라 1줄이 더 필요하다. 설정 적용의 같은 꼬리도 `_apply`로 옮겨 약 9줄을 더 줄인다(추정). 만기 표시는 기존 DTO를 그대로 통과하므로 UI Python이 늘지 않는다. `server.py`(800줄)는 건드리지 않는다.

## 상태 조합표

`D`는 pass를 연 횟수, `T`는 trainer 호출 수다. 유료 호출은 모든 칸에서 0이다. 만기의 「없음」은 표에 적은 증거가 오기 전까지 pass가 없다는 뜻이다. 모든 칸의 입력은 현재 writer 또는 `v1.1.18` writer가 쓴 행이다. 손상 칸은 그 행의 값만 바꾼다.

### 일정과 갱신

| ID | 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| S01 | 상위 버전이 갱신 소유, 다른 대상 없음 | 첫 pass가 제외를 기록하고 scan 정산 | 1 | 0 | 없음. 정산 또는 새 버전이 당김 |
| S02 | S01에서 tick 100회 | 일정 바이트와 sequence 그대로, 요청·진단 행 0 | 0 | 0 | 없음 |
| S03 | 판정 없는 대상, scan 만기가 뒤 | 만기 유지. 갱신 요청만 10분 하한으로 진행 | 0 | 0 | 원래 만기 |
| S04 | 갱신이 `renewed`로 정산, gold 있음 | 만기 현재, 대상 제거 | 1 | 1 | 남은 gold가 있으면 +3시간, 없으면 없음 |
| S05 | S04에서 일정 쓰기 뒤, sweep 쓰기 전 중단 | 다음 tick이 같은 쓰기 반복 | 1~2 | 1 | S04와 같음 |
| S06 | 재승인 필요 또는 학습 끔으로 정산 | 만기 현재. 기여 job은 기존 확인 절차 | 1 | 0 | 철회 재확인이 있으면 그 시각, 없으면 없음 |
| S07 | 미정산 A의 열린 job, B에 새 gold | A 보류, B 학습·적용 | 1 | 1 | 없음. A 정산이 당김 |
| S08 | 미정산 A의 저널, B에 새 gold | B 학습 뒤 `trained`로 대기, 저널 유지 | 1 | 1 | 없음. A 정산이 당김 |
| S09 | S08에서 A 정산 | 저널 적용 뒤 B 적용 또는 대체 | 2 | 0 | 없음 |
| S10 | I24: A+B 혼합 `trained` job, A 미정산 | B 단독 학습·적용 1. A 정산 뒤 혼합 job `superseded` 1 | 2 | 1 | 없음 |
| S11 | I24: A+B 혼합 저널, A 미정산 | B 단독 학습·저장 1. A 정산 뒤 혼합 저널 적용 1, B 단독 job `superseded` 1 | 3 이하 | 1 | 없음 |
| S12 | sweep 잠금 경합으로 미정산 대상을 기록하지 못함 | 3시간 만기 유지, 다음 pass가 기록 | 1 | 0 | +3시간, 기록되면 없음 |
| S13 | `renewal_execution_changed`만 지켜보는 대상 | 보류하지 않음. 기여 job은 철회 확인 진행 | 기존 | 0 | 기존 |

### handoff와 중단

| ID | 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| H01 | 옛 inventory의 handoff가 늦게 씀 | sequence 불일치, 다시 읽고 새 세대 유지 | 1 | 1 | 적용 뒤 S04 |
| H02 | 같은 세대의 handoff 반복 | 쓰기 0, wake 0 | 0 | 0 | 그대로 |
| H03 | 두 번 연속 sequence 불일치 | `defer_inventory` 만기를 남김 | 1 | 1 | 현재 |
| H04 | 일정 쓰기 전 중단 | 프로젝트 worker의 wake가 다시 handoff | 1 | 1 | 현재 |
| H05 | 일정 쓰기 뒤, offer 전 중단 | timer가 wake를 냄 | 1 | 1 | 현재 |
| H06 | offer 뒤 중단 | 큐 행 1개 유지 | 1 | 1 | 현재 |
| H07 | pass 도중 handoff | 옛 pass의 정산은 쓰이지 않음 | 2 | 2 이하 | 현재 |
| H08 | 열린 job의 재시도가 뒤, 새 gold 도착 | scan 만기로 pass. 새 배치 학습, 증거 없는 옛 job은 대체 | 1 | 1 | 적용 뒤 S04 |
| H09 | job·저널이 하루 보류, 새 gold 도착 | 세대가 바뀌어 보류 무효, 한 번 다시 시도 | 1 | 1 이하 | 다시 막히면 60초 |
| H10 | job 행 쓰기 뒤, 일정 정산 전 중단 | 지난 scan이 남아 pass 1회가 정산 | 1 | 1 이하 | job 만기 |
| H11 | 보류 행 삭제 뒤, scan 정산 전 중단 | 만기가 남아 다시 scan | 1 | 1 이하 | 정산 결과 |
| H12 | 큐 포화 | 원장 만기 유지, 등록 실패 보류 | 0 | 0 | 60초부터 두 배, 하루 상한 |

### 시계와 손상

| ID | 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| C01 | scan 보류 중 하루 역행 | 보류 상태 유지, 끝을 `now + backoff`로 한 번 보정 | 0 | 0 | `now + backoff`(scan 만기가 더 뒤면 그 값) |
| C02 | job `retry_at`이 3시간보다 뒤 | 조건부로 `now + 3시간` | 0 | 0 | +3시간 |
| C03 | C02의 보정과 다른 쓰기가 경합 | 보정 버림, 다음 점검이 다시 봄 | 0 | 0 | 새 값 |
| C04 | 재장전 대기 job의 `updated_at`이 미래 | 현재로 한 번 보정 | 0 | 0 | +하루 |
| C05 | 문자열·무한·범위 밖 보류 행 | 없는 행으로 봄. timer 유지 | 1 | 1 이하 | 다시 막히면 60초 |
| C06 | 잘못된 `inputDigest` | 없는 값으로 봄. 다음 handoff가 교체 | 1 이하 | 1 이하 | 현재 |
| C07 | 잘못된 `nextCheckAtEpoch` | 현재 만기로 봄 | 1 | 1 이하 | 정산 결과 |
| C08 | 잘린 일정 파일 | 새 파일로 교체, 만기 현재 | 1 | 1 이하 | 정산 결과 |
| C09 | 권한·링크가 안전하지 않은 일정 파일 | 바꾸지 않음. 사유 기록 | 0 | 0 | 운영자가 고칠 때까지 없음 |
| C10 | 손상된 sweep 파일 | 다시 열거, 만기 한 번 현재 | 1 | 1 이하 | 정산 결과 |
| C11 | 숫자가 아닌 `updated_at`·`failures` | `updated_at`은 현재로 보정, `failures`는 최종 차단 | 0 | 0 | +하루 또는 없음 |

C09만 같은 입력에서 계속 멈춘다. 다른 사용자나 링크가 개입한 파일을 자동으로 덮지 않는 보안 경계이고, tick은 pass를 열지 않는다.

### admission과 큐

| ID | 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| A01 | 승격·지연 행, 원장 만기가 뒤 | ACK, 자원 관측 0 | 0 | 0 | 원장 만기 |
| A02 | 승격 행, 새 gold의 scan 만기가 현재 | 자원 통과 뒤 pass | 1 | 1 | 적용 뒤 S04 |
| A03 | 자원 거절, 원장 만기가 뒤 | A01과 같음 | 0 | 0 | 원장 만기 |
| A04 | 자원 거절, 원장 만기가 지남 | 행이 `WakeRetry`로 대기. 후속 worker 0, 시도 수 그대로 | 0 | 0 | 60~300초 |
| A05 | A04 상태에서 뒤에 `laya-sync` 행 | 같은 worker가 이어서 실행 | 0 | 0 | 60~300초 |
| A06 | 공유 판정 통과, 학습 메모리 부족, job 없음 | 일정에 사유와 재시도 | 1 | 0 | 60~300초 |
| A07 | A06이지만 job 있음 | job에 사유와 재시도, 시도 수 그대로 | 1 | 0 | 60~300초 |
| A08 | `trained` job, 공유 판정 거절 | 모델 로드 0 | 0 | 0 | 60~300초 |
| A09 | `learning` 행이 60초 내내 거절 | 만기를 뒤로 옮김, 후속 worker 0 | 0 | 0 | 60~300초 |
| A10 | 차단 job의 gold가 철회됨 | `superseded` | 1 | 0 | 없음 |
| A11 | 차단 job의 gold를 확인하지 못함 | 실패 수 유지, 보류 | 1 | 0 | 60초부터 두 배 |

A06·A07은 자원이 부족한 동안 재시도마다 inventory를 읽는다. 같은 자원 상태를 다시 보는 것이 목적인 재시도라 멈추지 않는다.

### 즉시 학습

| ID | 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| M01 | scan 만기가 뒤, 승인 | 만기 현재, 큐 행 1 | 1 | 1 | 적용 뒤 S04 |
| M02 | 재시도 대기 job, 승인 | `retry_at` 현재, 보류 삭제 | 1 | 1 | 적용 뒤 S04 |
| M03 | 적용 대기 job·저널, 승인 | 적용만 다시 시도 | 1 | 0 | 없음 |
| M04 | 학습 전 두 번 승인 | 두 번째도 `scheduled`, 큐 행 1 | 1 | 1 | M01 |
| M05 | 학습 중 승인 | 409 `already_training`, 쓰기 0 | 0 | 0 | 그대로 |
| M06 | 미리보기 뒤 상태 변경 | 409 `preview_changed`, 쓰기 0 | 0 | 0 | 그대로 |
| M07 | 새 gold 없음, 미정산, 차단, 철회 재확인 | 409와 사유, 쓰기 0 | 0 | 0 | 그대로 |
| M08 | job 쓰기 뒤, 일정 쓰기 전 중단 | 열린 job이 만기. 힌트는 job이 열린 동안 참 | 1 | 1 | 현재 |
| M09 | 일정 쓰기 뒤, offer 전 중단 또는 큐 포화 | timer가 wake를 냄 | 1 | 1 | 현재 |
| M10 | 승인 뒤 부하 증가 | A04·A06·A07. 사유가 화면과 로그에 남음 | 1 이하 | 0 | 60~300초 |
| M11 | 읽기 전용 모드 | 미리보기·승인 모두 403, 버튼 없음 | 0 | 0 | 그대로 |

### v1.1.18이 남긴 행

| ID | 남은 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| U01 | 옛 형식의 보류 행 | 상태가 달라 무효. 막힌 의무는 한 번 다시 시도 | 1 | 1 이하 | 다시 막히면 60초 |
| U02 | 열린 job과 지난 scan 만기 | pass 1회가 scan을 정산 | 1 | 1 이하 | job 만기 |
| U03 | `unsettled` 없는 sweep 파일 | 버전이 달라 다시 열거, 만기 한 번 현재 | 1 | 1 이하 | 정산 결과 |
| U04 | 미정산 갱신의 3시간 만기 | S01로 수렴 | 1 | 0 | 없음 |
| U05 | 만기가 뒤인 overflow·delayed 행 | A01 | 0 | 0 | 원장 만기 |

U01~U04는 업그레이드 pass 1회로 함께 정산된다. 하위 호환 변환은 두지 않는다.

## CGC 영향

CodeGraphContext를 이 worktree 경로로 조회하고 `rg`로 보완했다. 그래프는 `_write_schedule`·`_read_schedule`처럼 별칭으로 부르는 호출과 함수 안 import의 호출 일부를 잡지 않는다. 그런 호출부는 `rg` 결과다. 문서 커밋이라 기호는 바뀌지 않는다.

| 바꾸는 기호 | 제품 호출부 | 시험 호출부 |
|---|---|---|
| `wake._owed_db`, `owed`, `next_due`, `settle_pass` | `_finish_schedule`, `_read_inventory`, `run_cycle`, `schedule_if_needed`, `_reconcile_locked`, `released_delay_not_due` | `global_admission_fixture.py`, `test_global_admission_resync_1117.py`, `test_global_selector.py` |
| `write_schedule`, `read_schedule` | `global_selector.py`의 7곳, `_reconcile_locked`, `_revocation_hold`, `_close_obsolete`, sweep의 `_request`·`reconcile`, `_schedule_summary` | `globalwake`·`globalrecovery`·`history`·`scenario`의 전역 시험, host `test_start_owner_recovery_1117.py`, resident `test_tick_selector_recovery_1117.py` |
| sweep `reconcile`, `_request`, `remember_target` | `reconcile_wake`, `_renewal_status` | `test_selector_historical_world_1118.py` |
| `_request_owned` | `selector_maintenance.request`와 wake 재확인 경로 | `test_selector_historical_world_1118.py`, selector maintenance 시험 |
| `reconcile_wake` | `learning.api.run_automatic_learning` → `app/entry_commands.py` | `global_admission_fixture.py`, resync 시험 |
| `run_wake`, `released_delay_not_due` | `run_automatic_learning` → `app/wiring.py:global_selector` | fixture의 `dispatch`, resync R11·R12 |
| `due_block_family`, `rearm` | `_execute_cycle_locked` | `test_global_admission_wake_1117.py`, `test_m03_learning_job.py`, `test_m04_cycle.py` |
| `inspect_global_state` | `inspect_global_selector` → `learning.api.inspect_project` → `ui/runtime_adapters.py:_global_selector_state` | `test_global_selector.py`, `test_global_admission_ledger_1117.py`, `test_runtime_learning_api.py`, `global-selector-retry.test.mjs` |
| `needs_compute_admission`, `drain` | `drain.admitted`, `_drain_and_rewake` → `_handoff_worker`, `main` | `test_runtime_wake_queue.py`, `test_runtime_resources.py`, `test_host_bundle_handoff.py`, `test_uninstalled_110.py`, `test_admission_matrix_1117.py`, `test_m09_wake.py` |
| `shared.main` | `learning.api.learning_main` → `entry_commands.learning_shared`, `setup_entry._learning_command`, `ui/server.py` | `test_teacher_switch_121.py`, `test_job_telemetry.py` |
| `action_handlers`의 공통 꼬리 | teacher, rollback, restore, settings, cleanup 처리기 | `test_server.py`와 UI action 시험 |

`v1.1.18`과 `8d444069`의 `memvane/`은 같으므로 아래 writer가 태그의 writer다.

| 기록 | writer | reader |
|---|---|---|
| `global-schedule.json` | `write_schedule` 하나 | `read_schedule` 호출부, `global_selector_hint.recovery_pending`(host·resident), 상태 화면 |
| `global_jobs`, `global_cycles` | `_ensure_job_rows`, `_record_train_error`, `_record_fenced`, `_defer_before_start`, `_persist_trained_evidence`, `_record_activated`, `_supersede_obsolete_jobs`, `_record_apply_blocked`, `_revocation_hold`, `_clear_revocation`, `wake.rearm`, 만기 보정 | 만기 계산, 배치 선택, 사례 회전(`_db_rotation_state`), 상태 화면 |
| `global_consumption` | `_record_activated` | `_consumed`, `_consumed_keys`, `_db_rotation_state` |
| `global_wake_holds` | `_hold`, `_held` | `_owed_db`, `_hold` |
| `global-apply.json`과 보관본 | `apply_candidate`, `resume_committed`, `resume_rollback`, `abandon_pending` | 만기 계산, 회전, 상태 화면 |
| `namespace-sweep.json` | sweep `reconcile`, `remember_target` | `sweep_state`, `recovery_pending` |
| `runtime-wakes.sqlite3`의 `wakes`·`wake_overflow` | `WakeQueue.offer`, `_promote_overflow`, `drain`, `_settle_row`, `wake_cancel` | timer, `drain`, 상태 화면 |

즉시 학습은 `global_jobs`, `global_wake_holds`, `global-schedule.json`의 writer를 하나 늘린다. 모두 Selector 잠금 아래에서 쓴다.

## first-index와의 관계

`zbdulee/1119-first-index`(`4cc1a2bd`)는 큐 선택(`next_row(due, first)`), sync 진행 정산과 `drain` 인자를 바꾸고 `needs_compute_admission`, `_promote_overflow`, `offer`는 바꾸지 않는다. commit 2의 `drain` 변경은 그 병합 뒤에 올린다. 첫 색인 행은 만기·순위와 무관하게 먼저 실행되므로 전역 행의 재시도 만기가 순서를 바꾸지 않는다. `WakeRetry`는 시도 수와 진행 기록을 건드리지 않는다. 두 변경을 합친 코드는 실행하지 않았다.

## 바꾸는 파일

| 파일 | 내용 |
|---|---|
| `global_selector_wake.py`(284줄) | 만기 최솟값, 보류 대상, 상태 형식, 값 검증, 읽기 전용 점검 |
| `global_selector.py`(790줄, 상한 800) | scan 정산, handoff 한 번 쓰기, `run_wake`. 줄어드는 분기와 상쇄하고 넘치면 정산 함수를 wake 모듈에 둔다 |
| `global_selector_apply.py`(700줄) | `expect_seq`, 손상 일정 교체, `deferReason` |
| `global_selector_recovery.py`(620줄) | 점검, family 확인, 철회된 차단 job 닫기 |
| `global_selector_sweep.py`, `global_selector_hint.py`, `global_selector_read.py` | `unsettled`, 전이 시 한 번 쓰기, `owed` 표시 |
| `memvane/learning/selector_maintenance.py` | 쓰기 없는 대기 사유 판정 |
| `memvane/runtime/runtime_work.py`, `runtime_wake_policy.py` | `admit` 전달, 거절 행의 만기 |
| `global_selector_manual.py`(새 파일), `shared.py` | 미리보기·승인 |
| `memvane/runtime/resource_coordination.py` | 회복 대기를 읽기만 하는 판정 메서드 |
| `memvane/ui/action_handlers.py`, `ui/src/` | 처리기 합침, 버튼·확인 창·만기 |
| `learning`·`runtime`·`ui` README, `docs/runtime-resource-coordination.md` | 현재 동작 설명 |

`learning/api.py`는 바꾸지 않는다. `learning`은 도메인 합계 상한에서 제외되고, `runtime`은 first-index 기준 4,709줄이다.

## 커밋

1. **일정 경계.** 설계 1의 1·2항, 2, 3. S01~S13, H07·H08·H10, U02~U04. I24 회귀와 J20 계측.
2. **admission.** 설계 1의 나머지, 4, 5, 6의 family. H01~H06·H09·H11·H12, C01~C11, A01~A11, U01·U05. P3-1의 서버 값과 P3-4 단정. first-index 병합 뒤 진행한다.
3. **즉시 학습.** 설계 7, 만기 화면, UI 줄 수 정리. M01~M11. ui-copy, wiki-lint, ledger-edges 병합 뒤 진행한다.

## 시험

- 새 시험은 `globalwake`(S·H·C·U), `globalrecovery`(A10·A11), `runtime`(A01·A04·A05·A09), `history`(I24), `ui`(M)에 둔다. 단정은 job 상태, 큐 행, pass 수, trainer 수, 일정 바이트로 한다.
- S02와 S03은 tick을 반복한 뒤 일정 파일 바이트가 같은지 본다.
- 중단 칸은 쓰기마다 예외를 주입하고 다시 연 상태에서 다음 pass까지 확인한다.
- I24는 `_run_historical_world`에 혼합 `trained`와 혼합 저널 경계를 더해 S10·S11을 단정한다.
- J20은 단정 메시지에 결과 상태와 사유, trainer 이벤트, marker 유무, 첫 `ps` 표본과 관측 시각을 담는다. 제품 코드는 바꾸지 않는다.
- R02·R06·R13·R16에 job 행, 큐 행, 호출 수, 실패 수 단정을 더한다.
- 기존 단정이 바뀌는 곳: 열린 job이 scan을 가리는 시험, 갱신 대기의 3시간 만기 시험(I23 포함), `drain`이 전역 행을 자원 때문에 재우는 시험. 새 규칙의 칸 번호를 적고 고친다.

## 측정

- 업그레이드 뒤 첫 24시간의 전역 pass 수와 `reason`별 수. 갱신이 멈춘 설치에서 빈 pass 1 이하.
- 만기 전 점검 1회의 쓰기 연결 0, 읽은 job 수와 소비 행 수.
- 자원 부족 60분 동안 worker 기동 수와 inventory 읽기 수.
- 미리보기 소요 시간. `admission_view`가 adapter와 모델 식별자를 확인하고 runtime 탐침을 띄울 수 있어 UI의 60초 한도와 비교한다.
- 원격 개발 검증 호스트에서 미리보기 메모리와 OS 관측의 차이, 승인부터 trainer 시작까지의 시간.

## 사용자 결정

| 번호 | 결정 | 권장 |
|---|---|---|
| 1 | 「필요한 메모리」의 뜻. ROADMAP은 측정 peak 또는 `maxRssMib`이지만 실제 시작 기준은 여유분과 최소 가용량을 더한 값이라 더 크다 | 시작 기준을 필요한 메모리로 보이고 측정 peak를 함께 적는다. peak만 보이면 충분해 보이는데 보류되는 화면이 된다 |
| 2 | 3회 실패로 차단된 학습도 즉시 실행할지 | 허용하지 않고 재개 시각을 보인다. 하루 대기는 같은 실패의 반복을 막는다 |
| 3 | 재시도를 기다리는 학습을 당길지 | 당긴다. 실패 수는 유지하므로 연속 클릭으로 차단에 빨리 이를 수 있음을 확인 창에 적는다. 철회 재확인은 당기지 않는다 |
| 4 | 갱신 대기 중 「다음 점검」 시각이 사라지는 것 | 시각 대신 「갱신 대기」를 보인다 |
| 5 | 기존 파일에 필드 추가: `namespace-sweep.json`의 `unsettled`, `global-schedule.json`의 `deferReason` | 추가한다. 새 저장소와 settings 키는 없다 |

## 확인하지 못한 것

- 이 설계의 코드는 없다. 표의 기대값은 구현 뒤 시험으로 확인한다.
- J20의 부하성 실패와 그 원인.
- 실제 상위 버전이 소유한 갱신. 재현에서는 inventory의 미정산 결과를 대역으로 넣었다.
- 실제 모델의 적용 단계가 쓰는 메모리. 공유 판정을 유지하는 근거는 코드 확인이다.
- P2-6의 후속 기동은 기동 함수 호출 1회로 확인했고 실제 프로세스를 띄우지 않았다.
- UI 줄 수의 합계는 각 브랜치 증감을 더한 값이다. 실제 병합 결과는 충돌 해소에 따라 달라질 수 있다.
