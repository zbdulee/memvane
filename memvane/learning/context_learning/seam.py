"""Opt-in capture of current source snapshots; never changes recall selection."""
import hashlib
import json
import os
import subprocess
from pathlib import Path
import uuid

from .contracts import digest, request
from .store import capture
from memvane.wiki.card.api import bounded_snapshot as _snapshot

_SHARED_FAILURE_CODES = frozenset({'preparation_budget', 'invalid_preparation_budget',
    'learning_deferred_resource', 'learning_compute_busy', 'learning_deferred_inference',
    'project_scope_code_changed', 'project_scope_binding_changed', 'project_scope_model_changed',
    'project_scope_installation_invalid', 'project_scope_installation_changed'})

def _private_state(config, root, *, create=True, home=None):
    options = config.get('contextLearning', {})
    if 'stateRoot' not in options:
        from .runtime_setup import learning_state_base
        parent = learning_state_base(home) / 'live-selection'
    else:
        configured = options['stateRoot']
        if not isinstance(configured, str):
            return None
        parent = Path(configured)
    if not parent.is_absolute() or not parent.is_dir():
        return None
    # Existing prepared parent only; reject symlink components and indexed roots.
    if any(p.is_symlink() for p in (parent, *parent.parents)):
        return None
    parent = parent.resolve(strict=True)
    # A private state directory may live under the project root when every
    # indexed collection is narrower. The checks below still reject any
    # state directory inside a configured collection (including a collection
    # that indexes the entire project root).
    if parent == root:
        return None
    for base in config.get('collectionPaths', {}).values():
        collection_root = (root / base).resolve()
        if parent == collection_root or collection_root in parent.parents:
            return None
    info = parent.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        return None
    namespace = digest(str(root))
    state = parent / namespace
    if state.is_symlink():
        return None
    if create:
        state.mkdir(mode=0o700, exist_ok=True)
    elif not state.is_dir():
        return None
    info = state.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        return None
    return state


def edit_case_text(project, request_id, *, home=None):
    """Read one captured edit from the existing private DB without a writer lease."""
    from memvane.settings import api as settings
    from .contracts import EDIT_SCHEMA, MAX_EDIT_QUERY_CHARS
    from .learning_db import read_database

    root = Path(project).resolve(strict=True)
    found = settings.find_project_config(str(root))
    if found['projectRoot'] != str(root):
        return None
    state = _private_state(found['config'], root, create=False, home=home)
    if state is None:
        return None
    try:
        with read_database(state / 'learning.sqlite3') as db:
            row = db.execute(
                'SELECT body FROM samples WHERE request_id=? AND schema_version=? '
                'AND NOT EXISTS (SELECT 1 FROM tombstones WHERE request_id=?)',
                (request_id, EDIT_SCHEMA, request_id)).fetchone()
    except FileNotFoundError:
        return None
    return edit_text_from_sample(row, request_id, MAX_EDIT_QUERY_CHARS)


def edit_text_from_sample(row, request_id, limit):
    if row is None:
        return None
    sample = json.loads(row[0])
    if sample.get('request_id') != request_id or sample.get('context_origin') != 'tool_edit':
        return None
    prompt = sample['prompt']
    text = prompt['text']
    if type(text) is not str or not 0 < len(text) <= limit:
        return None
    return {'text': text, 'truncated': prompt.get('truncated') is True
            or sample['edit_event'].get('truncated') is True}


def local_checkpoint_prepared(config, root):
    """True only when a prepared local selector checkpoint exists; read only.

    Recall routes (legacy QMD and selected Laya) keep their baseline ranked
    pool until this holds, so a project without a trained selector never
    loses search results.
    """
    try:
        state = _private_state(config, Path(root), create=False)
        pointer = state / 'active-checkpoint.json' if state is not None else None
        return (pointer is not None and not pointer.is_symlink()
                and pointer.is_file())
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _id(hit):
    file = hit.get('file', '')
    if not isinstance(file,str) or not file:
        raise ValueError('invalid_candidate_id')
    return file[6:] if file.startswith('qmd://') else file


def observe(payload, config, project_root, final_results, *, phases=None, verdict=None,
            candidate_limit=None):
    opts = config.get('contextLearning', {})
    if not isinstance(opts, dict) or opts.get('capture') is not True:
        return 'disabled'
    gate = _edit_gate(payload)
    if gate is not None:
        return gate
    try:
        root = Path(project_root).resolve(strict=True)
        state = _private_state(config, root)
        if state is None:
            return 'unsafe_or_missing_state'
        from .corpus import snapshot as corpus_snapshot
        current_corpus = corpus_snapshot(root, config)
        indexed_hashes = ({(collection, relative): revision
            for collection, relative, revision in current_corpus['material']['activeDocuments']}
            if current_corpus else {})
        # Legacy direct callers retain final-selected-only schema v1.
        pool_mode = phases is not None and verdict is not None
        phases = phases if pool_mode else [{'name':'primary','results':final_results,'wiki_scoped':False,'returned_count':len(final_results)}]
        expanded = pool_mode and candidate_limit is not None
        phase_limit = 30 if expanded else 8
        rows=[]; eligible=[]; excluded=[]; failures=[]; seen=set(); counts={}
        # The daemon may over-return. Rows sliced to the requested bound are
        # safe to inject, but do not prove the complete returned universe for
        # training/gold. pool.expand has its own candidate_budget evidence.
        assessed=not any(p.get('returned_count', 0) > len(p['results']) for p in phases)
        compact_sources={}
        for phase in phases:
            counts[phase['name']]=phase['returned_count']
            for hit in phase['results'][:phase_limit]:
                file=_id(hit)
                decision=verdict(hit,phase['wiki_scoped']) if pool_mode else 'eligible'
                if decision!='eligible':
                    excluded.append({'candidate_id':file,'phase':phase['name'],'reason':decision})
                    if decision in {'observation_budget','eligibility_error'}:
                        assessed=False
                    continue
                if file in seen:
                    continue
                seen.add(file);eligible.append(file)
                collection,sep,relative=file.partition('/')
                base=config.get('collectionPaths',{}).get(collection)
                reason='unresolvable_collection'
                try:
                    if not sep or not isinstance(base,str):
                        raise ValueError(reason)
                    base_path=(root/base).resolve(strict=True)
                    path=(base_path/relative).resolve(strict=True)
                    if root not in path.parents or base_path not in path.parents:
                        raise ValueError('outside_allowed_root')
                    snap=_snapshot(path)
                    if snap is None:
                        raise ValueError('oversize_unstable_or_nonregular')
                    revision,content=snap
                    if current_corpus is not None and indexed_hashes.get((collection, relative)) != revision['sha256']:
                        raise ValueError('candidate_index_stale')
                    source_text=content.decode('utf-8')
                    excerpt=source_text
                    if config.get('collectionRoles',{}).get(collection) == 'wiki':
                        # Store the exact body separately; bounded excerpts still
                        # serve the optional teacher transport contract.
                        from .compact_input import derive
                        try:
                            compact=derive(source_text, revision['sha256'])
                            excerpt=compact['body_text']
                            compact_sources[file]=source_text
                        except ValueError:
                            pass  # Captured for review, excluded from local training.
                    rows.append({'candidate_id':file,'revision_sha256':revision['sha256'],'eligible':True,'excerpt':excerpt})
                except UnicodeError:
                    failures.append({'candidate_id':file,'reason':'invalid_utf8'})
                except ValueError as exc:
                    failures.append({'candidate_id':file,'reason':str(exc)})
                except (OSError,UnicodeError):
                    failures.append({'candidate_id':file,'reason':'missing_unreadable_or_encoding'})
        sampling=None
        if pool_mode:
            captured=[r['candidate_id'] for r in rows]
            truncated=any(v>phase_limit for v in counts.values())
            sampling={'mode':'eligible-policy-pool' if expanded else 'eligible-returned-pool','scope':'queried-phases-only',
                      'phase_counts':counts,'per_phase_limit':phase_limit,'eligible_ids':eligible,'captured_ids':captured,
                      'baseline_selected_ids':list(dict.fromkeys(_id(h) for h in final_results)),
                      'excluded':excluded,'snapshot_failures':failures,'retrieval_truncated':truncated,
                      'assessment_complete':assessed,'complete_within_returned_bound':assessed and not (expanded and any(x['reason']=='candidate_budget' for x in excluded)) and not truncated and not failures and set(eligible)==set(captured),
                      'index_revision':current_corpus['fingerprint'] if current_corpus else 'unavailable'}
            if expanded:
                sampling['candidate_limit'] = candidate_limit
        elif not rows:
            return 'no_snapshot_candidates'
        sample=request(payload,rows,host=os.environ.get('QMD_ENGINE','claude'),request_id=str(uuid.uuid4()),sampling=sampling)
        return _store(sample, config, root, state, compact_sources, current_corpus)
    except Exception:
        return 'capture_unavailable'


def _edit_gate(payload):
    # ``observe`` is the direct (non-hook) capture API of offline and fixture
    # callers. No hook calls it; hook cases come from ``observe_published``.
    if payload.get('context_origin') == 'tool_edit':
        return 'edit_capture_unsupported'
    return None


def _origin_gate(payload):
    """Only the edit recall (``context_origin: tool_edit``) stores cases."""
    if payload.get('context_origin') != 'tool_edit':
        return 'prompt_capture_retired'
    return None


# Instruction text and protocol keys of the teacher payload besides the query
# and the card bodies (design r3 B-2); kept out of the input budget.
TEACHER_INSTRUCTION_RESERVE = 4096
TEACHER_MAX_INPUT_BYTES = 65536
GIT_CHECK_SECONDS = 2


def inside_git_work_tree(root):
    """Whether ``root`` lies inside a git work tree, also below its top level.

    Raises ValueError('edit_git_check_failed') when git cannot answer.
    """
    # git's own messages are matched below, so they must not be translated.
    env = {key: value for key, value in os.environ.items() if key != 'LANGUAGE'}
    try:
        done = subprocess.run(['git', '-C', str(root), 'rev-parse', '--is-inside-work-tree'],
                              capture_output=True, text=True, timeout=GIT_CHECK_SECONDS,
                              cwd=str(root), env={**env, 'GIT_OPTIONAL_LOCKS': '0', 'LC_ALL': 'C'})
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('edit_git_check_failed') from None
    if done.returncode == 0 and done.stdout.strip() in ('true', 'false'):
        return done.stdout.strip() == 'true'
    if done.returncode != 0 and 'not a git repository' in done.stderr:
        return False
    raise ValueError('edit_git_check_failed')


def _git_ignored(root, rels):
    """Whether git ignores any edited path; outside a git work tree, False.

    Raises ValueError when git cannot answer, so the case is not stored.
    """
    if not inside_git_work_tree(root):
        return False
    try:
        done = subprocess.run(['git', '-C', str(root), 'check-ignore', '-q', '--stdin'],
                              input='\n'.join(rels) + '\n', capture_output=True, text=True,
                              timeout=GIT_CHECK_SECONDS, cwd=str(root),
                              env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('edit_git_check_failed') from None
    if done.returncode == 0:
        return True
    if done.returncode == 1:
        return False
    raise ValueError('edit_git_check_failed')


def _after_sha256(root, rels):
    """SHA-256 of the one edited file after the edit, or None; bytes are not kept."""
    if len(rels) != 1:
        return None
    try:
        path = (root / rels[0])
        if path.is_symlink() or root not in path.resolve(strict=True).parents:
            return None
        snap = _snapshot(path)
        return snap[0]['sha256'] if snap is not None else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


_EDIT_IDENTITY = ('state', 'projectRoot', 'installId', 'scopeId', 'journalPath', 'storePath',
                  'storeIncarnation')


def _linked_edit_root(payload, decision):
    """``(proved linked worktree project root, its capture switch)``; never trusts the hook.

    The capture child repeats the hook's own judgment: the route of that
    folder is a linked worktree whose main route is this case's. Raises
    ValueError('edit_checkout_unproved') otherwise (the folder is gone, is
    another repository's, or sits at another project's place).
    """
    from memvane.journal.api import select_route
    raw = payload.get('_memvane_edit_root')
    try:
        if not isinstance(raw, str) or not Path(raw).is_absolute() or decision is None:
            raise ValueError('edit_checkout_unproved')
        root = Path(raw).resolve(strict=True)
        route = select_route(raw, action='posttool')
        main = route.get('mainRoute') if isinstance(route, dict) else None
        if (str(root) != raw or not root.is_dir() or route.get('state') != 'worktree'
                or route.get('worktreeProjectRoot') != raw or not isinstance(main, dict)
                or any(main.get(key) != decision.get(key) for key in _EDIT_IDENTITY)):
            raise ValueError('edit_checkout_unproved')
        return root, route['worktreeSettings']['capture'] is True
    except (OSError, RuntimeError, TypeError, KeyError, UnicodeError):
        raise ValueError('edit_checkout_unproved') from None


def _edit_capture(payload, root, rows, pool_ids, selected_ids, compact_sources, *, decision=None):
    """``(capture payload, status)`` of an edit case before it is stored.

    The stored query is only the text the edit added; the edited path stays
    out of the case (its SHA-256 is kept). Oversize or credential-shaped
    teacher input is not stored.

    An edit in a linked worktree (``_memvane_edit_target: linked``) is read
    from that worktree's project root, proved again here first. Its own
    settings may turn capture off, and a path either checkout's git ignores
    is not stored.
    """
    rels = payload.get('_memvane_edit_paths')
    event = payload.get('edit_event')
    target = payload.get('_memvane_edit_target', 'main')
    if (not isinstance(rels, list) or not rels or any(not isinstance(rel, str) for rel in rels)
            or not isinstance(event, dict) or target not in ('main', 'linked')):
        return None, 'edit_capture_invalid'
    edit_root = root
    if target == 'linked':
        edit_root, enabled = _linked_edit_root(payload, decision)
        if not enabled:
            return None, 'disabled_in_checkout'
    # A branch cut before main gained an ignore rule lacks it: both checkouts judge.
    if any([_git_ignored(checkout, rels) for checkout in dict.fromkeys((edit_root, root))]):
        return None, 'edit_git_ignored'
    captured = [row['candidate_id'] for row in rows]
    event = dict(event, after_sha256=_after_sha256(edit_root, rels),
                 injected_ids=[cid for cid in event.get('injected_ids', ()) if cid in captured])
    from .compact_input import derive
    from .store import canonical
    bodies = []
    for row in rows:
        source = compact_sources.get(row['candidate_id'])
        body = derive(source, row['revision_sha256'])['body_text'] if source is not None else row['excerpt']
        bodies.append({'id': row['candidate_id'], 'revision_sha256': row['revision_sha256'],
                       'body': body})
    teacher_input = {'query': payload['prompt'][:8192], 'candidates': bodies}
    if (len(canonical(teacher_input).encode('utf-8')) + TEACHER_INSTRUCTION_RESERVE
            > TEACHER_MAX_INPUT_BYTES):
        return None, 'edit_capture_oversize'
    from .egress_guard import inspect_payload
    if not inspect_payload(teacher_input)['allowed']:
        return None, 'edit_capture_egress'
    return {'prompt': payload['prompt'], 'context_origin': 'tool_edit',
            'edit_event': event}, None


def _store(sample, config, root, state, compact_sources, current_corpus, decision=None):
    """Private capture plus the enrolled shared queue; shared by QMD and Laya."""
    from .corpus import reconcile as reconcile_corpus
    status = capture(sample,enabled=True,state_dir=state,compact_sources=compact_sources)
    if status == 'stored' and current_corpus is not None:
        reconcile_corpus(state, current_corpus)
    if status == 'stored' and config.get('sharedLearning', {}).get('enabled') is True:
        # The shared path is a separate, explicitly enrolled local queue.
        # It never runs an external teacher in the prompt hook.
        failure = {}; stage = 'enqueue'
        try:
            from .shared_queue import enqueue
            from .shared_run import launch
            from .shared_root import _safe_root
            if sample.get('context_origin') == 'tool_edit':
                # Before the first checked edit case is queued (decision 8).
                learning_root = _safe_root(config, root)
                if learning_root is not None:
                    from .edit_git_migration import record_fix_time
                    record_fix_time(learning_root, root)
            shared_status = enqueue(config, root, sample, compact_sources)
            if shared_status == 'queued':
                stage = 'launch'
                launch(config, root)
        except Exception as error:
            shared_status = 'unavailable'
            # Fixed codes only: exception messages may contain source text
            # or private paths. Keep the existing status/return behavior.
            code = error.args[0] if error.args and type(error.args[0]) is str else None
            failure = {'stage': stage, 'errorType': type(error).__name__[:80],
                       'reason': code if code in _SHARED_FAILURE_CODES else stage+'_unavailable'}
        try:
            from .local_cycle import _atomic_json
            _atomic_json(state / 'shared-last-status.json',
                         {'status': shared_status, 'request_id_hash': digest(sample['request_id']), **failure})
        except Exception:
            pass
        if shared_status not in ('queued', 'duplicate') and decision is not None:
            try:
                from memvane.diagnostics.api import emit
                # Diagnostic only, never checked: the private capture is already stored.
                emit('learning.capture.shared', outcome=shared_status, decision=decision,
                     reason=failure.get('reason'), stage=failure.get('stage'))
            except Exception:
                pass
    return status


def _capture_sources(sample, payload, host, decision):
    """Join provenance to a private request without extending the 1.x sample."""
    try:
        sources = payload.get('_memvane_semantic_sources')
        if not isinstance(sources, dict) or not sources:
            return
        candidates = [{'id_sha256': digest(row['candidate_id']), 'source': sources[row['candidate_id']]}
                      for row in sample['candidates']]
        if any(row['source'] not in ('store', 'python', 'lexical') for row in candidates):
            return
        from memvane.diagnostics.api import emit
        emit('learning.capture.sources', outcome='recorded', decision=decision, host=host,
             request_id=sample['request_id'], candidates=candidates)
    except Exception:
        pass  # Diagnostics cannot invalidate a durable capture.


# ``_memvane_view`` of a capture payload: the pool of a linked worktree
# session's own view, and the main-view pool searched again for such a session.
LINKED_VIEW = 'linked'
MAIN_VIEW = 'main'
VIEW_DIVERGED = 'edit_view_diverged'


def _view_refusal(view, current_corpus, rows, failures):
    """Why a linked session's pool is not a main-project case, or None.

    A refusal stores nothing, the private sample included.
    """
    if view not in (LINKED_VIEW, MAIN_VIEW):
        return None
    if current_corpus is None:
        return 'edit_main_snapshot_unavailable'
    if any(item['reason'] == 'candidate_index_stale' for item in failures):
        return VIEW_DIVERGED if view == LINKED_VIEW else 'edit_main_head_moved'
    if view == MAIN_VIEW and len(rows) < 2:
        return 'edit_pool_too_small'
    return None


def observe_published(payload, config, project_root, pool, selected, *, host, decision):
    """Capture the verified Laya pool the local selector scored; no source reads.

    ``pool`` holds the rows the selected route already verified (path, hash,
    body, generation, scope), bounded to the selector's own candidate limit.
    Candidate IDs are ``<wikiName>/<relative>``, as in ``select_published``.
    A row must match the sealed head membership of the same corpus snapshot;
    a newer incremental row is recorded as a snapshot failure, which keeps
    the sample private (not complete for the shared queue).
    """
    opts = config.get('contextLearning', {})
    if not isinstance(opts, dict) or opts.get('capture') is not True:
        return 'disabled'
    gate = _origin_gate(payload)
    if gate is not None:
        return gate
    try:
        from .learning import CAPTURE_POOL_LIMIT, corpus_snapshot, wiki_names
        from .selection_port import published_candidate_rows
        root = Path(project_root).resolve(strict=True)
        if str(root) != decision['projectRoot']:
            return 'laya_route_project_mismatch'
        if not isinstance(pool, list) or not pool:
            return 'no_snapshot_candidates'
        if len(pool) > CAPTURE_POOL_LIMIT:
            return 'laya_pool_over_limit'
        if len(pool) < 2:
            return 'edit_pool_too_small'
        state = _private_state(config, root)
        if state is None:
            return 'unsafe_or_missing_state'
        current_corpus = corpus_snapshot(root, config, decision=decision)
        indexed = ({(collection, relative): revision for collection, relative, revision
                    in current_corpus['material']['activeDocuments']}
                   if current_corpus else {})
        verified = published_candidate_rows(pool, wiki_names(decision), decision['scopeId'])
        rows = []; eligible = []; excluded = []; failures = []; compact_sources = {}
        for row in verified:
            cid = row['id']
            eligible.append(cid)
            text, revision = row['source_text'], row['revision_sha256']
            collection, _, relative = cid.partition('/')
            try:
                if len(text.encode('utf-8')) > 65536:
                    raise ValueError('oversize_unstable_or_nonregular')
                if current_corpus is None or indexed.get((collection, relative)) != revision:
                    raise ValueError('candidate_index_stale')
                excerpt = text
                from .compact_input import derive
                try:
                    excerpt = derive(text, revision)['body_text']
                    compact_sources[cid] = text
                except ValueError:
                    pass  # Captured for review, excluded from local training.
                rows.append({'candidate_id': cid, 'revision_sha256': revision,
                             'eligible': True, 'excerpt': excerpt})
            except ValueError as exc:
                failures.append({'candidate_id': cid, 'reason': str(exc)})
        refusal = _view_refusal(payload.get('_memvane_view'), current_corpus, rows, failures)
        if refusal is not None:
            return refusal
        captured = [r['candidate_id'] for r in rows]
        sampling = {'mode': 'eligible-policy-pool', 'scope': 'queried-phases-only',
                    'phase_counts': {'primary': len(pool)}, 'per_phase_limit': 30,
                    'eligible_ids': eligible, 'captured_ids': captured,
                    'baseline_selected_ids': list(dict.fromkeys(
                        r['path'] for r in selected if isinstance(r, dict))),
                    'excluded': excluded, 'snapshot_failures': failures,
                    'retrieval_truncated': False, 'assessment_complete': True,
                    'complete_within_returned_bound': (not failures
                                                       and set(eligible) == set(captured)),
                    'index_revision': (current_corpus['fingerprint'] if current_corpus
                                       else 'unavailable'),
                    'candidate_limit': CAPTURE_POOL_LIMIT}
        try:
            edit, status = _edit_capture(payload, root, rows, eligible,
                                         sampling['baseline_selected_ids'], compact_sources,
                                         decision=decision)
        except ValueError as exc:
            # Fixed codes of the two checks that refuse a case; anything else stays unavailable.
            if str(exc) in ('edit_git_check_failed', 'edit_checkout_unproved'):
                return str(exc)
            raise
        if edit is None:
            return status
        request_id = payload.get('_memvane_request_id')
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            request_id = str(uuid.uuid4())
        sample = request(edit, rows, host=host, request_id=request_id, sampling=sampling)
        status = _store(sample, config, root, state, compact_sources, current_corpus,
                        decision=decision)
        if status == 'stored':
            _capture_sources(sample, payload, host, decision)
        return status
    except Exception:
        return 'capture_unavailable'
