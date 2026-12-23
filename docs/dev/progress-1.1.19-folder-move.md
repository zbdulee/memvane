# 1.1.19 프로젝트 폴더 이동 설계

상태: 커밋 1(정리의 inode 관측, 색인이 지워진 설치의 재온보딩, 옛 경로 재생성 방지)은 구현돼 있다. 커밋 2~6은 설계이며, 「커밋 2~6 전에 풀 것」을 해결하고 5절 상태 조합표를 독립 리뷰로 확정한 뒤 구현한다. 4.5의 「커밋 1」과 5.7이 구현된 동작이고, 나머지 절의 이동 적용은 설계다.
기준 커밋은 `8d444069`다. 제품 코드가 v1.1.18 태그와 같으므로 아래 writer는 모두 v1.1.18의 writer이기도 하다.

## 1. 결론

- 새 경로를 실제로 비교하는 기록만 옮긴다. `scopeId`와 서명된 학습 기록은 최초 경로를 그대로 둔다.
- 학습은 **비교에는 최초 경로를, 파일 접근에는 현재 경로를** 쓴다. 경로 해시로 이름을 정한 비공개 학습 폴더는 다시 만들 수 없는 원본(`learning.sqlite3`)이므로 새 해시로 이름을 바꾼다. 비교한 두 방법은 4.4에 있다.
- 커밋 지점은 설치 폴더의 이동 기록 `project-move.json` 한 번의 원자적 쓰기다. 그 뒤의 단계는 같은 입력에서 같은 값을 계산하므로 어디서 끊겨도 다시 실행하면 끝난다. 폴더를 되돌리고 적용하면 이전 상태로 돌아간다.
- 이동 중인 설치에는 해제·복구·활성화·첫 색인 준비를 `project_move_pending`으로 거절한다. 거절하지 않으면 늦은 단계에서 해제가 반쯤 실행돼 설치가 풀린다(실행으로 확인).
- 첫 색인 포인터가 옛 경로를 붙잡고 있는 동안에는 새 프로젝트가 옛 경로에 온보딩되지 않는다. 그래서 포인터를 지우는 단계를 경로 해시 기록을 모두 옮긴 뒤에 둔다.
- 유료 호출이 나간 순간 폴더를 옮겨도 worker는 옛 경로에 빈 원장을 만들지 않는다. 폴더를 만드는 공통 함수가 프로젝트 폴더 자체는 만들지 않는다(커밋 1).

## 2. 확인 방법과 결과

격리한 HOME에 제품 코드 사본을 두고 이 설계대로 고친 시제품을 돌렸다. 저장소의 제품 코드는 바꾸지 않았다. 유료 CLI와 학습기는 가짜이고 호출 수를 셌다. 모든 실행은 Python 3.13이다.

| 실험 | 결과 |
|---|---|
| 이동만 하고 적용하지 않음 | inode 유지. 새 경로의 hook은 종료 코드 3, `route_project_mismatch` |
| 4.3 순서로 적용 | 같은 generation으로 recall. sync `unchanged`, 진행 중이던 compile 행 처리, 유료 0 |
| 쓰기 지점 15곳에서 중단 | 모두 재실행으로 끝났다. 기록 전체의 논리 내용이 중단 없는 이동과 같고 유료 0(5.1) |
| 7곳에서 중단한 뒤 폴더를 되돌려 적용 | 모두 이전 상태의 내용과 같고 recall이 돌아왔다 |
| 중단 뒤 세 번째 경로로 이동 | 적용이 끝나고 recall이 돌아왔다 |
| 학습 worker와 전역 Selector | 사례와 이력이 이어졌다(2.1) |
| 이동 전후의 학습 namespace 파일 바이트 | 바뀐 파일 0개. 위치 파일 하나가 새로 생긴다 |
| 적용 전 옛 경로에 새 프로젝트를 온보딩 | `initial_build_already_registered`로 거절 |
| 적용 뒤 옛 경로에 새 프로젝트를 온보딩 | 성공. 학습 namespace와 비공개 폴더가 섞이지 않음 |
| 유료 호출 중에 폴더를 옮김 | 5.2의 W3·W4 |
| 이동 중 해제·복구 | 5.1의 T1~T3 |
| 복사본을 목적지로 지정 | `project_copied`, 쓴 파일 0개 |
| 상위 폴더를 옮김 | 지금 정리는 `project_unobservable`로 보류한다. 상태 폴더의 현재 dev로 `/.vol`을 열면 새 위치가 나온다 |
| `moving` 중 폴더 삭제 | 5.4의 C7 |
| 처리 영수증 | 경로를 그대로 두면 `backfill_receipt_invalid`, 옮기면 정산 1건이 정상으로 끝남 |
| 학습 시험의 기본 runner를 시제품 코드로 실행 | 모듈 89개 통과, 3개 실패(`test_old_bundle_110`, `test_old_bundle_121`, `test_learning_runtime_resources`). 실패는 사본 저장소에 출시 태그가 없어서다. 나머지 여섯 runner는 돌리지 않았다 |

### 2.1 학습 worker와 전역 Selector

프로젝트 두 개를 기본 teacher로 등록하고 사례를 모은 뒤 하나를 옮겼다. 사례 하나는 판정을 기다리는 상태로 이동을 건넜다.

| 시점 | 사례 상태(모두 `active`) | 비공개 `samples` | 전역 소비 | teacher 호출 누계 | 전역 학습 누계 |
|---|---|---|---|---|---|
| 이동 전 | gold 2, queued 1 | 3 | 3 | 3 | 1 |
| 적용 직후 | gold 2, queued 1 | 3 | 3 | 3 | 1 |
| 새 경로에서 학습 worker 한 바퀴 | gold 3 | 3 | 3 | 4 | 1 |
| 전역 회차, 새 사례 하나, worker, 전역 회차 | gold 4 | 4 | 5 | 5 | 3 |
| 새 사례 없이 전역 회차 | gold 4 | 4 | 5 | 5 | 3(`no_new_gold`) |

- 늘어난 teacher 호출 2건은 이동 전부터 기다리던 사례와 이동 뒤 새로 모은 사례의 몫이다. 이동 때문에 생긴 호출은 0건이다.
- 전역 소비 수에는 다른 프로젝트의 1건이 들어 있다. 이미 소비한 사례를 다시 세지 않는다.
- `_reconcile_cases`가 `historical`로 바꾼 사례는 0건이다.
- 버전이 오른 것으로 꾸민 전역 sweep은 두 프로젝트를 모두 찾았고, 옮긴 프로젝트에는 새 경로로 요청했다. 요청 뒤의 갱신 실행은 가짜로 막았다.
- 비공개 폴더의 이름과 위치 파일을 옮기지 않은 대조 실행에서는 `_case_active`가 거짓이 됐고, 학습 worker가 실패했고, `_reconcile_cases`가 `active` 사례 3건(gold 2, queued 1)을 모두 `historical`로 바꿨다.

### 2.2 실행하지 않은 것

코드로만 읽고 실행하지 않은 것은 다음과 같다.

- wake 행과 resident 등록(격리 환경에서는 wake가 시작되지 않는다), registry 행의 갱신, 정리 기록의 삭제와 24시간 경과
- 재부팅으로 `st_dev`가 바뀐 상태, Linux, 시스템 Python 3.9
- lock 경합(W1, W2, W7), 이동 순간 실행 중이던 학습 worker(W6), 이어받은 namespace(V2)
- setup 동작과 SessionStart 안내, 명시적 namespace의 거절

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
| 41 | 설치의 backfill 처리 영수증 `*.receipts/*.json` | `cwd` | `write_discard_receipt` / `reconcile_discards` | `backfill_receipt_invalid`로 정산이 멈춤 | M. 15와 같은 단계에서 옮긴다. 파일 이름에는 경로가 없다 |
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
| 39 | 비공개 학습 폴더 `live-selection/<경로 해시>`(또는 `contextLearning.stateRoot` 아래)의 `learning.sqlite3`: samples, tombstones, labels, manifests, family_splits 등 | 폴더 이름 | M. 폴더 이름만 새 해시로 바꾼다. 다시 만들 수 없는 원본이다. 잃으면 `_case_active`가 거짓이 돼 모든 사례가 `historical`이 되고 유료 판정이 버려진다 |
| 42 | 39 안의 `corpus_snapshots.body` | 경로 | K. 과거 corpus의 기록이다. 새 경로의 corpus는 새 snapshot으로 추가된다. 유료 호출을 만들지 않는다 |

31~38의 writer는 `default_enrollment`, `project_learning_setup`, `learning_profile`, `teacher_consent`, `shared*`, `general_*`, `global_selector*`다. reader는 같은 모듈과 `settings/config.py`다. 지금은 비교 지점이 현재 경로와 달라 거절되거나 빈 namespace를 고른다.

31~38을 옮기지 않는 이유는 세 가지다. 수치는 4.4에 있다.

- `acceptedSha256` 연쇄가 깨져 승인을 새로 만드는 셈이 된다.
- cohort와 사례 증거 키가 바뀌면 이미 소비한 사례를 다시 세고, 학습·평가 분할이 섞일 수 있다.
- 실행 중인 전역 학습 작업의 manifest도 함께 고쳐야 한다.

### 3.5 git

| # | 기록 | 처리와 이유 |
|---|---|---|
| 40 | `.git/worktrees/<이름>/gitdir`, 외부 worktree의 `.git` | K. git의 기록이므로 고치지 않는다. 계획이 끊긴 worktree와 `git worktree repair <경로>`를 보여 준다 |

합계는 42종이다. M 16, P 6, K 12, D 8이다.

### 3.6 누락 대조

온보딩, compile, dedup, lifecycle과 요청, registry 등록, 학습 등록, 유료 판정, 전역 학습을 모두 마친 합성 상태를 대상으로 상태 폴더, 학습 폴더, 프로젝트 `.memvane`과 `.git`에서 경로와 그 해시를 찾았다. 표에 없던 것은 42 하나였다. 41은 이 상태에서 만들어지지 않아 실제 영수증 writer를 쓰는 별도 실행으로 확인했다. 적용 뒤 옛 경로와 해시가 남은 곳은 K와 D로 정한 기록, registry 행(이동 단계가 시제품에 없다), 새로 둔 두 파일의 `originRoot`뿐이다.

### 3.7 이름에 설치 ID가 없는 기록의 소유

17~19와 39는 이름과 내용에 설치 ID가 없다. 소유는 첫 색인 포인터(13)로 증명한다.

- `register_project`는 같은 경로의 포인터가 다른 설치를 가리키면 `initial_build_already_registered`로 거절한다. 옛 경로의 포인터가 이 설치를 가리키는 동안 다른 설치는 그 경로에서 온보딩을 끝낼 수 없고, 이 기록을 쓰는 작업은 선택된 route의 hook과 worker가 시작한다. lifecycle worker는 시작된 뒤 route를 다시 묻지 않고 상태를 쓸 수 있어, 구현 때 이 쓰기 앞에 route 확인을 둔다.
- 그래서 적용은 옛 포인터의 `installId`가 이 설치일 때만 17~19와 39를 옮기고, 다 옮긴 뒤에 옛 포인터를 지운다. 중단 뒤 재실행에서 옛 포인터가 없으면 이미 옮긴 것이다.
- 포인터가 없거나 다른 설치를 가리키는데 이동이 이 단계 전이면 `path_records_unproved`로 거절하고 아무것도 바꾸지 않는다. 정상 writer로는 만들어지지 않는 상태다.
- 새 해시의 비공개 폴더가 이미 있으면 비어 있을 때는 지우고, 내용이 있으면 `<해시>.superseded-<설치 ID>`로 옮겨 둔다. 그 경로에 있던 이전 프로젝트의 자료라 섞지 않는다.

## 4. 동작

### 4.1 이동 기록

`설치/project-move.json`(0600)과 `namespace/project-location.json`(0600)을 새로 둔다.

| `project-move.json` 필드 | 뜻 |
|---|---|
| `schema`, `installId` | 형식과 설치 |
| `phase` | `moving` 또는 `done` |
| `originRoot` | 처음 온보딩한 경로. 몇 번을 옮겨도 바뀌지 않는다 |
| `fromRoots` | 아직 기록에 남아 있을 수 있는 경로 |
| `currentRoot`, `projectInode` | 목적지와 폴더 inode |
| `proposalSha256` | 승인된 계획 |

`project-location.json`은 `schema`, `originRoot`, `currentRoot`, `installId`를 담는다. 전역 Selector는 namespace에서 출발해 폴더를 찾는다. 이어받은 namespace의 결속에는 이전 설치의 ID가 있어 결속만으로는 지금 설치의 이동 기록에 닿지 못한다. 이 파일은 위치를 알려 줄 뿐이고, 지목한 설치의 `project-move.json`과 `originRoot`·`currentRoot`가 같을 때만 믿는다. 설치마다 상태를 훑는 방법은 최대 4,096개를 읽어야 해서 택하지 않는다.

설치 상태에서 최초 경로를 추론하는 방법도 비교했다. 등록 전에 teacher를 끈 설치에는 `teacher-switch.json`만 있고 `default-learning.json`이 없다. 이때 새 경로로 namespace를 계산하면 끔 설정을 잃고 유료 호출이 시작될 수 있다. 그래서 설치 쪽 파일이 필요하다.

### 4.2 신원 증명

계획과 적용은 다음을 모두 확인한다. 하나라도 틀리면 아무것도 바꾸지 않는다.

1. 새 폴더는 사용자가 소유한 실제 디렉터리이고 심볼릭 링크를 거치지 않는다.
2. 폴더 inode가 journal의 `project_ino`와 같다. git 프로젝트는 `.git` 폴더의 inode도 `repository_json`과 같다.
3. 프로젝트 `route.json`의 SHA가 journal의 `route_sha`와 같다. 진행 중인 이동에서는 설치의 `route.json`을 `fromRoots` 또는 `currentRoot`로 바꾼 값 중 하나와 같다.
4. `route.json`의 설치 ID가 실제 설치 폴더와 journal의 ID와 같고, 상태 폴더와 store의 inode도 같다.
5. 옛 경로가 없거나, 다른 inode이거나, 같은 inode지만 디렉터리에 적힌 실제 이름이 다르다. 마지막은 대소문자만 바꾼 이름 변경이다.
6. journal이 `selected`이고 다른 전환이 진행 중이 아니다.

다른 프로젝트의 기록을 옮기지 않는 근거는 두 겹이다. 대상 설치는 폴더 안의 `route.json`이 가리키고 그 설치의 journal이 inode와 route 바이트로 되짚어 확인한다. 공용 저장소에서는 설치 ID가 같은 registry 행, 내용이 이 설치를 가리키는 첫 색인 포인터, 이 프로젝트 경로로 계산한 scan-state 이름만 건드린다. 복사본은 바이트가 같아도 inode가 다르다. 다른 볼륨으로 옮긴 폴더도 새 inode를 받는다. 우연히 inode가 같더라도 옛 폴더 기준의 3·4번과 `.git` inode가 함께 맞아야 한다. 저장된 `st_dev`는 비교하지 않는다.

inode가 다시 쓰이는 경우는 다음과 같이 본다.

- 다시 쓰인 inode만으로는 통과하지 못한다. 새 폴더 안에 이 설치의 `route.json`과 같은 바이트가 있어야 하고, git 프로젝트는 `.git`의 inode도 같아야 한다.
- 남는 경우는 원본을 지운 뒤 복사본이 같은 번호를 받는 경우다. git이 아닌 프로젝트는 폴더 inode와 route 바이트만 확인하므로 받아들여질 수 있다. 원본이 이미 없어 한 설치를 두 폴더가 함께 쓰는 일은 없고, recall은 원문 SHA-256을 다시 확인한다. 이 결과는 허용한다.
- APFS는 파일 번호를 다시 쓰지 않는 것으로 알려져 있고 ext4는 다시 쓴다. 정리의 inode 관측은 macOS에서만 하므로 Linux의 재사용이 정리 판정에 들어가지 않는다.

### 4.3 적용 순서

lock은 기존 전환 순서를 따른다: 설치 lock, build owner, sync owner, compile 실행 lock과 위키 mutation lock, reader lease 배타, 학습 프로필 lock과 학습 worker lock. 하나라도 잡지 못하면 `busy`와 종료 코드 75로 끝나고 아무것도 바뀌지 않는다.

1. 증명을 다시 하고 계획 SHA를 대조한다.
2. **`project-move.json`을 `moving`으로 쓴다. 여기가 커밋 지점이다.**
3. journal(6·7)을 한 트랜잭션으로 바꾼다.
4. store(8~12)를 한 트랜잭션으로 바꾼다. 커밋 전에 같은 트랜잭션에서 schema manifest가 그대로인지, `integrity_check`와 `foreign_key_check`가 깨끗한지 확인하고 아니면 되돌린다.
5. `build.json`, `ledger.json`, `설치/route.json`을 바꾼다.
6. 첫 색인 포인터(13)를 새 이름으로 쓰고, 위키 기록(14~19, 41)과 비공개 학습 폴더(39)를 옮기고, `project-location.json`을 쓴다. **그 뒤에 옛 포인터를 지운다.**
7. registry 행(24)을 옮기고 `tracking` 상태의 정리 기록(25)을 지운다.
8. 프로젝트 `selection.json`, 이어서 `route.json`을 쓴다. route가 열린다.
9. `project-move.json`을 `done`으로 바꾼다.
10. registry에 명시적으로 등록하고 새 경로의 sync와 compile wake를 요청한다. 실패해도 다음 SessionStart가 복구한다.

journal의 새 값은 store와 route의 새 값에서 나온다. 둘 다 저장된 내용만으로 계산되므로 store를 쓰기 전에 구할 수 있다. 7~12의 새 값은 폴더를 다시 관측하지 않고 저장된 행의 경로만 바꿔 계산한다. 폴더 inode와 git 폴더 inode는 이동으로 바뀌지 않고, 적용 뒤의 sync가 새로 관측한 결속이 이 값과 같아 `unchanged`가 됐다.

#### 이동 중에 무엇이 막는가

route 분류(`_classify_v4`)는 journal을 읽지 않는다. 그래서 단계마다 막는 지점이 다르다. 실제 hook과 worker를 각 지점에서 돌린 결과다.

| 끝난 단계 | 새 경로 B | 옛 경로 A로 되돌렸을 때 |
|---|---|---|
| 2 | 분류 `route_project_mismatch` | 정상. 기록이 모두 옛 값이다 |
| 3~7 | 분류 `route_project_mismatch` | 분류는 `candidate`로 통과한다. 그 뒤의 journal 증명이 `selected_route_changed`로 거절한다 |
| 8의 `selection.json` | 분류 `selection_marker_invalid` | 분류 `selection_marker_invalid` |
| 8의 `route.json` 이후 | 정상 | 분류 `route_project_mismatch` |

3단계 뒤 A에서 종류별로 막는 곳과 쓴 것은 다음과 같다.

| 실행 | 막는 곳 | 쓴 것 |
|---|---|---|
| recall, SessionStart, posttool, compile, index, file-change hook | `run-hook` 다음의 선택 증명. 종료 코드 3 | 설치의 `events.jsonl` 한 줄 |
| sync, compile worker | 선택 증명 예외 | 없음 |
| lifecycle | 선택 증명 실패로 `route: unavailable` | 로그 |
| 학습 worker | 선택 증명 실패로 `failed` | 없음 |
| registry 등록 | `unproved`(`journal_unselected`) | 없음 |
| 새 온보딩 계획 | `project_selection_already_exists` | 없음 |
| 해제, 복구, 활성화, 첫 색인 준비 | 이동 기록 확인 `project_move_pending`(새로 둔다) | 없음 |

#### 기록마다 확인하는 값과 처리

이동 기록에 기록별 옛 값과 새 값을 저장하지 않는다. 새 값은 지금 내용의 경로만 바꾼 결과라 다시 계산할 수 있고, 저장해 두면 그 사이의 정당한 변경까지 충돌로 본다. 대신 신원 필드로 자기 기록인지 확인한다.

| 기록 | 신원 필드 | 경로 값 | 다른 필드가 바뀐 경우 |
|---|---|---|---|
| journal | `install_id` | `fromRoots` 또는 `currentRoot` | 보존 |
| store | `incarnation`, `scope_id` | 같음 | 보존 |
| build, ledger, 설치 route | `installId`, `storeIncarnation` | 같음 | 보존. `routeSha256`만 새로 쓴다 |
| 포인터, registry 행 | `installId` | 같음 | 다른 설치의 것이면 건너뛴다 |
| discovery, backfill, 영수증 | 설치 폴더 안의 위치, 저장된 `scopeId` | 같음 | 보존 |
| 위키 원장 행 | `selectedRoute`의 설치 ID | 행마다 확인 | 보존. 다른 설치의 행은 건너뛴다 |
| 17~19, 39 | 3.7의 포인터 | 같음 | 보존 |
| 프로젝트 `selection.json`, `route.json` | `installId` | 같음 | 아래의 나감 |

- 경로가 이미 `currentRoot`면 쓰지 않고, `fromRoots` 중 하나면 바꿔 쓴다. 이 규칙이라 다른 정당한 쓰기가 끼어도 멈추지 않는다.
- `fromRoots`와 `currentRoot` 중 하나가 다른 하나의 안에 있으면 문자열 치환을 두 번 할 수 있어 계획 단계에서 `project_move_nested_path`로 거절한다. 다른 이름으로 한 번 옮긴 뒤 다시 옮기면 된다.
- **되돌리기:** 폴더를 이전 위치로 옮기고 이동을 적용한다. 목적지가 이전 경로인 같은 절차다.
- **나가기:** 설치 쪽 기록의 신원 필드가 다르거나 읽을 수 없으면 `move_record_damaged`로 끝난다. 같은 입력으로 계속 보류하지 않도록, 새 경로의 `plan-fresh-wiki-origin`이 이 상태를 `index_removed`와 같이 받아들인다. 새 설치가 되며 학습은 이어지지 않는다. 프로젝트 쪽 파일의 `installId`가 다르면 사용자가 이미 다른 설치를 고른 것이므로 이동을 `superseded`로 닫는다.

`install_lock`을 잡는 전환은 이동 기록을 먼저 읽는다. `moving`이거나 읽을 수 없으면 `project_move_pending`이다. 이동 자신, 정리의 C7 처리, 사용자가 전부 삭제를 고른 `state-cleanup --all-state`만 예외다. 학습 설정·갱신·teacher 활성화는 선택된 route를 먼저 증명하므로 route가 닫혀 있는 동안 실행되지 않는다.

`moving` 중에 폴더가 다시 옮겨지면 새 계획이 `fromRoots`에 직전 목적지를 더하고 `currentRoot`를 바꾼 이동 기록을 원자적으로 교체한다. 옛 경로로 돌아온 경우도 같다.

### 4.4 학습

두 방법을 비교했다. 수치는 시제품 diff와 3.6의 대조에서 셌다.

| 기준 | ① 최초 경로를 유지하고 비교와 파일 접근을 나눔 | ② 학습 기록을 새 경로로 옮김 |
|---|---|---|
| 고치는 곳 | 비교 약 73줄, 파일 접근 약 25줄, 31개 파일. 새 모듈 약 65줄 | 비교 지점은 그대로. namespace 하나에서 경로나 namespace 경로가 든 파일 12종, 표 8종, 전역 표 3종과 파일 3종의 재작성 코드 |
| 깨지는 서명과 키 | 없음. namespace 파일 바이트가 그대로다 | `acceptedSha256` 5종과 `runtimeApprovalSha256`, `project_key`, `case_evidence_key`, namespace 폴더 이름과 그 해시를 담은 작업·정책·checkpoint |
| 옛 경로의 새 프로젝트 | 설치 ID가 달라 namespace가 다르다. 비공개 폴더는 이름을 바꿨으므로 새로 만든다. 전역 사례는 `(projectRoot, namespaceRoot)`로 나눈다 | 섞이지 않는다 |
| 중단 복구 | 폴더 이름 바꾸기와 파일 하나. 각각 원자적이고 다시 실행할 수 있다 | 파일, namespace DB, 비공개 DB, 전역 DB에 걸쳐 한 트랜잭션이 될 수 없다. 서명 사이의 중간 상태마다 복구 규칙이 필요하다 |
| 전역 Selector 기여 | 소비 기록이 그대로 맞는다 | 증거 키가 바뀌어 소비한 사례를 새 사례로 센다. 다른 프로젝트가 함께 쓰는 원장과 실행 중 작업의 manifest까지 고쳐야 한다 |

**①을 택한다.** ②는 승인 서명을 이동 동작이 새로 만들어야 하고, 계정이 함께 쓰는 전역 원장을 한 프로젝트의 이동이 다시 써야 한다. ②로 바꿀 근거는 최초 경로를 파일로 여는 곳을 시험으로 다 찾을 수 없다는 증거다.

- **비교.** `identity(project)`는 프로젝트의 `route.json`이 가리키는 설치의 이동 기록을 읽는다. `project`가 `currentRoot`면 `originRoot`를, 아니면 `project`를 돌려준다. `_project_key`, `default_namespace`, `projectRoot` 비교, 새 제안과 사례 행의 `projectRoot`가 이 값을 쓴다.
- **파일 접근.** `location(namespace, 저장된 경로)`는 `project-location.json`을 이동 기록과 대조해 현재 폴더를 돌려준다. `project_scope`의 `owner`·`require`·`_envelope`, `shared_cases`의 `_case_active`·`trial_eligible`, `global_selector_read`의 검증·철회 판정, `global_selector_locks`, `global_selector_sweep`, `global_selector_apply`, `automatic_staging`, `candidate_apply`, `candidate_close`, `live_select`, `learning_profile._check_scope`, `runtime_authorization`, `shared_run`, `project_learning_setup.activate`가 쓴다.
- 저장된 최초 경로를 `identity`에 넣지 않는다. 옛 경로에 있는 다른 프로젝트의 최초 경로로 잘못 바뀔 수 있다. 저장된 값은 먼저 `location`을 거친다.
- `verify_contributors`와 `verify_single_ref`는 사례를 `(projectRoot, namespaceRoot)`로 묶는다.
- 전역 sweep의 대기 목록에는 현재 경로가 들어간다. 읽을 때 `location`을 거치지 않으면 이동 전에 기록된 항목이 버려지므로, 목록의 경로도 namespace에서 다시 구한다.
- `host_inventory`와 hook이 쓰는 호스트 목록은 실제 폴더의 관측이므로 현재 경로를 쓴다.
- 비공개 폴더는 이름을 바꾸므로 `seam._private_state`는 그대로 둔다. 폴더의 부모는 `contextLearning.stateRoot`가 있으면 그 폴더다.
- 두 파일 중 하나를 읽을 수 없으면 고정 사유로 보류하고 새 namespace를 만들거나 사례 상태를 바꾸지 않는다. `_reconcile_cases`는 위치를 증명하지 못한 사례를 `historical`로 바꾸지 않는다.

### 4.5 사라진 프로젝트의 정리

정리는 옛 부모 폴더를 살펴 같은 부모 안의 이름 변경을 찾고, macOS에서는 inode도 조회한다. 이동 기록 확인은 커밋 2~6의 설계다.

- **inode 관측(macOS, 커밋 1).** `project_absence`가 옛 이름의 부재와 부모의 장치 번호를 확인한 뒤 `/.vol/<dev>/<기록된 inode>`를 `stat`으로 본다. 디렉터리가 있으면 `project_relocated`로 보존하고, 이미 파일을 옆으로 옮긴 단계였다면 기존 `_restore`가 되돌린다. `ENOENT`만 폴더가 없다는 증거다. `EPERM`·`EACCES`·`EIO` 같은 다른 오류는 `project_unobservable`로 보존한다. 관측이 `project_absence` 안에 있으므로 정리 회차의 첫 확인, 파일을 지울 때마다 하는 `_final_proof`, 연결 worktree의 확인이 모두 거친다. 상위 폴더를 통째로 옮겨 옛 부모를 열 수 없으면 inode를 보지 않고 `project_unobservable`로 보류한다. 볼륨이 빠진 것과 구분할 수 없기 때문이고, 어느 쪽이든 지우지 않는다.
- **보호 범위.** 설치 상태 폴더와 같은 볼륨에 있는 프로젝트다. 정리의 증명은 저장된 프로젝트 dev와 상태 dev가 같을 때만 현재 dev로 바꿔 계산한다. 다른 볼륨의 프로젝트는 재부팅으로 dev가 바뀌면 `project_parent_changed`로 보류되고, 그 볼륨이 inode 조회를 지원하는지는 확인하지 않는다.
- **이동 기록 확인(커밋 2~6).** `moving`이고 폴더가 목적지나 다른 곳에 있으면 삭제하지 않는다. 폴더가 사라졌으면 C7을 따른다. 정리는 저장 직전에 이동 기록이 바뀌었는지 보고 바뀌었으면 자기 기록을 쓰지 않는다. 남는 틈의 결과는 보존이라 데이터를 잃지 않는다.

`project_relocated`는 매 회차 증명부터 다시 얻는다. 휴지통에 넣은 프로젝트는 비울 때까지 보존되고, 비운 뒤 24시간을 새로 센다. v1.1.18은 같은 부모 안의 이름 변경을 `project_moved`로 고정했다. macOS에서는 그 기록도 다시 관측한다. Linux의 `project_moved`는 고정된 채로 남는다. 부모 폴더 조회로는 폴더가 그 부모를 떠났는지 지워졌는지 구분할 수 없어서다.

**한계(Linux).** Linux에는 권한 없이 inode로 폴더를 여는 방법이 없다. 다른 부모로 옮긴 폴더는 24시간 안에 이동을 적용해야 색인이 남는다. 사용자 문서에 적는다. 상위 폴더를 통째로 옮긴 경우는 옛 부모가 없어 보류되므로 지워지지 않는다.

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
- 고정 거절 사유: `project_not_moved`, `project_copied`, `route_changed`, `install_not_selected`, `index_removed`, `cleanup_in_progress`, `explicit_learning_namespace`, `path_records_unproved`, `project_move_nested_path`, `move_record_damaged`, `project_move_pending`.

### 4.7 SessionStart 안내

조건은 다음을 모두 만족할 때다.

- route가 닫혀 있고, 사유가 `route_project_mismatch`이거나 이동 기록이 `moving`이다.
- 현재 폴더의 inode가 journal의 `project_ino`와 같다. 복사본에는 안내하지 않는다.

문구는 한 줄이다: `[memvane] 프로젝트 폴더가 옮겨졌습니다. memvane setup에 폴더 이동 적용을 요청하세요.`

`hooks/run-hook`의 `blocked` 분기는 `update-queued`일 때만 기존 `onboarding-notice` 명령을 부른다. 문구가 있으면 출력하고 0으로, 없으면 지금처럼 3으로 끝난다. Codex는 JSON 형식을, Hermes는 기존 `notice` 전달 경로를 쓴다. 추가 작업은 작은 파일 둘과 journal 한 행 읽기, `lstat` 두 번이다. 디렉터리 순회와 git 실행은 없다. 예산은 `hook_budget.remaining(0.5)`이고 넘으면 안내 없이 지금 동작을 유지한다. 다른 hook에는 비용이 없다.

## 5. 상태 조합표

A는 옛 경로, B는 새 경로, C는 세 번째 경로다. 이동이 일으킨 유료 호출은 모든 칸에서 0이어야 한다. 4.3의 단계 번호를 쓴다.

### 5.1 중단 지점

`실행`은 시제품에서 그 지점에 끊고 새 경로의 hook·worker, 되돌린 옛 경로의 hook·worker, 재실행, 한 번 더 재실행을 차례로 돌린 칸이다. 재실행 뒤에는 모든 기록의 논리 내용을 중단 없는 이동과 비교했고 모두 같았다. 한 번 더 실행하면 모두 `unchanged`였다. 남은 쓰기는 재실행이 이어서 한 쓰기의 수다.

| 칸 | 끊은 지점 | B | A로 되돌림 | 재실행(남은 쓰기) | 유료 | 확인 |
|---|---|---|---|---|---|---|
| I1 | 2 이전 | 거절 | 정상 | 처음부터 | 0 | 코드 |
| I2 | 이동 기록 뒤 | 거절 | 정상 | `moved`(13) | 0 | 실행 |
| I3 | journal 트랜잭션 안 | 거절 | 정상 | `moved`(13) | 0 | 실행 |
| I4 | journal 뒤 | 거절 | 거절 | `moved`(12) | 0 | 실행 |
| I5 | store 뒤 | 거절 | 거절 | `moved`(11) | 0 | 실행 |
| I6 | build, ledger, 설치 route 뒤 | 거절 | 거절 | `moved`(10, 9, 8) | 0 | 실행 |
| I7 | 새 포인터 뒤 | 거절 | 거절 | `moved`(7) | 0 | 실행 |
| I8 | 위키 상태 뒤 | 거절 | 거절 | `moved`(6) | 0 | 실행 |
| I9 | 비공개 학습 폴더, 위치 파일 뒤 | 거절 | 거절 | `moved`(5, 4) | 0 | 실행 |
| I10 | 옛 포인터 삭제 뒤 | 거절 | 거절 | `moved`(3) | 0 | 실행 |
| I11 | registry와 정리 기록 뒤 | 거절 | 거절 | `moved` | 0 | 코드 |
| I12 | 프로젝트 `selection.json` 뒤 | 거절 | 거절 | `moved`(2) | 0 | 실행 |
| I13 | 프로젝트 `route.json` 뒤 | 정상 | 거절 | `done` 기록(1) | 0 | 실행 |
| I14 | `done` 뒤 | 정상 | 거절 | `unchanged`, 등록과 wake를 다시 요청 | 0 | 실행(등록·wake는 코드) |
| R1 | I2, I4, I5, I7, I9, I12, I13에서 끊고 A로 되돌려 적용 | 해당 없음 | 적용 뒤 정상 | 이전 내용과 같음 | 0 | 실행 |
| T1 | I4에서 해제 또는 복구 | `project_move_pending` | 같음 | 쓴 것 없음. 이어서 끝남 | 0 | 실행 |
| T2 | I9에서 B의 해제, 확인을 두지 않음 | ledger와 journal을 해제로 바꾼 뒤 `restore_project_pointer_changed` | 해당 없음 | 이동은 끝나지만 recall이 비어 있음 | 0 | 실행. 확인이 필요한 근거 |
| T3 | I9에서 B의 해제, 확인을 둠 | `project_move_pending`, 쓴 것 없음 | 해당 없음 | 이어서 끝나고 recall 정상 | 0 | 실행 |
| X1 | 설치 기록의 신원 필드가 다르거나 손상 | `move_record_damaged` | 같음 | B의 새 온보딩 계획이 받아들여짐 | 이동 0 | 코드 |

I4의 journal 트랜잭션은 쓰기 도중 끊으면 SQLite가 되돌린다. store 트랜잭션도 같은 방식이고 도중 중단은 따로 돌리지 않았다. 재실행하지 않으면 거절 상태로 남고 SessionStart가 세션마다 안내한다. 사용자가 승인한 요청이므로 hook이나 resident가 대신 이어 가지 않는다.

### 5.2 동시 실행

| 칸 | 상황 | 결과 | 유료 |
|---|---|---|---|
| W1 | sync가 owner를 가짐 | `deferred`, 변경 없음 | 0 |
| W2 | compile이 lock을 가짐 | `deferred`, 변경 없음 | 0 |
| W3 | `mv` 순간 이미 나간 추출 또는 검수 호출 | 답을 저장하지 못하고 끝난다. 적용 뒤 원래 행이 회수돼 카드가 만들어졌다 | 적용 0. 잃은 호출 1건이 1회 다시 나갔다(실행) |
| W4 | W3의 worker가 옛 경로 A에 쓰려 함 | A에 빈 원장이나 폴더를 만들지 않고 실패한다(커밋 1, 아래 표) | 0(실행) |
| W4b | A 경로를 기억한 worker나 hook이 이동 뒤 또는 적용 뒤에 새로 시작 | compile worker, lifecycle, dedup, sync, 학습 worker, compile·posttool·SessionStart hook 모두 A를 만들지 않음 | 0(실행) |
| W5 | 적용 중 B의 hook | 거절 또는 빈 출력. 기록을 쓰지 않음 | 0 |
| W6 | 적용 중 학습 worker | A가 없고 route가 닫혀 끝난다. 학습 기록은 적용이 쓰지 않는다 | 0 |
| W7 | apply 두 개 | 하나만 진행, 다른 하나는 `deferred` | 0 |

W4는 `memvane/kernel/paths.py`의 `make_folder(root, path)` 하나로 막는다. `root` 아래를 한 단계씩 재귀 없이 만들므로 `root`가 없으면 `FileNotFoundError`이고, 단계 사이에 `mv`가 끼어도 옛 경로가 생기지 않는다. 부르는 곳은 다음과 같다. 큐 경로만 아는 곳은 `make_compile_folder`를 쓴다.

| 부르는 곳 | 프로젝트 폴더가 없을 때 |
|---|---|
| `kernel/paths.py`의 `safe_managed_dir` | `None`. 호출부 네 곳은 거절로 끝난다 |
| `settings/project_dir.py`의 `compile_dir(create=True)` | `None`. dedup 세 곳은 거절로 끝난다 |
| `wiki/pipeline/store.py`의 `_ensure_compile_dir`(`open_pipeline`, 카드 lock) | `FileNotFoundError`. 단계 사이에 `mv`가 끼면 `PipelineError('unsafe_pipeline_path')` |
| `wiki/pipeline/publish.py`의 `_write_temp`(게시, 폐기 전환) | `FileNotFoundError` |
| `wiki/compile/wiki_compile.py`의 카드 폴더 생성 | `FileNotFoundError` |
| `wiki/workspace/ledger_queue.py`의 `_store`, `wiki/intake/source_queue.py`의 `enqueue`, `wiki/intake/wiki_compile_enqueue.py`의 `_append_jsonl` | `FileNotFoundError` |
| `wiki/workspace/queue_paths.py`의 `_safe_queue_path` | `None` |
| `wiki/card/wiki_freshness.py`의 `record_pending_refresh` | `None`과 `failed` |

사용자가 직접 실행하는 `wiki_init`의 폴더 생성은 대상이 아니다. 빈 원장이 남으면 폴더를 되돌리는 `mv`가 A 안으로 들어가고, 정리는 A를 `project_replaced`로 본다.

### 5.3 경로와 신원

| 칸 | 상황 | 결과 | 유료 |
|---|---|---|---|
| P1 | A가 비어 있음 | 이동 | 0 |
| P2 | A에 온보딩하지 않은 새 폴더 | 이동. A는 건드리지 않음(실행) | 0 |
| P3 | 적용 전에 A에 새 프로젝트를 온보딩 | 온보딩이 `initial_build_already_registered`로 거절된다. 이동을 적용한 뒤에는 온보딩된다(실행) | 0 |
| P3b | 적용 전에 해제나 정리로 A의 포인터가 사라지고 다른 설치가 온보딩됨 | 이 설치는 이미 선택 상태가 아니므로 `install_not_selected` 또는 `index_removed` | 0 |
| P4 | 복사본, 다른 볼륨, 다른 inode | `project_copied`, 변경 없음(실행), 재온보딩 안내 | 0 |
| P5 | A와 B가 이름의 대소문자만 다름 | 이동 | 0 |
| P6 | A가 B를 가리키는 심볼릭 링크 | 이동. 링크는 그대로 | 0 |
| P7 | 상위 폴더를 옮겨 여러 설치가 함께 이동 | 프로젝트마다 따로 이동 | 0 |
| P8 | A→B `done` 뒤 B→C | 새 이동. `originRoot`는 A | 0 |
| P9 | A→B `done` 뒤 B→A | 새 이동. 최초 경로와 현재 경로가 같아짐(실행) | 0 |
| P9b | 목적지 B의 비공개 학습 폴더가 이미 있음 | 비었으면 지우고, 내용이 있으면 `.superseded-<설치 ID>`로 옮긴 뒤 이동 | 0 |
| P10 | A→B `moving` 중 C로 이동 | 새 계획이 이동 기록을 교체하고 C로 끝남(실행) | 0 |
| P11 | A→B `moving` 중 A로 복귀 | 새 계획이 A를 목적지로 끝냄(R1에서 실행) | 0 |
| P12 | 이동하지 않은 폴더 | `project_not_moved` | 0 |
| P13 | 활성화 전의 build를 옮김 | 프로젝트에 선택 파일이 없으므로 B에서 새로 온보딩. 옛 wake는 24시간 뒤 버려짐 | 0 |
| P14 | 활성화가 중간에 멈춘 설치 | `install_not_selected`. A로 되돌려 `recover-index-origin`을 끝낸 뒤 이동 | 0 |
| P15 | A와 B 중 하나가 다른 하나의 안에 있음 | `project_move_nested_path`, 변경 없음 | 0 |

### 5.4 정리 단계

| 칸 | 정리 기록 | 색인 | 결과 | 유료 |
|---|---|---|---|---|
| C1 | 없음, 또는 `tracking` 24시간 이내 | 있음 | 이동. 정리 기록 삭제 | 0 |
| C2 | `tracking` 24시간 경과, 삭제 전 | 있음 | 이동 | 0 |
| C3 | 보존 사유로 고정(`project_moved` 등) | 있음 | 이동. 정리 기록 삭제 | 0 |
| C4 | `staging` 또는 되돌릴 수 있는 `purging` | 옆으로 옮겨짐 | `cleanup_in_progress`. macOS는 resident가 되돌린 뒤 이동. Linux는 삭제가 끝나 C5가 될 수 있음 | 0 |
| C5 | `completed`, 또는 store가 지워진 `interrupted` | 없음 | `index_removed`. B의 새 온보딩 계획이 받아들여짐 | 이동 0. 새 온보딩은 별도 |
| C6 | 이동 `done` 뒤 B가 정말 사라짐 | 있음 | 새 관측으로 24시간 뒤 정리 | 0 |
| C7 | 이동 `moving` 중 폴더가 사라짐 | 있음 | 정리가 설치 쪽 단계만 끝낸 뒤 목적지 기준으로 24시간을 관측하고 정리. 그 전에 폴더가 다시 보이면 이동을 이어감 | 0 |
| C8 | 상위 폴더를 옮겨 옛 부모가 없음 | 있음 | 이동. 정리는 옛 부모를 열 수 없어 `project_unobservable`로 보류하므로 적용 전에도 지워지지 않음(볼륨과 OS에 무관) | 0 |

C7에서 설치 기록이 섞인 채로 있으면 정리의 증명이 영원히 맞지 않는다. store 단계까지 끝난 상태에서 폴더를 지우고 실행한 결과, 정리 증명(`prove`)은 `install_identity_changed`로 거절됐고, 폴더 없이 5와 6단계의 설치 쪽 쓰기를 끝낸 뒤에는 통과했다. 새 값을 저장된 행에서만 계산하므로 폴더를 다시 관측할 필요가 없다. 폴더 안에만 있는 위키 원장 행과 프로젝트의 두 파일은 건너뛴다. 이 처리는 inode가 `ENOENT`임을 확인한 뒤에만 시작한다. resident가 이동 단계를 실행하는 유일한 경우이고, 이미 승인된 이동이다. Linux는 `ENOENT`를 확인할 수 없으므로 옛 목적지의 부모가 있고 이름이 없는 상태가 24시간 이어진 뒤에 시작한다.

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
| L1 | 활성화된 기본 namespace | 같은 폴더, 모델, 동의, 이력. 사례 상태별 개수 그대로(실행) | 0 |
| L1b | 판정을 기다리던 사례가 이동을 건넘 | 새 경로에서 한 번 판정(실행) | 이동 0. 원래 예정된 1건 |
| L2 | `teacher-switch.json`만 있음 | 끔 설정 유지 | 0 |
| L3 | 등록 기록 없음 | 최초 경로로 등록 | 이동 0. 등록 뒤 비용은 기존 규칙 |
| L4 | 갱신 또는 teacher 활성화가 중간에 멈춤 | 최초 경로로 이어감 | 0 |
| L5 | 전역 학습이 이 프로젝트의 사례를 씀 | 현재 경로를 찾아 검증. 소비한 사례를 다시 세지 않음(실행) | 0 |
| L6 | 적용 뒤 최초 경로 A에 새 설치 | namespace와 비공개 폴더가 다름(실행). 전역 사례도 namespace로 나뉨 | 0 |
| L7 | 경로로 이름을 정한 명시적 namespace | `explicit_learning_namespace`, 변경 없음 | 0 |
| L8 | 위치 파일이나 이동 기록이 손상 | 학습 보류. 사례 상태를 바꾸지 않음 | 0 |
| L9 | 전역 sweep의 대기 목록에 옛 경로가 있음 | namespace에서 현재 경로를 구해 요청 | 0 |

L7의 판정은 폴더의 존재가 아니라 내용으로 한다. 같은 이름의 폴더는 기본 등록만 한 프로젝트에도 비공개 학습 폴더로 늘 있다. `learning-profile.json`, `learning-profile-install.json`, `project-learning-setup.json`, `default-learning-binding.json` 중 하나가 있을 때만 명시적 namespace로 본다. `learning.sqlite3`만 있으면 39다.

### 5.7 커밋 1의 칸과 시험

모든 칸의 유료 호출은 0이다. 정리 시험은 `memvane/install/tests/integration/test_moved_project_cleanup.py`에 있고 주입한 시계로 돈다.

| 칸 | 기대 결과 | 시험 |
|---|---|---|
| 다른 부모로 옮기고 24시간 경과 | 보존(`project_relocated`). 되돌리면 같은 색인이 선택됨 | `test_a_folder_under_another_parent_keeps_the_index_until_it_returns` |
| 같은 부모에서 이름 변경 | 보존, 매번 다시 관측. 지우면 24시간 뒤 정리 | `test_a_rename_in_the_same_parent_is_observed_again` |
| 휴지통에 넣었다가 비움 | 비울 때까지 보존, 비운 뒤 새 24시간 뒤 정리 | `test_an_emptied_trash_starts_a_new_day` |
| 24시간 관측 중 조회가 `EPERM`·`EACCES`·`EIO` | 보존(`project_unobservable`), 시계 초기화 | `test_a_running_observation_stops_when_the_lookup_fails_or_finds_the_folder` |
| `staging` 중 폴더가 발견됨 | 옮긴 파일을 모두 복구하고 보존 | `test_a_folder_found_while_files_are_staged_restores_all_of_them` |
| `purging` 첫 삭제 직전에 발견됨 | 삭제 0개, 다음 회차에 복구 | `test_the_last_check_before_the_first_unlink_sees_the_folder` |
| 옮긴 상태에서 재부팅해 dev가 바뀜 | 보존, 지운 뒤 정리 | `test_a_reboot_while_moved_does_not_pin_the_old_device` |
| 상위 폴더를 옮김 | 보류(`project_unobservable`) | `test_a_moved_parent_stays_unobservable` |
| 연결 worktree를 옮김 | 살아 있는 참조로 세고, 지우면 풀림 | `test_a_moved_linked_checkout_counts_as_live` |
| v1.1.18이 24시간 가까이 센 `tracking` | 삭제하지 않고 보존 | `test_an_elapsed_day_of_a_moved_folder_deletes_nothing` |
| v1.1.18이 멈춘 `staging` | 복구하고 보존 | `test_a_staged_removal_of_a_moved_folder_is_restored` |
| v1.1.18이 고정한 `project_moved` | 다시 관측. 지우면 정리 | `test_a_pinned_project_moved_record_is_observed_again` |
| v1.1.18이 끝낸 `completed` | 새 경로의 계획이 두 포인터의 교체를 담음 | `test_a_finished_removal_is_replanned_at_the_new_place` |
| Linux, 같은 부모의 이름 변경 | 보존(`project_moved` 고정) | `test_another_parent_is_not_seen_and_a_rename_beside_stays_pinned` |
| Linux, 다른 부모로 이동 | 24시간 뒤 정리됨(한계). 새 경로에서 온보딩이 끝나고 포인터가 바뀜 | `test_a_removed_index_lets_the_moved_folder_onboard_again` |
| 포인터 교체가 route만 지우고 멈춤 | 다시 받아들임 | `test_a_marker_left_by_an_interrupted_replacement_is_still_accepted` |
| 색인이 살아 있음, 복사본(다른 inode), route SHA 불일치 | 거절(`project_selection_already_exists`) | `test_a_live_index_a_copy_and_changed_pointers_are_refused` |
| 살아 있는 다른 설치의 포인터 | 거절, 그 색인 유지 | `test_pointers_of_another_live_install_are_refused` |
| W4: 없는 프로젝트에 쓰기 | 폴더를 만들지 않음(9개 writer) | `test_moved_project_writers.py`의 `test_a_missing_project_is_not_created` |
| W4: `.memvane`과 `compile` 생성 사이의 `mv` | 옛 경로가 다시 생기지 않음(9개 writer) | `test_moved_project_writers.py`의 `test_a_move_after_the_first_level_is_not_undone` |
| 있는 프로젝트의 첫 생성과 권한 | 그대로 만듦, 원장 폴더는 0700 | `test_moved_project_writers.py`의 `test_an_existing_project_still_gets_its_folders`, `test_make_folder.py` |
| 보류로 남는 칸: `project_relocated` 뒤 옛 부모 폴더가 지워짐 | 휴지통을 비워도 `project_unobservable`로 남음. v1.1.18이 24시간 뒤 지우던 경우다 | 없음(코드 추론) |
| 보류로 남는 칸: 삭제가 시작된 설치(`purged > 0`)의 폴더가 다른 위치에 있음 | 폴더를 지울 때까지 `purge_irreversible`로 남음 | 없음(코드 추론) |

`test_moved_project_writers.py`는 `memvane/wiki/compile/tests/integration/`에, `test_make_folder.py`는 `memvane/kernel/tests/unit/`에 있다.

## 6. 바꿀 파일

| 묶음 | 파일 |
|---|---|
| 새 모듈 | `memvane/install/project_move.py`(기록과 증명), `memvane/install/application/project_move.py`(계획과 적용), `memvane/store/blob/relocate.py`(8~12) |
| 설치·저널 | `app/setup_entry.py`, `install/api.py`, `install/application/onboarding_restore.py`, `install/project_cleanup.py`, `install/project_cleanup_evidence.py`, `journal/install_journal.py`, `journal/journal_reader.py`, `journal/initial_build.py` |
| 위키·registry | `wiki/intake/wiki_discovery.py`, `wiki/intake/wiki_backfill.py`, `wiki/pipeline`, `wiki/workspace/scan_state.py`, `registry/memvane_registry.py` |
| hook | `hooks/run-hook`, `host/onboarding_notice.py`, `hermes_adapter/core_bridge.py` |
| 학습 | 새 모듈 `memvane/settings/project_location.py`(`identity`, `location`, 이동 중 판정), `settings/config.py`, `learning/` 아래 30개 파일(시제품 diff 기준) |
| 전환 거절 | `install/locks.py` 한 곳 |
| 옛 경로 재생성 방지(커밋 1) | `kernel/paths.py`, `settings/project_dir.py`, `wiki/pipeline/{store,publish,discard_exchange}.py`, `wiki/workspace/{ledger_queue,queue_paths}.py`, `wiki/intake/{source_queue,wiki_compile_enqueue}.py`, `wiki/card/wiki_freshness.py`, `wiki/compile/wiki_compile.py` |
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

이번 순서와 학습 설계로 더해진 기호다.

| 기호 | 제품 호출부 | 테스트 호출부 |
|---|---|---|
| `_case_active` | `automatic_staging`(4), `candidate_apply.validate_candidate`, `default_teacher`(3), `general_teacher`(2), `global_selector_read`(2), `manual_selection._check_case`. 별칭 호출은 `rg`로 보완: `shared_cases`, `shared_queue`, `shared_train` | `test_edit_git_119.py` |
| `project_scope._envelope` | `global_selector_read._verified_namespace`, `global_selector_sweep._targets`, `project_scope`(3), `project_worker._held_damaged` | 7개 파일 |
| `seam._private_state` | `context_learning_auto`, `wiki_card_budget`, `selection_read`, `seam`(4), `shared_cases`(2), `shared_queue`, `prompt_retirement`, `edit_git_migration`, `global_selector_locks`(`rg` 기준). 코드는 바꾸지 않는다 | 조회하지 않음 |
| `learning_namespace` | `default_enrollment`(2), `project_learning_setup._project_locked`, `config.local_learning_roots`, `types`(2) | 직접 호출 없음 |
| `learning_intent` | `default_enrollment._intent`, `types`(2) | 직접 호출 없음 |
| `install_lock` | `onboarding_workflow`(2), `onboarding_activation`(2), `onboarding_restore`, `project_cleanup`(2), `state_cleanup`. 별칭 두 곳은 `rg`로 보완 | 2개 파일, `tests/support/install_builder.py` |
| `_ensure_compile_dir` | `publish._card_locks`, `store.open_pipeline` | 직접 호출 없음 |
| `ledger_queue._store` | `ledger_queue`(5), `backfill_work`(7)(`rg` 기준) | 조회하지 않음 |
| `safe_queue_path` | `selected_execution`, `wiki_compile_worker`(2), `external_edits.drain`, `wiki_compile_enqueue`(2), `wiki_verify_worker` | 9개 파일 |
| `reconcile_discards`, `write_discard_receipt` | `wiki_compile_worker` | `tagged_backfill_return.py`, `test_wiki_backfill.py` |

이 조회는 100행 상한에 걸려 `selection_enabled`의 호출부가 잘렸다. 제품 호출부는 `rg`로 `global_selector_apply`, `global_selector_read`, `live_select`, `learning_profile`을 확인했다.

커밋 1이 바꾼 기호다. 그래프는 편집 전 색인이고 별칭 호출은 `rg`로 보완했다.

| 기호 | 제품 호출부 | 테스트 호출부 |
|---|---|---|
| `project_absence`(반환 사유 추가) | `_candidate`(2), `_final_proof`, `reference_targets` | `test_moved_project_cleanup.py` |
| `retired_project_route`(인자 추가) | `foreign_pointers` | 직접 호출 없음 |
| `_retired_predecessor`(변경 없음) | `retired_project_route`, `_candidate`와 `_reference_check`의 `partial` | 직접 호출 없음 |
| `foreign_pointers` | `retire_foreign_pointers`, `plan_fresh_wiki_origin` | `test_fresh_wiki_origin.py`(2), `test_moved_project_cleanup.py` |
| `safe_managed_dir` | `wiki_compile.main`, `wiki_dedup_resolve.main`, `wiki_dedup_review.review_context`, `wiki_dedup_scan.run` | `test_make_folder.py`, `test_moved_project_writers.py` |
| `compile_dir(create=True)` | `wiki_dedup_scan.run`, `wiki_dedup_resolve.main`, `wiki_dedup_review.review_context` | `test_moved_project_writers.py` |
| `_write_temp`(인자 추가) | `publish_card`, `discard_card_exchange` | 이름으로 바꿔치는 시험 3개 파일(인자를 읽지 않음) |
| `record_pending_refresh` | `enqueue_payload` | 약 12개 파일 |
| `_append_jsonl`, `source_queue.enqueue` | `enqueue_payload`, `_append_unqueued` | `test_source_enqueue.py`, `tests/support/queue_files.py`, `tests/support/wiki_handoff.py` |

정리 기록 `project-cleanup/<installId>.json`의 writer는 `project_cleanup._candidate`와 거래 단계의 `save`뿐이고, reader는 같은 모듈의 `_load`·`_retired_predecessor`, `project_cleanup_status`(ui·setup이 읽는다)다. v1.1.18의 writer도 같은 함수다. 새 사유 `project_relocated`가 적힌 기록은 v1.1.18이 읽지 못해 거절한다. 하위 호환은 두지 않는다.

영속 기록의 writer와 reader는 3절 표에 있다.

## 8. 시험 계획

- **기록 누락 방지.** 온보딩, compile, backfill 처리 영수증, dedup, lifecycle, 학습 등록과 판정, 전역 학습을 마친 합성 프로젝트를 옮기고 적용한 뒤 설치 상태 폴더, 학습 상태 폴더, 프로젝트 `.memvane` 전체에서 옛 경로와 해시를 찾는다. 남은 위치가 3절의 K·D 목록과 정확히 같아야 한다. 새 기록이 생기면 이 시험이 실패한다.
- **중단.** 4.3의 쓰기마다 끊는 주입점을 두고 I1~I14, R1, T1~T3, X1을 돈다. 재실행 뒤 기록의 논리 내용이 중단 없는 실행과 같고 유료 호출은 0이다.
- **신원.** P1~P15. 거절 칸은 상태 폴더 전체의 해시가 전후로 같다.
- **정리.** C1~C8은 주입한 시계로 돈다. inode 관측은 macOS에서 실제 `mv`로, Linux에서는 보호되지 않음을 고정한다.
- **유료 호출.** 가짜 CLI의 실행 횟수로 센다. 끝나지 않은 compile 행, refresh 기록, dedup snapshot이 있는 상태에서 적용한 뒤 모든 pass를 돌린다.
- **학습.** L1~L9. L1은 namespace 전체의 바이트가 적용 전후로 같다. 이동 뒤 학습 worker 한 바퀴와 전역 회차, 전역 sweep을 돌려 사례의 상태별 개수, 비공개 `samples`·`tombstones` 개수, 전역 소비 수, teacher 호출 수를 단정한다. `historical`이 늘면 실패한다.
- **실행 중 이동.** 가짜 추출·검수 호출 안에서 폴더를 옮기고 옛 경로가 다시 생기지 않는지, 적용 뒤 카드가 만들어지는지 확인한다.
- **업그레이드.** v1.1.18 태그의 writer가 만든 상태를 입력으로 V1~V3을 돈다.
- **hook.** 이동, 복사, 진행 중, 정상 네 경우에 Claude·Codex·Hermes의 출력과 종료 코드를 확인한다.
- 모든 시험은 Python 3.13과 시스템 Python 3.9에서 돈다.

## 9. 커밋과 크기

| 커밋 | 내용 | 제품 코드 | 시험 |
|---|---|---|---|
| 1 | 정리의 inode 관측(`install/project_cleanup.py`, `install/project_cleanup_evidence.py`), 색인이 지워진 설치의 재온보딩(`install/application/onboarding_restore.py`의 projectRoot 비교, `retired_project_route`), 옛 경로 재생성 방지(5.2의 파일) | +105/-55줄 | 새 시험 486줄 |
| 2 | 이동 기록, 증명, 읽기 전용 계획, 전환 거절 | 약 330줄 | 약 350줄 |
| 3 | store·journal·설치 기록의 적용과 재실행 | 약 420줄 | 약 500줄 |
| 4 | 위키·registry·wake, C7 | 약 330줄 | 약 400줄 |
| 5 | 학습: `identity`·`location`, 비공개 폴더, 전역 Selector | 약 280줄, 31개 파일 | 약 500줄 |
| 6 | setup 동작 공개, SessionStart 안내, 문서 | 약 150줄 | 약 200줄 |

제품 약 1,680줄, 시험 약 2,300줄로 L의 위쪽이다. 시제품은 이동 엔진 약 190줄, 학습 diff 약 100줄과 새 모듈 65줄이다. 제품 줄 수는 증명·lock·보고를 더해 어림했다.

**제안.** 커밋 1을 1.1.19에 먼저 넣는다. 커밋 2~6은 한 묶음이다. 1.1.19의 다른 작업과 함께 리뷰를 마칠 수 있으면 같은 버전에, 아니면 1.1.20에 넣는다. 커밋 5를 빼고 내면 이동한 프로젝트의 유료 판정이 `historical`이 되므로 나누지 않는다.

**커밋 1만 먼저 냈을 때.** macOS에서 프로젝트가 설치 상태 폴더와 같은 볼륨에 있고 그 볼륨 안에서 옮겨지면, 이동 때문에 생기는 색인 삭제를 막는다. 정리가 지우는 것은 설치의 `store.sqlite`, `journal.sqlite`, 이벤트 로그뿐이다. 카드와 위키 원장은 프로젝트 폴더에, 학습 원본은 학습 상태 폴더에 남아 있어 이동만으로 지워지지 않는다. journal이 남아야 나중에 이동을 적용할 수 있으므로 학습과 설치를 잇는 길도 지켜진다. 다음은 막지 못한다.

- 이동한 폴더에서 recall·색인·학습이 멈춘 상태. 이동을 적용하거나 폴더를 되돌릴 때까지 이어진다.
- Linux에서 다른 부모로 옮긴 뒤 24시간이 지난 색인.
- 다른 볼륨으로 옮긴 폴더의 색인. 새 볼륨에서는 inode가 달라지고 옛 inode는 사라진다.
- 이미 색인이 지워진 설치의 학습 연결. 원본 파일은 남지만 새 설치가 이어받지 못한다.
- 사용자가 새 경로에서 옛 선택 파일을 직접 지우고 다시 온보딩하는 경우. 새 설치가 되고, 증명된 카드가 없는 원문은 유료로 다시 추출될 수 있다.

## 커밋 2~6 전에 풀 것

독립 리뷰가 전체 설계에 남긴 지적이다. 아래를 해결하기 전에는 커밋 2~6을 구현하지 않는다.

| 지적 | 풀 내용 |
|---|---|
| P1-1 | 목적지의 비공개 학습 폴더는 옮길 원본이 있을 때만 `.superseded-<설치 ID>`로 옮긴다. 원본이 없는 재실행이 이미 옮긴 폴더를 밀어내면 안 된다. `fromRoots`가 여럿일 때의 처리 순서도 정한다 |
| P1-2 | X1의 출구가 정리 영수증과 첫 색인 포인터 때문에 막힌다. 영수증과 포인터가 있어도 끝나는 출구를 정한다 |
| P2-1 | 첫 색인 포인터가 지워지고 옛 경로를 다른 프로젝트가 차지한 경우의 결과를 정한다 |
| P2-2 | `default_enrollment._earlier_install_selected`의 `collections` 비교가 이동한 경로에서도 맞아야 한다 |
| P2-3 | 중단된 이동 하나가 전역 Selector의 회차 전체를 멈추지 않게 한다 |
| P2-4 | `rotation_membership`이 `identity`를 거치지 않으면 이동한 프로젝트의 사례를 지운다 |
| P3 | `_renewal_status`와 `prequential._scope`의 경로 비교를 4.4의 목록에 넣는다 |
| 빠진 칸 1 | 되돌리기 도중에 다시 중단된 경우 |
| 빠진 칸 2 | 이동이 `done`이 된 뒤 해제하고 B에서 다시 온보딩하는 경우 |
| 빠진 칸 3 | `moving` 상태에서 전역 Selector 회차가 도는 경우 |
| 빠진 칸 4 | 손상·삭제 칸: `move_record_damaged`에서 나가는 길(P1-2), 첫 색인 포인터가 지워지고 A가 새 프로젝트에 점유된 경우(P2-1). X1은 코드로만 확인한 상태다 |
| 끝나지 않는 보류 | 5.7의 보류로 남는 칸 2개를 끝낼 방법을 정한다: `project_relocated` 뒤 옛 부모 폴더가 지워진 설치, 삭제가 시작된 뒤 폴더가 다른 위치에서 발견된 설치 |

## 10. 결정

### 10.1 사용자 결정이 필요한 것

| # | 결정 | 추천 |
|---|---|---|
| U1 | 새 영속 파일 두 개를 두고 이동이 끝난 뒤에도 보존: 설치의 `project-move.json`, 학습 namespace의 `project-location.json` | 승인. 앞의 것은 커밋 지점과 최초 경로를, 뒤의 것은 namespace에서 현재 폴더를 찾는 길을 맡는다. 새 설정 키는 없다 |
| U2 | 서명된 학습 기록에는 옛 경로를 계속 남기고, 비공개 학습 폴더의 이름만 바꿈 | 승인. 옮기면 승인 서명과 사례 키를 다시 만들어야 한다. 상태 화면은 현재 경로를 보여 준다 |
| U4 | 경로로 이름을 정한 명시적 학습 namespace가 있으면 이동을 거절 | 거절. 폴더의 존재가 아니라 프로필·결속의 존재로 판정한다 |
| U5 | inode가 남아 있는 프로젝트(휴지통 포함)의 색인을 정리하지 않음 | 승인. 비운 뒤 24시간을 새로 센다 |
| U11 | 목적지 경로에 이전 프로젝트의 비공개 학습 자료가 남아 있으면 `<해시>.superseded-<설치 ID>`로 옮겨 보관 | 승인. 섞으면 다른 프로젝트의 사례가 들어가고, 지우면 되돌릴 수 없다. 자동으로 지우지 않는다 |
| U12 | 9절의 분할: 커밋 1을 1.1.19에 먼저, 커밋 2~6은 한 묶음 | 승인 |

### 10.2 구현에서 정한 것

- store의 불변 trigger는 이동 트랜잭션 안에서만 떼고 같은 SQL로 다시 만든다. 커밋 전에 같은 트랜잭션에서 schema manifest와 무결성을 대조한다.
- 연결 worktree의 git 포인터는 고치지 않는다. 계획이 끊긴 worktree와 `git worktree repair`를 안내한다.
- SessionStart 안내가 있을 때 종료 코드는 0이고 4.7의 문구를 출력한다.
- 동작 이름은 `plan-project-move`, `apply-project-move`다.
- `mv` 순간 이미 나간 유료 호출의 답을 잃으면 기존 재시도 규칙을 따른다.

## 11. 리뷰가 확인할 점

- 3.7의 소유 증명에 빈틈이 있는가. 첫 색인 포인터가 없는데 선택된 설치가 정상 writer로 만들어지는 경로가 있는가.
- 최초 경로를 파일로 여는 곳이 4.4의 목록 밖에 남아 있는가. 명시적·합성 namespace 전용 경로는 L7이 거절하므로 제외했다.
- `install_lock`의 거절이 막으면 안 되는 전환을 막는가.
- 2.2의 실행하지 않은 칸 중 구현 전에 더 확인할 것이 있는가.
