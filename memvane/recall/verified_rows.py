"""Card selection and the served answer of rows the index already verified."""
from __future__ import annotations

from collections import deque
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import stat
import sys
import time

from memvane.recall.types import HostResponseError, RecallAnswer


def _fail(code: str):
    raise HostResponseError(code)


# The selector scores the SELECTOR_CANDIDATES best ranked cards of the
# verified pool (the capture keeps the whole pool). Each lane has a selector
# budget and a pair budget; past the budget the ranked rows are served.
# Values and their measurement: docs/continual-learning.md "Selector budget".
SELECTOR_CANDIDATES = 10
PROMPT_SELECTOR_SECONDS = 3.0
PROMPT_PAIR_BUDGET = 12
HOOK_RESERVE_SECONDS = 1.0
EDIT_PAIR_BUDGET = 91
# The live selector refuses a prompt over this many UTF-8 bytes.
SELECTOR_PROMPT_BYTES = 65536

# Map numeric measurements from the inference worker, service and client to
# recall fields. The event log drops names containing "token".
# _selector_measurement adds the device, checkpoint prefix and host reason
# through separate branches.
_SELECTOR_MEASURES = (('pairs', 'selectorPairs'), ('planned_pairs', 'selectorPlannedPairs'),
                      ('batches', 'selectorBatches'), ('truncated_pairs', 'selectorTruncatedPairs'),
                      ('max_batch_size', 'selectorBatchLimit'),
                      ('max_padded_tokens', 'selectorPaddedLimit'),
                      ('forward_seconds', 'selectorForwardSeconds'),
                      ('resident_wall_seconds', 'selectorResidentSeconds'),
                      ('queue_wait_seconds', 'selectorQueueSeconds'),
                      ('client_identity_seconds', 'selectorClientIdentitySeconds'),
                      ('argv_seconds', 'selectorArgvSeconds'),
                      ('envelope_seconds', 'selectorEnvelopeSeconds'),
                      ('initial_validation_seconds', 'selectorValidationSeconds'),
                      ('identity_seconds', 'selectorIdentitySeconds'),
                      ('identity_reused', 'selectorIdentityReused'),
                      ('revalidation_seconds', 'selectorRevalidationSeconds'),
                      ('model_load_seconds', 'selectorLoadSeconds'),
                      ('tokenize_seconds', 'selectorPrepareSeconds'),
                      ('batch_prepare_seconds', 'selectorBatchPrepareSeconds'),
                      ('selector_wall_seconds', 'selectorWallSeconds'),
                      ('pair_len_p50', 'selectorPairLenP50'),
                      ('pair_len_p95', 'selectorPairLenP95'),
                      ('pair_len_max', 'selectorPairLenMax'),
                      ('padded_total', 'selectorPadded'),
                      ('query_chunks', 'selectorQueryChunks'),
                      ('card_chunks_max', 'selectorCardChunksMax'),
                      ('chunked_cards', 'selectorChunkedCards'),
                      ('dropped_pairs', 'selectorDroppedPairs'),
                      ('dropped_query', 'selectorDroppedQuery'),
                      ('dropped_card', 'selectorDroppedCard'),
                      ('cancelled_after_batches', 'selectorCancelledAfter'))
_SELECTOR_PHASE_MEASURES = {'client_phase': 'selectorClientPhase',
                            'client_deadline_left_ms': 'selectorClientDeadlineLeftMs',
                            'worker_phase': 'selectorWorkerPhase',
                            'worker_deadline_left_ms': 'selectorWorkerDeadlineLeftMs'}


def _selector_prompt(prompt: str) -> str:
    """The prompt within the selector's byte limit: its head and its tail.

    The prompt lane's pair plan reads the first chunks and the last one, so
    an over-limit middle is never scored anyway.
    """
    data = prompt.encode('utf-8')
    if len(data) <= SELECTOR_PROMPT_BYTES:
        return prompt
    head = data[:SELECTOR_PROMPT_BYTES * 3 // 4].decode('utf-8', 'ignore')
    tail = data[-(SELECTOR_PROMPT_BYTES // 4 - 2):].decode('utf-8', 'ignore')
    return head + '\n' + tail


def _prompt_selector_deadline(settings, limit, limit_origin):
    """Resolve the prompt budget against its caller's deadline."""
    try:
        timeout = min(30., max(.2, float(settings.get('queryTimeout', 5))))
    except (AttributeError, TypeError, ValueError):
        timeout = 5.
    deadline = time.monotonic() + min(PROMPT_SELECTOR_SECONDS, timeout)
    if limit < deadline:
        return limit, limit_origin
    return deadline, 'query_timeout' if timeout < PROMPT_SELECTOR_SECONDS else 'prompt_cap'


def _selector_measurement(trace, resources, *, reason=None) -> None:
    """Record selector measurements and fixed fallback details; never raises."""
    try:
        if not isinstance(resources, dict):
            return
        from memvane.learning.types import selector_budget_fields, selector_phase_timing, selector_request_fields
        fields = {_SELECTOR_PHASE_MEASURES[key]: value
                  for key, value in selector_phase_timing(resources).items()}
        fields.update(selector_request_fields(resources.get('selectorRequestId'),
                                              resources.get('selectorQueuedAtUs')))
        fields.update(selector_budget_fields(resources))
        for key, name in _SELECTOR_MEASURES:
            value = resources.get(key)
            if type(value) in (int, float) and value == value and value >= 0:
                fields[name] = value
        batches = fields.get('selectorBatches')
        if batches and 'selectorForwardSeconds' in fields:
            fields['selectorBatchMs'] = round(fields['selectorForwardSeconds'] * 1000 / batches, 3)
        device = resources.get('device')
        if isinstance(device, str) and device.split(':', 1)[0] in ('cpu', 'mps', 'cuda'):
            fields['selectorDevice'] = device.split(':', 1)[0]
        # The artifact that scored this recall: twelve hex of its SHA-256.
        checkpoint = resources.get('checkpoint')
        if (isinstance(checkpoint, str) and len(checkpoint) == 12
                and all(char in '0123456789abcdef' for char in checkpoint)):
            fields['selectorCheckpoint'] = checkpoint
        host_reason = resources.get('host_reason')
        if (reason == 'resident_service_version_mismatch'
                and host_reason in ('laya_service_newer_bundle', 'laya_service_protocol_mismatch')):
            fields['selectorHostReason'] = host_reason
        if fields:
            trace.fields(**fields)
    except Exception:
        pass


def _select_verified_cards(decision, settings, prompt, rows, trace):
    """Card selection after the index proved published wiki rows.

    Returns ``(rows, reason, fallback)``. With a prepared selector its answer
    is final (``selected``, including a real zero-card choice). Without one,
    or when the prepared selector cannot answer, the verified rows keep their
    hybrid rank (``ranked``) so search never empties on selector
    infrastructure; ``fallback`` names why. An invalid pool serves nothing.
    """
    from memvane.learning.api import select_published, selector_prepared
    from memvane.route.api import wiki_index_roots
    roots = wiki_index_roots(decision['collections'])
    names = tuple(sorted(roots))
    if not names:
        _fail('selected_wiki_required')
    project = decision['projectRoot']
    from memvane.recall.domain.rules import selector_action, verified_pool
    pool = verified_pool(rows)
    if not pool:
        return [], 'no_candidates', None
    try:
        from memvane.journal.api import inspect_journal
        from memvane.kernel.memvane_version import plugin_version, version_key
        selected = inspect_journal(decision['journalPath'])
        running = version_key(plugin_version())
        highest = version_key(selected['maxPluginVersion'])
        if (selected['state'] != 'selected' or selected['installId'] != decision['installId']
                or running is None or highest is None):
            raise ValueError('selector_version_unavailable')
        if running < highest:
            prepared, result = True, {'reason': 'older_plugin_version', 'final_results': []}
        else:
            prepared, result = selector_prepared(settings, project), None
    except Exception:
        # Learning state unreachable (moving, sealed old root): hybrid rank.
        prepared, result = True, {'reason': 'selector_unavailable', 'final_results': []}
    if prepared:
        if result is None:
            try:
                from memvane.resident.api import ensure_service
                from memvane.recall.recall_scope import edit_recall
                edit = edit_recall()
                if edit is not None:
                    # An edit recall asks the selector only until its own
                    # deadline, never while the service serves another request.
                    lane, budget, deadline = 'edit', EDIT_PAIR_BUDGET, edit['selector_deadline']
                    origin = 'edit_deadline'
                    options = {'skip_busy': True}
                else:
                    from memvane.kernel.hook_budget import deadline as hook_deadline
                    lane, budget, options = 'prompt', PROMPT_PAIR_BUDGET, {}
                    # Inside the armed hook deadline, one second kept for the answer.
                    deadline, origin = _prompt_selector_deadline(
                        settings, hook_deadline() - HOOK_RESERVE_SECONDS, 'hook_reserve')
                candidates = pool[:SELECTOR_CANDIDATES]
                trace.fields(selectorLane=lane, selectorCandidates=len(candidates),
                             selectorDeadlineOrigin=origin,
                             selectorBudgetMs=max(0, round((deadline - time.monotonic()) * 1000)))
                result = select_published(
                    candidates, prompt=_selector_prompt(prompt), config=settings,
                    project_root=project, wiki_names=names, scope_id=decision['scopeId'],
                    ensure_service=ensure_service, deadline=deadline, pair_budget=budget,
                    lane=lane, **options)
            except Exception:
                result = {'reason': 'selector_unavailable', 'final_results': []}
        reason = result['reason']
        _selector_measurement(trace, result.get('resources'), reason=reason)
        selection = selector_action(reason)
        if selection == 'accept':
            return result['final_results'], reason, None
        if selection == 'invalid':
            trace.note('laya_selector_candidate_invalid')
            print('[memvane] published candidates invalid; no context injected',
                  file=sys.stderr)
            return [], reason, None
        fallback = 'laya_selector_' + reason
        trace.note(fallback)
        print('[memvane] local selection unavailable (' + reason + '); serving hybrid rank',
              file=sys.stderr)
    else:
        fallback = 'laya_selector_not_prepared'
    from memvane.learning.api import published_candidate_rows
    try:
        # The same published-row contract the selector input must satisfy.
        published_candidate_rows(pool, names, decision['scopeId'])
    except ValueError:
        trace.note('laya_selector_candidate_invalid')
        print('[memvane] published candidates invalid; no context injected',
              file=sys.stderr)
        return [], 'candidate_invalid', None
    return pool, 'ranked', fallback


def _serve_verified_rows(decision, settings, prompt, rows, *, top_n, title_only, locations,
                         generation, check_sources, still_current, vector_fallback, allow_mixed_generation,
                         trace, own_view=False):
    """Select, verify the final cards' sources and recheck their published view."""
    started = time.monotonic()
    try:
        chosen, reason, fallback = _select_verified_cards(decision, settings, prompt, rows, trace)
    finally:
        trace.fields(selectorMs=round((time.monotonic() - started) * 1000, 3))
    trace.fields(selection=reason, candidates=len(rows), generation=generation)
    from memvane.recall.domain.rules import limit_selected, selection_action
    from memvane.recall.recall_scope import edit_recall
    if reason == 'ranked' and edit_recall() is not None:
        # The ranked edit lane has one slot before source filtering.
        top_n = 1
    chosen, answer_limit = limit_selected(chosen, top_n)
    result_action = selection_action(reason, chosen)
    if reason == 'selected':
        # How far the selector's choice departs from the hybrid rank:
        # the chosen cards that are also among the three best ranked rows.
        ranked = {row['path'] for row in rows[:3]}
        trace.fields(rankedOverlap=sum(1 for row in chosen if row['path'] in ranked))
    if result_action == 'serve':
        chosen = check_sources(chosen)
    if rows:
        started = time.monotonic()
        try:
            refusal = still_current()
        finally:
            trace.fields(stillCurrentMs=round((time.monotonic() - started) * 1000, 3))
        if refusal:
            trace.note('laya_' + refusal)
            trace.final(refusal)
            return RecallAnswer(decision, own_view=own_view)
    # Capture sees the verified pool and what was served: the selector's
    # choice, or the ranked rows when no prepared selector answered.
    capture = (settings, rows[:15], chosen)
    if result_action != 'serve':
        if result_action == 'selected_zero':
            trace.note('laya_selector_selected_zero')
        elif result_action == 'no_candidates':
            # The reason of a recall with no candidate rows; vector fallbacks stay notes.
            trace.final('no_candidates')
        return RecallAnswer(decision, capture=capture, own_view=own_view)
    if not chosen:
        return RecallAnswer(decision, capture=capture, own_view=own_view)
    chosen_paths = {row['path'] for row in chosen}
    return RecallAnswer(
        decision, rows=chosen, limit=answer_limit,
        ranking='laya_selection' if reason == 'selected' else 'hybrid_rrf',
        title_only_paths=title_only.intersection(chosen_paths),
        source_locations={path: spans for path, spans in locations.items()
                          if path in chosen_paths},
        allow_mixed_generation=allow_mixed_generation, selection_fallback=fallback,
        vector_fallback=vector_fallback, capture=capture, own_view=own_view)


SOURCE_EMPTY = 'source_currentness_empty'
SOURCE_BUDGET = 'source_revision_budget'
SOURCE_TOO_LARGE = 'source_revision_too_large'
SOURCE_TOTAL_TOO_LARGE = 'source_revision_total_too_large'
SOURCE_HOOK_DEADLINE = 'source_hook_deadline'
SOURCE_UNVERIFIED = 'source_revision_unverified'
SOURCE_CHANGED = 'source_revision_changed'
_SOURCE_COUNTS = {SOURCE_CHANGED: 'sourceRevisionChanged',
                  'source_revision_absent': 'sourceRevisionAbsent',
                  SOURCE_UNVERIFIED: 'sourceRevisionUnverified',
                  SOURCE_BUDGET: 'sourceRevisionOverBudget',
                  SOURCE_TOO_LARGE: 'sourceRevisionTooLarge',
                  SOURCE_TOTAL_TOO_LARGE: 'sourceRevisionTotalTooLarge',
                  SOURCE_HOOK_DEADLINE: 'sourceRevisionHookDeadline'}
_SOURCE_CHECK_SECONDS = 0.100
_CARD_TURN_SECONDS = 0.010
_READ_BYTES = 8 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


class _Unverified(ValueError):
    pass


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


class _SourceReader:
    def __init__(self, decision, linked, deadline, source_deadline, *, policy=None):
        main = Path(decision['projectRoot'])
        self.root = main if linked is None else Path(linked['worktreeProjectRoot'])
        self.roots = {}
        self.collections = {item['name'] for item in decision['collections']}
        for item in decision['collections']:
            if item.get('role') == 'raw':
                source_root = Path(item['sourceRoot'])
                if source_root == main or main in source_root.parents:
                    self.roots[item['name']] = source_root.relative_to(main)
        self.deadline = min(deadline, source_deadline)
        self.skips = _policy_for_view(decision, linked, self.deadline) if policy is None else policy
        self.deadline_reason = SOURCE_HOOK_DEADLINE if deadline <= source_deadline else SOURCE_BUDGET
        self.remaining_bytes = _READ_BYTES
        self.seen = {}

    def _check_time(self):
        if time.monotonic() >= self.deadline:
            raise _Unverified(self.deadline_reason)

    def _path(self, revision):
        from memvane.settings import api as settings

        path = revision['path']
        if (any(part in ('', '.', '..') for part in path.split('/')) or '\\' in path
                or any(ord(char) < 32 or ord(char) == 127 for char in path)):
            raise _Unverified(SOURCE_UNVERIFIED)
        if settings.excluded_source(path, self.skips, wiki_source=True):
            raise _Unverified(SOURCE_UNVERIFIED)
        path = Path(path)
        name = revision['collection']
        # Renamed legacy collection labels still bind by path, as in card trust.
        roots = (self.roots.get(name),) if name in self.collections else (
            self.roots[key] for key in sorted(self.roots))
        root = next((root for root in roots if root in path.parents), None)
        if root is None:
            raise _Unverified(SOURCE_UNVERIFIED)
        return root, path

    def _charge_size(self, size, expected_size):
        if size != expected_size:
            raise _Unverified(SOURCE_CHANGED)
        if size > _READ_BYTES:
            raise _Unverified(SOURCE_TOO_LARGE)
        if size > self.remaining_bytes:
            raise _Unverified(SOURCE_TOTAL_TOO_LARGE)
        self.remaining_bytes -= size

    def _hash(self, fd, named, expected_size):
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or _signature(before) != _signature(named):
            raise _Unverified(SOURCE_UNVERIFIED)
        size = before.st_size
        self._charge_size(size, expected_size)
        self._check_time()
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            self._check_time()
            data = os.read(fd, min(remaining, _CHUNK_BYTES))
            self._check_time()
            if not data:
                raise _Unverified(SOURCE_UNVERIFIED)
            digest.update(data)
            remaining -= len(data)
        if _signature(os.fstat(fd)) != _signature(before):
            raise _Unverified(SOURCE_UNVERIFIED)
        return digest.hexdigest(), size

    def _open_parent(self, opened, root, path):
        self._check_time()
        parent = os.open('/', _DIRECTORY)
        opened.callback(os.close, parent)
        directories = []
        base = self.root.parts[1:]
        root_depth = len(base) + len(root.parts)
        device = os.fstat(parent).st_dev if root_depth == 0 else None
        for depth, part in enumerate((*base, *path.parts[:-1]), 1):
            self._check_time()
            child = os.open(part, _DIRECTORY, dir_fd=parent)
            opened.callback(os.close, child)
            directories.append((parent, part, child))
            parent = child
            if depth == root_depth:
                device = os.fstat(child).st_dev
            elif depth > root_depth and os.fstat(child).st_dev != device:
                raise _Unverified(SOURCE_UNVERIFIED)
        return parent, directories, device

    def _read(self, root, path, expected_size):
        # Bind every hop, from the filesystem root through the worktree to
        # the source. Recheck names against the opened nodes after hashing.
        with ExitStack() as opened:
            parent, directories, device = self._open_parent(opened, root, path)
            self._check_time()
            name = path.name
            named = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(named.st_mode) or named.st_dev != device:
                raise _Unverified(SOURCE_UNVERIFIED)
            self._check_time()
            fd = os.open(name, _FILE, dir_fd=parent)
            opened.callback(os.close, fd)
            value = self._hash(fd, named, expected_size)
            self._confirm_names(parent, name, named, directories)
            self._check_time()
            return value

    @staticmethod
    def _confirm_names(parent, name, named, directories):
        try:
            if _signature(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _signature(named):
                raise _Unverified(SOURCE_UNVERIFIED)
            for parent, name, child in reversed(directories):
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(os.fstat(child), info):
                    raise _Unverified(SOURCE_UNVERIFIED)
        except FileNotFoundError as exc:
            raise _Unverified(SOURCE_UNVERIFIED) from exc

    def _revision(self, root, path, size, charged):
        key = (root, path)
        value = self.seen.get(key)
        if value is None:
            value = self._read(root, path, size)
            self.seen[key] = value
        elif key not in charged:
            self._charge_size(value[1], size)
        charged.add(key)
        return value

    def check_card(self, revisions):
        """Yield between complete source checks and return the card's outcome."""
        remaining_bytes = _READ_BYTES
        charged = set()
        try:
            self._check_time()
            if not revisions:
                return SOURCE_UNVERIFIED
            for index, revision in enumerate(revisions):
                if index:
                    yield
                self._check_time()
                root, path = self._path(revision)
                size = revision['size']
                # Another card can use this reader while this check is suspended.
                self.remaining_bytes = remaining_bytes
                if self._revision(root, path, size, charged) != (revision['sha256'], size):
                    return SOURCE_CHANGED
                remaining_bytes = self.remaining_bytes
            self._check_time()
        except FileNotFoundError:
            return 'source_revision_absent'
        except _Unverified as exc:
            return str(exc)
        except (OSError, UnicodeError):
            return SOURCE_UNVERIFIED
        return None


def _source_rejections(reader, prepared):
    pending = deque((path, reader.check_card(revisions)) for path, revisions in prepared)
    rejected = {}
    while pending:
        path, check = pending.popleft()
        turn_ends = time.monotonic() + _CARD_TURN_SECONDS
        try:
            next(check)
            while time.monotonic() < turn_ends:
                next(check)
        except StopIteration as finished:
            if finished.value is not None:
                rejected[path] = finished.value
        else:
            pending.append((path, check))
    return rejected


def _published_card_revisions(revisions, published):
    """Use published revisions and carry their original card collection labels."""
    by_revision = {(item['path'], item['sha256'], item['size']): item for item in revisions}
    try:
        selected = [by_revision[key] for key in published]
    except KeyError:
        return []
    if {item['path'] for item in selected} != {item['path'] for item in revisions}:
        return []
    return selected


def _policy_for_view(decision, linked, deadline):
    from memvane.settings.api import SkipPaths

    inherited = (decision.get('recallSettings') or {}).get('skipPaths', ())
    local = (linked.get('worktreeSettings') or {}).get('skipPaths', ()) if linked else ()
    root = linked['worktreeProjectRoot'] if linked else decision['projectRoot']
    return SkipPaths.policy(root, local, inherited=inherited, deadline=deadline, physical=True)


def filter_policy_rows(rows, decision, linked, deadline, *, published, policy=None):
    """Check live path eligibility before handing a card to selection or capture."""
    from memvane.settings.api import excluded_source
    from memvane.wiki.card.api import card_sources_allowed

    if not rows:
        return []
    if policy is None:
        policy = _policy_for_view(decision, linked, deadline)
    if not policy:
        return list(rows)
    return [row for row in rows if time.monotonic() < deadline
            and card_sources_allowed(row['body'], policy, declared_only=True)
            and all(not excluded_source(path, policy, wiki_source=True)
                    for path, *_revision in published.get(row['path'], ()))]


def filter_current_sources(rows, decision, linked, deadline, trace, *, published_revisions=None, policy=None):
    """Return the current cards in order and the rejection reason by card path."""
    started = time.monotonic()
    from memvane.wiki.card.api import card_revisions, card_sources_allowed, normalize_newlines

    reader = _SourceReader(decision, linked, deadline, started + _SOURCE_CHECK_SECONDS, policy=policy)
    prepared = []
    for row in rows:
        path = row['path']
        revisions = (card_revisions(normalize_newlines(row['body']))
                     if time.monotonic() < reader.deadline and
                     card_sources_allowed(row['body'], reader.skips, declared_only=True) else [])
        if published_revisions is not None:
            revisions = _published_card_revisions(revisions, published_revisions.get(path, ()))
        prepared.append((path, revisions))
    rejected = _source_rejections(reader, prepared)
    kept = [row for row in rows if row['path'] not in rejected]
    discarded = {row['path']: rejected[row['path']] for row in rows if row['path'] in rejected}
    counts = {}
    for reason in discarded.values():
        counts[reason] = counts.get(reason, 0) + 1
    for reason in counts:
        trace.note('laya_' + reason)
    trace.fields(sourceCurrentnessMs=round((time.monotonic() - started) * 1000, 3),
                 sourceCurrentnessDropped=len(discarded),
                 **{_SOURCE_COUNTS[reason]: count for reason, count in counts.items()})
    if not kept:
        trace.note('laya_' + SOURCE_EMPTY)
        trace.final(SOURCE_EMPTY)
    return kept, discarded


def _live_reader_record(endpoint, proof, deadline):
    from memvane.journal import api as reader
    from memvane.recall.recall_scope import _proof_still_current
    from memvane.recall.types import HostResponseError

    if time.monotonic() >= deadline:
        return None
    record, _raw, current = reader.recheck_reader(endpoint)
    if time.monotonic() >= deadline:
        return None
    if not _proof_still_current(current, proof):
        raise HostResponseError('selected_proof_changed')
    return record


def recheck_policy(endpoint, proof, result, *, linked, deadline):
    """Check the current settings before passing rows to selection."""
    if linked is not None:
        return recheck_view(endpoint, proof, result, linked=linked, deadline=deadline)
    return SOURCE_HOOK_DEADLINE if _live_reader_record(endpoint, proof, deadline) is None else None


def recheck_view(endpoint, proof, result, *, linked, deadline):
    """The existing head-only check also fences the checkout used for hashing."""
    from memvane.journal import api as reader
    from memvane.store.types import BlobStoreError

    record = _live_reader_record(endpoint, proof, deadline)
    if record is None:
        return SOURCE_HOOK_DEADLINE
    refusal = None
    try:
        with reader.pin_schema3(record, deadline=deadline, linked=linked,
                                pin_view=False) as (_store, handle, head):
            if handle.checkout_digest != result.checkout_digest:
                refusal = 'source_checkout_changed'
            elif head['gen_id'] != result.data_generation:
                refusal = 'source_view_changed'
    except BlobStoreError as exc:
        if time.monotonic() >= deadline:
            return SOURCE_HOOK_DEADLINE
        if exc.reason not in ('checkout_changed', 'view_preparing'):
            raise
        refusal = 'source_checkout_changed'
    return SOURCE_HOOK_DEADLINE if time.monotonic() >= deadline else refusal
