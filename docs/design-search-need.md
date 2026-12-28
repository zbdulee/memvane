# 프롬프트 검색 게이트 설계 (L3)

**상태**는 [로드맵](ROADMAP.md)의 "L3 검색 필요 판단기 (1.1.x)"에 해당하는 **프롬프트 검색 게이트** 설계 문서다. Phase 1(M0+M1)은 기본 모드 `on`으로 동작하며, 2절의 수치는 로컬 설치 로그의 실측이고 Phase 2(M2)는 후속 단계다.

## 1. 배경과 목표

프롬프트 recall은 모든 UserPromptSubmit에서 질의 임베딩, semantic exact 검색, **카드 Selector**(후단 카드 선택 모델)를 차례로 실행한다. "ㅇㅇ", "진행해", "커밋해 줘"처럼 과거 기록이 필요 없는 프롬프트도 같은 비용을 치른다. exact 검색에는 점수 하한이 없으므로 이런 프롬프트에도 카드 3장이 주입된다(2.4절의 코사인 분포).

**목표.** 프롬프트 검색 게이트는 검색할 거리가 없는 프롬프트에서 질의 임베딩·provider wake·semantic 검색·카드 Selector를 건너뛰고 아무것도 주입하지 않는다. 판정은 애매하면 검색한다(fail-open).

**비목표.**

- 편집 recall(`edit_recall() is not None`)에는 적용하지 않는다. 편집 recall의 pool은 학습 사례다.
- **정답지 생성 모델**(Teacher, 유료 호스트 모델)을 판정·라벨링에 쓰지 않는다.
- 문자열 정규식·단어 목록으로 맞장구를 고르지 않는다. 판정 입력은 기존 질의어 구성(`keywords.build_lexical_terms`)의 개수, lexical 색인의 개수 전용 탐침(`store.probe_terms`), 프롬프트 길이 같은 수치뿐이다.
- 주입 카드 수, 순위, 카드 Selector 규칙은 바꾸지 않는다. 프롬프트 검색 게이트는 전단에서 "검색할지"만 정하고, 검색이 실행된 뒤 카드 선택은 카드 Selector가 맡는다.

## 2. 현재 상태와 실측 신호 분포

### 2.1 현재 프롬프트 recall 순서

`memvane/recall/selected_recall.py`의 `serve_schema3_recall` 기준이다.

1. 설정·provider manifest 확인, `admit_query()`(resident 질의 admission).
2. `approved_query_vector`: provider에 질의 벡터를 묻는다(최대 2초, 긴 프롬프트는 창 4개). **pin보다 먼저 실행된다.**
3. `query_endpoint` 안에서 pin → lexical(AND 질의, `_lexical_signals`) → `_need_signals`(개수 전용 탐침, 기록만) → `_atom_fallback`(질의 벡터가 없을 때) → semantic exact(`SEMANTIC_DEADLINE_SECONDS` 2초) → `_unsearched_fallback` → RRF 융합 → `card_locations`.
4. `_vector_off_fallback`이 cold provider owner를 깨운다(프롬프트 recall만).
5. `_serve_verified_rows`가 selector(프롬프트 예산 `min(queryTimeout, 3초)`)를 거쳐 답을 만든다.

`_need_signals`는 1.0.22부터 `needAtoms`·`needAtomsHit`·`needAtomsRare`·`needRareTopScore`·`needProbeMs`·`needProbeTruncated`를 `recall` 이벤트에 남기고, 판정·결과에는 관여하지 않는다([recall README](../memvane/recall/README.md)). 원자(atom)는 AND 질의를 이루는 용어이고, `needAtomsRare`는 적중 수가 1 이상 `HYBRID_LIST_LIMIT`(20) 미만인 원자 수다.

질의 임베딩이 pin 앞에 있으므로 "임베딩 전에 판정"하려면 순서를 바꿔야 한다(4.1절).

### 2.2 데이터 범위와 방법

- 구버전 설치별 이벤트 로그(회전 로그 포함)와 현행 설치별 이벤트 로그의 `event == "recall"` 행 2,043건 중 need 필드가 있는 1,334건을 집계한다. 기간 2026-11-21T00:23Z ~ 2026-11-28T05:52Z(7.2일). 버전 1.0.22 ~ 1.1.4(1.0.24 497, 1.1.0 427, 1.1.1 365, 1.1.4 26, 기타 19).
- 설치 묶음은 카나리 558건, 대형 766건, 기타 8개 설치 합계 10건이다.
- 읽기 전용 Python 스크립트가 숫자 필드와 `outcome`·`reason`·`selection`·`semantic`, `cards` 길이, `prompt.chars`, `injectedCosine`만 읽었다. 프롬프트 원문과 카드 본문은 읽지 않았다(로그에는 `{sha256, chars}`만 있다).
- `injectedCosine`(주입 카드의 코사인)은 1.1.0 이후 행에만 있다. 이 문서는 프롬프트별 최댓값을 "최대 코사인"으로 쓴다(served 572건).
- 수동 query는 세션 id가 없는 `recall` 행(`skills/query/scripts/query.sh`의 payload에는 세션이 없다)으로 센다.

### 2.3 need 신호 분포

| 지표 | 카나리 (558) | 대형 (766) | 기타 (10) |
|---|---|---|---|
| `needAtoms` 0/1/2/3/4 | 11/16/12/515/4 | 153/37/26/549/1 | 0/0/3/7/0 |
| `needAtomsHit` 0/1/2/3 | 310/158/72/18 | 197/89/91/389 | 0/0/5/5 |
| `needAtomsRare` 0/1/2/3 | 397/120/36/5 | 358/373/30/5 | 4/3/1/2 |
| `needProbeTruncated` | 7 (1.3%) | 179 (23.4%) | 0 |
| `needProbeMs` p50/p95/max | 3.8 / 15.6 / 152.7 | 35.3 / 438.2 / 1,202.3 | 1.6 / 4.6 / 4.6 |
| `needRareTopScore` p50 (bm25) | −4.9 | −9.7 | −4.8 |

- AND 질의는 일반어를 앞 3개(`GENERAL_LEX_TERM_CAP`)만 쓰므로 `needAtoms`는 대부분 3이다. 0~2는 프롬프트의 내용어가 2개 이하라는 뜻이다.
- 카나리의 truncated 7건은 모두 1.0.22다(그 버전의 탐침은 매번 예산을 다 썼다). 1.0.23 이후 카나리 truncated는 0이다.
- 대형 설치의 truncated 179건 중 145건은 `needAtoms == 0`이다. 탐침 전에 reader 잔여가 2초(`NEED_READER_RESERVE_SECONDS`) 밑으로 떨어진 긴 프롬프트이고(문자 수 p50 6,937), 대부분 Codex다(136건).
- **대형 설치에서 탐침이 예산을 넘는다.** 예산은 150ms인데 1.0.24~1.1.1의 p95가 251~613ms, 최대 1.2초다. 판정을 hook 임계 경로에 올리기 전에 M0에서 고친다(7절).

### 2.4 구간별 recall 결과와 코사인

탐침이 완료된 행을 내용어 수(원자 수)와 희소 원자 유무로 나눴다. "고코사인"은 최대 코사인 0.75 이상인 프롬프트 수, "selector 답"은 `selection == "selected"`(selector가 카드를 고름)인 행 수다.

| 구간 | 전체 | 비율 | served/empty/refused | 최대 코사인 p50 / p90 | 고코사인 | selector 답 |
|---|---|---|---|---|---|---|
| ① 원자 0 | 12 | 0.9% | 6/5/1 | 0.565 / 0.647 | 0/6 | 4 |
| ② 원자 ≤2, 전부 흔함(≥20) | 15 | 1.1% | 14/0/1 | 0.633 / 0.660 | 0/3 | 6 |
| ③ 원자 ≤2, 전부 미적중 | 23 | 1.7% | 20/2/1 | 0.573 / 0.640 | 0/19 | 3 |
| ④ 원자 ≤2, 미적중+흔함 | 6 | 0.4% | 6/0/0 | 0.657 / 0.701 | 0/5 | 0 |
| ⑤ 원자 ≤2, 희소 있음 | 16 | 1.2% | 16/0/0 | 0.592 / 0.650 | 0/7 | 6 |
| ⑥ 원자 ≥3, 전부 미적중 | 316 | 23.7% | 226/90/0 | 0.792 / 0.820 | 99/109 | 133 |
| ⑦ 원자 ≥3, 희소 없음 | 207 | 15.5% | 192/9/6 | 0.679 / 0.830 | 24/130 | 48 |
| ⑧ 원자 ≥3, 희소 있음 | 553 | 41.5% | 430/108/15 | 0.725 / 0.835 | 123/271 | 176 |
| ⑨ 탐침 truncated | 186 | 13.9% | 119/59/8 | 0.706 / 0.841 | 9/22 | 31 |

설치별로 보면 ①~④는 카나리 24건(4.3%), 대형 30건(3.9%)이다. ⑥은 카나리가 281건(50.4%), 대형이 35건(4.6%)이다.

해석:

- **`served`는 관련성 지표가 아니다.** semantic이 `complete`면 exact 검색이 하한 없이 상위 카드를 돌려주므로 거의 항상 served다. 로그에는 관련성 정답이 없어서, 놓친 카드 비율은 "건너뛰었다면 주입되지 않았을 카드"의 상한과 코사인·selector로 추정한다.
- **잡음 바닥은 약 0.55~0.66이다.** 내용어가 없는 ①(문자 수 p50 1)의 최대 코사인이 0.565 / 0.647이다. ①~⑤ 72건 가운데 고코사인은 0/40이다.
- **lexical 미적중은 검색 불필요가 아니다.** ⑥은 lexical 결과가 0건인데 최대 코사인 p50이 0.792이고 109건 중 99건이 고코사인이다. 카나리의 ⑥은 문자 수 400 안팎의 정형 프롬프트가 많다. `needAtomsHit == 0`만으로 건너뛰면 의미상 맞는 카드를 버린다.
- **희소 원자는 정확 일치 신호다.** ⑤는 코사인이 낮지만, 드문 식별자 한두 개로 찾는 질문("probe_terms 어디?")이 이 모양이다. lexical이 정확 일치를 찾으므로 검색한다.
- **원자 ≥3인 짧은 프롬프트도 잡음 바닥에 있다.** 원자 ≥3이고 40자 이하인 171건은 고코사인 0/126이다. lexical 개수만으로는 이들을 ⑦·⑧의 긴 질문과 구별할 수 없어 Phase 2의 대상이다(4.2절).

### 2.5 지연 구성

need 행 전체(1,334건)의 단계 중앙값과 p95(ms)다.

| 단계 | p50 | p95 |
|---|---|---|
| hook 전체 `ms` | 4,074 | 10,631 |
| `pinMs` | 226 | 3,789 |
| `lexicalMs` | 102 | 3,619 |
| `needProbeMs` | 8.4 | 188 |
| `queryEmbeddingMs` | 99 | 293 |
| `semanticMs` | 868 | 2,028 |
| `selectorMs` | 1,312 | 3,004 |

①~④(56건)에서 임베딩+semantic+selector 합의 중앙값은 403ms다(카나리 279ms, 대형 1,652ms). 이 구간의 hook 전체 p50은 1,380ms다. 임베딩 자체는 p50 99ms라서 절감의 대부분은 semantic과 selector에서 나온다.

### 2.6 수동 query와 후속 프롬프트 기준선

- 세션 없는 recall(수동 query)은 31건이다(카나리 14, 대형 2, 기타 15). 직전 10분 안에 같은 설치의 프롬프트 recall이 있었던 경우는 2건뿐이다.
- ①~④ 후보 중 세션이 있는 53건 뒤 10분 안에 수동 query가 온 경우는 3건(5.7%)이고, 모두 같은 수동 query 1건이다. 세 프롬프트는 provider 기동 실패로 `refused`였으므로 건너뛰기와 무관하다. 나머지 프롬프트 1,270건은 6건(0.5%)이다.
- 같은 세션의 다음 프롬프트가 120초 안에 오는 비율은 ①~④가 27/53(51%), 나머지가 307/1,270(24%)이다. 짧은 맞장구 뒤에 곧바로 다음 지시가 오는 대화 리듬이 원래 있으므로, "다음 프롬프트가 빨리 왔다"를 그대로 오탐 신호로 쓰면 안 된다(6절의 좁힌 정의를 쓴다).

## 3. 1.x 불변 목록과 호환성

[1.x 영속 계약](dev/contexts/release.md) 기준이다. **불변 판정은 "없음"이다.**

| 계약 | 판정 |
|---|---|
| `.memvane/settings.json` 허용 키 5개(`name`·`skipPaths`·`diagnostics`·`contextLearning`·`sharedLearning`) | 새 키를 추가하지 않는다. 사용자 전역 설정 `~/.config/memvane/search-need-settings.json`(`XDG_CONFIG_HOME` 지원)과 대시보드 **설정** 탭(`프롬프트 검색 게이트` 카드), `MEMVANE_SEARCH_NEED` 환경 변수로 모드를 정한다. |
| `stateFormat` 2, `layout.json`, store·journal DDL | 바꾸지 않는다. 판정은 기존 pin의 개수 읽기만 한다. |
| `hook_closures`(`tests/structure/v1-baseline.json`) | 규칙 모듈 `memvane/recall/domain/search_need.py`(순수 함수)는 `reader_dispatch`·`dry_run` 함수 본문에서 지연 import한다. `hook-classify`·`hook-serve`의 top-level closure는 늘지 않는다. |
| `events.jsonl` 기존 소비자 | `outcome` 값 집합(`served`/`empty`/`refused`)은 그대로다. 건너뛴 recall은 `outcome: "empty"`, `reason: "search_not_needed"`다. 새 필드는 추가만 한다. |
| 세션 기주입 기록(`edit-recall-sessions/`) | 건너뛴 recall은 주입이 없으므로 기록하지 않는다. 계약 밖 파생물이다. |
| Phase 2 모델 파일 | 학습 namespace의 파생물이다(없거나 깨지면 Phase 1 규칙만 쓴다). release.md의 "계약 밖의 파생물" 목록에 추가한다. |

새 `recall` 이벤트 필드:

| 필드 | 값 | 기록 시점 |
|---|---|---|
| `needMode` | `off`·`shadow`·`on` | 프롬프트 recall마다 |
| `needDecision` | `search`·`skip`·`shadow_skip`·`unavailable` | 판정을 계산했을 때. `unavailable`은 신호가 없거나 탐침이 실패했을 때 |
| `needRule` | 고정 코드(4.1절) | `needDecision`과 함께 |
| `needTerms` | `generalTerms` 길이(상한 전 내용어 수) | 신호를 계산했을 때 |
| `needSpan` | `keywordSpan`(`full`·`question`) | 신호를 계산했을 때 |
| `needScore`·`needModel` | Phase 2 점수(소수 3자리)와 모델 SHA 앞 8 hex | Phase 2 모델이 있을 때 |

소비자 대조:

- `memvane/diagnostics/event_summary.py`는 served가 아닌 recall의 `reason` 분포를 센다. 새 사유가 한 줄 더 보일 뿐이다.
- `memvane/diagnostics/slo.py`의 `_hook`은 `ms`로 hook 지연 백분위를 판정한다. 건너뛴 행이 섞이면 p50이 내려가 판정이 왜곡되므로 `needDecision == "skip"`인 행을 hook·stage·semantic·selector 줄에서 빼고 별도 `searchNeed` 줄로 센다(6절).
- `memvane/ui/recall_adapters.py`(대시보드 Recall 인스펙터)는 사유를 문자열로 표시한다. 사유 라벨 하나를 추가한다.
- `skills/logs/scripts/logs.py`는 `event_summary`·`slo`를 그대로 쓴다.
- 기존 `semantic` 필드에는 값 `skipped`가 추가된다. `slo._semantic`은 `SEMANTIC_USED`(`complete`·`partial`)만 사용으로 세므로, skip 행을 빼지 않아도 semantic 비율의 분모만 늘어난다. 그래서 위의 skip 행 제외를 semantic 줄에도 적용한다.
- 새 필드를 모르는 이전 1.x 버전의 `memvane:logs`는 새 사유를 다른 empty 사유처럼 센다.

### 3.1 kill-switch, 사용자 전역 설정과 모드

프롬프트 검색 게이트의 모드는 **`MEMVANE_SEARCH_NEED` 환경 변수 > `~/.config/memvane/search-need-settings.json` > 기본값 `on`** 우선순위로 결정한다(`memvane/recall/user_settings.py`).

- **사용자 전역 설정(`~/.config/memvane/search-need-settings.json`)**: 모든 프로젝트에 공통 적용된다. `XDG_CONFIG_HOME`이 절대 경로이면 그 아래 `memvane/search-need-settings.json`을 사용한다. 대시보드 **설정** 탭의 **프롬프트 검색 게이트** 카드(`GET /api/search-need-settings`, `POST /api/search-need-settings/mode`)에서 `on`·`shadow`·`off`를 선택해 저장할 수 있다. 파일이 없거나 형식이 틀리면 기본값 `on`을 사용한다.
- **프로세스별 환경 변수(`MEMVANE_SEARCH_NEED`)**: hook 프로세스가 읽으며(`MEMVANE_NEED_SIGNALS`와 같은 방식), 유효한 값(`on`·`shadow`·`off`)이 설정되면 전역 설정 파일보다 우선한다. 설정 파일과 state는 바꾸지 않는다.

| 값 | 동작 |
|---|---|
| `on` | 기본값. `skip`이면 검색을 건너뛴다. |
| `shadow` | 관측 모드. 판정을 계산해 `needDecision`(`search`/`shadow_skip`)을 남기고 검색은 그대로 한다. 결과·순서·주입이 `off`와 같다. |
| `off` | opt-out. 판정을 계산하지 않는다. 기존 동작과 같다. |
| 없음·그 밖의 값 | 저장된 사용자 설정(`search-need-settings.json`)을 따르며, 유효한 설정이 없으면 기본값 `on`을 사용한다. |

- `MEMVANE_NEED_SIGNALS=off`면 신호가 없으므로 판정은 항상 `search`이고 `needDecision`은 `unavailable`이다.
- 편집 recall은 모드와 무관하게 판정하지 않는다.
- 기본값이 `on`이므로 사용자는 대시보드 **설정** 탭의 **프롬프트 검색 게이트** 카드에서 모드를 바꾸거나, host 환경에 `MEMVANE_SEARCH_NEED=off`(또는 `shadow`)를 두어 프로세스 단위로 즉시 끄거나 관측 모드로 전환할 수 있다.

## 4. 단계적 아키텍처

### 4.1 Phase 1: lexical 색인 신호 게이트

#### 배치

판정은 pin 안에서 lexical AND 질의와 `_need_signals` 직후, **질의 임베딩·provider wake·semantic 검색·selector 이전**에 둔다. 건너뛰면 그 네 단계의 비용은 0이다.

1. `query_endpoint`가 완성된 질의 벡터 대신 `vector_source` 콜백을 받는다. 콜백은 `admit_query()`와 `approved_query_vector`를 호출자의 `ExitStack`에 들여 벡터를 만들고, 결과를 기억한다. `view_head_changed`로 `attempt()`가 다시 돌아도 임베딩은 한 번이다.
2. `attempt()` 순서는 pin → lexical(AND) → `_lexical_signals` → `_need_signals` → **판정** → (검색이면) `vector_source()` → `_atom_fallback` → semantic → 융합 → `card_locations`다. `_atom_fallback`은 질의 벡터 유무로 동작이 갈리므로 벡터를 받은 뒤에 둔다. 단일어 재시도는 AND 목록이 모두 비고 의미 목록이 없을 때 한 번 한다: 질의 벡터가 없으면 semantic 앞에서, 질의 벡터가 있는데 semantic이 `lexical_only`이거나 `deferred_*`면 semantic 뒤에서(`_unsearched_fallback`). `complete`·`partial`·`embedding_set_invalid`이거나 세션 제외가 질의를 비웠으면 넓히지 않는다. semantic 뒤의 재시도는 남은 마감이 없으면 건너뛰고, 도중에 마감에 걸리면 빈 목록을 그대로 둔다.
3. `skip`이면 `ReaderResult`에 빈 행과 `semantic_status = "skipped"`를 담아 돌려준다. `serve_schema3_recall`은 `_vector_off_fallback`(provider wake)과 `_serve_verified_rows`(selector)를 부르지 않고 `trace.final("search_not_needed")`로 빈 `RecallAnswer`를 돌려준다. stderr에는 아무것도 쓰지 않는다.
4. 판정 전에 끝나는 경로(`view_preparing`·`checkout_changed`·`selected_wiki_required`·설정 변경 거절)는 지금과 같다.

임베딩이 pin 안으로 들어오므로 pin을 쥔 시간이 임베딩 시간(p50 99ms, p95 293ms)만큼 늘어난다. pin은 view head를 고정할 뿐 sync 게시를 막지 않으며, 그동안 head가 바뀌면 기존 `view_head_changed` 재시도가 처리한다. pin 앞에서 별도로 탐침하는 안은 pin을 두 번 열어야 해서(`pinMs` p50 226ms, p95 3.8초) 채택하지 않는다.

#### 판정 규칙

규칙 모듈은 `memvane/recall/domain/search_need.py`의 순수 함수 `decide(signals, mode) -> (decision, rule)`다. 입력은 `build_lexical_terms`의 결과(`generalTerms`·`identifiers`·`epTerms`·`keywordSpan`), 질의 수, `_need_signals`의 개수, 프롬프트 문자 수다. 정규식이나 단어 목록은 새로 쓰지 않는다.

아래 조건을 **모두** 만족할 때만 `skip`이다. 하나라도 어기면 그 조건의 코드로 `search`다.

| 순서 | 조건 | 어길 때 `needRule` | 근거 |
|---|---|---|---|
| 1 | 프롬프트 recall이고 `MEMVANE_NEED_SIGNALS`가 `off`가 아니다 | (판정 안 함) | 비목표 |
| 2 | 탐침이 완료됐다(`needProbeTruncated` 거짓, 예외 없음) | `p1_probe_incomplete` | fail-open |
| 3 | `keywordSpan == "full"` | `p1_question_span` | 호스트 지시 + 단일 질문 형태는 키워드가 질문 부분에서만 나와, 긴 프롬프트도 내용어가 적어 보인다 |
| 4 | 프롬프트가 `SKIP_MAX_CHARS`(80자) 이하다 | `p1_long_prompt` | ①~④ 56건은 모두 32자 이하다. 긴 프롬프트는 semantic이 판단한다 |
| 5 | 구조적 식별자·EP 질의가 없다(`identifiers`·`epTerms`가 비었고 질의가 일반 AND 질의 하나뿐이다) | `p1_identifier` | 정확 일치 질의는 항상 검색한다 |
| 6 | 내용어가 `SKIP_MAX_TERMS`(2) 이하다(`len(generalTerms) ≤ 2`, 원자 수 ≤ 2) | `p1_terms` | ⑥~⑧은 고코사인이 많다 |
| 7 | 희소 원자가 없다(`needAtomsRare == 0`) | `p1_rare_term` | ⑤: 드문 용어는 정확 일치 후보다 |
| — | 모두 만족 | `p1_short_no_rare` → `skip`(`on`) / `shadow_skip`(`shadow`) | ①~④: 고코사인 0/33 |

조건 6과 7은 ①~④를 고르고, 조건 3~5는 실측에 직접 나타나지 않지만 같은 모양의 다른 프롬프트를 막는 방어 조건이다. 임계값은 `search_need.py`의 상수로 두고 바꿀 때는 2.4절 표를 새 로그로 다시 만든다.

**기대치.** 2절 데이터에 적용하면 1,334건 중 56건(4.2%)을 건너뛴다. 카나리 24건(4.3%), 대형 30건(3.9%)이다. 이 56건 중 served 46건(카드 136장)이 주입되지 않는다. 이 카드들의 최대 코사인은 모두 0.75 미만(0/33)이고, selector는 13건에서 카드를 골랐다. selector 답 13건은 오탐 상한으로 보고 shadow에서 관측한다(6절).

#### dry run과 Query Playground

- `api.dry_run_recall`에 인자 `search_need`를 추가한다. 기본값은 `"observe"`로, 판정을 계산해 결과에 담고 4단계는 끝까지 실행한다. 그래서 Playground가 "건너뛰었을 프롬프트"와 그때 버려졌을 카드를 함께 보여 준다. `"apply"`면 `skip`일 때 거기서 멈추고 `outcome: "empty"`, `reason: "search_not_needed"`를 돌려준다.
- `DryRunRecallResult`에 `search_need` 필드(JSON `searchNeed`)를 추가한다: `{mode, decision, rule, terms, span, atoms, hit, rare, truncated, probeMs, score}`. 용어 문자열은 담지 않는다.
- dry run은 환경 변수 모드를 읽지 않는다. 결과의 `mode`는 호출 인자(`observe`/`apply`)다.
- 대시보드 Query Playground는 Lexical 단계 앞에 "프롬프트 검색 게이트" 줄을 두고 결정·규칙 코드·개수를 보인다. `skip`이면 "이 프롬프트는 검색을 건너뜀(규칙 `p1_short_no_rare`)"과 함께 아래 단계를 흐리게 표시한다. Recall 인스펙터는 이벤트의 `needDecision`·`needRule`을 같은 라벨로 보인다.

### 4.2 Phase 2: 질의 임베딩 위의 경량 분류기

#### 왜 필요한가

Phase 1은 내용어가 2개 이하인 프롬프트만 본다. 원자 ≥3이고 40자 이하인 짧은 지시 171건(12.8%)은 고코사인 0/126이지만 lexical 개수로는 긴 질문과 구별되지 않는다. 임베딩은 p50 99ms로 싸고 semantic+selector가 비용의 대부분이므로, 임베딩 **뒤**·semantic **앞**에서 판정해도 절감 대부분을 얻는다.

#### 배치와 모델

- 위치: `vector_source()`가 벡터를 돌려준 직후, `search_exact` 이전. Phase 1이 `search`로 판정한 프롬프트에만 적용한다.
- 입력: 첫 창의 질의 벡터와 Phase 1 신호(`needTerms`·원자 수·적중·희소 수·`needRareTopScore`·문자 수 구간). 긴 프롬프트(`queryChunksRequested > 1`)와 `keywordSpan == "question"`은 판정하지 않고 검색한다.
- 모델: 로지스틱 회귀 하나(가중치 = 차원 수 + 신호 수, JSON). hook은 표준 라이브러리 내적만 쓰며 새 프로세스·모델 로드가 없다. 점수 `needScore`가 임계 τ 미만이면 `skip`이고 `needRule`은 `p2_model`이다.
- 학습: learning 도메인의 유지보수 작업(hook 밖)이 설치별로 학습한다. teacher는 쓰지 않는다. 기존 학습 admission과 자원 제한을 따른다.

#### 약한 라벨

| 라벨 | 출처 |
|---|---|
| 필요(양성) | 프롬프트 recall이 주입한 카드를 같은 세션의 다음 편집 recall 창(세션 기록의 `WINDOW` 20회) 안에서 편집 selector가 다시 고른 경우. 건너뛴 직후 같은 설치에 수동 query가 온 경우. 최대 코사인 ≥ 0.75 |
| 불필요(음성) | 최대 코사인이 잡음 바닥(설치별 ① 구간 p90) 미만이고, selector가 0장을 골랐거나 이어지는 편집 창에서 주입 카드가 한 번도 다시 선택되지 않은 경우 |
| 제외 | refused, truncated, deferred, 긴 프롬프트 |

표본은 질의 벡터(float, 프롬프트 원문 없음)와 수치 신호만 학습 namespace에 저장하고 1,800행을 순환 보존한다. 질의 벡터 저장은 [개인정보 문서](privacy.md)에 추가한다.

#### 활성화와 롤백

- 설치별 상태 기계: `absent` → `shadow`(모델이 있어도 `shadow_skip`만 기록) → `on`.
- `shadow` → `on` 승격 조건(모두): 라벨 표본 200건 이상, 보류 검증에서 양성 재현율 98% 이상을 유지하는 τ에서 Phase 1 대비 skip 비율 +5%p 이상, shadow 7일 동안 `shadow_skip` 행 중 고코사인 비율 2% 이하.
- 자동 롤백: `on`에서 6절의 오탐 대리 지표가 기준을 넘으면 그 설치는 `shadow`로 돌아가고 Phase 1 규칙만 적용한다. 모델 파일이 없거나 깨지면 Phase 1이다. `MEMVANE_SEARCH_NEED=off`는 두 단계를 모두 끈다.
- 모델을 바꿀 때마다 `needModel`이 바뀌므로 SLO 줄을 모델별로 나눠 볼 수 있다.

## 5. 실패 모드와 경계 조건

| 상황 | 판정 | 결과 |
|---|---|---|
| cold view(`view_preparing`), 처음 보는 worktree | 판정 전 종료 | 기존과 같이 빈 답 + sync wake |
| `initial_build_preview` route | 판정 안 함 | 기존 빈 답 |
| 위키가 비었음(카드 0장) | 내용어 ≤2면 `skip`, 아니면 `search` | 어느 쪽이든 빈 결과. `skip`이면 provider wake·selector 비용만 사라진다 |
| `selected_wiki_required`·설정 변경 | 판정 전 거절 | 기존 거절 |
| 탐침 truncated(잔여 < 2초) | `search`(`p1_probe_incomplete`) | 기존 검색, deadline 경로 그대로 |
| 탐침 예외 | `search`(`p1_probe_incomplete`) | 기존 검색 |
| 탐침이 예산을 넘겼지만 완료 | 규칙대로 판정 | `needProbeMs`로 관측. 넘는 원인은 M0에서 고친다 |
| hook deadline 부족(`deferred_deadline`) | 탐침이 truncated면 `search` | 기존 lexical 응답 |
| 연결 worktree view(`degraded: worktree`) | 자기 view pin의 개수로 판정 | 같은 규칙. view가 cold면 판정 전 종료 |
| 긴 프롬프트(창 최대 4개) | `p1_long_prompt`·`p1_terms`로 `search` | Phase 2도 판정하지 않음 |
| 호스트 지시 + 단일 질문(`keywordSpan == "question"`) | `search`(`p1_question_span`) | 기존 검색 |
| 구조적 식별자·EP 용어 | `search`(`p1_identifier`) | 기존 검색 |
| 편집 recall(`edit_recall() is not None`) | 판정 안 함 | 기존 검색 |
| `MEMVANE_NEED_SIGNALS=off` | `unavailable` → 검색 | 기존 검색 |
| `MEMVANE_SEARCH_NEED=off` (또는 설정 `off`) | 판정 안 함 | 기존 검색 |
| `MEMVANE_SEARCH_NEED=shadow` (또는 설정 `shadow`, 관측 모드) | 계산·기록만 | 결과·순서·주입이 `off`와 같다 |
| 기본 모드 `on` (설정·환경 변수 없음 또는 `on`) | 규칙 판정 후 `skip`이면 검색 생략 | `outcome: "empty"`, `reason: "search_not_needed"`, provider wake·카드 Selector 생략 |
| provider 미기동·terminal 실패 | 판정은 provider보다 먼저 | `skip`이면 provider wake를 내지 않는다. 다음 검색 프롬프트가 wake한다 |
| 세션 기주입 카드 제외 | 탐침은 세션 제외를 적용하지 않는다 | 원자 개수는 세션 상태와 무관하다 |
| `view_head_changed` 재시도 | 새 pin에서 다시 판정 | 임베딩은 콜백이 기억해 한 번만 |
| dry run | `observe`면 계산만, `apply`면 적용 | 이벤트·stderr·wake 없음 |
| Hermes(`pre_llm_call`에 cwd 없음) | recall 자체가 없음 | 변화 없음 |
| `QMD_SANDBOX`·`QMD_SETUP_GUARD_FIXTURE` | 기존 규칙 | 변화 없음 |

## 6. 관측·SLO·합격 기준

### 6.1 SLO 줄

[진단 README](../memvane/diagnostics/README.md)의 `slo_lines`에 `searchNeed` 줄을 추가한다. 기존 hook·stage·semantic·selector 줄은 `needDecision == "skip"` 행을 뺀다(같은 무게의 비교를 유지한다).

| 값 | 정의 |
|---|---|
| `n` | 판정을 계산한 프롬프트 recall 수 |
| `skipRate` / `shadowSkipRate` | `skip` / `shadow_skip` 비율 |
| `skipMsP50` / `skipMsP95` | `skip` 행의 hook `ms` |
| `savedMsP50` | `shadow_skip` 행의 `queryEmbeddingMs + semanticMs + selectorMs + locationsMs` 중앙값(실제로 건너뛰었다면 아꼈을 시간) |
| `shadowHighCosine` | `shadow_skip` 행 중 최대 코사인 ≥ 0.75 비율 |
| `shadowSelectorAnswered` | `shadow_skip` 행 중 selector가 카드를 고른 비율 |
| `manualAfterSkip` | `skip`(또는 `shadow_skip`) 뒤 10분 안에 같은 설치에서 온 세션 없는 recall 비율. 기준선은 판정이 `search`인 행의 같은 비율 |
| `reaskAfterSkip` | `skip` 뒤 120초 안의 같은 세션 다음 프롬프트가 `search`로 판정되고 희소 원자 ≥1 또는 최대 코사인 ≥ 0.75로 served된 비율. 기준선은 shadow 기간의 `shadow_skip` 행 |

`FLOOR`(20) 미만이면 기존 줄처럼 판정하지 않고 건수만 보인다.

### 6.2 합격 기준(live)

**shadow(관측 모드) 7일 기준**(`on` 동작 검증 및 회귀 기준선):

- 카나리·대형 각각 `shadow_skip` 20건 이상.
- `shadowHighCosine` ≤ 2%.
- `shadowSelectorAnswered`를 기록하고 표본을 사람이 검토한다(2절 데이터에서는 23%. 잡음 카드에도 카드 Selector가 답하는지 확인하는 항목이며, 이것만으로 전환을 막지는 않는다).
- shadow 행의 결과·순서·주입이 `off`와 같다(회귀 시험으로 고정).

**on(M0+M1 기본값) 7일 기준:**

- `skipRate` 3% 이상(카나리·대형 각각).
- `manualAfterSkip` ≤ 기준선 + 1%p.
- `reaskAfterSkip` ≤ shadow 기준선 + 5%p.
- `skipMsP50` ≤ 700ms, `skipMsP95` ≤ 1,200ms(`HOOK['withoutSelector']` 목표).
- 건너뛰지 않은 행의 hook p50·p95가 shadow 기간보다 나빠지지 않는다(pin 안 임베딩의 영향 확인).

어느 하나라도 어기면 기본값을 `shadow`로 되돌리거나 사용자가 `search-need-settings.json`·`MEMVANE_SEARCH_NEED`로 `shadow`·`off`를 선택한다.

## 7. 구현 마일스톤과 리뷰

### 7.1 마일스톤

**M0 — shadow 관측(동작 변화 없음).**

- 대형 설치의 탐침 예산 초과 원인을 찾아 고친다(`store.probe_terms`의 deadline 확인 간격). 합격: 대형 fixture에서 `needProbeMs`가 예산을 넘는 행 수가 0(벽시계 단정 대신 진행 handler 호출 수·답한 원자 수로 단정).
- `search_need.decide` 순수 함수와 상수.
- `reader_dispatch._need_signals` 뒤에서 판정을 계산해 `needMode`·`needDecision`·`needRule`·`needTerms`·`needSpan`을 남긴다.
- `dry_run_recall(search_need="observe")`와 `DryRunRecallResult.search_need`, 대시보드 표시.
- `slo.py`(`search_need_slo.py`)의 `searchNeed` 줄과 skip 행 제외, `event_summary`·logs 표시.

**M1 — Phase 1 적용(기본 모드 `on`).**

- `query_endpoint`의 `vector_source` 콜백, pin 안 임베딩, 재시도 시 기억, `admit_query` 이동.
- `skip` 경로: 빈 `ReaderResult`, provider wake·카드 Selector 생략, `search_not_needed`.
- 사용자 전역 설정 `~/.config/memvane/search-need-settings.json`(`XDG_CONFIG_HOME` 지원, 기본값 `on`), 대시보드 **설정** 탭 `프롬프트 검색 게이트` 카드, `MEMVANE_SEARCH_NEED` 우선순위 적용(`shadow`는 관측 모드, `off`는 opt-out).

**M2 — Phase 2.**

- learning 쪽 약한 라벨 수집·학습·모델 파일, 설치별 상태 기계와 자동 롤백.
- hook 쪽 점수 계산(지연 import, 순수 내적), `needScore`·`needModel`.
- release.md 파생물 목록과 privacy.md 갱신.

### 7.2 소유권 분할(워커 레인)

같은 파일을 두 레인이 동시에 고치지 않는다. 각 레인은 worktree를 따로 쓴다.

| 레인 | 소유 파일 | 완료 조건 | 금지 |
|---|---|---|---|
| A 규칙 | `memvane/recall/domain/search_need.py`와 그 시험 | 4.1절 표의 각 행이 시험 하나. 입력은 실제 `build_lexical_terms`·`_hybrid_fts_queries` 출력 | I/O·정규식 추가 |
| B 탐침 | `memvane/store/` 안 `probe_terms` 구현과 시험 | 예산 초과 0, 답 모양 불변 | store DDL 변경 |
| C 진단 | `memvane/diagnostics/slo.py`·`event_summary.py`와 시험 | 실제 `host_response` trace writer가 쓴 행으로 판정 | 기존 줄의 키 삭제 |
| D dry run·UI | `memvane/recall/dry_run.py`, `memvane/recall/types.py`의 `DryRunRecallResult`, `memvane/ui/recall_adapters.py`, 대시보드 Playground 화면 | `observe`·`apply` 시험, 무오염 시험 유지 | 이벤트·wake 쓰기 |
| E 통합(M1) | `memvane/recall/reader_dispatch.py`, `memvane/recall/selected_recall.py` | 7.3절 시험 | A~D 파일 수정 |

A·B·C·D는 서로 다른 파일이라 병행할 수 있다. E는 A가 머지된 뒤 시작한다. 주 에이전트는 각 레인 결과를 직접 재현하고 통합·가드 검증을 맡는다. 함수·시그니처를 바꾸기 전에 CodeGraphContext로 `query_endpoint`·`approved_query_vector`·`_need_signals`·`dry_run_recall`·`DryRunRecallResult`의 제품 호출부와 시험 호출부를 나눠 적는다.

### 7.3 시험 계획

벽시계 대신 개수·상태로 단정한다.

- 편집 recall은 어떤 모드에서도 `needDecision`이 없다.
- `shadow`의 rows·순서·주입 카드가 `off`와 같다(같은 fixture, 같은 프롬프트 묶음).
- `on` + 짧은 무희소 프롬프트: provider 질의 호출 0회, `admit_query` 0회, selector 호출 0회, provider wake 0회, 세션 기록 쓰기 0회, `reason == "search_not_needed"`.
- truncated·탐침 예외·`MEMVANE_NEED_SIGNALS=off`·식별자·EP·`keywordSpan == "question"`·81자 이상은 모두 검색하고 해당 `needRule`을 남긴다.
- `view_head_changed` 재시도에서 provider 질의 호출이 1회다.
- `view_preparing`에서는 판정 필드가 없다.
- dry run `observe`는 4단계를 모두 담고 `searchNeed.decision`을 보인다. `apply`는 `skip`에서 멈춘다. 두 경우 모두 이벤트·stderr·wake가 없다.
- `slo` 시험은 실제 writer가 쓴 `skip`·`shadow_skip`·`search` 행을 섞어 hook 줄에서 `skip` 행이 빠지는지 센다.
- `/usr/bin/python3`(3.9) import, `v1_guard.py --strict`(G6 `hook_closures` 포함).

### 7.4 독립 리뷰 체크리스트

- [ ] 판정이 `skip`이 되는 모든 경로가 4.1절 표의 7개 조건을 모두 통과하는가. 조건 하나라도 계산 실패하면 `search`인가.
- [ ] 편집 recall에서 판정 코드가 실행되지 않는가(`edit_recall()` 확인이 판정보다 먼저인가).
- [ ] `shadow`가 결과·순서·주입·세션 기록·provider wake를 바꾸지 않는가.
- [ ] `vector_source` 이동 뒤에도 `_vector_proof`의 deadline·proof 대조, `_approved_vectors` 바인딩, `selected_provider_identity_transition` 거절이 그대로인가.
- [ ] 임베딩이 pin 안으로 들어와 생기는 재시도·deadline 변화가 `deferred_deadline`·`reader_snapshot_deadline` 경로와 맞는가.
- [ ] `skip`에서 provider owner wake·sync wake·learning capture·세션 기록이 모두 없는가.
- [ ] `hook_closures`가 늘지 않았는가(지연 import), 3.9에서 import되는가.
- [ ] 새 이벤트 필드에 용어·프롬프트 문자열이 없는가.
- [ ] SLO의 기존 줄에서 `skip` 행이 빠지고 `searchNeed` 줄이 실제 writer 행으로 시험되는가.
- [ ] dry run이 환경 변수 모드에 영향받지 않는가.
- [ ] Phase 2: 모델 부재·손상·차원 불일치에서 Phase 1로 떨어지는가. 학습이 hook 안에서 돌지 않는가. 저장 표본에 원문이 없는가.
