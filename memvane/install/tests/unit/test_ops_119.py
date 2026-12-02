"""1.1.9 PR1: setup gitignore guidance and prepared-install reattestation."""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest
from unittest import mock

from memvane.install.application import onboarding_activation
from memvane.install.types import InstallBlocked
from memvane.journal.types import JournalEvidenceError
from tests.support.case import FixtureCase

ROOT = Path(__file__).resolve().parents[4]


class Ops119Tests(FixtureCase):
    def test_setup_gitignore_entries_and_skill_doc(self):
        expected = (
            '.memvane/route.json',
            '.memvane/selection.json',
            '.memvane/wiki/.memvane-root',
            '.memvane/compile/',
            '.memvane/wiki/**/.*',
        )
        self.assertEqual(onboarding_activation.GITIGNORE_ENTRIES, expected)
        skill = (ROOT / 'skills/setup/SKILL.md').read_text(encoding='utf-8')
        for entry in expected:
            self.assertEqual(skill.count(entry), 1, entry)
        self.assertNotIn('1.0.1', skill)
        self.assertNotIn('1.0.2+', skill)
        self.assertIn('initial_build_provider_changed', skill)

        repo = self.home / 'repo'
        repo.mkdir(mode=0o700)
        subprocess.run(['git', 'init'], cwd=repo, check=True, capture_output=True, text=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
        (repo / '.gitignore').write_text('\n'.join(expected) + '\n', encoding='utf-8')
        (repo / '.memvane/wiki/concepts').mkdir(parents=True)
        (repo / '.memvane/compile').mkdir(parents=True)
        (repo / '.memvane/settings.json').write_text('{"name":"demo","skipPaths":[]}\n', encoding='utf-8')
        (repo / '.memvane/wiki/concepts/guide.md').write_text('# Guide\n', encoding='utf-8')
        subprocess.run(['git', 'add', '.gitignore', '.memvane/settings.json', '.memvane/wiki/concepts/guide.md'],
                       cwd=repo, check=True, capture_output=True, text=True)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, check=True, capture_output=True, text=True)

        (repo / '.memvane/wiki/.memvane-root').write_text('', encoding='utf-8')
        (repo / '.memvane/compile/wiki-pipeline.sqlite3').write_text('x', encoding='utf-8')
        (repo / '.memvane/compile/edit-inbox.jsonl').write_text('x', encoding='utf-8')
        (repo / '.memvane/wiki/.publish-123.tmp').write_text('x', encoding='utf-8')
        (repo / '.memvane/wiki/concepts/.publish-456.tmp').write_text('x', encoding='utf-8')
        (repo / '.memvane/wiki/concepts/new-card.md').write_text('# New\n', encoding='utf-8')

        for ignored in (
            '.memvane/wiki/.memvane-root',
            '.memvane/compile/wiki-pipeline.sqlite3',
            '.memvane/compile/edit-inbox.jsonl',
            '.memvane/wiki/.publish-123.tmp',
            '.memvane/wiki/concepts/.publish-456.tmp',
        ):
            res = subprocess.run(['git', 'check-ignore', ignored], cwd=repo, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, ignored)

        for kept in (
            '.memvane/wiki/concepts/new-card.md',
            '.memvane/wiki/concepts/guide.md',
            '.memvane/settings.json',
        ):
            res = subprocess.run(['git', 'check-ignore', kept], cwd=repo, capture_output=True, text=True)
            self.assertEqual(res.returncode, 1, kept)

        tracked = subprocess.run(['git', 'ls-files'], cwd=repo, check=True, capture_output=True, text=True).stdout.splitlines()
        self.assertIn('.memvane/settings.json', tracked)
        self.assertIn('.memvane/wiki/concepts/guide.md', tracked)

    def test_prepared_provider_manifest_reattests_and_rejects_identity_change(self):
        from memvane.journal import api as journal
        from memvane.provider import api as provider

        state = self.home / 'state'
        state.mkdir(mode=0o700)
        manifest = {'workerSha256': 'a' * 64, 'providerArtifactSha256': 'b' * 64}
        attestation = {'schema': 'memvane-provider-attestation-v1'}
        profile = {'profileId': 'test'}

        with mock.patch.object(provider, 'fixture_port', return_value=None), \
                mock.patch.object(journal, 'provider_manifest', side_effect=[(manifest, False), manifest]), \
                mock.patch.object(provider, 'reattestation_update') as update:
            got = onboarding_activation._ensure_prepared_provider_manifest(state, attestation, profile)
        self.assertEqual(got, manifest)
        update.assert_called_once_with(state, manifest)

        with mock.patch.object(provider, 'fixture_port', return_value=None), \
                mock.patch.object(journal, 'provider_manifest', return_value=(manifest, False)), \
                mock.patch.object(provider, 'reattestation_update', side_effect=ValueError('reattest_identity_changed')):
            with self.assertRaisesRegex(InstallBlocked, 'initial_build_provider_changed'):
                onboarding_activation._ensure_prepared_provider_manifest(state, attestation, profile)

        with mock.patch.object(journal, 'provider_manifest',
                               side_effect=JournalEvidenceError('provider_identity_changed')):
            with self.assertRaisesRegex(InstallBlocked, 'initial_build_provider_changed'):
                onboarding_activation._ensure_prepared_provider_manifest(state, attestation, profile)

        with mock.patch.object(journal, 'provider_manifest',
                               side_effect=JournalEvidenceError('worker_attestation_invalid')):
            with self.assertRaisesRegex(JournalEvidenceError, 'worker_attestation_invalid'):
                onboarding_activation._ensure_prepared_provider_manifest(state, attestation, profile)


if __name__ == '__main__':
    unittest.main()
