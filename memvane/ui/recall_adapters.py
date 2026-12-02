"""Query Playground DTO: one ``recall.api.dry_run_recall`` of a proved checkout.

The target id is proved through ``read_adapters.resolve_target`` before the
dry run reads its view. The dry run itself writes no event, wakes nothing and
starts no provider, inference service or trainer; this adapter only checks
the request body and reshapes the result into ``DryRunRecallResponse`` of
``ui/src/api/types.ts`` (``hash`` becomes ``blob``, a selector decision
becomes ``picked`` and ``reason``). Rows carry card paths and blob hashes,
never a card body.
"""
from __future__ import annotations

import math
from pathlib import Path
import sqlite3
import time

from memvane.ui import read_adapters
from memvane.ui.read_adapters import TargetError, resolve_target

MAX_PROMPT_CHARS = 32768
TIMEOUT_MS_DEFAULT = 5000
TIMEOUT_MS_MIN = 200
TIMEOUT_MS_MAX = 15000
BODY_KEYS = frozenset({'prompt', 'useSemantic', 'useSelector', 'timeoutMs', 'searchNeed'})
SEARCH_NEED_MODES = frozenset({'observe', 'apply'})
# Decisions of a card the dry run would inject: chosen by the selector, or ranked into the answer without it.
PICKED_DECISIONS = frozenset({'selected', 'ranked_top'})


def _flag(body, key, default):
    value = body.get(key, default)
    if type(value) is not bool:
        raise TargetError(key + '_invalid', 400)
    return value


def parse_body(body):
    """``(prompt, use_semantic, use_selector, timeout_ms, search_need)`` of a playground request."""
    if not isinstance(body, dict):
        raise TargetError('body_invalid', 400)
    if not set(body) <= BODY_KEYS:
        raise TargetError('body_unknown_field', 400)
    prompt = body.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        raise TargetError('prompt_invalid', 400)
    if len(prompt) > MAX_PROMPT_CHARS:
        raise TargetError('prompt_too_long', 400)
    use_semantic = _flag(body, 'useSemantic', True)
    use_selector = _flag(body, 'useSelector', False)
    timeout_ms = body.get('timeoutMs', TIMEOUT_MS_DEFAULT)
    if type(timeout_ms) is not int or not TIMEOUT_MS_MIN <= timeout_ms <= TIMEOUT_MS_MAX:
        raise TargetError('timeoutMs_invalid', 400)
    search_need = body.get('searchNeed', 'observe')
    if not isinstance(search_need, str) or search_need not in SEARCH_NEED_MODES:
        raise TargetError('searchNeed_invalid', 400)
    return prompt, use_semantic, use_selector, timeout_ms, search_need


def _number(value):
    """A finite JSON number (``bool`` as 0/1), or None."""
    if type(value) is bool:
        return int(value)
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return None


def _count(value):
    return value if type(value) is int else None


def _text(value):
    return value if isinstance(value, str) else None


def _rows(rows, score_key, out_key):
    return [{'path': str(row.get('path') or ''), 'blob': str(row.get('hash') or ''),
             out_key: _number(row.get(score_key)), 'rank': _count(row.get('rank'))}
            for row in rows or () if isinstance(row, dict)]


def _selector(raw):
    raw = raw if isinstance(raw, dict) else {}
    decisions = []
    for row in raw.get('decisions') or ():
        if isinstance(row, dict):
            decision = str(row.get('decision') or '')
            decisions.append({'path': str(row.get('path') or ''),
                              'picked': decision in PICKED_DECISIONS, 'reason': decision})
    return {'ran': raw.get('ran') is True, 'reason': _text(raw.get('reason')),
            'checkpoint': _text(raw.get('checkpoint')),
            'final': [{'path': str(row.get('path') or ''), 'sha': str(row.get('hash') or '')}
                      for row in raw.get('final') or () if isinstance(row, dict)],
            'decisions': decisions}


def _search_need(raw):
    if not isinstance(raw, dict):
        return None
    terms = _count(raw.get('terms'))
    atoms = _count(raw.get('atoms'))
    hit = _count(raw.get('hit'))
    rare = _count(raw.get('rare'))
    return {
        'mode': str(raw.get('mode') or ''),
        'decision': str(raw.get('decision') or ''),
        'rule': str(raw.get('rule') or ''),
        'terms': 0 if terms is None else terms,
        'span': _text(raw.get('span')),
        'atoms': 0 if atoms is None else atoms,
        'hit': 0 if hit is None else hit,
        'rare': 0 if rare is None else rare,
        'truncated': raw.get('truncated') is True,
        'probeMs': _number(raw.get('probeMs')),
        'score': _number(raw.get('score')),
    }


def playground_response(view):
    """``DryRunRecallResponse`` of a ``DryRunRecallResult.as_dict()`` view."""
    semantic = view.get('semanticList')
    generation = view.get('generation')
    timings = {}
    for key, value in (view.get('timings') or {}).items():
        number = _number(value)
        if number is not None:
            timings[str(key)] = number
    return {
        'route': '' if view.get('route') is None else str(view['route']),
        'linked': view.get('linked') is True,
        'outcome': str(view.get('outcome') or ''),
        'reason': str(view.get('reason') or ''),
        'generation': None if generation is None else str(generation),
        'lexicalLists': [{'query': str(lane.get('query') or ''),
                          'rows': _rows(lane.get('rows'), 'score', 'score')}
                         for lane in view.get('lexicalLists') or () if isinstance(lane, dict)],
        'semanticList': None if semantic is None else _rows(semantic, 'cosine', 'cosine'),
        'fusedList': _rows(view.get('fusedList'), 'rrfScore', 'rrfScore'),
        'selectorResult': _selector(view.get('selectorResult')),
        'semanticStatus': _text(view.get('semanticStatus')),
        'vectorCoveredMembers': _count(view.get('vectorCoveredMembers')),
        'vectorEligibleMembers': _count(view.get('vectorEligibleMembers')),
        'fallbackReason': _text(view.get('fallbackReason')),
        'searchNeed': _search_need(view.get('searchNeed')),
        'notes': [str(note) for note in view.get('notes') or ()],
        'timings': timings,
    }


def query_playground(target_id, body, *, home=None):
    """The dry run of ``body['prompt']`` in the proved checkout of ``target_id`` (``DryRunRecallResponse``)."""
    from memvane.recall import api as recall
    prompt, use_semantic, use_selector, timeout_ms, search_need = parse_body(body)
    resolved = resolve_target(target_id, home=home)
    result = recall.dry_run_recall(resolved['targetRoot'], prompt,
                                   deadline=time.monotonic() + timeout_ms / 1000.0,
                                   use_semantic=use_semantic, use_selector=use_selector,
                                   search_need=search_need)
    return playground_response(result.as_dict())


def _edit_install_proof(row, install_id):
    from memvane.journal import api as journal

    # This proof checks the selected journal and route metadata without opening
    # the recipient index store, taking a writer lease, or repairing a journal.
    try:
        with journal.read_only_journals(deadline=time.monotonic() + 0.25):
            decision = journal.select_notification_route(row['targetRoot'])
            proof = journal.verify_notification_target(decision)
            record = journal.inspect_journal(proof['journalPath'])
            identity = (record['state'], record['epoch'], record['installId'], record['scopeId'], record['projectInode'])
            expected = ('selected', proof['selectionEpoch'], install_id, proof['scopeId'],
                        Path(row['targetRoot']).stat().st_ino)
            if identity != expected:
                raise ValueError('selected_project_identity_changed')
    except (OSError, ValueError, TypeError, KeyError):
        raise TargetError('target_unproved', 409) from None
    if (proof.get('installId') != install_id or proof.get('projectRoot') != row['targetRoot']
            or proof.get('scopeId') != row.get('incarnation')):
        raise TargetError('target_scope_mismatch', 409)
    return proof


def install_edit_case(install_id, request_id, *, home=None):
    from memvane.learning import api as learning

    if read_adapters.edit_request_id(request_id) is None:
        raise TargetError('edit_request_id_invalid', 400)
    row = next((row for row in read_adapters._rows(read_adapters._registry(home)) if row['installId'] == install_id
                and row.get('kind') == 'main' and row.get('status') == 'active'), None)
    if row is None:
        raise TargetError('target_unknown', 404)
    proof = _edit_install_proof(row, install_id)
    events = read_adapters._raw_events(Path(proof['journalPath']).parent)
    if events is None:
        raise TargetError('events_unreadable', 503)
    if not any(read_adapters._edit_event_request(event, install_id) == request_id for event in events):
        return None
    try:
        value = learning.inspect_project(row['targetRoot'], edit_request_id=request_id, home=home)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        raise TargetError('edit_input_unavailable', 503) from None
    if _edit_install_proof(row, install_id) != proof:
        raise TargetError('target_scope_mismatch', 409)
    return value
