"""Explicit local Laya choice for a complete, source-fresh wiki candidate pool.

The caller keeps the baseline choice for every unavailable/invalid result. The
owner-only policy names the repository's Laya adapter and a local interpreter;
no teacher transport or network configuration is inherited by the child.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

from memvane.learning.types import SELECTOR_ADMISSION_SECONDS

from .bundle_adapter import adapter_path
from .compact_input import derive_for_selection
from .contracts import digest
from .dataset import read_private_json
from .local_cycle import VerifiedLayaTrainer, _safe_file
from .store import canonical


def _file_hash(path):
    checksum = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def service_busy(deadline=None) -> bool:
    """Whether the per-user inference service is scoring or queueing a request.

    One version probe (at most half a second). No answer, a refused probe or
    an unreadable answer is not busy: the request then proceeds as before.
    """
    from . import inference_service as service
    try:
        limit = time.monotonic() + .5 if deadline is None else min(deadline, time.monotonic() + .5)
        answer = service._version(service.service_root(), limit)
    except Exception:
        return False
    return (isinstance(answer, dict) and
            (answer.get('busy') is True or (type(answer.get('queued')) is int
                                            and answer['queued'] > 0)))


def _request(active, artifact, case, pair_budget, lane):
    """The prediction request; ``pair_budget`` and ``lane`` (``prompt``/``edit``)
    reach the adapter's pair plan only when given."""
    request = {'schema_version': 1, 'artifact_path': str(artifact), 'cases': [case]}
    for key, value in (('model_input_view', active.get('model_input_view')),
                       ('pair_budget', pair_budget), ('query_lane', lane)):
        if value is not None:
            request[key] = value
    return request


def _read_active_pointer(state, pointer_name):
    """Load and verify the selected pointer (project, experimental, or account-global)."""
    from .global_selector_rules import GLOBAL_POINTER_TOKEN
    if pointer_name == GLOBAL_POINTER_TOKEN:
        from . import global_selector, global_selector_apply
        from .learning_profile import NAME, selection_enabled
        profile = read_private_json(state / NAME)['proposal']
        if not selection_enabled(state, Path(profile['projectRoot'])):
            return None, 'profile_selection_disabled'
        active = global_selector_apply.readable(global_selector.global_root(create=False))
        return (active, None) if isinstance(active, dict) else (None, 'no_active_checkpoint')
    if pointer_name not in ('active-checkpoint.json', 'experimental-checkpoint.json'):
        return None, 'invalid_pointer'
    active = read_private_json(state / pointer_name)
    if not isinstance(active, dict) or active.get('schema_version') != 1:
        return None, 'no_active_checkpoint'
    if pointer_name == 'active-checkpoint.json':
        from .candidate_apply import readable
        readable(state)
        if active.get('application') is not None:
            from .learning_profile import NAME, selection_enabled
            profile = read_private_json(state / NAME)['proposal']
            if not selection_enabled(state, Path(profile['projectRoot'])):
                return None, 'profile_selection_disabled'
    return active, None


def _global_resource_meta(active):
    if active.get('scope') != 'global':
        return {}
    from .global_selector_rules import format_model_display_name
    return {
        'model_scope': 'global',
        'completed_at': active.get('completed_at'),
        'display_name': format_model_display_name(active.get('cycle_id'), active.get('completed_at')),
    }


def _remaining(deadline, policy_seconds):
    return policy_seconds if deadline is None else deadline - time.monotonic()


def _service_deadline(deadline, policy_seconds):
    now = time.monotonic()
    policy_deadline = now + policy_seconds
    if deadline is None or policy_deadline < deadline:
        return policy_deadline, {'service_budget_ms': policy_seconds * 1000,
                                 'deadline_origin': 'policy_timeout'}
    return deadline, {'service_budget_ms': max(0, round((deadline - now) * 1000))}


def choose(state_dir, prompt, rows, *, corpus_fingerprint, deadline=None,
           pointer_name='active-checkpoint.json', ensure_service=None, skip_busy=False,
           pair_budget=None, lane=None, allow_admit_spawn=True):
    """Return (selected IDs or None, reason, bounded resource observation).

    A real 0-card prediction is []. None means use the preexisting QMD topN.
    Rows contain current complete file bytes, never a QMD excerpt.
    """
    if not isinstance(corpus_fingerprint, str) or len(corpus_fingerprint) != 64:
        return None, 'corpus_unavailable', {}
    if (not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 65536
            or not isinstance(rows, list) or not 1 <= len(rows) <= 30):
        return None, 'invalid_pool', {}
    started = time.perf_counter()
    if skip_busy and service_busy(deadline):
        # An edit recall never queues behind another selector request.
        return None, 'service_busy', {}
    state = Path(state_dir)
    service_timing = {}
    try:
        policy = read_private_json(state / 'live-selector.json')
        if (not isinstance(policy, dict) or set(policy) != {
                'schema', 'trainerArgv', 'timeoutSeconds', 'maxRssMib'}
                or policy['schema'] != 'qmd-live-selector-v1'
                or not isinstance(policy['trainerArgv'], list)
                or len(policy['trainerArgv']) != 3
                or any(not isinstance(x, str) or not Path(x).is_absolute()
                       for x in policy['trainerArgv'])
                or type(policy['timeoutSeconds']) is not int
                or not 1 <= policy['timeoutSeconds'] <= 30
                or type(policy['maxRssMib']) is not int
                or not 128 <= policy['maxRssMib'] <= 8192):
            return None, 'invalid_policy', {}
        adapter = adapter_path().resolve()
        from .adapter_binding import BindingTimeout, attested_adapter, inference_argv
        argv_started = time.perf_counter()
        try:
            argv = inference_argv(policy['trainerArgv'], adapter, deadline=deadline,
                                  attested_adapter_sha256=attested_adapter(state))
        except BindingTimeout:
            return None, 'timeout', {}
        except ValueError as exc:
            return None, ('adapter_anchor_missing' if str(exc) == 'adapter_anchor_missing'
                          else 'unsupported_adapter'), {}
        argv_seconds = time.perf_counter() - argv_started
        if _remaining(deadline, policy['timeoutSeconds']) < SELECTOR_ADMISSION_SECONDS:
            return None, 'timeout', {}
        policy = {**policy, 'trainerArgv': argv}
        active, pointer_error = _read_active_pointer(state, pointer_name)
        if pointer_error is not None:
            return None, pointer_error, {}
        from .adapter import EDIT_INPUT_VIEW
        if (pointer_name == 'experimental-checkpoint.json'
                and active.get('model_input_view') == EDIT_INPUT_VIEW):
            # The ordinary live selector still pins the preserved English
            # base. Edit-view heads are trained against the separately
            # validated multilingual shared policy; mixing bases must fail.
            from .shared_root import _policy as shared_policy, inference_argv
            shared = shared_policy(state)
            if shared.get('modelInputView') != EDIT_INPUT_VIEW:
                return None, 'invalid_shared_model_input_view', {}
            policy = {**policy, 'trainerArgv': inference_argv(shared, 'predict'),
                      'maxRssMib': shared['maxRssMib']}
        if (active.get('model_input_view') != EDIT_INPUT_VIEW and len(prompt) > 2000):
            return None, 'invalid_pool', {}
        artifact = _safe_file(active.get('artifact_path'))
        if _file_hash(artifact) != active.get('artifact_sha256'):
            return None, 'checkpoint_changed', {}
        candidates = []
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {
                    'id', 'revision_sha256', 'source_text'}
                    or not isinstance(row['id'], str) or not row['id']
                    or row['id'] in seen):
                return None, 'invalid_pool', {}
            seen.add(row['id'])
            compact = derive_for_selection(row['source_text'], row['revision_sha256'])
            candidates.append({'id': row['id'], 'revision_sha256': row['revision_sha256'],
                               'input_text': compact['body_text'],
                               'input_kind': compact['input_kind']})
        case = {'request_id': 'live-' + digest(canonical([prompt, [r['id'] for r in rows]]))[:24],
                'prompt': prompt, 'candidates': candidates}
        case['input_sha256'] = digest(canonical(case))
        remaining = _remaining(deadline, policy['timeoutSeconds'])
        if remaining < SELECTOR_ADMISSION_SECONDS:
            return None, 'timeout', {}
        request = _request(active, artifact, case, pair_budget, lane)
        # Validate before creating a shared process or socket. No prediction
        # can mint training evidence, even when capture/autoCycle are disabled.
        from .inference_identity import admit
        from .adapter import LEGACY_INPUT_VIEW
        admission_started = time.perf_counter()
        inference_receipt = admit(state, policy['trainerArgv'],
                                  active.get('model_input_view', LEGACY_INPUT_VIEW))
        if inference_receipt is None and not allow_admit_spawn:return None, 'selector_not_prepared', {}  # dry run
        if inference_receipt is None:
            trainer = VerifiedLayaTrainer(policy['trainerArgv'],
                max_seconds=min(policy['timeoutSeconds'], max(1, int(remaining))),
                max_rss_mib=policy['maxRssMib'], proof_cache_dir=state,
                deadline=deadline)
            trainer.validate_prediction(cwd=state)
        client_identity_seconds = time.perf_counter() - admission_started
        from .inference_service import predict as service_predict
        service_deadline, service_timing = _service_deadline(deadline, policy['timeoutSeconds'])
        result, resources = service_predict(state, policy, request,
            active['artifact_sha256'], deadline=service_deadline,
            pointer_name=pointer_name, ensure_service=ensure_service)
        resources = {**resources, **service_timing}
        expected = {'schema_version': 1, 'predictions': [{
            'request_id': case['request_id'], 'input_sha256': case['input_sha256'],
            'selected_ids': result.get('predictions', [{}])[0].get('selected_ids')}]}
        if result != expected:
            return None, 'invalid_prediction', resources
        selected = result['predictions'][0]['selected_ids']
        if (not isinstance(selected, list) or len(selected) > 3
                or len(set(selected)) != len(selected) or
                any(not isinstance(x, str) or x not in seen for x in selected)):
            return None, 'invalid_prediction', resources
        return selected, 'selected', {
            **resources, 'client_identity_seconds': round(client_identity_seconds, 6), 'argv_seconds': round(argv_seconds, 6),
            'model_version': active.get('cycle_id'), 'model_input_view': active.get('model_input_view'),
            'checkpoint': str(active.get('artifact_sha256'))[:12], 'selector_wall_seconds': round(time.perf_counter() - started, 6),
            **_global_resource_meta(active)}
    except (OSError, ValueError, KeyError, TypeError, IndexError, json.JSONDecodeError) as exc:
        reason = str(exc)
        if reason == 'trainer_timeout':
            reason = 'timeout'
        elif reason == 'trainer_inference_attestation_required' or reason.startswith('inference_identity_'):
            reason = 'inference_attestation_required'
        elif reason == 'trainer_memory_budget':
            reason = 'memory_budget'
        elif reason.startswith('trainer_failed:'):
            reason = reason.split(':', 1)[1]
        elif reason.startswith('resident_'):
            reason = reason[:80]
        elif reason in ('trainer_failed', 'invalid_trainer_executable',
                        'missing_local_model_dir', 'laya_runtime_not_verified',
                        'laya_runtime_or_source_changed') or reason.startswith('missing_local_model_file:'):
            reason = 'runtime_unavailable'
        else:
            reason = 'selector_unavailable'
        timing = getattr(exc, 'timing', {})
        return None, reason, {
            **(timing if isinstance(timing, dict) else {}), **service_timing,
            'selector_wall_seconds': round(time.perf_counter() - started, 6)}
