"""Skip-aware comparison of a current cursor and raw observation."""
import hashlib
import json
import os
from pathlib import Path
import stat
import time

from memvane.wiki.intake.types import DiscoveryBlocked, MAX_SUPERSESSION_WITNESSES

CARD_PROOF_SECONDS = 30


def project_relative(decision, roots, key):
    name, rel = key.split('/', 1)
    return (Path(roots[name]) / rel).relative_to(decision['projectRoot']).as_posix()


def observed_delta(state, snapshot, decision, roots, max_pending):
    from memvane.settings import api as settings

    if state is None:
        return snapshot, {}, {}, 0
    project = decision['projectRoot']
    policy = settings.SkipPaths.policy(project, decision.get('localSkipPaths'),
                                       inherited=decision.get('recallSettings', {}).get('skipPaths'))
    if decision.get('skipPolicy', policy) != policy:
        from memvane.wiki.intake.types import DiscoveryBusy
        raise DiscoveryBusy('skip_policy_changed')
    old, before = state['rawSnapshot'], state['pending']
    retained = dict(snapshot)
    runnable, frozen = {}, {}
    excess = 0
    for key in sorted(old.keys() | snapshot.keys() | before.keys(), key=lambda key: (key not in before, key)):
        path = project_relative(decision, roots, key)
        if settings.excluded_source(path, policy, wiki_source=True):
            _preserve_sha(retained, old, key)
            if key in before:
                frozen[key] = before[key]
            continue
        sha = snapshot.get(key)
        if key not in before and old.get(key) == sha:
            continue
        if len(runnable) == max_pending:
            _preserve_sha(retained, old, key)
            if key in before:
                frozen[key] = before[key]
            excess += 1
            continue
        runnable[key] = sha or before.get(key) or old[key]
    return retained, runnable, frozen, excess


def _preserve_sha(target, previous, key):
    if key in previous:
        target[key] = previous[key]
    else:
        target.pop(key, None)


def _receipt_keys(decision, roots, candidates, root):
    from memvane.wiki.pipeline.types import source_result_key

    keys = {}
    for key, sha in candidates.items():
        try:
            relative = project_relative(decision, roots, key)
            info = (root / relative).lstat()
        except (OSError, ValueError):
            continue
        if stat.S_ISREG(info.st_mode):
            revision = dict(collection=key.split('/', 1)[0], path=relative, sha256=sha, size=info.st_size)
            keys[source_result_key(revision)] = (key, revision)
    return keys


def _stable_revision(root, revision):
    return _matching_snapshot(root, revision) is not None


def _matching_snapshot(root, revision):
    from memvane.settings.api import SkipPaths
    from memvane.wiki.card import api as card

    rel = revision['path']
    try:
        if SkipPaths.physical_path(root, rel) != rel:
            return None
        current = card.snapshot_bytes(root / rel, strict=True)
        if current is None or SkipPaths.physical_path(root, rel) != rel:
            return None
    except (OSError, ValueError):
        return None
    return current if (current[0]['sha256'], current[0]['size']) == (revision['sha256'], revision['size']) else None


def settle_receipts(decision, roots, candidates, ledger, recheck, *, compile_cfg=None):
    """Apply only exact results matched against a stable current raw revision."""
    from memvane.wiki.card import api as card
    from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND, SOURCE_RESULT_OUTCOMES

    root = Path(decision['projectRoot'])
    keys = _receipt_keys(decision, roots, candidates, root)
    if not keys:
        return set(), set(), set()
    rows = ledger.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND, keys)
    pending_events = card.unresolved_pending_refreshes_strict(root)
    if pending_events is None:
        return set(), set(), set()
    events = {item['sourcePath']: item for item in pending_events}
    previous = ledger.settled_refreshes() if events else {}
    settled, invalid, policy_paths = set(), set(), set()
    for identity, row in rows.items():
        key, revision = keys[identity]
        payload = row['payload']
        outcome = payload.get('outcome')
        if (payload.get('version') != 1 or payload.get('source') != revision
                or row['bodyHash'] != revision['sha256'] or outcome not in SOURCE_RESULT_OUTCOMES):
            invalid.add(key)
            continue
        if outcome in ('target_excluded', 'source_excluded_after_extract'):
            from memvane.settings.api import SkipPaths
            policy = SkipPaths.policy(root, decision.get('localSkipPaths'),
                                      inherited=decision.get('recallSettings', {}).get('skipPaths'))
            if card.eligible_recovery_targets(root, policy, payload):
                policy_paths.add(key)
                continue
            # The receipt remains open for a future eligible target image or policy change.
        rel = revision['path']
        if not _stable_revision(root, revision):
            continue
        recheck()
        event = events.get(rel)
        if not _settle_receipt_event(ledger, event, previous, revision):
            continue
        settled.add(key)
    guarded = _settle_revision_guards(root, decision, keys, settled | invalid, policy_paths, ledger,
                                      events, previous, recheck, compile_cfg)
    review_ready = _pending_verified_sources(root, ledger, keys, invalid | settled | guarded)
    card_ready = _live_verified_sources(root, decision, keys, invalid | settled | guarded | review_ready | policy_paths,
                                        ledger, recheck)
    return settled, guarded | review_ready | card_ready, invalid


def _settle_revision_guards(root, decision, keys, handled, policy_paths, ledger, events, previous, recheck, compile_cfg):
    """Apply the compile worker's prune and legacy verify guards before admission."""
    from memvane.wiki.engines import api as engines
    from memvane.wiki.pipeline import api as pipeline
    from memvane.wiki.pipeline.types import PRUNED_REVISION_KIND

    revisions = {key: rev for key, rev in keys.values() if key not in handled}
    pruned = ledger.suppression_rows(PRUNED_REVISION_KIND,
                                   [rev['path'] + '\n' + rev['sha256'] for rev in revisions.values()]) if revisions else {}
    cfg = compile_cfg or {}
    verify_cfg = cfg.get('verify') if isinstance(cfg.get('verify'), dict) else {}
    enabled = compile_cfg is not None and verify_cfg.get('enabled', True)
    suppressed = (ledger.suppression_rows('verify', [rev['path'] for rev in revisions.values()])
                  if enabled and revisions else {})
    supersessions = (ledger.suppression_rows('supersession', [rev['path'] for rev in revisions.values()])
                     if revisions else {})
    protected = ({key: ledger.supersession_proof(rev) for key, rev in revisions.items()
                  if key not in policy_paths and rev['path'] not in supersessions}
                 if not ledger.readonly else {})
    if not pruned and not suppressed and not supersessions and not any(protected.values()):
        return set()
    maximum = int(cfg.get('maxSourceChars', 12000) or 12000)
    settled = set()
    for key, revision in revisions.items():
        rel = revision['path']
        pruned_row = pruned.get(rel + '\n' + revision['sha256'])
        verify_row = suppressed.get(rel)
        previous_attempt = (supersessions.get(rel) or protected.get(key)) if key not in policy_paths else None
        if pruned_row is None and verify_row is None and previous_attempt is None:
            continue
        current = _matching_snapshot(root, revision)
        if current is None:
            continue
        recheck()
        if pruned_row is not None and pipeline.pruned_revision(root, revision, observe=not ledger.readonly):
            reason = 'pruned_same_revision'
        elif _verify_source_suppressed(verify_row, current[1], maximum, engines):
            reason = 'verify_inconclusive_suppressed'
        elif (previous_attempt is not None and previous_attempt['bodyHash'] == revision['sha256']
              and supersession_witness(root, decision, revision, previous_attempt['payload'])):
            if key in protected and not ledger.restore_supersession(revision, expected=previous_attempt):
                continue
            reason = 'supersession_recorded'
        else:
            continue
        if _settle_receipt_event(ledger, events.get(rel), previous, revision, reason=reason):
            settled.add(key)
    return settled


def _verify_source_suppressed(row, data, maximum, engines):
    if row is None or row['payload'].get('reason') == 'pruned_by_age':
        return False
    bounded = engines.decode_source_bounded(data, maximum)
    return bounded is not None and engines.source_body_hash(bounded[0]) == row['bodyHash']


def supersession_witness(root, decision, revision, payload):
    """Check the exact card witness used by both discovery and the worker."""
    from memvane.settings.api import decision_resolver
    from memvane.wiki.card import api as card

    try:
        wiki = Path(next(item['sourceRoot'] for item in decision['collections'] if item['role'] == 'wiki'))
        root = Path(root).resolve()
        owner = decision_resolver(decision)
        source = revision.get('path')
        label = owner(revision.get('collection'), source)
        anchors = payload.get('anchors') or {}
        if payload.get('anchorsTruncated') or len(anchors) > MAX_SUPERSESSION_WITNESSES:
            anchors = {}
        targets = payload.get('written') or anchors
        if not targets or len(targets) > MAX_SUPERSESSION_WITNESSES:
            return False
        for target in targets:
            path = root / target
            if not path.is_relative_to(wiki) or path.resolve(strict=True) != path:
                return False
            image = card.bounded_snapshot(path, limit=5_000_000, strict=True)
            if image is None:
                return False
            if image[0]['sha256'] == anchors.get(target):
                continue
            front = card.frontmatter_block(image[1].decode('utf-8'))
            sources = (card.normalize_source_revision(item) for item in card.frontmatter_source_revisions(front)) if front is not None else ()
            if front is None or not any(
                    item is not None and item.get('path') == source and owner(item.get('collection'), source) == label
                    and (item.get('sha256'), item.get('size')) == (revision.get('sha256'), revision.get('size'))
                    for item in sources):
                return False
        return True
    except (OSError, ValueError, TypeError, KeyError, StopIteration):
        return False


def _open_edit_sources(root, decision, events, ledger):
    """Only the queued edit owning this refresh can finish the verified-card handoff."""
    from memvane.wiki.intake.types import POST_TOOL_TRIGGER
    from memvane.wiki.workspace.api import route_identity

    identity = route_identity((decision, None))
    owners = set()
    for row in ledger.queued_jobs('source', states=('queued', 'claimed')):
        job = row['payload']
        if job.get('cwd') != str(root) or not _sync_claim(job, identity, (POST_TOOL_TRIGGER,)):
            continue
        source, event = job.get('source'), job.get('pendingRefresh')
        if not isinstance(source, dict) or not isinstance(event, dict):
            continue
        rel, name = source.get('path'), source.get('collection')
        if (source.get('kind') == 'file' and isinstance(name, str) and isinstance(rel, str)
                and rel in events and event.get('eventId') == events[rel]):
            owners.add((name, rel))
    return owners


def _live_verified_sources(root, decision, keys, handled, ledger, recheck):
    """Find current verified evidence with one card walk for the whole batch."""
    from memvane.settings import api as settings
    from memvane.wiki.card import api as card

    events = card.unresolved_pending_refreshes_strict(root)
    if events is None:
        return set()
    event_ids = {event['sourcePath']: event['eventId'] for event in events}
    pending = frozenset(event_ids)
    owners = _open_edit_sources(root, decision, event_ids, ledger) if events else set()
    candidates = {revision['path']: (key, revision) for key, revision in keys.values()
                  if key not in handled and (revision['path'] not in pending
                                             or (revision['collection'], revision['path']) in owners)}
    if not candidates:
        return set()
    wiki = next((Path(item['sourceRoot']) for item in decision['collections'] if item['role'] == 'wiki'), None)
    if wiki is None:
        return set()
    try:
        if wiki.is_symlink() or wiki.resolve(strict=True) != wiki:
            return set()
        matched, stale = _observe_card_proofs(wiki, decision, candidates, pending, card, settings)
    except (OSError, ValueError):
        return set()
    proved = matched - stale
    if proved:
        recheck()
    if proved & pending:
        latest = card.unresolved_pending_refreshes_strict(root)
        if latest is None:
            return set()
        current_ids = {event['sourcePath']: event['eventId'] for event in latest}
        proved -= {path for path in proved & pending if current_ids.get(path) != event_ids[path]}
    return {candidates[path][0] for path in proved if _stable_revision(root, candidates[path][1])}


def _observe_card_proofs(wiki, decision, candidates, pending, card, settings):
    """Proofs need every eligible card: one unseen card may cite a source as stale."""
    from memvane.wiki.intake.source_scan import schema3_wiki_cards
    from memvane.wiki.intake.types import DiscoveryBusy

    matched, stale = set(), set()
    owner = settings.decision_resolver(decision)
    deadline = time.monotonic() + CARD_PROOF_SECONDS
    # Membership is the store's: symlinks, links, foreign or oversized cards prove nothing.
    eligible, _ = schema3_wiki_cards(wiki)
    for relative in eligible:
        path = wiki / relative
        if time.monotonic() >= deadline:
            # A slow walk degrades this pass to worker proofs (free, cap-counted) rather than
            # holding discovery: a wiki that is always this slow would otherwise never drain.
            return set(), set()
        rel = path.relative_to(wiki)
        if any(part.startswith('.') for part in rel.parts) or settings.is_wiki_meta_page(rel):
            continue
        if path.resolve(strict=True) != path:
            raise DiscoveryBusy('card_proof_changed')
        image = card.bounded_snapshot(path, limit=5_000_000, strict=True)
        if image is None:
            # Eligible cards fit the bound, so only a concurrent write gets here.
            raise DiscoveryBusy('card_proof_changed')
        data = image[1]
        if not data.startswith(b'---\n'):
            continue
        body = card.normalize_newlines(data.decode('utf-8'))
        front = card.frontmatter_block(body)
        if front is None:
            continue
        revisions = card.frontmatter_source_revisions(front)
        if not revisions:
            stale.update(source for source in candidates if source in front)
            continue
        _apply_card_proofs(body, revisions, decision, candidates, pending, owner, card, matched, stale)
    return matched, stale


def _apply_card_proofs(body, revisions, decision, candidates, pending, owner, card, matched, stale):
    trust = {}
    pending = pending.intersection(revision.get('path') for revision in revisions)
    for revision in revisions:
        source = revision.get('path')
        if source not in candidates:
            continue
        _, live = candidates[source]
        if owner(revision.get('collection'), source) != owner(live['collection'], source):
            continue
        if (revision.get('sha256'), revision.get('size')) == (live['sha256'], live['size']):
            # An owned edit keeps its event and the worker rechecks the bytes.
            # Other pending citations still withhold this card as evidence.
            own_edit = source if source in pending else None
            if own_edit not in trust:
                blocked = pending - {source} if own_edit else pending
                trust[own_edit] = card.verified_wiki_row({'body': body}, decision, blocked)
            (matched if trust[own_edit] else stale).add(source)
        elif len(revisions) == 1 and card.auto_writable_text(body, automatic_source=True)[0]:
            stale.add(source)


def _pending_verified_sources(root, ledger, keys, settled):
    """Batch the existing replacement proof before any paid queue admission."""
    from memvane.wiki.card import api as card, types as markers
    from memvane.wiki.pipeline.types import source_result_key

    found = set()
    for row in ledger.open_verify_jobs():
        job = row['payload']
        revisions = job.get('sourceRevisions')
        if job.get('kind') != 'replace' or not isinstance(revisions, list) or len(revisions) != 1:
            continue
        revision = card.normalize_source_revision(revisions[0])
        match = keys.get(source_result_key(revision)) if revision is not None else None
        if match is None or match[0] in settled or not _stable_revision(root, match[1]):
            continue
        blob = ledger.job_blob('verify', row['jobId'])
        if _pending_image_matches(root, job, revision, blob, card, markers):
            found.add(match[0])
    return found


def _pending_image_matches(root, job, revision, blob, card, markers):
    from memvane.settings.api import SkipPaths

    try:
        rel = job.get('targetPath')
        if SkipPaths.physical_path(root, rel) != rel or blob is None:
            return False
        image = blob.decode('utf-8')
        front = markers.FRONTMATTER_RE.match(image)
        marker = markers.AUTO_START_RE.search(image)
        meta, valid = card.parse_frontmatter(image)
        live = card.snapshot_bytes(root / rel, strict=True)
        return bool(live and live[0]['sha256'] == job.get('expectedTargetHash')
                    and valid and meta.get('status') == 'generated' and front and marker
                    and marker.group(1) == job.get('sourceHash') and card.auto_writable_text(image)[0]
                    and card.frontmatter_source_revisions(front.group(1)) == [revision])
    except (OSError, ValueError, TypeError):
        return False


def _settle_receipt_event(ledger, event, previous, revision, *, reason='source_extraction_recorded'):
    if event is None:
        return True
    if previous.get(event['eventId'], {}).get('sourceSha256') == revision['sha256']:
        return True
    return not ledger.readonly and ledger.settle_event(event, revision['sha256'], reason, time.time())


def _settled_event_ids(root):
    from memvane.wiki.pipeline import api as pipeline

    try:
        with pipeline.open_pipeline(root, readonly=True) as ledger:
            return set(ledger.settled_refreshes())
    except (OSError, ValueError, RuntimeError):
        return set()


def filter_pending_paths(decision, pending, roots, snapshot, new_keys):
    """Leave an active edit event to recovery; re-open newly seen settled paths."""
    from memvane.wiki.card import api as wiki_card

    root = Path(decision['projectRoot'])
    rows = wiki_card.unresolved_pending_refreshes_strict(root)
    if not rows:
        return pending, set()
    open_events = {row['sourcePath']: row.get('eventId') for row in rows if isinstance(row.get('sourcePath'), str)}
    settled = _settled_event_ids(root) if new_keys else set()
    excluded = set()
    for key in pending.keys() & snapshot.keys():
        path = project_relative(decision, roots, key)
        if path in open_events and not (key in new_keys and open_events[path] in settled):
            excluded.add(key)
    return {key: sha for key, sha in pending.items() if key not in excluded}, excluded


def claimed_revisions(decision, roots, rows):
    """Discovery revisions that are already durable in the compile claim."""
    from memvane.wiki.intake.wiki_source_intent import SESSION_START_TRIGGER, SYNC_TRIGGER
    from memvane.wiki.workspace.api import route_identity

    project = Path(decision['projectRoot'])
    identity = route_identity((decision, None))
    result = {}
    for _raw, job in rows:
        if not isinstance(job, dict) or not _sync_claim(job, identity, (SYNC_TRIGGER, SESSION_START_TRIGGER)):
            continue
        source = job.get('source')
        if not isinstance(source, dict):
            continue
        key = _claimed_source_key(project, roots, source)
        revision = job.get('contentRevision')
        if key is not None and isinstance(revision, str):
            result[key] = revision
    return result


def active_revisions(decision, roots, pending, ledger):
    if not pending:
        return set()
    if ledger is None:
        from memvane.wiki.pipeline import api as pipeline

        try:
            with pipeline.open_pipeline(Path(decision['projectRoot']), readonly=True) as store:
                return active_revisions(decision, roots, pending, store)
        except FileNotFoundError:
            return set()
    rows = ledger.queued_jobs('source', states=('queued', 'claimed'))
    revisions = claimed_revisions(decision, roots, [(None, item['payload']) for item in rows])
    return {key for key in pending if pending[key] == revisions.get(key)}


def _claimed_source_key(project, roots, source):
    name, path = source.get('collection'), source.get('path')
    if not isinstance(name, str) or name not in roots or not isinstance(path, str):
        return None
    try:
        relative = (project / path).relative_to(roots[name]).as_posix()
    except ValueError:
        return None
    return name + '/' + relative


def _sync_claim(job, identity, triggers):
    return (job.get('selectedRoute') == identity and job.get('trigger') in triggers
            and not any(job.get(flag) for flag in ('sourceDelete', 'forceRecompile',
                                                   'sharedEnqueued', 'initialBackfill')))


def _archive(path):
    from memvane.kernel.atomic_rename import write_new_file
    from memvane.wiki.intake.wiki_discovery import _read_bytes

    raw = _read_bytes(path, private=False)
    if raw is None:
        raise DiscoveryBlocked('cursor_archive_unavailable')
    archive = path.with_name(path.name + '.damaged-' + hashlib.sha256(raw).hexdigest())
    try:
        write_new_file(archive, raw)
    except FileExistsError:
        # A failed cursor replacement may have left this exact image backed up.
        if _read_bytes(archive) != raw:
            raise DiscoveryBlocked('cursor_archive_unavailable') from None


def policy_digest(decision):
    from memvane.settings.api import SkipPaths
    from memvane.wiki.intake.wiki_discovery import _encode
    from memvane.wiki.intake.types import DiscoveryBusy
    policy = SkipPaths.policy(decision['projectRoot'], decision.get('localSkipPaths'),
                              inherited=decision.get('recallSettings', {}).get('skipPaths'))
    if decision.get('skipPolicy', policy) != policy:
        raise DiscoveryBusy('skip_policy_changed')
    return hashlib.sha256(_encode(policy)).hexdigest()


def read_cursor(path, decision, generations, digest):
    """Return usable delta state, full-discovery reason and whether to archive."""
    from memvane.wiki.intake.wiki_discovery import STATE_SCHEMA, _read, _validate_state

    try:
        value = _read(path)
        if value is None:
            return None, 'missing', False
        if not isinstance(value.get('schema'), str):
            raise DiscoveryBlocked('state_corrupt')
        if value.get('schema') != STATE_SCHEMA:
            return None, 'schema', False
        _validate_state(value, decision)
    except DiscoveryBlocked as exc:
        return None, str(exc), True
    if value['baseGen'] not in generations:
        return None, 'lagging', False
    if value['policyDigest'] != digest:
        return None, 'policy_changed', False
    return value, None, False


def save_cursor(path, value, diagnostic, *, damaged):
    from memvane.wiki.intake.wiki_discovery import _write

    if damaged:
        try:
            _archive(path)
        except (OSError, DiscoveryBlocked):
            diagnostic.update(cursorWrite='retry', cursorArchive='retry')
            return
        diagnostic['cursorArchive'] = 'preserved'
    try:
        _write(path, value)
    except (OSError, DiscoveryBlocked):
        diagnostic['cursorWrite'] = 'retry'
    else:
        diagnostic['cursorWrite'] = 'written'


def _checkpoint_skipped(ledger, decision, used, full, progress_key, progress):
    if ledger is not None:
        spent_key = 'discovery.spentGrants:' + decision['scopeId']
        updates = {spent_key: json.dumps(sorted(used))}
        if full:
            updates[progress_key] = progress(set())
        # 1: persist consumption with the handed-off prefix before a cursor ACK can be lost.
        ledger.meta_update_many(tuple(updates), lambda _values: updates)


def finish_discovery(decision, pending, snapshot, frozen, new_keys, roots, cfg, live, engines, ledger,
                      full, progress_key, progress, queue_settlement, overflow, recheck, commit, report,
                      grants_path, used, initial, head):
    from memvane.wiki.intake.wiki_discovery import _drop, _outcome, _project_config, _wake_compile_best_effort

    if not pending:
        if ledger is not None and full:
            # 3: sweep progress is an optimization; a lost write repeats receipt-settled keys.
            ledger.meta_set(progress_key, progress(set()))
        if not overflow:
            # 3: absent IDs already meet the postcondition, and storage errors propagate.
            _drop(grants_path, decision, used, provisional=False)
        return report(_outcome('drained', generation=head, pending=0), dispatch=not overflow)
    if not live:
        if ledger is not None and full:
            # 3: sweep progress is an optimization; a lost write repeats receipt-settled keys.
            ledger.meta_set(progress_key, progress(pending))
        return report(_outcome('pending', 'no_accepted_grant', generation=head,
                               pending=len(pending)))
    cfg = cfg if cfg is not None else _project_config(decision)
    to_enqueue, skipped_pending = filter_pending_paths(decision, pending, roots, snapshot, new_keys)
    if skipped_pending and not to_enqueue:
        _checkpoint_skipped(ledger, decision, used, full, progress_key, progress)
        # 3: absent IDs already meet the postcondition, and storage errors propagate.
        _drop(grants_path, decision, used, provisional=False)
        commit(snapshot, frozen, used)
        _wake_compile_best_effort(decision['projectRoot'])
        return report(_outcome('drained', generation=head, pending=0, queued=0), dispatch=False)
    result = _enqueue_discovery(decision, cfg, to_enqueue, roots, snapshot, live, engines, recheck,
                                ledger, queue_settlement)
    if result is None:
        # 3: absent IDs already meet the postcondition, and storage errors propagate.
        _drop(grants_path, decision, used, provisional=False)
        return report(_outcome('pending', 'compile_trigger_denied', generation=head, pending=len(pending)))
    deferred = deferred_keys(result)
    pending = {path: sha for path, sha in pending.items() if path in deferred}
    commit(snapshot, {**frozen, **pending}, used)
    # 3: the queue settlement already persisted these IDs as spent; storage errors propagate.
    _drop(grants_path, decision, used, provisional=False)
    if skipped_pending:
        _wake_compile_best_effort(decision['projectRoot'])
    # Source changes keep their original one-enqueue grant cap. A separate
    # bounded wake may start the frozen initial cohort, never that tail.
    _maybe_offer_backfill(decision, initial, recheck)
    return report(_outcome('pending' if pending or overflow else 'drained',
                          'capped' if pending or overflow else None, generation=head,
                          pending=len(pending), queued=result.get('queued', 0)), dispatch=False)


def _maybe_offer_backfill(decision, initial, recheck):
    if initial is None:
        return
    from memvane.wiki.intake import wiki_backfill
    progress = wiki_backfill.summary(initial)
    if progress['pending'] and not progress['dispatched']:
        recheck()
        from memvane.runtime import api as runtime_work
        runtime_work.request('laya-sync', decision['projectRoot'])


def _enqueue_discovery(decision, cfg, to_enqueue, roots, snapshot, live, engines, recheck, ledger,
                       queue_settlement):
    from memvane.wiki.intake import wiki_compile_enqueue
    from memvane.wiki.intake.wiki_discovery import _changed_files
    for kind in live:
        engine = engines[kind]
        recheck()
        result = wiki_compile_enqueue.enqueue_changed_sources(
            decision['projectRoot'], cfg, _changed_files(to_enqueue, roots, snapshot),
            session_start=kind == 'session_start', **({'engine': engine} if engine else {}),
            **({'discovery_settle': queue_settlement} if ledger is not None else {}))
        if not isinstance(result, dict) or not isinstance(result.get('deferredFiles'), list):
            raise DiscoveryBlocked('enqueue_result_invalid')
        if result.get('reason') == 'compile_disabled':
            continue
        if result.get('reason') not in ('queued', 'capped', 'no_sources'):
            raise DiscoveryBlocked('enqueue_' + str(result.get('reason')))
        return result
    return None


def deferred_keys(result):
    return {'%s/%s' % tuple(item) for item in result['deferredFiles']}
