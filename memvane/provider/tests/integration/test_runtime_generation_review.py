"""Named runtime reviews validate the requested sealed generation."""
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from memvane.provider import embed_runtime as runtime
from memvane.provider.tests.support import Machine


class NamedGeneration(Machine):
    def setUp(self):
        super().setUp()
        self.first = self.provision()
        self.model_bytes += b'2'
        self.second = self.provision()
        self.pointer = runtime.root(self.home) / 'active.json'
        self.before = self.pointer.read_bytes()

    def test_named_generation_does_not_read_or_change_active_pointer(self):
        with patch.object(runtime, '_pointer', side_effect=AssertionError('pointer read')):
            named = runtime.select_generation(self.first['generation'], self.home)
        self.assertEqual(named, self.first)
        self.assertEqual(self.pointer.read_bytes(), self.before)
        self.assertEqual(runtime.select(self.home), self.second)

    def test_missing_outside_symlink_and_modified_generation_are_rejected(self):
        source = Path(self.first['generation'])
        outside = self.home / 'outside' / source.name
        shutil.copytree(source, outside)
        alias = runtime.root(self.home) / 'generations' / ('g-' + 'f' * 32)
        alias.symlink_to(outside, target_is_directory=True)
        for value in (source.name, str(outside), str(alias), self.first):
            with self.subTest(value=str(value)):
                with self.assertRaises(runtime.RuntimeUnavailable):
                    runtime.select_generation(value, self.home)
                self.assertEqual(self.pointer.read_bytes(), self.before)
        dependency = next(source.rglob('isexe/index.js'))
        dependency.write_bytes(dependency.read_bytes() + b' modified')
        with self.assertRaises(runtime.RuntimeUnavailable):
            runtime.select_generation(str(source), self.home)
        self.assertEqual(self.pointer.read_bytes(), self.before)
        self.assertEqual(runtime.select(self.home), self.second)

    def test_worker_start_rehashes_every_runtime_file(self):
        self.assertEqual(runtime.verify_attested_files(self.first, self.first[runtime.FILES_SHA]),
                         self.first[runtime.FILES_SHA])
        dependency = next(Path(self.first['generation']).rglob('lifecycle-utils/dist/index.js'))
        dependency.write_text('changed')
        with self.assertRaises(runtime.RuntimeUnavailable):
            runtime.verify_attested_files(self.first, self.first[runtime.FILES_SHA])

    def test_changed_js_dependency_is_new_content_not_equivalent(self):
        self.model_bytes = Path(self.first['modelPath']).read_bytes()
        dep = self.registry / 'lifecycle-utils' / 'dist' / 'index.js'
        dep.write_text('different synthetic dependency')
        changed = self.provision()
        self.assertNotEqual(changed['generation'], self.first['generation'])
        for name in ('nodeSha256', 'moduleEntrySha256', 'modelSha256'):
            self.assertEqual(changed[name], self.first[name])
        self.assertNotEqual(changed[runtime.FILES_SHA], self.first[runtime.FILES_SHA])

    def test_operations_return_the_sealed_generation_after_a_concurrent_switch(self):
        from contextlib import contextmanager
        self.model_bytes = Path(self.first['modelPath']).read_bytes()
        original_lock = runtime._lock
        evidence = []

        @contextmanager
        def switch_after_unlock(root):
            with original_lock(root):
                yield
            evidence.append(runtime.select(self.home)['generation'])
            with original_lock(root):
                runtime._activate(root, Path(self.second['generation']).name)

        with patch.object(runtime, '_lock', switch_after_unlock):
            result = self.provision()
        self.assertEqual(evidence, [self.first['generation']])
        self.assertEqual(result['generation'], self.first['generation'])
        self.assertEqual(result[runtime.FILES_SHA], self.first[runtime.FILES_SHA])
        self.assertEqual(runtime.select(self.home)['generation'], self.second['generation'])

    def test_corrupted_runtime_refuses_review(self):
        source = Path(self.first['generation'])
        dep = next(source.rglob('lifecycle-utils/dist/index.js'))
        native = Path(self.first['dependencyClosure'][0]['path'])
        model = Path(self.first['modelPath'])
        metadata = source / 'runtime.json'
        files = (dep, native, model, metadata)
        saved = {path: (path.read_bytes(), path.stat().st_mode & 0o777) for path in files}
        extra = source / 'node_modules' / 'unexpected.js'
        hardlink = self.home / 'second-link'
        for kind in ('dependency', 'native', 'model', 'extra', 'missing', 'symlink',
                     'public', 'hardlink', 'metadata'):
            with self.subTest(kind=kind):
                try:
                    if kind in ('dependency', 'native', 'model'):
                        target = {'dependency': dep, 'native': native, 'model': model}[kind]
                        target.write_bytes(target.read_bytes() + b'changed')
                    elif kind == 'extra':
                        extra.write_text('unexpected')
                        extra.chmod(0o600)
                    elif kind == 'missing':
                        dep.unlink()
                    elif kind == 'symlink':
                        dep.unlink()
                        dep.symlink_to(self.home)
                    elif kind == 'public':
                        dep.chmod(0o640)
                    elif kind == 'hardlink':
                        os.link(dep, hardlink)
                    else:
                        metadata.write_bytes(metadata.read_bytes() + b'corrupt')
                    with self.assertRaises(runtime.RuntimeUnavailable):
                        runtime.select_generation(str(source), self.home)
                    self.assertEqual(self.pointer.read_bytes(), self.before)
                finally:
                    extra.unlink(missing_ok=True)
                    hardlink.unlink(missing_ok=True)
                    for path, (data, mode) in saved.items():
                        if path.is_symlink():
                            path.unlink()
                        path.write_bytes(data)
                        path.chmod(mode)

    def test_corrupt_active_pointer_refuses_active_selection(self):
        self.pointer.write_text('{}')
        self.pointer.chmod(0o600)
        with self.assertRaises(runtime.RuntimeUnavailable):
            runtime.select(self.home)
        self.assertEqual(runtime.select_generation(self.first['generation'], self.home), self.first)

        self.assertEqual(self.provision(), self.second)
        self.assertEqual(runtime.select(self.home), self.second)

    def test_provision_removes_staging_left_by_an_interrupted_copy(self):
        stale = Path(self.second['generation']).parent / '.staging-interrupted'
        stale.mkdir(mode=0o700)
        (stale / 'partial').write_bytes(b'incomplete copy')

        self.assertEqual(self.provision(), self.second)
        self.assertFalse(stale.exists())

    def test_review_uses_named_generation_and_rejects_invalid_targets(self):
        from memvane.install import api as install_api
        from memvane.install.types import InstallBlocked
        from memvane.kernel import memvane_paths
        plugin = Path(__file__).resolve().parents[4]
        state = memvane_paths.install_root('4' * 32, self.home)
        source = Path(self.first['generation'])
        outside = self.home / 'outside' / source.name
        shutil.copytree(source, outside)
        alias = runtime.root(self.home) / 'generations' / ('g-' + 'f' * 32)
        alias.symlink_to(outside, target_is_directory=True)
        with patch('platform.system', return_value='Darwin'), \
             patch('platform.machine', return_value='arm64'):
            result = install_api.review_local_provider(plugin_root=plugin, state_root=state,
                dimension=2, runtime_generation=str(source))
            self.assertEqual(result['status'], 'review_required')
            self.assertEqual(result['embedRuntimeGeneration'], str(source))
            manifest = result['reviewedProvider']['providerManifest']
            self.assertEqual(manifest['modelPath'], self.first['modelPath'])
            self.assertEqual(manifest['nodePath'], self.first['nodePath'])
            self.assertFalse((self.home / '.cache' / 'qmd').exists())
            self.assertFalse(self.qmd_runtime.exists())
            for value in (source.name, str(outside), str(alias), self.first):
                with self.subTest(value=str(value)):
                    with self.assertRaises(InstallBlocked):
                        install_api.review_local_provider(plugin_root=plugin, state_root=state,
                            dimension=2, runtime_generation=value)
                    self.assertEqual(self.pointer.read_bytes(), self.before)
            dependency = next(source.rglob('isexe/index.js'))
            dependency.write_bytes(dependency.read_bytes() + b' modified')
            with self.assertRaises(InstallBlocked):
                install_api.review_local_provider(plugin_root=plugin, state_root=state,
                    dimension=2, runtime_generation=str(source))
        self.assertEqual(self.pointer.read_bytes(), self.before)
