"""Writers and bounded readers for exact source extraction receipts."""
import time
import hashlib

from memvane.wiki.pipeline.decisions import _write_progress
from memvane.wiki.pipeline.types import (PAID_ATTEMPT_KIND, SOURCE_EXTRACTION_RESULT_KIND,
                                         SOURCE_RESULT_OUTCOMES, PipelineError, source_result_key)


class SourceResultsMixin:
    def has_discovery_scopes(self):
        return self._conn.execute(
            "SELECT 1 FROM pipeline_meta WHERE key GLOB 'discovery.fullProgress:*:refs/heads/*' LIMIT 1"
        ).fetchone() is not None

    def prune_discovery_scopes(self, branches):
        with self._write_tx() as cur:
            if cur.execute("SELECT 1 FROM compile_jobs WHERE state IN ('queued','claimed') LIMIT 1").fetchone():
                return 0
            rows = cur.execute(
                "SELECT key,value FROM pipeline_meta WHERE key GLOB 'discovery.fullProgress:*:refs/heads/*'"
            ).fetchall()
            dead = [(key, value) for key, value in rows if key.split(':', 2)[2] not in branches]
            cur.executemany('DELETE FROM pipeline_meta WHERE key=? AND value=?', dead)
            return cur.rowcount

    def _reserve_paid_slot(self, cur, key, prev, progress, slots, reservation, source_guard):
        """Return (terminal, slots) for a new entry, or (None, slots) while a transport wait is due."""
        wait = prev.get('transport')
        if wait and wait.get('due') is not None and wait['due'] > time.time():
            return None, slots
        terminal = slots >= 2
        if not terminal and source_guard is not None:
            # The revision-level crash guard admits one unreturned paid call and one retry.
            terminal = not self._reserve_source_entry(cur, source_guard, key)
        if not terminal:
            progress.update(reservation=reservation, attempts=prev.get('attempts', 0) + 1)
            slots += 1
            progress.pop('quotaDuplicate', None)
        return terminal, slots

    def _reserve_source_entry(self, cur, guard, attempt):
        key, revision, blob, job_id, token = guard
        claim = cur.execute("SELECT 1 FROM compile_jobs WHERE job_id=? AND claim_token=? AND state='claimed' "
                            "AND source_collection=? AND source_path=?",
                            (job_id, token, revision['collection'], revision['path'])).fetchone()
        if not claim or self.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, source_result_key(revision)) is not None:
            raise PipelineError('source_admission_changed')
        sha = revision['sha256']
        row = self.get_suppression(PAID_ATTEMPT_KIND, key)
        state = row['payload'] if row is not None and row['bodyHash'] == sha else {}
        # An entry after an unreturned one spends the revision's one retry, whatever job or claim makes it.
        crossed = state.get('entered') is True
        used = state.get('retryUsed') is True
        if crossed and used:
            return False
        _write_progress(cur, PAID_ATTEMPT_KIND, key, sha,
                        {**state, 'source': revision, 'blobOid': blob, 'entered': True, 'attempt': attempt,
                         'jobId': job_id, 'claim': token, 'retryUsed': crossed or used,
                         'before': {'entered': crossed, 'retryUsed': used}}, time.time_ns())
        return True

    def _release_source_entry(self, cur, guard, *, refund=False):
        """Return evidence clears the slot; a no-charge refund only undoes its own entry."""
        key, revision, _blob, job_id, token = guard
        sha = revision['sha256']
        row = self.get_suppression(PAID_ATTEMPT_KIND, key)
        if (row is not None and row['bodyHash'] == sha and row['payload'].get('jobId') == job_id
                and row['payload'].get('claim') == token):
            payload = {key: value for key, value in row['payload'].items() if key != 'before'}
            before = row['payload'].get('before') if refund else None
            if isinstance(before, dict):
                payload.update(entered=before.get('entered') is True, retryUsed=before.get('retryUsed') is True)
            else:
                payload.update(entered=False, retryUsed=False)
            _write_progress(cur, PAID_ATTEMPT_KIND, key, sha, payload, time.time_ns())

    def checkpoint_source_entry(self, guard):
        with self._write_tx() as cur:
            self._release_source_entry(cur, guard)

    def write_source_result(self, revision, payload, *, expected=None):
        """First extraction wins; only an exact observed row can be replaced."""
        try:
            source = {k: revision[k] for k in ('collection', 'path', 'sha256', 'size')}
            collection, path, sha, size = source.values()
            valid = (isinstance(collection, str) and bool(collection)
                     and isinstance(path, str) and not any(part in ('', '.', '..') for part in path.split('/'))
                     and isinstance(sha, str) and len(sha) == 64 and all(c in '0123456789abcdef' for c in sha)
                     and type(size) is int and size >= 0 and payload['outcome'] in SOURCE_RESULT_OUTCOMES)
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise PipelineError('invalid_source_extraction_result')
        key = source_result_key(source)
        body = {**payload, 'source': source, 'version': 1}
        with self._write_tx() as cur:
            if self.get_suppression(SOURCE_EXTRACTION_RESULT_KIND, key) != expected:
                return False
            _write_progress(cur, SOURCE_EXTRACTION_RESULT_KIND, key, sha, body, time.time_ns())
            attempt = 'source-extract:' + hashlib.sha256(key.encode()).hexdigest()
            cur.execute('DELETE FROM suppressions WHERE kind=? AND key=? AND body_hash=?',
                        (PAID_ATTEMPT_KIND, attempt, sha))
        return True

    def source_result_page(self, after, limit):
        # Limit replay bytes as well as rows. An older oversized receipt gets a
        # page of its own and keeps its complete image for the final delete CAS.
        rows = self._conn.execute(
            "WITH page AS (SELECT kind,key,length(CAST(payload_json AS BLOB)) AS bytes FROM suppressions "
            "WHERE key>? AND (kind=? OR (kind=? AND key GLOB 'source-extract:*')) ORDER BY key LIMIT ?), "
            "sizes AS (SELECT kind,key,sum(bytes) OVER (ORDER BY key) AS total, "
            "row_number() OVER (ORDER BY key) AS pos FROM page) "
            "SELECT s.kind,s.key,s.updated_ns,s.body_hash,s.payload_json,"
            "(SELECT max(total) FROM sizes)>? FROM sizes JOIN suppressions s USING(kind,key) "
            "WHERE pos=1 OR total<=? ORDER BY s.key",
            (after, SOURCE_EXTRACTION_RESULT_KIND, PAID_ATTEMPT_KIND, limit, 1024 * 1024, 1024 * 1024))
        return [dict(kind=r[0], key=r[1], updatedNs=r[2], bodyHash=r[3], payloadJson=r[4],
                     byteLimited=bool(r[5])) for r in rows]
