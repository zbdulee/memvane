# SessionStart의 편집 도구 안내

학습 사례는 호스트의 편집 hook에서만 나온다. 셸 명령의 파일 변경은 수집하지 않는다. SessionStart는 사례를 수집하는 세션에서 편집 도구를 쓰라는 영어 한 줄을 마지막에 붙인다.

## 상태표

| 세션 | 줄 수 |
|---|---|
| 선택 route, `capture`·`sharedLearning.enabled` 켜짐, Claude·Codex | 1 |
| 연결 worktree, main 설정과 자기 `capture` 모두 켜짐 | 1 |
| 연결 worktree, 둘 중 하나 꺼짐 | 0 |
| `capture` 또는 `sharedLearning.enabled` 꺼짐, 등록 전 프로젝트, `MEMVANE_EDIT_RECALL=off` | 0 |
| route 없음, `blocked`, writer floor·메이저 불일치, provider 불일치, sandbox | 0 |
| Hermes | 0 |

- `startup`·`clear`·`compact`는 안내가 없는 문맥에서 시작하므로 낸다. `resume`은 앞선 SessionStart 출력이 대화에 남아 있어 내지 않는다. `source`가 없거나 모르는 값이면 낸다.
- Hermes의 `write_file`·`patch`는 색인과 compile로 가지만 `edit_recall._HOSTS`에 없어 사례가 되지 않는다.
- 줄은 250자 미만이고 기존 안내 뒤에 붙는다.

## 설정 읽기

- 수집 경로가 쓰는 `find_project_config`의 실효 설정을 읽는다. 기본 호출은 route 기록의 설치를 확인하려고 store를 연다. 안내는 증명이 끝난 route의 `installId`를 넘겨 이 단계를 건너뛴다.
- 스위치를 route 결정에 싣지 않는다. 결정은 hook 안에서 같은지 여러 번 대조하므로, 학습 설정이 바뀌면 recall이 `selected_route_changed`로 거절된다.

## CGC 영향

- `append_notice`: 제품 호출부 `_session_health_notice`, `_serve_worktree`. 바꾸지 않는다.
- `_serve_selected_once`·`_serve_worktree`: SessionStart 분기에만 호출 한 줄을 더한다. 출력을 읽는 쪽은 `hooks/run-hook`(그대로 전달)과 `hermes_adapter/core_bridge.py`(`notice`, 변화 없음)다.
- `settings.api.find_project_config`: 호출부는 app·host·install·journal·learning·sync·ui·wiki에 있다. 새 `install_id`는 키워드 전용 선택 인자이고, 넘기는 곳은 `append_edit_hint` 하나다. 다른 호출부의 동작은 같다.
- `_find_project_config_unsafe`·`_local_learning`·`local_learning_roots`·`_intent_learning_namespace`: 호출부는 모두 `memvane/settings/config.py` 안에 있다.
- 영속 데이터의 writer와 형식은 바꾸지 않는다.
