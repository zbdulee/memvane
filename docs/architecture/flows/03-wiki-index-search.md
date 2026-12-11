# 03 위키 색인과 검색 주입

선택된 프로젝트의 recall은 설치 journal과 reader endpoint를 확인하고 현재 checkout의 view에 게시된 세대 하나를 pin합니다. view가 아직 게시되지 않았다면 컨텍스트 없이 끝납니다. 연결 worktree는 자기 view만 읽고 main이나 다른 worktree의 view로 폴백하지 않습니다.

검색 대상은 위키 카드입니다. 카드 본문·FTS·vector는 마지막 게시 세대에서 읽습니다. 선택과 순위 결정을 마친 최대 3장은 요청 checkout의 허용 raw root에서 인용 원문의 SHA-256과 길이를 확인합니다. 원문이 다르거나 없거나 확인할 수 없는 카드는 제외하고 빈자리를 채우지 않습니다. 기존 head 확인에서 검색 시점과 같은 checkout digest와 세대를 대조한 뒤 남은 카드를 주입합니다. source locator는 저장된 출처 정보에서 만들며 recall은 pending refresh 원장을 열지 않습니다.

```mermaid
flowchart LR
  H[호스트 recall] --> J[설치 journal과 endpoint 증명]
  J --> P[현재 checkout view pin]
  P -->|head 없음| E[컨텍스트 없음]
  P --> Q[게시 카드 lexical 및 vector 검색]
  Q --> V[최종 최대 3장 선택]
  V --> F[허용 raw root의 원문 SHA와 길이 확인]
  F -->|전원 탈락| E
  F --> G[기존 head와 checkout digest 재확인]
  G --> C[검증을 통과한 위키 카드 주입]
  S[편집 또는 SessionStart] --> W[laya-sync wake]
  W --> O[sync owner]
  O --> D[원문 경로와 지문 관측]
  O --> B[view 게시 및 head CAS]
  B --> P
```

색인 갱신은 runtime wake queue와 sync owner가 처리합니다. raw source는 위키 생성과 freshness 판정에 쓰며 raw 본문은 검색 색인에 넣지 않습니다. wake offer의 `dropped`는 큐에 작업이 남지 않았음을 뜻합니다.

구현은 `memvane/host/host_response.py`, `memvane/journal/journal_reader.py`, `memvane/recall/reader_dispatch.py`, `memvane/store/view/view_reader.py`, `memvane/sync/product_sync_worker.py`와 `memvane/runtime/runtime_work.py`에 있습니다. 저장 계약은 [view store 계약](../../development-view-candidate.md)을 참고합니다.
