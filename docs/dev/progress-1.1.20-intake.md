# Git 정책 판독 실패와 compile 입력

`skipPaths`가 있는 프로젝트는 Git의 `core.ignorecase`(macOS는 `core.precomposeunicode`도)로 경로를 비교한다. Git이 답하지 못하면 정책은 "모름"이고, `excluded_source`는 모든 경로를 제외로 답한다. 이 답으로 작업을 끝내면 카드가 조용히 만들어지지 않는다.

## 설계

- `SkipPaths.policy(..., required=True)`는 모름일 때 `SkipPolicyUnavailable('source_policy_unavailable')`을 던진다. 기본값은 모름을 제외로 돌려준다.
- 영구 판정을 내리는 호출부만 `required=True`로 읽고 작업을 보류한다. recall, 편집 안내, 색인, 삭제 후보 검사처럼 읽기만 하거나 이미 보류하는 호출부는 기본값을 쓴다.
- 보류는 기존 상태만 쓴다. 새 영속 기록, 설정, 잠금, wake 종류는 없다.

## 상태표

"유료"는 한 원문 바이트에 드는 추출 호출의 합계다. 시험의 `C·W·R·I`는 `memvane/wiki/compile/tests/integration/test_source_policy_unavailable.py`, `D·B·P`는 `memvane/wiki/intake/tests/integration/test_source_policy_unavailable.py`에 있다.

| 중단 지점에서 정책이 모름 | 남는 상태 | Git이 답한 뒤 | 유료 | 시험 |
|---|---|---|---|---|
| 추출 전 작업(sync·백필·lifecycle 행) | 큐 행 유지, `deferred` | 카드 생성 | 1 | C1 |
| 원문 삭제 작업 | 큐 행 유지, `deferred` | 삭제 처리 계속 | 0 | C3 |
| 추출 뒤 writer | 저장 답과 행 유지, writer 횟수 그대로 | 저장 답으로 카드 생성 | 1 | W1 |
| 카드 둘 중 둘째의 writer | 첫 카드 게시, 행 유지 | 둘째 카드만 생성 | 1 | W2 |
| 추출 뒤 route 변경 확인(답 저장 뒤) | 제외 영수증 없음 | 저장 답으로 재시도 | 1 | W3 |
| 추출 직후 route 변경 확인(답 저장 전) | 제외 영수증 없음, 답은 남지 않음 | 다시 추출 | 2 | 없음. route 변경과 Git 실패가 같은 순간에 겹쳐야 한다 |
| 카드 분할의 `--check` 확인 | 분할 답을 버리고 한도를 넘은 원래 카드를 씀 | 변화 없음 | 2(추출·분할) | 없음. 1.1.19와 같다 |
| 편집 이벤트 회수(첫 읽기, 행별 읽기) | 이벤트 미정산, 적재 0 | 다시 적재 | 1 | R1 |
| 미정산 이벤트가 있는 idle·backlog 확인 | 확인 불가로 wake 유지 | 회수 | 1 | I1 |
| 이벤트가 없거나 모두 정산됨 | 할 일 없음, wake 종료 | 변화 없음 | 0 | I1 |
| discovery의 적재 | 커서 pending과 grant 유지 | 한 번 적재 | 1 | D1 |
| discovery 전체 | 커서 바이트 그대로 | 한 번 적재 | 1 | D2 |
| 첫 백필 목록 작성 | 목록 파일 없음 | 목록 작성 | 1 | B1 |
| 진행 중인 백필의 발송 | 항목 `pending` 유지 | 발송 | 1 | B2 |
| lifecycle의 갱신 적재 | 적재 0, cooldown 기록 없음 | 다음 순회에서 적재 | 1 | `test_an_unreadable_policy_at_enqueue_starts_no_cooldown` |
| `skipPaths` 없음 | 정책을 읽지 않음 | 해당 없음 | 1 | P1 |
| 정책을 읽었고 실제로 제외됨 | 작업 종료 `source_folder_excluded` | 해당 없음 | 0 | C3 |

Git이 계속 답하지 못하면 진행이 없는 wake는 간격을 늘리며 재시도하다 `RETRY_CAP_ATTEMPTS`(144회)에서 끝난다. 행은 원장에 남고 다음 편집·sync의 wake가 다시 확인한다. 보류 중에는 유료 호출이 없다.

### 1.1.19가 쓴 행

| 1.1.19가 남긴 상태 | 처리 | 시험 |
|---|---|---|
| 큐의 source 행 | 모양이 같아 위 표를 그대로 따른다 | C2 |
| 모름 상태의 정책 digest로 저장한 커서 | 다음 discovery가 `policy_changed`로 전체를 다시 찾아 적재한다 | D3 |
| `skipped / source_folder_excluded` 로그와 미정산 편집 이벤트 | 정산이 아니므로 회수 대상이다 | R1 |
| 제외 영수증, `not_a_compile_source` 정산, 비었거나 `skipped`뿐인 백필 목록 | 실제 제외와 구분할 근거가 행에 없어 다시 열지 않는다. 원문 편집이나 수동 compile이 푼다 | 없음(변화 없음) |

## CGC 영향

- `source_policy` ← `SkipPaths.policy`. `required`는 기본값이 `False`라 나머지 호출부의 동작은 같다.
- `validate_source` ← `process_job`. 반환 `(False, True, [])`은 기존 `checkout_unavailable` 보류와 같다.
- `compile_candidates` ← `enqueue_changed_sources` ← `_enqueue_discovery`, `wiki_backfill.dispatch`, `wiki_lifecycle._enqueue_refreshes`. 세 호출부 모두 예외를 보류로 바꾼다.
- `_source_record` ← `compile_candidates`, `enqueue_payload`, `external_edits.drain`; `intake.api.source_record` ← `recover_pending_refreshes`, `_retire_source_for_job`. 회수만 `policy_required=True`를 준다.
- `_source_excluded`, `_compile_locked`, `_active_refreshes`(`_quota_work`·`_backlog`·`_idle_locked`)는 compile 안에서만 쓰인다.
- 영속 데이터의 writer: 큐 행(`_append_unqueued`), 제외 영수증(`source_result`), 이벤트 정산(`refresh_settlement`), 커서(`wiki_discovery`), 백필 목록(`wiki_backfill`), lifecycle state(`wiki_lifecycle`). 행의 모양은 모두 그대로이고 모름일 때 쓰지 않을 뿐이다. reader는 바뀌지 않는다.
