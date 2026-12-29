# 잠금 보유자 기록과 장기 점유 이벤트

`runtime-worker.lock`과 `compute.lock`을 누가 쥐었는지 기록하고, 경합이 10분 이어지면 이벤트를 보유당 한 번 남긴다. 기록만 한다. 보유자 종료, 시간 제한, 자동 복구와 잠금 순서는 다루지 않는다.

## 설계

- 보유자 기록은 잠금 파일 안에 있다. 보유자가 이미 연 descriptor에 256바이트를 `pwrite` 한 번으로 쓰고, 닫기 전에 해제 표시로 덮는다. 새 파일과 fsync가 없어 recall의 Selector 추론 경로에서도 쓴다.
- 기존 기록으로는 보유자를 알 수 없다. `_COMPUTE_OWNER`는 프로세스 안의 ContextVar다. `inference-<n>.json`은 추론 slot의 namespace와 기한이고, `runtime_lease.py`는 잠금 원시 함수, `runtime_monitor.py`는 자기 lease만 가진다.
- 첫 경합 관측 시각은 runtime root의 `<잠금>.busy.json`(0600, `atomic_json`)에 있다. 값은 `key`(보유자 pid와 획득 시각 또는 해제 시각), `first`, `last`이고 시계는 부팅 뒤 깨어 있던 초(`lock_holder.uptime`, macOS `CLOCK_UPTIME_RAW`, Linux `CLOCK_MONOTONIC`)다. macOS 시스템 Python 3.9의 `time.monotonic`은 자기 프로세스 시작부터 세므로 프로세스 사이에 쓸 수 없다.
- 획득이나 해제가 60초 안에 있었으면 관측을 쓰지 않는다. 이어지는 관측도 60초에 한 번만 쓴다. 첫 관측이 보유 시작보다 늦을 수 있어 이벤트는 경합 10분 뒤의 첫 갱신에서 나온다.
- 이벤트는 `lock.stall` 한 줄이다. 두 잠금은 계정 단위라 프로젝트 설치 로그 대신 계정 runtime 로그(`<runtime root>/events.jsonl`, `resident.selector`와 같은 파일)에 쓴다. `<잠금>.busy.reported`의 배타 생성에 성공한 프로세스만 쓴다.
- pid 재사용은 보고 직전에 `ps`의 프로세스 나이로 가린다. 기록보다 늦게 시작한 프로세스는 보유자가 아니다.

## 상태표

관측은 「10분 넘게 이어진 경합」이 기본이다. 시험은 `memvane/runtime/tests/integration/test_lock_holder.py`에 있다.

| 보유자 상태 | 경합 관측 | 이벤트 | 시험 |
|---|---|---|---|
| 기록 있음, 살아 있음 | 획득 60초 안 | 0, 파일 0 | `test_a_young_hold_leaves_no_trace` |
| 기록 있음, 살아 있음 | 10분 미만 | 0 | `test_nothing_is_reported_before_the_limit` |
| 기록 있음, 살아 있음 | 10분, 그 뒤 계속 | 1, `recorded` | `test_a_recorded_live_holder_is_reported_once` |
| 보유자가 바뀜 | 바뀌기 전후를 합쳐 10분 | 0, 새로 셈 | `test_a_new_holder_starts_the_count_over_and_gets_its_own_event` |
| 보고한 보유 뒤의 다음 보유 | 10분 | 보유마다 1 | 같은 시험 |
| 기록한 프로세스 종료, 잠금은 상속한 자식이 보유 | 10분 | 1, `unknown` + `last*`, `alive: false` | `test_a_dead_recorded_holder_is_unknown_and_only_the_last_one_seen` |
| 기록의 pid가 재사용됨 | 10분 | 1, `unknown`, `alive: false` | `test_a_reused_pid_is_not_the_holder` |
| 프로세스 나이를 확인할 수 없음 | 10분 | 1, `unknown`, `alive` 없음 | `test_an_unproved_process_is_unknown_without_a_verdict` |
| 기록을 쓰지 않는 v1.1.19 | 10분 | 1, `unknown` | `test_a_holder_of_an_older_version_is_unknown` |
| 기록한 보유가 끝난 뒤의 v1.1.19 | 10분 | 1, `unknown`, 앞 기록 없음 | `test_an_older_holder_after_a_recorded_one_does_not_inherit_its_record` |
| `unknown` | 관측 사이 10분 초과 공백 | 0, 새로 셈 | `test_an_unobserved_gap_ends_the_count_unless_the_live_holder_proves_one_hold` |
| 기록 있음, 살아 있음 | 관측 사이 10분 초과 공백 | 1 | 같은 시험 |
| 찢기거나 형식이 다른 기록 | 10분 | 1, `unknown` | `test_a_torn_or_foreign_record_is_an_unknown_holder` |
| 재부팅 앞의 기록과 관측 | 재부팅 뒤 경합 | 0, 새로 셈 | `test_a_reboot_starts_the_count_over` |
| 벽시계가 하루 앞뒤로 이동 | 1분 | 0 | `test_a_wall_clock_jump_neither_makes_nor_hides_a_stall` |
| 이벤트 쓰기 실패 | 다음 갱신 | 성공할 때 1 | `test_an_event_that_could_not_be_written_is_tried_again` |
| 두 경합자가 동시에 10분 도달 | 동시 | 1 | `test_two_contenders_at_the_limit_write_one_event` |
| 기록·관측 자체가 실패 | 무관 | 0, 획득·거절 그대로 | `test_a_failing_record_or_observation_changes_no_decision` |

남는 한계:

- v1.1.19 보유자가 여럿 바뀌어도 관측마다 잠겨 있고 그 사이 새 버전의 획득이 없으면 한 보유로 본다. 새 버전이 한 번이라도 잠금을 얻으면 구분된다.
- `busy.reported`를 만들고 이벤트를 쓰기 전에 프로세스가 죽으면 그 보유의 이벤트는 없다.
- 경합자가 없으면 이벤트가 없다. worker lease는 기한이 된 wake가 있을 때만 경합한다.
- 재부팅 뒤 시계 값이 앞 부팅의 마지막 관측보다 0~10분 크고 양쪽 보유자가 모두 `unknown`이면 한 보유로 셀 수 있다.
- 시계가 잠자기 시간을 빼므로 `heldSeconds`는 깨어 있던 시간이다.

## CGC 영향

`find_callers`·`find_importers`(이 worktree 색인)와 `git grep`으로 확인했다. 공개 시그니처는 그대로다. `_gate`에 기본값이 있는 `kind`만 더한다.

| 바꾼 심볼 | 제품 호출부 | 확인 |
|---|---|---|
| `Coordinator._gate` | `resource_coordination.py`의 `check_owned_preparation`·`_admit`·`check`·`inference`·`inference_compute`·`preparation_step`·`training`·`step`·`activity`·`quiesce_provider`, `runtime_admission.py`의 `_StartupReservation.begin`·`finish`, `runtime_cpu.py`의 `lease` | compute 외의 gate는 기록하지 않는다. 거절 코드와 `report.gate`는 같다 |
| `inference_compute` | `inference_score.infer`, `global_selector_apply.handle_apply_command` | 기한이 있으면 `inference`, 없으면 `apply` |
| `step`·`preparation_step`·`activity` | `local_cycle.LocalTrainer.call`, `TrainingGuard.step`(`adapter.py`·`training_cursor.py`·`pairing.py`), `runtime_admission.py`의 `_Preparation`·`startup`·`provider`·`optional_warm` | `with_fd`로 fd를 물려받은 자식이 부모보다 오래 살면 `unknown`이다 |
| `drain` | `_drain_and_rewake` ← `main worker`, `_handoff_worker` | lease를 얻은 뒤에만 쓴다. `busy` 답은 기록을 건드리지 않는다 |
| `_wake` | `wake`(훅·모니터), `request`, `_after_timer`, `runtime_wake_timer.timer` | `busy` 답 앞에 관측만 더한다 |
| `logs.py` `_slo` | `_show` | 마지막에 `locks` 줄을 더한다 |

영속 데이터:

| 데이터 | writer | reader |
|---|---|---|
| `runtime-worker.lock`·`compute.lock`의 내용 | `lock_holder.take`·`label`·`close` | `lock_holder.observe`. v1.1.19와 다른 코드는 inode만 대조하고 내용을 읽지 않는다 |
| `<잠금>.busy.json`, `<잠금>.busy.reported` | `lock_holder.observe` | `lock_holder.observe` |
| `<runtime root>/events.jsonl`의 `lock.stall` | `lock_holder`(→ `diagnostics.api.emit`) | `logs.py`의 `_account_locks` → `slo.lock_line`. `selector` 보기는 `resident.selector` 행만 읽는다 |

## 비용

macOS에서 `inference_compute` 획득·해제 한 쌍을 5,000회씩 두 번 쟀다(다른 검사가 함께 도는 호스트). p50은 Python 3.13에서 48~53µs가 75~82µs로, 시스템 Python 3.9에서 79~80µs가 84~102µs로 늘었다. 회당 약 5~30µs다. 프로세스의 첫 획득은 버전 읽기로 0.6~1.6ms가 더 든다. 관측을 쓰는 거절은 p50 0.4~0.6ms이고 잠금마다 60초에 한 번 정도다. 보고 때의 `ps`는 약 10ms(한도 1초)이며 보통 보유당 한 번이다. 이벤트 쓰기가 실패하는 동안에는 60초마다 되풀이된다.
