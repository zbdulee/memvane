"""Normal-worker local training with no trial or active pointer publication.

This is invoked by shared_train.train_due under the same worker lock and resource
monitor as the existing scheduler. It uses only v2 authorization cohort rows.
An insufficient validation cohort leaves a hash-pinned trained artifact staged.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

from memvane.diagnostics.api import telemetry_emit

from .bundle_adapter import adapter_path
from .automatic_cohort import training_and_validation
from .contracts import digest
from .local_cycle import VerifiedLayaTrainer, _hash, ResourceDeferred, record_resource_defer
from .runtime_authorization import proposal_sha256, require_operation
from .store import canonical


def _case_evidence(rows):
    return digest(canonical([(r[0], r[1], r[2], r[5]) for r in rows]))


def _project(root, grant):
    from .project_scope import SCOPE
    if grant.get('scope') != SCOPE:
        raise ValueError('runtime_authorization_cohort_scope_changed')
    return Path(grant['projectRoot'])


def _trainer(policy, factory, *, root=None, control=None, fds=(), coordination_fd=None):
    deadline=None
    if root is not None:
        from memvane.learning import project_learning_setup
        if project_learning_setup._synthetic_marker(root,policy):
            setup=project_learning_setup.read_private_json(
                project_learning_setup._path(Path(root)/project_learning_setup.NAME,private=True))
            project=Path(setup['plan']['projectRoot'])
            budget=project_learning_setup.synthetic_budget_status(root,project,policy)
            if budget['status']!='ready':
                raise ResourceDeferred('synthetic_training_budget_exhausted',{'reason':budget['status']})
            receipt=project_learning_setup.read_private_json(
                project_learning_setup._path(Path(root)/project_learning_setup.BUDGET,private=True))
            remaining=(receipt['deadlineUnixMs']-time.time()*1000)/1000-2
            if remaining<1:
                raise ResourceDeferred('synthetic_training_budget_exhausted',{'reason':'time_exhausted'})
            deadline=time.monotonic()+remaining
    if factory is not None:
        trainer=factory(policy)
        trainer.learning_control=control;trainer.inherited_fds=fds;trainer.coordination_fd=coordination_fd
        return trainer
    adapter = adapter_path().resolve()
    if Path(policy['trainerArgv'][1]).resolve() != adapter:
        raise ValueError('invalid_shared_trainer')
    from memvane.runtime.api import resource_report
    trainer = VerifiedLayaTrainer(policy['trainerArgv'], proof_cache_dir=root,
        deadline=deadline,
        max_seconds=policy['safetySeconds'], max_rss_mib=policy['maxRssMib'],
        pressure_probe=lambda **options: resource_report(policy, detailed=True, admission=False,**options), require_monitor=True)
    # Automatic training cannot silently renew a compatibility smoke receipt.
    trainer.validate_prediction(cwd=root)
    trainer.learning_control=control;trainer.inherited_fds=fds;trainer.coordination_fd=coordination_fd
    return trainer


def _quality_ready(train, validation, cohort, *, min_nonempty=0):
    train_families = len({row[12] for row in train})
    validation_families = len({row[12] for row in validation})
    empty = sum(not json.loads(row[5])['selected_ids'] for row in validation)
    ready = (len(train) >= cohort['minQualityTrainCases']
             and train_families >= cohort['minTrainFamilies']
             and len(validation) >= cohort['minValidationCases']
             and validation_families >= cohort['minValidationFamilies']
             and empty >= cohort['minEmptyValidation']
             and len(validation) - empty >= min_nonempty)
    return ready, empty, train_families, validation_families


def train_due_staged(root, policy, grant, *, trainer_factory=None, coordinator=None):
    from memvane.runtime.api import preparation
    from memvane.runtime.types import WakeRetry
    from memvane.runtime.api import resource_report
    try:
        with preparation():prepared=_prepare_staged(root,policy,grant)
    except ResourceDeferred as exc:
        record_resource_defer(Path(root),exc.report,reason=str(exc))
        return {'status':'deferred_resource','reason':str(exc)}
    if isinstance(prepared,dict):return prepared
    root,queue,job,train,validation,cohort_train,continuation=prepared
    if job['status']=='staged':
        return evaluate_pending(root,policy,job['id'],trainer_factory=trainer_factory,coordinator=coordinator)
    report=resource_report(policy,detailed=True)
    if not report['ready']:
        queue.defer(job['id'],'resource')
        record_resource_defer(root,report)
        return {'status':'deferred_resource','resources':report,'cycle_id':job['id'],'next_retry':queue.get(job['id'])['retry_at']}
    with queue.claim(job['id']) as claim:
        if claim is None:return {'status':'deferred_resource','cycle_id':job['id'],'next_retry':queue.get(job['id'])['retry_at']}
        from memvane.runtime.api import coordinator as Coordinator
        coordinator=coordinator or Coordinator()
        try:
            from .trainer_footprint import OVER_CAP, admission_view, check_limit
            check_limit(root, policy, job['id'])
            with coordinator.training(admission_view(root,policy,bounded_training=True),report) as lease:
                return _train_pinned(root,policy,grant,job,queue,train,validation,cohort_train,
                    trainer_factory=trainer_factory,claim_fd=claim,coordination=(coordinator,lease),continuation=continuation)
        except ResourceDeferred as exc:
            if str(exc)==OVER_CAP:
                # A fenced shape is closed, not deferred: the same members can only stop at the cap again.
                return _block_over_cap(root,grant,queue,job['id'])
            retry=WakeRetry.from_resource(exc)
            queue.defer(job['id'],'inference' if 'inference' in str(exc) else 'resource',delay=retry.delay)
            # The admission result names the inner reason; the observation it judged is kept
            # beside it for the worker's ``learning.cycle`` row (diagnostic only).
            observed={key:report.get(key) for key in ('available_mib','total_mib','load_per_cpu')}
            record_resource_defer(root,{**(exc.report or {}),'observed':observed},reason=str(exc))
            return {'status':'deferred_resource','cycle_id':job['id'],'reason':retry.reason,
                    'next_retry':queue.get(job['id'])['retry_at'],'retryInSeconds':retry.delay}



def _cycle_event(project, outcome, **fields):
    try:
        from memvane.journal.api import select_route
        from memvane.diagnostics.api import emit
        emit('learning.cycle', decision=select_route(str(project), action='update'), outcome=outcome, **fields)
    except Exception:
        pass  # Diagnostic only: the cycle row and the job telemetry are the record.


def _block_over_cap(root, grant, queue, cycle_id):
    from .learning_queue import OVER_CAP
    return _blocked_result(root, grant, queue.block(cycle_id, OVER_CAP))


def _blocked_result(root, grant, job):
    """The pass result of a blocked job, with the ``learning.cycle`` row that makes the stop visible.

    A blocked job answers every later pass the same way and no retry follows
    (``learning_retry``), so without this row the cycle stops with nothing in the log.
    """
    _cycle_event(_project(root, grant), 'blocked', cycle=job['id'],
                 reason=str(job['reason'])[:80] if job.get('reason') else None, failures=job.get('failures'))
    return {'status': 'staged_source_revoked' if job['reason'] == 'source_revoked' else 'learning_job_blocked',
            'cycle_id': job['id']}


def job_family(policy):
    """A job's family: trainer interpreter, model identity, base artifact and input view."""
    from .adapter import EDIT_INPUT_VIEW, model_identity
    return digest(canonical([policy['trainerArgv'][0],model_identity(policy['trainerArgv'][2]),
                            _hash(policy['baseArtifact']),EDIT_INPUT_VIEW]))


def _prepare_staged(root,policy,grant):
    from .shared_cases import _case_active
    from .shared_root import _db
    from .adapter import EDIT_INPUT_VIEW, model_identity
    from .learning_queue import FINAL_BLOCKS, LearningQueue
    root = Path(root)
    from memvane.learning import project_learning_setup
    synthetic=project_learning_setup.synthetic_local_only(root,_project(root,grant),policy)
    if synthetic:
        budget=project_learning_setup.synthetic_budget_status(root,_project(root,grant),policy)
        if budget['status']!='ready':return budget
    if policy.get('modelInputView') != EDIT_INPUT_VIEW:
        return {'status':'multilingual_policy_required'}
    if (root/'experimental-checkpoint.json').exists():
        return {'status':'existing_trial_requires_review'}
    from . import candidate_close, prequential
    sequential=prequential.default_teacher_grant(grant)
    with _db(root) as db:
        cohort_train, validation = training_and_validation(db, _project(root, grant), grant)
        frozen=prequential.candidate_job(db,grant) if sequential else None
    if frozen is not None and frozen['id'] in prequential.rejected_cycles(root):frozen=None
    # The shared case table stops capture at 2,000 rows (``shared_queue.enqueue`` ``queue_full``),
    # so a default-teacher namespace never reaches this bound.
    if len(cohort_train)>2000 or len(validation)>2000:
        return {'status':'cohort_source_revoked'}
    from memvane.runtime.api import preparation_checkpoint
    def active(rows):
        result=[]
        for r in rows:
            preparation_checkpoint()
            if _case_active(root,(r[7],r[1],r[3])):result.append(r)
        return result
    cohort_train=active(cohort_train);validation=active(validation)
    if synthetic:
        empty=sum(not json.loads(row[5])['selected_ids'] for row in validation)
        candidate_count=sum(len(json.loads(row[3])['candidates']) for row in cohort_train)
        if len(validation)>50 or empty>10 or candidate_count>100:
            return {'status':'synthetic_training_budget_exhausted'}
    if len(cohort_train)<grant['cohort']['minTrainCases']:
        return {'status':'waiting_fresh_train','train':len(cohort_train),'required':grant['cohort']['minTrainCases']}
    if sequential and frozen is None and len(cohort_train)<grant['cohort']['minQualityTrainCases']:
        # Below the promotion size no candidate can be judged: train once at the size.
        return {'status':'waiting_fresh_train','train':len(cohort_train),
                'required':grant['cohort']['minQualityTrainCases']}
    base_family=job_family(policy)
    from . import learning_profile
    minimum=policy['batchMin']
    if learning_profile.present(root):
        profile=learning_profile.require(root,policy,'local_train')
        if not profile['localTrain']:return {'status':'disabled'}
        minimum=profile['minFreshTrainCases']
    queue=LearningQueue(root)
    if not synthetic:
        # A job that trainer failures blocked a day ago gets its attempts back.
        for job_id in queue.rearm():
            # ``attempts``: every training attempt of this job so far, over all rearms.
            _cycle_event(_project(root,grant),'rearmed',cycle=job_id,attempts=(queue.get(job_id) or {}).get('attempts'))
    if synthetic:
        with queue.connect() as db:
            queue.schema(db)
            ids=[row[0] for row in db.execute(
                'SELECT job_id FROM learning_jobs WHERE namespace=? ORDER BY rowid',(queue.scope,))]
        if len(ids)>1:return {'status':'synthetic_training_budget_exhausted'}
        existing=queue.get(ids[0]) if ids else None
        if existing and (existing['status']=='blocked' or existing['attempts']>=5):
            return {'status':'synthetic_training_budget_exhausted'}
    from .project_scope import SCOPE
    from .training_source import continued_family, planning_family
    family = planning_family(queue, base_family, proposal_sha256(grant), grant['cohort']['id'])
    if frozen is not None:
        # A promotion-sized candidate stays pinned until applied or rejected (S2).
        job=queue.get(frozen['id'])
        if job is None or job['status']!='staged':frozen=None
    if frozen is None:job=(existing if synthetic and existing else queue.plan(
        cohort_train,approval=proposal_sha256(grant),cohort=grant['cohort']['id'],
        family=family,minimum=minimum,maximum=policy['batchMax'],
        roles=['train']*len(cohort_train),cumulative=grant.get('scope')==SCOPE,
        **(dict(minimum_members=grant['cohort']['minQualityTrainCases'],recent_replay=True,
                lineage=candidate_close.lineage(grant)) if sequential else {})))
    if job is None:return {'status':'waiting_fresh_batch','threshold':minimum}
    if frozen is None and job['status']=='staged' and _closed(root,job['id']):
        # A finished (rejected) candidate is never evaluated again, in either profile.
        return {'status':'waiting_fresh_batch','threshold':minimum}
    if synthetic and (len(job['members'])>100 or job['approval']!=proposal_sha256(grant)):
        return {'status':'synthetic_training_budget_exhausted'}
    with _db(root) as db:
        previous=db.execute('SELECT status FROM cycles WHERE cycle_id=?',(job['id'],)).fetchone()
    if previous and previous[0]=='applied':return {'status':'already_applied','cycle_id':job['id']}
    try: train=queue.rows(job,cohort_train)
    except ValueError:
        if frozen is not None:prequential.close(root,job['id'],'source_revoked')
        elif job['status']!='blocked' or job.get('reason') not in FINAL_BLOCKS:
            # A member row is gone before the job trained: the job can never train, so a
            # job waiting to be rearmed has nothing to wait for either. It is closed with
            # the reason, and the next plan pins the members that remain.
            queue.block(job['id'],'source_revoked')
            _cycle_event(_project(root,grant),'blocked',cycle=job['id'],reason='source_revoked',failures=job.get('failures'))
        return {'status':'staged_source_revoked','cycle_id':job['id']}
    if sequential:validation=prequential.split(cohort_train,job)
    if job['status']=='blocked':return _blocked_result(root,grant,job)
    if synthetic and sum(len(json.loads(row[3])['candidates']) for row in train)>100:
        return {'status':'synthetic_training_budget_exhausted'}
    return root,queue,job,train,validation,cohort_train,job['family']==continued_family(base_family)


def _train_pinned(root,policy,grant,job,queue,train,validation,cohort_train,*,trainer_factory=None,claim_fd=None,coordination=None,continuation=False):
    from .shared_cases import _case_active
    from .shared_root import _db, read_only_validation
    from .adapter import EDIT_INPUT_VIEW
    from .training_source import stage_authorization, training_cutoff, training_request
    from memvane.runtime.api import admission_policy
    controller,(coord_fd,admission)=coordination
    from .trainer_footprint import record
    # The configured policy, not measured estimates: it is part of the job's identity (``train-intent.json``).
    control={'schema':1,'root':str(controller.root),'policy':admission_policy(policy),
             'namespace':queue.scope,'job_id':job['id']}
    fds=tuple(fd for fd in (claim_fd,coord_fd) if fd is not None)
    grant_sha=proposal_sha256(grant)
    project=_project(root, grant)
    new_train=sum(m['fresh'] for m in job['members'])
    train_sha = _case_evidence(train)
    cycle_id = job['id']
    with _db(root) as db:
        old = db.execute('SELECT status,evidence FROM cycles WHERE cycle_id=?',
                         (cycle_id,)).fetchone()
        if old is None:
            if new_train < policy['batchMin']:
                return {'status': 'waiting_fresh_batch', 'new_train': new_train,
                        'threshold': policy['batchMin']}
            try:
                require_operation(root, policy, 'local_train',
                                  approval_sha256=grant_sha)
            except ValueError as exc:
                return {'status': 'experiment_paused', 'reason': str(exc)[:80]}
            db.execute('INSERT INTO cycles VALUES (?,?,?,?,NULL)',
                (cycle_id, 'training', canonical({
                    'schema_version': 1, 'cohort_id': grant['cohort']['id'],
                    'authorizationSha256': grant_sha,
                    'trainEvidenceSha256': train_sha,
                    'model_input_view': EDIT_INPUT_VIEW}), time.time()))
        elif old[0] not in ('training', 'failed', 'deferred', 'staged', 'staged_evaluated'):
            return {'status': 'cohort_cycle_conflict', 'cycle_id': cycle_id}
    cycles = root / 'cycles'
    cycles.mkdir(mode=0o700, exist_ok=True)
    folder = cycles / cycle_id
    folder.mkdir(mode=0o700, exist_ok=True)
    artifact = folder / 'candidate.artifact'
    incumbent = Path(policy['baseArtifact'])
    base_sha = _hash(incumbent)
    if old and old[0] in ('staged', 'staged_evaluated'):
        stage = json.loads(old[1])
        if (stage.get('trainEvidenceSha256') != train_sha
                or stage.get('authorizationSha256') != stage_authorization(grant_sha, stage)
                or stage.get('baseArtifactSha256') != base_sha
                or stage.get('artifactSha256') != _hash(artifact)):
            return {'status': 'staged_artifact_changed', 'cycle_id': cycle_id}
        if stage.get('sourceActiveAtStage') is not True:
            return {'status': 'staged_source_revoked', 'cycle_id': cycle_id}
        if old[0] == 'staged_evaluated':
            return {'status': 'already_staged_evaluated', 'cycle_id': cycle_id,
                    'metrics': stage['metrics']}
    else:
        meta = None
        start = None
        progress = _cursor_step(folder)
        try:
            require_operation(root, policy, 'local_train',
                              approval_sha256=grant_sha)
            trainer = _trainer(policy, trainer_factory,root=root,control=control,fds=fds,coordination_fd=coord_fd)
            with read_only_validation(), _db(root) as db:
                request, initializer = training_request(db, artifact, project, incumbent, EDIT_INPUT_VIEW,
                                                        train, train_sha, control, continuation=continuation)
            meta = {'job_id': cycle_id + ':train', 'parent_id': cycle_id,
                    'op': 'laya_train', 'runtime_kind': 'local_trainer',
                    'model_version': 'laya',
                    'source_version': initializer.get('initial_head', {}).get('cycle_id', 'base'),
                    'destination_version': cycle_id}
            telemetry_emit(root / 'job-telemetry.jsonl', 'queued', **meta)
            start = time.monotonic()
            telemetry_emit(root / 'job-telemetry.jsonl', 'started',
                               queue_wait_ms=0, **meta)
            answer, train_resources = _train_once(trainer, request, folder)
            if answer != {'schema_version': 1, 'status': 'trained'}:
                raise ValueError('invalid_shared_train_result')
            record(root, policy, train_resources)  # The next admission's estimate; never raises.
            source_active = all(_case_active(root, (r[7], r[1], r[3]))
                                for r in train)
            stage = {'schema_version': 1, 'cohort_id': grant['cohort']['id'],
                'authorizationSha256': stage_authorization(grant_sha, initializer),
                'trainEvidenceSha256': train_sha,
                'artifactPath': str(artifact), 'artifactSha256': _hash(artifact),
                'baseArtifactSha256': base_sha,
                **initializer,
                'trainingCutoff': training_cutoff(train, initializer),
                'model_input_view': EDIT_INPUT_VIEW,
                'trainCases': [{'projectRoot': row[7], 'requestId': row[1],
                                'inputSha256': row[2]} for row in train],
                'trainResources': train_resources,
                'sourceActiveAtStage': source_active,
                'publication': 'forbidden_without_separate_apply_authorization'}
            with _db(root) as db:
                latest, _ = training_and_validation(db, project, grant, job)
                if _case_evidence(queue.rows(job, latest)) != train_sha:
                    stage['sourceActiveAtStage'] = False
                db.execute("UPDATE cycles SET status='staged',evidence=? "
                           "WHERE cycle_id=? AND status IN ('training','failed','deferred')",
                           (canonical(stage), cycle_id))
                if stage['sourceActiveAtStage']:
                    for row in train:
                        db.execute("UPDATE cases SET trained_cycle=? WHERE "
                            "project_key=? AND request_id=? AND input_sha256=? "
                            "AND status='gold' AND use_state='active' "
                            "AND trained_cycle IS NULL",
                            (cycle_id, row[0], row[1], row[2]))
                    queue.complete(cycle_id, db=db)
                else:
                    db.execute("UPDATE learning_jobs SET status='blocked',reason='source_revoked' WHERE job_id=?",(cycle_id,))
            telemetry_emit(root / 'job-telemetry.jsonl', 'finished',
                status='success', run_ms=(time.monotonic() - start) * 1000,
                resources=train_resources, **meta)
            _cycle_event(project, 'trained', cycle=cycle_id, trainCases=len(train))
            if not stage['sourceActiveAtStage']:
                return {'status': 'staged_source_revoked',
                        'cycle_id': cycle_id}
        except Exception as exc:
            deferred = isinstance(exc, ResourceDeferred)
            if deferred:
                record_resource_defer(root, exc.report, reason=str(exc))
            from .trainer_footprint import record_limit
            fenced = deferred and record_limit(root, policy, cycle_id, exc)
            # A time limit or a yield after the cursor moved is one slice of the work, not a
            # failed attempt (less work is left, however the slice ended): resumed from the cursor.
            advanced = (deferred or str(exc) == 'trainer_timeout') and _cursor_step(folder) > progress
            deferred = deferred or advanced
            if meta is not None and start is not None:
                telemetry_emit(root / 'job-telemetry.jsonl', 'finished',
                    status='failure', run_ms=(time.monotonic() - start) * 1000,
                    error_type=type(exc).__name__, **meta)
            with _db(root) as db:
                db.execute("UPDATE cycles SET status=?,evidence=? "
                           "WHERE cycle_id=? AND status IN ('training','failed','deferred')",
                    ('deferred' if deferred and not fenced else 'failed', canonical({'reason': str(exc)[:80],
                                'authorizationSha256': grant_sha,
                                'trainEvidenceSha256': train_sha}), cycle_id))
            if fenced:
                return _block_over_cap(root, grant, queue, cycle_id)
            delay = _requeue_after_trainer(queue, cycle_id, exc, deferred=deferred, advanced=advanced)
            if not deferred:
                # A deferral gets the worker's own row; a failure names the trainer's frames.
                _cycle_event(project, 'failed', cycle=cycle_id, reason=str(exc)[:80],
                             errorSite=getattr(exc, 'error_site', None))
            return {'status': 'deferred_resource' if deferred else 'failed', 'reason': str(exc)[:80],
                    'cycle_id': cycle_id, **({'retryInSeconds': delay} if deferred and delay is not None else {})}
    return _evaluate_staged(root,policy,grant,job,stage,train,validation,cohort_train,
        trainer_factory=trainer_factory,coordination=coordination)


def _requeue_after_trainer(queue, cycle_id, exc, *, deferred, advanced):
    """Close or defer the job a trainer attempt left; the retry delay it took, if any."""
    from memvane.runtime.types import WakeRetry
    from .learning_queue import PROGRESS_SECONDS, unrepeatable
    final=None if deferred else unrepeatable(str(exc)[:80])
    # A slice that moved comes back after the progress wait; a trainer deferral after its own delay.
    delay=(PROGRESS_SECONDS if advanced else WakeRetry.from_resource(exc).delay
           if isinstance(exc, ResourceDeferred) else None)
    if final:queue.block(cycle_id,final)  # the same again: closed, not rearmed
    else:queue.defer(cycle_id,'trainer_progress' if advanced else 'resource' if deferred else 'trainer_failed',
                     failure=not deferred,delay=delay)
    return delay


def _evaluate_staged(root,policy,grant,job,stage,train,validation,cohort_train,*,trainer_factory,coordination):
    from .evaluation_queue import EvaluationQueue
    from memvane.runtime.api import admission_policy
    from .shared_queue import _predict
    from .shared_cases import _case, _case_active
    from .shared_root import _db, read_only_validation
    from .adapter import EDIT_INPUT_VIEW
    from .training_source import comparison_holdout
    cycle_id=job['id'];project=_project(root, grant);grant_sha=proposal_sha256(grant)
    with read_only_validation(), _db(root) as db:
        validation = comparison_holdout(db, root, project, stage, validation)
    try:require_operation(root,policy,'quality_evaluate',approval_sha256=grant_sha)
    except ResourceDeferred as exc:return {'status':'staged_evaluation_deferred','cycle_id':cycle_id,'reason':str(exc)}
    except ValueError:return {'status':'staged_authorization_expired','cycle_id':cycle_id}
    queue=EvaluationQueue(root)
    pin=digest(canonical([stage[k] for k in ('trainEvidenceSha256','artifactSha256','authorizationSha256','baseArtifactSha256','trainCases')]))
    evaluation=queue.ensure(cycle_id,pin,_case_evidence(validation))
    controller,(coord_fd,_)=coordination
    control={'schema':1,'root':str(controller.root),'policy':admission_policy(policy),'namespace':job['namespace'],'job_id':evaluation['id']}
    folder=root/'cycles'/cycle_id;incumbent=Path(policy['baseArtifact'])
    from .candidate_apply import INCUMBENT_DAMAGED
    with queue.claim(evaluation['id']) as claim:
        if claim is None:
            if evaluation['status']=='waiting_quality':
                from .prequential import min_nonempty_validation
                _,empty,tf,vf=_quality_ready(train,validation,grant['cohort'],
                    min_nonempty=min_nonempty_validation(grant))
                return {'status':'staged_waiting_quality_cohort','cycle_id':cycle_id,
                    'train':len(train),'validation':len(validation),'train_families':tf,
                    'validation_families':vf,'empty_validation':empty,
                    'required_train':grant['cohort']['minQualityTrainCases'],
                    'required_validation':grant['cohort']['minValidationCases']}
            return {'status':'staged_evaluation_deferred','cycle_id':cycle_id}
        result=_evaluate_impl(root,policy,grant,stage,train,validation,cohort_train,
            cycle_id=cycle_id,project=project,grant_sha=grant_sha,folder=folder,job=job,
            incumbent=incumbent,trainer_factory=trainer_factory,control=control,
            fds=(claim,coord_fd),coord_fd=coord_fd,
            quality_epoch=digest(canonical([evaluation['id'],queue.get(evaluation['id'])['attempts']])))
        status=result['status']
        if status=='staged_evaluated':queue.finish(evaluation['id'],'completed')
        elif status=='staged_waiting_quality_cohort':queue.finish(evaluation['id'],'waiting_quality')
        elif status=='staged_evaluation_deferred' and result.get('reason')==INCUMBENT_DAMAGED:
            queue.finish(evaluation['id'],'blocked',INCUMBENT_DAMAGED)  # no later attempt can change those bytes
        elif status=='staged_evaluation_deferred':queue.defer(evaluation['id'],result.get('reason','resource'),failure=result.get('failure',False))
        # The evaluated rows moved under the attempt, or the approval is being replaced:
        # nothing about the candidate is decided. Asked again; renewal closes what it replaces.
        elif status in ('staged_cohort_changed','staged_authorization_expired'):queue.defer(evaluation['id'],status)
        else:queue.finish(evaluation['id'],'blocked',status)
        return result


def evaluate_pending(root,policy,cycle_id,*,trainer_factory=None,coordinator=None):
    """Quality-only recovery: never reserves or calls a training operation."""
    from memvane.runtime.api import preparation
    from memvane.runtime.api import resource_report
    from memvane.runtime.api import coordinator as Coordinator
    try:
        with preparation():prepared=_prepare_evaluation(root,policy,cycle_id)
    except ResourceDeferred as exc:
        return {'status':'staged_evaluation_deferred','cycle_id':cycle_id,'reason':str(exc)}
    if isinstance(prepared,dict):return prepared
    root,grant,queue,job,stage,train,validation,cohort_train,evaluations,evaluation=prepared
    controller=coordinator or Coordinator()
    try:
        from .trainer_footprint import admission_view
        with controller.training(admission_view(root,policy),resource_report(policy,detailed=True)) as lease:
            return _evaluate_staged(root,policy,grant,job,stage,train,validation,cohort_train,
                trainer_factory=trainer_factory,coordination=(controller,lease))
    except ResourceDeferred as exc:
        from memvane.runtime.types import WakeRetry
        retry=WakeRetry.from_resource(exc)
        evaluations.defer(evaluation['id'],'resource',delay=retry.delay)
        return {'status':'staged_evaluation_deferred','cycle_id':cycle_id,'reason':retry.reason,
                'retryInSeconds':retry.delay}



def _prepare_evaluation(root,policy,cycle_id):
    from .shared_cases import _case_active
    from .shared_root import _db, read_only_validation
    from .learning_queue import LearningQueue
    from .evaluation_queue import EvaluationQueue
    from memvane.runtime.api import coordinator as Coordinator
    root=Path(root)
    grant=require_operation(root,policy,'quality_evaluate')
    queue=LearningQueue(root);job=queue.get(cycle_id)
    if job is None or job['approval']!=proposal_sha256(grant):return {'status':'staged_authorization_expired','cycle_id':cycle_id}
    with _db(root) as db:
        old=db.execute('SELECT status,evidence FROM cycles WHERE cycle_id=?',(cycle_id,)).fetchone()
        cohort_train,validation=training_and_validation(db,_project(root, grant),grant,job)
    if old is None or old[0] not in ('staged','staged_evaluated'):return {'status':'evaluation_stage_unavailable','cycle_id':cycle_id}
    from . import prequential
    sequential=prequential.default_teacher_grant(grant)
    from .training_source import comparison_holdout
    stage=json.loads(old[1])
    with read_only_validation(), _db(root) as db:
        validation = comparison_holdout(db, root, _project(root, grant), stage, validation)
    try:train=queue.rows(job,cohort_train)
    except ValueError:
        if not sequential:raise
        train=None
    if (train is None or not stage['sourceActiveAtStage'] or stage['artifactSha256']!=_hash(stage['artifactPath'])
            or stage['baseArtifactSha256']!=_hash(policy['baseArtifact'])
            or any(not _case_active(root,(r[7],r[1],r[3])) for r in train+validation)):
        # A revoked prequential candidate is closed so the next job can be planned.
        if sequential:prequential.close(root,cycle_id,'source_revoked')
        return {'status':'staged_source_revoked','cycle_id':cycle_id}
    if old[0]=='staged_evaluated':
        from .learning_profile import present,require
        refresh=False
        if present(root):
            from .dataset import read_private_json
            profile=require(root,policy,'quality_evaluate');metrics=stage['metrics']
            active=read_private_json(root/'active-checkpoint.json')
            refresh=(not 0<=time.time()-metrics.get('evaluatedAt',0)<=profile['maxQualityAgeSeconds']
                or metrics.get('validationEvidenceSha256')!=_case_evidence(validation)
                or metrics.get('incumbentArtifactSha256')!=active['artifact_sha256'])
        if not refresh:return {'status':'already_staged_evaluated','cycle_id':cycle_id,'metrics':stage['metrics']}
        with _db(root) as db:
            if db.execute("UPDATE cycles SET status='staged' WHERE cycle_id=? AND status='staged_evaluated' AND evidence=?",(cycle_id,old[1])).rowcount!=1:
                return {'status':'staged_cohort_changed','cycle_id':cycle_id}
        EvaluationQueue(root).refresh(cycle_id)
    evaluations=EvaluationQueue(root)
    pin=digest(canonical([stage[k] for k in ('trainEvidenceSha256','artifactSha256','authorizationSha256','baseArtifactSha256','trainCases')]))
    evaluation=evaluations.ensure(cycle_id,pin,_case_evidence(validation))
    return root,grant,queue,job,stage,train,validation,cohort_train,evaluations,evaluation


def _evaluate_impl(root,policy,grant,stage,train,validation,cohort_train,*,cycle_id,project,grant_sha,folder,incumbent,trainer_factory,control,fds,coord_fd,quality_epoch,job=None):
    from .shared_queue import _predict
    from .shared_cases import _case, _case_active
    from .shared_root import _db, read_only_validation
    from .adapter import EDIT_INPUT_VIEW
    from .training_source import comparison_holdout
    artifact=Path(stage['artifactPath'])
    from .learning_profile import present,require
    active_anchor=None
    if present(root):
        require(root,policy,'quality_evaluate')
        from .dataset import read_private_json
        from .candidate_apply import readable
        readable(root);active_anchor=read_private_json(root/'active-checkpoint.json')
        # No evaluation against bytes that are not the pointer's: closed here, before any prediction.
        from .candidate_apply import INCUMBENT_DAMAGED,incumbent_damaged
        if incumbent_damaged(active_anchor):
            return {'status':'staged_evaluation_deferred','cycle_id':cycle_id,'reason':INCUMBENT_DAMAGED,'failure':True}
        incumbent=Path(active_anchor['artifact_path'])
    with read_only_validation(), _db(root) as db:
        validation = comparison_holdout(db, root, project, stage, validation, reference=active_anchor)
    try:
        require_operation(root, policy, 'quality_evaluate',
                          approval_sha256=grant_sha)
    except ResourceDeferred as exc:
        return {'status':'staged_evaluation_deferred','cycle_id':cycle_id,'reason':str(exc)}
    except ValueError:
        return {'status': 'staged_authorization_expired', 'cycle_id': cycle_id}
    from . import prequential
    required_nonempty = prequential.min_nonempty_validation(grant)
    ready, empty, train_families, validation_families = _quality_ready(
        train, validation, grant['cohort'], min_nonempty=required_nonempty)
    if not ready:
        return {'status': 'staged_waiting_quality_cohort', 'cycle_id': cycle_id,
            'train': len(train), 'validation': len(validation),
            'train_families': train_families,
            'validation_families': validation_families,
            'empty_validation': empty,
            'required_train': grant['cohort']['minQualityTrainCases'],
            'required_train_families': grant['cohort']['minTrainFamilies'],
            'required_validation': grant['cohort']['minValidationCases'],
            'required_validation_families':
                grant['cohort']['minValidationFamilies'],
            'required_empty': grant['cohort']['minEmptyValidation'],
            'required_nonempty': required_nonempty,
            'artifact_sha256': stage['artifactSha256']}
    if any(not _case_active(root, (r[7], r[1], r[3]))
           for r in train + validation):
        return {'status': 'staged_source_revoked', 'cycle_id': cycle_id}
    try:
        trainer = _trainer(policy, trainer_factory,root=root,control=control,fds=fds,coordination_fd=coord_fd)
        cases = [_case(row[:6]) for row in validation]
        before, before_resources = _predict(trainer, folder, incumbent, cases,
                                            'staged-incumbent',
                                            input_view=EDIT_INPUT_VIEW,cache_epoch=quality_epoch)
        after, after_resources = _predict(trainer, folder, artifact, cases,
                                          'staged-candidate',
                                          input_view=EDIT_INPUT_VIEW,cache_epoch=quality_epoch)
        require_operation(root, policy, 'quality_evaluate',
                          approval_sha256=grant_sha)
        metrics = {'incumbent': before, 'candidate': after,
                   'validation_questions': len(validation),
                   'empty_validation': empty,
                   'evaluation_scope': 'fresh_candidate_disjoint_edit_cohort',
                   'applied': False, 'evaluatedAt':time.time(),
                   'validationEvidenceSha256':_case_evidence(validation),
                   'incumbentArtifactSha256':_hash(incumbent),
                   'resources': {'incumbent': before_resources,
                                 'candidate': after_resources}}
        with _db(root) as db:
            if active_anchor is not None and read_private_json(root/'active-checkpoint.json')!=active_anchor:
                return {'status':'staged_cohort_changed','cycle_id':cycle_id}
            latest_train, latest_validation = training_and_validation(
                db, project, grant, job)
            latest_validation = comparison_holdout(
                db, root, project, stage, latest_validation, reference=active_anchor)
            if (_case_evidence(latest_train) != _case_evidence(cohort_train)
                    or _case_evidence(latest_validation) !=
                       _case_evidence(validation)):
                return {'status': 'staged_cohort_changed', 'cycle_id': cycle_id}
            if any(not _case_active(root, (r[7], r[1], r[3]))
                   for r in train + validation):
                return {'status': 'staged_source_revoked',
                        'cycle_id': cycle_id}
            if (root / 'experimental-checkpoint.json').exists():
                return {'status': 'existing_trial_requires_review'}
            db.execute("UPDATE cycles SET status='staged_evaluated',evidence=? "
                       "WHERE cycle_id=? AND status='staged'",
                       (canonical({**stage, 'validationCases': [
                           {'projectRoot': row[7], 'requestId': row[1],
                            'inputSha256': row[2]} for row in validation],
                           'metrics': metrics}), cycle_id))
        return {'status': 'staged_evaluated', 'cycle_id': cycle_id,
                'metrics': metrics}
    except Exception as exc:
        return {'status': 'staged_evaluation_deferred', 'cycle_id': cycle_id,
                'reason': str(exc)[:80],'failure':not isinstance(exc,ResourceDeferred)}


def _closed(root,cycle_id):
    from .evaluation_queue import EvaluationQueue
    evaluation=EvaluationQueue(root).get('evaluate:'+cycle_id)
    return evaluation is not None and evaluation['status']=='blocked'


def _cursor_step(folder):
    """Committed optimizer groups of the training cursor under ``folder``; -1 without one."""
    from .dataset import read_private_json
    path=folder/'resume/cursor.json'
    try:
        step=read_private_json(path).get('next_group') if path.exists() else None
    except (OSError,ValueError,AttributeError):
        return -1
    return step if type(step) is int else -1


def _set_aside(artifact):
    """Move a final artifact no record vouches for to a name nothing reads.

    Kept, not deleted: the bytes stay for review. Returns the new path.
    """
    artifact=Path(artifact)
    if artifact.is_symlink() or not artifact.is_file():raise ValueError('learning_completion_uncertain')
    target=artifact.with_name(artifact.name+'.uncertain-'+_hash(artifact)[:12])
    os.replace(artifact,target)
    # Only the newest one is kept: a trainer that keeps stopping here adds no file per stop.
    for older in artifact.parent.glob(artifact.name+'.uncertain-*'):
        if older!=target and older.is_file() and not older.is_symlink():older.unlink()
    return target


def _train_once(trainer,request,folder):
    """A durable completion is reused. A final artifact without one is set aside:
    a finished cursor restores it from its head, anything else trains again."""
    from .dataset import read_private_json
    from .local_cycle import _atomic_json
    from .training_cursor import request_identity, completion,recover_completed
    from .training_source import INITIAL_HEAD, TRAIN_INTENT
    intent = {'schema': 1, 'request_sha256': request_identity(request)}
    if INITIAL_HEAD in request:
        intent[INITIAL_HEAD] = request[INITIAL_HEAD]
    path = folder / TRAIN_INTENT
    if (path.exists() or path.is_symlink()) and read_private_json(path) != intent:
        raise ValueError('learning_train_intent_changed')
    _atomic_json(path,intent)
    done=completion(request)
    if done is not None:return {'schema_version':1,'status':'trained'},{'recovered_completion':True}
    from memvane.runtime.api import preparation
    cursor_path=folder/'resume/cursor.json'
    if cursor_path.exists() or cursor_path.is_symlink():
        with preparation():
            try:recovered=recover_completed(request)
            except ValueError as exc:
                # The cursor is complete and the final bytes are not its head.
                if str(exc)!='learning_completion_uncertain':raise
                _set_aside(request['artifact_path'])
                recovered=recover_completed(request)
            if recovered:return {'schema_version':1,'status':'trained'},{'recovered_cursor':True}
    if Path(request['artifact_path']).exists() or Path(request['artifact_path']).is_symlink():
        _set_aside(request['artifact_path'])
    answer,resources=trainer.call('train',request,folder/'train.json',cwd=folder)
    if answer!={'schema_version':1,'status':'trained'}:raise ValueError('invalid_shared_train_result')
    from .training_cursor import record_completion
    record_completion(request)
    return answer,resources
