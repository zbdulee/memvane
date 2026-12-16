"""Bind a compile result to the exact raw bytes the worker observed."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from contextvars import ContextVar

from memvane.wiki.card.api import recovery_target
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import (PAID_ATTEMPT_KIND, SOURCE_EXTRACTION_RESULT_KIND, SOURCE_POLICY_OUTCOMES,
                                         SOURCE_RESULT_OUTCOMES, PipelineError, source_result_key)

POLICY_RESULTS = SOURCE_POLICY_OUTCOMES
REPLAY_LIMIT = 256 * 1024
# The reason an ordinal closes when its sources are allowed again and no saved candidate can replay it.
REPLAY_UNAVAILABLE = 'replay_unavailable'
# Marks a frozen answer built from receipt replays with their ordinals: it never pays for a split
# or another extraction, and a resumed job closes only the ordinals it holds.
REPLAY_MARK = '_policyReplay'
RECOVERY = ContextVar('source_policy_recovery', default=None)
CRASH_GUARD = ContextVar('source_revision_crash_guard', default=None)


@dataclass(frozen=True)
class PolicyRecovery:
    """The free replay of a receipt's saved candidates: no model call."""
    candidates: list
    ordinals: tuple


def policy_candidate(root, policy, result, candidate, ordinal):
    """Persist an ordinal, and replay data only if captured policy and lint permit it."""
    from memvane.settings.api import excluded_source
    from memvane.wiki.card import api as card
    from memvane.wiki.compile import wiki_compile
    target = result.get('targetPath')
    paths = result.get('sourcePaths', ())
    sources = candidate.get('sources')
    paths = [*paths, *(source.get('path') for source in (sources if isinstance(sources, list) else ())
                        if isinstance(source, dict) and source.get('kind') == 'file')]
    paths = sorted({path for path in paths if isinstance(path, str)})
    captured = recovery_target(root, target)
    entry = dict(ordinal=ordinal, target=target, image=captured[0] if captured else None, paths=paths)
    encoded = json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode('utf-8')
    if (len(encoded) <= REPLAY_LIMIT and not wiki_compile.has_secret_like(encoded.decode())
            and not any(excluded_source(path, policy) for path in paths)
            and (target is None or (captured is not None
                                    and card.card_sources_allowed(captured[1], policy, include_declared=True)))):
        entry['replay'] = candidate
    return entry


def _bound_replays(pending):
    """Keep ordinal metadata when a receipt cannot carry another replay."""
    remaining = REPLAY_LIMIT
    for item in pending:
        replay = item.get('replay')
        if replay is not None:
            size = len(json.dumps(replay, ensure_ascii=False).encode())
            if size <= remaining:
                remaining -= size
                continue
            del item['replay']
        item['replayState'] = 'replay_unavailable'
    return pending


def _replayable(item, image):
    """A saved candidate replays only onto the target image it was captured against."""
    return 'replay' in item and image == item['image']


def _replay_candidate(item):
    candidate = dict(item['replay'], targetPath=item['target'])
    if item['target'] is not None:
        # The writer refuses the candidate if the target moved; a frozen answer keeps this fence.
        candidate['_policyRecovery'] = dict(target=item['target'], image=item['image'], ordinal=item['ordinal'])
    return candidate


def settled(root, job, observed, *, count=0, attempt=None, work=None, **fields):
    """Close the replay's (or ``work``'s) ordinals before the claim ACK; the last one settles the receipt."""
    row = read(root, observed.revision)
    if row is None or row['payload']['outcome'] not in POLICY_RESULTS:
        return False
    ordinals = set(RECOVERY.get().ordinals if work is None else work)
    payload = row['payload']
    if not ordinals or not ordinals.issubset(item['ordinal'] for item in payload['pending']):
        raise PipelineError('policy_recovery_changed')
    pending = [item for item in payload['pending'] if item['ordinal'] not in ordinals]
    resolved = [*payload.get('resolved', ()), *(
        dict(ordinal=item['ordinal'], target=item['target'], reason=fields.get('reason'))
        for item in payload['pending'] if item['ordinal'] in ordinals)]
    if pending:
        fields['pending'] = pending
    if pending or len(resolved) > 1:
        fields['resolved'] = resolved
    outcome = payload['outcome'] if pending else 'policy_reconciled'
    # 1: a lost reconciliation would leave the ordinals open for another replay.
    if not write(root, job, observed, outcome, count=count, attempt=attempt, expected=row, **fields):
        raise PipelineError('policy_recovery_changed')
    return True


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


def recheck_publication(root, selected_route, remaining, source_id, *, prior):
    """Before each write, checkpoint the rest of the generation if the selected route moved.
    ``remaining`` holds the unpublished (ordinal, candidate) pairs, current first; ordinals are unique per job."""
    from memvane.wiki.workspace import api as workspace

    try:
        workspace.recheck(selected_route)
    except ValueError:
        rejected_after_extract(root, selected_route, [candidate for _, candidate in remaining], source_id,
                               ordinals=[ordinal for ordinal, _ in remaining], prior=prior)
        raise


def rejected_after_extract(root, selected_route, candidates, source_id, *, ordinals=None, prior=()):
    """Checkpoint the completed generation for its original route and revision."""
    from memvane.settings.api import SkipPaths
    from memvane.wiki.workspace import api as workspace

    guard = CRASH_GUARD.get()
    if guard is None:
        return
    current = workspace.selected(root)
    if current is None or workspace.route_identity(current) != workspace.route_identity(selected_route):
        return
    _, revision, blob = guard[:3]
    launching = SkipPaths.policy(root, selected_route[0]['recallSettings']['skipPaths'])
    ordinals = list(range(len(candidates)) if ordinals is None else ordinals)
    pending = [*prior, *_blocked_candidates(root, revision, launching, list(zip(ordinals, candidates)), len(prior))]
    started = min(ordinals, default=0) > 0
    outcome = 'source_excluded_after_extract' if pending else ('cards_written' if started else 'no_candidates')
    count = max([*ordinals, *(item['ordinal'] for item in prior)], default=-1) + 1
    result = dict(outcome=outcome, jobId=source_id, candidateCount=count,
                  pending=_bound_replays(pending), blobOid=blob)
    with pipeline.open_pipeline(root) as ledger:
        # 3: an exact competing receipt already owns this revision and its provider entry.
        ledger.write_source_result(revision, result)


def _blocked_candidates(root, revision, launching, pairs, held=0):
    from memvane.settings.types import MAX_CARDS_PER_SOURCE

    pending = []
    for ordinal, candidate in pairs[:max(0, MAX_CARDS_PER_SOURCE - held)]:
        if isinstance(candidate, dict):
            hint = candidate.get('targetPath')
            target = hint if recovery_target(root, hint) is not None else None
            result = dict(targetPath=target, sourcePaths=[revision['path']])
            pending.append(policy_candidate(root, launching, result, candidate, ordinal))
    return pending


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


def _frozen_replay(frozen):
    """The ordinals of a frozen receipt replay, or None for an extracted answer."""
    from memvane.wiki.compile.backfill_work import CorruptCheckpoint, FrozenWork

    if not isinstance(frozen, FrozenWork) or not frozen.has_answer:
        return None
    try:
        mark = frozen.answer().get(REPLAY_MARK)
    except CorruptCheckpoint:
        return None
    return mark if isinstance(mark, list) else None


def replayed(frozen):
    """True when the job publishes receipt replays (a free answer that never pays)."""
    return RECOVERY.get() is not None or _frozen_replay(frozen) is not None


def split_allowed(continuing, frozen):
    """A paid split runs once per job's CompileWork; a receipt replay never pays for one."""
    from memvane.wiki.compile.backfill_work import CompileWork
    return (not continuing or isinstance(frozen, CompileWork)) and not replayed(frozen)


def writer_terminal(root, job, observed, reason, source_id, frozen=None):
    """Record a writer ladder that closed the revision's durable answer; a lost checkpoint records nothing.

    ``frozen`` is the job's checkpoint when an owner stopped after its terminal: a replay closes its ordinals.
    """
    if source_id is None or reason == 'compile_checkpoint_corrupt':
        return
    held = None if RECOVERY.get() is not None else _frozen_replay(frozen)
    if RECOVERY.get() is not None:
        # 3: False means the receipt left its policy state; a changed row raises.
        settled(root, job, observed, reason=reason, attempt=source_id)
    elif held is not None:
        ordinals = _open_ordinals(root, observed, held)
        if ordinals:
            # 3: False means the receipt left its policy state; a changed row raises.
            settled(root, job, observed, reason=reason, attempt=source_id, work=ordinals)
    elif not manual(job):
        # 3: insert-if-absent; a competing receipt already records this revision's paid answer.
        write(root, job, observed, 'terminal_failure', attempt=source_id, reason=reason)


def writer_rejected(root, job, observed, work, previous_writes, verify_targets, cpath, source_id):
    from memvane.wiki.compile.wiki_compile_worker import bounded_failure

    cpath.append(bounded_failure('compile_failed', job, 'writer_rejected'))
    if (source_id is not None and job.get('partialCompile') is True and previous_writes is not None
            and capacity_writes(work) == previous_writes):
        if RECOVERY.get() is not None:
            # 3: False means the receipt left its policy state; a changed row raises.
            settled(root, job, observed, reason='writer_rejected', attempt=source_id)
        elif not manual(job):
            # 3: insert-if-absent; a competing receipt already records this revision's paid answer.
            write(root, job, observed, 'terminal_failure', attempt=source_id, reason='writer_rejected')
        return True, False, verify_targets
    job['partialCompile'] = True
    return False, True, verify_targets


def admit_job(root, config, job, observed, selected_route, claim, cpath, *, admitted):
    """Return (finished result, receipt replay, crash guard) for a claimed source job."""
    from memvane.wiki.compile.wiki_compile_worker import bounded_failure

    if selected_route is None or claim[0] is None or manual(job):
        return None, None, None
    try:
        if job.get('forceRecompile') is True:
            # A survivor refresh re-extracts for its shared card; an open policy receipt waits for a later job.
            receipt, recovery = read(root, observed.revision), None
        else:
            receipt, recovery = plan_job(root, config, job, observed, selected_route)
    except InvalidSourceReceipt:
        cpath.append(bounded_failure('skipped', job, 'source_extraction_result_invalid'))
        return (True, False, []), None, None
    # A job holding its own answer finishes it (a replay's candidates carry their target fence);
    # another job's receipt only stops a new extraction.
    if receipt and recovery is None and not admitted and job.get('forceRecompile') is not True:
        cpath.append(bounded_failure('skipped', job, 'source_extraction_recorded'))
        return (True, False, []), None, None
    # A survivor refresh re-extracts a recorded revision once per deleted co-source; the receipt stays first-wins.
    # A recorded revision has no crash slot left to share: the attempt's own entry slots bound it.
    return None, recovery, crash_guard(observed, *claim) if recovery is None and receipt is None else None


def account_rejection(root, selected_route, state, result, action, original, ordinal):
    """Record a skipPaths rejection for its receipt; True when a replay's target moved under the writer."""
    from memvane.settings.api import SkipPaths

    if action != 'rejected' or not isinstance(result, dict):
        return False
    if result.get('reason') == 'policy_recovery_target_changed':
        # Only a replay candidate carries the target fence; its ordinal closes with the job, unpaid.
        state.refresh_complete = False
        fence = original.get('_policyRecovery') if isinstance(original, dict) else None
        if isinstance(fence, dict) and type(fence.get('ordinal')) is int:
            state.replay_moved.append(fence['ordinal'])
        return True
    if result.get('reason') in ('source_folder_excluded', 'target_source_folder_excluded') and selected_route:
        policy = SkipPaths.policy(root, selected_route[0]['recallSettings']['skipPaths'])
        state.excluded_candidates.append(policy_candidate(root, policy, result, original, ordinal))
    return False


def finish_job(root, config, compile_cfg, job, target, observed, selected_route, cpath,
               content, source_truncated, *, frozen, continuing, record, capacity_queue, recovery, guard):
    held = _frozen_replay(frozen) if recovery is not None else None
    if held is not None:
        # A resumed job publishes its frozen answer: a frozen replay closes only the open ordinals it holds.
        # A frozen extracted answer is the one its receipt was cut from and publishes as the replay.
        ordinals = tuple(ordinal for ordinal in recovery.ordinals if ordinal in held)
        recovery = PolicyRecovery(recovery.candidates, ordinals) if ordinals else None
    token, crash_token = RECOVERY.set(recovery), CRASH_GUARD.set(guard)
    try:
        return _finish_job(root, config, compile_cfg, job, target, observed, selected_route, cpath,
                           content, source_truncated, frozen=frozen, continuing=continuing, record=record,
                           capacity_queue=capacity_queue)
    finally:
        CRASH_GUARD.reset(crash_token)
        RECOVERY.reset(token)


def _finish_job(root, config, compile_cfg, job, target, observed, selected_route, cpath,
                content, source_truncated, *, frozen, continuing, record, capacity_queue):
    from memvane.settings import types as settings_types
    from memvane.wiki.compile import job_extraction
    from memvane.wiki.compile.backfill_work import CompileWork
    from memvane.wiki.compile.wiki_compile_worker import _extract_for_job, _publish_extracted, _LAST_REASON, _UNUSABLE_ANSWER

    recovery = RECOVERY.get()
    source_revision = observed.revision
    if recovery is not None:
        # A replay calls no model: its candidates come from the receipt.
        answer = job_extraction.Extracted(job['engine'], None, {'_qmd': {'reasoningEffort': {'requested': None}}},
                                          {'candidates': recovery.candidates, REPLAY_MARK: list(recovery.ordinals)}, 0)
    else:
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
    if recovery is None and result[1] and not split_interrupted(root):
        # A returned publication deferral is known. Only an unreturned provider call spends the crash retry.
        checkpoint(root)
    if recovery is None and not isinstance(frozen, CompileWork) and (not result[1] or selected_route is None):
        # Rule 3: a CompileWork keeps its paid attempt until retention reaps the closed job.
        job_extraction.complete_extraction(root, job, target, source_revision, answer.engine)
    return result



def plan_job(root, config, job, observed, selected_route):
    """Return (receipt, free replay) and close the eligible ordinals no saved candidate can replay."""
    from memvane.settings.api import SkipPaths
    from memvane.wiki.card.api import eligible_recovery_targets

    revision = observed.revision
    row = read(root, revision)
    if row is None or row['payload']['outcome'] not in POLICY_RESULTS:
        return row, None
    policy = SkipPaths.policy(root, SkipPaths.for_generation(config, selected_route))
    eligible = eligible_recovery_targets(root, policy, row['payload'])
    if not eligible:
        return row, None
    verified = _verified_ordinals(root, selected_route[0], revision, eligible, policy)
    replays = [item for item, image in eligible if item['ordinal'] not in verified and _replayable(item, image)]
    spent = tuple(item['ordinal'] for item, image in eligible
                  if item['ordinal'] not in verified and not _replayable(item, image))
    for reason, ordinals in (('already_compiled_revision', verified), (REPLAY_UNAVAILABLE, spent)):
        # 1: a lost close keeps the ordinals open; the next job closes them again, unpaid.
        if ordinals and not settled(root, job, observed, reason=reason, work=ordinals):
            raise PipelineError('policy_recovery_changed')
    if verified or spent:
        row = read(root, revision)
    if not replays:
        return row, None
    return row, PolicyRecovery([_replay_candidate(item) for item in replays],
                               tuple(item['ordinal'] for item in replays))


def _verified_ordinals(root, decision, revision, eligible, policy):
    """The eligible ordinals whose target already holds a verified card of this revision."""
    from memvane.wiki.card import api as card

    pending = card.unresolved_pending_refreshes_strict(root)
    if pending is None:
        return ()
    other = frozenset(item['sourcePath'] for item in pending) - {revision['path']}
    verified = set()
    for target in {item['target'] for item, _ in eligible if item['target'] is not None}:
        captured = recovery_target(root, target)
        if captured is None:
            continue
        body = captured[1]
        revisions = card.frontmatter_source_revisions(card.frontmatter_block(body) or '')
        if (any(all(item.get(k) == revision[k] for k in ('path', 'collection', 'sha256', 'size'))
                for item in revisions) and card.verified_wiki_row({'body': body}, decision, other,
                                                                   source_skip_paths=policy)):
            verified.add(target)
    return tuple(item['ordinal'] for item, _ in eligible if item['target'] in verified)


def _open_ordinals(root, observed, ordinals):
    row = read(root, observed.revision)
    if row is None or row['payload']['outcome'] not in POLICY_RESULTS:
        return ()
    return tuple(item['ordinal'] for item in row['payload']['pending'] if item['ordinal'] in ordinals)


def record_publication(root, job, observed, state, count, attempt, selected_route):
    if selected_route is None or attempt is None or job.get('_recheckRegeneration'):
        # A regeneration settles through its recheck receipt, not the revision's extraction result.
        return
    recovery = RECOVERY.get()
    if recovery is not None or state.replay_moved:
        # A replay whose target moved under the writer closes like one that moved before planning;
        # a resumed frozen replay closes the moved ordinals still open on the receipt.
        held = recovery.ordinals if recovery is not None else _open_ordinals(root, observed, state.replay_moved)
        moved = tuple(ordinal for ordinal in held if ordinal in state.replay_moved)
        rest = tuple(ordinal for ordinal in held if ordinal not in moved)
        for reason, ordinals in ((REPLAY_UNAVAILABLE, moved), ('policy_reconciled', rest)):
            if ordinals:
                # 3: False means the receipt left its policy state; a changed row raises.
                settled(root, job, observed, count=count, attempt=attempt, reason=reason, work=ordinals)
        return
    if manual(job) and (state.excluded_rejected or (count and not state.accepted_candidate)):
        return
    outcome = ('target_excluded' if state.excluded_rejected else
               'cards_written' if state.accepted_candidate else 'no_candidates')
    # 3: insert-if-absent; the first receipt of a revision wins and the cards are already published.
    write(root, job, observed, outcome, count=count, attempt=attempt, pending=_bound_replays(state.excluded_candidates))
