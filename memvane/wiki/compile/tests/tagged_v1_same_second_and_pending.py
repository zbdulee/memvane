"""Drive a released 1.x writer for same-second precision and pending-replacement fixtures.

Run with that release first on PYTHONPATH (cwd = its archive):
  same_second <scratch>
      .100s compile alpha -> .400s verify inconclusive -> .800s recompile alpha
      (compile writes whole-second ISO timestamps; verifier audit writes microseconds).
  pending_replace <scratch>
      compile alpha -> verify pass (verified card) -> update source -> compile
      pending replacement (writes hidden ``.alpha.md.pending-<hash16>`` + queue row
      with ``pendingPath`` and ``expectedTargetHash``).
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
from unittest import mock

from memvane.wiki.compile import wiki_compile as writer
from memvane.wiki.verify import api as verify
from memvane.wiki.verify import wiki_verify_worker
from memvane.wiki.workspace import api as workspace
from tests.support.project import make_project
from tests.support.settings_fake import expanded

bundle, mode, scratch = sys.argv[1:4]
assert Path(writer.__file__).resolve().is_relative_to(Path(bundle).resolve())
project = make_project(Path(scratch), name='project', dirname='project', git=False)
root = project.root.resolve()
compile_dir = root / '.memvane/compile'
target = '.memvane/wiki/concepts/alpha.md'


def _cfg(review: bool = True) -> dict:
    return expanded(project, compile={'semanticDedup': {'enabled': False}, 'verify': {
        'enabled': review, 'onFail': 'none', 'onInconclusive': 'none',
    }})


def _compile(text: str, *, summary: str | None = None, review: bool = True) -> str:
    note = project.write_note('docs/alpha.md', text)
    rev = project.revision(note)
    cfg = _cfg(review)
    candidate = {
        'sources': [{k: rev[k] for k in ('kind', 'collection', 'path')}],
        'sourceRevisions': [rev],
        'summary': summary if summary is not None else text,
        'title': 'Alpha',
        'targetPath': target,
        'engine': 'claude',
        'trigger': 'post_tool_source',
    }
    with workspace.card_write_lock(root), workspace.mutation_lock(root), \
            contextlib.redirect_stdout(io.StringIO()) as out:
        rc = writer._compile_locked(root, cfg, cfg['compile'], project.wiki, candidate, False)
    assert rc == 0, out.getvalue()
    return json.loads(out.getvalue().splitlines()[-1])['action']


if mode == 'same_second':
    class WallClock(datetime):
        fraction = 100000

        @classmethod
        def now(cls, tz=None):
            return cls(2026, 7, 4, 0, 0, 10, cls.fraction, tzinfo=tz)

    with mock.patch.object(writer, 'datetime', WallClock):
        assert _compile('Alpha original evidence.') == 'created'
        live_before = (root / target).read_bytes()
        WallClock.fraction = 400000
        ans = {'verdict': 'inconclusive', 'claims': [], 'reasons': ['only first revision']}
        with mock.patch.object(
                wiki_verify_worker, 'now_iso',
                side_effect=lambda: WallClock.now(timezone.utc).isoformat().replace('+00:00', 'Z')), \
                mock.patch('memvane.wiki.engines.api.run_extractor', return_value=(ans, None, 0)), \
                contextlib.redirect_stdout(io.StringIO()):
            verify.run(root, _cfg(), _cfg()['compile'])
        WallClock.fraction = 800000
        action = _compile('Next revision, distinct bytes.')
    queued = [json.loads(line) for line in (compile_dir / 'verify-queue.jsonl').read_text().splitlines() if line.strip()]
    logs = [json.loads(line) for line in (compile_dir / 'verify-log.jsonl').read_text().splitlines() if line.strip()]
    print(json.dumps({
        'root': str(root),
        'replacementAction': action,
        'queueTs': queued[0]['ts'],
        'liveUnchanged': (root / target).read_bytes() == live_before,
        'audit': [[row.get('result'), row.get('verdict'), row.get('ts')] for row in logs],
    }))
elif mode == 'pending_replace':
    selected = ({
        'projectRoot': str(root),
        'recallSettings': {'skipPaths': []},
        'collectionRoots': {
            project.wiki_name: str(project.wiki.resolve()),
            project.raw_name: str(root),
        },
        'collections': [
            {'name': project.wiki_name, 'role': 'wiki', 'sourceRoot': str(project.wiki.resolve())},
            {'name': project.raw_name, 'role': 'source', 'sourceRoot': str(root)},
        ],
    }, {'productRouteAllowed': True})
    pass_ans = {'verdict': 'pass', 'claims': [{'claim': 'c', 'supported': True, 'quote': 'Alpha original'}],
                'reasons': []}
    with mock.patch.object(workspace, 'selected', return_value=selected), \
            mock.patch.object(workspace, 'recheck'), \
            mock.patch.object(workspace, 'request_sync'), \
            mock.patch.object(workspace, 'append_activity'):
        assert _compile('Alpha original verified source.') == 'created'
        with mock.patch('memvane.wiki.engines.api.run_extractor', return_value=(pass_ans, None, 0)), \
                contextlib.redirect_stdout(io.StringIO()):
            verify.run(root, _cfg(), _cfg()['compile'])
        verified_text = (root / target).read_text(encoding='utf-8')
        assert '\nstatus: verified\n' in verified_text, verified_text
        assert _compile('Alpha updated replacement source.', summary='Updated replacement summary.') == 'updated'
    queued = [json.loads(line) for line in (compile_dir / 'verify-queue.jsonl').read_text().splitlines() if line.strip()]
    assert len(queued) == 1 and 'pendingPath' in queued[0], queued
    pending_file = root / queued[0]['pendingPath']
    assert pending_file.is_file(), pending_file
    print(json.dumps({
        'root': str(root),
        'pendingPath': queued[0]['pendingPath'],
        'expectedTargetHash': queued[0]['expectedTargetHash'],
        'pendingBytes': pending_file.read_text(encoding='utf-8'),
    }))
else:
    raise SystemExit(f'unknown mode: {mode}')
