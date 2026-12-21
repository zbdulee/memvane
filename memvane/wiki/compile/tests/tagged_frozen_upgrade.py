"""Run an archived or current worker with its real queue, checkpoint and card writers."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import pwd
import sys
from types import SimpleNamespace
from unittest.mock import patch

from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.workspace import api as workspace


def main():
    request = json.load(sys.stdin)
    queue = Path(request['queue'])
    bound, config = request['bound'], request['config']
    root = Path(bound[0]['projectRoot'])
    home = Path.home().resolve()
    assert home == Path(request['home']).resolve()
    assert not home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    assert root.is_relative_to(home) and queue.is_relative_to(root)
    assert Path(worker.__file__).resolve().is_relative_to(Path.cwd())
    settings = config['compile']
    settings['batch'] = {'idleSeconds': 86400, 'maxItems': 2}
    args = SimpleNamespace(json=True, flush_all=request['flush'])
    report = io.StringIO()
    with ExitStack() as scope, patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'recheck'), \
            patch.object(workspace, 'schema3_checkout', return_value=None), \
            patch.object(workspace, 'request_sync'), patch.object(workspace, 'request_compile'), \
            patch.object(engines, 'run_extractor', return_value=(request['answer'], None, 0)) as paid, \
            redirect_stdout(report):
        if 'now' in request:
            scope.enter_context(patch('time.time', return_value=request['now']))
        status = worker._main_locked(args, root, config, settings, queue, bound)
    assert status == 0, report.getvalue()
    print(json.dumps({'extracts': paid.call_count, 'report': json.loads(report.getvalue())}))


if __name__ == '__main__':
    main()
