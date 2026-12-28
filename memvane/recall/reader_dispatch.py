"""Internal read-only adapter for the selected view."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from contextvars import ContextVar
import math
from pathlib import Path
import time

from memvane.journal import api as journal
from memvane.recall.types import HostResponseError, ReaderResult

_approved_vectors=ContextVar('schema3_approved_vectors',default=())
_PROVIDER_ERRORS=frozenset(('provider_unavailable','provider_identity_mismatch','provider_result_invalid',
    'provider_socket_invalid','provider_socket_changed','provider_text_invalid','provider_timeout_invalid',
    'provider_manifest_invalid','provider_closure_unapproved','provider_recipe_invalid','provider_recipe_mismatch',
    'provider_artifact_path_invalid','provider_artifact_missing','provider_artifact_changed',
    'provider_artifact_hash_mismatch','provider_model_not_gguf','vector_profile_mismatch'))


def _session_excluded(name):
    """This view's pairs of the cards the session already holds, or None.

    They leave both lanes; the next ranks fill their places.
    """
    from memvane.recall.recall_scope import session_exclusions
    return [[path[len(name)+1:],sha] for path,sha in session_exclusions() if path.startswith(name+'/')] or None


def _fused_sources(lexical, nearest, timings, emptied=None, stages=None):
    from memvane.recall.domain.rules import _fuse_verified_lists
    if stages is not None and emptied is not None:
        # The dry run's stage lists: exactly what this fusion reads.
        stages.update(queries=list(emptied[2]), lexical=[list(lane) for lane in lexical],
                      semantic=None if nearest is None else list(nearest), status=emptied[4])
    if (emptied is not None and emptied[3] and timings is not None and not any(lexical) and not nearest
            and 'sessionExcludedHits' not in timings):
        store, pin, queries, excluded, status, deadline = emptied
        timings['sessionExcludedHits'] = _excluded_hits(store, pin, queries, excluded, status, timings, deadline)
    lists = lexical + ([] if nearest is None else [nearest])
    rows = _fuse_verified_lists(lists, max_rows=15) if any(lists) else []
    if timings is not None:
        semantic = {row['path'] for row in nearest or []}
        timings['semanticOnly'] = sorted(semantic - {row['path'] for lane in lexical for row in lane})
        timings['semanticCosine'] = {row['path']: round(row['score'], 4) for row in nearest or []}
        timings['semanticSources'] = {row['path']: timings.get('vectorSource', 'python')
                                     if row['path'] in semantic else 'lexical' for row in rows}
    return rows


def _semantic_error_status(exc, timings=None):
    from memvane.store.types import DEFERRED
    reason = getattr(exc, 'reason', str(exc))
    if reason in ('embedding_set_invalid', 'embedding_values_invalid', 'embedding_set_missing',
                  'embedding_input_mismatch', 'embedding_dimension_mismatch',
                  'embedding_sequence_invalid', 'vector_rows_mismatch'):
        if timings is not None:
            timings['semanticReason'] = reason
        return 'embedding_set_invalid'
    if reason in ('fts_deadline_exceeded', 'reader_snapshot_deadline'):
        return DEFERRED['vector_deadline_exceeded']
    if reason not in DEFERRED:
        raise exc
    return DEFERRED[reason]




def _approved_profile_matches(candidate, proof):
    """Compare profile facts; this check alone grants no caller authority."""
    if not isinstance(candidate,dict) or not isinstance(proof,dict) or proof.get('productRouteAllowed') is not True:
        return False
    from memvane.store.api import profile as validate_profile
    try:
        validate_profile(candidate)
    except (TypeError, ValueError):
        return False
    profile=proof.get('vectorProfile');manifest=proof.get('providerManifest')
    if not isinstance(profile,dict) or not isinstance(manifest,dict):
        return False
    return (candidate.get('model_id') == profile.get('modelId')
            and candidate.get('embedding_fingerprint') == profile.get('embeddingFingerprint')
            and candidate.get('dimension') == profile.get('dimension')
            and candidate.get('metric') == profile.get('metric')
            and candidate.get('model_sha') == manifest.get('modelSha256')
            and isinstance(candidate.get('model_sha'),str))


def _persisted_schema3(endpoint):
    return journal.persisted_schema3(endpoint)


def _vector_proof(authority,snapshot,decision,provider,deadline):
    from memvane.provider.api import is_reviewed_provider
    if (type(deadline) not in (int, float) or not math.isfinite(deadline)
            or time.monotonic() >= deadline or not _persisted_schema3(authority)
            or not is_reviewed_provider(provider) or snapshot is not None):
        raise ValueError('reader_vector_caller_unproved')
    journal.bind_schema3(authority)
    selected=journal.reader_selection(authority)
    if selected is None or selected.preferred_endpoint!=authority.endpoint_id:
        raise ValueError('reader_vector_caller_unproved')
    _record,_raw,proof=journal.recheck_reader(authority)
    if (proof.get('productRouteAllowed') is not True or not isinstance(decision,dict)
            or proof.get('vectorProfile')!=decision.get('vectorProfile')
            or provider.manifest!=proof.get('providerManifest')):
        raise ValueError('reader_vector_caller_unproved')
    profile=proof['vectorProfile']
    fields={'profileId':'profile_id','modelId':'model_id','embeddingFingerprint':'embedding_fingerprint',
            'dimension':'dimension','metric':'metric'}
    if any(profile.get(public)!=provider.profile.get(internal) for public,internal in fields.items()):
        raise ValueError('reader_vector_caller_unproved')
    return proof


def _provider_vector(provider,prompt,budget,chunks=True):
    """``(vectors, requested)`` from the existing provider, asked in this process with an absolute bound.

    A long prompt comes back as up to four window vectors (``provider.api.query_vectors``).
    """
    from memvane.kernel.errors import IndexContractError
    from memvane.provider.api import query_vectors
    try:
        vectors,requested=query_vectors(provider,prompt,budget,chunks=bool(chunks),allowed=_PROVIDER_ERRORS)
    except IndexContractError:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever the round trip raised, the recall goes on without a vector
        raise IndexContractError('provider_process_failed') from exc
    if (type(vectors) is not list or not 1<=len(vectors)<=4 or type(requested) is not int
            or not len(vectors)<=requested<=64):
        raise IndexContractError('provider_result_invalid')
    return vectors,requested


def _vector_key(vector):
    """One query vector or a list of them as a tuple of tuples."""
    several=type(vector) in (list,tuple) and vector and type(vector[0]) in (list,tuple)
    return tuple(tuple(item) for item in (vector if several else [vector]))


@contextmanager
def approved_query_vector(*,authority,snapshot,decision,provider,prompt,deadline,info=None):
    """Bind one provider result to the live v6 snapshot and calling context.

    Yields one query vector, or a list of them for a prompt asked as windows.
    ``info`` receives ``queryChunks`` (vectors answered) and ``queryChunksRequested``,
    and ``queryInstructionFree`` when a prompt recall embedded its prompt without its
    answer-format or tool instruction sentences (``keywords.semantic_query_text``).
    """
    from memvane.store.api import query_values
    from memvane.kernel.errors import IndexContractError
    proof=_vector_proof(authority,snapshot,decision,provider,deadline)
    remaining=min(2,deadline-time.monotonic())
    if remaining<=0:raise ValueError('reader_snapshot_deadline')
    try:
        # An edit recall asks its query whole, as before: its pool is a learning case.
        from memvane.recall.recall_scope import edit_recall
        prompt_lane=edit_recall() is None
        text=prompt
        if prompt_lane:
            from memvane.recall.keywords import semantic_query_text
            text=semantic_query_text(prompt)
            if text!=prompt and info is not None:
                info['queryInstructionFree']=True
        vectors,requested=_provider_vector(provider,text,remaining,chunks=prompt_lane)
    except IndexContractError as exc:
        # ``provider_process_failed``: whatever else the round trip raised. The recall goes on without a vector.
        from memvane.provider.types import QUERY_IDENTITY_ERRORS
        if str(exc) in QUERY_IDENTITY_ERRORS:
            raise HostResponseError('selected_provider_identity_transition') from exc
        if str(exc) not in ('provider_unavailable','provider_process_failed',
                            'provider_result_invalid','provider_socket_invalid'):
            raise
        if _vector_proof(authority,snapshot,decision,provider,deadline)!=proof:
            raise ValueError('reader_vector_caller_unproved')
        yield None
        return
    for vector in vectors:
        query_values(vector)
    if info is not None:
        info.update(queryChunks=len(vectors),queryChunksRequested=requested)
    vector=vectors[0] if len(vectors)==1 else [list(item) for item in vectors]
    if _vector_proof(authority,snapshot,decision,provider,deadline)!=proof:
        raise ValueError('reader_vector_caller_unproved')
    active=[True]
    entry=(authority,snapshot,copy.deepcopy(decision),provider,prompt,_vector_key(vector),deadline,copy.deepcopy(proof),active)
    token=_approved_vectors.set((*_approved_vectors.get(),entry))
    try:
        yield list(vector)
    finally:
        active[0]=False
        _approved_vectors.reset(token)


def query_endpoint(endpoint, *, checkout, prompt, query_vector=None, deadline,
                   snapshot=None, decision=None, provider=None, authority=None, linked=None, timings=None,
                   stages=None, vector_source=None, search_need=None):
    """Read the journal-selected view for this checkout.

    ``stages`` (the dry run's) receives the lists the fusion read: ``queries``,
    ``lexical`` (FTS rows with their bm25 ``score``), ``semantic`` (rows with
    their cosine ``score``, or None) and ``status``. The served rows are the same.
    """
    if not _persisted_schema3(endpoint):
        raise ValueError('reader_endpoint_not_issued')
    return _query_persisted_schema3(endpoint, checkout=checkout, prompt=prompt,
        query_vector=query_vector, deadline=deadline, snapshot=snapshot,
        decision=decision, provider=provider, authority=authority, linked=linked, timings=timings,
        stages=stages, vector_source=vector_source, search_need=search_need)


def auxiliary_wiki_row(path: str, body: str, wiki_roots) -> bool:
    """Search-time filter: every wiki-root meta page, whatever it holds.

    A nested ``log.md``/``index.md``/``SCHEMA.md`` is an ordinary wiki card.
    ``body`` is unused; the index stage alone keeps its header test (a root
    ``log.md`` without the generated header stays indexed, so the generation
    digest does not change).
    """
    from memvane.settings.api import is_wiki_meta_page
    if len(wiki_roots) != 1:
        return False
    name = next(iter(wiki_roots))
    return path.startswith(name + '/') and is_wiki_meta_page(path[len(name) + 1:])


_DEADLINE_REASONS = ('reader_snapshot_deadline', 'vector_deadline_exceeded', 'fts_deadline_exceeded')


def _card_source_evidence(store, pin, rows, name, status, deadline):
    from memvane.store.types import BlobStoreError
    remaining = deadline - time.monotonic()
    if remaining <= 0 and status.startswith('deferred_'):
        return {}, {}
    if remaining <= 0:
        raise ValueError('reader_snapshot_deadline')
    try:
        return store.card_locations(pin, [row['path'][len(name)+1:] for row in rows],
                                    deadline_seconds=min(30, remaining), include_revisions=True)
    except (BlobStoreError, ValueError) as exc:
        reason = getattr(exc, 'reason', str(exc))
        if not status.startswith('deferred_') or time.monotonic() < deadline or reason not in _DEADLINE_REASONS:
            raise
        return {}, {}


def _reader_remaining(deadline):
    remaining = min(30, deadline - time.monotonic())
    if remaining <= 0:
        raise ValueError('reader_snapshot_deadline')
    return remaining


NEED_SWITCH = 'MEMVANE_NEED_SIGNALS'
# The exact semantic search of one recall (prompt or edit) ends after this long, or
# earlier when the recall has less time left; an unfinished one serves lexical rows.
SEMANTIC_DEADLINE_SECONDS = 2.0
NEED_ATOMS = 8
NEED_BUDGET_SECONDS = .15
NEED_READER_RESERVE_SECONDS = 2.0


def _need_signals_on():
    """Prompt recall only, unless ``MEMVANE_NEED_SIGNALS=off`` (read by this hook process)."""
    import os
    from memvane.recall import recall_scope
    return (recall_scope.edit_recall() is None
            and os.environ.get(NEED_SWITCH, '').strip().lower() != 'off')


def _need_signals(store, pin, queries, timings, deadline, limit, wiki_roots=()):
    """Search-need judge signals (design §N stage 1 input); recorded, never decided on.

    Each distinct atom of the conjunctive queries (at most ``NEED_ATOMS``) is
    counted alone on the same pin in one count-only read (``probe_terms``: no
    card body), without the wiki-root meta pages the lexical lane drops
    (``auxiliary_wiki_row``: one wiki root). ``needAtomsRare`` counts atoms with fewer hits than
    ``limit`` (rare terms) and ``needRareTopScore`` is the best (lowest) bm25
    among them. The read gets ``NEED_BUDGET_SECONDS``, less when the reader
    would be left with under ``NEED_READER_RESERVE_SECONDS``; atoms it did not
    reach, or a failure, set ``needProbeTruncated``. A probe failure is
    swallowed: recall rows, order and injection never depend on it. No term
    text is recorded.
    """
    started = time.monotonic()
    probed = hit = rare = 0
    top = None
    truncated = False
    try:
        atoms = list(dict.fromkeys(atom for query in queries for atom in query.split(' AND ') if atom))
        atoms = atoms[:NEED_ATOMS]
        left = min(NEED_BUDGET_SECONDS, deadline - time.monotonic() - NEED_READER_RESERVE_SECONDS)
        if atoms and left <= 0:
            truncated = True
        elif atoms:
            from memvane.settings.types import WIKI_META_PAGES
            answers = store.probe_terms(pin, atoms, limit, deadline_seconds=left,
                                        excluded_paths=list(WIKI_META_PAGES) if len(wiki_roots) == 1 else None)
            truncated = len(answers) < len(atoms)
            for count, score in answers:
                probed += 1
                hit += bool(count)
                if 0 < count < limit:
                    rare += 1
                    if (type(score) in (int, float) and math.isfinite(score)
                            and (top is None or score < top)):
                        top = score
    except Exception:
        truncated = True
    # Diagnostic only, never checked: probe failure never affects recall.
    timings.update(needAtoms=probed, needAtomsHit=hit, needAtomsRare=rare,
                   needRareTopScore=None if top is None else round(float(top), 6),
                   needProbeMs=round((time.monotonic() - started) * 1000, 3),
                   needProbeTruncated=truncated)


def _lexical_signals(timings, queries, lexical):
    """Shadow signals of the search-need judge (design §N stage 0); counts only.

    The conjunctive lexical lists before any single-term retry: how many
    queries ran, how many distinct cards they hit and the best list score
    (the lowest bm25). Nothing decides on them in this release.
    """
    try:
        paths = {row['path'] for lane in lexical for row in lane}
        scores = [row['score'] for lane in lexical for row in lane
                  if type(row['score']) in (int, float) and math.isfinite(row['score'])]
        timings['lexicalQueries'] = len(queries)
        timings['lexicalHits'] = len(paths)
        timings['lexicalTopScore'] = round(float(min(scores)), 6) if scores else None
    except Exception:
        pass


def _atom_fallback(store, pin, queries, lexical, shaped, excluded, query_vector, timings, deadline):
    """Retry empty conjunctive lists when the caller permits a lexical retry by passing no query vector.

    ``query_vector`` is None without a query vector (a cold provider), and for
    the retry of ``_unsearched_fallback``.

    A query the session exclusions emptied is not widened: its answer is the
    cards the session already holds, and a card matching one term only is not
    what was asked for. The count of those cards is kept for the empty reason.
    """
    from memvane.recall.types import HYBRID_LIST_LIMIT
    if query_vector is not None or any(lexical):
        return lexical
    if excluded:
        hits = _excluded_hits(store, pin, queries, excluded, 'provider_absent', {}, deadline)
        if hits:
            if timings is not None:
                timings['sessionExcludedHits'] = hits
            return lexical
    atoms = list(dict.fromkeys(atom for query in queries for atom in query.split(' AND ') if atom))[:3]
    if len(atoms) > 1:
        return [shaped(store.search(pin, atom, HYBRID_LIST_LIMIT, deadline_seconds=_reader_remaining(deadline),
                                    excluded_cards=excluded)) for atom in atoms]
    return lexical


def _unsearched_fallback(store, pin, queries, lexical, shaped, excluded, query_vector, status, timings, deadline):
    """``_atom_fallback`` for a query vector whose semantic search did not run or was deferred.

    ``status`` is ``lexical_only`` or a ``deferred_*`` status; a completed or
    partial search or an invalid embedding set keeps the lexical lists. A spent deadline skips the retry,
    and a retry that hits a search deadline keeps the empty lists. If the
    hook deadline expires, the caller serves an empty result for
    any ``deferred_*`` status and refuses ``lexical_only`` with ``reader_snapshot_deadline``.
    """
    from memvane.store.types import BlobStoreError
    if (query_vector is None or not status.startswith(('lexical_only', 'deferred_'))
            or time.monotonic() >= deadline):
        return lexical
    try:
        return _atom_fallback(store, pin, queries, lexical, shaped, excluded, None, timings, deadline)
    except (BlobStoreError, ValueError) as exc:
        reason = getattr(exc, 'reason', str(exc))
        if reason not in _DEADLINE_REASONS:
            raise
        if timings is not None:
            timings['lexicalRetryDeadline'] = reason
        return lexical


def _excluded_hits(store, pin, queries, excluded, status, timings, deadline):
    """How many candidates of an empty recall the session exclusions removed.

    Asked only when both lanes came back empty: the lexical queries once more
    without the exclusions (their rows that are excluded pairs), plus the
    eligible cards the exact filter dropped when the semantic search completed
    (an exact lane has no score floor, so its empty list is all exclusions).
    """
    from memvane.recall.types import HYBRID_LIST_LIMIT
    from memvane.store.types import BlobStoreError
    pairs, hits = {(path, sha) for path, sha in excluded}, 0
    try:
        for query in queries:
            hits += sum((row['path'], row['blob_sha']) in pairs for row in store.search(
                pin, query, HYBRID_LIST_LIMIT, deadline_seconds=_reader_remaining(deadline)))
    except (BlobStoreError, ValueError):
        pass  # A count that could not be read leaves the recall's own empty reason.
    return hits + (timings.get('vectorExcluded', 0) if status in ('complete', 'partial') else 0)


def _proved_search_spec(store, record, vector, proof, *, partial):
    """Resolve the pinned or partial spec under the query provider's active proof."""
    from memvane.store import api as store_api
    if partial:
        vector = store_api.provider_spec(proof['providerManifest'], proof['vectorProfile'])
        if (vector is not None and record.get('vector_profile') is not None
                and (vector['profile_id'], vector['recipe_id']) != (record['vector_profile'], record['vector_recipe'])):
            raise ValueError('reader_vector_caller_unproved')
    elif not _approved_profile_matches(store_api.vector_profile(store, vector['profile_id'], session=False), proof):
        raise ValueError('reader_vector_caller_unproved')
    return vector


def _validate_approved_vector(query_vector, *, authority, endpoint, decision, provider, prompt, deadline):
    """Validate an approved query vector against the caller's authority and deadline."""
    from memvane.store.api import query_values
    key = _vector_key(query_vector)
    for item in key:
        query_values(item)
    now = time.monotonic()
    valid = [
        entry for entry in _approved_vectors.get()
        if entry[0] is authority and authority is endpoint and entry[1] is None
        and entry[2] == decision and entry[3] is provider and entry[4] == prompt
        and entry[5] == key and entry[8][0] and now < entry[6]
    ]
    if not valid:
        raise ValueError('reader_vector_caller_unproved')
    entry = valid[-1]
    return entry, min(deadline, entry[6])


def _resolve_search_vector(store, record, pin, partial, query_vector, vector_source, *,
                           authority, endpoint, decision, provider, prompt, deadline):
    """Lazily obtain and validate the query vector and proved search spec."""
    from memvane.store import api as store_api
    qv = query_vector
    if qv is None and vector_source is not None:
        qv = vector_source()
    vector = store_api.pinned_vector(store, pin)
    if qv is None:
        return None, vector, None, deadline
    valid_entry, deadline = _validate_approved_vector(
        qv, authority=authority, endpoint=endpoint, decision=decision,
        provider=provider, prompt=prompt, deadline=deadline)
    proof = _vector_proof(authority, None, decision, provider, deadline)
    if proof != valid_entry[7]:
        raise ValueError('reader_vector_caller_unproved')
    vector = _proved_search_spec(store, record, vector, proof, partial=partial)
    return qv, vector, proof, deadline


def _judge_signals(prompt, built, queries, sig):
    """Assemble pure search-need judge input without prompt or term text."""
    return {
        'signals_off': False,
        'probe_truncated': bool(sig.get('needProbeTruncated')),
        'probe_failed': bool(sig.get('needProbeTruncated')),
        'atoms': sig.get('needAtoms'),
        'rare': sig.get('needAtomsRare'),
        'terms': len(built['lexicalTerms']),
        'prompt_chars': len(prompt),
        'query_count': len(queries),
        'keyword_span': built['keywordSpan'],
        'identifiers': built['identifiers'],
        'ep_terms': built['epTerms'],
    }


def _dry_run_search_need(judge, build_lexical_terms, store, pin, prompt, patterns, queries,
                         timings, stages, deadline, limit, roots, search_need):
    """Evaluate search-need for dry_run_recall without touching env or MEMVANE_NEED_SIGNALS."""
    sig = {}
    _need_signals(store, pin, queries, sig, deadline, limit, roots)
    if timings is not None:
        timings.update(sig)
    built = build_lexical_terms(prompt, list(patterns))
    decision, rule = judge.decide(_judge_signals(prompt, built, queries, sig), search_need)
    if stages is not None:
        stages['searchNeed'] = judge.dry_run_payload(
            search_need,
            decision,
            rule,
            terms=len(built['lexicalTerms']),
            span=built['keywordSpan'],
            atoms=sig.get('needAtoms', 0),
            hit=sig.get('needAtomsHit', 0),
            rare=sig.get('needAtomsRare', 0),
            truncated=bool(sig.get('needProbeTruncated')),
            probe_ms=sig.get('needProbeMs'),
        )
    return decision


def _live_search_need(judge, build_lexical_terms, store, pin, prompt, patterns, queries,
                      timings, deadline, limit, roots):
    """Evaluate search-need for live prompt recall and record need* fields in timings."""
    from memvane.recall import user_settings
    mode = user_settings.effective_mode()
    timings['needMode'] = mode
    signals_on = _need_signals_on()
    if signals_on:
        _need_signals(store, pin, queries, timings, deadline, limit, roots)
    if mode == 'off':
        return None
    if not signals_on:
        timings['needDecision'] = 'unavailable'
        timings['needRule'] = 'p1_signals_off'
        return 'unavailable'
    built = build_lexical_terms(prompt, list(patterns))
    decision, rule = judge.decide(_judge_signals(prompt, built, queries, timings), mode)
    timings.update(
        needDecision=decision,
        needRule=rule,
        needTerms=len(built['lexicalTerms']),
        needSpan=built['keywordSpan'],
    )
    return decision


def _evaluate_search_need(store, pin, prompt, patterns, queries, timings, stages,
                          deadline, limit, roots, search_need):
    """Run Phase 1 search-need judge for live prompt recall or dry-run modes."""
    from memvane.recall.domain import search_need as judge
    from memvane.recall.keywords import build_lexical_terms
    from memvane.recall.recall_scope import edit_recall
    if edit_recall() is not None:
        return None
    if search_need in judge.DRY_RUN_MODES:
        return _dry_run_search_need(
            judge, build_lexical_terms, store, pin, prompt, patterns, queries,
            timings, stages, deadline, limit, roots, search_need)
    if timings is not None:
        return _live_search_need(
            judge, build_lexical_terms, store, pin, prompt, patterns, queries,
            timings, deadline, limit, roots)
    return None


def _resolve_wiki_name(store, handle, record, linked, deadline):
    """Resolve the single selected wiki root name for this pin/worktree."""
    from memvane.recall.domain.rules import _fail
    from memvane.store import api as store_api
    saved = store_api.worktree_wiki_root(
        store, handle.worktree_id, deadline=time.monotonic() + _reader_remaining(deadline))

    def rooted(source):
        if linked is None:
            return str(Path(source))
        try:
            return str(Path(linked['worktreeProjectRoot']) / Path(source).relative_to(record['project']))
        except ValueError:
            return None

    names = [item['name'] for item in record['roots'] if item.get('role') == 'wiki'
             and saved is not None and rooted(item['sourceRoot']) == saved[0]]
    if len(names) != 1:
        _fail('selected_wiki_required')
    return names[0]


def _run_exact_semantic(store, pin, qv, vector, partial, lexical, name, excluded,
                        shaped, timings, deadline):
    """Run exact vector search when a proved query vector and pinned spec exist."""
    from memvane.recall.types import HYBRID_LIST_LIMIT
    from memvane.store.types import BlobStoreError
    status = 'provider_absent' if qv is None else 'lexical_only' if vector is None else 'complete'
    if qv is None or vector is None:
        return status, None
    nearest = None
    started = time.monotonic()
    try:
        # Reserve time for lexical locations, selector and rendering.
        remaining = min(30, deadline - time.monotonic()) - 1.0
        if remaining <= 0:
            raise BlobStoreError('vector_deadline_exceeded')
        preferred = list(dict.fromkeys(row['path'][len(name) + 1:]
                                       for lane in lexical for row in lane))[:100]
        # Bound large scans before they consume the semantic time budget.
        stats = timings if timings is not None else {}
        partial_args = {'partial_recipe_id': vector['recipe_id']} if partial else {}
        nearest = shaped(store.search_exact(
            pin, qv, HYBRID_LIST_LIMIT,
            profile_id=vector['profile_id'],
            max_float_work=6000000,
            deadline_seconds=min(SEMANTIC_DEADLINE_SECONDS, remaining),
            timings=stats,
            preferred_paths=preferred,
            excluded_cards=excluded,
            **partial_args))
        if partial:
            status = 'partial' if stats['vectorCoveredMembers'] else 'lexical_only'
    except (BlobStoreError, ValueError) as exc:
        status = _semantic_error_status(exc, timings)
    finally:
        if timings is not None:
            timings['semanticMs'] = round((time.monotonic() - started) * 1000, 3)
    return status, nearest


def _query_persisted_schema3(endpoint, *, checkout, prompt, query_vector, deadline, snapshot, decision,
                             provider, authority, linked=None, timings=None, stages=None,
                             vector_source=None, search_need=None):
    """Read the journal-selected schema3 endpoint at its current view head.

    Rows leave in the recall row shape (``scope, generation, path, hash, body,
    score``) with ``<wiki collection>/<member path>`` paths, the same FTS
    term builder and RRF fusion as the v6 hybrid list, and source locators
    read from the generation's stored card provenance (no source re-read).

    With ``linked`` the pinned view is that linked worktree's own (see
    ``_schema3_pin``); its wiki collection is the main one rebased onto the
    worktree project root. A lexical-first view can use the selected provider's
    complete content sets for members of this pin.
    """
    selected = journal.reader_selection(endpoint)
    if (not _persisted_schema3(endpoint) or selected is None
            or selected.preferred_endpoint != endpoint.endpoint_id):
        raise ValueError('reader_endpoint_not_issued')
    if (snapshot is not None or type(deadline) not in (int, float) or not math.isfinite(deadline)
            or Path(checkout) != Path(endpoint.record['project']) or time.monotonic() >= deadline):
        raise ValueError('reader_endpoint_invalid')
    journal.bind_schema3(endpoint)
    record, _raw, _proof = journal.recheck_reader(endpoint)
    if (not isinstance(decision, dict) or decision.get('scopeId') != record['scope']
            or decision.get('projectRoot') != record['project']
            or decision.get('collections') != record['roots']
            or not isinstance(decision.get('recallSettings'), dict)):
        raise ValueError('reader_endpoint_invalid')
    from memvane.recall.types import HYBRID_LIST_LIMIT
    from memvane.recall.domain.rules import _hybrid_fts_queries
    from memvane.route.api import wiki_index_roots
    from memvane.store.types import BlobStoreError
    from memvane.store import api as store_api
    patterns = tuple(decision['recallSettings'].get('lexicalPatterns', ()))
    queries = [query for query in _hybrid_fts_queries(prompt, patterns) if query]

    def attempt():
        opened = time.monotonic()
        with journal.pin_schema3(record, deadline=deadline, linked=linked, timings=timings) as (store, handle, pin):
            if timings is not None:
                timings['readerSetupMs'] = round(max(0, (time.monotonic() - opened) * 1000
                    - timings.get('checkoutMs', 0) - timings.get('pinMs', 0)), 3)
            name = _resolve_wiki_name(store, handle, record, linked, deadline)
            roots = wiki_index_roots(decision['collections'])

            def shaped(rows):
                answer = []
                for row in rows:
                    full = name + '/' + row['path']
                    if auxiliary_wiki_row(full, row['body'], roots):
                        continue
                    answer.append({'scope': decision['scopeId'], 'generation': pin.gen_id, 'path': full,
                                   'hash': row['blob_sha'], 'body': row['body'], 'score': row['score']})
                return answer

            excluded = _session_excluded(name)
            started = time.monotonic()
            try:
                lexical = [shaped(store.search(
                    pin, query, HYBRID_LIST_LIMIT,
                    deadline_seconds=_reader_remaining(deadline), excluded_cards=excluded))
                    for query in queries]
                if timings is not None:
                    _lexical_signals(timings, queries, lexical)
            finally:
                if timings is not None:
                    timings['lexicalMs'] = round((time.monotonic() - started) * 1000, 3)

            need_decision = _evaluate_search_need(
                store, pin, prompt, patterns, queries, timings, stages,
                deadline, HYBRID_LIST_LIMIT, roots, search_need)
            if need_decision == 'skip':
                if stages is not None:
                    stages.update(queries=list(queries), lexical=lexical, semantic=None, status='skipped')
                return ReaderResult('schema3', endpoint.endpoint_id, selected.epoch, pin.gen_id,
                                    [], 'skipped', frozenset(), {}, handle.checkout_digest)

            partial = store_api.pinned_vector(store, pin) is None or record.get('vector_profile') is None
            qv, vector, proof, eff_deadline = _resolve_search_vector(
                store, record, pin, partial, query_vector, vector_source,
                authority=authority, endpoint=endpoint, decision=decision,
                provider=provider, prompt=prompt, deadline=deadline)
            fb_started = time.monotonic()
            lexical_after = _atom_fallback(store, pin, queries, lexical, shaped, excluded, qv, timings, eff_deadline)
            if timings is not None and lexical_after is not lexical:
                timings['lexicalMs'] = round(timings['lexicalMs'] + (time.monotonic() - fb_started) * 1000, 3)
            lexical = lexical_after
            status, nearest = _run_exact_semantic(
                store, pin, qv, vector, partial, lexical, name, excluded, shaped, timings, eff_deadline)
            lexical = _unsearched_fallback(
                store, pin, queries, lexical, shaped, excluded, qv, status, timings, eff_deadline)
            rows = _fused_sources(lexical, nearest, timings,
                                  emptied=(store, pin, queries, excluded, status, eff_deadline), stages=stages)
            started = time.monotonic()
            try:
                spans, revisions = _card_source_evidence(store, pin, rows, name, status, eff_deadline)
            finally:
                if timings is not None:
                    timings['locationsMs'] = round((time.monotonic() - started) * 1000, 3)
            if time.monotonic() >= eff_deadline and not status.startswith('deferred_'):
                raise ValueError('reader_snapshot_deadline')
            if nearest is not None and _vector_proof(authority, None, decision, provider, eff_deadline) != proof:
                raise ValueError('reader_vector_caller_unproved')
            locations = {name + '/' + path: tuple(found) for path, found in spans.items() if found}
            published = {name + '/' + path: found for path, found in revisions.items()}
            return ReaderResult('schema3', endpoint.endpoint_id, selected.epoch, pin.gen_id,
                                rows, status, frozenset(), locations, handle.checkout_digest, published)

    # A row-format head that moved between the pin and its read refuses with
    # view_head_changed; recall pins the new head once and never serves another view.
    try:
        return attempt()
    except BlobStoreError as exc:
        if exc.reason != 'view_head_changed':
            raise
    if timings is not None:
        timings.pop('lexicalRetryDeadline', None)
    return attempt()
