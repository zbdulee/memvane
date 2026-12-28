"""Keep a project's prepared local selector usable across plugin releases.

A release changes the code digest that prepared inference evidence binds, a
host removes the superseded cache that the policy's adapter anchor names, and
the synthetic attestation counts for 24 hours. Each of those turns local
selection off ("local selection unavailable; serving hybrid rank"). The
background worker heals a prepared selector with the same verified steps an
owner runs by hand, in the order their evidence depends on each other:

1. rebind ``live-selector.json`` ``trainerArgv[1]`` to the running bundle's
   adapter, only when that adapter is an installed official copy (or the
   registered local source the host executes); the interpreter and model
   directory stay as the owner wrote them. A namespace with an accepted
   learning profile is not rebound: the profile's acceptance digest covers
   the policy, so that change needs the owner (``learning_profile_rebind_required``);
2. refresh the synthetic attestation through ``VerifiedLayaTrainer`` (its
   real synthetic checks, at most 120 seconds) when it is missing, expired or
   names another adapter;
3. prepare inference evidence with ``core/prepare_laya_inference.py`` in the
   policy interpreter (at most 120 seconds) when ``admit`` no longer accepts
   the existing evidence.

Nothing is re-signed: every check that admits a prediction is unchanged.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import time

from .bundle_adapter import adapter_path

POLICY = 'live-selector.json'
PREPARE_SECONDS = 120


class HealRefused(RuntimeError):
    pass


def running_adapter():
    return adapter_path().resolve()


def namespace(project, home=None):
    """The project's live-selection state directory (``seam`` naming)."""
    from .contracts import digest
    from .runtime_setup import learning_state_base
    return learning_state_base(home) / 'live-selection' / digest(str(project))


def _official(adapter, home, deadline):
    from .adapter_binding import (_installed_current, _local_binding,
                                  _official_cache)
    try:
        try:
            target = _official_cache(adapter, home)
            _installed_current(*target[:3], home, deadline)
            return
        except ValueError:
            pass
        _local_binding(adapter, home, deadline, execution=True)
    except subprocess.TimeoutExpired as exc:
        # A host inventory CLI past its bound defers the step; never a failure.
        raise HealDeferred('host_inventory_unavailable') from exc


def _policy(state):
    from .dataset import read_private_json
    policy = read_private_json(state / POLICY)
    if (not isinstance(policy, dict) or set(policy) != {
            'schema', 'trainerArgv', 'timeoutSeconds', 'maxRssMib'}
            or policy['schema'] != 'qmd-live-selector-v1'
            or not isinstance(policy['trainerArgv'], list) or len(policy['trainerArgv']) != 3
            or any(not isinstance(x, str) or not Path(x).is_absolute()
                   for x in policy['trainerArgv'])):
        raise HealRefused('selector_policy_invalid')
    return policy


def official_runtime(home=None):
    """(interpreter, model dir or None) of the activated official learning runtime.

    Re-verified the way the installer verifies a generation, before anything
    runs: the activation pointer passes ``runtime_setup._activated``; its
    executable is a prepared generation's own venv interpreter
    (``runtime_installer._generation_executable``: generation layout, private
    directories, interpreter resolving inside the generation, ``prepared.json``
    naming exactly that executable); and the runtime identity the installer
    recorded at staging (``prepared.json``), at activation (``active.json``) and
    in the activation attestation (which must be present) are the same.
    """
    from .dataset import read_private_json
    from .runtime_installer import _generation_executable
    from .runtime_setup import _activated, runtime_base
    root = runtime_base(home) / 'runtimes' / 'laya'
    if not _activated(root):
        raise HealRefused('learning_runtime_not_installed')
    try:
        pointer = read_private_json(root / 'active.json')
        executable = _generation_executable(root, pointer['executable'])
        prepared = read_private_json(executable.parent.parent.parent / 'prepared.json')
        identity = pointer['runtime_identity_sha256']
        attestation = pointer['attestation']
        attested = attestation['runtime_identity_sha256']
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # A pointer without its activation attestation (an older layout) is
        # not proof enough to run anything automatically.
        raise HealRefused('learning_runtime_not_installed') from exc
    if not isinstance(attested, str) or not attested:
        raise HealRefused('learning_runtime_not_installed')
    if prepared['runtime_identity_sha256'] != identity or attested != identity:
        raise HealRefused('learning_runtime_changed')
    model = pointer.get('model_dir')
    return str(executable), model if isinstance(model, str) else None


def _approved_interpreter_hash(state, interpreter):
    """The interpreter's content hash in the last prepared evidence, or None."""
    from .dataset import read_private_json
    from .inference_identity import MANIFEST
    try:
        manifest = read_private_json(Path(state) / MANIFEST)
        entry = manifest.get(os.path.realpath(interpreter))
        return entry[1] if isinstance(entry, list) and isinstance(entry[1], str) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def check_scope(state, policy, *, home=None):
    """Refuse before anything runs unless the policy is inside its approved scope.

    With an accepted learning profile the acceptance must be intact and still
    name exactly this policy: every ``trainerArgv`` element, the policy digest,
    the model identity, and the interpreter (the activated official runtime,
    whose content hash must equal the one the last prepared evidence recorded).
    Without a profile the interpreter must be the activated official learning
    runtime (and the model its model directory, when the pointer names one).
    """
    from .learning_profile import RENEWAL, TEACHER_ENABLE
    if os.path.lexists(Path(state)/RENEWAL):
        raise HealRefused('learning_profile_renewal_pending')
    # The enable transaction fences the same files: a rebind now would mix states.
    if os.path.lexists(Path(state)/TEACHER_ENABLE):
        raise HealRefused('teacher_enable_pending')
    from .inference_identity import file_sha
    argv = policy['trainerArgv']
    interpreter, model = official_runtime(home)
    if argv[0] != interpreter or (model is not None and argv[2] != model):
        raise HealRefused('learning_runtime_not_official')
    recorded = _approved_interpreter_hash(state, argv[0])
    if recorded is not None and recorded != file_sha(os.path.realpath(argv[0])):
        raise HealRefused('learning_runtime_changed')
    from .learning_profile import NAME, digest, present
    if not present(state):
        return None
    from .dataset import read_private_json
    from .adapter import model_identity
    from .learning_profile import _hash
    try:
        envelope = read_private_json(Path(state) / NAME)
        row = envelope['proposal']
        intact = envelope == {'acceptedSha256': digest(row), 'proposal': row}
        same = (intact and row.get('trainerArgv') == argv and
                row.get('livePolicySha256') == _hash(Path(state) / POLICY) and
                row.get('modelIdentitySha256') == model_identity(argv[2]) and
                recorded is not None)
    except Exception:
        same = False
    if not same:
        raise HealRefused('learning_profile_rebind_required')
    return row


def rebind(state, *, home=None, deadline=None, canonicalize=False):
    """Check the approved scope, then point the adapter anchor at the running one.

    Nothing runs before ``check_scope`` passes. A policy under an accepted
    learning profile is never rewritten (its acceptance covers the policy).
    ``canonicalize`` pins an unaccepted enrollment to the current adapter
    before its profile binds the installed path; companion-host reads keep
    their existing anchor by default.
    """
    from memvane.kernel.atomic_rename import atomic_json
    policy = _policy(state)
    adapter = running_adapter()
    argv = policy['trainerArgv']
    if not canonicalize and argv[1] != str(adapter) and os.path.lexists(argv[1]):
        # Another host's installed copy of the same adapter (Claude and Codex
        # caches) already admits predictions: rewriting the anchor would only
        # invalidate the prepared evidence that the other host's worker then
        # rewrites back. Keep it; a missing or different anchor is rebound.
        from .adapter_binding import BindingTimeout, attested_adapter, inference_argv
        try:
            inference_argv(argv, adapter, deadline=deadline,
                           attested_adapter_sha256=attested_adapter(state))
        except BindingTimeout:
            raise HealDeferred('adapter_binding_timeout') from None
        except ValueError:
            pass
        else:
            check_scope(state, policy, home=home)
            return policy, False
    if argv[1] != str(adapter):
        from .learning_profile import present
        if present(state):
            raise HealRefused('learning_profile_rebind_required')
        try:
            _official(adapter, Path(home) if home is not None else Path.home(), deadline)
        except HealDeferred:
            raise
        except Exception as exc:
            raise HealRefused('adapter_not_official') from exc
        candidate = {**policy, 'trainerArgv': [argv[0], str(adapter), argv[2]]}
        check_scope(state, candidate, home=home)
        atomic_json(state / POLICY, candidate)
        return candidate, True
    check_scope(state, policy, home=home)
    return policy, False


def _view(state):
    from .dataset import read_private_json
    from .adapter import LEGACY_INPUT_VIEW
    active = read_private_json(state / 'active-checkpoint.json')
    return active.get('model_input_view', LEGACY_INPUT_VIEW)


def admitted(state, argv):
    from .inference_identity import admit
    try:
        return admit(state, argv, _view(state)) is not None
    except (OSError, ValueError, KeyError, TypeError):
        return False


def attest(state, policy):
    """The real synthetic attestation, written only when missing or stale."""
    from .local_cycle import VerifiedLayaTrainer
    from .resident import estimated_peak_mib, load_footprint
    peak = load_footprint(state, policy['trainerArgv'][2], _view(state))
    trainer = VerifiedLayaTrainer(policy['trainerArgv'], proof_cache_dir=state,
                                  max_seconds=PREPARE_SECONDS,
                                  max_rss_mib=policy['maxRssMib'],
                                  admission_peak_mib=estimated_peak_mib(peak),
                                  deadline=time.monotonic() + PREPARE_SECONDS + 30)
    trainer._prepare('train', cwd=state)


def prepare(state, policy):
    """``prepare_laya_inference.py`` in the policy interpreter (it must be ``sys.executable``)."""
    from memvane.kernel.bundle_paths import entry_argv
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'TMPDIR', 'USER',
                                            'MEMVANE_TEST_RUNTIME_ROOT')
           if key in os.environ}
    result = subprocess.run(entry_argv('prepare-inference', str(state), '--max-seconds', str(PREPARE_SECONDS),
                                        python=policy['trainerArgv'][0], isolated=True),
                            stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=PREPARE_SECONDS + 60, env=env, cwd=str(state),
                            check=False)
    if result.returncode != 0:
        tail = (result.stderr or '').strip().splitlines()[-1:] or ['']
        code = tail[0].rsplit(':', 1)[-1].strip()
        raise HealRefused('inference_prepare_failed' if not code.replace('_', '').isalnum()
                          else 'inference_prepare_' + code[:60])
    try:
        if json.loads(result.stdout.strip().splitlines()[-1]).get('status') != 'prepared':
            raise ValueError
    except (ValueError, IndexError, AttributeError) as exc:
        raise HealRefused('inference_prepare_failed') from exc


class HealDeferred(RuntimeError):
    """A retryable deferral; ``timing`` is clean numeric phase timing (maybe empty)."""
    def __init__(self, code, timing=None):
        super().__init__(code)
        self.timing = timing if isinstance(timing, dict) else {}


PREPARE_LOCK = 'learning-prepare.lock'


def _prepare_lease(home):
    """The per-user lease for background attest/prepare, or a deferral.

    It lives under the MemVane state base, which a learning-state move never
    renames, so every install's worker contends on the same lock.
    """
    import fcntl
    from memvane.kernel import memvane_paths
    try:
        base = memvane_paths.ensure_state_dir(home=home)
    except ValueError as exc:
        raise HealRefused('learning_prepare_lock_unsafe') from exc
    fd = os.open(base / PREPARE_LOCK, os.O_RDWR | os.O_CREAT |
                 getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise HealRefused('learning_prepare_lock_unsafe')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise HealDeferred('learning_prepare_busy') from None
    except BaseException:
        os.close(fd)
        raise
    return fd


def pressure(policy, state=None):
    """None when memory admits one model load, else the deferral reason.

    The load is admitted on the footprint that preparation recorded for this
    model and view in ``state`` (a conservative default without a record).
    """
    from .resident import _admission, load_footprint
    try:
        peak = load_footprint(state, policy['trainerArgv'][2], _view(state)) if state is not None else None
    except (OSError, ValueError, KeyError, TypeError):
        peak = None
    limits, _report = _admission(policy['maxRssMib'], already_running=False, peak_mib=peak)
    return None if limits is not None else 'learning_prepare_memory_pressure'


def heal(project, *, home=None, deadline=None, state=None, _lease_fd=None):
    """Make a prepared selector admit predictions again; a status row.

    Order: approved-scope check (nothing executes before it), anchor rebind,
    the cheap ``admit`` gate, then under the per-user prepare lease and only
    without memory pressure: attestation and inference preparation. A held
    lease or pressure defers; a later worker run (a recall that misses local
    selection requests one) retries.
    """
    state = Path(state) if state is not None else namespace(project, home)
    if not (state / POLICY).is_file() or not (state / 'active-checkpoint.json').is_file():
        return {'status': 'selector_not_prepared'}
    if _lease_fd is None:
        from memvane.learning.runtime_activation import ensure_pending
        ensure_pending(project=project)
    policy, rebound = rebind(state, home=home, deadline=deadline)
    if admitted(state, policy['trainerArgv']):
        return {'status': 'selector_ready', 'rebound': rebound}
    # A kept anchor of another host's identical copy stays in the policy; the
    # attestation runs this host's verified adapter (the trainer accepts only
    # its own sibling module). Preparation normalizes the anchor itself.
    argv = policy['trainerArgv']
    run = (policy if argv[1] == str(running_adapter())
           else {**policy, 'trainerArgv': [argv[0], str(running_adapter()), argv[2]]})
    lease = _prepare_lease(home) if _lease_fd is None else _lease_fd
    try:
        reason = pressure(run, state)
        if reason is not None:
            raise HealDeferred(reason)
        attest(state, run)
        prepare(state, run)
    finally:
        if _lease_fd is None:
            os.close(lease)
    if not admitted(state, policy['trainerArgv']):
        raise HealRefused('inference_prepare_unverified')
    return {'status': 'selector_prepared', 'rebound': rebound}


# Warm-up policy caps (seconds). STARTUP bounds readiness of the hosted service
# once (observed startup/adoption ran 29-40 s); WARM is one request and stays
# exactly the wire's 30-second window; WARM_DRAIN is a conservative cap on
# waiting for a cold load that outlived the first request, not a measured load
# time. Worst case: STARTUP + 2 x WARM + WARM_DRAIN = 180, plus the client
# policy validation's own bounded WARM allowance.
STARTUP_SECONDS = 60
WARM_SECONDS = 30
WARM_DRAIN_SECONDS = 60
WARM_LOCK = 'selector-warm.lock'
WARM_MARKER = 'selector-warm.json'


def _service_identity():
    """The running hosted service (PID and socket inode, code signature), or None."""
    from .inference_service import PID_NAME, _signature, service_root
    from .dataset import read_private_json
    try:
        row = read_private_json(service_root() / PID_NAME)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(row, dict):
        return None
    return [row.get('pid'), row.get('socket_dev'), row.get('socket_ino'), _signature()]


def _warm_key(state):
    """What one warm-up covers: this generation in this running service."""
    from .contracts import digest
    from .dataset import read_private_json
    from .store import canonical
    from .inference_identity import BINDING
    active = read_private_json(state / 'active-checkpoint.json')
    try:
        binding = read_private_json(state / BINDING)
    except (OSError, ValueError, TypeError):
        binding = None
    return digest(canonical([active.get('artifact_sha256'), active.get('model_input_view'),
                             binding, _service_identity()]))


def warm(project, *, home=None, state=None):
    """Validate and load the prepared selector in the resident service now.

    One synthetic selection request through the ordinary service path: the
    hosted worker runs its full identity validation and loads the model, so
    the next recall is not the cold one. It adds no check and skips none; a
    request that runs out of time still leaves a first load warm.

    Timing (``warm_lifecycle.attempt``): the first request waits for the
    service within ``STARTUP_SECONDS`` and then gets a fresh ``WARM_SECONDS``;
    only after it runs out of time, a drain of at most ``WARM_DRAIN_SECONDS``
    and one ordinary ``WARM_SECONDS`` retry. The marker is written only after
    a successful prediction; the result carries ``attempts`` and numeric
    ``timing``, and a ``HealDeferred`` carries ``.timing``.

    Coalesced per namespace across workers and hosts: a warm-up already
    running holds ``selector-warm.lock`` (taken non-blocking, so another
    worker skips with ``selector_warm_busy``), and ``selector-warm.json``
    records the generation and the running service it covered, so the same
    pair is not warmed twice (``selector_warm_current``). A restarted service
    or a new checkpoint, receipt or code is a new pair.
    """
    import fcntl
    from memvane.kernel.atomic_rename import atomic_json
    from .contracts import digest
    from .dataset import read_private_json
    from .inference_service import _policy, predict
    from .store import canonical
    state = Path(state) if state is not None else namespace(project, home)
    fd = os.open(state / WARM_LOCK, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise HealRefused('selector_warm_lock_unsafe')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'selector_warm_busy'}
        try:
            done = read_private_json(state / WARM_MARKER)
        except (OSError, ValueError, TypeError):
            done = None
        if isinstance(done, dict) and done.get('key') == _warm_key(state):
            return {'status': 'selector_warm_current'}
        from .inference_timing import clean, collect
        from .warm_lifecycle import attempt, emit, reason
        emit('started', phase='validation')
        client = {}
        phase = 'validation'
        try:
            began = time.monotonic()
            # Client policy validation keeps its own bounded WARM allowance.
            try:
                _, policy = _policy(state, 'active-checkpoint.json', deadline=began + WARM_SECONDS)
            finally:
                client['client_validation_seconds'] = round(time.monotonic()-began, 6)
            active = read_private_json(state / 'active-checkpoint.json')
            case = {'request_id': 'selector-warm', 'prompt': 'Which synthetic marker is warm?',
                    'candidates': [{'id': 'synthetic/warm', 'revision_sha256': '0' * 64,
                                    'input_text': 'The synthetic warm-up marker is WARM-1.',
                                    'input_kind': 'full_compact_wiki_body'}]}
            case['input_sha256'] = digest(canonical(case))
            request = {'schema_version': 1, 'artifact_path': active['artifact_path'], 'cases': [case]}
            if active.get('model_input_view') is not None:
                request['model_input_view'] = active['model_input_view']
            phase = 'warm'
            timing = attempt(predict, state, policy, request, active['artifact_sha256'],
                             startup_seconds=STARTUP_SECONDS, warm_seconds=WARM_SECONDS,
                             drain_seconds=WARM_DRAIN_SECONDS, measured=client)
        except Exception as exc:
            from memvane.runtime.types import ServiceFailure
            from memvane.kernel.resource_deferred import ResourceDeferred
            timing = clean({**client, **collect(exc)})
            phase = getattr(exc, 'phase', phase)
            exc.timing = timing
            exc.phase = phase
            if (isinstance(exc, ResourceDeferred) or isinstance(exc, ServiceFailure)
                    and exc.code in ('starting', 'deadline_expired', 'resource_deferred')):
                code = exc.code if isinstance(exc, ServiceFailure) else 'resource_deferred'
                emit('deferred', code, timing, phase=phase)
                error = HealDeferred(code, timing)
                error.phase = phase
                raise error from exc
            emit('failed', reason(exc), timing, phase=phase)
            raise
        # Keyed after the request: it may have started (or replaced) the service.
        atomic_json(state / WARM_MARKER, {'schema': 'memvane-selector-warm-v1',
                                          'key': _warm_key(state), 'at': time.time()})
        emit('completed', 'selector_warm', timing)
        return {'status': 'selector_warm', 'attempts': timing['attempts'], 'timing': timing}
    finally:
        os.close(fd)
