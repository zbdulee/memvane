#!/usr/bin/env node
// The focused checks a change needs, from the files it changes.
//
//   node scripts/affected_tests.mjs --plan [--json] [options]   print the selection and why
//   node scripts/affected_tests.mjs [--fail-fast] [options]      run it under the development guard
//   options: --base <ref> (default origin/main)
//            --mode worktree  merge-base of base and HEAD .. working tree, plus untracked files (default)
//            --mode commit    merge-base .. HEAD only; refused (plan and run) when tracked changes
//                             are not committed or untracked files lie under a checked tree
//            --no-untracked   worktree mode without untracked files
//            --files <a,b>    these paths instead of git (a non-empty list)
//            --root <dir>
//
// Each changed file is classified (classifyChange):
//   full     shared test infrastructure, guard and structure rules, package and
//            plugin manifests, root package __init__ files, unclassified paths:
//            every domain runner and every standalone test file
//   product  a domain of tests/structure/context-map.json, or the pseudo-domains
//            entry, hermes_adapter, hooks, skills (locks/ belongs to provider, ui/ to ui)
//   test     a file under memvane/<domain>/tests/ or tests/
//   docs     a Markdown file
//   none     repository data and lint configuration (.memvane/, LICENSE, ruff.toml, ...)
//   tool     another scripts/ or .github/ file
//
// References come from scripts/affected_refs.py. The affected domains are the
// changed product domains, every domain whose product code names a changed path,
// every domain whose product code has an unresolved dynamic import, and every
// domain that reaches one of those through imports or memvane module paths.
// A test file runs when the reference closure of its test code (the runner's
// whole memvane/<domain>/tests/ tree, or a standalone file, with the helpers
// and scripts they name) contains a changed file, reaches an affected domain,
// names a changed path (a path, a directory, or a relative fragment of it), or
// has an unresolved dynamic import. A change under memvane/<domain>/tests/
// always runs that domain's runner. Repository-wide guards (REPO_GUARDS) run
// for the kinds of change they inspect; a deleted file runs the link check; a
// changed or deleted test file name runs the suite-structure checks.
//
// The plan widens to every test file when the scanner could not parse a source
// file, or when a changed file is accounted for by no rule above (a test
// helper no test reaches, a script no test names). It is refused when a
// context of the map has no runner or a runner no context.
//
// The run mode packs the selection into `npm run test:focused` batches of at
// most FILL x 900 s by recorded duration (tests/support/durations.json); a file
// estimated above 900 s runs alone in `npm run test:focused:long` (1,800 s).
// A standalone file has no record and counts REST_SECONDS / count. Batches run
// one at a time, without an inherited part filter, and a batch passes only
// with a `passed` guard result, exit 0 without a signal and a passing result
// row for every Python module of its runners. `refused` + `development_job_busy` waits and
// retries; any other ending is final and the run exits with the first failed
// step's own exit code. `npm run test:guard-unit` runs when the guard or its
// unit tests change.
import { spawn, spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, realpathSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { DEFAULT_SECONDS, REST_SECONDS, runnerFiles, standaloneTestFiles } from '../tests/support/parts.mjs';
import { testModules } from '../tests/support/runner.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');

export const FOCUSED_SECONDS = 900;
export const LONG_SECONDS = 1800;
// Share of the focused limit that the recorded durations of a batch of several files may fill.
export const FILL = 0.8;
export const BUSY_RETRY_SECONDS = 60;
// How long the run mode reads a step's stdout after npm exits (a descendant may hold the pipe).
export const DRAIN_SECONDS = 10;

// Changes that reach every test: the runner, guard, structure rules, manifests and package roots.
const FULL_PREFIXES = [
  'tests/support/', 'tests/__init__.py', 'scripts/development_guard.py', 'scripts/test_part.mjs',
  'package.json', 'package-lock.json', 'plugin.json', 'plugin.yaml', '.claude-plugin/',
  '.codex-plugin/', '.agents/', '__init__.py', 'memvane/__init__.py',
];
// Changes no node test reads: repository data and lint or quality configuration.
const NONE_PREFIXES = [
  '.memvane/', 'LICENSE', '.gitignore', '.gitattributes', 'ruff.toml', 'requirements-quality.txt',
];
// Maintenance files that no focused check reads, and what verifies them instead. The
// structure test keeps this list free of files a test names.
export const MAINTENANCE = {
  'scripts/code_quality.mjs': 'npm run quality',
  'scripts/code-quality-baseline.json': 'npm run quality',
  'scripts/synthetic-memory-calibration.mjs': 'an explicit calibration run',
};
// Product files outside memvane/ and the domain that owns them.
const PSEUDO_DOMAINS = [
  ['entry/', 'entry'], ['hermes_adapter/', 'hermes_adapter'], ['hooks/', 'hooks'], ['skills/', 'skills'],
  // memvane/provider/embed_runtime.py reads locks/laya-embed-runtime.
  ['locks/', 'provider'],
  // memvane/ui serves the built ui/dist.
  ['ui/', 'ui'],
];
// Dynamic imports whose module names are string literals the scanner already reads:
// `{ "<file>": { "calls": <count>, "reason": "..." } }`. An entry covers exactly that
// many dynamic calls; a file with more or fewer is unresolved again.
export const DYNAMIC_RESOLVED = JSON.parse(readFileSync(resolve(ROOT, 'scripts', 'affected-dynamic.json'), 'utf8'));
// Env-gated test files: they skip in a focused run, so the plan lists them apart.
export const GATED = {
  'tests/e2e/onboarding-real.test.mjs': 'real model only (QMD_REAL_MODEL_TESTS=1, npm run dev:guard -- --kind model-test)',
  'tests/e2e/sync-profile-scale.test.mjs': 'scale profile only (npm run test:scale)',
  'memvane/resident/tests/resident-model-smoke.test.mjs': 'real model only (QMD_REAL_MODEL_TESTS=1)',
};
const SUITE_STRUCTURE = ['tests/structure/affected-tests.test.mjs', 'tests/structure/test-parts.test.mjs', 'tests/structure/static.test.mjs'];
// Repository-wide guards and the kinds of change they inspect.
export const REPO_GUARDS = [
  ['tests/structure/static.test.mjs', (c) => c.kind === 'docs' || c.path.endsWith('.py') && (c.kind === 'product' || c.kind === 'test'),
    'structure guards read every product and test Python module and the documents'],
  ['tests/structure/doc-links.test.mjs', (c) => c.kind === 'docs' || c.deleted, 'Markdown links and their targets'],
  ['tests/structure/test-timing.test.mjs', (c) => c.kind === 'test' && c.path.endsWith('.py'), 'time allowlist of Python test files'],
  ['tests/memvane-naming-guard.test.mjs', (c) => c.kind === 'docs' || c.kind === 'product', 'product name in tracked user-facing files'],
  ['tests/structure/release-smoke.test.mjs', (c) => c.kind === 'product', 'release smoke names stay out of product files'],
  // The guard greps every tracked .py and .mjs file outside a tests directory.
  ['tests/structure/learning-state.test.mjs', (c) => /\.(py|mjs)$/.test(c.path) && !c.path.split('/').includes('tests'),
    'only tests and the renderer name the learning state model'],
  // The test lists skills/ and reads the root and docs/dev/contexts documents.
  ['tests/manual-skills.test.mjs', (c) => c.path.startsWith('skills/') || c.path.startsWith('docs/dev/contexts/')
    || c.kind === 'docs' && !c.path.includes('/'), 'the manual skills and the operator documents'],
  ['tests/oss-launch-readiness.test.mjs', (c) => c.path.startsWith('.github/') || c.kind === 'docs' && !c.path.includes('/'),
    'repository documents and workflow'],
  ...SUITE_STRUCTURE.map((file) => [file, (c) => c.path.endsWith('.test.mjs') && (c.deleted || c.path.endsWith('/run.test.mjs')),
    'the set of test files and domain runners']),
];
const GUARD_UNIT = (c) => c.path === 'scripts/development_guard.py' || c.path.startsWith('tests/guard/');

const startsWithAny = (path, prefixes) => prefixes.some((p) => path === p || p.endsWith('/') && path.startsWith(p));
const isTestFile = (file) => file.startsWith('tests/') || /^memvane\/.+\/tests\//.test(file);
// The harness that finds and runs the whole suite (runner, parts, guard) names the whole tree;
// a change to it widens to every test (FULL_PREFIXES), so closures do not pass through it.
// Other shared helpers (temp, timing, wiki_trust and the Python helpers) stay in closures.
export const HARNESS = ['tests/support/runner.mjs', 'tests/support/parts.mjs', 'scripts/development_guard.py', 'scripts/test_part.mjs'];
const isHarness = (file) => HARNESS.includes(file);
const isHelperFile = (file) => (isTestFile(file) || file.startsWith('scripts/')) && !isHarness(file);
const runnerDir = (runner) => runner.slice(0, -'run.test.mjs'.length);

/** Context names of the map, longest first (`wiki/card` before `wiki`). */
export function contextNames(contextMap) {
  return Object.keys(contextMap.contexts).sort((a, b) => b.length - a.length || (a < b ? -1 : 1));
}

/** The context owning `memvane/<...>` path segments, or null. */
function contextOf(segments, contexts) {
  const rest = segments.join('/');
  return contexts.find((c) => rest === c || rest.startsWith(`${c}/`)) || null;
}

/** `{ kind, path, domain?, reason? }` for one changed file. */
export function classifyChange(path, contexts) {
  const change = (kind, extra = {}) => ({ kind, path, ...extra });
  if (startsWithAny(path, FULL_PREFIXES)) return change('full', { reason: 'shared test, guard or manifest base' });
  if (path.startsWith('tests/structure/')) {
    return path.endsWith('.test.mjs') ? change('test') : change('full', { reason: 'structure rule' });
  }
  if (startsWithAny(path, NONE_PREFIXES)) return change('none');
  if (path.startsWith('memvane/')) {
    const segments = path.split('/').slice(1);
    const domain = contextOf(segments, contexts);
    if (!domain) return change('full', { reason: 'memvane path outside every context of tests/structure/context-map.json' });
    if (segments[domain.split('/').length] === 'tests') return change('test', { domain });
    return path.endsWith('.md') ? change('docs', { domain }) : change('product', { domain });
  }
  if (path.endsWith('.md')) return change('docs');
  if (path.startsWith('tests/')) return change('test');
  if (path.startsWith('scripts/') || path.startsWith('.github/')) return change('tool');
  const pseudo = PSEUDO_DOMAINS.find(([prefix]) => path.startsWith(prefix));
  if (pseudo) return change('product', { domain: pseudo[1] });
  return change('full', { reason: 'unclassified path' });
}

/** The domain a reference names (`memvane.store.api`, `hooks/run-hook`), or null. */
export function refDomain(ref, contexts) {
  const segments = ref.includes('/') ? ref.split('/') : ref.split('.');
  if (segments[0] === 'memvane') {
    const domain = contextOf(segments.slice(1), contexts);
    return domain && segments[domain.split('/').length + 1] !== 'tests' ? domain : null;
  }
  const pseudo = PSEUDO_DOMAINS.find(([prefix]) => `${segments[0]}/` === prefix);
  return pseudo ? pseudo[1] : null;
}

/**
 * Does path ref `ref` name `path`: the path itself (a root file name too), a
 * directory above it, or a relative fragment ending it.
 */
export function namesPath(ref, path) {
  if (path === ref) return true;
  return ref.includes('/') && (path.startsWith(`${ref}/`) || path.endsWith(`/${ref}`));
}

/**
 * The affected domains. A module reference (import, dotted name, memvane path)
 * and a path a process entry point runs are domain edges followed transitively:
 * text product files (hooks/run-hook runs entry/run.py) and the Python of the
 * entry points themselves (entry/, hermes_adapter/, skills/: entry/setup.py
 * runs its sibling run.py, hermes_adapter/core_bridge.py runs entry/run.py).
 * A path outside memvane/ in memvane/ Python (a hook command it installs or
 * recognises, a script it names) counts only when that path itself changed.
 */
export function affectedDomains(changes, scan, contexts, openDomains = new Set()) {
  const users = new Map();
  const seeds = new Set(changes.filter((c) => c.kind === 'product').map((c) => c.domain));
  if (seeds.size) for (const domain of openDomains) seeds.add(domain);
  for (const [file, fileRefs] of Object.entries(scan.refs)) {
    const owner = classifyChange(file, contexts);
    if (owner.kind !== 'product') continue;
    const fileLevel = file.endsWith('.py') && file.startsWith('memvane/');
    for (const ref of fileRefs) {
      if (fileLevel && ref.includes('/') && !ref.startsWith('memvane/')) {
        if (changes.some((c) => namesPath(ref, c.path))) seeds.add(owner.domain);
        continue;
      }
      const target = refDomain(ref, contexts);
      if (!target || target === owner.domain) continue;
      if (!users.has(target)) users.set(target, new Set());
      users.get(target).add(owner.domain);
    }
  }
  const affected = new Set(seeds);
  const todo = [...affected];
  while (todo.length) {
    for (const user of users.get(todo.pop()) || []) {
      if (!affected.has(user)) {
        affected.add(user);
        todo.push(user);
      }
    }
  }
  return affected;
}

/** Helper files a reference names: a path, a directory prefix or fragment, or a dotted `tests`/`memvane` module. */
function resolveRef(ref, files) {
  if (ref.includes('/')) return files.filter((f) => namesPath(ref, f));
  const base = ref.split('.').join('/');
  return files.filter((f) => f === `${base}.py` || f === `${base}/__init__.py`);
}

/** `{ files, refs }`: the helper files reachable from `start` through references, and all their refs. */
function testClosure(start, refs, helpers) {
  const files = new Set(start);
  const allRefs = new Set();
  const todo = [...start];
  while (todo.length) {
    for (const ref of refs[todo.pop()] || []) {
      allRefs.add(ref);
      for (const file of resolveRef(ref, helpers)) {
        // Another test file a test names (a fixture path, a guard input) does not run inside it.
        if (!files.has(file) && !file.endsWith('.test.mjs')) {
          files.add(file);
          todo.push(file);
        }
      }
    }
  }
  return { files, refs: allRefs };
}

/**
 * Why a test group with closure `closure` runs for this change, or null. A path
 * to a process entry point the group runs (entry/, hooks/, hermes_adapter/,
 * skills/) reaches that entry point's domain, and the entry point reaches every
 * domain it dispatches to: the group runs whenever one of those is affected.
 */
function groupReason(closure, ctx) {
  const { changes, affected, contexts, dynamic, productChanged } = ctx;
  for (const change of changes) {
    if (closure.files.has(change.path)) return `contains ${change.path}`;
  }
  for (const ref of closure.refs) {
    const domain = refDomain(ref, contexts);
    if (!domain || !affected.has(domain)) continue;
    return `reaches affected domain ${domain} (${ref})`;
  }
  for (const change of changes) {
    for (const ref of closure.refs) {
      if (namesPath(ref, change.path)) return `names ${change.path} (${ref})`;
    }
  }
  if (productChanged) {
    const open = [...closure.files].find((f) => dynamic.has(f));
    if (open) return `unresolved dynamic import in ${open}`;
  }
  return null;
}

/** Python modules a domain runner starts: its `tiers` (default unit, integration). */
export function runnerModules(runner, root = ROOT) {
  let tiers = ['unit', 'integration'];
  try {
    const match = /tiers:\s*\[([^\]]*)\]/.exec(readFileSync(join(root, runner), 'utf8'));
    if (match) tiers = [...match[1].matchAll(/['"]([a-z]+)['"]/g)].map((m) => m[1]);
  } catch {
    return [];
  }
  const dir = runnerDir(runner);
  return tiers.flatMap((tier) => testModules(join(root, dir, tier), root)).map((f) => f.split('\\').join('/')).sort();
}

/** Seconds of a runner (its Python modules, serial) or a standalone test file. */
export function estimateSeconds(file, durations, modules, standaloneCount) {
  if (!file.endsWith('/run.test.mjs')) return Math.round(REST_SECONDS / Math.max(1, standaloneCount));
  return Math.round(modules.reduce((sum, m) => sum + (Number.isFinite(durations[m]) ? durations[m] : DEFAULT_SECONDS), 0));
}

/**
 * Batches of `{ script, files, seconds }`. A file above 900 s runs alone on the
 * long limit; other files are packed first-fit decreasing up to FILL x 900 s, and
 * a file between that fill and 900 s runs alone on the focused limit.
 */
export function packBatches(tests) {
  const fill = FOCUSED_SECONDS * FILL;
  const batches = [];
  for (const t of [...tests].sort((a, b) => b.seconds - a.seconds || (a.file < b.file ? -1 : 1))) {
    if (t.seconds > FOCUSED_SECONDS) {
      batches.push({ script: 'test:focused:long', files: [t.file], seconds: t.seconds,
        ...(t.seconds > LONG_SECONDS * FILL ? { warning: 'recorded duration near the 1,800 s limit' } : {}) });
      continue;
    }
    const open = batches.find((b) => b.script === 'test:focused' && b.seconds + t.seconds <= fill);
    if (open) {
      open.files.push(t.file);
      open.seconds += t.seconds;
    } else {
      batches.push({ script: 'test:focused', files: [t.file], seconds: t.seconds });
    }
  }
  return batches;
}

/** Problems that make the plan incomplete: contexts without a runner, runners without a context. */
export function planErrors(contextMap, runners) {
  const contexts = new Set(Object.keys(contextMap.contexts));
  const domains = new Set(runners.map((r) => r.slice('memvane/'.length, -'/tests/run.test.mjs'.length)));
  return [
    ...[...contexts].filter((c) => !domains.has(c)).sort().map((c) => `context ${c} has no memvane/${c}/tests/run.test.mjs`),
    ...[...domains].filter((d) => !contexts.has(d)).sort().map((d) => `runner memvane/${d}/tests/run.test.mjs has no context`),
  ];
}

function selectNarrow(ctx, inputs, select) {
  const { changes, refsAll } = ctx;
  const { runners, standalone } = inputs;
  const helpers = Object.keys(refsAll).filter(isHelperFile);
  const closures = new Map();
  for (const runner of runners) {
    const dir = runnerDir(runner);
    const owned = changes.find((c) => c.path.startsWith(dir));
    const closure = testClosure([...helpers.filter((f) => f.startsWith(dir)), runner], refsAll, helpers);
    closures.set(runner, closure);
    const reason = owned ? `owns ${owned.path}` : groupReason(closure, ctx);
    if (reason) {
      select(runner, reason);
      for (const file of standalone.filter((f) => f.startsWith(dir))) select(file, `with ${runner}`);
    }
  }
  for (const [file, when, why] of REPO_GUARDS) {
    const hit = changes.find(when);
    if (hit) select(file, `${why} (${hit.path})`);
  }
  for (const file of standalone) {
    if (/^memvane\/.+\/tests\//.test(file)) continue;
    const closure = testClosure([file], refsAll, helpers);
    closures.set(file, closure);
    const reason = groupReason(closure, ctx);
    if (reason) select(file, reason);
  }
  return closures;
}

/** Why a change no rule accounts for widens the plan, or null when the selection covers it. */
function unaccounted(change, closures, runners, selected) {
  if (['full', 'none', 'product', 'docs'].includes(change.kind)) return null;
  if (change.kind === 'test' && change.domain) {
    return runners.some((r) => change.path.startsWith(runnerDir(r))) ? null : `${change.path}: domain tests without a runner`;
  }
  if (change.path.endsWith('.test.mjs') || change.path.startsWith('.github/') || change.path.startsWith('tests/guard/')) return null;
  if (MAINTENANCE[change.path]) return null;
  const reached = [...closures].some(([file, c]) => selected.has(file)
    && (c.files.has(change.path) || [...c.refs].some((ref) => namesPath(ref, change.path))));
  return reached ? null : `${change.path}: no test reaches or names it`;
}

/** The plan for `changed` files: `{ scope, widen, changes, affected, tests, skipped, batches, commands, notes, errors }`. */
export function plan({ changed, scan, contextMap, durations, runners, standalone, root = ROOT, exists = () => true }) {
  const contexts = contextNames(contextMap);
  const changes = [...new Set(changed)].sort().map((p) => ({ ...classifyChange(p, contexts), ...(exists(p) ? {} : { deleted: true }) }));
  const calls = scan.dynamicCalls || {};
  const dynamic = new Set(scan.dynamic.filter((f) => !DYNAMIC_RESOLVED[f] || DYNAMIC_RESOLVED[f].calls !== calls[f]));
  const openDomains = new Set([...dynamic].map((f) => classifyChange(f, contexts)).filter((c) => c.kind === 'product').map((c) => c.domain));
  const productChanged = changes.some((c) => c.kind === 'product');
  const affected = affectedDomains(changes, scan, contexts, openDomains);
  const ctx = { changes, affected, contexts, dynamic, productChanged, refsAll: scan.refs };
  const selected = new Map();
  const select = (file, reason) => selected.has(file) || selected.set(file, reason);
  const closures = selectNarrow(ctx, { runners, standalone }, select);
  const widen = [
    ...changes.filter((c) => c.kind === 'full').map((c) => `${c.path} (${c.reason})`),
    ...scan.unparsed.map((u) => `${u.file}: the scanner could not parse it (${u.error})`),
    ...changes.map((c) => unaccounted(c, closures, runners, selected)).filter(Boolean),
  ];
  if (widen.length) {
    for (const file of [...runners, ...standalone]) select(file, `full: ${widen[0]}`);
  }
  const tests = [];
  const skipped = [];
  for (const file of [...runners, ...standalone]) {
    if (!selected.has(file)) continue;
    if (GATED[file]) {
      skipped.push({ file, reason: GATED[file] });
      continue;
    }
    const modules = file.endsWith('/run.test.mjs') ? runnerModules(file, root) : [];
    tests.push({ file, reason: selected.get(file), seconds: estimateSeconds(file, durations, modules, standalone.length), modules });
  }
  const commands = changes.some(GUARD_UNIT) ? [{ script: 'test:guard-unit', reason: 'the guard or its unit tests changed' }] : [];
  const notes = changes.filter((c) => MAINTENANCE[c.path]).map((c) => `${c.path}: not a focused check (${MAINTENANCE[c.path]})`);
  return {
    scope: widen.length ? 'full' : 'selected',
    widen,
    changes,
    affected: [...affected].sort(),
    tests,
    skipped,
    batches: packBatches(tests),
    commands,
    notes,
    errors: planErrors(contextMap, runners),
  };
}

function git(root, args) {
  const r = spawnSync('git', ['-C', root, ...args], { encoding: 'utf8', maxBuffer: 64 << 20 });
  if (r.status !== 0) throw new Error(`git ${args.join(' ')}: ${(r.stderr || '').trim()}`);
  return r.stdout;
}
const nulList = (text) => text.split('\0').filter(Boolean);
// Paths the scanner or a test reads from the working tree: source, tests, documents and data trees.
const CHECKED_TOPS = ['memvane/', 'entry/', 'hermes_adapter/', 'hooks/', 'skills/', 'scripts/', 'tests/', 'docs/', 'locks/', 'ui/'];
const readByChecks = (file) => CHECKED_TOPS.some((top) => file.startsWith(top));

/** `{ files, input }`: the changed paths for `mode` and the revisions they come from. */
export function changedFiles(root, { base = 'origin/main', mode = 'worktree', untracked = true } = {}) {
  const baseSha = git(root, ['rev-parse', '--verify', `${base}^{commit}`]).trim();
  const head = git(root, ['rev-parse', '--verify', 'HEAD']).trim();
  const mergeBase = git(root, ['merge-base', baseSha, head]).trim();
  const range = mode === 'commit' ? [mergeBase, head] : [mergeBase];
  const files = new Set(nulList(git(root, ['diff', '-z', '--name-only', '--no-renames', ...range])));
  if (mode === 'worktree' && untracked) {
    for (const f of nulList(git(root, ['ls-files', '-z', '--others', '--exclude-standard']))) files.add(f);
  }
  const dirty = nulList(git(root, ['status', '-z', '--porcelain=v1', '--untracked-files=no'])).length > 0;
  const stray = nulList(git(root, ['ls-files', '-z', '--others', '--exclude-standard'])).filter(readByChecks).sort();
  return { files: [...files].sort(), input: { mode, base, baseSha, mergeBase, head, dirty, stray, untracked: mode === 'worktree' && untracked } };
}

/** Why `input` cannot stand for HEAD in commit mode (the scan and the run read the working tree), or null. */
export function commitInputProblem(input) {
  if (input.mode !== 'commit') return null;
  if (input.dirty) return 'tracked changes are not committed';
  if (input.stray.length) return `untracked files the scan or the tests read: ${input.stray.slice(0, 5).join(', ')}${input.stray.length > 5 ? ', ...' : ''}`;
  return null;
}

/** `{ refs, unparsed, dynamic }` from scripts/affected_refs.py for `root`. */
export function scanRefs(root) {
  const r = spawnSync('python3', ['-B', resolve(ROOT, 'scripts', 'affected_refs.py'), '--root', root],
    { encoding: 'utf8', maxBuffer: 64 << 20 });
  if (r.status !== 0) throw new Error(`affected_refs.py: ${r.stderr || r.status}`);
  return JSON.parse(r.stdout);
}

/** The plan for the files changed under `root` (or the given `files`), with the input it used. */
export function planFor(root, { base = 'origin/main', mode = 'worktree', files = null, untracked = true } = {}) {
  const found = files ? { files, input: { mode: 'files' } } : changedFiles(root, { base, mode, untracked });
  const durationsPath = resolve(root, 'tests', 'support', 'durations.json');
  return {
    input: found.input,
    ...plan({
      changed: found.files,
      scan: scanRefs(root),
      contextMap: JSON.parse(readFileSync(resolve(root, 'tests', 'structure', 'context-map.json'), 'utf8')),
      durations: existsSync(durationsPath) ? JSON.parse(readFileSync(durationsPath, 'utf8')) : {},
      runners: runnerFiles(root),
      standalone: standaloneTestFiles(root),
      root,
      exists: (p) => existsSync(join(root, p)),
    }),
  };
}

function formatPlan(result) {
  const i = result.input || {};
  const lines = [i.mode === 'files' ? 'input: --files'
    : `input: ${i.mode} base ${i.base} ${i.baseSha?.slice(0, 12)} merge-base ${i.mergeBase?.slice(0, 12)} head ${i.head?.slice(0, 12)}`
      + `${i.dirty ? ' (tracked changes not committed)' : ''}${i.untracked ? ' + untracked' : ''}`
      + `${i.mode === 'commit' && i.stray?.length ? ` (${i.stray.length} untracked files under checked trees)` : ''}`];
  lines.push(`scope: ${result.scope}`);
  for (const w of result.widen) lines.push(`  widened: ${w}`);
  lines.push('changed:');
  for (const c of result.changes) {
    lines.push(`  ${c.kind.padEnd(7)} ${c.path}${c.domain ? ` [${c.domain}]` : ''}${c.deleted ? ' (deleted)' : ''}${c.reason ? ` (${c.reason})` : ''}`);
  }
  lines.push(`affected domains: ${result.affected.join(', ') || '-'}`, `tests (${result.tests.length}):`);
  for (const t of result.tests) lines.push(`  ${t.file}  ~${t.seconds}s  ${t.reason}`);
  for (const s of result.skipped) lines.push(`  skipped ${s.file}: ${s.reason}`);
  lines.push('batches:');
  result.batches.forEach((b, n) => lines.push(`  ${n + 1}. npm run ${b.script} -- ${b.files.join(' ')}  (~${b.seconds}s)${b.warning ? ` ! ${b.warning}` : ''}`));
  for (const c of result.commands) lines.push(`  + npm run ${c.script}  (${c.reason})`);
  for (const note of result.notes) lines.push(`note: ${note}`);
  for (const error of result.errors) lines.push(`error: ${error}`);
  return `${lines.join('\n')}\n`;
}

function guardLine(line) {
  if (!line.includes('"guardResult"')) return null;
  try {
    const value = JSON.parse(line);
    return value && value.guardResult === 1 ? value : null;
  } catch {
    // Not a result line: a test's own output that mentions the marker.
    return null;
  }
}

/** The last `guardResult` JSON line of `text`, or null. */
export function lastGuardResult(text) {
  let found = null;
  for (const line of text.split('\n')) found = guardLine(line) || found;
  return found;
}

/** The environment of a batch: no inherited part, scale, slot or concurrency setting; module rows to `resultsPath`. */
export function focusedEnv(env, resultsPath) {
  const child = { ...env, MEMVANE_TEST_RESULTS: resultsPath };
  for (const name of ['MEMVANE_TEST_PART', 'MEMVANE_SCALE_TESTS', 'MEMVANE_MODULE_SLOT_SOCKET',
    'MEMVANE_MODULE_SLOT_BUDGET', 'MEMVANE_TEST_CONCURRENCY', 'MEMVANE_MODULE_CONCURRENCY']) {
    delete child[name];
  }
  return child;
}

/** Runner modules of `tests` without a passing result row in `rowsText`. */
export function missingModules(tests, rowsText) {
  const passed = new Set();
  for (const line of rowsText.split('\n')) {
    try {
      const row = JSON.parse(line);
      if (row && row.status === 'pass') passed.add(row.module);
    } catch {
      // A partial line of an interrupted write is not a pass.
    }
  }
  return tests.flatMap((t) => t.modules || []).filter((m) => !passed.has(m));
}

/**
 * Run a command; resolve `{ code, signal, result }` once it exits and its stdout
 * closes, or DRAIN_SECONDS after the exit when a descendant still holds the pipe.
 */
export function runCommand(command, args, { cwd, env, drainSeconds = DRAIN_SECONDS, echo = true, write = (chunk) => process.stdout.write(chunk) }) {
  return new Promise((done, fail) => {
    const child = spawn(command, args, { cwd, env, stdio: ['ignore', 'pipe', 'inherit'] });
    let result = null;
    let pending = '';
    let settled = false;
    child.stdout.on('data', (chunk) => {
      if (echo) write(chunk);
      const lines = (pending + chunk).split('\n');
      pending = lines.pop();
      for (const line of lines) result = guardLine(line) || result;
    });
    child.on('error', fail);
    child.on('exit', (code, signal) => {
      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        result = guardLine(pending) || result;
        child.stdout.destroy();
        done({ code, signal, result });
      };
      const timer = setTimeout(finish, drainSeconds * 1000);
      if (child.stdout.closed) finish();
      else child.stdout.once('close', finish);
    });
  });
}

/** The exit code of a finished process: its own code, or 1 for a signal or a missing code. */
const exitCode = (outcome) => (outcome.signal || outcome.code == null ? 1 : outcome.code);

/**
 * The outcome of one finished guard step: passed only with a `passed` result,
 * exit 0 without a signal, and every runner module recorded. A failed step keeps
 * the guard's status and reason and the process's own exit code; a `passed`
 * result from a process that then exits non-zero or by a signal is `failed`.
 */
export function judgeBatch(outcome, tests, rowsText) {
  const r = outcome.result;
  const code = exitCode(outcome);
  const exited = outcome.signal ? `signal ${outcome.signal}` : `exit ${outcome.code}`;
  if (!r) return { status: 'no_guard_result', reason: exited, code: code || 1 };
  if (r.status !== 'passed') return { status: r.status, reason: r.reason, code: code || 1 };
  if (code !== 0) return { status: 'failed', reason: `guard passed, then ${exited}`, code };
  const missing = missingModules(tests, rowsText);
  if (missing.length) return { status: 'incomplete', reason: `${missing.length} runner modules without a passing result (${missing[0]})`, code: 1 };
  return { status: 'passed', code: 0 };
}

/** The command of a batch: `npm run <script> -- <files>`. */
const npmStep = (script, files = []) => ['npm', ['run', '--silent', script, ...(files.length ? ['--', ...files] : [])]];

async function runBatch(root, batch, tests, step, log) {
  const dir = mkdtempSync(join(tmpdir(), 'memvane-affected-'));
  const rows = join(dir, 'module-results.jsonl');
  const mine = tests.filter((t) => batch.files.includes(t.file));
  try {
    for (;;) {
      rmSync(rows, { force: true });
      const [command, args] = step(batch.script, batch.files);
      const outcome = await runCommand(command, args, { cwd: root, env: focusedEnv(process.env, rows), write: log });
      const r = outcome.result;
      if (r && r.status === 'refused' && r.reason === 'development_job_busy') {
        log(`[affected] guard busy; retrying in ${BUSY_RETRY_SECONDS}s\n`);
        await new Promise((ok) => setTimeout(ok, BUSY_RETRY_SECONDS * 1000));
        continue;
      }
      return judgeBatch(outcome, mine, existsSync(rows) ? readFileSync(rows, 'utf8') : '');
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

/**
 * Run the batches and commands of `result` one at a time; the exit code of the
 * first failed step, or 0. `step(script, files)` gives the command (default npm)
 * and `log` receives the steps' output and the summary (default stdout).
 */
export async function runPlan(root, result, { failFast = false, step: runStep = npmStep, log = (text) => process.stdout.write(text) } = {}) {
  const outcomes = [];
  const steps = [...result.batches.map((b) => ({ batch: b })), ...result.commands.map((c) => ({ command: c }))];
  for (const [i, step] of steps.entries()) {
    const label = step.batch ? `npm run ${step.batch.script} -- ${step.batch.files.join(' ')}` : `npm run ${step.command.script}`;
    log(`\n[affected] step ${i + 1}/${steps.length}: ${label}\n`);
    let outcome;
    if (step.batch) {
      outcome = await runBatch(root, step.batch, result.tests, runStep, log);
    } else {
      const [command, args] = runStep(step.command.script);
      const r = await runCommand(command, args, { cwd: root, env: process.env, write: log });
      const code = exitCode(r);
      outcome = code === 0 ? { status: 'passed', code } : { status: 'failed', reason: r.signal ? `signal ${r.signal}` : undefined, code };
    }
    outcomes.push({ step: i + 1, label, ...outcome });
    if ((outcome.status !== 'passed' || outcome.code !== 0) && failFast) break;
  }
  log('\n[affected] summary\n');
  for (const o of outcomes) log(`  ${o.step}. ${o.status}${o.reason ? ` (${o.reason})` : ''} exit ${o.code}: ${o.label}\n`);
  const failed = outcomes.find((o) => o.status !== 'passed' || o.code !== 0);
  return failed ? failed.code || 1 : 0;
}

export function parseArgs(argv) {
  const args = { plan: false, json: false, base: 'origin/main', mode: 'worktree', files: null, root: ROOT, untracked: true, failFast: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--plan') args.plan = true;
    else if (a === '--json') args.json = true;
    else if (a === '--fail-fast') args.failFast = true;
    else if (a === '--no-untracked') args.untracked = false;
    else if (a === '--base') args.base = argv[++i];
    else if (a === '--mode') args.mode = argv[++i];
    else if (a === '--root') args.root = resolve(argv[++i]);
    else if (a === '--files') args.files = String(argv[++i] || '').split(',').filter(Boolean);
    else throw new Error(`unknown argument: ${a}`);
  }
  if (!['worktree', 'commit'].includes(args.mode)) throw new Error(`--mode must be worktree or commit, not ${args.mode}`);
  if (args.files && args.files.length === 0) throw new Error('--files needs at least one path');
  if (!args.base) throw new Error('--base needs a ref');
  return args;
}

function isMain() {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(resolve(process.argv[1])) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
}

if (isMain()) {
  let args;
  try {
    args = parseArgs(process.argv.slice(2));
  } catch (err) {
    process.stderr.write(`${err.message}\nusage: node scripts/affected_tests.mjs [--plan] [--json] [--base <ref>] [--mode worktree|commit] [--files a,b] [--root dir] [--no-untracked] [--fail-fast]\n`);
    process.exit(2);
  }
  const result = planFor(args.root, args);
  process.stdout.write(args.plan && args.json ? `${JSON.stringify(result, null, 1)}\n` : formatPlan(result));
  if (result.errors.length) {
    process.stderr.write('[affected] the plan is incomplete; fix the errors above\n');
    process.exit(2);
  }
  const problem = commitInputProblem(result.input);
  if (problem) {
    process.stderr.write(`[affected] --mode commit scans and runs the working tree, which differs from HEAD: ${problem}\n`);
    process.exit(2);
  }
  if (args.plan) process.exit(0);
  process.exit(await runPlan(args.root, result, args));
}
