"""Owner-only kernel leases: inference demand first, one bounded trainer.

No PID signaling, TTL lease stealing, model selection or service registration.
"""
from contextlib import closing,contextmanager
from contextvars import ContextVar
import fcntl
import hashlib
import logging
import math
import os
from pathlib import Path
import select
import sqlite3
import stat
import time
from memvane.kernel.errors import _query_only_uri
from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.kernel.atomic_rename import atomic_json as _atomic_json, canonical_json_bytes
from memvane.runtime.private_json import read_private_json
from . import lock_holder,recovery_state
from .runtime_lease import private_state
# Re-exported: the same object as the neutral runtime_lease primitive.
from memvane.runtime.runtime_lease import coordination_lock as _lock

SLOTS=64
MAX_OBSERVATION_AGE=2
INDEX_DEMAND_TTL_SECONDS=10
INDEX_DEMAND_MAX_SECONDS=30
_LEARNING_RESERVATION='learning-reservation.json'
_INDEX_RECOVERY='index-recovery.json'
_INDEX_DEMAND='index-demand.json'
_COMPUTE_OWNER=ContextVar('qmd_compute_owner',default=None)
_INFERENCE_OWNER=ContextVar('qmd_inference_owner',default=None)
_STARTUP_OWNER=ContextVar('qmd_startup_owner',default=None)
_LOG=logging.getLogger(__name__)
# macOS Python 3.9 counts ``time.monotonic`` from the start of its own process. This
# process-constant offset turns it into ``lock_holder.uptime``, the clock every process
# shares; only the persisted recovery anchors use it.
_MONOTONIC=time.monotonic
_UPTIME_OFFSET=lock_holder.uptime()-_MONOTONIC()


def _present(path):
    # One non-following probe includes dangling links. Only absence is ignored;
    # permission and other OS errors must still refuse admission.
    try:os.lstat(path)
    except FileNotFoundError:return False
    return True


def _gate_name(name):
    """``control.lock`` -> ``control``: the fixed code of a held kernel gate."""
    return name[:-len('.lock')] if name.endswith('.lock') else name


def default_root():
    from .service_state import service_root
    return service_root(create=True)


def observation_fresh(report,*,now=None):
    if not isinstance(report,dict):return False
    observed=report.get('observed_at_mono')
    now=time.monotonic() if now is None else now
    return (type(observed) in (int,float) and math.isfinite(observed)
            and 0<=now-observed<=MAX_OBSERVATION_AGE)


def _known_pressure(report):
    from .resource_platform import number
    status,pressure=report.get('query_status'),report.get('memory_pressure')
    return (isinstance(status,dict) and status.get('memory_pressure')=='ok'
            and isinstance(pressure,dict) and pressure.get('level') in ('normal','warning','critical')
            and any(number(pressure.get(key)) for key in ('system_free_percent','psi_full_avg10')))


def _fixed_memory_admission(policy,total,available,credit):
    from .resource_platform import number
    reserve,peak=policy.get('minAvailableMib',768),policy.get('maxRssMib')
    target_fraction=policy.get('targetHeadroomFraction',.35)
    if not number(reserve) or not number(peak) or peak<=0 or not number(target_fraction) or target_fraction>1:
        return None,'memory_budget_unknown'
    extra=peak-min(credit,peak)
    admission={'reserve_mib':reserve,'reserve_source':'configured_absolute_floor',
        'estimated_peak_mib':peak,'required_additional_mib':extra,
        'estimate_source':'configured_max_rss_proxy','uncertainty':'not_measured; upper-bound proxy, not a minimum',
        'target_headroom_mib':math.ceil(total*target_fraction),
        'target_met':available-extra>=total*target_fraction,'target_role':'soft_expansion_goal'}
    evidence=policy.get('_trainingEstimate')
    if isinstance(evidence,dict):
        admission.update(estimate_source=evidence['estimateSource'],raw_peak_mib=evidence['rawPeakMib'],
                         uncertainty='observed_process_group_peak',envelope_clipped=evidence['envelopeClipped'])
    return admission,'memory_reserve' if available<reserve+extra else None


def decision(policy,report,*,resident_credit=0,now=None):
    from memvane.runtime.resource_platform import number
    from .bounded_calibration import pressure_ready
    result={'ready':False,'reason':'resource_unknown','microbatch_size':None}
    if not observation_fresh(report,now=now):return {**result,'reason':'resource_observation_stale'}
    total,available,load=report.get('total_mib'),report.get('available_mib'),report.get('load_per_cpu')
    if (any(type(x)not in(int,float) or not math.isfinite(x) for x in (total,available,load))
            or total<=0 or available<0 or load<0):return result
    load_limit=policy.get('maxLoadPerCpu',1)
    if not number(load_limit) or not number(resident_credit):return result
    if load>load_limit:return {**result,'reason':'cpu_pressure'}
    # Credit only measured resident allocation, never inferred from a timer.
    if not pressure_ready(report,policy,now=now):
        return {**result,'reason':'os_memory_pressure'}
    if 'adaptiveMemory' in policy:
        from memvane.runtime.memory_policy import assess
        admission=assess(report,policy,resident_credit=resident_credit,
            phase='loaded_self' if resident_credit>0 else 'cold',now=now)
        if not admission['ready']:return {**result,'reason':admission['reason'],'memory_admission':admission}
        size=admission['training_limits']['microbatchSize']
        limits=admission['training_limits']
    else:
        admission,reason=_fixed_memory_admission(policy,total,available,resident_credit)
        if reason:return {**result,'reason':reason,'memory_admission':admission}
        # No measured shape/profile means no automatic expansion to batch2.
        size,limits=1,None
    if report.get('ready') is not True:return result
    if load>load_limit*.75:size=1
    if limits is not None:limits={**limits,'microbatchSize':size}
    return {'ready':True,'reason':'admitted','microbatch_size':size,'training_limits':limits,'memory_admission':admission}


class Coordinator:
    def __init__(self,root=None,*,clock=None,wall=time.time):
        self.root=private_state(Path(root) if root is not None else default_root())
        # An injected clock is its own shared clock.
        self.clock,self._uptime_offset=(_MONOTONIC,_UPTIME_OFFSET) if clock is None else (clock,0)
        self.wall=wall

    def startup_barrier(self):
        cleanup=self.root/'cleanup-reservation.json'
        if _present(cleanup):
            raise ResourceDeferred('qmd_cleanup_recovery_required')
        path=self.root/'startup-reservation.json'
        if not _present(path):return
        try:row=read_private_json(path)
        except (OSError,ValueError,TypeError):raise ResourceDeferred('qmd_startup_recovery_required') from None
        owner=_STARTUP_OWNER.get()
        if (owner is None or owner[0]!=os.getpid() or owner[1]!=str(self.root)
                or row!={'schema':1,'owner_pid':owner[0],'nonce':owner[2]}):
            raise ResourceDeferred('qmd_startup_recovery_required')

    def cleanup_unknown(self,owned_pid):
        """Durable stop after unproven owned-group cleanup; no timed reclaim.

        Never overwrite an earlier reservation. A partial/invalid file also
        blocks all common admission, until manual proof resolves its state.
        """
        path=self.root/'cleanup-reservation.json'
        try:fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        except FileExistsError:return
        with os.fdopen(fd,'w') as stream:
            stream.write(canonical_json_bytes({'schema':1,'owner_pid':os.getpid(),
                'owned_group':owned_pid,'reason':'owned_child_cleanup_unavailable'}).decode('utf8')+'\n')
            stream.flush();os.fsync(stream.fileno())
        directory=os.open(self.root,os.O_RDONLY)
        try:os.fsync(directory)
        finally:os.close(directory)

    def owned_compute(self):
        owner=_COMPUTE_OWNER.get()
        if owner is None or owner['pid']!=os.getpid() or owner['root']!=str(self.root):return None
        try:
            actual=os.fstat(owner['fd']);expected=(self.root/'compute.lock').stat()
            if (actual.st_dev,actual.st_ino)!=(expected.st_dev,expected.st_ino):
                raise ResourceDeferred('compute_lease_changed')
        except OSError:raise ResourceDeferred('compute_lease_changed') from None
        return owner

    def owned_inference(self):
        owner=_INFERENCE_OWNER.get()
        if owner is None or owner['pid']!=os.getpid() or owner['root']!=str(self.root):return None
        try:
            actual=os.fstat(owner['fd']);expected=(self.root/f"inference-{owner['slot']}.lock").stat()
            if (actual.st_dev,actual.st_ino)!=(expected.st_dev,expected.st_ino):
                raise ResourceDeferred('inference_lease_changed')
        except OSError:raise ResourceDeferred('inference_lease_changed') from None
        return owner

    def check_owned_preparation(self,policy,report,owner):
        if self.owned_compute() is not owner:raise ResourceDeferred('compute_lease_changed')
        with self._gate('control.lock'):
            self.startup_barrier()
            if not owner['foreground'] and self.demand():raise ResourceDeferred('learning_deferred_inference')
            result=self._admit(policy,report,latch_name=None)
            if not result['ready']:raise ResourceDeferred('learning_deferred_resource',result)

    def _save_private(self,path,state,value):
        if value!=state:
            _atomic_json(path,value)
            fd=os.open(self.root,os.O_RDONLY)
            try:os.fsync(fd)
            finally:os.close(fd)

    def _with_reclaimable(self,report,reclaimable_mib):
        if not isinstance(report,dict) or not reclaimable_mib or reclaimable_mib<=0:return report
        avail,total=report.get('available_mib'),report.get('total_mib')
        if any(type(v) not in (int,float) or not math.isfinite(v) for v in (avail,total)) or total<=0 or avail<0:
            return report
        return {**report,'available_mib':min(total,avail+reclaimable_mib)}

    def _trainer_lock_held(self):
        lock_path=self.root/'trainer.lock'
        if not _present(lock_path):return False
        fd=_lock(lock_path)
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return True
            return False
        finally:os.close(fd)

    def _learning_reclaimable_mib(self):
        path=self.root/_LEARNING_RESERVATION
        if not _present(path) or not self._trainer_lock_held():return 0
        try:row=read_private_json(path)
        except (OSError,ValueError,TypeError):return 0
        if not isinstance(row,dict) or row.get('schema')!=1:return 0
        value=row.get('reservedMib')
        return value if type(value) is int and 0<value<=65536 else 0

    def record_training_memory(self,rss_mib):
        path=self.root/_LEARNING_RESERVATION
        if rss_mib==0:
            try:path.unlink()
            except FileNotFoundError:pass
            return
        if type(rss_mib) is not int or not 0<rss_mib<=65536 or not self._trainer_lock_held():return
        _atomic_json(path,{'schema':1,'reservedMib':rss_mib})

    def _signal_index_demand(self):
        until=self.wall()+INDEX_DEMAND_TTL_SECONDS
        _atomic_json(self.root/_INDEX_DEMAND,{'schema':1,'until':until})

    def _index_demand_active(self):
        path=self.root/_INDEX_DEMAND
        if not _present(path):return False
        try:row=read_private_json(path)
        except (OSError,ValueError,TypeError):return False
        if not isinstance(row,dict) or row.get('schema')!=1:return False
        until=row.get('until')
        now=self.wall()
        return type(until) in (int,float) and math.isfinite(until) and now<until<=now+INDEX_DEMAND_MAX_SECONDS

    def _recovery_wait(self,path,state,result,report,policy,*,observed,now,wall,boot,valid,cold):
        limit=policy.get('maxLoadPerCpu',1)
        if path.name!=_INDEX_RECOVERY:limit=min(limit,1.)
        calm=report['load_per_cpu']<=limit*.65
        if not valid or (cold and observed-state['last_observed']>recovery_state.COLD_GAP_SECONDS):
            updated=recovery_state.pause(observed,now,wall,boot,busy=not calm)
        elif observed<=state['last_observed']:
            updated=state
        else:
            updated={**state,'last_observed':observed,'busy':state.get('busy') is True or not calm}
        seconds=recovery_state.BUSY_SECONDS if updated['busy'] else recovery_state.CALM_SECONDS
        remaining=updated['rejected_at']+seconds-observed
        if remaining<=0 and updated is not state:
            self._save_private(path,state,{'paused':False})
            return result
        self._save_private(path,state,updated)
        return {**result,'ready':False,'reason':'resource_recovery_hysteresis',
                'retry_after_seconds':max(1,math.ceil(remaining))}

    def _update_recovery(self,path,result,report,policy,*,now,cold):
        state,repair=recovery_state.read(path)
        eligible=observation_fresh(report,now=now)
        reason=result['reason']
        if not eligible:return result
        index=path.name==_INDEX_RECOVERY
        from .resource_platform import normal_pressure
        os_veto=_known_pressure(report) and not normal_pressure(report) and 'calibration' not in policy
        veto=(os_veto or reason=='cpu_pressure' and (index or report['load_per_cpu']>1.)
              or index and reason=='memory_reserve')
        if not (state['paused'] or veto):
            if repair and result['ready']:self._save_private(path,None,state)
            return result
        # Anchors outlive this process: store and compare them on the shared clock.
        observed,now=(value+self._uptime_offset for value in (report['observed_at_mono'],now))
        wall,boot=self.wall(),recovery_state.boot_id()
        valid=recovery_state.valid_anchor(state,boot,now,wall)
        if veto and (not valid or observed>state['last_observed']):
            self._save_private(path,None if repair else state,recovery_state.pause(observed,now,wall,boot))
        if not result['ready']:return result
        return self._recovery_wait(path,state,result,report,policy,observed=observed,now=now,wall=wall,
                                   boot=boot,valid=valid,cold=cold)

    def _admit(self,policy,report,*,resident_credit=0,latch_name='resource-recovery.json',reclaimable_mib=0,cold=False):
        """Use an already-held learning control lock or take the short index-state lock."""
        checked=self._with_reclaimable(report,reclaimable_mib)
        now=self.clock()
        result=decision(policy,checked,resident_credit=resident_credit,now=now)
        if reclaimable_mib and isinstance(result.get('memory_admission'),dict):
            result={**result,'memory_admission':{**result['memory_admission'],'reclaimable_learning_mib':reclaimable_mib}}
        if latch_name is None:return result
        try:
            if latch_name==_INDEX_RECOVERY:
                with self._gate('index-recovery.lock'):
                    return self._update_recovery(self.root/latch_name,result,report,policy,now=now,cold=cold)
            return self._update_recovery(self.root/latch_name,result,report,policy,now=now,cold=cold)
        except ResourceDeferred:
            if not result['ready']:return result
            return {**result,'ready':False,'reason':'resource_recovery_busy','retry_after_seconds':1}
        except (OSError,ValueError,TypeError) as exc:
            _LOG.warning('resource_recovery_unknown %s %s',latch_name,type(exc).__name__)
            return result

    def check(self,policy,report):
        with self._gate('control.lock'):
            self.startup_barrier()
            if self.demand():return {'ready':False,'reason':'learning_deferred_inference'}
            return self._admit(policy,report)

    def index_check(self,policy,report,*,mode='batch'):
        """Indexing admission: never checks learning demand or waits on learning locks."""
        self.startup_barrier()
        try:
            reclaimable=self._learning_reclaimable_mib()
            training_active=reclaimable>0 or self._trainer_lock_held()
        except (OSError,ValueError):
            # An unverified trainer lock supplies neither an advisory target nor RSS credit.
            reclaimable,training_active=0,False
        if training_active:self._signal_index_demand()
        return self._admit(policy,report,latch_name=None if mode=='query' else _INDEX_RECOVERY,
                           reclaimable_mib=reclaimable,cold=mode=='cold')

    @contextmanager
    def index_activity(self,policy,report):
        """Indexing vector lane admission without acquiring learning or provider CLI gates."""
        admission=self.index_check(policy,report)
        if not admission['ready']:raise ResourceDeferred('index_deferred_resource',admission)
        yield None

    @contextmanager
    def _gate(self,name,*,deadline=None,kind=None):
        fd=_lock(self.root/name)
        token=None
        try:
            while True:
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
                except BlockingIOError:
                    # The gate that was held (``provider``, ``control``, ``trainer``,
                    # ``compute``) rides in the report for the deferral's record.
                    if deadline is None or time.monotonic()>=deadline:
                        if name=='compute.lock':lock_holder.observe(self.root,'compute',fd)
                        raise ResourceDeferred('learning_compute_busy' if deadline is None else 'learning_inference_deadline',
                                               {'gate':_gate_name(name)})
                    time.sleep(min(.005,max(0,deadline-time.monotonic())))
            if name=='compute.lock':
                # Recheck AFTER acquisition: startup may have won the race
                # while a foreground caller waited for this kernel lease.
                self.startup_barrier()
                token=_COMPUTE_OWNER.set({'pid':os.getpid(),'root':str(self.root),'fd':fd,'deadline':deadline,
                    'foreground':deadline is not None or self.owned_inference() is not None})
                lock_holder.take(fd,kind)
            yield fd
        finally:
            if token is not None:_COMPUTE_OWNER.reset(token)
            (lock_holder.close if name=='compute.lock' else os.close)(fd)

    def demand(self):
        base=os.fspath(self.root)
        for n in range(SLOTS):
            path=os.path.join(base,f'inference-{n}.lock')
            if not _present(path):continue
            fd=_lock(Path(path))
            try:
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:return True
            finally:os.close(fd)
        return False

    def priority_work(self):
        """A due Laya sync, compile, or active indexing demand asks training to yield at its next group.

        Read only: the runtime dispatcher owns ACK and the QMD command keeps
        its own resource admission. An unreadable/unsafe queue is uncertainty,
        never evidence that training may continue.
        """
        if self._index_demand_active():return True
        path=self.root/'runtime-wakes.sqlite3'
        try:info=path.lstat()
        except FileNotFoundError:return False
        except OSError:return True
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
                or info.st_mode&0o077 or info.st_nlink!=1):return True
        try:
            with closing(sqlite3.connect(_query_only_uri(path),uri=True,timeout=.1)) as db:
                db.execute('PRAGMA query_only=ON')
                return db.execute("SELECT 1 FROM wakes WHERE kind IN ('laya-sync','laya-compile') "
                                  "AND status IN ('pending','running') AND due<=? LIMIT 1",
                                  (time.time(),)).fetchone() is not None
        except (OSError,sqlite3.Error):return True

    @contextmanager
    def inference(self,deadline,namespace):
        fd=None;token=None
        try:
            with self._gate('control.lock',deadline=deadline):
                for n in range(SLOTS):
                    candidate=_lock(self.root/f'inference-{n}.lock')
                    try:fcntl.flock(candidate,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError:os.close(candidate);continue
                    fd=candidate
                    # Hashed namespace only, never prompts or job/case bodies.
                    digest = hashlib.sha256(namespace.encode('utf-8')).hexdigest()
                    _atomic_json(self.root/f'inference-{n}.json',{'namespace':digest,'deadline_epoch':time.time()+max(0,deadline-time.monotonic())})
                    break
                if fd is None:raise ResourceDeferred('learning_inference_capacity')
            token=_INFERENCE_OWNER.set({'pid':os.getpid(),'root':str(self.root),'fd':fd,'slot':n})
            yield
        finally:
            if token is not None:_INFERENCE_OWNER.reset(token)
            if fd is not None:os.close(fd)

    @contextmanager
    def inference_compute(self,deadline):
        with self._gate('compute.lock',deadline=deadline,kind='apply' if deadline is None else 'inference'):yield

    @contextmanager
    def preparation_step(self,policy,report):
        # Only the real current slot owner can ignore its own advertised demand.
        if self.owned_inference() is None:raise ResourceDeferred('inference_lease_missing')
        with self._gate('control.lock'):
            self.startup_barrier()
            result=self._admit(policy,report,latch_name=None)
            if not result['ready']:raise ResourceDeferred('learning_deferred_resource',result)
            gate=self._gate('compute.lock',kind='preparation');gate.__enter__()
        try:yield result
        finally:gate.__exit__(None,None,None)

    @contextmanager
    def training(self,policy,report):
        try:
            with self._gate('trainer.lock') as fd:
                # The acquired lease starts with no reclaimable RSS from a previous owner.
                self.record_training_memory(0)
                with self._gate('control.lock'):
                    self.startup_barrier()
                    if self.demand():raise ResourceDeferred('learning_deferred_inference')
                    if self.priority_work():raise ResourceDeferred('learning_deferred_priority_work')
                    report=self._admit(policy,report)
                    if not report['ready']:raise ResourceDeferred('learning_deferred_resource',report)
                try:yield fd,report
                finally:
                    self.record_training_memory(0)
        except ResourceDeferred:raise

    @contextmanager
    def step(self,policy,report,*,resident_credit=0,with_fd=False,preparation=False):
        with self._gate('control.lock'):
            self.startup_barrier()
            if self.demand():raise ResourceDeferred('learning_deferred_inference')
            admission=self._admit(policy,report,resident_credit=resident_credit,
                                  latch_name=None if preparation else 'resource-recovery.json')
            if not admission['ready']:raise ResourceDeferred('learning_deferred_resource',admission)
            # Grab under control mutex, then release mutex during one update.
            gate=self._gate('compute.lock',kind='preparation' if preparation else 'step')
            fd=gate.__enter__()
        try:yield (admission,fd) if with_fd else admission
        finally:gate.__exit__(None,None,None)

    @contextmanager
    def activity(self,lane,policy,report):
        """Nonblocking admission: remote waits never own inference compute.

        A cold start can satisfy the caller advertising foreground demand. It
        still needs fresh resource evidence and an immediately free compute lane.
        """
        if lane not in ('provider','startup'):raise ValueError('invalid_resource_lane')
        with self._gate('control.lock'):
            self.startup_barrier()
            if lane!='startup' and self.demand():raise ResourceDeferred('learning_deferred_inference')
            admission=self._admit(policy,report,latch_name=None)
            if not admission['ready']:raise ResourceDeferred('learning_deferred_resource',admission)
            gate=self._gate('provider.lock') if lane=='provider' else self._gate('compute.lock',kind='startup')
            fd=gate.__enter__()
        try:yield fd
        finally:gate.__exit__(None,None,None)

    @contextmanager
    def quiesce_provider(self):
        """Exclude provider writers for a metadata-only transition.

        This does not load a model or reserve inference resources.  A busy
        provider lane defers the transition before it changes any selection.
        """
        with self._gate('provider.lock') as fd:
            yield fd


def admission_policy(policy):
    return {'minAvailableMib':policy.get('minAvailableMib',768),
            'maxLoadPerCpu':policy.get('maxLoadPerCpu',1),
            **{k:policy[k] for k in ('maxRssMib','adaptiveMemory','targetHeadroomFraction','calibration') if k in policy}}


class TrainingGuard:
    """Used only by an explicitly coordinated local trainer request."""
    def __init__(self,control,*,commit_priority=False):
        # One code per check, so a refused control request names what was wrong.
        if (not isinstance(control,dict) or set(control)!={'schema','root','policy','namespace','job_id'}
                or control['schema']!=1):
            raise ValueError('learning_control_invalid:keys')
        if control['root']!=str(default_root()):
            raise ValueError('learning_control_invalid:root')
        self.controller=Coordinator(Path(control['root']))
        self.policy=control['policy'];self.report=None;self.next_probe=0;self.resident_credit=0
        self.commit_priority=commit_priority
        # Only the inherited OS lease can authorize a child as this trainer.
        try:fd=int(os.environ['QMD_TRAINER_COORD_FD']);info=os.fstat(fd)
        except (OSError,ValueError,KeyError):raise ValueError('learning_lease_missing') from None
        expected=(self.controller.root/'trainer.lock').stat()
        if (info.st_dev,info.st_ino)!=(expected.st_dev,expected.st_ino):raise ValueError('learning_lease_changed')
        self.fd=fd
        try:self.stop_fd=int(os.environ['QMD_TRAINER_STOP_FD']) if os.environ.get('QMD_TRAINER_STOP_FD') else None
        except ValueError:raise ValueError('learning_control_invalid:stop_fd') from None

    def poll(self):
        poll_stop(self.stop_fd)
        if self.controller.demand():raise ValueError('learning_yield')
        if not self.commit_priority and self.controller.priority_work():raise ValueError('learning_yield')

    def committed_boundary(self):
        if self.commit_priority and self.controller.priority_work():raise ValueError('learning_yield')

    def mark_loaded(self,before,after):
        if any(type(x)not in(int,float) or not math.isfinite(x) or x<0 for x in (*before,*after)):
            raise ValueError('training_memory_unavailable')
        self.resident_credit=max(0,after[0]-before[0],after[1]-before[1])
        self.report=None;self.next_probe=0

    @contextmanager
    def step(self):
        # Demand is always checked, even when OS measurement is briefly reused.
        self.poll()
        now=time.monotonic()
        if self.report is None or now>=self.next_probe:
            from .resource_report import report
            self.report=report(self.policy,detailed=True,admission=False);self.next_probe=now+1
        try:
            with self.controller.step(self.policy,self.report,resident_credit=self.resident_credit) as limits:yield limits
        except ResourceDeferred as exc:raise ValueError('learning_yield') from exc


def poll_stop(fd):
    if fd is None:
        return
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError('learning_control_invalid:stop_fd')
        if select.select([fd], [], [], 0)[0]:
            os.read(fd, 1)
            raise ValueError('learning_yield')
    except OSError:
        raise ValueError('learning_yield') from None
