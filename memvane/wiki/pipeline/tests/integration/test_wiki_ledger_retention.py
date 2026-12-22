"""Retention promotes the terminal review and removes its job in one write."""
import os
import hashlib
import time
from unittest.mock import patch

from memvane.wiki.pipeline import api as pipeline, retention
from memvane.wiki.pipeline.types import DAY_NS, VERIFY_PROOF_KIND
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.project import make_project


class WikiLedgerRetention(FixtureCase):
    def test_wiki_ledger_promote_before_prune_p11(self):
        project = make_project(self.home, git=False)
        root = project.root.resolve()
        rev = project.revision(project.write_note('decision.md', 'Decision evidence.'))
        image = b'# Retention\n\nDecision evidence.\n'
        target = '.memvane/wiki/concepts/retention.md'
        job = {'targetPath': target, 'engine': 'claude', 'sourceRevisions': [rev],
               'expectedTargetHash': hashlib.sha256(image).hexdigest()}
        manifest = {'targetPath': target, 'action': 'created', 'sourceHash': rev['sha256']}
        with workspace.card_write_lock(root), workspace.mutation_lock(root):
            self.assertTrue(verify.publish_first_card(root, project.wiki, job, image, review=True, manifest=manifest))

        promote = retention._promote_pruned_verify_verdicts

        def interrupt(*args):
            promote(*args)
            raise InterruptedError('after retention writes the verdict')

        with pipeline.open_pipeline(root) as store:
            [claim] = store.claim_jobs('verify', os.getpid(), 'verify')
            job_id = claim['jobId']
            self.assertTrue(store.record_verify_verdict(job_id, 'verify', {'verdict': 'inconclusive', 'engine': 'claude'}))
            self.assertTrue(store.finish_verify_job(job_id, 'verify', 'done', 'kept'))
            self.assertEqual(store.suppression_rows(VERIFY_PROOF_KIND), {})
            now = time.time_ns() + 31 * DAY_NS
            with patch.object(retention, '_promote_pruned_verify_verdicts', interrupt), self.assertRaises(InterruptedError):
                store.prune_terminal(now)
            self.assertEqual(len(store.verify_job_records()), 1)
            self.assertEqual(store.suppression_rows(VERIFY_PROOF_KIND), {})
            self.assertEqual(store.prune_terminal(now)['verifyJobs'], 1)
            self.assertEqual(store.verify_job_records(), [])
            self.assertEqual(len(store.suppression_rows(VERIFY_PROOF_KIND)), 1)
            self.assertEqual(store.prune_terminal(now)['verifyJobs'], 0)
            self.assertEqual(len(store.suppression_rows(VERIFY_PROOF_KIND)), 1)
