"""Admission of net card growth against the selected wiki's publication usage."""
from __future__ import annotations

import os
from pathlib import Path
import sys

from memvane.store import api as store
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
        skips = decision['recallSettings']['skipPaths']
        intake.schema3_wiki_cards(wiki, limits=(sys.maxsize, None), usage=usage,
                                 select_paths=lambda paths: store.admitted_paths(None, paths, patterns=skips))
        members = (9 * store_types.MAX_MEMBERS + 9) // 10 - usage['members']
        bytes_left = (9 * store_types.MAX_WIKI_BYTES + 9) // 10 - usage['bytes']
    except (OSError, KeyError, TypeError, ValueError):
        return UNAVAILABLE
    job.pop(HOLD, None)
    if members > 0 and bytes_left > 0:
        return None
    if _republishes_source(Path(wiki), usage['paths'], source):
        job[BUDGET] = {'members': max(0, members), 'bytes': max(0, bytes_left)}
        return None
    job[HOLD] = True
    return NEAR


def exceeds_growth(candidate, image, previous=b''):
    budget = candidate.get(BUDGET)
    return (isinstance(budget, dict) and type(budget.get('bytes')) is int
            and ((not previous and budget.get('members') == 0)
                 or len(image.encode('utf-8')) - len(previous) > budget.get('bytes', 0)))
