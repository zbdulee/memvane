# 임베딩 런타임 검증

세대 검증은 디렉터리를 `O_NOFOLLOW | O_DIRECTORY`로 연 뒤 `os.scandir`로 나열한다. 문자열 경로에 `lstat`를 호출하고, 검증을 통과한 파일은 manifest의 예상 목록에서 뺀다. 목록을 끝까지 읽지 못하면 I/O 오류가 전파된다. 한 훅에서는 성공한 세대 증명을 재사용하고 attestation은 호출마다 대조한다.

캐시를 사용할 때는 디렉터리와 파일의 소유권 및 권한을 확인한다. 프로세스는 마지막으로 읽은 캐시 파일의 경로와 장치, inode, 크기, mtime_ns, ctime_ns가 일치할 때 파싱한 행을 재사용한다. 캐시 파일을 교체하거나 수정하면 다시 읽는다. 런타임 파일의 inode, 크기, mtime_ns, ctime_ns는 행을 사용할 때마다 대조한다. 변경된 파일은 이전 캐시 행에 일치하지 않아 다시 해시한다.

## CGC 영향

- 제품에서 `_verify_generation`은 `verify_attested_files`, `select`, `select_generation`, `_seal`, `_reactivate`가 호출한다. CGC는 마지막 호출을 중첩 호출 대상인 `_described`에 연결한다. 실제 호출 위치는 `rg`로 확인한다.
- `digest`와 `cache_for`의 제품 호출부는 세대 검사와 `provider.api.runtime_file_sha256`이다. 후자는 `journal.install_journal._v1_provider_manifest`가 호출한다. 외부 파일의 SHA-256은 기존 프로세스 캐시 함수를 사용한다.
- 캐시 파일은 `Digests.flush`가 쓰고 `Digests._load`가 읽는다. v1.1.18도 같은 입출력 함수, 스키마 및 행 키를 사용한다.
- 시험 호출부는 provider의 `test_runtime_hash_cache`, `test_runtime_generation_review`와 provider provision fixture다. `test_reattest`, host `test_read_proof_hooks`, resident `test_default_attestation`은 provider API를 호출하거나 대역을 넣는다. journal `test_journal_v4`와 `reattest-hook`은 증명 진입점을 통해 검사한다.

## 합성 측정

이전 writer가 만든 931,124바이트 캐시를 2,753개 파일이 있는 동일한 합성 세대에 사용한다. 각 Python에서 전후를 번갈아 8회씩 새 프로세스로 측정한다. 캐시 미스가 발생하면 측정을 실패 처리한다.

| Python | 세대 검증 CPU 중앙값 | 런타임 파일 3개 검증 CPU 중앙값 |
| --- | --- | --- |
| 3.13.12 | 159.017 → 67.294 ms (57.68% 감소) | 13.306 → 0.407 ms (96.94% 감소) |
| 3.9.6 | 148.873 → 82.583 ms (44.53% 감소) | 15.605 → 0.653 ms (95.82% 감소) |

측정 시간은 14.2초다. 시작과 종료 부하 평균(1·5·15분)은 21.55/18.99/14.95와 21.41/19.04/15.01이다.
