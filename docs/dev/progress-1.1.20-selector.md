# 1.1.20 Selector 유지보수: 없는 경로와 옮긴 모델

상태: 구현돼 있다. 새 기록 파일, 잠금, 설정, wake 종류, hook 동작은 없다.

## 1. 동작

- 승인된 정책의 `trainerArgv`가 가리키는 interpreter나 모델 디렉터리가 없으면 고정 사유로 정산하고 경로가 돌아올 때까지 요청하지 않는다.
- 활성 런타임의 모델 디렉터리가 다른 경로에 있고 모델 파일 해시가 승인과 같으면 기존 renewal 거래가 경로를 다시 묶는다.
- `learning.selector.request`의 대기 행은 상태가 바뀔 때만 남는다.

## 2. 기존 동작으로 되는가

되지 않는다. `activate-learning-runtime`은 `active.json`만 바꾼다. renewal은 정책과 활성 런타임의 경로를 문자열로 비교해 `renewal_runtime_changed`로 거절한다. 경로를 저장하는 곳과 다시 묶을 때의 동작은 다음과 같다.

| 기록 | 경로 필드 | 다시 묶을 때 |
|---|---|---|
| `shared-policy.json`, `live-selector.json` | `trainerArgv[2]` | renewal 거래가 바꾼다 |
| `project-learning-authorization.json` | `binding.modelDir` | renewal 거래가 바꾼다. `modelIdentitySha256`은 같아야 한다 |
| profile 두 파일 | `trainerArgv[2]` | renewal 거래가 바꾼다 |
| setup 기록 | `plan.policy.trainerArgv[2]` | 쓰지 않는다. `_same_default`(`selector_paths.planned_argv`)가 모델 정체성이 같을 때만 경로 차이를 받아들인다 |
| setup 백업 | 최초 파일 바이트 | 쓰지 않는다. renewal을 거친 namespace의 `recover`는 버전 갱신과 같이 거절한다 |
| 추론 증명(receipt) | `model_dir` | 불일치로 거절되고 heal이 다시 준비한다 |
| 추론 manifest | interpreter 해시 | 그대로 쓴다 |
| 상주 footprint, trainer footprint | 경로 또는 argv digest | 보수적 기본값에서 다시 잰다 |
| `active.json`의 `previous` | `model_dir` | 읽기만 한다 |

## 3. 상태 조합표

관측은 `selector-renewal-observation.json`의 실행 중 버전 행이다. 유료 호출은 모든 칸에서 0이다.

| 관측 | 디스크 | 기대 결과 |
|---|---|---|
| 없음(새 버전, 이전 출시 버전의 state 포함) | 경로 없음 | 한 번 실행하고 해당 사유로 정산. 승인 파일 다섯 개 그대로 |
| 없음, 같은 버전 | 기본 profile의 경로 없음, 또는 모델이 옮겨짐 | 한 번 실행 |
| 없는 경로 사유 | 여전히 없음 | 요청·이벤트 없음. 전역 스윕은 대상을 유지하고 wake를 내지 않음 |
| 없는 경로 사유 | 경로가 돌아옴 | `paths_changed`. 한 번 실행하고 `renewed` |
| 없는 경로 사유 | 활성 런타임이 같은 모델을 다른 경로로 가리킴 | `paths_changed`. 다시 묶고 `renewed` |
| 없는 경로 사유 | 활성 런타임의 모델 파일이 다름(활성화 증명의 정체성도 다름) | 계속 대기. 승인 파일 그대로 |
| 없는 경로 사유 | 활성화 증명 뒤에 그 모델 파일이 바뀜 | renewal이 해시로 거절. 일반 backoff로 재시도. 승인 파일 그대로 |
| 어느 것이든 | 설정이 다른 namespace(명시 profile)를 고름 | 그 profile의 경로만 본다. 남은 기본 namespace의 없는 모델은 대기 사유가 아님 |
| `paths_changed`(실행이 일을 시작하기 전에 남긴 기록) | 다시 묶기가 쓰기 사이에서 멈춤, 또는 묶은 뒤 heal·warm이 미뤄지거나 실패 | 일반 backoff 뒤 이어서 끝냄. 학습이 꺼졌으면 이전 파일을 되돌림 |
| 없는 경로 사유 | 증명 전인 활성화가 있음 | 일반 backoff로 재시도. 증명이 끝나면 위 칸으로 감 |
| `renewed` | 모델이 사라짐 | `paths_changed`. 한 번 실행하고 대기 |
| `renewed` | 경로가 모두 있고 활성 런타임과 같음 | 요청 없음 |
| 어느 것이든 | 학습이 꺼짐 | 경로 때문에 요청하지 않고 안내하지 않음 |
| 없는 경로 사유 | 학습이 꺼짐, 멈춘 renewal intent가 있음 | `paths_changed`. 한 번 실행해 이전 다섯 파일을 되돌리고 intent를 지움 |
| 없음(새 버전) | 이전 버전의 adapter만 없음(업그레이드 뒤의 보통 상태), 일시적인 파일 없음 오류 | 대기 사유로 정산하지 않음. 일반 backoff 뒤 renewal이 새 adapter로 묶음 |

중단 지점은 다음과 같다.

| 중단 | 다음 실행 |
|---|---|
| 사유 기록 전 | 요청의 10분 하한 뒤 같은 판정을 다시 함 |
| 사유 기록 뒤, 요청 정산 전 | 관측이 요청을 막는다. 경로가 돌아오면 10분 하한 뒤 실행 |
| 다시 묶기의 다섯 쓰기 사이 | renewal intent로 이어서 끝냄 |

요청 파일의 `suppressed`는 없음(아직 행을 남기지 않음), 0(첫 행을 남김), N(그 뒤 세기만 함)이다. 정수가 아니거나 음수면 없음으로 읽는다. 쓰지 못하면 그 행을 이벤트로 남긴다. 상태가 바뀌면 지워지고, 이전 번들은 이 키를 무시한다.

## 4. CGC 영향

- `_record_request_result`: `_settle_recorded_run`, `_run_recorded`, `_release_deferred_request`, `_settle_path_wait`.
- `observation.verdict`: `_request_owned`, `_pending_request`, `_run`, `global_selector_sweep.renewal_state`(→ `global_selector_read._renewal_status`, 스윕 `_request`).
- `default_renewal_plan._authority`: `plan`만 부른다. `_same_default`: `default_local_only`, `default_teacher`(→ `profile_kind`).
- `teacher_state.session_notices_for`: `learning.api.learning_runtime_message`(→ host SessionStart).
- 요청 파일의 writer와 reader는 `selector_maintenance`뿐이다.
- `learning.selector.request` 이벤트의 writer는 `selector_maintenance`와 `sync/product_sync_worker.py`이고, reader는 `event_summary`의 일반 집계, `event_queries.is_error`, `slo._failed`다. 행 수를 세어 판정하는 reader는 없다. `skills/logs`에는 이 행만 읽는 코드가 없다.

## 5. 남는 한계

- Hermes 세션은 teacher 안내와 같이 이 줄을 받지 않는다.
- interpreter가 바뀐 경우는 다시 묶지 않는다. `renewal_runtime_changed`로 거절한다.
- 명시·수동 profile은 대기와 로그를 쓰지만 모델 경로를 다시 묶지 않는다.
