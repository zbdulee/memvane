"""Durable quality-only work; contains hashes, never source bodies."""
from contextlib import contextmanager
from pathlib import Path
import fcntl,os,time
from .learning_queue import LearningQueue
from memvane.runtime.api import coordination_lock as _lock

class EvaluationQueue:
    def __init__(self,root,*,connect=None):
        self.base=LearningQueue(root,connect=connect);self.root=Path(root);self.connect=self.base.connect;self.scope=self.base.scope

    def schema(self,db):
        db.execute('CREATE TABLE IF NOT EXISTS learning_evaluations (job_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, cycle_id TEXT NOT NULL, stage_sha TEXT NOT NULL, validation_sha TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL, failures INTEGER NOT NULL, retry_at REAL NOT NULL, reason TEXT)')
        if 'namespace' not in {r[1] for r in db.execute('PRAGMA table_info(learning_evaluations)')}:
            raise ValueError('evaluation_namespace_migration_required')
        if not db.in_transaction:db.execute('BEGIN IMMEDIATE')

    def get(self,job_id,*,db=None):
        if db is None:
            with self.connect() as db:return self.get(job_id,db=db)
        self.schema(db)
        row=db.execute('SELECT job_id,cycle_id,stage_sha,validation_sha,status,attempts,failures,retry_at,reason FROM learning_evaluations WHERE job_id=? AND namespace=?',(job_id,self.scope)).fetchone()
        return dict(zip(('id','cycle_id','stage_sha','validation_sha','status','attempts','failures','retry_at','reason'),row)) if row else None

    def ensure(self,cycle_id,stage_sha,validation_sha):
        job_id='evaluate:'+cycle_id
        with self.connect() as db:
            old=self.get(job_id,db=db)
            if old is None:
                db.execute("INSERT INTO learning_evaluations VALUES (?,?,?,?,?,'queued',0,0,0,NULL)",(job_id,self.scope,cycle_id,stage_sha,validation_sha))
            elif old['stage_sha']!=stage_sha:raise ValueError('evaluation_stage_changed')
            elif old['status']=='waiting_quality' and old['validation_sha']!=validation_sha:
                db.execute("UPDATE learning_evaluations SET status='queued',retry_at=0,validation_sha=?,reason=NULL WHERE job_id=? AND namespace=?",(validation_sha,job_id,self.scope))
            return self.get(job_id,db=db)

    def finish(self,job_id,status,reason=None):
        """End an attempt. A ``blocked`` evaluation always carries its reason."""
        if status not in ('completed','waiting_quality','blocked'):raise ValueError('evaluation_status_invalid')
        if status=='blocked' and not (isinstance(reason,str) and reason):raise ValueError('evaluation_block_reason_required')
        with self.connect() as db:
            # ``failures`` counted the evaluation's own failed attempts until here; from a
            # ``completed`` evaluation on the same column counts failed applications (``apply_failed``).
            self.schema(db);db.execute("UPDATE learning_evaluations SET status=?,retry_at=0,reason=?,failures=CASE WHEN ?='completed' THEN 0 ELSE failures END WHERE job_id=? AND namespace=? AND status NOT IN ('completed','blocked')",(status,reason if status=='blocked' else None,status,job_id,self.scope))

    def apply_failed(self,job_id,reason,limit):
        """Count a failed application that judged nothing on its ``completed`` evaluation.

        At ``limit`` the evaluation closes (``blocked``) with the reason, so a candidate
        that can never be applied does not keep the next job from being planned.
        """
        with self.connect() as db:
            old=self.get(job_id,db=db)
            if old is None or old['status']!='completed':return old
            failures=old['failures']+1
            db.execute("UPDATE learning_evaluations SET status=?,failures=?,reason=? WHERE job_id=? AND namespace=? AND status='completed'",
                ('blocked' if failures>=limit else 'completed',failures,reason if failures>=limit else None,job_id,self.scope))
            return self.get(job_id,db=db)

    def reject(self,cycle_id,reason):
        """Close a judged candidate's evaluation (``blocked``); created when missing.

        Unlike ``finish`` it moves a ``completed`` evaluation too, so the staged
        selection never picks the same candidate again. A ``running`` row (a
        claim whose worker was stopped) closes as well: ``claim`` only ever
        returns a row that is still ``running``.
        """
        job_id='evaluate:'+cycle_id
        with self.connect() as db:
            if self.get(job_id,db=db) is None:
                db.execute("INSERT INTO learning_evaluations VALUES (?,?,?,?,?,'blocked',0,0,0,?)",(job_id,self.scope,cycle_id,'closed','closed',reason))
            else:
                db.execute("UPDATE learning_evaluations SET status='blocked',retry_at=0,reason=? WHERE job_id=? AND namespace=? AND status IN ('completed','waiting_quality','queued','running','deferred')",(reason,job_id,self.scope))
            return self.get(job_id,db=db)

    def refresh(self,cycle_id):
        with self.connect() as db:
            self.schema(db)
            # Evaluated again from the start: failed applications of the earlier evaluation are not its failures.
            db.execute("UPDATE learning_evaluations SET status='queued',retry_at=0,reason=NULL,failures=0 WHERE cycle_id=? AND namespace=? AND status IN ('completed','waiting_quality')",(cycle_id,self.scope))

    def defer(self,job_id,reason,*,failure=False,now=None,delay=None):
        now=time.time() if now is None else now
        with self.connect() as db:
            old=self.get(job_id,db=db)
            if old is None:raise ValueError('evaluation_job_scope_invalid')
            failures=old['failures']+int(failure)
            retry=now+(delay if not failure and failures<3 and delay is not None else min(300,30*2**min(old['attempts'],4)))
            attempts=old['attempts']-int(not failure and delay is not None and old['status']=='running' and old['attempts']>0)
            db.execute("UPDATE learning_evaluations SET status=?,failures=?,attempts=?,retry_at=?,reason=? WHERE job_id=? AND namespace=? AND status IN ('queued','running','deferred')",
                ('blocked' if failures>=3 else 'deferred',failures,attempts,retry,reason,job_id,self.scope))
            return self.get(job_id,db=db)

    @contextmanager
    def claim(self,job_id,*,now=None):
        now=time.time() if now is None else now
        fd=_lock(self.root/'evaluation-claim.lock');claimed=False
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:yield None;return
            with self.connect() as db:
                job=self.get(job_id,db=db)
                if job is None or job['status'] not in ('queued','running','deferred') or job['retry_at']>now:lease=None
                else:
                    db.execute("UPDATE learning_evaluations SET status='running',attempts=attempts+1,retry_at=0,reason=NULL WHERE job_id=? AND namespace=?",(job_id,self.scope));claimed=True;lease=fd
            yield lease
        finally:
            if claimed:
                with self.connect() as db:
                    db.execute("UPDATE learning_evaluations SET status='deferred',retry_at=?,reason='interrupted' WHERE job_id=? AND namespace=? AND status='running'",(now,job_id,self.scope))
            os.close(fd)

    def pending(self,*,now=None):
        now=time.time() if now is None else now
        with self.connect() as db:
            self.schema(db)
            return [self.get(row[0],db=db) for row in db.execute("SELECT job_id FROM learning_evaluations WHERE namespace=? AND status IN ('queued','running','deferred') AND retry_at<=? ORDER BY rowid",(self.scope,now)).fetchall()]
