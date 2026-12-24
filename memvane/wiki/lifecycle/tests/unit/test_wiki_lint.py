"""Wiki lint: counts, the skip and resume cells of its record, and the lifecycle child's call."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.wiki.dedup import api as wiki_dedup_scan
from memvane.wiki.lifecycle import wiki_lifecycle as lifecycle
from memvane.wiki.lifecycle import api as lifecycle_api, wiki_lint
from memvane.wiki.workspace import api as wiki_selected_laya
from tests.support.case import FixtureCase
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config

ACCEPTANCE = {'missingRelated': 1, 'ambiguousRelated': 1, 'duplicatePairs': 5, 'unreadable': 1}


def text(key=None, aliases=(), related=(), status='generated'):
    lines = ['---', 'title: "T"', 'status: ' + status]
    if key is not None:
        lines.append(f'canonicalKey: "{key}"')
    for name, values in (('aliases', aliases), ('related', related)):
        if values:
            lines.append(name + ':')
            lines += [f'  - "{value}"' for value in values]
    return '\n'.join(lines + ['---', '# Body', ''])


class WikiLintCase(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root, self.wiki = self.project.root, self.project.wiki
        self.configure()
        self.collections = [{'name': 'proj-wiki', 'role': 'wiki'}, {'name': 'proj-docs', 'role': 'raw'}]
        self.events = []
        env = patch.dict(os.environ, {'QMD_SYNC_STATE_DIR': str(self.home / 'state'),
                                      'QMD_WIKI_LIFECYCLE_LOG': str(self.home / 'lifecycle.log'),
                                      'QMD_SANDBOX': ''})
        env.start()
        self.addCleanup(env.stop)
        for target, name, value in (
                (wiki_selected_laya, 'selected', self.selected),
                (diagnostics, 'emit', self.emit)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def selected(self, root):
        return ({'projectRoot': str(root), 'installId': 'i' * 32, 'scopeId': 's' * 32,
                 'storeIncarnation': 'd' * 32, 'recallSettings': {'skipPaths': []},
                 'collections': self.collections}, {})

    def configure(self, **extra):
        config = expanded(self.project)
        config.update({'indexing': True, 'wikiPath': '.memvane/wiki', **extra})
        use_config(self, self.project, config)

    def emit(self, event, **fields):
        if event == 'wiki.lint':
            self.events.append(fields)
        return True

    def card(self, rel, **fields):
        path = self.wiki / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text(**fields), encoding='utf-8')
        return path

    def acceptance(self):
        self.card('concepts/a.md', key='alpha', aliases=['공통'],
                  related=['decisions/dup.md', '[[b]]', 'beta-key', 'dup', 'nowhere', 'nowhere'])
        self.card('concepts/b.md', key='beta-key', aliases=['Alpha'])
        self.card('concepts/dup.md', key='x1', aliases=['공통'])
        self.card('decisions/dup.md', key='x2', aliases=['공통', 'x1'])
        self.card('concepts/c.md', related=['broken', 'gone'])
        self.card('concepts/cpp.md', aliases=['C++'])
        self.card('concepts/cs.md', aliases=['C#'])
        self.card('concepts/gone.md', key='alpha', related=['nowhere'], status='discarded')
        (self.wiki / 'concepts' / 'broken.md').write_text('---\ntitle: "open"\n', encoding='utf-8')

    def path(self):
        return wiki_lint.record_path(self.root.resolve(), str(self.project.settings_path.resolve()))

    def record(self):
        files = list((self.home / 'state').glob('*-wiki-lint.json'))
        return json.loads(files[0].read_text(encoding='utf-8')) if files else None

    def lint(self, *, started=None, expired=False):
        """One run; with ``expired`` its deadline has passed after the first card read."""
        if not expired:
            wiki_lint.run(str(self.root), time.monotonic() if started is None else started)
            return self.record()
        ticks = iter([0.0])
        with patch.object(wiki_lint, 'time', SimpleNamespace(monotonic=lambda: next(ticks, 1000.0))):
            wiki_lint.run(str(self.root), 0.0)
        return self.record()

    def reads(self, fail=(), error=PermissionError, **kwargs):
        """``(record, names of the cards read)`` of one run; cards in ``fail`` raise ``error``."""
        read, head = [], wiki_lint._head

        def spy(path):
            rel = Path(path).relative_to(self.wiki.resolve()).as_posix()
            read.append(rel)
            if rel in fail:
                raise error(rel)
            return head(path)

        with patch.object(wiki_lint, '_head', spy):
            record = self.lint(**kwargs)
        return record, read

    def outcomes(self):
        return [event['outcome'] for event in self.events]


class WikiLintRecordTests(WikiLintCase):
    def test_first_pass_creates_result(self):
        self.acceptance()
        record = self.lint()
        self.assertEqual(record['result'], {**ACCEPTANCE, 'cardCount': 9})
        self.assertEqual((self.outcomes(), record['errors'], 'partial' in record, 'reason' in record),
                         (['completed'], [], False, False))
        summary = lifecycle_api.lint_summary(str(self.root))
        self.assertEqual(summary, {**ACCEPTANCE, 'checkedAt': record['checkedAt'], 'interrupted': False})
        self.assertEqual({key: self.events[0][key] for key in ACCEPTANCE}, ACCEPTANCE)

    def test_cards_are_never_written(self):
        self.acceptance()
        before = {path: path.read_bytes() for path in self.wiki.rglob('*.md')}
        self.lint()
        self.assertEqual({path: path.read_bytes() for path in self.wiki.rglob('*.md')}, before)

    def test_release_state_is_untouched(self):
        self.acceptance()
        lifecycle.run(str(self.root))
        state, = (self.home / 'state').glob('*-wiki-lifecycle.json')
        before = state.read_bytes()
        self.lint()
        self.assertEqual(state.read_bytes(), before)
        self.assertEqual(self.record()['result']['duplicatePairs'], 5)

    def test_unchanged_input_skips(self):
        self.acceptance()
        first = self.lint()
        with patch.object(wiki_lint, '_now', return_value='later'):
            record, read = self.reads()
        self.assertEqual((read, self.outcomes()), ([], ['completed']))
        self.assertEqual(record, {**first, 'checkedAt': 'later'})

    def test_read_errors_skip_until_readable(self):
        self.acceptance()
        record, _ = self.reads(fail=('concepts/b.md',))
        self.assertEqual((record['errors'], record['result']['unreadable']), (['concepts/b.md'], 2))
        _, read = self.reads(fail=('concepts/b.md',))
        self.assertEqual((read, self.outcomes()), (['concepts/b.md'], ['completed']))
        record, read = self.reads()
        self.assertEqual((len(read), record['result']['unreadable']), (10, 1))
        self.assertEqual(self.outcomes(), ['completed', 'completed'])

    def test_changed_wiki_recounts(self):
        self.acceptance()
        self.lint()
        self.card('concepts/new.md', related=['missing-too'])
        self.assertEqual(self.lint()['result']['missingRelated'], 2)
        self.card('concepts/new.md')
        self.assertEqual(self.lint()['result']['missingRelated'], 1)
        (self.wiki / 'concepts' / 'new.md').unlink()
        self.assertEqual(self.lint()['result']['cardCount'], 9)
        self.assertEqual(len(self.events), 4)

    def test_rule_or_collection_change_recounts(self):
        self.card('concepts/a.md', related=['other-wiki/concepts/b'])
        self.card('concepts/b.md')
        self.card('decisions/b.md')
        self.assertEqual(self.lint()['result']['ambiguousRelated'], 1)
        self.collections[0]['name'] = 'other-wiki'
        self.assertEqual(self.lint()['result']['ambiguousRelated'], 0)
        with patch.object(wiki_lint, 'VERSION', 2):
            _, read = self.reads()
        self.assertEqual((len(read), len(self.events)), (3, 3))

    def test_deadline_keeps_previous_result(self):
        self.acceptance()
        first = self.lint()
        self.card('concepts/new.md', related=['missing-too'])
        record = self.lint(expired=True)
        self.assertEqual((record['result'], record['reason'], record['checkedAt']),
                         (first['result'], 'lint_deadline', first['checkedAt']))
        self.assertEqual(len(record['partial']), 1)
        summary = lifecycle_api.lint_summary(str(self.root))
        self.assertEqual((summary['missingRelated'], summary['interrupted']), (1, True))

    def test_resume_equals_single_pass(self):
        self.acceptance()
        self.lint(expired=True)
        record, read = self.reads()
        self.assertEqual((len(read), record['result']), (8, {**ACCEPTANCE, 'cardCount': 9}))
        self.assertEqual(('partial' in record, 'reason' in record), (False, False))

    def test_expired_deadline_still_finishes(self):
        self.acceptance()
        for done in range(1, 9):
            record, read = self.reads(expired=True)
            self.assertEqual((len(read), len(record['partial'])), (1, done))
        record, read = self.reads(expired=True)
        self.assertEqual((len(read), record['result']), (1, {**ACCEPTANCE, 'cardCount': 9}))
        self.assertEqual(self.outcomes(), ['interrupted'] * 8 + ['completed'])

    def test_failing_reads_do_not_count(self):
        self.acceptance()
        failing = ('concepts/a.md', 'concepts/b.md')
        record, read = self.reads(fail=failing, expired=True)
        # Both failures and one card that is read: the pass advanced past them.
        self.assertEqual((len(read), sorted(record['partial'])), (3, ['concepts/broken.md']))
        for _ in range(6):
            record = self.reads(fail=failing, expired=True)[0]
        self.assertEqual((record['errors'], record['result']['cardCount']), (list(failing), 9))

    def test_no_time_left_skips_scan(self):
        self.acceptance()
        first = self.lint()
        self.card('concepts/new.md')
        record, read = self.reads(started=time.monotonic() - 1000)
        self.assertEqual((read, record['reason'], record['result']), ([], 'lint_no_time', first['result']))
        self.assertEqual(self.outcomes(), ['completed', 'interrupted'])

    def test_modified_card_is_reread(self):
        self.acceptance()
        self.lint(expired=True)
        self.card('concepts/a.md', related=['nowhere', 'also-nowhere'])
        record, read = self.reads()
        self.assertEqual((len(read), record['result']['missingRelated']), (9, 2))

    def test_removed_and_renamed_cards(self):
        self.acceptance()
        for _ in range(3):
            self.lint(expired=True)
        (self.wiki / 'concepts' / 'a.md').rename(self.wiki / 'concepts' / 'z.md')
        (self.wiki / 'concepts' / 'b.md').unlink()
        record, read = self.reads()
        self.assertIn('concepts/z.md', read)
        self.assertEqual((record['result']['cardCount'], record['result']['duplicatePairs']), (8, 4))

    def test_added_card_is_counted(self):
        self.acceptance()
        self.lint(expired=True)
        self.card('concepts/new.md', aliases=['공통'])
        self.assertEqual(self.lint()['result']['duplicatePairs'], 8)

    def test_same_bytes_replace_rereads(self):
        self.acceptance()
        self.lint(expired=True)
        first, = self.record()['partial']
        target = self.wiki / first
        twin = target.with_name('.twin')
        twin.write_bytes(target.read_bytes())
        os.replace(twin, target)
        record, read = self.reads()
        self.assertEqual((len(read), record['result']), (9, {**ACCEPTANCE, 'cardCount': 9}))

    def test_device_change_reuses_facts(self):
        self.acceptance()
        self.lint()
        lstat = Path.lstat

        def other_device(path):
            info = lstat(path)
            fields = ('st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
            return SimpleNamespace(st_dev=info.st_dev + 1, **{name: getattr(info, name) for name in fields})

        with patch.object(Path, 'lstat', other_device):
            _, read = self.reads()
        self.assertEqual((read, self.outcomes()), ([], ['completed']))

    def test_kill_before_write_keeps_record(self):
        self.acceptance()
        first = self.lint()
        self.card('concepts/new.md')
        with patch.object(wiki_lint, 'scan', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.lint()
        self.assertEqual(self.record(), first)
        self.assertEqual(self.lint()['result']['cardCount'], 10)

    def test_write_failure_recounts_next_run(self):
        from memvane.wiki.workspace import api as workspace
        self.acceptance()
        first = self.lint()
        self.card('concepts/new.md')
        write, calls = workspace.write_state_atomic, []

        def first_fails(path, state):
            calls.append(path)
            if len(calls) == 1:
                raise OSError('full')
            write(path, state)

        with patch.object(workspace, 'write_state_atomic', first_fails):
            record = self.lint()
        self.assertEqual((record['result'], record['reason']), (first['result'], 'lint_failed'))
        # The completed line is emitted before the state write that fails.
        self.assertEqual(self.outcomes(), ['completed', 'completed', 'interrupted'])
        with patch.object(workspace, 'write_state_atomic', side_effect=OSError('full')), \
                self.assertRaises(OSError):
            self.lint()
        self.assertEqual(self.record(), record)
        self.assertEqual(self.lint()['result']['cardCount'], 10)
        self.assertEqual(self.outcomes()[-1], 'completed')

    def test_lost_event_does_not_block(self):
        self.acceptance()
        with patch.object(diagnostics, 'emit', return_value=False) as emit:
            record = self.lint()
            self.lint()
        self.assertEqual((record['result']['cardCount'], emit.call_count), (9, 1))

    @unittest.skipIf(os.getuid() == 0, 'permissions do not stop root')
    def test_listing_error_keeps_result(self):
        self.acceptance()
        first = self.lint()
        closed = self.wiki / 'decisions'
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o755)
        for _ in range(2):
            record = self.lint()
            self.assertEqual((record['result'], record['reason']), (first['result'], 'wiki_listing_failed'))
        closed.chmod(0o755)
        record = self.lint()
        self.assertEqual((record['result'], 'reason' in record), (first['result'], False))

    def test_missing_wiki_reports_off(self):
        self.acceptance()
        first = self.lint()
        self.wiki.rename(self.wiki.with_name('moved'))
        self.assertEqual(self.lint(), first)
        self.assertIsNone(lifecycle_api.lint_summary(str(self.root)))

    def test_disabled_scan_reports_off(self):
        self.configure(compile={'sourceScan': {'enabled': False}})
        self.acceptance()
        self.assertIsNone(self.lint())
        self.assertIsNone(lifecycle_api.lint_summary(str(self.root)))

    def test_unchecked_wiki_has_empty_counts(self):
        self.assertEqual(lifecycle_api.lint_summary(str(self.root)),
                         {**dict.fromkeys(ACCEPTANCE), 'checkedAt': None, 'interrupted': False})

    def test_vanished_card_is_dropped(self):
        self.acceptance()
        record, _ = self.reads(fail=('concepts/b.md',), error=FileNotFoundError)
        self.assertEqual((record['result']['cardCount'], record['errors']), (8, []))

    @unittest.skipIf(os.getuid() == 0, 'permissions do not stop root')
    def test_unreadable_card_recovers(self):
        self.card('concepts/a.md').chmod(0)
        self.assertEqual(self.lint()['result']['unreadable'], 1)
        (self.wiki / 'concepts' / 'a.md').chmod(0o644)
        self.assertEqual(self.lint()['result']['unreadable'], 0)

    def test_lone_surrogate_is_stored(self):
        self.card('concepts/a.md', key='\\ud800', aliases=['\\udbff'], related=['\\ud800', '\\udfff'])
        self.card('concepts/b.md')
        self.card('concepts/c.md')
        # The first card's facts are written to the record before the pass finishes.
        record = self.lint(expired=True)
        self.assertEqual((record['reason'], list(record['partial'])), ('lint_deadline', ['concepts/a.md']))
        record = self.lint()
        self.assertEqual((record['result']['missingRelated'], 'reason' in record), (1, False))

    def test_only_live_cards_give_keys(self):
        self.card('concepts/a.md', related=['old key'])
        self.card('concepts/gone.md', key='old key', status='discarded')
        self.assertEqual(self.lint()['result']['missingRelated'], 1)

    def test_invalid_record_restarts(self):
        self.acceptance()
        first = self.lint()
        for broken in ('not json', '[]', '{"version": 2}', json.dumps({**first, 'result': {'missingRelated': 'x'}}),
                       json.dumps({**first, 'partial': []})):
            self.path().write_text(broken, encoding='utf-8')
            record, read = self.reads()
            self.assertEqual((len(read), record['result']), (9, first['result']), broken)

    def test_bad_partial_facts_are_dropped(self):
        self.acceptance()
        self.lint(expired=True)
        record = self.record()
        record['partial'] = {'concepts/a.md': 1}
        self.path().write_text(json.dumps(record), encoding='utf-8')
        self.assertEqual(self.lint()['reason'], 'lint_failed')
        self.assertEqual(self.lint()['result'], {**ACCEPTANCE, 'cardCount': 9})


class WikiLintChildTests(WikiLintCase):
    def child(self, result):
        run = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
        with patch.object(sys, 'argv', ['wiki-lifecycle', '--cwd', str(self.root)]), \
                patch.object(lifecycle, 'run', **run), \
                patch.object(wiki_dedup_scan, 'run', return_value={}) as dedup:
            self.assertEqual(lifecycle.main(), 0)
        return dedup.call_count

    def test_run_failure_still_lints(self):
        self.acceptance()
        self.child(RuntimeError('boom'))
        self.assertEqual(self.record()['result']['cardCount'], 9)

    def test_lint_failure_marks_reason(self):
        self.acceptance()
        with patch.object(wiki_lint, 'scan', side_effect=RuntimeError('boom')):
            self.assertEqual(self.child({'route': 'selected'}), 1)
        record = self.record()
        self.assertEqual((record['reason'], 'result' in record), ('lint_failed', False))
        summary = lifecycle_api.lint_summary(str(self.root))
        self.assertEqual((summary['missingRelated'], summary['interrupted']), (None, True))

    def test_failed_writes_still_run_dedup(self):
        from memvane.wiki.workspace import api as workspace
        self.acceptance()
        with patch.object(workspace, 'write_state_atomic', side_effect=OSError('full')):
            self.assertEqual(self.child({'route': 'selected'}), 1)
        self.assertIsNone(self.record())

    def test_guard_trip_still_lints(self):
        self.acceptance()
        self.assertEqual(self.child({'route': 'selected', 'guard': {'wouldDelete': 9}}), 1)
        self.assertEqual(self.outcomes(), ['completed'])

    def test_skipped_routes_leave_record(self):
        self.acceptance()
        for result in ({'route': 'worktree'}, {'route': 'legacy'}, {'route': 'unavailable'},
                       {'route': None, 'gitOperation': 'rebase'}):
            self.child(result)
        with patch.object(wiki_selected_laya, 'selected', return_value=None):
            self.lint()
        with patch.object(wiki_selected_laya, 'selected', side_effect=ValueError('unproved')):
            self.lint()
        self.assertEqual((self.record(), self.events), (None, []))


if __name__ == '__main__':
    unittest.main()
