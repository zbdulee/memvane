# 1.1.19 전역 Selector 일정·admission·즉시 학습 설계

대상은 [ROADMAP](../ROADMAP.md) 1.1.19의 「전역 Selector 일정의 남은 경계」, 「자원 admission과 전역 Selector」, 「전역 Selector 즉시 학습」이다. 커밋 1(일정 경계)은 이 브랜치에 구현되어 있고, 커밋 2(admission)와 3(즉시 학습)은 설계만 있다. 파일:줄과 「현재 코드」는 커밋 1을 넣기 전의 `8d444069` 기준이며 `global_selector*.py`는 `memvane/learning/context_learning/`에 있다.

근거 표기: **재현**은 합성 fixture에서 현재 코드를 실행해 관측한 값, **시제품**은 저장소 밖 복사본에 이 설계를 구현해 관측한 값(커밋 1의 칸은 회귀 시험이 같은 값을 단정한다), **코드**는 읽고 판정한 값, **기대**는 아직 실행하지 않은 값이다. 재현에는 가짜 trainer와 주입 시계를 쓴다. 실제 학습·모델 로드·유료 호출은 없다.

## 결론

세 항목은 규칙 하나를 공유한다.

> **원장의 만기는 지금 진행할 수 있는 의무의 만기 중 가장 이른 값이다. pass가 끝내지 못한 의무는 그때 읽은 증거에 묶어 보류하고, 증거가 바뀌면 보류가 풀린다.** 증거는 새 gold 세대(`inputDigest`)와 미정산 갱신 목록(`namespace-sweep.json`)이다. 전역 wake는 원장 만기나 scan 만기가 지났을 때만 pass를 연다.
>
> **외부 변화가 없으면 tick은 같은 pass를 다시 열지 않는다.** 결과를 돌려주거나 잡는 예외(`ResourceDeferred`·`OSError`·`sqlite3.Error`)로 끝난 pass는 `settle_pass` 한 곳을 지나고, 지금 만기인 채 남은 의무는 그곳에서 반드시 뒤로 보류된다. 그 밖의 예외는 정산하지 않고 큐의 60초 재시도에 맡긴다.

- 미정산 갱신을 기다리는 의무는 하루 보류하고 다른 의무를 가리지 않는다. 정산되면 갱신 목록이 바뀌어 다음 tick에 풀린다.
- pass와 sweep은 같은 함수로 「미정산」을 판정한다. 쓰기 증명 실패는 요청만 막고 판정을 바꾸지 않는다.
- 즉시 학습은 만기를 현재로 쓰는 원장 쓰기다. 새 wake kind, settings 키, 즉시 실행 표시가 필요 없다.
- 새 저장 필드는 `global-schedule.json`의 `deferReason` 하나다. 갱신 대기 시작 시각은 새 열이나 파일 없이 기존 보류 표의 전용 행 하나에 둔다. 마지막으로 정산한 pass가 본 갱신 목록의 digest도 같은 표의 행 하나에 둔다.
- 상한은 미정산 동안 하루 1회의 빈 pass다. 하루 상한은 사용자가 승인했다(값은 상수 `RENEWAL_HOLD_SECONDS` 하나).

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

ROADMAP에 없는 결함 하나를 더 재현했다. **차단된 case가 새 gold 없이 다시 학습될 수 있다.** 차단 제외(`global_selector_recovery.py:173-188`)가 배치 id로만 비교하는데 id에는 replay case가 들어간다. fresh 1건과 replay 1건의 배치가 차단된 뒤 replay만 사라지면 같은 fresh case가 다른 id로 바로 학습된다(trainer 1). 설계 2에서 고치며 commit 1 범위다.

손상 칸도 재현했다. 모두 commit 2 범위다.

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
| 새 저장 필드 | 1 (`unsettled`) | 0. 기존 보류 행의 상태 문자열에 `renewal:` 접두사를 쓰고 `waiting`, `scanned` 행 2개를 더한다 |
| 고칠 제품 줄(설계 1~4의 갱신·보류 부분) | 약 +170 / −70 (추정) | 제품 8개 파일 +343 / −135 (시제품 실측. 재리뷰 지적과 표시·로그를 포함한 값이라 가 안의 추정과 범위가 다르다) |
| 저널 phase별 예외 | 필요하다. `rolling_back` 등을 빼지 않으면 복구가 멈춘다 | 없다. pass가 실제로 막힌 의무만 보류한다 |
| 열린 job 옆의 scan | 정산 규칙을 따로 만들어 만기를 비워야 한다 | 갱신 목록에 든 namespace의 열린 일은 scan을 가리지 않는다. 그 밖의 열린 job은 지금처럼 가린다 |
| 보류 중 온 정산 신호 | 만기만 쓰면 보류에 묻힌다. 보류 행도 지워야 한다 | 증거가 바뀌어 보류가 무효가 된다 |
| 신호를 잃었을 때 | 만기가 없어 깨어나지 않는 칸이 생긴다 | 하루 뒤 pass 1회가 다시 본다 |

**나를 고른다.** 저널 phase별 예외가 없고, 신호를 잃어도 멈추는 칸이 없다.

보류에는 하루 상한을 둔다. 무기한으로 두려면 모든 정산이 갱신 목록을 바꾼다는 증명이 필요한데, sweep 파일을 쓰지 못하면 목록이 바뀌지 않는다. 대가는 정산되지 않는 동안 하루 1회의 빈 pass다(trainer 0, 유료 호출 0). 이 상한은 사용자가 승인했다.

### 1. 만기와 보류 (`global_selector_wake.py`)

1. 보류 상태에 증거 `[inputDigest, digest(실행 중인 버전, 정렬한 targets)]`를 넣는다. 버전은 sweep 파일의 값이 아니라 `plugin_version()`이다. 파일을 못 써도 버전이 바뀐 것이 한 번만 드러난다. job·저널은 지금의 상태 값 뒤에 더하고 scan은 증거만 쓴다. scan 만기는 상태에 넣지 않는다. 손상된 sweep 파일의 targets는 `null`로 넣는다.
2. **`settle_pass`가 잡는 예외까지 포함한 pass의 끝이다.** `waiting_interval` 같은 조기 반환, `WakeRetry`, `ResourceDeferred`·`OSError`·`sqlite3.Error`도 이곳을 지난다. `ValueError`·`KeyError`는 잡지 않는다. 그런 pass는 정산 없이 끝나고 큐가 60초마다 다시 시도한다(`8d444069`와 같은 횟수). 예외 종류를 넓히지 않는 것은 상태 손상을 결과로 감추지 않기 위해서다. 정산 자체가 실패하면 `global_ledger_unwritable`로 wake 행을 남겨 60초 뒤 다시 시도한다. pass는 시작할 때의 증거와 `scheduleSeq`를 기억하고 자기 일정 쓰기가 올린 sequence를 따라간다. job이 없는 자원 보류(`_defer_before_start`)의 쓰기도 자기 쓰기다. 자기 쓰기는 새 handoff로 세지 않는다. 정산은 만기가 된 의무가 없을 때까지 아래 표를 위에서부터 적용한다.

   | 순서 | 가장 이른 의무 | 처리 |
   |---:|---|---|
   | 1 | 없거나 만기가 뒤다 | 끝 |
   | 2 | 지금 만기이고, pass 도중 증거나 sequence가 바뀌었다 | 그대로 두고 끝. 다음 tick이 새 상태로 다시 본다 |
   | 3 | 미정산 갱신을 기다린다 | `renewal:` 상태로 하루 보류하고 다음 의무를 본다 |
   | 4 | 끝까지 읽은 scan이고, 이 pass가 다른 일을 진전시켰다 | 그대로 두고 끝. 다음 tick이 scan을 진행한다 |
   | 5 | 그 밖 | 60초부터 두 배, 하루 상한으로 보류하고 다음 의무를 본다 |

   3번의 대상은 끝까지 읽은 scan, 기여 namespace가 미정산인 job과 저널, 그 저널 때문에 적용 자리를 기다리는 `trained` job이다. 진전은 닫힌 job 수, 시도 수 합, 소비 행 수, 저널 phase 중 하나가 바뀐 것이다. 넷 다 새 gold 없이는 끝없이 바뀔 수 없으므로 4번도 반복되지 않는다. 등록 실패의 정산은 지금처럼 scan에만 보류를 건다.

   증거와 sequence가 그대로면 표보다 먼저, **자기 기여 namespace가 미정산인 job을 만기 전이라도 함께 하루 보류한다**(S31, S47). pass는 기여자 하나라도 미정산이면 그 job을 분류·학습·종료하지 않으므로(`_classify_job`), 그 job의 만기에 연 pass는 할 일이 없다. 보류는 `retry_at` 위에 얹고 그 값을 바꾸지 않는다. 갱신 정산이나 새 gold로 보류가 풀리면 원래 만기로 돌아간다. 저널 때문에 기다리기만 하는 다른 프로젝트의 job은 넣지 않는다(S46).
3. 5번의 길이는 지금 규칙을 쓴다. `WakeRetry`가 준 지연은 하한이다. `waiting_interval`로 끝난 pass의 scan은 그 pass가 돌려준 `retryInSeconds`를 하한으로 쓴다. scan이 고른 배치가 재시도를 기다리는 바로 그 job이라, 그 전에는 증거가 바뀌지 않는 한 결과가 같다. inventory를 읽지 못한 scan(`WakeRetry`이거나 `scan['preserve']`가 있음)은 3번과 4번에 들지 않는다.
4. 보류를 쓰는 트랜잭션은 `BEGIN IMMEDIATE`로 열고 그 안에서 일정을 다시 읽는다. handoff는 만기를 쓴 뒤 같은 DB에서 보류를 지운다. 따라서 handoff의 만기 쓰기는 이 읽기보다 먼저여서 sequence로 드러나거나, 그 삭제가 보류 뒤에 실행된다.
5. 의무는 저널, 열린 job, 재장전 대기와 scan 순서로 본다. `renewal:` 보류인 저널과 job, 그리고 **기여 namespace가 갱신 목록에 있는 저널과 job은 만기 전이라도 뒤의 일을 가리지 않는다.** 그 밖의 열린 일은 지금처럼 가린다. 가리는지만 바꾸므로 그 job의 상태·시도·실패 수·재시도 시각은 그대로다. scan을 정산하는 pass(`_finish_schedule`)는 일정을 쓰기 전에 `scan` 보류 행을 지운다.
6. 보류 행은 `until`이 유효한 시각이고 `60 ≤ backoff ≤ 86,400`일 때만 쓴다. 아니면 없는 행으로 보고 다음 보류가 덮어쓴다.
7. 보정 쓰기는 읽은 `status`·`retry_at`·`updated_at`을 조건으로 건다. 바뀌었으면 쓰지 않는다. 숫자가 아닌 `updated_at`은 현재 시각으로, 숫자가 아닌 `failures`·`attempts`는 재장전 불가로 본다.
8. 점검은 읽기 전용 연결로 계산하고 보정이 필요할 때만 쓰기 연결을 연다. job은 열린 상태와 재장전 후보만, 소비 행은 그 job의 evidence key만 primary key로 읽는다.

### 2. scan 만기 (`global_selector.py`, `global_selector_recovery.py`)

- `_finish_schedule`은 남은 fresh gold가 있으면 지금처럼 `now + 3시간`을 쓴다. 미정산 갱신만 남았으면 `now`를 쓰고 갱신 보류에 맡긴다. 3시간 뒤로 쓰면 다른 namespace의 새 gold가 그만큼 늦어진다.
- `_empty_inventory`는 저널의 기여자가 미정산이면 `WakeRetry`로 끝내지 않고 scan을 정산한다. 그대로 두면 이미 읽은 scan이 60초부터 다시 돈다(시제품: 3시간에 pass 6회 더).
- **차단 제외는 배치 id가 아니라 fresh key로 한다.** `select_unblocked`가 고른 배치의 fresh key가 모두 그 family의 차단 job들이 가진 key 안에 있으면 replay 구성과 id에 상관없이 건너뛰고, 그 key를 빼고 다시 고른다. 차단되지 않은 fresh case가 하나라도 있으면 지금처럼 차단된 case와 함께 학습한다.
  - pass, handoff(`schedule_if_needed`), 정산(`remaining_fresh`), 즉시 학습의 미리보기와 승인이 모두 이 함수로 고른다.
  - 재장전 시각이 지난 차단 job은 pass가 선택 전에 `rearm`으로 `queued`로 바꾸므로 차단 key에서 빠져 정상으로 재시도한다. 그때 replay가 사라졌으면 옛 job은 `superseded`가 되고 같은 fresh case가 새 배치로 1회 학습된다.
  - 서로 다른 job에서 차단된 case끼리도 새 배치로 묶지 않는다. 한 job만 재장전되면 그 case는 막힌 것이 아니므로 다른 차단 case와 한 배치가 될 수 있다. 지금 규칙과 같다.
  - 한계: 자동 재시도가 없는 최종 차단의 case는 배치 구성이 바뀌어도 새 gold가 올 때까지 학습하지 않는다.
- `schedule_if_needed`와 `handoff_from_project`는 `global_selector_handoff.py`에 있다. `global_selector.py`는 741줄로 상한 800줄 안이다. 호출부는 새 모듈을 직접 부르고 별칭을 두지 않는다.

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
- **판정이 먼저고 쓰기 증명은 요청 여부만 정한다.** `_request`는 `renewal_state`를 먼저 계산한다. 유지해야 하는 판정이면 증명이 실패해도 목록에 둔다. 증명이 실패하거나(`writer_floor`, `provider_identity_changed` 등), 설치 id가 다르거나, 상위 버전이 소유하면(`_version_behind`) 요청만 하지 않는다. 증명 실패로 목록에서 빼면 pass가 다시 등록해 tick마다 pass가 열린다(재현: 이전 시제품은 40 tick에 pass 40회, 이 설계는 2회).
- `default_enrollment.authorized`도 안에서 쓰기 증명을 부른다. 그래서 순서만 바꾸면 실제 `writer_floor`에서 pass와 sweep이 모두 「판정 없음」이 되고 다른 프로젝트의 학습까지 미뤄진다(시제품으로 확인). 설치 기록이 그 namespace를 가리키는지만 보는 `bound(decision, project, root)`를 `authorized`에서 떼어 `_request`와 `_renewal_status`가 쓴다. `authorized`의 결과와 나머지 호출부는 그대로다. `bound`는 아무 쓰기도 허가하지 않고 보류와 표시만 정한다.
- `_request`는 일정을 쓰지 않는다. **목록에서 빠지는 것이 정산이다.** `reconcile`은 만기를 상태로 정한다. 정산한 pass가 시작할 때 본 갱신 digest를 `global_wake_holds`의 `scanned` 행에 남기고(시작 뒤의 변화가 그 pass가 스스로 미정산으로 판정해 더한 대상뿐이면 그 대상까지 넣은 digest, S24), sweep은 지금 digest가 그 값과 다를 때만 만기를 현재로 쓴다. 이미 만기면 쓰지 않는다. 확인은 요청 전에 한 번, 파일을 바꾼 뒤에 한 번 한다.
  - 파일을 쓴 뒤 만기를 쓰기 전에 중단되면 digest가 계속 달라 다음 tick이 만기를 쓴다.
  - 버전이 바뀌면 파일을 쓰기 전에도 digest가 달라 요청 전에 만기가 잡힌다(기존 시험 `test_account_runtime_arms_upgrade_scan_without_project_wake`의 계약).
  - sweep 파일만 계속 쓰지 못하면 digest가 그대로라 pass 1회로 끝난다.
  - 원장이나 일정을 쓰지 못하면(`_ask_scan`) 만기만 다음 tick으로 미루고 갱신 요청은 그대로 낸다. timer는 그동안 계속 점검한다.
  - 목록이 늘 때도 만기를 현재로 쓴다. 그래서 대상이 새로 등록될 때마다 3시간 간격을 기다리지 않는 학습이 한 번 생길 수 있다. 대상마다 한 번을 넘지 않으므로 허용한다.
  - 이 규칙은 pass 끝의 보류로 대신할 수 없다. 이미 정산해 의무가 없는 scan의 만기를 pass 밖의 sweep이 다시 만드는 경로이기 때문이다. 정산한 scan에도 보류를 남기면 읽기 실패 handoff의 새 gold까지 늦어진다.
- `remember_target`은 sweep 잠금이 잡혀 있으면 `ResourceDeferred`를 낸다. 기록되지 않은 namespace를 하루 보류하면 풀어 줄 신호가 없기 때문이다. pass는 60초 보류로 다시 시도한다.
- 한 namespace에서 난 `ResourceDeferred`·`OSError`·`sqlite3.Error`는 정산이 아니므로 그 대상만 유지하고 나머지를 계속 본다. 지금은 `ResourceDeferred`가 `ValueError`로 잡혀 목록에서 빠지고, 다른 I/O 오류는 sweep 전체를 중단한다. 파일이 없거나 등록 기록이 맞지 않는 대상만 뺀다.
- 손상된 sweep 파일은 빈 상태로 보고 현재 버전의 열거를 다시 한다.
- **한계: 목록에 남는 대상의 판정만 바뀌면 보류가 풀리지 않는다.** 미정산이 `renewal_execution_changed`나 `renewal_reapproval_publish_pending`으로 바뀌어도 `targets`는 `[root, project]`뿐이라 digest가 같다. 그 namespace의 기여 job은 철회 확인을 최대 하루 늦게 받는다(시제품: 판정이 바뀐 뒤 첫날 pass 0, 하루 뒤 1). 그동안 그 job은 학습도 적용도 하지 않는다. 다른 프로젝트의 scan은 가리지 않지만, 그 namespace의 저널이 열려 있으면 적용 자리를 기다리는 다른 프로젝트의 `trained` job도 새 gold가 없는 한 최대 하루 함께 보류된다(`_waits`가 저널의 `source_refs`를 더한다). `targets` 행에 판정을 세 번째 값으로 저장하면 digest에 넣을 수 있지만 저장 형식이 늘어난다. 늦어지는 것이 최대 하루이고 잃는 일이 없어 넣지 않는다. 갱신이 끝나 다시 읽을 수 있게 된 namespace가 낡은 Codex 목록이나 미게시 버전 때문에 목록에 남는 경우도 같다. 목록이 그대로여서 `renewal:` 보류가 최대 하루 남고, 그 namespace의 새 gold가 handoff되면 그때 풀린다.

#### 갱신이 풀리지 않는 상태의 표시

- **로그.** 미정산 namespace가 있는 pass는 끝에 `learning.global_selector` 이벤트를 `phase: sweep`, `outcome: waiting`으로 한 줄 남긴다. 값은 `reason`, `reasons`, `namespaces`(개수), `waitingSinceEpoch`다. 사유는 요청을 막은 이유(`writer_floor`, `provider_identity_changed`, `version_behind`, `install_changed`), 요청이 나간 `renewal_requested`, sweep 파일이 현재 버전이 아닌 `sweep_incomplete`, 읽지 못한 `renewal_unverified`다. tick이 아니라 pass가 쓰므로 같은 사유가 tick마다 쌓이지 않는다. 증거가 그대로면 하루 한 줄이다.
- **화면.** 「갱신 대기」와 대기 시작 시각을 보인다.
- **시작 시각.** `global_wake_holds`에 `obligation='waiting'`, `state=<epoch>` 행 하나를 둔다. pass가 미정산을 보면 없을 때만 넣고, 끝까지 읽은 inventory에 미정산이 없으면 지운다. 보류 행의 상태 문자열에 시각을 넣는 방식은 등록 실패 등의 일반 보류가 그 행을 덮으면 시각을 잃어(시제품으로 확인) 쓰지 않는다. 여러 namespace가 이어서 기다리면 그중 처음 시작한 시각이다.
- sweep이 통째로 실패하면 `reconcile_wake`가 예외를 잡고 다시 시도한다. 기다리는 갱신이 있으면 위 로그와 화면에 드러난다. 기다리는 갱신이 없으면 막힌 학습도 없어 따로 알리지 않는다.
- 이 표시는 정산이 끝난 뒤의 부가 쓰기다. `note_waiting`과 사유 계산이 실패해도 예외를 잡아 끝난 pass의 결과를 바꾸지 않고, 다음 pass가 다시 쓴다.
- `waiting`과 `scanned` 행은 만기 계산과 보류 판정이 읽지 않는다. 의무의 key(`scan`, `job:<id>`)로만 보류를 찾는다.

### 4. handoff와 일정 파일 (`global_selector.py`, `global_selector_apply.py`)

- handoff는 inventory 전에 `scheduleSeq`를 읽고, 만기와 `inputDigest`를 일정 잠금 안에서 한 번에 비교·기록한 뒤 wake를 낸다. sequence가 다르면 inventory부터 한 번 더 읽는다. 또 다르면 `global_schedule_busy`로 아래의 읽기 실패 경로에 맡긴다.
- `write_schedule`에 `expect_seq`를 더한다. `complete_scan_seq`와 달리 만기는 `min`으로 합친다.
- **handoff는 미정산 namespace를 빼고 세대를 계산한다.** 지금은 다른 프로젝트 하나가 미정산이면 inventory 전체가 실패로 끝나 `inputDigest`를 쓰지 못한다. 그러면 새 gold가 보류를 풀 수 없다. 읽을 수 있는 새 gold가 없고 미정산만 있으면 만기만 남기고 보류는 유지한다.
- inventory를 읽지 못한 handoff는 만기가 이미 지났어도 일정을 다시 써 `scheduleSeq`를 올리고, 그 뒤 `scan`의 갱신 보류만 지운다. sequence가 그대로면 동시에 끝나는 pass가 그 신호를 하루 보류로 덮는다(재현: 이전 시제품은 86,400초, 이 설계는 0초). 이름을 알 수 없는 새 gold가 있을 수 있다. 재시도 보류는 지우지 않는다. 지우면 읽기 장애가 이어지는 동안 handoff마다 60초부터 다시 시작한다(기존 시험 `test_scan_hold_advances_once_per_inventory_deferral`의 계약).
- **scan 만기가 미래면 handoff는 그 만기를 유지한다.** 학습 사이의 3시간 간격이며 바꾸지 않는다. 새 gold는 만기가 없거나 지났거나 보류 중일 때만 바로 학습된다.
- `inputDigest`는 소문자 SHA-256 형식일 때만 인정한다. `null`이 아닌 잘못된 `nextCheckAtEpoch`는 현재 만기로 본다.
- 형식이 손상된 일정 파일은 점검이 Selector 잠금 아래에서 `nextCheckAtEpoch=now`인 새 파일로 바꾼다. sequence는 `int(now)`에서 시작해 옛 pass의 정산과 겹치지 않는다. 소유자·권한·링크 검사에 실패한 파일은 바꾸지 않고 사유를 남긴다.

### 5. wake 처리와 admission (`global_selector.py`, `memvane/runtime/`)

`run_wake`는 행의 사유와 무관하게 아래 순서로 정한다.

| 순서 | 상태 | 결과 |
|---:|---|---|
| 1 | 원장을 읽었고 만기가 없거나 뒤이며, 열린 job에 **가려진** 지난 scan도 없다 | pass와 자원 관측 없이 ACK |
| 2 | 원장 만기나 가려진 scan의 만기가 지났거나, 원장을 읽지 못했다 | `row['admit']()`을 부른다 |
| 3 | 행에 `admit`이 없다 | 실행하지 않고 `WakeRetry(60초)` |
| 4 | `admit`이 예외를 낸다 | `WakeRetry(사유, 60~300초)` |
| 5 | `admit`이 거절한다 | `WakeRetry(사유, 60~300초)` |
| 6 | `admit`이 통과한다 | pass |

- 가려진 scan도 자기 보류를 적용한 만기로 본다. 갱신 보류 중인 scan은 지난 만기가 아니므로 ACK한다(시제품: pass 0). `nextCheckAtEpoch`만 비교하면 보류 중에도 pass가 열린다(이전 시제품: 1).
- 1번에서 scan을 따로 보는 이유: 재시도를 기다리는 열린 job은 scan을 가려 원장 만기가 뒤로 나온다. 이때 새 gold의 handoff가 낸 wake까지 ACK하면 지금 바로 되는 학습이 job의 재시도 시각까지 늦어진다(시제품: 이 조건이 있으면 trainer 1, 없으면 0. 현재 코드는 1).
- `drain`은 `global-selector`를 자원 때문에 재우지 않고 `admit` 호출자를 행에 실어 넘긴다. `WakeRetry`는 시도 수를 늘리지 않고, worker는 뒤 행으로 넘어간다.
- `drain`에 `ready`가 주입되면 `admit`도 그 값을 쓴다. 시험이 실제 호스트 부하에 흔들리지 않게 한다.
- `released_delay_not_due`의 `delayed` 조건을 없앤다. 승격 행과 v1.1.16 지연 행이 같은 규칙을 탄다.
- **공유 판정 자체는 없애지 않는다.** 적용 단계의 모델 로드(`service_load_verifier` → `handle_apply_command`)는 우선순위와 compute 잠금만 보고 메모리를 판정하지 않는다. `needs_compute_admission`에서 kind만 빼면 `trained` job의 적용이 메모리 판정 없이 시작한다.
- `learning`·`auto`는 60초 안의 대기를 유지한다. 예산이 끝날 때 거절된 행의 만기를 60~300초 뒤로 옮겨 후속 worker 연속 기동을 막는다.
- `reconcile_wake`는 `TypeError`도 잡는다. 값 검증이 우선이고 이 처리는 다른 프로젝트의 timer가 함께 죽지 않게 하는 경계다.

### 6. 표시와 family (P3)

- `inspect_global_state`에 `owed: {kind, dueAt, jobId}`를 더한다. `kind`는 `apply`·`train`·`rearm`·`scan`·`renewal`이다. 값은 `wake.owed(write=False)`에서 온다. 미정산 namespace를 기다리는 의무만 있으면 `renewal`이고 화면은 다음 시각 대신 「갱신 대기」와 대기 시작 시각(`waitingSince`)을 보인다.
- `due_block_family`는 `verify_contributors`로 gold 참조까지 확인한다. 철회가 증명된 차단 job은 `superseded`로 닫는다. 건너뛰기만 하면 만기가 남아 빈 pass가 매일 반복된다. 잠금·I/O 때문에 확인하지 못하면 닫지 않고 보류한다.

### 7. 즉시 학습

서버 로직은 새 `global_selector_manual.py`에 두고 기존 `learning-shared` 명령의 `global-train-preview`, `global-train-apply <sha>`로 부른다.

**미리보기**는 원장과 일정을 바꾸지 않는다. 판정은 두 단계다.

1. **원장만 읽는다.** 읽기 전용 연결(`_db(read_only=True)`)과 `wake.owed(write=False)`만 쓴다. `_db`의 기본 연결은 DDL을 실행하고 `owed`의 기본값은 보정을 쓰므로 부르지 않는다. 열린 일과 scan 의무가 없으면 `renewal_pending`·`revocation_check`·`blocked`·`final_block`은 여기서 끝나고 inventory를 읽지 않는다. 따라서 이 거절은 원장, 일정, sweep 파일, 큐에 아무것도 쓰지 않는다.
2. **scan 의무가 있을 때만 inventory를 읽는다.** 새 gold가 있는지는 원장만으로 알 수 없다. 이 읽기는 `remember_target`으로 갱신 대상을 sweep 파일에 기록할 수 있어 읽기 전용 모드에서는 미리보기도 403이다. 고를 배치가 없으면 차단 job이 있어도 판정은 `blocked`가 아니라 `no_new_gold`이고 차단 사유와 재개 시각을 함께 안내한다.

판정은 위에서부터 첫 행을 쓴다.

| 순서 | 판정 | 조건 | 승인 |
|---:|---|---|---|
| 1 | `already_training` | `global-selector.lock`이 잡혀 있고 `global_cycles`에 `training` 행이 있다 | 불가 |
| 2 | `busy` | 잠금만 잡혀 있다. 주기 점검이나 학습 없는 pass다 | 불가. 잠시 뒤 다시 |
| 3 | `ready` | 적용 대기 저널·job이나 재시도 대기 job이 있다. `renewal:` 보류와 갱신 목록에 든 것은 제외한다. 또는 scan 의무가 있고 **`select_unblocked`가 배치를 돌려준다.** 같은 순서로 대상을 고른다. scan 의무가 있다는 것만으로는 `ready`가 아니다 | 가능 |
| 4 | `renewal_pending` | `renewal:` 보류인 의무만 있다 | 불가 |
| 5 | `revocation_check` | 철회 재확인 대기 job만 있다 | 불가 |
| 6 | `blocked` | 원장에 trainer 실패 3회 뒤 재장전 대기만 있다. 1단계에서 정한다. 차단 사유와 재개 시각을 함께 준다 | 불가. 재개 시각이 지났어도 재장전은 timer의 pass가 한다 |
| 7 | `final_block` | 원장에 자동으로 다시 시도하지 않는 차단만 있다. 1단계에서 정한다: 시도 상한 도달, `apply_blocked`, `retry_at=0`인 차단. 차단 사유를 준다 | 불가. 새 gold가 오면 새 배치로 학습한다 |
| 8 | `no_new_gold` | 원장에 의무도 최종 차단도 없다. 또는 scan 의무는 있지만 `select_unblocked`가 고를 배치가 없다 | 불가. 차단 job이 있으면 그 사유와 재개 시각을 안내 |
| 9 | `no_eligible_projects` | 기본 학습 등록 프로젝트가 없다 | 불가 |

- **자동 경로와 승인은 같은 선택 함수 `select_unblocked`를 쓴다.** 미리보기와 승인은 pass와 같은 인자(anchor, case 목록, 소비 key)로 부르고, 돌려받은 배치의 유무로 `ready`를, 그 배치로 `blockedCases`를 정한다. 고칠 함수는 `select_unblocked` 하나이고 조건은 설계 2의 fresh key 포함 여부다. `select_training_batch`는 바꾸지 않는다. 제외할 key를 `excluded`로 받는 지금 계약이면 충분하다.
- 차단된 job과 새 gold의 scan이 함께 있으면 `ready`이고 대상은 scan이다. **이때 새 배치에는 이전에 막힌 case도 새 gold와 함께 들어가 학습된다.** 지금 규칙이며 바꾸지 않는다. 미리보기는 고른 배치의 fresh key 중 차단 job이 가진 key의 수를 `blockedCases`로 준다. 차단된 job은 차단 사유와 재개 시각을 안내만 한다. 승인은 그 job의 실패 수와 재장전 시각을 바꾸지 않는다.
- **메모리 값**은 셋을 함께 준다. 지금 가용량, 필요한 메모리(측정 peak, 없으면 정책 `maxRssMib`)와 그 출처, 실제 시작 기준(`minAvailableMib` + `admission_view`의 추정치). 통과·보류는 시작 기준으로 판정한다. 필요량과 시작 기준이 다르면 화면에 「판정은 시작 기준을 쓴다」고 적는다.
- 자원 판정은 공유 정책과 학습 정책을 순수 함수 `decision()`으로 각각 보고 더 엄격한 결과를 쓴다. 회복 대기 파일은 읽기만 한다. `Coordinator.check`는 그 파일을 쓰므로 부르지 않는다. 보류 판정이어도 승인할 수 있다. 시작 시점에 다시 판정하기 때문이다.
- `previewSha256`은 고른 의무의 종류와 id, 열린 job의 상태·시도·실패 수, `inputDigest`, `lastTrainedAtEpoch`, 가장 최근에 바뀐 job 행의 id·상태·시도·실패 수를 묶는다. 메모리와 만기는 넣지 않는다. 넣으면 확인하는 사이 항상 달라진다.
- 최근 job 행이 필요한 이유: `lastTrainedAtEpoch`는 적용까지 끝난 학습만 바꾼다. 상한 초과로 바로 차단된 학습 뒤에는 그대로라 같은 digest가 통과해 다음 배치를 학습한다(시제품: trainer 2).

**승인**은 Selector 잠금을 비차단으로 잡고 판정과 digest를 다시 계산한다. 판정이 `ready`가 아니면 digest가 같아도 그 판정으로 거절하고 아무것도 쓰지 않는다. 화면의 버튼 상태에 기대지 않는다.

1. job이면 `retry_at`을 현재로 쓴다. 읽은 상태와 `retry_at`이 조건이고 철회 재확인 대기는 제외한다. 그 job의 보류 행도 같은 트랜잭션에서 지운다.
2. 일정을 `reconcilePending=true`로 쓴다. scan이면 `scan` 보류 행을 지우고 만기를 현재로 쓴다.
3. 잠금을 놓고 기존 `global-selector` wake를 `pull_due=True`로 낸다. 일반 offer는 `WakeRetry`로 미뤄진 행의 만기를 당기지 않는다(재현: 300초 그대로, `pull_due`는 0초). 큐가 가득 차도 원장 만기는 남고 timer가 다시 낸다.

중복 클릭은 학습 전이면 같은 값을 다시 쓰고 큐 행 1개를 유지한다. 학습 중이면 `already_training`, 끝난 뒤면 fresh gold가 남아 있어도 `preview_changed`다. 승인 하나에 trainer는 최대 1회다. 첫 색인 행이 있으면 그 행이 먼저 실행된다.

job이 없는 자원 보류는 사유가 진단 로그에만 남는다. 일정 파일에 `deferReason`을 더해 `_defer_before_start`가 만기와 함께 쓰고, 정산만 지운다. 화면은 이 값을 읽는다. 구현 조건: `write_schedule`은 매번 새 dict를 만든다(`global_selector_apply.py:679-690`). `deferReason`을 이전 값에서 옮겨 담고, `complete_scan_seq`를 받은 정산 쓰기에서만 지운다. 그러지 않으면 handoff나 보정 쓰기가 사유를 지운다. 공유 admission의 거절 사유는 큐 행에 이미 있다.

**화면 요소**(배치는 ui-copy 레인의 Runtime 구조를 따른다)

- 전역 Selector 영역의 `즉시 학습` 버튼. 읽기 전용이면 숨기고, 승인할 수 없는 상태면 끄고 이유를 보인다. `blocked`면 버튼 대신 차단 사유와 재개 시각을 보인다.
- 기존 확인 창에 가용 메모리, 필요한 메모리와 출처, 시작 기준, 지금 판정과 사유, 대상 작업. `blockedCases`가 1 이상이면 「이전에 막힌 사례 N건 포함」. 재시도를 기다리는 학습이면 실패 수가 유지되어 차단에 빨리 이를 수 있다고 적는다.
- 승인 뒤 「학습 요청됨」. 보류되면 사유와 다음 시각. 앞선 작업이 있으면 대기 안내.
- 상태 줄에 원장 만기와 작업 종류(P3-1).

**한계.** 미리보기가 Selector 잠금을 잡은 순간 `run_wake`의 pass가 겹치면 그 pass는 기존 잠금 경합과 같이 `busy`로 끝나고 행은 ACK된다. 원장 만기는 남아 있어 다음 tick의 점검이 wake를 다시 낸다. 늦어질 뿐 의무를 잃지 않는다. 이 겹침은 실행하지 않았다.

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
| S03 | 상위 버전이 journal의 `writer_floor`를 올림 | 실제 증명이 `writer_floor`로 거절. 요청 0, 목록 유지. 독립 프로젝트 B는 학습 1. 정산되면 A의 job 적용 | S01 | A 0, B 1 | 하루 보류 | 시제품(journal에 쓴 실제 floor와 실제 증명 함수) |
| S28 | S03 대신 provider identity가 바뀜 | `provider_identity_changed`로 거절. 요청 0, 목록 유지. 같은 provider를 쓰는 B도 inventory에서 빠짐. identity가 돌아오고 정산되면 A 적용, B 학습 | S01 | 0, 복구 뒤 1 | 하루 보류 | 시제품 |
| S29 | 판정은 미정산인데 증명만 계속 실패, tick 40회 | 목록과 증거가 그대로 | 2 | 0 | 하루 보류 | 재현. 이전 시제품은 40 |
| S04 | 보류 중 정산 | 목록에서 빠져 보류가 풀림 | 1 | gold가 있으면 1 | 남은 gold가 있으면 +3시간, 없으면 없음 | 시제품 |
| S05 | sweep이 파일을 쓴 뒤, 만기 쓰기 전 중단 | digest가 달라 다음 tick이 만기를 씀 | 1 | 1 이하 | S04 | 시제품 |
| S06 | pass가 미정산으로 읽은 뒤 정산됨 | 증거가 달라 보류를 쓰지 않음 | 2 | 1 이하 | 현재 | 시제품 |
| S07 | 미정산 A의 `trained` job, B에 gold | B 학습·적용. A의 job 유지 | 1 | 1 | 하루 보류 | 시제품(실제 미정산 갱신) |
| S08 | S07에서 B의 새 gold | handoff가 A를 빼고 세대를 써 보류가 풀림 | 1 | 1 | 하루 보류 | 시제품(실제 미정산 갱신) |
| S09 | S07에서 A 정산 | A의 job 적용 | 1 | 0 | 없음 | 시제품(실제 미정산 갱신) |
| S10 | 미정산 A의 저널, B에 gold | B 학습 뒤 `trained`로 대기, 저널 유지 | 1 | 1 | 하루 보류 | 시제품(실제 미정산 갱신) |
| S11 | S10에서 B의 새 gold | 세대마다 pass 1회. 앞선 B 배치가 적용 자리를 기다려 학습하지 않음 | 1 | 0 | 하루 보류 | 시제품(실제 미정산 갱신) |
| S12 | S10·S11 뒤 A 정산 | 저널 적용, B 적용, 남은 gold는 3시간 뒤 학습 | 3 | 1 | 없음 | 시제품(실제 미정산 갱신) |
| S13 | I24: A+B 혼합 `trained` job, A 미정산 | B 단독 학습·적용 1. A 정산 뒤 혼합 job `superseded` 1, 소비되지 않은 A의 case는 replay와 함께 1회 학습·적용 | 2, 정산 뒤 남은 case의 pass | B 1, 정산 뒤 1 | 없음 | 회귀 시험 |
| S14 | I24: A+B 혼합 저널, A 미정산 | B 단독 학습·저장 1. A 정산 뒤 혼합 저널 적용 1. B 단독 job은 그 적용으로 case가 모두 소비되어 의무가 없는 `trained`로 남고, 다음 새 gold의 pass가 `superseded`로 닫는다 | 3 이하 | 1 | 없음 | 회귀 시험 |
| S15 | **갱신이 중간에 멈추고 설치 버전은 현재 버전** | pass와 sweep 모두 미정산. 요청 계속, 목록 유지, 일정 쓰기 0 | S01 | 0 | 하루 보류 | 시제품. 현재 코드는 sweep이 버림(재현) |
| S16 | S15의 갱신이 끝남 | 기록이 `renewed`가 되어 목록에서 빠짐 | S04 | S04 | S04 | S04와 판정표로 확인 |
| S17 | `renewal_publish_pending` | pass와 sweep 모두 미정산. 기여 job을 철회로 닫지 않음 | S01 | 0 | 하루 보류 | 시제품 |
| S18 | 재승인 필요 | pass는 제외, 요청이 기록을 끝내면 목록에서 빠짐. 기여 job은 기존 철회 확인 | 기존 | 0 | 철회 재확인 시각 또는 없음 | 판정만 시제품 |
| S19 | `renewal_execution_changed`만 지켜봄 | 보류하지 않음. 기여 job은 철회 확인 진행 | 기존 | 0 | 기존 | 판정만 시제품 |
| S20 | 미정산 A의 저널이 `rolling_back` | inventory 전에 복구를 끝내고 job `blocked` | 1 | 0 | 없음 | 시제품 |
| S21 | 미정산 A의 저널이 `prepared` 또는 `pointer_committed`, 다른 대상 없음 | 저널 유지. 3시간 동안 pass 1 | 1 | 0 | 하루 보류 | 시제품 |
| S22 | `pointer_committed`인데 실패 상한에 닿았거나 포인터가 옛 값 | S20과 같은 경로로 복구. 실패 상한은 저널의 `failures`이고, job의 `attempts`만 높으면 S21처럼 하루 보류 | 1 | 0 | 없음(`attempts`만 높으면 하루 보류) | 시험 |
| S23 | 미정산 대상을 sweep 잠금 때문에 기록하지 못함 | inventory 확인 불가로 처리, 60초 뒤 재시도 | 2 | 0 | 60초, 기록되면 하루 보류 | 예외만 시제품 |
| S24 | pass가 새 대상을 기록함 | 자기 기록은 새 소식이 아니다. 바로 갱신 보류 | 1, 이후 하루 1 | 0 | 하루 보류 | 시험. 자기 기록을 새 소식으로 보면 2 |
| S25 | 자원·I/O로 보류된 scan에 정산 신호 | 목록이 바뀌어 보류 무효 | 1 | 1 이하 | 다시 막히면 60초 | 시제품. 현재 코드는 86,400초 유지(재현) |
| S26 | sweep에서 한 namespace가 계속 I/O 오류 | 그 대상만 유지하고 나머지는 정산. 보류가 하루 상한에서 끝남 | 하루 1 | 1 이하 | 하루 | 상한만 시제품 |
| S30 | **갱신 목록에 든 A의 job이 재시도를 기다림(만기 전), B에 gold** | B 학습·적용 1. A의 `failures`·`attempts`·`retry_at` 그대로 | 1 | 1 | 하루 보류의 끝(다른 의무가 없을 때) | 시제품(실제 미정산 갱신). 이전 시제품은 첫 tick에 pass 0, 만기 10,680초 |
| S31 | S30에서 다른 대상 없음, A의 namespace를 읽을 수 없음 | A의 job을 scan과 함께 하루 보류. `retry_at`·`attempts`·`failures`는 그대로 | 1, 이후 하루 1 | 0 | 하루 보류의 끝 | 시험. job을 함께 보류하지 않으면 재시도 시각에 빈 pass가 하나 더 열려 첫날 2 |
| S35 | **A의 job이 재시도를 기다리고, A가 갱신 목록에 있으며 inventory에서 읽힘**(실행 파일 변경, 낡은 Codex 목록, 미게시 버전) | pass가 `waiting_interval`로 끝나고 scan을 job의 재시도 시각까지 보류 | 40 tick에 1 | 0 | A의 재시도 시각 | 시제품. 이전 시제품은 40, 현재 코드는 0 |
| S36 | sweep 파일만 계속 쓰지 못함, 정산된 대상 있음 | digest가 그대로라 한 번만 확인 | 40 tick에 1 | 0 | 없음 | 시제품. 이전 시제품은 40, 현재 코드는 0 |
| S37 | 버전이 바뀐 뒤 sweep 파일을 계속 쓰지 못함 | 새 버전으로 한 번만 확인 | 40 tick에 1 | 0 | 없음 | 시제품. 현재 코드는 40(재현) |
| S38 | A·B의 배치가 `pointer_committed`(또는 포인터만 쓴 `prepared`)이고 B의 namespace는 없어짐. 3시간 간격의 두 pass에서 모두 저널 확인 때는 A가 갱신 대기, 같은 pass의 배치 확인 때는 갱신이 끝남. 둘째 pass의 학습은 자원 거절 | job은 `superseded`, 저널은 열린 채 남음. A가 갱신 목록에 있고 기여자를 계속 읽지 못하면 저널과 scan을 각각 두 배씩 보류. 읽히면 되돌리고 job `blocked` | 15,000초에 16 이하 | 0 | 각 보류의 끝 | 시험. 저널 보류를 정리에서 지우면 34 |
| S39 | S38에서 둘째 pass의 학습이 거절되지 않음. 새 배치는 A의 case만 담는다 | 새 배치는 학습 1회 뒤 `trained`로 대기(`apply_deferred`). 다음 pass가 저널의 기여자 A·B를 확인해 되돌리고(job `blocked`), 새 배치는 다시 학습하지 않고 적용. B의 소비 0 | 4 | 1 | 없음 | 시험. 새 배치가 저널을 마무리하면 B가 없는 모델이 `applied`로 끝남(재현) |
| S40 | S24에서 판정과 기록 사이에 갱신이 정산됨 | sweep이 pass가 끝난 뒤 대상을 빼면 증거가 바뀌어 보류가 풀리고 gold를 확인. pass가 끝나기 전에 빼면 목록이 시작 때와 같아 하루 보류가 끝난 뒤 확인 | 1 추가 | 새 gold가 있으면 1 | 없음(pass 중에 빠지면 하루 보류) | 시험 |
| S41 | S24와 같은 pass 중 새 gold가 handoff됨 | `inputDigest`와 sequence가 달라 보류를 걸지 않음 | 2 | 새 gold가 있으면 1 | 하루 보류 | 시험 |
| S42 | S24와 같은 pass 중 다른 대상이 목록에서 빠지거나, 이 pass가 판정하지 않은 대상이 늘어남 | 목록의 변화가 자기 기록만이 아니므로 보류를 걸지 않음 | 2 | 0 | 하루 보류 | 시험 |
| S43 | S24에서 기록 직후 중단 | 보류 행 없음. 큐가 돌려받은 wake가 pass를 다시 열고, 이번에는 대상이 처음부터 목록에 있어 보류 | 중단 1, 이후 1 | 0 | 하루 보류 | 시험 |
| S44 | S31에서 A의 갱신이 정산됨 | 보류가 풀리고 job의 원래 만기로 돌아감. 재시도 시각 전이면 그 시각에, 지났으면 다음 tick에 학습 | 1 | 1 | 없음 | 시험. 이어진 실패 2회가 3회째에서 `blocked`가 되는 것도 단정 |
| S45 | S31에서 새 gold | 다음 tick에 pass. A가 아직 미정산이면 job과 scan을 다시 함께 보류 | 1 | 새 gold를 학습할 수 있으면 1 | 하루 보류 | 시험 |
| S46 | 미정산 A가 있고, 다른 프로젝트만 기여한 job이 학습 실패·자원·우선순위·복구·철회 재확인으로 재시도를 기다림(A의 저널이 열린 경우 포함) | 그 job의 만기는 그대로. 자기 기여자가 미정산인 job만 보류하고 어느 쪽도 `retry_at`은 바꾸지 않음 | job의 만기에 1 | 기존 | job의 재시도 시각 | 시험. 저널 때문에 기다리는 job까지 넣으면 철회 재확인이 늦어짐 |
| S47 | 미정산 A의 3회 실패 차단이 재장전까지 12시간 남음 | scan과 함께 보류. 정산되면 원래 재장전 시각에 학습 | 1 | 정산 뒤 1 | 하루 보류의 끝, 정산되면 재장전 시각 | 시험. 함께 보류하지 않으면 첫날 2 |
| S48 | pass 도중 실행 버전이 바뀌거나, pass가 목록과 증거를 읽는 사이에 대상이 빠졌다가 그 pass가 다시 기록함 | 시작 증거가 시작 목록의 digest와 달라 자기 기록으로 보지 않음. 보류하지 않고 다음 pass가 다시 봄 | 2 | 0 | 하루 보류 | 시험. 확인하지 않으면 바뀐 상태에 바로 하루 보류가 걸림 |
| S32 | A의 job이 재시도를 기다리고 A는 갱신 목록에 없음 | 지금처럼 scan을 가림(ROADMAP 범위 밖) | 0 | 0 | job의 재시도 시각 | 시제품 |
| S33 | 갱신 대기 중 B가 학습하고 일반 보류가 끼어듦 | 대기 시작 시각 유지, `phase: sweep` 로그는 pass마다 1줄, tick 20회에 0줄 | S07 | 1 | 하루 보류 | 시제품 |
| S34 | 목록에 남은 대상의 판정이 미정산에서 실행 파일 변경으로 바뀜 | 보류 유지, 하루 상한 뒤 철회 확인 | 첫날 0, 뒤 1 | 0 | 하루 이하 | 시제품 |
| S27 | inventory를 읽지 못한 채(`preserve`) 열린 job을 적용함 | job 적용 뒤 scan은 60초부터 재시도 보류 | 1 | 0 | 60초 | 시제품 |

#### 불변식: 외부 변화 없이 40 tick(600초)

60초부터 두 배인 보류의 상한은 600초에 pass 4회다. 자원 보류는 60초 고정 재시도라 10회다. `admit` 횟수는 pass와 같다. 시제품에서 pass가 끝나는 14가지(상태 9, `WakeRetry` 2, 잡는 예외 3)와 남은 의무 4가지(scan, job, 둘 다, scan과 재시도 대기 job), 갱신 목록 포함 여부, 미정산 여부를 곱한 224칸의 최대는 4회였다. 실제 pass로 만든 상태는 다음과 같다.

| 상태 | 시제품 pass | 현재 코드 pass | trainer |
|---|---:|---:|---:|
| 목록에 있고 읽힘: 실행 파일 변경 | 1 | 0 | 0 |
| 목록에 있고 읽힘: 낡은 Codex 목록 | 1 | 0 | 0 |
| 목록에 있고 읽힘: 미게시 버전 | 1 | 0 | 0 |
| 목록에 없음, 재시도 대기 job | 0 | 0 | 0 |
| sweep 파일만 쓰지 못함, 정산된 대상 | 1 | 0 | 0 |
| sweep 파일만 쓰지 못함, 버전 변경 | 1 | 40 | 0 |
| 새 gold 없음 | 1 | 1 | 0 |
| 차단 | 1 | 1 | 0 |
| 학습 실패 | 1 | 1 | 1 |
| inventory를 읽지 못함 | 4 | 4 | 0 |
| 자원 보류, job 없음·있음 | 10 | 10 | 0 |

시제품이 현재 코드보다 1회 많은 칸은 열린 job 뒤의 scan을 확인하는 pass다. 이 pass가 있어야 S30의 B가 첫 tick에 학습한다. 시험 fixture는 `drain`에 `ready`를 주입하므로 `drain`과 `admit`이 한 번씩 불러 호출 수가 pass의 두 배로 보인다. 제품 경로는 전역 행을 `drain`에서 확인하지 않아 한 번이다.

#### 새 배치가 적용될 때 다른 배치의 저널

학습을 마친 배치가 `apply_held_by_renewal`에서 다른 `cycle_id`의 열린 저널을 만나는 경우다. 확정된 전환을 마무리하는 경로는 그 저널의 기여자를 확인하는 `_resume_pending_commit`과 자기 배치의 재개뿐이다. trainer는 모든 칸에서 새 배치의 1회이고 유료 호출은 0이다.

| 저널의 포인터 | 저널 기여자 | 이 pass의 결과 | 다음 pass |
|---|---|---|---|
| 새 값(확정됨) | 미정산 갱신이 있음 | 저널 유지, 새 배치 `trained` | S10. 하루 보류하고 정산되면 풀림 |
| 새 값(확정됨) | 모두 읽힘 | 저널 유지, 새 배치 `trained` | 저널을 먼저 적용하고 새 배치를 적용 |
| 새 값(확정됨) | 하나가 없어짐 | 저널 유지, 새 배치 `trained` | S39. 저널을 되돌리고 새 배치를 적용 |
| 어느 값이든 | 읽지 못함 | `ResourceDeferred`로 끝나고 저널 유지 | 60초부터 두 배 보류(S38) |
| 옛 값(확정 전) | 미정산 갱신이 있음 | 저널 유지, 새 배치 `trained` | S10과 같다 |
| 옛 값(확정 전) | 모두 읽히거나 없어짐 | 새 배치가 적용 자리를 넘겨받음 | 저널의 job은 자기 의무로 다시 확인 |
| 저널 없음, 끝난 저널, 자기 저널 | 무관 | 적용 또는 재개 | 없음 |

`trained` 저장과 `apply_deferred` 사이에서 멈추면 새 배치의 job이 의무로 남아 다음 pass가 학습 없이 같은 칸을 다시 지난다.

### handoff와 중단

| ID | 상태 | 결과 | D | T | 다음 만기 | 근거 |
|---|---|---|---:|---:|---|---|
| H01 | 옛 inventory의 handoff가 늦게 씀 | sequence 불일치, 다시 읽고 새 세대 유지 | 1 | 1 | S04 | |
| H02 | 같은 세대의 handoff 반복 | 쓰기 0, wake 0 | 0 | 0 | 그대로 | 코드 |
| H03 | 두 번 연속 sequence 불일치 | 읽기 실패 경로로 만기를 남김 | 1 | 1 | 현재 | |
| H04 | 일정 쓰기 전 중단 | 프로젝트 worker의 wake가 다시 handoff | 1 | 1 | 현재 | |
| H05 | 일정 쓰기 뒤, offer 전 중단 | timer가 wake를 냄 | 1 | 1 | 현재 | |
| H06 | offer 뒤 중단 | 큐 행 1개 유지 | 1 | 1 | 현재 | |
| H07 | pass 도중 handoff | sequence가 올라 옛 pass의 정산과 갱신 보류는 쓰이지 않음 | 2 | 2 이하 | 현재 | |
| H15 | pass의 inventory와 정산 사이에 handoff가 inventory를 읽지 못함 | sequence 6→7, 하루 보류를 쓰지 않음. 다음 pass가 다시 본 뒤 보류 | 2 | 1 이하 | 현재, 다음 pass 뒤 하루 보류 | 시제품. 이전 시제품은 86,400초 |
| H16 | inventory를 못 읽는 handoff 반복, pass 없음 | sequence만 오르고 만기·세대·재시도 보류의 두 배 진행은 그대로 | 0 | 0 | 그대로 | 시제품 |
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
| A15 | 갱신 보류 중인 scan만 있고 wake 행이 남음 | ACK, 자원 관측 0 | 0 | 0 | 하루 보류 |
| A01 | 승격·지연 행, 원장 만기가 뒤, 가려진 지난 scan 없음 | ACK, 자원 관측 0 | 0 | 0 | 원장 만기 |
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

A01, A12, A13, A14, A15는 시제품에서 확인했다. A01은 관측 0회와 행 삭제, A13과 A14는 관측 1회·대기 0회·시도 수 0이다.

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
| M07 | 새 gold 없음, 미정산, 철회 재확인 | 409와 사유. 원장·일정·큐 쓰기 0. scan 의무가 있어 inventory를 읽은 `no_new_gold`는 sweep 파일에 갱신 대상을 기록할 수 있음 | 0 | 0 | 그대로 |
| M08 | job 쓰기 뒤, 일정 쓰기 전 중단 | 열린 job이 만기. 힌트는 job이 열린 동안 참 | 1 | 1 | 현재 |
| M09 | 일정 쓰기 뒤, offer 전 중단 또는 큐 포화 | timer가 wake를 냄 | 1 | 1 | 현재 |
| M10 | 승인 뒤 부하 증가 | A04·A06·A07. 사유가 화면과 로그에 남음 | 1 이하 | 0 | 60~300초 |
| M11 | 읽기 전용 모드 | 미리보기·승인 모두 403, 버튼 없음 | 0 | 0 | 그대로 |
| M12 | 승인한 학습이 끝나고 fresh gold가 남음, 같은 digest로 다시 승인 | 409 `preview_changed` | 0 | 0 | +3시간 |
| M13 | 승인한 학습이 상한 초과로 차단, 같은 digest로 다시 승인 | 409 `preview_changed` | 0 | 0 | +3시간 |
| M14 | `WakeRetry`로 300초 미뤄진 행이 있을 때 승인 | `pull_due`로 행 만기 현재. 시작 시점에 다시 판정 | 1 이하 | 1 이하 | 현재 |
| M15 | 주기 점검이 잠금을 잡은 순간 승인 | 409 `busy`, 쓰기 0 | 0 | 0 | 그대로 |
| M16 | 재장전 대기 job과 새 gold의 scan이 함께 있음 | 막힌 case와 새 gold를 한 배치로 학습·적용. 확인 창에 「이전에 막힌 사례 N건 포함」. 차단 job 행은 실패 수 3 그대로이고, case가 소비되어 재장전되지 않음 | 1 | 1 | S04 |
| M17 | 승인이 `scan` 보류를 지운 뒤, 일정 쓰기 전 중단 | 지난 만기면 바로 pass, 미래 만기면 그대로 | 1 이하 | 1 이하 | 원래 만기 |
| M18 | 3회 실패로 차단된 job만 있음, 현재 digest로 승인 요청 | 409 `blocked`와 차단 사유·재개 시각. job 행, 보류 행, 일정 바이트, sweep 파일 바이트, 큐 행 그대로. inventory 읽기 0, 쓰기 연결 0 | 0 | 0 | 원래 재개 시각 |
| M20 | 최종 차단만 있음(시도 상한, `apply_blocked`, `retry_at=0`) | 409 `final_block`과 차단 사유, 쓰기 0 | 0 | 0 | 그대로 |
| M22 | 차단 배치 {fresh 1, replay 1}에서 replay만 사라짐, 새 gold 없음. scan 의무가 있음 | 자동 pass와 승인 모두 고르는 배치 없음. pass는 `no_new_gold`, 승인은 409 `no_new_gold`와 차단 사유 | 자동 1, 승인 0 | 0 | 원래 재개 시각 |
| M23 | M22 그대로 재장전 시각이 지남 | timer의 pass가 재장전. 옛 job `superseded`, 같은 fresh case를 새 배치로 학습 | 1 | 1 | S04 |
| M24 | 차단 job, 변화 없음, 재장전 시각이 지남 | 같은 배치를 정상 재시도해 적용. 하루가 되기 전 trainer 0 | 1 | 1 | S04 |
| M25 | 서로 다른 job에서 차단된 case A와 B만 남음 | {A, B}를 새 배치로 묶지 않음. 각 job은 자기 재장전 시각에 재시도 | 0 | 0 | 이른 재개 시각 |
| M21 | 자원 보류 뒤 handoff·보정 쓰기 | `deferReason` 유지. 다음 정산에서만 삭제 | 0 | 0 | 60~300초 |
| M19 | 미리보기는 `ready`였고 그 뒤 job이 차단됨, 옛 digest로 승인 요청 | 409 `blocked`, M18과 같이 쓰기 0 | 0 | 0 | 원래 재개 시각 |

M12·M13은 시제품에서 digest에 최근 job 행을 넣었을 때 trainer 합계 1, 빼면 M12에서 2였다. `lastTrainedAtEpoch`만 넣으면 M13에서 2였다. M04의 큐 행 1개, M14의 만기, M16의 학습 결과도 시제품에서 확인했다. M22의 자동 경로, M23, M24와 M25의 선택 함수 결과도 시제품에서 확인했다. M22는 고치기 전 trainer 1, 고친 뒤 0이다. M18은 원장 읽기 부분만 확인했다: 연결은 읽기 전용 1개, inventory 읽기 0, 원장·일정·sweep 파일 바이트 그대로다. M15는 점검이 잠금을 잡는 동안 trainer 잠금이 비어 있음을 확인했다.

### v1.1.18이 남긴 행

| ID | 남은 상태 | 결과 | D | T | 다음 만기 |
|---|---|---|---:|---:|---|
| U01 | 옛 형식의 보류 행 | 상태가 달라 무효. 막힌 의무는 한 번 다시 시도 | 1 | 1 이하 | 다시 막히면 60초 |
| U02 | 열린 job과 지난 scan 만기 | job의 재시도 시각에 pass 1회가 job과 scan을 함께 처리 | 1 | 1 이하 | 정산 결과 |
| U03 | 이전 버전의 sweep 파일 | 버전이 달라 다시 열거. 새 버전으로 정산한 pass가 없어 만기 한 번 현재 | 1 | 1 이하 | 정산 결과 |
| U04 | 미정산 갱신의 3시간 만기 | S01로 수렴 | 1 | 0 | 하루 보류 |
| U05 | 만기가 뒤인 overflow·delayed 행 | A01 | 0 | 0 | 원장 만기 |

U01, U03, U04는 업그레이드 pass 1회로 함께 정산된다. 하위 호환 변환은 두지 않는다.

## CGC 영향

CodeGraphContext를 이 worktree 경로로 조회하고 `rg`로 보완했다. 그래프는 `_write_schedule`·`_read_schedule`처럼 별칭으로 부르는 호출과 함수 안 import의 호출 일부를 잡지 않는다. 그런 호출부는 `rg` 결과다. 이번에 그래프가 빠뜨린 예: `settle_pass`를 부르는 원장·cursor 시험, `_unpublished_version`의 `global_selector_read`·sweep 호출, `offer_update` 밖의 `queue.offer` 메서드 호출. 문서 커밋이라 기호는 바뀌지 않는다.

| 바꾸는 기호 | 제품 호출부 | 시험 호출부 |
|---|---|---|
| `wake._owed_db`, `_state`, `_held`, `_hold`, `owed`, `next_due`, `settle_pass` | `_finish_schedule`, `_read_inventory`, `run_cycle`, `schedule_if_needed`, `_reconcile_locked`, `released_delay_not_due` | `global_admission_fixture.py`(`ledger_due`), `test_global_admission_resync_1117.py`(R07·R08), `test_global_admission_ledger_1117.py`, `test_global_selector_cursor_1118.py`, `test_global_selector.py` |
| `_finish_schedule`, `_empty_inventory`, `_execute_cycle_locked` | `_settle_terminal`, `_after_activation`, `_execute_cycle_locked`, `_empty_inventory`, `run_cycle` | `test_renewal_scan_settlement_1118.py`, `test_global_admission_handoff_1117.py`, `test_global_selector.py` |
| `select_unblocked`(`_blocked_batches`는 그대로) | `_execute_cycle_locked`, `schedule_if_needed`, `remaining_fresh`, 새 미리보기·승인. `held`는 `older_complete_batch` → `_classify_job`이 읽는다 | 직접 부르는 시험 없음. `test_global_admission_blocked_1117.py` 등이 pass로 거친다 |
| `_renewal_status` | `_inventory_error_reason` → `_inspect_namespace` → inventory, `_inspect_open_contributor`, `verify_contributors` | `test_selector_historical_world_1118.py` |
| `_unpublished_version` | `_renewal_status`, sweep `_request`, `_pending_request` | history 시험 |
| `schedule_if_needed`, `handoff_from_project`(새 모듈로 이동) | `handoff_from_project`, `shared_run.py` | 속성을 부르거나 patch하는 시험의 경로를 바꾼다: `test_global_admission_blocked_1117.py`, `test_global_admission_recovery_1117.py`, `test_global_selector_cursor_1118.py`, `test_global_admission_handoff_1117.py`, `test_global_admission_ledger_1117.py`, `test_global_admission_resync_1117.py`, `test_global_selector_schedule_1118.py`, `test_global_selector.py` |
| `default_enrollment.authorized`(본문 분리, 결과는 같음), 새 `bound` | `authorized`: `_renewal_status`와 `_request`는 `bound`로 바꿈. 그대로 두는 곳은 `_reapproval_reason`, `learning_profile.proposal`, `project_scope._envelope`·`proposal`, `default_local_only`, `default_teacher`, `prepare`, `default_renewal._chain`, `default_teacher_enable._complete`·`_resume`, `project_learning_setup._namespace` | `test_default_learning.py`, `test_recovery_115.py` |
| 새 `wake.progress`, `scan_outdated` | `run_cycle`, sweep `reconcile` | 새 시험 |
| `wake.release_scan`, 새 `hidden_scan_due`·`note_waiting`·`waiting_since` | `_finish_schedule`, `handoff_from_project`, `ledger_not_due`, `run_cycle`, 상태 화면 | 새 시험 |
| `resume_rollback`, `_rollback_needed`(바꾸지 않음, S20·S22 확인용) | `reconcile_apply_rollback`, `abandon_pending`, `resume_committed`, `_reconcile_prior_journal`, `_load_apply_record` | `globalrecovery` 시험 |
| `WakeQueue.offer`의 `pull_due`(바꾸지 않음, 호출만 추가) | `runtime_work.request`, `offer_update`는 `_upsert` | `test_runtime_wake_queue.py` |
| `write_schedule`, `read_schedule` | `global_selector.py`의 7곳, `_reconcile_locked`, `_revocation_hold`, `_close_obsolete`, sweep의 `_request`·`reconcile`, `_schedule_summary` | `globalwake`·`globalrecovery`·`history`·`scenario`의 전역 시험, host `test_start_owner_recovery_1117.py`, resident `test_tick_selector_recovery_1117.py` |
| sweep `reconcile`, `_request`, `remember_target` | `reconcile_wake`, `_renewal_status` | `test_selector_historical_world_1118.py` |
| `_request_owned` | `selector_maintenance.request`와 wake 재확인 경로 | `test_selector_historical_world_1118.py`, selector maintenance 시험 |
| `reconcile_wake` | `learning.api.run_automatic_learning` → `app/entry_commands.py` | `global_admission_fixture.py`, resync 시험 |
| `run_wake`, `released_delay_not_due` | `run_automatic_learning` → `app/wiring.py:global_selector` | fixture의 `dispatch`, resync R11·R12, `test_global_admission_ledger_1117.py:277`, `test_global_admission_recovery_1117.py:192`, `test_global_selector.py:827,854`(이 4곳은 `rg`로 찾았다. 그래프는 `run_wake` 호출부를 0건으로 준다) |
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
| `global_wake_holds` | `_hold`, `_held` | `_owed_db`, `_hold`. 새 `waiting` 행은 writer `note_waiting`, reader `waiting_since`이고 새 `scanned` 행은 writer `settle_pass`, reader `scan_outdated`다. 두 행 모두 만기 계산은 읽지 않는다. `_hold`의 정리 삭제에서 두 행과 열린 저널의 `job:` 행을 뺀다. 저널은 job 행이 `superseded`여도 의무가 남는다(S38) |
| `global-apply.json`과 보관본 | `apply_candidate`, `resume_committed`, `resume_rollback`, `abandon_pending` | 만기 계산, 회전, 상태 화면 |
| `namespace-sweep.json` | sweep `reconcile`, `remember_target` | `sweep_state`, `recovery_pending`, 새 reader `wake.evidence` |
| `runtime-wakes.sqlite3`의 `wakes`·`wake_overflow` | `WakeQueue.offer`, `_promote_overflow`, `drain`, `_settle_row`, `wake_cancel` | timer, `drain`, 상태 화면 |

`global_wake_holds`의 writer에 `scan` 보류를 지우는 `release_scan`(정산, 읽기 실패 handoff, 승인)이 더해진다. 즉시 학습은 `global_jobs`, `global_wake_holds`, `global-schedule.json`의 writer를 하나 늘린다. 모두 Selector 잠금 아래에서 쓴다.

## first-index와의 관계

`drain`은 첫 색인이 끝나지 않은 설치의 `laya-sync` 행을 다른 행보다 먼저 고른다(`runtime_wake_policy.first_rows`·`next_row`). 줄지 않은 회차나 실패가 연속 3회면 일반 순서로 돌아간다. 전역 행과의 관계는 다음과 같다.

- 전역 행은 `laya-sync`·`laya-compile`보다 뒤에 도는 등급이라 첫 색인이 진행되는 동안 기다린다. 기다리는 행은 `pending`으로 남고, tick의 `reconcile_wake`는 `if_missing`으로 등록하므로 행과 pass가 늘지 않는다.
- 전역 행의 정산은 `initial=False`로 지나므로 진행 기록과 시도 수 초기화는 적용되지 않는다. `needs_compute_admission`, `_promote_overflow`, `offer`의 동작은 같다.
- 커밋 2의 `drain` 변경은 `next_row(due, first_rows(...))`가 고른 행에 적용한다. `admit`은 `drain`의 hook 인자(`on_drop`·`on_stall`·`initial_build`)와 별개로 행에 붙인다.

## 바꾸는 파일

| 파일 | 내용 |
|---|---|
| `global_selector_wake.py` | 증거, `renewal:` 보류, 대기 시작 행, 값 검증, 읽기 전용 점검 |
| `global_selector.py`(상한 800줄) | 증거와 sequence 전달, 미정산만 남은 scan, `phase: sweep` 이벤트, `run_wake` |
| `global_selector_handoff.py`(새 파일) | 옮긴 `schedule_if_needed`·`handoff_from_project`, handoff 한 번 쓰기 |
| `memvane/learning/default_enrollment.py` | `authorized`에서 `bound` 분리 |
| `global_selector_apply.py`(700줄) | `expect_seq`, 손상 일정 교체, `deferReason` |
| `global_selector_recovery.py`(620줄) | 차단 제외를 fresh key로, 점검, `_empty_inventory`, family 확인, 철회된 차단 job 닫기 |
| `global_selector_sweep.py`, `global_selector_read.py` | `renewal_state` 공유, 지금 digest가 `scanned` 행과 다를 때 만기 쓰기, `owed` 표시 |
| `memvane/learning/selector_maintenance.py` | 버전 순서 판정 `_version_behind` |
| `memvane/runtime/runtime_work.py`, `runtime_wake_policy.py` | `admit` 전달, 거절 행의 만기 |
| `global_selector_manual.py`(새 파일), `shared.py` | 미리보기·승인 |
| `memvane/runtime/resource_coordination.py` | 회복 대기를 읽기만 하는 판정 메서드 |
| `memvane/ui/action_handlers.py`, `ui/src/` | 처리기 합침, 버튼·확인 창·만기 |
| `learning`·`runtime`·`ui` README, `docs/runtime-resource-coordination.md` | 현재 동작 설명 |

`learning/api.py`는 바꾸지 않는다. `learning`은 도메인 합계 상한에서 제외되고, `runtime`은 first-index 기준 4,709줄이다.

## 커밋

1. **일정 경계.** 설계 1의 1~5항, 2, 3, 4의 미정산 제외와 읽기 실패 처리. S01~S48, H07~H11, H13~H16, C01, C10, U01~U04. fresh key 차단 제외와 M22(자동 경로)·M23~M25도 여기에 넣는다. 자동 경로의 선택을 바꾸고, 즉시 학습은 고쳐진 함수를 부르기만 하면 되기 때문이다. I24 회귀와 J20 계측.
2. **admission.** 설계 1의 나머지, 4의 나머지, 5, 6의 family. H01~H06, H12, C02~C09, C11, A01~A15, U05. P3-1의 서버 값과 P3-4 단정. first-index 병합 뒤 진행한다.
3. **즉시 학습.** 설계 7, 만기 화면, UI 줄 수 정리. M01~M21과 M22의 승인 경로. ui-copy, wiki-lint, ledger-edges 병합 뒤 진행한다.

## 시험

- 커밋 1의 시험은 `globalsettle/test_global_selector_settle_1119.py`(불변식, S·H·C·U, M22~M25)와 `globalsettle/test_selector_renewal_ticks_1119.py`의 `RenewalTicks`(S02·S03·S07~S14·S28·S30·S33, I24)다. runner마다 기록 소요의 두 배가 1,800초의 70% 안에 들도록 두 모듈은 별도 runner `run-settle`에 둔다. `tests/structure/affected-tests.test.mjs`에서 `memvane/ui/lifecycle.py` 변경이 고르는 `learning` 모듈 수는 16에서 17이 된다. 디스패처에 닿는 `RenewalTicks`가 독립 모듈이기 때문이다. 커밋 2·3의 시험은 `globalrecovery`(A10·A11), `runtime`(A01·A04·A05·A09), `ui`(M)에 둔다. 단정은 job 상태, 큐 행, pass 수, trainer 수, 일정 바이트로 한다.
- S02, S03, S28, S29는 tick을 반복한 뒤 pass 수와 일정 파일 바이트를 본다. S03은 journal의 `writer_floor`를 올려 실제 `verify_selected_route_for_write`가 거절하게 하고 증명 예외를 주입하지 않는다. S28은 fixture provider의 identity를 바꾼다.
- **불변식 시험.** pass의 끝 14가지와 남은 의무 8가지(scan, job, 둘 다, scan과 재시도 대기 job, scan과 `trained` job, scan과 열린 저널, 재장전 대기, scan과 철회 재확인), 갱신 목록 포함 여부, 미정산 여부를 곱한 448칸에서 외부 변화 없이 40 tick을 돌려 pass 수가 4 이하인지 단정한다. 다른 일을 진전시킨 pass는 scan과 job의 보류가 한 tick 어긋나 의무마다 4회까지다. 정산 실패와 잡지 않는 `ValueError`·`KeyError`는 60초 재시도 상한 10회 이하이고 보류 행이 남지 않는다. 실제 상태도 같은 방식으로 단정한다. 종료 상태 목록은 `_execute_cycle_locked`의 반환 상태와 잡는 예외에서 만들고, 새 종료 상태를 더하면 시험에 넣는다. S35의 세 사유를 반드시 포함한다.
- `waiting`·`scanned` 행을 넣고 뺀 원장의 `owed`, `next_due`, `hidden_scan_due` 결과가 같은지 단정한다.
- `note_waiting`이 예외를 내도 pass 결과와 보류가 같은지 단정한다.
- S30은 A의 job 행 전체를 전후로 비교하고, H15는 pass의 inventory와 정산 사이에 handoff를 넣는다. S33은 `phase: sweep` 이벤트 수와 시작 시각을 센다.
- S15~S19는 갱신 기록 7종과 갱신 intent 유무를 곱해 pass와 sweep의 판정을 함께 단정한다. pass가 미정산이면 sweep은 항상 유지다.
- S07~S12는 `_assert_unsettled_renewal`에 timer tick을 더해 일정으로 pass가 열리는지 본다.
- M18·M19는 실제 trainer 실패 3회로 만든 차단 행에 승인을 직접 요청한다. 요청 전후의 `global_jobs`·`global_wake_holds` 행, 일정 파일과 sweep 파일의 바이트, 큐 행이 같고 offer·trainer·inventory 호출과 쓰기 연결이 0인지 단정한다. UI 시험은 버튼이 없고 차단 사유와 재개 시각이 보이는지 본다.
- M22~M25는 실제 trainer 실패 3회로 차단 행을 만들고 replay case를 뺀 inventory로 자동 pass와 승인을 각각 연다. M16은 새 배치의 case와 `blockedCases`를 단정하고, UI 시험은 「이전에 막힌 사례 N건 포함」 문구를 본다.
- 중단 칸은 쓰기마다 예외를 주입하고 다시 연 상태에서 다음 pass까지 확인한다.
- I24는 `_run_historical_world`에 혼합 `trained`와 혼합 저널 경계를 더해 S13·S14를 단정한다.
- J20은 단정 메시지에 결과 상태와 사유, trainer 이벤트, marker 유무, 첫 `ps` 표본과 관측 시각을 담는다. 제품 코드는 바꾸지 않는다.
- R02·R06·R13·R16에 job 행, 큐 행, 호출 수, 실패 수 단정을 더한다.
- 기존 시험의 기대값을 바꾸는 것은 아래 6개다. 마지막 2개는 커밋 1, 앞의 4개는 커밋 2에서 바꾼다. 커밋 1은 그 밖에 옮긴 함수의 호출 경로와 `_defer_before_start`의 인자만 고친다. 시제품에서 `run-project`와 `runtime`·`ui` runner도 통과했다.
  - `test_global_timer_reconciles_without_bypassing_dispatch_preflight`: 자원을 확인하기 전에 행을 handler에 넘긴다(A04). `run_cycle` 0, 모델 로드 0, attempts 0 단정은 유지한다.
  - `test_activation_then_consumption_and_ack_are_idempotent`의 v1.1.17 경우: 지난 scan 만기를 주어 pass가 열리게 한다. pass 뒤 ACK 전에 멈추는 단정은 유지한다. 기대를 「pass를 열지 않는다」로 바꾸지 않는다.
  - `test_r04_overflow_new_gold_runs_at_promotion`: 기대는 유지하고 fixture가 전역 행만 `run_wake`로 보낸다. 지금은 자리를 채우는 `laya-sync` 행이 먼저 `run_wake`로 실행된다.
  - `test_rereview_final_lock_defer_resume_and_real_restore_rejection`: `run_wake({})`에 `admit`을 준다(A12).
  - `test_inventory_busy_commit_then_duplicate_handoff`, `test_scan_hold_advances_once_per_inventory_deferral`: 읽지 못한 handoff마다 `scheduleSeq`가 **정확히 1** 늘고, 나머지 일정 필드와 큐 행이 그대로인지 단정한다(H16). 보류의 두 배 진행과 학습 1회 단정은 유지한다.
    보류 행을 읽는 단정은 `obligation='scan'`으로 좁힌다.
- fixture의 `dispatch`는 `run_wake`의 만기 확인에도 fixture 시계를 준다. 지금은 실제 시계로 읽어 모든 만기가 지난 것으로 보이고 A01이 검사되지 않는다.

## 측정

- 업그레이드 뒤 첫 24시간의 전역 pass 수와 `reason`별 수. 갱신이 멈춘 설치에서 빈 pass 하루 1 이하(정산 확인 pass, 읽기 장애 재시도, S38 경합은 따로 센다). `phase: sweep` 이벤트 수와 사유.
- 만기 전 점검 1회의 쓰기 연결 0, 읽은 job 수와 소비 행 수.
- 자원 부족 60분 동안 worker 기동 수와 inventory 읽기 수.
- 미리보기 소요 시간. `admission_view`가 adapter와 모델 식별자를 확인하고 runtime 탐침을 띄울 수 있어 UI의 60초 한도와 비교한다.
- 원격 개발 검증 호스트에서 미리보기 메모리와 OS 관측의 차이, 승인부터 trainer 시작까지의 시간.

## 결정

사용자가 승인한 것은 다음과 같다.

- 정산되지 않는 갱신에서 빈 pass는 하루 최대 1회다. 값은 상수 `RENEWAL_HOLD_SECONDS`에만 둔다(2026-12-24).
- 다른 배치의 확정된 전환은 그 저널의 기여자를 확인하는 pass만 마무리한다(S39, 2026-12-24).
- 3회 실패로 차단된 학습은 즉시 학습으로도 실행하지 않는다. 버튼 대신 차단 사유와 재개 시각을 보인다(2026-12-23).

오케스트레이터가 정한 것은 다음과 같다.

- 새 gold가 있으면 이전에 막힌 case도 새 배치에 함께 넣고 확인 창에 건수를 보인다.
- 필요한 메모리는 측정 peak(없으면 `maxRssMib`)로 보이고 시작 기준을 함께 보인다.
- 재시도를 기다리는 학습은 당긴다.
- 갱신 대기 중에는 「갱신 대기」를 보인다.
- 필드는 `deferReason`만 더한다. 대기 시작 시각은 기존 `global_wake_holds` 표의 `waiting` 행에 둔다. 만기 계산과 다른 보류 reader는 이 행을 읽지 않는다. `scanned` 행도 같은 조건으로 둔다.

구현 판단은 다음과 같다. 사용자에게 알렸고 승인받은 결정은 아니다.

- 보류 중 갱신이 정산되면 그 프로젝트의 gold를 확인하는 pass를 바로 연다. I/O·잠금으로 inventory를 읽지 못한 pass는 60초부터 두 배로 재시도한다. 두 경우는 하루 한 번에 세지 않는다.

## 확인하지 못한 것

- 커밋 2와 3은 구현하지 않았다. 시제품은 설계 1의 1~5항, 2(모듈 이동 제외), 3, 4의 미정산 처리와 sequence, 5의 `admit` 순서만 구현했다. 값 검증(C02~C07, C09, C11), `expect_seq`(H01, H03), family 확인(A10, A11), 화면은 기대값이다. 즉시 학습은 digest와 승인 쓰기만 흉내 냈고, 차단 상태의 승인 거절(M18의 응답, M19)과 M20, M21, M22의 승인 경로, `blockedCases`는 기대값이다.
- S26의 하루 상한은 대상 유지까지만 단정한다.
- S38의 경합(inventory에서는 A가 읽히고, 같은 pass의 저널 확인 때만 갱신 대기)이 매 pass 되풀이되면 갱신 보류가 아니라 저널과 scan의 두 배 보류가 걸린다. 4일 동안 15분마다 점검하는 픽스처에서 학습 없는 pass는 첫날 17회, 이후 하루 2회다(그 4일의 trainer 0). 두 보류의 끝이 점검 한 번만큼 어긋나 하루 2회로 남는다. 코드로 보면 한 번은 일어날 수 있고, 매 pass 되풀이되는 경로는 찾지 못했다. 갱신은 별도 프로세스라 pass와 겹치는 것을 잠금이 막지 않는다. 되풀이되려면 갱신이 intent를 쓴 뒤 재증명에서 실패해 되돌리는 구간이 매번 inventory와 저널 확인 사이에 들어야 하고, 되돌린 옛 승인이 다음 inventory에서 다시 읽혀야 한다. 업그레이드 뒤의 옛 승인은 intent가 없어도 inventory에서 미정산으로 읽혀 하루 보류를 탄다.
- `_version_behind` 분기는 실행하지 않았다. S03은 `writer_floor` 거절로 확인했다. 제품에서 `writer_floor`는 새 설치에 `1.0.0`으로 쓰이고(`install_journal.py:514`) 이를 올리는 writer는 이 저장소에 없어, 시험은 journal 행의 값을 바꾼다. S07~S12의 미정산 갱신은 상위 버전이 남긴 intent를 실제 writer로 만든 상태다.
- 가 안의 줄 수는 추정이다. 구현하지 않았다.
- J20의 부하성 실패와 그 원인.
- 혼합 저널(S14) 뒤 화면의 `currentJob`은 B의 `trained` 행을 계속 가리킨다. 커밋 3의 화면에서 다룬다.
- `waiting` 행은 `_finish_schedule`에서만 지운다. 다음 대기의 `waitingSinceEpoch`가 이전 값일 수 있다. 진단 값이고 재현하지 않았다. 이 값을 화면에 쓰는 커밋에서 다룬다.
- 실제 모델의 적용 단계가 쓰는 메모리. 공유 판정을 유지하는 근거는 코드 확인이다.
- P2-6의 후속 기동은 기동 함수 호출 1회로 확인했고 실제 프로세스를 띄우지 않았다.
- 첫 색인이 전역 행을 미루는 실제 시간은 재지 않았다.
- UI 줄 수는 각 브랜치 증감을 더한 값이다. 실제 병합 결과는 충돌 해소에 따라 달라질 수 있다.
