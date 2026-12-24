"""Deterministic wiki lint: dangling `related`, overlapping identities, unreadable cards.

It runs in the lifecycle child after ``wiki_lifecycle.run``. It calls no model
and never writes a card. The last result and the per-card facts of an unfinished
pass live in ``<scan-state>/<project key>-wiki-lint.json``.
"""
from __future__ import annotations

from collections import Counter
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from memvane.diagnostics import api as diagnostics
from memvane.settings import api as qmd_config
from memvane.wiki.card import api as wc
from memvane.wiki.card.types import (RelatedResolver, card_identity, identity_keys, identity_values_from_meta,
                                     related_values, stored_text)
from memvane.wiki.lifecycle import census_progress, types as lifecycle_types
from memvane.wiki.lifecycle import wiki_lifecycle as lifecycle
from memvane.wiki.workspace import api as workspace
from memvane.wiki.workspace.types import LIFECYCLE_SECONDS

# The rule version of the stored facts and counts.
VERSION = 1
COUNTS = ('missingRelated', 'ambiguousRelated', 'duplicatePairs', 'unreadable')


def _project(cwd):
    """``(root, config path, wiki root)`` where the lint is on, else None."""
    found = qmd_config.find_project_config(cwd)
    root = Path(found['projectRoot']).resolve()
    config = found['config']
    compile_cfg = config.get('compile') if isinstance(config.get('compile'), dict) else {}
    scan_cfg = compile_cfg.get('sourceScan') if isinstance(compile_cfg.get('sourceScan'), dict) else {}
    if config.get('indexing') is not True or not scan_cfg.get('enabled', True):
        return None
    wiki_root = wc.wiki_root_of(root, config)
    if wiki_root is None or wiki_root.is_symlink() or not wiki_root.is_dir():
        return None
    return root, found.get('configPath'), wiki_root


def record_path(root, config_path):
    return workspace.state_dir() / f"{workspace.project_key(str(root), config_path)}-wiki-lint.json"


def _valid(record):
    result = record.get('result')
    if result is not None and not (isinstance(result, dict)
                                   and all(type(result.get(key)) is int for key in COUNTS)):
        return False
    return (record.get('version') == VERSION and isinstance(record.get('partial', {}), dict)
            and isinstance(record.get('errors', []), list))


def _load(path):
    record = workspace.read_state(path)
    return record if _valid(record) else {}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _head(path):
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as handle:
        return handle.read(lifecycle_types.LINT_CARD_BYTES)


def _facts(data):
    """``[readable, live, canonicalKey, identityKeys, related]`` of a card's first bytes."""
    meta, ok = wc.parse_frontmatter(wc.normalize_newlines(data.decode('utf-8', 'replace')))
    if not ok:
        return [False, False, '', [], []]
    live, key = card_identity(meta)
    values = identity_values_from_meta({'canonicalKey': meta.get('canonicalKey'), 'aliases': meta.get('aliases')})
    keys = sorted({stored_text(item) for value in values for item in identity_keys(value)})
    return [True, live, key, keys, related_values(meta.get('related'))]


def _read(page, stamp):
    """The facts of one card: None when it is gone, readable None when the read failed."""
    try:
        data = _head(page)
    except FileNotFoundError:
        return None
    except OSError:
        return [stamp, None, False, '', [], []]
    return [stamp, *_facts(data)]


def _still_unreadable(wiki_root, rel):
    fact = _read(wiki_root / rel, None)
    return fact is not None and fact[1] is None


def scan(wiki_root, pages, cache, deadline):
    """``(facts by rel, rels whose read failed, whether cards are left)``.

    A pass reads at least one card it has no facts for, so it advances even
    past its deadline; a failed read does not count as that card.
    """
    facts, errors, reads, pending = {}, set(), 0, False
    for page in pages:
        rel = stored_text(page.relative_to(wiki_root).as_posix())
        stamp = census_progress._stamp(page)
        if stamp is None:
            continue
        fact = cache.get(rel)
        if fact is None or fact[0] != stamp:
            if reads and time.monotonic() >= deadline:
                pending = True
                continue
            fact = _read(page, stamp)
            if fact is None:
                continue
            if fact[1] is None:
                errors.add(rel)
            else:
                reads += 1
        facts[rel] = fact
    return facts, errors, pending


def _pairs(identities):
    """How many unordered card pairs share at least one identity key."""
    counts = Counter(key for keys in identities for key in keys)
    holders = {}
    # A mask costs one bit per card, so only a key two cards share gets one.
    for index, keys in enumerate(identities):
        for key in keys:
            if counts[key] > 1:
                holders[key] = holders.get(key, 0) | (1 << index)
    total = 0
    for index, keys in enumerate(identities):
        mask = 0
        for key in keys:
            mask |= holders.get(key, 0)
        total += bin(mask >> (index + 1)).count('1')
    return total


def analyze(facts, collections):
    live = {rel: fact for rel, fact in facts.items() if fact[2]}
    resolver = RelatedResolver(facts, ((rel, fact[3]) for rel, fact in live.items()), collections)
    found = [len(resolver.candidates(name)) for fact in live.values() for name in fact[5]]
    return {'missingRelated': found.count(0), 'ambiguousRelated': sum(count > 1 for count in found),
            'duplicatePairs': _pairs([fact[4] for fact in live.values()]),
            'unreadable': sum(not fact[1] for fact in facts.values()), 'cardCount': len(facts)}


def _emit(decision, outcome, **fields):
    # A debugging line: a lost one is not retried.
    diagnostics.emit('wiki.lint', decision=decision, outcome=outcome, **fields)


def _stop(path, record, reason, decision, partial=None):
    """Keep the last finished result and record why this pass did not finish."""
    state = {key: value for key, value in record.items() if key != 'partial'}
    state.update(version=VERSION, reason=reason)
    if partial:
        state['partial'] = partial
    _emit(decision, 'interrupted', reason=reason)
    workspace.write_state_atomic(path, state)


def _listing(wiki_root):
    failures = []
    pages = lifecycle.card_paths(wiki_root, onerror=failures.append)
    return pages, [error for error in failures if not isinstance(error, FileNotFoundError)]


def _unchanged(record, stamp, wiki_root):
    return (record.get('input') == stamp and record.get('result') is not None
            and 'partial' not in record and 'reason' not in record
            and all(_still_unreadable(wiki_root, rel) for rel in record.get('errors', ())))


def _lint(path, record, wiki_root, decision, started):
    collections = sorted(item['name'] for item in decision.get('collections') or () if item.get('role') == 'wiki')
    pages, failures = _listing(wiki_root)
    if failures:
        _stop(path, record, 'wiki_listing_failed', decision, record.get('partial'))
        return
    # Taken before any card is read: a change during the pass makes the next one recount.
    stamp = [collections, census_progress.wiki_token(wiki_root, pages)]
    if _unchanged(record, stamp, wiki_root):
        workspace.write_state_atomic(path, {**record, 'checkedAt': _now()})
        return
    begun = time.monotonic()
    deadline = min(begun + lifecycle_types.LINT_SECONDS,
                   started + LIFECYCLE_SECONDS - lifecycle_types.LINT_RESERVE_SECONDS)
    if deadline <= begun:
        _stop(path, record, 'lint_no_time', decision, record.get('partial'))
        return
    facts, errors, pending = scan(wiki_root, pages, record.get('partial', {}), deadline)
    if pending:
        partial = {rel: fact for rel, fact in facts.items() if rel not in errors}
        _stop(path, record, 'lint_deadline', decision, partial)
        return
    result = analyze(facts, collections)
    _emit(decision, 'completed', ms=(time.monotonic() - begun) * 1000, **result)
    workspace.write_state_atomic(path, {'version': VERSION, 'input': stamp, 'result': result,
                                        'errors': sorted(errors), 'checkedAt': _now()})


def after_run(cwd, result, started):
    """Lint after a selected-route lifecycle run, or after one that raised (``result`` None)."""
    if result is None or result.get('route') == 'selected':
        run(cwd, started)


def run(cwd, started):
    """Lint the selected project's wiki; ``started`` is the child's ``time.monotonic()`` start."""
    project = _project(cwd)
    if project is None:
        return
    root, config_path, wiki_root = project
    try:
        selected = workspace.selected(root)
    except ValueError:
        return
    if selected is None:
        return
    path = record_path(root, config_path)
    record = _load(path)
    try:
        _lint(path, record, wiki_root, selected[0], started)
    except Exception as exc:  # noqa: BLE001 - the dedup scan still runs
        lifecycle.log(f"EXCEPTION: lint: {exc!r}")
        # The partial facts are dropped, so a bad one cannot fail every later pass.
        _stop(path, record, 'lint_failed', selected[0])


def summary(root):
    """The Overview fields of the last lint of ``root``; None where the lint is off."""
    project = _project(root)
    if project is None:
        return None
    record = _load(record_path(project[0], project[1]))
    result = record.get('result') or {}
    return {**{key: result.get(key) for key in COUNTS},
            'checkedAt': record.get('checkedAt'), 'interrupted': 'reason' in record}
