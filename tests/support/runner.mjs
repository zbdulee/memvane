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
// that many Python modules concurrently within its describe block, bounded so
// applied file concurrency * module concurrency <= 3 and kept serial for model
// tests, shared focused runs, resource-reduced runs and the last part (part 5).
import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { appendFileSync, readdirSync, readFileSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parsePart, partFilter } from './parts.mjs';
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

/** Effective Python module concurrency for one runner file: default 1, max 3, kept within file * module <= 3. */
export function moduleConcurrency(env = process.env, execArgv = process.execArgv) {
  const parsed = parsePositiveInt(env?.[MODULE_CONCURRENCY_ENV]);
  const requested = parsed === null ? 1 : Math.min(MAX_MODULE_CONCURRENCY, parsed);
  if (requested <= 1) return 1;
  // Real model tests and the last full-suite part (part 5) always stay serial.
  if (env?.QMD_DEVELOPMENT_GUARD_NONCE
      || (env?.QMD_REAL_MODEL_TESTS && String(env.QMD_REAL_MODEL_TESTS).trim() !== '')) {
    return 1;
  }
  const part = parsePart(env?.MEMVANE_TEST_PART);
  if (part && part.index === part.count) return 1;
  const files = appliedFileConcurrency(env, execArgv);
  const limit = Math.max(1, Math.floor(MAX_TOTAL_CONCURRENCY / files));
  return Math.min(requested, limit);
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

function spawnModule(file, { root, timeoutMs, env }) {
  return new Promise((resolveRun) => {
    let stderr = '';
    let timedOut = false;
    let settled = false;
    let exited = false;
    let exitStatus = null;
    let exitSignal = null;
    let timeoutTimer = null;
    let killTimer = null;
    let drainTimer = null;

    const finish = (result) => {
      if (settled) return;
      settled = true;
      if (timeoutTimer) clearTimeout(timeoutTimer);
      if (killTimer) clearTimeout(killTimer);
      if (drainTimer) clearTimeout(drainTimer);
      resolveRun(result);
    };

    const child = spawn('python3', ['-B', '-m', 'unittest', moduleName(file), '-v'], {
      cwd: root,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    // Drain stdout so a noisy test never blocks on a full pipe buffer.
    child.stdout?.resume();
    child.stderr?.setEncoding('utf8');
    child.stderr?.on('data', (chunk) => {
      stderr += chunk;
      if (stderr.length > STDERR_TAIL_LIMIT) stderr = stderr.slice(-STDERR_TAIL_LIMIT);
    });

    if (typeof timeoutMs === 'number' && Number.isFinite(timeoutMs) && timeoutMs > 0) {
      timeoutTimer = setTimeout(() => {
        timedOut = true;
        try { child.kill('SIGTERM'); } catch { /* already gone */ }
        killTimer = setTimeout(() => {
          try { child.kill('SIGKILL'); } catch { /* already gone */ }
        }, TIMEOUT_KILL_GRACE_MS);
        killTimer.unref?.();
      }, timeoutMs);
    }

    child.once('error', (error) => {
      finish({ status: null, signal: null, error, stderr, timedOut });
    });

    child.once('exit', (code, signal) => {
      exited = true;
      exitStatus = code;
      exitSignal = signal;
      // If a leaked descendant keeps stdio open after python3 exits, stop waiting
      // for pipe EOF so leftoverProcesses() can detect and SIGKILL it promptly.
      drainTimer = setTimeout(() => {
        child.stdout?.destroy();
        child.stderr?.destroy();
        finish({ status: exitStatus, signal: exitSignal, error: null, stderr, timedOut });
      }, EXIT_DRAIN_GRACE_MS);
      drainTimer.unref?.();
    });

    child.once('close', (code, signal) => {
      finish({
        status: exited ? exitStatus : code,
        signal: exited ? exitSignal : signal,
        error: null,
        stderr,
        timedOut,
      });
    });
  });
}

/** Run one module in a fixture HOME; rejects with an assertion error naming what failed. */
export async function runModule(file, { root = ROOT, timeoutMs, label = file } = {}) {
  const fixture = fixtureHome('mvd');
  const started = process.hrtime.bigint();
  let status = 'fail';
  try {
    const r = await spawnModule(file, { root, timeoutMs, env: fixtureEnv(fixture) });
    if (r.stderr) process.stderr.write(r.stderr.slice(-12000));
    const left = leftoverProcesses(fixture.home);
    for (const { pid } of left) {
      try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
    }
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
    record(file, status, Number(process.hrtime.bigint() - started) / 1e9);
    removeTemp(fixture.home);
  }
}

export function runDomain({ domain, tiers = ['unit', 'integration'], root = ROOT }) {
  const durations = recordedDurations();
  const inPart = partFilter(process.env.MEMVANE_TEST_PART, durations, root);
  const concurrency = moduleConcurrency();
  // Once per test file: the scale every wait and timeout of this run is multiplied by.
  process.stderr.write(`[tests] ${domain}: load scale ${timeScale()}, module concurrency ${concurrency}\n`);
  describe(`${domain} python tests`, { concurrency }, () => {
    for (const tier of tiers) {
      const start = join('memvane', domain, 'tests', tier);
      const modules = testModules(join(root, start), root);
      if (modules.length === 0) {
        test(`${domain} ${tier} python tests`, { skip: 'tier absent' }, () => {});
        continue;
      }
      for (const file of modules.filter(inPart)) {
        const label = `${domain} ${tier} python ${relative(start, file)}`;
        test(label, () => runModule(file, { root, timeoutMs: moduleTimeoutMs(durations[file], timeScale()), label }));
      }
    }
  });
}
