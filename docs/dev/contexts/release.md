# 버전 관리

### 버전 bump 체크리스트
릴리스 버전을 올릴 때는 모든 host manifest와 테스트 기대값을 같은 버전으로 맞춘다.

현재 영속 형식은 `stateFormat` 2이며 아래와 같다. 새 버전은 이 형식을 바꿀 수 있고, 바꾸면 업그레이드 때 이전 형식을 전환하거나 재구축한다. 이전 번들과의 혼재 실행은 지원하지 않는다([공통 개발 규칙](working-rules.md)의 하위 호환 기본). 아래의 `<state base>`는 `~/.local/state/memvane/v2`(`memvane/kernel/memvane_paths.py`의 `STATE_PARTS`)다.

- store·journal DDL, application id와 `user_version`.
- route·ledger·build·attestation JSON의 키 집합과 schema id.
- 프로젝트 settings 허용 키: `name`(필수), `skipPaths`, `diagnostics`, `contextLearning`, `sharedLearning`. `contextLearning`: `capture`(bool), `autoCycle`(bool). `sharedLearning`: `enabled`(bool), `root`(절대 경로 문자열), `profile`(`qmd-local-learning-profile-v1`만), `autoApply`(bool), `globalSelector`(bool). 학습 블록 모양이 틀리면 capture·autoCycle·shared를 끄고, 그 밖의 키가 하나라도 있으면 설정 전체를 빈 설정으로 본다.
- plan `scopeId`: 배열(`"fresh-wiki-only"`, 프로젝트 경로, 프로젝트 `st_ino`, settings 파일 sha256)의 compact JSON을 sha256한 값의 앞 32 hex. `st_dev`는 넣지 않는다(APFS는 부팅마다 장치 번호를 바꿀 수 있다). 재실행한 plan과 prepare가 기록된 `scopeId`와 같은 값을 내야 한다.
- initial build 기록 `build.json`(`memvane-initial-build-v1`)과 프로젝트 포인터 `<state base>/initial-builds/<프로젝트 루트 SHA-256 앞 32 hex>.json` 및 그 보관본 `retired-build-pointer.json`(`memvane-initial-build-pointer-v1`, 키 `schema`·`projectRoot`·`stateRoot`·`installId`).
- sync owner·`sync.lock`·wiki mutation lock 및 socket의 이름과 위치. 설치별 socket은 `<state base>/run/<설치 id의 SHA-256 앞 16 hex>.sock`이다.
- wake kind 집합(`laya-sync`·`laya-compile`·`learning`·`global-selector`·`auto`)과 target 모양(절대 경로), `recipe_id`·`profile_id` 입력. 1.x 호스트는 모르는 kind의 행을 남겨 두고, 출시 전 빌드가 남긴 `index`·`update`·`cleanup` 행만 `retired_kind` 사유로 지운다.
- vector recipe의 chunker 입력(`laya_qmd_chunking.mjs` 바이트와 `CHUNK_RULES`).
- 모듈 이름에서 `laya_` 접두를 제거하는 규칙의 예외로, 보호 파일·attestation에 기록된 `laya_local_embed_worker.mjs`와 vector recipe에 묶인 `laya_qmd_chunking.mjs`는 파일 이름을 유지한다.
- 사용자당 resident `service/`의 `service.lock`·`control.sock`·`successor.lock`·`service.pid.json`, protocol `1`, worker socket `w-<24 hex>.sock`.
- wake 큐 `runtime-wakes.sqlite3`의 위치·DDL과 `runtime-worker.lock`·`runtime-worker-handoff.lock`·`runtime-wake-timer.lock`.
- journal reader record의 필수 키 집합과 `store_format: schema3`·`schema3-ro-v1`·`selected-main-schema3-v1`.
- 프로젝트 포인터 `.memvane/route.json`·`.memvane/selection.json`, marker schema `memvane-selection-v1`.
- 프로젝트·설치 lock `.topical-publish.lock`·`laya-install.lock`·`.install-update.lock`·`initial-build.lock`, `reader-locks/<install>/reader-lifetime.lock`, 프로젝트 `.memvane/compile/`의 `.compile-run.lock`·`.card-write.lock`·`edit-inbox.jsonl.lock`.
- `<state base>`의 `layout.json` 바이트 `{"stateFormat":2}\n`과 `STATE_FORMAT` 기반 `same_major`·단조 증가하는 `writer_floor`·최고 plugin 버전의 비교 규칙.
- 카드 frontmatter 필드.
- 위키 원장의 보호 기록은 공용 DDL과 `(kind,key)` 키를 사용한다. 호환 reader는 알 수 없는 kind와 선택 필드를 보존한다. 아래 kind는 일반 `set_suppression` 대신 해당 작업의 트랜잭션 writer를 사용한다.
  - `verify_proof`는 `[targetPath,publishOrigin,proofDigest]` JSON 배열을 키로, proof digest를 `body_hash`로 쓴다. payload는 게시된 전체 카드 SHA, 원문 revision digest, 검수 결과와 게시 origin을 담는다.
  - 기본 `verify_verdict`는 카드 경로를 키로, 카드 SHA와 원문 revision을 묶은 proof digest를 `body_hash`로 쓴다. 선택적 `publishOrigin`은 판정을 게시 세대에 결속한다. 중단 행은 선택적 `engineEnvironment`에 당시 verifier 환경을 담는다. 통과 판정을 기록한 뒤 정산 재시도를 소진하면 `verdict: pass`와 `result: requeue_exhausted`를 함께 보존한다.
  - `supersession_proof`는 `[sourcePath,collection,sourceSha256,size]` JSON 배열을 키로, 원문 SHA를 `body_hash`로 쓴다. 기본 `supersession`과 같은 payload를 보존한다. 선택적 `anchors`는 대상 경로별 전체 SHA이며 `anchorsTruncated`가 참이면 anchor 재사용을 보류한다.
  - `provider_limit`은 엔진명과 오류 코드로 검색하며 reset 기한, probe 회수, 신뢰할 수 있는 `bannerReset` 및 계정·권한 지문을 저장한다. Codex의 `auth.json`과 Claude의 `.claude.json`·`.credentials.json`은 소유 및 크기를 확인한 뒤 메모리에서 파싱한다. 계정 ID·조직 ID·권한 scope만 각각 해시하고 토큰 값과 자격 파일의 원문을 지문·로그·원장에 남기지 않는다. `paid_attempt`는 작업·엔진·단계에 결속한 키와 입력 proof를 사용한다. 진입·중단·종결 및 일시 오류의 backoff를 남긴다. 선택적 `quotaDuplicate`는 이미 관측한 proof를 시간 탐침 소진 뒤 다시 호출하지 않도록 해당 엔진을 표시한다.
  - `permanent_deletion`은 확정 삭제한 보관본 digest를 키로, 전체 카드 SHA를 `body_hash`로 쓴다. 게시 origin, 원문 revision digest, 영수증, 관측한 Git 지문과 정산 여부를 보존한다. 선택적 `absenceBlocked`는 부재 증명이 막힌 Git 관측 지문이며, 같은 관측의 재탐색을 건너뛰는 데 사용한다. `retention.permanentDeletionCursor`는 영수증을 순회하고 `retention.absentProofCursor`는 오래된 카드 proof를 순회한다.
- `verify_jobs` payload의 `_publishOrigin`은 게시 세대, `_settlementRetry`는 정산 사유·due·실행 파일 지문(`engineEnvironment`) 및 이미 제안한 지문(`offeredEnvironment`)을 담는다. `_verdict.exchangeHeld`는 저장된 판정의 교환 보류, `reloadReason`은 재적재 사유, `_engineEnvironment`는 재평가 입력 지문이다. `deferred/requeue_exhausted` 교체 행은 기존 `pending_blob`과 job ID를 유지하며 사용할 verifier 환경이 바뀌면 재개한다.
- `discard_intent`의 선택 필드 `blockedSources`는 원문 경로·컬렉션·SHA를, `recoveryFailures`는 해소되지 않은 관측 횟수를 담는다. 대상별 복구와 게시 증명은 기존 intent 키·target·job·image 결속을 유지한다.
- 위키 파이프라인 원장 `.memvane/compile/wiki-pipeline.sqlite3`: application id `0x4D565750`, `user_version` 1, `auto_vacuum=INCREMENTAL`, 테이블 DDL(`pipeline_meta`·`refresh_events`·`compile_jobs`·`verify_jobs`·`audit_events`·`cooldowns`·`pipeline_fences`·`publish_txns`·`card_generations`·`suppressions`·`dedup_pairs`·`backfill_checkpoints`)과 `pipeline_meta` 마커 키(1.x cutover `migrated_from_v1_at`, 검수 행 1회 재적재 `review_reload_v1_at`), `verify_jobs` `kind: review` 행의 payload 모양(cutover 이관 행과 재적재 행도 compile이 쓰는 모양 그대로다). 훅은 이 파일을 열지 않는다.
- `suppressions`의 `supersession` 행은 키가 원문 경로, `body_hash`가 원문 SHA-256, payload가 `outcome`과 그 시도의 카드 경로 목록이다. 선택적 `anchors`는 대상 경로별 전체 SHA이며 `anchorsTruncated`가 참이면 anchor 재사용을 보류한다. 게시 이미지 불일치로 남긴 카드는 `heldCards`와 `reason`에 기록한다. 일시 실패는 원문의 `retireCursor`와 원장 `supersession.settleCursor`에서 이어간다. 출시 1.1.4~1.1.6의 보존 정리는 모르는 kind를 보존한다.
- 1.1.6에서 나이 정리는 비활성이다. 제품 lifecycle은 나이 정리의 파일 분리·삭제·영수증·호환 억제 행과 정리 전용 체크포인트를 만들지 않는다. 읽기 전용 preview는 `prune.enabled: false`, 적격 후보 수와 `wouldDelete: 0`을 반환한다. 활성화 전 벽시계 점프, 출시 worker 혼용 영수증, 분리 임시 파일 충돌, 재집계 뒤 외부 unlink, preview 호환 보류 누락을 해결해야 한다.
- 비활성 나이 정리의 `prune_intent`는 카드 경로를 키로, 카드 전체 SHA-256을 `body_hash`로 쓴다. payload는 `targetPath`·`tempName`(`.prune-<32 hex>.tmp`)·`inode`·`cardSha`·`revisions`·`state`(`prepared` 또는 `deleted`)다. `pruned_revision`의 키는 `<원문 경로>\n<sha256>`, `body_hash`는 원문 SHA-256이다. payload는 `revisions`를 제외한 같은 카드 정보를 담는다. `prepared`는 분리된 임시 카드의 inode와 해시가 일치할 때만 유효하다. 앞선 형식의 `prepared`는 증거 불충분으로 보류하며, 이미 확정된 `deleted`는 읽는다. 복구와 sync 요청이 끝나면 intent를 제거한다. 목록 변경은 `prune_census_changed`, 경로 충돌은 `prune_detach_conflict`로 기록한다.
- 정리 시험에서 writer를 활성화하면 현재 원문이 카드의 SHA와 같은 경우에만 원문을 영수증에 넣는다. 1.1.4~1.1.6 compile과 공유하는 `.compile-run.lock` 아래에서 기존 `verify` kind에 호환 행을 함께 쓴다. 키는 원문 경로, `body_hash`는 해당 원문의 UTF-8 SHA-256 앞 32자, payload는 `reason: pruned_by_age`·전체 `sha256`·`tempName`이다. 검수 설정이 비활성이거나 원문 전체가 추출기의 문자 예산보다 짧다는 증거가 없으면 `prune_legacy_guard_unproved`로 보존한다. 기존 검수 억제와 충돌하면 정리를 보류한다. 현 compile은 호환 행까지 함께 제거하며, 다른 원문 SHA, 원문 삭제 관측, 명시적 force·coverage 재생성이 기존 영수증을 끝낸다. 출시 worker는 기존 verify 계약으로 같은 바이트를 건너뛴다. 출시 worker에는 force·coverage의 호환 행 해제와 관측 연속성 판정이 없다.
- compile 큐의 payload는 선택적 `_sourceProofRetry`(`sha256`·`count`·`stages`)를 가질 수 있다. `count`는 같은 SHA에 적용하는 추가 시간 예산의 단계(0~2)다. 각 `stages` 항목은 선택 위키·원문·관측 상태 서명과 다음 카드 위치를 담는다. timeout은 큐에 남고, 증명이 완결될 때까지 refresh와 초기 backfill을 완료로 처리하지 않는다. 이전 `source_proof_deadline_held` refresh settlement는 24시간 뒤 다시 시도한다. 구버전 소비자는 커서를 판정에 사용하지 않는다. 후보 기록은 `pruned_same_revision`, `source_proof_deadline`, `wiki_store_capacity_near`, `wiki_store_capacity_unavailable`, `prune_suppression_unavailable`을 사유로 쓴다.
- compile 큐의 payload는 한도 탐침 판정에 쓰는 선택적 `_enqueuedNs`(새 원문 관측을 적재한 Unix 나노초)를 가질 수 있다. 반환 시 필드의 유무와 값을 보존한다. 필드가 없는 행의 판정에는 큐 위치인 `created_ns`를 사용한다.
- lifecycle의 scan-state `<key>-wiki-lifecycle.json`은 카드·git·원문 존재 상태에 묶인 `guardCensus`를 담는다. `<key>-wiki-prune-census.json`은 위키 서명·UTC 날짜·열린 검수에 묶인 나이 후보 위치와 날짜를, `<key>-wiki-source-census.json`은 위키 서명에 묶인 원문 삭제에 따른 카드 삭제(코드상 retire) 스캔의 위치와 카드별 revision을 담는다. 원문 삭제에 따른 카드 삭제의 `<key>-wiki-source-coverage.json`은 공유 원문의 후보를 확인한 결과와 원문 파일 지문을 담는다. 양성 결과는 탐색 순서에 쓰며 보관 전 실제 대체 카드를 확인한다. 보관 I/O 뒤 활성 카드를 제거하기 전에 대체 카드와 원문의 지문, 삭제된 원문의 부재를 다시 확인한다. dedup은 `<key>-wiki-dedup-index-v2.json`의 벡터 로드 위치와 최대 256개 멤버의 중심점을 담는 파일을 저장한다. manifest가 확정되면 그 범위를 벗어난 같은 캐시의 파일을 정리한다. dedup 비교의 다음 상대와 최고 점수는 `<key>-wiki-dedup.json`에 저장한다. 서명이 바뀌면 새 증거를 모은다. 이 체크포인트는 파생 상태이며 지워도 다시 만든다.
- 위키 lint의 scan-state `<key>-wiki-lint.json`: `version`(사실 추출·해석 규칙, 다르면 버린다), `input`(`[wiki collection 이름, 위키 지문]`), `result`(`missingRelated`·`ambiguousRelated`·`duplicatePairs`·`unreadable`·`cardCount`), `errors`(읽지 못한 카드의 rel), `checkedAt`(결과가 디스크와 맞음을 마지막으로 확인한 시각), 완주하지 못한 실행의 `reason`과 `partial`(rel별 `[stamp, readable, live, canonicalKey, identityKeys, related]`, stamp는 `st_dev`를 뺀 `[ino, mode, size, mtimeNs, ctimeNs]`). writer는 `wiki_lint` 하나이고 reader는 `wiki_lint`와 대시보드의 `lint_summary`다.
- `wiki_store_capacity_near`로 추출이나 게시를 미룬 compile 큐 행은 `_wikiCapacityHold: true`를 담는다. 집계 실패는 기존 표시를 보존한다. 받은 답변은 `suppressions`의 `capacity_answer` kind에 보관한다. 키는 선택 설치·컬렉션·원문 경로·SHA로 만든 바인딩의 해시이며, payload는 그 바인딩과 답변·쓰기 진행을 담는다. 1.1.4~1.1.6 보존 정리는 이 kind를 삭제하지 않는다. 현 worker는 큐를 확정한 뒤 같은 route·컬렉션·원문 경로의 활성 source 작업이 없거나 현재 원문 SHA가 답변과 다르다고 확인하면 답변을 지운다. 관측 SHA가 다르거나 비어 있는 활성 행은 현재 원문을 확인하며, 읽기 실패 시 답변을 보존한다. 초기 backfill은 `backfill_checkpoints`에서 cohort와 고정된 작업 입력으로 답변을 찾는다. Overview와 동기화 완료의 compile wake는 대기 표시를 읽는다.
- 비활성 나이 정리의 시계 증거 형식은 scan-state `<key>-wiki-prune-clock.json`이다. `lastSane`은 부팅 식별자·날짜 ordinal·monotonic 시각이고 `pending`은 부팅 식별자·안정성 확인 시작의 wall·monotonic 시각이다. 시계 보류는 `wiki_prune` 이벤트의 `prune_clock_ahead`로 기록한다. 완료 이벤트는 `outcome: deleted`·`reason: pruned_by_age`·`count` 한 행이다. 삭제 전의 재집계가 예산을 넘기면 `prune_mutation_deadline`으로 다음 run에서 잇는다.
- `suppressions`의 `card_image` 행은 키가 프로젝트 상대 카드 경로, `body_hash`가 frontmatter를 포함한 전체 파일의 SHA-256, payload가 `inode` 정수다. 새 카드나 소유가 증명된 이전 카드의 교체는 같은 트랜잭션에서 이 행을 쓴다. 출시 카드를 교체할 때 최초 생성부터 교체 직전 inode·전체 SHA까지 보존된 게시 체인이 일치하면 durable 이미지로 승격한다. 가역 삭제는 이미지나 남아 있는 게시 체인이 일치하는지 확인하고, 증거가 없으면 출시 1.1.6의 소유 판정을 적용한다. 출시 게시 체인의 불일치를 확인한 교체는 같은 트랜잭션에 `unowned_card` 행을 쓴다. 키는 프로젝트 상대 카드 경로, `body_hash`는 불일치한 교체 직전 카드의 전체 SHA-256, payload는 빈 객체다. 최초 생성까지 이어지지 않는 일치 체인은 소유 증거가 부족한 상태다. 확인한 불일치는 일반 삭제와 supersession에서 `held_ownership`으로 남긴다. 새 카드가 같은 경로에 실제로 생성될 때 새 이미지와 함께 불일치 행을 정리한다. 1.1.4~1.1.6 보존 정리는 이 kind를 보존한다. 비활성 나이 정리의 삭제 경로는 durable 이미지를 요구한다.
- compile, verify, dedup 라벨 전이와 lifecycle 원문 revision 보완에서 카드 이미지를 게시할 때 `updated`에 UTC 날짜(`YYYY-MM-DD`)를 기록한다.
- 훅 편집 inbox `.memvane/compile/edit-inbox.jsonl`의 행 모양 `memvane-edit-inbox-v1`: 한 줄에 JSON 객체 하나이고 키가 중복되면 그 줄을 버린다. 필수 키는 `schema`(`"memvane-edit-inbox-v1"`)·`state`(`"pending_refresh"`)·`eventId`(비어 있지 않은 문자열, 흡수의 멱등 키. 제품 writer는 32 hex를 쓴다)·`sourcePath`(프로젝트 상대 경로, 절대 경로와 `..` 금지)·`ts`(시간대가 있는 ISO 8601 시각. 제품 writer는 UTC `Z`를 쓴다)·`engine`(비어 있지 않은 문자열)이다. 그 밖의 키(1.1.2 private refresh 행의 키 포함)는 읽지 않는다. 조건에 맞지 않는 줄은 malformed로 세고 건너뛴다. worker가 흡수 중에 쓰는 이름 `edit-inbox.jsonl.consuming-<token>`, 카드 게시 temp 이름 `.publish-<txid>.tmp`.
- 조회 CLI `entry/run.py wiki-ledger <dedup-pairs|dedup-skip|verify-log|audit <kind>> [--json]`의 출력 키(로그 조회에 사용한다): `dedup-pairs` `{index, pageA, pageB, score}`(`index`는 `wiki-dedup-resolve --index`), `dedup-skip` `{pageA, pageB, hashes}`, `verify-log`·`audit`는 로그 payload.
- attestation `providerRelativePath`와 onboarding artifact sha map에 기록되는 provider 파일 상대 경로(`memvane/provider/adapters/local_embed_provider.py`·`laya_local_embed_worker.mjs`)와 접두사 `memvane/provider/adapters/`. 정의는 `memvane/kernel/bundle_paths.py` 한 곳이다.
- 재봉인 호환 기록 `provider-reattest.json`: schema `memvane-provider-reattest-v1`, 키 `schema`·`attested`·`current`·`attestedIdentity`·`currentIdentity`·`outcome`·`timeNs`. 정체성 키는 `modelSha256`·`tokenizer`·`chunkerSha256`·`chunkRules`·`dimension`·`metric`·`pooling`·`normalization`·`maxTokens`다. 쌍별 기록 `provider-reattest-pairs.json`: schema `memvane-provider-reattest-pairs-v1`, 최상위 키 `schema`·`records`, 각 행 키 `attested`·`current`·`attestedIdentity`·`currentIdentity`·`outcome`·`timeNs`. 쌍별 정체성은 v1 키에 `queryTemplate`·`documentTemplate`·`contextMargin`을 더한다. 각 쌍은 `worker`·`provider` SHA를 담고 최대 16행이다.
- compile intent(`<install state root>/provenance-intents/`)의 필수 키 집합(`kind`·`viewId`·`targetPath`·`cardSha`·`expectedTargetHash`·`sourceFingerprints`·`sourceSpans`·`verifiedMode`·`verifyEngine`·`producingEngine`·`verdict_digest`·`result_digest`), 이름의 id 입력, 결과 접미사(`.consumed`·`.rejected`·`.superseded`). 추가 키는 허용한다: consumer는 필수 키만 읽고 나머지는 무시하며, `result_digest`는 필수 키로만 계산한다. 한 호스트의 verify worker가 쓴 intent를 다른 1.x 호스트의 sync가 소비한다.

명시적인 Selector 체크포인트 전환은 학습 namespace의 `manual-selector-switch.json`에
`memvane-manual-selector-switch-v1` 의도와 프로젝트·namespace 경로, 이전과 선택한 포인터·영수증을 기록한다.
현 학습 worker와 수동 전환은 같은 적용·포인터 잠금으로 기존 포인터·영수증·binding의 합의를 복구한다.
이전 1.x worker는 이 의도를 읽지 않으며, 합의된 포인터와 증명은 기존 형식으로 읽고 쓴다.
현 worker는 이전 worker가 다른 유효한 포인터나 영수증을 먼저 커밋하면 남은 의도만 제거한다.
아직 적용하지 않은 평가 모델의 명시적 전환은 기존 후보 적용 저널에 선택적 `manual: true`를 기록한다.
이전 1.x resident는 수동 점수 조건을 이해하지 못해 커밋 전의 해당 적용을 거절한다.

계정 전역 Selector는 `<learning_state_base>/global-selector/`에 활성 포인터(`active-checkpoint.json`), 적용 저널(`global-apply.json`·`global-applications/`), 일정(`global-schedule.json`), 이력·소비 원장(`global-selector.sqlite3`)을 기록한다. 1.x 프로젝트별 `<live-selection>/<hash>/active-checkpoint.json`과 `stateFormat` 2·`reader-lifetime.lock` 계약은 유지하며, 이전 1.x 호스트는 `global-selector` wake 행을 보존한다.

로컬 대시보드의 `preferences.json`은 `memvane-ui-preferences-v1` 필드 집합을 유지한다.
코멘트 opt-in은 별도의 `feedback-preferences.json`에 저장하고 파일이 없으면 OFF다.
명시적 읽기 전용 실행은 `serve-policy.json`으로 이어지며 실행 중인 서버의 `server.json` 스키마는 유지한다.

계약 밖의 파생물(없거나 깨지면 다시 만들거나 0부터 세고, 지워도 된다): `<install state root>/vector-cache/`(vector arena. 레코드·헤더 모양을 바꾸면 `vectorcache.types.FORMAT`을 올리고 같은 번호로 모양을 바꾸지 않는다. 더 높은 번호의 arena는 건드리지 않는다), `<install state root>/linked-reoffer.json`, `<install state root>/edit-recall-sessions/`(24시간 단명 세션 카드 기록 `<sha256(session id)>.json`과 compact/clear 시 생성되는 `<세션 파일>.reset.<nonce>` 마커), `<state base>/wake/runtime-wake-progress.json`(wake 큐 compile 진척 기록), `<state base>/wake/runtime-host-inventory.json`(설치 목록과 실패 재시도 시각), `<state base>/wake/`의 `runtime-worker.busy.json`·`compute.busy.json`(잠금 경합의 첫 관측 시각)과 `*.busy.reported`(보고한 보유 표시), 같은 폴더 `runtime-worker.lock`·`compute.lock` 안의 보유자 기록, 프로젝트의 `.memvane/compile/wiki-retrieval/cards.sqlite`(카드 FTS 캐시, 어휘 순회 표시 `dedup_cursor`와 내용별 완료·상대 기록 `swept`), 학습 namespace의 `apply-failures.json`·`worker-retry.json`·`rollback-announce.json`(되돌리기의 `rolled_back` 행을 아직 남기지 못한 적용, 없으면 남길 행이 없다)·`trainer-footprint.json`(trainer 명령별 측정 peak RSS, 없으면 시작 승인이 policy `maxRssMib`를 쓴다), 로컬 웹 대시보드 상태 `$HOME/.local/state/memvane/v2/ui/`(`server.json`·`server.lock`·`preferences.json`·`auto-open-state.json`·`comments.json`·`comments.lock`. 없으면 기본 preferences로 읽고 서버를 새로 띄운다), 사용자 공통 위키 모델·effort 설정 `~/.config/memvane/extractor-settings.json`(`XDG_CONFIG_HOME` 절대 경로 지정 시 그 아래 `memvane/extractor-settings.json`), 호스트별 teacher 모델·effort 설정 `~/.config/memvane/teacher-model-settings.json`, 사용자 공통 프롬프트 검색 게이트 설정 `~/.config/memvane/search-need-settings.json`(`XDG_CONFIG_HOME` 절대 경로 지정 시 그 아래 `memvane/search-need-settings.json`, 없거나 형식이 틀리면 기본값을 사용한다).

프로젝트 전용 색인 정리는 `<state base>/auto-context/project-cleanup/<installId>.json`에 관측·실행 의도·완료 영수증을 기록한다. 비공개 `memvane-project-cleanup-v1`은 관측과 DB 범위 거래를 읽으며 `memvane-project-cleanup-v2` 거래는 `arena` 범위와 설치 전용 cache 이미지까지 담을 수 있다. v2에서 분리한 arena 파일은 증명된 `vector-cache/` 디렉터리 안에 `.project-cleanup-<token>-<file>` 이름으로 유지한다. cache 밖의 파일도 원래 디렉터리 안에서 같은 이름 규칙을 쓴다. 8e52ee43의 v1 전용 loader는 v2를 거절하고, 현 loader는 진행 중인 v1 거래와 완료 영수증을 기존 범위대로 읽는다. 다른 1.x 수동 정리의 `.removing-*`, 기존 `stateFormat` 2·잠금·wake 계약은 유지한다.

resident service가 기록하고 `install.api.project_cleanup_status`가 읽는다. 파일 삭제 단계인 `purging`과 보류된 `interrupted`는 조회에서 `interrupted`로 표시한다. 완료 파일의 부재가 증명되기 전에는 `completedAt`을 쓰지 않는다. `purge_irreversible`은 복원에 필요한 DB 이미지가 이미 제거되어 원래 이름으로 복구할 수 없는 경우다. `project_relocated`는 macOS에서 프로젝트 폴더가 다른 위치나 휴지통에 남아 있어 보존하는 경우이고 회차마다 다시 관측한다. `registry_pending`은 기존 레지스트리 관측이 분리 조건을 입증할 때까지 보존하는 경우다. `vectorCache`의 `not_checked`는 관측 중이거나 v1 영수증인 행, `absent`는 거래의 cache 조사에서 대상이 없던 행, `preserved`는 cache 증거나 예산이 부족해 범위에서 제외한 행, `included`는 실행 의도에 arena 이미지가 남은 행, `removed`는 검증된 세 파일까지 완료한 영수증이다. 알 수 없는 실행 의도와 파일은 보존한다.

임베딩 정체성(모델·토크나이저·chunker·차원·pooling·정규화·최대 토큰 길이·질의 및 문서 템플릿·context 여유)이 바뀌면 재빌드가 필요하다. 실행 방식만 바뀌면 백그라운드 sync owner가 정체성을 확인하고 재봉인한다.

봉인 대상인 worker나 provider adapter가 바뀐 릴리스는 직전 버전의 worker·provider SHA 쌍과 해당 코드에서 확인한 정체성을 알려진 이전 쌍 표에 넣는다. 모르는 쌍은 거절한다.

릴리스마다 `memvane/learning/context_learning/teacher_model_tiers.py`의 tier 표(Claude 모델 id, Codex slug 순서와 effort)를 각 호스트의 현재 모델·가격 문서와 다시 대조하고, `RELEASE`를 그 릴리스 버전으로 맞춘다.

- `package.json` — project/npm version
- `plugin.json` — root AGY/Gemini plugin metadata
- `plugin.yaml` — Hermes Agent plugin metadata
- `.claude-plugin/plugin.json` — Claude plugin metadata
- `.codex-plugin/plugin.json` — Codex plugin metadata
- `.claude-plugin/marketplace.json` — Claude marketplace entry
- `.agents/plugins/marketplace.json` — Codex marketplace entry
- `tests/plugin-manifest.test.mjs` — 위 매니페스트와 `teacher_model_tiers.RELEASE`의 버전이 `package.json`과 같은지, Codex marketplace plugin source의 `ref`가 `v<version>`인지 단정한다

`.agents/plugins/marketplace.json`의 plugin source는 `ref`로 출시 태그를 가리킨다. 릴리스 커밋이 버전과 함께 `ref`를 올리고, 그 커밋을 머지한 직후 같은 커밋에 태그를 push한다. 머지와 태그 push 사이에는 태그가 없어 Codex의 새 설치와 갱신이 실패하고 기존 설치본은 그대로 남는다. 같은 버전 재출시의 태그 이동은 설치본을 스스로 바꾸지 않는다. 절차와 Claude entry의 차이는 [release.md](../../release.md#codex-release-tag)를 따른다.

제품이 받는 외부 바이트는 변하지 않는 주소와 해시로 고정한다. 주소 목록과 다운로드 호출은 `tests/structure/static.test.mjs`가 단정한다.

버전 변경 후 최소 `npm run test:focused -- tests/plugin-manifest.test.mjs`를 실행한다. 릴리스 전 검사와 전체 CI의 시점은 [Release Checklist](../../release.md)를 따른다.
