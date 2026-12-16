"""Run the archived compile writer against a current test project's real files."""
import hashlib
import json
from pathlib import Path
import sys

from memvane.wiki.compile.supersession import _record


if __name__ == '__main__':
    root, target, revision = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
    image = hashlib.sha256((root / target).read_bytes()).hexdigest()
    assert _record(root, revision, 'failed', None, {}, written=[], anchors={target: image})
