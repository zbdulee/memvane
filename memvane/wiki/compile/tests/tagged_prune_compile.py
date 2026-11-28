"""Exercise an archived release's compile worker and writer after an age prune."""
import contextlib
import io
import json
from pathlib import Path
import sys
from unittest.mock import patch

from memvane.wiki.compile import wiki_compile as writer, wiki_compile_worker as worker
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace

bundle, root, config, bound, job = sys.argv[1:]
bundle, root = Path(bundle), Path(root)
config, bound, job = map(json.loads, (config, bound, job))
wiki = root / config['wikiPath']
calls = []


def extract(_argv, payload, _timeout, _cwd):
    calls.append(payload['source']['path'])
    return {'candidates': [{'title': 'Topic 0', 'summary': 'Same source again.'}]}, None, 0


def compile_card(root, candidate, final_reason=None, check=False):
    with workspace.card_write_lock(root), workspace.mutation_lock(root), \
            contextlib.redirect_stdout(io.StringIO()) as out:
        code = writer._compile_locked(root, config, config['compile'], wiki, candidate,
                                      budget_final=final_reason, check=check)
    assert code == 0, out.getvalue()
    return json.loads(out.getvalue().splitlines()[-1])


with patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'recheck'), \
        patch.object(workspace, 'request_sync'), patch.object(workspace, 'request_compile'), \
        patch.object(worker, 'resolve_extractor_argv', return_value=['fixture-extractor']), \
        patch.object(worker, 'gather_similar_pages', return_value=[]), \
        patch.object(worker, 'run_extractor', side_effect=extract), \
        patch.object(worker, 'compile_candidate', side_effect=compile_card):
    result = worker.process_job_settled(root, config, config['compile'], job)

for name, module in sys.modules.copy().items():
    if (name == 'memvane' or name.startswith('memvane.')) and getattr(module, '__file__', None):
        assert Path(module.__file__).resolve().is_relative_to(bundle.resolve()), name

print(json.dumps({'result': result[:2], 'calls': len(calls), 'reason': pipeline.log_rows(root, 'candidate')[-1].get('reason'),
                  'cardPresent': bool(list(wiki.rglob('topic-0.md')))}))
