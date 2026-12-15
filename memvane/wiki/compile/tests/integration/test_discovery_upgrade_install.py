"""Selected sync and compilation over a release writer's discovery cursor."""
import argparse
import json
from itertools import product
from pathlib import Path
from unittest.mock import patch

from memvane.wiki.compile import wiki_compile_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.intake import api as intake
from memvane.wiki.workspace import api as workspace, types as workspace_types
from tests.support.case import FixtureCase
from tests.support.install_builder import build_install
from tests.support.project import make_project
from tests.support.source_receipts import extract_sources
from tests.support.queue_files import pending_text
from tests.support.settings_fake import expanded, use_config
from tests.support.wiki_handoff import build_released_skip_paths_install, released_cursor_writer, released_source_batch


class DiscoveryUpgradeInstall(FixtureCase):
    def accept(self):
        grant = intake.record_grant(self.decision, 'sync', engine='codex')
        self.assertTrue(intake.activate_grant(self.decision, 'sync', grant))

    def assert_paid_source_then_quiet(self, install, project, raw, *, force_full=True):
        from memvane.wiki.pipeline import api as pipeline

        queue = workspace.safe_queue_path(project.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        cfg = expanded(project, compile={'mode': 'auto-wiki', 'triggers': ['post_sync_source'],
                                         'extractor': {'builtins': ['codex']}, 'verify': {'enabled': True}})
        use_config(self, project, cfg)
        record, = workspace.read_queue(queue)
        self.assertEqual(record[1]['source']['path'], raw)
        quote = (project.root / raw).read_text().strip()
        answer = {'candidates': [{'title': 'Reopened tagged source', 'canonicalKey': 'reopened-tagged-source',
                  'summary': quote, 'suggestedType': 'concept', 'confidence': 'high'}]}
        verdict = {'verdict': 'pass', 'reasons': [],
                   'claims': [{'claim': quote, 'quote': quote, 'supported': True}]}
        with patch.object(engines, 'run_extractor', side_effect=[(answer, None, 0), (verdict, None, 0)]) as adapter:
            worker._main_locked(argparse.Namespace(json=False, flush_all=True), project.root, cfg,
                                cfg['compile'], queue, workspace.selected(project.root))
            payloads = [call.args[1] for call in adapter.call_args_list]
        extract, review = payloads
        self.assertEqual((extract['source']['path'], review['task']), (raw, 'verify'))
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            receipt, = store.suppression_rows('source_extraction_result').values()
            self.assertEqual((receipt['bodyHash'], receipt['payload']['outcome']),
                             (project.revision(project.root / raw)['sha256'], 'cards_written'))
        if force_full:
            Path(released_cursor_writer(self, workspace.selected(project.root)[0], 'path')['path']).unlink()
        self.decision = workspace.selected(project.root)[0]
        self.accept()
        next_report = install.run_sync()['wikiDiscovery']
        self.assertEqual((next_report.get('queued', 0), next_report['receiptHits']), (0, int(force_full)))
        self.assertEqual(pending_text(queue), '')
        with install.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM s_cards WHERE eligible=1 AND gen_to IS NULL "
                                        "AND path='concepts/reopened-tagged-source.md'").fetchone(), (1,))
        return receipt

    def test_u21_release_worker_finishes_before_current_discovery_checks_the_verified_sibling(self):
        from memvane.wiki.pipeline import api as pipeline

        project = make_project(self.home, dirname='upgrade-ledger')
        raw = 'docs/a.md'
        project.write_note(raw, 'The release extracted no candidates from these bytes.\n')
        free = project.write_note('docs/b.md', 'This sibling has current verified evidence.\n')
        project.commit()
        install = build_install(self, project)
        self.decision = install.select()
        cursor = Path(released_cursor_writer(self, self.decision, 'path')['path'])
        cursor.unlink()
        released_cursor_writer(self, self.decision, 'seed')
        cfg = expanded(project, compile={'triggers': ['post_sync_source'], 'verify': {'enabled': False},
                                        'extractor': {'builtins': ['codex']}})
        released_source_batch(self, project, cfg, [raw])
        project.publish_card('concepts/sibling.md', title='Verified sibling', sources=[free],
                             body='This sibling has current verified evidence.')
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            self.assertEqual(store.suppression_rows('source_extraction_result'), {})
        self.accept()
        report = install.run_sync()['wikiDiscovery']
        self.assertEqual((report['mode'], report['rediscoveredRevisions'], report['workerFreeKeys'],
                          report['queued']), ('full', 2, 1, 1))
        self.assert_paid_source_then_quiet(install, project, raw)

    def test_u06_tag_pending_waits_for_a_current_grant_before_extracting_the_new_revision(self):
        project = make_project(self.home, dirname='upgrade-pending')
        raw = 'docs/note.md'
        project.write_note(raw, 'The last accepted source.\n')
        project.commit()
        install = build_install(self, project)
        self.decision = install.select()
        cursor = Path(released_cursor_writer(self, self.decision, 'path')['path'])
        cursor.unlink()
        released_cursor_writer(self, self.decision, 'seed')
        project.write_note(raw, 'A revision still pending in the released cursor.\n')
        released_cursor_writer(self, self.decision, 'scan')
        self.assertEqual(len(json.loads(cursor.read_bytes())['pending']), 1)
        queue = workspace.safe_queue_path(project.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        held = install.run_sync()['wikiDiscovery']
        self.assertEqual((held['mode'], held['pending'], workspace.read_queue(queue)), ('full', 1, []))
        self.decision = install.select()
        self.accept()
        self.assertEqual(install.run_sync()['wikiDiscovery']['queued'], 1)
        self.assert_paid_source_then_quiet(install, project, raw)

    def test_u07_only_an_edit_after_the_released_scan_uses_a_paid_entry(self):
        project = make_project(self.home, dirname='post-release-edit')
        raw = 'docs/note.md'
        note = project.write_note(raw, 'Last indexed release revision.\n')
        project.commit()
        install = build_install(self, project)
        self.decision = install.select()
        cursor = Path(released_cursor_writer(self, self.decision, 'path')['path'])
        cursor.unlink()
        released_cursor_writer(self, self.decision, 'seed')
        old_sha = project.revision(note)['sha256']
        self.assertEqual(set(json.loads(cursor.read_bytes())['rawSnapshot'].values()), {old_sha})
        project.publish_card('concepts/old-revision.md', title='Last released revision',
                             body='The SHA from the old raw scan.\n', sources=[note])
        project.write_note(raw, 'A new revision after the last released scan.\n')
        self.accept()
        report = install.run_sync()['wikiDiscovery']
        self.assertEqual((report['mode'], report['rediscoveredRevisions'], report['queued']), ('full', 1, 1))
        receipt = self.assert_paid_source_then_quiet(install, project, raw)
        self.assertNotEqual(receipt['bodyHash'], old_sha)

    def test_u04_source_policy_removal_reuses_one_card_and_creates_one_receipt(self):
        project = make_project(self.home, dirname='release-excluded-sources', skip_paths=('notes-private',))
        free = project.write_note('docs/notes-private/a.md', 'A current card can prove this excluded revision.\n')
        raw = 'docs/notes-private/b.md'
        project.write_note(raw, 'A source never admitted by the released policy.\n')
        project.commit()
        install = build_install(self, project)
        self.decision = install.select()
        before = project.publish_card('concepts/previously-reviewed.md', title='Previously reviewed',
                                      body='Verified before exclusion.\n', sources=[free]).read_bytes()
        cursor = Path(released_cursor_writer(self, self.decision, 'path')['path'])
        cursor.unlink()
        released_cursor_writer(self, self.decision, 'seed')
        self.accept()
        initial = install.run_sync()['wikiDiscovery']
        self.assertEqual((initial['mode'], initial['rediscoveredRevisions'], initial.get('queued', 0)), ('full', 0, 0))
        project.write_settings(skip_paths=[])
        self.decision = install.select()
        self.accept()
        included = install.run_sync()['wikiDiscovery']
        self.assertEqual((included['mode'], included['rediscoveredRevisions'], included['workerFreeKeys'],
                          included['queued']), ('full', 2, 1, 1))
        self.assert_paid_source_then_quiet(install, project, raw)
        self.assertEqual((project.wiki / 'concepts/previously-reviewed.md').read_bytes(), before)

    def test_u03_u05_u10_settings_apply_reopens_only_the_unproved_source(self):
        from memvane.registry import api as registry
        from memvane.ui import project_settings

        for index, damage in enumerate((False, True)):
            with self.subTest(damaged_cursor=damage):
                install, project, route, cursor, head = build_released_skip_paths_install(
                    self, rules=('build', 'omit', '/docs/note.md'), dirname=f'ui-upgrade-{index}',
                    install_id=str(index + 1) * 32)
                raw = 'rebuild/a.md'
                project.write_note(raw, 'Released compile skips this directory substring.\n')
                old_scan = released_cursor_writer(self, route, 'scan_accepted')
                self.assertEqual(old_scan.get('queued', 0), 0)
                free = project.root / 'docs/omit/b.md'
                hidden = project.root / 'docs/note.md'
                images = [project.publish_card('concepts/' + name + '.md', title=name,
                          body=source.read_text(), sources=[source]) for name, source in (
                              ('verified-before-upgrade', free), ('hidden-after-upgrade', hidden))]
                before = [image.read_bytes() for image in images]
                if damage:
                    cursor.write_bytes(b'{"schema":')
                else:
                    locked = released_cursor_writer(self, route, 'publish_locked')
                    self.assertEqual(locked['reason'], 'wiki_discovery_lock_busy')
                    self.assertNotEqual(locked['generation'], head)
                cursor_before = cursor.read_bytes()
                registry.after_setup('activate-index-origin', str(project.root), str(install.state),
                                     {'status': 'selected', 'phase': 'selected'})
                proposal = {'skipPaths': ['/docs/note.md']}
                preview = project_settings.preview_project_settings(install.install_id, proposal, home=self.home)
                with patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write'), \
                        patch.object(project_settings, '_write_settings_atomic',
                                     wraps=project_settings._write_settings_atomic) as write:
                    applied = project_settings.apply_project_settings(
                        install.install_id, proposal, preview['previewSha256'], home=self.home)
                self.assertEqual((applied['status'], applied['settings']['skipPaths'], write.call_count),
                                 ('applied', proposal['skipPaths'], 1))
                self.assertEqual(cursor.read_bytes(), cursor_before)
                self.decision = install.select()
                self.accept()
                report = install.run_sync()['wikiDiscovery']
                self.assertEqual((report['mode'], report['rediscoveredRevisions'], report['workerFreeKeys'],
                                  report['queued']), ('full', 2, 1, 1))
                self.assert_paid_source_then_quiet(install, project, raw)
                self.assertEqual([image.read_bytes() for image in images], before)
                with install.db() as db:
                    self.assertEqual(db.execute('SELECT path FROM s_sources WHERE gen_to IS NULL '
                                                'ORDER BY path').fetchall(), [('docs/omit/b.md',), (raw,)])

    def test_u12_tagged_install_discovers_only_allowed_revisions_and_reuses_current_card(self):
        for change in (False, True):
            for lagged in (False, True):
                with self.subTest(change=change, lagged=lagged):
                    self.assert_u12_tagged_install(change=change, lagged=lagged)

    def assert_u12_tagged_install(self, *, change, lagged):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND

        active_rules = ['/docs/note.md']
        tag_rules = ('build', 'omit') if change else active_rules
        install, project, self.decision, path, tag_head = build_released_skip_paths_install(
            self, rules=tag_rules, dirname=f'tag-u12-{change}-{lagged}',
            install_id=str(4 + 2 * change + lagged) * 32)
        current = project.root / 'rebuild/a.md'
        card = project.publish_card('concepts/current.md', title='Current source proof',
                                    body='The released source is unchanged.\n', sources=[current])
        image = card.read_bytes()
        if lagged:
            previous = released_cursor_writer(self, self.decision, 'publish_locked')
            self.assertEqual(previous['reason'], 'wiki_discovery_lock_busy')
            self.assertNotEqual(previous['generation'], tag_head)
            self.assertEqual(json.loads(path.read_bytes())['baseGen'], tag_head)
        if change:
            project.write_settings(skip_paths=active_rules)
        self.decision = install.select()
        cfg = expanded(project, compile={'mode': 'auto-wiki', 'triggers': ['post_sync_source'],
                                       'extractor': {'builtins': ['codex']}, 'verify': {'enabled': True}})
        use_config(self, project, cfg)
        self.accept()
        first = install.run_sync()
        self.assertEqual((first['wikiDiscovery']['mode'], first['wikiDiscovery']['rediscoveredRevisions']),
                         ('full', 2))
        queue = workspace.safe_queue_path(project.root, workspace.rel(workspace_types.SOURCE_QUEUE))
        self.assertEqual(first['wikiDiscovery']['workerFreeKeys'], 1)
        self.assertEqual([row['source']['path'] for _line, row in workspace.read_queue(queue)], ['docs/omit/b.md'])
        raw = 'docs/omit/b.md'
        quote = (project.root / raw).read_text().strip()
        calls = []

        def run(_argv, payload, _timeout, _root):
            task = payload.get('task', 'extract')
            calls.append((task, payload.get('source', {}).get('path')))
            if task == 'extract':
                return {'candidates': [{'title': 'New before upgrade', 'canonicalKey': 'new-before-upgrade',
                        'summary': quote, 'suggestedType': 'concept', 'confidence': 'high'}]}, None, 0
            self.assertEqual(task, 'verify')
            return {'verdict': 'pass', 'reasons': [],
                    'claims': [{'claim': quote, 'quote': quote, 'supported': True}]}, None, 0

        with patch.object(engines, 'run_extractor', side_effect=run):
            worker._main_locked(argparse.Namespace(json=False, flush_all=True), project.root, cfg,
                                cfg['compile'], queue, workspace.selected(project.root))
        self.assertEqual(calls, [('extract', raw), ('verify', None)])
        with pipeline.open_pipeline(project.root, readonly=True) as store:
            receipt, = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND).values()
            self.assertEqual((receipt['payload']['source']['path'], receipt['payload']['outcome']),
                             (raw, 'cards_written'))
        self.assertEqual(card.read_bytes(), image)
        self.assertEqual(json.loads(path.read_bytes())['pending'], {})
        self.accept()
        again = install.run_sync()
        self.assertEqual(again['wikiDiscovery']['mode'], 'delta')
        final = again['wikiDiscovery']
        self.assertEqual((final.get('queued', 0), final['initialBackfill']['settled']), (0, 1))
        self.assertEqual(pending_text(queue), '')
        with install.db() as db:
            self.assertEqual(db.execute('SELECT path FROM s_sources WHERE gen_to IS NULL ORDER BY path').fetchall(),
                             [('docs/omit/b.md',), ('rebuild/a.md',)])
            self.assertEqual(db.execute('SELECT count(*) FROM s_cards WHERE gen_to IS NULL AND eligible=1').fetchone(),
                             (2,))

    def test_u16_u17_release_cursor_behind_the_head_is_never_evidence_of_extraction(self):
        install, project, decision, cursor, base = build_released_skip_paths_install(self, rules=('ignored',))
        source = project.root / 'docs/note.md'
        project.publish_card('concepts/tag-publish.md', title='Wiki edit only',
                             body='A current revision can resolve without extraction.\n', sources=[source])
        last = released_cursor_writer(self, decision, 'publish_locked')
        self.assertEqual(last['reason'], 'wiki_discovery_lock_busy')
        self.assertNotEqual(last['generation'], base)
        self.assertEqual(json.loads(cursor.read_bytes())['baseGen'], base)
        self.decision = install.select()
        self.accept()
        report = install.run_sync()['wikiDiscovery']
        self.assertEqual((report['mode'], report['cursorReason'], report['rediscoveredRevisions']),
                         ('full', 'schema', 3))
        self.assertEqual(json.loads(cursor.read_bytes())['schema'], 'memvane-wiki-discovery-v3')

    def test_u18_damaged_current_cursor_is_archived_and_rediscovered_once(self):
        from memvane.wiki.pipeline import api as pipeline
        from memvane.wiki.pipeline.types import SOURCE_EXTRACTION_RESULT_KIND

        # This branch's last v2 cursor writer predates the v3 receipt migration.
        v2_writer = '35bc88d6acb95994c8fcc2c2e6286d7fc0a748c3'
        for index, (damage, release_head, schema) in enumerate(product(('json', 'mode'), (False, True), (2, 3))):
            with self.subTest(damage=damage, release_head=release_head, schema=schema):
                project = make_project(self.home, dirname=f'cursor-{index}')
                project.write_note('docs/known.md', 'A previously settled revision.\n')
                raw = 'docs/unproved.md'
                quote = 'A revision without a card.'
                project.write_note(raw, quote + '\n')
                project.commit()
                install = build_install(self, project, install_id=str(index + 1) * 32)
                self.decision = install.select()
                extract_sources(project, ['docs/known.md'])
                cursor = Path(released_cursor_writer(self, self.decision, 'path')['path'])
                snapshot = json.loads(cursor.read_bytes())
                if release_head:
                    cursor.unlink()
                    released_cursor_writer(self, self.decision, 'seed')
                    project.write_note(raw, quote + '\n\n')
                    self.assertEqual(released_cursor_writer(self, self.decision, 'publish')['state'], 'indexed')
                    self.decision = install.select()
                if schema == 2:
                    cursor.unlink()
                    released_cursor_writer(self, self.decision, 'seed', ref=v2_writer)
                elif release_head:
                    cursor.unlink()
                    intake.seed_source_snapshot(self.decision, snapshot['rawSnapshot'], generation=snapshot['baseGen'])
                self.assertEqual(json.loads(cursor.read_bytes())['schema'], f'memvane-wiki-discovery-v{schema}')
                if damage == 'json':
                    cursor.write_bytes(b'{"schema":')
                else:
                    cursor.chmod(0o644)
                saved = cursor.read_bytes()
                cfg = expanded(project, compile={'mode': 'auto-wiki', 'triggers': ['post_sync_source'],
                                               'extractor': {'builtins': ['codex']}, 'verify': {'enabled': True}})
                use_config(self, project, cfg)
                self.accept()
                result = install.run_sync()
                self.assertEqual((result['wikiDiscovery']['mode'], result['wikiDiscovery']['rediscoveredRevisions']), ('full', 2))
                profiles = [event for event in install.events() if event.get('event') == 'sync.profile']
                self.assertEqual(profiles[-1]['wikiDiscovery']['rediscoveredRevisions'], 2)
                self.assertEqual(profiles[-1]['wikiDiscovery']['cursorArchive'], 'preserved')
                archive, = cursor.parent.glob(cursor.name + '.damaged-*')
                self.assertEqual((archive.read_bytes(), archive.stat().st_mode & 0o777), (saved, 0o600))
                self.assertEqual(cursor.stat().st_mode & 0o777, 0o600)
                queue = workspace.safe_queue_path(project.root, workspace.rel(workspace_types.SOURCE_QUEUE))
                self.assertEqual(result['wikiDiscovery']['receiptHits'], 1)
                self.assertEqual([row['source']['path'] for _, row in workspace.read_queue(queue)], [raw])
                answer = {'candidates': [{'title': 'Discovered after repair', 'canonicalKey': 'repaired',
                            'summary': quote, 'suggestedType': 'concept', 'confidence': 'high'}]}
                verdict = {'verdict': 'pass', 'reasons': [],
                           'claims': [{'claim': quote, 'quote': quote, 'supported': True}]}
                with patch.object(engines, 'run_extractor', side_effect=[(answer, None, 0), (verdict, None, 0)]) as extractor:
                    worker._main_locked(argparse.Namespace(json=False, flush_all=True), project.root, cfg,
                                        cfg['compile'], queue, workspace.selected(project.root))
                extract, review = [call.args[1] for call in extractor.call_args_list]
                self.assertEqual((extract['source']['path'], review['task']), (raw, 'verify'))
                with pipeline.open_pipeline(project.root, readonly=True) as store:
                    receipts = store.suppression_rows(SOURCE_EXTRACTION_RESULT_KIND)
                    self.assertCountEqual([row['payload']['outcome'] for row in receipts.values()],
                                          ['no_candidates', 'cards_written'])
                self.assertEqual(json.loads(cursor.read_bytes())['pending'], {})
                cursor.write_bytes(saved)
                cursor.chmod(0o644 if damage == 'mode' else 0o600)
                self.accept()
                repeated = install.run_sync()['wikiDiscovery']
                self.assertEqual((repeated['mode'], repeated['receiptHits'], repeated.get('queued', 0)), ('full', 2, 0))
                self.assertEqual(list(cursor.parent.glob(cursor.name + '.damaged-*')), [archive])
                self.assertEqual(pending_text(queue), '')
                self.accept()
                again = install.run_sync()
                self.assertEqual(again['wikiDiscovery']['mode'], 'delta')
                self.assertEqual(workspace.read_queue(queue), [])
                self.assertEqual(list(cursor.parent.glob(cursor.name + '.damaged-*')), [archive])
