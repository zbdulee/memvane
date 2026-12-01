"""One bounded OS observation with the configured admission policy applied."""
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import time


def report(policy, *, detailed=False, admission=True, deadline=None):
    from memvane.runtime.resource_platform import adapter_for, normal_pressure, number
    from memvane.runtime.bounded_calibration import pressure_ready, verdict as calibration_verdict
    from memvane.runtime.memory_policy import assess as memory_assess
    from memvane.runtime.resource_coordination import observation_fresh
    started = time.monotonic()
    end = min(started + 2, deadline) if deadline is not None else started + 2
    result = adapter_for(sys.platform).observe(
        path_factory=Path, run=subprocess.run, clock=time.monotonic,
        cpu_count=os.cpu_count, loadavg=getattr(os, 'getloadavg', None),
        deadline=end, detailed=detailed)
    available, load = result['available_mib'], result['load_per_cpu']
    result['ready'] = (number(load) and load <= policy['maxLoadPerCpu']
        and number(available) and available >= policy['minAvailableMib']
        and pressure_ready(result, policy))
    if 'calibration' in policy:
        result['calibration_admission'] = calibration_verdict(result, policy)
    if 'adaptiveMemory' in policy:
        decision = memory_assess(result, policy, admission=admission)
        result.update(ready=decision['ready'], memory_admission=decision)
        if decision['training_limits'] is not None:
            result['training_limits'] = decision['training_limits']
    result['observation_status'] = ('fresh' if observation_fresh(result)
                                    else 'stale')
    result['ready'] = (result['ready'] and result['observation_status'] == 'fresh'
                       and time.monotonic() < end)
    return result


def _wake_pressure(observed):
    from memvane.runtime.resource_platform import LINUX_MAX_FULL_PSI_PERCENT, MACOS_MIN_FREE_PERCENT, normal_pressure

    platform = observed['platform']['os']
    pressure = observed.get('memory_pressure') or {}
    if platform == 'darwin':
        kind, field, limit = 'macos', 'system_free_percent', MACOS_MIN_FREE_PERCENT
    elif platform.startswith('linux'):
        kind, field, limit = 'linux', 'psi_full_avg10', LINUX_MAX_FULL_PSI_PERCENT
    else:
        return None
    percent = pressure.get(field)
    level = pressure.get('level')
    known = observed['query_status'].get('memory_pressure') == 'ok' and percent is not None and level is not None
    return {'kind': kind, 'percent': percent, 'limitPercent': limit, 'level': level,
            'ready': normal_pressure(observed) if known else None}


def wake_resources():
    """Read the shared wake policy and OS sample without entering the gate."""
    from memvane.runtime.resource_coordination import decision
    from memvane.runtime.runtime_work import POLICY

    observed = report(POLICY, admission=False)
    pressure = _wake_pressure(observed)
    available, load = observed['available_mib'], observed['load_per_cpu']
    known = (observed['observation_status'] == 'fresh' and available is not None and load is not None
             and observed['total_mib'] is not None and pressure is not None and pressure['ready'] is not None)
    return {
        'sampledAt': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'memory': {'availableMib': available, 'minAvailableMib': POLICY['minAvailableMib'] + POLICY['maxRssMib']},
        'cpu': {'loadPerCore': load, 'maxLoadPerCore': POLICY['maxLoadPerCpu']},
        'pressure': pressure,
        'ready': decision(POLICY, observed)['ready'] if known else None,
    }
