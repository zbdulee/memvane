# 복구 대기의 시계와 sync 대기 사유

두 가지를 다룬다. 복구 대기(`resource-recovery.json`, `index-recovery.json`)를 프로세스 사이에 같은 시계로 비교하고, `wake.sync` 행에 대기 시간과 사유를 남긴다. 실행 순서, due, backoff, 잠금, DB 스키마는 그대로다.

## 복구 대기의 시계

- macOS 시스템 Python 3.9의 `time.monotonic`은 프로세스마다 0 근처에서 시작한다. 이 값을 저장하면 다음 프로세스는 벽시계와 어긋난 기록으로 보고 대기를 새로 시작하므로, 짧게 도는 프로세스만으로는 대기가 끝나지 않는다. 시스템 Python 3.9에서 6초 간격으로 세 번 승인을 물으면 세 번 모두 `resource_recovery_hysteresis`이고 `rejected_at`이 매번 바뀐다.
- `rejected_at`·`last_observed`는 `lock_holder.uptime` 값이다. `Coordinator`는 프로세스 안에서 일정한 차이(`_UPTIME_OFFSET`)를 더해 저장·비교한다. 관측의 신선도(`observed_at_mono`, 2초)는 한 프로세스 안의 비교라 `time.monotonic`이다.
- 파일 형식(`schema: 2`)은 같다. Linux와 macOS Python 3.13의 `time.monotonic`은 같은 시계라 값의 뜻도 같다.

시험은 `memvane/runtime/tests/integration/test_recovery_clock.py`에 있다. 유료 호출은 어느 칸에도 없다.

| 저장된 기록 | 다음 승인 | 시험 |
|---|---|---|
| 같은 부팅, 3.9 또는 3.13이 쓰고 3.9 또는 3.13이 읽음 | 대기가 이어지고 5초(바쁘면 60초) 뒤 끝남 | `test_a_pause_written_by_one_process_ends_in_another_on_every_python` |
| 1.1.19가 3.13에서 씀(uptime과 같은 값) | 이어짐 | `test_a_1119_state_of_either_python_ends_within_one_window` |
| 1.1.19가 3.9에서 씀(프로세스 나이) | 대기 한 번을 새로 센 뒤 끝남 | 같은 시험 |
| 미래의 값 | 대기 한 번을 새로 센 뒤 끝남 | `test_a_future_anchor_or_another_boot_starts_one_window` |
| 다른 부팅 | 대기 한 번을 새로 센 뒤 끝남 | 같은 시험 |
| 잠자기를 거친 기록(벽시계만 감) | 대기 한 번을 새로 센 뒤 끝남 | 미래 값과 같은 판정(`valid_anchor`의 2초 허용) |
| 깨진 파일, 없는 파일 | 기존 동작 | `test_admission_matrix_1117.py` |

## sync 대기 사유

`drain`이 `laya-sync` 행을 집을 때 `memvane/runtime/wake_wait.py`가 `wait`를 만들고 app이 `wake.sync` 이벤트에 `waitMs`, `waitReason`으로 쓴다.

| 행의 상태 | 시작 | 사유 | 시험(`test_wake_wait.py`) |
|---|---|---|---|
| 새 요청, worker 없음 | due(첫 요청 시각) | `dispatcher_idle` | `test_a_row_nobody_claimed_waited_for_the_dispatcher` |
| 새 요청, 같은 worker 또는 앞 worker가 다른 wake를 실행 | due | `owner_busy` | `test_a_run_of_another_wake_is_owner_busy_in_this_worker_and_the_next` |
| 실행이 요청 전에 끝남 | due | `dispatcher_idle` | `test_a_run_that_ended_before_the_request_is_not_its_wait` |
| 오래 비어 있다가 짧은 실행 뒤에 집힘 | due | `dispatcher_idle` | `test_a_long_idle_gap_before_a_short_run_stays_idle` |
| 미룸, 사유가 자원 승인 거절 | 실패한 시각 | `resource_admission` | `test_a_failed_attempt_names_its_backoff_by_cause` |
| 미룸, 사유가 owner·학습 gate 점유 | 실패한 시각 | `owner_busy` | 같은 시험 |
| 그 밖의 실패·이어받기 | 실패한 시각 | `retry_backoff` | 같은 시험, `test_failures_without_a_detail_use_their_own_time_or_their_backoff` |
| 자식의 오류 글에 사유 코드가 섞임 | 실패한 시각 | `retry_backoff` | `test_a_child_error_text_never_names_the_cause` |
| 지난 행의 실패 기록이 남음, 벽시계가 뒤로 감 | due | 더하지 않음 | `test_an_old_failure_record_or_a_clock_step_back_adds_nothing` |
| 1.1.19가 남긴 잠금 파일, 깨진 내용 | due | `dispatcher_idle` | `test_a_foreign_lock_file_reads_as_no_busy_stretch` |
| 측정 실패 | 없음 | 필드 없음, 실행과 ACK는 그대로 | `test_a_measurement_that_fails_leaves_the_wake_and_its_ack` |

구간이 섞이면 가장 긴 것의 사유를 쓴다.

한계

- backoff 중이나 자기 pass가 도는 중에 온 편집의 시각은 큐에 없다. `waitMs`는 행의 대기이며 편집 하나의 대기가 아니다. hook 행(`sync_requested`)과 함께 본다.
- `pull_due`로 앞당긴 행이 상세 없는 실패 뒤라면 `waitMs`가 실제보다 길 수 있다.
- SIGKILL된 worker의 마지막 실행과 잠금 기록을 쓰지 못한 worker의 실행은 `dispatcher_idle`로 센다.
- 호스트 목록 확인 시간은 `dispatcher_idle`에 들어간다. 시간 초과는 `runtime.bundle` 행으로 따로 보인다.
- 용량 초과로 보류된 요청은 큐에 들어온 때부터 센다.
- 프로젝트 확인(`resolve`)에서 실패한 시도는 `wake.sync` 행이 없다.
- 프로젝트 폴더가 잠시 사라져(`target_missing`) 미뤄진 시간은 세지 않는다. 돌아온 뒤의 행은 due부터 센다.
- worker가 일한 구간 사이가 5초를 넘게 비면 마지막 구간만 `owner_busy`로 센다. 앞 구간은 `dispatcher_idle`로 들어간다.

## 6분이 될 수 있는 대기

코드에서 읽은 상한이다. 실제 비중은 기록으로 판정한다.

| 대기 | 상한 | 6분 가능 |
|---|---|---|
| 실패 backoff | 5·10·20·40·80·160초, 그 뒤 300초. 새 편집은 due를 당기지 않는다 | 가능. 300초 한 번에 timer 간격 15초와 앞선 pass 10~33초를 더하면 325~348초다. 40·80·160초를 잇달아 타도 280초에 pass 세 번이 더해진다 |
| 자원 승인 거절 | sync 자식이 거절하고 위 backoff를 그대로 탄다. 복구 대기 자체는 5초 또는 60초 | 가능. 시스템 Python 3.9에서는 위 시계 문제로 거절이 이어진다 |
| owner 점유(자식) | owner 잠금 대기 3초 뒤 미루고 위 backoff를 탄다 | 가능 |
| worker 점유 | worker는 계정에 하나이고 실행 중인 wake를 끊지 않는다. compile 자식의 한도는 86,400초 | 가능. compile pass 하나로도 넘을 수 있다 |
| embedding 준비 | 15초 간격, 300초 넘게 이어지면 300초 간격 | 가능 |
| 호스트 목록 확인 | 호스트 CLI마다 120초, worker 안에서도 돈다 | 단독으로는 240초라 안 되고 다른 대기와 합치면 가능 |
| 디스패처 유휴 | timer 15초, resident monitor 5초(빈 큐 30초), 승인을 기다리는 worker 5초 | 불가능. 이들이 살아 있지 않으면 다음 hook까지다 |
| linked view 재요청 | 30초, 새 편집이 오면 바로 | 불가능 |

## CGC 영향

`find_callers`·`find_importers`는 `repo_path`를 줘도 다른 worktree의 결과를 섞어 20건에서 잘린다. `lock_holder`의 importer는 0건으로 나온다. 그래서 `git grep`으로 보완한다.

| 바꾼 심볼 | 제품 호출부 | 확인 |
|---|---|---|
| `Coordinator.__init__` | `runtime.api.coordinator`, `runtime_work.Coordinator`, `TrainingGuard` | `clock`을 준 호출은 그 시계를 그대로 저장한다. 제품 호출은 `clock`을 주지 않는다 |
| `_update_recovery`·`_recovery_wait` | `_admit` ← `check`, `index_check`, `training`, `step` | 거절 코드와 `retry_after_seconds`는 같다 |
| `lock_holder.take`·`close` | `Coordinator._gate`, `drain` | `busy`는 `drain`만 준다. compute 기록은 그대로다 |
| `drain` | `_drain_and_rewake` ← `main worker`, `_handoff_worker` | 넘기는 행에 `wait` 키를 더한다 |
| `runtime_dispatch.run` | `wiring.laya_sync`, `wiring.laya_compile` | `wait`는 기본값이 있고 `laya_sync`만 준다 |
| `event_queries.short` | `logs.py`, `diagnostics.api` | `wake.sync` 줄에만 `waited=`를 더한다 |

| 영속 데이터 | writer | reader |
|---|---|---|
| `resource-recovery.json`·`index-recovery.json` | `Coordinator._save_private` | `recovery_state.read`, `project_worker`(`paused`만) |
| `runtime-worker.lock`의 `busy` | `lock_holder.take`·`label`·`close` | `lock_holder.busy_span`. `lock.stall` 판독은 이 키를 보지 않는다 |
| `runtime-wake-preparing.json`의 `last`·`reason` | `_observe_preparing`, `_record_stall` | `_failed_attempt`. `snapshot_readonly`는 그대로 옮긴다 |
| `runtime-wake-failures.json` | `_record_failure_detail`(그대로) | `_failed_attempt`, `snapshot_readonly` |
| `wake.sync`의 `waitMs`·`waitReason` | `runtime_dispatch._event` | `event_queries.short`, `--json` |
