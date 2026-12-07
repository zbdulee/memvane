"""Background refreshes of the dashboard server, off the request path.

A ``Refresher`` runs one piece of work at a time and starts it at most once
per ``min_seconds`` on its clock; a request while one runs or inside that
interval is dropped. ``RegistryRescan`` is the automatic bounded registry
reconcile of a stale snapshot; ``ViewProbe`` checks whether linked worktree
views are still preparing (``view_probe``).
"""
from __future__ import annotations

from datetime import datetime, timezone
import threading
import time

from memvane.ui.types import (REGISTRY_RESCAN_MIN_SECONDS, REGISTRY_RESCAN_STALL_PASSES, VIEW_PROBE_LIMIT,
                              VIEW_PROBE_MIN_SECONDS, VIEW_PROBE_SECONDS)


def _thread(name):
    def spawn(run):
        threading.Thread(target=run, name=name, daemon=True).start()
    return spawn


class Refresher:
    """Single-flight, rate-limited background work with its last outcome."""

    def __init__(self, work, *, min_seconds, clock=time.monotonic, spawn=None, on_done=None,
                 name='memvane-ui-refresh'):
        self._work = work
        self._min_seconds = min_seconds
        self._clock = clock
        self._spawn = spawn or _thread(name)
        self._on_done = on_done
        self._lock = threading.Lock()
        self._running = False
        self._started = None
        self._result = None
        self._error = None
        self._finished_at = None
        self.runs = 0

    def request(self, *args):
        """Start the work with ``args`` unless one runs or the interval has not passed; True when started."""
        with self._lock:
            now = self._clock()
            if self._running or (self._started is not None and now - self._started < self._min_seconds):
                return False
            self._running, self._started = True, now
            self.runs += 1
        try:
            self._spawn(lambda: self._run(args))
        except Exception:  # noqa: BLE001 - no thread: the next request tries again
            with self._lock:
                self._running, self._started = False, None
                self.runs -= 1
            return False
        return True

    def _run(self, args):
        result, error = None, None
        try:
            result = self._work(*args)
        except Exception as exc:  # noqa: BLE001 - a failed run is reported by state(), never raised
            error = type(exc).__name__
        with self._lock:
            self._running = False
            self._result, self._error = result, error
            self._finished_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        if self._on_done is not None:
            try:
                self._on_done(result, error)
            except Exception:  # noqa: BLE001 - a failed notification never stops the refresher
                pass

    def state(self):
        with self._lock:
            return {'running': self._running, 'result': self._result, 'error': self._error,
                    'finishedAt': self._finished_at}


class RegistryRescan:
    """One bounded ``registry.api.reconcile`` pass per request while the snapshot is stale."""

    def __init__(self, home=None, *, clock=time.monotonic, spawn=None, on_done=None):
        self.home = home
        self._stale_passes = 0
        self.refresher = Refresher(self._pass, min_seconds=REGISTRY_RESCAN_MIN_SECONDS, clock=clock,
                                   spawn=spawn, on_done=on_done, name='memvane-ui-registry-rescan')

    def _pass(self):
        from memvane.registry import api as registry
        result = registry.reconcile(home=self.home)
        if not isinstance(result, dict) or result.get('status') != 'ok':
            self._stale_passes = 0
            reason = (result.get('reason') or result.get('status')) if isinstance(result, dict) else None
            return {'failure': str(reason or 'registry_reconcile_invalid')}
        snapshot = registry.snapshot(home=self.home, reconcile=False)
        # Only the rescan thread runs this (single flight): the count needs no lock.
        self._stale_passes = self._stale_passes + 1 if snapshot.get('stale') else 0
        if self._stale_passes >= REGISTRY_RESCAN_STALL_PASSES:
            return {'failure': 'registry_scan_stalled'}
        return {'failure': None}

    def request(self):
        return self.refresher.request()

    def failure(self):
        """The reason the last finished pass failed, or None."""
        state = self.refresher.state()
        if state['error'] is not None:
            return 'registry_rescan_error:' + state['error']
        result = state['result']
        return result.get('failure') if isinstance(result, dict) else None

    def finished_at(self):
        return self.refresher.state()['finishedAt']


class ViewProbe:
    """Which candidate linked worktrees have a view still preparing; one pass at a time."""

    def __init__(self, *, host_root, clock=time.monotonic, spawn=None, on_done=None, probe=None):
        self.host_root = host_root
        self._probe = probe
        self._lock = threading.Lock()
        self._states = {}
        self.refresher = Refresher(self._pass, min_seconds=VIEW_PROBE_MIN_SECONDS, clock=clock,
                                   spawn=spawn, on_done=on_done, name='memvane-ui-view-probe')

    def _pass(self, targets):
        from memvane.ui import view_probe
        probe = self._probe or view_probe.worktree_view_state
        states = {}
        for target_id, install_id, target_root in targets[:VIEW_PROBE_LIMIT]:
            state = probe(target_root, install_id, host_root=self.host_root,
                          deadline=time.monotonic() + VIEW_PROBE_SECONDS)
            if state is not None:
                states[target_id] = state
        with self._lock:
            changed = states != self._states
            self._states = states
        return changed

    def request(self, targets):
        """Probe ``targets`` (``(targetId, installId, targetRoot)``); False when nothing to probe or not due."""
        targets = list(targets)
        if not targets:
            with self._lock:
                had = bool(self._states)
                self._states = {}
            return had
        return self.refresher.request(targets)

    def states(self):
        with self._lock:
            return dict(self._states)


class OverviewService:
    """The Overview DTO with its background refreshes: a stale snapshot's rescan and the view probe.

    ``notify`` is called after a rescan pass and after a probe pass that changed a view state.
    """

    def __init__(self, home=None, *, host_root, notify, clock=time.monotonic, spawn=None, probe=None):
        self.home = home
        self.registry_rescan = RegistryRescan(home, clock=clock, spawn=spawn, on_done=lambda *_: notify())
        self.view_probe = ViewProbe(host_root=host_root, clock=clock, spawn=spawn, probe=probe,
                                    on_done=lambda changed, _error: changed and notify())

    def overview(self, *, reconcile=False, observe=None):
        from memvane.ui import read_adapters
        value = read_adapters.overview(home=self.home, reconcile=reconcile, observe=observe,
                                       view_states=self.view_probe.states(), probe=self.view_probe.request,
                                       rescan_failure=self.registry_rescan.failure(),
                                       rescanned_at=self.registry_rescan.finished_at())
        if not reconcile and value['snapshot']['state'] == 'stale':
            self.registry_rescan.request()
        return value
