# Skill

### skills (`skills/`)
- `query` — 프롬프트와 같은 Laya recall hook을 선택된 route에 수동 실행한다(선택된 main checkout의 연결 워크트리는 host route의 `worktree` 규칙을 따른다). 미온보딩 프로젝트는 온보딩 안내와 함께 exit 1, 증명이 실패한 선택 route는 exit 3이다. 다른 경로로 검색하지 않는다.
- `update` — 선택된 MemVane 색인의 full-scan sync wake를 큐잉한다(생성·변경·삭제 파일 reconcile, 수동 sync·resync 요청도 이 skill). wake는 queued로 보고하고 실행은 hook 밖 durable worker가 한다. 미온보딩 프로젝트는 exit 1, 증명 실패는 exit 3이다.
- `setup` — MemVane 색인 온보딩(minimal settings → `plan-fresh-wiki-origin` → `review-index-provider` → `prepare-fresh-wiki-origin` → `finalize-index-origin` → `activate-index-origin`, 되돌리기는 `restore-index-origin`: 활성화 전 abandon, 활성화 뒤 선택 해제와 이전 설치 보존), Laya embed runtime 준비·GC, 명시적 학습 프로필, 커밋되는 settings에서 기계별 학습 값 제거(`strip-learning-settings`, 검토 후 SHA 지정 적용). 모든 동작은 `memvane/app/setup_entry.py`로 하고 적용은 명시 요청 시에만 한다. SessionStart 온보딩 안내가 가리키는 skill이다.
- `skip-paths` — 프로젝트의 `skipPaths` 제외 경로를 조회·추가·삭제한다. 기존 설정 및 나머지 패턴을 보존한다.
- `wiki-compile` — compact durable summary/candidate JSON을 `memvane/wiki/compile/wiki_extract.py` → `memvane/wiki/compile/wiki_compile.py`로 수동 실행한다. raw transcript를 입력하지 않으며 query-time hook에서는 쓰지 않는다.
- `merge_needed` 로그(`audit_events`) — write-time semantic collision을 기록하는 passive, non-trusted diagnostic. 자동 merge·승격·SessionStart scan/notice/resolver가 없고 manual skill surface도 제공하지 않는다.
- `ui` — 로컬 웹 대시보드 서버(`memvane/ui/`, `entry/run.py ui`)를 열거나(`open`), 상태를 확인하고(`status`), 종료하며(`stop`), SessionStart 자동 오픈 설정(`pref`)을 바꾸고, 대시보드 쓰기 제어(`action-sync`·`action-settings-apply`·`action-wiki-reverify`·`action-wiki-recompile`)를 실행한다. 자동 오픈 시 `#code=`를 stdout JSON에 노출하지 않고, `--no-open` 또는 브라우저 오픈 실패 시에만 120초 TTL 1회성 `manualUrl`을 반환한다.
- 위키 카드는 기계 전용이며 사람은 편집하지 않는다([공통 개발 규칙](working-rules.md)). 아래 블록 밖 보존은 `compose_generated_card`·`wiki_dedup_resolve`의 기존 동작이며 사람 편집이나 수동 보존을 설계 계약으로 두지 않는다.
- **wiki 카드에 보존할 내용을 접어 넣을 때는 항상 `<!-- qmd:auto:end -->` 밖에 둔다.** auto 블록은 소스 변경 시 `AUTO_BLOCK_RE.sub`로 통째 재생성되고 `verified`는 `is_auto_writable_page` 보호 집합에 없어(의도적) 갱신 대상이다 — 블록 안의 고유 사실은 다음 소스 편집에 소실된다. 블록 밖은 frontmatter 포함 보존되므로 dedup consolidation의 alias·canonicalKey·sources 이식은 안전하다 — **단 이 보장의 범위는 "소스 변경에 의한 auto 블록 재생성"까지다.** 카드가 **삭제**되면(사람의 직접 삭제, dedup 병합의 B) 블록 밖 내용도 함께 사라진다. 병합의 B는 `dedup_deleted` 로그의 보존 기한 안에서만, 원문이 지워져 삭제(코드상 retire)된 기계 생성 카드는 `retired-wiki/`에서만 되찾을 수 있다. 기계 검수의 `fail`·`inconclusive`는 카드를 지우지 않는다. 따라서 고유 사실은 계속 블록 밖에 두되 **카드를 "소스에서 재생성할 수 없는 것의 유일한 사본"으로 쓰지 않는다.** `maxAutoPageLines`는 candidate summary 줄 수만 보므로 보존 섹션은 lint에 영향이 없다.
  - **한 경로의 보장을 전 경로의 보장으로 서술하지 말 것.** 보존·안전을 약속하는 문장을 쓸 때는 **어느 연산에 대해 참인지**를 함께 적는다(재생성 / 갱신 / 삭제 / 병합).
- `hint`에 해당하는 skill은 만들지 않는다. 선택된 route의 PostToolUse `posttool`은 편집 recall 꼬리로 카드를 주입하고, durable sync는 `index`가 맡는다.
- `gate`에 해당하는 skill은 만들지 않는다. gate는 선택된 route에서 편집 이벤트의 route 증명을 확인하는 내부 hook이고, 증명이 유지되면 Claude·Codex에는 빈 응답 `{}`을, Hermes에는 `{"action": "continue"}`를 낸다.

> **dogfooding**: 이 저장소 자체의 `.memvane/settings.json`은 minimal settings(`{"name": "qmd-auto-context", "skipPaths": []}`)다. 온보딩해 Laya route가 선택된 체크아웃에서는 raw 컬렉션 `qmd-auto-context`(프로젝트 루트)와 wiki 컬렉션 `qmd-auto-context-wiki`(`.memvane/wiki`)를 쓴다. 컬렉션 이름은 프로젝트 데이터라 플러그인 이름과 별개다.
