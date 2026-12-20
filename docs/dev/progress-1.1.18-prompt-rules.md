# 1.1.18 위키 프롬프트 규칙: 업그레이드 상태 조합표

대상은 ROADMAP 「위키 프롬프트의 원문 지시·부재 단정·결론 우선 규칙」이다. 추출·검수·dedup 템플릿(`memvane/wiki/engines/extractors/lib.py`)이 바뀐 버전이 v1.1.17 writer가 남긴 원장과 카드를 처음 읽는 경로를 다룬다.

## 판정 규칙

- 템플릿 hash를 담는 영속 값은 검수 입력(`verifyInput.invocation.template`)뿐이다. compile 입장 키(`job_extraction._attempt_identity`)와 dedup의 유효 판정 증거(`wiki_dedup_review`)에는 템플릿이 없다. 그래서 템플릿 변경은 재추출·재검수·재판정을 만들지 않는다.
- 일반 첫 검수와 소급 첫 검수(`_retroReview`)는 입력 대조가 없어, 다음 호출에서 현재 템플릿을 쓴다.
- 자동 2차 검수(`_autoReverify`)는 예약 때 저장한 입력(`input`)과 현재 예측 입력을 `wiki_verify_worker._invoke_review_plan`에서 대조한다.
  - 템플릿이 같으면 모든 필드가 같아야 실행한다(1.1.17 C01).
  - 템플릿이 다르면 두 조건을 모두 만족할 때 현재 입력으로 한 번 실행한다(`_effective_verify_input`). 첫째, 기록된 템플릿이 이전 출시 템플릿(`lib._RELEASED_VERIFY_TEMPLATES`, 현재 v1.1.17)이고 그 템플릿으로 현재 카드와 모든 원문(모델이 적은 보조 파일 포함)을 렌더링한 hash가 기록된 프롬프트 hash와 같다. 둘째, 프롬프트·템플릿 hash를 뺀 나머지(엔진·선택 모드·adapter·모델·effort·`maxSourceChars`)가 같다. 카드 바이트와 원문 revision은 그 앞에서 `expectedTargetHash`·`sourceRevisions` 대조도 확인한다.
  - 유료 호출 뒤 관측 입력도 같은 현재 입력과 대조한다. 그래서 그 호출의 판정은 버려지지 않는다.
  - 보조 원문이나 다른 필드가 하나라도 다르면 호출 0으로 `done/auto_reverify_stopped`가 되고, 영수증은 `verify_input_changed`로 남는다.
- 저장된 판정(`_verdict`)이 있는 행은 호출 없이 그 판정으로 게시를 재개한다.
- 환경 대기(`deferred/auto_environment_wait`) 행은 CLI 환경 hash가 영수증의 `failedEnvironments`에 없거나, 영수증의 `deferredBundle`이 실행 중인 번들 버전과 다르면 같은 행으로 다시 claim되고 위 규칙으로 실행된다(`verify_queue.auto_deferred_reviews`). 대기로 들어갈 때와 재개할 때 영수증에 현재 번들 버전을 쓰므로, hash가 그대로인 환경의 재확인은 번들 버전마다 한 번이다. 재확인에서 다시 시작 전 부재(127 두 번)면 호출 0으로 대기로 돌아가고, 같은 번들·같은 환경에서는 더 시작하지 않는다.
- dedup은 유효한 저장 판정(`dedup_pairs.payload._review`)과 억제(`suppressions('dedup')`)를 재사용하고, 판정이 없는 쌍만 다음 호출에서 현재 템플릿을 쓴다.
- 유료 응답을 받은 뒤 판정(`_verdict`) 저장 전에 프로세스가 죽으면, 회수된 행이 기존 유료 예약 규칙(`source_results`의 두 번째 진입 허용)에 따라 한 번 더 호출될 수 있다. 이 경로는 템플릿 변경과 무관하게 있고, 세 번째 진입은 없다.

## 조합표

입력 행은 모두 v1.1.17 태그 writer가 쓴다(V7은 v1.1.16 게시본과 v1.1.17 소급 계획). 현재 버전은 정상 진입점(`verify.reconcile_unreviewed`·`verify.run`, `compile.api.run`, sync와 compile worker)을 여러 번 돈다. 유료 호출 수는 현재 버전에서 센다.

| 칸 | v1.1.17이 남긴 상태 | 기대 결과 | 유료 호출 | 시험 |
|---|---|---|---|---|
| V1 | J1 `pass`로 게시된 카드 | 행·카드 바이트 그대로, 새 행 0 | 0 | `test_template_change_runs_each_waiting_review_once` |
| V2 | 큐에 있는 J1(미실행) | 현재 템플릿으로 실행, `verified` | 1 | 같은 시험 |
| V3 | 큐에 있는 J2, 판정 미저장, 템플릿만 다름 | 현재 템플릿으로 실행, J2 `done/verified`, J3 0 | 1 | 같은 시험 |
| V3b | V3과 같고, 현재 버전에서 판정 기록 뒤 게시 직전 중단 | 저장 판정으로 게시 재개 | 1(재개 0) | 같은 시험 |
| V4 | `deferred/auto_environment_wait` J2, CLI 파일은 그대로 두고 의존성만 복구(환경 hash 그대로) | 업그레이드 뒤 첫 pass에서 같은 행 재확인, 현재 템플릿으로 실행, `verified` | 1 | 같은 시험 |
| V6 | J1 판정 `pass` 저장, 게시 전 중단 | 호출 없이 게시, `verified` | 0 | 같은 시험 |
| V5 | 큐에 있는 J2, 템플릿과 `maxSourceChars`가 함께 다름 | `done/auto_reverify_stopped`, 영수증 `verify_input_changed`, 카드 `generated`·바이트 그대로 | 0 | `test_template_and_another_input_change_still_stop_before_charging` |
| V8 | V4와 같고 CLI가 여전히 시작 전 부재 | 같은 행 재확인 1회(시작 2, 유료 0) 뒤 대기, 이후 pass 시작 0. 환경 hash가 바뀌면 실행, `verified` | 0 → 1 | `test_waiting_review_with_a_still_missing_cli_rechecks_once_per_bundle` |
| V8b | V4와 같고, 업그레이드 뒤 첫 재확인도 시작 전 부재(127). 그 뒤 래퍼 인터프리터만 복구(환경 hash 그대로) | 같은 번들 버전 동안 대기. 다음 번들 버전이 처음 도는 pass나 환경 hash가 바뀐 pass에서 같은 행을 한 번 다시 claim해 실행 | 0(같은 번들) → 1 | 시험 없음(아래 「남은 문제」) |
| V9 | 큐에 있는 J2 두 개, 둘 다 `sources`에 보조 파일. 하나만 보조 파일이 바뀜 | 바뀐 쪽 `done/auto_reverify_stopped`·영수증 `verify_input_changed`·`generated`·바이트 그대로, 그대로인 쪽 실행·`verified` | 1 | `test_changed_helper_source_stops_a_waiting_review_before_charging` |
| V10 | V5·V9처럼 호출 0으로 `done/auto_reverify_stopped`가 된 J2의 카드(첫 판정 `inconclusive`, `generated`) | 같은 세대의 종료 영수증은 reconcile이 검수된 것으로 보고, 소급 계획도 다시 고르지 않는다. 카드는 원문이 그대로인 동안 기본 recall에서 빠진다. 원문 변경으로 새 카드·교체본이 생기거나 수동 재컴파일·수동 재검수 API(`manual_requeue.enqueue_manual_review`)를 거치면 다시 검수된다. 카드 상세의 단건 재검수 버튼은 이 카드에 열리지 않는다 | 0 | 1.1.17 C01/E2 동작, V5·V9 시험이 종료 상태까지 단정 |
| V7 | 소급 첫 검수(`_retroReview`) J1이 CLI 부재로 `auto_environment_wait` | 환경이 바뀌면 현재 템플릿으로 실행, `verified` | 1 | `test_retroactive_first_review_from_the_release_runs_with_the_current_template` |
| D1 | dedup 쌍 판정 기록 뒤 종결 전 중단(`verdict_recorded`) | 저장 판정으로 종결, 큐 0, 카드 바이트 그대로 | 0 | `test_release_dedup_verdict_and_suppression_need_no_new_judgment` |
| D2 | `distinct` 억제가 기록된 쌍이 다시 제안됨 | 억제로 종결, 큐 0 | 0 | 같은 시험 |
| D3 | v1.1.17 writer가 큐에 넣은 미판정 쌍 | 현재 템플릿(입력 지시 불복종 규칙)으로 판정, 다음 pass 호출 0, 큐 0 | 1 | `test_release_queued_pair_is_judged_once_with_the_current_prompt` |
| D4 | 현재 버전이 새로 제안한 쌍(저장 판정 재사용 뒤) | 현재 템플릿으로 판정 | 1 | `test_stored_verdict_is_reused_and_the_next_judgment_carries_the_input_rule` |
| C1 | 원문 compile 완료(`cards_written` 영수증, 카드 게시) | 전체 sync에서 영수증 재사용, 큐 0, 카드·영수증 그대로 | 0 | `test_release_compile_receipt_needs_no_new_extraction` |

V8·V8b를 뺀 모든 칸에서 같은 입력으로 다음 pass를 돌려도 대기 행이 남지 않는다. V8·V8b의 대기는 환경 hash가 바뀌거나 다음 번들 버전이 처음 도는 pass에서 같은 행을 다시 확인한다. V8b는 그 사이에 CLI가 실행 가능해져도 같은 번들 동안 대기한다.

## 남은 문제

- V8b: 래퍼의 인터프리터처럼 환경 hash에 들지 않는 의존성은 첫 재확인 실패 뒤 복구돼도 같은 번들 동안 대기를 풀지 못한다. 다음 번들 버전이나 환경 hash 변경 때 한 번 다시 claim된다.
- effort 재시도: CLI가 reasoning effort 옵션을 거부하면 어댑터(`lib.py`의 `effort_option_rejected` 분기)가 effort 없이 다시 실행한다. 이 재실행은 J2의 호출 전 입력 대조(`wiki_verify_worker._invoke_review_plan`)를 거치지 않고, 응답 뒤 관측 입력 대조(`_with_observed_verify_input`)가 effort 불일치로 판정을 버리고 행을 `done/verify_input_changed`로 닫는다. 그래서 유료 응답 1회가 버려질 수 있다.
- V10: 호출 0으로 자동 종료된 J2의 같은 세대 카드는 원문 변경이나 수동 재컴파일·수동 재검수 API 전까지 기본 recall에서 빠지고, 카드 상세에는 단건 재검수 버튼이 없다.
- 유료 응답 뒤 판정 저장 전 중단: 위 판정 규칙의 마지막 항목처럼 한 번 더 호출될 수 있다.
