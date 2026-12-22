"""Automatic wiki maintenance: paid-call deduplication, supersession, halted-cap recovery, and dedup revival.

Every test here uses synthetic temporary fixtures and stub engines (zero live models, zero paid calls,
zero production paths).
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
from pathlib import Path
import time
from unittest import mock

from memvane.wiki.compile import selected_execution, supersession, wiki_compile as writer, wiki_compile_worker as worker
from memvane.wiki.engines import api as engines_api
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import DAY_NS
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.project import make_project
from tests.support.settings_fake import expanded

CLAIM = {'claim': 'fact', 'supported': True, 'quote': 'source'}
PASS = {'verdict': 'pass', 'claims': [CLAIM], 'reasons': []}
FAIL = {'verdict': 'fail', 'claims': [{**CLAIM, 'supported': False}], 'reasons': ['contradicted']}
INCONCLUSIVE = {'verdict': 'inconclusive', 'claims': [], 'reasons': ['unclear']}
AUTO_BODY = '<!-- qmd:auto:start -->\n## Summary\n\nFact from source.\n<!-- qmd:auto:end -->\n'


class AutoWikiMaintenanceTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False, dirname='auto-wiki')
        self.root = self.project.root.resolve()
        self.wiki = self.root / '.memvane/wiki'
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False}})

    def compile_card(self, name: str, text: str | None = None, *, engine: str = 'claude') -> Path:
        note = self.project.write_note(f'docs/{name}.md', text or f'{name.title()} source.\n')
        revision = self.project.revision(note)
        candidate = {
            'sources': [{k: revision[k] for k in ('kind', 'collection', 'path')}],
            'sourceRevisions': [revision],
            'summary': f'{name.title()} fact.',
            'title': name.title(),
            'targetPath': f'.memvane/wiki/concepts/{name}.md',
            'engine': engine,
            'trigger': 'post_tool_source',
        }
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = writer._compile_locked(self.root, self.config, self.config['compile'], self.wiki, candidate)
        self.assertEqual(code, 0, out.getvalue())
        return self.wiki / f'concepts/{name}.md'

    def card_sha(self, rel: str) -> str:
        return hashlib.sha256((self.wiki / rel).read_bytes()).hexdigest()

    def _with_verify_cli(self, cli: str):
        real = engines_api.extractor_settings()
        updated = {**real, 'phaseClis': {**real['phaseClis'], 'verify': cli}}
        return mock.patch.object(engines_api, 'extractor_settings', return_value=updated)

    # -- 1. Paid-call dedup across retention, mtime-only churn, and source change ----------------

    def test_terminal_verdict_survives_retention_and_mtime_churn_without_repaying(self):
        card = self.compile_card('alpha', 'Alpha original.\n')
        fake = FakeEngines({'verify': FAIL}).install(self)
        verify.run(self.root, self.config, self.config['compile'])
        self.assertEqual(len(fake.calls), 1)
        self.assertIn('status: generated', card.read_text(encoding='utf-8'))
        # Card is never deleted on verifier fail/inconclusive.
        self.assertTrue(card.exists())

        # Simulate 31-day terminal retention pruning verify_jobs.
        with pipeline.open_pipeline(self.root) as store:
            pruned = store.prune_terminal(time.time_ns() + 31 * DAY_NS)
        self.assertEqual(pruned['verifyJobs'], 1)
        # Re-seed engine knowledge via another card, plus touch source mtime only.
        self.compile_card('beta', 'Beta.\n')
        note = self.root / 'docs/alpha.md'
        future = time.time() + 120
        os.utime(note, (future, future))

        counts = worker.reload_unreviewed_cards(self.root, self.config)
        self.assertEqual(counts['reviewed'], 1)
        self.assertEqual(counts['queued'], 0)
        verify.run(self.root, self.config, self.config['compile'])
        # Only beta was paid; alpha's proof-bound terminal verdict blocked duplicate payment.
        self.assertEqual(len(fake.calls), 2)

        # The UI keeps the exact verdict after retention and identifies a gap for changed bytes.
        idx = verify.verify_outcome_index(self.root)
        rev = [self.project.revision(note)]
        matched = verify.match_verify_outcome(idx, '.memvane/wiki/concepts/alpha.md', self.card_sha('concepts/alpha.md'), rev)
        self.assertEqual((matched['verdict'], matched['result']), ('fail', 'kept'))
        card.write_text(card.read_text(encoding='utf-8') + '\nHuman edit.\n', encoding='utf-8')
        changed = verify.match_verify_outcome(
            idx, '.memvane/wiki/concepts/alpha.md', self.card_sha('concepts/alpha.md'), rev,
        )
        self.assertEqual(changed['result'], 'current_history_missing')
        self.assertIsNone(changed['verdict'])

    def machine_card_text(self, title: str, sources=(), *, status: str = 'generated',
                          raw_revisions: list[str] | None = None, extra_tail: str = '') -> str:
        from memvane.wiki.card import api as card
        rev_lines = raw_revisions if raw_revisions is not None else card.dump_source_revisions(
            [self.project.revision(p) for p in sources]
        )
        rev_block = ('sourceRevisions:\n' + ''.join(f'  - {line}\n' for line in rev_lines)) if rev_lines else ''
        source_hash = hashlib.sha256(('|'.join(rev_lines) or title).encode('utf-8')).hexdigest()
        return (
            f'---\ntitle: "{title}"\nstatus: {status}\ncreatedBy: memvane\n'
            f'triggers: [post_tool_source]\n'
            f'{rev_block}---\n'
            f'<!-- qmd:auto:start id="main" sourceHash="{source_hash}" -->\n'
            f'# {title}\n\nFact from source.\n<!-- qmd:auto:end -->\n'
            f'{extra_tail}'
        )

    def test_configured_verify_cli_resolves_rowless_card_and_skips_skip_paths(self):
        note = self.project.write_note('docs/orphan.md', 'Orphan source.\n')
        skipped = self.project.write_note('private/secret.md', 'Secret source.\n')
        self.project.publish_card_text('concepts/orphan.md', self.machine_card_text('Orphan', [note]))
        self.project.publish_card_text('concepts/secret.md', self.machine_card_text('Secret', [skipped]))
        selected_route = ({'recallSettings': {'skipPaths': ['private/']}}, {})
        with self._with_verify_cli('codex'):
            counts = worker.reload_unreviewed_cards(self.root, self.config, selected_route=selected_route)
        self.assertEqual(counts['queued'], 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            jobs = store.queued_jobs('verify', states=('queued',))
        self.assertEqual([j['payload']['targetPath'] for j in jobs], ['.memvane/wiki/concepts/orphan.md'])
        self.assertEqual(jobs[0]['payload']['engine'], 'unknown')

    def test_supersession_preserves_generated_cards_as_refreshable_and_protects_human_edits(self):
        note = self.project.write_note('docs/spec.md', 'Spec v1.\n')
        card = self.project.publish_card_text('concepts/spec.md', self.machine_card_text('Spec', [note]))
        text = card.read_text(encoding='utf-8')
        self.project.write_note('docs/spec.md', 'Spec v2.\n')
        current = self.project.revision(self.root / 'docs/spec.md')
        same = lambda item: item.get('path') == 'docs/spec.md'  # noqa: E731
        # Generated cards without verifiedBodyHash stay REFRESHABLE (never auto-retired by supersession).
        self.assertEqual(supersession.citation(text, same, current), supersession.REFRESHABLE)
        # Human-edited generated card stays PROTECTED.
        self.assertEqual(supersession.citation(text + '\nManual note.\n', same, current), supersession.PROTECTED)

    def test_dropped_narrows_to_requeue_exhausted_durable_cap_and_non_verdict_recovery(self):
        # Dead claims without a provider entry close with a durable reason.
        card = self.compile_card('exhausted', 'Exhausted source.\n')
        dead_pid = 999_991
        with mock.patch.dict(os.environ, {'QMD_FORCE_DEAD_PIDS': str(dead_pid)}):
            for attempt in range(4):
                with pipeline.open_pipeline(self.root) as store:
                    store.recover_dead_claims('verify')
                    batch = store.claim_verify_batch(dead_pid, f'tok-{attempt}', budget=5)
                    self.assertEqual(len(batch['claimed']), 1)
            unused = FakeEngines({'verify': PASS}).install(self)
            verify.run(self.root, self.config, self.config['compile'])
        counts = worker.reload_unreviewed_cards(self.root, self.config)
        self.assertEqual((counts['halted'], counts['reviewed'], counts['queued']), (0, 1, 0))
        # Prune verify_jobs after 31 days: durable proof still prevents retry-cap reset!
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.prune_terminal(time.time_ns() + 31 * DAY_NS)['verifyJobs'], 1)
        counts_after = worker.reload_unreviewed_cards(self.root, self.config)
        self.assertEqual((counts_after['halted'], counts_after['reviewed'], counts_after['queued']), (0, 1, 0))
        idx = verify.verify_outcome_index(self.root)
        matched = verify.match_verify_outcome(
            idx, '.memvane/wiki/concepts/exhausted.md', self.card_sha('concepts/exhausted.md'),
            [self.project.revision(self.root / 'docs/exhausted.md')],
        )
        self.assertEqual((matched['jobState'], matched['jobReason'], matched['result']),
                         ('done', 'review_no_unreturned_entry', 'review_no_unreturned_entry'))
        self.assertEqual(unused.calls, [])
        self.assertTrue(card.exists())

        # 2. Non-verdict skip (source_folder_excluded) recovers automatically once skipPaths opens.
        from tests.support.install_builder import build_install
        skip_card = self.compile_card('reopen', 'Reopen source.\n')
        build_install(self, self.project, install_id='8' * 32)
        self.project.write_settings(skip_paths=['docs/'])
        excl_route = workspace.selected(self.root)
        self.assertEqual(excl_route[0]['recallSettings']['skipPaths'], ['docs/'])
        verify.run(self.root, self.config, self.config['compile'])
        c_excl = worker.reload_unreviewed_cards(self.root, self.config, selected_route=excl_route)
        self.assertEqual(c_excl['queued'], 0)
        self.project.write_settings(skip_paths=[])
        open_route = workspace.selected(self.root)
        self.assertEqual(open_route[0]['recallSettings']['skipPaths'], [])
        with self._with_verify_cli('codex'):
            c_open = worker.reload_unreviewed_cards(self.root, self.config, selected_route=open_route)
        self.assertEqual(c_open['queued'], 1)
        fake = FakeEngines({'verify': PASS}).install(self)
        with mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}) as wake:
            verify.run(self.root, self.config, self.config['compile'])
        self.assertEqual(len(fake.calls), 1)
        self.assertIn('status: verified', skip_card.read_text(encoding='utf-8'))
        wake.assert_called_once_with('laya-sync', str(self.root))

        # 3. Non-requeue_exhausted dropped row must NOT falsely terminate automatic flow.
        with mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}):
            other_card = self.compile_card('otherdrop', 'Other drop source.\n')
        with pipeline.open_pipeline(self.root) as store:
            open_jobs = [r for r in store.open_verify_jobs()
                         if r['payload']['targetPath'] == '.memvane/wiki/concepts/otherdrop.md']
            self.assertEqual(len(open_jobs), 1)
            store.drop_jobs('verify', [open_jobs[0]['jobId']], 'transient_non_verdict')
        c_other = worker.reload_unreviewed_cards(self.root, self.config)
        self.assertEqual((c_other['queued'], c_other['halted'], c_other['reviewed']), (1, 0, 1))
        self.assertTrue(other_card.exists())

    def test_selected_execution_revives_staged_dedup_pairs_without_lifecycle_request(self):
        with pipeline.open_pipeline(self.root) as store:
            store.enqueue_dedup_pair('concepts/a.md', 'concepts/b.md', 0.9,
                                     {'pageA': 'concepts/a.md', 'pageB': 'concepts/b.md', 'score': 0.9})
        self.assertTrue(selected_execution._has_pending_dedup(self.root))
        with mock.patch.object(selected_execution, '_review_existing_cards') as review_mock:
            ran, unreviewed = selected_execution._service_lifecycle(self.root, ({'projectRoot': str(self.root)}, {}))
        self.assertEqual((ran, unreviewed), (True, 0))
        review_mock.assert_called_once()
