"""Ledger checkpoints of a frozen backfill item: its source bytes, paid answer and sibling writes.

One ``backfill_checkpoints`` row per binding (source job + cohort item). Each stage
change rewrites the row in one transaction, so a crash leaves either the previous
stage or the next one; the paid answer is never stored without its stage.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import time

from memvane.kernel.atomic_rename import canonical_json_bytes
from memvane.settings import api as settings
from memvane.wiki.compile.capacity import BUDGET, HOLD
from memvane.wiki.pipeline.types import CAPACITY_ANSWER_KIND, SOURCE_ENQUEUED_NS
from memvane.wiki.workspace.types import SOURCE_QUEUE

LIMIT = 8 * 1024 * 1024
STAGES = ('claimed', 'siblings')
WRITER_DELAYS = (30, 120, 600)
_RESPONSE_FINDINGS = frozenset(('missing_title', 'missing_summary', 'unsafe_target_path',
                                'transcript_like', 'too_many_lines'))
_BEFORE_JUDGE = frozenset(('unsafe_managed_path', 'unsafe_compile_path', 'card_write_lock_acquire_failed',
                            'pipeline_migration_pending', 'pending_refresh_unknown', 'discard_intent_pending',
                            'source_policy_unavailable'))
_COMPLETE_ACTIONS = frozenset(('created', 'updated', 'candidate', 'merge-needed'))


class CorruptCheckpoint(OSError):
    """A checkpoint whose stored proof or answer cannot be used."""


def writer_disposition(result):
    if not isinstance(result, dict):
        return 'writer_process_failed'
    action, reason = result.get('action'), result.get('reason')
    findings = result.get('findings')
    findings = frozenset(item for item in findings if isinstance(item, str)) if isinstance(findings, list) else ()
    if not isinstance(action, str):
        return 'writer_process_failed'
    reason = reason if isinstance(reason, str) else None
    if (reason in _BEFORE_JUDGE or 'discard_intent_pending' in findings
            or action in ('capacity-deferred', 'split-required')):
        return 'before_judge'
    if action == 'rejected' and 'secret_like' not in findings and _RESPONSE_FINDINGS.intersection(findings):
        return 'response_rejected'
    if action in _COMPLETE_ACTIONS or 'secret_like' in findings or reason in (
            'source_folder_excluded', 'target_source_folder_excluded'):
        return 'complete'
    return 'writer_write_failed' if action in ('write-failed', 'rejected', 'conflict', 'deferred') else 'writer_process_failed'


def writer_control(state, frozen, result, action):
    if frozen is None or not isinstance(result, dict):
        return False
    reason = result.get('reason')
    if action == 'writer-terminal' or reason == 'regeneration_input_changed':
        state.writer_terminal = reason
    elif action == 'response-rejected':
        state.response_rejected = True
    elif reason in ('writer_retry_wait', 'unsafe_compile_path', 'unsafe_managed_path',
                    'pipeline_migration_pending', 'pending_refresh_unknown', 'card_write_lock_acquire_failed',
                    'source_policy_unavailable'):
        state.writer_wait = reason
    return checkpoint_waits(state)


def checkpoint_waits(state):
    return bool(state.writer_wait or state.writer_terminal or state.response_rejected)


def terminal_source_work(work, job, record):
    reason = work.state.get('terminalReason') if work is not None else None
    if reason:
        if not any(item.get('action') in _COMPLETE_ACTIONS for item in work.state['results'].values()):
            # A normal job can settle a dispatched cohort item for the same revision.
            job['_backfillSkipped'] = True
        record('compile_failed', reason)
    return bool(reason)


def open_compile_work(root, job, revision, source_claim, existing):
    if existing is not None or not all(source_claim):
        return existing
    directory = settings.compile_dir(root)
    if directory is None:
        raise OSError('compile_paths_unavailable')
    return CompileWork.open(directory / SOURCE_QUEUE, job, revision, source_claim)


def needs_capacity_work(work, capacity_queue, job):
    return (work is None or isinstance(work, CompileWork) and not work.has_answer) and (
        capacity_queue is not None and BUDGET in job)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def _store(queue, *, readonly=False):
    from memvane.wiki.pipeline import api as pipeline
    return pipeline.open_pipeline_dir(queue.parent, readonly=readonly)


def _source_binding(job):
    return {key: value for key, value in job.items() if key not in (
        'partialCompile', '_processedContentRevision', '_fallbackAttempts', '_requeue_count',
        '_backfillSkipped', '_sourceProofRetry', HOLD, BUDGET)}


def _source_alias_binding(job):
    binding = _source_binding(job)
    binding.pop(SOURCE_ENQUEUED_NS, None)
    return binding


class FrozenWork:
    """The compile run lock serializes this frozen item's source and candidate evidence."""

    @classmethod
    def open(cls, queue, text, job, frozen_item, *, resume_only):
        source_job = _source_binding(job)
        binding = {'sourceJob': source_job, 'cohort': list(frozen_item)}
        key = digest(canonical_json_bytes(binding))
        alias_source_job = _source_alias_binding(source_job)
        try:
            with _store(queue) as store:
                row = store.backfill_checkpoint(key)
                aliases = [(old, old_binding) for old, old_binding in
                           store.backfill_checkpoint_bindings(binding['cohort'])
                           if old != key and isinstance(old_binding.get('sourceJob'), dict)
                           and _source_alias_binding(old_binding['sourceJob']) == alias_source_job]
                if aliases and (row is None or row['image'] is None):
                    old, old_binding = aliases[0]
                    work = cls(queue, old, text, old_binding, store.backfill_checkpoint(old), store)
                    work.key, work.binding = key, binding
                    work.state['binding'] = binding
                    store.put_backfill_checkpoint(key, work.state, work.raw, work.image,
                                                  superseded=[old for old, _ in aliases])
                    return work
                if aliases:
                    store.put_backfill_checkpoint(key, row['state'], row['raw'], row['image'],
                                                  superseded=[old for old, _ in aliases])
                if row is None and resume_only:
                    return None
                return cls(queue, key, text, binding, row, store)
        except (ValueError, sqlite3.Error) as exc:
            raise OSError('backfill checkpoint unavailable') from exc

    def __init__(self, queue, key, text, binding, row, store):
        self.queue = queue
        self.key = key
        self.binding = binding
        self.source = (text + '\n').encode()
        self.revision = binding['cohort'][2]
        self.image = None
        self.source_claim = None
        if row is not None:
            state, raw, self.image = row['state'], row['raw'], row['image']
            if (not isinstance(state, dict)
                    or state.get('version') != 1
                    or state.get('binding') != binding
                    or state.get('rawDigest') != digest(raw)
                    or state.get('rawLength') != len(raw)
                    or state.get('stage') not in STAGES
                    or not isinstance(state.get('results'), dict)
                    or not isinstance(state.get('engine'), str)
                    or (state['stage'] == 'siblings' and self.image is None)):
                raise CorruptCheckpoint('unrecognized frozen backfill work')
            self.raw = raw
            self.state = state
        else:
            self.raw = self.source
            self.state = {'version': 1, 'binding': binding, 'stage': 'claimed',
                          'engine': binding['sourceJob'].get('engine', ''),
                          'rawLength': len(self.source), 'rawDigest': digest(self.source),
                          'results': {}, 'next': 'native_extractor'}
            if store is not None:
                store.put_backfill_checkpoint(self.key, self.state, self.raw)
        if self.has_answer:
            self.answer()

    def _save(self):
        try:
            with _store(self.queue) as store:
                if self.source_claim and 'sourceJobId' not in self.binding:
                    self.state['sourceJobId'] = self.source_claim[0]
                # Rule 1: the caller must retain its claim and store the whole transition.
                store.put_backfill_checkpoint(self.key, self.state, self.raw, self.image,
                                              source_claim=self.source_claim)
        except (ValueError, sqlite3.Error) as exc:
            raise OSError('backfill checkpoint write failed') from exc

    @property
    def has_answer(self):
        return self.state.get('stage') == 'siblings'

    def prepare(self, extracted, engine):
        if not self.has_answer:
            image = canonical_json_bytes(extracted)
            if len(image) > LIMIT:
                raise OSError('frozen answer exceeds pass budget')
            self.image = image
            self.state.update(stage='siblings', engine=engine, next='native_writer', imageDigest=digest(image))
            self._save()
        return self.answer()

    def answer(self):
        if self.image is None or digest(self.image) != self.state.get('imageDigest'):
            raise CorruptCheckpoint('frozen answer checksum mismatch')
        try:
            answer = json.loads(self.image)
        except ValueError as exc:
            raise CorruptCheckpoint('invalid frozen answer') from exc
        if not isinstance(answer, dict) or not isinstance(answer.get('candidates'), list):
            raise CorruptCheckpoint('invalid frozen answer')
        return answer

    def split_answer(self):
        return self.state.get('splitAnswer')

    def remember_split(self, extracted, reason):
        if len(canonical_json_bytes([extracted, reason])) > LIMIT:
            self.state['splitAnswer'] = [None, 'split_exceeds_pass_budget']
        else:
            self.state['splitAnswer'] = [extracted, reason]
        self._save()

    def settled(self):
        # A settled item and a missing checkpoint open alike (resume_only: None; otherwise a
        # fresh claim), so the row goes at once.
        try:
            with _store(self.queue) as store:
                store.delete_backfill_checkpoint(self.key)
        except (ValueError, sqlite3.Error) as exc:
            raise OSError('backfill checkpoint delete failed') from exc

    def writer_ticket(self, key):
        sibling = key if isinstance(self, CompileWork) else self.state['writerAttempts'][key].get('ticket')
        return f'{self.key}:{sibling}' if sibling else None

    def write_sibling(self, key, writer):
        if key in self.state['results']:
            return self.state['results'][key]
        attempts = self.state.setdefault('writerAttempts', {})
        previous = attempts.get(key, {})
        count = previous.get('count', 0)
        ticket = self.writer_ticket(key) if count else None
        if ticket is not None:
            with _store(self.queue, readonly=True) as store:
                committed = store.compile_sibling_result(ticket)
            if committed is not None:
                self.state['results'][key] = committed
                del attempts[key]
                self._save()  # Rule 1: replay this effect instead of calling the writer again.
                return committed
        now = time.time()
        if previous.get('due', 0) > now:
            return {'action': 'deferred', 'reason': 'writer_retry_wait', 'nextDue': previous['due']}
        if count > len(WRITER_DELAYS):
            return {'action': 'writer-terminal', 'reason': previous.get('failure', 'writer_process_failed')}
        step = {'count': count + 1, 'due': now + WRITER_DELAYS[count] if count < len(WRITER_DELAYS) else 0}
        if self.source_claim and not isinstance(self, CompileWork):
            # A new source job can produce the same answer under the same capacity binding.
            step['ticket'] = previous.get('ticket') or digest(canonical_json_bytes([self.source_claim[0], key]))
        attempts[key] = step
        self._save()  # Rule 1: store the reservation before the child can reach the judge.
        result = self._run_writer(key, writer, attempts, previous, step)
        self._save()  # Rule 1: a slot or completed result applies only after commit.
        return result

    def _run_writer(self, key, writer, attempts, previous, step):
        try:
            result = writer()
        except (OSError, subprocess.SubprocessError):
            result = None
        outcome = writer_disposition(result)
        if outcome == 'before_judge':
            if previous:
                attempts[key] = previous
            else:
                del attempts[key]
        elif outcome == 'complete':
            self.state['results'][key] = result
            del attempts[key]
        elif outcome == 'response_rejected':
            if isinstance(self, CompileWork):
                return {'action': 'response-rejected', 'findings': result.get('findings')}
            return {'action': 'writer-terminal', 'reason': 'writer_response_rejected'}
        else:
            step['failure'] = outcome
            if step['due']:
                step['due'] = time.time() + WRITER_DELAYS[step['count'] - 1]
                result = {'action': 'deferred', 'reason': 'writer_retry_wait', 'nextDue': step['due']}
            else:
                result = {'action': 'writer-terminal', 'reason': outcome}
        return result


class CompileWork(FrozenWork):
    """The answer and write progress owned by one claimed source revision."""

    @classmethod
    def open(cls, queue, job, revision, source_claim):
        job_id, _ = source_claim
        binding = {
            'sourceJobId': job_id,
            'sourceJob': {},
            'cohort': ['compile-source', job.get('selectedRoute'), revision['sha256']],
        }
        key = digest(canonical_json_bytes(binding))
        corrupt = False
        try:
            with _store(queue) as store:
                try:
                    work = cls(queue, key, '', binding, store.backfill_checkpoint(key), None)
                except (CorruptCheckpoint, json.JSONDecodeError):
                    work = cls(queue, key, '', binding, None, None)
                    corrupt = True
        except (ValueError, sqlite3.Error) as exc:
            raise OSError('compile checkpoint unavailable') from exc
        work.source_claim = source_claim
        if corrupt:
            work.state['terminalReason'] = 'compile_checkpoint_corrupt'
            work._save()  # Rule 1: keep this failure across settlement retries without re-extracting.
        return work

    def invalidate(self, reason=None):
        self.state.update(stage='claimed', next='native_extractor', rejected=True, terminalReason=reason)
        for field in ('imageDigest', 'splitAnswer', 'writerAttempts'):
            self.state.pop(field, None)
        self.image = None
        self._save()

    def begin_split(self, partition):
        self.state['splitUsed'] = True
        self.state['splitPartition'] = partition
        self._save()

    def release_split(self):
        self.state.pop('splitUsed', None)
        self._save()


class CapacityWork(FrozenWork):
    """A compile answer that released backfill retention cannot delete."""

    @classmethod
    def open(cls, queue, job, revision, *, resume_only, source_claim=None):
        scope = {'route': job.get('selectedRoute'),
                 'source': [revision['collection'], revision['path']], 'revision': revision['sha256']}
        binding = {'sourceJob': {}, 'cohort': ['wiki-capacity', scope, revision['sha256']]}
        key = digest(canonical_json_bytes(binding))

        def resume(row):
            work = cls(queue, key, '', binding, row, None)
            work.source_claim = source_claim
            return work

        try:
            with _store(queue, readonly=True) as store:
                saved = store.get_suppression(CAPACITY_ANSWER_KIND, key)
                if saved is not None:
                    payload = saved['payload']
                    if saved['bodyHash'] != revision['sha256'] or payload['scope'] != scope:
                        raise OSError('capacity checkpoint identity changed')
                    row = {'state': payload['state'], 'raw': b'\n',
                           'image': payload['answer'].encode('utf-8')}
                    return resume(row)
                legacy = store.backfill_checkpoint(key)
            if legacy is not None and legacy['image'] is not None:
                work = resume(legacy)
                work._save(legacy=True)
                return work
        except FileNotFoundError:
            pass
        except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            raise OSError('capacity checkpoint unavailable') from exc
        return None if resume_only else resume(None)

    def _save(self, *, legacy=False):
        if self.source_claim:
            self.state['sourceJobId'] = self.source_claim[0]
        payload = {'scope': self.binding['cohort'][1], 'state': self.state,
                   'answer': self.image.decode('utf-8')}
        try:
            with _store(self.queue) as store:
                # Rule 1: retain claim authority through reservation, reply and legacy adoption.
                store.put_capacity_checkpoint(self.key, self.revision, payload,
                                              source_claim=self.source_claim, legacy=legacy)
        except (ValueError, sqlite3.Error) as exc:
            raise OSError('capacity checkpoint write failed') from exc


def prepare_writer_answer(root, job, revision, answer, work, capacity_queue, *, source_claim=None):
    if needs_capacity_work(work, capacity_queue, job):
        if settings.compile_dir(root, create=True) != capacity_queue.parent:
            return None, None
        work = CapacityWork.open(capacity_queue, job, revision, resume_only=False, source_claim=source_claim)
    # Rule 1: a successful extraction survives writer-only replays.
    return work, work.prepare(answer.answer, answer.engine) if work is not None else answer.answer
