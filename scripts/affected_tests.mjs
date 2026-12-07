#!/usr/bin/env node
// The focused checks a change needs, from the files it changes.
//
//   node scripts/affected_tests.mjs --plan [--base <ref>] [--json]   print the selection and why
//   node scripts/affected_tests.mjs [--base <ref>] [--fail-fast]      run it under the development guard
//   options: --files <a,b,...> (instead of git) --root <dir> --no-untracked
//
// Changed files are `git diff --name-only --no-renames <merge-base of base and HEAD>`
// (committed, staged and unstaged) plus untracked files; the base defaults to origin/main.
//
// Each changed file is classified (classifyChange):
//   full     shared test infrastructure, guard and structure rules, package and
//            plugin manifests, package __init__ files, unclassified paths:
//            every domain runner and every standalone test file
//   product  a domain of tests/structure/context-map.json, or the pseudo-domains
//            entry, hermes_adapter, hooks, skills (locks/ belongs to provider, ui/ to ui)
//   test     a file under memvane/<domain>/tests/ or tests/
//   docs     a Markdown file
//   none     repository data and lint configuration (.memvane/, LICENSE, ruff.toml, ...)
//   tool     another scripts/ file: only the test files that name it
//
// The domain graph is the static reference graph of the product files
// (scripts/affected_refs.py: every import at any depth, import_module and patch
// targets, subprocess paths). The affected domains are the changed product domains
// and every domain that reaches one of them through that graph. A test file runs
// when the reference closure of its test code (the runner's whole
// memvane/<domain>/tests/ tree, or a standalone file and the test helpers it names)
// reaches an affected domain, contains a changed test file, or names a changed path.
// Repository-wide guards (REPO_GUARDS) run for the kinds of change they inspect.
//
// The run mode packs the selection into `npm run test:focused` batches of at
// most FILL x 900 s by recorded duration (tests/support/durations.json); a test
// file estimated above that runs alone in `npm run test:focused:long` (1,800 s).
// Batches run one at a time; the shared focused slot rules of the guard apply.
// Only a `refused` result with `development_job_busy` waits and retries.
import { spawn, spawnSync } from 'node:child_process';
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { DEFAULT_SECONDS, REST_SECONDS, pythonModules, runnerFiles, standaloneTestFiles } from '../tests/support/parts.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');

export const FOCUSED_SECONDS = 900;
export const LONG_SECONDS = 1800;
// Share of a guard's limit that the recorded durations of one batch may fill.
export const FILL = 0.8;
export const BUSY_RETRY_SECONDS = 60;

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
// Product files outside memvane/ and the domain that owns them.
const PSEUDO_DOMAINS = [
  ['entry/', 'entry'], ['hermes_adapter/', 'hermes_adapter'], ['hooks/', 'hooks'], ['skills/', 'skills'],
  // memvane/provider/embed_runtime.py reads locks/laya-embed-runtime (a Path join the scanner does not see).
  ['locks/', 'provider'],
  // memvane/ui serves the built ui/dist.
  ['ui/', 'ui'],
];
// Env-gated test files: they skip in a focused run, so the plan lists them apart.
export const GATED = {
  'tests/e2e/onboarding-real.test.mjs': 'real model only (QMD_REAL_MODEL_TESTS=1, npm run dev:guard -- --kind model-test)',
  'tests/e2e/sync-profile-scale.test.mjs': 'scale profile only (npm run test:scale)',
  'memvane/resident/tests/resident-model-smoke.test.mjs': 'real model only (QMD_REAL_MODEL_TESTS=1)',
};
// Repository-wide guards and the kinds of change they inspect.
export const REPO_GUARDS = [
  ['tests/structure/static.test.mjs', (c) => c.kind === 'docs' || c.path.endsWith('.py') && (c.kind === 'product' || c.kind === 'test'),
    'structure guards read every product and test Python module and the documents'],
  ['tests/structure/doc-links.test.mjs', (c) => c.kind === 'docs', 'Markdown links'],
  ['tests/structure/test-timing.test.mjs', (c) => c.kind === 'test' && c.path.endsWith('.py'), 'time allowlist of Python test files'],
  ['tests/memvane-naming-guard.test.mjs', (c) => c.kind === 'docs' || c.kind === 'product', 'product name in tracked user-facing files'],
  ['tests/structure/release-smoke.test.mjs', (c) => c.kind === 'product', 'release smoke names stay out of product files'],
  ['tests/structure/learning-state.test.mjs', (c) => c.kind === 'product' && c.path.endsWith('.py'), 'no hook path imports the learning state model'],
  ['tests/oss-launch-readiness.test.mjs', (c) => c.path.startsWith('.github/') || c.kind === 'docs' && !c.path.includes('/'),
    'repository documents and workflow'],
];

const startsWithAny = (path, prefixes) => prefixes.some((p) => path === p || p.endsWith('/') && path.startsWith(p));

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
  if (path.endsWith('.md')) return change('docs');
  if (path.startsWith('tests/')) return change('test');
  if (path.startsWith('scripts/')) return change('tool');
  if (path.startsWith('memvane/')) {
    const segments = path.split('/').slice(1);
    const domain = contextOf(segments, contexts);
    if (!domain) return change('full', { reason: 'memvane path outside every context of tests/structure/context-map.json' });
    const inner = segments.slice(domain.split('/').length);
    return inner[0] === 'tests' ? change('test', { domain }) : change('product', { domain });
  }
  const pseudo = PSEUDO_DOMAINS.find(([prefix]) => path.startsWith(prefix));
  if (pseudo) return change('product', { domain: pseudo[1] });
  if (path.startsWith('.github/')) return change('tool');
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

/** Domains that reach a changed domain through the product reference graph (the changed ones included). */
export function affectedDomains(changedDomains, refs, contexts) {
  const users = new Map();
  for (const [file, fileRefs] of Object.entries(refs)) {
    const change = classifyChange(file, contexts);
    if (change.kind !== 'product') continue;
    // A Python file depends on what it imports; a path it names (a script it spawns, a hook
    // command it installs) is a process boundary. Shell and other text files depend on the paths they run.
    const python = file.endsWith('.py');
    for (const ref of fileRefs) {
      if (python && ref.includes('/')) continue;
      const target = refDomain(ref, contexts);
      if (!target || target === change.domain) continue;
      if (!users.has(target)) users.set(target, new Set());
      users.get(target).add(change.domain);
    }
  }
  const affected = new Set(changedDomains);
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

const isTestFile = (file) => file.startsWith('tests/') || /^memvane\/.+\/tests\//.test(file);

/** Files a test reference names: a path (file or directory prefix) or a dotted `tests`/`memvane` module. */
function resolveRef(ref, files) {
  if (ref.includes('/')) return files.filter((f) => f === ref || f.startsWith(`${ref}/`));
  const base = ref.split('.').join('/');
  return files.filter((f) => f === `${base}.py` || f === `${base}/__init__.py`);
}

/** `{ files, refs }`: the test helper files reachable from `start` through references, and all their refs. */
function testClosure(start, refs, testFiles) {
  const files = new Set(start);
  const allRefs = new Set();
  const todo = [...start];
  while (todo.length) {
    for (const ref of refs[todo.pop()] || []) {
      allRefs.add(ref);
      for (const file of resolveRef(ref, testFiles)) {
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

const namesPath = (ref, path) => ref.includes('/') && (path === ref || path.startsWith(`${ref}/`));

/**
 * Why a test group with closure `closure` runs for this change, or null. With
 * `processes` false (a domain runner), a path to entry/, hooks/ or skills/ (a
 * process the test spawns) does not make the group reach that pseudo-domain:
 * such a process dispatches lazily to many domains, and the standalone
 * end-to-end files cover it. The path still selects the group when it names a changed file.
 */
function groupReason(closure, changes, affected, contexts, processes = true) {
  for (const change of changes) {
    if (closure.files.has(change.path)) return `contains ${change.path}`;
  }
  for (const ref of closure.refs) {
    const domain = refDomain(ref, contexts);
    if (!domain || !affected.has(domain)) continue;
    if (!processes && ref.includes('/') && !ref.startsWith('memvane/')) continue;
    return `reaches affected domain ${domain} (${ref})`;
  }
  for (const change of changes) {
    for (const ref of closure.refs) {
      if (namesPath(ref, change.path)) return `names ${change.path}`;
    }
  }
  return null;
}

/** Seconds of a runner (its Python modules, serial) or a standalone test file. */
export function estimateSeconds(file, durations, modules, standaloneCount) {
  if (!file.endsWith('/run.test.mjs')) return Math.round(REST_SECONDS / Math.max(1, standaloneCount));
  const prefix = file.slice(0, -'run.test.mjs'.length);
  return Math.round(modules.filter((m) => m.startsWith(prefix))
    .reduce((sum, m) => sum + (Number.isFinite(durations[m]) ? durations[m] : DEFAULT_SECONDS), 0));
}

/** Batches of `{ script, files, seconds }`: first-fit decreasing within FILL of the focused limit. */
export function packBatches(tests) {
  const fill = FOCUSED_SECONDS * FILL;
  const batches = [];
  for (const t of [...tests].sort((a, b) => b.seconds - a.seconds || (a.file < b.file ? -1 : 1))) {
    if (t.seconds > fill) {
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

/** The plan for `changed` files: `{ scope, changes, affected, tests, skipped, batches, notes }`. */
export function plan({ changed, refs, contextMap, durations, runners, standalone, modules }) {
  const contexts = contextNames(contextMap);
  const changes = [...new Set(changed)].sort().map((p) => classifyChange(p, contexts));
  const full = changes.filter((c) => c.kind === 'full');
  const affected = affectedDomains(changes.filter((c) => c.kind === 'product').map((c) => c.domain), refs, contexts);
  const testFiles = Object.keys(refs).filter(isTestFile);
  const selected = new Map();
  const select = (file, reason) => selected.has(file) || selected.set(file, reason);
  for (const runner of runners) {
    const dir = runner.slice(0, -'run.test.mjs'.length);
    const group = testFiles.filter((f) => f.startsWith(dir));
    const reason = full.length ? `full: ${full[0].path} (${full[0].reason})`
      : groupReason(testClosure([...group, runner], refs, testFiles), changes, affected, contexts, false);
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
    if (selected.has(file) || /^memvane\/.+\/tests\//.test(file)) continue;
    const reason = full.length ? `full: ${full[0].path} (${full[0].reason})`
      : groupReason(testClosure([file], refs, testFiles), changes, affected, contexts);
    if (reason) select(file, reason);
  }
  const all = [...runners, ...standalone];
  const tests = [];
  const skipped = [];
  for (const file of all) {
    if (!selected.has(file)) continue;
    if (GATED[file]) skipped.push({ file, reason: GATED[file] });
    else tests.push({ file, reason: selected.get(file), seconds: estimateSeconds(file, durations, modules, standalone.length) });
  }
  const notes = [];
  for (const c of changes) {
    const named = testFiles.some((f) => refs[f].some((ref) => namesPath(ref, c.path)));
    if (c.kind === 'tool' && c.path.startsWith('scripts/') && !named) {
      notes.push(`${c.path}: no test file names it (a maintenance script outside the suite)`);
    }
    if (c.path === 'scripts/development_guard.py' || c.path.startsWith('tests/guard/')) {
      notes.push(`${c.path}: also npm run test:guard-unit`);
    }
  }
  return {
    scope: full.length ? 'full' : 'selected',
    changes,
    affected: [...affected].sort(),
    tests,
    skipped,
    batches: packBatches(tests),
    notes,
  };
}

function git(root, args) {
  const r = spawnSync('git', ['-C', root, ...args], { encoding: 'utf8', maxBuffer: 64 << 20 });
  if (r.status !== 0) throw new Error(`git ${args.join(' ')}: ${(r.stderr || '').trim()}`);
  return r.stdout.split('\n').map((s) => s.trim()).filter(Boolean);
}

/** Paths changed between the merge base of `base` and HEAD and the working tree, plus untracked files. */
export function changedFiles(root, base, untracked = true) {
  const [mergeBase] = git(root, ['merge-base', base, 'HEAD']);
  const files = new Set(git(root, ['diff', '--name-only', '--no-renames', mergeBase]));
  if (untracked) for (const f of git(root, ['ls-files', '--others', '--exclude-standard'])) files.add(f);
  return [...files].sort();
}

/** `{ file: [ref, ...] }` from scripts/affected_refs.py for `root`. */
export function scanRefs(root) {
  const r = spawnSync('python3', ['-B', resolve(ROOT, 'scripts', 'affected_refs.py'), '--root', root],
    { encoding: 'utf8', maxBuffer: 64 << 20 });
  if (r.status !== 0) throw new Error(`affected_refs.py: ${r.stderr || r.status}`);
  return JSON.parse(r.stdout);
}

/** The plan for the files changed under `root` (or the given `files`). */
export function planFor(root, { base = 'origin/main', files = null, untracked = true } = {}) {
  const durationsPath = resolve(root, 'tests', 'support', 'durations.json');
  return plan({
    changed: files || changedFiles(root, base, untracked),
    refs: scanRefs(root),
    contextMap: JSON.parse(readFileSync(resolve(root, 'tests', 'structure', 'context-map.json'), 'utf8')),
    durations: existsSync(durationsPath) ? JSON.parse(readFileSync(durationsPath, 'utf8')) : {},
    runners: runnerFiles(root),
    standalone: standaloneTestFiles(root),
    modules: pythonModules(root),
  });
}

function formatPlan(result) {
  const lines = [`scope: ${result.scope}`, 'changed:'];
  for (const c of result.changes) lines.push(`  ${c.kind.padEnd(7)} ${c.path}${c.domain ? ` [${c.domain}]` : ''}${c.reason ? ` (${c.reason})` : ''}`);
  lines.push(`affected domains: ${result.affected.join(', ') || '-'}`, `tests (${result.tests.length}):`);
  for (const t of result.tests) lines.push(`  ${t.file}  ~${t.seconds}s  ${t.reason}`);
  for (const s of result.skipped) lines.push(`  skipped ${s.file}: ${s.reason}`);
  lines.push('batches:');
  result.batches.forEach((b, i) => lines.push(`  ${i + 1}. npm run ${b.script} -- ${b.files.join(' ')}  (~${b.seconds}s)${b.warning ? ` ! ${b.warning}` : ''}`));
  for (const note of result.notes) lines.push(`note: ${note}`);
  return `${lines.join('\n')}\n`;
}

/** The last `guardResult` JSON line of `text`, or null. */
export function lastGuardResult(text) {
  let found = null;
  for (const line of text.split('\n')) {
    if (!line.includes('"guardResult"')) continue;
    try {
      const value = JSON.parse(line);
      if (value && value.guardResult === 1) found = value;
    } catch {
      // Not a result line: a test's own output that mentions the marker.
    }
  }
  return found;
}

function runBatch(root, batch) {
  return new Promise((done, fail) => {
    const child = spawn('npm', ['run', '--silent', batch.script, '--', ...batch.files], { cwd: root, stdio: ['ignore', 'pipe', 'inherit'] });
    let out = '';
    child.stdout.on('data', (chunk) => {
      out += chunk;
      process.stdout.write(chunk);
    });
    child.on('error', fail);
    child.on('close', (code) => done({ code, result: lastGuardResult(out) }));
  });
}

async function runPlan(root, result, { failFast }) {
  const outcomes = [];
  for (const [i, batch] of result.batches.entries()) {
    process.stdout.write(`\n[affected] batch ${i + 1}/${result.batches.length}: npm run ${batch.script} -- ${batch.files.join(' ')}\n`);
    let outcome;
    for (;;) {
      outcome = await runBatch(root, batch);
      const r = outcome.result;
      if (r && r.status === 'refused' && r.reason === 'development_job_busy') {
        process.stdout.write(`[affected] guard busy; retrying in ${BUSY_RETRY_SECONDS}s\n`);
        await new Promise((ok) => setTimeout(ok, BUSY_RETRY_SECONDS * 1000));
        continue;
      }
      break;
    }
    const status = outcome.result ? outcome.result.status : 'no_guard_result';
    const reason = outcome.result?.reason;
    outcomes.push({ batch: i + 1, status, reason, code: outcome.code });
    if (status !== 'passed' && failFast) break;
  }
  process.stdout.write('\n[affected] summary\n');
  for (const o of outcomes) process.stdout.write(`  batch ${o.batch}: ${o.status}${o.reason ? ` (${o.reason})` : ''} exit ${o.code}\n`);
  return outcomes.length === result.batches.length && outcomes.every((o) => o.status === 'passed') ? 0 : 1;
}

function parseArgs(argv) {
  const args = { plan: false, json: false, base: 'origin/main', files: null, root: ROOT, untracked: true, failFast: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--plan') args.plan = true;
    else if (a === '--json') args.json = true;
    else if (a === '--fail-fast') args.failFast = true;
    else if (a === '--no-untracked') args.untracked = false;
    else if (a === '--base') args.base = argv[++i];
    else if (a === '--root') args.root = resolve(argv[++i]);
    else if (a === '--files') args.files = String(argv[++i] || '').split(',').filter(Boolean);
    else throw new Error(`unknown argument: ${a}`);
  }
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
    process.stderr.write(`${err.message}\nusage: node scripts/affected_tests.mjs [--plan] [--json] [--base <ref>] [--files a,b] [--root dir] [--no-untracked] [--fail-fast]\n`);
    process.exit(2);
  }
  const result = planFor(args.root, args);
  if (args.plan) {
    process.stdout.write(args.json ? `${JSON.stringify(result, null, 1)}\n` : formatPlan(result));
    process.exit(0);
  }
  process.stdout.write(formatPlan(result));
  process.exit(result.batches.length ? await runPlan(args.root, result, args) : 0);
}
