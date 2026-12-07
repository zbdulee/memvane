"""The Overview's explicit check: one registry rescan and one linked-view probe pass in the request.

Nothing runs in the background. ``OverviewService.overview`` (GET) reads the
registry snapshot and the last probe results and starts nothing.
``OverviewService.check`` (POST ``/api/overview/reconcile``) is the user's
"상태 재스캔": it refuses while the registry database or an active main
checkout's install state has a ``-journal`` sidecar (a writer stopped
mid-transaction; the next connection that may write would roll it back,
which only the owner does), then runs one bounded ``registry.api.reconcile``
and probes up to ``VIEW_PROBE_LIMIT`` linked worktrees within
``VIEW_PROBE_PASS_SECONDS`` (``view_probe``). The pre-check reads directory
entries only; a sidecar that appears after it is not seen. One check runs at
a time; a second request while one runs is refused.
"""
from __future__ import annotations

import os
import threading
import time

from memvane.ui.types import VIEW_PROBE_LIMIT, VIEW_PROBE_PASS_SECONDS, VIEW_PROBE_SECONDS, VIEW_STATE_TTL_SECONDS

HOT_JOURNAL_MESSAGE = ('SQLite 쓰기가 중간에 멈춘 흔적(-journal)이 있어 재스캔하지 않았습니다. '
                       '그 프로젝트의 다음 동기화가 정리한 뒤 다시 시도하세요.')
RUNNING_MESSAGE = '다른 상태 재스캔이 진행 중입니다. 끝난 뒤 다시 시도하세요.'


class CheckRefused(Exception):
    def __init__(self, code, message, paths=()):
        super().__init__(code)
        self.code, self.message, self.paths = code, message, list(paths)


def registry_journal(home):
    """The registry database's ``-journal`` sidecar, checked before the snapshot opens the database."""
    from memvane.registry import api as registry
    sidecar = str(registry.database_path(home=home)) + '-journal'
    return [sidecar] if os.path.lexists(sidecar) else []


def install_journals(snapshot):
    """``-journal`` sidecars in every active main checkout's install state (its store and journal)."""
    found = []
    roots = sorted({row['stateRoot'] for row in snapshot.get('rows') or ()
                    if isinstance(row, dict) and row.get('kind') == 'main' and row.get('status') == 'active'
                    and isinstance(row.get('stateRoot'), str)})
    for root in roots:
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue  # an unreadable install is the overview's own problem, not a hot journal
        found.extend(os.path.join(root, name) for name in names if name.endswith('-journal'))
    return found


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
        self._summary = None    # {'checked', 'total', 'at'} of the last probe pass
        self._cursor = None     # the last target the previous pass reached

    def view_states(self):
        """Probe results younger than the TTL: targetId -> ``'preparing'``/``'ready'``."""
        now = self._clock()
        with self._lock:
            return {key: state for key, (state, at) in self._views.items() if now - at < VIEW_STATE_TTL_SECONDS}

    def view_check(self):
        """The last probe pass while its results stand: ``{'checked', 'total'}``, else None."""
        now = self._clock()
        with self._lock:
            summary = self._summary
        if summary is None or now - summary['at'] >= VIEW_STATE_TTL_SECONDS:
            return None
        return {'checked': summary['checked'], 'total': summary['total']}

    def overview(self, *, observe=None):
        from memvane.ui import read_adapters
        return read_adapters.overview(home=self.home, observe=observe, view_states=self.view_states(),
                                      view_check=self.view_check())

    def check(self, *, observe=None):
        """Rescan and probe now, then the fresh overview; raises ``CheckRefused``."""
        from memvane.ui import read_adapters
        if not self._check_lock.acquire(blocking=False):
            raise CheckRefused('check_running', RUNNING_MESSAGE)
        try:
            hot = registry_journal(self.home) or install_journals(read_adapters.registry_snapshot(self.home))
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
            # targets no longer candidates are dropped.
            views = {key: value for key, value in self._views.items() if key in live and key not in found}
            views.update((key, (state, at)) for key, state in found.items() if state is not None)
            self._views = views
            self._summary = {'checked': len(checked), 'total': len(candidates), 'at': at}
            if checked:
                self._cursor = checked[-1]
