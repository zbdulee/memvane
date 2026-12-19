"""Rows the v1.1.17 writer left under the previous wiki prompt templates, run by this version.

A template change alone schedules no review and no paid call. A first review still queued
runs once with the current template, and an automatic second review bound to the previous
template closes without a paid call instead of staying queued.
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest import mock

from memvane.wiki.engines.extractors import lib
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.verify.tests.recheck_support import RecheckCase, _run_tagged_python
from memvane.wiki.verify.tests.support import INCONCLUSIVE, PASS

RELEASE = 'v1.1.17'
CARDS = {
    'verified': ('.memvane/wiki/concepts/verified.md', 'docs/verified.md'),
    'followup': ('.memvane/wiki/concepts/followup.md', 'docs/followup.md'),
    'pending': ('.memvane/wiki/concepts/pending.md', 'docs/pending.md'),
}


def _template_sha() -> str:
    return hashlib.sha256(lib._VERIFY_PROMPT_TEMPLATE.encode('utf-8')).hexdigest()


class PromptTemplateUpgradeTests(RecheckCase):
    def _released_rows(self):
        """v1.1.17 reviews two cards (pass, inconclusive) and queues a third without running it."""
        payloads = {name: self._first_card_payload(f'# {name}\n\nDurable claim: {name} cites markdown.\n',
                                                   target=target, source_rel=source)
                    for name, (target, source) in CARDS.items()}
        data = {'root': str(self.root), 'config': self.config(),
                'cards': {name: [image.decode(), job, manifest] for name, (image, job, manifest) in payloads.items()},
                'answers': {CARDS['verified'][0]: PASS,
                            CARDS['followup'][0]: {**INCONCLUSIVE, 'reasons': ['INSUFFICIENT_EVIDENCE']}}}
        return _run_tagged_python(RELEASE, f"""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from memvane.wiki.engines import api as engines
from memvane.wiki.engines.extractors import lib
from memvane.wiki.verify import api as verify, wiki_verify_worker as worker
from memvane.wiki.workspace import api as workspace
values = json.loads({json.dumps(data)!r})
root, config = Path(values['root']), values['config']

def publish(name):
    image, job, manifest = values['cards'][name]
    with workspace.card_write_lock(root), workspace.mutation_lock(root):
        assert verify.publish_first_card(root, root / '.memvane/wiki', job, image.encode(),
                                         review=True, manifest=manifest)

calls = []
def provider(_argv, *, input, **_kwargs):
    payload = json.loads(input)
    calls.append(payload['card']['path'])
    answer = {{**values['answers'][payload['card']['path']],
              '_qmd': {{'verifyInvocation': engines.planned_verify_invocation(payload['engine'], payload)}}}}
    return SimpleNamespace(returncode=0, stdout=json.dumps(answer), stderr='')

publish('verified')
publish('followup')
with patch('memvane.runtime.api.provider_run', side_effect=provider):
    for _ in range(3):
        verify.run(root, config, config['compile'])
        if len(calls) == 2:
            break
publish('pending')
print(json.dumps({{'source': worker.__file__, 'calls': calls,
                  'template': hashlib.sha256(lib._VERIFY_PROMPT_TEMPLATE.encode('utf-8')).hexdigest()}}))
""")

    def _current_provider(self, calls):
        from memvane.wiki.engines import api as engines

        def provider(_argv, *, input, **_kwargs):
            payload = json.loads(input)
            invocation = engines.planned_verify_invocation(payload['engine'], payload)
            calls.append((payload['card']['path'], invocation['template']))
            answer = {**PASS, '_qmd': {'verifyInvocation': invocation}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(answer), stderr='')

        return provider

    def _status(self, name):
        text = (self.root / CARDS[name][0]).read_text(encoding='utf-8')
        return text.split('\nstatus: ', 1)[1].split('\n', 1)[0]

    def _open_compile_rows(self):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.queued_jobs('source', states=('queued', 'claimed'))

    def test_template_change_adds_no_review_and_no_paid_call(self):
        released = self._released_rows()
        self.assertEqual(sorted(released['calls']), sorted([CARDS['verified'][0], CARDS['followup'][0]]))
        self.assertNotEqual(released['template'], _template_sha())
        before = {row['job_id']: row for row in self.rows()}
        followup = [row for row in before.values() if row['payload'].get('_autoReverify')]
        self.assertEqual([(row['state'], row['payload']['_autoReverify']['input']['invocation']['template'])
                          for row in followup], [('queued', released['template'])])
        pending = [row for row in before.values()
                   if row['payload']['targetPath'] == CARDS['pending'][0]]
        self.assertEqual([row['state'] for row in pending], ['queued'])

        calls = []
        with mock.patch('memvane.runtime.api.provider_run', side_effect=self._current_provider(calls)):
            for _ in range(3):
                self.assertEqual(verify.reconcile_unreviewed(self.root, self.config())['queued'], 0)
                self.run_verify()

        # The only paid call is the first review the release had already queued.
        self.assertEqual(calls, [(CARDS['pending'][0], _template_sha())])
        after = {row['job_id']: row for row in self.rows()}
        self.assertEqual(set(after), set(before))
        self.assertEqual(self._open_compile_rows(), [])
        self.assertEqual([row for row in after.values() if row['state'] in ('queued', 'claimed', 'deferred')], [])
        closed = after[followup[0]['job_id']]
        self.assertEqual((closed['state'], closed['reason']), ('done', 'auto_reverify_stopped'))
        self.assertEqual(self._suppressions('verify_recheck')[CARDS['followup'][0]]['payload']['reason'],
                         'verify_input_changed')
        self.assertEqual((after[pending[0]['job_id']]['state'], after[pending[0]['job_id']]['reason']),
                         ('done', 'verified'))
        self.assertEqual([self._status(name) for name in CARDS], ['verified', 'generated', 'verified'])

        with mock.patch('memvane.runtime.api.provider_run') as paid:
            verify.reconcile_unreviewed(self.root, self.config())
            self.run_verify()
            paid.assert_not_called()
        self.assertEqual({row['job_id'] for row in self.rows()}, set(before))
