"""Overview and install views over a real selected install, its registry row and real event rows.

The install is built and selected through the install use cases, registered
the way setup registers it (``registry.api.after_setup``), and its events are
written by ``diagnostics.api.emit`` (the hook writer). Nothing here writes a
registry row or an event line by hand.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from memvane.diagnostics import api as diagnostics
from memvane.registry import api as registry
from memvane.ui import read_adapters
from tests.support.case import FixtureCase


def tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob('*')):
        if path.is_file() and not path.is_symlink():
            digest.update(str(path).encode() + path.read_bytes())
    return digest.hexdigest()


class OverviewTests(FixtureCase):
    def setUp(self):
        super().setUp()
        from tests.support.install_builder import build_install
        from tests.support.project import make_project
        self.project = make_project(self.home, name='uiproj', dirname='uiproj')
        self.project.write_note('notes.md', 'Dashboard notes.\n')
        self.project.write_card('concepts/a.md', title='A', body='Alpha.\n')
        self.project.write_card('concepts/b.md', title='B', body='Beta.\n', status='generated')
        self.project.commit()
        self.install = build_install(self, self.project, install_id='c' * 32)
        outcome = registry.after_setup('activate-index-origin', str(self.project.root), str(self.install.state),
                                       {'status': 'selected', 'phase': 'selected'})
        self.assertIn(outcome['status'], ('registered', 'unchanged'), outcome)
        self.state = self.install.state
        self.id = self.install.install_id

    def emit(self, event, **fields):
        self.assertTrue(diagnostics.emit(event, state_root=self.state, install=self.id, host='claude',
                                         session='s' * 32, **fields))

    def test_overview_proves_the_install_and_summarizes_its_last_day(self):
        self.emit('recall', outcome='served', reason='selected', ms=120, count=2,
                  prompt=diagnostics.prompt_fields('secret prompt text'))
        self.emit('recall', outcome='empty', reason='no_candidates', ms=80, notes=['needs_extractor'])
        self.emit('recall.edit', outcome='served', reason='selected', ms=40)
        self.emit('wake.sync', outcome='failed', reason='sync_failed')
        self.emit('index.publish', outcome='published', generation='g1')
        before = tree_digest(self.state)
        seen = []
        view = read_adapters.overview(home=self.home, observe=lambda install, root: seen.append(install))
        self.assertEqual(tree_digest(self.state), before)
        self.assertEqual(view['snapshot']['state'], 'complete')
        self.assertEqual([group['installId'] for group in view['projects']], [self.id])
        self.assertEqual([row['installId'] for row in view['installs']], [self.id])
        self.assertEqual(seen, [self.id])
        main = view['projects'][0]['main']
        self.assertEqual((main['targetId'], main['kind'], main['branch'], main['displayRoot']),
                         (self.id, 'main', 'main', str(self.project.root)))
        self.assertEqual((main['cards']['verified'], main['cards']['generated']), (1, 1))
        # No lint has run for this checkout yet.
        self.assertEqual(main['wikiLint'], {'missingRelated': None, 'ambiguousRelated': None, 'duplicatePairs': None,
                                            'unreadable': None, 'checkedAt': None, 'interrupted': False})
        self.assertNotIn('wikiExtractor', view)
        inst = view['installs'][0]
        self.assertEqual(inst['recalls24h'], 2)
        self.assertGreaterEqual(inst['errors24h'], 1)
        self.assertIsNotNone(main['lastSyncAt'])
        self.assertIn('needs_extractor', [alert['code'] for alert in view['alerts']])
        self.assertNotIn('secret prompt text', json.dumps(view))

    def test_overview_explains_the_slo_metric_that_exceeded_its_target(self):
        for _ in range(20):
            self.emit('recall', outcome='served', reason='selected', ms=1250)
        install, = read_adapters.overview(home=self.home)['installs']
        self.assertEqual(install['slo'], 'over')
        hook, = [line for line in install['sloExceeded'] if line['line'] == 'hook']
        self.assertEqual((hook['p95'], hook['targetP95'], hook['n']), (1250, 1200, 20))

    def test_overview_warns_when_compile_reaches_wiki_publication_headroom(self):
        from entry import run as entry
        from memvane.store import types as store_types
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.workspace import api as workspace

        root = self.project.root
        bound = workspace.selected(root)
        job = {'ts': datetime.now(timezone.utc).isoformat(), 'engine': 'claude',
               'trigger': 'session_start_source', 'cwd': str(root),
               'source': {'kind': 'file', 'path': 'notes.md', 'collection': self.project.raw_name},
               'selectedRoute': workspace.route_identity(bound)}
        with pipeline.open_pipeline(root) as store:
            self.assertEqual(store.append_jobs('source', [job]), 1)
        fake = self.home / 'no-paid-extractor'
        fake.write_text('#!/bin/sh\nexit 99\n')
        fake.chmod(0o700)
        with patch.dict(os.environ, {'MEMVANE_EXTRACTOR_CLAUDE_BIN': str(fake)}):
            with patch.object(store_types, 'MAX_MEMBERS', 2):
                with patch.object(sys, 'argv', ['run.py', 'wiki-compile-worker', '--cwd', str(root),
                                               '--json', '--flush-all']):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(entry.main(), 0)
        self.assertEqual(pipeline.pipeline_summary(root)['capacityHeld'], 1)
        self.assertTrue(any(row.get('reason') == 'wiki_store_capacity_near'
                            for row in diagnostics.build_progress_events(self.state)))
        view = read_adapters.overview(home=self.home)
        warning, = [item for item in view['alerts'] if item['code'] == 'wiki_store_capacity_near']
        self.assertEqual((warning['severity'], warning['scope']['installId']), ('warn', self.id))
        self.assertIn('90%', warning['message'])
        later = datetime.now(timezone.utc) + timedelta(hours=25)
        self.assertEqual(read_adapters.install_digest(self.state, now=later, project_root=root)['warnings'],
                         {'wiki_store_capacity_near': 1})
        with pipeline.open_pipeline(root) as store:
            claimed = store.claim_jobs('source', os.getpid(), 'capacity-test')
            self.assertEqual(len(claimed), 1)
            store.finish_claim('source', 'capacity-test', [])
        self.assertNotIn('wiki_store_capacity_near', read_adapters.install_digest(
            self.state, project_root=root)['warnings'])

    def test_install_views_need_a_proved_target(self):
        self.emit('recall', outcome='served', reason='selected', ms=100)
        self.emit('recall', outcome='refused', reason='route_unproved', ms=10)
        self.emit('recall.edit', outcome='served', reason='selected', ms=30, degraded='worktree')
        target = read_adapters.resolve_target(self.id, home=self.home)
        self.assertEqual((target['kind'], target['routeState'], target['stateRoot']),
                         ('main', 'candidate', str(self.state)))
        recalls = read_adapters.install_recalls(self.id, home=self.home, limit=2)
        self.assertEqual((recalls['total'], len(recalls['items'])), (3, 2))
        stamps = [row['ts'] for row in recalls['items']]
        self.assertEqual(stamps, sorted(stamps, reverse=True))
        main_only = read_adapters.install_recalls(self.id, home=self.home, target=self.id)
        self.assertEqual(main_only['total'], 2)
        served = read_adapters.install_recalls(self.id, home=self.home, outcome='served')
        self.assertEqual(served['total'], 2)
        errors = read_adapters.install_errors(self.id, home=self.home)
        self.assertEqual([row['reason'] for row in errors['items']], ['route_unproved'])
        self.assertNotIn('detail', errors['items'][0])
        summary = read_adapters.install_summary(self.id, home=self.home)
        self.assertEqual(summary['routeState'], 'candidate')
        self.assertIn('hook', [line['line'] for line in summary['slo']])
        self.assertTrue(summary['summary'])
        for bad, code in ((f'{self.id}:{"0" * 12}', 'target_unknown'), ('d' * 32, 'target_unknown'),
                          ('nope', 'target_id_invalid')):
            with self.assertRaises(read_adapters.TargetError) as caught:
                read_adapters.resolve_target(bad, home=self.home)
            self.assertEqual(str(caught.exception), code)
        with self.assertRaises(read_adapters.TargetError):
            read_adapters.install_recalls(self.id, home=self.home, limit=0)
        with self.assertRaises(read_adapters.TargetError):
            read_adapters.install_summary(self.id, home=self.home, hours='-1')

    def test_wake_deferral_details_show_stored_codes_and_counts_on_request(self):
        self.emit('wake.compile', outcome='failed', reason='target_deferred', ms=49939,
                  detail='deferred:pending:unlabeled', path='private/source.md')
        self.emit('wake.compile', outcome='failed', reason='target_deferred', ms=320,
                  detail='deferred:pending:compile_backlog_not_reduced',
                  compilePass={'processed': 0, 'sourceRemaining': 1})
        self.emit('wake.compile', outcome='failed', reason='target_deferred', ms=25,
                  detail='deferred:pending:unlabeled',
                  compilePass={'processed': 2, 'sourceRemaining': 7, 'hold': 'extractor_budget'},
                  path='private/source.md')
        self.emit('wake.sync', outcome='failed', reason='target_deferred', ms=12,
                  detail='deferred:blocked:owner_busy', path='private/source.md')
        self.emit('wake.compile', outcome='failed', reason='target_deferred', ms=7,
                  detail='untrusted private text', compilePass={'processed': True, 'sourceRemaining': -1})
        self.emit('wiki.compile.write', outcome='failed', reason='missing_title',
                  findings=['missing_title', 'missing_summary', 'untrusted private text'], writerExitCode=0)
        brief = read_adapters.install_errors(self.id, home=self.home)
        self.assertTrue(all('detail' not in item for item in brief['items']))
        rich = read_adapters.install_errors(self.id, home=self.home, details=True)
        text = '\n'.join(item['detail'] for item in rich['items'])
        self.assertIn('deferred:pending:unlabeled', text)
        self.assertIn('기존 이벤트에 원인 코드가 없습니다.', text)
        self.assertIn('deferred:pending:compile_backlog_not_reduced', text)
        self.assertIn('남은 위키 원문·갱신 대기가 줄어들지 않았습니다.', text)
        self.assertIn('49.939초', text)
        self.assertIn('이번 회차의 추출 호출 예산', text)
        self.assertIn('처리  2건', text)
        self.assertIn('잔여 원문  7건', text)
        self.assertIn('deferred:blocked:owner_busy', text)
        self.assertIn('작성기 실패 코드  missing_title', text)
        self.assertIn('후보 검사 결과  missing_title, missing_summary', text)
        self.assertIn('프로세스 종료 코드  0', text)
        self.assertNotIn('private', text)
        self.assertNotIn('-1건', text)
        self.assertTrue(all(item['diagId'] is None for item in rich['items']))

    def test_a_route_that_no_longer_proves_the_install_is_refused(self):
        route = self.project.root / '.memvane' / 'route.json'
        self.assertTrue(route.exists())
        saved = route.read_bytes()
        route.write_bytes(b'{}')
        try:
            with self.assertRaises(read_adapters.TargetError) as caught:
                read_adapters.resolve_target(self.id, home=self.home)
            self.assertEqual((str(caught.exception), caught.exception.status), ('target_unproved', 409))
            view = read_adapters.overview(home=self.home)
            inst = view['installs'][0]
            self.assertEqual((inst['recalls24h'], inst['slo']), (0, 'no-data'))
        finally:
            route.write_bytes(saved)
