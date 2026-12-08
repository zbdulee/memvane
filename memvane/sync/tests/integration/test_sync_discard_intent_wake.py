"""R15-C3 regression test: sync work discovery detects pending Stage C discard_intent rows.

Even when compile/verify/refresh/dedup queues are empty, J2 is closed, and
``sourceScan.enabled`` is False, ``_has_open_wiki_work`` returns True while any
``prepared`` or ``committed`` ``discard_intent`` remains, and False once recovered.
"""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

from memvane.settings import types as settings_types
from memvane.sync import product_sync_worker
from memvane.wiki.card import api as wiki_card
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import DISCARD_INTENT_KIND
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support import settings_fake
from tests.support.case import FixtureCase
from tests.support.engines_fake import FakeEngines
from tests.support.install_builder import build_install
from tests.support.project import make_project

CARD_REL = '.memvane/wiki/concepts/sync-wake.md'
SOURCE_REL = 'docs/sync-wake.md'
FAIL_VERDICT = {
    'verdict': 'fail',
    'claims': [{'claim': 'c', 'supported': False, 'quote': '', 'sourcePath': SOURCE_REL}],
    'reasons': ['unsupported'],
}


class SyncDiscardIntentWakeTests(FixtureCase):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.home, name='sync-discard', dirname='sync-discard', git=True)
        self.root = self.project.root.resolve()
        self.source = self.project.write_note(SOURCE_REL, '# Sync Wake\n\nBody.\n')
        self.project.commit('initial')
        build_install(self, self.project, install_id=hashlib.sha256(b'sync-discard').hexdigest()[:32])
        target = self.home / '.hermes/plugins/memvane/memvane/settings/types.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(settings_types.__file__).read_bytes())

    def _publish_and_prepare_two_negatives(self):
        rev = self.project.revision(self.source)
        rev_lines = 'sourceRevisions:\n' + '\n'.join('  - ' + item for item in wiki_card.dump_source_revisions([rev]))
        text = (
            f'---\ntitle: "Sync Wake"\nstatus: generated\ncreatedBy: memvane\n{rev_lines}\n---\n\n'
            '<!-- qmd:auto:start id="main" sourceHash="abc123" -->\n## Summary\nBody.\n<!-- qmd:auto:end -->\n'
        )
        image = text.encode('utf-8')
        sources = [{'kind': 'file', 'path': SOURCE_REL, 'collection': self.project.raw_name}]
        job = {
            'ts': '2026-07-04T00:00:00Z', 'kind': 'review', 'targetPath': CARD_REL,
            'expectedTargetHash': hashlib.sha256(image).hexdigest(),
            'sources': sources, 'sourceRevisions': [rev], 'authoritativeSources': sources,
            'sourceHash': 'abc123', 'engine': 'claude', 'trigger': 'post_tool_source',
        }
        manifest = {'action': 'created', 'targetPath': CARD_REL, 'sourceHash': 'abc123',
                    'status': 'generated', 'engine': 'claude'}
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            ok = verify.publish_first_card(
                self.root, self.root / '.memvane/wiki', job, image, review=True, manifest=manifest,
            )
        self.assertTrue(ok)
        cfg = settings_fake.expanded(self.project, compile={'sourceScan': {'enabled': False}})
        fake = FakeEngines({'verify': FAIL_VERDICT}).install(self)
        with mock.patch.object(workspace, 'request_sync', return_value=True):
            verify.run(self.root, cfg, cfg['compile'])
        verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        return cfg, fake

    def test_has_open_wiki_work_detects_prepared_and_committed_discard_intents_with_empty_queues(self):
        cfg, fake = self._publish_and_prepare_two_negatives()
        with pipeline.open_pipeline(self.root, readonly=True) as s:
            store_cls = type(s)
        # Crash after exchange -> prepared discard_intent remains; close J2 so all queues are empty.
        with mock.patch.object(
            store_cls,
            '_commit_discard_stage3',
            side_effect=sqlite3.OperationalError('crash before stage3'),
        ):
            verify.run(self.root, cfg, cfg['compile'])
        with pipeline.open_pipeline(self.root) as store:
            store._conn.execute(
                "UPDATE verify_jobs SET state='done', reason='changed_before_verify', "
                "claim_pid=NULL, claim_token=NULL WHERE state != 'done'"
            )
            store._conn.commit()
            self.assertEqual(store.suppression_rows(DISCARD_INTENT_KIND)[CARD_REL]['payload']['state'], 'prepared')

        self.assertTrue(product_sync_worker._has_open_wiki_work(self.root))

        # Roll forward with transient unlink failure -> committed cleanup intent remains.
        real_unlink = os.unlink

        def fail_discard_unlink(path, *a, **kw):
            if '.discard-' in str(path):
                raise OSError(errno.EIO, 'transient unlink')
            return real_unlink(path, *a, **kw)

        with mock.patch('os.unlink', side_effect=fail_discard_unlink):
            with pipeline.open_pipeline(self.root) as store:
                store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertTrue(product_sync_worker._has_open_wiki_work(self.root))

        # Finish cleanup -> _has_open_wiki_work returns False!
        with pipeline.open_pipeline(self.root) as store:
            rec = store.recover_discard_intents(self.root, self.root / '.memvane/wiki')
        self.assertEqual(rec['cleaned'], 1)
        self.assertFalse(product_sync_worker._has_open_wiki_work(self.root))


if __name__ == '__main__':
    unittest.main()
