"""Atomic source revision metadata updates for wiki cards."""
from __future__ import annotations

from pathlib import Path

from memvane.kernel.atomic_rename import write_text_atomic
from memvane.wiki.card.frontmatter_render import _render_source_revisions


def insert_source_revisions(path: Path, revisions: list, *, expected_text=None, publish=None) -> bool:
    text = expected_text
    if text is None:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False
    patched = _render_source_revisions(text, revisions)
    if patched is None:
        return False
    return publish(patched) if publish is not None else write_text_atomic(path, patched)
