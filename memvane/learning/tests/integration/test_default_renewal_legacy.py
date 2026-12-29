"""Legacy migration needs accepted release evidence, not a cache-shaped path."""
from copy import deepcopy
import shutil
from unittest import mock

from memvane.learning import default_renewal_plan as planning
from memvane.learning.context_learning import learning_profile, project_scope, shared_root
from memvane.learning.tests.renewal_fixture import RenewalFixture


class LegacyRenewal(RenewalFixture):
    def legacy(self):
        grant=self.read(project_scope.NAME)
        grant['proposal']['binding']['hostRegistry']=project_scope._registry_binding(self.project)
        grant['acceptedSha256']=project_scope.proposal_sha256(grant['proposal'])
        self.write(self.root/project_scope.NAME,grant)
        profile=self.read(learning_profile.NAME)
        profile['proposal']['runtimeApprovalSha256']=grant['acceptedSha256']
        profile['acceptedSha256']=learning_profile.digest(profile['proposal'])
        self.write(self.root/learning_profile.NAME,profile)
        self.write(self.root/learning_profile.INSTALL,{**profile,'phase':'activated'})
        setup=self.read('project-learning-setup.json')
        setup['profileProposal']=profile['proposal']
        setup['written'][learning_profile.NAME]=planning.sha(planning.raw(profile))
        self.write(self.root/'project-learning-setup.json',setup)
        row=grant['proposal']['binding']['installations'][0]
        release={key:row[key] for key in ('version','codeSha256','executableSha256','adapterSha256')}
        release[row['host']]=row['manifestSha256']
        return release

    def test_legacy_release_evidence_migrates_with_or_without_old_cache(self):
        release=self.legacy()
        old=self.running
        self.select()
        shutil.rmtree(old)
        # Synthetic release pin exercises the algorithm. The immutable real
        # 1.0.15 pin is separately checked against the base Git tree.
        with mock.patch.object(planning,'LEGACY_RELEASE',release):
            self.assertEqual(self.renew()['status'],'renewed')
        grant=project_scope.require(self.root,shared_root._policy(self.root),'local_train')
        self.assertEqual(grant['binding']['hostRegistry']['schema'],'memvane-host-self-v1')

    def test_legacy_exact_cache_bytes_and_release_pin_both_apply(self):
        release=self.legacy()
        self.select()
        with mock.patch.object(planning,'LEGACY_RELEASE',release):
            self.assertEqual(self.renew()['status'],'renewed')

    def test_legacy_path_without_release_evidence_is_rejected_without_writes(self):
        release=self.legacy()
        self.select()
        release['codeSha256']='0'*64
        before=self.snapshot_targets()
        with mock.patch.object(planning,'LEGACY_RELEASE',release):
            with self.assertRaisesRegex(ValueError,'legacy_provenance_unproved'):self.renew()
        self.assertEqual(before,self.snapshot_targets())

    def test_legacy_same_version_different_bytes_is_refused(self):
        release=self.legacy()
        old=self.running
        shutil.rmtree(old)
        self.select(version='1.0.15',marker='changed')
        # A retained cache at the old path has to match its original fingerprint.
        before=self.snapshot_targets()
        with mock.patch.object(planning,'LEGACY_RELEASE',release):
            with self.assertRaisesRegex(ValueError,'previous_bundle_changed'):self.renew()
        self.assertEqual(before,self.snapshot_targets())


class PublishedSameVersionRenewal(RenewalFixture):
    initial_version = '1.1.7'

    def published_release(self):
        row = self.read(project_scope.NAME)['proposal']['binding']['installations'][0]
        return {**{key: row[key] for key in ('version', 'codeSha256', 'executableSha256', 'adapterSha256')},
                row['host']: row['manifestSha256']}

    def replace_cache(self, *, host='codex', marker='B'):
        self.select(host=host, version=self.initial_version, marker=marker)

    def test_official_same_version_replacement_preserves_approved_authority(self):
        original = self.read(project_scope.NAME)['proposal']
        release = self.published_release()
        self.replace_cache()
        with mock.patch.object(planning, 'PUBLISHED_PREDECESSORS', (release,)):
            self.assertEqual(self.renew()['status'], 'renewed')
        updated = self.read(project_scope.NAME)['proposal']
        self.assertEqual(planning._without(updated, {'binding'}), planning._without(original, {'binding'}))
        self.assertEqual(updated['binding']['hostRegistry'], original['binding']['hostRegistry'])
        self.assertEqual(updated['binding']['codeSha256'], self.code())
        self.assertNotEqual(updated['binding']['codeSha256'], original['binding']['codeSha256'])
        self.assertEqual(self.original['project-learning-setup.json'],
                         (self.root / 'project-learning-setup.json').read_bytes())
        self.assertEqual(self.renew()['status'], 'current')

    def test_unpinned_or_partial_same_version_predecessor_is_refused(self):
        release = self.published_release()
        self.replace_cache()
        before = self.snapshot_targets()
        for field in ('codeSha256', 'executableSha256', 'adapterSha256', 'codex'):
            with self.subTest(field=field), mock.patch.object(
                planning, 'PUBLISHED_PREDECESSORS', ({**release, field: '0' * 64},)
            ):
                with self.assertRaisesRegex(ValueError, 'previous_bundle_changed'):
                    self.renew()
                self.assertEqual(self.snapshot_targets(), before)
                self.assertFalse((self.root / learning_profile.RENEWAL).exists())

    def test_pin_does_not_allow_cross_host_or_changed_marketplace(self):
        release = self.published_release()
        before = self.snapshot_targets()
        self.replace_cache(host='claude')
        with mock.patch.object(planning, 'PUBLISHED_PREDECESSORS', (release,)):
            with self.assertRaisesRegex(ValueError, 'same_version_changed'):
                self.renew()
            self.replace_cache()
            self.codex['source']['url'] = 'https://github.com/different/source.git'
            with self.assertRaises(ValueError):
                self.renew()
        self.assertEqual(self.snapshot_targets(), before)
        self.assertFalse((self.root / learning_profile.RENEWAL).exists())

    def test_same_version_crash_replays_only_the_same_proven_replacement(self):
        from memvane.learning import default_renewal

        release = self.published_release()
        self.replace_cache()
        restore = default_renewal._restore_bytes

        def interrupted(*args, **kwargs):
            restore(*args, **kwargs)
            raise InterruptedError('synthetic write interruption')

        with mock.patch.object(planning, 'PUBLISHED_PREDECESSORS', (release,)):
            with mock.patch.object(default_renewal, '_restore_bytes', side_effect=interrupted):
                with self.assertRaises(InterruptedError):
                    self.renew()
            before = self.snapshot_targets()
            self.replace_cache(marker='unapproved different B')
            with self.assertRaisesRegex(ValueError, 'same_version_changed'):
                self.renew()
            self.assertEqual(self.snapshot_targets(), before)
            self.assertTrue((self.root / learning_profile.RENEWAL).exists())
            self.replace_cache()
            self.assertEqual(self.renew()['status'], 'renewed')
        self.assertFalse((self.root / learning_profile.RENEWAL).exists())
