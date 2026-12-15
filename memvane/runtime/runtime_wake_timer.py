"""Bounded wake timer, with the worker lease left free between due rows."""
import sqlite3
import time

from . import host_bundle, runtime_work as work, runtime_wake_policy as wake_policy


def timer(queue,*,wake_once=None,reconcile=None,wall=time.time,clock=time.monotonic,sleep=time.sleep,
          max_seconds=work.TIMER_MAX_SECONDS):
    """Wake a worker whenever a row falls due; hold no worker lease meanwhile.

    The caller holds ``runtime-wake-timer.lock``. Returns 'empty' once the
    queue has no row, 'expired' at ``max_seconds`` (the caller arms a
    successor), 'gone' when the queue cannot be read (a moved root) or
    'uninstalled' when no host has MemVane enabled (no successor is armed).
    """
    wake_once=wake_once or (lambda item: work._wake(item, background=True))
    reconcile=reconcile or (lambda _queue,_now:False)
    deadline=clock()+max_seconds
    while True:
        if clock()>=deadline:return 'expired'
        if work._uninstalled():return 'uninstalled'
        recovering=reconcile(queue,wall())
        try:rows=queue.pending()
        except (OSError,ValueError,sqlite3.Error):return 'gone'
        rows=[row for row in rows if row['kind'] in wake_policy.KINDS]
        if not rows and not recovering:return 'empty'
        if not work.BACKGROUND_BUNDLE.intact() or not getattr(work.BACKGROUND_BUNDLE, 'preferred_background', lambda: True)():
            # Keep the lease until the host finishes installing a successor;
            # otherwise no process remains to wake the durable queue.
            if host_bundle.background_installed() is not None:return 'bundle_changed'
            sleep(work.TIMER_CHUNK_SECONDS)
            continue
        now=wall();earliest=min((row['due'] for row in work._own_view(queue.root,rows,now)),default=float('inf'))
        if earliest<=now:
            try:wake_once(queue)
            except (OSError,ValueError,sqlite3.Error):return 'gone'
            # A spawned or running worker settles what is due; look again
            # after one chunk for what its backoff leaves.
            delay=work.TIMER_CHUNK_SECONDS
        else:
            delay=min(earliest-now,work.TIMER_CHUNK_SECONDS)
        sleep(max(work.TIMER_MIN_SLEEP_SECONDS,min(delay,deadline-clock())))
