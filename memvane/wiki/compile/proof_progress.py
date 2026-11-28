"""Small job-local cursors for the two pre-extraction proof scans."""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
import json


STAGES = ContextVar('wiki_source_proof_stages', default=None)


def resume(stage, wiki_root, files, scope):
    stages = STAGES.get()
    if stages is None:
        return 0, {}, None
    digest = hashlib.sha256(json.dumps([str(wiki_root), scope], sort_keys=True).encode())
    for page in files:
        info = page.lstat()
        digest.update(json.dumps([
            page.relative_to(wiki_root).as_posix(), info.st_ino, info.st_size,
            info.st_ctime_ns, info.st_mtime_ns,
        ]).encode())
    signature = digest.hexdigest()
    saved = stages.get(stage)
    if (not isinstance(saved, dict) or saved.get('signature') != signature
            or type(saved.get('next')) is not int or not 0 <= saved['next'] <= len(files)):
        saved = {'signature': signature, 'next': 0}
        stages[stage] = saved
    return saved['next'], saved, signature


def count(retry):
    stages = retry.get('stages') if isinstance(retry, dict) else None
    if not isinstance(stages, dict):
        return 0
    return sum(item['next'] for item in stages.values()
               if isinstance(item, dict) and type(item.get('next')) is int)


def reuse_source_revision(root, config, job, source_revision, selected_route, bound_pending, cpath):
    from memvane.wiki.card import api as wiki_freshness
    from memvane.wiki.compile import supersession
    from memvane.wiki.compile.wiki_compile_worker import bounded_failure, selected_compiled_revision_card
    from memvane.wiki.verify import api as wiki_verify
    from memvane.wiki.workspace import api as wiki_selected_laya
    reuse = job.get('partialCompile') is not True and job.get('forceRecompile') is not True
    retry = job.get('_sourceProofRetry')
    count = (retry.get('count') if isinstance(retry, dict) and retry.get('sha256') == source_revision['sha256']
             else 0)
    count = count if type(count) is int and 0 <= count <= 2 else 0
    retry_seconds = 30 * count
    stages = retry.get('stages') if isinstance(retry, dict) and retry.get('sha256') == source_revision['sha256'] else None
    stages = {key: dict(value) for key, value in stages.items() if isinstance(value, dict)} if isinstance(stages, dict) else {}
    token = STAGES.set(stages)
    try:
        proof_card = (selected_compiled_revision_card(root, selected_route, source_revision, content_only=True,
                                                     retry_seconds=retry_seconds) if reuse else None)
        tried = reuse and supersession.recorded(root, source_revision)
        if proof_card is not None:
            found = supersession.scan(root, selected_route, source_revision, retry_seconds=retry_seconds)
            if found is None or ((found['superseded'] or found['refreshable']) and not tried):
                # A card cites an older revision: one extraction can rewrite or retire it.
                proof_card = None
    except supersession.ProofScanDeadline:
        job['_sourceProofRetry'] = {'sha256': source_revision['sha256'], 'count': min(count + 1, 2), 'stages': stages}
        cpath.append(bounded_failure('deferred', job, 'source_proof_deadline'))
        return False, True, []
    finally:
        STAGES.reset(token)
    job.pop('_sourceProofRetry', None)
    if proof_card is None and tried:
        # These exact bytes were extracted already and the attempt's outcome is recorded:
        # another extraction would buy the same answer (a new edit is a new sha256).
        wiki_selected_laya.recheck(selected_route)
        cpath.append(bounded_failure('skipped', job, 'supersession_recorded'))
        return True, False, []
    if proof_card is not None:
        wiki_selected_laya.recheck(selected_route)
        if bound_pending is not None and not wiki_freshness.resolve_pending_refresh(
                root, bound_pending, source_revision, [source_revision],
                compiled_event_id=bound_pending["eventId"]):
            return True, True, []
        cpath.append({
            **bounded_failure("skipped", job, "already_compiled_revision"),
            "card": proof_card,
        })
        return True, False, []
    pending_target, claimed = wiki_verify.pending_source_review(root, config, source_revision, reuse=reuse)
    if pending_target is not None:
        wiki_selected_laya.recheck(selected_route)
        cpath.append(bounded_failure('skipped', job, 'awaiting_pending_verification'))
        return True, False, []
    if claimed:
        # This source can produce a target the verifier holds. Keep the job until the claim returns.
        return False, True, []
    supersession.mark_attempt(source_revision)
    return None
