# Wiki 엔진

extractor adapter와 엔진 자원 예산을 다룬다.

위키 adapter는 카드 생성·검수·중복 판정에 [사용자 모델 설정](../../../docs/settings.md#위키-모델과-effort)을 적용한다. 실행 파일과 timeout을 환경에서 지정할 때는 `MEMVANE_EXTRACTOR_{CLAUDE,CODEX,HERMES}_BIN`과 `MEMVANE_EXTRACTOR_TIMEOUT`을 쓴다. 같은 항목의 `QMD_EXTRACTOR_*` 값도 호환용으로 읽는다.

`claude` CLI가 0이 아닌 코드로 끝나며 줄 첫머리에 계정 한도 문구(`You've hit your` 뒤의 `limit`, `usage`·`session`·`weekly`·`5-hour`·`monthly spend` `limit`, `org's monthly usage`·`spend limit`)를 출력하면 provider limit gate가 reset 시각까지 그 엔진의 큐를 보류한다. reset은 `(시간대)`가 붙은 시각·날짜·요일 표기를 읽는다. reset을 읽지 못하면 10·20·40·80·120분 뒤 다시 확인하고, 그 뒤에는 새 큐 항목이나 로그인 계정 변경이 있을 때만 부른다. 모델 한도(Opus·Sonnet)와 fast mode 한도는 같은 엔진의 다른 호출을 막지 않으므로 gate하지 않고 transport 실패로 센다.

생성·검수·중복 판정의 중첩 CLI에는 도구를 주지 않는다. claude는 `--tools ""`, hermes는 `-t ""`를 쓴다. codex는 `-s read-only`가 파일 읽기를 막지 않으므로 `extractors/codex_adapter.py`의 `TOOL_OVERRIDES`를 `-c`로 넘겨 shell, apps, plugins, browser, computer use, image, memories, goals, web search, code mode 실행기를 끈다. 모델에 따라 `spawn_agent`와 `apply_patch`는 목록에 남는다. 하위 agent는 같은 설정을 받고, `apply_patch`는 read-only에서 쓰지 못하지만 직접 도구로 남는 모델에서는 추측한 줄이 파일에 있는지 알려 준다. codex는 모르는 설정 키를 오류로 처리하므로 이 키를 모르는 버전에서는 위키 호출이 실패한다.

구현: `api.py`, `types.py`, `call_budget.py`, `qa_model_budget.py`, `execution.py`, `user_settings.py`, `model_catalog.py`, `extractors/`.
