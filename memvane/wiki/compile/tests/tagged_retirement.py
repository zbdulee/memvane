"""Run the selected retirement or retention entry point from one release bundle."""
import contextlib
import io
import json
from pathlib import Path
import sys
from unittest.mock import patch

from memvane.wiki.lifecycle import api as lifecycle
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.workspace import api as workspace


bundle, root, config, bound, action, *args = sys.argv[1:]
assert Path(bundle).resolve() in Path(lifecycle.__file__).resolve().parents
root, config, bound = Path(root), json.loads(config), json.loads(bound)
with patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'recheck'), \
        patch.object(workspace, 'request_sync'), patch.object(workspace, 'request_compile'), \
        contextlib.redirect_stdout(io.StringIO()):
    if action == 'retain':
        # The released retention module binds its default clock at import.
        with patch('time.time', return_value=float(args[0])):
            result = pipeline.maintain(root, wiki_root=root / config['wikiPath'], source_roots=[root])
    elif action == 'retire':
        result = lifecycle.retire_deleted_source(root, config, bound, bound[0]['collections'][0]['name'], *args)
    elif action == 'settle':
        from memvane.wiki.compile import supersession
        result = supersession.settle(root, bound)
    else:
        raise ValueError(action)
print(json.dumps(result))
