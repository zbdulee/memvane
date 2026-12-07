"""Run one compile worker pass of the checked-out tree (cwd) over a frozen backfill queue.

Started by ``test_frozen_target_hint_replay`` with ``cwd`` and ``PYTHONPATH`` set to a
tree: the archived release or the current checkout. The extractor is a fixed answer
and the writer is that tree's own ``_compile_locked`` in this process; no model runs.
Prints the extractor call count, provider call count, one row per writer call and the
worker's JSON report.
"""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import pwd
import sys
from types import SimpleNamespace
from unittest.mock import patch


def run(request):
    from memvane.runtime import api as runtime
    from memvane.wiki.compile import selected_execution as execution
    from memvane.wiki.compile import wiki_compile as writer, wiki_compile_worker as worker
    from memvane.wiki.workspace import api as workspace

    queue = Path(request['queue'])
    bound, config, answer = request['bound'], request['config'], request['answer']
    root = Path(bound[0]['projectRoot'])
    settings = config['compile']
    wiki_root = (root / config['wikiPath']).resolve()
    extracts = []
    writes = []

    def extract(argv, payload, timeout, project):
        extracts.append(payload['source']['path'])
        return json.loads(json.dumps(answer)), None, 0

    def write(project, candidate, **_kwargs):
        output = io.StringIO()
        with workspace.card_write_lock(project), workspace.mutation_lock(project), \
                patch.object(writer, 'judge_new_page_duplicate',
                             return_value=(None, None, {'outcome': 'unavailable', 'reason': 'fixture'})), \
                patch.object(writer, 'find_wiki_semantic_match', return_value=(None, None)), \
                patch.object(execution, 'recheck'), redirect_stdout(output):
            writer._compile_locked(project, config, settings, wiki_root, candidate)
        result = json.loads(output.getvalue())
        writes.append({'title': candidate.get('title'), 'hint': candidate.get('targetPath'),
                       'action': result.get('action'), 'findings': result.get('findings'),
                       'targetPath': result.get('targetPath')})
        return result

    report = io.StringIO()
    with patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'recheck'), \
            patch.object(workspace, 'schema3_checkout', return_value=None), \
            patch.object(workspace, 'request_sync'), patch.object(workspace, 'request_compile'), \
            patch.object(workspace, 'append_activity'), \
            patch.object(worker, 'gather_similar_pages', return_value=[]), \
            patch.object(worker, '_run_verify_pass', return_value={}), \
            patch.object(worker, 'run_extractor', side_effect=extract), \
            patch.object(runtime, 'provider_run', side_effect=AssertionError('no model call')) as paid, \
            patch.object(worker, 'compile_candidate', side_effect=write), redirect_stdout(report):
        status = worker._main_locked(SimpleNamespace(json=True, flush_all=True), root, config, settings,
                                     queue, bound)
    return {'status': status, 'extracts': len(extracts), 'providerCalls': paid.call_count,
            'writes': writes, 'report': json.loads(report.getvalue())}


def main():
    request = json.load(sys.stdin)
    home = Path.home().resolve()
    assert home == Path(request['home']).resolve()
    assert not home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    assert Path(request['queue']).resolve().is_relative_to(home)
    result = run(request)
    for name, module in sys.modules.copy().items():
        if name == 'memvane' or name.startswith('memvane.'):
            assert Path(module.__file__).resolve().is_relative_to(Path.cwd()), name
    print(json.dumps(result))


if __name__ == '__main__':
    main()
