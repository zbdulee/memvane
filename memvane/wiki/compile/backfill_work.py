"""Ledger checkpoints of a frozen backfill item: its source bytes, paid answer and sibling writes.

One ``backfill_checkpoints`` row per binding (source job + cohort item). Each stage
change rewrites the row in one transaction, so a crash leaves either the previous
stage or the next one; the paid answer is never stored without its stage.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from memvane.kernel.atomic_rename import canonical_json_bytes
from memvane.wiki.compile.capacity import BUDGET, HOLD
from memvane.wiki.pipeline.types import CAPACITY_ANSWER_KIND, SOURCE_ENQUEUED_NS

LIMIT = 8 * 1024 * 1024
STAGES = ('claimed', 'siblings')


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
        if row is not None:
            state, raw, self.image = row['state'], row['raw'], row['image']
            if (state.get('version') != 1
                    or state.get('binding') != binding
                    or state.get('rawDigest') != digest(raw)
                    or state.get('rawLength') != len(raw)
                    or state.get('stage') not in STAGES
                    or not isinstance(state.get('results'), dict)
                    or not isinstance(state.get('engine'), str)
                    or (state['stage'] == 'siblings' and self.image is None)):
                raise OSError('unrecognized frozen backfill work')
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
                store.put_backfill_checkpoint(self.key, self.state, self.raw, self.image)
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
            raise OSError('frozen answer checksum mismatch')
        return json.loads(self.image)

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

    def write_sibling(self, key, writer):
        if key in self.state['results']:
            return self.state['results'][key]
        result = writer()
        if isinstance(result, dict) and result.get('action') in ('created', 'updated', 'candidate',
                                                                 'merge-needed'):
            self.state['results'][key] = result
            self._save()
        return result


class CapacityWork(FrozenWork):
    """A compile answer that released backfill retention cannot delete."""

    @classmethod
    def open(cls, queue, job, revision, *, resume_only):
        scope = {'route': job.get('selectedRoute'),
                 'source': [revision['collection'], revision['path']], 'revision': revision['sha256']}
        binding = {'sourceJob': {}, 'cohort': ['wiki-capacity', scope, revision['sha256']]}
        key = digest(canonical_json_bytes(binding))
        try:
            with _store(queue, readonly=True) as store:
                saved = store.get_suppression(CAPACITY_ANSWER_KIND, key)
                if saved is not None:
                    payload = saved['payload']
                    if saved['bodyHash'] != revision['sha256'] or payload['scope'] != scope:
                        raise OSError('capacity checkpoint identity changed')
                    row = {'state': payload['state'], 'raw': b'\n',
                           'image': payload['answer'].encode('utf-8')}
                    return cls(queue, key, '', binding, row, None)
                legacy = store.backfill_checkpoint(key)
            if legacy is not None and legacy['image'] is not None:
                work = cls(queue, key, '', binding, legacy, None)
                work._save()
                with _store(queue) as store:
                    store.delete_backfill_checkpoint(key)
                return work
        except FileNotFoundError:
            pass
        except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            raise OSError('capacity checkpoint unavailable') from exc
        return None if resume_only else cls(queue, key, '', binding, None, None)

    def _save(self):
        payload = {'scope': self.binding['cohort'][1], 'state': self.state,
                   'answer': self.image.decode('utf-8')}
        try:
            with _store(self.queue) as store:
                store.set_suppression(CAPACITY_ANSWER_KIND, self.key, self.revision, payload)
        except (ValueError, sqlite3.Error) as exc:
            raise OSError('capacity checkpoint write failed') from exc
