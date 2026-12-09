"""scripts/release_smoke.py: verdict rules on synthetic rows, and the remote round trip with a local stand-in."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest import mock

from tests.support.case import FixtureCase, scaled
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
            aged={'storedDev': 1, 'liveDev': 2,
                  'before': [{'event': 'wake.sync', 'outcome': 'indexed', 'ms': 35000},
                             {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 35100},
                             {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 34900}],
                  'after': [{'event': 'recall', 'pinMs': 18, 'lexicalMs': 9, 'stillCurrentMs': 12},
                            {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 900},
                            {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 910},
                            {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 890}]})
        self.assertTrue(result['valid'])
        self.assertEqual(set(statuses.values()), {smoke.PASS}, statuses)
        self.assertEqual(len(statuses), 11)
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
        record = {'storedDev': 7, 'liveDev': 7,
                  'before': [{'event': 'wake.sync', 'outcome': 'indexed', 'ms': 30000},
                             {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 30100},
                             {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 29900}],
                  'after': [{'event': 'recall', 'pinMs': 880, 'lexicalMs': 9, 'stillCurrentMs': 12},
                            {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 900},
                            {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 910},
                            {'event': 'wake.sync', 'outcome': 'indexed', 'ms': 890}]}
        row = smoke.judge_aged(record)
        self.assertEqual(row['status'], smoke.FAIL)
        self.assertIn('pinMs p50 880', row['note'])
        self.assertIn('dev NOT RUN', row['note'])
        record['after'][0]['pinMs'] = 18
        self.assertEqual(smoke.judge_aged(record)['status'], smoke.PASS)
        self.assertEqual(smoke.judge_aged(None)['status'], smoke.NOT_RUN)

    def _aged_record(self, before_ms, after_ms, *, before_outcome='indexed', after_outcome='indexed',
                     extra_before=(), extra_after=()):
        return {
            'storedDev': 1,
            'liveDev': 2,
            'before': [{'event': 'wake.sync', 'outcome': before_outcome, 'ms': ms} for ms in before_ms]
            + list(extra_before),
            'after': [{'event': 'recall', 'pinMs': 18, 'lexicalMs': 9, 'stillCurrentMs': 12}]
            + [{'event': 'wake.sync', 'outcome': after_outcome, 'ms': ms} for ms in after_ms]
            + list(extra_after),
        }

    def test_aged_sync_passes_on_same_bundle_jitter_and_single_spike(self):
        # 1.1.15-like jitter: 2057 -> 2066 ms (+9 ms) passes under max(100 ms, 10%).
        jitter = smoke.judge_aged(self._aged_record([2040, 2057, 2080], [2050, 2066, 2095]))
        self.assertEqual(jitter['status'], smoke.PASS, jitter)
        self.assertEqual((jitter['syncMsBefore'], jitter['syncMsAfter'], jitter['syncLimitMs']),
                         (2057, 2066, 2262.7))
        self.assertEqual((jitter['syncSamplesBefore'], jitter['syncSamplesAfter']), (3, 3))

        # Single-run outlier spike is absorbed by the 3-sample median.
        spike = smoke.judge_aged(self._aged_record([2040, 2057, 2600], [2050, 2066, 3500]))
        self.assertEqual(spike['status'], smoke.PASS, spike)

        # Fast sync jitter within the 100 ms absolute tolerance floor passes.
        fast = smoke.judge_aged(self._aged_record([280, 300, 320], [330, 370, 390]))
        self.assertEqual(fast['status'], smoke.PASS, fast)
        self.assertEqual(fast['syncLimitMs'], 400)

        # Exact tolerance boundary (2000 + 10% = 2200 ms) passes.
        boundary = smoke.judge_aged(self._aged_record([2000, 2000, 2000], [2200, 2200, 2200]))
        self.assertEqual(boundary['status'], smoke.PASS, boundary)

    def test_aged_sync_fails_when_artificially_slowed(self):
        slow = smoke.judge_aged(self._aged_record([2040, 2057, 2080], [2340, 2350, 2360]))
        self.assertEqual(slow['status'], smoke.FAIL, slow)
        self.assertIn('sync pass p50', slow['note'])
        self.assertIn('limit 2262.7', slow['note'])

        slow_fast = smoke.judge_aged(self._aged_record([280, 300, 320], [490, 500, 510]))
        self.assertEqual(slow_fast['status'], smoke.FAIL, slow_fast)

        over_boundary = smoke.judge_aged(self._aged_record([2000, 2000, 2000], [2201, 2201, 2201]))
        self.assertEqual(over_boundary['status'], smoke.FAIL, over_boundary)

    def test_aged_sync_ignores_non_indexed_and_requires_three_samples(self):
        with_unchanged = smoke.judge_aged(self._aged_record(
            [2040, 2057, 2080],
            [2050, 2066, 2095],
            extra_before=[{'event': 'wake.sync', 'outcome': 'unchanged', 'ms': 40},
                          {'event': 'wake.sync', 'outcome': 'progress', 'ms': 42},
                          {'event': 'wake.sync', 'outcome': 'indexed', 'ms': -5}],
            extra_after=[{'event': 'wake.sync', 'outcome': 'unchanged', 'ms': 38}],
        ))
        self.assertEqual(with_unchanged['status'], smoke.PASS, with_unchanged)
        self.assertEqual((with_unchanged['syncMsBefore'], with_unchanged['syncMsAfter']), (2057, 2066))

        short = smoke.judge_aged(self._aged_record([2057], [2066]))
        self.assertEqual(short['status'], smoke.NOT_RUN, short)
        self.assertIsNone(short['syncLimitMs'])
        self.assertIn('need 3 each', short['note'])

        # Insufficient samples skip latency regression even if a single pair looks slower.
        short_spike = smoke.judge_aged(self._aged_record([2057], [3500]))
        self.assertEqual(short_spike['status'], smoke.NOT_RUN, short_spike)
        self.assertIsNone(short_spike['syncLimitMs'])

        # Failed before rows must never serve as baseline.
        failed_before = smoke.judge_aged(self._aged_record(
            [2040, 2057, 2080], [2050, 2066, 2095], before_outcome='failed'
        ))
        self.assertEqual(failed_before['status'], smoke.NOT_RUN, failed_before)
        self.assertIsNone(failed_before['syncMsBefore'])
        self.assertEqual(failed_before['syncOutcomesBefore'], {'failed': 3})
        self.assertIn('before sync failed', failed_before['note'])

        # Failed after sync or progress-only after sync always fails.
        failed_after = smoke.judge_aged(self._aged_record(
            [2040, 2057, 2080], [2050, 2066, 2095],
            extra_after=[{'event': 'wake.sync', 'outcome': 'failed', 'ms': 100}],
        ))
        self.assertEqual(failed_after['status'], smoke.FAIL, failed_after)
        self.assertEqual(failed_after['syncOutcomesAfter'].get('failed'), 1)
        self.assertIn('after sync failed', failed_after['note'])

        progress_only_after = smoke.judge_aged(self._aged_record(
            [2040, 2057, 2080], [2050, 2066, 2095], after_outcome='progress'
        ))
        self.assertEqual(progress_only_after['status'], smoke.FAIL, progress_only_after)
        self.assertIn('the edit was not indexed', progress_only_after['note'])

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
        self.assertIn('무효', smoke.gate_table(result))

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
        self.assertEqual((statuses['RS-ID'], statuses['RS-MODELURL'], statuses['Q1 RS-AGED']),
                         (smoke.NOT_RUN,) * 3)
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
import json, os, sys
from pathlib import Path
sys.path.insert(0, '__ROOT__')
from memvane.diagnostics import api as diagnostics_api

STATE = Path('__STATE__')
INSTALL_ROOT = Path('__INSTALL_ROOT__')
args = sys.argv[1:]
command, rest = args[args.index('-X') + 1], args[args.index('-X') + 2:]
typed = STATE / 'input'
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
    diagnostics_api.emit(
        'recall', outcome='served', ms=20, state_root=INSTALL_ROOT,
        install='aged1', host='claude', session='aged-sess',
        prompt=diagnostics_api.prompt_fields(text),
        pinMs=999 if is_edit else 14, lexicalMs=9, stillCurrentMs=11,
        title='private title', path='/private/path',
    )
    if is_edit:
        sync_outcome = (STATE / 'sync_outcome').read_text(encoding='utf-8').strip()
        sync_ms = int((STATE / 'sync_ms').read_text(encoding='utf-8').strip())
        diagnostics_api.emit(
            'wake.sync', outcome=sync_outcome, ms=sync_ms,
            state_root=INSTALL_ROOT, install='aged1', host='claude', session='aged-sess',
        )
        if sync_outcome == 'indexed':
            diagnostics_api.emit(
                'index.publish', outcome='published', ms=15,
                state_root=INSTALL_ROOT, install='aged1', host='claude', session='aged-sess',
                generation='gen-2',
            )
'''


class AgedRoundTrip(FixtureCase):
    """End-to-end aged Q1 collector/writer/judge tests with real diagnostics emit and WAL sqlite."""

    def _setup_remote(self, name='aged'):
        import sqlite3
        account = self.home / name / 'account'
        state = self.home / name / 'state'
        record = self.home / name / 'record'
        install_dir = account / '.local/state/memvane/v2/installs/aged1'
        fixture_dir = account / 'aged-fixture'
        for d in (account, state, record, account / 'bin'):
            d.mkdir(parents=True, exist_ok=True)
        install_dir.mkdir(parents=True, exist_ok=True)
        account.joinpath('.local').chmod(0o700)
        account.joinpath('.local/state').chmod(0o700)
        account.joinpath('.local/state/memvane').chmod(0o700)
        account.joinpath('.local/state/memvane/v2').chmod(0o700)
        account.joinpath('.local/state/memvane/v2/installs').chmod(0o700)
        install_dir.chmod(0o700)

        journal = install_dir / 'journal.sqlite'
        conn = sqlite3.connect(str(journal))
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE reader (id INTEGER PRIMARY KEY, record TEXT)')
        stored_dev = os.stat(account).st_dev + 1
        conn.execute(
            'INSERT INTO reader (id, record) VALUES (?, ?)',
            (1, json.dumps({'project_node': [stored_dev, 999]})),
        )
        conn.commit()
        conn.close()

        built = smoke_fixture.build(fixture_dir, cards=15, run_id='aged01')
        plan = {'cards': built['cards'], 'prompts': {}, 'roles': built['roles'],
                'remoteFixture': str(fixture_dir), 'installId': 'aged1'}
        (record / 'plan.json').write_text(json.dumps(plan), encoding='utf-8')
        (record / 'aged-fixture.json').write_text(
            json.dumps({'installId': 'aged1', 'fixture': str(fixture_dir)}), encoding='utf-8',
        )

        screen_bin = account / 'bin/screen'
        script = (
            AGED_FAKE_SCREEN
            .replace('__PYTHON__', sys.executable)
            .replace('__ROOT__', str(ROOT))
            .replace('__STATE__', str(state))
            .replace('__INSTALL_ROOT__', str(install_dir))
        )
        screen_bin.write_text(script, encoding='utf-8')
        screen_bin.chmod(0o700)
        remote = Local(account, env={'PATH': f"{account / 'bin'}:{os.environ['PATH']}"})
        return remote, account, state, record, install_dir, fixture_dir

    def test_roundtrip_3x3_pass_slow_fail_and_legacy_1x1_not_run(self):
        from scripts import release_smoke_aged as aged_mod
        remote, _acc, state, record, _inst, fixture = self._setup_remote('main')

        (state / 'sync_outcome').write_text('indexed')
        (state / 'sync_ms').write_text('500')
        aged_mod.aged_prompts(record, 'R1115B', edits=3)
        run_b = aged_mod.aged_run_label(remote, record, 'R1115B', pause=lambda _s: None, poll_interval_s=0)
        self.assertTrue(run_b['ok'], run_b)
        col_b = aged_mod.aged_collect(remote, record, 'R1115B')
        self.assertEqual(len([r for r in col_b['rows'] if r.get('event') == 'wake.sync']), 3)
        self.assertNotIn('private title', json.dumps(col_b['rows']))

        (state / 'sync_ms').write_text('520')
        aged_mod.aged_prompts(record, 'R1116A', edits=3)
        run_a = aged_mod.aged_run_label(remote, record, 'R1116A', pause=lambda _s: None, poll_interval_s=0)
        self.assertTrue(run_a['ok'], run_a)
        aged_mod.aged_collect(remote, record, 'R1116A')

        aged = aged_mod.write_aged(record, 'R1115B', 'R1116A')
        res_ok = smoke.judge_aged(aged)
        self.assertEqual(res_ok['status'], smoke.PASS, res_ok)
        self.assertEqual((res_ok['syncSamplesBefore'], res_ok['syncSamplesAfter']), (3, 3))
        self.assertEqual(res_ok['pinMs'], 14)
        self.assertNotEqual(res_ok['storedDev'], res_ok['liveDev'])
        self.assertEqual(res_ok['liveDev'], os.stat(fixture).st_dev)

        (state / 'sync_ms').write_text('800')
        aged_mod.aged_prompts(record, 'R1116S', edits=3)
        aged_mod.aged_run_label(remote, record, 'R1116S', pause=lambda _s: None, poll_interval_s=0)
        aged_mod.aged_collect(remote, record, 'R1116S')
        res_slow = smoke.judge_aged(aged_mod.write_aged(record, 'R1115B', 'R1116S'))
        self.assertEqual(res_slow['status'], smoke.FAIL, res_slow)
        self.assertIn('sync pass p50', res_slow['note'])

        # Legacy 1+1 (<LABEL>-E without digit suffix) collects and returns NOT RUN.
        plan = json.loads((record / 'plan.json').read_text(encoding='utf-8'))
        for lbl, ms in (('L1B', '500'), ('L1A', '900')):
            (state / 'sync_ms').write_text(ms)
            aged_mod.aged_prompts(record, lbl, edits=1)
            plan = json.loads((record / 'plan.json').read_text(encoding='utf-8'))
            plan['prompts'][f'{lbl}-E'] = plan['prompts'].pop(f'{lbl}-E1')
            (record / f'prompt-{lbl}-E1.txt').rename(record / f'prompt-{lbl}-E.txt')
            (record / 'plan.json').write_text(json.dumps(plan), encoding='utf-8')
            aged_mod.aged_run_label(remote, record, lbl, pause=lambda _s: None, poll_interval_s=0)
            aged_mod.aged_collect(remote, record, lbl)
        res_1 = smoke.judge_aged(aged_mod.write_aged(record, 'L1B', 'L1A'))
        self.assertEqual(res_1['status'], smoke.NOT_RUN, res_1)
        self.assertIsNone(res_1['syncLimitMs'])

    def test_roundtrip_failed_and_progress_sync_handling(self):
        from scripts import release_smoke_aged as aged_mod
        remote, _acc, state, record, _inst, _fix = self._setup_remote('failcase')

        (state / 'sync_outcome').write_text('failed')
        (state / 'sync_ms').write_text('500')
        aged_mod.aged_prompts(record, 'FB01', edits=3)
        run_fb = aged_mod.aged_run_label(remote, record, 'FB01', pause=lambda _s: None, poll_interval_s=0)
        self.assertFalse(run_fb['ok'])
        aged_mod.aged_collect(remote, record, 'FB01')

        (state / 'sync_outcome').write_text('indexed')
        aged_mod.aged_prompts(record, 'OK01', edits=3)
        aged_mod.aged_run_label(remote, record, 'OK01', pause=lambda _s: None, poll_interval_s=0)
        aged_mod.aged_collect(remote, record, 'OK01')

        res_fb = smoke.judge_aged(aged_mod.write_aged(record, 'FB01', 'OK01'))
        self.assertEqual(res_fb['status'], smoke.NOT_RUN, res_fb)
        self.assertIsNone(res_fb['syncMsBefore'])
        self.assertEqual(res_fb['syncOutcomesBefore'], {'failed': 1})
        self.assertIn('before sync failed', res_fb['note'])

        (state / 'sync_outcome').write_text('progress')
        aged_mod.aged_prompts(record, 'PG01', edits=3)
        aged_mod.aged_run_label(
            remote, record, 'PG01', sync_timeout_s=0, pause=lambda _s: None, poll_interval_s=0,
        )
        aged_mod.aged_collect(remote, record, 'PG01')
        res_pg = smoke.judge_aged(aged_mod.write_aged(record, 'OK01', 'PG01'))
        self.assertEqual(res_pg['status'], smoke.FAIL, res_pg)
        self.assertIn('the edit was not indexed', res_pg['note'])
