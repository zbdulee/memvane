"""scripts/release_smoke.py: verdict rules on synthetic rows, and the remote round trip with a local stand-in."""
from __future__ import annotations

import copy
import datetime
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from unittest import mock

from tests.support.case import FixtureCase, scaled, wait_until
from tests.support import smoke_fixture

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('release_smoke', ROOT / 'scripts' / 'release_smoke.py')
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)

FAKE_SCREEN = r'''#!__PYTHON__
import hashlib, json, os, sys, time
from pathlib import Path
STATE = Path('__STATE__')
args = sys.argv[1:]
session = args[args.index('-S') + 1]
window = args[args.index('-p') + 1] if '-p' in args else None
command, rest = args[args.index('-X') + 1], args[args.index('-X') + 2:]
mode = (STATE / 'mode').read_text()
if window is None:
    sys.exit(0)  # 4.00.03: a windowless -X is ignored and still exits 0
with open(STATE / 'calls.jsonl', 'a') as out:
    out.write(json.dumps({'session': session, 'window': window, 'command': command}) + '\n')
typed = STATE / 'input'
if command == 'readbuf':
    (STATE / 'buffer').write_bytes(Path(os.path.expanduser(rest[0])).read_bytes())
elif command == 'paste' and mode != 'deaf':
    typed.write_bytes((STATE / 'buffer').read_bytes())
    (STATE / 'settling').write_text('5' if mode == 'mid_pause' else '2')  # the screen keeps redrawing
elif command == 'hardcopy':
    left = int((STATE / 'settling').read_text()) if (STATE / 'settling').exists() else 0
    (STATE / 'settling').write_text(str(max(0, left - 1)))
    size = typed.stat().st_size if typed.exists() else 0
    shown = typed.read_bytes().decode()[:400] if typed.exists() and mode != 'collapsed' else ''
    # Simulate a 1-second pause mid-paste when mode == 'mid_pause': two identical reads, then one more change.
    phase = 1 if mode == 'mid_pause' and left in (4, 3) else left
    # Bytes a UTF-8 locale cannot read as text, as a real hardcopy may hold.
    Path(os.path.expanduser(rest[0])).write_bytes(
        b'\xff\xfe' + ('window %d %d\n%s\n' % (size, phase, shown)).encode())
elif command == 'stuff' and typed.exists():
    if (STATE / 'settling').exists() and int((STATE / 'settling').read_text()) > 0:
        (STATE / 'early_enter').write_text('1')  # Enter while the paste is still redrawing
    text = typed.read_bytes()
    typed.replace(STATE / 'submitted')
    if mode != 'no_row':
        log = Path.home() / '.local/state/memvane/v2/installs/fake/events.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, 'a') as out:
            out.write(json.dumps({'event': 'recall', 'session': 'fake', 'ts': '2026-11-22T00:00:00Z',
                                  'prompt': {'sha256': hashlib.sha256(text).hexdigest(),
                                             'chars': len(text.decode())}}) + '\n')
            if b'PS ' in text and mode not in ('no_publish', 'no_pass'):
                out.write(json.dumps({'event': 'wake.sync', 'outcome': 'indexed',
                                      'ts': '2026-11-22T00:00:08Z'}) + '\n')
            if b'PS ' in text and mode != 'no_publish':
                out.write(json.dumps({'event': 'index.publish', 'outcome': 'published',
                                      'ts': '2026-11-22T00:00:09Z'}) + '\n')
'''

SESSIONS = {'claude': 'session-claude', 'codex': 'session-codex'}


class Local:
    """Stands in for the SSH account: commands run in a local shell with a private HOME."""

    def __init__(self, home, env=None):
        self.home, self.env, self.commands = Path(home), dict(env or {}), []

    def run(self, command, *, stdin=None, timeout=120):
        self.commands.append(command)
        env = {'HOME': str(self.home), 'PATH': os.environ['PATH'], **self.env}
        done = subprocess.run(['sh', '-c', command], input=stdin, capture_output=True, text=True,
                              timeout=scaled(timeout), env=env)
        return done.returncode, done.stdout, done.stderr

    def put(self, local, remote, *, timeout=300):
        # As scp: a leading ``~/`` is the account's home.
        target = self.home / remote[2:] if remote.startswith('~/') else Path(remote)
        if not target.parent.is_dir():
            raise RuntimeError('upload failed: no such directory')  # scp makes no parent
        shutil.copyfile(str(local), str(target))


def stamp(index):
    return '2026-11-22T00:%02d:%02dZ' % divmod(index, 60)


# A pin as ``fixture_view`` returns it: install selection, store, checkout root hash, branch, view.
PIN = {'viewId': 'view-1', 'branchKey': 'refs/heads/main', 'rootSha': 'r' * 64,
       'install': {'installId': 'i', 'scopeId': 's', 'storeIncarnation': 'n', 'storeIno': 7}}


class AgedPhase:
    """Rows of one Q1 phase as the product logs them, with the store state they leave.

    Per edit: its prompt row, the attempt's new source bytes, its own
    ``index`` hook row, then a worker pass that moves the selection to a new
    generation holding the bytes the source has when the pass scans, and the
    publish of that generation."""

    def __init__(self, label='B'):
        self.label, self.rows, self.edits, self.clock = label, [], [], 0.0
        self.source, self.head, self.holds, self.order = 'base', 'g-old', {'g-old': 'base'}, ['g-old']

    def add(self, event, *, after=1.0, **fields):
        self.clock += after
        at = datetime.datetime(2026, 11, 22, tzinfo=datetime.timezone.utc) + datetime.timedelta(seconds=self.clock)
        row = {'event': event, 'ts': at.strftime('%Y-%m-%dT%H:%M:%S.') + '%03dZ' % (at.microsecond // 1000),
               'seq': len(self.rows), **fields}
        self.rows.append(row)
        return row

    def prompt(self, number, *, applied=True, sent_before=False, writes=None):
        """Send edit ``number``; ``applied`` False leaves the bytes, None records no attempt.

        ``writes`` names the bytes the attempt leaves (default: new bytes)."""
        name = '%s-E%d' % (self.label, number)
        sha = hashlib.sha256(name.encode()).hexdigest()
        if not sent_before:
            self.edits.append({'name': name, 'sha256': sha})
        edit = next(edit for edit in self.edits if edit['name'] == name)
        asked = self.add('recall', session='aged', prompt={'sha256': sha, 'chars': 9}, ms=20, outcome='served')
        pre = self.source
        if applied:
            self.source = writes or 'rev-%s-%d' % (name, len(self.rows))
        edit.update(applied=applied, pre=pre, revision=self.source if applied else None,
                    pre_head=self.head, order_at=len(self.order), pre_at=asked['ts'])

    def hook(self, *, after=1.0):
        self.add('index', session='aged', outcome='ok', reason='sync_requested', ms=40, after=after)

    def sync(self, ms, outcome='indexed', *, publish=True, log=True, generation=None, gap=1.0, holds=None):
        """One pass; an ``indexed`` one publishes a generation holding ``holds`` (the source now).

        ``log`` False publishes without a ``wake.sync`` row (a pass whose final result was deferred)."""
        previous = self.head
        if outcome == 'indexed':
            generation = generation or 'g-%s-%d' % (self.label, len(self.order))
            self.holds[generation], self.head = self.source if holds is None else holds, generation
            self.order.append(generation)
        else:
            generation = self.head if outcome == 'unchanged' else None
        if not log:
            return
        self.add('wake.sync', after=gap + ms / 1000, host='worker', session=None, outcome=outcome, ms=ms,
                 generation=generation, previousGeneration=previous)
        if outcome == 'indexed' and publish:
            self.add('index.publish', after=0.01, host='worker', session=None, outcome='published',
                     generation=generation)

    def edit(self, sample):
        outcome, ms = sample if isinstance(sample, tuple) else ('indexed', sample)
        self.prompt(len(self.edits) + 1)
        self.hook()
        self.sync(ms, outcome)
        self.clock += 60

    def intervals(self, revision, *, retained=None):
        """The store's source intervals of ``revision``: ``[first ordinal, opening generation]``."""
        out = []
        for ordinal, generation in enumerate(self.order):
            previous = self.order[ordinal - 1] if ordinal else None
            if self.holds[generation] == revision and (previous is None or self.holds[previous] != revision):
                kept = retained is None or generation in retained
                out.append([ordinal, generation if kept else None])
        return out

    def recorded_edits(self, *, retained=None):
        """``edits`` as ``aged_collect`` stores them."""
        produced = {edit.get('revision') for edit in self.edits if edit.get('revision')}
        out = []
        for edit in self.edits:
            others = {other.get('revision') for other in self.edits if other is not edit and other.get('revision')}
            bases = {other.get('pre') for other in self.edits if other.get('pre') not in produced}
            revision = edit.get('revision')
            out.append({'name': edit['name'], 'sha256': edit['sha256'], 'applied': edit.get('applied'),
                        'reused': bool(revision) and revision in (others | bases),
                        'intervals': self.intervals(revision, retained=retained) if revision else None})
        return out

    def edit_records(self, view='view-1', attempt='a1'):
        """Per edit what ``aged-run`` records and ``aged-collect`` matches to the plan: the attempt id,
        prompt SHA and mark it was made for, the observation before it and its arrival in the head."""
        out = []
        for edit in self.edits:
            record = {'name': edit['name'], 'sha256': edit['sha256'], 'planAttempt': attempt}
            if edit.get('applied') is None:
                out.append(dict(record, state='not_reached'))
                continue
            record.update(attempt=attempt, promptSha256=edit['sha256'],
                          mark='AGED%sE%sT%s' % (self.label, edit['name'].rsplit('E', 1)[1], attempt))
            pre = {'sha': edit['pre'], 'at': edit['pre_at'], 'marked': False,
                   'head': {'ordinal': edit['order_at'] - 1, 'generation': edit['pre_head'],
                            'sha': self.holds[edit['pre_head']]}}
            record.update(pre=pre, revision=edit['revision'])
            reached = next((ordinal for ordinal in range(edit['order_at'], len(self.order))
                            if self.holds[self.order[ordinal]] == edit['revision']), None)
            if not edit['applied']:
                record['state'] = 'no_edit'
            elif reached is None:
                record['state'] = 'timeout'
            else:
                record.update(state='arrived', arrival={'view': view, 'generation': self.order[reached],
                                                        'ordinal': reached, 'at': self.rows[-1]['ts']})
            out.append(record)
        return out

    def record(self):
        return {'attempt': 'a1', 'view': 'view-1', 'viewError': None, 'unplanned': [], 'edits': self.edit_records(),
                'rows': self.rows, 'log': {'complete': True, 'reason': None},
                'reference': {'edits': self.recorded_edits(), 'error': None}}

    def copied(self):
        return [{key: value for key, value in row.items() if key != 'seq'} for row in self.rows
                if row['event'] in ('wake.sync', 'index.publish')]


def aged_record(before, after, *, stored=1, live=2, stage=None, extra_after=None):
    """An aged.json as ``write_aged`` writes it, from per-edit samples (ms or (outcome, ms))."""
    phases = []
    for label, samples in (('B', before), ('A', after)):
        phase = AgedPhase(label)
        for sample in samples:
            phase.edit(sample)
        if label == 'A' and extra_after:
            extra_after(phase)
        phases.append(phase)
    recall = {'event': 'recall', 'pinMs': 18, 'lexicalMs': 9, 'stillCurrentMs': 12, **(stage or {})}
    return {'storedDev': stored, 'liveDev': live,
            'before': phases[0].copied(), 'after': [recall] + phases[1].copied(),
            'beforeSync': phases[0].record(), 'afterSync': phases[1].record()}


class Rows:
    """Synthetic event rows of one passing run; tests remove or change rows."""

    def __init__(self, plan):
        self.plan, self.rows = plan, []
        card = lambda role: next(c for c in plan['cards'] if c['slug'] == plan['roles'][role])
        self.add('index.publish', outcome='published')
        for host in ('claude', 'codex'):
            session = SESSIONS[host]
            self.add('update-queued', host=host, session=session, outcome='ok')
            self.recall(session, host, 'P1', [card('short')])
            self.recall(session, host, 'P2', [card('long')], queryChunks=4)
            if host == 'claude':
                self.recall(session, host, 'P1', [], sessionExcluded=1, outcome='empty',
                            reason='no_candidates_after_exclusion')
            self.add('gate', host=host, session=session, outcome='ok')
            self.add('posttool', host=host, session=session, outcome='ok')
            self.add('recall.edit', host=host, session=session, outcome='served', reason='injected')

    def add(self, event, **fields):
        self.rows.append({'event': event, 'ts': stamp(len(self.rows)), **fields})
        return self.rows[-1]

    def recall(self, session, host, name, cards, **fields):
        prompt = self.plan['prompts'][name]
        return self.add('recall', host=host, session=session, ms=800, **{
            'outcome': 'served', 'reason': 'selected', 'semantic': 'complete', 'candidates': 3,
            'prompt': {'sha256': prompt['sha256'], 'chars': prompt['chars']},
            'cards': [{'path': c['path'], 'sha': c['sha256']} for c in cards], **fields})

    def sync(self, plan, *, outcome='indexed', served=True, extra_passes=()):
        change = plan['delta']
        # As ``apply_delta``: the newest row before the change is its time.
        change.setdefault('afterTs', self.rows[-1]['ts'])
        self.add('wake.sync', outcome=outcome, ms=900)
        self.add('index.publish', outcome='published')
        for extra in extra_passes:
            self.add('wake.sync', outcome=extra, ms=50)
        self.plan = plan
        if 'P4-added' in plan['prompts']:
            if served:
                self.recall(SESSIONS['claude'], 'claude', 'P4-added', [change['added']])
                self.recall(SESSIONS['claude'], 'claude', 'P4-changed', [change['changed']['after']])
            else:
                self.recall(SESSIONS['claude'], 'claude', 'P4-added', [], outcome='empty',
                            reason=smoke.SELECTED_ZERO)
                self.recall(SESSIONS['claude'], 'claude', 'P4-changed', [], outcome='empty',
                            reason=smoke.SELECTED_ZERO)
            return self.recall(SESSIONS['claude'], 'claude', 'P4-deleted', [], outcome='empty',
                               reason=smoke.SELECTED_ZERO)
        cards = [change['added'], change['changed']['after']] if served else []
        extra = {} if served else {'outcome': 'empty', 'reason': smoke.SELECTED_ZERO}
        return self.recall(SESSIONS['claude'], 'claude', 'P4', cards, **extra)


class Verdict(FixtureCase):
    def setUp(self):
        super().setUp()
        self.tree = self.home / 'tree'
        self.plan = smoke_fixture.build(self.tree, cards=6, run_id='feed01')
        self.rows = Rows(self.plan)

    def status(self, plan=None, rows=None, sessions=SESSIONS, **records):
        result = smoke.judge(plan or self.plan, self.rows.rows if rows is None else rows, sessions, **records)
        return {row['id']: row['status'] for row in result['items']}, result

    def test_a_complete_run_passes_every_judged_item(self):
        after = smoke_fixture.delta(self.tree, self.plan)
        self.rows.sync(after)
        statuses, result = self.status(
            after, model_url={'state': 'fetched', 'sha256': 'a' * 64, 'expected': 'a' * 64, 'size': 5},
            identity={'different': [], 'versions': ['1.1.0'], 'files': 3},
            aged=aged_record([35000, 35100, 34900], [900, 910, 890]))
        self.assertTrue(result['valid'])
        self.assertEqual(set(statuses.values()), {smoke.PASS}, statuses)
        self.assertEqual(len(statuses), 10)
        self.assertNotIn('Q1 RS-AGED', statuses)  # Q1 is informational, outside the judged items
        self.assertEqual([(row['id'], row['status']) for row in result['informational']],
                         [('Q1 RS-AGED', smoke.PASS)])
        self.assertIn('| RS-SYNC | PASS |', smoke.gate_table(result))

    def test_a_missing_recall_row_or_another_card_hash_fails_the_recall(self):
        rows = [row for row in self.rows.rows
                if not (row['event'] == 'recall' and row['session'] == SESSIONS['codex'])]
        statuses, _ = self.status(rows=rows)
        self.assertEqual((statuses['RS-RECALL-codex'], statuses['RS-RECALL-claude']), (smoke.FAIL, smoke.PASS))
        changed = copy.deepcopy(self.rows.rows)
        next(row for row in changed if row['event'] == 'recall')['cards'][0]['sha'] = 'f' * 64
        self.assertEqual(self.status(rows=changed)[0]['RS-RECALL-claude'], smoke.FAIL)

    def test_partial_search_requires_the_target_card_to_pass(self):
        rows = copy.deepcopy(self.rows.rows)
        row = next(row for row in rows if row['event'] == 'recall')
        row['semantic'] = 'partial'
        self.assertEqual(self.status(rows=rows)[0]['RS-RECALL-claude'], smoke.PASS)
        row['cards'][0]['sha'] = 'f' * 64
        self.assertEqual(self.status(rows=rows)[0]['RS-RECALL-claude'], smoke.FAIL)
        row.update(outcome='empty', reason=smoke.SELECTED_ZERO, cards=[])
        self.assertEqual(self.status(rows=rows)[0]['RS-RECALL-claude'], smoke.FAIL)

    def test_an_unfinished_semantic_search_or_another_hosts_rows_fail(self):
        deferred = copy.deepcopy(self.rows.rows)
        next(row for row in deferred if row['event'] == 'recall')['semantic'] = 'deferred_deadline'
        self.assertEqual(self.status(rows=deferred)[0]['RS-RECALL-claude'], smoke.FAIL)
        # The codex session id is known and started, but only the claude session recalled.
        other = [row for row in self.rows.rows
                 if not (row['event'] == 'recall' and row['session'] == SESSIONS['codex'])]
        statuses, _ = self.status(rows=other)
        self.assertEqual((statuses['RS-RECALL-codex'], statuses['RS-HOSTENV']), (smoke.FAIL, smoke.FAIL))
        short = copy.deepcopy(self.rows.rows)
        [row for row in short if row['event'] == 'recall' and row.get('queryChunks')][0]['queryChunks'] = 1
        self.assertEqual(self.status(rows=short)[0]['RS-RECALL-claude'], smoke.FAIL)

    def test_a_real_zero_card_choice_passes_and_a_second_prompt_need_not_repeat_the_first_card(self):
        zero = copy.deepcopy(self.rows.rows)
        row = next(row for row in zero if row['event'] == 'recall')
        row.update(outcome='empty', reason=smoke.SELECTED_ZERO, cards=[])
        statuses, _ = self.status(rows=zero)
        self.assertEqual(statuses['RS-RECALL-claude'], smoke.PASS)
        # P2 targets another card: the first prompt's card is absent from it and that is expected.
        self.assertEqual(self.status()[0]['RS-RECALL-claude'], smoke.PASS)

    def test_a_repeated_card_or_no_exclusion_fails_the_repeat_check(self):
        self.assertEqual(self.status()[0]['RS-DEDUP'], smoke.PASS)
        repeated = copy.deepcopy(self.rows.rows)
        first, second = [row for row in repeated if row['event'] == 'recall'
                         and row['session'] == SESSIONS['claude']
                         and row['prompt']['sha256'] == self.plan['prompts']['P1']['sha256']]
        second.update(cards=list(first['cards']), outcome='served')
        self.assertEqual(self.status(rows=repeated)[0]['RS-DEDUP'], smoke.FAIL)
        second.update(cards=[], sessionExcluded=0)
        self.assertEqual(self.status(rows=repeated)[0]['RS-DEDUP'], smoke.FAIL)

    def test_sync_needs_the_time_of_the_change_and_ignores_the_passes_before_it(self):
        after = smoke_fixture.delta(self.tree, self.plan)
        # Only the onboarding's pass and publish exist; P4 is asked and nothing is served.
        self.rows.add('wake.sync', outcome='indexed', ms=900)
        self.rows.add('index.publish', outcome='published')
        mark = self.rows.add('gate', host='claude', session=SESSIONS['claude'], outcome='ok')['ts']
        self.rows.plan = after
        for name in ('P4-added', 'P4-changed', 'P4-deleted'):
            self.rows.recall(SESSIONS['claude'], 'claude', name, [], outcome='empty', reason=smoke.SELECTED_ZERO)
        self.assertIsNone(after['delta'].get('afterTs'))
        sync = lambda: next(row for row in self.status(after)[1]['items'] if row['id'] == 'RS-SYNC')
        self.assertEqual((sync()['status'], sync()['note']),
                         (smoke.NOT_RUN, 'the time of the change was not recorded'))
        after['delta']['afterTs'] = mark
        self.assertEqual((sync()['status'], sync()['note']), (smoke.FAIL, 'wake.sync absent'))
        # A row at the very time of the change is not after it.
        self.assertFalse(smoke._since_change({'ts': mark}, self.rows.rows, after))
        self.assertTrue(smoke._since_change({'ts': stamp(len(self.rows.rows))}, self.rows.rows, after))

    def test_sync_fails_on_a_failed_pass_and_leaves_cards_unjudged_when_nothing_is_served(self):
        self.assertEqual(self.status()[0]['RS-SYNC'], smoke.NOT_RUN)
        after = smoke_fixture.delta(self.tree, self.plan)
        failed = Rows(self.plan)
        failed.sync(after, outcome='failed')
        self.assertEqual(self.status(after, failed.rows)[0]['RS-SYNC'], smoke.FAIL)
        quiet = Rows(self.plan)
        quiet.sync(after, served=False)
        statuses, result = self.status(after, quiet.rows)
        self.assertEqual(statuses['RS-SYNC'], smoke.PASS)
        self.assertIn('cards NOT RUN', next(row['note'] for row in result['items'] if row['id'] == 'RS-SYNC'))
        # With a time read before the commit, a pass without a served card proves nothing.
        early = copy.deepcopy(after)
        early['delta']['afterTsBeforeCommit'] = True
        statuses, result = self.status(early, quiet.rows)
        self.assertEqual(statuses['RS-SYNC'], smoke.NOT_RUN)
        self.assertIn('before its commit', next(row['note'] for row in result['items'] if row['id'] == 'RS-SYNC'))
        served = Rows(self.plan)
        served.sync(early)
        self.assertEqual(self.status(early, served.rows)[0]['RS-SYNC'], smoke.PASS)
        stale = Rows(self.plan)
        row = stale.sync(after)
        row['cards'].append({'path': after['delta']['deleted']['path'], 'sha': 'x'})
        row['outcome'] = 'served'
        self.assertEqual(self.status(after, stale.rows)[0]['RS-SYNC'], smoke.FAIL)
        old = Rows(self.plan)
        old.sync(after)
        next(r for r in reversed(old.rows)
             if r.get('event') == 'recall' and r.get('prompt', {}).get('sha256') == after['prompts']['P4-changed']['sha256']
             )['cards'][0]['sha'] = after['delta']['changed']['before']['sha256']
        self.assertEqual(self.status(after, old.rows)[0]['RS-SYNC'], smoke.FAIL)

    def test_an_edit_without_a_posttool_row_fails_and_learning_is_judged_only_when_on(self):
        rows = [row for row in self.rows.rows
                if not (row['event'] == 'posttool' and row['session'] == SESSIONS['codex'])]
        statuses, _ = self.status(rows=rows)
        self.assertEqual((statuses['RS-EDIT-codex'], statuses['RS-EDIT-claude']), (smoke.FAIL, smoke.PASS))
        learning = dict(self.plan, learning=True)
        self.assertEqual(self.status(learning)[0]['RS-EDIT-claude'], smoke.FAIL)
        self.rows.add('learning.capture', session=SESSIONS['claude'], outcome='stored')
        self.assertEqual(self.status(learning)[0]['RS-EDIT-claude'], smoke.PASS)

    def test_a_host_without_its_session_start_row_is_blocked_not_failed(self):
        rows = [row for row in self.rows.rows if row.get('session') != SESSIONS['codex']]
        statuses, _ = self.status(rows=rows)
        self.assertEqual((statuses['RS-RECALL-codex'], statuses['RS-EDIT-codex']), (smoke.BLOCKED, smoke.BLOCKED))
        self.assertEqual((statuses['RS-RECALL-claude'], statuses['RS-HOSTENV']), (smoke.PASS, smoke.PASS))
        self.assertNotIn(smoke.FAIL, statuses.values())

    def test_the_aged_install_leaves_the_device_item_unrun_when_devices_are_equal(self):
        record = aged_record([30000, 30100, 29900], [900, 910, 890], stored=7, live=7,
                             stage={'pinMs': 880})
        row = smoke.judge_aged(record)
        self.assertEqual(row['status'], smoke.FAIL)
        self.assertIn('pinMs p50 880', row['note'])
        self.assertIn('dev NOT RUN', row['note'])
        record['after'][0]['pinMs'] = 18
        self.assertEqual(smoke.judge_aged(record)['status'], smoke.PASS)
        self.assertEqual(smoke.judge_aged(None)['status'], smoke.NOT_RUN)

    def _aged_record(self, before_ms, after_ms, *, before_outcome='indexed', after_outcome='indexed',
                     extra_after=None):
        return aged_record([(before_outcome, ms) for ms in before_ms],
                           [(after_outcome, ms) for ms in after_ms], extra_after=extra_after)

    def test_sync_time_is_recorded_but_never_decides_q1(self):
        jitter = smoke.judge_aged(self._aged_record([2040, 2057, 2080], [2050, 2066, 2095]))
        self.assertEqual(jitter['status'], smoke.PASS, jitter)
        sync = jitter['sync']
        self.assertTrue(sync['informational'])
        self.assertEqual((sync['beforeMs'], sync['afterMs'], sync['limitMs'], sync['overLimit']),
                         (2057, 2066, 2262.7, False))
        self.assertEqual((sync['beforeSamples'], sync['afterSamples']), (3, 3))
        # An artificially slowed sync is reported, not judged.
        slow = smoke.judge_aged(self._aged_record([2040, 2057, 2080], [2340, 2350, 2360]))
        self.assertEqual(slow['status'], smoke.PASS, slow)
        self.assertTrue(slow['sync']['overLimit'])
        self.assertIn('limit 2262.7 ms, over (informational)', slow['note'])
        # Fewer than three samples a side leave the comparison out and the verdict alone.
        short = smoke.judge_aged(self._aged_record([2057], [3500]))
        self.assertEqual(short['status'], smoke.PASS, short)
        self.assertIsNone(short['sync']['limitMs'])
        self.assertIn('sync samples 1 before, 1 after (informational', short['note'])

    def test_after_edits_fail_on_a_failed_pass_or_an_edit_that_never_reached_the_head(self):
        failed_after = smoke.judge_aged(self._aged_record(
            [2040, 2057, 2080], [2050, 2066, 2095], extra_after=lambda phase: phase.edit(('failed', 100))))
        self.assertEqual(failed_after['status'], smoke.FAIL, failed_after)
        self.assertIn('after sync failed (1)', failed_after['note'])
        self.assertIn('the edit was not indexed (1)', failed_after['note'])
        progress_only = smoke.judge_aged(self._aged_record([2040], [2050, 2066], after_outcome='progress'))
        self.assertEqual(progress_only['status'], smoke.FAIL, progress_only)
        self.assertIn('the edit was not indexed (2)', progress_only['note'])
        # A failed pass of another wake fails the phase even when every edit reached the head.
        def unrelated(phase):
            phase.sync(30, 'failed')
        other_failed = smoke.judge_aged(self._aged_record([2040], [2050], extra_after=unrelated))
        self.assertEqual(other_failed['status'], smoke.FAIL, other_failed)
        self.assertNotIn('not indexed', other_failed['note'])
        # Failures before the update are noted only.
        failed_before = smoke.judge_aged(self._aged_record([2040, 2057], [2050, 2066], before_outcome='failed'))
        self.assertEqual(failed_before['status'], smoke.PASS, failed_before)
        self.assertIn('before sync failed (2)', failed_before['note'])
        self.assertIn('before edit not indexed (2)', failed_before['note'])

    def test_each_edit_needs_its_own_arrival_not_the_last_head(self):
        # Review r5 input 3: E2 rewrites the file without E1's paragraph and the head holds
        # the final bytes. E1 is judged by its own record, never by the final head.
        def phase_with(first):
            phase = AgedPhase('A')
            phase.prompt(1, applied=first)
            if first:
                phase.sync(500, 'progress')  # E1's bytes never reach a generation
            phase.prompt(2)
            phase.sync(500)
            return phase
        check = smoke.aged_edit_check(phase_with(True).record())
        self.assertEqual((check['states'], check['timeouts']), ({'timeout': 1, 'arrived': 1}, 1))
        record = aged_record([500], [500])
        record['afterSync'] = phase_with(True).record()
        self.assertEqual(smoke.judge_aged(record)['status'], smoke.FAIL)
        # The same with E1's attempt record lost: no evidence, never PASS.
        lost = phase_with(None).record()
        self.assertEqual(smoke.aged_edit_check(lost)['states'], {'not_reached': 1, 'arrived': 1})
        record['afterSync'] = lost
        self.assertEqual(smoke.judge_aged(record)['status'], smoke.BLOCKED)
        # E1 that reached the head before E2 removed its paragraph counts by its own arrival.
        phase = AgedPhase('A')
        phase.prompt(1)
        phase.sync(500)
        phase.prompt(2, writes='only-E2')
        phase.sync(510)
        self.assertEqual(smoke.aged_edit_check(phase.record())['states'], {'arrived': 2})

    def test_an_arrival_must_be_new_bytes_in_the_pinned_view(self):
        def judged(change):
            record = aged_record([500], [500, 510])
            change(record['afterSync'])
            return smoke.judge_aged(record)
        last = lambda sync: sync['edits'][-1]  # noqa: E731
        cases = (
            (lambda sync: last(sync)['arrival'].update(view='view-2'), 'unproven 1'),
            (lambda sync: last(sync).update(revision=last(sync)['pre']['head']['sha']), 'unproven 1'),
            (lambda sync: last(sync).update(revision=last(sync)['pre']['sha']), 'unproven 1'),
            (lambda sync: last(sync).pop('arrival'), 'unproven 1'),
            (lambda sync: last(sync).update(state='already_in_store'), 'already_in_store 1'),
            (lambda sync: last(sync).update(state='mark_present'), 'mark_present 1'),
            (lambda sync: last(sync).update(state='unobservable'), 'unobservable 1'),
            (lambda sync: last(sync).update(state='no_edit'), 'no_edit 1'),
            (lambda sync: sync.update(view=None, viewError='views_for_the_checkout_2'), 'views_for_the_checkout_2'),
            (lambda sync: sync.update(edits=[]), 'no edit was recorded'),
            (lambda sync: sync.pop('log'), 'not recorded'),
            # Review r6: an arrival at an earlier head or time than the edit's starting point,
            # the starting head's own generation, or a start before the previous edit's arrival.
            (lambda sync: (last(sync)['pre']['head'].update(ordinal=10),
                           last(sync)['arrival'].update(ordinal=9, at='2026-11-21T00:00:00.000Z')), 'unproven 1'),
            (lambda sync: last(sync)['arrival'].update(at='2026-11-21T00:00:00.000Z'), 'unproven 1'),
            (lambda sync: last(sync)['arrival'].update(at='t'), 'unproven 1'),
            (lambda sync: last(sync)['arrival'].update(generation=last(sync)['pre']['head']['generation']),
             'unproven 1'),
            (lambda sync: last(sync)['pre']['head'].update(ordinal=sync['edits'][0]['arrival']['ordinal'] - 1),
             'unproven 1'),
            # Review r6 P1: a record of another attempt, prompt or mark never stands for this plan's edit.
            (lambda sync: last(sync).update(attempt='a2'), 'attempt_mismatch 1'),
            (lambda sync: last(sync).update(planAttempt='a2'), 'attempt_mismatch 1'),
            (lambda sync: last(sync).update(promptSha256='0' * 64), 'attempt_mismatch 1'),
            (lambda sync: last(sync).update(mark='AGEDAE2Ta2'), 'attempt_mismatch 1'),
            (lambda sync: sync.update(attempt='a2'), 'attempt_mismatch 2'),
            (lambda sync: sync.update(attempt=None), 'attempt_mismatch 2'),
            (lambda sync: sync.update(unplanned=['A-E9']), 'not plan edits: A-E9'),
        )
        for change, reason in cases:
            row = judged(change)
            self.assertEqual(row['status'], smoke.BLOCKED, (reason, row))
            self.assertIn(reason, row['note'])
        # A timed-out edit fails even next to missing evidence.
        record = aged_record([500], [500, 510])
        record['afterSync']['edits'][0].update(state='timeout')
        record['afterSync']['edits'][1].update(state='unobservable')
        self.assertEqual(smoke.judge_aged(record)['status'], smoke.FAIL)
        # A timeout recorded by another attempt is not this plan's edit: blocked, not failed.
        record['afterSync']['edits'][0].update(attempt='a0')
        self.assertEqual(smoke.judge_aged(record)['status'], smoke.BLOCKED)

    def test_an_incomplete_after_log_span_is_blocked_not_zero_failures(self):
        # Review r5 P2: a rotated or partial log cannot show that no pass failed.
        record = aged_record([500], [500])
        record['afterSync']['log'] = {'complete': False, 'reason': 'a log generation after the span start is missing'}
        row = smoke.judge_aged(record)
        self.assertEqual(row['status'], smoke.BLOCKED, row)
        self.assertIn('the log span is incomplete: a log generation', row['note'])
        # A failed row that was read still fails.
        record = aged_record([500], [500], extra_after=lambda phase: phase.sync(30, 'failed'))
        record['afterSync']['log'] = {'complete': False, 'reason': 'unparsable log lines in the span'}
        self.assertEqual(smoke.judge_aged(record)['status'], smoke.FAIL)
        # aged.json without rows after the update is not a run that never happened.
        record = aged_record([500], [500])
        record['after'] = []
        self.assertEqual(smoke.judge_aged(record)['status'], smoke.BLOCKED)
        self.assertEqual(smoke.judge_aged(None)['status'], smoke.NOT_RUN)

    def test_a_broken_sync_reference_never_stops_the_verdict(self):
        # Review r5 P2: a reference interval of the wrong shape once raised IndexError.
        record = aged_record([500, 510, 520], [500, 510, 520])
        for edit in record['afterSync']['reference']['edits']:
            edit['intervals'] = [[]]
        row = smoke.judge_aged(record)
        self.assertEqual(row['status'], smoke.PASS, row)
        self.assertEqual(row['sync']['afterSamples'], 0)
        record['afterSync']['reference'] = {'edits': 'damaged', 'error': None}
        row = smoke.judge_aged(record)
        self.assertEqual(row['status'], smoke.PASS, row)
        self.assertTrue(row['sync']['informational'])
        self.assertIn('unavailable', row['sync'])
        self.assertIn('sync reference unavailable (informational)', row['note'])

    def test_a_damaged_earlier_attempts_file_leaves_the_reference_unknown(self):
        from scripts import release_smoke_aged as aged_mod
        record_dir = self.home / 'damaged'
        record_dir.mkdir()
        (record_dir / 'aged-OLD1-attempts.json').write_text('{"edits": {"OLD1-E1": {"revis', encoding='utf-8')
        edits = {'NEW1-E1': {'state': 'arrived', 'revision': 'r1', 'intervals': [[3, 'g3']]}}
        reference, error = aged_mod._reference_edits(record_dir, 'NEW1', [('NEW1-E1', {'sha256': 's'})],
                                                     edits, [[[3, 'g3']]])
        self.assertIn('JSONDecodeError', error)
        self.assertEqual((reference[0]['reused'], reference[0]['applied'], reference[0]['intervals']),
                         (None, True, [[3, 'g3']]))
        self.assertEqual(smoke.bind_edit_samples([], reference)[0]['status'], 'not_sent')

    def test_a_damaged_current_interval_never_stops_the_collection(self):
        # Review r6 P2: the current label's reference interval ``[[]]`` once stopped aged_collect.
        from scripts import release_smoke_aged as aged_mod
        record_dir = self.home / 'damaged-now'
        record_dir.mkdir()
        edits = {'NEW1-E1': {'state': 'arrived', 'revision': 'r1', 'intervals': [[]]},
                 'NEW1-E2': {'state': 'arrived', 'revision': 'r2', 'intervals': [[4, 'g4']]}}
        reference, error = aged_mod._reference_edits(
            record_dir, 'NEW1', [('NEW1-E1', {'sha256': 's1'}), ('NEW1-E2', {'sha256': 's2'})], edits,
            [[[3, 'g3']], [[4, 'g4']]])
        self.assertIn('NEW1-E1 intervals', error)
        self.assertEqual([edit['intervals'] for edit in reference], ['invalid', [[4, 'g4']]])
        rows = [{'event': 'recall', 'prompt': {'sha256': 's1'}, 'seq': 1}]
        self.assertEqual(smoke.bind_edit_samples(rows, reference)[0]['status'], 'ambiguous')

    def statuses(self, phase, **kwargs):
        return [result['status'] for result in
                smoke.bind_edit_samples(phase.rows, phase.recorded_edits(**kwargs))]

    def test_a_reference_sample_is_the_pass_that_opened_the_edit_bytes(self):
        phase = AgedPhase()
        phase.prompt(1)
        phase.hook()
        phase.sync(800, holds='base')  # another wake that scanned before the write: other bytes
        phase.sync(900)                # the pass that opened the edit's bytes
        phase.sync(50, 'unchanged')
        phase.sync(60, holds=phase.source)  # another file's change keeps the bytes
        results = smoke.bind_edit_samples(phase.rows, phase.recorded_edits())
        self.assertEqual((results[0]['status'], results[0]['sync']['ms']), ('bound', 900))
        # A mark-less next edit's pass is never the previous edit's sample.
        phase = AgedPhase()
        phase.prompt(1)
        phase.hook()
        phase.prompt(2, applied=False)
        phase.hook()
        phase.sync(530, holds='other')
        self.assertEqual(self.statuses(phase), ['unlogged', 'no_edit'])

    def test_reverted_bytes_and_a_pass_retention_removed_are_never_samples(self):
        # Review r4 input 1: an attempt writes bytes the run already published.
        phase = AgedPhase()
        phase.prompt(1, writes='X')
        phase.sync(500)
        phase.prompt(2, writes='Y')
        phase.sync(510)
        phase.prompt(3, writes='X')  # back to E1's bytes
        phase.sync(520)
        self.assertEqual(self.statuses(phase), ['ambiguous', 'bound', 'ambiguous'])
        # Review r4 input 2: the pass that opened the bytes ended deferred and logged no indexed
        # row; a later pass of another change keeps them.
        phase = AgedPhase()
        phase.prompt(1)
        phase.sync(500, log=False)
        phase.sync(600, holds=phase.source)
        self.assertEqual(self.statuses(phase), ['unlogged'])
        # The opening generation was removed by store retention.
        phase = AgedPhase()
        phase.prompt(1)
        phase.sync(500)
        self.assertEqual(self.statuses(phase, retained=set()), ['unlogged'])
        # A pass logged before the edit's last prompt is not its sample.
        phase = AgedPhase()
        phase.prompt(1)
        phase.sync(500)
        phase.prompt(1, sent_before=True, applied=False)
        phase.edits[0].update(applied=True, revision=phase.source)
        self.assertEqual(self.statuses(phase), ['unlogged'])

    def test_the_waiter_settles_only_when_the_pinned_head_gets_new_bytes(self):
        # Review r4: a failed pass of another wake once settled the edit early; the waiter
        # reads no log rows. Review r5 input 1: a head already holding the bytes settled it.
        from scripts import release_smoke_aged as aged_mod
        pre = {'sha': 'a', 'head': {'ordinal': 4, 'generation': 'g4', 'sha': 'a'}, 'at': 't0', 'marked': False}

        def wait(*replies, timeout_s=50, pre=pre):
            replies = list(replies)

            class Fake:
                def run(self, command, *, stdin=None, timeout=60):
                    return 0, json.dumps(replies.pop(0)) + '\n', ''
            ticks = iter(range(100))
            return aged_mod._wait_remote_edit_sync(
                Fake(), 'i', {'name': 'A-E1', 'mark': 'm'}, view='view-1', pin=PIN, fixture='f', source='n.md',
                pre=pre, timeout_s=timeout_s, poll_interval_s=0, pause=lambda _s: None,
                clock=lambda: next(ticks))

        def reply(head_sha, *, sha='b', marked=True, ordinal=4, intervals=(), store=True, pin=PIN):
            head = {'ordinal': ordinal, 'generation': 'g%d' % ordinal, 'sha': head_sha} if store else None
            return {'file': {'sha': sha, 'marked': marked}, 'head': head, 'intervals': list(intervals),
                    'at': 't%d' % ordinal, 'pin': pin}
        settled = wait(reply('a'), reply('a'), reply('b', ordinal=5, intervals=[[5, 'g5']]))
        self.assertEqual((settled['settled'], settled['state']), (True, 'arrived'))
        self.assertEqual(settled['attempt']['arrival'], {'view': 'view-1', 'generation': 'g5', 'ordinal': 5, 'at': 't5'})
        self.assertEqual((settled['attempt']['revision'], settled['attempt']['intervals']), ('b', [[5, 'g5']]))
        for last, state in ((reply('a'), 'timeout'), (reply('a', store=False), 'unobservable'),
                            (reply('b', ordinal=5, pin={'error': 'store_unreadable: busy'}), 'unobservable'),
                            (reply('a', sha=None, marked=False), 'unobservable'),
                            (reply('a', sha='a', marked=True), 'no_edit'), (reply('a', marked=False), 'no_edit')):
            late = wait(reply('a'), last, timeout_s=2)
            self.assertEqual((late['settled'], late['outcome'], late['state']), (False, 'timeout', state), last)
        # The head already held the new bytes before the edit, or the view had them earlier.
        already = dict(pre, head={'ordinal': 4, 'generation': 'g4', 'sha': 'b'})
        for res in (wait(reply('b'), pre=already), wait(reply('b', ordinal=6, intervals=[[2, 'g2']]))):
            self.assertEqual((res['settled'], res['state']), (False, 'already_in_store'))
        # Review r6: a replaced store or another selection, checkout or branch is never the edit's
        # evidence, nor is a head that went back before the edit's starting point.
        for changed in (dict(PIN, viewId='view-2'), dict(PIN, branchKey='refs/heads/other'),
                        dict(PIN, rootSha='o' * 64), dict(PIN, install=dict(PIN['install'], storeIno=8)),
                        dict(PIN, install=dict(PIN['install'], storeIncarnation='m'))):
            res = wait(reply('a'), reply('b', ordinal=5, pin=changed))
            self.assertEqual((res['settled'], res['state'], res['attempt']['pinSeen']), (False, 'pin_changed', changed))
        for back in (reply('a', ordinal=3), reply('b', ordinal=3)):
            res = wait(reply('a'), back)
            self.assertEqual((res['settled'], res['state']), (False, 'out_of_order'))

    def test_an_edit_is_not_sent_when_the_state_before_it_cannot_be_read(self):
        from scripts import release_smoke_aged as aged_mod
        sent = []

        def run(reply):
            class Fake:
                def run(self, command, *, stdin=None, timeout=60):
                    return (1, '', 'boom') if reply is None else (0, json.dumps(reply) + '\n', '')
            return aged_mod._run_edit(Fake(), self.home, {'installId': 'i', 'fixture': 'f'}, 'n.md', PIN, 'a1',
                                      'A-E1', {'mark': 'm', 'sha256': 's'}, send=lambda *a, **k: sent.append(1),
                                      screen='s', pause=None, sync_timeout_s=1, poll_interval_s=0, clock=None,
                                      send_kwargs={})
        head = {'ordinal': 1, 'generation': 'g1', 'sha': 'a'}
        for reply, state in ((None, 'unobservable'),
                             ({'file': {'sha': None, 'marked': False}, 'head': head, 'at': 't', 'pin': PIN},
                              'unobservable'),
                             ({'file': {'sha': 'a', 'marked': False}, 'head': None, 'at': 't', 'pin': PIN},
                              'unobservable'),
                             ({'file': {'sha': 'a', 'marked': False}, 'head': head, 'at': 't',
                               'pin': {'error': 'views_for_the_checkout_0'}}, 'unobservable'),
                             ({'file': {'sha': 'a', 'marked': False}, 'head': head, 'at': 't',
                               'pin': dict(PIN, branchKey='refs/heads/other')}, 'pin_changed'),
                             ({'file': {'sha': 'a', 'marked': True}, 'head': head, 'at': 't', 'pin': PIN},
                              'mark_present')):
            row, attempt = run(reply)
            # Every record names the attempt, prompt and mark it was made for.
            self.assertEqual((attempt['attempt'], attempt['promptSha256'], attempt['mark']), ('a1', 's', 'm'))
            self.assertEqual((row['sent'], attempt['state']), (False, state))
        self.assertEqual(sent, [])

    def _remote_helpers(self, install):
        from scripts import release_smoke_aged as aged_mod
        helpers = {}
        exec(compile(aged_mod._READ_REMOTE, 'read-remote', 'exec'), helpers)
        helpers['install_dir'] = lambda _install_id: str(install)
        return helpers

    def test_another_view_head_is_never_the_fixture_view_evidence(self):
        # Review r5 input 2: the selected view lacks the path; another view of the store has X.
        import sqlite3
        install = self.home / 'two-views'
        install.mkdir()
        db = sqlite3.connect(str(install / 'store.sqlite'))
        db.executescript('''
            CREATE TABLE worktrees(worktree_id TEXT, canonical_root TEXT);
            CREATE TABLE views(view_id TEXT, worktree_id TEXT, branch_key TEXT);
            CREATE TABLE s_generations(gen_id TEXT, view_id TEXT, ordinal INTEGER);
            CREATE TABLE s_heads(view_id TEXT, ordinal INTEGER);
            CREATE TABLE s_source_content(content_id INTEGER, source_sha TEXT);
            CREATE TABLE s_source_observations(observation_id INTEGER, content_id INTEGER);
            CREATE TABLE s_sources(view_id TEXT, path TEXT, gen_from INTEGER, gen_to INTEGER, observation_id INTEGER);
            INSERT INTO worktrees VALUES ('w1', '/fixture'), ('w2', '/other');
            INSERT INTO views VALUES ('va', 'w1', 'refs/heads/main'), ('vb', 'w2', 'refs/heads/main');
            INSERT INTO s_generations VALUES ('ga1', 'va', 1), ('gb1', 'vb', 1);
            INSERT INTO s_heads VALUES ('va', 1), ('vb', 1);
            INSERT INTO s_source_content VALUES (1, 'X');
            INSERT INTO s_source_observations VALUES (1, 1);
            INSERT INTO s_sources VALUES ('vb', 'notes/aged.md', 1, NULL, 1);
        ''')
        db.commit()
        db.close()
        helpers = self._remote_helpers(install)
        self.assertEqual(helpers['view_head']('i', 'va', 'notes/aged.md'), {'ordinal': 1, 'generation': 'ga1', 'sha': None})
        self.assertEqual(helpers['view_head']('i', 'vb', 'notes/aged.md')['sha'], 'X')
        self.assertEqual(helpers['intervals_of']('i', 'va', 'notes/aged.md', 'X'), [])
        self.assertEqual(helpers['intervals_of']('i', 'vb', 'notes/aged.md', 'X'), [[1, 'gb1']])
        # The waiter on the fixture view never settles on the other view's X.
        from scripts import release_smoke_aged as aged_mod
        state = helpers['edit_state']

        class Remote:
            def run(self, command, *, stdin=None, timeout=60):
                return 0, json.dumps(dict(state('i', 'va', str(fixture), 'notes/aged.md', 'm'),
                                          file={'sha': 'X', 'marked': True}, pin=PIN)) + '\n', ''
        fixture = self.home / 'two-views-fixture'
        ticks = iter(range(10))
        res = aged_mod._wait_remote_edit_sync(
            Remote(), 'i', {'name': 'A-E1', 'mark': 'm'}, view='va', pin=PIN, fixture=str(fixture),
            source='notes/aged.md',
            pre={'sha': 'base', 'head': {'ordinal': 1, 'generation': 'ga1', 'sha': None}},
            timeout_s=2, poll_interval_s=0, pause=lambda _s: None, clock=lambda: next(ticks))
        self.assertEqual((res['settled'], res['state']), (False, 'timeout'))

    def test_the_log_span_reads_rotated_files_and_names_what_it_cannot_show(self):
        # Review r5 input 4: E1's failed pass rotated into events.jsonl.1 and E2's prompt is live.
        install = self.home / 'rotated'
        install.mkdir()
        helpers = self._remote_helpers(install)

        def line(event, second, **fields):
            return json.dumps({'event': event, 'ts': '2026-11-22T00:00:%02d.000Z' % second, **fields}) + '\n'
        e1 = line('recall', 1, prompt={'sha256': 'e1'})
        failed = line('wake.sync', 2, outcome='failed', ms=5)
        e2 = line('recall', 3, prompt={'sha256': 'e2'})
        indexed = line('wake.sync', 4, outcome='indexed', ms=6, generation='g')

        ended = helpers['parse_ts']('2026-11-22T00:00:03.000Z') + 300

        def span(files, *, now=ended, refused_at_pin=0, refused=None):
            for name in ('events.jsonl.2', 'events.jsonl.1', 'events.jsonl', 'events.refused.json'):
                (install / name).unlink(missing_ok=True)
                if name in files:
                    (install / name).write_text(files[name], encoding='utf-8')
            if refused is not None:
                (install / 'events.refused.json').write_text(json.dumps({'refused': refused}), encoding='utf-8')
            every, log = helpers['read_rows']('i', None, ['event', 'ts', 'prompt', 'outcome', 'ms', 'dropped'])
            return helpers['log_span'](every, log, ['e1', 'e2'], [True, True], {'wake.sync'},
                                       ['event', 'outcome', 'ms'], 300, now, refused_at_pin)[:2]
        rows, gap = span({'events.jsonl.1': e1 + failed, 'events.jsonl': e2 + indexed})
        self.assertIsNone(gap)
        self.assertEqual([row['outcome'] for row in rows], ['failed', 'indexed'])
        # .1 rotated out to .2 and the newer .1 is gone: the span cannot be shown whole.
        _, gap = span({'events.jsonl.2': e1 + failed, 'events.jsonl': e2 + indexed})
        self.assertEqual(gap, 'a log generation after the span start is missing')
        _, gap = span({'events.jsonl': e2 + indexed})
        self.assertEqual(gap, 'a sent edit has no prompt row in the log')
        bad = 'unparsable or unfinished log lines after the span start'
        _, gap = span({'events.jsonl': e1 + '{"event": "wake.sy\n' + e2 + indexed})
        self.assertEqual(gap, bad)
        # Review r6: a short write at the end of the log, after the last row of the span.
        _, gap = span({'events.jsonl': e1 + e2 + indexed + '{"event": "wake.sync", "outcome": "fai'})
        self.assertEqual(gap, bad)
        _, gap = span({'events.jsonl': e1 + e2 + indexed + line('wake.sync', 9, outcome='failed').rstrip('\n')})
        self.assertEqual(gap, bad)
        # A write the product refused leaves no row: its counter moved after the pin.
        _, gap = span({'events.jsonl': e1 + e2 + indexed}, refused=3, refused_at_pin=2)
        self.assertEqual(gap, 'the product refused log writes after the pin (2 -> 3)')
        _, gap = span({'events.jsonl': e1 + e2 + indexed}, refused_at_pin=None)
        self.assertEqual(gap, 'the product log refusal count is unknown')
        # The observation window of the last edit prompt has not ended when the log is read.
        _, gap = span({'events.jsonl': e1 + e2 + indexed}, now=ended - 1)
        self.assertEqual(gap, 'the observation window has not ended')
        if os.getuid() != 0:
            (install / 'events.jsonl.1').write_text(e1, encoding='utf-8')
            (install / 'events.jsonl.1').chmod(0)
            try:
                every, log = helpers['read_rows']('i', None, ['event', 'ts', 'prompt'])
                _, gap, _ = helpers['log_span'](every, log, ['e1'], [True], {'wake.sync'}, ['event'], 300, ended, 0)
            finally:
                (install / 'events.jsonl.1').chmod(0o600)
            self.assertEqual(gap, 'a log file could not be read')
        _, gap = span({'events.jsonl': e1 + e2 + line('wake.sync', 4, outcome='indexed', dropped=2)})
        self.assertEqual(gap, 'the product dropped log lines in the span')
        _, gap = span({})
        self.assertEqual(gap, 'a sent edit has no prompt row in the log')

    def test_one_pass_is_never_two_edits_sample(self):
        phase = AgedPhase()
        phase.prompt(1)
        phase.prompt(2)
        phase.sync(500)
        edits = phase.recorded_edits()
        self.assertEqual([r['status'] for r in smoke.bind_edit_samples(phase.rows, edits)], ['unlogged', 'bound'])
        edits[0]['intervals'] = edits[1]['intervals']
        self.assertEqual([r['status'] for r in smoke.bind_edit_samples(phase.rows, edits)],
                         ['ambiguous', 'ambiguous'])

    def test_the_release_doc_q1_commands_run_with_their_labels(self):
        import re
        from scripts import release_smoke_aged as aged_mod
        text = (ROOT / 'docs' / 'release.md').read_text(encoding='utf-8')
        section = text.split('### Q1 RS-AGED', 1)[1].split('\n### ', 1)[0]
        labels = re.findall(r'--label ([^`\s]+)', section)
        judge = re.search(r'aged-judge --out AGED --before (\S+) --after (\S+) --aged-out', section)
        self.assertTrue(labels and judge, section)
        self.assertEqual(set(labels), {judge.group(1), judge.group(2)})
        self.assertNotEqual(judge.group(1), judge.group(2))
        record = self.home / 'doc-labels'
        record.mkdir()
        cards = smoke_fixture.build(self.home / 'doc-cards', cards=15, run_id='doc01')['cards']
        (record / 'plan.json').write_text(json.dumps({'cards': cards, 'prompts': {}}), encoding='utf-8')
        for label in sorted(set(labels)):
            self.assertEqual(len(aged_mod.aged_prompts(record, label)), 8)

    def test_the_model_address_fails_on_another_hash_or_404_and_blocks_without_network(self):
        expected = {'expected': 'a' * 64}
        for record, status in (({'state': 'fetched', 'sha256': 'b' * 64, **expected}, smoke.FAIL),
                               ({'state': 'not_found', **expected}, smoke.FAIL),
                               ({'state': 'unreachable', **expected}, smoke.BLOCKED),
                               ({'state': 'fetched', 'sha256': 'a' * 64, **expected}, smoke.PASS),
                               (None, smoke.NOT_RUN)):
            self.assertEqual(smoke.judge_model_url(record)['status'], status, record)
        self.assertEqual(smoke.judge_identity({'different': ['a.py'], 'versions': ['1.1.0']})['status'], smoke.FAIL)
        self.assertEqual(smoke.judge_identity({'different': [], 'versions': ['1.0.24', '1.1.0']})['status'], smoke.FAIL)

    def test_a_forbidden_variable_voids_the_whole_run(self):
        statuses, result = self.status(dict(self.plan, forbiddenEnv=['QMD_SANDBOX']))
        self.assertFalse(result['valid'])
        self.assertEqual(set(statuses.values()), {smoke.NOT_RUN})
        self.assertNotIn('Q1 RS-AGED', statuses)
        self.assertEqual(result['informational'][0]['status'], smoke.NOT_RUN)
        self.assertIn('무효', smoke.gate_table(result))

    def test_the_q1_value_never_changes_the_gate_or_the_verdict_exit_code(self):
        # Q1 is judged by the operator from the evidence; the automatic value is informational.
        remote, account = Local(self.home / 'q1-account', {}), self.home / 'q1-account'
        account.mkdir()
        record = self.home / 'q1-record'
        smoke.prepare(remote, record, 'c' * 40, target=str(account / 'smoke' / 'fixture'),
                      build=lambda out, learning: smoke_fixture.build(out, cards=6, run_id='feed11'))
        records = {smoke.PASS: aged_record([35000, 35100, 34900], [900, 910, 890]),
                   smoke.FAIL: aged_record([35000], [900], stage={'pinMs': 999}),
                   smoke.BLOCKED: dict(aged_record([35000], [900]), after=[])}
        # A damaged reference file (a cut write, a null row after the update) records the reference as unavailable.
        damaged = {'partial': json.dumps(records[smoke.PASS])[:40],
                   'null-after-row': json.dumps(dict(records[smoke.PASS], after=[None]))}
        texts = dict({status: json.dumps(aged) for status, aged in records.items()}, **damaged)
        gates, codes, tables = {}, {}, {}
        for status, text in texts.items():
            if status not in damaged:
                self.assertEqual(smoke.judge_aged(records[status])['status'], status)
            for name in ('gate.json', 'gate-after-release.md'):
                (record / name).unlink(missing_ok=True)  # each run writes its own gate files
            (record / 'aged.json').write_text(text, encoding='utf-8')
            with mock.patch.object(smoke, 'Remote', lambda _address: remote), \
                    mock.patch('sys.stdout', new_callable=io.StringIO):
                codes[status] = smoke.main(['verdict', '--remote', 'smoke@host', '--out', str(record),
                                            '--session', 'claude=%s' % SESSIONS['claude'],
                                            '--session', 'codex=%s' % SESSIONS['codex']])
            gates[status] = json.loads((record / 'gate.json').read_text(encoding='utf-8'))
            tables[status] = (record / 'gate-after-release.md').read_text(encoding='utf-8')
            reference = gates[status]['informational']
            self.assertEqual([(row['id'], row['status'], row['informational']) for row in reference],
                             [('Q1 RS-AGED', smoke.BLOCKED if status in damaged else status, True)])
            self.assertEqual('unavailable' in reference[0], status in damaged, reference)
            self.assertNotIn('Q1 RS-AGED', tables[status].split('참고값', 1)[0])
        self.assertEqual(set(codes.values()), {0})
        judged = {status: {key: gate[key] for key in gate if key != 'informational'} for status, gate in gates.items()}
        for status in judged:
            self.assertEqual(judged[status], judged[smoke.PASS], status)
        self.assertNotIn('Q1 RS-AGED', [row['id'] for row in judged[smoke.PASS]['items']])
        self.assertEqual(len({table.split('참고값', 1)[0] for table in tables.values()}), 1)

    def test_time_comes_from_the_rows(self):
        self.assertEqual(smoke.seconds_between({'ts': '2026-11-22T00:00:00Z'},
                                               {'ts': '2026-11-22T00:01:04.5Z'}), 64.5)
        self.assertIsNone(smoke.seconds_between({'ts': 'x'}, {'ts': '2026-11-22T00:00:00Z'}))
        self.assertEqual(smoke.seconds_between({'ts': '2026-11-22T09:00:00+09:00'},
                                               {'ts': '2026-11-22T00:00:01.250000Z'}), 1.25)

    def test_sync_accepts_unchanged_after_indexed_and_codex_notes_explain_shell_or_turn(self):
        after = smoke_fixture.delta(self.tree, self.plan)
        rows = Rows(self.plan)
        rows.sync(after, extra_passes=('unchanged',))
        statuses, _ = self.status(after, rows.rows)
        self.assertEqual(statuses['RS-SYNC'], smoke.PASS)
        failed_after = Rows(self.plan)
        failed_after.sync(after, extra_passes=('failed',))
        self.assertEqual(self.status(after, failed_after.rows)[0]['RS-SYNC'], smoke.FAIL)
        only_unchanged = Rows(self.plan)
        only_unchanged.sync(after, outcome='unchanged')
        self.assertEqual(self.status(after, only_unchanged.rows)[0]['RS-SYNC'], smoke.FAIL)
        # Codex missing posttool and missing SessionStart explain shell edit / first-turn behavior.
        no_posttool = [r for r in self.rows.rows if not (r['event'] == 'posttool' and r['session'] == SESSIONS['codex'])]
        _, res = self.status(rows=no_posttool)
        edit_note = next(item['note'] for item in res['items'] if item['id'] == 'RS-EDIT-codex')
        self.assertIn('shell', edit_note)
        no_codex = [r for r in self.rows.rows if r.get('session') != SESSIONS['codex']]
        _, res = self.status(rows=no_codex)
        codex_note = next(item['note'] for item in res['items'] if item['id'] == 'RS-RECALL-codex')
        self.assertIn('first turn', codex_note)

    def test_sync_supports_legacy_single_p4_plan(self):
        after = smoke_fixture.delta(self.tree, json.loads(json.dumps(self.plan)))
        for key in ('P4-added', 'P4-changed', 'P4-deleted'):
            after['prompts'].pop(key, None)
        token = 'SMKFEED01P4'
        legacy_text = 'legacy ' + token
        after['prompts']['P4'] = {
            'text': legacy_text,
            'sha256': hashlib.sha256(legacy_text.encode('utf-8')).hexdigest(),
            'mark': token,
            'chars': len(legacy_text),
        }
        rows = Rows(after)
        rows.sync(after)
        self.assertEqual(self.status(after, rows.rows)[0]['RS-SYNC'], smoke.PASS)
        with_deleted = Rows(after)
        with_deleted.sync(after)
        with_deleted.rows[-1]['cards'].append(
            {'path': after['delta']['deleted']['path'], 'sha': after['delta']['deleted']['sha256']})
        self.assertEqual(self.status(after, with_deleted.rows)[0]['RS-SYNC'], smoke.FAIL)
        missing_hash = Rows(after)
        missing_hash.sync(after)
        missing_hash.rows[-1]['cards'] = missing_hash.rows[-1]['cards'][:1]
        self.assertEqual(self.status(after, missing_hash.rows)[0]['RS-SYNC'], smoke.FAIL)


class RoundTrip(FixtureCase):
    def remote(self, **env):
        account = self.home / 'account'
        account.mkdir()
        return Local(account, env), account

    def test_the_remote_address_has_no_default(self):
        with self.assertRaises(SystemExit):
            smoke.main(['verdict', '--out', str(self.home / 'record')])
        with self.assertRaises(ValueError):
            smoke.Remote('')

    def test_prepare_ships_the_fixture_and_verdict_copies_only_listed_fields(self):
        remote, account = self.remote()
        record = self.home / 'record'
        fixture = account / 'smoke' / 'fixture'
        plan = smoke.prepare(remote, record, 'c' * 40, target=str(fixture),
                             build=lambda out, learning: smoke_fixture.build(out, cards=6, learning=learning,
                                                                             run_id='feed02'))
        self.assertEqual(plan['forbiddenEnv'], [])
        listed = subprocess.run(['git', '-C', str(fixture), 'ls-files'], capture_output=True, text=True,
                                check=True).stdout.split()
        self.assertEqual(len(listed), 2 + 2 * 6)
        self.assertEqual((record / 'prompt-P1.txt').read_text(), plan['prompts']['P1']['text'])
        # The account already holds event rows: the change records the newest one's time.
        earlier = account / '.local/state/memvane/v2/installs/older'
        earlier.mkdir(parents=True)
        (earlier / 'events.jsonl').write_text(''.join(
            json.dumps({'event': 'recall', 'session': 'older', 'ts': ts}) + '\n'
            for ts in ('2026-11-21T10:00:00Z', '2026-11-21T23:59:59Z', '2026-11-21T09:00:00Z')))
        after = smoke.apply_delta(remote, record)
        self.assertEqual(after['delta']['afterTs'], '2026-11-21T23:59:59Z')
        self.assertEqual(smoke._load_plan(record)['delta']['afterTs'], '2026-11-21T23:59:59Z')
        self.assertFalse((fixture / after['delta']['deleted']['file']).exists())
        self.assertTrue((fixture / after['delta']['added']['file']).is_file())
        status = subprocess.run(['git', '-C', str(fixture), 'status', '--porcelain'], capture_output=True,
                                text=True, check=True).stdout
        self.assertEqual(status, '')
        # The account's event log: the fixture install's rows and another install's.
        rows = Rows(after)
        rows.sync(after)
        for row in rows.rows:
            row.update(install='fixture-install', title='a private title', path='/private/path')
        log = account / '.local/state/memvane/v2/installs'
        for name, content in (('aaaa', [{'event': 'recall', 'session': 'someone-else', 'ts': stamp(0)}]),
                              ('bbbb', rows.rows)):
            (log / name).mkdir(parents=True)
            (log / name / 'events.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in content))
        gate = smoke.verdict(remote, record, SESSIONS)
        statuses = {row['id']: row['status'] for row in gate['items']}
        for name in ('RS-ONBOARD', 'RS-RECALL-claude', 'RS-RECALL-codex', 'RS-DEDUP', 'RS-EDIT-claude',
                     'RS-EDIT-codex', 'RS-SYNC', 'RS-HOSTENV'):
            self.assertEqual(statuses[name], smoke.PASS, (name, gate['items']))
        self.assertEqual((statuses['RS-ID'], statuses['RS-MODELURL'], gate['informational'][0]['status']),
                         (smoke.NOT_RUN,) * 3)
        self.assertNotIn('Q1 RS-AGED', statuses)
        copied = (record / 'events-fixture.jsonl').read_text()
        self.assertNotIn('private', copied)
        self.assertNotIn('someone-else', copied)
        self.assertNotIn(after['prompts']['P1']['text'], copied)
        self.assertEqual(json.loads((record / 'gate.json').read_text())['commit'], 'c' * 40)
        self.assertIn('| RS-SYNC | PASS |', (record / 'gate-after-release.md').read_text())

    def test_prepare_stops_before_shipping_when_the_shell_carries_a_forbidden_variable(self):
        remote, account = self.remote(CLAUDE_SANDBOX='1')
        record = self.home / 'record'
        plan = smoke.prepare(remote, record, 'c' * 40, target=str(account / 'smoke' / 'fixture'),
                             build=lambda out, learning: smoke_fixture.build(out, cards=6, run_id='feed03'))
        self.assertEqual(plan['forbiddenEnv'], ['CLAUDE_SANDBOX'])
        self.assertFalse((account / 'smoke').exists())
        gate = smoke.verdict(remote, record, SESSIONS)
        self.assertFalse(gate['valid'])

    def fake_screen(self, account, mode='ok'):
        """A ``screen`` like 4.00.03 on the account's PATH: a ``-X`` without ``-p`` is ignored with exit 0."""
        tools = account / 'bin'
        tools.mkdir(exist_ok=True)
        state = account / 'screen-state'
        state.mkdir(exist_ok=True)
        (state / 'mode').write_text(mode)
        script = tools / 'screen'
        script.write_text(FAKE_SCREEN.replace('__PYTHON__', sys.executable).replace('__STATE__', str(state)))
        script.chmod(0o700)
        return state

    def prepared(self, mode='ok'):
        account = self.home / 'account'
        account.mkdir()
        # A UTF-8 locale, as on the smoke account.
        remote = Local(account, {'PATH': '%s:%s' % (account / 'bin', os.environ['PATH']),
                                 'LANG': 'en_US.UTF-8', 'LC_ALL': 'en_US.UTF-8'})
        state = self.fake_screen(account, mode)
        record = self.home / 'record'
        plan = smoke.prepare(remote, record, 'c' * 40,
                             build=lambda out, learning: smoke_fixture.build(out, cards=6, run_id='feed04'))
        return remote, account, state, record, plan

    def calls(self, state):
        path = state / 'calls.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []

    def test_the_default_remote_path_is_under_the_account_home(self):
        remote, account, _state, _record, plan = self.prepared()
        self.assertEqual(plan['remoteFixture'], '~/memvane-smoke/feed04/fixture')
        self.assertTrue((account / 'memvane-smoke/feed04/fixture/.git').is_dir())
        self.assertFalse((account / '~').exists())
        self.assertEqual(smoke.rpath('~/a b/c'), '"$HOME"/\'a b/c\'')
        self.assertEqual(smoke.rpath('/tmp/a b'), "'/tmp/a b'")

    def test_a_failed_prepare_is_run_again_with_the_same_record_directory(self):
        remote, account = self.remote()
        record = self.home / 'record'
        build = lambda out, learning: smoke_fixture.build(out, cards=6, run_id='feed05')
        put, remote.put = remote.put, mock.Mock(side_effect=RuntimeError('upload failed'))
        with self.assertRaisesRegex(RuntimeError, 'upload failed'):
            smoke.prepare(remote, record, 'c' * 40, build=build)
        first = json.loads((record / 'plan.json').read_text())
        self.assertFalse(first['shipped'])
        remote.put = put
        again = smoke.prepare(remote, record, 'c' * 40,
                              build=mock.Mock(side_effect=AssertionError('built twice')))
        self.assertEqual((again['cards'], again['shipped']), (first['cards'], True))
        self.assertTrue((account / 'memvane-smoke/feed05/fixture/.git').is_dir())
        with self.assertRaisesRegex(RuntimeError, 'already holds a shipped fixture'):
            smoke.prepare(remote, record, 'c' * 40, build=build)
        # A build that stopped before its plan was written is built again.
        (record / 'plan.json').unlink()
        rebuilt = smoke.prepare(remote, record, 'c' * 40, target=str(account / 'second/fixture'), build=build)
        self.assertTrue(rebuilt['shipped'])

    def test_send_unknown_prompt_raises_clear_system_exit(self):
        remote, _account, _state, record, _plan = self.prepared()
        with self.assertRaises(SystemExit) as caught:
            smoke.send(remote, record, 'claude', 'P4')
        self.assertIn("unknown prompt 'P4'", str(caught.exception))
        self.assertIn('P1', str(caught.exception))

    def test_send_pastes_waits_for_the_paste_then_presses_enter_and_finds_the_row(self):
        remote, account, state, record, plan = self.prepared()
        result = smoke.send(remote, record, 'claude', 'P2', pause=lambda _seconds: None)
        self.assertEqual((result['pasted'], result['submitted'], result['row']), (True, True, True))
        self.assertTrue(smoke.sent(result))
        calls = self.calls(state)
        # Every command names window 0, and Enter comes after the last hardcopy.
        self.assertTrue(all(call['window'] == '0' and call['session'] == 'smoke-claude' for call in calls))
        kinds = [call['command'] for call in calls]
        self.assertEqual(kinds[:3], ['hardcopy', 'readbuf', 'paste'])
        self.assertEqual((kinds.count('stuff'), kinds[-1]), (1, 'stuff'))
        self.assertGreaterEqual(kinds.count('hardcopy'), 3)
        # The session received exactly the planned text: its hash is the plan's.
        submitted = (state / 'submitted').read_bytes()
        self.assertEqual(hashlib.sha256(submitted).hexdigest(), plan['prompts']['P2']['sha256'])
        self.assertNotIn(b'\n', submitted)

    def test_enter_is_not_sent_while_the_paste_is_still_redrawing(self):
        remote, _account, state, record, _plan = self.prepared()
        for name in ('P0', 'P1', 'P2'):
            self.assertTrue(smoke.sent(smoke.send(remote, record, 'claude', name, pause=lambda _s: None)), name)
        self.assertFalse((state / 'early_enter').exists())

    def test_a_short_prompt_is_sent_only_when_its_own_token_is_on_the_window(self):
        # The window changes and settles without showing the pasted text.
        remote, _account, state, record, plan = self.prepared('collapsed')
        for name in ('P0', 'P1', 'P3'):
            self.assertTrue(plan['prompts'][name]['mark'].startswith('SMKFEED04'), name)
            result = smoke.send(remote, record, 'claude', name, pause=lambda _s: None, paste_reads=6)
            self.assertEqual((result['pasted'], result['submitted']), (False, False), name)
        self.assertNotIn('stuff', [call['command'] for call in self.calls(state)])
        # The long prompt has no mark: the settled change is its evidence.
        self.assertIsNone(plan['prompts']['P2']['mark'])
        self.assertTrue(smoke.sent(smoke.send(remote, record, 'claude', 'P2', pause=lambda _s: None)))

    def test_the_prompts_of_two_runs_never_share_a_hash(self):
        first = smoke_fixture.build(self.home / 'one', cards=6, run_id='feed0a')
        second = smoke_fixture.build(self.home / 'two', cards=6, run_id='feed0b')
        for name in ('P0', 'P1', 'P2', 'P3'):
            self.assertNotEqual(first['prompts'][name]['sha256'], second['prompts'][name]['sha256'], name)
            self.assertIn('SMKFEED0A', first['prompts'][name]['text'], name)

    def test_a_prepare_cut_after_its_commit_is_run_again(self):
        remote, account, _state, record, plan = self.prepared()
        saved = smoke._load_plan(record)
        saved['shipped'] = False  # The run ended after the remote commit, before this was written.
        smoke._save(smoke._plan_path(record), saved)
        again = smoke.prepare(remote, record, 'c' * 40,
                              build=mock.Mock(side_effect=AssertionError('built twice')))
        self.assertTrue(again['shipped'])
        log = subprocess.run(['git', '-C', str(account / 'memvane-smoke/feed04/fixture'), 'log', '--oneline'],
                             capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(len(log), 1)

    def seed_events(self, account, *stamps):
        log = account / '.local/state/memvane/v2/installs/earlier'
        log.mkdir(parents=True, exist_ok=True)
        with open(log / 'events.jsonl', 'a') as out:
            for ts in stamps:
                out.write(json.dumps({'event': 'recall', 'session': 'earlier', 'ts': ts}) + '\n')

    def git(self, fixture, *args):
        return subprocess.run(['git', '-C', str(fixture), *args], capture_output=True, text=True,
                              check=True).stdout

    def test_the_change_touches_and_stages_only_its_own_six_paths(self):
        remote, account, _state, record, plan = self.prepared()
        fixture = account / 'memvane-smoke/feed04/fixture'
        self.seed_events(account, '2026-11-21T10:00:00Z')
        # What the project holds by then: host files and the edit a prompt asked for.
        edited = fixture / plan['cards'][2]['source']
        edited.write_text(edited.read_text() + '\nappended by the edit prompt\n')
        for name in ('.claude/settings.local.json', '.memvane/compile/queue.jsonl'):
            (fixture / name).parent.mkdir(parents=True, exist_ok=True)
            (fixture / name).write_text('host file\n')
        after = smoke.apply_delta(remote, record)
        change = after['delta']
        committed = set(self.git(fixture, 'show', '--name-only', '--format=', 'HEAD').split())
        self.assertEqual(committed, {change['added']['source'], change['added']['file'],
                                     change['changed']['after']['source'], change['changed']['after']['file'],
                                     change['deleted']['source'], change['deleted']['file']})
        self.assertIn('appended by the edit prompt', edited.read_text())
        status = self.git(fixture, 'status', '--porcelain').splitlines()
        self.assertEqual(sorted(line[3:] for line in status if line.startswith('??')),
                         ['.claude/', '.memvane/compile/'])
        self.assertEqual([line for line in status if not line.startswith('??')],
                         [' M ' + plan['cards'][2]['source']])
        self.assertFalse((fixture / change['deleted']['file']).exists())

    def test_the_change_is_not_applied_when_no_event_time_can_be_read(self):
        remote, account, _state, record, plan = self.prepared()
        fixture = account / 'memvane-smoke/feed04/fixture'
        head = self.git(fixture, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(RuntimeError, 'no event time'):
            smoke.apply_delta(remote, record)
        self.assertEqual(self.git(fixture, 'rev-parse', 'HEAD'), head)
        self.assertEqual(self.git(fixture, 'status', '--porcelain'), '')
        self.assertIsNone(smoke._load_plan(record)['delta'])

    def test_a_file_the_host_staged_by_itself_is_not_in_the_change_commit(self):
        remote, account, _state, record, _plan = self.prepared()
        fixture = account / 'memvane-smoke/feed04/fixture'
        self.seed_events(account, '2026-11-21T10:00:00Z')
        (fixture / 'notes-by-host.md').write_text('staged by a host session\n')
        self.git(fixture, 'add', '--', 'notes-by-host.md')
        change = smoke.apply_delta(remote, record)['delta']
        committed = set(self.git(fixture, 'show', '--name-only', '--format=', 'HEAD').split())
        self.assertEqual(len(committed), 6)
        self.assertNotIn('notes-by-host.md', committed)
        self.assertIn(change['added']['file'], committed)
        self.assertEqual(self.git(fixture, 'status', '--porcelain').splitlines(), ['A  notes-by-host.md'])

    def test_a_change_cut_before_its_plan_was_saved_is_applied_again(self):
        remote, account, _state, record, _plan = self.prepared()
        fixture = account / 'memvane-smoke/feed04/fixture'
        self.seed_events(account, '2026-11-21T10:00:00Z')
        head = self.git(fixture, 'rev-parse', 'HEAD')
        puts = []

        def cut(local, target, **kwargs):
            puts.append(target)
            if len(puts) == 3:
                raise RuntimeError('upload failed: connection lost')
            return Local.put(remote, local, target, **kwargs)
        with mock.patch.object(remote, 'put', cut), self.assertRaisesRegex(RuntimeError, 'connection lost'):
            smoke.apply_delta(remote, record)
        # The local tree is changed, the plan is not, and nothing is committed.
        self.assertIsNone(smoke._load_plan(record)['delta'])
        self.assertEqual(self.git(fixture, 'rev-parse', 'HEAD'), head)
        change = smoke.apply_delta(remote, record)['delta']
        self.assertEqual(smoke._load_plan(record)['delta'], change)
        self.assertEqual(len(self.git(fixture, 'show', '--name-only', '--format=', 'HEAD').split()), 6)
        for card in (change['added'], change['changed']['after']):
            self.assertEqual(hashlib.sha256((fixture / card['file']).read_bytes()).hexdigest(), card['sha256'])
        self.assertFalse((fixture / change['deleted']['file']).exists())
        self.assertEqual(self.git(fixture, 'status', '--porcelain'), '')
        with self.assertRaisesRegex(ValueError, 'already applied'):
            smoke.apply_delta(remote, record)

    def test_a_time_unreadable_after_the_commit_falls_back_to_the_one_before_it(self):
        remote, account, _state, record, _plan = self.prepared()
        self.seed_events(account, '2026-11-21T10:00:00Z')
        reads = []

        def once(_remote):
            reads.append(1)
            return '2026-11-21T10:00:00Z' if len(reads) == 1 else None
        waits = []
        with mock.patch.object(smoke, 'last_event_time', once):
            change = smoke.apply_delta(remote, record, host='claude', pause=waits.append,
                                       publish_reads=2)['delta']
        self.assertEqual(len(reads), 1 + smoke.AFTER_TS_READS)
        self.assertEqual((change['afterTs'], change['afterTsBeforeCommit']), ('2026-11-21T10:00:00Z', True))
        # The refresh request still went out and was judged by its own rows.
        self.assertEqual((change['syncRequested'], change['syncSeen']), (True, True))
        self.assertEqual(smoke._load_plan(record)['delta'], change)

    def test_the_change_asks_the_host_to_refresh_and_waits_for_its_own_pass_and_publish(self):
        quiet = lambda _seconds: None
        for mode, seen in (('ok', True), ('no_publish', False), ('no_pass', False), ('elsewhere', False)):
            with self.subTest(mode=mode):
                remote, account, state, record, _plan = self.prepared('no_publish' if mode == 'elsewhere' else mode)
                self.seed_events(account, '2026-11-21T10:00:00Z')
                if mode == 'elsewhere':
                    # Another install of the account indexes and publishes meanwhile.
                    other = account / '.local/state/memvane/v2/installs/earlier/events.jsonl'
                    with open(other, 'a') as out:
                        for event, outcome in (('wake.sync', 'indexed'), ('index.publish', 'published')):
                            out.write(json.dumps({'event': event, 'outcome': outcome,
                                                  'ts': '2026-11-23T00:00:00Z'}) + '\n')
                after = smoke.apply_delta(remote, record, host='claude', pause=quiet, publish_reads=3)
                change = after['delta']
                self.assertEqual(change['afterTs'], '2026-11-23T00:00:00Z' if mode == 'elsewhere'
                                 else '2026-11-21T10:00:00Z')
                self.assertNotIn('afterTsBeforeCommit', change)
                self.assertEqual((change['syncRequested'], change['syncSeen']), (True, seen))
                self.assertEqual(smoke._load_plan(record)['delta']['syncSeen'], seen)
                submitted = (state / 'submitted').read_bytes()
                self.assertEqual(hashlib.sha256(submitted).hexdigest(), after['prompts']['PS']['sha256'])
                shutil.rmtree(str(account))
                shutil.rmtree(str(record))

    def test_send_reports_failure_when_the_session_shows_nothing(self):
        remote, _account, state, record, _plan = self.prepared('deaf')
        result = smoke.send(remote, record, 'claude', 'P1', pause=lambda _seconds: None, paste_reads=4)
        self.assertEqual((result['pasted'], result['submitted']), (False, False))
        self.assertFalse(smoke.sent(result))
        self.assertNotIn('stuff', [call['command'] for call in self.calls(state)])

    def test_send_fails_without_the_hook_row_except_for_the_onboarding_prompt(self):
        remote, _account, _state, record, _plan = self.prepared('no_row')
        quiet = lambda _seconds: None
        result = smoke.send(remote, record, 'claude', 'P1', pause=quiet, row_reads=3)
        self.assertEqual((result['pasted'], result['submitted'], result['row']), (True, True, False))
        self.assertFalse(smoke.sent(result))
        first = smoke.send(remote, record, 'claude', 'P0', pause=quiet, row_reads=3)
        self.assertEqual((first['pasted'], first['submitted'], first['row']), (True, True, None))
        self.assertTrue(smoke.sent(first))

    def test_account_prep_records_versions_and_only_the_result_of_a_login_check(self):
        remote, account = self.remote()
        tools = account / 'bin'
        tools.mkdir()
        remote.env['PATH'] = '%s:/usr/bin:/bin' % tools
        fake = tools / 'claude'
        fake.write_text('#!/bin/sh\nif [ "$1" = auth ]; then echo "logged in as person@example.invalid"; else echo "9.9.9 (fake)"; fi\n')
        fake.chmod(0o700)
        version = tools / 'screen'
        version.write_text('#!/bin/sh\necho "Screen version 4.00.03 (FAU) 23-Oct-06"; exit 1\n')
        version.chmod(0o700)
        lines = smoke.account_prep(remote)
        self.assertIn('A2 claude: ok 9.9.9 (fake)', lines)
        self.assertIn('A2 claude login: ok', lines)
        self.assertIn('A2 codex: failed', lines)
        self.assertIn('A2 codex login: failed', lines)
        self.assertIn('A3 screen version: ok Screen version 4.00.03 (FAU) 23-Oct-06', lines)
        self.assertNotIn('example.invalid', '\n'.join(lines))

    def test_installed_files_are_compared_with_the_commit(self):
        remote, account = self.remote()
        installed = account / 'plugin'
        (installed / 'memvane').mkdir(parents=True)
        files = {'package.json': '{"version": "1.1.0"}', 'memvane/a.py': 'a = 1\n'}
        for name, text in files.items():
            (installed / name).write_text(text)
        (installed / '.in_use').write_text('host metadata')
        import hashlib
        tree = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in files.items()}
        record = smoke.installed_identity(remote, 'c' * 40, str(installed), tree=tree)
        self.assertEqual((record['different'], record['versions'], record['files']), ([], ['1.1.0'], 2))
        # A path under the account's home is given with ``~/``.
        self.assertEqual(account, remote.home)
        home = smoke.installed_identity(remote, 'c' * 40, '~/plugin', tree=tree)
        self.assertEqual((home['different'], home['versions'], home['files']), ([], ['1.1.0'], 2))
        # A host's marker directory holds one file per process.
        installed.joinpath('.in_use').unlink()
        installed.joinpath('.in_use').mkdir()
        installed.joinpath('.in_use/4242').write_text('')
        marked = smoke.installed_identity(remote, 'c' * 40, str(installed), tree=tree)
        self.assertEqual((marked['different'], marked['files']), ([], 2))
        (installed / 'memvane/a.py').write_text('a = 2\n')
        (installed / 'extra.py').write_text('')
        record = smoke.installed_identity(remote, 'c' * 40, str(installed), tree=tree)
        self.assertEqual(record['different'], ['extra.py', 'memvane/a.py'])
        self.assertEqual(smoke.judge_identity(record)['status'], smoke.FAIL)

    def test_the_pinned_model_address_is_read_without_its_comment(self):
        url, sha = smoke._model_constants()
        self.assertRegex(url, r'^https://huggingface\.co/[\w.-]+/[\w.-]+/resolve/[0-9a-f]{40}/[\w.-]+\.gguf$')
        self.assertRegex(sha, r'^[0-9a-f]{64}$')

    def test_doc_only_identity_differences_pass_while_product_files_fail(self):
        remote, account = self.remote()
        installed = account / 'plugin'
        (installed / 'docs').mkdir(parents=True)
        files = {'package.json': '{"version": "1.1.1"}', 'docs/ROADMAP.md': 'before\n', 'README.md': 'v1\n'}
        for name, text in files.items():
            (installed / name).write_text(text)
        tree = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in files.items()}
        (installed / 'docs/ROADMAP.md').write_text('after\n')
        (installed / 'README.md').write_text('v2\n')
        doc_only = smoke.installed_identity(remote, 'c' * 40, str(installed), tree=tree)
        self.assertEqual(doc_only['productDifferent'], [])
        self.assertEqual(doc_only['docDifferent'], ['README.md', 'docs/ROADMAP.md'])
        judged = smoke.judge_identity(doc_only)
        self.assertEqual(judged['status'], smoke.PASS)
        self.assertIn('doc-only', judged['note'])
        # A skill doc is still a product file and fails RS-ID.
        (installed / 'skills/setup').mkdir(parents=True)
        (installed / 'skills/setup/SKILL.md').write_text('changed\n')
        product = smoke.installed_identity(remote, 'c' * 40, str(installed), tree=tree)
        self.assertEqual(smoke.judge_identity(product)['status'], smoke.FAIL)

    def test_send_selects_host_specific_edit_prompt_and_waits_past_mid_paste_pause(self):
        remote, _account, state, record, plan = self.prepared()
        codex_edit = smoke.send(remote, record, 'codex', 'P3', pause=lambda _s: None)
        self.assertTrue(smoke.sent(codex_edit))
        self.assertEqual(codex_edit['prompt'], 'P3-codex')
        self.assertEqual(hashlib.sha256((state / 'submitted').read_bytes()).hexdigest(),
                         plan['prompts']['P3-codex']['sha256'])
        (state / 'mode').write_text('mid_pause')
        long_res = smoke.send(remote, record, 'claude', 'P2', pause=lambda _s: None)
        self.assertTrue(smoke.sent(long_res))
        self.assertFalse((state / 'early_enter').exists())


AGED_FAKE_SCREEN = r'''#!__PYTHON__
import datetime, json, os, sys
from pathlib import Path
sys.path.insert(0, '__ROOT__')
from memvane.diagnostics import api as diagnostics_api

STATE = Path('__STATE__')
INSTALL_ROOT = Path('__INSTALL_ROOT__')
FIXTURE = Path('__FIXTURE__')
args = sys.argv[1:]
command, rest = args[args.index('-X') + 1], args[args.index('-X') + 2:]
typed = STATE / 'input'


def setting(name, default):
    path = STATE / name
    return path.read_text(encoding='utf-8').strip() if path.exists() else default


def emit(event, *, after, **fields):
    # The product writes the row; the rows written since the last one (a real sync
    # pass writes its own) then take the time of a clock the account advances per
    # row, so the order of prompt, hook and worker pass does not depend on how fast
    # this machine is.
    diagnostics_api.emit(event, state_root=INSTALL_ROOT, install='__INSTALL_ID__', **fields)
    now = float(setting('clock', '0')) + after
    (STATE / 'clock').write_text(repr(now))
    at = datetime.datetime(2026, 11, 22, tzinfo=datetime.timezone.utc) + datetime.timedelta(seconds=now)
    log = INSTALL_ROOT / 'events.jsonl'
    lines = log.read_text(encoding='utf-8').splitlines()
    for index in range(int(setting('stamped', '0')), len(lines)):
        row = json.loads(lines[index])
        row['ts'] = at.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        lines[index] = json.dumps(row, separators=(',', ':'))
    (STATE / 'stamped').write_text(str(len(lines)))
    log.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def worker_sync(ms, outcome, after):
    # An ``indexed`` pass is the product's real sync pass of the fixture install: the
    # generation it names and the store rows the collector reads are the real writer's.
    previous, generation = setting('head', None), None
    if outcome == 'indexed':
        from types import SimpleNamespace
        from tests.support.sync_harness import run_pass
        result = run_pass(SimpleNamespace(project=SimpleNamespace(root=FIXTURE), provider=None))
        outcome, generation = result.get('state'), result.get('generation')
        if generation:
            (STATE / 'head').write_text(generation)
    emit('wake.sync', after=after, outcome=outcome, ms=ms, host='worker', session=None,
         generation=generation, previousGeneration=previous)
    if outcome == 'indexed':
        emit('index.publish', after=0.01, outcome='published', host='worker', session=None,
             generation=generation)


if command == 'readbuf':
    (STATE / 'buffer').write_bytes(Path(os.path.expanduser(rest[0])).read_bytes())
elif command == 'paste':
    typed.write_bytes((STATE / 'buffer').read_bytes())
    (STATE / 'settling').write_text('1')
elif command == 'hardcopy':
    left = int((STATE / 'settling').read_text()) if (STATE / 'settling').exists() else 0
    (STATE / 'settling').write_text(str(max(0, left - 1)))
    size = typed.stat().st_size if typed.exists() else 0
    shown = typed.read_text(encoding='utf-8')[:400] if typed.exists() else ''
    Path(os.path.expanduser(rest[0])).write_bytes(
        b'\xff\xfe' + ('window %d %d\n%s\n' % (size, left, shown)).encode('utf-8'))
elif command == 'stuff' and typed.exists():
    raw = typed.read_bytes()
    typed.replace(STATE / 'submitted')
    text = raw.decode('utf-8')
    is_edit = 'Edit 도구로' in text
    emit('recall', after=60, outcome='served', ms=20, host='claude', session='aged-sess',
         prompt=diagnostics_api.prompt_fields(text),
         pinMs=999 if is_edit else 14, lexicalMs=9, stillCurrentMs=11,
         title='private title', path='/private/path')
    if is_edit:
        if setting('stray', '') == '1':
            # Another wake's pass lands after the edit prompt: it publishes another file's change.
            with open(FIXTURE / 'notes' / 'other.md', 'a', encoding='utf-8') as handle:
                handle.write('stray change\n')
            worker_sync(600, 'indexed', 1)
        if setting('edit', 'apply') == 'apply':
            source, paragraph = text.split(' ')[2], text.split('문단: ', 1)[1]
            with open(FIXTURE / source, 'a', encoding='utf-8') as handle:
                handle.write('\n' + paragraph + '\n')
            emit('index', after=1, outcome='ok', reason='sync_requested', ms=30, host='claude',
                 session='aged-sess')
            worker_sync(int(setting('sync_ms', '500')), setting('sync_outcome', 'indexed'), 3)
'''


class AgedRoundTrip(FixtureCase):
    """End-to-end aged Q1 collector/writer/judge tests with real diagnostics emit and WAL sqlite."""

    def _setup_remote(self, name='aged'):
        from tests.support.install_builder import build_install
        from tests.support.project import make_project
        # The account is this test's HOME and the fixture is a real selected install's project.
        work = self.home / 'q1' / name
        account, state, record = self.home, work / 'state', work / 'record'
        for d in (state, record, account / 'bin'):
            d.mkdir(parents=True, exist_ok=True)
        project = make_project(self.home, name=name, dirname=name)
        note = project.write_note('notes/aged.md', 'Aged notes.\n')
        project.write_note('notes/other.md', 'Other notes.\n')
        project.write_card('concepts/aged.md', title='Aged', sources=[note], body='Aged card.\n')
        project.commit('fixture')
        install = build_install(self, project)
        install.settle()
        fixture_dir = project.root

        cards = smoke_fixture.build(work / 'cards', cards=15, run_id='aged01')
        plan = {'cards': cards['cards'], 'prompts': {}, 'roles': cards['roles'],
                'remoteFixture': str(fixture_dir), 'installId': install.install_id}
        from scripts.release_smoke_aged import EDIT_CARD
        plan['cards'][EDIT_CARD] = dict(plan['cards'][EDIT_CARD], source='notes/aged.md')
        (record / 'plan.json').write_text(json.dumps(plan), encoding='utf-8')
        (record / 'aged-fixture.json').write_text(
            json.dumps({'installId': install.install_id, 'fixture': str(fixture_dir)}), encoding='utf-8',
        )

        screen_bin = account / 'bin/screen'
        script = (
            AGED_FAKE_SCREEN
            .replace('__PYTHON__', sys.executable)
            .replace('__ROOT__', str(ROOT))
            .replace('__STATE__', str(state))
            .replace('__INSTALL_ROOT__', str(install.state))
            .replace('__INSTALL_ID__', install.install_id)
            .replace('__FIXTURE__', str(fixture_dir))
        )
        screen_bin.write_text(script, encoding='utf-8')
        screen_bin.chmod(0o700)
        env = {key: os.environ[key] for key in ('QMD_SETUP_GUARD_FIXTURE', 'MEMVANE_TEST_RUNTIME_ROOT', 'TMPDIR')}
        remote = Local(account, env={'PATH': f"{account / 'bin'}:{os.environ['PATH']}", **env})
        return remote, account, state, record, install.state, fixture_dir

    def collected(self, remote, state, record, label, *, edits=3, ms='500', **settings):
        from scripts import release_smoke_aged as aged_mod
        (state / 'sync_ms').write_text(ms)
        for name, value in settings.items():
            (state / name).write_text(value)
        aged_mod.aged_prompts(record, label, edits=edits)
        run = aged_mod.aged_run_label(remote, record, label, pause=lambda _s: None, poll_interval_s=0,
                                      sync_timeout_s=0)
        aged_mod.aged_collect(remote, record, label)
        for name in settings:
            (state / name).unlink()
        return run

    def judged_file(self, record, before, after, out_dir=None):
        """Judge the aged.json read back from disk, as Q2's verdict reads it."""
        from scripts import release_smoke_aged as aged_mod
        path = aged_mod.write_aged(record, before, after, out_dir=out_dir)
        self.assertEqual(path, Path(out_dir or record) / 'aged.json')
        return smoke.judge_aged(json.loads(path.read_text(encoding='utf-8')))

    def test_roundtrip_3x3_pass_slow_reported_and_legacy_1x1(self):
        from scripts import release_smoke_aged as aged_mod
        remote, _acc, state, record, _inst, fixture = self._setup_remote('main')

        run_b = self.collected(remote, state, record, 'R1115B')
        self.assertTrue(run_b['ok'], run_b)
        self.assertEqual([p['outcome'] for p in run_b['prompts'][5:]], ['indexed'] * 3)
        col_b = json.loads((record / 'aged-R1115B.json').read_text(encoding='utf-8'))
        self.assertEqual(len([r for r in col_b['rows'] if r.get('event') == 'wake.sync']), 3)
        self.assertNotIn('private', json.dumps(col_b))
        edits_b = col_b['sync']['edits']
        self.assertEqual([e['state'] for e in edits_b], ['arrived'] * 3)
        self.assertTrue(col_b['sync']['view'] and col_b['sync']['log'] == {'complete': True, 'reason': None})
        self.assertEqual({e['arrival']['view'] for e in edits_b}, {col_b['sync']['view']})
        self.assertEqual(len({e['revision'] for e in edits_b}), 3)
        # Each edit started from the previous one's arrival.
        self.assertEqual([e['pre']['head']['generation'] for e in edits_b[1:]],
                         [e['arrival']['generation'] for e in edits_b[:-1]])
        self.assertTrue(all(e['intervals'] for e in col_b['sync']['reference']['edits']))
        # The edit text carries the attempt id, the source path and the edit number.
        attempt_b = json.loads((record / 'aged-R1115B-attempts.json').read_text(encoding='utf-8'))['attempt']
        prompt_b = json.loads((record / 'plan.json').read_text(encoding='utf-8'))['prompts']['R1115B-E2']
        self.assertEqual(prompt_b['mark'], 'AGEDR1115BE2T' + attempt_b)
        self.assertIn('notes/aged.md 파일 2번째 편집', prompt_b['text'])
        self.assertEqual(col_b['prompts']['R1115B-E2'], prompt_b['sha256'])
        self.assertTrue(self.collected(remote, state, record, 'R1116A', ms='520')['ok'])

        res_ok = self.judged_file(record, 'R1115B', 'R1116A')
        self.assertEqual(res_ok['status'], smoke.PASS, res_ok)
        self.assertEqual(res_ok['editsAfter'], {'arrived': 3})
        self.assertEqual((res_ok['sync']['beforeSamples'], res_ok['sync']['afterSamples']), (3, 3))
        self.assertEqual(res_ok['pinMs'], 14)
        self.assertEqual(res_ok['liveDev'], os.stat(fixture).st_dev)
        self.assertIn('dev NOT RUN', res_ok['note'])  # the fixture never moved to another device

        self.collected(remote, state, record, 'R1116S', ms='800')
        res_slow = self.judged_file(record, 'R1115B', 'R1116S')
        self.assertEqual(res_slow['status'], smoke.PASS, res_slow)
        self.assertTrue(res_slow['sync']['overLimit'])

        # Legacy 1+1 (<LABEL>-E without digit suffix) collects and is judged.
        for lbl, ms in (('L1B', '500'), ('L1A', '900')):
            aged_mod.aged_prompts(record, lbl, edits=1)
            plan = json.loads((record / 'plan.json').read_text(encoding='utf-8'))
            plan['prompts'][f'{lbl}-E'] = plan['prompts'].pop(f'{lbl}-E1')
            (record / f'prompt-{lbl}-E1.txt').rename(record / f'prompt-{lbl}-E.txt')
            (record / 'plan.json').write_text(json.dumps(plan), encoding='utf-8')
            (state / 'sync_ms').write_text(ms)
            aged_mod.aged_run_label(remote, record, lbl, pause=lambda _s: None, poll_interval_s=0)
            aged_mod.aged_collect(remote, record, lbl)
        res_1 = self.judged_file(record, 'L1B', 'L1A')
        self.assertEqual(res_1['status'], smoke.PASS, res_1)
        self.assertIsNone(res_1['sync']['limitMs'])

    def test_roundtrip_unrelated_passes_and_undone_edits(self):
        remote, _acc, state, record, _inst, _fix = self._setup_remote('unbound')
        # Every edit prompt is followed by another wake's indexed pass of another file's change.
        run = self.collected(remote, state, record, 'ST01', stray='1')
        self.assertTrue(run['ok'], run)
        # No edit is applied: indexed passes still land, but no edit hook row and no paragraph.
        run = self.collected(remote, state, record, 'NE01', edit='skip', stray='1')
        self.assertFalse(run['ok'])
        self.assertEqual((run['prompts'][-1]['outcome'], run['prompts'][-1]['state']), ('timeout', 'no_edit'))
        res = self.judged_file(record, 'ST01', 'NE01')
        self.assertEqual(res['status'], smoke.BLOCKED, res)
        self.assertIn('edits without an arrival: no_edit 1/not_reached 2', res['note'])
        self.assertEqual(res['editsAfter'], {'no_edit': 1, 'not_reached': 2})
        self.assertEqual((res['sync']['beforeSamples'], res['sync']['afterSamples']), (3, 0))

    def test_roundtrip_an_earlier_attempt_never_stands_for_the_new_prompts(self):
        # Review r6 P1 input: the same label prepared twice; the first attempt's arrivals stay in
        # the attempts file and only the second attempt's prompts reach the session, unapplied.
        from scripts import release_smoke_aged as aged_mod
        remote, _acc, state, record, _inst, _fix = self._setup_remote('again')
        self.assertTrue(self.collected(remote, state, record, 'RB')['ok'])
        self.assertTrue(self.collected(remote, state, record, 'RA')['ok'])
        first = json.loads((record / 'aged-RA-attempts.json').read_text(encoding='utf-8'))
        self.assertEqual([edit['state'] for edit in first['edits'].values()], ['arrived'] * 3)
        aged_mod.aged_prompts(record, 'RA')
        plan = json.loads((record / 'plan.json').read_text(encoding='utf-8'))
        self.assertNotEqual(plan['prompts']['RA-E1']['attempt'], first['attempt'])
        (state / 'edit').write_text('skip')
        for name in ('RA-E1', 'RA-E2', 'RA-E3'):
            self.assertTrue(smoke.sent(aged_mod.aged_send(remote, record, name, pause=lambda _s: None)))
        (state / 'edit').unlink()
        col = aged_mod.aged_collect(remote, record, 'RA')
        self.assertEqual([edit['state'] for edit in col['sync']['edits']], ['attempt_mismatch'] * 3)
        self.assertEqual([edit['recordedState'] for edit in col['sync']['edits']], ['arrived'] * 3)
        res = self.judged_file(record, 'RB', 'RA')
        self.assertEqual(res['status'], smoke.BLOCKED, res)
        self.assertEqual(res['editsAfter'], {'attempt_mismatch': 3})
        # A record copied back over the matched entries is still not this plan's attempt.
        data = json.loads((record / 'aged.json').read_text(encoding='utf-8'))
        for edit, old in zip(data['afterSync']['edits'], first['edits'].values()):
            edit.update(old)
        again = smoke.judge_aged(data)
        self.assertEqual((again['status'], again['editsAfter']), (smoke.BLOCKED, {'attempt_mismatch': 3}))

    def test_roundtrip_failed_and_progress_sync_handling(self):
        remote, _acc, state, record, _inst, _fix = self._setup_remote('failcase')

        run_fb = self.collected(remote, state, record, 'FB01', sync_outcome='failed')
        self.assertFalse(run_fb['ok'])
        self.assertEqual((run_fb['prompts'][-1]['outcome'], run_fb['prompts'][-1]['state']), ('timeout', 'timeout'))
        self.collected(remote, state, record, 'OK01')
        res_fb = self.judged_file(record, 'FB01', 'OK01')
        self.assertEqual(res_fb['status'], smoke.PASS, res_fb)
        self.assertIn('before sync failed (1)', res_fb['note'])
        self.assertIn('before edit not indexed (1)', res_fb['note'])

        self.collected(remote, state, record, 'PG01', sync_outcome='progress')
        res_pg = self.judged_file(record, 'OK01', 'PG01')
        self.assertEqual(res_pg['status'], smoke.FAIL, res_pg)
        self.assertIn('the edit was not indexed (1)', res_pg['note'])

    def test_aged_judge_writes_the_q2_record_that_verdict_reads(self):
        remote, account, state, record, _inst, _fix = self._setup_remote('handoff')
        self.collected(remote, state, record, 'HB01')
        self.collected(remote, state, record, 'HA01', ms='510')
        q2 = self.home / 'q1' / 'handoff' / 'q2-record'
        remote = Local(account)  # Q2 runs in a shell without the fixture's test variables
        smoke.prepare(remote, q2, 'c' * 40, target=str(account / 'smoke' / 'fixture'),
                      build=lambda out, learning: smoke_fixture.build(out, cards=6, run_id='feed09'))
        self.assertEqual(smoke.main(['aged-judge', '--out', str(record), '--before', 'HB01',
                                     '--after', 'HA01', '--aged-out', str(q2)]), 0)
        self.assertFalse((record / 'aged.json').exists())
        gate = smoke.verdict(remote, q2, SESSIONS)
        self.assertNotIn('Q1 RS-AGED', [row['id'] for row in gate['items']])
        aged_item = next(row for row in gate['informational'] if row['id'] == 'Q1 RS-AGED')
        self.assertEqual(aged_item['status'], smoke.PASS, aged_item)
        self.assertEqual((aged_item['sync']['beforeSamples'], aged_item['sync']['afterSamples']), (3, 3))
        self.assertTrue(aged_item['sync']['informational'])
        stored = json.loads((q2 / 'gate.json').read_text(encoding='utf-8'))
        self.assertIn('| Q1 RS-AGED | PASS |', (q2 / 'gate-after-release.md').read_text(encoding='utf-8'))
        self.assertEqual(next(row for row in stored['informational'] if row['id'] == 'Q1 RS-AGED')['status'],
                         smoke.PASS)


# hdiutil on the account: images, where they are attached and which mount points are busy, in a state file.
FAKE_HDIUTIL = r'''#!__PYTHON__
import json, plistlib, sys
from pathlib import Path
STATE = Path('__STATE__')
state = json.loads(STATE.read_text())
args = sys.argv[1:]
with open(str(STATE) + '.calls', 'a') as out:
    out.write(json.dumps(args) + '\n')
nodes = state.setdefault('nodes', {})
if args[0] == 'info':
    if state.get('infoFails'):
        sys.exit(1)
    # As hdiutil lists an APFS image: its whole disk first, the mounted volume later.
    images = [{'image-path': image,
               'system-entities': [{'dev-entry': '/dev/disk%d' % nodes.get(image, 99)},
                                   {'mount-point': point, 'dev-entry': '/dev/disk%ds1' % nodes.get(image, 99)}]}
              for image, point in state['attached'].items()]
    sys.stdout.buffer.write(plistlib.dumps({'images': images}))
elif args[0] == 'create':
    if state.get('createFails'):
        # As a create cut short: a partial image file and a non-zero exit.
        Path(args[-1]).write_text('part')
        sys.stderr.write('hdiutil: create failed - No space left on device\n')
        sys.exit(1)
    Path(args[-1]).write_text('image')
elif args[0] == 'attach':
    if state.get('attachFails'):
        sys.stderr.write('hdiutil: attach failed - no such file\n')
        sys.exit(1)
    state['attached'][args[-1]] = args[args.index('-mountpoint') + 1]
    nodes[args[-1]] = state.get('next', 10)
    state['next'] = nodes[args[-1]] + 1
elif args[0] == 'detach':
    found = [image for image in state['attached'] if args[1] == '/dev/disk%d' % nodes.get(image, 99)]
    if not found:
        sys.stderr.write('hdiutil: detach failed - No such file or directory\n')
        sys.exit(1)
    if state['attached'][found[0]] in state.get('busy', []):
        # As on a Korean account: the error text is localized whatever the locale variables say.
        sys.stderr.write('hdiutil: couldn\'t unmount "disk9" - \ub9ac\uc18c\uc2a4 \uc0ac\uc6a9 \uc911\n')
        sys.exit(16)
    del state['attached'][found[0]]
STATE.write_text(json.dumps(state))
'''

# The device reads and the copy the volume script makes, from the same state file: a path at or under an
# attached image's mount point reports that image's device, its disk nodes that device, and a ``foreign``
# mount point another volume's. ``copyFails`` stops the copy half way; ``detachDuringCopy`` detaches the
# fixture image right after the copy.
VOLUME_PROBE = r'''
_STATE = __STATE__
_real_mount_dev, _real_copy_tree = mount_dev, copy_tree

def _image_dev(image):
    return 1000 + sum(map(ord, os.path.basename(image)))

def mount_dev(path):
    state = json.load(open(_STATE))
    real = os.path.realpath(path)
    if real in state.get('foreign', []):
        return 777
    for image, point in state['attached'].items():
        point = os.path.realpath(point)
        if real == point or real.startswith(point + os.sep):
            return _image_dev(image)
    return _real_mount_dev(path)

def node_rdev(entry):
    number = re.fullmatch(r'/dev/disk(\d+)(s\d+)?', entry).group(1)
    for image, known in json.load(open(_STATE)).get('nodes', {}).items():
        if str(known) == number:
            return _image_dev(image)
    raise OSError('no such disk node %s' % entry)

def copy_tree(source, target):
    state = json.load(open(_STATE))
    if state.get('copyFails'):
        os.makedirs(target)
        shutil.copy2(os.path.join(source, 'a.md'), target)
        raise OSError(28, 'No space left on device')
    _real_copy_tree(source, target)
    if state.get('detachDuringCopy'):
        state['attached'] = {}
        json.dump(state, open(_STATE, 'w'))
'''

# ``screen -ls`` as GNU screen prints it, exiting 1 with and without sessions; the session file lists the
# pids, an empty one none, and a missing one makes the listing unreadable. ``swapOnLs`` gives every attached
# image a new disk node while the listing runs (a volume attached again between two reads).
VOLUME_FAKE_SCREEN = r'''#!__PYTHON__
import json, sys
from pathlib import Path
STATE, SESSIONS = Path('__STATE__'), Path('__SESSIONS__')
if sys.argv[1:2] != ['-ls']:
    sys.exit(0)
state = json.loads(STATE.read_text())
if state.get('swapOnLs'):
    state['nodes'] = {image: number + 50 for image, number in state.get('nodes', {}).items()}
    state['swapOnLs'] = False
    STATE.write_text(json.dumps(state))
if not SESSIONS.exists():
    sys.stderr.write('Cannot make directory /tmp/screens: Permission denied\n')
    sys.exit(1)
pids = SESSIONS.read_text().split()
if not pids:
    print('No Sockets found in /tmp/screens.\n')
    sys.exit(1)
print('There is a screen on:' if len(pids) == 1 else 'There are screens on:')
for pid in pids:
    print('\t%s.aged-claude\t(Detached)' % pid)
print('%d Socket%s in /tmp/screens.\n' % (len(pids), '' if len(pids) == 1 else 's'))
sys.exit(1)
'''


class AgedSetup(FixtureCase):
    """aged-volume and aged-bundle against a local stand-in account with fake hdiutil, screen and claude."""

    def setUp(self):
        super().setUp()
        self.account = self.home / 'account'
        (self.account / 'bin').mkdir(parents=True)
        self.state = self.home / 'hdiutil.json'
        self.state.write_text(json.dumps({'attached': {}}))
        self.sessions = self.home / 'sessions'
        self.sessions.write_text('')
        for name, text in (('hdiutil', FAKE_HDIUTIL), ('screen', VOLUME_FAKE_SCREEN)):
            path = self.account / 'bin' / name
            path.write_text(text.replace('__PYTHON__', sys.executable).replace('__STATE__', str(self.state))
                            .replace('__SESSIONS__', str(self.sessions)))
            path.chmod(0o700)
        self.remote = Local(self.account, {'PATH': '%s:%s' % (self.account / 'bin', os.environ['PATH'])})
        self.record = self.home / 'record'
        self.record.mkdir()
        self.images = self.account / 'images'
        self.images.mkdir()

    def hd(self, **changes):
        state = json.loads(self.state.read_text())
        state.update(changes)
        self.state.write_text(json.dumps(state))
        return state

    def calls(self):
        path = Path(str(self.state) + '.calls')
        return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []

    def volume(self, action, **kwargs):
        from scripts import release_smoke_aged as aged_mod
        probe = VOLUME_PROBE.replace('__STATE__', repr(str(self.state)))
        return aged_mod.aged_volume(self.remote, self.record, action, probe=probe, **kwargs)

    def shipped(self):
        fixture = self.account / 'memvane-smoke' / 'run1' / 'fixture'
        fixture.mkdir(parents=True)
        (fixture / 'a.md').write_text('a\n')
        (fixture / 'sub').mkdir()
        (fixture / 'sub' / 'b.md').write_text('b\n')
        (self.record / 'plan.json').write_text(json.dumps({'shipped': True, 'remoteFixture': '~/memvane-smoke/run1/fixture',
                                                           'prompts': {}, 'cards': []}))
        return fixture

    def created(self):
        self.shipped()
        result = self.volume('create', images=str(self.images), name='mvx')
        self.assertTrue(result['ok'], result)
        return result

    def leftovers(self):
        return sorted(path.name for path in self.record.iterdir() if path.name.endswith('.tmp'))

    def snapshot(self):
        """Every path of the stand-in account but its tools, with a file's bytes: equal snapshots mean no path
        was removed, added or rewritten."""
        found = {}
        for top, dirs, files in os.walk(str(self.account)):
            dirs[:] = [name for name in dirs if top != str(self.account) or name != 'bin']
            for name in dirs + files:
                path = os.path.join(top, name)
                rel = os.path.relpath(path, str(self.account))
                found[rel] = ('link' if os.path.islink(path) else 'dir' if os.path.isdir(path)
                              else Path(path).read_bytes())
        return found

    def assert_left_as_is(self, result, reason, *paths):
        """A stop that changed nothing and names ``paths`` for the operator."""
        self.assertFalse(result['ok'])
        self.assertEqual(result['stopped']['reason'], reason)
        self.assertEqual(sorted(result['stopped']['paths']), sorted(str(path) for path in paths))
        self.assertIn('clean them up yourself', result['stopped']['guide'])

    def test_create_moves_the_shipped_fixture_onto_its_attached_volume(self):
        fixture = self.shipped()
        result = self.volume('create', images=str(self.images), name='mvx')
        self.assertTrue(result['ok'], result)
        self.assertEqual((result['fixture']['state'], result['spacer']['state']), ('attached', 'detached'))
        moved = self.images / 'mvx' / 'fixture'
        self.assertEqual(((moved / 'a.md').read_text(), (moved / 'sub' / 'b.md').read_text()), ('a\n', 'b\n'))
        self.assertEqual([path.name for path in (self.images / 'mvx').iterdir()], ['fixture'])
        plan = json.loads((self.record / 'plan.json').read_text())
        self.assertEqual(plan['remoteFixture'], str(moved))
        volume = json.loads((self.record / 'aged-volume.json').read_text())
        # The shipped fixture stays, renamed beside where it was, for the operator to delete.
        kept = fixture.parent / ('.fixture-moved-' + volume['token'])
        self.assertEqual([path.name for path in fixture.parent.iterdir()], [kept.name])
        self.assertEqual(((kept / 'a.md').read_text(), (kept / 'sub' / 'b.md').read_text()), ('a\n', 'b\n'))
        self.assertEqual({key: volume[key] for key in ('images', 'name', 'created', 'source')},
                         {'images': str(self.images), 'name': 'mvx', 'created': True,
                          'source': '~/memvane-smoke/run1/fixture'})
        self.assertEqual((self.images / 'mvx.sparseimage.aged-owner').read_text().strip(), volume['token'])
        made = json.loads((self.images / 'mvx.sparseimage.aged-made').read_text())
        self.assertEqual((made['token'], made['ino']), (volume['token'], (self.images / 'mvx.sparseimage').stat().st_ino))
        self.assertEqual(self.leftovers(), [])
        with self.assertRaises(ValueError):
            self.volume('create', images=str(self.images), name='mvx')

    def test_create_stops_before_the_move_when_the_attach_fails_and_resumes(self):
        fixture = self.shipped()
        self.hd(attachFails=True)
        result = self.volume('create', images=str(self.images), name='mvx')
        self.assertFalse(result['ok'])
        self.assertEqual((result['stopped']['step'][0], result['stopped']['reason']), ('attached', 'failed'))
        self.assertTrue((fixture / 'a.md').is_file())
        self.assertFalse((self.images / 'mvx' / 'fixture').exists())
        self.assertEqual(json.loads((self.record / 'plan.json').read_text())['remoteFixture'],
                         '~/memvane-smoke/run1/fixture')
        with self.assertRaises(ValueError):
            self.volume('age')  # create did not finish
        # The state of volumes whose create did not finish can still be read.
        self.assertEqual(self.volume('state')['fixture']['state'], 'detached')
        self.hd(attachFails=False)
        self.assertTrue(self.volume('create')['ok'])
        self.assertTrue((self.images / 'mvx' / 'fixture' / 'a.md').is_file())

    def test_a_new_create_refuses_an_image_it_did_not_create(self):
        fixture = self.shipped()
        (self.images / 'mvx.sparseimage').write_text('another run')
        result = self.volume('create', images=str(self.images), name='mvx')
        self.assertFalse(result['ok'])
        self.assertEqual(result['stopped']['reason'], 'failed')
        self.assertIn('did not create it', result['stopped']['detail'])
        self.assertEqual((self.images / 'mvx.sparseimage').read_text(), 'another run')
        self.assertFalse((self.images / 'mvx.sparseimage.aged-owner').exists())
        self.assertEqual({call[0] for call in self.calls()}, {'info'})
        self.assertTrue(fixture.is_dir())
        # An image another record created is refused too, also on that record's resume.
        (self.images / 'mvx.sparseimage').unlink()
        (self.images / 'mvx.sparseimage.aged-owner').write_text('0123456789abcdef\n')
        result = self.volume('create')
        self.assertIn('belongs to another record', result['stopped']['detail'])
        self.assertEqual({call[0] for call in self.calls()}, {'info'})

    def test_a_resumed_create_reuses_only_the_images_of_its_own_token(self):
        self.shipped()
        self.hd(attachFails=True)
        self.assertFalse(self.volume('create', images=str(self.images), name='mvx')['ok'])
        created = [call for call in self.calls() if call[0] == 'create']
        self.hd(attachFails=False)
        self.assertTrue(self.volume('create')['ok'])
        self.assertEqual([call for call in self.calls() if call[0] == 'create'], created)

    def test_a_create_that_fails_leaves_its_image_for_the_operator(self):
        self.shipped()
        image = self.images / 'mvx.sparseimage'
        self.hd(createFails=True)
        result = self.volume('create', images=str(self.images), name='mvx')
        self.assertFalse(result['ok'])
        self.assertEqual((result['stopped']['step'][0], result['stopped']['reason']), ('create', 'failed'))
        self.assertEqual(image.read_text(), 'part')
        self.assertTrue(Path(str(image) + '.aged-owner').is_file())
        self.assertFalse(Path(str(image) + '.aged-made').exists())
        # The retry cannot tell a partial image from one put there since: it stops and removes nothing.
        self.hd(createFails=False)
        before, calls = self.snapshot(), len(self.calls())
        self.assert_left_as_is(self.volume('create'), 'leftover', image)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual({call[0] for call in self.calls()[calls:]}, {'info'})
        # The operator removes it and runs the same command again.
        image.unlink()
        self.assertTrue(self.volume('create')['ok'])
        self.assertEqual(image.read_text(), 'image')
        self.assertEqual([call[-1] for call in self.calls() if call[0] == 'create'],
                         [str(image), str(image), str(self.images / 'mvxspacer.sparseimage')])

    def test_an_image_without_its_made_record_stops_the_resumed_create_unchanged(self):
        fixture = self.shipped()
        self.hd(attachFails=True)
        self.assertFalse(self.volume('create', images=str(self.images), name='mvx')['ok'])
        image = self.images / 'mvx.sparseimage'
        Path(str(image) + '.aged-made').unlink()  # as a create cut before its made record
        self.hd(attachFails=False)
        before, calls = self.snapshot(), len(self.calls())
        self.assert_left_as_is(self.volume('create'), 'leftover', image)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(image.read_text(), 'image')
        self.assertTrue(fixture.is_dir())
        self.assertEqual({call[0] for call in self.calls()[calls:]}, {'info'})

    def test_a_resumed_create_refuses_an_image_that_is_not_the_one_it_made(self):
        self.shipped()
        self.hd(attachFails=True)
        self.assertFalse(self.volume('create', images=str(self.images), name='mvx')['ok'])
        image = self.images / 'mvx.sparseimage'
        # Made while the image still exists, so it holds another inode on any file system.
        other = self.images / 'other'
        other.write_text('another image')
        os.replace(str(other), str(image))
        self.hd(attachFails=False)
        before, calls = self.snapshot(), len(self.calls())
        self.assert_left_as_is(self.volume('create'), 'leftover', image, str(image) + '.aged-made')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(image.read_text(), 'another image')
        self.assertEqual({call[0] for call in self.calls()[calls:]}, {'info'})

    def test_a_run_cut_between_the_plan_and_the_created_record_keeps_the_fixture(self):
        fixture = self.shipped()
        real = os.replace

        def cut(partial, path):
            if Path(path).name == 'aged-volume.json' and json.loads(Path(partial).read_text()).get('created'):
                raise OSError('cut before the created record')
            real(partial, path)
        with mock.patch('os.replace', cut):
            with self.assertRaisesRegex(OSError, 'cut before'):
                self.volume('create', images=str(self.images), name='mvx')
        moved = self.images / 'mvx' / 'fixture'
        self.assertEqual(json.loads((self.record / 'plan.json').read_text())['remoteFixture'], str(moved))
        volume = json.loads((self.record / 'aged-volume.json').read_text())
        self.assertEqual((volume['created'], volume['source']), (False, '~/memvane-smoke/run1/fixture'))
        kept = fixture.parent / ('.fixture-moved-' + volume['token'])
        self.assertFalse(fixture.exists())
        self.assertTrue(kept.is_dir())
        # A record whose source names the volume fixture itself, or a link to it, stops and changes nothing.
        for source in (str(moved), str(self.account / 'link')):
            if source.endswith('link'):
                os.symlink(str(moved), source)
            self.record.joinpath('aged-volume.json').write_text(json.dumps(dict(volume, source=source)))
            before = self.snapshot()
            result = self.volume('create')
            self.assertFalse(result['ok'])
            self.assertEqual(result['stopped']['reason'], 'overlap')
            self.assertIn('is the volume fixture', result['stopped']['detail'])
            self.assertEqual(self.snapshot(), before)
        self.record.joinpath('aged-volume.json').write_text(json.dumps(volume))
        # The volume fixture and the kept source are the same: the retry finishes and changes no path.
        before = self.snapshot()
        self.assertTrue(self.volume('create')['ok'])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(((moved / 'a.md').read_text(), (moved / 'sub' / 'b.md').read_text()), ('a\n', 'b\n'))
        self.assertTrue(json.loads((self.record / 'aged-volume.json').read_text())['created'])

    def test_a_source_set_aside_and_an_empty_volume_fixture_stop_the_resumed_create_unchanged(self):
        fixture = self.shipped()
        self.hd(attachFails=True)
        self.assertFalse(self.volume('create', images=str(self.images), name='mvx')['ok'])
        self.hd(attachFails=False)
        token = json.loads((self.record / 'aged-volume.json').read_text())['token']
        # As a run cut right after it set the source aside for deletion, with the volume fixture emptied since.
        image, mount = str(self.images / 'mvx.sparseimage'), self.images / 'mvx'
        self.hd(attached={image: str(mount)}, nodes={image: 10}, next=11)
        (mount / 'fixture').mkdir()
        dropped = fixture.parent / ('.fixture-dropped-' + token)
        os.rename(str(fixture), str(dropped))
        before = self.snapshot()
        self.assert_left_as_is(self.volume('create'), 'leftover', dropped, mount / 'fixture')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(((dropped / 'a.md').read_text(), (dropped / 'sub' / 'b.md').read_text()), ('a\n', 'b\n'))
        self.assertFalse(json.loads((self.record / 'aged-volume.json').read_text())['created'])

    def test_a_source_that_is_the_volume_fixture_by_its_inode_alone_stops_unchanged(self):
        fixture = self.shipped()
        self.hd(attachFails=True)
        self.assertFalse(self.volume('create', images=str(self.images), name='mvx')['ok'])
        self.hd(attachFails=False)
        image, mount = str(self.images / 'mvx.sparseimage'), self.images / 'mvx'
        self.hd(attached={image: str(mount)}, nodes={image: 10}, next=11)
        # Two paths of one file: no path comparison matches, only (st_dev, st_ino).
        shutil.rmtree(str(fixture))
        (mount / 'fixture').write_text('one file\n')
        os.link(str(mount / 'fixture'), str(fixture))
        before = self.snapshot()
        self.assert_left_as_is(self.volume('create'), 'overlap', fixture, mount / 'fixture')
        self.assertEqual(self.snapshot(), before)

    def test_the_detach_names_the_disk_node_it_read_again_right_before(self):
        self.created()
        self.assertTrue(self.volume('age')['ok'])
        detaches = [call for call in self.calls() if call[0] == 'detach']
        self.assertEqual(len(detaches), 1)
        self.assertRegex(detaches[0][1], r'^/dev/disk\d+$')
        # The fixture volume gets another disk node between the first read and the detach.
        before = len(self.calls())
        self.hd(swapOnLs=True)
        result = self.volume('age')
        self.assertFalse(result['ok'])
        self.assertEqual((result['stopped']['step'], result['stopped']['reason']), (['detached', 'fixture'], 'unknown'))
        self.assertIn('changed before the detach', result['stopped']['detail'])
        self.assertNotIn('detach', [call[0] for call in self.calls()[before:]])

    def test_an_unreadable_session_listing_blocks_the_detach(self):
        self.created()
        self.sessions.unlink()
        result = self.volume('age')
        self.assertFalse(result['ok'])
        self.assertEqual((result['stopped']['step'], result['stopped']['reason']), (['detached', 'fixture'], 'blocked'))
        self.assertIn('screen -ls unreadable', result['stopped']['detail'])
        self.assertNotIn('detach', [call[0] for call in self.calls()])

    def test_a_copy_that_stops_leaves_the_source_and_removes_only_its_own_temporary_copy(self):
        fixture = self.shipped()
        mount = self.images / 'mvx'
        mount.mkdir()
        (mount / '.fixture-otherrun').mkdir()  # another run's copy
        self.hd(copyFails=True)
        result = self.volume('create', images=str(self.images), name='mvx')
        self.assertFalse(result['ok'])
        self.assertEqual((result['stopped']['step'][0], result['stopped']['reason']), ('move', 'failed'))
        self.assertIn('No space left', result['stopped']['detail'])
        self.assertEqual(sorted(path.name for path in mount.iterdir()), ['.fixture-otherrun'])
        self.assertEqual(((fixture / 'a.md').read_text(), (fixture / 'sub' / 'b.md').read_text()), ('a\n', 'b\n'))
        self.assertFalse(json.loads((self.record / 'aged-volume.json').read_text())['created'])
        self.hd(copyFails=False)
        self.assertTrue(self.volume('create')['ok'])
        self.assertEqual(sorted(path.name for path in mount.iterdir()), ['.fixture-otherrun', 'fixture'])
        self.assertFalse(fixture.exists())
        self.assertEqual([path.name for path in fixture.parent.iterdir()],
                         ['.fixture-moved-' + json.loads((self.record / 'aged-volume.json').read_text())['token']])

    def test_a_volume_that_goes_away_during_the_copy_moves_nothing(self):
        fixture = self.shipped()
        self.hd(detachDuringCopy=True)
        result = self.volume('create', images=str(self.images), name='mvx')
        self.assertFalse(result['ok'])
        self.assertIn('changed during the copy', result['stopped']['detail'])
        self.assertEqual(result['fixture']['state'], 'detached')
        self.assertEqual([path.name for path in (self.images / 'mvx').iterdir()], [])
        self.assertTrue((fixture / 'sub' / 'b.md').is_file())
        self.assertEqual(json.loads((self.record / 'plan.json').read_text())['remoteFixture'],
                         '~/memvane-smoke/run1/fixture')

    def test_a_run_stopped_after_its_rename_leaves_both_fixtures_for_the_operator(self):
        fixture = self.shipped()
        self.hd(attachFails=True)
        self.assertFalse(self.volume('create', images=str(self.images), name='mvx')['ok'])
        self.hd(attachFails=False)
        token = json.loads((self.record / 'aged-volume.json').read_text())['token']
        # The copy renamed in place, the source still there: as a run cut before it kept the source aside.
        image, mount = str(self.images / 'mvx.sparseimage'), self.images / 'mvx'
        self.hd(attached={image: str(mount)}, nodes={image: 10}, next=11)
        shutil.copytree(str(fixture), str(mount / 'fixture'))
        for text in ('other\n', 'a\n'):  # the volume copy differs, then is the same
            (mount / 'fixture' / 'a.md').write_text(text)
            before = self.snapshot()
            self.assert_left_as_is(self.volume('create'), 'leftover', fixture, mount / 'fixture')
            self.assertEqual(self.snapshot(), before)
        # The operator, having compared them, sets the source aside under its kept name and runs again.
        kept = fixture.parent / ('.fixture-moved-' + token)
        os.rename(str(fixture), str(kept))
        self.assertTrue(self.volume('create')['ok'])
        self.assertEqual((mount / 'fixture' / 'sub' / 'b.md').read_text(), 'b\n')
        self.assertTrue((kept / 'sub' / 'b.md').is_file())
        # A kept source that differs from the volume fixture stops the retry too.
        volume = json.loads((self.record / 'aged-volume.json').read_text())
        self.record.joinpath('aged-volume.json').write_text(json.dumps(dict(volume, created=False)))
        (kept / 'a.md').write_text('changed\n')
        before = self.snapshot()
        self.assert_left_as_is(self.volume('create'), 'leftover', kept, mount / 'fixture')
        self.assertEqual(self.snapshot(), before)

    def test_another_volume_at_the_mount_point_is_unknown_and_nothing_moves(self):
        fixture = self.shipped()
        (self.images / 'mvx').mkdir()
        self.hd(foreign=[str((self.images / 'mvx').resolve())])
        result = self.volume('create', images=str(self.images), name='mvx')
        self.assertFalse(result['ok'])
        self.assertEqual(result['stopped']['reason'], 'unknown')
        self.assertIn('another volume', result['fixture']['reason'])
        self.assertNotIn('attach', [call[0] for call in self.calls()])
        self.assertTrue(fixture.is_dir())

    def test_age_toggles_the_spacer_and_resumes_a_busy_detach_at_the_step_that_stopped(self):
        self.created()
        first = self.volume('age')
        self.assertTrue(first['ok'], first)
        self.assertEqual((first['fixture']['state'], first['spacer']['state']), ('attached', 'attached'))
        self.assertNotIn('agingSpacer', json.loads((self.record / 'aged-volume.json').read_text()))
        # The second aging detaches the spacer; the spacer is busy once the fixture image is already detached.
        self.hd(busy=[str(self.images / 'mvxspacer')])
        stopped = self.volume('age')
        self.assertFalse(stopped['ok'])
        self.assertEqual((stopped['stopped']['step'], stopped['stopped']['reason']), (['detached', 'spacer'], 'busy'))
        self.assertEqual((stopped['fixture']['state'], stopped['spacer']['state']), ('detached', 'attached'))
        self.assertEqual(json.loads((self.record / 'aged-volume.json').read_text())['agingSpacer'], 'detached')
        self.hd(busy=[])
        resumed = self.volume('age')
        self.assertTrue(resumed['ok'], resumed)
        self.assertEqual((resumed['fixture']['state'], resumed['spacer']['state']), ('attached', 'detached'))
        self.assertNotIn('agingSpacer', json.loads((self.record / 'aged-volume.json').read_text()))
        self.assertEqual(self.leftovers(), [])

    def test_age_never_detaches_while_the_session_runs(self):
        self.created()
        self.sessions.write_text('4242\n')
        result = self.volume('age')
        self.assertFalse(result['ok'])
        self.assertEqual(result['stopped']['reason'], 'session')
        self.assertNotIn('detach', [call[0] for call in self.calls()])
        self.assertEqual(result['fixture']['state'], 'attached')

    def test_an_unreadable_state_stops_every_change(self):
        self.created()
        before = len(self.calls())
        self.hd(infoFails=True)
        self.assertEqual(self.volume('state')['fixture']['state'], 'unknown')
        # The spacer target cannot be chosen: age stops as unknown, as a step does, before any change.
        result = self.volume('age')
        self.assertFalse(result['ok'])
        self.assertEqual((result['stopped']['step'], result['stopped']['reason']), (['read', 'spacer'], 'unknown'))
        self.assertIn('hdiutil info failed', result['stopped']['detail'])
        self.assertNotIn('agingSpacer', json.loads((self.record / 'aged-volume.json').read_text()))
        self.assertEqual([call[0] for call in self.calls()[before:]], ['info'] * 4)
        # The image attached at another mount point is not the fixture volume.
        self.hd(infoFails=False, attached={str(self.images / 'mvx.sparseimage'): str(self.images / 'elsewhere')})
        (self.images / 'elsewhere').mkdir()
        result = self.volume('attach')
        self.assertFalse(result['ok'])
        self.assertIn('attached at', result['fixture']['reason'])
        self.assertEqual(result['stopped']['step'], ['attached', 'fixture'])
        # A mount point that cannot be read is unknown, never detached.
        self.hd(attached={})
        shutil.rmtree(str(self.images / 'mvx'))
        self.assertEqual(self.volume('state')['fixture']['state'], 'unknown')

    def test_attach_after_a_restart_attaches_the_spacer_first(self):
        self.created()
        self.hd(attached={})
        result = self.volume('attach')
        self.assertTrue(result['ok'], result)
        attaches = [call[-1] for call in self.calls() if call[0] == 'attach']
        self.assertEqual(attaches[-2:], [str(self.images / 'mvxspacer.sparseimage'), str(self.images / 'mvx.sparseimage')])

    # The bundle check.

    def session(self, windows=('0',), cwd=None):
        """A screen session stand-in: a shell whose children run as ``claude`` in ``windows``; their pids."""
        pids = self.home / ('claude-%d.pids' % len(list(self.home.glob('claude-*.pids'))))
        # Node as the real claude is: macOS shows no environment of a platform binary such as sleep.
        script = ('node=$1; shift; for w in "$@"; do (export WINDOW=$w STY=$$.aged-claude; '
                  'exec -a claude "$node" -e "setTimeout(() => {}, 600000)") & echo $! >> "$0"; done; wait')
        shell = subprocess.Popen(['bash', '-c', script, str(pids), shutil.which('node')] + list(windows),
                                 cwd=str(cwd or self.home))
        self.addCleanup(lambda: (subprocess.run(['pkill', '-P', str(shell.pid)]), shell.kill(), shell.wait()))
        children = wait_until(lambda: pids.exists() and len(pids.read_text().split()) == len(windows)
                              and pids.read_text().split())
        with self.sessions.open('a') as listed:
            listed.write('%d\n' % shell.pid)
        return children

    def bundle_setup(self, *, entries=None, marked=(('1.1.17', 0),), windows=('0',), cwd=None):
        fixture = self.account / 'fx'
        fixture.mkdir()
        cache = self.account / '.claude/plugins/cache/memvane-marketplace/memvane'
        roots = {}
        for version in ('1.1.17', '1.1.18'):
            root = cache / version
            (root / 'memvane').mkdir(parents=True)
            (root / 'package.json').write_text('{"version": "%s"}' % version)
            (root / 'memvane/a.py').write_text('a = "%s"\n' % version)
            roots[version] = root
        listing = entries if entries is not None else [
            {'id': 'memvane@memvane-marketplace', 'scope': 'project', 'enabled': True,
             'projectPath': str(fixture), 'installPath': str(roots['1.1.17']), 'version': '1.1.17'},
            {'id': 'memvane@memvane-marketplace', 'scope': 'project', 'enabled': True,
             'projectPath': str(self.account / 'other'), 'installPath': str(roots['1.1.18']), 'version': '1.1.18'},
            {'id': 'memvane@memvane-marketplace', 'scope': 'user', 'enabled': True,
             'installPath': str(roots['1.1.18']), 'version': '1.1.18'}]
        (self.home / 'listing.json').write_text(json.dumps(listing))
        claude = self.account / 'bin/claude'
        claude.write_text('#!/bin/sh\ncat %s\n' % (self.home / 'listing.json'))
        claude.chmod(0o700)
        children = self.session(windows, cwd=cwd or fixture)
        for version, window in marked:
            (roots[version] / '.in_use').mkdir(exist_ok=True)
            (roots[version] / '.in_use' / children[window]).write_text('')
        plan = {'remoteFixture': str(fixture), 'prompts': {}, 'cards': [], 'shipped': True, 'commit': 'p' * 40}
        (self.record / 'plan.json').write_text(json.dumps(plan))
        tree = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in
                (('package.json', '{"version": "1.1.17"}'), ('memvane/a.py', 'a = "1.1.17"\n'))}
        return fixture, roots, tree

    def bundle(self, tree, commit='c' * 40, check='B1', releases=None, **kwargs):
        """The check with ``releases`` mapping commits to ``(version, tag)``, others ``1.1.17`` releases."""
        from scripts import release_smoke_aged as aged_mod
        return aged_mod.aged_bundle(self.remote, self.record, commit, check, tree=tree, resolve=lambda named: named,
                                    release_of=lambda named: (releases or {}).get(named, ('1.1.17', 'v1.1.17')),
                                    **kwargs)

    def git(self, repo, *args):
        return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                               '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false'] + list(args),
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_the_install_commit_is_the_sha_a_moving_branch_named_at_the_check(self):
        from scripts import release_smoke_aged as aged_mod
        _fixture, roots, _tree = self.bundle_setup()
        root = roots['1.1.17']
        repo = self.home / 'repo'
        repo.mkdir()
        self.git(repo, 'init', '-q')
        self.git(repo, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        (root / 'plugin.json').write_text('{"version": "1.1.17"}\n')
        (repo / 'memvane').mkdir()
        for name in ('plugin.json', 'package.json', 'memvane/a.py'):
            (repo / name).write_bytes((root / name).read_bytes())
        self.git(repo, 'add', 'plugin.json', 'package.json', 'memvane/a.py')
        self.git(repo, 'commit', '-q', '-m', 'release')
        self.git(repo, 'tag', 'v1.1.17')
        first = self.git(repo, 'rev-parse', 'HEAD')
        plan = json.loads((self.record / 'plan.json').read_text())
        (self.record / 'plan.json').write_text(json.dumps(dict(plan, commit='v1.1.17')))
        # main moves on after it is read and before the files are compared: the comparison, the version and
        # the record all stay on the first SHA, which the installed root matches.
        moves = []

        def release_of(sha):
            (repo / 'memvane/a.py').write_text('a = "moved %d"\n' % len(moves))
            self.git(repo, 'commit', '-q', '-am', 'moved')
            moves.append(sha)
            return aged_mod._commit_release(sha, repo)
        result = aged_mod.aged_bundle(self.remote, self.record, 'main', 'onboard', repo=repo, release_of=release_of)
        self.assertEqual((result['status'], result['commit'], result['commitRef']), (smoke.PASS, first, 'main'))
        self.assertEqual(set(moves), {first})
        self.assertNotEqual(self.git(repo, 'rev-parse', 'main'), first)
        self.assertEqual(json.loads((self.record / 'aged-install.json').read_text())['commit'], first)
        # main moves on between releases and the installed bundle follows it: the default stays the first SHA.
        for path in (repo / 'memvane/a.py', root / 'memvane/a.py'):
            path.write_text('a = "next"\n')
        self.git(repo, 'commit', '-q', '-am', 'next')
        result = aged_mod.aged_bundle(self.remote, self.record, None, 'B1', repo=repo)
        self.assertEqual((result['status'], result['commit']), (smoke.FAIL, first))
        self.assertEqual(result['identity']['different'], ['memvane/a.py'])
        self.assertEqual(json.loads((self.record / 'aged-install.json').read_text())['commit'], first)
        self.assertIn('names no commit', aged_mod.aged_bundle(self.remote, self.record, 'gone', 'B2', repo=repo)['reason'])

    def test_the_bundle_check_passes_for_the_one_root_the_session_marks(self):
        _fixture, roots, tree = self.bundle_setup()
        result = self.bundle(tree)
        self.assertEqual(result['status'], smoke.PASS, result)
        self.assertEqual(result['identity']['installed'], str(roots['1.1.17']))
        self.assertEqual(json.loads((self.record / 'bundle-B1.json').read_text())['status'], smoke.PASS)
        self.assertEqual(result['preparedVersion'], '1.1.17')

    def test_a_pass_records_the_install_commit_that_later_checks_default_to(self):
        _fixture, _roots, tree = self.bundle_setup()
        with self.assertRaisesRegex(ValueError, 'no --commit'):
            self.bundle(tree, commit=None)
        self.assertEqual(self.bundle(tree, commit='a' * 40, check='onboard')['status'], smoke.PASS)
        self.assertEqual(json.loads((self.record / 'aged-install.json').read_text())['commit'], 'a' * 40)
        result = self.bundle(tree, commit=None)
        self.assertEqual((result['status'], result['commit'], result['recordedCommit']), (smoke.PASS, 'a' * 40, 'a' * 40))
        # A check that does not pass leaves the recorded commit as it was.
        self.assertEqual(self.bundle(dict(tree, **{'memvane/a.py': '0' * 64}), commit='b' * 40)['status'], smoke.FAIL)
        self.assertEqual(json.loads((self.record / 'aged-install.json').read_text())['commit'], 'a' * 40)
        self.assertEqual(self.leftovers(), [])

    def test_a_commit_whose_version_is_not_its_release_is_refused_before_any_read(self):
        _fixture, _roots, tree = self.bundle_setup()
        result = self.bundle(tree, releases={'c' * 40: ('1.1.18', 'v1.1.17')})
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertIn('not its release v1.1.17', result['reason'])
        self.assertNotIn('session', result)
        self.assertFalse((self.record / 'aged-install.json').exists())
        self.assertEqual(json.loads((self.record / 'bundle-B1.json').read_text())['status'], smoke.BLOCKED)

    def test_the_preparation_takes_only_a_bundle_of_the_release_prepare_pinned(self):
        _fixture, _roots, tree = self.bundle_setup()
        # The marketplace already serves the next release: its own tag matches, the pinned release does not.
        newer = {'n' * 40: ('1.1.18', 'v1.1.18')}
        result = self.bundle(tree, commit='n' * 40, check='onboard', releases=newer)
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertIn('not the prepared release 1.1.17', result['reason'])
        self.assertNotIn('session', result)
        self.assertFalse((self.record / 'aged-install.json').exists())
        # The pinned commit must be a release itself.
        result = self.bundle(tree, check='onboard', releases={'p' * 40: ('1.1.17', 'v1.1.16')})
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertIn('the prepared commit', result['reason'])
        plan = json.loads((self.record / 'plan.json').read_text())
        del plan['commit']
        (self.record / 'plan.json').write_text(json.dumps(plan))
        self.assertIn('pins no release commit', self.bundle(tree, check='onboard')['reason'])
        # Once an install commit is recorded, the update's commit is checked against its own release only.
        plan['commit'] = 'p' * 40
        (self.record / 'plan.json').write_text(json.dumps(plan))
        self.assertEqual(self.bundle(tree, check='onboard')['status'], smoke.PASS)
        later = self.bundle(tree, commit='n' * 40, releases=newer)
        self.assertNotIn('prepared release', later['reason'])
        self.assertIsNone(later['preparedVersion'])

    def test_a_bundle_whose_documents_differ_from_the_commit_fails(self):
        _fixture, roots, tree = self.bundle_setup()
        (roots['1.1.17'] / 'docs').mkdir()
        (roots['1.1.17'] / 'docs' / 'guide.md').write_text('newer docs\n')
        result = self.bundle(tree, check='onboard')
        self.assertEqual(result['status'], smoke.FAIL)
        self.assertEqual(result['identity']['different'], ['docs/guide.md'])
        self.assertFalse((self.record / 'aged-install.json').exists())

    def test_the_bundle_check_blocks_without_one_inventory_entry_or_one_session_root(self):
        fixture, roots, tree = self.bundle_setup(marked=(('1.1.17', 0), ('1.1.18', 0)))
        result = self.bundle(tree)
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertIn('bundle roots', result['reason'])
        entry = {'id': 'memvane@memvane-marketplace', 'scope': 'project', 'enabled': True,
                 'projectPath': str(fixture), 'installPath': str(roots['1.1.17'])}
        for listing, reason in (([entry, dict(entry, installPath=str(roots['1.1.18']))], '2 enabled'),
                                ([dict(entry, enabled=False)], '0 enabled'),
                                ([dict(entry, projectPath=str(self.account))], '0 enabled')):
            (self.home / 'listing.json').write_text(json.dumps(listing))
            result = self.bundle(tree)
            self.assertEqual(result['status'], smoke.BLOCKED, listing)
            self.assertIn(reason, result['reason'])
        (self.home / 'listing.json').write_text('not json')
        self.assertIn('plugin list unreadable', self.bundle(tree)['reason'])

    def test_the_bundle_check_blocks_without_one_session_and_fails_on_other_bytes(self):
        _fixture, roots, tree = self.bundle_setup()
        listed = self.sessions.read_text()
        self.sessions.write_text('')
        result = self.bundle(tree)
        self.assertEqual((result['status'], result['reason']), (smoke.BLOCKED, '0 screen sessions of that name'))
        self.sessions.write_text(listed * 2)
        self.assertIn('2 screen sessions', self.bundle(tree)['reason'])
        self.sessions.unlink()
        result = self.bundle(tree)
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertIn('screen -ls unreadable', result['reason'])

    def test_only_the_window_0_claude_in_the_fixture_counts(self):
        # Window 1 marks the inventory root; the window prompts go to marks nothing.
        _fixture, _roots, tree = self.bundle_setup(windows=('0', '1'), marked=(('1.1.17', 1),))
        result = self.bundle(tree)
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertIn('the window 0 claude marks bundle roots []', result['reason'])
        self.assertEqual(len(result['session']['sessionPids']), 2)

    def test_a_window_0_claude_outside_the_fixture_or_none_blocks(self):
        _fixture, _roots, tree = self.bundle_setup(cwd=self.account)
        result = self.bundle(tree)
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertIn('not the fixture', result['reason'])
        self.sessions.write_text('')
        self.session(windows=('1',))
        self.assertIn('window 0 of the session runs 0 claude', self.bundle(tree)['reason'])

    def test_the_bundle_check_fails_when_the_root_differs_from_the_commit(self):
        _fixture, roots, tree = self.bundle_setup()
        (roots['1.1.17'] / 'memvane/a.py').write_text('changed\n')
        result = self.bundle(tree)
        self.assertEqual(result['status'], smoke.FAIL)
        self.assertEqual(result['identity']['different'], ['memvane/a.py'])

    def labelled(self, versions):
        """A label with its prompts, its attempt's edit records and recall rows of ``versions`` by prompt name."""
        from scripts import release_smoke_aged as aged_mod
        plan = json.loads((self.record / 'plan.json').read_text())
        plan['cards'] = smoke_fixture.build(self.home / 'cards', cards=15, run_id='bnd01')['cards']
        (self.record / 'plan.json').write_text(json.dumps(plan))
        aged_mod.aged_prompts(self.record, 'B1')
        plan = json.loads((self.record / 'plan.json').read_text())
        _q, e_list = aged_mod._label_prompt_groups(plan, 'B1')
        attempt, e_list = aged_mod._new_attempt(self.record, plan, 'B1', e_list)
        edits = {name: {'attempt': attempt, 'promptSha256': prompt['sha256'], 'mark': prompt['mark'],
                        'state': 'arrived'} for name, prompt in e_list}
        (self.record / 'aged-B1-attempts.json').write_text(json.dumps({'attempt': attempt, 'edits': edits}))
        (self.record / 'aged-fixture.json').write_text(json.dumps({'installId': 'inst1', 'fixture': 'x'}))
        self.rows(versions)

    def rows(self, versions):
        plan = json.loads((self.record / 'plan.json').read_text())
        log = self.account / '.local/state/memvane/v2/installs/inst1/events.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(''.join(json.dumps({'event': 'recall', 'prompt': {'sha256': plan['prompts'][name]['sha256']},
                                           'pluginVersion': version}) + '\n'
                               for name, version in versions.items()))

    def test_the_label_check_reads_the_version_of_every_question_and_edit_recall_row(self):
        _fixture, _roots, tree = self.bundle_setup()
        names = ['B1-Q%d' % number for number in range(1, 6)] + ['B1-E1', 'B1-E2', 'B1-E3']
        self.labelled({name: '1.1.17' for name in names})
        result = self.bundle(tree, label='B1')
        self.assertEqual(result['status'], smoke.PASS, result)
        self.assertEqual(sorted(result['hooks']['rows']), sorted(names))
        # An edit row of another version, and an edit without any row.
        self.rows({**{name: '1.1.17' for name in names[:-2]}, 'B1-E2': '1.1.16'})
        result = self.bundle(tree, label='B1')
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertEqual((result['hooks']['otherVersion'], result['hooks']['missing']), (['B1-E2'], ['B1-E3']))

    def test_the_label_check_blocks_an_edit_without_a_record_of_its_attempt(self):
        _fixture, _roots, tree = self.bundle_setup()
        self.labelled({})
        attempts = json.loads((self.record / 'aged-B1-attempts.json').read_text())
        attempts['edits']['B1-E1']['attempt'] = 'other'
        (self.record / 'aged-B1-attempts.json').write_text(json.dumps(attempts))
        result = self.bundle(tree, label='B1')
        self.assertEqual(result['status'], smoke.BLOCKED)
        self.assertIn('attempt_mismatch', result['hooks']['error'])


class StoredNode(FixtureCase):
    """The collector's stored device number comes only from a [device, inode] pair of integers."""

    def collect(self, record):
        from scripts import release_smoke_aged as aged_mod
        account = self.home / 'account'
        install = account / '.local/state/memvane/v2/installs/inst1'
        if install.exists():
            shutil.rmtree(str(install))
        install.mkdir(parents=True)
        (install / 'events.jsonl').write_text('')
        project = account / 'fx'
        project.mkdir(exist_ok=True)
        if record is not None:
            db = sqlite3.connect(str(install / 'journal.sqlite'))
            db.execute('create table reader (id integer primary key, record text)')
            if record != 'no row':
                db.execute('insert into reader values (1, ?)', (record,))
            db.commit()
            db.close()
        return aged_mod._remote_json(Local(account), aged_mod._COLLECT_REMOTE, 'inst1', str(project), '[]', '[]',
                                     '[]', '[]', '', 'notes/a.md', '["event"]', '[]', '[]', '0', 'null')

    def test_only_an_integer_pair_gives_the_stored_device(self):
        data = self.collect(json.dumps({'project_node': [5, 6]}))
        self.assertEqual((data['storedDev'], data['storedIno'], data['storedError']), (5, 6, None))
        self.assertIsInstance(data['liveDev'], int)
        for record, error in ((None, 'no journal'), ('no row', 'no reader record'),
                              ('not json', 'JSONDecodeError'), (json.dumps({}), 'not a [device, inode] pair'),
                              (json.dumps({'project_node': None}), 'pair'), (json.dumps({'project_node': []}), 'pair'),
                              (json.dumps({'project_node': [5]}), 'pair'),
                              (json.dumps({'project_node': [True, 6]}), 'pair'),
                              (json.dumps({'project_node': ['5', 6]}), 'pair'),
                              (json.dumps({'project_node': [5, 6, 7]}), 'pair')):
            data = self.collect(record)
            self.assertEqual((data['storedDev'], data['storedIno']), (None, None), record)
            self.assertIn(error, data['storedError'], record)
