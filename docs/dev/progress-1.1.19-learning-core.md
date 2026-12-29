# 학습 공용 경로와 보정 API

실행 중인 번들의 학습 어댑터는 `bundle_adapter.adapter_path()`에서 찾는다. `running_adapter()`는 같은 모듈에서 해석한 경로를 돌려준다. 이 시점은 저장된 `trainerArgv`와 결속 기록을 대조할 때 쓰는 문자열에 영향을 준다. `tests/structure/context-map.json`은 어댑터의 상대 경로를 고정하고 `v1_guard.py`는 경로가 없으면 G1 오류를 낸다.

개발 가드의 명시적 보정은 `memvane.runtime.api`의 보정 창 로드, 자원 판정, 보정 해시를 사용한다. 짧은 검사 제한, 시작 전 거절, 진행 기록 이후의 중단은 기존 가드의 결과 처리 경로를 따른다.

학습 worker와 개발 가드는 `memvane.runtime.api.resource_report`로 자원 관측을 요청한다. 일반 teacher는 호출할 때마다 이 API를 찾는 `general_teacher.resource_report`를 쓰고 기본 teacher도 같은 함수를 사용한다.

학습 상태 디렉터리 검사와 잠금의 구현은 `memvane.kernel.atomic_rename`에 있다.

공유 학습 루트 검증, 추론 인자, 정책, 동의와 SQLite 연결은 `shared_root.py`가 담당한다. 읽기 전용 검증은 같은 모듈의 `ContextVar`를 통해 정책과 DB에 적용된다. `shared.py`는 CLI와 lease를 상속받은 워커의 진입점을 담당한다. `shared_run.py`가 pass와 후보 적용 연결을 맡는다. 사례 변환과 채점은 `shared_cases.py`에, 후보 회귀 판정은 `shared_train_rules.py`에 있다. 호출부는 정의 모듈을 사용한다.

## CGC 영향

CodeGraphContext의 worktree 경로 지정 호출·import 조회를 소스 검색과 대조한다. `_policy`와 `_db`는 동명 함수가 여러 곳에 있다. `shared_*`의 `_meta`·`_put_meta`처럼 별칭을 거치는 호출은 import와 함수 본문에서 확인한다.

| 경계 | 제품 호출부 | 테스트 호출부와 대역 |
|---|---|---|
| 학습 상태 검사와 잠금 | `learning_profile`, `learning_queue`, `training_cursor`, `candidate_apply`, `candidate_rollback`, `global_selector`, `global_selector_apply`, `global_selector_read`, `inference_service`, `default_enrollment` | `test_learning_lease_aliases.py` |
| 개발 가드 보정 | `development_guard.run_job → _run_job`, `_run_job → violation` | `tests/guard/development_guard_test.py`, runtime의 `test_calibration_capability.py` 및 `test_calibration_policy.py` |
| 학습 자원 보고 | `automatic_staging`, `general_teacher`, `default_teacher`, `global_selector`, `local_cycle`, `project_worker`, `resident`, `shared_dispatch`, `shared_run`, `shared_train`, `project_learning_setup`, `development_guard` | 학습 admission·worker·selector·갱신 검사, LP-1, 이전 번들 fixture와 runtime 보정 검사 |
| 현재 어댑터 경로 | `selector_heal`, `host_self`, `project_scope`, `runtime_activation`, `default_enrollment`, `default_renewal_plan` | host inventory·selector rebind·default enrollment·selector 유지보수·갱신 시험과 `renewal_fixture.py`·`old_bundle_121.py` |
| 추론과 등록 | `inference_service._policy`, `live_select.choose`, `bundle_adapter.running_adapter`, `shared_root.inference_argv`, `shared_root._policy` | `test_adapter_update_119.py`, `test_host_inventory_119.py`, `test_inference_service_119.py`, `test_context_learning_inference_service.py`, `test_context_learning_selector_heal_rebind.py`, `context_learning_inference_argv.py` |
| 공유 루트·정책·동의 | `learning.api`, `wiki_card_budget`, `default_enrollment`, `project_learning_setup`, `learning_profile`, `project_worker`, `shared_dispatch`, `shared_run`, `shared_queue` | 프로젝트 등록·공유 학습·visibility·selector·이전 번들 검사 |
| 공유 DB·메타데이터 | `shared_cases`, `shared_queue`, `shared_train`, `automatic_staging`, `prequential`, `candidate_apply`, `candidate_close`, `case_rotation`, `project_worker`, `general_teacher`, `default_teacher`, `invariants` | 후보 적용·teacher·학습 worker·편집 및 정리 검사, `tests/support/crash.py`의 커밋 경계 관측 |
| 학습 실행 | `local_cycle.VerifiedLayaTrainer.__init__`, `automatic_staging._trainer`, `shared_train.train_due`, `shared_train.observe_trial`, `global_selector._make_trainer`, `context_learning_auto.run`, `context_learning_cli.execute` | `test_context_learning_local_adapter_binding.py`, `test_context_learning_project_worker.py`, 공유 학습 scenario 스크립트, `renewal_fixture.py` 및 이를 사용하는 프로젝트·갱신·출시 이력 테스트 |
| 공유 사례·큐·채점 | `seam`, `general_teacher`, `selection_read`, `inference_service`, `global_selector_read`, `manual_selection`, `training_source`, `prequential`, `candidate_apply`, `automatic_staging`, `project_inspection`, `shared_train`, `shared_run` | capture·visibility·후보 채점·학습 출처·holdout·quality retention·공유 학습 scenario |
| 학습 pass·워커 진입 | `learning.api`, `project_worker`, `shared`, `shared_run`, `shared_dispatch` | `test_learning_full_worker.py`, `test_m08_worker_request.py`, `test_context_learning_laya_route.py`, `test_global_selector_schedule_1118.py`, `test_cycle_results.py`, LP-1과 이전 번들 fixture |
| 구조 검사 | `tests/structure/v1_guard.py`의 `main → inspect` | `static.test.mjs`와 `guard-rules.test.mjs` |

`project_scope`, `runtime_authorization`, `adapter_binding`, `project_learning_setup`, `default_renewal_plan`은 다른 번들의 절대 경로와 파일도 확인한다. 이 경로 판정과 영속 기록을 읽고 쓰는 경계는 기존 모듈에 있다.
