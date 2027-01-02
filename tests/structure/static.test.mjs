import test from 'node:test';
import assert from 'node:assert/strict';
import {existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {extname, join, resolve} from 'node:path';
import {spawnSync} from 'node:child_process';
import {gzipSync} from 'node:zlib';

const python = process.env.STRUCTURE_TEST_PYTHON || 'python3';
const here = resolve('tests/structure');

function run(t, script, args = []) {
  const home = realpathSync(mkdtempSync(join(tmpdir(), 'mv-static-')));
  t.after(() => rmSync(home, {recursive: true, force: true}));
  const env = {PATH: process.env.PATH, HOME: home, TMPDIR: home, PYTHONDONTWRITEBYTECODE: '1',
    QMD_SETUP_GUARD_FIXTURE: '1'};
  const result = spawnSync(python, ['-B', join(here, script), ...args],
    {encoding: 'utf8', env, timeout: 300000});
  assert.equal(result.error, undefined);
  assert.equal(result.signal, null, `${script} timed out`);
  return {home, result};
}

test('every product module and entry script imports under a synthetic HOME', t => {
  const {home, result} = run(t, 'import_all.py');
  assert.equal(result.status, 0, `${result.stdout}\n${result.stderr}`);
  const report = JSON.parse(result.stdout);
  assert.deepEqual(report.failures, {});
  assert.ok(report.modules > 250, `only ${report.modules} modules found`);
  assert.deepEqual(readdirSync(home), [], 'importing must not write under HOME');
});

test('hook imports avoid CLI parsers while the CLIs still provide help', t => {
  const {result} = run(t, 'lazy_cli_imports.py');
  assert.equal(result.status, 0, `${result.stdout}\n${result.stderr}`);
  const report = JSON.parse(result.stdout);
  assert.deepEqual(report.loaded_argparse, []);
  assert.deepEqual(report.loaded_tempfile, []);
  assert.equal(report.help_ok, 3);
});

// X-1: the teacher transport, isolation, tiers, enable transaction and the
// teacher worker (general_teacher, default_teacher) are never imported when a
// hook entry module loads.
test('hook entry modules do not import teacher modules at module level', t => {
  const {result} = run(t, 'hook_import_graph.py');
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const report = JSON.parse(result.stdout);
  assert.deepEqual(report.forbidden, []);
  for (const entry of ['memvane.host.host_response', 'memvane.host.route_input',
    'memvane.host.onboarding_notice']) {
    assert.ok(report.reached.includes(entry), entry);
  }
  assert.ok(report.reached.includes('memvane.host'), 'packages along the path are followed');
  assert.ok(report.reached.includes('memvane.journal.api'), 'module-level imports are followed');
});

// X-2: the teacher modules import under the macOS system Python 3.9.
const TEACHER_MODULES = [
  'memvane.learning.api', 'memvane.learning.context_learning.teacher_state',
  'memvane.learning.context_learning.teacher_consent', 'memvane.learning.context_learning.teacher_model_tiers',
  'memvane.learning.teacher_settings.api',
  'memvane.learning.context_learning.teacher_isolation', 'memvane.learning.context_learning.teacher_hosts',
  'memvane.learning.context_learning.prequential', 'memvane.learning.context_learning.candidate_close',
  'memvane.learning.context_learning.case_rotation',
  'memvane.learning.context_learning.general_teacher',
  'memvane.learning.context_learning.default_teacher',
  'memvane.learning.context_learning.general_gold_ledger', 'memvane.learning.context_learning.claude_adapter',
  'memvane.learning.context_learning.codex_adapter', 'memvane.learning.context_learning.project_scope',
  'memvane.learning.context_learning.runtime_authorization', 'memvane.learning.context_learning.learning_profile',
  'memvane.learning.context_learning.shared', 'memvane.learning.context_learning.automatic_cohort',
  'memvane.learning.context_learning.automatic_staging', 'memvane.learning.default_teacher_enable',
  'memvane.learning.default_enrollment', 'memvane.learning.default_renewal_plan',
  'memvane.learning.default_renewal', 'memvane.learning.project_learning_setup',
  'memvane.learning.project_learning_recovery', 'memvane.learning.selector_maintenance',
  'memvane.learning.context_learning.project_worker', 'memvane.host.host_response', 'memvane.app.setup_entry'];

test('teacher modules import under /usr/bin/python3', {skip: !existsSync('/usr/bin/python3')}, t => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), 'mv-py39-')));
  t.after(() => rmSync(home, {recursive: true, force: true}));
  const code = 'import importlib, json, sys\nfailed = {}\n' +
    `for name in ${JSON.stringify(TEACHER_MODULES)}:\n` +
    '    try:\n        importlib.import_module(name)\n' +
    '    except BaseException as exc:\n        failed[name] = type(exc).__name__ + ": " + str(exc)\n' +
    'print(json.dumps({"version": list(sys.version_info[:2]), "failed": failed}))\n';
  const result = spawnSync('/usr/bin/python3', ['-B', '-c', code], {encoding: 'utf8', timeout: 120000,
    cwd: resolve('.'), env: {PATH: process.env.PATH, HOME: home, TMPDIR: home, PYTHONPATH: resolve('.'),
      PYTHONDONTWRITEBYTECODE: '1', QMD_SETUP_GUARD_FIXTURE: '1'}});
  assert.equal(result.error, undefined);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const report = JSON.parse(result.stdout);
  t.diagnostic(`python ${report.version.join('.')}`);
  assert.deepEqual(report.failed, {});
  assert.deepEqual(readdirSync(home), [], 'importing must not write under HOME');
});

// The operating score's K (learning cannot import recall) equals the selector's input size.
test('prequential K equals recall verified_rows.SELECTOR_CANDIDATES', t => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), 'mv-k-')));
  t.after(() => rmSync(home, {recursive: true, force: true}));
  const code = 'import json\n' +
    'from memvane.learning.context_learning.prequential import SELECTOR_INPUT_K\n' +
    'from memvane.recall.verified_rows import SELECTOR_CANDIDATES\n' +
    'print(json.dumps([SELECTOR_INPUT_K, SELECTOR_CANDIDATES]))\n';
  const result = spawnSync(python, ['-B', '-c', code], {encoding: 'utf8', timeout: 60000, cwd: resolve('.'),
    env: {PATH: process.env.PATH, HOME: home, TMPDIR: home, PYTHONPATH: resolve('.'),
      PYTHONDONTWRITEBYTECODE: '1', QMD_SETUP_GUARD_FIXTURE: '1'}});
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const [k, candidates] = JSON.parse(result.stdout);
  assert.equal(typeof k, 'number');
  assert.equal(k, candidates);
});

test('the hook import graph follows module-level imports and skips function bodies', t => {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'mv-graph-')));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  const write = (path, text) => {
    mkdirSync(join(dir, path, '..'), {recursive: true});
    writeFileSync(join(dir, path), text);
  };
  write('pkg/__init__.py', '');
  write('pkg/entry.py', 'import os\ntry:\n    from . import middle\nexcept ImportError:\n    pass\n' +
    'def lazy():\n    from pkg import lazy_only\n');
  write('pkg/middle.py', 'class Holder:\n    from pkg.deep import leaf\n');
  write('pkg/deep/__init__.py', 'from pkg import via_init\n');
  write('pkg/deep/leaf.py', '');
  write('pkg/via_init.py', '');
  write('pkg/lazy_only.py', '');
  const {result} = run(t, 'hook_import_graph.py', ['--root', dir, '--entry', 'pkg.entry',
    '--forbid', 'pkg.via_init', '--forbid', 'pkg.lazy_only', '--forbid', 'pkg.deep.leaf']);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  const report = JSON.parse(result.stdout);
  assert.deepEqual(report.forbidden, ['pkg.deep.leaf', 'pkg.via_init']);
  assert.ok(!report.reached.includes('pkg.lazy_only'));
});

test('product SQLite readers use the common query-only URI', t => {
  const {result} = run(t, 'sqlite_read_uri_guard.py');
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const report = JSON.parse(result.stdout);
  assert.ok(report.files > 250);
  assert.deepEqual(report.findings, []);
  assert.equal(report.exceptions.length, 1);
  assert.match(report.exceptions[0], /memvane\/journal\/install_journal\.py:\d+$/);
});

test('the SQLite URI check catches direct read-only modes', t => {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'mv-uri-')));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  const sample = join(dir, 'sample.py');
  writeFileSync(sample, '"""Documentation may mention mode=ro."""\n' +
    "uri = path.as_uri() + '?mode=ro'\n");
  const javascript = join(dir, 'sample.mjs');
  writeFileSync(javascript, '// mode=ro in a comment\nconnect("file:x?mode=ro");\n');
  const {result} = run(t, 'sqlite_read_uri_guard.py', [sample, javascript]);
  assert.equal(result.status, 1, result.stdout);
  assert.deepEqual(JSON.parse(result.stdout).findings, [`${sample}:2`, `${javascript}:2`]);
});

test('no product module reads a name that no scope binds', t => {
  const {result} = run(t, 'free_names.py');
  assert.equal(result.status, 0, result.stdout);
  const report = JSON.parse(result.stdout);
  assert.deepEqual(report.findings, []);
  assert.deepEqual(report.unchecked, []);
  assert.ok(report.files > 250, `only ${report.files} files checked`);
});

test('the free-name check flags unbound names and missing module attributes', t => {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'mv-free-')));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  const sample = join(dir, 'sample.py');
  writeFileSync(sample, 'from memvane.kernel import bundle_paths\n\n' +
    'def a():\n    from pathlib import Path\n    return Path, bundle_paths.entry_path\n\n' +
    'def b(config):\n    return Path(1), json, config.get, bundle_paths.removed_name, __conditional_annotations__\n\n' +
    'def c():\n    bundle_paths = {}\n    return bundle_paths.get\n\n' +
    'def d():\n    from memvane.runtime import api as build\n    return build.resource_report, build.removed_op\n\n' +
    'def e():\n    import os\n    from memvane.runtime import api as os\n    return os.getcwd\n\n' +
    'def f():\n    from memvane.journal import journal_reader as reader\n' +
    '    return reader.journal.inspect_journal, reader.journal.removed_row\n');
  const {result} = run(t, 'free_names.py', [sample]);
  assert.equal(result.status, 1, result.stdout);
  const names = JSON.parse(result.stdout).findings.map(x => x.split(':').pop()).sort();
  assert.deepEqual(names, ['Path', '__conditional_annotations__', 'build.removed_op', 'bundle_paths.removed_name', 'json', 'os.getcwd',
    'reader.journal.removed_row']);
});

test('product modules satisfy structure rules G1 to G7 and strict G1, G5, G9', t => {
  const {result} = run(t, 'v1_guard.py', ['--strict']);
  const report = JSON.parse(result.stdout);
  for (const rule of ['G1', 'G2', 'G3', 'G4', 'G5', 'G6', 'G7']) {
    assert.deepEqual(report.issues[rule], [], rule);
  }
  for (const rule of ['G1', 'G5', 'G9']) {
    assert.deepEqual(report.strict_issues[rule], [], `strict ${rule}`);
  }
  // Each api name limit exception is pinned at the domain's exact count.
  const {api_attributes: names, api_name_limits: limits} = report.strict_metrics;
  assert.deepEqual(limits, {journal: 51, runtime: 42, 'wiki/workspace': 31, 'wiki/card': 48, settings: 36});
  for (const [domain, limit] of Object.entries(limits)) {
    assert.equal(names[`memvane/${domain}/api.py`], limit, domain);
  }
});

// Cross-boundary fault injection uses the explicit, reasoned test exceptions.
test('test files satisfy G1 and G8 with no unresolved patch targets', t => {
  const {result} = run(t, 'v1_guard.py', ['--tests', '--rules', 'G1,G8']);
  const {counts, by_dir: folders} = JSON.parse(result.stdout).tests;
  for (const key of ['G1', 'G8', 'unresolved_patch_targets']) {
    assert.equal(counts[key], 0, key);
  }
  assert.equal(typeof counts.external_patch_targets, 'number');
  t.diagnostic(`test G1 ${counts.G1}, G8 ${counts.G8}, unresolved patch targets ${counts.unresolved_patch_targets}`);
  for (const [folder, row] of Object.entries(folders).sort()) {
    t.diagnostic(`${folder}: G1 ${row.G1}, G8 ${row.G8}, unresolved ${row.unresolved_patch_targets}`);
  }
});

// No hook or product entry sets the test runtime root: only a test harness
// does, so the fixture provider seam stays off for every installed run.
// Reads (os.environ.get, membership, copying an inherited value into a child
// env) are allowed. Line-based: a write that builds the name at run time is
// not seen; a module-level alias of the literal name is followed by name.
const TEST_ROOT = 'MEMVANE_TEST_RUNTIME_ROOT';
const SCANNED = new Set(['', '.py', '.mjs', '.js', '.sh', '.json']);

function productFiles() {
  const files = [];
  const walk = (dir, scripts) => {
    for (const entry of readdirSync(dir, {withFileTypes: true})) {
      const path = join(dir, entry.name);
      if (entry.isDirectory()) {
        if (!['tests', '__pycache__', 'node_modules'].includes(entry.name)) walk(path, scripts);
      } else if (entry.isFile() && SCANNED.has(extname(entry.name))
                 && (!scripts || path.split('/').includes('scripts'))) {
        files.push(path);
      }
    }
  };
  for (const dir of ['hooks', 'entry', 'hermes_adapter', 'memvane']) walk(dir, false);
  walk('skills', true);
  return files;
}

test('the settings adapter is the only product import of vendored pathspec', () => {
  const vendor = resolve('memvane/_vendor/pathspec') + '/';
  const imports = /^\s*(?:from|import)\s+(?:memvane\._vendor\.pathspec\b|memvane\._vendor\s+import\s+pathspec\b)/m;
  const users = productFiles().filter(path => extname(path) === '.py' && !resolve(path).startsWith(vendor)
    && imports.test(readFileSync(path, 'utf8')));
  assert.deepEqual(users, ['memvane/settings/skip_patterns.py']);
});

function testRootWrites(sources) {
  const quoted = `['"]${TEST_ROOT}['"]`;
  const aliases = new Set();
  for (const text of Object.values(sources)) {
    for (const m of text.matchAll(new RegExp(`^\\s*(\\w+)\\s*=\\s*${quoted}\\s*$`, 'gm'))) aliases.add(m[1]);
  }
  const keys = [quoted, ...[...aliases].map(name => `\\b${name}\\b`)];
  const rules = [];
  for (const key of keys) {
    rules.push(new RegExp(`\\[\\s*${key}\\s*\\]\\s*=(?!=)`),          // environ[KEY] = / env[KEY] =
               new RegExp(`\\b(?:setdefault|putenv)\\(\\s*${key}`),    // setdefault(KEY, ...) / putenv
               new RegExp(`[{,(]\\s*${key}\\s*:`));                   // {KEY: ...} env dict literal
  }
  rules.push(new RegExp(`(?<![\\w.'"])${TEST_ROOT}\\s*=(?!=)`),        // VAR= prefix, export VAR=, kwarg, env.VAR =
             new RegExp(`\\.${TEST_ROOT}\\s*=(?!=)`),                 // process.env.VAR =
             new RegExp(`\\bexport\\s+${TEST_ROOT}\\b`),
             new RegExp(`(?:^|[{,])\\s*${TEST_ROOT}\\s*:`));              // unquoted object key
  const found = [];
  for (const [file, text] of Object.entries(sources)) {
    text.split('\n').forEach((line, index) => {
      if (rules.some(rule => rule.test(line))) found.push(`${file}:${index + 1}: ${line.trim()}`);
    });
  }
  return found;
}

test('no hook or product entry sets the test runtime root', () => {
  const files = productFiles();
  assert.ok(files.length > 300, `only ${files.length} files scanned`);
  assert.ok(files.includes('hooks/run-hook') && files.some(f => f.startsWith('skills/')), 'scan roots');
  const sources = Object.fromEntries(files.map(file => [file, readFileSync(file, 'utf8')]));
  assert.deepEqual(testRootWrites(sources), []);
});

test('the test runtime root write check flags every write form and no read', () => {
  const writes = [
    "os.environ['MEMVANE_TEST_RUNTIME_ROOT'] = root",
    'env["MEMVANE_TEST_RUNTIME_ROOT"]=str(root)',
    "os.environ.setdefault('MEMVANE_TEST_RUNTIME_ROOT', root)",
    "os.putenv('MEMVANE_TEST_RUNTIME_ROOT', root)",
    "env = {'PATH': path, 'MEMVANE_TEST_RUNTIME_ROOT': root}",
    'env.update(MEMVANE_TEST_RUNTIME_ROOT=root)',
    'MEMVANE_TEST_RUNTIME_ROOT=/tmp/x python3 -B entry/run.py',
    'export MEMVANE_TEST_RUNTIME_ROOT',
    'process.env.MEMVANE_TEST_RUNTIME_ROOT = root;',
    'const env = {...process.env, MEMVANE_TEST_RUNTIME_ROOT: root};',
    '  MEMVANE_TEST_RUNTIME_ROOT: root,',
    'os.environ[ROOT_ENV] = root',
  ];
  const reads = [
    "raw = os.environ.get('MEMVANE_TEST_RUNTIME_ROOT')",
    "if 'MEMVANE_TEST_RUNTIME_ROOT' in os.environ:",
    "env = {key: os.environ[key] for key in ('HOME', 'MEMVANE_TEST_RUNTIME_ROOT') if key in os.environ}",
    "if os.environ.get('MEMVANE_TEST_RUNTIME_ROOT') == root:",
    'while ``MEMVANE_TEST_RUNTIME_ROOT`` names an absolute path',
    'raw = os.environ.get(ROOT_ENV)',
  ];
  const sources = {'alias.py': "ROOT_ENV = 'MEMVANE_TEST_RUNTIME_ROOT'\n"};
  writes.forEach((line, i) => { sources[`w${i}`] = line; });
  reads.forEach((line, i) => { sources[`r${i}`] = line; });
  const flagged = testRootWrites(sources).map(row => row.split(':')[0]).sort();
  assert.deepEqual(flagged, writes.map((_line, i) => `w${i}`).sort());
});

// A record that outlives a boot meets a live observation by path and inode:
// APFS can renumber the device at boot, and an immutable record compared with
// its device number stays refused (memvane/kernel/persistent_identity.py).
// Each site names the masked comparison it must keep and the whole comparison
// it must not go back to. WHOLE lists the stored-against-live comparisons that
// stay whole because the device number sits inside a digest; the kernel
// docstring must name each of them.
const PERSISTED = [
  ['memvane/store/checkout/checkout_view.py', /_records_live\(\(\(worktree\['checkout'\], checkout\)/,
    /_directory\(\w+\) != (worktree|repository)\[/],
  ['memvane/wiki/lifecycle/git_branch_safety.py', /persistent_identity_equal\(worktree\['gitDir'\], _dir_identity\(/,
    /_dir_identity\([^)]*\) == worktree\[|root == self\.worktree\[/],
  ['memvane/store/view/pin_receipt.py', /persistent_identity_equal\(\s*saved\.pop\('database', None\), node, device_index=0\)/,
    /'seal': seal, 'database': node\}\s*return/],
  ['memvane/wiki/compile/wiki_compile_retrieval.py', /_stored_equal\(previous, identity, IDENTITY_DEVICE_INDEX\)/,
    /previous(\[0\])? != identity|stored\.get\(rel\) != stamp/],
];
const WHOLE = ['store/view/view_rows.py', 'view_store.py', 'view_reader.py'];

test('records that outlive a boot meet live observations without the device number', () => {
  for (const [path, masked, whole] of PERSISTED) {
    const text = readFileSync(path, 'utf8');
    assert.match(text, masked, path);
    assert.doesNotMatch(text, whole, path);
  }
  const rule = readFileSync('memvane/kernel/persistent_identity.py', 'utf8');
  for (const name of WHOLE) assert.ok(rule.includes(name), name);
});

// Bytes the product fetches by itself come from an address that cannot move
// (a commit, a revision, an exact version) and are checked against a hash of
// that same revision. A moving address with a pinned hash refuses every new
// machine from the day upstream replaces the file. No check here uses the
// network.
const EMBED_RUNTIME = 'memvane/provider/embed_runtime.py';
const MODEL_SHA256 = 'f470220f84b6235197541352d22f10bf00098a8242c18eaacea9c8a4add557bc';

function assigned(text, name) {
  const found = text.match(new RegExp(`^${name} = '([^']+)'`, 'm'));
  assert.ok(found, name);
  return found[1];
}

function modelUrl() {
  const text = readFileSync(EMBED_RUNTIME, 'utf8');
  const revision = assigned(text, 'MODEL_REVISION');
  const name = assigned(text, 'MODEL_NAME');
  const prefix = text.match(/^MODEL_URL = '([^']+)' \+ MODEL_REVISION \+ '\/' \+ MODEL_NAME$/m);
  assert.ok(prefix, 'MODEL_URL is the address prefix, the revision and the file name');
  return {url: `${prefix[1]}${revision}/${name}`, revision, name, sha: assigned(text, 'MODEL_SHA256')};
}

function fetchedCode() {
  const { externalSources } = JSON.parse(readFileSync(join(here, 'context-map.json'), 'utf8'));
  const files = productFiles().filter(path => !externalSources.some(prefix => path.startsWith(prefix)));
  const walk = dir => {
    for (const entry of readdirSync(dir, {withFileTypes: true})) {
      const path = join(dir, entry.name);
      if (entry.isDirectory()) {
        if (entry.name !== '__pycache__') walk(path);
      } else if (entry.isFile() && SCANNED.has(extname(entry.name))) files.push(path);
    }
  };
  walk('scripts');
  return files;
}

test('the model download address names one upstream revision and its pinned hash', () => {
  const {url, revision, name, sha} = modelUrl();
  assert.match(url, new RegExp(`^https://huggingface\\.co/[\\w.-]+/[\\w.-]+/resolve/[0-9a-f]{40}/${name.replace(/\./g, '\\.')}$`));
  assert.match(revision, /^[0-9a-f]{40}$/);
  // The address moved to the revision this hash is of: the bytes are the same.
  assert.equal(sha, MODEL_SHA256);
  assert.equal(name, 'embeddinggemma-300M-Q8_0.gguf');
});

// Every ``https://`` string of product code, by kind: ``download`` (bytes the
// product fetches: the address must not move), ``index`` (a package index used
// only with exact versions and hashes), ``identity`` (a homepage or repository
// name that is recorded or compared, never fetched), ``scheme`` (the scheme
// test of the downloader). ``hf:`` names are listed too: a model URI is an
// identity and is never handed to a resolver that downloads. Each entry is
// ``[kind, occurrences]``; a new address, or one more occurrence of a listed
// one, fails until it is listed.
const ADDRESSES = {
  [`${EMBED_RUNTIME}|https://huggingface.co/ggml-org/embeddinggemma-300M-GGUF/resolve/`]: ['download', 1],
  [`${EMBED_RUNTIME}|https://`]: ['scheme', 1],
  [`${EMBED_RUNTIME}|hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf`]: ['identity', 1],
  'memvane/provider/adapters/local_embed_provider.py|hf:ggml-org/embeddinggemma-300M-GGUF/': ['identity', 1],
  'memvane/learning/context_learning/runtime_installer.py|https://pypi.org/simple': ['index', 1],
  'memvane/learning/context_learning/raw.py|https://github.com/NandhaKishorM/laya': ['identity', 1],
  'memvane/learning/context_learning/adapter_binding.py|https://github.com/': ['identity', 2],
};

test('every external address in product code is listed with its kind', () => {
  // Counted, not only listed: a listed prefix written a second time (to be
  // completed with another path or reference) is a new address.
  const found = {};
  for (const file of fetchedCode()) {
    const text = readFileSync(file, 'utf8');
    assert.doesNotMatch(text, /http:\/\/(?!127\.0\.0\.1|localhost)/, `${file}: plain http`);
    for (const m of text.matchAll(/(?:https:\/\/|\bhf:)[^\s'"`)\\]*/g)) {
      found[`${file}|${m[0]}`] = (found[`${file}|${m[0]}`] || 0) + 1;
    }
  }
  const listed = Object.fromEntries(Object.entries(ADDRESSES).map(([key, [, count]]) => [key, count]));
  assert.deepEqual(Object.fromEntries(Object.entries(found).sort()), Object.fromEntries(Object.entries(listed).sort()));
  // The one download address is completed by the pinned revision (the check above).
  const downloads = Object.entries(ADDRESSES).filter(([, [kind]]) => kind === 'download');
  assert.equal(downloads.length, 1);
  assert.ok(modelUrl().url.startsWith(downloads[0][0].split('|')[1]));
  // The package index is only ever given to an install that requires exact versions and hashes.
  const installer = readFileSync('memvane/learning/context_learning/runtime_installer.py', 'utf8');
  assert.match(installer, /'--require-hashes','--no-build'/);
  assert.match(installer, /REQ_RE = re\.compile\(r'\(\[A-Za-z0-9_\.-\]\+\)==/);
});

test('no product code or lock names a moving reference', () => {
  const moving = /\/resolve\/main\/|\/raw\/main\/|\/blob\/main\/|\/releases\/latest\b|@latest\b/;
  const files = [...fetchedCode(), 'locks/laya-embed-runtime/package.json',
    'locks/laya-embed-runtime/package-lock.json'];
  for (const file of files) assert.doesNotMatch(readFileSync(file, 'utf8'), moving, file);
});

test('every package of the embedding runtime lock has an exact tarball and an integrity hash', () => {
  const lock = JSON.parse(readFileSync('locks/laya-embed-runtime/package-lock.json', 'utf8'));
  const packages = Object.entries(lock.packages).filter(([name]) => name !== '');
  assert.equal(packages.length, 140);
  for (const [name, entry] of packages) {
    assert.match(entry.resolved || '', /^https:\/\/registry\.npmjs\.org\/.+-\d+\.\d+\.\d+[^/]*\.tgz$/, name);
    assert.match(entry.integrity || '', /^sha512-[A-Za-z0-9+/]+=*$/, name);
  }
  // The manifest asks for exact versions: no range can pick another tarball.
  const manifest = JSON.parse(readFileSync('locks/laya-embed-runtime/package.json', 'utf8'));
  for (const [name, version] of Object.entries(manifest.dependencies || {})) {
    assert.match(version, /^\d+\.\d+\.\d+$/, name);
  }
});

test('documents give the model address the code downloads from', () => {
  const {url, name} = modelUrl();
  const documents = ['README.md'];
  const walk = dir => {
    for (const entry of readdirSync(dir, {withFileTypes: true})) {
      const path = join(dir, entry.name);
      if (entry.isDirectory()) {
        if (!['node_modules', '__pycache__', 'plans', 'superpowers'].includes(entry.name)) walk(path);
      } else if (entry.isFile() && extname(entry.name) === '.md') documents.push(path);
    }
  };
  for (const dir of ['docs', 'memvane', 'skills']) walk(dir);
  const stated = [];
  for (const file of documents) {
    for (const m of readFileSync(file, 'utf8').matchAll(/https:\/\/huggingface\.co\/[^\s`)]+/g)) {
      if (m[0].endsWith(name)) stated.push([file, m[0]]);
    }
  }
  assert.deepEqual(stated.map(([file]) => file).sort(), ['docs/architecture.md', 'memvane/install/README.md']);
  for (const [file, address] of stated) assert.equal(address, url, file);
});

// A tool that downloads on the product's behalf has no address string for the
// list above to see. Each call site is listed with what pins it; any other
// download-capable call in product code fails.
const TOOL_CALLS = [
  [EMBED_RUNTIME, /'ci', '--ignore-scripts', '--omit=dev'/, 'npm ci of the pinned lock, no lifecycle scripts'],
  [EMBED_RUNTIME, /urllib\.request\.urlopen\(url, timeout=60\)/, 'the model download, hash-checked by its caller'],
  ['memvane/learning/context_learning/runtime_installer.py',
    /\[uv,'python','install',PYTHON_PIN,'--install-dir'/, 'uv python install of the exact pinned version'],
  ['memvane/learning/context_learning/runtime_installer.py',
    /\[uv,'pip','sync',lock,'--python',/, 'uv pip sync of the hashed lock'],
  // The release smoke (a maintenance tool) checks the pinned model address from the smoke account.
  ['scripts/release_smoke.py', /'curl -sIL -o \/dev\/null/, 'the header check of the pinned model address'],
  ['scripts/release_smoke.py', /curl -sfL -o "\$f" %s/, 'the fetch of the pinned model address, hash-compared by its caller'],
];
const DOWNLOADERS = /https?\.(?:request|get)\(|urllib\.request\.Request|build_opener|['"]tool['"],\s*['"]install|['"](?:fetch|pull)['"]|urlopen|urlretrieve|hf_hub_download|snapshot_download|requests\.(?:get|post)|http\.client|\bcurl\b|\bwget\b|\bnpx\b|['"]clone['"]|pip['"]?,?\s*['"]?install|npm['"]?,?\s*['"]?install|['"]ci['"]|['"]python['"],\s*['"]install|['"]pip['"],\s*['"]sync|brew install/;
// A shell script names the same calls without quotes.
const SHELL_DOWNLOADERS = /\bgit\s+(?:fetch|pull|clone)\b|\buv\s+tool\s+install\b/;

test('every call that can download is a listed, pinned call', () => {
  const hits = [];
  for (const file of fetchedCode()) {
    readFileSync(file, 'utf8').split('\n').forEach((line, index) => {
      // ``fetch(`` is the network call of JavaScript only (Python code names a local helper so).
      if (DOWNLOADERS.test(line) || (/\.m?js$/.test(file) && /\bfetch\(/.test(line))
        || (/\.sh$/.test(file) && SHELL_DOWNLOADERS.test(line.replace(/#.*$/, '')))) hits.push([file, index + 1, line]);
    });
  }
  for (const [file, number, line] of hits) {
    assert.ok(TOOL_CALLS.some(([listed, call]) => listed === file && call.test(line)), `${file}:${number}: ${line.trim()}`);
  }
  for (const [file, call, why] of TOOL_CALLS) {
    assert.equal(hits.filter(([hit, , line]) => hit === file && call.test(line)).length, 1, why);
  }
  // uv fetches the interpreter from an address it holds itself: the request is an
  // exact three-part version and the uv binary is matched by version and sha256.
  const setup = readFileSync('memvane/learning/context_learning/runtime_setup.py', 'utf8');
  assert.match(assigned(setup, 'PYTHON_PIN'), /^\d+\.\d+\.\d+$/);
  const installer = readFileSync('memvane/learning/context_learning/runtime_installer.py', 'utf8');
  assert.match(assigned(installer, 'UV_PIN'), /^\d+\.\d+\.\d+$/);
  assert.match(installer, /startswith\('uv '\+UV_PIN\+' '\)/);
  assert.match(installer, /def _uv_binary\(path, expected_sha,/);
  // The sync call itself refuses a requirement without a hash, a build and an interpreter download.
  assert.match(installer, /\[uv,'pip','sync',lock,[^\]]*'--require-hashes','--no-build'[^\]]*'--no-python-downloads'/s);
  // The venv is made from the installed interpreter: uv may not fetch another.
  assert.match(installer, /\[uv,'venv',[^\]]*'--no-python-downloads'/s);
  // A model or tokenizer is only ever loaded from local files.
  for (const file of fetchedCode().filter(path => path.endsWith('.py'))) {
    const text = readFileSync(file, 'utf8');
    for (const m of text.matchAll(/from_pretrained\(/g)) {
      // The call's arguments: up to the first line that ends it.
      const call = text.slice(m.index, text.indexOf(')\n', m.index) + 1);
      assert.match(call, /local_files_only=True/, `${file}: ${call.slice(0, 80)}`);
    }
  }
});

test('documents and instructions name the state base the product writes', () => {
  // memvane_paths.STATE_PARTS; setup refuses a new install root outside it (unsupported_state_root_creation).
  const paths = readFileSync('memvane/kernel/memvane_paths.py', 'utf8');
  const parts = paths.match(/^STATE_PARTS = \(([^)]*)\)/m)[1];
  const format = parts.match(/'(v\d+)'\s*$/)[1];
  const tracked = spawnSync('git', ['ls-files', '-z'], {encoding: 'utf8', maxBuffer: 64 << 20});
  assert.ifError(tracked.error);
  assert.equal(tracked.status, 0, tracked.stderr);
  const listed = tracked.stdout.split('\0').filter(Boolean);
  assert.ok(listed.includes('memvane/kernel/memvane_paths.py'), 'git lists the product files');
  // Dated design records and the 1.1.4 progress log describe earlier layouts on purpose.
  const history = [/^docs\/design-local-web-ui\.md$/, /^docs\/mockups\//, /^docs\/reviews\//, /^docs\/dev\/progress-/];
  const stale = [];
  for (const file of listed) {
    if (history.some(re => re.test(file)) || !/\.(md|py|mjs|sh|json|yaml)$/.test(file) || file.startsWith('.memvane/')) continue;
    if (file.includes('/tests/') || file.startsWith('tests/')) continue;
    if (!existsSync(file)) continue;
    readFileSync(file, 'utf8').split('\n').forEach((line, index) => {
      for (const match of line.matchAll(/\.local\/state\/memvane\/(v\d+)/g)) {
        if (match[1] !== format) stale.push(`${file}:${index + 1}`);
      }
    });
  }
  assert.deepEqual(stale, []);
});

// ui/: the dashboard frontend is a build-time-only package; the plugin serves
// the committed ui/dist/ and never runs npm or vite (docs/design-local-web-ui.md §3).
function uiFiles(dir) {
  return readdirSync(dir, {withFileTypes: true}).flatMap(entry => {
    const path = join(dir, entry.name);
    return entry.isDirectory() ? uiFiles(path) : [path];
  });
}

// XML namespace URIs that Preact and SVG markup carry; they are never fetched.
const UI_NAMESPACES = new Set(['http://www.w3.org/2000/svg', 'http://www.w3.org/1999/xhtml',
  'http://www.w3.org/1998/Math/MathML']);

test('ui/dist references no external address', () => {
  const files = uiFiles('ui/dist');
  assert.ok(files.includes(join('ui', 'dist', 'index.html')), 'ui/dist/index.html is committed');
  const external = [];
  for (const file of files) {
    for (const match of readFileSync(file, 'latin1').matchAll(/https?:\/\/[^\s"'`<>)\\]*/g)) {
      if (!UI_NAMESPACES.has(match[0])) external.push(`${file}: ${match[0]}`);
    }
  }
  assert.deepEqual(external, []);
});

test('ui/dist is built from the current ui sources', async () => {
  const {uiSourceDigest} = await import('../../ui/source-digest.mjs');
  const recorded = existsSync('ui/dist/source-digest.txt') ? readFileSync('ui/dist/source-digest.txt', 'utf8').trim() : null;
  assert.equal(recorded, uiSourceDigest('ui'), 'rebuild ui/dist: npm --prefix ui run build');
});

test('the ui source digest leaves out files Git ignores', async t => {
  const {uiSourceDigest, uiSourceFiles} = await import('../../ui/source-digest.mjs');
  for (const git of [true, false]) {
    const root = mkdtempSync(join(tmpdir(), 'ui-digest-'));
    t.after(() => rmSync(root, {recursive: true, force: true}));
    mkdirSync(join(root, 'src'));
    writeFileSync(join(root, 'src/main.tsx'), 'export {};\n');
    if (git) {
      assert.equal(spawnSync('git', ['init', '-q'], {cwd: root}).status, 0);
      writeFileSync(join(root, '.gitignore'), '*.bak\n.DS_Store\n');
    }
    const before = uiSourceDigest(root);
    writeFileSync(join(root, 'src/.DS_Store'), 'Finder state');
    if (git) writeFileSync(join(root, 'src/main.tsx.bak'), 'editor backup');
    assert.deepEqual(uiSourceFiles(root), ['src/main.tsx'], `git=${git}`);
    assert.equal(uiSourceDigest(root), before, `git=${git}`);
    writeFileSync(join(root, 'src/view.tsx'), 'export {};\n');
    assert.notEqual(uiSourceDigest(root), before, `git=${git}`);
  }
});

test('ui/src renders no raw HTML and evaluates no strings', () => {
  const forbidden = [/dangerouslySetInnerHTML/, /innerHTML/, /\beval\(/, /new Function\(/,
    // style-src 'self': styles come from classes or style.setProperty, never a style attribute.
    /\sstyle=/];
  const sources = [...uiFiles('ui/src'), 'ui/index.html'].filter(file => /\.(tsx?|html)$/.test(file));
  assert.ok(sources.length > 5, `only ${sources.length} ui sources found`);
  const hits = [];
  for (const file of sources) {
    readFileSync(file, 'utf8').split('\n').forEach((line, index) => {
      for (const pattern of forbidden) if (pattern.test(line)) hits.push(`${file}:${index + 1}: ${pattern}`);
    });
  }
  assert.deepEqual(hits, []);
});

test('ui/dist stays within its size budget', () => {
  let raw = 0;
  let gzip = 0;
  for (const file of uiFiles('ui/dist')) {
    const bytes = readFileSync(file);
    raw += bytes.length;
    gzip += gzipSync(bytes, {level: 9}).length;
  }
  assert.ok(raw > 0, 'ui/dist is empty');
  assert.ok(gzip <= 100 * 1024, `ui/dist is ${gzip} bytes gzipped (limit 100 KiB)`);
  assert.ok(raw <= 400 * 1024, `ui/dist is ${raw} bytes uncompressed (limit 400 KiB)`);
});
