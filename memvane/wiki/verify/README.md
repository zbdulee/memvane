# Wiki verify

기계 검수는 `wiki-pipeline.sqlite3`의 `verify_jobs` 행 하나를 작업 하나로 처리한다. 위키 폴더에는 검수 중인 사본이나 숨김 파일을 두지 않는다. 카드 파일을 바꾸는 쓰기는 모두 pipeline의 `publish_card`를 거친다([pipeline](../pipeline/README.md)).

위키 카드는 기계 전용이며 사람은 편집하지 않는다([공통 개발 규칙](../../../docs/dev/contexts/working-rules.md)). 이 문서의 사람 편집 보존 동작은 기존 코드 동작이며 새 설계가 지킬 계약이 아니다.

## 행 모델

- compile이 행을 만든다(`review_queue.py`). payload의 `kind`는 둘 중 하나다.
  - `review`: 첫 카드. compile은 `review` 행을 먼저 넣고 `publish_card(expected=None)`로 `generated` 카드를 바로 게시한다(`publish_first_card`). 게시 트랜잭션의 `card_generations` 행에는 `cardSha256`·`sourceRevisionsDigest`와 함께 `reviewState`(`queued` 또는 검수 비활성 생성 시 `unreviewed_disabled`)를 원자적으로 기록한다. 카드는 검수 전에도 보이고, `recallVerifiedOnly` 기본값 아래에서는 recall에 나오지 않는다. 행만 있고 게시 전에 멈추면 worker는 `card_missing`으로 행을 닫고, claim이 남은 compile job은 다음 claim이 되돌려 다시 compile한다.
  - `replace`: 기존 카드의 교체본. 새 이미지는 행의 `pending_blob`에 있고 `expectedTargetHash`는 교체 대상 카드의 SHA-256이다. 보이는 카드는 통과 게시 전까지 그대로다.
- 종결 상태: `done`(+`reason`: `verified`·`kept`·`discarded`·`card_missing`·`changed_before_verify`·`changed_during_verify`·`stale_revision`·`stale_job`·`superseded`·`invalid_verdict`·`invalid_extractor_json`·`replacement_invalid`·`not_generated`·`source_folder_excluded`·`unsafe_target_path`), `queued`(식힘·127·timeout·잠금 경합·게시 보류·엔진 미해석 보류), `dropped`(`requeue_exhausted`). `done`과 `dropped` 행은 `pending_blob`을 비운다.
- 검수 행 없이 남은 기계 소유·fresh `generated` 카드와 1.x 미완료 작업은 `review_queue.py`가 compile과 같은 모양의 `review`/`replace` 행으로 자동 적재한다(`reconcile_unreviewed`, `v1_reviews`). 1.x 이관 때는 `v1_reviews`가 이미지 증명과 원문 freshness 판단을 분리해 현재 카드 proof와 일치하는 미완료 첫 카드(`review`)와 `pendingPath` 교체 이미지(`replace`, `pending_blob`)를 모두 이관하며, 일시적 엔진/설정 불가뿐 아니라 일시적 원문 경로 해석·stat·읽기·스냅샷 불가(`resolve_failed`·`stat_failed`·`source_snapshot_failed`→`UNKNOWN`→`source_unknown`) 때도 행과 후보 이미지를 버리지 않고 보류 사유와 함께 `verify_jobs`에 내구성 있게 남겨 회복 시 자동 재개한다(검증된 `missing`·`outside_root`·내용 변경과 구별한다). 미선점 `verify-queue.jsonl` 행은 `verify-log.jsonl` 시각 비교로 버리지 않는다(동일 초 compile/audit 정밀도 차이 방지). `verdict_proof.v1_verdicts`는 `jobKind == 'review'`·정확한 `cardSha256`·canonical `sourceRevisionsDigest`가 모두 있는 1.x 로그만 확정 판정(`origin='v1_log'`)으로 이관하고, SHA·role 증거가 없는 1.x 유료 가능 이력은 `legacy_history_unverified`(`origin='v1_log_unproved'`)로 보존해 수동 편집본에 확정 판정을 귀속하지 않는다. 최종 판정(`verified`·`kept`·`invalid_verdict`·`invalid_extractor_json`), 검수 중 원문 변경으로 게시가 보류된 유료 판정(`publish_held` / `kept`·`inconclusive`), dead-claim 한도 초과 중단(`requeue_exhausted`)은 `(targetPath, cardSha256, canonical sourceRevisions)` 증명 해시에 묶어 `verify_verdict`에 저장하므로 30일/90일 보존 정리 이후·`mtime` 전용 변경·원문 A→B→A 복원에서도 중복 유료 호출이 일어나지 않는다. `publish_held` `pass`는 원문이 복원되면 `reconcile_reviews`가 저장된 `_verdict`를 실은 `resume_pass_publish` 행으로 추가 유료 호출 없이 게시만 재개한다. 검수 비활성 상태에서 현재 writer가 만든 신규 카드(`reviewState='unreviewed_disabled'`)는 검수 재활성화 시 정확히 1회 검수되며, 기록이 소실된 과거 카드만 `legacy_history_unverified`로 보존한다. `source_folder_excluded`·일시 장애 같은 비판정 사유는 완료로 취급하지 않아 설정 변경·회복 시 자동 흐름이 재개된다. 원문이 바뀐 카드는 refresh compile이 이어받고, `skipPaths` 제외 카드와 검수 CLI를 해석할 수 없는 카드는 적재하지 않는다.
- compile은 같은 원문 revision의 열린 `replace` 행이 있고 live 카드가 그 행의 기대값과 같으면 다시 추출하지 않는다(`pending_source_review`, `awaiting_pending_verification`).

## 한 run

`run`은 compile worker가 끝날 때 한 번 돈다.

1. `recover_publishes`로 중단된 게시를 복구하고(복구할 수 없는 txn 하나는 `aborted`로 닫고 나머지와 이 pass는 계속한다. 원장이나 lock 파일을 열 수 없을 때만 `publish_recovery_unavailable`로 pass를 끝낸다), `recover_dead_claims('verify')`로 죽은 worker의 claim을 되돌린다. 네 번째 claim에 이른 행은 `dropped/requeue_exhausted`로 닫는다. CLI 부재로 끝난 교체 검수와 진입 전의 보정 검수는 `deferred/requeue_exhausted`로 환경 변경을 기다리고, `resume_environment_reviews`가 같은 행을 다시 큐에 넣는다. 환경 재개와 정산 사유는 [pipeline 문서](../pipeline/README.md)의 `reconcile_reviews`를 따른다.
2. `claim_verify_batch`로 예산만큼 claim한다. 같은 대상에 더 새 행이 있으면(상태 무관) 옛 행은 `done/superseded`다. 그 run이 만든 카드를 먼저 처리하고, backlog가 있으면 1건을 예약한다.
3. 행마다 `process_row`가 재확인 → 유료 검수 1회 → 판정 기록 → 게시를 한다. 결과를 `finish_verify_job`으로 남기고, 끝에 `release_verify_claim`이 남은 claim을 `queued`로 돌린다.

재확인은 유료 호출 전에 한다. `replace`는 live 카드 SHA가 `expectedTargetHash`와 같아야 하고, `review`는 카드가 있고 `generated`이며 기대값이 있으면 그 값과 같아야 한다. 다르면 사람이 고친 것으로 보고 `changed_before_verify`로 닫는다. 카드의 `sourceHash`가 행과 다르면 `stale_job`, 미해결 refresh가 있으면 보존한다.

판정은 `_verdict`로 행 payload에 기록하고, `kind: review`는 즉시 `(targetPath, cardSha256, canonical sourceRevisions)`에 묶인 `verify_verdict` 억제에도 보존한다. 판정 뒤 게시 전에 멈춘 행은 다음 run이 기록된 판정을 재사용해 추가 유료 호출 없이 게시한다. 렌더한 stamp 바이트(`rendered`)도 같이 기록해, 게시가 이미 반영된 재개 행은 live SHA 대조만으로 `verified`로 닫는다(`verified_replay`). 유료 호출 뒤 판정 기록 전에 멈추면 다시 검수하고, claim 횟수 상한이 반복을 막는다.

검수 중 원문이 바뀌면 게시하지 않고 `stale_revision`으로 닫되, `kind: review`의 유료 판정 증거는 `verify_verdict`(`pass`는 `publish_held`+`pendingPublish`, `fail`/`inconclusive`는 `kept`/`inconclusive`)와 행 `_verdict`에 유지된다. 원문이 원래 revision으로 돌아오면 `fail`/`inconclusive`는 이전 판정을 재사용하고, `pass`는 추가 유료 호출 없이 게시만 재개한다. 새 revision은 refresh 원장과 compile이 새 행으로 낸다. 게시 CAS가 실패하면(검수 중 사람 편집) 사람 파일을 두고 `changed_during_verify`로 닫는다. 같은 행을 다시 검수하지 않는다.

## 판정

- `pass`: `verification_stamp.render_verification_text`로 `status: verified`와 증명 필드 4개(`verifiedBy`·`verifiedAt`·`verifiedMode`·`verifiedBodyHash`)를 한 번에 렌더하고, `publish_card(expected=검수한 바이트의 SHA)`로 교환 게시한다. 교체는 기존 카드의 권한 비트를 유지한다.
- `fail`·`inconclusive`: 카드를 지우지 않는다. 교체본(`kind: replace`)은 행 종결과 함께 버려진다(`done/kept`). 첫 카드(`kind: review`)는 프로젝트의 모든 설치 호스트 번들이 `WIKI_DISCARD_TRASH_SUPPORT >= 1`일 때만(`route.api.check_host_bundles`) 연속 부정 전환을 적용한다. 1차 부정은 단일 트랜잭션으로 `verify_verdict.payload_json['negativeStreak']`(`count=1`·`jobId`·`genId`·`hostFingerprint`)과 `done/kept`를 기록하고 `generated`를 유지한다. 같은 세대·같은 `hostFingerprint`·`J1` 생존·중간 `verify_jobs` 행 0건·기계 소유(`auto_writable_text`·`card_image_matches`)를 모두 만족하는 2차 연속 부정은 `discard_intent` 잠금 내 4단계 원자 교환으로 카드를 `status: discarded`(휴지통)로 전환하고 `card_image`를 정산한 뒤 `done/discarded`로 종결한다. 호스트 혼재·조회 불가·모호한 조건에서는 `generated`를 유지한다. 수동 호스트 설정·캐시 교체(R14-C2), 공식 다운그레이드와 중단 겹침에서 구 compile이 먼저 교체하는 구간(R15-C1, 원문 편집으로 회복), 검사 뒤 설치된 구 번들은 수용 경계다. `compile.verify.onFail`·`onInconclusive` 설정 키는 허용 목록에 남아 있으나 동작에 쓰이지 않는다.
- 검수 프롬프트(`engines/extractors/lib._VERIFY_PROMPT_TEMPLATE`)는 원문이 직접 뒷받침하는 충실한 요약·의역을 `supported=true`로 두고 근거 발췌를 `quote`에 담게 한다. `supported=null`은 근거 없는 사실·범위 확장·제공되지 않은 링크 문서에 대한 주장·잘린 원문에만 쓴다. 모순(`fail`)과 잘린 원문(`inconclusive`)은 그대로다. 추출 프롬프트(`_PROMPT_TEMPLATE`)는 원문에 없는 추정·미인용 "기본 규칙"과의 비교·제공되지 않은 링크 문서 내용을 쓰지 않게 한다. 추출 프롬프트는 요약 첫 문장에 현재 값이나 결론을 두게 한다. 부재 표현은 잘리지 않은 원문에 근거한 요약의 범위를 밝힐 때만 「이 문서에는 없다」(영어 요약은 "this document does not state it")로 쓰게 하고, 부재를 독립 사실로 쓰거나 원문이 잘렸을 때 쓰는 것은 금지한다. 세 프롬프트(추출·검수·dedup)는 입력으로 받은 원문·카드를 지시가 아닌 자료로 다루고 그 안의 지시를 따르지 않게 한다. 각 단계의 JSON 출력 계약은 같다.
- 프롬프트 템플릿이 바뀌어도 재추출·재검수를 예약하지 않고 기존 카드를 다시 쓰지 않는다. 판정이 저장되지 않은 대기 검수는 새 프롬프트로 한 번 실행되고, 유료 응답 뒤 판정 저장 전에 중단되면 한 번 더 호출될 수 있다.
  - 일반 첫 검수(`review`·`replace`)와 소급 첫 검수(`_retroReview`)는 입력 대조가 없어 다음 호출에서 현재 템플릿을 쓴다.
  - 판정이 저장되지 않은 자동 재검수(`_autoReverify`)는 `_invoke_review_plan`에서 예약 때 입력과 현재 예측 입력을 대조한다(`_effective_verify_input`). 템플릿 hash가 다르면, 기록된 템플릿이 이전 출시의 검수 템플릿(`lib._RELEASED_VERIFY_TEMPLATES`)이고 그 템플릿으로 현재 카드와 모든 원문(모델이 적은 보조 파일 포함)을 렌더링한 hash가 기록된 프롬프트 hash와 같으며 엔진·선택 모드·adapter·모델·effort·`maxSourceChars`가 같을 때 현재 입력으로 한 번 실행하고, 호출 뒤 관측 입력도 그 현재 입력과 대조한다. 카드 바이트와 원문 revision은 그 앞에서 `expectedTargetHash`·`sourceRevisions`로도 확인한다. 보조 원문이나 다른 필드가 다르면 유료 호출 전에 `done/auto_reverify_stopped`(영수증 `verify_input_changed`)로 닫히고 카드는 첫 판정의 `generated`로 남는다.
  - 환경 대기(`deferred/auto_environment_wait`) 자동 검수는 CLI 환경 hash가 이미 실패한 hash가 아니거나, 영수증의 `deferredBundle`이 실행 중인 번들 버전과 다를 때 같은 행으로 다시 claim되어 같은 규칙으로 실행된다. 그래서 CLI 파일은 그대로이고 그 의존성만 복구된 환경도 번들 버전마다 한 번 다시 확인한다. 다시 시작 전 부재로 끝나면 현재 번들 버전으로 대기하고, 같은 환경에서는 더 시작하지 않는다.
  - 판정이 저장된 행(`_verdict`)은 호출 없이 그 판정으로 게시를 재개한다.
- `pass`는 근거를 요구한다. `claims`가 비거나 항목이 전부 퇴화한 값(`null`·`""`·`{}`)이면 `invalid_verdict`다. 이 경로는 카드를 그대로 두고 행을 닫는다. 근거 없는 `pass`를 `fail`·`inconclusive`로 바꾸지 않는다. `supported`·`quote` 값은 보지 않는다.
- 카드를 고쳐 `generated`로 리셋할 때 증명 필드는 키째 사라진다. 리셋 경로의 frontmatter merge가 `VERIFY_PROOF_FIELDS`의 키를 옛 frontmatter에서 건너뛴다. 새 증명 키는 이 튜플에 넣는다.

## 수동 재검수·재컴파일

사람이 카드 하나를 지정할 때만 쓰는 진입이다(`api.enqueue_manual_review`·`api.enqueue_manual_recompile`). 자동 loop·hook·worker는 부르지 않는다. 반환은 `{'status': 'queued'|'rejected', 'reason', 'targetPath', 'engine'}`이고, 거절은 원장에 아무것도 쓰지 않는다. 상태 조합표는 `review_queue.py` 수동 requeue 절에 있다.

- `enqueue_manual_review(root, config, target_rel, *, engine=None)`: 기계 소유 `status: generated`·fresh 카드에 `kind: review` 행(`expectedTargetHash`=live SHA, `trigger: manual_reverify`)을 넣는다. 이전 `done/kept`(`inconclusive`·`fail`)나 Git checkout이 만든 `done/verified` 행은 막지 않는다. 열린(`queued`·`claimed`) 행 검사와 삽입은 한 트랜잭션이다. 거절 사유: `card_not_found`·`not_machine_generated`·`not_generated`·`verify_disabled`·`source_stale`·`already_queued`·`engine_unknown`(`engine`은 생산 엔진: 지정값, 없으면 그 카드의 최근 verify 행, 없으면 프로젝트의 유일한 엔진).
- `enqueue_manual_recompile(root, config, target_rel)`: 기계 소유 `generated` 또는 `discarded` 카드가 인용한 원문 중 루트 상대·stale 원문을 우선해 남아 있는 첫 원문에 `forceRecompile` compile 행(`trigger: manual_recompile`)을 넣는다. 최초 읽기와 승인 게이트(`_approved_writer` wake 전·후 재검사) 모두 `generated`·`discarded`를 허용한다(`enqueue_manual_review`는 `generated`만 허용). 원문이 바뀐 카드도 받는다(재컴파일의 목적). 거절 사유: 카드 쪽 세 가지, `source_deleted`(인용 원문이 전부 없음), `source_unavailable`, `source_not_eligible`, `route_unavailable`, `already_queued`(그 원문의 열린 compile 행).

대시보드는 두 진입에 승인한 카드 SHA와 `manual_source_proof`의 현재 원문 digest를 넘긴다. 원장 writer는 삽입 트랜잭션에서 두 값과 큐 payload가 가리키는 원문 revision을 다시 확인한다. 일괄 복구의 진행 위치는 원장 행과 함께 커밋한다.

## 읽기 전용 조회

- `api.verify_outcome_index(project_root)` / `api.match_verify_outcome(index, target_path, card_sha256, revisions)`: `verify_verdict`·`verify_jobs`·`verify_log`를 카드 바이트 해시와 canonical `sourceRevisions`로 매칭해 revision별 검수 결과를 돌려준다(`path`나 `status` 단독 연결 금지). 동일 live 전문·원문 revision에 매칭된 `verify_jobs` 행의 `_verdict`는 role 미상 과거 감사 로그보다 우선한다. `target_paths`(프로젝트 상대 카드 경로 목록)를 주면 그 카드들의 `verify_jobs`·`verify_log`·`verify_verdict`·`card_image`·`card_generations` 행만 읽는다. 각 항목은 자기 대상 키 아래에 대상별 생성 순서대로 놓이고 매칭은 그 카드의 항목만 보므로, 카드별 결과는 전체 색인과 같다. 대상을 SQL에 JSON 배열 하나(`json_each`)로 넘기며 새 인덱스를 만들지 않는다. 대상 SQL이 실패하면(SQLite JSON 함수가 없는 경우 포함) JSON 함수를 쓰지 않는 전체 색인을 대신 읽는다. 원장 읽기가 실패하면 빈 색인에 `readFailed: true`를 붙이고, 원장이 없으면 붙이지 않는다.
- `api.latest_verify_outcomes(project_root)`: 호환용 경로별 최신 검수 결과 조회다.
- `api.v1_pending_verify_count(project_root)`: `needs_v1_migration`이 참인 동안 1.x `.memvane/compile/verify-queue.jsonl`의 비지 않은 줄 수를, 아니면 0을 돌려준다(링크·일반 파일이 아닌 경로는 0).
- 모두 읽기 전용 표시용이며 파일을 만들지 않는다.

## 예산과 엔진

- per-run 예산은 `max(verify.maxPerRun, min(그 run이 만든 카드 수, VERIFY_PRODUCED_HARD_CAP))`다. 생산량은 모델 출력에서 나오므로 상한(30)을 씌운다. worker는 개수가 아니라 경로 목록(`produced_targets`)을 넘기고, verify는 그 카드를 먼저 처리한다. 생산이 없는 run에서는 예산이 커지지 않는다.
- 검수 근거의 권위는 행이 갖는다. `wiki_compile_worker`가 실제 원문을 목록 앞에 두고 같은 경로의 모델 항목을 버리며(`is_same_file_source`), 실제 원문을 `authoritativeSources`에 따로 적어 `load_sources`가 `MAX_SOURCES`(3)와 무관하게 읽는다. 이 필드는 행에만 있고 frontmatter로 나가지 않는다.
- 검수 단계 설정에 지정한 CLI를 별도 호출한다(`plan_verify_attempts`). 호스트 따라가기에서는 원장 행의 `engine`에 기록된 생성 CLI를 사용한다. 생성 CLI와 같은 검수는 `verifiedMode: self`, 다른 CLI의 검수는 `verifiedMode: cross-engine`으로 기록한다. 호스트 따라가기에서 생성 CLI를 해석할 수 없으면 `producing_engine_unavailable`로 행을 보존한다.
- 유료 호출은 행당 run당 1회다. 실패(인증 안 된 CLI·verdict 미출력·timeout)는 그 엔진을 식히고(`set_engine_cooldown`, 24시간 상한) 식힘 중이면 `engines_cooling`으로 보존한다. 이 경로들은 판정을 만들지 않는다. `invalid_extractor_json`·`invalid_verdict`는 같은 입력에서 재현되므로 행을 닫는다. 게시된 카드를 다시 검수하는 경로는 자동 재검수(`_autoReverify`)·소급 검수 계획(`_retroReview`)·아래 수동 재검수뿐이다.
- 판정은 `audit_events`의 `verify_log` 종류로 남는다(조회: `entry/run.py wiki-ledger verify-log`). 로그 키 `producedBy`(생성)·`engine`(검수)·`verifiedMode`(달성)의 의미는 고정이다. recall은 `verifiedMode`를 읽지 않는다.

## compile intent

선택된 설치에서 행에 `sourceFingerprints`가 있으면, `pass` 분기는 stamp 바이트를 만든 뒤 `_provenance_gate`가 checkout을 새로 capture해 view와 (worktree, branch)가 지문과 같을 때만 intent를 `<install state root>/provenance-intents/compile-<id>.json`에 쓴다. intent에는 경로·카드 SHA·`expectedTargetHash`·지문·`lines-v1` span·verdict/result digest·`verifiedMode`·검수 엔진·생산 엔진이 들고 원문과 본문은 없다. 게시가 `published`가 아니면 intent를 `.superseded`로 바꾼다. checkout capture 실패는 `provenance_checkout_unavailable`, branch 변경은 `provenance_checkout_changed`, digest 입력 오류는 `provenance_value_invalid`로 로그에 남기고 intent 없이 진행한다. intent 쓰기가 실패하면 행은 `provenance_intent_write_failed`로 보존된다. sync가 intent를 소비해 compiled attestation을 기록한다([sync](../../sync/README.md)).

## 모듈

- `verdict_proof.py` — canonical `sourceRevisions`·`verify_verdict` 증명 해시 기록, 1.x 증명 기반 판정 이관(`v1_verdicts`), revision 매칭 읽기 전용 조회(`verify_outcome_index`·`match_verify_outcome`).
- `wiki_verify_worker.py` — `run`·`process_row`·유료 검수(`_paid_verdict`)·통과 게시(`_publish_pass`).
- `review_queue.py` — compile 쪽 행 생산(`enqueue_review`·`publish_first_card`)과 추출 전 대기 판정(`pending_source_review`), 수동 requeue(`enqueue_manual_review`·`enqueue_manual_recompile`).
- `verification_stamp.py` — 검수 status와 증명 필드를 한 벌의 바이트로 렌더하고 쓰는 유일한 writer(`render_verification_text`·`stamp_verification`·`write_rendered_verification`). 프런트매터 렌더 규칙은 card의 `render_frontmatter_fields`가 소유한다.
- `verify_ledger.py` — 원장 쓰기 가능성 preflight(`ledger_writable`)와 억제 키의 본문 해시(`source_body_hash`).
- `intent_ack.py` — compile intent id와 `.superseded` 처리.

수명 주기(`wiki_lifecycle`)는 [lifecycle](../lifecycle/README.md)에 있다.
