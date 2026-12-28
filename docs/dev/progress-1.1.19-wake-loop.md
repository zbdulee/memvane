# 1.1.19 wake 대기와 중복 순회 반복 설계

기준 코드는 `e1162cd4`다. 범위는 둘이다.

- **A.** wake worker가 프로세스마다 호스트 번들 목록 명령을 다시 실행하고, 실패하면 최대 120초를 다시 기다린다.
- **B.** 카드 중복 순회가 남으면 수명 주기 전체 조사를 새로 요청한다. 둘이 같은 회차에 끝나지 않는 카드 수에서는 멈추지 않는다.

A의 대기가 B의 반복 속도를 늦추고 있다. 같은 릴리스에 함께 넣고, 커밋은 B를 먼저 둔다.

## 기준 코드의 동작

| 항목 | 사실 |
|---|---|
| 목록 명령 | `host_bundle._host_listing`이 `codex plugin list --json`과 `claude plugin list --json`을 각각 120초 한도로 실행한다. Codex가 실패하면 Claude는 실행하지 않는다. |
| 결과 보관 | 성공은 1시간, 실패는 60초·300초·3,600초다. 모두 프로세스 메모리(`_BACKGROUND_INVENTORY`)에만 있다. worker·timer·monitor·resident·UI가 각자 다시 센다. |
| 대기 위치 | `drain`은 첫 행을 고르기 전에 `_uninstalled()`를 부른다. worker는 `runtime-worker.lock`을 쥔 채 기다리므로 모든 프로젝트의 wake가 함께 멈춘다. |
| 실패 기록 | 목록을 읽는 시점의 worker에는 설치 로그가 묶여 있지 않아 이벤트가 남지 않는다. |
| 전체 조사 | 수명 주기는 회차마다 카드 300장(`maxCardsPerScan`)을 처리한다. 요청 하나는 전 카드를 돈 회차에 ACK된다. |
| 어휘 중복 순회 | `local_duplicate_pairs`는 회차마다 50장을 본다. 끝까지 가면 `dedup_cursor`를 빈 값으로 되돌리고 다음 회차에 처음부터 다시 돈다. 완료 기록이 없다. |
| 반복 | `_review_existing_cards`는 지연이 있으면 `request_lifecycle`을 부른다. 순회가 한 장이라도 남은 회차가 새 조사를 만들고, 조사 회차가 다시 순회를 돌린다. |
| 유실 창 | 커서를 커밋한 뒤 쌍을 원장에 넣는다. 그 사이에 멈추면 쌍을 잃는다. 지금은 반복 순회가 다시 찾는다. |

요청의 조사와 순회가 같은 회차에 끝나야 멈춘다. 위 규칙을 옮긴 모형에서 1,200장·커서 0은 24회차에 멈추고, 1,200장·커서 50과 9,567장·커서 50 또는 4,385는 2,000회차 안에 멈추지 않는다.

## 측정

개발용 macOS 호스트 1대, 합성 자료, 구성마다 1회다. 시제품은 저장소 밖에 있다.

| 확인 | 결과 |
|---|---|
| 응답하지 않는 가짜 `codex`, 프로세스 10개를 차례로 실행 | 현재 코드 10회 실행, 공유 파일 시제품 1회 실행(Python 3.13·3.9 동일) |
| 같은 조건으로 1분마다 프로세스 1개, 2시간 | 첫 실행 뒤 3회 |
| 프로세스 8개 동시 시작 | 1회(파일만 쓴 시제품은 4개 중 2~4회) |
| 설정 파일 변경, 파일 손상, 시계 하루 후퇴 | 각각 1회만 다시 실행하고 다음 프로세스는 공유 |
| 실제 `overlay_paths`로 카드 1장 조회, 1,200장 | 중앙값 2.8 ms, 95% 3.7 ms |
| 같은 조회, 9,567장 | 중앙값 11.2 ms, 95% 14.2 ms, 최대 151 ms |
| 새 순회 회차 수, 쌍 없음 | 1,200장 24, 1,251장 26, 9,567장 192. 끝난 뒤 카드 1장 변경은 1 |
| 새 순회 회차 수, 쌍 있음 | 1,200장·10쌍 25, 1,200장·1,320쌍 135, 9,567장·200쌍 196 |
| 대기 쌍 1개, 요청 없음, compile이 비슷한 새 카드 1장을 쓴 뒤 검토만 도는 회차(실제 코드, 가짜 판정) | 순회 함수를 넘기면 카드 4장 확인·판정 2회, 검수 뒤 순회까지 합계 3회. 넘기지 않으면 0장·1회, 합계 2회(Python 3.13·3.9 동일) |
| 위 순회에 회차당 판정 8건을 더한 전체 회차 수(모든 판정이 「별개」) | 1,200장·10쌍 25, 1,200장·1,320쌍 166, 9,567장·200쌍 196. 판정 수는 쌍 수와 같음 |

카드당 조회의 95%가 14.2 ms 이하이므로 50장은 약 0.7초이고 순회 예산 6초 안에 든다. 50장이 모두 최댓값(151 ms)이면 약 7.6초로 예산을 넘고, 그 회차는 중간에 멈춘 뒤 이어진다. 실제 Codex가 멈추는 원인과 실제 카드의 조회 시간은 확인하지 않았다.

## 설계 A: 목록 결과 공유

### 파일

- 위치는 wake 큐 옆 `<state base>/wake/runtime-host-inventory.json`이다. 소유자는 runtime 도메인의 `host_inventory.py`다. `host_bundle.py`는 목록과 번들을 검증한다.
- 디렉터리 0700, 파일 0600이다. `private_json.read_private_json`으로 읽고 `atomic_rename.atomic_json`으로 바꾼다.
- 지워도 되는 파생물이다. 없거나 깨지면 목록을 한 번 다시 읽는다.
- 쓰는 조건은 `MEMVANE_TEST_RUNTIME_ROOT`가 있거나, `QMD_SETUP_GUARD_FIXTURE`가 `1`이 아니면서 이 번들이 실제 계정의 호스트 설치 경로(`installed_plugin_root(account=실제 계정 홈)`)에 있을 때다. 그 밖의 개발 사본은 지금처럼 메모리만 쓴다.

```json
{"<key>": {"at": 0.0, "until": 0.0, "failures": 0, "failure": null, "ms": 0,
           "reported": false, "root": "<bundle>", "certain": true}}
```

- `key`는 `_inventory_stamp()`의 경로와 identity(장치 번호 제외), 실행 파일 `codex`·`claude`의 실제 경로와 identity를 합친 digest다. 설정 홈이나 PATH가 다른 프로세스는 다른 항목을 쓴다.
- `_inventory_stamp()`는 설정 파일의 원래 경로와 symlink를 푼 경로, 대상의 identity를 함께 쓴다. 실행 파일은 목록 명령과 같은 안전한 PATH에서 고른다.
- 최신 8개만 둔다. 설정이 바뀌면 key가 바뀌므로 실패 횟수가 0에서 시작한다. 별도 무효화 코드는 없다.
- 유효 조건은 `0 < until - now <= 3,900`이다. 남은 유효 시간이 3,900초를 넘을 때만 만료 전에 다시 읽는다. 방금 쓴 항목이 견디는 시계 후퇴는 1시간짜리(성공, 세 번째 이후 실패) 300초, 300초짜리(시작 기록, 두 번째 실패) 3,600초, 60초짜리(첫 실패) 3,840초이고, 지난 시간만큼 늘어난다. 시계가 뒤로 가도 한 항목은 그때부터 최대 3,900초 유지된다.
- 읽은 `root`는 `_under_host_root`를 통과하고(Codex·Claude의 `plugins/cache`, Hermes의 `plugins`) 루트·entry 디렉터리와 실행 파일이 소유자·권한 검사를 통과하고 manifest의 이름과 1.x 버전이 맞을 때만 쓴다. Claude·Codex는 버전 디렉터리 이름과 `plugin.json` 버전이 같아야 한다. Hermes의 고정 경로 `plugins/memvane`은 디렉터리 이름으로 버전을 확인하지 않는다. 아니면 다시 읽는다.

### 순서

1. 메모리에 유효한 성공 답이 있고 key가 같으면 그대로 쓴다.
2. `WakeQueue.connect()`에서 `BEGIN IMMEDIATE`를 잡고 파일을 읽는다. 유효한 항목이 있으면 그것을 쓴다.
3. 없으면 같은 트랜잭션 안에서 `failure: "listing"`, `failures + 1`, `until = now + 300`을 먼저 쓴다. 트랜잭션을 닫은 뒤 목록 명령을 실행한다.
4. 끝나면 결과로 항목을 바꾼다. 성공은 `until = now + 3,600`, `failures = 0`이다. 실패는 60·300·3,600초다.

- 동시에 도는 목록은 key마다 하나다. 새 잠금 파일은 없다. 큐 DB의 기존 쓰기 잠금을 파일을 읽고 쓰는 동안만 잡는다. 목록 명령은 잠금 밖에서 돈다.
- 시작 기록을 쓰는 단계에서 SQLite의 BUSY·LOCKED만 목록을 실행하지 않고 「모름」으로 답한다. 잠금 대기는 0.2초다. 확장 오류 코드의 하위 8비트를 보고, 코드가 없는 Python 3.9에서는 잠금 메시지를 대조한다. 다른 오류는 프로세스 안에서 한 번 조회하고 결과와 재시도 간격을 메모리에 둔다.
- 먼저 쓴 시작 기록이 강제 종료도 막는다. 목록 도중 죽은 프로세스의 항목은 300초 뒤 만료되고 다음 실패는 이어서 센다.
- 공유 저장에 성공하면 메모리는 성공 답만 보관한다. 「모름」은 부를 때마다 파일을 다시 읽는다. 다른 프로세스의 답을 바로 쓰기 위해서다.
- 120초 한도는 그대로다.

### 답이 없는 동안

답은 `None`(모름)이다. 지금의 실패와 같은 길로 간다. `preferred`는 참이고, `uninstalled`는 거짓이며, `entry_argv`는 자기 번들이 온전하면 자기 번들을 쓴다. worker는 기다리지 않고 작업을 처리한다.

응답하지 않는 호스트는 0초, 그 실패 뒤 60초, 300초, 그 뒤 1시간마다 120초를 쓴다. 안정 상태에서 약 3.2%(120/3,720)다. 설정 파일이나 실행 파일이 바뀌면 다시 0부터 센다.

### 제거와 업데이트를 알아채는 길

- 설치·제거·업데이트는 `config.toml`, `settings.json`, `installed_plugins.json`, Codex cache 디렉터리, Hermes `config.yaml`·`plugin.json` 중 하나를 바꾸므로 key가 바뀐다. 다음 호출이 바로 다시 읽는다. 설정 파일이 symlink이면 대상의 변경으로 안다. 설치 기록이 그대로인 경우는 「남은 한계」에서 다룬다.
- 실행 중인 번들의 삭제·교체는 `BundleIdentity.intact()`가 파일로 직접 본다. 공유 답과 무관하다.
- hook은 목록 명령 없이 `fast_installed`를 쓰며 공유 파일을 읽지 않는다.
- `absentSince`는 공유하지 않는다. 각 프로세스가 자기가 처음 본 때부터 300초를 센다. 60초만 도는 worker가 공유 기록만으로 「제거됨」에 이르지 않는다.
- 잠금 경합 중에는 같은 key와 공유 여부에서만 최초 부재 시각을 보관한다. 그 호출은 유효한 답이 없어 `background_absent_seconds`가 `None`을 반환하고 `BundleIdentity.uninstalled`는 거짓이다. 다음 확실한 부재에서만 보관한 시각을 쓴다. key 변경·설치 확인·불확실한 목록 결과는 시각을 지운다. Codex가 활성 번들을 보고했지만 경로나 버전을 확인하지 못하면 부재로 세지 않는다.
- `retire_old_helpers`는 부재 시각을 쓰지 않는다. 선택한 경로가 없으면 신호를 보내지 않는다. 현재 번들이 온전하고 선택 버전과 일치할 때만 더 낮은 버전의 timer·monitor에 한해 프로세스와 잠금 소유를 다시 확인한다.

### 사용처와 낡은 답

key가 같다는 것은 설치 기록 파일이 그대로라는 뜻이다. 아래는 그래도 답이 틀렸을 때의 결과다.

| 사용처 | 낡은 답이 만드는 판단 | 결과와 회복 |
|---|---|---|
| `runtime_work.drain`, `_drain_and_rewake` | 옛 번들을 「최신」으로 봄 | 온전한 번들로 작업을 마친다. 행은 유지된다. key 변경 때 `bundle_changed` |
| 같은 곳의 `uninstalled` | 재설치를 못 봄 | 재설치가 key를 바꾸므로 생기지 않는다. 파일 변경 없는 제거는 최대 1시간 늦게 안다 |
| `entry_argv(background=True)`(worker·timer·handoff·후속 resident) | 없는 번들을 고름 | `root` 검증과 `intact()`가 막고 목록을 다시 읽는다 |
| `runtime_wake_timer.timer` | 자기 번들이 바뀐 뒤 「모름」 | timer가 15초마다 다시 묻고 잠금을 유지한다. 큐는 남는다 |
| `runtime_monitor.run` | 옛 번들로 계속 돎 | 표본 기록만 한다. 다음 key 변경 때 끝난다 |
| `resident_service._tick_loop`, `wait_for_successor` | 교체·종료가 늦음 | 최대 1시간. 자기 번들이 바뀌면 `intact()`로 바로 안다 |
| `ui.lifecycle.probe_installed_bundle` | 최신 버전 표시가 늦음 | 표시만 다르다 |
| `retire_old_helpers(background=True)` | 새 버전을 모르고 종료 신호를 보냄 | 후보는 자기보다 낮은 버전의 timer·monitor뿐이다. 「모름」이면 보내지 않는다 |
| `fast_installed`(hook의 `entry_argv`, `session_notice`, `preferred()`) | 해당 없음 | 공유 파일을 읽지 않는다 |

### 실패 이벤트

- 실패가 확정된 항목은 `failure`에 `host_listing_timeout` 또는 `host_listing_failed`를, `ms`에 걸린 시간을 둔다.
- 다음 비종료 프로젝트 wake(`terminal=False`)에서 설치 로그 경로(`state_root`)가 있을 때 `app/runtime_dispatch._event`가 `runtime.api.background_bundle().take_listing_failure()`를 부른다. 이 함수는 key와 무관하게 알리지 않은 실패 하나를 골라 같은 큐 트랜잭션에서 `reported`를 먼저 참으로 쓰고 항목을 돌려준다.
- 디스패처는 그 wake의 프로젝트 설치 로그에 `runtime.bundle`, `outcome=unavailable`, 위 이유, `ms`, `failures`를 한 줄 남긴다. 이벤트 종류는 이미 있는 것이다.
- 실패 하나에 최대 한 줄이다. 표시와 기록 사이에 멈추면 그 줄은 없고 파일에 실패가 남는다. 목록 도중 강제 종료된 실행은 이벤트가 없고 `failures`에만 센다.

## 설계 B: 순회만 잇기

### 상태

새 파일은 없다. 지워도 되는 카드 FTS 캐시 `.memvane/compile/wiki-retrieval/cards.sqlite`를 쓴다.

- `dedup_cursor`는 「시작한 순회가 남았다」는 표시다. 비어 있지 않으면 남았다. v1.1.18이 남긴 경로 값도 같은 뜻으로 읽는다. 위치로는 쓰지 않는다.
- 표 `swept(path, other, sha, PRIMARY KEY(path, other))`를 더한다. `other=''` 행은 그 내용(`sha`)의 카드 확인이 끝났다는 뜻이다. `other`가 있는 행은 그 카드에서 이미 원장에 넣은 상대다.
- 표는 `CREATE TABLE IF NOT EXISTS`로 만들고 `OVERLAY_SCHEMA`는 1로 둔다. identity가 바뀌거나 버전 0이면 `cards`와 함께 비운다. 카드가 없어지면 그 행을 지운다.
- 확인할 카드는 `sha`가 있고 같은 `sha`의 끝난 행이 없는 카드다. 경로 순으로 51장을 읽어 50장을 본다.

### 한 회차

1. 순회에 들어갈 때 표시부터 별도 트랜잭션으로 커밋한다. 완료한 조사의 요청은 검토가 돌아온 뒤 ACK하므로 첫 표시 전 중단에도 다시 잡을 수 있다. 갱신이 identity를 바꿔도 표시는 유지한다. FTS 갱신이 끝나지 않았으면 그 상태로 끝낸다.
2. 카드마다 지금과 같은 조회·유사도 0.65·`accept`를 쓴다. 그 카드에서 이미 넣은 상대는 제외하고 첫 상대 하나를 고른다.
3. 상대가 있으면 **원장에 먼저 넣고**(overlay 트랜잭션 안에서 부르는 callback) `swept`에 상대를 적는다. 그 카드는 다음 회차에 다시 본다. 상대가 없으면 끝난 행을 적는다.
4. 쌍 10개 또는 시간 한도에서 멈춘다. 첫 카드는 남은 시간과 무관하게 최소 1초를 받고, 그 안에 조회가 끝나지 않아도 로그를 남기고 끝난 것으로 적는다. 순회가 시작된 회차는 항상 한 장 이상 나아간다.
5. 51번째 카드가 있거나, 쌍을 넣었거나, 중간에 멈췄으면 표시를 켜 둔다. 아니면 지운다. `swept`와 표시 해제는 한 트랜잭션이다.

`wiki_dedup_review.run`의 「남은 시간 7초 이하면 순회를 건너뜀」은 없앤다. 건너뛴 회차는 표시를 남기지 못하기 때문이다. 순회는 늘 자기 6초를 쓴다.

### wake

- `_review_existing_cards`는 `dedupScanPending`일 때만 `request_lifecycle`을 부른다. 벡터 순회는 수명 주기 자식 안에서 돌기 때문이다.
- 그 밖의 지연(어휘 순회 남음, 판정 대기, 재시도)은 `runtime.api.request('laya-compile', root, start=False, delay=min(delay, 10,800))`만 부른다. wake 종류는 그대로다.
- `_run_service_lifecycle`은 요청이 없고 상태가 `none`일 때 `_has_pending_dedup` 또는 순회 표시가 있으면 검토만 돌린다. 이 회차는 표시가 켜져 있을 때만 `local_duplicate_pairs`를 넘긴다. 꺼져 있으면 `local_pairs=None`으로 대기 쌍의 판정만 한다. 표시는 기존 파일만 여는 `mode=rw`와 `PRAGMA query_only=ON`으로 읽는다. SQLite는 중단된 쓰기의 journal을 먼저 복구할 수 있다. 파일이 없거나 안전하지 않거나 읽지 못하면 거짓이다.
- sync 게시가 다른 위키 작업을 찾지 못하면 `wiki/dedup` 공개 API가 같은 표시를 확인한다. sync(8)와 compile(9)이 하위 dedup(6)의 캐시 상태 접근을 공유한다. 평소 디렉터리와 고정된 파일 4개를 검사하고 기존 DB를 한 번 열어 state 기본 키 한 건을 조회한다. lock 대기는 없고 카드·FTS 순회는 없다. 중단 직후 SQLite 복구 비용은 journal 크기에 달렸다. 원장을 읽을 수 있고 표시가 있을 때만 검토 설정·선택 경로와 위키 디렉터리를 확인한다. 검토가 꺼져 있거나 선택 경로가 없으면 표시만으로 깨우지 않는다. 읽기 전용 캐시(파일 0400 또는 디렉터리 0500)는 표시가 보이면 외부 sync마다 compile 한 번을 깨울 수 있다. 쓰기 실패만으로 다음 sync를 예약하지 않는다. 이 확인 자체는 sync를 예약하지 않는다.
- 벡터 조사가 남으면 판정까지 마친 뒤 다음 요청을 먼저 기록하고 이전 요청을 ACK한다. 처리 중인 revision은 600초를 넘어도 ACK 대상이므로 일반 요청과 지연 요청 모두 그보다 높은 revision을 쓴다. 새 revision이 이미 있으면 그대로 둔다. ACK부터 하면 다음 기록 전 중단 때 마지막 요청을 잃는다.

- `pair_missing`으로 쌍을 닫기 전에 양쪽의 `swept` 완료·해당 상대 기록을 무효화한다. 다른 상대의 기록은 유지한다. 캐시 변경을 먼저 커밋하므로 중단되어도 원장에 쌍이 남는다. 닫는 동작 자체는 순회를 시작하지 않는다.
- 자동 검토의 부재 쌍은 원장에서 닫힌 뒤에만 sync를 요청한다. 일반 sync의 compile 제안은 예약된 지연을 당길 수 있다. 닫기 전에 잠금이나 원장 오류로 멈추면 이 쌍은 sync를 보내지 않는다. 실제 병합과 폐기 복구는 변경을 게시한 뒤 sync를 보낸다. 닫은 직후 sync 전 중단이나 제안 실패 때는 다음 자연 sync까지 색인 반영이 늦어진다.
- 어휘 순회와 부재 쌍 무효화가 같은 회차에 실패해도 영구 캐시 오류는 한 번만 기록한다. 안전 검사나 스키마 검사에 걸린 캐시는 조회에 쓸 수 없지만 기존 행이 물리적으로 사라지지는 않는다. 안전하지 않은 파일을 수정하거나 삭제하지 않는다. 권한·링크·스키마만 복구하고 같은 내용으로 돌아오면 기존 완료 행이 비교를 막을 수 있다. 파생 캐시를 재생성하면 다음 어휘 순회가 모든 카드를 다시 확인한다. 벡터 전용 후보는 별도 순회 기록을 따른다.

### 순회가 다시 시작하는 때

- 시작 계기는 지금과 같다. 수명 주기 요청(세션 시작, 외부 편집, 문서 편집)을 처리한 회차다. compile이 카드를 쓴 것만으로는 시작하지 않는다. 판정할 쌍이 남아 검토만 도는 회차도 같다. 그 카드는 확인 안 됨으로 남아 다음 요청의 순회가 본다. 검수 전후의 카드를 따로 판정해 유료 호출이 늘지 않게 하기 위해서다. 억제 기록은 본문뿐 아니라 카드 전체의 해시, 상태, 검수 판정까지 대조하므로 검수가 상태 줄만 바꿔도 같은 쌍을 다시 판정한다.
- 이미 시작한 순회와 조사 회차의 순회는 그 사이 compile이 쓴 검수 전 카드도 본다. 이 카드가 검수되면 같은 쌍을 한 번 더 판정할 수 있다. 기존 규칙이다.
- 볼 카드는 내용이 바뀌었거나 새로 생긴 카드뿐이다. 바뀐 카드가 없으면 0장이고 끝날 때 표시도 꺼진다. mtime만 바뀐 카드는 `sha`가 같아 다시 보지 않는다.
- 순회 도중 바뀐 카드는 끝난 행의 `sha`와 달라지므로 같은 순회 안에서 다시 본다. 이미 지난 경로여도 같다. 새 카드도 같다.
- `skipPaths`나 설치가 바뀌면 identity가 바뀌어 전체를 한 번 다시 본다.

### 예외와 재시도

| 경로 | 예외와 처리 |
|---|---|
| `local_duplicate_pairs`와 `revisit_missing_pair` | 경로·권한·형식 오류(`OSError`, `ValueError`, `TypeError`, `LookupError`, `OverflowError`, `RecursionError`), SQLite 오류는 트랜잭션을 롤백한다. 두 콜백은 공통으로 경합을 검토 경계에 넘기고 나머지는 선택 경로를 재확인한 뒤 캐시 사용을 건너뛴다. 원장에 넣지 못한 쌍의 완료 표시는 커밋되지 않는다. |
| `drain_pairs` | 스냅샷·판정·저장·복구·경로 확인 중 I/O·값·SQLite 오류는 검토 경계로 간다. 쌍 닫기 실패는 직접 30초 이상을 반환한다. 병합은 삭제가 끝난 뒤, 폐기 복구는 원장 커밋 뒤에만 sync를 보낸다. 같은 입력의 다음 회차에는 그 변경이 남아 있지 않다. 부재 쌍은 닫기 전 sync가 없다. |
| `_review_existing_cards` | 읽을 수 있는 대기 쌍이 있으면 어휘 순회·부재 쌍 무효화 중 SQLite BUSY·LOCKED(순회 중 원장 쓰기 포함)와 경로 재확인 중 `ResourceDeferred('owner_busy')`는 30초 뒤 재시도한다. 어휘 순회 중 난 `owner_busy`가 이어지는 재확인 전에 풀리면 이 예외는 경계까지 오지 않는다. 순회는 표시가 남았으면 다음 자연 wake, 표시 전이면 다음 수명 주기 요청에서 이어진다. 그 밖의 `OSError`, `ValueError`, `sqlite3.Error`는 600초 뒤 재시도한다. 원장 닫기만 실패하면 저장된 판정으로 30초 뒤 다시 닫는다. 제안 자체의 오류는 기록하고 원장·표시를 다음 외부 wake에 맡긴다. |
| `_run_service_lifecycle` | claim 읽기·쓰기 실패는 실패 상태를 반환한다. 소유 중이면 대기한다. 자식 실행·경로 재확인 실패는 claim을 풀고 다시 던진다. 상태·ACK 오류나 처리하지 않은 예외는 런타임 실패 재시도와 한도를 따른다. 프로세스 중단은 미승인 요청·원장으로 재개한다. 캐시 확인 자체는 sync를 보내지 않는다. |

### 유료 호출

자동 검토의 유료 판정은 원장 예약 뒤에만 시작한다. 새 카드 작성 시점의 판정은 아직 쌍 행이 없어 이 규칙을 적용하지 않는다. 자동 작성은 `write_sibling`이 별도로 시도 수와 시각을 기록한다.

1. 카드 부재, 저장 판정, 억제 증거는 예약 대기 중에도 확인한다. CLI 후보가 없으면 그대로 둔다. 쌍의 대기 또는 전역 식힘 중에는 예약을 쓰지 않는다.
2. 예약 전에 남은 시간을 확인한다. 30초 이상이면 `card_write_lock`, `mutation_lock` 순으로 잡고 선택 경로와 남은 시간을 다시 확인한다. 두 검사 중 하나라도 30초 미만이면 예약과 호출을 생략하고 시간 부족을 회차당 한 번만 기록한다. 뒤의 쌍도 무료로 닫을 수 있는지 확인한다. 두 검사 모두 30초 이상이면 `save_review_checkpoint`로 queued 행의 `payload_json`에 `judgeAttempts`와 `judgeDue`를 기록한다. 쓰기 실패 시 호출하지 않는다.
3. 원장 쓰기가 끝나면 두 잠금을 모두 푼 뒤 CLI를 실행한다. 미저장 시도가 n번이면 다음 허용 시각은 예약 시각에서 `min(b × 2^n, 10800)`초 뒤다. b는 `max(30, cooldownSeconds)`로 기본 600초다. 총 횟수 제한은 없다. 벽시계 기준으로 잠든 시간도 포함한다. 남은 시간이 10,860초를 넘으면 시계 후퇴로 보고 한 번 허용하되 시도 수는 유지한다.
4. 판정을 저장하면 두 키가 사라진다. 저장 전 예외·중단·증거 변경 때는 남는다. 실행 전 거절이나 CLI 부재가 확인되면 이전 값으로 되돌린다. 되돌리기 실패 시 그 쌍만 늦어진다. 증거 없는 75는 시도로 센다. 증거 없는 127은 다음 CLI를 시도하고 뒤 후보가 실행 전 거절돼도 예약을 유지한다. 모두 127이면 예약 한 번에 최대 세 번 실행한다.
5. 카드 내용과 설정이 바뀌거나 쌍을 닫고 다시 등록해도 미저장 시도는 유지한다. 재등록할 때 기존 JSON이 유효하면 `_review`만 지우고, 손상됐으면 새 payload를 쓴다. 보존 정리가 done 행을 지우면 다음 등록부터 새 쌍이다. 프로젝트의 동시 검토는 기존 worker 소유권에 의존한다.

### 회차 수

카드 N장, 확인할 카드 U장, 어휘 순회가 새로 넣는 쌍 P개, 카드 한 장에서 넣는 쌍의 최대 수 k, 유료 판정이 필요한 쌍 J개(원장에 남아 있던 쌍과 어휘·벡터 순회가 넣은 쌍), 회차당 판정 한도 q(`dedupPairsPerScan`, 기본 8)다. 도중에 카드가 바뀌지 않고, 시간 한도에 걸리지 않고, 미저장 시도 대기가 없고 판정이 실패하지 않는 경우다.

- 조사: `C = ceil(N / 300)`
- 순회: 쌍이 없으면 정확히 `S = ceil(U / 50)`. 쌍이 있으면 `S <= floor((U + P) / 50) + floor(P / 10) + k + 1`
- 벡터 순회: 새로 볼 카드가 V장이면 `Sv = ceil(V / 50)`. 회차당 새 쌍 10개 한도에 걸리면 그만큼 늘어난다
- 조사와 순회: `T0 = max(C * max(1, ceil(Sv / C)), S)`. 조사 회차도 순회를 한 걸음씩 돌린다
- 판정: `D = ceil(J / q)`, J가 0이면 0. q가 0이면 판정도 판정을 위한 wake도 없다
- 전체: `max(T0, D) <= T <= T0 + D`. J가 0이면 정확히 T0이다. 순회 회차도 판정을 q건까지 함께 하고, 순회가 끝난 뒤 남은 쌍은 회차마다 q건씩 줄어든다

시간 한도에 걸린 회차도 한 장 이상 끝내므로 S는 어떤 경우에도 `U + P` 이하다. 여기에 FTS 갱신 회차(512장 또는 8 MB마다 1회)가 앞에 붙는다. 한 회차의 시간 안에 q건을 판정하지 못하면 D의 q는 실제로 끝낸 건수다. 병합은 남긴 카드를 바꾼다. 순회가 남은 동안의 병합은 병합마다 U를 최대 1장 늘리고, 그 카드에서 새로 생긴 쌍은 P와 J에 더한다. 순회가 끝난 뒤의 병합은 이번 회차 수를 늘리지 않고, 남긴 카드는 다음 요청의 U에 들어간다.

| 입력(표시가 없으면 벡터 순회 완료, 쌍 없음) | C | S | D | 전체 |
|---|---|---|---|---|
| 1,200장, 업그레이드 뒤 첫 순회(커서 50 포함) | 4 | 24 | 0 | 24 |
| 1,200장, 첫 순회, 새 쌍 10개 | 4 | 25 | 2 | 25 |
| 1,200장, 첫 순회, 새 쌍 1,320개 | 4 | 135 | 165 | 166 |
| 9,567장, 업그레이드 뒤 첫 순회(커서 무관) | 32 | 192 | 0 | 192 |
| 9,567장, 벡터 순회도 처음(Sv = 192) | 32 | 192 | 0 | 192 |
| 9,567장, 첫 순회, 새 쌍 200개 | 32 | 196 | 25 | 196 |
| 9,567장, 변경 없음, 새 세션 | 32 | 0 | 0 | 32 |
| 9,567장, 1장 변경, 새 세션 | 32 | 1 | 0 | 32 |

쌍이 있는 행의 S와 전체는 시제품으로 센 값이고 모두 위 범위 안에 있다.

실패나 예약 대기가 없는 순회·판정 회차 사이는 30초다. 9,567장의 첫 순회는 192회차이고 사이가 191번이므로 최소 약 95분이다.

### 순회 중 판정 실패

어휘 순회를 한 회차 진행한 뒤 원장의 쌍을 시도 수가 적은 순으로 본다. 시도 수가 같으면 등록 순서를 따른다. 실패·예약 쓰기 실패·전역 식힘은 회차를 멈추고 b초 뒤 다시 확인한다. 판정 쓰기만 실패해도 `_hold_unpersisted_verdict`가 프로젝트 전체에 `dedup_judge` 식힘을 건다. 카드 변경으로 적용하지 못하면 60초 뒤 확인한다.

쌍 하나의 예약 대기는 뒤의 쌍을 막지 않는다. 실패 지연이 없고 어휘 순회나 벡터 조사가 남으면 30초 뒤 진행한다. 대기만 남으면 쌍별 `max(30, min(남은 초, b))` 중 최솟값을 쓴다. 회차 한도나 시간 한도에 닿으면 최소 30초를 둔다. 외부 wake가 먼저 와도 각 행의 시각을 확인한다. 총 호출 수는 제한하지 않는다.

### 깨진 캐시

`overlay`가 `sqlite3.DatabaseError`(하위 클래스 제외)를 만나면 `quick_check`로 캐시 손상을 확인한 뒤 같은 inode의 `cards.sqlite`와 journal을 지우고 예외를 올린다. 다음 사용이 새로 만든다. 지금은 사람이 지울 때까지 어휘 중복 확인과 compile의 비슷한 카드 찾기가 계속 실패한다.

## 상태 조합표

「자연 wake」는 세션 시작, 편집, sync 게시처럼 이미 있는 계기다. 유료 칸은 그 칸이 더하는 호출이다.

### A

| 상태 | 결과 | 다음 wake | 유료 |
|---|---|---|---|
| 파일 없음, v1.1.18이 남긴 상태 | 한 번 읽고 기록한다. v1.1.18은 파일을 만들지 않는다 | 현재 작업이 이어짐 | 0 |
| 유효한 성공, key 같음 | 목록 명령 0회 | 그대로 | 0 |
| 유효한 실패 | 모름. 자기 번들로 작업 | 그대로 | 0 |
| 시작 기록 전 중단 | 바뀐 것 없음 | `running` 행이 다음 `drain`에서 `pending` | 0 |
| 시작 기록 뒤, 목록 도중 중단 | 최대 300초 모름, 그 뒤 1회 다시 읽음 | 같음 | 0 |
| 목록 뒤, 결과 기록 전 중단 | 위와 같음 | 같음 | 0 |
| 결과 기록 뒤 중단 | 다음 프로세스가 공유 | 같음 | 0 |
| `reported` 기록 뒤, 이벤트 전 중단 | 이벤트 1줄 없음, 파일에 실패 남음 | 같음 | 0 |
| worker·timer·resident 동시 | 목록 1회, 나머지는 모름 | 그대로 | 0 |
| 큐 DB 잠금 0.2초 초과 | 그 호출만 모름, 목록 없음 | 다음 호출이 다시 봄 | 0 |
| 손상·권한 이상·형식 오류 | 없는 것으로 보고 한 번 읽음. 실패 횟수는 0부터 | 그대로 | 0 |
| 시작 기록 쓰기 실패(디스크 부족·읽기 전용·I/O·WAL 열기 실패) | 프로세스에서 목록 1회, 메모리로 재시도 간격 유지 | 큐 저장소 회복 뒤 자연 wake | 0 |
| 결과 기록 잠금 경합·쓰기 실패 | 이미 얻은 결과를 메모리에 유지, 추가 명령 0회 | 다른 프로세스는 시작 기록 만료 뒤 재조회 | 0 |
| 실패 보고 표시를 쓸 수 없음 | 이벤트 0건, 목록 실행 0회 | 다음 보고 가능 wake에서 다시 확인 | 0 |
| 부재 유예 중 잠금 경합 | 그 호출은 제거 판단 보류, 같은 key에서 다시 부재를 확인하면 유예를 이어 셈 | 설치 확인 또는 key 변경 시 초기화 | 0 |
| 시계 후퇴, 남은 유효 시간 3,900초 이하 | 그만큼 더 유지, 최대 3,900초 | 그대로 | 0 |
| 시계 후퇴, 남은 유효 시간 3,900초 초과 | 한 번 다시 읽음 | 그대로 | 0 |
| 시계 전진 | 만료로 보고 한 번 다시 읽음 | 그대로 | 0 |
| 명령이 끝나지 않는 호스트 | 120초를 0·60·300초 뒤, 이후 1시간마다. 그 사이 작업은 바로 처리 | 그대로 | 0 |
| 플러그인 업데이트·제거 | key 변경, 다음 호출이 1회 읽음 | `bundle_changed` 뒤 후속 프로세스, 또는 `uninstalled` | 0 |
| 공유 번들 루트 권한·버전 불일치 | 다시 조회하고 활성 번들 검증 실패 시 제거 판단 보류 | 다음 유효한 답에서 재판단 | 0 |
| 공유 답의 번들이 지워짐(기록 파일은 그대로) | `root` 검증 실패, 다시 읽음. 계속 틀리면 실패 백오프 | 그대로 | 0 |
| 재부팅 | 장치 번호를 key에서 뺐으므로 그대로 씀 | 그대로 | 0 |

### B

| 상태 | 결과 | 다음 wake | 유료 |
|---|---|---|---|
| 조사 끝, 순회 남음 | 순회만 이어감 | 30초 뒤 compile, 최대 S회 | 0 |
| 조사·순회 끝, 실패나 예약 대기 없이 판정할 쌍만 남음 | 판정만 이어감. 순회와 조사 요청 없음 | 30초 뒤 compile, 최대 D회 | 회차당 최대 q, 모두 J |
| 위 상태에서 compile이 새 카드를 쓰거나 병합이 카드를 바꿈 | 대기 쌍만 판정. 그 카드는 확인 안 됨으로 남음 | 대기 쌍은 위와 같음. 그 카드는 다음 수명 주기 요청 | 그 카드 때문에 더하는 호출 0 |
| 조사 남음, 순회 남음 | 한 회차에 둘 다 진행 | 기존 compile 재시도 | 0 |
| 조사 남음, 순회 끝 | 조사만 진행 | 기존 compile 재시도 | 0 |
| 둘 다 끝, 변경 없음 | 할 일 없음 | 없음 | 0 |
| 새 요청이 순회 도중 도착 | 새 조사 C회차, 순회는 되돌지 않음 | 요청의 wake | 0 |
| 순회 도중 카드 변경·추가 | 그 카드만 다시 봄 | 이어지는 30초 wake | 새 증거의 J회 |
| 어휘 쌍 대기 중 한 카드 부재, 정상 캐시에서 같은 바이트로 복귀 | 두 경로를 다시 확인하고 대기·억제 증거가 없으면 쌍을 넣음 | 다음 순회 | 부재 중 0, 복귀 후 예약 대기가 끝나면 1, 같은 저장 증거로 추가 0 |
| 영구 사용 불가 캐시와 부재 쌍 | 회차당 로그 1건, 쌍 닫음 | 부재 쌍 1개면 compile 1, sync 1로 종료 | 0 |
| 캐시 BUSY·LOCKED와 부재 쌍 | 대기 유지, sync 0 | 30초 이상 뒤 compile 1회 | 0 |
| 부재 쌍 닫기 실패 | 대기 유지, 이 쌍의 sync 0 | 30초 이상 뒤 compile | 0 |
| 부재 쌍 닫기 뒤 sync 전 중단 | 닫힌 채 유지 | 다음 자연 sync | 0 |
| 읽기 전용 캐시에 순회 표시만 남음 | 진행 0 | 외부 sync마다 compile 최대 1, 자체 sync 0 | 0 |
| 부재 쌍 무효화 전·후, 원장 닫기 전 중단 | 대기 쌍 유지, 무효화 재실행 가능 | 다음 compile | 부재 중 0 |
| 캐시 갱신 중 SIGKILL, hot journal | SQLite가 직전 커밋까지 복구, 시작 표시 유지 | 다음 compile 또는 sync | 복구 0 |
| 캐시 없음·심볼릭 링크·외부 파일 | 새 파일 생성·대상 변경 없음 | 표시로 깨우지 않음 | 0 |
| 검토 꺼짐·선택 불가·위키 없음·원장 읽기 불가 | 표시 유지 | 표시로 깨우지 않음 | 0 |
| 600초 초과, ACK 전에 세션·편집 요청 | 더 높은 revision을 남기고 후속 요청은 합침 | 새 요청으로 조사 1회 | 추가 판정 0 |
| 죽은 worker의 요청, 새 요청 없음 | 같은 revision을 다시 claim | ACK 뒤 종료 | 저장 판정 추가 0 |
| 600초 초과, 벡터 재요청 기록 전 중단 | 기존 요청 미승인 | 다시 잡음 | 저장 판정 추가 0 |
| 벡터 재요청 기록 뒤 ACK 전·후 중단 | 더 높은 revision 유지 | 지연 만료 후 조사 | 저장 판정 추가 0 |
| 순회 도중 카드 삭제 | 행을 지움. 원장의 쌍은 `pair_missing`으로 닫힘 | 같음 | 0 |
| 원장에 쌍을 넣기 전 중단 | 첫 표시가 남고 `swept`만 롤백되어 같은 카드를 다시 봄 | `running` 행이 `pending`으로 돌아옴 | 0 |
| 쌍을 넣은 뒤, overlay 커밋 전 중단 | 쌍은 대기로 남음. 다시 보면 대기 쌍이라 건너뜀 | 같음 | 0(판정은 1회 그대로) |
| overlay 커밋 뒤, wake 예약 전 중단 | 표시가 켜져 있어 이어감 | 같음 | 0 |
| wake 예약 뒤 중단 | 지연된 행이 남음 | 예약 시각 | 0 |
| 첫 표시 커밋 전 중단 | ACK 전 요청을 다시 잡음 | 다음 compile | 0 |
| 판정 저장 뒤 쌍 닫기 전 중단 | 저장된 판정을 다시 씀 | `_has_pending_dedup` | 0 |
| v1.1.18: 빈 커서, 요청 없음 | 다음 요청 때 전체를 한 번 봄 | 자연 wake | J회 |
| v1.1.18: 커서 있음, 지연 요청 있음 | 조사 1번과 전체 순회 1번 뒤 끝 | 남아 있는 compile 행 | J회 |
| v1.1.18: 커서 있음, 요청 없음 | 조사 없이 순회만 | 다음 compile wake부터 30초 간격 | J회 |
| v1.1.18: 처리 중 요청(`inFlight`), 프로세스 없음 | 다시 잡아 조사 1번 | 남아 있는 compile 행 | 0 |
| v1.1.18: 처리 중 요청, 같은 PID가 살아 있음 | 600초 뒤 다시 잡음 | 기존 `owner_busy` 재시도 | 0 |
| v1.1.18: 커서 커밋 뒤 원장 기록 전에 잃은 쌍 | 전체 순회가 다시 찾음 | 위와 같음 | 1 |
| worker 두 개 | compile은 worker lease로 하나다. 수동 실행은 overlay의 `BEGIN IMMEDIATE`에서 최대 2초 기다린 뒤 미룸 | 먼저 잡은 쪽이 예약 | 0 |
| `cards.sqlite` 없음 | 새로 만들고 전체를 한 번 봄. 표시도 없으므로 요청 때 시작 | 다음 수명 주기 요청 | 기존 억제 일치 0, 나머지 J회 |
| `cards.sqlite` 손상 | 표시를 읽지 못하면 꺼진 것으로 봄. 여는 쪽(compile의 비슷한 카드 찾기 또는 순회)이 지우고 다음 사용에서 새로 만듦 | 다음 수명 주기 요청 | 0 |
| 지원하지 않는 스키마 | 어휘 순회를 건너뛰고 대기 쌍은 처리 | 순회는 복구 뒤 자연 wake | 순회 0, 기존 쌍은 최대 q |
| 순회 중 원장에 새 쌍을 넣다가 BUSY·LOCKED | 순회 롤백, 표시 유지 | 읽을 수 있는 대기 쌍이 있으면 30초 뒤 재시도, 없으면 자연 wake | 0 |
| 순회 중 원장(`wiki-pipeline.sqlite3`)에 새 쌍 쓰기 실패(경합 제외) | overlay 롤백, 로그 | 순회는 자연 wake | 새 쌍 0 |
| 시계 후퇴 | `swept`는 시각을 쓰지 않음. 지연은 큐 시계 기준 | 자연 wake | 0 |
| 지연 요청이 미래 시각에 묶임(시계 후퇴) | 순회는 요청과 무관하게 이어감. 요청 자체는 기존 동작 | 새 계기가 바로 처리 | 0 |
| 한 카드의 조회가 늘 시간 초과 | 1초 뒤 끝난 것으로 적고 로그 | 30초 뒤 다음 카드 | 0 |
| 카드 스냅샷 불가(128 KB 초과 등) | 쌍을 닫음. 양쪽에서 최대 2번만 들어감 | 없음 | 0 |
| 판정 CLI 없음 | 쌍은 대기 | 자연 wake | 0 |
| CLI 계속 실패 | 예약 시각까지 같은 쌍의 실행을 보류 | 실패 직후 b초 뒤 compile | 한 쌍 timeout, 기본값으로 24시간에 12회 |
| 판정 저장 후 게시·닫기 실패 | 저장된 판정 재사용 | 60초(닫기만 실패하면 30초) 뒤 compile | 추가 0 |
| 이미 대기 중인 쌍의 prepared discard_intent가 계속 복구되지 않음 | 순회는 진행, 쌍은 보존 | 순회가 남으면 30초, 끝나면 60초마다 compile | 0 |
| wake 요청 실패·용량 초과 폐기 | 표시와 대기 쌍 유지, 로그 | 다음 sync 게시 또는 compile | 추가 0 |
| 순회 중 identity 변경 | swept를 비우고 표시 유지, 전 카드 재확인 | 다음 회차 | 증거 일치 0, 나머지 J회 |
| 예약 키 형식 오류 | `judgeAttempts`는 0 이상 정수, `judgeDue`는 정수·실수만 유지한다. 불리언은 둘 다 제외하고 잘못된 키만 무시한다 | 유효한 대기가 없으면 이번 회차에 판정 | 정상 판정 1, 대기 중 0 |
| 완료 행의 JSON 손상 후 재등록 | 새 payload로 대기열에 넣음 | 새 행과 같음 | 등록 0, 정상 판정 1 |
| 시도 수 1·2·3인 세 쌍이 각각 500초 대기·시각 지남·200초 대기 | 가운데 쌍만 판정하고 닫음 | 200초 뒤 compile | 1 |
| 예약 직전 경로 재확인에서 sync 소유 잠금 경합 | 행 유지 | 30초 뒤 compile 또는 벡터 조사 | 0 |
| 원장 손상 | 판정 중단, 원장과 캐시 보존 | 복구 뒤 자연 wake | 0 |
| 같은 초 같은 바이트 또는 재부팅으로 장치 번호만 변경 | 같은 SHA의 완료 행 유지 | 없음 | 0 |
| 중복 검토 꺼짐, compile 꺼짐 | 검토 0초로 끝, 표시는 남음 | 없음. 켜면 이어감 | 0 |
| A의 명령이 끝나지 않는 호스트 | 명령을 맡은 프로세스만 최대 120초 대기 | 공유 중 30초 간격 | 0 |

### B의 판정 예약

칸은 「이 사건의 실행 횟수, 다음 wake」다. n은 저장된 시도 수, b는 기본 600초다. 「예약 대기」는 `judgeDue`까지 호출 0이고 `max(30, min(남은 시간, b))`마다 확인한다는 뜻이다. 다른 실패 없이 순회가 남았으면 30초마다 돈다.

| 사건 | 새 행 | 실패 n번, 시각 지남 | 판정 저장됨 | 억제 기록 있음 |
|---|---|---|---|---|
| 성공 | 1, 닫음 | 1, 닫고 n 지움 | 0, 적용하고 닫음 | 0, 닫음 |
| 일시적 CLI 실패 | 1, n=1, b | 1, n+1, b | 호출 없음 | 호출 없음 |
| 첫 CLI만 증거 없는 127 | 첫 CLI 1, 다음 CLI 1, 닫음 | 같음, n 지움 | 호출 없음 | 호출 없음 |
| 모든 CLI가 증거 없는 127 | 최대 3, n=1, b | 최대 3, n+1, b | 호출 없음 | 호출 없음 |
| 모든 CLI 없음(증거 있음) | 0, 행 그대로, 자연 wake | 0, n 유지, 자연 wake | 0, 적용하고 닫음 | 0, 닫음 |
| 실행 전 자원 거절 | 0, 행 그대로, b | 0, n 유지, b | 호출 없음 | 호출 없음 |
| 전역 식힘 중 | 0, 쓰기 0, b | 0, 쓰기 0, b | 0, 적용하고 닫음 | 0, 닫음 |
| 호출 뒤 예외 | 1, n=1, b | 1, n+1, b | 적용 중 예외: 0, b | 0, b |
| 호출 전 중단 | 0, n=1, 예약 대기 | 0, n+1, 예약 대기 | 0, 다시 적용 | 0, 닫음 |
| 호출 뒤 중단 | 1, n=1, 예약 대기 | 1, n+1, 예약 대기 | 0, 다시 적용 | 0, 닫음 |
| 원장 쓰기 실패(예약부터) | 0, b | 0, n 유지, b | 닫기 실패: 0, 30초 | 닫기 실패: 0, 30초 |
| 원장 쓰기 실패(판정 저장부터) | 1, n=1, b | 1, n+1, b | 해당 없음 | 해당 없음 |
| 판정 쓰기만 실패(작은 쓰기는 성공) | 1, n=1, 전역 식힘, b | 1, n+1, 전역 식힘, b | 해당 없음 | 해당 없음 |
| 잠금 전 30초 미만, 회차 종료까지 2초 초과 | 0, 예약 잠금 없이 30초 뒤 재시도 | 0, n 유지, 30초 | 0, 적용하고 닫음 | 0, 닫음 |
| 다른 프로세스가 잠금 보유, 풀린 뒤 30초 이상 남음 | 기다린 뒤 1 | 같음 | 기다린 뒤 0 | 기다린 뒤 0 |
| 다른 프로세스가 잠금 보유, 풀린 뒤 30초 미만 | 0, 30초 | 0, n 유지, 30초 | 기다린 뒤 0 | 기다린 뒤 0 |
| 잠금을 쓸 수 없음 | 0, b | 0, n 유지, b | 0, b | 0, b |
| 호출 중 잠금이 고장 남 | 1, n=1, b | 1, n+1, b | 해당 없음 | 해당 없음 |
| 호출 중 내용 변경 | 1, n=1, 60초 뒤 예약 대기 | 1, n+1, 60초 뒤 예약 대기 | 해당 없음 | 해당 없음 |
| 회차 사이 내용 변경 | 새 내용으로 1 | 새 내용으로 1, 미저장 시 n+1 | 판정을 버리고 새 행처럼 1 | 기록이 안 맞으므로 남은 n에 따름 |
| 카드 부재 | 0, 닫고 sync 1 | 0, 닫고 sync 1, n 남음 | 0, 닫고 sync 1 | 같음 |
| 닫혔다가 다시 등록 | 새 행 | n과 시각을 이어받음 | `{}`, 새 행처럼 1 | 기록이 맞으면 등록하지 않음 |
| 시계 후퇴 | 영향 없음 | 남은 대기가 10,860초 이하면 기다림, 넘으면 1, n+1 | 영향 없음 | 영향 없음 |

죽은 프로세스의 예약도 미저장 시도로 센다. v1.1.18의 빈 payload는 새 행으로, `_review`가 있는 행은 저장 판정으로 읽는다. `RuntimeError`처럼 검토 경계를 벗어나는 예외에는 런타임 재시도가 적용된다. 이때도 예약은 유지된다.

## 더 단순한 대안

| 문제 | 대안 | 고르지 않는 이유 |
|---|---|---|
| A | 한도를 5~10초로 줄이고 실패하면 `fast_installed` 사용 | 한도는 처음 켜는 Codex 때문에 정해졌고 시험이 60초 이상을 요구한다. 느린 호스트는 늘 실패가 되어 다운그레이드와 제거를 알 수 없다. 프로세스마다 다시 도는 것도 그대로다 |
| A | 항목 하나짜리 파일 | PATH나 설정 홈이 다른 프로세스가 서로의 답과 실패 횟수를 지운다 |
| A | 파일만 쓰고 DB 잠금 없음 | 동시에 시작한 프로세스가 함께 목록을 돌린다(시제품에서 4개 중 2~4개) |
| A | 새 잠금 파일 | 큐 DB의 기존 잠금으로 충분하다 |
| B | wake만 바꾸고 커서는 유지 | 새 요청이 올 때마다 전 카드를 다시 본다. 중단 때 잃은 쌍을 찾을 길이 없어지고, 순회 도중 이미 지난 경로의 변경을 놓친다 |
| B | 전체 카드 목록의 digest를 완료 표시로 사용 | 카드 1장만 바뀌어도 N/50회차를 다시 돈다 |
| B | 카드마다 후보를 한꺼번에 넣고 끝냄 | 앞의 병합으로 내용이 바뀌어 더는 비슷하지 않은 쌍까지 판정해 유료 호출이 늘 수 있다 |
| B | 회차당 장수를 50에서 300으로 올림 | 커서 0에서만 함께 끝난다. 중간에 멈춘 커서는 다시 어긋난다. 회차 시간도 6초를 넘을 수 있다 |

## CGC 영향

작업 경로의 CGC에서 함수와 모듈을 조회하고 동명 함수, 지연 import, 속성 호출과 API 래퍼를 `rg`로 대조한다. `_settle_lifecycle_result`는 `_execute_lifecycle`이 호출한다.

### 제품 호출부

| 바꾸는 기호 | 호출부 |
|---|---|
| `host_bundle.background_installed` | `entry_argv`, `preferred`, `latest_background`, `background_absent_seconds`, `retire_old_helpers`, `runtime_wake_timer.timer` |
| `host_bundle.latest_installed`, `_inventory`, `_host_listing`, `_inventory_stamp` | 같은 모듈 안(`_list_background`, `latest_installed`, `_codex_inventory`·`_claude_listing`, `background_installed`) |
| `BundleIdentity`의 간접 사용처 | `runtime_work`(`drain`, `_uninstalled`, `_wake`, `_arm_timer`, `_handoff`, `_drain_and_rewake`), `runtime_monitor`, `resident_service`, `ui/lifecycle.probe_installed_bundle`, `host/session_notice`, `app/setup_entry`, `app/runtime_dispatch._run_target` |
| `host_bundle` import | `runtime/api.py`, `runtime/runtime_monitor.py`, `runtime/runtime_work.py`, `runtime/runtime_wake_timer.py` |
| `host_inventory.lookup`, `_valid_root` | `background_installed`의 메모리 검사 및 `lookup` → `_reserve`의 공유 결과 검사 |
| `background_absent_seconds`, `retire_old_helpers` | 각각 `BundleIdentity.uninstalled`, `runtime_work._wake`에서 호출 |
| `host_inventory` | `host_bundle.background_installed`와 `BundleIdentity.take_listing_failure`가 사용. `runtime_dispatch._event`는 `run`에서 호출 |
| `app/runtime_dispatch.run` | `app/wiring.laya_sync`, `laya_compile`, `app/wake_entry.main` |
| `local_duplicate_pairs` | `wiki/compile/api.py` → `selected_execution._review_existing_cards` → `dedup.review` → `wiki_dedup_review._queue_local_pairs` |
| `overlay`, `refresh` | `matches`, `local_duplicate_pairs`. `matches`는 `wiki_compile.query_wiki_candidates`, `wiki_compile_worker.gather_similar_pages`가 쓴다 |
| `_review_existing_cards` | `_settle_lifecycle_result`, `_run_service_lifecycle` |
| `_run_service_lifecycle` | `_pre_worker_lifecycle`, `_run`, `_service_lifecycle` |
| `sweep_state`의 `opened_directory`, `check_overlay`, `init_overlay_state`, `reset_overlay_state`, `overlay_value`, `set_overlay_value` | 공개 API를 거쳐 `overlay`, `refresh`, `matches`, `local_duplicate_pairs`. 표시 조회는 `sweep_pending`이 사용 |
| `revisit_missing_pair` | `_review_existing_cards` → `dedup.review` → `run` → `drain_pairs` → `_finish_pair`에서 원장 닫기 전 호출. `recover_published_merges`는 게시 복구만 하므로 무효화 콜백 없이 닫음 |
| `review_pair` → `resolve_entry` | 자동 부재 판정은 `_finish_pair`가 닫은 뒤 sync. 수동 해소와 병합은 잠금을 풀고 sync |
| `review_context` | `run`, `recover_published_merges`, sync의 `runnable_sweep`(디렉터리 생성 안 함) |
| `sweep_pending` | `_run_service_lifecycle`, sync의 `_after_sync` → `_wake_capacity_jobs` → `_has_open_wiki_work` → dedup API |
| `record` | `lifecycle_requests.request` ← `workspace.request_lifecycle`. 지연 요청은 `_review_existing_cards`에서만 보냄 |
| `_reserve_attempt`, `_made_no_call`, `judge_with_cli` | `_judge_and_resolve`에서 호출. `judge_pair`는 이 경로와 작성 시점의 `judge_new_page_duplicate`에서 사용 |
| `wiki_dedup_review.run`, `drain_pairs` | `wiki/dedup/api.review`, `run` |
| `request_lifecycle`(바꾸지 않음, 호출만 줄어듦) | `host_response._request_wiki_lifecycle`, `external_edits.drain`, `_review_existing_cards` |
| `pipeline.dedup_pairs` | `records.dedup_queue` → `wiki_ledger` CLI, `_has_pending_dedup`, `wiki_dedup_resolve.main`, `wiki_dedup_review`, `wiki_dedup_scan.run` |

### 시험 호출부

| 대상 | 시험 | 할 일 |
|---|---|---|
| A | `test_host_bundle_handoff.py` | 설치 경로 밖은 메모리 백오프 유지. 한도 60초 이상 단정은 그대로 |
| A | `test_host_inventory.py`, `test_listing_event.py`, `test_runtime_dispatch.py` | 실제 프로세스, v1.1.18 wake 행 보존, 프로젝트 로그 |
| B | `test_sync_discard_intent_wake.py`, `test_sync_publish_held_wake.py` | 표시만 남은 sync 재개, 검토 불가, 종료와 기존 보류 작업 |
| B | `test_sweep_wake.py` | 순회, 원장 기록과 재개, 요청 소비, 판정 호출 수, 잠금 오류와 벡터 조사 지연 |
| B | `test_dedup_attempts.py`, `test_dedup_verdict_recovery.py` | 예약과 중단 복구, 전역 식힘과 쌍별 허용 시각, 판정 저장 |
| B | `test_pipeline_store.py` | 재등록 시 판정 삭제와 미저장 시도 보존 |
| A | `test_uninstalled_110.py`, `test_learning_wake_bundle.py`, `tests/e2e/handoff_four_processes.py`, resident의 번들 시험 | 기대값 그대로. 개발 사본이 실제 상태를 쓰지 않는지 확인 |
| B | `test_selected_execution_queue.py`의 `test_lifecycle_worker_connects_dedup_review_to_the_compile_pass` | `request_lifecycle` 1회 단정을 compile wake 1회·조사 요청 0회로 바꿈 |
| B | `test_wiki_auto_maintenance.py`, `test_automatic_wiki_dedup.py`, `test_retrieval_overlay.py`, `test_lifecycle_restart_recovery.py`, `test_lifecycle_compile_pass.py`, `test_lifecycle_requests.py` | 기대값 그대로 |

### 영속 데이터

| 데이터 | writer | reader | v1.1.18 writer |
|---|---|---|---|
| `runtime-host-inventory.json` | `host_inventory._reserve`(시작), `lookup`(결과), `take_failure`(reported) | `host_inventory._read` | 없음 |
| `cards.sqlite`의 `dedup_cursor` | `local_duplicate_pairs` | `local_duplicate_pairs`, `selected_execution`, `product_sync_worker`(검토 가능할 때) | `local_duplicate_pairs`: 마지막 경로 또는 빈 값 |
| `cards.sqlite`의 `swept` | `_sweep`, `refresh`·`revisit_missing_pair`(삭제), `overlay`(초기화) | `_sweep`, `_local_duplicate_for` | 없음 |
| `cards.sqlite`의 `cards`·`search`·`seen` | `overlay`, `refresh` | `refresh`, `overlay_paths`, `_sweep` | 같은 모양 |
| `state`의 identity·메타데이터/본문 커서·검색 상태 | `overlay`, `refresh`, `matches` → `sweep_state` | `refresh` → `overlay_value`, 검색 상태는 시험에서 확인 | `wiki_compile_retrieval`에서 같은 모양으로 씀 |
| `dedup_pairs.payload_json` | `enqueue_dedup_pair`, `save_review_checkpoint` → `update_dedup_pair_payload` | `dedup_pairs` → `dedup_queue` → `_pair_entry`, 수동 해소 | 같은 writer, 예약 키 없음 |
| `dedup_pairs` | `queue_dedup_pairs`(어휘·벡터), `finish_dedup_pair`, 판정 체크포인트 | 위 `dedup_queue` 호출부, `product_sync_worker._has_open_wiki_work` | 같은 모양 |
| 수명 주기 요청·처리 파일 | `lifecycle_requests.record`·`claim`·`ack`·`release` | `pending_state`, `claim` | 같은 모양. `delay`가 붙은 순회용 요청이 있을 수 있음 |
| `runtime-wakes.sqlite3` | `WakeQueue.offer`, `drain` | `drain`, timer, monitor, UI | 같은 모양 |

v1.1.18의 `runtime_work.WakeQueue.offer`, `wiki_compile_retrieval.local_duplicate_pairs`, `records.queue_dedup_pairs`, `lifecycle_requests.record`와 `claim`이 호환성 시험의 입력을 쓴다.

### 머지 안 된 브랜치

- `global-selector`와 `ui-copy`는 `memvane/runtime`과 `memvane/wiki`를 바꾸지 않는다.
- 시험 소요 기록은 이 작업 범위 밖이다.

## 회귀 시험

`wiki/compile/tests/integration/test_sweep_wake.py`는 같은 fixture에서 캐시와 원장을 실제로 쓰고 판정 실행기와 수명 주기 자식만 대역으로 둔다. 같은 쌍에 600초 간격으로 일곱 번 기회가 오면 판정은 3회이고, 지연은 600·600·30·600·30·30·600초다. 301장 순회는 끝난다. `test_first_request_survives_before_the_marker`는 시작 표시 전의 요청도 다시 잡는다. prepared 폐기 복구 실패, 용량 초과로 버린 wake 뒤 identity 변경, 원장 기록 오류도 같은 fixture에서 검사한다.

주입한 시계로 호출 개수와 저장 상태를 단정한다. 가짜 목록 명령의 실행 횟수는 실행마다 한 줄을 붙이는 파일로 센다.

| 시험 | 세는 것 |
|---|---|
| `test_ten_worker_processes_run_one_failed_listing` | 실제 프로세스 10개, 명령 실행 1회 |
| `test_concurrent_processes_run_one_listing` | 동시 프로세스 8개, 명령 1회, 나머지 답 `None` |
| `test_a_shared_failure_backs_off_60_300_3600_across_processes` | 주입한 시각마다 실행 횟수 1·2·3·4 |
| `test_a_killed_listing_holds_300_seconds_then_runs_once` | 시작 기록만 있는 상태에서 만료 전 0회, 뒤 1회 |
| `test_a_changed_host_record_or_executable_starts_a_new_entry` | 파일별 변경마다 명령 1회, `failures` 1. symlink인 `settings.json`의 대상 변경도 1회 |
| `test_a_reboot_device_number_keeps_the_shared_answer` | 장치 번호만 바뀔 때 명령 0회 |
| `test_clock_steps_and_corrupt_files_cost_one_listing` | 방금 쓴 성공은 후퇴 299초 0회·301초 1회, 첫 실패는 3,839초 0회·3,841초 1회, 손상 1회 |
| `test_a_shared_root_that_is_gone_is_listed_again` | 없는 `root`에서 명령 1회, 반환값에 그 경로 0회. 온전한 Hermes 번들의 답은 명령 0회 |
| `test_a_shared_absence_starts_the_grace_in_each_process` | 새 프로세스의 `uninstalled` 거짓, 자기 300초 뒤 참 |
| `test_an_uninstalled_copy_never_touches_the_shared_file` | 개발 사본에서 파일 생성 0, 메모리 백오프 그대로 |
| `test_only_lock_errors_defer_a_local_listing` | 예약·결과·보고 단계별 잠금과 저장소 오류, 목록 실행 0·1회와 로컬 재시도 간격 |
| `test_contention_suspends_only_the_same_absence` | 경합 중 제거 판단·종료 신호 없음, 같은 부재 301초, key 변경·설치 확인 뒤 0초 |
| `test_cached_roots_match_the_installation_layout` | Claude·Codex·Hermes 0700·0750·0755에서 한 번만 조회. 0775와 버전 경로 불일치 거부 |
| `test_busy_queue_defers_instead_of_listing` | 큐 잠금 중 실행 0회, 해제 뒤 1회 |
| `test_listing_timeout_is_reported_once_and_no_hook_reads_the_cache` | 120초 제한, 시간 초과 알림 1회, 빠른 조회의 큐 접근 0회 |
| `test_one_event_records_a_failed_listing` | 공개 API가 실패 1건을 넘기는 wake 3개에서 `runtime.bundle` 1줄, 이유와 `failures`. 실제 파일에서 한 번만 가져오는 검사는 runtime 시험이 맡는다 |
| `test_missing_pair_returns_with_identical_bytes` | 부재 시 판정 0, 같은 내용으로 복귀한 뒤 세 세션 합계 1 |
| `test_unusable_overlay_closes_missing_pairs_once`, `test_locked_cache_or_failed_close_never_wakes_sync_before_retry` | 영구 오류 로그 1건, 경합·원장 닫기 실패 시 sync 0과 30초 재시도 |
| `test_overlay_rebuild_after_missing_pair_revisits_identical_bytes` | 권한 복구만으로 판정 0, 재생성 뒤 1 |
| `test_expired_claim_keeps_plain_request_once` | 조사·검토 중 700초 뒤 새 요청, wake 1, 추가 조사 1 |
| `test_sigkill_during_refresh_recovers_hot_journal` | 자식 SIGKILL 뒤 실제 journal 복구, 200장 완료, 파일 부재·링크·외부 파일은 보존 |
| `test_sync_recovers_a_lost_sweep_wake_only_while_runnable` | 잠금 실패 뒤 sync에서 제안 1, 선택 불가·원장 읽기 불가·완료 시 0 |
| `test_expired_claim_keeps_vector_request_before_ack` | 700초 경과 후 지연 요청으로 두 번째 조사 실행 |
| `test_1200_cards_at_cursor_50_finish_in_24_passes` | v1.1.18 writer가 만든 overlay에서 301·1,200·1,251장 각각 회차 7·24·26, 조사 요청 0, 한 장 변경은 1회 |
| `test_9567_cards_need_192_sweep_passes`(순수 모형, 조회는 가짜) | 회차 192, 방문 9,567, 두 번 본 카드 0 |
| `test_queued_pairs_alone_finish_by_the_judge_limit` | 순회가 끝난 상태의 대기 쌍 20개에서 회차 3, 판정 8·8·4, 조사 요청 0 |
| `test_a_judging_only_pass_leaves_a_new_card_to_the_next_request` | 대기 쌍 1개, 표시 꺼짐, compile이 비슷한 새 카드를 씀: 방문 0, 원장 입력 0, 판정 1. 상태 줄이 검수로 바뀐 뒤의 요청에서 그 쌍의 판정 1, 합계 2 |
| `test_an_unchanged_wiki_opens_no_sweep` | 두 번째 요청에서 방문 0, 예약 wake 0 |
| `test_a_card_changed_behind_the_sweep_is_visited_once_more` | 지난 경로 1장 변경, 추가 방문 1 |
| `test_a_touched_card_is_not_visited_again` | mtime만 변경, 방문 0 |
| `test_sweep_only_passes_request_no_census` | compile wake 예약 1, `request_lifecycle` 0, 수명 주기 자식 0 |
| `test_a_pending_vector_scan_still_requests_the_lifecycle` | `dedupScanPending`에서 `request_lifecycle` 1 |
| `test_a_pair_survives_each_interruption_of_the_sweep` | 표시가 꺼진 첫 회차의 표시 커밋, 원장 기록 전·후, overlay 커밋 뒤, 예약 뒤 중단마다 대기 쌍 1, 판정 1 |
| `test_every_pair_of_a_cluster_is_judged_once` | 카드 4장·쌍 6개에서 판정 6, 억제 뒤 재순회 0 |
| `test_an_unsnapshottable_pair_ends` | 큰 카드 2장에서 원장 입력 최대 2, 판정 0, 표시 꺼짐 |
| `test_a_card_whose_lookup_never_finishes_is_passed` | 늘 중단되는 조회에서 회차마다 끝난 카드 1 |
| `test_a_late_review_still_starts_the_sweep` | 남은 시간 7초 이하에서 표시 켜짐 |
| `test_a_corrupt_overlay_is_rebuilt_by_the_next_use` | 손상 뒤 첫 사용 예외 1, 다음 사용 성공 |
| `test_tagged_1118_lifecycle_request_runs_one_census` | v1.1.18이 쓴 지연·처리 중 요청에서 조사 1번 |
| `test_sweep_advances_while_a_failed_pair_waits_for_its_next_attempt` | 판정 3회와 대기 4회, 301장 순회 완료, 대기 1 |

## 구현 순서

1. B. 카드별 순회와 원장 기록, compile wake, 손상 캐시 복구를 함께 적용한다.
2. A. 목록 공유와 실패 이벤트를 함께 적용한다. runtime API 공개 이름은 상한 42개라 `background_bundle()`의 메서드로 실패를 읽는다.

새 잠금, 새 wake 종류, 새 hook action, 새 설정 키는 없다. 목록 한도는 120초다.

## 남은 한계

- 예약 직전 잠금이나 저장된 병합 처리에서 계속 예외가 나면 뒤의 쌍도 기다린다. 호출 가능 시간이 부족하면 무료 회차가 30초마다 반복될 수 있다.
- 증거 없는 75와 예외는 전역 식힘을 걸지 않는다. 외부 wake가 잦으면 여러 쌍의 첫 시도가 몰릴 수 있다. 쌍마다 최대 3시간 대기한다. 시계 후퇴 때 전역 식힘은 최대 24시간이며 CLI 부재 때는 다음 자연 wake가 필요하다.

- 기존 버전 디렉터리 안의 파일을 제자리에서 바꾸면 상위 디렉터리와 설치 기록이 그대로여서 변경을 늦게 알 수 있다. 루트 검증에서 드러나지 않는 변경은 성공 답이 만료될 때 다시 확인한다(정상 시계 기준 최대 1시간).

- 첫 카드의 조회가 한 번만 시간 초과해도 진행을 위해 완료로 적는다. 내용이나 identity가 바뀔 때까지 그 방향의 후보를 놓칠 수 있다.

- 카드 B만 바뀌면 B를 다시 본다. A의 후보에는 B가 있고 B의 후보 20장에는 A가 없으면 A가 바뀔 때까지 어휘 순회는 그 쌍을 찾지 못한다. 벡터 순회는 별도로 본다.
- 폐기 준비 중이라 제외한 쌍은 폐기가 취소되어도 카드 내용이 그대로면 다시 보지 않는다. 벡터 순회도 같은 규칙이다.
- 목록 명령이 스스로 설정 파일을 바꾸면 key가 매번 달라져 공유가 되지 않는다. 실제 명령으로 확인하지 않았다. 구현 뒤 실제 설치에서 명령 전후의 파일 identity를 대조한다.
- Codex의 `config.toml`이 symlink이면 marketplace 이름을 읽지 않으므로 key에 Codex cache 디렉터리가 없다. 이때 설정을 바꾸지 않는 Codex 업데이트는 공유된 성공 답이 만료될 때까지 늦게 안다(보통 최대 1시간). 옛 버전 디렉터리가 지워지면 `root` 검증이 바로 다시 읽는다.
- 순회 도중 카드가 계속 바뀌면 회차도 그만큼 늘어난다. 조사는 카드 목록이 바뀌면 보호 판정을 처음부터 다시 센다.
