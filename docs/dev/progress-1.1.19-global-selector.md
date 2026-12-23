# 1.1.19 전역 Selector 일정·admission·즉시 학습 설계

대상은 [ROADMAP](../ROADMAP.md) 1.1.19의 「전역 Selector 일정의 남은 경계」, 「자원 admission과 전역 Selector」, 「전역 Selector 즉시 학습」이다. 이 문서는 설계이고 제품 코드는 `v1.1.18`과 같다. 파일:줄은 `8d444069` 기준이며 `global_selector*.py`는 `memvane/learning/context_learning/`에 있다.

근거 표기: **재현**은 합성 fixture에서 현재 코드를 실행해 관측한 값, **시제품**은 저장소 밖 복사본에 이 설계를 구현해 관측한 값, **코드**는 읽고 판정한 값, **기대**는 아직 실행하지 않은 값이다. 재현에는 가짜 trainer와 주입 시계를 쓴다. 실제 학습·모델 로드·유료 호출은 없다.

## 결론

세 항목은 규칙 하나를 공유한다.

> **원장의 만기는 지금 진행할 수 있는 의무의 만기 중 가장 이른 값이다. pass가 끝내지 못한 의무는 그때 읽은 증거에 묶어 보류하고, 증거가 바뀌면 보류가 풀린다.** 증거는 새 gold 세대(`inputDigest`)와 미정산 갱신 목록(`namespace-sweep.json`)이다. 전역 wake는 원장 만기나 scan 만기가 지났을 때만 pass를 연다.

- 미정산 갱신을 기다리는 의무는 하루 보류하고 다른 의무를 가리지 않는다. 정산되면 갱신 목록이 바뀌어 다음 tick에 풀린다.
- pass와 sweep은 같은 함수로 「미정산」을 판정한다.
- 즉시 학습은 만기를 현재로 쓰는 원장 쓰기다. 새 wake kind, settings 키, 즉시 실행 표시가 필요 없다.
- 새 저장 필드는 `global-schedule.json`의 `deferReason` 하나다.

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

### 0. 고른 보류 방식

| | 가. `unsettled` 목록과 만기 쓰기 | 나. 증거에 묶은 보류 |
|---|---|---|
| 방식 | 미정산 의무를 만기 계산에서 빼고, 목록에 들어가고 나갈 때 만기를 현재로 쓴다 | 의무를 남기고 `[inputDigest, 갱신 목록 digest]`에 묶어 하루 보류한다 |
| 새 저장 필드 | 1 (`unsettled`) | 0. 기존 보류 행의 상태 문자열에 `renewal:` 접두사만 쓴다 |
| 고칠 제품 줄(설계 1~4의 갱신·보류 부분) | 약 +170 / −70 (추정) | 제품 6개 파일 약 +160 / −90 (시제품 실측) |
| 저널 phase별 예외 | 필요하다. `rolling_back` 등을 빼지 않으면 복구가 멈춘다 | 없다. pass가 실제로 막힌 의무만 보류한다 |
| 열린 job 옆의 scan | 정산 규칙을 따로 만들어 만기를 비워야 한다 | 없다. 갱신을 기다리지 않는 열린 job은 지금처럼 scan을 가린다 |
| 보류 중 온 정산 신호 | 만기만 쓰면 보류에 묻힌다. 보류 행도 지워야 한다 | 증거가 바뀌어 보류가 무효가 된다 |
| 신호를 잃었을 때 | 만기가 없어 깨어나지 않는 칸이 생긴다 | 하루 뒤 pass 1회가 다시 본다 |

**나를 고른다.** 필드와 예외가 적고, 신호를 잃어도 멈추는 칸이 없다.

보류에는 하루 상한을 둔다. 무기한으로 두려면 모든 정산이 갱신 목록을 바꾼다는 증명이 필요한데, sweep이 한 namespace의 I/O 오류로 매번 중단되면 목록이 바뀌지 않는다. 대가는 정산되지 않는 동안 하루 1회의 빈 pass다(trainer 0, 유료 호출 0). ROADMAP의 「빈 pass가 반복되지 않고」는 「하루 1회 이하」로 읽는다.

### 1. 만기와 보류 (`global_selector_wake.py`)

1. 보류 상태에 증거 `[inputDigest, digest(version, 정렬한 targets)]`를 넣는다. job·저널은 지금의 상태 값 뒤에 더하고 scan은 증거만 쓴다. scan 만기는 상태에 넣지 않는다. 손상된 sweep 파일의 digest는 `null`이다.
2. `settle_pass`는 pass가 확인한 미정산 namespace 집합과, pass가 inventory를 읽기 전의 증거를 받는다. pass 뒤에도 만기인 의무가 그 namespace 때문에 못 가면 상태에 `renewal:`을 붙여 하루 보류한다. 대상은 끝까지 읽은 scan, 기여 namespace가 미정산인 job과 저널, 그 저널 때문에 적용 자리를 기다리는 `trained` job이다.
3. 그 밖의 의무는 지금처럼 60초부터 두 배로 보류한다. inventory를 읽지 못한 scan은 pass의 결과와 무관하게 여기에 든다. 그래서 `hold_scan` 조건(`global_selector.py:656`)은 `WakeRetry`이거나 `scan['preserve']`가 있을 때 참이다. `WakeRetry`만 보면 읽지 못한 scan을 갱신 대기로 잘못 하루 보류한다. 등록 실패의 보류는 지금처럼 scan에만 건다.
4. pass 도중 증거가 바뀌었으면 하루 보류를 쓰지 않는다. 지금 규칙의 60초 보류나 현재 만기가 남아 다음 tick이 다시 본다.
5. 의무는 저널, 열린 job, 재장전 대기와 scan 순서로 본다. `renewal:` 보류인 저널과 job은 뒤의 일을 가리지 않고, 그 밖의 열린 일은 지금처럼 가린다. scan을 정산하는 pass(`_finish_schedule`)는 일정을 쓰기 전에 `scan` 보류 행을 지운다.
6. 보류 행은 `until`이 유효한 시각이고 `60 ≤ backoff ≤ 86,400`일 때만 쓴다. 아니면 없는 행으로 보고 다음 보류가 덮어쓴다.
7. 보정 쓰기는 읽은 `status`·`retry_at`·`updated_at`을 조건으로 건다. 바뀌었으면 쓰지 않는다. 숫자가 아닌 `updated_at`은 현재 시각으로, 숫자가 아닌 `failures`·`attempts`는 재장전 불가로 본다.
8. 점검은 읽기 전용 연결로 계산하고 보정이 필요할 때만 쓰기 연결을 연다. job은 열린 상태와 재장전 후보만, 소비 행은 그 job의 evidence key만 primary key로 읽는다.

### 2. scan 만기 (`global_selector.py`, `global_selector_recovery.py`)

- `_finish_schedule`은 남은 fresh gold가 있으면 지금처럼 `now + 3시간`을 쓴다. 미정산 갱신만 남았으면 `now`를 쓰고 갱신 보류에 맡긴다. 3시간 뒤로 쓰면 다른 namespace의 새 gold가 그만큼 늦어진다.
- `_empty_inventory`는 저널의 기여자가 미정산이면 `WakeRetry`로 끝내지 않고 scan을 정산한다. 그대로 두면 이미 읽은 scan이 60초부터 다시 돈다(시제품: 3시간에 pass 6회 더).
- `global_selector.py`는 시제품에서 803줄로 상한 800줄을 넘는다. handoff의 미정산 처리를 `global_selector_wake.py`로 옮겨 맞춘다.

### 3. 미정산 판정 하나 (`global_selector_sweep.py`, `global_selector_read.py`)

pass의 `_renewal_status`와 sweep의 `_request`가 `renewal_state(decision, root, project)`를 함께 쓴다. 위에서부터 첫 행을 적용한다.

| 순서 | 조건 | 판정 | pass | sweep |
|---:|---|---|---|---|
| 1 | 갱신 intent가 없고 학습이 꺼져 있다 | `project_settings_disabled` | 제외 | 목록에서 뺀다 |
| 2 | 기록이 `changed`·`runtime_ready`·`renewal_publish_pending` | 미정산 | 보류 | 요청, 유지 |
| 3 | 기록이 `renewal_reapproval_publish_pending` | 재승인 필요 | 제외(사용자 행동) | 요청, 유지 |
| 4 | 기록이 `renewal_execution_changed` | 실행 파일 변경 | 제외 | 요청 없이 유지 |
| 5 | 그 밖의 기록 | 그 사유 | 제외 | 목록에서 뺀다 |
| 6 | 기록이 없고 갱신 intent가 있거나, 미게시 버전이거나, Codex 목록이 낡았다 | 미정산 | 보류 | 요청, 유지 |
| 7 | 그 밖 | 없음 | 원래 사유로 제외 | 목록에서 뺀다 |

- pass가 미정산으로 본 namespace는 sweep이 항상 유지한다. 요청 결과가 `skipped`여도 유지한다.
- 상위 버전이 소유하면(`_version_behind`) 요청하지 않고 유지한다. 요청하면 tick마다 `version_behind` 진단 행이 쌓인다.
- `_request`는 일정을 쓰지 않는다. **목록에서 빠지는 것이 정산 전이다.** `reconcile`은 목록이 줄면 만기를 현재로 쓰고 그다음 파일을 쓴다. 사이에서 중단되면 다음 tick이 같은 쓰기를 반복한다. 만기 쓰기는 scan 의무가 이미 없는 경우를, 목록 digest는 보류 중인 경우를 깨운다.
- `remember_target`은 sweep 잠금이 잡혀 있으면 `ResourceDeferred`를 낸다. 기록되지 않은 namespace를 하루 보류하면 풀어 줄 신호가 없기 때문이다. pass는 60초 보류로 다시 시도한다.
- sweep 도중의 `ResourceDeferred`는 정산이 아니므로 대상을 유지한다. 지금은 `ValueError`로 잡혀 목록에서 빠진다.
- 손상된 sweep 파일은 빈 상태로 보고 현재 버전의 열거를 다시 한다.

### 4. handoff와 일정 파일 (`global_selector.py`, `global_selector_apply.py`)

- handoff는 inventory 전에 `scheduleSeq`를 읽고, 만기와 `inputDigest`를 일정 잠금 안에서 한 번에 비교·기록한 뒤 wake를 낸다. sequence가 다르면 inventory부터 한 번 더 읽는다. 또 다르면 `global_schedule_busy`로 아래의 읽기 실패 경로에 맡긴다.
- `write_schedule`에 `expect_seq`를 더한다. `complete_scan_seq`와 달리 만기는 `min`으로 합친다.
- **handoff는 미정산 namespace를 빼고 세대를 계산한다.** 지금은 다른 프로젝트 하나가 미정산이면 inventory 전체가 실패로 끝나 `inputDigest`를 쓰지 못한다. 그러면 새 gold가 보류를 풀 수 없다. 읽을 수 있는 새 gold가 없고 미정산만 있으면 만기만 남기고 보류는 유지한다.
- inventory를 읽지 못한 handoff는 만기를 쓰고 `scan`의 갱신 보류만 지운다. 이름을 알 수 없는 새 gold가 있을 수 있다. 재시도 보류는 지우지 않는다. 지우면 읽기 장애가 이어지는 동안 handoff마다 60초부터 다시 시작한다(기존 시험 `test_scan_hold_advances_once_per_inventory_deferral`의 계약).
- **scan 만기가 미래면 handoff는 그 만기를 유지한다.** 학습 사이의 3시간 간격이며 바꾸지 않는다. 새 gold는 만기가 없거나 지났거나 보류 중일 때만 바로 학습된다.
- `inputDigest`는 소문자 SHA-256 형식일 때만 인정한다. `null`이 아닌 잘못된 `nextCheckAtEpoch`는 현재 만기로 본다.
- 형식이 손상된 일정 파일은 점검이 Selector 잠금 아래에서 `nextCheckAtEpoch=now`인 새 파일로 바꾼다. sequence는 `int(now)`에서 시작해 옛 pass의 정산과 겹치지 않는다. 소유자·권한·링크 검사에 실패한 파일은 바꾸지 않고 사유를 남긴다.

### 5. wake 처리와 admission (`global_selector.py`, `memvane/runtime/`)

`run_wake`는 행의 사유와 무관하게 아래 순서로 정한다.

| 순서 | 상태 | 결과 |
|---:|---|---|
| 1 | 원장을 읽었고 만기가 없거나 뒤이며, 지난 scan 만기도 없다 | pass와 자원 관측 없이 ACK |
| 2 | 원장 만기나 scan 만기가 지났거나, 원장을 읽지 못했다 | `row['admit']()`을 부른다 |
| 3 | 행에 `admit`이 없다 | 실행하지 않고 `WakeRetry(60초)` |
| 4 | `admit`이 예외를 낸다 | `WakeRetry(사유, 60~300초)` |
| 5 | `admit`이 거절한다 | `WakeRetry(사유, 60~300초)` |
| 6 | `admit`이 통과한다 | pass |

- 1번에서 scan 만기를 따로 보는 이유: 재시도를 기다리는 열린 job은 scan을 가려 원장 만기가 뒤로 나온다. 이때 새 gold의 handoff가 낸 wake까지 ACK하면 지금 바로 되는 학습이 job의 재시도 시각까지 늦어진다(시제품: 이 조건이 있으면 trainer 1, 없으면 0. 현재 코드는 1).
- `drain`은 `global-selector`를 자원 때문에 재우지 않고 `admit` 호출자를 행에 실어 넘긴다. `WakeRetry`는 시도 수를 늘리지 않고, worker는 뒤 행으로 넘어간다.
- `drain`에 `ready`가 주입되면 `admit`도 그 값을 쓴다. 시험이 실제 호스트 부하에 흔들리지 않게 한다.
- `released_delay_not_due`의 `delayed` 조건을 없앤다. 승격 행과 v1.1.16 지연 행이 같은 규칙을 탄다.
- **공유 판정 자체는 없애지 않는다.** 적용 단계의 모델 로드(`service_load_verifier` → `handle_apply_command`)는 우선순위와 compute 잠금만 보고 메모리를 판정하지 않는다. `needs_compute_admission`에서 kind만 빼면 `trained` job의 적용이 메모리 판정 없이 시작한다.
- `learning`·`auto`는 60초 안의 대기를 유지한다. 예산이 끝날 때 거절된 행의 만기를 60~300초 뒤로 옮겨 후속 worker 연속 기동을 막는다.
- `reconcile_wake`는 `TypeError`도 잡는다. 값 검증이 우선이고 이 처리는 다른 프로젝트의 timer가 함께 죽지 않게 하는 경계다.

### 6. 표시와 family (P3)

- `inspect_global_state`에 `owed: {kind, dueAt, jobId}`를 더한다. `kind`는 `apply`·`train`·`rearm`·`scan`·`renewal`이다. 값은 `wake.owed(write=False)`에서 온다. 미정산 namespace를 기다리는 의무만 있으면 `renewal`이고 화면은 시각 대신 「갱신 대기」를 보인다.
- `due_block_family`는 `verify_contributors`로 gold 참조까지 확인한다. 철회가 증명된 차단 job은 `superseded`로 닫는다. 건너뛰기만 하면 만기가 남아 빈 pass가 매일 반복된다. 잠금·I/O 때문에 확인하지 못하면 닫지 않고 보류한다.

### 7. 즉시 학습

서버 로직은 새 `global_selector_manual.py`에 두고 기존 `learning-shared` 명령의 `global-train-preview`, `global-train-apply <sha>`로 부른다.

**미리보기**는 원장과 일정을 바꾸지 않는다. 다만 inventory 확인이 갱신 대상을 sweep 파일에 기록할 수 있어 읽기 전용 모드에서는 미리보기도 403이다.

판정은 위에서부터 첫 행을 쓴다.

| 순서 | 판정 | 조건 | 승인 |
|---:|---|---|---|
| 1 | `already_training` | `global-selector.lock`이 잡혀 있고 `global_cycles`에 `training` 행이 있다 | 불가 |
| 2 | `busy` | 잠금만 잡혀 있다. 주기 점검이나 학습 없는 pass다 | 불가. 잠시 뒤 다시 |
| 3 | `ready` | 적용 대기 저널·job, 재시도 대기 job, 새 gold의 scan 중 하나가 있다. 같은 순서로 대상을 고른다 | 가능 |
| 4 | `renewal_pending` | `renewal:` 보류인 의무만 있다 | 불가 |
| 5 | `revocation_check` | 철회 재확인 대기 job만 있다 | 불가 |
| 6 | `blocked` | trainer 실패 3회 뒤 재장전 대기만 있다. 차단 사유와 재개 시각을 함께 준다 | 불가. 재개 시각이 지났어도 재장전은 timer의 pass가 한다 |
| 7 | `no_new_gold` | 원장에 의무가 없다 | 불가 |
| 8 | `no_eligible_projects` | 기본 학습 등록 프로젝트가 없다 | 불가 |

- 차단된 job과 새 gold의 scan이 함께 있으면 `ready`이고 대상은 scan이다. 차단된 job은 차단 사유와 재개 시각을 안내만 한다. 승인은 그 job의 실패 수와 재장전 시각을 바꾸지 않는다.
- **메모리 값**은 셋을 함께 준다. 지금 가용량, 필요한 메모리(측정 peak, 없으면 정책 `maxRssMib`)와 그 출처, 실제 시작 기준(`minAvailableMib` + `admission_view`의 추정치). 통과·보류는 시작 기준으로 판정한다. 필요량과 시작 기준이 다르면 화면에 「판정은 시작 기준을 쓴다」고 적는다.
- 자원 판정은 공유 정책과 학습 정책을 순수 함수 `decision()`으로 각각 보고 더 엄격한 결과를 쓴다. 회복 대기 파일은 읽기만 한다. `Coordinator.check`는 그 파일을 쓰므로 부르지 않는다. 보류 판정이어도 승인할 수 있다. 시작 시점에 다시 판정하기 때문이다.
- `previewSha256`은 고른 의무의 종류와 id, 열린 job의 상태·시도·실패 수, `inputDigest`, `lastTrainedAtEpoch`, 가장 최근에 바뀐 job 행의 id·상태·시도·실패 수를 묶는다. 메모리와 만기는 넣지 않는다. 넣으면 확인하는 사이 항상 달라진다.
- 최근 job 행이 필요한 이유: `lastTrainedAtEpoch`는 적용까지 끝난 학습만 바꾼다. 상한 초과로 바로 차단된 학습 뒤에는 그대로라 같은 digest가 통과해 다음 배치를 학습한다(시제품: trainer 2).

**승인**은 Selector 잠금을 비차단으로 잡고 판정과 digest를 다시 계산한다. 판정이 `ready`가 아니면 digest가 같아도 그 판정으로 거절하고 아무것도 쓰지 않는다. 화면의 버튼 상태에 기대지 않는다.

1. job이면 `retry_at`을 현재로 쓴다. 읽은 상태와 `retry_at`이 조건이고 철회 재확인 대기는 제외한다. 그 job의 보류 행도 같은 트랜잭션에서 지운다.
2. 일정을 `reconcilePending=true`로 쓴다. scan이면 `scan` 보류 행을 지우고 만기를 현재로 쓴다.
3. 잠금을 놓고 기존 `global-selector` wake를 `pull_due=True`로 낸다. 일반 offer는 `WakeRetry`로 미뤄진 행의 만기를 당기지 않는다(재현: 300초 그대로, `pull_due`는 0초). 큐가 가득 차도 원장 만기는 남고 timer가 다시 낸다.

중복 클릭은 학습 전이면 같은 값을 다시 쓰고 큐 행 1개를 유지한다. 학습 중이면 `already_training`, 끝난 뒤면 fresh gold가 남아 있어도 `preview_changed`다. 승인 하나에 trainer는 최대 1회다. 첫 색인 행이 있으면 그 행이 먼저 실행된다.

job이 없는 자원 보류는 사유가 진단 로그에만 남는다. 일정 파일에 `deferReason`을 더해 `_defer_before_start`가 만기와 함께 쓰고, 다음 정산이 지운다. 화면은 이 값을 읽는다. 공유 admission의 거절 사유는 큐 행에 이미 있다.

**화면 요소**(배치는 ui-copy 레인의 Runtime 구조를 따른다)

- 전역 Selector 영역의 `즉시 학습` 버튼. 읽기 전용이면 숨기고, 승인할 수 없는 상태면 끄고 이유를 보인다. `blocked`면 버튼 대신 차단 사유와 재개 시각을 보인다.
- 기존 확인 창에 가용 메모리, 필요한 메모리와 출처, 시작 기준, 지금 판정과 사유, 대상 작업. 재시도를 기다리는 학습이면 실패 수가 유지되어 차단에 빨리 이를 수 있다고 적는다.
- 승인 뒤 「학습 요청됨」. 보류되면 사유와 다음 시각. 앞선 작업이 있으면 대기 안내.
- 상태 줄에 원장 만기와 작업 종류(P3-1).

### UI 줄 수 상한

`memvane/ui`의 시험 밖 Python은 7,988줄이고 상한은 8,000줄이다. wiki-lint(`67da41eb`)가 12줄을 늘려 8,000줄을 채운다. ledger-edges(`54d08531`)의 6줄은 그 레인이 스스로 상쇄한다. first-index와 ui-copy는 0이다. 따라서 **이 레인의 순증은 0줄 이하다.**

`action_handlers.py`의 쓰기 확인과 본문 읽기 5곳을 `_writable_body`로, 실행·409·방송·200 꼬리 3곳을 `_apply`로 모으면 490줄에서 468줄이 된다. 새 처리기 2개와 경로 2개를 더하면 485줄로 순증 −5다(메모리 안 시제품으로 센 값, 동작 시험은 하지 않았다). 만기 표시는 기존 DTO를 그대로 통과하므로 UI Python이 늘지 않는다. `server.py`(800줄)는 건드리지 않는다.

## 상태 조합표

`D`는 pass를 연 횟수, `T`는 trainer 호출 수다. 유료 호출은 모든 칸에서 0이다. 「하루 보류」는 증거가 바뀌면 바로 풀리고, 바뀌지 않아도 하루 뒤 pass 1회가 다시 본다. 근거 열이 비어 있으면 기대다. 모든 칸의 입력은 현재 writer 또는 출시 태그 writer가 쓴 행이다. 손상 칸은 그 행의 값만 바꾼다.

### 일정과 갱신

| ID | 상태 | 결과 | D | T | 다음 만기 | 근거 |
|---|---|---|---:|---:|---|---|
| S01 | 미정산 갱신만 있음 | scan 하루 보류 | 첫날 1, 이후 하루 1 | 0 | 하루 보류 | 시제품 |
| S02 | 미정산 상태에서 tick 20회 | 일정 바이트 그대로. 갱신 요청만 10분 하한으로 진행 | 0 | 0 | 그대로 | 시제품 |
| S03 | 상위 버전이 소유 | 요청 없이 목록에 유지 | S01 | 0 | 하루 보류 | |
| S04 | 보류 중 정산 | 목록에서 빠져 보류가 풀림 | 1 | gold가 있으면 1 | 남은 gold가 있으면 +3시간, 없으면 없음 | 시제품 |
| S05 | 정산의 만기 쓰기 뒤, sweep 파일 쓰기 전 중단 | 다음 tick이 같은 쓰기 반복 | 1~2 | 1 이하 | S04 | 시제품 |
| S06 | pass가 미정산으로 읽은 뒤 정산됨 | 증거가 달라 보류를 쓰지 않음 | 2 | 1 이하 | 현재 | 시제품 |
| S07 | 미정산 A의 `trained` job, B에 gold | B 학습·적용. A의 job 유지 | 1 | 1 | 하루 보류 | 시제품(실제 미정산 갱신) |
| S08 | S07에서 B의 새 gold | handoff가 A를 빼고 세대를 써 보류가 풀림 | 1 | 1 | 하루 보류 | 시제품(실제 미정산 갱신) |
| S09 | S07에서 A 정산 | A의 job 적용 | 1 | 0 | 없음 | 시제품(실제 미정산 갱신) |
| S10 | 미정산 A의 저널, B에 gold | B 학습 뒤 `trained`로 대기, 저널 유지 | 1 | 1 | 하루 보류 | 시제품(실제 미정산 갱신) |
| S11 | S10에서 B의 새 gold | 세대마다 pass 1회. 앞선 B 배치가 적용 자리를 기다려 학습하지 않음 | 1 | 0 | 하루 보류 | 시제품(실제 미정산 갱신) |
| S12 | S10·S11 뒤 A 정산 | 저널 적용, B 적용, 남은 gold는 3시간 뒤 학습 | 3 | 1 | 없음 | 시제품(실제 미정산 갱신) |
| S13 | I24: A+B 혼합 `trained` job, A 미정산 | B 단독 학습·적용 1. A 정산 뒤 혼합 job `superseded` 1 | 2 | 1 | 없음 | |
| S14 | I24: A+B 혼합 저널, A 미정산 | B 단독 학습·저장 1. A 정산 뒤 혼합 저널 적용 1, B 단독 job `superseded` 1 | 3 이하 | 1 | 없음 | |
| S15 | **갱신이 중간에 멈추고 설치 버전은 현재 버전** | pass와 sweep 모두 미정산. 요청 계속, 목록 유지, 일정 쓰기 0 | S01 | 0 | 하루 보류 | 시제품. 현재 코드는 sweep이 버림(재현) |
| S16 | S15의 갱신이 끝남 | 기록이 `renewed`가 되어 목록에서 빠짐 | S04 | S04 | S04 | S04와 판정표로 확인 |
| S17 | `renewal_publish_pending` | pass와 sweep 모두 미정산. 기여 job을 철회로 닫지 않음 | S01 | 0 | 하루 보류 | 시제품 |
| S18 | 재승인 필요 | pass는 제외, 요청이 기록을 끝내면 목록에서 빠짐. 기여 job은 기존 철회 확인 | 기존 | 0 | 철회 재확인 시각 또는 없음 | 판정만 시제품 |
| S19 | `renewal_execution_changed`만 지켜봄 | 보류하지 않음. 기여 job은 철회 확인 진행 | 기존 | 0 | 기존 | 판정만 시제품 |
| S20 | 미정산 A의 저널이 `rolling_back` | inventory 전에 복구를 끝내고 job `blocked` | 1 | 0 | 없음 | 시제품 |
| S21 | 미정산 A의 저널이 `prepared` 또는 `pointer_committed`, 다른 대상 없음 | 저널 유지. 3시간 동안 pass 1 | 1 | 0 | 하루 보류 | 시제품 |
| S22 | `pointer_committed`인데 실패 상한에 닿았거나 포인터가 옛 값 | S20과 같은 경로로 복구 | 1 | 0 | 없음 | 코드 |
| S23 | 미정산 대상을 sweep 잠금 때문에 기록하지 못함 | inventory 확인 불가로 처리, 60초 뒤 재시도 | 2 | 0 | 60초, 기록되면 하루 보류 | 예외만 시제품 |
| S24 | pass가 새 대상을 기록함 | 자기 기록으로 증거가 바뀌어 한 번 더 확인 | 2 | 0 | 하루 보류 | 코드 |
| S25 | 자원·I/O로 보류된 scan에 정산 신호 | 목록이 바뀌어 보류 무효 | 1 | 1 이하 | 다시 막히면 60초 | 시제품. 현재 코드는 86,400초 유지(재현) |
| S26 | sweep이 한 namespace의 오류로 계속 중단 | 목록이 바뀌지 않음. 보류가 하루 상한에서 끝남 | 하루 1 | 1 이하 | 하루 | 상한만 시제품 |
| S27 | inventory를 읽지 못한 채(`preserve`) 열린 job을 적용함 | job 적용 뒤 scan은 60초부터 재시도 보류 | 1 | 0 | 60초 | 시제품 |

### handoff와 중단

| ID | 상태 | 결과 | D | T | 다음 만기 | 근거 |
|---|---|---|---:|---:|---|---|
| H01 | 옛 inventory의 handoff가 늦게 씀 | sequence 불일치, 다시 읽고 새 세대 유지 | 1 | 1 | S04 | |
| H02 | 같은 세대의 handoff 반복 | 쓰기 0, wake 0 | 0 | 0 | 그대로 | 코드 |
| H03 | 두 번 연속 sequence 불일치 | 읽기 실패 경로로 만기를 남김 | 1 | 1 | 현재 | |
| H04 | 일정 쓰기 전 중단 | 프로젝트 worker의 wake가 다시 handoff | 1 | 1 | 현재 | |
| H05 | 일정 쓰기 뒤, offer 전 중단 | timer가 wake를 냄 | 1 | 1 | 현재 | |
| H06 | offer 뒤 중단 | 큐 행 1개 유지 | 1 | 1 | 현재 | |
| H07 | pass 도중 handoff | 옛 pass의 정산과 갱신 보류는 쓰이지 않음 | 2 | 2 이하 | 현재 | |
| H08 | 열린 job이 재시도를 기다림, 새 gold 도착 | handoff의 wake가 pass를 열어 새 배치 학습, 옛 job 대체. wake 행을 잃으면 지금처럼 job의 재시도 시각을 기다림 | 1 | 1 | S04 | 시제품 |
| H09 | job이 하루 보류, 새 gold 도착 | 세대가 바뀌어 보류 무효. 새 배치 학습, 옛 job 대체 | 1 | 1 | S04 | 시제품 |
| H10 | **scan 만기가 미래, 새 gold 도착** | 만기를 당기지 않고 세대만 기록 | 0 | 0 | 원래 만기 | 시제품(9,000초 그대로) |
| H11 | `scan` 보류 삭제 뒤, 일정 정산 전 중단 | 만기가 남아 다시 scan | 1 | 1 이하 | 정산 결과 | |
| H12 | 큐 포화 | 원장 만기 유지, 등록 실패 보류 | 0 | 0 | 60초부터 두 배, 하루 상한 | |
| H13 | 갱신 보류 중 handoff가 inventory를 읽지 못함 | `scan`의 갱신 보류만 삭제 | 1 | 1 이하 | 현재, pass 뒤 하루 보류 | 시제품 |
| H14 | 미정산 프로젝트 자신의 handoff | 만기만 남고 보류 유지 | 0 | 0 | 하루 보류 | 시제품 |

### 시계와 손상

| ID | 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| C01 | scan 보류 중 하루 역행 | 보류 상태 유지, 다음 보류는 이어서 두 배(시제품: 7,680초 → 15,360초) | 0 | 0 | `now + backoff`(scan 만기 보정값이 더 뒤면 그 값) |
| C02 | job `retry_at`이 3시간보다 뒤 | 조건부로 `now + 3시간` | 0 | 0 | +3시간 |
| C03 | C02의 보정과 다른 쓰기가 경합 | 보정 버림, 다음 점검이 다시 봄 | 0 | 0 | 새 값 |
| C04 | 재장전 대기 job의 `updated_at`이 미래 | 현재로 한 번 보정 | 0 | 0 | +하루 |
| C05 | 문자열·무한·범위 밖 보류 행 | 없는 행으로 봄. timer 유지 | 1 | 1 이하 | 다시 막히면 60초 |
| C06 | 잘못된 `inputDigest` | 없는 값으로 봄. 다음 handoff가 교체 | 1 이하 | 1 이하 | 현재 |
| C07 | 잘못된 `nextCheckAtEpoch` | 현재 만기로 봄 | 1 | 1 이하 | 정산 결과 |
| C08 | 잘린 일정 파일 | 새 파일로 교체, 만기 현재. `inputDigest`가 사라져 보류 무효(시제품). 원래 `null`이면 보류가 끝까지 유지됨 | 1 | 1 이하 | 정산 결과, 최대 하루 |
| C09 | 권한·링크가 안전하지 않은 일정 파일 | 바꾸지 않음. 사유 기록 | 0 | 0 | 운영자가 고칠 때까지 없음 |
| C10 | 손상된 sweep 파일 | 증거가 바뀌어 보류 무효(시제품). 다시 열거, 만기 한 번 현재 | 2 이하 | 1 이하 | 정산 결과 |
| C11 | 숫자가 아닌 `updated_at`·`failures` | `updated_at`은 현재로 보정, `failures`는 최종 차단 | 0 | 0 | +하루 또는 없음 |

C09만 같은 입력에서 계속 멈춘다. 다른 사용자나 링크가 개입한 파일을 자동으로 덮지 않는 보안 경계이고, tick은 pass를 열지 않는다.

### admission과 큐

| ID | 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| A01 | 승격·지연 행, 원장 만기가 뒤, 지난 scan 만기 없음 | ACK, 자원 관측 0 | 0 | 0 | 원장 만기 |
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
| A12 | 행에 `admit`이 없음 | 실행하지 않음 | 0 | 0 | 60초 |
| A13 | 원장을 읽지 못함, 자원 거절 | `admit`을 부르고 pass 없음 | 0 | 0 | 60~300초 |
| A14 | 자원 관측이 예외 | `WakeRetry`, 시도 수 그대로 | 0 | 0 | 60~300초 |

A01, A12, A13, A14는 시제품에서 확인했다. A01은 관측 0회와 행 삭제, A13과 A14는 관측 1회·대기 0회·시도 수 0이다.

A06·A07은 자원이 부족한 동안 재시도마다 inventory를 읽는다. 같은 자원 상태를 다시 보는 것이 목적인 재시도라 멈추지 않는다.

### 즉시 학습

| ID | 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| M01 | scan 만기가 뒤, 승인 | 만기 현재, 큐 행 1 | 1 | 1 | 적용 뒤 S04 |
| M02 | 재시도 대기 job, 승인 | `retry_at` 현재, 보류 삭제 | 1 | 1 | 적용 뒤 S04 |
| M03 | 적용 대기 job·저널, 승인 | 적용만 다시 시도 | 1 | 0 | 없음 |
| M04 | 학습 전 두 번 승인 | 두 번째도 `scheduled`, 큐 행 1 | 1 | 1 | M01 |
| M05 | 학습 중 승인(잠금과 `training` 행) | 409 `already_training`, 쓰기 0 | 0 | 0 | 그대로 |
| M06 | 미리보기 뒤 상태 변경 | 409 `preview_changed`, 쓰기 0 | 0 | 0 | 그대로 |
| M07 | 새 gold 없음, 미정산, 철회 재확인 | 409와 사유, 쓰기 0 | 0 | 0 | 그대로 |
| M08 | job 쓰기 뒤, 일정 쓰기 전 중단 | 열린 job이 만기. 힌트는 job이 열린 동안 참 | 1 | 1 | 현재 |
| M09 | 일정 쓰기 뒤, offer 전 중단 또는 큐 포화 | timer가 wake를 냄 | 1 | 1 | 현재 |
| M10 | 승인 뒤 부하 증가 | A04·A06·A07. 사유가 화면과 로그에 남음 | 1 이하 | 0 | 60~300초 |
| M11 | 읽기 전용 모드 | 미리보기·승인 모두 403, 버튼 없음 | 0 | 0 | 그대로 |
| M12 | 승인한 학습이 끝나고 fresh gold가 남음, 같은 digest로 다시 승인 | 409 `preview_changed` | 0 | 0 | +3시간 |
| M13 | 승인한 학습이 상한 초과로 차단, 같은 digest로 다시 승인 | 409 `preview_changed` | 0 | 0 | +3시간 |
| M14 | `WakeRetry`로 300초 미뤄진 행이 있을 때 승인 | `pull_due`로 행 만기 현재. 시작 시점에 다시 판정 | 1 이하 | 1 이하 | 현재 |
| M15 | 주기 점검이 잠금을 잡은 순간 승인 | 409 `busy`, 쓰기 0 | 0 | 0 | 그대로 |
| M16 | 재장전 대기 job과 새 gold의 scan이 함께 있음 | 새 배치만 학습. 차단 job의 실패 수 3 유지 | 1 | 1 | S04 |
| M17 | 승인이 `scan` 보류를 지운 뒤, 일정 쓰기 전 중단 | 지난 만기면 바로 pass, 미래 만기면 그대로 | 1 이하 | 1 이하 | 원래 만기 |
| M18 | 3회 실패로 차단된 job만 있음, 현재 digest로 승인 요청 | 409 `blocked`와 차단 사유·재개 시각. job 행, 보류 행, 일정 바이트, 큐 행 그대로 | 0 | 0 | 원래 재개 시각 |
| M19 | 미리보기는 `ready`였고 그 뒤 job이 차단됨, 옛 digest로 승인 요청 | 409 `blocked`, M18과 같이 쓰기 0 | 0 | 0 | 원래 재개 시각 |

M12·M13은 시제품에서 digest에 최근 job 행을 넣었을 때 trainer 합계 1, 빼면 M12에서 2였다. `lastTrainedAtEpoch`만 넣으면 M13에서 2였다. M04의 큐 행 1개, M14의 만기, M16의 학습 결과도 시제품에서 확인했다. M15는 점검이 잠금을 잡는 동안 trainer 잠금이 비어 있음을 확인했다.

### v1.1.18이 남긴 행

| ID | 남은 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| U01 | 옛 형식의 보류 행 | 상태가 달라 무효. 막힌 의무는 한 번 다시 시도 | 1 | 1 이하 | 다시 막히면 60초 |
| U02 | 열린 job과 지난 scan 만기 | job의 재시도 시각에 pass 1회가 job과 scan을 함께 처리 | 1 | 1 이하 | 정산 결과 |
| U03 | 이전 버전의 sweep 파일 | 버전이 달라 다시 열거, 만기 한 번 현재 | 1 | 1 이하 | 정산 결과 |
| U04 | 미정산 갱신의 3시간 만기 | S01로 수렴 | 1 | 0 | 하루 보류 |
| U05 | 만기가 뒤인 overflow·delayed 행 | A01 | 0 | 0 | 원장 만기 |

U01, U03, U04는 업그레이드 pass 1회로 함께 정산된다. 하위 호환 변환은 두지 않는다.

## CGC 영향

CodeGraphContext를 이 worktree 경로로 조회하고 `rg`로 보완했다. 그래프는 `_write_schedule`·`_read_schedule`처럼 별칭으로 부르는 호출과 함수 안 import의 호출 일부를 잡지 않는다. 그런 호출부는 `rg` 결과다. 이번에 그래프가 빠뜨린 예: `settle_pass`를 부르는 원장·cursor 시험, `_unpublished_version`의 `global_selector_read`·sweep 호출, `offer_update` 밖의 `queue.offer` 메서드 호출. 문서 커밋이라 기호는 바뀌지 않는다.

| 바꾸는 기호 | 제품 호출부 | 시험 호출부 |
|---|---|---|
| `wake._owed_db`, `_state`, `_held`, `_hold`, `owed`, `next_due`, `settle_pass` | `_finish_schedule`, `_read_inventory`, `run_cycle`, `schedule_if_needed`, `_reconcile_locked`, `released_delay_not_due` | `global_admission_fixture.py`(`ledger_due`), `test_global_admission_resync_1117.py`(R07·R08), `test_global_admission_ledger_1117.py`, `test_global_selector_cursor_1118.py`, `test_global_selector.py` |
| `_finish_schedule`, `_empty_inventory`, `_execute_cycle_locked` | `_settle_terminal`, `_after_activation`, `_execute_cycle_locked`, `_empty_inventory`, `run_cycle` | `test_renewal_scan_settlement_1118.py`, `test_global_admission_handoff_1117.py`, `test_global_selector.py` |
| `_renewal_status` | `_inventory_error_reason` → `_inspect_namespace` → inventory, `_inspect_open_contributor`, `verify_contributors` | `test_selector_historical_world_1118.py` |
| `_unpublished_version` | `_renewal_status`, sweep `_request`, `_pending_request` | history 시험 |
| `schedule_if_needed`, `handoff_from_project` | `handoff_from_project`, `shared.run_training_pending` | `test_global_admission_handoff_1117.py`, `test_selector_historical_world_1118.py` |
| `resume_rollback`, `_rollback_needed`(바꾸지 않음, S20·S22 확인용) | `reconcile_apply_rollback`, `abandon_pending`, `resume_committed`, `_reconcile_prior_journal`, `_load_apply_record` | `globalrecovery` 시험 |
| `WakeQueue.offer`의 `pull_due`(바꾸지 않음, 호출만 추가) | `runtime_work.request`, `offer_update`는 `_upsert` | `test_runtime_wake_queue.py` |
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
| `namespace-sweep.json` | sweep `reconcile`, `remember_target` | `sweep_state`, `recovery_pending`, 새 reader `wake.evidence` |
| `runtime-wakes.sqlite3`의 `wakes`·`wake_overflow` | `WakeQueue.offer`, `_promote_overflow`, `drain`, `_settle_row`, `wake_cancel` | timer, `drain`, 상태 화면 |

`global_wake_holds`의 writer에 `scan` 보류를 지우는 `release_scan`(정산, 읽기 실패 handoff, 승인)이 더해진다. 즉시 학습은 `global_jobs`, `global_wake_holds`, `global-schedule.json`의 writer를 하나 늘린다. 모두 Selector 잠금 아래에서 쓴다.

## first-index와의 관계

first-index 브랜치(`4cc1a2bd`)는 큐 선택(`next_row(due, first)`), sync 진행 정산과 `drain` 인자를 바꾸고 `needs_compute_admission`, `_promote_overflow`, `offer`는 바꾸지 않는다. commit 2의 `drain` 변경은 그 병합 뒤에 올린다. 첫 색인 행은 만기·순위와 무관하게 먼저 실행되므로 전역 행의 재시도 만기가 순서를 바꾸지 않는다. `WakeRetry`는 시도 수와 진행 기록을 건드리지 않는다. 두 변경을 합친 코드는 실행하지 않았다.

## 바꾸는 파일

| 파일 | 내용 |
|---|---|
| `global_selector_wake.py`(284줄) | 증거, `renewal:` 보류, 값 검증, 읽기 전용 점검 |
| `global_selector.py`(790줄, 상한 800) | 증거 전달, 미정산만 남은 scan, handoff 한 번 쓰기, `run_wake` |
| `global_selector_apply.py`(700줄) | `expect_seq`, 손상 일정 교체, `deferReason` |
| `global_selector_recovery.py`(620줄) | 점검, `_empty_inventory`, family 확인, 철회된 차단 job 닫기 |
| `global_selector_sweep.py`, `global_selector_read.py` | `renewal_state` 공유, 목록이 줄 때 만기 쓰기, `owed` 표시 |
| `memvane/learning/selector_maintenance.py` | 버전 순서 판정 `_version_behind` |
| `memvane/runtime/runtime_work.py`, `runtime_wake_policy.py` | `admit` 전달, 거절 행의 만기 |
| `global_selector_manual.py`(새 파일), `shared.py` | 미리보기·승인 |
| `memvane/runtime/resource_coordination.py` | 회복 대기를 읽기만 하는 판정 메서드 |
| `memvane/ui/action_handlers.py`, `ui/src/` | 처리기 합침, 버튼·확인 창·만기 |
| `learning`·`runtime`·`ui` README, `docs/runtime-resource-coordination.md` | 현재 동작 설명 |

`learning/api.py`는 바꾸지 않는다. `learning`은 도메인 합계 상한에서 제외되고, `runtime`은 first-index 기준 4,709줄이다.

## 커밋

1. **일정 경계.** 설계 1의 1~5항, 2, 3, 4의 미정산 제외와 읽기 실패 처리. S01~S27, H07~H11, H13, H14, C01, C10, U01~U04. I24 회귀와 J20 계측.
2. **admission.** 설계 1의 나머지, 4의 나머지, 5, 6의 family. H01~H06, H12, C02~C09, C11, A01~A14, U05. P3-1의 서버 값과 P3-4 단정. first-index 병합 뒤 진행한다.
3. **즉시 학습.** 설계 7, 만기 화면, UI 줄 수 정리. M01~M19. ui-copy, wiki-lint, ledger-edges 병합 뒤 진행한다.

## 시험

- 새 시험은 `globalwake`(S·H·C·U), `globalrecovery`(A10·A11), `runtime`(A01·A04·A05·A09), `history`(I24), `ui`(M)에 둔다. 단정은 job 상태, 큐 행, pass 수, trainer 수, 일정 바이트로 한다.
- S02와 S03은 tick을 반복한 뒤 일정 파일 바이트가 같은지 본다.
- S15~S19는 갱신 기록 7종과 갱신 intent 유무를 곱해 pass와 sweep의 판정을 함께 단정한다. pass가 미정산이면 sweep은 항상 유지다.
- S07~S12는 `_assert_unsettled_renewal`에 timer tick을 더해 일정으로 pass가 열리는지 본다.
- M18·M19는 실제 trainer 실패 3회로 만든 차단 행에 승인을 직접 요청한다. 요청 전후의 `global_jobs`·`global_wake_holds` 행, 일정 파일 바이트, 큐 행이 같고 offer 호출과 trainer 호출이 0인지 단정한다. UI 시험은 버튼이 없고 차단 사유와 재개 시각이 보이는지 본다.
- 중단 칸은 쓰기마다 예외를 주입하고 다시 연 상태에서 다음 pass까지 확인한다.
- I24는 `_run_historical_world`에 혼합 `trained`와 혼합 저널 경계를 더해 S13·S14를 단정한다.
- J20은 단정 메시지에 결과 상태와 사유, trainer 이벤트, marker 유무, 첫 `ps` 표본과 관측 시각을 담는다. 제품 코드는 바꾸지 않는다.
- R02·R06·R13·R16에 job 행, 큐 행, 호출 수, 실패 수 단정을 더한다.
- 시제품에서 기존 `globalwake`·`globalrecovery`·`history`·`run`(unit·integration) runner를 돌려 4개 시험이 실패했다. 새 규칙에 맞게 고칠 단정이다. 나머지 learning runner는 돌리지 않았다.
  - `test_global_timer_reconciles_without_bypassing_dispatch_preflight`: 자원을 확인하기 전에 행을 handler에 넘긴다(A04).
  - `test_activation_then_consumption_and_ack_are_idempotent`의 v1.1.17 경우: 원장에 빚이 없는 wake는 pass를 열지 않는다(A01).
  - `test_r04_overflow_new_gold_runs_at_promotion`: 자리를 채우는 `laya-sync` 행이 먼저 뽑혀 `run_wake`로 실행되는 시험이라 `admit`이 없다(A12). 다음 dispatch에서 전역 행이 학습한다(trainer 1).
  - `test_rereview_final_lock_defer_resume_and_real_restore_rejection`: `run_wake({})`에 `admit`을 준다(A12).
- fixture의 `dispatch`는 `run_wake`의 만기 확인에도 fixture 시계를 준다. 지금은 실제 시계로 읽어 모든 만기가 지난 것으로 보이고 A01이 검사되지 않는다. `ledger_due`는 `evidence`를 넘긴다.

## 측정

- 업그레이드 뒤 첫 24시간의 전역 pass 수와 `reason`별 수. 갱신이 멈춘 설치에서 빈 pass 하루 1 이하(새 대상을 기록한 날은 2).
- 만기 전 점검 1회의 쓰기 연결 0, 읽은 job 수와 소비 행 수.
- 자원 부족 60분 동안 worker 기동 수와 inventory 읽기 수.
- 미리보기 소요 시간. `admission_view`가 adapter와 모델 식별자를 확인하고 runtime 탐침을 띄울 수 있어 UI의 60초 한도와 비교한다.
- 원격 개발 검증 호스트에서 미리보기 메모리와 OS 관측의 차이, 승인부터 trainer 시작까지의 시간.

## 사용자 결정

남은 결정은 없다. 확정된 것은 다음과 같다.

- 3회 실패로 차단된 학습은 즉시 학습으로도 실행하지 않는다. 버튼 대신 차단 사유와 재개 시각을 보인다(2026-12-23).
- 필요한 메모리는 측정 peak(없으면 `maxRssMib`)로 보이고 시작 기준을 함께 보인다.
- 재시도를 기다리는 학습은 당긴다.
- 갱신 대기 중에는 「갱신 대기」를 보인다.
- 필드는 `deferReason`만 더한다.

## 확인하지 못한 것

- 제품 코드는 바꾸지 않았다. 시제품은 설계 1의 1~5항, 2, 3, 4의 미정산 처리, 5의 `admit` 순서만 구현했다. 값 검증(C02~C07, C09, C11), `expect_seq`(H01, H03), family 확인(A10, A11), 화면은 기대값이다. 즉시 학습은 digest와 승인 쓰기만 흉내 냈고, 차단 상태의 승인 거절(M18, M19)은 기대값이다.
- I24의 혼합 job과 혼합 저널(S13, S14)은 실행하지 않았다.
- S03의 상위 버전 소유는 `_version_behind` 분기를 실행하지 않았다. S07~S12의 미정산 갱신은 상위 버전이 남긴 intent를 실제 writer로 만든 상태다.
- 가 안의 줄 수는 추정이다. 구현하지 않았다.
- J20의 부하성 실패와 그 원인.
- 실제 모델의 적용 단계가 쓰는 메모리. 공유 판정을 유지하는 근거는 코드 확인이다.
- P2-6의 후속 기동은 기동 함수 호출 1회로 확인했고 실제 프로세스를 띄우지 않았다.
- first-index와 합친 코드는 실행하지 않았다.
- UI 줄 수는 각 브랜치 증감을 더한 값이다. 실제 병합 결과는 충돌 해소에 따라 달라질 수 있다.
