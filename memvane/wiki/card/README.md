# Wiki 카드

카드 frontmatter, source revision과 신뢰 판정을 다룬다.

구현: `frontmatter_render.py`, `source_spans.py`, `wiki_card.py`, `wiki_freshness.py`, `wiki_source_missing.py`, `yaml_scalars.py`.

`trust.py`는 카드 근거와 원문 revision을 검증한다.

`frontmatter_render.py`는 카드 텍스트에 쓸 원문 revision 블록을 만든다.
`source_revisions.py`는 원문 revision을 넣을 카드를 읽고 완성된 텍스트를 게시한다.

`types.py`의 `related_values`·`card_identity`·`RelatedResolver`는 카드의 `related` 값이 어느 카드를 가리키는지 정하는 규칙이며 대시보드와 lifecycle의 위키 lint가 함께 쓴다. 값에서 `[[ ]]`·`|label`·`.memvane/wiki/` 접두를 벗긴 뒤 카드 경로, `.md`를 붙인 경로, 산 카드(`discarded`·`superseded`가 아닌 카드)의 `canonicalKey`(`normalize_identity` 일치, slug 비교 없음), 파일 stem 순으로 찾는다. 앞 단계에서 후보가 나오면 뒤 단계를 보지 않는다. 후보가 하나면 그 카드, 둘 이상이면 대상이 여럿, 없으면 대상 없음이다. 첫 경로 조각이 wiki collection 이름이면 그 조각을 뗀 값도 경로로 본다. 경로 모양의 값은 stem 단계에서 마지막 조각으로 찾는다(`auth/token` → `token.md`).
