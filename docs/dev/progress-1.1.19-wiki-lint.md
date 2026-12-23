# 1.1.19 위키 결정적 lint

로드맵 「위키 결정적 lint」의 설계다. 제품 코드는 독립 리뷰 뒤에 구현한다.

## 요약

lifecycle 자식이 lifecycle run 뒤, dedup scan 앞에서 위키의 카드를 읽어 세 개수를 센다. 결과와 커서는 기존 lifecycle 상태 파일의 `lint` 키에 둔다. 이벤트 로그와 Overview는 그 기록의 값을 보여 준다. 유료 호출은 0건이다.

## 집계 단위

### 카드 집합

- 대상 파일은 `wiki_lifecycle.card_paths`가 내는 파일이다. wiki root 아래의 정규 `.md` 파일이며 symlink, dot 경로, 루트의 meta page를 뺀다. 상한은 없다.
- 삭제된 카드(`retired-wiki/` 보관본)는 wiki root 밖이라 집합에 없다. 그 카드를 가리키는 `related`는 열리지 않는 것으로 센다.
- **읽을 수 없는 카드**: 파일 읽기가 `OSError`로 실패하거나, 대시보드와 같은 파싱(`utf-8` `replace` decode, `normalize_newlines`, `parse_frontmatter`)이 `ok=False`인 카드다. frontmatter 없음, 닫히지 않음, 지원하지 않는 줄(중첩 매핑·들여쓰기), 중복 키, BOM이 여기에 든다. 앞 256KB만 읽고, frontmatter가 그 안에서 닫히지 않으면 읽을 수 없는 카드다. 나열 뒤 사라진 파일(`FileNotFoundError`)은 집합에서 뺀다.
- **산 카드**: 읽을 수 있고 `status`가 `discarded`·`superseded`가 아닌 카드다(dedup scan의 제외 상태와 같다).

| 개수 | 세는 주체 | 대상(존재 판정) |
|---|---|---|
| `missingRelated` | 산 카드의 `related` 항목 | 모든 카드 파일(`discarded`·읽을 수 없는 카드 포함) |
| `duplicatePairs` | 산 카드끼리의 쌍 | 산 카드 |
| `unreadable` | 읽을 수 없는 카드 | 모든 카드 파일 |

### `related` 해석 (공용 규칙)

대시보드 위키 상세에서 실제로 링크가 열리는 규칙은 두 곳에 나뉘어 있다. 서버 `wiki_adapters._resolve_related`(정확한 rel, `.md`를 붙인 rel, 유일한 stem)와 화면 `WikiPage.tsx`의 `relatedRel`(`[[x|label]]`의 label 제거, `.memvane/wiki/` 접두 제거, 마지막 경로 조각의 유일한 stem)이다. 두 곳의 합을 `memvane/wiki/card/related.py`로 옮기고 서버와 lint가 함께 쓴다.

1. 정리: `strip`, `[[ ]]`와 `|label` 제거, `.memvane/wiki/` 접두 제거. 빈 값은 항목이 아니다.
2. 해석 순서: rel 일치, `이름.md` 일치, 유일한 stem, 마지막 경로 조각(`.md` 제거)의 유일한 stem.
3. 어느 것도 아니면 `None`이다. 대시보드는 지금처럼 정리한 이름을 그대로 내고, lint는 1건으로 센다.

- 세는 단위는 (카드, 정리한 값)이다. 한 카드 안의 같은 값은 한 번 센다.
- 같은 stem이 둘 이상이라 대상이 정해지지 않는 항목도 센다. 대시보드가 열지 못하는 링크다. 화면 표기는 「열리지 않는 related」다.
- 자기 자신, `discarded` 카드, 읽을 수 없는 카드로 해석되는 항목은 파일이 있으므로 세지 않는다.
- `ui/src`는 바꾸지 않는다. 서버가 전체 카드 집합으로 해석한 rel은 화면의 규칙이 그대로 연다.
- 대시보드는 카드 20,000장(`CARD_SCAN_LIMIT`)까지만 나열한다. 그보다 큰 위키에서는 lint의 대상 집합이 더 넓다.

writer(`wiki_compile.clean_related`)는 `related`에 형제 카드의 `canonicalKey`를 쓰고, 파일 이름은 `title`의 slug다. 둘이 다르면 이 규칙으로 열리지 않으므로 모델이 쓴 `related` 상당수가 개수에 들 수 있다. 실제 위키의 비율은 재지 않았다. 규칙을 넓히는 선택은 「사용자 결정」에 둔다.

### 식별자 정규화와 쌍

- 카드의 식별자는 `canonicalKey`와 `aliases`다. `title`은 로드맵 범위 밖이라 뺀다.
- 값의 추출과 정규화는 `identity_values_from_meta({'canonicalKey': …, 'aliases': …})`와 `identity_keys`(공백·대소문자 접기와 slug 두 형태)를 쓴다. 한 카드의 `canonicalKey`와 다른 카드의 alias가 같아도 쌍이다.
- 쌍은 순서 없는 두 카드다. 키를 여러 개 공유해도 한 번 센다.
- 쌍을 나열하지 않는다. 카드를 rel 순서의 번호로 두고, 구성원이 둘 이상인 키마다 구성원 bitmask(정수)를 만든다. 카드마다 자기 키의 mask를 OR한 뒤 자기 번호보다 큰 bit 수를 더한다. 10,000장이 alias 하나를 공유해 쌍이 49,995,000개인 입력도 0.1초 안에 센다.
- dedup의 `distinct` 억제 기록과 잇지 않는다.

## 실행 위치와 커서

### 위치와 시간 예산

`wiki_lifecycle.main`이 `run` 결과의 `route == 'selected'`일 때 `wiki_lint.run(cwd)`를 부르고, 그다음 dedup scan을 부른다.

- linked worktree, git 작업 중, legacy·unavailable route, `compile.sourceScan.enabled=false`는 `route`가 `selected`가 아니라 lint도 돌지 않는다. 대량 삭제 가드가 걸린 run에서는 돈다(읽기 전용이다).
- `dry_run`은 lint를 부르지 않는다. hook 경로는 lint를 import하지 않는다.
- 예산은 `lifecycle/types.py`의 `LINT_SECONDS = 20`이다. run 180초, lint 20초, dedup 60초의 합은 자식 제한 300초 안이다.
- 예외는 lifecycle 로그에 남기고 삼킨다. exit code와 stdout을 바꾸지 않으며 dedup scan은 계속 돈다.

### 커서가 필요한가

측정(합성 10,000장, warm cache, `card_paths` + stat + 읽기 + 파싱 + 식별자 + 쌍):

| 입력 | Python 3.9.6 | Python 3.13.12 |
|---|---|---|
| 카드당 4KB | 1.6초 | 1.2초 |
| 카드당 32KB | 1.4초 | 1.2초 |
| alias 하나를 전 카드가 공유(4KB) | 1.2초 | 1.3초 |

커서 캐시 JSON은 3.2–3.3MB다. 성능만 보면 커서 없이 한 번에 끝난다. 로드맵은 시간 예산·커서와 「끊겼다 재개한 완주 = 한 번에 돈 결과」를 요구하고, cold cache와 느린 디스크는 재지 않았으므로 아래의 작은 커서를 둔다. 완주에는 어차피 전체 카드의 사실이 필요해, 커서는 그 사실 사전을 저장하는 것 이상이 아니다.

### 커서: 카드별 사실 캐시

- 순회마다 카드를 다시 나열한다. 카드마다 stamp `[ino, mode, size, mtime_ns, ctime_ns]`를 먼저 뜨고, 저장된 사실의 stamp가 같으면 재사용하고 아니면 읽는다. `st_dev`는 넣지 않는다.
- 사실은 카드 바이트만의 함수다: `[stamp, readable, live, identityKeys, related]`. 해석과 쌍은 저장하지 않고 완주 때 전체 집합에서 계산한다.
- 마감이 지나면 새로 읽지 않되 나열의 끝까지 돌아 stamp가 맞는 사실을 모두 남긴다. 회차마다 캐시에 없는 카드를 적어도 1장 읽으므로 같은 입력은 유한한 회차에 완주한다.
- 빠진 카드 없이 끝난 순회만 개수를 낸다. 완주하면 캐시를 버린다.

재개 사이의 변화: 바뀐 카드는 stamp가 달라 다시 읽고, 삭제된 카드는 나열에 없어 빠지고, 새 카드는 읽는다. 따라서 완주 결과는 마지막 순회가 본 디스크 상태를 한 번에 돈 결과와 같다. 순회 중의 변경에 대한 관측 시점 차이는 한 번에 도는 순회와 같다.

끊긴 lint는 다음 lifecycle 요청(SessionStart, 편집, 성공한 Bash)의 run에서 이어 간다. 전용 wake를 더하지 않는다.

## 저장

`<scan-state>/<project key>-wiki-lifecycle.json`에 `lint` 키를 더한다. 새 저장소는 없다. 프로젝트 정리 경로가 이미 이 파일을 다루고, `pending_state`는 `incomplete`만 읽어 영향이 없다.

```json
"lint": {"version": 1,
         "result": {"missingRelated": 0, "duplicatePairs": 0, "unreadable": 0,
                    "cardCount": 0, "completedAt": "<ISO-8601 UTC>"},
         "partial": {"concepts/a.md": [[1, 33188, 10, 1, 1], true, true, ["a"], []]}}
```

- `result`는 마지막 완주 결과다. `partial`은 끊긴 순회에만 있고, 있으면 「이어 점검 중」이다.
- `version`은 사실 추출 규칙의 버전이다. 다르거나 모양이 틀리면 `lint`를 버리고 처음부터 돈다.
- `_write_progress`는 payload를 새로 만들므로 기존 `lint`를 옮겨 담는다(2줄).

## 표시

완주마다 상태를 쓴 뒤 같은 dict에서 이벤트 `wiki.lint`(`outcome: completed`, `missingRelated`, `duplicatePairs`, `unreadable`, `cardCount`, `ms`)를 남긴다. 끊긴 회차는 `outcome: interrupted`, `reason: lint_deadline`이며 개수를 싣지 않는다. route decision은 `wiki_selected_laya.selected(root)`에서 얻는다. 경로·제목·식별자는 싣지 않는다. 이벤트 이름이 `wiki`가 아니어서 `wiki_tail`(추출 프롬프트)에 들어가지 않는다.

Overview의 main 노드에 `wikiLint`를 싣는다. 증명된 live main에서만 읽는다(`proved_live` 블록).

| 기록 | DTO | 화면 |
|---|---|---|
| 없음·손상 | `null` | 「위키 점검 전」 |
| `partial`만 | 개수 `null`, `interrupted: true` | 「위키 점검 중」 |
| `result` | 개수, `completedAt`, `interrupted: false` | 「열리지 않는 related N · 식별자 중복 쌍 N · 읽을 수 없는 카드 N」과 점검 시각 |
| `result` + `partial` | 이전 개수, `interrupted: true` | 위 줄에 「이어 점검 중」 |

오래됨을 나이 기준값으로 판정하지 않는다. 점검 시각을 항상 보여 준다. 결과는 마지막 lifecycle run의 디스크 기준이라, 같은 pass의 뒤에서 compile이 만든 카드는 다음 run에 반영된다.

## 다음 항목의 재사용

`wiki_lint`는 순회(`scan(pages, cached, deadline)`)와 순수 집계(`analyze(facts)`)를 나눈다. 「위키 관계 보정과 재검수」의 고립 카드 탐지는 `analyze` 안에서 이미 만드는 해석 결과(나가는 rel, 들어오는 rel)에 개수를 더하면 된다. 사실에 원래 `related` 값이 있어 다시 읽지 않는다. 이번에는 고립 탐지, 대상 목록 반환, 카드 수정을 만들지 않는다.

## 상태 조합표

모든 칸의 유료 호출은 0건이다. lint는 카드를 쓰지 않는다. 시험은 `memvane/wiki/lifecycle/tests/unit/test_wiki_lint.py`(L), `memvane/wiki/card/tests/unit/test_related.py`(R), `memvane/ui/tests/`(U)에 둔다. 마감은 `deadline` 인자로 주입하고 벽시계를 단정하지 않는다.

| # | 상태·사건 | 결과 | 시험 |
|---|---|---|---|
| 1 | 상태 파일 없음, 완주 | 결과 생성, `completed` 이벤트 1 | L `test_first_pass_creates_result` |
| 2 | `v1.1.18` `_write_progress`가 쓴 파일(`lint` 없음) | 결과 생성, 기존 키 보존 | L `test_release_state_gains_lint` |
| 3 | 결과 있음, 입력 동일 | 같은 개수, 시각 갱신, 전 카드 다시 읽음 | L `test_unchanged_wiki_repeats_counts` |
| 4 | 마감 초과 | `partial` 저장, 이전 `result` 유지, `interrupted` 이벤트 | L `test_deadline_keeps_previous_result` |
| 5 | `partial` 있음, 입력 동일 | 남은 카드만 읽고 완주, 한 번에 돈 개수와 같음 | L `test_resume_equals_single_pass` |
| 6 | 매 회차 마감(N장) | 회차마다 1장 읽고 N회 안에 완주 | L `test_expired_deadline_still_finishes` |
| 7 | `partial` 뒤 카드 수정 | 그 카드만 다시 읽음, 새 입력의 개수 | L `test_modified_card_is_reread` |
| 8 | `partial` 뒤 삭제·이름 변경 | 옛 사실 제거, 새 경로 읽음 | L `test_removed_and_renamed_cards` |
| 9 | `partial` 뒤 새 카드 | 읽어 합산 | L `test_added_card_is_counted` |
| 10 | 같은 바이트를 같은 초에 원자 교체 | `ino`·`ctime`이 달라 다시 읽음, 개수 동일 | L `test_same_bytes_replace_rereads` |
| 11 | 재부팅으로 `st_dev` 변화 | stamp에 dev가 없어 재사용 | L `test_device_change_reuses_facts` |
| 12 | 상태 쓰기 전 중단 | 이전 기록 그대로, 다음 회차가 다시 순회 | L `test_kill_before_write_keeps_record` |
| 13 | 상태 쓰기 뒤 이벤트 전 중단 | Overview는 새 값, 다음 완주가 이벤트를 남김 | L `test_missing_event_is_restored_next_pass` |
| 14 | 상태 쓰기 실패 | 이벤트 없음, 로그, exit 0, dedup 실행 | L `test_write_failure_emits_nothing` |
| 15 | lifecycle run의 `_write_progress` | `lint` 보존 | L `test_progress_write_keeps_lint` |
| 16 | 손상·다른 `version`·틀린 모양 | 버리고 처음부터 | L `test_invalid_record_restarts` |
| 17 | worktree·git 작업·legacy·unavailable | 기록·이벤트 변화 없음 | L `test_skipped_routes_leave_record` |
| 18 | 대량 삭제 가드 발동 | lint는 돌고 카드 불변 | L `test_guard_trip_still_lints` |
| 19 | 나열 뒤 카드 사라짐 | 집합에서 제외 | L `test_vanished_card_is_dropped` |
| 20 | 읽기 권한 없음, 이후 복구 | `unreadable` 1, 복구 뒤 `ctime` 변화로 0 | L `test_unreadable_card_recovers` |
| 21 | 같은 프로젝트의 두 자식이 겹쳐 씀 | 뒤의 쓰기가 남음. 잃는 것은 캐시나 한 회차 결과이며 다음 회차가 다시 만듦 | 시험 없음(원자 쓰기, 무과금 재계산) |

공용 해석 규칙은 R에서 rel, `.md` 생략, 유일 stem, 중복 stem, `[[x|label]]`, 접두 경로, 틀린 폴더 경로, 없는 대상을 칸마다 단정한다. U는 위키 상세의 `related` 값, Overview의 표시 4상태, 이벤트 값과 DTO 값의 일치를 단정한다.

### 합격 fixture

| 파일 | 내용 |
|---|---|
| `concepts/a.md` | `canonicalKey: alpha`, alias `공통`, `related`: `decisions/dup.md`, `[[b]]`, `beta-key`, `dup`, `nowhere`, `nowhere` |
| `concepts/b.md` | `canonicalKey: beta-key`, alias `Alpha` |
| `concepts/dup.md` | `canonicalKey: x1`, alias `공통` |
| `decisions/dup.md` | `canonicalKey: x2`, alias `공통`, `x1` |
| `concepts/c.md` | `related`: `broken`, `gone` |
| `concepts/gone.md` | `status: discarded`, `canonicalKey: alpha`, `related`: `nowhere` |
| `concepts/broken.md` | 닫히지 않은 frontmatter |

기대값: `missingRelated` 3(`beta-key`, `dup`, `nowhere`), `duplicatePairs` 4(a–b, a–concepts/dup, a–decisions/dup, concepts/dup–decisions/dup), `unreadable` 1.

## 바꾸는 파일

새 파일:

- `memvane/wiki/card/related.py`
- `memvane/wiki/lifecycle/wiki_lint.py`
- 위 시험 파일

공용 파일의 변경 줄(`memvane/wiki/pipeline`·`memvane/wiki/verify`는 건드리지 않는다):

| 파일 | 변경 |
|---|---|
| `memvane/wiki/card/api.py` | `related_values(meta)`, `related_resolver(rels)` 노출 |
| `memvane/ui/wiki_adapters.py` | `_resolve_related`가 공용 규칙을 호출, 해석 실패 시 정리한 이름 유지 |
| `memvane/wiki/lifecycle/wiki_lifecycle.py` | `main`의 lint 호출(try/except), `_write_progress`의 `lint` 보존, 모듈 docstring |
| `memvane/wiki/lifecycle/types.py` | `LINT_SECONDS` |
| `memvane/wiki/lifecycle/api.py` | `lint_summary(root)` |
| `memvane/ui/read_adapters.py` | `overview`의 `proved_live` 블록에서 `main_node['wikiLint']` |
| `ui/src/api/types.ts`, `ui/src/pages/OverviewPage.tsx`, `ui/dist/` | DTO 타입, 한 줄 표시, 재빌드 |
| `tests/structure/context-map.json` | 새 모듈 2개 |
| `memvane/wiki/lifecycle/README.md`, `memvane/ui/README.md` | 현재 동작 |

## CGC 영향

`repo_path`를 이 worktree로 두고 `find_callers`·`find_importers`를 조회한 뒤 `rg`로 보완했다.

| 대상 | 제품 | 시험 |
|---|---|---|
| `wiki_adapters._resolve_related` | `wiki_adapters.wiki_card` | 직접 호출 없음. `ui/tests/wiki/test_wiki_api.py`가 `related` 값을 단정 |
| `wiki_adapters` import | `action_handlers.py`, `wiki_actions.py`, `wiki_list_cards.py` | `ui/tests/wiki/*`, `ui/tests/tagged_wiki_fixture.py`, `sync/tests/integration/test_skip_freshness.py`(`_publication_usage`) |
| `wiki_lifecycle._write_progress` | `_finalize_run_state`, `run`(가드 경로) | 직접 호출 없음. `wiki_pipeline`의 동명 함수는 무관 |
| `wiki_lifecycle.main`·`run` | `entry/run.py` `wiki-lifecycle`, `lifecycle/api.run_pass`, `wiki_lifecycle_request.run_lifecycle`(자식 실행) | `lifecycle/tests/integration/*`, `compile/tests/cells/test_discard_revival_and_recovery.py`(`lifecycle.api`) |
| `read_adapters.overview` | `overview_check.OverviewService.overview`·`check`, `server._overview` | `ui/tests/integration/test_overview*.py` |
| `read_adapters._node_view` | `overview`(main·worktree) | 없음 |

영속 기록 `<key>-wiki-lifecycle.json`:

- writer: `wiki_lifecycle._write_progress`. `v1.1.18`의 writer도 이 함수 하나다. 구현 뒤 `wiki_lint`가 더해진다.
- reader: `wiki_lifecycle._load_run_state`(`cursor`·`refreshed`·`guardCensus`), `lifecycle_requests.pending_state`(`incomplete`). 구현 뒤 `lint_summary`가 더해진다.
- 시험 reader: `test_age_prune.py`, `test_stale_generated_lifecycle.py`, `test_wiki_lifecycle.py`. 키 추가에 영향이 없다.

`events.jsonl`: 새 이벤트 `wiki.lint`. `wiki_tail`은 `wiki`만 읽는다.

## 사용자 결정

**`related`를 `canonicalKey`로도 해석할지.**

- 유지(권장): 로드맵의 「대시보드 위키 상세와 같은 규칙」 그대로다. 개수는 「지금 열리지 않는 링크」이고, 대상이 하나로 정해지는 항목의 보정은 다음 항목이 한다.
- 확장: 유일한 stem 뒤에 유일한 `canonicalKey` 일치를 더한다. 대시보드 링크가 바로 열리고 개수는 대상이 정말 없는 항목에 가까워진다. 대신 대시보드 상세의 동작이 바뀌고, 해석 실패 이름이 있는 카드를 열 때 전 카드의 frontmatter를 읽어야 한다(10,000장에서 약 1초).

새 settings 키와 새 영속 저장소는 없다.

## 구현 때 확인할 것

- `ui/dist` 재빌드에는 `ui/node_modules`가 필요하다. 이 worktree에는 없다.
- cold cache와 실제 위키의 카드 크기·`related` 분포는 재지 않았다.
