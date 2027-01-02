# 공통 도구

경로, 자원 보류, 시간 예산과 파일 identity를 제공한다.

`bundle_paths.py`는 실행 중인 플러그인 루트와 그 아래 provider 파일의 상대 경로(provider·worker·chunker), `providerRelativePath` 접두사 검사를 정의한다. 이 값은 attestation과 artifact 기록에 그대로 들어가므로 다른 도메인은 문자열을 다시 쓰지 않고 이 이름을 쓴다.

`claude_install_root`는 Claude 설치 기록의 `installPath`를 판정하는 한 곳이다. Claude 프로필의 `plugins`가 계정의 `~/.claude/plugins`를 가리키는 링크면 기록에 프로필 경로가 남는다. 경로의 링크를 직접 따라가 실제 위치가 정확히 `<plugins>/cache/<marketplace>/memvane/<version>`일 때만 그 실제 경로를 준다. 캐시 폴더나 그 아래의 링크, 현재 사용자나 root가 소유하지 않은 링크, 끊기거나 도는 링크, 다른 위치는 `claude_install_path_unsafe`로 거절한다. `linked_plugins_home`은 `plugins`가 계정 폴더로 이어지는 프로필을 계정의 Claude 폴더로 바꾼다.

프로젝트 폴더 아래의 폴더는 `paths.py`의 `make_folder`(큐 경로만 알면 `make_compile_folder`)로 만든다. 한 단계씩 만들고 프로젝트 폴더 자체는 만들지 않으므로, 옮겨진 프로젝트의 옛 경로를 기억한 worker가 그 경로를 다시 만들지 않는다. 프로젝트 안에서 `mkdir(parents=True)`를 쓰지 않는다.

구현: `atomic_rename.py`, `bundle_paths.py`, `cooldown.py`, `errors.py`, `hook_budget.py`, `memvane_execution_guard.py`, `memvane_paths.py`, `memvane_version.py`, `package.py`, `paths.py`, `persistent_identity.py`, `process.py`, `resource_deferred.py`, `safe_rmtree.py`.
