# Wiki 카드

카드 frontmatter, source revision과 신뢰 판정을 다룬다.

구현: `frontmatter_render.py`, `source_spans.py`, `wiki_card.py`, `wiki_freshness.py`, `wiki_source_missing.py`, `yaml_scalars.py`.

`trust.py`는 카드 근거와 원문 revision을 검증한다.

`frontmatter_render.py`는 카드 텍스트에 쓸 원문 revision 블록을 만든다.
`source_revisions.py`는 원문 revision을 넣을 카드를 읽고 완성된 텍스트를 게시한다.
