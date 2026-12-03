"""Extract dashboard fixtures from release tags without switching a checkout."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import subprocess
import tempfile

from tests.support.case import require_fixture_env, scaled

ROOT = Path(__file__).resolve().parents[3]


@lru_cache(maxsize=3)
def old_bundle(tag):
    dest = Path(tempfile.mkdtemp(prefix=tag + '-', dir=require_fixture_env()))
    archive = subprocess.run(['git', 'archive', tag, 'memvane', 'entry', 'package.json',
                              'plugin.json', 'plugin.yaml', '.codex-plugin', '.claude-plugin'],
                             cwd=ROOT, capture_output=True, timeout=scaled(20), check=True)
    subprocess.run(['tar', '-x', '-C', str(dest)], input=archive.stdout, timeout=scaled(20), check=True)
    return dest
