"""Age pruning past the card limit (``wiki_prune``), one test per state-table cell.

State table: ``docs/dev/progress-wiki-stale-retire.md``, section "카드 상한 제거와 초과
정리". Every card comes from this release's compile writer through the compile worker
(fake host CLI) and the real verify worker; its ``updated`` is the writer's own date
(``wiki_compile.today``). The verification and lifecycle entry points take fixture dates.
``PRUNE_CARD_LIMIT`` is lowered so a handful of cards stands for 10,000; one test runs the
real limit with 10,001 copies of a writer card. Paid calls are the fake CLI's calls.
"""
from __future__ import annotations

import builtins
import contextlib
from datetime import date, datetime, time, timedelta, timezone
import errno
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time as wall_time
from types import SimpleNamespace
from unittest import mock

from memvane.wiki.compile import supersession, wiki_compile as writer, wiki_compile_worker as worker
from memvane.wiki.compile.tests.release_tags import archived_tag
from memvane.wiki.intake import api as intake
from memvane.wiki.lifecycle import api as lifecycle, types as lifecycle_types
from memvane.wiki.lifecycle import wiki_prune, wiki_source_retire
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config

BASE = date(2024, 1, 1)
REPO = Path(__file__).resolve().parents[5]
TESTS = Path(__file__).resolve().parents[1]
PASS = {'verdict': 'pass', 'claims': [{'claim': 'c', 'supported': True, 'quote': 'q'}], 'reasons': []}


class AgePrune(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root.resolve()
        self.wiki = self.root / '.memvane/wiki'
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False},
                                                      'extractor': {'builtins': ['claude']}})
        use_config(self, self.project, self.config)
        raw, wiki = self.project.raw_name, self.project.wiki_name
        self.decision = {
            'state': 'candidate', 'projectRoot': str(self.root),
            'installId': 'a' * 32, 'generation': 'g-' + 'b' * 32,
            'scopeId': 'c' * 32, 'storeIncarnation': 'd' * 32,
            'collections': [{'name': raw, 'role': 'raw', 'sourceRoot': str(self.root)},
                            {'name': wiki, 'role': 'wiki', 'sourceRoot': str(self.wiki)}],
            'collectionRoots': {raw: str(self.root), wiki: str(self.wiki)},
            'recallSettings': {'skipPaths': []},
        }
        self.bound = (self.decision, {'productRouteAllowed': True})
        self.answers = []
        self.fake = FakeEngines({'extract': lambda payload, argv: {'candidates': self.answers.pop(0)},
                                 'verify': PASS}).install(self)
        self.activity = []
        self.written_on = BASE
        self.verified_on = BASE
        from memvane.diagnostics import api as event_log
        real_wiki_event = event_log.wiki

        def activity(state_root, action, rel, title, **kwargs):
            self.activity.append((action, rel.rsplit('/', 1)[-1][:-3], kwargs.get('reason')))
            return real_wiki_event(state_root, action, rel, title, **kwargs)
        self.lifecycle_log = self.home / 'lifecycle.log'
        for item in (mock.patch.dict(os.environ, {'QMD_DIRTY_QUEUE': str(self.root / 'dirty-queue'),
                                                  'QMD_SYNC_STATE_DIR': str(self.home / 'scan-state'),
                                                  'QMD_WIKI_LIFECYCLE_LOG': str(self.lifecycle_log),
                                                  'QMD_SOURCE_SCAN_MAX': '', 'QMD_ENGINE': 'claude'}),
                     mock.patch.object(workspace, 'selected', side_effect=lambda _root: self.bound),
                     mock.patch.object(workspace, 'recheck'),
                     mock.patch.object(workspace, 'request_sync'),
                     mock.patch.object(workspace, 'request_compile'),
                     mock.patch.object(event_log, 'wiki', side_effect=activity),
                     mock.patch.object(worker, 'gather_similar_pages', return_value=[]),
                     mock.patch.object(worker, 'compile_candidate', side_effect=self.write),
                     mock.patch.object(writer, 'today', side_effect=lambda: self.written_on.isoformat()),
                     mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 4)):
            item.start()
            self.addCleanup(item.stop)
        self.prune_override = mock.patch.object(wiki_prune, 'ENABLED', True, create=True)
        self.prune_override.start()
        self.addCleanup(self.prune_override.stop)

    # -- writers -------------------------------------------------------------------------------
    def write(self, root, candidate, final_reason=None, check=False):
        """The compile worker's ``wiki-compile`` child, run in this process."""
        if not check and (ticket := candidate.get('_compileSibling')):
            self.assertTrue(writer._bind_writer_ticket(root, candidate, ticket))
        with workspace.card_write_lock(root), workspace.mutation_lock(root), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = writer._compile_locked(root, self.config, self.config['compile'], self.wiki,
                                          candidate, budget_final=final_reason, check=check)
        lines = out.getvalue().splitlines()
        result = json.loads(lines[-1]) if lines else {}
        return result if code == 0 or result.get('action') == 'write-failed' else None

    def job(self, rel):
        return {'ts': '2026-11-28T00:00:00Z', 'trigger': 'session_start_source', 'engine': 'claude',
                'cwd': str(self.root), 'source': {'kind': 'file', 'path': rel, 'collection': self.project.raw_name},
                'selectedRoute': workspace.route_identity(self.bound)}

    def compile(self, rel, *titles, day=0):
        """One paid extraction of ``rel`` answering ``titles``, written on ``BASE + day``."""
        self.written_on = BASE + timedelta(days=day)
        self.answers.append([{'title': t, 'summary': f'Durable decision about {t.lower()}.'} for t in titles])
        before = len(self.log())
        result = worker.process_job_settled(self.root, self.config, self.config['compile'], self.job(rel))
        return result, [row.get('reason') for row in self.log()[before:] if row.get('reason')]

    def cards_of(self, count, *, day=0, step=0, verify=True, prefix='topic'):
        """``count`` sources with one card each; card ``i`` is written on ``day + i * step``."""
        for index in range(count):
            rel = f'docs/{prefix}-{index}.md'
            self.project.write_note(rel, f'# {prefix} {index}\n\nDurable decision {index}.\n')
            self.assertEqual(self.compile(rel, f'{prefix.title()} {index}', day=day + index * step)[0][:2],
                             (True, False))
        if verify:
            self.run_verify()
        self.fake.calls.clear()

    def direct(self, rel, title, *, trigger, day=0):
        """The writer's call for one card of ``rel`` as it is now, with ``trigger``."""
        self.written_on = BASE + timedelta(days=day)
        revision = self.project.revision(self.root / rel)
        ref = {k: revision[k] for k in ('kind', 'path', 'collection')}
        result = self.write(self.root, {'title': title, 'summary': f'Durable decision about {title.lower()}.',
                                        'sources': [ref], 'authoritativeSources': [ref],
                                        'sourceRevisions': [revision], 'engine': 'claude', 'trigger': trigger})
        self.assertEqual(result['action'], 'created', result)

    def run_verify(self):
        stamp = datetime.combine(self.verified_on, time(), timezone.utc)
        for _ in range(20):
            verify.run(self.root, self.config, self.config['compile'], now=stamp)
            if not self.open_rows():
                return
        self.fail(f'verify rows left open: {self.open_rows()}')

    # -- lifecycle -----------------------------------------------------------------------------
    def lifecycle(self, age_days):
        """One lifecycle run on ``BASE + age_days``."""
        return lifecycle.run_pass(str(self.root), now=BASE + timedelta(days=age_days))

    def released(self, tag, script, *args, day=0):
        bundle = archived_tag(REPO, self.tmp, tag)
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO))),
               'MEMVANE_TEST_CARD_DATE': (BASE + timedelta(days=day)).isoformat()}
        child = subprocess.run([sys.executable, '-B', str(TESTS / script), str(bundle), *map(str, args)],
                               cwd=bundle, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr)
        return json.loads(child.stdout.splitlines()[-1])

    # -- observation ---------------------------------------------------------------------------
    def log(self):
        return pipeline.log_rows(self.root, 'candidate')

    def calls(self, task):
        return sum(1 for call in self.fake.calls if call['task'] == task)

    def cards(self):
        return sorted(path.stem for path in self.wiki.rglob('*.md') if path.parent != self.wiki)

    def path(self, name):
        return next(self.wiki.rglob(f'{name}.md'))

    def open_rows(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            rows = store.queued_jobs('verify', states=('queued', 'claimed'))
        return sorted(row['payload']['targetPath'].rsplit('/', 1)[-1][:-3] for row in rows)

    def pruned(self):
        if not self.lifecycle_log.exists():
            return []
        return [Path(line.split(' PRUNE pruned_by_age ', 1)[1].split(' (updated=', 1)[0]).stem
                for line in self.lifecycle_log.read_text(encoding='utf-8').splitlines()
                if ' PRUNE pruned_by_age ' in line and line.endswith((': deleted', ': deleted_unconfirmed'))]

    def queue_rows(self):
        from tests.support.queue_files import pending_text
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        return [json.loads(line) for line in pending_text(queue).splitlines() if line.strip()]

    def archived(self):
        return sorted((self.root / '.memvane/compile/retired-wiki').glob('*'))

    # -- the real limits -----------------------------------------------------------------------
    def test_disabled_age_prune_preserves_10001_cards_and_writes_no_prune_state(self):
        self.prune_override.stop()
        self.cards_of(1)
        card = self.path('topic-0')
        for index in range(10_000):
            shutil.copyfile(card, card.with_name(f'topic-copy-{index:05}.md'))
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 10_000):
            preview = lifecycle.dry_run(str(self.root), now=BASE + timedelta(days=731))
            result = self.lifecycle(731)
        self.assertEqual((result['cards'], result['pruned'], len(self.cards())), (10_001, 0, 10_001))
        self.assertEqual((preview['prune']['enabled'], preview['prune']['candidates'],
                          preview['prune']['wouldDelete']), (False, 1, 0))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            for kind in ('prune_intent', 'pruned_revision', 'verify'):
                self.assertEqual(len(store.suppressions(kind)), 0, kind)
        self.assertEqual(list(workspace.state_dir().glob('*-wiki-prune-*.json')), [])

    def test_invalid_utf8_census_recovers_and_finishes_lifecycle(self):
        self.cards_of(1)
        self.lifecycle(0)
        path, = workspace.state_dir().glob('*-wiki-lifecycle.json')
        path.write_bytes(path.read_bytes() + b'\xff')
        with self.assertLogs(level='WARNING') as messages:
            result = self.lifecycle(0)
        self.assertTrue(result['census']['complete'])
        self.assertEqual((result['cards'], result['retired']), (1, 0))
        self.assertEqual(json.loads(path.read_text())['guardCensus']['seen'], 1)
        self.assertIn('UnicodeDecodeError', ' '.join(messages.output))

    def test_retirement_accepts_verified_cards_written_by_all_three_releases(self):
        for tag in ('v1.1.4', 'v1.1.5', 'v1.1.6'):
            with self.subTest(tag=tag):
                rel = 'docs/source.md'
                source = self.project.write_note(rel, f'Durable product migration for {tag}.\n')
                revision = self.project.revision(source)
                title = f'Release Card {tag[-1]}'
                args = (self.root, json.dumps(self.config), json.dumps(self.bound))
                outcome = self.released(tag, 'tagged_superseded_cards.py', *args, '--verify', title)
                self.assertEqual(outcome, {'actions': ['created'], 'verified': 1})
                card = self.path(f'release-card-{tag[-1]}')
                self.assertIn('status: verified', card.read_text())
                self.assertEqual(self.open_rows(), [])
                # The compatibility proof must cover title and body together.
                original = card.read_bytes()
                card.write_bytes(original.replace(title.encode(), b'Human title', 1))
                source.unlink()
                retire = lambda: lifecycle.retire_deleted_source(
                    self.root, self.config, self.bound, self.project.raw_name, rel, revision['sha256'])
                self.assertEqual(retire()['state'], 'held_ownership')
                card.write_bytes(original)
                self.assertEqual(retire()['state'], 'retired')
                self.assertFalse(card.exists())
                self.assertEqual(sum(path.suffix == '.md' for path in self.archived()), int(tag[-1]) - 3)

    def test_expired_release_cards_retire_like_main(self):
        for tag in ('v1.1.4', 'v1.1.5', 'v1.1.6'):
            with self.subTest(tag=tag):
                rel = 'docs/source.md'
                source = self.project.write_note(rel, f'Durable product migration for {tag}.\n')
                sha = self.project.revision(source)['sha256']
                args = (self.root, json.dumps(self.config), json.dumps(self.bound))
                for title in ('Baseline ' + tag[-1], 'Current ' + tag[-1]):
                    self.assertEqual(self.released(tag, 'tagged_superseded_cards.py', *args, '--verify', title),
                                     {'actions': ['created'], 'verified': 1})
                retained = self.released(tag, 'tagged_retirement.py', *args, 'retain',
                                         wall_time.time() + 31 * 86_400)
                self.assertEqual(retained['terminal']['publishTxns'], 4)
                source.unlink()
                current = self.path(f'current-{tag[-1]}')
                baseline_card = self.path(f'baseline-{tag[-1]}')
                saved = self.tmp / current.name
                current.rename(saved)
                baseline = self.released('v1.1.6', 'tagged_retirement.py', *args, 'retire', rel, sha)
                self.assertFalse(baseline_card.exists())
                self.assertEqual(baseline['state'], 'retired')
                saved.rename(current)
                before = len(self.archived())
                result = lifecycle.retire_deleted_source(self.root, self.config, self.bound,
                                                         self.project.raw_name, rel, sha)
                active = current.exists()
                current.unlink(missing_ok=True)
                self.assertEqual(result, baseline)
                self.assertEqual((active, len(self.archived()) - before, self.calls('extract')),
                                 (False, 2, 0))

    def test_current_writer_promotes_the_full_verified_release_chain(self):
        rel = 'docs/source.md'
        source = self.project.write_note(rel, 'A verified release card with two publish transactions.\n')
        args = (self.root, json.dumps(self.config), json.dumps(self.bound))
        self.assertEqual(self.released('v1.1.6', 'tagged_superseded_cards.py',
                                       *args, '--verify', 'Release Card')['verified'], 1)
        source.write_text('The current writer updates the released decision.\n')
        self.assertEqual(self.compile(rel, 'Release Card')[0][:2], (True, False))
        self.run_verify()
        page = self.path('release-card')
        with pipeline.open_pipeline(self.root) as store:
            promoted = store.get_suppression('card_image', page.relative_to(self.root).as_posix())
            pruned = store.prune_terminal(wall_time.time_ns() + 31 * 86_400 * 10**9)['publishTxns']
        self.assertEqual((promoted is not None, pruned > 2), (True, True))
        sha = self.project.revision(source)['sha256']
        source.unlink()
        original = page.read_bytes()
        page.write_bytes(original.replace(b'Release Card', b'Human title', 1))
        retire = lambda: lifecycle.retire_deleted_source(self.root, self.config, self.bound,
                                                         self.project.raw_name, rel, sha)['state']
        self.assertEqual(retire(), 'held_ownership')
        page.write_bytes(original)
        self.assertEqual((retire(), len(self.archived()), self.calls('extract')), ('retired', 2, 1))

    def released_card(self):
        rel = 'docs/source.md'
        source = self.project.write_note(rel, 'The released writer created this decision.\n')
        args = (self.root, json.dumps(self.config), json.dumps(self.bound))
        self.assertEqual(self.released('v1.1.6', 'tagged_superseded_cards.py',
                                       *args, '--verify', 'Release Card')['verified'], 1)
        return rel, source, self.path('release-card')

    def expire_publish_transactions_in_release(self, expected):
        result = self.released('v1.1.6', 'tagged_retirement.py', self.root, json.dumps(self.config),
                               json.dumps(self.bound), 'retain', wall_time.time() + 31 * 86_400)
        self.assertEqual(result['terminal']['publishTxns'], expected)

    def test_release_edit_carried_by_current_writer_stays_owned_by_editor(self):
        rel, source, page = self.released_card()
        page.write_bytes(page.read_bytes().replace(b'title: "Release Card"', b'title: "Owner title"', 1))
        source.write_text('The current writer updates the released decision.\n', encoding='utf-8')
        self.assertEqual(self.compile(rel, 'Release Card')[0][:2], (True, False))
        self.run_verify()
        live = page.read_bytes()
        self.assertIn(b'Owner title', live)
        key = page.relative_to(self.root).as_posix()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNotNone(store.get_suppression('unowned_card', key))
            self.assertIsNone(store.get_suppression('card_image', key))

        self.expire_publish_transactions_in_release(3)
        sha = self.project.revision(source)['sha256']
        source.unlink()
        result = lifecycle.retire_deleted_source(self.root, self.config, self.bound, self.project.raw_name, rel, sha)
        self.assertEqual((result['state'], page.read_bytes(), self.archived()), ('held_ownership', live, []))

        source.write_text('A third revision uses a different title.\n', encoding='utf-8')
        self.assertEqual(self.compile(rel, 'New Header')[0][:2], (True, False))
        self.run_verify()
        self.fake.calls.clear()
        self.assertEqual(supersession.settle(self.root, self.bound), 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            row = store.get_suppression('supersession', rel)['payload']
        self.assertEqual((row['outcome'], row['heldCards']), ('held_ownership', ['concepts/release-card.md']))
        self.assertEqual((page.read_bytes(), self.archived()), (live, []))
        self.assertEqual((self.calls('extract'), self.calls('verify')), (0, 0))

        page.unlink()
        source.write_text('A fresh revision recreates the removed card.\n', encoding='utf-8')
        self.assertEqual(self.compile(rel, 'Release Card')[0][:2], (True, False))
        self.run_verify()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.get_suppression('unowned_card', key))
            self.assertIsNotNone(store.get_suppression('card_image', key))
        self.assertNotIn(b'Owner title', page.read_bytes())

    def test_release_edit_mismatch_is_committed_when_the_publish_recovers(self):
        rel, source, page = self.released_card()
        page.write_bytes(page.read_bytes().replace(b'title: "Release Card"', b'title: "Owner title"', 1))
        source.write_text('A replacement exchanges the edited released card.\n', encoding='utf-8')
        self.assertEqual(self.compile(rel, 'Release Card')[0][:2], (True, False))
        key = page.relative_to(self.root).as_posix()
        parent_inode = page.parent.stat().st_ino
        source_sha = self.project.revision(source)['sha256'].encode()
        fsync = os.fsync

        def stop_after_exchange(fd):
            if os.fstat(fd).st_ino == parent_inode and source_sha in page.read_bytes():
                raise OSError('temporary directory fsync failure after exchange')
            fsync(fd)

        stamp = datetime.combine(self.verified_on, time(), timezone.utc)
        with mock.patch.object(os, 'fsync', stop_after_exchange):
            self.assertEqual(verify.run(self.root, self.config, self.config['compile'], now=stamp)['processed'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.open_publish_txns()), 1)
            self.assertIsNone(store.get_suppression('unowned_card', key))
        recovered, = pipeline.recover_publishes(self.root, self.wiki)
        self.assertEqual(recovered.state, 'published')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.open_publish_txns(), [])
            self.assertIsNotNone(store.get_suppression('unowned_card', key))
        self.run_verify()
        self.assertEqual((self.calls('extract'), self.calls('verify')), (1, 1))
        self.expire_publish_transactions_in_release(3)
        sha = self.project.revision(source)['sha256']
        source.unlink()
        result = lifecycle.retire_deleted_source(self.root, self.config, self.bound, self.project.raw_name, rel, sha)
        self.assertEqual((result['state'], page.exists(), self.archived()), ('held_ownership', True, []))

    def test_update_after_release_evidence_expires_can_still_be_archived(self):
        rel, source, page = self.released_card()
        self.expire_publish_transactions_in_release(2)
        source.write_text('The current writer updates a card with no retained history.\n', encoding='utf-8')
        self.assertEqual(self.compile(rel, 'Release Card')[0][:2], (True, False))
        self.run_verify()
        key = page.relative_to(self.root).as_posix()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.get_suppression('unowned_card', key))
            self.assertIsNone(store.get_suppression('card_image', key))
        self.expire_publish_transactions_in_release(1)
        sha = self.project.revision(source)['sha256']
        source.unlink()
        result = lifecycle.retire_deleted_source(self.root, self.config, self.bound, self.project.raw_name, rel, sha)
        self.assertEqual((result['state'], page.exists(), len(self.archived())), ('retired', False, 2))

    def pending_supersessions(self, *, released=True, extra_old_card=False):
        first, second = 'docs/source.md', 'docs/z-source.md'
        self.project.write_note(first, 'Old source for the first pending attempt.\n')
        if released:
            args = (self.root, json.dumps(self.config), json.dumps(self.bound))
            self.assertEqual(self.released('v1.1.6', 'tagged_superseded_cards.py',
                                           *args, '--verify', 'Legacy Topic')['verified'], 1)
            self.assertEqual(self.released('v1.1.6', 'tagged_retirement.py', *args, 'retain',
                                           wall_time.time() + 31 * 86400)['terminal']['publishTxns'], 2)
        else:
            self.assertEqual(self.compile(first, 'Legacy Topic')[0][:2], (True, False))
        if extra_old_card:
            self.direct(first, 'Additional Legacy Record', trigger='session_start_source')
        self.project.write_note(second, 'Old source for the second pending attempt.\n')
        self.assertEqual(self.compile(second, 'Modern Topic')[0][:2], (True, False))
        self.run_verify()
        for rel, title in ((first, 'New Header A'), (second, 'New Header B')):
            self.project.write_note(rel, 'A changed current source.\n')
            self.assertEqual(self.compile(rel, title)[0][:2], (True, False))
        self.run_verify()

        def states():
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                return [store.get_suppression('supersession', rel)['payload'] for rel in (first, second)]

        self.assertEqual([row['outcome'] for row in states()], ['pending', 'pending'])
        return states

    def test_transient_replacement_read_leaves_pending_supersession_and_advances_cursor(self):
        states = self.pending_supersessions(released=False)
        replacement = self.path('new-header-a')
        read_text = Path.read_text
        self.fake.calls.clear()

        def read(path, *args, **kwargs):
            if path == replacement:
                raise OSError('temporary replacement read failure')
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, 'read_text', read):
            self.assertEqual(supersession.settle(self.root, self.bound), 1)
        self.assertEqual([row['outcome'] for row in states()], ['pending', 'retired'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.meta_get(supersession.SETTLE_CURSOR), 'docs/z-source.md')
        self.assertEqual(self.cards(), ['legacy-topic', 'new-header-a', 'new-header-b'])
        self.assertEqual(supersession.settle(self.root, self.bound), 1)
        self.assertEqual([row['outcome'] for row in states()], ['retired', 'retired'])
        self.assertEqual((self.cards(), len(self.archived())), (['new-header-a', 'new-header-b'], 4))
        self.assertEqual((self.calls('extract'), self.calls('verify')), (0, 0))

    def test_transient_supersession_source_open_keeps_pending(self):
        states = self.pending_supersessions(released=False)
        source = self.root / 'docs/source.md'
        real_open = Path.open

        def open_file(path, *args, **kwargs):
            if path == source:
                raise OSError(errno.EIO, 'temporary raw source I/O failure')
            return real_open(path, *args, **kwargs)

        self.fake.calls.clear()
        with mock.patch.object(Path, 'open', open_file):
            self.assertEqual(supersession.settle(self.root, self.bound), 1)
        self.assertEqual([row['outcome'] for row in states()], ['pending', 'retired'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.meta_get(supersession.SETTLE_CURSOR), 'docs/z-source.md')
        self.assertIn('legacy-topic', self.cards())
        self.assertEqual(supersession.settle(self.root, self.bound), 1)
        self.assertEqual([row['outcome'] for row in states()], ['retired', 'retired'])
        self.assertNotIn('legacy-topic', self.cards())
        self.assertEqual((self.calls('extract'), self.calls('verify')), (0, 0))

    def test_transient_supersession_recheck_preserves_completed_retirements(self):
        states = self.pending_supersessions(released=False, extra_old_card=True)
        source = self.root / 'docs/source.md'
        first_page = self.path('additional-legacy-record')
        real_open = Path.open

        def open_file(path, *args, **kwargs):
            if path == source and not first_page.exists():
                raise OSError(errno.EIO, 'temporary raw source I/O failure after retirement')
            return real_open(path, *args, **kwargs)

        self.fake.calls.clear()
        workspace.request_sync.reset_mock()
        with mock.patch.object(Path, 'open', open_file):
            self.assertEqual(supersession.settle(self.root, self.bound), 2)
        first, second = states()
        self.assertEqual((first['outcome'], first.get('retired'), first.get('wouldRetire'), second['outcome']),
                         ('pending', 1, 1, 'retired'))
        self.assertEqual(first['retireCursor'], first_page.relative_to(self.wiki).as_posix())
        self.assertEqual((self.cards(), len(self.archived())), (['legacy-topic', 'new-header-a', 'new-header-b'], 4))
        workspace.request_sync.assert_called_once_with(self.root, self.bound)
        self.assertEqual(supersession.settle(self.root, self.bound), 1)
        self.assertEqual([(row['outcome'], row['retired']) for row in states()], [('retired', 2), ('retired', 1)])
        self.assertEqual((self.calls('extract'), self.calls('verify')), (0, 0))

    def test_supersession_counts_unlink_before_directory_fsync_failure(self):
        states = self.pending_supersessions(released=False, extra_old_card=True)
        first = self.path('additional-legacy-record')
        first_bytes = first.read_bytes()
        parent_inode = first.parent.stat().st_ino
        fsync = os.fsync
        failed = []

        def sync(fd):
            if os.fstat(fd).st_ino == parent_inode and not first.exists() and not failed:
                failed.append(True)
                raise OSError(errno.EIO, 'after supersession unlink')
            return fsync(fd)

        self.fake.calls.clear()
        workspace.request_sync.reset_mock()
        with mock.patch.object(os, 'fsync', sync), mock.patch.object(supersession, 'MAX_RETIRE_PER_RUN', 1):
            self.assertEqual(supersession.settle(self.root, self.bound), 1)
        self.assertEqual(failed, [True])
        self.assertEqual(self.cards(), ['legacy-topic', 'modern-topic', 'new-header-a', 'new-header-b'])
        partial, other = states()
        self.assertEqual((partial['outcome'], partial['retired'], partial['wouldRetire'], other['outcome']),
                         ('pending', 1, 1, 'pending'))
        self.assertEqual(partial['retireCursor'], first.relative_to(self.wiki).as_posix())
        self.assertEqual([p.read_bytes() for p in self.archived() if p.suffix == '.md'], [first_bytes])
        warnings = [row for row in self.log() if row.get('reason') == 'superseded_retire_unconfirmed']
        self.assertEqual([(row['action'], row['source']['path']) for row in warnings], [('warning', 'docs/source.md')])
        workspace.request_sync.assert_called_once_with(self.root, self.bound)
        self.assertEqual(supersession.settle(self.root, self.bound), 2)
        self.assertEqual(supersession.settle(self.root, self.bound), 0)
        self.assertEqual([(row['outcome'], row['retired']) for row in states()], [('retired', 2), ('retired', 1)])
        self.assertEqual((len(self.archived()), workspace.request_sync.call_count), (6, 2))
        self.assertEqual([row for row in self.log() if row.get('reason') == 'superseded_retire_unconfirmed'], warnings)
        self.assertEqual((self.calls('extract'), self.calls('verify')), (0, 0))

    def test_supersession_budget_one_rotates_past_a_transient_archive_failure(self):
        from memvane.wiki.compile import selected_execution
        states = self.pending_supersessions()
        self.assertTrue(worker.migrate_v1_state(self.root, self.config))
        archive = wiki_source_retire.archive_card

        def fails_first(root, path, text, sha):
            return False if path.stem == 'legacy-topic' else archive(root, path, text, sha)

        queue = self.root / '.memvane/compile/source-queue.jsonl'
        with mock.patch.object(supersession, 'MAX_RETIRE_PER_RUN', 1), \
                mock.patch.object(supersession, 'MAX_RETIRE_ATTEMPTS', 1, create=True), \
                mock.patch.object(wiki_source_retire, 'archive_card', side_effect=fails_first):
            counts = [supersession.settle(self.root, self.bound) for _ in range(3)]
        self.assertEqual(counts, [0, 1, 0])
        self.assertEqual([row['outcome'] for row in states()], ['pending', 'retired'])
        self.assertFalse(selected_execution._idle_locked(self.root, queue, queue.with_name('verify-queue.jsonl'),
                                                         self.bound))
        self.assertEqual(supersession.settle(self.root, self.bound), 1)
        self.assertEqual([row['outcome'] for row in states()], ['retired', 'retired'])
        self.assertTrue(selected_execution._idle_locked(self.root, queue, queue.with_name('verify-queue.jsonl'),
                                                        self.bound))

    def test_supersession_records_modern_image_mismatch_without_starving_other_rows(self):
        states = self.pending_supersessions(released=False)
        page = self.path('legacy-topic')
        page.write_bytes(page.read_bytes().replace(b'Legacy Topic', b'Human title', 1))
        with mock.patch.object(supersession, 'MAX_RETIRE_PER_RUN', 1):
            counts = [supersession.settle(self.root, self.bound) for _ in range(3)]
        first, second = states()
        self.assertEqual(counts, [1, 0, 0])
        self.assertEqual((first['outcome'], first['reason'], second['outcome']),
                         ('held_ownership', 'card_image_unproved', 'retired'))
        self.assertEqual((self.cards(), len(self.archived())), (['legacy-topic', 'new-header-a', 'new-header-b'], 2))

    def test_10001_writer_cards_prune_exactly_one_at_the_real_limit(self):
        self.cards_of(1)
        card = self.path('topic-0')
        for index in range(10_000):
            shutil.copyfile(card, card.with_name(f'topic-copy-{index:05}.md'))
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 10_000):
            reports = []
            for age in (730, 731):
                report = lifecycle.dry_run(str(self.root), now=BASE + timedelta(days=age))
                reports.append((report['cards'], report['prune']['candidates'], report['prune']['wouldDelete']))
            self.assertEqual(reports, [(10_001, 0, 0), (10_001, 1, 1)])
            result = self.lifecycle(731)
            self.assertEqual((result['pruned'], result['cards']), (1, 10_000))
            # The writer owns the original path. Copies count toward the limit but have no ownership proof.
            self.assertEqual(self.pruned(), ['topic-0'])
            self.assertEqual(self.lifecycle(731)['pruned'], 0)

    # -- cells ---------------------------------------------------------------------------------
    def test_at_the_limit_nothing_is_pruned(self):
        self.cards_of(4)
        result = self.lifecycle(731 + 365)
        self.assertEqual((result['cards'], result['pruned'], 'prune' in result), (4, 0, False))
        self.assertEqual((self.cards(), self.pruned()), ([f'topic-{i}' for i in range(4)], []))

    def test_over_the_limit_the_oldest_go_until_the_limit_and_the_lifecycle_still_runs(self):
        self.cards_of(6, step=1)
        # A young card's source changes: the judgement after the prune enqueues it.
        self.project.write_note('docs/topic-5.md', '# topic 5\n\nEdited.\n')
        result = self.lifecycle(5 + 731)
        self.assertEqual((result['pruned'], result['cards'], result['prune']['candidates']), (2, 4, 6))
        self.assertEqual(self.pruned(), ['topic-0', 'topic-1'])
        self.assertEqual(self.cards(), ['topic-2', 'topic-3', 'topic-4', 'topic-5'])
        self.assertEqual((result['judged'], result['examined'], result['enqueued']), (4, 4, 1))
        self.assertEqual([row['source']['path'] for row in self.queue_rows()], ['docs/topic-5.md'])
        # Full deletion: no retired-wiki copy and no retirement line.
        self.assertEqual(self.archived(), [])
        self.assertNotIn('retired', [action for action, _, _ in self.activity])
        self.assertIn('PRUNE cards=6 limit=4 candidates=6 planned=2 deleted=2', self.lifecycle_log.read_text())
        again = self.lifecycle(5 + 731)
        self.assertEqual((again['pruned'], again['cards'], 'prune' in again), (0, 4, False))
        self.assertEqual(self.calls('extract'), 0)

    def test_updated_boundary_729_730_731_days(self):
        self.cards_of(5)
        for age in (729, 730):
            result = self.lifecycle(age)
            self.assertEqual((result['prune']['candidates'], result['pruned']), (0, 0), age)
        result = self.lifecycle(731)
        self.assertEqual((result['prune']['candidates'], result['pruned'], result['cards']), (5, 1, 4))
        self.assertEqual(self.pruned(), ['topic-0'])

    def test_human_edits_manual_and_unreadable_updated_are_never_candidates(self):
        self.cards_of(2, prefix='machine', day=10)
        self.cards_of(5)
        self.project.write_note('docs/manual.md', '# manual\n\nDurable decision.\n')
        self.direct('docs/manual.md', 'Manual Card', trigger='manual')
        outside = self.path('topic-0')
        outside.write_text(outside.read_text(encoding='utf-8') + '\nA note a person wrote.\n', encoding='utf-8')
        inside = self.path('topic-1')  # verified: an edit inside the managed block breaks verifiedBodyHash
        text = inside.read_text(encoding='utf-8')
        self.assertIn('\nverifiedBodyHash: ', text)
        inside.write_text(text.replace('Durable decision about topic 1.', 'A person rewrote this.'),
                          encoding='utf-8')
        for name, old, new in (('topic-2', f'updated: {BASE.isoformat()}\n', ''),
                               ('topic-3', f'updated: {BASE.isoformat()}', 'updated: someday'),
                               ('topic-4', f'updated: {BASE.isoformat()}', 'updated: ""')):
            card = self.path(name)
            body = card.read_text(encoding='utf-8')
            self.assertIn(old, body)
            card.write_text(body.replace(old, new, 1), encoding='utf-8')
        before = {name: self.path(name).read_bytes() for name in self.cards()}
        # 8 cards, limit 4: only the two untouched machine cards can go.
        result = self.lifecycle(10 + 731)
        self.assertEqual((result['prune']['candidates'], result['pruned'], result['cards']), (2, 2, 6))
        self.assertEqual(self.pruned(), ['machine-0', 'machine-1'])
        self.assertEqual({name: self.path(name).read_bytes() for name in self.cards()},
                         {name: data for name, data in before.items() if not name.startswith('machine')})

    def test_a_card_with_an_open_verify_row_is_held(self):
        self.cards_of(4, day=5)
        self.project.write_note('docs/pending.md', '# pending\n\nDurable decision.\n')
        self.compile('docs/pending.md', 'Pending', day=0)  # oldest, review still queued
        self.assertEqual(self.open_rows(), ['pending'])
        result = self.lifecycle(5 + 731)
        self.assertEqual((result['prune']['verifyHeld'], result['prune']['candidates'], result['pruned']),
                         (1, 4, 1))
        self.assertEqual(self.pruned(), ['topic-0'])
        self.assertIn('pending', self.cards())

    def test_prune_preserves_a_human_managed_body_edit_without_verification(self):
        self.config['compile']['verify']['enabled'] = False
        self.cards_of(5, step=1, verify=False)
        card = self.path('topic-0')
        text = card.read_text(encoding='utf-8')
        card.write_text(text.replace('Durable decision about topic 0.', 'Human revision.'), encoding='utf-8')
        self.assertEqual(self.open_rows(), [])
        # The card is unverified. Enable the released-worker compatibility guard before pruning.
        self.config['compile']['verify']['enabled'] = True
        self.assertEqual(self.lifecycle(735)['pruned'], 1)
        self.assertEqual(self.pruned(), ['topic-1'])
        self.assertIn('Human revision.', card.read_text(encoding='utf-8'))

    def test_prune_preserves_a_human_title_edit_of_a_verified_card(self):
        self.cards_of(5, step=1)
        card = self.path('topic-0')
        text = card.read_text(encoding='utf-8')
        self.assertIn('verifiedBodyHash:', text)
        card.write_text(text.replace('Topic 0', 'Human title', 1), encoding='utf-8')
        self.assertEqual(self.lifecycle(735)['pruned'], 1)
        self.assertEqual(self.pruned(), ['topic-1'])
        self.assertIn('Human title', card.read_text(encoding='utf-8'))

    def test_prune_preserves_human_frontmatter_after_a_product_rewrite(self):
        self.cards_of(5, step=1)
        card = self.path('topic-0')
        text = card.read_text(encoding='utf-8')
        card.write_text(text.replace('Topic 0', 'Human title', 1), encoding='utf-8')
        rel = 'docs/topic-0.md'
        self.project.write_note(rel, 'The source now documents a new decision.\n')
        self.assertEqual(self.compile(rel, 'Human title', day=10)[0][:2], (True, False))
        self.verified_on = BASE + timedelta(days=10)
        self.run_verify()
        before = card.read_bytes()
        self.assertIn(b'updated: 2024-01-11', before)
        self.assertIn(b'Human title', before)
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 0):
            self.assertEqual(self.lifecycle(741)['pruned'], 4)
        self.assertEqual(self.cards(), ['topic-0'])
        self.assertEqual(card.read_bytes(), before)

    def test_source_retirement_preserves_a_human_title_edit(self):
        self.cards_of(1)
        card = self.path('topic-0')
        text = card.read_text(encoding='utf-8')
        card.write_text(text.replace('Topic 0', 'Human title', 1), encoding='utf-8')
        rel = 'docs/topic-0.md'
        revision = self.project.revision(self.root / rel)
        (self.root / rel).unlink()
        result = lifecycle.retire_deleted_source(self.root, self.config, self.bound, self.project.raw_name,
                                                 rel, revision['sha256'])
        self.assertEqual((result['state'], self.cards(), self.archived()),
                         ('held_ownership', ['topic-0'], []))

    def test_at_most_max_prune_per_run_cards_a_run(self):
        self.cards_of(9, step=1)
        with mock.patch.object(lifecycle_types, 'MAX_PRUNE_PER_RUN', 2):
            runs = [self.lifecycle(8 + 731)['pruned'] for _ in range(4)]
        self.assertEqual(runs, [2, 2, 1, 0])
        self.assertEqual(self.pruned(), [f'topic-{i}' for i in range(5)])
        self.assertEqual(len(self.cards()), 4)

    def test_bytes_changed_right_before_the_delete_keep_the_card(self):
        self.cards_of(5, step=1)
        real = wiki_source_retire.delete_card
        edited = []

        def edit_then_delete(root, wiki_root, selected, card, expected, reason, **kwargs):
            if not edited:  # a person saves the first candidate after the census read it
                card.write_bytes(expected.replace('\n', '\r\n').encode('utf-8'))
                edited.append(card.stem)
            return real(root, wiki_root, selected, card, expected, reason, **kwargs)
        with mock.patch.object(wiki_source_retire, 'delete_card', side_effect=edit_then_delete):
            result = self.lifecycle(4 + 731)
        self.assertEqual((result['prune']['skipped'], result['pruned'], result['cards']), (1, 1, 4))
        self.assertEqual((edited, self.pruned()), (['topic-0'], ['topic-1']))
        self.assertIn(b'\r\n', self.path('topic-0').read_bytes())
        # CRLF frontmatter is outside the pruning census.
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 1):
            report = lifecycle.dry_run(str(self.root), now=BASE + timedelta(days=4 + 731))
        self.assertEqual((report['prune']['candidates'], report['prune']['wouldDelete']), (3, 3))

    def test_moving_another_card_after_census_prevents_deletion_below_the_limit(self):
        self.cards_of(5, step=1)
        real = wiki_source_retire.delete_card
        moved = []

        def concurrent_removal(*args, **kwargs):
            if not moved:
                self.path('topic-4').rename(self.home / 'moved-by-person.md')
                moved.append('topic-4')
            return real(*args, **kwargs)

        with mock.patch.object(wiki_source_retire, 'delete_card', side_effect=concurrent_removal):
            result = self.lifecycle(735)
        self.assertEqual((result['pruned'], result['cards'], self.pruned()), (0, 4, []))
        self.assertEqual(self.cards(), ['topic-0', 'topic-1', 'topic-2', 'topic-3'])

    def test_a_pruned_card_is_not_paid_for_again_until_its_source_changes(self):
        self.cards_of(4, day=5)
        self.project.write_note('docs/old.md', '# old\n\nDurable decision.\n')
        self.compile('docs/old.md', 'Old', day=0)
        self.run_verify()
        self.fake.calls.clear()
        self.assertEqual(self.lifecycle(5 + 731)['pruned'], 1)
        self.assertEqual(self.pruned(), ['old'])
        # Same bytes: no lifecycle run enqueues the source; nothing is paid.
        self.assertEqual([self.lifecycle(5 + 731)['enqueued'] for _ in range(2)], [0, 0])
        self.assertEqual((self.queue_rows(), self.calls('extract')), ([], 0))
        enqueued = intake.enqueue_payload({
            'hook_event_name': 'PostToolUse', 'cwd': str(self.root), 'tool_name': 'Write',
            'tool_input': {'file_path': str(self.root / 'docs/old.md')}, 'engine': 'claude',
        }, selected_route=self.bound)
        self.assertEqual(enqueued['queued'], 1, enqueued)
        self.answers.append([{'title': 'Old', 'summary': 'Durable decision from identical bytes.'}])
        job = self.queue_rows()[0]
        self.assertEqual(worker.process_job_settled(self.root, self.config, self.config['compile'], job),
                         (True, False, []))
        self.assertEqual((self.log()[-1]['reason'], self.calls('extract')),
                         ('pruned_same_revision', 0))
        self.answers.clear()
        # The source changes: its next job is extracted again and the card comes back.
        self.project.write_note('docs/old.md', '# old\n\nDurable decision, revised.\n')
        result, _ = self.compile('docs/old.md', 'Old', day=900)
        self.assertEqual((result[:2], self.calls('extract')), ((True, False), 1))
        self.assertIn('old', self.cards())

    def test_released_compile_workers_do_not_reextract_pruned_source_bytes(self):
        self.cards_of(5, step=1)
        self.assertEqual(self.lifecycle(735)['pruned'], 1)
        args = (self.root, json.dumps(self.config), json.dumps(self.bound), json.dumps(self.job('docs/topic-0.md')))
        results = [self.released(tag, 'tagged_prune_compile.py', *args)
                   for tag in ('v1.1.4', 'v1.1.5', 'v1.1.6')]
        self.assertEqual(results, [
            {'result': [True, False], 'calls': 0, 'reason': 'verify_inconclusive_suppressed',
             'cardPresent': False}] * 3)

    def test_pruned_revision_can_return_after_different_bytes_were_published(self):
        self.cards_of(5, step=1)
        rel = 'docs/topic-0.md'
        initial = (self.root / rel).read_text(encoding='utf-8')
        self.assertEqual(self.lifecycle(735)['pruned'], 1)
        self.project.write_note(rel, '# Topic 0\n\nThe policy changed.\n')
        self.assertEqual(self.compile(rel, 'Topic 0', day=740)[0][:2], (True, False))
        self.run_verify()
        self.assertEqual((self.calls('extract'), len(self.cards())), (1, 5))
        self.project.write_note(rel, initial)
        self.assertEqual(self.compile(rel, 'Topic 0', day=741)[0][:2], (True, False))
        self.run_verify()
        self.assertEqual((self.calls('extract'), len(self.cards())), (2, 5))
        self.assertIn(self.project.revision(self.root / rel)['sha256'], self.path('topic-0').read_text())

    def test_force_and_partial_coverage_can_recreate_pruned_source_bytes(self):
        self.cards_of(6, step=1)
        self.assertEqual(self.lifecycle(736)['pruned'], 2)
        for index, flag in enumerate(('forceRecompile', 'partialCompile')):
            job = {**self.job(f'docs/topic-{index}.md'), flag: True}
            self.answers.append([{'title': f'Topic {index}', 'summary': 'Regenerate missing coverage.'}])
            self.assertEqual(worker.process_job_settled(
                self.root, self.config, self.config['compile'], job)[:2], (True, False))
        self.assertEqual((self.calls('extract'), len(self.cards())), (2, 6))

    def test_refreshed_and_verified_on_day_700_survives_day_731_prune(self):
        self.cards_of(5)
        rel = 'docs/topic-0.md'
        self.project.write_note(rel, '# topic 0\n\nDurable decision 0, revised.\n')
        self.assertEqual(self.compile(rel, 'Topic 0', day=700)[0][:2], (True, False))
        self.verified_on = BASE + timedelta(days=700)
        self.run_verify()
        current = self.path('topic-0').read_text(encoding='utf-8')
        self.assertIn('status: verified', current)
        self.assertEqual(self.lifecycle(731)['pruned'], 1)
        self.assertEqual(self.pruned(), ['topic-1'])
        self.assertIn(f'updated: {self.verified_on.isoformat()}', current)

    def test_dedup_label_transfer_refreshes_the_keeper_before_age_pruning(self):
        from entry import run as entry
        self.cards_of(6, step=1)
        keeper, loser = self.path('topic-0'), self.path('topic-5')
        self.assertEqual(pipeline.queue_dedup_pairs(self.root, [{
            'pageA': keeper.relative_to(self.wiki).as_posix(),
            'pageB': loser.relative_to(self.wiki).as_posix(), 'score': 0.95,
        }]), 1)
        argv = ['run.py', 'wiki-dedup-resolve', '--cwd', str(self.root), '--index', '0',
                '--action', 'merge', '--delete', loser.relative_to(self.wiki).as_posix()]
        with mock.patch.object(sys, 'argv', argv), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(entry.main(), 0)
        self.assertFalse(loser.exists())
        self.assertIn('Topic 5', keeper.read_text(encoding='utf-8'))
        self.assertEqual(self.lifecycle(736)['pruned'], 1)
        self.assertEqual(self.pruned(), ['topic-1'])
        self.assertIn(f'updated: {datetime.now(timezone.utc).date().isoformat()}', keeper.read_text())

    def test_verified_refresh_records_the_date_of_a_released_writer_card(self):
        self.cards_of(4)
        rel = 'docs/source.md'
        script = 'tagged_superseded_cards.py'
        self.project.write_note(rel, 'Old decision.\n')
        args = (self.root, json.dumps(self.config), json.dumps(self.bound), 'Release Card')
        self.assertEqual(self.released('v1.1.6', script, *args)['actions'], ['created'])
        self.run_verify()
        self.project.write_note(rel, 'Current decision, revised.\n')
        self.assertEqual(self.released('v1.1.6', script, *args, day=700)['actions'], ['updated'])
        self.verified_on = BASE + timedelta(days=700)
        self.run_verify()
        self.assertIn(f'updated: {self.verified_on.isoformat()}', self.path('release-card').read_text())
        self.assertEqual(self.lifecycle(731)['prune']['candidates'], 4)
        self.assertEqual(self.pruned(), ['topic-0'])

    def test_released_ledger_readers_keep_the_age_prune_receipt(self):
        self.cards_of(5)
        self.assertEqual(self.lifecycle(731)['pruned'], 1)
        revision = self.project.revision(self.root / 'docs/topic-0.md')
        self.assertTrue(pipeline.pruned_revision(self.root, revision))
        script = 'tagged_released_pipeline.py'
        for tag in ('v1.1.4', 'v1.1.5', 'v1.1.6'):
            result = self.released(tag, script, 'maintain', self.root)
            self.assertEqual((result['report']['suppressions'], result['rows']['pruned_revision']), (0, 1), tag)
        summary = self.released('v1.1.6', script, 'summary', self.root)
        self.assertEqual(summary['byKind']['pruned_revision'], 1)
        self.assertTrue(pipeline.pruned_revision(self.root, revision))

    def test_reonboarding_backfill_of_pruned_bytes_does_not_extract(self):
        self.cards_of(5)
        self.assertEqual(self.lifecycle(731)['pruned'], 1)
        self.decision['storePath'] = str(self.home / 'view.sqlite')
        rel = 'docs/topic-0.md'
        revision = self.project.revision(self.root / rel)['sha256']
        changed = {self.project.raw_name: {'root': str(self.root), 'created': [rel], 'updated': [],
                                           'deleted': [], 'revisions': {rel: revision}}}
        outcome = intake.enqueue_changed_sources(str(self.root), self.config, changed,
                                                 initial_backfill='f' * 32, engine='claude')
        self.assertEqual(outcome['queued'], 1, outcome)
        job, = self.queue_rows()
        self.assertEqual(job['initialBackfill'], 'f' * 32)
        self.answers.append([{'title': 'Topic 0', 'summary': 'A replay of the old source.'}])
        self.assertEqual(worker.process_job_settled(self.root, self.config, self.config['compile'], job),
                         (True, False, []))
        self.assertEqual((self.log()[-1]['reason'], self.calls('extract')), ('pruned_same_revision', 0))

    def test_clock_far_ahead_holds_pruning_and_still_judges_cards(self):
        self.cards_of(5)
        result = self.lifecycle(365 * 40)
        self.assertEqual((result['pruned'], result['judged']), (0, 5))
        self.assertEqual(result['prune']['reason'], 'prune_clock_ahead')

    def test_clock_sanity_holds_a_large_1100_day_jump_then_allows_stable_dormancy(self):
        self.cards_of(5)
        clock_wall, clock_mono = wall_time.time(), wall_time.monotonic()
        with mock.patch.object(wall_time, 'time', return_value=clock_wall):
            with mock.patch.object(wall_time, 'monotonic', return_value=clock_mono):
                held = self.lifecycle(1100)
        self.assertEqual((held['pruned'], held['judged'], held['prune']['reason']),
                         (0, 5, 'prune_clock_ahead'))
        with mock.patch.object(wall_time, 'time', return_value=clock_wall + 86_401):
            with mock.patch.object(wall_time, 'monotonic', return_value=clock_mono + 86_401):
                allowed = self.lifecycle(1101)
        self.assertEqual((allowed['pruned'], len(self.cards())), (1, 4))

    def test_prune_writes_one_activity_summary_without_displacing_the_wiki_tail(self):
        from memvane.diagnostics import api as diagnostics
        self.cards_of(8, step=1)
        state = self.home / 'prune-events'
        state.mkdir(mode=0o700)
        self.decision['journalPath'] = str(state / 'journal.sqlite')
        self.assertTrue(diagnostics.wiki(state, 'updated', 'concepts/real-card.md', 'Useful earlier write'))
        self.assertEqual(self.lifecycle(739)['pruned'], 4)
        rows = [row for row in diagnostics.build_progress_events(state) if row.get('reason') == 'pruned_by_age']
        self.assertEqual([(row['event'], row.get('count')) for row in rows], [('wiki_prune', 4)])
        self.assertIn('Useful earlier write', diagnostics.wiki_tail(state))

    def test_source_deletion_guard_counts_the_remaining_decided_cards(self):
        self.cards_of(16)
        self.cards_of(4, prefix='missing', day=700)
        for index in range(4):
            (self.root / f'docs/missing-{index}.md').unlink()
        workspace.request_sync.reset_mock()
        result = self.lifecycle(731)
        self.assertEqual((result['pruned'], result['retired'], result['cards']), (16, 0, 4))
        self.assertEqual((result['guard']['wouldDelete'], result['guard']['decidedCards']), (4, 4))
        workspace.request_sync.assert_called_once_with(self.root, self.bound)

    def test_source_retirement_checks_the_callers_deadline(self):
        self.cards_of(1)
        rel = 'docs/topic-0.md'
        revision = self.project.revision(self.root / rel)
        (self.root / rel).unlink()
        result = lifecycle.retire_deleted_source(self.root, self.config, self.bound, self.project.raw_name,
                                                 rel, revision['sha256'], deadline=0)
        self.assertEqual((result['state'], self.cards(), self.archived()),
                         ('retire_scan_deadline', ['topic-0'], []))

    def test_source_retirement_resumes_at_next_unread_card_after_each_timeout(self):
        self.cards_of(5)
        rel = 'docs/topic-4.md'
        revision = self.project.revision(self.root / rel)
        (self.root / rel).unlink()
        real_read = Path.read_bytes
        first_reads = []
        for _ in range(5):
            seen = []

            def read(page):
                if page.is_relative_to(self.wiki) and page.suffix == '.md':
                    seen.append(page.name)
                return real_read(page)

            clock = SimpleNamespace(monotonic=lambda: 1.0 if seen else 0.0)
            with mock.patch.object(wiki_source_retire, 'time', clock), \
                    mock.patch.object(Path, 'read_bytes', read):
                result = lifecycle.retire_deleted_source(
                    self.root, self.config, self.bound, self.project.raw_name, rel, revision['sha256'], deadline=0.5)
            self.assertEqual((result['state'], len(self.cards())), ('retire_scan_deadline', 5))
            first_reads.append(seen[0])
        self.assertEqual(first_reads, [f'topic-{index}.md' for index in range(5)])
        result = lifecycle.retire_deleted_source(
            self.root, self.config, self.bound, self.project.raw_name, rel, revision['sha256'])
        self.assertEqual((result['state'], len(self.cards()),
                          sum(path.suffix == '.md' for path in self.archived())), ('retired', 4, 1))

    def test_shared_coverage_keeps_progress_across_repeated_deadlines(self):
        from memvane.wiki.card import api as cards
        self.cards_of(1, verify=False)
        deleted, live = 'docs/deleted.md', 'docs/live.md'
        for rel in (deleted, live):
            self.project.write_note(rel, 'A durable decision still needs coverage.\n')
        revisions = [self.project.revision(self.root / rel) for rel in (deleted, live)]
        refs = [{name: item[name] for name in ('kind', 'path', 'collection')} for item in revisions]
        self.assertEqual(self.write(self.root, {
            'title': 'Shared coverage', 'summary': 'A decision spanning two notes.',
            'sources': refs, 'authoritativeSources': refs, 'sourceRevisions': revisions,
            'engine': 'claude', 'trigger': 'post_tool_source',
        })['action'], 'created')
        page = self.path('shared-coverage')
        second = page.relative_to(self.wiki).with_name('shared-coverage-second.md')
        self.assertEqual(pipeline.publish_card(self.root, self.wiki, second, page.read_bytes()).state, 'published')
        for name in ('Independent A', 'Independent B'):
            self.direct(live, name, trigger='session_start_source')
        (self.root / deleted).unlink()
        verify_row = cards.verified_wiki_row
        seen = []
        for _ in range(3):
            checked = []

            def verify_candidate(row, *args, **kwargs):
                checked.append(row['path'])
                return verify_row(row, *args, **kwargs)

            clock = SimpleNamespace(monotonic=lambda: 1.0 if checked else 0.0)
            with mock.patch.object(wiki_source_retire, 'time', clock), \
                    mock.patch.object(cards, 'verified_wiki_row', side_effect=verify_candidate):
                result = lifecycle.retire_deleted_source(
                    self.root, self.config, self.bound, self.project.raw_name, deleted,
                    revisions[0]['sha256'], deadline=0.5)
            seen.extend(checked)
        self.assertEqual([Path(rel).stem for rel in seen], ['independent-a', 'independent-b'])
        self.assertEqual(result, {'state': 'shared_pending', 'survivors': [(self.project.raw_name, live)]})
        self.assertEqual((len(self.cards()), self.archived()), (5, []))

    def shared_coverage_fixture(self):
        deleted, live = 'docs/deleted.md', 'docs/live.md'
        for rel in (deleted, live):
            self.project.write_note(rel, 'A durable decision still needs coverage.\n')
        revisions = [self.project.revision(self.root / rel) for rel in (deleted, live)]
        refs = [{k: item[k] for k in ('kind', 'path', 'collection')} for item in revisions]
        self.assertEqual(self.write(self.root, {
            'title': 'Shared coverage', 'summary': 'A decision spanning two notes.',
            'sources': refs, 'authoritativeSources': refs, 'sourceRevisions': revisions,
            'engine': 'claude', 'trigger': 'post_tool_source',
        })['action'], 'created')
        self.direct(live, 'Independent', trigger='session_start_source')
        (self.root / deleted).unlink()
        return lambda **kwargs: lifecycle.retire_deleted_source(
            self.root, self.config, self.bound, self.project.raw_name, deleted, revisions[0]['sha256'], **kwargs)

    def test_shared_coverage_excludes_a_card_skipped_by_selected_publication(self):
        from memvane.store import api as store
        retire = self.shared_coverage_fixture()
        self.run_verify()
        candidate = self.path('independent').relative_to(self.wiki).as_posix()

        def set_skips(paths):
            self.project.write_settings(skip_paths=paths)
            self.decision['recallSettings']['skipPaths'] = list(paths)

        # Route skipPaths disagreeing with live .memvane/settings.json fails closed under lock.
        self.decision['recallSettings']['skipPaths'] = [candidate]
        self.assertEqual((retire()['state'], self.cards(), len(self.archived())),
                         ('blocked', ['independent', 'shared-coverage'], 0))

        set_skips([candidate])
        self.assertEqual(store.admitted_paths(None, [candidate], patterns=[candidate]), [])
        self.assertEqual((retire()['state'], self.cards(), len(self.archived())),
                         ('shared_pending', ['independent', 'shared-coverage'], 0))
        # When skipPaths excludes a source cited by the shared card itself, the shared card is preserved.
        set_skips(['docs/'])
        self.assertEqual((retire()['state'], self.cards(), len(self.archived())),
                         ('retired', ['independent', 'shared-coverage'], 0))
        # When skipPaths excludes an extra source on an otherwise admitted covering card, coverage rejects it.
        self.project.write_note('private/extra.md', 'Extra private note.\n')
        extra_revs = [self.project.revision(self.root / rel) for rel in ('docs/live.md', 'private/extra.md')]
        extra_refs = [{k: item[k] for k in ('kind', 'path', 'collection')} for item in extra_revs]
        set_skips([])
        self.assertEqual(self.write(self.root, {
            'title': 'Private cover', 'summary': 'Covers live with a private note.',
            'sources': extra_refs, 'authoritativeSources': extra_refs, 'sourceRevisions': extra_revs,
            'engine': 'claude', 'trigger': 'post_tool_source',
        })['action'], 'created')
        self.run_verify()
        set_skips([candidate, 'private/'])
        self.assertEqual((retire()['state'], len(self.archived())), ('shared_pending', 0))
        self.path('private-cover').unlink()
        set_skips([])
        self.assertEqual((retire()['state'], self.cards(), len(self.archived())),
                         ('retired', ['independent'], 2))

    def test_shared_retirement_rechecks_coverage_and_absence_after_archive(self):
        retire = self.shared_coverage_fixture()
        self.run_verify()
        shared = self.path('shared-coverage')
        live = self.root / 'docs/live.md'
        deleted = self.root / 'docs/deleted.md'
        live_bytes = live.read_bytes()
        original = shared.read_bytes()
        archive_card = wiki_source_retire.archive_card
        self.fake.calls.clear()

        def archive_then_edit(path, text):
            def write(*args):
                result = archive_card(*args)
                if result:
                    path.write_text(text, encoding='utf-8')
                return result
            return write

        for path, expected in ((live, 'shared_pending'), (deleted, 'source_reappeared')):
            with self.subTest(path=path):
                with mock.patch.object(wiki_source_retire, 'archive_card',
                                       side_effect=archive_then_edit(path, 'Edit during archive I/O.\n')):
                    self.assertEqual(retire()['state'], expected)
                self.assertEqual(shared.read_bytes(), original)
                self.assertEqual(len(self.archived()), 2)
                saved = next(path for path in self.archived() if path.suffix == '.md')
                link_count, inode = shared.stat().st_nlink, shared.stat().st_ino
                live.write_bytes(live_bytes)
                deleted.unlink(missing_ok=True)
                self.assertEqual((link_count, saved.read_bytes()), (1, original))
                self.assertNotEqual(inode, saved.stat().st_ino)

        self.assertEqual((retire()['state'], self.cards(), len(self.archived())),
                         ('retired', ['independent'], 2))
        self.assertEqual(next(path for path in self.archived() if path.suffix == '.md').read_bytes(), original)
        self.assertEqual((self.calls('extract'), self.calls('verify')), (0, 0))

    def test_partial_source_retirement_requests_sync_after_the_second_card_is_held(self):
        retire = self.shared_coverage_fixture()
        deleted = self.root / 'docs/deleted.md'
        raw = b'A durable decision still needs coverage.\n'
        deleted.write_bytes(raw)
        self.direct('docs/deleted.md', 'A Solo', trigger='session_start_source')
        self.run_verify()
        deleted.unlink()
        archive_card = wiki_source_retire.archive_card

        def archive_then_restore(root, card, text, proof_hash):
            result = archive_card(root, card, text, proof_hash)
            if card.stem == 'shared-coverage' and result:
                deleted.write_bytes(raw)
            return result

        self.fake.calls.clear()
        workspace.request_sync.reset_mock()
        with mock.patch.object(wiki_source_retire, 'archive_card', archive_then_restore):
            self.assertEqual(retire()['state'], 'source_reappeared')
        self.assertEqual((self.cards(), len(self.archived())), (['independent', 'shared-coverage'], 4))
        workspace.request_sync.assert_called_once_with(self.root, self.bound)
        self.assertEqual((self.calls('extract'), self.calls('verify')), (0, 0))

    def test_shared_coverage_rechecks_a_forged_positive_before_archive(self):
        from memvane.wiki.card import api as cards
        retire = self.shared_coverage_fixture()
        checked = []
        verify_row = cards.verified_wiki_row

        def record(*args, **kwargs):
            checked.append(True)
            return verify_row(*args, **kwargs)

        clock = SimpleNamespace(monotonic=lambda: 1.0 if checked else 0.0)
        with mock.patch.object(wiki_source_retire, 'time', clock), \
                mock.patch.object(cards, 'verified_wiki_row', side_effect=record):
            self.assertEqual(retire(deadline=0.5)['state'], 'retire_scan_deadline')
        checkpoint, = workspace.state_dir().glob('*-wiki-source-coverage.json')
        state = json.loads(checkpoint.read_text())
        proof, = state['checked'].values()
        self.assertIs(proof[0], False)
        proof[0] = True
        checkpoint.write_text(json.dumps(state))
        self.assertEqual((retire()['state'], self.cards(), len(self.archived())),
                         ('shared_pending', ['independent', 'shared-coverage'], 0))

    def test_age_census_advances_one_read_per_expired_run(self):
        self.cards_of(5, step=1)
        first = []
        real_open = builtins.open
        for _ in range(4):
            seen = []
            started = wall_time.monotonic()

            def read(page, mode='r', *args, **kwargs):
                if (isinstance(page, Path) and page.is_relative_to(self.wiki)
                        and mode == 'rb' and page.suffix == '.md'):
                    seen.append(page.name)
                return real_open(page, mode, *args, **kwargs)

            with mock.patch.object(wall_time, 'monotonic', side_effect=lambda: started + (250 if seen else 0)), \
                    mock.patch.object(builtins, 'open', read):
                result = self.lifecycle(735)
            self.assertEqual((result['pruned'], len(self.cards())), (0, 5))
            self.assertEqual(len(seen), 1)
            first.extend(seen)
        self.assertEqual(first, [f'topic-{index}.md' for index in range(4)])
        self.assertEqual(self.lifecycle(735)['pruned'], 1)
        self.assertEqual(self.pruned(), ['topic-0'])

    def test_unavailable_prune_receipt_keeps_the_cards(self):
        self.cards_of(5)
        with mock.patch.object(pipeline, 'record_pruned_revisions', return_value=False):
            result = self.lifecycle(731)
        self.assertEqual((result['prune']['skipped'], result['pruned'], result['cards']), (5, 0, 5))
        self.assertIn('prune_suppression_unavailable', self.lifecycle_log.read_text())
        self.assertEqual(self.lifecycle(731)['pruned'], 1)

    def test_prepared_prune_receipt_becomes_active_only_after_unlink(self):
        self.cards_of(5)
        revision = self.project.revision(self.root / 'docs/topic-0.md')
        real = pipeline.record_pruned_revisions

        def interrupted(*args, deleted, **kwargs):
            self.assertTrue(real(*args, deleted=deleted, **kwargs))
            raise KeyboardInterrupt

        with mock.patch.object(pipeline, 'record_pruned_revisions', side_effect=interrupted), \
                self.assertRaises(KeyboardInterrupt):
            self.lifecycle(731)
        self.assertFalse(pipeline.pruned_revision(self.root, revision))
        self.assertIn('topic-0', self.cards())

        def missed_confirmation(*args, deleted, **kwargs):
            return False if deleted else real(*args, deleted=False, **kwargs)

        with mock.patch.object(pipeline, 'record_pruned_revisions', side_effect=missed_confirmation):
            self.assertEqual(self.lifecycle(731)['pruned'], 1)
        self.assertTrue(pipeline.pruned_revision(self.root, revision))
        self.assertNotIn('topic-0', self.cards())

    def test_a_person_moving_a_prepared_card_does_not_confirm_pruning(self):
        self.cards_of(5)
        revision = self.project.revision(self.root / 'docs/topic-0.md')
        real = pipeline.record_pruned_revisions

        def interrupted(*args, deleted, **kwargs):
            self.assertFalse(deleted)
            self.assertTrue(real(*args, deleted=deleted, **kwargs))
            raise KeyboardInterrupt

        with mock.patch.object(pipeline, 'record_pruned_revisions', side_effect=interrupted), \
                self.assertRaises(KeyboardInterrupt):
            self.lifecycle(731)
        destination = self.home / 'moved-by-person.md'
        self.path('topic-0').rename(destination)
        self.assertFalse(pipeline.pruned_revision(self.root, revision))
        workspace.request_sync.reset_mock()
        self.assertEqual(self.lifecycle(731)['pruned'], 0)
        self.assertFalse(pipeline.pruned_revision(self.root, revision))
        self.assertTrue(destination.exists())
        workspace.request_sync.assert_not_called()

    def test_recovery_confirms_the_detached_card_and_requests_sync_below_the_limit(self):
        self.cards_of(5)
        revision = self.project.revision(self.root / 'docs/topic-0.md')
        real = pipeline.record_pruned_revisions
        card = self.path('topic-0')

        def interrupted(*args, deleted, **kwargs):
            if deleted:
                raise KeyboardInterrupt
            return real(*args, deleted=deleted, **kwargs)

        workspace.request_sync.reset_mock()
        with mock.patch.object(pipeline, 'record_pruned_revisions', side_effect=interrupted), \
                self.assertRaises(KeyboardInterrupt):
            self.lifecycle(731)
        self.assertEqual((len(self.cards()), len(list(card.parent.glob('.prune-*.tmp')))), (4, 1))
        self.assertTrue(pipeline.pruned_revision(self.root, revision))
        workspace.request_sync.assert_not_called()
        self.assertEqual(self.lifecycle(731)['pruned'], 0)
        self.assertEqual((len(self.cards()), len(list(card.parent.glob('.prune-*.tmp')))), (4, 0))
        self.assertTrue(pipeline.pruned_revision(self.root, revision))
        workspace.request_sync.assert_called_once_with(self.root, self.bound)

    def test_proof_scan_deadline_defers_without_extraction(self):
        self.cards_of(1)
        with mock.patch.object(worker, 'SELECTED_PROOF_SECONDS', -1):
            result, reasons = self.compile('docs/topic-0.md', 'Topic 0')
        self.assertEqual((result, reasons, self.calls('extract')),
                         ((False, True, []), ['source_proof_deadline'], 0))

    def test_supersession_scan_deadline_defers_existing_proof_without_extraction(self):
        self.cards_of(1)
        real_scan = supersession.scan

        def expire_scan(*args, **kwargs):
            with mock.patch.object(worker, 'SELECTED_PROOF_SECONDS', -1):
                return real_scan(*args, **kwargs)

        with mock.patch.object(supersession, 'scan', side_effect=expire_scan):
            result, reasons = self.compile('docs/topic-0.md', 'Topic 0')
        self.assertEqual((result, reasons, self.calls('extract')),
                         ((False, True, []), ['source_proof_deadline'], 0))

    def test_proof_timeout_keeps_a_refresh_queued_and_resumes_the_same_sha(self):
        self.cards_of(1)
        rel = 'docs/recovery.md'
        self.project.write_note(rel, '# Recovery\n\nContent waiting for the proof scan.\n')
        sha = self.project.revision(self.root / rel)['sha256']
        def enqueue_edit():
            outcome = intake.enqueue_payload({
                'hook_event_name': 'PostToolUse', 'cwd': str(self.root), 'tool_name': 'Write',
                'tool_input': {'file_path': str(self.root / rel)}, 'engine': 'claude',
            }, selected_route=self.bound)
            self.assertEqual(outcome['queued'], 1, outcome)

        enqueue_edit()
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        args = SimpleNamespace(flush_all=True, json=True)
        with mock.patch.object(worker, 'SELECTED_PROOF_SECONDS', -1000), \
                mock.patch.object(workspace, 'schema3_checkout', return_value=None):
            for count in (1, 2, 2):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(worker._main_locked(args, self.root, self.config,
                                                        self.config['compile'], queue, self.bound), 0)
                self.assertEqual(len(self.queue_rows()), 1)
                job, = self.queue_rows()
                self.assertEqual((job['_sourceProofRetry']['sha256'], job['_sourceProofRetry']['count']),
                                 (sha, count))
                enqueue_edit()  # A new observation of the same bytes retains its retry budget.
        self.assertEqual((self.log()[-1]['reason'], self.calls('extract')), ('source_proof_deadline', 0))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.settled_refreshes(), {})
        self.answers.append([{'title': 'Recovery', 'summary': 'The proof scan can now finish.'}])
        with mock.patch.object(workspace, 'schema3_checkout', return_value=None):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(worker._main_locked(args, self.root, self.config,
                                                    self.config['compile'], queue, self.bound), 0)
        self.assertEqual((self.queue_rows(), self.calls('extract'), self.cards()), ([], 1, ['recovery', 'topic-0']))
        self.assertIn(sha, self.path('recovery').read_text(encoding='utf-8'))

    def test_store_member_headroom_defers_new_source_before_extraction(self):
        self.cards_of(5)
        self.project.write_note('docs/uncompiled.md', '# Uncompiled\n\nDurable decision.\n')
        with mock.patch('memvane.store.types.MAX_MEMBERS', 5):
            result, reasons = self.compile('docs/uncompiled.md', 'Uncompiled')
        self.assertEqual((result, reasons, self.calls('extract')),
                         ((False, True, []), ['wiki_store_capacity_near'], 0))

    def test_store_byte_headroom_holds_at_ninety_percent(self):
        self.cards_of(1)
        self.project.write_note('docs/uncompiled.md', '# Uncompiled\n\nDurable decision.\n')
        size = self.path('topic-0').stat().st_size
        threshold = size * 10 // 9
        with mock.patch('memvane.store.types.MAX_WIKI_BYTES', threshold):
            deferred, reasons = self.compile('docs/uncompiled.md', 'Uncompiled')
        self.assertEqual((deferred, reasons, self.calls('extract')),
                         ((False, True, []), ['wiki_store_capacity_near'], 0))
        self.answers.clear()
        with mock.patch('memvane.store.types.MAX_WIKI_BYTES', threshold + 1):
            resumed, _ = self.compile('docs/uncompiled.md', 'Uncompiled')
        self.assertEqual((resumed[:2], self.calls('extract')), ((True, False), 1))

    def run_compile_queue(self):
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(workspace, 'schema3_checkout', return_value=None), \
                mock.patch.object(worker, '_run_verify_pass'):
            self.assertEqual(worker._main_locked(SimpleNamespace(json=True, flush_all=True), self.root,
                                                 self.config, self.config['compile'], queue, self.bound), 0)
        return json.loads(out.getvalue().splitlines()[-1])

    def test_byte_refusal_reuses_the_paid_answer_across_force_and_normal_jobs(self):
        from memvane.store import types as store_types
        self.cards_of(2)
        rel = 'docs/topic-0.md'
        self.project.write_note(rel, 'A new source revision needs additional details.\n')
        answer = [{'title': 'Topic 0', 'summary': 'Additional considerations in this durable decision. ' * 12}]
        self.answers.extend([answer] * 5)
        size = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        with mock.patch.object(store_types, 'MAX_WIKI_BYTES', size):
            for index in range(4):
                new_job = self.job(rel)
                if index:
                    new_job['forceRecompile'] = True
                intake.append_source_jobs(queue, [new_job])
                self.assertTrue(self.queue_rows())
                result = self.run_compile_queue()
                self.assertGreater(result['remaining'], 0, (index, result, self.log()[-4:]))
                self.assertTrue(any(job.get('_wikiCapacityHold') is True for job in self.queue_rows()))
                self.assertEqual((self.calls('extract'), self.open_rows()), (1, []))
                if index == 0:
                    with pipeline.open_pipeline(self.root) as store:
                        retention = store.prune_terminal(wall_time.time_ns() + 31 * 86_400 * 10**9)
                    self.assertEqual(retention['backfillCheckpoints'], 0)
        result = self.run_compile_queue()
        self.assertEqual((result['remaining'], self.calls('extract')), (0, 1))
        self.assertEqual(self.open_rows(), ['topic-0'])
        self.assertEqual(len(self.cards()), 2)

    def test_capacity_answer_survives_all_three_released_retentions(self):
        from memvane.store import types as store_types
        self.cards_of(2)
        rel = 'docs/topic-0.md'
        self.project.write_note(rel, 'A new source revision needs additional details.\n')
        summary = 'Additional considerations in this durable decision. '
        size = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        args = (self.root, json.dumps(self.config), json.dumps(self.bound))
        for index, tag in enumerate(('v1.1.4', 'v1.1.5', 'v1.1.6'), start=1):
            with self.subTest(tag=tag):
                answer = [{'title': 'Topic 0', 'summary': summary * (12 * index)}]
                self.answers[:] = [answer, answer]
                self.project.write_note(rel, f'A new durable source revision for {tag}.\n')
                self.fake.calls.clear()
                intake.append_source_jobs(queue, [self.job(rel)])
                with mock.patch.object(store_types, 'MAX_WIKI_BYTES', size):
                    self.assertEqual(self.run_compile_queue()['remaining'], 1)
                self.assertIs(self.queue_rows()[0]['_wikiCapacityHold'], True)
                released = self.released(tag, 'tagged_retirement.py', *args, 'retain',
                                         wall_time.time() + 31 * 86_400)
                self.assertNotIn('stopped', released)
                self.assertEqual(self.run_compile_queue()['remaining'], 0)
                observed = self.calls('extract'), self.open_rows()
                self.run_verify()
                self.assertEqual(observed, (1, ['topic-0']))
                size = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))

    def test_capacity_hold_survives_an_admission_read_error(self):
        from memvane.store import types as store_types
        self.cards_of(2)
        rel = 'docs/topic-0.md'
        self.project.write_note(rel, 'Another revision waits through a temporary admission error.\n')
        answer = [{'title': 'Topic 0', 'summary': 'Additional considerations in this durable decision. ' * 12}]
        self.answers.extend([answer, answer])
        size = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        intake.append_source_jobs(queue, [self.job(rel)])
        with mock.patch.object(store_types, 'MAX_WIKI_BYTES', size):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
        with mock.patch.object(intake, 'schema3_wiki_cards', side_effect=OSError('temporary admission failure')):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
        self.assertEqual((self.queue_rows()[0].get('_wikiCapacityHold'), self.log()[-1]['reason']),
                         (True, 'wiki_store_capacity_unavailable'))
        with pipeline.open_pipeline(self.root) as store:
            store.prune_terminal(wall_time.time_ns() + 31 * 86_400 * 10**9)
        self.assertEqual(self.run_compile_queue()['remaining'], 0)
        self.assertEqual((self.calls('extract'), self.open_rows()), (1, ['topic-0']))

    def test_active_capacity_answer_follows_the_revision_without_the_display_flag(self):
        from memvane.store import types as store_types
        self.cards_of(2)
        rel = 'docs/topic-0.md'
        source = self.project.write_note(rel, 'A new source revision needs additional details.\n')
        answer = [{'title': 'Topic 0', 'summary': 'Additional considerations in this durable decision. ' * 12}]
        self.answers.extend([answer, answer])
        size = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        intake.append_source_jobs(queue, [self.job(rel)])
        with mock.patch.object(store_types, 'MAX_WIKI_BYTES', size):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
        now = wall_time.time()
        with mock.patch.object(worker, 'compile_candidate', return_value=None), \
                mock.patch.object(wall_time, 'time', return_value=now):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
        job, = self.queue_rows()
        sha = self.project.revision(source)['sha256']
        self.assertEqual((job.get('_wikiCapacityHold'), job.get('_processedContentRevision')), (None, sha))
        with pipeline.open_pipeline(self.root) as store:
            store.prune_terminal(wall_time.time_ns() + 31 * 86400 * 10**9)
        with mock.patch.object(wall_time, 'time', return_value=now + 30):
            self.assertEqual(self.run_compile_queue()['remaining'], 0)
        self.assertEqual((self.calls('extract'), self.open_rows()), (1, ['topic-0']))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.suppressions('capacity_answer'), {})

    def test_capacity_checkpoint_retains_real_writer_failure(self):
        from memvane.store import types as store_types

        self.cards_of(2)
        rel = 'docs/topic-0.md'
        self.project.write_note(rel, 'A new source revision needs additional details.\n')
        self.answers.append([{'title': 'Topic 0', 'summary': 'Additional considerations in this durable decision. ' * 12}])
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        intake.append_source_jobs(queue, [self.job(rel)])
        ceiling = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))
        with mock.patch.object(store_types, 'MAX_WIKI_BYTES', ceiling):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
        now = wall_time.time()
        with mock.patch.object(verify, 'enqueue_review', return_value=False) as publish, \
                mock.patch.object(wall_time, 'time', return_value=now):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
            publish.assert_called_once()
        self.assertEqual(self.calls('extract'), 1)
        with mock.patch.object(wall_time, 'time', return_value=now + 30):
            self.assertEqual((self.run_compile_queue()['remaining'], self.calls('extract')), (0, 1))
        self.assertEqual(self.open_rows(), ['topic-0'])

    def enqueue_capacity_review_fixture(self):
        from memvane.store import types as store_types

        self.cards_of(2)
        rel = 'docs/topic-0.md'
        self.project.write_note(rel, 'A new decision on the existing source.\n')
        self.answers.append([{'title': 'New axis', 'summary': 'Another decision from this revision.'}])
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        intake.append_source_jobs(queue, [self.job(rel)])
        ceiling = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))
        with mock.patch.object(store_types, 'MAX_WIKI_BYTES', ceiling):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)

    def test_capacity_checkpoint_bounds_paid_judge_after_writer_failure(self):
        self.enqueue_capacity_review_fixture()
        self.assert_bounded_checkpoint_judges('new-axis', 'topic-1')

    def test_capacity_retry_is_deferred_to_writer_due(self):
        from memvane.app import runtime_dispatch
        from memvane.runtime import runtime_wake_policy as policy
        from memvane.runtime.types import DispatchFailure
        from memvane.wiki.compile import selected_execution

        self.enqueue_capacity_review_fixture()
        now = wall_time.time()
        spawn = subprocess.run

        def child(argv, **kwargs):
            if 'wiki-compile-worker' not in argv:
                return spawn(argv, **kwargs)
            report = self.run_compile_queue()
            return SimpleNamespace(returncode=0, stdout=json.dumps(report), stderr='')

        with mock.patch.object(verify, 'publish_first_card', return_value=False) as publish, \
                mock.patch.object(subprocess, 'run', side_effect=child), \
                mock.patch.object(workspace, 'claim_lifecycle', return_value=None), \
                mock.patch.object(wall_time, 'time', return_value=now) as clock:
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
            for elapsed in (0, 29):
                clock.return_value = now + elapsed
                wait = selected_execution.run(self.root)
                self.assertEqual((wait['state'], wait['reason'], wait.get('nextDue')),
                                 ('deferred', 'writer_retry_wait', now + 30))
                failure = DispatchFailure('target_deferred', detail='deferred:deferred:writer_retry_wait')
                runtime_dispatch._retain_writer_deadline('laya-compile', wait, failure)
                outcome = policy.settle(0, done=False, now=now + elapsed, error=failure, kind='laya-compile')
                self.assertEqual((outcome['ack'], outcome['due'], outcome['count']), (False, now + 30, 0))
            publish.assert_called_once()
        self.assertEqual((self.calls('extract'), len(self.queue_rows())), (1, 1))

    def test_due_writer_does_not_take_a_runnable_source_batch_slot(self):
        self.enqueue_capacity_review_fixture()
        now = wall_time.time()
        with mock.patch.object(wall_time, 'time', return_value=now) as clock:
            with mock.patch.object(verify, 'publish_first_card', return_value=False):
                self.assertEqual(self.run_compile_queue()['remaining'], 1)
            self.config['compile'].setdefault('budget', {})['extractorPerRun'] = 1
            rel = 'docs/later-runnable.md'
            self.project.write_note(rel, 'A later source with runnable extraction.')
            self.answers.append([{'title': 'Later runnable', 'summary': 'An independent decision.'}])
            intake.append_source_jobs(self.root / '.memvane/compile/source-queue.jsonl', [self.job(rel)])
            clock.return_value = now + 29
            outcome = self.run_compile_queue()
            self.assertEqual((outcome['completed'], outcome['remaining']), (1, 1))
        pending, = self.queue_rows()
        self.assertEqual(pending['source']['path'], 'docs/topic-0.md')
        self.assertIn('later-runnable', self.cards())
        self.assertEqual(self.calls('extract'), 2)

    def test_capacity_stale_owner_cannot_rewind_paid_writer_attempts(self):
        from memvane.wiki.compile import job_extraction

        self.enqueue_capacity_review_fixture()
        self.config['compile']['semanticDedup']['enabled'] = True
        self.fake.responses['dedup'] = {'verdict': 'distinct', 'reason': 'different decisions'}
        now = wall_time.time()

        real_writer = worker.compile_candidate

        def write_then_lose_claim(*args, **kwargs):
            result = real_writer(*args, **kwargs)
            if self.calls('dedup') == 1:
                with pipeline.open_pipeline(self.root) as store:
                    claimed, = store.queued_jobs('source', states=('claimed',))
                    owner = job_extraction.SOURCE_CLAIM.get()
                    self.assertEqual(store.finish_claim('source', owner, [claimed['payload']],
                                                        source_ids=[claimed['jobId']]), 1)
                for elapsed in (30, 150):
                    with mock.patch.object(wall_time, 'time', return_value=now + elapsed):
                        self.assertEqual(self.run_compile_queue()['remaining'], 1)
                self.assertEqual(self.calls('dedup'), 3)
            return result

        with mock.patch.object(writer, 'query_wiki_candidates', return_value=[(self.path('topic-1'), .8)]), \
                mock.patch.object(verify, 'publish_first_card', return_value=False), \
                mock.patch.object(worker, 'compile_candidate', side_effect=write_then_lose_claim):
            with pipeline.open_pipeline(self.root) as store:
                claimed, = store.claim_jobs('source', os.getpid(), 'old-capacity-owner')
            with mock.patch.object(wall_time, 'time', return_value=now), \
                    mock.patch.object(workspace, 'schema3_checkout', return_value=None):
                with self.assertRaisesRegex((OSError, ValueError), 'capacity checkpoint write failed|checkpoint_claim_lost'):
                    worker._process_claimed_job(self.root, self.config, self.config['compile'], claimed['payload'],
                                                self.bound, None, {'remaining': 1},
                                                claimed['jobId'], 'old-capacity-owner')
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                answer, = store.suppression_rows('capacity_answer').values()
                attempt, = answer['payload']['state']['writerAttempts'].values()
                self.assertEqual((attempt['count'], attempt['due']), (3, now + 750))
            for elapsed, remaining in ((749, 1), (750, 0), (1500, 0)):
                with mock.patch.object(wall_time, 'time', return_value=now + elapsed):
                    self.assertEqual(self.run_compile_queue()['remaining'], remaining)
        self.assertEqual((self.calls('extract'), self.calls('dedup')), (1, 4))
        failed = [row for row in self.log() if row.get('reason') == 'writer_write_failed']
        self.assertEqual((len(failed), self.queue_rows()), (1, []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.suppressions('capacity_answer'), {})

    def test_capacity_answer_survives_a_stale_queue_observation_and_checkout_deferral(self):
        from memvane.store import types as store_types
        self.cards_of(2)
        rel = 'docs/topic-0.md'
        source = self.project.write_note(rel, 'Revision A needs additional details.\n')
        original = source.read_bytes()
        sha = self.project.revision(source)['sha256']
        answer = [{'title': 'Topic 0', 'summary': 'Additional considerations in this durable decision. ' * 12}]
        self.answers[:] = [answer, answer]
        changed = {self.project.raw_name: {'root': str(self.root), 'created': [], 'updated': [rel]}}
        size = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))
        queue = self.root / '.memvane/compile/source-queue.jsonl'
        args = SimpleNamespace(json=True, flush_all=True)

        def enqueue():
            plan = intake.enqueue_changed_sources(str(self.root), self.config, changed, engine='claude')
            self.assertEqual(plan['queued'], 1, plan)

        enqueue()
        with mock.patch.object(store_types, 'MAX_WIKI_BYTES', size):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
        source.write_text('Revision B is observed while A is waiting.\n', encoding='utf-8')
        enqueue()
        observed, = self.queue_rows()
        self.assertEqual(observed['contentRevision'], self.project.revision(source)['sha256'])
        self.assertNotEqual(observed['contentRevision'], sha)
        self.assertNotIn('_processedContentRevision', observed)
        source.write_bytes(original)

        open_path = Path.open

        def unreadable(path, *args, **kwargs):
            if path == source:
                raise OSError('temporary source read failure')
            return open_path(path, *args, **kwargs)

        for read in (open_path, unreadable):
            with mock.patch.object(workspace, 'schema3_checkout', side_effect=OSError('checkout deferred')), \
                    mock.patch.object(Path, 'open', read), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(worker._main_locked(args, self.root, self.config, self.config['compile'],
                                                    queue, self.bound), 0)
            remaining, = self.queue_rows()
            self.assertEqual(remaining['contentRevision'], observed['contentRevision'])
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(list(store.suppressions('capacity_answer').values()), [sha])

        self.assertEqual(self.run_compile_queue()['remaining'], 0)
        self.assertEqual((self.calls('extract'), self.open_rows(), len(self.archived())), (1, ['topic-0'], 0))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.suppressions('capacity_answer'), {})

    def test_frozen_answer_survives_three_proof_timeouts_and_writer_retry(self):
        self.check_frozen_writer_retry()

    def test_frozen_checkpoint_retains_real_writer_failure(self):
        @contextlib.contextmanager
        def fail_publish():
            with mock.patch.object(verify, 'publish_first_card', return_value=False) as publish:
                yield
                publish.assert_called_once()

        self.check_frozen_writer_retry(patch_writer=fail_publish)

    def test_frozen_checkpoint_bounds_paid_judge_after_writer_failure(self):
        self.enqueue_frozen_source()
        self.answers.append([{'title': 'Frozen result', 'summary': 'Retained paid answer.'}])
        self.assert_bounded_checkpoint_judges('frozen-result', 'unrelated-proof-sentinel')
        self.assert_frozen_item_skipped()

    def assert_frozen_item_skipped(self):
        from memvane.wiki.intake import wiki_backfill

        cohort = json.loads(wiki_backfill._path(self.decision).read_text(encoding='utf-8'))
        item, = cohort['items'].values()
        self.assertEqual(item['stage'], 'skipped')
        summary = wiki_backfill.summary(cohort)
        self.assertEqual((summary['state'], summary['settled'], summary['skipped']), ('complete_with_skips', 0, 1))

    def test_frozen_response_rejection_remains_skipped_after_settlement_restart(self):
        self.enqueue_frozen_source()
        self.answers.append([{'title': '', 'summary': 'Retained answer without a title.'}])
        with mock.patch.object(intake, 'settle_job', side_effect=OSError('interrupted before settlement')):
            with self.assertRaisesRegex(OSError, 'interrupted before settlement'):
                self.run_compile_queue()
        self.assertEqual(self.run_compile_queue()['remaining'], 0)
        self.assert_frozen_item_skipped()
        self.assertEqual((self.calls('extract'), self.calls('dedup'), self.cards(),
                          self.queue_rows(), self.open_rows()),
                         (1, 0, ['unrelated-proof-sentinel'], [], ['unrelated-proof-sentinel']))

    def test_frozen_writer_rejection_after_one_sibling_reports_settled(self):
        from memvane.wiki.intake import wiki_backfill

        self.enqueue_frozen_source()
        self.answers.append([{'title': 'Frozen result', 'summary': 'A completed sibling.'},
                             {'title': '', 'summary': 'Another sibling without a title.'}])
        self.assertEqual(self.run_compile_queue()['remaining'], 0)
        cohort = json.loads(wiki_backfill._path(self.decision).read_text(encoding='utf-8'))
        item, = cohort['items'].values()
        self.assertEqual((item['stage'], wiki_backfill.summary(cohort)['state']), ('settled', 'complete'))
        self.assertEqual((self.calls('extract'), self.cards(), self.queue_rows(), self.open_rows()),
                         (1, ['frozen-result', 'unrelated-proof-sentinel'], [],
                          ['frozen-result', 'unrelated-proof-sentinel']))

    def test_markerless_source_failure_skips_the_dispatched_backfill_item(self):
        self.enqueue_frozen_source()
        self.answers.extend([[{'title': 'Frozen result', 'summary': 'Retained paid answer.'}],
                             [{'title': '', 'summary': 'A rejected ordinary answer.'}],
                             [{'title': '', 'summary': 'Another rejected ordinary answer.'}]])
        now = wall_time.time()
        with mock.patch.object(verify, 'publish_first_card', return_value=False) as publish:
            with mock.patch.object(wall_time, 'time', return_value=now):
                self.assertEqual(self.run_compile_queue()['remaining'], 1)
            ordinary = self.job('docs/frozen.md')
            intake.append_source_jobs(self.root / '.memvane/compile/source-queue.jsonl', [ordinary])
            self.assertEqual(sum(row.get('initialBackfill') is None for row in self.queue_rows()), 1)
            with mock.patch.object(wall_time, 'time', return_value=now + 5):
                self.assertEqual(self.run_compile_queue()['remaining'], 2)
            with mock.patch.object(wall_time, 'time', return_value=now + 6):
                self.assertEqual(self.run_compile_queue()['remaining'], 1)
            waiting, = self.queue_rows()
            self.assertIsNotNone(waiting.get('initialBackfill'))
            self.assert_frozen_item_skipped()
            for elapsed in (30, 150, 750, 1500):
                with mock.patch.object(wall_time, 'time', return_value=now + elapsed):
                    self.assertEqual(self.run_compile_queue()['remaining'], int(elapsed < 750))
            self.assertEqual(publish.call_count, 4)
        self.assert_frozen_item_skipped()
        self.assertEqual((self.calls('extract'), self.calls('dedup'), self.queue_rows(),
                          self.cards(), self.open_rows()),
                         (3, 0, [], ['unrelated-proof-sentinel'], ['unrelated-proof-sentinel']))

    def test_frozen_writer_checkpoint_is_cleaned_if_its_claim_finishes_elsewhere(self):
        self.enqueue_frozen_source()
        self.answers.append([{'title': 'Frozen result', 'summary': 'Retained paid answer.'}])
        with mock.patch.object(verify, 'publish_first_card', return_value=False):
            self.assertEqual(self.run_compile_queue()['remaining'], 1)
        with pipeline.open_pipeline(self.root) as store:
            source, = store.claim_jobs('source', os.getpid(), 'finish-without-frozen-work')
            key, = (row[0] for row in store._conn.execute('SELECT binding_digest FROM backfill_checkpoints'))
            self.assertEqual(store.backfill_checkpoint(key)['state']['sourceJobId'], source['jobId'])
            self.assertEqual(store.finish_claim('source', 'finish-without-frozen-work', []), 0)
            self.assertIsNone(store.backfill_checkpoint(key))
            self.assertFalse(store.has_waiting_work())
        self.assertEqual((self.calls('extract'), self.queue_rows()), (1, []))

    def test_frozen_lost_writer_reply_stays_bounded(self):
        self.enqueue_frozen_source()
        self.answers.append([{'title': 'Frozen result', 'summary': 'Retained paid answer.'}])
        self.check_lost_frozen_writer_reply('frozen-result', 'unrelated-proof-sentinel')

    def test_capacity_lost_writer_reply_stays_bounded(self):
        self.enqueue_capacity_review_fixture()
        self.check_lost_frozen_writer_reply('new-axis', 'topic-1')

    def test_capacity_new_source_row_does_not_replay_an_earlier_rows_generation(self):
        # M5: a ticket binds the source row, so a new row of the same revision never adopts row one's generation.
        self.check_capacity_second_source_row('Another decision from this revision.', lose_second_writer_run=True)

    def test_capacity_reservation_replays_only_its_exact_sibling_effect(self):
        # M6: a ticketed reservation has no answer digest, so a changed answer is not replayed by target.
        self.check_capacity_second_source_row('A different answer for the same canonical card.',
                                              lose_second_writer_run=False)

    def check_capacity_second_source_row(self, summary, *, lose_second_writer_run):
        from memvane.store import types as store_types

        self.enqueue_capacity_review_fixture()
        self.assertEqual(self.run_compile_queue()['remaining'], 0)
        rel = '.memvane/wiki/concepts/new-axis.md'
        card = self.wiki / 'concepts/new-axis.md'
        self.assertTrue(card.is_file())
        self.run_verify()
        card.unlink()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.generations(target_path=rel)), 1)
        extracted = self.calls('extract')
        # The same revision returns as a new source row, forced to recompile its machine-only card.
        self.answers.append([{'title': 'New axis', 'summary': summary}])
        intake.append_source_jobs(self.root / '.memvane/compile/source-queue.jsonl',
                                  [{**self.job('docs/topic-0.md'), 'forceRecompile': True}])
        ceiling = sum(path.stat().st_size for path in self.wiki.glob('*/*.md'))
        real_writer = worker.compile_candidate
        now = wall_time.time()
        writer_calls = []

        def write(*args, **kwargs):
            writer_calls.append(len(writer_calls) + 1)
            return None if lose_second_writer_run and len(writer_calls) == 2 else real_writer(*args, **kwargs)

        with mock.patch.object(worker, 'compile_candidate', side_effect=write):
            with mock.patch.object(store_types, 'MAX_WIKI_BYTES', ceiling):
                self.assertEqual(self.run_compile_queue()['remaining'], 1)
            observed = []
            for elapsed in (1, 31):
                with mock.patch.object(wall_time, 'time', return_value=now + elapsed):
                    report = self.run_compile_queue()
                observed.append((report['remaining'], card.is_file(), list(writer_calls)))
        expected = [(1, False, [1, 2]), (0, True, [1, 2, 3])] if lose_second_writer_run else [
            (0, True, [1, 2]), (0, True, [1, 2])]
        self.assertEqual(observed, expected)
        self.assertIn(summary, card.read_text(encoding='utf-8'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.generations(target_path=rel)), 2)
        self.assertEqual((self.calls('extract') - extracted, self.queue_rows()), (1, []))

    def check_lost_frozen_writer_reply(self, target, neighbor):
        self.config['compile']['semanticDedup']['enabled'] = True
        self.fake.responses['dedup'] = {'verdict': 'distinct', 'reason': 'different decisions'}
        real_writer = worker.compile_candidate
        now = wall_time.time()
        writer_calls = []
        rel = f'.memvane/wiki/concepts/{target}.md'
        prior_reviews = len(self.open_rows())

        def lose_reply(*args, **kwargs):
            result = real_writer(*args, **kwargs)
            writer_calls.append(result['action'])
            return None if len(writer_calls) == 1 else result

        with mock.patch.object(writer, 'query_wiki_candidates', return_value=[(self.path(neighbor), .8)]), \
                mock.patch.object(worker, 'compile_candidate', side_effect=lose_reply):
            for elapsed, remaining in ((0, 1), (29, 0), (30, 0), (150, 0)):
                with mock.patch.object(wall_time, 'time', return_value=now + elapsed):
                    self.assertEqual(self.run_compile_queue()['remaining'], remaining)
                self.assertTrue(self.path(target).is_file())
                self.assertEqual(writer_calls, ['created'])
        self.assertEqual(self.queue_rows(), [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            opened = [row['payload']['kind'] for row in store.queued_jobs('verify')
                      if row['payload']['targetPath'] == rel]
            self.assertEqual((writer_calls, opened, len(store.generations(target_path=rel))),
                             (['created'], ['review'], 1))
        self.assertEqual(self.calls('extract'), 1)
        self.assertEqual(self.calls('dedup'), 1)
        self.run_verify()
        self.assertEqual((self.calls('verify'), self.open_rows()), (prior_reviews + 1, []))

    def assert_bounded_checkpoint_judges(self, target, neighbor):
        self.config['compile']['semanticDedup']['enabled'] = True
        self.fake.responses['dedup'] = {'verdict': 'distinct', 'reason': 'different decisions'}
        unrelated_reviews = self.open_rows()
        now = wall_time.time()
        with mock.patch.object(writer, 'query_wiki_candidates', return_value=[(self.path(neighbor), .8)]), \
                mock.patch.object(verify, 'publish_first_card', return_value=False) as publish:
            for elapsed, expected in ((0, 1), (29, 1), (30, 2), (149, 2),
                                      (150, 3), (749, 3), (750, 4), (1500, 4)):
                with mock.patch.object(wall_time, 'time', return_value=now + elapsed):
                    report = self.run_compile_queue()
                self.assertEqual(self.calls('dedup'), expected)
                if elapsed < 750:
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        source, = store.queued_jobs('source')
                        self.assertNotIn('_writerRetryDue', source['payload'])
                        self.assertEqual(store.compile_writer_due(source['jobId'], source['payload'], now + elapsed),
                                         now + {1: 30, 2: 150, 3: 750}[expected])
                if elapsed == 150:
                    with pipeline.open_pipeline(self.root) as store:
                        if target == 'new-axis':
                            saved = store.suppression_rows('capacity_answer')
                            self.assertEqual(len(saved), 1)
                            revision = self.project.revision(self.root / 'docs/topic-0.md')['sha256']
                            self.assertEqual(store.prune_capacity_answers(lambda _: revision), 0)
                            self.assertEqual(store.suppression_rows('capacity_answer'), saved)
                        else:
                            pruned = store.prune_terminal(wall_time.time_ns() + 31 * 86400 * 10**9)
                            self.assertEqual(pruned['backfillCheckpoints'], 0)
        self.assertEqual((self.calls('extract'), self.calls('dedup'), self.calls('verify'), publish.call_count),
                         (1, 4, 0, 4))
        self.assertEqual((report['remaining'], self.queue_rows(), self.open_rows()), (0, [], unrelated_reviews))
        self.assertNotIn(target, self.cards())
        self.assertEqual(sum(row.get('reason') == 'writer_write_failed' for row in self.log()), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.suppressions('capacity_answer'), {})

    def test_secret_rejection_drains_frozen_backfill_and_preserves_a_transient_sibling(self):
        self.config['compile'].update(triggers=['post_sync_source'], mode='auto-wiki')
        install = self.home / 'install'
        install.mkdir(mode=0o700)
        journal = install / 'journal.sqlite'
        journal.touch()
        self.decision.update(journalPath=str(journal), storePath=str(install / 'store.sqlite'))
        snapshot = {}
        for name in ('a-blocked', 'b-mixed', 'c-later'):
            rel = f'docs/{name}.md'
            source = self.project.write_note(rel, f'Durable source decision {name}.\n')
            snapshot[self.project.raw_name + '/' + rel] = self.project.revision(source)['sha256']
        intake.seed_source_snapshot(self.decision, snapshot, generation='g1')
        grant = intake.record_grant(self.decision, 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.decision, 'sync', grant))
        env = mock.patch.dict(os.environ, {'QMD_SYNC_COMPILE_MAX': '1'})
        env.start()
        self.addCleanup(env.stop)

        def dispatch():
            return intake.drain_after_sync(
                self.decision, intake.observe_grants(self.decision), recheck=lambda: None,
                view_generation='g1', raw_snapshot=snapshot)['initialBackfill']

        blocked = {'title': 'Secret sk-' + 'synthetic' * 3, 'summary': 'Synthetic rejected answer.'}
        mixed = {'title': 'Safe sibling', 'summary': 'The other candidate can safely publish.'}
        later = {'title': 'Later card', 'summary': 'Following source can proceed.'}
        self.answers[:] = [[blocked], [blocked, mixed], [later]]
        self.assertEqual((dispatch()['dispatched'], len(self.queue_rows())), (1, 1))
        now = wall_time.time()
        with mock.patch.object(worker, 'compile_candidate', return_value=None), \
                mock.patch.object(wall_time, 'time', return_value=now):
            self.assertEqual((self.run_compile_queue()['remaining'], self.calls('extract')), (1, 1))
        with mock.patch.object(wall_time, 'time', return_value=now + 30):
            self.assertEqual((self.run_compile_queue()['remaining'], self.calls('extract')), (0, 1))
        progress = dispatch()
        self.assertEqual((progress['skipped'], progress['dispatched'], progress['pending']), (1, 1, 1))

        def unavailable(root, candidate, **kwargs):
            return None if candidate['title'] == mixed['title'] else self.write(root, candidate, **kwargs)

        with mock.patch.object(worker, 'compile_candidate', side_effect=unavailable), \
                mock.patch.object(wall_time, 'time', return_value=now + 30):
            self.assertEqual((self.run_compile_queue()['remaining'], self.calls('extract')), (1, 2))
            progress = dispatch()
            self.assertEqual((progress['dispatched'], progress['pending']), (1, 1))
        with mock.patch.object(wall_time, 'time', return_value=now + 60):
            self.assertEqual((self.run_compile_queue()['remaining'], self.calls('extract')), (0, 2))
        progress = dispatch()
        self.assertEqual((progress['settled'], progress['skipped'], progress['dispatched']), (1, 1, 1))
        self.assertEqual((self.run_compile_queue()['remaining'], self.calls('extract')), (0, 3))
        self.assertEqual(self.cards(), ['later-card', 'safe-sibling'])
        self.assertEqual(dispatch()['state'], 'complete_with_skips')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store._conn.execute('SELECT COUNT(*) FROM backfill_checkpoints').fetchone()[0], 0)

    def test_frozen_retry_migrates_a_paid_checkpoint_from_the_old_binding(self):
        from memvane.wiki.compile import backfill_work
        current = getattr(backfill_work, '_source_binding', dict)

        def legacy(job):
            binding = current(job)
            if '_sourceProofRetry' in job:
                binding['_sourceProofRetry'] = job['_sourceProofRetry']
            return binding

        self.check_frozen_writer_retry(
            lambda: mock.patch.object(backfill_work, '_source_binding', side_effect=legacy, create=True))

    def enqueue_frozen_source(self):
        from memvane.settings import api as settings
        self.config['compile'].update(triggers=['post_sync_source', 'post_tool_source', 'session_start_source'],
                                      mode='auto-wiki')
        install = self.home / 'install'
        install.mkdir(mode=0o700)
        journal = install / 'journal.sqlite'
        journal.touch()
        self.decision.update(journalPath=str(journal), storePath=str(install / 'store.sqlite'))
        rel = 'docs/frozen.md'
        source = self.project.write_note(rel, 'A durable initial release decision.\n')
        snapshot = {self.project.raw_name + '/' + rel: self.project.revision(source)['sha256']}
        intake.seed_source_snapshot(self.decision, snapshot, generation='g1')
        grant = intake.record_grant(self.decision, 'sync', engine='claude')
        self.assertTrue(intake.activate_grant(self.decision, 'sync', grant))
        found = {'config': self.config, 'projectRoot': str(self.root)}
        with mock.patch.object(settings, 'find_project_config', return_value=found), \
                mock.patch.object(settings, 'load_project_config', return_value=self.config):
            intake.drain_after_sync(self.decision, intake.observe_grants(self.decision),
                                    recheck=lambda: None, view_generation='g1', raw_snapshot=snapshot)
        self.project.write_note('docs/sentinel.md', 'An unrelated wiki card.')
        self.direct('docs/sentinel.md', 'Unrelated proof sentinel', trigger='session_start_source')

    def check_frozen_writer_retry(self, patch_binding=contextlib.nullcontext, *, patch_writer=None):
        self.enqueue_frozen_source()
        with mock.patch.object(worker, 'SELECTED_PROOF_SECONDS', -1000):
            for _ in range(3):
                report = self.run_compile_queue()
                self.assertEqual((report['remaining'], self.calls('extract')), (1, 0))
        self.answers.extend([[{'title': 'Frozen result', 'summary': 'Retained paid answer.'}]] * 2)
        transient = patch_writer() if patch_writer else mock.patch.object(worker, 'compile_candidate', return_value=None)
        now = wall_time.time()
        with transient, patch_binding(), mock.patch.object(wall_time, 'time', return_value=now):
            report = self.run_compile_queue()
        self.assertEqual((report['remaining'], self.calls('extract')), (1, 1))
        with mock.patch.object(wall_time, 'time', return_value=now + 30):
            report = self.run_compile_queue()
        self.assertEqual((report['remaining'], self.calls('extract')), (0, 1))
        self.assertIn('frozen-result', self.cards())
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.prune_terminal(wall_time.time_ns() + 31 * 86_400 * 10**9)
                             ['backfillCheckpoints'], 0)

    def test_store_headroom_uses_only_paths_admitted_by_publication(self):
        self.cards_of(4)
        self.decision['recallSettings']['skipPaths'] = ['concepts/topic-0.md', 'concepts/topic-1.md']
        self.project.write_note('docs/uncompiled.md', 'A new decision on an admitted path.\n')
        with mock.patch('memvane.store.types.MAX_MEMBERS', 4):
            result, _ = self.compile('docs/uncompiled.md', 'Uncompiled')
        self.assertEqual((result[:2], self.calls('extract'), len(self.cards())), ((True, False), 1, 5))

    def test_member_headroom_allows_a_refresh_with_no_new_card(self):
        self.cards_of(5)
        self.project.write_note('docs/topic-0.md', 'The existing decision changed.\n')
        with mock.patch('memvane.store.types.MAX_MEMBERS', 5):
            result, _ = self.compile('docs/topic-0.md', 'Topic 0')
        self.assertEqual((result[:2], self.calls('extract'), self.open_rows()), ((True, False), 1, ['topic-0']))
        self.run_verify()
        self.assertEqual(len(self.cards()), 5)
        self.assertIn(self.project.revision(self.root / 'docs/topic-0.md')['sha256'], self.path('topic-0').read_text())

    def test_a_same_bytes_job_after_a_partial_prune_uses_the_pruned_revision_receipt(self):
        self.cards_of(4, day=5)
        self.project.write_note('docs/old.md', '# old\n\nDurable decision.\n')
        self.compile('docs/old.md', 'Old Alpha', day=0)
        self.direct('docs/old.md', 'Old Beta', trigger='session_start_source', day=3)
        self.run_verify()
        self.fake.calls.clear()
        with mock.patch.object(lifecycle_types, 'PRUNE_CARD_LIMIT', 5):
            self.assertEqual(self.lifecycle(5 + 731)['pruned'], 1)
        self.assertEqual(self.pruned(), ['old-alpha'])
        self.prune_override.stop()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            counts = [len(store.suppressions(kind)) for kind in ('prune_intent', 'pruned_revision', 'verify')]
        result, reasons = self.compile('docs/old.md', 'Old Alpha', day=900)
        self.assertEqual((result[:2], reasons, self.calls('extract')), ((True, False), ['pruned_same_revision'], 0))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual([len(store.suppressions(kind)) for kind in ('prune_intent', 'pruned_revision', 'verify')],
                             counts)
        self.assertNotIn('old-alpha', self.cards())
        self.answers.clear()

    def test_an_interrupted_pass_resumes_without_overshooting_the_limit(self):
        self.cards_of(7, step=1)
        real = wiki_source_retire.delete_card
        seen = []

        def crash_on_second(*args, **kwargs):
            seen.append(args[3].stem)
            if len(seen) == 2:
                raise KeyboardInterrupt('killed between two deletions')
            return real(*args, **kwargs)
        with mock.patch.object(wiki_source_retire, 'delete_card', side_effect=crash_on_second), \
                self.assertRaises(KeyboardInterrupt):
            self.lifecycle(6 + 731)
        self.assertEqual((self.pruned(), len(self.cards())), (['topic-0'], 6))
        result = self.lifecycle(6 + 731)
        self.assertEqual((result['pruned'], result['cards']), (2, 4))
        self.assertEqual(self.pruned(), ['topic-0', 'topic-1', 'topic-2'])
