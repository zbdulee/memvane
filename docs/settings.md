# 프로젝트 설정

## Minimal settings

프로젝트의 `.memvane/settings.json`은 온보딩 전에 준비합니다. 에이전트에게 설정을 요청하거나 직접 편집할 수 있습니다.

```json
{
  "name": "my-project",
  "skipPaths": ["node_modules", "dist"],
  "diagnostics": {"enabled": false}
}
```

허용하는 최상위 키는 `name`, `skipPaths`, `diagnostics`, `contextLearning`, `sharedLearning`입니다. 이 밖의 키가 있거나 필수 `name` 또는 입력한 `skipPaths`가 유효하지 않으면 설정 전체를 사용할 수 없으며 온보딩은 `minimal_settings_required`로 거절합니다. `collections`, `collectionPaths`, `minScore`, `topN`, `compile`, `semanticDedup` 등은 설정 파일에 적는 키가 아닙니다.

- `name`: 필수 문자열입니다. 영문자 또는 숫자가 하나 이상 있어야 하며, 이를 정규화해 raw collection 이름과 `-wiki` 접미사가 붙은 wiki collection 이름을 만듭니다.
- `skipPaths`: 원문 제외 규칙 배열입니다. 생략하면 추가 제외 없이 동작합니다. 점으로 시작하는 경로와 `.memvane`은 원문 생성 대상에서 제외합니다. `.memvane/wiki`의 카드는 검색 대상입니다.
- `contextLearning`: 선택 객체이며 `capture`, `autoCycle`에 boolean을 사용합니다. 생략한 필드의 기본값은 모두 `true`입니다.
- `sharedLearning`: 선택 객체이며 `enabled`, `autoApply`는 boolean, `root`는 절대 경로 문자열, `profile`은 `qmd-local-learning-profile-v1`입니다.

학습 블록의 형식이 틀리면 `capture`·`autoCycle`·공유 학습을 끄고 `learning_settings_invalid`를 기록합니다. SessionStart는 잘못된 블록과 고치는 방법을 안내합니다. 나머지 프로젝트 설정은 유지합니다.

### 원문 제외 패턴

`skipPaths`는 위키 생성과 새 편집 캡처에 적용하는 순서 있는 Git ignore 패턴입니다. 제외 원문을 인용한 기존 카드는 검색에서 즉시 숨기고 디스크에 보존합니다. 제외로 쓰지 못한 추출 결과는 그 원문 revision의 결과로 남고, 제외를 해제해도 다시 쓰지 않습니다. 그 카드는 원문이 다시 바뀌거나 수동 재컴파일을 요청할 때 다시 만들어집니다. 다만 그 원문을 함께 인용하던 공유 카드의 다른 원문이 지워지면, 공유 카드를 갱신하기 위해 그 원문을 한 번 다시 추출합니다.

패턴 기준은 `.memvane` 디렉터리의 상위인 프로젝트 루트입니다. `/docs/draft.md`는 해당 파일에, `build/`는 모든 깊이의 `build` 디렉터리에 일치합니다. 같은 경로 요소에 여러 규칙이 일치하면 마지막 규칙을 적용합니다. `!`로 다시 포함하려면 상위 디렉터리도 포함돼 있어야 합니다. 예를 들어 `build/*` 다음의 `!build/keep.md`는 해당 파일을 포함합니다. 연결 worktree는 main의 제외도 상속합니다.

대시보드에서 편집할 때는 경로 요소에 붙은 연속 별표(예: `a**b`), POSIX 문자 클래스, 역순 범위(예: `[z-a]`), 이스케이프한 경로 구분자를 거절합니다. 설정 파일에 직접 적은 미지원 줄은 그 줄의 고정 상위 경로 전체를 제외하며, 고정 상위 경로가 없으면 프로젝트의 모든 원문을 제외합니다. 대시보드의 프로젝트 설정은 해당 줄 번호와 제외 범위를 표시합니다. `**/a`, `a/**/b`, `a/**`처럼 `**`가 독립한 경로 요소인 패턴은 지원합니다.

1.1.17 업데이트는 기존 배열을 그대로 사용합니다. `build`가 가리키는 이름은 `build`이며, `rebuild` 같은 이름은 `build` 항목만으로 제외되지 않습니다. `docs/a.md`는 루트의 파일을 제외하고 `build/`는 모든 깊이의 `build` 디렉터리를 제외합니다. 이 차이로 원문의 위키 생성·편집 캡처 범위와 기존 카드의 검색 후보가 달라질 수 있습니다. 위키 색인 용량을 넘으면 한도에 맞는 카드부터 게시하고 나머지는 디스크에 보존합니다.

위키 카드 개수나 바이트가 한도의 90%에 도달하면 새 카드 생성을 보류하며, 용량이 확보되면 다시 허용합니다.

### 학습 teacher

온보딩한 프로젝트의 자동 학습은 기본 teacher로 학습 사례에 정답 라벨을 붙입니다. 사례를 만든 세션의 호스트 CLI(Claude Code의 `claude` 또는 Codex의 `codex`, 같은 계정·같은 제공자)로 편집 텍스트와 후보 카드 본문만 보냅니다. Git이나 `skipPaths`로 제외된 원문의 편집은 새 학습 사례로 수집하지 않습니다. 학습과 평가는 이 머신에서 합니다.

`settings.json`에는 teacher 키가 없습니다. teacher를 끄려면 에이전트에게 "MemVane teacher 꺼줘"처럼 요청하세요. setup skill이 그 프로젝트의 학습 namespace에 끄기 표시를 남기고, "다시 켜줘"로 되돌립니다. 끄는 방법은 이 요청 하나이고, 환경 변수로는 끌 수 없습니다. 꺼져 있어도 수집·recall·로컬 학습은 계속되고, 이미 teacher로 바뀐 학습 설정은 그대로 둡니다. 학습 전체를 끄는 것은 위의 `contextLearning`·`sharedLearning` 값입니다.

호스트별 teacher 모델과 effort(`low`·`medium`·`high`·`xhigh`, 기본값 `high`)는 대시보드 **설정** 탭의 **정답지 생성 모델 설정** 카드에서 선택할 수 있으며, 설정은 `~/.config/memvane/teacher-model-settings.json`에 저장됩니다. 파일이나 항목이 없으면 번들 tier 기본값과 기본 effort `high`를 사용합니다.

### diagnostics — 상세 진단

온보딩한 프로젝트의 상세 진단은 기본으로 켜져 있습니다. 프로젝트에서 끄려면 `"diagnostics": {"enabled": false}`를 설정합니다. 상세 진단에는 예외 메시지와 자식 프로세스 stderr가 포함될 수 있으며 설치별 비공개 이벤트 로그에 저장합니다.

프로젝트 루트가 raw 원천이고 `.memvane/wiki`가 wiki 원천입니다. 검색 색인에는 위키 카드만 게시합니다. 원문은 카드 생성과 출처·최신성 확인에 쓰입니다. 카드 생성·검증에는 플러그인의 기본 호출 예산이 적용됩니다. 기본 예산에서 한 run의 유료 호출 최악 상한은 최대 141회이며, 검증 backlog의 기아 방지 예약 한 번을 포함합니다.

### 프롬프트 검색 게이트

프롬프트 검색 게이트는 `UserPromptSubmit` 프롬프트 recall에서 **카드 Selector**보다 먼저 실행되어, 검색할 거리가 없는 프롬프트에서 불필요한 위키 검색(질의 임베딩·provider wake·semantic 검색·카드 Selector)을 건너뛰고 아무것도 주입하지 않습니다.

이 설정은 모든 프로젝트에 공통 적용되며 `~/.config/memvane/search-need-settings.json`(`XDG_CONFIG_HOME`이 절대 경로이면 그 아래 `memvane/search-need-settings.json`)에 저장됩니다. 기본값은 `on`이며, 대시보드 **설정** 탭의 **프롬프트 검색 게이트** 카드에서 `on`(검색 건너뛰기 적용)·`shadow`(판정만 기록하고 검색은 그대로 실행)·`off`(비활성) 중 하나를 선택할 수 있습니다. 파일이 없거나 형식이 틀리면 기본값 `on`을 사용합니다.

프로세스 단위로 모드를 바꾸려면 `MEMVANE_SEARCH_NEED` 환경 변수를 지정합니다(`on`·`shadow`·`off`). 유효한 `MEMVANE_SEARCH_NEED` 값은 `search-need-settings.json`과 기본값 `on`보다 우선합니다.

### 위키 모델과 effort

대시보드 **설정**에서 생성, 검수, 중복 검토 행마다 실행 CLI, 모델, effort를 순서대로 선택합니다. 이 설정은 모든 프로젝트에 적용됩니다. 실행 CLI는 `phaseClis`에, 단계별 모델은 `phaseModels`에 저장합니다. 모델을 공통 모델로 두면 해당 CLI의 `models` 값이나 CLI 기본값을 따릅니다. 설정 파일은 `~/.config/memvane/extractor-settings.json`입니다. `XDG_CONFIG_HOME`이 절대 경로이면 그 아래 `memvane/extractor-settings.json`을 씁니다.

```json
{
  "phaseClis": {"generation": "host", "verify": "host", "semanticDedup": "host"},
  "models": {"claude": "claude-haiku-5-5", "codex": "gpt-6-luna", "hermes": null},
  "reasoningEffort": {
    "claude": {"generation": "low", "verify": "low", "semanticDedup": "medium"},
    "codex": {"generation": "low", "verify": "low", "semanticDedup": "medium"},
    "hermes": {"generation": "low", "verify": "low", "semanticDedup": "medium"}
  }
}
```

예시에 나온 값이 기본값입니다. 기존 파일의 공통 `cli`는 단계별 설정을 저장하기 전까지 생성과 기존 카드의 백그라운드 중복 검토에 적용됩니다. 변경한 설정은 다음 위키 모델 호출부터 읽습니다. Hermes 모델을 지정할 때는 `공급자:모델ID`를 사용합니다. effort에는 `low`, `medium`, `high`, `xhigh`를 적을 수 있습니다.

Hermes로 위키를 생성할 때 적용할 모델 지정이 없으면 MemVane은 활성 Hermes 프로필의 `config.yaml`에서 `model` 블록의 공급자와 모델 이름을 읽어 Hermes에 명시적으로 전달합니다. Hermes 호출은 사용자 설정 전체를 건너뛰는 격리 모드를 사용합니다. 프로필에서 유효한 공급자와 모델을 읽을 수 없으면 Hermes가 내장 기본 설정으로 모델을 선택합니다.

실행 CLI는 **호스트 따라가기**와 이 머신에 설치된 CLI(**Claude**, **Codex**, **Hermes**) 중에서 선택할 수 있습니다. 호스트 따라가기에서는 생성은 작업을 등록한 호스트로, 검수와 신규 카드의 중복 검토는 카드를 생성한 CLI로 실행하며 각 호스트의 기본 모델과 기본 effort를 자동 적용합니다(대시보드에서 별도 모델·effort를 지정하지 않습니다). Antigravity에서 등록한 작업은 생성 CLI를 지정해야 위키 카드를 생성합니다. 카드 쌍을 훑는 백그라운드 중복 검토는 등록 호스트가 없으므로 사용 가능한 CLI를 고릅니다. 특정 CLI를 선택한 단계에서는 해당 CLI의 모델 목록과 effort를 바로 선택할 수 있습니다. 모델 목록에는 CLI나 공급자의 캐시가 사용될 수 있으며, Hermes는 현재 프로필 공급자의 모델을 먼저 표시합니다.

선택된 route는 설정에서 유도한 프로젝트·collection·wiki 루트 identity를 묶습니다. `name` 변경으로 identity가 달라지면 route가 거절됩니다. `skipPaths` 변경은 다음 sync가 게시하는 색인에 반영되며, 필요한 reader 재봉인이 끝날 때까지 recall은 컨텍스트 없이 끝날 수 있습니다.

설정 파일만으로 작업이 시작되지는 않습니다. 프로젝트를 온보딩해야 색인·recall·compile·학습이 동작합니다. 선택을 해제하려면 에이전트에게 restore를 요청하세요. 기존 설치 디렉터리는 보존되며 이후 다시 온보딩할 수 있습니다.

로컬 임베딩 런타임은 `~/.local/state/memvane/v2/embed-runtime`에 있습니다. 설치와 다운로드는 setup skill의 검토·승인을 따릅니다. 진단과 데이터 처리 범위는 [privacy.md](privacy.md)를 참고하세요.
