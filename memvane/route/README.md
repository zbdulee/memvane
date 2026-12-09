# Route

프로젝트 route 기록과 settings 정체성·색인 루트를 검증한다. route 선택은 journal이 담당한다.

구현: `index_host_route.py`, `host_bundles.py`(호스트 번들 혼재 차단 및 `host-inventory/*.json` 캐시·`bundle_fingerprint`).

`check_host_bundles`는 설치된 모든 호스트 번들이 marker(기본 `WIKI_DISCARD_TRASH_SUPPORT`)를 선언하는지 확인하고 `(roots, fingerprint)`를 준다. `mode='fresh_and_cache'`는 공식 `plugin list --json`(120초)을 실행하고 실행 전후 `records_stamp`가 같을 때 캐시를 쓴다. `mode='cached_exact'`는 CLI를 실행하지 않고 `executable`·`records_stamp`가 현재와 같은 캐시 행만 받는다. 거절은 `HostInventoryError`(`ValueError`)로 `<prefix>_older_host_installed`, `<prefix>_host_inventory_unavailable`(`detail`에 원인), `<prefix>_hosts_changed`, `inventory_refresh_required`(`misses`에 `(host, stamp)`)다. `cached_exact`는 조회 전후 fingerprint와 사용한 호스트별 `records_stamp`를 다시 대조한다. 두 읽기 사이에 바뀌었다가 원상 복구된 설치(ABA)는 보지 못하는 수용 경계다. `refresh_host_bundles`는 기록이 있는 호스트마다 `{host, outcome, stamp}`(`refreshed`·`timeout`·`unavailable`)를 준다.

v4 route 분류는 store의 `store_meta`를 `mode=ro`와 `query_only`로 읽는다. commit 도중 죽은 writer가 남긴 hot rollback journal 때문에 `SQLITE_READONLY_ROLLBACK`이 나면 그때만 `mode=rw`(`query_only` 유지)로 다시 열어 SQLite가 journal을 되돌리게 한다. 평상시 분류는 쓰지 않는다.

알 수 없는 schema id의 route나 selection marker, 그리고 `stateFormat`이 다른 메이저인 v4 route는 `blocked`/`route_major_mismatch`(`majorMismatch`: 더 높은 메이저면 `newer`, 그 밖은 `other`, `recallQuiet`)로 분류한다. hook 분류는 이것을 모든 action에서 `legacy`로 출력해 컨텍스트 없이 exit 0으로 끝내고, SessionStart 안내는 메이저 불일치 한 줄을 낸다. writer·setup은 선택 증명에서 거절한다.
