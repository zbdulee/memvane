# 1.1.20 대시보드 Astryx 단계별 전환 설계

1.1.19 출시 뒤 로컬 웹 대시보드(`ui/`, [설계](../design-local-web-ui.md))를 Preact 10 + 자체 CSS에서 React 19 + Astryx 컴포넌트 라이브러리로 화면 단위로 옮기는 설계와 판정 기준이다. 소유자 결정은 네 가지다: ① `ui/dist` 크기 상한을 현행 100 KiB gzip에서 **550 KiB gzip**으로 올린다. ② **Settings** 화면을 먼저 옮긴 뒤 전후 실측 근거로 나머지 화면 진행 여부를 결정한다. ③ 새 화면의 배치·기능 위치·문구·색 규칙은 [1.1.19 화면 정리](progress-1.1.19-ui-copy.md)를 그대로 명세로 삼는다. ④ 라이트 테마만 지원한다. 서버 REST/SSE API와 영속 데이터 스키마는 바꾸지 않는다.

## 1. 기준선과 관측 분류 (실측 · 추정 · 미확인)

| 구분 | 항목 | 값과 근거 |
|---|---|---|
| `[실측: 저장소]` | 현재 프론트엔드 스택 | `preact` `10.29.8`, `@preact/preset-vite` `2.10.6`, `vite` `7.3.8`, `typescript` `5.9.3` (`ui/package.json`) |
| `[실측: 저장소]` | `ui/src/` 코드 규모 | `.tsx` **33개·8,050줄**(`class=` **578곳**, `className=` **0곳**), `.ts` **15개·2,619줄**, `styles.css` **379줄** |
| `[실측: 저장소]` | Settings 전환 대상 규모 | `SettingsPage.tsx`(334줄) + `SearchNeedSettingsPanel.tsx`(78줄) + `TeacherModelPanel.tsx`(121줄) = **3개·533줄** |
| `[실측: 저장소]` | 현재 `ui/dist/` 크기와 상한 | 비압축 **244,187 B (238.5 KiB)** / 상한 **400 KiB**, gzip-9 합계 **74,772 B (73.0 KiB)** / 상한 **100 KiB** ([static.test.mjs](../../tests/structure/static.test.mjs)) |
| `[실측: 저장소]` | 정적 가드와 서버 상한 | `ui/dist` 외부 `https?://` 거부(XML 네임스페이스 3종만 예외), `ui/src` `dangerouslySetInnerHTML`·`innerHTML`·`eval(`·`new Function(`·`\sstyle=` 금지, `source-digest.txt` 일치, 단일 정적 파일 `MAX_STATIC_BYTES = 4 MiB` (`memvane/ui/types.py`) |
| `[실측: 저장소]` | `memvane/ui` Python 줄 수 | 제품 모듈 29개 합계 **7,999줄** / G4 상한 **8,000줄**(여유 **1줄**). 파일 상한 800줄에 `server.py` **800줄**·`read_adapters.py` **798줄** 도달 ([v1_guard.py](../../tests/structure/v1_guard.py)) |
| `[실측: 저장소]` | UI 자동 시험 | `memvane/ui/tests/*.test.mjs` 6개(`alert-groups`·`dormant-toggle`·`global-selector-retry`·`overview-refresh`·`related-link`·`wiki-lint`)는 `.ts` 순수 모듈만 import하며 화면 렌더링 자동 시험은 **0개**. `test_server.py`가 `/`의 `CSP` 일치와 `/assets/app.js` 내 상태 문구 12종을 단정 |
| `[실측: 프로토타입]` | Wiki 프로토타입 번들 | `react` `19.3.1` + `@astryxdesign/core` `0.7.32` + `theme-neutral`(`astryx theme build` 사전 빌드): gzip **433 KiB**(프로토타입 측정 표기 433 KB, 현행 73.0 KiB 대비 약 5.9배), 비압축 **약 1.57 MB**. Astryx 없는 React 19 단독은 **138 KiB**(표기 138 KB) gzip |
| `[실측: 프로토타입]` | 런타임·패키지 특성 | Preact 10 동작 불가. Preact 11은 5줄 shim으로 동작하나 Astryx가 `react >=19`만 선언. `@astryxdesign/core`는 MIT 라이선스·`0.x`(거의 매일 출시, `0.x.0`마다 호환성 파괴 변경) |
| `[실측: 프로토타입]` | CSP·글꼴·CSS 충돌·URL | `style-src 'self'`가 Astryx 런타임 삽입 `<style>` 2개(코드 강조, 메뉴 위치)를 차단함(화면은 동작). 두 스타일의 `sha256` 해시 추가 시 메뉴 화면 위반 **0건**. 외부 네트워크 요청 **0건**, 시스템 글꼴 한글 정상, 대화상자에 `word-break: keep-all` 필요. `styles.css`의 계층 밖(`input`·`select`·`table`·`a` 등) 규칙이 Astryx `@layer`를 덮어씀. 번들 내 `react.dev/errors` 및 React DOM 추가 W3C 네임스페이스 URL이 `static.test.mjs`에 걸림 |
| `[추정]` | 5개 화면 완료 후 번들 크기 | 전체 약 **515 KiB** gzip (비압축 약 **1.85~1.95 MB**, 공존 과도기 최대 약 **2.05 MiB**) |
| `[추정]` | 단일 번들 유지 시 Git 증가 | ~1.6~1.9 MB 축약 JS 1개를 PR마다 재커밋하면 식별자 단축 변화로 커밋당 수백 KiB의 pack delta가 누적됨 |
| `[미확인]` | 나머지 화면의 추가 CSP 영향 | Astryx의 `<style>` 주입 시점(모듈 로드 시 일괄 vs 컴포넌트 마운트 시 지연)과 표·툴팁·진행 막대·모달·서랍이 추가 `<style>` 요소나 인라인 `style="..."` 속성(`style-src-attr`)을 쓰는지 여부 |
| `[미확인]` | 1.1.19 밀도 오버라이드 비용과 CI 결정성 | 상자·배지 없음·무채색·13px 표 밀도를 맞추는 오버라이드 줄 수, Linux·macOS 간 `astryx theme build` 출력 바이트 완전 일치 여부 |

## 2. 핵심 설계 결정과 기각 대안

### 2.1 런타임: React 19 단일 런타임 선행 전환
- **결정**: `react` `19.3.1` + `react-dom` `19.3.1`을 사용한다. 준비 PR에서 33개 `.tsx`의 `preact/hooks` import를 `react`로, `class=`(578곳)·`for=`를 `className=`·`htmlFor=`로 먼저 치환해 단일 런타임으로 맞춘다(`ui/src/*.ts` 15개와 `.test.mjs` 6개는 무변경).
- **이유**: Astryx의 공식 `peerDependencies`(`react >=19`)와 일치하며, 화면별 전환 동안 구 화면과 Astryx 화면이 한 React 트리 안에서 라우터·SSE 상태·포커스를 공유할 수 있다.
- **기각 대안**: ① *Preact 10 유지*(Astryx 미동작 `[실측]`). ② *Preact 11 + 5줄 shim*(비공식 우회라 `0.x` 갱신이나 portal/ref 세부 동작에서 예고 없이 깨짐). ③ *Preact + React 동시 탑재*(번들·이벤트 위임 중복 및 포커스 충돌).

### 2.2 버전 고정과 업그레이드 절차
- **결정**: `ui/package.json`의 모든 의존성(`react`, `react-dom`, `@astryxdesign/core`, 테마·빌드 도구)에 `^`·`~` 없이 **정확한 `x.y.z` 버전만 기록**하고 `ui/package-lock.json`의 정확한 tarball + `sha512` 해시로 잠근다. [static.test.mjs](../../tests/structure/static.test.mjs)가 `ui/package.json`의 `dependencies`·`devDependencies` 버전이 모두 `/^\d+\.\d+\.\d+$/`인지 단정한다.
- **업그레이드 절차**: 화면 전환 PR과 Astryx 버전 변경을 섞지 않는다(전환 기간 중 `0.7.32` 유지). 버전 변경은 단독 PR에서만 수행하며 ① `package.json`·lockfile 갱신 → ② `astryx theme build` 및 `npm --prefix ui run build` → ③ `0.x.0` 변경 내역 대조 → ④ 아래 CSP 해시 일치 시험·크기 가드·키보드/폭 수용 기준 재통과 순서를 거친다.
- **이유**: 거의 매일 배포되고 `0.x.0`마다 깨지는 패키지에서 범위 버전을 허용하면 재설치 시 빌드 결정성과 CSP 해시가 즉시 흔들린다.
- **기각 대안**: ① *`^`·`~` 범위 허용*(비결정적 패치 유입). ② *Astryx 소스 벤더링*(저장소 크기·중복률·보안 패치 부담 과다).

### 2.3 CSP 처리·테마 사전 빌드·해시 변경 자동 감지
- **결정**: `style-src 'self'`를 유지하고 `'unsafe-inline'`과 `'unsafe-hashes'`는 열지 않는다. 테마는 `ui/package.json`의 `build` 스크립트에서 `astryx theme build`로 정적 라이트 테마 CSS를 먼저 생성해 `'self'`로 번들링하고, 테마 설정 파일을 `ui/source-digest.mjs`의 `INPUTS`에 포함해 미빌드 변경과 Linux·macOS CI(`git diff --exit-code ui/dist`) 드리프트를 차단한다. Astryx가 런타임에 삽입하는 고정 `<style>` 텍스트만 `memvane/ui/types.py`의 `CSP_STYLE_HASHES` 튜플에 `'sha256-<base64>'`로 등록해 `CSP`의 `style-src`에 합친다. `ui/src`의 인라인 `style=`·`dangerouslySetInnerHTML` 금지 가드는 예외 없이 유지한다. 만약 텍스트가 매번 달라 해시로 고정할 수 없는 동적 `<style>`이나 필수 인라인 `style` 속성이 발견되면 정적 CSS 대체 여부를 먼저 확인하고 불가능하면 전환 중단 사유로 처리한다.
- **해시 변경 감지 시험**: Node 시험([static.test.mjs](../../tests/structure/static.test.mjs))이 원시 JS 이스케이프 문자열이 아니라 실제 디코딩된 `<style>` 주입 `textContent`(최소 `document.createElement('style')` 스파이 실행 또는 AST 문자열 디코딩)로 UTF-8 SHA-256 base64 해시 집합을 구해 Python `memvane.ui.types.CSP_STYLE_HASHES`와 **양방향 정확 일치(`deepEqual`: PR 1은 0개, PR 2 이후 `CSP_STYLE_HASHES` ≥ 1개 고정·누락 0·미사용 잔여 해시 0)**를 단정한다. PR 2 이후 추출기가 주입 패턴 변경으로 0개를 찾아도 등록된 `CSP_STYLE_HASHES`와 개수가 달라 즉시 실패(fail-closed)하며, 화면 수용 검증에서 실제 브라우저 `securitypolicyviolation` **0건**을 이중 확인한다.
- **이유**: 대시보드는 외부 저장소 유래 위키 본문·경로·로그 문자열을 표시하므로 `'unsafe-inline'` 없이 최소 해시만 열어야 하며, 디코딩 기반 `deepEqual` 단정이 있어야 Astryx 업그레이드나 축약기 출력 변화로 스타일 바이트가 1바이트만 바뀌어도 로컬 검사와 CI가 즉시 잡아낸다.
- **기각 대안**: ① *`style-src 'unsafe-inline'`*(CSS 주입 방어 무력화). ② *요청별 CSP nonce*(정적 `index.html` 치환 및 서드파티 `createElement('style')` 패치 필요, 서버 줄 수 증가). ③ *차단 방치*(콘솔 CSP 오류 상시 발생, 메뉴 위치·코드 강조 누락).

### 2.4 번들 크기 상한 (gzip · 비압축)
- **결정**: [static.test.mjs](../../tests/structure/static.test.mjs)의 `ui/dist` 합계 상한을 PR 1(React 19 단독)에서 **160 KiB gzip / 600 KiB 비압축**, PR 2(Astryx 도입)부터 **550 KiB gzip (`563,200 B`) / 2,200 KiB 비압축 (`2,252,800 B`)**으로 둔다. 서버 `MAX_STATIC_BYTES = 4 MiB`는 단일 파일 기준 이미 충분하므로 바꾸지 않는다. 전 화면 전환과 구 CSS 삭제가 끝난 마지막 PR에서 실측치 + 10%로 두 상한을 다시 조인다.
- **이유**: 소유자 결정(550 KiB gzip)과 5개 화면 추정치(515 KiB gzip, 비압축 ~1.9 MB) 및 공존 과도기 여유를 수용하면서, minify 누락·소스맵 유입·전체 아이콘 번들링(비압축 4 MB+)은 차단한다.
- **기각 대안**: ① *비압축 상한 해제 또는 4 MiB로 확대*(비축약 빌드 미검출). ② *515 KiB / 1.9 MB 무여유 고정*(공존 과도기 PR에서 상한 재수정 반복).

### 2.5 외부 URL 금지 가드의 목적 유지 조정
- **결정**: `ui/dist references no external address` 검사는 유지하되 허용 대상을 파일 종류와 문맥으로 엄격히 제한한다. ① `UI_NAMESPACES`에는 기존 W3C XML 네임스페이스 3종(`2000/svg`·`1999/xhtml`·`1998/Math/MathML`)에 React DOM이 내장한 표준 W3C 네임스페이스 URI(`http://www.w3.org/1999/xlink`, `http://www.w3.org/XML/1998/namespace`)만 정확한 문자열로 추가한다(`index.html`과 `*.css`는 이 `UI_NAMESPACES` 외 외부 `http(s)://` **0건**). ② JS 번들(`ui/dist/assets/*.js`)에 한해 React 프로덕션 오류 디코더 주소(`/https:\/\/react\.dev\/errors(?:\/\d+)?$/`)만 추가 허용하되, 해당 매치가 `fetch(`·`XMLHttpRequest`·`import(`·`Worker(`·`.src=` 호출 인자에 놓이지 않음을 함께 단정한다.
- **이유**: 외부 폰트·아이콘·CDN·원격 스크립트·텔레메트리가 0건인 오프라인 번들을 강제한다는 본래 목적을 그대로 지키면서, 네트워크 요청이 없는 표준 W3C 네임스페이스 상수와 React 오류 번호 안내 문자열만 통과시킨다.
- **기각 대안**: ① *빌드 후 번들 문자열 치환*(번들 사후 변조 및 오류 번호 해독 저해). ② *`w3.org`·`react.dev` 도메인 전체 허용 또는 검사 제거*(외부 문서·스크립트 링크 유입 미검출).

### 2.6 공존 기간 구 CSS 격리와 한국어 줄바꿈
- **결정**: Astryx 테마·코어 CSS보다 먼저 선언한 `@layer legacy` 안에 `ui/src/styles.css`를 배치하고, 맨 요소·의사 클래스 규칙(`button`, `input`, `textarea`, `select`, `:focus-visible`, `a`, `summary`, `progress`, `kbd`, `table`, `th`, `td`, `strong`, `tr.*`)을 모두 미전환 영역 래퍼(`.legacy-scope`) 하위(`:where(.legacy-scope) select` 등)로 한정한다. 전역 규칙은 `html, body, #app` 높이, `color-scheme: light`, 시스템 한글 글꼴 변수 연결, 대화상자 한국어 어절 유지(`dialog, [role="dialog"], [role="alertdialog"] { word-break: keep-all; }`)만 남긴다. 전환된 화면(`<SettingsPage />`부터)과 `document.body` 직하에 뜨는 Astryx 포털(메뉴·다이얼로그)은 `.legacy-scope` 밖에 둔다.
- **이유**: CSS Cascade 규약상 `@layer` 밖 규칙은 특이도와 무관하게 모든 `@layer` 규칙을 덮어쓰고(`[실측]`), `body` 직하 포털까지 오염시킨다. 선행 `@layer legacy` + `.legacy-scope` 범위 한정을 함께 쓰면 포털과 전환 화면이 완전히 격리되고 마지막 PR에서 구 `styles.css`를 통째로 지울 수 있다.
- **기각 대안**: ① *Shadow DOM 격리*(포커스 가두기·해시 링크·`commentPicker.ts` 요소 선택 파손). ② *Astryx 위에 `!important` 덮어쓰기*(상태 스타일 붕괴). ③ *5개 화면 일괄 전환*(Settings 선행 검증 결정 위반).

### 2.7 라이선스 고지
- **결정**: `vite.config.ts`의 `esbuild: { legalComments: 'none' }`은 그대로 유지하고, 루트 [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)에 `ui/dist/` 배포 번들 포함 프론트엔드 런타임 절을 신설해 PR 1에서 **React / React DOM / Scheduler (MIT, Meta Platforms, Inc. and affiliates)**, PR 2에서 **`@astryxdesign/core` 및 사전 빌드 테마 패키지 (MIT, 업스트림 `LICENSE` 저작권자 표기 그대로)** 의 저작권·MIT 허가 전문을 수록한다. [static.test.mjs](../../tests/structure/static.test.mjs)가 `ui/package.json` `dependencies`의 모든 패키지 이름이 `THIRD_PARTY_NOTICES.md`에 등재됐는지 단정해 누락과 복귀 후 잔류 고지를 막는다.
- **이유**: `ui/dist/assets/*.js`가 저장소와 마켓플레이스 플러그인에 포함되어 배포되므로 MIT 고지 의무가 발생하며, 번들 주석으로 남기면 주석 속 URL이 `static.test.mjs`와 충돌한다.
- **기각 대안**: ① *`legalComments: 'inline'`/`'linked'`*(외부 URL 가드 실패 및 번들 증가). ② *고지 생략*(배포 산출물 내 런타임 포함 사실과 불일치).

### 2.8 커밋되는 `ui/dist`의 Git 이력 증가 억제
- **결정**: ① `ui/vite.config.ts`의 `manualChunks`와 `minifyInternalExports: false`로 번들을 고정 파일명 3개(`assets/react.js`: `react`·`react-dom`·`scheduler`, `assets/astryx.js`: `@astryxdesign/*`, `assets/app.js`: `ui/src/**`)로 분리한다(`server.py`의 `_static`은 `assets/<이름>.js`를 서버 수정 0줄로 서빙하며, `test_server.py`가 검사하는 경로 소실 문구 12종도 `assets/app.js`에 그대로 남는다). ② 작업 중 중간 커밋에는 `ui/dist`를 넣지 않고 각 PR의 최종 확정 커밋(스쿼시 머지 1회)에서만 빌드해 커밋한다. ③ `sourcemap: false`, `.gitattributes`의 `ui/dist/** text eol=lf`, 필요한 컴포넌트 named import만 유지한다.
- **이유**: `assets/react.js`(~138 KiB gzip)는 PR 1 이후 바이트가 고정되어 Git이 기존 blob을 100% 재사용(추가 저장 **0 B**)한다. `assets/astryx.js`는 PR 2~6에서 새 Astryx 컴포넌트가 tree-shaking 그래프에 추가될 때만 갱신되고 PR 6 완료 뒤에는 일반 `ui/src` 문구·로직 수정에서 **0 B** 증가로 고정된다. `minifyInternalExports: false`가 `app.js` 변경에 따른 청크 간 export 별칭 재명명 파급을 막는다.
- **기각 대안**: ① *단일 `app.js` 유지*(5줄 수정에도 ~1.9 MB 전체 재축약으로 매 커밋 수백 KiB 누적). ② *`ui/dist` 미커밋·설치 후 빌드*(마켓플레이스에 post-install 훅이 없고 무설치 원칙 위반). ③ *Git LFS*(스냅샷 복사 설치에서 포인터만 전달되어 동작 불가).

### 2.9 `memvane/ui` 서버 줄 수 확보처
- **결정**: `server.py`(800/800줄)는 수정하지 않는다(`react.js`·`astryx.js` 청크 서빙과 `MAX_STATIC_BYTES = 4 MiB` 모두 현행 코드로 동작). `memvane/ui/types.py`에 `CSP_STYLE_HASHES`를 추가하는 3~5줄을 넣기 전에, 준비 PR에서 먼저 다음 두 파일에서 **35줄 이상을 감축**해 도메인 총합(현행 7,999/8,000줄)을 7,965줄 이하로 낮춘다:
  1. `memvane/ui/types.py`(156줄 → 약 132줄, **약 24줄 감축**): [memvane/ui/README.md](../../memvane/ui/README.md) 「Overview 경고」와 중복되는 97~132행의 장문 설명 주석을 2~3줄 요약 주석으로 압축한다(`structure_guard.py`는 주석 포함 전체 줄 수를 센다 `[실측]`).
  2. `memvane/ui/settings_handlers.py`(149줄 → 약 134줄, **약 15줄 감축**): 6개 POST 핸들러의 반복 `handler._body()`·빈 `query` 확인과 설정 저장 예외(`409`) 처리를 모듈 내부 공통 헬퍼로 묶는다(입력 키·타입·오류 코드는 100% 동일 유지).
- **이유**: 가드 상한(`_DOMAIN_LINES`, 파일 800줄)이나 경계 입력 검증을 건드리지 않고 필요한 줄 여유를 안전하게 확보한다.
- **기각 대안**: ① *`v1_guard.py` 도메인 상한 완화*(규칙 위반). ② *요청·경로 보안 검사 축약*(경계 검증 약화 금지).

## 3. PR 분할 계획

| 단계 | 범위 | `ui/dist` 재빌드 | 완료 게이트 |
|---|---|---|---|
| **PR 1: 준비** | `memvane/ui` 35줄+ 감축 및 `CSP_STYLE_HASHES` 빈 슬롯, Preact 10 → React `19.3.1` 전환(`react.js`·`app.js` 분리, `minifyInternalExports: false`), `styles.css` `.legacy-scope`·`@layer legacy` 격리, `static.test.mjs`(exact pin·W3C/React 오류 URL·160/600 KiB·라이선스 등재·CSP 해시 시험 틀), React MIT 고지 | 1회 | 기존 5개 화면 동작·외형 동일, Python 3.13/3.9 focused·CI 두 OS `ui/dist` diff 0 B |
| **PR 2: Settings** | `@astryxdesign/core` `0.7.32` + 사전 빌드 라이트 테마(`astryx.js` 청크, `source-digest.mjs` 테마 입력 반영), `SettingsPage`·`SearchNeedSettingsPanel`·`TeacherModelPanel`(533줄)을 `.legacy-scope` 밖 Astryx로 전환, 실측 CSP `sha256` 해시 등록, 상한 550/2,200 KiB 적용, Astryx MIT 고지 | 1회 | §4 수용 기준 전 항목 통과 + `test_server.py` `/assets/app.js` 문구 단정 통과 |
| **판단 지점** | §5 기준으로 전환 전·후 Settings 비교 보고서 작성 및 소유자 결정 | 없음 | **승인** 시 PR 3 진행, **보류·기각** 시 §5 복귀 절차 실행 |
| **PR 3: 셸·모달·서랍** | `Topbar`, `AlertBanner`, `SidebarTree`, `ProjectMenuControl`, `ActionConfirmModal`(`keep-all`), `UiCommentsDrawer`(`commentPicker.ts` 선택 호환) | 1회 | `react.js` 불변, 모달·메뉴 키보드 계약 및 추가 CSP 해시 유무 통과 |
| **PR 4: Recall** | `RecallPage`(타임라인, 무채색 지연 막대·펼침, 편집 사례 미리보기, 4단계 Query Playground) | 1회 | 지연 막대 무채색 규칙·4단계 비교·카드 링크 이동 통과 |
| **PR 5: Runtime** | `RuntimePage` 및 하위 학습·자원·정리·모델 선택·읽기 전용 제어 패널 8종 | 1회 | 2단계 `previewSha256` 승인 모달·학습 상태 표시 통과 |
| **PR 6: Overview·Wiki·정리** | `OverviewPage`(8열 표·경고·오류), `WikiPage`(`WikiSidebar`·`WikiProcessing`·`WikiCardActions`·`ProjectSkipPaths`·`SafeMarkdown`), `.legacy-scope`·구 `styles.css` 제거, `static.test.mjs` 상한을 실측+10%로 재축소 | 1회 | 1280px 8열 무넘침, Wiki 키보드·760px 접힘·직접 링크 통과, 구 CSS 잔존 0줄 |

## 4. 정량 수용 기준

모든 전환 PR은 아래 수치를 모두 만족해야 머지할 수 있다.

| 항목 | 합격 기준 (수치) |
|---|---|
| 기능·위치·문구 | [1.1.19 화면 정리](progress-1.1.19-ui-copy.md) 「화면 규칙」·「기존 기능의 위치」 항목 **100% 동일 위치·동일 동작**(누락 0건). 라이트 테마 **1종**(테마 스위치 0개) |
| 색·형태·타이포·대비 | 유채색은 적색 `●`·황색 `▲` **2종만** 글자와 병기. 카드 상자·그림자·배지·알약 **0개**. 글자 크기 본문 **13px**·보조 **12px**·경로 **11.5px**·구역 제목 **15px**·Wiki 제목 **18px**. 대비는 일반·호버·선택(`#e6e6e6`) 바탕 글자 **≥ 4.5:1**, 입력칸·버튼 테두리·초점 표시 **≥ 3:1**. 대화상자 한글 `word-break: keep-all` 적용 |
| 뷰포트 폭 | **1440px**·**1280px**·**760px** 세 폭 모두 문서 가로 넘침(`scrollWidth - clientWidth`) **0px**. 1280px에서 Overview 8열 표 가로 넘침 **0px**, ≤1240px에서 Wiki 원문 하단 배치, ≤760px에서 단일 열 및 Wiki 목록 접힘·「목록」 복귀 동작 |
| 키보드 조작 | 마우스 없이 전 제어 도달·실행 **100%**. `···` 메뉴 방향키·`Home`·`End` 이동 및 `Escape` 트리거 초점 복귀, 동시 열림 **≤ 1개**. 모달 초기 초점 **취소 버튼**, 내부 초점 가두기, 닫힘 후 원래 버튼 복귀, 실행 중(`busy`) `Escape`·배경 클릭 닫힘 **0회**. Wiki 목록 `Tab` 정지점 **1개** + 방향키 이동 + 폭별 초점 복귀 |
| 콘솔·CSP·네트워크 | `console.error` **0건**, `pageerror`/`unhandledrejection` **0건**, `securitypolicyviolation` **0건**, `127.0.0.1`/`localhost` 외 외부 요청 **0건** |
| 크기와 정적·구조 가드 | `ui/dist` 합계 gzip-9 **≤ 550 KiB (`563,200 B`)**, 비압축 **≤ 2,200 KiB (`2,252,800 B`)**. `CSP_STYLE_HASHES` 정적 `deepEqual` 통과. `memvane/ui` **≤ 8,000줄**(파일 **≤ 800줄**), 복잡도 **≤ 10**, 중복률 **≤ 3%**, `v1_guard.py --strict` 위반 **0건**, Linux·macOS CI `git diff --exit-code ui/dist` **0 B** |

## 5. Settings 비교 평가와 복귀 절차

### Settings 전후 비교 항목과 중단 기준
합성 fixture HOME의 동일 서버에서 PR 1(전환 전)과 PR 2(Astryx 전환 후) Settings 화면을 네 축으로 비교한다.
1. **화면 밀도와 시각 정합성**: 1440×900·1280×800·760×900에서 위키 3단계 표·프롬프트 검색 게이트·정답지 2호스트 표의 세로 높이(1440×900 한 화면 내 스크롤 없는 수용 여부), 무채색·무상자 규칙, 글자·테두리 대비(≥4.5:1 / ≥3:1) 실측치.
2. **오버라이드 결합도**: 1.1.19 규칙을 맞추려고 추가한 Astryx 덮어쓰기 CSS 줄 수와 Astryx 내부 비공개 클래스/DOM 구조 의존 건수.
3. **코드·접근성**: 3개 파일(현행 533줄)의 줄 수·복잡도 변화, 모든 선택칸·재시도 버튼·「설명」 펼침·저장 실패 안내(`role="status"`)의 키보드 및 스크린리더 속성 유지 여부.
4. **번들·CSP 실측 비용**: `react.js`·`astryx.js`·`app.js`·CSS 각각의 비압축·gzip 크기와 추가된 CSP `sha256` 해시 개수.

**중단 기준**: ① 1.1.19의 무상자·고밀도 표 규칙을 지키기 위해 Astryx 비공개 내부 선택자 오버라이드가 필수여서 `0.x` 갱신에 취약할 때, ② 고정 `sha256` 해시만으로 막을 수 없는 동적 런타임 `<style>`이나 인라인 `style` 속성이 요구될 때, ③ 5개 화면 환산 크기가 550 KiB gzip을 넘거나 키보드·초점 동작이 네이티브 `<select>`·`<dialog>` 대비 퇴보할 때는 PR 3으로 진행하지 않는다.

### 복귀(Rollback) 절차
PR 1~2는 영속 파일(`preferences.json`, `comments.json`, `~/.config/memvane/*-settings.json`, SQLite 원장)과 HTTP/SSE DTO를 전혀 바꾸지 않으므로 상태 마이그레이션이 **0건**이다. 가치가 없다고 판단되면 단일 복귀 PR에서 **PR 2와 PR 1을 역순으로 `git revert`**해 Preact `10.29.8`(73.0 KiB gzip), 기존 `styles.css`, `CSP`(`style-src 'self'`), [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md), [static.test.mjs](../../tests/structure/static.test.mjs)(100 KiB gzip / 400 KiB 비압축, React 오류 URL 예외 제거)로 즉시 되돌린다(`memvane/ui` 주석·중복 정리분은 동작이 같으므로 유지 가능). `npm --prefix ui ci --ignore-scripts && npm --prefix ui run build`로 `source-digest.txt` 일치를 확인하면 복귀가 끝난다.

## 6. CGC 영향

이 설계 문서 커밋에서 변경한 코드 함수·모듈·영속 기록은 없다. 전환 PR(PR 1~6)이 건드리는 백엔드 기호의 호출부(CodeGraphContext + `rg` 대조)는 아래와 같다.

| 기호 | 제품 사용처 | 시험 사용처 | 전환 영향 |
|---|---|---|---|
| `CSP` (`memvane/ui/types.py`) | `memvane/ui/auth.py` (`response_headers`) | `memvane/ui/tests/unit/test_auth.py`, `memvane/ui/tests/integration/test_server.py` | `style-src`에 `CSP_STYLE_HASHES`만 조합(시험은 `CSP` 상수를 참조하므로 그대로 통과 + 정적 해시 `deepEqual` 시험 추가) |
| `response_headers` (`memvane/ui/auth.py`) | `memvane/ui/server.py` (`_send`, `_stream`) | `memvane/ui/tests/unit/test_auth.py` | 시그니처·동작 변경 없음 |
| `MAX_STATIC_BYTES`, `read_static_file` (`types.py`, `platform_io.py`) | `memvane/ui/server.py` (`_static`) | `memvane/ui/tests/integration/test_server.py` (`/`·`/assets/app.js` 조회) | 4 MiB 유지, 변경 없음. 단 `test_server.py`가 `/assets/app.js` 내 경로 소실 문구 12종을 단정하므로 앱 코드는 `assets/app.js`에 유지 |

영속 데이터와 서버 REST/SSE 계약의 writer·reader는 전 단계에서 바뀌지 않는다.
