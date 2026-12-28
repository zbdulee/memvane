"""Compile-time retrieval, including cards not yet in the published generation.

The installer-bound index supplies bounded lexical/vector RRF candidates. A
private, disposable FTS overlay fills publication lag: each call inventories
metadata, but only new/changed card bodies are indexed. Cold bootstrap has a
per-call read budget, not a corpus-size limit. Half the budget follows newest
changes and half a persistent path cursor, so older cold cards cannot starve.
Neither index is a source of model-visible bytes; candidates are read live
through no-follow directory descriptors before returning their snippets.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import sys
import time

from memvane.kernel.persistent_identity import persistent_identity_equal
from memvane.settings import api as source_text
from memvane.wiki.card import api as wiki_card
from memvane.wiki.card.api import card_sources_allowed

REFRESH_FILES = 512
REFRESH_BYTES = 8 * 1024 * 1024
MAX_CARD_BYTES = 1024 * 1024
CANDIDATES = 20
RETRIEVAL_FLOOR = 0.3  # eligibility for a judge, never a duplicate verdict
# Compile-only relevance heuristic for hits without meaningful word overlap.
# This is neither a duplicate probability nor a calibrated semantic guarantee.
VECTOR_RELEVANCE_MIN_COSINE = 0.55
QUERY_SECONDS = 10.0
# The local embedder has a 2,048-token context, including its query prefix.
# UTF-8 bytes conservatively bound even byte-fallback Korean/emoji tokens.
# Lexical retrieval and evidence scoring still use the complete source query.
QUERY_VECTOR_BYTES = 1500
OVERLAY_SCHEMA = 1  # disposable porter unicode61 FTS, independent of route identity
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def visible(rel: str) -> bool:
    path = PurePosixPath(rel)
    return (bool(path.parts) and not path.is_absolute() and path.suffix == '.md'
            and all(part not in ('', '.', '..') and not part.startswith('.')
                    for part in rel.split('/'))
            and not source_text.is_wiki_meta_page(path))


def fingerprint(info) -> str:
    return json.dumps([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                       info.st_ctime_ns], separators=(',', ':'))


def _stored_equal(stored, live, device_index) -> bool:
    """A JSON list kept in the overlay database against this process's one.

    The overlay outlives a boot, so the entry at ``device_index`` (a boot-local
    device number) is left out. Two live fingerprints compare as strings.
    """
    if stored == live:
        return True
    try:
        return persistent_identity_equal(json.loads(stored), json.loads(live),
                                         device_index=device_index)
    except (TypeError, ValueError):
        return False


@contextmanager
def opened_directory(path: Path):
    """Open every absolute component without following a symlink."""
    if not path.is_absolute():
        raise ValueError('selected_wiki_source_unsafe')
    fd = os.open('/', _DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def inventory(wiki_fd: int, deadline: float, cursor=''):
    """Metadata only; hidden and symlink directories are never traversed."""
    found = {}
    complete = True
    last = cursor
    seeking = bool(cursor)

    def visit(fd, prefix):
        nonlocal complete, last, seeking
        with os.scandir(fd) as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    complete = False
                    return
                if entry.name.startswith('.'):
                    continue
                rel = prefix + entry.name
                # Resume a partial inventory in scandir order. Skipped names
                # need no file stat/read, so a pass advances beyond its old
                # expensive metadata window instead of sorting it again.
                if seeking and not entry.is_dir(follow_symlinks=False):
                    if rel == cursor:
                        seeking = False
                    continue
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, _DIRECTORY, dir_fd=fd)
                    try:
                        visit(child, rel + '/')
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode) and visible(rel):
                    found[rel] = fingerprint(info)
                    last = rel
    visit(wiki_fd, '')
    # A removed cursor starts a fresh cycle next time; never infer deletion
    # from a traversal that did not establish where the prior pass ended.
    return found, complete and not seeking, '' if complete else last


def read_live(wiki_fd: int, rel: str):
    """Stable bounded read; symlink ancestors and mutation races reject a hit."""
    if not visible(rel):
        return None
    fd = os.dup(wiki_fd)
    try:
        parts = rel.split('/')
        for part in parts[:-1]:
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        card = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                       dir_fd=fd)
        try:
            before = os.fstat(card)
            if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_CARD_BYTES:
                return None
            with os.fdopen(os.dup(card), 'rb') as stream:
                data = stream.read(MAX_CARD_BYTES + 1)
            if (len(data) > MAX_CARD_BYTES or fingerprint(before) !=
                    fingerprint(os.fstat(card)) or fingerprint(before) !=
                    fingerprint(os.stat(parts[-1], dir_fd=fd, follow_symlinks=False))):
                return None
            # The parent may have been renamed while the descriptor was held.
            # Walk the current path again; an old detached directory is not live.
            current = os.dup(wiki_fd)
            try:
                for part in parts[:-1]:
                    child = os.open(part, _DIRECTORY, dir_fd=current)
                    os.close(current)
                    current = child
                if fingerprint(os.stat(parts[-1], dir_fd=current,
                                       follow_symlinks=False)) != fingerprint(before):
                    return None
            finally:
                os.close(current)
            return data.decode('utf-8'), hashlib.sha256(data).hexdigest(), fingerprint(before)
        finally:
            os.close(card)
    except (OSError, UnicodeError):
        return None
    finally:
        os.close(fd)


def meaningful(text: str) -> str:
    text = wiki_card.normalize_newlines(text)
    end = text.find('\n---\n', 4) if text.startswith('---\n') else -1
    return wiki_card.extract_card_body(text, end + 5 if end >= 0 else 0)[0]


def terms(text: str) -> set[str]:
    return set(re.findall(r'\w+', text.casefold()))


def lexical_atoms(text: str) -> list[str]:
    """Bounded query atoms shared by overlay retrieval and live-body evidence."""
    from memvane.recall.types import EN_STOPWORDS, KO_STOPWORDS
    from memvane.recall.api import strip_ko_suffix
    from memvane.recall.api import fts_atom
    words = list(dict.fromkeys(strip_ko_suffix(word) for word in
                               re.findall(r'\w+', text.casefold())))
    words = [word for word in words if 2 <= len(word) <= 128
             and word not in EN_STOPWORDS and word not in KO_STOPWORDS]
    # Keep the index's early terms and spread the rest across a long source,
    # including its tail, rather than using only alphabetically early terms.
    if len(words) > 24:
        words = list(dict.fromkeys(words[:6] +
                     [words[i * (len(words) - 1) // 17] for i in range(18)]))
    return [atom for word in words if (atom := fts_atom(word))]


@contextmanager
def lexical_probe(text: str, deadline: float):
    """Use the index tokenizer on meaningful current bytes, never metadata.

    One in-memory connection is reused for at most forty candidate bodies.
    The exact-overlap fast path needs no SQL; this probe preserves Korean
    suffix normalization and English Porter/prefix hits when vectors are cold.
    """
    from memvane.kernel.errors import IndexContractError, _qmd_fts_text
    db = sqlite3.connect(':memory:')
    try:
        db.execute("CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='porter unicode61')")
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
        query = ' OR '.join(lexical_atoms(text))

        def supported(body):
            if not query:
                return False
            if time.monotonic() >= deadline:
                return None
            try:
                db.execute('DELETE FROM probe')
                db.execute('INSERT INTO probe VALUES (?)',
                           (_qmd_fts_text(body, deadline=deadline),))
                return db.execute('SELECT 1 FROM probe WHERE probe MATCH ? LIMIT 1',
                                  (query,)).fetchone() is not None
            except sqlite3.OperationalError as exc:
                if str(exc) != 'interrupted':
                    raise
                return None
            except IndexContractError as exc:
                if str(exc) != 'fts_deadline_exceeded':
                    raise
                return None
        yield supported
    finally:
        db.close()


def _check_overlay(fd):
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('selected_wiki_overlay_unsafe')
    for name in ('cards.sqlite', 'cards.sqlite-journal', 'cards.sqlite-wal',
                 'cards.sqlite-shm'):
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError('selected_wiki_overlay_unsafe')


def sweep_pending(root):
    from contextlib import closing
    try:
        base = source_text.compile_dir(root, create=False)
        if base is None:
            return False
        private = base / 'wiki-retrieval'
        with opened_directory(private) as fd:
            _check_overlay(fd)
            # The first read may have to roll back a killed writer's hot journal.
            uri = (private / 'cards.sqlite').as_uri() + '?mode=rw'
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
                db.execute('PRAGMA query_only=ON')
                if db.execute('PRAGMA user_version').fetchone()[0] != OVERLAY_SCHEMA:
                    return False
                row = db.execute("SELECT value FROM state WHERE key='dedup_cursor'").fetchone()
                return bool(row and row[0])
    except (OSError, ValueError, sqlite3.Error):
        return False


def _discard_corrupt_overlay(db, fd, inode):
    # A DatabaseError may come from the ledger callback. Only drop a proven bad overlay.
    try:
        if db.execute('PRAGMA quick_check').fetchone() == ('ok',):
            return
    except sqlite3.DatabaseError as exc:
        if type(exc) is not sqlite3.DatabaseError:
            return
    db.close()
    if os.stat('cards.sqlite', dir_fd=fd, follow_symlinks=False).st_ino == inode:
        for name in ('cards.sqlite-journal', 'cards.sqlite'):
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass


@contextmanager
def overlay(root: Path, bound):
    """Private SQLite transaction; failed refreshes never publish partial FTS."""
    from memvane.wiki.workspace import api as wiki_selected_laya
    wiki_selected_laya.recheck(bound)
    base = source_text.compile_dir(root, create=True)
    if base is None:
        raise ValueError('selected_wiki_overlay_unsafe')
    private = base / 'wiki-retrieval'
    with opened_directory(base) as parent:
        try:
            os.mkdir(private.name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        fd = os.open(private.name, _DIRECTORY, dir_fd=parent)
        try:
            _check_overlay(fd)
            created = os.open('cards.sqlite', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                              0o600, dir_fd=fd)
            inode = os.fstat(created).st_ino
            os.close(created)
            db = sqlite3.connect(str(private / 'cards.sqlite'), timeout=2)
            try:
                db.execute('PRAGMA journal_mode=DELETE')
                db.execute('PRAGMA synchronous=FULL')
                db.execute('CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)')
                db.execute('CREATE TABLE IF NOT EXISTS cards (path TEXT PRIMARY KEY, stamp TEXT, sha TEXT)')
                db.execute('CREATE TABLE IF NOT EXISTS seen (path TEXT PRIMARY KEY)')
                db.commit()
                db.execute('BEGIN IMMEDIATE')
                version = db.execute('PRAGMA user_version').fetchone()[0]
                if version not in (0, OVERLAY_SCHEMA):
                    raise ValueError('selected_wiki_overlay_schema_unsupported')
                db.execute('CREATE TABLE IF NOT EXISTS swept (path TEXT, other TEXT, sha TEXT, PRIMARY KEY(path, other))')
                if version == 0:
                    # Only disposable retrieval data changes. DDL and cached
                    # stamps reset in this transaction so a crash cannot leave
                    # an empty new FTS paired with apparently indexed cards.
                    db.execute('DROP TABLE IF EXISTS search')
                    db.execute("CREATE VIRTUAL TABLE search USING fts5(path UNINDEXED, body, tokenize='porter unicode61')")
                    for table in ('cards', 'seen', 'state', 'swept'):
                        db.execute('DELETE FROM ' + table)
                    db.execute(f'PRAGMA user_version={OVERLAY_SCHEMA}')
                yield db
                wiki_selected_laya.recheck(bound)
                db.commit()
            except BaseException as exc:
                db.rollback()
                if type(exc) is sqlite3.DatabaseError:
                    _discard_corrupt_overlay(db, fd, inode)
                raise
            finally:
                db.close()
        finally:
            os.close(fd)


# Position of the wiki root's device number in the overlay identity list.
IDENTITY_DEVICE_INDEX = 5


def refresh(db, wiki_fd, bound, wiki, deadline):
    from memvane.settings.api import SkipPaths

    decision = bound[0]
    policy = SkipPaths.policy(decision.get('projectRoot', wiki.parent.parent),
                              decision['recallSettings']['skipPaths'], physical=True, deadline=deadline)
    identity = json.dumps([decision.get(key) for key in
                          ('installId', 'scopeId', 'dbIncarnation', 'generation')]
                         + [str(wiki),
                            os.fstat(wiki_fd).st_dev, os.fstat(wiki_fd).st_ino,
                            policy], sort_keys=True)
    previous = db.execute("SELECT value FROM state WHERE key='identity'").fetchone()
    if previous is None or not _stored_equal(previous[0], identity, IDENTITY_DEVICE_INDEX):
        db.execute('DELETE FROM cards')
        db.execute('DELETE FROM search')
        db.execute('DELETE FROM seen')
        db.execute('DELETE FROM swept')
        db.execute("DELETE FROM state WHERE key!='dedup_cursor'")
        db.execute("INSERT INTO state VALUES ('identity', ?)", (identity,))
    cursor = db.execute("SELECT value FROM state WHERE key='scan_cursor'").fetchone()
    cursor = cursor[0] if cursor else ''
    if not cursor:
        db.execute('DELETE FROM seen')
    # Metadata and body refresh have separate windows. A partial inventory
    # must leave time to index the bodies it found before advancing its cursor;
    # otherwise cold/unpublished cards can be skipped on every scan cycle.
    metadata_deadline = min(deadline - 1.0, time.monotonic() + 1.0)
    files, complete, last = inventory(wiki_fd, metadata_deadline, cursor)
    db.executemany('INSERT OR IGNORE INTO seen VALUES (?)', ((rel,) for rel in files))
    db.execute("INSERT OR REPLACE INTO state VALUES ('scan_cursor', ?)",
               ('' if complete else last,))
    stored = dict(db.execute('SELECT path, stamp FROM cards'))
    seen = set(row[0] for row in db.execute('SELECT path FROM seen')) if complete else set()
    for rel in (stored.keys() - seen) if complete else ():
        db.execute('DELETE FROM swept WHERE path=? OR other=?', (rel, rel))
        db.execute('DELETE FROM cards WHERE path=?', (rel,))
        db.execute('DELETE FROM search WHERE path=?', (rel,))
    changed = [rel for rel, stamp in files.items() if not _stored_equal(stored.get(rel), stamp, 0)]
    newest = sorted(changed, key=lambda rel: (-json.loads(files[rel])[3], rel))
    recent = newest[:REFRESH_FILES // 2]
    cursor = db.execute("SELECT value FROM state WHERE key='cursor'").fetchone()
    cursor = cursor[0] if cursor else ''
    fair = sorted(set(changed) - set(recent))
    fair = [rel for rel in fair if rel > cursor] + [rel for rel in fair if rel <= cursor]
    fair = fair[:REFRESH_FILES - len(recent)]
    # Interleave both cohorts so neither the byte nor the time budget can be
    # exhausted by recent writes before older cold cards get a turn.
    chosen = []
    for i in range(max(len(recent), len(fair))):
        if i < len(recent):
            chosen.append(recent[i])
        if i < len(fair):
            chosen.append(fair[i])
    total = 0
    refreshed = 0
    oversize = 0
    for rel in chosen:
        if time.monotonic() >= deadline:
            break
        size = json.loads(files[rel])[2]
        if size <= MAX_CARD_BYTES and total + size > REFRESH_BYTES:
            continue
        total += size if size <= MAX_CARD_BYTES else 0
        oversize += size > MAX_CARD_BYTES
        live = read_live(wiki_fd, rel)
        # Invalid/oversize/excluded files are metadata-cached too: do not keep
        # rereading them each query. A policy or file change invalidates that.
        db.execute('DELETE FROM search WHERE path=?', (rel,))
        db.execute('DELETE FROM swept WHERE path=? AND sha!=?', (rel, live[1] if live else ''))
        db.execute('INSERT OR REPLACE INTO cards VALUES (?, ?, ?)',
                   (rel, files[rel], live[1] if live else ''))
        if live and live[2] == files[rel] and card_sources_allowed(
                live[0], policy, include_declared=True):
            from memvane.kernel.errors import _qmd_fts_text
            db.execute('INSERT INTO search VALUES (?, ?)',
                       (rel, _qmd_fts_text(meaningful(live[0]))))
        refreshed += 1
        if rel in fair:
            db.execute("INSERT OR REPLACE INTO state VALUES ('cursor', ?)", (rel,))
    remaining = len(changed) - refreshed
    status = {'state': 'deferred' if remaining or not complete else 'ready',
              'remaining': remaining, 'inventoryComplete': complete,
              'refreshed': refreshed, 'oversize': oversize}
    return status


def overlay_paths(db, text, deadline, exclusions, name):
    atoms = lexical_atoms(text)
    if not atoms:
        return []
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
    db.create_function('compile_allowed', 2,
                       lambda path, sha: int(name + '/' + path not in exclusions[0]
                                             and sha not in exclusions[1]))
    try:
        return list(db.execute('SELECT search.path, cards.sha FROM search JOIN cards '
                               'ON cards.path=search.path WHERE search MATCH ? '
                               'AND compile_allowed(search.path, cards.sha) '
                               'ORDER BY bm25(search), search.path LIMIT ?',
                               (' OR '.join(atoms), CANDIDATES)))
    except sqlite3.OperationalError as exc:
        if str(exc) != 'interrupted':
            raise
        return None
    finally:
        db.set_progress_handler(None, 0)


def query_provider(bound):
    """Only ask an already warm reviewed provider; no model is started here."""
    from memvane.recall.types import VectorUnavailable
    from memvane.kernel.errors import IndexContractError
    from memvane.provider.api import reviewed_provider
    from memvane.resident.api import admit_query
    provider = reviewed_provider(bound[1]['providerManifest'])
    try:
        admit_query()
    except Exception:
        # As in host recall, refused query admission means lexical only.
        def unavailable(*_args):
            raise VectorUnavailable('compile_provider_unavailable')
        return unavailable

    def query(text, profile):
        encoded = text.encode('utf-8')
        vector_text = (encoded[:QUERY_VECTOR_BYTES].decode('utf-8', errors='ignore')
                       if len(encoded) > QUERY_VECTOR_BYTES else text)
        try:
            return provider(vector_text, profile)
        except IndexContractError as exc:
            if str(exc) != 'provider_unavailable':
                raise
            raise VectorUnavailable('provider_unavailable') from exc
    return query


@contextmanager
def _schema3_search(bound, text):
    """Lexical and vector candidates from the journal-selected schema3 view head.

    The same persisted reader endpoint and row shape as schema3 recall
    (``resolve_endpoint`` + ``query_endpoint``), held under the sync owner
    like the v5 runtime path; no v6 component is opened. The view store has
    no exclusion table. When the head is a vector generation of an approved
    profile and a warm provider answers (``query_provider``), the same head's
    exact cosine list (``search_exact``: a card's best chunk, as the v6
    ``vectorCosines``) adds vector-only candidates and carries the cosine the
    vector-only relevance rule needs; otherwise the list is lexical only.
    """
    from memvane.journal import api as reader
    from memvane.recall import api as dispatch
    from memvane.journal import api as lease
    from memvane.settings import api as project_dir
    from memvane.route.api import wiki_index_roots
    from memvane.runtime.api import sync_owner
    from memvane.journal.api import owned_selected_proof as _owned_selected_proof
    from memvane.kernel.bundle_paths import plugin_root
    from memvane.kernel.resource_deferred import ResourceDeferred
    decision, proof = bound
    project = Path(decision['projectRoot'])
    names = tuple(sorted(wiki_index_roots(decision['collections'])))
    with sync_owner(Path(decision['storePath'])) as owner:
        if owner is None:
            raise ResourceDeferred('owner_busy')
        if _owned_selected_proof(decision, owner) != proof:
            raise ValueError('selected_compile_proof_changed')
        with lease.resolve_endpoint(project, action='recall',
                                    host_root=plugin_root()) as endpoint:
            if endpoint.record.get('store_format') != 'schema3':
                raise ValueError('selected_store_format_changed')
            _record, _raw, current = reader.recheck_reader(endpoint)
            if current.get('installId') != proof.get('installId'):
                raise ValueError('selected_compile_proof_changed')
            result = dispatch.query_endpoint(
                endpoint, checkout=project, prompt=text, query_vector=None,
                deadline=time.monotonic() + QUERY_SECONDS, snapshot=None, decision=decision,
                provider=None, authority=endpoint)
            cosines = _schema3_cosines(bound, _record, current, text, result.data_generation)
        if _owned_selected_proof(decision, owner) != proof:
            raise ValueError('selected_compile_proof_changed')
    rows = [(row['path'].split('/', 1)[1], row['hash']) for row in result.rows
            if row['path'].partition('/')[0] in names]
    seen = set(rows)
    found = [(rel, sha, cosines.get((rel, sha))) for rel, sha in rows]
    found.extend((rel, sha, score) for (rel, sha), score in cosines.items() if (rel, sha) not in seen)
    yield found, (frozenset(), frozenset()), names[0], 'bound'


def _schema3_cosines(bound, record, current, text, generation):
    """``{(wiki path, blob_sha): cosine}`` of the schema3 head's exact vector list.

    Empty when the head is lexical, its profile is not the install's
    approved one, the warm provider does not answer, or the head moved from
    ``generation`` (the lexical rows' generation).
    """
    from memvane.recall.types import VectorUnavailable
    from memvane.journal import api as reader
    from memvane.recall.api import approved_profile_matches
    from memvane.store.types import DEFERRED
    from memvane.store.types import BlobStoreError
    from memvane.store.api import pinned_vector, vector_profile
    decision, _proof = bound
    if record.get('vector_profile') is None:
        return {}
    deadline = time.monotonic() + QUERY_SECONDS
    with reader.pin_schema3(record, deadline=deadline) as (store, _handle, pin):
        vector = pinned_vector(store, pin)
        if pin.gen_id != generation or vector is None:
            return {}
        profile = vector_profile(store, vector['profile_id'], session=True)
        if not approved_profile_matches(profile, current):
            return {}
        from memvane.kernel.errors import IndexContractError
        try:
            answer = query_provider(bound)(text, current['vectorProfile'])
        except (VectorUnavailable, IndexContractError):
            return {}  # no warm reviewed provider: lexical candidates only
        try:
            rows = store.search_exact(pin, answer['vector'], CANDIDATES, profile_id=vector['profile_id'],
                                      deadline_seconds=max(0.1, min(30, deadline - time.monotonic())))
        except BlobStoreError as exc:
            if exc.reason not in DEFERRED:
                raise
            return {}
    return {(row['path'], row['blob_sha']): row['score'] for row in rows}


@contextmanager
def selected_search(bound, text):
    """Search the selected view store."""
    with _schema3_search(bound, text) as found:
        yield found


def matches(root, wiki, text, top_k, cap_chars, bound):
    if not isinstance(text, str) or not text.strip() or len(text) > 100_000:
        return []
    query_terms = terms(text)
    if not query_terms:
        return []
    deadline = time.monotonic() + QUERY_SECONDS
    from memvane.recall.types import EN_STOPWORDS, KO_STOPWORDS
    with selected_search(bound, text) as (published, exclusions, name, mode), \
            opened_directory(wiki) as wiki_fd, lexical_probe(text, deadline) as supported:
        with overlay(root, bound) as db:
            # Leave time to serve known indexed/overlay candidates even when
            # a very large inventory or cold refresh has more work remaining.
            refresh_deadline = min(deadline - 1.0, time.monotonic() + 3.0)
            status = refresh(db, wiki_fd, bound, wiki, refresh_deadline)
            local = (overlay_paths(db, text, deadline, exclusions, name)
                     if time.monotonic() < deadline else None)
            if local is None:
                status['state'] = 'deferred'
                status['deadlineReached'] = True
            status['indexedCandidates'] = len(published or ())
            status['index'] = mode
        # RRF orders candidates. It is deliberately never returned as confidence:
        # the top hit's rank says nothing about whether two cards are duplicates.
        ranks = {}
        evidence = {}
        vector_evidence = {}
        for rows in (published, local or ()):
            for rank, candidate in enumerate(rows, 1):
                rel, sha, *cosine = candidate
                ranks[rel] = ranks.get(rel, 0) + 1 / (60 + rank)
                evidence.setdefault(rel, set()).add(sha)
                if cosine and cosine[0] is not None:
                    vector_evidence[(rel, sha)] = cosine[0]
        from memvane.settings.api import SkipPaths
        skips = SkipPaths.policy(root, bound[0]['recallSettings']['skipPaths'], physical=True, deadline=deadline)
        result = []
        for rel in sorted(ranks, key=lambda rel: (-ranks[rel], rel))[:2 * CANDIDATES]:
            if time.monotonic() >= deadline:
                status['state'] = 'deferred'
                status['deadlineReached'] = True
                break
            if name + '/' + rel in exclusions[0]:
                continue
            live = read_live(wiki_fd, rel)
            if (live is None or live[1] in exclusions[1] or live[1] not in evidence[rel]
                    or not card_sources_allowed(live[0], skips, include_declared=True)):
                continue
            body = meaningful(live[0])
            shared = query_terms & terms(body)
            # A long source can legitimately overlap one small existing card:
            # word coverage is a score, not a requirement to fill a quota.
            lexical_support = any(len(term) >= 2 and term not in EN_STOPWORDS
                                  and term not in KO_STOPWORDS for term in shared)
            if not lexical_support:
                lexical_support = supported(body)
                if lexical_support is None:
                    status['state'] = 'deferred'
                    status['deadlineReached'] = True
                    break
            if (not lexical_support and vector_evidence.get((rel, live[1]), -1.0)
                    < VECTOR_RELEVANCE_MIN_COSINE):
                continue
            coverage = len(shared) / len(query_terms)
            result.append((wiki / rel, max(coverage, RETRIEVAL_FLOOR), live[0][:cap_chars]))
            if len(result) == top_k:
                break
        with overlay(root, bound) as db:
            db.execute("INSERT OR REPLACE INTO state VALUES ('status', ?)",
                       (json.dumps(status, sort_keys=True),))
        if status['state'] == 'deferred' or mode == 'overlay_only' or status['oversize']:
            print(json.dumps({'wikiCompileRetrieval': status}, sort_keys=True), file=sys.stderr)
        with opened_directory(wiki) as current:
            if ((os.fstat(wiki_fd).st_dev, os.fstat(wiki_fd).st_ino) !=
                    (os.fstat(current).st_dev, os.fstat(current).st_ino)):
                raise ValueError('selected_wiki_root_changed')
        return result


def revisit_missing_pair(root, bound, left, right):
    # Commit before closing the ledger pair. Keep all unrelated candidate edges.
    base = source_text.compile_dir(root, create=False)
    if base is None:
        raise ValueError('selected_wiki_overlay_unsafe')
    try:
        (base / 'wiki-retrieval' / 'cards.sqlite').lstat()
    except FileNotFoundError:
        return
    with overlay(root, bound) as db:
        db.executemany("DELETE FROM swept WHERE path=? AND other IN ('', ?)",
                       ((left, right), (right, left)))


def local_duplicate_pairs(root, wiki, bound, deadline, accept, enqueue):
    """Commit the start separately. A failed enqueue must leave this sweep resumable."""
    from memvane.settings.api import SkipPaths
    with opened_directory(wiki) as wiki_fd, overlay(root, bound) as db:
        db.execute("INSERT OR REPLACE INTO state VALUES ('dedup_cursor', 'pending')")
        db.commit()
        db.execute('BEGIN IMMEDIATE')
        skips = SkipPaths.policy(root, bound[0]['recallSettings']['skipPaths'], physical=True, deadline=deadline)
        status = refresh(db, wiki_fd, bound, wiki, min(deadline - 1, time.monotonic() + 3))
        if status['state'] != 'ready':
            return True
        if _sweep(db, wiki_fd, skips, deadline, accept, enqueue):
            return True
        db.execute("UPDATE state SET value='' WHERE key='dedup_cursor'")
        return False


def _sweep(db, wiki_fd, skips, deadline, accept, enqueue):
    paths = db.execute("SELECT path, sha FROM cards c WHERE sha!='' AND NOT EXISTS ("
                       "SELECT 1 FROM swept s WHERE s.path=c.path AND s.other='' AND s.sha=c.sha"
                       ") ORDER BY path LIMIT 51").fetchall()
    queued = 0
    for index, (rel, sha) in enumerate(paths[:50]):
        if index and (time.monotonic() >= deadline or queued >= 10):
            return True
        until = deadline if index else max(deadline, time.monotonic() + 1)
        found = _local_duplicate_for(db, wiki_fd, rel, sha, skips, until, accept)
        if found is False:  # Interrupted lookup: retry with a fresh budget unless already first.
            if index:
                return True
            print('SKIP: duplicate lookup timed out', file=sys.stderr)
        if found:
            enqueue(found)
            queued += 1
        db.execute('INSERT OR REPLACE INTO swept VALUES (?, ?, ?)',
                   (rel, found['pageB'] if found else '', sha))
        if found is False:
            return len(paths) > 1
    return bool(queued or len(paths) > 50)


def _local_duplicate_for(db, wiki_fd, rel, sha, skips, deadline, accept):
    live = read_live(wiki_fd, rel) if sha else None
    if live is None or live[1] != sha or not card_sources_allowed(live[0], skips, include_declared=True):
        return None
    body = meaningful(live[0])
    if not body:
        return None
    found = overlay_paths(db, body, deadline, (frozenset(), frozenset()), '')
    left = terms(body)
    if found is None:
        return False
    done = {row[0] for row in db.execute('SELECT other FROM swept WHERE path=? AND sha=?', (rel, sha))}
    for other, other_sha in found:
        if time.monotonic() >= deadline:
            return False
        if other == rel or other in done:
            continue
        current = read_live(wiki_fd, other)
        if current is None or current[1] != other_sha or not card_sources_allowed(current[0], skips, include_declared=True):
            continue
        right = terms(meaningful(current[0]))
        union = left | right
        score = len(left & right) / len(union) if union else 0
        if score >= 0.65 and accept(rel, live[0], other, current[0]):
            return {'pageA': rel, 'pageB': other, 'score': round(score, 6)}
    return None
