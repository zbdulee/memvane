"""Compile one source into a card with the released queue writer, compiler and pipeline."""
import argparse
import json
from pathlib import Path
import sys
from unittest.mock import patch

from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.intake import api as intake
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace
from tests.support.case import require_fixture_env


def main():
    require_fixture_env()
    assert Path(worker.__file__).resolve().is_relative_to(Path.cwd())
    request = json.load(sys.stdin)
    root, cfg = Path(request['root']), request['config']
    queue = root / '.memvane/compile/source-queue.jsonl'
    calls = []

    def extract(_argv, payload, _timeout, _root):
        calls.append(payload['source']['path'])
        return {'candidates': [request['candidate']]}, None, 0

    job = intake.source_record(request['path'], str(root), str(root), cfg, 'codex', trigger='post_sync_source')
    assert job
    intake.append_source_jobs(queue, [job])
    args = argparse.Namespace(json=False, flush_all=True)
    with patch.object(engines, 'run_extractor', side_effect=extract), \
            patch.object(worker, 'gather_similar_pages', return_value=[]):
        assert worker._main_locked(args, root, cfg, cfg['compile'], queue, workspace.selected(root)) == 0
    with pipeline.open_pipeline(root, readonly=True) as store:
        rows = [(row.get('state'), row.get('reason')) for row in store.queued_jobs('source')]
    print(json.dumps({'source': worker.__file__, 'calls': calls, 'rows': rows}))


if __name__ == '__main__':
    main()
