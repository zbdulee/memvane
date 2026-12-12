"""S2: the fixture test case: a private HOME and test runtime root per test.

``FixtureCase.setUp`` refuses unless the run is a fixture run (``runDomain``
or an e2e wrapper): HOME outside the account home, ``QMD_SETUP_GUARD_FIXTURE=1``
and an absolute ``MEMVANE_TEST_RUNTIME_ROOT``. Each test then gets
``self.home`` (a new 0700 directory under the run HOME, set as ``HOME``),
``self.runtime`` (its own 0700 test runtime root, set as
``MEMVANE_TEST_RUNTIME_ROOT``) and ``self.tmp``, with ``XDG_CONFIG_HOME``
unset so user settings resolve under ``self.home``; the environment is restored
afterwards. Waiting is by polling a predicate in this process: no ``sleep``
child process. Waits and timeouts multiply by the run's load scale
(``MEMVANE_TEST_TIME_SCALE``, set by tests/support/timing.mjs; 1.0 when absent).
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import pwd
import tempfile
import time
import unittest


def account_home():
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def require_fixture_env():
    """The run HOME (resolved); raises ``RuntimeError`` outside a fixture run."""
    home = Path(os.environ.get('HOME', '')).resolve()
    account = account_home()
    runtime = os.environ.get('MEMVANE_TEST_RUNTIME_ROOT')
    if (home == account or account in home.parents
            or os.environ.get('QMD_SETUP_GUARD_FIXTURE') != '1'
            or not runtime or not os.path.isabs(runtime)):
        raise RuntimeError('fixture run required: temporary HOME, QMD_SETUP_GUARD_FIXTURE=1 '
                           'and an absolute MEMVANE_TEST_RUNTIME_ROOT')
    return home


TIME_SCALE_ENV = 'MEMVANE_TEST_TIME_SCALE'


def time_scale():
    """The run's load scale, 1.0 to 4.0; 1.0 when unset or unreadable."""
    try:
        value = float(os.environ.get(TIME_SCALE_ENV, '1'))
    except ValueError:
        return 1.0
    return min(4.0, max(1.0, value)) if value == value else 1.0


def scaled(seconds):
    """``seconds`` of a test wait or subprocess timeout under the run's load scale."""
    return seconds * time_scale()


def wait_until(predicate, timeout=10.0, interval=0.02):
    """Poll ``predicate`` until it returns a truthy value (returned) or the scaled ``timeout`` passes."""
    timeout = scaled(timeout)
    end = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= end:
            raise AssertionError('condition not reached within %.1f s' % timeout)
        time.sleep(interval)


async def wait_until_async(predicate, timeout=10.0, interval=0.02):
    """``wait_until`` for an event loop: the loop keeps running (and reaping children)."""
    timeout = scaled(timeout)
    end = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= end:
            raise AssertionError('condition not reached within %.1f s' % timeout)
        await asyncio.sleep(interval)


class FixtureCase(unittest.TestCase):
    """A test with its own HOME, test runtime root and scratch directory."""

    def setUp(self):
        super().setUp()
        try:
            base = require_fixture_env()
        except RuntimeError as exc:
            self.fail(str(exc))
        # Short names: the per-install socket path under HOME is at most 100 bytes.
        self.home = Path(tempfile.mkdtemp(prefix='h', dir=base)).resolve()
        os.chmod(self.home, 0o700)
        self.runtime = self.home / 'rt'
        self.runtime.mkdir(mode=0o700)
        self.tmp = self.home / 'tmp'
        self.tmp.mkdir(mode=0o700)
        saved = {key: os.environ.get(key)
                 for key in ('HOME', 'MEMVANE_TEST_RUNTIME_ROOT', 'TMPDIR', 'XDG_CONFIG_HOME')}

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            tempfile.tempdir = None
        self.addCleanup(restore)
        os.environ['HOME'] = str(self.home)
        os.environ['MEMVANE_TEST_RUNTIME_ROOT'] = str(self.runtime)
        os.environ['TMPDIR'] = str(self.tmp)
        # User settings resolve under this test's HOME, never a shared XDG config directory.
        os.environ.pop('XDG_CONFIG_HOME', None)
        tempfile.tempdir = None

    wait_until = staticmethod(wait_until)
    wait_until_async = staticmethod(wait_until_async)
