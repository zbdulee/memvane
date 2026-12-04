// The shared fixtures in tests/support (test_support.py), in a fixture HOME.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { createConnection } from 'node:net';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { acquireModuleSlot, activeSlotSocket, appliedFileConcurrency, leftoverProcesses,
  moduleConcurrency, moduleName, moduleTimeoutMs, recordedDurations, resultCommit, runModule,
  startModuleSlotBroker, testModules } from './runner.mjs';
import { fixtureEnv, fixtureHome, removeTemp } from './temp.mjs';
import { REFERENCE_START_MS, TIME_SCALE_ENV, clampScale, scaleOf, timeScale, waitUntilAsync } from './timing.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');

test('tests/support fixtures', () => {
  const fixture = fixtureHome('mvs');
  try {
    const r = spawnSync('python3', ['-B', '-m', 'unittest', 'tests.support.test_support', '-v'],
      { cwd: ROOT, encoding: 'utf8', timeout: 600000, env: fixtureEnv(fixture) });
    if (r.stderr) process.stderr.write(r.stderr.slice(-12000));
    assert.ifError(r.error);
    assert.equal(r.signal, null);
    assert.equal(r.status, 0);
    assert.match(r.stderr, /\nOK\b/);
    assert.deepEqual(leftoverProcesses(fixture.home), []);
  } finally {
    removeTemp(fixture.home);
  }
});

test('wiki trust probe reads a card the project builder wrote', async () => {
  const { wikiTrustState } = await import('./wiki_trust.mjs');
  const fixture = fixtureHome('mvw');
  try {
    const env = fixtureEnv(fixture);
    const made = spawnSync('python3', ['-B', '-c', [
      'import sys',
      'from tests.support.project import make_project',
      'p = make_project(sys.argv[1], name="trust")',
      'n = p.write_note("notes/a.md", "The amber lantern glows.\\n")',
      'p.write_card("concepts/a.md", title="Amber", body="The amber lantern glows.\\n", sources=[n])',
      'print(p.root)',
    ].join('\n'), fixture.home], { cwd: ROOT, encoding: 'utf8', env });
    assert.equal(made.status, 0, made.stderr);
    const project = made.stdout.trim();
    const previous = process.env.HOME;
    process.env.HOME = fixture.home;
    try {
      const state = wikiTrustState(project, '.memvane/wiki/concepts/a.md');
      assert.equal(state.status, 'verified');
      assert.equal(state.trusted, true);
      assert.equal(state.revisions.length, 1);
    } finally {
      process.env.HOME = previous;
    }
  } finally {
    removeTemp(fixture.home);
  }
});

test('module timeout: three times the record, 60 s floor, 180 s unrecorded, scaled', () => {
  assert.equal(moduleTimeoutMs(100), 300000);
  assert.equal(moduleTimeoutMs(4), 60000);
  assert.equal(moduleTimeoutMs(0), 60000);
  assert.equal(moduleTimeoutMs(undefined), 180000);
  assert.equal(moduleTimeoutMs('100'), 180000);
  assert.equal(moduleTimeoutMs(100, 2.5), 750000);
  assert.equal(moduleTimeoutMs(undefined, 4), 720000);
  // A scale under one never shortens a timeout.
  assert.equal(moduleTimeoutMs(100, 0.5), 300000);
  assert.deepEqual(recordedDurations('/nonexistent/durations.json'), {});
});

test('a failing module is reported under its own name and the other module passes', async () => {
  const fixture = fixtureHome('mvr');
  const saved = process.env.MEMVANE_TEST_RESULTS;
  try {
    const root = join(fixture.home, 'tree');
    const tier = join(root, 'pkg', 'tests', 'unit');
    mkdirSync(join(tier, 'deep'), { recursive: true });
    for (const dir of ['pkg', 'pkg/tests', 'pkg/tests/unit', 'pkg/tests/unit/deep']) {
      writeFileSync(join(root, dir, '__init__.py'), '');
    }
    const body = (ok) => `import unittest\nclass T(unittest.TestCase):\n    def test_it(self):\n        self.assertTrue(${ok})\n`;
    writeFileSync(join(tier, 'test_b_bad.py'), body('False'));
    writeFileSync(join(tier, 'test_a_ok.py'), body('True'));
    writeFileSync(join(tier, 'deep', 'test_c_ok.py'), body('True'));
    writeFileSync(join(tier, 'helper.py'), 'raise SystemExit(3)\n');
    const modules = testModules(tier, root);
    assert.deepEqual(modules, ['pkg/tests/unit/deep/test_c_ok.py', 'pkg/tests/unit/test_a_ok.py',
      'pkg/tests/unit/test_b_bad.py']);
    assert.equal(moduleName(modules[0]), 'pkg.tests.unit.deep.test_c_ok');
    const results = join(fixture.home, 'results.jsonl');
    process.env.MEMVANE_TEST_RESULTS = results;
    const outcome = [];
    for (const file of modules) {
      try {
        await runModule(file, { root, timeoutMs: 60000, label: `pkg unit python ${file}` });
        outcome.push('pass');
      } catch (err) {
        assert.match(String(err.message), /pkg unit python pkg\/tests\/unit\/test_b_bad\.py exited 1/);
        outcome.push('fail');
      }
    }
    assert.deepEqual(outcome, ['pass', 'pass', 'fail']);
    const rows = readFileSync(results, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
    assert.deepEqual(rows.map((row) => [row.module, row.status]),
      modules.map((file, index) => [file, outcome[index]]));
    assert.ok(rows.every((row) => typeof row.seconds === 'number' && row.seconds >= 0));
    // Each row carries the run's load scale and the commit of this checkout.
    assert.ok(rows.every((row) => row.scale === timeScale() && row.commit === resultCommit()));
    assert.match(resultCommit(), /^[0-9a-f]{40}$/);
    assert.equal(resultCommit({ MEMVANE_TEST_COMMIT: 'pr-head' }), 'pr-head');
  } finally {
    if (saved === undefined) delete process.env.MEMVANE_TEST_RESULTS;
    else process.env.MEMVANE_TEST_RESULTS = saved;
    removeTemp(fixture.home);
  }
});

test('moduleConcurrency defaults to 1, caps at 3, and couples with file concurrency and serial modes', () => {
  for (const env of [{}, { MEMVANE_MODULE_CONCURRENCY: '' }, { MEMVANE_MODULE_CONCURRENCY: '0' },
    { MEMVANE_MODULE_CONCURRENCY: '-1' }, { MEMVANE_MODULE_CONCURRENCY: 'abc' },
    { MEMVANE_MODULE_CONCURRENCY: '2.5' }]) {
    assert.equal(moduleConcurrency(env, []), 1);
  }
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '1' }, []), 1);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '2' }, []), 2);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3' }, []), 3);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '9' }, []), 3);

  // Coupled with applied file concurrency so file * module <= 3.
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', MEMVANE_TEST_CONCURRENCY_APPLIED: '1' }, []), 3);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', MEMVANE_TEST_CONCURRENCY_APPLIED: '2' }, []), 1);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', MEMVANE_TEST_CONCURRENCY_APPLIED: '3' }, []), 1);
  // Applied value from guard overrides a stale requested MEMVANE_TEST_CONCURRENCY env.
  assert.equal(appliedFileConcurrency({ MEMVANE_TEST_CONCURRENCY_APPLIED: '1', MEMVANE_TEST_CONCURRENCY: '3' }, []), 1);
  assert.equal(moduleConcurrency({
    MEMVANE_MODULE_CONCURRENCY: '3',
    MEMVANE_TEST_CONCURRENCY_APPLIED: '1',
    MEMVANE_TEST_CONCURRENCY: '3',
  }, []), 3);

  // Without guard env, CLI --test-concurrency and MEMVANE_TEST_CONCURRENCY bound file concurrency.
  assert.equal(appliedFileConcurrency({}, ['--test', '--test-concurrency=2']), 2);
  assert.equal(appliedFileConcurrency({}, ['--test', '--test-concurrency', '3']), 3);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3' }, ['--test', '--test-concurrency=2']), 1);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3' }, ['--test', '--test-concurrency', '3']), 1);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', MEMVANE_TEST_CONCURRENCY: '2' }, []), 1);

  // Last part (part 5) and real model tests always stay serial.
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', MEMVANE_TEST_PART: '5/5' }, []), 1);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', MEMVANE_TEST_PART: '2/5' }, []), 3);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', QMD_DEVELOPMENT_GUARD_NONCE: 'nonce' }, []), 1);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', QMD_REAL_MODEL_TESTS: '1' }, []), 1);
  assert.equal(moduleConcurrency({ MEMVANE_MODULE_CONCURRENCY: '3', QMD_REAL_MODEL_TESTS: '' }, []), 3);

  // With a shared slot broker, each runner may request up to slotBudget (<= 3) even when file > 1.
  const shared = {
    MEMVANE_MODULE_CONCURRENCY: '3',
    MEMVANE_TEST_CONCURRENCY_APPLIED: '3',
    MEMVANE_MODULE_SLOT_SOCKET: '/tmp/mv-slot-test.sock',
    MEMVANE_MODULE_SLOT_BUDGET: '3',
  };
  assert.equal(activeSlotSocket(shared), '/tmp/mv-slot-test.sock');
  assert.equal(moduleConcurrency(shared, []), 3);
  assert.equal(moduleConcurrency({ ...shared, MEMVANE_MODULE_SLOT_BUDGET: '2' }, []), 2);
  assert.equal(moduleConcurrency({ ...shared, MEMVANE_MODULE_SLOT_BUDGET: '9' }, []), 3);
  // Missing or invalid slot budget falls back to static file * module <= 3.
  assert.equal(activeSlotSocket({ ...shared, MEMVANE_MODULE_SLOT_BUDGET: '' }), null);
  assert.equal(moduleConcurrency({ ...shared, MEMVANE_MODULE_SLOT_BUDGET: '' }, []), 1);
  // Serial-only modes disable shared slots even if socket env is present.
  assert.equal(activeSlotSocket({ ...shared, MEMVANE_TEST_PART: '5/5' }), null);
  assert.equal(moduleConcurrency({ ...shared, MEMVANE_TEST_PART: '5/5' }, []), 1);
  assert.equal(activeSlotSocket({ ...shared, QMD_DEVELOPMENT_GUARD_NONCE: 'nonce' }), null);
  assert.equal(moduleConcurrency({ ...shared, QMD_DEVELOPMENT_GUARD_NONCE: 'nonce' }, []), 1);
  assert.equal(activeSlotSocket({ ...shared, QMD_REAL_MODEL_TESTS: '1' }), null);
  assert.equal(moduleConcurrency({ ...shared, QMD_REAL_MODEL_TESTS: '1' }, []), 1);
  assert.equal(activeSlotSocket({ ...shared, MEMVANE_SCALE_TESTS: '1' }), null);
  assert.equal(moduleConcurrency({ ...shared, MEMVANE_SCALE_TESTS: '1' }, []), 1);
});

test('shared module slot broker bounds cross-runner concurrency, requires explicit release, and faults on SIGKILL or disconnect', async () => {
  const fixture = fixtureHome('mvs');
  const sockPath = join(fixture.home, 'slots.sock');
  const broker = await startModuleSlotBroker(2, sockPath);
  try {
    const root = join(fixture.home, 'tree');
    const barrier = join(fixture.home, 'barrier');
    mkdirSync(barrier, { recursive: true });
    const runnerUrl = pathToFileURL(join(ROOT, 'tests', 'support', 'runner.mjs')).href;
    for (const dom of ['doma', 'domb']) {
      const tier = join(root, 'memvane', dom, 'tests', 'unit');
      mkdirSync(tier, { recursive: true });
      for (const dir of ['memvane', `memvane/${dom}`, `memvane/${dom}/tests`, `memvane/${dom}/tests/unit`]) {
        writeFileSync(join(root, dir, '__init__.py'), '');
      }
      writeFileSync(join(root, 'memvane', dom, 'tests', 'run.test.mjs'), [
        `import { runDomain } from ${JSON.stringify(runnerUrl)};`,
        `runDomain({ domain: ${JSON.stringify(dom)}, tiers: ['unit'], root: ${JSON.stringify(root)} });`,
        '',
      ].join('\n'));
    }
    // Domain A runs one quick module; Domain B runs two modules that must overlap after A finishes.
    writeFileSync(join(root, 'memvane', 'doma', 'tests', 'unit', 'test_a1.py'), [
      'import pathlib, unittest',
      `BARRIER = pathlib.Path(${JSON.stringify(barrier)})`,
      'class T(unittest.TestCase):',
      '    def test_quick(self):',
      "        (BARRIER / 'a1.done').write_text('ok')",
      '',
    ].join('\n'));
    const peerB = (mine, other) => [
      'import pathlib, select, time, unittest',
      `BARRIER = pathlib.Path(${JSON.stringify(barrier)})`,
      'class T(unittest.TestCase):',
      '    def test_overlap(self):',
      `        (BARRIER / '${mine}.ready').write_text('ok')`,
      '        deadline = time.monotonic() + 10.0',
      `        while not (BARRIER / '${other}.ready').exists() and time.monotonic() < deadline:`,
      '            select.select([], [], [], 0.02)',
      `        self.assertTrue((BARRIER / '${other}.ready').exists(), 'long domain did not claim idle slot')`,
      '',
    ].join('\n');
    writeFileSync(join(root, 'memvane', 'domb', 'tests', 'unit', 'test_b1.py'), peerB('b1', 'b2'));
    writeFileSync(join(root, 'memvane', 'domb', 'tests', 'unit', 'test_b2.py'), peerB('b2', 'b1'));

    const runnerA = join(root, 'memvane', 'doma', 'tests', 'run.test.mjs');
    const runnerB = join(root, 'memvane', 'domb', 'tests', 'run.test.mjs');
    const childEnv = fixtureEnv(fixture, {
      MEMVANE_TEST_CONCURRENCY_APPLIED: '2',
      MEMVANE_MODULE_CONCURRENCY: '2',
      MEMVANE_MODULE_SLOT_SOCKET: sockPath,
      MEMVANE_MODULE_SLOT_BUDGET: '2',
      MEMVANE_TEST_PART: '',
      QMD_DEVELOPMENT_GUARD_NONCE: '',
    });
    delete childEnv.NODE_TEST_CONTEXT;
    delete childEnv.NODE_TEST_WORKER_ID;
    const child = spawn('node', ['--test', '--test-concurrency=2', runnerA, runnerB], {
      cwd: root,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: childEnv,
    });
    let out = '';
    let err = '';
    child.stdout.on('data', (chunk) => { out += chunk; });
    child.stderr.on('data', (chunk) => { err += chunk; });
    const status = await new Promise((done, fail) => {
      child.once('error', fail);
      child.once('close', (code) => done(code));
    });
    assert.equal(status, 0, `${out}\n${err}`);
    assert.match(`${out}\n${err}`, /shared slots/);
    const afterRun = broker.stats();
    assert.equal(afterRun.active, 0);
    assert.equal(afterRun.waiting, 0);
    assert.equal(afterRun.peakActive, 2);
    assert.equal(afterRun.totalGrants, 3);
    assert.equal(afterRun.faulted, false);

    // Abort while waiting for a full broker sends CANCEL\n and does not fault or leak slots.
    const hold1 = await acquireModuleSlot(sockPath);
    const hold2 = await acquireModuleSlot(sockPath);
    const waitAbort = new AbortController();
    const pendingWait = acquireModuleSlot(sockPath, { signal: waitAbort.signal });
    await waitUntilAsync(() => broker.stats().waiting === 1, { timeoutMs: 5000 });
    waitAbort.abort();
    await assert.rejects(() => pendingWait, /aborted/);
    await waitUntilAsync(() => broker.stats().waiting === 0, { timeoutMs: 5000 });
    assert.equal(broker.stats().faulted, false);
    await hold1.release();
    await hold2.release();
    await waitUntilAsync(() => broker.stats().active === 0, { timeoutMs: 5000 });

    // Fragmented RELEASE\n holds the slot until newline completes, then grants the waiter.
    const fragConn = createConnection(sockPath);
    fragConn.setEncoding('utf8');
    let fragBuf = '';
    fragConn.on('data', (chunk) => { fragBuf += chunk; });
    await waitUntilAsync(() => fragBuf.includes('GRANT\n'), { timeoutMs: 5000 });
    const fragPeer = await acquireModuleSlot(sockPath);
    const fragWaiter = acquireModuleSlot(sockPath);
    await waitUntilAsync(() => broker.stats().active === 2 && broker.stats().waiting === 1, { timeoutMs: 5000 });
    await new Promise((done, fail) => fragConn.write('REL', (err) => (err ? fail(err) : done())));
    const fragProbeAbort = new AbortController();
    const fragProbeWait = acquireModuleSlot(sockPath, { signal: fragProbeAbort.signal });
    await waitUntilAsync(() => broker.stats().waiting === 2, { timeoutMs: 5000 });
    fragProbeAbort.abort();
    await assert.rejects(() => fragProbeWait, /aborted/);
    await waitUntilAsync(() => broker.stats().waiting === 1, { timeoutMs: 5000 });
    assert.equal(broker.stats().active, 2);
    assert.equal(broker.stats().waiting, 1);
    assert.equal(broker.stats().faulted, false);
    fragConn.end('EASE\n');
    const fragGranted = await fragWaiter;
    await waitUntilAsync(() => fragBuf.includes('ACK\n'), { timeoutMs: 5000 });
    await fragGranted.release();
    await fragPeer.release();
    await waitUntilAsync(() => broker.stats().active === 0, { timeoutMs: 5000 });

    // Timeout and abort inside runModule both clean up and release their shared slot.
    const hangFile = 'memvane/doma/tests/unit/test_hang_slot.py';
    writeFileSync(join(root, hangFile), [
      'import select, unittest',
      'class T(unittest.TestCase):',
      '    def test_hang(self):',
      '        select.select([], [], [], 30)',
      '',
    ].join('\n'));
    await assert.rejects(
      () => runModule(hangFile, { root, timeoutMs: 500, label: 'slot timeout', slotSocketPath: sockPath }),
      /slot timeout ran past its/,
    );
    await waitUntilAsync(() => broker.stats().active === 0, { timeoutMs: 5000 });
    assert.equal(broker.stats().faulted, false);

    const runAbort = new AbortController();
    const running = runModule(hangFile, {
      root, timeoutMs: 60000, label: 'slot abort', signal: runAbort.signal, slotSocketPath: sockPath,
    });
    await waitUntilAsync(() => broker.stats().active === 1, { timeoutMs: 5000 });
    runAbort.abort();
    await assert.rejects(() => running, /slot abort aborted/);
    await waitUntilAsync(() => broker.stats().active === 0, { timeoutMs: 5000 });
    assert.equal(broker.stats().faulted, false);

    // SIGKILL of a holder WITHOUT explicit RELEASE\n faults the broker, rejects queued waiters,
    // and notifies active running modules so they stop their Python child immediately.
    const capture = (p) => p.then((value) => ({ ok: true, value }), (error) => ({ ok: false, error }));
    const holder = spawn('node', ['-e',
      `import('node:net').then(({ createConnection }) => {`
      + `const s = createConnection(${JSON.stringify(sockPath)});`
      + `s.on('data', (d) => { if (String(d).includes('GRANT')) process.stdout.write('HELD\\n'); });`
      + `});`,
    ], { stdio: ['ignore', 'pipe', 'pipe'] });
    let heldOut = '';
    holder.stdout.on('data', (chunk) => { heldOut += chunk; });
    await waitUntilAsync(() => heldOut.includes('HELD'), { timeoutMs: 5000 });
    const runningOnPeer = capture(runModule(hangFile, {
      root, timeoutMs: 60000, label: 'peer on fault', slotSocketPath: sockPath,
    }));
    await waitUntilAsync(() => broker.stats().active === 2, { timeoutMs: 5000 });
    const waitingAfterKill = capture(acquireModuleSlot(sockPath));
    await waitUntilAsync(() => broker.stats().waiting === 1, { timeoutMs: 5000 });
    holder.kill('SIGKILL');
    const waitResult = await waitingAfterKill;
    assert.equal(waitResult.ok, false);
    assert.match(String(waitResult.error?.message), /broker faulted: slot_holder_lost/);
    const peerResult = await runningOnPeer;
    assert.equal(peerResult.ok, false);
    assert.match(String(peerResult.error?.message), /module slot lost.*slot_holder_lost/);
    await waitUntilAsync(() => broker.stats().faulted === true, { timeoutMs: 5000 });
    assert.equal(broker.stats().faultReason, 'slot_holder_lost');

    // Abrupt broker close/disconnect while Python is running notifies onLost and stops the module immediately.
    const dropSock = join(fixture.home, 'drop.sock');
    const brokerDrop = await startModuleSlotBroker(1, dropSock);
    try {
      const runningDuringDrop = capture(runModule(hangFile, {
        root, timeoutMs: 60000, label: 'broker drop', slotSocketPath: dropSock,
      }));
      await waitUntilAsync(() => brokerDrop.stats().active === 1, { timeoutMs: 5000 });
      await brokerDrop.close();
      const dropResult = await runningDuringDrop;
      assert.equal(dropResult.ok, false);
      assert.match(String(dropResult.error?.message), /module slot broker disconnected while slot was held/);
    } finally {
      await brokerDrop.close();
    }
  } finally {
    await broker.close();
    removeTemp(fixture.home);
  }
});

test('guarded SIGKILL of Node runner while Python is ready blocks queued waiter and settles surviving Python', async (t) => {
  const fixture = fixtureHome('mvg');
  try {
    const root = join(fixture.home, 'tree');
    const barrier = join(fixture.home, 'barrier');
    const readyDir = join(barrier, 'ready');
    const guardState = join(fixture.home, 'guard-state');
    mkdirSync(readyDir, { recursive: true });
    mkdirSync(guardState, { mode: 0o700, recursive: true });
    const runnerUrl = pathToFileURL(join(ROOT, 'tests', 'support', 'runner.mjs')).href;
    for (const dom of ['doma', 'domb']) {
      const tier = join(root, 'memvane', dom, 'tests', 'unit');
      mkdirSync(tier, { recursive: true });
      for (const dir of ['memvane', `memvane/${dom}`, `memvane/${dom}/tests`, `memvane/${dom}/tests/unit`]) {
        writeFileSync(join(root, dir, '__init__.py'), '');
      }
      writeFileSync(join(root, 'memvane', dom, 'tests', 'run.test.mjs'), [
        `import { runDomain } from ${JSON.stringify(runnerUrl)};`,
        `runDomain({ domain: ${JSON.stringify(dom)}, tiers: ['unit'], root: ${JSON.stringify(root)} });`,
        '',
      ].join('\n'));
    }
    const sleeper = (dom, name) => [
      'import json, os, pathlib, select, subprocess, unittest',
      `READY = pathlib.Path(${JSON.stringify(readyDir)})`,
      `MODULE = 'memvane.${dom}.tests.unit.test_${name}'`,
      'def _proc_identity(pid):',
      '    r = subprocess.run(["ps", "-p", str(pid), "-o", "lstart=,command="],',
      '        capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})',
      '    if r.returncode != 0:',
      '        return "", ""',
      '    parts = r.stdout.strip().split(None, 5)',
      '    return (" ".join(parts[:5]), parts[5].strip()) if len(parts) == 6 else ("", "")',
      'class T(unittest.TestCase):',
      '    def test_hold(self):',
      '        py_pid, node_pid = os.getpid(), os.getppid()',
      '        py_start, py_cmd = _proc_identity(py_pid)',
      '        node_start, node_cmd = _proc_identity(node_pid)',
      `        tmp = READY / '${name}.tmp'`,
      '        tmp.write_text(json.dumps({',
      `            'name': '${name}', 'module': MODULE,`,
      "            'pyPid': py_pid, 'pyStart': py_start, 'pyCmd': py_cmd,",
      "            'nodePid': node_pid, 'nodeStart': node_start, 'nodeCmd': node_cmd,",
      '        }))',
      `        os.replace(tmp, READY / '${name}.json')`,
      '        select.select([], [], [], 30)',
      '',
    ].join('\n');
    writeFileSync(join(root, 'memvane', 'doma', 'tests', 'unit', 'test_a1.py'), sleeper('doma', 'a1'));
    writeFileSync(join(root, 'memvane', 'domb', 'tests', 'unit', 'test_b1.py'), sleeper('domb', 'b1'));
    writeFileSync(join(root, 'memvane', 'domb', 'tests', 'unit', 'test_b2.py'), sleeper('domb', 'b2'));

    const runnerA = join(root, 'memvane', 'doma', 'tests', 'run.test.mjs');
    const runnerB = join(root, 'memvane', 'domb', 'tests', 'run.test.mjs');
    const brokerReport = join(barrier, 'broker.json');
    const waiterQueued = join(barrier, 'waiter.queued');
    const driver = join(fixture.home, 'guard_driver.py');
    writeFileSync(driver, [
      'import json, sys',
      'from pathlib import Path',
      'from types import SimpleNamespace',
      `sys.path.insert(0, ${JSON.stringify(ROOT)})`,
      'from scripts import development_guard as guard',
      'SAMPLE = {"total_bytes": 16 * 1024**3, "available_percent": 25.0, "pressure": "warning",',
      '          "swap_bytes": 0, "load_per_cpu": 0.1, "cpu_count": 4}',
      'guard.system_sample = lambda: dict(SAMPLE)',
      'guard.execution_hold = lambda: False',
      'OrigBroker = guard.ModuleSlotBroker',
      'class SpyBroker(OrigBroker):',
      '    def _accept(self):',
      '        super()._accept()',
      '        if self.active_count() == 2 and self.waiting_count() >= 1:',
      `            Path(${JSON.stringify(waiterQueued)}).write_text("1")`,
      '    def close(self):',
      `        Path(${JSON.stringify(brokerReport)}).write_text(json.dumps({`,
      '            "peak_active": self.peak_active,',
      '            "total_grants": self.total_grants,',
      '            "fault_reason": self.fault(),',
      '        }))',
      '        super().close()',
      'guard.ModuleSlotBroker = SpyBroker',
      'args = SimpleNamespace(',
      '    kind="test", exclusive=True, max_seconds=60, sample_seconds=2,',
      '    calibration_envelope=None,',
      `    command=["node", "--test", "--test-concurrency=2", ${JSON.stringify(runnerA)}, ${JSON.stringify(runnerB)}],`,
      ')',
      `raise SystemExit(guard.run_job(args, Path(${JSON.stringify(guardState)})))`,
      '',
    ].join('\n'));

    const driverEnv = fixtureEnv(fixture, {
      MEMVANE_MODULE_CONCURRENCY: '2',
      MEMVANE_TEST_PART: '',
      QMD_DEVELOPMENT_GUARD_NONCE: '',
    });
    delete driverEnv.NODE_TEST_CONTEXT;
    delete driverEnv.NODE_TEST_WORKER_ID;
    const guardProc = spawn('python3', ['-B', driver], {
      cwd: root,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: driverEnv,
    });
    let gOut = '';
    let gErr = '';
    guardProc.stdout.on('data', (chunk) => { gOut += chunk; });
    guardProc.stderr.on('data', (chunk) => { gErr += chunk; });

    let guardExit = null;
    guardProc.once('error', (error) => {
      guardExit = { code: null, signal: null, error };
    });
    guardProc.once('close', (code, signal) => {
      guardExit = { code, signal, error: null };
    });
    const waitGuardClose = (timeoutMs) => waitUntilAsync(() => guardExit, { timeoutMs });

    const inspectPid = (pid) => {
      if (!Number.isInteger(pid) || pid <= 1) return null;
      const r = spawnSync('ps', ['-p', String(pid), '-o', 'lstart=,command='], {
        encoding: 'utf8',
        env: { ...process.env, LC_ALL: 'C' },
      });
      if (r.error || r.status !== 0) return null;
      const line = r.stdout.trim();
      const match = line.match(/^(\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+([\s\S]+)$/);
      if (!match) return null;
      return { start: match[1].replace(/\s+/g, ' '), command: match[2].trim() };
    };
    const matchesRecordedProcess = (pid, expectedStart, marker) => {
      if (!expectedStart || !marker) return false;
      const info = inspectPid(pid);
      return info !== null && info.start === expectedStart && info.command.includes(marker);
    };
    const reapVerifiedProcess = async (pid, expectedStart, marker) => {
      if (!matchesRecordedProcess(pid, expectedStart, marker)) return;
      try { process.kill(pid, 'SIGTERM'); } catch { /* already gone */ }
      try {
        await waitUntilAsync(() => !matchesRecordedProcess(pid, expectedStart, marker), { timeoutMs: 1500 });
        return;
      } catch { /* escalate only if same verified synthetic process is still alive */ }
      if (!matchesRecordedProcess(pid, expectedStart, marker)) return;
      try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
      try {
        await waitUntilAsync(() => !matchesRecordedProcess(pid, expectedStart, marker), { timeoutMs: 1500 });
      } catch { /* best effort */ }
    };

    const readyEntries = () => {
      if (!existsSync(readyDir)) return [];
      return readdirSync(readyDir)
        .filter((f) => f.endsWith('.json'))
        .map((f) => JSON.parse(readFileSync(join(readyDir, f), 'utf8')));
    };

    let victims = [];
    try {
      await waitUntilAsync(() => {
        if (guardExit !== null) {
          throw new Error(`guard exited before ready barrier:\n${gOut}\n${gErr}`);
        }
        return readyEntries().length === 2 && existsSync(waiterQueued);
      }, { timeoutMs: 15000 });
      victims = readyEntries();
      // Confirm recorded ready-phase identity for both ready Python processes and their Node runners,
      // then SIGKILL ONLY one Node runner parent.
      for (const entry of victims) {
        assert.ok(entry.pyStart && entry.nodeStart && entry.nodeCmd, JSON.stringify(entry));
        assert.equal(matchesRecordedProcess(entry.pyPid, entry.pyStart, entry.module), true, JSON.stringify(entry));
        assert.equal(matchesRecordedProcess(entry.nodePid, entry.nodeStart, entry.nodeCmd), true, JSON.stringify(entry));
      }
      const target = victims[0];
      const killStartedNs = process.hrtime.bigint();
      process.kill(target.nodePid, 'SIGKILL');

      // Guard must settle well before the 30s sleeper or 60s wall-time budget expires;
      // keep a generous non-flaky ceiling and record the observed duration as a diagnostic.
      const settleLimitMs = 15000;
      const { code: exitCode, signal: exitSignal, error: exitError } = await waitGuardClose(
        Math.max(1000, Math.floor(settleLimitMs / timeScale())),
      );
      const settleMs = Math.round(Number(process.hrtime.bigint() - killStartedNs) / 1e6);
      t.diagnostic(`guarded SIGKILL slot_holder_lost settled in ${settleMs}ms`);
      assert.ifError(exitError);
      assert.equal(exitSignal, null, `${gOut}\n${gErr}`);
      assert.equal(exitCode, 75, `${gOut}\n${gErr}`);
      assert.ok(settleMs < settleLimitMs, `expected settlement before sleeper/wall timeout, got ${settleMs}ms`);
      const state = JSON.parse(readFileSync(join(guardState, 'active.json'), 'utf8'));
      assert.equal(state.status, 'stopped');
      assert.equal(state.reason, 'slot_holder_lost');
      assert.equal(state.settled, true);
      assert.equal(state.pressure, 'warning');
      assert.equal(state.moduleSlotBudget, 2);

      const brokerStats = JSON.parse(readFileSync(brokerReport, 'utf8'));
      assert.equal(brokerStats.peak_active, 2);
      assert.equal(brokerStats.total_grants, 2);
      assert.equal(brokerStats.fault_reason, 'slot_holder_lost');
      // Queued 3rd module never started.
      assert.equal(readyEntries().length, 2);
      // Both ready Python children (including the orphaned one) and killed runner were settled by guard OwnedTree cleanup.
      for (const entry of victims) {
        assert.equal(
          matchesRecordedProcess(entry.pyPid, entry.pyStart, entry.module),
          false,
          `surviving python pid ${entry.pyPid} (${entry.module}) was not cleaned up`,
        );
      }
      assert.equal(
        matchesRecordedProcess(target.nodePid, target.nodeStart, target.nodeCmd),
        false,
        `target node runner pid ${target.nodePid} still alive`,
      );
    } finally {
      if (guardExit === null) {
        try { guardProc.kill('SIGTERM'); } catch { /* already gone */ }
        try {
          await waitGuardClose(10000);
        } catch {
          try { guardProc.kill('SIGKILL'); } catch { /* already gone */ }
          try { await waitGuardClose(2000); } catch { /* ignore */ }
        }
      }
      const recorded = new Map();
      for (const entry of [...victims, ...readyEntries()]) {
        recorded.set(entry.name, entry);
      }
      for (const entry of recorded.values()) {
        await reapVerifiedProcess(entry.pyPid, entry.pyStart, entry.module);
        await reapVerifiedProcess(entry.nodePid, entry.nodeStart, entry.nodeCmd);
      }
    }
  } finally {
    removeTemp(fixture.home);
  }
});

test('guarded baseline 3 cap bounds 3 runners x 2 modules to peak_active <= 3', async () => {
  const fixture = fixtureHome('mv3');
  try {
    const root = join(fixture.home, 'tree');
    const guardState = join(fixture.home, 'guard-state');
    const brokerReport = join(fixture.home, 'broker.json');
    mkdirSync(guardState, { mode: 0o700, recursive: true });
    const runnerUrl = pathToFileURL(join(ROOT, 'tests', 'support', 'runner.mjs')).href;
    const runners = [];
    for (const dom of ['d1', 'd2', 'd3']) {
      const tier = join(root, 'memvane', dom, 'tests', 'unit');
      mkdirSync(tier, { recursive: true });
      for (const dir of ['memvane', `memvane/${dom}`, `memvane/${dom}/tests`, `memvane/${dom}/tests/unit`]) {
        writeFileSync(join(root, dir, '__init__.py'), '');
      }
      const runnerFile = join(root, 'memvane', dom, 'tests', 'run.test.mjs');
      writeFileSync(runnerFile, [
        `import { runDomain } from ${JSON.stringify(runnerUrl)};`,
        `runDomain({ domain: ${JSON.stringify(dom)}, tiers: ['unit'], root: ${JSON.stringify(root)} });`,
        '',
      ].join('\n'));
      runners.push(runnerFile);
      for (const m of ['1', '2']) {
        writeFileSync(join(tier, `test_${dom}_${m}.py`), [
          'import select, unittest',
          'class T(unittest.TestCase):',
          '    def test_ok(self):',
          '        select.select([], [], [], 0.05)',
          '',
        ].join('\n'));
      }
    }
    const driver = join(fixture.home, 'cap3_driver.py');
    writeFileSync(driver, [
      'import json, sys',
      'from pathlib import Path',
      'from types import SimpleNamespace',
      `sys.path.insert(0, ${JSON.stringify(ROOT)})`,
      'from scripts import development_guard as guard',
      'SAMPLE = {"total_bytes": 16 * 1024**3, "available_percent": 70.0, "pressure": "normal",',
      '          "swap_bytes": 0, "load_per_cpu": 0.1, "cpu_count": 4}',
      'guard.system_sample = lambda: dict(SAMPLE)',
      'guard.execution_hold = lambda: False',
      'OrigBroker = guard.ModuleSlotBroker',
      'class SpyBroker(OrigBroker):',
      '    def close(self):',
      `        Path(${JSON.stringify(brokerReport)}).write_text(json.dumps({`,
      '            "peak_active": self.peak_active,',
      '            "total_grants": self.total_grants,',
      '            "fault_reason": self.fault(),',
      '        }))',
      '        super().close()',
      'guard.ModuleSlotBroker = SpyBroker',
      'args = SimpleNamespace(',
      '    kind="test", exclusive=True, max_seconds=60, sample_seconds=2,',
      '    calibration_envelope=None,',
      `    command=["node", "--test", "--test-concurrency=3", ${runners.map((r) => JSON.stringify(r)).join(', ')}],`,
      ')',
      `raise SystemExit(guard.run_job(args, Path(${JSON.stringify(guardState)})))`,
      '',
    ].join('\n'));

    const driverEnv = fixtureEnv(fixture, {
      MEMVANE_MODULE_CONCURRENCY: '3',
      MEMVANE_TEST_PART: '',
      QMD_DEVELOPMENT_GUARD_NONCE: '',
    });
    delete driverEnv.NODE_TEST_CONTEXT;
    delete driverEnv.NODE_TEST_WORKER_ID;
    const res = spawnSync('python3', ['-B', driver], {
      cwd: root,
      encoding: 'utf8',
      timeout: 60000,
      env: driverEnv,
    });
    assert.equal(res.status, 0, `${res.stdout}\n${res.stderr}`);
    const state = JSON.parse(readFileSync(join(guardState, 'active.json'), 'utf8'));
    assert.equal(state.status, 'passed');
    assert.equal(state.settled, true);
    assert.equal(state.moduleSlotBudget, 3);
    const stats = JSON.parse(readFileSync(brokerReport, 'utf8'));
    assert.ok(stats.peak_active >= 1 && stats.peak_active <= 3, JSON.stringify(stats));
    assert.equal(stats.total_grants, 6);
    assert.equal(stats.fault_reason, null);
  } finally {
    removeTemp(fixture.home);
  }
});

test('runModule cleanup order: open stdio (missing/late PID), guard convergence, confirmed leftover reap, and syscall errors', async () => {
  const fixture = fixtureHome('mvo');
  const savedResults = process.env.MEMVANE_TEST_RESULTS;
  const extraPids = [];
  const extraHomes = [];
  const lockedDirs = [];
  try {
    const root = join(fixture.home, 'tree');
    const tier = join(root, 'memvane', 'cleanupdom', 'tests', 'unit');
    const barrier = join(fixture.home, 'barrier');
    mkdirSync(tier, { recursive: true });
    mkdirSync(barrier, { recursive: true });
    for (const dir of ['memvane', 'memvane/cleanupdom', 'memvane/cleanupdom/tests', 'memvane/cleanupdom/tests/unit']) {
      writeFileSync(join(root, dir, '__init__.py'), '');
    }

    const capture = (p) => p.then((value) => ({ ok: true, value }), (error) => ({ ok: false, error }));
    // 1. Exit-before-child holding stdout open with MISSING PID file -> fail, fault broker, HOME retained while alive.
    const missingPidFile = join(barrier, 'missing.pid');
    const missingHomeFile = join(barrier, 'missing.home');
    const missingMod = 'memvane/cleanupdom/tests/unit/test_fd_missing_pid.py';
    writeFileSync(join(root, missingMod), [
      'import os, pathlib, subprocess, sys, unittest',
      'class T(unittest.TestCase):',
      '    def test_fd_leak_missing_pid(self):',
      "        p = subprocess.Popen([sys.executable, '-B', '-c', 'import select; select.select([], [], [], 30)'],",
      '            stdin=subprocess.DEVNULL)',
      `        pathlib.Path(${JSON.stringify(missingPidFile)}).write_text(str(p.pid))`,
      `        pathlib.Path(${JSON.stringify(missingHomeFile)}).write_text(os.environ['HOME'])`,
      '',
    ].join('\n'));
    const sock1 = join(fixture.home, 'b1.sock');
    const broker1 = await startModuleSlotBroker(1, sock1);
    const res1 = join(fixture.home, 'r1.jsonl');
    process.env.MEMVANE_TEST_RESULTS = res1;
    try {
      const queued1 = capture(
        waitUntilAsync(() => broker1.stats().active === 1 || broker1.stats().faulted, { timeoutMs: 5000 })
          .then(() => acquireModuleSlot(sock1)),
      );
      await assert.rejects(
        () => runModule(missingMod, {
          root, timeoutMs: 60000, label: 'fd missing pid', slotSocketPath: sock1, drainGraceMs: 150,
        }),
        /descendant kept stdio open/,
      );
      const q1 = await queued1;
      assert.equal(q1.ok, false);
      assert.match(String(q1.error?.message), /broker faulted: slot_holder_fault:descendant_stdio_open/);
      const childPid = Number(readFileSync(missingPidFile, 'utf8').trim());
      const modHome = readFileSync(missingHomeFile, 'utf8').trim();
      extraPids.push(childPid);
      extraHomes.push(modHome);
      assert.equal(existsSync(modHome), true, 'HOME must not be removed while unverified descendant is alive');
      assert.equal(broker1.stats().faulted, true);
      assert.equal(broker1.stats().faultReason, 'slot_holder_fault:descendant_stdio_open');
      const rows1 = readFileSync(res1, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
      assert.deepEqual(rows1.map((r) => r.status), ['fail']);
    } finally {
      await broker1.close();
    }

    // 2. Exit-before-child holding stdout open with LATE PID file -> fail, fault broker, never pass.
    const latePidFile = join(barrier, 'late.pid');
    const lateHomeFile = join(barrier, 'late.home');
    const lateMod = 'memvane/cleanupdom/tests/unit/test_fd_late_pid.py';
    writeFileSync(join(root, lateMod), [
      'import os, pathlib, subprocess, sys, unittest',
      'class T(unittest.TestCase):',
      '    def test_fd_leak_late_pid(self):',
      "        home = os.environ['HOME']",
      "        code = 'import os, pathlib, select, sys; select.select([], [], [], 0.35); pathlib.Path(sys.argv[1], \"late.pid\").write_text(str(os.getpid())); select.select([], [], [], 30)'",
      "        p = subprocess.Popen([sys.executable, '-B', '-c', code, home],",
      '            stdin=subprocess.DEVNULL)',
      `        pathlib.Path(${JSON.stringify(latePidFile)}).write_text(str(p.pid))`,
      `        pathlib.Path(${JSON.stringify(lateHomeFile)}).write_text(home)`,
      '',
    ].join('\n'));
    const sock2 = join(fixture.home, 'b2.sock');
    const broker2 = await startModuleSlotBroker(1, sock2);
    const res2 = join(fixture.home, 'r2.jsonl');
    process.env.MEMVANE_TEST_RESULTS = res2;
    try {
      await assert.rejects(
        () => runModule(lateMod, {
          root, timeoutMs: 60000, label: 'fd late pid', slotSocketPath: sock2, drainGraceMs: 120,
        }),
        /descendant kept stdio open/,
      );
      const childPid = Number(readFileSync(latePidFile, 'utf8').trim());
      const modHome = readFileSync(lateHomeFile, 'utf8').trim();
      extraPids.push(childPid);
      extraHomes.push(modHome);
      assert.equal(existsSync(modHome), true);
      assert.equal(broker2.stats().faulted, true);
      assert.equal(broker2.stats().faultReason, 'slot_holder_fault:descendant_stdio_open');
      const rows2 = readFileSync(res2, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
      assert.deepEqual(rows2.map((r) => r.status), ['fail']);
    } finally {
      await broker2.close();
    }

    // 3. Confirmed leftover with PID file (DEVNULL stdio): SIGKILL + wait-for-exit BEFORE HOME delete + clean release.
    const cleanLeakPidFile = join(barrier, 'clean_leak.pid');
    const cleanLeakHomeFile = join(barrier, 'clean_leak.home');
    const cleanLeakMod = 'memvane/cleanupdom/tests/unit/test_confirmed_leftover.py';
    writeFileSync(join(root, cleanLeakMod), [
      'import os, pathlib, subprocess, sys, unittest',
      'class T(unittest.TestCase):',
      '    def test_confirmed_leftover(self):',
      "        p = subprocess.Popen([sys.executable, '-B', '-c', 'import select; select.select([], [], [], 30)', os.environ['HOME']],",
      '            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)',
      "        pathlib.Path(os.environ['HOME'], 'leaked.pid').write_text(str(p.pid))",
      `        pathlib.Path(${JSON.stringify(cleanLeakPidFile)}).write_text(str(p.pid))`,
      `        pathlib.Path(${JSON.stringify(cleanLeakHomeFile)}).write_text(os.environ['HOME'])`,
      '',
    ].join('\n'));
    const sock3 = join(fixture.home, 'b3.sock');
    const broker3 = await startModuleSlotBroker(1, sock3);
    const res3 = join(fixture.home, 'r3.jsonl');
    process.env.MEMVANE_TEST_RESULTS = res3;
    try {
      await assert.rejects(
        () => runModule(cleanLeakMod, { root, timeoutMs: 60000, label: 'confirmed leftover', slotSocketPath: sock3 }),
        /processes left running under the fixture HOME/,
      );
      const leakedPid = Number(readFileSync(cleanLeakPidFile, 'utf8').trim());
      extraPids.push(leakedPid);
      const modHome = readFileSync(cleanLeakHomeFile, 'utf8').trim();
      let stillAlive = true;
      try { process.kill(leakedPid, 0); } catch (err) { stillAlive = err.code !== 'ESRCH'; }
      assert.equal(stillAlive, false, 'confirmed leftover must be verified dead before runModule settles');
      assert.equal(existsSync(modHome), false, 'HOME should be removed once confirmed leftover is dead');
      assert.equal(broker3.stats().faulted, false);
      assert.equal(broker3.stats().active, 0);
      const nextSlot = await acquireModuleSlot(sock3);
      await nextSlot.release();
      const rows3 = readFileSync(res3, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
      assert.deepEqual(rows3.map((r) => r.status), ['fail']);
    } finally {
      await broker3.close();
    }

    // 4. HOME removal syscall failure & leftover scan syscall failure: never record pass, fault broker, wake waiter.
    if (process.getuid?.() !== 0) {
      const lockedHomeFile = join(barrier, 'locked.home');
      const lockedMod = 'memvane/cleanupdom/tests/unit/test_locked_home.py';
      writeFileSync(join(root, lockedMod), [
        'import os, pathlib, unittest',
        'class T(unittest.TestCase):',
        '    def test_locked_home(self):',
        "        d = pathlib.Path(os.environ['HOME'], 'locked')",
        '        d.mkdir()',
        "        (d / 'keep.txt').write_text('x')",
        '        os.chmod(d, 0o500)',
        `        pathlib.Path(${JSON.stringify(lockedHomeFile)}).write_text(os.environ['HOME'])`,
        '',
      ].join('\n'));
      const sock4 = join(fixture.home, 'b4.sock');
      const broker4 = await startModuleSlotBroker(1, sock4);
      const res4 = join(fixture.home, 'r4.jsonl');
      process.env.MEMVANE_TEST_RESULTS = res4;
      try {
        const queued4 = capture(
          waitUntilAsync(() => broker4.stats().active === 1 || broker4.stats().faulted, { timeoutMs: 5000 })
            .then(() => acquireModuleSlot(sock4)),
        );
        await assert.rejects(
          () => runModule(lockedMod, { root, timeoutMs: 60000, label: 'locked home', slotSocketPath: sock4 }),
          /fixture HOME cleanup failed/,
        );
        const q4 = await queued4;
        assert.equal(q4.ok, false);
        assert.match(String(q4.error?.message), /broker faulted: slot_holder_fault:home_cleanup_failed/);
        const modHome = readFileSync(lockedHomeFile, 'utf8').trim();
        lockedDirs.push(join(modHome, 'locked'));
        extraHomes.push(modHome);
        assert.equal(broker4.stats().faulted, true);
        assert.equal(broker4.stats().faultReason, 'slot_holder_fault:home_cleanup_failed');
        const rows4 = readFileSync(res4, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
        assert.deepEqual(rows4.map((r) => r.status), ['fail']);
      } finally {
        await broker4.close();
      }

      const unreadableHomeFile = join(barrier, 'unreadable.home');
      const unreadableMod = 'memvane/cleanupdom/tests/unit/test_unreadable_dir.py';
      writeFileSync(join(root, unreadableMod), [
        'import os, pathlib, unittest',
        'class T(unittest.TestCase):',
        '    def test_unreadable_dir(self):',
        "        d = pathlib.Path(os.environ['HOME'], 'unreadable')",
        '        d.mkdir()',
        '        os.chmod(d, 0o000)',
        `        pathlib.Path(${JSON.stringify(unreadableHomeFile)}).write_text(os.environ['HOME'])`,
        '',
      ].join('\n'));
      const sock5 = join(fixture.home, 'b5.sock');
      const broker5 = await startModuleSlotBroker(1, sock5);
      const res5 = join(fixture.home, 'r5.jsonl');
      process.env.MEMVANE_TEST_RESULTS = res5;
      try {
        await assert.rejects(
          () => runModule(unreadableMod, { root, timeoutMs: 60000, label: 'unreadable dir', slotSocketPath: sock5 }),
          /leftover process check failed/,
        );
        const modHome = readFileSync(unreadableHomeFile, 'utf8').trim();
        lockedDirs.push(join(modHome, 'unreadable'));
        extraHomes.push(modHome);
        assert.equal(broker5.stats().faulted, true);
        assert.equal(broker5.stats().faultReason, 'slot_holder_fault:leftover_scan_failed');
        const rows5 = readFileSync(res5, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
        assert.deepEqual(rows5.map((r) => r.status), ['fail']);
      } finally {
        await broker5.close();
      }
    }

    // 5. Guard convergence on exit-before-child open stdio: guard stops & OwnedTree cleans up untracked descendant.
    const guardState = join(fixture.home, 'guard-fd-state');
    mkdirSync(guardState, { mode: 0o700, recursive: true });
    const gDescPidFile = join(barrier, 'g_desc.pid');
    const gQueuedMarker = join(barrier, 'g_queued.started');
    const runnerUrl = pathToFileURL(join(ROOT, 'tests', 'support', 'runner.mjs')).href;
    for (const dom of ['gfd1', 'gfd2']) {
      const dTier = join(root, 'memvane', dom, 'tests', 'unit');
      mkdirSync(dTier, { recursive: true });
      for (const dir of ['memvane', `memvane/${dom}`, `memvane/${dom}/tests`, `memvane/${dom}/tests/unit`]) {
        writeFileSync(join(root, dir, '__init__.py'), '');
      }
      writeFileSync(join(root, 'memvane', dom, 'tests', 'run.test.mjs'), [
        `import { runDomain } from ${JSON.stringify(runnerUrl)};`,
        `runDomain({ domain: ${JSON.stringify(dom)}, tiers: ['unit'], root: ${JSON.stringify(root)} });`,
        '',
      ].join('\n'));
    }
    writeFileSync(join(root, 'memvane', 'gfd1', 'tests', 'unit', 'test_a_leak.py'), [
      'import pathlib, subprocess, sys, unittest',
      'class T(unittest.TestCase):',
      '    def test_open_stdio(self):',
      "        p = subprocess.Popen([sys.executable, '-B', '-c', 'import select; select.select([], [], [], 30)'],",
      '            stdin=subprocess.DEVNULL)',
      `        pathlib.Path(${JSON.stringify(gDescPidFile)}).write_text(str(p.pid))`,
      '',
    ].join('\n'));
    writeFileSync(join(root, 'memvane', 'gfd2', 'tests', 'unit', 'test_b_sleep.py'), [
      'import select, unittest',
      'class T(unittest.TestCase):',
      '    def test_sleep(self):',
      '        select.select([], [], [], 30)',
      '',
    ].join('\n'));
    writeFileSync(join(root, 'memvane', 'gfd2', 'tests', 'unit', 'test_c_queued.py'), [
      'import pathlib, unittest',
      'class T(unittest.TestCase):',
      '    def test_queued(self):',
      `        pathlib.Path(${JSON.stringify(gQueuedMarker)}).write_text('started')`,
      '',
    ].join('\n'));
    const gDriver = join(fixture.home, 'gfd_driver.py');
    writeFileSync(gDriver, [
      'import sys',
      'from pathlib import Path',
      'from types import SimpleNamespace',
      `sys.path.insert(0, ${JSON.stringify(ROOT)})`,
      'from scripts import development_guard as guard',
      'SAMPLE = {"total_bytes": 16 * 1024**3, "available_percent": 70.0, "pressure": "normal",',
      '          "swap_bytes": 0, "load_per_cpu": 0.1, "cpu_count": 4}',
      'guard.system_sample = lambda: dict(SAMPLE)',
      'guard.execution_hold = lambda: False',
      'args = SimpleNamespace(',
      '    kind="test", exclusive=True, max_seconds=60, sample_seconds=2,',
      '    calibration_envelope=None,',
      `    command=["node", "--test", "--test-concurrency=2", ${JSON.stringify(join(root, 'memvane', 'gfd1', 'tests', 'run.test.mjs'))}, ${JSON.stringify(join(root, 'memvane', 'gfd2', 'tests', 'run.test.mjs'))}],`,
      ')',
      `raise SystemExit(guard.run_job(args, Path(${JSON.stringify(guardState)})))`,
      '',
    ].join('\n'));
    const gEnv = fixtureEnv(fixture, {
      MEMVANE_MODULE_CONCURRENCY: '2',
      MEMVANE_TEST_PART: '',
      QMD_DEVELOPMENT_GUARD_NONCE: '',
    });
    delete gEnv.NODE_TEST_CONTEXT;
    delete gEnv.NODE_TEST_WORKER_ID;
    const gRes = spawnSync('python3', ['-B', gDriver], {
      cwd: root,
      encoding: 'utf8',
      timeout: 60000,
      env: gEnv,
    });
    assert.equal(gRes.status, 75, `${gRes.stdout}\n${gRes.stderr}`);
    const gState = JSON.parse(readFileSync(join(guardState, 'active.json'), 'utf8'));
    assert.equal(gState.status, 'stopped');
    assert.equal(gState.reason, 'slot_holder_fault:descendant_stdio_open');
    assert.equal(gState.settled, true);
    const gDescPid = Number(readFileSync(gDescPidFile, 'utf8').trim());
    extraPids.push(gDescPid);
    let descAlive = true;
    try { process.kill(gDescPid, 0); } catch (err) { descAlive = err.code !== 'ESRCH'; }
    assert.equal(descAlive, false, 'untracked pipe-holding descendant must be cleaned up by guard OwnedTree');
  } finally {
    if (savedResults === undefined) delete process.env.MEMVANE_TEST_RESULTS;
    else process.env.MEMVANE_TEST_RESULTS = savedResults;
    for (const pid of extraPids) {
      try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
    }
    for (const dir of lockedDirs) {
      try { chmodSync(dir, 0o700); } catch { /* already gone */ }
    }
    for (const dir of extraHomes) {
      try { removeTemp(dir); } catch { /* already gone */ }
    }
    removeTemp(fixture.home);
  }
});

test('async runModule and runDomain run concurrently with isolated HOMEs, timeout and leftover cleanup', async () => {
  const fixture = fixtureHome('mvc');
  const saved = process.env.MEMVANE_TEST_RESULTS;
  try {
    const root = join(fixture.home, 'tree');
    const tier = join(root, 'memvane', 'fakedom', 'tests', 'unit');
    const barrier = join(fixture.home, 'barrier');
    mkdirSync(tier, { recursive: true });
    mkdirSync(barrier, { recursive: true });
    for (const dir of ['memvane', 'memvane/fakedom', 'memvane/fakedom/tests', 'memvane/fakedom/tests/unit']) {
      writeFileSync(join(root, dir, '__init__.py'), '');
    }
    const barrierModule = (mine, peer) => [
      'import json, os, pathlib, select, time, unittest',
      `BARRIER = pathlib.Path(${JSON.stringify(barrier)})`,
      'class T(unittest.TestCase):',
      '    def test_concurrent(self):',
      `        (BARRIER / '${mine}.json').write_text(json.dumps({`,
      "            'home': os.environ['HOME'],",
      "            'runtime': os.environ['MEMVANE_TEST_RUNTIME_ROOT'],",
      '        }))',
      `        (BARRIER / '${mine}.ready').write_text('ok')`,
      '        deadline = time.monotonic() + 10.0',
      `        while not (BARRIER / '${peer}.ready').exists() and time.monotonic() < deadline:`,
      '            select.select([], [], [], 0.02)',
      `        self.assertTrue((BARRIER / '${peer}.ready').exists(), 'peer module did not run concurrently')`,
      '',
    ].join('\n');
    writeFileSync(join(tier, 'test_a.py'), barrierModule('a', 'b'));
    writeFileSync(join(tier, 'test_b.py'), barrierModule('b', 'a'));
    const runnerUrl = pathToFileURL(join(ROOT, 'tests', 'support', 'runner.mjs')).href;
    const domainRunner = join(root, 'memvane', 'fakedom', 'tests', 'run.test.mjs');
    writeFileSync(domainRunner, [
      `import { runDomain } from ${JSON.stringify(runnerUrl)};`,
      `runDomain({ domain: 'fakedom', tiers: ['unit'], root: ${JSON.stringify(root)} });`,
      '',
    ].join('\n'));
    const results = join(fixture.home, 'domain-results.jsonl');
    const childEnv = fixtureEnv(fixture, {
      MEMVANE_MODULE_CONCURRENCY: '2',
      MEMVANE_TEST_CONCURRENCY_APPLIED: '1',
      MEMVANE_TEST_PART: '',
      QMD_DEVELOPMENT_GUARD_NONCE: '',
      MEMVANE_TEST_RESULTS: results,
    });
    delete childEnv.NODE_TEST_CONTEXT;
    delete childEnv.NODE_TEST_WORKER_ID;
    const child = spawnSync('node', ['--test', '--test-concurrency=1', domainRunner], {
      cwd: root,
      encoding: 'utf8',
      timeout: 60000,
      env: childEnv,
    });
    assert.equal(child.status, 0, `${child.stdout}\n${child.stderr}`);
    assert.match(`${child.stdout}\n${child.stderr}`, /module concurrency 2/);
    const infoA = JSON.parse(readFileSync(join(barrier, 'a.json'), 'utf8'));
    const infoB = JSON.parse(readFileSync(join(barrier, 'b.json'), 'utf8'));
    assert.notEqual(infoA.home, infoB.home);
    assert.notEqual(infoA.runtime, infoB.runtime);
    assert.equal(existsSync(infoA.home), false);
    assert.equal(existsSync(infoB.home), false);
    const domainRows = readFileSync(results, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
    assert.equal(domainRows.length, 2);
    assert.deepEqual(domainRows.map((row) => row.status), ['pass', 'pass']);

    // Timeout rejects with the limit diagnostic and records a fail row.
    const hangFile = 'memvane/fakedom/tests/unit/test_hang.py';
    writeFileSync(join(root, hangFile), [
      'import select, unittest',
      'class T(unittest.TestCase):',
      '    def test_hang(self):',
      '        select.select([], [], [], 30)',
      '',
    ].join('\n'));
    const directResults = join(fixture.home, 'direct-results.jsonl');
    process.env.MEMVANE_TEST_RESULTS = directResults;
    await assert.rejects(
      () => runModule(hangFile, { root, timeoutMs: 500, label: 'fakedom hang' }),
      /fakedom hang ran past its \d+ s limit/,
    );

    // A process left running under the fixture HOME fails the module and is SIGKILLed.
    const leakPidPath = join(barrier, 'leaked.pid');
    const leakFile = 'memvane/fakedom/tests/unit/test_leak.py';
    writeFileSync(join(root, leakFile), [
      'import os, pathlib, subprocess, sys, unittest',
      'class T(unittest.TestCase):',
      '    def test_leak(self):',
      "        p = subprocess.Popen([sys.executable, '-B', '-c',",
      "            'import select; select.select([], [], [], 30)', os.environ['HOME']],",
      '            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,',
      '            start_new_session=True)',
      "        pathlib.Path(os.environ['HOME'], 'leaked.pid').write_text(str(p.pid))",
      `        pathlib.Path(${JSON.stringify(leakPidPath)}).write_text(str(p.pid))`,
      '',
    ].join('\n'));
    let leakedPid = null;
    try {
      await assert.rejects(
        () => runModule(leakFile, { root, timeoutMs: 60000, label: 'fakedom leak' }),
        /processes left running under the fixture HOME/,
      );
      leakedPid = Number(readFileSync(leakPidPath, 'utf8').trim());
      await waitUntilAsync(() => {
        try {
          process.kill(leakedPid, 0);
          return false;
        } catch (err) {
          return err.code === 'ESRCH';
        }
      }, { timeoutMs: 5000 });
    } finally {
      if (leakedPid) {
        try { process.kill(leakedPid, 'SIGKILL'); } catch { /* already gone */ }
      }
    }
    const directRows = readFileSync(directResults, 'utf8').trim().split('\n').map((line) => JSON.parse(line));
    assert.deepEqual(directRows.map((row) => [row.module, row.status]), [
      [hangFile, 'fail'],
      [leakFile, 'fail'],
    ]);
  } finally {
    if (saved === undefined) delete process.env.MEMVANE_TEST_RESULTS;
    else process.env.MEMVANE_TEST_RESULTS = saved;
    removeTemp(fixture.home);
  }
});

test('test_durations.py writes the median of passing rows per module', () => {
  const fixture = fixtureHome('mvu');
  try {
    const rows = [['a/test_a.py', 'pass', 2], ['a/test_a.py', 'pass', 10], ['a/test_a.py', 'pass', 4],
      ['a/test_a.py', 'fail', 900], ['a/test_b.py', 'fail', 1], ['a/test_c.py', 'pass', 0.26]];
    const first = join(fixture.home, 'one.jsonl');
    const second = join(fixture.home, 'two.jsonl');
    const line = ([module, status, seconds]) => JSON.stringify({ module, status, seconds, commit: null });
    writeFileSync(first, `${rows.slice(0, 3).map(line).join('\n')}\nnot json\n`);
    writeFileSync(second, `${rows.slice(3).map(line).join('\n')}\n`);
    const out = join(fixture.home, 'durations.json');
    const r = spawnSync('python3', ['-B', join(ROOT, 'scripts', 'test_durations.py'), first, second, '--out', out],
      { encoding: 'utf8', timeout: 60000, env: fixtureEnv(fixture) });
    assert.equal(r.status, 0, r.stderr);
    assert.deepEqual(JSON.parse(readFileSync(out, 'utf8')), { 'a/test_a.py': 4, 'a/test_c.py': 0.3 });
    assert.deepEqual(recordedDurations(out), { 'a/test_a.py': 4, 'a/test_c.py': 0.3 });
    writeFileSync(first, '');
    const none = spawnSync('python3', ['-B', join(ROOT, 'scripts', 'test_durations.py'), first, '--out', out],
      { encoding: 'utf8', timeout: 60000, env: fixtureEnv(fixture) });
    assert.equal(none.status, 1);
  } finally {
    removeTemp(fixture.home);
  }
});

test('the load scale is the median start time over the reference, kept in 1.0 to 4.0', () => {
  const ms = REFERENCE_START_MS;
  assert.equal(scaleOf([ms, ms, ms, ms, ms]), 1);
  assert.equal(scaleOf([ms * 0.5, ms * 0.5, ms * 0.5]), 1);
  // The median, not the mean: two slow starts out of five do not move it.
  assert.equal(scaleOf([ms, ms * 9, ms, ms * 9, ms]), 1);
  assert.equal(scaleOf([ms * 2, ms * 2.5, ms * 3]), 2.5);
  assert.equal(scaleOf([ms * 40, ms * 40, ms * 40]), 4);
  assert.equal(scaleOf([]), 1);
  assert.deepEqual(['2.5', '0.1', '99', 'x', ''].map(clampScale), [2.5, 1, 4, 1, 1]);
  // A value already in the environment is kept, and every fixture child receives the run's value.
  assert.equal(timeScale({ [TIME_SCALE_ENV]: '3' }), 3);
  const value = Number(fixtureEnv({ home: '/tmp/x', runtime: '/tmp/x/runtime' })[TIME_SCALE_ENV]);
  assert.ok(value >= 1 && value <= 4, String(value));
  assert.equal(value, timeScale());
});

test('test_flaky_report.py lists a module whose result changed within one commit', () => {
  const fixture = fixtureHome('mvf');
  try {
    const rows = [['a/test_a.py', 'pass', 'c1'], ['a/test_a.py', 'fail', 'c1'], ['a/test_a.py', 'pass', 'c1'],
      ['a/test_b.py', 'fail', 'c1'], ['a/test_b.py', 'pass', 'c2'], ['a/test_c.py', 'fail', null]];
    const file = join(fixture.home, 'results.jsonl');
    writeFileSync(file, `${rows.map(([module, status, commit]) =>
      JSON.stringify({ module, status, seconds: 1, commit })).join('\n')}\nnot json\n`);
    const r = spawnSync('python3', ['-B', join(ROOT, 'scripts', 'test_flaky_report.py'), file],
      { encoding: 'utf8', timeout: 60000, env: fixtureEnv(fixture) });
    assert.equal(r.status, 0, r.stderr);
    assert.deepEqual(JSON.parse(r.stdout), { rows: 6, rowsWithoutCommit: 1, moduleCommits: 3,
      changed: [{ module: 'a/test_a.py', commit: 'c1', pass: 2, fail: 1 }] });
    assert.deepEqual(readFileSync(file, 'utf8').split('\n').length, 8);
  } finally {
    removeTemp(fixture.home);
  }
});

