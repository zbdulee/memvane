// One node test per Python test module of a domain, each in its own fixture HOME.
//
//   memvane/<domain>/tests/run.test.mjs:
//     import { runDomain } from '../../../tests/support/runner.mjs';
//     runDomain({ domain: 'store' });
//
// Every `test_*.py` under memvane/<domain>/tests/<tier> runs as
// `python3 -B -m unittest <dotted module> -v` with a new realpath'd
// HOME/TMPDIR, its 0700 test runtime root (MEMVANE_TEST_RUNTIME_ROOT),
// QMD_SETUP_GUARD_FIXTURE=1, PYTHONDONTWRITEBYTECODE=1 and QMD_REAL_MODEL_TESTS
// empty, so a failure names its module. A child killed by a signal reports it.
// Afterwards no process named by a pid file under the HOME may still run (it is
// killed and the module fails); the HOME is removed.
//
// A module's timeout is three times its recorded duration
// (tests/support/durations.json, written by scripts/test_durations.py), at
// least 60 s; 180 s without a record; all times the run's load scale
// (timing.mjs). With MEMVANE_TEST_RESULTS set, each
// module appends one JSON line {module, status, seconds, commit, scale} to that file.
// With MEMVANE_TEST_PART=<k>/<n> only the modules of that part run (parts.mjs).
// With MEMVANE_MODULE_CONCURRENCY (default 1, max 3) a domain runner runs up to
// that many Python modules concurrently within its describe block. When the
// guard provides a shared slot broker (MEMVANE_MODULE_SLOT_SOCKET /
// MEMVANE_MODULE_SLOT_BUDGET), every module acquires one of the budget slots
// (<= 3) across all runner files so a long domain runner can claim idle slots
// without exceeding the total budget; without a broker, applied file * module
// stays <= 3. Model tests, shared focused runs, resource-reduced runs and the
// last part (part 5) stay serial.
import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { appendFileSync, chmodSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import { createConnection, createServer } from 'node:net';
import { dirname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { DEFAULT_SECONDS, parsePart, partFilter } from './parts.mjs';
import { fixtureEnv, fixtureHome, removeTemp } from './temp.mjs';
import { timeScale } from './timing.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');

function pidFiles(dir, found = []) {
  let entries;
  try {
    entries = readdirSync(dir, { withFileTypes: true });
  } catch {
    return found;
  }
  for (const entry of entries) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) pidFiles(path, found);
    else if (entry.isFile() && /\.pid(\.json)?$/.test(entry.name)) found.push(path);
  }
  return found;
}

function recordedPid(path) {
  try {
    const raw = readFileSync(path, 'utf8').trim();
    const value = raw.startsWith('{') ? JSON.parse(raw).pid : Number(raw);
    return Number.isInteger(value) && value > 1 ? value : null;
  } catch {
    return null;
  }
}

function commandOf(pid) {
  const r = spawnSync('ps', ['-p', String(pid), '-o', 'command='], { encoding: 'utf8' });
  return r.status === 0 ? r.stdout.trim() : null;
}

/** Live processes a pid file under `home` names whose command line mentions `home` (pid reuse is ignored). */
export function leftoverProcesses(home) {
  const alive = [];
  for (const file of pidFiles(home)) {
    const pid = recordedPid(file);
    if (pid === null || pid === process.pid) continue;
    const command = commandOf(pid);
    if (command && command.includes(home)) alive.push({ pid, file, command });
  }
  return alive;
}

export const MODULE_TIMEOUT_FLOOR_SECONDS = 60;
export const MODULE_TIMEOUT_UNMEASURED_SECONDS = 180;
export const MODULE_TIMEOUT_FACTOR = 3;
export const MAX_MODULE_CONCURRENCY = 3;
export const MAX_TOTAL_CONCURRENCY = 3;
export const MODULE_CONCURRENCY_ENV = 'MEMVANE_MODULE_CONCURRENCY';
export const APPLIED_FILE_CONCURRENCY_ENV = 'MEMVANE_TEST_CONCURRENCY_APPLIED';
export const MODULE_SLOT_SOCKET_ENV = 'MEMVANE_MODULE_SLOT_SOCKET';
export const MODULE_SLOT_BUDGET_ENV = 'MEMVANE_MODULE_SLOT_BUDGET';

const STDERR_TAIL_LIMIT = 65536;
const TIMEOUT_KILL_GRACE_MS = 2000;
const EXIT_DRAIN_GRACE_MS = 500;

function parsePositiveInt(raw) {
  if (raw === undefined || raw === null) return null;
  const text = String(raw).trim();
  if (!/^\d+$/.test(text)) return null;
  const value = Number(text);
  return Number.isSafeInteger(value) && value >= 1 ? value : null;
}

function argvConcurrency(execArgv) {
  if (!Array.isArray(execArgv)) return null;
  let found = null;
  for (let i = 0; i < execArgv.length; i += 1) {
    const arg = execArgv[i];
    if (arg.startsWith('--test-concurrency=')) {
      found = parsePositiveInt(arg.slice('--test-concurrency='.length));
    } else if (arg === '--test-concurrency' && i + 1 < execArgv.length) {
      found = parsePositiveInt(execArgv[i + 1]);
      i += 1;
    }
  }
  return found;
}

/** Applied file-level test concurrency for this process (guard env, CLI flag, or requested env; default 1). */
export function appliedFileConcurrency(env = process.env, execArgv = process.execArgv) {
  const fromGuard = parsePositiveInt(env?.[APPLIED_FILE_CONCURRENCY_ENV]);
  if (fromGuard !== null) return fromGuard;
  const fromArgv = argvConcurrency(execArgv);
  if (fromArgv !== null) return fromArgv;
  return parsePositiveInt(env?.MEMVANE_TEST_CONCURRENCY) ?? 1;
}

function isSerialOnlyEnv(env) {
  if (env?.QMD_DEVELOPMENT_GUARD_NONCE
      || (env?.QMD_REAL_MODEL_TESTS && String(env.QMD_REAL_MODEL_TESTS).trim() !== '')
      || (env?.MEMVANE_SCALE_TESTS && String(env.MEMVANE_SCALE_TESTS).trim() !== '')) {
    return true;
  }
  const part = parsePart(env?.MEMVANE_TEST_PART);
  return Boolean(part && part.index === part.count);
}

/** Shared slot broker socket path when enabled and allowed, else null. */
export function activeSlotSocket(env = process.env) {
  if (isSerialOnlyEnv(env)) return null;
  const raw = env?.[MODULE_SLOT_SOCKET_ENV];
  if (typeof raw !== 'string' || !raw.trim()) return null;
  const budget = parsePositiveInt(env?.[MODULE_SLOT_BUDGET_ENV]);
  return budget === null ? null : raw.trim();
}

/** Effective Python module concurrency for one runner file: default 1, max 3. */
export function moduleConcurrency(env = process.env, execArgv = process.execArgv) {
  const parsed = parsePositiveInt(env?.[MODULE_CONCURRENCY_ENV]);
  const requested = parsed === null ? 1 : Math.min(MAX_MODULE_CONCURRENCY, parsed);
  if (requested <= 1) return 1;
  // Real model tests and the last full-suite part (part 5) always stay serial.
  if (isSerialOnlyEnv(env)) return 1;
  if (activeSlotSocket(env) !== null) {
    const budget = Math.min(MAX_TOTAL_CONCURRENCY, parsePositiveInt(env?.[MODULE_SLOT_BUDGET_ENV]));
    return Math.min(requested, budget);
  }
  const files = appliedFileConcurrency(env, execArgv);
  const limit = Math.max(1, Math.floor(MAX_TOTAL_CONCURRENCY / files));
  return Math.min(requested, limit);
}

const ACTIVE_SLOTS = new Set();

function releaseAllSlots() {
  for (const sock of ACTIVE_SLOTS) {
    try { sock.destroy(); } catch { /* already closed */ }
  }
  ACTIVE_SLOTS.clear();
}

process.once('exit', releaseAllSlots);

/** Acquire one slot from the shared module-slot broker; resolves to `{ release }`. */
export function acquireModuleSlot(socketPath, { signal } = {}) {
  return new Promise((resolveSlot, rejectSlot) => {
    if (signal?.aborted) {
      rejectSlot(new Error('module slot acquisition aborted'));
      return;
    }
    let settled = false;
    let granted = false;
    let buffer = '';
    const socket = createConnection(socketPath);
    socket.setEncoding('utf8');
    ACTIVE_SLOTS.add(socket);

    const release = () => {
      ACTIVE_SLOTS.delete(socket);
      if (!socket.destroyed) socket.destroy();
    };

    const cleanupListeners = () => {
      if (signal) signal.removeEventListener('abort', onAbort);
    };

    const onAbort = () => {
      if (settled) return;
      settled = true;
      cleanupListeners();
      release();
      rejectSlot(new Error('module slot acquisition aborted'));
    };

    if (signal) signal.addEventListener('abort', onAbort, { once: true });

    socket.on('data', (chunk) => {
      if (granted) return;
      buffer += chunk;
      if (buffer.includes('GRANT\n')) {
        granted = true;
        settled = true;
        cleanupListeners();
        resolveSlot({ release });
      }
    });

    socket.once('error', (err) => {
      if (settled) return;
      settled = true;
      cleanupListeners();
      release();
      rejectSlot(err);
    });

    socket.once('close', () => {
      ACTIVE_SLOTS.delete(socket);
      if (settled) return;
      settled = true;
      cleanupListeners();
      rejectSlot(new Error('module slot broker closed before granting a slot'));
    });
  });
}

/** In-process AF_UNIX module-slot broker matching development_guard.py (for synthetic tests). */
export function startModuleSlotBroker(budget, socketPath) {
  const limit = Math.max(1, Math.min(MAX_TOTAL_CONCURRENCY, Number(budget) || 1));
  const holders = new Set();
  const waiters = [];
  let peakActive = 0;
  let totalGrants = 0;

  const grantWaiting = () => {
    while (holders.size < limit && waiters.length > 0) {
      const conn = waiters.shift();
      if (conn.destroyed) continue;
      holders.add(conn);
      totalGrants += 1;
      if (holders.size > peakActive) peakActive = holders.size;
      try {
        conn.write('GRANT\n');
      } catch {
        holders.delete(conn);
        conn.destroy();
      }
    }
  };

  const server = createServer((conn) => {
    const drop = () => {
      holders.delete(conn);
      const idx = waiters.indexOf(conn);
      if (idx >= 0) waiters.splice(idx, 1);
      grantWaiting();
    };
    conn.once('close', drop);
    conn.once('error', () => {
      if (!conn.destroyed) conn.destroy();
    });
    waiters.push(conn);
    grantWaiting();
  });

  return new Promise((resolveBroker, rejectBroker) => {
    server.once('error', rejectBroker);
    server.listen(socketPath, () => {
      try { chmodSync(socketPath, 0o600); } catch { /* ignore */ }
      resolveBroker({
        socketPath,
        budget: limit,
        stats: () => ({ active: holders.size, waiting: waiters.length, peakActive, totalGrants }),
        close: () => new Promise((done) => {
          for (const conn of [...holders, ...waiters]) {
            try { conn.destroy(); } catch { /* ignore */ }
          }
          holders.clear();
          waiters.length = 0;
          server.close(() => {
            try { rmSync(socketPath, { force: true }); } catch { /* ignore */ }
            done();
          });
        }),
      });
    });
  });
}

/** Timeout in ms of a module whose recorded duration is `seconds` (undefined: not recorded). */
export function moduleTimeoutMs(seconds, scale = 1) {
  const base = typeof seconds === 'number' && Number.isFinite(seconds) && seconds >= 0
    ? Math.max(MODULE_TIMEOUT_FLOOR_SECONDS, seconds * MODULE_TIMEOUT_FACTOR)
    : MODULE_TIMEOUT_UNMEASURED_SECONDS;
  return Math.round(base * 1000 * (scale >= 1 ? scale : 1));
}

/** Recorded module durations: `{ 'memvane/<domain>/tests/<tier>/test_x.py': seconds }`. */
export function recordedDurations(path = join(ROOT, 'tests', 'support', 'durations.json')) {
  try {
    const value = JSON.parse(readFileSync(path, 'utf8'));
    return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
  } catch {
    return {};
  }
}

/** Sorted `test_*.py` files under `dir` (recursive), as paths relative to `root`. */
export function testModules(dir, root = ROOT) {
  const found = [];
  const walk = (current) => {
    let entries;
    try {
      entries = readdirSync(current, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      const path = join(current, entry.name);
      if (entry.isDirectory()) walk(path);
      else if (entry.isFile() && /^test_.*\.py$/.test(entry.name)) found.push(relative(root, path));
    }
  };
  walk(dir);
  return found.sort();
}

/** The dotted unittest name of a module file: path separators become dots, `.py` is dropped. */
export function moduleName(file) {
  return file.replace(/\.py$/, '').split(/[\\/]/).join('.');
}

let checkout;

/** The commit a result row belongs to: MEMVANE_TEST_COMMIT (CI sets the pull request head), else this checkout's HEAD. */
export function resultCommit(env = process.env, root = ROOT) {
  if (env.MEMVANE_TEST_COMMIT) return env.MEMVANE_TEST_COMMIT;
  if (checkout === undefined) {
    const r = spawnSync('git', ['-C', root, 'rev-parse', 'HEAD'], { encoding: 'utf8', timeout: 10000 });
    checkout = r.status === 0 && /^[0-9a-f]{40}$/.test(r.stdout.trim()) ? r.stdout.trim() : null;
  }
  return checkout;
}

function record(module, status, seconds) {
  const target = process.env.MEMVANE_TEST_RESULTS;
  if (!target) return;
  try {
    appendFileSync(target, `${JSON.stringify({ module, status, seconds, commit: resultCommit(),
      scale: timeScale() })}\n`);
  } catch { /* a result record never fails a test */ }
}

function spawnModule(file, { root, timeoutMs, env, signal }) {
  return new Promise((resolveRun) => {
    let stderr = '';
    let timedOut = false;
    let aborted = false;
    let settled = false;
    let exited = false;
    let exitStatus = null;
    let exitSignal = null;
    let timeoutTimer = null;
    let killTimer = null;
    let drainTimer = null;

    const child = spawn('python3', ['-B', '-m', 'unittest', moduleName(file), '-v'], {
      cwd: root,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    const stopChild = () => {
      try { child.kill('SIGTERM'); } catch { /* already gone */ }
      if (!killTimer) {
        killTimer = setTimeout(() => {
          try { child.kill('SIGKILL'); } catch { /* already gone */ }
        }, TIMEOUT_KILL_GRACE_MS);
        killTimer.unref?.();
      }
    };

    const onAbort = () => {
      aborted = true;
      stopChild();
    };

    const finish = (result) => {
      if (settled) return;
      settled = true;
      if (signal) signal.removeEventListener('abort', onAbort);
      if (timeoutTimer) clearTimeout(timeoutTimer);
      if (killTimer) clearTimeout(killTimer);
      if (drainTimer) clearTimeout(drainTimer);
      resolveRun(result);
    };

    // Drain stdout so a noisy test never blocks on a full pipe buffer.
    child.stdout?.resume();
    child.stderr?.setEncoding('utf8');
    child.stderr?.on('data', (chunk) => {
      stderr += chunk;
      if (stderr.length > STDERR_TAIL_LIMIT) stderr = stderr.slice(-STDERR_TAIL_LIMIT);
    });

    if (signal) {
      if (signal.aborted) onAbort();
      else signal.addEventListener('abort', onAbort, { once: true });
    }

    if (typeof timeoutMs === 'number' && Number.isFinite(timeoutMs) && timeoutMs > 0) {
      timeoutTimer = setTimeout(() => {
        timedOut = true;
        stopChild();
      }, timeoutMs);
    }

    child.once('error', (error) => {
      finish({ status: null, signal: null, error, stderr, timedOut, aborted });
    });

    child.once('exit', (code, sig) => {
      exited = true;
      exitStatus = code;
      exitSignal = sig;
      // If a leaked descendant keeps stdio open after python3 exits, stop waiting
      // for pipe EOF so leftoverProcesses() can detect and SIGKILL it promptly.
      drainTimer = setTimeout(() => {
        child.stdout?.destroy();
        child.stderr?.destroy();
        finish({ status: exitStatus, signal: exitSignal, error: null, stderr, timedOut, aborted });
      }, EXIT_DRAIN_GRACE_MS);
      drainTimer.unref?.();
    });

    child.once('close', (code, sig) => {
      finish({
        status: exited ? exitStatus : code,
        signal: exited ? exitSignal : sig,
        error: null,
        stderr,
        timedOut,
        aborted,
      });
    });
  });
}

/** Run one module in a fixture HOME; rejects with an assertion error naming what failed. */
export async function runModule(file, { root = ROOT, timeoutMs, label = file, signal, slotSocketPath } = {}) {
  if (signal?.aborted) assert.fail(`${label} aborted before starting`);
  const slot = slotSocketPath ? await acquireModuleSlot(slotSocketPath, { signal }) : null;
  let fixture = null;
  let started = null;
  let status = 'fail';
  try {
    if (signal?.aborted) assert.fail(`${label} aborted before spawn`);
    fixture = fixtureHome('mvd');
    started = process.hrtime.bigint();
    const r = await spawnModule(file, { root, timeoutMs, env: fixtureEnv(fixture), signal });
    if (r.stderr) process.stderr.write(r.stderr.slice(-12000));
    const left = leftoverProcesses(fixture.home);
    for (const { pid } of left) {
      try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
    }
    if (r.aborted) assert.fail(`${label} aborted`);
    if (r.timedOut || (r.error && r.error.code === 'ETIMEDOUT')) {
      // Three times the recorded duration: a module that grew needs a new record.
      assert.fail(`${label} ran past its ${Math.round(timeoutMs / 1000)} s limit `
        + '(tests/support/durations.json; scripts/test_durations.py rewrites it from a run\'s module results)');
    }
    assert.ifError(r.error);
    assert.equal(r.signal, null, `${label} killed by ${r.signal}`);
    // Python 3.12+ exits 5 when a module holds no test yet (a skeleton).
    const empty = r.status === 5 && /\nNO TESTS RAN\b/.test(r.stderr);
    assert.ok(r.status === 0 || empty, `${label} exited ${r.status}`);
    if (!empty) assert.match(r.stderr, /\nOK\b/);
    assert.deepEqual(left, [], 'processes left running under the fixture HOME');
    status = 'pass';
  } finally {
    if (started !== null) record(file, status, Number(process.hrtime.bigint() - started) / 1e9);
    if (fixture !== null) removeTemp(fixture.home);
    slot?.release();
  }
}

export function runDomain({ domain, tiers = ['unit', 'integration'], root = ROOT }) {
  const durations = recordedDurations();
  const inPart = partFilter(process.env.MEMVANE_TEST_PART, durations, root);
  const concurrency = moduleConcurrency();
  const socketPath = activeSlotSocket();
  const weight = (file) => (typeof durations[file] === 'number' && Number.isFinite(durations[file]) && durations[file] >= 0
    ? durations[file] : DEFAULT_SECONDS);
  // Once per test file: the scale every wait and timeout of this run is multiplied by.
  process.stderr.write(
    `[tests] ${domain}: load scale ${timeScale()}, module concurrency ${concurrency}${socketPath ? ' (shared slots)' : ''}\n`,
  );
  describe(`${domain} python tests`, { concurrency }, () => {
    const selected = [];
    for (const tier of tiers) {
      const start = join('memvane', domain, 'tests', tier);
      const modules = testModules(join(root, start), root);
      if (modules.length === 0) {
        test(`${domain} ${tier} python tests`, { skip: 'tier absent' }, () => {});
        continue;
      }
      for (const file of modules.filter(inPart)) {
        selected.push({ tier, start, file });
      }
    }
    selected.sort((a, b) => weight(b.file) - weight(a.file) || (a.file < b.file ? -1 : 1));
    for (const { tier, start, file } of selected) {
      const label = `${domain} ${tier} python ${relative(start, file)}`;
      test(label, (t) => runModule(file, {
        root,
        timeoutMs: moduleTimeoutMs(durations[file], timeScale()),
        label,
        signal: t.signal,
        slotSocketPath: socketPath,
      }));
    }
  });
}
