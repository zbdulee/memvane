"""Shared-learning root validation, policy, consent and SQLite state."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from memvane.kernel.errors import _query_only_uri

from .bundle_adapter import adapter_path
from .dataset import read_private_json
from .store import canonical

POLICY_NAME = "shared-policy.json"
DATABASE_NAME = "shared-learning.sqlite3"
SCHEMA = "qmd-shared-learning-v1"
STATUSES = ("awaiting_local", "queued", "first_running", "first_done", "second_running",
            "gold", "pending_review", "failed")
REVIEWED_ADAPTER_SHA256 = '1509e6833ba8b2ca23d6e7811173d268c09b16005a2b3d9f9f2838c9ae23bf5e'


def inference_argv(policy, operation):
    """Resolve the reviewed installed adapter for edit inference only."""
    if operation not in ('segment', 'predict'):
        raise ValueError('invalid_shared_inference_operation')
    argv = policy.get('trainerArgv') if isinstance(policy, dict) else None
    current = adapter_path()
    if (not isinstance(argv, list) or len(argv) != 3
            or any(not isinstance(value, str) or not Path(value).is_absolute()
                   for value in argv)):
        raise ValueError('invalid_shared_inference_command')
    from .adapter import EDIT_INPUT_VIEW, _read_json
    if policy.get('modelInputView') != EDIT_INPUT_VIEW:
        raise ValueError('historical_inference_view_unverified')
    try:
        config = _read_json(Path(argv[2]) / 'rl_agent_config.json')
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError('historical_inference_view_unverified') from exc
    if (not isinstance(config, dict)
            or config.get('encoder') != 'jhu-clsp/mmBERT-base'
            or (config.get('max_len'), config.get('head_max_len')) != (1024, 256)):
        raise ValueError('historical_inference_view_unverified')
    try:
        info = current.lstat()
        trusted_current = (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                           and info.st_nlink == 1 and
                           hashlib.sha256(current.read_bytes()).hexdigest()
                           == REVIEWED_ADAPTER_SHA256)
    except OSError:
        trusted_current = False
    if not trusted_current:
        raise ValueError('historical_inference_adapter_unverified')
    if Path(argv[1]) != current.resolve():
        raise ValueError('historical_inference_adapter_unverified')
    return list(argv)

def _safe_root(config, project):
    opts = config.get("sharedLearning", {})
    if not isinstance(opts, dict) or opts.get("enabled") is not True:
        return None
    from memvane.settings.api import safe_learning_root
    return safe_learning_root(opts.get("root"), project, config.get("collectionPaths", {}))


def _policy(root, *, capture=False):
    """The validated shared policy, bound to its execution grant when one exists.

    ``capture`` (``enqueue`` only) passes the default-teacher enable fence
    (``project_scope_teacher_enable_pending``): new captures keep queueing
    while the transaction is pending (plan §5-6). That policy carries no
    grant and runs nothing; every other caller is still refused.
    """
    root = _validated_root(root)
    path = root / POLICY_NAME
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing_shared_policy")
    value = read_private_json(path)
    keys = {"schema", "enabled", "goldModel", "maxGoldCalls", "batchMin",
            "batchMax", "targetExact", "trainerArgv", "baseArtifact",
            "maxRssMib", "minAvailableMib", "maxLoadPerCpu",
            "safetySeconds", "experimental"}
    if not isinstance(value, dict) or not keys <= set(value) or set(value) - keys - {'modelInputView', 'adaptiveMemory', 'targetHeadroomFraction'} or value["schema"] != SCHEMA or value["enabled"] is not True:
        raise ValueError("invalid_shared_policy")
    if ('targetHeadroomFraction' in value and
            (type(value['targetHeadroomFraction']) not in (int,float) or
             not .1<=value['targetHeadroomFraction']<=.5)):
        raise ValueError('invalid_shared_headroom')
    if not isinstance(value["goldModel"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value["goldModel"]):
        raise ValueError("invalid_gold_model")
    if value["maxGoldCalls"] is None:
        raise ValueError("invalid_shared_budget")
    for key, minimum, maximum in (("batchMin", 2, 100),
                                  ("batchMax", 2, 500), ("maxRssMib", 512, 65536),
                                  ("minAvailableMib", 128, 65536), ("safetySeconds", 60, 3600)):
        if type(value[key]) is not int or not minimum <= value[key] <= maximum:
            raise ValueError("invalid_shared_budget")
    if (type(value["maxGoldCalls"]) is not int
            or not 2 <= value["maxGoldCalls"] <= 1000):
        if value["maxGoldCalls"] != 0:
            raise ValueError("invalid_shared_budget")
        # Zero is reserved for an exact teacher-free QA transaction. The
        # installing phase is needed while profile.activate calls _policy;
        # runtime use still requires the activated phase in synthetic_local_only.
        from memvane.learning import project_learning_setup
        path = root / project_learning_setup.NAME
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid_shared_budget")
        setup = read_private_json(path)
        plan = setup.get("plan") if isinstance(setup, dict) else None
        if (not isinstance(plan, dict)
                or setup.get("phase") not in ("installing", "activated")
                or plan.get("mode") != project_learning_setup.SYNTHETIC_STAGED
                or setup.get("acceptedSha256") != project_learning_setup.proposal_sha256(plan)
                or plan.get("policy") != value
                or plan.get("teacherConsent") is not None
                or (root / "project-teacher-consent.json").exists()):
            raise ValueError("invalid_shared_budget")
    if value["batchMax"] < value["batchMin"] or type(value["targetExact"]) not in (int, float) or not .5 <= value["targetExact"] <= 1:
        raise ValueError("invalid_shared_cadence")
    if type(value["maxLoadPerCpu"]) not in (int, float) or not .1 <= value["maxLoadPerCpu"] <= 4:
        raise ValueError("invalid_shared_load")
    argv = value["trainerArgv"]
    adapter = adapter_path().resolve()
    general_grant=None
    fenced=False
    from . import project_scope
    if project_scope.present(root):
        from .runtime_authorization import active
        try:
            general_grant=active(root,value,adapter,reviewed_adapter_sha256=REVIEWED_ADAPTER_SHA256)
        except ValueError as exc:
            if not capture or str(exc)!='project_scope_teacher_enable_pending':raise
            # Capture runs no trainer: only the argv shape is checked under the fence.
            fenced=True
    if (not isinstance(argv, list) or len(argv) != 3
            or any(not isinstance(x, str) or not Path(x).is_absolute() for x in argv)
            or (Path(argv[1]).resolve() != adapter
                and not general_grant and not fenced)):
        raise ValueError("invalid_shared_trainer")
    if 'adaptiveMemory' in value:
        from memvane.runtime.api import memory_validate as validate
        validate(value['adaptiveMemory'])
    if 'modelInputView' in value:
        from .adapter import EDIT_INPUT_VIEW, _read_json
        if value['modelInputView'] != EDIT_INPUT_VIEW:
            raise ValueError('invalid_shared_model_input_view')
        try:
            config = _read_json(Path(argv[2]) / 'rl_agent_config.json')
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise ValueError('invalid_shared_multilingual_model') from exc
        if (config.get('encoder') != 'jhu-clsp/mmBERT-base'
                or (config.get('max_len'), config.get('head_max_len')) != (1024, 256)):
            raise ValueError('invalid_shared_multilingual_model')
    if not isinstance(value["baseArtifact"], str) or not Path(value["baseArtifact"]).is_absolute() or value["experimental"] is not True:
        raise ValueError("invalid_shared_artifact")
    # Historical isolated/derived preflights run inside read_only_validation
    # and bind the immutable on-disk argv. They must not inherit a separate
    # execution approval used by the normal automatic worker.
    if _READ_ONLY_VALIDATION.get() or fenced:
        return value
    from .runtime_authorization import active
    grant = general_grant or active(root, value, adapter,
                   reviewed_adapter_sha256=REVIEWED_ADAPTER_SHA256)
    if grant is None:
        return value
    return {**value, 'trainerArgv': [value['trainerArgv'][0], str(adapter),
                                    value['trainerArgv'][2]],
            '_runtime_authorization_v2': True}


@contextmanager
def _db(root, *, home=None):
    path = Path(root) / DATABASE_NAME
    if _READ_ONLY_VALIDATION.get():
        if path.is_symlink() or not path.is_file():raise ValueError('unsafe_shared_database')
        info=path.stat()
        if info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o077:raise ValueError('unsafe_shared_database')
        with closing(sqlite3.connect(_query_only_uri(path),uri=True,timeout=1)) as db:
            db.execute('PRAGMA query_only=ON');yield db
        return
    with _db_at(path) as db:
        yield db


_READ_ONLY_VALIDATION = ContextVar('qmd_shared_read_only_validation', default=False)


@contextmanager
def read_only_validation():
    """Make nested synthetic validators query the existing DB without DDL."""
    token = _READ_ONLY_VALIDATION.set(True)
    try:
        yield
    finally:
        _READ_ONLY_VALIDATION.reset(token)


@contextmanager
def _db_at(path):
    if path.is_symlink():
        raise ValueError("unsafe_shared_database")
    if path.exists():
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("unsafe_shared_database")
    new = not path.exists()
    db = sqlite3.connect(path, timeout=1)
    if new:
        os.chmod(path, 0o600)
    if db.execute('PRAGMA user_version').fetchone()[0] == 2:
        db.execute('PRAGMA foreign_keys=ON')
    db.execute("PRAGMA busy_timeout=1000")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("CREATE TABLE IF NOT EXISTS cases (project_key TEXT NOT NULL, project_root TEXT NOT NULL, request_id TEXT NOT NULL, input_sha256 TEXT NOT NULL, sample TEXT NOT NULL, bodies TEXT NOT NULL, corpus_fingerprint TEXT NOT NULL, captured_at REAL NOT NULL, split TEXT NOT NULL, family_keys TEXT NOT NULL, use_state TEXT NOT NULL, status TEXT NOT NULL, first TEXT, second TEXT, gold TEXT, error TEXT, trained_cycle TEXT, PRIMARY KEY(project_key,request_id))")
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS cycles (cycle_id TEXT PRIMARY KEY, status TEXT NOT NULL, evidence TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL)")
    db.execute("CREATE TABLE IF NOT EXISTS observations (cycle_id TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(cycle_id,evidence_sha256))")
    db.execute("CREATE TABLE IF NOT EXISTS families (family_key TEXT PRIMARY KEY, split TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS experiment_calls (call_key TEXT PRIMARY KEY, kind TEXT NOT NULL, episode INTEGER NOT NULL, reserved_at REAL NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS experiment_cycles (cycle_id TEXT PRIMARY KEY, reserved_at REAL NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS experiment_invocations (call_key TEXT PRIMARY KEY, input_sha256 TEXT NOT NULL, state TEXT NOT NULL, output_sha256 TEXT, detail TEXT, FOREIGN KEY(call_key) REFERENCES experiment_calls(call_key))")
    db.execute("CREATE TABLE IF NOT EXISTS experiment_generated (entry_id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, episode INTEGER NOT NULL, slot INTEGER NOT NULL, relative_path TEXT NOT NULL, sha256 TEXT NOT NULL, prior_sha256 TEXT, recorded_at REAL NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS experiment_repairs (call_key TEXT PRIMARY KEY, old_entry_id INTEGER NOT NULL, old_sha256 TEXT NOT NULL, backup_path TEXT NOT NULL, state TEXT NOT NULL, desired_sha256 TEXT, response_sha256 TEXT, resources TEXT, new_entry_id INTEGER, detail TEXT, reserved_at REAL NOT NULL, completed_at REAL)")
    db.execute("CREATE TABLE IF NOT EXISTS experiment_pending_final (episode INTEGER PRIMARY KEY, draft TEXT NOT NULL, reviewed TEXT, source_sha256 TEXT NOT NULL, materialized_sha256 TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS experiment_query_tickets (call_key TEXT PRIMARY KEY, episode INTEGER NOT NULL, slot INTEGER NOT NULL, prompt_sha256 TEXT NOT NULL, source_id TEXT NOT NULL, source_sha256 TEXT NOT NULL, request_id TEXT UNIQUE, input_sha256 TEXT, candidate_sha256 TEXT, FOREIGN KEY(call_key) REFERENCES experiment_calls(call_key))")
    db.execute("CREATE TABLE IF NOT EXISTS experiment_final (id INTEGER PRIMARY KEY CHECK(id=1), status TEXT NOT NULL, pointer_sha256 TEXT NOT NULL, cases_sha256 TEXT NOT NULL, result TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS edit_tickets (ticket_id TEXT PRIMARY KEY, project_root TEXT NOT NULL, story_root TEXT NOT NULL, relative_path TEXT NOT NULL, episode INTEGER NOT NULL, approval_sha256 TEXT NOT NULL, parent_approval_sha256 TEXT NOT NULL, before_sha256 TEXT, after_sha256 TEXT, document_sha256 TEXT NOT NULL, source_side TEXT NOT NULL, source_start INTEGER NOT NULL, segment_start INTEGER NOT NULL, segment_end INTEGER NOT NULL, segment_sha256 TEXT NOT NULL, event_json TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL, tool_use_id TEXT NOT NULL, operation TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, request_id TEXT UNIQUE, input_sha256 TEXT, candidate_sha256 TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS source_card_versions (registration_id TEXT PRIMARY KEY, project_root TEXT NOT NULL, story_root TEXT NOT NULL, source_path TEXT NOT NULL, source_sha256 TEXT NOT NULL, source_bytes BLOB NOT NULL, source_ticket_id TEXT NOT NULL UNIQUE, source_ticket_sha256 TEXT NOT NULL, card_path TEXT NOT NULL, card_sha256 TEXT NOT NULL, card_bytes BLOB NOT NULL, card_ticket_id TEXT NOT NULL UNIQUE, card_ticket_sha256 TEXT NOT NULL, generation_method TEXT NOT NULL, index_ack TEXT NOT NULL, registered_at REAL NOT NULL, UNIQUE(card_path,card_sha256))")
    db.execute("CREATE TABLE IF NOT EXISTS topical_worker_versions (registration_id TEXT PRIMARY KEY, project_root TEXT NOT NULL, story_root TEXT NOT NULL, card_path TEXT NOT NULL, card_sha256 TEXT NOT NULL, card_bytes BLOB NOT NULL, generation_id TEXT NOT NULL, card_id TEXT NOT NULL, source_snapshots TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, attestation_sha256 TEXT NOT NULL, publication_sha256 TEXT NOT NULL, scope_policy_sha256 TEXT NOT NULL, provider_receipts_sha256 TEXT NOT NULL, index_ack TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('active','retired')), registered_at REAL NOT NULL, UNIQUE(card_path,card_sha256))")
    db.execute("CREATE TABLE IF NOT EXISTS synthetic_source_inventory (relative_path TEXT PRIMARY KEY, sha256 TEXT, recorded_at REAL NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS synthetic_source_events (event_id TEXT PRIMARY KEY, relative_path TEXT NOT NULL, operation TEXT NOT NULL, before_sha256 TEXT, after_sha256 TEXT, state TEXT NOT NULL, recorded_at REAL NOT NULL, processed_at REAL)")
    db.execute("CREATE TABLE IF NOT EXISTS synthetic_retired_cards (relative_path TEXT NOT NULL, sha256 TEXT NOT NULL, archive_relative TEXT NOT NULL, source_event_id TEXT NOT NULL, source_refs TEXT NOT NULL, state TEXT NOT NULL, recorded_at REAL NOT NULL, PRIMARY KEY(relative_path,sha256))")
    try:
        with db:
            yield db
    finally:
        db.close()


def _project_key(project):
    return hashlib.sha256(str(Path(project).resolve()).encode()).hexdigest()


def _consent(root, project, *, strict=False):
    """Owner-private grant is independent of repository-controlled settings."""
    root, project = Path(root).resolve(), Path(project).resolve()
    path = root / "consents" / (_project_key(project) + ".json")
    if path.is_symlink() or not path.is_file():
        return False
    try:
        value = read_private_json(path)
        # Exactly the default-local (False) or default-teacher (True) shape;
        # bool type checks keep 0/1 from comparing equal to False/True.
        return (isinstance(value, dict)
                and all(type(value.get(key)) is bool
                        for key in ("capture", "localTraining", "externalTeacher"))
                and value == {"schema": "qmd-shared-consent-v1",
                              "projectRoot": str(project), "sharedRoot": str(root),
                              "capture": True, "localTraining": True,
                              "externalTeacher": value["externalTeacher"]})
    except (ValueError, OSError):
        if strict:raise
        return False


def _current_config(root, project, *, strict=False):
    if not (_consent(root, project, strict=True) if strict else _consent(root, project)):
        return None
    try:
        from memvane.settings import api as qmd_config
        found = qmd_config.find_project_config(str(project))
        cfg = found["config"]
        shared = cfg.get("sharedLearning", {})
        if (found["configFormat"] != "auto-context-dir"
                or Path(found["projectRoot"]).resolve() != Path(project).resolve()
                or shared.get("enabled") is not True
                or Path(shared.get("root") or "").resolve() != Path(root).resolve()
                or cfg.get("contextLearning", {}).get("capture") is not True
                or cfg.get("indexing") is False):
            return None
        return cfg
    except (OSError, ValueError):
        if strict:raise
        return None


def _validated_root(raw):
    root = Path(raw)
    if not root.is_absolute() or not root.is_dir() or any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError("unsafe_shared_root")
    info = root.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe_shared_root")
    return root.resolve(strict=True)


def _meta(db, key, default):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _put_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, canonical(value)))
