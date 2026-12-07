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
// Afterwards no process named by a pid file under the HOME may still run (verified
// leftovers are SIGKILLed, waited until gone, and the module fails); a descendant
// holding stdio open after python exits or any leftover/HOME cleanup failure faults
// the shared slot broker so the guard stops and settles the exact OwnedTree.
// The HOME is removed only after confirmed descendants exit, and a passing result
// row is recorded only after cleanup and explicit slot release succeed.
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
// (<= 3) across all runner files and releases it only with explicit RELEASE\n
// (acknowledged with ACK\n) after proven cleanup; unacknowledged disconnect or
// cleanup failure faults the broker and stops the guard. Without a broker,
// applied file * module stays <= 3. Model tests, scale runs, shared focused runs,
// resource-reduced runs and the last part (part 5) stay serial.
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
  } catch (err) {
    if (err?.code === 'ENOENT') return found;
    throw err;
  }
  for (const entry of entries) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) pidFiles(path, found);
    else if (entry.isFile() && /\.pid(\.json)?$/.test(entry.name)) found.push(path);
  }
  return found;
}

function recordedPid(path) {
  let raw;
  try {
    raw = readFileSync(path, 'utf8').trim();
  } catch (err) {
    if (err?.code === 'ENOENT') return null;
    throw err;
  }
  if (!raw) return null;
  try {
    const value = raw.startsWith('{') ? JSON.parse(raw).pid : Number(raw);
    return Number.isInteger(value) && value > 1 ? value : null;
  } catch {
    return null;
  }
}

function isPidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    if (err?.code === 'ESRCH') return false;
    if (err?.code === 'EPERM') return true;
    throw err;
  }
}

function inspectPid(pid) {
  if (!isPidAlive(pid)) return null;
  const r = spawnSync('ps', ['-p', String(pid), '-o', 'lstart=,command='], {
    encoding: 'utf8',
    env: { ...process.env, LC_ALL: 'C' },
  });
  if (r.error) throw new Error(`ps inspection failed for pid ${pid}: ${r.error.message}`);
  if (r.status !== 0) {
    if (!isPidAlive(pid)) return null;
    throw new Error(`ps inspection failed for pid ${pid}: exit ${r.status}`);
  }
  const line = r.stdout.trim();
  if (!line) {
    if (!isPidAlive(pid)) return null;
    throw new Error(`ps inspection returned empty output for live pid ${pid}`);
  }
  const match = line.match(/^(\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+([\s\S]+)$/);
  if (!match) {
    throw new Error(`ps inspection returned unparseable identity for pid ${pid}`);
  }
  return { start: match[1], command: match[2].trim() };
}

/** Live processes a pid file under `home` names whose command line mentions `home` (pid reuse is ignored). */
export function leftoverProcesses(home) {
  const alive = [];
  for (const file of pidFiles(home)) {
    const pid = recordedPid(file);
    if (pid === null || pid === process.pid) continue;
    const info = inspectPid(pid);
    if (info && info.command.includes(home)) {
      alive.push({ pid, file, command: info.command, start: info.start });
    }
  }
  return alive;
}

async function reapLeftovers(home, leftovers, { waitMs = 5000 } = {}) {
  for (const { pid, start } of leftovers) {
    // Refresh identity immediately before signalling so a reused PID is never touched.
    const current = inspectPid(pid);
    if (!current || current.start !== start || !current.command.includes(home)) continue;
    try {
      process.kill(pid, 'SIGKILL');
    } catch (err) {
      if (err?.code !== 'ESRCH') throw err;
    }
  }
  const deadline = Date.now() + Math.max(0, waitMs);
  while (true) {
    const stillAlive = [];
    for (const entry of leftovers) {
      const current = inspectPid(entry.pid);
      if (current && current.start === entry.start && current.command.includes(home)) {
        stillAlive.push(entry);
      }
    }
    if (stillAlive.length === 0 || Date.now() >= deadline) return stillAlive;
    await new Promise((done) => setTimeout(done, 20));
  }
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
const POST_KILL_WAIT_MS = 5000;
const EXIT_DRAIN_GRACE_MS = 500;
const SLOT_ACK_TIMEOUT_MS = 5000;
const SLOT_FAULT_TIMEOUT_MS = 2000;
const SLOT_LINE_LIMIT = 256;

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
    if (arg === '--') break;
    if (arg.startsWith('--test-concurrency=') || arg.startsWith('--test_concurrency=')) {
      found = parsePositiveInt(arg.slice(arg.indexOf('=') + 1));
    } else if ((arg === '--test-concurrency' || arg === '--test_concurrency') && i + 1 < execArgv.length) {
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

function destroyActiveSlotsOnExit() {
  for (const sock of ACTIVE_SLOTS) {
    try { sock.destroy(); } catch { /* already closed */ }
  }
  ACTIVE_SLOTS.clear();
}

process.once('exit', destroyActiveSlotsOnExit);

function sanitizeFaultToken(reason) {
  const raw = String(reason || 'cleanup_failed').trim();
  const clean = raw.replace(/[^A-Za-z0-9_.:-]/g, '_').slice(0, 80);
  return clean || 'cleanup_failed';
}

/**
 * Acquire one slot from the shared module-slot broker; resolves to
 * `{ release, fault, onLost, isLost, lostError }`.
 *
 * Normal release sends explicit `RELEASE\n` and waits for `ACK\n`. Pre-grant
 * abort sends `CANCEL\n` to prevent waiting-cancel vs grant races. Broker
 * faults or disconnects after grant notify `onLost` listeners immediately.
 */
export function acquireModuleSlot(socketPath, { signal, ackTimeoutMs = SLOT_ACK_TIMEOUT_MS } = {}) {
  return new Promise((resolveSlot, rejectSlot) => {
    if (signal?.aborted) {
      rejectSlot(new Error('module slot acquisition aborted'));
      return;
    }
    let settled = false;
    let granted = false;
    let closingMode = null; // null | 'cancel' | 'release' | 'fault'
    let lostErr = null;
    let buffer = '';
    const lostListeners = new Set();
    let ackResolve = null;
    let ackReject = null;
    let ackTimer = null;
    let ackPromise = null;

    const socket = createConnection(socketPath);
    socket.setEncoding('utf8');
    ACTIVE_SLOTS.add(socket);

    const clearAckTimer = () => {
      if (ackTimer) {
        clearTimeout(ackTimer);
        ackTimer = null;
      }
    };

    const resolveAck = () => {
      clearAckTimer();
      const fn = ackResolve;
      ackResolve = null;
      ackReject = null;
      fn?.();
    };

    const rejectAck = (err) => {
      clearAckTimer();
      const fn = ackReject;
      ackResolve = null;
      ackReject = null;
      fn?.(err);
    };

    const notifyLost = (err) => {
      if (lostErr !== null) return;
      lostErr = err;
      for (const fn of [...lostListeners]) {
        try { fn(err); } catch { /* listener errors must not mask slot loss */ }
      }
      lostListeners.clear();
      if (closingMode === 'release') rejectAck(err);
      else if (closingMode === 'fault') resolveAck();
    };

    const cleanupListeners = () => {
      if (signal) signal.removeEventListener('abort', onAbort);
    };

    const sendPreGrantCancel = () => {
      closingMode = 'cancel';
      ACTIVE_SLOTS.delete(socket);
      if (socket.destroyed) return;
      const safety = setTimeout(() => {
        if (!socket.destroyed) socket.destroy();
      }, 1000);
      safety.unref?.();
      socket.once('close', () => clearTimeout(safety));
      try {
        socket.end('CANCEL\n');
      } catch {
        clearTimeout(safety);
        socket.destroy();
      }
    };

    const onAbort = () => {
      if (settled) return;
      settled = true;
      cleanupListeners();
      sendPreGrantCancel();
      rejectSlot(new Error('module slot acquisition aborted'));
    };

    if (signal) signal.addEventListener('abort', onAbort, { once: true });

    const release = () => {
      if (ackPromise) return ackPromise;
      if (lostErr !== null) return Promise.reject(lostErr);
      if (socket.destroyed) {
        const err = new Error('module slot socket closed before release');
        notifyLost(err);
        return Promise.reject(err);
      }
      closingMode = 'release';
      ackPromise = new Promise((res, rej) => {
        ackResolve = res;
        ackReject = rej;
        ackTimer = setTimeout(() => {
          ACTIVE_SLOTS.delete(socket);
          if (!socket.destroyed) socket.destroy();
          rejectAck(new Error('module slot broker timed out acknowledging release'));
        }, ackTimeoutMs);
        ackTimer.unref?.();
        try {
          socket.end('RELEASE\n');
        } catch (err) {
          ACTIVE_SLOTS.delete(socket);
          if (!socket.destroyed) socket.destroy();
          rejectAck(err);
        }
      });
      return ackPromise;
    };

    const fault = (reason = 'cleanup_failed') => {
      if (closingMode === 'fault' && ackPromise) return ackPromise;
      closingMode = 'fault';
      ACTIVE_SLOTS.delete(socket);
      if (socket.destroyed) {
        ackPromise = Promise.resolve();
        return ackPromise;
      }
      const token = sanitizeFaultToken(reason);
      ackPromise = new Promise((res) => {
        ackResolve = res;
        ackReject = () => res();
        ackTimer = setTimeout(() => {
          if (!socket.destroyed) socket.destroy();
          resolveAck();
        }, SLOT_FAULT_TIMEOUT_MS);
        ackTimer.unref?.();
        try {
          socket.end(`FAULT ${token}\n`);
        } catch {
          if (!socket.destroyed) socket.destroy();
          resolveAck();
        }
      });
      return ackPromise;
    };

    const handle = {
      release,
      fault,
      isLost: () => lostErr !== null,
      lostError: () => lostErr,
      onLost: (fn) => {
        if (lostErr !== null) {
          fn(lostErr);
          return () => {};
        }
        lostListeners.add(fn);
        return () => lostListeners.delete(fn);
      },
    };

    const handleLine = (rawLine) => {
      const line = rawLine.replace(/\r$/, '');
      if (!granted) {
        if (settled) return;
        if (line === 'GRANT') {
          if (signal?.aborted) {
            settled = true;
            cleanupListeners();
            sendPreGrantCancel();
            rejectSlot(new Error('module slot acquisition aborted'));
            return;
          }
          granted = true;
          settled = true;
          cleanupListeners();
          resolveSlot(handle);
          return;
        }
        if (line === 'FAULT' || line.startsWith('FAULT ')) {
          const reason = line.slice(5).trim() || 'broker_fault';
          settled = true;
          cleanupListeners();
          ACTIVE_SLOTS.delete(socket);
          if (!socket.destroyed) socket.destroy();
          rejectSlot(new Error(`module slot broker faulted: ${reason}`));
          return;
        }
        settled = true;
        cleanupListeners();
        ACTIVE_SLOTS.delete(socket);
        if (!socket.destroyed) socket.destroy();
        rejectSlot(new Error(`unexpected module slot broker response: ${line}`));
        return;
      }
      if (line === 'ACK') {
        ACTIVE_SLOTS.delete(socket);
        if (!socket.destroyed) socket.destroy();
        resolveAck();
        return;
      }
      if (line === 'FAULT' || line.startsWith('FAULT ')) {
        const reason = line.slice(5).trim() || 'broker_fault';
        ACTIVE_SLOTS.delete(socket);
        if (!socket.destroyed) socket.destroy();
        if (closingMode === 'fault') {
          resolveAck();
        } else {
          notifyLost(new Error(`module slot lost: broker faulted (${reason})`));
        }
      }
    };

    socket.on('data', (chunk) => {
      buffer += chunk;
      if (buffer.length > SLOT_LINE_LIMIT && !buffer.includes('\n')) {
        ACTIVE_SLOTS.delete(socket);
        if (!socket.destroyed) socket.destroy();
        const err = new Error('module slot broker protocol error');
        if (!settled) {
          settled = true;
          cleanupListeners();
          rejectSlot(err);
        } else {
          notifyLost(err);
        }
        return;
      }
      let nl = buffer.indexOf('\n');
      while (nl >= 0) {
        const line = buffer.slice(0, nl);
        buffer = buffer.slice(nl + 1);
        handleLine(line);
        nl = buffer.indexOf('\n');
      }
    });

    socket.once('error', (err) => {
      ACTIVE_SLOTS.delete(socket);
      if (!socket.destroyed) socket.destroy();
      if (!settled) {
        settled = true;
        cleanupListeners();
        rejectSlot(err);
        return;
      }
      if (closingMode === 'fault') {
        resolveAck();
      } else if (granted) {
        notifyLost(new Error(`module slot socket error: ${err.message}`));
      }
    });

    socket.once('close', () => {
      ACTIVE_SLOTS.delete(socket);
      if (!settled) {
        settled = true;
        cleanupListeners();
        rejectSlot(new Error('module slot broker closed before granting a slot'));
        return;
      }
      if (closingMode === 'fault') {
        resolveAck();
      } else if (closingMode === 'release') {
        if (ackResolve || ackReject) {
          notifyLost(new Error('module slot broker closed before acknowledging release'));
        }
      } else if (granted && closingMode === null) {
        notifyLost(new Error('module slot broker disconnected while slot was held'));
      }
    });
  });
}

/** In-process AF_UNIX module-slot broker matching development_guard.py (for synthetic tests). */
export function startModuleSlotBroker(budget, socketPath) {
  const limit = Math.max(1, Math.min(MAX_TOTAL_CONCURRENCY, Number(budget) || 1));
  const holders = new Set();
  const waiters = [];
  const buffers = new Map();
  let peakActive = 0;
  let totalGrants = 0;
  let faulted = false;
  let faultReason = null;
  let closed = false;

  const drop = (conn) => {
    holders.delete(conn);
    const idx = waiters.indexOf(conn);
    if (idx >= 0) waiters.splice(idx, 1);
    buffers.delete(conn);
  };

  const sendAndClose = (conn, payload) => {
    drop(conn);
    if (conn.destroyed) return;
    try {
      conn.end(payload);
    } catch {
      try { conn.destroy(); } catch { /* ignore */ }
    }
  };

  const triggerFault = (reason) => {
    if (faulted) return;
    faulted = true;
    faultReason = reason;
    const payload = `FAULT ${reason}\n`;
    for (const conn of [...holders, ...waiters]) {
      sendAndClose(conn, payload);
    }
  };

  const grantWaiting = () => {
    if (faulted || closed) return;
    while (holders.size < limit && waiters.length > 0) {
      const conn = waiters.shift();
      if (conn.destroyed) {
        buffers.delete(conn);
        continue;
      }
      try {
        conn.write('GRANT\n');
      } catch {
        drop(conn);
        try { conn.destroy(); } catch { /* ignore */ }
        continue;
      }
      holders.add(conn);
      totalGrants += 1;
      if (holders.size > peakActive) peakActive = holders.size;
    }
  };

  const handleLine = (conn, rawLine) => {
    const line = rawLine.replace(/\r$/, '');
    if (line === 'RELEASE' || line === 'CANCEL') {
      if (faulted) {
        sendAndClose(conn, `FAULT ${faultReason}\n`);
        return;
      }
      sendAndClose(conn, 'ACK\n');
      grantWaiting();
      return;
    }
    if (line === 'FAULT' || line.startsWith('FAULT ')) {
      const detail = line.slice(5).trim();
      const reason = detail ? `slot_holder_fault:${sanitizeFaultToken(detail)}` : 'slot_holder_fault';
      sendAndClose(conn, `FAULT ${reason}\n`);
      triggerFault(reason);
      return;
    }
    drop(conn);
    try { conn.destroy(); } catch { /* ignore */ }
    triggerFault('slot_protocol_error');
  };

  const server = createServer((conn) => {
    if (faulted) {
      try { conn.end(`FAULT ${faultReason}\n`); } catch { conn.destroy(); }
      return;
    }
    conn.setEncoding('utf8');
    buffers.set(conn, '');
    conn.on('data', (chunk) => {
      if (!holders.has(conn) && !waiters.includes(conn)) return;
      const next = (buffers.get(conn) || '') + chunk;
      if (next.length > SLOT_LINE_LIMIT && !next.includes('\n')) {
        drop(conn);
        try { conn.destroy(); } catch { /* ignore */ }
        triggerFault('slot_protocol_error');
        return;
      }
      const nl = next.indexOf('\n');
      if (nl < 0) {
        buffers.set(conn, next);
        return;
      }
      buffers.set(conn, next.slice(nl + 1));
      handleLine(conn, next.slice(0, nl));
    });
    conn.once('close', () => {
      const wasHolder = holders.has(conn);
      drop(conn);
      if (wasHolder && !closed) {
        triggerFault('slot_holder_lost');
      }
    });
    conn.once('error', () => {
      if (!conn.destroyed) conn.destroy();
    });
    waiters.push(conn);
    grantWaiting();
  });

  let closePromise = null;
  const close = () => {
    if (closePromise) return closePromise;
    closePromise = new Promise((done) => {
      closed = true;
      for (const conn of [...holders, ...waiters]) {
        try { conn.destroy(); } catch { /* ignore */ }
      }
      holders.clear();
      waiters.length = 0;
      buffers.clear();
      server.close(() => {
        try { rmSync(socketPath, { force: true }); } catch { /* ignore */ }
        done();
      });
    });
    return closePromise;
  };

  return new Promise((resolveBroker, rejectBroker) => {
    let listening = false;
    server.on('error', (err) => {
      if (!listening) {
        rejectBroker(err);
        return;
      }
      if (!closed) {
        triggerFault('slot_broker_error');
        try { server.close(); } catch { /* ignore */ }
      }
    });
    server.listen(socketPath, () => {
      listening = true;
      try { chmodSync(socketPath, 0o600); } catch { /* ignore */ }
      resolveBroker({
        socketPath,
        budget: limit,
        stats: () => ({
          active: holders.size,
          waiting: waiters.length,
          peakActive,
          totalGrants,
          faulted,
          faultReason,
        }),
        close,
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

function spawnModule(file, {
  root, timeoutMs, env, signal,
  drainGraceMs = EXIT_DRAIN_GRACE_MS,
  killGraceMs = TIMEOUT_KILL_GRACE_MS,
  postKillWaitMs = POST_KILL_WAIT_MS,
}) {
  return new Promise((resolveRun) => {
    if (signal?.aborted) {
      resolveRun({
        status: null,
        signal: null,
        error: null,
        stderr: '',
        timedOut: false,
        aborted: true,
        stdioOpenAfterExit: false,
        childUnreaped: false,
        spawned: false,
        exited: false,
        pid: null,
      });
      return;
    }
    let stderr = '';
    let timedOut = false;
    let aborted = false;
    let settled = false;
    let exited = false;
    let stopping = false;
    let stdioOpenAfterExit = false;
    let childUnreaped = false;
    let exitStatus = null;
    let exitSignal = null;
    let childError = null;
    let timeoutTimer = null;
    let killTimer = null;
    let postKillTimer = null;
    let drainTimer = null;

    const child = spawn('python3', ['-B', '-m', 'unittest', moduleName(file), '-v'], {
      cwd: root,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let spawned = typeof child.pid === 'number' && child.pid > 0;
    let childPid = spawned ? child.pid : null;

    const finish = (result) => {
      if (settled) return;
      settled = true;
      if (signal) signal.removeEventListener('abort', onAbort);
      if (timeoutTimer) clearTimeout(timeoutTimer);
      if (killTimer) clearTimeout(killTimer);
      if (postKillTimer) clearTimeout(postKillTimer);
      if (drainTimer) clearTimeout(drainTimer);
      resolveRun(result);
    };

    const recordChildError = (err) => {
      if (!childError) childError = err;
    };

    const schedulePostKill = () => {
      if (postKillTimer || exited || settled) return;
      postKillTimer = setTimeout(() => {
        postKillTimer = null;
        if (settled) return;
        childUnreaped = spawned && !exited;
        child.stdout?.destroy();
        child.stderr?.destroy();
        finish({
          status: exitStatus,
          signal: exitSignal,
          error: childError,
          stderr,
          timedOut,
          aborted,
          stdioOpenAfterExit,
          childUnreaped,
          spawned,
          exited,
          pid: childPid,
        });
      }, postKillWaitMs);
      postKillTimer.unref?.();
    };

    const sendSignal = (sig) => {
      if (exited || settled || !spawned) return;
      try {
        child.kill(sig);
      } catch (err) {
        recordChildError(err);
      }
    };

    const stopChild = () => {
      if (exited || settled || stopping || !spawned) return;
      stopping = true;
      sendSignal('SIGTERM');
      if (exited || settled) return;
      if (!killTimer) {
        killTimer = setTimeout(() => {
          killTimer = null;
          if (exited || settled) return;
          sendSignal('SIGKILL');
          if (exited || settled) return;
          schedulePostKill();
        }, killGraceMs);
        killTimer.unref?.();
      }
    };

    child.once('spawn', () => {
      spawned = true;
      if (typeof child.pid === 'number' && child.pid > 0) childPid = child.pid;
      if (timedOut || aborted) stopChild();
    });

    const onAbort = () => {
      aborted = true;
      stopChild();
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

    child.on('error', (error) => {
      if (settled) return;
      const hasSpawned = spawned || (typeof child.pid === 'number' && child.pid > 0);
      if (!hasSpawned) {
        // Spawn failure: OS never started a child process.
        finish({
          status: null,
          signal: null,
          error,
          stderr,
          timedOut,
          aborted,
          stdioOpenAfterExit: false,
          childUnreaped: false,
          spawned: false,
          exited: false,
          pid: null,
        });
        return;
      }
      // Post-spawn error (e.g. signal delivery UV_EPERM): process exists, so keep
      // escalation timers active until exit+close prove it ended or postKillWaitMs
      // expires with childUnreaped=true.
      spawned = true;
      if (typeof child.pid === 'number' && child.pid > 0) childPid = child.pid;
      recordChildError(error);
      if (!exited && !stopping) stopChild();
    });

    child.once('exit', (code, sig) => {
      exited = true;
      exitStatus = code;
      exitSignal = sig;
      if (killTimer) {
        clearTimeout(killTimer);
        killTimer = null;
      }
      if (postKillTimer) {
        clearTimeout(postKillTimer);
        postKillTimer = null;
      }
      // If a leaked descendant keeps stdio open after python3 exits, stop waiting
      // for pipe EOF and flag stdioOpenAfterExit so runModule never passes, never
      // removes HOME prematurely, and faults the slot broker for guard OwnedTree cleanup.
      drainTimer = setTimeout(() => {
        drainTimer = null;
        if (settled) return;
        stdioOpenAfterExit = true;
        child.stdout?.destroy();
        child.stderr?.destroy();
        finish({
          status: exitStatus,
          signal: exitSignal,
          error: childError,
          stderr,
          timedOut,
          aborted,
          stdioOpenAfterExit: true,
          childUnreaped: false,
          spawned,
          exited: true,
          pid: childPid,
        });
      }, drainGraceMs);
      drainTimer.unref?.();
    });

    child.once('close', (code, sig) => {
      const closedWithExit = exited || code !== null || sig !== null;
      let pidStillAlive = false;
      if (spawned && !closedWithExit && childPid !== null) {
        try { pidStillAlive = isPidAlive(childPid); } catch { pidStillAlive = true; }
      }
      const provenExited = !spawned || closedWithExit || !pidStillAlive;
      finish({
        status: exited ? exitStatus : code,
        signal: exited ? exitSignal : sig,
        error: childError,
        stderr,
        timedOut,
        aborted,
        stdioOpenAfterExit,
        childUnreaped: spawned && !provenExited,
        spawned,
        exited: closedWithExit || (spawned && !pidStillAlive),
        pid: childPid,
      });
    });
  });
}

function moduleFailure(label, timeoutMs, r, left, {
  slotLostError,
  leftoverScanError,
  unreapedLeftovers,
  homeCleanupError,
  slotReleaseError,
}) {
  if (slotLostError) return slotLostError;
  if (r.childUnreaped || (r.spawned && !r.exited)) {
    const detail = r.error ? ` (${r.error.message})` : '';
    return new assert.AssertionError({ message: `${label} child process remained unreaped after SIGKILL${detail}` });
  }
  if (r.stdioOpenAfterExit) {
    return new assert.AssertionError({ message: `${label} descendant kept stdio open after python exited` });
  }
  if (leftoverScanError) {
    return new assert.AssertionError({ message: `${label} leftover process check failed: ${leftoverScanError.message}` });
  }
  if (unreapedLeftovers.length > 0) {
    return new assert.AssertionError({
      message: `${label} leftover processes could not be verified stopped: ${unreapedLeftovers.map((p) => p.pid).join(', ')}`,
    });
  }
  if (homeCleanupError) {
    return new assert.AssertionError({ message: `${label} fixture HOME cleanup failed: ${homeCleanupError.message}` });
  }
  if (slotReleaseError) {
    return new assert.AssertionError({ message: `${label} slot release failed: ${slotReleaseError.message}` });
  }
  if (r.aborted) {
    const detail = r.error ? ` (${r.error.message})` : '';
    return new assert.AssertionError({ message: `${label} aborted${detail}` });
  }
  if (r.timedOut || (r.error && r.error.code === 'ETIMEDOUT')) {
    const detail = r.error && r.error.code !== 'ETIMEDOUT' ? ` (${r.error.message})` : '';
    return new assert.AssertionError({
      message: `${label} ran past its ${Math.round(timeoutMs / 1000)} s limit `
        + '(tests/support/durations.json; scripts/test_durations.py rewrites it from a run\'s module results)'
        + detail,
    });
  }
  if (r.error) return r.error;
  if (r.signal !== null) return new assert.AssertionError({ message: `${label} killed by ${r.signal}` });
  // Python 3.12+ exits 5 when a module holds no test yet (a skeleton).
  const empty = r.status === 5 && /\nNO TESTS RAN\b/.test(r.stderr);
  if (!(r.status === 0 || empty)) {
    return new assert.AssertionError({ message: `${label} exited ${r.status}` });
  }
  if (!empty && !/\nOK\b/.test(r.stderr)) {
    return new assert.AssertionError({ message: `${label} did not report OK` });
  }
  if (left.length > 0) {
    try {
      assert.deepEqual(left, [], 'processes left running under the fixture HOME');
    } catch (err) {
      return err;
    }
  }
  return null;
}

/** Run one module in a fixture HOME; rejects with an assertion error naming what failed. */
export async function runModule(file, {
  root = ROOT,
  timeoutMs,
  label = file,
  signal,
  slotSocketPath,
  drainGraceMs,
  killGraceMs,
  postKillWaitMs,
  leftoverWaitMs,
} = {}) {
  if (signal?.aborted) assert.fail(`${label} aborted before starting`);
  const slot = slotSocketPath ? await acquireModuleSlot(slotSocketPath, { signal }) : null;
  const runController = new AbortController();
  const onParentAbort = () => runController.abort(new Error(`${label} aborted`));
  let slotLostError = slot?.lostError() ?? null;
  const offLost = slot?.onLost((err) => {
    slotLostError = err;
    runController.abort(err);
  });
  if (signal) {
    if (signal.aborted) onParentAbort();
    else signal.addEventListener('abort', onParentAbort, { once: true });
  }
  let fixture = null;
  let started = null;
  let slotSettled = false;

  const detachListeners = () => {
    if (signal) signal.removeEventListener('abort', onParentAbort);
    offLost?.();
  };

  try {
    if (slotLostError) {
      slotSettled = true;
      throw slotLostError;
    }
    if (signal?.aborted) {
      slotSettled = true;
      if (slot) await slot.release();
      assert.fail(`${label} aborted before spawn`);
    }
    fixture = fixtureHome('mvd');
    started = process.hrtime.bigint();
    const r = await spawnModule(file, {
      root,
      timeoutMs,
      env: fixtureEnv(fixture),
      signal: runController.signal,
      drainGraceMs,
      killGraceMs,
      postKillWaitMs,
    });
    if (r.stderr) process.stderr.write(r.stderr.slice(-12000));

    // Phase 1: Inspect and reap confirmed leftovers strictly before HOME removal or slot release.
    let left = [];
    let leftoverScanError = null;
    let unreapedLeftovers = [];
    try {
      left = leftoverProcesses(fixture.home);
      if (left.length > 0) {
        unreapedLeftovers = await reapLeftovers(fixture.home, left, { waitMs: leftoverWaitMs });
      }
    } catch (err) {
      leftoverScanError = err;
    }
    const childNotProvenExited = Boolean(r.childUnreaped || (r.spawned && !r.exited));
    const processCleanupFault = childNotProvenExited ? (r.error ? 'child_signal_failed' : 'child_unreaped')
      : r.stdioOpenAfterExit ? 'descendant_stdio_open'
      : leftoverScanError ? 'leftover_scan_failed'
      : unreapedLeftovers.length > 0 ? 'leftover_unreaped'
      : null;

    // Phase 2: Remove fixture HOME only when no unverified/unreaped descendant remains.
    let homeCleanupError = null;
    if (processCleanupFault === null) {
      try {
        removeTemp(fixture.home);
      } catch (err) {
        homeCleanupError = err;
      }
    }

    // Phase 3: Settle shared slot lease (fault on any unverified/cleanup failure; release only when clean).
    const cleanupFault = processCleanupFault || (homeCleanupError ? 'home_cleanup_failed' : null);
    let slotReleaseError = null;
    if (slot !== null) {
      slotSettled = true;
      if (slotLostError !== null) {
        // Broker already faulted/disconnected; nothing to release.
      } else if (cleanupFault !== null) {
        await slot.fault(cleanupFault);
      } else {
        try {
          await slot.release();
        } catch (err) {
          slotReleaseError = err;
        }
      }
    }

    // Phase 4 & 5: Judge outcome and record pass ONLY after cleanup and slot release succeeded.
    const failure = moduleFailure(label, timeoutMs, r, left, {
      slotLostError,
      leftoverScanError,
      unreapedLeftovers,
      homeCleanupError,
      slotReleaseError,
    });
    const status = failure === null ? 'pass' : 'fail';
    record(file, status, Number(process.hrtime.bigint() - started) / 1e9);
    if (failure !== null) throw failure;
  } catch (err) {
    if (slot !== null && !slotSettled) {
      slotSettled = true;
      if (slotLostError === null) {
        if (fixture === null) {
          try { await slot.release(); } catch { /* preserve original error */ }
        } else {
          await slot.fault('runner_error');
        }
      }
    }
    throw err;
  } finally {
    detachListeners();
  }
}

/**
 * A predicate for the modules of `domain` that MEMVANE_TEST_MODULES selects: a
 * JSON file `{ "<domain>": [module, ...] }` (scripts/affected_tests.mjs). Without
 * the variable, or without an entry for `domain`, every module runs.
 */
export function moduleFilter(domain, value = process.env.MEMVANE_TEST_MODULES) {
  if (!value) return () => true;
  const selection = JSON.parse(readFileSync(value, 'utf8'));
  if (!Object.hasOwn(selection, domain)) return () => true;
  const modules = new Set(selection[domain]);
  return (module) => modules.has(module.split('\\').join('/'));
}

export function runDomain({ domain, tiers = ['unit', 'integration'], root = ROOT }) {
  const durations = recordedDurations();
  const inPart = partFilter(process.env.MEMVANE_TEST_PART, durations, root);
  const inSelection = moduleFilter(domain);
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
      for (const file of modules.filter(inPart).filter(inSelection)) {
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
