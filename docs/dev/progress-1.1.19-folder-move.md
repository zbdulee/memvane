# 1.1.19 프로젝트 폴더 이동 설계

상태: 설계. 제품 코드 변경은 없다. 구현은 5절 상태 조합표를 독립 리뷰로 확정한 뒤 시작한다.
기준 커밋은 `8d444069`다. 제품 코드가 v1.1.18 태그와 같으므로 아래 writer는 모두 v1.1.18의 writer이기도 하다.

## 1. 결론

- 새 경로를 실제로 비교하는 기록만 옮긴다. `scopeId`와 학습 기록은 옛 값을 그대로 둔다.
- 커밋 지점은 설치 폴더의 이동 기록 `project-move.json` 한 번의 원자적 쓰기다. 그 전에는 아무것도 바뀌지 않는다. 그 뒤의 단계는 모두 앞으로만 진행하고 다시 실행해도 결과가 같다.
- 이 파일은 이동이 끝난 뒤에도 남아 학습이 쓰는 최초 경로(`originRoot`)를 알려 준다. 학습 파일과 DB는 한 바이트도 바꾸지 않는다.
- 프로젝트의 `route.json`은 마지막에 쓴다. 그 전까지 새 경로와 옛 경로의 hook은 모두 거절된다.
- 정리(cleanup)는 macOS에서 기록된 inode를 직접 열어 다른 부모로 옮긴 폴더를 찾는다.

## 2. 확인 방법

임시 HOME에 합성 프로젝트와 외부 연결 worktree 하나를 온보딩하고 색인·카드·학습 namespace를 만든 뒤 `mv`로 다른 부모로 옮겼다. 옛 경로 문자열과 그 SHA-256(전체, 앞 32자, 앞 12자, `[경로, 설치 ID]` 해시)을 상태 폴더 전체의 파일 이름·내용·링크·SQLite 열에서 찾았다. 유료 CLI는 가짜이고 호출 수를 셌다.

| 확인한 것 | 결과 |
|---|---|
| 이동 직후 새 경로 | inode 유지. recall과 SessionStart가 종료 코드 3, `route_project_mismatch` |
| 새 경로의 `plan-fresh-wiki-origin` | `project_selection_already_exists` |
| 옛 경로에 만든 빈 폴더 | `legacy`, recall은 빈 출력, 종료 코드 0 |
| 복사본 | 이동과 같은 `route_project_mismatch`. 지금 코드는 둘을 구분하지 못한다 |
| 시제품으로 M 처리 핵심 기록을 고친 뒤 | 같은 generation으로 카드 3장 recall. sync는 `unchanged`, discovery는 `delta`, 새로 찾은 원문 0. compile 2건 처리에 유료 호출 0 |
| 같은 상태의 해제(`restore`) | `released` |
| 외부 연결 worktree | 이동 뒤 git 자체가 실패한다. `git worktree repair` 뒤 recall이 돌아온다 |
| 학습 기록을 그대로 둔 상태 | `default_learning_scope_changed`, `setup_default_scope_changed`로 거절. 새 namespace는 생기지 않았다 |
| macOS `/.vol/<dev>/<inode>` | 다른 부모로 옮긴 폴더가 열리고 `F_GETPATH`가 새 경로를 준다. 지우면 `ENOENT` |

시제품은 저장소 schema manifest가 그대로임을 확인하면서 불변 trigger 4개를 한 트랜잭션에서 떼고 같은 SQL로 다시 만들었다.

실행으로 확인하지 못하고 코드로만 읽은 것은 다음과 같다.

- 새 경로에서 `restore-index-origin`의 경로 불일치 거절(실험에서는 실행 위치 가드가 먼저 거절했다)
- wake 행, resident 등록, 온보딩 답, 정리 기록, 호스트 목록 캐시, 전역 Selector 기록
- 학습의 최초 경로 별칭, 5절의 중단·동시 실행·재부팅 칸

## 3. 경로가 들어간 기록과 처리

처리: **M** 옮긴다, **P** 새 경로로 다시 증명한 값을 계산해 쓴다, **K** 옛 값을 유지한다, **D** 버리거나 그대로 두고 다시 만든다.
`상태`는 `~/.local/state/memvane/v2`, `설치`는 `상태/installs/<id>`, `학습`은 학습 상태 폴더의 `v1`이다.

### 3.1 프로젝트와 설치

| # | 기록 | 값의 형태 | writer | reader | 지금의 실패 | 처리와 이유 |
|---|---|---|---|---|---|---|
| 1 | `.memvane/route.json` | 경로, `settingsSha256`에 경로 포함 | `commit_selection` | `_classify_v4` | `route_project_mismatch` | M. 마지막에 써서 route를 연다 |
| 2 | `.memvane/selection.json` | 경로, `routeSha256` | `commit_selection` | 선택 증명, `foreign_pointers` | 1과 같음 | M |
| 3 | `설치/route.json` | 1과 같은 바이트 | 온보딩 준비 | 선택 증명, cleanup | 1과 불일치 | M |
| 4 | `설치/build.json` | 경로, `routeSha256` | `initial_build` | sync, 해제, cleanup | build 증명 실패 | M |
| 5 | `설치/ledger.json` | 경로, `routeSha256` | 설치 ledger | 선택 증명 | 선택 증명 실패 | M |
| 6 | `journal.sqlite` `selection` | `project_root`, `route_sha`, inode | `install_journal` | 모든 선택 증명 | 거절 | M. 7과 한 트랜잭션, epoch 증가 |
| 7 | `journal.sqlite` `reader.record` | 경로, `repository_digest`, `worktree_binding` | `journal_reader` | recall, sync | reader 증명 실패 | P. 8·9의 새 값에서 계산한다 |
| 8 | `store.sqlite` `store_meta` | `repository_json`, `common_git_dir` | `blob_store.create` | `_header` | 저장소 불일치 | P |
| 9 | `store.sqlite` `worktrees` | 경로 열, `record_json`, `binding_digest` | `_worktree_row` | `_worktree_record`, view | `worktree_binding_conflict` | P. `repoId`·`worktreeId`는 유지한다 |
| 10 | `store.sqlite` `blob_admissions` | `proof_json`, `proof_digest` | `_ingest` | `_blob` | 카드 증명 실패 | P. 유지하면 카드가 전부 빠진다 |
| 11 | `store.sqlite` `s_generations` | `capture_json`, `seal_digest` | view 게시 | `_sealed_handle` | 봉인 불일치 | P. generation ID는 유지한다 |
| 12 | `store.sqlite` `s_stage_jobs` | `capture_json` | 진행 중인 sync | sync 재개 | 재개 거절 | P. 11과 같은 함수를 쓴다 |
| 13 | `상태/initial-builds/<경로 해시>.json` | 파일 이름과 내용 | `register_project` | `lookup` | 새 경로에서 못 찾음 | M. 새 이름을 쓴 뒤 자기 것인 옛 이름만 지운다 |

8~12의 다른 방법은 새 결속을 추가하는 generation을 붙이는 것이다. 불변 규칙은 지키지만 이전 generation 행에 옛 경로가 남아 되돌릴 때 다시 막힌다. 그래서 trigger를 같은 트랜잭션에서 다시 만드는 쪽을 택한다. view·카드·blob·벡터의 식별자는 `repoId`, `worktreeId`와 상대 경로로 만들어져 그대로 유효하다.

### 3.2 위키

| # | 기록 | 값의 형태 | writer / reader | 지금의 실패 | 처리와 이유 |
|---|---|---|---|---|---|
| 14 | 설치의 discovery 상태 | `collectionRoots` | `wiki_discovery` / 같음 | `state_roots_changed`로 전체 재탐색 | M. 버리면 유료 추출이 새로 들어갈 수 있다 |
| 15 | 설치의 backfill 상태 | `projectRoot`, `collectionRoots` | `wiki_backfill` / 같음 | 범위 불일치 | M. 14와 같은 이유 |
| 16 | 위키 원장 `compile_jobs.payload_json` | `cwd` | enqueue / worker, `discovery_policy`, `wiki_backfill` | 진행 행이 자기 것이 아니게 된다 | M. 끝나지 않은 행만 옮긴다. 잃으면 같은 원문이 다시 들어간다 |
| 17 | scan-state `-wiki-lifecycle` | 파일 이름, `projectRoot` | `wiki_lifecycle` / 같음 | 새 이름에 없음 | M. 7일 refresh 기록을 잃으면 유료 refresh가 반복된다 |
| 18 | scan-state lifecycle 요청·처리 두 파일 | 파일 이름 | `lifecycle_requests` / 같음 | 대기 요청 유실 | M |
| 19 | scan-state `-wiki-dedup` | 파일 이름, `projectRoot` | `wiki_dedup_scan` / 같음 | 전체 재비교 | M. 다시 비교한 쌍이 유료 판정에 들어갈 수 있다 |
| 20 | `scopeId`: route, journal, `store_meta`, registry `incarnation`, grants 파일, 원장 meta 키, provenance intent, 파일 이름 | 온보딩 때 경로를 섞은 해시 | 온보딩 / 여러 곳 | 실패 없음 | K. 이후 코드는 저장된 값끼리만 비교한다 |
| 21 | 원장 meta의 전체 탐색 진행(`sweep`) | roots를 포함한 해시 | `wiki_discovery` / 같음 | 끝나지 않은 탐색이 처음부터 다시 시작 | D. 원문 읽기만 반복한다 |
| 22 | `wiki-retrieval/cards.sqlite` | 위키 경로를 포함한 identity | `wiki_compile_retrieval` / 같음 | 다시 만든다 | D. 로컬 캐시다 |
| 23 | scan-state의 dedup index, held, prune census·clock, source census·coverage | 파일 이름의 경로 해시 | 각 pass / 같음 | 새 이름으로 다시 만든다 | D. prune clock은 처음부터 다시 세므로 삭제가 늦어질 뿐이다 |

### 3.3 사용자 단위 상태

| # | 기록 | 값의 형태 | writer / reader | 지금의 실패 | 처리와 이유 |
|---|---|---|---|---|---|
| 24 | registry `entries` | `project_root`, `target_root` | `memvane_registry` / UI, cleanup, 외부 편집 | 옛 행이 `missing`이 된다 | M. 자기 설치의 행만 옮기고 명시적 등록으로 다시 증명한다 |
| 25 | `project-cleanup/<id>.json` | `projectRoot`, proof | cleanup / cleanup, `foreign_pointers` | 삭제가 진행될 수 있다 | D. `tracking`이면 지우고 다시 관측한다 |
| 26 | wake `wakes`·`wake_overflow`·tail | `target`, 경로 기반 key | `runtime_work` / 같음 | 옛 대상은 없는 폴더로 24시간 뒤 버려진다 | D. 새 경로의 sync와 compile을 한 번 요청한다 |
| 27 | resident 등록 | 파일 이름, 경로 | `resident_service` / 같음 | 옛 등록이 남는다 | D. 새 경로에서 자동 등록된다 |
| 28 | 온보딩 답 | 파일 이름, 경로 | `onboarding_choice` / 안내 | 선택된 프로젝트에는 쓰이지 않는다 | D |
| 29 | 호스트 목록 캐시 두 종류 | 파일 이름의 경로 해시 | `host_bundles`, `host_inventory` / 같음 | 새 이름으로 다시 만든다 | D |
| 30 | 이벤트·UI의 view ID, `events.jsonl` 안의 값 | 경로 해시 앞 12자 | sync, UI / logs | 연결 worktree의 옛 이벤트와 ID가 다를 수 있다 | K. 기록이다 |

### 3.4 학습

| # | 기록 | 값의 형태 | 처리와 이유 |
|---|---|---|---|
| 31 | `설치/default-learning.json` | 경로, namespace 경로 | K |
| 32 | 기본 namespace 폴더 이름 `live-selection/<해시>` | `[경로, 설치 ID]` 해시 | K |
| 33 | namespace의 결속·프로필·설치 기록·권한·setup 저널 | 경로와 namespace를 담고 SHA로 서명 | K |
| 34 | namespace의 동의: `consents/<경로 해시>.json`, `project-teacher-consent.json` | 파일 이름, 경로, SHA | K |
| 35 | namespace의 정책·checkpoint·백업·`edit-git-check-fixed.*` | namespace 경로, 경로 해시 | K |
| 36 | `shared-learning.sqlite3`의 cases, gold, retries, jobs, evaluations, prequential 등 | `project_key`, `project_root`, manifest | K |
| 37 | 전역 Selector의 사례 참조, `case_evidence_key`, 적용 저널 | 경로와 namespace, 그 해시 | K |
| 38 | `setup-locks/<경로 해시>.lock` | 파일 이름 | K. 최초 경로의 lock을 계속 쓴다 |
| 39 | 경로만으로 이름을 정한 `live-selection/<경로 해시>`의 corpus·상태 파일 | 파일 이름, 본문 | D. 다시 만든다 |

31~38의 writer는 `default_enrollment`, `project_learning_setup`, `learning_profile`, `teacher_consent`, `shared*`, `general_*`, `global_selector*`다. reader는 같은 모듈과 `settings/config.py`다. 지금은 비교 지점이 현재 경로와 달라 거절되거나 빈 namespace를 고른다.

옮기지 않는 이유는 세 가지다.

- `acceptedSha256` 연쇄가 깨져 승인을 새로 만드는 셈이 된다.
- cohort와 사례 증거 키가 바뀌면 이미 소비한 사례를 다시 세고, 학습·평가 분할이 섞일 수 있다.
- 실행 중인 전역 학습 작업의 manifest도 함께 고쳐야 한다.

### 3.5 git

| # | 기록 | 처리와 이유 |
|---|---|---|
| 40 | `.git/worktrees/<이름>/gitdir`, 외부 worktree의 `.git` | K. git의 기록이므로 고치지 않는다. 계획이 끊긴 worktree와 `git worktree repair <경로>`를 보여 준다 |

합계는 40종이다. M 14, P 6, K 11, D 9다.

## 4. 동작

### 4.1 이동 기록

`설치/project-move.json`(0600)을 새로 둔다.

| 필드 | 뜻 |
|---|---|
| `schema`, `installId` | 형식과 설치 |
| `phase` | `moving` 또는 `done` |
| `originRoot` | 처음 온보딩한 경로. 몇 번을 옮겨도 바뀌지 않는다 |
| `fromRoots` | 아직 기록에 남아 있을 수 있는 경로 |
| `currentRoot`, `projectInode` | 목적지와 폴더 inode |
| `routeSha256s` | 옛 route와 새 route의 SHA |
| `proposalSha256` | 승인된 계획 |

설치 상태에서 최초 경로를 추론하는 방법도 비교했다. `default-learning.json`이 있으면 그 `projectRoot`로 충분하다. 그러나 등록 전에 teacher를 끈 설치에는 `teacher-switch.json`만 있고 `default-learning.json`이 없다. 이때 새 경로로 namespace를 계산하면 끔 설정을 잃고 유료 호출이 시작될 수 있다. 그래서 파일 하나를 둔다.

### 4.2 신원 증명

계획과 적용은 다음을 모두 확인한다. 하나라도 틀리면 아무것도 바꾸지 않는다.

1. 새 폴더는 사용자가 소유한 실제 디렉터리이고 심볼릭 링크를 거치지 않는다.
2. 폴더 inode가 journal의 `project_ino`와 같다. git 프로젝트는 `.git` 폴더의 inode도 `repository_json`과 같다.
3. 프로젝트 `route.json`의 SHA가 journal의 `route_sha`와 같다. 진행 중인 이동에서는 `routeSha256s`에 든다.
4. `route.json`의 설치 ID가 실제 설치 폴더와 journal의 ID와 같고, 상태 폴더와 store의 inode도 같다.
5. 옛 경로가 없거나, 다른 inode이거나, 같은 inode지만 디렉터리에 적힌 실제 이름이 다르다. 마지막은 대소문자만 바꾼 이름 변경이다.
6. journal이 `selected`이고 다른 전환이 진행 중이 아니다.

다른 프로젝트의 기록을 옮기지 않는 근거는 두 겹이다. 대상 설치는 폴더 안의 `route.json`이 가리키고 그 설치의 journal이 inode와 route 바이트로 되짚어 확인한다. 공용 저장소에서는 설치 ID가 같은 registry 행, 내용이 이 설치를 가리키는 첫 색인 포인터, 이 프로젝트 경로로 계산한 scan-state 이름만 건드린다. 복사본은 바이트가 같아도 inode가 다르다. 다른 볼륨으로 옮긴 폴더도 새 inode를 받는다. 우연히 inode가 같더라도 옛 폴더 기준의 3·4번과 `.git` inode가 함께 맞아야 한다. 저장된 `st_dev`는 비교하지 않는다.

### 4.3 적용 순서

lock은 기존 전환 순서를 따른다: 설치 lock, build owner, sync owner, compile 실행 lock과 위키 mutation lock, reader lease 배타. 하나라도 잡지 못하면 `busy`와 종료 코드 75로 끝나고 아무것도 바뀌지 않는다.

1. 증명을 다시 하고 계획 SHA를 대조한다.
2. **`project-move.json`을 `moving`으로 쓴다. 여기가 커밋 지점이다.**
3. journal(6·7)을 한 트랜잭션으로 바꾼다. journal의 `route_sha`가 프로젝트 route와 달라져 옛 경로와 새 경로의 route가 모두 닫힌다.
4. store(8~12)를 한 트랜잭션으로 바꾼다.
5. `build.json`, `ledger.json`, `설치/route.json`을 바꾼다.
6. 첫 색인 포인터(13)와 위키 기록(14~19)을 옮긴다.
7. registry 행(24)을 옮기고 `tracking` 상태의 정리 기록(25)을 지운다.
8. 프로젝트 `selection.json`, 이어서 `route.json`을 쓴다. route가 열린다.
9. `project-move.json`을 `done`으로 바꾼다.
10. registry에 명시적으로 등록하고 새 경로의 sync와 compile wake를 요청한다. 실패해도 다음 SessionStart가 복구한다.

각 단계는 기록이 옛 이미지인지 새 이미지인지 확인한 뒤 새 이미지를 쓴다. 어느 쪽도 아니면 `move_record_changed`로 멈추고 `moving`을 남긴다. 파일 이름이 바뀌는 기록은 새 파일을 쓰고 fsync한 뒤 옛 파일을 지운다. 둘 다 있으면 새 파일이 기준이다.

`moving` 중에 폴더가 다시 옮겨지면 새 계획이 `fromRoots`에 직전 목적지를 더하고 `currentRoot`를 바꾼 이동 기록을 원자적으로 교체한다. 옛 경로로 돌아온 경우도 같다. 그래서 모든 기록이 `fromRoots` 중 하나 또는 목적지의 이미지다.

### 4.4 학습의 최초 경로

- `default_namespace(project, install_id)`가 이동 기록의 `originRoot`로 해시를 계산한다. 이 함수의 호출부는 바꾸지 않아도 된다.
- `_project_key`와 `projectRoot` 비교 지점은 새 함수 `learning_identity(project)`를 거친다. `project`의 route가 가리키는 설치의 이동 기록을 읽는다. `project`가 `currentRoot`이거나 `fromRoots`에 들면 `originRoot`를 돌려준다. `moving` 중 옛 경로로 돌아온 폴더도 같은 namespace를 쓰기 위해서다. 기록이 없으면 `project`를 그대로 돌려준다.
- 전역 Selector는 반대로 최초 경로에서 현재 경로를 찾아야 한다. namespace 결속의 설치 ID로 이동 기록을 읽어 `currentRoot`를 얻고 route를 다시 증명한다.
- `verify_contributors`는 사례를 경로가 아니라 `(projectRoot, namespaceRoot)`로 묶는다. 옛 경로에 새 프로젝트가 온보딩돼도 섞이지 않는다.
- 학습은 route가 열린 프로젝트에서만 돈다. route는 마지막에 열리므로 `phase`는 보지 않는다. 이동 기록이 있는데 읽을 수 없으면 고정 사유로 보류하고 새 namespace를 만들지 않는다.

### 4.5 사라진 프로젝트의 정리

지금 정리는 옛 부모 폴더만 살펴 같은 부모 안의 이름 변경만 찾는다. 두 가지를 더한다.

- **inode 관측(macOS).** 옛 경로가 없을 때 `/.vol/<현재 dev>/<기록된 inode>`를 `O_DIRECTORY`로 연다. dev는 지금 연 옛 부모에서 얻는다. 열리고 소유자가 사용자면 `project_moved`다. 이미 파일을 옆으로 옮긴 단계였다면 기존 `_restore`가 되돌린다. 결과가 `ENOENT`일 때만 없는 것으로 보고, 그 밖의 오류는 보존한다.
- **이동 기록 확인.** `moving`이고 폴더가 목적지나 다른 곳에 있으면 삭제하지 않는다. 폴더가 사라졌으면 C7을 따른다. 정리는 저장 직전에 이동 기록이 바뀌었는지 보고 바뀌었으면 자기 기록을 쓰지 않는다. 남는 틈의 결과는 보존이라 데이터를 잃지 않는다.

`project_moved`는 지금 한 번 기록되면 풀리지 않는다. inode 관측으로 얻은 `project_moved`는 다시 관측한다. 휴지통에 넣은 프로젝트는 비울 때까지 보존되고, 비운 뒤 24시간을 새로 센다.

Linux에는 권한 없이 inode로 폴더를 여는 방법이 없다. 다른 부모로 옮긴 폴더는 24시간 안에 이동을 적용해야 보호된다.

이미 색인이 지워진 설치는 이동할 수 없다. 이동 계획은 `index_removed`로 끝난다. 새 경로의 `plan-fresh-wiki-origin`은 다음이 모두 맞을 때 옛 선택 파일의 교체를 포함해 받아들인다: 정리 영수증의 경로가 `route.json`의 경로와 같고, 영수증의 inode가 새 폴더의 inode와 같고, 영수증의 route SHA가 파일과 같다. 재온보딩은 새 설치이므로 학습은 이어지지 않는다.

### 4.6 setup 동작

| 동작 | 내용 |
|---|---|
| `plan-project-move --project <새 경로>` | 읽기 전용. 옛 경로와 새 경로, 바꿀 기록의 종류와 개수, 유지할 기록, 끊긴 연결 worktree, `proposalSha256`을 낸다 |
| `apply-project-move --project <새 경로> --accepted-move-sha256 <sha>` | 다시 증명하고 적용한다. 계획이 달라졌으면 `reviewed_move_changed` |

- 상태는 `review_required`, `moved`, `unchanged`, `rejected`, `deferred`(75), `recovery_required`다.
- 같은 요청을 다시 실행하면 `moving`은 이어서 끝나고 `done`은 `unchanged`다. 재실행의 SHA는 이동 기록의 `proposalSha256`과 대조한다.
- 계획 SHA는 신원과 경로, 기록 종류만 담는다. 계속 변하는 행 수는 넣지 않는다.
- `apply`는 다른 쓰기 동작과 같이 설치된 플러그인 캐시에서만 실행된다. 사용자에게는 setup skill의 자연어 요청으로 안내한다.
- 고정 거절 사유: `project_not_moved`, `project_copied`, `route_changed`, `install_not_selected`, `index_removed`, `cleanup_in_progress`, `explicit_learning_namespace`, `move_record_changed`.

### 4.7 SessionStart 안내

조건은 다음을 모두 만족할 때다.

- route가 닫혀 있고, 사유가 `route_project_mismatch`이거나 이동 기록이 `moving`이다.
- 현재 폴더의 inode가 journal의 `project_ino`와 같다. 복사본에는 안내하지 않는다.

문구는 한 줄이다: `[memvane] 프로젝트 폴더가 옮겨졌습니다. memvane setup에 폴더 이동 적용을 요청하세요.`

`hooks/run-hook`의 `blocked` 분기는 `update-queued`일 때만 기존 `onboarding-notice` 명령을 부른다. 문구가 있으면 출력하고 0으로, 없으면 지금처럼 3으로 끝난다. Codex는 JSON 형식을, Hermes는 기존 `notice` 전달 경로를 쓴다. 추가 작업은 작은 파일 둘과 journal 한 행 읽기, `lstat` 두 번이다. 디렉터리 순회와 git 실행은 없다. 예산은 `hook_budget.remaining(0.5)`이고 넘으면 안내 없이 지금 동작을 유지한다. 다른 hook에는 비용이 없다.

## 5. 상태 조합표

A는 옛 경로, B는 새 경로, C는 세 번째 경로다. 이동이 일으킨 유료 호출은 모든 칸에서 0이어야 한다. 4.3의 단계 번호를 쓴다.

### 5.1 중단 지점

| 칸 | 중단 | 그 상태의 hook | 같은 요청의 재실행 | 유료 |
|---|---|---|---|---|
| I1 | 2 이전 | B 거절. A로 되돌리면 정상 | 처음부터 적용 | 0 |
| I2 | 2와 3 사이 | B 거절. A로 되돌리면 정상 | 이어서 `moved` | 0 |
| I3 | 3과 4 사이 | A·B 모두 거절 | 이어서 `moved` | 0 |
| I4 | 3 또는 4의 트랜잭션 안 | SQLite가 이전 이미지로 되돌림 | I2 또는 I3과 같음 | 0 |
| I5 | 4와 5 사이, 5의 파일 사이 | A·B 모두 거절 | 이어서 `moved` | 0 |
| I6 | 6에서 새 파일을 쓰고 옛 파일을 지우기 전 | 거절 | 새 파일을 기준으로 옛 파일을 지움 | 0 |
| I7 | 6과 7, 7과 8 사이 | 거절. 정리는 보류 | 이어서 `moved` | 0 |
| I8 | 8의 selection과 route 사이 | 거절 | 이어서 `moved` | 0 |
| I9 | 8과 9 사이 | B recall과 학습 정상 | `done` 기록, `moved` | 0 |
| I10 | 9와 10 사이 | B 정상 | `unchanged`, 등록과 wake를 다시 요청 | 0 |

재실행하지 않으면 I3~I8은 거절 상태로 남고 SessionStart가 세션마다 안내한다. 사용자가 승인한 요청이므로 hook이나 resident가 대신 이어 가지 않는다. I9는 모든 기록이 이미 목적지 이미지라서 쓰는 데 지장이 없다.

### 5.2 동시 실행

| 칸 | 상황 | 결과 | 유료 |
|---|---|---|---|
| W1 | sync가 owner를 가짐 | `deferred`, 변경 없음 | 0 |
| W2 | compile이 lock을 가짐 | `deferred`, 변경 없음 | 0 |
| W3 | `mv` 순간 이미 나간 compile·teacher 호출 | 답을 저장하지 못하면 기존 재시도 규칙을 따른다. 적용이 새로 만든 호출은 없다 | 적용 0. `mv`로 답을 잃은 호출은 최대 진행 중이던 건수만큼 재시도될 수 있다 |
| W4 | A 경로를 기억한 worker가 적용 뒤 깨어남 | route 증명에서 끝남. A에 `.memvane`을 만들지 않아야 한다 | 0 |
| W5 | 적용 중 B의 hook | 거절 또는 빈 출력. 기록을 쓰지 않음 | 0 |
| W6 | 적용 중 학습 worker | A가 없고 route가 닫혀 끝난다. 학습 기록은 적용이 쓰지 않는다 | 0 |
| W7 | apply 두 개 | 하나만 진행, 다른 하나는 `deferred` | 0 |

W4는 확인이 필요하다. 위키의 큐·카드 writer 여덟 곳이 부모 폴더를 `parents=True`로 만든다. 구현 전에 A가 없을 때 이 writer 앞의 증명이 먼저 거절하는지 시험으로 고정한다.

### 5.3 경로와 신원

| 칸 | 상황 | 결과 | 유료 |
|---|---|---|---|
| P1 | A가 비어 있음 | 이동 | 0 |
| P2 | A에 온보딩하지 않은 새 폴더 | 이동. A는 건드리지 않음 | 0 |
| P3 | A에 다른 설치가 온보딩됨 | 이동. 설치 ID가 다른 포인터와 registry 행은 그대로 | 0 |
| P4 | 복사본, 다른 볼륨, 다른 inode | `project_copied`, 변경 없음, 재온보딩 안내 | 0 |
| P5 | A와 B가 이름의 대소문자만 다름 | 이동 | 0 |
| P6 | A가 B를 가리키는 심볼릭 링크 | 이동. 링크는 그대로 | 0 |
| P7 | 상위 폴더를 옮겨 여러 설치가 함께 이동 | 프로젝트마다 따로 이동 | 0 |
| P8 | A→B `done` 뒤 B→C | 새 이동. `originRoot`는 A | 0 |
| P9 | A→B `done` 뒤 B→A | 새 이동. 최초 경로와 현재 경로가 같아짐 | 0 |
| P10 | A→B `moving` 중 C로 이동 | 새 계획이 이동 기록을 교체하고 C로 끝남 | 0 |
| P11 | A→B `moving` 중 A로 복귀 | 새 계획이 A를 목적지로 끝냄 | 0 |
| P12 | 이동하지 않은 폴더 | `project_not_moved` | 0 |
| P13 | 활성화 전의 build를 옮김 | 프로젝트에 선택 파일이 없으므로 B에서 새로 온보딩. 옛 wake는 24시간 뒤 버려짐 | 0 |
| P14 | 활성화가 중간에 멈춘 설치 | `install_not_selected`. A로 되돌려 `recover-index-origin`을 끝낸 뒤 이동 | 0 |

### 5.4 정리 단계

| 칸 | 정리 기록 | 색인 | 결과 | 유료 |
|---|---|---|---|---|
| C1 | 없음, 또는 `tracking` 24시간 이내 | 있음 | 이동. 정리 기록 삭제 | 0 |
| C2 | `tracking` 24시간 경과, 삭제 전 | 있음 | 이동 | 0 |
| C3 | 보존 사유로 고정(`project_moved` 등) | 있음 | 이동. 정리 기록 삭제 | 0 |
| C4 | `staging` 또는 되돌릴 수 있는 `purging` | 옆으로 옮겨짐 | `cleanup_in_progress`. macOS는 resident가 되돌린 뒤 이동. Linux는 삭제가 끝나 C5가 될 수 있음 | 0 |
| C5 | `completed`, 또는 store가 지워진 `interrupted` | 없음 | `index_removed`. B의 새 온보딩 계획이 받아들여짐 | 이동 0. 새 온보딩은 별도 |
| C6 | 이동 `done` 뒤 B가 정말 사라짐 | 있음 | 새 관측으로 24시간 뒤 정리 | 0 |
| C7 | 이동 `moving` 중 폴더가 사라짐 | 있음 | 설치 쪽 단계를 끝낸 뒤 목적지 기준으로 24시간을 관측하고 정리. 그 전에 폴더가 다시 보이면 이동을 이어감 | 0 |

C7에서 설치 기록이 섞인 채로 있으면 정리의 증명이 영원히 맞지 않는다. 3·4·5·7단계는 프로젝트 폴더 없이도 끝낼 수 있으므로 정리가 같은 함수로 이 단계만 마친다. resident가 이동 단계를 실행하는 유일한 경우다. 이미 승인된 이동이고 프로젝트에는 쓰지 않는다.

### 5.5 worktree와 부팅, 버전

| 칸 | 상황 | 결과 | 유료 |
|---|---|---|---|
| G1 | 연결 worktree 없음 | 이동 | 0 |
| G2 | 외부 worktree, git 포인터가 끊김 | 이동. worktree recall은 `git worktree repair` 뒤 돌아옴 | 0 |
| G3 | 외부 worktree, 이동 전에 repair 완료 | 이동. 바로 정상 | 0 |
| G4 | 프로젝트 폴더 안의 worktree | store의 worktree 경로도 함께 바뀜. git 포인터는 G2와 같음 | 0 |
| G5 | 폴더 자체가 연결 worktree | 거절. main checkout만 대상 | 0 |
| B1 | 이동과 적용 사이에 재부팅해 `st_dev`가 바뀜 | 이동. inode와 내용으로만 대조 | 0 |
| B2 | `moving` 중 재부팅 | 이어서 `moved` | 0 |
| V1 | 모든 기록을 v1.1.18이 씀 | 이동. 형식이 같음 | 0 |
| V2 | v1 설치에서 이어받은 학습 namespace | K. 결속의 경로와 최초 경로가 같음 | 0 |
| V3 | v1.1.18이 옛 경로를 정리하는 중 업그레이드 | C1~C5와 같음 | 0 |

### 5.6 학습

| 칸 | 상황 | 결과 | 유료 |
|---|---|---|---|
| L1 | 활성화된 기본 namespace | 같은 폴더, 모델, 동의, 이력을 사용 | 0 |
| L2 | `teacher-switch.json`만 있음 | 끔 설정 유지 | 0 |
| L3 | 등록 기록 없음 | 최초 경로로 등록 | 이동 0. 등록 뒤 비용은 기존 규칙 |
| L4 | 갱신 또는 teacher 활성화가 중간에 멈춤 | 최초 경로로 이어감 | 0 |
| L5 | 전역 학습 작업이 이 프로젝트의 사례를 씀 | 현재 경로를 찾아 검증하고 계속 | 0 |
| L6 | 최초 경로 A에 새 설치가 온보딩됨 | 설치 ID가 달라 namespace가 다름. 전역 사례도 섞이지 않음 | 0 |
| L7 | 경로로 이름을 정한 명시적 namespace | `explicit_learning_namespace`, 변경 없음 | 0 |

## 6. 바꿀 파일

| 묶음 | 파일 |
|---|---|
| 새 모듈 | `memvane/install/project_move.py`(기록과 증명), `memvane/install/application/project_move.py`(계획과 적용), `memvane/store/blob/relocate.py`(8~12) |
| 설치·저널 | `app/setup_entry.py`, `install/api.py`, `install/application/onboarding_restore.py`, `install/project_cleanup.py`, `install/project_cleanup_evidence.py`, `journal/install_journal.py`, `journal/journal_reader.py`, `journal/initial_build.py` |
| 위키·registry | `wiki/intake/wiki_discovery.py`, `wiki/intake/wiki_backfill.py`, `wiki/pipeline`, `wiki/workspace/scan_state.py`, `registry/memvane_registry.py` |
| hook | `hooks/run-hook`, `host/onboarding_notice.py`, `hermes_adapter/core_bridge.py` |
| 학습 | `settings/types.py`, `settings/config.py`, `learning/default_enrollment.py`, `learning/context_learning/shared.py`와 `projectRoot`를 비교하는 약 16개 파일, `global_selector*.py` 다섯 개 |
| 문서 | `skills/setup/SKILL.md`, `docs/project-registry.md`, `install`·`journal`·`learning`의 README |

각 도메인은 자기 기록을 옮기는 함수를 자기 `api.py`로 내고, `install/application/project_move.py`는 순서와 lock만 맡는다.

## 7. CGC 영향

그래프의 `repo_path`는 이 작업의 worktree다. 결과는 제품 호출부와 테스트 호출부로 나눴다.

| 기호 | 제품 호출부 | 테스트 호출부 |
|---|---|---|
| `select_route` | host, journal, learning, sync, wiki, ui, resident, registry, recall, app, Hermes, logs의 약 60개 함수 | 31개 파일 |
| `_project_key` | `case_rotation.rotate`, `default_teacher`(2), `edit_git_migration`(2), `general_teacher.process_pending`, `prequential`(3), `prompt_retirement.retire`, `shared._consent`, `default_enrollment._shared_consent_matches`, `default_teacher_enable._shared`, `project_inspection._scores`, `project_learning_setup`(3) | 18개 파일 |
| `default_namespace` | `default_enrollment`(6), `default_renewal._renewal_namespace`, `selector_maintenance`(2) | 13개 파일 |
| `selected_namespace` | `selector_maintenance`(2), `default_teacher_enable`(3), `default_renewal.restore_stopped`, `default_enrollment`(2), `teacher_state._default_root` | `test_local_learning_settings.py` |
| `carried_from`, `intent_namespace` | `namespace_withdrawn`, `_previous_binding`, `carried_namespace`, `config._intent_learning_namespace` | 직접 호출 없음 |
| `profile_kind` | `default_teacher_enable`, `default_renewal_plan`, `shared_run`(2), `project_worker`(2), `global_selector_read`(2) | 1개 파일 |
| `_worktree_record`, `_worktree_row`, `_header` | `blob_store`, `view_store`(2), `view_reader._sealed_handle`, `store_ops.observe_binding` | 직접 호출 없음 |
| `foreign_pointers` | `retire_foreign_pointers`, `plan_fresh_wiki_origin` | `test_fresh_wiki_origin.py` |
| `retired_project_route` | `foreign_pointers` | 직접 호출 없음 |
| `project_absence` | `_candidate`, `_final_proof`, `reference_targets` | 직접 호출 없음 |
| `register_project`, `pointer_path` | `_register_initial_build`, `registered_pointer_path`, `lookup`, `_retire_pointer_in` | `test_initial_build_v1.py` |
| `settings_identity_digest` | `_classify_v4`, `install_journal._route`, `onboarding_workflow._settings_identity` | `test_settings_learning_keys.py` |
| scan-state `project_key` | `lifecycle_requests._paths`, `wiki_source_retire`(3), `wiki_prune`(2), `wiki_lifecycle.run`, `wiki_dedup_scan`(2) | 조회하지 않음 |
| `onboarding_notice` | 자기 모듈의 `main`(`hooks/run-hook`이 실행) | 2개 파일 |

그래프의 한계가 있다. `_shared._project_key`처럼 모듈 별칭으로 부르는 곳(`shared_queue`, `shared_cases`)은 빠져 `rg`로 보완했다. `journal/api.py`의 전달 함수는 `retire_project_pointer`의 호출부로 잘못 잡힌다. `verify_contributors`는 그래프 결과에 없어 `rg`로 찾았다: `global_selector_recovery`(4), `global_selector_apply`(2), `global_selector_locks`(1). `직접 호출 없음`은 그래프 기준이며 시험이 상위 함수로 덮는지는 구현 전에 확인한다.

영속 기록의 writer와 reader는 3절 표에 있다.

## 8. 시험 계획

- **기록 누락 방지.** 온보딩, compile, dedup, lifecycle, 학습 등록을 마친 합성 프로젝트를 옮기고 적용한 뒤 상태 폴더 전체에서 옛 경로와 해시를 찾는다. 남은 위치가 3절의 K·D 목록과 정확히 같아야 한다. 새 기록이 생기면 이 시험이 실패한다.
- **중단.** 4.3의 쓰기마다 프로세스를 끊는 주입점을 두고 I1~I10을 돈다. 재실행 뒤 기록 바이트가 중단 없는 실행과 같고 유료 호출은 0이다.
- **신원.** P1~P14. 거절 칸은 상태 폴더 전체의 해시가 전후로 같다.
- **정리.** C1~C7은 주입한 시계로 돈다. inode 관측은 macOS에서 실제 `mv`로, Linux에서는 보호되지 않음을 고정한다.
- **유료 호출.** 가짜 CLI의 실행 횟수로 센다. 끝나지 않은 compile 행, refresh 기록, dedup snapshot이 있는 상태에서 적용한 뒤 모든 pass를 돌린다.
- **학습.** L1~L7. L1은 namespace 전체의 바이트가 적용 전후로 같다.
- **업그레이드.** v1.1.18 태그의 writer가 만든 상태를 입력으로 V1~V3을 돈다.
- **hook.** 이동, 복사, 진행 중, 정상 네 경우에 Claude·Codex·Hermes의 출력과 종료 코드를 확인한다.
- 모든 시험은 Python 3.13과 시스템 Python 3.9에서 돈다.

## 9. 커밋과 크기

| 커밋 | 내용 | 제품 코드 | 시험 |
|---|---|---|---|
| 1 | 이동 기록, 증명, 읽기 전용 계획 | 약 300줄 | 약 300줄 |
| 2 | store·journal·설치 기록의 적용과 재실행 | 약 400줄 | 약 500줄 |
| 3 | 위키·registry·wake | 약 250줄 | 약 350줄 |
| 4 | 학습의 최초 경로 | 약 250줄, 약 20개 파일 | 약 400줄 |
| 5 | 정리의 inode 관측, 색인 삭제 뒤 재온보딩 | 약 150줄 | 약 300줄 |
| 6 | setup 동작 공개, SessionStart 안내, 문서 | 약 150줄 | 약 200줄 |

제품 약 1,500줄, 시험 약 2,050줄로 L이다. 줄 수는 시제품(store·journal·설치·위키 핵심 약 80줄)과 비슷한 모듈의 크기로 어림했다.

커밋 6 전에는 사용자가 `apply`를 부를 수 없다. 한 릴리스에 담기 어려우면 커밋 5만 먼저 낼 수 있다. 다른 부모로 옮긴 설치의 색인을 지키고, 이미 지워진 설치의 재온보딩을 연다. 커밋 1~4와 6은 나누지 않는다. 4 없이 내면 이동한 프로젝트의 학습이 멈춰 합격 조건을 어긴다.

## 10. 사용자 결정

| # | 결정 | 추천 |
|---|---|---|
| U1 | 설치 폴더에 새 영속 파일 `project-move.json`을 두고 완료 뒤에도 보존 | 승인. 커밋 지점과 학습의 최초 경로를 한 파일이 맡는다. 새 설정 키는 없다 |
| U2 | 학습 기록에 옛 경로를 계속 남김 | 승인. 옮기면 승인 서명과 사례 키를 다시 만들어야 한다. 상태 화면은 현재 경로를 보여 준다 |
| U3 | store의 불변 trigger를 이동 트랜잭션 안에서만 떼고 다시 만듦 | 승인. 적용 전후 schema manifest가 같음을 확인한다 |
| U4 | 경로로 이름을 정한 명시적 학습 namespace가 있으면 이동을 거절 | 이번 릴리스는 거절. 허용하면 옛 경로의 새 프로젝트가 같은 namespace를 쓸 수 있다 |
| U5 | inode가 남아 있는 프로젝트(휴지통 포함)의 색인을 정리하지 않음 | 승인. 비운 뒤 24시간을 새로 센다 |
| U6 | Linux에서 다른 부모로 옮긴 폴더는 24시간 안에만 보호 | 승인. 권한 없이 확인할 방법이 없다. 문서에 적는다 |
| U7 | 연결 worktree의 git 포인터를 고치지 않고 `git worktree repair`를 안내 | 승인. git 저장소 기록은 사용자 소유다 |
| U8 | SessionStart 안내가 있을 때 종료 코드를 3에서 0으로 바꾸고 4.7의 문구를 출력 | 승인 |
| U9 | 동작 이름 `plan-project-move`, `apply-project-move` | 승인 |
| U10 | `mv` 순간 이미 나간 유료 호출의 답을 잃으면 기존 재시도 규칙을 따름 | 승인. 적용 동작이 막을 수 없는 시점이다 |

## 11. 리뷰가 확인할 점

- 3절에서 M·P가 아닌 기록이 유료 호출이나 데이터 손실을 만들 수 있는가.
- 3단계 뒤 A와 B의 모든 reader와 writer가 거절되는가. 이 순서는 시제품으로 실행하지 않았다. 시제품은 store를 먼저 썼다.
- W4와 C7의 결과가 수용 가능한가.
- 학습 비교 지점 약 35곳 중 최초 경로로 바꾸면 안 되는 곳이 있는가.
