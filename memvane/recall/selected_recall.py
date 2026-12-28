"""Selected view recall: the journal-preferred reader endpoint and its schema3 view.

Recall decides here and returns a plain ``RecallAnswer``; the caller renders
it. Trace fields, notes and final reasons go to the caller's ``RecallTrace``.
"""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import re
import sys
import time

from memvane.recall.types import HostResponseError, MAX_ROWS, RecallAnswer


def _fail(code: str):
    raise HostResponseError(code)


def _search_trace(trace, timings):
    """Keep candidate paths off the bounded recall event; capture retains them."""
    sources = timings.pop('semanticSources', {})
    only = frozenset(timings.pop('semanticOnly', ()))
    # Every candidate's path and cosine: only the injected cards' cosines reach the event (``injectedCosine``).
    cosine = timings.pop('semanticCosine', {})
    if (retry_deadline := timings.pop('lexicalRetryDeadline', None)) is not None:
        trace.note('laya_' + retry_deadline)
    trace.fields(**timings)
    if timings.get('vectorKernelUnavailable'):
        trace.note('laya_vector_kernel_unavailable')
    return sources, (only, cosine), timings.get('sessionExcludedHits', 0)


def _note_semantic_only(trace, result, semantic, answer):
    """What the semantic lane gave the injected cards.

    ``semanticOnlyInjected``: how many of them the lexical lists did not have.
    ``injectedCosine``: each injected card's cosine in injection order (None
    for a card the semantic list did not hold). With ``sessionExcluded`` it
    shows how far down the ranking the session exclusions have pushed.
    """
    only, cosine = semantic
    if result.semantic_status in ('complete', 'partial'):
        trace.fields(semanticOnlyInjected=sum(row['path'] in only for row in answer.rows),
                     injectedCosine=[cosine.get(row['path']) for row in answer.rows])


def _vector_off_fallback(decision, main_proof, vector_off, trace):
    """The vector fallback code of a main-checkout recall with no query vector.

    A prompt recall wakes the off-hook provider owner; an edit recall never
    wakes the provider owner or the sync owner.
    """
    from memvane.recall.recall_scope import _wake_provider, edit_recall
    if edit_recall() is not None:
        return 'selected_edit_recall_' + vector_off[0]
    started = time.monotonic()
    try:
        code = _wake_provider(decision, main_proof)
    finally:
        trace.fields(providerWakeMs=round((time.monotonic() - started) * 1000, 3))
    if code == 'selected_provider_start_failed':
        return code
    return ('selected_provider_resource_deferred'
            if vector_off[0] == 'resource_deferred' else code)


def _view_vector_fallback(status, provider, vector_off, vector_source, degraded, decision, main_proof, trace):
    if status == 'embedding_set_invalid':
        if main_proof is not None:
            try:
                from memvane.diagnostics.api import vector_damage_seen
                from memvane.recall.recall_scope import _recall_sync_wake
                if not vector_damage_seen(decision):
                    _recall_sync_wake(decision['projectRoot'])
            except Exception:
                pass
        return 'selected_embedding_set_invalid'
    if provider is None:
        return 'selected_' + vector_off[0]
    if vector_off and degraded:
        return 'selected_reader_endpoint_' + vector_off[0]
    if vector_off:
        return _vector_off_fallback(decision, main_proof, vector_off, trace)
    if vector_source() is not None and status == 'lexical_only':
        return 'selected_view_vectors_pending'
    return None


def _make_vector_source(stack, endpoint, decision, provider, vector_off, prompt, deadline, trace):
    """Build a memoized lazy query-vector supplier for schema3 recall."""
    from memvane.recall import api as dispatch
    from memvane.resident.api import admit_query
    state = {'called': False, 'vector': None}

    def vector_source():
        if state['called']:
            return state['vector']
        state['called'] = True
        if provider is None or vector_off:
            return None
        try:
            admit_query()
        except Exception:
            vector_off.append('resource_deferred')
            return None
        started, chunks = time.monotonic(), {}
        try:
            state['vector'] = stack.enter_context(dispatch.approved_query_vector(
                authority=endpoint, snapshot=None, decision=decision, provider=provider,
                prompt=prompt, deadline=deadline, info=chunks))
        finally:
            trace.fields(queryEmbeddingMs=round((time.monotonic() - started) * 1000, 3), **chunks)
        if state['vector'] is None and not vector_off:
            vector_off.append('provider_unavailable')
        return state['vector']

    return vector_source


def serve_schema3_recall(*, endpoint, proof, decision, project, prompt, deadline, main_proof,
                         trace, linked=None):
    """Search the journal-selected schema3 view and verify the final cards' raw sources.

    ``approved_query_vector`` binds a warm provider's query vector to this endpoint.

    ``linked`` reads the linked worktree's own view. A view with no
    published head yet (a first-seen worktree or branch) answers with no
    context and ``view_preparing``; a checkout that keeps changing under the
    read answers with no context and ``checkout_changed``. Neither falls
    back to another view.
    """
    from memvane.settings import api as config
    from memvane.recall import api as dispatch
    from memvane.kernel.errors import IndexContractError
    from memvane.provider.api import reviewed_provider
    from memvane.recall.recall_scope import (
        _recall_epoch, _recall_open, _recall_sync_wake, edit_recall)
    from memvane.recall.verified_rows import _serve_verified_rows
    degraded = main_proof is None
    _recall_epoch(proof)
    trace.fields(store_format='schema3', reader_endpoint=endpoint.endpoint_id)
    if degraded:
        trace.fields(degraded='worktree' if linked is not None else 'reader_endpoint')
    own_view = linked is not None and _recall_open()
    settings = config.load_project_config(decision['projectRoot'])
    selected_settings = decision['recallSettings']
    if any(settings.get(key) != value for key, value in selected_settings.items()):
        _fail('selected_recall_settings_changed')
    top_n = selected_settings.get('topN')
    patterns = selected_settings.get('lexicalPatterns')
    if (type(top_n) is not int or not 1 <= top_n <= MAX_ROWS
            or patterns not in ([], ['ep'])):
        _fail('selected_recall_settings_unsupported')
    manifest = proof.get('providerManifest')
    if not isinstance(manifest, dict):
        _fail('vector_provider_missing')
    vector_off: list[str] = []
    if proof.get('providerAvailable') is False:
        provider = None
        vector_off.append('provider_artifact_changed')
    else:
        try:
            provider = reviewed_provider(manifest)
        except IndexContractError as exc:
            provider = None
            vector_off.append('provider_manifest_' + (str(exc) if re.fullmatch(
                r'[a-z0-9_]{1,60}', str(exc)) else 'invalid'))
    with ExitStack() as stack:
        vector_source = _make_vector_source(
            stack, endpoint, decision, provider, vector_off, prompt, deadline, trace)
        for attempt in range(2):
            try:
                timings = {}
                try:
                    result = dispatch.query_endpoint(
                        endpoint, checkout=project, prompt=prompt, query_vector=None,
                        deadline=deadline, snapshot=None, decision=decision, provider=provider,
                        authority=endpoint, linked=linked, timings=timings,
                        vector_source=vector_source)
                except Exception as exc:
                    if getattr(exc, 'reason', None) == 'checkout_changed' and not attempt and time.monotonic() < deadline:
                        timings.pop('lexicalRetryDeadline', None)
                        continue
                    raise
                finally:
                    semantic_sources, semantic_only, excluded_hits = _search_trace(trace, timings)
                break
            except Exception as exc:
                # Design 5.1/5.2: a cold view, or a checkout that moved twice
                # under the read, answers with no context and no other view.
                # (The view store's error carries ``reason``; this module
                # reaches the candidate store only through the reader adapter.)
                reason = getattr(exc, 'reason', None)
                if reason not in ('view_preparing', 'checkout_changed'):
                    raise
                if reason == 'view_preparing':
                    # The sync pass that prepares this view is asked for; it
                    # publishes the view's first generation only when complete.
                    if main_proof is not None:
                        try:
                            _recall_sync_wake(decision['projectRoot'])
                        except Exception:
                            pass
                    trace.note('laya_view_preparing')
                trace.final(reason)
                print(f'[memvane] {reason}; no context from this checkout\'s view yet',
                      file=sys.stderr)
                return RecallAnswer(decision, own_view=own_view)
    trace.fields(semantic=result.semantic_status)
    if result.semantic_status == 'skipped':
        trace.fields(candidates=0, generation=result.data_generation)
        trace.final('search_not_needed')
        return RecallAnswer(decision, own_view=own_view)
    from memvane.recall.verified_rows import (
        SOURCE_HOOK_DEADLINE, _policy_for_view, filter_current_sources, filter_policy_rows,
        recheck_policy, recheck_view,
    )

    def still_current():
        return recheck_view(endpoint, proof, result, linked=linked, deadline=deadline)

    # An edit after the store read can invalidate the selection input itself.
    if result.rows and (refusal := recheck_policy(endpoint, proof, result, linked=linked, deadline=deadline)):
        trace.note('laya_' + refusal)
        trace.final(refusal)
        return RecallAnswer(decision, own_view=own_view)
    vector_fallback = _view_vector_fallback(result.semantic_status, provider, vector_off, vector_source,
                                            degraded, decision, main_proof, trace)
    if vector_fallback is not None:
        trace.note('laya_vector_' + vector_fallback)
        print(f'[memvane] {vector_fallback}; serving lexical results', file=sys.stderr)

    if not result.rows and excluded_hits:
        # Every candidate is a card this session already holds: nothing is injected again.
        trace.fields(selection='no_candidates', candidates=0, generation=result.data_generation)
        trace.final('no_candidates_after_exclusion')
        return RecallAnswer(decision, own_view=own_view)

    policy = _policy_for_view(decision, linked, deadline) if result.rows else ()

    def check_sources(chosen):
        kept, discarded = filter_current_sources(chosen, decision, linked, deadline, trace,
                                                 published_revisions=result.source_revisions or {},
                                                 policy=policy)
        if discarded and edit_recall() is not None:
            trace.fields(sourceRejectedCards=[{'path': row['path'], 'sha': row['hash']}
                                              for row in chosen if row['path'] in discarded])
        return kept

    rows = filter_policy_rows(result.rows, decision, linked, deadline,
                              published=result.source_revisions or {}, policy=policy)
    if result.rows and time.monotonic() >= deadline:
        trace.note('laya_' + SOURCE_HOOK_DEADLINE)
        trace.final(SOURCE_HOOK_DEADLINE)
        return RecallAnswer(decision, own_view=own_view)
    answer = _serve_verified_rows(
        decision, settings, prompt, rows, top_n=top_n,
        title_only=result.title_only, locations=dict(result.source_locations),
        generation=result.data_generation, check_sources=check_sources, still_current=still_current,
        vector_fallback=vector_fallback, allow_mixed_generation=False, trace=trace,
        own_view=own_view)
    if answer.capture is not None:
        answer.capture_sources = {row['path']: semantic_sources[row['path']] for row in rows
                                  if row['path'] in semantic_sources}
    _note_semantic_only(trace, result, semantic_only, answer)
    return answer


_RESETTLE_PENDING = 'reader_settings_resealing'

def _settings_resettle_pending(decision, project, root) -> bool:
    try:
        from memvane.journal import api as reader
        return (decision.get('state') == 'candidate' and
                reader.settings_resettle_pending(Path(decision['journalPath']).parent, project, root))
    except Exception:
        return False


def _resealing_answer(decision, main_proof, trace):
    from memvane.recall.recall_scope import _recall_sync_wake

    if main_proof is not None:
        try:
            _recall_sync_wake(decision['projectRoot'])
        except Exception:
            pass
    trace.note('laya_' + _RESETTLE_PENDING)
    trace.final(_RESETTLE_PENDING)
    print(f'[memvane] {_RESETTLE_PENDING}; no context until the index applies '
          'the new recall settings', file=sys.stderr)
    return RecallAnswer(decision)

def serve_endpoint_recall(host: str, payload: dict, *, cwd: str, trace, route_decision=None,
                          main_proof=None, linked=None) -> RecallAnswer:
    """Serve the journal-preferred reader endpoint (``_serve_endpoint_recall``).

    A writer killed mid-commit leaves a hot rollback journal. Route
    classification, which runs before the recall, rolls it back when it reads
    the store identity. The recall itself writes nothing: a hot journal it
    still meets refuses as ``reader_store_recovery_pending``, and the main
    checkout's recall then offers its sync wake, whose owner pass recovers it.
    """
    from memvane.recall.recall_scope import _recall_sync_wake
    try:
        return _serve_endpoint_recall(host, payload, cwd=cwd, trace=trace,
                                      route_decision=route_decision, main_proof=main_proof,
                                      linked=linked)
    except Exception as exc:
        if (route_decision is not None and str(exc) in (
                'host_decision_changed', 'reader_endpoint_changed', 'reader_selection_changed',
                'selected_proof_changed') and _settings_resettle_pending(
                    route_decision, Path(route_decision['projectRoot']), Path(__file__).resolve().parents[2])):
            return _resealing_answer(route_decision, main_proof, trace)
        if str(exc) == 'reader_store_recovery_pending' and main_proof is not None:
            try:
                _recall_sync_wake(route_decision['projectRoot'])
            except Exception:
                pass  # The refusal stands; a later wake still recovers it.
        raise

def _serve_endpoint_recall(host: str, payload: dict, *, cwd: str, trace, route_decision=None,
                           main_proof=None, linked=None) -> RecallAnswer:
    """Serve the journal-preferred reader endpoint.

    ``main_proof`` is the selected route proof. ``linked`` reads only the
    linked worktree view.
    """
    if main_proof is not None and route_decision is None:
        _fail('reader_selection_unproved')
    if host not in ('claude','codex','hermes') or not isinstance(payload,dict):
        _fail('invalid_hook_payload')
    requested = payload.get('cwd',cwd)
    prompt = payload.get('prompt')
    if (not isinstance(requested,str) or not Path(requested).is_absolute() or
            not isinstance(prompt,str) or not prompt.strip()):
        _fail('invalid_query_prompt')
    requested = Path(requested).resolve(strict=True)
    if not isinstance(route_decision, dict) or route_decision.get('state') != 'candidate':
        _fail('reader_selection_unproved')
    project = Path(route_decision['projectRoot'])
    if (project.resolve(strict=True) != project or
            (requested != project and project not in requested.parents)):
        _fail('reader_selection_unproved')
    from memvane.kernel import hook_budget
    from memvane.journal import api as lease
    from memvane.journal import api as reader
    deadline = time.monotonic() + hook_budget.remaining()
    from memvane.recall.recall_scope import edit_recall
    edit = edit_recall()
    if edit is not None:
        deadline = min(deadline, edit['deadline'])
    root = Path(__file__).resolve().parents[2]
    with ExitStack() as stack:
        for attempt in range(2):
            try:
                endpoint = stack.enter_context(lease.resolve_endpoint(project,action='recall',host_root=root))
                break
            except ValueError as exc:
                from memvane.recall.domain.rules import reader_reseal_candidate
                if (reader_reseal_candidate(str(exc), route_decision is not None) and
                        _settings_resettle_pending(route_decision, project, root)):
                    # Only the project's recall settings moved (skipPaths and
                    # the like): the sync owner re-seals the schema3 reader.
                    # Until then this recall answers without context, never
                    # from the stale record and never as an error.
                    return _resealing_answer(route_decision, main_proof, trace)
                if (attempt or str(exc) != 'reader_selection_changed'
                        or time.monotonic() >= deadline):
                    raise
        _record,_att,proof = reader.recheck_reader(endpoint)
        decision = proof.get('readerDecision')
        if not isinstance(decision, dict) or decision != route_decision:
            _fail('reader_selection_unproved')
        return serve_schema3_recall(endpoint=endpoint, proof=proof, decision=decision,
                                    project=project, prompt=prompt, deadline=deadline,
                                    main_proof=main_proof, trace=trace, linked=linked)
