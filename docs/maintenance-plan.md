# 유지·확장 계획

1.1.7에서 적용한 코드 구조 분석 기준, 핵심 모듈 분리 경계, 정적 분석·품질 검사 구성이다([출시 이력](ROADMAP.md#출시됨)).

## 기준 커밋

`c73e2e37d94c32137d78f5ff0439346e8425e9fa` (1.1.6)

## 0. 코드 규모

추적된 일반 파일의 물리적 줄 수다. 제품은 `ui/`와 `tests/`·`test/`를 제외한 `.py .mjs .js .ts .sh`, 테스트는 UI 밖의 `tests/`·`test/`에 있는 같은 확장자와 `.tsx`, UI는 `ui/`의 `.ts .tsx .css`를 센다.

| 구분 | 파일 | 줄 |
| --- | ---: | ---: |
| 제품 | 446 | 101,035 |
| └ Python | 439 | 100,435 |
| 테스트 | 709 | 107,743 |
| UI | 24 | 4,906 |

## 1. 코드베이스 구조 분석

CodeGraphContext 0.6.13의 색인과 기존 [구조 경계 검사](../tests/structure/README.md)를 같은 기준 커밋에서 사용한다.

- CodeGraphContext `report`와 `diagram`은 저장소 전체를 대상으로 한다. 아래 호출 집중도·복잡도 표는 도메인 지도에 포함된 제품 Python만 대상으로 한다. 호출 수는 양쪽 파일이 이 범위에 있고 대상이 로컬 정의나 import로 해석되는 `CALLS` 관계 수다(`EXTRACTED`, `resolution_tier` 1·2·6). 색인된 1,847개 파일 중 도메인 지도에 있는 Python 파일 431개 모두를 포함한다.
- 교차 import는 `tests/structure/context-map.json`에 분류된 Python 파일 간 정적 import를 집계한다. 하나 이상의 import가 있는 출발·도착 파일 쌍을 한 번 세며, 패키지 `__init__.py`도 도착점에 포함한다. 동적 import와 JS·TS 의존은 이 집계 범위 밖이다.
- 원시 호출 그래프에서 모호한 호출 1,159건은 연결이 없으며, 저장된 휴리스틱 연결에는 딕셔너리의 `.get()`이 `EvaluationQueue.get`으로 연결되는 사례가 있다. 분리 작업에서는 호출 수와 함께 실제 import, 공개 진입점, 테스트 호출부를 확인한다.

### 호출 집중도 상위 10개

| 순위 | 심볼 | 파일 | 호출 관계 |
| ---: | --- | --- | ---: |
| 1 | `read_private_json` | [`learning/api.py`](../memvane/learning/api.py#L82) | 189 |
| 2 | `digest` | [`learning/context_learning/contracts.py`](../memvane/learning/context_learning/contracts.py#L23) | 158 |
| 3 | `require` | [`install/project_cleanup_files.py`](../memvane/install/project_cleanup_files.py#L35) | 148 |
| 4 | `IndexContractError` | [`kernel/errors.py`](../memvane/kernel/errors.py#L11) | 112 |
| 5 | `_fail` | [`host/host_response.py`](../memvane/host/host_response.py#L108) | 105 |
| 6 | `ServiceFailure` | [`runtime/types.py`](../memvane/runtime/types.py#L75) | 86 |
| 7 | `ResourceDeferred` | [`kernel/resource_deferred.py`](../memvane/kernel/resource_deferred.py#L9) | 81 |
| 8 | `_fail` | [`journal/install_journal.py`](../memvane/journal/install_journal.py#L50) | 72 |
| 9 | `_fail` | [`provider/embed_runtime.py`](../memvane/provider/embed_runtime.py#L84) | 63 |
| 10 | `_db` | [`learning/context_learning/shared_root.py`](../memvane/learning/context_learning/shared_root.py#L176) | 60 |

파일을 기준으로는 `runtime/api.py`(76개), `settings/api.py`(64개), `journal/api.py`(54개) 등이 많은 제품 모듈에 import된다. 이 공개 진입점은 분리 시 호출부가 이미 사용하는 경계로 활용한다.

### 순환 복잡도 상위 10개

| 순위 | 함수 | 파일 | 순환 복잡도 |
| ---: | --- | --- | ---: |
| 1 | `process_job` | [`wiki/compile/wiki_compile_worker.py`](../memvane/wiki/compile/wiki_compile_worker.py#L817) | 156 |
| 2 | `_run_teacher_admitted` | [`learning/context_learning/transport.py`](../memvane/learning/context_learning/transport.py#L67) | 97 |
| 3 | `_compile_locked` | [`wiki/compile/wiki_compile.py`](../memvane/wiki/compile/wiki_compile.py#L1009) | 82 |
| 4 | `_cache_fingerprint` | [`store/checkout/checkout_view.py`](../memvane/store/checkout/checkout_view.py#L333) | 81 |
| 5 | `_render_context` | [`host/host_response.py`](../memvane/host/host_response.py#L207) | 75 |
| 6 | `_embed` | [`provider/adapters/local_embed_provider.py`](../memvane/provider/adapters/local_embed_provider.py#L184) | 74 |
| 7 | `train_due` | [`learning/context_learning/shared_train.py`](../memvane/learning/context_learning/shared_train.py#L94) | 73 |
| 8 | `validate_candidate` | [`learning/context_learning/candidate_apply.py`](../memvane/learning/context_learning/candidate_apply.py#L133) | 66 |
| 9 | `_call` | [`learning/context_learning/local_cycle.py`](../memvane/learning/context_learning/local_cycle.py#L192) | 66 |
| 10 | `_query_persisted_schema3` | [`recall/reader_dispatch.py`](../memvane/recall/reader_dispatch.py#L390) | 61 |

### 도메인 간 교차 import

내부 정적 import 파일 쌍 2,341개 중 도메인 간 연결은 **1,067개**다. 386개는 최상위 import가 있고 681개는 함수·메서드 등 내부에만 있다. 이를 도메인 단위로 접으면 **188개 방향 쌍**이다. 가장 큰 모듈 순환은 학습 내부의 54개 파일이며, 최상위 import만 보면 6개 파일이다. 분류한 27개 도메인 사이에는 정적 import 순환이 없다. [주요 도메인 의존도](architecture/dependency-graph.mmd)는 상위 15개 방향을 보여 준다.

| import하는 도메인 | import하는 대상과 파일 쌍 수 |
| --- | --- |
| `app` | `diagnostics` 4, `host` 2, `install` 5, `journal` 4, `kernel` 4, `learning` 6, `provider` 2, `registry` 3, `resident` 2, `runtime` 8, `settings` 5, `sync` 1, `wiki/compile` 1, `wiki/pipeline` 3 |
| `diagnostics` | `kernel` 1 |
| `host` | `diagnostics` 12, `install` 1, `journal` 6, `kernel` 16, `learning` 1, `provider` 2, `recall` 3, `registry` 2, `route` 5, `runtime` 6, `settings` 7, `store` 1, `wiki/card` 5, `wiki/intake` 3, `wiki/workspace` 2 |
| `install` | `diagnostics` 2, `journal` 14, `kernel` 22, `learning` 1, `provider` 2, `registry` 2, `route` 6, `runtime` 11, `settings` 5, `store` 7, `vectorcache` 3, `wiki/intake` 4, `wiki/workspace` 4 |
| `journal` | `kernel` 25, `provider` 3, `route` 9, `runtime` 7, `settings` 9, `store` 5 |
| `kernel` | — |
| `learning` | `diagnostics` 21, `journal` 16, `kernel` 44, `route` 2, `runtime` 47, `settings` 31, `store` 1, `wiki/card` 7 |
| `provider` | `diagnostics` 2, `kernel` 16 |
| `recall` | `diagnostics` 1, `journal` 8, `kernel` 12, `learning` 3, `provider` 4, `resident` 5, `route` 3, `runtime` 3, `settings` 6, `store` 3 |
| `registry` | `diagnostics` 2, `journal` 4, `kernel` 3 |
| `resident` | `diagnostics` 2, `journal` 3, `kernel` 12, `learning` 1, `provider` 5, `runtime` 2 |
| `route` | `kernel` 5, `settings` 3 |
| `runtime` | `diagnostics` 2, `kernel` 28 |
| `settings` | — |
| `store` | `kernel` 13, `route` 2, `settings` 5, `vectorcache` 2, `wiki/card` 9 |
| `sync` | `diagnostics` 4, `install` 2, `journal` 6, `kernel` 11, `learning` 1, `provider` 2, `resident` 2, `route` 1, `runtime` 2, `settings` 2, `store` 9, `vectorcache` 2, `wiki/card` 6, `wiki/intake` 2, `wiki/pipeline` 2, `wiki/verify` 2, `wiki/workspace` 2 |
| `ui` | `diagnostics` 4, `install` 4, `journal` 6, `kernel` 8, `learning` 2, `provider` 2, `recall` 2, `registry` 2, `resident` 2, `runtime` 2, `settings` 2, `wiki/card` 2, `wiki/pipeline` 4 |
| `vectorcache` | — |
| `wiki/card` | `diagnostics` 2, `kernel` 2, `settings` 10, `wiki/pipeline` 2 |
| `wiki/compile` | `diagnostics` 2, `journal` 4, `kernel` 14, `learning` 2, `provider` 1, `recall` 3, `resident` 1, `route` 1, `runtime` 1, `settings` 18, `store` 5, `wiki/card` 22, `wiki/dedup` 2, `wiki/engines` 4, `wiki/intake` 4, `wiki/lifecycle` 6, `wiki/pipeline` 13, `wiki/verify` 6, `wiki/workspace` 18 |
| `wiki/dedup` | `journal` 2, `kernel` 5, `learning` 1, `settings` 9, `store` 1, `wiki/card` 5, `wiki/engines` 2, `wiki/pipeline` 6, `wiki/workspace` 4 |
| `wiki/engines` | `diagnostics` 2, `kernel` 5, `runtime` 3, `settings` 1 |
| `wiki/intake` | `diagnostics` 2, `journal` 2, `kernel` 6, `registry` 3, `runtime` 4, `settings` 12, `store` 2, `wiki/card` 6, `wiki/pipeline` 2, `wiki/workspace` 8 |
| `wiki/lifecycle` | `diagnostics` 2, `kernel` 7, `settings` 7, `store` 3, `wiki/card` 11, `wiki/dedup` 2, `wiki/intake` 2, `wiki/pipeline` 10, `wiki/workspace` 9 |
| `wiki/pipeline` | `kernel` 6 |
| `wiki/verify` | `journal` 4, `kernel` 4, `settings` 7, `store` 4, `wiki/card` 9, `wiki/engines` 4, `wiki/pipeline` 4, `wiki/workspace` 5 |
| `wiki/workspace` | `diagnostics` 3, `journal` 3, `kernel` 4, `runtime` 2, `settings` 13, `store` 2, `wiki/pipeline` 2 |

### 재현

기준 커밋의 깨끗한 워크트리 루트에서 실행한다. 전용 FalkorDB 경로를 지정하면 실행 중인 CodeGraphContext watcher와 다른 DB와 소켓을 쓴다. 원시 보고서에는 로컬 저장소 경로가 포함되므로 작업 디렉터리에 둔다.

```bash
analysis_dir=$(mktemp -d)
cgc=(codegraphcontext --database falkordb --db-path "$analysis_dir/falkordb.db")

python3 -B scripts/development_guard.py --kind backup --max-seconds 600 -- "${cgc[@]}" index "$PWD" --no-progress
"${cgc[@]}" report --repo "$PWD" --output "$analysis_dir/CGC_REPORT.md"
"${cgc[@]}" diagram "$PWD" --level file --limit 20000 --output "$analysis_dir/dependency-graph.mmd"
python3 -B tests/structure/structure_guard.py --root . --map tests/structure/context-map.json snapshot > "$analysis_dir/structure.json"
```

호출 표는 `CALLS`의 신뢰도와 해석 단계 조건을 적용하고 `target.path`, `target.line_number`, `target.name`으로 그룹화한다. 복잡도 표는 `Function.cyclomatic_complexity`를 내림차순으로 정렬한다. 동점은 파일 경로와 줄 번호 순이다.

`structure.json`의 `snapshot.graph.top`과 `lazy`를 합친 뒤 `snapshot.policy.modules`로 양쪽 파일을 분류한다. 스냅샷은 `learning/wiki_card_budget.py`와 `wiki/card/source_revisions.py`의 I/O를 `domain_io` 8건으로 함께 표시한다.

## 2. 핵심 모듈 분리·패키징

| 순서 | 대상 | 분리 경계와 확인 기준 |
| ---: | --- | --- |
| 1 | [학습 카드 예산](../memvane/learning/wiki_card_budget.py), [카드 원문 revision 갱신](../memvane/wiki/card/source_revisions.py) | 순수 예산·frontmatter 계산을 상태 경로 탐색, tokenizer 서브프로세스, 원자적 게시와 분리한다. 기존 `learning/api.py`·`wiki/card/api.py`를 진입점으로 두고, 토큰 초과·토크나이저 없음·기존 키 중복·원문 이미지가 바뀐 경우의 결과를 고정한다. |
| 2 | [위키 추출 작업](../memvane/wiki/compile/wiki_compile_worker.py), [카드 게시](../memvane/wiki/compile/wiki_compile.py) | `process_job`의 입력 검증·추출·분할 판정을 단계별로 분리한다. queue claim, 보관된 추출 답변, 원장 기록과 카드 게시의 소유·순서를 확인한다. 재시도·중단 후 재개에서 추출 호출 수와 게시 결과를 함께 비교한다. |
| 3 | [색인 view 게시](../memvane/sync/product_sync_worker.py) | `_publish_schema3_view`의 변경 카드·원문 신뢰 판정과 lexical·vector 게시를 분리한다. store의 pin·트랜잭션, journal writer scope와 게시 순서는 해당 소유 경계에서 유지한다. main·연결 view, vector 미완과 재개를 각각 검증한다. |
| 4 | [학습 승인·훈련](../memvane/learning/context_learning) | `train_due`와 teacher 실행 경로에서 정책·단계 전이 계산을 프로필 읽기, admission과 서브프로세스 실행에서 분리한다. 54개 모듈 순환의 import를 실제 계약 단위로 추적하고, `runtime/api.py`를 통한 기존 승인·admission 호출과 중단 후 후보 재개를 검증한다. |

분리 변경마다 제품 호출부와 테스트 호출부를 대조한다. 영속 상태와 관련된 경계는 출시 버전의 실제 writer 출력으로 호환성을 확인한다. 병합 전에 영향을 받는 focused 검사와 최종 커밋의 전체 검사를 통과한다.

## 3. 정적 분석·품질 도구

CI의 `quality` 작업은 `lint`와 복잡도·중복 검사를 실행한다. 로컬에서도 같은 설정을 사용한다.

```bash
python3 -m pip install -r requirements-quality.txt
npm --prefix ui ci --ignore-scripts
npm run lint
npm run quality
```

- Ruff는 `memvane/`·`entry/`·`hermes_adapter/`의 제품 Python을 3.9 기준으로 검사한다. ESLint는 `ui/src/`의 TypeScript·TSX를 검사한다.
- 함수 복잡도 한도는 10이다. 기존 초과 함수는 [기준표](../scripts/code-quality-baseline.json)에 기록된 점수까지만 허용한다. 새 함수의 초과와 기존 점수 증가는 CI에서 실패한다.
- jscpd의 중복 라인 비율 한도는 3%다. 제품 Python·JavaScript·TypeScript·TSX에서 5줄 이상·50토큰 이상의 중복을 검사한다. 테스트와 UI 빌드 산출물은 집계 범위 밖이다.
