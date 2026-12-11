# Resident service

설치별 provider worker와 요청을 사용자 단위 서비스에서 관리한다.

구현: `bundle_lifecycle.py`, `embed_resident.py`, `resident_service.py`.

서비스는 idle 상태로 끝나지 않는다. 대신 tick마다 서비스 root와 lease 파일이 처음 잡은 것(같은 경로·device·inode)인지 다시 확인하고, 사라지거나 바뀌면 worker를 drain한 뒤 종료한다(`resident.drain` 이벤트 reason `service_root_changed`).

서비스의 기존 30초 번들 점검 tick에서 설치 전용 색인 정리 후보를 확인한다. 증거와 파일 범위는 `memvane/install/README.md`의 사라진 프로젝트 계약을 따른다.

MemVane을 켠 호스트가 하나도 없으면 서비스는 drain하고 끝나며 successor를 띄우지 않는다(reason `bundle_uninstalled`). 판정은 30초 간격의 번들 확인에서 한다: Codex·Claude·Hermes의 설치 기록을 전부 읽었고 켜진 번들이 0개인 상태가 `host_bundle.UNINSTALLED_GRACE_SECONDS`(300초) 넘게 이어졌을 때만이다. 읽지 못한 기록은 아무것도 철회하지 않고, 유예는 호스트가 한 버전을 내리고 다음 버전을 설치하는 사이를 넘긴다. 확실히 꺼진 것만 꺼진 것으로 센다: Codex 목록이 비었는데 `config.toml`이 MemVane을 켜 두었으면(이 프로세스의 PATH에 `codex`가 없는 경우) 모름이고, Claude 목록에 MemVane이 설치돼 있으나 꺼진 행이 있으면(프로젝트가 켤 수 있다) 모름이다.

실행 번들이 사라지거나 최신 설치 버전이 아니면 기존 요청과 worker를 drain한 뒤 기존 successor lock을 통해 새 번들에 인계한다. 설치가 진행 중이면 새 번들을 확인할 때까지 lease를 보유한다. 모델 worker는 해당 설치의 provider 증명을 통과한 뒤에만 시작한다. 임베딩 클라이언트는 호환되는 신버전 resident에 연결할 수 있다.

1.1.16 이상 학습 클라이언트는 호환되는 신버전 resident를 확인하면 즉시 fallback한다. `laya_service_newer_bundle`은 추론 클라이언트에서 `version_mismatch`로 매핑된다. 이 코드로 매핑되는 `laya_service_protocol_mismatch`와는 recall 이벤트의 `selectorHostReason` 값으로 구분한다. 서명 불일치, 세부 사유 없는 worker 응답, 1.1.15 이하 클라이언트의 기록에도 같은 fallback이 나타날 수 있다. `selectorHostReason`이 없는 행은 세부 원인이 미분류다.

기동 직전 증명에서 거부되거나 증명 파일을 읽지 못하면 그 설치의 상태와 재시도 횟수만 기록한다. 같은 모델을 쓰는 다른 설치는 자신의 증명으로 기동할 수 있다. 공유 worker의 재시도 횟수는 모델 프로세스의 기동 실패와 관측된 비정상 종료로만 증가한다. resident는 공유 socket 옆의 `w-<24 hex>.sock.resident.state`에 그 횟수와 시각을 기록하고 재시작 때 남은 기한을 복원한다. 모델 기동에 성공하면 공유 횟수는 0이다. 미래 시각의 공유 실패를 복원하면 횟수 0을 원자적으로 기록한다. 공유 재시도 기한을 기다리는 새 프로젝트는 남은 시간과 5분 중 짧은 쪽에 채택을 예약한다. `adopt` 요청은 아직 만료되지 않은 공유 재시도 예약을 앞당기지 않는다.

설치 socket 옆의 `.resident.state`는 1.x 진단 행이다. 공유 기동 실패를 설치에 표시할 때는 기존 로컬 증명 횟수를 담은 증명 기록을 진단 파일의 inode와 수정 시각에 연결해 먼저 저장한다. resident는 현재 진단 파일에 연결된 기록에서만 설치의 증명 횟수를 읽는다. 구버전이 진단 파일을 교체해도 이전 파일의 횟수가 이어지지 않는다. 자원 보류는 유효한 설치별 증명 횟수만 유지한다. 별도 증명 기록이 없는 구형 `resource_deferred` 행은 짧은 자원 대기만 적용한다. terminal 증명 실패는 기록 시각에서 한 시간 뒤 다시 시도하고, 서비스는 남은 기한과 5분 중 짧은 시간 뒤 설치 상태를 확인한다. 벽시계가 기록 시각보다 이르면 저장된 대기를 만료로 취급한다. 구버전(1.1.1)은 0이 아닌 증명 횟수를 가진 `startup_failed` 증명 기록을 거절하므로, 다운그레이드 시 해당 설치의 `adopt`가 다음 재시도 창까지 늦어질 수 있다.

호스트 설치 경로 밖의 플러그인 사본(dev worktree 등)은 live 서비스를 띄우거나 교체하지 않고, 프로젝트를 등록하거나 adopt를 요청하지도 않는다(`ResourceDeferred` `live_write_requires_plugin_cache`). 그 사본의 recall은 lexical 결과로 답한다.

`api.inspect_owner_state(manifest)`는 상태 화면용 읽기 전용 조회다. socket `probe` 결과, 설치별 기록(`.resident.state`와 연결된 `.proof-*`, 다음 증명까지 남은 시간: 무효 증명은 기록 시각에서 3,600초), 공유 worker 기록(`w-<24 hex>.sock.resident.state`, 재시도 지연)을 돌려준다. `_failure_decision`과 달리 소진된 기동을 기록하지 않고 owner lock을 시험하지 않으며 서비스 root를 만들지 않는다.
