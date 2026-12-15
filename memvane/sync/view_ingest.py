"""View card trust and member ingestion for the selected sync worker."""

from __future__ import annotations

from pathlib import Path

from dataclasses import dataclass
import time


@dataclass(frozen=True)
class CardChanges:
    paths: list[str]
    current: dict[str, tuple[str, bytes]]
    changed: set[str]
    reclassified: dict[str, tuple[bool, set[tuple[str, str, int]] | None]]
    removed: set[str]
    excluded: set[str]
    current_sources: dict[str, tuple[str, int]] | None


def classify_cards(paths, found, current, baseline, decision, current_sources, *, same_observation):
    """Compare admitted cards with this view's head and completed source scan."""
    old = baseline['old']
    changed = {p for p in paths if p not in old or old[p]['blob_sha'] != current[p][0]}
    reclassified = _reclassified(paths, changed, old, baseline['carry'], current, decision,
                                 None if same_observation else current_sources)
    changed.update(reclassified)
    # A newly skipped card leaves the view without being removed from disk.
    found_paths = set(found)
    return CardChanges(paths, current, changed, reclassified, old.keys() - found_paths,
                       old.keys() & (found_paths - set(paths)), current_sources)


def _source_verdict(path, raw, decision, current_sources):
    """Return observed match and expected revisions; None means unknown."""
    if current_sources is None:
        return None
    from memvane.wiki.card import api as card
    from memvane.wiki.card.types import FRONTMATTER_RE
    try:
        body = raw.decode('utf8').replace('\r\n', '\n').replace('\r', '\n')
        if card.verified_wiki_locations({'path': path, 'body': body}, decision, frozenset(),
                                        decision.get('skipPolicy', decision['recallSettings']['skipPaths']),
                                        current_source=False) is None:
            return None
        match = FRONTMATTER_RE.match(body)
        if match is None:
            return None
        revisions = card.frontmatter_source_revisions(match.group(1))
        groups = {}
        for revision in revisions:
            groups.setdefault(revision['path'], set()).add((revision['sha256'], revision['size']))
        if any(tuple(current_sources[p]) not in versions for p, versions in groups.items()
               if p in current_sources):
            return False, None
        if groups and all(p in current_sources for p in groups):
            return True, {(p, *current_sources[p]) for p in groups}
        return None
    except (UnicodeError, ValueError, KeyError, TypeError):
        return None


def _reclassified(paths, changed, old, carry, current, decision, sources):
    from memvane.wiki.card.api import card_sources_allowed
    result = {}
    for path in paths:
        # Existing heads and partially prepared generations may carry trust from an older binary.
        if (path in old and old[path]['trust_digest']) or (path in carry and carry[path]['trust_digest']):
            if not card_sources_allowed(current[path][1].decode('utf8', errors='replace'), ()):
                result[path] = False, None
                continue
        if sources is not None and path not in changed:
            verdict = _source_verdict(path, current[path][1], decision, sources)
            if verdict is not None and verdict[0] != bool(old[path]['trust_digest']):
                result[path] = verdict
    return result


def ingest_members(store, worktree_id, decision, scan, baseline, cards, *, limit, deadline):
    """Build this pass's members after the caller establishes its write fence."""
    from memvane.store.api import markdown_title

    old, carry = baseline['old'], baseline['carry']
    carried_sources = baseline['carry_sources']
    members, pending, ingested, held = {}, 0, 0, 0
    keys = ('path', 'blob_sha', 'display_title', 'trust_digest')
    for path in cards.paths:
        sha, raw = cards.current[path]
        if path not in cards.changed:
            members[path] = {k: old[path][k] for k in keys}
            continue
        if path in carry and carry[path]['blob_sha'] == sha:
            verdict = cards.reclassified.get(path)
            if (verdict is None or (path in carried_sources and carried_sources[path] == verdict[1]
                                    and bool(carry[path]['trust_digest']) == verdict[0])):
                members[path] = {k: carry[path][k] for k in keys}
                continue
        if pending or ingested >= limit or time.monotonic() >= deadline:
            # A pending member still in the head holds publication. Prepare
            # verifies current bytes, so no new generation may name its old blob.
            pending += 1
            held += path in old
            continue
        admitted = store.ingest_attested_card(worktree_id, path, decision=decision,
                                              provenance_scan=scan, current_sources=cards.current_sources)
        ingested += 1
        body = (raw.decode('utf8') if admitted['blob_sha'] == sha
                else store.document(admitted['blob_sha'])['body'])
        members[path] = dict(path=path, blob_sha=admitted['blob_sha'],
                             display_title=markdown_title(body, admitted['blob_sha']),
                             trust_digest=admitted['trust_digest'])
    return members, pending, ingested, held


def prove_raw_policy_for_publication(store, handle, head, baseline, scanned):
    """Check the scan policy capture independently of the published head."""
    from memvane.store.api import head_same
    from memvane.store.types import BlobStoreError

    if 'snapshot' not in scanned and head['gen_id'] is not None:
        proved = head_same(store, head, baseline, {}, handle, policy_only=True,
                           expected_skip_policy=scanned.get('skipPolicy'))
        if not proved:
            raise BlobStoreError('raw_scan_policy_unproved')


def with_discovery_result(result, outcome):
    if outcome['state'] == 'retry':
        return {'state': 'deferred', 'reason': 'wiki_discovery_' + outcome['reason'],
                'generation': result.get('generation')}
    if ('mode' in outcome or outcome['state'] == 'blocked' or outcome.get('overflow', 0) > 0
            or outcome.get('cursorStarted') is True or 'initialBackfill' in outcome):
        result = {**result, 'wikiDiscovery': outcome}
    return result


def finish_raw_cursor_result(result, raw_scan):
    if 'skipPathsUncertain' in raw_scan:
        result['skipPathsUncertain'] = raw_scan['skipPathsUncertain']


def prepare_raw_cursor(decision, head, scanned, raw_scan):
    if raw_scan is None:
        return
    raw_scan.update(scanned, previousGeneration=head['gen_id'])
    from memvane.settings.api import SkipPaths
    issues = SkipPaths.issues(decision.get('recallSettings', {}).get('skipPaths'))
    if issues:
        raw_scan['skipPathsUncertain'] = len(issues)


def read_regular_card_bytes(root: Path, target: str) -> bytes | None:
    import os
    import stat
    parts = target.split('/')
    if not target.endswith('.md') or len(parts) < 3 or parts[:2] != ['.memvane', 'wiki'] or any(p in ('', '.', '..') for p in parts):
        return None
    try:
        fd = os.open(root.joinpath(*parts), os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 5_000_000:
            return None
        with os.fdopen(os.dup(fd), 'rb') as handle:
            data = handle.read(5_000_001)
    finally:
        os.close(fd)
    return None if len(data) > 5_000_000 else data


def pass_fields(result, main, view_id, max_linked):
    """``sync.profile`` fields of a settled pass: its main view, final state and linked views."""
    if not isinstance(result, dict):
        return {}
    fields = {'main': main, 'passState': result.get('state')}
    if 'skipPathsUncertain' in result:
        fields['skipPathsUncertain'] = result['skipPathsUncertain']
    discovery = result.get('wikiDiscovery', {})
    if discovery.get('state') == 'blocked' or 'mode' in discovery:
        fields['wikiDiscovery'] = discovery
    if isinstance(result.get('linkedWaiting'), dict):
        fields['linked'] = result['linkedWaiting']
    views = [item for item in result.get('worktrees') or () if isinstance(item, dict)]
    if views:
        fields['linkedViews'] = [{'view': view_id(item.get('root')), 'state': item.get('state'),
                                  **({'reason': item['reason']} if isinstance(item.get('reason'), str) else {}),
                                  **({'vector': (item.get('vector') or {}).get('state')}
                                     if isinstance(item.get('vector'), dict) else {})}
                                 for item in views[:max_linked]]
    return fields

def manifest_sources(store, handle, scan, observed, baseline):
    if observed is None:
        return [dict(row, presence='present') for row in baseline['sources']]
    from memvane.store.api import put_source_fingerprints
    return put_source_fingerprints(store, handle, scan, observed)
