"""Measure a synthetic edit-view job across its real trainer process boundaries."""

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import time

from memvane.kernel.resource_deferred import ResourceDeferred
from memvane.learning.context_learning import adapter, global_selector_rules, trainer_footprint, training_cursor
from memvane.learning.context_learning.dataset import read_private_json
from memvane.learning.context_learning.local_cycle import VerifiedLayaTrainer, _atomic_json
from memvane.learning.context_learning.runtime_setup import attest_runtime
from memvane.learning.context_learning.shared import resource_report
from memvane.runtime.api import admission_policy, coordinator


POLICY = {'maxRssMib': 4096, 'minAvailableMib': 1024, 'maxLoadPerCpu': .8}
MAX_SECONDS = 120  # The default enrollment's per-process budget.
GROUP_LIMIT = training_cursor.GROUPS_PER_PROCESS
CANDIDATES = 3


def synthetic_cases():
    for index in range(global_selector_rules.MAX_TRAIN_BATCH):
        candidates = [
            {'id': name, 'input_kind': 'full_compact_wiki_body', 'revision_sha256': '%064x' % (offset + 1),
             'input_text': ('# Synthetic ' + name + '\n' + ('stone ' * (adapter.B_MAX - 30))).strip()}
            for offset, name in enumerate(('blue', 'red', 'green'))
        ]
        yield {'request_id': f'synthetic-admission-{index}', 'input_sha256': '%064x' % index,
               'prompt': 'Which synthetic card describes blue stones?',
               'candidates': candidates, 'selected_ids': ['blue'] if index % 2 else []}


def sample(**options):
    return resource_report(POLICY, detailed=True, admission=False, **options)


def process_record(trainer, request, folder, previous):
    response = None
    try:
        response, _ = trainer.call('train', request, folder / 'train.json', cwd=folder)
    except ResourceDeferred as exc:
        if str(exc) != 'trainer_failed:learning_yield':
            raise
    cursor = read_private_json(folder / 'resume' / 'cursor.json')
    resources = trainer.last_resources or {}
    peak, samples = (resources.get(key) for key in ('observed_peak_rss_kib', 'resource_samples'))
    if (type(peak) is not int or peak <= 0 or type(samples) is not int
            or samples < trainer_footprint.MIN_SAMPLES or resources.get('rss_monitor') != 'sampled-ps-process-group'):
        raise ValueError('incomplete_process_rss_measurement')
    current, total = cursor['next_group'], cursor['total_groups']
    if not previous < current <= previous + GROUP_LIMIT:
        raise ValueError('unexpected_optimizer_progress')
    if response is None:
        if current - previous != GROUP_LIMIT or current >= total or trainer.last_exit_code in (0, None):
            raise ValueError('training_yield_before_group_boundary')
    elif (response != {'schema_version': 1, 'status': 'trained'} or trainer.last_exit_code != 0
          or current != total or training_cursor.completion(request) is None):
        raise ValueError('incomplete_training_artifact')
    stage = (['cold_load', 'plan', 'optimizer'] if previous == 0 else
             ['reload', 'plan', 'resume_cursor', 'optimizer'])
    if response is not None:
        stage.append('artifact_save_and_verify')
    return {'stage': stage, 'group_start': previous, 'group_end': current, 'total_groups': total,
            'outcome': 'trained' if response is not None else 'learning_yield',
            'exit_code': trainer.last_exit_code, 'rss_peak_kib': peak, 'rss_samples': samples}


def measure(folder, python, model, control_owner):
    path = str(Path(adapter.__file__).resolve())
    proof = attest_runtime(python, path, model, max_seconds=MAX_SECONDS,
                           max_rss_mib=POLICY['maxRssMib'], temp_dir=str(folder))
    attestation = proof['attestation']
    _atomic_json(folder / 'laya-synthetic-attestation.json', {
        'schema': 'qmd-laya-live-proof-v1', 'verifiedAt': time.time(), 'attestation': attestation,
    })
    trainer = VerifiedLayaTrainer([python, path, model], proof_cache_dir=folder,
        isolated_temp_dir=folder, max_seconds=MAX_SECONDS, max_rss_mib=POLICY['maxRssMib'],
        pressure_probe=sample, require_monitor=True)
    trainer.learning_control = {'schema': 1, 'root': str(control_owner.root),
        'policy': admission_policy(POLICY), 'namespace': 'admission-rss-measurement',
        'job_id': 'admission-rss-measurement'}
    cases = list(synthetic_cases())
    request = {'schema_version': 1, 'train': cases, 'artifact_path': str(folder / 'candidate.artifact'),
               'model_input_view': adapter.EDIT_INPUT_VIEW,
               'manifest_sha256': global_selector_rules.sha256_json(cases),
               'learning_control': trainer.learning_control}
    progress = 0
    runs = []
    while not runs or runs[-1]['outcome'] == 'learning_yield':
        with control_owner.training(POLICY, sample()) as (fd, _):
            trainer.inherited_fds = (fd,)
            trainer.coordination_fd = fd
            run = process_record(trainer, request, folder, progress)
        runs.append(run)
        progress = run['group_end']
        print(json.dumps({'trainer_process': len(runs), **run}), flush=True)
    if len(runs) < 2:
        raise ValueError('measurement_did_not_exercise_resume')
    peak = math.ceil(max(row['rss_peak_kib'] for row in runs) / 1024)
    day = datetime.now(timezone.utc).date().isoformat()
    model_sha = attestation['base_model_sha256']
    scope = {'cases': len(cases), 'candidates_per_case': CANDIDATES,
             'group_limit': GROUP_LIMIT, 'total_groups': progress, 'manifest_sha256': request['manifest_sha256']}
    return {'status': 'measured', 'date_utc': day, 'model_sha256': model_sha,
            'adapter_sha256': attestation['adapter_sha256'], 'runtime_sha256': attestation['runtime_identity_sha256'],
            'view': adapter.EDIT_INPUT_VIEW, 'device': proof['smoke']['device'], 'shape': scope,
            'processes': len(runs), 'raw_peak_mib': peak, 'envelope_mib': trainer_footprint.envelope(peak),
            'estimateSource': f'{day} model={model_sha} groups_per_process={GROUP_LIMIT} processes={len(runs)}'}


def main():
    if (not os.environ.get('QMD_DEVELOPMENT_GUARD_NONCE') or not os.environ.get('QMD_DEVELOPMENT_GUARD_RUN')
            or not os.environ.get('MEMVANE_TEST_RUNTIME_ROOT') or os.environ.get('QMD_SETUP_GUARD_FIXTURE') == '1'):
        raise ValueError('requires_isolated_model_test_guard')
    python = str(Path(os.environ['QMD_LAYA_PYTHON']).absolute())
    model = str(Path(os.environ['QMD_LAYA_MODEL']).resolve(strict=True))
    owner = coordinator()
    with tempfile.TemporaryDirectory(prefix='mv-admission-rss-', dir=owner.root.parent) as root:
        print(json.dumps(measure(Path(root).resolve(), python, model, owner)), flush=True)


if __name__ == '__main__':
    main()
