# 연결 worktree 세션의 편집 사례를 main view에서 만들기

연결 worktree를 cwd로 연 세션의 pool이 main 게시 head와 다르면, 분리 실행된 capture 워커가 같은 편집을 main route로 한 번 더 검색해 그 결과로 사례를 만든다. hook 응답, 세션 기록과 `recall.edit` 행은 그대로다.

## 설계

- `capture_entry`가 `host.api.main_view_recall`을 `capture_recall(main_recall=…)`로 넘긴다. learning은 host를 import하지 않는다. 같은 프로세스 안의 capture(`host_response._capture_learning`)는 넘기지 않으므로 다시 검색하지 않는다.
- 사례는 새 `request_id`를 받는다. 원래 id를 쓰면 점수가 `recall.edit` 행에서 worktree 검색의 선택 종류를 읽는다. 새 id의 선택 종류는 `learning.capture` 행에 있고, 그 행이 로그에서 밀려나면 `unknown`이다. 학습 DB의 스키마는 그대로다.
- 편집마다 `learning.capture` 행은 하나다. `viewDiverged: true`인 행의 수가 다름의 수이고, 그중 `stored`가 저장된 수다. 대시보드의 「worktree 색인 다름」은 저장하지 못한 편집만 센다.
- `injected_ids`에는 worktree와 main의 바이트가 같은 카드만 남긴다.
- 워커 45초 가운데 검색은 시작 30초 안에 끝난다. 남은 15초는 snapshot 읽기(5초), git 검사와 저장에 쓴다.

## 상태표

유료 호출은 모든 칸에서 0이다. 거절 칸은 private 표본도 남기지 않는다. `H`는 `memvane/host/tests/integration/test_main_view_capture_1120.py`, `L`은 `memvane/learning/tests/integration/test_context_learning_laya_route.py`다.

| worktree pool | main head 읽기 | main view 검색 | 결과(`outcome`, `reason`) | 시험 |
|---|---|---|---|---|
| main과 같음 | 됨 | 없음 | `stored`, `viewDiverged` 없음 | `test_edit_recall.py` |
| 다름 | 됨 | 2장 이상 | `stored`, 새 id와 `selection` | H, L |
| 다름 | 됨 | 예외, 답 없음 | `edit_view_diverged`, `main_recall_failed` | H |
| 다름 | 됨 | 시간 초과, 남은 시간 없음 | `edit_view_diverged`, `main_recall_deadline` | H |
| 다름 | 됨 | 1장 이하 | `edit_view_diverged`, `edit_pool_too_small` 또는 `no_snapshot_candidates` | H |
| 다름 | 됨 | route가 바뀜, 증명 안 됨 | `edit_view_diverged`, `main_route_unproved` | H |
| 다름 | 첫 번째만 됨 | 2장 이상 | `edit_view_diverged`, `edit_main_snapshot_unavailable` | L |
| 다름 | 검색 뒤 후보 카드의 바이트가 바뀜 | 2장 이상 | `edit_view_diverged`, `edit_main_head_moved` | L |
| 다름 | 됨 | 2장 이상, worktree 증명·git 무시·스위치·크기·자격 증명 거절 | `edit_view_diverged`, 그 검사의 코드 | H, L |
| 모름 | 안 됨 | 없음 | `edit_main_snapshot_unavailable`, `viewDiverged` 없음 | L |
| 비어 있음, Bash 편집 | 없음 | 없음 | capture 입력이 없다 | 기존 시험 |

검색이나 저장 중에 워커가 45초를 넘기면 감독이 `lost`(`worker_timeout`)로 기록한다. 이 행에는 `viewDiverged`가 없다.

## CGC 영향

`find_callers`(main 색인)와 `git grep`으로 확인했다.

| 바꾼 심볼 | 제품 호출부 | 확인 |
|---|---|---|
| `capture_recall` | `capture_entry.learning_capture_worker`, `host_response._capture_learning` | 기본값이 있는 `main_recall`만 더한다 |
| `observe_published` | `learning.capture_recall` | 서명 그대로. 연결 view에서 snapshot을 읽지 못한 경우의 코드가 `edit_main_snapshot_unavailable`이다 |
| `edit_recall._serve` | `edit_recall.serve` ← `host_response._edit_recall_tail` | 검색과 선택 종류 판정을 `search_view`·`selection_of`·`recall_query`로 나눈다. 답은 같다 |
| `recall_selections` | `prerecord_selections`, `recall_selection` ← `gold_annotation` | `learning.capture` 행도 읽는다 |

| 데이터 | writer | reader |
|---|---|---|
| `learning.capture` 행 | `learning._log`, `capture_entry.learning_capture`, `capture_dispatch.dispatch` | `event_summary`, `slo._learning`, `runtime_adapters._capture_summary_7d`, `release_smoke.py`는 `outcome`만 읽는다. `prequential.recall_selections`는 `request_id`·`selection`을 읽는다 |
| `recall.edit` 행 | `edit_recall._emit` | 그대로 |
| `samples`·`cases`·`prequential_selection` | `store.capture`, `shared_queue.enqueue`, `prequential` | 형식 그대로 |
