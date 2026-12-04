"""Automatic wiki maintenance, paid-call deduplication, unverifiable retirement, dedup revival, and UI status DTOs.

Every test here uses synthetic temporary fixtures and stub engines (zero live models, zero paid calls,
zero production paths).
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import time
from unittest import mock

from memvane.sync import product_sync_worker
from memvane.ui import wiki_adapters
from memvane.wiki.compile import selected_execution, supersession, wiki_compile as writer, wiki_compile_worker as worker
from memvane.wiki.dedup import wiki_dedup_review as dedup_review
from memvane.wiki.lifecycle import wiki_lifecycle as lifecycle
from memvane.wiki.pipeline import api as pipeline, migrate
from memvane.wiki.pipeline.types import DAY_NS, VERIFY_VERDICT_KIND
from memvane.wiki.verify import api as verify, verdict_proof
from memvane.wiki.workspace import api as workspace, lifecycle_requests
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

        # Proof-bound UI lookup matches alpha's revision even after verify_jobs retention,
        # and does NOT match if card bytes change (never links by path/status alone).
        idx = verify.verify_outcome_index(self.root)
        rev = [self.project.revision(note)]
        matched = verify.match_verify_outcome(idx, '.memvane/wiki/concepts/alpha.md', self.card_sha('concepts/alpha.md'), rev)
        self.assertEqual((matched['verdict'], matched['result']), ('fail', 'kept'))
        different_sha = hashlib.sha256(b'different card bytes').hexdigest()
        self.assertIsNone(verify.match_verify_outcome(idx, '.memvane/wiki/concepts/alpha.md', different_sha, rev))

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
        from memvane.wiki.verify import review_queue
        with mock.patch.object(review_queue, '_verify_cli', return_value='codex'):
            counts = worker.reload_unreviewed_cards(self.root, self.config, selected_route=selected_route)
        self.assertEqual(counts['queued'], 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            jobs = store.queued_jobs('verify', states=('queued',))
        self.assertEqual([j['payload']['targetPath'] for j in jobs], ['.memvane/wiki/concepts/orphan.md'])
        self.assertEqual(jobs[0]['payload']['engine'], 'unknown')

    # -- 2. 1.x same-second preservation & proof-bound verdict import ----------------------------

    def test_v1_same_second_unclaimed_queue_row_is_preserved(self):
        compile_dir = self.root / '.memvane/compile'
        compile_dir.mkdir(parents=True, exist_ok=True)
        ts = '2026-07-04T00:00:10Z'
        (compile_dir / 'verify-log.jsonl').write_text(
            json.dumps({'ts': ts, 'targetPath': '.memvane/wiki/concepts/a.md', 'result': 'inconclusive'}) + '\n',
            encoding='utf-8',
        )
        # Same-second unclaimed row in verify-queue.jsonl is preserved (only strictly newer settled drops it).
        (compile_dir / 'verify-queue.jsonl').write_text(
            json.dumps({'ts': ts, 'targetPath': '.memvane/wiki/concepts/a.md', 'engine': 'claude'}) + '\n',
            encoding='utf-8',
        )
        # Same-second row in .claimed.* IS considered settled by the same-second log entry.
        (compile_dir / 'verify-queue.jsonl.claimed.99.abcd').write_text(
            json.dumps({'ts': ts, 'targetPath': '.memvane/wiki/concepts/a.md', 'engine': 'claude'}) + '\n',
            encoding='utf-8',
        )
        rows = migrate.v1_review_rows(compile_dir)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['targetPath'], '.memvane/wiki/concepts/a.md')

    def test_v1_verdict_import_requires_revision_proof_and_never_matches_by_path_alone(self):
        note = self.project.write_note('docs/a.md', 'Version 2 source.\n')
        self.project.publish_card_text('concepts/a.md', self.machine_card_text('A', [note]))
        convert = verdict_proof.v1_verdicts(self.root, self.config)
        # Path-only log with NO matching claimed row and NO matching manifest sourceHash -> NOT imported.
        ctx_unproven = {
            'logs': [{'ts': '2026-07-04T00:00:10Z', 'targetPath': '.memvane/wiki/concepts/a.md',
                      'verdict': 'fail', 'result': 'kept', 'engine': 'claude'}],
            'claimed': [],
            'queued': [],
            'manifest': [{'ts': '2026-07-04T00:00:05Z', 'targetPath': '.memvane/wiki/concepts/a.md',
                          'sourceHash': '0' * 64}],
        }
        self.assertEqual(convert(ctx_unproven), [])

        # Matching manifest sourceHash alone (no cardSha256/jobKind/sourceRevisionsDigest)
        # preserves paid-possible history as legacy_history_unverified, never a confirmed verdict.
        card_bytes = (self.wiki / 'concepts/a.md').read_bytes()
        text = card_bytes.decode('utf-8')
        from memvane.wiki.verify.review_queue import _machine_generated
        revisions, source_hash = _machine_generated(text)
        ctx_ambiguous = {
            **ctx_unproven,
            'manifest': [{'ts': '2026-07-04T00:00:05Z', 'targetPath': '.memvane/wiki/concepts/a.md',
                          'sourceHash': source_hash}],
        }
        ambiguous = convert(ctx_ambiguous)
        self.assertEqual(len(ambiguous), 1)
        self.assertIsNone(ambiguous[0]['row']['verdict'])
        self.assertEqual(ambiguous[0]['row']['result'], 'legacy_history_unverified')
        self.assertEqual(ambiguous[0]['row']['origin'], 'v1_log_unproved')

        # Explicit jobKind='review' + full cardSha256 + canonical sourceRevisionsDigest -> confirmed verdict.
        card_sha = hashlib.sha256(card_bytes).hexdigest()
        rev_digest = verdict_proof.revisions_digest(revisions)
        ctx_proven = {
            **ctx_ambiguous,
            'logs': [{'ts': '2026-07-04T00:00:10Z', 'targetPath': '.memvane/wiki/concepts/a.md',
                      'verdict': 'fail', 'result': 'kept', 'engine': 'claude',
                      'jobKind': 'review', 'cardSha256': card_sha, 'sourceRevisionsDigest': rev_digest}],
        }
        imported = convert(ctx_proven)
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0]['key'], '.memvane/wiki/concepts/a.md')
        self.assertEqual(imported[0]['row']['verdict'], 'fail')
        self.assertEqual(imported[0]['row']['origin'], 'v1_log')

    # -- 3. Unverifiable card auto-retirement vs regeneration vs human preservation --------------

    def test_unverifiable_card_regenerates_when_source_live_and_retires_when_impossible(self):
        live_note = self.project.write_note('docs/live.md', 'Live source.\n')
        allow = [self.root]
        known = lifecycle.known_collections(self.config)
        # Case A: corrupt sourceRevisions on machine card whose live source path exists -> REGENERATE_UNVERIFIABLE.
        corrupt_live = self.machine_card_text(
            'Corrupt Live',
            raw_revisions=[json.dumps({'kind': 'file', 'path': 'docs/live.md', 'collection': self.project.raw_name,
                                       'sha256': 'broken-short-hash'})],
        )
        card_live = self.wiki / 'concepts/corrupt-live.md'
        card_live.parent.mkdir(parents=True, exist_ok=True)
        card_live.write_text(corrupt_live, encoding='utf-8')
        info_live = lifecycle.inspect_card(card_live, self.root, allow, known)
        self.assertEqual(info_live['state'], lifecycle.REGENERATE_UNVERIFIABLE)
        self.assertEqual([s[0]['path'] for s in info_live['present']], [live_note.relative_to(self.root).as_posix()])

        # Case B: corrupt sourceRevisions on machine card with NO live source -> UNVERIFIABLE.
        corrupt_gone = self.machine_card_text(
            'Corrupt Gone',
            raw_revisions=[json.dumps({'kind': 'file', 'path': 'docs/deleted.md', 'collection': self.project.raw_name,
                                       'sha256': 'broken-short-hash'})],
        )
        card_gone = self.wiki / 'concepts/corrupt-gone.md'
        card_gone.write_text(corrupt_gone, encoding='utf-8')
        info_gone = lifecycle.inspect_card(card_gone, self.root, allow, known)
        self.assertEqual(info_gone['state'], lifecycle.UNVERIFIABLE)

        # Case B2: format-only empty sourceRevisions or unparseable junk without proven missing backing source
        # stays UNDECIDABLE (never auto-retired on format alone).
        empty_rev = self.machine_card_text('Empty Rev', raw_revisions=[]).replace('---\n<!--', 'sourceRevisions: []\n---\n<!--')
        card_empty = self.wiki / 'concepts/empty-rev.md'
        card_empty.write_text(empty_rev, encoding='utf-8')
        self.assertEqual(lifecycle.inspect_card(card_empty, self.root, allow, known)['state'], lifecycle.UNDECIDABLE)

        junk_rev = self.machine_card_text('Junk Rev', raw_revisions=['not-a-mapping'])
        card_junk = self.wiki / 'concepts/junk-rev.md'
        card_junk.write_text(junk_rev, encoding='utf-8')
        self.assertEqual(lifecycle.inspect_card(card_junk, self.root, allow, known)['state'], lifecycle.UNDECIDABLE)

        # Case B3: syntactically declared skipPaths origin in broken revision is preserved (returns None).
        skip_trunc = self.machine_card_text('Skip Trunc', raw_revisions=['{kind: file, path: private/secret.md, sha256:'])
        card_skip = self.wiki / 'concepts/skip-trunc.md'
        card_skip.write_text(skip_trunc, encoding='utf-8')
        self.assertIsNone(lifecycle.inspect_card(card_skip, self.root, allow, known, skip_paths=('private/',)))

        # Case C: human edit / manual block outside qmd:auto -> UNDECIDABLE (preserved, never retired!).
        corrupt_human = self.machine_card_text(
            'Corrupt Human',
            raw_revisions=[json.dumps({'kind': 'file', 'path': 'docs/deleted.md', 'collection': self.project.raw_name,
                                       'sha256': 'broken-short-hash'})],
            extra_tail='\nHuman note preserved.\n',
        )
        card_human = self.wiki / 'concepts/corrupt-human.md'
        card_human.write_text(corrupt_human, encoding='utf-8')
        info_human = lifecycle.inspect_card(card_human, self.root, allow, known)
        self.assertEqual(info_human['state'], lifecycle.UNDECIDABLE)
        self.assertNotIn(info_human['state'], lifecycle.DELETING)

        # Case D: strict ownership hold when card_image_matches is False.
        infos = {'concepts/corrupt-gone.md': info_gone}
        lifecycle.hold_unproved_ownership(
            infos, self.wiki,
            image_matches=lambda _p, _t: True,
            strict_image_matches=lambda _p, _t: False,
        )
        self.assertEqual(infos['concepts/corrupt-gone.md']['state'], lifecycle.HELD)
        self.assertEqual(infos['concepts/corrupt-gone.md']['reason'], 'card_image_unproved')

        # Case E: guard_verdict counts UNVERIFIABLE in wouldDelete and unverifiableCards.
        verdict = lifecycle.guard_verdict({'concepts/corrupt-gone.md': infos['concepts/corrupt-gone.md']})
        self.assertEqual((verdict['wouldDelete'], verdict['unverifiableCards']), (1, 1))

    def test_real_main_route_s4_fail_close_preserves_excluded_mixed_human_worktree_and_retires_only_unrecoverable(self):
        from memvane.settings import api as qmd_config
        from memvane.wiki.lifecycle import wiki_source_retire
        from tests.support.install_builder import build_install

        proj = make_project(self.home, name='s4proj', dirname='s4proj', git=True, skip_paths=[])
        root = proj.root.resolve()
        wiki = root / '.memvane/wiki'
        cfg = qmd_config.load_project_config(str(root))
        compile_cfg = {**cfg['compile'], 'semanticDedup': {'enabled': False}}

        def compile_real(name: str, rel_sources: list[str], extra_spans: str = '') -> Path:
            revs = [proj.revision(proj.write_note(src, f'{src} body.\n')) for src in rel_sources]
            candidate = {
                'sources': [{k: r[k] for k in ('kind', 'collection', 'path')} for r in revs],
                'sourceRevisions': revs,
                'summary': f'{name} summary.',
                'title': name.title(),
                'targetPath': f'.memvane/wiki/concepts/{name}.md',
                'engine': 'claude',
                'trigger': 'post_tool_source',
            }
            with workspace.card_write_lock(root), workspace.mutation_lock(root), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                rc = writer._compile_locked(root, cfg, compile_cfg, wiki, candidate)
            self.assertEqual(rc, 0, out.getvalue())
            card = wiki / f'concepts/{name}.md'
            # Corrupt sourceRevisions sha256 while preserving genuine publish_card card_image ownership.
            old_bytes = card.read_bytes()
            old_text = old_bytes.decode('utf-8')
            corrupted = old_text
            for r in revs:
                corrupted = corrupted.replace(r['sha256'], 'broken-short-hash')
            if extra_spans:
                corrupted = corrupted.replace('\n---\n', f'\nsourceSpans:\n{extra_spans}\n---\n', 1)
            outcome = pipeline.publish_card(
                root, wiki, f'concepts/{name}.md', corrupted,
                expected_target_sha=hashlib.sha256(old_bytes).hexdigest(),
            )
            self.assertEqual(outcome.state, 'published')
            return card

        c_skip = compile_real('corrupt-skip', ['private/secret.md'])
        c_mixed = compile_real('corrupt-mixed', ['docs/live.md', 'private/secret.md'])
        span_line = '  - {path: "private/secret.md", startLine: 1, endLine: 1, sourceSha256: "' + 'a' * 64 + '", spanSha256: "' + 'b' * 64 + '"}'
        c_span = compile_real('corrupt-span', ['docs/gone-span.md'], extra_spans=span_line)
        c_live = compile_real('corrupt-live', ['docs/live.md'])
        c_gone = compile_real('corrupt-gone', ['docs/gone.md'])
        c_human = compile_real('corrupt-human', ['docs/gone-human.md'])
        c_human.write_text(c_human.read_text(encoding='utf-8') + '\nHuman edit preserved.\n', encoding='utf-8')
        # External source outside checkout root -> undecidable/preserved.
        c_ext = proj.publish_card_text(
            'concepts/corrupt-ext.md',
            self.machine_card_text(
                'Corrupt Ext',
                raw_revisions=[json.dumps({'kind': 'file', 'path': '../outside.md',
                                           'collection': proj.raw_name, 'sha256': 'broken'})],
            ),
        )
        proj.commit('initial cards and sources')
        # Delete backing sources in HEAD lineage (and private/secret.md) so only eligible unrecoverable card retires.
        for gone_rel in ('docs/gone.md', 'docs/gone-span.md', 'docs/gone-human.md', 'private/secret.md'):
            (root / gone_rel).unlink()
        proj.write_settings(skip_paths=['private/'])
        self.assertEqual(json.loads(proj.settings_path.read_text(encoding='utf-8'))['skipPaths'], ['private/'])
        proj.commit('delete sources and enable private skipPaths')
        wt = proj.linked_worktree('wt-s4', 'feature-s4')
        build_install(self, proj, install_id='7' * 32)
        self.assertEqual(workspace.selected(root)[0]['recallSettings']['skipPaths'], ['private/'])

        # Linked worktree must skip lifecycle completely.
        wt_res = lifecycle.run(str(wt.root))
        self.assertEqual((wt_res['route'], wt_res['retired']), ('worktree', 0))

        # Real main route with skipPaths=['private/'].
        with mock.patch.object(workspace, 'request_sync', return_value=True), \
                mock.patch.object(workspace, 'request_compile'):
            res = lifecycle.run(str(root))
        self.assertEqual(res['route'], 'selected')
        self.assertTrue(c_skip.exists(), 'corrupt skipPaths card must be preserved')
        self.assertTrue(c_mixed.exists(), 'corrupt mixed-source card with skipPaths must be preserved')
        self.assertTrue(c_span.exists(), 'corrupt card with excluded sourceSpans must be preserved')
        self.assertTrue(c_human.exists(), 'human-edited card must be preserved')
        self.assertTrue(c_ext.exists(), 'external-source card must be preserved')
        self.assertTrue(c_live.exists(), 'recoverable live-source card must stay and regenerate')
        self.assertGreaterEqual(res['enqueued'], 1)
        self.assertFalse(c_gone.exists(), 'unrecoverable non-excluded machine card should retire')
        self.assertEqual(res['retired'], 1)
        archived = list((root / '.memvane/compile/retired-wiki').rglob('*.md'))
        self.assertEqual(len(archived), 1)

        # Mid-flight skipPaths change race: mutate settings after selected() is captured -> fail closed!
        proj.write_settings(skip_paths=[])
        self.assertEqual(json.loads(proj.settings_path.read_text(encoding='utf-8'))['skipPaths'], [])
        proj.commit('temporarily remove skipPaths')
        bound_before = workspace.selected(root)
        self.assertEqual(bound_before[0]['recallSettings']['skipPaths'], [])
        # Re-add private/ mid-flight before retire_card runs under lock.
        proj.write_settings(skip_paths=['private/'])
        self.assertEqual(json.loads(proj.settings_path.read_text(encoding='utf-8'))['skipPaths'], ['private/'])
        with self.assertRaises(ValueError):
            wiki_source_retire.retire_card(
                root, wiki, bound_before, c_skip, c_skip.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
            )
        self.assertTrue(c_skip.exists())
        # Even if recheck is bypassed, live minimal settings mismatch under lock fails closed as 'blocked'.
        with mock.patch.object(workspace, 'recheck'):
            outcome = wiki_source_retire.retire_card(
                root, wiki, bound_before, c_skip, c_skip.read_text(encoding='utf-8'),
                'lifecycle:unverifiable_card', strict_ownership=True,
            )
        self.assertEqual(outcome, 'blocked')
        self.assertTrue(c_skip.exists())

        # Corrupt JSON / invalid schema / deleted settings race: Layer 1 (recheck) and Layer 2 (lock) both fail closed.
        for label, mutate in (
            ('corrupt_json', lambda p: p.write_text('{not valid json', encoding='utf-8')),
            ('invalid_skip_type', lambda p: p.write_text('{"name":"s4proj","skipPaths":"private/"}', encoding='utf-8')),
            ('missing_settings', lambda p: p.unlink()),
        ):
            with self.subTest(race=label):
                mutate(proj.settings_path)
                with self.assertRaises(ValueError):
                    wiki_source_retire.retire_card(
                        root, wiki, bound_before, c_skip, c_skip.read_text(encoding='utf-8'),
                        'lifecycle:unverifiable_card', strict_ownership=True,
                    )
                self.assertTrue(c_skip.exists())
                with mock.patch.object(workspace, 'recheck'):
                    outcome = wiki_source_retire.retire_card(
                        root, wiki, bound_before, c_skip, c_skip.read_text(encoding='utf-8'),
                        'lifecycle:unverifiable_card', strict_ownership=True,
                    )
                self.assertEqual(outcome, 'blocked')
                self.assertTrue(c_skip.exists())

        # Restoring valid minimal settings preserves relative-checkout agreement and normal single retirement.
        proj.write_settings(skip_paths=['private/'])
        bound_valid = workspace.selected(root)
        self.assertEqual(bound_valid[0]['recallSettings']['skipPaths'], ['private/'])
        rel_root = Path(os.path.relpath(root, os.getcwd()))
        self.assertEqual(wiki_source_retire._effective_skip_paths(rel_root, bound_valid), ('private/',))
        self.assertEqual(wiki_source_retire._effective_skip_paths(root, None), ('private/',))
        legacy_dir = self.tmp / 'legacy-retire-settings'
        (legacy_dir / '.memvane').mkdir(parents=True)
        self.assertEqual(wiki_source_retire._effective_skip_paths(legacy_dir, None), ())
        (legacy_dir / '.memvane/settings.json').write_text('{"collections": ["raw"]}\n', encoding='utf-8')
        self.assertEqual(wiki_source_retire._effective_skip_paths(legacy_dir, None), ())
        (legacy_dir / '.memvane/settings.json').write_text('{corrupt', encoding='utf-8')
        self.assertIsNone(wiki_source_retire._effective_skip_paths(legacy_dir, None))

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
        from memvane.wiki.pipeline import review_reload as rr
        from memvane.wiki.verify import review_queue

        # 1. Exact narrowing of _is_terminal_verdict_row and _is_halted_retry_row.
        self.assertFalse(rr._is_terminal_verdict_row('dropped', 'requeue_exhausted'))
        self.assertFalse(rr._is_terminal_verdict_row('dropped', 'other_reason'))
        self.assertFalse(rr._is_terminal_verdict_row('dropped', None))
        self.assertFalse(rr._is_terminal_verdict_row('done', 'source_folder_excluded'))
        self.assertTrue(rr._is_terminal_verdict_row('done', 'kept'))
        self.assertTrue(rr._is_halted_retry_row('dropped', 'requeue_exhausted'))
        self.assertFalse(rr._is_halted_retry_row('dropped', 'other_reason'))
        self.assertFalse(rr._is_halted_retry_row('dropped', None))

        # 2. Real dead-claim exhaustion -> dropped/requeue_exhausted + durable cap proof across 31d retention.
        card = self.compile_card('exhausted', 'Exhausted source.\n')
        dead_pid = 999_991
        with mock.patch.dict(os.environ, {'QMD_FORCE_DEAD_PIDS': str(dead_pid)}):
            for attempt in range(4):
                with pipeline.open_pipeline(self.root) as store:
                    store.recover_dead_claims('verify')
                    batch = store.claim_verify_batch(dead_pid, f'tok-{attempt}', budget=5)
                    self.assertEqual(len(batch['claimed']), 1)
            FakeEngines({'verify': PASS}).install(self)
            verify.run(self.root, self.config, self.config['compile'])
        counts = worker.reload_unreviewed_cards(self.root, self.config)
        self.assertEqual((counts['halted'], counts['reviewed'], counts['queued']), (1, 0, 0))
        # Prune verify_jobs after 31 days: durable proof still prevents retry-cap reset!
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.prune_terminal(time.time_ns() + 31 * DAY_NS)['verifyJobs'], 1)
        counts_after = worker.reload_unreviewed_cards(self.root, self.config)
        self.assertEqual((counts_after['halted'], counts_after['reviewed'], counts_after['queued']), (1, 0, 0))
        idx = verify.verify_outcome_index(self.root)
        matched = verify.match_verify_outcome(
            idx, '.memvane/wiki/concepts/exhausted.md', self.card_sha('concepts/exhausted.md'),
            [self.project.revision(self.root / 'docs/exhausted.md')],
        )
        self.assertEqual((matched['jobState'], matched['jobReason'], matched['result']),
                         ('dropped', 'requeue_exhausted', 'requeue_exhausted'))
        self.assertTrue(card.exists())

        # 3. Non-verdict skip (source_folder_excluded) recovers automatically once skipPaths opens.
        from tests.support.install_builder import build_install
        skip_card = self.compile_card('reopen', 'Reopen source.\n')
        build_install(self, self.project, install_id='8' * 32)
        self.project.write_settings(skip_paths=['docs/'])
        excl_route = workspace.selected(self.root)
        self.assertEqual(excl_route[0]['recallSettings']['skipPaths'], ['docs/'])
        verify.run(self.root, self.config, self.config['compile'])
        # While excluded, reload skips it.
        c_excl = worker.reload_unreviewed_cards(self.root, self.config, selected_route=excl_route)
        self.assertEqual(c_excl['queued'], 0)
        # Once skipPaths removes 'docs/', source_folder_excluded does NOT falsely mark it complete!
        self.project.write_settings(skip_paths=[])
        open_route = workspace.selected(self.root)
        self.assertEqual(open_route[0]['recallSettings']['skipPaths'], [])
        with mock.patch.object(review_queue, '_verify_cli', return_value='codex'):
            c_open = worker.reload_unreviewed_cards(self.root, self.config, selected_route=open_route)
        self.assertEqual(c_open['queued'], 1)
        fake = FakeEngines({'verify': PASS}).install(self)
        with mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}) as wake:
            verify.run(self.root, self.config, self.config['compile'])
        self.assertEqual(len(fake.calls), 1)
        self.assertIn('status: verified', skip_card.read_text(encoding='utf-8'))
        wake.assert_called_once_with('laya-sync', str(self.root))

        # 4. Non-requeue_exhausted dropped row must NOT falsely terminate automatic flow.
        with mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}):
            other_card = self.compile_card('otherdrop', 'Other drop source.\n')
        with pipeline.open_pipeline(self.root) as store:
            open_jobs = [r for r in store.open_verify_jobs()
                         if r['payload']['targetPath'] == '.memvane/wiki/concepts/otherdrop.md']
            self.assertEqual(len(open_jobs), 1)
            store.drop_jobs('verify', [open_jobs[0]['jobId']], 'transient_non_verdict')
        c_other = worker.reload_unreviewed_cards(self.root, self.config)
        self.assertEqual((c_other['queued'], c_other['halted'], c_other['reviewed']), (1, 1, 0))
        self.assertTrue(other_card.exists())

    # -- 4. Dedup revival, coalesced delay wake, multi-CLI cooling fallback, sync wake ----------

    def test_coalesced_lifecycle_request_with_delay_still_offers_compile_wake(self):
        decision = {'state': 'candidate', 'projectRoot': str(self.root), 'collections': [{'role': 'wiki'}]}
        with mock.patch.object(lifecycle_requests, 'record', return_value='coalesced'), \
                mock.patch('memvane.runtime.api.request', return_value={'status': 'queued'}) as req:
            out = lifecycle_requests.request(decision, 'session_start', delay=30)
        self.assertEqual(out, 'coalesced')
        req.assert_called_once()
        self.assertEqual(req.call_args.kwargs.get('delay'), 30)

    def test_dedup_judge_falls_through_cooling_cli_and_returns_transient_when_all_cool(self):
        calls = []

        def fake_judge(root, cfg, page_a, page_b, cli):
            calls.append(cli)
            if cli == 'claude':
                return None, {'outcome': 'deferred', 'reason': 'engines_cooling'}
            return 'distinct', {'outcome': 'ok', 'reason': 'distinct'}

        with mock.patch.object(dedup_review.judge, 'judge_pair', side_effect=fake_judge):
            verdict, info = dedup_review.judge_with_cli(
                self.root, {}, [{'path': 'a', 'content': 'x'}, {'path': 'b', 'content': 'y'}],
                ['claude', 'codex'], time.monotonic() + 30,
            )
        self.assertEqual(calls, ['claude', 'codex'])
        self.assertEqual((verdict, info['outcome']), ('distinct', 'ok'))

        with mock.patch.object(dedup_review.judge, 'judge_pair',
                               return_value=(None, {'outcome': 'deferred', 'reason': 'engines_cooling'})):
            verdict2, info2 = dedup_review.judge_with_cli(
                self.root, {}, [{'path': 'a', 'content': 'x'}, {'path': 'b', 'content': 'y'}],
                ['claude'], time.monotonic() + 30,
            )
        self.assertIsNone(verdict2)
        self.assertEqual((info2['outcome'], info2['reason']), (dedup_review.judge.OUTCOME_TRANSIENT, 'engines_cooling'))

    def test_selected_execution_revives_staged_dedup_pairs_without_lifecycle_request(self):
        with pipeline.open_pipeline(self.root) as store:
            store.enqueue_dedup_pair('concepts/a.md', 'concepts/b.md', 0.9,
                                     {'pageA': 'concepts/a.md', 'pageB': 'concepts/b.md', 'score': 0.9})
        self.assertTrue(selected_execution._has_pending_dedup(self.root))
        with mock.patch.object(selected_execution, '_review_existing_cards') as review_mock:
            ran, unreviewed = selected_execution._service_lifecycle(self.root, ({'projectRoot': str(self.root)}, {}))
        self.assertEqual((ran, unreviewed), (True, 0))
        review_mock.assert_called_once()

    def test_sync_detects_open_wiki_work_including_v1_migration_and_dedup(self):
        self.assertFalse(product_sync_worker._has_open_wiki_work(self.root))
        with mock.patch.dict(os.environ, {'QMD_SYNC_STATE_DIR': str(self.tmp / 'sync-lc-state')}):
            self.assertEqual(lifecycle_requests.record(self.root, 'session_start'), 'recorded')
            self.assertTrue(product_sync_worker._has_open_wiki_work(self.root))
            claimed = lifecycle_requests.claim(self.root)
            self.assertTrue(product_sync_worker._has_open_wiki_work(self.root))
            lifecycle_requests.ack(self.root, claimed)
            self.assertFalse(product_sync_worker._has_open_wiki_work(self.root))
        with pipeline.open_pipeline(self.root) as store:
            store.enqueue_dedup_pair('concepts/a.md', 'concepts/b.md', 0.9,
                                     {'pageA': 'concepts/a.md', 'pageB': 'concepts/b.md', 'score': 0.9})
        self.assertTrue(product_sync_worker._has_open_wiki_work(self.root))

        # Retention prunes verify_verdict only when the card file is proven absent.
        self.compile_card('gamma', 'Gamma.\n')
        verdict_proof.record_terminal_verdict(
            self.root, '.memvane/wiki/concepts/gamma.md', self.card_sha('concepts/gamma.md'),
            [self.project.revision(self.root / 'docs/gamma.md')],
            verdict='fail', result='kept',
        )
        with pipeline.open_pipeline(self.root) as store:
            self.assertIn('.memvane/wiki/concepts/gamma.md', store.suppression_rows(VERIFY_VERDICT_KIND))
        from memvane.wiki.pipeline.retention import source_gone
        self.assertFalse(source_gone(VERIFY_VERDICT_KIND, '.memvane/wiki/concepts/gamma.md',
                                     wiki_root=self.wiki, source_roots=(self.root,)))
        (self.wiki / 'concepts/gamma.md').unlink()
        self.assertTrue(source_gone(VERIFY_VERDICT_KIND, '.memvane/wiki/concepts/gamma.md',
                                    wiki_root=self.wiki, source_roots=(self.root,)))

    def test_retired_cards_count_separates_completed_retirements_from_unconfirmed_archives(self):
        retired = self.root / '.memvane/compile/retired-wiki'
        retired.mkdir(parents=True, exist_ok=True)
        # Orphan archive .md without completion receipt or valid sidecar proof is unconfirmed, not retiredCount.
        (retired / 'old-card.md').write_text('# archived\n', encoding='utf-8')
        outside = self.tmp / 'outside-retired.md'
        outside.write_text('# outside\n', encoding='utf-8')
        os.symlink(outside, retired / 'symlink.md')
        self.assertEqual(wiki_adapters._retired_cards_count(str(self.root)), 0)
        counts = wiki_adapters._retirement_counts(str(self.root))
        self.assertEqual(counts, {'retiredCount': 0, 'retiredArchiveCount': 1, 'retiredUnconfirmedCount': 1})
        # A hash-verified legacy archive pair without a confirmed receipt stays in retiredUnconfirmedCount
        # (active-card absence alone never promotes an archive copy to retiredCount).
        rel = '.memvane/wiki/concepts/legacy-gone.md'
        body = '# legacy retired\n'
        proof = 'legacy-proof'
        digest = hashlib.sha256((rel + '\0' + proof + '\0' + body).encode()).hexdigest()
        (retired / f'{digest}.md').write_text(body, encoding='utf-8')
        (retired / f'{digest}.json').write_text(
            json.dumps({'path': rel, 'proofHash': proof}, sort_keys=True), encoding='utf-8')
        self.assertEqual(wiki_adapters._retired_cards_count(str(self.root)), 0)
        counts_unconfirmed = wiki_adapters._retirement_counts(str(self.root))
        self.assertEqual(counts_unconfirmed, {'retiredCount': 0, 'retiredArchiveCount': 2, 'retiredUnconfirmedCount': 2})
        # Once a confirmed completion receipt exists in the ledger, it counts as retiredCount=1.
        from memvane.wiki.lifecycle import prune_unlink
        self.assertTrue(prune_unlink._confirm_retire_receipt(self.root, {
            'targetPath': rel, 'tempName': '.retire-' + 'a' * 32 + '.tmp',
            'cardSha': hashlib.sha256(body.encode()).hexdigest(), 'archiveDigest': digest,
            'proofHash': proof, 'reason': 'source_deleted',
        }))
        self.assertEqual(wiki_adapters._retired_cards_count(str(self.root)), 1)
        counts_after = wiki_adapters._retirement_counts(str(self.root))
        self.assertEqual(counts_after, {'retiredCount': 1, 'retiredArchiveCount': 2, 'retiredUnconfirmedCount': 1})
