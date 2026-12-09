"""Run a released bundle's wiki writers or its Wiki list read (child of ``test_wiki_list_reads``).

``write <root> <plan.json>``: publish generated cards through ``publish_first_card``
(review rows, generations, card images) and run the verify worker once with a
fake engine, so ``verify_jobs``, ``verify_log`` and ``verify_verdict`` rows are
the released writer's. ``list <home> <target_id> <queries.json>``: that
release's ``wiki_list`` DTO for each ``[status, q, limit]``.
Prints one JSON object with the module source path as evidence of the bundle.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from unittest import mock


def _card_text(wiki_card, rev, name):
    lines = ''.join('  - ' + line + '\n' for line in wiki_card.dump_source_revisions([rev]))
    return (f'---\ntitle: "{name.title()}"\nstatus: generated\ncreatedBy: qmd-auto-context\n'
            'triggers:\n  - post_tool_source\nsourceRevisions:\n' + lines + '---\n'
            '<!-- qmd:auto:start id="main" sourceHash="abc123" -->\n## Summary\n'
            f'{name} text.\n<!-- qmd:auto:end -->\n')


def _publish(root, plan, name):
    from memvane.wiki.card import api as wiki_card
    from memvane.wiki.verify import api as verify
    from memvane.wiki.workspace import api as workspace
    note = root / f'{name}-src.md'
    note.write_text(f'{name} body\n', encoding='utf-8')
    rev = {'kind': 'file', 'path': note.name, 'collection': plan['collection'],
           **wiki_card.snapshot_bytes(note)[0]}
    image = _card_text(wiki_card, rev, name).encode('utf-8')
    target_path = f'.memvane/wiki/concepts/{name}.md'
    sources = [{key: rev[key] for key in ('kind', 'collection', 'path')}]
    job = {'ts': '2026-07-04T00:00:00Z', 'kind': 'review', 'targetPath': target_path,
           'expectedTargetHash': hashlib.sha256(image).hexdigest(), 'sources': sources,
           'sourceRevisions': [rev], 'authoritativeSources': sources, 'sourceHash': 'abc123',
           'engine': 'claude', 'trigger': 'post_tool_source'}
    manifest = {'action': 'created', 'targetPath': target_path, 'sourceHash': 'abc123',
                'status': 'generated', 'engine': 'claude'}
    with workspace.card_write_lock(root), workspace.mutation_lock(root):
        if not verify.publish_first_card(root, root / '.memvane/wiki', job, image, review=True, manifest=manifest):
            raise SystemExit(f'publish failed: {name}')


def write(root, plan):
    from memvane.wiki.verify import api as verify
    root = Path(root).resolve()
    for name in plan['cards']:
        _publish(root, plan, name)

    def run_extractor(argv, payload, timeout, project_root):
        text = json.dumps(payload)
        verdict = next((value for key, value in plan['verdicts'].items() if f'/{key}.md' in text), 'pass')
        return ({'verdict': verdict, 'claims': [{'claim': 'c', 'supported': verdict == 'pass', 'quote': 'q'}],
                 'reasons': [] if verdict == 'pass' else ['not supported']}, None, 0)
    with mock.patch('memvane.wiki.engines.api.run_extractor', run_extractor):
        verify.run(root, plan['config'], plan['config']['compile'])
    return {'source': verify.__file__}


def list_views(home, target_id, queries):
    from memvane.ui import wiki_adapters
    views = [wiki_adapters.wiki_list(target_id, status=status, q=q, limit=limit, home=home)
             for status, q, limit in queries]
    return {'source': wiki_adapters.__file__, 'views': views}


if __name__ == '__main__':
    mode, args = sys.argv[1], sys.argv[2:]
    if mode == 'publish':
        from memvane.wiki.verify import api as verify
        _publish(Path(args[0]).resolve(), {'collection': args[1]}, args[2])
        out = {'source': verify.__file__}
    elif mode == 'write':
        out = write(args[0], json.loads(Path(args[1]).read_text(encoding='utf-8')))
    else:
        out = list_views(args[0], args[1], json.loads(Path(args[2]).read_text(encoding='utf-8')))
    print(json.dumps(out))
