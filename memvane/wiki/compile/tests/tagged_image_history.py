"""Run actual release publication, verification and retention writers in an archive."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

import memvane
from memvane.wiki.compile.wiki_compile import markdown_page
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import DAY_NS
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace


def run(root, name, rev, mode, config):
    wiki = root / '.memvane/wiki'
    target = wiki / f'concepts/{name}.md'
    source = {key: rev[key] for key in ('kind', 'collection', 'path')}
    revisions = [] if mode == 'no-revision' else [rev]
    image = markdown_page({'title': name, 'sources': [source], 'sourceRevisions': revisions},
                          'The source records the decision.', 'generated', [], rev['sha256']).encode()
    rel = target.relative_to(root).as_posix()
    job = {'kind': 'review', 'targetPath': rel, 'sourceRevisions': revisions, 'sourceHash': rev['sha256'],
           'expectedTargetHash': hashlib.sha256(image).hexdigest(), 'sources': [source],
           'authoritativeSources': [source], 'engine': 'claude'}
    generation = {'action': 'created', 'targetPath': rel, 'sourceHash': rev['sha256'], 'status': 'generated'}
    if mode == 'owner':
        lock = workspace.try_compile_run_lock(root)
        assert lock is not None
        try:
            with pipeline.open_pipeline(root) as store:
                assert len(store.claim_jobs('verify', os.getpid(), 'tagged')) == 1
            print('claimed', flush=True)
            sys.stdin.read()
        finally:
            os.close(lock)
        return None
    if mode in ('interrupt', 'stall'):
        def enter(*_args):
            with (root / 'entered').open('ab') as stream:
                stream.write(b'x')
            os._exit(41)
        with patch.object(engines, 'run_extractor', enter):
            verify.run(root, config, config['compile'])
        return None
    if mode == 'settle':
        answer = {'verdict': 'inconclusive', 'claims': [], 'reasons': ['insufficient evidence']}
        with patch.object(engines, 'run_extractor', return_value=(answer, None, 0)):
            return verify.run(root, config, config['compile'])
    with workspace.card_write_lock(root), workspace.mutation_lock(root):
        if mode in ('rebirth', 'rebirth-review'):
            target.unlink()
        assert verify.publish_first_card(root, wiki, job, image, review=mode in ('review', 'rebirth-review'),
                                         manifest=generation)
    if mode == 'prune':
        with pipeline.open_pipeline(root) as store:
            store.prune_terminal(time.time_ns() + 31 * DAY_NS)
    return target.stat().st_ino


if __name__ == '__main__':
    bundle, root, name, revision, mode, cfg = sys.argv[1:]
    assert Path(memvane.__file__).resolve().is_relative_to(Path(bundle).resolve())
    print(json.dumps(run(Path(root), name, json.loads(revision), mode, json.loads(cfg))))
