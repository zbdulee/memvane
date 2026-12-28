# 1.1.19 학습 코드 도달성 점검

검토 기준은 전역 Selector 브랜치를 포함한 `82e7609b`다. 아래 후보 파일은 모두 설치 코드 식별자에 포함되므로 제품 코드와 시험을 보존한다.

## CGC 영향

작업트리 경로로 제한한 CodeGraphContext의 함수별 호출 간선과 모듈별 import 조회를 저장소 전체 `rg` 검색으로 대조한다. 검색 범위에는 문자열 진입점과 patch, `entry/run.py`의 TARGETS, hooks, Hermes adapter, skills, scripts, tests/support, 문서 및 경로 기준선이 포함된다. 표의 시험명은 `memvane/learning/tests/` 기준이다.

| 후보 | 제품에서 확인한 호출 | 시험에서 확인한 호출 |
|---|---|---|
| `pool.expand` | 없음 | 없음 |
| `capabilities.preflight` | 없음 | `test_context_learning_teacher` |
| `calibration` | `policy`·`check`가 내부 `_number`를 사용한다. 외부 진입은 없다. | `test_context_learning_calibration` |
| `learning_retry.wait_pending` | 없음. 결과 필드 `learning_retry`는 `shared`·`shared_dispatch`가 별도로 쓴다. | `test_context_learning_evaluation_queue`, `test_context_learning_coordination` |
| `resident.predict`, `stop`, `_launch`, `_worker`, `main`, `_socket_ready`, `_protocol_compatible` | 레거시 분기 내부 호출만 있다. `_launch`가 문자열 모듈 진입점 `main`을 실행하며 `main`이 `_worker`를 부른다. | 레거시 분기 직접 호출 없음 |
| `resident._read`, `_write`, `_same_owner` | 세 함수 모두 `inference_service`가 현재 서비스의 연결과 메시지 처리에 쓴다. `_hash`, `_cancelled`, `_request_window`도 공유한다. | `test_inference_service_119`, `test_context_learning_inference_service`, `test_warm_lifecycle_112`가 공용 함수 경로를 다룬다. |
| `runtime_installer.reattest_active`, `runtime_setup.managed_install_plan` | 없음 | `scripts/context_learning_runtime_installer.py`, `scripts/context_learning_runtime_setup.py` |
| `offline.delete_case` | 없음. 범위 밖 CLI는 이 모듈의 다른 함수를 import한다. | `test_context_learning_offline`, `test_context_learning_transport`, `test_context_learning_laya_raw`, `test_context_learning_dataset`, 스크립트 `context_learning_cycle`, `context_learning_shared_local`, `context_learning_teacher_budget` |
| `prequential.evaluation_rows`, `teacher_hosts.resolve_executable` | 없음 | 없음 |
| `teacher.require_tool_free_transport` | 없음 | `test_context_learning_teacher` |
| `wiki_card_budget.selector_tokenizer` | 없음 | `test_wiki_card_budget` |
| `global_selector._project_uses_global` | 별칭을 읽는 곳은 없다. 원본 `global_selector_read.project_uses_global`의 호출은 별도다. | 없음 |
| `host_inventory._file_evidence`, `_node_evidence` | 없음 | `project/test_local_learning_settings.py` |
| `selection_port.indexed_revisions`, `pool_rejection`, `candidate_rows`, `apply_selection` | 없음. `candidate_id`는 이 중 두 함수에서 사용한다. 게시된 행을 처리하는 두 함수는 `selection_read`, `seam`, `learning.api`에서 사용한다. | `test_learning_selection_port` |

그래프의 이름 기반 간선은 실제 수신자를 확인한다. 예를 들어 `warm_lifecycle.attempt`의 `predict`는 인자로 받은 콜백이고 `resident.predict`를 참조하는 코드가 없다. `calibration.groups`에 연결된 UI 등의 간선은 정규식 매치의 `groups()`다. 상대 import와 객체의 속성 참조는 그래프가 누락할 수 있으므로 위 표에는 소스에서 확인한 결과를 사용한다.

## 저장 식별자와 업데이트 비용

- `inference_identity.code_identity`는 `memvane` 아래 모든 Python 파일의 상대 경로와 바이트 해시를 묶는다. 후보 파일을 하나라도 삭제하거나 편집하면 결과가 달라진다. `_record`가 기록한 `laya-inference-proof.json`은 `admit` 및 서비스의 `IdentityCache`에서 현재 코드와 대조한다. 옛 영수증은 `inference_identity_changed`로 거부되고 로컬 합성 추론 증명을 다시 준비해야 한다.
- `project_scope._binding`과 `project_learning_setup`의 결속, `learning_profile.proposal`의 프로필에 같은 코드 식별자가 들어간다. `project_scope.require`와 `learning_profile._check_scope`가 기존 승인과 대조한다. 설치별 결속은 `project_scope._code_snapshot`의 코드 목록도 비교한다. `adapter_binding._local_code`의 파일 목록은 `memvane`, `entry`, `hooks`의 파일 바이트를 포함한다.
- v1.1.18도 같은 추론 영수증과 프로젝트 결속에 코드 해시를 기록한다. 공식 설치에서 갱신 요건을 충족하면 기존 권한으로 결속을 갱신하는 경로가 있다. 그 요건을 충족하지 못하면 기존 승인만으로는 학습·평가를 진행할 수 없다. 파일 변경 자체가 저장된 모델 파일을 바꾸지는 않는다.
- 현 추론 서비스는 자체 `service.sock` 경로를 사용한다. 태그 v1.1.18의 `laya-resident.sock` 및 PID·lease 이름은 레거시 모듈 내부에서만 읽는다. 레거시 worker는 90초 동안 연결이 없으면 종료하고 자기 소켓 inode가 맞을 때 소켓과 PID 파일을 지운다. 비정상 종료가 남긴 레거시 소켓은 현 서비스가 무시한다. 실제 설치의 프로세스는 조사 대상에서 제외한다.

코드·시험 삭제는 0줄이며 새로 참조가 끊긴 코드도 없다. 삭제는 설치의 영수증·결속 갱신 비용을 함께 검증할 수 있는 릴리스 작업에 묶는 것을 권장한다.
