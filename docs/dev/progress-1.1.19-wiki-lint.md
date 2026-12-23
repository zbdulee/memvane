# 1.1.19 위키 결정적 lint

로드맵 「위키 결정적 lint」의 설계다. `related` 해석 규칙과 결과 저장 위치는 2026-12-23 사용자 결정이다.

## 요약

lifecycle 자식이 lifecycle run 뒤, dedup scan 앞에서 위키의 카드를 읽어 개수를 센다: 대상이 없는 `related`, 대상이 여럿인 `related`, 식별자 중복 쌍, 읽을 수 없는 카드. 결과와 커서는 `<scan-state>/<project key>-wiki-lint.json`에 둔다. 이벤트 로그와 Overview는 같은 값을 보여 준다. 유료 호출은 0건이고 카드는 쓰지 않는다.

## 집계 단위

### 카드 집합

- 대상 파일은 lifecycle 도메인의 `card_paths`가 내는 파일이다. wiki root 아래의 정규 `.md` 파일이며 symlink, dot 경로, 루트의 meta page를 뺀다. 상한은 없다.
- 삭제된 카드(`retired-wiki/` 보관본)는 wiki root 밖이라 집합에 없다.
- **읽을 수 없는 카드**: 파일 읽기가 `OSError`로 실패하거나, 대시보드와 같은 파싱(`utf-8` `replace` decode, `normalize_newlines`, `parse_frontmatter`)이 `ok=False`인 카드다. frontmatter 없음, 닫히지 않음, 지원하지 않는 줄(중첩 매핑·들여쓰기), 중복 키, BOM이 여기에 든다. 앞 256KB만 읽고, frontmatter가 그 안에서 닫히지 않으면 읽을 수 없는 카드다. 나열 뒤 사라진 파일(`FileNotFoundError`)은 집합에서 뺀다.
- **산 카드**: 읽을 수 있고 `status`가 `discarded`·`superseded`가 아닌 카드다(dedup scan의 제외 상태와 같다).

| 개수 | 세는 주체 | 대상 |
|---|---|---|
| `missingRelated` | 산 카드의 `related` 항목 | 모든 카드 파일 |
| `ambiguousRelated` | 산 카드의 `related` 항목 | 모든 카드 파일 |
| `duplicatePairs` | 산 카드끼리의 쌍 | 산 카드 |
| `unreadable` | 읽을 수 없는 카드 | 모든 카드 파일 |

### `related` 해석 (공용 규칙)

규칙은 `memvane/wiki/card/types.py`의 `related_values`·`RelatedResolver` 하나이고 대시보드 위키 상세와 lint가 함께 쓴다.

1. 정리: `strip`, `[[ ]]`와 `|label` 제거, `.memvane/wiki/` 접두 제거. 빈 값은 항목이 아니다.
2. 해석 순서. 앞 단계에서 끝나면 뒤 단계를 보지 않는다.
   1. rel 일치
   2. `이름.md` 일치
   3. `canonicalKey` 일치: `normalize_identity`가 같은 **산 카드**만 본다. 하나면 그 카드, 둘 이상이면 「대상이 여럿」으로 끝낸다. slug 비교는 쓰지 않는다(`C#` 카드만 있을 때 `C++`가 그 카드로 열리지 않고, slug만 겹치는 다른 카드가 정확한 키를 「여럿」으로 만들지 않는다). `discarded` 카드의 키는 보지 않는다.
   4. stem 일치: 마지막 경로 조각에서 `.md`를 뺀 값이다. 모든 카드 파일을 본다. 하나면 그 카드, 둘 이상이면 「대상이 여럿」이다.
3. rel 두 단계는 카드 endpoint(`read_card_below`)처럼 첫 경로 조각이 wiki collection 이름이면 그 조각을 뗀 값도 본다. 원래 값이 먼저다. collection 이름은 대시보드가 `target['wikiCollections']`, lint가 선택 route의 `collections`에서 얻는다.
4. 어느 단계도 후보가 없으면 **대상 없음**이다. 대상 없음과 대상이 여럿인 항목은 따로 센다. 다음 항목은 대상 없는 링크만 지운다.

- 폴더가 틀린 경로와 경로 모양의 키(`auth/token` → `token.md`)는 stem 단계로 열린다. 화면이 여는 규칙 그대로다.
- `canonicalKey`가 `discarded` 카드에만 있고 stem도 없으면 대상 없음이다.
- 세는 단위는 (산 카드, 정리한 값)이다. 한 카드 안의 같은 값은 한 번 센다.
- 자기 자신으로 해석되거나, stem·rel로 `discarded` 카드·읽을 수 없는 카드에 닿는 항목은 대상이 있으므로 세지 않는다.

slug 형태로만 키가 맞는 항목은 설치된 위키 10곳의 산 카드 `related` 23,855건 중 1건(0.004%)이다.

실제 위키 두 곳의 개수 측정:

| `related` 항목 | rel·stem만으로 안 열림 | 그중 유일한 `canonicalKey` 일치 |
|---|---|---|
| 1,288 | 1,259 | 1,035 |
| 17,290 | 17,045 | 14,222 |

writer(`wiki_compile.clean_related`)가 `related`에 형제 카드의 `canonicalKey`를 쓰고 파일 이름은 `title`의 slug라, `canonicalKey` 단계가 없으면 개수가 링크 상태를 말해 주지 않는다.

### 대시보드 위키 상세

- 서버는 전체 카드 집합으로 해석해 `related: [{name, rel|null}]`을 낸다. 화면은 `rel`만 쓰고, `null`이면 링크 없는 배지다. `WikiPage.tsx`의 `relatedRel`(목록 200장 안에서 다시 해석)은 없앤다. 목록이 걸러진 상태에서 다른 카드가 열리거나 여럿인 이름이 열리는 일이 없다.
- `canonicalKey`와 산 카드 여부는 기존 메모리 캐시(`wiki_card_digest`)에 둔다. 전체 digest(`_card_digest`)가 `identity`를 담고, `CardDigests.full(field='identity')`는 캐시에 `identity`가 없는 카드만 읽어 frontmatter만 파싱한다(토큰 추정 없음). identity를 담은 항목은 `quick`을 함께 담아 목록의 `head` 조회가 그대로 쓴다. 한도 때문에 `head`로 줄인 항목에도 `identity`를 남긴다.
- 빈 캐시에서 시작한 목록이 상세보다 늦게 `commit`하면 한도 뒤 카드의 `identity`가 빠지고, 다음 해석이 그 카드를 다시 읽는다. 결과는 같고 비용만 든다. 항목을 합치는 코드는 ui 도메인의 구조 한도(8,000줄)에 들어가지 않는다.
- 해석은 `related`가 있는 카드를 열 때만 한다. 서버 수명의 첫 해석은 전 카드를 한 번 읽고(10,000장 Python 3.9 1.6초, 3.13 2.3–2.9초), 이후는 `lstat`만 한다. 전체 digest를 만들면 3.5–6초라 가벼운 경로를 둔다.
- 대시보드는 카드 20,000장(`CARD_SCAN_LIMIT`)까지만 나열한다. 그보다 큰 위키에서는 lint의 대상 집합이 더 넓다.
- 본문의 `[[링크]]`(`SafeMarkdown`의 `resolveCard`)는 이 항목이 바꾸지 않는다.

### 식별자 중복 쌍

- 카드의 식별자는 `canonicalKey`와 `aliases`다. `title`은 로드맵 범위 밖이라 뺀다.
- 값의 추출과 정규화는 `identity_values_from_meta({'canonicalKey': …, 'aliases': …})`와 `identity_keys`다. 한 카드의 `canonicalKey`와 다른 카드의 alias가 같아도 쌍이다.
- slug 형태는 문장 부호를 지운다. `C++`와 `C#`은 둘 다 `c`, `.env`와 `env`는 둘 다 `env`라 같은 식별자가 된다. compile의 식별자 판정과 같은 규칙이고 쌍 집계에만 쓴다. `related` 해석은 slug를 쓰지 않는다.
- 쌍은 순서 없는 두 카드다. 키를 여러 개 공유해도 한 번 센다.
- 쌍을 나열하지 않는다. 카드를 rel 순서의 번호로 두고, 구성원이 둘 이상인 키마다 구성원 bitmask(정수)를 만든다. 카드마다 자기 키의 mask를 OR한 뒤 자기 번호보다 큰 bit 수를 더한다. 10,000장이 alias 하나를 공유해 쌍이 49,995,000개인 입력도 0.1초 안에 센다.
- dedup의 `distinct` 억제 기록과 잇지 않는다.

### 문자열

frontmatter의 `"\ud800"` 같은 값은 짝 없는 surrogate가 되어 UTF-8 쓰기가 실패한다. `related` 값, 식별자, 커서의 rel은 `encode('utf-8', 'backslashreplace')`를 거쳐 저장하고 비교한다.

## 실행

### 위치

`wiki_lifecycle.main`은 `wiki_lint.after_run(cwd, result, started)`를 부르고, 그다음 dedup scan을 부른다. `after_run`은 `run`이 `route == 'selected'`를 냈거나 예외로 끝났을 때(`result` 없음) `wiki_lint.run(cwd, started)`를 부른다. `started`는 `main` 시작 시각이다.

`wiki_lint.run`은 다음이면 기록을 건드리지 않고 끝난다.

- **꺼짐**: `indexing`이 아님, `compile.sourceScan.enabled=false`, wiki root가 없거나 symlink이거나 디렉터리가 아님.
- 선택 route가 없거나 쓸 수 없음(linked worktree 포함).

git 작업 중인 run은 `route`를 내지 않아 lint를 부르지 않는다. 대량 삭제 가드가 걸린 run에서는 돈다. `dry_run`과 hook 경로는 lint를 부르지 않는다.

### 시간 예산

- 마감은 `min(지금 + LINT_SECONDS, started + LIFECYCLE_SECONDS − LINT_RESERVE_SECONDS)`다. `LINT_SECONDS = 20`, `LINT_RESERVE_SECONDS = 70`(dedup 60초와 여유 10초)이며 `lifecycle/types.py`에 둔다.
- lifecycle run의 180초는 협조적 마감이라 넘을 수 있고 결과 JSON은 dedup 뒤에 출력된다. 남은 시간이 없으면 카드를 읽지 않고 `reason: lint_no_time`만 남긴다.
- 한계: lifecycle run이 매번 230초를 넘는 위키는 lint가 완주하지 못한다. 화면에는 이전 결과와 「점검 중단」이 남는다.

### 입력이 같으면 건너뛴다

큰 위키의 lifecycle 요청은 창(300장)마다 다시 돌아 10,000장에서 약 34회 실행된다. 결과에 입력 지문 `[wiki collection 이름, census_progress.wiki_token(wiki_root, pages)]`과 읽기 오류 카드의 rel 목록(`errors`)을 함께 저장한다. 다음이 모두 맞으면 건너뛴다.

- 규칙 `version`과 지문이 같다.
- 완주 결과가 있고 `partial`과 `reason`이 없다.
- `errors`의 카드가 지금도 모두 읽기에 실패한다(그 카드만 열어 본다). 하나라도 읽히면 다시 센다.

건너뛰면 `checkedAt`만 새 시각으로 쓰고 이벤트는 남기지 않는다. 화면이 보여 주는 점검 시각이 `checkedAt`이라, 자식이 계속 강제 종료되어 lint에 닿지 못하는 위키는 시각이 멈춰 정상 위키와 구분된다. 건너뛰기 판정은 남은 시간 확인보다 먼저다. 지문은 카드를 읽기 전에 만든다. 읽는 중의 변경은 다음 실행에서 지문이 달라져 다시 센다.

### 커서: 카드별 사실 캐시

측정(합성 10,000장, warm cache, 나열 + stat + 읽기 + 파싱 + 식별자 + 쌍):

| 입력 | Python 3.9.6 | Python 3.13.12 |
|---|---|---|
| 카드당 4KB | 1.6초 | 1.2초 |
| 카드당 32KB | 1.4초 | 1.2초 |
| alias 하나를 전 카드가 공유(4KB) | 1.2초 | 1.3초 |

커서 캐시 JSON은 3.2–3.3MB다. 대개 한 번에 끝나지만 로드맵이 시간 예산·커서와 「끊겼다 재개한 완주 = 한 번에 돈 결과」를 요구하고 cold cache는 재지 않았으므로 커서를 둔다.

- 순회마다 카드를 다시 나열한다. 카드마다 stamp `[ino, mode, size, mtime_ns, ctime_ns]`를 먼저 뜨고, 저장된 사실의 stamp가 같으면 재사용하고 아니면 읽는다. `st_dev`는 넣지 않는다.
- 사실은 카드 바이트만의 함수다: `[stamp, readable, live, canonicalKey(normalize_identity), identityKeys, related]`. 해석과 쌍은 저장하지 않고 완주 때 전체 집합에서 계산한다.
- 읽기가 `OSError`인 카드의 사실은 저장하지 않는다. 「회차마다 캐시에 없는 카드를 적어도 1장」에는 성공한 읽기만 센다. 마감 뒤에도 성공한 읽기가 없으면 계속 시도하고, 성공한 읽기가 하나 생긴 뒤에는 새로 읽지 않는다. 같은 입력은 유한한 회차에 완주한다.
- 마감이 지나도 나열의 끝까지 돌아 stamp가 맞는 사실을 모두 남긴다.
- 모든 카드를 재사용했거나 읽기를 시도한 순회만 개수를 낸다. 완주하면 `partial`을 버린다.
- 디렉터리 나열이나 `lstat` 오류(`FileNotFoundError` 제외)가 있으면 개수를 내지 않고 이전 결과와 `partial`을 남긴 채 `reason: wiki_listing_failed`를 기록한다. `card_paths`에 `onerror` 인자를 더한다.

재개 사이에 바뀐 카드는 stamp가 달라 다시 읽고, 삭제된 카드는 나열에 없어 빠지고, 새 카드는 읽는다. 완주 결과는 마지막 순회가 본 디스크 상태를 한 번에 돈 결과와 같다.

끊긴 lint는 다음 lifecycle 요청(SessionStart, 편집, 성공한 Bash)의 run에서 이어 간다. 전용 wake를 더하지 않는다.

## 저장

`<scan-state>/<project key>-wiki-lint.json`. writer는 `wiki_lint` 하나다. lifecycle 상태 파일의 `refreshed`·`cursor`·`incomplete`(유료 재등록을 막는 기록)는 건드리지 않는다. 프로젝트 정리 경로는 scan-state를 지우지 않으므로 이 파일은 다른 scan-state 파일처럼 남는다.

```json
{"version": 1,
 "input": [["wiki"], "<wiki token>"],
 "result": {"missingRelated": 0, "ambiguousRelated": 0, "duplicatePairs": 0, "unreadable": 0,
            "cardCount": 0},
 "errors": ["concepts/locked.md"],
 "checkedAt": "<ISO-8601 UTC>",
 "partial": {"concepts/a.md": [[1, 33188, 10, 1, 1], true, true, "a", ["a"], []]},
 "reason": "lint_deadline"}
```

- `result`는 마지막 완주 결과, `input`은 그 결과의 지문, `errors`는 그 완주에서 읽지 못한 카드다.
- `checkedAt`은 결과가 디스크와 맞음을 마지막으로 확인한 시각이다. 완주와 건너뛰기가 쓴다.
- `reason`은 마지막 시도가 완주하지 못한 사유다: `lint_deadline`, `lint_no_time`, `wiki_listing_failed`, `lint_failed`.
- `version`은 사실 추출과 해석 규칙의 버전이다. 다르거나 모양이 틀리면 버리고 처음부터 돈다.
- lint의 예외는 lifecycle 로그에 남긴다. 이전 결과를 두고 저장한 `partial`은 버린 채 `reason: lint_failed`를 써서, 틀린 사실 하나가 이후의 모든 회차를 막지 않는다. exit code와 stdout을 바꾸지 않으며 dedup scan은 계속 돈다.

## 표시

### 이벤트

완주한 순회는 `wiki.lint`(`outcome: completed`, `missingRelated`, `ambiguousRelated`, `duplicatePairs`, `unreadable`, `cardCount`, `ms`)를 남긴 **뒤** 같은 dict로 상태를 쓴다. 이벤트 쓰기는 best-effort라 실패하면 다시 시도하지 않는다(로그 행). 끊긴 회차는 `outcome: interrupted`와 `reason`만 남긴다. 건너뛴 회차는 이벤트가 없다. route decision은 `wiki_selected_laya.selected(root)`에서 얻는다. 경로·제목·식별자는 싣지 않는다. 이벤트 이름이 `wiki`가 아니어서 `wiki_tail`(추출 프롬프트)에 들어가지 않는다.

상태 쓰기가 실패하면 다음과 같다.

| 실패 | 기록 | 이벤트와 Overview |
|---|---|---|
| 첫 쓰기(완주 결과)만 실패, `lint_failed` 쓰기는 성공 | 이전 결과 + `reason: lint_failed` | 이벤트는 새 값, Overview는 이전 값과 「점검 중단」 |
| 두 쓰기 모두 실패 | 그대로 | 이벤트는 새 값, Overview는 이전 값 |

불일치는 다음에 상태 쓰기가 성공하는 lint까지 이어진다. 그 실행은 다시 세고 같은 값의 `completed` 이벤트를 한 번 더 남긴다.

### Overview

`overview`의 `decision is not None` 블록 안에서만 `main_node['wikiLint']`를 채운다. 증명되지 않은 노드에는 필드가 없다. `lint_summary`는 읽을 때마다 「꺼짐」 조건을 확인한다. `lint_summary`가 예외를 내면 `overview`가 그 프로젝트의 값만 `{unavailable: true}`로 바꾼다. 잡는 범위는 `pending_cards`와 같은 `Exception`이다.

| 상태 | DTO | 화면 |
|---|---|---|
| 꺼짐 | `null` | 「위키 점검 꺼짐」 |
| `lint_summary` 예외 | `{unavailable: true}` | 「위키 점검 확인 불가」 |
| 기록 없음·손상 | 개수·`checkedAt` `null`, `interrupted: false` | 「위키 점검 전」 |
| `reason` 있고 `result` 없음 | 개수 `null`, `interrupted: true` | 「점검 중단, 다음 작업 때 이어감」 |
| `result` | 개수, `checkedAt`, `interrupted: false` | 「대상 없는 related N · 대상이 여럿인 related N · 식별자 중복 쌍 N · 읽을 수 없는 카드 N」과 점검 시각 |
| `result` + `reason` | 이전 개수, `interrupted: true` | 위 줄에 「점검 중단, 다음 작업 때 이어감」 |

lifecycle run이 예외로 끝나도 lint는 돌므로 개수가 갱신되고, lint 자체가 실패하면 「점검 중단」이 붙는다. 자식 프로세스가 시간 제한으로 강제 종료되면 기록이 그대로 남고 점검 시각(`checkedAt`)이 멈춘다. 결과는 마지막 lint의 디스크 기준이라, 같은 pass의 뒤에서 compile이 만든 카드는 다음 run에 반영된다.

## 다음 항목의 재사용

`wiki_lint`는 순회(`scan`)와 순수 집계(`analyze(facts, collections)`)를 나눈다. 「위키 관계 보정과 재검수」의 고립 카드 탐지는 `analyze`가 만드는 해석 결과(나가는 rel, 들어오는 rel)에 개수를 더하면 된다. 이번에는 고립 탐지, 대상 목록 반환, 카드 수정을 만들지 않는다.

## 상태 조합표

모든 칸의 유료 호출은 0건이다. 시험은 `memvane/wiki/lifecycle/tests/unit/test_wiki_lint.py`(L), `memvane/wiki/card/tests/unit/test_related.py`(R), `memvane/ui/tests/`(U)에 둔다. 마감과 시작 시각은 인자로 주입하고 벽시계를 단정하지 않는다.

| # | 상태·사건 | 결과 | 시험 |
|---|---|---|---|
| 1 | lint 파일 없음, 완주 | 결과 생성, `completed` 이벤트 1 | L `test_first_pass_creates_result` |
| 2 | `v1.1.18` 상태(lifecycle 파일만 있음) | lint 파일 생성, lifecycle 파일 바이트 불변 | L `test_release_state_is_untouched` |
| 3 | 입력 동일 | 카드 읽기 0, 이벤트 0, `checkedAt`만 갱신 | L `test_unchanged_input_skips` |
| 4 | 입력 동일, `errors` 카드가 계속 읽기 실패 / 읽히기 시작 | 건너뜀 / 다시 셈 | L `test_read_errors_skip_until_readable` |
| 5 | 카드 추가·수정·삭제 | 지문이 달라 다시 셈 | L `test_changed_wiki_recounts` |
| 6 | `version` 또는 collection 이름이 다름 | 다시 셈 | L `test_rule_or_collection_change_recounts` |
| 7 | 마감 초과 | `partial` 저장, 이전 `result` 유지, `lint_deadline` | L `test_deadline_keeps_previous_result` |
| 8 | `partial` 있음, 입력 동일 | 남은 카드만 읽고 완주, 한 번에 돈 개수와 같음 | L `test_resume_equals_single_pass` |
| 9 | 매 회차 마감(N장) | 회차마다 1장 읽고 N회 안에 완주 | L `test_expired_deadline_still_finishes` |
| 10 | 마감 상태에서 읽기 실패 카드가 섞임 | 실패는 최소 1장에 안 셈, 캐시 안 함, 유한 회차에 완주 | L `test_failing_reads_do_not_count` |
| 11 | 남은 시간 없음 | 카드 읽기 0, 이전 결과 유지, `lint_no_time` | L `test_no_time_left_skips_scan` |
| 12 | `partial` 뒤 카드 수정 | 그 카드만 다시 읽음 | L `test_modified_card_is_reread` |
| 13 | `partial` 뒤 삭제·이름 변경 | 옛 사실 제거, 새 경로 읽음 | L `test_removed_and_renamed_cards` |
| 14 | `partial` 뒤 새 카드 | 읽어 합산 | L `test_added_card_is_counted` |
| 15 | 같은 바이트를 같은 초에 원자 교체 | `ino`·`ctime`이 달라 다시 읽음, 개수 동일 | L `test_same_bytes_replace_rereads` |
| 16 | 재부팅으로 `st_dev` 변화 | stamp와 지문에 dev가 없어 재사용·건너뜀 | L `test_device_change_reuses_facts` |
| 17 | 순회 중 중단(쓰기 전) | 이전 기록 그대로, 다음 실행이 다시 순회 | L `test_kill_before_write_keeps_record` |
| 18 | 이벤트 뒤 첫 상태 쓰기만 실패 / 두 쓰기 모두 실패 | 이전 결과 + `lint_failed` / 기록 불변. 다음 실행이 다시 세고 이벤트를 남김, dedup 실행 | L `test_write_failure_recounts_next_run`, `test_failed_writes_still_run_dedup` |
| 19 | 이벤트 쓰기 실패 | 상태는 저장, 재시도 없음 | L `test_lost_event_does_not_block` |
| 20 | 나열 오류(읽을 수 없는 하위 디렉터리) | 개수를 내지 않고 이전 결과 유지, `wiki_listing_failed`. 권한이 그대로면 매 실행 같은 보고, 복구되면 완주 | L `test_listing_error_keeps_result` |
| 21 | 두 자식이 겹쳐 씀 | lint 파일만 뒤의 쓰기가 남음. 옛 지문이 남으면 다음 실행이 다시 셈. lifecycle 기록은 영향 없음 | 시험 없음(원자 쓰기, 무과금 재계산) |
| 22 | lifecycle run이 예외 | lint는 돌고 개수가 갱신됨 | L `test_run_failure_still_lints` |
| 23 | lint 예외 | 이전 결과 유지, `lint_failed`, dedup 실행 | L `test_lint_failure_marks_reason` |
| 24 | wiki 디렉터리 없음 | 기록 불변, DTO `null` | L `test_missing_wiki_reports_off`, U |
| 25 | `sourceScan.enabled=false` | 기록 불변, DTO `null` | L `test_disabled_scan_reports_off`, U |
| 26 | linked worktree·git 작업·legacy·unavailable | 기록·이벤트 변화 없음 | L `test_skipped_routes_leave_record` |
| 27 | 대량 삭제 가드 발동 | lint는 돌고 카드 불변 | L `test_guard_trip_still_lints` |
| 28 | 나열 뒤 카드 사라짐 | 집합에서 제외 | L `test_vanished_card_is_dropped` |
| 29 | 카드 읽기 권한 없음, 이후 복구 | `unreadable` 1, 복구 뒤 0 | L `test_unreadable_card_recovers` |
| 30 | `related`·alias에 `"\ud800"` | 쓰기 성공, 개수 정상 | L `test_lone_surrogate_is_stored` |
| 31 | 손상·틀린 모양의 lint 파일 | 버리고 처음부터 | L `test_invalid_record_restarts` |

R은 해석 칸마다 단정한다: rel, `.md` 생략, `canonicalKey`, 키와 stem이 다른 카드를 가리킴(키가 이긴다), `C#`만 있을 때의 `C++`(대상 없음), slug만 겹치는 카드가 있는 정확한 키(열림), 산 카드 둘이 같은 키이고 stem은 유일(여럿), stem 중복(여럿), 대상 없음, `[[x|label]]`, `.memvane/wiki/` 접두, collection 접두, 폴더가 틀린 경로, surrogate. `discarded` 카드만 그 키인 칸(대상 없음)은 L `test_only_live_cards_give_keys`와 U `test_wiki_api.py`가 본다. 산 카드와 `discarded` 카드가 같은 키를 가진 칸은 직접 단정하는 시험이 없다.

U:

- 위키 상세가 `{name, rel}`을 낸다. 키로만 열리는 항목과 없는 항목을 포함한다.
- 같은 카드를 두 번 열면 두 번째는 다른 카드를 읽지 않는다.
- 상세를 연 뒤 한도를 넘는 목록 조회가 성공한다.
- 화면: 걸러진 목록에 없는 `rel`은 그 카드로 연결하고, `rel: null`은 목록에 같은 stem이 하나 있어도 링크가 없다. 링크 판정을 `ui/src/relatedLink.ts`의 순수 함수로 두고 `memvane/ui/tests/related-link.test.mjs`가 단정한다.
- Overview의 표시 상태, 이벤트 값과 DTO 값의 일치.

### 합격 fixture

| 파일 | 내용 |
|---|---|
| `concepts/a.md` | `canonicalKey: alpha`, alias `공통`, `related`: `decisions/dup.md`, `[[b]]`, `beta-key`, `dup`, `nowhere`, `nowhere` |
| `concepts/b.md` | `canonicalKey: beta-key`, alias `Alpha` |
| `concepts/dup.md` | `canonicalKey: x1`, alias `공통` |
| `decisions/dup.md` | `canonicalKey: x2`, alias `공통`, `x1` |
| `concepts/c.md` | `related`: `broken`, `gone` |
| `concepts/cpp.md` | alias `C++` |
| `concepts/cs.md` | alias `C#` |
| `concepts/gone.md` | `status: discarded`, `canonicalKey: alpha`, `related`: `nowhere` |
| `concepts/broken.md` | 닫히지 않은 frontmatter |

기대값: `missingRelated` 1(`nowhere`), `ambiguousRelated` 1(`dup`), `duplicatePairs` 5(a–b, a–concepts/dup, a–decisions/dup, concepts/dup–decisions/dup, cpp–cs), `unreadable` 1. `beta-key`는 `concepts/b.md`로 열린다.

## 바꾸는 파일

새 파일: `memvane/wiki/lifecycle/wiki_lint.py`, `ui/src/relatedLink.ts`, `ui/src/wikiLint.ts`(Overview의 점검 줄), 위 시험 파일과 `memvane/ui/tests/wiki-lint.test.mjs`.

공용 파일(`memvane/wiki/pipeline`·`memvane/wiki/verify`는 건드리지 않는다):

| 파일 | 변경 |
|---|---|
| `memvane/wiki/card/types.py` | `stored_text`, `card_identity`, `related_values`, `RelatedResolver`. `card/api.py`의 공개 이름은 구조 한도(48개)에 차 있어 `types.py`에 둔다 |
| `memvane/ui/wiki_adapters.py` | `_resolve_related`가 공용 규칙과 캐시의 `identity`를 쓰고 `{name, rel}` 반환. `ui/tests/wiki/test_wiki_api.py`의 문자열 단정 갱신 |
| `memvane/ui/wiki_list_cards.py` | `_card_digest`의 두 분기에 `identity`, 산 카드의 키를 읽는 `live_keys` |
| `memvane/ui/wiki_card_digest.py` | `full(field=)`, `head` 축약 항목에 `identity` 보존 |
| `memvane/wiki/lifecycle/wiki_lifecycle.py` | `main`의 시작 시각과 lint 호출, `card_paths`를 `census_progress`에서 가져옴, 모듈 docstring |
| `memvane/wiki/lifecycle/census_progress.py` | `card_paths(onerror=)`. `wiki_lifecycle.py`의 구조 한도(853줄) 안에 두려고 옮긴다 |
| `memvane/wiki/lifecycle/types.py` | `LINT_SECONDS`, `LINT_RESERVE_SECONDS`, `LINT_CARD_BYTES` |
| `memvane/wiki/lifecycle/api.py` | `lint_summary(root)` |
| `memvane/ui/read_adapters.py` | `main_node['wikiLint']` |
| `ui/src/api/types.ts`, `ui/src/pages/WikiPage.tsx`, `ui/src/pages/OverviewPage.tsx`, `ui/dist/` | DTO 타입, `related` 링크, 점검 줄, 재빌드 |
| `tests/structure/context-map.json` | 새 Python 모듈 1개 |
| `memvane/wiki/card/README.md`, `memvane/wiki/lifecycle/README.md`, `memvane/ui/README.md` | 현재 동작 |
| `docs/dev/contexts/release.md` | `-wiki-lint.json` 형식 |
| `skills/logs/SKILL.md` | `wiki.lint` 이벤트 |
| `.gitignore` | wiki의 숨김 파일(`.memvane/wiki/**/.*`) 제외 |
| `scripts/code-quality-baseline.json` | 없어진 `relatedRel`의 항목 제거 |

`ui/dist` 재빌드에는 main checkout의 `ui/node_modules`를 symlink로 쓴다. `.gitignore`의 `ui/node_modules/`는 symlink에 걸리지 않으므로 링크를 stage하지 않고 빌드 뒤 지운다.

## CGC 영향

`repo_path`를 이 worktree로 두고 `find_callers`·`find_importers`를 조회한 뒤 `rg`로 보완했다.

| 대상 | 제품 | 시험 |
|---|---|---|
| `wiki_adapters._resolve_related` | `wiki_adapters.wiki_card` | 직접 호출 없음. `ui/tests/wiki/test_wiki_api.py`가 `related` 값을 단정 |
| DTO `frontmatter.related` | `ui/src/pages/WikiPage.tsx`, `ui/src/relatedLink.ts`, `ui/src/api/types.ts` | `test_wiki_api.py`, `related-link.test.mjs` |
| `wiki_list_cards._card_digest` | `wiki_list_cards._full`(`digests.full`에 함수로 전달) | `ui/tests/wiki/test_wiki_list_reads.py`·`test_wiki_card_digests.py` |
| `CardDigests`(`wiki_card_digest`) | `wiki_list_cards.collect` | 위 두 시험 |
| `census_progress.card_paths`(`wiki_lifecycle`가 가져와 같은 이름으로 쓴다) | `wiki_lifecycle.run`(3곳, 그중 1곳은 `wiki_prune.run_step`의 `recount`), `wiki_lifecycle_preview`, `wiki_lint` | 직접 호출 없음. `onerror` 기본값은 `None`이라 기존 호출의 동작은 같다 |
| `wiki_lifecycle.main`·`run` | `entry/run.py` `wiki-lifecycle`, `lifecycle/api.run_pass`, `wiki_lifecycle_request.run_lifecycle`(자식 실행) | `lifecycle/tests/integration/*`, `compile/tests/cells/test_discard_revival_and_recovery.py`(`lifecycle.api`) |
| `read_adapters.overview` | `overview_check.OverviewService.overview`·`check`, `server._overview` | `ui/tests/integration/test_overview*.py` |
| `census_progress.wiki_token`·`_stamp` | `lifecycle_census`, `wiki_source_retire`, `wiki_prune`, `wiki_lint`(호출만 더한다) | 변경 없음 |

영속 기록:

- `<key>-wiki-lint.json`: 새 파일. writer `wiki_lint`, reader `wiki_lint`와 `lint_summary`. `v1.1.18`에는 writer도 reader도 없다.
- `<key>-wiki-lifecycle.json`: 바꾸지 않는다.
- `events.jsonl`: 새 이벤트 `wiki.lint`. `wiki_tail`은 `wiki`만 읽는다.

## 재지 않은 것

cold cache, 실제 위키의 카드 크기, 식별자의 slug 형태 때문에 늘어나는 중복 쌍.
