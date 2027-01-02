"""Runtime provisioning rejects unapproved or unpinned model downloads."""
import os
import shutil
from unittest.mock import patch

from memvane.provider import embed_runtime as runtime
from memvane.provider.tests.support import Machine, package, write
from tests.support.case import FixtureCase


class Provisioning(FixtureCase):
    def test_download_requires_explicit_approval(self):
        called = []
        with self.assertRaisesRegex(runtime.RuntimeUnavailable,
                                    '^laya_embed_runtime_download_approval_required$'):
            runtime.provision_new(home=self.home, node=self.home / 'node',
                                  fetch=lambda *args: called.append(args))
        self.assertEqual(called, [])

    def test_model_bytes_must_match_the_pinned_sha(self):
        def fetch(_url, target):
            target.write_bytes(b'GGUF synthetic unapproved bytes')

        with patch.object(runtime, '_npm_cli'), \
                patch.object(runtime, '_relocatable_node', return_value=True), \
                patch.object(runtime, '_install_module', return_value=self.home / 'entry'):
            with self.assertRaisesRegex(runtime.RuntimeUnavailable,
                                        '^laya_embed_runtime_model_sha_mismatch$'):
                runtime.provision_new(home=self.home, approve_download=True,
                                      node=self.home / 'node', fetch=fetch)
        root = runtime.root(self.home)
        self.assertFalse((root / 'active.json').exists())
        self.assertEqual(list(root.glob('.provision-*')), [])


class SourceRefusals(Machine):
    """A source that is incomplete or moves while it is read never becomes a generation."""

    def refuse(self, reason, **options):
        with self.assertRaisesRegex(runtime.RuntimeUnavailable, '^laya_embed_runtime_' + reason + '$'):
            self.provision(**options)
        root = runtime.root(self.home)
        self.assertFalse((root / 'active.json').exists())
        self.assertEqual([path.name for path in (root / 'generations').iterdir()], [])
        self.assertEqual(list(root.glob('.provision-*')), [])

    def test_an_incomplete_package_tree_is_unavailable(self):
        module = self.registry / 'node-llama-cpp'
        whole = self.home / 'whole-registry'
        shutil.copytree(self.registry, whole)
        cases = {
            'required dependency missing': lambda: shutil.rmtree(self.registry / 'isexe'),
            'native package missing': lambda: shutil.rmtree(self.registry / '@node-llama-cpp'),
            'module metadata unreadable': lambda: write(module / 'package.json', 'not json'),
            'dependency metadata unreadable': lambda: write(self.registry / 'isexe/package.json', 'not json'),
            'dependencies not an object': lambda: package(self.registry / 'isexe', '3.1.1', deps=['which']),
        }
        for name, damage in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.registry)
                shutil.copytree(whole, self.registry)
                damage()
                self.refuse('source_unavailable')

    def test_a_relative_model_path_is_unavailable(self):
        self.refuse('source_unavailable', model_file='model.gguf')

    def test_a_model_that_grows_while_it_is_hashed_is_changed(self):
        model = write(self.home / 'model.gguf', self.model_bytes)
        with self.growing_on_read(model):
            self.refuse('source_changed', model_file=str(model))

    def test_a_package_file_that_grows_while_it_is_copied_is_changed(self):
        with self.growing_on_read('llama-addon.node'):
            self.refuse('source_changed')

    def test_a_model_replaced_between_its_hash_and_its_copy_is_changed(self):
        model = write(self.home / 'model.gguf', self.model_bytes)
        layout = runtime._source_layout

        def replace(entry):
            write(model, self.model_bytes[::-1])
            return layout(entry)

        with patch.object(runtime, '_source_layout', side_effect=replace):
            self.refuse('source_changed', model_file=str(model))

    def growing_on_read(self, target):
        """Append to ``target`` (a path or a file name) right after its first block is read."""
        real_open, real_read, opened = os.open, os.read, {}

        def open_file(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            opened.pop(fd, None)
            if flags == runtime.FLAGS and (path == target or os.path.basename(path) == target):
                opened[fd] = path
            return fd

        def read(fd, size):
            block = real_read(fd, size)
            path = opened.pop(fd, None)
            if path is not None:
                with open(path, 'ab') as out:
                    out.write(b'more')
            return block

        return patch.multiple(os, open=open_file, read=read)
