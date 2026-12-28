"""1.x -> 2.0 cutover: decision ledgers imported once from release writers, the rest discarded."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import patch

from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import DB_NAME, SOURCE_EXTRACTION_RESULT_KIND
from tests.support.case import FixtureCase
from tests.support.project import make_project

TAGS = ('v1.1.0', 'v1.1.1', 'v1.1.2')
REPO = Path(__file__).resolve().parents[5]


def archived(tag, directory):
    bundle = directory / tag
    if not bundle.exists():
        bundle.mkdir()
        archive = subprocess.run(['git', '-C', str(REPO), 'archive', tag, 'memvane', 'package.json'],
                                 check=True, capture_output=True)
        subprocess.run(['tar', '-x', '-C', str(bundle)], input=archive.stdout, check=True)
    return bundle


class ReleasedQueueTests(FixtureCase):
    def test_u21_u22_release_ledger_validation_and_retention_preserve_current_receipts(self):
        from tests.support.source_receipts import extract_sources

        bundle = archived('v1.1.16', self.tmp)
        project = make_project(self.home, git=False)
        project.write_note('docs/receipt.md', 'A real raw source revision.\n')
        identity, = extract_sources(project, ['docs/receipt.md'])
        with pipeline.open_pipeline(project.root) as current:
            before = current.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND, [identity])
        writer = """
import json
import sys
from pathlib import Path
from memvane.wiki.pipeline import api
from memvane.wiki.pipeline.types import PipelineError, SUPPRESSION_KINDS

root, kind, key = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
assert Path(api.__file__).is_relative_to(Path.cwd())
with api.open_pipeline(root, readonly=True) as store:
    existing = store.get_suppression(kind, key)
with api.open_pipeline(root) as store:
    try:
        store.set_suppression(kind, key, existing['bodyHash'], {})
    except PipelineError:
        rejected = True
    else:
        rejected = False
    store.set_suppression('verify', 'still-present.md', existing['bodyHash'], {})
api.maintain(root, wiki_root=root / '.memvane/wiki', source_roots=[])
with api.open_pipeline(root, readonly=True) as store:
    print(json.dumps([kind in SUPPRESSION_KINDS, rejected,
                      store.get_suppression(kind, key) == existing,
                      store.get_suppression('verify', 'still-present.md') is not None]))
"""
        child = subprocess.run([sys.executable, '-B', '-c', writer, str(project.root),
                                SOURCE_EXTRACTION_RESULT_KIND, identity],
                               cwd=bundle, env={**os.environ, 'PYTHONPATH': str(bundle)},
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(json.loads(child.stdout), [False, True, True, True])
        with pipeline.open_pipeline(project.root, readonly=True) as current:
            self.assertEqual(current.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND, [identity]), before)

    def test_release_writers_preserve_or_omit_enqueue_time_on_the_frozen_schema(self):
        bundle = archived('v1.1.15', self.tmp)
        root = make_project(self.home, git=False).root
        writer = """
import os
import sys
from pathlib import Path
from memvane.wiki.intake import api as intake
from memvane.wiki.pipeline import api as pipeline

assert Path(pipeline.__file__).resolve().is_relative_to(Path.cwd())
root, action, *names = sys.argv[1:]
root = Path(root)

def job(name, revision):
    return {'source': {'collection': 'docs', 'path': name}, 'engine': 'claude',
            'contentRevision': revision}

if action == 'replace':
    queue = root / '.memvane/compile/source-queue.jsonl'
    intake.append_source_jobs(queue, [job(name, 'replacement') for name in names])
else:
    with pipeline.open_pipeline(root) as store:
        if action == 'append':
            store.append_jobs('source', [job(name, 'original') for name in names])
            store.append_jobs('verify', [{'targetPath': f'concepts/{name}'} for name in names],
                              pending_blobs=[name.encode() for name in names])
        else:
            claimed = store.claim_jobs('source', os.getpid(), 'release')
            store.finish_claim('source', 'release', [row['payload'] for row in claimed])
"""

        def released(action, *names):
            child = subprocess.run([sys.executable, '-B', '-c', writer, str(root), action, *names],
                                   cwd=bundle, env={**os.environ, 'PYTHONPATH': str(bundle)},
                                   capture_output=True, text=True, timeout=60)
            self.assertEqual(child.returncode, 0, child.stderr)

        def ddl(project):
            with sqlite3.connect(pipeline.pipeline_db_path(project)) as db:
                return db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()

        def counts():
            plan = store.work_availability(source_engines=lambda job: (job['engine'],),
                                           verify_engines=lambda job: ())
            return plan['runnable']['source'], plan['quotaOnly']['source']

        released('append', 'first.md')
        release_ddl = ddl(root)
        current = self.home / 'current-layout'
        current.mkdir()
        with pipeline.open_pipeline(current):
            self.assertEqual(ddl(current), release_ddl)
        with pipeline.open_pipeline(root) as store:
            delays = (600, 1200, 2400, 4800, 7200, 86400)
            observed = sum(delays)
            for delay in delays:
                store.note_provider_limit('claude', {'code': 'usage_limit_reached'}, now=observed)
                observed += delay
            self.assertIsNone(store.provider_limits()['claude']['due'])
            self.assertEqual(counts(), (0, 1))
            released('append', 'second.md')
            store.append_jobs('source', [{'source': {'collection': 'docs', 'path': 'third.md'},
                                          'engine': 'claude', 'contentRevision': 'original'}])
            self.assertEqual(counts(), (2, 1))

            created = dict(store._conn.execute('SELECT job_id, created_ns FROM compile_jobs'))
            initial = store.claim_jobs('source', os.getpid(), 'initial')
            third, second, first = reversed(initial)
            self.assertNotIn('_enqueuedNs', second['payload'])
            self.assertEqual(third['payload']['_enqueuedNs'], created[third['jobId']])
            returning = (third, second, first)
            ids = [row['jobId'] for row in returning]
            self.assertEqual(store.finish_claim('source', 'initial', [row['payload'] for row in returning],
                                                source_ids=ids), 3)
            # Legacy rows follow the rewritten queue position, which predates the limit observation.
            self.assertEqual(counts(), (1, 2))

            released('return')
            rows = store.queued_jobs('source')
            self.assertEqual([row['payload']['source']['path'] for row in rows],
                             ['third.md', 'second.md', 'first.md'])
            self.assertTrue(set(ids).isdisjoint(row['jobId'] for row in rows))
            self.assertEqual([row['payload'] for row in rows], [row['payload'] for row in returning])
            self.assertEqual(counts(), (1, 2))

            released('replace', 'third.md')
            replaced, *rest = store.queued_jobs('source')
            self.assertNotEqual(replaced['jobId'], rows[0]['jobId'])
            self.assertNotIn('_enqueuedNs', replaced['payload'])
            self.assertEqual(rest, rows[1:])
            self.assertEqual(counts(), (0, 3))

            claimed = store.claim_jobs('source', os.getpid(), 'unmatched')
            updated = dict(claimed[0]['payload'], partialCompile=True)
            remaining = [updated, *(row['payload'] for row in claimed[1:])]
            self.assertEqual(store.finish_claim('source', 'unmatched', remaining), 3)
            reinserted, *rest = store.queued_jobs('source')
            self.assertNotEqual(reinserted['jobId'], replaced['jobId'])
            self.assertEqual(reinserted['payload'], updated)
            self.assertEqual(rest, rows[1:])

            reviews = store.claim_verify_batch(os.getpid(), 'verify', budget=2)['claimed']
            self.assertEqual([row['payload']['targetPath'] for row in reviews],
                             ['concepts/first.md', 'concepts/second.md'])
            self.assertEqual([store.job_blob('verify', row['jobId']) for row in reviews],
                             [b'first.md', b'second.md'])
        self.assertEqual(ddl(root), release_ddl)


class V1MigrationTests(FixtureCase):
    def written_by(self, tag):
        bundle = archived(tag, self.tmp)
        scratch = self.tmp / f'{tag}-scratch'
        scratch.mkdir()
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO)))}
        child = subprocess.run(
            [sys.executable, '-B', str(REPO / 'memvane/wiki/pipeline/tests/tagged_v1_ledgers.py'),
             str(bundle), str(scratch)], cwd=bundle, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(child.returncode, 0, child.stderr)
        data = json.loads(child.stdout)
        self.assertEqual(data['actions'], ['created', 'created', 'created'])
        return Path(data['root']), data['files']

    def in_progress(self, root):
        compile_dir, wiki = root / '.memvane/compile', root / '.memvane/wiki'
        for name in ('source-queue.jsonl', 'verify-queue.jsonl', 'source-refresh-pending.jsonl',
                     'tombstones.jsonl', 'verify-log.jsonl', 'dedup-deleted.jsonl', 'cooldown',
                     'source-queue.jsonl.claimed.1.abc'):
            (compile_dir / name).write_text('{}\n')
        (compile_dir / '.handoff/v1/hold/' / ('a' * 32)).mkdir(parents=True)
        (compile_dir / '.handoff/v1/copy-quota').mkdir(parents=True)
        (compile_dir / '.handoff/v1/copy-quota/allocated-x').write_text('1')
        (compile_dir / 'retired-wiki').mkdir(exist_ok=True)
        (compile_dir / 'retired-wiki/keep.md').write_text('# kept\n')
        (compile_dir / 'wiki-retrieval').mkdir(exist_ok=True)
        (compile_dir / 'wiki-retrieval/cards.sqlite').write_bytes(b'cache')
        for name in ('.first-' + 'b' * 32, '.alpha.md.pending-' + 'c' * 16, '.pending-ownership.json',
                     '.verify-swap-1', '.pc-' + 'd' * 32):
            (wiki / 'concepts' / name).write_text('hidden')

    def generations(self, root):
        with sqlite3.connect(str(root / '.memvane/compile' / DB_NAME)) as db:
            return [json.loads(r[0]) for r in db.execute('SELECT row_json FROM card_generations ORDER BY id')]

    def test_release_writer_ledgers_import_once_and_everything_else_is_discarded(self):
        for tag in TAGS:
            with self.subTest(tag=tag):
                root, files = self.written_by(tag)
                manifest = [json.loads(line) for line in files['generated-manifest.jsonl'].splitlines()]
                self.in_progress(root)
                self.assertTrue(pipeline.needs_v1_migration(root))
                counts = pipeline.migrate_from_v1(root)
                self.assertEqual((counts['generations'], counts['verifySuppressions'],
                                  counts['dedupSuppressions']), (3, 1, 1))
                self.assertEqual(self.generations(root), manifest)
                with pipeline.open_pipeline(root, readonly=True) as store:
                    self.assertEqual([r['action'] for r in store.generations(
                        target_path='.memvane/wiki/concepts/alpha.md')], ['created'])
                    verify_row = json.loads(files['verify-skipped.jsonl'])
                    self.assertEqual(store.suppressions('verify'), {'docs/beta.md': verify_row['sourceBodyHash']})
                    dedup_row = json.loads(files['dedup-skipped.jsonl'])
                    self.assertEqual(store.suppressions('dedup'), {
                        'concepts/alpha.md\nconcepts/beta.md': dedup_row['pageAHash'] + ':' + dedup_row['pageBHash']})
                compile_dir = root / '.memvane/compile'
                self.assertEqual(sorted(p.name for p in compile_dir.iterdir()),
                                 sorted(['retired-wiki', 'wiki-retrieval', DB_NAME,
                                         *(p.name for p in compile_dir.glob(DB_NAME + '-*')),
                                         *(p.name for p in compile_dir.glob('.*.lock'))]))
                self.assertEqual((compile_dir / 'retired-wiki/keep.md').read_text(), '# kept\n')
                hidden = [p.name for p in (root / '.memvane/wiki').rglob('.*') if p.name != '.memvane-root']
                self.assertEqual(hidden, [])
                self.assertFalse(pipeline.needs_v1_migration(root))
                again = pipeline.migrate_from_v1(root)
                self.assertTrue(again['alreadyMigrated'])
                self.assertEqual(len(self.generations(root)), 3)

    def test_crash_before_commit_reimports_exactly_once_and_after_marker_only_removes(self):
        root, _ = self.written_by('v1.1.2')
        from memvane.wiki.pipeline import migrate, store
        # The marker row is the last write inside the import transaction.
        with patch.object(store.time, 'time', side_effect=RuntimeError('crash before commit')), \
                self.assertRaises(RuntimeError):
            pipeline.migrate_from_v1(root)
        self.assertEqual(self.generations(root), [])
        self.assertTrue((root / '.memvane/compile/generated-manifest.jsonl').exists())
        self.assertTrue(pipeline.needs_v1_migration(root))
        with patch.object(migrate, '_remove_legacy', side_effect=RuntimeError('crash after marker')), \
                self.assertRaises(RuntimeError):
            pipeline.migrate_from_v1(root)
        self.assertEqual(len(self.generations(root)), 3)
        self.assertTrue((root / '.memvane/compile/generated-manifest.jsonl').exists())
        # Imported, but the removal is still pending.
        self.assertTrue(pipeline.v1_migration_marked(root))
        self.assertTrue(pipeline.needs_v1_migration(root))
        again = pipeline.migrate_from_v1(root)
        self.assertTrue(again['alreadyMigrated'])
        self.assertEqual(len(self.generations(root)), 3)
        self.assertFalse((root / '.memvane/compile/generated-manifest.jsonl').exists())
        self.assertFalse(pipeline.needs_v1_migration(root))

    def test_same_second_same_bytes_rows_are_both_kept(self):
        root, files = self.written_by('v1.1.2')
        manifest = root / '.memvane/compile/generated-manifest.jsonl'
        first = files['generated-manifest.jsonl'].splitlines()[0]
        manifest.write_text(files['generated-manifest.jsonl'] + first + '\n', encoding='utf-8')
        counts = pipeline.migrate_from_v1(root)
        self.assertEqual(counts['generations'], 4)

    def test_project_without_1x_files_gets_the_marker(self):
        root = self.tmp / 'fresh'
        (root / '.memvane/compile').mkdir(parents=True)
        # Nothing to import or remove: writers never wait for it.
        self.assertFalse(pipeline.needs_v1_migration(root))
        self.assertFalse(pipeline.v1_migration_marked(root))
        counts = pipeline.migrate_from_v1(root)
        self.assertEqual((counts['generations'], counts['removed']), (0, 0))
        self.assertTrue(pipeline.v1_migration_marked(root))
        self.assertFalse(pipeline.needs_v1_migration(root))

    def test_v1_same_second_unclaimed_queue_row_is_preserved(self):
        import json
        from memvane.wiki.pipeline import migrate

        compile_dir = self.tmp / 'same-sec/.memvane/compile'
        compile_dir.mkdir(parents=True, exist_ok=True)
        ts = '2026-07-04T00:00:10Z'
        (compile_dir / 'verify-log.jsonl').write_text(
            json.dumps({'ts': ts, 'targetPath': '.memvane/wiki/concepts/a.md', 'result': 'inconclusive'}) + '\n',
            encoding='utf-8',
        )
        (compile_dir / 'verify-queue.jsonl').write_text(
            json.dumps({'ts': ts, 'targetPath': '.memvane/wiki/concepts/a.md', 'engine': 'claude'}) + '\n',
            encoding='utf-8',
        )
        (compile_dir / 'verify-queue.jsonl.claimed.99.abcd').write_text(
            json.dumps({'ts': ts, 'targetPath': '.memvane/wiki/concepts/a.md', 'engine': 'claude'}) + '\n',
            encoding='utf-8',
        )
        rows = migrate.v1_review_rows(compile_dir)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['targetPath'], '.memvane/wiki/concepts/a.md')
