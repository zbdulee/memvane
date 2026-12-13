"""Persistent wake hints for existing workers; no model/service installation.

Content queues own ACK/checkpoints. One bounded UID-global worker holds only
its dispatch lease, never a writer, trainer or compute lease.

A worker runs only while a wake is due. With nothing due (every row backed
off) drain returns at once and no worker successor is spawned, so the lease is
free between attempts. Instead one detached timer per user (``timer``, holding
only ``runtime-wake-timer.lock``, never the worker lease) sleeps until the
earliest due time and wakes a worker then; it re-reads the queue at least every
``TIMER_CHUNK_SECONDS``, exits when the queue is empty and hands over to a
successor after ``TIMER_MAX_SECONDS``. Any wake that finds only backed-off rows
arms it, so a retry runs on time without another hook. A handler may re-offer
its own running wake with a delay (``offer(delay=)``); the row then waits like
a backed-off one (marked ``DELAYED_REASON``), and the next plain offer runs
it at once. ``hook_wake``,
``request`` (recall pulls its sync row due) and the resident service's
``runtime_monitor`` still wake a worker as soon as something is due.

A learning-state move asks running workers to yield (``runtime-worker-yield.json``):
drain stops before claiming its next wake and no worker is spawned until the
mover holds the lease or its request expires. A child already running is not
interrupted.

The queue lives in the per-user runtime root of the passwd home, shared with
the coordinator, the resident service's monitor and the learning-state mover.
A test run resolves that root to ``MEMVANE_TEST_RUNTIME_ROOT`` instead
(``inference_service.service_root``), so a test never writes the user's queue.
"""
from contextlib import closing,contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import time

# Direct maintenance commands do not enter through hooks/run-hook. Keep the
# exact installed plugin tree unchanged when they import runtime modules.
sys.dont_write_bytecode = True

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.kernel.bundle_paths import plugin_root
from memvane.runtime import host_bundle
from memvane.runtime.host_bundle import entry_argv
# Neutral lease primitives: importing this module never loads context_learning.
from memvane.runtime.runtime_lease import atomic_json as _atomic_json,coordination_lock as _lock,private_state as _private_state
from memvane.runtime import runtime_wake_policy as wake_policy
# Re-exported: drain's default executor and external callers keep this object.

POLICY={'maxRssMib':512,'minAvailableMib':768,'maxLoadPerCpu':1,
        'targetHeadroomFraction':.35}
# Re-exported names; the decision SSOT is runtime_wake_policy.
KINDS=wake_policy.KINDS
RETRY=wake_policy.RETRY
MAX_WAKES=wake_policy.MAX_WAKES
HANDOFF_SECONDS=180
# Longest delay for re-offered wakes (3 h = 10,800 s for global selector checks).
MAX_OFFER_DELAY=10800
# The reason a delayed re-offer leaves on its row; a plain offer runs it now.
DELAYED_REASON='delayed'
RECHECK_PATHS_REASON='compile_path_recheck_requested'
YIELD_FILE='runtime-worker-yield.json'
# A yield request older than this is ignored even if its expiry says
# otherwise: a mover's whole attempt is bounded well below it.
YIELD_MAX_SECONDS=600
DROP_DETAIL_FILE='runtime-wake-drops.json'
DROP_DETAIL_MAX_ROWS=64
# Each wake's consecutive missing-target streak: first observation and count.
MISSING_FILE='runtime-wake-missing.json'
# Each wake's consecutive target_preparing streak and whether it was reported.
PREPARING_FILE='runtime-wake-preparing.json'
# Each compile wake's consecutive ``compile_progress`` passes (``COMPILE_PROGRESS_STREAK_CAP``).
PROGRESS_FILE='runtime-wake-progress.json'
TIMER_LOCK='runtime-wake-timer.lock'
# Rows this host left untouched for a newer host (``OTHER_HOST_REASONS``):
# revision, plugin version and the time this host looks at the row again.
DEFERRED_FILE='runtime-wake-deferred.json'
TIMER_CHUNK_SECONDS=15
TIMER_MIN_SLEEP_SECONDS=.5
TIMER_MAX_SECONDS=3600
BACKGROUND_BUNDLE=host_bundle.BundleIdentity(plugin_root())


def Coordinator(*args,**kwargs):
    from memvane.runtime.api import coordinator
    return coordinator(*args,**kwargs)


def default_root():
    from memvane.runtime.resource_coordination import default_root as root
    return root()


def yield_requested(root,*,now=None):
    """Whether a learning-state mover asked workers to step aside right now."""
    path=Path(root)/YIELD_FILE
    try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    except OSError:return False
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
                or info.st_mode&0o077 or info.st_size>512):return False
        with os.fdopen(os.dup(fd),'rb') as source:until=json.loads(source.read()).get('until')
    except (OSError,ValueError,AttributeError):return False
    finally:os.close(fd)
    now=time.time() if now is None else now
    return (type(until) in (int,float) and math.isfinite(until)
            and now<until<=now+YIELD_MAX_SECONDS)


def sample():
    from memvane.runtime.api import resource_report
    return resource_report(POLICY,detailed=True,admission=False)


@contextmanager
def foreground(namespace,*,coordinator=None):
    # Advertising demand does not acquire compute.lock or block QMD retrieval.
    with (coordinator or Coordinator()).inference(time.monotonic()+.1,namespace):yield


class WakeQueue:
    def __init__(self,root=None):
        from memvane.kernel.memvane_execution_guard import require_cached_plugin_for_live_write
        # Only a host-installed copy reads or writes the account's live queue.
        if root is None and not os.environ.get('MEMVANE_TEST_RUNTIME_ROOT'):
            require_cached_plugin_for_live_write()
        self.root=_private_state(Path(root) if root is not None else default_root())
        require_cached_plugin_for_live_write(self.root)
        self.path=self.root/'runtime-wakes.sqlite3'

    @contextmanager
    def connect(self):
        fd=os.open(self.path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            info=os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
                    or info.st_mode&0o077 or info.st_nlink!=1):raise ValueError('unsafe_runtime_queue')
        finally:os.close(fd)
        db=sqlite3.connect(self.path,timeout=.2);db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('CREATE TABLE IF NOT EXISTS wakes (id TEXT PRIMARY KEY,kind TEXT NOT NULL,target TEXT NOT NULL,revision INTEGER NOT NULL,status TEXT NOT NULL,due REAL NOT NULL,attempts INTEGER NOT NULL,reason TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS wake_meta (key TEXT PRIMARY KEY,value INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS wake_overflow (id TEXT PRIMARY KEY,kind TEXT NOT NULL,target TEXT NOT NULL,at REAL NOT NULL)')
            with db:yield db
        finally:db.close()

    def offer(self,kind,target,*,now=None,pull_due=False,delay=0):
        """'queued', 'retained' (capacity-deferred, promoted later) or 'dropped'.

        pull_due moves an existing row's backed-off due to now. Its attempt
        count and last reason stay as recorded.
        delay (0..MAX_OFFER_DELAY seconds) makes a new row due that much later
        and pushes the running row it re-offers (a handler's own wake) to at
        least then, marked ``DELAYED_REASON``; the ACK keeps that due and mark.
        A pending row keeps its due. A plain offer pulls a marked row to now;
        any other row keeps its due as before.
        """
        wake_policy.validate_wake(kind,target)
        if (type(delay) not in (int,float) or not 0<=delay<=MAX_OFFER_DELAY
                or (delay and pull_due)):raise ValueError('invalid_wake_delay')
        key=wake_policy.wake_key(kind,target)
        now=time.time() if now is None else now
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            exists=db.execute('SELECT 1 FROM wakes WHERE id=?',(key,)).fetchone()
            limit=wake_policy.capacity_limit(kind,MAX_WAKES)
            if exists or db.execute('SELECT COUNT(*) FROM wakes').fetchone()[0]<limit:
                _upsert(db,key,kind,target,now,pull_due=pull_due,delay=delay);return 'queued'
            retained=(db.execute('SELECT 1 FROM wake_overflow WHERE id=?',(key,)).fetchone() is not None
                      or db.execute('SELECT COUNT(*) FROM wake_overflow').fetchone()[0]<wake_policy.MAX_OVERFLOW)
            if retained:db.execute('INSERT INTO wake_overflow VALUES (?,?,?,?) ON CONFLICT(id) DO NOTHING',(key,kind,target,now))
            _atomic_json(self.root/'runtime-wake-overflow.json',{'status':'deferred_queue_capacity',
                'kind':kind,'key':key,'at':now,'limit':MAX_WAKES,'retained':retained})
            return 'retained' if retained else 'dropped'

    def pull_first(self,kind,target):
        """Make an existing pending row due at 0 (first within its kind class); never create one.

        Its attempt count and last reason stay as recorded. True when it moved.
        """
        wake_policy.validate_wake(kind,target)
        key=wake_policy.wake_key(kind,target)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return db.execute("UPDATE wakes SET due=0 WHERE id=? AND status='pending' AND due>0",
                              (key,)).rowcount==1

    def put(self,kind,target,*,now=None):
        key=wake_policy.wake_key(kind,target)
        return key if self.offer(kind,target,now=now)=='queued' else None

    def pending(self):
        with self.connect() as db:
            _drop_retired(db,self.root,time.time())
            _promote_overflow(db,time.time())
            return [dict(row) for row in db.execute('SELECT * FROM wakes ORDER BY due,id')]


def _next_revision(db):
    """Queue-unique, increasing revision; a re-created row never reuses one.

    Handlers may record the revision they served, so a later wake for the
    same (kind, target) must be distinguishable after the old row was ACKed.
    """
    row=db.execute("SELECT value FROM wake_meta WHERE key='revision'").fetchone()
    value=(row[0] if row else db.execute('SELECT COALESCE(MAX(revision),0) FROM wakes').fetchone()[0])+1
    db.execute("INSERT INTO wake_meta VALUES ('revision',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(value,))
    return value


def _upsert(db,key,kind,target,now,*,pull_due=False,delay=0):
    if pull_due:
        update=(",due=MIN(due,excluded.due),reason=CASE WHEN kind='laya-compile' AND status='running' "
                "THEN :path_recheck ELSE reason END")
    # Only the running row (the handler's own wake) is pushed and marked.
    elif delay:update=(",due=CASE WHEN status='running' THEN MAX(due,excluded.due) ELSE due END"
                       ",reason=CASE WHEN status='running' THEN excluded.reason ELSE reason END")
    # A plain offer runs a delayed row now; a backed-off row keeps its due.
    else:update=(",due=CASE WHEN reason=:delayed THEN MIN(due,excluded.due) ELSE due END"
                 ",reason=CASE WHEN reason=:delayed THEN NULL ELSE reason END")
    db.execute("INSERT INTO wakes VALUES (:id,:kind,:target,:revision,'pending',:due,0,:mark) "
               "ON CONFLICT(id) DO UPDATE SET revision=excluded.revision"+update,
               {'id':key,'kind':kind,'target':target,'revision':_next_revision(db),'due':now+delay,
                'mark':DELAYED_REASON if delay else None,'delayed':DELAYED_REASON,'path_recheck':RECHECK_PATHS_REASON})


def _plugin_version():
    from memvane.kernel.memvane_version import plugin_version
    try:return plugin_version()
    except (OSError,ValueError,KeyError,TypeError):return None


def _own_view(root,rows,now):
    """The rows as this host schedules them.

    A row this host left for a newer host (``DEFERRED_FILE``) counts as due
    only at its recheck time, while its revision is the one left and this
    host's version is not above the one that left it. The queue row itself
    keeps its due for every other host.
    """
    left=_read_map(root/DEFERRED_FILE)
    if not left:return rows
    from memvane.kernel.memvane_version import version_key
    mine=version_key(_plugin_version())
    view=[]
    for row in rows:
        entry=left.get(row['id'])
        if (mine is not None and isinstance(entry,dict) and entry.get('revision')==row['revision']
                and type(entry.get('until')) in (int,float) and math.isfinite(entry['until'])
                and now<entry['until'] and version_key(entry.get('version')) is not None
                and mine<=version_key(entry['version'])):
            row={**row,'due':max(row['due'],entry['until'])}
        view.append(row)
    return view


def _leave_for_other_host(db,root,row,step,now):
    """Put a claimed row back exactly as it was and record the skip apart.

    A skip that cannot be recorded (``DEFERRED_FILE`` not written, or this
    host's version unknown so ``_own_view`` could not honor it) moves the
    row's own due to the recheck time instead: this host never respawns a
    worker for the row in a tight loop, and a newer host waits until that due.
    """
    until=now+wake_policy.OTHER_HOST_RECHECK_SECS
    version=_plugin_version()
    # Checked: a lost skip record would let this host respawn workers for the row without pause.
    recorded=version is not None and _record_tail(root/DEFERRED_FILE,row['id'],{'at':now,'until':until,
        'revision':row['revision'],'version':version,'target':row['target'],
        'reason':step['reason']},limit=MAX_WAKES)
    if recorded:
        db.execute("UPDATE wakes SET status='pending' WHERE id=? AND status='running'",(row['id'],))
    else:
        db.execute("UPDATE wakes SET status='pending',due=MAX(due,?) WHERE id=? AND status='running'",
                   (until,row['id']))


def _drop_retired(db,root,now):
    """Drop rows of ``RETIRED_KINDS`` (queued by a pre-release build) with a recorded reason."""
    retired=tuple(sorted(wake_policy.RETIRED_KINDS));marks=','.join('?'*len(retired))
    for row in db.execute('SELECT * FROM wakes WHERE kind IN (%s)'%marks,retired).fetchall():
        db.execute('DELETE FROM wakes WHERE id=? AND revision=?',(row['id'],row['revision']))
        _record_drop(root,dict(row),{'drop':wake_policy.RETIRED_DROP_REASON,'count':0},None,now)
    if db.execute('SELECT 1 FROM wake_overflow WHERE kind IN (%s) LIMIT 1'%marks,retired).fetchone():
        db.execute('DELETE FROM wake_overflow WHERE kind IN (%s)'%marks,retired)


def _promote_overflow(db,now):
    """Move capacity-deferred wakes into free slots, oldest first."""
    for row in db.execute('SELECT id,kind,target FROM wake_overflow ORDER BY at,id').fetchall():
        if row['kind'] not in wake_policy.KINDS:
            continue
        exists=db.execute('SELECT 1 FROM wakes WHERE id=?',(row['id'],)).fetchone()
        if not exists and db.execute('SELECT COUNT(*) FROM wakes').fetchone()[0]>=wake_policy.capacity_limit(row['kind'],MAX_WAKES):
            continue
        _upsert(db,row['id'],row['kind'],row['target'],now)
        db.execute('DELETE FROM wake_overflow WHERE id=?',(row['id'],))


def drain(queue,*,execute,on_drop=None,on_stall=None,ready=None,clock=time.monotonic,wall=time.time,
          sleep=time.sleep,max_seconds=60,max_runs=8,lease_fd=None):
    if not 0<max_seconds<=60 or not 1<=max_runs<=8:raise ValueError('invalid_runtime_budget')
    fd=_lock(queue.root/'runtime-worker.lock') if lease_fd is None else lease_fd
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return {'status':'busy','runs':0}
        with queue.connect() as db:
            for kind in wake_policy.KINDS:
                db.execute("UPDATE wakes SET status='pending' WHERE status='running' AND kind=?",(kind,))
        controller=Coordinator(queue.root);deadline=clock()+max_seconds;runs=0
        def admitted(row):
            if not wake_policy.needs_compute_admission(row['kind']):
                return True
            try:report=sample()
            except (OSError,ValueError,TypeError,KeyError):report=None
            return controller.check(POLICY,report)['ready']
        injected_ready=ready
        while runs<max_runs and clock()<deadline:
            if _uninstalled():return {'status':'uninstalled','runs':runs}
            if not BACKGROUND_BUNDLE.intact() or not getattr(BACKGROUND_BUNDLE, 'preferred_background', lambda: True)():
                return {'status':'bundle_changed','runs':runs}
            rows=queue.pending()
            if not rows:return {'status':'drained','runs':runs}
            # A mover waits for this lease: never start another child for it.
            if yield_requested(queue.root):return {'status':'yielded','runs':runs}
            due=wake_policy.due_rows(_own_view(queue.root,rows,wall()),wall())
            # Only backed-off rows: release the lease now instead of sleeping
            # on it; a hook, a request or the runtime monitor wakes a worker
            # again once one is due.
            if not due:return {'status':'pending','runs':runs}
            row=wake_policy.next_row(due)
            try:can_run=(injected_ready() if injected_ready is not None else admitted(row))
            except (OSError,ValueError,TypeError,KeyError,ResourceDeferred):can_run=False
            if not can_run:
                sleep(wake_policy.idle_wait(deadline-clock()));continue
            with queue.connect() as db:
                changed=db.execute("UPDATE wakes SET status='running' WHERE id=? AND revision=? AND status='pending'",(row['id'],row['revision'])).rowcount
            if not changed:continue
            # A delegated Laya child retains this exact UID lease if its
            # dispatcher dies, then closes it on completion. Other handlers
            # and the persistent row schema remain unchanged.
            served={**row,'leaseFd':fd} if row['kind'] in ('laya-sync','laya-compile') else row
            try:done=execute(served);error=None
            except Exception as exc:done=False;error=exc
            runs+=1
            missing=isinstance(error,wake_policy.TargetMissing)
            streak=_observe_missing(queue.root,row,wall()) if missing else None
            preparing=(isinstance(error,wake_policy.DispatchFailure)
                       and error.code in wake_policy.UNCOUNTED_DISPATCH_REASONS)
            waiting=_observe_preparing(queue.root,row,wall()) if preparing else None
            progressing=wake_policy.compile_progress(row['kind'],error)
            passes=_observe_progress(queue.root,row,wall(),getattr(error,'backlog',None)) if progressing else None
            with queue.connect() as db:
                step=wake_policy.settle(row['attempts'],done=done,error=error,now=wall(),kind=row['kind'],
                                        missing=streak,preparing=waiting and waiting[:2],
                                        reported=bool(waiting and waiting[2]),progress=passes)
                if step.get('leave'):
                    _leave_for_other_host(db,queue.root,row,step,wall());continue
                if step.get('drop'):_record_drop(queue.root,row,step,error,wall(),on_drop=on_drop)
                if not missing or step['ack']:_clear_missing(queue.root,row['id'])
                if not preparing or step['ack']:_clear_missing(queue.root,row['id'],PREPARING_FILE)
                # An uncounted outcome in between (owner busy, target preparing) is no verdict on the backlog: the streak stays.
                if step['ack'] or (not progressing and step['count']):_clear_missing(queue.root,row['id'],PROGRESS_FILE)
                if step.get('stalled'):_record_stall(queue.root,row,waiting,step,wall(),on_stall=on_stall)
                if step['ack']:
                    # Revision-scoped ACK: a wake re-put while running survives, re-pended.
                    db.execute('DELETE FROM wakes WHERE id=? AND revision=?',(row['id'],row['revision']))
                    # The surviving newer revision starts a fresh retry history;
                    # a delayed re-offer keeps its later due and its mark.
                    db.execute("UPDATE wakes SET status='pending',due=MAX(due,:due),attempts=0,"
                               "reason=CASE WHEN reason=:delayed AND due>:due THEN reason ELSE NULL END WHERE id=:id",
                               {'due':step['due'],'delayed':DELAYED_REASON,'id':row['id']})
                else:
                    paths_wait = getattr(error,'detail',None)=='deferred:deferred:compile_paths_unavailable'
                    # Rule 1: a manual request arriving during the path check still owns its immediate wake.
                    db.execute("UPDATE wakes SET status='pending',due=CASE WHEN :paths_wait AND revision!=:revision "
                               "AND reason=:path_recheck THEN MIN(due,:due) ELSE :due END,"
                               "attempts=attempts+:count,reason=:reason WHERE id=:id",
                               dict(step,id=row['id'],revision=row['revision'],paths_wait=paths_wait,
                                    path_recheck=RECHECK_PATHS_REASON))
                    _record_failure_detail(queue.root,row,error,wall())
        return {'status':'pending' if queue.pending() else 'drained','runs':runs}
    finally:os.close(fd)


FAILURE_DETAIL_FILE='runtime-wake-failures.json'
FAILURE_DETAIL_MAX_ROWS=32
FAILURE_DETAIL_MAX_BYTES=4096


def _record_failure_detail(root,row,error,now):
    """Keep a bounded private tail of the last child diagnostics per wake.

    Only the dispatch lease owner writes it, beside the queue. The ledger
    reason column keeps its fixed shape; this file is diagnostics only.
    """
    detail=getattr(error,'detail',None)
    if not isinstance(detail,str) or not detail:return
    _record_tail(root/FAILURE_DETAIL_FILE,row['id'],{'kind':row['kind'],'target':row['target'],'at':now,
        'reason':wake_policy.failure_reason(error),
        'detail':detail.encode('utf-8','replace')[-FAILURE_DETAIL_MAX_BYTES:].decode('utf-8','replace')})


def _record_drop(root,row,step,error,now,*,on_drop=None):
    """Record one dropped wake (``wake.drop``) beside the queue and, when the
    project is still routed, in its install event log."""
    reason=step['drop']
    _record_tail(root/DROP_DETAIL_FILE,row['id'],{'event':'wake.drop','kind':row['kind'],
        'target':row['target'],'at':now,'reason':reason,'attempts':row['attempts']+step['count'],
        'lastFailure':wake_policy.failure_reason(error) if error is not None else None},
        limit=DROP_DETAIL_MAX_ROWS)
    if on_drop is not None and row['kind'] in wake_policy.RETRY_CAPS:
        try:
            on_drop(row['kind'],row['target'],reason=reason,attempts=row['attempts']+step['count'])
        except Exception:
            pass


def _observe_missing(root,row,now,name=MISSING_FILE):
    """(first observation, observations) of this wake's streak in ``name``, this one included."""
    entry=_read_map(root/name).get(row['id'])
    first,seen=now,1
    if (isinstance(entry,dict) and entry.get('target')==row['target']
            and type(entry.get('at')) in (int,float) and math.isfinite(entry['at'])
            and entry['at']<=now and type(entry.get('seen')) is int and entry['seen']>=1):
        first,seen=entry['at'],entry['seen']+1
    _record_tail(root/name,row['id'],{'at':first,'seen':seen,'target':row['target']},
                 limit=MAX_WAKES)
    return first,seen


def _observe_progress(root,row,now,backlog):
    """Consecutive ``compile_progress`` passes of this wake that did not lower its backlog floor.

    ``backlog`` is what the pass left to work off (None from a worker that
    does not report it: every such pass counts). A pass that leaves less than
    any pass of the streak before it sets the floor and starts the count
    over, so a backlog that keeps shrinking never reaches the cap, whatever
    its size; one that is worked off and put back does.
    """
    entry=_read_map(root/PROGRESS_FILE).get(row['id'])
    first,seen,floor=now,0,None
    if (isinstance(entry,dict) and entry.get('target')==row['target']
            and type(entry.get('at')) in (int,float) and math.isfinite(entry['at'])
            and entry['at']<=now and type(entry.get('seen')) is int and entry['seen']>=0):
        first,seen=entry['at'],entry['seen']
        floor=entry['floor'] if type(entry.get('floor')) is int and entry['floor']>=0 else None
    known=type(backlog) is int and backlog>=0
    if known and (floor is None or backlog<floor):seen,floor=0,backlog
    else:seen+=1
    _record_tail(root/PROGRESS_FILE,row['id'],{'at':first,'seen':seen,'target':row['target'],
                 **({'floor':floor} if floor is not None else {})},limit=MAX_WAKES)
    return seen


def _observe_preparing(root,row,now):
    """(first observation, observations, reported) of this wake's preparing streak."""
    entry=_read_map(root/PREPARING_FILE).get(row['id'])
    first,seen,reported=now,1,False
    if (isinstance(entry,dict) and entry.get('target')==row['target']
            and type(entry.get('at')) in (int,float) and math.isfinite(entry['at'])
            and entry['at']<=now and type(entry.get('seen')) is int and entry['seen']>=1):
        first,seen,reported=entry['at'],entry['seen']+1,entry.get('reported') is True
    _record_tail(root/PREPARING_FILE,row['id'],{'at':first,'seen':seen,'target':row['target'],
                 'reported':reported},limit=MAX_WAKES)
    return first,seen,reported


def _record_stall(root,row,waiting,step,now,*,on_stall=None):
    """Report one preparing streak that outlived ``PREPARING_STALL_SECS``, once."""
    first,seen,_reported=waiting
    _record_tail(root/PREPARING_FILE,row['id'],{'at':first,'seen':seen,'target':row['target'],
                 'reported':True},limit=MAX_WAKES)
    if on_stall is not None and row['kind'] in ('laya-sync','laya-compile'):
        try:
            on_stall(row['kind'],row['target'],since=first,observations=seen,
                        retry_in=round(step['due']-now))
        except Exception:
            pass


def _clear_missing(root,key,name=MISSING_FILE):
    path=root/name
    if not path.exists():return
    rows=_read_map(path)
    if key in rows:
        rows.pop(key)
        try:_atomic_json(path,rows)
        except (OSError,ValueError,TypeError):pass


def _read_map(path):
    """A private JSON object written by ``_record_tail``; {} when absent or unsafe."""
    try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    except OSError:return {}
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
                or info.st_mode&0o077 or info.st_size>1<<20):return {}
        with os.fdopen(os.dup(fd),'rb') as source:
            try:rows=json.loads(source.read())
            except ValueError:return {}
    except OSError:return {}
    finally:os.close(fd)
    return rows if isinstance(rows,dict) else {}


def _record_tail(path,key,entry,*,limit=FAILURE_DETAIL_MAX_ROWS):
    """Bounded private JSON map, newest ``limit`` entries kept; False when not written."""
    try:
        rows=_read_map(path)
        rows[key]=entry
        keep=sorted(rows.items(),key=lambda item:item[1].get('at',0) if isinstance(item[1],dict) else 0)
        _atomic_json(path,dict(keep[-limit:]))
    except (OSError,ValueError,TypeError):
        return False
    return True


def _wake(queue=None, *, background=False):
    """'spawned', 'busy' (another owner holds the lease), 'idle' or 'yield'."""
    queue=WakeQueue() if queue is None else queue
    if not queue.path.exists():return 'idle'
    rows=queue.pending()
    rows=[row for row in rows if row['kind'] in wake_policy.KINDS]
    if not rows:return 'idle'
    # Process inspection and signalling are owned by detached workers/timers;
    # hook invocations only enqueue and contend for the existing leases.
    retired = (host_bundle.retire_old_helpers(queue.root, BACKGROUND_BUNDLE, background=True)
               if background else 0)
    # Backed-off rows alone never start a worker that would only wait: the
    # lease-free timer runs them once they are due.
    if not wake_policy.any_due(_own_view(queue.root,rows,time.time()),time.time()):
        if retired:
            if _arm_timer(queue, background=background):return 'idle'
            # The old timer can take time to release its lease. Reuse the
            # existing detached handoff contender to rearm off the hook.
            return 'idle' if _handoff(background=background) else 'unavailable'
        return 'idle' if _timer_available(queue, background=background) else 'unavailable'
    if yield_requested(queue.root):
        return 'yield' if _timer_available(queue, background=background) else 'unavailable'
    fd=_lock(queue.root/'runtime-worker.lock')
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return 'busy'
        try:argv=entry_argv('runtime-work','worker',str(fd), background=background)
        except ValueError:return 'unavailable'
        try:
            subprocess.Popen(argv, stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                close_fds=True,pass_fds=(fd,),start_new_session=True)
        except OSError:return 'unavailable'
        return 'spawned'
    finally:os.close(fd)


def wake(queue=None, *, background=False):
    """Pass the dispatch lease across spawn, avoiding one child per session."""
    return _wake(queue, background=background)=='spawned'


def _arm_timer(queue, *, background=False):
    """Start the one per-user timer unless it already runs; True when started."""
    try:
        fd=_lock(queue.root/TIMER_LOCK)
    except (OSError,ValueError):
        return False
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return False
        subprocess.Popen(entry_argv('runtime-work','timer',str(fd), background=background),
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            close_fds=True,pass_fds=(fd,),start_new_session=True)
        return True
    except (OSError,ValueError):
        return False
    finally:os.close(fd)


def _timer_available(queue, *, background=False):
    if _arm_timer(queue, background=background):return True
    fd=_lock(queue.root/TIMER_LOCK)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return True  # another timer owns the lease
        return False
    finally:os.close(fd)


def _uninstalled():
    """Whether every host dropped MemVane (after the grace); an identity without the check never says so."""
    return getattr(BACKGROUND_BUNDLE,'uninstalled',lambda:False)() is True


def _after_timer(queue,outcome):
    """Re-check after the timer released its lock.

    A worker that backed off a row while the timer was deciding to exit could
    not arm a successor (the lock was still held); reading the queue again
    after the release closes that window. A moved root ('gone') is left to
    the next hook.
    """
    if outcome in ('gone','uninstalled'):return
    for _attempt in range(40):
        try:result=_wake(queue, background=True)
        except (OSError,ValueError,sqlite3.Error):return
        if result!='unavailable':return
        time.sleep(TIMER_CHUNK_SECONDS)


def timer(queue,*,wake_once=None,wall=time.time,clock=time.monotonic,sleep=time.sleep,
          max_seconds=TIMER_MAX_SECONDS):
    """Wake a worker whenever a row falls due; hold no worker lease meanwhile.

    The caller holds ``runtime-wake-timer.lock``. Returns 'empty' once the
    queue has no row, 'expired' at ``max_seconds`` (the caller arms a
    successor), 'gone' when the queue cannot be read (a moved root) or
    'uninstalled' when no host has MemVane enabled (no successor is armed).
    """
    wake_once=wake_once or (lambda item: _wake(item, background=True))
    deadline=clock()+max_seconds
    while True:
        try:rows=queue.pending()
        except (OSError,ValueError,sqlite3.Error):return 'gone'
        rows=[row for row in rows if row['kind'] in wake_policy.KINDS]
        if not rows:return 'empty'
        if clock()>=deadline:return 'expired'
        # No host has MemVane enabled any more: the rows stay queued and no process waits on them.
        if _uninstalled():return 'uninstalled'
        if not BACKGROUND_BUNDLE.intact() or not getattr(BACKGROUND_BUNDLE, 'preferred_background', lambda: True)():
            # Keep the lease until the host finishes installing a successor;
            # otherwise no process remains to wake the durable queue.
            if host_bundle.background_installed() is not None:return 'bundle_changed'
            sleep(TIMER_CHUNK_SECONDS)
            continue
        if clock()>=deadline:return 'expired'
        now=wall();earliest=min(row['due'] for row in _own_view(queue.root,rows,now))
        if earliest<=now:
            try:wake_once(queue)
            except (OSError,ValueError,sqlite3.Error):return 'gone'
            # A spawned or running worker settles what is due; look again
            # after one chunk for what its backoff leaves.
            delay=TIMER_CHUNK_SECONDS
        else:
            delay=min(earliest-now,TIMER_CHUNK_SECONDS)
        sleep(max(TIMER_MIN_SLEEP_SECONDS,min(delay,deadline-clock())))


def _handoff(*, background=False):
    """One bounded contender lets a new bundle take over an old UID worker.

    The old worker may self-rewake while a selected project uses newer code.
    The separate handoff lock limits contenders without touching its lease or
    changing the common queue. Only an explicit new Laya request starts this.
    """
    queue=WakeQueue()
    if yield_requested(queue.root):return False
    fd=_lock(queue.root/'runtime-worker-handoff.lock')
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return False
        try:argv=entry_argv('runtime-work','handoff',str(fd), background=background)
        except ValueError:return False
        subprocess.Popen(argv,
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            close_fds=True,pass_fds=(fd,),start_new_session=True)
        return True
    finally:os.close(fd)


def _handoff_worker(queue,handoff_fd,*,execute,on_drop=None,on_stall=None):
    """Wait as the one handoff contender, then drain as an ordinary worker.

    The handoff lock only limits waiting contenders to one; it is released as
    soon as the lease is held, so a learning-state mover waiting for it is not
    held for this worker's drain.
    """
    lease_path=queue.root/'runtime-worker.lock'
    lease=_lock(lease_path)
    try:
        def expired(_signum,_frame):
            raise TimeoutError('runtime_handoff_expired')
        prior=signal.signal(signal.SIGALRM,expired)
        try:
            signal.setitimer(signal.ITIMER_REAL,HANDOFF_SECONDS)
            try:fcntl.flock(lease,fcntl.LOCK_EX)
            except TimeoutError:return
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,prior)
        os.close(handoff_fd);handoff_fd=None
        # A queued kernel waiter gets the old owner's released lease before
        # that owner can self-rewake. drain preserves the shared revision ACK.
        _drain_and_rewake(queue,lease,execute=execute,on_drop=on_drop,on_stall=on_stall)
    finally:
        if lease is not None:
            try:os.close(lease)
            except OSError:pass
        if handoff_fd is not None:os.close(handoff_fd)


def request(kind,target='',*,start=True,pull_due=False,delay=0):
    # Fixture runs must never create runtime files/children in the real UID home.
    if os.environ.get('QMD_SETUP_GUARD_FIXTURE')=='1' or os.environ.get('QMD_SANDBOX'):return
    offered=(WakeQueue().offer(kind,target,pull_due=pull_due) if pull_due
             else WakeQueue().offer(kind,target,delay=delay) if delay else WakeQueue().offer(kind,target))
    if start and os.environ.get('QMD_RUNTIME_DISPATCH')!='1':
        # Contend only for a lease another worker holds; a not-yet-due row
        # or a mover's yield request needs no waiting contender.
        if _wake()=='busy' and kind in ('laya-sync','laya-compile') and offered=='queued':
            _handoff()
    # A retained wake is durable and promoted when a slot frees; only a
    # dropped one needs the caller's own request file and the next hook.
    return {'status':{'queued':'queued','retained':'deferred_queue_capacity_retained',
                      'dropped':'deferred_queue_capacity'}[offered]}


def _drain_and_rewake(queue,fd,*,execute,on_drop=None,on_stall=None):
    """Keep a pending durable wake live after this bounded owner exits.

    drain closes its passed lease before returning. The successor is spawned
    only if a row is due and the same kernel lock can be acquired;
    another owner or a concurrent request can win safely. Checking even after
    a drained result closes the enqueue-versus-last-read race.
    """
    try:return drain(queue,lease_fd=fd,execute=execute,on_drop=on_drop,on_stall=on_stall)
    finally:
        if _uninstalled():pass  # Nothing is left to run a successor from.
        elif not BACKGROUND_BUNDLE.intact():
            # The worker lease is already closed; retry an unavailable host.
            _after_timer(queue,'bundle_changed')
        else:
            wake(background=True)


def hook_wake():
    if os.environ.get('QMD_SANDBOX') or os.environ.get('QMD_SETUP_GUARD_FIXTURE')=='1':return
    wake()


SNAPSHOT_FILES={'failures':FAILURE_DETAIL_FILE,'drops':DROP_DETAIL_FILE,'overflow':'runtime-wake-overflow.json',
                'preparing':PREPARING_FILE,'deferred':DEFERRED_FILE}


def snapshot_readonly(root=None):
    """Wake tables and diagnostics files; ``status`` read/absent/fixture_blocked/unsafe_root/unreadable.

    Unlike ``WakeQueue``: no mkdir (``service_root(create=False)``), no write (``PRAGMA query_only``), no
    lease, no drop or promotion, no raise. A fixture run reads only its test root or a platform-temp root."""
    import pwd
    from memvane.kernel.errors import _query_only_uri
    from memvane.kernel.memvane_paths import state_base
    from memvane.runtime.runtime_lease import in_platform_temp
    from memvane.runtime.service_state import TEST_ROOT_ENV,service_root
    out={'status':'absent','root':None,'at':time.time(),'wakes':[],'overflowRows':[],'meta':{},**{k:{} for k in SNAPSHOT_FILES}}
    fixture,test=os.environ.get('QMD_SETUP_GUARD_FIXTURE')=='1',os.environ.get(TEST_ROOT_ENV)
    if (root is not None and not os.path.isabs(root)) or (fixture and not (in_platform_temp(root) if root else test)):
        return dict(out,status='fixture_blocked' if fixture else 'unsafe_root')
    candidate=(Path(root) if root is not None else Path(os.path.realpath(test))/'laya-inference' if test
               else state_base(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())/'wake')
    try:
        if not os.path.lexists(candidate):return out  # Not created yet: nothing is queued.
        found=_private_state(Path(root)) if root is not None else service_root(create=False)
        path=found/'runtime-wakes.sqlite3';info=os.lstat(path) if os.path.lexists(path) else None
        out.update(status='read' if info else 'absent',root=str(found))
        if info:
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077 or info.st_nlink!=1:raise ValueError('unsafe_runtime_queue')
            with closing(sqlite3.connect(_query_only_uri(path),uri=True,timeout=.2)) as db:
                db.execute('PRAGMA query_only=ON');db.row_factory=sqlite3.Row
                tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for key,table,order in (('wakes','wakes','due,id'),('overflowRows','wake_overflow','at,id')):
                    if table in tables:out[key]=[dict(r) for r in db.execute(f'SELECT * FROM {table} ORDER BY {order} LIMIT ?',(MAX_WAKES*4,))]
                if 'wake_meta' in tables:out['meta']={r[0]:r[1] for r in db.execute('SELECT key,value FROM wake_meta')}
        for key,name in SNAPSHOT_FILES.items():out[key]=_read_map(found/name)
    except Exception as exc:  # A diagnostic read: the answer names the failure and nothing else.
        out.update(status='unsafe_root' if 'unsafe' in str(exc) else 'unreadable',root=None,error=type(exc).__name__)
    return out


def main(argv, *, execute, on_drop=None, on_stall=None):
    if argv==['wake']:hook_wake();return 0
    if argv[:1]==['snapshot-readonly'] and len(argv) in (1,2):
        execute(snapshot_readonly(argv[1] if len(argv)==2 else None));return 0
    if argv[:1]==['worker'] and len(argv)==2:
        queue=WakeQueue();fd=int(argv[1]);info=os.fstat(fd);expected=(queue.root/'runtime-worker.lock').stat()
        if (info.st_dev,info.st_ino)!=(expected.st_dev,expected.st_ino):raise ValueError('runtime_lease_changed')
        _drain_and_rewake(queue,fd,execute=execute,on_drop=on_drop,on_stall=on_stall);return 0
    if argv[:1]==['timer'] and len(argv)==2:
        queue=WakeQueue();fd=int(argv[1]);info=os.fstat(fd)
        expected=(queue.root/TIMER_LOCK).stat()
        if (info.st_dev,info.st_ino)!=(expected.st_dev,expected.st_ino):raise ValueError('runtime_timer_lease_changed')
        try:outcome=timer(queue)
        finally:os.close(fd)
        _after_timer(queue,outcome)
        return 0
    if argv[:1]==['handoff'] and len(argv)==2:
        queue=WakeQueue();fd=int(argv[1]);info=os.fstat(fd)
        expected=(queue.root/'runtime-worker-handoff.lock').stat()
        if (info.st_dev,info.st_ino)!=(expected.st_dev,expected.st_ino):
            raise ValueError('runtime_handoff_lease_changed')
        _handoff_worker(queue,fd,execute=execute,on_drop=on_drop,on_stall=on_stall);return 0
    return 2
