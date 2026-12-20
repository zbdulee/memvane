"""Run released state writers in a process with their own complete imports."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .case import require_fixture_env, scaled

ROOT = Path(__file__).resolve().parents[2]


class ReleasedWriter:
    def __init__(self, case, tag):
        fixture = tempfile.TemporaryDirectory(prefix='released-writer-', dir=require_fixture_env())
        case.addClassCleanup(fixture.cleanup)
        root = Path(fixture.name).resolve()
        self.tree = root / 'tree'
        self.tree.mkdir(mode=0o700)
        archive = root / 'bundle.tar'
        subprocess.run(['git', 'archive', '--format=tar', '--output', str(archive), tag],
                       cwd=ROOT, check=True, timeout=scaled(30))
        subprocess.run(['tar', '-xf', str(archive), '-C', str(self.tree)], check=True, timeout=scaled(30))
        archive.unlink()

    def run(self, source, *args, timeout_seconds=20):
        require_fixture_env()
        env = {key: value for key, value in os.environ.items()
               if key in ('HOME', 'MEMVANE_TEST_RUNTIME_ROOT', 'QMD_SETUP_GUARD_FIXTURE', 'PATH', 'TMPDIR', 'LANG')}
        # A guarded module can own the deadline for a multi-stage released fixture.
        timeout = None if timeout_seconds is None else scaled(timeout_seconds)
        subprocess.run([sys.executable, '-E', '-s', '-B', '-c', source, *(str(arg) for arg in args)],
                       cwd=self.tree, env=env, check=True, timeout=timeout)
