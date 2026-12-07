# AGENTS.md

This file provides guidance to Codex and other coding agents when working with code in this repository.

## 필수 문서

작업 시작 시 [공통 개발 규칙](docs/dev/contexts/working-rules.md)을 반드시 읽는다. 해당 작업에 적용되는 아래 context 문서도 수정 전에 직접 읽는다. 링크 자체가 문서를 자동으로 불러오지는 않는다.

| 작업 경로·주제 | 읽을 문서 |
|---|---|
| `memvane/<domain>/` | 해당 도메인의 `README.md` |
| `hooks/`, `hermes_adapter/` | [host](memvane/host/README.md), [route](memvane/route/README.md) |
| 설치와 provider | [install](memvane/install/README.md), [provider](memvane/provider/README.md) |
| `skills/` | [skills](docs/dev/contexts/skills.md) |
| manifest·릴리스 | [release](docs/dev/contexts/release.md) |

위에 없는 경로도 공통 규칙을 따르고 관련 context와 그 문서가 가리키는 개발 문서를 찾아 읽는다.

## 검증 호스트와 smoke 분리

- 무거운 focused 검증(P2)은 로컬에 설정된 보조 원격 테스트 호스트에서 우선 실행한다.
- 전체 스위트(P4)의 기준은 CI다(PR CI는 head를 base에 병합한 ref를 checkout한다). 머지 조건은 최종 커밋의 focused 검사(P2) 통과와 독립 리뷰 완료다. 릴리스(태그·GitHub Release·설치)도 CI를 기다리지 않는다. CI는 머지·릴리스 뒤 백그라운드로 확인하고 실패하면 main에서 바로 고쳐 다음 패치로 낸다. 보조 원격 테스트 호스트의 P4는 CI가 덮지 않는 조건에만 쓴다.
- 릴리스 smoke 계정·실행 환경은 개발 테스트와 분리해 유지한다. 개발 테스트가 smoke 계정이나 smoke 산출물 경로를 공유하지 않는다.
- 원격 테스트 호스트와 smoke 환경의 호스트명·계정·경로는 로컬 비공개 설정·기록에만 두고, 공개 코드·문서에 적지 않는다.
- 실행 명령·병렬도·자원 보호 기준은 [공통 개발 규칙](docs/dev/contexts/working-rules.md)과 [개발 자원 보호](docs/development-resource-safety.md)를 따른다.
