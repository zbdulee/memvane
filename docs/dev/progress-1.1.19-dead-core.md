# 1.1.19 미사용 코드 점검

## CGC 영향

CodeGraphContext의 worktree 경로로 호출 및 import 관계를 조회하고, 추적 파일의 심볼·모듈명·하이픈 표기·patch 문자열을 대조한다. 진입점은 `entry/run.py`의 TARGETS, hooks, Hermes 어댑터, 스킬, 스크립트, 패키지 명령, UI와 시험 지원 코드를 포함한다. 동명 심볼의 간선과 상속된 메서드의 누락은 소스에서 판별한다.

| 범위 | 제품 경로 | 시험 경로 |
|---|---|---|
| 컴파일 큐 | `queues.py`의 `append_jobs`, `claim_jobs`, `finish_claim`, `recover_dead_claims`가 원본 큐를 쓴다. v1.1.18도 같은 테이블을 쓴다. | `test_pipeline_store`의 별도 옛 API 검증을 제외한다. `test_v1_migration`과 `test_compile_loop_110`은 현재 claimer를 써서 직전 릴리스의 큐 행과 재생성 영수증을 검증한다. |
| View 검색 | recall과 위키 검색은 `search`와 `search_exact`를 부른다. FTS 갱신은 `apply_mapped_head_changes`를 쓴다. | `test_view_vectors`, `test_view_vector_budget`, `test_view_review_regressions`, `test_excluded_cards_110`, `test_vector_arena_110`, `test_vector_accel`, `test_s_vectors`, `test_s_source_content`에서 삭제 심볼을 쓰는 부분을 걷어낸다. |
| View 세대 | `_rows_publish`가 정상 세대를 쓴다. 과거 rollback 세대에 쓰인 physical FTS deferral seal은 `_rows_verify`가 읽는다. | `test_view_generations`, `test_s_incremental_publish`, `test_s_card_sources`, `test_s_scale`, `test_s_vectors`의 게시·수집·커버리지 검증을 유지한다. |
| 런타임 | 설치 경로는 `provision_new`와 `select_generation`을 쓴다. journal은 `verify_attested_files`를 쓴다. | `test_runtime_durability`, `test_runtime_generation_review`의 새 머신 provisioning과 세대 검증을 유지한다. |
| Resident | 제품의 owner lock 검사와 socket probe가 살아 있다. | `test_embed_resident`의 복원 대기 전용 시험 두 건을 제외한다. `test_resident_service`는 실제 socket 해제를 기다린다. |
| 컴파일 기본 설정과 QA CLI | 컴파일 기본값은 settings API에 있다. QA 예약은 runtime admission이 수행한다. | 이름이 비슷한 `test_compile_defaults`는 제품 settings와 extractor 진입점을 검증한다. runtime QA 시험은 예산을 초기화한 뒤 실예약과 동시성을 검증한다. |

`compile_jobs`의 스키마와 일반 게시·검색의 데이터 형식은 유지한다. `wiki_init`는 폴더 이동 문서에 별도 수동 실행 경로로 명시되어 있고, 학습 installer의 동명 rollback은 학습 트리에 속한다.

레거시 키 여섯 개는 파일에 있을 때 미지 키와 같은 처리 결과를 낸다. 설정 파일은 읽힐 때 수정되지 않는다. Dashboard API의 `rawKeys`에는 설정 파일의 키가 들어가고, 편집 가능 필드는 이름·제외 경로·진단으로 제한된다. 미지 키처럼 최소 설정 검증을 통과하지 않으므로 대시보드에서 편집할 수 없다. stdin 정규화 명령은 정규화된 여섯 값을 출력하므로 기본값과 정규화 코드를 보존한다.

## 리뷰 확인 범위

`provision-index-runtime`이 쓰는 `provision_new`는 손상된 활성 포인터를 대체하고, 다음 복사 전에 잠금 아래 중단된 staging 디렉터리를 정리한다. provider fixture는 합성 Node·모델로 두 동작을 각각 검증한다. 활성 포인터의 손상 처리나 staging 순회 중 하나를 제거하면 Python 3.13과 시스템 Python 3.9에서 해당 시험만 실패한다. FTS 중단 시험은 제품의 mapped writer로 head와 rowid map을 함께 쓰고, resident 해제 시험은 소켓 부재와 owner lock 해제를 함께 기다린다.

`_check_expected`의 제품 호출부는 `_seal` 한 곳이다. `_seal`의 유일한 호출부인 `provision_new`는 모델 digest를 넘긴다. 과거 rollback 세대의 physical seal 판독은 유지한다. `qa_budget_initialize`, `qa_budget_status`, `reserve_qa_budget`은 QA 원장의 한도·손상·동시 예약을 검증하는 `test_qa_model_call_budget`이 사용한다. 실제 provider 예약은 `runtime_admission.provider_popen`에서 `reserve_from_env`를 직접 부른다.
