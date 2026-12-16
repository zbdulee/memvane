"""Bounded Git reachability checks for source extraction results."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import unicodedata

from memvane.kernel.paths import GitUnavailable, _env, find_dotgit

PAGE_SIZE = 64
MAX_GIT = 32
MAX_QUERIES = 512
# Converted-checkout reads: one Git answer, and one page, stay well under the 4 MiB output bound.
CONVERT_CHUNK_BYTES = 2 * 1024 * 1024
CONVERT_PAGE_BYTES = 8 * 1024 * 1024
# A pass starts at SECONDS. One page needs about a dozen Git processes that cannot be split, and on a
# loaded macOS host one process takes ~30 ms (median) to ~200 ms (max), so a pass that runs out of time
# doubles the next pass's budget up to MAX_SECONDS; a pass that used under half of it halves it again.
SECONDS = 0.250
MAX_SECONDS = 4.0
BUDGET = 'retention.sourceResultSeconds'
PROGRESS = 'retention.sourceResults'
CURSOR = 'retention.sourceResultCursor'
_OID = re.compile(rb'(?:[a-f0-9]{40}|[a-f0-9]{64})\Z')


class CallCap(TimeoutError):
    """The pass used its Git processes; the batch size was not the cause."""


class OutputLimit(GitUnavailable):
    """One Git answer exceeded the read bound; a smaller batch may fit."""


class Budget:
    def __init__(self, seconds=SECONDS):
        self.seconds = seconds
        self.start = time.monotonic()
        self.end = self.start + seconds
        self.calls = 0
        self.capped = False
        self.fold = False
        self.precompose = False

    def remaining(self):
        left = self.end - time.monotonic()
        if left <= 0:
            raise TimeoutError('source_retention_budget')
        return left

    def git(self, root, args, *, requests=None, allowed=(0,), icase_pathspec=False):
        if self.calls >= MAX_GIT:
            self.capped = True
            raise CallCap('source_retention_budget')
        timeout = self.remaining()
        self.calls += 1
        env = dict(_env(), GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1')
        if icase_pathspec:
            env['GIT_LITERAL_PATHSPECS'] = '0'
        try:
            result = subprocess.run(
                ['git', '-c', 'log.showSignature=false', *args], cwd=root,
                env=env,
                input=requests if requests is not None else b'', capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise TimeoutError('source_retention_budget') from None
        if result.returncode not in allowed or result.stderr:
            raise GitUnavailable('source_retention_git_unproved')
        if len(result.stdout) > 4 * 1024 * 1024:
            raise OutputLimit('source_retention_output_limit')
        return result.stdout


def _worktrees(raw):
    result = []
    for block in raw.rstrip(b'\0').split(b'\0\0'):
        entries = block.split(b'\0')
        if not entries[0].startswith(b'worktree '):
            raise GitUnavailable('source_retention_worktrees_invalid')
        if b'bare' in entries:
            continue
        head = next((item[5:] for item in entries if item.startswith(b'HEAD ')), None)
        if head is None or not _OID.fullmatch(head):
            raise GitUnavailable('source_retention_worktrees_invalid')
        result.append((Path(os.fsdecode(entries[0][9:])), head))
    return result


def _manifest(root, budget):
    top, common = [Path(os.fsdecode(line)) for line in budget.git(
        root, ['rev-parse', '--path-format=absolute', '--show-toplevel', '--git-common-dir']).splitlines()]
    prefix = root.relative_to(top)
    refs = budget.git(root, ['for-each-ref',
                             '--format=%(refname)%00%(objectname)%00%(*objectname)%00%(objecttype)%00%(*objecttype)',
                             'refs/heads', 'refs/remotes', 'refs/tags', 'refs/stash'])
    checkouts = budget.git(root, ['worktree', 'list', '--porcelain', '-z'])
    trees, direct, branches = set(), set(), set()
    for line in refs.splitlines():
        ref, oid, peeled, kind, peeled_kind = line.split(b'\0')
        if ref.startswith(b'refs/heads/'):
            branches.add(os.fsdecode(ref))
        direct.add(peeled or oid)
        if (peeled_kind or kind) != b'blob':
            trees.add(peeled or oid)
    stash = b''
    if any(line.startswith(b'refs/stash\0') for line in refs.splitlines()):
        stash = budget.git(root, ['reflog', 'show', '--format=%H %P', 'refs/stash'])
        trees.update(stash.split())
    worktrees = _worktrees(checkouts)
    branches.update(os.fsdecode(item[7:]) for item in checkouts.split(b'\0') if item.startswith(b'branch '))
    trees.update(head for _, head in worktrees if set(head) != {ord('0')})
    if not all(_OID.fullmatch(value) for value in trees | direct):
        raise GitUnavailable('source_retention_ref_invalid')
    config = budget.git(root, ['config', '--get-regexp', _CHECKOUT_TRANSFORMS], allowed=(0, 1))
    budget.fold, budget.precompose = _checkout_options(config)
    scope = hashlib.sha256(b'\0'.join((refs, checkouts, stash, config))).hexdigest()
    return prefix, common, sorted(trees), direct, worktrees, branches, scope


def _batch(root, budget, expressions):
    if not expressions or len(expressions) > MAX_QUERIES:
        raise GitUnavailable('source_retention_batch_invalid')
    raw = budget.git(root, ['cat-file', '-z', '--batch-check=%(objectname) %(objecttype)'],
                     requests=b'\0'.join(expressions) + b'\0')
    cursor = 0
    for expr in expressions:
        missing = expr + b' missing\n'
        if raw.startswith(missing, cursor):
            cursor += len(missing)
            yield None
            continue
        end = raw.find(b'\n', cursor)
        fields = raw[cursor:end].split()
        if end < 0 or len(fields) != 2 or not _OID.fullmatch(fields[0]):
            raise GitUnavailable('source_retention_object_unproved')
        cursor = end + 1
        yield tuple(fields)
    if cursor != len(raw):
        raise GitUnavailable('source_retention_object_unproved')


def _git_path(prefix, path):
    return os.fsencode((prefix / path).as_posix())


def _tree_entries(data, oid_len, budget):
    entries = {}
    offset = 0
    while offset < len(data):
        budget.remaining()
        space = data.index(b' ', offset)
        end = data.index(b'\0', space)
        name = _path_name(os.fsdecode(data[space + 1:end]), budget.fold, budget.precompose)
        oid = data[end + 1:end + 1 + oid_len]
        if len(oid) != oid_len:
            raise GitUnavailable('source_retention_tree_unproved')
        entries.setdefault(name, []).append((data[offset:space], oid.hex().encode()))
        offset = end + 1 + oid_len
    return entries


def _objects(root, budget, ids, kind, error):
    """Bodies of ``ids``, read in ``MAX_QUERIES`` objects per call; a missing object is unproved."""
    ids = sorted(ids)
    bodies = {}
    for start in range(0, len(ids), MAX_QUERIES):
        chunk = ids[start:start + MAX_QUERIES]
        data = budget.git(root, ['cat-file', '-z', '--batch'], requests=b'\0'.join(chunk) + b'\0')
        offset = 0
        for oid in chunk:
            end = data.index(b'\n', offset)
            header = data[offset:end].split()
            if header[:2] != [oid, kind] or len(header) != 3:
                raise GitUnavailable(error)
            size = int(header[2])
            offset = end + size + 2
            if size < 0 or data[offset - 1:offset] != b'\n':
                raise GitUnavailable(error)
            bodies[oid] = data[end + 1:offset - 1]
        if offset != len(data):
            raise GitUnavailable(error)
    return bodies


def _directories(root, budget, ids):
    # Read the directory objects themselves. A missing object is unknown,
    # while an intact tree without an entry proves that descendant absent.
    return {oid: _tree_entries(data, len(oid) // 2, budget)
            for oid, data in _objects(root, budget, ids, b'tree', 'source_retention_tree_unproved').items()}


def _descendants(entries, parts, items, uncertain, budget, protected, converted):
    matches = entries.get(_path_name(parts[0], budget.fold, budget.precompose), ())
    for mode, child in matches:
        if mode == b'40000' and len(parts) > 1:
            yield child, parts[1:], items, uncertain
        elif mode in (b'120000', b'160000'):
            protected.update(item['key'] for item in items)
        elif len(parts) == 1 and mode in (b'100644', b'100755'):
            protected.update(item['key'] for item in items if uncertain or child in _blob_oids(item))
            _converted_candidates(converted, child, items)


def _blob_oids(item):
    """Blobs whose checkout can recreate the observed bytes without a content filter."""
    blob = item['blobOid']
    return {blob[name].encode() for name in ('oid', 'lfOid') if isinstance(blob.get(name), str)}


def _converted_candidates(converted, blob, items):
    for item in items:
        if isinstance(item['blobOid'].get('lfOid'), str) and blob not in _blob_oids(item):
            converted.setdefault(blob, []).append(item)


def _crlf_checkouts(root, budget, converted, settled=frozenset()):
    """Receipts whose CRLF bytes are a blob after checkout wrote its lone LFs as CRLF.

    ``text eol=crlf``, ``core.eol=crlf`` and ``core.autocrlf=true`` convert a
    mixed-ending blob this way, so neither recorded OID names the blob. Only a
    blob of B bytes with B <= size <= 2B can convert to a receipt's size; such a
    blob that is missing or does not fit the read bounds keeps its receipt.
    """
    converted = {blob: kept for blob, items in converted.items()
                 if (kept := [item for item in items if item['key'] not in settled])}
    sizes = _object_sizes(root, budget, converted)
    protected, reads, total = set(), {}, 0
    for blob in sorted(converted):
        size = sizes.get(blob)
        items = [item for item in converted[blob] if size is None or size <= item['source']['size'] <= 2 * size]
        if items and (size is None or size > CONVERT_CHUNK_BYTES or total + size > CONVERT_PAGE_BYTES):
            protected.update(item['key'] for item in items)
        elif items:
            reads[blob], total = items, total + size
    for chunk in _byte_chunks(reads, sizes):
        bodies = _objects(root, budget, chunk, b'blob', 'source_retention_blob_unproved')
        for blob in chunk:
            protected.update(_converted_matches(bodies[blob], reads[blob]))
    return protected


def _converted_matches(body, items):
    data = body.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
    for item in items:
        oid = item['blobOid']['oid']
        digest = hashlib.new('sha1' if len(oid) == 40 else 'sha256', b'blob %d\0' % len(data))
        digest.update(data)
        if digest.hexdigest() == oid:
            yield item['key']


def _byte_chunks(reads, sizes):
    chunk, used = [], 0
    for blob in sorted(reads):
        if chunk and used + sizes[blob] > CONVERT_CHUNK_BYTES:
            yield chunk
            chunk, used = [], 0
        chunk.append(blob)
        used += sizes[blob]
    if chunk:
        yield chunk


def _object_sizes(root, budget, ids):
    """Sizes of the blobs among ``ids``; a missing object or one of another type has none."""
    ids, sizes = sorted(ids), {}
    for start in range(0, len(ids), MAX_QUERIES):
        chunk = ids[start:start + MAX_QUERIES]
        raw = budget.git(root, ['cat-file', '-z', '--batch-check'], requests=b'\0'.join(chunk) + b'\0')
        lines = raw.split(b'\n')
        if len(lines) != len(chunk) + 1 or lines[-1]:
            raise GitUnavailable('source_retention_blob_unproved')
        for oid, line in zip(chunk, lines):
            fields = line.split()
            if fields[:1] != [oid]:
                raise GitUnavailable('source_retention_blob_unproved')
            if fields[1:2] == [b'blob'] and len(fields) == 3:
                sizes[oid] = int(fields[2])
    return sizes


# Attributes that can make checkout bytes differ from a blob beyond line endings.
_CONTENT_ATTRIBUTES = re.compile(rb'filter|ident|working-tree-encoding')


def _attribute_risk(root, budget, directories):
    """Trees whose own .gitattributes may rewrite content: their subtree is unproved."""
    risky, blobs = set(), {}
    for tree, entries in directories.items():
        for mode, oid in entries.get('.gitattributes', ()):
            if mode in (b'100644', b'100755'):
                blobs.setdefault(oid, set()).add(tree)
            else:
                risky.add(tree)
    for oid, data in _objects(root, budget, blobs, b'blob', 'source_retention_attributes_unproved').items():
        if _CONTENT_ATTRIBUTES.search(data):
            risky.update(blobs[oid])
    return risky


def _live_attribute_risk(checkout, budget, paths):
    """Paths whose current attributes (worktree, info, global or system) may filter content."""
    if not paths:
        return set()
    names = sorted(paths)
    raw = budget.git(checkout, ['check-attr', '-z', '--stdin', 'filter', 'ident', 'working-tree-encoding'],
                     requests=b'\0'.join(os.fsencode(name) for name in names) + b'\0')
    fields = raw.split(b'\0')
    if fields[-1] != b'' or (len(fields) - 1) % 3:
        raise GitUnavailable('source_retention_attributes_unproved')
    risky = set()
    for index in range(0, len(fields) - 1, 3):
        path, _attribute, value = fields[index:index + 3]
        if value not in (b'unspecified', b'unset'):
            risky.add(os.fsdecode(path))
    return risky


def _tree_decisions(root, budget, pending):
    protected, converted = set(), {}
    while pending:
        budget.remaining()
        directories = _directories(root, budget, {tree for tree, *_ in pending})
        risky = _attribute_risk(root, budget, directories)
        following = []
        for tree, parts, items, uncertain in pending:
            following.extend(_descendants(directories[tree], parts, items, uncertain or tree in risky,
                                          budget, protected, converted))
        pending = following
    return protected | _crlf_checkouts(root, budget, converted, protected)


def _checked_file(root, relative, source, budget):
    """True if the revision exists, or the mutable path cannot be proved different."""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        directory = os.open(root, flags | os.O_DIRECTORY)
    except OSError:
        return True
    try:
        path = Path(relative)
        for part in path.parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
        return _same_file(fd, directory, path.name, source, budget)
    except FileNotFoundError:
        return False
    except PermissionError:
        return True
    except TimeoutError:
        raise
    except OSError:
        return True
    finally:
        os.close(directory)


def _same_file(fd, directory, name, source, budget):
    with os.fdopen(fd, 'rb') as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            return True
        digest = hashlib.sha256()
        if before.st_size == source['size']:
            while True:
                budget.remaining()
                chunk = handle.read(64 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        after = os.fstat(handle.fileno())
        stamp = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)
        return stamp(named) != stamp(before) or stamp(after) != stamp(before) or (before.st_size == source['size']
                and digest.hexdigest() == source['sha256'])


# Line-ending settings are covered by lfOid and attribute files by check-attr. They stay in
# the scope digest so a change restarts the page observation.
_CHECKOUT_TRANSFORMS = r'^core\.(autocrlf|attributesfile|eol|ignorecase|precomposeunicode)$'


def _checkout_options(config):
    options = dict(line.split(b' ', 1) for line in config.lower().splitlines() if b' ' in line)
    off = (b'false', b'no', b'off', b'0')
    return (options.get(b'core.ignorecase', b'false') not in off,
            options.get(b'core.precomposeunicode', b'false') not in off)


def _stat_token(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return []
    return [info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _checkout_stamp(checkout, common, indexes, paths, budget):
    """Cheap identity recheck for an index and the paths read against it."""
    names = {checkout / '.git', common / 'config', common / 'info/attributes'}
    for index in indexes:
        names.update((Path(index), Path(index).parent / 'config.worktree'))
    for path in paths:
        relative = Path(path)
        names.add(checkout / relative)
        for parent in relative.parents:
            names.update((checkout / parent, checkout / parent / '.gitattributes'))
    stamps = []
    for name in sorted(names):
        budget.remaining()
        stamps.append((str(name), _stat_token(name)))
    return hashlib.sha256(json.dumps(stamps).encode()).hexdigest()


def _index_paths(checkout, budget):
    names = budget.git(checkout, ['rev-parse', '--path-format=absolute', '--git-path', 'index',
                                  '--shared-index-path']).splitlines()
    if not 1 <= len(names) <= 2:
        raise GitUnavailable('source_retention_index_unproved')
    return [str(checkout / Path(os.fsdecode(name))) for name in names]


def _observed_worktree(checkout, common, by_path, budget):
    marker = _stat_token(checkout / '.git')
    indexes = _index_paths(checkout, budget)
    stamp = _checkout_stamp(checkout, common, indexes, by_path, budget)
    config = budget.git(checkout, ['config', '--get-regexp', _CHECKOUT_TRANSFORMS], allowed=(0, 1))
    fold, precompose = _checkout_options(config)
    protected = _indexed_and_live(checkout, by_path, fold, precompose, budget)
    if stamp != _checkout_stamp(checkout, common, indexes, by_path, budget) or marker != _stat_token(checkout / '.git'):
        return None
    return dict(indexes=indexes, stamp=stamp, protected=sorted(protected))


def _indexed_and_live(checkout, by_path, fold, precompose, budget):
    pathspecs = sorted({':(icase,literal)' + unicodedata.normalize(form, path)
                        for path in by_path for form in ('NFC', 'NFD')}) if fold or precompose else list(by_path)
    indexed = budget.git(checkout, ['ls-files', '-z', '-s', '--', *pathspecs], icase_pathspec=fold or precompose)
    index, files = {}, set()
    for record in indexed.rstrip(b'\0').split(b'\0') if indexed else ():
        metadata, full = record.split(b'\t', 1)
        key = _path_name(os.fsdecode(full), fold, precompose)
        mode, oid = metadata.split()[:2]
        index.setdefault(key, set()).add(oid)
        if mode in (b'100644', b'100755'):
            files.add(oid)
    protected, unproved, converted = set(), {}, {}
    for path, items in by_path.items():
        indexed_oids = set(index.get(_path_name(path, fold, precompose), ()))
        for item in items:
            if _blob_oids(item) & indexed_oids or _checked_file(checkout, path, item['source'], budget):
                protected.add(item['key'])
            elif indexed_oids:
                unproved.setdefault(path, []).append(item)
                for blob in indexed_oids & files:
                    _converted_candidates(converted, blob, [item])
    protected |= _crlf_checkouts(checkout, budget, converted)
    # Only an indexed blob that matches no recorded OID needs the attribute check.
    for path in _live_attribute_risk(checkout, budget, unproved):
        protected.update(item['key'] for item in unproved[path])
    return protected


def _path_name(path, fold, precompose):
    if precompose:
        path = unicodedata.normalize('NFC', path)
    return path.casefold() if fold else path


def _resume_worktrees(store, by_path, worktrees, common, budget):
    progress = json.loads(store.meta_get(PROGRESS) or '{}')
    key = hashlib.sha256(json.dumps(sorted(item['key'] for rows in by_path.values() for item in rows)).encode()).hexdigest()
    saved = progress.get('mutable', {})
    checked = saved.get('checked', {}) if isinstance(saved, dict) and saved.get('key') == key else {}
    if not isinstance(checked, dict):
        raise ValueError('source_retention_checkpoint_invalid')
    mutable = dict(key=key, checked=checked)
    for checkout, _head in worktrees:
        name = str(checkout)
        if name not in checked:
            observed = _observed_worktree(checkout, common, by_path, budget)
            if observed is None:
                return None
            checked[name] = observed
            # 3: a lost checkpoint repeats this checkout's observation.
            store.meta_set(PROGRESS, json.dumps(dict(progress, mutable=mutable)))
    return dict(progress, mutable=mutable)


def _recheck_worktrees(store, by_path, worktrees, common, progress, budget):
    checked = progress['mutable']['checked']
    protected = set()
    for checkout, _head in worktrees:
        name = str(checkout)
        observed = checked[name]
        if observed['stamp'] != _checkout_stamp(checkout, common, observed['indexes'], by_path, budget):
            del checked[name]
            # 3: a lost write leaves a stale stamp that fails the same recheck next time.
            store.meta_set(PROGRESS, json.dumps(progress))
            return None
        protected.update(observed['protected'])
    return protected


def _entry(row, *, git=True):
    payload = json.loads(row['payloadJson'])
    source, blob = payload.get('source'), payload.get('blobOid')
    if not isinstance(source, dict):
        return None
    rel = source.get('path')
    oid = blob.get('oid') if isinstance(blob, dict) else None
    if (not isinstance(rel, str) or any(part in ('', '.', '..') for part in rel.split('/'))
            or (git and (not isinstance(oid, str) or not _OID.fullmatch(oid.encode())))
            or row['bodyHash'] != source.get('sha256') or type(source.get('size')) is not int):
        return None
    return {**row, 'source': source, 'blobOid': blob}


def collect(store, root, *, source_roots=()):
    """Continue an immutable tree scan and CAS only fully accounted-for results."""
    budget = Budget(_pass_seconds(store))
    after = store.meta_get(CURSOR) or ''
    rows = store.source_result_page(after, PAGE_SIZE)
    if not rows:
        result = _finish_sweep(store, root, budget)
    elif find_dotgit(root) is None:
        result = _nongit_page(store, root, source_roots, rows, budget)
    else:
        result = _observe_page(store, root, budget, rows)
    _adapt_budget(store, budget, result['reason'])
    return result


def _pass_seconds(store):
    try:
        seconds = float(store.meta_get(BUDGET) or SECONDS)
    except ValueError:
        return SECONDS
    return min(max(seconds, SECONDS), MAX_SECONDS) if seconds == seconds else SECONDS


def _adapt_budget(store, budget, reason):
    seconds = budget.seconds
    if reason == 'observation_over_budget' and not budget.capped:
        # A pass stopped by its Git process count would not finish with more time.
        seconds = min(seconds * 2, MAX_SECONDS)
    elif reason in ('complete', 'empty') and time.monotonic() - budget.start < seconds / 2:
        seconds = max(seconds / 2, SECONDS)
    if seconds != budget.seconds:
        # 3: retention pacing only; a lost write keeps the previous budget and the next pass adapts again.
        store.meta_set(BUDGET, str(seconds))


def _nongit_stamp(roots, entries, budget):
    names = set()
    for root in roots:
        names.update((root, root / '.git'))
        for entry in entries:
            path = Path(entry['source']['path'])
            names.add(root / path)
            names.update(root / parent for parent in path.parents)
    stamp = []
    for name in sorted(names):
        budget.remaining()
        stamp.append(_stat_token(name))
    return stamp


def _nongit_page(store, root, source_roots, rows, budget):
    if not source_roots:
        return dict(removed=0, reason='nongit_roots_unknown', gitCalls=0)
    roots = set(source_roots) | {root}
    entries = [entry for row in rows if (entry := _entry(row, git=False)) is not None]
    try:
        before = _nongit_stamp(roots, entries, budget)
        if any(find_dotgit(base) is not None or base.resolve(strict=True) != base for base in roots):
            return _skip_page(store, rows, 0)
        gone = [entry for entry in entries if not any(
            _checked_file(base, entry['source']['path'], entry['source'], budget) for base in roots)]
        if before != _nongit_stamp(roots, entries, budget):
            return dict(removed=0, reason='observation_changed', gitCalls=0)
        budget.remaining()
        removed = _prune_page(store, rows, gone)
        return dict(removed=removed, reason='complete', gitCalls=0)
    except TimeoutError:
        return dict(removed=0, reason='observation_over_budget', gitCalls=0)
    except (ValueError, OSError):
        return _skip_page(store, rows, 0)


def _finish_sweep(store, root, budget):
    # 3: retention progress only; a lost write repeats the sweep without deleting anything.
    store.meta_set(CURSOR, '')
    store.meta_set(PROGRESS, '{}')
    if find_dotgit(root) is not None and store.has_discovery_scopes():
        try:
            # 3: a wrongly pruned scope only restarts its discovery sweep; an active queue defers the prune.
            store.prune_discovery_scopes(_manifest(root, budget)[-2])
        except TimeoutError:
            return dict(removed=0, reason='observation_over_budget', gitCalls=budget.calls)
        except (GitUnavailable, OSError, ValueError):
            pass
    return dict(removed=0, reason='empty', gitCalls=budget.calls)


def _tree_batch(prefix, trees, groups, cursor, total, tree_limit, risky):
    """Every receipt path of up to ``tree_limit`` root trees: Git reads each directory once."""
    batch = []
    for pos in range(cursor, min(cursor + tree_limit * len(groups), total)):
        tree, index = divmod(pos, len(groups))
        path, items = groups[index]
        batch.append((trees[tree], (prefix / path).parts, items, path in risky))
    return batch


def _observe_page(store, root, budget, rows):
    cursor = 0
    query_limit = MAX_QUERIES
    try:
        prefix, common, tips, direct, worktrees, branches, scope = _manifest(root, budget)
        entries = [entry for row in rows if (entry := _entry(row)) is not None]
        by_path = {}
        for entry in entries:
            by_path.setdefault(entry['source']['path'], []).append(entry)
        groups = list(by_path.items())
        risky = _live_attribute_risk(root, budget, by_path)
        digest = hashlib.sha256(json.dumps(['directory-entries-v2', scope, rows, sorted(risky)],
                                           sort_keys=True).encode()).hexdigest()
        saved = json.loads(store.meta_get(PROGRESS) or '{}')
        before_tips = budget.calls
        tip_position, trees = _tip_trees(store, root, budget, tips, digest, saved)
        advanced = budget.calls > before_tips
        protected = {entry['key'] for entry in entries if _blob_oids(entry) & direct}
        total = len(groups) * len(trees)
        if _valid_progress(saved, digest, total, entries):
            cursor = saved['cursor']
            protected.update(saved['protected'])
            query_limit = max(1, min(saved.get('queryLimit', MAX_QUERIES), MAX_QUERIES))
        elif total == 0:
            _write_progress(store, digest, tip_position, trees, 0, protected, query_limit)
        while cursor < total:
            batch = _tree_batch(prefix, trees, groups, cursor, total, query_limit, risky)
            try:
                protected.update(_tree_decisions(root, budget, batch))
            except CallCap:
                query_limit = _call_cap_limit(advanced, query_limit, len(batch), len(groups))
                _write_progress(store, digest, tip_position, trees, cursor, protected, query_limit)
                raise
            except (TimeoutError, OutputLimit) as exc:
                trees_read = -(-len(batch) // len(groups))
                if isinstance(exc, OutputLimit) and trees_read == 1:
                    raise
                # A smaller batch of root trees resumes here on the next pass.
                _write_progress(store, digest, tip_position, trees, cursor, protected, max(1, trees_read // 2))
                return dict(removed=0, reason='observation_over_budget', position=cursor, gitCalls=budget.calls)
            cursor += len(batch)
            advanced = True
            _write_progress(store, digest, tip_position, trees, cursor, protected, query_limit)
        return _collect_page(store, root, budget, rows, entries, prefix, common, worktrees, branches,
                             scope, protected, cursor)
    except TimeoutError:
        return dict(removed=0, reason='observation_over_budget', position=cursor, gitCalls=budget.calls)
    except (GitUnavailable, OSError, ValueError, KeyError, TypeError):
        return dict(_skip_page(store, rows, budget.calls), position=cursor)


def _skip_page(store, rows, calls):
    # 3: an unproved page is kept and skipped; a lost write retries the same page.
    store.meta_set(CURSOR, rows[-1]['key'])
    store.meta_set(PROGRESS, '{}')
    return dict(removed=0, reason='observation_unproved', gitCalls=calls)


def _call_cap_limit(advanced, query_limit, pairs, groups):
    """The next batch size after the Git process cap.

    Earlier work of the pass used the processes, so the same batch resumes. A
    first batch that used them all is halved; a single root tree unproves the page.
    """
    if advanced:
        return query_limit
    trees = -(-pairs // groups)
    if trees == 1:
        raise GitUnavailable('source_retention_tree_unproved')
    return trees // 2


def _write_progress(store, digest, tip_position, trees, cursor, protected, query_limit):
    # 3: a lost checkpoint repeats Git observation; deletion still needs the final CAS.
    store.meta_set(PROGRESS, json.dumps(dict(digest=digest, cursor=cursor, protected=sorted(protected),
                                            queryLimit=query_limit, tipPosition=tip_position,
                                            trees=sorted(tree.decode() for tree in trees))))


def _tip_trees(store, root, budget, tips, digest, saved):
    tree_ids, start = set(), 0
    if isinstance(saved, dict) and saved.get('digest') == digest:
        position, names = saved.get('tipPosition'), saved.get('trees')
        if (type(position) is int and 0 <= position <= len(tips) and isinstance(names, list)
                and len(names) <= position
                and all(isinstance(name, str) and _OID.fullmatch(name.encode()) for name in names)):
            start, tree_ids = position, set(name.encode() for name in names)
    if start == len(tips):
        return start, sorted(tree_ids)
    while start < len(tips):
        upto = min(start + MAX_QUERIES, len(tips))
        queries = [tip + b'^{tree}' for tip in tips[start:upto]]
        for result in _batch(root, budget, queries):
            if result is None or result[1] != b'tree':
                raise GitUnavailable('source_retention_tree_unproved')
            tree_ids.add(result[0])
        start = upto
        _write_progress(store, digest, start, tree_ids, 0, (), MAX_QUERIES)
    return start, sorted(tree_ids)


def _valid_progress(saved, digest, total, entries):
    if not isinstance(saved, dict) or saved.get('digest') != digest:
        return False
    cursor, protected, limit = saved.get('cursor'), saved.get('protected'), saved.get('queryLimit')
    return (type(cursor) is int and 0 <= cursor <= total and type(limit) is int and 0 < limit <= MAX_QUERIES
            and isinstance(protected, list) and all(isinstance(key, str) for key in protected)
            and set(protected).issubset(item['key'] for item in entries))


def _collect_page(store, root, budget, rows, entries, prefix, common, worktrees, branches, scope, protected, cursor):
    active = {item['payload'].get('source', {}).get('path')
              for item in store.queued_jobs('source', states=('queued', 'claimed'))}
    remaining = {}
    for item in entries:
        path = item['source']['path']
        if path not in active and item['key'] not in protected:
            remaining.setdefault(path, []).append(item)
    progress = None
    by_path = {os.fsdecode(_git_path(prefix, path)): group for path, group in remaining.items()}
    if remaining:
        progress = _resume_worktrees(store, by_path, worktrees, common, budget)
        if progress is None:
            return dict(removed=0, reason='observation_changed', position=cursor, gitCalls=budget.calls)
    if remaining or store.has_discovery_scopes():
        if _manifest(root, budget)[-1] != scope:
            return dict(removed=0, reason='observation_changed', position=cursor, gitCalls=budget.calls)
        # 3: a kept scope only resumes an old sweep; an active queue defers the prune.
        store.prune_discovery_scopes(branches)
    gone = []
    if progress is not None:
        retained = _recheck_worktrees(store, by_path, worktrees, common, progress, budget)
        if retained is None:
            return dict(removed=0, reason='observation_changed', position=cursor, gitCalls=budget.calls)
        gone = [item for group in remaining.values() for item in group if item['key'] not in retained]
    budget.remaining()
    return dict(removed=_prune_page(store, rows, gone), reason='complete', position=cursor, gitCalls=budget.calls)


def _prune_page(store, rows, gone):
    page_limit = len(rows) if rows[-1].get('byteLimited') else PAGE_SIZE
    # 3: a rewritten receipt or a new live claim wins the delete CAS and is examined on a later sweep.
    return store.prune_suppressions(rows, gone, page_limit, cursor_key=CURSOR,
                                    scope_path=True, progress_key=PROGRESS)
