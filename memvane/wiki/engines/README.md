# Wiki 엔진

extractor adapter와 엔진 자원 예산을 다룬다.

위키 adapter는 카드 생성·검수·중복 판정에 [사용자 모델 설정](../../../docs/settings.md#위키-모델과-effort)을 적용한다. 실행 파일과 timeout을 환경에서 지정할 때는 `MEMVANE_EXTRACTOR_{CLAUDE,CODEX,HERMES}_BIN`과 `MEMVANE_EXTRACTOR_TIMEOUT`을 쓴다. 같은 항목의 `QMD_EXTRACTOR_*` 값도 호환용으로 읽는다.

구현: `api.py`, `types.py`, `call_budget.py`, `qa_model_budget.py`, `execution.py`, `user_settings.py`, `model_catalog.py`, `extractors/`.
