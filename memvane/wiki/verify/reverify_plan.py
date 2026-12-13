"""One-time inventory of prior inconclusive reviews and their exact source quotes."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import unicodedata
import uuid

from memvane.kernel.paths import now_iso
from memvane.wiki.card import api as card
from memvane.wiki.card import types as card_types
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import VERIFY_RECHECK_KIND, VERIFY_RETRO_PLAN_KEY, VERIFY_VERDICT_KIND
from memvane.wiki.verify import review_queue
from memvane.wiki.verify.manual_requeue import _compile_record, _first_source
from memvane.wiki.verify.verdict_proof import revision_proof_digest, revisions_digest
from memvane.wiki.workspace import api as workspace


_REGENERATE = frozenset(('quote_evidence_missing', 'quote_path_unknown', 'quote_range_invalid',
                         'quote_not_unique', 'quote_text_mismatch'))
_MAX_CLAIMS = 64
_MAX_QUOTE_CHARS = 4000
_MAX_SOURCE_BYTES = 4 * 1024 * 1024


def _normalized(text):
    return unicodedata.normalize('NFC', text.replace('\r\n', '\n'))


def _unique_quote_reason(quote, text):
    first = text.find(quote)
    if first < 0:
        return 'quote_text_mismatch'
    return 'quote_not_unique' if text.find(quote, first + 1) >= 0 else None


def _check_quote(claim, snapshots):
    path = claim.get('sourcePath')
    if not isinstance(path, str) or path not in snapshots:
        return 'quote_path_unknown'
    quote = claim['quote']
    if len(quote) > _MAX_QUOTE_CHARS:
        return 'quote_evidence_missing'
    text = snapshots[path]
    if 'startLine' in claim or 'endLine' in claim:
        start, end = claim.get('startLine'), claim.get('endLine')
        lines = text.splitlines(keepends=True)
        if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(lines):
            return 'quote_range_invalid'
        selected = ''.join(lines[start - 1:end])
        return None if _normalized(quote) in _normalized(selected) else 'quote_text_mismatch'
    result = _unique_quote_reason(quote, text)
    if result != 'quote_text_mismatch':
        return result
    return _unique_quote_reason(_normalized(quote), _normalized(text))


def _quote_reason(claims, snapshots):
    if not isinstance(claims, list) or len(claims) > _MAX_CLAIMS:
        return 'quote_evidence_missing'
    cited = [claim for claim in claims if isinstance(claim, dict)
             and isinstance(claim.get('quote'), str) and claim['quote'].strip()]
    if not cited:
        return 'quote_evidence_missing'
    for claim in cited:
        reason = _check_quote(claim, snapshots)
        if reason is not None:
            return reason
    return None


def _snapshots(root, config, revisions):
    allow = card.allow_roots_of(config)
    snapshots = {}
    for revision in revisions:
        path = revision['path']
        resolved, reason = card.resolve_existing_source(path, root, allow)
        if resolved is None:
            unavailable = {'missing': 'source_changed', 'stat_failed': 'source_io', 'resolve_failed': 'source_io'}
            return {}, unavailable.get(reason, 'source_unavailable')
        if path in snapshots:
            return {}, 'source_unavailable'
        try:
            if resolved.stat().st_size > _MAX_SOURCE_BYTES:
                return {}, 'source_unavailable'
            stable = card.snapshot_bytes(resolved, strict=True)
        except FileNotFoundError:
            return {}, 'source_changed'
        except OSError:
            return {}, 'source_io'
        if stable is None:
            return {}, 'source_io'
        if (stable[0]['sha256'] != revision['sha256'] or stable[0]['size'] != revision['size']):
            return {}, 'source_changed'
        try:
            snapshots[path] = stable[1].decode('utf-8')
        except UnicodeError:
            return {}, 'source_unavailable'
    return snapshots, None


def _last_raw(store, target, origin, sha, revisions, verdict):
    for row in reversed(store.verify_job_records([target])):
        job = row['payload']
        raw = job.get('_verdict')
        if (job.get('kind', 'review') != 'review' or not isinstance(raw, dict)
                or job.get('_publishOrigin') != origin
                or job.get('expectedTargetHash') != sha
                or revisions_digest(job.get('sourceRevisions')) != revisions):
            continue
        if (row['state'] != 'done' or row['reason'] != 'kept' or raw.get('verdict') != 'inconclusive'
                or not all(raw.get(field) == verdict.get(field) for field in ('engine', 'reasons'))):
            return None
        return raw
    return None


def _proposal(root, config, store, target, saved, skip):
    from memvane.wiki.verify.wiki_verify_worker import plan_verify_attempts, verify_cfg_of

    wiki = review_queue._wiki_dir(root, config)
    visible = review_queue._card_at(root, wiki, target)
    owned = review_queue._machine_generated(visible[1]) if visible else None
    if owned is None or not card.card_sources_allowed(visible[1], skip, include_declared=True):
        return None, 'card_ineligible'
    revisions, source_hash = owned
    sha = hashlib.sha256(visible[0]).hexdigest()
    proof = revision_proof_digest(sha, revisions)
    revision = revisions_digest(revisions)
    verdict = saved['payload']
    generations = [row for row in store.generation_records([target]) if row.get('originKey')]
    generation = generations[-1] if generations else {}
    origin = generation.get('originKey', '')
    matches = (origin.startswith('publish:') and generation.get('cardSha256') == sha
               and generation.get('sourceRevisionsDigest') == revision)
    migrated = origin.startswith('v1-manifest:') and generation.get('sourceHash') == source_hash
    if (not (matches or migrated) or proof != saved['bodyHash']
            or verdict.get('publishOrigin') not in (None, origin)
            or verdict.get('verdict') != 'inconclusive'
            or generation.get('initialReviewJobId')):
        return None, 'unproved_history'
    raw = _last_raw(store, target, origin, sha, revision, verdict)
    producing = verdict.get('producedBy') or generation.get('engine') or verdict.get('engine')
    if not review_queue._resolvable(config)(producing):
        return None, 'engine_unavailable'
    compile_cfg = config.get('compile') or {}
    attempts, _, _ = plan_verify_attempts(compile_cfg, verify_cfg_of(compile_cfg), producing,
                                          cli=review_queue._verify_cli())
    if not attempts:
        return None, 'engine_unavailable'
    try:
        inode = (root / target).lstat().st_ino
    except OSError:
        return None, 'card_ineligible'
    sources = [{'kind': 'file', 'path': item['path'], 'collection': item['collection']} for item in revisions]
    job = {'ts': now_iso(), 'kind': 'review', 'targetPath': target, 'engine': producing,
           'trigger': 'retroactive_review', 'sources': sources, 'authoritativeSources': sources,
           'sourceRevisions': revisions, 'expectedTargetHash': sha, 'sourceHash': source_hash,
           '_publishOrigin': origin}
    anchor = {'origin': origin, 'generationId': generation['id'], 'cardSha256': sha,
              'sourceRevisionsDigest': revision, 'inode': inode, 'verifyEngine': attempts[0]['engine']}
    snapshots, reason = _snapshots(root, config, revisions)
    if reason is None:
        reason = _quote_reason(raw.get('claims') if raw else None, snapshots)
    proposal = {'anchor': anchor, 'job': job, 'proof': proof, 'verdict': verdict,
                'verdictNs': saved['updatedNs'], 'reason': reason}
    if reason in _REGENERATE:
        resolved, revision_row, _ = _first_source(root, config, revisions)
        if resolved is not None:
            proposal['source'], _ = _compile_record(root, config, resolved, revision_row, producing)
    return proposal, reason


def _inventory(root, config, store, selected_route, blocked, current):
    excluded = Counter(current.get('excluded', {}))
    proposals = current.get('proposals', [])
    retry = []
    skip = review_queue._skip_paths_of(config, selected_route)
    all_saved = store.suppression_rows(VERIFY_VERDICT_KIND)
    pending = current.get('retry')
    if pending is None:
        selected = {target: None for target, value in all_saved.items()
                    if value['payload'].get('verdict') == 'inconclusive'}
        open_targets = {item['payload']['targetPath'] for item in store.queued_jobs(
            'verify', states=('queued', 'claimed', 'deferred')) if item['payload'].get('targetPath')}
    else:
        selected = pending
        open_targets = set()
    for target, previous in selected.items():
        saved = all_saved.get(target)
        if target in blocked or target in open_targets or saved is None:
            excluded['active_or_missing'] += 1
            continue
        proposal, reason = _proposal(root, config, store, target, saved, skip)
        if previous and (proposal is None or proposal['anchor'] != previous['anchor']
                         or proposal['verdictNs'] != previous['verdictNs']):
            excluded['plan_input_changed'] += 1
        elif reason == 'source_io' and pending is None and proposal is not None:
            retry.append((target, proposal))
        elif proposal is None:
            excluded[reason] += 1
        else:
            proposals.append(proposal)
    return proposals, excluded, dict(retry)


def prepare_plan(root, config, store, selected_route, blocked):
    """Publish the immutable estimate, then claim only still-current members of its inventory."""
    root = Path(root).resolve()
    current = json.loads(store.meta_get(VERIFY_RETRO_PLAN_KEY) or '{}')
    if current.get('state') != 'published':
        plan_id = current.get('planId') or uuid.uuid4().hex
        if current.get('state') == 'rechecking':
            proposals, excluded = current['proposals'], Counter(current['excluded'])
            excluded['source_io'] += len(current['retry'])
        else:
            if current.get('retry'):
                # Rule 1: a crash cannot create another source I/O confirmation attempt.
                store.meta_set(VERIFY_RETRO_PLAN_KEY, json.dumps({**current, 'state': 'rechecking'}))
            proposals, excluded, retry = _inventory(root, config, store, selected_route, blocked, current)
            if retry:
                # Rule 1: the inventory and its single next-pass confirmation survive restart.
                store.meta_set(VERIFY_RETRO_PLAN_KEY, json.dumps({
                    'planId': plan_id, 'proposals': proposals, 'excluded': excluded, 'retry': retry,
                }))
                return True
        # Rule 1: publish the log, summary and plan entries before materializing any queue row.
        store.publish_recheck_plan(plan_id, proposals, excluded)
        current = json.loads(store.meta_get(VERIFY_RETRO_PLAN_KEY))
    for target, row in store.suppression_rows(VERIFY_RECHECK_KIND).items():
        entry = row['payload']
        if entry.get('planId') != current['planId'] or entry.get('state') not in ('plan_review', 'plan_regenerate'):
            continue
        job = entry['job']
        live_job = {**job, '_autoReverify': entry['anchor']}
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            ready = target not in blocked and review_queue.auto_resume_state(root, config, live_job, True) == 'ready'
            # Rule 1: the insert and plan-receipt CAS share one transaction.
            store.consume_recheck_plan_entry(target, current['planId'], current=ready)
    return False
