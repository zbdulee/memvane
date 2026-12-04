"""A confirmed manual Selector switch keeps its project receipts and approval."""
from __future__ import annotations

from unittest import mock

from memvane.journal import api as journal
from memvane.learning import selector_maintenance
from memvane.learning.context_learning import candidate_apply, inference_identity, manual_selection
from memvane.learning.tests.integration.test_model_rollback_110 import Case


class ManualSelection(Case):
    def patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def configured(self, case):
        case.receipt['namespace'] = inference_identity._private_state(case.root)
        case.json(case.root / inference_identity.RECEIPT, case.receipt)
        case.json(case.root / inference_identity.BINDING, manual_selection._binding(case.receipt))
        with case.db(None) as db:
            db.executemany(
                "INSERT INTO cases(project_key,project_root,request_id,input_sha256,sample,bodies,corpus_fingerprint,"
                "captured_at,split,family_keys,use_state,status) VALUES(?,?,?,?,?,?,?,?,?,?,'active','gold')",
                ((row[0], row[7], row[1], row[2], row[3], row[4], 'corpus', 1., row[6], '[]') for row in case.train))
        self.patch(manual_selection, '_scope', return_value=(case.project, case.root, case.policy))
        self.patch(selector_maintenance, '_selected_route', return_value={'installId': 'a' * 32})
        self.patch(journal, 'verify_selected_route_for_write')
        self.patch(manual_selection, '_announce')
        self.patch(manual_selection, '_schedule_resume')

    def revision(self, case):
        return manual_selection._revision(*manual_selection._current(case.root))

    def select(self, case, model, revision=None, install='a' * 32):
        return manual_selection.select(case.project, model, install_id=install,
                                         expected_revision=revision or self.revision(case))

    def test_selects_base_and_returns_to_the_applied_checkpoint_without_rejecting_it(self):
        case = self.fixture()
        self.configured(case)
        self.assertEqual(case.run_apply()['status'], 'applied')
        revision = self.revision(case)
        self.assertEqual(self.select(case, 'base'), {'status': 'selected', 'activeId': 'base'})
        self.assertEqual(self.read(case, 'active-checkpoint.json'), case.old)
        self.assertEqual(self.select(case, case.cycle, revision)['status'], 'conflict')
        self.assertEqual(self.select(case, case.cycle)['status'], 'selected')
        self.assertEqual(self.read(case, 'active-checkpoint.json')['cycle_id'], case.cycle)
        self.assertEqual(candidate_apply.read_journal(case.root)['phase'], 'activated')
        candidate_apply.readable(case.root)

    def test_refuses_a_changed_artifact_and_another_install(self):
        case = self.fixture()
        self.configured(case)
        self.assertEqual(case.run_apply()['status'], 'applied')
        self.assertEqual(self.select(case, 'base', install='b' * 32)['status'], 'unavailable')
        case.write(case.root / 'base.artifact', b'changed')
        self.assertEqual(self.select(case, 'base')['status'], 'unavailable')
        self.assertEqual(self.read(case, 'active-checkpoint.json')['cycle_id'], case.cycle)
        self.assertFalse((case.root / manual_selection.INTENT).exists())

    def test_does_not_select_a_published_checkpoint_whose_cases_were_revoked(self):
        case = self.fixture()
        self.configured(case)
        self.assertEqual(case.run_apply()['status'], 'applied')
        self.assertEqual(self.select(case, 'base')['status'], 'selected')
        with case.db(None) as db:
            db.execute("UPDATE cases SET use_state='historical'")
        self.assertEqual(self.select(case, case.cycle)['status'], 'unavailable')
        self.assertEqual(self.read(case, 'active-checkpoint.json'), case.old)

    def test_catalog_marks_a_retained_checkpoint_with_rotated_cases_unselectable(self):
        case = self.fixture()
        self.configured(case)
        self.assertEqual(case.run_apply()['status'], 'applied')
        self.assertEqual(self.select(case, 'base')['status'], 'selected')

        def historical_choice():
            catalog = manual_selection.models(case.project)
            self.assertEqual(catalog['status'], 'ready')
            return next(item for item in catalog['choices'] if item['id'] == case.cycle)

        with mock.patch.object(manual_selection, '_check_case', side_effect=AssertionError('private source read')):
            self.assertTrue(historical_choice().get('available', True))
            with case.db(None) as db:
                db.execute("DELETE FROM cases WHERE request_id='train-0'")
            choice = historical_choice()
        self.assertFalse(choice['available'])
        self.assertEqual(choice['unavailableReason'], 'selector_model_source_unavailable')
        self.assertEqual(choice['exactRate'], case.stage['metrics']['candidate']['exact_rate'])
        self.assertEqual(self.select(case, case.cycle)['status'], 'unavailable')

    def test_interrupted_switch_finishes_from_its_confirmed_intent(self):
        case = self.fixture()
        self.configured(case)
        self.assertEqual(case.run_apply()['status'], 'applied')
        put = candidate_apply.put

        def interrupt(path, row):
            if path.name == 'active-checkpoint.json':
                raise OSError('fixture stop')
            return put(path, row)

        with mock.patch.object(candidate_apply, 'put', side_effect=interrupt):
            self.assertEqual(self.select(case, 'base')['status'], 'deferred')
        self.assertTrue((case.root / manual_selection.INTENT).exists())
        self.assertEqual(manual_selection.resume(case.root, case.project), 'base')
        self.assertEqual(self.read(case, 'active-checkpoint.json'), case.old)
        self.assertFalse((case.root / manual_selection.INTENT).exists())
        candidate_apply.readable(case.root)

    def activate_another_case(self, case, incumbent_sha):
        from memvane.learning.context_learning import automatic_cohort, automatic_staging, runtime_authorization
        from memvane.learning.context_learning.learning_queue import LearningQueue
        from memvane.learning.context_learning.local_cycle import _hash
        from memvane.learning.context_learning.store import canonical

        job = LearningQueue(case.root).plan(case.train, approval=runtime_authorization.proposal_sha256(case.grant),
                                            cohort='test', family='another-fixture-family', minimum=5, maximum=100)
        path = case.root / 'cycles' / job['id'] / 'candidate.artifact'
        path.parent.mkdir(mode=0o700)
        case.write(path, b'newer application')
        # This is a base-trained candidate from an older writer. Its held-out
        # cases were captured after the incumbent's training rows (at time 1).
        validation = [(*row[:11], 2., *row[12:]) for row in case.validation]
        stage = {**case.stage, 'artifactPath': str(path), 'artifactSha256': _hash(path),
                 'metrics': {**case.stage['metrics'], 'incumbentArtifactSha256': incumbent_sha,
                             'validationEvidenceSha256': automatic_staging._case_evidence(validation)}}
        with case.db(None) as db:
            db.execute('INSERT INTO cycles VALUES (?,?,?,?,NULL)', (job['id'], 'staged_evaluated', canonical(stage), 1.))
        with mock.patch.object(automatic_cohort, 'training_and_validation', return_value=(case.train, validation)):
            return candidate_apply.apply_candidate(case.root, case.policy, job['id'], transport=case.transport)

    def test_preserves_an_older_workers_committed_pointer_after_a_pending_intent(self):
        case = self.fixture()
        self.configured(case)
        self.assertEqual(case.run_apply()['status'], 'applied')
        before = self.read(case, manual_selection.POINTER)

        def interrupt(_root, _row, _project):
            raise OSError('fixture stop before receipt writes')

        with mock.patch.object(manual_selection, '_reconcile', side_effect=interrupt):
            self.assertEqual(self.select(case, 'base')['status'], 'deferred')
        # The normal application writer has no dependency on the manual intent file.
        other = self.activate_another_case(case, before['artifact_sha256'])
        self.assertEqual(other['status'], 'applied', other)
        latest = self.read(case, manual_selection.POINTER)
        self.assertNotEqual(before, latest)
        self.assertIsNone(manual_selection.resume(case.root, case.project))
        self.assertEqual(self.read(case, manual_selection.POINTER), latest)
        self.assertFalse((case.root / manual_selection.INTENT).exists())

    def test_score_only_refusal_is_offered_and_manual_selection_uses_native_activation(self):
        from memvane.learning import project_inspection
        from memvane.learning.context_learning.evaluation_queue import EvaluationQueue
        from memvane.learning.context_learning.store import canonical

        case = self.fixture()
        self.configured(case)
        case.stage['metrics']['candidate']['exact_rate'] = .5
        with case.db(None) as db:
            db.execute('UPDATE cycles SET evidence=?', (canonical(case.stage),))
        self.assertEqual(case.run_apply()['reason'], 'apply_quality_regression')
        queue = EvaluationQueue(case.root)
        eval_job = queue.ensure(case.cycle, 'a' * 64, 'b' * 64)
        queue.finish(eval_job['id'], 'completed')
        queue.reject(case.cycle, 'apply_quality_regression')
        with mock.patch.object(project_inspection, '_grant', return_value=case.grant):
            catalog = manual_selection.models(case.project)
        self.assertEqual(catalog['choices'][-1],
                         {'id': case.cycle, 'exactRate': .5, 'microF1': None,
                          'cases': 50, 'scoreKind': 'evaluation'})
        with mock.patch.object(candidate_apply, 'service_transport', return_value=case.transport):
            result = self.select(case, case.cycle, revision=catalog['revision'])
        self.assertEqual(result, {'status': 'selected', 'activeId': case.cycle})
        self.assertTrue(candidate_apply.read_journal(case.root)['manual'])
        self.assertEqual(case.events, ['prepare', 'prepare', 'activate'])

    def test_manual_apply_bypasses_only_the_score_comparison(self):
        from memvane.learning.context_learning.store import canonical

        case = self.fixture()
        case.stage['metrics']['candidate']['exact_rate'] = .5
        with case.db(None) as db:
            db.execute('UPDATE cycles SET evidence=?', (canonical(case.stage),))
        self.assertEqual(case.run_apply()['reason'], 'apply_quality_regression')
        self.assertEqual(case.run_apply(manual=True)['status'], 'applied')
        self.assertTrue(candidate_apply.read_journal(case.root)['manual'])

        changed = self.fixture()
        changed.stage['metrics']['candidate']['exact_rate'] = .5
        changed.stage['sourceActiveAtStage'] = False
        with changed.db(None) as db:
            db.execute('UPDATE cycles SET evidence=?', (canonical(changed.stage),))
        self.assertEqual(changed.run_apply(manual=True)['reason'], 'apply_source_or_artifact_changed')

    def test_manual_selection_allows_synthetic_and_blocks_default_enrolled_projects(self):
        from memvane.learning import project_learning_setup as setup

        case = self.fixture()
        self.configured(case)
        self.assertEqual(case.run_apply()['status'], 'applied')
        journal_path = case.root / setup.NAME

        # Synthetic-staged projects keep per-project manual selection.
        case.json(journal_path, {
            'phase': 'activated',
            'plan': {'mode': setup.SYNTHETIC_STAGED, 'projectRoot': str(case.project.resolve()),
                     'namespaceRoot': str(case.root)},
        })
        catalog = manual_selection.models(case.project)
        self.assertEqual(catalog['status'], 'ready')
        self.assertEqual(self.select(case, 'base', revision=catalog['revision']),
                         {'status': 'selected', 'activeId': 'base'})

        # Default-enrolled projects are governed by the account-global Selector.
        case.json(journal_path, {
            'phase': 'activated',
            'plan': {'mode': setup.DEFAULT_TEACHER, 'projectRoot': str(case.project.resolve()),
                     'namespaceRoot': str(case.root)},
        })
        blocked_catalog = manual_selection.models(case.project)
        self.assertEqual((blocked_catalog['status'], blocked_catalog['reason'], blocked_catalog['choices']),
                         ('global_managed', 'global_selector_managed', []))
        self.assertEqual(self.select(case, case.cycle),
                         {'status': 'unavailable', 'reason': 'global_selector_managed'})
