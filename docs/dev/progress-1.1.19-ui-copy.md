# 1.1.19 대시보드 화면 정리

Overview는 표 중심의 한 열 화면, Wiki는 왼쪽 목록과 오른쪽 상세로 이루어진 화면이다. 테마는 라이트 하나다. 서버 API, 설정 키, 의존성은 바꾸지 않는다.

## 화면 규칙

| 항목 | 규칙 |
|---|---|
| 바탕 | 본문 흰색, 사이드바 `#f5f5f5`, 선택한 행 `#e6e6e6`. 그라데이션과 그림자가 없다. 다른 화면 위에 뜨는 메뉴·모달·서랍·미리보기만 테두리로 구분한다. |
| 색 | 뜻이 있는 색은 둘이다. 적색 `●`은 실패·기준 초과, 황색 `▲`은 지켜볼 것이다. 나머지는 무채색이다. 실행 중·완료·정상·대기도 무채색 글자다. |
| 상태 표시 | 기호와 글자를 함께 쓴다. 정상 체크아웃에는 기호를 두지 않는다. 배지와 알약 모양을 쓰지 않는다. 기호는 `aria-hidden`이고 뜻은 옆의 글자가 전한다. |
| 상자 | 카드 상자를 두지 않는다. 구역은 여백과 가는 가로줄로 나누고 표에는 가로줄만 쓴다. |
| 설명 | 화면을 읽는 법과 배경 설명은 제목 옆 「설명」을 눌러 펼친다. 오류, 확인할 상태, 읽기 전용 표시, 설정 항목의 효과, 되돌릴 수 없는 동작의 안내는 항상 보인다. |
| 글자 | 본문 13px, 보조 12px, 표 안 경로 11.5px, 구역 제목 15px, Wiki 카드 제목 18px. 굵기는 400과 600이다. |
| 간격 | 본문 좌우 24px, 구역 사이 16px, 표 칸 위아래 5px. |
| 동작 | 버튼은 테두리만 있다. 확인 창의 실행 버튼은 검은 바탕이다. 표 안의 이동은 밑줄 글자다. 필터는 글자 버튼이고 고른 것만 회색 바탕이다. |
| 대비 | 글자는 호버·선택 바탕에서도 4.5:1 이상이다. 입력칸과 버튼 테두리, 초점 표시는 3:1 이상이다. |

Recall의 단계별 지연 막대는 상태 색을 쓰지 않는다. 가장 오래 걸린 단계만 진하게, 나머지는 회색으로 칠한다. 행에는 막대와 총 시간을 두고, 단계 이름과 시간은 총 시간을 눌러 펼친다.

## Overview

위에서부터 경고 줄, 한 줄 지표, 체크아웃 표, 최근 오류 표다.

- 지표는 체크아웃 수, 24시간 Recall, 위키 카드, 마지막 `wake.sync`이다. 기준 초과만 적색이다.
- 체크아웃 표는 여덟 열을 유지한다. 카드 수(verified·generated·pending)와 Recall 수치(건수·p50·p95)는 한 열 안에서 세 칸으로 나눠 오른쪽 정렬한다. 1280px 폭에서 가로로 넘치지 않는다. 위키 lint 결과는 main 행의 보조 줄에 문제의 종류 수를 적고 마지막 점검이 중단됐으면 「점검 중단」을 붙인다. 항목별 개수와 점검 시각은 펼침 안에 둔다. 네 개수는 링크·쌍·카드로 단위가 달라 더하지 않는다.
- SLO 판정의 초과 지표는 판정을 눌러 펼친다.
- 색인 동기화 안내는 「설명」 안에 둔다. 마지막 색인 게시 시각은 항상 보인다.
- 최근 오류는 필터와 상세 진단 펼침을 유지하고, 사유 설명은 자르지 않는다.

## Wiki

Wiki 탭에서는 셸의 프로젝트 트리 자리에 카드 목록이 온다. 목록 위에는 프로젝트·워크트리 선택, 프로젝트 작업 메뉴(`···`), 카드 필터, 검색이 있다. 오른쪽은 고른 카드이고, 고른 카드가 없으면 처리 현황과 원문 경로 제외 설정이다. 처리 현황은 상태마다 이름, 개수, 뜻을 한 줄에 적는다. 완료·보관 개수는 처리 현황의 펼침 안에 둔다. 목록 위의 「처리 현황」 줄에는 실패와 지켜볼 상태의 카드 수를 함께 적는다. 관련 카드는 상세의 관련 카드 줄에 두고, 연결할 카드가 없는 이름은 링크 없는 글자로 적는다.

| 상황 | 동작 |
|---|---|
| 폭 760px 이하 | 한 열이다. 카드를 고르면 목록을 접고 상세를 보이며, 상세 위의 「목록」으로 돌아간다. |
| 키보드 | 목록은 링크 목록이고 `Tab` 정지점은 하나다. `ArrowUp`·`ArrowDown`·`Home`·`End`로 옮기고 `Enter`로 연다. 넓은 화면에서 카드를 열면 초점은 목록에 남고, 좁은 화면에서는 상세 제목으로 간다. 「목록」을 누르면 초점은 열었던 카드로 돌아온다. |
| 직접 링크 | `#wiki?target=…&card=…`과 `&from=recall`을 그대로 쓴다. 새로고침, 뒤로 가기, 새 탭에서 같은 카드가 열린다. 필터와 검색어는 주소에 넣지 않는다. |
| 목록에 없는 카드 | 필터·검색·목록 한도 밖의 카드도 주소로 열린다. 목록에는 선택 표시가 없다. |
| 프로젝트 미선택 | 선택 목록의 `All Projects`이다. 프로젝트를 고르라는 안내를 보인다. 조회할 수 없는 체크아웃은 선택지에서 비활성이다. |
| 카드 없음 | 조건에 맞는 카드가 없으면 목록에 그렇게 적는다. 처리 현황은 계속 볼 수 있다. |
| 삭제된 카드 | 서버 오류를 상세 자리에 보이고 처리 현황으로 가는 링크를 둔다. 목록은 그대로 쓴다. |
| 휴지통 | 필터 「휴지통」으로 본다. 상세에 휴지통 상태와 재컴파일 동작이 있다. |
| 읽기 전용·worktree | 조회는 같다. 재컴파일, 다시 검수, 제외 경로 변경은 지금과 같은 조건으로 막고 이유를 보인다. worktree에는 원장 기록이 main 기준이라는 안내를 둔다. |
| 카드 8,000장 이상 | 서버에 한 번에 200장을 요청한다. 필터와 검색은 서버가 전체 카드에 적용한다. 잘렸으면 목록 끝에 안내한다. 목록을 가상화하지 않는다. |
| 원문 | 카드를 열면 첫 번째 원문을 읽어 나란히 보인다. 원문이 여럿이면 버튼으로 바꾸고, 닫을 수 있다. 폭 1240px 이하에서는 원문이 본문 아래에 온다. 읽지 못하면 원문 자리에만 오류를 보인다. |

## 나머지 화면

| 화면 | 적용 |
|---|---|
| Recall | 타임라인과 Playground의 기준 설명은 「설명」 안에 둔다. `refused`는 적색, `partial`·`lexical_only`·`degraded`·`fallback`은 황색이고 나머지는 글자다. 카드 경로는 밑줄 글자다. |
| Runtime | 자원 부족·기준 미충족·재확인 대기·Selector 비활성만 황색이다. 지표 상자는 구분선 있는 칸으로 바꾼다. 작업 상태의 뜻은 「설명」 안에 둔다. |
| Settings | 표와 선택칸을 유지하고 적용 범위 설명은 「설명」 안에 둔다. 저장 실패는 항상 보인다. |
| 모달 | 브라우저 기본 `<dialog>`를 모달로 연다. 초점은 취소 버튼에서 시작해 창 안에 머물고 닫으면 열었던 버튼으로 돌아간다. 실행 중에는 `Escape`와 바깥 누르기로 닫히지 않는다. |
| 코멘트 서랍 | 코멘트를 가로줄로 나눈다. 열림·해결됨은 글자다. |

## 기존 기능의 위치

| 기능 | 위치 |
|---|---|
| 테마 전환 | 없음. 라이트만 쓴다. |
| 화면 탭, 선택한 대상 | 상단. 탭이 앞이고 대상이 뒤라 이름 길이에 따라 탭이 움직이지 않는다. |
| SSE 상태, 유휴 종료 시간, 버전, 재시작, 읽기 전용, 요소 선택, 코멘트 | 상단 오른쪽 |
| 프로젝트 검색, 접기, 숨긴 체크아웃 | 사이드바. Wiki 탭에서는 선택 목록이 숨기지 않은 체크아웃을 보인다. |
| 색인 동기화 요청, 프로젝트 설정 해제 | 프로젝트 `···` 메뉴. Wiki 탭에서는 선택 목록 옆 |
| 상태 재스캔, 휴지통 비우기, 숨긴 체크아웃 | Overview 체크아웃 표 제목 줄 |
| SLO 기준, 동기화 안내 | Overview 체크아웃 표의 「설명」 |
| 오류 코드 목록, 상세 진단 | Overview 최근 오류 |
| 카드 처리·검수·중복·이관 상태 | Wiki 처리 현황 |
| 카드 완료·보관 개수 | Wiki 처리 현황의 펼침 |
| 원문 경로 제외 | Wiki 처리 현황 아래 |
| 카드 frontmatter, 검수 판정, 원문 보기, 다시 검수, 재컴파일 | Wiki 상세 |
| 게시 용량 보류, 1.x 이관 대기 | Wiki 처리 현황에 항상 표시 |
| 정리, 롤백, 정답 판정 전환, 모델 선택, 서버 종료 | Runtime의 같은 구역 |

「게시 보류」는 정상 상태라 무채색이다. 검수 보류와 검수 실패는 각각 황색과 적색이다.

## 고칠 파일

| 묶음 | 파일 |
|---|---|
| 테마 | `ui/index.html`, `ui/src/theme.ts`(삭제), `ui/src/App.tsx`, `ui/src/components/Topbar.tsx`, `ui/src/styles.css` |
| 공통 | `ui/src/components/`의 `Badge`, `SectionHead`(새 파일), `AlertBanner`, `SidebarTree`, `ProjectActionsBar`, `ActionConfirmModal`, `UiCommentsDrawer`, `WikiCardActions`, `ui/src/checkoutState.ts` |
| Recall·Runtime·Settings | `ui/src/pages/`의 세 화면과 `GlobalSelectorSection`, `SelectorLearningStatus`, `WakeResourceStatus`, `SearchNeedSettingsPanel`, `TeacherModelPanel` |
| Overview·Wiki | `ui/src/pages/OverviewPage.tsx`, `ui/src/pages/WikiPage.tsx`, 새 파일 `ui/src/components/WikiSidebar.tsx`(왼쪽 목록)와 `WikiProcessing.tsx`(처리 현황), Wiki 탭의 셸 배치(`App.tsx`) |
| 빌드 | `ui/dist/` |
| 문서 | [요구사항](../requirements-dashboard-feedback.md), [대시보드 설계](../design-local-web-ui.md), [UI 도메인](../../memvane/ui/README.md) |

테마·공통·Recall·Runtime·Settings를 한 커밋으로, Overview·Wiki·빌드를 다음 커밋으로 둔다. Overview·Wiki와 빌드는 위키 lint 변경이 main에 있는 상태에서 고친다.

## CGC 영향

이 worktree를 인덱싱해 조회했다. CodeGraphContext는 함수 호출만 잇고 JSX 사용과 `.tsx` import를 잇지 않아 컴포넌트는 `rg`로 보완했다.

| 기호 | 제품 사용처 | 시험 |
|---|---|---|
| `useTheme` | `App` | 없음 |
| `branchText` | `CheckoutTable`(Overview), `ProjectBreadcrumb`, `TreeNode` | 없음 |
| `dotTone`(삭제), `Dot` | `CheckoutTable`, `TreeNode`, `Topbar`. 구현 뒤 `Dot`은 `Badge`만 쓴다 | 없음 |
| `WikiPage` | `App` | 없음 |
| `LatencyBar` | `RecallPage`의 타임라인 행 | 없음 |
| `relatedHref`, `wikiLintText`(유지) | `WikiPage`, `OverviewPage` | `related-link.test.mjs`, `wiki-lint.test.mjs` |
| `generatedChips`, `OutcomeRows`, `outcomeFields`(공개) | `WikiCardActions`에서 `WikiSidebar`, `WikiProcessing`, `WikiPage`로 | 없음 |
| `Badge` | Overview, Recall, Runtime, Wiki와 컴포넌트 아홉 파일 | 없음 |
| `AlertBanner`, `SidebarTree`, `Topbar` | `App` | 없음 |
| `ProjectActionsBar`, `SloStatus` | Overview | 없음 |
| `ActionConfirmModal` | `LearningActionsPanel`, `CleanupActionPanel`, `WikiTrashButton`, `ReadOnlyControl`, `WikiCardActions`, `ProjectMenuControl` | 없음 |
| `DORMANT_TOGGLE_TITLE`(유지) | 사이드바, Overview | `memvane/ui/tests/dormant-toggle.test.mjs` |

영속 데이터는 브라우저 localStorage의 `memvane-ui-theme` 하나이고 읽고 쓰는 곳은 `theme.ts`뿐이다. 남은 값은 아무도 읽지 않는다. 서버 DTO와 원장의 reader·writer는 바뀌지 않는다.

## 시험 계획

- `ui`의 typecheck와 build, `npm run lint`, `npm run quality`.
- focused: `tests/structure/static.test.mjs`, `memvane/ui/tests/`의 `alert-groups`, `dormant-toggle`, `overview-refresh`, `global-selector-retry`, `related-link`, `wiki-lint`. `ui/dist`를 다시 빌드하는 커밋에서 digest 시험까지 통과해야 한다.
- 임시 HOME과 fixture state root에 합성 프로젝트를 만들고 실제 서버로 띄워 다섯 화면, 모달, 코멘트 서랍을 1440px과 1280px에서 본다. 가로 넘침, 콘솔 오류, 글자 대비를 함께 잰다.
- 모달은 초점 시작·가두기·복귀와 `Escape`를 실제 키 입력으로 확인한다.
- Overview·Wiki는 760px 폭, 목록 방향키, 직접 링크·새로고침·뒤로 가기, 없는 카드, 휴지통, 읽기 전용, 200장에서 잘린 목록을 더 확인한다.
