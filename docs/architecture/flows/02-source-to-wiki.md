# 02 원본 소스에서 위키 카드까지

원본(raw) 텍스트 문서의 변경은 두 입력을 통해 위키 source queue에 들어갑니다.

- 편집 hook 이벤트(`enqueue_payload`): hook은 `.memvane/compile/edit-inbox.jsonl`에만 append하고, compile worker가 이를 source queue로 옮깁니다.
- sync가 감지한 변경 목록(`enqueue_changed_sources`): source queue에 바로 넣습니다.

두 경우 모두 메타데이터만 append하며 LLM을 호출하지 않습니다. 이후 비동기 worker `process_job`이 route identity·경로 범위·안정 snapshot·비용 가드를 통과한 job에 대해서만 extractor(모델 호출 경계)를 실행합니다. 그 결과로 위키 카드와 verify 대상이 만들어집니다.

이 과정에서 raw는 카드 생성 입력과 path·hash freshness 메타데이터로만 쓰입니다. 카드 compile이 끝났다고 해서 MemVane 색인 sync까지 끝난 것은 아닙니다(03 참조). 공식 Antigravity의 자동 편집 이벤트는 현재 이 경로로 들어오지 않습니다(01 참조).

```mermaid
flowchart TD
  subgraph IN["입력"]
    PT["편집 hook payload run-hook compile 또는 Hermes index"]
    SY["sync 가 감지한 변경 원문 목록"]
  end
  subgraph ENQ["동기 enqueue 위키 소유 모듈 LLM 호출 없음"]
    GT{"event scope compile queue 경로 게이트"}
    NQ["queued 0 과 사유 반환"]
    PR["편집 이벤트 기록"]
    WK["laya-compile wake 요청"]
  end
  IB[("edit-inbox.jsonl .memvane/compile")]
  SQ[("compile source queue .memvane/compile")]
  PLG[("wiki freshness pending ledger")]
  subgraph WRK["비동기 compile worker"]
    AB["recover_pending_refreshes 편집 inbox 흡수"]
    RI{"selected route identity 일치"}
    KP["skipped 기록 후 job 보존"]
    SC{"source 경로 확장자 컬렉션 role 검사"}
    SN["pending 바인딩 후 안정 snapshot 과 hash"]
    CG{"suppression 또는 already compiled revision"}
    EX["extractor 실행 모델 호출 경계"]
  end
  CL[("compile candidate ledger")]
  WC[("위키 카드 .memvane/wiki 와 verify queue")]
  NX["MemVane 색인 sync 는 별도 단계 03"]

  PT --> GT
  SY --> GT
  GT -->|"거부"| NQ
  GT -->|"편집 이벤트 통과"| PR
  PR --> IB
  PR --> WK
  GT -->|"sync 경로 revision hash 중복 인식"| SQ
  SQ --> WK
  WK -.->|"비동기 실행"| AB
  IB -.-> AB
  AB --> PLG
  AB -->|"큐에 없는 최신 미해결 이벤트 중 현재 compile 대상"| SQ
  SQ -.->|"queue claim 후 process_job"| RI
  RI -->|"불일치 또는 route 사라짐"| KP
  KP --> CL
  RI -->|"일치"| SC
  SC -->|"실패 extractor_failed"| CL
  SC -->|"통과"| SN
  PLG -.->|"latest unresolved 읽기"| SN
  SN -->|"source 읽기 실패"| CL
  SN -->|"snapshot 확보"| CG
  CG -->|"skip 기록"| CL
  CG -->|"진행"| EX
  EX --> WC
  WC -.->|"카드 변경은 이후 색인 입력"| NX
```

## Implementation and evidence

### 현재 구현

- [`wiki_compile_enqueue.enqueue_changed_sources`](../../../memvane/wiki/intake/wiki_compile_enqueue.py)의 docstring과 진입 가드: sync 경로입니다. docstring에 따르면 LLM을 호출하지 않고 메타데이터만 append합니다. `compile_gate`·`_safe_queue_path`에서 걸리거나 후보가 없으면 사유만 반환합니다. 제외 정책을 읽지 못하면 `compile_candidates`가 `SkipPolicyUnavailable`을 던지고, 호출부는 기준선을 전진시키지 않아 다음 회차가 같은 변경을 다시 봅니다.
- [`wiki_compile_enqueue.enqueue_changed_sources`](../../../memvane/wiki/intake/wiki_compile_enqueue.py)의 revision hash 구간: 수동 sync는 이번 wake 대상 행에 대해서만 revision hash를 계산합니다. 덕분에 enqueue 후 snapshot을 기록하기 전에 실패했다가 재시도하더라도 같은 revision의 행을 알아봅니다. hash가 없는 행은 같은 revision으로 보고 중복 제거하지 않습니다. 같은 작업 키의 새 관측이 들어오면 아직 claim하지 않은 기존 행과 병합해 교체합니다.
- [`wiki_compile_enqueue.enqueue_changed_sources`](../../../memvane/wiki/intake/wiki_compile_enqueue.py)의 wake 요청: 기록된 행이나 대기 중인 wake가 있으면 `wiki_selected_laya.request_compile`을 호출합니다.
- [`memvane/wiki/intake/wiki_compile_enqueue.py`](../../../memvane/wiki/intake/wiki_compile_enqueue.py)의 `enqueue_payload`: 편집 이벤트 경로입니다. 이벤트 종류, `postToolUse` 설정, compile gate, queue 경로를 차례로 검사합니다. hook은 `pending_only=True`로 호출하며, `wiki_freshness.record_pending_refresh`가 `edit-inbox.jsonl`에 이벤트를 한 줄 append합니다. source queue에는 쓰지 않습니다. 이어서 `host_response._record_edit_compile`이 이벤트를 기록했거나 기록에 실패했을 때 `laya-compile` wake를 요청합니다.
- [`wiki_compile_worker.recover_pending_refreshes`](../../../memvane/wiki/compile/wiki_compile_worker.py): inbox를 `wiki-pipeline.sqlite3`의 pending ledger로 흡수하고, 원문별 최신 미해결 이벤트 가운데 아직 큐에 없고 여전히 compile 대상인 것만 source queue에 넣습니다.
- [`wiki_compile_enqueue.enqueue_payload`](../../../memvane/wiki/intake/wiki_compile_enqueue.py)의 입력 검사: host가 이미 해석하고 증명한 payload를 받으며, dict가 아닌 입력은 `invalid_payload`로 돌려줍니다.
- [`wiki_compile_worker.process_job`](../../../memvane/wiki/compile/wiki_compile_worker.py)의 반환 계약과 selected route 검사: 반환값에 verify 대상 카드 목록이 포함됩니다. selected route identity가 바뀌었거나 route가 사라졌으면 `skipped`로 기록하고 job을 보존합니다.
- [`wiki_compile_worker.process_job`](../../../memvane/wiki/compile/wiki_compile_worker.py)의 원문 진입 검사: 다음 경우를 `extractor_failed`로 기록합니다: 경로 탈출, 원문 텍스트 확장자(`source_text.is_source_text`: `.md`·`.markdown`·`.mdx`·`.txt`·`.rst`·`.adoc`)가 아닌 파일, 숨김 경로, 컬렉션 불일치, compile source role이 아닌 파일.
- [`wiki_compile_worker.process_job`](../../../memvane/wiki/compile/wiki_compile_worker.py)의 pending 바인딩·snapshot·decode 구간: 최신 미해결 pending을 바인딩한 다음 안정 snapshot을 뜨고, `maxSourceChars` 한도 안에서 decode합니다.
- [`wiki_compile_worker.process_job`](../../../memvane/wiki/compile/wiki_compile_worker.py)의 비용 가드: extractor를 띄우기 전에 두 가지 비용 가드를 적용합니다. 하나는 verify inconclusive suppression이고, 다른 하나는 selected route에서 이미 compile된 revision입니다. 두 번째 가드는 `partialCompile`·`forceRecompile` job에는 적용하지 않습니다. 증명 카드가 있고 바인딩한 pending이 있으면 그 pending의 해결을 먼저 시도합니다.

### QA 증거와 미검증

- 설치 후보 QA 계약은 [release-agent-qa.md](../../release-agent-qa.md)에 있습니다. synthetic 시험 통과는 selected route의 end-to-end compile이 통과했다는 뜻이 아닙니다. 해당 호스트 QA는 검증되지 않았으며, 열린 QA 항목은 [로드맵](../../ROADMAP.md)에 있습니다.
- extractor 실행 이후의 카드 기록(`wiki_compile`)과 verify 처리 코드는 발췌 범위 밖입니다. 그래서 도표에서는 노드 하나로 요약했습니다.
- compile 완료는 위키 카드가 생성되었다는 뜻일 뿐입니다. memvane-db index generation 게시와 recall 반영은 별개 단계입니다.
- enqueue와 snapshot 기록 사이에서 실패하면 중복 재시도가 일어날 수 있습니다. revision hash가 없는 행은 재시도 때 같은 revision으로 인식되지 않습니다.
