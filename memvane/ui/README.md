# UI

로컬 웹 대시보드의 백엔드다. `127.0.0.1`에만 바인딩하는 사용자 단위 싱글톤 HTTP/SSE 서버, 읽기 전용 조회 DTO와 사용자 설정·모델 선택 엔드포인트, `entry/run.py ui` 명령을 담는다. 설계는 [로컬 웹 대시보드 설계](../../docs/design-local-web-ui.md)를 따른다. 계층 번호는 12이며 다른 도메인의 `api.py`·`types.py`와 `memvane/kernel/`만 import한다. `memvane/host/`와 `hermes_adapter/`는 이 도메인을 import하지 않는다.

구현 파일은 `api.py`, `types.py`(값·상수, I/O 없음), `overview_check.py`(Overview의 명시적 재스캔과 view 확인), `view_probe.py`(연결 worktree view 준비 여부), `platform_io.py`(상태 경로·0600 파일·잠금·프로세스·브라우저 오픈), `preferences.py`, `comments.py`(피드백 코멘트 저장·조회·변경), `settings_handlers.py`(사용자 공통 위키·정답지 모델 및 검색 게이트 설정 HTTP 핸들러), `auth.py`, `sse.py`, `lifecycle.py`, `local_client.py`, `read_adapters.py`, `wiki_adapters.py`, `wiki_list_cards.py`(위키 목록의 카드 행과 generated 요약), `wiki_card_digest.py`(위키 목록 카드 digest의 서버 메모리 캐시), `wiki_generated_summary.py`, `recall_adapters.py`, `runtime_adapters.py`, `wake_details.py`, `action_runner.py`, `project_settings.py`, `wiki_actions.py`, `action_handlers.py`, `server.py`, `cli.py`다.

## 상태 파일

`<state base>/ui/`(`memvane_paths.state_base(home) / 'ui'`, 0700)에 둔다. 모두 1.x 계약 밖 파생물이라 지워도 된다.

- `server.json`(0600, schema `memvane-ui-server-v1`): `pid`·`port`·`bundleRoot`·`bundleVersion`·`startedAt`·`instanceNonce`·`controlSecret`. 일반 기동에서는 서버가 listen한 뒤 직접 쓰고, 브라우저 인계에서는 이전 서버가 준비된 후보의 기록을 게시한다. 종료할 때는 자기 `instanceNonce`가 기록된 경우에만 지운다.
- `server.lock`: 기동·교체를 직렬화하는 `flock`.
- `preferences.json`(0600, schema `memvane-ui-preferences-v1`)의 기본값은 `autoOpenOnSessionStart: false`, `autoOpenScope: onboarded_sessions`, `idleShutdownMinutes: 30`, `autoOpenCooldownMinutes: 240`, `reconnectGraceSeconds: 10`, `readOnlyDefault: false`다. `readOnlyDefault`는 이전 버전 호환용 값이다. 없거나 형식이 틀리면 기본값으로 읽는다.
- `feedback-preferences.json`(0600)에 `feedbackCommentsEnabled`를 저장한다. 파일이 없거나 유효하지 않으면 OFF다. API와 CLI는 이 값을 기존 preferences와 함께 반환한다. `preferences.json`에 섞인 코멘트 설정은 읽을 때 무시하고 유효한 기존 설정을 저장할 때 제거한다.
- `preferences.lock`으로 현재 버전의 설정 쓰기를 직렬화한다. 기존 설정과 코멘트 설정을 함께 바꾸면 기존 설정을 먼저 원자적으로 저장한 후 코멘트 설정을 별도로 저장한다. 두 번째 저장이 실패하면 기존 설정의 변경은 적용되며 같은 요청으로 재시도할 수 있다. v1.1.9와 v1.1.10은 기존 설정 파일만 읽고 쓴다. 이 버전들이 기존 설정 파일에 동시에 쓰면 마지막 파일 교체가 적용된다.
- `serve-policy.json`(0600)은 명시적으로 요청한 읽기 전용 실행을 기록한다. 자동 기동과 교체 시 이 제한을 승계하고, 플래그 없이 포그라운드의 `serve`를 실행하면 해제한다.
- `auto-open-state.json`(0600): `lastAutoOpenAt`·`lastUserClosedAt`.
- `comments.json`(0600, schema `memvane-ui-comments-v1`)은 사용자가 대시보드에서 남긴 UI 피드백 코멘트(`id`·`status`·`body`·`context`, 화면 요소는 `context.element`)를 저장한다.
- `comments.lock`은 코멘트 생성·수정·삭제를 직렬화하는 `flock`이다.
- 코멘트 파일의 일반 저장 상한은 512 KiB다. 이보다 큰 기존 파일은 8 MiB까지 읽고 삭제하거나 내용을 줄일 수 있다. 일반 상한을 초과하면서 크기가 줄지 않는 저장은 `409 ui_comments_limit_reached`로 거절한다.

시험 프로세스(`QMD_SETUP_GUARD_FIXTURE=1` 또는 `MEMVANE_TEST_RUNTIME_ROOT`)는 HOME이 계정 실제 홈이면 이 디렉터리를 읽거나 쓰지 않고(`ui_fixture_live_home`), 브라우저를 열지 않는다.

UI Python focused 검사는 각 묶음을 별도 가드에서 실행한다.

```bash
npm run test:focused -- memvane/ui/tests/run.test.mjs
npm run test:focused -- memvane/ui/tests/run-wiki.test.mjs
```

## 수명주기

`lifecycle.ensure_server`는 `server.lock` 아래에서 기록된 서버의 pid 생존과 `GET /api/internal/status`의 `instanceNonce` 일치를 확인해 재사용한다. 실행 중인 번들보다 버전이 엄격히 높거나(`version_key` 비교, `bundle_lifecycle.newer`와 같은 규칙) 실행 중인 `bundleRoot`가 사라졌거나 손상됐을 때만 drain 후 교체한다. 같은 버전이나 낮은 버전의 호스트는 기존 서버를 재사용한다. 새 서버는 `python3 -B`, `DEVNULL`, `close_fds=True`, 새 세션으로 분리 기동한다.

SSE 연결이 0개이고 마지막 연결 종료 후 `reconnectGraceSeconds`가 지났으며 마지막 요청 후 `idleShutdownMinutes`가 지나면 서버가 스스로 종료한다. 설치 캐시에서 실행 중일 때는 30초마다 최신 설치 번들을 확인해, 무접속 상태에서 상위 버전이 설치되면 `bundle_upgraded`로 자동 종료하고 접속 중이면 `bundle_update_available` SSE와 상단 `재시작` 버튼(`POST /api/upgrade`)으로 새 번들 전환을 안내한다. 모든 호스트에서 제거되면 `bundle_uninstalled`로 종료한다.

브라우저의 재기동 요청은 새 번들을 별도 loopback 포트에 준비한다. 같은 브라우저가 새 탭에서 일회용 코드와 기존 세션 쿠키를 제출하면 후보는 인증 응답 본문에 일회용 확인 값을 돌려준다. 새 탭이 응답 본문을 읽고 같은 쿠키와 확인 값을 제출하면 후보는 기존 세션을 승계한다. 기존 세션 쿠키는 그대로 사용한다. 기존 서버는 인계 시작 후 20초 안에 인증과 후보의 활성화 준비를 확인하고 `server.lock` 아래에서 `server.json` 교체를 시작한다. 마감 전에 시작한 교체는 파일 쓰기와 원자적 교체가 끝날 때까지 잠금을 유지하며, 후보는 기록과 일치하는 공개 결과를 따른다. 후보 서버 기록과 기존 쿠키의 해시는 인계 중에만 비공개 임시 디렉터리에 둔다. `--read-only`는 다음 실행에 전달하고 개발 체크아웃 상태는 새 서버에서 다시 평가한다.

| 시점 | `server.json` 소유자 | 종료 요청과 실패 처리 |
|---|---|---|
| 후보 준비 중 | 기존 서버 | 종료 요청을 받은 기존 서버는 후보를 회수하고 종료한다. 준비나 잠금 획득 기한이 지나면 기존 접속을 유지하고 재시도할 수 있다. |
| 공개 쓰기 중 후보 기한 경과 | 교체가 끝날 때까지 기존 서버 | 후보는 `server.lock`에서 공개 판단을 다시 읽는다. 잠금이 사용 중이면 판단을 기다리고, 자기 기록이 공개됐으면 활성화한다. 잠금을 잡았는데 공개되지 않았으면 후보만 철회한다. |
| 공개 판단 중 기존 프로세스 종료 | 마지막으로 교체가 끝난 기록 | 기존 프로세스 종료를 확인한 후보는 기록을 다시 읽는다. 자기 기록이면 활성화하고 그 밖의 경우 후보만 종료한다. |
| 후보 공개 및 이전 서버 종료 중 | 준비를 확인한 후보 | 이전 레코드로 도착한 `user_stop`은 이전 서버가 후속 프로세스까지 종료한다. 새 레코드로 도착한 `user_stop`은 새 서버가 이전 서버의 종료를 확인하고 종료한다. |
| 인계 완료 | 새 서버 | 기존 브라우저 세션을 새 포트에서 사용하고 `user_stop`은 새 서버를 종료한다. |

SSH·headless 환경에서는 브라우저 재기동 요청에 `ui_upgrade_manual_required`를 반환한다. 기동·브라우저 열기·접속 확인에 실패하거나 다른 브라우저 프로필이 열리면 기존 세션과 포트를 유지하고 재시도할 수 있다. 수동으로 전환하려면 새 버전 번들 디렉터리의 터미널에서 `python3 -B entry/run.py ui open --no-open`을 실행한다. SSH에서는 명령이 안내하는 포트로 포워딩하고 터미널의 수동 접속 URL을 120초 안에 한 번 사용한다. 브라우저 재기동 응답에는 이 URL이나 인증 정보가 포함되지 않는다.

## 요청 보안

- `Host`는 정확히 `127.0.0.1:<port>` 또는 `localhost:<port>`여야 한다(정적 파일 포함).
- `/api/health`를 뺀 모든 `/api/*`는 `X-MemVane-UI: 1`이 필요하다. `Sec-Fetch-Site`가 있으면 `same-origin`, `Origin`이 있으면 페이지 origin과 같아야 한다.
- 브라우저 엔드포인트는 `POST /api/auth/exchange`로 1회성 code(`secrets.token_urlsafe(32)`, 60초 또는 수동 URL 120초, 한 번만 소비)를 `memvane_ui_session` 쿠키(`HttpOnly; SameSite=Strict; Path=/`)로 바꾼 뒤 쓴다. 최근 16개 세션을 LRU로 유지한다.
- `/api/internal/*`는 `server.json`의 `controlSecret`을 `X-MemVane-Control`로 보내야 한다(`hmac.compare_digest`).
- 모든 응답에 `Cross-Origin-Resource-Policy: same-origin`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, `Referrer-Policy: no-referrer`를 붙이고 HTML에는 CSP를 더한다.
- 요청 본문은 1 MiB, 동시 요청은 32개, SSE 연결은 16개까지다(초과 시 각각 `413`·`503`·`429`). `OPTIONS`·`DELETE`·`PATCH`·`HEAD`는 `405`다.

`local_client.py`는 `socket.create_connection(('127.0.0.1', port))` 위의 HTTP/1.1 요청(`Connection: close`)만 보낸다.

## 엔드포인트

| 경로 | 인증 | 내용 |
|---|---|---|
| `GET /api/health` | 없음 | `{"status": "ok"}`만 |
| `POST /api/auth/exchange` | code | 세션 쿠키 발급 |
| `GET /api/session` | 세션 | 번들 버전, SSE 수, 설치 캐시 여부, 읽기 전용(`readOnlyReason`), preferences |
| `GET /api/overview`, `POST /api/overview/reconcile` | 세션 | 레지스트리 스냅샷(GET은 `reconcile=False`, POST는 재스캔과 view 확인 뒤), 설치별 24시간 요약, 경고 배너, 카드 수(`verified`·`generated`·`discarded`·`pending`, `discarded > 0`일 때 KPI `휴지통 N`). POST는 hot journal이나 진행 중인 재스캔이 있으면 `409`다. 아래 「Overview 경고」를 따른다. 증명된 main 노드의 `wikiLint`는 마지막 [위키 lint](../wiki/lifecycle/README.md) 결과(네 개수·`checkedAt`·`interrupted`)이고 lint가 꺼진 프로젝트는 `null`, 결과를 읽다 실패한 프로젝트는 `{unavailable: true}`(「위키 점검 확인 불가」)이며 다른 프로젝트와 나머지 값은 그대로 나온다 |
| `GET /api/installs/<id>/summary` | 세션 | SLO 줄, summary 줄, 위키 원장 대기 수 |
| `GET /api/installs/<id>/recalls` | 세션 | `recall`·`recall.edit` 타임라인(`hours`·`limit`·`outcome`·`host`·`target`). 프롬프트 검색 게이트 판정(`needMode`·`needDecision`·`needRule`)과 `search_not_needed` 사유를 함께 표시 |
| `GET /api/installs/<id>/recalls/edit?request=…` | 세션 | 연결이 활성 상태임을 확인하고 그 설치에 기록된 편집 Recall의 사례 ID로 비공개 학습 DB에서 캡처된 텍스트를 읽는다. 학습 실행 잠금을 사용하지 않는다. |
| `GET /api/installs/<id>/errors?details=0\|1` | 세션 | 오류·거절 행. `details=1`에서 상세 진단을 재조립하거나 wake 보류의 기록 코드·소요 시간·회차 집계를 표시 |
| `GET /api/targets/<targetId>/wiki` | 세션 | 위키 카드 목록(`status`·`q`·`limit`, `CARD_SCAN_LIMIT=20000`)과 원장 요약·`generatedSummary`(`queuedJobs`·`runningJobs`·`deferredJobs`·`publishHeld`·`haltedJobs`·`legacyUnverified`·`awaitingQueue` 포함)·`pipelineStatus`(`verifyDropped` 포함)·`dedupStatus`·`retiredCount`(보관 스캔 후 단일 원장 스냅샷으로 확인한 디렉터리 영속성 확정 영수증)·`retiredUnconfirmedCount`(미확정 영수증·대기 intent·롤백·영수증 없는 보관 복구본). `status=discarded`(「휴지통」) 필터는 휴지통 카드만 열거하며 기본 `all`과 다른 필터에서는 `discarded` 카드를 제외한다. 카드마다 `wiki.card.check_card`의 `stale` 판정과 `staleReason`(`source_deleted`: 원문 파일 없음, `source_changed`: 해시 불일치), revision 증명 기반 검수 결과(`verifyVerdict`·`verifyResult`·`verifyJobState`·`verifyJobReason`, 없으면 `null`)를 준다. `result=publish_held`는 `verdictPassedMismatch`가 아닌 `publishHeld`(정상 게시 보류)로 집계한다. `status=pending`은 실제 열린 검수 작업이나 게시 트랜잭션이 있는 카드만 포함하며, 대기열 등록 전·중단(`requeue_exhausted`와 판정 없는 정산 사유 `review_*`)·이전 이력 미확인(`legacy_history_unverified`) `generated` 카드는 대기열이나 `reverifyEligible`로 오분류하지 않는다. `unknown` 판정은 stale이 아니다. 목록은 카드 전체를 목록이 맞춰 보는 카드(한도가 찰 때까지의 카드와 그 뒤 앞 2 KiB에 generated 접두가 있는 카드)만 읽어 파싱하고, 한도 뒤 카드는 그 카드에 닿은 시점의 앞 2 KiB로 판정한다. 카드 전문은 보관하지 않는다(검색어 비교 직후 버린다). 접두 검사와 카드 바이트에서만 나오는 값(status·제목·토큰·출처·카드 SHA)은 `wiki_card_digest`가 카드 파일의 변경 식별자(`st_dev`·`st_ino`·`st_size`·`st_mtime_ns`·`st_ctime_ns`)별로 서버 메모리에 두고 다시 쓴다. 읽기 전 `lstat`, 끝 구성요소 no-follow로 연 fd의 읽기 전후 `fstat`, 읽은 뒤 `lstat`가 모두 같고 `min(크기, 요청 길이)`를 읽었을 때만 그 바이트를 쓴다. 식별자나 길이가 맞지 않은 읽기는 한 번 더 읽고, 그래도 안 되거나 읽는 중 파일이 사라지는 등 오류가 나면 그 바이트를 버리고 그 요청에서 읽지 못한 카드로 둔다. 바뀐 지 `RACY_SECONDS`(2초)가 안 된 카드, 검색어 비교용 전문 읽기, 예산을 넘는 항목은 캐시하지 않으므로 다음 요청이 다시 읽는다. 항목은 64 KiB(`sys.getsizeof` 합)까지 보관하고 더 크면 접두 검사만 남긴다. 요청 하나가 모으는 항목과 전체 캐시는 각각 48 MiB까지이고, 캐시는 루트 8개까지 최근 목록 순으로 남긴다. 원문 freshness·skipPaths·검수 결과는 요청마다 계산한다. 카드만으로 한도가 정해지는 필터(`all`·`verified`·`generated`·`discarded`·`over_budget`·`hidden`, 검색어 없음)는 맞춰 보는 카드의 원장 행만 `verify.verify_outcome_index(target_paths=...)`로 한 번 읽고, 원장·원문·검색어가 한도를 정하는 경우(`pending`·`stale`·`q`)나 계획에 없던 카드가 나타나면 전체 색인을 한 번 읽는다. 대상 SQL은 SQLite JSON 함수를 쓰고, 실패하면 전체 색인으로 대신 읽는다. 목록이 부르는 검수 색인 읽기는 요청당 최대 두 번이다(대상 SQL이 실패해 전체 색인으로 대신 읽으면 원장 접근은 그 SQL 시도만큼 더 늘어난다). 그리고 실패한 읽기(`readFailed`)는 앞서 읽은 결과를 덮지 않는다. 원장 요약에는 `v1PendingMigration`(1.x cutover 대기)과 `v1VerifyQueueCount`(1.x `verify-queue.jsonl`의 대기 줄 수)가 들어 있으며, 둘은 SQLite 원장이 아직 없어도 채워진다 |
| `GET /api/targets/<targetId>/wiki/card?rel=` | 세션 | 카드 메타데이터(`verified`·`generated`·`discarded`)·auto 블록·관리 블록 밖 내용·연관 카드·근거 위치, `stale`·`staleReason`, revision 증명 기반 검수 결과 `verifyOutcome`(`verdict`·`result`·`reasons`·`engine`·`ts`·`jobState`·`jobReason`). `related`는 `[{name, rel}]`이며 `rel`은 [card 도메인의 규칙](../wiki/card/README.md)으로 카드 하나가 정해질 때만 있다. 화면은 `rel`이 있는 항목만 링크하고 목록에서 대상을 추측하지 않는다. 해석에 쓰는 산 카드의 `canonicalKey`는 `wiki_card_digest`의 `identity` 항목에 두며, 서버의 첫 해석만 전 카드를 읽는다 |
| `GET /api/targets/<targetId>/wiki/source?rel=&highlights=` | 세션 | 체크아웃 경계(`O_NOFOLLOW`) 내 원문 파일과 강조 범위 |
| `POST /api/targets/<targetId>/query-playground` | 세션 | 부작용 없는 dry run(`prompt`·`useSemantic`·`useSelector`·`searchNeed`) 4단계 비교 및 프롬프트 검색 게이트(`searchNeed`) 결과 표시 |
| `GET /api/runtime` | 세션 | wake 대기열(read-only), resident 증명·worker, 계정 전역 Selector 상태(`globalSelector`). 디스크 집계 없이 즉시 응답하며 `disk`는 빈 배열 |
| `GET /api/runtime/resources` | 세션 | 학습·자동 유지보수의 공통 실행 기준과 현재 OS 자원 스냅샷. 실행 잠금이나 큐를 사용하지 않는다. |
| `GET /api/runtime/disk` | 세션 | 디스크 사용량. 60초 TTL 프로세스 캐시를 쓰고 `?refresh=1`이면 다시 집계(`refresh`는 `0`·`1`만, 그 밖은 400 `refresh_invalid`) |
| `GET /api/installs/<id>/learning`, `POST /api/installs/<id>/learning/check` | 세션 | 프로젝트의 실제 Recall 적용 Selector 범위(`selectorScope`·`selectorReason`·`profileKind`·`manualSelectionAllowed`·`globalSelector`·`effectivePointer`), 사례 수집·제외 요약(`captureSummary`), teacher(`callsToday` 최근 24시간 라벨링 호출 수 + `queued` 대기 수), 집계 범위(`learningEventCoverage`), explicit/synthetic 경로의 승격 게이트·지표 조회(`GET`은 `check_invariants=False` 경량 읽기 전용). `POST .../learning/check`는 `check_invariants=True` 체크포인트 해시 기반 개발 진단 API로 호환성을 유지하며 일반 대시보드 UI에서는 호출하지 않는다 |
| `GET /api/installs/<id>/learning/models`, `POST /api/installs/<id>/learning/models/select` | 세션 | explicit/synthetic 프로젝트의 Selector 체크포인트와 점수 조회, 확인한 revision에 한해 모델 변경(기본 전역 Selector 경로는 `global_selector_managed`로 제한) |
| `GET /api/wiki-extractor-settings/models?cli=…` | 세션 | 지정한 CLI의 모델 목록 조회 |
| `GET /api/teacher-model-settings`, `POST /api/teacher-model-settings/model`, `POST /api/teacher-model-settings/effort` | 세션 | 사용자 공통 정답지 모델·effort의 호스트별 선택과 지원 목록을 조회하거나 변경 |
| `POST /api/wiki-extractor-settings/cli`, `POST /api/wiki-extractor-settings/model` | 세션 | 사용자 공통 위키 CLI·공통 모델 또는 단계별(phase) 모델 설정 |
| `POST /api/wiki-extractor-settings/effort` | 세션 | CLI별 생성·검수·중복 검토 effort 설정 |
| `GET /api/wiki-extractor-settings` | 세션 | 사용자 공통 위키 CLI·공통 모델·단계별 모델(phaseModels)·effort 조회 |
| `GET /api/search-need-settings`, `POST /api/search-need-settings/mode` | 세션 | **설정** 탭의 **프롬프트 검색 게이트** 카드에서 전역 모드(`on`·`shadow`·`off`) 및 `MEMVANE_SEARCH_NEED` env override 상태를 조회하거나 변경 |
| `GET /api/events/stream` | 세션 | SSE(`heartbeat`·`session_started`·`events_updated`·`runtime_updated`·`bundle_update_available`·`comments_updated`·`server_draining`) |
| `PUT /api/preferences`, `POST /api/upgrade`, `POST /api/shutdown` | 세션 | preferences 변경, 상위 번들로 재기동, 서버 종료 |
| `GET /api/comments`, `POST /api/comments`, `POST /api/comments/update`, `POST /api/comments/delete` | 세션 | UI 피드백 코멘트 목록·생성·상태/본문 수정·삭제(`feedbackCommentsEnabled: true`일 때만 쓰기 허용, 기본 꺼짐 시 `403 ui_comments_disabled`) |
| `POST /api/targets/<targetId>/actions/sync` | 세션 | 수동 `laya-sync` wake 큐잉 (`entry/run.py ui action-sync`) |
| `GET /api/targets/<targetId>/actions/settings`, `POST .../preview`, `POST .../apply` | 세션 | minimal `.memvane/settings.json`(`skipPaths`·`diagnostics`) 카드 영향 미리보기 및 `previewSha256` 승인 저장 |
| `POST /api/targets/<targetId>/actions/wiki-reverify/preview`, `POST .../apply` | 세션 | main 체크아웃 카드 하나의 수동 재검수(`enqueue_manual_review`). 「이전 이력 미확인」 카드는 미리보기의 `warning`에 이전 검수 가능성과 검수 1회 비용을 표시한다. 본문 `{"rel"}`(apply는 `previewSha256` 추가), apply는 `entry/run.py ui action-wiki-reverify`로 위임 |
| `POST /api/targets/<targetId>/actions/wiki-recompile/preview`, `POST .../apply` | 세션 | main 체크아웃 카드 하나의 수동 원문 재추출(`enqueue_manual_recompile`). 형식은 `wiki-reverify`와 같고 `action-wiki-recompile`로 위임 |
| `POST /api/targets/<targetId>/actions/wiki-reverify-bulk/preview`, `POST .../apply` | 세션 | main 체크아웃 내 적격 `generated` 카드 일괄 재검수(`action-wiki-reverify-bulk` 위임, 신규 등록 시 `laya-compile` wake 1회). 「이전 이력 미확인」 카드는 제외 |
| `POST /api/targets/<targetId>/actions/wiki-recompile-bulk/preview`, `POST .../apply` | 세션 | main 체크아웃 내 적격 `generated` 카드 일괄 재추출(`action-wiki-recompile-bulk` 위임, 신규 등록 시 `laya-compile` wake 1회) |
| `POST /api/targets/<targetId>/actions/restore/preview`, `POST .../apply` | 세션 | main 체크아웃 온보딩 해제(`restore-index-origin`) |
| `POST /api/actions/cleanup/preview`, `POST .../apply` | 세션 | 해제된 설치 상태(`state-cleanup`) 또는 임베딩 런타임 세대(`gc-index-runtime`) 정리 |
| `POST /api/actions/wiki-trash/preview`, `POST .../refresh-inventory`, `POST .../apply` | 세션 | 위키 휴지통 비우기(Overview 전체 프로젝트). 아래 「위키 휴지통 비우기」를 따른다 |
| `POST /api/installs/<id>/actions/learning/teacher/preview`, `POST .../apply` | 세션 | 프로젝트 기본 네임스페이스 Teacher ON/OFF 전환 |
| `POST /api/installs/<id>/actions/learning/rollback/preview`, `POST .../apply` | 세션 | 직전 Selector 모델 롤백(`restore-previous-model`) |
| `/api/internal/status`·`code`·`shutdown`·`session-started` | control secret | CLI 제어 |

`ui/dist/`가 없으면 `/`는 안내 HTML을 주고 API는 그대로 동작한다.

학습 집계는 설치 이벤트의 현재 파일과 `.1`·`.2` 세대를 최신순으로 최대 8 MiB 읽는다. 순환 또는 읽기 예산 때문에 집계 기간 시작점까지 닿지 않거나 로그의 누락이 확인되면 `learningEventCoverage.teacher24hPartial`·`capture7dPartial`에 표시한다. 보관된 정답은 호출을 일으킨 `parked` 행의 시각에 한 번 집계한다. 보관 답을 재사용하는 `parked_answer`와 전송 없이 소진된 `gold_attempts_exhausted`는 호출 수에 넣지 않는다.

기본 학습 승인 갱신의 혼합 상태를 재승인 대상으로 정산하면 프로젝트 학습 응답은
`selectorScope: disabled`와 `selectorReason: renewal_reapproval_required`를 반환한다.
학습 화면의 Selector 비활성 안내에 제외 사유가 표시된다.

## 위키 휴지통 비우기

Overview의 전체 프로젝트 보기(프로젝트 미선택)에서 쓰기 가능 모드일 때만 **휴지통 비우기** 버튼이 보인다. 대상은 등록된 활성 main 체크아웃마다 플러그인이 소유한 `status: discarded` 카드(`card_image` 일치, `prepared` discard intent 없음)와 `.memvane/compile/retired-wiki/` 최상위의 일반 `.md`·`.json` 보관본이다. 삭제(코드상 retire) 영수증 원장(`retirement.receipts.v1`)은 그대로 둔다. 구현은 `memvane/wiki/lifecycle/wiki_trash*.py`이고 UI는 `action-wiki-trash-*` 하위 명령으로 위임한다.

- `preview`(30초): 호스트 CLI를 실행하지 않는다. 휴지통이 있는 프로젝트마다 `host-inventory` 캐시가 현재 `records_stamp`와 정확히 맞아야(`check_host_bundles(mode='cached_exact')`) 모든 호스트 번들의 `WIKI_DISCARD_TRASH_SUPPORT`를 확인한다. 캐시가 없거나 맞지 않으면 `refresh_required`, 이전 번들이 설치돼 있으면 `blocked`/`wiki_older_host_installed`, `CLAUDE_CONFIG_DIR`·`CODEX_HOME` 재배치 등으로 판정할 수 없으면 `blocked`/`wiki_host_inventory_unavailable`이고 그 프로젝트는 승인 계획에 들어가지 않는다. 진행 중인 v1 삭제 intent가 있거나 원장을 읽을 수 없으면 `skipped`(`pending_retire_intents`·`ledger_untrusted`)다. 파일은 no-follow FD로 읽어 `(ino, size, mtimeNs, sha256)`로 봉인하고, 다음 파일을 읽기 전에 남은 파일 수(256)·바이트(64 MiB)·시간 예산을 예약한다. 한 번에 담지 못한 항목은 `remaining`으로 보고하고 다음 미리보기가 봉인한다. 앞 프로젝트가 예산을 다 써 하나도 봉인하지 못한 프로젝트는 `deferred`/`preview_budget`이고 `partial: true`다. 카드 탐색이 2만 개 한도나 시간 예산에 걸려 끝나지 않은 프로젝트도 `deferred`/`preview_budget`·`partial: true`이며, 그때까지 찾은 카드는 봉인해 승인 계획에 넣는다. 파일 읽기는 봉인할 크기보다 1바이트까지만 더 읽어 커진 파일을 `changed`로 판정한다. 한 프로젝트의 원장·기록·트리를 읽다 난 오류는 그 프로젝트만 `skipped`/`preview_failed`(`detail`에 예외 이름)로 남기고, 호스트 기록을 읽지 못한 경우(`OSError`)는 재시도 가능한 `blocked`다. 봉인 계획은 서버 메모리에 최대 4개 보관하고 응답에는 `previewSha256`만 준다.
- `refresh-inventory`: 휴지통이 있고 `refresh_required`이거나 재시도 가능한(`retryable`) `blocked` 프로젝트에 대해 공식 `plugin list --json`(호스트당 120초)을 HTTP 요청 밖 백그라운드 subprocess 하나에서 실행하고 `202`(`refreshing`·`already_running`)를 바로 준다. 시간 초과·실패는 `(targetId, host, records stamp)`별로 600초 동안 기억해 미리보기가 `refresh_failed`(`host_inventory_unavailable`, `refreshFailure`, `retryable`)로 보여 주고, 그동안에도 다시 확인을 요청할 수 있다. 기록이 만료되거나 stamp가 바뀌면 `refresh_required`로 돌아가고, 성공하면 기록을 지운다. 이 상태들은 삭제를 승인하지 않는다. 다른 프로젝트가 비울 수 있는 상태여도 재확인이 필요한 프로젝트가 있으면 확인 창에 **호스트 설치 목록 다시 확인** 보조 버튼이 함께 보인다.
- `apply`(60초): `previewSha256`로 서버에 보관한 계획을 한 번만 쓴다. 계획이 없으면(서버 재시작 포함) `409`/`wiki_trash_preview_expired`다. 증명되지 않은 대상의 프로젝트는 `skippedProjects`/`target_unproved`이고 그 파일 수는 `skippedFiles`에 더한다. 계획 digest나 호스트 경로 env(`HOME`·`HERMES_HOME`·`CLAUDE_CONFIG_DIR`·`CODEX_HOME`)가 다르면 `wiki_trash_preview_changed`로 아무것도 지우지 않는다. 프로젝트마다 `card_write_lock`→`mutation_lock`을 최대 2초 안에 non-blocking으로 잡고(못 잡으면 `deferredProjects`/`lock_busy`), 잠금 안에서 route(선택 route가 없거나 `installId`가 다르면 `route_changed`)·`wikiPath` 루트(`wiki_root_changed`)·호스트 fingerprint·카드 삭제 영수증 원장을 다시 확인한다(`skippedProjects`). 선택 sync owner가 바쁘면(`owner_busy`) 그 프로젝트는 `deferredProjects`로 넘기고 남은 파일은 `remainingFiles`에 남는다. 파일은 프로젝트 루트부터 모든 디렉터리를 no-follow로 다시 열어 봉인 값·`discarded` 상태·소유가 모두 같을 때만 지우고, 다르면 `skippedChanged`로 남긴다. 32개 배치마다 잠금 안에서 디렉터리 `fsync`, 잠금 밖에서 카드가 지워진 프로젝트의 `laya-sync` wake를 낸다. 배치 도중 예외가 나도 이미 지운 카드의 wake와 남은 파일 수는 남는다. 호스트 경로 env는 상대 경로여도 그대로 자식에 넘겨 route의 재배치·미검증 판정을 받는다. 작업 예산은 35초이며 다음 파일 전에 남은 시간·바이트를 확인해 넘으면 `status: partial`·`remainingFiles`로 돌아온다.

수용 경계: 사용자가 호스트 설정·캐시 파일을 직접 바꾸거나 되돌리는 경우(R14-C2), 확인 뒤 이전 번들이 설치되는 경우(#285), 공식 다운그레이드 중 중단된 폐기를 이전 compile이 먼저 덮는 경우(R15-C1), 캐시 확인과 봉인 fingerprint를 묶는 두 읽기 사이에 설치가 바뀌었다가 원상 복구되는 경우(R15-T1). 한 번의 읽기·unlink·`fsync` 안의 native I/O 정지는 기존 crash 경계이며 끝난 배치는 유지되고 나머지는 다음 미리보기가 다시 봉인한다.

## 조회 경계

`read_adapters.py`는 쓰기·잠금·프로세스 기동을 하지 않는다. `targetId`는 main checkout이 `<installId>`, 연결 worktree가 `<installId>:<target_root SHA-256 앞 12 hex>`다. 요청마다 레지스트리 행으로 후보 경로를 찾고 `journal.api.select_route`로 route 상태·`installId`·`scopeId`를 다시 증명한 뒤에만 그 설치의 파일을 읽는다. Overview는 git 프로세스를 실행하지 않는다. main checkout은 연결 worktree 탐색 없이 증명하고, worktree 행은 레지스트리 행으로 나열하며, 브랜치명은 체크아웃 루트에서 위로 올라가며 처음 만난 `.git`의 `<gitdir>/HEAD`를 `O_NOFOLLOW`로 4 KiB까지 읽어 `<name>`·`detached@<short7>`·`non-git`·`unknown`으로 표시한다. 탐색은 git의 기본 탐색처럼 파일 시스템 경계에서 멈추고, HOME 아래 루트는 HOME 위로 올라가지 않는다(코어 `checkout_view._dotgit`은 `/`까지 올라가지만 경계 너머에서는 `git rev-parse`가 실패해 브랜치를 얻지 못한다). 저장소 하위 폴더 프로젝트는 그 저장소의 브랜치를 보인다. `non-git`은 그 범위에 `.git`이 없다는 뜻이다. 브랜치와 카드 수는 루트 디렉터리가 있는 `active` 행만 읽고, 그 밖의 행은 `unknown`이며 프런트가 상태 라벨로 바꿔 보인다.

체크아웃 노드(main·worktree)의 `viewState`는 레지스트리 status·reason과 route 증명으로 정한다. `ready`(active, 증명됨), `proof_failed`(루트는 있으나 route 재증명 실패), `unreadable`(active인데 루트를 관측할 수 없음, 예: 권한 거부), `path_missing`(`missing_pending`, `detached/missing`, 루트가 사라진 active 행), `released`(`detached/released`·`detached/withdrawn`), `moved`(`detached/root_moved`), `conflict`, `unknown`(그 밖의 status·reason 조합)이다. `stateReason`은 `proof_failed`의 사유 코드, `unreadable`의 errno 이름, `unknown`의 `<status>/<reason>`을 담는다. main은 Overview가 실시간으로 증명하고, 증명을 건너뛴 행(`max_installs` 초과)은 레지스트리의 `proof`(`unproved:<code>`)를 쓴다. 연결 worktree의 `view_preparing`은 서버의 마지막 view 확인(「Overview 경고」)이 준비 중이라고 본 `ready` 행에만 붙는다. 프런트는 `path_missing`·`released`·`moved`·`conflict` 행을 기본으로 숨기고 "해제되었거나 없는 체크아웃 n개 보기" 토글(사이드바·Overview 공용, 브라우저 localStorage에 저장)로 펼친다. 토글 툴팁은 경로 없음 main이 최초 소실 뒤 24시간과 60초 이상 떨어진 관측 2회를 거쳐 등록 해제되고 전용 색인은 별도 확인(연결 체크아웃·다른 설치의 참조와 증거 확인)을 통과하면 자동 정리된다고 적는다(숫자는 `memvane/registry/memvane_registry.py`의 `MISSING_GRACE_SECONDS`·`OBSERVATION_GAP_SECONDS`·`MISSING_OBSERVATIONS`). 선택된 행과, 보이는 worktree가 남은 숨김 main(그룹 머리)은 늘 보인다. `ready`·`view_preparing`이 아닌 행은 서버 target 증명에 실패하므로 선택과 Wiki·Recall 바로 가기를 막고 툴팁에 상태를 적는다. 이벤트 행은 `diagnostics.api`의 가시성 규칙(`diagnostic.part`·저장된 `prompt.text` 제외)을 거친다.

숨긴 main을 펼치면 `missing_pending`에는 재확인 대기를, `detached/missing`에는 등록 해제 확정을 표시한다. 첫 소실 관측 시각이 있으면 24시간 뒤의 레지스트리 재확인 기준을 브라우저의 로컬 시각으로 표시한다. 자동 정리 상태와 예정·완료 시각은 설치 ID와 프로젝트 경로가 둘 다 일치하는 설치 API의 조회 결과에서 가져온다. 해당 상태가 없으면 색인 보존을 표시하고, 조회에 실패하면 자동 정리 상태 확인 불가를 표시한다. 같은 설치의 연결 worktree에는 main과 색인을 공유한다는 표시를 붙인다.

## Overview 경고

`GET /api/overview`는 재스캔·view 확인·스레드를 시작하지 않는다. 레지스트리 스냅샷(`reconcile=False`)과 서버 메모리의 마지막 view 확인 결과를 읽는다. 서버 배경 작업은 없다. 읽기의 main route 증명과 registry 연결은 기존 경로를 그대로 쓰므로, hot rollback journal이 있는 main store나 registry DB를 읽기가 되돌릴 수 있다.

`POST /api/overview/reconcile`(`overview_check.py`)은 `상태 재스캔` 버튼과 자동 재스캔이 함께 사용한다. 요청 안에서 다음 순서로 한 번 확인한다.

1. registry DB 옆에 `-journal`·`-wal`이 있으면 DB를 열기 전에 거절한다. 설치 base(`<state base>/installs`)의 어느 설치든 `store.sqlite`·`journal.sqlite` 옆에 `-journal`·`-wal`이 있어도 거절한다. route는 `<설치 base>/<installId>/store.sqlite`만 증명하고, registry backfill은 미등록 설치를 찾으러 이 base를 훑는다. 그래서 이 검사는 등록 행의 상태(활성·`missing_pending`·스냅샷 행 상한 밖)나 등록 여부와 상관없이 재스캔이 열 수 있는 store를 모두 덮는다.
   - 검사는 route의 규칙을 따른다. base는 symlink가 아닌 디렉터리이고 자기 정규 경로여야 한다(조상에도 symlink가 없다). 끊어지거나 순환하는 링크도 `precheck_unavailable`이다. 소문자로 바꾸면 설치 ID(32자 hex)가 되는 이름은 그 소문자 이름으로 조회한다. 대소문자를 구분하지 않는 볼륨에서는 route의 소문자 경로가 대소문자만 다른 디렉터리에 닿기 때문이다. 사용자 소유이고 그룹·기타 권한이 없는 디렉터리만 본다. route는 그 밖의 디렉터리를 열지 않는다.
   - base는 symlink를 따라가지 않는 descriptor로 backfill과 같은 상한(`MAX_BASE_ENTRIES`, 4,096항목)까지 읽는다. sidecar는 정확한 이름으로 조회하므로 읽기 권한이 없는 설치 디렉터리도 확인한다.
   - `-journal`·`-wal`이 있으면 `409`, `code: hot_journal`, 안내 문구(`error`), 그 경로(`paths`)다. 확실히 없다고 말할 수 없으면(base를 열지 못함, 상한 초과, "없음"이 아닌 조회 실패) `409 precheck_unavailable`이다.
   - 거절은 그 파일들을 열지 않는다. 검사 직후 생긴 sidecar는 보지 못한다.
2. 기본 예산(행 32개·백필 32개·2초)의 `registry.api.reconcile`을 한 번 돌린다.
3. 연결 worktree view를 확인한다(아래).
4. 새 Overview를 돌려준다.

한 서버에서 확인은 한 번에 하나다. 진행 중에 들어온 요청은 `409 check_running`으로 거절한다. 수동 재스캔의 거절 이유는 배너에 "재스캔 보류"로 보인다. 거절과 실패는 gate가 POST를 붙잡은 동안 처리한다. `check_running`이면 409 응답 뒤 GET으로 한 번 다시 읽고, 이미 대기 중인 GET이 있으면 하나로 합친다. `hot_journal`·`precheck_unavailable`이면 GET이 같은 DB를 열 수 있으므로 지금 화면을 그대로 둔다. 거절 전에 요청된 갱신(대기 중인 GET, 숨은 탭이 미룬 GET, debounce 타이머)도 모두 버린다. 거절 뒤에 받은 SSE 갱신은 평소대로 GET을 보낸다. 색인 동기화 예약이나 체크아웃 연결 해제가 성공하면 GET 한 번으로 Overview를 갱신한다. 새 프로젝트는 `memvane:setup` 스킬이나 에이전트에 대한 자연어 요청으로 온보딩한다. setup 경로가 레지스트리를 직접 갱신한다.

프런트는 탭마다 Overview GET을 하나만 보낸다(`overviewRefresh.ts`의 gate). SSE 갱신은 500ms debounce를 거쳐 gate에 들어가고, 요청 중에 온 갱신은 끝난 뒤 한 번으로 합친다. 재스캔 POST가 도는 동안에는 GET을 시작하지 않는다. 그동안 온 갱신은 POST 결과를 적용한 뒤 한 번 받는다. 그래서 POST보다 늦게 끝난 GET이 POST의 새 결과를 덮지 않는다. GET은 탭이 보일 때만 시작한다. 숨은 동안의 갱신과, 숨은 사이에 차례가 온 후속 갱신은 대기 하나로 남았다가 `visibilitychange`나 focus 때 한 번 받는다. 탭끼리는 합치지 않으므로, 보이는 창 둘은 같은 이벤트에 한 번씩 받는다.

- **등록 정보**: 레지스트리가 `absent`·`busy`·`recovery_required`면 경고한다. 쓰기 가능한 서버의 보이는 탭이 `stale`을 읽으면 자동 재스캔을 조용히 요청한다. 탭이 다시 보일 때도 재스캔 여부를 판단한다. 탭당 수동·자동 요청을 합쳐 한 번에 하나만 보내며, 거절되거나 최신 스냅샷을 얻지 못하면 10분 이상 기다린 뒤 자동 재시도한다. "등록 정보가 오래되었습니다" 배너는 자동 시도가 실패한 뒤에만 보이며 자동 재시도 중에는 숨긴다. KPI는 "오래됨"을 표시한다. 카드 헤더의 수동 재스캔 버튼은 read-only 모드에서도 쓸 수 있으며, `busy`·`recovery_required`에서 숨긴다.
- **준비 중인 연결 worktree**: 지난 24시간에 `view_preparing` recall이 있었던 설치의 `ready` 연결 worktree를 재스캔 때 확인한다.
  - 상한과 순서: 한 번에 최대 16개를 보고, 지난 재스캔이 멈춘 다음 worktree부터 돌아가며 본다. 재스캔 뒤 결과가 있는 worktree가 후보보다 적으면 `view_check_partial`을 띄우고, 다음 재스캔이 나머지를 잇는다. 이유는 16개 상한, 시간 예산, 판정 불가다. 문구는 "연결 worktree N개 중 M개의 상태를 확인했습니다"다. M은 이번 재스캔 뒤 결과가 남아 있는 수이고 시도한 수가 아니다. 이번 재스캔에서 판정하지 못한 것이 있으면 "이번 재스캔에서 K개는 판정하지 못했습니다"를 덧붙인다.
  - 시간 예산: 새 확인은 시작 뒤 10초 안에서만 시작한다. worktree마다 남은 예산에서 최대 2초를 linked route의 git과 deadline을 받는 journal 읽기에 넘긴다. route의 store identity 대기, reader 재증명, store header·head 읽기는 각자의 상한을 따른다. 그래서 POST 응답은 10초에 진행 중이던 확인 하나의 그 상한만큼 더 걸릴 수 있다.
  - 확인 방법: recall이 검색 전에 하는 읽기와 같다. linked route를 증명하고, `journal.api.resolve_endpoint`(공유 reader lifetime, journal 복구 없음)로 main checkout의 reader를 얻고, `journal.api.pin_schema3(..., pin_view=False)`로 그 worktree view의 head만 확인한다. 등록 행이나 게시 head가 없으면 준비 중이다. main store 옆에 `-journal`이 있으면 판정하지 않는다. sync wake는 내지 않는다.
  - 표시: 준비 중인 worktree마다 경로를 적은 `view_preparing` 안내(`target` 범위)를 띄우고, 그 노드의 `viewState`를 `view_preparing`으로 바꾼다. 결과는 10분 동안 보인다. 다음 재스캔에서 그 worktree를 다시 확인하면 그 결과로 바뀌고, 판정하지 못하면 지난 결과를 버린다.
  - 아직 확인하지 않았거나 결과가 지난 worktree가 있는 설치에는 "최근 24시간에 연결 worktree의 recall N회가 컨텍스트 없이 끝났습니다. 그때 위키 색인을 준비하는 중이었습니다. 상태 재스캔을 실행하면 지금 준비 중인 worktree를 확인할 수 있습니다."(`view_preparing_unchecked`, 설치 범위)를 재스캔 버튼과 함께 띄운다.
- **자원 미룸**: `laya_vector_*_resource_deferred` 메모는 설치마다 `laya_vector_resource_deferred` 한 줄로 모아 "머신 부하가 높아 recall N회가 벡터 대신 키워드 검색만 사용했습니다."라고 적는다. 24시간과 1시간 모두 prompt(`recall`)·편집(`recall.edit`) 행을 세며, 한 행은 이유와 메모에 미룸이 몇 개 있어도 한 번이다. 기본은 안내(`info`)이고 최근 1시간에 10회 이상이면 경고(`warn`)다. 배너는 이 안내와 `view_preparing` 계열을 범위의 종류와 전체 ID(`install:<installId>`, `target:<targetId>`)마다 따로 한 줄씩 보여, 같은 설치의 두 worktree나 ID 앞부분이 같은 두 설치도 횟수·경로·심각도가 펼치지 않아도 보인다. 그 밖의 `laya_vector_*` 코드는 코드별 경고로 남고 메시지는 24시간 횟수다.

## 명령

`entry/run.py ui {open,status,stop,serve,pref,comments,action-sync,action-settings-apply,action-wiki-reverify,action-wiki-recompile,action-wiki-reverify-bulk,action-wiki-recompile-bulk}`. 모든 명령은 stdout에 JSON 하나를 쓴다. `open`의 `url`에는 1회성 code가 없다. 브라우저를 열지 않았을 때(`--no-open`, 헤드리스·SSH·시험 환경, 오픈 실패)만 120초 `manualUrl`을 준다. `serve`는 포그라운드 실행이며 사람이 보는 터미널(stderr)에만 수동 접속 URL을 한 번 출력한다. `action-sync`·`action-settings-apply`·`action-wiki-reverify`·`action-wiki-recompile`·`action-wiki-*-bulk`와 Phase 2 쓰기 액션은 설치된 플러그인 캐시에서만 실행되고, `readOnly`(`dev_checkout`·`cli_flag`)일 때는 HTTP API가 `403 ui_read_only`로 막는다.

## 위키 자동 운영과 호환 API

대시보드 Wiki 화면은 왼쪽에 프로젝트 선택·필터·검색·카드 목록을, 오른쪽에 고른 카드의 상세와 원문을 둔다. 고른 카드가 없으면 처리 현황과 원문 경로 제외 설정을 보인다. 목록은 `GET /api/targets/<targetId>/wiki`에 200장까지 요청하고 필터와 검색은 서버가 적용한다. 카드를 열면 첫 번째 원문을 `wiki/source`로 요청한다. 위키 카드 생성·검수·재추출·중복 정리·1.x 이관은 백그라운드에서 처리한다. 쓰기 가능한 main 체크아웃에서는 「이전 이력 미확인」 `generated` 카드에 현재 원문 증명이 있고 열린 검수 작업이 없으면 카드 상세에 **다시 검수** 버튼을 제공한다. 확인 창은 이전 버전에서 검수했을 가능성과 검수 1회 비용을 안내한다. 이 카드들은 `legacyUnverified`에 집계하며, `reverifyEligible`과 일괄 다시 검수에서 제외한다. 휴지통 카드 상세는 회복용 **재컴파일** 버튼(`wiki-recompile` preview→apply)을 제공하고 휴지통 카드의 `wiki-reverify` 요청은 `422`를 반환한다. 왼쪽 프로젝트 트리의 `···` 메뉴는 프로젝트별 **색인 동기화 요청**(`laya-sync` wake 예약)과 **프로젝트 설정 해제**를 제공한다.

`wiki_actions.py`의 단건·일괄 `reverify`·`recompile` 엔드포인트와 CLI(`action-wiki-reverify*`, `action-wiki-recompile*`)는 명시적 요청으로 동작한다. preview는 카드 바이트를 체크아웃 경계(`O_NOFOLLOW`) 안에서 읽어 `cardSha256`, `staleReason`, `verifyOutcome`을 돌려준다. apply는 설치된 플러그인 캐시에서만 실행한다. 카드 생성에 사용한 CLI를 확인할 수 없으면 설정에서 위키 검수 CLI를 지정해야 한다.
