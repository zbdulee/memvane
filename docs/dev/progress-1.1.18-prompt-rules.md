# 1.1.18 위키 프롬프트 규칙: 업그레이드 상태 조합표

대상은 ROADMAP 「위키 프롬프트의 원문 지시·부재 단정·결론 우선 규칙」이다. 추출·검수·dedup 템플릿(`memvane/wiki/engines/extractors/lib.py`)이 바뀐 버전이 v1.1.17 writer가 남긴 원장과 카드를 처음 읽는 경로를 다룬다.

## 판정 규칙

- 템플릿 hash를 담는 영속 값은 검수 입력(`verifyInput.invocation.template`)뿐이다. compile 입장 키(`job_extraction._attempt_identity`)와 dedup의 유효 판정 증거(`wiki_dedup_review`)에는 템플릿이 없다. 그래서 템플릿 변경은 재추출·재검수·재판정을 만들지 않는다.
- 일반 첫 검수와 소급 첫 검수(`_retroReview`)는 입력 대조가 없어, 다음 호출에서 현재 템플릿을 쓴다.
- 자동 2차 검수(`_autoReverify`)는 예약 때 저장한 입력(`input`)과 현재 예측 입력을 `wiki_verify_worker._invoke_review_plan`에서 대조한다.
  - 템플릿이 같으면 모든 필드가 같아야 실행한다(1.1.17 C01).
  - 템플릿이 다르면 렌더링된 프롬프트 hash와 템플릿 hash를 뺀 나머지(엔진·선택 모드·adapter·모델·effort·`maxSourceChars`)가 같을 때 현재 입력으로 한 번 실행한다(`_effective_verify_input`). 프롬프트에 들어가는 카드 바이트와 원문 revision은 그 앞에서 `expectedTargetHash`·`sourceRevisions` 대조가 따로 확인한다.
  - 유료 호출 뒤 관측 입력도 같은 현재 입력과 대조한다. 그래서 그 호출의 판정은 버려지지 않는다.
  - 다른 필드가 하나라도 다르면 호출 0으로 `done/auto_reverify_stopped`가 되고, 영수증은 `verify_input_changed`로 남는다.
- 저장된 판정(`_verdict`)이 있는 행은 호출 없이 그 판정으로 게시를 재개한다.
- 환경 대기(`deferred/auto_environment_wait`) 행은 CLI 환경 hash가 바뀌면 다시 claim되고, 위 규칙으로 실행된다. 환경이 그대로면 템플릿과 무관하게 대기한다.
- dedup은 유효한 저장 판정(`dedup_pairs.payload._review`)과 억제(`suppressions('dedup')`)를 재사용하고, 판정이 없는 쌍만 다음 호출에서 현재 템플릿을 쓴다.

## 조합표

입력 행은 모두 v1.1.17 태그 writer가 쓴다(V7은 v1.1.16 게시본과 v1.1.17 소급 계획). 현재 버전은 정상 진입점(`verify.reconcile_unreviewed`·`verify.run`, `compile.api.run`, sync와 compile worker)을 여러 번 돈다. 유료 호출 수는 현재 버전에서 센다.

| 칸 | v1.1.17이 남긴 상태 | 기대 결과 | 유료 호출 | 시험 |
|---|---|---|---|---|
| V1 | J1 `pass`로 게시된 카드 | 행·카드 바이트 그대로, 새 행 0 | 0 | `test_template_change_runs_each_waiting_review_once` |
| V2 | 큐에 있는 J1(미실행) | 현재 템플릿으로 실행, `verified` | 1 | 같은 시험 |
| V3 | 큐에 있는 J2, 판정 미저장, 템플릿만 다름 | 현재 템플릿으로 실행, J2 `done/verified`, J3 0 | 1 | 같은 시험 |
| V3b | V3과 같고, 현재 버전에서 판정 기록 뒤 게시 직전 중단 | 저장 판정으로 게시 재개 | 1(재개 0) | 같은 시험 |
| V4 | `deferred/auto_environment_wait` J2 | 같은 환경이면 대기 유지·호출 0. 환경이 바뀌면 현재 템플릿으로 실행, `verified` | 0 → 1 | 같은 시험 |
| V6 | J1 판정 `pass` 저장, 게시 전 중단 | 호출 없이 게시, `verified` | 0 | 같은 시험 |
| V5 | 큐에 있는 J2, 템플릿과 `maxSourceChars`가 함께 다름 | `done/auto_reverify_stopped`, 영수증 `verify_input_changed`, 카드 `generated`·바이트 그대로 | 0 | `test_template_and_another_input_change_still_stop_before_charging` |
| V7 | 소급 첫 검수(`_retroReview`) J1이 CLI 부재로 `auto_environment_wait` | 환경이 바뀌면 현재 템플릿으로 실행, `verified` | 1 | `test_retroactive_first_review_from_the_release_runs_with_the_current_template` |
| D1 | dedup 쌍 판정 기록 뒤 종결 전 중단(`verdict_recorded`) | 저장 판정으로 종결, 큐 0, 카드 바이트 그대로 | 0 | `test_release_dedup_verdict_and_suppression_need_no_new_judgment` |
| D2 | `distinct` 억제가 기록된 쌍이 다시 제안됨 | 억제로 종결, 큐 0 | 0 | 같은 시험 |
| D3 | 판정이 없는 새 쌍 | 현재 템플릿(입력 지시 불복종 규칙)으로 판정 | 1 | `test_stored_verdict_is_reused_and_the_next_judgment_carries_the_input_rule` |
| C1 | 원문 compile 완료(`cards_written` 영수증, 카드 게시) | 전체 sync에서 영수증 재사용, 큐 0, 카드·영수증 그대로 | 0 | `test_release_compile_receipt_needs_no_new_extraction` |

모든 칸에서 같은 입력으로 다음 pass를 돌려도 대기 행이 남지 않는다. V4의 환경 대기는 CLI 부재가 원인이고, 환경이 바뀌는 첫 pass에서 실행된다.
