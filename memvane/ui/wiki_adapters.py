"""Read-only Wiki browser DTOs: card list, card detail and side-by-side source.

Every request proves its target again through ``read_adapters.resolve_target``.
Cards and sources are read from the proved checkout itself (main or linked
worktree); the compile ledger is install-wide and is read from the main
checkout only (``ledgerFrom``). Nothing here writes, locks or starts a process.

Path boundary: the proved target root is opened first (system symlinks above
it, such as macOS ``/tmp`` or ``/var``, are allowed), then each relative
component below it is opened ``O_NOFOLLOW | O_NONBLOCK`` from its parent
directory descriptor, so a symlink inside the checkout never leads out of it.
"""
from __future__ import annotations

from datetime import datetime, timezone
import errno
import hashlib
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat

from memvane.ui.read_adapters import TargetError, resolve_target
from memvane.ui.types import CARD_SCAN_LIMIT, parse_target_id

WIKI_PARTS = ('.memvane', 'wiki')
CARD_STATUSES = ('verified', 'generated', 'discarded')
LIST_FILTERS = ('all', 'verified', 'generated', 'pending', 'stale', 'hidden', 'over_budget', 'discarded')
TOKEN_BUDGET = 700
MAX_LIST = 1000
MAX_QUERY_CHARS = 256
MAX_REL_CHARS = 1024
CARD_LIMIT = 256 * 1024
SOURCE_LIMIT = 256 * 1024
MAX_HIGHLIGHTS = 64
OPEN_JOB_STATES = ('queued', 'claimed', 'deferred')
LEDGER_OPEN = {
    'compileJobs': OPEN_JOB_STATES,
    'verifyJobs': OPEN_JOB_STATES,
    'publishTxns': ('publishing',),
    'refreshEvents': ('pending',),
    'dedupPairs': ('queued', 'claimed'),
}
AUTO_START = re.compile(r'<!-- qmd:auto:start[^\n]*?-->[ \t]*\n?')
AUTO_END = re.compile(r'\n?<!-- qmd:auto:end -->[ \t]*\n?')
# Tokenizer-free estimate per character class (the learning budget's guidance rule).
_CLASS = re.compile(r'[0-9]|[A-Za-z]+|\n|[ \t]+|[\x00-\x7f]|.', re.S)
_LINE_BREAKS = ('\x85', '\u2028', '\u2029')
_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_O_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)
_O_DIRECTORY = getattr(os, 'O_DIRECTORY', 0)


# ----------------------------------------------------------------- paths


def _rel_parts(rel, *, suffix=None):
    """Components of a checkout-relative POSIX path, or ``TargetError('rel_invalid', 400)``."""
    if not isinstance(rel, str) or not rel or len(rel) > MAX_REL_CHARS:
        raise TargetError('rel_invalid', 400)
    if '\x00' in rel or '\\' in rel or rel.startswith('/') or any(ch in rel for ch in _LINE_BREAKS):
        raise TargetError('rel_invalid', 400)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in rel):
        raise TargetError('rel_invalid', 400)
    parts = rel.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise TargetError('rel_invalid', 400)
    if suffix is not None and not parts[-1].endswith(suffix):
        raise TargetError('rel_invalid', 400)
    return parts


def _open_dir(root):
    """The target root directory (ancestor symlinks resolved by the kernel)."""
    return os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_NONBLOCK)


def _open_below(root, parts, *, directory=False):
    """A descriptor of ``root/<parts>`` opened one no-follow component at a time."""
    fd = _open_dir(root)
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK
            if not last or directory:
                flags |= _O_DIRECTORY
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_fd(fd, limit):
    """``(bytes up to limit, truncated, stat)`` of a regular file descriptor."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise TargetError('not_a_regular_file', 400)
    chunks, left = [], limit + 1
    while left > 0:
        chunk = os.read(fd, min(left, 1 << 16))
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    data = b''.join(chunks)
    return data[:limit], len(data) > limit, info


def _read_below(root, parts, limit, *, missing='file_not_found', source_policy=None):
    try:
        fd = _open_below(root, parts)
    except FileNotFoundError:
        raise TargetError(missing, 404) from None
    except NotADirectoryError:
        raise TargetError('path_escape_refused', 403) from None
    except OSError as exc:
        # ELOOP (EMLINK on some BSDs) is a symlink met with O_NOFOLLOW.
        escaped = exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR)
        raise TargetError('path_escape_refused' if escaped else 'file_unreadable', 403) from None
    try:
        # Preserve the no-follow diagnostic and check source policy before any body read.
        if source_policy is not None and _is_skipped_rel('/'.join(parts), source_policy):
            raise TargetError('source_skipped', 403)
        return _read_fd(fd, limit)
    finally:
        os.close(fd)


def _wiki_root_safe(root):
    """True when ``.memvane`` and ``.memvane/wiki`` are real directories (no symlink)."""
    try:
        fd = _open_below(root, WIKI_PARTS, directory=True)
    except OSError:
        return False
    os.close(fd)
    return True


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec='seconds')


# ----------------------------------------------------------------- settings


def _skip_paths(root):
    from memvane.settings import api as settings
    try:
        found = settings.SkipPaths.for_generation(settings.load_project_config(str(root)))
    except Exception:  # noqa: BLE001 - unreadable settings add no skip path
        return []
    return [item for item in found or () if isinstance(item, str)]


def _merged_skip(target, main_root):
    from memvane.settings import api as settings

    root = target['targetRoot']
    inherited = _skip_paths(main_root) if main_root and main_root != root else ()
    return settings.SkipPaths.policy(root, _skip_paths(root), inherited=inherited, physical=True)


def _main_root(target):
    """The proved main checkout root of ``target``'s install, or None."""
    if target['kind'] == 'main':
        return target['targetRoot']
    try:
        return resolve_target(target['installId'], home=target['_home'])['targetRoot']
    except TargetError:
        return None


def _target(target_id, home):
    target = dict(resolve_target(target_id, home=home))
    target['_home'] = home
    return target


# ----------------------------------------------------------------- card text


def estimate_tokens(text):
    """Tokenizer-free estimate: digit 1, letter run ceil(n/4), newline 1, blank 0.5, Hangul 1."""
    total = 0.0
    for match in _CLASS.finditer(text):
        group = match.group(0)
        char = group[0]
        if '0' <= char <= '9':
            total += 1
        elif char.isascii() and char.isalpha():
            total += math.ceil(len(group) / 4)
        elif char == '\n':
            total += 1
        elif char in ' \t':
            total += 0.5 * len(group)
        elif char.isascii() or '\uac00' <= char <= '\ud7a3':
            total += 1
        elif ord(char) > 0xFFFF:
            total += 4
        else:
            total += 2
    return math.ceil(total)


def _parse_card(data):
    """``{block, body, scalars, meta}`` of card bytes (frontmatter-less cards have an empty block)."""
    from memvane.wiki.card import api as card
    text = card.normalize_newlines(data.decode('utf-8', 'replace'))
    block = card.frontmatter_block(text)
    if block is None:
        return {'text': text, 'block': '', 'body': text, 'scalars': {}, 'meta': {}}
    body = text[len('---\n') + len(block) + len('\n---\n'):]
    meta, ok = card.parse_frontmatter(text)
    return {'text': text, 'block': block, 'body': body,
            'scalars': card.parse_frontmatter_scalars(block), 'meta': meta if ok else {}}


def _revisions(block):
    from memvane.wiki.card import api as card
    try:
        found = card.frontmatter_source_revisions(block) if block else []
    except Exception:  # noqa: BLE001 - an unreadable provenance list reads as none
        return []
    return [item for item in found or () if isinstance(item, dict) and isinstance(item.get('path'), str)]


def _spans(block):
    from memvane.wiki.card import api as card
    try:
        state, spans = card.read_card_spans(block) if block else ('absent', [])
    except Exception:  # noqa: BLE001 - an invalid span list shows no highlight
        return []
    if state != 'present':
        return []
    return [{'path': span['path'], 'startLine': int(span['startLine']), 'endLine': int(span['endLine'])}
            for span in spans]


def _string_list(value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


_INVALID_PROVENANCE = ('invalid_card', 'missing_source_revisions', 'invalid_source_revision')


def _stale_reason(revisions, root, config):
    """``source_deleted``, ``source_changed`` or None, one ``wiki.card.check_card`` per source.

    Same verdict as one ``check_card`` over the whole card: the card is stale
    when its first non-fresh source is stale, and ``unknown`` freshness or an
    invalid provenance entry is not shown as stale. One pass also finds a
    deleted source after the first changed one; each source is hashed at most
    once and a deleted source is not hashed.
    """
    from memvane.wiki.card import api as card
    if not revisions:
        return None
    changed = False
    try:
        # ``check_card`` refuses the whole card before reading any source when one entry is invalid.
        if any(card.normalize_source_revision(revision) is None for revision in revisions):
            return None
        allow = card.allow_roots_of(config)
        for revision in revisions:
            state = card.check_card({'sourceRevisions': [revision]}, root, allow)
            verdict = state.get('state') if isinstance(state, dict) else None
            reason = state.get('reason') if isinstance(state, dict) else None
            if reason in _INVALID_PROVENANCE:
                return None
            if verdict == 'stale':
                if reason == 'missing':
                    return 'source_deleted'
                changed = True
            elif verdict != 'fresh' and not changed:
                return None
    except Exception:  # noqa: BLE001 - an unknown freshness is not shown as stale
        return None
    return 'source_changed' if changed else None


def _is_denied_rel(rel, parts=None):
    from memvane.settings import api as settings
    head = parts[0] if parts else (rel.split('/', 1)[0] if isinstance(rel, str) else '')
    return (head.lower() in WIKI_PARTS[:1]
            or settings.is_denied_source_path(rel)
            or settings.is_denied_source_path(rel.lower()))


def _is_skipped_rel(rel, skip):
    from memvane.settings import api as settings
    return settings.excluded_source(rel, skip, wiki_source=True)


def _is_hidden(paths, skip):
    for path in paths:
        if _is_denied_rel(path) or _is_skipped_rel(path, skip):
            return True
    return False


def split_blocks(body):
    """``[{kind: 'auto'|'manual', markdown}]`` split at the ``qmd:auto`` markers (markers dropped)."""
    blocks, position = [], 0
    while True:
        start = AUTO_START.search(body, position)
        if start is None:
            break
        end = AUTO_END.search(body, start.end())
        if end is None:
            break
        before = body[position:start.start()]
        if before.strip():
            blocks.append({'kind': 'manual', 'markdown': before.strip('\n')})
        inside = body[start.end():end.start()]
        if inside.strip():
            blocks.append({'kind': 'auto', 'markdown': inside.strip('\n')})
        position = end.end()
    rest = body[position:]
    if rest.strip():
        blocks.append({'kind': 'manual', 'markdown': rest.strip('\n')})
    return blocks


# ----------------------------------------------------------------- scanning


def _scan_cards(root, *, limit=CARD_SCAN_LIMIT):
    """``([(rel, path)], truncated)`` of the checkout's wiki cards, symlinks never followed."""
    from memvane.settings import api as settings
    if not _wiki_root_safe(root):
        return [], False
    base = os.path.join(root, *WIKI_PARTS)
    found, stack = [], [('', base)]
    while stack:
        prefix, directory = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            continue
        for entry in entries:
            rel = prefix + entry.name
            if entry.name.startswith('.'):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append((rel + '/', entry.path))
                continue
            if not entry.name.endswith('.md') or not entry.is_file(follow_symlinks=False):
                continue
            if settings.is_wiki_meta_page(rel):
                continue
            if len(found) >= limit:
                return sorted(found), True
            found.append((rel, entry.path))
    return sorted(found), False


def _open_publishes(main_root):
    from memvane.wiki.pipeline import api as pipeline
    try:
        with pipeline.open_pipeline(main_root, readonly=True) as store:
            rows = store.open_publish_txns(state='publishing')
    except Exception:  # noqa: BLE001 - an absent or unreadable ledger has no open publish
        return set()
    return {PurePosixPath(str(row.get('target_path'))).as_posix() for row in rows
            if isinstance(row, dict) and row.get('target_path')}


def _v1_state(main_root):
    """``(v1PendingMigration, v1VerifyQueueCount)`` of an unmigrated 1.x project; ``(False, 0)`` otherwise."""
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.verify import api as verify
    try:
        pending = bool(pipeline.needs_v1_migration(main_root))
        queued = int(verify.v1_pending_verify_count(main_root)) if pending else 0
    except Exception:  # noqa: BLE001 - an absent or unreadable root reads as no pending migration
        return False, 0
    return pending, queued


def _int_count(mapping, key):
    value = mapping.get(key, 0) if isinstance(mapping, dict) else 0
    return value if isinstance(value, int) else 0


def _retirement_counts(main_root, *, state_root=None):
    """Read-only confirmed retirement vs unconfirmed archive-copy counts."""
    from memvane.wiki.lifecycle import api as lifecycle
    empty = {'retiredCount': 0, 'retiredArchiveCount': 0, 'retiredUnconfirmedCount': 0}
    if not main_root:
        return empty
    try:
        found = lifecycle.retirement_counts(main_root, state_root=state_root)
    except Exception:  # noqa: BLE001 - unreadable archive or ledger reads as zero
        return empty
    return {key: _int_count(found, key) for key in empty}


def _retired_cards_count(main_root, *, state_root=None):
    """Confirmed completed retirements (durable confirmed receipts); archive-only/unconfirmed excluded."""
    return _retirement_counts(main_root, state_root=state_root)['retiredCount']


def _empty_pipeline_status(retired=0, *, archived=0, unconfirmed=0):
    return {
        'compileQueued': 0, 'compileClaimed': 0, 'compileDeferred': 0, 'compileCapacityHeld': 0,
        'verifyQueued': 0, 'verifyClaimed': 0, 'verifyDeferred': 0, 'verifyDone': 0, 'verifyDropped': 0,
        'inboxPending': 0, 'retiredCount': retired,
        'retiredArchiveCount': archived, 'retiredUnconfirmedCount': unconfirmed,
    }


def _empty_dedup_status():
    return {
        'queued': 0, 'claimed': 0, 'done': 0, 'merged': 0,
        'keptSeparate': 0, 'cooling': False, 'coolingEngines': [],
    }


def _cooling_dedup(main_root):
    from memvane.wiki.pipeline import api as pipeline
    try:
        global_cool = bool(pipeline.cooling_keys(main_root, 'dedup_judge'))
        engines = sorted(pipeline.cooling_keys(main_root, 'dedup_judge_engine'))
    except Exception:  # noqa: BLE001 - unreadable cooldown reads as inactive
        return False, []
    return global_cool, engines


def _populate_pipeline_and_dedup(main_root, summary, tables, pipe, dedup):
    comp = (tables.get('compileJobs') or {}).get('byState') or {}
    ver = (tables.get('verifyJobs') or {}).get('byState') or {}
    dup = (tables.get('dedupPairs') or {}).get('byState') or {}
    sup = (tables.get('suppressions') or {}).get('byKind') or {}
    audit = (tables.get('auditEvents') or {}).get('byKind') or {}
    pipe.update({
        'compileQueued': _int_count(comp, 'queued'),
        'compileClaimed': _int_count(comp, 'claimed'),
        'compileDeferred': _int_count(comp, 'deferred'),
        'verifyQueued': _int_count(ver, 'queued'),
        'verifyClaimed': _int_count(ver, 'claimed'),
        'verifyDeferred': _int_count(ver, 'deferred'),
        'verifyDone': _int_count(ver, 'done'),
        'verifyDropped': _int_count(ver, 'dropped'),
    })
    cooling, cooling_engines = _cooling_dedup(main_root) if summary.get('ledger') == 'ok' else (False, [])
    dedup.update({
        'queued': _int_count(dup, 'queued'),
        'claimed': _int_count(dup, 'claimed'),
        'done': _int_count(dup, 'done'),
        'merged': _int_count(audit, 'dedup_deleted'),
        'keptSeparate': _int_count(sup, 'dedup'),
        'cooling': cooling,
        'coolingEngines': cooling_engines,
    })


def _ledger_and_statuses(main_root, *, state_root=None):
    """``(ledgerCounts, pipelineStatus, dedupStatus)`` from one read-only summary pass."""
    from memvane.wiki.pipeline import api as pipeline
    counts = {key: 0 for key in LEDGER_OPEN}
    counts['v1PendingMigration'], counts['v1VerifyQueueCount'] = (
        _v1_state(main_root) if main_root else (False, 0))
    ret = _retirement_counts(main_root, state_root=state_root)
    pipe = _empty_pipeline_status(
        ret['retiredCount'], archived=ret['retiredArchiveCount'], unconfirmed=ret['retiredUnconfirmedCount'])
    dedup = _empty_dedup_status()
    if not main_root:
        return counts, pipe, dedup
    try:
        summary = pipeline.pipeline_summary(main_root)
    except Exception:  # noqa: BLE001 - shown as zero, never raised
        return counts, pipe, dedup
    if not isinstance(summary, dict):
        return counts, pipe, dedup
    pipe['inboxPending'] = _int_count(summary.get('inbox'), 'pending')
    pipe['compileCapacityHeld'] = _int_count(summary, 'capacityHeld')
    if isinstance(summary.get('recheckPlan'), dict):
        pipe['recheckPlan'] = summary['recheckPlan']
    tables = summary.get('tables')
    if not isinstance(tables, dict):
        return counts, pipe, dedup
    for key, states in LEDGER_OPEN.items():
        by_state = (tables.get(key) or {}).get('byState') or {}
        counts[key] = sum(_int_count(by_state, state) for state in states)
    _populate_pipeline_and_dedup(main_root, summary, tables, pipe, dedup)
    return counts, pipe, dedup


def ledger_summary(main_root):
    """Open-work counts of the main checkout's wiki ledger; zeros when absent or unreadable."""
    return _ledger_and_statuses(main_root)[0]


def verify_outcomes(main_root):
    """Latest verify outcome per project-relative card path of the main checkout's ledger; ``{}`` on any failure."""
    from memvane.wiki.verify import api as verify
    if not main_root:
        return {}
    try:
        found = verify.latest_verify_outcomes(main_root)
    except Exception:  # noqa: BLE001 - a missing or unreadable ledger shows no outcome
        return {}
    return found if isinstance(found, dict) else {}


def verify_outcome_index(main_root, target_paths=None):
    """Revision-bound verify index of ``main_root`` (only ``target_paths``' rows when given); empty on any failure."""
    from memvane.wiki.verify import api as verify
    empty = {'jobs': {}, 'verdicts': {}, 'logs': {}}
    if not main_root:
        return empty
    try:
        found = (verify.verify_outcome_index(main_root) if target_paths is None
                 else verify.verify_outcome_index(main_root, target_paths=target_paths))
    except Exception:  # noqa: BLE001 - a missing or unreadable ledger shows no outcome
        return {**empty, 'readFailed': True}
    return found if isinstance(found, dict) else empty


from memvane.ui.wiki_generated_summary import (
    OutcomeIndex,
    _is_legacy_unverified,
    _quick_is_generated,
    _source_hash_of,
    match_card_outcome,
    verify_outcome_of,
)


def project_config(root):
    from memvane.settings import api as settings
    try:
        return settings.load_project_config(str(root))
    except Exception:  # noqa: BLE001 - freshness then reads with no extra allow roots
        return {}


def _keep(meta, status, needle):
    if status == 'discarded':
        if meta['status'] != 'discarded':
            return False
    elif meta['status'] == 'discarded':
        return False
    if status == 'verified' and meta['status'] != 'verified':
        return False
    if status == 'generated' and meta['status'] != 'generated':
        return False
    if status == 'pending' and not meta['_pending']:
        return False
    if status in ('stale', 'hidden') and not meta[status]:
        return False
    if status == 'over_budget' and not meta['overBudget']:
        return False
    return not needle or needle in meta['_text'] or needle in meta['rel'].lower()


def _list_args(status, q, limit):
    status = status or 'all'
    if status not in LIST_FILTERS:
        raise TargetError('status_invalid', 400)
    if not isinstance(q, str) or len(q) > MAX_QUERY_CHARS:
        raise TargetError('q_invalid', 400)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise TargetError('limit_invalid', 400) from None
    if not 0 < limit <= MAX_LIST:
        raise TargetError('limit_invalid', 400)
    return status, q.strip().lower(), limit


# ----------------------------------------------------------------- endpoints


def _publication_usage(root, main):
    from memvane.store.types import MAX_MEMBERS, MAX_WIKI_BYTES
    from memvane.wiki.intake import api as intake
    from memvane.wiki.workspace import api as workspace
    usage, project = {}, Path(root)
    if not _wiki_root_safe(root):
        return None
    try:
        intake.schema3_wiki_cards(project.joinpath(*WIKI_PARTS), bounded=True, usage=usage,
                                  selected=(lambda: workspace.selected(project)) if main else None)
    except (OSError, ValueError, RuntimeError):
        return None
    usage.pop('paths', None)
    return {**usage, 'maxMembers': MAX_MEMBERS, 'maxBytes': MAX_WIKI_BYTES}


def wiki_list(target_id, *, status='', q='', limit=200, home=None):
    """WikiListResponse DTO matching ``ui/src/api/types.ts``."""
    from memvane.ui import wiki_list_cards
    status, needle, limit = _list_args(status, q, limit)
    target = _target(target_id, home)
    root, main_root = target['targetRoot'], _main_root(target)
    ctx = {
        'config': project_config(root),
        'outcomes': OutcomeIndex(lambda paths: verify_outcome_index(main_root, paths)),
        'skip': _merged_skip(target, main_root),
        'publishing': _open_publishes(main_root) if target['kind'] == 'main' and main_root else set(),
    }
    entries, truncated = _scan_cards(root)
    cards, summary, truncated = wiki_list_cards.collect(entries, root, ctx, status, needle, limit, truncated)
    ledger, pipe_status, dedup_status = _ledger_and_statuses(main_root, state_root=target.get('stateRoot'))
    return {
        'targetId': target_id,
        'ledgerFrom': parse_target_id(target_id)[0],
        'cards': cards,
        'truncated': truncated,
        'ledger': ledger,
        'generatedSummary': summary,
        'pipelineStatus': pipe_status,
        'publicationUsage': _publication_usage(root, target['kind'] == 'main'),
        'dedupStatus': dedup_status,
        'retiredCount': pipe_status['retiredCount'],
        'retiredArchiveCount': pipe_status['retiredArchiveCount'],
        'retiredUnconfirmedCount': pipe_status['retiredUnconfirmedCount'],
    }


def _resolve_related(value, root, collections):
    """``[{name, rel}]`` of a card's ``related``; ``rel`` is None unless it names exactly one card."""
    from memvane.ui import wiki_list_cards
    from memvane.wiki.card.types import RelatedResolver, related_values
    names = related_values(value)
    if not names:
        return []
    entries, _ = _scan_cards(root)
    resolver = RelatedResolver((rel for rel, _ in entries), wiki_list_cards.live_keys(entries, root), collections)
    found = ((name, resolver.candidates(name)) for name in names)
    return [{'name': name, 'rel': rels[0] if len(rels) == 1 else None} for name, rels in found]


def read_card_below(target, rel):
    """``(card bytes, effective wiki-relative rel)`` of one card, with the collection-prefix fallback."""
    parts = _rel_parts(rel, suffix='.md')
    root = target['targetRoot']
    try:
        data, truncated, _ = _read_below(root, list(WIKI_PARTS) + parts, CARD_LIMIT, missing='card_not_found')
    except TargetError as exc:
        if exc.status == 404 and len(parts) >= 2 and parts[0] in (target.get('wikiCollections') or ()):
            parts = parts[1:]
            data, truncated, _ = _read_below(root, list(WIKI_PARTS) + parts, CARD_LIMIT, missing='card_not_found')
        else:
            raise
    if truncated:
        raise TargetError('card_too_large', 413)
    return data, '/'.join(parts)


def legacy_reverify_unqueued(outcome):
    """Whether the ledger still shows legacy history with no open review."""
    return _is_legacy_unverified(outcome) and outcome.get('jobState') not in OPEN_JOB_STATES


def legacy_reverify_eligible(root, parsed, revisions, outcome, *, config, proof=None):
    """Whether these card and source bytes allow an explicit legacy re-review."""
    if (not legacy_reverify_unqueued(outcome) or parsed['scalars'].get('status') != 'generated'
            or not revisions):
        return False
    paths = [item['path'] for item in revisions] + [span['path'] for span in _spans(parsed['block'])]
    from memvane.settings.api import SkipPaths

    if _is_hidden(paths, SkipPaths.policy(root, _skip_paths(root), physical=True)):
        return False
    if proof is None:
        from memvane.wiki.verify import api as verify
        proof = verify.manual_source_proof(root, config, revisions)
    digest, stale_reason = proof
    return digest is not None and stale_reason is None


def wiki_card(target_id, rel, *, home=None):
    """WikiCardDetail DTO: frontmatter fields and the auto/manual blocks of one card."""
    target = _target(target_id, home)
    root = target['targetRoot']
    data, effective_rel = read_card_below(target, rel)
    parsed = _parse_card(data)
    status = parsed['scalars'].get('status')
    if status not in CARD_STATUSES:
        raise TargetError('card_status_unsupported', 422)
    created_by = parsed['scalars'].get('createdBy')
    block_revisions = _revisions(parsed['block'])
    revisions = {item['path']: str(item.get('sha256') or '') for item in block_revisions}
    config = project_config(root)
    stale_reason = _stale_reason(block_revisions, root, config)
    card_sha = hashlib.sha256(data).hexdigest()
    outcome = match_card_outcome(
        verify_outcome_index(_main_root(target), [f'.memvane/wiki/{effective_rel}']), effective_rel, card_sha,
        block_revisions, source_hash=_source_hash_of(parsed['text']))
    return {
        'targetId': target_id,
        'rel': effective_rel,
        'frontmatter': {
            'status': status,
            'createdBy': created_by if isinstance(created_by, str) and created_by else None,
            'sourceRevisions': revisions,
            'sourceSpans': _spans(parsed['block']),
            'related': _resolve_related(parsed['meta'].get('related'), root, target.get('wikiCollections') or ()),
            'aliases': _string_list(parsed['meta'].get('aliases')),
        },
        'blocks': split_blocks(parsed['body']),
        'stale': stale_reason is not None,
        'staleReason': stale_reason,
        'verifyOutcome': outcome,
        'legacyReverifyEligible': (
            target['kind'] == 'main' and stale_reason is None
            and legacy_reverify_eligible(root, parsed, block_revisions, outcome, config=config)),
    }


def _highlights(value, line_count):
    """Validated ``[{startLine, endLine}]`` from a list of pairs/dicts or a ``a-b,c-d`` string."""
    if value is None or value == '':
        return []
    items = value.split(',') if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) or len(items) > MAX_HIGHLIGHTS:
        raise TargetError('highlights_invalid', 400)
    out = []
    for item in items:
        try:
            if isinstance(item, str):
                left, _, right = item.strip().partition('-')
                start, end = int(left), int(right or left)
            elif isinstance(item, dict):
                start, end = int(item['startLine']), int(item['endLine'])
            else:
                start, end = int(item[0]), int(item[1])
        except (KeyError, IndexError, TypeError, ValueError):
            raise TargetError('highlights_invalid', 400) from None
        if start < 1 or end < start:
            raise TargetError('highlights_invalid', 400)
        if start <= line_count:
            out.append({'startLine': start, 'endLine': min(end, line_count)})
    return sorted(out, key=lambda span: (span['startLine'], span['endLine']))


def wiki_source(target_id, rel, *, highlights=None, home=None):
    """WikiSourceResponse DTO: one source file of the checkout, read inside the §7.3 boundary."""
    parts = _rel_parts(rel)
    if _is_denied_rel(rel, parts):
        raise TargetError('source_denied', 403)
    target = _target(target_id, home)
    data, truncated, _ = _read_below(target['targetRoot'], parts, SOURCE_LIMIT, missing='source_not_found',
                                     source_policy=_merged_skip(target, _main_root(target)))
    if b'\x00' in data:
        raise TargetError('source_binary_refused', 400)
    text = data.decode('utf-8', 'replace').replace('\r\n', '\n').replace('\r', '\n')
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    return {
        'targetId': target_id,
        'rel': rel,
        'lines': lines,
        'highlights': _highlights(highlights, len(lines)),
        'truncated': truncated,
    }
