# Store 상한과 소급 검수 집계

Store의 세대별 적격 카드 목록은 기존 조회 경로에서 읽는다. 호출처가 없는 별도 적격 카드 카운터는 두지 않는다.

소급 검수 계획은 프로젝트 루트와 선택 경로의 `skipPaths`로 원문을 확인한다. 제외 원문이 있는 카드는 `card_ineligible`로 집계한다. 게시한 계획은 입력이 바뀌어도 다시 만들지 않는다. 제외 카드에 계획 항목, 검수 행, 재생성 작업을 만들지 않으므로 다음 회차에도 계획에서 발생하는 유료 호출은 0건이다.

## CGC 영향

- 제품과 시험에서 적격 카드 카운터의 호출은 0곳이다. 기존 FTS 델타 시험은 충돌 시 롤백, corpus 조회 횟수, 종료 전후 FTS와 seal의 원자성을 검증한다. 검색과 세대 롤백 시험도 각각 벡터 예산과 세대·원문·벡터 복원을 검증한다.
- 제품의 `verify.api.run`은 검수 worker를 거쳐 `prepare_plan`에서 `_inventory`를 호출한다. `_skip_paths_of`의 다른 제품 호출처 `reload_payloads`는 루트를 전달한다. 시험은 compile의 `test_compile_loop_110.py`에서 `_inventory`를 직접 호출하고 verify의 `test_retroactive_recheck.py`에서 worker 진입점의 집계와 후속 회차를 확인한다.
- 위키 pipeline의 `publish_plan`이 계획과 집계를 저장하고 `public_plan`과 `prepare_plan`이 이를 읽는다. 이 경로의 원장 형식은 그대로 사용한다.
