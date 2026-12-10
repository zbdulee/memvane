"""The selected recall's dry run (``recall.api.dry_run_recall``).

It reports the four stages of the prompt recall's read (FTS lists with bm25,
semantic cosines, RRF scores, the selector's choice) for the candidate,
linked-worktree and preview routes, and it changes nothing: no event line,
stderr line, sync or provider wake, inference service or trainer start,
learning case or edit-recall session, and no read of the hook budget.
"""
from __future__ import annotations

from contextlib import closing, ExitStack, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from unittest import mock

from memvane.recall import api as recall_api
from memvane.recall.tests.support import NOTE, SHARED, RecallInstallCase
from memvane.recall.types import DryRunRecallResult, RecallTrace
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project

PROMPT = 'what marker does the heron protocol keep?'


def _no_hook_budget():
    """Patches that fail the test when anything reads the process hook budget."""
    def refused(*_args, **_kwargs):
        raise AssertionError('the dry run read the hook budget')
    return [mock.patch('memvane.kernel.hook_budget.remaining', side_effect=refused),
            mock.patch('memvane.kernel.hook_budget.deadline', side_effect=refused)]


def _tree(*roots):
    """Every file under ``roots`` with its size and mtime (sqlite side files excluded)."""
    found = {}
    for root in roots:
        for path in Path(root).rglob('*'):
            if path.is_file() and not path.name.endswith(('-wal', '-shm', '-journal')):
                info = path.stat()
                found[str(path)] = (info.st_size, info.st_mtime_ns)
    return found


class DryRunCase(RecallInstallCase):
    CARDS = 2

    def dry_run(self, prompt=PROMPT, *, cwd=None, seconds=20, **options):
        """One dry run; asserts it wrote no event, stderr line or wake."""
        before = len(self.install.events())
        err = io.StringIO()
        patches = _no_hook_budget()
        for patch in patches:
            patch.start()
        try:
            with redirect_stderr(err):
                result = recall_api.dry_run_recall(
                    str(cwd or self.project), prompt, deadline=time.monotonic() + seconds, **options)
        finally:
            for patch in patches:
                patch.stop()
        self.assertIsInstance(result, DryRunRecallResult)
        self.assertEqual(err.getvalue(), '')
        self.assertEqual(len(self.install.events()), before)
        self.assertEqual(self.wakes, [])
        return result

    def served_paths(self, prompt=PROMPT):
        """The fused paths the prompt recall's own read returns for ``prompt``."""
        results = []
        real = recall_api.query_endpoint

        def observed(*args, **kwargs):
            results.append(real(*args, **kwargs))
            return results[-1]
        with mock.patch('memvane.recall.api.query_endpoint', side_effect=observed):
            self.recall(prompt)
        self.wakes.clear()
        return [row['path'] for row in results[-1].rows], results[-1].semantic_status

    def forge_reader_without_vector_spec(self):
        """The selected reader record as a lexical-first seal leaves it: no vector spec."""
        from memvane.journal.api import inspect_journal
        record = dict(inspect_journal(self.install.journal)['reader'],
                      vector_profile=None, vector_recipe=None)
        raw = json.dumps(record, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                         allow_nan=False)
        with closing(sqlite3.connect(str(self.install.journal), isolation_level=None)) as db:
            db.execute('UPDATE reader SET record=? WHERE id=1', (raw,))

    def publish_changed_lexical_head(self):
        self.fixture.write_card('concepts/glacier.md', title='Glacier protocol', sources=[self.note],
                                body='The current edition keeps zqneweditionx.\n')
        with mock.patch('memvane.store.api.provider_spec', return_value=None):
            result = self.install.run_sync()
        self.assertEqual(result['vector']['state'], 'off', result)
        return result['generation']


class DryRunStages(DryRunCase):
    def test_published_newline_variants_check_the_original_source_bytes(self):
        card = self.fixture.wiki / 'concepts/heron.md'
        original_card = card.read_bytes()
        endings = (b'\r\n', b'\r', b'\n')
        mixed = b''.join(line + endings[index % len(endings)]
                         for index, line in enumerate(original_card.splitlines()))

        def search():
            return self.dry_run('zqheronx', use_semantic=False).as_dict()

        for image in (original_card.replace(b'\n', b'\r\n'), mixed):
            card.write_bytes(image)
            self.fixture.git('add', '--', str(card))
            self.fixture.commit('publish a newline variant', everything=False)
            self.install.settle()
            current = search()
            self.assertEqual((current['outcome'], current['reason']), ('served', 'ranked'))
            [row] = current['selectorResult']['final']
            self.assertTrue(row['path'].endswith('/concepts/heron.md'))
            self.assertEqual(row['hash'], hashlib.sha256(image).hexdigest())

        original = self.note.read_bytes()
        self.note.write_bytes(original.replace(b'\n', b'\r\n'))
        stale = search()
        self.assertEqual(stale['fusedList'], current['fusedList'])
        self.assertEqual((stale['outcome'], stale['reason'], stale['selectorResult']['final']),
                         ('empty', 'source_currentness_empty', []))
        self.assertEqual(stale['timings']['sourceRevisionChanged'], 1)
        self.fixture.git('restore', '--', self.note.relative_to(self.project).as_posix())
        self.assertEqual(search()['selectorResult']['final'], [row])

        self.note.write_bytes(b'\xef\xbb\xbf' + original)
        self.assertEqual(search()['timings']['sourceRevisionChanged'], 1)
        self.fixture.git('restore', '--', self.note.relative_to(self.project).as_posix())
        card.write_bytes(b'\xef\xbb\xbf' + mixed)
        self.fixture.git('add', '--', str(card))
        self.fixture.commit('checkout a BOM card', everything=False)
        self.install.settle()
        bom = search()
        self.assertEqual((bom['outcome'], bom['reason'], bom['fusedList']), ('empty', 'no_candidates', []))

    def test_four_stages_match_the_prompt_recall_read_and_change_nothing(self):
        self.install.provider.admit_queries()
        served, status = self.served_paths()
        self.assertEqual(status, 'complete')
        sessions = self.install.state / 'edit-recall-sessions'
        held = sorted(sessions.rglob('*')) if sessions.exists() else []
        tree = _tree(self.home, self.install.state)
        result = self.dry_run()
        self.assertEqual(_tree(self.home, self.install.state), tree)
        self.assertEqual(sorted(sessions.rglob('*')) if sessions.exists() else [], held)
        view = result.as_dict()
        self.assertEqual((view['route'], view['linked'], view['outcome'], view['reason']),
                         ('candidate', False, 'served', 'ranked'))
        self.assertEqual(view['semanticStatus'], 'complete')
        self.assertIsNone(view['fallbackReason'])
        self.assertTrue(view['lexicalLists'])
        for lane in view['lexicalLists']:
            self.assertIsInstance(lane['query'], str)
            self.assertEqual([row['rank'] for row in lane['rows']], list(range(1, len(lane['rows']) + 1)))
            self.assertTrue(all(isinstance(row['score'], float) for row in lane['rows']))
        self.assertTrue(view['semanticList'])
        self.assertTrue(all(-1.0 <= row['cosine'] <= 1.0 for row in view['semanticList']))
        fused = view['fusedList']
        self.assertEqual([row['path'] for row in fused], served)
        self.assertEqual([row['rrfScore'] for row in fused],
                         sorted((row['rrfScore'] for row in fused), reverse=True))
        self.assertTrue(all(row['rrfScore'] > 1 / 61 for row in fused[:1]))
        selector = view['selectorResult']
        self.assertEqual((selector['ran'], selector['reason']), (False, 'selector_disabled'))
        self.assertEqual([row['path'] for row in selector['final']], served[:min(3, len(served))])
        self.assertEqual({row['decision'] for row in selector['decisions'][:len(selector['final'])]},
                         {'ranked_top'})
        self.assertNotIn('body', json.dumps(view))
        for key in ('lexicalMs', 'semanticMs', 'queryEmbeddingMs', 'selectorMs', 'totalMs'):
            self.assertGreaterEqual(view['timings'][key], 0)
        self.assertIn(view['timings']['arenaHit'], (True, False))
        with self.assertRaises(AttributeError):
            result.outcome = 'empty'
        self.assertEqual(list(self.home.rglob('learning.sqlite3')), [])

    def test_semantic_off_asks_no_provider(self):
        self.install.provider.admit_queries()
        self.install.provider.bound_queries()
        result = self.dry_run(use_semantic=False)
        self.assertEqual((result.outcome, result.semantic_status, result.fallback_reason),
                         ('served', 'provider_absent', 'semantic_disabled'))
        self.assertIsNone(result.semantic_list)
        self.assertEqual(self.install.provider.query_lengths(), [])

    def test_lexical_first_view_reports_partial_coverage(self):
        generation = self.publish_changed_lexical_head()
        self.forge_reader_without_vector_spec()
        self.install.provider.admit_queries()
        result = self.dry_run('zqnoftsmatchx')
        self.assertEqual((result.generation, result.semantic_status), (generation, 'partial'))
        self.assertEqual((result.vector_covered_members, result.vector_eligible_members), (1, 2))
        self.assertIsNone(result.fallback_reason)
        self.assertEqual([row['path'].rsplit('/', 1)[-1] for row in result.semantic_list], ['heron.md'])
        self.assertEqual([(row['lexical'], row['semantic']) for row in result.fused_list], [(False, True)])

    def test_terminal_provider_serves_lexical_and_identity_change_refuses(self):
        from memvane.kernel.errors import IndexContractError
        from memvane.provider import api as provider
        from memvane.journal.api import select_route, verify_selected_route
        self.install.provider.admit_queries()
        self.install.provider.answer_queries('provider_unavailable')
        decision = select_route(str(self.project), action='recall')
        manifest = verify_selected_route(decision)['providerManifest']
        state = Path(manifest['serviceSocketPath'] + '.resident.state')
        with os.fdopen(os.open(state, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'w') as handle:
            json.dump(dict(fingerprint=manifest['embeddingFingerprint'], reason='attestation_invalid',
                           terminal=True, at=time.time(), attempts=3), handle)
        raw = state.read_bytes()
        with mock.patch('memvane.resident.api.ensure_running',
                        side_effect=AssertionError('provider start')):
            result = self.dry_run()
        self.assertEqual((result.outcome, result.semantic_status, result.fallback_reason),
                         ('served', 'provider_absent', 'selected_provider_start_failed'))
        self.assertIn('laya_vector_selected_provider_start_failed', result.notes)
        self.assertEqual(state.read_bytes(), raw)
        with mock.patch.object(provider, 'query_vectors',
                               side_effect=IndexContractError('provider_identity_mismatch')):
            refused = self.dry_run()
        self.assertEqual((refused.outcome, refused.reason),
                         ('refused', 'selected_provider_identity_transition'))
        self.assertEqual(refused.fused_list, ())

    def test_cold_provider_reports_preparing_without_a_wake(self):
        self.install.provider.admit_queries()
        self.install.provider.answer_queries('provider_unavailable')
        result = self.dry_run()
        self.assertEqual((result.outcome, result.fallback_reason),
                         ('served', 'selected_provider_preparing'))
        self.assertEqual(result.notes, ('laya_vector_selected_provider_preparing',))

    def test_invalid_input_refuses_with_a_fixed_code(self):
        self.assertEqual(self.dry_run('  ').reason, 'invalid_query_prompt')
        result = recall_api.dry_run_recall(str(self.project), PROMPT, deadline=time.monotonic() - 1)
        self.assertEqual((result.outcome, result.reason), ('refused', 'invalid_deadline'))
        self.assertEqual(self.dry_run(cwd='relative/path').reason, 'invalid_target_root')

    def test_a_checkout_outside_any_selected_route_is_not_selected(self):
        outside = self.tmp / 'plain'
        outside.mkdir()
        result = self.dry_run(cwd=outside)
        self.assertEqual((result.outcome, result.reason), ('empty', 'route_not_selected'))
        self.assertNotIn(result.route, ('candidate', 'worktree', 'preview'))


class DryRunSelector(DryRunCase):
    def test_a_cold_selector_is_never_asked_or_started(self):
        refused = mock.Mock(side_effect=AssertionError('selector asked'))
        start = mock.Mock(side_effect=AssertionError('service start'))
        roots = []
        from memvane.runtime import api as runtime_api
        real_root = runtime_api.service_root

        def service_root(**kwargs):
            roots.append(kwargs.get('create', False))
            return real_root(**kwargs)
        with mock.patch('memvane.learning.api.select_published', refused), \
                mock.patch('memvane.resident.api.ensure_service', start), \
                mock.patch('memvane.runtime.api.service_root', side_effect=service_root):
            with mock.patch('memvane.learning.api.selector_prepared', return_value=False):
                result = self.dry_run(use_selector=True)
            self.assertEqual((result.outcome, result.selector_result['reason'], result.reason),
                             ('served', 'selector_not_prepared', 'ranked'))
            self.assertIn('laya_selector_selector_not_prepared', result.notes)
            with mock.patch('memvane.learning.api.selector_prepared', return_value=True), \
                    mock.patch('memvane.learning.api.inference_version', return_value=None):
                result = self.dry_run(use_selector=True)
            self.assertEqual(result.selector_result['reason'], 'selector_not_warm')
            self.assertFalse(result.selector_result['ran'])
            self.assertTrue(result.selector_result['final'])
        refused.assert_not_called()
        start.assert_not_called()
        self.assertNotIn(True, roots)

    def test_a_warm_selector_answers_with_a_start_refusing_callback(self):
        asked = []

        def select(pool, **kwargs):
            asked.append(kwargs)
            with self.assertRaises(PermissionError):
                kwargs['ensure_service'](python='/x', learning_root=self.tmp)
            return {'reason': 'selected', 'final_results': pool[:1],
                    'resources': {'checkpoint': 'abcdef012345', 'pairs': 4}}
        warm = self.tmp / 'warm-service'
        warm.mkdir(mode=0o700)
        with mock.patch('memvane.learning.api.selector_prepared', return_value=True), \
                mock.patch('memvane.runtime.api.service_root', return_value=warm), \
                mock.patch('memvane.learning.api.inference_version', return_value={'status': 'ready'}), \
                mock.patch('memvane.learning.api.select_published', side_effect=select):
            result = self.dry_run(use_selector=True)
        self.assertEqual(len(asked), 1)
        self.assertTrue(asked[0]['skip_busy'])
        self.assertIs(asked[0]['allow_admit_spawn'], False)
        view = result.as_dict()
        self.assertEqual((view['outcome'], view['reason']), ('served', 'selected'))
        selector = view['selectorResult']
        self.assertEqual((selector['ran'], selector['reason'], selector['checkpoint']),
                         (True, 'selected', 'abcdef012345'))
        self.assertEqual(len(selector['final']), 1)
        decisions = [row['decision'] for row in selector['decisions']]
        self.assertEqual(decisions[0], 'selected')
        self.assertTrue(set(decisions[1:]) <= {'not_selected', 'outside_selector_candidates'})
        self.assertEqual(view['timings']['selectorPairs'], 4)

    def test_warm_selector_without_admission_receipt_falls_back_without_spawning_trainer(self):
        warm = self.tmp / 'warm-service'
        warm.mkdir(mode=0o700)
        with mock.patch('memvane.learning.api.selector_prepared', return_value=True), \
                mock.patch('memvane.runtime.api.service_root', return_value=warm), \
                mock.patch('memvane.learning.api.inference_version', return_value={'status': 'ready'}):
            result = self.dry_run(use_selector=True)
        self.assertEqual((result.outcome, result.reason), ('served', 'ranked'))
        self.assertIn(result.selector_result['reason'],
                      ('selector_not_prepared', 'private_state_unavailable', 'candidate_unavailable'))


class DryRunWorktree(DryRunCase):
    CARDS = 1

    def test_a_linked_worktree_reads_its_own_view_once_published(self):
        linked = self.fixture.linked_worktree('wt', 'wt-branch')
        preparing = self.dry_run(cwd=linked.root)
        self.assertEqual((preparing.route, preparing.linked, preparing.outcome, preparing.reason),
                         ('worktree', True, 'empty', 'view_preparing'))
        self.install.settle()
        result = self.dry_run(cwd=linked.root)
        self.assertEqual((result.route, result.linked, result.outcome), ('worktree', True, 'served'))
        self.assertTrue(any(row['path'].endswith('heron.md') for row in result.fused_list))
        (linked.root / self.note.name).unlink()
        self.assertEqual(self.dry_run(cwd=linked.root).reason, 'source_currentness_empty')
        self.assertEqual(self.dry_run().outcome, 'served')


class CurrentSources(DryRunCase):
    CARDS = 4

    def write_card(self, topic):
        source = self.fixture.write_note(f'raw/{topic}.md', NOTE + topic)
        return self.fixture.write_card(f'concepts/{topic}.md', title=f'{topic} protocol',
                                       sources=[source], body=f'Marker {SHARED} for {topic}.\n')

    def revision_rows(self, source_groups):
        rows = []
        for index, sources in enumerate(source_groups):
            path = f'revision-fixture-{index}.md'
            card = self.fixture.write_card(path, title=f'Revision {index}', body='Fixture card.\n', sources=sources)
            rows.append({'path': path, 'body': card.read_text(encoding='utf-8')})
        return rows

    def source_decision(self):
        return {'projectRoot': str(self.project), 'collections': [{
            'name': self.fixture.raw_name, 'role': 'raw', 'sourceRoot': str(self.project / 'raw')}]}

    def warm_selector(self, stack, select):
        warm = self.tmp / 'warm-service'
        warm.mkdir(mode=0o700, exist_ok=True)
        for path, value in (('memvane.learning.api.selector_prepared', True),
                            ('memvane.runtime.api.service_root', warm),
                            ('memvane.learning.api.inference_version', {'status': 'ready'})):
            stack.enter_context(mock.patch(path, return_value=value))
        return stack.enter_context(mock.patch('memvane.learning.api.select_published', side_effect=select))

    def test_b13_published_rank_loses_stale_cards_without_refilling(self):
        self.install.provider.admit_queries()
        before = self.dry_run(SHARED).as_dict()
        ranked = [row['path'] for row in before['fusedList']]
        self.assertEqual(len(ranked), 4)
        stale = self.project / 'raw' / ranked[0].rsplit('/', 1)[1]
        stale.write_bytes(stale.read_bytes()[::-1])  # Same length, different SHA.
        after = self.dry_run(SHARED).as_dict()
        for stage in ('lexicalLists', 'semanticList', 'fusedList'):
            self.assertEqual(after[stage], before[stage])
        self.assertEqual([row['path'] for row in after['selectorResult']['final']], ranked[1:3])
        self.assertIn('laya_source_revision_changed', after['notes'])
        self.assertIn({'path': ranked[0], 'decision': 'source_revision_changed'},
                      after['selectorResult']['decisions'])

        for path in ranked[1:3]:
            (self.project / 'raw' / path.rsplit('/', 1)[1]).unlink()
        dry = self.dry_run(SHARED, use_semantic=False)
        self.assertEqual((dry.outcome, dry.reason), ('empty', 'source_currentness_empty'))
        self.assertFalse(dry.selector_result['final'])
        self.assertIn('laya_source_revision_absent', dry.notes)
        self.assertIn('laya_source_currentness_empty', dry.notes)
        context, _, event = self.recall(SHARED)
        self.wakes.clear()
        self.assertEqual(context, '')
        self.assertEqual(event['reason'], dry.reason)
        self.assertIn('laya_source_currentness_empty', event['notes'])
        self.assertEqual((event['sourceRevisionChanged'], event['sourceRevisionAbsent']), (1, 2))

        self.fixture.git('restore', '--', 'raw')
        restored = self.dry_run(SHARED).as_dict()
        self.assertEqual([row['path'] for row in restored['selectorResult']['final']], ranked[:3])

    def test_b14_checkout_move_after_selection_rejects_the_old_result(self):
        from memvane.journal import api as journal
        from memvane.recall import verified_rows

        original = verified_rows._select_verified_cards

        def move(*args):
            selected = original(*args)
            self.fixture.git('commit', '--allow-empty', '-qm', 'move the checked-out HEAD')
            return selected

        with mock.patch.object(journal, 'pin_schema3', wraps=journal.pin_schema3) as pins, \
                mock.patch.object(verified_rows, '_select_verified_cards', side_effect=move) as select:
            context, _, event = self.recall(SHARED)
        self.assertEqual(context, '')
        self.assertEqual(event['reason'], 'source_checkout_changed')
        self.assertEqual([call.kwargs.get('pin_view', True) for call in pins.call_args_list], [True, False])
        select.assert_called_once()

        from memvane.recall import dry_run
        original_dry = dry_run._selector_stage

        def move_dry(*args, **kwargs):
            selected = original_dry(*args, **kwargs)
            self.fixture.git('switch', '-qc', 'move-while-selecting')
            return selected

        self.wakes.clear()
        with mock.patch.object(journal, 'pin_schema3', wraps=journal.pin_schema3) as pins, \
                mock.patch.object(dry_run, '_selector_stage', side_effect=move_dry) as select:
            result = self.dry_run(SHARED, use_semantic=False)
        self.assertEqual((result.outcome, result.reason), ('empty', 'source_checkout_changed'))
        self.assertFalse(result.selector_result['final'])
        self.assertIn('laya_source_checkout_changed', result.notes)
        self.assertEqual([call.kwargs.get('pin_view', True) for call in pins.call_args_list], [True, False])
        select.assert_called_once()

    def test_b13_b14_selector_order_shared_source_and_io_failure(self):
        from memvane.journal import api as journal
        from memvane.recall import verified_rows as current

        self.fixture.write_card('concepts/lantern.md', title='Lantern protocol',
                                sources=[self.project / 'raw/heron.md'], body=f'Marker {SHARED} for lantern.\n')
        self.install.settle()
        observed = []
        original = current._SourceReader._read

        def read(reader, root, path, expected_size):
            observed.append(path.as_posix())
            if path.name == 'mosaic.md':
                raise PermissionError('synthetic transient read failure')
            return original(reader, root, path, expected_size)

        def select(pool, **_kwargs):
            by_name = {row['path'].rsplit('/', 1)[1]: row for row in pool}
            return {'reason': 'selected', 'final_results': [by_name[name + '.md'] for name in
                    ('lantern', 'mosaic', 'heron', 'glacier')]}

        with ExitStack() as stack:
            selector = self.warm_selector(stack, select)
            stack.enter_context(mock.patch.object(current._SourceReader, '_read', read))
            stack.enter_context(mock.patch('memvane.wiki.pipeline.api.open_pipeline',
                                           side_effect=AssertionError('pipeline opened during recall')))
            pins = stack.enter_context(mock.patch.object(journal, 'pin_schema3', wraps=journal.pin_schema3))
            dry = self.dry_run(SHARED, use_semantic=False, use_selector=True)
            self.assertEqual(observed, ['raw/heron.md', 'raw/mosaic.md'])
            self.assertEqual([row['path'].rsplit('/', 1)[1] for row in dry.selector_result['final']],
                             ['lantern.md', 'heron.md'])
            self.assertIn('laya_source_revision_unverified', dry.notes)
            self.assertEqual([call.kwargs.get('pin_view', True) for call in pins.call_args_list], [True, False])
            selector.assert_called_once()
            pins.reset_mock()
            selector.reset_mock()
            observed.clear()
            context, _, event = self.recall(SHARED)
            self.assertEqual(observed, ['raw/heron.md', 'raw/mosaic.md'])
            self.assertLess(context.index('for lantern'), context.index('for heron'))
            self.assertNotIn('for mosaic', context)
            self.assertNotIn('for glacier', context)
            self.assertIn('laya_source_revision_unverified', event['notes'])
            self.assertEqual([call.kwargs.get('pin_view', True) for call in pins.call_args_list], [True, False])
            selector.assert_called_once()

    def test_b14_search_skip_and_selector_zero_read_no_sources(self):
        from memvane.recall import verified_rows as current

        with ExitStack() as stack:
            selector = self.warm_selector(stack, lambda *_a, **_k: {'reason': 'selected', 'final_results': []})
            read = stack.enter_context(mock.patch.object(current._SourceReader, '_read', autospec=True))
            with mock.patch.dict(os.environ, {'MEMVANE_SEARCH_NEED': 'on'}):
                self.assertEqual(self.recall('ok')[2]['reason'], 'search_not_needed')
            self.wakes.clear()
            self.assertEqual(self.dry_run('ok', search_need='apply', use_selector=True).reason,
                             'search_not_needed')
            selector.assert_not_called()
            _, _, event = self.recall(SHARED)
            self.assertIn('laya_selector_selected_zero', event['notes'])
            self.assertNotIn('laya_source_currentness_empty', event['notes'])
            self.wakes.clear()
            self.assertEqual(self.dry_run(SHARED, use_selector=True).reason, 'selected_zero')
            self.assertEqual(selector.call_count, 2)
            read.assert_not_called()

    def test_b14_symlink_and_byte_budget_fail_closed(self):
        from memvane.recall import verified_rows as current

        before = self.dry_run(SHARED, use_semantic=False).selector_result['final']
        first, second, third = [self.project / 'raw' / row['path'].rsplit('/', 1)[1] for row in before]
        card_body = (self.fixture.wiki / before[0]['path'].split('/', 1)[1]).read_text()
        restricted = {'projectRoot': str(self.project), 'collections': [{
            'name': self.fixture.raw_name, 'role': 'raw', 'sourceRoot': str(self.project / 'restricted')}]}
        with mock.patch.object(current._SourceReader, '_read', autospec=True) as read:
            chosen = [{'path': before[0]['path'], 'body': card_body}]
            self.assertEqual(current.filter_current_sources(chosen, restricted, None, time.monotonic() + 1,
                                                            RecallTrace()),
                             ([], {before[0]['path']: 'source_revision_unverified'}))
            read.assert_not_called()
        outside = self.tmp / 'outside.md'
        first.rename(outside)
        first.symlink_to(outside)
        second.write_bytes(second.read_bytes() + b' longer')
        dry = self.dry_run(SHARED, use_semantic=False)
        self.assertEqual(dry.selector_result['final'], before[2:])
        self.assertIn('laya_source_revision_unverified', dry.notes)
        self.assertIn('laya_source_revision_changed', dry.notes)
        with mock.patch.object(current, '_READ_BYTES', third.stat().st_size - 1):
            budget = self.dry_run(SHARED, use_semantic=False)
        self.assertEqual(budget.reason, 'source_currentness_empty')
        self.assertIn('laya_source_revision_too_large', budget.notes)
        self.assertEqual(budget.timings['sourceRevisionTooLarge'], 1)

        # An intermediate directory link must also be refused, even when it
        # points to the exact files that were published.
        folder = self.project / 'raw'
        renamed = self.tmp / 'old-raw'
        folder.rename(renamed)
        folder.symlink_to(renamed, target_is_directory=True)
        result = self.dry_run(SHARED, use_semantic=False)
        self.assertEqual(result.reason, 'source_currentness_empty')
        self.assertIn('laya_source_revision_unverified', result.notes)

    def test_each_card_gets_its_own_byte_budget_and_wrong_sizes_read_nothing(self):
        from memvane.recall import verified_rows as current

        before = self.dry_run(SHARED, use_semantic=False).as_dict()['selectorResult']['final']
        original = [self.project / 'raw' / row['path'].rsplit('/', 1)[1] for row in before]
        cap = max(path.stat().st_size for path in original)
        with mock.patch.object(current, '_READ_BYTES', cap):
            exact = self.dry_run(SHARED, use_semantic=False).as_dict()
            self.assertEqual(exact['selectorResult']['final'], before)
            original[0].write_bytes(b'X' * (cap + 1))
            changed_inode = original[0].stat().st_ino
            read_inodes = []

            def read(fd, size):
                read_inodes.append(os.fstat(fd).st_ino)
                return os.read(fd, size)

            with mock.patch.object(current, 'os', wraps=os) as raw:
                raw.read.side_effect = read
                stale = self.dry_run(SHARED, use_semantic=False).as_dict()
        self.assertEqual(stale['selectorResult']['final'], before[1:])
        self.assertEqual(stale['timings']['sourceRevisionChanged'], 1)
        self.assertEqual(set(read_inodes), {path.stat().st_ino for path in original[1:]})
        self.assertNotIn(changed_inode, read_inodes)

    def test_source_device_boundary_uses_the_raw_root_fd(self):
        from memvane.recall import verified_rows as current

        self.assertEqual(self.dry_run(SHARED, use_semantic=False).outcome, 'served')
        raw_inode = (self.project / 'raw').stat().st_ino

        def crossed_device(fd):
            info = os.fstat(fd)
            return SimpleNamespace(st_dev=info.st_dev + 1) if info.st_ino == raw_inode else info

        with mock.patch.object(current, 'os', wraps=os) as raw:
            raw.fstat.side_effect = crossed_device
            departed = self.dry_run(SHARED, use_semantic=False)
        self.assertEqual((departed.reason, departed.timings['sourceRevisionUnverified']),
                         ('source_currentness_empty', 3))
        raw.read.assert_not_called()

    def test_a_raw_root_on_another_device_accepts_same_device_descendants(self):
        from memvane.recall import verified_rows as current

        root = self.project / 'raw'
        source = self.fixture.write_note('raw/nested/mounted.md', NOTE)
        rows = self.revision_rows([[source]])
        device = root.stat().st_dev + 1
        inodes = {path.stat().st_ino for path in (root, source.parent, source)}

        def mounted(info):
            if info.st_ino not in inodes:
                return info
            signature = {name: getattr(info, name) for name in
                         ('st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}
            return SimpleNamespace(st_dev=device, **signature)

        with mock.patch.object(current, 'os', wraps=os) as raw:
            raw.fstat.side_effect = lambda fd: mounted(os.fstat(fd))
            raw.stat.side_effect = lambda path, **kwargs: mounted(os.stat(path, **kwargs))
            result = current.filter_current_sources(rows, self.source_decision(), None,
                                                    time.monotonic() + 1, RecallTrace())
        self.assertEqual(result, (rows, {}))
        raw.read.assert_called_once()

    def test_source_total_size_limit_counts_cached_and_uncached_revisions(self):
        from memvane.recall import verified_rows as current

        first, second = [self.project / 'raw' / name for name in ('heron.md', 'glacier.md')]
        single_a, single_b, pair = self.revision_rows([[first], [second], [first, second]])
        cap = max(first.stat().st_size, second.stat().st_size)
        with mock.patch.object(current, '_READ_BYTES', cap):
            for cards in ([single_a, single_b, pair], [pair, single_a, single_b]):
                with self.subTest(order=[row['path'] for row in cards]):
                    result = current.filter_current_sources(cards, self.source_decision(), None,
                                                            time.monotonic() + 1, RecallTrace())
                    self.assertEqual(result, ([single_a, single_b], {
                        pair['path']: 'source_revision_total_too_large'}))

    def test_a_partial_hash_timeout_does_not_poison_the_shared_source(self):
        from memvane.recall import verified_rows as current

        source = self.project / 'raw/heron.md'
        cards = self.revision_rows([[source], [source], [source]])
        now, offsets = 0., []

        def read(fd, size):
            nonlocal now
            offsets.append(os.lseek(fd, 0, os.SEEK_CUR))
            data = os.read(fd, size)
            if len(offsets) == 1:
                now += .011
            return data

        with mock.patch.object(current, 'time', SimpleNamespace(monotonic=lambda: now)), \
                mock.patch.object(current, '_CHUNK_BYTES', 16), \
                mock.patch.object(current, 'os', wraps=os) as raw:
            raw.read.side_effect = read
            result = current.filter_current_sources(cards, self.source_decision(), None, .100, RecallTrace())
        self.assertEqual(result, (cards[1:], {cards[0]['path']: 'source_revision_budget'}))
        self.assertEqual(offsets.count(0), 2)
        self.assertGreater(offsets[-1], 0)

    def test_later_cards_can_use_unspent_time_within_the_request_cap(self):
        from memvane.recall import verified_rows as current

        sources = [self.project / 'raw' / name for name in ('heron.md', 'glacier.md', 'mosaic.md')]
        cards = self.revision_rows([[path] for path in sources])

        def read(fd, size):
            nonlocal now
            now += next(durations)
            return os.read(fd, size)

        for deadline, reason in ((.100, 'source_revision_budget'), (.025, 'source_hook_deadline')):
            with self.subTest(deadline=deadline):
                durations = iter((.002, .012, .017))
                now = 0.
                with mock.patch.object(current, 'time', SimpleNamespace(monotonic=lambda: now)), \
                        mock.patch.object(current, 'os', wraps=os) as raw:
                    raw.read.side_effect = read
                    result = current.filter_current_sources(cards, self.source_decision(), None, deadline,
                                                            RecallTrace())
                self.assertEqual(result, (cards[:2], {cards[2]['path']: reason}))
                self.assertEqual(raw.read.call_count, 3)

    def test_a_short_hook_deadline_classifies_a_middle_card_timeout(self):
        from memvane.recall import verified_rows as current

        sources = [self.project / 'raw' / name for name in ('heron.md', 'glacier.md', 'mosaic.md')]
        cards = self.revision_rows([[path] for path in sources])
        durations = iter((.002, .011, .002))
        now = 0.

        def read(fd, size):
            nonlocal now
            now += next(durations)
            return os.read(fd, size)

        trace = mock.Mock(spec=RecallTrace)
        # The second read crosses its 12ms share while the 18ms hook is still live.
        with mock.patch.object(current, 'time', SimpleNamespace(monotonic=lambda: now)), \
                mock.patch.object(current, 'os', wraps=os) as raw:
            raw.read.side_effect = read
            result = current.filter_current_sources(cards, self.source_decision(), None, .018, trace)
        self.assertEqual(result, ([cards[0], cards[2]], {cards[1]['path']: 'source_hook_deadline'}))
        self.assertEqual(raw.read.call_count, 3)
        trace.fields.assert_called_once_with(sourceCurrentnessMs=15, sourceCurrentnessDropped=1,
                                             sourceRevisionHookDeadline=1)
        trace.note.assert_called_once_with('laya_source_hook_deadline')
        trace.final.assert_not_called()

    def test_card_parser_startup_does_not_consume_the_source_read_budget(self):
        from memvane.recall import verified_rows as current
        from memvane.wiki.card import api as card

        path = 'concepts/heron.md'
        rows = [{'path': path, 'body': (self.fixture.wiki / path).read_text(encoding='utf-8')}]
        normalize_newlines = card.normalize_newlines
        for deadline, expected, reads in ((.100, (rows, {}), 1),
                                          (.018, ([], {path: 'source_hook_deadline'}), 0)):
            with self.subTest(deadline=deadline):
                now = 0.

                def cold_normalize(text):
                    nonlocal now
                    now += .020
                    return normalize_newlines(text)

                with mock.patch.object(current, 'time', SimpleNamespace(monotonic=lambda: now)), \
                        mock.patch.object(card, 'normalize_newlines', side_effect=cold_normalize), \
                        mock.patch.object(current, 'os', wraps=os) as raw:
                    result = current.filter_current_sources(rows, self.source_decision(), None, deadline,
                                                            RecallTrace())
                self.assertEqual(result, expected)
                self.assertEqual(raw.read.call_count, reads)

    def test_unused_request_time_is_available_without_taking_the_next_cards_share(self):
        from memvane.recall import verified_rows as current

        sources = [self.project / 'raw' / name for name in ('heron.md', 'glacier.md')]
        first, second = self.revision_rows([[path] for path in sources])
        for cards, durations, expected in (
                ([first], [.014], ([first], {})),
                ([first], [.031], ([], {first['path']: 'source_revision_budget'})),
                ([first, second], [.021, .003], ([second], {first['path']: 'source_revision_budget'}))):
            with self.subTest(durations=durations):
                now = 0.
                delays = iter(durations)

                def read(fd, size):
                    nonlocal now
                    now += next(delays)
                    return os.read(fd, size)

                with mock.patch.object(current, 'time', SimpleNamespace(monotonic=lambda: now)), \
                        mock.patch.object(current, 'os', wraps=os) as raw:
                    raw.read.side_effect = read
                    result = current.filter_current_sources(cards, self.source_decision(), None,
                                                            .100, RecallTrace())
                self.assertEqual(result, expected)
                self.assertEqual(raw.read.call_count, len(cards))

    def test_b14_edit_does_not_start_a_source_read_after_its_deadline(self):
        from memvane.journal import api as journal
        from memvane.recall import recall_scope, selected_recall, verified_rows as current
        decision = journal.select_route(str(self.project), action='recall')
        deadline = time.monotonic() + 2
        trace = mock.Mock(spec=RecallTrace)
        with ExitStack() as stack:
            selector = self.warm_selector(stack, lambda pool, **_kwargs: {
                'reason': 'selected', 'final_results': pool[:3]})
            stack.enter_context(recall_scope.recall_scope())
            recall_scope.set_edit_recall(deadline=deadline, selector_deadline=deadline - .1)
            clock = SimpleNamespace(monotonic=lambda: deadline)
            stack.enter_context(mock.patch.object(current, 'time', clock))
            opened = stack.enter_context(mock.patch.object(current, 'os', wraps=os))
            stack.enter_context(mock.patch.object(selected_recall, '_make_vector_source',
                                                  return_value=lambda: None))
            answer = selected_recall.serve_endpoint_recall(
                'claude', {'cwd': str(self.project), 'prompt': SHARED}, cwd=str(self.project),
                trace=trace, route_decision=decision)
        self.assertFalse(answer.rows)
        trace.note.assert_any_call('laya_source_hook_deadline')
        trace.final.assert_called_once_with('source_currentness_empty')
        self.assertEqual(selector.call_args.kwargs['lane'], 'edit')
        self.assertLess(selector.call_args.kwargs['deadline'], deadline)
        opened.open.assert_not_called()
        opened.read.assert_not_called()


class DryRunPreview(FixtureCase):
    def test_a_preview_route_answers_empty(self):
        fixture = make_project(self.home)
        note = fixture.write_note('notes/heron.md', NOTE)
        fixture.write_card('heron.md', title='Emerald heron', body=NOTE, sources=[note])
        fixture.commit('fixture')
        install = build_install(self, fixture, upto='prepared')
        before = len(install.events())
        result = recall_api.dry_run_recall(str(fixture.root), PROMPT, deadline=time.monotonic() + 10)
        self.assertEqual((result.route, result.outcome, result.reason),
                         ('preview', 'empty', 'initial_build_preview'))
        self.assertEqual(len(install.events()), before)


class DryRunSearchNeed(DryRunCase):
    CARDS = 1

    def test_observe_and_apply_search_need_modes(self):
        observed = recall_api.dry_run_recall(
            str(self.fixture.root), 'ok', deadline=time.monotonic() + 10, search_need='observe')
        self.assertIsNotNone(observed.search_need)
        self.assertEqual(observed.search_need['mode'], 'observe')
        self.assertEqual(observed.search_need['decision'], 'shadow_skip')

        with mock.patch('memvane.recall.reader_dispatch.approved_query_vector',
                        side_effect=AssertionError('vector fetched on skip')):
            skipped = recall_api.dry_run_recall(
                str(self.fixture.root), 'ok', deadline=time.monotonic() + 10, search_need='apply')
        self.assertEqual((skipped.outcome, skipped.reason, skipped.semantic_status),
                         ('empty', 'search_not_needed', 'skipped'))
        self.assertIsNone(skipped.semantic_list)
        self.assertEqual(skipped.fused_list, ())
        self.assertEqual(skipped.selector_result['reason'], 'search_not_needed')
        self.assertEqual(skipped.search_need['mode'], 'apply')
        self.assertEqual(skipped.search_need['decision'], 'skip')

        bad = recall_api.dry_run_recall(
            str(self.fixture.root), PROMPT, deadline=time.monotonic() + 10, search_need='bogus')
        self.assertEqual((bad.outcome, bad.reason), ('refused', 'invalid_search_need_mode'))
