"""Explicit manual re-verify / recompile of one card (``enqueue_manual_review`` / ``enqueue_manual_recompile``).

State table: ``memvane/wiki/verify/review_queue.py`` (manual requeue block). Every card and row
is written by a real writer: this release's compile writer (a ``review`` row and the generated
card) and the verifier driven by the fake host CLI (``done/kept`` and ``done/verified`` rows).
Paid calls are the fake CLI's call count; a rejection writes no row.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json

from memvane.wiki.compile import wiki_compile as writer
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.project import make_project
from tests.support.settings_fake import expanded

CLAIM = {'claim': 'c', 'supported': True, 'quote': 'q'}
PASS = {'verdict': 'pass', 'claims': [CLAIM], 'reasons': []}
INCONCLUSIVE = {'verdict': 'inconclusive', 'claims': [], 'reasons': ['paraphrase not quoted']}
FAIL = {'verdict': 'fail', 'claims': [{**CLAIM, 'supported': False}], 'reasons': ['contradicted']}
REL = '.memvane/wiki/concepts/alpha.md'


class ManualRequeue(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root.resolve()
        self.wiki = self.root / '.memvane/wiki'
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False}})
        self.source = self.project.write_note('docs/alpha.md', 'Alpha source.')
        self.compile_card('alpha')

    def compile_card(self, name, *, engine='claude'):
        revision = self.project.revision(self.project.root / f'docs/{name}.md')
        candidate = {'sources': [{k: revision[k] for k in ('kind', 'collection', 'path')}],
                     'sourceRevisions': [revision], 'summary': f'{name.title()} fact.', 'title': name.title(),
                     'targetPath': f'.memvane/wiki/concepts/{name}.md', 'engine': engine,
                     'trigger': 'post_tool_source'}
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = writer._compile_locked(self.root, self.config, self.config['compile'], self.wiki, candidate)
        self.assertEqual(code, 0, out.getvalue())

    # -- observation ---------------------------------------------------------------------------
    def verify_rows(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return [(r['state'], r['payload'].get('trigger')) for r in
                    store.queued_jobs('verify', states=('queued', 'claimed', 'done', 'dropped'))]

    def compile_rows(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return [(r['state'], r['payload']) for r in
                    store.queued_jobs('source', states=('queued', 'claimed', 'done', 'dropped'))]

    def fake(self, answer):
        return FakeEngines({'verify': answer}).install(self)

    def drain(self):
        verify.run(self.root, self.config, self.config['compile'])

    def card_text(self):
        return (self.root / REL).read_text(encoding='utf-8')

    def review(self, **kwargs):
        return verify.enqueue_manual_review(self.root, self.config, REL, **kwargs)

    # -- enqueue_manual_review -------------------------------------------------------------------
    def kept_then_manual_review(self, answer):
        fake = self.fake(answer)
        self.drain()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.verify_rows()[-1][0], 'done')
        self.assertIn('status: generated', self.card_text())
        result = self.review()
        self.assertEqual(result, {'status': 'queued', 'reason': None, 'targetPath': REL, 'engine': 'claude'})
        self.assertEqual(self.verify_rows()[-1], ('queued', 'manual_reverify'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            payload = store.queued_jobs('verify')[0]['payload']
        self.assertEqual((payload['kind'], payload['expectedTargetHash']),
                         ('review', hashlib.sha256(self.card_text().encode()).hexdigest()))
        again = self.fake(PASS)
        self.drain()
        self.assertEqual(len(again.calls), 1)
        self.assertIn('status: verified', self.card_text())

    def test_an_inconclusive_verdict_does_not_block_a_manual_review_and_one_call_is_paid(self):
        self.kept_then_manual_review(INCONCLUSIVE)

    def test_a_fail_verdict_does_not_block_a_manual_review_and_one_call_is_paid(self):
        self.kept_then_manual_review(FAIL)

    def test_a_ledger_that_says_verified_beside_a_generated_card_is_accepted(self):
        # Git checkout restored an older card: the ledger's last row is done/verified.
        self.drain_with(PASS)
        verified = self.card_text()
        self.assertIn('status: verified', verified)
        generated = verified.replace('status: verified', 'status: generated')
        for key in ('verifiedBy', 'verifiedAt', 'verifiedMode', 'verifiedBodyHash'):
            generated = '\n'.join(line for line in generated.split('\n') if not line.startswith(key + ':'))
        (self.root / REL).write_text(generated, encoding='utf-8')
        self.assertEqual(self.review()['status'], 'queued')
        self.assertEqual(self.verify_rows()[-1], ('queued', 'manual_reverify'))

    def drain_with(self, answer):
        fake = self.fake(answer)
        self.drain()
        return fake

    def test_rejections_write_nothing_and_name_the_reason(self):
        self.drain_with(INCONCLUSIVE)
        before = self.verify_rows()
        card = self.root / REL
        cases = []
        cases.append(('card_not_found', verify.enqueue_manual_review(
            self.root, self.config, '.memvane/wiki/concepts/missing.md')))
        cases.append(('card_not_found', verify.enqueue_manual_review(self.root, self.config, '../escape.md')))
        self.project.write_card('concepts/human.md', title='Human', body='Notes.\n', status='generated',
                                created_by='person')
        cases.append(('not_machine_generated', verify.enqueue_manual_review(
            self.root, self.config, '.memvane/wiki/concepts/human.md')))
        self.project.write_note('docs/alpha.md', 'Alpha source, edited after the card.')
        cases.append(('source_stale', self.review()))
        self.project.write_note('docs/alpha.md', 'Alpha source.')
        self.assertEqual(self.review()['status'], 'queued')
        cases.append(('already_queued', self.review()))
        for reason, result in cases:
            self.assertEqual((result['status'], result['reason']), ('rejected', reason), reason)
        self.assertEqual(self.verify_rows(), before + [('queued', 'manual_reverify')])
        self.assertTrue(card.exists())

    def test_a_verified_card_is_not_generated(self):
        self.drain_with(PASS)
        before = self.verify_rows()
        result = self.review()
        self.assertEqual((result['status'], result['reason']), ('rejected', 'not_generated'))
        self.assertEqual(self.verify_rows(), before)

    def test_an_unknown_engine_is_rejected_and_an_explicit_engine_is_used(self):
        self.project = make_project(self.home, git=False, dirname='unknown-engine')
        self.root, self.wiki = self.project.root.resolve(), self.project.wiki
        self.config = expanded(self.project, compile={'verify': {'enabled': False}})
        self.source = self.project.write_note('docs/alpha.md', 'Alpha source.')
        self.compile_card('alpha', engine='unknown')
        self.config = expanded(self.project)
        result = self.review()
        self.assertEqual((result['status'], result['reason']), ('rejected', 'engine_unknown'))
        self.assertEqual(self.verify_rows(), [])
        self.assertEqual(self.review(engine='nonexistent-cli')['reason'], 'engine_unknown')
        queued = self.review(engine='claude')
        self.assertEqual((queued['status'], queued['engine']), ('queued', 'claude'))

    def test_two_requests_queue_one_row(self):
        self.drain_with(INCONCLUSIVE)
        results = [self.review()['status'] for _ in range(3)]
        self.assertEqual(results, ['queued', 'rejected', 'rejected'])
        self.assertEqual(sum(1 for state, _ in self.verify_rows() if state == 'queued'), 1)

    def test_a_claimed_row_is_open_and_a_dropped_row_is_not(self):
        with pipeline.open_pipeline(self.root) as store:
            claimed = store.claim_verify_batch(4242, 'tok', budget=1)['claimed']
        self.assertEqual(len(claimed), 1)
        self.assertEqual(self.review()['reason'], 'already_queued')
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.drop_jobs('verify', [claimed[0]['jobId']], 'requeue_exhausted'), 1)
        self.assertEqual(self.review()['status'], 'queued')

    # -- enqueue_manual_recompile ----------------------------------------------------------------
    def test_recompile_queues_one_forced_compile_row_for_the_card_source(self):
        self.drain_with(INCONCLUSIVE)
        result = verify.enqueue_manual_recompile(self.root, self.config, REL)
        self.assertEqual((result['status'], result['targetPath']), ('queued', REL))
        rows = self.compile_rows()
        self.assertEqual([state for state, _ in rows], ['queued'])
        payload = rows[0][1]
        self.assertEqual((payload['trigger'], payload['forceRecompile'], payload['source']['path']),
                         ('manual_recompile', True, 'docs/alpha.md'))
        self.assertEqual(payload['contentRevision'], hashlib.sha256(b'Alpha source.').hexdigest())
        again = verify.enqueue_manual_recompile(self.root, self.config, REL)
        self.assertEqual((again['status'], again['reason']), ('rejected', 'already_queued'))
        self.assertEqual(len(self.compile_rows()), 1)

    def test_recompile_rejects_when_every_source_is_deleted_or_the_card_is_not_ours(self):
        self.source.unlink()
        gone = verify.enqueue_manual_recompile(self.root, self.config, REL)
        self.assertEqual((gone['status'], gone['reason']), ('rejected', 'source_deleted'))
        self.project.write_card('concepts/human.md', title='Human', body='Notes.\n', status='generated',
                                created_by='person')
        human = verify.enqueue_manual_recompile(self.root, self.config, '.memvane/wiki/concepts/human.md')
        self.assertEqual(human['reason'], 'not_machine_generated')
        missing = verify.enqueue_manual_recompile(self.root, self.config, '.memvane/wiki/concepts/none.md')
        self.assertEqual(missing['reason'], 'card_not_found')
        self.assertEqual(self.compile_rows(), [])

    def test_recompile_of_a_stale_source_is_the_purpose_and_queues(self):
        self.project.write_note('docs/alpha.md', 'Alpha source, edited.')
        result = verify.enqueue_manual_recompile(self.root, self.config, REL)
        self.assertEqual(result['status'], 'queued')
        self.assertEqual(self.compile_rows()[0][1]['contentRevision'],
                         hashlib.sha256(b'Alpha source, edited.').hexdigest())

    def test_manual_rows_are_json_round_trippable(self):
        self.drain_with(INCONCLUSIVE)
        self.review()
        verify.enqueue_manual_recompile(self.root, self.config, REL)
        json.dumps(self.compile_rows())

    def test_review_guards_verify_disabled_unknown_engine_and_noncanonical_rel(self):
        self.drain_with(INCONCLUSIVE)
        off = {**self.config, 'compile': {**self.config['compile'], 'verify': {'enabled': False}}}
        self.assertEqual(verify.enqueue_manual_review(self.root, off, REL)['reason'], 'verify_disabled')
        self.assertEqual(verify.enqueue_manual_review(self.root, self.config, './' + REL)['reason'], 'card_not_found')
        with pipeline.open_pipeline(self.root) as store:
            store.append_jobs('verify', [{'ts': '2026-07-04T00:00:00Z', 'kind': 'review',
                                          'targetPath': '.memvane/wiki/concepts/other.md',
                                          'engine': 'unknown'}])
        queued = self.review()
        self.assertEqual((queued['status'], queued['engine']), ('queued', 'claude'))

    def test_recompile_rejects_busy_route_and_prefers_stale_multisource_through_worker(self):
        from unittest import mock
        from memvane.wiki.compile import wiki_compile_worker as worker
        second = self.project.write_note('docs/beta.md', 'Beta v1.')
        rev_a = self.project.revision(self.source)
        rev_b = self.project.revision(second)
        candidate = {'sources': [{'kind': 'file', 'collection': r['collection'], 'path': r['path']} for r in (rev_a, rev_b)],
                     'sourceRevisions': [rev_a, rev_b], 'summary': 'Multi.', 'title': 'Multi',
                     'targetPath': '.memvane/wiki/concepts/multi.md', 'engine': 'claude',
                     'trigger': 'post_tool_source'}
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root), \
                contextlib.redirect_stdout(io.StringIO()):
            writer._compile_locked(self.root, self.config, self.config['compile'], self.wiki, candidate)
        self.project.write_note('docs/beta.md', 'Beta v2.')
        with mock.patch.object(workspace, 'selected', side_effect=RuntimeError('owner_busy')):
            busy = verify.enqueue_manual_recompile(self.root, self.config, '.memvane/wiki/concepts/multi.md')
            self.assertEqual((busy['status'], busy['reason']), ('rejected', 'route_unavailable'))
        queued = verify.enqueue_manual_recompile(self.root, self.config, '.memvane/wiki/concepts/multi.md')
        self.assertEqual(queued['status'], 'queued')
        row = self.compile_rows()[-1][1]
        self.assertEqual(row['source']['path'], 'docs/beta.md')
        fake = FakeEngines({'extract': {'action': 'noop'}}).install(self)
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            processed, preserve, _ = worker.process_job(self.root, self.config, self.config['compile'], row)
        self.assertTrue(processed)
        self.assertFalse(preserve)
        self.assertEqual(len(fake.calls), 1)

    def test_manual_actions_succeed_under_symlinked_ancestor_root(self):
        alias = self.home / 'alias'
        alias.symlink_to(self.root.parent)
        aliased_root = alias / self.root.name
        self.drain_with(INCONCLUSIVE)
        queued = verify.enqueue_manual_review(aliased_root, self.config, REL)
        self.assertEqual(queued['status'], 'queued')
        recompiled = verify.enqueue_manual_recompile(aliased_root, self.config, REL)
        self.assertEqual(recompiled['status'], 'queued')
