"""Read-only ledger views for the dashboard: ``verify.api.latest_verify_outcomes`` and ``verify.api.v1_pending_verify_count``.

State table (every cell: zero paid calls, zero files created, ledger bytes unchanged):

| ledger / project                                     | latest_verify_outcomes                  | v1_pending_verify_count |
|------------------------------------------------------|-----------------------------------------|-------------------------|
| no ``.memvane`` directory, no database               | ``{}``, no file created                 | 0                       |
| foreign file where the database belongs              | ``{}``                                  | 0                       |
| database, no rows                                    | ``{}``                                  | 0                       |
| verify row queued, no log row                        | verdict/result None, jobState queued    | -                       |
| verify log row, no job row                           | log fields, jobState None               | -                       |
| two log rows / two job rows of a target              | the newest of each                      | -                       |
| 1.x ``verify-queue.jsonl`` beside a 1.x project      | (not consulted)                         | its non-empty lines     |
| the same project after the cutover                   | (not consulted)                         | 0                       |
| ``verify-queue.jsonl`` symlink / empty / blank lines | (not consulted)                         | 0 / 0 / non-empty only  |

Rows come from the real writers: the verifier (log and job rows) and the released 1.1.0
compile writer (the 1.x queue).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys

from memvane.wiki.compile import wiki_compile as writer
from memvane.wiki.compile.tests.release_tags import archived_tag
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.project import make_project
from tests.support.settings_fake import expanded

REPO = Path(__file__).resolve().parents[5]
COMPILE_TESTS = REPO / 'memvane/wiki/compile/tests'
CLAIM = {'claim': 'c', 'supported': True, 'quote': 'q'}
INCONCLUSIVE = {'verdict': 'inconclusive', 'claims': [], 'reasons': ['paraphrase not quoted']}
PASS = {'verdict': 'pass', 'claims': [CLAIM], 'reasons': []}


class VerifyOutcomes(FixtureCase):
    def project_with_card(self, name='alpha'):
        self.project = make_project(self.home, git=False, dirname=f'project-{name}')
        self.root = self.project.root.resolve()
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False}})
        revision = self.project.revision(self.project.write_note(f'docs/{name}.md', f'{name.title()} source.'))
        candidate = {'sources': [{k: revision[k] for k in ('kind', 'collection', 'path')}],
                     'sourceRevisions': [revision], 'summary': f'{name.title()} fact.', 'title': name.title(),
                     'targetPath': f'.memvane/wiki/concepts/{name}.md', 'engine': 'claude',
                     'trigger': 'post_tool_source'}
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = writer._compile_locked(self.root, self.config, self.config['compile'],
                                          self.root / '.memvane/wiki', candidate)
        self.assertEqual(code, 0, out.getvalue())
        return f'.memvane/wiki/concepts/{name}.md'

    def drain(self, answer):
        fake = FakeEngines({'verify': answer}).install(self)
        verify.run(self.root, self.config, self.config['compile'])
        return fake

    # -- latest_verify_outcomes ------------------------------------------------------------------
    def test_an_absent_or_unreadable_ledger_is_empty_and_creates_nothing(self):
        import gc
        import warnings
        self.project = make_project(self.home, git=False, dirname='project-empty')
        root = self.project.root.resolve()
        self.assertEqual(verify.latest_verify_outcomes(root), {})
        self.assertFalse((root / '.memvane/compile').exists())
        compile_dir = root / '.memvane/compile'
        compile_dir.mkdir(parents=True)
        (compile_dir / 'wiki-pipeline.sqlite3').write_bytes(b'not a database' * 100)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always', ResourceWarning)
            self.assertEqual(verify.latest_verify_outcomes(root), {})
            gc.collect()
        self.assertEqual([w for w in caught if issubclass(w.category, ResourceWarning)], [])
        self.assertEqual(verify.v1_pending_verify_count(root), 0)

    def test_deferred_verify_job_state_is_surfaced(self):
        target = self.project_with_card('alpha')
        with pipeline.open_pipeline(self.root) as store:
            store._conn.execute("UPDATE verify_jobs SET state = 'deferred', reason = 'engine_cooldown'")
            store._conn.commit()
        outcome = verify.latest_verify_outcomes(self.root)[target]
        self.assertEqual((outcome['jobState'], outcome['jobReason']), ('deferred', 'engine_cooldown'))

    def test_an_empty_ledger_is_empty(self):
        self.project_with_card('alpha')
        with pipeline.open_pipeline(self.root) as store:
            store._conn.execute('DELETE FROM verify_jobs')
            store._conn.commit()
        self.assertEqual(verify.latest_verify_outcomes(self.root), {})

    def test_a_queued_row_without_a_verdict_reports_the_job_only(self):
        target = self.project_with_card('alpha')
        self.assertEqual(verify.latest_verify_outcomes(self.root), {target: {
            'verdict': None, 'result': None, 'reasons': [], 'engine': None, 'ts': None,
            'jobState': 'queued', 'jobReason': None}})

    def test_the_latest_log_row_and_latest_job_of_each_target_win(self):
        target = self.project_with_card('alpha')
        self.drain(INCONCLUSIVE)
        first = verify.latest_verify_outcomes(self.root)[target]
        self.assertEqual((first['verdict'], first['result'], first['reasons'], first['engine'],
                          first['jobState'], first['jobReason']),
                         ('inconclusive', 'inconclusive', ['paraphrase not quoted'], 'claude', 'done', 'kept'))
        self.assertIsInstance(first['ts'], str)
        manual = verify.enqueue_manual_review(self.root, self.config, target)
        self.assertEqual(manual['status'], 'queued')
        queued = verify.latest_verify_outcomes(self.root)[target]
        # The new job is queued; the log still shows the previous verdict until it runs.
        self.assertEqual((queued['jobState'], queued['verdict']), ('queued', 'inconclusive'))
        self.drain(PASS)
        final = verify.latest_verify_outcomes(self.root)[target]
        self.assertEqual((final['verdict'], final['result'], final['jobState'], final['jobReason']),
                         ('pass', 'verified', 'done', 'verified'))
        self.assertEqual(final['engine'], 'claude')

    def test_reading_never_changes_the_ledger(self):
        target = self.project_with_card('alpha')
        self.drain(INCONCLUSIVE)
        db = self.root / '.memvane/compile/wiki-pipeline.sqlite3'
        before = {p.name: p.read_bytes() for p in db.parent.iterdir() if p.name.startswith(db.name)}
        verify.latest_verify_outcomes(self.root)
        after = {p.name: p.read_bytes() for p in db.parent.iterdir() if p.name.startswith(db.name)}
        self.assertEqual(after.get(db.name), before.get(db.name))
        self.assertIn(target, verify.latest_verify_outcomes(self.root))

    # -- v1_pending_verify_count -----------------------------------------------------------------
    def v1_project(self, tag='v1.1.0'):
        bundle = archived_tag(REPO, self.tmp, tag)
        scratch = self.tmp / f'{tag}-scratch'
        scratch.mkdir()
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO)))}
        child = subprocess.run([sys.executable, '-B', str(COMPILE_TESTS / 'tagged_v1_reviews.py'),
                                str(bundle), str(scratch)], cwd=bundle, env=env, capture_output=True,
                               text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr)
        data = json.loads(child.stdout.splitlines()[-1])
        self.root = Path(data['root'])
        return data['rows']

    def test_the_count_is_the_released_writers_queue_until_the_cutover_removes_it(self):
        rows = self.v1_project()
        self.assertEqual(len(rows), 5)
        self.assertTrue(pipeline.needs_v1_migration(self.root))
        self.assertEqual(verify.v1_pending_verify_count(self.root), 5)
        queue = self.root / '.memvane/compile/verify-queue.jsonl'
        with queue.open('a', encoding='utf-8') as handle:
            handle.write('\n   \n')
        self.assertEqual(verify.v1_pending_verify_count(self.root), 5)
        pipeline.migrate_from_v1(self.root, wiki_root=self.root / '.memvane/wiki')
        self.assertFalse(pipeline.needs_v1_migration(self.root))
        self.assertEqual(verify.v1_pending_verify_count(self.root), 0)

    def test_a_queue_that_is_a_link_or_empty_counts_zero(self):
        self.v1_project()
        queue = self.root / '.memvane/compile/verify-queue.jsonl'
        real = queue.with_name('real-queue.jsonl')
        queue.rename(real)
        queue.symlink_to(real)
        self.assertTrue(pipeline.needs_v1_migration(self.root))
        self.assertEqual(verify.v1_pending_verify_count(self.root), 0)
        queue.unlink()
        queue.write_text('', encoding='utf-8')
        real.unlink()
        self.assertEqual(verify.v1_pending_verify_count(self.root), 0)

    def test_a_project_without_1x_state_counts_zero(self):
        self.project_with_card('alpha')
        self.assertFalse(pipeline.needs_v1_migration(self.root))
        self.assertEqual(verify.v1_pending_verify_count(self.root), 0)
