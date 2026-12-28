#!/usr/bin/env python3
"""User-wide development lease, sampled tree budgets, private checkpoints.

Ordinary tests share heavy.lock and take one of TEST_SLOTS slot locks; every
other job, the full suite (--exclusive) and calibration hold heavy.lock alone.

This is a cooperative sampled guard, not an OS containment boundary. A process
that forks, detaches and exits between samples can escape ancestry observation.
Never use it as permission to start models or to bypass a sandbox denial.
"""
import argparse
from collections import deque
from contextlib import AbstractContextManager
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import pwd
import re
import secrets
import selectors
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

_REAL_SLEEP=time.sleep

sys.path[0:0]=[str(Path(__file__).resolve().parents[1]),str(Path(__file__).resolve().parents[1]/'memvane'/'learning')]
from memvane.runtime.runtime_cpu import MAX_CPU_FRACTION,environment as cpu_environment
from memvane.runtime.runtime_lease import in_platform_temp,trusted_temp_dir


def usable_test_runtime_root(raw):
    """An inherited MEMVANE_TEST_RUNTIME_ROOT a test run may keep."""
    if not raw or not os.path.isabs(raw) or not in_platform_temp(raw):return False
    try:info=os.lstat(raw)
    except OSError:return False
    return (stat.S_ISDIR(info.st_mode) and info.st_uid==os.getuid()
            and not stat.S_IMODE(info.st_mode)&0o077)


PROBE_DEADLINE=None
# One slow ps or memory_pressure under load is not a lost monitor: a run stops
# only after this many observations in a row fail.
MONITOR_FAILURE_LIMIT=3
MONITOR_REASONS=('monitor_unavailable','process_monitor_unavailable')
# Stopping an owned tree: signals, then waiting until it is gone.
CLEANUP_SECONDS=30
CLEANUP_POLLS=100
# A refused or stopped run exits 75 (EX_TEMPFAIL): the slot, pressure or a stop
# request may differ next time. A run stopped by its own time limit exits 124,
# as coreutils timeout does: retrying with the same limit stops the same way.
EXIT_STOPPED=75
EXIT_TIME_LIMIT=124


def stop_code(reason):return EXIT_TIME_LIMIT if reason=='wall_time_budget' else EXIT_STOPPED


def emit_result(record):
    """Print the guard's one result record, marked so callers can find it.

    It starts its own line even after a partial line of child output on the
    shared stdout. ``guardResult`` is reserved for the guard: callers take the
    last line that carries it, which holds only for trusted commands that never
    print it; the run's ``record`` file is the stronger evidence.
    """
    print('\n'+json.dumps({**record,'guardResult':1},sort_keys=True),flush=True)

class GuardError(Exception):pass


class Policy:
    # Initial conservative proposals, not measured safe limits for this Mac.
    resource_limits=True
    min_available_percent=20
    max_tree_rss_fraction=.15
    max_tree_cpu_fraction=MAX_CPU_FRACTION
    max_swap_growth_fraction=.10
    max_load_per_cpu=.75
    max_processes=32


def private_dir(root):
    root=Path(root)
    if any(p.is_symlink() and p not in (Path('/tmp'),Path('/var')) for p in (root,*root.parents)):
        raise GuardError('unsafe_guard_directory')
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    info=root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise GuardError('unsafe_guard_directory')
    return root


TEST_SLOTS=3
MAX_TEST_CONCURRENCY=3
WARNING_FULL_AVAILABLE_PERCENT=35
MODULE_SLOT_SOCKET_ENV='MEMVANE_MODULE_SLOT_SOCKET'
MODULE_SLOT_BUDGET_ENV='MEMVANE_MODULE_SLOT_BUDGET'


class ModuleSlotBroker:
    """Global shared module-slot lease over a private AF_UNIX stream socket.

    One client connection equals one slot lease. A connected client receives
    ``GRANT\\n`` once a slot is free and holds that slot until it sends an
    explicit ``RELEASE\\n`` (after Python exit, descendant verification and
    fixture HOME cleanup) or ``CANCEL\\n`` (pre-spawn abort race), receiving
    ``ACK\\n`` before the broker grants the slot to a waiter.

    An unacknowledged disconnect (e.g. SIGKILL/EOF of a holder), an explicit
    ``FAULT <reason>\\n`` from a holder (pipe-held descendant, cleanup/syscall
    error), a protocol error, or a broker loop failure permanently faults the
    broker: no further grants are issued, all active/waiting clients are
    notified with ``FAULT <reason>\\n`` and closed, and ``fault_event`` wakes
    the guard to stop and settle the exact ``OwnedTree``.
    Runs in one daemon thread inside the guard process (zero extra child PIDs).
    """

    def __init__(self,budget,*,base_dir=None):
        self.budget=max(1,min(MAX_TEST_CONCURRENCY,int(budget)))
        self._dir=os.path.realpath(tempfile.mkdtemp(prefix='mvslot-',dir=base_dir or trusted_temp_dir()))
        os.chmod(self._dir,0o700)
        self.socket_path=os.path.join(self._dir,'s.sock')
        self._server=None;self._wake_r=None;self._wake_w=None;self._sel=None
        self._holders=set();self._waiters=deque();self._buffers={}
        self._lock=threading.Lock()
        self.peak_active=0;self.total_grants=0
        self._faulted=False;self.fault_reason=None
        self.fault_event=threading.Event()
        self._closed=False
        try:
            self._server=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            self._server.bind(self.socket_path)
            os.chmod(self.socket_path,0o600)
            self._server.listen(64)
            self._server.setblocking(False)
            self._wake_r,self._wake_w=socket.socketpair()
            self._wake_r.setblocking(False);self._wake_w.setblocking(False)
            self._sel=selectors.DefaultSelector()
            self._sel.register(self._server,selectors.EVENT_READ,'accept')
            self._sel.register(self._wake_r,selectors.EVENT_READ,'wake')
        except BaseException:
            self._cleanup_resources()
            raise
        self._thread=threading.Thread(target=self._serve,name='memvane-module-slots',daemon=True)
        self._thread.start()

    def fault(self):
        with self._lock:
            return self.fault_reason

    def wait_fault(self,timeout):
        return self.fault_event.wait(timeout=max(0.0,float(timeout)))

    def active_count(self):
        with self._lock:
            return len(self._holders)

    def waiting_count(self):
        with self._lock:
            return len(self._waiters)

    def _drop(self,conn):
        if self._sel is not None:
            try:self._sel.unregister(conn)
            except Exception:pass
        try:conn.close()
        except OSError:pass
        with self._lock:
            self._holders.discard(conn)
            try:self._waiters.remove(conn)
            except ValueError:pass
        self._buffers.pop(conn,None)

    def _send_and_drop(self,conn,payload):
        try:conn.sendall(payload)
        except OSError:pass
        self._drop(conn)

    def _trigger_fault(self,reason):
        with self._lock:
            if self._faulted:return
            self._faulted=True
            self.fault_reason=reason
            targets=list(self._holders)+list(self._waiters)
        payload=f'FAULT {reason}\n'.encode('ascii','replace')
        for conn in targets:
            self._send_and_drop(conn,payload)
        self.fault_event.set()

    def _grant_waiting(self):
        if self._faulted or self._closed:return
        while len(self._holders)<self.budget and self._waiters:
            conn=self._waiters.popleft()
            try:
                conn.sendall(b'GRANT\n')
            except OSError:
                self._drop(conn)
                continue
            with self._lock:
                self._holders.add(conn)
                self.total_grants+=1
                if len(self._holders)>self.peak_active:self.peak_active=len(self._holders)

    def _close_listener(self):
        with self._lock:
            server=self._server
            self._server=None
        if server is not None:
            if self._sel is not None:
                try:self._sel.unregister(server)
                except Exception:pass
            try:server.close()
            except OSError:pass

    def _accept(self):
        while True:
            try:conn,_=self._server.accept()
            except BlockingIOError:break
            except OSError as exc:
                if self._closed:return
                if exc.errno in (errno.EAGAIN,errno.EWOULDBLOCK):break
                raise
            conn.setblocking(False)
            if self._faulted:
                try:conn.sendall(f'FAULT {self.fault_reason}\n'.encode('ascii','replace'))
                except OSError:pass
                try:conn.close()
                except OSError:pass
                continue
            try:self._sel.register(conn,selectors.EVENT_READ,'client')
            except Exception:
                try:conn.close()
                except OSError:pass
                if not self._closed:raise
                return
            with self._lock:
                self._waiters.append(conn)
            self._buffers[conn]=b''
        self._grant_waiting()

    def _handle_client(self,conn):
        if self._closed:return
        with self._lock:
            is_holder=conn in self._holders
            is_waiter=conn in self._waiters
        if not is_holder and not is_waiter:return
        try:data=conn.recv(64)
        except BlockingIOError:return
        except OSError:data=b''
        if not data:
            self._drop(conn)
            if is_holder:
                self._trigger_fault('slot_holder_lost')
            return
        buf=self._buffers.get(conn,b'')+data
        if len(buf)>256:
            self._drop(conn)
            self._trigger_fault('slot_protocol_error')
            return
        if b'\n' not in buf:
            self._buffers[conn]=buf
            return
        line_bytes,rest=buf.split(b'\n',1)
        self._buffers[conn]=rest
        line=line_bytes.rstrip(b'\r')
        if line in (b'RELEASE',b'CANCEL'):
            if self._faulted:
                self._send_and_drop(conn,f'FAULT {self.fault_reason}\n'.encode('ascii','replace'))
                return
            self._send_and_drop(conn,b'ACK\n')
            self._grant_waiting()
            return
        if line==b'FAULT' or line.startswith(b'FAULT '):
            detail=line[5:].strip().decode('ascii','replace')
            safe=re.sub(r'[^A-Za-z0-9_.:-]','_',detail)[:80] if detail else ''
            reason=f'slot_holder_fault:{safe}' if safe else 'slot_holder_fault'
            self._send_and_drop(conn,f'FAULT {reason}\n'.encode('ascii','replace'))
            self._trigger_fault(reason)
            return
        self._drop(conn)
        self._trigger_fault('slot_protocol_error')

    def _serve(self):
        try:
            while not self._closed:
                try:events=self._sel.select(timeout=1.0)
                except (OSError,ValueError):
                    if not self._closed:
                        self._trigger_fault('slot_broker_error')
                    return
                for key,_ in events:
                    if key.data=='wake':
                        try:self._wake_r.recv(64)
                        except OSError:pass
                        if self._closed:return
                    elif key.data=='accept':
                        self._accept()
                    else:
                        self._handle_client(key.fileobj)
        except BaseException:
            if not self._closed:
                self._trigger_fault('slot_broker_error')
        finally:
            if not self._closed and not self._faulted:
                self._trigger_fault('slot_broker_stopped')
            if not self._closed:
                self._close_listener()

    def _cleanup_resources(self):
        with self._lock:
            targets=list(self._holders)+list(self._waiters)
            self._holders.clear();self._waiters.clear()
        self._buffers.clear()
        for conn in targets:
            try:conn.close()
            except OSError:pass
        if self._sel is not None:
            try:self._sel.close()
            except Exception:pass
            self._sel=None
        for sock in (self._server,self._wake_r,self._wake_w):
            if sock is not None:
                try:sock.close()
                except OSError:pass
        self._server=self._wake_r=self._wake_w=None
        try:
            if os.path.exists(self.socket_path):os.unlink(self.socket_path)
        except OSError:pass
        try:os.rmdir(self._dir)
        except OSError:pass

    def close(self):
        if self._closed:return
        self._closed=True
        if self._wake_w is not None:
            try:self._wake_w.send(b'x')
            except OSError:pass
        thread=getattr(self,'_thread',None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._cleanup_resources()


class Lease(AbstractContextManager):
    """Same UID/path for tests, backup and hashing across all worktrees.

    Exclusive: LOCK_EX on heavy.lock, as every older checkout does. Shared:
    LOCK_SH on heavy.lock plus LOCK_EX on one test-slot-N.lock, so up to
    TEST_SLOTS ordinary tests run together and never beside exclusive work.
    """
    def __init__(self,root,shared=False,errors=None):
        # ``errors`` collects release failures instead of raising them, so a
        # run's one result can report them.
        self.root=Path(root);self.shared=shared;self.fds=[];self.slot=None;self.errors=errors
    @property
    def fd(self):return self.fds[0] if self.fds else None
    def _lock(self,name,mode):
        fd=os.open(self.root/name,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        self.fds.append(fd)
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o077:
            raise GuardError('unsafe_guard_lock')
        try:fcntl.flock(fd,mode|fcntl.LOCK_NB)
        except BlockingIOError:
            self.fds.pop();os.close(fd);return False
        return True
    def __enter__(self):
        private_dir(self.root)
        try:
            if not self._lock('heavy.lock',fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX):
                raise GuardError('development_job_busy')
            if self.shared:
                self.slot=next((i for i in range(TEST_SLOTS)
                                if self._lock(f'test-slot-{i}.lock',fcntl.LOCK_EX)),None)
                if self.slot is None:raise GuardError('development_job_busy')
        except GuardError:
            self.__exit__(None,None,None);raise
        except OSError as exc:
            self.__exit__(None,None,None);raise GuardError('unsafe_guard_lock') from exc
        except BaseException:
            self.__exit__(None,None,None);raise
        return self
    def _release(self,fd):os.close(fd)
    def __exit__(self,*_):
        failed=None
        while self.fds:
            try:self._release(self.fds.pop())
            except OSError as exc:
                failed=failed or exc
                if self.errors is not None:self.errors.append(f'lease:{type(exc).__name__}')
        self.slot=None
        if failed is not None and self.errors is None:raise failed
    def state_name(self):
        return 'active.json' if self.slot is None else f'active-test-slot-{self.slot}.json'


def shared_test(args):
    """Ordinary focused tests share slots; the full suite and calibration do not."""
    return (args.kind=='test' and not getattr(args,'exclusive',False)
            and not getattr(args,'calibration_envelope',None))


def put(path,value):
    path=Path(path);private_dir(path.parent)
    if path.is_symlink():raise GuardError('unsafe_checkpoint')
    if path.exists():
        info=path.stat()
        if info.st_uid!=os.getuid() or info.st_nlink!=1 or not stat.S_ISREG(info.st_mode):
            raise GuardError('unsafe_checkpoint')
    fd,name=tempfile.mkstemp(prefix='.guard-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(value,stream,sort_keys=True);stream.write('\n');stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
    finally:Path(name).unlink(missing_ok=True)


def checkpoint(root,value):put(Path(root)/'checkpoint.json',value)


def parse_processes(raw):
    rows=[]
    for line in raw.splitlines():
        if not line.strip():continue
        parts=line.split(None,10)
        if len(parts)<10:raise GuardError('process_monitor_unavailable')
        try:
            pid,ppid,pgid,rss=map(int,parts[:4]);cpu=float(parts[4])
            if pid<1 or rss<0 or cpu<0 or not math.isfinite(cpu):raise ValueError()
        except ValueError as exc:raise GuardError('process_monitor_unavailable') from exc
        rows.append({'pid':pid,'ppid':ppid,'pgid':pgid,'rss_bytes':rss*1024,
                     'cpu_percent':cpu,'start':' '.join(parts[5:10])})
    if not rows:raise GuardError('process_monitor_unavailable')
    return rows


def read_command(argv):
    remaining=PROBE_DEADLINE-time.monotonic() if PROBE_DEADLINE is not None else 3
    if remaining<=0:raise GuardError('wall_time_budget')
    try:
        result=subprocess.run(argv,stdin=subprocess.DEVNULL,capture_output=True,text=True,
                              timeout=min(3,remaining),env={**os.environ,'LC_ALL':'C'})
    except subprocess.TimeoutExpired as exc:
        # The deadline ended the probe when it bounded the timeout (a tie
        # included) or had passed by the time the timeout came back. Outside a
        # deadline (PROBE_DEADLINE None) a timeout is a lost monitor.
        if PROBE_DEADLINE is not None and (remaining<=3 or time.monotonic()>=PROBE_DEADLINE):
            raise GuardError('wall_time_budget') from exc
        raise GuardError('monitor_unavailable') from exc
    except OSError as exc:raise GuardError('monitor_unavailable') from exc
    if result.returncode or len(result.stdout)>2*1024*1024:raise GuardError('monitor_unavailable')
    return result.stdout


def processes():
    return parse_processes(read_command(['/bin/ps','-axo','pid=,ppid=,pgid=,rss=,%cpu=,lstart=,comm=']))


def listed():
    """``processes()`` for cleanup: a failed listing is read again before giving up."""
    for attempt in range(MONITOR_FAILURE_LIMIT):
        try:return processes()
        except GuardError as exc:
            if str(exc) not in MONITOR_REASONS or attempt==MONITOR_FAILURE_LIMIT-1:raise
            time.sleep(.2)


def sleep_clocks():
    """``(awake seconds, seconds that also count system sleep)``, or None.

    ``--max-seconds`` counts ``time.monotonic()``, which stands still while the
    machine sleeps. The difference of these two clocks is the time asleep, so a
    run whose wall time exceeds its budget is not read as an unenforced budget.
    """
    for awake,total in (('CLOCK_UPTIME_RAW','CLOCK_MONOTONIC'),('CLOCK_MONOTONIC','CLOCK_BOOTTIME')):
        if hasattr(time,awake) and hasattr(time,total):
            try:return time.clock_gettime(getattr(time,awake)),time.clock_gettime(getattr(time,total))
            except OSError:pass
    return None


def slept_seconds(start):
    now=sleep_clocks()
    if start is None or now is None:return None
    return round(max(0.0,(now[1]-start[1])-(now[0]-start[0])),1)


def system_sample():
    if sys.platform=='darwin':
        total=int(read_command(['/usr/sbin/sysctl','-n','hw.memsize']).strip())
        pressure=int(read_command(['/usr/sbin/sysctl','-n','kern.memorystatus_vm_pressure_level']).strip())
        free=re.search(r'System-wide memory free percentage:\s*(\d+)%',read_command(['/usr/bin/memory_pressure','-Q']))
        swap=re.search(r'used\s*=\s*([\d.]+)([MG])',read_command(['/usr/sbin/sysctl','-n','vm.swapusage']))
        if free is None or swap is None or pressure not in (1,2,4):raise GuardError('monitor_unavailable')
        available=float(free[1]);used=float(swap[1])*(1024**(2 if swap[2]=='M' else 3))
        state={1:'normal',2:'warning',4:'critical'}[pressure]
    elif sys.platform.startswith('linux'):
        fields={line.split(':')[0]:int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.split(':')[0] in ('MemTotal','MemAvailable','SwapTotal','SwapFree')}
        total=fields['MemTotal'];available=fields['MemAvailable']/total*100
        used=fields['SwapTotal']-fields['SwapFree']
        psi=Path('/proc/pressure/memory').read_text()
        full=re.search(r'full avg10=([\d.]+)',psi)
        if full is None:raise GuardError('monitor_unavailable')
        state='warning' if float(full[1])>.1 else 'normal'
    else:raise GuardError('unsupported_resource_monitor')
    cpus=os.cpu_count()
    if not cpus:raise GuardError('monitor_unavailable')
    return {'total_bytes':total,'available_percent':available,'pressure':state,
            'swap_bytes':used,'load_per_cpu':os.getloadavg()[0]/cpus,'cpu_count':cpus}


class OwnedTree:
    def __init__(self,root_pid):
        self.root_pid=root_pid;self.identities={};self.group_open=True;self.established=False
    def observe(self,rows):
        by_pid={row['pid']:row for row in rows}
        owned={pid for pid,start in self.identities.items() if pid in by_pid and by_pid[pid]['start']==start}
        # Seed only the live root launched by Popen. Once all verified original
        # group anchors disappear, its numeric PGID is never trusted again.
        if not self.established and self.root_pid in by_pid and self.group_open:
            root=by_pid[self.root_pid]
            if root['pgid']==self.root_pid:
                owned.add(self.root_pid);self.established=True
        anchored=any(by_pid[pid]['pgid']==self.root_pid for pid in owned)
        if not anchored:self.group_open=False
        if self.group_open and anchored:
            for row in rows:
                if row['pgid']==self.root_pid and row['pid'] not in self.identities:
                    owned.add(row['pid'])
        changed=True
        while changed:
            changed=False
            for row in rows:
                if row['ppid'] in owned and row['pid'] not in owned:
                    if row['pid'] not in self.identities or self.identities[row['pid']]==row['start']:
                        owned.add(row['pid']);changed=True
        for pid in owned:self.identities.setdefault(pid,by_pid[pid]['start'])
        return {pid:by_pid[pid] for pid in owned}


def violation(policy,sample,rows,baseline_swap,*,calibration_policy=None,report=None):
    if len(rows)>policy.max_processes:return 'tree_process_count'
    # Mock/regression tests keep ownership, serialization and wall-time cleanup,
    # but do not inherit admission budgets intended for actual model work.
    if not policy.resource_limits:return None
    keys=('total_bytes','available_percent','swap_bytes','load_per_cpu','cpu_count')
    if any(type(sample.get(k)) not in (int,float) or not math.isfinite(sample[k]) for k in keys):return 'monitor_unavailable'
    if sample['total_bytes']<=0 or sample['cpu_count']<=0 or not 0<=sample['available_percent']<=100:return 'monitor_unavailable'
    if sample.get('pressure') not in ('normal','warning','critical'):return 'monitor_unavailable'
    if calibration_policy is None:
        if sample['pressure']=='critical':return 'os_memory_pressure'
        if sample['available_percent']<policy.min_available_percent:return 'relative_available'
    else:
        if sample['pressure']=='critical':return 'os_memory_pressure'
        from memvane.runtime.api import calibration_verdict as verdict
        scoped=verdict(report,calibration_policy)
        if not scoped['ready']:return scoped['reason']
    if sample['swap_bytes']-baseline_swap>sample['total_bytes']*policy.max_swap_growth_fraction:return 'swap_growth'
    if sample['load_per_cpu']>policy.max_load_per_cpu:return 'system_load'
    if sum(p['rss_bytes'] for p in rows)>sample['total_bytes']*policy.max_tree_rss_fraction:return 'tree_rss'
    if sum(p['cpu_percent'] for p in rows)>sample['cpu_count']*100*policy.max_tree_cpu_fraction:return 'tree_cpu'
    return None


def signal_owned(tree,rows,sig,send=os.kill):
    current={p['pid']:p for p in rows}
    # Never signal a group, a name, our own process, or a reused PID.
    for pid,start in sorted(tree.identities.items(),reverse=True):
        if pid<=1 or pid in (os.getpid(),os.getppid()):continue
        if pid in current and current[pid]['start']==start:
            try:send(pid,sig)
            except ProcessLookupError:pass


_NODE_VALUE_OPTIONS=frozenset({
    '--conditions','--cpu-prof-dir','--cpu-prof-interval','--cpu-prof-name',
    '--diagnostic-dir','--env-file','--env-file-if-exists','--eval',
    '--experimental-loader','--heap-prof-dir','--heap-prof-interval','--heap-prof-name',
    '--heapsnapshot-near-heap-limit','--import','--input-type','--inspect-port',
    '--loader','--max-http-header-size','--max-old-space-size','--print',
    '--redirect-warnings','--report-directory','--report-filename','--report-signal',
    '--require','--test-coverage-branches','--test-coverage-exclude',
    '--test-coverage-functions','--test-coverage-include','--test-coverage-lines',
    '--test-global-setup','--test-name-pattern','--test-random-seed',
    '--test-reporter','--test-reporter-destination','--test-rerun-failures',
    '--test-shard','--test-skip-pattern','--test-timeout','--title',
})
_NODE_SHORT_VALUE_OPTIONS=frozenset({'-C','-e','-p','-r'})


def _canonical_long_option(arg):
    """Normalize a Node ``--long_opt`` token (before ``=``) to ``(canonical, has_eq, value)``."""
    if not arg.startswith('--') or len(arg)<=2:
        return None,False,None
    name,sep,value=arg.partition('=')
    return '--'+name[2:].replace('_','-'),bool(sep),value if sep else None


def _parse_node_test_argv(argv):
    """Parse Node CLI options before the first positional argument or ``--``.

    Returns ``(test_idx, matches, ambiguous_after_positional)`` where each match
    is ``(index, separate, value, raw_name)`` for ``--test-concurrency`` and its
    exact Node alias ``--test_concurrency``.
    """
    dashdash=next((i for i in range(1,len(argv)) if argv[i]=='--'),len(argv))
    test_idx=None
    matches=[]
    i=1
    while i<dashdash:
        arg=argv[i]
        if not arg.startswith('-') or arg=='-':
            break
        if arg.startswith('--'):
            canonical,has_eq,value=_canonical_long_option(arg)
            raw_name=arg.partition('=')[0]
            if canonical=='--test':
                if has_eq:raise GuardError('test_requires_direct_node_test')
                if test_idx is None:test_idx=i
                i+=1
            elif canonical=='--test-concurrency':
                if has_eq:
                    matches.append((i,False,value,raw_name))
                    i+=1
                elif i+1<dashdash and not argv[i+1].startswith('-'):
                    matches.append((i,True,argv[i+1],raw_name))
                    i+=2
                else:
                    matches.append((i,True,None,raw_name))
                    i+=1
            elif canonical=='--no-test-concurrency':
                raise GuardError('test_concurrency_must_be_one')
            elif not has_eq and canonical in _NODE_VALUE_OPTIONS:
                i+=2 if i+1<dashdash and not argv[i+1].startswith('-') else 1
            else:
                i+=1
        elif arg in _NODE_SHORT_VALUE_OPTIONS:
            i+=2 if i+1<dashdash and not argv[i+1].startswith('-') else 1
        else:
            i+=1
    opt_end=i
    ambiguous=False
    for j in range(opt_end,dashdash):
        canonical,_,_=_canonical_long_option(argv[j])
        if canonical in ('--test-concurrency','--no-test-concurrency'):
            ambiguous=True
            break
    return test_idx,matches,ambiguous


def _test_concurrency_positions(argv):
    """Locate every active ``--test-concurrency`` / ``--test_concurrency`` option."""
    _,matches,ambiguous=_parse_node_test_argv(argv)
    if ambiguous:
        raise GuardError('duplicate_test_concurrency' if matches else 'test_concurrency_must_be_one')
    return matches


def command_for(kind,argv,full=False,apply=None):
    """The command to run. A test runs one file at a time; only the full suite
    (``full``) may ask for 2 or 3. ``apply`` rewrites the requested value."""
    if not argv:raise GuardError('missing_command')
    if kind not in ('test','model-test'):return argv
    if Path(argv[0]).name!='node':raise GuardError('test_requires_direct_node_test')
    test_idx,matches,ambiguous=_parse_node_test_argv(argv)
    if test_idx is None:raise GuardError('test_requires_direct_node_test')
    if ambiguous:
        raise GuardError('duplicate_test_concurrency' if matches else 'test_concurrency_must_be_one')
    # A model test loads a real model: one file at a time whatever the caller says.
    result=list(argv);allowed=('1','2','3') if full and kind=='test' else ('1',)
    if len(matches)>1:raise GuardError('duplicate_test_concurrency')
    for idx,separate,value,raw_name in matches:
        if value not in allowed:raise GuardError('test_concurrency_must_be_one')
        effective=value if apply is None else str(apply)
        if apply is not None or raw_name!='--test-concurrency':
            if separate:
                result[idx]='--test-concurrency'
                result[idx+1]=effective
            else:
                result[idx]=f'--test-concurrency={effective}'
    if not matches:result.insert(test_idx+1,f'--test-concurrency={1 if apply is None else apply}')
    return result


def test_concurrency(command):
    """The file concurrency a test command carries (``command_for`` output)."""
    matches=_test_concurrency_positions(command)
    if len(matches)>1:raise GuardError('duplicate_test_concurrency')
    if not matches:return 1
    value=matches[0][2]
    if value is None or not re.fullmatch(r'\d+',value):raise GuardError('test_concurrency_must_be_one')
    return int(value)


def test_concurrency_budget(sample,policy=None):
    """Maximum total test concurrency (1..3) for ``--kind test`` from a baseline sample."""
    policy=policy or Policy()
    if not isinstance(sample,dict):return 1
    pressure=sample.get('pressure')
    available=sample.get('available_percent')
    if pressure=='critical':return 1
    if type(available) not in (int,float) or not math.isfinite(available):return 1
    if available<policy.min_available_percent:return 1
    if pressure=='normal':return MAX_TEST_CONCURRENCY
    if pressure=='warning':
        if available<WARNING_FULL_AVAILABLE_PERCENT:return 2
        load=sample.get('load_per_cpu')
        if type(load) in (int,float) and math.isfinite(load) and load<=policy.max_load_per_cpu:
            return MAX_TEST_CONCURRENCY
        return 1
    return 1


def applied_test_concurrency(kind,requested,sample,*,full=True,policy=None):
    """Effective file concurrency for ``kind`` given ``requested`` and baseline ``sample``."""
    if kind!='test' or not full:return 1
    req=max(1,min(MAX_TEST_CONCURRENCY,int(requested)))
    return min(req,test_concurrency_budget(sample,policy))


def parse_module_concurrency(raw):
    """Parse MEMVANE_MODULE_CONCURRENCY: default 1, clamped to 1..3."""
    if raw is None:return 1
    text=str(raw).strip()
    if not re.fullmatch(r'\d+',text):return 1
    value=int(text)
    return max(1,min(MAX_TEST_CONCURRENCY,value)) if value>=1 else 1


def applied_module_concurrency(kind,requested_module,applied_file,sample,*,full=True,policy=None,shared_slots=False):
    """Effective per-file Python module concurrency within the baseline budget.

    With ``shared_slots=True`` the guard's global slot broker caps active Python
    modules across all files to ``budget <= 3``, so a remaining long domain
    runner can claim idle slots up to ``budget``. Without shared slots, the
    static product cap ``file * module <= budget <= 3`` applies.
    """
    if kind!='test' or not full:return 1
    budget=test_concurrency_budget(sample,policy)
    if shared_slots:
        return min(parse_module_concurrency(requested_module),budget)
    files=max(1,int(applied_file))
    limit=max(1,budget//files)
    return min(parse_module_concurrency(requested_module),limit)


def observe_log(run,system,owned,elapsed,slept=None):
    row={'elapsed_seconds':round(elapsed,2),'system':system,'owned':list(owned.values()),
         'tree_rss_bytes':sum(p['rss_bytes'] for p in owned.values()),
         'tree_lifetime_cpu_percent':sum(p['cpu_percent'] for p in owned.values())}
    if slept is not None:row['slept_seconds']=slept
    with (run/'samples.jsonl').open('a') as stream:stream.write(json.dumps(row,sort_keys=True)+'\n')
    (run/'samples.jsonl').chmod(0o600)


def cleanup(tree,child):
    """Stop the owned tree whatever stopped the run; True once it is seen gone.

    After SIGKILL the tree is read again until it is empty or the cleanup
    budget ends, so a process that takes a moment to leave ps is not left as
    unsettled. When the process list stays unreadable, only the root this
    guard launched and has not reaped (its pid cannot be reused yet) is
    signalled, and the run stays unsettled: no unverified pid is touched.
    """
    global PROBE_DEADLINE
    previous_deadline=PROBE_DEADLINE
    PROBE_DEADLINE=time.monotonic()+CLEANUP_SECONDS
    def send(pid,sig):
        # Refresh immediately before each signal, never act on an old sample.
        current={r['pid']:r for r in listed()}
        if pid in current and current[pid]['start']==tree.identities[pid]:os.kill(pid,sig)
    try:
        for sig in (signal.SIGTERM,signal.SIGKILL):
            rows=listed();tree.observe(rows);signal_owned(tree,rows,sig,send)
            for _ in range(CLEANUP_POLLS if sig==signal.SIGKILL else 1):
                time.sleep(sleep_budget(.3,PROBE_DEADLINE-time.monotonic()))
                child.poll()
                if not tree.observe(listed()):return tree.established
                if time.monotonic()>=PROBE_DEADLINE:break
        return False
    except GuardError:
        for sig in (signal.SIGTERM,signal.SIGKILL):
            if child.poll() is not None:break
            try:os.kill(child.pid,sig)
            except ProcessLookupError:pass
            try:child.wait(timeout=2)
            except subprocess.TimeoutExpired:pass
        return False
    finally:PROBE_DEADLINE=previous_deadline


def execution_hold():
    hold=Path(__file__).resolve().parents[1]/'.development-hold.json'
    if not hold.exists():return False
    value=json.loads(hold.read_text())
    if not isinstance(value,dict):raise GuardError('invalid_development_hold')
    return value.get('hold') is True


def sleep_budget(interval,remaining):return max(0,min(interval,remaining))


def validate_budgets(interval,duration):
    if not math.isfinite(interval) or not 2<=interval<=10 or not math.isfinite(duration) or not 0<duration<=1800:
        raise GuardError('finite_duration_and_sampling_interval_2_to_10_required')


def state_root():
    home=Path(pwd.getpwuid(os.getuid()).pw_dir)
    if sys.platform=='darwin':return home/'Library/Logs/qmd-development-guard'
    return home/'.local/state/qmd-development-guard'


def run_job(args,root):
    """Run one guarded job and print its one result after the lease is released.

    A refusal before the run record exists raises (``main`` prints it); once the
    run has begun, every ending is returned and printed here exactly once.
    """
    result={};released=[]
    code=_run_job(args,root,result,released)
    if released:result['releaseError']=result.get('releaseError',[])+released
    emit_result(result)
    return code


def _run_job(args,root,result,released):
    global PROBE_DEADLINE
    full=args.kind=='test' and getattr(args,'exclusive',False) and not getattr(args,'calibration_envelope',None)
    command=command_for(args.kind,args.command,full)
    if execution_hold():raise GuardError('work_remains_on_hold')
    with Lease(root,shared=shared_test(args),errors=released) as lease:
        calibration=None;calibration_policy=None
        if getattr(args,'calibration_envelope',None):
            if args.kind not in ('test','model-test') or args.max_seconds>30:raise GuardError('calibration_requires_short_test')
            from memvane.runtime.api import load_calibration as load
            calibration=load(args.calibration_envelope,command)
            calibration_policy={**calibration['policy'],'calibration':calibration}
        policy=Policy()
        policy.resource_limits=args.kind in ('model-test','backup') or calibration is not None
        # A shared run reads only records no live run can own: the exclusive
        # record (heavy.lock is shared) and its own slot (held exclusively).
        # Exclusive work holds heavy.lock alone, so every record is settled or left over.
        active=root/lease.state_name()
        names=(['active.json',active.name] if lease.shared else
               ['active.json',*(f'active-test-slot-{i}.json' for i in range(TEST_SLOTS))])
        for name in dict.fromkeys(names):
            record=root/name
            if record.exists() and not json.loads(record.read_text()).get('settled',False):
                raise GuardError('previous_job_unsettled_review_checkpoint')
        run=private_dir(root/'runs'/uuid.uuid4().hex)
        state={'status':'preflight','completed':False,'settled':False,'kind':args.kind,
               'resourceLimits':policy.resource_limits,'run':str(run),
               'record':str(run/'checkpoint.json'),'maxSeconds':args.max_seconds}
        if lease.slot is not None:state['slot']=lease.slot
        if args.kind=='model-test':state['proofNonce']=secrets.token_hex(24)
        if calibration is not None:state['calibrationRunId']=calibration['runId']
        # The run's checkpoint is written first; the active record, which the
        # next guard reads to admit work, only after it.
        def save():
            try:checkpoint(run,state);put(active,state)
            except OSError as exc:raise GuardError('record_write_failed') from exc
        asleep_from=sleep_clocks()
        record_errors=[];release_errors=[];stopping=[]
        def finish(**fields):
            state.update(fields)
            state['elapsedSeconds']=round(time.monotonic()-began,2)
            slept=slept_seconds(asleep_from)
            if slept is not None:state['sleptSeconds']=slept
            # The final record never raises: a failed write shows in the one result.
            # The active record is settled only after the checkpoint is saved, so a
            # run without its checkpoint leaves the active record unsettled and
            # the next guard refuses until it is reviewed.
            try:checkpoint(run,state)
            except Exception as exc:
                record_errors.append(f'checkpoint:{type(exc).__name__}');return False
            try:put(active,state)
            except Exception as exc:
                record_errors.append(f'active:{type(exc).__name__}');return False
            return True
        def stop(reason):
            # The decided reason stands when cleanup fails: that shows as
            # settled: false and cleanupError, never as a different reason or code.
            stopping.append(reason)
            try:settled=cleanup(tree,child)
            except Exception as exc:
                settled=False;state['cleanupError']=str(exc) if isinstance(exc,GuardError) else type(exc).__name__
            finish(status='stopped',completed=False,reason=reason,settled=settled)
            return stop_code(reason)
        child=None;tree=None;interrupted=[];calibration_fd=None;test_runtime_root=None;slot_broker=None
        original_calibration=os.environ.get('QMD_CALIBRATION_ENVELOPE')
        began=time.monotonic();PROBE_DEADLINE=began+args.max_seconds
        previous={sig:signal.getsignal(sig) for sig in (signal.SIGINT,signal.SIGTERM)}
        for sig in previous:signal.signal(sig,lambda signum,_frame:interrupted.append(signum))
        try:
            # The run record exists from here on: a failure stops the run, never refuses it.
            save()
            if calibration is not None:
                claims=private_dir(root/'calibrations');nonce=uuid.uuid4().hex
                try:claim=os.open(claims/(calibration['runId']+'.json'),os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                except FileExistsError:raise GuardError('calibration_already_consumed') from None
                with os.fdopen(claim,'w') as stream:
                    from memvane.runtime.api import calibration_sha as _sha
                    json.dump({'run':str(run),'expiresMono':calibration['expiresMono'],'nonce':nonce,
                        'envelopePath':str(Path(args.calibration_envelope).resolve()),'envelopeSha256':_sha(calibration)},stream)
                    stream.flush();os.fsync(stream.fileno())
                calibration_fd=os.open(claims/(calibration['runId']+'.lock'),os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                fcntl.flock(calibration_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                directory=os.open(claims,os.O_RDONLY)
                try:os.fsync(directory)
                finally:os.close(directory)
                state['calibrationNonce']=nonce;save()
                os.environ['QMD_CALIBRATION_ENVELOPE']=str(Path(args.calibration_envelope).resolve())
            baseline=system_sample();processes()
            def scoped_report(admission=False):
                if calibration_policy is None:return None
                from context_learning.shared import resource_report
                return resource_report(calibration_policy,detailed=True,admission=admission)
            report=scoped_report(admission=True)
            reason=violation(policy,baseline,[],baseline['swap_bytes'],calibration_policy=calibration_policy,report=report)
            if report is not None:
                baseline['calibration_available_mib']=report['available_mib']
                if report['ready'] is not True:reason=reason or 'calibration_admission_budget'
            observe_log(run,baseline,{},0)
            if reason:raise GuardError(reason)
            environment=cpu_environment()
            environment.pop(MODULE_SLOT_SOCKET_ENV,None)
            environment.pop(MODULE_SLOT_BUDGET_ENV,None)
            if args.kind in ('test','model-test'):
                # Exclusive --kind test scales file and per-file module concurrency
                # within the baseline budget without refusing the run; shared focused
                # tests, scale runs, calibration and model tests stay at 1 x 1.
                scale_serial=bool(environment.get('MEMVANE_SCALE_TESTS','').strip())
                effective_full=full and not scale_serial
                requested=test_concurrency(command)
                budget=test_concurrency_budget(baseline,policy) if effective_full else 1
                applied=applied_test_concurrency(args.kind,requested,baseline,full=effective_full,policy=policy)
                if applied!=requested:command=command_for(args.kind,command,full,applied)
                requested_module=parse_module_concurrency(environment.get('MEMVANE_MODULE_CONCURRENCY'))
                shared_slots=False
                if effective_full and budget>1 and applied>1 and requested_module>1 and applied*min(requested_module,budget)>budget:
                    try:
                        slot_broker=ModuleSlotBroker(budget)
                        shared_slots=True
                    except OSError:
                        slot_broker=None
                applied_module=applied_module_concurrency(
                    args.kind,requested_module,applied,baseline,full=effective_full,policy=policy,
                    shared_slots=shared_slots)
                environment['MEMVANE_TEST_CONCURRENCY_APPLIED']=str(applied)
                environment['MEMVANE_MODULE_CONCURRENCY']=str(applied_module)
                if slot_broker is not None:
                    environment[MODULE_SLOT_SOCKET_ENV]=slot_broker.socket_path
                    environment[MODULE_SLOT_BUDGET_ENV]=str(slot_broker.budget)
                state.update(testConcurrencyRequested=requested,testConcurrency=applied,
                             moduleConcurrencyRequested=requested_module,moduleConcurrency=applied_module,
                             moduleSlotBudget=slot_broker.budget if slot_broker is not None else None,
                             pressure=baseline['pressure']);save()
                # Every test process resolves the per-user runtime root (wake
                # queue, worker lease, coordinator) here, never the user's. An
                # inherited value is kept only when it is a usable private
                # directory inside a fixed platform temp root; anything else
                # is replaced by this run's own root.
                if not usable_test_runtime_root(environment.get('MEMVANE_TEST_RUNTIME_ROOT')):
                    test_runtime_root=os.path.realpath(tempfile.mkdtemp(
                        prefix='memvane-test-runtime-',dir=trusted_temp_dir()))
                    environment['MEMVANE_TEST_RUNTIME_ROOT']=test_runtime_root
            if args.kind=='model-test':
                environment['QMD_DEVELOPMENT_GUARD_RUN']=str(run)
                environment['QMD_DEVELOPMENT_GUARD_NONCE']=state['proofNonce']
            if interrupted:raise GuardError('interrupted')
            if time.monotonic()>=PROBE_DEADLINE:raise GuardError('wall_time_budget')
            child=subprocess.Popen(command,start_new_session=True,env=environment,pass_fds=tuple(lease.fds))
            tree=OwnedTree(child.pid);state.update(status='running',pid=child.pid);save()
            def pause_monitor():
                remaining=sleep_budget(args.sample_seconds,PROBE_DEADLINE-time.monotonic())
                if slot_broker is not None and time.sleep is _REAL_SLEEP and remaining>0:
                    slot_broker.wait_fault(remaining)
                else:
                    time.sleep(remaining)
            failures=0;recent=[]
            while True:
                owned=None
                try:
                    owned=tree.observe(processes());sample=system_sample();elapsed=time.monotonic()-began
                    report=scoped_report()
                    if report is not None:sample['calibration_available_mib']=report['available_mib']
                    reason=violation(policy,sample,list(owned.values()),baseline['swap_bytes'],calibration_policy=calibration_policy,report=report)
                    if reason in MONITOR_REASONS:raise GuardError(reason)
                    failures=0;recent=(recent+[False])[-10:]
                except GuardError as exc:
                    if str(exc) not in MONITOR_REASONS:raise
                    # An unreadable sample: the budget and a stop request still count.
                    failures+=1;state['monitorFailures']=state.get('monitorFailures',0)+1
                    recent=(recent+[True])[-10:]
                    # The round is recorded too: a run of failures is visible in the samples.
                    with (run/'samples.jsonl').open('a') as stream:
                        stream.write(json.dumps({'elapsed_seconds':round(time.monotonic()-began,2),
                            'monitor_failed':True,'reason':str(exc),
                            'owned_count':None if owned is None else len(owned)},sort_keys=True)+'\n')
                    (run/'samples.jsonl').chmod(0o600)
                    broker_fault=slot_broker.fault() if slot_broker is not None else None
                    reason=('interrupted' if interrupted else
                            broker_fault if broker_fault else
                            'wall_time_budget' if time.monotonic()-began>=args.max_seconds else
                            # The process list was read: its count is judged without the system sample.
                            'tree_process_count' if owned is not None and len(owned)>policy.max_processes else
                            # Three in a row, or five of the last ten samples.
                            str(exc) if failures>=MONITOR_FAILURE_LIMIT or sum(recent)>=5 else None)
                    if reason:
                        return stop(reason)
                    pause_monitor()
                    continue
                observe_log(run,sample,owned,elapsed,slept_seconds(asleep_from))
                broker_fault=slot_broker.fault() if slot_broker is not None else None
                if interrupted:reason='interrupted'
                elif broker_fault:reason=broker_fault
                elif elapsed>=args.max_seconds:reason='wall_time_budget'
                if reason:
                    return stop(reason)
                code=child.poll()
                if code is not None and not owned:
                    if slot_broker is not None:
                        if not slot_broker.fault() and slot_broker.active_count()>0:
                            slot_broker.wait_fault(0.05)
                        broker_fault=slot_broker.fault() or ('slot_holder_lost' if slot_broker.active_count()>0 else None)
                        if broker_fault:
                            return stop(broker_fault)
                    if not tree.established:
                        finish(status='stopped',completed=False,reason='root_identity_unconfirmed',settled=False);return EXIT_STOPPED
                    if finish(status='passed' if code==0 else 'failed',exitCode=code,
                              completed=code==0,settled=True):return code
                    # The child finished but its records were not saved: the guard
                    # failed, and the child's own code is reported beside that.
                    state.pop('exitCode',None)
                    state.update(status='stopped',completed=False,reason='record_write_failed',childExitCode=code)
                    return EXIT_STOPPED
                pause_monitor()
        except BaseException as exc:
            reason=stopping[0] if stopping else str(exc) if isinstance(exc,GuardError) else type(exc).__name__
            settled=child is None
            if tree is not None:
                try:settled=cleanup(tree,child)
                except Exception as cleanup_exc:
                    settled=False
                    state['cleanupError']=str(cleanup_exc) if isinstance(cleanup_exc,GuardError) else type(cleanup_exc).__name__
            finish(status='stopped',completed=False,reason=reason,settled=settled)
            return stop_code(reason)
        finally:
            PROBE_DEADLINE=None
            try:
                if slot_broker is not None:slot_broker.close()
            except Exception as exc:release_errors.append(f'slot_broker:{type(exc).__name__}')
            if test_runtime_root is not None:
                import shutil
                shutil.rmtree(test_runtime_root,ignore_errors=True)
            try:
                if calibration_fd is not None:os.close(calibration_fd)
            except OSError as exc:release_errors.append(f'calibration_lock:{type(exc).__name__}')
            if original_calibration is None:os.environ.pop('QMD_CALIBRATION_ENVELOPE',None)
            else:os.environ['QMD_CALIBRATION_ENVELOPE']=original_calibration
            for sig,handler in previous.items():signal.signal(sig,handler)
            result.update({key:value for key,value in state.items() if key!='proofNonce'})
            result.update(launched=child is not None,recordSaved=not record_errors)
            if record_errors:result['recordError']=record_errors
            if release_errors:result['releaseError']=release_errors


def run_sampler(args,root):
    """Sample the host until ``--max-seconds``; no child job is launched.

    Before its first checkpoint a failure raises (a refusal); after it the
    sampler stops with its record, sample count and save state, printed once
    after the lease is released.
    """
    global PROBE_DEADLINE
    if args.max_seconds>30:raise GuardError('sample_only_requires_at_most_30_seconds')
    result={};released=[]
    with Lease(root,errors=released):
        run=private_dir(root/'runs'/('sampler-'+uuid.uuid4().hex));count=0;reason=None
        checkpoint(run,{'kind':'sampler','completed':False})
        started=time.monotonic();PROBE_DEADLINE=started+args.max_seconds
        try:
            while time.monotonic()<PROBE_DEADLINE:
                try:sample=system_sample();rows=processes()
                except GuardError as exc:
                    # The deadline cut a probe short: sampling ends as it would at the loop test.
                    if str(exc)!='wall_time_budget':raise
                    break
                count+=1
                owned={r['pid']:r for r in rows if r['pid']==os.getpid()}
                observe_log(run,sample,owned,time.monotonic()-started)
                print(json.dumps({'elapsed':round(time.monotonic()-started,2),'system':sample,
                     'sampler_rss_bytes':sum(p['rss_bytes'] for p in owned.values()),
                     'sampler_cpu_percent':sum(p['cpu_percent'] for p in owned.values())}),flush=True)
                time.sleep(sleep_budget(args.sample_seconds,PROBE_DEADLINE-time.monotonic()))
        except Exception as exc:
            reason=str(exc) if isinstance(exc,GuardError) else type(exc).__name__
        finally:
            PROBE_DEADLINE=None
        # Sampling runs until the deadline; only a run without one sample stopped short.
        outcome=({'status':'stopped','completed':False,'reason':reason} if reason else
                 {'status':'passed','completed':True} if count else
                 {'status':'stopped','completed':False,'reason':'wall_time_budget'})
        result.update(kind='sampler',samples=count,record=str(run/'checkpoint.json'),recordSaved=True)
        try:checkpoint(run,{'kind':'sampler','samples':count,**outcome})
        except Exception as exc:
            result.update(recordSaved=False,recordError=[f'checkpoint:{type(exc).__name__}'])
            # The checkpoint is the sampler's deliverable: without it a full run still failed.
            if outcome['status']=='passed':
                outcome={'status':'stopped','completed':False,'reason':'record_write_failed'}
        result.update(outcome)
    if released:result['releaseError']=released
    emit_result(result)
    if result['status']=='passed':return 0
    return stop_code(result['reason'])


class _Parser(argparse.ArgumentParser):
    """Invalid arguments are a refusal with a result record, not argparse's exit 2."""
    def error(self,message):
        self.print_usage(sys.stderr);sys.stderr.write(f'{self.prog}: error: {message}\n')
        raise GuardError('invalid_arguments')


def main():
    parser=_Parser(description=__doc__)
    parser.add_argument('--kind',choices=('test','model-test','review','backup','hash'),default='test')
    parser.add_argument('--exclusive',action='store_true',
                        help='hold heavy.lock alone, even for --kind test (full suite)')
    parser.add_argument('--sample-only',action='store_true')
    parser.add_argument('--sample-seconds',type=float,default=5)
    parser.add_argument('--max-seconds',type=float,default=900)
    parser.add_argument('--calibration-envelope',help='explicit private one-shot synthetic trial; never ordinary tests')
    parser.add_argument('command',nargs=argparse.REMAINDER)
    try:
        args=parser.parse_args()
        if args.command[:1]==['--']:args.command=args.command[1:]
        validate_budgets(args.sample_seconds,args.max_seconds)
        root=state_root()
        if args.sample_only:return run_sampler(args,root)
        return run_job(args,root)
    except Exception as exc:
        # Everything that escapes here precedes a run record: run_job and
        # run_sampler print and return their own result once a run has begun.
        emit_result({'status':'refused','completed':False,
                     'reason':str(exc) if isinstance(exc,GuardError) else type(exc).__name__})
        return EXIT_STOPPED


if __name__=='__main__':raise SystemExit(main())
