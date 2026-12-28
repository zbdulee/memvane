"""A compile attempt that ends without a card is not repeated on every worker pass.

A PostToolUse edit records a refresh event that only a card proving the
edited revision resolves. Four endings leave the event unresolved for good:
the writer keeps a card it does not own (merge-needed), the verifier
suppressed that exact content, the source is gone, the extractor returns no
candidate. Each used to be recovered and paid for again on every pass while
the selected execution reported ``compile_progress`` and the wake came back in
30 seconds without counting.

Selected fixture project, a fake extractor and a fake writer answer; every
assertion is a count of extractor calls, audit rows, queue rows or events.
"""
import argparse
from contextlib import redirect_stdout
from contextvars import copy_context
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

from memvane.wiki.card import api as wiki_freshness
from memvane.wiki.compile import refresh_settlement
from memvane.wiki.compile import backfill_work
from memvane.wiki.compile import job_extraction
from memvane.wiki.compile import selected_execution as execution
from memvane.wiki.compile import wiki_compile as card_writer
from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.compile.tests.release_tags import archived_tag
from memvane.wiki.engines import api as engines
from memvane.wiki.engines.api import run_extractor as real_extractor
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.queue_files import pending_text, replace_queue
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.settings_fake import expanded, use_config

SOURCE = 'docs/canoe-route.md'
PASSES = 4


def quota_result(root, evidence):
    proc = SimpleNamespace(returncode=1, stdout=json.dumps({'_providerLimit': evidence}), stderr='')
    with patch('memvane.runtime.api.provider_run', return_value=proc):
        return real_extractor(engines.builtin_adapter_argv('claude'), {'engine': 'claude'}, 1, root)


def _settled(root):
    from memvane.wiki.pipeline import api as pipeline
    if not pipeline.pipeline_db_path(root).exists():
        return {}
    with pipeline.open_pipeline(root, readonly=True) as store:
        return store.settled_refreshes()


def _event_ids(root):
    from memvane.wiki.pipeline import api as pipeline
    if not pipeline.pipeline_db_path(root).exists():
        return []
    with pipeline.open_pipeline(root, readonly=True) as store:
        return [(row['event_id'], row['source_path']) for row in store.refresh_rows()]


def _age_settlements(root, seconds):
    import sqlite3
    import time
    from memvane.wiki.pipeline.types import DB_NAME
    with sqlite3.connect(str(root / '.memvane/compile' / DB_NAME)) as db:
        db.execute("UPDATE refresh_events SET settled_at = ? WHERE state = 'settled'", (time.time() - seconds,))


def measure_oversized_fixture(card, _tokenizer=None, *, failure_fields=False):
    oversized = 'Oversized original' in card
    result = {'size': 701 if oversized else 100, 'budget': 700, 'method': 'fixture',
              'fits': not oversized, 'reason': 'over_budget' if oversized else None}
    return (result, {}) if failure_fields else result


class CompileLoop(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home)
        self.project.write_note(SOURCE, 'Synthetic source for the compile loop.\n')
        self.project.git('add', '--', '.memvane/settings.json', 'docs')
        self.project.git('commit', '-qm', 'fixture')
        build_install(self, self.project)
        self.config = expanded(self.project, compile={
            'budget': {'extractorPerRun': 10},
            'extractor': {'builtins': ['claude']}, 'verify': {'enabled': False},
            'semanticDedup': {'enabled': False}})
        use_config(self, self.project, self.config)
        self.root = self.project.root
        self.bound = workspace.selected(self.root)
        self.compile_dir = self.root / '.memvane/compile'
        self.compile_dir.mkdir(parents=True, exist_ok=True)
        self.queue = self.compile_dir / 'source-queue.jsonl'
        self.verify_queue = self.compile_dir / 'verify-queue.jsonl'
        self.calls = []
        self.answer = {'candidates': []}
        self.writer = None

    # -- driving --------------------------------------------------------------------
    def edit(self, text=None):
        """What a PostToolUse edit leaves: new bytes (optional) and one refresh event."""
        if text is not None:
            (self.root / SOURCE).write_text(text, encoding='utf-8')
        event = wiki_freshness.record_pending_refresh(self.root, SOURCE, 'claude')
        self.assertIsNotNone(event)
        return event

    def extract(self, argv, payload, timeout, root):
        self.calls.append(payload['source']['path'])
        return json.loads(json.dumps(self.answer)), None, 0

    def observe_dedup_judges(self, pairs=1, *, generation=None):
        self.config['compile']['semanticDedup']['enabled'] = True
        self.config['compile']['budget']['dedupPairsPerCompile'] = pairs
        hits = [(self.project.write_note(f'.memvane/wiki/concepts/neighbor-{index}.md',
                                         f'# Neighbor {index}\nUnrelated decisions.\n'), .8)
                for index in range(pairs)]
        judged = []
        generation = generation or self.extract

        def invoke(argv, payload, timeout, root):
            if payload.get('task') == 'dedup':
                judged.append(payload['pageA']['path'])
                return {'verdict': 'distinct', 'reason': 'different decisions'}, None, 0
            return generation(argv, payload, timeout, root)

        for patcher in (patch.object(self, 'extract', invoke),
                        patch.object(card_writer, 'query_wiki_candidates', return_value=hits)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return judged

    def _prepare_released_card_without_quotes(self, *, quotes=(), title='Canoe'):
        self.config['compile']['verify']['enabled'] = True
        revision = self.project.revision(self.root / SOURCE)
        target = f'.memvane/wiki/concepts/{title.lower()}.md'
        sources = [{'kind': 'file', 'path': SOURCE, 'collection': revision['collection']}]
        candidate = {'title': title, 'sources': sources, 'sourceRevisions': [revision]}
        summary = 'Previous synthetic route.'
        image = card_writer.markdown_page(candidate, summary, 'generated', [], 'abcd1234abcd1234')
        job = {'targetPath': target, 'expectedTargetHash': hashlib.sha256(image.encode()).hexdigest(),
               'sourceHash': 'abcd1234abcd1234', 'sourceRevisions': [revision], 'kind': 'review',
               'sources': sources, 'engine': 'claude', 'ts': '2026-07-04T00:00:00Z'}
        manifest = {'targetPath': target, 'sourceHash': job['sourceHash'], 'action': 'created', 'status': 'generated'}
        repo = Path(__file__).resolve().parents[5]
        bundle = archived_tag(repo, self.tmp, 'v1.1.16')
        result = subprocess.run([sys.executable, '-B', '-c', '''
import json
import sys
from pathlib import Path
from unittest.mock import patch
from memvane.wiki.engines import api as engines
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace

root, config, job, image, manifest, route, quotes = json.load(sys.stdin)
root = Path(root)
assert Path(verify.__file__).is_relative_to(Path.cwd())
with workspace.card_write_lock(root), workspace.mutation_lock(root):
    assert verify.publish_first_card(root, root / '.memvane/wiki', job, image.encode(), review=True, manifest=manifest)
inconclusive = {'verdict': 'inconclusive', 'claims': quotes, 'reasons': ['insufficient_evidence']}
with patch.object(workspace, 'selected', return_value=route), patch.object(workspace, 'recheck'), \
        patch.object(engines, 'run_extractor', return_value=(inconclusive, None, 0)) as paid:
    assert verify.run(root, config, config['compile'])['processed'] == 1
    assert paid.call_count == 1
'''], input=json.dumps([str(self.root), self.config, job, image, manifest, self.bound, quotes]), cwd=bundle,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return target

    def _queue_regeneration_after_a_released_review_without_quotes(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target = self._prepare_released_card_without_quotes()
        with patch.object(engines, 'run_extractor') as fake:
            verify.run(self.root, self.config, self.config['compile'])
            fake.assert_not_called()
        plan = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((plan['eligible'], plan['regenerationExtractMax'], plan['regenerationFirstReviewMax']),
                         (0, 1, 1))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            source_job, = store.queued_jobs('source')
            self.assertEqual(source_job['payload']['source']['path'], SOURCE)
        return target, source_job['jobId']

    def _run_regeneration_identity_candidates(self, names, *, accepted):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target, _ = self._queue_regeneration_after_a_released_review_without_quotes()
        visible = self.root / target
        before = visible.read_bytes()
        self.answer = {'candidates': [{'title': name, 'summary': f'Body for {name}.',
                                       'aliases': ['Canoe'] if name == 'Canoe alternate' else []}
                                      for name in names]}
        # A model's explicit path is not a substitute for card identity.
        self.answer['candidates'][0]['targetPath'] = target
        self.writer = self.real_writer
        with patch.object(engines, 'run_extractor', return_value=({'verdict': 'pass', 'claims': [
                {'claim': 'fixture', 'sourcePath': SOURCE, 'supported': True, 'quote': 'Synthetic source'},
        ]}, None, 0)) as review:
            for _ in range(2):
                self.assertEqual(self.worker_pass()['remaining'], 0)
                verify.run(self.root, self.config, self.config['compile'])
            self.assertEqual(review.call_count, int(accepted))
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((len(store.generation_records()), store.open_verify_jobs()), (1 + int(accepted), []))
        if accepted:
            self.assertEqual((receipt['state'], receipt['reason']), ('regenerated', 'regenerated'))
            self.assertIn('Body for Canoe.', visible.read_text(encoding='utf-8'))
            self.assertIn('status: verified', visible.read_text(encoding='utf-8'))
        else:
            self.assertEqual((receipt['state'], receipt['reason']),
                             ('regeneration_stopped', 'regeneration_candidate_rejected'))
            self.assertEqual(visible.read_bytes(), before)
        self.assertEqual(list(visible.parent.glob('*.md')), [visible])

    def test_regeneration_selects_the_identity_match_after_an_unrelated_candidate(self):
        self._run_regeneration_identity_candidates(('Unrelated Kayak', 'Canoe'), accepted=True)

    def test_regeneration_rejects_no_identity_match_even_with_an_explicit_path(self):
        self._run_regeneration_identity_candidates(('Unrelated Kayak',), accepted=False)

    def test_regeneration_rejects_two_matching_candidates_instead_of_choosing_one(self):
        self._run_regeneration_identity_candidates(('Canoe', 'Canoe alternate'), accepted=False)

    def test_regenerated_first_review_leaves_transport_retry_available_to_followup(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target, _ = self._queue_regeneration_after_a_released_review_without_quotes()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Regenerated synthetic route.'}]}
        self.writer = self.real_writer
        self.worker_pass()
        calls = []

        def provider(_argv, *, input, **_kwargs):
            request = json.loads(input)
            calls.append(request['card']['path'])
            if len(calls) == 2:
                raise subprocess.TimeoutExpired('verifier fixture', 1)
            response = {'verdict': 'inconclusive' if len(calls) == 1 else 'pass', 'claims': [
                {'claim': 'fixture', 'supported': True, 'sourcePath': SOURCE, 'quote': 'Synthetic source'},
            ]}
            response['_qmd'] = {'verifyInvocation': engines.planned_verify_invocation(request['engine'], request)}
            return SimpleNamespace(returncode=0, stdout=json.dumps(response), stderr='')

        now = time.time()
        with patch('memvane.runtime.api.provider_run', side_effect=provider), \
                patch.object(time, 'time', return_value=now) as clock:
            verify.run(self.root, self.config, self.config['compile'])
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                followup, = store.open_verify_jobs()
            self.assertNotIn('_regenerationReview', followup['payload'])
            verify.run(self.root, self.config, self.config['compile'])
            clock.return_value = now + 29
            verify.run(self.root, self.config, self.config['compile'])
            self.assertEqual(calls, [target, target])
            clock.return_value = now + 30
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
        self.assertEqual((calls, self.calls), ([target] * 3, [SOURCE]))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.verify_job(followup['jobId'])['reason'], 'verified')
            self.assertEqual(store.open_verify_jobs(), [])
        self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))

    def test_exhausted_regeneration_source_closes_its_receipt_without_a_paid_call(self):
        from memvane.wiki.pipeline import api as pipeline

        target, job_id = self._queue_regeneration_after_a_released_review_without_quotes()
        with pipeline.open_pipeline(self.root) as store:
            for attempt in range(4):
                # The normal claimer writes each claim. Its owner then disappears.
                row, = store.claim_compile_jobs(1, 2**31 - 1, f'gone-{attempt}')
                self.assertEqual(row['job_id'], job_id)
                if attempt < 3:
                    self.assertEqual(store.recover_dead_claims('source', is_alive=lambda _pid: False)['requeued'], 1)
        self.assertEqual(self.worker_pass()['remaining'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((receipt['state'], receipt['reason']), ('regeneration_stopped', 'regeneration_source_exhausted'))
            self.assertEqual((len(store.generation_records()), store.open_verify_jobs()), (1, []))
        self.assertEqual(self.calls, [])

    def _assert_regeneration_plan_waits_for_transient_card_io(self, *, repeated):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target = self._prepare_released_card_without_quotes()
        visible = self.root / target
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_type = type(store)
        publish = store_type.publish_recheck_plan
        resolve = Path.resolve
        failures = []
        published = False

        def after_publication(store, *args, **kwargs):
            nonlocal published
            result = publish(store, *args, **kwargs)
            published = bool(result)
            return result

        def stat_path(path, *args, **kwargs):
            if path == visible and published and len(failures) < (2 if repeated else 1):
                failures.append(path)
                raise OSError(5, 'fixture lost temporary card access')
            return resolve(path, *args, **kwargs)

        with patch.object(engines, 'run_extractor') as paid, patch.object(Path, 'resolve', stat_path), \
                patch.object(store_type, 'publish_recheck_plan', after_publication):
            first = verify.run(self.root, self.config, self.config['compile'])
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                receipt = store.get_suppression('verify_recheck', target)['payload']
                self.assertEqual((receipt['state'], store.queued_jobs('source')), ('plan_regenerate', []))
            self.assertGreater(first['remaining'], 0)
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt = store.get_suppression('verify_recheck', target)['payload']
            if repeated:
                self.assertEqual((receipt['state'], receipt['reason'], store.queued_jobs('source')),
                                 ('stopped', 'plan_input_unavailable', []))
            else:
                queued, = store.queued_jobs('source')
                self.assertEqual((receipt['state'], receipt['sourceJobId']), ('regenerating', queued['jobId']))
        self.assertEqual((len(failures), self.calls), (2 if repeated else 1, []))

    def test_published_regeneration_member_retries_one_transient_io_failure(self):
        self._assert_regeneration_plan_waits_for_transient_card_io(repeated=False)

    def test_published_regeneration_member_closes_after_repeated_io_failure(self):
        self._assert_regeneration_plan_waits_for_transient_card_io(repeated=True)

    def test_regeneration_joins_exact_source_revision_and_recognizes_its_pending_review(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target = self._prepare_released_card_without_quotes()
        self.assertEqual(verify.enqueue_manual_recompile(self.root, self.config, target)['status'], 'queued')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued, = store.queued_jobs('source')
        with patch.object(engines, 'run_extractor') as verify_paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify_paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.queued_jobs('source'), [queued])
            joined = store.get_suppression('verify_recheck', target)['payload']
        self.assertEqual((joined['sourceJobId'], joined['joinedSource']), (queued['jobId'], True))
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'An approved replacement.'}]}
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            replacement, = store.open_verify_jobs()
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((replacement['payload']['kind'], len(store.generation_records())), ('replace', 2))
            self.assertEqual((receipt['state'], receipt['reason']), ('regenerated', 'regenerated_pending_review'))
        passed = {'verdict': 'pass', 'claims': [{'claim': 'fixture', 'supported': True,
                                               'sourcePath': SOURCE, 'quote': 'Synthetic source'}]}
        with patch.object(engines, 'run_extractor', return_value=(passed, None, 0)) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_called_once()
        self.assertEqual(self.calls, [SOURCE])
        self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))

    def test_revisionless_source_job_does_not_claim_a_regeneration_member(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target = self._prepare_released_card_without_quotes()
        with pipeline.open_pipeline(self.root) as store:
            self.assertTrue(store.append_compile_unless_open({
                'trigger': 'post_tool_source', 'engine': 'claude',
                'source': {'kind': 'file', 'path': SOURCE, 'collection': self.project.raw_name},
            }))
            old, = store.queued_jobs('source')
        with patch.object(engines, 'run_extractor') as paid:
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            original, dedicated = store.queued_jobs('source')
            receipt = store.get_suppression('verify_recheck', target)['payload']
        self.assertEqual(original, old)
        self.assertEqual((receipt['sourceJobId'], receipt['joinedSource']), (dedicated['jobId'], False))
        self.assertEqual((dedicated['payload']['_recheckRegeneration']['targetPath'], self.calls), (target, []))

    def test_recheck_regeneration_does_not_join_a_superseded_plain_revision_job(self):
        from memvane.wiki.compile import supersession
        from memvane.wiki.intake import api as intake
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        def enqueue_revision():
            source = self.root / SOURCE
            job = intake.source_record(str(source), str(self.root), str(self.root), self.config,
                                       'claude', trigger='post_sync_source')
            job['contentRevision'] = self.project.revision(source)['sha256']
            intake.append_source_jobs(self.queue, [job])

        self.writer = self.real_writer
        self.answer = {'candidates': [{'title': 'Old sibling', 'summary': 'A previous decision.'}]}
        enqueue_revision()
        self.assertEqual(self.worker_pass()['remaining'], 0)
        (self.root / SOURCE).write_text('Synthetic source at the current revision.', encoding='utf-8')
        target = self._prepare_released_card_without_quotes()
        self.assertEqual(verify.enqueue_manual_recompile(self.root, self.config, target)['status'], 'queued')
        self.answer = {'candidates': []}
        self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertTrue(supersession.recorded(self.root, self.project.revision(self.root / SOURCE)))
        self.assertEqual(self.calls, [SOURCE, SOURCE])
        self.calls.clear()

        enqueue_revision()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            plain, = store.queued_jobs('source')
        with patch.object(engines, 'run_extractor') as paid:
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertNotEqual(receipt['sourceJobId'], plain['jobId'])
            self.assertFalse(receipt['joinedSource'])
            self.assertEqual(len(store.queued_jobs('source')), 2)
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Regenerated from the current revision.'}]}
        self.assertEqual(self.worker_pass()['remaining'], 0)
        passed = {'verdict': 'pass', 'claims': [{'claim': 'fixture', 'supported': True,
                                               'sourcePath': SOURCE, 'quote': 'Synthetic source'}]}
        with patch.object(engines, 'run_extractor', return_value=(passed, None, 0)) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_called_once()
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.get_suppression('verify_recheck', target)['payload']['reason'], 'regenerated')
        self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))

    def test_recheck_regeneration_does_not_join_the_other_cards_handoff(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        targets = {self._prepare_released_card_without_quotes(title=title) for title in ('Canoe', 'Kayak')}
        with patch.object(engines, 'run_extractor') as paid:
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            queued = store.queued_jobs('source')
            self.assertEqual({row['payload']['_recheckRegeneration']['targetPath'] for row in queued}, targets)
            self.assertEqual(len(queued), 2)
        self.writer = self.real_writer
        self.answer = {'candidates': [{'title': title, 'summary': f'Regenerated {title}.'}
                                      for title in ('Canoe', 'Kayak')]}
        self.assertEqual(self.worker_pass()['remaining'], 0)
        passed = {'verdict': 'pass', 'claims': [{'claim': 'fixture', 'supported': True,
                                               'sourcePath': SOURCE, 'quote': 'Synthetic source'}]}
        with patch.object(engines, 'run_extractor', return_value=(passed, None, 0)) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            self.assertEqual(paid.call_count, 2)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual({store.get_suppression('verify_recheck', path)['payload']['reason'] for path in targets},
                             {'regenerated'})
        self.assertEqual((self.calls, self.queued()), ([SOURCE, SOURCE], []))

    def test_changed_source_before_handoff_consumption_leaves_new_manual_job_as_only_owner(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target = self._prepare_released_card_without_quotes()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_type = type(store)
        publish = store_type.publish_recheck_plan

        def stop_after_publication(*args):
            self.assertTrue(publish(*args))
            raise SystemExit('plan owner exited after publication')

        with patch.object(store_type, 'publish_recheck_plan', stop_after_publication):
            with self.assertRaises(SystemExit):
                verify.run(self.root, self.config, self.config['compile'])
        (self.root / SOURCE).write_text('Revised synthetic source.', encoding='utf-8')
        self.assertEqual(verify.enqueue_manual_recompile(self.root, self.config, target)['status'], 'queued')
        with patch.object(engines, 'run_extractor') as paid:
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            owned, = store.queued_jobs('source')
            stopped = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((owned['payload']['trigger'], stopped['state'], stopped['reason']),
                             ('manual_recompile', 'stopped', 'plan_input_changed'))
            self.assertNotIn('_recheckRegeneration', owned['payload'])
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Revision-specific canoe.'}]}
        self.writer = self.real_writer
        self.worker_pass()
        passed = {'verdict': 'pass', 'claims': [{'claim': 'fixture', 'supported': True,
                                               'sourcePath': SOURCE, 'quote': 'Revised synthetic source'}]}
        with patch.object(engines, 'run_extractor', return_value=(passed, None, 0)) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_called_once()
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))

    def test_r35_missing_quote_regenerates_the_same_card_with_one_extraction_and_one_first_review(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target, _ = self._queue_regeneration_after_a_released_review_without_quotes()
        passed = {'verdict': 'pass', 'claims': [{'claim': 'synthetic', 'sourcePath': SOURCE,
                                                'supported': True, 'quote': 'Synthetic source'}]}
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Regenerated synthetic route.'}]}
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual(self.calls, [SOURCE])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.generation_records()), 2)
            first, = store.open_verify_jobs()
            self.assertEqual((first['payload']['kind'], first['payload']['targetPath']), ('review', target))
            self.assertIn('_regenerationReview', first['payload'])
        with patch.object(engines, 'run_extractor', return_value=(passed, None, 0)) as fake:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            fake.assert_called_once()
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))

    def _check_retained_quote_handoff(self, reason, claim, *, prune_raw=False):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        if reason == 'quote_not_unique':
            (self.root / SOURCE).write_text('Synthetic source.\nSynthetic source.\n', encoding='utf-8')
        target = self._prepare_released_card_without_quotes(quotes=[claim])
        if prune_raw:
            with pipeline.open_pipeline(self.root) as store:
                self.assertEqual(store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)['verifyJobs'], 1)
        with patch.object(engines, 'run_extractor') as paid:
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        plan = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((plan['eligible'], plan['regenerations'], plan['excluded']), (0, 1, {reason: 1}))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            enqueued, = store.queued_jobs('source')
            self.assertEqual(enqueued['payload']['contentRevision'], self.project.revision(self.root / SOURCE)['sha256'])
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Regenerated synthetic canoe.'}]}
        self.writer = self.real_writer
        self.worker_pass()
        answer = {'verdict': 'pass', 'claims': [{'claim': 'fixture', 'supported': True, 'sourcePath': SOURCE,
                                                'quote': 'Synthetic source'}]}
        with patch.object(engines, 'run_extractor', return_value=(answer, None, 0)) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_called_once()
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))

    def test_bad_quote_path_regenerates_the_proved_source_once(self):
        self._check_retained_quote_handoff('quote_path_unknown', {'sourcePath': 'docs/other.md', 'quote': 'Synthetic source'})

    def test_bad_quote_range_regenerates_the_proved_source_once(self):
        self._check_retained_quote_handoff('quote_range_invalid', {'sourcePath': SOURCE, 'quote': 'Synthetic source',
                                                                      'startLine': 90, 'endLine': 90})

    def test_missing_quote_text_regenerates_the_proved_source_once(self):
        self._check_retained_quote_handoff('quote_text_mismatch', {'sourcePath': SOURCE, 'quote': 'Unwritten quote'})

    def test_ambiguous_quote_regenerates_the_proved_source_once(self):
        self._check_retained_quote_handoff('quote_not_unique', {'sourcePath': SOURCE, 'quote': 'Synthetic source'})

    def test_retroactive_quote_source_sha_change_leaves_extraction_to_the_new_refresh(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target = self._prepare_released_card_without_quotes(quotes=[{'sourcePath': SOURCE, 'quote': 'Synthetic source'}])
        self.edit('Synthetic source with substantially newer proof.\n')
        with patch.object(engines, 'run_extractor') as paid:
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        plan = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((plan['eligible'], plan['regenerations']), (0, 0))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((store.queued_jobs('source'), store.open_verify_jobs()), ([], []))
        self.writer = self.real_writer
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Newer authoritative proof.'}]}
        self.assertEqual(self.worker_pass()['remaining'], 0)
        passed = {'verdict': 'pass', 'claims': [{'claim': 'fixture', 'supported': True,
                                               'sourcePath': SOURCE, 'quote': 'Synthetic source'}]}
        with patch.object(engines, 'run_extractor', return_value=(passed, None, 0)) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_called_once()
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))

    def test_pruned_raw_quote_regenerates_the_proved_source_once(self):
        self._check_retained_quote_handoff('quote_evidence_missing', {'sourcePath': SOURCE, 'quote': 'Synthetic source'},
                                           prune_raw=True)

    def _assert_regeneration_stops_without_rebilling(self, *, interrupted):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target, source_id = self._queue_regeneration_after_a_released_review_without_quotes()
        if interrupted:
            self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Regenerated route.'}]}
            with patch.object(backfill_work.CompileWork, 'prepare', side_effect=OSError('checkpoint')):
                with self.assertRaises(OSError):
                    self.worker_pass()
        for _ in range(3):
            self.worker_pass()
        with pipeline.open_pipeline(self.root) as store:
            receipt = store.get_suppression('verify_recheck', target)['payload']
            expected = 'regeneration_extraction_exhausted' if interrupted else 'regeneration_no_card'
            self.assertEqual((receipt['state'], receipt['reason'], receipt['sourceJobId']),
                             ('regeneration_stopped', expected, source_id))
            self.assertEqual((len(store.generation_records()), store.open_verify_jobs()), (1, []))
            store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)
        with patch.object(engines, 'run_extractor') as paid_review:
            verify.run(self.root, self.config, self.config['compile'])
            paid_review.assert_not_called()
        self.worker_pass()
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertIn('status: generated', (self.root / target).read_text(encoding='utf-8'))

    def test_r44_regeneration_with_an_empty_answer_is_not_bought_after_retention(self):
        self._assert_regeneration_stops_without_rebilling(interrupted=False)

    def test_a_later_approved_plan_respects_the_completed_regeneration_receipt(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.pipeline.types import VERIFY_RETRO_PLAN_KEY
        from memvane.wiki.verify import api as verify, review_queue

        self._assert_regeneration_stops_without_rebilling(interrupted=False)
        target = '.memvane/wiki/concepts/canoe.md'
        original = pipeline.pipeline_summary(self.root)['recheckPlan']
        with pipeline.open_pipeline(self.root) as store:
            receipt = store.get_suppression('verify_recheck', target)
            skip = review_queue._skip_paths_of(self.root, self.config, self.bound)
            proposals, excluded, retry = review_queue._inventory(self.root, self.config, store, skip, set(), {})
            self.assertEqual((proposals, dict(excluded), retry), ([], {'changed_or_already_handled': 1}, {}))
            self.assertFalse(store.publish_recheck_plan('subsequent-inventory', proposals, excluded))
        with patch.object(engines, 'run_extractor') as paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        self.assertEqual(pipeline.pipeline_summary(self.root)['recheckPlan'], original)
        self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.get_suppression('verify_recheck', target), receipt)
            self.assertEqual((len(store.generation_records()), store.open_verify_jobs()), (1, []))
        with pipeline.open_pipeline(self.root) as store:
            stale = receipt['payload']
            current, = store.generation_records([target])
            verdict = store.suppression_rows('verify_verdict')[target]
            self.assertEqual((current['originKey'], verdict['bodyHash'], verdict['payload'],
                              verdict['updatedNs'], store.open_verify_jobs()),
                             (stale['anchor']['origin'], stale['proof'], stale['verdict'], stale['verdictNs'], []))
            original_meta = store.meta_get
            # Exercise the member check independently of the already published project plan.
            with patch.object(store, 'meta_get', side_effect=lambda key: None
                              if key == VERIFY_RETRO_PLAN_KEY else original_meta(key)):
                self.assertTrue(store.publish_recheck_plan('racing-inventory', [stale], {}))
            self.assertEqual(store.get_suppression('verify_recheck', target), receipt)
            self.assertEqual((store.queued_jobs('source'), store.open_verify_jobs()), ([], []))
        race = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((race['eligible'], race['regenerations'], race['excluded']),
                         (0, 0, {'changed_or_already_handled': 1}))
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertIn('status: generated', (self.root / target).read_text(encoding='utf-8'))

    def _check_regeneration_handoff_interruption(self, boundary):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target = self._prepare_released_card_without_quotes()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            store_type = type(store)
        insert = store_type._insert_job
        consume = store_type.consume_recheck_plan_entry
        publish = store_type.publish_recheck_plan

        def stop_after_publish(*args):
            self.assertTrue(publish(*args))
            raise SystemExit('plan committed')

        def stop_inside_insert(store, cur, queue, *args):
            job_id = insert(store, cur, queue, *args)
            if queue == 'source':
                raise SystemExit('source insert uncommitted')
            return job_id

        def stop_after_consume(store, *args, **kwargs):
            self.assertTrue(consume(store, *args, **kwargs))
            raise SystemExit('source and receipt committed')

        boundaries = {
            'plan': (store_type, 'publish_recheck_plan', stop_after_publish),
            'before_source_commit': (store_type, '_insert_job', stop_inside_insert),
            'after_source_commit': (store_type, 'consume_recheck_plan_entry', stop_after_consume),
        }
        with patch.object(engines, 'run_extractor') as paid:
            if boundary in boundaries:
                obj, name, hook = boundaries[boundary]
                with patch.object(obj, name, hook):
                    with self.assertRaises(SystemExit):
                        verify.run(self.root, self.config, self.config['compile'])
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    queued = store.queued_jobs('source')
                    self.assertEqual(len(queued), int(boundary == 'after_source_commit'))
            else:
                queued = []
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            source, = store.queued_jobs('source')
            if queued:
                self.assertEqual([source], queued)
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((receipt['state'], receipt['sourceJobId']), ('regenerating', source['jobId']))
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Regenerated canoe.'}]}
        self.writer = self.real_writer
        prepare = backfill_work.CompileWork.prepare

        def stop_after_checkpoint(work, *args):
            self.assertIsNotNone(prepare(work, *args))
            raise SystemExit('extraction checkpoint committed')

        if boundary == 'saved_extraction':
            with patch.object(backfill_work.CompileWork, 'prepare', stop_after_checkpoint):
                with self.assertRaises(SystemExit):
                    self.worker_pass()
        self.worker_pass()
        first_pass = {'verdict': 'pass', 'claims': [{'claim': 'fixture', 'supported': True,
                                                   'sourcePath': SOURCE, 'quote': 'Synthetic source'}]}
        with patch.object(engines, 'run_extractor', return_value=(first_pass, None, 0)) as paid:
            if boundary == 'saved_verdict':
                with patch.object(pipeline, 'publish_card', side_effect=SystemExit('raw committed before rename')):
                    with self.assertRaises(SystemExit):
                        verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_called_once()
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertIn('status: verified', (self.root / target).read_text(encoding='utf-8'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((store.open_verify_jobs(), receipt['state']), ([], 'regenerated'))
        plan = pipeline.pipeline_summary(self.root)['recheckPlan']
        self.assertEqual((plan['eligible'], plan['regenerations']), (0, 1))

    def test_regeneration_handoff_recovers_plan(self):
        self._check_regeneration_handoff_interruption('plan')

    def test_regeneration_handoff_recovers_before_source_commit(self):
        self._check_regeneration_handoff_interruption('before_source_commit')

    def test_regeneration_handoff_recovers_after_source_commit(self):
        self._check_regeneration_handoff_interruption('after_source_commit')

    def test_regeneration_handoff_recovers_saved_extraction(self):
        self._check_regeneration_handoff_interruption('saved_extraction')

    def test_regeneration_handoff_recovers_saved_verdict(self):
        self._check_regeneration_handoff_interruption('saved_verdict')

    def _check_regeneration_source_invalidation(self, delete_after_answer):
        from memvane.wiki.lifecycle import api as lifecycle
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target, source_id = self._queue_regeneration_after_a_released_review_without_quotes()
        source = self.root / SOURCE
        old_revision = self.project.revision(source)['sha256']
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Old revision canoe.'}]}
        self.writer = self.real_writer
        prepare = backfill_work.CompileWork.prepare

        def delete(work, *args):
            result = prepare(work, *args)
            source.unlink(missing_ok=True)
            return result

        if delete_after_answer:
            with patch.object(backfill_work.CompileWork, 'prepare', delete):
                self.worker_pass()
        else:
            source.write_text('New source revision before owner claim.', encoding='utf-8')
            self.worker_pass()
        with patch.object(engines, 'run_extractor') as paid:
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((receipt['state'], receipt['sourceJobId']), ('regeneration_stopped', source_id))
            self.assertEqual(receipt['reason'], 'regeneration_input_changed')
            self.assertEqual((len(store.generation_records()), store.open_verify_jobs()), (1, []))
        self.assertEqual(self.calls, [SOURCE] if delete_after_answer else [])
        if delete_after_answer:
            self.project.git('add', '--', SOURCE)
            self.project.git('commit', '-qm', 'delete source while writer waits')
            retired = lifecycle.retire_deleted_source(self.root, self.config, workspace.selected(self.root),
                                                     self.project.raw_name, SOURCE, old_revision)
            self.assertEqual(retired['state'], 'retired')
            self.assertFalse((self.root / target).exists())
        else:
            self.assertIsNotNone(wiki_freshness.record_pending_refresh(self.root, SOURCE, 'claude'))
            self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                newer, = store.queued_jobs('source')
                self.assertNotEqual(newer['jobId'], source_id)
                self.assertNotIn('_recheckRegeneration', newer['payload'])

    def test_regeneration_stops_when_source_changes_before_claim(self):
        self._check_regeneration_source_invalidation(False)

    def test_regeneration_stops_when_source_is_deleted_after_checkpoint(self):
        self._check_regeneration_source_invalidation(True)

    def test_stale_regeneration_claim_leaves_the_new_revision_refresh_unsettled(self):
        from memvane.wiki.pipeline import api as pipeline

        target, source_id = self._queue_regeneration_after_a_released_review_without_quotes()
        event = self.edit('The source changed before the old regeneration claimed it.\n')
        token = 'fixture-stale-regeneration'
        with pipeline.open_pipeline(self.root) as store:
            claimed, = store.claim_compile_jobs(1, 2**31 - 1, token)
            self.assertEqual(claimed['job_id'], source_id)
        with patch.object(engines, 'run_extractor') as paid:
            self.assertEqual(worker._process_claimed_job(
                self.root, self.config, self.config['compile'], claimed['payload'],
                self.bound, None, {'remaining': 1}, source_id, token), (True, False, []))
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.finish_claim('source', token, []), 0)
            self.assertEqual(store.get_suppression('verify_recheck', target)['payload']['reason'],
                             'regeneration_input_changed')
        self.assertNotIn(event['eventId'], self.settled())
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            new, = store.queued_jobs('source')
            self.assertNotEqual(new['jobId'], source_id)
            self.assertNotIn('_recheckRegeneration', new['payload'])

    def test_r45_regeneration_interrupted_before_saving_the_answer_is_not_bought_again(self):
        self._assert_regeneration_stops_without_rebilling(interrupted=True)

    def test_r45_regenerated_card_keeps_the_reason_its_first_review_was_spent(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target, _ = self._queue_regeneration_after_a_released_review_without_quotes()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Regenerated route.'}]}
        self.writer = self.real_writer
        self.worker_pass()
        with patch.object(engines, 'run_extractor', side_effect=OSError('lost answer')) as paid:
            with self.assertRaises(OSError):
                verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
            paid.assert_called_once()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((len(store.generation_records()), store.open_verify_jobs()), (2, []))
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((receipt['state'], receipt['reason']), ('stopped', 'regeneration_first_review_exhausted'))
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertIn('status: generated', (self.root / target).read_text(encoding='utf-8'))

    def test_p08_tagged_regeneration_review_entry_has_no_second_attempt_after_cutover(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        target, _ = self._queue_regeneration_after_a_released_review_without_quotes()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Regenerated route.'}]}
        self.writer = self.real_writer
        self.worker_pass()
        bundle = archived_tag(Path(__file__).resolve().parents[5], self.tmp, 'v1.1.17')
        child = subprocess.run([sys.executable, '-B', '-c', '''
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
from memvane.wiki.engines import api as engines
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace

assert Path(verify.__file__).is_relative_to(Path.cwd())
root, config, selected = json.load(sys.stdin)
root = Path(root)
def lost(*args):
    (root / 'regeneration-provider-entry').write_bytes(b'x')
    os._exit(41)
with patch.object(workspace, 'selected', return_value=selected), patch.object(workspace, 'recheck'), \\
        patch.object(engines, 'run_extractor', lost):
    verify.run(root, config, config['compile'])
'''], cwd=bundle, input=json.dumps([str(self.root), self.config, self.bound]), capture_output=True,
                               text=True, timeout=30)
        self.assertEqual(child.returncode, 41, child.stderr)
        self.assertEqual((self.root / 'regeneration-provider-entry').read_bytes(), b'x')
        with pipeline.open_pipeline(self.root) as store:
            pending, = store.open_verify_jobs()
            self.assertIn('_regenerationReview', pending['payload'])
            self.assertTrue(store.convert_image_history('.memvane/wiki'))
        with patch.object(engines, 'run_extractor') as paid:
            for _ in range(2):
                verify.run(self.root, self.config, self.config['compile'])
            paid.assert_not_called()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((len(store.generation_records()), store.open_verify_jobs()), (2, []))
            receipt = store.get_suppression('verify_recheck', target)['payload']
            self.assertEqual((receipt['state'], receipt['reason']), ('stopped', 'regeneration_first_review_exhausted'))
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))

    def real_writer(self, root, candidate, *, final_reason=None, check=False):
        args = ['wiki-compile', '--cwd', str(root)]
        if candidate.get('_compileSibling') and not check:
            args += ['--compile-sibling', candidate['_compileSibling']]
        if final_reason is not None:
            args += ['--budget-final', final_reason]
        if check:
            args.append('--check')
        stdout = io.StringIO()
        with patch.object(sys, 'argv', args), patch.object(card_writer, 'load_payload', return_value=dict(candidate)), \
                redirect_stdout(stdout):
            card_writer.main()
        return json.loads(stdout.getvalue())

    def test_p05_interrupted_checkpoint_and_unpaid_deferral_cannot_repeat_paid_entry(self):
        event = self.edit()
        started = len(self.calls)
        trusted = {'_notStarted': {'version': 1, 'reason': 'admission'}}
        initial = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route.'}]}
        actual = self.extract

        def extract(argv, payload, timeout, root):
            response = actual(argv, payload, timeout, root)
            if len(self.calls) == started + 2:
                result = SimpleNamespace(returncode=75, stdout=json.dumps(trusted), stderr='')
                with patch('memvane.runtime.api.provider_run', return_value=result):
                    return real_extractor(argv, payload, timeout, root)
            return initial, response[1], response[2]

        with patch.object(self, 'extract', extract), \
                patch.object(backfill_work.CompileWork, 'prepare', side_effect=OSError('checkpoint')) as prepare:
            with self.assertRaises(OSError):
                self.worker_pass()
            self.assertEqual(self.worker_pass()['remaining'], 1)
            with self.assertRaises(OSError):
                self.worker_pass()
            for _ in range(4):
                self.worker_pass()
        self.assertEqual((len(self.calls), prepare.call_count, self.queued()), (3, 2, []))
        self.assertEqual(self.settled()[event['eventId']]['reason'], 'paid_attempt_stalled')

    def test_p06_p07_uncommitted_extraction_cannot_open_a_third_slot(self):
        for cell, target, method in (('P06', job_extraction, '_check_extraction_attempt'),
                                     ('P07', backfill_work.CompileWork, 'prepare')):
            with self.subTest(cell=cell):
                event = self.edit(f'A distinct source revision for {cell}.\n')
                start = len(self.calls)
                self.answer = {'candidates': [{'title': cell, 'summary': 'Synthetic route.'}]}
                self.writer = self.real_writer
                with patch.object(target, method, side_effect=OSError('lost route or checkpoint')):
                    for _ in range(2):
                        with self.assertRaises(OSError):
                            self.worker_pass()
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.calls[start:], [SOURCE, SOURCE])
                self.assertEqual(self.settled()[event['eventId']]['reason'], 'paid_attempt_stalled')
                self.assertFalse(list((self.root / '.memvane/wiki').glob('**/*.md')))

    def test_p08_p20_saved_answer_survives_writer_failure_and_retention_until_source_settles(self):
        from memvane.wiki.pipeline import api as pipeline

        self.edit()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route summary.'}]}
        self.writer = self.real_writer
        from memvane.wiki.verify import api as verify

        now = time.time()
        with patch.object(time, 'time', return_value=now), \
                patch.object(verify, 'publish_first_card', side_effect=OSError('temporarily unable to write')) as write:
            self.assertEqual(self.worker_pass()['remaining'], 1)
            write.assert_called_once()
        with pipeline.open_pipeline(self.root) as store:
            key, = (row[0] for row in store._conn.execute('SELECT binding_digest FROM backfill_checkpoints'))
            snapshot = store.backfill_checkpoint(key)
            source, = store.queued_jobs('source')
            self.assertEqual(store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)['backfillCheckpoints'], 0)
            self.assertEqual(store.backfill_checkpoint(key), snapshot)
            self.assertEqual(store.queued_jobs('source'), [source])
        for elapsed in (30, 150):
            with self.subTest(writer_retry=elapsed), patch.object(time, 'time', return_value=now + elapsed), \
                    patch.object(verify, 'publish_first_card', side_effect=OSError('still unable to write')) as write:
                self.assertEqual(self.worker_pass()['remaining'], 1)
                write.assert_called_once()
                self.assertEqual(self.calls, [SOURCE])
        with patch.object(time, 'time', return_value=now + 750):
            self.assertEqual(self.worker_pass()['remaining'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.backfill_checkpoint(key))
            self.assertEqual(len(store.generation_records()), 1)
        self.assertEqual((self.calls, self.queued(), self.settled()), ([SOURCE], [], {}))

    def test_p20_old_checkpoint_cannot_publish_after_source_revision_changes(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.edit()
        self.answer = {'candidates': [{'title': 'Old Canoe', 'summary': 'Stale synthetic route.'}]}
        self.writer = self.real_writer
        with patch.object(verify, 'publish_first_card', return_value=False) as refused:
            self.assertEqual(self.worker_pass()['remaining'], 1)
            refused.assert_called_once()
        with pipeline.open_pipeline(self.root) as store:
            self.assertEqual(store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)['backfillCheckpoints'], 0)
        self.edit('Changed source revision.\n')
        self.answer = {'candidates': [{'title': 'New Canoe', 'summary': 'Current synthetic route.'}]}
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            generation, = store.generation_records()
            self.assertTrue(generation['targetPath'].endswith('/new-canoe.md'))
        self.assertEqual((self.calls, self.queued()), ([SOURCE, SOURCE], []))

    def test_p09_p10_split_interruption_preserves_one_paid_entry_and_recovers_original(self):
        from memvane.learning import api as learning
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.edit()
        self.answer = {'candidates': [{'title': 'Original', 'summary': 'Oversized original.'}]}
        self.writer = self.real_writer
        adapter_calls = []
        marker = SimpleNamespace(returncode=75, stdout='{"_notStarted":{"version":1,"reason":"admission"}}',
                                 stderr='')

        def extract(argv, payload, timeout, root):
            is_split = 'split' in payload
            adapter_calls.append(is_split)
            if is_split and adapter_calls.count(True) == 1:
                with patch('memvane.runtime.api.provider_run', return_value=marker):
                    return real_extractor(argv, payload, timeout, root)
            return self.answer, None, 0

        now = time.time()
        with patch.object(self, 'extract', extract), patch.object(learning, 'measure_card', measure_oversized_fixture), \
                patch.object(time, 'time', return_value=now):
            self.assertEqual(self.worker_pass()['remaining'], 1)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                original, = store.queued_jobs('source')
                reservation, = (record['payload'] for key, record in store.suppression_rows('paid_attempt').items()
                                if ':split:' in key)
                self.assertEqual(reservation['segmentEntries'], 0)
            with patch.object(backfill_work.CompileWork, 'remember_split', side_effect=OSError('split save failed')):
                with self.assertRaises(OSError):
                    self.worker_pass()
            with patch.object(verify, 'publish_first_card', return_value=False) as publish:
                self.assertEqual(self.worker_pass()['remaining'], 1)
                publish.assert_called_once()
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                pending, = store.queued_jobs('source')
                self.assertEqual(pending['jobId'], original['jobId'])
                self.assertEqual(store.generation_records(), [])
            with patch.object(time, 'time', return_value=now + 30):
                self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual(adapter_calls, [False, True, True])
        self.assertEqual(self.queued(), [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            generation, = store.generation_records()
            self.assertTrue(generation['targetPath'].endswith('/original.md'))

    def test_split_checkpoint_is_written_before_the_paid_slot_is_reserved(self):
        from memvane.learning import api as learning
        from memvane.wiki.pipeline import api as pipeline

        self.edit()
        self.answer = {'candidates': [{'title': 'Original', 'summary': 'Oversized original.'}]}
        self.writer = self.real_writer
        with patch.object(learning, 'measure_card', measure_oversized_fixture), \
                patch.object(backfill_work.CompileWork, 'begin_split', side_effect=OSError('split reservation failed')):
            with self.assertRaises(OSError):
                self.worker_pass()
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.queued_jobs('source')), 1)
            keys = store.suppression_rows('paid_attempt')
            self.assertFalse(any(':split:' in key or key.startswith('split:') for key in keys), keys)
        self.assertEqual(self.calls, [SOURCE])

    def test_p09_split_recovers_when_the_paid_reservation_never_commits(self):
        from memvane.learning import api as learning
        from memvane.wiki.pipeline import api as pipeline

        real_call = job_extraction.call_paid
        self.writer = self.real_writer
        for index, outcome in enumerate(('exception', 'paid_attempt_raced'), 1):
            with self.subTest(outcome=outcome):
                self.edit(f'Source revision for {outcome}.\n')
                self.answer = {'candidates': [{'title': f'Original {index}', 'summary': 'Oversized original.'}]}
                calls = []

                def extract(_argv, payload, _timeout, _root):
                    split = 'split' in payload
                    calls.append(split)
                    return ({'candidates': [{'title': f'Part {index}', 'summary': 'Small split output.'}]}
                            if split else self.answer), None, 0

                def reserve(root, engine, key, proof, invoke, **kwargs):
                    if ':split:' in key:
                        if outcome == 'exception':
                            raise OSError('failed before creating the paid reservation')
                        return None, outcome, None
                    return real_call(root, engine, key, proof, invoke, **kwargs)

                with patch.object(self, 'extract', extract), patch.object(learning, 'measure_card', measure_oversized_fixture):
                    with patch.object(job_extraction, 'call_paid', side_effect=reserve):
                        if outcome == 'exception':
                            with self.assertRaises(OSError):
                                self.worker_pass()
                        else:
                            self.assertEqual(self.worker_pass()['remaining'], 1)
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        self.assertFalse(any(':split:' in key for key in store.suppression_rows('paid_attempt')))
                        self.assertEqual(len(store.queued_jobs('source')), 1)
                    self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(calls, [False, True])
                self.assertTrue((self.root / f'.memvane/wiki/concepts/part-{index}.md').is_file())

    def test_p10_paid_split_loses_its_claim_and_the_original_job_replays_unsplit(self):
        from memvane.learning import api as learning
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.pipeline.types import PipelineError

        self.edit()
        self.writer = self.real_writer
        self.answer = {'candidates': [{'title': 'Original', 'summary': 'Oversized original.'}]}
        calls, released = [], []

        def extract(_argv, payload, _timeout, _root):
            is_split = 'split' in payload
            calls.append(is_split)
            if not is_split:
                return self.answer, None, 0
            with pipeline.open_pipeline(self.root) as store:
                claimed, = store.queued_jobs('source', states=('claimed',))
                token = job_extraction.SOURCE_CLAIM.get()
                job_id = claimed['jobId']
                self.assertEqual(store.finish_claim('source', token, [claimed['payload']], source_ids=[job_id]), 1)
                released.append(job_id)
            return {'candidates': [{'title': 'A stale split', 'summary': 'Do not commit this response.'}]}, None, 0

        with patch.object(self, 'extract', extract), patch.object(learning, 'measure_card', measure_oversized_fixture), \
                patch.object(backfill_work.CompileWork, 'remember_split',
                             wraps=backfill_work.CompileWork.remember_split) as remember:
            with self.assertRaisesRegex(PipelineError, 'invalid_source_claim_identity'):
                self.worker_pass()
            self.assertEqual(calls, [False, True])
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                restored, = store.queued_jobs('source')
                self.assertEqual([restored['jobId']], released)
                slot, = (row['payload'] for key, row in store.suppression_rows('paid_attempt').items()
                         if ':split:' in key)
                self.assertEqual(slot['segmentEntries'], 1)
                self.assertEqual(store.generation_records(), [])
            self.assertEqual(self.worker_pass()['remaining'], 0)
            remember.assert_not_called()
            self.worker_pass()
        self.assertEqual((calls, self.queued()), ([False, True], []))
        self.assertEqual(len(self.audit('split_interrupted')), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            written, = store.generation_records()
            self.assertTrue(written['targetPath'].endswith('/original.md'))

    def test_p11_p18_saved_split_reuses_its_answer_after_freshness_and_writer_failures(self):
        for failures, authority_lost in ((1, False), (2, True), (3, False)):
            with self.subTest(failures=failures, authority_lost=authority_lost):
                self.check_saved_split(failures, authority_lost)

    def check_saved_split(self, failures, authority_lost):
        from memvane.learning import api as learning
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.edit(f'Synthetic source for {failures} retries.\n')
        self.answer = {'candidates': [{'title': 'Original', 'summary': 'Oversized original.'}]}
        self.writer = self.real_writer
        adapter_calls = []
        split_saved = False
        remember = backfill_work.CompileWork.remember_split
        compare = job_extraction.wiki_freshness.compare_revision
        recheck = workspace.recheck

        def extract(_argv, payload, _timeout, _root):
            is_split = 'split' in payload
            adapter_calls.append(is_split)
            if is_split:
                return {'candidates': [{'title': f'Part {failures}', 'summary': 'Small split outcome.'}]}, None, 0
            return self.answer, None, 0

        def remember_then_obscure(work, *args):
            nonlocal split_saved
            remember(work, *args)
            split_saved = True

        def obscure_after_save(*args, **kwargs):
            return ('unknown', None) if split_saved and not authority_lost else compare(*args, **kwargs)

        def check_authority(*args, **kwargs):
            if split_saved and authority_lost:
                raise ValueError('selected_compile_proof_changed')
            return recheck(*args, **kwargs)

        judged = self.observe_dedup_judges(generation=extract)
        now = time.time()
        schedule = (0, 30, 150, 750)
        with pipeline.open_pipeline(self.root) as store:
            initial = len(store.generation_records())
        with patch.object(learning, 'measure_card', measure_oversized_fixture), \
                patch.object(time, 'time', return_value=now) as clock:
            with patch.object(backfill_work.CompileWork, 'remember_split', remember_then_obscure), \
                    patch.object(job_extraction.wiki_freshness, 'compare_revision', obscure_after_save), \
                    patch.object(workspace, 'recheck', check_authority):
                if authority_lost:
                    with self.assertRaisesRegex(ValueError, 'selected_compile_proof_changed'):
                        self.worker_pass()
                else:
                    self.assertEqual(self.worker_pass()['remaining'], 1)
            self.assertTrue(split_saved)
            self.assertEqual(judged, [])
            with patch.object(verify, 'publish_first_card', return_value=False) as publish:
                for elapsed in schedule[:failures]:
                    clock.return_value = now + elapsed
                    self.assertEqual(self.worker_pass()['remaining'], 1)
                self.assertEqual(publish.call_count, failures)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual(len(store.generation_records()), initial)
            clock.return_value = now + schedule[failures]
            self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual(adapter_calls, [False, True])
        self.assertEqual([Path(path).stem for path in judged], [f'part-{failures}'] * (failures + 1))
        self.assertEqual(self.settled(), {})
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            generations = store.generation_records()
            self.assertEqual(len(generations), initial + 1)
            self.assertTrue(any(g['targetPath'].endswith(f'/part-{failures}.md') for g in generations))

    def released_attempts(self, scope, scenario, source_id=None, oversized=None):
        repo = Path(__file__).resolve().parents[5]
        bundle = archived_tag(repo, self.tmp, 'v1.1.16')
        manifest = bundle / 'plugin.json'
        if not manifest.exists():
            manifest.write_bytes(subprocess.check_output(['git', 'show', 'v1.1.16:plugin.json'], cwd=repo))
        values = [str(self.root), str(self.queue), self.config, self.bound, scope, scenario, source_id, oversized]
        result = subprocess.run([sys.executable, '-B', '-c', '''
import argparse
import contextlib
import io
import json
import sys
from pathlib import Path
from unittest.mock import patch
from memvane.wiki.compile import job_extraction, wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.workspace import api as workspace

assert Path(worker.__file__).is_relative_to(Path.cwd())
root, queue, config, route, scope, scenario, source_id, oversized = json.load(sys.stdin)
root, queue, route = Path(root), Path(queue), tuple(route)
responses = {'deferred': (None, 'resource_deferred', 75), 'cli_absent': (None, 'extractor_failed', 127)}
calls = 0
def extract(*_args):
    global calls
    calls += 1
    if scenario in responses:
        return responses[scenario]
    raise OSError('interrupted released adapter invocation')

def run_split():
    seed = job_extraction.SOURCE_JOB_ID.set(source_id)
    try:
        candidate, revision = oversized
        target = job_extraction.SourceTarget(revision['path'], root / revision['path'], revision['collection'])
        split = {'title': candidate['title'], 'canonicalKey': '', 'size': 701, 'reason': 'over_budget',
                 '_candidate': candidate}
        answer = job_extraction.Extracted('claude', [], {}, {'candidates': [candidate]}, 1)
        job_extraction.split_over_budget(root, [split], lambda *_a, **_k: (0, [], []), None,
                                        answer=answer, target=target, source_revision=revision,
                                        selected_route=route, max_cards=2, work=None, allow_extraction=True,
                                        budget=None, run_extractor=extract, record=lambda *_a, **_k: None)
    finally:
        job_extraction.SOURCE_JOB_ID.reset(seed)

cycles = {'deferred': 3, 'cli_absent': 2, 'entered': 1, 'interrupted': 2}[scenario]
with patch.object(engines, 'run_extractor', side_effect=extract), patch.object(
        workspace, 'request_compile'), patch.object(worker, '_run_verify_pass'):
    for _ in range(cycles):
        try:
            if scope == 'split':
                run_split()
            else:
                with contextlib.redirect_stdout(io.StringIO()):
                    worker._main_locked(argparse.Namespace(json=True, flush_all=True), root, config,
                                        config['compile'], queue, route)
        except OSError:
            assert scenario not in responses
assert calls == cycles, calls
'''], input=json.dumps(values), cwd=bundle, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_p13_p19_release_generation_worker_preserves_only_unsettled_slots(self):
        from memvane.wiki.pipeline import api as pipeline

        for index, scenario in enumerate(('deferred', 'cli_absent', 'entered', 'interrupted'), 1):
            with self.subTest(scenario=scenario):
                event = self.edit(f'Released generation source {scenario}.\n')
                self.released_attempts('generation', scenario)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    source, = store.queued_jobs('source')
                    legacy, = (record['payload'] for key, record in store.suppression_rows('paid_attempt').items()
                               if key.startswith(f'compile:{source["jobId"]}:'))
                self.assertEqual(legacy['entered'], scenario in ('entered', 'interrupted'))
                self.assertEqual(bool(legacy.get('interrupted')), scenario == 'interrupted')
                self.answer = {'candidates': [{'title': f'Route {index}', 'summary': 'Synthetic route.'}]}
                self.writer = self.real_writer
                calls = len(self.calls)
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(len(self.calls) - calls, int(scenario != 'interrupted'))
                if scenario == 'interrupted':
                    self.assertEqual(self.settled()[event['eventId']]['reason'], 'paid_attempt_stalled')
                else:
                    self.assertTrue((self.root / f'.memvane/wiki/concepts/route-{index}.md').exists())

    def test_p14_v1116_capacity_checkpoint_replays_without_extraction(self):
        from memvane.wiki.pipeline import api as pipeline

        self.edit()
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            source, = store.queued_jobs('source')
        revision = self.project.revision(self.root / SOURCE)
        answer = {'candidates': [{'title': 'Archived response', 'summary': 'Synthetic saved route.'}]}
        repo = Path(__file__).resolve().parents[5]
        bundle = archived_tag(repo, self.tmp, 'v1.1.16')
        result = subprocess.run([sys.executable, '-B', '-c', '''
import json
import sys
from pathlib import Path
from memvane.wiki.compile import backfill_work

assert Path(backfill_work.__file__).is_relative_to(Path.cwd())
queue, source, revision, answer = json.load(sys.stdin)
work = backfill_work.CapacityWork.open(Path(queue), source, revision, resume_only=False)
assert work.prepare(answer, 'claude') == answer
'''], input=json.dumps([str(self.queue), source['payload'], revision, answer]), cwd=bundle, text=True,
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.suppressions('capacity_answer')), 1)
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual((self.calls, self.queued()), ([], []))
        self.assertTrue((self.root / '.memvane/wiki/concepts/archived-response.md').is_file())

    def test_legacy_capacity_checkpoint_migrates_only_for_the_current_claim(self):
        from memvane.wiki.pipeline import api as pipeline

        self.edit()
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        with pipeline.open_pipeline(self.root) as store:
            source, = store.claim_jobs('source', 1, 'legacy-owner')
        job, source_id = source['payload'], source['jobId']
        revision = self.project.revision(self.root / SOURCE)
        answer = {'candidates': [{'title': 'Legacy response', 'summary': 'Synthetic saved route.'}]}
        repo = Path(__file__).resolve().parents[5]
        # The original CapacityWork writer precedes the move to capacity_answer.
        bundle = archived_tag(repo, self.tmp, 'bb15954a549a4057e9f06f866fedbe9bcfb5b6f4')
        result = subprocess.run([sys.executable, '-B', '-c', '''
import json
import sys
from pathlib import Path
from memvane.wiki.compile import backfill_work

assert Path(backfill_work.__file__).is_relative_to(Path.cwd())
queue, source, revision, answer = json.load(sys.stdin)
work = backfill_work.CapacityWork.open(Path(queue), source, revision, resume_only=False)
assert work.prepare(answer, 'claude') == answer
print(work.key)
'''], input=json.dumps([str(self.queue), job, revision, answer]), cwd=bundle, text=True,
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        key = result.stdout.strip()
        with pipeline.open_pipeline(self.root) as store:
            old = store.backfill_checkpoint(key)
            self.assertIsNotNone(old)
            self.assertEqual(store.suppressions('capacity_answer'), {})
            self.assertEqual(store.finish_claim('source', 'legacy-owner', [job], source_ids=[source_id]), 1)
            claimed, = store.claim_jobs('source', 1, 'current-owner')
            self.assertEqual(claimed['jobId'], source_id)
        with self.assertRaisesRegex(OSError, 'capacity checkpoint write failed'):
            backfill_work.CapacityWork.open(self.queue, job, revision, resume_only=True,
                                            source_claim=(source_id, 'legacy-owner'))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((store.backfill_checkpoint(key), store.suppressions('capacity_answer')), (old, {}))
        adopted = backfill_work.CapacityWork.open(self.queue, job, revision, resume_only=True,
                                                 source_claim=(source_id, 'current-owner'))
        self.assertEqual(adopted.answer(), answer)
        with pipeline.open_pipeline(self.root) as store:
            saved = store.suppression_rows('capacity_answer')
            self.assertEqual((set(saved), store.backfill_checkpoint(key)), ({key}, None))
            self.assertEqual(saved[key]['payload']['state'], {**old['state'], 'sourceJobId': source_id})
            self.assertEqual(store.finish_claim('source', 'current-owner', [job], source_ids=[source_id]), 1)
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual((self.calls, self.queued()), ([], []))
        self.assertTrue((self.root / '.memvane/wiki/concepts/legacy-response.md').is_file())
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((store.backfill_checkpoint(key), store.suppressions('capacity_answer')), (None, {}))

    def test_p13_p19_release_split_worker_only_preserves_a_plausible_paid_entry(self):
        from memvane.learning import api as learning
        from memvane.wiki.pipeline import api as pipeline

        for index, scenario in enumerate(('deferred', 'cli_absent', 'entered', 'interrupted'), 1):
            with self.subTest(scenario=scenario):
                self.edit(f'Released split source {scenario}.\n')
                self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    source, = store.queued_jobs('source')
                original = {'title': f'Original {index}', 'summary': 'Oversized original.'}
                revision = self.project.revision(self.root / SOURCE)
                self.released_attempts('split', scenario, source['jobId'], [original, revision])
                self.answer = {'candidates': [original]}
                self.writer = self.real_writer
                calls = []

                def extract(_argv, payload, _timeout, _root):
                    split = 'split' in payload
                    calls.append(split)
                    return ({'candidates': [{'title': f'Part {index}', 'summary': 'Small split outcome.'}]}
                            if split else self.answer), None, 0

                with patch.object(self, 'extract', extract), patch.object(learning, 'measure_card', measure_oversized_fixture):
                    self.assertEqual(self.worker_pass()['remaining'], 0)
                was_paid = scenario in ('entered', 'interrupted')
                self.assertEqual(calls, [False] if was_paid else [False, True])
                title = 'original' if was_paid else 'part'
                self.assertTrue((self.root / f'.memvane/wiki/concepts/{title}-{index}.md').exists())

    def test_p12_generation_transport_segments_bound_unknown_host_fallback_and_split(self):
        from collections import Counter
        from memvane.learning import api as learning
        from memvane.settings import types as settings_types
        from memvane.wiki.pipeline import api as pipeline

        self.config['compile']['extractor']['builtins'] = ['claude', 'codex', 'hermes']
        self.assertIsNotNone(wiki_freshness.record_pending_refresh(self.root, SOURCE, settings_types.UNKNOWN_ENGINE))
        self.answer = {'candidates': [{'title': 'Original', 'summary': 'Oversized original.'}]}
        self.writer = self.real_writer
        counts = Counter()
        order = worker.generation_engine_order(settings_types.UNKNOWN_ENGINE)

        def extract(_argv, payload, _timeout, _root):
            engine = payload['engine']
            scope = 'split' if 'split' in payload else engine
            counts[scope] += 1
            if scope == 'split':
                return {'candidates': [{'title': 'Part', 'summary': 'Small split outcome.'}]}, None, 0
            if counts[scope] % 2:
                raise OSError('potential paid invocation interrupted')
            if engine == order[-1] and counts[scope] == 8:
                return self.answer, None, 0
            return None, 'extractor_timeout', 124

        now = time.time()
        with patch.object(self, 'extract', extract), patch.object(learning, 'measure_card', measure_oversized_fixture):
            for elapsed in (0, 30, 150, 750):
                with patch.object(time, 'time', return_value=now + elapsed):
                    for _ in order:
                        with self.assertRaises(OSError):
                            self.worker_pass()
                    self.assertEqual(self.worker_pass()['remaining'], int(elapsed != 750))
                    self.assertEqual(self.worker_pass()['remaining'], int(elapsed != 750))
        self.assertEqual(counts, Counter({**dict.fromkeys(order, 8), 'split': 1}))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            generation, = store.generation_records()
            self.assertTrue(generation['targetPath'].endswith('/part.md'))

    def test_p17_p23_p28_before_judge_writer_failures_reuse_the_same_answer(self):
        from memvane.wiki.pipeline import api as pipeline

        judged = self.observe_dedup_judges()
        cases = (
            ('P17', card_writer.cp, 'card_write_lock', OSError('cannot open card lock'), 'card_write_lock_acquire_failed'),
            ('P23-managed', card_writer, 'safe_managed_dir', None, 'unsafe_managed_path'),
            ('P23-compile', card_writer.qmd_config, 'compile_dir', None, 'unsafe_compile_path'),
            ('P28-migration', card_writer, '_migration_pending', True, 'pipeline_migration_pending'),
            ('P28-refresh', card_writer.yaml_scalars, 'unresolved_pending_refreshes_strict', None, 'pending_refresh_unknown'),
        )
        for index, (cell, target, method, condition, reason) in enumerate(cases, 1):
            with self.subTest(cell=cell):
                self.edit(f'Changed source for {cell}.\n')
                self.answer = {'candidates': [{'title': f'Route {index}', 'summary': 'Synthetic route.'}]}
                answers = []

                def unavailable(*args, **kwargs):
                    injection = {'side_effect': condition} if isinstance(condition, Exception) else {'return_value': condition}
                    with patch.object(target, method, **injection):
                        result = self.real_writer(*args, **kwargs)
                    answers.append(result['reason'])
                    return result

                self.writer = unavailable
                ids = []
                for _ in range(3 if cell == 'P17' else 1):
                    self.assertEqual(self.worker_pass()['remaining'], 1)
                    with pipeline.open_pipeline(self.root, readonly=True) as store:
                        source, = store.queued_jobs('source')
                        ids.append(source['jobId'])
                        self.assertEqual(len(store.generation_records()), index - 1)
                self.assertEqual(len(set(ids)), 1)
                self.assertEqual(answers, [reason] * len(ids))
                self.assertEqual(len(judged), index - 1)
                self.writer = self.real_writer
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(len(self.calls), index)
                self.assertEqual(len(judged), index)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(len(store.generation_records()), index)

    def test_p17_lock_acquisition_recovery_does_not_rerun_a_finished_sibling(self):
        from memvane.wiki.pipeline import api as pipeline

        self.config['compile']['verify']['enabled'] = True
        judged = self.observe_dedup_judges()
        self.edit()
        self.answer = {'candidates': [{'title': title, 'summary': 'Synthetic route.'} for title in ('Canoe', 'Kayak')]}
        writes = []

        def write(root, candidate, **kwargs):
            writes.append(candidate['title'])
            if candidate['title'] == 'Kayak':
                with patch.object(card_writer.cp, 'card_write_lock', side_effect=OSError('lock acquisition')):
                    return self.real_writer(root, candidate, **kwargs)
            return self.real_writer(root, candidate, **kwargs)

        self.writer = write
        for _ in range(3):
            self.assertEqual(self.worker_pass()['remaining'], 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            completed, = store.generation_records()
            pending, = store.queued_jobs('source')
        self.assertEqual(writes, ['Canoe', 'Kayak', 'Kayak', 'Kayak'])
        self.assertEqual(judged, [completed['targetPath']])
        self.assertTrue(pending['jobId'])
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((len(store.generation_records()), len(store.open_verify_jobs())), (2, 2))
            self.assertIn(completed, store.generation_records())
        self.assertEqual([Path(path).stem for path in judged], ['canoe', 'kayak'])
        self.assertEqual((self.calls, self.settled()), ([SOURCE], {}))

    def test_p30_writer_wait_is_durable_through_four_attempts(self):
        from memvane.wiki.pipeline import api as pipeline

        event = self.edit()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route.'}]}
        writer_calls = []

        def broken(*args, **kwargs):
            writer_calls.append(1)
            return None

        self.writer = broken
        start = float(int(time.time()) + 1)  # Whole seconds: the added waits compare exactly.
        source_id = None
        for index, seconds in enumerate((0, 30, 150), 1):
            with patch.object(time, 'time', return_value=start + seconds):
                result = self.selected_pass()
                self.assertEqual(len(writer_calls), index)
                due = start + (30, 150, 750)[index - 1]
                self.assertEqual((result['reason'], result['nextDue']), ('writer_retry_wait', due))
                self.assertEqual(self.selected_pass()['nextDue'], due)
                self.assertEqual(len(writer_calls), index)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    job, = store.queued_jobs('source')
                    source_id = source_id or job['jobId']
                    self.assertEqual(job['jobId'], source_id)
        with patch.object(time, 'time', return_value=start + 750):
            with patch.object(refresh_settlement, 'settle', return_value=False) as settle:
                self.assertEqual(self.worker_pass()['remaining'], 1)
                settle.assert_called_once()
            self.assertEqual(len(writer_calls), 4)
            self.assertEqual(self.selected_pass()['state'], 'drained')
            self.assertEqual(len(writer_calls), 4)
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertEqual(self.settled()[event['eventId']]['reason'], 'writer_process_failed')

    def test_p21_response_rejection_reextracts_only_the_remaining_slot(self):
        self.writer = self.real_writer
        for index, candidate in enumerate(({'title': 'Canoe'}, {}), 1):
            with self.subTest(candidate=candidate):
                self.edit(f'Source revision for rejection {index}.\n')
                count = len(self.calls)
                self.answer = {'candidates': [candidate]}
                self.assertEqual(self.worker_pass()['remaining'], 1)
                self.answer = {'candidates': [{'title': f'Canoe {index}', 'summary': 'Synthetic route summary.'}]}
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.calls[count:], [SOURCE, SOURCE])
                self.assertTrue((self.root / f'.memvane/wiki/concepts/canoe-{index}.md').is_file())
                self.assertEqual(self.settled(), {})

    def test_p22_response_rejection_settles_and_cannot_bill_a_third_generation(self):
        self.writer = self.real_writer
        variants = ({'title': 'Canoe'}, {'summary': 'Synthetic route summary.'})
        for index, second in enumerate(variants, 1):
            with self.subTest(second=second):
                event = self.edit(f'Source revision for terminal rejection {index}.\n')
                count = len(self.calls)
                self.answer = {'candidates': [{'title': 'Canoe'}]}
                self.assertEqual(self.worker_pass()['remaining'], 1)
                self.answer = {'candidates': [second]}
                for _ in range(3):
                    self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.calls[count:], [SOURCE, SOURCE])
                self.assertEqual(self.settled()[event['eventId']]['reason'], 'writer_response_rejected')

    def test_p22_only_a_new_source_revision_or_a_manual_request_reopens_settled_work(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.edit()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Original proof.'}]}
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 0)
        target = '.memvane/wiki/concepts/canoe.md'
        self.assertTrue((self.root / target).exists())
        for restart in ('new_revision', 'manual'):
            with self.subTest(restart=restart):
                event = self.edit(f'Changed revision for {restart}.\n')
                before = len(self.calls)
                self.reject_two_compile_answers()
                self.assertEqual(self.settled()[event['eventId']]['reason'], 'writer_response_rejected')
                self.assertEqual(self.calls[before:], [SOURCE, SOURCE])
                self.answer = {'candidates': [{'title': f'New proof {restart}', 'summary': 'Valid output after recovery.'}]}
                if restart == 'new_revision':
                    self.edit('A new revision can be extracted.\n')
                else:
                    self.assertEqual(verify.enqueue_manual_recompile(self.root, self.config, target)['status'], 'queued')
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.calls[before:], [SOURCE] * 3)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.queued_jobs('source'), [])
        self.assertEqual(len(self.calls), 7)

    def reject_two_compile_answers(self):
        self.answer = {'candidates': [{'title': 'Canoe'}]}
        self.assertEqual(self.worker_pass()['remaining'], 1)
        self.answer = {'candidates': [{'summary': 'No title in this extractor answer.'}]}
        for _ in range(3):
            self.assertEqual(self.worker_pass()['remaining'], 0)

    def test_p24_invalidation_crash_reuses_the_rejected_answer_only_before_commit(self):
        from memvane.wiki.pipeline import api as pipeline

        invalidate = backfill_work.CompileWork.invalidate
        for index, after_commit in enumerate((False, True), 1):
            with self.subTest(after_commit=after_commit):
                self.edit(f'Revision {index} for invalidation fault.\n')
                self.answer = {'candidates': [{'title': f'Route {index}'}]}
                outcomes = []

                def write(*args, **kwargs):
                    result = self.real_writer(*args, **kwargs)
                    outcomes.append(result['action'])
                    return result

                def interrupt(work, *args):
                    if after_commit:
                        invalidate(work, *args)
                    raise OSError('invalidation boundary')

                self.writer = write
                started = len(self.calls)
                now = time.time()
                with patch.object(backfill_work.CompileWork, 'invalidate', interrupt), \
                        patch.object(time, 'time', return_value=now):
                    with self.assertRaises(OSError):
                        self.worker_pass()
                self.answer['candidates'][0]['summary'] = 'A safe synthetic route.'
                with patch.object(time, 'time', return_value=now + 30):
                    if not after_commit:
                        self.assertEqual(self.worker_pass()['remaining'], 1)
                        self.assertEqual(self.calls[started:], [SOURCE])
                    self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.calls[started:], [SOURCE, SOURCE])
                self.assertEqual(outcomes, ['rejected'] * (1 if after_commit else 2) + ['created'])
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(len(store.generation_records()), index)

    def test_p24_failed_terminal_refresh_commit_retries_only_settlement(self):
        event = self.edit()
        self.answer = {'candidates': [{'title': 'Missing summary'}]}
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 1)
        with patch.object(refresh_settlement, 'settle', return_value=False) as settle:
            self.assertEqual(self.worker_pass()['remaining'], 1)
            settle.assert_called_once()
        self.assertEqual(self.calls, [SOURCE, SOURCE])
        self.writer = lambda *_args, **_kwargs: self.fail('terminal answer reached the writer again')
        self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual(self.calls, [SOURCE, SOURCE])
        self.assertEqual(self.settled()[event['eventId']]['reason'], 'writer_response_rejected')

    def test_p29_structured_writer_failures_finish_on_fourth_try_or_reuse_saved_answer(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        for index, succeeds in enumerate((False, True), 1):
            with self.subTest(succeeds=succeeds):
                event = self.edit(f'Writer failure fixture {index}.\n')
                self.answer = {'candidates': [{'title': f'Route {index}', 'summary': 'Synthetic route.'}]}
                self.writer = self.real_writer
                now = time.time()
                with patch.object(verify, 'publish_first_card', return_value=False) as write:
                    for elapsed in ((0,) if succeeds else (0, 30, 150, 750)):
                        with patch.object(time, 'time', return_value=now + elapsed):
                            status = self.worker_pass()
                    self.assertEqual(write.call_count, 1 if succeeds else 4)
                if succeeds:
                    self.assertEqual(status['remaining'], 1)
                    with patch.object(time, 'time', return_value=now + 30):
                        self.assertEqual(self.worker_pass()['remaining'], 0)
                else:
                    self.assertEqual(status['remaining'], 0)
                    self.assertEqual(self.settled()[event['eventId']]['reason'], 'writer_write_failed')
                self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.calls, [SOURCE] * index)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(len(store.generation_records()), int(succeeds))

    def test_p29_writer_history_and_replacement_render_failures_reuse_saved_answers(self):
        from memvane.wiki.pipeline import api as pipeline

        self.config['compile']['verify']['enabled'] = True
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route.'}]}
        scenarios = (('history_row_incompatible', 'public_history'),
                     ('replacement_render_failed', 'compose_generated_card'))
        for count, (reason, method) in enumerate(scenarios, 1):
            with self.subTest(reason=reason):
                self.edit(f'Source edit for {reason}.\n')
                outcomes = []

                def write(*args, **kwargs):
                    with patch.object(card_writer, method, return_value=None):
                        result = self.real_writer(*args, **kwargs)
                    outcomes.append((result['action'], result['reason']))
                    return result

                self.writer = write
                now = time.time()
                with patch.object(time, 'time', return_value=now):
                    self.assertEqual(self.worker_pass()['remaining'], 1)
                self.assertEqual(outcomes, [('write-failed', reason)])
                self.writer = self.real_writer
                with patch.object(time, 'time', return_value=now + 30):
                    self.assertEqual(self.worker_pass()['remaining'], 0)
                self.assertEqual(self.calls, [SOURCE] * count)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(len(store.generation_records()), count)

    def test_p25_changed_answer_does_not_enqueue_a_replacement_for_published_sibling(self):
        from memvane.learning import api as learning
        from memvane.wiki.pipeline import api as pipeline

        self.config['compile']['verify']['enabled'] = True
        self.edit()
        sibling = {'title': 'Canoe', 'summary': 'Synthetic route summary.'}
        original = {'title': 'Kayak', 'summary': 'Oversized original.'}
        self.answer = {'candidates': [sibling, original]}
        calls = []

        def extract(_argv, payload, _timeout, _root):
            split = 'split' in payload
            calls.append(split)
            if split:
                return {'candidates': [{'title': 'Part', 'summary': 'Valid at the precheck.'}]}, None, 0
            return self.answer, None, 0

        def writer(root, candidate, *, check=False, final_reason=None):
            if final_reason == 'split_part_over_budget' and not check:
                candidate = {key: value for key, value in candidate.items() if key != 'summary'}
            return self.real_writer(root, candidate, check=check, final_reason=final_reason)

        self.writer = writer
        with patch.object(self, 'extract', extract), patch.object(learning, 'measure_card', measure_oversized_fixture):
            self.assertEqual(self.worker_pass()['remaining'], 1)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                published, = store.generation_records()
                pending, = store.open_verify_jobs()
            sibling['summary'] = 'Changed wording for the same durable route.'
            original['title'] = 'Raft'
            self.assertEqual(self.worker_pass()['remaining'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual([row for row in store.generation_records()
                              if row['targetPath'] == published['targetPath']], [published])
            self.assertEqual([row for row in store.open_verify_jobs()
                              if row['payload']['targetPath'] == published['targetPath']], [pending])
            self.assertEqual(sorted(row['targetPath'].rsplit('/', 1)[-1] for row in store.generation_records()),
                             ['canoe.md', 'raft.md'])
        self.assertEqual(calls, [False, True, False])

    def test_p35_same_answer_siblings_still_enqueue_a_replacement(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.config['compile']['verify']['enabled'] = True
        self.edit()
        self.writer = self.real_writer
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': summary} for summary in
                                      ('First description.', 'Second description.')]}
        self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual(self.worker_pass()['remaining'], 0)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            generations = store.generation_records()
            review, replace = store.open_verify_jobs()
        self.assertEqual([row['action'] for row in generations], ['created', 'updated'])
        self.assertEqual(len({row['targetPath'] for row in generations}), 1)
        self.assertEqual((review['payload']['kind'], replace['payload']['kind']), ('review', 'replace'))
        self.assertEqual(self.calls, [SOURCE])
        verified = {'verdict': 'pass', 'claims': [{'claim': 'synthetic route', 'sourcePath': SOURCE,
                                                 'supported': True, 'quote': 'Synthetic source'}]}
        with patch.object(engines, 'run_extractor', return_value=(verified, None, 0)) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            verify.run(self.root, self.config, self.config['compile'])
        paid.assert_called_once()
        self.assertIn('Second description.', paid.call_args.args[1]['card']['content'])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.open_verify_jobs(), [])
            self.assertEqual((store.verify_job(review['jobId'])['reason'], store.verify_job(replace['jobId'])['reason']),
                             ('superseded', 'verified'))
        self.assertIn('status: verified', (self.root / review['payload']['targetPath']).read_text(encoding='utf-8'))

    def test_compile_verified_refresh_keeps_the_approved_image_on_inconclusive(self):
        self.check_compile_replacement('verified')

    def test_compile_replacement_supersedes_an_unpaid_followup(self):
        self.check_compile_replacement('unpaid_followup')

    def test_compile_replacement_supersedes_a_saved_pass_followup(self):
        self.check_compile_replacement('saved_pass')

    def test_compile_replacement_supersedes_a_saved_negative_followup(self):
        self.check_compile_replacement('saved_negative')

    def check_compile_replacement(self, case):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.config['compile']['verify']['enabled'] = True
        self.writer = self.real_writer
        self.edit()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Original synthetic proof.'}]}
        self.assertEqual(self.worker_pass()['remaining'], 0)
        target = self.root / '.memvane/wiki/concepts/canoe.md'
        revised = 'Synthetic source with a newer decision.\n'
        replies = ['pass', 'inconclusive'] if case == 'verified' else ['inconclusive', 'pass']
        if case.startswith('saved'):
            replies.insert(1, 'pass' if case == 'saved_pass' else 'fail')
        answers = iter(replies)
        calls = []

        def provider(_argv, *, input, **_kwargs):
            request = json.loads(input)
            verdict = next(answers)
            calls.append(verdict)
            if case.startswith('saved') and len(calls) == 2:
                (self.root / SOURCE).write_text(revised, encoding='utf-8')
            raw = {'verdict': verdict, 'claims': [{'claim': 'source', 'sourcePath': SOURCE,
                   'supported': verdict == 'pass', 'quote': 'Synthetic source'}],
                   'reasons': ['insufficient_evidence'] if verdict == 'inconclusive' else [],
                   '_qmd': {'verifyInvocation': engines.planned_verify_invocation(request['engine'], request)}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(raw), stderr='')

        with patch('memvane.runtime.api.provider_run', side_effect=provider) as paid:
            verify.run(self.root, self.config, self.config['compile'])
            before = target.read_bytes()
            if case.startswith('saved'):
                verify.run(self.root, self.config, self.config['compile'])
            self.edit(revised)
            self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Replacement synthetic proof.'}]}
            self.assertEqual(self.worker_pass()['remaining'], 0)
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                replacement, = [row for row in store.open_verify_jobs() if row['payload']['kind'] == 'replace']
                self.assertIsNotNone(store.job_blob('verify', replacement['jobId']))
            self.assertEqual(target.read_bytes(), before)
            for _ in range(3):
                verify.run(self.root, self.config, self.config['compile'])
            self.assertEqual(paid.call_count, len(replies))
        self.assertEqual((self.calls, calls, self.queued()), ([SOURCE, SOURCE], replies, []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.open_verify_jobs(), [])
            settled = store.verify_job(replacement['jobId'])
            self.assertEqual((settled['state'], settled['reason']),
                             ('done', 'kept' if case == 'verified' else 'verified'))
            self.assertFalse(any(row['payload'].get('event') == 'wiki.verify.transition'
                                 for row in store.query_audit('verify_log')))
        if case == 'verified':
            self.assertEqual(target.read_bytes(), before)
        else:
            self.assertIn('Replacement synthetic proof.', target.read_text(encoding='utf-8'))
        self.assertIn('status: verified', target.read_text(encoding='utf-8'))

    def test_a_corrupt_compile_checkpoint_settles_only_its_source_without_another_paid_call(self):
        self.check_corrupt_compile_checkpoint(malformed_state=False)

    def test_a_malformed_checkpoint_state_does_not_block_source_discovery_or_retention(self):
        self.check_corrupt_compile_checkpoint(malformed_state=True)

    def check_corrupt_compile_checkpoint(self, *, malformed_state):
        from memvane.wiki.pipeline import api as pipeline

        event = self.edit()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route summary.'}]}
        self.writer = lambda *_args, **_kwargs: None
        self.assertEqual(self.worker_pass()['remaining'], 1)
        with pipeline.open_pipeline(self.root) as store:
            checkpoint, = store._conn.execute('SELECT binding_digest FROM backfill_checkpoints')
            key = checkpoint['binding_digest']
            row = store.backfill_checkpoint(key)
            if malformed_state:
                with store._write_tx() as cur:
                    cur.execute('UPDATE backfill_checkpoints SET state_json=? WHERE binding_digest=?', ('{', key))
                self.assertFalse(store.has_waiting_work())
                self.assertIsNone(store.compile_writer_due(row['state']['binding']['sourceJobId'],
                                                           {'contentRevision': row['state']['binding']['cohort'][2],
                                                            'selectedRoute': row['state']['binding']['cohort'][1]},
                                                           time.time()))
                self.assertEqual(store.prune_terminal(time.time_ns() + 31 * 86400 * 10**9)['backfillCheckpoints'], 0)
            else:
                store.put_backfill_checkpoint(key, row['state'], row['raw'], b'{}')
        next_source = 'docs/next.md'
        self.project.write_note(next_source, 'Another durable decision.\n')
        self.assertIsNotNone(wiki_freshness.record_pending_refresh(self.root, next_source, 'claude'))
        self.answer = {'candidates': [{'title': 'Next', 'summary': 'Another synthetic route.'}]}
        self.writer = self.real_writer
        self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual(self.calls, [SOURCE, next_source])
        self.assertEqual(self.settled()[event['eventId']]['reason'], 'compile_checkpoint_corrupt')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.backfill_checkpoint(key))
            self.assertEqual(len(store.generation_records()), 1)

    def test_p31_recovers_the_effect_of_a_writer_whose_response_was_lost(self):
        from memvane.wiki.pipeline import api as pipeline

        self.config['compile']['verify']['enabled'] = True
        self.edit()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route summary.'}]}
        writer_calls = []

        def interrupted(*args, **kwargs):
            writer_calls.append(1)
            self.assertEqual(self.real_writer(*args, **kwargs)['action'], 'created')
            raise SystemExit('lost the writer result after commit')

        self.writer = interrupted
        now = time.time()
        with patch.object(time, 'time', return_value=now):
            with self.assertRaises(SystemExit):
                self.worker_pass()
        with patch.object(time, 'time', return_value=now + 30):
            result = self.worker_pass()
            self.assertEqual((result['remaining'], result['verifyQueued']), (0, 1))
        self.assertEqual((writer_calls, self.calls, self.queued()), ([1], [SOURCE], []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(len(store.generation_records()), 1)
            self.assertEqual(len(store.open_verify_jobs()), 1)
        self.assertEqual(self.settled(), {})

    def test_p30_judge_runs_only_in_four_writer_reservations(self):
        self.check_judge_writer_reservations(before_writer=False)

    def test_p30_owner_exit_after_reservation_keeps_the_slot(self):
        self.check_judge_writer_reservations(before_writer=True)

    def check_judge_writer_reservations(self, *, before_writer):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        event = self.edit()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route summary.'}]}

        def link_loses_writer_result(*args, **kwargs):
            outcome = self.real_writer(*args, **kwargs)
            self.assertEqual((outcome['action'], outcome['reason']), ('rejected', 'card_write_lock_unavailable'))
            return None

        self.writer = link_loses_writer_result
        judged = self.observe_dedup_judges(pairs=2)
        now = time.time()
        saved = backfill_work.CompileWork._save

        def stop_after_reservation(work):
            saved(work)
            if work.state.get('writerAttempts'):
                raise SystemExit('reservation committed before writer')

        with patch.object(verify, 'publish_first_card', side_effect=OSError('writer process exited')) as broken:
            if before_writer:
                with patch.object(backfill_work.CompileWork, '_save', stop_after_reservation), \
                        patch.object(time, 'time', return_value=now), self.assertRaises(SystemExit):
                    self.worker_pass()
                broken.assert_not_called()
                self.assertEqual(judged, [])
            for index, elapsed in enumerate((0, 30, 150, 750)):
                with patch.object(time, 'time', return_value=now + elapsed):
                    report = self.worker_pass()
                self.assertEqual(report['remaining'], int(index < 3))
                self.assertEqual(len(judged), 2 * (index + 1 - int(before_writer)))
            self.assertEqual(self.worker_pass()['remaining'], 0)
            self.assertEqual(broken.call_count, 4 - int(before_writer))
        self.assertEqual((self.calls, self.queued()), ([SOURCE], []))
        self.assertEqual(self.settled()[event['eventId']]['reason'], 'writer_process_failed')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((store.generation_records(), store.open_verify_jobs()), ([], []))

    def test_p30_p31_interrupted_writer_without_a_publish_effect_waits_and_retries(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.config['compile']['semanticDedup']['enabled'] = True
        self.config['compile']['verify']['enabled'] = True
        self.edit()
        peer = self.project.write_note('.memvane/wiki/concepts/peer.md', '# Peer\nUnrelated decision.\n')
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route summary.'}]}
        self.writer = self.real_writer
        judge_calls = []
        generate = self.extract

        def extract(*args):
            if args[1].get('task') == 'dedup':
                judge_calls.append(1)
                return {'verdict': 'distinct', 'reason': 'distinct decisions'}, None, 0
            return generate(*args)

        now = time.time()
        with patch.object(self, 'extract', extract), patch.object(card_writer, 'query_wiki_candidates', return_value=[(peer, .8)]):
            with patch.object(time, 'time', return_value=now), \
                    patch.object(verify, 'publish_first_card', side_effect=SystemExit('writer lost just before publish')):
                with self.assertRaises(SystemExit):
                    self.worker_pass()
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertEqual((store.generation_records(), store.open_verify_jobs()), ([], []))
            with patch.object(time, 'time', return_value=now + 29):
                self.assertEqual(self.selected_pass()['nextDue'], now + 30)
            self.assertEqual((self.calls, len(judge_calls)), ([SOURCE], 1))
            with patch.object(time, 'time', return_value=now + 30):
                self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual((self.calls, len(judge_calls), self.settled()), ([SOURCE], 2, {}))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((len(store.generation_records()), len(store.open_verify_jobs())), (1, 1))

    def test_p33_p34_each_sibling_has_its_own_bounded_judge_retries(self):
        from collections import Counter
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.config['compile']['verify']['enabled'] = True
        self.edit()
        self.writer = self.real_writer
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic canoe route.'},
                                      {'title': 'Kayak', 'summary': 'Synthetic kayak route.'}]}
        judged = self.observe_dedup_judges(pairs=2)
        writes = Counter()
        publish = verify.publish_first_card

        def fail_after_judge(root, wiki, job, *args, **kwargs):
            target = job['targetPath']
            writes[target] += 1
            if writes[target] < 4:
                raise OSError('card write after judge')
            return publish(root, wiki, job, *args, **kwargs)

        now = time.time()
        with patch.object(verify, 'publish_first_card', fail_after_judge):
            for elapsed in (0, 30, 150, 750, 780, 900, 1500):
                with patch.object(time, 'time', return_value=now + elapsed):
                    result = self.worker_pass()
        self.assertEqual(result['remaining'], 0)
        self.assertEqual((self.calls, sorted(writes.values()), Counter(judged)),
                         ([SOURCE], [4, 4], Counter({target: 2 * count for target, count in writes.items()})))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((len(store.generation_records()), len(store.open_verify_jobs())), (2, 2))
        self.assertEqual((self.queued(), self.settled()), ([], {}))

    def test_p33_pre_judge_path_refusal_preserves_the_failed_writer_attempts(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.config['compile']['semanticDedup']['enabled'] = True
        event = self.edit()
        peer = self.project.write_note('.memvane/wiki/concepts/peer.md', '# Peer\nUnrelated decision.\n')
        self.writer = self.real_writer
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic canoe route.'}]}
        judge_calls = []
        generation = self.extract

        def extract(*args):
            if args[1].get('task') == 'dedup':
                judge_calls.append(1)
                return {'verdict': 'distinct', 'reason': 'different decisions'}, None, 0
            return generation(*args)

        now = time.time()
        with patch.object(card_writer, 'query_wiki_candidates', return_value=[(peer, 0.8)]), \
                patch.object(self, 'extract', extract), \
                patch.object(verify, 'publish_first_card', side_effect=OSError('after judge')) as write:
            for elapsed in (0, 30, 150, 750):
                with patch.object(time, 'time', return_value=now + elapsed):
                    if elapsed == 30:
                        with patch.object(card_writer, 'safe_managed_dir', return_value=None):
                            self.assertEqual(self.worker_pass()['remaining'], 1)
                        self.assertEqual((len(judge_calls), write.call_count), (1, 1))
                    result = self.worker_pass()
                    self.assertEqual(result['remaining'], int(elapsed != 750))
            self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual((self.calls, len(judge_calls), write.call_count), ([SOURCE], 4, 4))
        self.assertEqual(self.settled()[event['eventId']]['reason'], 'writer_write_failed')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((store.generation_records(), store.open_verify_jobs()), ([], []))

    def test_p26_waits_for_managed_path_repair_without_reextracting(self):
        self.edit()
        judged = self.observe_dedup_judges()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Synthetic route summary.'}]}
        now = time.time()
        self.writer = lambda *_args, **_kw: None
        with patch.object(time, 'time', return_value=now):
            self.assertEqual(self.selected_pass()['reason'], 'writer_retry_wait')
        outside = self.tmp / 'outside-compile'
        outside.mkdir()
        saved = self.compile_dir.with_name('compile-saved')
        self.compile_dir.rename(saved)
        self.compile_dir.symlink_to(outside, target_is_directory=True)
        try:
            self.assertEqual(self.selected_pass(), {'state': 'deferred', 'reason': 'compile_paths_unavailable'})
            self.assertEqual(self.calls, [SOURCE])
            self.assertEqual(judged, [])
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            self.compile_dir.unlink()
            saved.rename(self.compile_dir)
        self.writer = self.real_writer
        with patch.object(time, 'time', return_value=now + 30):
            self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((self.calls, self.queued(), self.settled()), ([SOURCE], [], {}))
        self.assertEqual([Path(path).stem for path in judged], ['canoe'])

    def test_p27_p32_restarted_dispatcher_reuses_the_writer_checkpoint_after_path_repair(self):
        from memvane.app import runtime_dispatch
        from memvane.runtime import api as runtime, runtime_work
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.verify import api as verify

        self.edit()
        self.answer = {'candidates': [{'title': 'Canoe', 'summary': 'Writer has a saved answer.'}]}
        self.writer = self.real_writer
        judged = self.observe_dedup_judges()
        now = time.time()
        with patch.object(verify, 'publish_first_card', return_value=False), \
                patch.object(time, 'time', return_value=now):
            self.assertEqual(self.selected_pass()['reason'], 'writer_retry_wait')
        self.assertEqual(len(judged), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            source, = store.queued_jobs('source')
            key, = (row[0] for row in store._conn.execute('SELECT binding_digest FROM backfill_checkpoints'))
            saved_answer = store.backfill_checkpoint(key)
        runtime_root = self.tmp / 'compile-path-wake'
        runtime_root.mkdir(mode=0o700)
        queue = runtime.wake_queue(runtime_root)
        target = {'project': str(self.root), 'terminal': False}
        target.update({name: target.get(name) for name in runtime_dispatch.STABLE_TARGET_FIELDS})
        self.assertEqual(queue.offer('laya-compile', str(self.root), now=now + 30), 'queued')
        original, = queue.pending()
        checked = []
        stalls = []

        def execute(row):
            return bool(runtime_dispatch._run_target(row['kind'], row['target'], target, row['leaseFd']))

        def child(*_args, **_kwargs):
            result = self.selected_pass()
            checked.append((result['state'], result.get('reason')))
            return SimpleNamespace(returncode=0, stdout=json.dumps(result).encode('utf-8'), stderr=b'')

        def dispatch(restarted, elapsed):
            with patch.object(time, 'time', return_value=now + elapsed):
                return runtime_work.drain(restarted, execute=execute, ready=lambda: True, clock=lambda: 0,
                                          wall=lambda: now + elapsed, max_runs=1,
                                          on_stall=lambda *_args, **_kwargs: stalls.append(1))

        outside = self.tmp / 'unsafe-compile-wake'
        outside.mkdir()
        saved = self.compile_dir.with_name('saved-compile-wake')
        self.compile_dir.rename(saved)
        self.compile_dir.symlink_to(outside, target_is_directory=True)
        try:
            with patch.object(runtime, 'background_bundle', return_value=SimpleNamespace(entry=lambda *args: args)), \
                    patch.object(runtime_dispatch, '_run_child', side_effect=child), \
                    patch.object(runtime_dispatch, 'resolve', return_value=target):
                for elapsed, due in ((30, 330), (329, 330), (330, 630), (400, 700)):
                    restarted = runtime.wake_queue(runtime_root)
                    if elapsed == 400:
                        for _ in range(2):
                            restarted.offer('laya-compile', str(self.root), now=now + elapsed, pull_due=True)
                    else:
                        restarted.offer('laya-compile', str(self.root), now=now + elapsed)
                    dispatch(restarted, elapsed)
                    wake, = restarted.pending()
                    self.assertEqual((wake['id'], wake['due'], wake['attempts']), (original['id'], now + due, 0))
                self.assertEqual(checked, [('deferred', 'compile_paths_unavailable')] * 3)
                self.assertEqual((self.calls, len(judged), stalls, list(outside.iterdir())), ([SOURCE], 1, [], []))
                self.compile_dir.unlink()
                saved.rename(self.compile_dir)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    self.assertEqual(store.backfill_checkpoint(key), saved_answer)
                    self.assertEqual(store.queued_jobs('source'), [source])
                restarted = runtime.wake_queue(runtime_root)
                for _ in range(2):
                    restarted.offer('laya-compile', str(self.root), now=now + 401, pull_due=True)
                wake, = restarted.pending()
                self.assertEqual((wake['id'], wake['due']), (original['id'], now + 401))
                dispatch(restarted, 401)
                self.assertEqual((checked[-1], len(checked), restarted.pending()), (('drained', None), 4, []))
        finally:
            if self.compile_dir.is_symlink():
                self.compile_dir.unlink()
                saved.rename(self.compile_dir)
        self.assertEqual((self.calls, len(judged), self.queued(), self.settled(), stalls), ([SOURCE], 2, [], {}, []))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertIsNone(store.backfill_checkpoint(key))
            self.assertEqual(len(store.generation_records()), 1)

    def test_f16_selected_compile_drains_the_wake_while_a_refresh_waits_for_quota(self):
        self.edit()
        now = time.time()
        calls = []

        def extract(_argv, payload, _timeout, _root):
            calls.append(payload['engine'])
            if len(calls) == 1:
                return quota_result(self.root, {'code': 'usage_limit_reached', 'resetAt': now + 60})
            return {'candidates': []}, None, 0

        with patch.object(self, 'extract', extract), patch.object(time, 'time', return_value=now):
            for _ in range(2):
                result = self.selected_pass()
                self.assertEqual((result['state'], result['reason'], result['nextDue']),
                                 ('drained', 'provider_limit', now + 60))
            self.assertEqual(calls, ['claude'])
            self.assertEqual(self.settled(), {})
        with patch.object(self, 'extract', extract), patch.object(time, 'time', return_value=now + 60):
            self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(calls, ['claude', 'claude'])
        self.assertEqual(self.queued(), [])

    def test_f16_a_new_selected_edit_probes_an_exhausted_quota_gate(self):
        self.edit()
        second = 'docs/new-route.md'
        calls = []
        now = time.time()
        recovered = False

        def extract(_argv, payload, _timeout, _root):
            calls.append(payload['source']['path'])
            if not recovered:
                return quota_result(self.root, {'code': 'usage_limit_reached'})
            return {'candidates': []}, None, 0

        with patch.object(self, 'extract', extract), \
                patch.object(time, 'time', side_effect=lambda: now):
            for delay in (600, 1200, 2400, 4800, 7200, 86400):
                self.assertEqual(self.selected_pass()['state'], 'drained')
                now += delay
            self.assertEqual(calls, [SOURCE] * 6)
            self.assertIsNone(self.selected_pass()['nextDue'])
            self.assertEqual(calls, [SOURCE] * 6)

            self.project.write_note(second, 'A distinct edited source.\n')
            self.assertIsNotNone(wiki_freshness.record_pending_refresh(self.root, second, 'claude'))
            pending = wiki_freshness.unresolved_pending_refreshes_strict(self.root)
            plan = execution.work_availability(self.root, self.config, pending)
            self.assertEqual((plan['runnable']['refresh'], plan['quotaOnly']['source']), (1, 1))
            recovered = True
            self.selected_pass()
            self.selected_pass()

        self.assertEqual(calls, [SOURCE] * 6 + [second, SOURCE])
        self.assertEqual(self.queued(), [])
        self.assertEqual(engines.provider_limits(self.root), {})

    def test_queued_reedit_probes_only_for_a_new_source_proof(self):
        from memvane.wiki.pipeline import api as pipeline

        self.edit()
        now = time.time()
        recovered = False

        def extract(_argv, payload, _timeout, _root):
            self.calls.append(payload['source']['path'])
            if not recovered:
                return quota_result(self.root, {'code': 'usage_limit_reached'})
            return {'candidates': []}, None, 0

        def source_counts():
            plan = execution.work_availability(self.root, self.config, ())
            return plan['runnable']['source'], plan['quotaOnly']['source']

        def queued_job():
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                job, = store.queued_jobs('source')
            self.assertEqual(job['state'], 'queued')
            return job['jobId']

        with patch.object(self, 'extract', extract), patch.object(time, 'time', side_effect=lambda: now):
            for delay in (600, 1200, 2400, 4800, 7200, 86400):
                self.assertEqual(self.worker_pass()['remaining'], 1)
                now += delay
            observed = engines.provider_limits(self.root)['claude']
            self.assertIsNone(observed['due'])
            self.assertEqual((source_counts(), len(self.calls)), ((0, 1), 6))
            old_id = queued_job()

            # A new edit event for unchanged bytes replaces the queued job, but cannot consume the gate.
            self.edit()
            self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
            duplicate_id = queued_job()
            self.assertNotEqual(duplicate_id, old_id)
            self.assertEqual(source_counts(), (1, 0))
            self.assertEqual(self.worker_pass()['remaining'], 1)
            self.assertEqual((queued_job(), source_counts(), len(self.calls)), (duplicate_id, (0, 1), 6))
            self.assertEqual(engines.provider_limits(self.root)['claude']['observedNs'], observed['observedNs'])

            self.edit('New bytes for the same queued source.\n')
            self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
            self.assertNotEqual(queued_job(), duplicate_id)
            self.assertEqual(source_counts(), (1, 0))
            recovered = True
            self.assertEqual(self.worker_pass()['remaining'], 0)
            self.assertEqual(self.worker_pass()['remaining'], 0)
        self.assertEqual(self.calls, [SOURCE] * 7)
        self.assertEqual(self.queued(), [])
        self.assertEqual(engines.provider_limits(self.root), {})

    def coalescible_source_claim(self):
        from memvane.wiki.pipeline import api as pipeline

        self.edit()
        self.answer = {'candidates': [{'title': 'Route', 'summary': 'A synthetic fact.'}]}
        self.writer = lambda _root, _candidate, **_kwargs: {'action': 'rejected'}
        try:
            self.worker_pass()
        finally:
            self.writer = None
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            older, = store.queued_jobs('source')
        self.assertTrue(older['payload']['partialCompile'])

    def append_new_source_observation(self, text=None):
        from memvane.wiki.pipeline import api as pipeline

        # The producer can enqueue while an older observation is claimed.
        claim = workspace.claim_queue(self.queue)
        rows = workspace.read_queue(claim)
        try:
            self.edit(text)
            self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        finally:
            rows.finish(self.queue, claim, [raw for raw, _ in rows])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            older, newer = store.queued_jobs('source')
        self.assertNotEqual(older['jobId'], newer['jobId'])
        self.assertNotIn('partialCompile', newer['payload'])
        return newer['jobId']

    def test_a_coalesced_source_keeps_its_new_job_id_for_quota(self):
        from memvane.wiki.pipeline import api as pipeline

        self.coalescible_source_claim()
        now = time.time()
        with pipeline.open_pipeline(self.root) as store:
            for delay in (600, 1200, 2400, 4800, 7200, 86400):
                store.note_provider_limit('claude', {'code': 'usage_limit_reached'}, now=now)
                now += delay
        self.assertIsNone(engines.provider_limits(self.root)['claude']['due'])
        newer_id = self.append_new_source_observation('A new input with a different proof.\n')
        self.calls.clear()

        def probe(_argv, payload, _timeout, _root):
            self.calls.append(payload['source']['path'])
            with pipeline.open_pipeline(self.root, readonly=True) as store:
                self.assertTrue(any(key.startswith(f'compile:{newer_id}:')
                                    for key in store.suppression_rows('paid_attempt')))
            return {'candidates': []}, None, 0

        with patch.object(time, 'time', return_value=now), patch.object(self, 'extract', probe):
            self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.calls, [SOURCE])
        self.assertEqual(self.queued(), [])
        self.assertEqual(engines.provider_limits(self.root), {})
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertFalse(any(key.startswith(f'compile:{newer_id}:')
                                 for key in store.suppression_rows('paid_attempt')))

    def test_overflow_source_keeps_its_quota_probe_on_the_next_pass(self):
        from memvane.wiki.pipeline import api as pipeline

        codex_source = 'docs/codex-route.md'
        fresh_source = 'docs/fresh-route.md'
        self.project.write_note(codex_source, 'Runnable while Claude is limited.\n')
        self.project.write_note(fresh_source, 'Fresh input for a Claude probe.\n')
        self.config['compile']['budget']['extractorPerRun'] = 1
        self.config['compile']['extractor']['builtins'] = ['claude', 'codex']

        self.edit()
        self.assertIsNotNone(wiki_freshness.record_pending_refresh(self.root, codex_source, 'codex'))
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 2)
        delays = (600, 1200, 2400, 4800, 7200, 86400)
        observed = time.time() - sum(delays)
        with pipeline.open_pipeline(self.root) as store:
            old, _ = store.queued_jobs('source')
            for delay in delays:
                store.note_provider_limit('claude', {'code': 'usage_limit_reached'}, now=observed)
                observed += delay
            self.assertIsNone(store.provider_limits()['claude']['due'])
        self.assertIsNotNone(wiki_freshness.record_pending_refresh(self.root, fresh_source, 'claude'))
        self.assertEqual(worker.recover_pending_refreshes(self.root, self.config, self.queue), 1)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            fresh = next(row for row in store.queued_jobs('source') if row['payload']['source']['path'] == fresh_source)

        first = self.worker_pass()
        self.assertEqual((first['processed'], first['remaining'], self.calls), (1, 2, [codex_source]))
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual([(row['jobId'], row['state']) for row in store.queued_jobs('source')],
                             [(fresh['jobId'], 'queued'), (old['jobId'], 'queued')])
        plan = execution.work_availability(self.root, self.config, ())
        self.assertEqual((plan['runnable']['source'], plan['quotaOnly']['source']), (1, 1))

        second = self.worker_pass()
        self.assertEqual((second['processed'], second['remaining'], self.calls),
                         (1, 1, [codex_source, fresh_source]))
        self.assertEqual(engines.provider_limits(self.root), {})
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual([(row['jobId'], row['state']) for row in store.queued_jobs('source')],
                             [(old['jobId'], 'queued')])

    def test_transport_drain_leaves_the_same_source_job_for_its_due_wake(self):
        from memvane.wiki.pipeline import api as pipeline

        self.coalescible_source_claim()
        newer_id = self.append_new_source_observation('A different revision starts its own transport attempt.\n')
        now = time.time()
        calls = []

        def extract(_argv, payload, _timeout, _root):
            calls.append(payload['source']['path'])
            if len(calls) == 1:
                return None, 'extractor_timeout', None
            return {'candidates': []}, None, 0

        with patch.object(self, 'extract', extract), patch.object(time, 'time', return_value=now):
            job_ids = []
            for _ in range(2):
                result = self.selected_pass()
                self.assertEqual((result['state'], result.get('reason'), result.get('nextDue')),
                                 ('drained', 'verify_settlement_wait', now + 30), result)
                with pipeline.open_pipeline(self.root, readonly=True) as store:
                    job, = store.queued_jobs('source')
                    job_ids.append(job['jobId'])
                    self.assertEqual(job['payload']['source']['path'], SOURCE)
                    pending = store.suppression_rows('paid_attempt')
                    self.assertTrue(any(key.startswith(f"compile:{newer_id}:")
                                        for key in pending))
                    self.assertEqual(store.transport_job_wait('source', newer_id, now), (True, now + 30))
            self.assertEqual(job_ids, [newer_id, newer_id])
            self.assertEqual(calls, [SOURCE])
            self.assertEqual(self.settled(), {})
        with patch.object(self, 'extract', extract), patch.object(time, 'time', return_value=now + 30):
            self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(calls, [SOURCE, SOURCE])
        self.assertEqual(self.queued(), [])
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertFalse(any(key.startswith(f'compile:{newer_id}:')
                                 for key in store.suppression_rows('paid_attempt')))

    def worker_pass(self):
        """One worker pass; returns its JSON report."""
        output = io.StringIO()
        patches = [patch.object(engines, 'run_extractor', side_effect=self.extract),
                   patch.object(worker, 'gather_similar_pages', return_value=[]),
                   patch.object(worker, '_run_verify_pass'),
                   patch.object(workspace, 'request_compile')]
        if self.writer is not None:
            patches.append(patch.object(worker, 'compile_candidate', side_effect=self.writer))
        for item in patches:
            item.start()
        try:
            with redirect_stdout(output):
                worker._main_locked(argparse.Namespace(json=True, flush_all=True), self.root,
                                    self.config, self.config['compile'], self.queue, self.bound)
        finally:
            for item in reversed(patches):
                item.stop()
        return json.loads(output.getvalue())

    def selected_pass(self):
        """``selected_execution.run`` with the worker child run in this process."""
        real = execution.subprocess.run

        def child(argv, **kwargs):
            # Only the worker child is replaced; git and every other process run as they are.
            if 'wiki-compile-worker' not in argv:
                return real(argv, **kwargs)
            with patch.object(execution.subprocess, 'run', real):
                report = self.worker_pass()
            return SimpleNamespace(returncode=0, stdout=json.dumps(report), stderr='')
        with patch.object(execution.subprocess, 'run', side_effect=child), \
                patch.object(workspace, 'claim_lifecycle', return_value=None):
            return execution.run(self.root)

    # -- observation ----------------------------------------------------------------
    def audit(self, reason=None):
        from memvane.wiki.pipeline import api as pipeline
        rows = pipeline.log_rows(self.project.root, 'candidate')
        return [row for row in rows if reason is None or row.get('reason') == reason]

    def queued(self):
        return [line for line in pending_text(self.queue).splitlines() if line.strip()]

    def settled(self):
        return _settled(self.root)

    def assert_attempted_once(self, event, *, calls, reason):
        """After several more passes nothing is attempted again and the wake drains."""
        ledger = _event_ids(self.root)
        states = [self.selected_pass()['state'] for _ in range(PASSES)]
        self.assertEqual(states, ['drained'] * PASSES)
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(self.queued(), [])
        self.assertEqual(list(self.settled()), [event['eventId']])
        self.assertEqual(self.settled()[event['eventId']]['reason'], reason)
        # Recall freshness still reads the event as unresolved, and the ledger bytes are as they were.
        self.assertEqual([item['eventId'] for item in wiki_freshness.unresolved_pending_refreshes_strict(self.root)],
                         [event['eventId']])
        self.assertEqual(_event_ids(self.root), ledger)

    # -- the four endings -----------------------------------------------------------
    def test_an_extractor_answer_with_no_candidate_is_paid_for_once(self):
        event = self.edit()
        first = self.selected_pass()
        self.assertEqual((first['state'], len(self.calls)), ('drained', 1))
        self.assert_attempted_once(event, calls=1, reason='not_refreshed')

    def test_a_card_the_writer_does_not_own_is_paid_for_once(self):
        # The writer keeps a card without a managed block: merge-needed, no card written.
        def keep(root, candidate, **_kwargs):
            return {'action': 'merge-needed', 'lint': {'findings': ['managed_section_missing']},
                    'targetPath': '.memvane/wiki/concepts/canoe-route.md',
                    'sourceRevisions': candidate['sourceRevisions'],
                    'sourceRefreshEventId': candidate.get('sourceRefreshEventId')}
        self.writer = keep
        self.answer = {'candidates': [{'title': 'Canoe route', 'summary': 'Synthetic fact',
                                       'targetPath': '.memvane/wiki/concepts/canoe-route.md'}]}
        event = self.edit()
        self.assertEqual((self.selected_pass()['state'], len(self.calls)), ('drained', 1))
        self.assert_attempted_once(event, calls=1, reason='not_refreshed')

    def test_a_secret_rejection_settles_the_exact_refresh_without_another_extraction(self):
        token = 'sk-' + 'synthetic' * 3
        self.answer = {'candidates': [{
            'title': 'Canoe technology ' + token, 'summary': 'Candidate copied ' + token,
            'canonicalKey': token, 'aliases': [token],
            'targetPath': '.memvane/wiki/concepts/canoe-' + token + '.md'}]}
        event = self.edit()
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assert_attempted_once(event, calls=1, reason='writer_secret_rejected')
        self.assertNotIn(token, json.dumps(self.audit()))
        self.assertEqual(list(self.project.wiki.rglob('canoe*.md')), [])

    def test_content_the_verifier_suppressed_is_skipped_once(self):
        event = self.edit()
        body = (self.root / SOURCE).read_text(encoding='utf-8')
        suppressed = worker.wiki_verify.source_body_hash(body)
        with patch.object(worker, 'verify_suppression_hash', return_value=suppressed):
            self.assertEqual(self.selected_pass()['state'], 'drained')
            self.assert_attempted_once(event, calls=0, reason='verify_inconclusive_suppressed')
        self.assertEqual(len(self.audit('verify_inconclusive_suppressed')), 1)

    def test_a_source_that_is_gone_is_looked_at_once(self):
        event = self.edit()
        (self.root / SOURCE).unlink()
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assert_attempted_once(event, calls=0, reason='source_unreadable')
        self.assertEqual(len(self.audit('source_unreadable')), 1)
        self.assertIsNone(self.settled()[event['eventId']]['sourceSha256'])
        # The file coming back is new content: it is attempted.
        (self.root / SOURCE).write_text('Back again.\n', encoding='utf-8')
        self.selected_pass()
        self.assertEqual(len(self.calls), 1)

    # -- what still runs again --------------------------------------------------------
    def finished(self, reason):
        """``process_job_settled`` for a job that ended done and not kept with ``reason``."""
        def ended(root, config, compile_cfg, job, **_kwargs):
            worker.bounded_failure('skipped', job, reason)
            return True, False, []
        with patch.object(worker, 'process_job', side_effect=ended):
            worker.process_job_settled(self.root, self.config, self.config['compile'], {'source': {'path': SOURCE}})
        return {key: value['reason'] for key, value in self.settled().items()}

    def test_a_settlement_names_why_the_event_ended_or_says_not_refreshed(self):
        event = self.edit()
        # A reason that only happened to be the job's last report is not why the event ended.
        for reported in ('cards_per_source_cap', 'selected', 'something_new'):
            self.assertEqual(self.finished(reported), {event['eventId']: 'not_refreshed'}, reported)
        for reported in ('verify_inconclusive_suppressed', 'source_unreadable', 'unknown_host_exhausted',
                         'writer_rejected'):
            self.assertEqual(self.finished(reported), {event['eventId']: reported})

    def test_a_job_that_tried_nothing_of_the_pending_content_settles_nothing(self):
        self.edit()
        for reported in ('initial_backfill_already_settled', 'initial_backfill_source_changed',
                         'invalid_fallback_attempt_receipt', 'delete_proof_invalid', 'source_reappeared'):
            self.assertEqual(self.finished(reported), {}, reported)

    def test_an_event_of_a_source_that_is_no_longer_compiled_is_settled_without_a_job(self):
        event = self.edit()
        # The collection or role changed since the edit: no job can be made for the source.
        with patch.object(worker, '_source_record', return_value=None):
            self.assertEqual(self.selected_pass()['state'], 'drained')
            self.assert_attempted_once(event, calls=0, reason='not_a_compile_source')
        self.assertEqual(self.queued(), [])

    def test_a_new_edit_of_the_same_source_is_attempted_again(self):
        first = self.edit()
        self.selected_pass()
        self.assertEqual(len(self.calls), 1)
        second = self.edit('Edited again.\n')
        self.assertNotEqual(second['eventId'], first['eventId'])
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(len(self.calls), 2)
        # Only the latest unresolved event of the source is kept.
        self.assertEqual(list(self.settled()), [second['eventId']])
        self.assert_attempted_once(second, calls=2, reason='not_refreshed')

    def test_changed_bytes_without_a_new_event_are_attempted_again(self):
        event = self.edit()
        self.selected_pass()
        (self.root / SOURCE).write_text('Changed outside the edit hook.\n', encoding='utf-8')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(len(self.calls), 2)
        self.assert_attempted_once(event, calls=2, reason='not_refreshed')

    def test_a_card_that_proves_the_revision_resolves_the_event_and_settles_nothing(self):
        def written(root, candidate, **_kwargs):
            return {'action': 'created', 'sourceRevisions': candidate['sourceRevisions'],
                    'sourceRefreshEventId': candidate.get('sourceRefreshEventId')}
        self.writer = written
        self.answer = {'candidates': [{'title': 'Canoe route', 'summary': 'Synthetic fact'}]}
        self.edit()
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual((len(self.calls), self.settled()), (1, {}))
        self.assertEqual(wiki_freshness.unresolved_pending_refreshes_strict(self.root), [])

    def test_writer_failure_logs_the_real_rejection_without_candidate_text(self):
        from memvane.diagnostics import api as diagnostics

        event_log = Path(self.bound[0]['journalPath']).parent / 'events.jsonl'
        candidate = {'title': 'Canoe route is private fixture text', 'summary': ''}
        def write():
            diagnostics.bind(decision=self.bound[0], host='worker')
            return worker.compile_candidate(self.root, candidate)

        result = copy_context().run(write)
        self.assertEqual(result['action'], 'rejected')
        self.assertIn('missing_summary', result['findings'])
        rows = [row for line in event_log.read_text().splitlines()
                if (row := json.loads(line))['event'] == 'wiki.compile.write']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['outcome'], 'failed')
        self.assertIn(rows[0]['reason'], result['findings'])
        self.assertCountEqual(rows[0]['findings'], result['findings'])
        self.assertEqual(rows[0]['writerExitCode'], 0)
        self.assertNotIn(candidate['title'], json.dumps(rows[0]))

    def test_a_kept_job_is_not_settled_and_is_not_progress(self):
        # A cooling-down extractor keeps the job: the event stays to be attempted.
        event = self.edit()
        with patch.object(worker, 'cooldown_active', return_value=True):
            results = [self.selected_pass() for _ in range(3)]
        self.assertEqual([(r['state'], r.get('reason')) for r in results],
                         [('pending', 'compile_backlog_not_reduced')] * 3)
        self.assertEqual([r['compilePass'] for r in results], [{'processed': 0, 'sourceRemaining': 1}] * 3)
        self.assertEqual((len(self.calls), self.settled()), (0, {}))
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assert_attempted_once(event, calls=1, reason='not_refreshed')

    def test_a_settled_source_beside_a_kept_one_gives_counted_passes_and_no_repeated_calls(self):
        # One source ends for good without a card; another fails and is kept for its cooldown.
        other = 'docs/other.md'
        self.project.write_note(other, 'A second synthetic source.\n')
        settled, kept = self.edit(), wiki_freshness.record_pending_refresh(self.root, other, 'claude')

        def extract(argv, payload, timeout, root):
            self.calls.append(payload['source']['path'])
            if payload['source']['path'] == other:
                return None, 'extractor_crashed', 1
            return {'candidates': []}, None, 0
        with patch.object(self, 'extract', side_effect=extract):
            results = [self.selected_pass() for _ in range(PASSES)]
        # The first pass settles one of the two (a smaller backlog); none after it is progress.
        self.assertEqual([(r['state'], r.get('reason')) for r in results[1:]],
                         [('pending', 'compile_backlog_not_reduced')] * (PASSES - 1))
        self.assertEqual(sorted(self.calls), sorted([SOURCE, other]))
        self.assertEqual(list(self.settled()), [settled['eventId']])
        self.assertEqual(len(self.queued()), 1)
        self.assertIn(kept['eventId'], [item['eventId'] for item in
                                        refresh_settlement.unsettled(self.root, [settled, kept])])

    # -- without the settlement -------------------------------------------------------
    def test_without_the_refresh_settlement_the_result_receipt_still_prevents_repeat_dispatch(self):
        """A durable source result stops repeat extraction while the refresh event remains open."""
        self.edit()

        def process_without_settlement(root, config, compile_cfg, job, *, checkout, selected_route):
            return worker.process_job(root, config, compile_cfg, job, checkout=checkout)

        with patch.object(worker, 'process_job_settled', side_effect=process_without_settlement):
            results = [self.selected_pass() for _ in range(PASSES)]
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.settled(), {})
        # The backlog is the same after each pass: counted pending, never ``compile_progress``.
        self.assertEqual([(r['state'], r.get('reason')) for r in results],
                         [('pending', 'compile_backlog_not_reduced')] * PASSES)


    def test_a_settlement_that_cannot_be_written_leaves_counted_retries_not_progress(self):
        """A refresh writer failure leaves a counted retry with the source result available."""
        from tests.support.wiki_handoff import failing_ledger_method
        self.edit()
        with failing_ledger_method('settle_event', OSError('read-only ledger')):
            results = [self.selected_pass() for _ in range(PASSES)]
        self.assertEqual([(r['state'], r.get('reason')) for r in results],
                         [('pending', 'compile_backlog_not_reduced')] * PASSES)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(len(self.calls), 1)

    def test_t38_a_lost_refresh_settlement_reuses_the_result_receipt(self):
        import sqlite3
        from memvane.wiki.pipeline.types import DB_NAME
        event = self.edit()
        self.selected_pass()
        before = len(self.calls)
        with sqlite3.connect(str(self.compile_dir / DB_NAME)) as db:
            db.execute("UPDATE refresh_events SET state = 'pending', settled_sha = NULL WHERE state = 'settled'")
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(len(self.calls), before)
        self.assertEqual(list(self.settled()), [event['eventId']])
        self.assertEqual(self.selected_pass()['state'], 'drained')
        self.assertEqual(len(self.calls), before)


class Progress(FixtureCase):
    """``compile_progress`` means the backlog got smaller, whatever the worker counted."""
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root
        self.queue = self.root / '.memvane/compile/source-queue.jsonl'
        self.queue.parent.mkdir(parents=True, exist_ok=True)
        self.bound = ({'projectRoot': str(self.root), 'recallSettings': {'skipPaths': []}},
                      {'productRouteAllowed': True})

    def rows(self, count):
        replace_queue(self.queue, ''.join(json.dumps({'n': n}) + '\n' for n in range(count)))

    def result(self, before, after, report, *, claimed=0):
        self.rows(before)
        def child(argv, **_kwargs):
            from tests.support.wiki_handoff import hold_claimed
            replace_queue(self.queue, ''.join(json.dumps({'n': n}) + '\n' for n in range(after + claimed)))
            hold_claimed(self.queue, claimed)
            return SimpleNamespace(returncode=0, stdout=json.dumps({'processed': 1, **report}), stderr='')
        with patch.object(execution, 'selected', return_value=self.bound), \
                patch.object(execution, 'recheck'), \
                patch.object(workspace, 'claim_lifecycle', return_value=None), \
                patch.object(execution.subprocess, 'run', side_effect=child), \
                patch.object(execution, '_compile_idle', return_value=False):
            return execution.run(self.root)

    def test_progress_is_a_smaller_backlog(self):
        cases = [(3, 2, {'completed': 1, 'staleDropped': 0}, 0, True),
                 (3, 2, {'completed': 0, 'staleDropped': 0}, 0, True),
                 (3, 2, {}, 0, True),
                 (5, 0, {'completed': 0, 'staleDropped': 5}, 0, True),
                 # Finished jobs that leave the backlog as it was are not progress.
                 (3, 3, {'completed': 3, 'staleDropped': 0}, 0, False),
                 (3, 4, {'completed': 1, 'staleDropped': 2}, 0, False),
                 # Rows a worker still holds in a claim are backlog too.
                 (3, 1, {'completed': 2}, 2, False),
                 (3, 1, {'completed': 2}, 1, True)]
        for before, after, report, claimed, productive in cases:
            with self.subTest(before=before, after=after, report=report, claimed=claimed):
                result = self.result(before, after, report, claimed=claimed)
                self.assertEqual(result['state'], 'pending')
                self.assertEqual(result.get('reason'),
                                 'compile_progress' if productive else 'compile_backlog_not_reduced')

    def test_non_progress_pending_reasons_report_observed_condition(self):
        budget = self.result(2, 2, {'budgetDeferred': True})
        self.assertEqual(budget.get('reason'), 'compile_extractor_budget')

        with patch.object(execution, '_backlog', return_value=None):
            unmeasured = self.result(1, 1, {})
        self.assertEqual(unmeasured.get('reason'), 'compile_backlog_unmeasured')

        with patch.object(execution, '_queue_busy', return_value=True):
            verify_only = self.result(0, 0, {})
        self.assertEqual(verify_only.get('reason'), 'compile_verify_pending')

        with patch.object(execution, '_queue_busy', return_value=False):
            remaining = self.result(0, 0, {})
        self.assertEqual(remaining.get('reason'), 'compile_work_remaining')

    def test_an_unsettled_refresh_event_counts_and_a_settled_one_does_not(self):
        self.project.write_note('docs/a.md', 'A.\n')
        self.rows(0)
        event = wiki_freshness.record_pending_refresh(self.root, 'docs/a.md', 'claude')
        self.assertEqual(execution._backlog(self.root, self.queue, self.bound), 1)
        sha = wiki_freshness.snapshot_file(self.root / 'docs/a.md')['sha256']
        self.assertTrue(refresh_settlement.settle(self.root, event, sha, 'not_refreshed'))
        self.assertEqual(execution._backlog(self.root, self.queue, self.bound), 0)
        self.assertTrue(execution._idle_locked(self.root, self.queue,
                                               self.queue.with_name('verify-queue.jsonl'), self.bound))
        # An unreadable ledger is unknown, not empty.
        wiki_freshness.unresolved_pending_refreshes(self.root, compact=True)
        (self.queue.parent / 'edit-inbox.jsonl').symlink_to(self.home / 'elsewhere.jsonl')
        self.assertIsNone(execution._backlog(self.root, self.queue, self.bound))


class Settlement(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, git=False)
        self.root = self.project.root
        for name in ('a', 'b'):
            self.project.write_note('docs/%s.md' % name, name + '\n')

    def event(self, name):
        return wiki_freshness.record_pending_refresh(self.root, 'docs/%s.md' % name, 'claude')

    def sha(self, name):
        return wiki_freshness.snapshot_file(self.root / ('docs/%s.md' % name))['sha256']

    def open_ids(self, events):
        return [item['eventId'] for item in refresh_settlement.unsettled(self.root, events)]

    def test_a_source_that_resolves_outside_the_root_is_settled_as_it_is_checked(self):
        # W18 review R F-1: settled with the outside file's hash it would never hold.
        outside = self.home / 'outside.md'
        outside.write_text('outside\n', encoding='utf-8')
        (self.root / 'docs/out.md').symlink_to(outside)
        event = wiki_freshness.record_pending_refresh(self.root, 'docs/out.md', 'claude')
        self.assertEqual(self.open_ids([event]), [event['eventId']])
        worker._settle_unrecoverable(self.root, event)
        entry = _settled(self.root)[event['eventId']]
        self.assertEqual((entry['sourceSha256'], entry['reason']), (None, 'not_a_compile_source'))
        self.assertEqual(self.open_ids([event]), [])
        # One inside the root is settled for its content.
        inside = self.event('b')
        worker._settle_unrecoverable(self.root, inside)
        self.assertEqual(self.open_ids([inside]), [])
        (self.root / 'docs/b.md').write_text('edited\n', encoding='utf-8')
        self.assertEqual(self.open_ids([inside]), [inside['eventId']])

    def test_an_entry_holds_only_for_its_event_and_the_settled_content(self):
        a, b = self.event('a'), self.event('b')
        self.assertEqual(self.open_ids([a, b]), [a['eventId'], b['eventId']])
        self.assertEqual(_settled(self.root), {})
        self.assertTrue(refresh_settlement.settle(self.root, a, self.sha('a'), 'not_refreshed'))
        self.assertEqual(self.open_ids([a, b]), [b['eventId']])
        (self.root / 'docs/a.md').write_text('other bytes\n', encoding='utf-8')
        self.assertEqual(self.open_ids([a, b]), [a['eventId'], b['eventId']])
        # A settlement recorded for a missing source holds while it stays missing.
        self.assertTrue(refresh_settlement.settle(self.root, b, None, 'source_unreadable'))
        self.assertEqual(self.open_ids([b]), [b['eventId']])
        (self.root / 'docs/b.md').unlink()
        self.assertEqual(self.open_ids([b]), [])

    def test_an_outage_settlement_holds_for_a_day_and_a_content_one_until_the_bytes_change(self):
        from datetime import datetime, timedelta, timezone
        a, b = self.event('a'), self.event('b')
        self.assertTrue(refresh_settlement.settle(self.root, a, self.sha('a'), 'unknown_host_exhausted'))
        self.assertTrue(refresh_settlement.settle(self.root, b, self.sha('b'), 'not_refreshed'))
        self.assertEqual(self.open_ids([a, b]), [])

        def aged(seconds):
            _age_settlements(self.root, seconds)
            return self.open_ids([a, b])
        from memvane.wiki.pipeline.types import REFRESH_SETTLEMENT_RETRY_SECONDS
        day = REFRESH_SETTLEMENT_RETRY_SECONDS
        self.assertEqual(aged(day - 600), [])
        self.assertEqual(aged(day + 600), [a['eventId']])
        # A time in the future does not hold an outage settlement.
        self.assertEqual(aged(-3600), [a['eventId']])
        # The retry that fails again settles it for another day.
        self.assertTrue(refresh_settlement.settle(self.root, a, self.sha('a'), 'unknown_host_exhausted'))
        self.assertEqual(self.open_ids([a, b]), [])

    def test_refused_and_unreadable_records_mean_not_settled(self):
        a = self.event('a')
        for bad in (None, {}, {'eventId': a['eventId']}, {'eventId': '', 'sourcePath': 'docs/a.md'}):
            self.assertFalse(refresh_settlement.settle(self.root, bad, self.sha('a'), 'x'))
        self.assertFalse(refresh_settlement.settle(self.root, a, 'not-a-sha', 'x'))
        # An event that is not the source's latest unresolved one is not recorded.
        stale = dict(a, eventId='0' * 32)
        self.assertFalse(refresh_settlement.settle(self.root, stale, self.sha('a'), 'x'))
        self.assertEqual(_settled(self.root), {})
        self.assertTrue(refresh_settlement.settle(self.root, a, self.sha('a'), 'x' * 200))
        self.assertEqual(len(_settled(self.root)[a['eventId']]['reason']), 80)

    def test_a_write_keeps_only_events_that_are_still_unresolved(self):
        a, b = self.event('a'), self.event('b')
        self.assertTrue(refresh_settlement.settle(self.root, a, self.sha('a'), 'x'))
        self.assertTrue(refresh_settlement.settle(self.root, b, self.sha('b'), 'x'))
        self.assertEqual(sorted(_settled(self.root)), sorted([a['eventId'], b['eventId']]))
        newer = self.event('a')  # the source's latest event replaces the older one
        self.assertTrue(refresh_settlement.settle(self.root, newer, self.sha('a'), 'x'))
        # The worker's next absorption prunes the superseded event with its settlement.
        wiki_freshness.unresolved_pending_refreshes(self.root, compact=True)
        self.assertEqual(sorted(_settled(self.root)), sorted([newer['eventId'], b['eventId']]))
