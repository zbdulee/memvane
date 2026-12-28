"""One project whose wiki ledger rows come from the live writer or a released writer's archive."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from memvane.wiki.compile.tests.release_tags import archived_tag
from memvane.wiki.compile.tests.tagged_image_history import run
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.pipeline.types import DAY_NS
from memvane.wiki.verify import api as verify
from tests.support.case import FixtureCase
from tests.support.project import make_project
from tests.support.settings_fake import expanded


TAG = 'v1.1.17'
REPO = Path(__file__).resolve().parents[4]
SEED = Path(__file__).resolve().parent / 'tagged_image_history.py'


class LedgerFixture(FixtureCase):
    git = False

    def setUp(self):
        super().setUp()
        self.start_project('project')

    def start_project(self, name):
        self.project = make_project(self.home, dirname=name, git=self.git)
        self.root = self.project.root.resolve()
        self.wiki = self.project.wiki.resolve()
        self.config = expanded(self.project, compile={'semanticDedup': {'enabled': False}})
        self.raw = self.project.write_note('decision.md', 'The source records the decision.')
        self.rev = self.project.revision(self.raw)

    def seed(self, name, mode, *, released=True):
        if not released:
            return run(self.root, name, self.rev, mode, self.config)
        command, options = self.writer_process(name, mode, released=released)
        result = subprocess.run(command, **options, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 41 if mode == 'interrupt' else 0, result.stderr)
        return None if mode == 'interrupt' else json.loads(result.stdout.splitlines()[-1])

    def writer_process(self, name, mode, *, released=True):
        bundle = REPO
        if released:
            tag = TAG if released is True else released
            bundle = archived_tag(REPO, self.tmp, tag)
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(bundle), str(REPO)))}
        command = [sys.executable, '-B', str(SEED), str(bundle), str(self.root), name,
                   json.dumps(self.rev), mode, json.dumps(self.config)]
        return command, {'cwd': bundle, 'env': env}

    def stop_writer(self, name, mode, released, *, expected=(41,)):
        command, options = self.writer_process(name, mode, released=released)
        result = subprocess.run(command, **options, capture_output=True, timeout=30)
        self.assertIn(result.returncode, expected, result.stderr)

    def convert_history(self):
        with pipeline.open_pipeline(self.root) as store:
            return store.convert_image_history(self.wiki.relative_to(self.root).as_posix())

    def history_complete(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.image_history_complete()

    def path(self, name):
        return self.wiki / f'concepts/{name}.md'

    def target(self, name):
        return self.path(name).relative_to(self.root).as_posix()

    def outcome(self, name):
        key = self.target(name)
        sha = hashlib.sha256(self.path(name).read_bytes()).hexdigest()
        return verify.match_verify_outcome(verify.verify_outcome_index(self.root, target_paths=[key]), key, sha, [self.rev],
                                           source_hash=self.rev['sha256'])

    def run_verify(self):
        return verify.run(self.root, self.config, self.config['compile'])


SETTLED = ('review_unreturned_entry_unproved', 'review_transport_exhausted', 'review_no_unreturned_entry',
           'review_evidence_missing')
_EXITS = ('interrupt', 'p02', 'before-reservation', 'returned-error-stop', 'unavailable-before-close',
          'unavailable-after-close')


class ReviewLifeFixture(LedgerFixture):
    """One card's review life played as events; every provider entry leaves one byte in ``entered``.

    ``pass:N`` reconciles once and expects N queued reviews, ``paid:N`` expects N entries so far.
    ``environment`` changes the verifier CLI, ``absent`` uses up one job's attempts without a CLI,
    ``unlisted`` runs the worker while the project does not allow the engine, ``gone`` while the card is missing,
    ``edited`` changes the card bytes, ``expire`` applies both retention periods,
    and any other event is a mode of ``tagged_image_history.py``.
    """

    # A random order may reach a writer that has nothing to claim and returns normally.
    exits = (41,)

    def start_life(self, name):
        self.start_project(name)
        self.name, self.environments = 'card', 0
        fixture_bin = self.root / 'fixture-bin'
        fixture_bin.mkdir()
        (fixture_bin / 'python3').symlink_to(sys.executable)
        engines.set_extractor_cli('claude', phase='verify')
        scope = patch.dict(os.environ, {'PATH': os.pathsep.join((str(fixture_bin), '/usr/bin', '/bin')),
                                        'MEMVANE_EXTRACTOR_CLAUDE_BIN': '', 'QMD_EXTRACTOR_CLAUDE_BIN': ''})
        scope.start()
        self.addCleanup(scope.stop)
        self.change_environment()

    def change_environment(self):
        self.environments += 1
        cli = self.root / 'fixture-bin/claude'
        cli.write_text(f'#!/bin/sh\n# {self.environments}\nexit 1\n')
        cli.chmod(0o700)

    def paid(self):
        log = self.root / 'entered'
        return len(log.read_bytes()) if log.exists() else 0

    def expire(self):
        with pipeline.open_pipeline(self.root) as store:
            store.prune_terminal(time.time_ns() + 31 * DAY_NS)
            store.prune_audit(time.time_ns() + 400 * DAY_NS)

    def forget_publication(self):
        """Thirty-one days pass before the upgrade: the card keeps a life that names no publication."""
        self.expire()
        self.assertTrue(self.convert_history())
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            self.assertTrue(store.current_image_lineage(self.target(self.name))['ambiguous'])

    def while_gone(self, *events, released=False):
        hidden = self.path(self.name).with_suffix('.hidden')
        self.path(self.name).rename(hidden)
        self.play(*events, released=released)
        hidden.rename(self.path(self.name))

    def play(self, *events, released=False):
        for event in events:
            name, _, expected = event.partition(':')
            if name == 'pass':
                self.assertEqual(verify.reconcile_unreviewed(self.root, self.config)['queued'], int(expected), events)
            elif name == 'paid':
                self.assertEqual(self.paid(), int(expected), events)
            elif name == 'environment':
                self.change_environment()
            elif name == 'expire':
                self.expire()
            elif name == 'gone':
                self.while_gone('verify', released=released)
            elif name == 'unlisted':
                settings = self.config['compile']['extractor']
                with patch.dict(settings, builtins=['codex']):
                    self.play('verify', 'verify', released=released)
            elif name == 'edited':
                card = self.path(self.name)
                card.write_bytes(card.read_bytes() + b'\nAnother sentence.\n')
            elif name == 'absent':
                for _ in range(3):
                    self.seed(self.name, 'unavailable', released=released)
            elif name in _EXITS:
                self.stop_writer(self.name, name, released, expected=self.exits)
            else:
                self.seed(self.name, name, released=released)

    def ledger(self):
        """``(jobs, wait receipts, correction receipts, verdict row)`` of the card."""
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            jobs = store.verify_job_records([self.target(self.name)])
            waits = [row for kind in ('verify_verdict', 'verify_proof') for row in store.suppression_rows(kind).values()
                     if row['payload'].get('engineEnvironment')]
            waits += [row for row in store.suppression_rows('verify_recheck').values()
                      if row['payload'].get('state') == 'initial_unpaid']
            verdict = store.get_suppression('verify_verdict', self.target(self.name))
            return jobs, waits, store.suppression_rows('review_recovery'), verdict and verdict['payload']

    def settlements(self):
        """Audit rows that name a settlement reason."""
        return [row['reason'] for row in pipeline.log_rows(self.root, 'verify_log')
                if row.get('reason') in SETTLED]

    def assert_waiting(self):
        """The card waits for another environment: nothing opens on the same input."""
        jobs, waits, _, _ = self.ledger()
        self.assertTrue(waits)
        for _ in range(2):
            self.play('pass:0', 'settle')
            self.assertEqual(self.ledger()[:2], (jobs, waits))

    def assert_closed(self, result, paid, *, corrections=0):
        """The life is over: neither another pass nor another environment opens or pays anything."""
        for _ in range(2):
            self.assertEqual(self.paid(), paid)
            jobs, waits, recoveries, verdict = self.ledger()
            self.assertEqual([job for job in jobs if job['state'] in ('queued', 'claimed', 'deferred')], [])
            self.assertEqual((verdict.get('verdict') or verdict['result'], waits, len(recoveries)),
                             (result, [], corrections))
            self.play('pass:0', 'settle', 'environment', 'pass:0', 'settle')


class ReviewRightsFixture(ReviewLifeFixture):
    """Starting points of the state tables: a wait, a resume and a queued correction."""

    # name: (writer of the first review, publication forgotten before the wait closes, or after, writer of the wait)
    lives = {
        'known-N': (False, None, False), 'known-R': ('v1.1.18', None, 'v1.1.18'), 'known-T': (True, None, True),
        'forgotten-after-T': (True, 'after', True), 'forgotten-before-R': (True, 'before', 'v1.1.18'),
        'forgotten-before-N': (True, 'before', False),
    }
    forgotten = tuple(name for name in lives if name.startswith('forgotten'))

    def wait(self, name, *before, life='known-N'):
        """An ordinary review that closed without a verifier CLI."""
        first, forget, last = self.lives[life]
        self.start_life(f'{name}-{life}')
        self.play('review', released=first)
        if forget == 'before':
            self.forget_publication()
        self.play(*before, 'absent', released=last)
        if forget == 'after':
            self.forget_publication()
        self.assertTrue(self.convert_history())
        self.assert_waiting()

    def resume(self, name, *before, life='known-N'):
        self.wait(name, *before, life=life)
        self.play('environment', 'pass:1')
        jobs, waits, _, _ = self.ledger()
        self.assertEqual((jobs[-1]['state'], jobs[-1]['payload'].get('_environmentResume'), waits),
                         ('queued', True, []))

    def correction(self, name, purpose):
        """A queued correction, from a closed unreturned review or for a card without history."""
        self.start_life(name)
        if purpose == 'missing':
            self.play('prune', released=True)
        elif purpose == 'forgotten':
            self.play('review', released=True)
            self.forget_publication()
            self.play('interrupt', 'interrupt', 'stall')
        else:
            self.play('review', 'interrupt', 'interrupt', 'stall')
        self.assertTrue(self.convert_history())
        self.play('pass:1')
        self.assertEqual(len(self.ledger()[2]), 1)
        return self.paid()
