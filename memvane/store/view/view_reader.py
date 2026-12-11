"""Pinned lexical reads of immutable candidate generations, never live authority."""
from __future__ import annotations
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import sqlite3
import time
import uuid
from memvane.store.blob import blob_values as v
from memvane.store.view import view_values as vals
from memvane.store.blob.blob_values import BlobStoreError
from memvane.store.blob.blob_store import _worktree_record
from memvane.store.checkout import checkout_view as checkout
from memvane.store.view import view_fts as fts
from memvane.store.view import view_values as vals
MAX_PINS = 128
PROBE_PROGRESS_STEPS = 64

def _bound_busy(db, deadline, previous=None):
    if previous is None:
        previous = db.execute('PRAGMA busy_timeout').fetchone()[0]
        ms = max(1, int(math.ceil(max(0.0, deadline - time.monotonic()) * 1000)))
        db.execute(f'PRAGMA busy_timeout={min(previous, ms) if previous > 0 else ms}').close()
        return previous
    db.execute(f'PRAGMA busy_timeout={int(previous)}').close()


@dataclass(frozen=True)
class ViewPin:
    view_id: str
    gen_id: str
    epoch: int
    incarnation: str
    token: str


def _remaining(deadline):
    if time.monotonic() >= deadline:
        v.fail('fts_deadline_exceeded')


def _sqlite_interrupted(exc):
    if isinstance(exc, BlobStoreError):
        if exc.reason != 'candidate_io_failed':
            return False
        # _session wraps SQLite failures while preserving their exception link.
        exc = exc.__cause__ if exc.__cause__ is not None else exc.__context__
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is not None:
        return code == getattr(sqlite3, 'SQLITE_INTERRUPT', 9)
    # Python 3.9 does not expose the numeric SQLite error code.
    return exc.args == ('interrupted',)


def _query(query, limit, prefixes, exclusions, seconds, cards=None):
    from memvane.store.view.view_vectors import card_pairs
    card_pairs(cards, 'fts_filter_invalid')
    if (not isinstance(query, str) or not query or type(limit) is not int
            or not 1 <= limit <= 100 or type(seconds) not in (int, float)):
        v.fail('fts_query_invalid')
    try:
        if not math.isfinite(seconds) or not 0 < seconds <= 30 or len(query.encode('utf8')) > 4096:
            v.fail('fts_query_invalid')
    except (UnicodeError, OverflowError):
        v.fail('fts_query_invalid')
    for items, maximum in ((prefixes, 32), (exclusions, 256)):
        if items is not None:
            if type(items) is not list or len(items) > maximum:
                v.fail('fts_filter_invalid')
            for path in items:
                v.relative(path)
    return time.monotonic() + seconds


def _locators(spans):
    """Sorted line locators; any span kind but the two line kinds refuses the read."""
    from memvane.wiki.card import api as source_spans
    for span in spans:
        if not isinstance(span, dict) or span.get('kind') not in (v.LEGACY_LINE_SPAN, v.LINE_SPAN):
            v.fail('legacy_card_trust_invalid')
    ordered = sorted(spans, key=lambda span: (span['path'], span['startLine'], span['endLine']))
    return [source_spans.locator(span) for span in ordered]


def _card_locations(db, gen_id, paths):
    """Line locators from one legacy generation's card sources."""
    locations = {}
    sql = ('SELECT wiki_path,spans_json FROM card_sources WHERE gen_id=? AND wiki_path IN (' +
           ','.join('?' for _ in paths) + ') ORDER BY wiki_path,ordinal')
    for source in db.execute(sql, (gen_id, *paths)):
        locations.setdefault(source['wiki_path'], []).extend(v.parse_canonical(source['spans_json']))
    return {path: _locators(spans) for path, spans in locations.items() if spans}


class ReaderMixin:
    @contextmanager
    def _reading(self, deadline, *, progress_steps=1000, bound_busy=False):
        if self._closed:
            v.fail('view_store_closed')
        _remaining(deadline)
        query_only = self._db.execute('PRAGMA query_only').fetchone()[0]
        self._db.execute('PRAGMA query_only=ON').close()
        prev_busy = _bound_busy(self._db, deadline) if bound_busy else None
        self._db.set_progress_handler(lambda: int(time.monotonic() >= deadline), progress_steps)
        try:
            with self._session() as db:
                yield db
                _remaining(deadline)
        except (BlobStoreError, sqlite3.Error) as exc:
            if _sqlite_interrupted(exc) and time.monotonic() >= deadline:
                v.fail('fts_deadline_exceeded')
            raise
        finally:
            self._db.set_progress_handler(None, 0)
            if prev_busy is not None:
                _bound_busy(self._db, deadline, prev_busy)
            if not query_only:
                self._db.execute('PRAGMA query_only=OFF').close()

    def _sealed_handle(self, db, generation, live_handle=None):
        capture = v.parse_canonical(generation['checkout_evidence'])
        if (not checkout._capture_shape(capture)
                or checkout._digest({k: x for k, x in capture.items() if k != 'checkoutDigest'}) != capture['checkoutDigest']
                or capture['repoId'] != self._repository['repoId']
                or capture['viewId'] != generation['view_id']):
            v.fail('generation_capture_invalid')
        saved = db.execute('SELECT * FROM worktrees WHERE worktree_id=?', (capture['worktreeId'],)).fetchone()
        if saved is None:
            v.fail('generation_capture_invalid')
        saved = dict(saved)
        record = _worktree_record(saved, self._repository, self._policy)
        evidence = capture['evidence']
        if (any(not checkout._persistent_directory_equal(record[k], evidence[k])
                for k in ('project', 'checkout', 'gitDir'))
                or not checkout._persistent_directory_equal(self._repository['commonGitDir'], evidence['commonGitDir'])
                or any(evidence[k] != self._repository[k] for k in ('projectRelative', 'gitObjectFormat'))):
            v.fail('generation_capture_invalid')
        handle = self._handle_type(view_id=capture['viewId'], worktree_id=capture['worktreeId'],
            branch_key=capture['branchKey'], head_oid=capture['headOid'],
            checkout_digest=capture['checkoutDigest'], policy_digest=self._policy,
            incarnation=self._incarnation, token='sealed')
        if live_handle is not None and (
                handle.view_id, handle.worktree_id, handle.branch_key) != (
                live_handle.view_id, live_handle.worktree_id, live_handle.branch_key):
            v.fail('generation_view_mismatch')
        return handle, dict(handle=handle, capture=capture, binding=saved['binding_digest']), saved


    def _commit_stamp(self, db):
        """Changes whenever any commit could have touched the store since the last stamp.

        ``data_version`` moves on another connection's commit, ``total_changes``
        on this connection's own writes and ``schema_version`` on DDL. Read
        inside a read transaction, so it describes that transaction's snapshot.
        """
        return (db.execute('PRAGMA main.data_version').fetchone()[0], self._db.total_changes,
                db.execute('PRAGMA main.schema_version').fetchone()[0])

    def _read_pinned(self, db, pin, deadline):
        """``_read_generation`` for a pin, reusing its last full verification.

        Sealed generation rows are immutable (schema triggers, FTS authorizer).
        While no commit at all reached the store since the pin's last full
        verification (same commit stamp), the database is the one that was
        verified, so its derived stage is reused after re-reading the
        generation and seal rows. Any commit, including an out-of-band one,
        re-runs the full verification and refreshes the reuse.
        """
        return self._rows_read_pinned(db, pin, deadline)

    def pin_view(self, handle, *, deadline=None):
        if self._closed:
            v.fail('view_store_closed')
        now=time.monotonic()
        if deadline is None:
            deadline=now+30
        elif type(deadline) not in (int,float) or not math.isfinite(deadline):
            v.fail('fts_query_invalid')
        else:
            deadline=min(deadline,now+30)
        _remaining(deadline)
        return self._rows_pin(handle, deadline)

    def _pinned(self, pin):
        if self._closed:
            v.fail('view_store_closed')
        record = self._pins.get(pin.token) if type(pin) is ViewPin and isinstance(pin.token, str) else None
        if (record is None or record['pin'] is not pin or pin.incarnation != self._incarnation
                or (pin.view_id, pin.gen_id, pin.epoch, pin.incarnation, pin.token) != record['fields']):
            v.fail('view_pin_invalid')
        return record

    def release(self, pin):
        self._pinned(pin); del self._pins[pin.token]

    def pin_verification(self, pin):
        """Transient ``{pinVerified: receipt|full}`` of the pin's generation check."""
        return {'pinVerified': self._pinned(pin)['verified']['pinVerified']}

    def _snapshot_state(self, current, original, deadline):
        if current['checkoutDigest'] == original['checkoutDigest']: return 'published_snapshot'
        if current['headOid'] == original['headOid']: return 'stale_snapshot'
        if current['headOid'] is None or original['headOid'] is None: return 'lineage_unverified'
        _remaining(deadline)
        try:
            code, _ = checkout._git(['merge-base', '--is-ancestor', original['headOid'], current['headOid']], current['projectRoot'], deadline, ok=(0, 1))
        except checkout.CheckoutUnavailable:
            _remaining(deadline)
            return 'lineage_unverified'
        return 'stale_snapshot' if code == 0 else 'lineage_changed'

    def search(self, pin, fts_query, limit, *, path_prefixes=None, excluded_paths=None, deadline_seconds=2, excluded_cards=None):
        return self._rows_search(pin, fts_query, limit, path_prefixes=path_prefixes, excluded_paths=excluded_paths, deadline_seconds=deadline_seconds, excluded_cards=excluded_cards)

    def probe_terms(self, pin, fts_queries, limit, *, excluded_paths=None, deadline_seconds=2):
        """``[(hit count up to limit, best bm25 score or None), ...]`` of each query, in order.

        A count-only diagnostic read in one read session on the pinned head: no card body,
        checkout observation or snapshot state is read, so it proves nothing about any card.
        A deadline ends it early with the queries finished so far. The lowest bm25 is best.
        """
        from memvane.store.view.view_rows import _pin_seal
        if type(fts_queries) is not list or not 1 <= len(fts_queries) <= 16: v.fail('fts_query_invalid')
        for query in fts_queries: _query(query, limit, None, excluded_paths, deadline_seconds)
        deadline = time.monotonic() + deadline_seconds
        record = self._pinned(pin)
        answer = []
        try:
            with self._reading(deadline, progress_steps=PROBE_PROGRESS_STEPS, bound_busy=True) as db:
                head = self._rows_head_row(db, pin.view_id)
                if (head.ordinal, head.gen_id, head.epoch) != (record['ordinal'], pin.gen_id, pin.epoch):
                    v.fail('view_head_changed')
                generation, _ = self._rows_verified(db, head, record['entry']['handle'], deadline, record)
                if _pin_seal(generation) != record['seal']:
                    v.fail('view_pin_changed')
                name = fts.head_table(pin.view_id)
                extra, excluded = '', list(excluded_paths or ())
                if excluded:
                    extra = ' AND c.path NOT IN (' + ','.join('?' for _ in excluded) + ')'
                for query in fts_queries:
                    _remaining(deadline)
                    try:
                        rows = db.execute(f'''SELECT bm25({name},1.5,4.0,1.0,0.0) AS score FROM {name}
                            JOIN s_cards c ON c.view_id=? AND c.gen_to IS NULL AND c.path={name}.path_key
                            WHERE {name} MATCH ? AND c.eligible=1 {extra}
                            ORDER BY score ASC LIMIT ?''', (pin.view_id, query, *excluded, limit)).fetchall()
                    except sqlite3.Error:
                        _remaining(deadline)
                        v.fail('fts_query_invalid')
                    answer.append((len(rows), rows[0]['score'] if rows else None))
        except BlobStoreError:
            # Out of time: the queries finished so far are the answer.
            if time.monotonic() < deadline:
                raise
        return answer

    def card_locations(self, pin, paths, *, deadline_seconds=2, include_revisions=False):
        """Return pinned line locators, with the published source revisions on request."""
        return self._rows_card_locations(pin, paths, deadline_seconds, include_revisions=include_revisions)

    def _rows_card_revisions(self, db, view_id, ordinal, paths):
        sql = '''SELECT s.card_path,s.source_path,o.*,c.source_sha,c.byte_length
                FROM s_card_sources s JOIN s_source_observations o ON o.observation_id=s.observation_id
                LEFT JOIN s_source_content c ON c.content_id=o.content_id
                WHERE s.view_id=? AND s.gen_from<=? AND (s.gen_to IS NULL OR s.gen_to>?)
                  AND s.card_path IN (''' + ','.join('?' for _ in paths) + ') ORDER BY s.card_path,s.source_path'
        revisions = {}
        cache = {'fingerprints': {}, 'worktrees': {}}
        for row in db.execute(sql, (view_id, ordinal, ordinal, *paths)):
            observation = vals.check_source_observation({
                key: row[key] for key in ('observation_id', *vals.SOURCE_OBSERVATION_FIELDS)})
            path = row['source_path']
            if observation['path'] != path:
                v.fail('card_source_invalid')
            if observation['legacy_fingerprint_id'] is not None:
                evidence = self._fingerprint(observation['legacy_fingerprint_id'], cache=cache)
                if evidence['path'] != path:
                    v.fail('card_source_invalid')
            else:
                evidence = vals.check_source_content(
                    {key: row[key] for key in ('content_id', 'source_sha', 'byte_length')},
                    row['source_sha'], row['byte_length'])
            revisions.setdefault(row['card_path'], []).append(
                (path, evidence['source_sha'], evidence['byte_length']))
        return {path: tuple(sources) for path, sources in revisions.items()}

    def _rows_card_locations(self, pin, paths, deadline_seconds, *, include_revisions=False):
        """Line locators of pinned cards from their row metadata; no source file is opened."""
        if (not isinstance(paths, (list, tuple)) or len(paths) > 100
                or any(type(path) is not str or not path for path in paths)):
            v.fail('card_locations_invalid')
        deadline = time.monotonic() + deadline_seconds
        record = self._pinned(pin)
        if not paths:
            return ({}, {}) if include_revisions else {}
        with self._reading(deadline) as db:
            head = self._rows_head_row(db, pin.view_id)
            if (head.ordinal, head.gen_id, head.epoch) != (record['ordinal'], pin.gen_id, pin.epoch):
                v.fail('view_head_changed')
            wanted = list(dict.fromkeys(paths))
            chosen = set(wanted)
            # Legacy imports keep line spans in card metadata; ordinary cards in card source rows.
            spans = {}
            for row in self._rows_open_card_sources(db, pin.view_id, head.ordinal, card_paths=wanted):
                spans.setdefault(row['card_path'], []).extend(self._rows_card_source_spans(row))
            result = {}
            for row in self._rows_open(db, pin.view_id, head.ordinal):
                if row['path'] not in chosen:
                    continue
                found = v.parse_canonical(row['metadata_json']).get('spans', []) + spans.get(row['path'], [])
                if found:
                    result[row['path']] = _locators(found)
            if include_revisions:
                return result, self._rows_card_revisions(db, pin.view_id, head.ordinal, wanted)
            return result

    def verify_views(self):
        v.fail('row_format_unsupported')
