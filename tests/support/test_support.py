"""The shared fixtures do what tests rely on (run through ``support.test.mjs``)."""
from __future__ import annotations
import uuid

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import unittest

from tests.support.case import FixtureCase, require_fixture_env


class Case(FixtureCase):
    def test_each_test_gets_its_own_home_and_runtime_root_and_gives_them_back(self):
        run_home = Path(os.environ['HOME'])  # each probe nests under this test's HOME
        seen = []

        class Probe(FixtureCase):
            def runTest(inner):
                seen.append((os.environ['HOME'], os.environ['MEMVANE_TEST_RUNTIME_ROOT']))

        before = {key: os.environ.get(key) for key in ('HOME', 'MEMVANE_TEST_RUNTIME_ROOT', 'TMPDIR')}
        for _ in range(2):
            result = unittest.TestResult()
            Probe().run(result)
            self.assertEqual((result.errors, result.failures), ([], []))
        self.assertEqual({key: os.environ.get(key) for key in before}, before)
        self.assertEqual(len({home for home, _ in seen}), 2)
        for home, runtime in seen:
            self.assertEqual(Path(home).parent, run_home)
            self.assertEqual(runtime, str(Path(home) / 'rt'))

    def test_the_account_home_is_refused(self):
        import pwd
        account = pwd.getpwuid(os.getuid()).pw_dir
        saved = os.environ['HOME']
        os.environ['HOME'] = account
        try:
            with self.assertRaises(RuntimeError):
                require_fixture_env()
        finally:
            os.environ['HOME'] = saved

    def test_wait_until_returns_the_value_and_times_out_by_count(self):
        calls = []
        self.assertEqual(self.wait_until(lambda: calls.append(1) or (len(calls) >= 3 and 'ready')), 'ready')
        self.assertEqual(len(calls), 3)
        with self.assertRaises(AssertionError):
            self.wait_until(lambda: False, timeout=0.05)

    def test_waits_multiply_by_the_load_scale(self):
        from unittest import mock
        from tests.support import case
        for raw, expected in (('2.5', 2.5), ('0.2', 1.0), ('9', 4.0), ('nan', 1.0), ('x', 1.0)):
            with mock.patch.dict(os.environ, {case.TIME_SCALE_ENV: raw}):
                self.assertEqual(case.time_scale(), expected)
                self.assertEqual(case.scaled(2.0), 2.0 * expected)
        with mock.patch.dict(os.environ):
            os.environ.pop(case.TIME_SCALE_ENV, None)
            self.assertEqual(case.time_scale(), 1.0)
        # A stepped clock: the wait ends at the scaled deadline, counted in polls.
        now = [0.0]

        def polls(scale):
            now[0], seen = 0.0, []

            def predicate():
                seen.append(now[0])
                now[0] += 1.0
                return False
            with mock.patch.dict(os.environ, {case.TIME_SCALE_ENV: scale}), \
                    mock.patch.object(case.time, 'monotonic', lambda: now[0]), \
                    mock.patch.object(case.time, 'sleep', lambda _s: None):
                with self.assertRaises(AssertionError):
                    case.wait_until(predicate, timeout=3.0)
            return len(seen)
        self.assertEqual((polls('1'), polls('3')), (3, 9))


class Project(FixtureCase):
    def test_minimal_settings_cards_and_git(self):
        from memvane.wiki.card import api as card
        from tests.support.project import make_project
        project = make_project(self.home, name='alpha', skip_paths=['drafts/'])
        self.assertEqual(json.loads(project.settings_path.read_text()), {'name': 'alpha', 'skipPaths': ['drafts/']})
        self.assertNotEqual(project.raw_name, project.wiki_name)
        note = project.write_note('notes/a.md', 'The amber lantern glows.\n')
        path = project.write_card('concepts/a.md', title='Amber', body='The amber lantern glows.\n',
                                  sources=[note])
        text = path.read_text()
        meta, _ = card.parse_frontmatter(text)
        self.assertEqual(meta.get('status'), 'verified')
        self.assertEqual(meta.get('verifiedBodyHash'), card.card_body_hash(text))
        generated = project.write_card('concepts/b.md', title='B', body='x\n', status='generated')
        self.assertNotIn('verifiedBodyHash', generated.read_text())
        project.commit('fixture')
        self.assertEqual(project.git('rev-list', '--count', 'HEAD').strip(), '1')
        index = project.root / '.git' / 'index'
        self.assertLess(index.stat().st_mtime, time.time() - 1)
        linked = project.linked_worktree('side', 'side')
        self.assertTrue((linked.root / 'notes' / 'a.md').is_file())
        self.assertEqual(linked.raw_name, project.raw_name)


class Settings(FixtureCase):
    def test_expanded_merges_and_use_config_answers_only_that_root(self):
        from memvane.settings import api as settings
        from tests.support.project import make_project
        from tests.support.settings_fake import expanded, use_config
        project = make_project(self.home, name='beta')
        other = make_project(self.home, name='gamma', dirname='other')
        config = expanded(project, compile={'verify': {'maxPerRun': 3}})
        self.assertEqual(config['compile']['verify']['maxPerRun'], 3)
        self.assertIn('collections', config)
        use_config(self, project, config)
        self.assertEqual(settings.load_project_config(str(project.root / 'notes'))['compile']['verify']['maxPerRun'], 3)
        self.assertEqual(settings.find_project_config(str(project.root))['config'], config)
        self.assertNotEqual(settings.load_project_config(str(other.root)).get('compile', {}).get('verify', {})
                            .get('maxPerRun'), 3)


class Engines(FixtureCase):
    def test_fake_engines_record_every_call_and_fail_like_the_extractor(self):
        from memvane.wiki.engines import api as engines
        from tests.support.engines_fake import FakeEngines, script
        fake = FakeEngines({'verify': {'verdict': 'pass'}, 'dedup': lambda payload, argv: {'same': True}}).install(self)
        self.assertEqual(engines.run_extractor(['codex'], {'task': 'verify'}, 5, self.home),
                         ({'verdict': 'pass'}, None, 0))
        self.assertEqual(engines.run_extractor(['claude'], {'task': 'dedup'}, 5, self.home), ({'same': True}, None, 0))
        self.assertEqual([(c['task'], c['engine']) for c in fake.calls], [('verify', 'codex'), ('dedup', 'claude')])
        self.assertEqual(FakeEngines(returncode=127).run_extractor(['x'], {}, 1, self.home)[2], 127)
        self.assertEqual(FakeEngines(garbage=True).run_extractor(['x'], {}, 1, self.home)[1], 'invalid_extractor_json')
        self.assertEqual(FakeEngines(timeout=True).run_extractor(['x'], {}, 1, self.home)[1], 'extractor_timeout')
        argv = script(self.tmp, {'verdict': 'pass'})
        out = subprocess.run(argv, input='{}', capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(out.stdout), {'verdict': 'pass'})


class HotJournal(FixtureCase):
    def test_a_failing_start_up_file_ends_the_child(self):
        import sys
        from tests.support.child_start import write_sitecustomize
        cases = (('VALUE = 1\ndef answer():\n    return VALUE\n', 0, '1\n', ''),
                 ('import memvane_absent_module\n', 1, '', "No module named 'memvane_absent_module'"),
                 ('raise ValueError("fixture boom")\n', 1, '', 'fixture boom'))
        for source, code, out, message in cases:
            with self.subTest(source=source):
                write_sitecustomize(self.tmp, source)
                child = subprocess.run(
                    [sys.executable, '-B', '-c', 'import sitecustomize; print(sitecustomize.answer())'],
                    env={**os.environ, 'PYTHONPATH': str(self.tmp)}, capture_output=True, text=True, timeout=60)
                self.assertEqual((child.returncode, child.stdout), (code, out), child.stderr)
                self.assertIn(message, child.stderr)

    def test_the_hook_probe_ends_the_child_it_cannot_patch(self):
        import sys
        probe = Path(__file__).resolve().parents[1] / 'e2e' / 'hook_probe'
        env = {key: value for key, value in os.environ.items() if not key.startswith('MEMVANE_E2E_')}
        child = subprocess.run([sys.executable, '-B', '-c', 'print("ran")'], env={**env, 'PYTHONPATH': str(probe)},
                               capture_output=True, text=True, timeout=60)
        self.assertEqual((child.returncode, child.stdout), (1, ''), child.stderr)
        self.assertIn('MEMVANE_E2E_HOOK_LOG', child.stderr)

    def test_a_killed_writer_leaves_a_hot_journal(self):
        from tests.support.sqlite_hot_journal import kill_mid_write
        path = self.tmp / 'hot.sqlite'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE t(x)')
        _before, journal = kill_mid_write(path)
        self.assertGreater(journal.stat().st_size, 0)


class Provider(FixtureCase):
    def test_query_admission_follows_the_published_spec(self):
        from memvane.kernel.resource_deferred import ResourceDeferred
        from memvane.resident.api import admit_query
        from tests.support.fake_provider import FixtureProvider
        provider = FixtureProvider().install(self)
        refused = []
        for admitted in (False, True, False):
            provider.admit_queries(admitted)
            try:
                admit_query()
            except ResourceDeferred as exc:
                refused.append(str(exc))
            else:
                refused.append(None)
            self.assertEqual(provider.current().query_admission, 'admit' if admitted else 'refuse')
        self.assertEqual(refused, ['fixture_lexical_recall', None, 'fixture_lexical_recall'])

    def test_the_query_path_answers_the_published_query_embedding(self):
        from memvane.kernel.errors import IndexContractError
        from memvane.provider.api import is_reviewed_provider, query_vectors
        from tests.support.fake_provider import FixtureProvider
        provider = FixtureProvider(query_embedding='provider_unavailable').install(self)
        manifest = {'approvedProviderId': 'synthetic-provider', 'dimension': 2}
        handle = provider.reviewed_provider(manifest)
        self.assertTrue(is_reviewed_provider(handle))
        answers = []
        for embedding in ('provider_unavailable', 'vector'):
            provider.answer_queries(embedding)
            try:
                answers.append(query_vectors(handle, 'q', 1, chunks=False, allowed=frozenset(('provider_unavailable',))))
            except IndexContractError as exc:
                answers.append(str(exc))
        self.assertEqual(answers, ['provider_unavailable', ([[1.0, 0.0]], 1)])


class Builders(FixtureCase):
    def project(self, name='delta'):
        from tests.support.project import make_project
        project = make_project(self.home, name=name, dirname=name)
        note = project.write_note('notes.md', 'Field notes: the copper falcon nests on the tower.\n')
        project.write_card('concepts/falcon.md', title='Falcon protocol', sources=[note],
                           body='The falcon protocol keeps marker token zqfalconx for recall checks.\n')
        project.commit('fixture')
        return project

    def test_a_selected_install_recalls_in_process_and_through_the_hook_process(self):
        from tests.support.install_builder import build_install
        target = build_install(self, self.project())
        self.assertEqual(target.decision['state'], 'candidate')
        self.assertEqual(target.epoch(), target.epoch())
        self.assertEqual(target.settle().get('state'), 'unchanged')
        self.assertIn('zqfalconx', target.recall('what marker does the falcon protocol keep?'))
        # The hook child finds the fixture provider at the test runtime root (the subprocess seam).
        code, out, err = target.hook('recall', {
            'session_id': 's-' + uuid.uuid4().hex[:8], 'cwd': str(target.project.root), 'hook_event_name': 'UserPromptSubmit',
            'prompt': 'what marker does the falcon protocol keep?'})
        self.assertEqual(code, 0, err)
        self.assertIn('zqfalconx', json.loads(out)['hookSpecificOutput']['additionalContext'])
        with target.db() as db:
            self.assertEqual(db.execute('SELECT schema_version FROM store_meta').fetchone()[0], 4)

    def test_build_install_stops_at_each_step(self):
        from tests.support.install_builder import build_install
        target = build_install(self, self.project(), upto='prepared')
        self.assertEqual(target.decision, None)
        self.assertTrue(target.journal.exists())
        self.assertEqual(target.build()[-1].get('buildPhase'), 'ready')
        self.assertEqual(target.finalize()['status'], 'initial_build_finalized')
        self.assertEqual(target.activate()['status'], 'selected')

    def test_out_of_project_installs_share_one_home(self):
        from tests.support.install_builder import build_out_of_project
        installs = build_out_of_project(self, 2)
        self.assertEqual([i.install_id for i in installs], ['4' * 32, '5' * 32])
        self.assertEqual({i.decision['state'] for i in installs}, {'candidate'})
        self.assertEqual(len({i.decision['storePath'] for i in installs}), 2)

    def test_store_builder_publishes_and_ingests_through_sync(self):
        from tests.support import store_builder
        project = self.project('epsilon')
        empty_store, _handle, empty_head = store_builder.make_store(self, self.project('zeta'), publish=False)
        self.assertIsNone(empty_head['gen_id'])
        store, handle, head = store_builder.make_store(self, project, cards={'concepts/owl.md': ('Owl', 'Owls.\n')})
        self.assertIsNotNone(head['gen_id'])
        store_builder.ingest(store, handle, 'concepts/wren.md', project.card_text(title='Wren', body='Wrens.\n'))
        _fresh, after = store_builder.publish(store, handle)
        self.assertNotEqual(after['gen_id'], head['gen_id'])


class SeedSnapshots(FixtureCase):
    def _make_tree(self, name):
        root = self.tmp / name
        (root / '.git').mkdir(parents=True)
        (root / 'notes').mkdir(parents=True)
        (root / '.git' / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
        route = root / 'route.json'
        route.write_text('{"state":"selected"}\n', encoding='utf-8')
        note = root / 'notes' / 'a.md'
        note.write_text('original note\n', encoding='utf-8')
        db_path = root / 'store.sqlite'
        db = sqlite3.connect(str(db_path))
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)')
            db.execute("INSERT INTO items(val) VALUES ('seed')")
            db.commit()
        finally:
            db.close()
        return root, route, note, db_path

    def test_in_place_reset_preserves_pinned_inodes_and_cleans_extras(self):
        from tests.support.seed_case import SeedSnapshot
        root, route, note, db_path = self._make_tree('reset')
        snap = SeedSnapshot.capture(root, allow_in_place_reset=True)
        orig_db_ino = os.lstat(db_path).st_ino
        orig_route_ino = os.lstat(route).st_ino
        orig_note_mtime = os.lstat(note).st_mtime_ns
        # Mutate DB, overwrite route.json in-place, unlink non-pinned note, add extra files/dirs.
        db = sqlite3.connect(str(db_path))
        try:
            db.execute("INSERT INTO items(val) VALUES ('mutated')")
            db.commit()
        finally:
            db.close()
        route.write_text('{"state":"tampered"}\n', encoding='utf-8')
        note.unlink()
        extra_dir = root / 'registry'
        extra_dir.mkdir()
        (extra_dir / 'registry.sqlite').write_bytes(b'extra')
        (root / 'events.jsonl').write_text('{}\n', encoding='utf-8')

        snap.restore()

        self.assertFalse(extra_dir.exists())
        self.assertFalse((root / 'events.jsonl').exists())
        self.assertFalse((root / 'store.sqlite-wal').exists())
        self.assertEqual(os.lstat(db_path).st_ino, orig_db_ino)
        self.assertEqual(os.lstat(route).st_ino, orig_route_ino)
        self.assertEqual(route.read_text(encoding='utf-8'), '{"state":"selected"}\n')
        self.assertEqual(note.read_text(encoding='utf-8'), 'original note\n')
        self.assertEqual(os.lstat(note).st_mtime_ns, orig_note_mtime)
        db = sqlite3.connect(str(db_path))
        try:
            rows = db.execute('SELECT val FROM items').fetchall()
        finally:
            db.close()
        self.assertEqual(rows, [('seed',)])

    def test_fails_closed_on_replaced_inode_git_edit_or_immutable_mutation(self):
        from tests.support.seed_case import SeedSnapshot, SeedTamperedError
        # 1. Replacing a pinned inode fails even with allow_in_place_reset=True.
        root1, route1, _note1, _db1 = self._make_tree('inode')
        snap1 = SeedSnapshot.capture(root1, allow_in_place_reset=True)
        replacement = root1 / 'route.json.new'
        replacement.write_text('{"state":"selected"}\n', encoding='utf-8')
        os.replace(replacement, route1)
        with self.assertRaises(SeedTamperedError):
            snap1.restore()
        with self.assertRaises(SeedTamperedError):
            snap1.check_ready()

        # 2. Mutating .git/** fails even with allow_in_place_reset=True.
        root2, _route2, _note2, _db2 = self._make_tree('git')
        snap2 = SeedSnapshot.capture(root2, allow_in_place_reset=True)
        (root2 / '.git' / 'HEAD').write_text('ref: refs/heads/other\n', encoding='utf-8')
        with self.assertRaises(SeedTamperedError):
            snap2.restore()

        # 3. Mutating any file fails when allow_in_place_reset=False.
        root3, _route3, note3, _db3 = self._make_tree('strict')
        snap3 = SeedSnapshot.capture(root3, allow_in_place_reset=False)
        note3.write_text('changed\n', encoding='utf-8')
        with self.assertRaises(SeedTamperedError):
            snap3.restore()

    def test_seed_home_shares_seed_and_isolates_fresh_home(self):
        from tests.support.seed_case import SeedHome, fresh_home, uses_fresh_home
        seen = []

        class Probe(FixtureCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                cls._seed = SeedHome.create(cls, lambda b: (b.home / 'marker.txt').write_text('seed', encoding='utf-8'))

            def setUp(inner):
                if uses_fresh_home(inner):
                    super().setUp()
                else:
                    inner._seed.attach(inner)

            def test_first(inner):
                seen.append(('first', str(inner.home), (inner.home / 'extra.txt').exists()))
                (inner.home / 'extra.txt').write_text('dirty', encoding='utf-8')

            def test_second(inner):
                seen.append(('second', str(inner.home), (inner.home / 'extra.txt').exists()))

            @fresh_home
            def test_isolated(inner):
                seen.append(('isolated', str(inner.home), (inner.home / 'marker.txt').exists()))

        suite = unittest.TestSuite([Probe('test_first'), Probe('test_second'), Probe('test_isolated')])
        result = unittest.TestResult()
        suite.run(result)
        self.assertEqual((result.errors, result.failures), ([], []))
        self.assertEqual(seen[0][1], seen[1][1])
        self.assertFalse(seen[0][2])
        self.assertFalse(seen[1][2])
        self.assertNotEqual(seen[2][1], seen[0][1])
        self.assertFalse(seen[2][2])

    def test_poisoned_by_a_test_skips_restore_and_blocks_next_attach(self):
        from tests.support.seed_case import SeedHome, SeedTamperedError
        executed = []
        observed = {}

        class PoisonProbe(FixtureCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                cls._seed = SeedHome.create(
                    cls, lambda b: (b.home / 'marker.txt').write_text('seed', encoding='utf-8'),
                    allow_in_place_reset=True)

            def setUp(inner):
                if inner._testMethodName == 'test_second':
                    observed['marker'] = (inner._seed.home / 'marker.txt').read_text(encoding='utf-8')
                inner._seed.attach(inner)

            def test_first(inner):
                executed.append('first')
                (inner.home / 'marker.txt').write_text('left by a live child', encoding='utf-8')
                inner._seed.snapshot.poison('hook_group', '4242', 'still present after SIGKILL')
                inner.fail('group not settled')

            def test_second(inner):
                executed.append('second')

        suite = unittest.TestSuite([PoisonProbe('test_first'), PoisonProbe('test_second')])
        result = unittest.TestResult()
        suite.run(result)

        snap = PoisonProbe._seed.snapshot
        self.assertEqual(executed, ['first'])
        # The restore was refused: the HOME keeps what the test left.
        self.assertEqual(observed, {'marker': 'left by a live child'})
        self.assertEqual((snap.poisoned_stage, snap.poisoned_path), ('hook_group', '4242'))
        self.assertEqual([case._testMethodName for case, _ in result.failures],
                         ['test_first', 'test_first', 'test_second'])
        self.assertIn('group not settled', result.failures[0][1])
        for _, trace in result.failures[1:]:
            self.assertIn('SeedTamperedError', trace)
            self.assertIn('hook_group (4242): still present after SIGKILL', trace)
        self.assertEqual(result.errors, [])
        snap.poison('later', '.', 'ignored')
        with self.assertRaisesRegex(SeedTamperedError, r'hook_group \(4242\)'):
            snap.check_ready()

    def test_partial_restore_oserror_poisons_seed_and_blocks_next_attach(self):
        from unittest import mock
        from tests.support import seed_case
        from tests.support.seed_case import SeedHome, SeedTamperedError

        # 1. Partial write failure: first file restores cleanly, second file fails with OSError.
        executed = []
        observed = {}

        class WriteFailProbe(FixtureCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()

                def build(b):
                    notes = b.home / 'notes'
                    notes.mkdir()
                    (notes / 'a.md').write_text('seed-a\n', encoding='utf-8')
                    (notes / 'b.md').write_text('seed-b\n', encoding='utf-8')
                    return None

                cls._seed = SeedHome.create(cls, build, allow_in_place_reset=True)

            def setUp(inner):
                if inner._testMethodName == 'test_second':
                    observed['a'] = (inner._seed.home / 'notes' / 'a.md').read_text(encoding='utf-8')
                    observed['b'] = (inner._seed.home / 'notes' / 'b.md').read_text(encoding='utf-8')
                inner._seed.attach(inner)

            def test_first(inner):
                executed.append('first')
                (inner.home / 'notes' / 'a.md').write_text('dirty-a\n', encoding='utf-8')
                (inner.home / 'notes' / 'b.md').write_text('dirty-b\n', encoding='utf-8')

            def test_second(inner):
                executed.append('second')

        real_open = os.open

        def fail_on_b(path, flags, *args, **kwargs):
            if Path(path).name == 'b.md' and (flags & os.O_RDWR):
                raise OSError('injected write failure')
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(seed_case.os, 'open', side_effect=fail_on_b):
            suite = unittest.TestSuite([WriteFailProbe('test_first'), WriteFailProbe('test_second')])
            result = unittest.TestResult()
            suite.run(result)

        snap = WriteFailProbe._seed.snapshot
        self.assertEqual(executed, ['first'])
        self.assertEqual(observed, {'a': 'seed-a\n', 'b': 'dirty-b\n'})
        self.assertEqual(snap.poisoned_stage, 'restore_file:write')
        self.assertEqual(snap.poisoned_path, 'notes/b.md')
        self.assertIn('restore_file:write', snap.poisoned)
        self.assertIn('notes/b.md', snap.poisoned)
        self.assertIn('OSError: injected write failure', snap.poisoned)
        self.assertTrue(issubclass(SeedTamperedError, AssertionError))
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(len(result.failures), 1)
        err_case, err_tb = result.errors[0]
        fail_case, fail_tb = result.failures[0]
        self.assertEqual(err_case._testMethodName, 'test_first')
        self.assertIn('OSError: injected write failure', err_tb)
        self.assertEqual(fail_case._testMethodName, 'test_second')
        self.assertIn('SeedTamperedError', fail_tb)
        self.assertIn('restore_file:write', fail_tb)
        self.assertIn('notes/b.md', fail_tb)
        self.assertIn('OSError: injected write failure', fail_tb)
        with self.assertRaisesRegex(SeedTamperedError, r'restore_file:write.*notes/b\.md'):
            snap.check_ready()

        # 2. Partial delete failure: first extra file unlinks cleanly, second fails with OSError.
        del_executed = []
        del_observed = {}

        class DeleteFailProbe(FixtureCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()

                def build(b):
                    (b.home / 'seed.txt').write_text('seed\n', encoding='utf-8')
                    return None

                cls._seed = SeedHome.create(cls, build, allow_in_place_reset=True)

            def setUp(inner):
                if inner._testMethodName == 'test_second':
                    del_observed['a_exists'] = (inner._seed.home / 'extra_a.txt').exists()
                    del_observed['b_exists'] = (inner._seed.home / 'extra_b.txt').exists()
                inner._seed.attach(inner)

            def test_first(inner):
                del_executed.append('first')
                (inner.home / 'extra_a.txt').write_text('a\n', encoding='utf-8')
                (inner.home / 'extra_b.txt').write_text('b\n', encoding='utf-8')

            def test_second(inner):
                del_executed.append('second')

        real_unlink = os.unlink
        injected_delete = {'fired': False}

        def fail_on_extra_b(path, *args, **kwargs):
            if Path(path).name == 'extra_b.txt' and not injected_delete['fired']:
                injected_delete['fired'] = True
                raise OSError('injected delete failure')
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(seed_case.os, 'unlink', side_effect=fail_on_extra_b):
            suite2 = unittest.TestSuite([DeleteFailProbe('test_first'), DeleteFailProbe('test_second')])
            result2 = unittest.TestResult()
            suite2.run(result2)

        snap2 = DeleteFailProbe._seed.snapshot
        self.assertEqual(del_executed, ['first'])
        self.assertEqual(del_observed, {'a_exists': False, 'b_exists': True})
        self.assertEqual(snap2.poisoned_stage, 'remove_extra_file')
        self.assertEqual(snap2.poisoned_path, 'extra_b.txt')
        self.assertIn('remove_extra_file', snap2.poisoned)
        self.assertIn('extra_b.txt', snap2.poisoned)
        self.assertIn('OSError: injected delete failure', snap2.poisoned)
        self.assertEqual(len(result2.errors), 1)
        self.assertEqual(len(result2.failures), 1)
        del_err_case, del_err_tb = result2.errors[0]
        del_fail_case, del_fail_tb = result2.failures[0]
        self.assertEqual(del_err_case._testMethodName, 'test_first')
        self.assertIn('OSError: injected delete failure', del_err_tb)
        self.assertEqual(del_fail_case._testMethodName, 'test_second')
        self.assertIn('SeedTamperedError', del_fail_tb)
        self.assertIn('remove_extra_file', del_fail_tb)
        self.assertIn('extra_b.txt', del_fail_tb)
        self.assertIn('OSError: injected delete failure', del_fail_tb)
        with self.assertRaisesRegex(SeedTamperedError, r'remove_extra_file.*extra_b\.txt'):
            snap2.check_ready()

    def test_walk_scandir_eio_poisons_seed_blocks_reattach_and_fails_capture(self):
        import errno
        from unittest import mock
        from tests.support import seed_case
        from tests.support.seed_case import SeedHome, SeedSnapshot, SeedTamperedError

        # 1. Control: without scandir error, extra file in an existing subdir is removed cleanly.
        ctrl_root = self.tmp / 'walk-control'
        ctrl_sticky = ctrl_root / 'scratch'
        ctrl_sticky.mkdir(parents=True)
        (ctrl_sticky / 'original').write_text('seed', encoding='utf-8')
        ctrl_snap = SeedSnapshot.capture(ctrl_root, allow_in_place_reset=True)
        ctrl_extra = ctrl_sticky / 'case-one-extra'
        ctrl_extra.write_text('first case', encoding='utf-8')
        ctrl_snap.restore()
        self.assertFalse(ctrl_extra.exists())
        self.assertIsNone(ctrl_snap.poisoned)
        ctrl_snap.check_ready()

        # 2. Persistent EIO on existing dir during restore (ensure_traversable walk) poisons seed
        # and blocks next class attach so second test body never runs.
        executed = []
        observed = {}

        class WalkFailProbe(FixtureCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()

                def build(b):
                    sticky = b.home / 'scratch'
                    sticky.mkdir()
                    (sticky / 'original').write_text('seed', encoding='utf-8')
                    return sticky

                cls._seed = SeedHome.create(cls, build, allow_in_place_reset=True)

            def setUp(inner):
                if inner._testMethodName == 'test_second':
                    observed['extra_exists'] = (inner._seed.state / 'case-one-extra').exists()
                inner._seed.attach(inner)

            def test_first(inner):
                executed.append('first')
                (inner._seed.state / 'case-one-extra').write_text('first case', encoding='utf-8')

            def test_second(inner):
                executed.append('second')

        real_scandir = os.scandir
        target_sticky = {'path': None}
        attempts = {'count': 0}

        def fail_sticky_scandir(path='.'):
            if target_sticky['path'] is not None and Path(path).resolve() == target_sticky['path']:
                attempts['count'] += 1
                raise OSError(errno.EIO, 'injected scandir I/O error', str(path))
            return real_scandir(path)

        # Build the seed first, then arm persistent EIO for restore + reattach.
        WalkFailProbe.setUpClass()
        try:
            target_sticky['path'] = WalkFailProbe._seed.state.resolve()
            with mock.patch.object(seed_case.os, 'scandir', side_effect=fail_sticky_scandir):
                result = unittest.TestResult()
                WalkFailProbe('test_first').run(result)
                WalkFailProbe('test_second').run(result)
        finally:
            WalkFailProbe.tearDownClass()
            WalkFailProbe.doClassCleanups()

        snap = WalkFailProbe._seed.snapshot
        self.assertEqual(executed, ['first'])
        self.assertEqual(attempts['count'], 1)
        self.assertEqual(observed, {'extra_exists': True})
        self.assertEqual(snap.poisoned_stage, 'ensure_traversable')
        self.assertEqual(snap.poisoned_path, 'scratch')
        self.assertIn('ensure_traversable', snap.poisoned)
        self.assertIn('scratch', snap.poisoned)
        self.assertIn('OSError', snap.poisoned)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors[0][0]._testMethodName, 'test_first')
        self.assertIn('injected scandir I/O error', result.errors[0][1])
        self.assertEqual(result.failures[0][0]._testMethodName, 'test_second')
        self.assertIn('SeedTamperedError', result.failures[0][1])
        self.assertIn('ensure_traversable', result.failures[0][1])
        self.assertIn('scratch', result.failures[0][1])
        with self.assertRaisesRegex(SeedTamperedError, r'ensure_traversable.*scratch'):
            snap.check_ready()

        # 3. EIO on the second os.walk (remove_extra_walk) after ensure_traversable succeeds also poisons seed.
        rem_root = self.tmp / 'walk-remove'
        rem_sticky = rem_root / 'scratch'
        rem_sticky.mkdir(parents=True)
        (rem_sticky / 'original').write_text('seed', encoding='utf-8')
        rem_snap = SeedSnapshot.capture(rem_root, allow_in_place_reset=True)
        rem_extra = rem_sticky / 'extra'
        rem_extra.write_text('dirty', encoding='utf-8')
        seen = {'n': 0}

        def fail_second_scan(path='.'):
            if Path(path).resolve() == rem_sticky.resolve():
                seen['n'] += 1
                if seen['n'] >= 2:
                    raise OSError(errno.EIO, 'injected remove walk I/O error', str(path))
            return real_scandir(path)

        with mock.patch.object(seed_case.os, 'scandir', side_effect=fail_second_scan):
            with self.assertRaisesRegex(OSError, 'injected remove walk I/O error'):
                rem_snap.restore()
        self.assertTrue(rem_extra.exists())
        self.assertEqual(rem_snap.poisoned_stage, 'remove_extra_walk')
        self.assertEqual(rem_snap.poisoned_path, 'scratch')
        with self.assertRaisesRegex(SeedTamperedError, r'remove_extra_walk.*scratch'):
            rem_snap.check_ready()

        # 4. Capture fails closed (never creates an incomplete snapshot) if scandir raises in either walk.
        for fail_on_call in (1, 2):
            cap_root = self.tmp / f'walk-capture-{fail_on_call}'
            cap_sub = cap_root / 'sub'
            cap_sub.mkdir(parents=True)
            (cap_sub / 'a.txt').write_text('seed', encoding='utf-8')
            cap_seen = {'n': 0}

            def fail_capture_scan(path='.'):
                if Path(path).resolve() == cap_sub.resolve():
                    cap_seen['n'] += 1
                    if cap_seen['n'] == fail_on_call:
                        raise OSError(errno.EIO, 'injected capture I/O error', str(path))
                return real_scandir(path)

            with self.subTest(fail_on_call=fail_on_call), \
                    mock.patch.object(seed_case.os, 'scandir', side_effect=fail_capture_scan):
                with self.assertRaisesRegex(OSError, 'injected capture I/O error'):
                    SeedSnapshot.capture(cap_root, allow_in_place_reset=True)


if __name__ == '__main__':
    unittest.main()
