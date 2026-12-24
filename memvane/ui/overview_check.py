"""The Overview's check: one registry rescan and one linked-view probe pass in the request.

The server has no background rescan. ``OverviewService.overview`` (GET) reads
the registry snapshot and the last probe results. The dashboard calls
``OverviewService.check`` (POST ``/api/overview/reconcile``) from "상태 재스캔"
or automatically when a visible, writable tab sees a stale snapshot. The
check refuses while the registry database or an install's store
or journal database has a ``-journal`` or ``-wal`` sidecar (a writer stopped
mid-transaction; the next connection that may write would recover it, which
only the owner does), then runs one bounded ``registry.api.reconcile`` and
probes up to ``VIEW_PROBE_LIMIT`` linked worktrees within
``VIEW_PROBE_PASS_SECONDS`` (``view_probe``).

The pre-check covers every store the rescan can open without reading the
registry: a route proves only ``<installs base>/<installId>/store.sqlite``
(``route.index_host_route``), and the registry's only scan base, which its
backfill walks for unregistered installs, is that installs base. So
registered rows of any status, rows past the snapshot's row limit and
unregistered installs are all directories of that base. It follows the
route's rules: the base must be its own canonical path (no symlink in it or
an ancestor), and only directories named as an install id, owned by the user
and closed to group and others are checked, since the route refuses any
other. The base is read through a descriptor opened without following
links, up to the backfill's ``MAX_BASE_ENTRIES`` entries; each sidecar is
looked up by its exact name, so an install directory without the read bit is
still checked. Anything it cannot rule out (an unreadable base, a larger
base, a lookup failing other than "absent") refuses with
``precheck_unavailable``. A sidecar that appears after the check is not seen.
One check runs at a time; a second request while one runs is refused.
"""
from __future__ import annotations

import os
import stat
import threading
import time

from memvane.registry.types import MAX_BASE_ENTRIES
from memvane.route.types import INCARNATION
from memvane.ui.types import VIEW_PROBE_LIMIT, VIEW_PROBE_PASS_SECONDS, VIEW_PROBE_SECONDS, VIEW_STATE_TTL_SECONDS

HOT_JOURNAL_MESSAGE = ('SQLite 쓰기가 중간에 멈춘 흔적(-journal·-wal)이 있어 재스캔하지 않았습니다. '
                       '그 프로젝트의 다음 동기화가 흔적을 정리한 뒤 다시 시도하세요.')
UNVERIFIED_MESSAGE = '설치 디렉터리에 SQLite 쓰기가 중간에 멈춘 흔적(-journal·-wal)이 있는지 확인할 수 없어 재스캔하지 않았습니다.'
RUNNING_MESSAGE = '다른 상태 재스캔이 진행 중입니다. 끝난 뒤 다시 시도하세요.'
SIDECARS = ('-journal', '-wal')
INSTALL_DATABASES = ('store.sqlite', 'journal.sqlite')


class CheckRefused(Exception):
    def __init__(self, code, message, paths=()):
        super().__init__(code)
        self.code, self.message, self.paths = code, message, list(paths)


def _unverified(path):
    return CheckRefused('precheck_unavailable', UNVERIFIED_MESSAGE, [str(path)])


def _sidecars(database, *, shown, dir_fd=None):
    """The sidecars of ``database`` that exist, each looked up by its exact name without following links.

    ``shown`` is the database's full path for the answer. Any failure but "absent" refuses.
    """
    found = []
    for suffix in SIDECARS:
        try:
            os.stat(database + suffix, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _unverified(shown + suffix) from exc
        found.append(shown + suffix)
    return found


def registry_journal(home):
    """The registry database's sidecars, checked before the snapshot opens the database."""
    from memvane.registry import api as registry
    path = str(registry.database_path(home=home))
    return _sidecars(path, shown=path)


def _open_base(base):
    """A descriptor of the installs base, or None when it does not exist; refuses an unsafe or unreadable base."""
    try:
        info = os.lstat(base)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _unverified(base) from exc
    # The base itself a link (broken or looping too), or a link in an ancestor: the route refuses
    # every store under it, and a walk would follow it. The type is checked first; resolving a
    # looping link raises RuntimeError on Python 3.9.
    if not stat.S_ISDIR(info.st_mode):
        raise _unverified(base)
    try:
        canonical = base.resolve(strict=True) == base
    except (OSError, RuntimeError) as exc:
        raise _unverified(base) from exc
    if not canonical:
        raise _unverified(base)
    try:
        fd = os.open(base, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    except OSError as exc:
        raise _unverified(base) from exc
    try:
        same = os.path.samestat(os.fstat(fd), info)
    except OSError:
        same = False
    if not same:
        os.close(fd)
        raise _unverified(base)
    return fd


def install_ids(names):
    """The install ids ``names`` spell, each once, sorted.

    A name that is an install id once lowered counts as that id: on a
    case-insensitive volume the route's lower-case path reaches a directory
    whose name differs in case only. The caller looks the lower-case name up,
    which does not exist on a case-sensitive volume.
    """
    return sorted({name.lower() for name in names if INCARNATION.fullmatch(name.lower())})


def _install_names(base, fd):
    """Install ids named in the base, after reading at most ``MAX_BASE_ENTRIES`` entries."""
    names = []
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                names.append(entry.name)
                if len(names) > MAX_BASE_ENTRIES:
                    raise _unverified(base)
    except OSError as exc:
        raise _unverified(base) from exc
    return install_ids(names)


def _route_could_open(name, base, fd):
    """Whether ``name`` is a directory the route accepts as an install (a real, owned, private directory)."""
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _unverified(base / name) from exc
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not stat.S_IMODE(info.st_mode) & 0o077)


def install_journals(home):
    """Sidecars of the store and journal databases of every install the rescan could open."""
    from memvane.kernel import memvane_paths
    base = memvane_paths.installs_base(home)
    fd = _open_base(base)
    if fd is None:
        return []
    try:
        found = []
        for name in _install_names(base, fd):
            if not _route_could_open(name, base, fd):
                continue
            for database in INSTALL_DATABASES:
                found.extend(_sidecars(f'{name}/{database}', shown=str(base / name / database), dir_fd=fd))
        return found
    finally:
        os.close(fd)


class OverviewService:
    """Last probe results (each kept ``VIEW_STATE_TTL_SECONDS``) and the explicit check of one server."""

    def __init__(self, home=None, *, host_root, clock=time.monotonic, probe=None):
        self.home = home
        self.host_root = host_root
        self._clock = clock
        self._probe = probe
        self._check_lock = threading.Lock()
        self._lock = threading.Lock()
        self._views = {}        # targetId -> (state, at)
        self._summary = None    # {'targets', 'unjudged', 'at'} of the last probe pass
        self._cursor = None     # the last target the previous pass reached

    def _fresh(self, now):
        """Probe results younger than the TTL at ``now``: targetId -> ``'preparing'``/``'ready'``."""
        return {key: state for key, (state, at) in self._views.items() if now - at < VIEW_STATE_TTL_SECONDS}

    def view_states(self):
        """Probe results the Overview shows now."""
        now = self._clock()
        with self._lock:
            return self._fresh(now)

    def _view_check(self, now, fresh):
        """The last probe pass while it stands, counted against the results in ``fresh``, else None.

        ``total`` candidates of the pass, ``known`` of them with a result
        still within the TTL, ``unjudged`` probes of the pass that returned no
        answer.
        """
        summary = self._summary
        if summary is None or now - summary['at'] >= VIEW_STATE_TTL_SECONDS:
            return None
        targets = summary['targets']
        return {'total': len(targets), 'known': sum(1 for key in targets if key in fresh),
                'unjudged': summary['unjudged']}

    def view_check(self):
        now = self._clock()
        with self._lock:
            return self._view_check(now, self._fresh(now))

    def overview(self, *, observe=None):
        """The read-only Overview; its alerts and its linked views use the same results at one instant."""
        from memvane.ui import read_adapters
        now = self._clock()
        with self._lock:
            fresh = self._fresh(now)
            check = self._view_check(now, fresh)
        return read_adapters.overview(home=self.home, observe=observe, view_states=fresh, view_check=check)

    def check(self, *, observe=None):
        """Rescan and probe now, then the fresh overview; raises ``CheckRefused``."""
        from memvane.ui import read_adapters
        if not self._check_lock.acquire(blocking=False):
            raise CheckRefused('check_running', RUNNING_MESSAGE)
        try:
            hot = registry_journal(self.home) or install_journals(self.home)
            if hot:
                raise CheckRefused('hot_journal', HOT_JOURNAL_MESSAGE, hot)
            candidates = []
            read_adapters.overview(home=self.home, reconcile=True, observe=observe, probe=candidates.extend)
            self._probe_pass(candidates)
            return self.overview(observe=observe)
        finally:
            self._check_lock.release()

    def _order(self, candidates):
        ordered = sorted(candidates, key=lambda item: item[0])
        cursor = self._cursor
        if cursor is None:
            return ordered
        return [item for item in ordered if item[0] > cursor] + [item for item in ordered if item[0] <= cursor]

    def _probe_pass(self, candidates):
        from memvane.ui import view_probe
        probe = self._probe or view_probe.worktree_view_state
        end = time.monotonic() + VIEW_PROBE_PASS_SECONDS
        found, checked = {}, []
        for target_id, install_id, target_root, store_path in self._order(candidates)[:VIEW_PROBE_LIMIT]:
            now = time.monotonic()
            if now >= end:
                break
            found[target_id] = probe(target_root, install_id, host_root=self.host_root, store_path=store_path,
                                     deadline=min(now + VIEW_PROBE_SECONDS, end))
            checked.append(target_id)
        at = self._clock()
        live = {item[0] for item in candidates}
        with self._lock:
            # Checked targets take this pass's answer (an unjudged one forgets the earlier answer);
            # targets no longer candidates and expired answers are dropped.
            views = {key: (state, seen) for key, (state, seen) in self._views.items()
                     if key in live and key not in found and at - seen < VIEW_STATE_TTL_SECONDS}
            views.update((key, (state, at)) for key, state in found.items() if state is not None)
            self._views = views
            unjudged = sum(1 for state in found.values() if state is None)
            self._summary = {'targets': frozenset(live), 'unjudged': unjudged, 'at': at}
            if checked:
                self._cursor = checked[-1]
