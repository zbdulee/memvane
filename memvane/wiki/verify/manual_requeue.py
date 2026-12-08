"""Explicit manual requeue (dashboard / CLI) for review and recompile jobs.

Never called from an automatic loop: a person asks for one card at a time. State table
(every rejected cell writes nothing and costs zero paid calls; a queued cell costs the one
review / extraction the request names):

| live card / ledger                                              | enqueue_manual_review      | enqueue_manual_recompile |
|-----------------------------------------------------------------|----------------------------|--------------------------|
| no file, symlink, dot folder, outside the wiki, not utf-8       | rejected card_not_found    | rejected card_not_found  |
| human-written, no managed block, no sourceRevisions             | rejected not_machine_gen.  | rejected not_machine_gen.|
| machine card, status verified / other                           | rejected not_generated     | rejected not_generated   |
| generated, a source changed or is gone                          | rejected source_stale      | see sources below        |
| generated, fresh, engine unresolvable                           | rejected engine_unknown    | queued (engine unknown)  |
| generated, fresh, open queued/claimed verify row of the target  | rejected already_queued    | (not consulted)          |
| generated, fresh, last row done/kept (inconclusive / fail)      | queued manual_reverify     | queued manual_recompile  |
| generated, fresh, ledger says done/verified (git checkout)      | queued manual_reverify     | queued manual_recompile  |
| generated, fresh, last row dropped (requeue_exhausted)          | queued manual_reverify     | queued manual_recompile  |
| generated, fresh, no verify row at all                          | queued manual_reverify     | queued manual_recompile  |
| recompile: every cited source missing                           | -                          | rejected source_deleted  |
| recompile: a cited source unreadable / outside the allow roots  | -                          | rejected source_unavailable |
| recompile: cited path is not an allowed card source             | -                          | rejected source_not_eligible |
| recompile: open queued/claimed compile row of that source       | -                          | rejected already_queued  |
| recompile: first existing source, no open compile row           | -                          | queued manual_recompile  |
| crash between the checks and the insert                         | nothing queued             | nothing queued           |
| two requests race                                               | the second is already_queued (check and insert share one transaction) |

``expectedTargetHash`` is the live bytes, so a person who edits the card before the verifier
claims the row turns it into ``changed_before_verify`` instead of a verdict on stale bytes.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3

from memvane.kernel.paths import now_iso as _now_iso
from memvane.settings import types as settings_types
from memvane.wiki.card import api as yaml_scalars, types as wiki_markers

MANUAL_REVIEW_TRIGGER = 'manual_reverify'
MANUAL_RECOMPILE_TRIGGER = 'manual_recompile'


def _manual_result(status: str, target: str, engine=None, reason=None) -> dict:
    return {'status': status, 'reason': reason, 'targetPath': target, 'engine': engine}


def _owned_card(root: Path, config: dict, target_rel, *,
                allowed_statuses: tuple[str, ...] = ('generated',)) -> tuple[tuple | None, str | None]:
    """((bytes, revisions, sourceHash), None) of a machine-owned card in ``allowed_statuses``, else (None, reason)."""
    from memvane.wiki.verify import review_queue as _rq
    card = _rq._card_at(root, _rq._wiki_dir(root, config), target_rel)
    if card is None:
        return None, 'card_not_found'
    data, text = card
    meta, valid = yaml_scalars.parse_frontmatter(text)
    front = wiki_markers.FRONTMATTER_RE.match(text)
    marker = wiki_markers.AUTO_START_RE.search(text)
    revisions = yaml_scalars.frontmatter_source_revisions(front.group(1)) if front else []
    if not (valid and front and marker and revisions
            and meta.get('createdBy') in wiki_markers.CREATED_BY_NAMES):
        return None, 'not_machine_generated'
    if meta.get('status') not in allowed_statuses:
        return None, 'not_generated'
    return (data, revisions, marker.group(1)), None


def _owned_generated(root: Path, config: dict, target_rel) -> tuple[tuple | None, str | None]:
    """((bytes, revisions, sourceHash), None) of a machine-owned ``generated`` card, else (None, reason)."""
    return _owned_card(root, config, target_rel, allowed_statuses=('generated',))


def _latest_engines(root: Path) -> tuple[dict, set]:
    from memvane.wiki.verify import review_queue as _rq
    try:
        return _rq._engines(root)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return {}, set()  # No readable ledger: no recorded engine; the caller decides.


def _verify_enabled(config: dict) -> bool:
    compile_cfg = config.get('compile') if isinstance(config.get('compile'), dict) else {}
    vcfg = compile_cfg.get('verify') if isinstance(compile_cfg.get('verify'), dict) else {}
    return bool(vcfg.get('enabled', True))


def _observe_source(root, allow, revision):
    resolved, reason = yaml_scalars.resolve_existing_source(revision['path'], root, allow)
    if resolved is None:
        return (None, None) if reason == 'missing' else None
    try:
        stable = yaml_scalars.snapshot_bytes(resolved, strict=True)
    except OSError:
        return None
    if stable is None or yaml_scalars.resolve_existing_source(revision['path'], root, allow)[0] != resolved:
        return None
    return str(resolved), stable[0]['sha256']


def _source_proof(root, config, revisions):
    root = Path(root).resolve()
    allow = yaml_scalars.allow_roots_of(config)
    if not revisions or any(yaml_scalars.normalize_source_revision(item) is None for item in revisions):
        return None, [], None
    observations = [_observe_source(root, allow, revision) for revision in revisions]
    if any(item is None for item in observations):
        return None, [], None
    encoded = json.dumps(observations, ensure_ascii=True, separators=(',', ':')).encode()
    actual = [item[1] for item in observations]
    if all(sha is None for sha in actual):
        return None, [], 'source_deleted'
    changed = any(sha != revision['sha256'] for sha, revision in zip(actual, revisions))
    stale = 'source_deleted' if None in actual else 'source_changed' if changed else None
    return hashlib.sha256(encoded).hexdigest(), observations, stale


def manual_source_proof(root, config, revisions):
    digest, _, stale = _source_proof(root, config, revisions)
    return digest, stale


class _ApprovalChanged(ValueError):
    pass


def _approved_writer(root, config, target_rel, approval, before_insert, record=None, *,
                     allowed_statuses: tuple[str, ...] = ('generated',)):
    if approval is None:
        return None

    def check():
        owned, _ = _owned_card(root, config, target_rel, allowed_statuses=allowed_statuses)
        if owned is None or hashlib.sha256(owned[0]).hexdigest() != approval[0]:
            raise _ApprovalChanged
        digest, observed, stale = _source_proof(root, config, owned[1])
        if digest is None or digest != approval[1]:
            raise _ApprovalChanged
        if record is None and stale is not None:
            raise _ApprovalChanged
        if record is not None and not _compile_revision_matches(root, owned[1], observed, record):
            raise _ApprovalChanged

    def prepare():
        check()
        # The first wake can start another process. Recheck after that boundary.
        if before_insert is not None and before_insert():
            check()

    return prepare


def _compile_revision_matches(root, revisions, observed, record):
    resolved_root = root.resolve()
    candidates = [(*_source_priority(resolved_root, Path(name), sha != revision['sha256']), index)
                  for index, (revision, (name, sha)) in enumerate(zip(revisions, observed)) if name is not None]
    index = min(candidates)[2]
    chosen, source = revisions[index], record['source']
    return (chosen['path'] == source['path'] and chosen['collection'] == source['collection']
            and observed[index][1] == record['contentRevision'])


def enqueue_manual_review(root: Path, config: dict, target_rel: str, *, engine: str | None = None,
                          approval=None, before_insert=None, progress=None, engine_context=None) -> dict:
    """Queue one ``kind: review`` row for a machine-owned, ``generated``, fresh card.

    Prior ``done: kept`` rows (``inconclusive``/``fail``) and a Git checkout that left the
    ledger at ``done: verified`` beside a ``generated`` card do not block it. ``engine`` is
    the producing engine (default: the target's latest verify row, else the project's only
    engine). Returns ``{'status': 'queued'|'rejected', 'reason', 'targetPath', 'engine'}``;
    ``reason`` is ``card_not_found``, ``not_machine_generated``, ``not_generated``,
    ``verify_disabled``, ``source_stale``, ``already_queued`` or ``engine_unknown`` when
    rejected. A rejection writes nothing. Manual only: no background loop calls this.
    """
    from memvane.wiki.verify import review_queue as _rq
    if not _verify_enabled(config):
        return _manual_result('rejected', target_rel, engine, 'verify_disabled')
    root = Path(root)
    owned, reason = _owned_generated(root, config, target_rel)
    if owned is None:
        return _manual_result('rejected', target_rel, engine, reason)
    data, revisions, source_hash = owned
    if not _rq._fresh(root, config, revisions):
        return _manual_result('rejected', target_rel, engine, 'source_stale')
    resolvable = _rq._resolvable(config)
    if engine is None:
        by_target, every = _latest_engines(root) if engine_context is None else engine_context
        candidate = by_target.get(target_rel)
        engine = candidate if resolvable(candidate) else (next(iter(every)) if len(every) == 1 else None)
    if not resolvable(engine):
        return _manual_result('rejected', target_rel, engine, 'engine_unknown')
    sources = [{'kind': 'file', 'collection': r['collection'], 'path': r['path']} for r in revisions]
    payload = {'ts': _now_iso(), 'kind': 'review', 'targetPath': target_rel,
               'expectedTargetHash': hashlib.sha256(data).hexdigest(),
               'sources': sources, 'sourceRevisions': revisions, 'authoritativeSources': sources,
               'sourceHash': source_hash, 'engine': engine, 'trigger': MANUAL_REVIEW_TRIGGER}
    # The checked live bytes and the payload must also be the same if the file
    # changed after it was read for the payload and was restored before the gate.
    if approval is not None and payload['expectedTargetHash'] != approval[0]:
        return _manual_result('rejected', target_rel, engine, 'wiki_action_preview_changed')
    gate = _approved_writer(root, config, target_rel, approval, before_insert)
    try:
        with _rq._open(root) as store:
            queued = (store.append_verify_unless_open(payload) if gate is None else
                      store.append_verify_unless_open(payload, before_insert=gate, progress=progress))
    except _ApprovalChanged:
        return _manual_result('rejected', target_rel, engine, 'wiki_action_preview_changed')
    except (OSError, ValueError, sqlite3.Error):
        return _manual_result('rejected', target_rel, engine, 'ledger_unavailable')
    return _manual_result('queued' if queued else 'rejected', target_rel, engine,
                          None if queued else 'already_queued')


def _source_priority(root_resolved: Path, resolved: Path, stale: bool) -> tuple[int, int]:
    return (0 if stale else 1, 0 if resolved.is_relative_to(root_resolved) else 1)


def _first_source(root: Path, config: dict, revisions: list):
    """(resolved path, its revision, None) preferring stale root-relative sources, else (None, None, reason)."""
    allow = yaml_scalars.allow_roots_of(config)
    root_resolved = Path(root).resolve()
    reasons, found = [], []
    for index, revision in enumerate(revisions):
        resolved, why = yaml_scalars.resolve_existing_source(revision['path'], root_resolved, allow)
        if resolved is None:
            reasons.append(why)
            continue
        state = yaml_scalars.check_card({'sourceRevisions': [revision]}, root_resolved, allow).get('state')
        found.append((*_source_priority(root_resolved, resolved, state == wiki_markers.STALE),
                      index, resolved, revision))
    if found:
        _, _, _, resolved, revision = min(found, key=lambda item: item[:3])
        return resolved, revision, None
    return None, None, 'source_deleted' if all(why == 'missing' for why in reasons) else 'source_unavailable'


def _compile_record(root: Path, config: dict, resolved: Path, revision: dict, engine: str):
    """(forced source-queue row, None) for one cited source, else (None, reason).

    The row is the shape ``wiki_compile_enqueue._source_record`` writes plus the stable content
    revision and ``forceRecompile``; the compile worker re-checks collection role and exclusion
    when it claims the row.
    """
    from memvane.wiki.workspace import api as workspace
    path = revision['path']
    if not yaml_scalars.card_sources_allowed({'path': path}, report=True):
        return None, 'source_not_eligible'
    stable = yaml_scalars.snapshot_bytes(resolved)
    if stable is None:
        return None, 'source_unavailable'
    record = {'ts': _now_iso(), 'trigger': MANUAL_RECOMPILE_TRIGGER, 'engine': engine, 'cwd': str(root.resolve()),
              'source': {'kind': 'file', 'path': path, 'collection': revision['collection']},
              'contentRevision': stable[0]['sha256'], 'forceRecompile': True}
    try:
        selected = workspace.selected(root)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None, 'route_unavailable'
    if selected is not None:
        record['selectedRoute'] = workspace.route_identity(selected)
    return record, None


def enqueue_manual_recompile(root: Path, config: dict, target_rel: str, *, approval=None,
                             before_insert=None, progress=None, engine_context=None) -> dict:
    """Queue one forced ``compile_jobs`` row (``trigger='manual_recompile'``) for a card's source.

    A card cites its ``sourceRevisions``; the first one that still exists is recompiled. All
    sources deleted rejects ``source_deleted``; an open ``queued``/``claimed`` compile row of
    that source rejects ``already_queued``. A stale source is the point of a recompile and
    does not reject. Manual only: no background loop calls this.
    """
    from memvane.wiki.verify import review_queue as _rq
    root = Path(root)
    allowed = ('generated', 'discarded')
    owned, reason = _owned_card(root, config, target_rel, allowed_statuses=allowed)
    if owned is None:
        return _manual_result('rejected', target_rel, None, reason)
    if approval is not None and hashlib.sha256(owned[0]).hexdigest() != approval[0]:
        return _manual_result('rejected', target_rel, None, 'wiki_action_preview_changed')
    resolved, revision, reason = _first_source(root, config, owned[1])
    if resolved is None:
        return _manual_result('rejected', target_rel, None, reason)
    by_target, every = _latest_engines(root) if engine_context is None else engine_context
    engine = by_target.get(target_rel) or (next(iter(every)) if len(every) == 1 else settings_types.UNKNOWN_ENGINE)
    record, reason = _compile_record(root, config, resolved, revision, engine)
    if record is None:
        return _manual_result('rejected', target_rel, engine, reason)
    gate = _approved_writer(root, config, target_rel, approval, before_insert,
                            record=record, allowed_statuses=allowed)
    try:
        with _rq._open(root) as store:
            queued = (store.append_compile_unless_open(record) if gate is None else
                      store.append_compile_unless_open(record, before_insert=gate, progress=progress))
    except _ApprovalChanged:
        return _manual_result('rejected', target_rel, engine, 'wiki_action_preview_changed')
    except (OSError, ValueError, sqlite3.Error):
        return _manual_result('rejected', target_rel, engine, 'ledger_unavailable')
    return _manual_result('queued' if queued else 'rejected', target_rel, engine,
                          None if queued else 'already_queued')
