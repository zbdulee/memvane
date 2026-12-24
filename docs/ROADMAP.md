# MemVane 로드맵


열린 항목의 단일 목록이다. 끝난 항목은 지우고 「출시됨」 표에 한 줄만 남긴다.

## 읽는 법

- **우선순위.** 대형 프로젝트의 recall 정확성 → 업데이트 신뢰성 → 학습 → 정리 순이다.
- **릴리스 번호.** `1.0.x` 패치는 [1.x 불변 목록](dev/contexts/release.md)과 사용자 승인 흐름을 바꾸지 않는 변경이다. 기본값과 동작의 변경을 포함한다. `1.1`은 설계 문서와 독립 리뷰가 먼저 필요한 변경을 담는다. 둘 다 불변 목록을 바꾸지 않는다.
- **불변.** `없음`은 영속 기록·lock·wake kind·settings 키를 건드리지 않는다. `확인`은 설계 단계에서 저촉 여부를 먼저 판정한다. `저촉`은 2.0 항목이다.
- **임베딩 규칙.** 정체성(모델 GGUF·tokenizer·chunker·차원·pooling·정규화·최대 토큰 길이)이 바뀌면 재빌드한다. 실행 방식만 바뀌면 sync owner가 `provider-reattest.json`으로 재봉인한다.
- **버전 혼재.** 하위 호환은 기본으로 두지 않는다. 같은 설치에서 이전 번들과 함께 실행하는 상태는 지원하지 않고 업그레이드 안내로 알린다. 호환 장치는 데이터 유실·유료 재과금·보안 문제를 막아야 할 때만 두고, 이유와 적용 범위를 설계 문서에 적는다.
- **크기.** S = 1~2일, M = 3~5일, L = 1주 이상이거나 설계 문서와 독립 리뷰가 먼저 필요하다.
- **합격.** 항목마다 live에서 재는 기준을 적는다. 출처는 설치 이벤트 로그(`memvane:logs`), store 읽기 전용 질의, 프로세스 목록이다. 기준 프로젝트는 카나리(qmd-auto-context)와 service-engineering(카드 3,751, vector 18,412)이다.
- **hook 지연 목표.** selector를 뺀 recall은 p50 0.7초·p95 1.2초, selector를 포함하면 p50 1.5초·p95 2.5초, 대형 프로젝트(카드 1,000장 초과)는 selector 포함 p50 2.0초·p95 3.0초다. semantic 단계를 포함한 값이다. 닿지 않는 구간은 실측으로 가능한 값을 보고하고 다시 정한다.
- **검증 방식.** 병합 조건은 최종 커밋의 변경 도메인 focused 시험(Python 3.13과 시스템 Python 3.9)과 필요한 독립 리뷰다. 릴리스 PR은 정적 검사(P1)와 실제 모델 검사(P5)도 병합 전에 통과한다(`docs/release.md`). PR CI(macOS·시스템 Python 3.9 포함)는 독립 리뷰와 동시에 시작해 base에 합친 ref에서 돌고, 출시 커밋의 CI(P3·P4)는 병합·출시 뒤 백그라운드로 확인하며, 실패하면 다음 패치로 고친다. 출시 뒤에는 별도 기계의 테스트 계정에서 도는 smoke와 기존 설치의 SLO 확인이 백그라운드로 돈다(`docs/release.md`). 출시 뒤 항목은 병합과 출시를 막지 않는다.
- **모양 제약.** 새 lock·journal record·wake kind·hook action·settings 키·compile 큐 dedup 키는 사용자 결정 사항이다.

## 출시됨

| 버전 | 내용 |
|---|---|
| 1.0.1 | 학습 runtime 활성화 명령, resident 재시도 예산, 원문 불일치 카드의 trust 해제, view 행 GC, Linux CI, hook import 지연 |
| 1.0.2 | 첫 lexical 세대에서 초기 빌드 ready, `progress` outcome, build-status 진행 표시, 호스트 업데이트 백그라운드 인계 |
| 1.0.3 | 임베딩 worker Metal GPU, 재빌드 없는 재봉인, 경량 학습 runtime 활성화, 옛 번들 선점 |
| 1.0.4 | 모든 provider 경로의 재봉인 인정, provider 부재 시 lexical recall |
| 1.0.5 | provider API 인자 불일치 수정 |
| 1.0.6 | vector fill 처리량(cursor 유지, ingest pass 예산, capture·plan 재사용, fill batch), 단계별 시간 이벤트 |
| 1.0.7 | 학습 기본 켜짐(`local-auto-apply`, 기존 settings 키로 끈다) |
| 1.0.8 | vector 세대 단일 게시, recall 단계 계측과 semantic 상한, 재봉인 쌍별 기록(`provider-reattest-pairs.json`), 정체성 manifest의 템플릿·context 여유, 업데이트 인계 마무리, provider smoke 게이트, pending 증명과 selector 유지보수 분리 |
| 1.0.9 | 학습 유지보수의 서비스 연결(heal→warm→프로필), recall 세대 검증 재사용, 학습 capture의 hook 밖 실행 |
| 1.0.10 | macOS Accelerate 기반 semantic 점수 계산(대형 프로젝트 semantic recall, `MEMVANE_VECTOR_ACCEL=off`) |
| 1.0.11 | 학습 포인터 `schema_version`, 학습 서비스 시작 실패 분류와 지연 재시도, `skipPaths` 원문의 최신성 비교 제외, 옛 세션 재시작 안내 |
| 1.0.12 | 학습 기동·warm 시간 예산 분리, 학습 요청 재예약 |
| 1.0.13 | 학습 프로필의 프로젝트 settings(0644) 읽기 |
| 1.0.14 | 미활성 학습 namespace의 adapter 경로 재연결 |
| 1.0.15 | 중단된 기본 학습 등록의 복구, 옛 설치 compile 작업의 예산 소비 차단, 진척 있는 compile pass의 재시도 한도 제외 |
| 1.0.16 | 기본 학습 프로필의 업데이트 후 자동 재승인(MemVane 자기 marketplace 항목만 결속) |
| 1.0.17 | 자동 재승인의 설치 manifest(0644) 읽기 |
| 1.0.18 | 편집 시 recall 주입(Claude·Codex PostToolUse), 편집 학습 사례 수집, prompt 학습 사례 폐기 |
| 1.0.19 | selector 지연(질의·카드 조각 쌍, 후보 10장, 프롬프트 selector 예산 3초), host plugin 목록 기록(selector 유지보수만 느린 CLI를 기다림) |
| 1.0.20 | 호스트 간 자동 재승인의 출처 비교(두 host 모두 공식 MemVane repo) |
| 1.0.21 | teacher 기본 묶음(세션 호스트의 최저가 모델이 카드만 보고 편집 사례 정답 작성, 격리 실행, 기존 local-only 설치 자동 전환, 운영 중 순차 평가 승격, 끄기는 setup `teacher-off`) |
| 1.0.22 | teacher 학습 정지·유실 수정(응답 보관, 업데이트 뒤 후보 승계·옛 승인 cycle 닫기, 판정 후보 닫기, 100건 전 학습 안 함, 최근 사례 우선), 수집 상한·유입·미룸 사유·semantic 시간 기록, 검색 필요 신호 기록 |
| 1.0.23 | teacher 후속 2(평가 중단·일시 자원 실패가 후보를 막지 않음), 준비 lock 경합의 짧은 재시도, 기본 teacher 사례 1,800행 순환 보존, 검색 필요 신호 탐침의 개수 전용 읽기, 학습 일일 관측 줄 |
| 1.0.24 | 연결 worktree 편집의 학습 사례 수집(main 세션과 worktree 세션), trainer 실패 자리와 거절한 검사 기록, busy 재시도 하한·유지보수 미완 사유 |
| 1.1.0 | 재부팅 내성(장치 번호 비교 제거), sync의 main 게시와 연결 view 대기 분리, SLO 요약, 긴 프롬프트 4조각과 세션 기주입 카드 제외, vector arena(대형 프로젝트 semantic 읽기), hook 고정비 축소, selector 정체성 재사용, 학습 상태 기계와 승격 규칙·재시도 상한, 학습 모델 되돌리기, 번들 없음 종료와 state 정리, 모듈 단위 검사 러너와 macOS CI, 출시 smoke 도구 |
| 1.1.1 | 설치별 provider 증명 실패 분류와 재시도, 1시간 뒤 재증명, provider 기동 실패 시 lexical recall, 부분 vector 검색, 같은 원문의 compile·pending 검수 중복 제거 |
| 1.1.2 | 구조적 식별자 단독 어휘 검색, resident 증명 EIO 훅 보호·냉기동·반복 adopt 진단 정리, discovery lock 경합 grant 건너뛰기와 번들 조회 재시도, 예약 실패 롤백·고아 hold 회수·hold 스캔 상한(첫 카드 게시 정체 복구), 출시 smoke 도구와 shim 예열 보강 |
| 1.1.4 | 위키 파이프라인 v2(`stateFormat` 2, `~/.local/state/memvane/v2` 0700 생성·넓은 권한 복구), 훅 경량화(`edit-inbox.jsonl` 단일 append·discovery 중복 스킵), 단일 SQLite 원장(`.memvane/compile/wiki-pipeline.sqlite3`·큐/검수/게시/억제/쿨다운/dedup/생성 이력/보존 정리), 단일 교환 게시·행 단위 복구·교환 미지원 파일시스템 보호, tombstone 제거와 dedup 이름표 이전, 1.x 일회성 마이그레이션, `entry/run.py wiki-ledger` 조회 CLI |
| 1.1.5 | 학습·색인 경합 및 sync owner 점유 계측, 연결 worktree view 대기 분리, recall 지시문 문장 필터링(표지어·코드 펜스 보호), ingest delta와 `source_fingerprints` 재사용, `checkout_view.py`·`shared.py` 분해, 학습 안정화 4종(이중 고장 되돌리기·손상 기본 모델·재시도 계수 영속과 진척·실측 trainer peak 승인과 유휴 모델 해제) |
| 1.1.6 | 로컬 웹 대시보드(UI) Phase 1(좌측 프로젝트·worktree 트리, Overview, Wiki Browser·원문 대조·SafeMarkdown, Recall 인스펙터·무오염 4단계 Query Playground, Runtime·Learning 모니터, opt-in SessionStart 자동 오픈, `memvane:ui` 스킬 및 온디맨드 보안 싱글톤 서버, `diagnostics`·`recall`·`learning`·`resident`·`wiki/pipeline` read-only 파사드), 대시보드 체크아웃 상태 표시(해제·경로 없음 숨김, 상위 `.git` 브랜치)·원문 삭제/변경 배지·디스크 집계 분리, 원문을 고치지 않은 옛 브랜치를 보유 근거에서 뺀, 원문이 지워진 카드의 삭제(코드상 retire), 옛 revision 카드 재추출과 `superseded_by_revision` 삭제, 검수 행 없는 generated 카드의 cutover 이관과 1회 재적재, 위키 카드 수 상한 제거와 회차별 lifecycle·dedup, 부분 삭제 색인 반영과 추출 결과 재사용, 비밀정보 의심 후보로 인한 백필 정체 해소, selector 재승인 대기의 자동 반복 요청 중단, 경로 소실 24시간 뒤 미참조 전용 색인 자동 정리 및 대시보드 상태 표시 |
| 1.1.7 | 코드 구조 분석(CodeGraphContext)·핵심 모듈 분리(카드 예산·원문 revision·위키 추출·view 게시·학습 워커 상태 관리)·CI 품질 검사(Ruff·ESLint·복잡도 기준선·jscpd 중복 검사), 사용자 공통 위키 실행 CLI·모델·단계별 effort 설정 및 작업 보류 진단, 기존 위키 카드 자동 중복 검토·병합, 로컬 웹 대시보드 확장(전역 Settings 탭, Recall 시간 범례·Wiki 복귀 링크·편집 원문 미리보기, Runtime OS 자원 스냅샷·임베딩/Teacher 모델·Selector 이어 학습 및 체크포인트 모델 선택) |
| 1.1.8 | L3 프롬프트 검색 게이트(Phase 1 규칙, 기본값 `on`, 전역 설정·대시보드 Settings/Recall UI·SLO·`probe_terms` 예산 가드), 위키 모델 카탈로그 3-CLI 동시 조회(`CATALOG_SLOTS=3` 대기)·`~/.local/bin` 경로 탐색(Hermes 조회 수정), 정답지 생성 모델(Teacher) 호스트별 effort 설정(기본값 `high`, Claude 출력 토큰 `8192`) |
| 1.1.9 | 학습·색인 admission 분리(1.1-3: `index_check`·`index-demand.json`·`learning-reservation.json`·협조 양보 5초 상한 및 cursor 재개·대기 사유 상세), 로컬 웹 대시보드 Phase 2 제어 액션(sync·최소 settings 편집/미리보기·복구·상태 정리·Teacher on/off·체크포인트 롤백·온보딩 위저드·`previewSha256` 2단계 확인·`readOnlyReason` 가드), 소형 운영 패치 묶음(재봉인·온보딩 안내·`setup` gitignore 안내·호스트 env 격리·CI 타이밍 테스트 안정화) |
| 1.1.10 | 위키 검수 복구 및 제외 경로 정산(`target_source_folder_excluded`·`source_folder_excluded` compile 영구 종결, 추출 외삽 금지·검수 요약 허용 프롬프트 조정, 수동 `enqueue_manual_review`·`enqueue_manual_recompile` API 및 `latest_verify_outcomes`·`v1_pending_verify_count` 조회, stale `generated` 카드 `wakePending` 7일 쿨다운·cap 보류 커서 유지, 대시보드 Wiki 탭 1.x 이관 배너·검수 판정 배지·`previewSha256` 기반 다시 검수/원문 재추출 제어 및 `ui action-wiki-reverify`/`recompile` CLI) |
| 1.1.16 | 게시 뒤 원문이 바뀌거나 사라진 카드의 recall 제외(반환 카드의 원문 SHA·길이 대조, 대시보드 Recall의 원문 검사 탈락 지표), 위키 원장의 게시·폐기 복구 증거와 재시도 정산·provider 한도 회복(원장 DDL 유지), selector의 잠긴 학습 store·새 resident 대기 제거와 `selectorHostReason` 기록, 출시 QA 문서의 전제와 로그 기반 Q1 판정 절차(sync 시간은 참고값), 부하 민감 시험과 구조·품질 검사 정리 |
| 1.1.17 | 자원 admission은 회복을 확인하고 배치와 학습을 재개하며, runtime timer는 전역 Selector 원장을 주기적으로 읽어 기한이 지난 작업을 깨운다(#314). `skipPaths`는 순서가 있는 Git ignore 패턴으로 파일까지 제외하고, 위키는 원문 revision별 추출 영수증과 검증 카드로 자동 추출 여부를 판정한다(#316). 첫 `inconclusive` 검수는 같은 세대에서 자동으로 재검수하며 유료 재진입 횟수에 상한을 둔다(#313). Recall은 Selector 응답 기한을 지키고 단계별 지연을 기록한다(#310). 이벤트 로그는 `events_lock_busy`도 거절 카운터에 포함하고, Q1 자동 판정 승격에 필요한 증거 계약(요청·원문 revision·게시의 연결)을 정한다(#311). 전체 시험은 일곱 part로 나뉜다(#312). 문서와 대시보드는 카드 retire를 ‘삭제’로 표시하며(#307), 개발 규칙은 하위 호환을 기본으로 두지 않고 MemVane 고유의 오케스트레이션 규칙을 둔다(#309, #315). |
| 1.1.18 | 전역 Selector는 프로젝트 gold 커밋을 일정으로 이어받아 학습을 끝까지 돌린다. 이전 설치·캐시를 기록한 공식 기본 학습 profile의 namespace는 승인 출처와 현재 공식 선택이 증명되면 기존 권한 그대로 재결속하고, 소유자의 재승인이 필요한 namespace는 `renewal_reapproval_required`로 학습에서 뺀다(#328). 위키 추출 프롬프트는 원문 안의 지시를 따르지 말고 요약 첫 문장에 결론이나 현재 값을 두라고 요청하며, 부재 표현은 완전한 원문 요약의 범위 표시(「이 문서에는 없다」)로만 허용하고 잘린 원문에는 쓰지 않게 한다. 검수·dedup 프롬프트는 입력을 지시가 아닌 데이터로 다루라고 요청한다(#327). Hermes 위키 생성은 모델 지정이 없으면 읽을 수 있는 유효한 Hermes 프로필 provider·model을 명시해 쓰고, 그렇지 않으면 Hermes 기본 모델을 쓴다. 활성화 질문은 이름을 알 때 생성 모델 이름을 알린다(#319, #324, #326). 대시보드의 숨긴 체크아웃 토글은 경로 없음 정리 규칙을 적고, 출시 QA의 RQA-GIT-02·RQA-WIKI-02는 연결 worktree view와 비동기 게시 절차를 쓴다(#325). 출시 smoke는 Q1 AGED fixture를 준비·검사하는 `aged-volume`·`aged-bundle`을 둔다(#330). 위키 API 시험은 대소문자를 구분하는 파일 시스템에서도 맞는 기대값을 쓰고(#324), 전체 시험은 아홉 part로 나뉜다(#329). 위키 원장은 카드 생애와 그 안의 이미지 전이를 기록하고, 생애가 증명된 경로의 새 생애는 이전 생애의 검수 판정을 쓰지 않는다. 답이 돌아오지 않은 채 끝난 검수는 정산 증거로 보정 검수 1회를 받거나 사유를 남기고 닫히며, CLI가 없는 검수는 과금 없이 환경 변화를 기다린다(#331). |

## 한눈에

| 릴리스 | 항목 | 크기 | 불변 |
|---|---|---|---|
| 1.1.19 | 위키 결정적 lint | M | 확인 |
| 1.1.19 | 위키 관계 보정과 재검수 | L | 확인 |
| 1.1.19 | 학습 설정 플래그 정리 | M | 확인 |
| 1.1.19 | Selector 지연 live 관측 | S | 없음 |
| 1.1.19 | 첫 inconclusive 자동 재검수 live 관측 | S | 없음 |
| 1.1.19 | 부하 민감 시험의 간헐 실패 관찰 | S | 없음 |
| 1.1.19 | 다른 브랜치에 원문이 남은 카드의 삭제 | M | 확인 |
| 1.1.19 | 전역 Selector 즉시 학습 | M | 확인 |
| 1.1.19 | 삭제 보류 카드의 강등과 재검수 | M | 확인 |
| 1.1.19 | 원장과 디스크 카드의 불일치 감지 | M | 확인 |
| 1.1.19 | 출시 smoke Q1 자동 판정 승격 | M | 확인 |
| 1.1.19 | 자원 admission과 전역 Selector | L | 확인 |
| 1.1.19 | skipPaths와 추출 영수증 | M | 확인 |
| 1.1.19 | 대기 검수 재개의 남은 경계 | M | 확인 |
| 1.1.19 | 전역 Selector 일정의 남은 경계 | M | 확인 |
| 1.1.19 | 출시 smoke AGED 도구 보강 | M | 없음 |
| 1.1.19 | 위키 카드 생애 원장의 남은 경계 | M | 확인 |
| 1.1.19 | 옮긴 프로젝트의 색인 보존과 재온보딩 | M | 확인 |
| 1.1.19 | 첫 색인의 대기 시간 | M | 확인 |
| 1.1.19 | 대시보드 화면 정리 | M | 없음 |
| 1.1.19 | 수동 위키 저장의 유료 판정 보존 | S | 확인 |
| 1.1.19 | 조사 과제 | L | 없음 |
| 1.1.20 | 프로젝트 폴더 이동 | L | 확인 |
| 1.1.x | L3 검색 필요 판단기 | M | 없음 |
| 1.1.x | 1.1.0 이월 항목 | S~M | 확인 |
| 1.0.x | 2 resident 선행 요청 | M | 없음 |
| 1.0.x | 7 GPU 폴백 후속 | S | 없음 |
| 1.0.x | 8 운영 가시성 | M | 없음 |
| 1.0.x | 9 시험 기반 | M | 없음 |
| 1.0.x | 10 문서와 릴리스 절차 정합 | S | 없음 |
| 1.0.x | 11 방어 심화, 세션당 고정비 | S | 없음 |
| 1.0.x | 14 머신 간 중복 카드 정리 | M | 확인 |
| 1.0.x | 15 학습 유지보수의 전체 시간 상한 | S | 없음 |
| 1.1 | 1 대형 프로젝트 semantic 검색 구조 | L | 확인 |
| 1.1 | 2 worker 안 batch 임베딩 | M | 확인 |
| 1.1 | 4 공유 content GC | L | 없음 |
| 1.1 | 5 진단과 deferral 정확성 | M | 없음 |
| 1.1 | 6 recall·wiki 품질 | M | 확인 |
| 1.1 | 7 설치 수명 주기 마무리 | M | 확인 |
| 1.1 | 8 시간 예산 | L | 확인 |
| 롤아웃 | G8 mini | — | — |

```
L2 후속 ── L3
1.1-1 C2 (resident 메모리 vector 검색)
```

## 학습 개편

학습 신호는 편집 시점에서만 얻고 prompt 사례는 쓰지 않는다. 남은 단계는 아래이고 설계 문서와 독립 리뷰를 따른다.

### L3 검색 필요 판단기 (1.1.x)

- **목표.** 검색할 거리가 없는 프롬프트(맞장구·작업 지시)에서 프롬프트 recall을 건너뛴다.
- **범위.** recall 맨 앞에서 "이 프롬프트가 과거 기록 검색이 필요한가"를 판정한다. 문자열 패턴이 아니라 lexical 색인 신호로 시작해 질의 임베딩 위의 경량 분류기로 옮긴다. teacher는 쓰지 않는다. 애매하면 검색한다. 편집 recall에는 적용하지 않는다.
- **의존.** 1.0.22(신호 기록 1주). **크기.** M. **불변.** 없음.
- **합격(live).** 판단기가 건너뛴 프롬프트의 비율과 건너뛴 뒤 같은 세션에서 수동 query가 늘지 않는지를 로그로 본다.

## 1.1.19

- **설계 선행.** 원장 판정과 Git·디스크 관측을 함께 쓰는 항목(브랜치에 원문이 남은 카드의 삭제, 삭제 보류 강등, 불일치 감지)은 구현 전에 관측 경합(게시 직전 ref·HEAD·index 변경, 경로 별칭, 마감 초과, 직전 출시 태그 writer가 남긴 업그레이드 입력, 중단 뒤 재개)의 칸을 포함한 상태 조합표를 독립 리뷰로 확정한다.

### 위키 결정적 lint

- **현재 동작.** lifecycle 자식의 [위키 lint](../memvane/wiki/lifecycle/README.md)가 선택 route의 run 뒤에 대상 없는 `related`, 대상이 여럿인 `related`, 식별자 중복 쌍, 읽을 수 없는 카드를 세어 이벤트 로그와 대시보드 Overview에 개수로 보여 준다. 대시보드 위키 상세는 lint와 같은 규칙으로 `related`를 해석한다.
- **범위.** 유료 호출 없이 대상 없는 `related`, 대상이 여럿인 `related`, 식별자 중복 쌍, 읽을 수 없는 카드를 따로 센다. `related`는 정확한 rel, `.md`를 붙인 rel, 산 카드의 `canonicalKey`(`normalize_identity` 일치, 둘 이상이면 여럿), 유일한 stem 순으로 해석하고, 대시보드 위키 상세와 lint가 같은 규칙을 쓴다(사용자 결정). 결과와 커서는 다른 파생 파일 옆의 `<project key>-wiki-lint.json`에 둔다(사용자 결정). 결과는 이벤트 로그와 대시보드 Overview에 개수로만 보여 준다. 카드 전체를 읽으므로 수명 주기 작업 안에서 시간 예산과 커서를 두고, hook 경로에는 넣지 않는다. dedup 쌍과 자동으로 잇지 않는다. [설계](dev/progress-1.1.19-wiki-lint.md)
- **의존.** 없음. **크기.** M. **불변.** 확인(lint 커서와 결과 기록).
- **합격.** 합성 fixture(같은 stem이 여럿인 카드, `canonicalKey`는 있지만 파일 이름이 다른 카드 포함)에서 각 개수가 기대값과 같다. 시간 예산으로 끊겼다 재개한 순회의 완주 집계가 한 번에 돈 집계와 같다. 이벤트 로그와 Overview가 같은 값을 보이고, lint의 유료 호출은 0건이다.

### 위키 관계 보정과 재검수

- **현재 동작.** 검수는 카드 하나를 인용 원문과 대조한다. 카드끼리의 모순을 판정하는 경로가 없고, 대상이 없는 `related`와 들어오고 나가는 링크가 모두 없는 카드(고립 카드)를 고치는 경로도 없다. 첫 카드의 부정 판정은 `generated`로 남고, 같은 바이트가 연속 두 번 부정되고 모든 설치 호스트가 지원할 때만 `status: discarded`가 된다. 떨어진 교체본은 버린다. dedup 판정은 `duplicate`·`distinct`·`unclear`만 답한다.
- **범위.** 위키 전체를 보는 백그라운드 점검이 문제를 찾고, 본문을 바꾸는 보정본은 기존 `replace` 검수를 통과한 뒤에만 `verified`로 게시한다. `related`만 바꾸는 링크 보정은 유료 검수 없이 게시한다. 본문을 보정한 호출이 스스로 `verified`를 찍지 않는다.
  - 링크: 대상이 하나로 정해지는 `related`는 유료 호출 없이 고치고, 대상이 없는 항목은 뺀다. 고립 카드는 저장 벡터로 관련 카드를 찾아 잇고, 후보가 없으면 그대로 둔다. 고립은 삭제나 검수 탈락의 사유가 아니다. 본문이 바뀌지 않는 `related` 수정이 기존 검수 증거를 유지하는 조건은 설계에서 정한다.
  - 모순: 같은 주제의 카드 쌍을 판정하고, 어긋난 두 카드를 각자의 현재 원문과 대조한다. 원문과 다른 카드만 그 원문으로 보정해 다시 검수한다. 두 카드가 모두 자기 원문과 맞으면 원문끼리의 충돌이므로 카드를 고치지 않고 두 원문 경로를 대시보드와 이벤트 로그에 남긴다.
  - 첫 검수 탈락: 새 카드나 원문 변경으로 만든 교체본이 원문과 어긋나 떨어지면 검수가 지목한 문장만 고치거나 빼고 한 번 더 검수한다. 다시 떨어지면 새 카드는 연속 부정 규칙에 따라 처리하고, 교체본은 버리고 기존 카드를 유지한다. 판단 불가(`inconclusive`)는 고치지 않고 기존 재검수 규칙을 따른다. 보정으로 바이트가 바뀐 새 카드의 부정 횟수를 보정 전 판정에 이어 셀지는 설계에서 정한다.
  - 시점: 모순은 카드가 새로 `verified`가 되거나 본문이 바뀐 뒤 그 카드와 가까운 카드 상위 몇 장만 비교한다. 끊긴 링크와 고립 카드는 백그라운드 수명 주기 작업에서 확인한다. 기존 카드 전체의 비교는 설계 선행에서 실행하기로 정한 경우에만 커서로 나눠 한 번 한다. 정해진 주기의 전체 비교는 하지 않고, hook 경로에는 넣지 않는다.
  - 규모: 카드 10,000장 위키를 기준으로 설계한다. 이웃 후보는 저장 벡터로 유료 호출 없이 고르고, 카드마다의 이웃 수와 회차·하루당 유료 판정 수에 상한을 둔다. 새 카드의 생성·검수가 기존 카드의 비교보다 먼저다. 최근에 recall된 카드와 바뀐 카드를 먼저 비교하고, 남은 양을 대시보드에 보여 준다.
  - 비용: 같은 두 본문의 쌍은 한 번만 판정하고, 보정은 카드 본문과 원문 revision마다 1회로 제한한다. 보정본이 검수에 떨어지면 기존 카드를 유지한다.
- **설계 선행.** 실제 위키의 카드 쌍 표본으로 모순 비율, 유사도 구간별 발견율, 쌍당 비용을 재고 유사도 기준, 이웃 수, 유료 판정 상한과 기존 카드 전체 비교의 실행 여부를 정한다. 보정·재검수·게시 사이의 중단과 원문 변경을 포함한 상태 조합표를 독립 리뷰로 확정한 뒤 구현한다.
- **의존.** 위키 결정적 lint(고립 카드 탐지는 이 항목이 더한다). **크기.** L. **불변.** 확인(원장·검수 증거).
- **합격.** 합성 fixture에서 끊긴 링크와 고립 카드가 유료 호출 0건으로 보정된다. 원문과 어긋난 카드는 보정본이 검수를 통과한 뒤에만 바뀌고, 원문끼리의 충돌은 카드를 바꾸지 않고 보고된다. 같은 입력의 다음 회차는 유료 호출이 0건이다. 카드 10,000장 합성 위키에서 카드 하나를 바꾸면 유료 판정이 이웃 수 상한을 넘지 않고, 전체 비교를 넣으면 중단된 비교는 커서부터 이어진다.

### 학습 설정 플래그 정리

- **현재 동작.** `.memvane/settings.json`의 `contextLearning.capture`·`autoCycle`·`sharedLearning`이 프로젝트의 사례 수집, 자동 학습, 전역 학습 참여, 전역 모델 사용을 켜고 끈다. 파일에 적은 `false`는 활성화 때의 학습 설정보다 우선한다(`types.merge_local_learning`). 전역 학습 참여는 `global_selector_read._settings_opted_in`, 전역 모델 사용은 `project_uses_global`이 정하고, 두 판정은 서로 다른 키 조합을 본다. `docs/settings.md`는 키의 형식과 일부 기본값만 적고 각 키의 뜻은 적지 않는다.
- **범위.** 사용자 결정에 따라 `capture`·`autoCycle` 키를 없애고 항상 켜진 것으로 동작한다. `sharedLearning.enabled`는 settings에서 빼고 대시보드에서 프로젝트별로 켜고 끄며, 기본은 켜짐이다. `autoApply`·`globalSelector`와 대시보드 토글의 관계는 설계에서 정한다. 토글을 저장할 위치는 설계에서 정한다(새 기록·키는 사용자 결정). 기존 파일의 이 키들은 활성화 때 새 의미로 전환하고 하위 호환을 두지 않는다. teacher 끄기 요청은 그대로 둔다. 영향 호출부는 `_settings_opted_in`을 거치는 `schedule_if_needed`·`_execute_cycle_locked`·`verify_contributors`·`global_selector_recovery`의 batch 판정, `project_uses_global`, `selection_read`, `seam._store`, `learning_profile`, `project_worker.run` 진입 가드다.
- **의존.** 없음. **크기.** M. **불변.** 확인(settings 키를 없애고 대시보드 설정을 더한다).
- **합격.** settings에 세 키가 없는 프로젝트가 사례를 수집하고 자동 학습을 돌리며, 대시보드에서 전역 참여를 끈 프로젝트의 사례는 전역 학습에 들어가지 않고 그 프로젝트의 recall은 전역 모델을 쓰지 않는다. 기존 파일에 `false`가 있는 프로젝트는 설계가 정한 대로 전환된다.


### Selector 지연 live 관측

- **현재 동작.** recall은 자기 절대 기한과 정책 timeout 중 이른 값을 client·worker 기한으로 쓰고, 어느 쪽인지 `selectorDeadlineOrigin`에 남긴다. 이벤트에 단계(`selectorClientPhase`·`selectorWorkerPhase`), 남은 기한(`selectorClientDeadlineLeftMs`·`selectorWorkerDeadlineLeftMs`), 서비스 예산(`selectorServiceBudgetMs`)과 시도 횟수(`selectorAttempts`)를 기록한다. 수신 실패 시 `selectorRequestId`와 `selectorQueuedAtUs`로 recall과 resident worker 종료 기록을 연결할 수 있다(#310). 1.1.16 기준 표본 32건의 p50·p95는 4.9초·8.5초, `overBudget`은 40.6%다. 1.1.17의 카나리 24시간 관측값은 미확인이다. [Selector 지연 조사](dev/progress-1.1.17-selector-latency.md)
- **범위.** 카나리에서 selector 포함 recall 지연과 `overBudget`을 재고, `deadline_expired`와 `selectorHostReason`(새 resident·프로토콜 불일치)에 client·worker 단계와 남은 기한을 함께 대조한다. 서비스 예산과 시도 횟수를 확인하고, 수신 실패는 요청 ID로 resident 종료 기록과 연결한다. 남은 미분류 행은 개수와 원인을 따로 기록한다.
- **의존.** 없음. **크기.** S. **불변.** 없음.
- **합격(live).** 카나리에서 24시간 selector 포함 recall이 hook 지연 목표(p50 1.5초·p95 2.5초) 안에 들고 `overBudget`이 0.02 이하다.

### 첫 inconclusive 자동 재검수 live 관측

- **현재 동작.** 조건을 충족하는 첫 `inconclusive` 검수는 같은 세대에서 자동 재검수(J2)를 한 번 예약하고, 유료 재진입 수에 상한을 둔다(#313).
- **의존.** 없음. **크기.** S. **불변.** 없음.
- **합격(live).** `inconclusive` 첫 판정을 받은 카드가 정해진 경로로 게시되거나 `discarded`로 바뀌고, 같은 revision에 예상보다 많은 유료 검수가 일어나지 않는다. 예외 카드(E1–E5)는 사유별 개수를 따로 세고, 다음 pass에서 같은 사유의 새 활성 보류와 추가 유료 호출이 각각 0건이어야 한다. [live 합격과 종료 예외](dev/progress-1.1.17-inconclusive-reverify.md#live-합격과-종료-예외)

### 부하 민감 시험의 간헐 실패 관찰

- **현재 동작.** 각 시험은 그에 맞는 방법을 쓴다. checkout-cache는 `scaled`로 제한 시간을 조정하고 연결 view가 모두 안정될 때까지 Python `wait_until`로 기다리고, affected-test는 임시 파일을 정리하고, host inventory는 상태로 단정하고, runner 자식 준비는 `waitUntilAsync`로 확인한다. UI wiki 묶음은 별도 runner로 나뉘고, 프로세스 그룹 종료는 `killpg` 뒤 기한 안의 polling으로 확인한다.
- **범위.** CI와 로컬 focused에서 이 시험들의 간헐 실패를 관찰하고, 재발하면 벽시계 단정 대신 개수·상태 단정과 기한 있는 대기로 고친다.
- **의존.** 없음. **크기.** S. **불변.** 없음.
- **합격.** CI와 로컬 focused에서 위 시험의 간헐 실패가 2주 동안 0건이다.

### 다른 브랜치에 원문이 남은 카드의 삭제

- **현재 동작.** 원문을 지웠는데 카드 커밋이나 그 뒤 계보에서 원문 삭제를 증명하지 못하고 같은 경로의 원문이 다른 브랜치에 남아 있으면 `wiki_source_retire`가 카드 삭제를 보류한다(`held_branch`). 다른 브랜치에서 원문을 확인하면 판정 사유는 `source_on_other_branch`이고, 원문을 HEAD나 index가 계속 추적하거나(`source_tracked_in_head`) 카드의 마지막 커밋을 찾지 못하면(`card_commit_unknown`) 그 앞에서 보류한다. 그 카드는 현재 브랜치 view에서 검색 후보로 남는다. recall의 반환 단계는 현재 worktree에 인용 원문이 없는 카드를 빼지만 빈자리를 다른 카드로 채우지 않는다.
- **범위.** 현재 브랜치에서 원문이 사라지고 다른 브랜치가 보유한 카드를 원문이 사라진 브랜치 view의 검색 후보에서 뺀다(사용자 결정). 카드와 다른 브랜치 view는 유지하고, 원문이 돌아온 브랜치에서는 다시 후보가 된다. 증명이 불완전하면 상태를 바꾸지 않는다.
- **의존.** 없음. **크기.** M. **불변.** 확인.
- **합격.** RQA-WIKI-02의 삭제 단계가 정한 기준대로 `PASS`이고, 다른 브랜치로 돌아가면 그 브랜치의 카드가 다시 주입된다.

### 전역 Selector 즉시 학습

- **현재 동작.** 주기 점검은 원장에서 기한이 지난 전역 Selector 작업을 깨운다. 새 입력의 handoff도 기한이 지난 작업을 깨울 수 있다. 대시보드 Runtime의 「전역 Selector」 영역은 상태를 보여 준다.
- **목표.** 사용자가 대시보드에서 전역 Selector 학습을 바로 시작하고, 시작 전에 메모리 여유와 필요량을 본다.
- **범위.** Runtime 「전역 Selector」 영역에 `즉시 학습` 버튼을 둔다. 미리보기는 현재 사용 가능한 메모리, 필요한 메모리(`trainer-footprint.json`의 실측 peak, 없으면 정책 `maxRssMib`), 기존 자원 판정의 통과·보류와 사유를 보여 준다(`previewSha256` 2단계 확인). 승인하면 일정과 무관하게 `global-selector` wake를 큐에 넣고, 실제 시작은 기존 admission을 그대로 거친다. 미리보기 뒤 부하가 바뀌면 시작 시점에 보류한다. 읽기 전용 모드에서는 버튼을 숨긴다.
- **의존.** 없음. **크기.** M. **불변.** 확인(새 wake kind·settings 키는 만들지 않는다. 일정 파일에 즉시 실행 표시가 필요하면 설계에서 판정한다).
- **합격(live).** 작업 머신에서 미리보기의 메모리 수치가 OS 관측과 맞고, 승인 뒤 다음 runtime 회차에 전역 Selector 학습이 시작되거나 보류 사유가 화면과 로그에 남는다. 자원 부족 상태에서 학습이 시작되지 않는다. 실제 모델 검증은 원격 개발 검증 호스트에서 한다.

### 삭제 보류 카드의 강등과 재검수

- **현재 동작.** 원문이 바뀌어 다시 추출한 답에 옛 revision을 인용한 카드가 다시 나오지 않으면 `memvane/wiki/compile/supersession.py`가 그 카드를 삭제 후보로 기록한다. 후보가 3장 이상이면서 절반을 넘거나(`held_ratio`) 원문이 잘렸으면(`held_truncated`) 삭제를 보류한다. 보류는 그 원문 바이트에 대해 최종이라 카드는 원장과 디스크에 옛 revision을 인용한 `verified`로 남고, 게시 view의 검색 후보가 된다. 선택된 Laya recall의 반환 단계는 인용 원문의 SHA·길이가 현재 원문과 다른 카드를 빼고 빈자리를 다른 카드로 채우지 않는다. 카드에는 보류 표시가 없다.
- **범위.** 다시 나오지 않은 카드를 `generated`로 낮춰 검색 후보에서 뺀다. 잘림으로 보류된 카드는 현재 원문이 공통 한도(기본 50,000자)를 넘으면 검수 없이 검색 제외 상태로 정산한다. 검수 대상은 현재 원문으로 검수하고, 통과하면 인용 revision을 갱신해 `verified`로 되돌린다. 부정 판정이면 카드를 `retired-wiki/`에 보관한 뒤 활성 위키에서 삭제한다. 이미 보류로 끝난 원문의 카드도 같은 경로로 정리한다. 상태 조합표에 칸마다 유료 검수 수를 적는다.
- **의존.** 없음. **크기.** M. **불변.** 확인(보류 기록과 카드 상태의 뜻이 바뀐다. 추출·검수 공통 설정 `compile.maxSourceChars`의 기본값은 50,000자이며, 긴 원문은 호출당 토큰 비용이 늘 수 있다).
- **합격.** `held_ratio`·`held_truncated`에서 강등 대상임이 증명된 카드 중 옛 revision을 인용한 `verified` 카드는 0장이다. 전용 유료 검수는 대상 카드당 1회 이하다. 나머지 카드는 사유별로 개수를 보고한다.

### 원장과 디스크 카드의 불일치 감지

- **현재 동작.** 위키 카드는 Git이 추적하는 파일이다. 브랜치 전환이나 되돌리기로 카드 파일이 옛 버전이 되면, 원장에는 새 revision의 검수와 게시가 끝난 기록이 남아 같은 원문 바이트로는 다시 추출하지 않는다. 카드는 옛 revision을 인용한 채 남는다.
- **범위.** 원장의 마지막 게시 이미지(`card_image`)와 디스크 카드 바이트가 다른 카드를 찾아 보고하고, 기계 소유 카드는 재추출 또는 재검수 대상으로 되돌린다. 사람 편집과 Git 되돌림을 구분할 수 없는 칸은 상태 조합표에서 정한다.
- **의존.** 없음. **크기.** M. **불변.** 확인.
- **합격.** 브랜치 전환으로 카드가 옛 버전이 된 fixture에서 불일치가 개수로 보고되고, 다음 pass 뒤 옛 revision을 인용한 카드가 0장이다.

### 출시 smoke Q1 자동 판정 승격

- **현재 동작.** 운영자가 Q1을 판정한다. 수집기는 고정 view의 편집 도착·recall 지연·hook 로그를 모으고, 로그 기반 계산값은 참고값으로 기록한다.
- **범위.** 제품 sync 이벤트에서 원문 revision과 요청 ID를 연결하고, 편집 요청에서 고정 view의 게시까지 증거가 이어지는 경우를 자동 판정한다. 증거가 모호하거나 빠진 시도는 보류한다. 수동 QA 판정의 비동기 경합(RQA-WIKI-02 probe 스냅샷, RQA-GIT-02 `G2` 세대 정리)과 RS-SYNC 커밋 경계 판정을 스크립트 판정으로 옮긴다. [Q1 증거 계약](dev/progress-1.1.17-q1.md)
- **의존.** 제품 hook·sync의 요청 및 게시 증거. **크기.** M. **불변.** 확인.
- **합격.** 모든 편집을 고정 view의 게시 세대까지 연결하는 시도에서만 자동 판정이 가능하고, 다른 요청이나 원문 revision의 증거가 그 시도를 통과시키는 칸은 0이다.

### 자원 admission과 전역 Selector

- **P2.** 동시 handoff의 입력 세대 비교·기록·깨우기를 직렬화하고(P2-1), 새 gold가 들어오면 job·journal의 보류를 새 입력 세대 기준으로 계산한다(P2-2). 벽시계 역행 보정과 보류 식별·job 쓰기 조건을 맞추고(P2-3), 손상된 보류 값과 `inputDigest`를 검증한다(P2-4). 출시 delayed overflow 행이 승격될 때도 원장 기한을 지키고(P2-5), 공유 compute admission이 모델 없는 ACK를 막는 경로와 worker 반복 기동을 다룬다(P2-6).
- **P3.** 대시보드에 실제 원장 만기와 작업 종류를 표시하고(P3-1), 실패 수를 재설정할 family의 gold를 확인한다(P3-2). 주기 점검의 조회 범위와 쓰기 연결을 줄이고(P3-3), R02·R06·R13·R16의 job·큐·호출·실패 수 단정을 보강한다(P3-4). [admission r6 검토](dev/progress-1.1.17-admission.md#r6-남은-지적)
- **의존.** 없음. **크기.** L. **불변.** 확인.
- **합격.** 각 P2 칸을 job·큐 상태와 dispatch·trainer 호출 수의 회귀 시험으로 확인하고, P3의 UI 만기·family 자격·점검 쿼리 범위와 R02·R06·R13·R16의 결과를 단정한다.

### skipPaths와 추출 영수증

- **P2-1.** 정책 관측 증명과 패턴의 실제 일치가 모두 있을 때 정책 거절 영수증을 쓴다.
- **P2-2.** 쓰지 않은 후보가 없을 때 관련 없는 증명 변경도 일반 결과 영수증으로 원문 revision을 닫는 경계를 다룬다.
- **P2-3.** `test:affected` 묶음은 runner별 Python 3.9 예상 시간을 합산하고 900초를 넘으면 나눈다. [skipPaths r7 검토](dev/progress-1.1.17-skippaths.md#r7-남은-지적)
- **의존.** 없음. **크기.** M. **불변.** 확인.
- **합격.** 정책 관측 실패(`ignoreCase=None`)에 따른 `source_excluded_after_extract` 영수증은 0건이고, 관계없는 증명 변경만으로 revision을 닫는 칸과 Python 3.9 예상 시간 합계가 900초를 넘는 일반 focused 묶음은 각각 0개다.

### 대기 검수 재개의 남은 경계

- **현재 동작.** 템플릿만 바뀐 대기 자동 재검수(J2)는 현재 입력으로 한 번 실행되고, 다른 입력이 바뀐 J2는 과금 전에 멈춘다(`wiki_verify_worker._effective_verify_input`). 다섯 경계가 남아 있다.
  - 환경 hash에 들지 않는 의존성(래퍼 인터프리터 등)이 첫 재확인 실패 뒤 복구되면 같은 번들 버전 동안 환경 대기가 풀리지 않는다(V8b).
  - CLI가 effort 옵션을 거부해 다시 실행하는 경로는 J2의 호출 전 입력 대조를 거치지 않아, 유료 응답 1회가 버려질 수 있다.
  - 호출 0회로 자동 종료된 같은 세대 J2 카드는 기본 recall에서 빠지고, 카드 상세에 단건 재검수 버튼이 없다(V10).
  - 유료 응답 뒤 `_verdict` 저장 전에 중단되면 한 번 더 호출될 수 있다.
  - 일반 첫 검수의 `initial_unpaid` 환경 대기는 환경 hash가 바뀌어야 재개된다.
- **범위.** 다섯 경계를 [프롬프트 규칙 상태표](dev/progress-1.1.18-prompt-rules.md)의 칸으로 더하고, 영구 대기와 버려지는 유료 응답이 없게 고친다. 판정 저장 전 중단은 위키 원장의 검수 보정과 같은 생애·입력 증거로 판정한다.
- **의존.** 없음. **크기.** M. **불변.** 확인.
- **합격.** 각 칸이 유료 호출 수와 다음 pass 상태로 단정하는 회귀 시험으로 남고, 같은 입력으로 다음 pass에서도 계속 대기하는 칸과 버려지는 유료 응답이 0이다.

### 전역 Selector 일정의 남은 경계

- **현재 동작.** 전역 Selector는 미정산 갱신 namespace를 `global_inventory_unverified`로 제외하고 나머지를 학습하며, 제외한 pass도 다음 scan 만기를 남긴다. 다른 프로젝트의 배치가 학습을 마쳐도 미정산 namespace의 적용 저널이 열려 있으면 `apply_deferred`로 활성 모델 적용을 미루고, 갱신이 정산되면 기여자와 후보를 다시 확인한 뒤 적용 여부를 정한다. 세 경계가 남아 있다.
  - 더 새 버전이 갱신을 소유해 정산이 계속 안 되고 다른 학습 대상도 없으면, 3시간마다 학습 없는 빈 pass가 반복된다(유료 호출·trainer는 0).
  - 판정이 없는 sweep 대상 namespace가 미게시 버전이거나 Codex 목록이 낡았으면 timer tick마다 만기를 현재 시각으로 당긴다(`global_selector_sweep.py`).
  - 미정산 namespace의 열린 job이 계정 만기를 잡으면 다른 namespace의 다음 scan이 최대 하루 늦어질 수 있다.
- **범위.** 갱신 진행 근거에 scan 유지를 묶고, 판정 없는 sweep 대상과 열린 job의 만기 계산을 고친다. 혼합 job·journal 상태(I24)의 전용 회귀 시험을 더하고, 시스템 Python 3.9의 J20 부하성 실패 지점(admission 단정 시점의 trainer 사유, 첫 process-group 표본)을 계측한다. [전역 Selector 상태표](dev/progress-1.1.18-global-selector.md)
- **의존.** 없음. **크기.** M. **불변.** 확인.
- **합격.** 정산되지 않는 갱신에서 빈 pass가 반복되지 않고, timer tick이 판정 없는 만기를 당기지 않으며, 다른 namespace의 scan 지연이 만기 계산상 0이다. I24가 회귀 시험으로 남는다.

### 출시 smoke AGED 도구 보강

- **현재 동작.** `scripts/release_smoke.py aged-volume`·`aged-bundle`이 Q1의 AGED fixture를 준비·검사하고, 판단할 수 없는 상태에서는 아무것도 지우지 않고 운영자 정리 안내와 함께 멈춘다. 볼륨·이미지 경로를 운영자 한 명만 쓴다는 운영자 전제에 기대는 경합이 있고, 실제 hdiutil과 smoke 계정에서 실행한 기록은 없다.
- **범위.** no-replace rename과 생성 직후 inode 재검증으로 경합을 코드에서 막는다. 빈 `.aged-owner` 예약 파일의 반복 `failed`, `.fixture-<RUN>` 이름 겹침 시 정리와 공간 부족 안내, plan의 fixture 해시 기록을 더한다. 운영자 전제로 둔 detach 경합·window 번호, mount point 디렉터리 확인, 실행 비트 비교, `_hook_versions`의 `stable: false`, `aged-fixture.json` 부재 예외를 다룬다.
- **의존.** 없음. **크기.** M. **불변.** 없음.
- **합격.** smoke 계정에서 실제 hdiutil로 AGED 기록을 만들고 업데이트 전 수집을 남겨, 출시 smoke에서 Q1이 `BLOCKED` 없이 판정된다.

### 위키 카드 생애 원장의 남은 경계

- **현재 동작.** 일반 검수를 넣는 트랜잭션이 같은 생애·입력의 환경 대기 영수증을 소비하고, 재개된 생애·입력에 유료 진입이 있으면 다시 대기하지 않는다. 답 없이 끝난 검수는 보정 1회를 받거나, 원인별 사유(`review_unreturned_entry_unproved`, `review_evidence_missing`, `review_transport_exhausted`, `review_no_unreturned_entry`)로 닫힌다. 카드 부재, 수동 재검수, 보존 정리가 없으면 한 생애·입력의 유료 진입은 엔진마다 4회, transport 실패가 섞이면 16회 이하다. busy 보고와 검수 pass의 각 단계는 sqlite 예외를 격리한다(`memvane/wiki/pipeline/review_recovery.py`, `memvane/wiki/compile/verify_steps.py`). 남은 경계는 다음과 같다.
  - 유료 진입 이력을 job 행과 영수증에서 세므로, 보존 정리(`TERMINAL_RETENTION_NS`)가 둘을 지운 뒤의 수동 재검수나 카드 복귀는 위 상한을 한 번 더 적용받을 수 있다.
  - `review_no_unreturned_entry`는 남은 기록에서 미반환 진입을 찾지 못했다는 뜻이지 없었다는 증명이 아니다.
- **범위.** 두 경계는 알려진 한계로 둔다. 보존 정리 뒤에도 상한을 지키려면 진입 수를 새 영속 기록으로 남겨야 하고, 새 기록은 사용자 결정 사항이다. 보존 행의 회수는 [1.1.x 열린 항목](#11x-열린-항목-110-이월)에 있다. [설계와 상태표](dev/progress-1.1.19-ledger-edges.md), [위키 원장 상태표](dev/progress-1.1.18-wiki-ledger.md)
- **의존.** 없음. **크기.** M. **불변.** 확인.
- **합격.** 환경 재개 job이 반복 종료돼도 유료 재진입이 상한 안에 있고, 각 종결 사유가 원인별로 구분된다. 추가한 칸이 개수·상태 회귀 시험으로 남는다.

### 옮긴 프로젝트의 색인 보존과 재온보딩

- **현재 동작.** 선택된 프로젝트의 폴더 이름이나 위치가 바뀌면 recall·색인·학습이 멈추고, 설치 기록은 옛 경로를 따라간다. 색인이 남아 있고 폴더의 inode가 그대로면 원래 위치로 되돌렸을 때 같은 설치로 다시 동작한다. 색인이 남아 있으면 새 경로에서 `plan-fresh-wiki-origin`은 `project_selection_already_exists`로, `restore-index-origin`은 경로 불일치로 거절되므로, 폴더를 되돌려 해제한 뒤 새 경로에서 다시 온보딩해야 한다. 옛 경로가 없는 상태가 24시간 이어지면 resident가 그 설치의 전용 색인과 이벤트 로그를 지울 수 있다. macOS에서는 폴더가 설치 상태 폴더와 같은 볼륨 안에 남아 있으면(휴지통 포함) 다른 부모로 옮겨도 지우지 않는다(`memvane/install/project_cleanup_evidence.py`). Linux에서는 같은 부모 안의 이름 변경만 감지하고, 다른 볼륨으로 옮긴 폴더는 어느 OS에서도 감지하지 못한다. 색인이 지워진 뒤에는 해제가 되지 않고, inode가 같은 폴더라면 원래 경로와 새 경로 어디서든 새 온보딩 계획이 옛 선택 파일의 교체를 포함한다. 재온보딩은 새 설치를 만들므로 기본 학습 namespace(경로와 설치 ID의 해시)가 이어지지 않고, 현재 revision을 증명하는 검증 카드가 없는 원문은 다시 추출될 수 있다.
- **범위.** 사라진 프로젝트의 정리는 macOS에서 폴더의 inode를 조회해 설치 상태 폴더와 같은 볼륨 안에 남아 있는 프로젝트의 색인을 보존하고, 회차마다 다시 관측해 폴더가 지워지면 24시간을 새로 센다(예외는 합격 항목에 있다). 색인이 정리된 설치는 정리 영수증의 경로·inode·route SHA가 맞으면 새 경로의 온보딩 계획이 옛 선택 파일의 교체를 포함해 받아들인다. 옛 경로를 기억한 worker는 그 경로에 폴더나 원장을 다시 만들지 않는다. 설치를 새 경로로 옮기는 동작은 1.1.20의 「프로젝트 폴더 이동」이다. [설계와 상태표](dev/progress-1.1.19-folder-move.md)
- **의존.** 없음. **크기.** M. **불변.** 확인(사라진 프로젝트의 정리 기록).
- **합격.** macOS에서 다른 부모나 휴지통으로 옮기고 24시간이 지난 설치의 색인이 남고, 폴더를 되돌리면 같은 색인이 선택된다. 폴더가 지워지면 그 관측부터 24시간 뒤 정리된다. 예외로, 옛 부모 폴더가 없거나 inode 조회가 오류를 내서 부재를 확인할 수 없는 설치는 `project_unobservable`로, 삭제가 시작된 뒤 폴더가 다른 위치에서 발견된 설치는 그 폴더가 있는 동안 `purge_irreversible`로 남는다. 원래 경로에 새 폴더가 생긴 설치는 `project_replaced`로 고정되어, 옮긴 폴더를 지워도 정리되지 않는다. 직전 출시 태그가 쓴 정리 기록도 같은 결과를 낸다. 색인이 정리된 설치는 새 경로에서 온보딩이 끝나고, 복사본·inode가 다른 폴더·route SHA 불일치·살아 있는 설치는 아무것도 바꾸지 않고 거절된다. 프로젝트 폴더가 없을 때 위키 쓰기 경로는 옛 경로를 만들지 않는다. 유료 호출은 0건이다.

### 첫 색인의 대기 시간

- **현재 동작.** wake 큐는 첫 빌드나 선택 전 재빌드가 끝나지 않은 설치의 `laya-sync` 행을 다른 행보다 먼저 고른다. 이 회차에는 장수 상한이 없고, 스캔이 끝난 때부터 30초 동안 카드를 넣는다. 남은 카드 수가 최저치보다 줄면 지연 없이 다시 기한이 되고, 줄지 않은 회차나 실패가 연속 3회면 일반 순서로 돌아간다. `index-build-status`의 `wake`가 큐에서의 자리를 보여 준다. 규칙과 상태 조합표는 [설계](dev/progress-1.1.19-first-index.md)에 있다.
- **범위.** 게시된 색인이 없는 설치의 첫 색인을 다른 프로젝트의 compile보다 먼저 고른다. 첫 색인 회차는 장수 상한 대신 시간 예산이 남는 동안 이어서 넣고, 카드가 남으면 30초 지연 없이 바로 다시 기한이 된다. 우선순위는 첫 색인이 끝나면 사라지고, 실패를 반복하는 첫 색인이 다른 작업을 계속 막지 않도록 연속으로 실패한 회차 수에 상한을 둔다. 진척이 있는 회차는 세지 않고 실패 수를 0으로 되돌린다. 실행 중인 compile은 중단하지 않는다. `index-build-status`와 setup 안내는 처리한 수와 함께 대기 중인지 실행 중인지, 앞에 있는 작업의 종류를 알린다. 첫 색인 회차의 실패도 선택된 설치와 같이 동의 기반 비공개 진단으로 남기고 이벤트에는 진단 ID만 적는다.
- **의존.** 없음. **크기.** M. **불변.** 확인(wake 큐 순서와 재시도).
- **합격.** 다른 프로젝트의 compile 행이 먼저 기한이 된 큐에서 첫 색인 행이 다음 차례에 뽑히고, 카드가 남은 회차 직후에도 다시 첫 색인 행이 뽑힌다. 실패를 반복하는 첫 색인은 상한 뒤 일반 순서로 돌아가고 다른 프로젝트의 행이 실행된다. 카드 751장의 합성 첫 색인은 예산이 남은 회차를 64장에서 끝내지 않는다. 진단에 동의한 프로젝트에서 실패한 회차의 오류 내용을 진단 ID로 `memvane:logs`에서 읽을 수 있고, 이벤트에는 stderr가 없다.

### 대시보드 화면 정리

- **현재 동작.** 대시보드는 다크·라이트 테마를 두고, 정상 값과 볼 일이 있는 값에 같은 모양의 색 배지를 쓴다. Wiki는 처리 현황과 설명이 카드 목록 위에 있다.
- **범위.** 라이트 테마만 두고, 색은 실패·기준 초과와 지켜볼 것에만 기호·글자와 함께 쓴다. Overview는 한 줄 지표와 표로, Wiki는 왼쪽 목록과 오른쪽 상세로 배치한다. 배경 설명은 펼침 안에 두고 화면 문구를 다듬는다. 서버 API와 설정 키는 바꾸지 않는다. [화면 규칙과 기능 위치](dev/progress-1.1.19-ui-copy.md)
- **의존.** 위키 결정적 lint(Overview·Wiki 화면을 함께 고친다). **크기.** M. **불변.** 없음.
- **합격.** 기능 위치 표의 모든 기능이 그 위치에서 동작하고 키보드로 쓸 수 있다. 글자 대비가 4.5:1 이상이고 1280px 폭에서 가로로 넘치지 않는다.

### 수동 위키 저장의 유료 판정 보존

- **현재 동작.** 수동 `wiki-compile`은 새 카드를 만들기 전에 유료 중복 판정을 부르고(`memvane/wiki/compile/wiki_compile.py`의 `judge_new_page_duplicate`), 게시 직전에 선택 증명을 다시 확인한다(`wiki_selected_laya.recheck`). 그때 다른 프로젝트의 sync나 첫 색인이 사용자 공용 sync owner를 쥐고 있으면 `owner_busy`로 끝난다. 끝난 판정은 남지 않아 다시 실행하면 같은 판정을 다시 부른다. 표준 출력이 비어 있어 스킬이 사유를 알릴 수 없다.
- **범위.** 판정 뒤의 `owner_busy`가 판정을 버리지 않게 한다. 판정 전에 확보한 증명을 게시까지 이어 쓰는 방법, owner를 제한된 시간 기다리는 방법, 판정을 후보와 대상 카드의 바이트에 묶어 다시 쓰는 방법을 비교해 설계에서 정한다. 게시 전의 증명 재확인은 유지한다. 끝내지 못한 실행은 사유와 다시 실행하면 되는지를 출력한다.
- **의존.** 없음. **크기.** S. **불변.** 확인(위키 게시의 선택 증명과 유료 호출 원장).
- **합격.** 판정이 끝난 뒤 owner가 바쁜 실행과 그 재실행을 합쳐 판정 호출이 1회이고 카드가 한 장 게시된다. owner가 바빠 끝난 실행의 출력에 사유가 있다. 판정 뒤 후보나 비교한 카드가 바뀌면 옛 판정을 쓰지 않는다.

### 조사 과제

- **Hypothesis 상태 기계.** 원장과 파일 게시 사이의 중단·재시도 조합을 생성하고, 실제 writer와 복구 결과를 모델의 불변 조건과 대조할 수 있는지 조사한다.
- **`paid_calls` 원장과 fencing.** 유료 호출 진입·결과·재시도의 소유권과 증거를 원장에 묶고, 소유권을 잃은 작업의 정산을 막는 방법을 조사한다.
- **dedup 연쇄와 세대 키.** dedup 판정이 연쇄 병합에 미치는 범위와 결과를 특정 세대에 묶는 키를 조사한다.
- **여러 원문을 묶는 종합 카드.** 자동 추출 카드는 원문 하나에서 만들어지므로 한 주제의 답이 여러 원문에 나뉘면 카드도 나뉘고, recall은 최대 3장만 반환한다. 이벤트 로그와 카드 표본으로 같은 주제의 카드가 함께 후보에 오르거나 3장 밖으로 밀리는 빈도를 재고, 인용 원문 하나만 바뀌어도 카드 전체가 recall에서 빠지는 문제, 재생성·검수 비용, 원문끼리 충돌할 때의 처리를 조사한다. 구현 판단은 「위키 관계 보정과 재검수」의 모순 판정 결과를 본 뒤에 한다.
- **Selector 기한 전파.** recall의 남은 예산이 client·resident·모델 실행까지 전달되는 경계와 기한이 소진될 때 정리할 작업을 조사한다.
- **의존.** 없음. **크기.** L. **불변.** 없음.
- **합격.** 다섯 과제 각각의 현재 동작과 재현 근거, 적용 후보의 효과와 비용, 구현 여부를 판단할 기준을 기록한다.


## 1.1.20

### 프로젝트 폴더 이동

- **현재 동작.** 옮긴 프로젝트의 설치를 새 경로로 잇는 동작이 없다. 정리와 재온보딩의 동작은 1.1.19의 「옮긴 프로젝트의 색인 보존과 재온보딩」에 있다.
- **범위.** 같은 볼륨 안에서 inode가 유지된 main checkout의 이동을 setup의 검토·승인 동작으로 처리한다. 계획은 옛 경로·새 경로와 바꿀 기록을 읽기 전용으로 보여 준다. 적용은 설치 lock과 sync owner 아래에서 경로가 들어간 기록을 함께 옮긴다: 프로젝트 포인터(`route.json`·`selection.json`), 설치 기록(route·build·ledger·journal), store의 저장소·worktree 결속과 카드 증명, `scopeId`, 위키 원장과 discovery·backfill 상태, 프로젝트 레지스트리와 사라진 프로젝트의 정리 기록, 첫 색인 포인터, 옛 경로의 wake 행, 학습 namespace의 결속·동의·권한. 기록마다 값을 옮길지, 새 경로로 다시 증명할지, 옛 값을 유지할지를 설계에서 정한다. 복사된 폴더, 다른 볼륨으로의 이동, inode가 다른 폴더는 거절하고 재온보딩을 안내한다. SessionStart는 이동을 감지하면 이 동작을 한 줄로 안내하며 자동으로 적용하지 않는다.
- **설계 선행.** 각 영속 쓰기 사이의 중단, 이동 중 실행되던 worker, 옛 경로에 새 폴더가 생긴 경우, 사라진 프로젝트 정리의 단계(관측 중·삭제 중·삭제 완료), 연결 worktree의 유무, 직전 출시 태그가 쓴 기록을 축으로 한 상태 조합표를 독립 리뷰로 확정한 뒤 구현한다. 전체 설계에 남은 리뷰 지적과 상태표의 빠진 칸은 설계 문서의 「커밋 2~6 전에 풀 것」에 있다. [설계와 상태표](dev/progress-1.1.19-folder-move.md)
- **열린 사용자 결정.**
  - U1: 설치의 `project-move.json`과 학습 namespace의 `project-location.json`을 새로 두고 이동이 끝난 뒤에도 보존한다. 추천은 승인이다.
  - U2: 서명된 학습 기록에는 옛 경로를 남기고 비공개 학습 폴더의 이름만 바꾼다. 추천은 승인이다.
  - U4: 경로로 이름을 정한 명시적 학습 namespace가 있으면 이동을 거절한다. 추천은 승인(이동 거절)이다.
  - U5: inode가 남아 있는 프로젝트(휴지통 포함)의 색인을 정리하지 않는다. 1.1.19의 정리가 이 추천대로 동작하며, 유지할지 정한다.
  - U11: 목적지 경로에 이전 프로젝트의 비공개 학습 자료가 있으면 `<해시>.superseded-<설치 ID>`로 옮겨 보관한다. 추천은 승인이다.
- **끝나지 않는 보류(코드 추론).** `project_relocated` 뒤 옛 부모 폴더가 지워진 설치는 휴지통을 비워도 `project_unobservable`로 남는다. 삭제가 시작된 뒤 폴더가 다른 위치에서 발견된 설치는 폴더를 지울 때까지 `purge_irreversible`로 남는다. 둘을 끝내는 방법을 정한다.
- **미확인.** 재관측 회차마다 journal·store header를 다시 읽는 비용, 실제 다른 볼륨으로의 이동, inode 조회(volfs)가 없는 볼륨(exFAT·SMB), 실제 재부팅에 따른 장치 번호 변경, Linux에서의 실행, 유료 호출 중 폴더를 옮긴 worker 전체의 동작을 확인하지 않았다. 프로젝트 폴더가 없으면 `memvane/wiki/compile/backfill_work.py`가 받은 유료 답을 로그 없이 버린다.
- **의존.** 1.1.19의 「옮긴 프로젝트의 색인 보존과 재온보딩」. **크기.** L. **불변.** 확인(설치·저널·store·원장·학습 결속).
- **합격.** 이동 뒤 같은 설치로 recall이 돌아오고 학습 이력·모델·동의가 이어지며, 이동 때문에 생긴 유료 호출은 0건이다. 어느 중단 지점에서도 같은 요청을 다시 실행하면 이동이 끝나거나 이전 상태로 돌아간다. 다른 부모로 옮기고 24시간이 지난 설치는 색인이 남아 있으면 이동이 끝나고, 지워졌으면 고정된 사유로 끝나고 새 경로의 재온보딩 계획이 받아들여진다. 복사본과 inode가 다른 폴더는 아무것도 바꾸지 않고 거절된다. 추가한 칸이 개수·상태 회귀 시험으로 남는다.

## 1.1.x 열린 항목 (1.1.0 이월)

- **학습 teacher 재발송 제어.** 저장된 편집 사례를 teacher로 보내기 전에 `skipPaths`의 현재 원문 자격을 증명하고, 증명할 수 없는 사례의 처리 정책을 정한다.
- **학습 검사.** 여러 조각에 걸친 cursor 재개의 실제 모델 시험, 학습 점검의 일관성 읽기, 쌍 예산의 정확 비교와 12→20 복귀 기준.
- **wiki.** 편집 뒤 원문이 root 안 symlink로 바뀌면 refresh pending이 해결·종결되지 않는다.
- **위키 원장 보존 행의 회수.** `retained:` TRANSITION·LINEAGE 행은 정리되지 않고 쌓이고, 같은 경로의 새 생애가 사는 동안 옛 생애의 `permanent_deletion`은 미정산으로 남는다. 유료 호출과 카드 처리에는 영향이 없고 저장 공간만 쓴다. 선행 조건은 브랜치별 카드 확인([1.1.18 위키 원장 설계](dev/progress-1.1.18-wiki-ledger.md)의 커밋 2)이며, 행별 회수 조건은 [보존 행과 옛 생애 영수증의 회수](dev/progress-1.1.19-ledger-edges.md#3-보존-행과-옛-생애-영수증의-회수)를 따른다. 합격은 다른 checkout·브랜치가 쓰는 카드의 이력이 남고 정산이 끝난 행만 회수되는 것을 행 개수로 확인하는 것이다.
- **recall resident/API 방식.** 1.2 후보다.
- **recall 순위.** 선택 reader 경로의 일반어 선택(`memvane/recall/keywords.py`)은 코퍼스 필터 없이 위치로만 자른다. 긴 질의에서 일반어 선택, lexical 일치의 비중과 fusion 가중을 조사한다.
- **세션 밖 변경의 즉시 반영.** 세션 밖 변경(에디터 편집, 터미널의 `git pull`·checkout)은 다음 SessionStart, 프로젝트 안 편집(`index`), Claude의 성공한 Bash(`file-change-event`) 때 full-scan sync로 반영된다. 프롬프트(UserPromptSubmit)는 sync를 깨우지 않아서, 열린 세션에서 에이전트가 편집·Bash를 하기 전까지 색인이 옛 상태로 남는다. 후보는 셋이다. (A) resident가 선택된 프로젝트를 OS 파일 이벤트(macOS FSEvents)로 감시해 sync를 깨운다. (B) recall hook이 sync 요청을 함께 남기고 짧은 간격의 중복은 합친다. (C) resident의 주기 점검. A를 기본, B를 보조로 검토한다.
- **resident 상시 기동(OS 로그인 항목).** 지금 resident는 hook이 처음 필요할 때 띄우고, 재부팅 뒤 첫 프롬프트가 기동과 모델 로드를 기다리며, 죽거나 영구 실패에 빠지면 다음 hook 전까지 되살리는 주체가 없다. OS 로그인 항목으로 상시 기동하는 안을 위 감시 항목과 함께 검토한다. macOS는 launchd 사용자 agent(`~/Library/LaunchAgents`, KeepAlive), Windows는 작업 스케줄러 로그온 작업 또는 시작 프로그램, Linux는 systemd `--user` unit이다(Windows·Linux는 지원 플랫폼이 되면 적용). 검토할 것: 등록·해제를 setup의 명시 승인으로만 하고 플러그인 제거 때 함께 지우는 방법, 플러그인 버전이 바뀔 때 실행 경로를 갱신하는 방법(지금의 번들 인계와의 관계), 쓰지 않는 날의 메모리(resident 약 350MB, 학습 resident는 수 GB), hook 기동 방식과의 공존. 새 로그인 항목과 설정 키는 사용자 결정 사항이다.
- **compile 진척.** compile 진척 streak은 상태 파일을 쓰지 못하는 동안 쌓이지 않는다.
- **리뷰 범위.** `vectorcache/writer.py`의 compaction·append, teacher와 `automatic_staging`의 유료 호출 경로를 독립 리뷰한다.
- **일반 편집 후보의 부분 실패.** 한 원문에서 나온 두 후보 중 하나의 첫 쓰기가 실패하면, 재시도가 원문을 다시 추출하고 남은 후보가 사라진다. 원래 응답과 후보별 완료 기록, 혼합 버전의 재시도 경계를 설계한다.
- **Overview 자동 재스캔.** 대시보드는 stale registry를 사용자의 `상태 재스캔`(`POST /api/overview/reconcile`)으로만 갱신하고, 연결 worktree view도 그때만 확인한다. 서버가 stale을 스스로 짧게 재스캔하려면 no-recovery 정책이 먼저 있어야 한다.
  - 지금 경로: registry reconcile의 `_prove_main`과 Overview GET의 main route 증명은 `route`의 `_store_identity`를 거친다. 이 경로는 hot rollback journal이 있는 store를 `mode=rw`로 열어 되돌린다. registry 조회도 `mode=rw`로 연다.
  - 선행 작업 셋: (1) route·journal 재증명·store header/head·registry open에 "복구하지 않고 판정 보류" 정책과 남은 deadline을 전달한다. (2) 업그레이드 인계 때 서버 쓰기의 소유권을 직렬화한다. (3) 배경 작업의 등록·종료·결과 기록을 한 경계로 묶는다.
  - 그다음 재스캔과 view 확인을 배경 회차로 옮긴다. 영속 기록과 settings 키는 바뀌지 않는다.
- **Hermes.** 설치 manifest가 `plugin.json`과 `plugin.yaml`로 갈리고, `pre_llm_call`이 cwd를 넘기지 않아 recall이 일어나지 않는다.

## 1.0.x 패치

번호는 권장 순서다.

### 1.0.x-2 resident 선행 요청

- **현재 동작.** fill은 문서 하나를 임베딩하고 store commit·검증이 끝난 뒤 다음 요청을 보낸다. 임베딩 중에는 Python이, commit 중에는 worker가 논다.
- **목표.** fill window에서 worker가 쉬지 않는다.
- **범위.** 다음 target의 요청을 이전 target의 commit·검증과 겹쳐 보낸다. protocol `1`과 요청 모양을 유지한다. content claim은 임베딩 동안 보유하고, deadline 뒤에 끝난 결과는 게시하지 않는다.
- **의존.** 없음. **크기.** M. **불변.** 없음.
- **합격(live).** service-engineering의 fill pass에서 `sync.profile`의 provider 시간이 pass 벽시계의 70% 이상이다(현재 약 45%). 새 카드 1장당 벽시계가 0.3초 이하다.

### 1.0.x-7 GPU 폴백 후속

- **범위.** CPU로 내려간 worker가 resident 수명 동안 CPU에 남지 않게 GPU 복귀 시도를 둔다(상한 있음). CPU 폴백의 thread 수를 성능 코어 수 이하로 둔다. 입력 하나의 결정적 실패와 GPU 실패를 구분한다.
- **의존.** 없음. **크기.** S. **불변.** 확인(worker 바이트 변경은 재봉인 대상이다).
- **합격(live).** 7일 동안 resident worker의 실행 상태가 GPU인 시간 비율이 99% 이상이다. CPU 폴백 중 recall p95가 목표의 1.5배 이하다.

### 1.0.x-8 운영 가시성

- **목표.** 멈춘 이유가 사용자에게 보인다.
- **범위.** 디스크가 가득 찼을 때 wake worker 재기동 루프를 막고 `candidate_storage_full`을 안내한다. 수명 주기 대량 삭제 가드가 보류한 run을 SessionStart 한 줄로 알린다. compile이 돌지 못하는 사유(`needs_extractor`)를 안내한다. 처음 보는 브랜치의 cold view 동안의 안내. 백그라운드가 번들을 찾지 못한 상태(`unavailable`)를 이벤트로 남긴다. 활성화 뒤 첫 backfill의 호스트 CLI 호출 규모를 setup 승인 단계에 적는다. embed runtime을 다시 준비했을 때 기존 설치가 재봉인되는지 재빌드되는지를 setup이 미리 알려 준다.
- **의존.** 없음. **크기.** M. **불변.** 없음.
- **합격(live).** 각 상태를 fixture로 만든 SessionStart에서 안내가 정확히 한 줄 나온다. 다음 프로젝트 온보딩(G8 포함)에서 사용자가 로그를 열어야 원인을 알 수 있던 정지가 0건이다.

### 1.0.x-9 시험 기반

- **목표.** 로컬 전체 검사가 20~30분이고, 지원 하한(Python 3.9)과 최신에서 같은 검사가 CI로 돈다.
- **범위.** 일반 `guard --kind test`의 파일 병렬도를 3~4로 올린다(자원 제한이 있는 작업과 단독 실행 규칙은 유지한다). Node 22·24 × Python 3.9·3.13 조합은 GitHub Actions에서 병렬로 돌고 로컬은 Python 3.9와 Node 한 버전으로 돈다. 시험 공백: 쓰기 때 현재 원문 판정의 경계 사례, 온보딩 중간 기록이 재부팅으로 `st_dev`만 바뀐 뒤 재개되는지, Hermes 선택 route 분류 뒤 import 실패, vector page 예산 경계.
- **의존.** 없음. **크기.** M. **불변.** 없음.
- **열린 결정.** 없음. 전체 검사의 파일 병렬도는 3이고, PR은 ubuntu Node 22와 macOS·시스템 Python 3.9로 돈다.
- **합격.** 로컬 전체 검사 벽시계 30분 이하. main CI 전체 조합이 연속 5회 통과한다.

### 1.0.x-10 문서와 릴리스 절차 정합

- **범위.** `docs/release.md`·`docs/release-agent-qa.md`를 현재 검증 방식에 맞춰 줄인다. `recipe_fingerprint`의 loader 문자열이 값이 아닌 라벨이라는 점을 적는다. 없는 진단 이름, minimal settings의 허용 키 5개 정합, `_render_context`의 비위키 행 분기를 확인한다. 저장소 자체 위키에서 없는 동작을 설명하는 카드를 삭제한다.
- **의존.** 없음. **크기.** S. **불변.** 없음.
- **열린 결정.** 없음. 설치본 agent QA 계약은 마이너 버전마다 도는 전수 점검이다(`docs/release.md`의 Q6).

### 1.0.x-11 방어 심화, 세션당 고정비

- **범위.** fixture provider seam 게이트의 temp-root 조건. reader 경로 `journal_directory(create=True)`의 경로 모양 검사. journal `_open`의 `mode=ro` 예외 전제를 단정으로 고정. fill call 범위에서 store header 검증 결과를 `schema_version`·`data_version`이 같을 때 재사용한다(카드당 약 10 ms).
- **의존.** 없음. **크기.** S. **불변.** 없음.
- **합격.** focused 시험. 고정비는 `sync.profile`의 storage 시간이 카드당 10 ms 이상 줄 때만 유지한다.

### 1.0.x-14 머신 간 중복 카드 정리

- **운영 근거.** 같은 원문에서 머신마다 이름이 다른 wiki 카드가 생겨 중복이 누적될 수 있다.
- **범위.** 1.0의 사후 dedup 스캔이 실제로 실행되는지 확인한다. 같은 원문 카드의 결정적 경로와 기존 중복 처리 기준을 정하고, 중복이 누적되면 SessionStart에 안내한다.
- **의존.** dedup 스캔 동작 확인. **크기.** M. **불변.** 확인(기존 카드·queue 계약 유지 여부를 판정한다).
- **합격.** 두 머신에서 같은 원문에 대한 카드 경로가 같고, 이름이 다른 기존 중복을 스캔이 발견한다. 누적 조건에서 SessionStart 안내가 나오고 정상 카드가 보존된다.

### 1.0.x-15 학습 유지보수의 전체 시간 상한

- **현재 동작.** 학습 유지보수 한 run은 전체 상한 1,800초(`selector_maintenance.MAINTENANCE_SECONDS`)에서 `maintenance_timeout` 실패로 끝나고 학습 준비 잠금을 반납한다. 다른 설치의 유지보수는 그 잠금을 기다리는 동안 `learning_prepare_busy`로 밀린다.
- **범위.** 상한이 live에서 지켜지는지 확인한다. 단계별 상한과 자식 프로세스 대기의 유계 timeout.
- **의존.** 없음. **크기.** S. **불변.** 없음.
- **합격(live).** 7일 동안 유지보수 run의 최장 시간이 상한 이하이고, 한 설치가 준비 잠금을 상한 넘게 쥐는 사례 0건.

## 롤아웃

### G8 mini

- **조건.** 1.0.18 이상이 이 Mac에서 업데이트 인계(새 버전 SessionStart 뒤 2분 안에 옛 버전 프로세스 0개)를 한 번 채운다. mini의 `claude`·`codex` 설치 경로(Homebrew 포함)와 `settings.json`·`config.toml`의 링크 여부를 먼저 확인한다.
- **절차.** S7 runbook 5절(M1~M8). store는 복사하지 않는다.
- **합격(live).** 새 기계에서 embed runtime 준비부터 첫 프로젝트 recall의 semantic 사용까지 수동 프로세스 개입 0회. mini에서 한 번의 업데이트가 위 인계 기준을 채운다.

## 1.1

### 1.1-1 대형 프로젝트 semantic 검색 구조

- **목표.** vector 100,000개 규모에서도 recall의 semantic 단계가 hook 예산 안에 끝난다.
- **현재 동작.** recall hook은 pin된 세대의 세트 가운데 vector arena가 포함한 것을 arena의 매핑된 행에서 점수 내고, arena에 없는 세트만 store에서 읽는다(`view_accel_search._arena_scores`). arena가 모든 세트를 포함하면 store vector를 읽지 않는다.
- **범위.** 카드 대표 vector는 사용하지 않고 resident 메모리 vector 검색(내용 주소 arena)으로 간다. 설계는 별도 문서에서 다루고 독립 리뷰를 먼저 진행한다.
- **의존.** 없음. **크기.** L.
- **불변.** 확인(store DDL에 색인을 더하면 저촉이다. resident 요청 종류를 더할 때 낮은 버전 resident의 동작을 판정한다. 파생 캐시는 세대 digest에 묶이고 없으면 exact로 돌아가야 한다).
- **합격(live).** service-engineering의 recall에서 semantic 사용 비율 99% 이상, p95가 목표 이하, exact 대비 상위 10개 겹침 9개 이상(표본 100건).

### 1.1-2 worker 안 batch 임베딩

- **목표.** 여러 chunk·문서를 한 번의 worker 호출로 임베딩한다.
- **범위.** `laya_local_embed_worker.mjs`의 batch 처리. 실행 방식 변경이므로 재봉인으로 넘어간다. 정체성(템플릿·최대 토큰·절단 없음)은 그대로다.
- **의존.** 1.0.x-2. **크기.** M. **불변.** 확인(worker 파일 이름과 요청 envelope을 유지한다).
- **합격(live).** 업데이트 뒤 재빌드 0회. 초기 빌드의 fill 처리량이 1.0.x-2 대비 1.5배 이상이다.

### 1.1-4 공유 content GC

- **현재 동작.** 여러 view가 공유하는 blob 본문·admission·attestation·원문 지문·chunk/embedding set은 지우지 않는다.
- **목표.** 어떤 view의 head·직전 세대에서도 닿지 않는 공유 내용을 회수한다.
- **범위.** 선택 sync의 owner·writer scope 안에서 게시·fill이 정상 반환된 뒤 같은 프로세스에서만 실행한다. journal이 선택한 store만 대상으로 한다. 유계 `BEGIN IMMEDIATE`마다 참조를 다시 확인하고 vector → embedding set → chunk → chunk set → attestation → admission → blob 순으로 지운다. head·직전·stage·delta·진행 중 fill 대상·compile intent·trust chain에 닿는 blob을 보호한다. 참조 없는 원문 지문과 소비가 끝난 compile intent 파일을 회수한다.
- **의존.** 1.1.5(ingest delta화), `writer_floor` 판정. **크기.** L(설계 문서와 독립 리뷰 선행). **불변.** 없음(DDL과 compile intent 키 집합을 유지한다).
- **합격(live).** service-engineering의 `source_fingerprints`가 225,612행에서 살아 있는 관측 수의 2배 이하로 준다. store 파일 크기가 30일 동안 카드 수 변화 비율 안에서 움직인다. GC가 돈 pass의 recall p95가 목표 이하다.

### 1.1-5 진단과 deferral 정확성

- **범위.** recall 거절 이벤트의 내부 고정 코드 필드. lexical 0건 recall의 reason은 `no_candidates`다. off-hook 자식 진입점 전체가 `ResourceDeferred`를 deferral로 끝내는지 전수 점검. `normal_writer_deadline`의 sync 분류. compile 중첩 worker의 실패 범주와 backlog 크기 필드.
- **의존.** 1.1.5(연결 worktree view 대기 분리). **크기.** M. **불변.** 없음.
- **합격(live).** 7일 이벤트에서 사유 없는 `failed`·`refused`가 0건이다.

### 1.1-6 recall·wiki 품질

- **범위.** verify defer 루프의 종점(`source_changed_before_verify`, `content_hash_mismatch`, `missing`의 분리). vector 대상에서 빠지는 카드(service-engineering 3,751장 중 568장)의 사유 분류와 대책. 긴 프롬프트의 `laya_selector_invalid_pool`. subagent·하네스 생성 프롬프트의 주입 기준.
- **의존.** 1.1-5. **크기.** M. **불변.** 확인(`.memvane/compile/wiki-pipeline.sqlite3`의 `verify_jobs`에 재시도 상태를 싣는 방식이 원장 DDL 계약에 저촉되는지 판정한다).
- **열린 결정.** subagent·하네스 프롬프트의 주입 기준. 판단 전에 이벤트 로그로 건수와 분량을 잰다.
- **합격(live).** verify 큐에서 14일 넘게 남은 행 0건. vector 대상에서 빠진 카드 비율이 5% 이하이거나 사유별 건수가 이벤트에 남는다.

### 1.1-7 설치 수명 주기 마무리

- **범위.** 해제된 설치 디렉터리의 미리보기와 승인 삭제. uninstall이 지우는 범위의 정의. 플러그인을 제거·비활성한 뒤 남는 pending wake와 resident·monitor의 종료. 레지스트리의 이전 tombstone, 사라진 worktree 행, 조회 경로 Git 호출의 예산. 학습 runtime 세대 GC가 pending 세대를 지우지 않는지 확인.
- **의존.** 없음. **크기.** M. **불변.** 확인(레지스트리 DDL을 유지한다).
- **합격(live).** 플러그인을 비활성한 뒤 10분 안에 MemVane 프로세스가 0개다. 해제된 설치 디렉터리가 승인 삭제 뒤 0개다.

### 1.1-8 시간 예산

- **목표.** 사용자당 lock을 한 번에 쥐는 시간에 상한이 있고, resident 교체 중 vector 폴백 구간이 5초 이하다.
- **범위.** vector window를 여러 프로젝트가 나눠 쓰도록 쪼갠다. embed runtime 준비의 `npm ci`·모델 다운로드를 사용자당 lock 밖으로 옮긴다. resident 교체를 make-before-break로 바꾸고 메모리 admission이 막으면 break-before-make로 돌아간다.
- **의존.** 1.1.5(sync owner 점유 계측), 1.1-3. **크기.** L. **불변.** 확인(resident 교체 절차가 `successor.lock`·protocol `1`의 의미를 바꾸면 저촉이다).
- **합격(live).** 10개 프로젝트 환경에서 편집부터 게시까지 p95 2분 이하. 업데이트 중 `laya_service_preparing` 폴백 recall이 5초 구간 밖에서 0건이다.

## 1.1 이후

| 항목 | 크기 | 불변 | 다시 꺼낼 조건 |
|---|---|---|---|
| 세션 위치와 무관한 recall(미온보딩 루트, 프로젝트 간 편집) | L | 확인 | 1.1-7 뒤. 설계 문서 선행 |
| 연결 worktree의 카드 수명 주기 | L | 확인 | 위 항목 뒤 |
| 대시보드 카드 편집·알림 ([설계](design-local-web-ui.md)) | S~M | 확인 | 1.1-7 뒤 |
| 도메인 `domain/` 층 실체화 | L | 없음 | 패치 릴리스 간격이 1주 이상으로 안정된 뒤. 도메인 단위로 나눈다 |
| 원문 소실 보류(`held_missing`)와 삭제 receipt | L | 확인 | 삭제 근거를 store에서 찾아야 하는 사례가 생길 때 |
| 코드 구조 신호를 쓰는 recall([설계](design-code-structure-recall.md)) | L | 없음 | 카나리와 service-engineering에서 편집 recall이 놓친 직접 import 이웃의 정답 카드를 확인하고, 게시된 출처 또는 명시적 문서 인용으로 연결할 수 있을 때 |
| Python 하한 3.9 → 3.11 | M | 없음 | 1.1.4 다음의 별도 버전. 훅은 bare `python3`을 실행하고 macOS 시스템 Python이 3.9이므로, `hooks/run-hook`의 버전 검출·설치 안내와 CI 행렬(시스템 3.9 → 3.11)을 같은 버전에서 바꾼다. 그 전까지 새 모듈은 3.9 문법(PEP 604는 `from __future__ import annotations`, `match`·`except*` 금지)을 지킨다 |

## 2.0 후보

1.x 불변 목록을 바꾸는 항목이다. 지금은 열지 않는다.

| 항목 | 저촉 지점 |
|---|---|
| 학습 큐와 dispatcher lease 분리 | wake 큐 DB의 위치·DDL, lock 이름. 1.1-3 뒤에도 경합이 실측될 때 |
| lock 범위 축소(`provider.lock`을 설치 단위, sync owner를 프로젝트 단위) | lock 이름과 위치. 1.1-8로 부족할 때 |
| 같은 store 안의 임베딩 정체성 교체(모델·chunker 변경 뒤 store 유지) | route·build·journal의 profile 결속. 지금은 재빌드다 |
| store 안의 영속 근사 검색 색인 | store DDL. 1.1-1의 파생 캐시로 부족할 때 |
| resident protocol 번호 변경이 필요한 검색·batch 위임 | protocol `1`, service 파일 |
| `provider-reattest.json` v1 모양의 변경·폐기 | 1.0.3 이후 호스트가 읽는 기록 |
| 학습 끄기를 한 키로 묶는 설정, hook 지연 목표 설정 등 새 settings 키 | settings 허용 키 집합 |
| 영속 이름 정리(`laya_*.mjs`, wake kind `laya-sync`·`laya-compile`, `laya-install.lock`, `schema3` 식별자) | 파일·kind·lock 이름 |

## 하지 않는 것

| 항목 | 이유 |
|---|---|
| frontmatter 없는 카드 writer | frontmatter 원문 지문을 유지한다 |
| recall 쪽 trust 규칙 변경 | 현재성은 쓰는 쪽이 맡는다 |
| 새 lock으로 공유 content GC 보호 | 그 lock을 모르는 버전에는 효력이 없다 |
| store의 WAL 전환, 단일 FTS + 세대 필터 | rollback journal과 view별 head FTS를 유지한다 |
| retired-wiki 보관본 자동 삭제 | 자동 삭제가 없다 |
| 기존 카드 일괄 재작성, 지문 없는 카드의 소급 백필 | 명시 요청이 있을 때만 한다 |
| 다른 메이저의 state를 읽거나 옮기는 코드 | 메이저가 다르면 다시 온보딩한다 |
| 설치본 전수 QA를 매 출시의 병합 조건으로 쓰는 것 | 병합 전 검사와 출시 뒤 smoke로 검증하고, 전수 QA는 마이너 버전마다 돈다 |
| 여러 문서를 모은 엔티티 허브 카드, 카드 안의 유효 구간 이력 | 검수·삭제가 카드 하나에 원문 몇 개를 전제하고, 원문이 우선하며 카드는 원문의 현재 상태를 요약한다 |
| 병렬 에이전트의 카드 직접 편집, LLM의 위키 전체 정리 패스 | 게시는 잠금 아래 단일 writer가 하고, 위키 크기에 비례하는 반복 유료 호출을 두지 않는다 |
| 여러 단계 에이전트 탐색으로 recall | hook 시간 예산 안에 끝나지 않는다 |
| 원시 세션 기록에서 위키 자동 갱신 | 세션 결론은 수동 `wiki-compile`의 압축 요약이나 컬렉션에 저장한 노트(편집 hook이나 sync가 수집)로만 들어간다 |
| Managed Agents 기반 위키(원격 memory store·세션·environment) | 위키 생성은 사용자 계정의 host CLI로 로컬에서 돌고, hook 경로는 Python 3.9 하한에서 돈다 |

## 관찰

| 항목 | 다시 꺼낼 조건 |
|---|---|
| CPU 병목의 Rust 부분 도입 | 1.0.x-2·3과 1.1-1 뒤에도 Python 연산이 단계 시간의 절반을 넘을 때 |
| 중첩 프로젝트 온보딩, 다른 기계로 store 복사 | 요청이 있을 때 |
| Hermes의 SessionStart 안내 통로, 편집 뒤 컨텍스트 주입 | Hermes가 해당 hook 반환값을 쓰게 될 때 |
| `npx skills add` 설치 진입점 | installer 수명 주기 설계가 선행한다 |
| 카드 유효 구간, 카드 간 모순 lint(dedup 판정에서 모순을 함께 묻는 안 포함: 원장 형식이 바뀌고 recall 반영 설계가 따로 필요하다), stale 전파, 주입 효과 평가 지표(고정 질문 세트로 recall 켬·끔을 비교하는 안 포함: 유료 호출이 들고 합성 코퍼스가 먼저 필요하다) | 사용자가 다시 다루기로 정할 때 |
| embed runtime 세대 GC 자동화 | `gc-index-runtime`으로 부족할 때 |

## 열린 결정

1. `writer_floor` 인상의 형태.
2. subagent·하네스 프롬프트 주입 기준(1.1-6).
3. 프로젝트 settings의 `diagnostics`를 켜 둘지.
4. 임베딩 모델 리비전 갱신과 재임베딩. 다운로드 주소는 고정 sha256과 같은 상류 리비전(`a0f9bb7a85ab…`)에 묶여 있고, 상류 main의 파일은 그 뒤에 바뀌었다(커밋 제목 "Updated model to include dense layers"). 두 파일의 임베딩 차이가 검색 품질에 무엇을 뜻하는지는 확인되지 않았다. 새 리비전으로 올리면 임베딩 정체성이 바뀌어 모든 store를 다시 임베딩해야 한다. 상류가 고정 리비전을 지울 때의 둘째 원천을 둘지도 여기서 정한다.
5. Hermes 프로필의 `config.yaml`이 심볼릭 링크일 때. 지금은 `O_NOFOLLOW`로 거부하고 Hermes 내장 기본 모델로 폴백하며 사유를 `compile.extractor` 이벤트에 남긴다. dotfile 관리자가 링크로 두는 경우를 허용할지 정한다.
