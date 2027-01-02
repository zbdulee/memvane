# 1.1.20 로그·CI·시험 빈틈 진행 기록

## 1. 통합 로그 등록 정보 (`memvane/registry/log_targets.py`)

`resolve()`는 등록 행마다 현재 route를 다시 확인하고 아무것도 쓰지 않는다. 행을 고치는 것은 명시적인 `--register`뿐이다.

| 등록 행과 현재 route | `resolve()` 결과 | `logs --all` 표시 |
|---|---|---|
| route 조회 실패, 다른 프로젝트·worktree의 route | `refusal: missing` | `missing` |
| 온보딩되지 않음 | `refusal: not_onboarded` | `not_onboarded` |
| 상태 경로가 없거나 절대 경로가 아님 | `refusal: stale_route` | `stale_route` |
| 설치 ID가 같음 | 현재 상태 경로 | `ok` 등 읽기 결과 |
| 설치 ID가 다르고 등록 파일의 다른 행이 그 ID를 갖고 있거나 앞선 대상이 그 설치를 나타냄 | `refusal: stale_route` | `stale_route` |
| 설치 ID가 다르고 그런 행이나 대상이 없음 | 현재 설치 ID·상태 경로와 `registered_install_id` | 읽기 결과와 `registration=outdated` |
| 위 상태에서 `--register` | 같은 root의 upsert 행 한 줄 추가 | 표시가 사라진다 |

등록 파일의 소유자·권한·링크·잠금 검사, 대상 64개 상한, 설치 하나에 대상 하나 규칙은 그대로 적용된다. 상태 경로는 읽기 전에 `event_log.inspect`가 링크를 따라가지 않고 확인한다.

## 2. `compile.extractor stderr`

종료 코드가 0이 아니거나 Hermes 프로필 대체 사유가 있을 때만 행을 쓴다. 추출 결과와 실패 판정은 stderr 행에 의존하지 않는다.

## 3. CI

Ubuntu에서 Python 3.9를 설치하는 작업은 `quality` 하나이고 `ubuntu-24.04`로 고정돼 있다. `test`와 `ui`의 Ubuntu 작업은 3.9를 쓰지 않는다. workflow는 바꾸지 않는다.

## 4. 시험

- 시험이 자식 프로세스에 넣는 `sitecustomize.py`는 `tests/support/child_start.py`의 `write_sitecustomize`로 쓴다. 파일 안의 예외는 `SystemExit`이 되어 자식이 0이 아닌 코드로 끝난다. `tests/e2e/hook_probe/sitecustomize.py`도 같은 방식이다.
- `hooks/run-hook`은 recall과 SessionStart에서 Python 자식의 실패를 exit 0으로 바꾼다. 이 경로의 시험은 출력이나 기록 내용으로 실패를 드러낸다.
- 출시 번들 e2e는 네 자식의 종료 코드를 단정한다: skill 1, extract 0, worker 1, hook 0.
- 상태 경로 문서 검사는 `git ls-files`가 실패하거나 제품 파일을 내놓지 않으면 실패한다.

## CGC 영향

CodeGraphContext의 호출부 결과는 20건에서 잘리고 여러 worktree가 섞여 `git grep`으로 보완했다.

- `log_targets.resolve`: 제품 호출부는 `skills/logs/scripts/logs.py`의 `_collect_all` 하나다. 행은 `_target_status`가 읽는다. 시험은 `test_diagnostic_targets.py`와 `tests/skills/logs_unified.py`다.
- `log-targets.json`: writer는 `register`, reader는 `register`와 `resolve`다. 행 형식은 그대로다.
- `run_extractor`: 제품 호출부는 `job_extraction.py`, `wiki_compile_worker.py`, `wiki_dedup_judge.py`, `wiki_verify_worker.py`다. 시그니처와 반환값은 그대로다.
- `compile.extractor` 이벤트: writer는 `run_extractor` 하나다. 이 이름을 따로 읽는 제품 코드는 없고 logs의 공통 목록·집계만 행을 보인다.
