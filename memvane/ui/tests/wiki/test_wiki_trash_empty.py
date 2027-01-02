"""Wiki trash emptying (Overview All Projects): preview, inventory refresh and bounded apply.

Cells of the trash state table (work record of this change). Discarded cards
come from two real negative reviews (``verify.run`` with a fake engine), v1
retirement archives and receipts from released bundles (``git archive`` of
``v1.1.12``/``v1.1.13``), host inventory caches from the real refresh with
synthetic host CLIs on a private PATH. Assertions are counts and states.
"""
from __future__ import annotations

import errno
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from memvane.settings import types as settings_types
from memvane.ui import action_runner, cli
from memvane.ui.tests.wiki import test_wiki_api as base
from memvane.ui.tests.integration.test_phase2_actions import _Phase2Case
from memvane.wiki.card import api as wiki_card
from memvane.wiki.compile import api as compile_api
from memvane.wiki.lifecycle import api as lifecycle
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.workspace import api as workspace
from tests.support import settings_fake
from tests.support.case import require_fixture_env, scaled
from tests.support.engines_fake import FakeEngines

REPO_ROOT = Path(__file__).resolve().parents[4]
FAIL_VERDICT = {'verdict': 'fail', 'claims': [{'claim': 'c', 'supported': False, 'quote': ''}],
                'reasons': ['claim not supported']}
# A host CLI for the builtin extractor adapters: the prompt is its last argument.
ENGINE_SCRIPT = '''#!{python}
import json, sys
task = 'verify' if 'verdict' in sys.argv[-1] else 'extract'
with open({log!r}, 'a') as handle:
    handle.write(task + '\\n')
sys.stdout.write(json.dumps({answers}.get(task, {{}})))
'''.replace('{python}', sys.executable)
ENV_PROBE = ('import json, os\nprint(json.dumps({k: os.environ.get(k) for k in '
             '("CLAUDE_CONFIG_DIR", "CODEX_HOME", "HERMES_HOME")}))\n')
CLI_SCRIPT = '''#!/bin/sh
echo "$*" >> '{counter}'
read mode < '{mode}'
case "$mode" in
  ok) exec /bin/cat '{listing}' ;;
  fail) exit 3 ;;
esac
exit 4
'''


@lru_cache(maxsize=4)
def tagged_bundle(tag: str) -> Path:
    dest = Path(tempfile.mkdtemp(prefix=f'mv-trash-{tag}-', dir=require_fixture_env()))
    archive = subprocess.run(['git', 'archive', tag, 'memvane', 'entry', 'package.json'],
                             cwd=REPO_ROOT, capture_output=True, timeout=scaled(30), check=True)
    subprocess.run(['tar', '-x', '-C', str(dest)], input=archive.stdout, timeout=scaled(30), check=True)
    return dest


class TrashCase(base.WikiFixtureCase):
    def setUp(self):
        super().setUp()
        self.root = self.project.root.resolve()
        self.cfg = settings_fake.expanded(self.project, compile={'semanticDedup': {'enabled': False}})
        self.install_hermes(Path(settings_types.__file__).read_bytes())
        guard = mock.patch('memvane.kernel.memvane_execution_guard.require_cached_plugin_for_live_write')
        guard.start()
        self.addCleanup(guard.stop)
        self.syncs = []
        sync = mock.patch.object(workspace, 'request_sync', side_effect=lambda *a, **k: self.syncs.append(a) or True)
        sync.start()
        self.addCleanup(sync.stop)

    def install_hermes(self, types_bytes):
        target = self.home / '.hermes/plugins/memvane/memvane/settings/types.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(types_bytes)

    def publish(self, name):
        note = self.project.write_note(f'docs/{name}.md', f'# {name}\n\nSource body.\n')
        rev = self.project.revision(note)
        rev_lines = ''.join('  - ' + line + '\n' for line in wiki_card.dump_source_revisions([rev]))
        text = (f'---\ntitle: "{name.title()}"\nstatus: generated\ncreatedBy: memvane\n'
                f'triggers:\n  - post_tool_source\nsourceRevisions:\n{rev_lines}---\n'
                f'<!-- qmd:auto:start id="main" sourceHash="abc123" -->\n## Summary\n{name} body.\n'
                '<!-- qmd:auto:end -->\n')
        image = text.encode('utf-8')
        target_path = f'.memvane/wiki/concepts/{name}.md'
        sources = [{'kind': 'file', 'collection': self.project.raw_name, 'path': f'docs/{name}.md'}]
        job = {'ts': '2026-07-04T00:00:00Z', 'kind': 'review', 'targetPath': target_path,
               'expectedTargetHash': hashlib.sha256(image).hexdigest(), 'sources': sources,
               'sourceRevisions': [rev], 'authoritativeSources': sources, 'sourceHash': 'abc123',
               'engine': 'claude', 'trigger': 'post_tool_source'}
        manifest = {'action': 'created', 'targetPath': target_path, 'sourceHash': 'abc123',
                    'status': 'generated', 'engine': 'claude'}
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            self.assertTrue(verify.publish_first_card(self.root, self.root / '.memvane/wiki', job, image,
                                                      review=True, manifest=manifest))
        return target_path

    def discard(self, name, *, second=None):
        """Two real negative reviews; ``second`` wraps the second verify pass (fault injection)."""
        target_path = self.publish(name)
        engines = FakeEngines({'verify': FAIL_VERDICT}).install(self)
        verify.run(self.root, self.cfg, self.cfg['compile'])
        self.assertEqual(verify.enqueue_manual_review(self.root, self.cfg, target_path,
                                                      engine='claude')['status'], 'queued')
        with second or mock.patch.dict(os.environ):
            verify.run(self.root, self.cfg, self.cfg['compile'])
        self.assertEqual(sum(call['task'] == 'verify' for call in engines.calls), 2)
        self.syncs.clear()
        return self.root / target_path

    def status(self, card):
        return wiki_card.parse_frontmatter(card.read_text(encoding='utf-8'))[0].get('status')

    def archive_dir(self):
        return self.root / '.memvane/compile/retired-wiki'

    def preview(self):
        return cli.action_wiki_trash('preview')

    def apply(self, preview, plan=None):
        return cli.action_wiki_trash('apply', preview['previewSha256'], plan=plan or preview['plan'])

    def row(self, preview):
        return next(row for row in preview['projects'] if row['targetId'] == self.id)

    def recompile(self, name, body, *, first_verdict='pass'):
        """The real source-change path: pending refresh, queued source job, compile worker (fake engines)."""
        source_rel = f'docs/{name}.md'
        self.project.write_note(source_rel, f'# {name}\n\n{body}\n')
        bound = workspace.selected(self.root)
        wiki_card.record_pending_refresh(self.root, source_rel, 'claude')
        source = {'kind': 'file', 'collection': self.project.raw_name, 'path': source_rel}
        with pipeline.open_pipeline(self.root) as store:
            store.append_jobs('source', [{'ts': '2026-07-05T00:00:00Z', 'source': source, 'engine': 'claude',
                                          'trigger': 'post_tool_source',
                                          'selectedRoute': workspace.route_identity(bound)}])
        candidate = {'title': name.title(), 'canonicalKey': name, 'suggestedType': 'concept',
                     'targetPath': f'.memvane/wiki/concepts/{name}.md', 'summary': body, 'confidence': 'high',
                     'sources': [source]}
        verdict = {'verdict': first_verdict, 'reasons': [],
                   'claims': [{'claim': body, 'supported': True, 'quote': body, 'sourcePath': source_rel}]}
        log = self.home / f'engine-{name}.log'
        engine = self.home / f'engine-{name}.py'
        engine.write_text(ENGINE_SCRIPT.format(answers=repr({'extract': {'candidates': [candidate]},
                                                              'verify': verdict}), log=str(log)))
        engine.chmod(0o700)
        bins = {f'MEMVANE_EXTRACTOR_{host}_BIN': str(engine) for host in ('CLAUDE', 'CODEX', 'HERMES')}
        with mock.patch.dict(os.environ, {'QMD_ENGINE': 'claude', **bins}):  # The worker is a child process.
            result = compile_api.run(self.root)
        tasks = log.read_text().split() if log.exists() else []
        self.assertIn(result['state'], ('drained', 'pending'), result)
        return tasks

    def retire_failing_unlink(self, name):
        """Retire one card through the current writer while its private temp unlink fails (EIO).

        The writer keeps its ``retirement.intents.v1`` row and unconfirmed receipt for recovery.
        """
        target = self.root / self.publish(name)
        source = self.root / f'docs/{name}.md'
        sha = self.project.revision(source)['sha256']
        self.project.commit('publish')
        source.unlink()
        self.project.commit('delete source')
        real_unlink = Path.unlink

        def flaky(path, *args, **kwargs):
            if path.name.startswith('.retire-'):
                raise OSError(errno.EIO, 'injected temp unlink failure')
            return real_unlink(path, *args, **kwargs)
        with mock.patch.object(Path, 'unlink', flaky), mock.patch.object(workspace, 'request_compile'):
            result = lifecycle.retire_deleted_source(self.root, self.cfg, workspace.selected(self.root),
                                                     self.project.raw_name, f'docs/{name}.md', sha)
        self.assertFalse(target.exists(), result)
        self.syncs.clear()


class TrashPreviewApplyTests(TrashCase):
    @contextmanager
    def _verify_with_builtin_identity(self, replies):
        from memvane.wiki.engines import api as engines

        def native(_argv, payload, _timeout, _root):
            identity = engines.planned_verify_invocation(payload['engine'], payload)
            return {**next(replies), '_qmd': {'verifyInvocation': identity}}, None, 0

        with mock.patch.object(engines, 'run_extractor', side_effect=native) as paid:
            yield paid

    def test_trash_plan_does_not_delete_a_card_discarded_after_preview(self):
        old = self.discard('old')
        rel = self.publish('late')
        card = self.root / rel
        first = {'verdict': 'inconclusive', 'claims': [], 'reasons': ['not enough evidence']}
        with self._verify_with_builtin_identity(iter((first, FAIL_VERDICT))) as paid:
            verify.run(self.root, self.cfg, self.cfg['compile'])
            self.assertEqual(self.status(card), 'generated')
            preview = self.preview()
            self.assertEqual(self.row(preview)['cards'], 1)
            self.assertEqual([entry['rel'] for entry in preview['plan']['projects'][0]['cards']], ['concepts/old.md'])
            verify.run(self.root, self.cfg, self.cfg['compile'])
            self.assertEqual(self.status(card), 'discarded')
            self.assertEqual(self.apply(preview)['deletedCards'], 1)
            self.assertFalse(old.exists())
            self.assertTrue(card.exists())
            self.assertEqual(self.apply(self.preview())['deletedCards'], 1)
            self.assertFalse(card.exists())
            verify.run(self.root, self.cfg, self.cfg['compile'])
            self.assertEqual(paid.call_count, 2)
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual(store.open_verify_jobs(), [])

    def test_t1_preview_apply_removes_discarded_cards_and_keeps_generated(self):
        card = self.discard('trashed')
        self.assertEqual(self.status(card), 'discarded')
        kept = self.root / '.memvane/wiki/concepts/beta.md'
        preview = self.preview()
        row = self.row(preview)
        self.assertEqual((row['state'], row['cards'], row['archives'], row['remaining']), ('ready', 1, 0, 0))
        self.assertEqual(preview['plan']['projects'][0]['cards'][0]['rel'], 'concepts/trashed.md')
        result = self.apply(preview)
        self.assertEqual((result['status'], result['deletedCards'], result['deletedArchives'],
                          result['skippedChanged'], result['remainingFiles']), ('done', 1, 0, 0, 0))
        self.assertFalse(card.exists())
        self.assertTrue(kept.exists())
        self.assertEqual(result['wake'], [{'targetId': self.id, 'status': 'queued'}])
        self.assertEqual(len(self.syncs), 1)
        self.assertEqual(self.row(self.preview())['state'], 'empty')

    def test_a1_apply_then_source_change_recreates_through_compile(self):
        card = self.discard('again')
        self.assertEqual(self.apply(self.preview())['deletedCards'], 1)
        # The compile worker reads the target under the same two locks: an absent target is a
        # new card, so the next source change is never held by the removed discarded image.
        self.assertEqual(self.recompile('again', 'Changed source body.'), ['extract', 'verify'])
        self.assertTrue(card.exists())
        self.assertNotEqual(self.status(card), 'discarded')

    def test_a2_revived_after_preview_is_kept(self):
        card = self.discard('revived')
        preview = self.preview()
        self.assertEqual(self.row(preview)['cards'], 1)
        self.assertEqual(self.recompile('revived', 'Revived source body.'), ['extract', 'verify'])
        revived = self.status(card)
        self.assertNotEqual(revived, 'discarded')
        self.syncs.clear()
        result = self.apply(preview)
        self.assertEqual((result['deletedCards'], result['skippedChanged']), (0, 1))
        self.assertEqual((self.status(card), self.syncs), (revived, []))

    def test_old_trash_plan_keeps_a_revived_generation_through_both_new_reviews(self):
        card = self.discard('revived')
        preview = self.preview()
        self.assertEqual(self.row(preview)['cards'], 1)
        self.assertEqual(self.recompile('revived', 'Revived source body.', first_verdict='inconclusive'),
                         ['extract', 'verify'])
        self.assertEqual(self.status(card), 'generated')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            followup, = store.open_verify_jobs()
            self.assertIn('_autoReverify', followup['payload'])
        result = self.apply(preview)
        self.assertEqual((result['deletedCards'], result['skippedChanged']), (0, 1))
        self.assertEqual(self.status(card), 'generated')
        passed = {'verdict': 'pass', 'claims': [{'claim': 'revived', 'supported': True, 'quote': 'Revived source body.',
                                               'sourcePath': 'docs/revived.md'}]}
        with self._verify_with_builtin_identity(iter((passed,))) as paid:
            verify.run(self.root, self.cfg, self.cfg['compile'])
            verify.run(self.root, self.cfg, self.cfg['compile'])
            paid.assert_called_once()
        self.assertEqual(self.status(card), 'verified')
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertEqual((store.open_verify_jobs(), store.verify_job(followup['jobId'])['reason']), ([], 'verified'))

    def test_t2_same_bytes_on_a_new_inode_is_kept(self):
        card = self.discard('reborn')
        preview = self.preview()
        fresh = card.with_name('.reborn.tmp')
        fresh.write_bytes(card.read_bytes())
        os.replace(fresh, card)
        result = self.apply(preview)
        self.assertEqual((result['deletedCards'], result['skippedChanged'], self.syncs), (0, 1, []))
        self.assertEqual(self.status(card), 'discarded')

    def test_a5_card_directory_swapped_for_a_symlink_is_not_followed(self):
        card = self.discard('swapped')
        preview = self.preview()
        moved = self.home / 'moved-concepts'
        os.rename(card.parent, moved)
        os.symlink(moved, card.parent)
        result = self.apply(preview)
        self.assertEqual((result['deletedCards'], result['skippedChanged']), (0, 1))
        self.assertTrue((moved / card.name).exists())

    def test_a4_prepared_intent_card_is_excluded_until_recovered(self):
        with pipeline.open_pipeline(self.root) as store:
            store_cls = type(store)
        crash = mock.patch.object(store_cls, '_commit_discard_stage3',
                                  side_effect=sqlite3.OperationalError('crash before stage3 commit'))
        card = self.discard('pending', second=crash)
        self.assertEqual(self.status(card), 'discarded')
        row = self.row(self.preview())
        self.assertEqual((row['state'], row['intentPending'], row['cards']), ('empty', 1, 0))
        FakeEngines({'verify': FAIL_VERDICT}).install(self)
        verify.run(self.root, self.cfg, self.cfg['compile'])  # Independent recovery settles the intent.
        temps = sorted(path.name for path in card.parent.iterdir() if path.name.startswith('.discard-'))
        row = self.row(self.preview())
        self.assertEqual((row['state'], row['intentPending'], row['cards'], temps), ('ready', 0, 1, []))

    def test_b1_failed_retirement_intent_written_after_preview_stops_apply(self):
        card = self.discard('held')
        preview = self.preview()
        self.assertEqual(self.row(preview)['state'], 'ready')
        self.retire_failing_unlink('leaving')
        result = self.apply(preview)
        self.assertEqual((result['deletedCards'], result['skippedProjects']),
                         (0, [{'targetId': self.id, 'reason': 'pending_retire_intents'}]))
        self.assertTrue(card.exists())
        row = self.row(self.preview())
        self.assertEqual((row['state'], row['reason'], row['cards']), ('skipped', 'pending_retire_intents', 0))

    def test_b4_unreadable_retirement_ledger_skips_project(self):
        card = self.discard('untrusted')
        # Storage corruption of the ledger value (no writer produces it): the strict reader distrusts it.
        with pipeline.open_pipeline(self.root) as store:
            store.meta_set('retirement.intents.v1', '{not json')
        row = self.row(self.preview())
        self.assertEqual((row['state'], row['reason'], row['cards']), ('skipped', 'ledger_untrusted', 0))
        self.assertTrue(card.exists())

    def test_b2_v1113_retirement_archives_are_emptied_and_receipts_kept(self):
        self.assert_tagged_archives_emptied('v1.1.13')

    def test_b3_v1112_retirement_archives_are_emptied(self):
        self.assert_tagged_archives_emptied('v1.1.12')

    def assert_tagged_archives_emptied(self, tag):
        archive = self.retire_with(tag, 'retiring')
        before = lifecycle.retirement_counts(self.root)
        self.assertTrue(archive)
        preview = self.preview()
        self.assertEqual(self.row(preview)['archives'], len(archive))
        result = self.apply(preview)
        self.assertEqual((result['deletedArchives'], result['deletedCards']), (len(archive), 0))
        after = lifecycle.retirement_counts(self.root)
        self.assertEqual((after['retiredCount'], after['retiredArchiveCount']), (before['retiredCount'], 0))
        self.assertEqual(sorted(self.archive_dir().iterdir()), [])
        self.assertEqual(self.syncs, [])

    def retire_with(self, tag, name):
        """Retire one owned card whose source was deleted, through the released bundle's writer."""
        target = self.root / self.publish(name)
        source = self.root / f'docs/{name}.md'
        sha = self.project.revision(source)['sha256']
        # The released writer retires only a source deleted in the checkout's lineage.
        self.project.commit('publish')
        source.unlink()
        self.project.commit('delete source')
        bound = workspace.selected(self.root)
        script = '\n'.join([
            'import json, sys',
            'from pathlib import Path',
            'from unittest.mock import patch',
            'from memvane.wiki.lifecycle import api as lifecycle',
            'from memvane.wiki.workspace import api as workspace',
            'root, config, bound = Path(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3])',
            "with patch.object(workspace, 'selected', return_value=bound), patch.object(workspace, 'recheck'), \\",
            "        patch.object(workspace, 'request_sync'), patch.object(workspace, 'request_compile'):",
            '    result = lifecycle.retire_deleted_source(root, config, bound, sys.argv[4], sys.argv[5], sys.argv[6])',
            "print(json.dumps({'result': result, 'source': lifecycle.__file__}))",
        ])
        bundle = tagged_bundle(tag)
        child = subprocess.run(
            [sys.executable, '-B', '-c', script, str(self.root), json.dumps(self.cfg), json.dumps(bound),
             self.project.raw_name, f'docs/{name}.md', sha],
            cwd=bundle, env={**os.environ, 'PYTHONPATH': str(bundle), 'PYTHONDONTWRITEBYTECODE': '1'},
            capture_output=True, text=True, timeout=scaled(120), check=False)
        self.assertEqual(child.returncode, 0, child.stderr)
        out = json.loads(child.stdout.splitlines()[-1])
        self.assertTrue(Path(out['source']).is_relative_to(bundle))
        self.assertEqual(out['result']['state'], 'retired', out)
        self.assertFalse(target.exists())
        return sorted(self.archive_dir().iterdir())


class TrashHostGateTests(TrashCase):
    def fake_hosts(self, listing_rows):
        bin_dir, state = self.home / 'bin', self.home / 'cli-state'
        bin_dir.mkdir(mode=0o700, exist_ok=True)
        state.mkdir(mode=0o700, exist_ok=True)
        script = bin_dir / 'claude'
        script.write_text(CLI_SCRIPT.format(counter=state / 'count', mode=state / 'mode',
                                            listing=state / 'listing.json'))
        script.chmod(0o700)
        (state / 'listing.json').write_text(json.dumps(listing_rows))
        self.cli_mode('fail')
        patcher = mock.patch.dict(os.environ, {'PATH': os.pathsep.join((str(bin_dir), '/usr/bin', '/bin'))})
        patcher.start()
        self.addCleanup(patcher.stop)
        return state

    def cli_mode(self, mode):
        (self.home / 'cli-state' / 'mode').write_text(mode + '\n')

    def claude_bundle(self, types_bytes):
        root = self.home / '.claude/plugins/cache/memvane/memvane/9.9.9'
        self.claude_types = root / 'memvane/settings/types.py'
        self.claude_types.parent.mkdir(parents=True, exist_ok=True)
        self.claude_types.write_bytes(types_bytes)
        installed = self.home / '.claude/plugins/installed_plugins.json'
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.write_text(json.dumps({'version': 2, 'plugins': {'memvane@memvane': [
            {'scope': 'user', 'installPath': str(root), 'version': '9.9.9'}]}}))
        (installed.parent / 'known_marketplaces.json').write_text(json.dumps({'memvane': {
            'source': {'source': 'github', 'repo': 'example/memvane'}}}))
        return [{'id': 'memvane@memvane', 'scope': 'user', 'enabled': True, 'installPath': str(root),
                 'version': '9.9.9'}]

    def runs(self):
        path = self.home / 'cli-state' / 'count'
        return len(path.read_text().splitlines()) if path.exists() else 0

    def test_c4_empty_project_needs_no_inventory(self):
        self.fake_hosts(self.claude_bundle(b'# no marker\n'))
        row = self.row(self.preview())
        self.assertEqual((row['state'], self.runs()), ('empty', 0))

    def test_d_refresh_states_and_c1_older_bundle(self):
        card = self.discard('gated')
        self.fake_hosts(self.claude_bundle(Path(settings_types.__file__).read_bytes()))
        # D1: no cache row yet -> refresh required, nothing approved, no CLI in the preview.
        preview = self.preview()
        row = self.row(preview)
        self.assertEqual((row['state'], preview['previewSha256'], self.runs()), ('refresh_required', None, 0))
        self.assertEqual([miss[0] for miss in row['misses']], ['claude'])
        # D2: the official listing fails; the failure carries the stamp it saw.
        refreshed = cli.action_wiki_trash('refresh-inventory')
        hosts = refreshed['projects'][0]['hosts']
        self.assertEqual(([host['outcome'] for host in hosts], self.runs()), (['unavailable'], 1))
        self.assertEqual(hosts[0]['stamp'], row['misses'][0][1])
        self.assertEqual(self.row(self.preview())['state'], 'refresh_required')
        # D3: the same stamp recovers on an explicit retry -> exact cache hit, approvable, CLI not rerun.
        self.cli_mode('ok')
        self.assertEqual([h['outcome'] for h in cli.action_wiki_trash('refresh-inventory')['projects'][0]['hosts']],
                         ['refreshed'])
        preview = self.preview()
        self.assertEqual((self.row(preview)['state'], self.runs()), ('ready', 2), self.row(preview))
        self.assertEqual(self.apply(preview)['deletedCards'], 1)
        self.assertFalse(card.exists())
        # C1: an older bundle (no marker) behind an exact cache hit blocks, and refresh cannot fix it.
        card = self.discard('older')
        self.claude_types.write_bytes((tagged_bundle('v1.1.13') / 'memvane/settings/types.py').read_bytes())
        row = self.row(self.preview())
        self.assertEqual((row['state'], row['reason'], row['retryable']),
                         ('blocked', 'wiki_older_host_installed', False))
        self.assertTrue(card.exists())

    def test_d3_retryable_block_reruns_listing_on_same_stamp(self):
        card = self.discard('relisted')
        rows = self.claude_bundle(Path(settings_types.__file__).read_bytes())
        broken = [{key: value for key, value in rows[0].items() if key != 'version'}]
        state = self.fake_hosts(broken)
        self.cli_mode('ok')
        self.assertEqual([h['outcome'] for h in cli.action_wiki_trash('refresh-inventory')['projects'][0]['hosts']],
                         ['refreshed'])
        # The cached listing is exact for the stamp but the hosts' rows are not accepted: retryable block.
        row = self.row(self.preview())
        self.assertEqual((row['state'], row['detail'], row['retryable'], self.runs()),
                         ('blocked', 'history_project_claude_invalid', True, 1))
        # The listing recovers with the same records stamp: the offered retry runs it again.
        (state / 'listing.json').write_text(json.dumps(rows))
        cli.action_wiki_trash('refresh-inventory')
        preview = self.preview()
        self.assertEqual((self.row(preview)['state'], self.runs()), ('ready', 2))
        self.assertEqual(self.apply(preview)['deletedCards'], 1)
        self.assertFalse(card.exists())

    def test_c2_hosts_changed_after_preview_skips(self):
        card = self.discard('changed')
        preview = self.preview()
        self.assertEqual(self.row(preview)['state'], 'ready')
        self.install_hermes(Path(settings_types.__file__).read_bytes() + b'\n# official update\n')
        result = self.apply(preview)
        self.assertEqual((result['deletedCards'], result['skippedProjects']),
                         (0, [{'targetId': self.id, 'reason': 'wiki_hosts_changed'}]))
        self.assertTrue(card.exists())

    def test_c3_redirected_config_fails_closed(self):
        card = self.discard('redirected')
        for value in (str(self.home / 'elsewhere'), '.claude-old'):
            with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': value}):
                row = self.row(self.preview())
            self.assertEqual((row['state'], row['reason'], row['detail'], row['retryable']),
                             ('blocked', 'wiki_host_inventory_unavailable', 'history_project_inventory_redirected',
                              False), value)
        self.assertTrue(card.exists())

    def test_c3_relative_host_env_reaches_only_the_trash_child(self):
        bundle = Path(tempfile.mkdtemp(dir=require_fixture_env()))
        (bundle / 'entry').mkdir()
        (bundle / 'entry/run.py').write_text(ENV_PROBE)
        relative = {'CLAUDE_CONFIG_DIR': '.claude-old', 'CODEX_HOME': 'codex-old', 'HERMES_HOME': './hermes'}
        with mock.patch.dict(os.environ, relative):
            trash = action_runner.run_entry(bundle, ['ui', 'action-wiki-trash-preview'])
            other = action_runner.run_entry(bundle, ['ui', 'action-status'])
        self.assertEqual(trash, (0, relative))
        self.assertEqual(other, (0, dict.fromkeys(relative)))

    def test_f5_tampered_plan_or_env_rejected(self):
        card = self.discard('tampered')
        preview = self.preview()
        plan = json.loads(json.dumps(preview['plan']))
        plan['projects'][0]['cards'][0]['rel'] = 'concepts/beta.md'
        self.assertEqual(self.apply(preview, plan)['reason'], 'wiki_trash_preview_changed')
        with mock.patch.dict(os.environ, {'HERMES_HOME': str(self.home / '.hermes')}):
            self.assertEqual(self.apply(preview)['reason'], 'wiki_trash_preview_changed')
        self.assertTrue(card.exists())


class TrashHttpTests(_Phase2Case):
    def runner(self, sha):
        plan = {'action': 'wiki_trash_empty', 'hostEnv': {}, 'projects': []}

        def run(bundle_root, args, *, home=None, stdin_payload=None, timeout=60):
            self.calls.append((list(args), stdin_payload))
            if args[1] == 'action-wiki-trash-preview':
                return 0, {'status': 'preview', 'previewSha256': sha, 'plan': plan, 'projects': []}
            return 0, {'status': 'done', 'deletedCards': 0, 'deletedArchives': 0}
        return run, plan

    def test_http_preview_apply_round_trip_and_f4_expired_plan(self):
        sha = hashlib.sha256(self.id().encode()).hexdigest()
        run, plan = self.runner(sha)
        _httpd, app = self._start_server(runner=run)
        cookie = self._login(app)
        status, _, body = self._browser(app.port, 'POST', '/api/actions/wiki-trash/preview', cookie=cookie, body={})
        self.assertEqual((status, body['previewSha256'], 'plan' in body), (200, sha, False))
        status, _, body = self._browser(app.port, 'POST', '/api/actions/wiki-trash/apply', cookie=cookie,
                                        body={'previewSha256': sha})
        self.assertEqual((status, body['status']), (200, 'done'))
        self.assertEqual(self.calls[-1], (['ui', 'action-wiki-trash-apply', '--preview-sha256', sha,
                                           '--plan-stdin'], plan))
        # F4: the approved plan is used once; a restart or a second apply finds none and removes nothing.
        status, _, body = self._browser(app.port, 'POST', '/api/actions/wiki-trash/apply', cookie=cookie,
                                        body={'previewSha256': sha})
        self.assertEqual((status, body['code'], len(self.calls)), (409, 'wiki_trash_preview_expired', 2))
        status, _, body = self._browser(app.port, 'POST', '/api/actions/wiki-trash/apply', cookie=cookie,
                                        body={'previewSha256': 'not-a-sha'})
        self.assertEqual((status, body['code']), (400, 'wiki_trash_invalid'))

    def test_http_read_only_refuses_trash_actions(self):
        sha = hashlib.sha256(self.id().encode()).hexdigest()
        run, _plan = self.runner(sha)
        _httpd, app = self._start_server(read_only=True, runner=run)
        cookie = self._login(app)
        for path, body in (('refresh-inventory', {}), ('apply', {'previewSha256': sha})):
            status, _, error = self._browser(app.port, 'POST', f'/api/actions/wiki-trash/{path}',
                                             cookie=cookie, body=body)
            self.assertEqual((status, error['code']), (403, 'ui_read_only'))
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
