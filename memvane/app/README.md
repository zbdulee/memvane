# 앱 진입

setup, wake dispatch와 process 진입을 연결한다. 자식 프로세스는 entry/run.py를 사용한다.

capture supervisor는 45초 제한 뒤 TERM을 보내고 최대 5초 뒤에도 살아
있으면 kill한 후 회수한다. worker의 정상 처리 상태는 worker 이벤트를
사용하며 supervisor가 `lost`로 중복 기록하지 않는다. 연결 worktree 세션의
pool이 main head와 다르면 worker가 main view를 한 번 더 검색한다. 검색은 시작
30초 안에 끝나고 남은 15초(`STORE_RESERVE_SECONDS`)는 저장에 쓴다.

구현: `runtime_dispatch.py`, `setup_entry.py`, `setup_activation.py`, `wake_entry.py`.

위키 wake 보류 이벤트의 `compilePass`는 해당 회차 워커가 보고한 처리 건수, 잔여 원문 건수와 고정 보류 코드만 담는다. 이 집계는 진단과 화면 표시에 쓰인다.

실패한 wake의 진단과 `wake.drop` 이벤트는 그 프로젝트의 설치 route로 남긴다(`_install_route`). 선택 전 설치는 `update` route가 `legacy`이므로 `recall` route가 `preview`일 때 그것을 쓴다. 진단은 설치 ID·journal·state root가 wake의 target과 같고 프로젝트가 동의했을 때만 만들며, 이벤트에는 진단 ID만 남는다.

`wiring.learning`은 기존 요청 파일의 selector 재시도를 먼저 확인한다.
아직 하한 전이거나 owner가 바쁘면 wake를 유지하며 일반 학습 step도
실행한다. wake 처리 중에는 자기 행을 긴 delay로 재예약하지 않는다.

- `setup_entry.py`는 인자를 해석하고 승인 플래그를 확인한 뒤 `install.api`의 온보딩 동작을 부른다.
- `setup_activation.py`는 `install.api.finalize_initial_build`에 app의 `laya-sync` dispatch 확인(`runtime_dispatch.resolve`)을 `resolve_sync_target` port로 넣는다.
- 온보딩 단계의 재실행 규칙은 `memvane/install/README.md`의 "온보딩 단계의 재실행"을 따른다.
