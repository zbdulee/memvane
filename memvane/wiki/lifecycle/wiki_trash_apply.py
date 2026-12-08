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
from pathlib import Path
import sqlite3
import time

from memvane.wiki.lifecycle import wiki_trash as trash
from memvane.wiki.lifecycle.prune_unlink import _open_dir_nofollow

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


def _remove(fd: int, name: str, item: dict, budget, check) -> str:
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
    return 'deleted'


def _locate(root: Path, wiki_root: Path, kind: str, item: dict, batch: _Batch) -> tuple[int | None, str]:
    """Directory FD (no-follow from ``root``) and file name of one sealed item; FD None when unsafe."""
    if kind == 'card':
        location = trash.card_location(root, wiki_root, item.get('rel'))
        return (None, '') if location is None else (batch.directory(root, location[0]), location[1])
    name = item.get('name')
    return (batch.directory(root, trash.ARCHIVE_PARTS), name) if trash.archive_name_ok(name) else (None, '')


def _run_batch(project: dict, root: Path, items: list, budget, counts: dict) -> None:
    """Remove up to ``BATCH_FILES`` items under the held locks; progress is kept in ``counts``."""
    from memvane.wiki.pipeline import api as pipeline
    wiki_root = Path(project['wikiRoot'])
    batch, removed = _Batch(), False
    chunk = items[:BATCH_FILES]
    try:
        with ExitStack() as stack:
            # Archives alone need no ledger: a project may hold archives without a pipeline DB.
            store = (stack.enter_context(pipeline.open_pipeline(root, readonly=True))
                     if any(kind == 'card' for kind, _ in chunk) else None)
            for kind, item in chunk:
                fd, name = _locate(root, wiki_root, kind, item, batch)
                if kind == 'card':
                    check = lambda data, rel=item['rel']: trash.card_owned(root, wiki_root, rel, data, store)  # noqa: E731
                else:
                    check = lambda data: True  # noqa: E731
                outcome = 'changed' if fd is None else _remove(fd, name, item, budget, check)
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
