"""The training admission's peak estimate from the trainer's measured footprint.

Before an installation has a measurement, bounded training can use a reviewed
measurement that matches the trainer, input view and device. Other training
and evaluation start on the policy's RSS ceiling plus its reserve. A finished
training measures the process group's peak RSS; ``record`` keeps the largest
one per trainer command in the namespace's ``trainer-footprint.json`` (a cache
outside the 1.x contract: missing or unreadable means no measurement). From
then on ``admission_view`` admits on the reviewed envelope of that peak,
``max(ceil(1.5 * peak), peak + 512)`` and never below ``MIN_ENVELOPE_MIB``,
capped by the ceiling. Only the coordinator's admission when a training or an
evaluation starts takes this view. The ceiling still bounds the running trainer,
and the request's ``learning_control`` keeps the configured policy: it is part of
the training request's identity (``train-intent.json``), and its per-step
admissions credit the memory the loaded model already holds.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import time

NAME = 'trainer-footprint.json'
SCHEMA = 'memvane-trainer-footprint-v1'
LIMIT_NAME = 'trainer-footprint-limit.json'
# The block reason of a shape whose confirmed peak passed the approved cap.
OVER_CAP = 'training_peak_above_approved_cap'
MIN_ENVELOPE_MIB = 1024
# A peak needs this many RSS samples to stand for a training run.
MIN_SAMPLES = 2


@dataclass(frozen=True)
class ColdMeasurement:
    date_utc: str
    model_sha256: str
    adapter_sha256: str
    runtime_sha256: str
    view: str
    device: str
    group_limit: int
    processes: int
    peak_mib: int

    @property
    def source(self):
        return (f'{self.date_utc} model={self.model_sha256} '
                f'groups_per_process={self.group_limit} processes={self.processes}')


# The guarded run completed 192 optimizer groups in two processes (128 + 64).
# The maximum of 2,098,992 KiB and 1,199,120 KiB rounds up to 2,050 MiB.
REVIEWED_COLD_MEASUREMENTS: tuple[ColdMeasurement, ...] = (
    ColdMeasurement(
        date_utc='2026-12-14',
        model_sha256='0439a40c0310eba3fae5536f42efddd222880faf640e63aabcd0200cdddea32c',
        adapter_sha256='d487b7ed4d3f46673f289282133dc7c9aeffecad6d86bab4e7d5e6df22556d78',
        runtime_sha256='2275753628d5a997664b75a99e18118f237fbf2373a50ba668d811cde24f0405',
        view='tool-edit-8192-choice-v1',
        device='mps',
        group_limit=128,
        processes=2,
        peak_mib=2050,
    ),
)


def envelope(peak_mib):
    """The admission estimate of one measured peak (MiB)."""
    return max(MIN_ENVELOPE_MIB, math.ceil(peak_mib * 1.5), math.ceil(peak_mib) + 512)


def _key(policy):
    from .contracts import digest
    from .store import canonical
    return digest(canonical(list(policy['trainerArgv'])))


def _peak(root, policy):
    """The recorded peak (MiB) of this policy's trainer command, or None."""
    from .dataset import read_private_json
    try:
        row = read_private_json(Path(root) / NAME)
        peak = row['trainers'][_key(policy)]['peakMib']
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return peak if type(peak) is int and 0 < peak <= 65536 else None


def record(root, policy, resources):
    """Keep a finished training's measured peak RSS; never raises.

    Ignored on failure: the admission keeps the policy's ceiling, the estimate it had
    before any measurement.
    """
    try:
        kib, samples = resources.get('observed_peak_rss_kib'), resources.get('resource_samples')
        if type(kib) is not int or kib <= 0 or type(samples) is not int or samples < MIN_SAMPLES:
            return
        peak = math.ceil(kib / 1024)
        if not 0 < peak <= 65536:
            return
        from .dataset import read_private_json
        from .local_cycle import _atomic_json
        path = Path(root) / NAME
        try:
            row = read_private_json(path)
            trainers = row['trainers'] if row.get('schema') == SCHEMA and isinstance(row.get('trainers'), dict) else {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            trainers = {}
        key = _key(policy)
        known = _peak(root, policy)
        if known is not None and known >= peak:
            return
        trainers = {**trainers, key: {'peakMib': peak, 'recordedAt': time.time()}}
        _atomic_json(path, {'schema': SCHEMA, 'trainers': trainers})
    except Exception:  # noqa: BLE001 - see the docstring
        return


def _cold_measurement(policy):
    from .adapter import model_identity
    from .local_cycle import _hash_bytes
    from .runtime_setup import probe_runtime
    from .training_cursor import GROUPS_PER_PROCESS

    matches = [row for row in REVIEWED_COLD_MEASUREMENTS
               if row.view == policy.get('modelInputView') and row.group_limit == GROUPS_PER_PROCESS]
    argv = policy.get('trainerArgv')
    if not matches or not isinstance(argv, list) or len(argv) != 3 or not all(isinstance(part, str) for part in argv):
        return None
    executable, adapter, model = argv
    try:
        adapter_sha, model_sha = _hash_bytes(adapter), model_identity(model)
    except (ValueError, OSError):
        return None
    scoped = [row for row in matches if (row.adapter_sha256, row.model_sha256) == (adapter_sha, model_sha)]
    if not scoped:
        return None
    runtime = probe_runtime(executable)
    if runtime.get('status') != 'metadata_compatible':
        return None
    target = runtime['runtime_identity_sha256'], 'mps' if runtime['mps_available'] else 'cpu'
    return max((row for row in scoped if (row.runtime_sha256, row.device) == target),
               key=lambda row: row.peak_mib, default=None)


def admission_view(root, policy, *, bounded_training=False):
    """``policy`` with its admission peak (``maxRssMib``) at the measured envelope when one is known.

    A policy with an explicit memory profile (``adaptiveMemory``) keeps its own estimate.
    """
    ceiling = policy.get('maxRssMib') if isinstance(policy, dict) else None
    if type(ceiling) is not int or 'adaptiveMemory' in policy or not isinstance(policy.get('trainerArgv'), list):
        return policy
    peak = _peak(root, policy)
    source = 'installation_peak_rss'
    seed = _cold_measurement(policy) if bounded_training and REVIEWED_COLD_MEASUREMENTS else None
    if seed is not None and (peak is None or seed.peak_mib >= peak):
        peak, source = seed.peak_mib, seed.source
    if peak is None:
        return policy
    estimated = envelope(peak)
    return {**policy, 'maxRssMib': min(ceiling, estimated),
            '_trainingEstimate': {'estimateSource': source, 'rawPeakMib': peak,
                                  'envelopeClipped': estimated > ceiling}}


def _limit_key(policy, shape):
    from .contracts import digest
    from .store import canonical
    return digest(canonical([_key(policy), policy.get('modelInputView'), policy['maxRssMib'], shape]))


def _limits(root, *, strict=False):
    from .dataset import read_private_json
    path = Path(root) / LIMIT_NAME
    try:
        value = read_private_json(path)
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
    except OSError:
        if strict:raise
        return {}
    except ValueError:
        return {}  # A damaged fence file is rewritten by the next confirmed over-cap sample.


def check_limit(root, policy, shape):
    """Refuse a fenced shape before a claim. The job ledger's block is the durable stop:
    a fence this read cannot see costs one start that the hard ceiling ends again."""
    from .local_cycle import ResourceDeferred
    peak = _limits(root).get(_limit_key(policy, shape))
    if type(peak) is int and peak > policy['maxRssMib']:
        raise ResourceDeferred(OVER_CAP, {'reason': OVER_CAP, 'rawPeakMib': peak, 'retry_after_seconds': 300})


def over_cap(policy, exc) -> bool:
    """A trainer stop above the approved cap whose owned-process cleanup is confirmed."""
    kib = exc.report.get('observed_peak_rss_kib') if isinstance(getattr(exc, 'report', None), dict) else None
    return (str(exc) == 'trainer_memory_budget' and exc.report.get('cleanup_confirmed') is True
            and type(kib) is int and kib > policy['maxRssMib'] * 1024)


def record_limit(root, policy, shape, exc):
    """Fence this shape after a confirmed over-cap sample; True when the sample is one."""
    if not over_cap(policy, exc):
        return False
    from .local_cycle import _atomic_json
    try:
        peak = math.ceil(exc.report['observed_peak_rss_kib'] / 1024)
        _atomic_json(Path(root) / LIMIT_NAME, {**_limits(root, strict=True), _limit_key(policy, shape): peak})
    except (OSError, ValueError):
        # Not checked: the caller blocks the job in its ledger, which stops this shape on
        # its own. An unreadable file is left as it is rather than losing the other fences.
        pass
    return True
