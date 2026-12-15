"""Admission of net card growth against the selected wiki's publication usage."""
from __future__ import annotations

import os
from pathlib import Path

from memvane.store import types as store_types
from memvane.wiki.card import api as card_api
from memvane.wiki.intake import api as intake


HOLD = '_wikiCapacityHold'
BUDGET = '_wikiCapacityBudget'
NEAR = 'wiki_store_capacity_near'
UNAVAILABLE = 'wiki_store_capacity_unavailable'


def _republishes_source(root, paths, source):
    for relative in paths:
        try:
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
            with os.fdopen(os.open(root / relative, flags), 'rb') as handle:
                data = handle.read(16_384)
        except OSError:
            continue
        if not data.startswith(b'---\n') or b'\n---\n' not in data[4:]:
            continue
        end = data.index(b'\n---\n', 4)
        try:
            block = data[4:end].decode('utf-8')
        except UnicodeError:
            continue
        if any(item.get('path') == source['path'] for item in card_api.frontmatter_source_revisions(block)):
            return True
    return False


def admission(selected, source, job):
    """Return a hold code, or a write budget for a source that can refresh in place."""
    decision = selected[0]
    wiki = next((item['sourceRoot'] for item in decision.get('collections', ()) if item['role'] == 'wiki'), None)
    job.pop(BUDGET, None)
    if wiki is None:
        return None
    usage = {}
    try:
        intake.schema3_wiki_cards(wiki, usage=usage, bounded=True, selected=selected)
        members = (9 * store_types.MAX_MEMBERS + 9) // 10 - usage['members']
        bytes_left = (9 * store_types.MAX_WIKI_BYTES + 9) // 10 - usage['bytes']
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return UNAVAILABLE
    job.pop(HOLD, None)
    if not usage['unselectedMembers'] and members > 0 and bytes_left > 0:
        return None
    if _republishes_source(Path(wiki), usage['paths'], source):
        bounded_members = 0 if usage['unselectedMembers'] else max(0, members)
        bounded_bytes = 0 if usage['unselectedMembers'] else max(0, bytes_left)
        job[BUDGET] = {'members': bounded_members, 'bytes': bounded_bytes}
        return None
    job[HOLD] = True
    return NEAR


def exceeds_growth(candidate, image, previous=b''):
    budget = candidate.get(BUDGET)
    return (isinstance(budget, dict) and type(budget.get('bytes')) is int
            and ((not previous and budget.get('members') == 0)
                 or len(image.encode('utf-8')) - len(previous) > budget.get('bytes', 0)))
