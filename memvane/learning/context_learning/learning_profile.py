"""Explicit accepted local preferences/apply scope, never a teacher grant."""
from copy import deepcopy
from pathlib import Path
import fcntl,os,stat,time
from memvane.kernel.atomic_rename import private_state
from .contracts import digest as _digest
from .store import canonical
from .dataset import read_private_json,_json
from .local_cycle import _atomic_json,_safe_file,_hash
from .training_cursor import _sync
from memvane.runtime.api import coordination_lock as _lock
from memvane.learning.types import LEARNING_PROFILE_INSTALL as INSTALL

NAME='learning-profile.json'
RENEWAL='project-learning-renewal.json'
TEACHER_ENABLE='project-teacher-enable.json'
SCHEMA='qmd-local-learning-profile-v1'
CHOICES=('local-auto-apply','local-staged','off')

def digest(value):return _digest(canonical(value))

def present(root):return any((Path(root)/name).exists() or (Path(root)/name).is_symlink() for name in (NAME,INSTALL))

def _settings(project):
    from memvane.settings import api as project_dir, types as project_types
    path=project_dir.settings_path(project) or project_dir.folder(project)/project_types.SETTINGS
    if any(p.is_symlink() for p in (path,*path.parents)):raise ValueError('profile_settings_unsafe')
    info=path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o022 or info.st_size>1024*1024:
        raise ValueError('profile_settings_unsafe')
    value=_json(path.read_bytes())
    if not isinstance(value,dict):raise ValueError('profile_settings_invalid')
    return value

def effective_settings(project):
    """The project's settings file with its machine-local learning blocks (``find_project_config``'s ``localLearning``).

    Profile bindings and default-enrollment preferences read this; writers and
    CAS checks read the file itself (``_settings``).
    """
    from memvane.settings import api as project_dir, types as project_types
    raw=_settings(project)
    found=project_dir.find_project_config(str(project))
    path=project_dir.settings_path(project) or project_dir.folder(project)/project_types.SETTINGS
    if found.get('configPath')!=str(path):return raw
    return project_types.merge_local_learning(raw,found.get('localLearning'))

def local_namespaces(project):
    """The namespaces the settings reader looks in for this project's learning blocks, in precedence order.

    They are the reader's own (``find_project_config``'s ``localLearningRoots``)
    for this project's settings file; none without one.
    """
    from memvane.settings import api as project_dir
    found=project_dir.find_project_config(str(project))
    if found.get('projectRoot')!=str(project):return []
    return [Path(root) for root in found.get('localLearningRoots') or ()]

def _safe_root(project):
    """The settings reader's safe-namespace test for ``project`` (``types.overlay_applies``' ``safe_root``)."""
    from memvane.settings import api as project_dir
    return lambda raw,paths:project_dir.safe_learning_root(raw,project,paths) is not None

def overlaid(parsed,project,settings):
    """``parsed`` with the signed profile ``settings``' learning blocks, by the settings reader's precedence."""
    from memvane.settings import api as project_dir, types as project_types
    normalized=project_dir.normalize_config(parsed,project_types.CURRENT)
    return project_types.with_learning_profile(parsed,normalized,settings,_safe_root(project))

def settings_with(project,row):
    """The file's settings with ``row``'s signed learning blocks, by the settings reader's precedence.

    ``row`` is an accepted profile proposal, e.g. a transaction's CAS-checked
    snapshot: the result does not depend on which profile bytes are on disk.
    The file's opt-outs (``false``) still win.
    """
    return overlaid(_settings(project),project,row.get('settings'))

def drop_foreign_root(settings,project):
    """Drop a configured root that is no usable namespace of ``project`` on this machine (another machine's)."""
    shared=settings.get('sharedLearning')
    if project is None or not isinstance(shared,dict) or not isinstance(shared.get('root'),str):return settings
    from memvane.settings import api as project_dir, types as project_types
    paths=project_dir.normalize_config(settings,project_types.CURRENT).get('collectionPaths',{})
    if project_dir.safe_learning_root(shared['root'],project,paths) is None:shared.pop('root')
    return settings

def settings_target(project,root,current,signed):
    """The settings file activation leaves, or None when it writes nothing.

    A namespace the settings reader finds (``local_namespaces``) is not written
    to the file: the file only gets the signed value of each learning flag it
    already has (its other learning fields stay as they are), and loses fields
    outside the closed learning shape. That holds when the file names no root,
    this root, or a root that is no namespace here. Any other namespace (a
    synthetic fixture, an explicit custom root) still writes the whole signed
    settings, root included.
    """
    from memvane.settings import api as project_dir, types as project_types
    from memvane.settings.types import LEARNING_BLOCK_FIELDS
    normalized=project_dir.normalize_config(current,project_types.CURRENT)
    if (Path(root) not in local_namespaces(project)
            or not project_types.overlay_applies(current,normalized,str(root),_safe_root(project))):
        return None if current==signed else signed
    target=deepcopy(current)
    for key,fields in LEARNING_BLOCK_FIELDS.items():
        block=current.get(key)
        if not isinstance(block,dict):continue
        wanted=signed.get(key,{})
        target[key]={name:(wanted[name] if fields[name] is bool and type(wanted.get(name)) is bool else value)
                     for name,value in block.items() if type(value) is fields.get(name)}
    return None if target==current else target

def _settled(project,root,current,signed):
    """``current`` is the file activation of ``signed`` leaves (nothing left to write)."""
    blocks=('contextLearning','sharedLearning')
    return ({k:v for k,v in current.items() if k not in blocks}=={k:v for k,v in signed.items() if k not in blocks}
            and settings_target(project,root,current,signed) is None)

def binding(settings):
    result={key:deepcopy(settings.get(key)) for key in ('contextLearning','sharedLearning','indexing','collectionPaths')}
    if isinstance(result['contextLearning'],dict):result['contextLearning'].pop('liveSelection',None)
    return result

def _binding_matches(row,current):
    expected=row['settingsBindingSha256']
    if expected==digest(binding(current)):return True
    # Old accepted profiles included the removed key in their signed settings.
    # Only that one key may differ, and the original signed scope must match.
    old=row.get('settings')
    if not isinstance(old,dict):return False
    legacy={key:deepcopy(old.get(key)) for key in ('contextLearning','sharedLearning','indexing','collectionPaths')}
    return expected==digest(legacy) and binding(old)==binding(current)

def recommendation(settings):
    return {'recommended':'local-auto-apply','choices':list(CHOICES),'accepted':False,
            'requires':['prepared local model/runtime and inference identity','separate current local_train/quality_evaluate execution approval','exact project profile acceptance'],
            'capture':'preserve; new default false','existingExplicitFalse':'preserved',
            'teacherPermission':'unchanged','changesApplied':0}

def closed_learning(raw):
    """A settings copy whose learning blocks keep only the closed-shape fields, and the dropped ``block.field`` names."""
    from memvane.settings.types import LEARNING_BLOCK_FIELDS
    cfg=deepcopy(raw);dropped=[]
    for key,fields in LEARNING_BLOCK_FIELDS.items():
        if isinstance(cfg.get(key),dict):
            dropped+=sorted(key+'.'+name for name,value in cfg[key].items() if type(value) is not fields.get(name))
            cfg[key]={name:value for name,value in cfg[key].items() if type(value) is fields.get(name)}
    return cfg,dropped

def require_namespace(project,root):
    """Refuses (``profile_namespace_changed``) when this machine's effective settings name a namespace other than ``root``.

    The profile proposal applies the same rule to the same settings; setup runs
    it before its first write.
    """
    cfg=closed_learning(effective_settings(project))[0]
    if isinstance(cfg.get('sharedLearning'),dict):
        _namespace_rule(cfg,cfg['sharedLearning'],root,project)

def _namespace_rule(cfg,shared,root,project):
    drop_foreign_root(cfg,project)
    if shared.get('root') not in (None,str(root)):raise ValueError('profile_namespace_changed')

def _preferences(raw,root,choice,project=None):
    cfg=deepcopy(raw);learning=cfg.setdefault('contextLearning',{});shared=cfg.setdefault('sharedLearning',{})
    if not isinstance(learning,dict) or not isinstance(shared,dict):raise ValueError('profile_settings_invalid')
    _namespace_rule(cfg,shared,root,project)
    learning.setdefault('capture',False)
    learning.setdefault('autoCycle',choice!='off')
    learning.pop('liveSelection',None)
    shared.setdefault('enabled',choice!='off');shared['root']=str(root);shared['profile']=SCHEMA
    if choice=='off':
        learning['autoCycle']=False;shared['enabled']=False
    enabled=cfg.get('indexing') is not False and shared['enabled'] is True and learning['autoCycle'] is True and choice!='off'
    apply=(enabled and choice=='local-auto-apply' and shared.get('autoApply') is not False)
    shared['autoApply']=apply
    return cfg,enabled,apply

def proposal(project,root,*,choice,mode,expires_at_unix_ms,enable_learning=False,
             staged_no_selection=False):
    project=Path(project);root=Path(root)
    if (choice not in CHOICES or mode not in ('new','preserve') or not project.is_absolute()
            or any(p.is_symlink() for p in (project,root,*project.parents,*root.parents))):raise ValueError('profile_scope_invalid')
    project=project.resolve(strict=True);root=private_state(root.resolve(strict=True))
    raw=_settings(project)
    if mode=='new' and any(key in raw for key in ('contextLearning','sharedLearning')):
        raise ValueError('profile_existing_settings_require_preserve')
    from .project_scope import MAX_LIFETIME_MS, DEFAULT_LIFETIME_MS
    lifetime=MAX_LIFETIME_MS
    if type(expires_at_unix_ms)is int and expires_at_unix_ms>time.time()*1000+lifetime:
        from memvane.learning.default_enrollment import authorized
        if authorized(project,root):lifetime=DEFAULT_LIFETIME_MS
    if type(expires_at_unix_ms)is not int or not time.time()*1000<expires_at_unix_ms<=time.time()*1000+lifetime:
        raise ValueError('profile_expiry_invalid')
    from .project_scope import present as general_scope_present
    if type(enable_learning)is not bool or (enable_learning and not general_scope_present(root)):
        raise ValueError('profile_explicit_enable_scope_required')
    if type(staged_no_selection)is not bool or (staged_no_selection and
            (choice!='local-staged' or not enable_learning)):
        raise ValueError('profile_staged_scope_required')
    # Settings accept only the closed learning shape; the plan shows what it leaves out.
    # This machine's current choices (the file with its local profile); new/preserve is judged on the file.
    preferences,dropped=closed_learning(effective_settings(project))
    if enable_learning:
        preferences.setdefault('contextLearning',{}).update(capture=True,autoCycle=True)
        preferences.setdefault('sharedLearning',{})['enabled']=True
    cfg,train,apply=_preferences(preferences,root,choice,project)
    from .shared_root import _policy,_safe_root
    from memvane.settings import api as config
    # A namespace cannot be a source collection or another project's store.
    from memvane.settings import types as project_types
    if cfg['sharedLearning']['enabled'] and _safe_root(config.normalize_config(cfg,project_types.CURRENT),project)!=root:
        raise ValueError('profile_namespace_invalid')
    policy=_policy(root)
    from .runtime_authorization import require_operation,proposal_sha256
    from .adapter import model_identity
    from .inference_identity import code_identity
    grant=require_operation(root,policy,'quality_evaluate')
    if train:require_operation(root,policy,'local_train')
    if grant.get('projectRoot')!=str(project):raise ValueError('profile_project_changed')
    from .project_scope import SCOPE
    minimum=(max(policy['batchMin'],grant['cohort']['minTrainCases']) if grant.get('scope')==SCOPE
             else max(policy['batchMin'],grant['cohort']['minQualityTrainCases']) if apply else policy['batchMin'])
    if apply and policy['batchMax']<minimum:raise ValueError('profile_quality_batch_budget_required')
    return {'schema':SCHEMA,'projectRoot':str(project),'namespaceRoot':str(root),
            'choice':choice,'mode':mode,'localTrain':train,'autoApply':apply,
            'minFreshTrainCases':minimum,
            'operations':(['local_train'] if train else [])+['quality_evaluate']+(['apply'] if apply else []),
            'runtimeApprovalSha256':proposal_sha256(grant),'policySha256':_hash(root/'shared-policy.json'),
            'livePolicySha256':_hash(root/'live-selector.json'),'trainerArgv':policy['trainerArgv'],
            'modelIdentitySha256':model_identity(policy['trainerArgv'][2]),'view':policy['modelInputView'],
            'codeSha256':code_identity(),'expiresAtUnixMs':expires_at_unix_ms,'maxQualityAgeSeconds':3600,
            'sourceSettingsSha256':digest(raw),'settings':cfg,'droppedLearningFields':dropped,
            'settingsBindingSha256':digest(binding(cfg))}

def _pending(root):
    if os.path.lexists(Path(root)/RENEWAL):raise ValueError('profile_renewal_pending')
    if os.path.lexists(Path(root)/TEACHER_ENABLE):raise ValueError('project_scope_teacher_enable_pending')

def _check_scope(row,root,policy,operation,*,settings=True):
    _pending(root)
    from .runtime_authorization import require_operation,proposal_sha256
    from .adapter import model_identity
    from .inference_identity import code_identity
    grant=require_operation(root,policy,'local_train' if operation=='local_train' else 'quality_evaluate')
    trainer=row['trainerArgv']
    from .project_scope import single_host
    if single_host(grant.get('operations')) and len(trainer)==len(policy['trainerArgv'])==3:
        trainer=[trainer[0],policy['trainerArgv'][1],trainer[2]]
    if (row['schema']!=SCHEMA or row['namespaceRoot']!=str(Path(root).resolve())
            or row['projectRoot']!=grant.get('projectRoot') or row['runtimeApprovalSha256']!=proposal_sha256(grant)
            or trainer!=policy['trainerArgv'] or row['view']!=policy['modelInputView']
            or row['modelIdentitySha256']!=model_identity(policy['trainerArgv'][2])
            or row['codeSha256']!=code_identity() or row['policySha256']!=_hash(Path(root)/'shared-policy.json')
            or row['livePolicySha256']!=_hash(Path(root)/'live-selector.json')
            or time.time()*1000>=row['expiresAtUnixMs'] or operation not in row['operations']):
        raise ValueError('profile_scope_changed_or_revoked')
    if settings and not _binding_matches(row,effective_settings(row['projectRoot'])):
        raise ValueError('profile_settings_changed')
    return row

def require(root,policy,operation):
    _pending(root)
    envelope=read_private_json(Path(root)/NAME);row=envelope['proposal']
    if envelope!={'acceptedSha256':digest(row),'proposal':row}:raise ValueError('profile_acceptance_invalid')
    return _check_scope(row,root,policy,operation)

def selection_enabled(root,project):
    """Cheap preference binding; inference has its own full identity checks."""
    _pending(root)
    envelope=read_private_json(Path(root)/NAME);row=envelope['proposal']
    if (envelope!={'acceptedSha256':digest(row),'proposal':row} or row['schema']!=SCHEMA
            or row['namespaceRoot']!=str(root) or row['projectRoot']!=str(project)
            or time.time()*1000>=row['expiresAtUnixMs'] or row['choice']=='off'
            or row['settings'].get('indexing') is False
            or not _binding_matches(row,effective_settings(project))):raise ValueError('profile_settings_changed')
    return (row['choice']=='local-auto-apply'
            and row['settings']['sharedLearning'].get('autoApply') is True
            and row['settings']['sharedLearning']['enabled'] is True)

def selection_root(cfg,project):
    from .shared_root import _safe_root
    if cfg.get('sharedLearning',{}).get('profile')!=SCHEMA:return None
    root=_safe_root(cfg,project)
    if root is None or not selection_enabled(root,project):return None
    return root

def activate(project,root,*,accepted_sha256,choice,mode,expires_at_unix_ms,
             enable_learning=False,staged_no_selection=False,fault=lambda _:None):
    root=private_state(Path(root));project=Path(project).resolve(strict=True)
    # This same project settings lock is used by setup/install writers.
    from memvane.settings.api import settings_lock
    with settings_lock(project):
        fd=_lock(root/'learning-profile.lock')
        try:
            fcntl.flock(fd,fcntl.LOCK_EX)
            path=root/INSTALL
            old=read_private_json(path) if path.exists() or path.is_symlink() else None
            if old and old['acceptedSha256']==accepted_sha256:
                row=old['proposal']
                if (digest(row)!=accepted_sha256 or (row['choice'],row['mode'],row['expiresAtUnixMs'])!=(choice,mode,expires_at_unix_ms)
                        or (enable_learning and row['settings']['contextLearning'].get('capture') is not True)
                    or (staged_no_selection and row['autoApply'] is not False)):
                    raise ValueError('profile_acceptance_changed')
            else:
                row=proposal(project,root,choice=choice,mode=mode,expires_at_unix_ms=expires_at_unix_ms,
                    enable_learning=enable_learning,staged_no_selection=staged_no_selection)
                if accepted_sha256!=digest(row):raise ValueError('profile_acceptance_required')
            from .shared_root import _policy
            if row['projectRoot']!=str(project) or row['namespaceRoot']!=str(root):raise ValueError('profile_scope_invalid')
            _check_scope(row,root,_policy(root),'quality_evaluate',settings=False)
            current=_settings(project)
            if digest(current)!=row['sourceSettingsSha256'] and not _settled(project,root,current,row['settings']):
                raise ValueError('profile_settings_cas_conflict')
            target=settings_target(project,root,current,row['settings'])
            record={'acceptedSha256':accepted_sha256,'proposal':row,'phase':'intent'}
            _atomic_json(path,record);_sync(root);fault('intent')
            from memvane.settings import api as project_dir, types as project_types
            folder=project_dir.folder(project)
            if target is not None:
                _atomic_json(folder/project_types.SETTINGS,target);_sync(folder)
            record['phase']='settings_written';_atomic_json(path,record);_sync(root);fault('settings_written')
            _atomic_json(root/NAME,{'acceptedSha256':accepted_sha256,'proposal':row});_sync(root);fault('profile_written')
            record['phase']='activated';_atomic_json(path,record);_sync(root)
            return {'status':'learning_profile_selected','acceptedSha256':accepted_sha256,'localTrain':row['localTrain'],'autoApply':row['autoApply'],'teacherPermission':'unchanged'}
        finally:os.close(fd)
