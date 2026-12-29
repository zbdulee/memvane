# 정적 검사

`npm run lint`는 Ruff·ty·vermin·위치 인자 이름 검사와 UI ESLint를 실행한다. 도구 버전은 `requirements-quality.txt`에 고정한다. Python 정적 검사 범위에는 제품 모듈을 포함하고 시험과 vendored 코드를 제외한다. CI의 `quality` job은 Python 3.9에서 기존 전체 import 검사를 실행한다.

인자 이름 검사에서 확인한 의도적 호출은 호출 함수와 호출 대상별로 일곱 항목에 기록한다. `compile_candidates`의 변경·삭제 분기 두 곳은 같은 사유에 해당한다. `review_queue._inventory`의 `_skip_paths_of` 호출에 필요한 `root`는 대기 검수 담당 변경에서 처리한다.

vermin은 `_git`에서 stdout의 `bytearray`를 `str(buffer, 'utf-8')`로 디코딩하는 식을 판정한다. 버전 조합을 판정할 수 없다는 진단도 lint 실패로 처리한다.

## CGC 영향

- 제품 직접 호출부는 `checkout_view.py`의 `_ref`(4곳), `_facts`(2곳), `_cache_fingerprint`(1곳)다. UTF-8 디코딩, 줄바꿈 제거, 디코딩 실패의 `git_output_encoding` 처리는 같은 계약을 유지한다.
- 시험 직접 참조는 `test_checkout_cache.py`, `test_checkout_view.py`, `test_view_lineage.py`, `checkout_cache_e2e.py`의 `_git` 래퍼·patch에 있다. CGC에 나타나지 않는 patch 참조는 `rg`로 확인한다.
- 새 검사 스크립트의 진입점은 `package.json`의 `lint`다. 제품·시험의 Python import는 없다. CI import 검사는 기존 `tests/structure/static.test.mjs`를 호출한다.
