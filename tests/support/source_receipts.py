"""Produce discovery and retention inputs through the selected compile worker."""
import os
from types import SimpleNamespace
import uuid
from unittest.mock import patch

from memvane.store import api as view_store
from memvane.store.checkout import checkout_values, checkout_view
from memvane.wiki.compile import job_extraction, wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import source_result_key
from memvane.wiki.workspace import api as workspace
from tests.support.settings_fake import expanded


def _checkout(project, scope):
    saved = getattr(project, '_receipt_checkout', None)
    if saved is not None:
        return saved
    db = project.root.parent / (project.root.name + '-fixture-checkout.sqlite')
    binding = view_store.observe_binding(db, scope_id=scope, create_root=str(project.root))
    repo, tree = binding['repository'], binding['worktree']
    project._receipt_checkout = SimpleNamespace(capture=lambda: view_store.capture_view(str(project.root), repo, tree),
                           matches=lambda capture: view_store.capture_matches(capture, repo, tree))
    return project._receipt_checkout


def extract_sources(project, paths, *, outcome='no_candidates'):
    """Run claimed source jobs and return the revision keys of the actual model calls."""
    root = project.root
    cfg = expanded(project, compile={'extractor': {'builtins': ['codex']}, 'verify': {'enabled': False}})
    decision = dict(state='candidate', projectRoot=str(root), installId='1' * 32, scopeId='2' * 32,
                    storeIncarnation='3' * 32, recallSettings={'skipPaths': []},
                    collections=[dict(name=project.raw_name, role='raw', sourceRoot=str(root)),
                                 dict(name=project.wiki_name, role='wiki', sourceRoot=str(project.wiki))],
                    collectionRoots={project.raw_name: str(root), project.wiki_name: str(project.wiki)})
    bound = (decision, {'productRouteAllowed': True})
    checkout = _checkout(project, decision['scopeId']) if (root / '.git').exists() else None
    jobs = [dict(cwd=str(root), selectedRoute=workspace.route_identity(bound), trigger='post_tool_source',
                 engine='codex', source=dict(path=rel, collection=project.raw_name, kind='file')) for rel in paths]
    calls = []

    def generate(_argv, payload, _timeout, _root):
        calls.append(payload['source']['path'])
        return (None, 'invalid_extractor_json', 0) if outcome == 'terminal_failure' else ({'candidates': []}, None, 0)

    claim = uuid.uuid4().hex
    with pipeline.open_pipeline(root) as ledger:
        assert ledger.append_jobs('source', jobs) == len(jobs)
        rows = ledger.claim_jobs('source', os.getpid(), claim)
    assert [row['payload']['source']['path'] for row in rows] == [job['source']['path'] for job in jobs]
    # The checkout read around each source has wall-clock budgets (1 s a Git process, 3 s a capture).
    # A slow host defers the job past them; the fixture wants one settled job per path, so it lifts both.
    with patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'recheck'), \
            patch.object(engines, 'run_extractor', side_effect=generate), \
            patch.object(worker, 'gather_similar_pages', return_value=[]), \
            patch.object(checkout_values, 'CAPTURE_SECONDS', 60.0), patch.object(checkout_view, 'GIT_SECONDS', 30.0):
        for row in rows:
            token = job_extraction.SOURCE_JOB_ID.set(row['jobId'])
            owner = job_extraction.SOURCE_CLAIM.set(claim)
            try:
                result = worker.process_job_settled(root, cfg, cfg['compile'], row['payload'],
                                                    checkout=checkout, selected_route=bound)
                assert result == (True, False, []), result
            finally:
                job_extraction.SOURCE_CLAIM.reset(owner)
                job_extraction.SOURCE_JOB_ID.reset(token)
    with pipeline.open_pipeline(root) as ledger:
        ledger.finish_claim('source', claim, [])
    assert calls == [job['source']['path'] for job in jobs], calls
    return [source_result_key(project.revision(root / rel)) for rel in calls]
