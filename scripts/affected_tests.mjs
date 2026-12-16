#!/usr/bin/env node
// The focused checks a change needs, from the files it changes.
//
//   node scripts/affected_tests.mjs --plan [--json] [options]   print the selection and why
//   node scripts/affected_tests.mjs [--fail-fast] [options]      run it under the development guard
//   options: --base <ref> (default origin/main)
//            --mode worktree  merge-base of base and HEAD .. working tree, plus untracked files (default)
//            --mode commit    merge-base .. HEAD; refused (plan and run) unless the working tree
//                             is exactly HEAD (commitInputProblem)
//            --no-untracked   worktree mode without untracked files
//            --files <a,b>    these paths instead of git (a non-empty list; not with --mode commit)
//            --root <dir>
//
// A change runs every test only for a reason FULL_RULES names (a shared low layer,
// the dispatcher tables, the test harness, package and plugin manifests and the CI
// workflows, a path no rule classifies; a document is never one), a source file the scanner could not parse, or a changed file no
// selected test reaches or names. Otherwise the selection is precise:
//
//   Product graph. Nodes are product files (memvane/ outside tests, entry/, hooks/,
//   hermes_adapter/, skills/; locks/ maps onto provider, ui/ onto ui) and each
//   command `cmd:<name>` of the TARGETS table of entry/run.py. A command reaches what
//   its target function can reach: the import-time code of its module, the function
//   and the module's own definitions it names. An import or memvane module path is
//   an edge. A file that runs entry/run.py (it names it, or calls entry_argv /
//   HostBundle.entry) reaches the commands its strings name, or every command when
//   it names none or passes a computed one. memvane/ Python runs another entry point
//   only from a scope that starts a process and waits on or reads it (subprocess,
//   os.exec*, runpy, ...), with the module constants that scope names; a scope that
//   runs entry/run.py from an argv it does not write out and names no command may
//   run every command. A detached Popen whose output goes to DEVNULL and a name
//   outside such a scope are records (a hook command it installs) and count only
//   when that path itself changed. An argv another module builds is followed only
//   through entry_argv / HostBundle.entry (HELPER_ARGV_NOTE; the full suite after
//   merge covers the rest). Whole-line comments of scripts name nothing.
//
//   Test units. Each Python module of a domain runner and each standalone test
//   file (Node's own discovery, as the full suite runs it) is a unit with the
//   reference closure of its helpers. A unit runs when its closure contains a
//   changed file, runs an affected command, reaches an affected node, or names a
//   changed path. A change under memvane/<domain>/tests/ that no module of that
//   runner reaches runs every module of the runner. An import whose argument is not a
//   literal at the call site (importlib, __import__, a computed JavaScript import)
//   runs, for a product change of its language, the units that hold it and the units
//   that import, name or run its file directly; entry/run.py's TARGETS import is the
//   command nodes. Repository-wide guards (REPO_GUARDS) run for the paths they read.
//
// The run mode packs the selection into `npm run test:focused` batches of at
// most FILL x 900 s by recorded duration (tests/support/durations.json); a file
// estimated above 900 s, and a domain runner whose recorded seconds times
// SYSTEM_PYTHON_FACTOR exceed FILL x 900 s, runs alone in `npm run test:focused:long`
// (1,800 s). A
// runner starts only its selected modules (MEMVANE_TEST_MODULES). Batches run one
// at a time, without an inherited part filter, and a batch passes only with a
// `passed` guard result, exit 0 without a signal and a passing result row for
// every selected Python module. `refused` + `development_job_busy` waits and
// retries; any other ending is final and the run exits with the first failed
// step's own exit code. `npm run test:guard-unit` runs when the guard or its unit
// tests change.
import { spawn, spawnSync } from 'node:child_process';
import { existsSync, lstatSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { DEFAULT_SECONDS, REST_SECONDS, isRunnerPath, moduleDomain, runnerFiles } from '../tests/support/parts.mjs';
import { testModules } from '../tests/support/runner.mjs';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');

export const FOCUSED_SECONDS = 900;
export const LONG_SECONDS = 1800;
// Share of the focused limit that the recorded durations of a batch of several files may fill.
export const FILL = 0.8;
// How much longer a domain runner's Python modules take on system Python 3.9 (the merge
// condition's second interpreter) than their recorded durations: the wiki/compile modules
// measured 1.5 to 1.9 times their recorded seconds there.
export const SYSTEM_PYTHON_FACTOR = 2;
export const BUSY_RETRY_SECONDS = 60;
// How long the run mode reads a step's stdout after npm exits (a descendant may hold the pipe).
export const DRAIN_SECONDS = 10;

const prefixed = (prefixes) => (path) => prefixes.some((p) => path === p || p.endsWith('/') && path.startsWith(p));
const productIn = (domains) => (path) => domains.some((d) => path.startsWith(`memvane/${d}/`) && !path.startsWith(`memvane/${d}/tests/`));
// The changes that run every test, and why. The first rule a changed file meets is its reason.
export const FULL_RULES = [
  ['shared low layer: every domain builds on it', productIn(['kernel', 'settings'])],
  ['dispatcher table: every process command and hook goes through it', prefixed(['entry/run.py', 'hooks/'])],
  // A test file under tests/support/ is a standalone test: it selects itself.
  ['test harness: it finds and runs every test', (path) => !path.endsWith('.test.mjs') && (prefixed(['tests/support/',
    'tests/__init__.py', 'scripts/development_guard.py', 'scripts/test_part.mjs'])(path) || path.startsWith('tests/structure/'))],
  ['package, plugin manifest or CI runner: it sets how every test runs', prefixed(['package.json', 'package-lock.json',
    'plugin.json', 'plugin.yaml', '.claude-plugin/', '.codex-plugin/', '.agents/', '__init__.py', 'memvane/__init__.py',
    '.github/workflows/'])],
];
// Documents a rule's directory holds (memvane/kernel/README.md) are documents, not the layer.
const isDocument = (path) => path.endsWith('.md');
// Changes no node test reads: repository data and lint or quality configuration.
const NONE_PREFIXES = [
  '.memvane/', 'LICENSE', '.gitignore', '.gitattributes', 'ruff.toml', 'requirements-quality.txt',
];
// This checkout's own MemVane project folder (its wiki cards and settings). A `.memvane/...` path that
// product code or a test names is one of the user's project (a test writes its own under a temp
// project), so naming it is no read of these files.
const isProjectData = (path) => path.startsWith('.memvane/');
// Maintenance files that no focused check reads, and what verifies them instead. The
// structure test keeps this list free of files a test names or a guard reads.
export const MAINTENANCE = {
  'scripts/code-quality-baseline.json': 'npm run quality',
  'scripts/synthetic-memory-calibration.mjs': 'an explicit calibration run',
};
// Paths that map onto a domain.
const DOMAIN_PATHS = [
  // memvane/provider/embed_runtime.py reads locks/laya-embed-runtime.
  ['locks/', 'provider'],
  // memvane/ui serves the built ui/dist.
  ['ui/', 'ui'],
];
// Product files outside memvane/: each is its own node of the product graph.
const ENTRY_TOPS = ['entry/', 'hooks/', 'hermes_adapter/', 'skills/'];
const ENTRY = 'entry/run.py';
// The package names a dotted reference starts with.
const TOPS = ['memvane', 'entry', 'hermes_adapter', 'tests'];
// Env-gated test files: they skip in a focused run, so the plan lists them apart.
export const GATED = {
  'tests/e2e/onboarding-real.test.mjs': 'real model only (QMD_REAL_MODEL_TESTS=1, npm run dev:guard -- --kind model-test)',
  'tests/e2e/sync-profile-scale.test.mjs': 'scale profile only (npm run test:scale)',
  'tests/e2e/wiki-receipt-scale.test.mjs': 'full-size wiki receipt contracts only (npm run test:scale)',
  'memvane/resident/tests/resident-model-smoke.test.mjs': 'real model only (QMD_REAL_MODEL_TESTS=1)',
  'memvane/learning/tests/model/admission-rss.test.mjs': 'real trainer measurement (QMD_MEASURE_ADMISSION_RSS=1)',
};
const SUITE_STRUCTURE = ['tests/structure/affected-tests.test.mjs', 'tests/structure/test-parts.test.mjs', 'tests/structure/static.test.mjs'];
const ext = (re) => (c) => re.test(c.path);
const segments = (c) => c.path.split('/');
// Repository-wide guards and the paths each reads (its own file filter).
export const REPO_GUARDS = [
  // Walks product code, scripts/, documents, test modules, tracked sources and ui/dist.
  ['tests/structure/static.test.mjs', (c) => !c.path.startsWith('.memvane/'), 'reads every tracked source, script, document and ui/dist'],
  // Every tracked .md outside .memvane/, a test directory's and a bundled one's included.
  ['tests/structure/doc-links.test.mjs', (c) => isDocument(c.path) && !c.path.startsWith('.memvane/') || c.deleted,
    'Markdown links and their targets'],
  // sourceFiles(): .py .mjs .js .sh .json outside node_modules, .git, __pycache__, .memvane, docs.
  ['tests/structure/test-timing.test.mjs', (c) => /\.(py|mjs|js|sh|json)$/.test(c.path)
    && !segments(c).some((s) => ['node_modules', '.git', '__pycache__', '.memvane', 'docs'].includes(s)),
  'time rules of source and test files'],
  // Tracked and untracked files outside tests, docs/plans, .memvane, .auto-context.
  ['tests/memvane-naming-guard.test.mjs', (c) => !/^(tests?\/|memvane\/(.+\/)?tests\/|docs\/plans\/|\.memvane\/|\.auto-context\/)/.test(c.path),
    'product name in tracked user-facing files'],
  // Every tracked text file outside .memvane/.
  ['tests/structure/release-smoke.test.mjs', (c) => ext(/\.(py|mjs|js|json|md|yml|yaml|sh|txt|toml)$/)(c) && !c.path.startsWith('.memvane/'),
    'release smoke names stay out of tracked files'],
  // Greps every tracked .py and .mjs file outside a tests directory.
  ['tests/structure/learning-state.test.mjs', (c) => ext(/\.(py|mjs)$/)(c) && !segments(c).includes('tests'),
    'only tests and the renderer name the learning state model'],
  ['tests/manual-skills.test.mjs', (c) => c.path.startsWith('skills/') || c.path.startsWith('docs/dev/contexts/')
    || isDocument(c.path) && !c.path.includes('/'), 'the manual skills and the operator documents'],
  ['tests/oss-launch-readiness.test.mjs', (c) => c.path.startsWith('.github/') || isDocument(c.path) && !c.path.includes('/'),
    'repository documents and workflow'],
  ...SUITE_STRUCTURE.map((file) => [file, (c) => c.path.endsWith('.test.mjs') && (c.deleted || isRunnerPath(c.path)),
    'the set of test files and domain runners']),
];
const GUARD_UNIT = (c) => c.path === 'scripts/development_guard.py' || c.path.startsWith('tests/guard/');

const isTestFile = (file) => file.startsWith('tests/') || /^memvane\/.+\/tests\//.test(file);
// The harness that finds and runs the whole suite (runner, parts, guard) names the whole tree;
// a change to it runs every test (FULL_RULES), so closures do not pass through it. Other
// shared helpers (temp, timing, wiki_trust and the Python helpers) stay in closures.
export const HARNESS = ['tests/support/runner.mjs', 'tests/support/parts.mjs', 'scripts/development_guard.py', 'scripts/test_part.mjs'];
const isHelperFile = (file) => (isTestFile(file) || file.startsWith('scripts/')) && !HARNESS.includes(file);
const runnerDir = (runner) => runner.slice(0, runner.lastIndexOf('/') + 1);
const runnerDomain = (runner) => moduleDomain(runner).slice('memvane/'.length);

/** Context names of the map, longest first (`wiki/card` before `wiki`). */
export function contextNames(contextMap) {
  return Object.keys(contextMap.contexts).sort((a, b) => b.length - a.length || (a < b ? -1 : 1));
}

/** The context owning `memvane/<...>` path segments, or null. */
function contextOf(parts, contexts) {
  const rest = parts.join('/');
  return contexts.find((c) => rest === c || rest.startsWith(`${c}/`)) || null;
}

/** `{ kind, path, domain?, rule? }` for one changed file. */
export function classifyChange(path, contexts) {
  const change = (kind, extra = {}) => ({ kind, path, ...extra });
  if (path.startsWith('memvane/_vendor/pathspec/')) {
    return change(isDocument(path) ? 'docs' : 'product', { domain: 'settings' });
  }
  const full = !isDocument(path) && FULL_RULES.find(([, matches]) => matches(path));
  if (full) return change('full', { rule: full[0] });
  if (prefixed(NONE_PREFIXES)(path)) return change('none');
  if (path.startsWith('memvane/')) {
    const parts = path.split('/').slice(1);
    const domain = contextOf(parts, contexts);
    if (!domain) return change('full', { rule: 'memvane path outside every context of tests/structure/context-map.json' });
    if (parts[domain.split('/').length] === 'tests') return change('test', { domain });
    return path.endsWith('.md') ? change('docs', { domain }) : change('product', { domain });
  }
  if (path.endsWith('.md')) return change('docs');
  // Every file of docs/ is a document: a diagram source or a mockup page as much as a .md.
  if (path.startsWith('docs/')) return change('docs');
  if (path.startsWith('tests/')) return change('test');
  if (path.startsWith('scripts/') || path.startsWith('.github/')) return change('tool');
  if (ENTRY_TOPS.some((top) => path.startsWith(top))) return change('product');
  const mapped = DOMAIN_PATHS.find(([prefix]) => path.startsWith(prefix));
  if (mapped) return change('product', { domain: mapped[1] });
  return change('full', { rule: 'unclassified path' });
}

/** Does path ref `ref` name `path`: the path itself (a root file name too), a directory above it, or a relative fragment ending it. */
export function namesPath(ref, path) {
  if (path === ref) return true;
  return ref.includes('/') && (path.startsWith(`${ref}/`) || path.endsWith(`/${ref}`));
}

/**
 * The product graph of the scan. Nodes are product files (memvane/ outside
 * tests, entry/, hooks/, hermes_adapter/, skills/) and commands `cmd:<name>`.
 */
export function productGraph(scan, contexts) {
  const files = Object.keys(scan.refs);
  const product = files.filter((f) => classifyChange(f, contexts).kind === 'product' || FULL_RULES.some(([, m]) => m(f))
    && !isTestFile(f) && !f.startsWith('scripts/'));
  const productSet = new Set(product);
  const commands = Object.keys(scan.targets || {});
  const commandsOf = (file) => scan.commands?.[file] || [];
  const memo = new Map();
  /**
   * Product files a reference (not entry/run.py) names: a module (longest dotted prefix) and the
   * __init__.py of each package above it (an import runs them first), a file, a directory or a fragment.
   */
  const nodesOf = (ref) => {
    if (memo.has(ref)) return memo.get(ref);
    let nodes = [];
    if (ref.includes('/')) {
      nodes = productSet.has(ref) ? [ref] : product.filter((f) => namesPath(ref, f));
    } else if (TOPS.includes(ref.split('.')[0])) {
      const parts = ref.split('.');
      let n = parts.length;
      for (; n >= 2 && !nodes.length; n -= 1) {
        const base = parts.slice(0, n).join('/');
        nodes = [`${base}.py`, `${base}/__init__.py`].filter((f) => productSet.has(f));
      }
      for (let k = n; nodes.length && k >= 1; k -= 1) {
        const init = `${parts.slice(0, k).join('/')}/__init__.py`;
        if (productSet.has(init) && !nodes.includes(init)) nodes.push(init);
      }
    }
    memo.set(ref, nodes);
    return nodes;
  };
  const runsEntry = (file, refs) => refs.some((ref) => namesPath(ref, ENTRY)) || (scan.entry || []).includes(file);
  /** The command nodes a group of files runs through entry/run.py: the commands they name, or all. */
  const commandNodes = (group, named = new Set(group.flatMap(commandsOf))) => {
    const unknown = group.some((f) => (scan.entryUnknown || []).includes(f));
    return (unknown || named.size === 0 ? commands : [...named]).map((c) => `cmd:${c}`);
  };
  return { files, product, commands, nodesOf, runsEntry, commandNodes };
}

/** `{ users, seeds }`: who uses each node (reverse edges), and the nodes the changes start from. */
export function productEdges(changes, scan, contexts, graph) {
  const users = new Map();
  const edge = (from, to) => {
    if (from === to) return;
    if (!users.has(to)) users.set(to, new Set());
    users.get(to).add(from);
  };
  const seeds = new Set();
  const named = new Set();
  // Whether a product ref names a changed file it reads (not this checkout's project data). A document is
  // read by its own path or as a file of a document directory (card rules), not as a file of a code
  // directory it describes (memvane/ui/README.md).
  const codeDir = (dir) => graph.product.some((file) => file.startsWith(`${dir}/`));
  const reads = (ref, change) => !isProjectData(change.path) && ref.includes('/') && namesPath(ref, change.path)
    && !(change.kind === 'docs' && change.path.startsWith(`${ref}/`) && codeDir(ref));
  for (const file of graph.product) {
    const refs = scan.refs[file] || [];
    // memvane/ Python runs only what a process-starting scope of it names (scan.executed).
    const python = file.startsWith('memvane/') && file.endsWith('.py');
    const executed = scan.executed?.[file] || { refs: [], commands: [] };
    if (python ? graph.runsEntry(file, executed.refs) : graph.runsEntry(file, refs)) {
      const nodes = python ? graph.commandNodes([file], new Set(executed.commands)) : graph.commandNodes([file]);
      for (const node of nodes) edge(file, node);
    }
    for (const ref of refs) {
      if (namesPath(ref, ENTRY)) continue;
      const outside = ref.includes('/') && !ref.startsWith('memvane/') && python;
      for (const change of changes) {
        if (reads(ref, change)) {
          named.add(change.path);
          if (outside) seeds.add(file);
        }
      }
      if (outside && !executed.refs.includes(ref)) continue;
      for (const node of graph.nodesOf(ref)) edge(file, node);
    }
  }
  for (const [command, target] of Object.entries(scan.targets || {})) {
    for (const ref of target.refs || [target.module]) {
      if (namesPath(ref, ENTRY)) continue;
      for (const node of graph.nodesOf(ref)) edge(`cmd:${command}`, node);
    }
    for (const node of graph.nodesOf(target.module)) edge(`cmd:${command}`, node);
  }
  // A document a product file names by path is data it reads (a bundled rule file), so it seeds like a data file.
  for (const change of changes.filter((c) => c.kind === 'product' || c.kind === 'docs')) {
    if (graph.product.includes(change.path)) {
      seeds.add(change.path);
    } else if (named.has(change.path)) {
      // A data file a product file names: that file uses it (its edge holds the name).
      for (const [to, from] of users) if (namesPath(to, change.path) || to === change.path) for (const f of from) seeds.add(f);
      for (const file of graph.product) {
        if ((scan.refs[file] || []).some((ref) => reads(ref, change))) seeds.add(file);
      }
    } else if (change.kind === 'product' && change.domain) {
      // A file of a domain that no product file names (a template, a bundle): the whole domain.
      for (const file of graph.product) if (classifyChange(file, contexts).domain === change.domain) seeds.add(file);
    }
  }
  return { users, seeds };
}

/** Every node that reaches one of `start` through `users`, `start` included. */
function reaching(start, users) {
  const found = new Set(start);
  const todo = [...found];
  while (todo.length) {
    for (const user of users.get(todo.pop()) || []) {
      if (!found.has(user)) {
        found.add(user);
        todo.push(user);
      }
    }
  }
  return found;
}

/** The affected product nodes: the changed files and commands, and every node that reaches them. */
export function affectedNodes(changes, scan, contexts, graph = productGraph(scan, contexts)) {
  const { users, seeds } = productEdges(changes, scan, contexts, graph);
  return reaching(seeds, users);
}

/** Index of helper files for resolving references, with a cache per reference. */
function helperIndex(helpers) {
  const set = new Set(helpers);
  const cache = new Map();
  return (ref) => {
    if (cache.has(ref)) return cache.get(ref);
    let found;
    if (ref.includes('/')) {
      found = set.has(ref) ? [ref] : helpers.filter((f) => namesPath(ref, f));
    } else {
      const base = ref.split('.').join('/');
      found = [`${base}.py`, `${base}/__init__.py`].filter((f) => set.has(f));
    }
    cache.set(ref, found);
    return found;
  };
}

/** `{ files, refs }`: the helper files reachable from `start` through references, and all their refs. */
function testClosure(start, refs, resolveRef) {
  const files = new Set(start);
  const allRefs = new Set();
  const todo = [...start];
  while (todo.length) {
    for (const ref of refs[todo.pop()] || []) {
      allRefs.add(ref);
      for (const file of resolveRef(ref)) {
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

/** Why a test unit with closure `closure` runs for this change, or null. */
function unitReason(closure, ctx) {
  const { changes, affected, graph, openTests, openUsers } = ctx;
  for (const change of changes) {
    if (closure.files.has(change.path)) return `contains ${change.path}`;
  }
  const group = [...closure.files];
  const refs = [...closure.refs];
  const commands = graph.runsEntry(null, refs) || group.some((f) => graph.runsEntry(f, [])) ? graph.commandNodes(group) : [];
  const hit = commands.find((node) => affected.has(node));
  if (hit) return `runs ${ENTRY} ${hit.slice('cmd:'.length)}, which reaches an affected node`;
  for (const ref of refs) {
    if (namesPath(ref, ENTRY)) continue;
    const node = graph.nodesOf(ref).find((n) => affected.has(n));
    if (node) return `reaches affected ${node} (${ref})`;
  }
  for (const change of changes.filter((c) => !isProjectData(c.path))) {
    for (const ref of refs) {
      if (namesPath(ref, change.path)) return `names ${change.path} (${ref})`;
    }
  }
  const open = group.find((f) => openTests.has(f));
  if (open) return `holds an unresolved import (${open})`;
  const command = commands.find((node) => openUsers.has(node));
  if (command) return `runs ${ENTRY} ${command.slice('cmd:'.length)}, which reaches the unresolved call of ${openUsers.get(command)}`;
  for (const ref of refs) {
    if (namesPath(ref, ENTRY)) continue;
    const node = graph.nodesOf(ref).find((n) => openUsers.has(n));
    if (node) return `reaches ${node}, which reaches the unresolved call of ${openUsers.get(node)} (${ref})`;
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

const EXT = '(?:js|mjs|cjs|ts|mts|cts)';
const NODE_TEST_NAMES = [new RegExp(`^test\\.${EXT}$`), new RegExp(`^test-.+\\.${EXT}$`), new RegExp(`.+[.\\-_]test\\.${EXT}$`)];

/**
 * The test files `node --test` finds without file arguments, as the last part of
 * the full suite runs it: `*.test.*`, `*-test.*`, `*_test.*`, `test-*.*`,
 * `test.*` and every file under a `test` directory, outside node_modules and
 * dot directories.
 */
export function nodeTestFiles(root = ROOT) {
  const found = [];
  const walk = (dir, underTest) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === 'node_modules' || entry.name.startsWith('.')) continue;
      const path = join(dir, entry.name);
      if (entry.isDirectory()) walk(path, underTest || entry.name === 'test');
      else if (entry.isFile() && new RegExp(`\\.${EXT}$`).test(entry.name)
        && (underTest || NODE_TEST_NAMES.some((re) => re.test(entry.name)))) {
        found.push(relative(root, path).split('\\').join('/'));
      }
    }
  };
  walk(root, false);
  return found.sort();
}

/** Seconds of a runner's selected modules (serial) or of a standalone test file. */
export function estimateSeconds(file, durations, modules, standaloneCount, runner = isRunnerPath(file)) {
  if (!runner) return Math.round(REST_SECONDS / Math.max(1, standaloneCount));
  return Math.round(modules.reduce((sum, m) => sum + (Number.isFinite(durations[m]) ? durations[m] : DEFAULT_SECONDS), 0));
}

/**
 * Batches of `{ script, files, seconds }`. A file above 900 s runs alone on the
 * long limit, and so does a domain runner whose SYSTEM_PYTHON_FACTOR estimate is
 * above FILL x 900 s; other files are packed first-fit decreasing up to FILL x 900 s,
 * and a standalone file between that fill and 900 s runs alone on the focused limit.
 * Split runners in the same domain keep separate time budgets.
 */
export function packBatches(tests) {
  const fill = FOCUSED_SECONDS * FILL;
  const batches = [];
  for (const t of [...tests].sort((a, b) => b.seconds - a.seconds || (a.file < b.file ? -1 : 1))) {
    if (t.seconds > FOCUSED_SECONDS || (t.runner && t.seconds * SYSTEM_PYTHON_FACTOR > fill)) {
      batches.push({ script: 'test:focused:long', files: [t.file], seconds: t.seconds,
        ...(t.seconds > LONG_SECONDS * FILL ? { warning: 'recorded duration near the 1,800 s limit' } : {}) });
      continue;
    }
    const domain = t.runner ? runnerDomain(t.file) : null;
    const open = batches.find((b) => b.script === 'test:focused' && b.seconds + t.seconds <= fill
      && (!domain || !b.files.some((f) => isRunnerPath(f) && runnerDomain(f) === domain)));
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
  const domains = new Set(runners.map(runnerDomain));
  return [
    ...[...contexts].filter((c) => !domains.has(c)).sort().map((c) => `context ${c} has no memvane/${c}/tests/run.test.mjs`),
    ...runners.filter((file) => !contexts.has(runnerDomain(file))).sort().map((file) => `runner ${file} has no context`),
  ];
}

/** `{ units, selected }`: the closure and the reason of each test unit (a runner module or a standalone file). */
function selectUnits(ctx, { runners, standalone, modulesOf }) {
  const { changes, refsAll } = ctx;
  const resolveRef = helperIndex(Object.keys(refsAll).filter(isHelperFile));
  const units = new Map();
  const selected = new Map();
  const domainModules = new Map();
  for (const runner of runners) {
    const dir = runnerDir(runner);
    const modules = modulesOf(runner);
    if (!domainModules.has(dir)) domainModules.set(dir, []);
    domainModules.get(dir).push(...modules);
    for (const module of modules) {
      const closure = testClosure([module], refsAll, resolveRef);
      units.set(module, { group: runner, closure });
      const reason = unitReason(closure, ctx);
      if (reason) selected.set(module, reason);
    }
  }
  // A runner's fallback selections do not count as references from its siblings.
  const directlySelected = new Map(selected);
  for (const runner of runners) {
    const dir = runnerDir(runner);
    // A change under tests/ that no module in the domain reaches runs all its modules.
    const owned = changes.find((c) => c.path.startsWith(dir) && !c.path.endsWith('.test.mjs')
      && !domainModules.get(dir).some((m) => directlySelected.get(m)?.includes(c.path)));
    if (owned || changes.some((c) => c.path === runner)) {
      for (const module of modulesOf(runner)) {
        if (!selected.has(module)) selected.set(module, `owns ${(owned || { path: runner }).path}`);
      }
    }
  }
  for (const file of standalone) {
    const closure = testClosure([file], refsAll, resolveRef);
    units.set(file, { group: file, closure });
    const reason = unitReason(closure, ctx);
    if (reason) selected.set(file, reason);
  }
  for (const [file, when, why] of REPO_GUARDS) {
    const hit = changes.find(when);
    if (hit && !selected.has(file)) selected.set(file, `${why} (${hit.path})`);
  }
  return { units, selected };
}

/** Why a change no rule accounts for widens the plan, or null when the selection covers it. */
function unaccounted(change, units, selected, runners) {
  if (['full', 'none', 'product', 'docs'].includes(change.kind)) return null;
  if (change.kind === 'test' && change.domain) {
    return runners.some((r) => change.path.startsWith(runnerDir(r))) ? null : 'domain tests without a runner';
  }
  if (change.path.endsWith('.test.mjs') || change.path.startsWith('.github/') || change.path.startsWith('tests/guard/')) return null;
  if (MAINTENANCE[change.path]) return null;
  const reached = [...units].some(([file, u]) => selected.has(file)
    && (u.closure.files.has(change.path) || [...u.closure.refs].some((ref) => namesPath(ref, change.path))));
  if (reached) return null;
  // A guard that reads a script as text accounts for it; a test helper needs a test that runs or names it.
  if (change.kind === 'test') return 'no test reaches or names it';
  return [...selected.values()].some((reason) => reason.endsWith(`(${change.path})`)) ? null : 'no test reaches or names it';
}

// An import whose argument is not a literal at the call site may load any changed product file of
// its own language (a Python import a .py change, a JavaScript one a script). entry/run.py is the
// exception: its import reads the TARGETS table, which the command nodes model, and a change to it
// runs every test. Process starts are edges of the scopes that start them (scan.executed), not open calls.
// Only a module an import can load has a language: a .yaml, .sh or .html asset opens no import.
const language = (file) => {
  if (file.endsWith('.py')) return 'python';
  return /\.(?:[cm]?js|[cm]?ts|[jt]sx|json)$/.test(file) ? 'script' : null;
};

// The limit of the process edges, printed with every selected plan that changes product code.
export const HELPER_ARGV_NOTE = 'a process start reaches what its own scope and the module constants it names write out, '
  + 'or the command of an entry_argv / HostBundle.entry call; an argv another module builds is not followed. '
  + 'The full suite after merge (CI) covers it.';

/** `{ openFiles, openTests }`: product files and test files whose unresolved imports this change opens. */
export function openCalls(changes, scan, graph) {
  const product = changes.filter((c) => c.kind === 'product');
  const languages = new Set(product.map((c) => language(c.path)).filter(Boolean));
  const productSet = new Set(graph.product);
  const openFiles = new Set();
  const openTests = new Set();
  for (const [file, calls] of Object.entries(scan.unresolved || {})) {
    const imports = file !== ENTRY && (calls.import || []).length > 0 && languages.has(language(file));
    if (imports) (productSet.has(file) ? openFiles : openTests).add(file);
  }
  return { openFiles, openTests };
}

/**
 * The plan for `changed` files: `{ scope, widen, changes, affected, tests, skipped,
 * batches, commands, notes, errors }`. `widen` lists `{ file, rule }`.
 */
export function plan({ changed, scan, contextMap, durations, runners, standalone, root = ROOT, exists = () => true,
  modulesOf = (runner) => runnerModules(runner, root) }) {
  const contexts = contextNames(contextMap);
  const changes = [...new Set(changed)].sort().map((p) => ({ ...classifyChange(p, contexts), ...(exists(p) ? {} : { deleted: true }) }));
  const graph = productGraph(scan, contexts);
  const { users, seeds } = productEdges(changes, scan, contexts, graph);
  const affected = reaching(seeds, users);
  const { openFiles, openTests } = openCalls(changes, scan, graph);
  // The open files and the commands whose own target module is one: a test that imports, names or
  // runs one of them consumes what it may run or load. Consumers through other product files are not
  // followed, so an open call widens to its file's own tests, not to the graph above it.
  const openUsers = new Map([...openFiles].map((file) => [file, file]));
  for (const [command, target] of Object.entries(scan.targets || {})) {
    if (openFiles.has(target.file)) openUsers.set(`cmd:${command}`, target.file);
  }
  const ctx = { changes, affected, graph, openTests, openUsers, refsAll: scan.refs };
  const { units, selected } = selectUnits(ctx, { runners, standalone, modulesOf });
  const widen = [
    ...changes.filter((c) => c.kind === 'full').map((c) => ({ file: c.path, rule: c.rule })),
    ...scan.unparsed.map((u) => ({ file: u.file, rule: `the scanner could not parse it (${u.error})` })),
    ...changes.map((c) => ({ file: c.path, rule: unaccounted(c, units, selected, runners) })).filter((w) => w.rule),
  ];
  const runnerSet = new Set(runners);
  const tests = [];
  const skipped = [];
  for (const file of [...runners, ...standalone]) {
    // A runner is a file of `runners`; a standalone test may have the same name (tests/e2e/run.test.mjs).
    const runner = runnerSet.has(file);
    const all = runner ? modulesOf(file) : [];
    const modules = widen.length ? all : all.filter((m) => selected.has(m));
    const reason = widen.length ? `full: ${widen[0].file} (${widen[0].rule})`
      : runner ? (modules.length ? selected.get(modules[0]) : null) : selected.get(file);
    if (!reason) continue;
    if (GATED[file]) {
      skipped.push({ file, reason: GATED[file] });
      continue;
    }
    tests.push({ file, reason, seconds: estimateSeconds(file, durations, modules, standalone.length, runner), modules,
      ...(runner ? { runner: true, allModules: modules.length === all.length } : {}) });
  }
  const commands = changes.some(GUARD_UNIT) ? [{ script: 'test:guard-unit', reason: 'the guard or its unit tests changed' }] : [];
  const notes = changes.filter((c) => MAINTENANCE[c.path]).map((c) => `${c.path}: not a focused check (${MAINTENANCE[c.path]})`);
  if (!widen.length && changes.some((c) => c.kind === 'product')) notes.push(HELPER_ARGV_NOTE);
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
// Generated or machine-local paths that no check reads as input, so commit mode allows them
// on disk although git does not track them. Each allowance holds only where no check reads it: the root's own git, dependency and tool
// caches, the ui dependencies, and Python bytecode beside tracked Python sources (Python writes
// __pycache__ only there; one under ui/, skills/ or any directory without a .py is read as input).
export const DERIVED = ['.git', 'node_modules', 'ui/node_modules', '.ruff_cache', '.pytest_cache', '.memvane', '.auto-context', '.orca'];

/**
 * Paths on disk that make the working tree differ from HEAD for the scan and the
 * tests: untracked or ignored files (outside DERIVED), directories without a
 * tracked file (an empty skill directory counts as a skill), and symlinks git
 * does not track.
 */
export function strayPaths(root) {
  const tracked = new Set(nulList(git(root, ['ls-files', '-z'])));
  const dirs = new Set(['']);
  for (const file of tracked) {
    const parts = file.split('/');
    for (let i = 1; i < parts.length; i += 1) dirs.add(parts.slice(0, i).join('/'));
  }
  const python = new Set([...tracked].filter((f) => f.endsWith('.py')).map((f) => f.slice(0, Math.max(0, f.lastIndexOf('/')))));
  const derived = (path, name) => DERIVED.includes(path)
    || name === '__pycache__' && python.has(path.slice(0, Math.max(0, path.lastIndexOf('/'))));
  const stray = [];
  const walk = (rel) => {
    for (const entry of readdirSync(join(root, rel), { withFileTypes: true })) {
      const path = rel ? `${rel}/${entry.name}` : entry.name;
      if (derived(path, entry.name)) continue;
      if (entry.isDirectory() && !lstatSync(join(root, path)).isSymbolicLink()) {
        if (dirs.has(path)) walk(path);
        else stray.push(`${path}/`);
      } else if (!tracked.has(path)) {
        stray.push(path);
      }
    }
  };
  walk('');
  return stray.sort();
}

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
  const stray = mode === 'commit' ? strayPaths(root) : [];
  return { files: [...files].sort(), input: { mode, base, baseSha, mergeBase, head, dirty, stray, untracked: mode === 'worktree' && untracked } };
}

/** Why `input` cannot stand for HEAD in commit mode (the scan and the run read the working tree), or null. */
export function commitInputProblem(input) {
  if (input.mode !== 'commit') return null;
  if (input.dirty) return 'tracked changes are not committed';
  if (input.stray.length) return `paths on disk that HEAD does not hold: ${input.stray.slice(0, 5).join(', ')}${input.stray.length > 5 ? ', ...' : ''}`;
  return null;
}

/** The scan of scripts/affected_refs.py for `root`. */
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
  const runners = runnerFiles(root);
  const runnerSet = new Set(runners);
  return {
    input: found.input,
    ...plan({
      changed: found.files,
      scan: scanRefs(root),
      contextMap: JSON.parse(readFileSync(resolve(root, 'tests', 'structure', 'context-map.json'), 'utf8')),
      durations: existsSync(durationsPath) ? JSON.parse(readFileSync(durationsPath, 'utf8')) : {},
      runners,
      standalone: nodeTestFiles(root).filter((f) => !runnerSet.has(f)),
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
      + `${i.mode === 'commit' && i.stray?.length ? ` (${i.stray.length} paths on disk that HEAD does not hold)` : ''}`];
  lines.push(`scope: ${result.scope}`);
  for (const w of result.widen) lines.push(`  full: ${w.file} — ${w.rule}`);
  lines.push('changed:');
  for (const c of result.changes) {
    lines.push(`  ${c.kind.padEnd(7)} ${c.path}${c.domain ? ` [${c.domain}]` : ''}${c.deleted ? ' (deleted)' : ''}${c.rule ? ` (${c.rule})` : ''}`);
  }
  lines.push(`affected: ${result.affected.join(', ') || '-'}`, `tests (${result.tests.length}):`);
  for (const t of result.tests) {
    const part = t.modules.length && !t.allModules ? ` [${t.modules.length} modules]` : '';
    lines.push(`  ${t.file}${part}  ~${t.seconds}s  ${t.reason}`);
  }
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

/**
 * The environment of a batch: no inherited part, scale, slot or concurrency
 * setting; module rows to `resultsPath`; the selected modules of its runners
 * in `modulesPath` (MEMVANE_TEST_MODULES, read by tests/support/runner.mjs).
 */
export function focusedEnv(env, resultsPath, modulesPath = null) {
  const child = { ...env, MEMVANE_TEST_RESULTS: resultsPath };
  delete child.MEMVANE_TEST_MODULES;
  if (modulesPath) child.MEMVANE_TEST_MODULES = modulesPath;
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

/** `{ "<domain>": [module, ...] }` of the runners among `tests`, for MEMVANE_TEST_MODULES. */
export function moduleSelection(tests) {
  const byDomain = new Map();
  for (const test of tests.filter((t) => t.runner)) {
    const domain = runnerDomain(test.file);
    if (!byDomain.has(domain)) byDomain.set(domain, []);
    byDomain.get(domain).push(...test.modules);
  }
  return Object.fromEntries([...byDomain].map(([domain, modules]) => [domain, modules.sort()]));
}

async function runBatch(root, batch, tests, { step, log, recheck, busyWait }) {
  const dir = mkdtempSync(join(tmpdir(), 'memvane-affected-'));
  const rows = join(dir, 'module-results.jsonl');
  const mine = tests.filter((t) => batch.files.includes(t.file));
  const modulesPath = join(dir, 'modules.json');
  writeFileSync(modulesPath, JSON.stringify(moduleSelection(mine)));
  try {
    for (;;) {
      rmSync(rows, { force: true });
      const [command, args] = step(batch.script, batch.files);
      const outcome = await runCommand(command, args, { cwd: root, env: focusedEnv(process.env, rows, modulesPath), write: log });
      const r = outcome.result;
      if (r && r.status === 'refused' && r.reason === 'development_job_busy') {
        log(`[affected] guard busy; retrying in ${BUSY_RETRY_SECONDS}s\n`);
        await busyWait();
        // The wait may outlast a checkout or an edit: the retry reads the working tree again.
        const problem = recheck();
        if (problem) return { status: 'stale', reason: `the working tree no longer stands for HEAD: ${problem}`, code: 2 };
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
export async function runPlan(root, result, { failFast = false, step: runStep = npmStep, log = (text) => process.stdout.write(text),
  recheck = () => null, busyWait = () => new Promise((ok) => setTimeout(ok, BUSY_RETRY_SECONDS * 1000)) } = {}) {
  const outcomes = [];
  const steps = [...result.batches.map((b) => ({ batch: b })), ...result.commands.map((c) => ({ command: c }))];
  for (const [i, step] of steps.entries()) {
    const label = step.batch ? `npm run ${step.batch.script} -- ${step.batch.files.join(' ')}` : `npm run ${step.command.script}`;
    // Commit mode: the working tree must still be HEAD when each step reads it.
    const problem = recheck();
    if (problem) {
      log(`\n[affected] the working tree no longer stands for HEAD before step ${i + 1}: ${problem}\n`);
      return 2;
    }
    log(`\n[affected] step ${i + 1}/${steps.length}: ${label}\n`);
    let outcome;
    if (step.batch) {
      outcome = await runBatch(root, step.batch, result.tests, { step: runStep, log, recheck, busyWait });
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
  if (args.files && args.mode === 'commit') throw new Error('--files and --mode commit exclude each other: commit mode reads HEAD');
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
  const recheck = () => {
    const input = changedFiles(args.root, { base: args.base, mode: 'commit' }).input;
    return commitInputProblem(input) || (input.head !== result.input.head ? 'HEAD moved since the plan' : null);
  };
  process.exit(await runPlan(args.root, result, { ...args, ...(args.mode === 'commit' ? { recheck } : {}) }));
}
