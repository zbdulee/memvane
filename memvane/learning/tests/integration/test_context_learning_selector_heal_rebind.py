"""Selector heal keeps another host's identical official adapter anchor.

Claude and Codex install the same bundle under different cache roots. A heal
run by one host must not rewrite a policy whose anchor is the other host's
identical copy: that rewrite invalidates prepared evidence on every run.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from memvane.learning.context_learning import adapter_binding, bundle_adapter, selector_heal


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='qmd-heal-rebind-')
        root = Path(self.temp.name).resolve(); root.chmod(0o700)
        self.state = root / 'state'; self.state.mkdir(mode=0o700)
        self.claude = root / 'claude/memvane/learning/context_learning/adapter.py'
        self.codex = root / 'codex/memvane/learning/context_learning/adapter.py'
        for path in (self.claude, self.codex):
            path.parent.mkdir(parents=True); path.write_text('adapter = 1\n')
        self.policy = {'schema': 'qmd-live-selector-v1', 'timeoutSeconds': 30, 'maxRssMib': 4096,
                       'trainerArgv': [sys.executable, str(self.claude), str(root / 'model')]}
        self.write(self.policy)
        self.scoped = []

    def tearDown(self):
        self.temp.cleanup()

    def write(self, policy):
        path = self.state / selector_heal.POLICY
        path.write_text(json.dumps(policy)); path.chmod(0o600)

    def read(self):
        return json.loads((self.state / selector_heal.POLICY).read_text())

    def rebind(self, binding, **kwargs):
        with patch.object(bundle_adapter, 'running_adapter', return_value=self.codex), \
                patch.object(adapter_binding, 'inference_argv', side_effect=binding), \
                patch.object(selector_heal, 'check_scope',
                             side_effect=lambda state, policy, home=None: self.scoped.append(policy)), \
                patch.object(selector_heal, '_official', return_value=None):
            return selector_heal.rebind(self.state, home=self.state, **kwargs)

class RebindTests(Fixture):
    def test_canonicalization_never_rewrites_an_accepted_profile(self):
        profile = self.state / 'learning-profile.json'
        profile.write_text('{}'); profile.chmod(0o600)
        before = (self.state / selector_heal.POLICY).read_bytes()
        with self.assertRaisesRegex(selector_heal.HealRefused, 'learning_profile_rebind_required'):
            self.rebind(lambda *a, **k: self.fail('canonicalization must not keep the old anchor'),
                        canonicalize=True)
        self.assertEqual((self.state / selector_heal.POLICY).read_bytes(), before)
        self.assertEqual(self.scoped, [])

    def test_identical_official_anchor_of_the_other_host_is_kept(self):
        before = (self.state / selector_heal.POLICY).read_bytes()
        policy, rebound = self.rebind(lambda argv, adapter, **kw: [argv[0], str(adapter), argv[2]])
        self.assertEqual((policy, rebound), (self.policy, False))
        self.assertEqual((self.state / selector_heal.POLICY).read_bytes(), before)
        self.assertEqual(self.scoped, [self.policy])

    def test_different_or_missing_anchor_is_still_rebound(self):
        def unsupported(argv, adapter, **kw): raise ValueError('unsupported_adapter')
        policy, rebound = self.rebind(unsupported)
        self.assertTrue(rebound)
        self.assertEqual(self.read()['trainerArgv'][1], str(self.codex))
        self.write(self.policy); self.claude.unlink()
        policy, rebound = self.rebind(lambda *a, **kw: self.fail('missing anchor needs no binding'))
        self.assertTrue(rebound)
        self.assertEqual(self.read()['trainerArgv'][1], str(self.codex))

    def test_binding_without_time_defers_without_rewriting(self):
        before = (self.state / selector_heal.POLICY).read_bytes()
        def late(argv, adapter, **kw): raise adapter_binding.BindingTimeout('trainer_timeout')
        with self.assertRaises(selector_heal.HealDeferred):
            self.rebind(late)
        self.assertEqual((self.state / selector_heal.POLICY).read_bytes(), before)

    # 1.0.19: an unavailable host listing defers the rebind proof instead of refusing it.
    def test_unavailable_inventory_defers_the_official_proof(self):
        before = (self.state / selector_heal.POLICY).read_bytes()
        def unsupported(argv, adapter, **kw): raise ValueError('unsupported_adapter')
        unavailable = selector_heal.HealDeferred('host_inventory_unavailable')
        with patch.object(bundle_adapter, 'running_adapter', return_value=self.codex), \
                patch.object(adapter_binding, 'inference_argv', side_effect=unsupported), \
                patch.object(selector_heal, '_official', side_effect=unavailable), \
                self.assertRaises(selector_heal.HealDeferred) as caught:
            selector_heal.rebind(self.state, home=self.state)
        self.assertEqual(str(caught.exception), 'host_inventory_unavailable')
        self.assertEqual((self.state / selector_heal.POLICY).read_bytes(), before)
        with patch.object(bundle_adapter, 'running_adapter', return_value=self.codex), \
                patch.object(adapter_binding, 'inference_argv', side_effect=unsupported), \
                patch.object(selector_heal, '_official', side_effect=ValueError('record_missing')), \
                self.assertRaisesRegex(selector_heal.HealRefused, 'adapter_not_official'):
            selector_heal.rebind(self.state, home=self.state)


class HealTests(Fixture):
    def test_kept_other_host_anchor_still_prepares_missing_evidence(self):
        from memvane.learning.context_learning import local_cycle
        (self.state / 'active-checkpoint.json').write_text('{}')
        (self.state / 'active-checkpoint.json').chmod(0o600)
        before = (self.state / selector_heal.POLICY).read_bytes()
        attested, prepared, admits = [], [], [False, True]
        class Trainer:
            # The real trainer accepts only its own sibling adapter module.
            def __init__(inner, argv, **kwargs):
                if argv[1] != str(self.codex):
                    raise ValueError('invalid_verified_laya_command')
                attested.append(argv)
            def _prepare(inner, mode, *, cwd): pass
        home = self.state.parent / 'home'; home.mkdir(mode=0o700)
        with patch.object(bundle_adapter, 'running_adapter', return_value=self.codex), \
                patch.object(adapter_binding, 'inference_argv',
                             side_effect=lambda argv, adapter, **kw: [argv[0], str(adapter), argv[2]]), \
                patch.object(selector_heal, 'check_scope', return_value=None), \
                patch.object(selector_heal, 'admitted', side_effect=lambda *a: admits.pop(0)), \
                patch.object(selector_heal, 'pressure', return_value=None), \
                patch.object(selector_heal, 'prepare', side_effect=lambda state, policy: prepared.append(policy)), \
                patch.object(local_cycle, 'VerifiedLayaTrainer', Trainer), \
                patch('memvane.kernel.memvane_paths.state_base', return_value=home):
            result = selector_heal.heal('/synthetic/project', home=home, state=self.state)
        self.assertEqual(result, {'status': 'selector_prepared', 'rebound': False})
        self.assertEqual((self.state / selector_heal.POLICY).read_bytes(), before)
        self.assertEqual([argv[1] for argv in attested], [str(self.codex)])
        self.assertEqual(prepared[0]['trainerArgv'][1], str(self.codex))


if __name__ == '__main__':
    unittest.main()
