"""Verify rows written by compile and read before an extraction.

A first card is published as ``generated`` at once, after its ``review`` row
is queued, so a crash never leaves a visible card without a review. A
replacement is only a ``replace`` row whose ``pending_blob`` holds the new
image; the visible card stays until the verifier publishes the reviewed one.
"""
from __future__ import annotations

from contextlib import nullcontext
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

from memvane.kernel.paths import now_iso as _now_iso
from memvane.settings import types as settings_types
from memvane.wiki.card import api as yaml_scalars, types as wiki_markers


def job_revisions(job):
    raw = job.get('sourceRevisions')
    if not isinstance(raw, list) or not raw:
        return []
    revisions = [yaml_scalars.normalize_source_revision(item) for item in raw]
    return revisions if all(revisions) else []


def candidate_matches_job(text, job):
    """The managed candidate names exactly the source snapshots in this job."""
    front = wiki_markers.FRONTMATTER_RE.match(text)
    marker = wiki_markers.AUTO_START_RE.search(text)
    revisions = job_revisions(job)
    meta, valid = yaml_scalars.parse_frontmatter(text)
    return bool(valid and meta.get('status') == 'generated'
                and revisions and front and marker and marker.group(1) == job.get('sourceHash')
                and yaml_scalars.auto_writable_text(text)[0]
                and yaml_scalars.frontmatter_source_revisions(front.group(1)) == revisions)


def _open(root):
    from memvane.wiki.pipeline import api as pipeline
    return pipeline.open_pipeline(root)


def enqueue_review(root: Path, job: dict, image: bytes | None = None, *,
                   generation: dict | None = None) -> bool:
    """Queue one verify row; ``generation`` is recorded in the same transaction."""
    try:
        with _open(root) as store:
            store.append_jobs('verify', [job], pending_blobs=[image], generation=generation)
        return True
    except (OSError, ValueError, sqlite3.Error):
        return False


def _first_card_generation(manifest: dict, job: dict, image: bytes, *, review: bool) -> dict:
    """Attach exact revision/review-state proof to the first-card publish generation row."""
    from memvane.wiki.verify.verdict_proof import revisions_digest
    card_sha = hashlib.sha256(image).hexdigest()
    rev_digest = revisions_digest(job.get('sourceRevisions'))
    if review:
        review_state = 'queued'
    elif manifest.get('status') == 'generated' or (
            manifest.get('status') is None and _machine_generated(image.decode('utf-8', 'ignore')) is not None):
        review_state = 'unreviewed_disabled'
    else:
        review_state = None
    out = {**manifest, 'cardSha256': card_sha}
    engine = job.get('engine')
    if review_state == 'unreviewed_disabled' and isinstance(engine, str) and engine and not manifest.get('engine'):
        out['engine'] = engine
    if rev_digest is not None:
        out['sourceRevisionsDigest'] = rev_digest
    if review_state is not None:
        out['reviewState'] = review_state
    return out


def publish_first_card(root: Path, wiki_root: Path, job: dict, image: bytes, *, review: bool,
                       manifest: dict) -> bool:
    """Queue the review row, then expose the generated card with one no-replace rename.

    The caller holds the card and mutation locks. A row left without its card is
    closed as ``card_missing`` by the verifier; the compile job is retried. The
    ``manifest`` history row (enriched with exact ``cardSha256``, ``sourceRevisionsDigest``
    and ``reviewState``) lands in ``card_generations`` atomically with the publish.
    """
    from memvane.wiki.card.api import unresolved_pending_refreshes_strict
    from memvane.wiki.pipeline import api as pipeline
    target = root / job['targetPath']
    if unresolved_pending_refreshes_strict(root) is None:
        return False
    if review and not enqueue_review(root, job):
        return False
    generation = _first_card_generation(manifest, job, image, review=review) if isinstance(manifest, dict) else manifest
    try:
        wiki = Path(wiki_root).resolve()
        outcome = pipeline.publish_card(root, wiki, target.resolve().relative_to(wiki), image,
                                        expected_target_sha=None, lock_context=nullcontext,
                                        generation=generation)
    except (OSError, ValueError, sqlite3.Error):
        return False
    return outcome.state == 'published'


def pending_source_review(root, config, revision, *, reuse=True):
    """Return (reusable replace target, a live claim citing this source).

    A queued or claimed ``replace`` row for this exact revision whose base is
    still the live card means the extraction already happened and only its
    review is outstanding. A live claim citing the source keeps the compile job.
    """
    from memvane.wiki.pipeline import api as pipeline
    wiki = root / config.get('wikiPath', settings_types.WIKI_REL)
    claimed_source = False
    if wiki.resolve() != wiki or not wiki.is_relative_to(root):
        return None, claimed_source
    keys = ('path', 'collection', 'sha256', 'size')
    try:
        with pipeline.open_pipeline(root) as store:
            rows = store.open_verify_jobs()
            for row in rows:
                job = row['payload']
                cites = any(item['path'] == revision['path'] and item['collection'] == revision['collection']
                            for item in job_revisions(job))
                if cites and row['claimLive']:
                    claimed_source = True
            if not reuse:
                return None, claimed_source
            for row in reversed(rows):
                job = row['payload']
                if job.get('kind') != 'replace':
                    continue
                revisions = job_revisions(job)
                if not any(all(item[k] == revision[k] for k in keys) for item in revisions):
                    continue
                if len(revisions) > 1:
                    freshness = yaml_scalars.check_card(job, root, yaml_scalars.allow_roots_of(config))
                    if freshness.get('state') != wiki_markers.FRESH:
                        continue
                rel = job.get('targetPath')
                if not isinstance(rel, str) or Path(rel).is_absolute():
                    continue
                live = root / rel
                if (live.resolve() != live or not live.is_relative_to(wiki)
                        or any(part.startswith('.') for part in live.relative_to(wiki).parts)):
                    continue
                blob = store.job_blob('verify', row['jobId'])
                try:
                    if (blob is None or not candidate_matches_job(blob.decode('utf-8'), job)
                            or hashlib.sha256(live.read_bytes()).hexdigest() != job.get('expectedTargetHash')):
                        continue
                except (OSError, UnicodeError):
                    continue
                return rel, claimed_source
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        pass  # Unproved reuse costs a new extraction; it never suppresses work.
    return None, claimed_source


# -- review rows for generated cards that have none -------------------------------------------
# A card the 1.x cutover left without its review (``verify-queue.jsonl`` was not imported) has no
# other path back into review while its source is unchanged. Two entries queue the ``kind: review``
# row compile would have written, with ``expectedTargetHash`` = the live bytes, so released 1.1.4+
# verifiers process it unchanged: ``v1_reviews`` at this release's cutover (which also sets the
# reload marker), and ``reload_unreviewed`` once in a project a released 1.1.4~1.1.6 cutover
# already migrated (``pipeline_meta`` ``review_reload_v1_at``).
REVIEW_RELOAD_TRIGGER = 'review_reload'


def _wiki_dir(root: Path, config: dict) -> Path:
    return (root / config.get('wikiPath', settings_types.WIKI_REL)).resolve()


def _read_regular_file(path: Path, *, raise_transient: bool = False) -> tuple[bytes, str] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP or not raise_transient:
            return None
        raise
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = stream.read()
    try:
        return data, data.decode('utf-8')
    except UnicodeDecodeError:
        return None


def _card_at(root: Path, wiki: Path, rel, *, raise_transient: bool = False) -> tuple[bytes, str] | None:
    """The bytes and text of a visible card at project-relative ``rel``, or None."""
    if not isinstance(rel, str) or not rel or '\\' in rel or rel.startswith('/'):
        return None
    rel_path = Path(rel)
    if rel_path.as_posix() != rel or '..' in rel_path.parts:
        return None
    live = Path(root).resolve() / rel_path
    try:
        if live.is_symlink() or live.resolve() != live:
            return None
        inside = live.relative_to(wiki)
        if any(part.startswith('.') for part in inside.parts):
            return None
    except ValueError:
        return None
    except OSError as exc:
        if not raise_transient or exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return None
        raise
    return _read_regular_file(live, raise_transient=raise_transient)


def _machine_generated(text: str) -> tuple[list, str] | None:
    """(sourceRevisions, managed sourceHash) of a machine-owned ``generated`` card."""
    meta, valid = yaml_scalars.parse_frontmatter(text)
    front = wiki_markers.FRONTMATTER_RE.match(text)
    marker = wiki_markers.AUTO_START_RE.search(text)
    if not (valid and front and marker and meta.get('status') == 'generated'
            and meta.get('createdBy') in wiki_markers.CREATED_BY_NAMES):
        return None
    revisions = yaml_scalars.frontmatter_source_revisions(front.group(1))
    return (revisions, marker.group(1)) if revisions else None


def _fresh(root: Path, config: dict, revisions: list) -> bool:
    state = yaml_scalars.check_card(
        {'sourceRevisions': revisions}, Path(root).resolve(), yaml_scalars.allow_roots_of(config))
    return state.get('state') == wiki_markers.FRESH


_PERMANENT_SOURCE_UNKNOWN_REASONS = frozenset({
    'invalid_card', 'missing_source_revisions', 'invalid_source_revision',
    'outside_root', 'too_long',
})


def _v1_source_hold(root: Path, config: dict, revisions: list) -> tuple[bool, str | None]:
    """Separate image proof from source freshness during 1.x migration.

    ``FRESH`` is ready to verify/publish; ``STALE`` (proven missing/changed) drops the
    obsolete row; transient ``UNKNOWN`` (e.g. ``source_snapshot_failed``) preserves the
    queued row and pending replacement image under ``source_unknown`` so verification
    resumes automatically when the source becomes readable again.
    """
    state = yaml_scalars.check_card(
        {'sourceRevisions': revisions}, Path(root).resolve(), yaml_scalars.allow_roots_of(config))
    if state.get('state') == wiki_markers.FRESH:
        return True, None
    if (state.get('state') == wiki_markers.UNKNOWN
            and state.get('reason') not in _PERMANENT_SOURCE_UNKNOWN_REASONS):
        return True, 'source_unknown'
    return False, None


def _verify_cli() -> str:
    from memvane.wiki.engines import api as engines
    return engines.extractor_settings()['phaseClis']['verify']


def _resolvable(config: dict):
    """Check verifier availability for a row with a recorded host or configured verify CLI."""
    from memvane.wiki.verify.wiki_verify_worker import plan_verify_attempts, verify_cfg_of
    compile_cfg = config.get('compile') if isinstance(config.get('compile'), dict) else {}
    vcfg = verify_cfg_of(compile_cfg)
    cli = _verify_cli()
    if cli != 'host':
        configured_ok = bool(plan_verify_attempts(compile_cfg, vcfg, '', cli=cli)[0])
        return lambda _engine: configured_ok
    return lambda engine: (isinstance(engine, str) and engine and engine != settings_types.UNKNOWN_ENGINE
                           and bool(plan_verify_attempts(compile_cfg, vcfg, engine, cli=cli)[0]))


def _skip_paths_of(config: dict, selected_route=None) -> list[str]:
    from memvane.settings import api as settings
    try:
        found = settings.generation_skip_paths(config, selected_route)
    except Exception:  # noqa: BLE001 - unreadable skipPaths add no exclusion
        return []
    return [item for item in found or () if isinstance(item, str) and item]


def _unavailable_reason_fn(config: dict):
    """Return ``None`` when the verifier CLI is currently callable, else a durable hold reason."""
    from memvane.wiki.verify.wiki_verify_worker import plan_verify_attempts, verify_cfg_of
    compile_cfg = config.get('compile') if isinstance(config.get('compile'), dict) else {}
    vcfg = verify_cfg_of(compile_cfg)
    if not vcfg.get('enabled', True):
        return lambda _engine: 'verify_disabled'
    cli = _verify_cli()

    def check(engine) -> str | None:
        producing = engine if isinstance(engine, str) else ''
        if cli == 'host' and (not producing or producing == settings_types.UNKNOWN_ENGINE):
            return 'producing_engine_unavailable'
        attempts, _, empty_reason = plan_verify_attempts(compile_cfg, vcfg, producing, cli=cli)
        return None if attempts else (empty_reason or 'producing_engine_unavailable')

    return check


def _pending_card_at(root: Path, wiki: Path, target_rel: str, pending_rel) -> tuple[bytes, str] | None:
    """Safely read a 1.x hidden ``.<card>.pending-<hash>`` replacement image beside ``target_rel``."""
    if not isinstance(pending_rel, str) or not pending_rel or '\\' in pending_rel or pending_rel.startswith('/'):
        return None
    rel_path = Path(pending_rel)
    if rel_path.as_posix() != pending_rel or '..' in rel_path.parts:
        return None
    root_resolved = Path(root).resolve()
    live = root_resolved / target_rel
    pending = root_resolved / rel_path
    if pending.parent != live.parent or not pending.name.startswith('.' + live.name + '.pending-'):
        return None
    try:
        if pending.is_symlink() or pending.parent.resolve() != pending.parent or not pending.parent.is_relative_to(wiki):
            return None
    except ValueError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return None
        raise
    return _read_regular_file(pending, raise_transient=True)


def _convert_v1_replace(root: Path, wiki: Path, config: dict, row: dict, reason_for) -> dict | None:
    target = row.get('targetPath')
    expected = row.get('expectedTargetHash')
    if not isinstance(target, str) or not isinstance(expected, str) or len(expected) != 64:
        return None
    live_card = _card_at(root, wiki, target, raise_transient=True)
    if live_card is None or hashlib.sha256(live_card[0]).hexdigest() != expected:
        return None
    pending = _pending_card_at(root, wiki, target, row.get('pendingPath'))
    if pending is None:
        return None
    pending_data, pending_text = pending
    if not candidate_matches_job(pending_text, row):
        return None
    keep, source_hold = _v1_source_hold(root, config, job_revisions(row))
    if not keep:
        return None
    payload = {k: v for k, v in row.items() if k != 'pendingPath'}
    payload['kind'] = 'replace'
    payload['expectedTargetHash'] = expected
    return {'_v1Import': True, 'payload': payload, 'pendingBlob': pending_data,
            'reason': source_hold or reason_for(row.get('engine'))}


def _convert_v1_review(root: Path, wiki: Path, config: dict, row: dict, reason_for) -> dict | None:
    target = row.get('targetPath')
    card = _card_at(root, wiki, target, raise_transient=True)
    if card is None:
        return None
    data, text = card
    sha = hashlib.sha256(data).hexdigest()
    if (row.get('expectedTargetHash') not in (None, sha) or _machine_generated(text) is None
            or not candidate_matches_job(text, row)):
        return None
    keep, source_hold = _v1_source_hold(root, config, job_revisions(row))
    if not keep:
        return None
    payload = {**row, 'kind': 'review', 'expectedTargetHash': sha}
    return {'_v1Import': True, 'payload': payload, 'pendingBlob': None,
            'reason': source_hold or reason_for(row.get('engine'))}


def v1_reviews(root: Path, config: dict):
    """The cutover filter (``pipeline.migrate_from_v1(reviews=...)``) for unfinished 1.x rows.

    Preserves both first-card ``review`` rows and valid ``pendingPath`` replacement rows
    (carrying the pending replacement image into ``verify_jobs.pending_blob``). Transient
    engine or settings unavailability NEVER discards a valid unfinished row: it is imported
    durably into ``verify_jobs`` with its hold ``reason`` so verification resumes once the
    engine/settings recover. Rows come oldest first (``pipeline.migrate.v1_review_rows``);
    the newest row of a target that matches its card/pending image wins, and a row that does
    not match never hides an older one that does.
    """
    root = Path(root)
    wiki = _wiki_dir(root, config)
    reason_for = _unavailable_reason_fn(config)

    def convert(rows: list[dict]) -> list[dict]:
        payloads, seen = [], set()
        for row in reversed(rows):
            target = row.get('targetPath')
            if not isinstance(target, str) or target in seen:
                continue
            item = (_convert_v1_replace(root, wiki, config, row, reason_for)
                    if 'pendingPath' in row
                    else _convert_v1_review(root, wiki, config, row, reason_for))
            if item is None:
                continue
            seen.add(target)
            payloads.append(item)
        return payloads[::-1]
    return convert


def _engines(root: Path) -> tuple[dict, set]:
    """(latest engine per target, every engine) named by verify rows and card generations."""
    from memvane.wiki.pipeline import api as pipeline
    by_target, every = {}, set()
    with pipeline.open_pipeline(root, readonly=True) as store:
        for gen in store.all_generations():
            engine, target = gen.get('engine'), gen.get('targetPath')
            if isinstance(engine, str) and engine and engine != settings_types.UNKNOWN_ENGINE:
                every.add(engine)
                if isinstance(target, str) and target:
                    by_target[target] = engine
        for row in store.queued_jobs('verify', states=('queued', 'claimed', 'done', 'dropped')):
            engine, target = row['payload'].get('engine'), row['payload'].get('targetPath')
            if isinstance(engine, str) and engine and engine != settings_types.UNKNOWN_ENGINE:
                every.add(engine)
                by_target[target] = engine
    return by_target, every


def _resolve_card_engine(rel: str, by_target: dict, project_engine: str | None, resolvable, cli: str) -> str | None:
    candidate = by_target.get(rel)
    engine = candidate if resolvable(candidate) else project_engine
    if resolvable(engine):
        return engine or settings_types.UNKNOWN_ENGINE
    if cli != 'host' and resolvable(settings_types.UNKNOWN_ENGINE):
        return settings_types.UNKNOWN_ENGINE
    return None


def reload_payloads(root: Path, config: dict, *, selected_route=None) -> tuple[list[dict], dict]:
    """One ``kind: review`` payload per machine-owned, fresh, non-excluded ``generated`` card.

    The producing engine is the latest one a verify row or generation row of that target
    names, else the project's only engine; when a verify CLI is explicitly configured
    (not ``host``), ``unknown`` is also accepted because verification does not depend on
    the producing host. The ledger transaction drops payloads already open or settled for
    the same ``(cardSha256, sourceRevisions)`` proof digest.
    """
    from memvane.wiki.verify.verdict_proof import revision_proof_digest, revisions_digest
    root = Path(root)
    root_resolved = root.resolve()
    wiki = _wiki_dir(root, config)
    if not wiki.is_dir():
        return [], {'cards': 0, 'stale': 0}
    resolvable = _resolvable(config)
    cli = _verify_cli()
    skips = _skip_paths_of(config, selected_route)
    by_target, every = _latest_engines(root)
    project_engine = next(iter(every)) if len(every) == 1 else None
    payloads, counts = [], {'cards': 0, 'stale': 0}
    for path in sorted(wiki.rglob('*.md')):
        rel = path.relative_to(root_resolved).as_posix()
        card = _card_at(root, wiki, rel)
        owned = _machine_generated(card[1]) if card is not None else None
        if owned is None:
            continue
        counts['cards'] += 1
        revisions, source_hash = owned
        if skips and (not yaml_scalars.card_sources_allowed(card[1], skips)
                      or yaml_scalars.card_has_excluded_source(card[1], skips)):
            continue
        if not _fresh(root, config, revisions):
            counts['stale'] += 1
            continue
        sha = hashlib.sha256(card[0]).hexdigest()
        engine = _resolve_card_engine(rel, by_target, project_engine, resolvable, cli)
        sources = [{'kind': 'file', 'collection': r['collection'], 'path': r['path']} for r in revisions]
        payloads.append({'ts': _now_iso(), 'kind': 'review', 'targetPath': rel,
                         'expectedTargetHash': sha, 'proofDigest': revision_proof_digest(sha, revisions),
                         'sourceRevisionsDigest': revisions_digest(revisions),
                         'sources': sources, 'sourceRevisions': revisions, 'authoritativeSources': sources,
                         'sourceHash': source_hash, 'engine': engine, 'trigger': REVIEW_RELOAD_TRIGGER})
    return payloads, counts


def reload_unreviewed(root: Path, config: dict) -> dict | None:
    """Queue the one-time review reload; None when it already ran or review is off.

    Rows and the marker commit in one transaction (``pipeline.reload_reviews``), so a crash
    before the commit reloads again on the next pass and a pass after it reloads nothing.
    """
    from memvane.wiki.pipeline import api as pipeline
    if not _verify_enabled(config) or pipeline.review_reload_marked(root):
        return None
    payloads, counts = reload_payloads(root, config)
    return {**counts, **pipeline.reload_reviews(root, payloads)}


def reconcile_unreviewed(root: Path, config: dict, *, selected_route=None) -> dict | None:
    """Continuously queue machine-owned, fresh ``generated`` cards lacking a matching verdict.

    Idempotent: open rows and proof-bound terminal verdicts (``verify_verdict`` or terminal
    ``kind: review`` jobs matching both ``cardSha256`` and ``sourceRevisions``) are skipped
    with zero paid calls. Returns None when verification is disabled.
    """
    from memvane.wiki.pipeline import api as pipeline
    if not _verify_enabled(config):
        return None
    payloads, counts = reload_payloads(root, config, selected_route=selected_route)
    if not payloads:
        return {**counts, 'queued': 0, 'open': 0, 'reviewed': 0, 'engineUnknown': 0}
    return {**counts, **pipeline.reconcile_reviews(root, payloads)}


# -- explicit manual requeue (dashboard / CLI) -----------------------------------------------
# Never called from an automatic loop: a person asks for one card at a time. State table
# (every rejected cell writes nothing and costs zero paid calls; a queued cell costs the one
# review / extraction the request names):
#
# | live card / ledger                                              | enqueue_manual_review      | enqueue_manual_recompile |
# |-----------------------------------------------------------------|----------------------------|--------------------------|
# | no file, symlink, dot folder, outside the wiki, not utf-8       | rejected card_not_found    | rejected card_not_found  |
# | human-written, no managed block, no sourceRevisions             | rejected not_machine_gen.  | rejected not_machine_gen.|
# | machine card, status verified / other                           | rejected not_generated     | rejected not_generated   |
# | generated, a source changed or is gone                          | rejected source_stale      | see sources below        |
# | generated, fresh, engine unresolvable                           | rejected engine_unknown    | queued (engine unknown)  |
# | generated, fresh, open queued/claimed verify row of the target  | rejected already_queued    | (not consulted)          |
# | generated, fresh, last row done/kept (inconclusive / fail)      | queued manual_reverify     | queued manual_recompile  |
# | generated, fresh, ledger says done/verified (git checkout)      | queued manual_reverify     | queued manual_recompile  |
# | generated, fresh, last row dropped (requeue_exhausted)          | queued manual_reverify     | queued manual_recompile  |
# | generated, fresh, no verify row at all                          | queued manual_reverify     | queued manual_recompile  |
# | recompile: every cited source missing                           | -                          | rejected source_deleted  |
# | recompile: a cited source unreadable / outside the allow roots  | -                          | rejected source_unavailable |
# | recompile: cited path is not an allowed card source             | -                          | rejected source_not_eligible |
# | recompile: open queued/claimed compile row of that source       | -                          | rejected already_queued  |
# | recompile: first existing source, no open compile row           | -                          | queued manual_recompile  |
# | crash between the checks and the insert                         | nothing queued             | nothing queued           |
# | two requests race                                               | the second is already_queued (check and insert share one transaction) |
#
# ``expectedTargetHash`` is the live bytes, so a person who edits the card before the verifier
# claims the row turns it into ``changed_before_verify`` instead of a verdict on stale bytes.
MANUAL_REVIEW_TRIGGER = 'manual_reverify'
MANUAL_RECOMPILE_TRIGGER = 'manual_recompile'


def _manual_result(status: str, target: str, engine=None, reason=None) -> dict:
    return {'status': status, 'reason': reason, 'targetPath': target, 'engine': engine}


def _owned_generated(root: Path, config: dict, target_rel) -> tuple[tuple | None, str | None]:
    """((bytes, revisions, sourceHash), None) of a machine-owned ``generated`` card, else (None, reason)."""
    card = _card_at(root, _wiki_dir(root, config), target_rel)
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
    if meta.get('status') != 'generated':
        return None, 'not_generated'
    return (data, revisions, marker.group(1)), None


def _latest_engines(root: Path) -> tuple[dict, set]:
    try:
        return _engines(root)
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


def _approved_writer(root, config, target_rel, approval, before_insert, record=None):
    if approval is None:
        return None

    def check():
        owned, _ = _owned_generated(root, config, target_rel)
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
    if not _verify_enabled(config):
        return _manual_result('rejected', target_rel, engine, 'verify_disabled')
    root = Path(root)
    owned, reason = _owned_generated(root, config, target_rel)
    if owned is None:
        return _manual_result('rejected', target_rel, engine, reason)
    data, revisions, source_hash = owned
    if not _fresh(root, config, revisions):
        return _manual_result('rejected', target_rel, engine, 'source_stale')
    resolvable = _resolvable(config)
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
        with _open(root) as store:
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
    root = Path(root)
    owned, reason = _owned_generated(root, config, target_rel)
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
    gate = _approved_writer(root, config, target_rel, approval, before_insert, record=record)
    try:
        with _open(root) as store:
            queued = (store.append_compile_unless_open(record) if gate is None else
                      store.append_compile_unless_open(record, before_insert=gate, progress=progress))
    except _ApprovalChanged:
        return _manual_result('rejected', target_rel, engine, 'wiki_action_preview_changed')
    except (OSError, ValueError, sqlite3.Error):
        return _manual_result('rejected', target_rel, engine, 'ledger_unavailable')
    return _manual_result('queued' if queued else 'rejected', target_rel, engine,
                          None if queued else 'already_queued')


# -- read-only views for the dashboard / CLI ---------------------------------------------------
# Shown, never judged: no generation, deletion or resume decision reads these. State table
# (zero paid calls, zero files created, ledger bytes unchanged):
# | ledger / project                                     | latest_verify_outcomes                  | v1_pending_verify_count |
# |------------------------------------------------------|-----------------------------------------|-------------------------|
# | no ``.memvane`` directory, no database               | {}, no file created                     | 0                       |
# | foreign file where the database belongs              | {}                                      | 0                       |
# | database, no rows                                    | {}                                      | 0                       |
# | verify row queued / log row / two rows of a target   | newest of each (absent fields -> None)  | -                       |
# | 1.x ``verify-queue.jsonl`` while cutover waits/after | (not consulted)                         | non-empty lines / 0     |
# | queue file a symlink, not a regular file, or absent  | (not consulted)                         | 0                       |
def latest_verify_outcomes(project_root) -> dict:
    """Read-only ``{target_path: outcome}`` of each card's newest ``verify_log`` row and verify job.

    ``outcome`` is ``{'verdict', 'result', 'reasons', 'engine', 'ts', 'jobState', 'jobReason'}``;
    a field the log or job lacks is ``None`` (``reasons``: ``[]``). An absent, foreign or unreadable
    ledger is ``{}`` and nothing is created.
    """
    from memvane.wiki.pipeline import api as pipeline
    try:
        if not pipeline.pipeline_db_path(project_root).exists():
            return {}
        logs = {}
        with pipeline.open_pipeline(project_root, readonly=True) as store:
            for row in store.query_audit('verify_log'):  # write order: the newest wins
                payload = row.get('payload')
                if isinstance(payload, dict) and isinstance(payload.get('targetPath'), str):
                    logs[payload['targetPath']] = payload
            jobs = store.latest_verify_job_states()
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return {}  # PipelineError is a ValueError: a foreign or symlinked ledger reads as empty.
    outcomes = {}
    for target in {*logs, *jobs}:
        log, job = logs.get(target, {}), jobs.get(target, {})
        reasons = log.get('reasons')
        outcomes[target] = {
            'verdict': log.get('verdict'), 'result': log.get('result'),
            'reasons': reasons if isinstance(reasons, list) else [],
            'engine': log.get('engine'), 'ts': log.get('ts'),
            'jobState': job.get('state'), 'jobReason': job.get('reason')}
    return outcomes


def v1_pending_verify_count(project_root) -> int:
    """Non-empty lines of the 1.x ``verify-queue.jsonl`` while a 1.x cutover is pending, else 0."""
    from memvane.wiki.pipeline import api as pipeline
    try:
        if not pipeline.needs_v1_migration(project_root):
            return 0
        queue_path = pipeline.pipeline_db_path(project_root).parent / 'verify-queue.jsonl'
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
        with os.fdopen(os.open(queue_path, flags), 'rb') as reader:
            if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
                return 0
            return sum(1 for line in reader if line.strip())
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return 0
