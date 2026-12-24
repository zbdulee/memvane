# Wiki 수명 주기

삭제된 source의 증명과 카드 삭제(코드상 retire)를 다룬다. 관련 상세는 [검수 문서](../verify/README.md)에 있다.

위키 카드는 기계 전용이며 사람은 편집하지 않는다([공통 개발 규칙](../../../docs/dev/contexts/working-rules.md)). 이 문서의 사람 편집 보존 동작은 기존 코드 동작이며 새 설계가 지킬 계약이 아니다.

구현: `git_branch_safety.py`, `branch_tips.py`(브랜치 tip의 원문 보유 판정), `wiki_lifecycle.py`, `wiki_lifecycle_request.py`, `wiki_prune.py`(카드 수 초과 시 나이 정리), `wiki_source_retire.py`.

## 삭제 판정과 브랜치

원문이 사라진 카드는 git이 HEAD 계보의 삭제를 증명할 때만 삭제된다(`git_branch_safety.LineageJudge`). HEAD에 병합되지 않은 로컬 브랜치 tip이 원문을 가지면 보류한다(`source_on_other_branch`). 단, HEAD 계보에 그 경로의 삭제 커밋이 있고 원문을 가진 모든 tip이 그 경로를 HEAD와의 모든 merge-base와 같은 entry(mode·type·blob)로 가지면 그 tip들은 근거가 아니다. 삭제 전에 갈라진 스냅샷이고, 병합해도 삭제가 남는다. tip이 원문을 새로 추가했거나 고쳤으면 계속 보류한다. 다른 worktree에 checkout된 tip도 보류한다. 그 checkout에 git이 보지 못하는 미커밋 변경이 있을 수 있다. 삭제는 이 checkout의 카드 파일만 옮긴다. 옛 브랜치는 자기 커밋의 카드 사본을 유지한다.

흔한 경우는 git 호출 한 번으로 증명한다. 모든 tip에서 `^HEAD`로 거른 `git log --full-history -m`이 그 경로를 바꾼 커밋을 하나도 내지 않으면 모든 tip이 merge-base와 같은 entry를 가진다. 바꾼 커밋이 있으면 그 커밋을 가진 tip만 merge-base를 직접 대조한다. 판정 git 호출은 git 판정 예산(`git_branch_safety.RUN_BUDGET_SECONDS`, 20초) 안에서 돌고, 시간이 바닥나면 보류한다.

같은 원문을 인용한 카드는 묶어서 판정한다(`wiki_source_retire.retire_deleted_source`). 사전 판정에서 하나라도 막히면 묶음 전체를 보류한다. 삭제 도중 보류되거나 오류가 나면 남은 카드는 보존하고, 이미 제거한 카드가 있으면 카드·위키 잠금을 해제한 뒤 동기화를 요청한다. 인용 카드가 둘 이상이면 막은 카드마다 `wiki` 활동 이벤트(`outcome: held`)를 남긴다. 같은 원문의 막은 카드 집합이 바뀔 때만 남기고, 마지막으로 남긴 집합은 scan-state 디렉터리의 `<project key>-wiki-held.json`에 둔다. 이 파일은 지워도 다시 만들어지는 파생물이다. 이벤트는 추출기 `logTail`에 들어가지 않는다.

일반 삭제(`retire_deleted_source`), `UNVERIFIABLE`/`LEGACY_MISSING` 삭제, supersession은 카드를 `retired-wiki/`에 보관한 뒤 일반 `unlink` 대신 비공개 임시 이름(`.retire-<uuid>.tmp`)으로 원자 분리(`rename_noreplace`)한다(`prune_unlink.retire_detach_and_commit`). 파일 원문 기록이 없어 원문 부재와 기계 소유를 확정할 수 없는 `UNPROVEN` 레거시 카드는 자동 삭제되지 않고 활성 위키에 보존한다. 보관본은 활성 파일과 독립된 사본이다. 분리 전·후 잠금 아래에서 원문 부재, Git 계보(`LineageJudge.recheck_retire_paths`), 선택 route 증명, 최신 `skipPaths` 설정, 카드 inode와 전체 바이트를 재검증한다. 원문 재등장, 일시 접근 오류, HEAD 이동·작업 시작, 설정 변경·손상, 외부 사용자 편집이 관측되면 분리본을 활성 경로로 롤백하고 해당 보관 해시를 미확정(`retirement.aborted.v1`)으로 기록해 원본을 보존한다. 검증이 모두 통과하면 `pipeline_meta`의 `retirement.receipts.v1`에 미확정 영수증(`state='unconfirmed'`)을 먼저 기록한 뒤 분리본 삭제와 부모 디렉터리 `fsync`가 모두 성공했을 때만 영수증을 `state='confirmed'`로 확정하고 분리 intent(`retirement.intents.v1`)를 비운다. 임시 파일 삭제나 디렉터리 `fsync`가 실패하면 `retired_unconfirmed`를 반환하며 미확정 영수증과 intent를 남겨 다음 수명 주기 시작 시 `prune_unlink.recover_retirements`가 롤백(미커밋 또는 활성 카드 원존재) 또는 임시 파일 정리·디렉터리 `fsync`·영수증 확정(커밋 완료)으로 회복한다. 색인 반영(`laya-sync`)은 삭제 이후 별도로 요청한다. UI의 `retiredCount`는 보관 파일 스캔 이후 단일 SQLite 읽기 스냅샷(`meta_get_many`)으로 원장의 `retirement.receipts.v1`·`retirement.aborted.v1`·`retirement.intents.v1`를 함께 조회해, 대기 intent나 중단 기록에 가려지지 않은 `state='confirmed'` 확정 영수증(사전 `state` 필드 없는 기존 영수증 포함)만 집계한다. 활성 카드 파일의 부재나 경로 단위 이벤트 로그만으로는 완료로 추정하지 않으며, 원장을 읽을 수 없거나 메타 JSON이 손상된 경우, 미확정 영수증·대기 intent·롤백·경합 보관본, 영수증이 없는 이전 버전 보관본은 모두 `retired-wiki/`에 보존하고 `retiredUnconfirmedCount`로 분리 표시한다. `card_image` 또는 남아 있는 게시 체인이 있으면 현재 전체 바이트와 inode를 대조하고, 불일치는 `card_image_unproved`로 보존한다. 게시 증거가 없으면 출시 1.1.6의 자동 작성 카드 판정을 적용한다. 출시 카드 갱신은 최초 생성부터 교체 직전까지 이어지는 게시 체인이 일치하면 durable 이미지를 남긴다. 확인된 불일치는 `unowned_card`에 남겨 게시 이력이 만료된 뒤에도 카드를 보존한다. 같은 경로에 실제로 새 카드를 생성하면 새 이미지와 함께 이 기록을 정리한다.

lifecycle 요청(`lifecycle_requests`)은 `record -> claim(inFlight) -> 실행·진행 저장 -> ack` 순서로 내구성을 보장한다. claim은 완료 watermark(`requestedAt`)를 앞당기지 않고 `inFlight`(PID·토큰·시각)만 기록한다. census 전 예외·중단·자식 실패·route 불가 시 claim을 해제하고(강제 종료된 PID나 만료 claim은 재시작 시 회수), 미완료 census·삭제/백필 상한·deadline·분리 intent·실행 중 도착한 새 revision은 `selected_execution._idle_locked`와 `product_sync_worker._has_open_wiki_work`의 미완료 조건에 포함되어 resident `laya-compile` wake가 사용자·대시보드 추가 트리거 없이 자동 재개한다. 실제 진전이 있는 미완료 회차는 `compile_progress`로 이어가고 진전이 없는 실패·보류는 집계 재시도·지수 백오프(`RETRY_CAP_ATTEMPTS`)로 상한을 둔다. 정상 완료 후에는 요청을 ACK하고 추가 wake를 남기지 않는다. 또한 검수 중 원문 변경(A→B)으로 게시가 보류된 `pass` 판정(`match_verify_outcome`의 `result == 'publish_held'`)에 대해 원문 A가 복귀해 현재 proof가 일치하는 기계 소유 `generated` 카드는 `wiki_lifecycle._count_unreviewed_generated`와 `product_sync_worker._has_open_wiki_work`가 자동 compile wake 대상으로 인식해 별도 UI 조작 없이 무과금 게시 재개로 이어지며, 원문 B 유지·`verified` 완료·삭제·사람 편집·`skipPaths` 제외·`verify.enabled=False` 카드에서는 반복 wake를 내지 않는다.

compile worker도 같은 삭제 writer(`retire_card`)를 쓴다. 원문의 새 revision 추출이 다시 내지 않은 대체 대상 카드(증명된 `verified` 카드)를, 다시 쓴 카드가 검수를 통과한 뒤 `superseded_by_revision` 사유로 삭제한다. `generated` 카드는 `supersession`에서 `REFRESHABLE`로 남아 자동 삭제되지 않는다. 보관을 확정하고 활성 경로를 제거한 뒤 부모 디렉터리의 내구성을 확인하지 못하면 `retired_unconfirmed`로 보고하고, compile 후보 진단에는 `superseded_retire_unconfirmed`를 남긴다. lifecycle과 compile은 실제 제거 건으로 집계하고 잠금 해제 뒤 회차별 동기화를 요청한다. [compile 문서](../compile/README.md)

검수 불가능한 `generated` 카드(파손·누락된 `sourceRevisions`) 중 살아 있는 적격 비제외 원문이 확인되는 카드는 먼저 재생성(`REGENERATE_UNVERIFIABLE`) 큐에 연결한다. 순수 기계 소유(`auto_writable_text(..., automatic_source=True)` 및 strict `card_image_matches`), main checkout, git 이력 작업 없음, 브랜치 계보 안전성, 대량 삭제 가드(`unverifiableCards` 포함), 인용 원문의 영구 부재 증명, 카드·위키 잠금 아래 최신 `skipPaths` 및 선택 route 재검증을 모두 통과하고 재검수와 원문 재생성이 모두 영구 불가능한 카드만 `UNVERIFIABLE`로 판정해 `retire_card(..., strict_ownership=True)`로 `retired-wiki/`에 복구본과 사유를 남기고 활성 위키와 색인에서 제거한다. 사람 편집·수동 블록·`sources`/`sourceRevisions`(파손 포함)/`sourceSpans` 중 하나라도 `skipPaths`에 걸린 카드와 혼합 원문·포맷 파손만 있고 원문 부재가 미증명인 카드·불완전 관측·일시 오류·소유권 미증명·`fail`/`inconclusive` 판정 카드는 보존한다. `census_progress.lifecycle_census` 토큰은 `skipPaths`도 함께 묶어 설정 변경 시 캐시된 census를 무효화한다.

## 카드 수와 run 예산

카드 수에는 상한이 없다. 카드가 몇 장이든 lifecycle 판정, 원문 삭제에 따른 카드 삭제, compile의 같은 revision 증명 스캔, supersession 판정, dedup scan이 돈다. 작업량은 시간과 개수로 묶는다.

- lifecycle run은 `types.RUN_SECONDS`(180초)를 예산으로 쓴다. 가드용 census를 마지막 판정 위치부터 이어가고, 전체 판정이 끝나야 삭제를 허용한다. 회전 창(`compile.sourceScan.maxCardsPerScan`, 기본 300장)은 별도 위치에서 이어간다.
- 삭제는 run당 `MAX_RETIRE_PER_RUN`(25장), 백필은 `MAX_BACKFILL_PER_RUN`(200장), enqueue는 compile wake당 상한으로 묶는다. 상한이나 시간에 걸린 run은 마지막으로 끝낸 카드에 커서를 두고 다음 run이 그다음 카드부터 잇는다.
- 원문이 바뀐 카드의 refresh는 같은 원문 해시에 대해 7일(`REFRESH_RETRY_SECONDS`)에 한 번만 enqueue한다. 편집 훅이나 sync가 같은 revision의 행을 먼저 큐에 넣어 이번 run이 넣을 새 행이 없어도 이 간격이 시작된다. worker가 카드를 고치지 못해도 매 run 다시 유료 compile이 돌지 않는다. 원문 해시가 다시 바뀌면 새 revision이라 바로 enqueue한다.
- enqueue가 compile wake당 상한에 걸려 원문이 보류된 카드가 있고 이번 run이 행을 하나 이상 넣었으면 커서는 그 카드 바로 앞에 멈춘다. 다음 run이 보류된 카드부터 다시 판정한다. 아무 행도 넣지 못한 run(상한 0, 살아 있는 행으로 찬 큐)은 커서를 전진시켜 삭제 판정이 막히지 않는다.
- 원문 삭제에 따른 카드 삭제(`retire_deleted_source`)의 위키 스캔은 카드·위키 잠금 아래 `SCAN_SECONDS`(60초)와 호출자의 남은 시간 중 짧은 예산을 쓴다. 시간이 다하면 `retire_scan_deadline`을 반환한다. compile은 행을 남기며, 다음 run은 같은 위키 서명일 때 마지막 판정 위치부터 잇는다. 공유 원문의 대체 카드는 선택 route와 게시의 `skipPaths`에 따라 찾는다. 캐시의 양성 결과는 탐색 순서에 쓰며, 현재 파일과 원문 바이트를 확인한 대체 카드만 증거로 쓴다. 보관 전과 활성 경로에서 제거하기 직전에 대체 카드와 원문의 지문을 재대조한다. 마지막 제거 시점에 삭제된 원문의 부재도 확인한다.
- 원문 삭제 가드는 살아 있는 위키에서 판정을 완료한 카드의 25%와 최소 3장을 기준으로 한다. 두 조건을 모두 넘으면 일반 삭제를 보류한다. 게시 이력 만료에 영향을 받지 않도록 이미지 보류 전의 일반 삭제 후보를 센다.

lifecycle 자식 프로세스 전체는 `LIFECYCLE_SECONDS`(300초) 안에서 lifecycle run, 위키 lint, dedup scan을 함께 돌린다.

## 위키 lint

`wiki_lint.py`는 선택 route의 lifecycle run 뒤(run이 예외로 끝난 경우 포함)에 돌며 모델을 호출하지 않고 카드를 쓰지 않는다. 세는 값은 넷이다.

- `missingRelated`: 산 카드의 `related` 가운데 대상이 없는 (카드, 값) 수
- `ambiguousRelated`: 대상이 여럿인 (카드, 값) 수
- `duplicatePairs`: `canonicalKey`·alias의 식별자(`identity_keys`, slug 형태 포함)를 하나라도 함께 가진 산 카드 쌍 수. `C++`와 `C#`은 slug가 같아 쌍이 된다.
- `unreadable`: 읽지 못했거나 frontmatter가 닫히지 않은 카드 수. 앞 256 KiB를 읽는다.

결과는 `<scan-state>/<project key>-wiki-lint.json`에 둔다. 위키의 지문(경로·inode·mode·크기·mtime·ctime)과 wiki collection 이름이 결과와 같으면 카드를 읽지 않고 `checkedAt`만 갱신한다. 읽지 못한 카드가 있었으면 그 카드만 열어 보고, 여전히 실패할 때만 건너뛴다. 한 실행은 `LINT_SECONDS`(20초)와 자식 마감에서 `LINT_RESERVE_SECONDS`(70초)를 뺀 시각 중 이른 쪽까지 읽는다. 마감을 넘기면 읽은 카드의 사실을 저장하고 다음 실행이 잇는다. 마감 뒤에도 실행마다 새 카드 한 장은 읽는다.

완주하지 못한 실행은 이전 결과를 남기고 `reason`을 쓴다: `lint_deadline`, `lint_no_time`, `wiki_listing_failed`(나열하지 못한 디렉터리·카드가 있어 개수를 내지 않는다), `lint_failed`(저장한 중간 사실을 버린다). lifecycle run이 매번 230초를 넘는 위키는 `lint_no_time`만 남아 완주하지 못한다. `indexing`이 꺼졌거나 `compile.sourceScan.enabled=false`이거나 위키 디렉터리가 없으면 돌지 않고, linked worktree·git 작업 중·legacy route에서도 돌지 않는다. 이벤트는 `wiki.lint`(`completed`는 개수와 `cardCount`·`ms`, `interrupted`는 `reason`)이며 경로·제목·식별자를 싣지 않는다.

## 나이 정리

1.1.6의 나이 정리는 비활성이다. `wiki_prune.ENABLED`는 제품에서 꺼져 있다. lifecycle은 카드가 10,000장을 넘어도 정리 시계나 census를 저장하지 않으며, 카드 분리·완전 삭제·정리 영수증 기록 없이 일반 판정을 수행한다.

읽기 전용 `wiki_lifecycle.dry_run`의 `prune`은 `enabled: false`, 나이·소유권 기준의 후보 수(`candidates`), 열린 verify 행이 막은 수(`verifyHeld`), 실제 삭제 예정 0장(`wouldDelete`)을 반환한다. 후보 수는 활성 정리의 모든 가드를 적용한 수치가 아니다.

활성화 전 미해결 항목은 벽시계 점프 검증, 출시 worker 혼용의 영수증 일관성, 분리 임시 파일 충돌, 재집계 뒤 외부 unlink 경쟁, preview의 호환 보류 사유 누락이다. [상태표](../../../docs/dev/progress-wiki-stale-retire.md#카드-상한-제거와-초과-정리)에서 범위를 확인할 수 있다.

## 휴지통 비우기

`wiki_trash.py`(미리보기·호스트 목록 갱신), `wiki_trash_apply.py`(승인 계획 적용), `wiki_trash_service.py`(대시보드 프로세스의 계획·갱신 실패 기록)가 Overview의 휴지통 비우기를 맡는다. 대상과 한도, 잠금·재확인 순서, 수용 경계는 [ui README](../../ui/README.md)의 「위키 휴지통 비우기」에 있다. 휴지통 비우기는 compile·verify·v1 카드 삭제와 같은 `card_write_lock`→`mutation_lock` 안에서만 일어나고, 지운 카드의 원문이 다시 바뀌면 compile이 빈 경로를 새 카드(`created`)로 만든다.
