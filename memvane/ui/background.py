"""Background refreshes of the dashboard server, off the request path.

A ``Refresher`` runs one piece of work at a time and starts it at most once
per ``min_seconds`` on its clock. A request while one runs or inside that
interval is kept (the latest one) and started by a later ``tick`` when due;
the server ticks only while a dashboard stream is open. ``close`` stops new
starts and notifications; ``join`` waits for the running pass.

``RegistryRescan`` is the automatic bounded registry reconcile of a stale
snapshot, run only where the server may write. ``ViewProbe`` checks whether
linked worktree views are still preparing (``view_probe``).
"""
from __future__ import annotations

from datetime import datetime, timezone
import threading
import time

from memvane.ui.types import (BACKGROUND_JOIN_SECONDS, REGISTRY_RESCAN_MIN_SECONDS, REGISTRY_RESCAN_STALL_PASSES,
                              VIEW_PROBE_LIMIT, VIEW_PROBE_MIN_SECONDS, VIEW_PROBE_PASS_SECONDS, VIEW_PROBE_SECONDS,
                              VIEW_STATE_TTL_SECONDS)


def _thread(name):
    def spawn(run):
        thread = threading.Thread(target=run, name=name, daemon=True)
        thread.start()
        return thread
    return spawn


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class Refresher:
    """Single-flight, rate-limited background work with its last outcome and one kept request."""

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
        self._pending = None
        self._result = None
        self._error = None
        self._finished_at = None
        self._thread = None
        self.closed = False
        self.runs = 0

    def request(self, *args):
        """Keep ``args`` as the next work and start it if due; True when started now."""
        with self._lock:
            if self.closed:
                return False
            self._pending = args
        return self.tick()

    def again(self, *args):
        """Keep ``args`` for a later tick unless a newer request is already kept."""
        with self._lock:
            if not self.closed and self._pending is None:
                self._pending = args

    def tick(self):
        """Start the kept work when none runs and the interval has passed; True when started."""
        with self._lock:
            now = self._clock()
            if (self.closed or self._running or self._pending is None
                    or (self._started is not None and now - self._started < self._min_seconds)):
                return False
            args, self._pending = self._pending, None
            self._running, self._started = True, now
            self.runs += 1
        try:
            handle = self._spawn(lambda: self._run(args))
        except Exception as exc:  # noqa: BLE001 - recorded; the interval still applies to the next try
            with self._lock:
                self._running = False
                self._error = 'spawn_failed:' + type(exc).__name__
                self._finished_at = _now_iso()
                self._pending = args
            return False
        with self._lock:
            self._thread = handle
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
            self._finished_at = _now_iso()
            notify = not self.closed
        if notify and self._on_done is not None:
            try:
                self._on_done(result, error)
            except Exception:  # noqa: BLE001 - a failed notification never stops the refresher
                pass

    def state(self):
        with self._lock:
            return {'running': self._running, 'result': self._result, 'error': self._error,
                    'finishedAt': self._finished_at, 'pending': self._pending is not None}

    def close(self):
        with self._lock:
            self.closed, self._pending = True, None

    def join(self, timeout):
        thread = self._thread
        if thread is not None and hasattr(thread, 'join'):
            thread.join(timeout)


class RegistryRescan:
    """Bounded ``registry.api.reconcile`` passes while the snapshot is stale and writing is allowed.

    The automatic and the manual pass share one lock, so this server runs one
    reconcile at a time. Each finished pass records an outcome: ``failure``
    is None (the snapshot is fresh, or the pass moved the scan marks), the
    reconcile's own failure, an unreadable snapshot after it
    (``registry_<status>``), an exception (``registry_rescan_error:<type>``),
    a thread that could not start (``spawn_failed:<type>``) or
    ``registry_scan_stalled`` after ``REGISTRY_RESCAN_STALL_PASSES`` passes
    in a row that left the scan marks unchanged.
    """

    def __init__(self, home=None, *, allowed=lambda: True, clock=time.monotonic, spawn=None, on_done=None):
        self.home = home
        self.allowed = allowed
        self._lock = threading.Lock()          # one reconcile at a time (automatic and manual)
        self._state_lock = threading.Lock()    # the outcome fields; never held across a pass
        self._idle_passes = 0
        self._scans = None
        self._failure = None
        self.refresher = Refresher(self._auto, min_seconds=REGISTRY_RESCAN_MIN_SECONDS, clock=clock,
                                   spawn=spawn, on_done=on_done, name='memvane-ui-registry-rescan')

    def _auto(self):
        # Checked again when the pass starts, not only when it was asked for.
        if not self.allowed():
            return {'skipped': 'not_allowed'}
        outcome = self.run()
        if outcome.get('stale'):
            self.refresher.again()
        return outcome

    def run(self):
        """One pass under the shared lock; its outcome (``failure``, ``stale``)."""
        from memvane.registry import api as registry
        with self._lock:
            try:
                outcome = self._record(registry, registry.reconcile(home=self.home))
            except Exception as exc:  # noqa: BLE001 - reconcile never raises; a crash is still a failure
                outcome = {'failure': 'registry_rescan_error:' + type(exc).__name__, 'stale': True}
        with self._state_lock:
            self._failure = outcome['failure']
        return outcome

    def _record(self, registry, result):
        if not isinstance(result, dict) or result.get('status') != 'ok':
            reason = (result.get('reason') or result.get('status')) if isinstance(result, dict) else None
            return {'failure': str(reason or 'registry_reconcile_invalid'), 'stale': True}
        snapshot = registry.snapshot(home=self.home, reconcile=False)
        if snapshot.get('status') != 'ok':
            return {'failure': 'registry_' + str(snapshot.get('status')), 'stale': False}
        with self._state_lock:
            if not snapshot.get('stale'):
                self._idle_passes, self._scans = 0, snapshot.get('scans')
                return {'failure': None, 'stale': False}
            moved = snapshot.get('scans') != self._scans
            self._scans = snapshot.get('scans')
            self._idle_passes = 0 if moved else self._idle_passes + 1
            stalled = self._idle_passes >= REGISTRY_RESCAN_STALL_PASSES
        return {'failure': 'registry_scan_stalled' if stalled else None, 'stale': True}

    def _started(self, start):
        if not self.allowed():
            return False
        started = start()
        error = self.refresher.state()['error']
        if not started and isinstance(error, str) and error.startswith('spawn_failed:'):
            with self._state_lock:
                self._failure = error
        return started

    def request(self):
        return self._started(self.refresher.request)

    def tick(self):
        return self._started(self.refresher.tick)

    def observed_fresh(self):
        """A fresh snapshot ends any earlier failure."""
        with self._state_lock:
            self._failure, self._idle_passes = None, 0

    def failure(self):
        """Why the last pass (or its start) failed, or None."""
        with self._state_lock:
            return self._failure

    def finished_at(self):
        return self.refresher.state()['finishedAt']


class ViewProbe:
    """Which candidate linked worktrees have a view still preparing; one pass at a time.

    A candidate is ``(targetId, installId, targetRoot, storePath)``. A pass
    checks views the last results found preparing first, then the others in
    rotation from where the previous pass stopped, up to ``VIEW_PROBE_LIMIT``
    and within ``VIEW_PROBE_PASS_SECONDS``. A result stands until it is
    checked again, its target leaves the candidates, or it is older than
    ``VIEW_STATE_TTL_SECONDS``; an unjudged check keeps the earlier result.
    """

    def __init__(self, *, host_root, clock=time.monotonic, spawn=None, on_done=None, probe=None):
        self.host_root = host_root
        self._probe = probe
        self._clock = clock
        self._lock = threading.Lock()
        self._states = {}
        self._cursor = None
        self.checked = []
        self.refresher = Refresher(self._pass, min_seconds=VIEW_PROBE_MIN_SECONDS, clock=clock,
                                   spawn=spawn, on_done=on_done, name='memvane-ui-view-probe')

    def _order(self, targets):
        with self._lock:
            preparing = {key for key, (state, _at) in self._states.items() if state == 'preparing'}
            cursor = self._cursor
        first = sorted((item for item in targets if item[0] in preparing), key=lambda item: item[0])
        rest = sorted((item for item in targets if item[0] not in preparing), key=lambda item: item[0])
        if cursor is not None:
            rest = [item for item in rest if item[0] > cursor] + [item for item in rest if item[0] <= cursor]
        return first, rest

    def _pass(self, targets):
        from memvane.ui import view_probe
        probe = self._probe or view_probe.worktree_view_state
        first, rest = self._order(targets)
        budget_end = time.monotonic() + VIEW_PROBE_PASS_SECONDS
        found, checked = {}, []
        for target_id, install_id, target_root, store_path in (first + rest)[:VIEW_PROBE_LIMIT]:
            now = time.monotonic()
            if self.refresher.closed or now >= budget_end:
                break
            state = probe(target_root, install_id, host_root=self.host_root, store_path=store_path,
                          deadline=min(now + VIEW_PROBE_SECONDS, budget_end))
            checked.append(target_id)
            if state is not None:
                found[target_id] = state
        return self._merge(targets, rest, found, checked)

    def _merge(self, targets, rest, found, checked):
        live = {item[0] for item in targets}
        rotated = [key for key in checked if key in {item[0] for item in rest}]
        now = self._clock()
        with self._lock:
            before = self._public()
            self._states = {key: value for key, value in self._states.items()
                            if key in live and now - value[1] < VIEW_STATE_TTL_SECONDS}
            self._states.update((key, (state, now)) for key, state in found.items())
            if rotated:
                self._cursor = rotated[-1]
            self.checked = checked
            changed = self._public() != before
            preparing = any(state == 'preparing' for state, _at in self._states.values())
        if preparing or len(checked) < len(targets):
            self.refresher.again(targets)
        return changed

    def _public(self):
        return {key: state for key, (state, _at) in self._states.items()}

    def request(self, targets):
        """Probe ``targets``; with none, forget every result. True when a pass started now."""
        targets = list(targets)
        if not targets:
            with self._lock:
                self._states = {}
            return False
        return self.refresher.request(targets)

    def states(self):
        with self._lock:
            return self._public()


class OverviewService:
    """The Overview DTO with its background refreshes: a stale snapshot's rescan and the view probe.

    ``allowed`` says whether the automatic rescan may write the registry.
    ``notify`` is called after a rescan pass and after a probe pass that
    changed a view state, unless the service is closed.
    """

    def __init__(self, home=None, *, host_root, notify, allowed=lambda: True, clock=time.monotonic,
                 spawn=None, probe=None):
        self.home = home
        self.registry_rescan = RegistryRescan(home, allowed=allowed, clock=clock, spawn=spawn,
                                              on_done=lambda *_: notify())
        self.view_probe = ViewProbe(host_root=host_root, clock=clock, spawn=spawn, probe=probe,
                                    on_done=lambda changed, _error: changed and notify())

    def overview(self, *, reconcile=False, observe=None):
        from memvane.ui import read_adapters
        rescan = self.registry_rescan
        if reconcile:
            # The explicit request runs in the request, under the same lock as the automatic pass.
            rescan.run()
        value = read_adapters.overview(home=self.home, observe=observe,
                                       view_states=self.view_probe.states(), probe=self.view_probe.request,
                                       rescan_failure=rescan.failure(), rescanned_at=rescan.finished_at(),
                                       auto_rescan=rescan.allowed())
        if value['snapshot']['state'] == 'stale':
            rescan.request()
        elif value['snapshot']['state'] == 'complete':
            rescan.observed_fresh()
        return value

    def tick(self):
        """Start whatever kept work is due (the server calls this while a stream is open)."""
        self.registry_rescan.tick()
        self.view_probe.refresher.tick()

    def close(self):
        self.registry_rescan.refresher.close()
        self.view_probe.refresher.close()

    def join(self, timeout=BACKGROUND_JOIN_SECONDS):
        deadline = time.monotonic() + timeout
        for refresher in (self.registry_rescan.refresher, self.view_probe.refresher):
            refresher.join(max(0.0, deadline - time.monotonic()))


def for_app(app, *, clock=time.monotonic, spawn=None, probe=None):
    """The service of one server: registry writes start only from an installed plugin copy that
    is not ``--read-only``; notifications go out as ``overview_updated``."""
    from memvane.ui.sse import now_iso
    return OverviewService(app.home, host_root=app.bundle_root, clock=clock, spawn=spawn, probe=probe,
                           allowed=lambda: not app.read_only(),
                           notify=lambda: app.hub.broadcast('overview_updated', {'ts': now_iso()}))
