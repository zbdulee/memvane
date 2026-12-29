# 잠금 보유자 기록과 장기 점유 이벤트

`runtime-worker.lock`과 `compute.lock`의 보유자가 자기를 기록하고, 10분 넘은 기록을 만난 경합자가 이벤트를 남긴다. 기록만 한다. 보유자 종료, 시간 제한, 자동 복구와 잠금 순서는 다루지 않는다.

## 설계

- 보유자 기록은 잠금 파일 앞 256바이트다. 이미 연 descriptor에 `pwrite` 한 번으로 pid, kind, 벽시계 시작 시각, `up`을 쓰고 닫기 전에 해제 표시로 덮는다. 새 파일, fsync, 다른 파일 읽기가 없다.
- `up`은 부팅 뒤 깨어 있던 초(`lock_holder.uptime`, macOS `CLOCK_UPTIME_RAW`, Linux `CLOCK_MONOTONIC`)다. macOS 시스템 Python 3.9의 `time.monotonic`은 자기 프로세스 시작부터 세므로 프로세스 사이에 쓸 수 없다.
- 거절된 경합자는 `pread` 한 번으로 기록과 표시를 함께 읽는다. 기록이 없거나, 해제 표시거나, `up`이 미래거나, `STALL_SECONDS`(600초)보다 젊거나, 이미 표시된 기록이면 끝난다.
- 그 밖에는 이벤트를 쓰기 직전에 다시 읽어 바뀌었으면 버리고, `lock.stall`을 쓴 뒤 다음 64바이트에 `pid:up`을 표시한다. 이벤트 쓰기가 실패하면 표시하지 않아 다음 거절이 다시 시도한다.
- 이벤트는 적힌 것을 옮길 뿐 보유자를 증명하지 않는다. 필드는 `lock`, `recordedPid`, `recordedKind`, `recordedSince`, `recordedUptime`(기록의 `up`), `heldSeconds`, `pidAlive`(`kill 0`)다. 잠금이 계정 단위라 계정 runtime 로그(`<runtime root>/events.jsonl`, `resident.selector`와 같은 파일)에 쓴다.
- 읽는 쪽은 (`lock`, `recordedPid`, `recordedSince`, `recordedUptime`)으로 센다. 벽시계가 되돌아가 두 보유의 시작이 같은 초로 적혀도 `up`이 다르므로 따로 센다. `last*`는 로그에서 마지막에 나온 이벤트의 값이다. 시각이 실제 날짜가 아니거나 `heldSeconds`가 600보다 작은 행은 버린다.

## 상태표

경합자가 기록 시작에서 600초 넘게 지난 뒤 거절되는 경우가 기본이다. 시험은 `memvane/runtime/tests/integration/test_lock_holder.py`에 있다.

| 잠금 파일과 보유자 | 이벤트 | 시험 |
|---|---|---|
| 기록 있음, 600초 미만 | 0, `pread` 1회, 쓰기 0 | `test_a_refusal_reads_once_and_writes_nothing_unless_the_record_is_old` |
| 기록 있음, 600초 이상 | 1, 이후 거절은 `pread` 1회 | `test_an_old_record_is_reported_once` |
| 같은 보유가 kind만 바꿈 | 더하지 않음 | `test_a_new_label_keeps_the_hold_and_its_mark` |
| 해제 뒤 다음 보유 | 자기 기록에서 600초 뒤 1 | `test_the_next_hold_counts_from_its_own_record_and_gets_its_own_event` |
| 두 번 읽는 사이 기록이 바뀜 | 0 | `test_a_holder_that_changes_between_the_two_reads_is_not_reported` |
| 기록한 프로세스 종료, 물려받은 descriptor가 보유 | 1, `pidAlive: false` | `test_an_inherited_descriptor_keeps_the_lock_after_the_recorded_process` |
| SIGKILL된 보유자 뒤 새 보유자 | 새 기록 기준으로 셈 | `test_the_record_of_a_killed_holder_is_replaced_by_the_next_one` |
| SIGKILL된 보유자 뒤 기록하지 않는 보유자 | 1, 죽은 프로세스의 기록, `pidAlive: false` | `test_an_unrecorded_holder_after_a_killed_one_repeats_what_was_recorded` |
| 기록 없는 v1.1.19(빈 파일, 해제 표시 뒤) | 0 | `test_a_holder_of_an_older_version_gives_no_event` |
| 재부팅 앞의 기록, `up`이 미래 | 0 | `test_a_record_from_before_a_reboot_lies_in_the_future` |
| 찢기거나 형식이 다른 기록 | 0 | `test_a_torn_or_foreign_record_gives_no_event` |
| 벽시계가 하루 앞뒤로 이동 | 나이에 영향 없음 | `test_a_wall_clock_jump_neither_makes_nor_hides_an_event` |
| 벽시계가 되돌아가 두 보유가 같은 초에 시작 | 2, 두 건으로 셈 | `test_two_holds_that_a_stepped_back_clock_starts_in_the_same_second_differ_in_uptime`, `tests/skills/logs_slo.py` |
| 이벤트 쓰기 실패 | 다음 거절에서 다시 | `test_an_event_that_could_not_be_written_is_tried_again` |
| 두 경합자가 동시에 보고 | 2, 기록 하나로 셈 | `test_two_contenders_at_once_may_repeat_the_same_record`, `tests/skills/logs_slo.py` |
| 획득·닫기 때 시계나 쓰기 실패 | 0, descriptor는 닫힘 | `test_a_failing_clock_leaves_no_record_and_the_descriptor_closed` |
| 관측 자체가 실패 | 0, 거절 코드 그대로 | `test_a_failing_record_or_observation_changes_no_decision` |

남는 한계:

- 기록 없는 보유자(v1.1.19, 쓰기 실패)는 이벤트가 없다. 앞 보유자가 SIGKILL됐으면 그 기록이 남아 옮겨진다. 여러 버전을 섞어 쓰는 경우는 지원하지 않는다.
- `pidAlive: false`인데 잠겨 있으면 물려받은 descriptor이거나 위의 남은 기록이다. pid가 재사용되면 `true`일 수 있다.
- 재부팅 앞의 기록은 새 부팅의 `up`이 그 값을 600초 넘기고 기록 없는 보유자가 쥐었을 때만 옮겨진다.
- 이벤트와 표시 사이에 죽거나 표시 쓰기가 실패하면 같은 기록의 이벤트가 되풀이된다. 읽는 쪽은 한 건으로 센다.
- 부모가 정상으로 닫은 뒤에도 물려받은 descriptor가 잠금을 쥐면 해제 표시가 남아 이벤트가 없다.
- 두 번째 읽기 뒤에 600초 넘게 멈췄다 재개한 경합자는 그 사이 보고된 다음 보유의 표시를 덮을 수 있고, 그 보유가 한 번 더 보고된다.
- 기록 쓰기가 중간에 끊겨 앞 기록의 조각과 유효한 JSON을 이루면 섞인 값이 옮겨진다.
- 경합자가 없으면 이벤트가 없다. `drain`의 `busy` 답은 관측하지 않고 `_wake`가 관측한다.
- 시계가 잠자기 시간을 빼므로 `heldSeconds`는 깨어 있던 시간이다.

## CGC 영향

`find_callers`·`find_importers`(이 worktree 색인)와 `git grep`으로 확인했다. 공개 시그니처는 그대로다. `_gate`에 기본값이 있는 `kind`만 더한다. compute 외의 gate는 `lock_holder`를 거치지 않는다.

| 바꾼 심볼 | 제품 호출부 | 확인 |
|---|---|---|
| `Coordinator._gate` | `resource_coordination.py`의 `check_owned_preparation`·`_admit`·`check`·`inference`·`inference_compute`·`preparation_step`·`training`·`step`·`activity`·`quiesce_provider`, `runtime_admission.py`의 `_StartupReservation.begin`·`finish`, `runtime_cpu.py`의 `lease` | 거절 코드와 `report.gate`는 같다 |
| `inference_compute` | `inference_score.infer`, `global_selector_apply.handle_apply_command` | 기한이 있으면 `inference`, 없으면 `apply` |
| `step`·`preparation_step`·`activity` | `local_cycle.LocalTrainer.call`, `TrainingGuard.step`(`adapter.py`·`training_cursor.py`·`pairing.py`), `runtime_admission.py`의 `_Preparation`·`startup`·`provider`·`optional_warm` | `with_fd`로 fd를 물려받은 자식이 부모보다 오래 살면 `pidAlive: false`다 |
| `drain` | `_drain_and_rewake` ← `main worker`, `_handoff_worker` | lease를 얻은 뒤에만 쓴다. `busy` 답은 기록을 건드리지 않는다 |
| `_wake` | `wake`(훅·모니터), `request`, `_after_timer`, `runtime_wake_timer.timer` | `busy` 답 앞에 관측만 더한다 |
| `logs.py` `_slo` | `_show` | 텍스트 출력 끝에 `locks` 줄을 더한다. `--json` 출력은 그대로다 |

영속 데이터:

| 데이터 | writer | reader |
|---|---|---|
| `runtime-worker.lock`·`compute.lock`의 내용 | 기록은 `lock_holder.take`·`label`·`close`, 표시는 `observe` | `lock_holder.observe`. v1.1.19와 다른 코드는 inode만 대조하고 내용을 읽지 않는다 |
| `<runtime root>/events.jsonl`의 `lock.stall` | `lock_holder`(→ `diagnostics.api.emit`) | `logs.py`의 `_account_locks` → `slo.lock_line`. `selector` 보기는 `resident.selector` 행만 읽는다 |

## 비용

macOS에서 다른 검사가 함께 도는 동안 버전마다 두 번씩 쟀다(획득·해제 5,000쌍, 거절 200회).

| 경로 | Python 3.13 p50 | 시스템 Python 3.9 p50 |
|---|---|---|
| compute 획득·해제 한 쌍 | 69~74µs → 92~111µs | 85~97µs → 126~131µs |
| 기한이 지난 추론의 거절, 젊은 기록 | 68~78µs | 88~104µs |
| 같은 거절, 이벤트를 쓰는 회 | 463~529µs | 555~656µs |
| `control.lock` 안의 `step` 거절, 젊은 기록 | 343~367µs | 387~404µs |
| 같은 거절, 이벤트를 쓰는 회 | 777~844µs | 796~871µs |

보통의 거절은 `pread` 한 번이다. 이벤트는 `control.lock`이나 Selector 기한 뒤에서도 쓰이며 보유당 한 번 약 0.4~0.5ms, 이벤트 로그 모듈을 처음 불러오는 프로세스에서는 약 10~14ms다(200회 가운데 최대 45ms 한 번). 로그 쓰기는 fsync가 없고 로그 잠금은 0.5ms 간격 5회까지만 시도한다. 로그 잠금이 계속 잡혀 쓰기가 실패하면 묵은 기록의 거절마다 약 4ms(최대 7ms)가 든다. 그동안 `compute.lock`은 이미 잡혀 있어 `control.lock`을 기다리는 compute 작업은 어차피 거절된다. 기한이 있는 추론은 `control.lock`을 5ms 간격으로 다시 시도하므로 그만큼 늦어지고, provider 작업은 그 사이에 겹치면 한 번 미뤄진다. 보고를 잠금 밖으로 옮기려면 거절 예외를 받는 세 경로가 따로 관측해야 해서 두지 않는다.
