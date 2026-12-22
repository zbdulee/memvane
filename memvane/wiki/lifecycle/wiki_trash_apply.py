"""Apply one approved wiki trash plan in bounded, locked batches.

Each project is entered only after ``card_write_lock`` then ``mutation_lock``
are taken without blocking within ``min(2 s, remaining work budget)``; every
card writer, the v1 retirement (``archive_card`` -> intent -> receipt in both
released tags) and Stage C discard recovery hold the same two locks, so no
retirement or revival interleaves with a removal. Under the locks the selected
route (same install, not legacy), the ``wikiPath`` root, the host fingerprint
and the strict retirement ledger are checked again, then each sealed file is
reopened through directories opened no-follow from the project root and removed
only when ``(ino, size, mtimeNs, sha256)``, the discarded status, ownership and
the directory entry still match. A busy selected sync owner defers the project
(``owner_busy``); removals already made are woken after the locks even when a
batch raises. A batch of at most ``BATCH_FILES`` files ends with its directory
``fsync`` under the locks and the ``laya-sync`` wake after them, so a stop
between batches leaves every finished batch durable and handed off.

Before every file the remaining byte budget must hold its sealed size and the
work budget must still have ``FILE_RESERVE_SECONDS`` (R15-T3); the rest is
reported as ``remainingFiles`` with ``partial: true``. A native I/O stall
inside one read, unlink or ``fsync`` is the existing crash boundary: finished
batches stay removed, the rest is sealed again by the next preview.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import os
from pathlib import Path, PurePosixPath
import sqlite3
import stat
import time

from memvane.wiki.lifecycle import wiki_trash as trash
from memvane.wiki.lifecycle.prune_unlink import _load_retirement_ledger, _open_dir_nofollow

BATCH_FILES = 32
LOCK_SECONDS = 2.0
_LOCK_POLL_SECONDS = 0.05


def _try_locks(root: Path, seconds: float) -> ExitStack | None:
    """Both card locks taken without blocking within ``seconds``, or None when busy."""
    from memvane.wiki.workspace import api as workspace
    end = time.monotonic() + max(0.0, seconds)
    while True:
        stack = ExitStack()
        try:
            stack.enter_context(workspace.card_write_lock(root, blocking=False))
            stack.enter_context(workspace.mutation_lock(root, blocking=False))
            return stack
        except BlockingIOError:
            stack.close()
        except BaseException:
            stack.close()
            raise
        if time.monotonic() + _LOCK_POLL_SECONDS > end:
            return None
        time.sleep(_LOCK_POLL_SECONDS)


def _project_refusal(project: dict, target: dict, root: Path, selected) -> str | None:
    """Why the held locks still forbid this project, or None; ``owner_busy`` propagates (deferred)."""
    from memvane.kernel.resource_deferred import ResourceDeferred
    from memvane.route import api as route
    from memvane.wiki.workspace import api as workspace
    decision = selected[0] if isinstance(selected, tuple) and selected and isinstance(selected[0], dict) else None
    if decision is None or decision.get('installId') != target.get('installId'):
        # Off its selected route (legacy) or bound to another install since the target was proved.
        return 'route_changed'
    try:
        workspace.recheck(selected)
    except ResourceDeferred:
        raise
    except (OSError, ValueError):
        return 'route_changed'
    if trash.project_wiki_root(root) != Path(project['wikiRoot']):
        return 'wiki_root_changed'
    try:
        if route.bundle_fingerprint(root, project['hostRoots']) != project['hostFingerprint']:
            return 'wiki_hosts_changed'
    except (OSError, ValueError):
        return 'wiki_host_inventory_unavailable'
    return trash.ledger_refusal(root)


class _Batch:
    """Directory FDs touched by one batch; ``close`` fsyncs each once."""

    def __init__(self):
        self.dirs: dict[str, int] = {}
        self.errors = 0

    def directory(self, root: Path, parts: tuple[str, ...]) -> int | None:
        """``parts`` opened no-follow from ``root`` once per batch."""
        key = '/'.join(parts)
        if key not in self.dirs:
            fd, _ = _open_dir_nofollow(root, parts)
            if fd is None:
                return None
            self.dirs[key] = fd
        return self.dirs[key]

    def close(self, removed: bool) -> None:
        for fd in self.dirs.values():
            try:
                if removed:
                    os.fsync(fd)
            except OSError:
                # 1번 기준(유실 방지)은 아니지만 결과에 남긴다: unlink는 끝났고 정전 시 같은 바이트가 돌아오면 다음 미리보기가 다시 봉인한다.
                self.errors += 1
            finally:
                os.close(fd)
        self.dirs.clear()


def _remove(fd: int, name: str, item: dict, budget, check, *, deleted=None) -> str:
    """``deleted``, ``changed`` or ``budget`` for one sealed file in ``fd``."""
    info, data = trash.read_sealed(fd, name, budget, expect=item)
    if info == 'budget':
        return 'budget'
    if data is None or hashlib.sha256(data).hexdigest() != item['sha256'] or not check(data):
        return 'changed'
    try:
        if os.lstat(name, dir_fd=fd).st_ino != item['ino']:
            return 'changed'
        os.unlink(name, dir_fd=fd)
    except OSError:
        return 'changed'
    if deleted is not None:
        deleted(data)
    return 'deleted'


def _archive_deletion(store, root, wiki_root, name, sealed, receipts, data):
    from memvane.wiki.card import api as card
    from memvane.wiki.card.types import FRONTMATTER_RE
    from memvane.wiki.lifecycle.prune_unlink import archive_digest

    key = name[:-3]
    retirement = receipts.get(key)
    if (not isinstance(retirement, dict) or retirement.get('state') != 'confirmed'
            or retirement.get('reason') not in ('source_deleted', 'superseded_by_revision')
            or retirement.get('cardSha') != sealed['sha256']):
        return None
    text = data.decode('utf-8')
    target = root / retirement['path']
    match = FRONTMATTER_RE.match(text)
    if match is None or archive_digest(root, target, text, retirement['proofHash']) != key:
        return None
    revisions = [card.normalize_source_revision(item) for item in card.frontmatter_source_revisions(match[1])]
    if not revisions or None in revisions:
        return None
    candidate = store.permanent_deletion_candidate(root, wiki_root, retirement, revisions)
    if candidate is None:
        return None
    _, git_identity = _git_checkout(root, time.monotonic() + 1)
    return {**candidate, 'gitIdentity': git_identity}


def _locate(root: Path, wiki_root: Path, kind: str, item: dict, batch: _Batch) -> tuple[int | None, str]:
    """Directory FD (no-follow from ``root``) and file name of one sealed item; FD None when unsafe."""
    if kind == 'card':
        location = trash.card_location(root, wiki_root, item.get('rel'))
        return (None, '') if location is None else (batch.directory(root, location[0]), location[1])
    name = item.get('name')
    return (batch.directory(root, trash.ARCHIVE_PARTS), name) if trash.archive_name_ok(name) else (None, '')


def _record_archive_removal(store, root, wiki_root, name, item, receipts, aborted, data, receipts_to_write):
    from memvane.kernel.paths import GitUnavailable

    if store is None or not name.endswith('.md') or name[:-3] in aborted:
        return
    try:
        receipt = _archive_deletion(store, root, wiki_root, name, item, receipts, data)
    except (GitUnavailable, KeyError, OSError, ValueError, sqlite3.Error):
        return
    if receipt is not None:
        receipts_to_write[name[:-3]] = receipt



def _run_batch(project: dict, root: Path, items: list, budget, counts: dict) -> None:
    """Remove up to ``BATCH_FILES`` items under the held locks; progress is kept in ``counts``."""
    from memvane.wiki.pipeline import api as pipeline
    wiki_root = Path(project['wikiRoot'])
    batch, removed = _Batch(), False
    chunk = items[:BATCH_FILES]
    receipts_to_write = {}
    trusted, receipts, aborted, intents = _load_retirement_ledger(root)
    if not trusted or intents:
        receipts = {}
    try:
        with ExitStack() as stack:
            needs_ledger = any(kind == 'card' or item.get('name', '')[:-3] in receipts for kind, item in chunk)
            store = stack.enter_context(pipeline.open_pipeline(root, readonly=True)) if needs_ledger else None

            def record(name, item, data):
                _record_archive_removal(store, root, wiki_root, name, item, receipts, aborted, data,
                                        receipts_to_write)

            for kind, item in chunk:
                fd, name = _locate(root, wiki_root, kind, item, batch)
                if kind == 'card':
                    check = lambda data, rel=item['rel']: trash.card_owned(root, wiki_root, rel, data, store)  # noqa: E731
                else:
                    check = lambda data: True  # noqa: E731
                deleted = (lambda data, n=name, i=item: record(n, i, data)) if kind == 'archive' else None
                outcome = 'changed' if fd is None else _remove(fd, name, item, budget, check, deleted=deleted)
                if outcome == 'budget':
                    break
                if outcome == 'deleted':
                    removed = True
                    counts['deletedCards' if kind == 'card' else 'deletedArchives'] += 1
                else:
                    counts['skippedChanged'] += 1
    finally:
        batch.close(removed)
        counts['durabilityErrors'] += batch.errors
        if receipts_to_write and not batch.errors:
            try:
                with pipeline.open_pipeline(root) as receipt_store:
                    # Rule 3: deletion is committed and a missing receipt keeps proofs protected.
                    receipt_store.record_permanent_deletions(receipts_to_write)
            except (OSError, ValueError, sqlite3.Error):
                counts['durabilityErrors'] += 1


def _wake(root: Path, selected) -> str:
    from memvane.wiki.workspace import api as workspace
    try:
        return 'queued' if workspace.request_sync(root, selected) else 'skipped'
    except (OSError, ValueError, sqlite3.Error):
        # 3번 기준: 지운 카드는 discarded라 recall에 원래 나오지 않고, 다음 full-scan이 색인을 맞춘다.
        return 'failed'


_CONSUMED = ('deletedCards', 'deletedArchives', 'skippedChanged')


def _locked_batch(project: dict, target: dict, root: Path, items: list, budget, counts: dict, held: dict):
    """One batch under the held locks; returns the refusal that stops the project, or None."""
    from memvane.wiki.workspace import api as workspace
    held['selected'] = workspace.selected(root)
    refusal = _project_refusal(project, target, root, held['selected'])
    if refusal is None:
        _run_batch(project, root, items, budget, counts)
    return refusal


def _apply_batches(project: dict, target: dict, items: list, budget, counts: dict, result: dict,
                   state: dict) -> None:
    from memvane.kernel.resource_deferred import ResourceDeferred
    root = Path(project['root'])
    while state['done'] < len(items):
        left = budget.time_left() - trash.FILE_RESERVE_SECONDS
        if left <= 0 or budget.files_left < 1:
            state['deferred'] = 'budget'
            return
        locks = _try_locks(root, min(LOCK_SECONDS, left))
        if locks is None:
            state['deferred'] = 'lock_busy'
            return
        before, pending, held = dict(counts), len(items) - state['done'], {'selected': None}
        try:
            with locks:
                refusal = _locked_batch(project, target, root, items[state['done']:], budget, counts, held)
        except ResourceDeferred:
            # The selected sync owner is busy (often the wake of the previous batch): resume next call.
            state['deferred'] = 'owner_busy'
            return
        finally:
            consumed = sum(counts[key] - before[key] for key in _CONSUMED)
            state['done'] += consumed
            if counts['deletedCards'] > before['deletedCards']:
                state['wake'] = _wake(root, held['selected'])  # After the locks, whatever ended the batch.
        if refusal is not None:
            result['skippedProjects'].append({'targetId': project['targetId'], 'reason': refusal})
            counts['skippedFiles'] += pending
            state['done'] = len(items)
            return
        if consumed < min(BATCH_FILES, pending):
            state['deferred'] = 'budget'
            return


def _apply_project(project: dict, target: dict, budget, counts: dict, result: dict) -> None:
    items = [('card', item) for item in project['cards']] + [('archive', item) for item in project['archives']]
    state = {'done': 0, 'wake': None, 'deferred': None}
    try:
        _apply_batches(project, target, items, budget, counts, result, state)
    finally:
        # Also when a batch raised: the files left stay counted and the removals already made are woken.
        counts['remainingFiles'] += len(items) - state['done']
        if state['deferred'] is not None:
            result['deferredProjects'].append({'targetId': project['targetId'], 'reason': state['deferred']})
        if state['wake'] is not None:
            result['wake'].append({'targetId': project['targetId'], 'status': state['wake']})


def empty_wiki_trash(targets, preview_sha256: str, plan) -> dict:
    """Remove the approved files of ``plan`` (approved as ``preview_sha256``) within one call's bounds."""
    from memvane.diagnostics import api as diagnostics
    from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
    require_cached_plugin_for_live_write()
    if (not isinstance(plan, dict) or trash.digest(plan) != preview_sha256
            or plan.get('action') != 'wiki_trash_empty' or plan.get('hostEnv') != trash.host_env()):
        return {'status': 'rejected', 'reason': 'wiki_trash_preview_changed'}
    proved = {target['targetId']: target for target in targets}
    budget = trash.Budget(trash.APPLY_WORK_BUDGET_SECONDS)
    counts = {key: 0 for key in ('deletedCards', 'deletedArchives', 'skippedChanged', 'skippedFiles',
                                 'remainingFiles', 'durabilityErrors')}
    result = {'skippedProjects': [], 'deferredProjects': [], 'wake': []}
    for project in plan.get('projects', ()):
        target = proved.get(project['targetId'])
        if target is None or str(Path(target['targetRoot']).resolve()) != project['root']:
            result['skippedProjects'].append({'targetId': project['targetId'], 'reason': 'target_unproved'})
            counts['skippedFiles'] += len(project.get('cards', ())) + len(project.get('archives', ()))
            continue
        before = dict(counts)
        try:
            _apply_project(project, target, budget, counts, result)
        except (OSError, ValueError, sqlite3.Error) as exc:
            result['skippedProjects'].append({'targetId': project['targetId'], 'reason': type(exc).__name__})
        changed = {key: counts[key] - before[key] for key in counts}
        # 3번 기준: 진단 줄은 판정이 읽지 않는다. 실패하면 False만 돌려준다.
        diagnostics.emit('ui.wiki_trash_empty', outcome='done', state_root=target.get('stateRoot'),
                         install=target.get('installId'), host='ui', **changed)
    partial = bool(counts['remainingFiles'] or result['deferredProjects'])
    return {'status': 'partial' if partial else 'done', 'partial': partial, **counts, **result,
            'filesAttempted': budget.files_attempted, 'bytesRead': budget.bytes_read}


def _missing_at(root, raw_path):
    rel = PurePosixPath(raw_path)
    if not rel.parts or rel.is_absolute() or '..' in rel.parts or rel.as_posix() != raw_path:
        return False
    if root.is_symlink() or not root.is_dir():
        return False
    fd, state = _open_dir_nofollow(root, rel.parts[:-1])
    if fd is None:
        return state == 'absent'
    try:
        os.lstat(rel.name, dir_fd=fd)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def _git_checkout(root, deadline):
    from memvane.kernel.paths import GitUnavailable, repo_facts
    from memvane.wiki.lifecycle.git_branch_safety import _PROOF_ARGS, _proof_env

    facts = repo_facts(root, deadline=deadline, env=_proof_env(), global_args=_PROOF_ARGS)
    if facts is None:
        if not _missing_at(root, '.git'):
            raise GitUnavailable('git_unavailable')
        return None, None
    common_dir = facts['commonDir']
    entry = common_dir.lstat()
    if facts['linked'] or not stat.S_ISDIR(entry.st_mode):
        raise GitUnavailable('git_unavailable')
    identity = hashlib.sha256(repr((str(common_dir), entry.st_ino)).encode()).hexdigest()
    return facts, identity


def _worktrees_clear(git, roots, prefix, paths, names, worktree_heads):
    for worktree in roots:
        live = worktree / prefix
        if not all(_missing_at(live, path) for path in paths):
            return False
        if git('ls-files', '-z', '--cached', '--', *names, cwd=worktree):
            return False
        if git('rev-parse', '--verify', 'HEAD^{commit}', cwd=worktree).strip() not in worktree_heads:
            return False
    return True


def _deleted_revision_matches(git, head, path, revision):
    deletion = git('log', '-1', '--format=%H', '--diff-filter=D', '--no-renames',
                   head.decode(), '--', path).strip().decode()
    if not deletion or revision['size'] > 5_000_000:
        return False
    blob = deletion + '^:' + path
    if (git('cat-file', '-s', blob).strip() != str(revision['size']).encode()
            or hashlib.sha256(git('cat-file', 'blob', blob)).hexdigest() != revision['sha256']):
        return False
    return True


def _untracked_git_views(git, head, refs, worktrees, names):
    worktree_heads = {entry[5:] for entry in worktrees.split(b'\0') if entry.startswith(b'HEAD ')}
    tips = set(refs.splitlines()) | {head} | worktree_heads
    roots = [Path(os.fsdecode(entry[9:])) for entry in worktrees.split(b'\0') if entry.startswith(b'worktree ')]
    if not roots or len(roots) > 16 or len(refs.splitlines()) > 64:
        return None
    if any(git('ls-tree', '-r', '-z', tip.decode() + '^{tree}', '--', *names) for tip in tips):
        # A tracked copy is immutable until the observed Git view changes.
        return None
    return roots, worktree_heads


def _git_operation_clear(git_dir):
    from memvane.wiki.lifecycle.git_branch_safety import PROOF_OPERATION_MARKERS

    return all(_missing_at(git_dir, marker) for marker in PROOF_OPERATION_MARKERS)


def _absence_sweep(root, target, revisions, expected_git, deadline, *, blocked=None):
    """Require exact path absence in every checkout, index and ref tree."""
    from memvane.kernel.paths import run_git
    from memvane.wiki.lifecycle.git_branch_safety import _PROOF_ARGS, _proof_env

    paths = [target, *(revision['path'] for revision in revisions)]
    if not all(_missing_at(root, path) for path in paths):
        return False, None
    env = _proof_env()
    facts, identity = _git_checkout(root, deadline)
    if identity != expected_git:
        return False, None
    if facts is None:
        return True, None
    top, common = facts['toplevel'], facts['commonDir']

    git_dir = facts['gitDir']
    if (not _git_operation_clear(git_dir)
            or not _missing_at(common, 'shallow') or not _missing_at(common, 'info/grafts')):
        return False, None
    prefix = root.relative_to(top)
    names = [(prefix / path).as_posix() for path in paths]

    def git(*args, cwd=top):
        return run_git([*_PROOF_ARGS, *args], cwd, deadline=deadline, env=env).stdout

    head = git('rev-parse', '--verify', 'HEAD^{commit}').strip()
    refs = git('for-each-ref', '--count=65', '--format=%(objectname)')
    worktrees = git('worktree', 'list', '--porcelain', '-z')
    observed = hashlib.sha256(repr((identity, names, head, refs, worktrees)).encode()).hexdigest()
    if observed == blocked:
        return False, blocked
    checkout = _untracked_git_views(git, head, refs, worktrees, names)
    if checkout is None:
        return False, observed
    roots, worktree_heads = checkout
    if not _worktrees_clear(git, roots, prefix, paths, names, worktree_heads):
        return False, None
    if not all(_deleted_revision_matches(git, head, path, revision)
               for path, revision in zip(names[1:], revisions)):
        return False, observed
    return _absence_still_matches(git, head, refs, worktrees, git_dir, roots, prefix, names, paths), None


def _absence_still_matches(git, head, refs, worktrees, git_dir, roots, prefix, names, paths):
    return (head == git('rev-parse', '--verify', 'HEAD^{commit}').strip()
            and refs == git('for-each-ref', '--count=65', '--format=%(objectname)')
            and worktrees == git('worktree', 'list', '--porcelain', '-z')
            and _git_operation_clear(git_dir)
            and all(not git('ls-files', '-z', '--cached', '--', *names, cwd=worktree)
                    and all(_missing_at(worktree / prefix, path) for path in paths) for worktree in roots))


def _restorable_targets(root, receipts, aborted):
    fd, state = _open_dir_nofollow(root, trash.ARCHIVE_PARTS)
    if fd is None:
        return set() if state == 'absent' else None
    targets = set()
    try:
        with os.scandir(fd) as entries:
            for index, entry in enumerate(entries):
                if index >= 1024 or not trash.archive_name_ok(entry.name):
                    return None
                digest, _, _ = entry.name.rpartition('.')
                retirement = receipts.get(digest)
                if (digest in aborted or not isinstance(retirement, dict)
                        or retirement.get('state') != 'confirmed' or not entry.is_file(follow_symlinks=False)
                        or not isinstance(retirement.get('path'), str)):
                    return None
                targets.add(retirement['path'])
    except OSError:
        return None
    finally:
        os.close(fd)
    return targets


def settle_permanent_deletions(root, wiki_root, *, now=None):
    """Run the bounded retention writer with fresh receipt, checkout and intent evidence."""
    from memvane.kernel.paths import GitUnavailable
    from memvane.wiki.pipeline import api as pipeline

    try:
        with pipeline.open_pipeline(root, readonly=True) as reader:
            if not reader.has_permanent_deletion_receipts():
                return 0
    except FileNotFoundError:
        return 0
    locks = _try_locks(root, 0)
    if locks is None:
        return 0
    with locks, pipeline.open_pipeline(root) as store:
        trusted, receipts, aborted, intents = _load_retirement_ledger(root)
        if not trusted or intents:
            return 0
        restore_targets = _restorable_targets(root, receipts, aborted)
        if restore_targets is None:
            return 0
        deadline = time.monotonic() + 3

        def prove(key, item):
            if (key in aborted or receipts.get(key) != item.get('retirement')
                    or item.get('targetPath') in restore_targets or time.monotonic() >= deadline):
                return False, None
            try:
                # Trash binds the exact generation and image at removal. A subsequent
                # life at this path cannot replace that receipt's generation.
                observed = store.card_recovery_state(root, wiki_root, item['targetPath'])
                if observed['currentSha256'] is not None or any(observed['openIntents'].values()):
                    return False, None
                revisions = item['revisions'] if item['retirement']['reason'] == 'source_deleted' else ()
                return _absence_sweep(root, item['targetPath'], revisions, item['gitIdentity'], deadline,
                                      blocked=item.get('absenceBlocked'))
            except (KeyError, OSError, ValueError, GitUnavailable):
                return False, None

        return store.collect_permanent_deletions(prove, now=now)


def settle_absent_proofs(root, wiki_root, *, now=None):
    """Clean up stale ledger proofs after a known card is absent from all checkout views."""
    from functools import lru_cache
    from memvane.kernel.paths import GitUnavailable
    from memvane.wiki.pipeline import api as pipeline

    locks = _try_locks(root, 0)
    if locks is None:
        return 0
    with locks, pipeline.open_pipeline(root) as store:
        trusted, receipts, aborted, intents = _load_retirement_ledger(root)
        if not trusted or intents:
            return 0
        # The archive owner needs a sealed permanent-deletion receipt.
        archived = {receipt['path'] for receipt in receipts.values()
                    if isinstance(receipt, dict) and isinstance(receipt.get('path'), str)}
        deadline = time.monotonic() + 3

        @lru_cache(maxsize=1)
        def can_check_archive():
            return _restorable_targets(root, receipts, aborted) is not None
        @lru_cache(maxsize=1)
        def git_identity():
            return _git_checkout(root, deadline)[1]

        @lru_cache(maxsize=None)
        def prove(target):
            if target in archived or time.monotonic() >= deadline or not _missing_at(root, target):
                return False
            try:
                observed = store.card_recovery_state(root, wiki_root, target)
                return (observed['cardImage'] is not None and observed['currentSha256'] is None
                        and not any(observed['openIntents'].values()) and can_check_archive()
                        and _absence_sweep(root, target, (), git_identity(), deadline)[0])
            except (OSError, ValueError, GitUnavailable):
                return False

        return store.prune_absent_progress(prove, now=now)
