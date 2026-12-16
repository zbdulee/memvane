"""Run a source batch with the released queue writer, compiler and pipeline."""
import argparse
import json
from pathlib import Path
import sys
from unittest.mock import patch

from memvane.settings import types as settings_types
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
    paths = request['paths']
    calls = []

    def extract(_argv, payload, _timeout, _root):
        calls.append(payload['source']['path'])
        return {'candidates': []}, None, 0

    bound = workspace.selected(root)
    args = argparse.Namespace(json=False, flush_all=True)
    with patch.object(engines, 'run_extractor', side_effect=extract), \
            patch.object(worker, 'gather_similar_pages', return_value=[]):
        # The released worker's per-run extractor limit: default 10, at most MAX_COMPILE_PER_RUN.
        per_run = int(cfg['compile'].get('budget', {}).get('extractorPerRun', 10) or 10)
        step = max(1, min(per_run, settings_types.MAX_COMPILE_PER_RUN))
        for offset in range(0, len(paths), step):
            batch = paths[offset:offset + step]
            if request.get('existing'):
                assert [job['source']['path'] for _, job in workspace.read_queue(queue)] == paths[offset:]
            else:
                jobs = [intake.source_record(rel, str(root), str(root), cfg, 'codex', trigger='post_sync_source')
                        for rel in batch]
                assert all(jobs)
                intake.append_source_jobs(queue, jobs)
            assert worker._main_locked(args, root, cfg, cfg['compile'], queue, bound) == 0
            assert sorted(calls[offset:]) == sorted(batch)
    with pipeline.open_pipeline(root, readonly=True) as store:
        assert not store.queued_jobs('source')
    print(json.dumps({'calls': calls, 'ledger': pipeline.pipeline_summary(root)['ledger']}))


if __name__ == '__main__':
    main()
