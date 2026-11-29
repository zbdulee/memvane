# Wiki 수명 주기

삭제된 source의 증명과 카드 퇴역을 다룬다. 관련 상세는 [검수 문서](../verify/README.md)에 있다.

구현: `git_branch_safety.py`, `branch_tips.py`(브랜치 tip의 원문 보유 판정), `wiki_lifecycle.py`, `wiki_lifecycle_request.py`, `wiki_prune.py`(카드 수 초과 시 나이 정리), `wiki_source_retire.py`.

## 삭제 판정과 브랜치

원문이 사라진 카드는 git이 HEAD 계보의 삭제를 증명할 때만 퇴역한다(`git_branch_safety.LineageJudge`). HEAD에 병합되지 않은 로컬 브랜치 tip이 원문을 가지면 보류한다(`source_on_other_branch`). 단, HEAD 계보에 그 경로의 삭제 커밋이 있고 원문을 가진 모든 tip이 그 경로를 HEAD와의 모든 merge-base와 같은 entry(mode·type·blob)로 가지면 그 tip들은 근거가 아니다. 삭제 전에 갈라진 스냅샷이고, 병합해도 삭제가 남는다. tip이 원문을 새로 추가했거나 고쳤으면 계속 보류한다. 다른 worktree에 checkout된 tip도 보류한다. 그 checkout에 git이 보지 못하는 미커밋 변경이 있을 수 있다. 퇴역은 이 checkout의 카드 파일만 옮긴다. 옛 브랜치는 자기 커밋의 카드 사본을 유지한다.

흔한 경우는 git 호출 한 번으로 증명한다. 모든 tip에서 `^HEAD`로 거른 `git log --full-history -m`이 그 경로를 바꾼 커밋을 하나도 내지 않으면 모든 tip이 merge-base와 같은 entry를 가진다. 바꾼 커밋이 있으면 그 커밋을 가진 tip만 merge-base를 직접 대조한다. 판정 git 호출은 git 판정 예산(`git_branch_safety.RUN_BUDGET_SECONDS`, 20초) 안에서 돌고, 시간이 바닥나면 보류한다.

같은 원문을 인용한 카드는 묶어서 판정한다(`wiki_source_retire.retire_deleted_source`). 한 장이라도 보류면 전부 보류한다. 인용 카드가 둘 이상이면 막은 카드마다 `wiki` 활동 이벤트(`outcome: held`)를 남긴다. 같은 원문의 막은 카드 집합이 바뀔 때만 남기고, 마지막으로 남긴 집합은 scan-state 디렉터리의 `<project key>-wiki-held.json`에 둔다. 이 파일은 지워도 다시 만들어지는 파생물이다. 이벤트는 추출기 `logTail`에 들어가지 않는다.

퇴역과 나이 정리는 제품이 게시한 카드의 전체 바이트와 inode를 대조한다. 게시 근거가 없거나 카드가 달라지면 `card_image_unproved`로 보존한다. 게시 writer는 확인된 제품 카드에서 이어지는 갱신에만 소유권을 넘긴다.

compile worker도 같은 은퇴 writer(`retire_card`)를 쓴다. 원문의 새 revision 추출이 다시 내지 않은 대체 대상 카드를, 다시 쓴 카드가 검수를 통과한 뒤 `superseded_by_revision` 사유로 은퇴시킨다([compile 문서](../compile/README.md)).

## 카드 수와 run 예산

카드 수에는 상한이 없다. 카드가 몇 장이든 lifecycle 판정, 원문 삭제 은퇴, compile의 같은 revision 증명 스캔, supersession 판정, dedup scan이 돈다. 작업량은 시간과 개수로 묶는다.

- lifecycle run은 `types.RUN_SECONDS`(180초)를 예산으로 쓴다. 가드용 census를 마지막 판정 위치부터 이어가고, 전체 판정이 끝나야 퇴역을 허용한다. 회전 창(`compile.sourceScan.maxCardsPerScan`, 기본 300장)은 별도 위치에서 이어간다.
- 은퇴는 run당 `MAX_RETIRE_PER_RUN`(25장), 백필은 `MAX_BACKFILL_PER_RUN`(200장), enqueue는 compile wake당 상한으로 묶는다. 상한이나 시간에 걸린 run은 마지막으로 끝낸 카드에 커서를 두고 다음 run이 그다음 카드부터 잇는다.
- 원문 삭제 은퇴(`retire_deleted_source`)의 위키 스캔은 카드·위키 잠금 아래 `SCAN_SECONDS`(60초)와 호출자의 남은 시간 중 짧은 예산을 쓴다. 시간이 다하면 `retire_scan_deadline`을 반환한다. compile은 행을 남기며, 다음 run은 같은 위키 서명일 때 마지막 판정 위치부터 잇는다.
- 원문 삭제 가드는 나이 정리 뒤 남아 있는 카드 중 판정 완료된 카드의 25%와 최소 3장을 기준으로 한다. 두 조건을 모두 넘으면 일반 퇴역을 보류한다. 분모는 퇴역 바로 전의 살아 있는 위키를 나타낸다.

lifecycle 자식 프로세스 전체는 `LIFECYCLE_SECONDS`(300초) 안에서 lifecycle run과 dedup scan을 함께 돌린다.

## 나이 정리

위키 카드가 `types.PRUNE_CARD_LIMIT`(10,000장)를 넘을 때만 lifecycle run이 판정 전에 나이 정리(`wiki_prune`)를 돌린다. 대상은 기계 카드 중 마지막 갱신일이 `types.PRUNE_AGE_DAYS`(730일)보다 오래된 카드다. `updated`·`created`·`verifiedAt`을 UTC 날짜로 비교하고 가장 최근 날짜를 사용한다. 이 기준은 `updated`가 최초 게시일로 남아 있는 출시 카드에도 적용한다.

- 기계 카드: 플러그인 소유(`auto_writable_text`), `triggers`가 모두 자동 source trigger(`post_tool_source`·`post_sync_source`·`session_start_source`), 관리 블록 밖 본문 없음(면책 문구와 HTML 주석 제외), `verifiedBodyHash`가 있으면 `verified`이면서 본문과 일치. `manual`·세션 요약·승인 카드와 사람이 쓰거나 고친 카드는 대상이 아니다.
- `updated`를 읽을 수 없는 카드, 열린 verify 행이 가리키는 카드, CRLF frontmatter, 16KiB 범위 밖에서 frontmatter가 닫히는 카드에는 정리를 적용하지 않는다. 최신 날짜가 5×366일보다 오래됐거나, 3×365일보다 오래됐고 기계 카드의 절반을 넘는 카드가 후보면 `prune_clock_ahead`로 보류한다. 직전 정상 관측에서 시계 점프가 확인되면 UTC 시계를 바로잡은 다음 다시 판정한다. 정상 비교 기준이 없는 장기 휴면 위키는 wall clock과 monotonic clock이 24시간 일치하면 정리를 재개한다. 보류는 Overview에 표시된다.
- 가장 오래된 마지막 갱신일부터(같으면 경로 순) 지우고, 카드 수가 한도 이하가 되거나 run당 `types.MAX_PRUNE_PER_RUN`(500장)에 닿거나 run 시간이 다하면 멈춘다. 삭제 직전에 카드와 위키 잠금 아래 현재 카드 목록을 대조한다. 정리 외의 변경이 있으면 `prune_census_changed`로 이 계획을 끝내고 다음 run에서 다시 판정한다.
- 삭제는 `wiki_source_retire.delete_card`다. 잠금 아래 게시 이미지와 verify 행을 다시 대조한 뒤 기록된 임시 이름으로 옮겨 삭제를 확정한다. 바이트나 inode가 달라지면 원래 이름으로 되돌릴 수 있는지 확인한다. 다른 파일이 원래 이름을 차지하면 두 이미지 모두 보존한다. 설치 활동 로그에는 run당 `wiki_prune` 요약 한 줄을 남긴다. 카드별 결과는 lifecycle 로그에서 확인한다.
- 정리 뒤 일반 lifecycle 판정은 남은 카드 전체에 항상 돈다.
- 삭제 전에 카드 경로, 임시 이름, inode, 전체 해시와 원문 경로·SHA를 기록한다. 복구는 기록된 임시 파일의 inode와 해시를 대조해 영수증을 확정하고, 임시 파일을 정리하고 동기화를 요청한다. 영수증이 남은 같은 원문 경로·SHA는 추출을 건너뛴다. 원문 바이트가 바뀌면 새 SHA로 처리한다. `pruned_by_age` 활동은 대시보드 로그에 남고 추출기 `logTail`에서 제외한다.

읽기 전용 `wiki_lifecycle.dry_run`은 `prune`에 후보 수(`candidates`), verify 행으로 보류한 수(`verifyHeld`), 한 run이 지울 수(`wouldDelete`)를 낸다. 원문 상태와 가드 수치는 삭제 전 census를 보여 준다.
