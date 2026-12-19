"""Best-effort global trainer events, outside the request and recovery ledgers."""
import os
from pathlib import Path
import re
import time
import uuid

from memvane.diagnostics.api import emit
from memvane.kernel.resource_deferred import ResourceDeferred

from .dataset import read_private_json

ATTEMPT_ENV = 'QMD_GLOBAL_SELECTOR_ATTEMPT'
_ATTEMPT_ID = re.compile(r'[a-f0-9]{32}\Z')


def clock_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def _next_group(folder):
    try:
        step = read_private_json(folder / 'resume/cursor.json').get('next_group')
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return step if type(step) is int and 1 <= step <= 7500 else None


class Attempt:
    def __init__(self, root, job_id, folder, admitted_ns):
        self.root = root
        self.job_id = job_id
        self.folder = folder
        self.admitted_ns = admitted_ns if admitted_ns is not None else clock_ns()
        self.attempt_id = None

    def bind(self, env):
        try:
            attempt_id = uuid.uuid4().hex
        except OSError:
            return None  # Trainer startup does not depend on a diagnostic identity.
        env[ATTEMPT_ENV] = f'{attempt_id}:{self.admitted_ns}'
        return attempt_id

    def started(self, attempt_id):
        self.attempt_id = attempt_id
        self._event('started')

    def __enter__(self):
        return self

    def __exit__(self, _kind, error, _traceback):
        if self.attempt_id is None:
            return
        if error is None:
            outcome, reason = 'trained', None
        elif isinstance(error, ResourceDeferred):
            outcome, reason = 'deferred', error.report.get('reason') or error
        else:
            outcome, reason = 'failed', error
        self._event(outcome, reason=reason, nextGroup=_next_group(self.folder))

    def _event(self, outcome, **fields):
        # A refused log write has no effect on spawn, cleanup or the retry ledger.
        emit('learning.global_selector', state_root=self.root, phase='trainer', outcome=outcome,
             jobId=self.job_id, attemptId=self.attempt_id, **fields)


def first_commit_observer(request, preparation_started_ns):
    attempt_id, separator, raw_admission = os.environ.get(ATTEMPT_ENV, '').partition(':')
    if not separator or not _ATTEMPT_ID.fullmatch(attempt_id) or not (
            raw_admission.isascii() and raw_admission.isdecimal() and len(raw_admission) <= 24):
        return None
    artifact = Path(request['artifact_path'])
    job_id = (request.get('learning_control') or {}).get('job_id')
    if artifact.parent.name != job_id or artifact.parent.parent.name != 'cycles':
        return None
    root = artifact.parent.parent.parent
    admitted_ns = int(raw_admission)

    def first_commit(started_ns, committed_ns, next_group):
        # A refused log write leaves the completed cursor and group result intact.
        emit('learning.global_selector', state_root=root, phase='first_group', outcome='committed',
             jobId=job_id, attemptId=attempt_id, nextGroup=next_group,
             prepareMs=(started_ns - preparation_started_ns) / 1_000_000,
             firstGroupMs=(committed_ns - started_ns) / 1_000_000,
             admissionToFirstCommitMs=(committed_ns - admitted_ns) / 1_000_000)

    return first_commit
