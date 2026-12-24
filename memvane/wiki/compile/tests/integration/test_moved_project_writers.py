"""No wiki writer that still holds a moved project's old path creates it again."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from memvane.kernel import paths
from memvane.settings import api as settings
from memvane.wiki.card import api as card
from memvane.wiki.intake import api as intake
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import PipelineError
from memvane.wiki.workspace import api as workspace
from tests.support.case import FixtureCase
from tests.support.project import make_project

COMPILE = Path('.memvane/compile')
# A folder that leaves between two checks is an unsafe path to the ledger.
REFUSED = (FileNotFoundError, PipelineError)
ROW = {'kind': 'source', 'source': {'path': 'docs/a.md'}}


def refresh(root):
    failed = []
    return card.record_pending_refresh(root, 'docs/a.md', 'claude', error_out=failed), failed


# Each writer with what it answers when the project folder is gone.
WRITERS = {
    'open_pipeline': (pipeline.open_pipeline, REFUSED),
    'ledger_claim': (lambda root: workspace.claim_queue(root / COMPILE / 'source-queue.jsonl'),
                     FileNotFoundError),
    'source_enqueue': (lambda root: intake.append_source_jobs(root / COMPILE / 'source-queue.jsonl', [ROW]),
                       FileNotFoundError),
    'jsonl_append': (lambda root: intake.append_source_jobs(root / COMPILE / 'other.jsonl', [ROW]),
                     FileNotFoundError),
    'publish_card': (lambda root: pipeline.publish_card(root, root / '.memvane/wiki', 'concepts/a.md', '# A\n'),
                     FileNotFoundError),
    'queue_path': (workspace.safe_queue_path, None),
    'compile_dir': (lambda root: settings.compile_dir(root, create=True), None),
    'managed_dir': (lambda root: paths.safe_managed_dir(root, '.memvane/wiki'), None),
    'pending_refresh': (refresh, (None, ['failed'])),
}


class MovedProjectWriters(FixtureCase):
    def answer(self, name, root):
        call, expected = WRITERS[name]
        if expected is REFUSED or isinstance(expected, type):
            with self.assertRaises(expected):
                call(root)
        else:
            self.assertEqual(call(root), expected)

    def test_a_missing_project_is_not_created(self):
        for name in WRITERS:
            with self.subTest(writer=name):
                root = self.tmp.resolve() / ('gone-' + name)
                self.answer(name, root)
                self.assertFalse(root.exists())

    def test_a_move_after_the_first_level_is_not_undone(self):
        mkdir = Path.mkdir
        for name in WRITERS:
            root, away = self.tmp.resolve() / ('here-' + name), self.tmp.resolve() / ('away-' + name)
            root.mkdir()

            def moving(path, *args, root=root, away=away, **options):
                mkdir(path, *args, **options)
                if path == root / '.memvane' and not away.exists():
                    os.rename(root, away)

            with self.subTest(writer=name), patch.object(Path, 'mkdir', moving):
                self.answer(name, root)
                self.assertEqual((root.exists(), away.is_dir()), (False, True))

    def test_an_existing_project_still_gets_its_folders(self):
        for name, (call, _expected) in WRITERS.items():
            with self.subTest(writer=name):
                project = make_project(self.home, name=name.replace('_', '-'), dirname=name, git=False)
                call(project.root)
                made = '.memvane/wiki' if name in ('publish_card', 'managed_dir') else COMPILE
                self.assertTrue((project.root / made).is_dir())
