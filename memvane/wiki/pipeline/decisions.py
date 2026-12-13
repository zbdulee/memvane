"""Decision ledgers of ``wiki-pipeline.sqlite3``: generated-card history, paid-call
suppressions and the dedup pair queue, plus the one-time 1.x import.

Mixed into :class:`memvane.wiki.pipeline.store.PipelineStore`, which supplies
``_conn`` and ``_write_tx``.
"""
from __future__ import annotations

import hashlib
import json
import time
from contextlib import nullcontext

from memvane.wiki.pipeline.review_reload import (_canonical_revisions, _generation_entry,
                                                 proof_digest_of, write_review_suppression)
from memvane.wiki.pipeline.types import (CARD_IMAGE_KIND, DEDUP_STATES, DISCARD_IMAGE_LINK_KIND,
                                         PAID_ATTEMPT_KIND, PROVIDER_LIMIT_KIND,
                                         SUPERSESSION_PROOF_KIND, SUPPRESSION_KINDS,
                                         UNOWNED_CARD_KIND, VERIFY_PROOF_KIND, VERIFY_VERDICT_KIND,
                                         PipelineError, provider_block, source_enqueued_ns, verify_retry_due)
from memvane.wiki.pipeline.verify_queue import IN_TARGET_LIST, target_list_param


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _loads(raw: str | None, default: object = None) -> object:
    if not raw:
        return default
    return json.loads(raw)


def supersession_proof_key(path, digest, source):
    return _dumps([path, source.get('collection'), digest, source.get('size')])


def _write_progress(cur, kind, key, digest, payload, now):
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
        'ON CONFLICT(kind, key) DO UPDATE SET body_hash=excluded.body_hash, '
        'payload_json=excluded.payload_json, updated_ns=excluded.updated_ns',
        (kind, key, digest, _dumps(payload), now),
    )


def _owns_paid_claim(cur, key, claim_token):
    if claim_token is None:
        return True
    role, job_id, _ = key.split(':', 2)
    table = {'compile': 'compile_jobs', 'verify': 'verify_jobs'}[role]
    return cur.execute(f"SELECT 1 FROM {table} WHERE job_id=? AND state='claimed' AND claim_token=?",
                       (job_id, claim_token)).fetchone() is not None


def insert_generation(cur, row: dict, origin_key: str | None, now: int) -> int:
    """Append one generated-card history row inside the caller's transaction.

    Returns 1 when inserted, 0 when ``origin_key`` was already present.
    """
    def text(name):
        value = row.get(name)
        return value if isinstance(value, str) and value else None
    cur.execute(
        'INSERT OR IGNORE INTO card_generations(target_path, source_hash, canonical_key, explicit, '
        'action, row_json, origin_key, created_ns) VALUES(?, ?, ?, ?, ?, ?, ?, ?)',
        (text('targetPath'), text('sourceHash'), text('canonicalKey'),
         1 if row.get('targetResolution') == 'explicit' else 0, text('action'),
         _dumps(row), origin_key, now),
    )
    return cur.rowcount


def _release_card_image(db, target, inode, digest, *, exclude='', require_creation=False):
    """Compare the retained chain. Missing evidence is inconclusive."""
    rows = db.execute(
        'SELECT state, temp_ino, temp_sha, expected_target_sha FROM publish_txns '
        "WHERE target_path = ? AND state IN ('published', 'published_user_edited') "
        'AND tx_id != ? ORDER BY updated_ns DESC, tx_id DESC', (target, exclude),
    )
    found = False
    for row in rows:
        if row['state'] == 'published' and row['temp_sha'] == row['expected_target_sha']:
            # A same-content publish discarded its temp without moving it into place.
            continue
        if (row['state'] != 'published' or row['temp_sha'] != digest
                or (not found and row['temp_ino'] != inode)):
            return False
        found = True
        digest = row['expected_target_sha']
        if digest is None:
            return True
    return True if found and not require_creation else None


def _discard_image_link_matches(previous, link, predecessor: int, expected: str) -> bool:
    """True when an ambiguous-discard settlement linked ``previous`` (S) to live ``(predecessor, expected)`` (D)."""
    if previous is None or link is None:
        return False
    payload = _loads(link['payload_json'])
    if not isinstance(payload, dict):
        return False
    return (
        previous['body_hash'] == payload.get('fromSha')
        and _loads(previous['payload_json']) == {'inode': payload.get('fromInode')}
        and link['body_hash'] == expected == payload.get('toSha')
        and predecessor == payload.get('toInode')
    )


def remember_card_image(cur, image: tuple[str, int | None], publish, now: int) -> None:
    """Carry ownership or a confirmed mismatch across a successful publish."""
    # Accepted boundary (R15-C1): if an older release replaces the card after an official downgrade
    # following ambiguous discard settlement, ownership continuity does not carry across that replace
    # and the card does not retire on subsequent source deletion.
    key, predecessor = image
    expected = publish['expected_target_sha']
    if expected is None:
        # Only an actual new creation can replace a known unowned card at this path.
        cur.execute('DELETE FROM suppressions WHERE kind IN (?, ?) AND key = ?',
                    (UNOWNED_CARD_KIND, DISCARD_IMAGE_LINK_KIND, key))
    else:
        if predecessor is None:
            return
        rows = {row['kind']: row for row in cur.execute(
            'SELECT kind, body_hash, payload_json FROM suppressions WHERE key = ? AND kind IN (?, ?, ?)',
            (key, CARD_IMAGE_KIND, UNOWNED_CARD_KIND, DISCARD_IMAGE_LINK_KIND),
        )}
        if UNOWNED_CARD_KIND in rows:
            return
        previous = rows.get(CARD_IMAGE_KIND)
        if previous is not None:
            direct_ok = (previous['body_hash'] == expected
                         and _loads(previous['payload_json']) == {'inode': predecessor})
            if not direct_ok and not _discard_image_link_matches(
                    previous, rows.get(DISCARD_IMAGE_LINK_KIND), predecessor, expected):
                return
        else:
            evidence = _release_card_image(cur, publish['target_path'], predecessor, expected,
                                           exclude=publish['tx_id'], require_creation=True)
            if evidence is False:
                cur.execute('INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) '
                            'VALUES(?, ?, ?, ?, ?)', (UNOWNED_CARD_KIND, key, expected, '{}', now))
            if evidence is not True:
                return
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
        'ON CONFLICT(kind, key) DO UPDATE SET body_hash = excluded.body_hash, '
        'payload_json = excluded.payload_json, updated_ns = excluded.updated_ns',
        (CARD_IMAGE_KIND, key, publish['temp_sha'], _dumps({'inode': publish['temp_ino']}), now),
    )
    cur.execute('DELETE FROM suppressions WHERE kind = ? AND key = ?', (DISCARD_IMAGE_LINK_KIND, key))


def _unpack_v1_review(item: dict) -> tuple[dict, bytes | None, str | None]:
    if isinstance(item, dict) and item.get('_v1Import') is True:
        return item['payload'], item.get('pendingBlob'), item.get('reason')
    return item, None, None


def _v1_review_already_tracked(cur, payload: dict, *, check_settled: bool) -> bool:
    target = payload['targetPath']
    if cur.execute("SELECT 1 FROM verify_jobs WHERE target_path = ? AND state IN ('queued', 'claimed', 'deferred')",
                   (target,)).fetchone():
        return True
    if not check_settled:
        return False
    kind = payload.get('kind', 'review')
    sha = payload.get('expectedTargetHash')
    wanted = _canonical_revisions(payload.get('sourceRevisions'))
    if kind == 'review':
        proof = proof_digest_of(sha, payload.get('sourceRevisions'))
        if proof and cur.execute(
                'SELECT 1 FROM suppressions WHERE kind = ? AND key = ? AND body_hash = ? LIMIT 1',
                (VERIFY_VERDICT_KIND, target, proof)).fetchone():
            return True
    for row in cur.execute("SELECT payload_json FROM verify_jobs WHERE target_path = ? AND state IN ('done', 'dropped')",
                           (target,)):
        try:
            existing = json.loads(row['payload_json'])
        except ValueError:
            continue
        if (isinstance(existing, dict) and existing.get('kind', 'review') == kind
                and existing.get('expectedTargetHash') == sha):
            existing_revs = _canonical_revisions(existing.get('sourceRevisions'))
            if wanted is None or existing_revs is None or existing_revs == wanted:
                return True
    return False


def _upsert_v1_suppression(cur, kind: str, item: dict, now: int, *, insert_only: bool) -> int:
    if insert_only:
        cur.execute(
            'INSERT OR IGNORE INTO suppressions(kind, key, body_hash, payload_json, updated_ns) '
            'VALUES(?, ?, ?, ?, ?)',
            (kind, item['key'], item['bodyHash'], _dumps(item['row']), now),
        )
        return cur.rowcount
    cur.execute(
        'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) '
        'VALUES(?, ?, ?, ?, ?) ON CONFLICT(kind, key) DO UPDATE SET '
        'body_hash = excluded.body_hash, payload_json = excluded.payload_json, '
        'updated_ns = excluded.updated_ns',
        (kind, item['key'], item['bodyHash'], _dumps(item['row']), now),
    )
    return 1


def _provider_limit_payload(engine, evidence, previous, permanent, now):
    reset = evidence.get('resetAt')
    relative = evidence.get('retryAfter')
    signaled = reset if reset is not None else now + relative if relative is not None else None
    retry_signal = [reset, relative]
    label = evidence.get('bannerReset')
    same_label = label is not None and label == previous.get('bannerReset')
    new_time = (signaled is not None and signaled > now and retry_signal != previous.get('retrySignal')
                and not same_label)
    same = (evidence['code'] == previous.get('code') and not new_time)
    probes = previous.get('probes', 0) + 1 if same else 0
    previous_due = previous.get('due')
    if permanent:
        due = None
    elif new_time:
        due = max(signaled, previous_due or 0)
    elif previous_due is not None and previous_due > now:
        due, probes = previous_due, previous.get('probes', 0)
    elif probes <= 4:
        due = now + min(600 * 2**probes, 7200)
    else:
        due = None
    payload = {'code': evidence['code'], 'due': due, 'probes': probes,
               'retrySignal': retry_signal, 'permanent': permanent}
    if label is not None:
        payload['bannerReset'] = label
    members = {engine}
    if evidence.get('scopeHash'):
        payload['scopeHash'] = evidence['scopeHash']
        members.update(evidence.get('affectedEngines') or ())
    return payload, members


def _count_earliest_due(work, due):
    if due is not None and (work['nextDue'] is None or due < work['nextDue']):
        work['nextDue'] = due


def _paid_job_prefix(queue, job_id):
    return ('compile:' if queue == 'source' else 'verify:') + job_id + ':'


class DecisionLedgerMixin:
    def protected_review_records(self, target_paths=None) -> dict:
        if target_paths is None:
            return self.suppression_rows(VERIFY_PROOF_KIND)
        rows = self._conn.execute('SELECT key, body_hash, payload_json FROM suppressions WHERE kind = ? '
                                  f"AND json_valid(key) AND json_extract(key, '$[0]') {IN_TARGET_LIST}",
                                  (VERIFY_PROOF_KIND, target_list_param(target_paths)))
        return {row['key']: {'bodyHash': row['body_hash'], 'payload': _loads(row['payload_json'])} for row in rows}

    def provider_limits(self) -> dict:
        return {engine: {**row['payload'], 'observedNs': row['updatedNs']}
                for engine, row in self.suppression_rows(PROVIDER_LIMIT_KIND).items()}

    def has_waiting_work(self) -> bool:
        if self.pending_discard_intent_count() or self.open_publish_txns():
            return True
        return self._conn.execute(
            "SELECT 1 FROM suppressions WHERE kind=? OR (kind=? AND json_type(payload_json,'$.transport')='object') "
            'UNION ALL SELECT 1 FROM verify_jobs '
            "WHERE (state='deferred' AND reason='requeue_exhausted') OR state IN ('queued', 'claimed') AND "
            "(reason='publish_exchange_unsupported' OR json_type(payload_json, '$._settlementRetry')='object') "
            "UNION ALL SELECT 1 FROM backfill_checkpoints "
            "WHERE json_type(state_json, '$.writerAttempts')='object' LIMIT 1",
            (PROVIDER_LIMIT_KIND, PAID_ATTEMPT_KIND),
        ).fetchone() is not None

    def work_availability(self, *, source_engines, verify_engines, refreshes=(), now=None, blocked_targets=(), engine_context=None):
        """Report runnable and quota-only jobs and refreshes in one ledger snapshot."""
        now = time.time() if now is None else now
        work = {'runnable': {'source': 0, 'verify': 0, 'refresh': 0},
                'quotaOnly': {'source': 0, 'verify': 0, 'refresh': 0}, 'quotaVerifyTargets': [],
                'publishHeld': 0, 'settlementWaiting': 0, 'nextDue': None}
        with self._conn:
            self._conn.execute('BEGIN')
            queued = {kind: self.queued_jobs(kind, states=('queued', 'claimed')) for kind in ('source', 'verify')}
            limits = self.provider_limits()
            if engine_context is not None:
                queued['verify'].extend({'payload': job} for job in self.environment_review_payloads(engine_context))
        transport_sources = set()
        queued_refreshes = self._duplicate_probe_refresh_ids(queued['source'], limits)
        available_refreshes = ({'payload': job} for job in refreshes if job.get('eventId') not in queued_refreshes)
        for kind, jobs, resolve in (('source', queued['source'], source_engines),
                                    ('verify', queued['verify'], verify_engines),
                                    ('refresh', available_refreshes, source_engines)):
            self._count_available_jobs(work, kind, jobs, resolve, limits, now,
                                       blocked_targets, transport_sources)
        return work

    def _duplicate_probe_refresh_ids(self, rows, limits):
        # A refresh already queued as a duplicate cannot be another recovery signal.
        signal_only = tuple(engine for engine, limit in limits.items()
                            if limit['due'] is None and not limit.get('permanent'))
        duplicates = (row['payload'].get('pendingRefresh') for row in rows
                      if any(self._quota_duplicate('source', row['jobId'], engine) for engine in signal_only))
        return {item['eventId'] for item in duplicates
                if isinstance(item, dict) and isinstance(item.get('eventId'), str)}

    def _count_available_jobs(self, work, kind, jobs, resolve, limits, now, blocked_targets, transport_sources):
        for row in jobs:
            job = row['payload']
            if job.get('targetPath') in blocked_targets:
                continue
            source = job.get('source') or {'path': job.get('sourcePath')}
            if kind == 'refresh' and source.get('path') in transport_sources:
                continue
            if kind != 'verify' and blocked_targets and self.discard_blocks_source(source):
                continue
            verdict = job.get('_verdict')
            if kind == 'verify' and isinstance(verdict, dict) and verdict.get('exchangeHeld') is True:
                work['publishHeld'] += 1
                continue
            due = self._writer_or_verify_due(work, kind, row, source, now, transport_sources)
            if due is not None:
                work['settlementWaiting'] += 1
            else:
                category, due = self.job_provider_availability(
                    kind, row.get('jobId'), resolve(job), limits, now,
                    refresh_at=job.get('refreshAt') if kind == 'refresh' else None)
                if category == 'settlementWaiting':
                    work['settlementWaiting'] += 1
                    if kind == 'source':
                        transport_sources.add(source.get('path'))
                else:
                    work[category][kind] += 1
                    if category == 'quotaOnly' and kind == 'verify' and isinstance(job.get('targetPath'), str):
                        work['quotaVerifyTargets'].append(job['targetPath'])
            _count_earliest_due(work, due)

    def _writer_or_verify_due(self, work, kind, row, source, now, transport_sources):
        if kind == 'verify':
            return verify_retry_due(row['payload'], now)
        if kind != 'source':
            return None
        due = self.compile_writer_due(row.get('jobId'), row['payload'], now)
        if due is not None:
            work['writerWaiting'] = work.get('writerWaiting', 0) + 1
            transport_sources.add(source.get('path'))
        return due

    def supersession_proof(self, revision):
        path, digest = revision.get('path'), revision.get('sha256')
        if not path or not digest:
            return None
        row = self.get_suppression(SUPERSESSION_PROOF_KIND, supersession_proof_key(path, digest, revision))
        return row if row and row['bodyHash'] == digest else None

    def restore_supersession(self, revision: dict, *, expected: dict) -> bool:
        with self._write_tx() as cur:
            path, digest = revision['path'], revision['sha256']
            if self.get_suppression('supersession', path) is not None or self.supersession_proof(revision) != expected:
                return False
            _write_progress(cur, 'supersession', path, digest, expected['payload'], time.time_ns())
            return True

    def note_provider_limit(self, engine, evidence, *, permanent=False, now=None):
        """Remember the latest provider evidence and bounded time probes for one engine."""
        now = time.time() if now is None else now
        with self._write_tx() as cur:
            return self._record_provider_limit(cur, engine, evidence, permanent, now)

    def _record_provider_limit(self, cur, engine, evidence, permanent, now):
        prior = self.get_suppression(PROVIDER_LIMIT_KIND, engine)
        previous = prior['payload'] if prior is not None else {}
        payload, members = _provider_limit_payload(engine, evidence, previous, permanent, now)
        observed = time.time_ns()
        for member in sorted(members):
            other = self.get_suppression(PROVIDER_LIMIT_KIND, member) if member != engine else prior
            if member != engine and other is not None and other['payload'].get('scopeHash') != payload.get('scopeHash'):
                continue
            row = dict(payload)
            revision = evidence.get('authRevisions', {}).get(member)
            if revision is not None:
                row['authRevision'] = revision
            elif other is not None and other['payload'].get('authRevision'):
                row['authRevision'] = other['payload']['authRevision']
            _write_progress(cur, PROVIDER_LIMIT_KIND, member, evidence['code'], row, observed)
        return payload

    def clear_provider_limit(self, engine, *, started_ns, shared=True):
        """Newer quota evidence survives an overlapping success or recovery signal."""
        with self._write_tx() as cur:
            prior = self.suppression_rows(PROVIDER_LIMIT_KIND, [engine]).get(engine)
            if prior is None or prior['updatedNs'] > started_ns:
                return False
            scope = prior['payload'].get('scopeHash') if shared else None
            return cur.execute('DELETE FROM suppressions WHERE kind=? AND updated_ns<=? '
                               "AND (key=? OR json_extract(payload_json, '$.scopeHash')=?)",
                               (PROVIDER_LIMIT_KIND, started_ns, engine, scope)).rowcount > 0

    def remember_provider_auth(self, engine, observed, revision):
        """Seed a comparable grant identity without invalidating existing quota evidence."""
        with self._write_tx() as cur:
            payload = {**observed['payload'], 'authRevision': revision}
            cur.execute('UPDATE suppressions SET payload_json=? WHERE kind=? AND key=? AND updated_ns=? '
                        'AND payload_json=?',
                        (_dumps(payload), PROVIDER_LIMIT_KIND, engine, observed['updatedNs'], _dumps(observed['payload'])))

    def _new_quota_work(self, queue, job_id, engine, limit, *, refresh_at=None):
        if limit.get('permanent') or limit['due'] is not None:
            return False
        if queue == 'refresh':
            return refresh_at is not None and refresh_at * 10**9 > limit['observedNs']
        if not job_id:
            return False
        table = {'source': 'compile_jobs', 'verify': 'verify_jobs'}.get(queue)
        if table is None:
            return False
        row = self._conn.execute(f'SELECT created_ns, payload_json FROM {table} WHERE job_id=?', (job_id,)).fetchone()
        if row is None:
            return False
        enqueued = row['created_ns']
        if queue == 'source':
            enqueued = source_enqueued_ns(json.loads(row['payload_json']), enqueued)
        return enqueued > limit['observedNs'] and not self._quota_duplicate(queue, job_id, engine)

    def _quota_duplicate(self, queue, job_id, engine):
        prefix = _paid_job_prefix(queue, job_id)
        return self._conn.execute(
            "SELECT 1 FROM suppressions WHERE kind=? AND key>=? AND key<? "
            "AND json_extract(payload_json,'$.quotaDuplicate')=? LIMIT 1",
            (PAID_ATTEMPT_KIND, prefix, prefix + '\uffff', engine),
        ).fetchone() is not None

    def _remember_duplicate_probe(self, cur, key, proof, engine, now):
        if cur.execute('SELECT 1 FROM suppressions WHERE kind=? AND body_hash=? LIMIT 1',
                       (PAID_ATTEMPT_KIND, proof)).fetchone() is None:
            return False
        existing = self.get_suppression(PAID_ATTEMPT_KIND, key)
        progress = existing['payload'] if existing and existing['bodyHash'] == proof else {}
        _write_progress(cur, PAID_ATTEMPT_KIND, key, proof, {**progress, 'quotaDuplicate': engine}, now)
        return True

    def provider_attempt_allowed(self, engine, key, proof, now, *, started_ns=None):
        """A new queue entry can spend one probe after a temporary gate exhausts timed retries."""
        context = nullcontext(self._conn) if started_ns is None else self._write_tx()
        with context as cur:
            limits = self.provider_limits()
            blocked, _ = provider_block((engine,), limits, now)
            if not blocked:
                return True
            role, _, job = key.partition(':')
            queue = {'compile': 'source', 'verify': 'verify'}.get(role)
            limit = limits[engine]
            if not self._new_quota_work(queue, job.partition(':')[0], engine, limit):
                return False
            if started_ns is None:
                return True
            if started_ns <= limit['observedNs']:
                return False
            if self._remember_duplicate_probe(cur, key, proof, engine, started_ns):
                return False
            # Only a genuine new input consumes the observation.
            cur.execute('UPDATE suppressions SET updated_ns=? WHERE kind=? AND updated_ns<=? '
                        "AND (key=? OR json_extract(payload_json, '$.scopeHash')=?)",
                        (started_ns, PROVIDER_LIMIT_KIND, started_ns, engine, limit.get('scopeHash')))
            return True

    def job_provider_availability(self, queue, job_id, engines, limits, now, *, refresh_at=None):
        if refresh_at is not None and refresh_at > now:
            refresh_at = None
        engines = tuple(engines)
        usable, due_times = [], []
        for engine in engines:
            blocked, due = provider_block((engine,), limits, now)
            if not blocked or self._new_quota_work(queue, job_id, engine, limits[engine], refresh_at=refresh_at):
                usable.append(engine)
            elif due is not None:
                due_times.append(due)
        if engines and not usable:
            return 'quotaOnly', min(due_times, default=None)
        transport, due = self.transport_job_wait(queue, job_id, now, engines=usable)
        if transport:
            if due is not None:
                due_times.append(due)
            return 'settlementWaiting', min(due_times, default=None)
        return 'runnable', None

    def transport_job_wait(self, queue, job_id, now, *, engines=None):
        if not job_id or queue not in ('source', 'verify') or (engines is not None and not engines):
            return False, None
        prefix = _paid_job_prefix(queue, job_id)
        rows = self._conn.execute(
            "SELECT json_extract(payload_json,'$.transport.engine'), "
            "json_extract(payload_json,'$.transport.due') FROM suppressions "
            "WHERE kind=? AND key>=? AND key<? AND json_type(payload_json,'$.transport')='object'",
            (PAID_ATTEMPT_KIND, prefix, prefix + '\uffff'))
        waiting = [(engine, due) for engine, due in rows if due is not None and due > now]
        if engines is not None:
            planned = set(engines)
            waiting = [(engine, due) for engine, due in waiting if engine in planned]
            if {engine for engine, _ in waiting} != planned:
                return False, None
        return bool(waiting), min((due for _, due in waiting if due is not None), default=None)

    def note_transport_failure(self, key, proof, engine, *, now, reservation, claim_token=None):
        with self._write_tx() as cur:
            entry = self.get_suppression(PAID_ATTEMPT_KIND, key)
            prev = entry['payload'] if entry and entry['bodyHash'] == proof else {}
            if prev.get('reservation') != reservation or not _owns_paid_claim(cur, key, claim_token):
                return None
            count = (prev.get('transport') or {}).get('count', 0) + 1
            waits = (30, 120, 600)
            terminal = count > len(waits)
            transport = {'engine': engine, 'count': count, 'due': None if terminal else now + waits[count - 1]}
            progress = {'segmentEntries': 0, 'attempts': prev.get('attempts', 0), 'potentiallyPaid': True,
                        'transport': transport, 'terminal': terminal}
            _write_progress(cur, PAID_ATTEMPT_KIND, key, proof, progress, time.time_ns())
            return not terminal

    def clear_transport_failures(self, engine, *, started_ns):
        """A successful call can advance another job's backoff without erasing its failures."""
        with self._write_tx() as cur:
            cur.execute("UPDATE suppressions SET payload_json=json_set(payload_json,'$.transport.due',0) "
                               "WHERE kind=? AND updated_ns<=? AND json_extract(payload_json,'$.reservation') IS NULL "
                               "AND COALESCE(json_extract(payload_json,'$.entered'),0)=0 "
                        "AND json_extract(payload_json,'$.transport.engine')=? "
                        "AND json_extract(payload_json,'$.transport.due')>0",
                        (PAID_ATTEMPT_KIND, started_ns, engine))

    def track_paid_attempt(self, key, proof, *, outcome=None, reservation=None, claim_token=None,
                           no_charge=None, provider_limit=None):
        """Reserve one entry or settle only the current attempt's evidence."""
        with self._write_tx() as cur:
            if not _owns_paid_claim(cur, key, claim_token):
                return None
            entry = self.get_suppression(PAID_ATTEMPT_KIND, key)
            prev = entry['payload'] if entry and entry['bodyHash'] == proof else {}
            if outcome == 'complete':
                cur.execute('DELETE FROM suppressions WHERE kind=? AND key=? AND body_hash=?',
                            (PAID_ATTEMPT_KIND, key, proof))
                return True
            if prev.get('terminal'):
                return False
            legacy = int(prev.get('entered') is True) * (1 + int(prev.get('interrupted') is True))
            slots = prev.get('segmentEntries', legacy)
            progress = {k: v for k, v in prev.items() if k not in ('entered', 'interrupted', 'reservation')}
            if outcome is None:
                wait = prev.get('transport')
                if wait and wait.get('due') is not None and wait['due'] > time.time():
                    return None
                terminal = slots >= 2
                if not terminal:
                    progress.update(reservation=reservation, attempts=prev.get('attempts', 0) + 1)
                    slots += 1
                    progress.pop('quotaDuplicate', None)
            else:
                if not reservation or prev.get('reservation') != reservation:
                    return None
                slots = self._apply_paid_result(cur, progress, slots, no_charge, provider_limit)
                terminal = slots >= 2 and outcome != 'returned'
                if outcome != 'returned':
                    progress['failure'] = outcome
            progress.update(segmentEntries=slots, terminal=terminal)
            _write_progress(cur, PAID_ATTEMPT_KIND, key, proof, progress, time.time_ns())
            return not terminal

    def _apply_paid_result(self, cur, progress, slots, no_charge, provider_limit):
        if provider_limit is not None:
            engine, evidence, permanent = provider_limit
            self._record_provider_limit(cur, engine, evidence, permanent, time.time())
            progress['potentiallyPaid'] = True
        if no_charge is not None:
            progress['notStarted'] = no_charge
            return slots - 1
        progress['potentiallyPaid'] = True
        return slots
    def release_card_image_matches(self, target, inode, digest, *, require_creation=False) -> bool | None:
        return _release_card_image(self._conn, target, inode, digest, require_creation=require_creation)

    def pending_supersessions(self, after, limit):
        rows = self._conn.execute(
            "SELECT key, body_hash, payload_json FROM suppressions WHERE kind = 'supersession' "
            "AND key > ? AND json_extract(payload_json, '$.outcome') = 'pending' ORDER BY key LIMIT ?",
            (after, limit),
        )
        return [(row['key'], row['body_hash'], _loads(row['payload_json'])) for row in rows]

    def pending_supersession_work(self, *, blocked_targets=()):
        return self._conn.execute(
            "SELECT COALESCE(SUM(MAX(1, COALESCE(json_extract(payload_json, '$.wouldRetire'), 1))), 0) "
            "FROM suppressions WHERE kind = 'supersession' "
            "AND json_extract(payload_json, '$.outcome') = 'pending' AND NOT EXISTS ("
            f"SELECT 1 FROM json_each(payload_json, '$.written') WHERE value {IN_TARGET_LIST})",
            (target_list_param(blocked_targets),),
        ).fetchone()[0]

    def import_v1_ledgers(self, manifest: list[tuple[str, dict]], verify_skips: list[dict],
                          dedup_skips: list[dict], marker: str, *, reviews: list[dict] = (),
                          verdicts: list[dict] = (),
                          extra_markers: tuple[str, ...] = ()) -> dict:
        """Import the 1.x decision ledgers and set ``marker`` in one transaction.

        ``manifest`` items are ``(origin_key, row)``; a repeated origin key is ignored, so a
        rerun after a crash before the commit imports the same rows exactly once.
        ``reviews`` are unfinished 1.x verify rows (``kind: review`` or ``kind: replace``
        with ``pendingBlob``) queued with the marker; a target that already has an open row
        keeps that row instead. When ``marker`` is already present (e.g. a restart with
        leftover 1.x files still on disk), missing manifest/review/verdict items are
        reconciled idempotently without duplicating open or settled work.
        """
        counts = {'generations': 0, 'verifySuppressions': 0, 'dedupSuppressions': 0,
                  'reviews': 0, 'verdicts': 0}
        now = time.time_ns()
        with self._write_tx() as cur:
            already = cur.execute('SELECT 1 FROM pipeline_meta WHERE key = ?', (marker,)).fetchone() is not None
            for origin_key, row in manifest:
                counts['generations'] += insert_generation(cur, row, origin_key, now)
            for index, item in enumerate(reviews):
                payload, pending_blob, reason = _unpack_v1_review(item)
                if _v1_review_already_tracked(cur, payload, check_settled=already):
                    continue
                self._insert_job(cur, 'verify', payload, now + index, pending_blob=pending_blob, reason=reason)
                counts['reviews'] += 1
            for kind, rows, counter in (('verify', verify_skips, 'verifySuppressions'),
                                        ('dedup', dedup_skips, 'dedupSuppressions'),
                                        (VERIFY_VERDICT_KIND, verdicts, 'verdicts')):
                for item in rows:
                    counts[counter] += _upsert_v1_suppression(cur, kind, item, now, insert_only=already)
            stamp = str(time.time())
            markers = extra_markers if already else (marker, *extra_markers)
            for key in markers:
                cur.execute('INSERT OR IGNORE INTO pipeline_meta(key, value) VALUES(?, ?)', (key, stamp))
        return {**counts, 'alreadyMigrated': already}

    def append_generation(self, row: dict, *, origin_key: str | None = None) -> int | None:
        """Append one generated-card history row; a repeated ``origin_key`` is ignored."""
        if not isinstance(row, dict):
            raise PipelineError('invalid_generation_row')
        with self._write_tx() as cur:
            added = insert_generation(cur, row, origin_key, time.time_ns())
            return cur.lastrowid if added else None

    def generations(self, *, target_path: str | None = None, source_hash: str | None = None,
                    canonical_key: str | None = None) -> list[dict]:
        """History rows matching any given key, oldest first."""
        clauses, values = [], []
        for column, value in (('target_path', target_path), ('source_hash', source_hash),
                              ('canonical_key', canonical_key)):
            if value:
                clauses.append(f'{column} = ?')
                values.append(value)
        if not clauses:
            return []
        rows = self._conn.execute(
            f'SELECT id, explicit, row_json FROM card_generations WHERE {" OR ".join(clauses)} ORDER BY id',
            values,
        ).fetchall()
        return [_loads(r['row_json'], {}) for r in rows]

    def latest_generation(self, target_path: str) -> dict | None:
        row = self._conn.execute(
            'SELECT row_json FROM card_generations WHERE target_path = ? ORDER BY id DESC LIMIT 1',
            (target_path,),
        ).fetchone()
        return _loads(row['row_json'], {}) if row is not None else None

    def all_generations(self) -> list[dict]:
        rows = self._conn.execute('SELECT row_json FROM card_generations ORDER BY id').fetchall()
        return [_loads(r['row_json'], {}) for r in rows]

    def generation_records(self, target_paths=None) -> list[dict]:
        """Every generation row in id order; ``target_paths`` reads only those targets' rows."""
        select = 'SELECT id, target_path, source_hash, action, origin_key, created_ns, row_json FROM card_generations '
        if target_paths is None:
            rows = self._conn.execute(select + 'ORDER BY id').fetchall()
        else:
            rows = self._conn.execute(select + f'WHERE target_path {IN_TARGET_LIST} ORDER BY id',
                                      (target_list_param(target_paths),)).fetchall()
        return [_generation_entry(r) for r in rows]

    def set_suppression(self, kind: str, key: str, body_hash: str, payload: dict) -> None:
        """The last recorded body hash per (kind, key) wins, as in the 1.x append-only files."""
        if kind not in SUPPRESSION_KINDS or not key or not body_hash:
            raise PipelineError('invalid_suppression')
        with self._write_tx() as cur:
            now = time.time_ns()
            if kind == VERIFY_VERDICT_KIND:
                write_review_suppression(cur, key, body_hash, payload, now)
                return
            keys = [(kind, key)]
            if kind == 'supersession':
                keys.append((SUPERSESSION_PROOF_KIND, supersession_proof_key(key, body_hash, payload)))
            cur.executemany(
                'INSERT INTO suppressions(kind, key, body_hash, payload_json, updated_ns) VALUES(?, ?, ?, ?, ?) '
                'ON CONFLICT(kind, key) DO UPDATE SET body_hash = excluded.body_hash, '
                'payload_json = excluded.payload_json, updated_ns = excluded.updated_ns',
                [(kind, key, body_hash, _dumps(payload), now) for kind, key in keys],
            )

    def get_suppression(self, kind: str, key: str) -> dict | None:
        row = self._conn.execute(
            'SELECT body_hash, payload_json FROM suppressions WHERE kind = ? AND key = ?', (kind, key),
        ).fetchone()
        if row is None:
            return None
        return {'bodyHash': row['body_hash'], 'payload': _loads(row['payload_json'], {})}

    def suppressions(self, kind: str) -> dict[str, str]:
        rows = self._conn.execute('SELECT key, body_hash FROM suppressions WHERE kind = ?', (kind,)).fetchall()
        return {r['key']: r['body_hash'] for r in rows}

    def suppression_rows(self, kind: str, keys=None) -> dict[str, dict]:
        """Rows of one kind by key; ``keys`` reads only those keys."""
        select = 'SELECT key, body_hash, payload_json, updated_ns FROM suppressions WHERE kind = ?'
        if keys is None:
            rows = self._conn.execute(select, (kind,)).fetchall()
        else:
            rows = self._conn.execute(select + f' AND key {IN_TARGET_LIST}',
                                      (kind, target_list_param(keys))).fetchall()
        return {
            r['key']: {
                'bodyHash': r['body_hash'],
                'payload': _loads(r['payload_json'], {}),
                'updatedNs': r['updated_ns'],
            }
            for r in rows
        }

    @staticmethod
    def dedup_pair_key(page_a: str, page_b: str) -> str:
        first, second = sorted((page_a, page_b))
        return first + '\n' + second

    def enqueue_dedup_pair(self, page_a: str, page_b: str, score: float | None,
                           payload: dict | None = None) -> bool:
        """Queue a pair once; an already queued or claimed pair is left as is.

        A ``done`` pair queued again takes a new ``created_ns``: ``wiki-ledger dedup-pairs``
        indexes follow ``created_ns``, so it joins the end instead of shifting the index
        of every pair already listed.
        """
        if not page_a or not page_b or page_a == page_b:
            raise PipelineError('invalid_dedup_pair')
        key = self.dedup_pair_key(page_a, page_b)
        now = time.time_ns()
        with self._write_tx() as cur:
            row = cur.execute('SELECT state FROM dedup_pairs WHERE pair_key = ?', (key,)).fetchone()
            if row is not None and row['state'] in ('queued', 'claimed'):
                return False
            cur.execute(
                'INSERT INTO dedup_pairs(pair_key, page_a, page_b, score, state, payload_json, created_ns, '
                "updated_ns) VALUES(?, ?, ?, ?, 'queued', ?, ?, ?) ON CONFLICT(pair_key) DO UPDATE SET "
                "page_a = excluded.page_a, page_b = excluded.page_b, score = excluded.score, state = 'queued', "
                'payload_json = excluded.payload_json, created_ns = excluded.created_ns, '
                'updated_ns = excluded.updated_ns',
                (key, page_a, page_b, score, _dumps(payload or {}), now, now),
            )
            return True

    def dedup_pairs(self, *, state: str = 'queued') -> list[dict]:
        rows = self._conn.execute(
            'SELECT pair_key, page_a, page_b, score, state, payload_json FROM dedup_pairs WHERE state = ? '
            'ORDER BY created_ns, pair_key',
            (state,),
        ).fetchall()
        return [{'pairKey': r['pair_key'], 'pageA': r['page_a'], 'pageB': r['page_b'], 'score': r['score'],
                 'state': r['state'], 'payload': _loads(r['payload_json'], {})} for r in rows]

    def set_dedup_pair_state(self, pair_key: str, state: str) -> bool:
        if state not in DEDUP_STATES:
            raise PipelineError('invalid_dedup_state')
        with self._write_tx() as cur:
            cur.execute('UPDATE dedup_pairs SET state = ?, updated_ns = ? WHERE pair_key = ?',
                        (state, time.time_ns(), pair_key))
            return cur.rowcount == 1

    def update_dedup_pair_payload(self, pair_key: str, payload: dict) -> bool:
        """Persist durable review/merge checkpoint metadata on a queued dedup pair."""
        if not isinstance(payload, dict):
            raise PipelineError('invalid_dedup_payload')
        with self._write_tx() as cur:
            cur.execute(
                "UPDATE dedup_pairs SET payload_json = ?, updated_ns = ? WHERE pair_key = ? AND state = 'queued'",
                (_dumps(payload), time.time_ns(), pair_key),
            )
            return cur.rowcount == 1

    # Backfill checkpoints: the paid extraction answer of one frozen backfill item.
    def backfill_checkpoint(self, binding_digest: str) -> dict | None:
        row = self._conn.execute(
            'SELECT state_json, raw_blob, image_blob FROM backfill_checkpoints WHERE binding_digest = ?',
            (binding_digest,),
        ).fetchone()
        if row is None:
            return None
        return {'state': _loads(row['state_json'], {}), 'raw': bytes(row['raw_blob']),
                'image': bytes(row['image_blob']) if row['image_blob'] is not None else None}

    def compile_writer_due(self, job_id, job, now):
        revision = job.get('_processedContentRevision') or job.get('contentRevision')
        if not job_id or not revision:
            return None
        binding = {'sourceJobId': job_id, 'sourceJob': {},
                   'cohort': ['compile-source', job.get('selectedRoute'), revision]}
        key = hashlib.sha256(_dumps(binding).encode()).hexdigest()
        row = self._conn.execute(
            "SELECT MIN(json_extract(a.value, '$.due')) AS due FROM backfill_checkpoints AS b, "
            "json_each(b.state_json, '$.writerAttempts') AS a WHERE b.binding_digest=? "
            "AND json_extract(a.value, '$.due') > ?", (key, now)).fetchone()
        return row['due']

    def compile_sibling_reserved(self, ticket):
        checkpoint, sep, sibling = ticket.partition(':')
        if not sep:
            return False
        return self._conn.execute(
            "SELECT 1 FROM backfill_checkpoints AS b JOIN compile_jobs AS c "
            "ON c.job_id=json_extract(b.state_json, '$.binding.sourceJobId') "
            "JOIN json_each(b.state_json, '$.writerAttempts') AS a "
            "WHERE b.binding_digest=? AND a.key=? AND c.state='claimed'", (checkpoint, sibling)).fetchone() is not None

    def compile_sibling_result(self, ticket):
        row = self._conn.execute(
            "SELECT row_json FROM card_generations WHERE json_extract(row_json, '$.compileSibling')=? "
            "ORDER BY id DESC LIMIT 1", (ticket,)).fetchone()
        if row is None:
            return None
        generation = _loads(row['row_json'], {})
        return {key: generation[key] for key in ('action', 'targetPath', 'sourceRevisions', 'sourceRefreshEventId')
                if key in generation}

    def backfill_checkpoint_bindings(self, cohort: list) -> list:
        """Find legacy binding keys for a cohort, paid answers before empty claims."""
        return [(row['binding_digest'], _loads(row['binding'], {})) for row in self._conn.execute(
            "SELECT binding_digest, json_extract(state_json, '$.binding') AS binding "
            "FROM backfill_checkpoints WHERE json_extract(state_json, '$.binding.cohort') = ? "
            "ORDER BY image_blob IS NULL, updated_ns DESC, binding_digest",
            (_dumps(cohort),))]

    def put_backfill_checkpoint(self, binding_digest: str, state: dict, raw: bytes,
                                image: bytes | None = None, *, superseded=(), source_claim=None) -> None:
        """Insert or replace one checkpoint; state and answer change in one transaction."""
        with self._write_tx() as cur:
            if source_claim is not None:
                job_id, token = source_claim
                if not _owns_paid_claim(cur, f'compile:{job_id}:checkpoint', token):
                    raise PipelineError('checkpoint_claim_lost')
            cur.execute(
                'INSERT INTO backfill_checkpoints(binding_digest, state_json, raw_blob, image_blob, updated_ns) '
                'VALUES(?, ?, ?, ?, ?) ON CONFLICT(binding_digest) DO UPDATE SET state_json = excluded.state_json, '
                'raw_blob = excluded.raw_blob, image_blob = excluded.image_blob, updated_ns = excluded.updated_ns',
                (binding_digest, _dumps(state), raw, image, time.time_ns()),
            )
            if superseded:
                cur.executemany('DELETE FROM backfill_checkpoints WHERE binding_digest = ?',
                                ((old,) for old in superseded))

    def delete_backfill_checkpoint(self, binding_digest: str) -> bool:
        with self._write_tx() as cur:
            cur.execute('DELETE FROM backfill_checkpoints WHERE binding_digest = ?', (binding_digest,))
            return cur.rowcount == 1
