#!/usr/bin/env python3
"""Post-release smoke of an installed MemVane on a separate machine's test account.

A maintenance tool (docs/release.md, Q1 and Q2); no product code imports it.
It runs on the operator's machine, reaches the smoke account over SSH, and
judges only what it reads back: event rows (counts, reasons, times, card and
prompt hashes), file hashes and process lists. It never runs a product entry
point and never answers a host's permission or trust prompt.

  release_smoke.py account-prep --remote USER@HOST --out DIR
  release_smoke.py prepare  --remote USER@HOST --commit SHA --out DIR [--learning]
  release_smoke.py identity --remote USER@HOST --out DIR --commit SHA --installed PATH
  release_smoke.py delta    --remote USER@HOST --out DIR
  release_smoke.py send     --remote USER@HOST --out DIR --host claude|codex --prompt P1
  release_smoke.py model-url --remote USER@HOST --out DIR
  release_smoke.py verdict  --remote USER@HOST --out DIR --session claude=ID --session codex=ID
  release_smoke.py aged-prompts --out DIR --label LABEL [--edits 3]
  release_smoke.py aged-send --remote USER@HOST --out DIR --prompt NAME [--screen aged-claude]
  release_smoke.py aged-run --remote USER@HOST --out DIR --label LABEL [--screen aged-claude] [--sync-timeout 300]
  release_smoke.py aged-collect --remote USER@HOST --out DIR --label LABEL
  release_smoke.py aged-judge --out DIR --before LABEL --after LABEL [--aged-out DIR]

``--remote`` has no default. Statuses are PASS, FAIL, BLOCKED and NOT RUN; a
missing or partial result is never PASS. Times come from the rows' ``ts``.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PASS, FAIL, BLOCKED, NOT_RUN = 'PASS', 'FAIL', 'BLOCKED', 'NOT RUN'
HOSTS = ('claude', 'codex')
# A shell that carries any of these runs hooks as a sandbox or a test: the run is void.
FORBIDDEN_ENV = ('QMD_SANDBOX', 'QMD_SETUP_GUARD_FIXTURE', 'QMD_FORCE_DEAD_PIDS',
                 'CLAUDE_HEADLESS', 'CLAUDE_SANDBOX', 'CODEX_SANDBOX')
# The only fields copied from the smoke account's event log.
EVENT_FIELDS = ('event', 'ts', 'ms', 'host', 'session', 'install', 'pluginVersion', 'outcome',
                'reason', 'notes', 'semantic', 'candidates', 'cards', 'prompt', 'queryChunks',
                'sessionExcluded', 'selection', 'stage', 'pinMs', 'lexicalMs', 'stillCurrentMs',
                'generation', 'files')
AGED_STAGES = ('pinMs', 'lexicalMs', 'stillCurrentMs')
AGED_STAGE_LIMIT_MS = 50
AGED_SYNC_MIN_SAMPLES = 3
AGED_SYNC_ABS_TOLERANCE_MS = 100
AGED_SYNC_REL_TOLERANCE = 0.10
# What each Q1 edit binding outcome (``bind_edit_samples``) means for the verdict.
# ``sample``: a sync sample. ``fault``: the edit was not indexed; FAIL after the
# update. ``blocked``: the evidence could not be read. ``excluded``: the product
# rows cannot tie a pass to this edit; it only lowers the sample count.
AGED_BIND_STATUSES = {
    'bound': 'sample',
    'failed': 'fault',            # a failed pass began between this edit's hook and the next one's
    'unindexed': 'fault',         # applied, hooked, and no generation holds its revision or a later one
    'store_unreadable': 'blocked',
    'not_sent': 'excluded',       # no prompt row
    'unrecorded': 'excluded',     # the run did not record the attempt's bytes (``aged-send`` alone)
    'no_edit': 'excluded',        # the attempt left the bytes or lacks the mark
    'no_hook': 'excluded',        # no ``index`` hook row of the session after the prompt
    'merged': 'excluded',         # its revision was never published; a later edit's was
    'unlogged': 'excluded',       # the rows lack the pass that first selected the revision, or its publish
    'ambiguous': 'excluded',      # one pass first selected two edits' revisions (an inconsistent record)
}
# Event fields of the rows that bind an aged edit to its sync pass and publish.
AGED_BIND_EVENTS = ('recall', 'index', 'wake.sync', 'index.publish')
AGED_BIND_FIELDS = ('event', 'ts', 'ms', 'session', 'outcome', 'reason', 'generation',
                    'previousGeneration', 'prompt')
SELECTED_ZERO = 'laya_selector_selected_zero'
LONG_PASTE_CHARS = 1000
SHORT_PASTE_STABLE_READS = 2
LONG_PASTE_STABLE_READS = 4
_DOC_FILES = frozenset(('README.md', 'CHANGELOG.md', 'AGENTS.md', 'CLAUDE.md'))


def _is_doc_only(path):
    return path.startswith('docs/') or path in _DOC_FILES


# -- judging: pure functions over copied rows -----------------------------------

def item(ident, status, note='', **values):
    return {'id': ident, 'status': status, 'note': note, **values}


def seconds_between(first, second):
    """Seconds from row ``first`` to row ``second`` by their ``ts``; None when unreadable."""
    try:
        begin, end = (_instant(row['ts']) for row in (first, second))
    except (KeyError, TypeError, ValueError):
        return None
    return round((end - begin).total_seconds(), 3)


_TS = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$')


def _instant(value):
    """An event ``ts`` as an aware datetime (any fraction length; no zone means UTC)."""
    found = _TS.match(str(value))
    if not found:
        raise ValueError('ts')
    base, fraction, zone = found.groups()
    zone = '+00:00' if zone in (None, 'Z') else zone if ':' in zone else zone[:3] + ':' + zone[3:]
    return datetime.datetime.fromisoformat('%s.%s%s' % (base, ((fraction or '') + '000000')[:6], zone))


def _rows(events, name, session=None):
    return [row for row in events if row.get('event') == name
            and (session is None or row.get('session') == session)]


def _prompt_rows(events, session, prompt):
    return [row for row in _rows(events, 'recall', session)
            if isinstance(row.get('prompt'), dict) and row['prompt'].get('sha256') == prompt['sha256']]


def _has_card(row, card):
    return any(isinstance(entry, dict) and entry.get('path') == card['path']
               and entry.get('sha') == card['sha256'] for entry in row.get('cards') or [])


def _has_path(row, card):
    return any(isinstance(entry, dict) and entry.get('path') == card['path']
               for entry in row.get('cards') or [])


def _card(plan, role):
    slug = plan['roles'][role]
    return next(card for card in plan['cards'] if card['slug'] == slug)


def _selected_zero(row):
    return row.get('outcome') == 'empty' and (row.get('reason') == SELECTED_ZERO
                                              or SELECTED_ZERO in (row.get('notes') or []))


def _recall_fault(row, card, *, chunks=None):
    """Why a prompt's recall row does not pass; None when it does."""
    semantic = row.get('semantic')
    if semantic not in ('complete', 'partial'):
        return 'semantic %s' % row.get('semantic')
    if not isinstance(row.get('candidates'), int) or row['candidates'] < 1:
        return 'no candidates'
    if row.get('outcome') == 'served':
        if not _has_card(row, card):
            return 'served without the target card hash'
    elif semantic == 'partial' or not _selected_zero(row):
        return 'outcome %s/%s' % (row.get('outcome'), row.get('reason'))
    if chunks is not None and not (isinstance(row.get('queryChunks'), int)
                                   and row['queryChunks'] >= chunks):
        return 'queryChunks %s' % row.get('queryChunks')
    return None


def host_reached(events, session):
    """A SessionStart of this session reached the fixture install (an ``update-queued`` row)."""
    return bool(session) and bool(_rows(events, 'update-queued', session))


def judge_recall(plan, events, host, session):
    ident = 'RS-RECALL-' + host
    faults, values = [], {}
    for name, role, chunks in (('P1', 'short', None), ('P2', 'long', 2)):
        rows = _prompt_rows(events, session, plan['prompts'][name])
        if not rows:
            faults.append('%s: no recall row' % name)
            continue
        fault = _recall_fault(rows[0], _card(plan, role), chunks=chunks)
        if fault:
            faults.append('%s: %s' % (name, fault))
        values[name + 'Ms'] = rows[0].get('ms')
    return item(ident, FAIL if faults else PASS, '; '.join(faults), **values)


def judge_dedup(plan, events, session):
    rows = _prompt_rows(events, session, plan['prompts']['P1'])
    if len(rows) < 2:
        return item('RS-DEDUP', FAIL, 'P1 was not recalled twice in the session')
    first, second = rows[0], rows[1]
    excluded = second.get('sessionExcluded')
    repeated = [entry for entry in first.get('cards') or []
                if isinstance(entry, dict) and entry in (second.get('cards') or [])]
    if repeated:
        return item('RS-DEDUP', FAIL, 'the second recall repeats a card of the first')
    if not isinstance(excluded, int) or excluded < 1:
        return item('RS-DEDUP', FAIL, 'sessionExcluded %s' % excluded)
    return item('RS-DEDUP', PASS, sessionExcluded=excluded)


def judge_edit(plan, events, host, session):
    ident = 'RS-EDIT-' + host
    if not _rows(events, 'posttool', session):
        note = ('no posttool row (the edit hook did not reach the install; codex may have edited via shell)'
                if host == 'codex' else
                'no posttool row (the edit hook did not reach the install)')
        return item(ident, FAIL, note)
    edits = _rows(events, 'recall.edit', session)
    if not edits:
        return item(ident, FAIL, 'no recall.edit row')
    last = edits[-1]
    if last.get('outcome') not in ('served', 'empty') or (last.get('outcome') == 'empty'
                                                           and not last.get('reason')):
        return item(ident, FAIL, 'recall.edit %s/%s' % (last.get('outcome'), last.get('reason')))
    if not plan.get('learning'):
        return item(ident, PASS, 'learning.capture NOT RUN (learning off)')
    captures = _rows(events, 'learning.capture', session)
    if not captures or not (captures[-1].get('outcome') == 'stored' or captures[-1].get('reason')):
        return item(ident, FAIL, 'no learning.capture row with a result')
    return item(ident, PASS, 'learning.capture ' + str(captures[-1].get('outcome')))


def _sync_pass_ok(before, events, plan):
    passes = [entry for entry in before if entry.get('event') == 'wake.sync'
              and _since_change(entry, events, plan)]
    if (not passes or not any(entry.get('outcome') == 'indexed' for entry in passes)
            or passes[-1].get('outcome') not in ('indexed', 'unchanged')):
        return passes, False
    return passes, True


def judge_sync(plan, events, sessions):
    change = plan.get('delta')
    if not change:
        return item('RS-SYNC', NOT_RUN, 'the change was not applied')
    if not change.get('afterTs'):
        # Without it a sync pass of the onboarding would count as the pass after the change.
        return item('RS-SYNC', NOT_RUN, 'the time of the change was not recorded')
    prompts = plan['prompts']
    split_keys = ('P4-added', 'P4-changed', 'P4-deleted')
    if all(key in prompts for key in split_keys):
        rows = {}
        for key in split_keys:
            asked = [row for session in sessions.values() if session
                     for row in _prompt_rows(events, session, prompts[key])]
            if not asked:
                return item('RS-SYNC', FAIL, '%s: no recall row' % key)
            rows[key] = asked[0]
        anchor = min(rows.values(), key=lambda entry: entry.get('ts', ''))
        before = [entry for entry in events if seconds_between(entry, anchor) is not None
                  and seconds_between(entry, anchor) >= 0]
        passes, pass_ok = _sync_pass_ok(before, events, plan)
        if not pass_ok:
            return item('RS-SYNC', FAIL, 'wake.sync %s' % (passes[-1].get('outcome') if passes else 'absent'))
        if not [entry for entry in before if entry.get('event') == 'index.publish'
                and _since_change(entry, events, plan)]:
            return item('RS-SYNC', FAIL, 'no index.publish after the change')
        added, after, deleted = change['added'], change['changed']['after'], change['deleted']
        added_row, changed_row, deleted_row = rows['P4-added'], rows['P4-changed'], rows['P4-deleted']
        if deleted_row.get('outcome') == 'served' and _has_path(deleted_row, deleted):
            return item('RS-SYNC', FAIL, 'P4-deleted served the deleted card')
        if added_row.get('outcome') != 'served' and changed_row.get('outcome') != 'served':
            if change.get('afterTsBeforeCommit'):
                return item('RS-SYNC', NOT_RUN, 'the time of the change is from before its commit '
                            'and P4-added/P4-changed served no card (%s/%s, %s/%s)'
                            % (added_row.get('outcome'), added_row.get('reason'),
                               changed_row.get('outcome'), changed_row.get('reason')))
            return item('RS-SYNC', PASS, 'cards NOT RUN (P4-added %s/%s, P4-changed %s/%s)'
                        % (added_row.get('outcome'), added_row.get('reason'),
                           changed_row.get('outcome'), changed_row.get('reason')))
        if added_row.get('outcome') == 'served' and not _has_card(added_row, added):
            return item('RS-SYNC', FAIL, 'P4-added served without the added card hash')
        if added_row.get('outcome') != 'served' and not _selected_zero(added_row):
            return item('RS-SYNC', FAIL, 'P4-added %s/%s' % (added_row.get('outcome'), added_row.get('reason')))
        if changed_row.get('outcome') == 'served' and not _has_card(changed_row, after):
            return item('RS-SYNC', FAIL, 'P4-changed served without the changed card hash')
        if changed_row.get('outcome') != 'served' and not _selected_zero(changed_row):
            return item('RS-SYNC', FAIL, 'P4-changed %s/%s' % (changed_row.get('outcome'), changed_row.get('reason')))
        return item('RS-SYNC', PASS)
    asked = [row for session in sessions.values() if session
             for row in _prompt_rows(events, session, prompts['P4'])]
    if not asked:
        return item('RS-SYNC', FAIL, 'P4: no recall row')
    row = asked[0]
    before = [entry for entry in events if seconds_between(entry, row) is not None
              and seconds_between(entry, row) >= 0]
    passes, pass_ok = _sync_pass_ok(before, events, plan)
    if not pass_ok:
        return item('RS-SYNC', FAIL, 'wake.sync %s' % (passes[-1].get('outcome') if passes else 'absent'))
    if not [entry for entry in before if entry.get('event') == 'index.publish'
            and _since_change(entry, events, plan)]:
        return item('RS-SYNC', FAIL, 'no index.publish after the change')
    if row.get('outcome') != 'served':
        if change.get('afterTsBeforeCommit'):
            # The time is from before the commit: a pass that began before the change
            # counts as later, and no served card says which index P4 read.
            return item('RS-SYNC', NOT_RUN, 'the time of the change is from before its commit '
                        'and P4 served no card (%s/%s)' % (row.get('outcome'), row.get('reason')))
        return item('RS-SYNC', PASS, 'cards NOT RUN (P4 %s/%s)' % (row.get('outcome'), row.get('reason')))
    added, after, deleted = change['added'], change['changed']['after'], change['deleted']
    if not (_has_card(row, added) and _has_card(row, after)):
        return item('RS-SYNC', FAIL, 'P4 served without the added and changed card hashes')
    if _has_path(row, deleted):
        return item('RS-SYNC', FAIL, 'P4 served the deleted card')
    return item('RS-SYNC', PASS)


def _since_change(entry, events, plan):
    """``entry`` is later than the change (the newest row read right after it was committed)."""
    gap = seconds_between({'ts': plan['delta']['afterTs']}, entry)
    return gap is not None and gap > 0


def judge_model_url(record):
    if not record:
        return item('RS-MODELURL', NOT_RUN, 'not fetched')
    if record.get('state') == 'unreachable':
        return item('RS-MODELURL', BLOCKED, 'network unreachable')
    if record.get('state') == 'not_found':
        return item('RS-MODELURL', FAIL, 'the pinned revision answered 404')
    if record.get('sha256') != record.get('expected'):
        return item('RS-MODELURL', FAIL, 'sha256 differs from MODEL_SHA256')
    return item('RS-MODELURL', PASS, size=record.get('size'))


def judge_identity(record):
    if not record:
        return item('RS-ID', NOT_RUN, 'not compared')
    different = record.get('different') or []
    product = (record.get('productDifferent') if 'productDifferent' in record
               else [path for path in different if not _is_doc_only(path)])
    docs = (record.get('docDifferent') if 'docDifferent' in record
            else [path for path in different if _is_doc_only(path)])
    if product or len(record.get('versions') or []) != 1:
        return item('RS-ID', FAIL, '%d files differ, versions %s'
                    % (len(different), record.get('versions')))
    if docs:
        return item('RS-ID', PASS, '%d doc-only files differ' % len(docs),
                    files=record.get('files'))
    return item('RS-ID', PASS, files=record.get('files'))


def _p50(rows, field):
    values = [row[field] for row in rows if type(row.get(field)) in (int, float)]
    return round(statistics.median(values), 3) if values else None


def _is_ms(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _row_start(row):
    """When the work of ``row`` began: its ``ts`` less its ``ms``; None when unreadable."""
    if not _is_ms(row.get('ms')):
        return None
    try:
        return _instant(row['ts']) - datetime.timedelta(milliseconds=row['ms'])
    except (KeyError, TypeError, ValueError):
        return None


def _prompt_sha(row):
    prompt = row.get('prompt')
    return prompt.get('sha256') if isinstance(prompt, dict) else None


def _edit_hook(rows, prompt):
    """The edit's successful ``index`` hook row: same session, after the prompt, before its next prompt."""
    for row in rows:
        if row['seq'] <= prompt['seq'] or row.get('session') != prompt.get('session'):
            continue
        if row.get('event') == 'recall':
            return None
        if (row.get('event') == 'index' and row.get('outcome') == 'ok'
                and row.get('reason') == 'sync_requested'):
            return row
    return None


def _publish_of(rows, sync):
    return next((row for row in rows if row['seq'] > sync['seq'] and row.get('event') == 'index.publish'
                 and row.get('outcome') == 'published' and row.get('generation') == sync['generation']), None)


def _failed_in(rows, start, until):
    """A failed sync pass that began in [``start``, ``until``)."""
    for row in rows:
        began = _row_start(row) if row.get('event') == 'wake.sync' and row.get('outcome') == 'failed' else None
        if began is not None and began >= start and (until is None or began < until):
            return row
    return None


def _bind_unpublished(rows, start, until, later_published):
    """An applied edit whose revision no generation of the store holds."""
    if _failed_in(rows, start, until) is not None:
        return 'failed'
    return 'merged' if later_published else 'unindexed'


def _bind_one(rows, edit, hook, until, later_published):
    """``(status, sync, publish)`` of one edit by the rule of ``bind_edit_samples``."""
    if not any(row.get('event') == 'recall' and _prompt_sha(row) == edit['sha256'] for row in rows):
        return 'not_sent', None, None
    if edit.get('applied') is None:
        return 'unrecorded', None, None
    if not edit['applied']:
        return 'no_edit', None, None
    start = _row_start(hook) if hook else None
    if start is None:
        return 'no_hook', None, None
    holding = edit.get('revisionGenerations')
    if holding is None:
        return 'store_unreadable', None, None
    if not holding:
        return _bind_unpublished(rows, start, until, later_published), None, None
    first = next((row for row in rows if row.get('event') == 'wake.sync' and row.get('outcome') == 'indexed'
                  and row.get('generation') in holding), None)
    if first is None or first.get('previousGeneration') in holding:
        return 'unlogged', None, None  # the pass that first selected the revision is not in the rows
    publish = _publish_of(rows, first)
    return ('bound', first, publish) if publish else ('unlogged', None, None)


def _next_hook_start(starts, index):
    """Where the failure window of edit ``index`` ends: the next other hook's start.

    A hook that started at the same instant closes the window at once, so
    neither edit owns a failed pass of that instant."""
    own = starts[index]
    if own is None:
        return None
    return min((start for other, start in enumerate(starts)
                if other != index and start is not None and start >= own), default=None)


def bind_edit_samples(rows, edits):
    """One result per Q1 edit: the single definition of which sync pass is an edit's sample.

    ``rows`` are the copied install log rows, each with its log line number
    ``seq``. ``edits`` are in send order, ``{name, sha256, applied, revision,
    revisionGenerations}``: ``sha256`` is the prompt's hash, ``applied`` says
    the attempt changed the source bytes and left the edit's mark (None when
    the run did not record the attempt), ``revision`` is the SHA-256 of those
    bytes, and ``revisionGenerations`` the store generations whose source rows
    hold that revision for the path (None when the store could not be read).

    An edit is ``bound`` only when its last prompt row has the session's own
    ``index`` hook row (``ok``/``sync_requested``), and the first ``indexed``
    ``wake.sync`` row naming a generation that holds the revision (its
    ``previousGeneration``, when logged, does not) has the ``index.publish``
    row of that generation: the pass that first selected the edit's bytes.
    A revision is the new bytes of one attempt and a generation holds one
    revision of the path, so a pass that published other bytes (another wake,
    a full scan of an unchanged tree, another file's edit, a later pass of the
    same bytes) is never an edit's sample, and one pass is never two edits'.
    The hooks of every sent edit, applied or not, bound the window in which a
    failed pass counts against an edit. ``AGED_BIND_STATUSES`` says what each
    other outcome means for the verdict.
    """
    rows = sorted((row for row in rows if type(row.get('seq')) is int), key=lambda row: row['seq'])
    hooks = []
    for edit in edits:
        prompts = [row for row in rows if row.get('event') == 'recall' and _prompt_sha(row) == edit['sha256']]
        hooks.append(_edit_hook(rows, prompts[-1]) if prompts else None)  # a re-sent label: its last attempt
    starts = [_row_start(hook) if hook else None for hook in hooks]
    results, owners = [], {}
    for index, edit in enumerate(edits):
        until = _next_hook_start(starts, index)
        later = any(other.get('revisionGenerations') for other in edits[index + 1:])
        status, sync, publish = _bind_one(rows, edit, hooks[index], until, later)
        result = {'edit': edit['name'], 'status': status, 'revision': edit.get('revision')}
        if sync is not None:
            result['sync'] = {key: sync.get(key) for key in ('seq', 'ts', 'ms', 'outcome', 'generation')}
            owners.setdefault(sync['seq'], []).append(index)
        if publish is not None:
            result['publish'] = {key: publish.get(key) for key in ('seq', 'ts', 'generation')}
        results.append(result)
    for shared in (indexes for indexes in owners.values() if len(indexes) > 1):
        for index in shared:  # one pass, one edit: a shared pass is nobody's sample
            results[index].update(status='ambiguous')
            results[index].pop('sync', None)
            results[index].pop('publish', None)
    return results


def _sync_outcome_counts(rows):
    counts = {}
    for row in rows:
        if row.get('event') != 'wake.sync':
            continue
        outcome = row.get('outcome') or 'missing'
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def _sync_limit_ms(before_ms):
    return round(before_ms + max(AGED_SYNC_ABS_TOLERANCE_MS, before_ms * AGED_SYNC_REL_TOLERANCE), 3)


def _edit_results(record, when):
    """The binding of one phase's edits, or None for a record without bound edits."""
    data = record.get(when + 'Sync')
    if not isinstance(data, dict) or not isinstance(data.get('edits'), list):
        return None
    return bind_edit_samples(data.get('rows') or [], data['edits'])


def _status_counts(results):
    counts = {}
    for result in results or ():
        counts[result['status']] = counts.get(result['status'], 0) + 1
    return counts


def _judge_aged_sync(record, faults, values):
    results = {when: _edit_results(record, when) for when in ('before', 'after')}
    samples = {when: [result['sync'] for result in results[when] or ()
                      if result['status'] == 'bound' and _is_ms(result['sync'].get('ms'))]
               for when in ('before', 'after')}
    edits = {when: _status_counts(results[when]) for when in ('before', 'after')}
    after = edits['after']
    if after.get('failed'):
        faults.append('after sync failed (%d)' % after['failed'])
    if after.get('unindexed'):
        faults.append('the edit was not indexed (%d)' % after['unindexed'])
    before, after_ms = (_p50(samples[when], 'ms') for when in ('before', 'after'))
    short_samples = (
        len(samples['before']) < AGED_SYNC_MIN_SAMPLES
        or len(samples['after']) < AGED_SYNC_MIN_SAMPLES
    )
    limit = None if short_samples or before is None else _sync_limit_ms(before)
    values.update(syncMsBefore=before, syncMsAfter=after_ms, syncLimitMs=limit,
                  syncSamplesBefore=len(samples['before']), syncSamplesAfter=len(samples['after']),
                  syncEditsBefore=edits['before'], syncEditsAfter=edits['after'],
                  syncOutcomesBefore=_sync_outcome_counts(record.get('before') or []),
                  syncOutcomesAfter=_sync_outcome_counts(record.get('after') or []))
    if not short_samples and before is not None and after_ms is not None and after_ms > limit:
        faults.append('sync pass p50 %s -> %s ms (limit %s ms)' % (before, after_ms, limit))
    unbound = [when for when in ('before', 'after') if results[when] is None]
    blocked = [when for when in ('before', 'after')
               if any(AGED_BIND_STATUSES.get(status) == 'blocked' for status in edits[when])]
    return short_samples, unbound, blocked


def _counts_text(counts):
    return '/'.join('%s %d' % item for item in sorted(counts.items())) or 'none'


def judge_aged(record):
    """Q1: the long-lived install before and after the update."""
    if not record or not record.get('after'):
        return item('Q1 RS-AGED', NOT_RUN, 'no rows after the update')
    faults, values = [], {}
    recalls = [row for row in record['after'] if row.get('event') == 'recall']
    for field in AGED_STAGES:
        value = _p50(recalls, field)
        values[field] = value
        if value is None:
            faults.append('%s: no samples' % field)
        elif value > AGED_STAGE_LIMIT_MS:
            faults.append('%s p50 %s ms' % (field, value))
    short_samples, unbound, blocked = _judge_aged_sync(record, faults, values)
    stored, live = record.get('storedDev'), record.get('liveDev')
    values.update(storedDev=stored, liveDev=live)
    notes = list(faults)
    if values['syncEditsBefore'].get('failed'):
        notes.append('before sync failed (%d)' % values['syncEditsBefore']['failed'])
    if unbound:
        notes.append('sync samples not bound to edits (%s)' % ', '.join(unbound))
    if blocked:
        notes.append('store unreadable (%s)' % ', '.join(blocked))
    if short_samples:
        notes.append('sync samples %d before, %d after (need %d each; edits %s before, %s after)'
                     % (values['syncSamplesBefore'], values['syncSamplesAfter'], AGED_SYNC_MIN_SAMPLES,
                        _counts_text(values['syncEditsBefore']), _counts_text(values['syncEditsAfter'])))
    if stored is None or live is None or stored == live:
        notes.append('dev NOT RUN (stored dev equals live dev)')
    status = FAIL if faults else BLOCKED if blocked else NOT_RUN if short_samples else PASS
    return item('Q1 RS-AGED', status, '; '.join(notes), **values)


def judge(plan, events, sessions, *, model_url=None, identity=None, aged=None):
    """Every item of the post-release table for one run."""
    if plan.get('forbiddenEnv'):
        note = 'void: the remote shell carries ' + ', '.join(plan['forbiddenEnv'])
        names = (['RS-ID', 'RS-MODELURL', 'RS-HOSTENV', 'RS-ONBOARD', 'RS-DEDUP', 'RS-SYNC',
                  'Q1 RS-AGED'] + ['RS-%s-%s' % (kind, host) for kind in ('RECALL', 'EDIT')
                                   for host in HOSTS])
        return {'valid': False, 'items': [item(name, NOT_RUN, note) for name in names]}
    reached = {host: host_reached(events, sessions.get(host)) for host in HOSTS}
    counts = {host: {name: len(_rows(events, name, sessions.get(host)))
                     for name in ('update-queued', 'recall', 'gate', 'posttool', 'recall.edit')}
              for host in HOSTS}
    silent = [host for host in HOSTS if reached[host] and not counts[host]['recall']]
    items = [judge_identity(identity), judge_model_url(model_url),
             item('RS-HOSTENV', FAIL if silent else PASS,
                  'no recall hook on ' + ', '.join(silent) if silent else '', reached=counts),
             item('RS-ONBOARD', PASS) if [row for row in _rows(events, 'index.publish')
                                          if row.get('outcome') == 'published']
             else item('RS-ONBOARD', FAIL, 'no index.publish')]
    blocked = 'host_env: no SessionStart row of the session (start it after the onboarding)'
    for host in HOSTS:
        session = sessions.get(host)
        if not reached[host]:
            note = ('host_env: no SessionStart row of the session (start it after the onboarding; '
                    'Codex writes SessionStart on the first turn)'
                    if host == 'codex' else blocked)
            items += [item('RS-RECALL-' + host, BLOCKED, note),
                      item('RS-EDIT-' + host, BLOCKED, note)]
            continue
        items += [judge_recall(plan, events, host, session), judge_edit(plan, events, host, session)]
    items.append(judge_dedup(plan, events, sessions['claude']) if reached['claude']
                 else item('RS-DEDUP', BLOCKED, blocked))
    items.append(judge_sync(plan, events, {host: sessions.get(host) for host in HOSTS if reached[host]})
                 if any(reached.values()) else item('RS-SYNC', BLOCKED, blocked))
    items.append(judge_aged(aged))
    return {'valid': True, 'items': items}


def gate_table(result):
    """The post-release table of the run record (docs/templates/release-gate-run.md)."""
    lines = ['| ID | 결과 | 비고 |', '|---|---|---|']
    for row in result['items']:
        lines.append('| %s | %s | %s |' % (row['id'], row['status'], row['note'].replace('|', '/')))
    if not result['valid']:
        lines.append('')
        lines.append('이 실행은 무효다.')
    return '\n'.join(lines) + '\n'


# -- the remote account -----------------------------------------------------------

class Remote:
    """Commands and files of the smoke account over SSH (key access, no prompt)."""

    def __init__(self, address):
        if not address or address.startswith('-'):
            raise ValueError('--remote USER@HOST is required')
        self.address = address

    def run(self, command, *, stdin=None, timeout=120):
        """(code, stdout, stderr) of ``command`` in the account's login shell."""
        done = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', self.address,
                               'zsh -lic ' + shlex.quote(command)], input=stdin, capture_output=True,
                              text=True, timeout=timeout)
        return done.returncode, done.stdout, done.stderr

    def put(self, local, remote, *, timeout=300):
        done = subprocess.run(['scp', '-q', '-o', 'BatchMode=yes', str(local),
                               '%s:%s' % (self.address, remote)], capture_output=True, text=True,
                              timeout=timeout)
        if done.returncode:
            raise RuntimeError('upload failed: ' + done.stderr.strip()[:200])


# Reads event logs on the smoke account and prints only the listed fields.
_COPY_EVENTS = r'''
import glob, json, os, sys
fields, sessions, hashes = json.loads(sys.argv[1]), set(json.loads(sys.argv[2])), set(json.loads(sys.argv[3]))
chosen = None
logs = sorted(glob.glob(os.path.expanduser('~/.local/state/memvane/v2/installs/*/events.jsonl')))
for path in logs:
    rows = []
    for line in open(path, errors='replace'):
        try: row = json.loads(line)
        except ValueError: continue
        if isinstance(row, dict): rows.append(row)
    prompt = lambda row: (row.get('prompt') or {}).get('sha256') if isinstance(row.get('prompt'), dict) else None
    if any(row.get('session') in sessions or prompt(row) in hashes for row in rows):
        chosen = rows
        break
for row in chosen or []:
    print(json.dumps({key: row[key] for key in fields if key in row}, ensure_ascii=False))
'''


def copy_events(remote, plan, sessions):
    """Rows of the fixture install (the one a plan session or prompt reached), listed fields only."""
    hashes = [prompt['sha256'] for prompt in plan['prompts'].values()]
    command = 'python3 -B - %s %s %s' % tuple(shlex.quote(json.dumps(value)) for value in (
        list(EVENT_FIELDS), [value for value in sessions.values() if value], hashes))
    code, out, err = remote.run(command, stdin=_COPY_EVENTS, timeout=180)
    if code:
        raise RuntimeError('event copy failed: ' + err.strip()[:200])
    rows = []
    for line in out.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append({key: row[key] for key in EVENT_FIELDS if key in row})
    return rows


def forbidden_env(remote):
    code, out, _err = remote.run('env')
    if code:
        raise RuntimeError('the remote shell could not be read')
    names = {line.split('=', 1)[0] for line in out.splitlines() if '=' in line}
    return sorted(name for name in FORBIDDEN_ENV if name in names)


def _plan_path(out):
    return Path(out) / 'plan.json'


def _load_plan(out):
    return json.loads(_plan_path(out).read_text(encoding='utf-8'))


def _save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')


def rpath(path):
    """``path`` quoted for the account's shell; a leading ``~/`` still means its home."""
    if path == '~':
        return '"$HOME"'
    if path.startswith('~/'):
        return '"$HOME"/' + shlex.quote(path[2:])
    return shlex.quote(path)


def _ship(remote, tree, target):
    """Pack ``tree`` and unpack it as ``target`` on the smoke account."""
    target = target.rstrip('/')
    staged = target + '.tar'
    # The directory first: a new run has no parent for the upload yet.
    code, _out, err = remote.run('mkdir -p %s' % rpath(target))
    if code:
        raise RuntimeError('remote directory failed: ' + err.strip()[:200])
    with tempfile.TemporaryDirectory() as scratch:
        archive = Path(scratch) / 'fixture.tar'
        with tarfile.open(archive, 'w') as packed:
            packed.add(str(tree), arcname='.')
        remote.put(archive, staged)
    code, _out, err = remote.run('tar -xf %s -C %s && rm -f %s' % (
        rpath(staged), rpath(target), rpath(staged)))
    if code:
        raise RuntimeError('unpack failed: ' + err.strip()[:200])


TREE = 'fixture-tree'
_GIT = ('git -c user.name=Smoke -c user.email=smoke@example.invalid -c commit.gpgsign=false '
        '-c core.hooksPath=/dev/null')


def prepare(remote, out, commit, *, learning=False, target=None, build=None):
    """The record directory, the forbidden-variable check and the fixture on the smoke account."""
    from tests.support import smoke_fixture
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    found = forbidden_env(remote)
    # The tree stays in the record directory: the change is applied to these bytes.
    tree = out / TREE
    if _plan_path(out).is_file() and tree.is_dir():
        # A second run with the same record directory ships the same fixture again.
        plan = _load_plan(out)
        if plan.get('shipped'):
            raise RuntimeError('this record directory already holds a shipped fixture')
    else:
        if tree.exists():
            shutil.rmtree(str(tree))  # A build that stopped before its plan was written.
        plan = (build or smoke_fixture.build)(tree, learning=learning)
    target = target or plan.get('remoteFixture') or '~/memvane-smoke/%s/fixture' % plan['runId']
    plan.update(commit=commit, remoteFixture=target, forbiddenEnv=found, shipped=False)
    _save(_plan_path(out), plan)
    for name, prompt in plan['prompts'].items():
        (out / ('prompt-%s.txt' % name)).write_text(prompt['text'], encoding='utf-8')
    if not found:
        _ship(remote, tree, target)
        # Committed only when something is staged: a run cut after the commit is run again.
        code, _out, err = remote.run(
            'cd %s && %s init -q -b main && %s add -A && { %s diff --cached --quiet || %s commit -qm fixture; }'
            % (rpath(target), _GIT, _GIT, _GIT, _GIT))
        if code:
            raise RuntimeError('git init failed: ' + err.strip()[:200])
        plan['shipped'] = True
        _save(_plan_path(out), plan)
    return plan


# The time of the newest event row on the smoke account.
_LAST_TS = r'''
import glob, json, os
last = ''
for path in glob.glob(os.path.expanduser('~/.local/state/memvane/v2/installs/*/events.jsonl')):
    for line in open(path, errors='replace'):
        try: row = json.loads(line)
        except ValueError: continue
        if isinstance(row, dict) and isinstance(row.get('ts'), str) and row['ts'] > last:
            last = row['ts']
print(last)
'''


def last_event_time(remote):
    """The ``ts`` of the newest event row on the account, or None."""
    code, text, _err = remote.run('python3 -B -', stdin=_LAST_TS)
    return text.strip() or None if code == 0 else None


# Counts the installs whose log holds the row of a prompt hash and, later than
# that row, an indexed sync pass and a publish. Other installs of the account
# (a long-lived one that publishes on its own) do not count.
_SYNCED_AFTER_PROMPT = r'''
import glob, json, os, sys
wanted, count = sys.argv[1], 0
for path in glob.glob(os.path.expanduser('~/.local/state/memvane/v2/installs/*/events.jsonl')):
    asked, passes, publishes = [], [], []
    for line in open(path, errors='replace'):
        if wanted not in line and 'wake.sync' not in line and 'index.publish' not in line: continue
        try: row = json.loads(line)
        except ValueError: continue
        if not isinstance(row, dict) or not isinstance(row.get('ts'), str): continue
        if isinstance(row.get('prompt'), dict) and row['prompt'].get('sha256') == wanted:
            asked.append(row['ts'])
        elif row.get('event') == 'wake.sync' and row.get('outcome') == 'indexed':
            passes.append(row['ts'])
        elif row.get('event') == 'index.publish' and row.get('outcome') == 'published':
            publishes.append(row['ts'])
    if asked and max(passes or ['']) > min(asked) and max(publishes or ['']) > min(asked):
        count += 1
print(count)
'''
# How often the time of the change is read again after the commit.
AFTER_TS_READS = 5


def apply_delta(remote, out, *, host=None, last_ts=None, pause=time.sleep, publish_reads=90, **sending):
    """Apply the RS-SYNC change to the remote fixture and record it in the plan.

    Only the three changed documents and cards are written or removed, and the
    commit names only those paths: whatever else the project holds by then (the
    host's own files, staged or not, an edit a prompt asked for) stays as it
    is. The newest event row on the account is read after the commit and kept
    as ``afterTs``; a sync pass counts for RS-SYNC only when it is later.
    Without a readable time nothing is changed. When the time cannot be read
    after the commit, the one read before it is kept and
    ``afterTsBeforeCommit`` is true: the operator compares the rows by hand.
    With ``host``, the refresh prompt is then sent to that host's session
    (nothing else wakes a sync after a change made outside a hook) and the
    install that recorded this prompt is watched for an indexed sync pass and a
    publish later than the prompt's row (``syncSeen``). A change cut before
    its plan was saved is applied again by the same call.
    """
    from tests.support import smoke_fixture
    out = Path(out)
    plan = _load_plan(out)
    tree = out / TREE
    before = last_ts or last_event_time(remote)
    if not before:
        raise RuntimeError('no event time can be read on the account: the change is not applied')
    after = smoke_fixture.delta(tree, plan)
    change = after['delta']
    target = plan['remoteFixture'].rstrip('/')
    written = [change['added']['source'], change['added']['file'],
               change['changed']['after']['source'], change['changed']['after']['file']]
    removed = [change['deleted']['source'], change['deleted']['file']]
    for name in written:
        remote.put(tree / name, '%s/%s' % (target, name))
    gone, kept = (' '.join(shlex.quote(name) for name in names) for names in (removed, written))
    # The commit names the six paths: what a host session staged by itself is not in it.
    code, _out, err = remote.run(
        'cd %s && %s rm -q --ignore-unmatch -- %s && %s add -- %s && '
        '{ %s diff --cached --quiet -- %s %s || %s commit -qm change -- %s %s; }'
        % (rpath(target), _GIT, gone, _GIT, kept, _GIT, gone, kept, _GIT, gone, kept))
    if code:
        raise RuntimeError('change commit failed: ' + err.strip()[:200])
    after_ts = last_ts
    for _ in range(AFTER_TS_READS):
        if after_ts:
            break
        after_ts = last_event_time(remote)
        if not after_ts:
            pause(1)
    change['afterTs'] = after_ts or before
    if not after_ts:
        change['afterTsBeforeCommit'] = True
    _save(_plan_path(out), after)
    for name in ('P4', 'P4-added', 'P4-changed', 'P4-deleted', 'PS'):
        if name in after['prompts']:
            (out / ('prompt-%s.txt' % name)).write_text(after['prompts'][name]['text'], encoding='utf-8')
    if host is not None:
        asked = send(remote, out, host, 'PS', pause=pause, **sending)
        seen = False
        if sent(asked):
            count = 'python3 -B - %s' % shlex.quote(after['prompts']['PS']['sha256'])
            for _ in range(publish_reads):
                code, text, _err = remote.run(count, stdin=_SYNCED_AFTER_PROMPT)
                if code == 0 and text.strip().isdigit() and int(text.strip()) > 0:
                    seen = True
                    break
                pause(2)
        change['syncRequested'], change['syncSeen'] = sent(asked), seen
        _save(_plan_path(out), after)
    return after


# Counts the event rows of a prompt hash on the smoke account.
_COUNT_PROMPT = r'''
import glob, json, os, sys
wanted, count = sys.argv[1], 0
for path in glob.glob(os.path.expanduser('~/.local/state/memvane/v2/installs/*/events.jsonl')):
    for line in open(path, errors='replace'):
        if wanted not in line: continue
        try: row = json.loads(line)
        except ValueError: continue
        if isinstance(row, dict) and isinstance(row.get('prompt'), dict) and row['prompt'].get('sha256') == wanted:
            count += 1
print(count)
'''
# The prompts no hook row can confirm: the project is not onboarded when P0 is sent.
UNCONFIRMED_BY_ROW = ('P0',)


def session_name(host):
    """The multiplexer session of a host: the operator starts it under this name."""
    return 'smoke-' + host


def send(remote, out, host, name, *, screen=None, pause=time.sleep, paste_reads=30, row_reads=45):
    """Paste one prompt into the host's interactive session, then press Enter.

    Every multiplexer command names window 0 (``-p 0``): an old ``screen``
    ignores a windowless ``-X`` and still exits 0. The paste counts as arrived
    only when the window's hardcopy changed and then stopped changing and, for
    a short prompt, shows the prompt's own token; only then is Enter sent, on
    its own. For a prompt a hook can see, the turn is
    confirmed by the event row of its hash. Returns what was observed:
    ``pasted``, ``submitted`` and ``row`` (None when no row can confirm it).
    Only the prompt is typed: a permission or trust screen is the operator's.
    """
    plan = _load_plan(out)
    resolved = '%s-%s' % (name, host)
    if resolved in plan['prompts']:
        name = resolved
    if name not in plan['prompts']:
        raise SystemExit('unknown prompt %r; available: %s' % (name, ', '.join(sorted(plan['prompts']))))
    prompt = plan['prompts'][name]
    session = shlex.quote(screen or session_name(host))
    base = plan['remoteFixture'].rstrip('/').rsplit('/', 1)[0]
    staged, shot = '%s/prompt-%s.txt' % (base, name), '%s/hardcopy-%s.txt' % (base, host)
    remote.put(Path(out) / ('prompt-%s.txt' % name), staged)
    control = 'screen -S %s -p 0 -X ' % session

    def hardcopy():
        code, text, _err = remote.run('rm -f %s; %shardcopy %s && cksum < %s' % (
            rpath(shot), control, rpath(shot), rpath(shot)))
        return text.strip() if code == 0 else ''
    result = {'host': host, 'prompt': name, 'sha256': prompt['sha256'], 'pasted': False,
              'submitted': False, 'row': None}
    before = hardcopy()
    if not before:
        return result
    # Rows of this prompt before it is sent: the turn is confirmed by one more.
    count = 'python3 -B - %s' % shlex.quote(prompt['sha256'])

    def rows():
        code, text, _err = remote.run(count, stdin=_COUNT_PROMPT)
        return int(text.strip()) if code == 0 and text.strip().isdigit() else None
    start = rows() or 0
    remote.run('%sreadbuf %s && %spaste .' % (control, rpath(staged), control))
    needed = (LONG_PASTE_STABLE_READS if prompt.get('chars', 0) >= LONG_PASTE_CHARS
              else SHORT_PASTE_STABLE_READS)
    last, stable = None, 0
    for _ in range(paste_reads):
        pause(1)
        now = hardcopy()
        if not now or now == before:
            last, stable = now, 0
            continue
        stable = stable + 1 if now == last else 1
        last = now
        if stable >= needed:
            result['pasted'] = True
            break
    mark = prompt.get('mark')
    if result['pasted'] and mark:
        # A window that changes by itself is not a paste: the prompt's own token is on it.
        # Bytes, not characters: a hardcopy is not valid text in every locale.
        code, text, _err = remote.run("LC_ALL=C tr -d '\\n' < %s | LC_ALL=C grep -cF %s"
                                      % (rpath(shot), shlex.quote(mark)))
        result['pasted'] = code == 0 and text.strip().isdigit() and int(text.strip()) > 0
    if not result['pasted']:
        return result
    code, _text, _err = remote.run("%sstuff $'\\r'" % control)
    result['submitted'] = code == 0
    if not result['submitted'] or name in UNCONFIRMED_BY_ROW:
        return result
    result['row'] = False
    for _ in range(row_reads):
        seen = rows()
        if seen is not None and seen > start:
            result['row'] = True
            break
        pause(2)
    return result


def sent(result):
    """A send succeeded: the paste arrived, Enter was sent, and no expected row is missing."""
    return bool(result['pasted'] and result['submitted'] and result['row'] is not False)


def _model_constants():
    text = (ROOT / 'memvane/provider/embed_runtime.py').read_text(encoding='utf-8')

    def assigned(name):
        """The first quoted literal of the assignment (a trailing comment is not part of it)."""
        for line in text.splitlines():
            found = re.match(re.escape(name) + r" = '([^']*)'", line)
            if found:
                return found.group(1)
        raise RuntimeError(name + ' not found')
    return (assigned('MODEL_URL') + assigned('MODEL_REVISION') + '/' + assigned('MODEL_NAME'),
            assigned('MODEL_SHA256'))


def model_url(remote):
    """Fetch the pinned model address on the smoke account; size and sha256 only."""
    url, expected = _model_constants()
    code, out, _err = remote.run('curl -sIL -o /dev/null -w "%%{http_code}" %s' % shlex.quote(url),
                                 timeout=120)
    if code:
        return {'state': 'unreachable', 'url': url, 'expected': expected}
    if out.strip() == '404':
        return {'state': 'not_found', 'url': url, 'expected': expected}
    code, out, _err = remote.run(
        'f=$(mktemp) && curl -sfL -o "$f" %s && wc -c < "$f" && shasum -a 256 "$f" | cut -d" " -f1; '
        'r=$?; rm -f "$f"; exit $r' % shlex.quote(url), timeout=1800)
    lines = out.split()
    if code or len(lines) < 2:
        return {'state': 'unreachable', 'url': url, 'expected': expected}
    return {'state': 'fetched', 'url': url, 'expected': expected, 'size': int(lines[0]),
            'sha256': lines[1]}


# Files a host writes into its copy of the plugin; not part of the release commit.
HOST_METADATA = ('.claude-plugin/installed.json', '.orphaned_at', '.in_use')


def installed_identity(remote, commit, installed, *, tree=None):
    """Compare the installed plugin files with the blobs of ``commit``.

    ``tree`` (tests) maps path -> sha256 of the commit; by default it is read
    from this checkout with git.
    """
    if tree is None:
        listed = subprocess.run(['git', '-C', str(ROOT), 'ls-tree', '-r', '--name-only', commit],
                                capture_output=True, text=True, timeout=60, check=True).stdout.split('\n')
        tree = {}
        for name in filter(None, listed):
            blob = subprocess.run(['git', '-C', str(ROOT), 'show', '%s:%s' % (commit, name)],
                                  capture_output=True, timeout=60, check=True).stdout
            tree[name] = hashlib.sha256(blob).hexdigest()
    code, out, err = remote.run(
        'cd %s && find . -type f ! -path "./.git/*" ! -name "*.pyc" -print0 | xargs -0 shasum -a 256'
        % rpath(installed), timeout=300)
    if code:
        raise RuntimeError('installed files could not be read: ' + err.strip()[:200])
    found = {}
    for line in out.splitlines():
        digest, _, name = line.partition('  ')
        if name.startswith('./'):
            found[name[2:]] = digest
    # A host entry is a file or a directory of files (``.in_use/<pid>``).
    for name in [name for name in found
                 if any(name == entry or name.startswith(entry + '/') for entry in HOST_METADATA)]:
        del found[name]
    different = sorted(name for name in set(tree) | set(found) if tree.get(name) != found.get(name))
    product_different = [name for name in different if not _is_doc_only(name)]
    doc_different = [name for name in different if _is_doc_only(name)]
    versions = sorted({json.loads(text)['version'] for text in [remote.run(
        'cat %s/package.json' % rpath(installed))[1]] if text.strip()})
    return {'commit': commit, 'installed': installed, 'files': len(found),
            'different': different, 'productDifferent': product_different,
            'docDifferent': doc_different, 'versions': versions}


def account_prep(remote):
    """Read-only checks of the smoke account (A1 to A3, A5); the rest is the user's to confirm."""
    lines = []
    # (label, command, keep the output). A login status may name the account: only its result is kept.
    for label, command, shown in (('A1 ssh', 'true', True), ('A2 claude', 'claude --version', True),
                                  ('A2 claude login', 'claude auth status', False),
                                  ('A2 codex', 'codex --version', True),
                                  ('A2 codex login', 'codex login status', False),
                                  ('A3 screen', 'command -v screen', True),
                                  ('A3 screen version', 'screen -v', True),
                                  ('A5 node', 'node --version', True)):
        try:
            code, out, _err = remote.run(command, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            code, out = 255, ''
        if label == 'A3 screen version':
            code = 0 if out.strip() else code  # ``screen -v`` prints its version and exits 1.
        text = out.strip().splitlines()[0][:80] if shown and out.strip() else ''
        lines.append(('%s: %s %s' % (label, 'ok' if code == 0 else 'failed', text)).rstrip())
    lines += ['A4 codex hook trust: the user confirms in the account', 'A6 teacher calls: the user confirms',
              'A7 reboot: the user confirms']
    return lines


def verdict(remote, out, sessions, *, aged=None):
    """Copy the fixture install's rows, judge them and write the gate files."""
    out = Path(out)
    plan = _load_plan(out)
    events = [] if plan.get('forbiddenEnv') else copy_events(remote, plan, sessions)
    with (out / 'events-fixture.jsonl').open('w', encoding='utf-8') as target:
        for row in events:
            target.write(json.dumps(row, ensure_ascii=False) + '\n')

    def record(name):
        path = out / name
        return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None
    result = judge(plan, events, sessions, model_url=record('model-url.json'),
                   identity=record('identity.json'), aged=aged or record('aged.json'))
    gate = {'commit': plan.get('commit'), 'sessions': sessions, **result}
    _save(out / 'gate.json', gate)
    (out / 'gate-after-release.md').write_text(gate_table(result), encoding='utf-8')
    return gate


def _register_aged_commands(commands):
    sub = commands.add_parser('aged-prompts')
    sub.add_argument('--out', required=True)
    sub.add_argument('--label', required=True)
    sub.add_argument('--edits', type=int, default=AGED_SYNC_MIN_SAMPLES)
    sub = commands.add_parser('aged-send')
    sub.add_argument('--remote', required=True, help='USER@HOST of the smoke account (no default)')
    sub.add_argument('--out', required=True)
    sub.add_argument('--prompt', required=True)
    sub.add_argument('--screen', default='aged-claude')
    sub = commands.add_parser('aged-run')
    sub.add_argument('--remote', required=True, help='USER@HOST of the smoke account (no default)')
    sub.add_argument('--out', required=True)
    sub.add_argument('--label', required=True)
    sub.add_argument('--screen', default='aged-claude')
    sub.add_argument('--sync-timeout', type=int, default=300)
    sub = commands.add_parser('aged-collect')
    sub.add_argument('--remote', required=True, help='USER@HOST of the smoke account (no default)')
    sub.add_argument('--out', required=True)
    sub.add_argument('--label', required=True)
    sub = commands.add_parser('aged-judge')
    sub.add_argument('--out', required=True)
    sub.add_argument('--before', required=True)
    sub.add_argument('--after', required=True)
    sub.add_argument('--aged-out')


def _run_aged_command(args):
    from scripts import release_smoke_aged as aged_mod
    if args.command == 'aged-prompts':
        print(json.dumps(aged_mod.aged_prompts(args.out, args.label, edits=args.edits), ensure_ascii=False))
        return 0
    if args.command == 'aged-send':
        res = aged_mod.aged_send(Remote(args.remote), args.out, args.prompt, screen=args.screen)
        print(json.dumps(res))
        return 0 if sent(res) else 1
    if args.command == 'aged-run':
        res = aged_mod.aged_run_label(
            Remote(args.remote), args.out, args.label,
            screen=args.screen, sync_timeout_s=args.sync_timeout,
        )
        print(json.dumps(res))
        return 0 if res['ok'] else 1
    if args.command == 'aged-collect':
        data = aged_mod.aged_collect(Remote(args.remote), args.out, args.label)
        edits = bind_edit_samples(data['sync']['rows'], data['sync']['edits'])
        print(json.dumps({'label': data['label'], 'rows': len(data['rows']),
                          'edits': {result['edit']: result['status'] for result in edits},
                          'storedDev': data['storedDev'], 'liveDev': data['liveDev']}))
        return 0
    # Judge the file that was written: Q2's ``verdict`` reads the same aged.json.
    path = aged_mod.write_aged(args.out, args.before, args.after, out_dir=args.aged_out)
    print(json.dumps(judge_aged(json.loads(path.read_text(encoding='utf-8'))), ensure_ascii=False))
    return 0


def _run_remote_command(args):
    remote = Remote(args.remote)
    if args.command == 'account-prep':
        lines = account_prep(remote)
        Path(args.out).mkdir(parents=True, exist_ok=True)
        (Path(args.out) / 'account-prep.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        print('\n'.join(lines))
        return 0
    if args.command == 'identity':
        record = installed_identity(remote, args.commit, args.installed)
        _save(Path(args.out) / 'identity.json', record)
        print(json.dumps(judge_identity(record)))
        return 0
    if args.command == 'prepare':
        plan = prepare(remote, args.out, args.commit, learning=args.learning)
        print(json.dumps({'fixture': plan['remoteFixture'], 'forbiddenEnv': plan['forbiddenEnv']}))
        return 1 if plan['forbiddenEnv'] else 0
    if args.command == 'delta':
        after = apply_delta(remote, args.out, host=args.host)
        if not after['delta'].get('syncSeen'):
            print('BLOCKED (host_env): no index publish was observed after the change', file=sys.stderr)
            return 1
        return 0
    if args.command == 'send':
        result = send(remote, args.out, args.host, args.prompt)
        print(json.dumps(result))
        if not sent(result):
            print('BLOCKED (host_env): the prompt was not observed in the session', file=sys.stderr)
            return 1
        return 0
    if args.command == 'model-url':
        record = model_url(remote)
        _save(Path(args.out) / 'model-url.json', record)
        print(json.dumps(judge_model_url(record)))
        return 0
    sessions = dict(pair.split('=', 1) for pair in args.session)
    gate = verdict(remote, args.out, {host: sessions.get(host) for host in HOSTS})
    print(gate_table(gate))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest='command', required=True)

    def command(name):
        sub = commands.add_parser(name)
        sub.add_argument('--remote', required=True, help='USER@HOST of the smoke account (no default)')
        sub.add_argument('--out', required=True, help='the private record directory of this run')
        return sub
    command('account-prep')
    sub = command('identity')
    sub.add_argument('--commit', required=True)
    sub.add_argument('--installed', required=True, help='the installed plugin directory on the account')
    sub = command('prepare')
    sub.add_argument('--commit', required=True)
    sub.add_argument('--learning', action='store_true')
    sub = command('delta')
    sub.add_argument('--host', required=True, choices=HOSTS,
                     help='the host session that is asked to refresh the index after the change')
    sub = command('send')
    sub.add_argument('--host', required=True, choices=HOSTS)
    sub.add_argument('--prompt', required=True)
    command('model-url')
    sub = command('verdict')
    sub.add_argument('--session', action='append', default=[], metavar='HOST=ID')
    _register_aged_commands(commands)
    args = parser.parse_args(argv)
    if args.command.startswith('aged-'):
        return _run_aged_command(args)
    return _run_remote_command(args)


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
