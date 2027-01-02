"""Bind a compile result to the exact raw bytes the worker observed."""
from __future__ import annotations

import hashlib
from contextvars import ContextVar

from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import (PAID_ATTEMPT_KIND, SOURCE_EXTRACTION_RESULT_KIND, SOURCE_POLICY_OUTCOMES,
                                         SOURCE_RESULT_OUTCOMES, PipelineError, source_result_key)

CRASH_GUARD = ContextVar('source_revision_crash_guard', default=None)


def manual(job):
    """A requested re-extraction of recorded bytes: a manual recompile or an automatic recheck's regeneration."""
    return ((job.get('trigger') == 'manual_recompile' and job.get('forceRecompile') is True)
            or bool(job.get('_recheckRegeneration')))


def crash_guard(observed, job_id, token):
    revision = observed.revision
    key = hashlib.sha256(source_result_key(revision).encode()).hexdigest()
    source = {k: revision[k] for k in ('collection', 'path', 'sha256', 'size')}
    return 'source-extract:' + key, source, _blob_oid(observed), job_id, token


def checkpoint(root, *, split_resuming=False, durable=True):
    guard = CRASH_GUARD.get()
    if guard is not None and durable and not split_resuming:
        with pipeline.open_pipeline(root) as ledger:
            # 3: a replaced claim keeps the entered slot, which only shortens crash retries; errors propagate.
            ledger.checkpoint_source_entry(guard)


def split_interrupted(root):
    guard = CRASH_GUARD.get()
    if guard is None:
        return False
    with pipeline.open_pipeline(root, readonly=True) as ledger:
        row = ledger.get_suppression(PAID_ATTEMPT_KIND, guard[0])
    return bool(row and row['bodyHash'] == guard[1]['sha256'] and row['payload'].get('entered') is True
                and ':split:' in row['payload'].get('attempt', ''))


def recheck_publication(root, selected_route, remaining, source_id, *, excluded):
    """Before each write, record the revision's result if the selected route moved.
    ``remaining`` holds the unpublished (ordinal, candidate) pairs, current first; ordinals are unique per job."""
    from memvane.wiki.workspace import api as workspace

    try:
        workspace.recheck(selected_route)
    except ValueError:
        rejected_after_extract(root, selected_route, [candidate for _, candidate in remaining], source_id,
                               ordinals=[ordinal for ordinal, _ in remaining], excluded=excluded)
        raise


def rejected_after_extract(root, selected_route, candidates, source_id, *, ordinals=None, excluded=False):
    """Record the revision's result for its original route: the unwritten candidates stay unwritten.

    Unwritten candidates close the revision only as a policy rejection: the current skipPaths exclude
    the source, or ``excluded`` says an earlier round of the job already met a skipPaths rejection.
    Any other proof change records nothing, so the job retries with its frozen answer.
    """
    from memvane.settings.types import MAX_CARDS_PER_SOURCE
    from memvane.wiki.workspace import api as workspace

    guard = CRASH_GUARD.get()
    if guard is None:
        return
    current = workspace.selected(root)
    if current is None or workspace.route_identity(current) != workspace.route_identity(selected_route):
        return
    _, revision, blob = guard[:3]
    ordinals = list(range(len(candidates)) if ordinals is None else ordinals)
    blocked = any(isinstance(candidate, dict) for candidate in candidates[:MAX_CARDS_PER_SOURCE])
    if blocked and not excluded and not _source_excluded(root, current, revision):
        return
    started = min(ordinals, default=0) > 0
    outcome = 'source_excluded_after_extract' if blocked else ('cards_written' if started else 'no_candidates')
    result = dict(outcome=outcome, jobId=source_id, candidateCount=max(ordinals, default=-1) + 1, blobOid=blob)
    with pipeline.open_pipeline(root) as ledger:
        # 3: an exact competing receipt already owns this revision and its provider entry.
        ledger.write_source_result(revision, result)


def _source_excluded(root, current, revision):
    """Whether the current route's skipPaths exclude the source; an unreadable policy counts as not."""
    from memvane.settings.api import SkipPaths, excluded_source

    try:
        policy = SkipPaths.policy(root, current[0]['recallSettings']['skipPaths'], required=True)
        return bool(excluded_source(revision['path'], policy))
    except (KeyError, OSError, TypeError, ValueError):
        return False


class InvalidSourceReceipt(PipelineError):
    """An unreadable result holds paid admission for this revision."""


def read(root, revision):
    try:
        with pipeline.open_pipeline(root, readonly=True) as ledger:
            receipt = ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, source_result_key(revision))
    except FileNotFoundError:
        return None
    if receipt is not None:
        payload = receipt['payload']
        expected = {key: revision[key] for key in ('collection', 'path', 'sha256', 'size')}
        if (receipt['bodyHash'] != expected['sha256'] or payload.get('source') != expected
                or payload.get('version') != 1 or payload.get('outcome') not in SOURCE_RESULT_OUTCOMES):
            raise InvalidSourceReceipt('source_extraction_result_invalid')
    return receipt


def write(root, job, observed, outcome, *, count=0, attempt=None, expected=None, **fields):
    revision = observed.revision
    payload = dict(outcome=outcome, jobId=attempt, candidateCount=count, **fields)
    blob = _blob_oid(observed)
    if blob is not None:
        payload['blobOid'] = blob
    with pipeline.open_pipeline(root) as ledger:
        if not manual(job) and expected is None:
            return ledger.write_source_result(revision, payload)
        current = ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, source_result_key(revision))
        if expected is None:
            expected = current
        return ledger.write_source_result(revision, payload, expected=expected)


def _blob_oid(observed):
    object_format = (observed.fingerprint_spec or {}).get('gitObjectFormat')
    if object_format not in ('sha1', 'sha256'):
        return None
    blob = dict(format=object_format, oid=_git_blob(object_format, observed.source_bytes))
    if b'\r\n' in observed.source_bytes:
        # Line-ending attributes store CRLF bytes as this blob; checkout restores the observed bytes.
        blob['lfOid'] = _git_blob(object_format, observed.source_bytes.replace(b'\r\n', b'\n'))
    return blob


def _git_blob(object_format, data):
    digest = hashlib.new(object_format, b'blob %d\0' % len(data))
    digest.update(data)
    return digest.hexdigest()


def failure_outcome(root, reason):
    guard = CRASH_GUARD.get()
    if reason == 'paid_attempt_stalled' and guard is not None:
        with pipeline.open_pipeline(root, readonly=True) as ledger:
            shared = ledger.get_suppression(PAID_ATTEMPT_KIND, guard[0])
        if shared is not None and shared['bodyHash'] == guard[1]['sha256']:
            # A returned failure releases the slot, so an entered slot means the last paid entry never returned.
            if shared['payload'].get('entered') is True:
                return 'interrupted'
    return 'terminal_failure'


def capacity_writes(work):
    from memvane.wiki.compile.backfill_work import FrozenWork

    if isinstance(work, FrozenWork):
        return len(work.state['results'])
    return None


def split_allowed(continuing, frozen):
    """A paid split runs once per job's CompileWork."""
    from memvane.wiki.compile.backfill_work import CompileWork
    return not continuing or isinstance(frozen, CompileWork)


def writer_terminal(root, job, observed, reason, source_id):
    """Record a writer ladder that closed the revision's durable answer; a lost checkpoint records nothing."""
    if source_id is None or reason == 'compile_checkpoint_corrupt' or manual(job):
        return
    # 3: insert-if-absent; a competing receipt already records this revision's paid answer.
    write(root, job, observed, 'terminal_failure', attempt=source_id, reason=reason)


def writer_rejected(root, job, observed, work, previous_writes, verify_targets, cpath, source_id):
    from memvane.wiki.compile.wiki_compile_worker import bounded_failure

    cpath.append(bounded_failure('compile_failed', job, 'writer_rejected'))
    if (source_id is not None and job.get('partialCompile') is True and previous_writes is not None
            and capacity_writes(work) == previous_writes):
        if not manual(job):
            # 3: insert-if-absent; a competing receipt already records this revision's paid answer.
            write(root, job, observed, 'terminal_failure', attempt=source_id, reason='writer_rejected')
        return True, False, verify_targets
    job['partialCompile'] = True
    return False, True, verify_targets


def admit_job(root, job, observed, selected_route, claim, cpath, *, admitted=False):
    """Return (finished result, crash guard) for a claimed source job.

    A recorded revision ends an automatic job unwritten. A policy rejection also ends a job holding its
    own frozen answer (``admitted``); after another job's ordinary result that job writes its answer.
    Only a manual recompile, the next revision or a survivor refresh extracts a recorded revision again.
    """
    from memvane.wiki.compile.wiki_compile_worker import bounded_failure

    if selected_route is None or claim[0] is None or manual(job):
        return None, None
    try:
        receipt = read(root, observed.revision)
    except InvalidSourceReceipt:
        cpath.append(bounded_failure('skipped', job, 'source_extraction_result_invalid'))
        return (True, False, []), None
    if receipt is None:
        return None, crash_guard(observed, *claim)
    policy = receipt['payload'].get('outcome') in SOURCE_POLICY_OUTCOMES
    if job.get('forceRecompile') is not True and (policy or not admitted):
        cpath.append(bounded_failure('skipped', job, 'source_extraction_recorded'))
        return (True, False, []), None
    # A survivor refresh re-extracts a recorded revision once per deleted co-source; the receipt stays first-wins.
    # A recorded revision has no crash slot left to share: the attempt's own entry slots bound it.
    return None, None


def finish_job(root, config, compile_cfg, job, target, observed, selected_route, cpath,
               content, source_truncated, *, frozen, continuing, record, capacity_queue, guard):
    crash_token = CRASH_GUARD.set(guard)
    try:
        return _finish_job(root, config, compile_cfg, job, target, observed, selected_route, cpath,
                           content, source_truncated, frozen=frozen, continuing=continuing, record=record,
                           capacity_queue=capacity_queue)
    finally:
        CRASH_GUARD.reset(crash_token)


def _finish_job(root, config, compile_cfg, job, target, observed, selected_route, cpath,
                content, source_truncated, *, frozen, continuing, record, capacity_queue):
    from memvane.settings import types as settings_types
    from memvane.wiki.compile import job_extraction
    from memvane.wiki.compile.backfill_work import CompileWork
    from memvane.wiki.compile.wiki_compile_worker import _extract_for_job, _publish_extracted, _LAST_REASON, _UNUSABLE_ANSWER

    source_revision = observed.revision
    answer = _extract_for_job(
        root, config, compile_cfg, job, target, source_revision, selected_route,
        content, source_truncated, frozen=frozen, continuing=continuing, record=record)
    if isinstance(answer, tuple):
        reason = _LAST_REASON.get()
        source_id = job_extraction.SOURCE_JOB_ID.get()
        if (selected_route is not None and source_id is not None and answer[0] and not answer[1] and reason in _UNUSABLE_ANSWER
                and not manual(job)):
            # These terminal outcomes follow a model response or a stalled paid entry.
            # 3: insert-if-absent; a competing receipt already records this revision.
            write(root, job, observed, failure_outcome(root, reason), attempt=source_id,
                                reason=reason)
        return answer
    result = _publish_extracted(
        root, (root / config.get("wikiPath", settings_types.WIKI_REL)).resolve(), compile_cfg, job, target, observed, answer, selected_route, cpath,
        frozen=frozen, continuing=continuing, capacity_queue=capacity_queue,
        source_truncated=source_truncated, record=record)
    if result[1] and not split_interrupted(root):
        # A returned publication deferral is known. Only an unreturned provider call spends the crash retry.
        checkpoint(root)
    if not isinstance(frozen, CompileWork) and (not result[1] or selected_route is None):
        # Rule 3: a CompileWork keeps its paid attempt until retention reaps the closed job.
        job_extraction.complete_extraction(root, job, target, source_revision, answer.engine)
    return result


def record_publication(root, job, observed, state, count, attempt, selected_route):
    if selected_route is None or attempt is None or job.get('_recheckRegeneration'):
        # A regeneration settles through its recheck receipt, not the revision's extraction result.
        return
    if manual(job) and (state.excluded_rejected or (count and not state.accepted_candidate)):
        return
    outcome = ('target_excluded' if state.excluded_rejected else
               'cards_written' if state.accepted_candidate else 'no_candidates')
    # 3: insert-if-absent; the first receipt of a revision wins and the cards are already published.
    write(root, job, observed, outcome, count=count, attempt=attempt)
