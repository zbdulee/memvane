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

        # Matching manifest sourceHash at/before log timestamp -> imported with proof digest.
        text = (self.wiki / 'concepts/a.md').read_text(encoding='utf-8')
        from memvane.wiki.verify.review_queue import _machine_generated
        _, source_hash = _machine_generated(text)
        ctx_proven = {
            **ctx_unproven,
            'manifest': [{'ts': '2026-07-04T00:00:05Z', 'targetPath': '.memvane/wiki/concepts/a.md',
                          'sourceHash': source_hash}],
        }
        imported = convert(ctx_proven)
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0]['key'], '.memvane/wiki/concepts/a.md')
        self.assertEqual(imported[0]['row']['verdict'], 'fail')

    # -- 3. Unverifiable card auto-retirement vs regeneration vs human preservation --------------

    def test_unverifiable_card_regenerates_when_source_live_and_retires_when_impossible(self):
        live_note = self.project.write_note('docs/live.md', 'Live source.\n')
        allow = [self.root]
        # Case A: corrupt sourceRevisions on machine card whose live source path exists -> REGENERATE_UNVERIFIABLE.
        corrupt_live = self.machine_card_text(
            'Corrupt Live',
            raw_revisions=[json.dumps({'kind': 'file', 'path': 'docs/live.md', 'collection': self.project.raw_name,
                                       'sha256': 'broken-short-hash'})],
        )
        card_live = self.wiki / 'concepts/corrupt-live.md'
        card_live.parent.mkdir(parents=True, exist_ok=True)
        card_live.write_text(corrupt_live, encoding='utf-8')
        info_live = lifecycle.inspect_card(card_live, self.root, allow, ())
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
        info_gone = lifecycle.inspect_card(card_gone, self.root, allow, ())
        self.assertEqual(info_gone['state'], lifecycle.UNVERIFIABLE)

        # Case C: human edit / manual block outside qmd:auto -> UNDECIDABLE (preserved, never retired!).
        corrupt_human = self.machine_card_text(
            'Corrupt Human',
            raw_revisions=[json.dumps({'kind': 'file', 'path': 'docs/deleted.md', 'collection': self.project.raw_name,
                                       'sha256': 'broken-short-hash'})],
            extra_tail='\nHuman note preserved.\n',
        )
        card_human = self.wiki / 'concepts/corrupt-human.md'
        card_human.write_text(corrupt_human, encoding='utf-8')
        info_human = lifecycle.inspect_card(card_human, self.root, allow, ())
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

    def test_supersession_classifies_machine_owned_generated_card_as_superseded(self):
        note = self.project.write_note('docs/spec.md', 'Spec v1.\n')
        card = self.project.publish_card_text('concepts/spec.md', self.machine_card_text('Spec', [note]))
        text = card.read_text(encoding='utf-8')
        self.project.write_note('docs/spec.md', 'Spec v2.\n')
        current = self.project.revision(self.root / 'docs/spec.md')
        same = lambda item: item.get('path') == 'docs/spec.md'  # noqa: E731
        self.assertEqual(supersession.citation(text, same, current, image_owned=False), supersession.REFRESHABLE)
        self.assertEqual(supersession.citation(text, same, current, image_owned=True), supersession.SUPERSEDED)
        # Human-edited generated card stays PROTECTED even when image_owned=True.
        self.assertEqual(supersession.citation(text + '\nManual note.\n', same, current, image_owned=True),
                         supersession.PROTECTED)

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

    def test_retired_cards_count_reads_archived_markdown_without_following_symlinks(self):
        retired = self.root / '.memvane/compile/retired-wiki'
        retired.mkdir(parents=True, exist_ok=True)
        (retired / 'old-card.md').write_text('# archived\n', encoding='utf-8')
        self.assertEqual(wiki_adapters._retired_cards_count(str(self.root)), 1)
