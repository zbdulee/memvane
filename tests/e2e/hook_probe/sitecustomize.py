"""Loaded only by the hook children of ``wiki_pipeline_e2e.py`` (first on their PYTHONPATH).

Every ``sqlite3.connect`` and every ``runtime.api.request`` call of the child is
appended as one JSON line to ``MEMVANE_E2E_HOOK_LOG``. A connect to a path inside
``MEMVANE_E2E_LEDGER_DIR`` (the project's ``.memvane/compile``) fails after it is
logged, so a hook that opened the wiki pipeline ledger is seen even where the
hook swallows the error. A wake answers ``queued`` as the durable wake queue
would; under ``QMD_SETUP_GUARD_FIXTURE=1`` the real call records nothing.

A probe that cannot patch the child ends it: ``site`` would otherwise report the
error on stderr and run the hook unobserved.
"""
import json
import os
from pathlib import Path
import sqlite3
import sys


def _install():
    log = os.environ['MEMVANE_E2E_HOOK_LOG']
    ledger_dir = os.environ['MEMVANE_E2E_LEDGER_DIR']
    root = str(Path(__file__).resolve().parents[3])

    def record(row):
        with open(log, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({**row, 'argv': sys.argv[1:3]}) + '\n')

    connect = sqlite3.connect

    def guarded_connect(database, *args, **kwargs):
        name = os.fsdecode(database) if isinstance(database, (str, bytes, os.PathLike)) else str(database)
        record({'sqlite': name})
        if ledger_dir in name:
            raise sqlite3.OperationalError('hook_opened_the_wiki_pipeline_ledger')
        return connect(database, *args, **kwargs)

    sqlite3.connect = guarded_connect

    if root not in sys.path:
        sys.path.append(root)
    from memvane.runtime import api as runtime_api

    def request(kind, target='', **_kwargs):
        record({'wake': kind, 'target': target})
        return {'status': 'queued'}

    runtime_api.request = request


try:
    _install()
except Exception:
    import traceback
    traceback.print_exc()
    raise SystemExit('hook probe failed') from None
