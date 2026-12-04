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
from pathlib import PurePosixPath
import re
import stat

from memvane.ui.read_adapters import TargetError, resolve_target
from memvane.ui.types import CARD_SCAN_LIMIT, parse_target_id

WIKI_PARTS = ('.memvane', 'wiki')
CARD_STATUSES = ('verified', 'generated')
LIST_FILTERS = ('all', 'verified', 'generated', 'pending', 'stale', 'hidden', 'over_budget')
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


def _read_below(root, parts, limit, *, missing='file_not_found'):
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
        found = settings.generation_skip_paths(settings.load_project_config(str(root)))
    except Exception:  # noqa: BLE001 - unreadable settings add no skip path
        return []
    return [item for item in found or () if isinstance(item, str) and item]


def _merged_skip(target, main_root):
    merged = list(_skip_paths(target['targetRoot']))
    if main_root and main_root != target['targetRoot']:
        merged.extend(item for item in _skip_paths(main_root) if item not in merged)
    return merged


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
    if settings.excluded_source(rel, skip, wiki_source=True):
        return True
    lower_skip = [entry.lower() for entry in (skip or ()) if isinstance(entry, str)]
    return settings.excluded_source(rel.lower(), lower_skip, wiki_source=True)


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
    """Confirmed completed retirements (durable receipts or proved legacy history); archive-only excluded."""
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


def verify_outcome_index(main_root):
    """Revision-bound verify index of ``main_root``; empty structure on any failure."""
    from memvane.wiki.verify import api as verify
    empty = {'jobs': {}, 'verdicts': {}, 'logs': {}}
    if not main_root:
        return empty
    try:
        found = verify.verify_outcome_index(main_root)
    except Exception:  # noqa: BLE001 - a missing or unreadable ledger shows no outcome
        return empty
    return found if isinstance(found, dict) else empty


def _source_hash_of(text):
    from memvane.wiki.card import types as card_types
    match = card_types.AUTO_START_RE.search(text) if isinstance(text, str) else None
    return match.group(1) if match else None


def match_card_outcome(index, rel, card_sha256, revisions, *, source_hash=None):
    """Revision-bound verify outcome for ``rel``, or None when no matching record exists."""
    from memvane.wiki.verify import api as verify
    if not card_sha256:
        return None
    try:
        found = verify.match_verify_outcome(
            index, f'.memvane/wiki/{rel}', card_sha256, revisions, source_hash=source_hash)
    except Exception:  # noqa: BLE001 - unreadable outcome reads as none
        return None
    return found if isinstance(found, dict) else None


def verify_outcome_of(outcomes, rel):
    """The outcome of the card at wiki-relative ``rel``, or None."""
    outcome = outcomes.get(f'.memvane/wiki/{rel}')
    return outcome if isinstance(outcome, dict) else None


def _verify_fields_of(outcome):
    return {
        'verifyVerdict': outcome.get('verdict') if outcome else None,
        'verifyResult': outcome.get('result') if outcome else None,
        'verifyJobState': outcome.get('jobState') if outcome else None,
        'verifyJobReason': outcome.get('jobReason') if outcome else None,
    }


def project_config(root):
    from memvane.settings import api as settings
    try:
        return settings.load_project_config(str(root))
    except Exception:  # noqa: BLE001 - freshness then reads with no extra allow roots
        return {}


def _card_meta(rel, path, root, *, config, skip, publishing, outcome_index):
    from memvane.ui.read_adapters import _read_small
    try:
        raw = _read_small(path, CARD_LIMIT)
        mtime = os.lstat(path).st_mtime
    except OSError:
        return None
    data = raw[:CARD_LIMIT]
    parsed = _parse_card(data)
    status = parsed['scalars'].get('status')
    if status not in CARD_STATUSES:
        return None
    revisions = _revisions(parsed['block'])
    paths = [item['path'] for item in revisions] + [span['path'] for span in _spans(parsed['block'])]
    tokens = estimate_tokens(parsed['body'])
    stale_reason = _stale_reason(revisions, root, config)
    title = parsed['scalars'].get('title')
    card_sha = hashlib.sha256(data).hexdigest() if len(raw) <= CARD_LIMIT else None
    outcome = match_card_outcome(
        outcome_index, rel, card_sha, revisions, source_hash=_source_hash_of(parsed['text']))
    open_job = outcome is not None and outcome.get('jobState') in OPEN_JOB_STATES
    return {
        'rel': rel,
        'title': title if isinstance(title, str) and title.strip() else PurePosixPath(rel).stem,
        'status': status,
        'tokens': tokens,
        'overBudget': tokens > TOKEN_BUDGET or len(raw) > CARD_LIMIT,
        'stale': stale_reason is not None,
        'staleReason': stale_reason,
        'hidden': _is_hidden(paths, skip),
        'updatedAt': _iso(mtime),
        '_pending': rel in publishing or open_job,
        '_outcome': outcome,
        '_revCount': len(revisions),
        '_text': parsed['text'].lower(),
    }


def _keep(meta, status, needle):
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


def _quick_is_generated(path):
    try:
        with open(path, 'rb') as handle:
            head = handle.read(2048)
    except OSError:
        return False
    return b'status: generated' in head or b'status: "generated"' in head or b"status: 'generated'" in head


def _is_halted_outcome(outcome):
    if not outcome:
        return False
    return ((outcome.get('jobState') == 'dropped' and outcome.get('jobReason') == 'requeue_exhausted')
            or outcome.get('result') in ('requeue_exhausted', 'invalid_verdict', 'invalid_extractor_json'))


def _is_legacy_unverified(outcome):
    return bool(outcome and outcome.get('result') == 'legacy_history_unverified')


def _is_publish_held(outcome):
    return bool(outcome and outcome.get('result') == 'publish_held')


def _generated_bucket(meta, outcome):
    if meta['status'] != 'generated':
        return None
    job_state = outcome.get('jobState') if outcome else None
    if job_state in ('queued', 'claimed', 'deferred'):
        return 'openJobs'
    sr = meta['staleReason']
    nrev = meta['_revCount']
    if sr == 'source_deleted' and nrev <= 1:
        return 'sourceDeleted'
    if sr is not None or (outcome and outcome.get('verdict') == 'fail'):
        return 'recompileEligible'
    if (nrev == 0 or meta['hidden'] or _is_halted_outcome(outcome) or _is_legacy_unverified(outcome)
            or (outcome and (outcome.get('verdict') in ('inconclusive', 'pass')
                             or outcome.get('result') == 'verified'))):
        return 'unactionable'
    return 'reverifyEligible'


def _empty_generated_summary():
    return {
        'total': 0, 'reverifyEligible': 0, 'recompileEligible': 0,
        'openJobs': 0, 'sourceDeleted': 0, 'unactionable': 0,
        'queuedJobs': 0, 'runningJobs': 0, 'deferredJobs': 0,
        'publishHeld': 0,
        'verdictFailed': 0, 'verdictInconclusive': 0, 'verdictPassedMismatch': 0,
        'haltedJobs': 0, 'legacyUnverified': 0,
        'awaitingQueue': 0, 'staleSourceChanged': 0, 'skippedHidden': 0,
    }


_VERDICT_KEYS = {'fail': 'verdictFailed', 'inconclusive': 'verdictInconclusive', 'pass': 'verdictPassedMismatch'}


def _open_detail_key(outcome):
    job_state = outcome.get('jobState') if outcome else None
    if job_state == 'claimed':
        return 'runningJobs'
    if job_state == 'deferred' or (job_state == 'queued' and bool(outcome.get('jobReason'))):
        return 'deferredJobs'
    return 'queuedJobs' if job_state == 'queued' else None


def _closed_detail_key(meta, outcome):
    verdict = outcome.get('verdict') if outcome else None
    result = outcome.get('result') if outcome else None
    if _is_publish_held(outcome):
        return 'publishHeld'
    if verdict in _VERDICT_KEYS:
        return _VERDICT_KEYS[verdict]
    if result == 'verified':
        return 'verdictPassedMismatch'
    if _is_halted_outcome(outcome):
        return 'haltedJobs'
    if _is_legacy_unverified(outcome):
        return 'legacyUnverified'
    if meta['staleReason'] == 'source_changed':
        return 'staleSourceChanged'
    if outcome is None and meta['staleReason'] is None and meta['_revCount'] > 0 and not meta['hidden']:
        return 'awaitingQueue'
    return None


def _record_generated_detail(summary, meta, outcome):
    open_key = _open_detail_key(outcome)
    if open_key is not None:
        summary[open_key] += 1
        return
    if meta['hidden']:
        summary['skippedHidden'] += 1
    closed_key = _closed_detail_key(meta, outcome)
    if closed_key is not None:
        summary[closed_key] += 1


def _record_generated(summary, meta):
    outcome = meta['_outcome']
    bucket = _generated_bucket(meta, outcome)
    if bucket is not None:
        summary['total'] += 1
        summary[bucket] += 1
        _record_generated_detail(summary, meta, outcome)


def _collect_wiki_cards(entries, root, config, skip, publishing, outcome_index, status, needle, limit, truncated):
    cards, summary, full = [], _empty_generated_summary(), False
    for rel, path in entries:
        if full and not _quick_is_generated(path):
            continue
        meta = _card_meta(rel, path, root, config=config, skip=skip,
                          publishing=publishing, outcome_index=outcome_index)
        if meta is None:
            continue
        _record_generated(summary, meta)
        if full or not _keep(meta, status, needle):
            continue
        if len(cards) >= limit:
            truncated, full = True, True
            continue
        card = {key: value for key, value in meta.items() if not key.startswith('_')}
        cards.append({**card, **_verify_fields_of(meta['_outcome'])})
    return cards, summary, truncated


def wiki_list(target_id, *, status='', q='', limit=200, home=None):
    """WikiListResponse DTO matching ``ui/src/api/types.ts``."""
    status, needle, limit = _list_args(status, q, limit)
    target = _target(target_id, home)
    root, main_root = target['targetRoot'], _main_root(target)
    config, outcome_index = project_config(root), verify_outcome_index(main_root)
    skip = _merged_skip(target, main_root)
    publishing = _open_publishes(main_root) if target['kind'] == 'main' and main_root else set()
    entries, truncated = _scan_cards(root)
    cards, summary, truncated = _collect_wiki_cards(
        entries, root, config, skip, publishing, outcome_index, status, needle, limit, truncated,
    )
    ledger, pipe_status, dedup_status = _ledger_and_statuses(main_root, state_root=target.get('stateRoot'))
    return {
        'targetId': target_id,
        'ledgerFrom': parse_target_id(target_id)[0],
        'cards': cards,
        'truncated': truncated,
        'ledger': ledger,
        'generatedSummary': summary,
        'pipelineStatus': pipe_status,
        'dedupStatus': dedup_status,
        'retiredCount': pipe_status['retiredCount'],
        'retiredArchiveCount': pipe_status['retiredArchiveCount'],
        'retiredUnconfirmedCount': pipe_status['retiredUnconfirmedCount'],
    }


def _resolve_related(names, root):
    if not names:
        return []
    entries, _ = _scan_cards(root)
    rels = {rel for rel, _ in entries}
    stems = {}
    for rel in rels:
        stems.setdefault(PurePosixPath(rel).stem, []).append(rel)
    out = []
    for name in names:
        key = name[2:-2].strip() if name.startswith('[[') and name.endswith(']]') else name
        if key in rels:
            out.append(key)
        elif key + '.md' in rels:
            out.append(key + '.md')
        elif len(stems.get(key, ())) == 1:
            out.append(stems[key][0])
        else:
            out.append(key)
    return out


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
    stale_reason = _stale_reason(block_revisions, root, project_config(root))
    card_sha = hashlib.sha256(data).hexdigest()
    outcome = match_card_outcome(
        verify_outcome_index(_main_root(target)), effective_rel, card_sha, block_revisions,
        source_hash=_source_hash_of(parsed['text']))
    return {
        'targetId': target_id,
        'rel': effective_rel,
        'frontmatter': {
            'status': status,
            'createdBy': created_by if isinstance(created_by, str) and created_by else None,
            'sourceRevisions': revisions,
            'sourceSpans': _spans(parsed['block']),
            'related': _resolve_related(_string_list(parsed['meta'].get('related')), root),
            'aliases': _string_list(parsed['meta'].get('aliases')),
        },
        'blocks': split_blocks(parsed['body']),
        'stale': stale_reason is not None,
        'staleReason': stale_reason,
        'verifyOutcome': outcome,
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
    if _is_skipped_rel(rel, _merged_skip(target, _main_root(target))):
        raise TargetError('source_skipped', 403)
    data, truncated, _ = _read_below(target['targetRoot'], parts, SOURCE_LIMIT, missing='source_not_found')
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
