"""Cards a newer extraction of their one source no longer produces.

A machine card cites one source revision (``sourceRevisions``). When the source
changes, one extraction of the new bytes is the compiler's account of it: the
cards it returns are rewritten, and a card it no longer returns describes bytes
that no longer exist. ``citation`` sorts the cards that cite an older revision:

- ``SUPERSEDED``: may be retired. The plugin owns its bytes
  (``auto_writable_text``), an automatic source trigger made it (``triggers``
  within the card domain's automatic source triggers), it cites exactly this one source, it is
  ``verified`` with a ``verifiedBodyHash`` that matches its body, and it holds no
  text outside the managed block other than the disclaimer and HTML comments.
- ``REFRESHABLE``: the same, but without a matching body digest (a ``generated``
  card, or a verified card older than the digest). An edit inside its managed
  block cannot be told from the compiler's own text, so it is refreshed when the
  answer returns it and is never retired.
- ``PROTECTED``: everything else (hand-written text, a foreign ``createdBy``, a
  manual trigger, several sources, unreadable provenance). It neither asks for
  an extraction nor retires.

The compile worker uses the module in three places.

1. Before a paid call (``wiki_compile_worker._reuse_source_revision``), a
   verified card proving the current revision skips the source unless ``scan``
   finds a ``SUPERSEDED`` or ``REFRESHABLE`` card and no attempt is recorded
   for these exact source bytes (``recorded``).
2. After the extraction, ``record_after`` writes the attempt's outcome for
   ``(source path, source sha256)`` in the ledger's ``suppressions`` table
   (kind ``supersession``). Outcomes: ``pending`` (retirement waits for the
   rewritten cards' review), ``settled`` (nothing to retire), ``incomplete``
   (an empty, capped or partly unknown answer, or more than
   ``MAX_RECORDED_CARDS`` cards to list), ``held_truncated`` (the extractor saw
   a cut source, so a missing card is no evidence), ``held_ratio`` (more than
   ``RATIO_LIMIT`` of the superseded cards would go and at least ``RATIO_MIN``
   of them), ``held_no_rewrite`` (only merge-needed outcomes: no rewritten card
   can pass review to vouch for the answer), ``failed`` (the extractor's
   answer was unusable for good). ``record_failure`` writes ``failed``.
3. ``settle`` runs after each verify pass. A ``pending`` attempt retires its
   superseded cards only once every card the answer rewrote is ``verified`` at
   the new revision; a rewritten card whose review ended otherwise ends the
   attempt as ``held_review_failed`` and retires nothing. Retirement uses the
   lifecycle writer (``wiki_source_retire.retire_card``: ``retired-wiki/``
   archive, unlink under the card and wiki locks, ``retired`` activity event,
   reason ``superseded_by_revision``), at most ``MAX_RETIRE_PER_RUN`` cards per
   pass; the rest waits for the next pass. A finished attempt becomes
   ``retired``.

An attempt is recorded only when some card cites an older revision of the
source (a ``SUPERSEDED`` or ``REFRESHABLE`` card at record time); an ordinary
compile keeps its existing retry rules. A recorded attempt counts only for its
source bytes: every outcome is final for them, and the worker skips any
non-partial, non-forced job of those bytes
with ``supersession_recorded`` whether or not a verified card proves the
revision. A new edit (new sha256) is attempted again. A card held this way
keeps citing the old revision. Selected publication does not recheck source
freshness (``verified_wiki_locations(..., current_source=False)``), so a held
``verified`` card stays in recall with its old account until the source
changes; a ``generated`` one is not served under ``recallVerifiedOnly``. Holding
trades that staleness for not retiring on weak evidence and not paying again.
The judgement of a card reads the card bytes only; pages without frontmatter and
pages that are not UTF-8 are skipped (counted in ``unreadable``).
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import time
from pathlib import Path
import sqlite3

from memvane.settings import api as settings_api
from memvane.wiki.card import api as card_api
from memvane.wiki.card.types import FRONTMATTER_RE

RETIRE_REASON = 'superseded_by_revision'
RECORD_KIND = 'supersession'
CURRENT = 'current'
SUPERSEDED = 'superseded'
REFRESHABLE = 'refreshable'
PROTECTED = 'protected'
# Ratio guard of one source: an answer that drops more than half of the cards it
# could retire, and at least three, is held whole. A complete answer returns up
# to ``cardsPerSource`` (10) cards; one or two cards of a short answer are
# ordinary topic merges, while dropping most of a large source is the signature
# of a bad or narrow answer, and retirement cannot be undone without an operator.
RATIO_LIMIT = 0.5
RATIO_MIN = 3
# Cards retired per settle pass; the wiki lifecycle's MAX_RETIRE_PER_RUN.
MAX_RETIRE_PER_RUN = 25
MAX_RETIRE_ATTEMPTS = 64
SETTLE_CURSOR = 'supersession.settleCursor'
# Pending attempts looked at per settle pass.
MAX_SETTLE_ATTEMPTS = 64
# Cards one attempt may name (``cardsPerSource`` is capped at 50; merge matches add a few).
MAX_RECORDED_CARDS = 200
_EXPECTED = (OSError, ValueError, RuntimeError, sqlite3.Error)
# The (path, sha256) of the source this job extracts because of superseded cards.
_ATTEMPT: ContextVar = ContextVar('supersession_attempt', default=None)


class ProofScanDeadline(TimeoutError):
    """The scan has no complete answer within its deadline."""


def _verified_body(meta: dict, text: str) -> bool | None:
    """True: verified with a matching body digest; False: a digest that no longer matches; None: no digest."""
    digest = meta.get('verifiedBodyHash')
    if digest in (None, '', []):
        return None
    return digest == card_api.card_body_hash(text) and meta.get('status') == 'verified'


def citation(text: str, same_source, current: dict) -> str | None:
    """How one card (LF text) cites the source whose bytes are now ``current``.

    ``same_source(revision)`` says whether a normalized revision names the
    source. None: the card does not cite it.
    """
    match = FRONTMATTER_RE.match(text)
    if match is None:
        return None
    block = match.group(1)
    normalized = [card_api.normalize_source_revision(item)
                  for item in card_api.frontmatter_source_revisions(block)]
    cites = [item for item in normalized if item is not None and same_source(item)]
    if not cites:
        unreadable = any(item is None for item in normalized)
        return PROTECTED if unreadable and str(current.get('path')) in block else None
    if any(item['sha256'] == current.get('sha256') and item['size'] == current.get('size') for item in cites):
        return CURRENT
    if len(normalized) != 1 or not card_api.auto_writable_text(text, automatic_source=True)[0]:
        return PROTECTED
    meta, _ = card_api.parse_frontmatter(text)
    return SUPERSEDED if meta.get('verifiedBodyHash') else REFRESHABLE


def _current_verified(text: str, same_source, current: dict) -> bool:
    """A card at the source's current bytes that passed review (verified, matching digest)."""
    if citation(text, same_source, current) != CURRENT:
        return False
    meta, ok = card_api.parse_frontmatter(text)
    return ok and _verified_body(meta, text) is True


def _diagnostic_row(action: str, job: dict, reason: str) -> dict:
    """A compile log row that leaves the job's settling reason alone."""
    from memvane.wiki.compile import wiki_compile_worker as worker
    previous = worker._LAST_REASON.get()
    row = worker.bounded_failure(action, job, reason)
    worker._LAST_REASON.set(previous)
    return row


def _source_judge(decision: dict, revision: dict):
    label = settings_api.decision_resolver(decision)
    wanted = label(revision.get('collection'), revision.get('path'))

    def same_source(item):
        # A renamed raw collection's old label resolves by path (recall rule).
        return item.get('path') == revision.get('path') and label(item.get('collection'), item.get('path')) == wanted
    return same_source


def _scan_timed_out(deadline, retry_seconds):
    if time.monotonic() > deadline:
        if retry_seconds is not None:
            raise ProofScanDeadline
        return True
    return False


def scan(root, bound, source_revision: dict, *, retry_seconds: int | None = None):
    """``{'superseded', 'refreshable', 'wikiRoot'}`` for the source's current bytes, else None.

    ``superseded`` lists ``(card, text)`` of every ``SUPERSEDED`` card and
    ``refreshable`` counts the ``REFRESHABLE`` ones. The bounds and failures
    are those of the worker's ``selected_compiled_revision_card``: any unsafe,
    oversized or unreadable card returns None, which the worker reads as "an
    old card may exist" before skipping a paid call and as "retire nothing"
    after one.
    """
    from memvane.wiki.compile import wiki_compile_worker as worker
    from memvane.wiki.compile import proof_progress
    if bound is None:
        return None
    try:
        decision = bound[0]
        wiki_root = Path(next(item['sourceRoot'] for item in decision['collections'] if item['role'] == 'wiki'))
        if wiki_root.is_symlink() or wiki_root.resolve(strict=True) != wiki_root:
            return None
        same_source = _source_judge(decision, source_revision)
        deadline = time.monotonic() + worker.SELECTED_PROOF_SECONDS + (retry_seconds or 0)
        files = sorted(wiki_root.rglob('*.md'))
        start, saved, _ = proof_progress.resume(
            'supersession', wiki_root, files, [source_revision, decision.get('scopeId')])
        refreshable = saved.get('refreshable', 0)
        unreadable = saved.get('unreadable', 0)
        superseded = []
        anchors = {}
        anchors_truncated = False
        if saved.get('superseded'):
            # A resumable pre-extraction scan only needs a yes/no result.
            superseded.append((wiki_root / saved['superseded'], ''))
        for next_index, path in enumerate(files[start:], start + 1):
            if _scan_timed_out(deadline, retry_seconds):
                return None
            saved['next'] = next_index
            rel_card = path.relative_to(wiki_root)
            if any(part.startswith('.') for part in rel_card.parts) or settings_api.is_wiki_meta_page(rel_card):
                continue
            if path.is_symlink() or path.resolve(strict=True) != path or not path.is_file():
                return None
            data = worker._read_proof_card_bounded(path, worker.SELECTED_PROOF_MAX_CARD_BYTES)
            if data is None:
                return None
            if not data.startswith(b'---\n'):
                continue  # No frontmatter, no source revision (the proof scan skips it too).
            try:
                text = data.decode('utf-8')
            except UnicodeDecodeError:
                unreadable += 1  # Not a card this compiler wrote; counted for the diagnostic row.
                saved['unreadable'] = unreadable
                continue
            state = citation(text, same_source, source_revision)
            if state == SUPERSEDED:
                superseded.append((path, text))
                saved['superseded'] = rel_card.as_posix()
            if state in (SUPERSEDED, REFRESHABLE):
                if len(anchors) < MAX_RECORDED_CARDS:
                    anchors[path.relative_to(Path(root)).as_posix()] = hashlib.sha256(data).hexdigest()
                else:
                    anchors_truncated = True
            refreshable += state == REFRESHABLE
            saved['refreshable'] = refreshable
        if _scan_timed_out(deadline, retry_seconds):
            return None
        return {'superseded': superseded, 'refreshable': refreshable, 'unreadable': unreadable,
                'anchors': anchors, 'anchorsTruncated': anchors_truncated,
                'wikiRoot': wiki_root}
    except ProofScanDeadline:
        raise
    except Exception:
        return None


def _attempt(root, path: str) -> tuple[str, dict] | None:
    """``(sha256, payload)`` recorded for one source path, or None (none, or no readable ledger)."""
    from memvane.wiki.pipeline import api as pipeline
    try:
        if not pipeline.pipeline_db_path(Path(root)).exists():
            return None
        with pipeline.open_pipeline(Path(root), readonly=True) as store:
            row = store.get_suppression(RECORD_KIND, path)
    except Exception:
        return None
    if not isinstance(row, dict) or not isinstance(row.get('payload'), dict):
        return None
    return row.get('bodyHash'), row['payload']


def _record_witness(root, revision, payload, selected):
    from memvane.wiki.compile import wiki_compile_worker as worker
    from memvane.wiki.workspace import api as workspace

    root = Path(root).resolve()
    try:
        selected = selected if selected is not None else workspace.selected(root)
    except _EXPECTED:
        return False
    if selected is None:
        return False
    wiki_root = Path(next(item['sourceRoot'] for item in selected[0]['collections'] if item['role'] == 'wiki'))
    same_source = _source_judge(selected[0], revision)

    def read(target):
        path = root / target
        if not path.is_relative_to(wiki_root) or path.resolve(strict=True) != path:
            return None
        return worker._read_proof_card_bounded(path, worker.SELECTED_PROOF_MAX_CARD_BYTES)

    try:
        anchors = payload.get('anchors') or {}
        if payload.get('anchorsTruncated') or len(anchors) > MAX_RECORDED_CARDS:
            anchors = {}

        def matches(target):
            data = read(target)
            return data is not None and (
                citation(data.decode('utf-8'), same_source, revision) == CURRENT
                or hashlib.sha256(data).hexdigest() == anchors.get(target))

        written = payload.get('written') or []
        if written:
            # Pending or rejected replacements may still show the same older
            # bytes at their own target. Another card cannot stand in for them.
            return all(matches(target) for target in written)
        return bool(anchors) and all(matches(target) for target in anchors)
    except (OSError, TypeError, ValueError):
        return False


def recorded(root, source_revision: dict, selected=None) -> bool:
    """Reuse an attempt only while its current card evidence still agrees."""
    from memvane.wiki.pipeline import api as pipeline

    found = _attempt(root, source_revision.get('path'))
    if found is not None:
        return found[0] == source_revision.get('sha256') and _record_witness(
            root, source_revision, found[1], selected)
    try:
        if pipeline.pipeline_db_path(Path(root)).exists():
            with pipeline.open_pipeline(Path(root)) as store:
                protected = store.supersession_proof(source_revision)
                if protected and _record_witness(root, source_revision, protected['payload'], selected):
                    return store.restore_supersession(source_revision, expected=protected)
    except _EXPECTED:
        pass
    return False


def mark_attempt(source_revision: dict) -> None:
    """This job extracts because of old cards: a failure is recorded for these bytes."""
    _ATTEMPT.set({key: source_revision.get(key) for key in ('path', 'collection', 'sha256', 'size')})


def _record(root, revision: dict, outcome: str, cpath, job, **fields) -> bool:
    from memvane.wiki.pipeline import api as pipeline
    payload = {'outcome': outcome, 'collection': revision.get('collection'),
               'size': revision.get('size'), **fields}
    # Checked (rule 1): without the row the next refresh of these bytes pays for
    # one more extraction; the failure is logged and nothing is retired.
    written = pipeline.set_suppression(Path(root), RECORD_KIND, revision.get('path'), revision.get('sha256'), payload)
    if not written and cpath is not None:
        cpath.append(_diagnostic_row('deferred', job, 'supersession_record_failed'))
    return written


def record_failure(root, reason: str, cpath, job, selected=None) -> None:
    """An attempt whose answer was unusable for good: with old cards, these bytes are not extracted again."""
    attempt = _ATTEMPT.get()
    if attempt is None:
        return
    if selected is None:
        from memvane.wiki.workspace import api as workspace
        try:
            selected = workspace.selected(Path(root).resolve())
        except _EXPECTED:
            return
    found = scan(root, selected, attempt)
    if found is not None and (found['superseded'] or found['refreshable']):
        _record(root, attempt, 'failed', cpath, job, reason=reason, **_anchor_fields(found))


class Outcomes:
    """The cards one extraction's writer outcomes took part with, and whether that is all of it.

    ``complete`` holds while the answer had candidates (all objects) within
    ``cardsPerSource`` and every outcome named its card: ``created``/``updated``
    with this revision name the card written (``written``), ``merge-needed`` the
    cards the writer would not choose between or write over (``named``), and
    ``split-required`` waits for a later round. Anything else (rejection,
    failure, a missing path, another revision) leaves the account incomplete.
    """

    def __init__(self, root, source_revision: dict, candidates, max_cards: int):
        self.root = Path(root)
        self.revision = source_revision
        self.written: set = set()
        self.named: set = set()
        self.complete = (isinstance(candidates, list) and 0 < len(candidates) <= max_cards
                         and all(isinstance(item, dict) for item in candidates))

    def note(self, result):
        """Record one writer result and return it unchanged."""
        action = result.get('action') if isinstance(result, dict) else None
        if action == 'split-required':
            return result
        if action in ('created', 'updated'):
            revisions = result.get('sourceRevisions')
            name = result.get('targetPath')
            if (isinstance(revisions, list) and len(revisions) == 1
                    and card_api.same_revision(revisions[0], self.revision) and isinstance(name, str) and name):
                self.written.add(self._rel(name))
                return result
        elif action == 'merge-needed':
            matches = result.get('targetMatches')
            names = [name for name in [result.get('targetPath'), result.get('matchedPath'),
                                       *(matches if isinstance(matches, list) else [])]
                     if isinstance(name, str) and name]
            if names:
                self.named.update(self._rel(name) for name in names)
                return result
        self.complete = False
        return result

    def _rel(self, name: str) -> str:
        path = (self.root / name).resolve()
        try:
            return path.relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()


def _unreturned(root: Path, superseded, keep) -> list:
    root = Path(root).resolve()
    return [(card, text) for card, text in superseded if card.resolve().relative_to(root).as_posix() not in keep]


def ratio_held(unreturned: int, superseded: int) -> bool:
    return unreturned >= RATIO_MIN and unreturned > RATIO_LIMIT * superseded


def _anchor_fields(scan_result):
    return {key: scan_result[key] for key in ('anchors', 'anchorsTruncated')}


def record_after(root, job: dict, source_revision: dict, selected, cpath, outcomes: Outcomes,
                 truncated: bool) -> None:
    """Record what a finished extraction means for the source's old cards; retire nothing yet."""
    if selected is None or job.get('_recheckRegeneration'):
        return
    found = scan(root, selected, source_revision)
    if found is None:
        cpath.append(_diagnostic_row('deferred', job, 'superseded_scan_unavailable'))
        return
    if not found['superseded'] and not found['refreshable']:
        return  # No card cites an older revision: an ordinary compile, nothing to record.
    if found['unreadable']:
        cpath.append({**_diagnostic_row('skipped', job, 'superseded_scan_skipped_pages'),
                      'pages': found['unreadable']})
    if not outcomes.complete or not outcomes.written | outcomes.named:
        _record(root, source_revision, 'incomplete', cpath, job, **_anchor_fields(found))
        return
    if truncated:
        # The extractor saw only the first maxSourceChars: a card it did not
        # return may describe the rest, so nothing here is evidence of absence.
        cpath.append(_diagnostic_row('deferred', job, 'superseded_held_truncated'))
        _record(root, source_revision, 'held_truncated', cpath, job,
                written=sorted(outcomes.written), named=sorted(outcomes.named), **_anchor_fields(found))
        return
    if len(outcomes.written) + len(outcomes.named) > MAX_RECORDED_CARDS:
        # The exclusion list must be whole or a returned card could retire.
        _record(root, source_revision, 'incomplete', cpath, job, reason='too_many_cards', **_anchor_fields(found))
        return
    keep = outcomes.written | outcomes.named
    unreturned = _unreturned(root, found['superseded'], keep)
    fields = {'written': sorted(outcomes.written), 'named': sorted(outcomes.named), **_anchor_fields(found)}
    if unreturned and not outcomes.written:
        # Only merge-needed outcomes: no rewritten card will pass review, so
        # nothing vouches for the answer; keep every card.
        _record(root, source_revision, 'held_no_rewrite', cpath, job, **fields)
    elif not unreturned:
        _record(root, source_revision, 'settled', cpath, job, **fields)
    elif ratio_held(len(unreturned), len(found['superseded'])):
        cpath.append({**_diagnostic_row('deferred', job, 'superseded_retire_guarded'),
                      'wouldRetire': len(unreturned), 'supersededCards': len(found['superseded'])})
        _record(root, source_revision, 'held_ratio', cpath, job, wouldRetire=len(unreturned),
                superseded=len(found['superseded']), **fields)
    else:
        _record(root, source_revision, 'pending', cpath, job, wouldRetire=len(unreturned),
                superseded=len(found['superseded']), **fields)


def _open_targets(root) -> set:
    from memvane.wiki.pipeline import api as pipeline
    with pipeline.open_pipeline(Path(root), readonly=True) as store:
        return {row['payload'].get('targetPath') for row in store.open_verify_jobs()}


def pending_work(root, *, blocked_targets=()) -> int:
    from memvane.wiki.pipeline import api as pipeline
    try:
        with pipeline.open_pipeline(Path(root), readonly=True) as store:
            return store.pending_supersession_work(blocked_targets=blocked_targets)
    except FileNotFoundError:
        return 0


def _pending(store) -> list:
    cursor = store.meta_get(SETTLE_CURSOR) or ''
    rows = store.pending_supersessions(cursor, MAX_SETTLE_ATTEMPTS)
    if cursor and len(rows) < MAX_SETTLE_ATTEMPTS:
        rows += [row for row in store.pending_supersessions('', MAX_SETTLE_ATTEMPTS - len(rows))
                 if row[0] <= cursor]
    return rows


@dataclass
class _RetireBudget:
    retired: int = 0
    attempted: int = 0

    def available(self):
        return self.retired < MAX_RETIRE_PER_RUN and self.attempted < MAX_RETIRE_ATTEMPTS


def _source_matches(path: Path, sha: str) -> bool | None:
    """Match a stable source, or defer when the observation is inconclusive."""
    try:
        snapshot = card_api.snapshot_bytes(path, strict=True)
    except (FileNotFoundError, NotADirectoryError):
        # The name may have come back or still be a dangling symlink.
        try:
            path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            pass
        return None
    except OSError:
        return None
    return None if snapshot is None else snapshot[0]['sha256'] == sha


def _settle_one(root: Path, selected, path: str, sha: str, payload: dict, open_targets: set, budget: _RetireBudget,
                log) -> None:
    from memvane.wiki.lifecycle import api as wiki_source_retire
    job = {'trigger': 'supersession', 'source': {'kind': 'file', 'path': path,
                                                  'collection': payload.get('collection', '')}}
    revision = {'kind': 'file', 'path': path, 'collection': payload.get('collection', ''),
                'sha256': sha, 'size': payload.get('size')}
    source = root / path
    current = _source_matches(source, sha)
    if current is None:
        return
    if not current:
        _record(root, revision, 'source_changed', log, job, **{k: payload.get(k) for k in ('written', 'named')})
        return
    same_source = _source_judge(selected[0], revision)
    states = []
    for name in payload.get('written') or []:
        card = root / name
        try:
            text = card.read_text(encoding='utf-8')
        except (FileNotFoundError, UnicodeDecodeError):
            text = ''
        except OSError:
            # A failed read supplies no review verdict. The outer cursor can
            # advance past this attempt while its pending row stays intact.
            return
        states.append('pass' if text and _current_verified(text, same_source, revision)
                      else 'wait' if name in open_targets else 'fail')
    if 'wait' in states:
        return
    fields = {k: payload.get(k) for k in ('written', 'named', 'anchors', 'anchorsTruncated')}
    if not states:
        _record(root, revision, 'held_no_rewrite', log, job, **fields)
        return
    if 'fail' in states:
        # A rewritten card did not pass review: its old account stays, and so do the others.
        log.append(_diagnostic_row('deferred', job, 'superseded_review_failed'))
        _record(root, revision, 'held_review_failed', log, job, **fields)
        return
    found = scan(root, selected, revision)
    if found is None:
        log.append(_diagnostic_row('deferred', job, 'superseded_scan_unavailable'))
        return
    unreturned = _unreturned(root, found['superseded'], set(payload.get('written') or [])
                             | set(payload.get('named') or []))
    # The recorded denominator: the rewritten cards no longer cite the old revision.
    superseded = max(len(found['superseded']), int(payload.get('superseded') or 0))
    if ratio_held(len(unreturned), superseded):
        _record(root, revision, 'held_ratio', log, job, wouldRetire=len(unreturned), superseded=superseded, **fields)
        return
    held = set(payload.get('heldCards') or [])
    cursor = payload.get('retireCursor') or ''
    wiki_root = found['wikiRoot']
    remaining = {card.relative_to(wiki_root).as_posix(): (card, text) for card, text in unreturned
                 if card.relative_to(wiki_root).as_posix() not in held}
    ordered = sorted(remaining, key=lambda rel: (rel <= cursor, rel))
    retired = []
    moved = False
    for rel in ordered:
        if not budget.available():
            break
        card, text = remaining[rel]
        current = _source_matches(source, sha)
        if current is not True:
            break
        moved = True
        cursor = rel
        budget.attempted += 1
        try:
            outcome = wiki_source_retire.retire_card(root, wiki_root, selected, card, text, RETIRE_REASON)
        except _EXPECTED:
            outcome = 'error'
            log.append(_diagnostic_row('deferred', job, 'superseded_retire_error'))
        if outcome == 'retired_unconfirmed':
            # Diagnostic only: an audit write failure cannot undo the unlink.
            log.append(_diagnostic_row('warning', job, 'superseded_retire_unconfirmed'))
        removed = outcome in ('retired', 'retired_unconfirmed')
        if removed or outcome in ('gone', 'held_ownership'):
            del remaining[rel]
        if outcome == 'held_ownership':
            held.add(rel)
        if removed:
            budget.retired += 1
            retired.append(rel)
    if retired:
        log.append({**_diagnostic_row('retired', job, RETIRE_REASON), 'retiredCards': retired[:20],
                    'retiredCount': len(retired)})
    if current is False:
        _record(root, revision, 'source_changed', log, job, **fields)
        return
    fields['retired'] = int(payload.get('retired') or 0) + len(retired)
    if held:
        fields.update(heldCards=sorted(held), reason='card_image_unproved')
    if not remaining:
        _record(root, revision, 'held_ownership' if held else 'retired', log, job, **fields)
    elif moved:
        _record(root, revision, 'pending', log, job, retireCursor=cursor,
                wouldRetire=len(remaining), superseded=superseded, **fields)


def settle(root, selected=None) -> int:
    """Retire the cards of pending attempts whose rewritten cards passed review; returns the count.

    Runs after the verify pass. A failure before unlink leaves the card
    pending; an observed unlink counts toward this pass's publication.
    """
    from memvane.wiki.compile import wiki_compile_worker as worker
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.workspace import api as workspace
    root = Path(root).resolve()
    log = worker.candidate_log(root)
    try:
        if selected is None:
            selected = workspace.selected(root)
        if selected is None:
            return 0
        with pipeline.open_pipeline(root, readonly=True) as store:
            rows = _pending(store)
        open_targets = _open_targets(root) if rows else set()
    except _EXPECTED:
        return 0
    budget = _RetireBudget()
    cursor = None
    for path, sha, payload in rows:
        if not budget.available():
            break
        cursor = path
        try:
            _settle_one(root, selected, path, sha, payload, open_targets, budget, log)
        except _EXPECTED:
            log.append(_diagnostic_row('deferred', {'source': {'path': path}}, 'superseded_settle_error'))
    if cursor is not None:
        try:
            with pipeline.open_pipeline(root) as store:
                store.meta_set(SETTLE_CURSOR, cursor)
        except _EXPECTED:
            # Rule 3: only scheduling order is lost. Pending work remains durable.
            pass
    retired = budget.retired
    if retired:
        try:
            workspace.request_sync(root, selected)
        except ValueError:
            pass  # Rule 3: the next full scan drops the absent cards.
    return retired
