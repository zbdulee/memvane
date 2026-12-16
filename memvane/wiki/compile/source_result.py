"""Bind a compile result to the exact raw bytes the worker observed."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from contextvars import ContextVar
from pathlib import Path

from memvane.wiki.card.api import recovery_target
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import (PAID_ATTEMPT_KIND, SOURCE_EXTRACTION_RESULT_KIND, SOURCE_POLICY_OUTCOMES,
                                         SOURCE_RESULT_OUTCOMES, PipelineError, policy_recovery_prefix,
                                         source_result_key)

POLICY_RESULTS = SOURCE_POLICY_OUTCOMES
REPLAY_LIMIT = 256 * 1024
RECOVERY = ContextVar('source_policy_recovery', default=None)
CRASH_GUARD = ContextVar('source_revision_crash_guard', default=None)


@dataclass(frozen=True)
class PolicyRecovery:
    receipt: dict
    candidates: list
    targets: dict
    ordinals: tuple
    revision: dict

    @property
    def answered_group(self):
        binding = self.receipt['payload'].get('recovery') or {}
        return binding.get('answered') is True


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


def plan_recovery(root, policy, receipt, revision):
    from memvane.wiki.card.api import eligible_recovery_targets

    payload = receipt['payload']
    binding = payload.get('recovery')
    eligible = eligible_recovery_targets(root, policy, payload)
    if not eligible:
        return None
    if binding and binding.get('answered'):
        candidates = [candidate for item, _ in eligible for candidate in item.get('paidReplay', ())]
        return PolicyRecovery(receipt, candidates, {item['target']: image for item, image in eligible},
                              tuple(item['ordinal'] for item, _ in eligible), revision)
    replays = [(item, image) for item, image in eligible if 'replay' in item and image == item['image']]
    if replays and binding is None:
        group = replays
    else:
        named = eligible[0][0]['target'] is not None
        group = [(item, image) for item, image in eligible if (item['target'] is not None) == named]
        replays = []
    candidates = [dict(item['replay'], targetPath=item['target']) for item, _ in replays]
    return PolicyRecovery(receipt, candidates, {item['target']: image for item, image in group},
                          tuple(item['ordinal'] for item, _ in group), revision)


def bind_recovery_target(candidate, recovery):
    candidate.pop('_policyRecovery', None)
    if recovery is None or None in recovery.targets:
        return True
    if len(recovery.targets) == 1 and not recovery.answered_group:
        target = next(iter(recovery.targets))
    else:
        target = candidate.get('targetPath')
    if not isinstance(target, str) or target not in recovery.targets:
        return False
    candidate['targetPath'] = target
    candidate['_policyRecovery'] = dict(target=target, image=recovery.targets[target])
    return True


def publication_candidates(root, selected_route, candidates, max_cards, frozen):
    work = RECOVERY.get()
    if work is None:
        return candidates
    if work.answered_group:
        return work.candidates
    if frozen is not None and not work.candidates and len(work.targets) > 1:
        _checkpoint_group(root, selected_route, candidates[:max_cards], work)
    return candidates


def _checkpoint_group(root, selected_route, candidates, work):
    """Bind each safe part of a named recovery answer before publishing its first card."""
    from memvane.settings.api import SkipPaths

    row = read(root, work.revision)
    if row is None:
        raise PipelineError('policy_recovery_changed')
    payload = row['payload']
    binding = payload.get('recovery')
    if binding is None or binding.get('answered') or not set(work.ordinals).issubset(binding['ordinals']):
        raise PipelineError('policy_recovery_changed')
    policy = SkipPaths.policy(root, selected_route[0]['recallSettings']['skipPaths'], physical=True)
    pending = [dict(item) for item in payload['pending']]
    for item in pending:
        if item['ordinal'] in work.ordinals:
            _capture_group_target(root, policy, work, item, candidates)
    with pipeline.open_pipeline(root) as ledger:
        # 1: the paid answer's replay must be durable before its first card is published.
        if not ledger.write_source_result(work.revision, dict(payload, pending=pending,
                                          recovery=dict(binding, answered=True)), expected=row):
            raise PipelineError('policy_recovery_changed')


def _capture_group_target(root, policy, work, item, candidates):
    target = item['target']
    replays = []
    paths = set(item['paths'])
    for candidate in candidates:
        if not isinstance(candidate, dict) or candidate.get('targetPath') != target:
            continue
        entry = policy_candidate(root, policy, dict(targetPath=target, sourcePaths=item['paths']),
                                 candidate, item['ordinal'])
        paths.update(entry['paths'])
        if 'replay' in entry and entry['image'] == work.targets[target]:
            replays.append(entry['replay'])
    item.update(paths=sorted(paths), paidReplay=replays)


def recovery_attempt_key(binding, proof):
    """The paid-attempt key of a reserved recovery: the binding's first job, engine and group."""
    return policy_recovery_prefix(dict(outcome='target_excluded', recovery=binding)) + proof


def reserve(root, work, engine, job_id, claim_token=None):
    """Keep the original provider entry identity across replacement source jobs."""
    with pipeline.open_pipeline(root) as ledger:
        if claim_token is not None and not ledger.owns_source_claim(job_id, claim_token):
            raise PipelineError('source_admission_changed')
        key = source_result_key(work.revision)
        row = ledger.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key)
        if row is None or row['payload']['outcome'] not in POLICY_RESULTS:
            raise PipelineError('policy_recovery_changed')
        payload = row['payload']
        binding = payload.get('recovery')
        pending_ordinals = {item['ordinal'] for item in payload['pending']}
        if binding is None:
            binding = dict(engine=engine, jobId=job_id, ordinals=list(work.ordinals))
        elif tuple(i for i in binding['ordinals'] if i in pending_ordinals) != work.ordinals:
            raise PipelineError('policy_recovery_changed')
        for target, image in work.targets.items():
            if target is not None and (recovery_target(root, target) or (None,))[0] != image:
                raise PipelineError('policy_recovery_changed')
        images = list(map(list, work.targets.items()))
        if binding.get('images') != images:
            binding = dict(binding, images=images)
            # 1: dispatch requires the same durable group, provider key and observed target images.
            if not ledger.write_source_result(work.revision, dict(payload, recovery=binding), expected=row,
                                              claim=(job_id, claim_token)):
                raise PipelineError('policy_recovery_changed')
        return binding


def settled(root, job, observed, *, count=0, attempt=None, work=None, **fields):
    """Commit recovery state before the claim ACK can retire its paid entry."""
    row = read(root, observed.revision)
    if row is None or row['payload']['outcome'] not in POLICY_RESULTS:
        return False
    work = RECOVERY.get() if work is None else work
    payload = row['payload']
    ordinals = set(work.ordinals)
    if not ordinals or not ordinals.issubset(item['ordinal'] for item in payload['pending']):
        raise PipelineError('policy_recovery_changed')
    pending = [item for item in payload['pending'] if item['ordinal'] not in ordinals]
    resolved = [*payload.get('resolved', ()), *(
        dict(ordinal=item['ordinal'], target=item['target'], reason=fields.get('reason'))
        for item in payload['pending'] if item['ordinal'] in ordinals)]
    if pending:
        fields['pending'] = pending
        binding = payload.get('recovery')
        if binding and any(item['ordinal'] in binding['ordinals'] for item in pending):
            fields['recovery'] = binding
    if pending or len(resolved) > 1:
        fields['resolved'] = resolved
    outcome = payload['outcome'] if pending else 'policy_reconciled'
    # 1: a lost reconciliation would leave the ordinals open for another paid recovery.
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


RECOVERY_TERMINAL = frozenset(('invalid_extractor_json', 'missing_candidates',
                               'policy_recovery_interrupted', 'policy_recovery_transport_exhausted'))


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
    """A paid split runs once per job's CompileWork; a policy recovery never pays for one."""
    from memvane.wiki.compile.backfill_work import CompileWork
    return (not continuing or isinstance(frozen, CompileWork)) and RECOVERY.get() is None


def writer_terminal(root, job, observed, reason, source_id):
    """Record a writer ladder that closed the revision's durable answer; a lost checkpoint records nothing."""
    if source_id is None or reason == 'compile_checkpoint_corrupt':
        return
    if RECOVERY.get() is not None:
        # 3: False means the receipt left its policy state; a changed row raises.
        settled(root, job, observed, reason=reason, attempt=source_id)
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


def admit_job(root, config, job, observed, selected_route, claim, cpath, *, admitted, held=None):
    """Return (finished result, policy recovery, crash guard) for a claimed source job.

    ``held`` is the policy recovery a job's CompileWork answered: the targets and images it was paid for.
    """
    from memvane.wiki.compile.wiki_compile_worker import bounded_failure

    if selected_route is None or claim[0] is None or manual(job):
        return None, None, None
    try:
        if job.get('forceRecompile') is True:
            # A survivor refresh re-extracts for its shared card; an open policy recovery waits for a later job.
            receipt, recovery = read(root, observed.revision), None
        else:
            receipt, recovery = plan_job(root, config, job, observed, selected_route)
    except InvalidSourceReceipt:
        cpath.append(bounded_failure('skipped', job, 'source_extraction_result_invalid'))
        return (True, False, []), None, None
    if admitted and held is not None and not _held_recovery_applies(recovery, held):
        return _close_held_recovery(root, job, observed, held, claim[0], cpath), None, None
    # A job holding its own paid answer finishes it; another job's receipt only stops a new extraction.
    if receipt and recovery is None and not admitted and job.get('forceRecompile') is not True:
        cpath.append(bounded_failure('skipped', job, 'source_extraction_recorded'))
        return (True, False, []), None, None
    # A survivor refresh re-extracts a recorded revision once per deleted co-source; the receipt stays first-wins.
    # A recorded revision has no crash slot left to share: the attempt's own entry slots bound it.
    return None, recovery, crash_guard(observed, *claim) if recovery is None and receipt is None else None


_ABSENT = object()


def _held_recovery_applies(recovery, held):
    """A held recovery answer is written only to the targets and images it was answered for."""
    if recovery is None:
        return False
    images = {target: image for target, image in held['targets']}
    return (set(recovery.ordinals) <= set(held['ordinals'])
            and all(images.get(target, _ABSENT) == image for target, image in recovery.targets.items()))


def _close_held_recovery(root, job, observed, held, source_id, cpath):
    from types import SimpleNamespace
    from memvane.wiki.compile.wiki_compile_worker import bounded_failure

    row = read(root, observed.revision)
    reason = 'source_extraction_recorded'
    if row is not None and row['payload']['outcome'] in POLICY_RESULTS:
        pending = {item['ordinal'] for item in row['payload']['pending']}
        ordinals = tuple(ordinal for ordinal in held['ordinals'] if ordinal in pending)
        if ordinals:
            # 1: the paid answer is spent; an open ordinal would admit another paid recovery.
            settled(root, job, observed, reason='policy_recovery_target_changed', attempt=source_id,
                    work=SimpleNamespace(ordinals=ordinals))
            reason = 'policy_recovery_target_changed'
    cpath.append(bounded_failure('skipped', job, reason))
    return True, False, []


def recovery_engines(recovery, engine, engines):
    """A policy recovery stays on the engine its receipt reserved."""
    if recovery is None:
        return engine, engines
    reserved = recovery.receipt['payload'].get('recovery')
    engine = reserved['engine'] if reserved else engines[0]
    return engine, (engine,)


def account_rejection(root, selected_route, state, result, action, original, ordinal):
    """Record a skipPaths rejection for its receipt; True when a recovery target moved under the writer."""
    from memvane.settings.api import SkipPaths

    if action != 'rejected' or not isinstance(result, dict):
        return False
    if RECOVERY.get() is not None and result.get('reason') == 'policy_recovery_target_changed':
        state.refresh_complete = False
        return True
    if result.get('reason') in ('source_folder_excluded', 'target_source_folder_excluded') and selected_route:
        policy = SkipPaths.policy(root, selected_route[0]['recallSettings']['skipPaths'])
        state.excluded_candidates.append(policy_candidate(root, policy, result, original, ordinal))
    return False


def finish_job(root, config, compile_cfg, job, target, observed, selected_route, cpath,
               content, source_truncated, *, frozen, continuing, record, capacity_queue, recovery, guard):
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
    if recovery is not None and isinstance(frozen, CompileWork) and not frozen.has_answer:
        # Saved with the answer: a resumed job writes it only to these targets and images (admit_job).
        frozen.state['policyRecovery'] = dict(ordinals=list(recovery.ordinals),
                                              targets=[[target, image] for target, image in recovery.targets.items()])
    if recovery is not None and (recovery.candidates or recovery.answered_group):
        answer = job_extraction.Extracted(job['engine'], None,
            {'_qmd': {'reasoningEffort': {'requested': None}}}, {'candidates': recovery.candidates}, 0)
    else:
        answer = _extract_for_job(
            root, config, compile_cfg, job, target, source_revision, selected_route,
            content, source_truncated, frozen=frozen, continuing=continuing, record=record)
    if isinstance(answer, tuple):
        reason = _LAST_REASON.get()
        source_id = job_extraction.SOURCE_JOB_ID.get()
        if recovery is not None and answer[0] and not answer[1] and reason in RECOVERY_TERMINAL:
            if settled(root, job, observed, reason=reason, attempt=source_id):
                from memvane.diagnostics import api as diagnostics
                diagnostics.emit('wiki.compile.policy_recovery', decision=selected_route[0],
                                 outcome='settled', reason=reason)
        elif (selected_route is not None and source_id is not None and answer[0] and not answer[1] and reason in _UNUSABLE_ANSWER
              and recovery is None and not manual(job)):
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
    from memvane.settings.api import SkipPaths

    revision = observed.revision
    row = read(root, revision)
    if row is None or row['payload']['outcome'] not in POLICY_RESULTS:
        return row, None
    policy = SkipPaths.policy(root, SkipPaths.for_generation(config, selected_route))
    recovery = plan_recovery(root, policy, row, revision)
    if recovery is not None and not recovery.answered_group:
        proven = _verified_ordinals(root, selected_route[0], recovery, policy)
        if proven:
            # 1: retire only the named ordinals with a current verified image.
            if not settled(root, job, observed, reason='already_compiled_revision', work=proven):
                raise PipelineError('policy_recovery_changed')
            row = read(root, revision)
            recovery = (plan_recovery(root, policy, row, revision)
                        if row and row['payload']['outcome'] in POLICY_RESULTS else None)
    return row, recovery


def _verified_ordinals(root, decision, recovery, policy):
    from memvane.wiki.card import api as card

    revision = recovery.revision
    pending = card.unresolved_pending_refreshes_strict(root)
    if pending is None:
        return None
    other = frozenset(item['sourcePath'] for item in pending) - {revision['path']}
    verified = {}
    for target in recovery.targets:
        captured = recovery_target(root, target)
        if captured is None:
            continue
        image, body = captured
        revisions = card.frontmatter_source_revisions(card.frontmatter_block(body) or '')
        if (any(all(item.get(k) == revision[k] for k in ('path', 'collection', 'sha256', 'size'))
                for item in revisions) and card.verified_wiki_row({'body': body}, decision, other,
                                                                   source_skip_paths=policy)):
            verified[target] = image
    items = recovery.receipt['payload']['pending']
    ordinals = tuple(item['ordinal'] for item in items
                     if item['ordinal'] in recovery.ordinals and item['target'] in verified)
    return PolicyRecovery(recovery.receipt, [], verified, ordinals, revision) if ordinals else None


def record_publication(root, job, observed, state, count, attempt, selected_route):
    if selected_route is None or attempt is None or job.get('_recheckRegeneration'):
        # A regeneration settles through its recheck receipt, not the revision's extraction result.
        return
    if RECOVERY.get() is not None:
        # 3: False means the receipt left its policy state; a changed row raises.
        settled(root, job, observed, count=count, attempt=attempt, reason='policy_reconciled')
        return
    if manual(job) and (state.excluded_rejected or (count and not state.accepted_candidate)):
        return
    outcome = ('target_excluded' if state.excluded_rejected else
               'cards_written' if state.accepted_candidate else 'no_candidates')
    # 3: insert-if-absent; the first receipt of a revision wins and the cards are already published.
    write(root, job, observed, outcome, count=count, attempt=attempt, pending=_bound_replays(state.excluded_candidates))
