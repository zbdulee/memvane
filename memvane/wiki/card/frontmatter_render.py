"""Top-level frontmatter field rendering for card text."""
from __future__ import annotations

from datetime import date
import re

from memvane.settings import types as settings_types
from memvane.wiki.card import yaml_scalars
from memvane.wiki.card.types import FRONTMATTER_RE, SOURCE_SPANS_KEY
from memvane.wiki.card.yaml_scalars import dump as yaml_scalar


def frontmatter_patch_scalar(key: str, value) -> str:
    if key == "updated" and type(value) is date:
        return value.isoformat()
    text = str(value)
    if key == "status" and text in settings_types.WIKI_STATUSES and re.fullmatch(r"[A-Za-z0-9_-]+", text):
        return text
    return yaml_scalar(value)


def _render_frontmatter_fields(text: str, updates: dict, blocks: dict | None = None) -> str | None:
    blocks = dict(blocks or {})
    if "status" in updates:
        blocks.setdefault(SOURCE_SPANS_KEY, None)
    match = FRONTMATTER_RE.match(text)
    if not match:
        return None
    lines = match.group(1).splitlines()
    seen = set()
    new_lines = []
    in_block = False
    for line in lines:
        if in_block:
            if not line.strip() or line[0].isspace():
                continue
            in_block = False
        # 블록 헤더 판정은 읽는 쪽(`yaml_scalars.closed_block_entries`)과 같은 규칙이다.
        if line and not line[0].isspace() and yaml_scalars.load(line.split(":", 1)[0].strip()) in blocks:
            in_block = True
            continue
        key = None
        if line and not line.startswith(" ") and ":" in line:
            key = line.split(":", 1)[0].strip()
        if key in updates:
            seen.add(key)
            if updates[key] is None:
                continue
            new_lines.append(f"{key}: {frontmatter_patch_scalar(key, updates[key])}")
        else:
            new_lines.append(line)
    for key, value in updates.items():
        if key not in seen and value is not None:
            new_lines.append(f"{key}: {frontmatter_patch_scalar(key, value)}")
    for key, entries in blocks.items():
        if entries:
            new_lines.append(f"{key}:")
            new_lines.extend(f"  - {entry}" for entry in entries)
    new_frontmatter = "\n".join(new_lines)
    return text[: match.start(1)] + new_frontmatter + text[match.end(1) :]


def _render_source_revisions(text: str, revisions: list) -> str | None:
    """Add the compiler-owned ``sourceRevisions`` block to a card that has none.

    Kept out of ``patch_frontmatter_fields`` because that function is a scalar
    patcher by construction: ``frontmatter_patch_scalar`` runs ``str(value)``
    through ``yaml_scalars.dump``, so a list lands as one quoted scalar line, and
    its ``None`` removal path drops only the ``key:`` line and would orphan a
    block value's indented children.  Teaching it a second shape puts its only
    scalar caller (``stamp_verification``) behind a branch it does not need.  Block-shaped frontmatter surgery already has a
    primitive here — ``yaml_scalars.frontmatter_sections`` — and ``rewrite_generated_card``
    uses it exactly this way.  Serialization stays in ``yaml_scalars``.

    **Fail-closed on any card that already declares the key, parseable or not.**
    ``recall.frontmatter_source_revisions`` reports a malformed block as "no
    proof", so keying off the parsed value would append a SECOND top-level
    header — which that same parser rejects as a duplicate declaration, leaving
    the card corrupted and still untrusted.  Only the structural key scan of
    ``yaml_scalars.frontmatter_sections`` separates "absent" from "present but unusable".

    The block goes directly after ``sources:`` so a backfilled card is
    byte-shaped like one ``markdown_page`` writes; a card with no ``sources``
    section has no provenance to extend and is refused.
    """
    emitted = yaml_scalars.dump_source_revisions(revisions)
    if not emitted:
        return None
    match = FRONTMATTER_RE.match(text)
    if not match:
        return None
    sections = yaml_scalars.frontmatter_sections(match.group(1))
    if sections is None:
        return None
    keys = {key for key, _ in sections}
    if "sourceRevisions" in keys or "sources" not in keys:
        return None
    merged: list[str] = []
    for key, lines in sections:
        merged.extend(lines)
        if key == "sources":
            merged.append("sourceRevisions:")
            merged.extend(f"  - {revision}" for revision in emitted)
    return text[: match.start(1)] + "\n".join(merged) + text[match.end(1):]
