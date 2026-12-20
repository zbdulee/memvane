"""Review rows the v1.1.17 writer left under the previous prompt templates, run by this version.

A template change alone schedules no review and no paid call. Each review that was already
waiting runs once with the current template when the released template renders its recorded
prompt from the current card and sources; a stored verdict publishes without a call.
Cells V1-V9 of docs/dev/progress-1.1.18-prompt-rules.md.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import mock

from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.verify import wiki_verify_worker as worker
from memvane.wiki.verify.tests.recheck_support import RecheckCase, _run_tagged_python
from memvane.wiki.verify.tests.support import CARD_REL, INCONCLUSIVE, PASS, SOURCE_REL

RELEASE = 'v1.1.17'
FOLLOWUP = {**INCONCLUSIVE, 'reasons': ['INSUFFICIENT_EVIDENCE']}
MISSING = 'missing'
# Every card's v1.1.17 replies in call order; MISSING is a CLI that never started.
RELEASED = {
    'waiting': [FOLLOWUP, MISSING, MISSING],
    'saved': [PASS],
    'verified': [PASS],
    'followup': [FOLLOWUP],
    'interrupted': [FOLLOWUP],
    'helper': [FOLLOWUP],
    'helper-kept': [FOLLOWUP],
}
BUDGET = {'verifyPerRun': 10}


def _target(name):
    return f'.memvane/wiki/concepts/{name}.md'


_RELEASE_SCRIPT = """
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from memvane.wiki.engines import api as engines
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify, wiki_verify_worker as worker
from memvane.wiki.workspace import api as workspace
values = json.loads(VALUES)
root, config = Path(values['root']), values['config']
missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}', stderr='')
calls, templates, seen = [], set(), {}

def publish(name):
    image, job, manifest = values['cards'][name]
    with workspace.card_write_lock(root), workspace.mutation_lock(root):
        assert verify.publish_first_card(root, root / '.memvane/wiki', job, image.encode(),
                                         review=True, manifest=manifest)

def provider(_argv, *, input, **_kwargs):
    payload = json.loads(input)
    path = payload['card']['path']
    seen[path] = seen.get(path, 0) + 1
    reply = values['replies'][path][seen[path] - 1]
    if reply == 'missing':
        return missing
    invocation = engines.planned_verify_invocation(payload['engine'], payload)
    calls.append(path)
    templates.add(invocation['template'])
    return SimpleNamespace(returncode=0, stdout=json.dumps({**reply, '_qmd': {'verifyInvocation': invocation}}),
                           stderr='')

original = pipeline.publish_card
def publish_card(root, wiki_root, rel, *args, **kwargs):
    # Only the reviewed image fails; the first publish of the generated card goes through.
    if 'concepts/' + Path(rel).name in values['heldPublish'] and 'status: verified' in str(args[:1]):
        raise OSError('fixture publish failure')
    return original(root, wiki_root, rel, *args, **kwargs)

with patch('memvane.runtime.api.provider_run', side_effect=provider), \\
        patch.object(worker, 'verification_environment', return_value='absent'), \\
        patch.object(pipeline, 'publish_card', side_effect=publish_card):
    for phase in values['phases']:
        for name in phase:
            publish(name)
        want = sum(len(values['replies'][values['targets'][name]]) for name in phase)
        for _ in range(6):
            verify.run(root, config, config['compile'])
            if sum(seen.get(values['targets'][name], 0) for name in phase) == want:
                break
for name in values['queued']:
    publish(name)
print(json.dumps({'source': worker.__file__, 'calls': calls, 'templates': sorted(templates), 'seen': seen}))
"""


class PromptTemplateUpgradeTests(RecheckCase):
    def _released(self, phases, queued=(), held=(), helpers=()):
        names = [name for phase in phases for name in phase] + list(queued)
        cards = {}
        for name in names:
            image, job, manifest = self._first_card_payload(f'# {name}\n\nDurable claim: {name} cites markdown.\n',
                                                            target=_target(name), source_rel=f'docs/{name}.md')
            if name in helpers:
                # A model-listed helper file: in the prompt's sources, not in sourceRevisions.
                self.project.write_note(f'docs/{name}-helper.md', f'Helper note for {name}.\n')
                job['sources'] = job['sources'] + [{'kind': 'file', 'path': f'docs/{name}-helper.md',
                                                    'collection': self.project.raw_name}]
            cards[name] = [image.decode(), job, manifest]
        data = {'root': str(self.root), 'config': self.config(budget=BUDGET), 'cards': cards,
                'targets': {name: _target(name) for name in names},
                'replies': {_target(name): RELEASED.get(name, []) for name in names},
                'phases': [list(phase) for phase in phases], 'queued': list(queued),
                'heldPublish': [f'concepts/{name}.md' for name in held]}
        released = _run_tagged_python(RELEASE, _RELEASE_SCRIPT.replace('VALUES', repr(json.dumps(data))))
        self.assertEqual(len(released['templates']), 1)
        return released

    def _current_provider(self, calls):
        from memvane.wiki.engines import api as engines

        def provider(_argv, *, input, **_kwargs):
            payload = json.loads(input)
            invocation = engines.planned_verify_invocation(payload['engine'], payload)
            calls.append((payload['card']['path'], invocation['template']))
            answer = {**PASS, '_qmd': {'verifyInvocation': invocation}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(answer), stderr='')

        return provider

    def _status(self, target):
        text = (self.root / target).read_text(encoding='utf-8')
        return text.split('\nstatus: ', 1)[1].split('\n', 1)[0]

    def _by_target(self):
        rows = {}
        for row in self.rows():
            rows.setdefault(row['payload']['targetPath'], []).append(row)
        return rows

    def _open_rows(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            compile_rows = store.queued_jobs('source', states=('queued', 'claimed'))
        return compile_rows, [row for row in self.rows() if row['state'] in ('queued', 'claimed', 'deferred')]

    def _passes(self, count, config):
        for _ in range(count):
            self.assertEqual(verify.reconcile_unreviewed(self.root, config)['queued'], 0)
            self.run_verify(config=config)

    def test_template_change_runs_each_waiting_review_once(self):
        released = self._released([('waiting',), ('saved', 'verified', 'followup', 'interrupted')],
                                  queued=('pending',), held=('saved',))
        old_template, = released['templates']
        self.assertEqual(sorted(released['calls']), sorted(
            [_target('waiting')] + [_target(name) for name in ('saved', 'verified', 'followup', 'interrupted')]))
        before = self._by_target()
        states = {name: [(row['state'], row['reason'], bool(row['payload'].get('_autoReverify')),
                          bool(row['payload'].get('_verdict'))) for row in before[_target(name)]]
                  for name in ('waiting', 'saved', 'followup', 'interrupted', 'pending')}
        self.assertEqual(states['waiting'][-1], ('deferred', 'auto_environment_wait', True, False))
        self.assertEqual(states['saved'], [('queued', 'publish_write_failed', False, True)])
        for name in ('followup', 'interrupted'):
            self.assertEqual(states[name][-1], ('queued', None, True, False))
            self.assertEqual(before[_target(name)][-1]['payload']['_autoReverify']['input']['invocation']['template'],
                             old_template)
        self.assertEqual(states['pending'], [('queued', None, False, False)])
        job_ids = {row['job_id'] for row in self.rows()}
        verified_bytes = (self.root / _target('verified')).read_bytes()

        config = self.config(budget=BUDGET)
        calls = []
        original = pipeline.publish_card
        interrupted = []

        def publish_once_failing(root, wiki_root, rel, *args, **kwargs):
            if str(rel).endswith('interrupted.md') and not interrupted:
                interrupted.append(rel)
                raise OSError('interrupted before publish')
            return original(root, wiki_root, rel, *args, **kwargs)

        # The CLI's missing dependency is repaired without changing the CLI file, so the
        # environment hash stays the one the release recorded as failed.
        with mock.patch('memvane.runtime.api.provider_run', side_effect=self._current_provider(calls)), \
                mock.patch.object(pipeline, 'publish_card', side_effect=publish_once_failing), \
                mock.patch.object(worker, 'verification_environment', return_value='absent'):
            self._passes(3, config)

        self.assertEqual(sorted(path for path, _ in calls),
                         sorted(_target(name) for name in ('pending', 'followup', 'interrupted', 'waiting')))
        self.assertEqual({template for _, template in calls} & {old_template}, set())
        self.assertEqual(len({template for _, template in calls}), 1)
        self.assertEqual(len(interrupted), 1)
        self.assertEqual({row['job_id'] for row in self.rows()}, job_ids)
        self.assertEqual(self._open_rows(), ([], []))
        self.assertNotIn('verify_input_changed',
                         [row['payload'].get('reason') for row in self._suppressions('verify_recheck').values()])
        for name in ('waiting', 'saved', 'verified', 'followup', 'interrupted', 'pending'):
            self.assertEqual(self._status(_target(name)), 'verified', name)
        self.assertEqual((self.root / _target('verified')).read_bytes(), verified_bytes)

        with mock.patch('memvane.runtime.api.provider_run') as paid:
            self._passes(2, config)
            paid.assert_not_called()
        self.assertEqual({row['job_id'] for row in self.rows()}, job_ids)

    def test_waiting_review_with_a_still_missing_cli_rechecks_once_per_bundle(self):
        self._released([('waiting',)])
        waiting = self._by_target()[_target('waiting')][-1]
        self.assertEqual((waiting['state'], waiting['reason']), ('deferred', 'auto_environment_wait'))
        config = self.config(budget=BUDGET)
        missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}',
                                  stderr='')
        with mock.patch('memvane.runtime.api.provider_run', return_value=missing) as cli, \
                mock.patch.object(worker, 'verification_environment', return_value='absent'):
            self._passes(3, config)
            starts = cli.call_count
            self._passes(3, config)
            # The recheck happens once in this bundle: the same environment starts nothing more.
            self.assertEqual(cli.call_count, starts)
        self.assertEqual(starts, 2)
        waiting, = [row for row in self.rows() if row['job_id'] == waiting['job_id']]
        self.assertEqual((waiting['state'], waiting['reason']), ('deferred', 'auto_environment_wait'))
        self.assertEqual(self._status(_target('waiting')), 'generated')

        calls = []
        with mock.patch('memvane.runtime.api.provider_run', side_effect=self._current_provider(calls)), \
                mock.patch.object(worker, 'verification_environment', return_value='repaired'):
            self._passes(3, config)
        self.assertEqual([path for path, _ in calls], [_target('waiting')])
        self.assertEqual(self._open_rows(), ([], []))
        self.assertEqual(self._status(_target('waiting')), 'verified')

    def test_changed_helper_source_stops_a_waiting_review_before_charging(self):
        released = self._released([('helper', 'helper-kept')], helpers=('helper', 'helper-kept'))
        self.assertEqual(sorted(released['calls']), [_target('helper-kept'), _target('helper')])
        followups = {row['payload']['targetPath']: row for row in self.rows() if row['payload'].get('_autoReverify')}
        self.assertEqual(sorted(followups), [_target('helper-kept'), _target('helper')])
        image = (self.root / _target('helper')).read_bytes()
        self.project.write_note('docs/helper-helper.md', 'Helper note for helper, rewritten.\n')

        calls = []
        config = self.config(budget=BUDGET)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=self._current_provider(calls)), \
                mock.patch.object(worker, 'verification_environment', return_value='absent'):
            self._passes(3, config)
        self.assertEqual([path for path, _ in calls], [_target('helper-kept')])
        closed, = [row for row in self.rows() if row['job_id'] == followups[_target('helper')]['job_id']]
        self.assertEqual((closed['state'], closed['reason']), ('done', 'auto_reverify_stopped'))
        self.assertEqual(self._suppressions('verify_recheck')[_target('helper')]['payload']['reason'],
                         'verify_input_changed')
        self.assertEqual((self.root / _target('helper')).read_bytes(), image)
        self.assertEqual(self._status(_target('helper')), 'generated')
        self.assertEqual(self._status(_target('helper-kept')), 'verified')
        self.assertEqual(self._open_rows(), ([], []))

    def test_template_and_another_input_change_still_stop_before_charging(self):
        self._released([('followup',)])
        followup, = [row for row in self.rows() if row['payload'].get('_autoReverify')]
        image = (self.root / _target('followup')).read_bytes()
        config = self.config(budget=BUDGET, maxSourceChars=1000)
        with mock.patch('memvane.runtime.api.provider_run') as paid:
            self._passes(3, config)
            paid.assert_not_called()
        closed, = [row for row in self.rows() if row['job_id'] == followup['job_id']]
        self.assertEqual((closed['state'], closed['reason']), ('done', 'auto_reverify_stopped'))
        self.assertEqual(self._suppressions('verify_recheck')[_target('followup')]['payload']['reason'],
                         'verify_input_changed')
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self._open_rows(), ([], []))
        self.assertEqual((self.root / _target('followup')).read_bytes(), image)
        self.assertEqual(self._status(_target('followup')), 'generated')

    def test_retroactive_first_review_from_the_release_runs_with_the_current_template(self):
        self._publish_released_inconclusive([{'sourcePath': SOURCE_REL, 'quote': 'Durable claim'}])
        released = _run_tagged_python(RELEASE, """
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from memvane.wiki.verify import api as verify, wiki_verify_worker as worker
values = json.loads(VALUES)
root, config = Path(values['root']), values['config']
missing = SimpleNamespace(returncode=127, stdout='{"_notStarted":{"version":1,"reason":"cli_absent"}}', stderr='')
with patch('memvane.runtime.api.provider_run', return_value=missing) as cli, \\
        patch.object(worker, 'verification_environment', return_value='absent'):
    for _ in range(4):
        verify.run(root, config, config['compile'])
print(json.dumps({'source': worker.__file__, 'starts': cli.call_count}))
""".replace('VALUES', repr(json.dumps({'root': str(self.root), 'config': self.config(budget=BUDGET)}))))
        self.assertGreater(released['starts'], 0)
        retro, = [row for row in self.rows() if row['payload'].get('_retroReview')]
        self.assertEqual((retro['state'], retro['reason']), ('deferred', 'auto_environment_wait'))
        job_ids = {row['job_id'] for row in self.rows()}

        calls = []
        config = self.config(budget=BUDGET)
        with mock.patch('memvane.runtime.api.provider_run', side_effect=self._current_provider(calls)), \
                mock.patch.object(worker, 'verification_environment', return_value='repaired'):
            self._passes(3, config)
        self.assertEqual([path for path, _ in calls], [CARD_REL])
        self.assertEqual({row['job_id'] for row in self.rows()}, job_ids)
        self.assertEqual(self._open_rows(), ([], []))
        self.assert_status('verified')
