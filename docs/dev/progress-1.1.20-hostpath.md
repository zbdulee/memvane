# 프로필 경로로 기록된 Claude 설치

Claude 프로필의 `plugins` 폴더가 `~/.claude/plugins`를 가리키는 링크면 `installed_plugins.json`의 `installPath`에 프로필 경로가 남는다. `kernel/bundle_paths.claude_install_root`가 이 경로의 링크를 따라가고, 실제 위치가 정확히 `~/.claude/plugins/cache/<marketplace>/memvane/<version>`일 때만 받는다. 이후에는 실제 경로만 쓴다. DB schema, 설정 키, 잠금, 저널, wake 종류, hook action은 그대로다.

## 상태표

유료 호출은 모든 칸에서 0회다. 시험 파일은 `kernel/tests/unit/test_claude_install_root.py`(K), `route/tests/unit/test_claude_profile_install.py`(R), `runtime/tests/integration/test_host_bundle_handoff.py`(H), `learning/tests/unit/test_context_learning_local_adapter_binding.py`(L)다.

| 기록 상태 | 결과 | 시험 |
|---|---|---|
| 실제 경로 | 실제 경로 | K, R, H, L |
| 프로필 링크(절대·상대·이어진 링크) | 같은 실제 경로 | K, R, H, L |
| 두 프로필이 번갈아 기록, 목록은 앞 프로필 경로 | 같은 설치로 선택 | R |
| 같은 설치의 기록 또는 목록 행이 둘 | 거절(`record_missing`, `ambiguous`) | R |
| 다른 프로젝트의 설치가 다른 프로필 경로로 기록 | 다른 프로젝트 설치로 확인 | R |
| 세션의 `CLAUDE_CONFIG_DIR`이 프로필 | `host_bundle`은 계정 캐시에서 찾음 | H |
| 링크가 다른 폴더로 이어짐, 끊김, 순환 | 거절 | K, R, H, L |
| 다른 버전 폴더, 상위·하위 폴더, 폴더 없음, 파일 | 거절 | K, R, H |
| 캐시 폴더나 그 아래가 링크 | 거절 | K, R, H |
| 계정의 `~/.claude/plugins` 자체가 링크 | 거절 | K |
| 다른 사용자 소유 링크 | 거절(root 소유 시스템 링크는 허용) | K |
| 읽는 동안 바뀐 기록 파일 | 거절 | R |
| 판정 뒤 링크 변경 | 영향 없음(실제 경로를 반환) | 없음(코드로 확인) |
| 1.1.19가 쓴 `host-inventory/*.json` 목록(프로필 경로) | 그대로 읽어 같은 설치로 판정 | R(목록 값만. 파일 읽기는 시험하지 않음) |
| 1.1.19가 쓴 grant의 `root` | 실제 경로만 저장되어 있어 그대로 일치 | 기존 renewal 시험 |

## 설치 경로를 비교하는 곳

| 위치 | 처리 |
|---|---|
| `route/host_bundles.py` `_claude_load_root` | 공용 판정, 실제 경로 반환 |
| 같은 파일 `_claude_record`, `_claude_foreign_recorded` | 문자가 같거나 같은 실제 폴더면 같은 설치 |
| `runtime/host_bundle.py` `fast_installed`, `_inventory`의 `installPath` | 공용 판정 |
| 같은 파일 `_candidate` 호출, `process_version_counts`, `_old_helper`(`runtime/claude_home.py`) | `plugins`가 계정으로 이어지는 프로필은 계정 폴더 기준 |
| 같은 파일 `_inventory`의 목록과 기록 대조 | 문자 비교 유지. 같은 시점에 읽은 둘이 다르면 그 사이 기록이 바뀐 것이고 다음 조회가 다시 읽는다 |
| `adapter_binding.py` `_installed_current`, `_local_binding` | 공용 판정. 앞의 것은 GitHub marketplace, 뒤의 것은 directory marketplace에 쓰인다 |
| `default_renewal_plan._official_user_cache`, `_under_host_root`, `_valid_root`, `memvane_execution_guard`, `scripts/release_smoke_aged.py` | 이미 실제 경로로 비교하므로 그대로 |
| `route._check_config_redirect` | 설치 경로가 아니라 설정 폴더의 비교라 그대로. 프로필은 `settings.json`이 다를 수 있고 목록 CLI는 계정 설정으로 돈다 |
| `host_self.selection`의 `installLocation` | marketplace 폴더 경로라 그대로. 아래 한계를 본다 |

## `laya_selector_unsupported_adapter`

- 프로필 경로는 이 거절을 일으킨다. 정책의 어댑터가 실행 중인 번들의 것이 아니면 `_installed_current`가 `installPath`를 문자로 비교해 거절하고, 이어진 `_local_binding`이 GitHub marketplace를 directory가 아니라고 거절한다.
- `_owned_bytes`는 `installPath`를 읽지 않는다. 파일이나 상위 폴더가 링크, 다른 소유자, 그룹·기타 쓰기 가능, 하드링크, 크기 초과, 읽는 중 변경, 부재일 때만 실패한다. 경로는 실행 중인 번들, 정책의 어댑터, 계정의 기록 파일에서 온다. 따라서 `_owned_bytes`에서 난 실패는 프로필 경로로 설명되지 않는다. 어느 파일이었는지는 코드만으로 정해지지 않는다.

## 남는 한계

- `known_marketplaces.json`의 `installLocation`이 프로필 경로로 바뀌면 grant의 `hostRegistry`와 달라져 갱신이 `renewal_source_changed`로 거절된다. 이전 grant의 값도 함께 정규화해야 하므로 `default_renewal_plan.py` 변경이 필요하다.
- `CLAUDE_CONFIG_DIR`이 프로필인 프로세스에서 목록 CLI가 필요한 검사는 `history_project_inventory_redirected`로 거절된다.

## CGC 영향

`find_callers`(저장소 색인, 결과 20건에서 잘림)와 `git grep`으로 확인했다.

| 심볼 | 제품 호출부 |
|---|---|
| `_claude_load_root` | `claude_load_roots`(← `learning/host_inventory._discover_host_roots`), `claude_selected`(← `select_host_bundles`, `installed_bundles` ← `check_host_bundles`, `wiki_trash`, `wiki_verify_worker`, 학습 선택) |
| `_owner_json`(route) | `_claude_inventory`, `_known_loader`, `_claude_load_root` |
| `fast_installed` | `installed_version`, `preferred`, `entry_argv`, `retire_old_helpers` |
| `_inventory` | `latest_installed` ← `_list_background` ← `background_installed` |
| `_installed_current` | `_rebind_missing_anchor`, `_verify_external_adapter`, `project_scope._installations`, `selector_heal._official` |
| `_local_binding` | 위와 같음 |

`memvane/kernel`은 1,500줄 한도에서 1,496줄이다. 공용 판정이 들어갈 자리는 다음으로 만든다. 제품 호출부가 없는 `cooldown.age_seconds`와 `persistent_identity.persistent_provider_equal`(시험 한 곳만 호출)은 두지 않는다. `_qmd_title`은 유일한 호출부인 `store/view/view_values.py`에 있다.

`installed_plugins.json`과 `known_marketplaces.json`은 Claude가 쓰고 MemVane은 읽기만 한다. 읽는 곳은 위 세 파일과 내용 해시만 보는 `bundle_fingerprint`, `records_stamp`, `_inventory_stamp`, `project_scope._registry_binding`이다. `host-inventory/*.json`은 `write_cache`가 쓰고 `read_cache`가 읽으며 형식은 그대로다.
