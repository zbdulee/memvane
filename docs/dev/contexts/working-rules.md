# 공통 개발 규칙

MemVane 색인 기반 자동 컨텍스트 주입 훅을 **Claude Code · Codex · Hermes Agent · Antigravity(Gemini)** 에서 동작시키는 플러그인 MemVane(플러그인 id `memvane`, marketplace `memvane-marketplace`). 사용자 안내는 `README.md` 참고. 이 문서는 코드 작업 시 알아야 할 구조·명령·함정에 집중한다.

사용자용 문서와 응답에서는 설치 후 운영 인터페이스를 **자연어 요청 또는 노출된 skill 호출** 중심으로 안내한다. `entry/`·`skills/`의 shell command는 유지보수/디버깅 인터페이스이므로, 사용자가 명시적으로 요청한 경우나 개발자 문서가 아닌 이상 README 같은 public docs에 직접 실행 흐름으로 노출하지 않는다.

개발 시에는 **Claude Code · Codex · Hermes Agent** 세 host의 동작성을 모두 고려한다. 공통 로직은 `memvane/` 도메인에 두고, host별 adapter/hook 차이(Claude/Codex command hook, Hermes Python plugin 및 observer-only `post_tool_call`)가 깨지지 않는지 함께 확인한다.
## 개발 협업 방식과 오케스트레이션

이 절은 프로젝트 개발 작업의 협업 방식이다. 기존 권한·보안·자원 규칙을 완화하지 않으며, 사용자 승인 범위를 넘는 실행은 별도로 확인한다.

### 역할

- 오케스트레이터(주 에이전트)는 작업 범위와 의존성을 정하고 작업마다 워커 agent·모델·effort를 배정한다. 결과의 조율·통합·직접 재현 검증, 필수 저장소 가드 검증, PR·머지·릴리스, 사용자 보고는 오케스트레이터가 직접 책임진다. 단순한 한 파일 수정에 과도한 위임을 만들지 않는다.
- 작성과 리뷰는 오케스트레이터와 다른 모델 계열에 우선 맡기고, 리뷰는 구현자와 다른 계열에 맡긴다. 같은 모델 계열을 제공하는 다른 CLI(예: agy를 통한 Claude 모델)는 다른 계열로 세지 않는다. 다른 계열 후보가 모두 아래 사용량 확인을 통과하지 못해 구현자와 같은 계열이 리뷰하면, 교차 리뷰로 기록하지 않고 그 리뷰만으로 머지 조건의 독립 리뷰를 채웠다고 보지 않는다. 이때는 사유를 사용자에게 알리고 머지를 보류할지 진행할지 묻는다.
- effort는 위험도와 크기로 고른다. 기계적·한정된 작업은 낮게, 구현과 리뷰는 high, xhigh·max는 위험이 비용을 정당화할 때만 쓴다.
- 역할별 모델을 미리 고정하지 않는다. 구현·리뷰·조사마다 위 기준과 아래 사용량 확인, 결과 기록으로 그때 고른다.
- 워커는 사용자가 볼 수 있는 세션(예: Orca 워커 세션)으로 띄운다. 이미 진행 중인 작업은 결과와 변경을 안전하게 회수하고 파일 충돌 없이 정리한다.

### 배정 전 사용량 확인과 대체

- 배정 전마다 후보의 남은 사용량을 확인한다. Codex는 최신 `~/.codex/sessions/**/rollout-*.jsonl`의 `token_count` 이벤트에서 `payload.rate_limits.primary`(값이 있으면 `secondary`도)의 `used_percent`·`resets_at`과 `payload.rate_limits.rate_limit_reached_type`을 본다. 지난 `resets_at`은 창이 초기화된 것이다. 대화형 Codex 세션 안에서는 `/status`로도 확인할 수 있다. agy는 `agy usage`를 본다. 비대화형 잔량 조회 수단이 없는 agent(예: Claude Code)는 로그인·실행 확인을 통과하면 사용량을 `unknown`으로 기록하고 후보로 둔다. 잔량이 확인된 후보를 우선한다.
- 한도에 걸렸거나 남은 여유가 작업을 감당하기 어렵거나, 조회 수단이 있는데 확인에 실패하면(미로그인, 데이터 없음, CLI 실패) 확인을 통과한 다른 계열 후보를 고른다. 샌드박스의 접근 거부로 관측하지 못한 것은 미로그인으로 분류하지 않는다. 그런 후보가 없을 때만 오케스트레이터 자신의 모델을 워커로 쓴다. 사용자가 요청하지 않으면 초기화를 기다리지 않는다. 미로그인·CLI 실패는 사용자에게 알리고 대체 후보로 진행한다.
- 워커가 작업 중 한도에 걸리면 멈추거나 격리하고 상태를 기록한 뒤 같은 규칙으로 다시 배정한다. 같은 작업에 워커 둘을 두지 않는다.
- 배정 기록에 agent, 정확한 모델 ID, effort, 사용량 관측(비율과 초기화 시각 또는 `unknown`), 대체 사유를 남긴다. 배정·진행·리뷰 기록에는 요청한 모델이 아니라 실제로 실행된 모델을 적는다.

### 리뷰 루프

- 리뷰 지적의 심각도는 P0이 가장 높고 P1·P2·P3 순이다. P0·P1은 머지 전에 해소할 결함이다. P2(드문 경계 조건의 결함)와 P3(nit)는 머지를 막지 않는다. 이 표기는 아래 「명령」의 `P2 focused`·`P4` 같은 검증 단계 표기와 별개다.
- 독립 리뷰를 수행하면 리뷰 → 수정 → 재리뷰를 P0·P1이 남지 않을 때까지 반복한다. 승인된 작업 범위 안의 P1은 사용자에게 따로 묻지 않고 고친다.
- 재리뷰는 수정한 부분과 그 수정이 영향을 주는 계약·동작까지 본다. 루프를 끝내려고 심각도를 낮추거나 지적을 빼거나 해결로 표시하지 않는다. P0·P1이 남은 작업을 완료라고 하지 않는다.
- 수정이 승인된 범위·설계를 바꿔야 하거나 같은 종류의 지적이 라운드마다 반복되어 수렴하지 않으면, 범위 축소·설계 전환 선택지를 영향과 함께 사용자에게 올린다.
- P3 중 주석·문서가 코드와 어긋나는 지적은 머지 전에 고친다(동작을 바꾸지 않는 수정). 그 밖의 P2·P3는 영향과 함께 모두 보고하고 후속 목록에 남긴다. 고칠지는 사용자에게 묻고, 답을 받기 전에 조용히 고치거나 기각하지 않는다.
- 확인된 수정, 수행하지 않은 검증, 이후 작업을 구분한다. 다른 리뷰어가 확인할 수 있게 지적과 처리 결과를 보존한다.

### 결과 기록과 다음 배정

- 워커 작업이 끝날 때마다 오케스트레이터는 사용자 요청이나 확인 없이 저장소 밖의 로컬 비공개 기록에 결과를 남긴다. 내장 메모리가 있는 오케스트레이터(예: Claude Code의 auto-memory)는 그 메모리를, 없는 오케스트레이터는 로컬 작업 기록 파일을 쓴다. 공개 저장소의 문서·코드에는 남기지 않는다. 작업 유형·모델·effort별로 결과(채택·재작업), 이후 리뷰가 잡거나 놓친 P0·P1·P2, 재작업 라운드 수, 대략의 시간과 사용량을 남긴다.
- 다음 배정은 그 기록을 참고한다. 선호는 관측된 결과로만 바꾸고, 표본이 작으면 그렇게 적고, 기록이 초기 선택에 고정되지 않게 가끔 다른 후보도 시도한다.

### 위임 범위와 실행

- 각 워커 호출에는 변경 가능한 파일·모듈, 기대 입력·출력, 완료 조건과 금지 범위를 명시한다. 워커는 위임받은 정확한 범위와 저장소 가드·기존 파일시스템·네트워크·보안 승인 안에서만 파일을 수정하거나 명령을 실행한다. 오케스트레이터에게 거부된 접근이나 권한을 워커를 통해 우회하지 않는다.
- 좁은 워커 호출은 서로 다른 파일을 다룰 때만 병행한다. 같은 파일을 동시에 수정하지 않는다. 공용 가드 테스트·백업·해시·실제 모델 작업은 아래 공용 개발 가드와 자원 규칙을 따른다(일반 focused 검사는 최대 3개 동시, 그 밖의 작업은 단독). 같은 호스트에서 guard를 쓰는 리뷰(`--kind review`)는 그 호스트의 guard 검사가 끝난 뒤 순서대로 진행한다. 원격 CI와 guard를 쓰지 않는 원격 모델의 정적 리뷰는 검사와 겹쳐도 된다. 같은 대상에 대한 중복 리뷰, 이미 끝난 기초 리뷰의 반복, 토큰 소진 자체를 목표로 한 호출은 피한다.
- 외부 모델 호출 전 실행 환경이 지원하는 모델과 옵션을 확인하고, 확인되지 않은 모델 이름을 추정하지 않는다. 실제 모델과 실행 결과를 기록하고 `modelUsage`가 제공되면 함께 남긴다. 관측 대기가 끝나거나 응답이 늦어지면 종료로 간주하지 말고 같은 실행의 프로세스·로그·출력과 최근 진행 여부를 확인한다. 정상 진행 중이면 임의의 시간만을 이유로 중단하지 않고 계속 기다린다. 지연이나 오류가 관측되면 원인을 조사해 사용자에게 알리고 실행 제한 연장, 대기 또는 복구 등 확인된 상태에 맞게 조치한다. 실행 제한은 도구나 개발 가드가 실제로 요구할 때만 적용하고, 시작 전 제한과 연장 가능 여부를 확인한다. 실제 종료 뒤에는 기존 상태와 산출물을 확인하고 중복 호출을 피한다. 개발 가드의 자원 제한과 안전한 프로세스 정리 절차는 유지한다.
- 로그인·인증 실패와 샌드박스 DNS·네트워크 관측 실패를 구분한다. 승인된 정상 실행 경로만 사용하고 권한 거부나 개발 가드를 우회하지 않는다. 워커 모델을 쓸 수 없으면 정확한 사유와 대안을 보고하며 사용한 척하지 않는다.
- 외부 모델에는 작업에 필요한 코드와 합성 자료만 전달한다. 비밀·인증 정보·원고·운영 DB 내용은 보내지 않는다. 워커 결과는 그대로 채택하지 않고 코드와 계약을 직접 검토하며, 구체적 지적은 재현한 뒤 최종 코드에 맞는 가드 검사를 수행한다.
- 구현 상태, 검증 근거, 실패한 검사와 그 출력, 남은 차단 항목을 구분해 정직하게 보고한다.
선택된 Laya 위키 검색에서 binding store가 있는 경로는 마지막 완료·게시된 위키 색인을 조회한다. recall은 Selector 또는 순위 선택을 마친 최대 3장이 인용하는 원문의 SHA-256과 길이를 요청 checkout의 허용 raw root 안에서 확인한다. 불일치·부재·검증 불능 카드는 빼고 빈자리는 채우지 않는다. 반환 전에 검색 시점과 동일한 checkout digest와 게시 head를 확인한다. 변경 큐 등록, 위키 생성·갱신과 문서별 원자적 색인 게시는 인덱스/compile owner가 맡는다.

## 명령

로컬 `.development-hold.json`이 true인 동안 일반 검사·백업/해시·모델 작업·운영 활성화를 재개하지 않는다. 해당 보류를 해제하는 사용자 지시가 있어야 재개하며, 실행 허가는 자원 기준이나 소유 프로세스 정리 가드를 우회하는 권한이 아니다. 세션별 승인 기록과 기계 상태는 이 공개 문서 대신 로컬 작업 기록에 남긴다.

테스트·백업·해시 같은 무거운 개발 작업은 사용자 전역 `scripts/development_guard.py` 잠금을 거친다. 무거운 개발 검증(P2 focused, CI가 덮지 않는 P4)은 로컬에 설정된 보조 원격 테스트 호스트에서 우선 실행하고, 릴리스 smoke 계정·상태와 분리해 유지한다(원격 테스트 호스트와 smoke 환경의 호스트명·계정·경로는 로컬 비공개 설정·기록에만 두고 공개 코드·문서에 적지 않는다). 일반 focused 검사(`npm run test:focused`, `--kind test`)는 worktree/에이전트를 합쳐 최대 3개까지 동시에 돈다. 기록 소요(`tests/support/durations.json`)가 900초를 넘는 runner는 같은 guard·최대 3개 동시·파일·모듈 병렬 1에 한도만 1,800초인 `npm run test:focused:long`을 쓴다(`npm run test:affected`도 같은 기준으로 그 runner를 혼자 long으로 돌린다). 큰 도메인은 tier 디렉터리별 runner(`tests/run.test.mjs`와 `tests/run-<그룹>.test.mjs`)로 나눠, runner마다 기록 소요의 2배(시스템 Python 3.9 추정)가 1,800초의 70% 안에 들게 한다. `memvane/learning`은 `run`(unit·integration), `run-scenario`(statemachine·scenario), `run-project`(project), `run-wake`(globalwake), `run-recovery`(globalrecovery) 다섯 runner다. 전체 검사(`npm test`, `--exclusive`)·백업·해시·실제 모델 검사·리뷰·calibration은 단독으로 돌고, 이들이 도는 동안 일반 검사도 시작하지 않는다. 자리가 없으면 exit 75로 거절되며 기다렸다 다시 시도한다. guard는 요청마다 `"guardResult":1`이 붙은 결과 JSON 한 줄을 정확히 한 번 출력한다: 시작 전 거절(잘못된 인자·hold 파일 포함)은 `status:"refused"`, 실행 중 중단은 `status:"stopped"`(`reason`·`settled`·`elapsedSeconds`·`maxSeconds`·`launched`·`recordSaved`·`record`)다. 자식이 guard stdout을 물려받으므로 후손(특히 `settled:false`로 남은 후손)은 결과 줄 뒤에도 쓸 수 있다. 그래서 판정은 마지막 줄이 아니라 마지막 `guardResult` 줄로 한다. `guardResult`는 guard 전용 예약 표지라 이 규칙은 같은 표지를 출력하지 않는 신뢰된 명령에서만 성립하며, 더 강한 보장이 필요하면 결과의 `record` 파일을 읽는다. 자식이 끝난 뒤 필수 기록(체크포인트·활성 레코드) 쓰기가 실패하면 `reason:"record_write_failed"`와 `childExitCode`로 75를 낸다. `--max-seconds` 초과(`wall_time_budget`, 한도에 잘린 관측 포함)만 exit 124로 끝나며 같은 한도로 다시 실행해도 같은 결과이므로 재시도하지 않고 범위를 나누거나 한도를 조정한다. 그 밖의 중단과 거절은 exit 75이고, 그중 그냥 기다렸다 재시도할 것은 `refused`+`development_job_busy`뿐이다. 자식이 직접 75·124로 끝날 수도 있으므로 종료 코드만으로 판정하지 않고 결과 줄의 `status`·`reason`으로 한다. focused 검사는 파일 병렬도 1·모듈 병렬도 1로 고정된다(공유 슬롯 3 × 1 × 1 ≤ 3). 전체 검사의 `test:part1`~`test:part6`은 파일 병렬도 3을 요청하고, 마지막 part는 파일·모듈 병렬도를 모두 1로 직렬 실행한다. `--kind test` exclusive 실행에서 guard가 시작 표본으로 허용하는 총 병렬 상한(거절하지 않음)은 `critical` 또는 `available < 20%`이면 1(`normal`보다 우선), `normal`이면 요청값(≤ 3), `warning`에서 `20% ≤ available < 35%`이면 `min(요청값, 2)`, `warning`에서 `available ≥ 35%`이고 `load_per_cpu ≤ 0.75`이면 요청값(≤ 3), 그 외 `warning`이면 1이다. 도메인 runner(`tests/support/runner.mjs`)는 `runModule` 비동기 `spawn`과 `describe` concurrency를 쓰며, exclusive `--kind test`에서 `파일 > 1`이고 `파일 × min(모듈, 허용 상한) > 허용 상한`이며 허용 상한이 2 이상이면 guard 내부의 비공개 `AF_UNIX` 전역 공유 슬롯 브로커(`MEMVANE_MODULE_SLOT_SOCKET`, `MEMVANE_MODULE_SLOT_BUDGET`)가 모든 파일의 동시 Python 모듈 합을 허용 상한(`≤ 3`)으로 제한한다(긴 도메인 runner가 빈 슬롯을 차지하되 총 상한을 넘지 않으며, Python 종료·확인된 후손 정리·fixture HOME 삭제가 끝난 뒤에만 명시적 `RELEASE`/`ACK`로 슬롯을 반납한다; `SIGKILL`/비정상 단절·파이프 점유 후손·정리 오류·브로커 장애 시 새 grant를 멈추고 실행 중 모듈에 통보하며 guard가 즉시 `OwnedTree`를 정리·정산한다). 중복 `--test-concurrency` 옵션은 거부한다. 브로커가 없으면 정적 `파일 × 모듈 ≤ 허용 상한 ≤ 3` 상한을 적용하며, `model-test`·마지막 part·`test:scale`(`MEMVANE_SCALE_TESTS=1`)·공유 focused·자원 부족 감축은 항상 직렬·상한을 유지한다. 프로세스 수는 내부 자식 프로세스까지 합산(최대 32)한다. 검사·리뷰를 겹치지 않는 규칙은 같은 호스트의 guard 실행에만 적용한다. 보호 장치 자체의 작은 합성 단위 검사(`test:guard-unit`)만 bootstrap 예외다. 실제 프로세스·모델 검증은 OS 관측이 가능한 승인된 일반 호스트에서 가드를 통해 실행한다. 샌드박스의 관측 거부는 명시적으로 보고하고 가드를 끄지 않는다. 런타임 조율은 `docs/runtime-resource-coordination.md`, 보호 장치 기준·체크포인트·샘플링 한계는 `docs/development-resource-safety.md`를 읽는다.

```bash
npm run test:guard-unit                    # 작은 합성 보호 장치 단위 검사만 순차 실행
npm test                                   # guard 단독(--exclusive) 일곱 부분 test:part1~7(소요 기록으로 균등 배분), 각 1,800초, part1~6 파일 병렬 ≤3(표본 기준 1/2/3), 마지막 part 파일·모듈 모두 1
npm run test:focused -- memvane/runtime/tests/run.test.mjs # 같은 guard, 최대 3개 동시, 파일·모듈 병렬 1, 900초
npm run test:focused:long -- memvane/<도메인>/tests/run-<그룹>.test.mjs # 같은 guard, 최대 3개 동시, 파일·모듈 병렬 1, 1,800초(기록 소요 900초 초과 runner)
npm run test:affected -- --plan            # origin/main 대비 변경 파일에서 고른 focused 검사 목록·이유·묶음(실행 안 함)
npm run test:affected                      # 그 묶음을 test:focused / test:focused:long으로 한 번에 하나씩 실행
PATH=/usr/bin:$PATH npm run test:affected  # 같은 선택을 시스템 Python 3.9로
npm run test:affected -- --mode commit     # 작업 트리 대신 HEAD 커밋까지의 변경으로(작업 트리가 HEAD와 같아야 함: 미커밋 변경·HEAD에 없는 경로 없음)
npm run test:scale                         # guard 단독(--exclusive, 900초, 1×1) 대용량 sync-profile-scale(MEMVANE_SCALE_TESTS=1, 3,751카드×7청크 배치 검증)
npm run lint                               # Ruff(Python 3.9) + ESLint(ui/src) 정적 검사
npm run quality                            # 복잡도 기준선(한도 10) + jscpd 중복률(한도 3%) 검사
npm run dev:guard -- --kind backup -- <명령> # 같은 잠금을 단독으로
npm run dev:guard -- --kind hash -- <명령>   # 단독
npm run dev:guard -- --kind model-test -- node --test <실제 모델 시험> # 학습용 자원 제한 유지

bash skills/query/scripts/query.sh <프로젝트> "<질문>"  # 선택된 Laya 경로의 수동 recall
bash skills/update/scripts/update.sh <프로젝트>          # 선택된 MemVane 색인의 full-scan sync wake 큐잉
bash skills/wiki-compile/scripts/wiki-compile.sh <프로젝트> < compact.json  # compact durable summary → wiki_compile.py

# ROOT = 설치된 플러그인 루트(예: 이 버전의 Claude plugin cache 경로). 아래 동작은 --project 없이 실행한다.
python3 -B "$ROOT/entry/setup.py" index-runtime-status                    # Laya embed runtime 상태(read-only)
python3 -B "$ROOT/entry/setup.py" provision-index-runtime --approve-index-runtime-download [--provider-model-file <gguf>]  # 새 머신의 runtime 구성(npm registry·모델 다운로드)
python3 -B "$ROOT/entry/setup.py" gc-index-runtime [--approve-index-runtime-gc]  # 지울 세대 목록 / 승인 시 삭제
```

개발 중에는 변경한 로직과 영향 범위의 focused 검사(P2)를 우선 실행하고(영향 범위는 `npm run test:affected`가 정한다), 무거운 focused 검증(P2)은 로컬에 설정된 보조 원격 테스트 호스트에서 우선 실행하며 릴리스 smoke 계정·상태와 분리한다. 머지 조건은 최종 커밋에 대한 변경 도메인 focused 검사(P2, Python 3.13과 시스템 Python 3.9)의 통과와 필요한 독립 리뷰·후속 조치의 완료다. CI 완료는 머지와 릴리스(태그·GitHub Release·설치)의 조건이 아니다. CI는 머지·릴리스 뒤 그 커밋에서 백그라운드로 확인하고, 실패하면 main에서 바로 후속 수정해 다음 패치로 낸다. 같은 호스트에서 단독 가드를 쓰는 전체 검사 중에는 그 호스트에서 다른 guard 검사·리뷰를 시작하지 않는다. 전체 검사(P4)의 기준은 CI 전체 스위트다(macOS 시스템 Python 3.9 job과 ubuntu job이 part를 병렬 job으로 실행한다). PR CI는 head 커밋 자체가 아니라 그것을 base에 병합한 ref를 checkout하고, 모듈 결과 기록(`MEMVANE_TEST_COMMIT`)에는 head SHA를 남긴다. 보조 원격 테스트 호스트는 실제 모델 검사와 릴리스 smoke에 쓰고, CI가 덮지 않는 조건을 확인할 때만 그곳에서 P4를 돌린다. 이때 로컬 호스트에 진행 중인 검사·리뷰가 없으면 part를 두 호스트에 나눠 동시에 돌릴 수 있다(단독 잠금은 호스트마다 따로이며, 로컬이 part를 맡는 동안 로컬에서 다른 검사·리뷰를 시작하지 않는다). 같은 호스트에서 part를 동시에 돌리지 않는다. 코드가 확정되면 PR을 올려 CI를 독립 리뷰와 동시에 시작한다.
`npm run test:affected`(`scripts/affected_tests.mjs`)는 `--base`(기본 `origin/main`)와 HEAD의 merge-base에서 바뀐 파일로 검사를 고른다. 기본 `--mode worktree`는 작업 트리와 untracked 파일까지 비교하고(`--no-untracked`로 뺀다), `--mode commit`은 HEAD까지만 비교하되 스캔과 실행은 작업 트리를 읽으므로, 커밋되지 않은 tracked 변경이나 HEAD에 없는 경로(untracked·ignored 파일, tracked 파일 없는 디렉터리)가 디스크에 있으면 plan과 실행 모두 거절한다(exit 2). 허용하는 것은 검사가 읽지 않는 위치뿐이다: 루트의 `.git`·`node_modules`·`.ruff_cache`·`.pytest_cache`·`.memvane`·`.auto-context`·`.orca`, `ui/node_modules`, tracked Python 파일과 같은 디렉터리의 `__pycache__`. 실행 모드는 단계마다, 그리고 guard가 바빠 기다린 뒤 다시 시도하기 전에 작업 트리가 여전히 같은 HEAD인지 다시 확인하고 아니면 exit 2로 멈춘다. `--files`와 `--mode commit`은 함께 쓰지 않는다. 최종 커밋의 P2 근거는 깨끗한 트리에서 `--mode commit`으로 남기고, plan 첫 줄에 base·merge-base·head SHA와 입력 모드가 찍힌다.
전체 선택은 `FULL_RULES`의 규칙(하위 공용 계층 `memvane/kernel`·`memvane/settings`, 디스패처 표 `entry/run.py`·`hooks/`, 시험 harness `tests/support/`·`tests/structure/` 규칙 파일·`scripts/development_guard.py`·`scripts/test_part.mjs`, `package.json`·plugin manifest·루트와 `memvane/` 패키지 `__init__.py`·CI의 `.github/workflows/`; 이 경로들의 `.md` 문서와 `tests/support/`의 시험 파일은 해당하지 않는다), context-map에 없는 `memvane/` 경로와 분류되지 않는 경로, 스캐너가 파싱하지 못한 소스, 어떤 선택된 시험도 닿거나 부르지 않는 변경 파일에서만 일어나고, plan은 `full: <파일> — <규칙>`으로 그 이유를 적는다. 그 밖의 변경은 제품 그래프와 시험 단위로 좁힌다. 제품 그래프의 노드는 제품 파일(`memvane/`의 시험 밖·`entry/`·`hooks/`·`hermes_adapter/`·`skills/`, `locks/`는 provider, `ui/`는 ui)과 `entry/run.py` TARGETS의 명령(`cmd:<이름>`)이다. 명령은 그 대상 함수가 닿는 참조(모듈의 import 시점 코드, 그 함수, 함수가 부르는 같은 모듈 정의)로 이어지고, import·`memvane` 모듈 경로가 간선이다(모듈 경로는 그 모듈과 상위 패키지들의 `__init__.py`에 닿는다. 참조는 `scripts/affected_refs.py`: 모든 깊이의 import, `patch`·`import_module` 문자열, `Path` 나눗셈·`join` 인자·`with_name`으로 만든 경로, 상대 경로 조각, `memvane/` 밖 파일이 부르는 루트 파일 이름; 스크립트의 줄 단위 주석은 참조가 아니다). `entry/run.py`를 실행하는 파일(경로를 부르거나 `entry_argv`·`HostBundle.entry`를 호출)은 그 문자열이 부르는 명령에, 명령을 부르지 않거나 계산된 명령을 넘기면 모든 명령에 닿는다. `memvane/` Python은 프로세스를 띄우고 그 결과를 받는 범위(subprocess·`os.exec*`·runpy 등)와 그 범위가 이름으로 부르는 모듈 상수에서만 다른 진입점을 실행한다. 제품 코드에서 argv를 그 자리에 써 두지 않고 `entry/run.py`를 띄우는 범위가 명령을 하나도 부르지 않으면 모든 명령에 닿는다. 출력을 DEVNULL로 보내고 새 세션으로 떼어 놓는 `Popen`과 그 밖의 경로 언급은 기록(설치하는 hook 명령 등)이라 그 경로 자체가 바뀔 때만 센다. 다른 모듈이 만든 argv는 `entry_argv`·`HostBundle.entry`를 거칠 때만 따라가고, 나머지는 제품 변경 plan의 note가 밝히며 머지 뒤 CI 전체 검사가 덮는다. import는 호출만 보고 판정한다: `importlib.import_module`·`__import__`(별칭·`name=` 키워드 포함)와 JavaScript `import()`·`require()`의 인자가 호출 지점의 문자열 리터럴이 아니면 미해석이고, 같은 언어의 제품 변경에서 그 호출을 담은 시험과 그 파일을 직접 import·참조하거나 그 파일이 대상인 명령을 실행하는 시험만 고른다. `entry/run.py`의 TARGETS import는 명령 노드가 나타내고 그 파일 변경은 전체다.
시험 단위는 도메인 runner(`memvane/` 아래 `tests/run.test.mjs` 또는 `tests/run-<그룹>.test.mjs`)의 Python 모듈 하나와 standalone 시험 파일 하나(전체 스위트처럼 Node 기본 탐색으로 찾고, 이름이 `run.test.mjs`여도 runner가 아니면 standalone이다)이고, 각 단위의 helper 참조 폐포가 바뀐 파일을 담거나, 영향받은 명령을 실행하거나, 영향받은 노드에 닿거나, 바뀐 경로(파일·디렉터리·상대 조각·루트 파일)를 부르면 고른다. runner는 고른 모듈만 실행한다(`MEMVANE_TEST_MODULES`). `memvane/<도메인>/tests/` 아래 변경(`.txt`·JSON fixture 포함) 중 도메인의 어떤 모듈도 닿지 않는 것은 그 도메인의 모든 모듈을 돌린다. 폐포에서 빠지는 공용 helper는 전체 스위트를 찾는 harness(`tests/support/runner.mjs`·`parts.mjs`, guard, `scripts/test_part.mjs`)뿐이다. 저장소 guard는 각자 읽는 경로로 고른다: `static`은 `.memvane/` 밖 전부, `doc-links`는 문서와 삭제, `test-timing`은 문서 디렉터리 밖 `.py`·`.mjs`·`.js`·`.sh`·`.json`, 이름 guard는 시험·`docs/plans/` 밖, `release-smoke`는 `.memvane/` 밖 텍스트 파일, `learning-state`는 시험 디렉터리 밖 `.py`·`.mjs`, `manual-skills`는 루트 문서·`skills/`·`docs/dev/contexts/`, `oss-launch-readiness`는 루트 문서·`.github/`, runner나 시험 파일의 삭제·runner 변경은 `affected-tests`·`test-parts`·`static`이다. context와 runner가 어긋나면 plan을 거절한다. guard나 `tests/guard/`가 바뀌면 `npm run test:guard-unit` 단계가 붙는다. 실행 모드는 `tests/support/durations.json` 기준으로 고른 모듈의 소요를 합해 여러 파일을 900초의 80% 안으로 묶어 `test:focused`로, 900초를 넘는 파일은 혼자 `test:focused:long`으로 돌린다. 같은 도메인의 분할 runner는 별도 실행으로 둔다. standalone 파일은 기록이 없어 균등 추정(`REST_SECONDS`/개수)이라 실제 소요와 다를 수 있다. 묶음은 하나씩 돌고, 상속된 `MEMVANE_TEST_PART`·scale·slot·병렬 변수를 지운 환경에서 실행하며, guard 결과 `passed`·신호 없는 종료 코드 0·고른 모든 Python 모듈의 pass 기록이 모두 있어야 통과다. guard가 `passed`를 남긴 뒤 npm이 0이 아닌 코드나 신호로 끝나면 그 단계는 실패다. `refused`+`development_job_busy`만 기다렸다 다시 시도하고, 그 밖의 종료는 첫 실패 단계의 종료 코드(75·124·자식 코드)를 그대로 낸다.
일반 모의·회귀·통합 검사(`--kind test`, CI 포함), 원격 리뷰(`--kind review`), 해시·스테이징(`--kind hash`)은 학습용 OS 압력·CPU/RSS·headroom·swap·load 제한을 적용하지 않는다. 전역 단독 실행, 위의 파일 병렬도, 유한 timeout, 프로세스 수와 소유 식별·정리는 유지한다. 실제 모델을 로딩/학습하는 개발 검사(`--kind model-test`)와 백업(`--kind backup`)은 자원 제한을 유지한다. 명시적 calibration envelope도 항상 자원 검사를 유지한다. 제품 런타임의 학습 admission은 이 구분과 무관하게 그대로 적용된다.
테스트/설치를 격리 검증할 때 쓰는 env 가드 (테스트 코드가 이걸로 부작용을 막는다):
- `QMD_SETUP_GUARD_FIXTURE=1` — `npm test`가 켜는 테스트 전용 스위치(`QMD_SANDBOX`와 같은 자리에서 읽힌다). 켜져 있으면 runtime wake를 시작하지 않고, 실제 계정 홈의 Laya embed runtime을 읽거나 쓰지 않는다. 운영 hook에서는 설정하지 말 것.
- `QMD_FORCE_DEAD_PIDS=<pid>[,<pid>…]` — 고아 `*.claimed.*` 회수 테스트 전용. `_is_pid_alive`가 **목록에 정확히 일치하는 pid만** 죽은 것으로 취급한다(전체 무력화가 아니다 — 그래야 실환경에 새도 피해가 그 pid로 한정된다). 테스트가 "확실히 죽은 pid"를 구하려고 방금 종료한 자식의 pid를 쓰면 바쁜 머신에서 재할당되어 flaky해지므로, 가정 대신 이 주입을 쓴다. **실환경에서 절대 설정하지 말 것** — 살아 있는 워커를 죽은 것으로 판정해 진행 중인 배치를 회수하면 같은 잡이 두 번 처리되어 유료 호출이 이중 과금된다
- `QMD_SANDBOX` / `GEMINI_SANDBOX` / `--sandbox` — 디스패처·코어 즉시 무출력 종료

테스트 작성 시 주의: **새 벽시계 단정 전에 "그 회귀를 개수·상태로 표현할 수 있는가"를 먼저 묻는다** — 대개 가능하고 그러면 부하와 무관해진다(예산이 곱해지면 프로브·질의 **개수**가 늘고, 30초 대기는 하네스 timeout이 `res.signal`을 남기고, 백그라운드로 넘겼어야 할 일을 기다렸으면 완료 **마커가 존재**한다). 실측으로 `notEqual(status, 0)`이 공허하게 통과하던 자리가 있었다 — `spawnSync`는 timeout 시 `status: null`·`signal: 'SIGTERM'`을 주므로 버그가 있는 세계에서도 통과했고 벽시계가 유일한 검출자였다. **폴링 대기에 `execFileSync('sleep', …)`를 쓰지 말 것** — 폴 1회당 프로세스 스폰이라 부하가 곧 폴링 비용이고, 관측된 간헐 실패가 전부 이 형태에서 났다. `waitUntil`(동기) / `waitUntilAsync`(자식 프로세스를 다루는 테스트 — 동기 sleep은 SIGCHLD 수확을 막아 좀비를 "살아 있음"으로 읽는다)를 쓴다. **테스트가 제품 데이터를 건드리면 안 된다** — 이벤트 로그는 검증된 install state root(0700, symlink 없는 경로)에만 쓰므로, 테스트는 임시 HOME과 fixture state root(`realpath`로 푼 임시 디렉터리)를 쓰고 소유자의 라이브 로그에 닿지 않는다. 테스트 작성 시 주의: `execFileSync`는 반드시 `encoding:'utf8'`을 줄 것 (없으면 Buffer 반환 → `.trim()` 에러). 병렬 실행에서 `__pycache__`가 spurious 실패를 유발할 수 있어 `.gitignore` 처리돼 있다. **node 테스트 프로세스 안에 http 서버를 띄워 훅에 응답시키려 하지 말 것** — `execFileSync`가 자기 event loop를 막아 서버가 요청을 처리하지 못한다. stub 서버가 필요하면 Python driver(스레드 서버 + subprocess)에서 띄운다.
**테스트가 제품 데이터를 건드리면 안 된다** — 이벤트 로그는 검증된 install state root(0700, symlink 없는 경로)에만 쓰므로, 테스트는 임시 HOME과 fixture state root(`realpath`로 푼 임시 디렉터리)를 쓰고 소유자의 라이브 로그에 닿지 않는다. 테스트 작성 시 주의: `execFileSync`는 반드시 `encoding:'utf8'`을 줄 것 (없으면 Buffer 반환 → `.trim()` 에러). 병렬 실행에서 `__pycache__`가 spurious 실패를 유발할 수 있어 `.gitignore` 처리돼 있다.
## 아키텍처 (큰 그림)

**도메인 구조: 플랫폼 무관 기능은 `memvane/`에, host별 진입은 얇은 adapter에 둔다.** 인덱스·임베딩 런타임은 resident service가 소유한다.

```
memvane/   ← 도메인별 구현과 공통 kernel
entry/     ← 프로세스 진입점
hooks/     ← Claude/Codex/Gemini run-hook 디스패처 + hooks.json/hooks-codex.json. route 분류 후 선택된 route만 코어로 패스스루
hermes_adapter/ ← Hermes Agent plugin hook adapter(pre_llm_call/on_session_start/pre_tool_call/post_tool_call) → memvane으로 패스스루
```

편집 후 자동 인덱싱: 선택된 route의 PostToolUse `index` action이 Laya full-scan sync owner를 깨운다(`host_response.py`). 성공한 agent Bash(`file-change-event`)도 같은 full-scan wake를 낸다. 실제 인덱싱은 hook 밖의 durable worker가 한다.

host route의 분류·실패 동작은 `memvane/host/README.md`를 읽는다.

영속 파일·디렉터리 identity는 canonical 경로와 inode 및 기록된 내용·metadata 필드로 대조한다. macOS APFS의 `st_dev`는 부팅마다 달라질 수 있어 프로세스 간 대조에서 제외한다. 저장된 dev 값·endpoint ID·manifest 바이트와 SHA·scopeId seed는 유지한다. 서로 다른 부팅에 봉인된 두 reader endpoint record의 `*_node`(project·state·저장소)도 inode로 대조한다(`journal_reader.records_agree`의 선택 검증과 reader lease journal 이미지 대조). 같은 프로세스의 fd/path·전후 관측은 dev도 대조하고, 원문 탐색의 장치 경계는 열린 root fd의 현재 dev를 기준으로 한다.
- **쓰기 반환값을 확인할지 말지는 "조용한 실패가 무엇을 잃는가"로 가른다.** 전부 확인하는 것은 과하고(노이즈이며 기존 판단을 뒤집는다) 전부 무시하는 것은 이 저장소에서 네 번 반복된 버그 클래스다. 기준 셋:
  1. **확인한다 — 작업이 유실되거나 상태가 오염되는 경로.** 검수 게시의 `publish_card` 결과(`published`가 아니면 verify 행을 끝내지 않는다. 판정은 행에 남아 재시도가 다시 과금하지 않고 게시만 한다. 무시하면 유료 검수 1회를 쓰고 카드가 `generated`로 남아 영구 비가시), 첫 카드 게시(`review_queue.publish_first_card`: `review` 행 기록이 실패하면 게시하지 않는다), dedup 병합의 keeper 이름표 이전(`transfer_labels`: keeper 게시가 실패하면 지울 카드를 지우지 않는다. 이름표 없이 지우면 그 원문 변경이 지운 카드를 다시 만든다).
  2. **확인한다 — 거짓 성공 보고.** 그 쓰기가 연산의 **유일한 효과**일 때. 원장 행 하나가 전부인 기록 연산은 실패하면 아무 일도 안 했는데 성공을 출력하게 된다.
  3. **무시한다 — 실패 방향이 안전하고 다음 회차가 재시도하는 경로.** 판정이 읽지 않는 로그 행(`audit_log(...).append`: 실패하면 `False`만 돌려준다), 단계마다 따로 커밋하는 원장 보존 정리(worker의 `_retention_pass`: 남은 행은 다음 회차가 지운다), 원자적 쓰기라 원본이 온전하고 손해가 재처리뿐인 `write_state_atomic` 계열(스냅샷·커서). **`write_state_atomic`은 애초에 반환값이 없고 실패를 예외로 던진다** — "삼킨 반환값"이 아니다. 커서 미전진이 원장 중복을 만들지 않는 이유는 커서가 아니라 `wiki_lifecycle.run`이 카드마다 다시 하는 상태 검사다(삭제(코드상 retire)된 카드는 이미 없어 건너뛴다. 같은 source hash의 refresh는 refresh 기록이 저장된 뒤 `REFRESH_RETRY_SECONDS`(7일) 동안 `_recently_refreshed`가 다시 넣지 않는다. 그 기록은 커서와 같은 파일에 쓰이므로 쓰기가 실패하면 다음 run이 같은 refresh를 다시 고른다. 같은 revision의 행이 큐에 남아 있으면 `wiki_compile_enqueue._append_unqueued`가 새 행을 넣지 않고 compile wake만 내며, 그 행이 이미 소비됐으면 한 번 더 넣는다).
  각 호출부에 **분류 근거를 한 줄 주석으로** 남긴다 — 다음 사람이 이 판단을 다시 하지 않게, 그리고 "전부 고쳐라" 스윕이 3번 항목을 건드리지 않게.
- **영속 원장으로 판정하는 코드는 고치기 전에 상태 조합표를 먼저 쓴다.** 대상은 세 가지다. 첫째, `.memvane/compile/wiki-pipeline.sqlite3` 원장(큐 행·`card_generations`·`suppressions`·`publish_txns`·`backfill_checkpoints`)과 카드 frontmatter를 읽고 생성·삭제·재개를 정하는 코드다. 둘째, 중단 뒤 재개 경로다. 셋째, 새 버전이 업그레이드 때 이전 출시 버전이 남긴 state를 처음 읽는 경로다.
  - 하위 호환은 기본으로 두지 않는다. 새 버전은 활성화 때 이전 state와 설정을 사용자 승인 없이 새 의미로 전환하거나 재구축하며, 이전 번들과 같은 설치에서 함께 실행되는 경우는 지원하지 않는다(업그레이드 안내로만 알린다). 호환 장치는 데이터 유실·유료 재과금·보안 문제를 막아야 할 때만 두고, 그 사유를 설계 문서에 적는다.
  - 위키 카드는 기계 전용이다. 사람은 카드를 편집하지 않는다. 새 설계와 리뷰는 사람 편집 보존을 계약으로 두지 않고, 카드 바이트가 기대와 다르면 재생성 또는 삭제 대상으로 본다. 기존 코드의 편집 보존 경로(dedup의 편집 카드 우선 보존, 게시·복구의 밀려난 바이트 보존, 검수의 `changed_before_verify`·`changed_during_verify`, 삭제의 외부 편집 롤백 등)는 그대로 동작하며 새 설계가 지킬 계약이 아니다.
  - 축: 대상 세대의 이력(`created`·`updated`·삭제·dedup 병합·원문 삭제·보존 정리 전후), 각 영속 쓰기 사이의 중단 지점, 같은 초에 쓰인 같은 바이트의 행, 재부팅에 따른 `st_dev` 변화, 행을 쓴 버전(현재, 업그레이드 입력을 만든 직전 출시 태그).
  - 칸마다 기대 결과(생성·보류·재개·삭제)와 유료 호출 수를 적는다. 같은 입력으로 다음 pass에서도 계속 보류되는 칸은 두지 않는다. 사람이 지운 카드는 그 원문이 다시 바뀌면 다시 만들어진다. 카드를 없애려면 원문을 지운다(기계 생성 카드는 `retired-wiki/`에 보관본을 남기고 삭제된다). 검수의 부정 판정은 카드를 지우지 않는다(전 호스트 지원 시 2회 연속 부정은 `status: discarded`로 전환하며 원문 변경·수동 재컴파일로 부활한다).
  - 표는 작업 계획이나 진행 기록에 둔다. 각 칸은 개수·상태로 단정하는 회귀 시험이 되고, 시험 입력은 실제 writer(업그레이드 입력은 그 출시 태그의 writer)가 쓴 행이다. 판정 경로에 손으로 만든 행을 넣지 않는다.
- **호출부·영향 범위는 CodeGraphContext로 조회한다(설치된 환경에서).** 추측이나 `rg` 한 번으로 "호출부 없음"을 결론내지 않는다.
  - 시작 전: `list_indexed_repositories`로 작업 중인 정확한 경로(저장소 또는 worktree)가 인덱싱됐는지 보고, 없으면 `codegraphcontext index <경로>`. 같은 경로의 `codegraphcontext watch`가 이미 도는지 `ps`로 보고 없을 때만 띄운다. 띄운 watcher는 작업이 끝나면 직접 멈춘다.
  - 함수·클래스·시그니처를 바꿀 때는 기호마다 `find_callers`/`find_all_callers`, 모듈을 바꾸거나 옮길 때는 `find_importers`를 `repo_path`를 지정해 돌린다. 결과는 제품 호출부와 테스트 호출부로 나눠 계획·진행 기록에 적고 각 호출부를 변경과 대조한다.
  - 영속 데이터(원장·DB 행·큐·카드 frontmatter·intent)는 writer와 reader를 전부 나열한다. 업그레이드 입력을 만든 출시 태그의 writer도 포함한다.
  - 그래프는 편집보다 늦다. 큰 변경을 커밋한 뒤에는 `codegraphcontext update <경로>`로 갱신하고, 새로 만든 기호는 `rg`로 보완한다.
  - 리뷰에서도 변경이 영향을 주는 호출부·writer를 이름으로 적는다. 문서만 바꾸는 작업과 외부 호출부 없는 한 함수 안의 사소한 변경은 생략한다.
## 운영상 함정 (디버깅 시 참고)

- **python 하한은 3.9다 — 새 Python 모듈에 PEP 604(`X | None`) annotation을 쓰면 `from __future__ import annotations`를 함께 넣어라.** 훅은 `bare python3`을 실행하고(`hooks/run-hook`) macOS는 `/usr/bin/python3`으로 3.9를 탑재한다. annotation은 정의 시점에 평가되므로 future import가 없으면 **모듈 import 자체가 TypeError로 죽어** 훅이 exit 1(host의 "hook failed")이 되고 플러그인이 통째로 무동작한다. 이 클래스는 개발 머신 python이 3.10+면 **전혀 보이지 않는다** — 실측으로 시스템 python 3.9에서 764개 중 365개가 실패하는 동안 3.13에서는 0 실패였다. 이 클래스를 잡는 전용 테스트는 없으므로 리뷰에서 확인하고, `match`/`except*`처럼 future import로 구제되지 않는 3.10+ 전용 구문도 쓰지 않는다. 시스템 python으로 `npm test`를 돌리면 남는 실패는 제품 결함이 아니라 환경 산물이다: PyYAML 대조 테스트(시스템 python에 PyYAML 부재 — 테스트가 가용성을 의도적으로 단정한다).
- **`queryTimeout`(기본 **5초**)의 정의는 `memvane/settings/config.py`의 `DEFAULT_CONFIG["queryTimeout"]` 하나다.** `memvane/learning/context_learning/selection_read.py`가 학습 선택 읽기의 deadline으로 쓴다(0.2~30초 클램프). hook 프로세스 전체 deadline은 `memvane/kernel/hook_budget.py`가 정한다(기본 18초, `QMD_HOOK_TOTAL_SECONDS`로 2~20초). **"3초 예산"을 기본값이나 판정 기준으로 인용하지 말 것** — 근거 없는 수치다. 상세는 `docs/settings.md`의 "blocking 훅의 시간 예산".
- **macOS 시스템 python 3.9의 Apple libsqlite3는 `-wal`·`-shm` 없이 남은 WAL 헤더 DB를 `?mode=ro`로 열지 못한다.** Homebrew python이 닫은 DB를 hook이 읽는 경로가 여기에 걸린다. 기존 DB를 읽기 전용으로 여는 코드는 `errors._query_only_uri`(darwin + 3.9에서 `mode=rw`와 `PRAGMA query_only`)를 쓴다. 새 읽기 경로에 `?mode=ro`를 직접 쓰지 말 것.
- **빈 출력은 정상 동작일 수 있다.** 미온보딩 프로젝트(`legacy` route)·sandbox·결과 0건은 모두 의도적으로 무출력 종료한다. 빈 출력 ≠ 버그. 선택된 route의 모든 hook 호출은 설치 이벤트 로그 `<install state root>/events.jsonl`에 한 줄을 남긴다(`memvane/diagnostics/event_log.py`, `host_response._event_scope`). recall 줄은 `outcome`(`served`/`empty`/`refused`), 최종 `reason`(`selected`/`no_results_after_filter`/`no_candidates`/refusal code), 경로상의 진단 `notes`(`laya_vector_*`·`laya_selector_*`·`laya_recall_proof_retry` 등), 실제 주입한 카드 `cards[{path, sha}]`, `selection_fallback`·`vector_fallback`·`degraded`(`worktree`·`reader_endpoint`·`preview`)를 담고(schema3 reader recall은 `store_format`·`reader_endpoint`도 담는다), 프롬프트는 `{sha256, chars}`로만 남긴다. 설치 단위 파일이라 `install`·`session` 필드로 귀속된다. 쓰기는 best-effort라 hook을 실패시키지 않고 stdout(모델 컨텍스트)엔 나가지 않는다. 읽기는 `memvane:logs` 스킬(`skills/logs/scripts/logs.py`)로 한다.
