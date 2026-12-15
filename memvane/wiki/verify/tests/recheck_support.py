"""Fixture writers and provider replies shared by the review transition suites."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from memvane.wiki.card import api as wiki_card
from memvane.wiki.pipeline import api as pipeline
from memvane.wiki.verify import api as verify
from memvane.wiki.verify.tests.support import (
    CARD_REL,
    HASH,
    INCONCLUSIVE,
    SOURCE,
    SOURCE_REL,
    VerifyCase,
    card_text,
)
from memvane.wiki.workspace import api as workspace
from tests.support.case import require_fixture_env, scaled

REPO_ROOT = Path(__file__).resolve().parents[4]


@lru_cache(maxsize=4)
def _tagged_bundle(tag: str) -> Path:
    dest = Path(tempfile.mkdtemp(prefix=f'mv-stagec-{tag}-', dir=require_fixture_env()))
    archive = subprocess.run(
        ['git', 'archive', tag, 'memvane', 'entry', 'package.json',
         'plugin.json', 'plugin.yaml', '.codex-plugin', '.claude-plugin'],
        cwd=REPO_ROOT, capture_output=True, timeout=scaled(30), check=True,
    )
    subprocess.run(['tar', '-x', '-C', str(dest)], input=archive.stdout, timeout=scaled(30), check=True)
    return dest


def _run_tagged_python(tag: str, code: str, env_extra: dict | None = None) -> dict:
    bundle = _tagged_bundle(tag)
    env = {**os.environ, 'PYTHONPATH': str(bundle), 'PYTHONDONTWRITEBYTECODE': '1', **(env_extra or {})}
    proc = subprocess.run(
        [sys.executable, '-B', '-c', code],
        cwd=bundle, env=env, capture_output=True, text=True, timeout=scaled(60), check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f'tagged {tag} failed ({proc.returncode}): {proc.stderr}\n{proc.stdout}')
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    if not Path(out['source']).is_relative_to(bundle):
        raise AssertionError(f'expected {tag} bundle source under {bundle}, got {out["source"]}')
    return out


class RecheckCase(VerifyCase):
    def _transitions(self):
        return [row['transition'] for row in pipeline.log_rows(self.root, 'verify_log')
                if row.get('event') == 'wiki.verify.transition']

    def _review_provider(self, replies, counts):
        from memvane.wiki.engines import api as engines

        def provider(_argv, *, input, **_kwargs):
            reply = next(replies)
            if isinstance(reply, SimpleNamespace):
                return reply
            counts.append(reply['verdict'])
            payload = json.loads(input)
            invocation = engines.planned_verify_invocation(payload['engine'], payload)
            answer = {**reply, '_qmd': {'verifyInvocation': invocation}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(answer), stderr='')

        return provider

    def _assert_no_charge_attempt(self, job_id, reason):
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            attempts = store.suppression_rows('paid_attempt')
        attempt, = [row['payload'] for key, row in attempts.items() if key.startswith(f'verify:{job_id}:')]
        self.assertEqual((attempt['segmentEntries'], attempt['notStarted']), (0, reason))
        self.assertFalse(attempt.get('potentiallyPaid'))

    def _first_card_payload(self, source_text=SOURCE, *, target=CARD_REL, source_rel=SOURCE_REL):
        source = self.project.write_note(source_rel, source_text)
        rev = self.project.revision(source)
        rev_lines = 'sourceRevisions:\n' + '\n'.join('  - ' + item for item in wiki_card.dump_source_revisions([rev]))
        text = card_text('generated', source_hash=HASH, extra_fm=rev_lines)
        image = text.encode('utf-8')
        sources = [{'kind': 'file', 'path': source_rel, 'collection': self.project.raw_name}]
        job = {
            'ts': '2026-07-04T00:00:00Z',
            'kind': 'review',
            'targetPath': target,
            'expectedTargetHash': hashlib.sha256(image).hexdigest(),
            'sources': sources,
            'sourceRevisions': [rev],
            'authoritativeSources': sources,
            'sourceHash': HASH,
            'engine': 'claude',
            'trigger': 'post_tool_source',
        }
        manifest = {
            'action': 'created', 'targetPath': target, 'sourceHash': HASH,
            'status': 'generated', 'engine': 'claude',
        }
        return image, job, manifest

    def _publish_real_card(self, *, review: bool = True) -> tuple[bytes, dict]:
        """Publish a generated card through the real ``publish_first_card`` writer."""
        image, job, manifest = self._first_card_payload()
        with workspace.card_write_lock(self.root), workspace.mutation_lock(self.root):
            ok = verify.publish_first_card(
                self.root, self.root / '.memvane/wiki', job, image, review=review, manifest=manifest,
            )
        self.assertTrue(ok)
        return image, job

    def _enqueue_manual_review_row(self) -> dict:
        cfg = self.config()
        res = verify.enqueue_manual_review(self.root, cfg, CARD_REL, engine='claude')
        self.assertEqual(res['status'], 'queued', res)
        return res

    def _install_hermes_bundle(self, types_bytes: bytes) -> Path:
        plugin = self.home / '.hermes/plugins/memvane'
        target = plugin / 'memvane/settings/types.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(types_bytes)
        return plugin

    def _suppressions(self, kind: str) -> dict:
        with pipeline.open_pipeline(self.root, readonly=True) as store:
            return store.suppression_rows(kind)

    def _discard_temps(self) -> list[Path]:
        if not self.card.parent.is_dir():
            return []
        return sorted(p for p in self.card.parent.iterdir() if p.name.startswith('.discard-'))

    def _publish_released_inconclusive(self, claims, *, source_text=SOURCE, target=CARD_REL,
                                       source_rel=SOURCE_REL, tag='v1.1.16', review=True):
        image, job, manifest = self._first_card_payload(source_text, target=target, source_rel=source_rel)
        args = {'root': str(self.root), 'job': job, 'manifest': manifest, 'image': image.decode(),
                'config': self.config(), 'verdict': {**INCONCLUSIVE, 'claims': claims}, 'review': review}
        result = _run_tagged_python(tag, f"""
import json
from pathlib import Path
from unittest.mock import patch
from memvane.wiki.verify import api as verify, wiki_verify_worker as worker
from memvane.wiki.engines import api as engines
from memvane.wiki.workspace import api as workspace
values = json.loads({json.dumps(args)!r})
root, config = Path(values['root']), values['config']
with workspace.card_write_lock(root), workspace.mutation_lock(root):
    assert verify.publish_first_card(root, root / '.memvane/wiki', values['job'], values['image'].encode(),
                                     review=values['review'], manifest=values['manifest'])
with patch.object(engines, 'run_extractor', return_value=(values['verdict'], None, 0)) as fake:
    if values['review']:
        assert worker.run(root, config, config['compile'])['processed'] == 1
    print(json.dumps({{'source': worker.__file__, 'calls': fake.call_count}}))
""")
        self.assertEqual(result['calls'], int(review))
        self.assertIn('status: generated', (self.root / target).read_text(encoding='utf-8'))
        return job
