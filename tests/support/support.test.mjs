// The shared fixtures in tests/support (test_support.py), in a fixture HOME.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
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

test('shared module slot broker bounds cross-runner concurrency, claims idle slots, and reclaims on cancel, timeout and SIGKILL', async () => {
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

    // Abort while waiting for a full broker does not leak waiters or slots.
    const hold1 = await acquireModuleSlot(sockPath);
    const hold2 = await acquireModuleSlot(sockPath);
    const waitAbort = new AbortController();
    const pendingWait = acquireModuleSlot(sockPath, { signal: waitAbort.signal });
    await waitUntilAsync(() => broker.stats().waiting === 1, { timeoutMs: 5000 });
    waitAbort.abort();
    await assert.rejects(() => pendingWait, /aborted/);
    await waitUntilAsync(() => broker.stats().waiting === 0, { timeoutMs: 5000 });
    hold1.release();
    hold2.release();
    await waitUntilAsync(() => broker.stats().active === 0, { timeoutMs: 5000 });

    // Timeout and abort inside runModule both release their shared slot.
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

    const runAbort = new AbortController();
    const running = runModule(hangFile, {
      root, timeoutMs: 60000, label: 'slot abort', signal: runAbort.signal, slotSocketPath: sockPath,
    });
    await waitUntilAsync(() => broker.stats().active === 1, { timeoutMs: 5000 });
    runAbort.abort();
    await assert.rejects(() => running, /slot abort aborted/);
    await waitUntilAsync(() => broker.stats().active === 0, { timeoutMs: 5000 });

    // SIGKILL of a process holding a slot releases it via kernel EOF to a waiting acquirer.
    const holder = spawn('node', ['-e',
      `import('node:net').then(({ createConnection }) => {`
      + `const s = createConnection(${JSON.stringify(sockPath)});`
      + `s.on('data', (d) => { if (String(d).includes('GRANT')) process.stdout.write('HELD\\n'); });`
      + `});`,
    ], { stdio: ['ignore', 'pipe', 'pipe'] });
    let heldOut = '';
    holder.stdout.on('data', (chunk) => { heldOut += chunk; });
    await waitUntilAsync(() => heldOut.includes('HELD'), { timeoutMs: 5000 });
    const other = await acquireModuleSlot(sockPath);
    const waitingAfterKill = acquireModuleSlot(sockPath);
    await waitUntilAsync(() => broker.stats().active === 2 && broker.stats().waiting === 1, { timeoutMs: 5000 });
    holder.kill('SIGKILL');
    const reclaimed = await waitingAfterKill;
    reclaimed.release();
    other.release();
    await waitUntilAsync(() => broker.stats().active === 0, { timeoutMs: 5000 });
  } finally {
    await broker.close();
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

