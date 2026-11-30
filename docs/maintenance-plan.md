# 유지·확장 계획 (버전 1)

## 기준 커밋

분석 대상 코드는 아래 커밋 기준이다.

```
afc6d5a72029a0539739e6b436f97617773a5640
```

## 0. 코드 규모

`git ls-files` 기준 추적 파일만 집계한다. `.git/`, `__pycache__/`, `node_modules/`, 문서(`.md`), lock 파일은 제외한다.

| 구분 | 범위 | 라인 수 |
|------|------|--------:|
| 제품 코드 | `ui/`, `tests/`·`test/` 제외, `.py .mjs .js .ts .sh` (525개 파일) | 112,350 |
| └ Python | 위 범위 중 `.py` | 108,172 |
| 테스트 코드 | `ui/` 제외, `tests/`·`test/` 경로 | 93,795 |
| UI | `ui/` 내 `.ts .tsx .css` | 4,817 |

- 제품 코드는 약 11만 줄로 **중형** 규모다.
- 테스트 대 제품 코드 비율은 약 0.83 : 1이다.

## 1. 코드베이스 구조 분석

대상 릴리스: **1.1.7** ([ROADMAP](ROADMAP.md)의 「1.1.7 코드 구조 분석」)

### 목표
- 모듈 간 의존도 파악, 결합도가 높은 모듈(god node)과 도메인 간 교차 연결 식별
- 결과로 2번(모듈 분리·패키징)의 대상과 우선순위 결정

### 도구
- `codegraphcontext` (CGC)
  - `codegraphcontext index <path>`: 코드 그래프 인덱싱
  - `codegraphcontext report`: god node, 복잡도, 교차 모듈 연결을 담은 `CGC_REPORT.md` 생성
  - `codegraphcontext diagram`: Mermaid/DOT 형식 의존도 그래프 출력
  - `codegraphcontext analyze`: 의존 관계·품질 분석

### 현재 상태: 차단됨

`codegraphcontext index .`와 `codegraphcontext list`가 DB 잠금 오류로 실패한다.

```
Database Connection Error: IO exception: Could not set lock on file :
/Users/dulee/.codegraphcontext/global/db/kuzudb
Another CGC process already has this embedded database open. If a CGC Gateway or
watcher is running, use its MCP/HTTP interface or stop it before running
database-backed CLI commands.
```

- 원인: 다른 CGC 프로세스(Gateway, MCP 서버, `cgc watch`)가 임베디드 DB를 이미 열고 있다.
- 참고: 설정 파일(`~/.codegraphcontext/.env`)은 `falkordb`를 가리키지만, 실제 잠금 대상은 `kuzudb` 경로다. 백엔드 설정이 의도와 일치하는지 확인이 필요하다.

### 해제 절차

1. 실행 중인 CGC 프로세스 확인

   ```bash
   ps aux | grep -i -E 'codegraphcontext|cgc' | grep -v grep
   ```

2. 둘 중 하나를 선택한다.
   - **A. 실행 중인 프로세스 경유 (권장)**: MCP 서버나 Gateway가 떠 있으면 그 MCP/HTTP 인터페이스로 `index`, `report`를 요청한다. 다른 세션의 작업을 중단하지 않는다.
   - **B. 프로세스 중지 후 CLI 실행**: 해당 프로세스를 띄운 사용자가 직접 중지한 뒤 CLI 명령을 실행한다.
3. 잠금 파일을 수동으로 지우지 않는다. 다른 프로세스가 DB를 쓰는 중에 지우면 DB가 손상될 수 있다.

### 잠금 해제 후 실행 순서

```bash
codegraphcontext index /Users/dulee/work/qmd-auto-context
codegraphcontext report                          # CGC_REPORT.md 생성
codegraphcontext diagram > docs/architecture/dependency-graph.mmd
```

### 산출물 (예정)
- `CGC_REPORT.md` 요약: god node 상위 10개, 복잡도 상위 함수, 도메인 간 교차 연결
- `docs/architecture/dependency-graph.mmd`: 의존도 그래프
- 핵심 모듈 리스트: 2번 작업의 분리 대상

## 2. 핵심 모듈 분리·패키징 (1번 결과에 따라 확정)

- 대상과 순서는 1번 분석 결과로 정한다.
- 후보 작업: `memvane/<domain>/` 경계 재정리, 도메인 간 교차 import 축소, 공개 API(`api.py`) 경유 강제
- 검증: 기존 테스트 전체 통과

## 3. 정적 분석·품질 도구 도입 (예정)

- 도구: `ruff`(Python), `eslint`(UI)
- 목표 지표
  - 함수 복잡도 ≤ 10
  - 중복 라인 ≤ 3%
- CI에 `lint`·`quality` 단계 추가
