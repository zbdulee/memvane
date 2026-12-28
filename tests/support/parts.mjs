// The split of the full suite into parts of about equal recorded duration.
//
// A part is `<k>/<n>` (MEMVANE_TEST_PART, set by scripts/test_part.mjs). The
// units are the Python test modules the domain runners start
// (`memvane/**/tests/<tier>/**/test_*.py`). When `n > 1`, every tier Python
// module is assigned strictly to parts `1..n-1` and the last part runs only the
// non-runner node test files (`REST_SECONDS`). A module without a recorded
// duration (tests/support/durations.json) counts DEFAULT_SECONDS.
import { readdirSync } from 'node:fs';
import { basename, dirname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');

export const TIERS = ['unit', 'integration', 'statemachine', 'wiki', 'scenario', 'project',
  'history', 'renewal', 'globalwake', 'globalrecovery', 'globalsettle',
  'receipts', 'cells'];
export const DEFAULT_SECONDS = 10;
// The standalone non-runner node test files in the last part.
export const REST_SECONDS = 450;
export const PARTS = 9;
const DOMAIN_BALANCE_SLOTS = 3;

/** `{ index, count }` of a `<k>/<n>` part with 1 <= k <= n, or null. */
export function parsePart(value) {
  const match = /^([1-9][0-9]?)\/([1-9][0-9]?)$/.exec(String(value || ''));
  if (!match) return null;
  const index = Number(match[1]);
  const count = Number(match[2]);
  return index <= count ? { index, count } : null;
}

function walk(dir, visit) {
  let entries;
  try {
    entries = readdirSync(dir, { withFileTypes: true });
  } catch {
    return;
  }
  for (const entry of entries) {
    if (entry.name === 'node_modules' || entry.name.startsWith('.')) continue;
    const path = join(dir, entry.name);
    if (entry.isDirectory()) visit(path, entry, true) !== false && walk(path, visit);
    else if (entry.isFile()) visit(path, entry, false);
  }
}

// A domain runner lives directly under tests/ and may name a group of tiers.
export function isRunnerPath(path) {
  return /^memvane\/(?:.+\/)?tests\/run(?:-[a-z]+)?\.test\.mjs$/.test(path);
}

// Every domain runner file, sorted, relative to `root`.
export function runnerFiles(root = ROOT) {
  const found = [];
  walk(join(root, 'memvane'), (path, entry, isDir) => {
    if (isDir || basename(dirname(path)) !== 'tests') return;
    const file = relative(root, path).split(/[\\/]/).join('/');
    if (isRunnerPath(file)) found.push(file);
  });
  return found.sort();
}

/** Every Python test module under a tier directory of a `tests` directory, sorted, relative to `root`. */
export function pythonModules(root = ROOT) {
  const found = [];
  walk(join(root, 'memvane'), (path, entry, isDir) => {
    if (isDir || !/^test_.*\.py$/.test(entry.name)) return;
    const parts = relative(root, path).split(/[\\/]/);
    const at = parts.lastIndexOf('tests');
    if (at >= 0 && TIERS.includes(parts[at + 1])) found.push(parts.join('/'));
  });
  return found.sort();
}

// Every non-runner `.test.mjs` file under `memvane/` and `tests/`, sorted, relative to `root`.
export function standaloneTestFiles(root = ROOT) {
  const runners = new Set(runnerFiles(root));
  const found = [];
  for (const base of ['memvane', 'tests']) {
    walk(join(root, base), (path, entry, isDir) => {
      if (!isDir && entry.name.endsWith('.test.mjs')) {
        const rel = relative(root, path).split(/[\\/]/).join('/');
        if (!runners.has(rel)) found.push(rel);
      }
    });
  }
  return found.sort();
}

/** Domain prefix of a module path (`memvane/<domain>/tests/...` -> `memvane/<domain>`). */
export function moduleDomain(module) {
  const parts = String(module).split('/');
  const at = parts.lastIndexOf('tests');
  return at > 0 ? parts.slice(0, at).join('/') : String(module);
}

/** `{ parts: [[module, ...], ...], loads: [seconds, ...] }` for `count` parts. */
export function assign(modules, durations, count, restSeconds = REST_SECONDS) {
  const weight = (module) => {
    const seconds = durations[module];
    return typeof seconds === 'number' && Number.isFinite(seconds) && seconds >= 0 ? seconds : DEFAULT_SECONDS;
  };
  const parts = Array.from({ length: count }, () => []);
  const loads = parts.map(() => 0);
  loads[count - 1] = restSeconds;
  const moduleParts = count > 1 ? count - 1 : 1;
  const domainLoads = Array.from({ length: moduleParts }, () => new Map());
  const ordered = [...new Set(modules)].sort((a, b) => weight(b) - weight(a) || (a < b ? -1 : 1));
  for (const module of ordered) {
    const w = weight(module);
    const domain = moduleDomain(module);
    let target = 0;
    let bestProjected = Infinity;
    let bestLoad = Infinity;
    let bestDomain = Infinity;
    for (let i = 0; i < moduleParts; i += 1) {
      const dLoad = domainLoads[i].get(domain) || 0;
      const projected = Math.max((loads[i] + w) / DOMAIN_BALANCE_SLOTS, dLoad + w);
      if (projected < bestProjected
          || (projected === bestProjected && (loads[i] < bestLoad
              || (loads[i] === bestLoad && dLoad < bestDomain)))) {
        target = i;
        bestProjected = projected;
        bestLoad = loads[i];
        bestDomain = dLoad;
      }
    }
    parts[target].push(module);
    loads[target] += w;
    domainLoads[target].set(domain, (domainLoads[target].get(domain) || 0) + w);
  }
  return { parts, loads };
}

/** A predicate: does `module` run in the part `value` names? Always true without a part. */
export function partFilter(value, durations, root = ROOT) {
  const part = parsePart(value);
  if (!part) return () => true;
  const known = pythonModules(root);
  const mine = new Set(assign(known, durations, part.count).parts[part.index - 1]);
  const all = new Set(known);
  // A module outside the tier directories is in no part's list: the last part runs it.
  return (module) => mine.has(module) || (part.index === part.count && !all.has(module));
}
