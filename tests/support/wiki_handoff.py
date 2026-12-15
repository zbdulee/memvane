"""Cross-domain fixtures for a compiler driving the pipeline ledger.

They read and fail the ledger the way a worker stopped mid-claim leaves it.
"""
def failing_ledger_method(name, error):
    """Patch ``pipeline.api.open_pipeline`` so the handle's ``name`` method raises ``error``."""
    from unittest.mock import patch
    from memvane.wiki.pipeline import api as pipeline
    real = pipeline.open_pipeline

    class Handle:
        def __init__(self, store):
            self._store = store

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._store.close()

        def __getattr__(self, attr):
            if attr == name:
                def fail(*args, **kwargs):
                    raise error
                return fail
            return getattr(self._store, attr)

    return patch.object(pipeline, 'open_pipeline', lambda *a, **k: Handle(real(*a, **k)))


def dead_claim(queue, job, attempts):
    """Leave ``job`` as the only row of ``queue``, claimed by a dead pid ``attempts`` times."""
    import json
    import sqlite3
    import time
    import uuid
    from memvane.wiki.pipeline.types import DB_NAME
    from memvane.wiki.workspace import api as workspace
    _plan(queue, lambda rows: ([r['jobId'] for r in rows], [job], None))
    with sqlite3.connect(str(queue.parent / DB_NAME)) as db:
        db.execute("UPDATE compile_jobs SET state = 'claimed', claim_pid = 99999999, claim_token = ?, "
                   'attempt_count = ?, updated_ns = ?', (uuid.uuid4().hex, attempts, time.time_ns()))
    return json.dumps(job, ensure_ascii=False, sort_keys=True)


def claimed_jobs(queue):
    """Rows of ``queue`` still held by a claim (live or dead)."""
    import json
    import sqlite3
    from memvane.wiki.pipeline.types import DB_NAME
    path = queue.parent / DB_NAME
    if not path.exists():
        return []
    with sqlite3.connect(str(path)) as db:
        return [json.loads(row[0]) for row in db.execute(
            "SELECT payload_json FROM compile_jobs WHERE state = 'claimed' ORDER BY created_ns")]


def hold_claimed(queue, count, pid=None):
    """Mark the newest ``count`` queued rows of ``queue`` as held by a live claim of ``pid``."""
    import os
    import sqlite3
    from memvane.wiki.pipeline.types import DB_NAME
    with sqlite3.connect(str(queue.parent / DB_NAME)) as db:
        db.execute("UPDATE compile_jobs SET state = 'claimed', claim_pid = ?, claim_token = 'held' WHERE job_id IN "
                   "(SELECT job_id FROM compile_jobs WHERE state = 'queued' ORDER BY created_ns DESC LIMIT ?)",
                   (os.getpid() if pid is None else pid, count))


def _plan(queue, planner):
    """Run ``planner`` over the queued rows of a ledger queue in one transaction."""
    from memvane.wiki.pipeline import api as pipeline
    queue.parent.mkdir(parents=True, exist_ok=True)
    kind = 'verify' if queue.name == 'verify-queue.jsonl' else 'source'
    with pipeline.open_pipeline_dir(queue.parent) as store:
        return store.plan_jobs(kind, planner)


def verify_rows(root, *, states=('queued', 'claimed')):
    """Verify rows of a project as ``{'jobId','state','reason','payload','image'}``, oldest first."""
    import json
    import sqlite3
    from pathlib import Path
    from memvane.wiki.pipeline.types import DB_NAME
    path = Path(root) / '.memvane/compile' / DB_NAME
    if not path.exists():
        return []
    marks = ','.join('?' for _ in states)
    with sqlite3.connect(str(path)) as db:
        rows = db.execute(f'SELECT job_id, state, reason, payload_json, pending_blob FROM verify_jobs '
                          f'WHERE state IN ({marks}) ORDER BY created_ns, job_id', tuple(states)).fetchall()
    return [{'jobId': job_id, 'state': state, 'reason': reason, 'payload': json.loads(payload),
             'image': None if blob is None else bytes(blob)} for job_id, state, reason, payload, blob in rows]


def released_cursor_writer(case, decision, action, generation='tag-head', *, ref='v1.1.16'):
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[2]
    bundle = case.home / ref
    script = repo / 'memvane/wiki/intake/tests/tagged_cursor_input.py'
    if not bundle.exists():
        bundle.mkdir()
        archive = subprocess.check_output(['git', '-C', str(repo), 'archive', ref,
                                           'memvane', 'package.json', 'plugin.json'])
        subprocess.run(['tar', '-x', '-C', str(bundle)], input=archive, check=True)
        tagged_module = subprocess.check_output(['git', '-C', str(repo), 'show',
                                                  f'{ref}:memvane/wiki/intake/wiki_discovery.py'])
        case.assertEqual((bundle / 'memvane/wiki/intake/wiki_discovery.py').read_bytes(), tagged_module)
    result = subprocess.run([sys.executable, '-B', str(script), action, generation], cwd=bundle,
                            input=json.dumps(decision), text=True,
                            env={**os.environ, 'PYTHONPATH': os.pathsep.join(map(str, (bundle, repo)))},
                            capture_output=True)
    case.assertEqual(result.returncode, 0, result.stderr)
    return json.loads(result.stdout.splitlines()[-1]) if result.stdout.startswith('{') else None


def build_released_skip_paths_install(case, *, rules=('build', 'omit'), dirname='tag-project',
                                      install_id='4' * 32):
    """A release writer's actual head, cursor and matching selected reader."""
    import json
    from pathlib import Path
    from memvane.journal import api as journal
    from tests.support.install_builder import build_install
    from tests.support.project import make_project

    project = make_project(case.home, dirname=dirname)
    project.write_note('docs/note.md', 'initial\n')
    project.write_note('rebuild/a.md', 'A tag compile rule excludes this parent.\n')
    project.write_note('docs/omit/b.md', 'The tag store excludes this path.\n')
    project.commit()
    install = build_install(case, project, install_id=install_id)
    project.write_settings(skip_paths=rules)
    decision = journal.select_route(str(project.root), action='recall')
    path = Path(released_cursor_writer(case, decision, 'path')['path'])
    path.unlink()
    released_cursor_writer(case, decision, 'seed')
    head = released_cursor_writer(case, decision, 'publish')
    case.assertEqual(head['state'], 'indexed', head)
    case.assertEqual(json.loads(path.read_bytes())['baseGen'], head['generation'])
    return install, project, decision, path, head['generation']


def released_source_batch(case, project, cfg, sources, *, existing=False):
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    bundle = case.home / 'v1.1.16'
    script = Path(__file__).resolve().parents[2] / 'memvane/wiki/compile/tests/tagged_source_batch.py'
    repo = Path(__file__).resolve().parents[2]
    result = subprocess.run([sys.executable, '-B', str(script)], cwd=bundle, capture_output=True, text=True,
                            env={**os.environ, 'PYTHONPATH': os.pathsep.join(map(str, (bundle, repo)))},
                            input=json.dumps({'root': str(project.root), 'config': cfg, 'paths': sources, 'existing': existing}))
    case.assertEqual(result.returncode, 0, result.stderr)
    report = json.loads(result.stdout.splitlines()[-1])
    case.assertEqual(report['ledger'], 'ok')
    case.assertCountEqual(report['calls'], sources)
